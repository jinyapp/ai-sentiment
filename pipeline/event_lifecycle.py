# -*- coding: utf-8 -*-
"""事件生命周期：把「每次报告临时聚类出来的一堆名字」变成「有稳定 id、跨天延续的事件」。

## 为什么要这个模块（2026-10-27）

旧口径下 `events.py` 每跑一次，都在当期窗口的帖子上重新做一次 LLM 聚类，事件名由模型
临时起，产物 `events.json` 每次整文件覆盖。于是：

- 同一件真实事件每天换一个名字出现，读者看到的是「每天都是新热点」；
- 事件当天没有新帖就整条消失（晋祠银杏 10-25 只有 4 帖 → 10-25 晚报里彻底不见，
  10-26 又冒出来，且换了名字）；
- 报告无法回答「前天那件事今天怎么样了」——而这是舆情研判最常问的问题。

本模块补的正是这一层：**事件是跨天存在的对象**，归组只是给它添成员。

## 归属判定（三级，从强到弱）

1. **帖子重叠**：本期事件的成员帖里有帖子已挂在某个已有事件下 → 直接认定同一事件。
   覆盖「同一天重跑归组」「跨期重复收录」两种幂等场景，最强证据。
2. **名称相似**：事件名归一化后做字符二元组 Jaccard + difflib 相似度，取最高且过阈值者。
   覆盖「同一事件换了措辞但保留了关键实体」（如「晋祠银杏观赏」/「晋祠连理银杏观赏热潮」）。
3. **LLM 语义判定**：剩下的候选（新事件 vs 近 7 天未结事件）一次性交给本地模型判断
   「是不是同一件真实的事」。覆盖名称毫无字符交集的场景（如「#太原发布特色赏秋点位#」
   与「晋祠连理银杏观赏热潮」）。一次小调用，输入只有事件名 + 摘要首句，几十行文本。

三级都判不上的，才作为新事件入库。**宁可不合并，也不错合并**：错合并会把两件不相干的
事拼成一条，热度虚高且无法拆分；漏合并只是多一条记录，下一天还有机会靠帖子/名称捞回来。

## 状态机

- `active`  当日有新帖 → 本期热点，进 TOP 榜
- `cooling` 当日无新帖但近 COOL_DAYS 天内有 → 仍在延续，进「事件延续追踪」
- `closed`  超过 COOL_DAYS 天无新帖 → 已平息，不再出现在报告里
  再次出现新帖时自动回到 active（由 refresh 重算，不特殊处理 revived）

## 用法

    from event_lifecycle import attach_day
    attach_day(conn, "2026-10-27", events, posts_by_id)   # events 就地补 eid/first_day/days

作为脚本回填历史（逐日跑，依赖 events.json 或直接传 --from-json）：

    python pipeline/event_lifecycle.py --rebuild      # 从 event_posts 重算全部聚合与状态
    python pipeline/event_lifecycle.py --show 2026-10-27
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "sentiment.db"

COOL_DAYS = 3        # 超过 N 天无新帖判 closed（不进报告）
# 重大事件不该「3 天不响就消失」：按风险分级延长观察期（2026-12-11 11·8 火灾实例，
# 14 死事件在 12-08 大屏上整条不见了）。只在判 closed 时用，active/cooling 口径不变。
COOL_DAYS_BY_RISK = {"高": 14, "中": 5, "低": 3}
RISK_RANK = {"低": 1, "中": 2, "高": 3}
RISK_HIGH = 0.7        # 0.0-1.0 分数换算成等级的阈值（analysis.risk 的口径）
RISK_MID = 0.4


def norm_risk(value) -> str:
    """把任意 risk 输入归一到「高/中/低」（2026-12-11）。

    背景：analyses.risk 是 0.0-1.0 的分数，events.risk 是三值枚举。原代码
    `str(item.get("risk") or base["risk"])[:10]` 在模型没给枚举值时会直接把分数
    当等级写进去，库里有 0.1/0.2/0.75 这种脏值。脏值的杀伤不在显示——它在
    `_cool_days()` 里查不到，静默退回 COOL_DAYS(3 天)，观察期被砍掉大半；
    在 `_absorb` 的「风险取更高」里也永远排最低。所以这里必须归一。

    未知输入一律归「低」，宁可少给观察期也不凭空拔高。
    """
    s = str(value or "").strip()
    if s in RISK_RANK:
        return s
    try:
        f = float(s)
    except (TypeError, ValueError):
        return "低"
    if f >= RISK_HIGH:
        return "高"
    if f >= RISK_MID:
        return "中"
    return "低"


def _cool_days(risk: str | None) -> int:
    return COOL_DAYS_BY_RISK.get(str(risk or "").strip(), COOL_DAYS)
LOOKBACK_DAYS = 7    # 只与近 N 天有过动静的事件比对（更老的靠 LLM 也难判，且易错合并）
NAME_STRONG = 0.92   # 名称几乎相同 → 直接认定同一事件
NAME_WEAK = 0.60     # 名称部分相似 → 必须再过一道证据（同 owner，或字符二元组高度重合）
NAME_MATCH = NAME_WEAK   # 兼容旧引用
NAME_DISPLAY = 0.55  # 仅用于出报时把当天事件挂到生命周期账上（只影响展示，不写库）
BATCH_SIM_LO = 0.35  # 批内语义互判的送审下限（实测：7 天 122 条事件出 6 簇，最多 5 条）
BATCH_LLM_MAX = 5    # 一批里最多几条一起送互判（再多模型容易串行，收益也低）
DROP = "_drop_after_batch"    # 批内互判后被并入别人的条目，出参时剔除
# 气象/灾害类型词：两个名称各含不同的类型词 → 判为不同事件，LLM 说要合也不合。
# 2026-12-07 实测：把「太原大风蓝色预警 / 太原市发布大雾黄色预警 / 山西发布沙尘蓝色预警 /
# 山西9市发布大风蓝色预警」四条一起送审，模型把大风与沙尘合了——预警句式高度模板化，
# 模型会顺着「都是省气象台的蓝色预警」推成一场天气过程。类型词是硬事实，用它一票否决。
EVENT_TYPES = ("大风", "沙尘", "大雾", "雾霾", "霾", "暴雨", "暴雪", "寒潮", "高温",
               "雷电", "冰雹", "道路结冰", "霜冻", "干旱", "台风", "洪水", "山洪")
WEAK_BIGRAM = 0.55   # 弱档第二证据：二元组 Jaccard 下限
LLM_MAX_NEW = 25     # LLM 判定时每侧最多送多少条（控 token）
LLM_MAX_CAND = 30

# 后续/复发（2026-12-09）：同一起事件隔几天再起一波，名称几乎一样、还带「及后续」
# 这种尾巴，但中间停了几天。弱档要求 gap<=1 天接不住，会把它肢解成两条独立事件
# （12-08 的「太原金屋大厦火灾及后续」vs 11-26 起、12-01 收尾的「太原金屋大厦火灾」，
# 累计 229 帖被劈成 6 帖的新事件）。
FOLLOWUP_DAYS = 30
# 周期性/常驻话题（2026-12-09）：这类名字里的「专名」其实是话题模板，同一模板
# 一个月能出现好几次而每次都是不同的事——大风蓝色预警、流感流行提示、高速管控、
# 医疗纠纷、交通事故频发。回测近七周，不加这道闸门会多出 7 例误并。
_RECUR_WORDS = ("预警", "提示", "通知", "通告", "管控", "管制", "频发", "纠纷", "整治",
                "排查", "演练", "天气", "气象", "限行", "停水", "停电", "检修", "招聘",
                "开学", "放假", "社保", "医保", "缴费")
# 判专名时剔掉的通用词：剩下 >=3 字才算「同一座楼/同一家单位」这种硬证据。
_GENERIC_TOKENS = ("太原市", "太原", "山西省", "山西", "小店区", "小店", "区", "市", "县",
                   "街道", "社区", "火灾", "事故", "爆炸", "坍塌", "中毒", "车祸", "案件",
                   "通报", "后续", "事件", "情况", "关注", "救援", "处置", "调查", "现场",
                   "发生", "引发", "受伤", "遇难", "死亡", "伤亡", "人员", "视频", "曝光",
                   "网民", "网友", "回应", "官方", "发布", "进展", "处理", "隐患")


# --------------------------------------------------------------------------- 基础工具

def _heat(p) -> int:
    """互动热度（与 report._heat / crawl_common.heat_of 同口径）。"""
    try:
        return int(p["liked_count"] or 0) + int(p["comment_count"] or 0) + int(p["share_count"] or 0)
    except (KeyError, TypeError, IndexError):
        return 0


DEDUP_HEAT = True      # 同指纹只计一次热度（2026-12-11）


def _fp(p) -> str:
    try:
        return str(p["content_hash"] or "")
    except (KeyError, IndexError, TypeError):
        return ""


def dedup_heat(rows) -> int:
    """事件热度：同一段正文被多号搬运只算一次，取组内最高值（2026-12-11）。

    实测近 30 天转载重复占 7.64%，但集中在热点上——金屋火灾 222 帖里有 96 条是同文，
    马拉松事件 35 帖只剩 6 条独立内容。旧口径按帖累加，等于把搬运量当关注度。

    取「组内最高」而不是「组内第一条」：一条被大量转发的通报，其原始帖互动数最高，
    这才是真实关注度；取第一条会受采集顺序影响，不可复现。
    """
    if not DEDUP_HEAT:
        return sum(_heat(r) for r in rows)
    best: dict[str, int] = {}
    plain = 0
    for r in rows:
        h = _heat(r)
        fp = _fp(r)
        if not fp:
            plain += h
            continue
        if h > best.get(fp, -1):
            best[fp] = h
    return plain + sum(best.values())


def uniq_count(rows) -> int:
    """去重后的帖数（同指纹算一条）。用于报道加权，不替换展示用的真实帖数。"""
    if not DEDUP_HEAT:
        return len(rows)
    seen: set[str] = set()
    n = 0
    for r in rows:
        fp = _fp(r)
        if fp:
            if fp in seen:
                continue
            seen.add(fp)
        n += 1
    return n


def _day_of(ts: str | None, fallback: str) -> str:
    """时间戳 → YYYY-MM-DD（DB 里 ISO 带 T 与空格两种格式都有，统一前 10 位）。"""
    s = str(ts or "").strip()
    return s[:10] if len(s) >= 10 and s[4] == "-" else fallback


def _norm(s: str) -> str:
    """事件名归一化：去 #、话题符号、标点、空白，只留文字与数字。"""
    s = str(s or "")
    s = re.sub(r"[#＃【】\[\]（）()「」《》<>·,，。！!？?：:、/\\|~—\-_*\"'“”‘’]", "", s)
    return re.sub(r"\s+", "", s)


def _bigrams(s: str) -> set[str]:
    s = _norm(s)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


def name_sim(a: str, b: str) -> float:
    """名称相似度：字符二元组 Jaccard 与 difflib 相似度取均值（短中文串上更稳）。"""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:                  # 完全相同先给 1.0，不能被子串规则压到 0.85
        return 1.0
    if na in nb or nb in na:      # 一方是另一方的子串（「晋祠银杏」⊂「晋祠银杏观赏热潮」）
        return 0.85
    ba, bb = _bigrams(na), _bigrams(nb)
    jac = len(ba & bb) / max(len(ba | bb), 1)
    return round((jac + difflib.SequenceMatcher(None, na, nb).ratio()) / 2, 4)


def _keywords(ev: dict) -> list[str]:
    """事件主题词：从成员帖标题里抽专名短语（2026-12-04 改）。

    旧实现从 name+summary 按 2-6 字盲切，切出来全是「引发公众对城」这种半句残片，
    拿去检索整片误命中。新实现见 textnorm.extract_keywords：jieba 名词短语合并 +
    文档频率，留被多条帖共同提到的真专名（「金屋大厦」「丸子黑作坊」）。
    """
    try:
        from textnorm import extract_keywords
    except ImportError:                       # 以包方式导入时
        from .textnorm import extract_keywords
    texts = [str(p.get("content") or "")[:80] for p in (ev.get("posts") or [])][:60]
    if not texts:
        texts = [f"{ev.get('name', '')} {ev.get('summary', '')}"]
    return extract_keywords(texts, str(ev.get("name") or ""))


# --------------------------------------------------------------------------- 读候选

def candidates(conn: sqlite3.Connection, day: str) -> list[dict]:
    """近 LOOKBACK_DAYS 天有过成员帖、尚未 closed、且在该日之前已出现的事件。

    `first_day <= day` 这条不能少：按日回填时若库里已有更晚日期的事件，往前回填会
    把它们当成候选，把 10-26 才发生的事挂到 10-24 上（时间倒流）。
    """
    since = (date.fromisoformat(day) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    rows = conn.execute(
        """SELECT * FROM events
            WHERE last_day >= ? AND first_day <= ?
            ORDER BY last_day DESC, id DESC""",
        (since, day[:10])).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- 三级匹配

def _match_by_posts(conn: sqlite3.Connection, post_ids: list[str],
                    cand_ids: set[int], ev_key: str | None = None) -> int | None:
    """帖子重叠：成员帖已挂在某事件下 → 同一事件（取重叠最多者）。

    身份键闸门（2026-12-09）：两边键都存在且不同，说明是两件确定不同的事，
    哪怕共享一条转发帖也不许并——这是整条链路最靠前、原本毫无闸门的一道。
    """
    ids = [p for p in post_ids if p]
    if not ids:
        return None
    qm = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT event_id, COUNT(*) c FROM event_posts
             WHERE post_id IN ({qm}) GROUP BY event_id ORDER BY c DESC LIMIT 8""",
        ids).fetchall()
    for r in rows:
        eid = int(r["event_id"])
        if cand_ids and eid not in cand_ids:
            continue
        if ev_key:
            row = conn.execute("SELECT ev_key FROM events WHERE id=?", (eid,)).fetchone()
            ckey = row["ev_key"] if row else None
            if ckey and ckey != ev_key:
                continue
        return eid
    return None


def _potential_key(ev: dict, day: str | None = None) -> str | None:
    """算出这条待归属事件的身份键（不落库），供匹配阶段做否决用。"""
    try:
        from evkeys import build as _evbuild
    except ImportError:
        from .evkeys import build as _evbuild
    try:
        return _evbuild(ev, day).get("ev_key")
    except Exception:  # noqa: BLE001 —— 键算不出来就不表态
        return None


# 机构实体（2026-12-08）：判「两条事件是不是同一件事」。只收有专名的单位，
# 整词 ≥5 字——「公司」两字太泛，命中它会把全城讨薪并成一条。
_ENT_RE = re.compile(
    r"[\u4e00-\u9fa5A-Za-z0-9]{2,14}?"
    r"(?:公司|集团|事务所|工程队|项目部|合作社)")


def story_ents(*texts) -> set[str]:
    """从若干文本里抽机构实体（整词 ≥5 字）。"""
    out: set[str] = set()
    for t in texts:
        for m in _ENT_RE.finditer(str(t or "")):
            s = m.group(0)
            if len(s) >= 5:
                out.add(s)
    return out


def _match_by_entity(ev: dict, cands: list[dict], day: str | None = None,
                     gap_days: int = 3) -> int | None:
    """同机构实体 → 同一件事（2026-12-08）。

    12-07 的教训：「小店区农民工讨薪」（5 帖）与「农民工实名讨薪」（2 帖）名称
    相似度不够，被建成了两条事件，台账里各算各的生命周期，跨期统计双计。两条
    都提到「北京升运建筑公司」，按实体就能接住。加 3 天时间窗，避免半年前同一家
    公司的另一起纠纷被并进来。
    """
    ents = story_ents(ev.get("name"), ev.get("summary"))
    if not ents:
        return None
    best, best_n = None, 0
    for c in cands:
        if _accident_conflict(ev.get("name"), c.get("name"),
                              ev.get("summary"), c.get("summary"),
                              ev.get("place"), c.get("place")):
            continue                     # 同一小区/同一品牌物业的另一起事故不算同一件
        if day:
            try:
                gap = (date.fromisoformat(day[:10])
                       - date.fromisoformat(str(c.get("last_day"))[:10])).days
            except (ValueError, TypeError):
                gap = 0
            if gap > gap_days:
                continue
        ce = story_ents(c.get("name"), c.get("name_latest"), c.get("summary"),
                        c.get("keywords"))
        n = len(ents & ce)
        if n:
            # 实体只是必要条件（2026-12-08 补）：12-07 重跑时 560「太原初雪清雪
            # 除冰」把暴雪预警、物业收费、公园打人等 9 条不相干事件按「同实体」
            # 全吸进来，帖数从 208 虚增到 597。加名字二元组下限，把「同一个城市 +
            # 同一个高频词」挡在外面，只认标题真在讲同一件事的。
            _ja = _bigram_jac(str(ev.get("name") or ""), str(c.get("name") or ""))
            if _ja < 0.12:
                n = 0
        if n > best_n:
            best, best_n = int(c["id"]), n
    return best


def _bigram_jac(na: str, nb: str) -> float:
    ba, bb = _bigrams(na), _bigrams(nb)
    return len(ba & bb) / max(len(ba | bb), 1)


def _second_evidence(ev: dict | None, cand: dict, na: str, day: str | None) -> bool:
    """弱档第二证据：同一个责任主体，或名称二元组高度重合；且时间上要接得上。

    单独一条都不够——「山西发布沙尘蓝色预警」和「山西9市发布大风蓝色预警」同属省气象台，
    名称也有「山西…发布…蓝色预警」的影子，但那是两场不同的天气。所以弱档只用来接住
    「同一件事换了个说法」（长治博物馆胡人陶俑文创 / 长治胡人陶俑文创），
    并且要求候选事件在该日之前一天内还在延续，跨太久的一律交给 LLM 或另建。
    """
    if day:
        try:
            gap = (date.fromisoformat(day[:10]) - date.fromisoformat(cand["last_day"])).days
        except (ValueError, KeyError, TypeError):
            gap = 0
        if gap > 1:
            return False
    o1 = str((ev or {}).get("owner") or "").strip()
    o2 = str(cand.get("owner") or "").strip()
    if o1 and o2 and o1 == o2:
        return True
    return _bigram_jac(na, _norm(cand.get("name"))) >= WEAK_BIGRAM


def _shared_proper(a: str, b: str) -> str:
    """两个事件名的最长公共片段，剥掉通用词后还剩什么。

    只用最长公共子串，不用集合交集——「太原」两字几乎每条都有，
    交集算出来的专名全是噪声。剥剩 >=3 字才当作「同一座楼/同一家单位」。
    """
    import difflib
    na, nb = _norm(a), _norm(b)
    sm = difflib.SequenceMatcher(None, na, nb, autojunk=False)
    best = ""
    for blk in sm.get_matching_blocks():
        seg = na[blk.a:blk.a + blk.size]
        if len(seg) > len(best):
            best = seg
    for g in _GENERIC_TOKENS:
        best = best.replace(g, "")
    return best


# 事故类事件的「同城不同场」闸门（2026-12-09）：
# 12-09 用户发现 3·28「金屋大厦火灾」名下混进了 11·08「豪生国际酒店（柳巷）火灾」
# 的家属悼念帖。事故名几乎都长成「太原+某楼+火灾」，名称相似度算不出差别，
# 而 357 的摘要里写着「金屋大厦（豪生国际公寓）」，连模型都被同一个楼名带偏。
# 判据：两条都含事故词，却没有任何 ≥3 字的非通用专名重合（不同楼、不同街）→
# 一定是两场事故，不许走名称/实体/模型归并。
_ACCIDENT_WORDS = ("火灾", "火情", "起火", "爆炸", "坍塌", "中毒", "泄漏", "踩踏")


def _accident_conflict(name_a, name_b, sum_a=None, sum_b=None,
                       place_a=None, place_b=None) -> bool:
    """两条事件名是不是「同城不同场」的事故（模型/规则都不该把它们并到一起）。

    两条判据取并集（2026-12-09 补地点判据）：
    1) 两边区县都认得出来、却不在同一个区县 → 一定是两场事故（金屋大厦在小店区
       亲贤北街、豪生国际公寓在迎泽区柳巷街道，旧逻辑只比名字，看不出来）；
       区县优先取事件表的 place 字段（模型归组时给的），没有再从名称/摘要里抽；
    2) 名字除通用词外没有任何 ≥3 字专名重合 → 不同楼/不同街，也是两场。
    """
    a, b = _norm(str(name_a or "")), _norm(str(name_b or ""))
    if not any(w in a for w in _ACCIDENT_WORDS):
        return False
    if not any(w in b for w in _ACCIDENT_WORDS):
        return False
    try:
        from event_place import districts as _districts
    except ImportError:  # 作为包导入时
        from .event_place import districts as _districts
    da = _districts(a, sum_a, place_a)
    db = _districts(b, sum_b, place_b)
    if da and db:
        if not (da & db):
            return True
        # 同一个区：名字有包含关系（「X火灾」↔「X火灾及后续」）就放行，
        # 其余仍要求 ≥3 字专名重合——同区两栋楼的两起火灾仍然是两件事。
        if a and b and (a in b or b in a):
            return False
    return len(_shared_proper(a, b)) < 3


def _followup_candidates(conn: sqlite3.Connection, day: str) -> list[dict]:
    """近 FOLLOWUP_DAYS 天出现过的全部事件，含已 closed 的。

    candidates() 只回 7 天内、且要求 last_day 在窗口里；「停了几天又起来」的事件
    正好落在窗口外，所以后续匹配单独查一份更宽的名单。
    """
    since = (date.fromisoformat(day) - timedelta(days=FOLLOWUP_DAYS)).isoformat()
    rows = conn.execute(
        """SELECT * FROM events
            WHERE last_day >= ? AND first_day <= ?
            ORDER BY last_day DESC, id DESC""",
        (since, day[:10])).fetchall()
    return [dict(r) for r in rows]


def _match_followup(ev: dict, conn: sqlite3.Connection, day: str,
                    exclude: set[int] | None = None) -> int | None:
    """后续/复发：名称高度相似 + 共享专名 → 并回原事件。

    门槛比名称弱档严（0.75 + 专名 >=3 字），因为允许的间隔从 1 天放到 30 天：
    没有专名兜底的话，「太原某小区电动车起火」这种模板名会和一个月前的另一起火灾串上。
    """
    name = str(ev.get("name") or "")
    if not name:
        return None
    if any(w in name for w in _RECUR_WORDS):
        return None          # 周期性话题，同名不同场次，交给 LLM 或各建一条
    exclude = exclude or set()
    best, best_s = None, 0.0
    for c in _followup_candidates(conn, day):
        cid = int(c["id"])
        if cid in exclude:
            continue
        s = name_sim(name, c["name"])
        if s < 0.75:
            continue
        if len(_shared_proper(name, c["name"])) < 3:
            continue
        if s > best_s:
            best, best_s = c, s
    return int(best["id"]) if best else None


def _recur_conflict(name: str, cand: dict, day: str | None) -> bool:
    """周期性模板名的「同名不同期」闸门（2026-12-09）。

    「太原大风蓝色预警」这类名字是话题模板，不是身份标识：同一个标题一个月能有
    好几次，每次是不同的一场天气。名称相似度对它们毫无区分力——完全同名 sim=1.0，
    旧逻辑走强档直接并进上一期，两场天气就被算成一场（用户 12-09 指出）。
    判据取「名称含周期词」+「与候选事件断档 >1 天」，与弱档第二证据的时间要求一致：
    同一场过程连续报道时 last_day 会跟着走，gap 不会超过 1 天。
    """
    if not day:
        return False
    if not any(w in str(name or "") for w in _RECUR_WORDS):
        return False
    try:
        gap = (date.fromisoformat(day[:10]) - date.fromisoformat(str(cand["last_day"])[:10])).days
    except (ValueError, KeyError, TypeError):
        return False
    return gap > 1


def _match_by_name(name: str, cands: list[dict], ev: dict | None = None,
                   day: str | None = None) -> int | None:
    """名称匹配，两档：≥0.92 直接认定；0.60~0.92 需要第二证据。低于 0.60 不碰。

    2026-12-07 改：原来单一阈值 0.55，比同批内去重的 0.92 松一倍——同一次归组里
    「长治博物馆胡人陶俑文创走红」和「长治胡人陶俑文创」被判不合并、双双入库，
    换个批次重跑却会被 0.55 合并，行为不可预测。现在两处用同一套分档。
    """
    na = _norm(name)
    best_weak, best_sim = None, 0.0
    for c in cands:
        if _accident_conflict(name, c["name"], (ev or {}).get("summary"), c.get("summary"),
                              (ev or {}).get("place"), c.get("place")):
            continue                     # 同城不同场的事故：名称再像也不并
        if _recur_conflict(name, c, day):
            continue                     # 周期性模板名且断档：同名也不是同一场
        s = name_sim(name, c["name"])
        if s >= NAME_STRONG:
            return int(c["id"])
        if s >= NAME_WEAK and s > best_sim:
            best_weak, best_sim = c, s
    if best_weak is not None and _second_evidence(ev, best_weak, na, day):
        return int(best_weak["id"])
    return None


def _llm_judge(new_events: list[dict], cands: list[dict]) -> dict[int, int]:
    """LLM 语义判定：{新事件序号(0起): 已有事件 id}。

    只判「是不是同一件真实的事」，不做任何数值推断。解析失败/模型不可用 → 返回 {}，
    调用方全部按新事件处理（宁可多一条记录，也不错合并）。

    分批（2026-10-27 实测教训）：15 条新事件 × 21 个候选一次性送模型、max_tokens=800，
    模型会先写解释再输出、JSON 被截断 → 解析失败 → 静默返回 {}，于是全部当成新事件
    （现象：晋祠银杏 10-24 与 10-26 各占一行，等于没连上）。改为 8 条/批、1200 token，
    并打印每批命中数，让「判定没生效」可见而不是静默。
    """
    if not new_events or not cands:
        return {}
    try:
        from llm import chat
    except Exception:
        return {}
    olds = "\n".join(
        f"O{i}. {c['name']}（{c['summary'][:60] if c.get('summary') else '无摘要'}；"
        f"首现 {c['first_day']}）"
        for i, c in enumerate(cands[:LLM_MAX_CAND], 1))
    sys_p = (
        "你是太原舆情分析师的助手。下面是【旧清单】系统已登记、仍在延续的舆情事件，"
        "和【新清单】今天从帖子中新归组出来的事件。\n"
        "请判断新清单里每一条，是否就是旧清单里的某一条（同一件真实发生的事，"
        "只是标题措辞或报道角度不同）。注意：\n"
        "1) 指向同一个人物/同一地点/同一事件主体才算同一条；\n"
        "2) 同一大类但不同具体事件（两起不同的火灾、两场不同的演唱会）不算同一条；\n"
        "   同一栋楼、同一品牌物业在不同时间发生的两起事故（例：3·28 金屋大厦火灾 "
        "与 11·08 豪生酒店火灾）是两件事；旧清单摘要里提到同一个楼名，不能作为"
        "判同一条的依据；\n"
        "3) 拿不准就不配对。\n"
        '只输出 JSON，不要任何解释文字：{"pairs":[{"new":1,"old":3}]}；'
        '没有配对就输出 {"pairs":[]}。'
    )
    out: dict[int, int] = {}
    BATCH = 8
    for off in range(0, len(new_events), BATCH):
        batch = new_events[off:off + BATCH]
        news = "\n".join(
            f"N{i}. {e.get('name', '')}（{(e.get('summary') or '无摘要')[:60]}）"
            for i, e in enumerate(batch, 1))
        try:
            text = chat([{"role": "system", "content": sys_p},
                         {"role": "user", "content": f"【旧清单】\n{olds}\n\n【新清单】\n{news}"}],
                        temperature=0.0, max_tokens=1200)
        except Exception as exc:  # noqa: BLE001 —— 判定不可用不阻断入库
            print(f"[lifecycle] LLM 判定不可用，按新事件处理: {exc}")
            continue
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text).strip())
        try:
            data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        except Exception:
            print(f"[lifecycle] LLM 判定输出无法解析（{len(batch)} 条按新的处理）: "
                  f"{str(text)[:100]}")
            continue
        hits = 0
        for pr in (data.get("pairs") or []):
            if not isinstance(pr, dict):
                continue
            try:
                ni, oi = int(pr.get("new")), int(pr.get("old"))
            except (TypeError, ValueError):
                continue
            if 1 <= ni <= len(batch) and 1 <= oi <= len(cands):
                _ne, _ol = batch[ni - 1], cands[oi - 1]
                if _accident_conflict(_ne.get("name"), _ol.get("name"),
                                     _ne.get("summary"), _ol.get("summary"),
                                     _ne.get("place"), _ol.get("place")):
                    # 模型被同一个楼名带偏（2026-12-09 金屋/豪生实例）：直接驳回
                    print(f"[lifecycle] 驳回事故配对：{_ne.get('name')} × {_ol.get('name')}")
                    continue
                out.setdefault(off + ni - 1, int(cands[oi - 1]["id"]))
                hits += 1
        print(f"[lifecycle] LLM 判定 批次{off // BATCH + 1}: {len(batch)} 条 → 命中 {hits}")
    return out


# --------------------------------------------------------------------------- 落库

def _member_rows(conn: sqlite3.Connection, post_ids: list[str]) -> list[sqlite3.Row]:
    ids = [p for p in post_ids if p]
    if not ids:
        return []
    qm = ",".join("?" * len(ids))
    return conn.execute(
        f"""SELECT id, platform, published_at, liked_count, comment_count, share_count
              FROM posts WHERE id IN ({qm})""", ids).fetchall()


def _recompute(conn: sqlite3.Connection, eid: int, run_day: str,
               ev: dict | None = None) -> None:
    """按 event_posts 重算某事件的聚合字段与状态，并重建它的 event_days 快照。"""
    rows = conn.execute(
        """SELECT ep.day d, p.published_at, p.liked_count, p.comment_count, p.share_count,
                  p.content_hash
             FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id = ?""", (eid,)).fetchall()
    if not rows:
        # 归属被摘空的孤儿事件（2026-12-03 单一归属改造后可能出现）：不能留着旧
        # 数字继续被报告引用，置零并关停；event_days 快照一并清掉，否则回溯仍能读到。
        conn.execute(
            """UPDATE events SET posts_total=0, heat_total=0, heat_peak=0,
                      status='closed', updated_at=? WHERE id=?""",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), eid))
        conn.execute("DELETE FROM event_days WHERE event_id=?", (eid,))
        conn.commit()
        return
    by_day: dict[str, list] = {}
    for r in rows:
        d = r["d"] or _day_of(r["published_at"], run_day)
        by_day.setdefault(d, []).append(r)
    days = sorted(by_day)
    first_day, last_day = days[0], days[-1]
    posts_total = sum(len(v) for v in by_day.values())   # 事实帖数，含转载，不去重
    heat_total = sum(dedup_heat(v) for v in by_day.values())   # 热度按指纹去重
    heat_peak = max(dedup_heat(v) for v in by_day.values())
    pub = sorted(str(r["published_at"] or "") for r in rows if r["published_at"])
    first_seen = pub[0] if pub else f"{first_day} 00:00:00"
    last_seen = pub[-1] if pub else f"{last_day} 00:00:00"
    gap = (date.fromisoformat(run_day) - date.fromisoformat(last_day)).days
    _r = (ev or {}).get("risk")
    if _r is None:
        _row = conn.execute("SELECT risk FROM events WHERE id=?", (eid,)).fetchone()
        _r = _row["risk"] if _row else None
    status = "active" if last_day >= run_day else ("cooling" if gap <= _cool_days(_r) else "closed")

    # 新证据补强（2026-11-10 加 ≥2 帖护栏）：单帖事件不覆盖既有事件的表述——
    # 实测「忧患意识真的能救命」这类 1 帖事件被台账匹配到大事件后，把 name_latest
    # 改成了自己的标题，报告「本期表述」变成一句无关的口水话。
    if ev and len(ev.get("post_ids") or []) >= 2:
        conn.execute(
            """UPDATE events
                  SET name_latest=?, sentiment=COALESCE(NULLIF(?,''), sentiment),
                      risk=COALESCE(NULLIF(?,''), risk),
                      summary=CASE WHEN LENGTH(COALESCE(?,'')) > LENGTH(COALESCE(summary,''))
                                   THEN ? ELSE summary END,
                      suggestion=COALESCE(NULLIF(?,''), suggestion),
                      platforms=COALESCE(?, platforms)
                WHERE id=?""",
            (_norm_event_name(ev.get("name") or "")[:30], str(ev.get("sentiment") or ""),
             str(ev.get("risk") or ""), str(ev.get("summary") or ""),
             str(ev.get("summary") or ""), str(ev.get("suggestion") or ""),
             str(ev.get("platforms") or "") or None, eid))
    # 责任主体（2026-10-27 P2-3）：成员帖 analyses.owner 多数票为准（实证），
    # LLM 归组时给的事件级 owner 兜底（语义）；都没有时保留旧值不抹掉。
    orows = conn.execute(
        """SELECT a.owner o, count(*) n
             FROM event_posts ep JOIN analyses a ON a.post_id = ep.post_id
            WHERE ep.event_id = ? AND a.owner IS NOT NULL AND TRIM(a.owner) != ''
            GROUP BY a.owner ORDER BY n DESC, o LIMIT 3""", (eid,)).fetchall()
    vote_owner = orows[0]["o"].strip()[:30] if orows else None
    llm_owner = str((ev or {}).get("owner") or "").strip()[:30] or None
    owner = vote_owner or llm_owner
    conn.execute(
        """UPDATE events
              SET first_seen=?, last_seen=?, first_day=?, last_day=?, active_days=?,
                  posts_total=?, heat_total=?, heat_peak=?, status=?, updated_at=?,
                  owner=COALESCE(?, owner)
            WHERE id=?""",
        (first_seen, last_seen, first_day, last_day, len(days), posts_total,
         heat_total, heat_peak, status, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         owner, eid))
    # 逐日快照：回溯生成历史报告时按 day 取 as-of，不能只看 events 的「当前」状态。
    # 有成员帖的那一天，该事件当天必然是 active（当天确实有新内容进来）；
    # 「无新帖的冷却日」不落行，由 as_of() 用 last_active 与 COOL_DAYS 推算 gap。
    # 先清后建（2026-12-03）：成员被摘走后旧的累积快照必须一起消失，否则回溯
    # 到那天仍读到「累计 220」这种已经不成立的数。
    conn.execute("DELETE FROM event_days WHERE event_id=?", (eid,))
    cum_p = cum_h = 0
    for d in days:
        _rows = by_day[d]
        cum_p += len(_rows)
        cum_h += dedup_heat(_rows)
        conn.execute(
            """INSERT INTO event_days(event_id, day, new_posts, cum_posts, day_heat, cum_heat, status)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(event_id, day) DO UPDATE SET
                 new_posts=excluded.new_posts, cum_posts=excluded.cum_posts,
                 day_heat=excluded.day_heat, cum_heat=excluded.cum_heat,
                 status=excluded.status""",
            (eid, d, len(_rows), cum_p, dedup_heat(_rows), cum_h, "active"))
    conn.commit()
    # 地点（2026-12-09）：模型归组时给的 place 优先；没有就用规则从名称/摘要/关键词抽，
    # 只填空值——已有人工值（override）与模型值都不覆盖。
    try:
        from event_place import label as _place_label
    except ImportError:
        from .event_place import label as _place_label
    if ev and str(ev.get("place") or "").strip():
        conn.execute(
            "UPDATE events SET place=? WHERE id=? AND (place IS NULL OR TRIM(place)='')",
            (str(ev["place"]).strip()[:40], eid))
        conn.commit()
    _prow = conn.execute("SELECT name, summary, keywords, place FROM events WHERE id=?",
                         (eid,)).fetchone()
    if _prow and not str(_prow["place"] or "").strip():
        _guess = _place_label(_prow["name"], _prow["summary"], _prow["keywords"])
        if _guess:
            conn.execute("UPDATE events SET place=? WHERE id=?", (_guess, eid))
            conn.commit()
    # 事件级属地（2026-12-16）：每次重算都判定一次，place/名称稳定后结果就稳定。
    # 只在「能判出来」时写（1 或 0），判不出保持原值——不把 NULL 盖成 NULL，
    # 也不把已有人工判定冲掉（override 在下面的 _apply_ov 里最后盖回）。
    _scope = _judge_scope(conn, eid)
    if _scope is not None:
        conn.execute("UPDATE events SET scope=? WHERE id=?", (_scope, eid))
        conn.commit()
    # 人工改判覆盖（2026-12-09）：上面按模型结果改写过的字段，若治理台有人工值，
    # 在这里盖回去。放在最后，重跑多少次都不会把人工判断冲掉。
    try:
        from event_alias import apply_overrides as _apply_ov
    except ImportError:
        from .event_alias import apply_overrides as _apply_ov
    _apply_ov(conn, eid)


def _judge_scope(conn: sqlite3.Connection, eid: int) -> int | None:
    """判单个事件的属地（1 太原 / 0 外地 / None 判不出）。

    两级：先看事件自身的地点证据（名称/place），判不出才看成员帖——
    「一条太原帖都没有」才判外地，只要有就放行。口径与 events._apply_scope_gate
    同源（都调 event_place），避免两处各写一套规则。
    """
    try:
        from event_place import event_scope, event_scope_by_posts, LOCAL, NONLOCAL
        from fiction_event_gate import is_fiction_event
    except ImportError:
        from .event_place import event_scope, event_scope_by_posts, LOCAL, NONLOCAL
        from .fiction_event_gate import is_fiction_event
    row = conn.execute(
        "SELECT name, IFNULL(name_latest,'') nl, IFNULL(place,'') p, "
        "IFNULL(summary,'') s, IFNULL(keywords,'') k "
        "FROM events WHERE id=?", (eid,)).fetchone()
    if not row:
        return None
    v = event_scope(row["name"], row["p"], row["s"], row["k"], row["nl"])
    # 2026-12-17 剧情伪事件闸：event_scope 判属地（本该放行）时复核整个事件
    # 是不是影视短剧冒充真实事件（822 型）。不碰「外地」判定。
    if v == LOCAL:
        fp = [dict(r) for r in conn.execute(
            "SELECT IFNULL(p.content,'') content, IFNULL(p.nickname,'') nickname "
            "FROM event_posts ep JOIN posts p ON p.id=ep.post_id WHERE ep.event_id=?",
            (eid,)).fetchall()]
        meta = " ".join(str(row[k] or "") for k in ("name", "nl", "s", "k"))
        bad, why = is_fiction_event(meta, fp)
        if bad:
            return NONLOCAL
    if v is not None:
        return v
    st = conn.execute(
        """SELECT COALESCE(p.is_local,-9) f, COUNT(*) n
             FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id=? GROUP BY 1""", (eid,)).fetchall()
    loc = sum(r["n"] for r in st if r["f"] == 1)
    non = sum(r["n"] for r in st if r["f"] == 0)
    return event_scope_by_posts(loc, non)


def _norm_event_name(name) -> str:
    """事件名统一规范化（2026-12-04）：见 textnorm.normalize_name。"""
    try:
        from textnorm import normalize_name
    except ImportError:
        from .textnorm import normalize_name
    return normalize_name(name) or str(name or "")[:30]


def _unique_name(conn: sqlite3.Connection, nm: str, day: str) -> str:
    """同名事件去重（2026-12-09）：台账里已有同名时给新事件补日期后缀。

    「太原大风蓝色预警」「太原交通事故频发」这类模板名每月都出现，名称相似度又
    极高，跨月会并存两条一模一样的名字（实测 #8/#244、#198/#516），报告和台账
    里没法区分是哪一次。补「（11月8日）」既不破坏原名，又能一眼分开。
    """
    row = conn.execute("SELECT id FROM events WHERE name=? LIMIT 1", (nm[:30],)).fetchone()
    if not row:
        return nm[:30]
    try:
        d = date.fromisoformat(day[:10])
        tag = f"（{d.month}月{d.day}日）"
    except (ValueError, TypeError):
        return nm[:30]
    alt = (nm[:28] + tag)[:30]
    if conn.execute("SELECT id FROM events WHERE name=? LIMIT 1", (alt,)).fetchone():
        alt = (nm[:26] + tag + f"#{day[5:7]}{day[8:10]}")[:30]
    return alt


def _insert_event(conn: sqlite3.Connection, day: str, ev: dict,
                  members: list[sqlite3.Row]) -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pub = sorted(str(r["published_at"] or "") for r in members if r["published_at"])
    days = sorted({_day_of(r["published_at"], day) for r in members})
    heat = dedup_heat(members)
    platforms = "·".join(sorted({str(r["platform"] or "") for r in members if r["platform"]}))
    _nm = _unique_name(conn, _norm_event_name(ev.get("name") or "未命名事件"), day)
    # 身份字段（2026-12-09 第一步）：只写不判。老事件 ev_key 为空，不会参与任何
    # 判定；这里写入的键只用于统计「按 key 会并/会拆多少」，判定链路暂不读取。
    try:
        from evkeys import build as _evbuild
    except ImportError:
        from .evkeys import build as _evbuild
    k = _evbuild(ev, day)
    cur = conn.execute(
        """INSERT INTO events(name, name_latest, sentiment, risk, summary, suggestion,
                              keywords, platforms, first_seen, last_seen, first_day, last_day,
                              active_days, posts_total, heat_total, heat_peak, status,
                              owner, place, ev_type, ev_key, ev_place, ev_key_parts,
                              merge_policy, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_nm[:30], _nm[:30],
         str(ev.get("sentiment") or ""), norm_risk(ev.get("risk")),
         str(ev.get("summary") or ""), str(ev.get("suggestion") or ""),
         json.dumps(_keywords(ev), ensure_ascii=False), platforms,
         pub[0] if pub else f"{day} 00:00:00", pub[-1] if pub else f"{day} 00:00:00",
         days[0], days[-1], len(days), len(members), heat, heat, "active",
         str(ev.get("owner") or "").strip()[:30] or None,
         (str(ev.get("place") or "").strip()[:40] or None),
         k["ev_type"], k["ev_key"], k["ev_place"], k["ev_key_parts"],
         k["merge_policy"], now, now))
    eid = int(cur.lastrowid)
    for r in members:
        conn.execute("INSERT OR IGNORE INTO event_posts(event_id, post_id, day) VALUES (?,?,?)",
                     (eid, r["id"], _day_of(r["published_at"], day)))
    conn.commit()
    return eid


def _norm_name(s) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _absorb(target: dict, ev: dict) -> None:
    """把 ev 并进 target（保留 target 的名称、顺序与情绪判断）。

    成员帖取并集、摘要取更长、评论取 max 防共享帖双计、风险取更高、owner 空则补。
    """
    seen = set(target.get("post_ids") or [])
    for pid in ev.get("post_ids") or []:
        if pid not in seen:
            seen.add(pid)
            target.setdefault("post_ids", []).append(pid)
    target["post_count"] = len(target.get("post_ids") or [])
    if len(str(ev.get("summary") or "")) > len(str(target.get("summary") or "")):
        target["summary"] = ev.get("summary")
    target["total_comments"] = max(
        int(target.get("total_comments") or 0), int(ev.get("total_comments") or 0))
    if RISK_RANK.get(norm_risk(ev.get("risk")), 0) > RISK_RANK.get(norm_risk(target.get("risk")), 0):
        target["risk"] = norm_risk(ev.get("risk"))
    if not str(target.get("owner") or "").strip() and str(ev.get("owner") or "").strip():
        target["owner"] = ev.get("owner")
    # 身份要素随批内合并带走（2026-12-09）：keeper 若没给类型/要素，用被并的那条
    # 补上，否则合并后落库时键就没了。反过来不覆盖 keeper 已有的值。
    for f in ("ev_type", "key_parts", "place"):
        if not target.get(f) and ev.get(f):
            target[f] = ev.get(f)


def premerge_batch(events: list[dict], day: str | None = None) -> list[dict]:
    """同批内去重（2026-11-16，2026-12-07 改分档）：三级匹配只对台账查重，同批两个条目
    彼此不查——LLM 块产出的事件与单帖/散帖兜底产出的同名事件会双双 `_insert_event`，
    台账里同一天出现两条「太原降租通知」（206/222）就是这里漏的。
    规则与跨批一致：成员帖重叠 ≥1 或名称 ≥0.92 → 合并；名称 0.60~0.92 且同 owner → 合并；
    其余不碰。合并保留先出现者（post_ids 并集、摘要取更长、评论取 max 防共享帖双计）。
    """
    out: list[dict] = []
    for ev in events:
        target = None
        name = _norm_name(ev.get("name"))
        for keep in out:
            ov = len(set(ev.get("post_ids") or []) & set(keep.get("post_ids") or []))
            sim = name_sim(ev.get("name") or "", keep.get("name") or "")
            same_owner = (str(ev.get("owner") or "").strip() != "" and
                          str(ev.get("owner") or "").strip() == str(keep.get("owner") or "").strip())
            if ov >= 1 or sim >= NAME_STRONG or (sim >= NAME_WEAK and same_owner):
                target = keep
                break
        if target is None:
            out.append(ev)
            continue
        _absorb(target, ev)
    return out


def _batch_clusters(events: list[dict]) -> list[list[int]]:
    """批内可能重复的簇：名称相似度 ≥BATCH_SIM_LO 或成员帖重叠的条目并成一簇。

    先用便宜规则把 O(n²) 的候选收敛到少数几簇，再让 LLM 判——不筛就送，15 条事件
    就是 105 对，token 和串行风险都不划算。
    """
    n = len(events)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for i in range(n):
        pi = set(map(str, events[i].get("post_ids") or []))
        for j in range(i + 1, n):
            if pi & set(map(str, events[j].get("post_ids") or [])):
                union(i, j)
                continue
            if name_sim(events[i].get("name") or "", events[j].get("name") or "") >= BATCH_SIM_LO:
                union(i, j)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return [g for g in groups.values() if len(g) >= 2]


def _type_conflict(a: str, b: str) -> bool:
    """两个名称各含不同的气象/灾种类型词 → 必是两件事（一票否决 LLM 的合并建议）。"""
    ta = {t for t in EVENT_TYPES if t in (a or "")}
    tb = {t for t in EVENT_TYPES if t in (b or "")}
    return bool(ta and tb and not (ta & tb))


def _split_no_conflict(events: list[dict], idx: list[int]) -> list[list[int]]:
    """按类型词冲突拆组：模型给的组里若有互斥类型，按顺序拆成互不冲突的子组。"""
    subs: list[list[int]] = []
    for x in idx:
        for sub in subs:
            if not any(_type_conflict(events[x].get("name") or "",
                                      events[y].get("name") or "") for y in sub):
                sub.append(x)
                break
        else:
            subs.append([x])
    return [s for s in subs if len(s) >= 2]


def _llm_judge_batch(events: list[dict], clusters: list[list[int]]) -> None:
    """批内语义互判，把同一件真实发生的事就地并到序号最小者身上（2026-12-07 加）。

    同批去重只能比名称，名称差得远的两条（「太原通报一小区燃气泄漏」「万柏林区
    居民楼燃气爆燃」）永远碰不上，结果同一天同一件事在台账里占两行，热度被摊薄、
    二次发酵检测也看不见。这里只问一句「哪些是同一件事」，判不出来就各自留着。
    """
    if not clusters:
        return
    try:
        from llm import chat
    except Exception:
        return
    sys_p = (
        "你是太原舆情分析师的助手。下面几条是同一天从帖子中新归组出来的事件，可能有重复。\n"
        "把指向同一件真实发生的事的条目合成一组：同一个人物、同一地点、同一事件主体才算；"
        "同一大类里的不同具体事件（两起不同的火灾、两场不同的演唱会、两种不同的气象预警）"
        "不算；拿不准就各自单独成组。\n"
        '只输出 JSON，不要解释：{"groups":[[1,3],[2],[4,5]]}'
    )
    for k, cl in enumerate(clusters, 1):
        if len(cl) > BATCH_LLM_MAX:
            print(f"[lifecycle] 批内互判 簇{k}: {len(cl)} 条超过 {BATCH_LLM_MAX}，跳过")
            continue
        body = "\n".join(
            f"{t}. {events[i].get('name', '')}（{(events[i].get('summary') or '无摘要')[:60]}；"
            f"owner={(events[i].get('owner') or '无')}）"
            for t, i in enumerate(cl, 1))
        try:
            text = chat([{"role": "system", "content": sys_p},
                         {"role": "user", "content": body}],
                        temperature=0.0, max_tokens=400)
        except Exception as exc:  # noqa: BLE001 —— 判不了就不合，绝不阻断入库
            print(f"[lifecycle] 批内互判不可用，按独立事件处理: {exc}")
            continue
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text).strip())
        try:
            data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        except Exception:
            print(f"[lifecycle] 批内互判输出无法解析（{len(cl)} 条按独立处理）: {str(text)[:100]}")
            continue
        merged = 0
        for g in (data.get("groups") or []):
            try:
                idx = sorted({int(x) for x in g})
            except (TypeError, ValueError):
                continue
            idx = [x for x in idx if 1 <= x <= len(cl)]
            idx = [cl[x - 1] for x in idx]          # 换成 events 下标
            for sub in _split_no_conflict(events, idx):
                keep = events[sub[0]]
                for x in sub[1:]:
                    _absorb(keep, events[x])
                    events[x][DROP] = True
                merged += len(sub) - 1
        print(f"[lifecycle] 批内互判 簇{k}: {len(cl)} 条 → 合并 {merged}")


DROP = "_drop_after_batch"


def batch_llm_merge(events: list[dict], use_llm: bool = True) -> list[dict]:
    """同批语义去重：名称层面合不掉、但其实是同一件事的，交给 LLM 判一轮。"""
    if not use_llm or len(events) < 2:
        return events
    clusters = _batch_clusters(events)
    if not clusters:
        return events
    _llm_judge_batch(events, clusters)
    return [e for e in events if not e.get(DROP)]


def attach_day(conn: sqlite3.Connection, day: str, events: list[dict],
               posts_by_id: dict, use_llm: bool = True,
               replace_ids: list[str] | None = None) -> list[dict]:
    """把某日 LLM 归组结果归属到事件台账（就地给每个事件补生命周期字段）。

    events: [{name, post_ids, sentiment, risk, summary, suggestion, ...}]
    返回同一个 list；每项新增：
      eid / first_day / day_index（第几天）/ status / life_status / cum_posts / cum_heat / is_new
    """
    if not events:
        return events
    events = premerge_batch(events)
    # 批内语义互判（2026-12-07）：名称层面合不掉、实为同一件事的，先并掉再查台账，
    # 否则两条会各自命中同一个老事件、或者各自新建，热度永远被摊成两半。
    events = batch_llm_merge(events, use_llm)
    day = day[:10]
    cands = candidates(conn, day)
    cand_ids = {int(c["id"]) for c in cands}

    assigned: dict[int, int] = {}      # events 下标 → eid
    # 人工别名（2026-12-09）：优先级最高。同一栋楼/同一家单位会有多个叫法，
    # 名称相似度和实体抽取都认不出来，只在治理台登记一次就一劳永逸。
    try:
        from event_alias import resolve as _alias_resolve
    except ImportError:
        from .event_alias import resolve as _alias_resolve
    for i, ev in enumerate(events):
        _aeid = _alias_resolve(conn, str(ev.get("name") or ""))
        if _aeid and conn.execute("SELECT 1 FROM events WHERE id=?", (_aeid,)).fetchone():
            assigned[i] = _aeid
    for i, ev in enumerate(events):
        if i in assigned:
            continue
        eid = _match_by_posts(conn, [str(p) for p in ev.get("post_ids", [])], cand_ids,
                              ev_key=_potential_key(ev, day))
        if eid:
            assigned[i] = eid
    # 同机构实体（2026-12-08）：名称不像、帖子不重叠，但写着同一家公司/学校/
    # 小区，基本就是同一件事，先于名称相似度判定
    for i, ev in enumerate(events):
        if i in assigned:
            continue
        eid = _match_by_entity(ev, cands, day)
        if eid and eid not in assigned.values():
            assigned[i] = eid
    # 名称相似（跳过已匹配的和已占用的候选）
    for i, ev in enumerate(events):
        if i in assigned:
            continue
        eid = _match_by_name(str(ev.get("name") or ""), cands, ev, day)
        if eid and eid not in assigned.values():
            assigned[i] = eid
    # 后续/复发（2026-12-09）：名称几乎一样、带「及后续」尾巴、中间停了几天的事件，
    # 前两道都接不住（弱档要求 gap<=1 天；候选池只有 7 天）。这里按「专名 + 高相似」
    # 并回原事件，让累计帖数/热度接上，而不是另起一条 6 帖的新事件。
    for i, ev in enumerate(events):
        if i in assigned:
            continue
        eid = _match_followup(ev, conn, day, exclude=set(assigned.values()))
        if eid and eid not in assigned.values():
            assigned[i] = eid
    # LLM 语义判定（兜底）
    if use_llm:
        rest = [i for i in range(len(events)) if i not in assigned]
        taken = set(assigned.values())
        left_c = [c for c in cands if int(c["id"]) not in taken]
        # 候选不是「最近 30 条」（2026-12-09）：12-08 有 172 个候选，11-26 起的
        # 金屋大厦火灾排到 30 名开外，模型压根没看到它。改成「最近 12 条 + 名称最像的 12 条」。
        if len(left_c) > LLM_MAX_CAND:
            _recent = left_c[:12]
            _names = [str(events[i].get("name") or "") for i in rest]

            def _best_sim(c):
                return max((name_sim(n, c["name"]) for n in _names), default=0.0)

            _by_sim = sorted(left_c, key=lambda c: -_best_sim(c))[:12]
            _keep = {id(c) for c in _recent}
            left_c = _recent + [c for c in _by_sim if id(c) not in _keep]
        if rest and left_c:
            judge = _llm_judge([events[i] for i in rest], left_c)
            _byid = {int(c["id"]): c for c in left_c}
            for ni, eid in judge.items():
                if 0 <= ni < len(rest):
                    # 模型也会把同名的两次预警当成一场（2026-12-09）：名称档已拦，
                    # 兜底档同样要拦，否则闸门形同虚设
                    _c = _byid.get(int(eid))
                    if _c and _recur_conflict(str(events[rest[ni]].get("name") or ""), _c, day):
                        continue
                    assigned[rest[ni]] = eid

    touched: set[int] = set()
    eid_of: dict[int, int] = {}        # events 下标 → eid（含新建），供末尾回填生命周期

    # 单一归属（2026-12-03）：一帖只能属于一个事件。此前 event_posts 主键是
    # (event_id, post_id)，没有任何约束保证互斥——同一天换个 --limit 重跑一次，
    # 同一帖就会被并进第二个事件，累计帖数与热度双计（实测全库 30 帖双挂，
    # 12-01 一天 18 帖）。这里两条规则：
    #   ① 同批内抢同一帖，归给成员更多（更具体）的那个事件；
    #   ② 落库前把该帖从其它事件的旧归属里摘掉，并把这些事件标记待重算。
    claim: dict[str, int] = {}
    for i, ev in enumerate(events):
        for pid in ev.get("post_ids") or []:
            j = claim.get(str(pid))
            if j is None or len(events[i].get("post_ids") or []) > len(events[j].get("post_ids") or []):
                claim[str(pid)] = i

    victims: set[int] = set()

    # 当日重算即替换（2026-12-03）：本批加载到的、发布日等于 run_day 的帖，
    # 先整体摘掉旧归属再按本次分组重挂。没有这一步，「换个 --limit 重跑」和
    # 「LLM 分组波动把某帖丢掉」都会让旧归属永久留存——重跑次数越多累计越高
    # （实测 12-02 同参数连跑两次：事件 500→501、成员 +12）。跨日的旧归属不动，
    # 因为晚间窗口只覆盖了前一天的一半，清掉会把上一期日报的成员误删。
    if replace_ids:
        ids = [str(x) for x in replace_ids if x]
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            qm = ",".join("?" * len(part))
            for row in conn.execute(
                    f"""SELECT DISTINCT event_id FROM event_posts
                         WHERE post_id IN ({qm}) AND day=?""", (*part, day)).fetchall():
                victims.add(int(row["event_id"]))
            conn.execute(f"DELETE FROM event_posts WHERE post_id IN ({qm}) AND day=?",
                         (*part, day))
        conn.commit()

    for i, ev in enumerate(events):
        members = [r for r in _member_rows(conn, [str(p) for p in ev.get("post_ids") or []])
                   if claim.get(str(r["id"])) == i]
        if not members:
            continue
        eid = assigned.get(i)
        if not eid:
            eid = _insert_event(conn, day, ev, members)
            assigned[i] = eid
        for r in members:
            for row in conn.execute(
                    "SELECT event_id FROM event_posts WHERE post_id=? AND event_id<>?",
                    (r["id"], eid)).fetchall():
                victims.add(int(row["event_id"]))
            conn.execute("DELETE FROM event_posts WHERE post_id=? AND event_id<>?",
                         (r["id"], eid))
            # 同日重算即替换（2026-12-03）：同一帖同一天只认「这一次」的归属，
            # 换 --limit 重跑、或 LLM 分组波动把某帖从组里丢掉时，旧归属必须消失，
            # 否则重跑次数越多累计帖数越高（实测 12-02 连跑两次 +12 帖）。
            pday = _day_of(r["published_at"], day)
            conn.execute("DELETE FROM event_posts WHERE post_id=? AND day=? AND event_id<>?",
                         (r["id"], pday, eid))
            conn.execute(
                "INSERT OR IGNORE INTO event_posts(event_id, post_id, day) VALUES (?,?,?)",
                (eid, r["id"], pday))
        conn.commit()
        eid_of[i] = eid
        touched.add(eid)

    # 归属确定后再统一定稿（摘走成员的事件也要重算，否则旧累计数继续被报告引用）
    for i, ev in enumerate(events):
        if i in eid_of:
            _recompute(conn, eid_of[i], day, ev)
    for vid in sorted(victims - touched):
        _recompute(conn, vid, day)

    # 回填生命周期字段（同一事件可能被多个本期事件命中，按 eid 去重读库）
    meta = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT * FROM events WHERE id IN ({','.join('?' * len(touched))})",
        sorted(touched))} if touched else {}
    for i, ev in enumerate(events):
        eid = eid_of.get(i)
        if not eid or eid not in meta:
            continue
        m = meta[eid]
        ev["eid"] = eid
        ev["first_day"] = m["first_day"]
        ev["life_first_day"] = m["first_day"]
        ev["life_last_day"] = m["last_day"]
        ev["day_index"] = (date.fromisoformat(day) - date.fromisoformat(m["first_day"])).days + 1
        ev["life_status"] = m["status"]
        ev["is_new"] = 1 if m["first_day"] == day else 0
        ev["cum_posts"] = m["posts_total"]
        ev["cum_heat"] = m["heat_total"]
        ev["stable_name"] = m["name"]
    # 未被本期触碰的事件也要按本期日期刷新 status（否则 10-24 的事件到 10-27 仍标 active）
    refresh_all_status(conn, day)
    # 被摘空的旧事件就地清掉，不等下一次 --rebuild（否则事件总数会随重跑上涨）
    gone = _drop_orphans(conn)
    if gone:
        print(f"[lifecycle] 清理空事件 {len(gone)} 个 {gone}")
    # 跨期主题线（2026-12-07）：事件增删、冷却都会改变「哪些事件属于同一条线」，
    # 每期全量重算一次（523 事件 0.1 秒），不做增量。
    try:
        import topics as _topics
    except ImportError:                       # 以包方式导入时
        from . import topics as _topics
    try:
        n_topic = _topics.rebuild(conn)
        print(f"[lifecycle] 主题线 {n_topic} 条")
    except Exception as exc:  # noqa: BLE001 —— 主题线是附加信息，失败不能影响入库
        print(f"[lifecycle] 主题线重算失败（忽略）: {exc}")
    return events


# --------------------------------------------------------------------------- 读取

def _day_stats(conn: sqlite3.Connection) -> dict[int, dict[str, dict]]:
    """{eid: {day: {n, heat}}}，一次查出全部成员帖的按日聚合。"""
    rows = conn.execute(
        """SELECT ep.event_id eid,
                  COALESCE(NULLIF(ep.day,''), substr(p.published_at,1,10)) d,
                  COUNT(*) n,
                  SUM(COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                      +COALESCE(p.share_count,0)) h
             FROM event_posts ep LEFT JOIN posts p ON p.id = ep.post_id
            GROUP BY ep.event_id, d""").fetchall()
    out: dict[int, dict[str, dict]] = {}
    for r in rows:
        out.setdefault(int(r["eid"]), {})[r["d"]] = {"n": r["n"], "heat": r["h"] or 0}
    return out


def refresh_all_status(conn: sqlite3.Connection, day: str) -> None:
    """按 as-of 日重算**全部**事件的 status 字段。

    单事件 _recompute 只处理本期被触碰的事件，没被触碰的会一直停在最后一次计算时的
    状态（10-24 的事件到 10-27 还标 active）。台账状态是给 CLI / 其他消费方看的，
    报告本身走 as_of 现算，但字段必须可信，所以每期末尾统一刷一次（一条 SQL）。
    """
    conn.execute(
        """UPDATE events SET status = CASE
                  WHEN last_day >= ? THEN 'active'
                  WHEN CAST(julianday(?) - julianday(last_day) AS INTEGER)
                       <= CASE risk WHEN '高' THEN 14 WHEN '中' THEN 5 ELSE 3 END THEN 'cooling'
                  ELSE 'closed' END,
              updated_at = ?""",
        (day[:10], day[:10], datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()


def merge(conn: sqlite3.Connection, keep: int, drop: int) -> None:
    """把 drop 事件并入 keep（成员帖平移，drop 删除，keep 重算）。

    保留 keep 的首次定名与 first_day —— 合并后的身份取「先出现的那条」，这样跨期看到的
    名字是稳定的，不会因为合并又换一次名。
    """
    if keep == drop:
        return
    day_iso = datetime.now().strftime("%Y-%m-%d")
    for r in conn.execute("SELECT post_id, day FROM event_posts WHERE event_id=?", (drop,)):
        conn.execute("INSERT OR IGNORE INTO event_posts(event_id, post_id, day) VALUES (?,?,?)",
                     (keep, r["post_id"], r["day"]))
    conn.execute("DELETE FROM event_posts WHERE event_id=?", (drop,))
    conn.execute("DELETE FROM event_days WHERE event_id=?", (drop,))
    row = conn.execute("SELECT first_day, last_day, summary, suggestion, sentiment, "
                       "risk, name_latest FROM events WHERE id=?", (drop,)).fetchone()
    if row:
        conn.execute(
            """UPDATE events
                  SET summary=CASE WHEN LENGTH(COALESCE(?, '')) > LENGTH(COALESCE(summary, ''))
                                   THEN ? ELSE summary END,
                      suggestion=COALESCE(NULLIF(?, ''), suggestion),
                      sentiment=COALESCE(NULLIF(?, ''), sentiment),
                      risk=COALESCE(NULLIF(?, ''), risk)
                WHERE id=?""",
            (row["summary"] or "", row["summary"] or "", row["suggestion"] or "",
             row["sentiment"] or "", row["risk"] or "", keep))
    conn.execute("DELETE FROM events WHERE id=?", (drop,))
    conn.commit()
    if row:
        _recompute(conn, keep, row["last_day"] or day_iso)


def reconcile(conn: sqlite3.Connection, day: str | None = None) -> int:
    """对账：把「应该是同一件事却各占一行」的历史事件合并掉（一次性清理 + 定期维护）。

    只做「更早的事件 ← 更晚的事件」方向的合并（保留先出现者的身份），且要求两者
    时间窗有重叠（早的那条在晚的那条首现日时还没 closed），避免把一周前的旧事强行
    并进今天的新事。返回合并次数。
    """
    day = (day or datetime.now().strftime("%Y-%m-%d"))[:10]
    evs = [dict(r) for r in conn.execute(
        "SELECT id, name, summary, first_day, last_day, status, posts_total "
        "FROM events ORDER BY first_day, id")]
    merged = 0
    for i, late in enumerate(evs):
        if not conn.execute("SELECT 1 FROM events WHERE id=?", (late["id"],)).fetchone():
            continue                                    # 已被并入别的条目
        # 候选 = 首现更早、且在晚者首现时仍处于活跃窗口内的条目
        cands = []
        for e in evs[:i]:
            if not conn.execute("SELECT 1 FROM events WHERE id=?", (e["id"],)).fetchone():
                continue
            gap = (date.fromisoformat(late["first_day"])
                   - date.fromisoformat(e["last_day"])).days
            if gap <= COOL_DAYS:
                cands.append(e)
        if not cands:
            continue
        judge = _llm_judge([late], cands)
        keep = judge.get(0)
        if keep:
            print(f"[lifecycle] 合并：{late['name'][:20]} → {keep}")
            merge(conn, keep, late["id"])
            merged += 1
    refresh_all_status(conn, day)
    print(f"[lifecycle] 对账完成，合并 {merged} 条")
    return merged


def as_of(conn: sqlite3.Connection, day: str, include_nonlocal: bool = False) -> dict[int, dict]:
    """某日视角的全部事件状态（回溯生成历史报告也一致，不看 events 表的当前值）。

    include_nonlocal=False（默认）时剔除非太原属地事件（events.scope=0）——台账、
    热点榜、负面区都走这个出口，一处过滤全部生效（2026-12-16）。要全量（如治理台
    复核「哪些被剔了」）传 True。
    """
    day = day[:10]
    stats = _day_stats(conn)
    evs = {int(r["id"]): dict(r) for r in conn.execute("SELECT * FROM events")}
    if not include_nonlocal:
        evs = {k: v for k, v in evs.items() if v.get("scope") != 0}
    out: dict[int, dict] = {}
    for eid, by_day in stats.items():
        if eid not in evs:
            continue
        days = sorted(by_day)
        if days[0] > day:                     # 该日尚未出现
            continue
        upto = [d for d in days if d <= day]
        if not upto:
            continue
        last_active = upto[-1]
        new_on_day = by_day.get(day, {}).get("n", 0)
        cum_posts = sum(by_day[d]["n"] for d in upto)
        cum_heat = sum(by_day[d]["heat"] for d in upto)
        gap = (date.fromisoformat(day) - date.fromisoformat(last_active)).days
        status = ("active" if new_on_day
                  else ("cooling" if gap <= _cool_days(evs[eid].get("risk")) else "closed"))
        m = evs[eid]
        # 事发视角的天数（2026-12-11）：day_index 是采集视角、与 event_days 对齐不能改，
        # 这里另给一个"事发到现在第几天"，金屋那种 8 个月前的事一眼能看出来。
        _occ = (m.get("occurred_at") or "")[:10]
        _elapsed = None
        if _occ:
            try:
                _d = (date.fromisoformat(day) - date.fromisoformat(_occ)).days
                _elapsed = _d + 1 if _d >= 0 else None
            except ValueError:
                _elapsed = None
        out[eid] = {
            "eid": eid,
            "occurred_at": m.get("occurred_at") or "",
            "occurred_precision": m.get("occurred_precision") or "unknown",
            "elapsed_days": _elapsed,
            "name": m["name"],
            "name_latest": m.get("name_latest") or m["name"],
            "sentiment": m.get("sentiment") or "",
            "risk": m.get("risk") or "",
            "summary": m.get("summary") or "",
            "suggestion": m.get("suggestion") or "",
            "first_day": days[0],
            "last_active": last_active,
            "day_index": (date.fromisoformat(day) - date.fromisoformat(days[0])).days + 1,
            "new_posts": new_on_day,
            "cum_posts": cum_posts,
            "cum_heat": cum_heat,
            "status": status,
            "is_new": 1 if days[0] == day else 0,
            # 综述类标记（2026-12-11）：台账据此跳过「多起/多地」汇总条目
            "digest": int(m.get("digest") or 0),
            # 事件级属地（2026-12-16）：1 太原 / 0 外地 / None 未判
            "scope": m.get("scope"),
        }
    return out


def annotate(conn: sqlite3.Connection, day: str, evs: list[dict]) -> None:
    """给 report 的事件对象补生命周期字段（就地修改）。

    反查顺序：成员帖重叠（最可靠）→ 名称相似（应对 events.json 与台账不同步）。
    查不到的（例如台账还没回填到该日）保持无字段，报告按「首现」处理，不报错。
    """
    if not evs:
        return
    life = as_of(conn, day)
    if not life:
        return
    # post → eid 映射（只取本期相关帖子，避免全表扫）
    # 注意：report 传进来的 posts 是 sqlite3.Row（没有 .get），统一按下标取。
    pids = []
    for e in evs:
        for p in (e.get("posts") or []):
            try:
                pid = p["id"]
            except (KeyError, TypeError, IndexError):
                continue
            if pid:
                pids.append(pid)
    post2eid: dict[str, int] = {}
    for i in range(0, len(pids), 400):
        chunk = pids[i:i + 400]
        qm = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"SELECT post_id, event_id FROM event_posts WHERE post_id IN ({qm})", chunk):
            post2eid[r["post_id"]] = int(r["event_id"])
    by_name = {v["name"]: k for k, v in life.items()}
    # 增速（P0 2026-10-28）：昨日新增帖数，报告/大屏据此写「今日 N 帖 · 较昨日 ±M」。
    # 一次批量取（事件数 ≤ 几十），台账缺昨日记录时留 None，前端不硬造 0。
    prev_map: dict[int, int] = {}
    try:
        pday = (date.fromisoformat(day[:10]) - timedelta(days=1)).isoformat()
        eids_all = list(life.keys())
        for i in range(0, len(eids_all), 400):
            chunk = eids_all[i:i + 400]
            qm = ",".join("?" * len(chunk))
            for r in conn.execute(
                    f"SELECT event_id, new_posts FROM event_days WHERE day=? AND event_id IN ({qm})",
                    [pday, *chunk]):
                prev_map[int(r["event_id"])] = int(r["new_posts"] or 0)
    except sqlite3.OperationalError:
        prev_map = {}
    for ev in evs:
        eid = None
        for p in (ev.get("posts") or []):
            try:
                pid = p["id"]
            except (KeyError, TypeError, IndexError):
                continue
            if pid in post2eid:
                eid = post2eid[pid]
                break
        if eid is None:
            nm = str(ev.get("name") or "")
            if nm in by_name:
                eid = by_name[nm]
            else:
                best, sim = None, 0.0
                for k, v in life.items():
                    s = name_sim(nm, v["name"])
                    if s > sim:
                        best, sim = k, s
                eid = best if sim >= NAME_DISPLAY else None
        if eid and eid in life:
            info = life[eid]
            ev["eid"] = eid
            ev["first_day"] = info["first_day"]
            ev["day_index"] = info["day_index"]
            ev["life_status"] = info["status"]
            ev["is_new"] = info["is_new"]
            ev["new_posts"] = info["new_posts"]
            ev["cum_posts"] = info["cum_posts"]
            ev["cum_heat"] = info["cum_heat"]
            ev["last_active"] = info["last_active"]
            ev["stable_name"] = info["name"]
            ev["prev_posts"] = prev_map.get(eid)


def tracking(conn: sqlite3.Connection, day: str, lookback: int = 7,
             limit: int = 8) -> list[dict]:
    """「仍在延续但本期没动静」的事件：近 lookback 天出现过、本期无新帖、未 closed。

    这就是旧口径下会整条消失的那批事件（前天还是热点、昨天没新帖 → 报告里不见了），
    单独列出来才能回答「前天那件事今天怎么样了」。
    """
    day = day[:10]
    since = (date.fromisoformat(day) - timedelta(days=lookback)).isoformat()
    life = as_of(conn, day)
    picked = [v for v in life.values()
              if v["status"] == "cooling" and v["first_day"] >= since]
    picked.sort(key=lambda v: (v["last_active"], v["cum_heat"]), reverse=True)
    out = []
    for v in picked[:limit]:
        rep = conn.execute(
            """SELECT p.id, p.platform, p.url, p.published_at, p.content,
                      (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                       +COALESCE(p.share_count,0)) h
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id = ? ORDER BY h DESC LIMIT 1""", (v["eid"],)).fetchone()
        v = dict(v)
        v["rep"] = dict(rep) if rep else None
        # 近期走势：最近 3 天的每日新帖数，供报告写「降温」判断
        rows = conn.execute(
            """SELECT day, new_posts FROM event_days WHERE event_id=? AND day<=?
                ORDER BY day DESC LIMIT 3""", (v["eid"], day)).fetchall()
        v["recent"] = [{"day": r["day"], "n": r["new_posts"]} for r in rows]
        out.append(v)
    return out


def ledger(conn: sqlite3.Connection, day: str, lookback: int = 7,
           active_limit: int = 6, cooling_limit: int = 8) -> list[dict]:
    """在册事件台账：近 lookback 天出现过、截至 day 尚未平息（active / cooling）。

    与 tracking() 的分工（2026-12-04 用户要「事件从什么时候开始、现在什么状态」）：
      tracking 只挑「本期无新帖」的，用途是提醒「昨天那件事今天没动静」；
      ledger 是全量，用途是回答「这件事起于哪天、已经到第几天、现在走到哪一步」。

    入选条件（2026-12-04 实测调过）：全收 cooling；active 只收「已持续 ≥2 天」或
    「当日成型的大事件（≥10 帖）」。否则台账会变成 TOP20 的复制——当日新冒出来的
    两帖小事件既不需要问「从哪天起」，榜上也已经有一行。
    """
    day = day[:10]
    since = (date.fromisoformat(day) - timedelta(days=lookback)).isoformat()
    life = as_of(conn, day)
    # 窗口口径（2026-12-11 修）：原来卡的是「首现日 >= since」，跨月还在发酵的大事件
    # 会整条掉出台账——11·8 豪生火灾（首现 11-08）在 11-22 之后查不到，11-26 起的
    # 金屋大厦火灾（221 帖）在 12-08 当天台上也查不到，正是最该跟的两条。改为按
    # 「最近一次有帖的日子」判定：status 已是 active/cooling 本就意味近 3 天有动静，
    # 这里只防 last_active 异常。窗口只用于判定「在册」，不再决定事件能否入表。
    picked = [v for v in life.values()
              if v["last_active"] >= since
              and v["status"] in ("active", "cooling")
              # 综述类（多起/多地汇总）不进台账（2026-12-11）：它们是若干场事故的
              # 合集，和单场事件并排会被读成「又出了一起」。
              and not int(v.get("digest") or 0)
              and (v["status"] == "cooling"
                   or int(v["day_index"]) >= 2
                   or int(v["cum_posts"]) >= 10)]
    # cooling 至少 3 帖（2026-12-04）：2 帖的碎片进台账只会淹没真事件（实测：「平遥
    # 丸子黑作坊」2 帖那条顶掉了「中学生获国际金奖」）
    picked = [v for v in picked
              if v["status"] != "cooling" or int(v["cum_posts"]) >= 3]
    # 同事件去重（2026-12-04）：台账里存在同一件事两个 eid 的情况（「平遥丸子黑作坊」
    # 与「平遥丸子黑作坊曝光」），报告里并排出现读者会当两件事。名称相似 + 首现日
    # 相差 ≤1 天即视为同一事件，留帖数多的那条。正式合并仍走 event_lifecycle.merge。
    _dedup: list[dict] = []
    for v in sorted(picked, key=lambda x: -int(x["cum_posts"])):
        _dup = None
        for x in _dedup:
            if name_sim(x["name"], v["name"]) >= 0.6:
                _gap = abs((date.fromisoformat(x["first_day"])
                            - date.fromisoformat(v["first_day"])).days)
                if _gap <= 1:
                    _dup = x
                    break
        if _dup is None:
            _dedup.append(v)
    picked = _dedup
    # active 在前，组内按累计热度降序——读者先看「今天还在动的」。
    # 分组限额（2026-12-04）：统一 limit 时高热度 active 会把 cooling 全挤掉，
    # 而 cooling 恰恰回答「前天那件事今天怎么样了」，必须保证席位。
    picked.sort(key=lambda v: (0 if v["status"] == "active" else 1,
                               -v["cum_heat"], v["last_active"]))
    _act = [v for v in picked if v["status"] == "active"][:active_limit]
    # cooling 里先排风险高的（2026-12-04）：纯按热度排会把「天价包子」「环境监测
    # 造假」这类低热度但中等风险的事件挤出表，读者反而看不到需要跟进的
    _RISK_RANK = {"高": 0, "中": 1, "低": 2}
    _cool = sorted([v for v in picked if v["status"] == "cooling"],
                   key=lambda v: (_RISK_RANK.get(v.get("risk"), 3), -v["cum_heat"])
                   )[:cooling_limit]
    picked = _act + _cool
    out = []
    for v in picked:
        eid = v["eid"]
        rep = conn.execute(
            """SELECT p.id, p.platform, p.url, p.published_at, p.content,
                      (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                       +COALESCE(p.share_count,0)) h
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id = ? ORDER BY h DESC LIMIT 1""", (eid,)).fetchone()
        first_seen = conn.execute(
            "SELECT first_seen, place FROM events WHERE id=?", (eid,)).fetchone()
        rows = conn.execute(
            """SELECT day, new_posts FROM event_days WHERE event_id=? AND day<=?
                ORDER BY day DESC LIMIT 5""", (eid, day)).fetchall()
        v = dict(v)
        v["rep"] = dict(rep) if rep else None
        v["first_seen"] = (first_seen[0] if first_seen else None)
        # 地点（2026-12-11）：同名不同址的火灾/纠纷并排时，只靠名字读者分不清
        # （「太原柳巷火灾」是迎泽区柳巷街道豪生公寓，不是柳巷商圈）。
        v["place"] = (first_seen[1] if first_seen else None)
        v["recent"] = [{"day": r["day"], "n": r["new_posts"]} for r in rows]
        v["peak_day"] = max(
            ((r["day"], r["day_heat"]) for r in conn.execute(
                "SELECT day, day_heat FROM event_days WHERE event_id=? AND day<=?",
                (eid, day))),
            key=lambda x: x[1], default=None)
        out.append(v)
    return out


# --------------------------------------------------------------------------- CLI

def _drop_orphans(conn: sqlite3.Connection) -> list[int]:
    """删除成员被摘空的壳事件（posts_total=0 且无 event_days）。

    2026-12-03 单一归属改造后，重挂归属会把旧事件的成员全部摘走，留下一条
    「累计 0 帖」的记录。它不进报告，但会让事件总数随重跑次数上涨——正是
    「只增不减」投诉的另一种形态。attach_day 末尾与 rebuild 都要调。
    """
    orphans = [int(r["id"]) for r in conn.execute(
        """SELECT id FROM events WHERE COALESCE(posts_total,0)=0
             AND id NOT IN (SELECT DISTINCT event_id FROM event_posts)
             AND id NOT IN (SELECT DISTINCT event_id FROM event_days)""")]
    for eid in orphans:
        conn.execute("DELETE FROM events WHERE id=?", (eid,))
    conn.commit()
    return orphans


def dedupe(conn: sqlite3.Connection, dry_run: bool = False) -> int:
    """清理历史双挂归属：同一帖挂在多个事件下时，只保留「归属更晚、更贴题」的一条。

    判定顺序（2026-12-03 引入单一归属时补的历史数据清理）：
      ① 该帖 published_at 所在日与 event_posts.day 一致者优先（day 是归属日；
         跨日双挂多半是窗口边界把同一帖又挂进了前一天的事件）；
      ② 一致时保留所属事件 posts_total 更大者（大事件通常是主题事件，
         小事件往往是边界误并）；
      ③ 仍并列保留 event_id 小者（先出现的身份）。
    删除后调用 rebuild 重算受影响事件。
    """
    rows = conn.execute(
        """SELECT post_id, GROUP_CONCAT(event_id) eids FROM event_posts
            GROUP BY post_id HAVING COUNT(*) > 1""").fetchall()
    if not rows:
        print("[lifecycle] 归属自检：无双挂")
        return 0
    fixed = 0
    for r in rows:
        pid = r["post_id"]
        cand = [int(x) for x in str(r["eids"]).split(",")]
        p = conn.execute("SELECT published_at FROM posts WHERE id=?", (pid,)).fetchone()
        pday = str(p["published_at"] or "")[:10] if p else ""
        info = []
        for eid in cand:
            ep = conn.execute("SELECT day FROM event_posts WHERE event_id=? AND post_id=?",
                              (eid, pid)).fetchone()
            tot = conn.execute("SELECT posts_total FROM events WHERE id=?", (eid,)).fetchone()
            info.append({"eid": eid, "day": str(ep["day"] or "") if ep else "",
                         "tot": int(tot["posts_total"] or 0) if tot else 0})
        info.sort(key=lambda x: (x["day"] == pday, x["tot"]), reverse=True)
        keep = info[0]["eid"]
        for it in info[1:]:
            if dry_run:
                print(f"  [dry] {pid}: 摘 {it['eid']}(tot {it['tot']}) → 留 {keep}")
            else:
                conn.execute("DELETE FROM event_posts WHERE event_id=? AND post_id=?",
                             (it["eid"], pid))
        fixed += 1
    if dry_run:
        print(f"[lifecycle] 归属自检（dry-run）：{fixed} 帖双挂")
        return fixed
    conn.commit()
    print(f"[lifecycle] 归属自检：修掉 {fixed} 帖双挂")
    return fixed


def rebuild(conn: sqlite3.Connection) -> None:
    """从 event_posts 全量重算聚合与状态（改了 COOL_DAYS 或修了归属后运行）。"""
    eids = [int(r["event_id"]) for r in conn.execute(
        "SELECT DISTINCT event_id FROM event_posts")]
    today = datetime.now().strftime("%Y-%m-%d")
    for eid in eids:
        _recompute(conn, eid, today)
    # 空事件清理（2026-12-03）：归属重挂会把某些事件的成员摘空，留下 posts_total=0
    # 的壳。它们不进任何报告（报告按成员帖取数），但会让「事件总数」随重跑次数上涨。
    orphans = _drop_orphans(conn)
    print(f"[lifecycle] 重算 {len(eids)} 个事件"
          + (f"，清理空事件 {len(orphans)} 个 {orphans}" if orphans else ""))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true", help="从 event_posts 重算全部聚合与状态")
    ap.add_argument("--show", default=None, metavar="YYYY-MM-DD", help="打印该日事件状态")
    ap.add_argument("--tracking", default=None, metavar="YYYY-MM-DD",
                    help="打印该日「仍在延续但无新帖」的事件")
    ap.add_argument("--reconcile", default=None, metavar="YYYY-MM-DD",
                    help="对账：把应属同一件事却各占一行的历史事件合并（LLM 判定）")
    ap.add_argument("--merge", default=None, metavar="KEEP:DROP",
                    help="人工合并两个事件，保留先出现者的身份：--merge 21:2")
    ap.add_argument("--dedupe", action="store_true",
                    help="清理同一帖挂在多个事件下的历史双挂归属，然后重算")
    args = ap.parse_args()

    from db import get_conn
    conn = get_conn()
    if args.merge:
        keep, drop = (int(x) for x in args.merge.split(":"))
        merge(conn, keep, drop)
        print(f"[lifecycle] 已合并 {drop} → {keep}")
        refresh_all_status(conn, datetime.now().strftime("%Y-%m-%d"))
    if args.reconcile:
        reconcile(conn, args.reconcile)
    if args.dedupe:
        dedupe(conn)
        rebuild(conn)
    if args.rebuild:
        rebuild(conn)
    if args.show:
        life = as_of(conn, args.show)
        rows = sorted(life.values(), key=lambda v: (-v["new_posts"], -v["cum_heat"]))
        print(f"[lifecycle] {args.show} 共 {len(rows)} 个事件")
        for v in rows:
            flag = "新增" if v["is_new"] else f"第{v['day_index']}天"
            print(f"  [{v['status']:7}] {flag:6} {v['name'][:24]:26} "
                  f"今日{v['new_posts']:3}帖 累计{v['cum_posts']:3}帖 "
                  f"热度{v['cum_heat']:6} 首现{v['first_day']}")
    if args.tracking:
        for v in tracking(conn, args.tracking):
            print(f"  [延续] {v['name'][:24]:26} 首现 {v['first_day']} "
                  f"最近活跃 {v['last_active']} 累计 {v['cum_posts']} 帖")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
