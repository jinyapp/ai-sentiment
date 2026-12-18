# -*- coding: utf-8 -*-
"""政务站历史回抓：走市政府门户站内搜索，把历史发布补进 gov.db。

市政府门户的栏目页没有可翻的列表，但站内搜索（/so/s?siteCode=1401000055&qt=）能召回历史条目。
搜索结果是 JS 渲染的，用 Edge 无头 --dump-dom 取渲染后 DOM，再解析。

用法：
    python gov_search.py --kw "迎泽 火灾,柳巷 火灾,公寓 火灾" --from 2026-11-06 --to 2026-12-11
    python gov_search.py --kw "迎泽 火灾" --dry          只列候选，不入库
    python gov_search.py --show                          看库里已回抓的条目
"""
import argparse
import os
import re
import sqlite3
import subprocess
import tempfile
import urllib.parse
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "data", "gov.db")
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
SITE = "https://www.taiyuan.gov.cn/so/s?siteCode=1401000055&tab=bz&qt="

ITEM = re.compile(
    r'<a[^>]+href="(https?://[^"]+?)"[^>]*title="([^"]*)"[^>]*>(.*?)</a>(.*?)'
    r'class="search-result-source">\s*<div class="source-text">([^<]*)</div>',
    re.S)


def render(url, budget=12000):
    fd, path = tempfile.mkstemp(suffix=".html")
    os.close(fd)
    try:
        subprocess.run([EDGE, "--headless=new", "--disable-gpu",
                        "--virtual-time-budget=%d" % budget, "--dump-dom", url],
                       stdout=open(path, "w", encoding="utf-8", errors="ignore"),
                       stderr=subprocess.DEVNULL, timeout=90)
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def parse(html):
    out = []
    for m in ITEM.finditer(html):
        url, title, _, body, src = m.groups()
        d = re.search(r"(\d{4}-\d{2}-\d{2})", src)
        summary = re.sub(r"<[^>]+>", "", re.sub(r"<em>|</em>", "", body))
        summary = re.sub(r"\s+", " ", summary).strip()
        out.append({"url": url, "title": title.strip() or re.sub(r"<[^>]+>", "", _).strip(),
                    "summary": summary[:400], "source": src.strip(),
                    "date": d.group(1) if d else ""})
    return out


def fetch_article(url):
    import ssl
    import urllib.request
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        raw = urllib.request.urlopen(req, timeout=20, context=ctx).read()
    except Exception as e:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            h = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        h = raw.decode("utf-8", "ignore")
    body = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", h)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = re.sub(r"&nbsp;|&#160;", " ", body)
    body = re.sub(r"\s+", " ", body)
    return body.strip()


def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS gov_hit(
        url TEXT PRIMARY KEY, title TEXT, summary TEXT, source TEXT,
        publish_date TEXT, hit_keyword TEXT, fetched_at TEXT)""")


def pull(kws, d1="", d2="", pages=1, maxn=10, dry=False, quiet=False):
    """按关键词回抓入库。供 event_profile_v4 --pull 直接调用。
    kws 是关键词列表，窗口为闭区间日期字符串，留空表示不限。"""
    conn = sqlite3.connect(DB)
    ensure(conn)

    seen, hits = set(), []
    for kw in kws:
        got = []
        for pg in range(1, max(1, pages) + 1):
            u = SITE + urllib.parse.quote(kw) + ("&page=%d" % pg if pg > 1 else "")
            got += parse(render(u))[:maxn]
        if not quiet:
            print("[搜索] %s → %d 条" % (kw, len(got)))
        for it in got:
            if it["url"] in seen:
                continue
            seen.add(it["url"])
            it["kw"] = kw
            hits.append(it)

    if d1:
        hits = [h for h in hits if h["date"] and h["date"] >= d1]
    if d2:
        hits = [h for h in hits if h["date"] and h["date"] <= d2]
    hits.sort(key=lambda x: x["date"])
    if not quiet:
        print("\n窗口内命中 %d 条" % len(hits))
        for h in hits:
            print("  %s  %s" % (h["date"], h["title"][:52]))
    if dry:
        return {"hits": len(hits), "new_post": 0}

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    ins_post, ins_hit = 0, 0
    for h in hits:
        try:
            conn.execute("""INSERT OR IGNORE INTO gov_hit
                (url,title,summary,source,publish_date,hit_keyword,fetched_at)
                VALUES (?,?,?,?,?,?,?)""",
                         (h["url"], h["title"], h["summary"], h["source"], h["date"], h["kw"], now))
            if conn.execute("SELECT changes()").fetchone()[0]:
                ins_hit += 1
        except sqlite3.Error:
            pass
        if conn.execute("SELECT 1 FROM gov_post WHERE url=?", (h["url"],)).fetchone():
            continue
        body = fetch_article(h["url"]) or h["summary"]
        conn.execute("""INSERT OR IGNORE INTO gov_post
            (url,source,channel,channel_name,title,publish_date,content,fetched_at)
            VALUES (?,?,?,?,?,?,?,?)""",
                     (h["url"], h["source"].split("-")[0] or "太原市人民政府", "搜索回抓", h["kw"],
                      h["title"], h["date"], body, now))
        if conn.execute("SELECT changes()").fetchone()[0]:
            ins_post += 1
            if not quiet:
                print("  + %s %s" % (h["date"], h["title"][:46]))

    conn.commit()
    tot = conn.execute("SELECT COUNT(*) FROM gov_post").fetchone()[0]
    if not quiet:
        print("\n[ok] 新增命中 %d 条，新增正文 %d 篇，gov_post 现有 %d 条" % (ins_hit, ins_post, tot))
    return {"hits": len(hits), "new_post": ins_post}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kw", default="迎泽 火灾")
    ap.add_argument("--from", dest="d1", default="")
    ap.add_argument("--to", dest="d2", default="")
    ap.add_argument("--max", type=int, default=10)
    ap.add_argument("--pages", type=int, default=1, help="每个关键词翻几页")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()

    conn = sqlite3.connect(DB)
    ensure(conn)

    if a.show:
        n = conn.execute("SELECT COUNT(*) FROM gov_hit").fetchone()[0]
        print("已回抓 %d 条" % n)
        for r in conn.execute("SELECT publish_date,title,source FROM gov_hit ORDER BY publish_date DESC LIMIT 40"):
            print(" %s  %s  (%s)" % (r[0], r[1][:40], r[2]))
        return

    pull([k.strip() for k in a.kw.split(",") if k.strip()],
         a.d1, a.d2, pages=a.pages, maxn=a.max, dry=a.dry)

if __name__ == "__main__":
    main()
