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
# 「官方口径」强短语：既可能出现在官方原发里，也可能出现在媒体转述里
OFFICIAL_PHRASES = ("情况通报", "警情通报", "通报称", "情况说明", "经查", "经核实",
                    "成立调查组", "联合调查组", "市委常委会", "市政府", "回应称",
                    "官方回应", "事故调查", "处理结果", "已立案", "已查封", "问责")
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


def official_hit(conn: sqlite3.Connection, eid: int) -> dict | None:
    """官方/权威发声的最早一条。

    tier: official=账号像官方发布主体；relay=媒体或个人转述官方口径。
    两条都返回，但文案必须区分——把转述写成「官方回应」是舆情报告里的硬伤。
    """
    try:
        rows = conn.execute(
            """SELECT p.published_at, p.platform, p.nickname, p.url,
                      substr(p.content, 1, 160) AS ct
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id = ? ORDER BY p.published_at""", (eid,)).fetchall()
    except sqlite3.OperationalError:
        return None
    relay = None
    for r in rows:
        t = r["ct"] or ""
        if not any(x in t for x in OFFICIAL_PHRASES):
            continue
        item = {"at": r["published_at"], "platform": r["platform"],
                "nick": r["nickname"], "url": r["url"], "text": t}
        if any(x in (r["nickname"] or "") for x in OFFICIAL_ACCOUNTS):
            item["tier"] = "official"
            return item
        if relay is None:
            item["tier"] = "relay"
            relay = item
    return relay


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


def timeline(conn: sqlite3.Connection, eid: int, day: str | None = None) -> dict | None:
    """单个事件的时间线。day 传截止日（默认事件最后活跃日），用于生成「截至」口径。

    返回 {eid, name, status, days:[{day,new_posts,day_heat}], nodes:[...],
          hot:{wb,dy}, official:{...}|None, fall:{...}|None, peak:{...}}
    """
    ev = conn.execute(
        "SELECT id, name, keywords, sentiment, risk, first_seen, last_seen,"
        " first_day, last_day, posts_total, heat_peak, status FROM events WHERE id=?",
        (eid,)).fetchone()
    if not ev:
        return None
    ev = dict(ev)
    day = day or ev["last_day"] or _fmt_day(ev["last_seen"])
    try:
        drow = conn.execute(
            """SELECT day, new_posts, cum_posts, day_heat FROM event_days
                WHERE event_id=? AND day<=? ORDER BY day""", (eid, day)).fetchall()
    except sqlite3.OperationalError:
        drow = []
    days = [{"day": r["day"], "new_posts": int(r["new_posts"] or 0),
             "day_heat": int(r["day_heat"] or 0)} for r in drow]
    if not days:
        return None

    peak_posts = max(days, key=lambda d: d["new_posts"])
    peak_heat = max(days, key=lambda d: d["day_heat"])
    first = conn.execute(
        """SELECT p.published_at, p.platform, p.nickname, p.url,
                  substr(p.content, 1, 160) AS ct
             FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id = ? ORDER BY p.published_at LIMIT 1""", (eid,)).fetchone()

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
    off = official_hit(conn, eid)

    nodes = [{
        "date": _fmt_day(first["published_at"] if first else ev["first_seen"]),
        "time": (first["published_at"] or "")[11:16] if first else "",
        "kind": "first", "title": "首次进入采集",
        "text": f"{first['platform'] if first else ''} @{first['nickname'] if first else ''}："
                f"{_clip(first['ct'] if first else '', 70)}",
        "url": (first["url"] if first else None),
    }]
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
    if peak_posts["new_posts"] >= 3:
        nodes.append({
            "date": peak_posts["day"], "time": "12:00", "kind": "peak",
            "title": f"发帖峰值 {peak_posts['new_posts']} 帖",
            "text": f"当日聚合热度 {_heat_txt(peak_heat['day_heat'])}",
            "url": None,
        })
    if off and not (first and off["url"] and off["url"] == first["url"]):
        label = ("官方发声" if off["tier"] == "official"
                 else "官方口径出现（媒体或账号转述）")
        nodes.append({
            "date": _fmt_day(off["at"]), "time": (off["at"] or "")[11:16],
            "kind": "official" if off["tier"] == "official" else "relay",
            "title": label,
            "text": f"{off['platform']} @{off['nick']}：{_clip(off['text'], 80)}",
            "url": off["url"],
        })
    if fall:
        nodes.append({
            "date": fall["day"], "time": "12:00", "kind": "fall",
            "title": "量级回落",
            "text": f"当日新帖 {fall['n']} 帖，降至峰值的 {fall['pct']}%，此后未再反弹",
            "url": None,
        })
    nodes.append({
        "date": _fmt_day(ev["last_seen"]) or day,
        "time": (ev["last_seen"] or "")[11:16],
        "kind": "now",
        "title": "当前状态：" + {"active": "发酵中", "cooling": "降温中"}.get(ev["status"], ev["status"]),
        "text": f"累计 {ev['posts_total']} 帖，最近一条 {_fmt_day(ev['last_seen'])} "
                f"{(ev['last_seen'] or '')[11:16]}",
        "url": None,
    })
    nodes.sort(key=lambda n: (n["date"], n["time"] or "12:00"))
    # 「当前状态」永远收尾：同日 12:00 的回落节点会把它压在中间
    nodes.sort(key=lambda n: 1 if n["kind"] == "now" else 0)

    return {"eid": eid, "name": ev["name"], "status": ev["status"],
            "days": days, "nodes": nodes, "hot": hot, "official": off,
            "fall": fall,
            "peak": {"posts_day": peak_posts["day"], "posts": peak_posts["new_posts"],
                     "heat_day": peak_heat["day"], "heat": peak_heat["day_heat"]}}


def brief(tl: dict, max_nodes: int = 6) -> dict:
    """给网页的精简版：节点裁到 max_nodes，text 截 80 字。"""
    if not tl:
        return {}
    nodes = tl["nodes"]
    if len(nodes) > max_nodes:
        keep = {"first", "hot", "official", "relay", "now"}
        nodes = [n for n in nodes if n["kind"] in keep][:max_nodes]
    return {"nodes": [{"d": n["date"], "t": n["time"], "k": n["kind"],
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
