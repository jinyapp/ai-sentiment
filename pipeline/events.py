# -*- coding: utf-8 -*-
"""事件聚类模块：调用本地 vLLM 识别舆情事件（分块 map + 截断修复容错 + 合并去重）。

原理：把近期高热度帖子（截断内容 + 热度 + 关键词 + 情感）打包成清单，
让 Qwen3.8 语义归组为若干事件（允许多帖共指同一事件），输出结构化 JSON。
相比 TF-IDF/Embedding 聚类：零额外依赖、语义准确、能识别"多帖同指一事"。

2026-08-26 20:30 生产事故根因与修复：
  300 帖单次调用、max_tokens=3000 → 输出 JSON 在 4254 字符处被截断，
  两次重试均解析失败 → events=[] 静默产出空事件。
  修复：
  1) 分块处理：默认 80 帖/块，每块独立一次调用（max_tokens=4000），
     单块失败重试后仍失败则跳过该块、不拖垮整体；
  2) 容错解析：JSON 截断时做"逐块抢救"——扫描文中所有平衡的 {...} 块，
     逐个 json.loads，抢救出已完整输出的事件对象；
  3) 幻觉过滤：post_ids 只保留真实存在的帖 id；单帖"事件"丢弃；
     post_count/total_comments 以数据库实测值重算，不信模型数字；
  4) 合并去重：跨块/重复事件按 post_ids 集合归并；
  5) reduce 二次归并：分块后跨块拆散的同一事件，用一次小 LLM 调用
     （只传事件名/摘要）按语义合并，失败时原样保留分块结果。

用法: python pipeline/events.py [--window-start "YYYY-MM-DD HH:MM:SS"] [--window-end ...] [--limit 300] [--chunk 80]
      （不传窗口时默认当日 00:00 ~ 次日 00:00，与晚报自然日口径一致）
输出: data/events.json，并同步归属到事件台账（events / event_posts / event_days）
"""
import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from llm import chat
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫；原内联 reconfigure 块固化为模板，待做事项#3 收口)

try:
    from textnorm import normalize_name as _norm_name
except ImportError:  # 以包方式导入时
    from .textnorm import normalize_name as _norm_name

# 影视解说/短剧识别（2026-12-17）：剧情帖不进归组池，防「火场追凶」这类
# 短剧被关键词「太原 小区 火灾」抓回后冒充真实事件上报告（事件 822 事故）。
try:
    from fiction_filter import is_fiction_drama as _is_fiction
except ImportError:
    from .fiction_filter import is_fiction_drama as _is_fiction

# 风险等级归一（2026-12-11）：reduce 二次归并会重写 risk，必须和落库口同一把尺子，
# 否则分数型 risk 会从这条路径重新流回库里。
try:
    from event_lifecycle import norm_risk as _norm_risk
except ImportError:
    from .event_lifecycle import norm_risk as _norm_risk

ROOT = Path(__file__).parent.parent
DB_PATH = ROOT / "data" / "sentiment.db"

CHUNK_SIZE = 80      # 每块帖子数（控制单次输出规模，防截断）
MAX_OUT_TOKENS = 4000  # 每块输出预算
ATTEMPTS = 2         # 每块重试次数
# 单帖事件下限（2026-11-06）：多帖归组要求 ≥2 帖，但单条高热孤帖不能整条消失
#（2026-11-05「太原学校招聘薪酬为0」仅 1 帖，事件区完全看不到）。互动热度
#（赞+评论）≥ 1 万的孤帖补成「单帖」事件，进入晚报热点区。
SINGLE_HOT_MIN = 10000


def _estimate_tokens(text: str) -> int:
    """粗略 token 估算（中文≈1字/词元，英文按词计）。"""
    if not text:
        return 0
    cn = len(re.findall(r"[\u4e00-\u9fff]", text))
    en = len(re.findall(r"[a-zA-Z]+", text))
    others = len(text) - cn - en
    return int(cn + en * 1.3 + others * 0.5) + 1


def load_posts(days: int, limit: int, window_start: str | None = None,
               window_end: str | None = None):
    """加载近期帖子，附带情感分析结果；无分析的帖子也带上（情感=未知）。

    window_start / window_end: 本地时间 'YYYY-MM-DD HH:MM:SS'（end 为开区间）。
    指定 start 时取 published_at >= start 的帖子（--days 被忽略），用于对齐晚报
    自然日窗口 [当日 00:00, 次日 00:00)。**回填历史日期必须同时给 end**，否则
    start 之后所有天的帖子都会进来，事件成员跨期混算、as-of 全错。
    """
    conn = sqlite3.connect(DB_PATH)
    if window_start and window_end:
        where = ("WHERE p.published_at >= ? AND p.published_at < ?"
                 " AND COALESCE(p.is_repost, 0) = 0")   # 同文刷屏不入组（2026-12-08）
        params = (window_start, window_end, limit)
    elif window_start:
        where, params = ("WHERE p.published_at >= ? AND COALESCE(p.is_repost, 0) = 0",
                         (window_start, limit))
    else:
        # 本地时间口径：SQLite datetime('now') 是 UTC，与库内本地时间字符串比较偏 8h
        # （2026-08-28 修，见运维笔记 #27「窗口统计一律用 localtime」）
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        where, params = ("WHERE p.published_at > ? AND COALESCE(p.is_repost, 0) = 0",
                         (cutoff, limit))
    rows = conn.execute(
        f"""
        SELECT p.id, p.platform, p.keyword, p.content, p.comment_count,
               p.liked_count, p.published_at, p.nickname,
               a.sentiment, a.risk, a.topic, a.summary, p.is_local
        FROM posts p
        LEFT JOIN analyses a ON a.post_id = p.id
        {where}
        ORDER BY p.comment_count DESC, p.liked_count DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    conn.close()

    posts = []
    fiction_n = 0
    for r in rows:
        # 影视解说/短剧帖（如「豪宅火灾疑点重重…#火场追凶」）不进归组池：
        # 它们靠关键词「太原 小区 火灾」被抓回，正文是剧情，冒充真实事件。
        # 只看 content + nickname，不看 keyword（见 fiction_filter 设计说明）。
        if _is_fiction(r[3] or "", r[7] or ""):
            fiction_n += 1
            continue
        c = re.sub(r"\s+", " ", r[3] or "").strip()
        posts.append({
            "id": r[0],
            "platform": r[1],
            "keyword": r[2],
            "content": c[:120],
            "nickname": r[7] or "",  # 剧情伪事件闸用（账号名带「剧」等强信号）
            "summary": re.sub(r"\s+", " ", r[11] or "").strip()[:100],
            "comment_count": r[4] or 0,
            "liked_count": r[5] or 0,
            "published_at": (r[6] or "")[:10],
            "sentiment": r[8] or "未知",
            "risk": r[9] or "未知",
            "topic": r[10] or "",
            "is_local": r[12],
        })
    if fiction_n:
        print(f"[events] 影视解说/短剧过滤：{fiction_n} 帖未进归组池")
    return posts


def _apply_scope_gate(events: list[dict], posts_by_id: dict) -> list[dict]:
    """剔除非太原属地的事件（2026-12-16）。

    为什么放在这里而不是在归组 prompt 里：模型对「外地」没有稳定判据，让它别归组
    只是少一半，管不住；而且历史归组结果已经进库，prompt 改了对存量无效。放在
    「归组完成 → 写台账」这一段，三条来帖路径（主归组/散帖兜底/单帖高热）一次覆盖，
    并且剔除是**可解释**的：每条都打印判据，治理台能追。

    口径（三级，越靠前越硬）：
      ① event_scope()：事件名的太原证据 → 留；名称/place 里的外地地名 → 剔；
      ② 都不确定时看成员帖：is_local 明确为 0 占比过半且属地帖 <2 条 → 剔；
      ③ 仍不确定（含 is_local 全 NULL 的老帖）→ **留**。宁可漏放，不可错杀：
         漏进来的下次还能靠 ①② 拦住，错杀掉的本地事件没人来找回。

    被剔的事件不删帖子、不改 posts 表，只在 events.json 里不出现；下次跑批若判定
    有变（例如补到了太原地点）会自然回来。
    """
    try:
        from event_place import event_scope, event_scope_by_posts, LOCAL, NONLOCAL
        from fiction_event_gate import is_fiction_event
    except ImportError:
        from .event_place import event_scope, event_scope_by_posts, LOCAL, NONLOCAL
        from .fiction_event_gate import is_fiction_event

    kept: list[dict] = []
    dropped: list[tuple[str, str]] = []
    for ev in events:
        nm = str(ev.get("name") or "")
        # 这里 ev 是**归组当场**的事件对象，还没有 name_latest（那要到下一次归组才写入库），
        # 传 .get 只是让签名一致、不报错。真正的补证在存量/运行时路径上生效：
        # event_lifecycle._judge_scope() 与 scripts/mark_event_scope.py 都会读库里的
        # name_latest。归组当场的口径本来就该只看「此刻已知的名字」，不该为了口径统一
        # 去反查上一版的名字。
        verdict = event_scope(nm, ev.get("place") or "", ev.get("summary") or "",
                              ev.get("keywords") or "", ev.get("name_latest") or "")
        why = "事件地点"
        # 2026-12-17 剧情伪事件闸：event_scope 第①档看名字带「太原」直接放行，
        # 剧情帖没机会被成员帖判定拦下（822 就是这么进来的）。事件名带属地词、
        # 本该放行时，再复核一次「整个事件像不像在演戏」。只看归组当场的 verdict，
        # 不碰 event_scope 判出的「外地」结论。
        if verdict == LOCAL:
            pids = [str(x) for x in (ev.get("post_ids") or [])]
            fp = [{"content": posts_by_id.get(p, {}).get("content") or "",
                   "nickname": posts_by_id.get(p, {}).get("nickname") or ""} for p in pids]
            meta = " ".join(str(ev.get(k) or "") for k in
                            ("name", "name_latest", "summary", "keywords"))
            bad, fwhy = is_fiction_event(meta, fp)
            if bad:
                verdict, why = NONLOCAL, f"剧情伪事件[{fwhy}]"
        if verdict is None:
            pids = [str(x) for x in (ev.get("post_ids") or [])]
            loc = sum(1 for p in pids if posts_by_id.get(p, {}).get("is_local") == 1)
            non = sum(1 for p in pids if posts_by_id.get(p, {}).get("is_local") == 0)
            verdict = event_scope_by_posts(loc, non)
            why = f"成员帖属地 太原{loc}/非太原{non}"
        if verdict == NONLOCAL:
            dropped.append((nm, why))
            continue
        kept.append(ev)

    if dropped:
        print(f"[events] 属地闸：剔除 {len(dropped)} 个非太原事件"
              f"（保留 {len(kept)} 个）")
        for nm, why in dropped[:12]:
            print(f"    - {nm[:26]:28s} [{why}]")
        if len(dropped) > 12:
            print(f"    … 其余 {len(dropped) - 12} 条同上")
    return kept


def build_prompt(chunk, idx: int, total: int) -> list[dict]:
    lines = []
    for i, p in enumerate(chunk, 1):
        lines.append(
            f"{i}. [id:{p['id']}] [{p['published_at']}] 关键词:{p['keyword']} "
            f"情感:{p['sentiment']} 风险:{p['risk']} 评论:{p['comment_count']} 赞:{p['liked_count']}\n"
            f"   内容: {p['content']}"
        )
    listing = "\n".join(lines)

    sys_prompt = (
        "你是一名太原舆情分析师。下面是采集到的社媒帖子清单（第 %d/%d 段，共 %d 条）。"
        "请做两件事：\n"
        "1) 事件归组：找出「多个帖子在讨论同一件事」的事件（如火灾事故、维权争议、旅游爆火等），"
        "将相关的帖子 id 归入同一事件；单个独立帖子不归组。\n"
        "2) 对每个事件给出：事件名（8字内）、涉及的帖子 id 列表、总评论数、"
        "主导情感(正面/中性/负面/争议)、风险等级(高/中/低)、一句话事件摘要、一条处置建议、"
        "责任主体（该事件指向的职能单位/企业/机构，如 市住建局/迎泽区政府/太原地铁/涉事公交公司；"
        "跨单位或看不出主体时给空字符串，不要猜）、地点（\`区县＋街道或地标\`，"
        "如「小店区亲贤北街」「迎泽区柳巷」「杏花岭区万达广场」；帖子里看不出地点就给空字符串，"
        "不要拿「太原」顶替，也不要写省份）。\n"
        "事件名的写法：「属地/主体 + 事件」的名词短语，例如「太原金屋大厦火灾」「平遥丸子黑作坊曝光」"
        "「太原小区物业费纠纷」。不要写成评论句——「引发热议」「引发担忧」「持续发酵」「最新进展」"
        "「网友直呼离谱」这类尾巴一律不要；不要用问号、感叹号、引号；"
        "不要在名字里带上「山西」和「太原」重复（属地只留一个）。\n"
        "3) 事件类型与身份要素（用于判定两次报道是不是同一件事，必须给）：\n"
        "   ev_type 六选一：weather 气象预警 / accident 事故灾难 / notice 停水停电限行招聘开学"
        "缴费这类通告 / dispute 纠纷维权 / topic 持续性话题（体育、文旅、美景、人物故事、"
        "政策讨论）/ other 其它。\n"
        "   key_parts 里只填看得出的，看不出就留空字符串，不要猜、不要用「太原」「全市」凑：\n"
        "   issuer 发布或责任单位（如 太原市气象台/太原供水集团/市住建局）；\n"
        "   subject 通告事项或纠纷指向的对象（如 停水/中考体育评分/北京升运建筑公司）；\n"
        "   place 区县＋楼名或路段（如 迎泽区豪生国际公寓）；\n"
        "   date 事件发生日或通告生效日，YYYY-MM-DD；\n"
        "   types 气象灾种，逗号分隔（如 大风,寒潮）；\n"
        "   slug 仅 topic 用：年份＋主题的英文短名（如 taiyuan-snow-2026）。\n"
        "只输出一个 JSON 对象，不要输出任何其他文字，格式：\n"
        '{"events": [{"name": "事件名", "post_ids": ["id1","id2"], '
        '"post_count": 2, "total_comments": 123, "sentiment": "负面", '
        '"risk": "高", "summary": "……", "suggestion": "……", "owner": "……", '
        '"place": "区县＋街道/地标或空", "ev_type": "accident", '
        '"key_parts": {"issuer": "", "subject": "", "place": "", "date": "", '
        '"types": "", "slug": ""}}]}\n'
        "注意：post_ids 必须原样使用清单中的 id；post_count 必须等于 post_ids 长度；"
        "没有可归组的事件则 events 为空数组。\n"
        "特别注意：「关键词」只是这条帖子被哪次搜索抓到的**检索词**（采集标签），"
        "不是帖子内容，**不是事件主体的证据**。事件名、owner、place 只能来自「内容」本身；"
        "不要因为关键词里带「太原」就把外地事件写成太原事件，内容看不出属地就留空字符串。\n"
        "属地范围：本系统的服务范围是**太原市**（含小店/迎泽/杏花岭/尖草坪/万柏林/"
        "晋源六城区及清徐/阳曲/娄烦/古交）。内容是外地事的**不要归组**，宁可漏过：\n"
        "  - 发生在山西省内其他地市（大同、吕梁、晋中、运城、临汾、长治、晋城、"
        "忻州、朔州、阳泉）的，属外地；\n"
        "  - 发生在山西省外的，属外地；\n"
        "  - 但省域级政策/气象预警（如「山西多地降雪预警」「山西文旅新规」）"
        "若覆盖太原、或正文提到太原，可以归组；\n"
        "  - 太原人在外地遇到的事（如「太原司机在库尔勒」），若事件本身在太原落地"
        "（返并、由太原部门处理）可归组，纯粹发生在异地的不要归组。"
        % (idx, total, len(chunk))
    )
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": listing},
    ]


def _balanced_blocks(text: str, opener: str) -> list[str]:
    """扫描文中所有"平衡"的 {...} / [...] 块（字符串感知）。

    未闭合的块（输出被截断）不会阻断扫描：从该块起始位置的下一字符继续，
    从而仍能抢救出内部已完整输出的子对象。
    """
    closer = "}" if opener == "{" else "]"
    blocks = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != opener:
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j < n:  # 闭合成功
            blocks.append(text[i:j + 1])
            i = j + 1
        else:      # 截断未闭合：退一格继续找内部块
            i += 1
    return blocks


def _normalize(evs, valid_ids: set) -> list[dict]:
    """过滤幻觉/残缺事件，重算数值字段。"""
    out = []
    for ev in evs:
        if not isinstance(ev, dict):
            continue
        name = str(ev.get("name") or "").strip()
        if not name:
            continue
        raw_ids = ev.get("post_ids", [])
        pids = []
        seen = set()
        if isinstance(raw_ids, list):
            for x in raw_ids:
                s = str(x).strip()
                if s in valid_ids and s not in seen:
                    seen.add(s)
                    pids.append(s)
        if len(pids) < 2:  # 单帖不归组（规格要求）
            continue
        out.append({
            "name": _norm_name(name)[:30],
            "post_ids": pids,
            "post_count": len(pids),
            "total_comments": int(ev.get("total_comments") or 0),
            "sentiment": str(ev.get("sentiment") or "")[:10],
            "risk": str(ev.get("risk") or "")[:10],
            "summary": str(ev.get("summary") or "")[:200],
            "suggestion": str(ev.get("suggestion") or "")[:200],
            "owner": str(ev.get("owner") or "").strip()[:30] or None,
            # 地点（2026-12-09）：模型给的「区县＋街道/地标」，空串表示看不出，
            # 落库前由 event_lifecycle 再回退一层规则抽取，不用「太原」凑数。
            "place": str(ev.get("place") or "").strip()[:40] or None,
            # 身份键要素（2026-12-09 第一步）：只原样带走，不做判定。ev_type 允许
            # 中文，由 evkeys.norm_type 统一映射；key_parts 必须是 dict，模型偶尔
            # 输出字符串，这里直接丢掉而不是塞进 JSON 里制造脏数据。
            "ev_type": str(ev.get("ev_type") or ev.get("type") or "").strip()[:12],
            "key_parts": ev.get("key_parts") if isinstance(ev.get("key_parts"), dict) else None,
        })
    out.sort(key=lambda e: e["total_comments"], reverse=True)
    return out


def parse_events(text: str, valid_ids: set) -> list[dict]:
    """容错解析：剥围栏 → 顶层对象 → 截断抢救（内部事件对象）→ 裸数组。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    obj_blocks = _balanced_blocks(text, "{")
    # 1) 完整顶层对象 {"events": [...]}
    for s in obj_blocks:
        try:
            data = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            return _normalize(data["events"], valid_ids)
    # 2) 外层被截断：抢救内部完整的事件对象
    rescued = []
    for s in obj_blocks:
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and "name" in d:
            rescued.append(d)
    if rescued:
        return _normalize(rescued, valid_ids)
    # 3) 裸数组 [...]
    for s in _balanced_blocks(text, "["):
        try:
            a = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(a, list) and a and all(isinstance(x, dict) for x in a):
            evs = [x for x in a if isinstance(x, dict) and "name" in x]
            if evs:
                return _normalize(evs, valid_ids)
    return []


def merge_events(evs: list[dict], posts_by_id: dict) -> list[dict]:
    """跨块/重复事件按 post_ids 集合归并；数值字段以数据库实测重算。"""
    groups = {}
    order = []
    for ev in evs:
        key = frozenset(ev["post_ids"])
        if key not in groups:
            groups[key] = {"pids": [], "seen": set(), "cands": []}
            order.append(key)
        g = groups[key]
        for pid in ev["post_ids"]:
            if pid not in g["seen"]:
                g["seen"].add(pid)
                g["pids"].append(pid)
        g["cands"].append(ev)

    merged = []
    for key in order:
        g = groups[key]
        best = max(g["cands"], key=lambda e: len(e.get("summary") or ""))
        total = sum(posts_by_id.get(pid, {}).get("comment_count", 0) for pid in g["pids"])
        merged.append({
            **best,
            "post_ids": g["pids"],
            "post_count": len(g["pids"]),
            "total_comments": total,
        })
    merged.sort(key=lambda e: e["total_comments"], reverse=True)
    return merged


def reduce_events(evs: list[dict], posts_by_id: dict) -> list[dict]:
    """二次归并（reduce）：跨块产生的同一事件碎片，用一次小 LLM 调用按语义合并。

    输入只有事件名/摘要（很小），输出 ≤ 输入条数；解析失败或输出异常时
    原样返回输入列表（兜底保证不劣于分块结果，事件数据永不丢失）。
    """
    if len(evs) < 2:
        return evs
    lines = []
    for i, ev in enumerate(evs, 1):
        lines.append(f"{i}. {ev['name']}（{ev['post_count']}帖, {ev['total_comments']}评论）{ev.get('summary', '')[:80]}")
    sys_p = (
        "你是一名太原舆情分析师。下面是同一批帖子分段归组产生的事件清单，"
        "不同分段可能对同一事件产生重复条目。请合并描述同一真实事件（同一人/同一事）的条目，"
        "不同事件保持独立。\n"
        '只输出一个 JSON 对象：{"events":[{"name":"事件名","from":[1,2],'
        '"sentiment":"情感","risk":"风险","summary":"事件摘要","suggestion":"处置建议"}]}。\n'
        "from 是应合并的输入事件编号（从1开始）；不重复的事件 from 只含自己的编号；"
        "name/summary/suggestion 可改写得更准确；不要遗漏任何输入事件。"
    )
    msgs = [{"role": "system", "content": sys_p},
            {"role": "user", "content": "\n".join(lines)}]
    try:
        text = chat(msgs, temperature=0.1, max_tokens=4000)
        data = None
        for s in _balanced_blocks(text, "{"):
            try:
                d = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and isinstance(d.get("events"), list):
                data = d
                break
        if not data:
            return evs
        out = []
        used = set()
        for item in data["events"]:
            if not isinstance(item, dict):
                continue
            idxs = []
            raw = item.get("from", [])
            if isinstance(raw, list):
                for x in raw:
                    try:
                        i = int(x)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= i <= len(evs) and i not in used and i not in idxs:
                        idxs.append(i)
            if not idxs:
                continue
            used.update(idxs)
            base = evs[idxs[0] - 1]
            pids = []
            seen = set()
            for i in idxs:
                for pid in evs[i - 1]["post_ids"]:
                    if pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
            out.append({
                "name": _norm_name(str(item.get("name") or "").strip() or base["name"])[:30],
                "post_ids": pids,
                "post_count": len(pids),
                "total_comments": sum(posts_by_id.get(pid, {}).get("comment_count", 0) for pid in pids),
                "sentiment": (str(item.get("sentiment") or base["sentiment"]))[:10],
                "risk": _norm_risk(item.get("risk") or base.get("risk")),
                "summary": (str(item.get("summary") or base["summary"]))[:200],
                "suggestion": (str(item.get("suggestion") or base["suggestion"]))[:200],
                # reduce 会重起名字，身份要素必须跟着走（2026-12-09），否则落库时
                # 拿不到 ev_type/key_parts，键就丢了。
                **{k: base[k] for k in ("ev_type", "key_parts", "place", "owner")
                   if base.get(k)},
            })
        # 模型遗漏的事件原样保留（数据不丢失）
        for i, ev in enumerate(evs, 1):
            if i not in used:
                out.append(dict(ev))
        out.sort(key=lambda e: e["total_comments"], reverse=True)
        return out
    except Exception as e:
        print(f"[events] reduce 归并失败（{e}），保留分块结果")
        return evs


LEFTOVER_MAX = 160  # 实测 2026-12-03：提到 300 仅多收 2 帖（散帖池本来只有 18 条），无收益  # 散帖兜底归组的输入上限（控 prompt 规模）
# 显著词抽取与 report.py 同口径：剥城市/区划词、火灾家族词归一，避免「都是太原xx」误配
_LEFTOVER_STOP = {"太原", "山西", "迎泽区", "迎泽", "小店区", "小店", "杏花岭",
                  "尖草坪", "万柏林", "晋源", "清徐", "阳曲", "娄烦", "古交"}
_LEFTOVER_SYN = {"大火": "火灾", "起火": "火灾", "着火": "火灾"}


def _salient_terms(text: str) -> set:
    try:
        import jieba
    except ImportError:
        return set()
    return {_LEFTOVER_SYN.get(w, w) for w in jieba.cut(text or "")
            if len(w) >= 2 and w not in _LEFTOVER_STOP
            and not re.match(r"^[0-9a-zA-Z]+$", w)}


def group_leftovers(posts, posts_by_id, covered, max_n=LEFTOVER_MAX):
    """散帖兜底归组（2026-11-10）：把「没进任何事件」的零散帖按原文语义再聚一次。

    动机：主归组只看高互动帖（LIMIT 300）且要求 ≥2 帖才成事件，突发事件刚起势时
    （每条 1 帖、热度个位数）整批漏掉，报告里同一场火被拆成 6 行「单帖」
    （2026-11-08 柳巷火灾爆发夜实测）。这里对散帖补一次语义比较：输入优先用
    analyses.summary（LLM 一行摘要，已去 hashtag/表情噪声，保留地点/当事人/伤亡数字），
    无摘要回退正文；要求「同一地点/同一当事人/同一起事」才归组，宁缺勿滥；
    失败或模型不可用返回 []，散帖照旧单帖展示，不劣于修复前。
    """
    cand = [p for p in posts if p["id"] not in covered]
    if len(cand) < 2:
        return []
    # 候选选择（2026-11-10）：优先「有伴」的帖——与至少另一条散帖共享显著词，才有归组
    # 可能；纯按热度截断会把突发事件的低热帖整批切掉（11-08 火灾 35 帖只进 17 帖）。
    terms = {p["id"]: _salient_terms((p.get("summary") or "") + " " + p["content"])
             for p in cand}
    freq: dict = {}
    for ts in terms.values():
        for t in ts:
            freq[t] = freq.get(t, 0) + 1
    linked_ids = {pid for pid, ts in terms.items() if any(freq[t] >= 2 for t in ts)}
    _heat_key = lambda p: (p["comment_count"] or 0) + (p["liked_count"] or 0)  # noqa: E731
    linked = sorted([p for p in cand if p["id"] in linked_ids], key=_heat_key, reverse=True)
    others = sorted([p for p in cand if p["id"] not in linked_ids], key=_heat_key, reverse=True)
    if len(cand) > max_n:
        print(f"[events] 散帖 {len(cand)} 条（有伴 {len(linked)}），"
              f"取有伴帖 + 高热帖共 {max_n} 条做兜底归组")
    cand = (linked + others)[:max_n]
    lines = []
    for i, p in enumerate(cand, 1):
        gist = p.get("summary") or p["content"][:80]
        lines.append(f"{i}. [id:{p['id']}] 情感:{p['sentiment']} 评论:{p['comment_count']}\n"
                     f"   摘要: {gist[:100]}")
    sys_p = (
        "你是一名太原舆情分析师。下面是采集到的零散帖子清单（每条都没被归入任何事件）。"
        "请找出其中在讨论**同一件真实事件**（同一地点、同一当事人或同一起事故/纠纷）的帖子"
        "（至少 2 帖），把它们归成一个事件。\n"
        "绝大多数帖子互相无关，请宁缺勿滥：只有明显是同一起事时才归组；"
        "仅题材相同（都是火灾、都是投诉）但地点或当事人不同的一律不并。\n"
        "对每个事件给出：事件名（8字内）、帖子 id 列表、主导情感(正面/中性/负面/争议)、"
        "风险等级(高/中/低)、一句话摘要、一条处置建议、责任主体（看不出主体给空字符串）。\n"
        "只输出一个 JSON 对象，不要其他文字：\n"
        '{"events": [{"name": "事件名", "post_ids": ["id1","id2"], "sentiment": "负面", '
        '"risk": "中", "summary": "……", "suggestion": "……", "owner": "……"}]}\n'
        "没有可归组的事件则 events 为空数组。"
    )
    try:
        text = chat([{"role": "system", "content": sys_p},
                     {"role": "user", "content": "\n".join(lines)}],
                    temperature=0.1, max_tokens=3000)
        evs = parse_events(text, {p["id"] for p in cand})
    except Exception as e:  # noqa: BLE001 —— 兜底失败照旧单帖展示
        print(f"[events] 散帖兜底归组失败（{e}），散帖保持单帖展示")
        return []
    # 跨事件抢占去重：一条帖只能属于一个事件；去重后不足 2 帖的事件丢弃
    claimed: set = set()
    out = []
    for ev in evs:
        pids = [pid for pid in ev["post_ids"] if pid not in claimed]
        if len(pids) < 2:
            continue
        claimed.update(pids)
        out.append({
            **ev,
            "post_ids": pids,
            "post_count": len(pids),
            "total_comments": sum(posts_by_id.get(pid, {}).get("comment_count", 0)
                                  for pid in pids),
            "leftover": True,
        })
    out.sort(key=lambda e: e["total_comments"], reverse=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=0,
                    help="近 N 天窗口（不传 --window-start 且 --days 为 0 时默认取当日 00:00）")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--chunk", type=int, default=CHUNK_SIZE)
    ap.add_argument("--window-start", default=None, metavar="'YYYY-MM-DD HH:mm:SS'",
                    help="本地时间窗口起点；不传则默认当日 00:00（与晚报自然日窗口一致）。"
                         "必须等于报告窗口起点，否则 report.py 会判定产物不可用")
    ap.add_argument("--window-end", default=None, metavar="'YYYY-MM-DD HH:mm:SS'",
                    help="窗口终点（开区间）。回填历史日期时必传，否则会把之后各天的帖子也拉进来")
    args = ap.parse_args()

    # 默认窗口 = 当日 00:00（2026-10-27）：旧默认是近 7 天，与晚报自然日窗口不一致，
    # 产物一旦被 report 按「成员须在报告窗口内」过滤就会被裁光（多帖归组假 0）。
    window_start = args.window_start
    if not window_start and not args.days:
        window_start = datetime.now().strftime("%Y-%m-%d 00:00:00")
    window_end = args.window_end
    if window_start and not window_end:
        # 自然日的次日 00:00 作上界；跨日回填也不会串期
        window_end = (datetime.fromisoformat(window_start[:10]) + timedelta(days=1)
                      ).strftime("%Y-%m-%d 00:00:00")

    posts = load_posts(args.days or 7, args.limit, window_start, window_end)
    if not posts:
        print("[events] 无帖子数据")
        return 0

    valid_ids = {p["id"] for p in posts}
    posts_by_id = {p["id"]: p for p in posts}
    chunks = [posts[i:i + args.chunk] for i in range(0, len(posts), args.chunk)]
    win_desc = (f"窗口 {window_start} 起" if window_start
                else f"近 {args.days} 天")
    print(f"[events] 加载 {len(posts)} 帖（{win_desc}），分 {len(chunks)} 块（{args.chunk} 帖/块）调用本地 vLLM 事件归组 ...")

    all_events = []
    failed_chunks = 0
    for ci, ch in enumerate(chunks, 1):
        msgs = build_prompt(ch, ci, len(chunks))
        est_in = _estimate_tokens(msgs[0]["content"] + msgs[1]["content"])
        print(f"[events] 块{ci} 输入估算 ~{est_in} tokens（输出预算 {MAX_OUT_TOKENS}）")
        evs = None
        for attempt in range(ATTEMPTS):
            try:
                text = chat(msgs, temperature=0.2, max_tokens=MAX_OUT_TOKENS)
                evs = parse_events(text, valid_ids)
                break
            except Exception as e:
                print(f"[events] 块{ci}/{len(chunks)} 第{attempt + 1}次失败: {e}")
                time.sleep(1)
        if evs is None:
            failed_chunks += 1
            print(f"[events] 块{ci}/{len(chunks)} 放弃（{len(ch)} 帖未参与归组，其余块不受影响）")
            continue
        print(f"[events] 块 {ci}/{len(chunks)}: {len(ch)} 帖 -> {len(evs)} 事件")
        all_events.extend(evs)

    merged = merge_events(all_events, posts_by_id)
    print(f"[events] 分块结果 {len(merged)} 事件，执行 reduce 跨块归并 ...")
    merged = reduce_events(merged, posts_by_id)
    print(f"[events] 归并后 {len(merged)} 事件")

    # 单帖高热带入（2026-11-06）：LLM 归组只产 ≥2 帖事件，单条高热孤帖（单源突发）
    # 会被整条丢弃。这里把「未被任何事件覆盖、互动热度 ≥ SINGLE_HOT_MIN」的帖补成
    # 单帖事件，标记 single=True；报告侧据此按「单帖」展示，不冒充多帖归组。
    _heat_by_id = {p["id"]: (p["comment_count"] or 0) + (p["liked_count"] or 0)
                   for p in posts}
    _covered = {pid for e in merged for pid in e.get("post_ids", [])}
    _singles = []
    for p in posts:
        if p["id"] in _covered or _heat_by_id[p["id"]] < SINGLE_HOT_MIN:
            continue
        # 属地闸（2026-12-08）：搜索词带「太原」不等于内容属地，外地高热稿（如
        # 「秦皇岛地震」「纽约厨师被打」）评论数轻松破万，会把外地事件塞进太原台账。
        # 只排除明确判为非属地的帖（NULL/1 均放行，兼容未标注的历史数据）。
        if p.get("is_local") == 0:
            continue
        _c = re.sub(r"\s+", " ", p.get("content") or "").strip()
        _singles.append({
            "name": _c[:24] or "高热单帖",
            "post_ids": [p["id"]],
            "post_count": 1,
            "single": True,
            "total_comments": p.get("comment_count") or 0,
            "sentiment": p.get("sentiment") or "",
            "risk": p.get("risk") or "",
            "summary": _c[:120],
            "suggestion": "",
        })
    if _singles:
        print(f"[events] 单帖高热补入 {len(_singles)} 条（热度 ≥ {SINGLE_HOT_MIN}）")
        merged = merged + _singles

    # 散帖兜底归组（2026-11-10）：未被任何事件收编的零散帖按原文语义再聚一次。
    # 11-08 柳巷火灾爆发夜实测：6 条帖子各出一行「单帖」，同一场火在报告里变 6 件。
    _left = group_leftovers(posts, posts_by_id,
                            {pid for e in merged for pid in e.get("post_ids", [])})
    if _left:
        print(f"[events] 散帖兜底归组：{len(_left)} 个事件，"
              f"收编 {sum(e['post_count'] for e in _left)} 帖")
        merged = merged + _left

    # 属地闸（2026-12-16）：此前只在「单帖高热补入」一处拦 is_local=0（2026-12-08），
    # 主归组与散帖兜底两条路径完全没拦——河南滑县食堂、大同兽药猪肉、汾酒男篮这类
    # 成员帖 100% 非属地的事件天天进台账（12 月实测每天 2~7 条）。这里改成在
    # 「进台账之前」统一判定一次，三条路径一视同仁，且不依赖单帖的帖级标记。
    # 判定用事件级地名证据（event_place.event_scope）+ 成员帖占比兜底，口径见该模块。
    merged = _apply_scope_gate(merged, posts_by_id)

    # 生命周期归属（2026-10-27）：把本期归组结果并入事件台账（events / event_posts /
    # event_days）。三级匹配——帖子重叠 > 名称相似 > LLM 语义判定，命中即延续已有事件
    # （保留首次定名与 first_day），否则作为新事件入库。失败不阻断产物落盘，只是本期
    # 报告失去「第 N 天」标注（会按首现处理）。
    run_day = (window_start or datetime.now().strftime("%Y-%m-%d"))[:10]
    try:
        from db import get_conn
        from event_lifecycle import attach_day
        lc = get_conn()
        try:
            # replace_ids：本批加载到、且发布日就是 run_day 的帖，归属按本次结果
            # 整体重挂（2026-12-03 幂等改造）。只在「整日窗口」启用——晚间窗口
            # （前一日 20:00 起）只覆盖前一天的一小段，按它重挂会把上一期日报
            # 的成员误删。不传就退化成只增不减的旧行为。
            _full_day = (window_start or "").endswith("00:00:00") and \
                        (window_end or "").endswith("00:00:00")
            _rep = [p["id"] for p in posts
                    if _full_day and (p.get("published_at") or "")[:10] == run_day] or None
            attach_day(lc, run_day, merged, posts_by_id, replace_ids=_rep)
            # 天气键归位：同台站同灾种按过程链把键日期统一到链首日，
            # 否则同一场天气被拆两条时两边键不同，ev_key 永远促不成合并。
            # 只改键、不改归属（2026-12-09）。
            try:
                from weather_chain import rechain
                st = rechain(lc)
                if st["changed"]:
                    print(f"[events] 天气过程链归位：{st['changed']} 条事件键改到链首日")
            except Exception as exc:  # noqa: BLE001
                print(f"[events] 天气过程链归位失败（不影响归组）: {type(exc).__name__}: {exc}")
        finally:
            lc.close()
        n_new = sum(1 for e in merged if e.get("is_new"))
        print(f"[events] 生命周期归属（{run_day}）：新增 {n_new} 个 · "
              f"延续 {len([e for e in merged if e.get('eid') and not e.get('is_new')])} 个")
    except Exception as exc:  # noqa: BLE001 —— 台账不可用不阻断产物
        print(f"[events] 生命周期归属失败（不影响 events.json）: {type(exc).__name__}: {exc}")

    out = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window_days": args.days if not window_start else None,
        "window_start": window_start,
        "window_end": window_end or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_posts": len(posts),
        "chunks": len(chunks),
        "failed_chunks": failed_chunks,
        "max_tokens_per_chunk": MAX_OUT_TOKENS,
        "events": merged,
    }
    out_path = ROOT / "data" / "events.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # 摘要打印
    print("=" * 70)
    print(f"舆情事件识别: {len(posts)} 帖 -> {len(merged)} 个事件"
          f"（失败块 {failed_chunks}/{len(chunks)}）")
    print("=" * 70)
    for i, ev in enumerate(merged, 1):
        risk_icon = {"高": "[高]", "中": "[中]", "低": "[低]"}.get(ev.get("risk", ""), "[?]")
        life = ("" if ev.get("is_new") is None else
                ("  [新增]" if ev.get("is_new") else f"  [第{ev.get('day_index')}天]"))
        print(f"\n{risk_icon} 事件{i}. {ev['name']}{life}"
              f"  [{ev.get('sentiment', '')} | 风险{ev.get('risk', '')}]")
        print(f"   帖数 {ev['post_count']} / 评论 {ev['total_comments']}")
        print(f"   {ev.get('summary', '')[:100]}")
        print(f"   建议: {ev.get('suggestion', '')[:80]}")
    print(f"\n[events] 已保存 -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
