"""爬取层共享原语（crawl_full / crawl_incremental 共用）。

- 属地词表 / 主题配置 / 平台与评论上限读取
- 时间窗口计算（xlsx L1314-1318 铁律 #1：固定窗口）
- 属地（shudi）/ 主题词命中判定（大小写不敏感子串，与应用层语义一致）
- 新帖剪枝（时间窗口 / AND 逻辑；删帖同步删评论，只增不删）
- 近 7 天热度 Top N（热帖评论刷新用）
- 批次简报 markdown + 邮件推送

设计约束（执行指令 #6/#7/#8 + 铁律）：
- 抓取层零过滤：入库仅按帖子 ID 去重（INSERT OR IGNORE）；
  时间窗口与 AND 剪枝只作用于「本次运行新增」的帖子，
  历史帖子及其全部评论永不触碰（评论跟随帖子，按 ID 去重保留首个）。
- MediaCrawler 无时间过滤 / 无热榜 API：窗口与热度都是后置过滤；
  主题3「本地热榜」用 属地词 + 热度阈值 作为文档化代用（themes.yaml proxy: true）。
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

from db import get_hot_articles, log_run  # noqa: E402
from keyword_utils import load_wordlist, load_wordlib  # noqa: E402

THEMES_PATH = ROOT / "config" / "themes.yaml"
TOPICS_PATH = ROOT / "config" / "topics.yaml"
REPORTS = ROOT / "reports"
LOCK_FILE = ROOT / "logs" / ".crawl.lock"
LOCK_STALE_HOURS = 8.0

# 锁心跳：合法长任务（03:00 全量 3 平台 + 热帖刷新可达 8~12h）期间持续刷新锁文件
# mtime，避免超过 LOCK_STALE_HOURS 后被 15:00 增量误判为 stale 并覆盖 → 双
# MediaCrawler 并行（2026-08-28 P0-3）。进程崩溃/被强杀时守护线程随之终止，
# mtime 停止刷新，锁仍按 8h TTL 兜底过期（行为与旧版一致）。
_HEARTBEAT_INTERVAL = 60.0
_heartbeat_thread: threading.Thread | None = None
_heartbeat_stop = threading.Event()
_lock_started: str | None = None


def _write_lock(label: str, started: str) -> None:
    LOCK_FILE.write_text(
        f"pid={os.getpid()} label={label} started={started} "
        f"last_hb={datetime.now():%Y-%m-%d %H:%M:%S}\n", encoding="utf-8")


def _heartbeat_loop(label: str, started: str) -> None:
    while not _heartbeat_stop.wait(_HEARTBEAT_INTERVAL):
        try:
            _write_lock(label, started)
        except OSError:
            pass  # 锁文件被外部删除：不重试，等下次心跳/正常释放


def acquire_lock(label: str) -> None:
    """运行互斥（计划任务无人值守保护）。

    另一全量/增量爬取仍在运行（锁文件存在且早于 LOCK_STALE_HOURS 内）时
    本次运行直接退出码 3 —— 避免两个 MediaCrawler 并行
    （共用浏览器 user-data-dir 会锁档冲突、SQLite 并写锁冲突）。
    超过阈值的锁文件视为崩溃残留，覆盖之。
    获取成功后启动心跳线程持续刷新 mtime，见 _heartbeat_loop。
    """
    global _heartbeat_thread, _heartbeat_stop, _lock_started
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        try:
            age_h = (time.time() - LOCK_FILE.stat().st_mtime) / 3600.0
        except OSError:
            age_h = 0.0
        if age_h < LOCK_STALE_HOURS:
            sys.stderr.write(
                f"[lock] 已有另一爬取在运行（锁文件 {LOCK_FILE.name} "
                f"{age_h:.1f} 小时前写入），本次运行跳过。\n")
            sys.exit(3)
        print(f"[lock] 锁文件已 {age_h:.1f} 小时（> {LOCK_STALE_HOURS:g}h），"
              f"视为崩溃残留并覆盖")
    _lock_started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _write_lock(label, _lock_started)
    _heartbeat_stop = threading.Event()
    _heartbeat_thread = threading.Thread(
        target=_heartbeat_loop, args=(label, _lock_started), daemon=True)
    _heartbeat_thread.start()


def release_lock() -> None:
    """释放运行互斥（finally 中调用）；文件已被删/被覆盖时静默。幂等。"""
    _heartbeat_stop.set()
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass


# ---------------- 词表与配置 ----------------

def shudi_words() -> list[str]:
    """属地词表（去重后约 106 词）—— 全量爬取与主题3代用的关键词来源。"""
    return load_wordlist("shudi")


def shudi_words_daily(now: datetime | None = None) -> list[str]:
    """属地词「隔天半量」：按日期奇偶把词表拆成两组轮换，单日只搜一半关键词，
    两天覆盖全量（风控降频第三轮，2026-08-29——把单账号单日搜索量砍半）。

    仅用于「搜索关键词」；属地判定 keep_filter 仍用全量 shudi_words()
    （当日只搜了一半，但剪枝不因半量而漏判/误删）。拆分依赖 load_wordlist
    的稳定顺序（文件序，去重后）。
    """
    words = shudi_words()
    n = len(words)
    if n <= 1:
        return words
    now = now or datetime.now()
    half = (n + 1) // 2
    group = 0 if now.toordinal() % 2 == 0 else 1
    subset = words[group * half:(group + 1) * half]
    print(f"[shudi-daily] 隔天轮换 {'偶' if group == 0 else '奇'}日组：{len(subset)}/{n} 词")
    return subset


def load_themes() -> dict:
    """config/themes.yaml → {"settings": {...}, "themes": [{id,name,keywords,platforms,heat_min,proxy,note}]}。
    主题键为 id（T1-T4），yaml 原样透传、不做键名改写——消费方读 id 优先
    （历史 bug：docstring 曾误写 theme_id 致白名单恒不匹配，#35 更正，见运维笔记）。"""
    with open(THEMES_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_topics() -> dict:
    with open(TOPICS_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def platforms_from_topics() -> list[str]:
    return list(load_topics().get("settings", {}).get("platforms", ["wb", "xhs", "dy"]))


def max_comments_from_topics() -> int:
    """全量爬取单帖评论上限（topics.yaml settings.max_comments_per_post，默认 30）。"""
    return int(load_topics().get("settings", {}).get("max_comments_per_post", 30))


# ---------------- 命中判定 ----------------

def _ci(words) -> list[str]:
    """小写去重排序，供子串命中。"""
    return sorted({w.strip().lower() for w in words if w and w.strip()})


def hits_any(text: str, words_ci: list[str]) -> bool:
    if not text:
        return False
    t = text.lower()
    return any(w in t for w in words_ci)


def post_content(row: dict) -> str:
    """属地/主题判定文本 = 帖子正文 content。

    刻意不含 keyword：keyword 只是搜索词（如「太原」「太原曝光」），把搜索词
    当作帖子属地证据会导致全国性热帖被误判为太原属地（2026-08-27 用户反馈的
    「甲醛白菜/交通事故/宁宁和孩子」等非属地帖进入报告即由此而来）。
    """
    return row.get("content") or ""


# ---------------- 属地判定（三档，2026-08-29）----------------
# 背景：本溪消防帖（「滨河路消防救援站」，辽宁）命中属地词「滨河路」误入太原简报——
# 滨河路为全国通名，外地误命中概率高。修复：属地词库（属地兜底词库.txt）按
# 「判定档位」列分三档，逻辑内聚于词库单一文件：
#   ① 强档（城市标准名及别称 + 行政区划 + 官方媒体）：单命中即属地
#      （太原/并州/晋阳/小店区/太原发布…，无歧义）
#   ② 专属档（地标/俗称中判定档位=专属）：单命中即属地
#      （晋祠/汾河/柳巷/钟楼街/晋阳湖/南中环/太钢…，全国唯一或含城市名）
#   ③ 需伴随档（地标/俗称中判定档位=需伴随）：命中 + 同帖出现「城市标准名及别称」
#      才属地（解放路/体育路/城中村/双塔/龙城大街/滨河路…，全国通名或多城同名）
# 判定仅在展示/剪枝层生效（is_shudi_text）；抓取层 shudi_words() 仍为 OR 全量，
# 不因分级而漏抓（抓取靠搜索词召回，判定靠正文证据，2026-08-27 铁律）。
# 已知边界：专属档判定用子串匹配，「钟楼街」会匹配「钟楼街区」（无歧义、方向正确），
# 「汾河」会匹配「汾河水库」/「汾河边」等（均为太原语境、方向正确）。

_SHUDI_TIERS: dict[str, frozenset[str]] | None = None


def _shudi_tiers() -> dict:
    """属地词判定集合（懒加载缓存），从词库「判定档位」+「匹配逻辑」列读取。

    返回 dict，键：
      "city":      城市标准名及别称（强档中子类=城市标准名及别称的词，小写集合）
      "strong":    单命中即属地（匹配逻辑含「单独命中」或档位=强）
      "exclusive": 单命中即属地（档位=专属且匹配逻辑非「与X共现」）
      "paired":    需伴随档（匹配逻辑=「与X共现」或档位=需伴随）
      "pair_anchors": 伴随锚点集（从匹配逻辑列解析的具体伴随目标词 + city 档）
    需伴随档命中时须同帖命中 pair_anchors 中任一词才判属地；
    默认伴随目标为 city 档（城市标准名及别称），匹配逻辑列可声明具体词列表
    （如「太原/并州/晋阳」）覆盖之。
    """
    global _SHUDI_TIERS
    if _SHUDI_TIERS is not None:
        return _SHUDI_TIERS
    city: set[str] = set()
    strong: set[str] = set()
    exclusive: set[str] = set()
    paired: set[str] = set()
    pair_anchors: set[str] = set()
    for e in load_wordlib("shudi"):
        w = (e["word"] or "").strip().lower()
        tier = (e.get("judgment_tier") or "").strip()
        logic = (e.get("match_logic") or "").strip()
        cat = (e.get("category") or "").strip()
        if not w:
            continue
        # 判定档位为主，匹配逻辑列作覆盖：
        # 词库「匹配逻辑」列对全部 109 词统一写「单独命中即全量抓取（OR）」
        # ——这是抓取层语义（搜索召回，OR 全量），不改变判定层档位；
        # 仅当匹配逻辑声明「与X共现」时才覆盖档位 → 需伴随档（X=伴随目标）。
        if logic.startswith("与") and "共现" in logic:
            paired.add(w)
            target = logic[1:].split("共现")[0].strip()
            if target == "城市标准名及别称":
                pass  # 默认伴随 city 档
            elif target:
                # 具体词列表（/、,，分隔）→ 各自成为伴随锚点
                for t in re.split(r"[/、,，]", target):
                    t = t.strip().lower()
                    if t:
                        pair_anchors.add(t)
        elif tier == "强":
            strong.add(w)
            if cat == "城市标准名及别称":
                city.add(w)
        elif tier == "专属":
            exclusive.add(w)
        elif tier == "需伴随":
            paired.add(w)
        else:
            # 未标注档位/逻辑（旧词库兼容）：按子类兜底
            if cat == "城市标准名及别称":
                strong.add(w)
                city.add(w)
            elif cat in ("行政区划", "官方媒体与政务账号"):
                strong.add(w)
            else:
                exclusive.add(w)
    # city 档词默认也是伴随锚点（「城市标准名及别称」即伴随目标）
    pair_anchors |= city
    _SHUDI_TIERS = {"city": frozenset(city), "strong": frozenset(strong),
                    "exclusive": frozenset(exclusive), "paired": frozenset(paired),
                    "pair_anchors": frozenset(pair_anchors)}
    return _SHUDI_TIERS


def is_shudi_text(text: str) -> bool:
    """帖子正文是否太原属地（三档判定，正文 content 为唯一证据，搜索词不作证据）。

    - 命中强档（城市名/别称、行政区划、官方媒体，匹配逻辑=单独命中）→ 属地
    - 命中专属档地标词（晋祠/汾河/柳巷/钟楼街/晋阳湖/南中环/太钢…）→ 属地
    - 仅命中需伴随档词（解放路/体育路/城中村/双塔/龙城大街/滨河路…）→
      须同帖命中伴随锚点（城市标准名及别称 或 匹配逻辑列声明的具体词）才属地
    三档划分由词库「判定档位」+「匹配逻辑」列声明（属地兜底词库.txt），
    逻辑内聚于单一文件。口径与 report.py 展示层、批次简报预警层一致（共用本函数）；
    2026-08-29 本溪帖事故后引入（原 _SHUDI_WEAK 弱信号集被本逻辑覆盖）。
    """
    if not text:
        return False
    t = text.lower()
    tiers = _shudi_tiers()
    if any(w in t for w in tiers["strong"]):
        return True
    if any(w in t for w in tiers["exclusive"]):
        return True
    if any(w in t for w in tiers["paired"]):
        return any(a in t for a in tiers["pair_anchors"])
    return False


def heat_of(row: dict) -> int:
    """热度 = 点赞 + 评论 + 转发（posts 表字段口径，与 get_hot_articles 一致）。"""
    return (int(row.get("liked_count") or 0) + int(row.get("comment_count") or 0)
            + int(row.get("share_count") or 0))


# ---------------- 时间窗口 ----------------

# xlsx L1314-1318：full [前日03:00,今日03:00)≈(now-24h,now)；
# 15 [今日03:00,今日15:00)≈(now-12h,now)，接在 03:00 全量之后（08-27 降频改为单批）
# 10 [前日22:00,今日10:00)≈(now-12h,now)；16 [今日10:00,16:00)；22 [今日16:00,22:00)。【10/16/22 已停用】
WINDOW_HOURS = {"full": 24, "15": 12, "10": 12, "16": 6, "22": 6}


def window_for(batch: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """固定窗口（铁律 #1）。batch ∈ full/15/10/16/22（10/16/22 已停用，仅保留 15）。"""
    if batch not in WINDOW_HOURS:
        raise ValueError(f"未知窗口类型: {batch}（可选 full/10/16/22）")
    now = now or datetime.now()
    return now - timedelta(hours=WINDOW_HOURS[batch]), now


# ---------------- 新帖与剪枝 ----------------

def all_post_ids(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM posts")}


def new_post_ids(conn, snapshot: set[str]) -> list[str]:
    return sorted(all_post_ids(conn) - snapshot)


def prune_posts(conn, new_ids: list[str], start: datetime, end: datetime,
                keep_filter=None) -> dict:
    """剪枝不合规的「本次新增」帖子（时间窗口 / AND 条件），删帖同步删其评论。

    只触碰 new_ids（本次运行新增），历史帖子与既有评论永不触碰（铁律 #2/#8）。
    keep_filter: fn(post_row dict) -> bool；None 时仅时间窗口过滤。
    published_at 为 None 的帖子无法验证窗口 → 按出窗处理（严格窗口）。
    返回 {"kept", "dropped_window", "dropped_filter"}。
    """
    if not new_ids:
        return {"kept": 0, "dropped_window": 0, "dropped_filter": 0}
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    kept = dw = df = 0
    drop: list[str] = []
    for pid in new_ids:
        row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
        if row is None:
            continue
        d = dict(row)
        pa = d.get("published_at")
        if not (pa is not None and s <= pa < e):
            drop.append(pid)
            dw += 1
            continue
        if keep_filter is not None and not keep_filter(d):
            drop.append(pid)
            df += 1
            continue
        kept += 1
    for pid in drop:
        conn.execute("DELETE FROM comments WHERE post_id=?", (pid,))
        conn.execute("DELETE FROM posts WHERE id=?", (pid,))
    conn.commit()
    print(f"[prune] 新增帖 {len(new_ids)}: 保留 {kept} | 出窗删 {dw} | AND 不满足删 {df}")
    return {"kept": kept, "dropped_window": dw, "dropped_filter": df}


# ---------------- 热帖刷新 ----------------

def hot_items_by_platform(conn, per_platform: int = 30, days: int = 7,
                          min_hot: int = 100) -> dict[str, list[str]]:
    """近 7 天热度 Top N（每平台）→ {platform: [id_or_url, ...]}。

    wb/dy 用裸帖子 ID（posts.id 去平台前缀）；xhs 用完整笔记 URL（无 URL 则跳过并提示）。
    """
    arts = get_hot_articles(conn, days=days, min_hot=min_hot)
    per: dict[str, list[str]] = {}
    skipped_xhs_nourl = 0
    for a in arts:
        pf = a["platform"]
        if len(per.get(pf, [])) >= per_platform:
            continue
        raw_id = str(a["id"])
        suffix = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
        if pf == "xhs":
            if not a.get("url"):
                skipped_xhs_nourl += 1
                continue
            per.setdefault(pf, []).append(a["url"])
        else:
            per.setdefault(pf, []).append(suffix)
    if skipped_xhs_nourl:
        print(f"[hot] xhs 有 {skipped_xhs_nourl} 条热帖缺 URL，跳过 detail 直采")
    return per


# ---------------- 批次简报 ----------------

def window_stats(conn, start: datetime, end: datetime) -> dict:
    """窗口内帖子/评论统计（简报用，含历史运行入库的帖子）。"""
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    posts = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at < ?",
        (s, e)).fetchone()["c"]
    comments = conn.execute(
        """SELECT COUNT(*) c FROM comments c JOIN posts p ON c.post_id = p.id
           WHERE c.published_at >= ? AND c.published_at < ?""",
        (s, e)).fetchone()["c"]
    per_pf = {r["platform"]: r["c"] for r in conn.execute(
        """SELECT platform, COUNT(*) c FROM posts
           WHERE published_at >= ? AND published_at < ? GROUP BY platform""",
        (s, e))}
    return {"posts": posts, "comments": comments, "per_platform": per_pf}


def top_warnings(conn, start: datetime, end: datetime, limit: int = 10) -> list[dict]:
    """窗口内负面预警（warnings ∧ 窗口帖）Top N，按热度降序。

    只保留「正文命中属地词」的帖（is_shudi_text，与晚报 _is_shudi 口径一致），
    避免全国性帖因命中场景+负面词混入批次简报的负面预警（2026-08-28 核查发现）。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT w.scene_word, w.neg_word, w.scene_category, w.neg_category,
                   p.id, p.platform, p.content, p.url,
                   (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                    +COALESCE(p.share_count,0)) AS heat
           FROM warnings w JOIN posts p ON p.id = w.post_id
           WHERE p.published_at >= ? AND p.published_at < ?
           ORDER BY heat DESC, p.published_at DESC""",
        (s, e)).fetchall()
    out = []
    for r in rows:
        if not is_shudi_text(r["content"] or ""):
            continue
        d = dict(r)
        d["content"] = (r["content"] or "")[:40]
        out.append(d)
        if len(out) >= limit:
            break
    return out


# ---------------- 事件聚合（事件维度，LLM 语义归组） ----------------

PF_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音"}


def _cell(v) -> str:
    """markdown 表格单元格：去换行、转义竖线。"""
    return re.sub(r"[\r\n]+", " ", str(v or "")).replace("|", "∣")


def _ts_disp(ts) -> str:
    """时间显示 'MM-DD HH:MM'（库内为 'YYYY-MM-DD HH:MM:SS' 本地时间字符串）。"""
    s = str(ts or "")
    if len(s) >= 16:
        return f"{s[5:10]} {s[11:16]}"
    return s[:10] or "-"


def window_events(conn, start: datetime, end: datetime,
                  top_n: int = 80) -> list[dict] | None:
    """窗口内帖子做事件归组：热度 Top top_n 帖一次本地 vLLM 调用，
    把「多篇稿件讨论同一事件」合并为一个事件；数值（热度/平台/时间）全部用 DB 实测重算。

    返回：
    - 事件列表（可为空）：每项含 name/sentiment/risk/summary/suggestion/heat/
      post_count/platforms/first_ts/posts（posts 为 DB 行 dict，含 url）；
    - None：窗口帖数不足 2，或 LLM 调用/解析失败 —— 调用方按逐帖降级展示，
      绝不阻断批次简报。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    total_n = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at < ?",
        (s, e)).fetchone()["c"]
    rows = conn.execute(
        """
        SELECT p.id, p.platform, p.keyword, p.content, p.url,
               p.comment_count, p.liked_count, p.share_count, p.published_at,
               a.sentiment, a.risk, a.topic
        FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
        WHERE p.published_at >= ? AND p.published_at < ?
        ORDER BY (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                  +COALESCE(p.share_count,0)) DESC, p.published_at DESC
        LIMIT ?""", (s, e, top_n)).fetchall()
    if len(rows) < 2:
        return []
    by_id: dict[str, dict] = {}
    posts = []
    for r in rows:
        d = dict(r)
        d["content"] = re.sub(r"\s+", " ", d.get("content") or "").strip()[:120]
        d["sentiment"] = d.get("sentiment") or "未知"
        d["risk"] = d.get("risk") or "未知"
        by_id[d["id"]] = d
        posts.append(d)
    valid_ids = set(by_id)
    try:
        from events import build_prompt, parse_events
        from llm import chat
        text = chat(build_prompt(posts, 1, 1), temperature=0.2, max_tokens=4000)
        evs = parse_events(text, valid_ids)
    except Exception as exc:
        print(f"[brief][events] 事件归组不可用，降级逐帖展示: {exc}")
        return None
    out = []
    for ev in evs:
        members = [by_id[i] for i in ev.get("post_ids", []) if i in by_id]
        if len(members) < 2:
            continue
        out.append({
            "name": str(ev.get("name") or "未命名事件")[:30],
            "sentiment": str(ev.get("sentiment") or ""),
            "risk": str(ev.get("risk") or ""),
            "summary": str(ev.get("summary") or ""),
            "suggestion": str(ev.get("suggestion") or ""),
            "heat": sum(heat_of(m) for m in members),
            "post_count": len(members),
            "platforms": "·".join(sorted({PF_NAME.get(m["platform"], m["platform"])
                                          for m in members})),
            "first_ts": min(str(m.get("published_at") or "") for m in members),
            "posts": members,
        })
    out.sort(key=lambda x: x["heat"], reverse=True)
    if total_n > top_n:
        print(f"[brief][events] 窗口内 {total_n} 帖，取热度 Top {top_n} 参与归组")
    return out


# 风控/登录失败标记（与 collect_social._RISK_MARKERS 同口径；此处内联避免循环导入）。
# 命中即说明该平台本次运行受风控/登录失效影响，简报需显式标注（否则只有 rc 码，
# 邮件里看不出「xhs 是 461 风控挂的」）。
_BRIEF_RISK_MARKERS = ("461", "216", "blocked", "captcha", "登录已过期", "datafetcherror")


def _pf_risk_marker(platform: str) -> str | None:
    """扫描该平台 crawl.log 最近一次运行段，返回首个风控/登录标记；未见返回 None。"""
    log_path = ROOT / "logs" / f"{platform}_crawl.log"
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    sep = f"crawl {platform} ====="
    idx = text.rfind(sep)
    seg = (text[idx:] if idx != -1 else text).lower()
    for m in _BRIEF_RISK_MARKERS:
        if m in seg:
            return m
    return None


def build_batch_brief(conn, batch: str, start: datetime, end: datetime,
                      crawl_stats: dict, prune: dict, hot_stats: dict,
                      app_stats: dict | None = None,
                      events: list[dict] | None = None) -> str:
    """批次简报 markdown（DB 为主；事件聚合为 LLM 可选，None 时降级逐帖）。

    crawl_stats: {platform: {rc, new_posts, new_comments}}（本次运行）
    prune: prune_posts 返回（仅对本次新增生效）
    hot_stats: {platform: {ids, rc, new_posts, new_comments}} 或 {}（增量批次无热帖刷新）
    app_stats: run_application_layer 返回 或 None
    events: window_events 返回（事件 dict 列表）；None = LLM 不可用 → 标注降级
    """
    ws = window_stats(conn, start, end)
    pf_names = {"wb": "微博", "xhs": "小红书", "dy": "抖音"}
    L: list[str] = []
    L.append(f"# 舆情爬取批次简报 · {batch} 点批次")
    L.append("")
    L.append(f"> 窗口 **[{start:%Y-%m-%d %H:%M}, {end:%Y-%m-%d %H:%M})**（固定窗口，铁律 #1）")
    L.append("> 抓取层零损失：仅对本次运行新增帖子做窗口/AND 剪枝；历史帖子与全部评论永不删除。")
    L.append("")
    L.append("## 爬取与入库（本次运行）")
    L.append("")
    L.append("| 平台 | 爬取状态 | 新增帖子 | 新增评论 |")
    L.append("|---|---|---|---|")
    for pf, s in crawl_stats.items():
        rc = "OK" if s.get("rc") == 0 else f"退出码 {s.get('rc')}"
        risk = _pf_risk_marker(pf)
        if risk:
            rc = f"⚠️ 风控/登录标记：`{risk}`" + (f"（退出码 {s.get('rc')}）" if s.get("rc") != 0 else "")
        L.append(f"| {pf_names.get(pf, pf)} | {rc} | {s.get('new_posts', 0)} | {s.get('new_comments', 0)} |")
    if not crawl_stats:
        L.append("| - | （未爬取） | - | - |")
    L.append("")
    L.append(f"剪枝（仅新增 {sum(s.get('new_posts', 0) for s in crawl_stats.values())} 帖）："
             f"保留 {prune.get('kept', 0)} | 出窗删 {prune.get('dropped_window', 0)} "
             f"| AND 不满足删 {prune.get('dropped_filter', 0)}")
    L.append("")
    L.append("## 窗口统计（库内，含历史运行）")
    L.append("")
    per = " ｜ ".join(f"{pf_names.get(k, k)} {v}" for k, v in sorted(ws["per_platform"].items())) or "无"
    L.append(f"- 窗口内帖子 **{ws['posts']}** 条（{per}）")
    L.append(f"- 窗口内相关评论 **{ws['comments']}** 条")
    L.append("")
    # ---- 事件聚合（事件维度：LLM 把多帖同事件合并；数值以 DB 实测重算） ----
    L.append("## 事件聚合（窗口内，多帖同事件合并）")
    L.append("")
    if events is None:
        L.append("> ⚠️ LLM 事件归组本次不可用（服务未启动/调用失败），其余章节仍按逐帖展示。")
        L.append("")
    elif not events:
        L.append("窗口内未发现多帖同事件。")
        L.append("")
    else:
        L.append("| # | 事件 | 情感 | 风险 | 帖数 | 平台 | 总热度 | 摘要 |")
        L.append("|---|------|------|------|------|------|--------|------|")
        for i, ev in enumerate(events[:10], 1):
            L.append(f"| {i} | {_cell(ev['name'])} | {_cell(ev['sentiment'])} "
                     f"| {_cell(ev['risk'])} | {ev['post_count']} "
                     f"| {_cell(ev['platforms'])} | {ev['heat']} | {_cell(ev['summary'])} |")
        L.append("")
        for i, ev in enumerate(events[:5], 1):
            L.append(f"**事件 {i} · {ev['name']}**（{ev['post_count']} 帖 · "
                     f"总热度 {ev['heat']} · 首发 {_ts_disp(ev['first_ts'])}）")
            L.append("")
            if ev.get("summary"):
                L.append(f"> {ev['summary']}")
                L.append("")
            L.append("| 源帖 | 平台 | 发布时间 | 热度 | 内容摘录 | 链接 |")
            L.append("|------|------|----------|------|----------|------|")
            for p in sorted(ev["posts"], key=heat_of, reverse=True):
                link = f"[打开]({p['url']})" if p.get("url") else "-"
                L.append(f"| {pf_names.get(p['platform'], p['platform'])} "
                         f"| {_ts_disp(p.get('published_at'))} | {heat_of(p)} "
                         f"| {_cell(p.get('content') or '')[:40]} | {link} |")
            if ev.get("suggestion"):
                L.append("")
                L.append(f"> 建议: {ev['suggestion']}")
            L.append("")
    if hot_stats:
        L.append("## 7 天热帖评论增量刷新")
        L.append("")
        L.append("| 平台 | 直采 | 新增帖子 | 新增评论 |")
        L.append("|---|---|---|---|")
        for pf, s in hot_stats.items():
            rc = "OK" if s.get("rc") == 0 else f"退出码 {s.get('rc')}"
            L.append(f"| {pf_names.get(pf, pf)} | {s.get('ids', 0)} 条（{rc}） "
                     f"| {s.get('new_posts', 0)} | {s.get('new_comments', 0)} |")
        L.append("")
    warns = top_warnings(conn, start, end)
    L.append(f"## 负面预警（场景词 ∧ 负面信号词，窗口内 Top {len(warns)}）")
    L.append("")
    if warns:
        L.append("| 场景词 | 负面词 | 场景/负面类别 | 平台 | 热度 | 帖子 |")
        L.append("|---|---|---|---|---|---|")
        for w in warns:
            content = (w["content"] or "").replace("|", "/").replace("\n", " ")
            link = f"[链接]({w['url']})" if w["url"] else "-"
            cats = f"{w['scene_category'] or '-'}/{w['neg_category'] or '-'}"
            L.append(f"| {w['scene_word']} | {w['neg_word']} | {cats} "
                     f"| {pf_names.get(w['platform'], w['platform'])} | {w['heat']} "
                     f"| {content[:30]}… {link} |")
    else:
        L.append("（无）")
    L.append("")
    if app_stats:
        L.append("## 应用层（入库后处理）")
        L.append("")
        L.append(f"- 处理帖子 {app_stats.get('posts', 0)}：热点话题 {app_stats.get('hot_topic', 0)} "
                 f"| 场景 {app_stats.get('scene', 0)} | 类别 {app_stats.get('category', 0)}")
        L.append(f"- 负面预警（AND）{app_stats.get('warnings', 0)} 条 / "
                 f"{app_stats.get('warn_posts', 0)} 帖")
        L.append("")
    L.append(f"_生成时间 {datetime.now():%Y-%m-%d %H:%M:%S} · 太原舆情监测系统_")
    return "\n".join(L)


def push_batch_brief(conn, batch: str, start: datetime, end: datetime,
                     crawl_stats: dict, prune: dict, hot_stats: dict,
                     app_stats: dict | None = None, send: bool = True) -> Path:
    """生成简报 → 写 reports/ → （可选）邮件推送 → 记 runs 日志。返回文件路径。"""
    # 事件聚合（1 次 LLM 调用）：失败/服务不可用返回 None → 简报标注降级逐帖，绝不阻断批次
    events = None
    try:
        events = window_events(conn, start, end)
    except Exception as exc:
        print(f"[brief] 事件归组异常，降级逐帖展示: {exc}")
    md = build_batch_brief(conn, batch, start, end, crawl_stats, prune, hot_stats,
                           app_stats, events=events)
    REPORTS.mkdir(exist_ok=True)
    date_str = start.strftime("%Y-%m-%d")
    path = REPORTS / f"{date_str}-{batch}点批次-简报.md"
    path.write_text(md, encoding="utf-8")
    print(f"[brief] 已生成 {path}")
    log_run(conn, "brief",
            f"{batch}点 窗口={start:%m-%d %H:%M}~{end:%m-%d %H:%M} "
            f"新增={sum(s.get('new_posts', 0) for s in crawl_stats.values())} "
            f"保留={prune.get('kept', 0)} 出窗={prune.get('dropped_window', 0)} "
            f"AND删={prune.get('dropped_filter', 0)}")
    if send:
        import notify
        notify.send_report(f"太原舆情爬取批次简报 {batch} 点 {start:%m-%d %H:%M}", md)
        print("[brief] 邮件已推送")
    return path
