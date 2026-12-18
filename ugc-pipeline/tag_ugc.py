#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tag_ugc.py — 把 posts 里的太原文旅内容打标进 ugc_tagged

不改原表，只读 posts / analyses，写 ugc_tagged。
建表 + 灌 POI/展期 + 打标一次完成，可重复执行（幂等）。

用法: python tag_ugc.py [--days 180]
"""
import argparse
import csv
import json
import os
import re
import sqlite3
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "..", "data", "sentiment.db")
SCHEMA = os.path.join(HERE, "schema_sqlite.sql")
POI_CSV = os.path.join(HERE, "seeds_poi.csv")

OPEN_HOURS = "9:00-17:00，16:00 停止入馆，周一闭馆"
EVENTS = [
    ("EV-SXBWY-GJ", "SXBWY", "中国古建看山西 · 光影艺术展", "2026-12-08", "2026-12-22", 0, OPEN_HOURS, "required"),
    ("EV-SXBWY-TY", "SXBWY", "寻找最初的中国 · 文明探源展", "2026-06-01", "2027-02-21", 0, OPEN_HOURS, "required"),
    ("EV-SXBWY-FS", "SXBWY", "明清服饰展", "2026-09-01", "2027-02-21", 0, OPEN_HOURS, "required"),
    ("EV-SXBWY-LQ", "SXBWY", "力群版画艺术展", "2026-09-01", "2027-02-21", 0, OPEN_HOURS, "required"),
    ("EV-QTBWG-YY", "QTBWG", "玉出江汉 · 石家河遗址出土文物展", "2026-09-01", "2027-01-03", 0, OPEN_HOURS, "none"),
    ("EV-TYSBWG-CS", "TYSBWG", "太原历史陈列 · 常设展", "2026-01-01", None, 0, OPEN_HOURS, "none"),
    ("EV-JSBWG-DJ", "JSBWG", "天下晋商 · 常设展", "2026-01-01", None, 0, "9:00-17:00，周一闭馆", "none"),
]

CROWD_WORDS = ["人多", "排队", "挤", "爆满", "排长队", "人从众", "人巨多", "根本进不去", "限流"]
COMMERCIAL_WORDS = ["团购", "购票链接", "链接在评", "探店", "感谢邀请", "商务合作", "领取优惠", "扫码购票", "门票链接", "私信我"]

# 命中别名后紧跟这些字，视为路名/机构名，不算景点
FALSE_TAIL = set("路街桥站口巷小区学校医院院派")

RE_CLOCK = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")
RE_CN_HOUR = re.compile(r"(早上|上午|中午|下午|傍晚|晚上)?\s*([一二三四五六七八九十]{1,3}|\d{1,2})\s*点")
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
          "十一": 11, "十二": 12}
PERIOD = {"早上": 0, "上午": 0, "中午": 0, "下午": 12, "傍晚": 12, "晚上": 12}


def cn_to_int(s):
    if s.isdigit():
        return int(s)
    return CN_NUM.get(s)


def build_alias_map(conn):
    rows = conn.execute("SELECT poi_id, alias FROM poi WHERE alias IS NOT NULL").fetchall()
    pairs = []
    for poi_id, alias in rows:
        for a in alias.split("|"):
            a = a.strip()
            if a:
                pairs.append((a, poi_id))
    pairs.sort(key=lambda x: -len(x[0]))
    return pairs


def match_poi(text, alias_map):
    """返回最长匹配的 poi_id，跳过路名等误命中"""
    if not text:
        return None
    for alias, poi_id in alias_map:
        start = 0
        while True:
            i = text.find(alias, start)
            if i < 0:
                break
            nxt = text[i + len(alias)] if i + len(alias) < len(text) else ""
            if nxt not in FALSE_TAIL:
                return poi_id
            start = i + 1
    return None


def extract_time_slot(text):
    if not text:
        return None
    for m in RE_CLOCK.finditer(text):
        h = int(m.group(1))
        if 0 <= h <= 23:
            return h
    for m in RE_CN_HOUR.finditer(text):
        period, num = m.group(1), m.group(2)
        h = cn_to_int(num)
        if h is None or not 0 <= h <= 12:
            continue
        return (h % 12) + PERIOD.get(period or "上午", 0)
    return None


def count_photos(platform, raw_json):
    if platform == "dy":
        return 1
    if not raw_json:
        return 0
    try:
        d = json.loads(raw_json)
    except Exception:
        return 0
    il = d.get("image_list")
    if isinstance(il, str) and il.strip():
        return len([x for x in re.split(r"[,|]\s*", il) if x.startswith("http")])
    if isinstance(il, list):
        return len(il)
    if d.get("video_url") or d.get("video_download_url"):
        return 1
    return 0


def pick_quote(text, poi_id, alias_map):
    """取含点位名的第一句，原样截取，不改写"""
    if not text:
        return None
    aliases = [a for a, p in alias_map if p == poi_id]
    sents = re.split(r"[。！？\n]", text)
    for s in sents:
        s = s.strip()
        if any(a in s for a in aliases) and len(s) >= 8:
            return s[:45]
    s = sents[0].strip() if sents else ""
    return s[:45] if len(s) >= 10 else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=180)
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(open(SCHEMA, encoding="utf-8").read())

    # 灌 POI 与展期
    conn.execute("DELETE FROM poi")
    with open(POI_CSV, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            v = {k: (val.strip() if isinstance(val, str) else val) for k, val in row.items()}
            conn.execute("INSERT INTO poi (poi_id,poi_name,alias,district,category,lng,lat) VALUES (?,?,?,?,?,?,?)",
                         (v["poi_id"], v["poi_name"], v["alias"], v["district"], v["category"],
                          float(v["lng"]), float(v["lat"])))
    conn.execute("DELETE FROM official_event")
    for e in EVENTS:
        conn.execute("INSERT INTO official_event (event_id,poi_id,title,start_date,end_date,price,open_hours,booking,status) "
                     "VALUES (?,?,?,?,?,?,?,?,'active')", e)
    conn.commit()

    alias_map = build_alias_map(conn)
    print(f"[1/3] POI {len(conn.execute('SELECT 1 FROM poi').fetchall())} 条，别名 {len(alias_map)} 个")

    # 拉取候选
    rows = conn.execute("""
        SELECT p.id, p.platform, p.content, p.nickname, p.url, p.raw_json,
               p.liked_count, p.comment_count, p.share_count, p.published_at,
               a.sentiment AS s
        FROM posts p
        LEFT JOIN analyses a ON a.post_id = p.id
        WHERE p.source_class = '自媒体'
          AND p.published_at >= date('now', ?)
          AND p.content IS NOT NULL AND length(p.content) > 10
    """, (f"-{args.days} day",)).fetchall()
    print(f"[2/3] 候选 {len(rows)} 条（近 {args.days} 天自媒体）")

    conn.execute("DELETE FROM ugc_tagged")
    smap = {"pos": 1, "neu": 0, "neg": -1}
    batch, hit = [], 0
    plat_stat, drop_stat = {}, {}
    for r in rows:
        text = r["content"] or ""
        poi_id = match_poi(text, alias_map)
        if not poi_id:
            continue
        hit += 1
        crowd = sum(text.count(w) for w in CROWD_WORDS)
        comm = 1 if any(w in text for w in COMMERCIAL_WORDS) else 0
        photos = count_photos(r["platform"], r["raw_json"])
        form = "video" if r["platform"] == "dy" else ("image" if photos else "text")
        slot = extract_time_slot(text)
        quote = pick_quote(text, poi_id, alias_map)
        batch.append((r["id"], r["platform"], poi_id, r["published_at"], r["nickname"], "personal",
                      form, r["liked_count"] or 0, r["comment_count"] or 0, r["share_count"] or 0,
                      smap.get((r["s"] or "").strip()), crowd, photos, slot, quote, comm, r["url"]))
        plat_stat[r["platform"]] = plat_stat.get(r["platform"], 0) + 1
        if not (comm == 0 and photos >= 1):
            reason = "商单" if comm else "无图"
            drop_stat[reason] = drop_stat.get(reason, 0) + 1

    conn.executemany("""INSERT OR REPLACE INTO ugc_tagged
        (post_id,platform,poi_id,published_at,author,author_type,form,like_cnt,comment_cnt,share_cnt,
         sentiment,crowd_hit,photo_cnt,time_slot,quote,is_commercial,url)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", batch)
    conn.commit()

    print(f"[3/3] 命中点位的 {hit} 条已入库，命中率 {hit/len(rows)*100:.1f}%")
    print("     平台分布:", dict(sorted(plat_stat.items(), key=lambda x: -x[1])))
    print("     会被筛掉:", dict(drop_stat))
    clean = conn.execute("SELECT COUNT(*) FROM v_ugc_clean").fetchone()[0]
    print(f"     v_ugc_clean 近 7 天可用 {clean} 条")

    print("\n     近 7 天各点位条数：")
    for r in conn.execute("""SELECT p.poi_name, COUNT(*) n FROM v_ugc_clean u
                             JOIN poi p ON p.poi_id=u.poi_id
                             GROUP BY u.poi_id ORDER BY n DESC LIMIT 12"""):
        print(f"       {r['poi_name']:<16} {r['n']}")
    conn.close()


if __name__ == "__main__":
    main()