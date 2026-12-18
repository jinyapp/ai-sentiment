#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_episode.py — 从 sentiment.db 生成一期 episode 数据

--days 控制 UGC 观察窗，默认 7 天；跑历史场次复盘时给 30 或 60。
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "..", "data", "sentiment.db")
TEMPLATE = os.path.join(HERE, "openmotion-template.json")

PAIN_WORDS = {
    "排队": ["排队", "等很久", "排号", "排了", "人太多"],
    "停车": ["停车", "车位", "没地儿停"],
    "动线": ["找不到", "绕", "入口不好找", "动线"],
    "配套": ["厕所", "卫生间", "饮水", "没地方坐"],
}
BOOKING_RANK = {"sold_out": 3, "required": 2, "unknown": 1, "none": 0}


def load(conn, days, window_start, window_end):
    """window_end 为空表示到今天"""
    events = [dict(r) for r in conn.execute("""
        SELECT e.event_id, e.title, p.poi_id, p.poi_name AS venue,
               e.end_date, e.price, e.booking, e.start_date
        FROM official_event e JOIN poi p ON p.poi_id = e.poi_id
        WHERE e.status='active'
        ORDER BY (e.end_date IS NULL), e.end_date
    """)]
    if window_end:
        q = """SELECT * FROM ugc_tagged WHERE is_commercial=0 AND photo_cnt>=1
               AND date(published_at) BETWEEN date(?) AND date(?)"""
        ugc = [dict(r) for r in conn.execute(q, (window_start, window_end))]
    else:
        q = """SELECT * FROM ugc_tagged WHERE is_commercial=0 AND photo_cnt>=1
               AND date(published_at) >= date('now','localtime', ?)"""
        ugc = [dict(r) for r in conn.execute(q, (f"-{days} day",))]
    return events, ugc


def group_events(events):
    g = defaultdict(list)
    for e in events:
        g[e["poi_id"]].append(e)
    out = []
    for poi_id, evs in g.items():
        ends = [e["end_date"] for e in evs if e["end_date"]]
        out.append({
            "poi_id": poi_id,
            "venue": evs[0]["venue"],
            "titles": [e["title"] for e in evs],
            "end_date": min(ends) if ends else None,
            "booking": max((e["booking"] for e in evs), key=lambda b: BOOKING_RANK.get(b, 1)),
            "price": min(e["price"] or 0 for e in evs),
        })
    out.sort(key=lambda x: (x["end_date"] is None, x["end_date"] or "9999"))
    return out


def build_timeline(events, limit):
    today = date.today()
    out = []
    for e in events[:limit]:
        end = e["end_date"]
        days = (date.fromisoformat(end) - today).days if end else None
        out.append({"name": e["title"], "venue": e["venue"], "endDate": end,
                    "daysLeft": days, "free": (e["price"] or 0) == 0,
                    "urgent": days is not None and 0 <= days <= 14})
    return out


def build_compare(groups, ugc):
    by_poi = defaultdict(list)
    for u in ugc:
        if u["poi_id"]:
            by_poi[u["poi_id"]].append(u)
    rows = []
    for g in groups:
        items = by_poi.get(g["poi_id"], [])
        n = len(items)
        crowd = round(sum(i["crowd_hit"] for i in items) / n, 1) if n else None
        senti = round(sum((i["sentiment"] if i["sentiment"] is not None else 0) for i in items) / n, 2) if n else None
        photos = round(sum(i["photo_cnt"] for i in items) / n, 1) if n else None
        if n == 0:
            gap = "样本不足"
        elif n < 3:
            gap = "样本偏少"
        elif (crowd or 0) >= 2:
            gap = "用户反馈更挤"
        else:
            gap = "与官方口径接近"
        rows.append({
            "name": g["venue"],
            "exhibitions": g["titles"],
            "official": {"booking": g["booking"], "price": g["price"], "endDate": g["end_date"] or "常设"},
            "real": {"ugcCount": n, "crowdHit": crowd, "sentiment": senti, "avgPhotos": photos},
            "gap": gap,
        })
    return rows


EXHIBIT_HINT = ("展", "馆", "看展", "文物", "特展", "临展", "展厅", "陈列")
# 官媒口径、攻略号、纯地名串联，都不算用户体验
QUOTE_BLOCK = ("主持人", "记者", "通讯员", "编辑", "推荐", "攻略", "团购", "打卡路线",
               "欢迎来", "欢迎朋友", "我的家乡", "👇", "✨", "比心")
# 没有主观判断的句子不是体验，宁缺毋滥
QUOTE_SUBJECTIVE = ("我", "感觉", "真的", "值得", "失望", "没想到", "居然", "其实",
                    "建议", "一般", "还行", "惊艳", "踩雷", "排队", "挤", "人少", "人多")


def fetch_comment_quotes(conn, keep_pois, days, win_from, win_to):
    """体验原话主要在评论区，按帖子归属到点位"""
    if win_from:
        rows = conn.execute("""
            SELECT c.content AS quote, c.platform, c.liked_count AS like_cnt, u.poi_id
            FROM comments c JOIN ugc_tagged u ON u.post_id = c.post_id
            WHERE u.poi_id IN (%s) AND c.content IS NOT NULL
              AND date(c.published_at) BETWEEN date(?) AND date(?)
        """ % ",".join("?" * len(keep_pois)), (*keep_pois, win_from, win_to or date.today().isoformat())).fetchall()
    else:
        rows = conn.execute("""
            SELECT c.content AS quote, c.platform, c.liked_count AS like_cnt, u.poi_id
            FROM comments c JOIN ugc_tagged u ON u.post_id = c.post_id
            WHERE u.poi_id IN (%s) AND c.content IS NOT NULL
              AND date(c.published_at) >= date('now','localtime', ?)
        """ % ",".join("?" * len(keep_pois)), (*keep_pois, f"-{days} day")).fetchall()
    return [dict(r) for r in rows]


def build_quotes(ugc, keep_pois, limit=3, extra=None, min_like=10):
    """只从有时间轴点位的样本里挑，优先含看展语境的；攒不够就少给，不凑数"""
    pool = list(ugc) + list(extra or [])
    pool = [u for u in pool
            if u.get("poi_id") in keep_pois and u.get("quote")
            and 12 <= len(u["quote"]) <= 45
            and (u.get("like_cnt") or 0) >= min_like
            and "#" not in u["quote"] and "→" not in u["quote"]
            and any(s in u["quote"] for s in QUOTE_SUBJECTIVE)
            and not any(b in u["quote"] for b in QUOTE_BLOCK)
            and u["quote"].count("、") < 3]
    scored = []
    for u in pool:
        bonus = 2 if any(h in u["quote"] for h in EXHIBIT_HINT) else 0
        scored.append((bonus, u["like_cnt"] or 0, u))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [{"text": u["quote"], "platform": u.get("platform", ""), "score": u.get("like_cnt") or u.get("score") or 0,
             "exhibitContext": bool(s[0])} for s, _, u in [(x, x[1], x[2]) for x in scored[:limit]]]


def build_heat(ugc, keep_pois):
    buckets = {h: 0 for h in range(7, 22)}
    for u in ugc:
        h = u["time_slot"]
        if u["poi_id"] in keep_pois and isinstance(h, int) and h in buckets:
            buckets[h] += 1 + (u["crowd_hit"] or 0)
    if not any(buckets.values()):
        return []
    peak = max(buckets.values())
    return [{"hour": h, "weight": round(v / peak, 2)} for h, v in buckets.items()]


def build_warnings(ugc, keep_pois, limit=2):
    hits = {}
    for u in ugc:
        if u["poi_id"] not in keep_pois:
            continue
        q = u["quote"] or ""
        for k, ws in PAIN_WORDS.items():
            if any(w in q for w in ws):
                hits[k] = hits.get(k, 0) + 1
    top = sorted(hits.items(), key=lambda x: -x[1])[:limit]
    return [f"{k}被提最多，{v} 条相关反馈" if i == 0 else f"其次是{k}，{v} 条相关反馈"
            for i, (k, v) in enumerate(top)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", default=date.today().strftime("%m%d"))
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--from", dest="win_from", default="")
    ap.add_argument("--to", dest="win_to", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--top", type=int, default=6)
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    events, ugc = load(conn, args.days, args.win_from, args.win_to)
    groups = group_events(events)
    keep = {g["poi_id"] for g in groups}
    cquotes = fetch_comment_quotes(conn, keep, args.days, args.win_from, args.win_to) if keep else []
    conn.close()

    timeline = build_timeline(events, args.top)
    compare = build_compare(groups, ugc)
    quotes = build_quotes(ugc, keep, extra=cquotes)
    heat = build_heat(ugc, keep)
    warnings = build_warnings(ugc, keep)

    urgent = [t for t in timeline if t["urgent"]]
    suggest = max(1, min(len(timeline), len(urgent) + 1, 3))
    enough = sum(1 for c in compare if c["real"]["ugcCount"] >= 3)

    # 人流信号落在哪：这是决定「做谁的内容」的依据
    crowd_map = defaultdict(int)
    name_map = {g["poi_id"]: g["venue"] for g in groups}
    for u in ugc:
        if u["crowd_hit"]:
            crowd_map[u["poi_id"]] += u["crowd_hit"]
    hotspots = sorted(({"venue": name_map.get(k) or k, "hit": v} for k, v in crowd_map.items()),
                      key=lambda x: -x["hit"])[:5]

    episode = {
        "id": args.episode,
        "publishDate": date.today().isoformat(),
        "window": args.win_from + "~" + (args.win_to or date.today().isoformat()) if args.win_from else f"近{args.days}天",
        "recipe": "official_vs_real" if enough else "exhibition_roundup",
        "data": {
            "timeline": timeline,
            "compare": compare,
            "heat": heat,
            "quotes": quotes,
            "warnings": warnings,
            "stats": {
                "ugcTotal": len(ugc),
                "poiWithSample": enough,
                "reliableEnough": enough >= 2,
                "crowdHotspots": hotspots,
                "note": "样本充足" if enough >= 2 else "样本不足，不宜下流量结论",
            },
            "footer": "展期来自各馆公开信息，出行前请再核对一次。数据为公开内容聚合统计，仅反映讨论热度，不代表实际客流。",
        },
        "copy": {
            "title": args.title or f"太原这周 {len(timeline)} 个展，我劝你只跑 {suggest} 个",
            "sub": (urgent[0]["name"].split("·")[0].strip() + " 快撤了") if urgent else "本周照常开放",
            "badge": f"距闭展 {urgent[0]['daysLeft']} 天" if urgent else "本周可看",
            "voice": "先看快结束的那个，剩下的按路线合并成两次",
        },
    }

    bundle = {"template": None, "episode": episode}
    if os.path.exists(TEMPLATE):
        bundle["template"] = json.load(open(TEMPLATE, encoding="utf-8"))
    out = os.path.join(HERE, f"episode-{args.episode}.json")
    json.dump(bundle, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    print(f"[ok] 展 {len(timeline)} / 馆 {len(groups)} / UGC {len(ugc)} 条 / 达样本线 {enough} 馆")
    print(f"[ok] 标题：{episode['copy']['title']}")
    print(f"[ok] {out}")


if __name__ == "__main__":
    main()