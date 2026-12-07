# -*- coding: utf-8 -*-
"""事件时间线：把「这件事从哪天起、哪天上的热搜、官方什么时候发声、量什么时候掉下来」
抽成可读的节点列表，供报告 md 与网页共用。

设计原则（2026-12-04，用户要求「点进一个事件能看每天的关键节点」）：
1. 只输出有据可查的节点——每个节点绑定一个真实时刻和一条采集到的帖/一次榜单快照；
2. 抽不到的节点直接不出现，不靠推断补位（宁缺勿造，舆情报告里编节点比少节点危险）；
3. 「官方发声」分三档说清楚：官方原发 / 媒体转述官方口径 / 未采集到，不能混为一谈；
4. 时间线口径是「本系统观测到的」，不等于事件真实起始——旧案被央媒重提时，
   首现日可能是节目播出日而非事发日，文案里必须留出这层（见 _phase）。

依赖表：events / event_days / event_posts / posts / hot_topics。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta

HOT_CITY = "太原"

# 官方原发账号特征（昵称被脱敏成「太***布」这种形态，只能按可见字符匹配）
OFFICIAL_ACCOUNTS = ("发布", "政务", "网信", "消防", "公安", "交警", "应急", "政府",
                     "检察", "法院", "纪委", "监管", "融媒", "新闻", "日报", "晚报",
                     "电视台", "广播")
# 处置/结论类短语：出现即说明官方已给出动作或结论（可判 official）
RESOLVE_PHRASES = ("情况通报", "警情通报", "已立案", "已查封", "已刑拘", "被刑拘",
                   "已拘留", "成立调查组", "联合调查组", "调查结果", "处理结果",
                   "问责", "已被控制", "已停业", "已取缔", "行政处罚", "免职",
                   "已依法", "责令")
# 转述类短语：有人在引述官方口径，但未必是官方自己说的（relay 级）
RELAY_PHRASES = ("通报称", "情况说明", "经查", "经核实", "回应称", "官方回应",
                 "事故调查", "通报", "公布", "发布情况", "回应")
OFFICIAL_PHRASES = RESOLVE_PHRASES + RELAY_PHRASES
# 事件名/关键词派生检索词时剔除的噪声开头（模型抽的关键词常是半句，如「引发公众对城」）
NOISE_HEAD = ("引发", "导致", "包括", "提及", "反映", "认为", "表示", "出现",
              "存在", "已经", "目前", "其中", "同时", "此外", "以及", "不少",
              "多名", "部分", "该事", "此事", "据报", "有网")
# 核心词黑名单：这些词出现在任何事件里，做热搜匹配会整片误命中
GENERIC_CORES = {"太原", "山西", "太原市", "山西省", "事件", "情况", "问题", "最新",
                 "通报", "回应", "曝光", "发生", "视频", "现场", "原因", "细节"}


def _norm_kw(s) -> str:
    return re.sub(r"[「」【】\[\]#＃\s]", "", str(s or ""))


def event_cores(name: str, keywords) -> list[str]:
    """事件的核心检索词：名称 + 人工/模型抽的关键词，去掉地名与泛词，长度 ≥4 才留。"""
    try:
        kws = json.loads(keywords) if isinstance(keywords, str) else list(keywords or [])
    except Exception:
        kws = []
    out: list[str] = []
    for k in [name] + kws:
        s = _norm_kw(k).replace("太原", "").replace("山西", "")
        if len(s) >= 4 and s not in GENERIC_CORES:
            out.append(s)
    # 只去重，不做「短词被长词吞掉」的裁剪（2026-12-04 实测教训）：事件名常带修饰
    # （「平遥丸子黑作坊曝光」），而榜单话题是另一套措辞（「市监局介入处理平遥丸子
    # 黑作坊」）——只留长词会让本该命中的话题全部落空。误命中改由时间窗口约束。
    return sorted(set(out), key=len, reverse=True)


def hot_span(conn: sqlite3.Connection, cores: list[str],
             since: str | None = None, until: str | None = None) -> dict:
    """事件在「太原同城热搜」上的跨度。返回 {wb: {...}, dy: {...}}。

    wb = 微博同城榜（source != '抖音热榜'），dy = 抖音热榜（全国榜过滤后落库）。
    两个榜量纲不同，分开给，不合并成一个「上榜」结论。

    时间窗口（2026-12-04）：只在事件生命周期前后各 1 天内找榜位。不限窗口时，
    事件关键词会命中几个月前同名话题（实测「俄罗斯勇士表演队抵太」被匹到
    09-13 的机场工程话题），时间线直接错乱。
    """
    if not cores:
        return {}
    try:
        rows = conn.execute(
            """SELECT keyword, topic, rank_no, heat, fetched_at, source
                 FROM hot_topics WHERE city = ? ORDER BY fetched_at""",
            (HOT_CITY,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    hits, seen = [], set()
    for r in rows:
        d = _fmt_day(r["fetched_at"])
        if since and d < since:
            continue
        if until and d > until:
            continue
        kw = _norm_kw(r["keyword"])
        if not kw or (kw, r["fetched_at"], r["source"]) in seen:
            continue
        if any(c in kw for c in cores):
            seen.add((kw, r["fetched_at"], r["source"]))
            hits.append(dict(r))
    if not hits:
        return {}
    out: dict = {}
    for tag, sub in (("wb", [h for h in hits if h["source"] != "抖音热榜"]),
                     ("dy", [h for h in hits if h["source"] == "抖音热榜"])):
        if not sub:
            continue
        best = min(sub, key=lambda h: (h["rank_no"] or 999))
        out[tag] = {"first": sub[0]["fetched_at"], "last": sub[-1]["fetched_at"],
                    "best_rank": best["rank_no"], "best_at": best["fetched_at"],
                    "topic": best["topic"] or best["keyword"],
                    "snaps": len({h["fetched_at"] for h in sub})}
    return out


def official_cores(name: str, keywords) -> list[str]:
    """官方口径检索用的实体词：事件全名（去地名）+ 关键词里像样的名词短语。

    2026-12-04 加「事件实体同现」约束的原因：只按短语查，政务号每天的
    「市委常委会召开扩大会议」会把每条事件的官方节点都顶成会议稿（实测命中）。
    实体的作用是把检索钉在这件事上。
    """
    try:
        kws = json.loads(keywords) if isinstance(keywords, str) else list(keywords or [])
    except Exception:
        kws = []
    whole = _norm_kw(name).replace("太原", "").replace("山西", "")
    out = [whole] if len(whole) >= 4 else []
    for k in kws:
        s = _norm_kw(k).replace("太原", "").replace("山西", "")
        # ≥5 字：4 字词（「消防培训」「应急处置」）跨事件通用，全量检索会把这些
        # 词挂到别的事上（实测天津「东丽区消防救援局」的培训稿被挂进「太原消防
        # 培训开班」的官方口径）。4 字以内只靠成员帖那条路。
        if not (5 <= len(s) <= 10) or s in GENERIC_CORES or s.startswith(NOISE_HEAD):
            continue
        out.append(s)
    return list(dict.fromkeys(out))[:8]


def _tier(ct: str, nick: str) -> str:
    """官方节点档位：有处置/结论表述且带通报口吻 → official，否则 relay。

    账号昵称只能当加分项：昵称脱敏成「和***圈」后完全看不出主体，而正文里
    「山西平遥通报……已查封加工场所，立案调查」是实打实的官方口径
    （实测 11-30 平遥丸子事件的官方节点全靠这种转述帖）。
    """
    ct = ct or ""
    nick_off = any(x in (nick or "") for x in OFFICIAL_ACCOUNTS)
    if any(x in ct for x in RESOLVE_PHRASES) and (
            nick_off or any(x in ct for x in ("通报", "公布", "发布", "回应"))):
        return "official"
    return "relay"


def official_track(conn: sqlite3.Connection, eid: int,
                   ents: list[str] | None = None,
                   since: str | None = None, until: str | None = None,
                   limit: int = 4) -> list[dict]:
    """官方口径的演进链（2026-12-04 加）：首次回应 → 立案 → 处置 → 结论。

    原来只取最早一条，等于把「已查封、立案调查」和「正在核实」压成同一个节点，
    看不出事态是往严里走还是往软里收。这里按「新出现的官方措辞」分条：
    后续帖子只要带来上次没出现过的新短语（已查封/立案调查/刑事拘留/整改完成…）
    就单列一条，重复措辞不重复出节点。
    """
    cands: list[dict] = []
    # 截止日约束（2026-12-04）：回看历史日期时不能把之后才发生的帖算进来，
    # 否则「12-01 的时间线」会显示 12-03 才发出的官方通报。成员关系是当前快照，
    # 只有按发布时间截断才谈得上可复现。
    _cut = (until or "") + " 23:59:59" if until else None
    try:
        sql_m = ("""SELECT p.published_at, p.platform, p.nickname, p.url,
                           substr(p.content, 1, 200) AS ct
                      FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                     WHERE ep.event_id = ?"""
                 + (" AND p.published_at <= ?" if _cut else "")
                 + " ORDER BY p.published_at")
        args_m = (eid, _cut) if _cut else (eid,)
        rows = conn.execute(sql_m, args_m).fetchall()
        for r in rows:
            cands.append(dict(r))
    except sqlite3.OperationalError:
        pass

    ents = [e for e in (ents or []) if e]
    if ents and since:
        ent_sql = " OR ".join(["p.content LIKE ?"] * len(ents))
        ph_sql = " OR ".join(["p.content LIKE ?"] * len(OFFICIAL_PHRASES))
        sql = (f"""SELECT p.published_at, p.platform, p.nickname, p.url,
                          substr(p.content, 1, 200) AS ct
                     FROM posts p
                    WHERE p.is_local = 1 AND p.published_at BETWEEN ? AND ?
                      AND ({ent_sql}) AND ({ph_sql})
                    ORDER BY p.published_at LIMIT 60""")
        args = ([since + " 00:00:00", (until or since) + " 23:59:59"]
                + [f"%{e}%" for e in ents] + [f"%{p}%" for p in OFFICIAL_PHRASES])
        try:
            cands += [dict(r) for r in conn.execute(sql, args)]
        except sqlite3.OperationalError:
            pass

    cands.sort(key=lambda r: r["published_at"] or "")
    seen_url = set()
    seen_nick: dict[str, str] = {}
    seen_ph: set[str] = set()
    out: list[dict] = []
    for r in cands:
        ct = r["ct"] or ""
        # 营销号蹭话题：正文只有话题词 + 「来智搜看看/网页链接」，不算官方口径推进
        if any(x in ct for x in ("智搜", "网页链接", "戳链接", "看更多",
                                 "抖音小助手", "媒体人精选", "@所有人")):
            continue
        if len(re.sub(r"[#\s@]+", "", ct)) < 30:
            continue                   # 去掉话题词后没剩几个字，就是蹭 tag
        ph = [x for x in RESOLVE_PHRASES if x in ct] or [x for x in RELAY_PHRASES if x in ct]
        if not ph:
            continue
        url = r["url"] or ""
        if url and url in seen_url:
            continue
        new = [x for x in ph if x not in seen_ph]
        if out and not new:            # 措辞没有推进，不重复记节点
            continue
        _tier_v = _tier(ct, r["nickname"])
        _nk = str(r["nickname"] or "")
        # 同一账号的重复转述只留最早一条（实测同一家媒体 17 分钟内连发两条，
        # 内容同义），除非档位从转述升到了官方处置
        if _nk in seen_nick and seen_nick[_nk] == _tier_v:
            continue
        seen_nick[_nk] = _tier_v
        seen_ph.update(ph)
        if url:
            seen_url.add(url)
        out.append({"at": r["published_at"], "platform": r["platform"],
                    "nick": r["nickname"], "url": r["url"], "text": ct,
                    "tier": _tier_v,
                    "phrases": [x for x in ph if x in new][:3] or ph[:2]})
        if len(out) >= limit:
            break
    return out


def official_hit(conn: sqlite3.Connection, eid: int,
                 ents: list[str] | None = None,
                 since: str | None = None, until: str | None = None) -> dict | None:
    """官方/权威发声的最早一条（兼容旧调用，内部走 official_track）。"""
    tr = official_track(conn, eid, ents, since, until, limit=4)
    if not tr:
        return None
    for x in tr:                      # 有处置表述的优先，没有就给最早那条转述
        if x["tier"] == "official":
            return x
    return tr[0]


def media_hit(conn: sqlite3.Connection, ents: list[str],
              since: str | None = None, until: str | None = None) -> dict | None:
    """官媒网站（source_class='官媒'）里与本事件直接相关的稿子。

    2026-12-04 实测：7 家官媒站采的是正面宣传稿，对本地负面事件几乎零覆盖
    （「金屋」「丸子」「环境监测」全为零），所以这条命中率天然很低——有则出
    「官媒报道」节点，无则静默，不做任何补位。检索用事件实体（含前 4 字），
    避免「火灾→消防演练宣传稿」这类泛词误挂。
    """
    if not ents or not since:
        return None
    probe = list(dict.fromkeys([e for e in ents] + [e[:4] for e in ents if len(e) >= 4]))
    if not probe:
        return None
    ent_sql = " OR ".join(["p.content LIKE ?"] * len(probe))
    sql = (f"""SELECT p.published_at, p.platform, s.name AS src, p.url,
                      substr(p.content, 1, 200) AS ct
                 FROM posts p LEFT JOIN sources s ON s.source_id = p.source_id
                WHERE p.source_class = '官媒' AND p.published_at BETWEEN ? AND ?
                  AND ({ent_sql})
                ORDER BY p.published_at LIMIT 3""")
    args = ([since + " 00:00:00", (until or since) + " 23:59:59"]
            + [f"%{e}%" for e in probe])
    try:
        r = conn.execute(sql, args).fetchone()
    except sqlite3.OperationalError:
        return None
    if not r:
        return None
    return {"at": r["published_at"], "platform": "官媒", "nick": r["src"] or "",
            "url": r["url"], "text": r["ct"] or "", "tier": "media"}


_CN_DATE = re.compile(r"(?:(20\d{2})\s*年)?\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def background_date(conn: sqlite3.Connection, eid: int, first_ct: str,
                    first_day: str, until: str | None = None) -> tuple[str, int] | None:
    """旧案事发日候选：返回 (日期, 距首现天数)。

    首帖正文优先；首帖没有日期时（实测「金屋大厦火灾」首帖只有 160 字摘要），
    退到全部成员帖正文统计——但要求同一日期被 ≥2 条帖提到，防止把某条帖里
    的合同期限、裁判文书日期当成事发日。
    """
    cand = [(d, first_day) for d in event_dates_in(first_ct or "", first_day)]
    if not cand:
        cnt: dict[str, int] = {}
        try:
            rows = conn.execute(
                """SELECT substr(p.content, 1, 400) AS ct FROM event_posts ep
                     JOIN posts p ON p.id = ep.post_id
                    WHERE ep.event_id = ? AND p.published_at <= ?""",
                (eid, (until or first_day) + " 23:59:59")).fetchall()
        except sqlite3.OperationalError:
            rows = []
        for r in rows:
            for d in event_dates_in(r["ct"] or "", first_day):
                cnt[d] = cnt.get(d, 0) + 1
        cand = [(d, first_day) for d, n in cnt.items() if n >= 2]
    best = None
    for d, _ in cand:
        try:
            gap = (date.fromisoformat(first_day) - date.fromisoformat(d)).days
        except Exception:
            continue
        if 7 <= gap <= 730 and (best is None or d > best[0]):
            best = (d, gap)
    return best


def event_dates_in(text: str, near_day: str) -> list[str]:
    """抽出正文里所有「X 月 X 日」，还原成年份，返回按时间正序的日期列表。

    旧案被央媒重提时，首帖正文常写「3 月 28 日晚……」（事发日），而采集日是
    11 月 26 日。首帖开头往往还有「11 月 26 日电」这类发稿日，所以取全部候选、
    由调用方挑「早于首现 7 天以上的最晚一个」。
    """
    if not text:
        return []
    try:
        near = date.fromisoformat(near_day)
    except Exception:
        return []
    out: list[str] = []
    for m in _CN_DATE.finditer(text):
        y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
        year = int(y) if y else near.year
        try:
            cand = date(year, mo, d)
        except ValueError:
            continue
        if not y and (cand - near).days > 60:        # 无年份且明显在未来 → 去年
            try:
                cand = date(year - 1, mo, d)
            except ValueError:
                continue
        out.append(cand.isoformat())
    return sorted(set(out))


def _heat_txt(n: int) -> str:
    """热度按万折算——平台量纲千级到百万级都有，原始数字读者无感。"""
    n = int(n or 0)
    if n >= 10000:
        return f"{n / 10000:.1f} 万"
    return str(n)


def _fmt_day(s: str) -> str:
    return (s or "")[:10]


def _clip(s: str, n: int = 80) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[:n] + "…"


def timeline(conn: sqlite3.Connection, eid: int, day: str | None = None,
             status: str | None = None) -> dict | None:
    """单个事件的时间线。day 传截止日（默认事件最后活跃日），用于生成「截至」口径。

    status 由调用方按 as_of(day) 传入——events 表里存的是「跑批那天」的状态，
    回看历史日期时会把 12-03 还只是「降温中」的事件按今天判成已平息。

    返回 {eid, name, summary, status, days:[{day,new_posts,day_heat}], nodes:[...],
          hot:{wb,dy}, official:{...}|None, media:{...}|None, fall:{...}|None, peak:{...}}
    """
    ev = conn.execute(
        "SELECT id, name, keywords, summary, sentiment, risk, first_seen, last_seen,"
        " first_day, last_day, posts_total, heat_peak, status FROM events WHERE id=?",
        (eid,)).fetchone()
    if not ev:
        return None
    ev = dict(ev)
    if status:
        ev["status"] = status
    day = day or ev["last_day"] or _fmt_day(ev["last_seen"])
    try:
        drow = conn.execute(
            """SELECT day, new_posts, cum_posts, day_heat FROM event_days
                WHERE event_id=? AND day<=? ORDER BY day""", (eid, day)).fetchall()
    except sqlite3.OperationalError:
        drow = []
    days = [{"day": r["day"], "new_posts": int(r["new_posts"] or 0),
             "day_heat": int(r["day_heat"] or 0),
             "cum_posts": int(r["cum_posts"] or 0)} for r in drow]
    if not days:
        return None

    peak_posts = max(days, key=lambda d: d["new_posts"])
    peak_heat = max(days, key=lambda d: d["day_heat"])
    # 首帖也按截止日截断：回看 11-27 时，若首帖是 11-26 的仍应取 11-26，
    # 但后期补挂进来的更早帖不能越过截止日
    first = conn.execute(
        """SELECT p.published_at, p.platform, p.nickname, p.url,
                  substr(p.content, 1, 400) AS ct
             FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id = ? AND p.published_at <= ?
            ORDER BY p.published_at LIMIT 1""",
        (eid, day + " 23:59:59")).fetchone()

    # 回落：新帖量跌到峰值 30% 以下，且此后不再回到峰值 50% 以上。
    # 只在事件已转 cooling 时才算——发酵中的事件说「此后未再反弹」是错的
    # （实测「太原消防培训开班」当日还有新帖，却因单日低点被判回落）。
    fall = None
    if peak_posts["new_posts"] >= 6 and ev["status"] != "active":
        for i, d in enumerate(days):
            if d["new_posts"] <= peak_posts["new_posts"] * 0.3:
                if max(x["new_posts"] for x in days[i:]) <= peak_posts["new_posts"] * 0.5:
                    fall = {"day": d["day"], "n": d["new_posts"],
                            "pct": round(d["new_posts"] / peak_posts["new_posts"] * 100)}
                    break

    # 热搜只在事件生命周期内找（前后各放宽 1 天）：话题常在帖被采到之前就上榜
    _fd = ev["first_day"] or day
    _ld = ev["last_day"] or day
    _since = (date.fromisoformat(_fd) - timedelta(days=1)).isoformat()
    _until = min(day, (date.fromisoformat(_ld) + timedelta(days=1)).isoformat())
    hot = hot_span(conn, event_cores(ev["name"], ev["keywords"]), _since, _until)

    # 单日事件（且没上过热搜）：跨度为 0，不做「发酵—回落」叙事，但仍要给出
    # 「什么时候起、现在什么状态」。原来这里直接 return None，83 条在册事件里 52 条
    # 点进去是一片空白（2026-12-07 全量对账发现），读者会误以为事件不存在。
    # 现在照常出节点，只是标记 single，调用方可以据此少说点话。
    single = len(days) < 2 and not hot

    ents = official_cores(ev["name"], ev["keywords"])
    track = official_track(conn, eid, ents, _since, _until)
    off = None
    if track:
        off = next((x for x in track if x["tier"] == "official"), track[0])
    med = media_hit(conn, ents, _since, _until)
    if off and med and _fmt_day(med["at"]) <= _fmt_day(off["at"]):
        med = None                                   # 官媒稿早于官方口径时才有独立价值
    if off and med and med["url"] and off["url"] and med["url"] == off["url"]:
        med = None

    nodes = [{
        "date": _fmt_day(first["published_at"] if first else ev["first_seen"]),
        "time": (first["published_at"] or "")[11:16] if first else "",
        "kind": "first", "title": "首次进入采集",
        "text": f"{first['platform'] if first else ''} @{first['nickname'] if first else ''}："
                f"{_clip(first['ct'] if first else '', 70)}",
        "url": (first["url"] if first else None),
    }]
    # 旧案背景：正文写到的事发日，比进入采集早 7 天以上才单列
    _first_day = _fmt_day(first["published_at"] if first else ev["first_seen"])
    _bkg = background_date(conn, eid, (first["ct"] if first else "") or "", _first_day, day)
    if _bkg:
        bkg, gap = _bkg
        nodes.insert(0, {
            "date": bkg, "time": "", "kind": "background",
            "title": f"事发时间：{bkg[5:].replace('-', '月')}日（据帖文正文）",
            "text": f"帖文所述事发日，比本系统首次采到早 {gap} 天（不是观测起点）",
            "url": None,
        })
    if "wb" in hot:
        h = hot["wb"]
        nodes.append({
            "date": _fmt_day(h["first"]), "time": h["first"][11:16], "kind": "hot",
            "title": f"登上太原同城热搜（最高第 {h['best_rank']} 位）",
            "text": f"{h['topic']}　在榜 {h['snaps']} 个快照，最后一次在榜 {_fmt_day(h['last'])} "
                    f"{h['last'][11:16]}", "url": None,
        })
    elif "dy" in hot:
        h = hot["dy"]
        nodes.append({
            "date": _fmt_day(h["first"]), "time": h["first"][11:16], "kind": "hot",
            "title": f"进入抖音热榜（第 {h['best_rank']} 位）",
            "text": h["topic"], "url": None,
        })
    if peak_posts["new_posts"] >= 3 and len(days) >= 2:
        # 单日事件的「峰值」就是全部帖量，写成峰值毫无信息量，跳过
        _htxt = f"当日互动量（赞+评+转）{_heat_txt(peak_heat['day_heat'])}"
        if peak_heat["day"] != peak_posts["day"]:
            _htxt = (f"当日 {peak_posts['new_posts']} 帖；互动量峰值在 {peak_heat['day'][5:]}，"
                     f"为 {_heat_txt(peak_heat['day_heat'])}")
        nodes.append({
            "date": peak_posts["day"], "time": "", "kind": "peak",
            "title": f"发帖峰值 {peak_posts['new_posts']} 帖",
            "text": _htxt, "url": None,
        })
    if med:
        nodes.append({
            "date": _fmt_day(med["at"]), "time": (med["at"] or "")[11:16],
            "kind": "media", "title": f"官媒报道（{med['nick']}）",
            "text": _clip(med["text"], 80), "url": med["url"],
        })
    # 官方口径按演进链出节点：第一条「首次回应」，之后每有措辞推进就单列一条
    first_url = first["url"] if first else None
    for i, o in enumerate(track):
        if first and o["url"] and o["url"] == first_url:
            continue
        if i == 0:
            label = ("官方首次发声（处置/结论）" if o["tier"] == "official"
                     else "官方口径首次出现（媒体转述）")
        else:
            ph = "、".join(o.get("phrases") or [])
            if o["tier"] == "official":
                label = f"官方处置推进（{ph}）" if ph else "官方处置推进"
            else:
                label = f"媒体跟进转述（{ph}）" if ph else "媒体跟进转述"
        nodes.append({
            "date": _fmt_day(o["at"]), "time": (o["at"] or "")[11:16],
            "kind": "official" if o["tier"] == "official" else "relay",
            "title": label,
            "text": f"{o['platform']} @{o['nick']}：{_clip(o['text'], 80)}",
            "url": o["url"],
        })
    if fall:
        nodes.append({
            "date": fall["day"], "time": "", "kind": "fall",
            "title": "量级回落",
            "text": f"当日新帖 {fall['n']} 帖，降至峰值的 {fall['pct']}%，此后未再反弹",
            "url": None,
        })
    # 二次发酵：静默 ≥3 天（采集正常但零新帖）后又冒出来，单列一条，
    # 否则读者只会看到「量级回落…此后未再反弹」，与次日 30 帖的累计数自相矛盾。
    try:
        from resurgence import episodes as _resurge_episodes
        for ep in _resurge_episodes(conn, eid):
            if ep["resume_day"] > day or ep["blind_days"]:
                continue
            nodes.append({
                "date": ep["resume_day"], "time": "", "kind": "resurge",
                "title": f"二次发酵：停 {ep['quiet_days']} 天后重新出现",
                "text": f"{ep['last_active'][5:]} 之后连续 {ep['quiet_days']} 天零新帖，"
                        f"{ep['resume_day'][5:]} 又冒出 {ep['resume_posts']} 帖",
                "url": None,
            })
    except Exception as exc:  # noqa: BLE001 —— 回流节点缺失不影响主时间线
        print(f"[timeline] 二次发酵节点跳过: {type(exc).__name__}: {exc}")
    # 累计数与最近一条都按截止日重算：回看 11-27 时不能报「累计 229 帖（含 12-01 的帖）」
    _cum = days[-1]["cum_posts"] or sum(d["new_posts"] for d in days)
    _last = conn.execute(
        """SELECT p.published_at FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id = ? AND p.published_at <= ?
            ORDER BY p.published_at DESC LIMIT 1""",
        (eid, day + " 23:59:59")).fetchone()
    _last_at = (_last["published_at"] if _last else ev["last_seen"]) or ""
    nodes.append({
        "date": _fmt_day(_last_at) or day,
        "time": _last_at[11:16],
        "kind": "now",
        "title": "当前状态：" + {"active": "发酵中", "cooling": "降温中",
                                "closed": "已平息"}.get(ev["status"], ev["status"]),
        "text": f"累计 {_cum} 帖，最近一条 {_fmt_day(_last_at)} {_last_at[11:16]}",
        "url": None,
    })
    nodes.sort(key=lambda n: (n["date"], n["time"] or "12:00"))
    # 「当前状态」永远收尾：同日 12:00 的回落节点会把它压在中间
    nodes.sort(key=lambda n: 1 if n["kind"] == "now" else 0)

    return {"eid": eid, "name": ev["name"], "status": ev["status"],
            "summary": _clip(ev["summary"], 60),
            "single": single,
            "days": days, "nodes": nodes, "hot": hot, "official": off,
            "official_track": track, "media": med, "fall": fall,
            "peak": {"posts_day": peak_posts["day"], "posts": peak_posts["new_posts"],
                     "heat_day": peak_heat["day"], "heat": peak_heat["day_heat"]}}


# 节点保留优先级（2026-12-04 二次调整）：官方演进链会一次挂出 3-4 条节点，
# 若官方排在峰值/回落之前，超限时会先把「哪天量掉下来」砍掉，答非所问。
# 现在的顺序 = 用户问题的先后：什么时候起 → 什么时候上热搜 → 峰在哪 → 哪天掉 → 官方怎么变。
NODE_PRIORITY = ("background", "first", "hot", "peak", "resurge", "fall",
                 "official", "relay", "media", "now")


def trim_nodes(nodes: list[dict], n: int = 8) -> list[dict]:
    """节点超限时按优先级保留，再按时间排回去（now 收尾）。now 永远保留。"""
    if len(nodes) <= n:
        return nodes
    tail = [x for x in nodes if x["kind"] == "now"]
    body = [x for x in nodes if x["kind"] != "now"]
    keep: list[dict] = []
    for k in NODE_PRIORITY:
        if k == "now":
            continue
        keep += [x for x in body if x["kind"] == k]
    out = keep[:max(1, n - len(tail))] + tail
    out.sort(key=lambda x: (x["date"], x["time"] or "12:00"))
    out.sort(key=lambda x: 1 if x["kind"] == "now" else 0)
    return out


def brief(tl: dict, max_nodes: int = 8) -> dict:
    """给网页的精简版：节点按优先级裁到 max_nodes，text 截 80 字。"""
    if not tl:
        return {}
    nodes = trim_nodes(tl["nodes"], max_nodes)
    return {"sm": tl.get("summary") or "",
            "st": tl.get("status") or "",
            "single": bool(tl.get("single")),
            "nodes": [{"d": n["date"], "t": n["time"], "k": n["kind"],
                       "ti": n["title"], "x": _clip(n["text"], 80), "u": n["url"]}
                      for n in nodes],
            "days": tl["days"][-14:],
            "hot": tl.get("hot") or {}}


def main() -> int:
    import sys
    from db import get_conn
    conn = get_conn()
    ids = [int(x) for x in sys.argv[1:]] or [
        r[0] for r in conn.execute(
            "SELECT id FROM events WHERE status IN ('active','cooling')"
            " ORDER BY heat_peak DESC LIMIT 5")]
    for eid in ids:
        tl = timeline(conn, eid)
        if not tl:
            print(f"[{eid}] 无数据")
            continue
        print("=" * 68)
        print(f"{tl['name']}  [{tl['status']}]  " +
              " ".join(f"{d['day'][5:]}:{d['new_posts']}" for d in tl["days"]))
        for n in tl["nodes"]:
            print(f"  {n['date']} {n['time']:>5}  {n['kind']:8} {n['title']}  | {n['text'][:60]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
