#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gov_spider.py — 政务发布口采集（v2，双站）

源一 市政府门户 https://www.taiyuan.gov.cn/
     首页挂出的 政务要闻 / 通知公告 / 太原头条 / 新闻发布会
源二 市生态环境局 https://hbj.taiyuan.gov.cn/
     太原环保 / 行政处罚公示

存 data/gov.db 的 gov_post 表，不动 sentiment.db。

用法:
    python gov_spider.py           # 抓一次增量
    python gov_spider.py --show    # 看库里已有
    python gov_spider.py --refresh # 清空重抓（改了提取规则后用）
"""
import argparse
import os
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gov.db")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

SOURCES = [
    {
        "name": "太原市政府门户",
        "entry": "https://www.taiyuan.gov.cn/",
        "pattern": r'href="(/(?:zwyw|tzgg|tytt|szfxwbxwfbh)/\d{8}/\d+\.html)"',
        "channels": {"zwyw": "政务要闻", "tzgg": "通知公告", "tytt": "太原头条", "szfxwbxwfbh": "新闻发布会"},
        "style": "gov",
    },
    {
        "name": "太原市生态环境局",
        "entry": "https://hbj.taiyuan.gov.cn/tyhb.html",
        "pattern": r'href="(/tyhb/\d{8}/\d+\.html)"',
        "channels": {"tyhb": "太原环保"},
        "style": "hbj",
    },
    {
        "name": "太原市生态环境局",
        "entry": "https://hbj.taiyuan.gov.cn/xzcf.html",
        "pattern": r'href="(/[a-z]+fj/\d{8}/\d+\.html)"',
        "channels": {},
        "style": "hbj",
        "default_channel": "行政处罚公示",
    },
]

NOISE = ("中共太原市委", "太原市人大", "太原市政府", "网站地图", "网站标识码", "主办单位",
         "联系我们", "友情链接", "扫一扫", "打印", "关闭", "网站支持", "start-->", "end-->",
         "备案号", "晋公网安备", "加入收藏", "设为首页", "无障碍", "访问统计", "首页",
         "组织机构", "机构职责", "领导信息", "当前位置", "打印本页", "返回顶部", "字号",
         "(无网站)", "邮编：")


def get(url, retry=2):
    last = None
    for _ in range(retry):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
            for enc in ("utf-8", "gbk"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", "ignore")
        except Exception as e:
            last = e
            time.sleep(1)
    raise last


def init_db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS gov_post(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT UNIQUE,
        source TEXT,
        channel TEXT,
        channel_name TEXT,
        title TEXT,
        publish_date TEXT,
        content TEXT,
        fetched_at TEXT
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_gov_date ON gov_post(publish_date)")
    cols = [r[1] for r in c.execute("PRAGMA table_info(gov_post)")]
    if "source" not in cols:
        c.execute("ALTER TABLE gov_post ADD COLUMN source TEXT")
    c.commit()
    return c


def clean_lines(html):
    body = re.sub(r"<script.*?</script>|<style.*?</style>", "", html, flags=re.S)
    txt = re.sub(r"<[^>]+>", "\n", body)
    txt = (txt.replace("&nbsp;", " ").replace("&emsp;", " ")
              .replace("&amp;", "&").replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">"))
    return [re.sub(r"\s+", " ", l).strip() for l in txt.split("\n")]


def extract_gov(html):
    m = re.search(r"<title>(.*?)</title>", html, re.S)
    title = re.sub(r"^太原市人民政府门户网站-", "", (m.group(1) if m else "").strip())
    lines = [l for l in clean_lines(html) if l]
    lines = [l for l in lines if len(l) > 6 and not any(n in l for n in NOISE)]
    if lines and (lines[0] == title or lines[0].endswith(title)):
        lines = lines[1:]
    lines = [l for l in lines if not l.startswith("发布时间：") and not l.startswith("来源：")]
    while lines and len(lines[-1]) < 24 and "。" not in lines[-1]:
        lines.pop()
    return title, "\n".join(lines)[:4000]


def extract_hbj(html):
    lines = [l for l in clean_lines(html) if l]
    title = ""
    for i, l in enumerate(lines):
        if l in ("太原环保", "环境执法", "行政处罚") and i + 1 < len(lines) and len(lines[i + 1]) > 8:
            title = lines[i + 1]
            break
    if not title:
        m = re.search(r"<title>(.*?)</title>", html, re.S)
        title = re.sub(r"^太原环保-", "", (m.group(1) if m else "").strip())
    if title.endswith("太原市生态环境局网站") or "分局-" in title:
        for l in lines:
            if ("罚" in l or "不罚" in l) and 4 <= len(l) <= 40:
                title = l
                break
    start = 0
    end = len(lines)
    for i, l in enumerate(lines):
        if l.startswith("字号") or l == "]":
            start = i + 1
            continue
        if l == "打印本页":
            end = i
            break
    seg = lines[start:end] if start else lines
    seg = [l for l in seg if len(l) > 8 and not any(n in l for n in NOISE)]
    while seg and len(seg[-1]) < 24 and "。" not in seg[-1]:
        seg.pop()
    return title, "\n".join(seg)[:4000]


def run(refresh=False):
    c = init_db()
    if refresh:
        c.execute("DELETE FROM gov_post")
        c.commit()

    total_new = 0
    for src in SOURCES:
        print("→ %s %s" % (src["name"], src["entry"]))
        try:
            entry = get(src["entry"])
        except Exception as e:
            print("  入口失败:", e)
            continue
        links = sorted(set(re.findall(src["pattern"], entry)), reverse=True)
        print("  发现条目 %d" % len(links))
        for path in links:
            url = "https://" + src["entry"].split("/")[2] + path
            if c.execute("SELECT 1 FROM gov_post WHERE url=?", (url,)).fetchone():
                continue
            ch = path.strip("/").split("/")[0]
            ch_name = src["channels"].get(ch) or src.get("default_channel") or ch
            try:
                html = get(url)
                title, content = (extract_gov if src["style"] == "gov" else extract_hbj)(html)
                d = re.search(r"/(\d{4})(\d{2})(\d{2})/", path)
                pub = "%s-%s-%s" % d.groups() if d else ""
                c.execute("""INSERT OR IGNORE INTO gov_post
                    (url,source,channel,channel_name,title,publish_date,content,fetched_at)
                    VALUES (?,?,?,?,?,?,?,?)""",
                          (url, src["name"], ch, ch_name, title, pub, content,
                           datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                total_new += 1
                print("    + [%s] %s %s" % (ch_name, pub, title[:42]))
                time.sleep(0.5)
            except Exception as e:
                print("    ! %s %s" % (url, e))
        c.commit()

    n = c.execute("SELECT COUNT(*) FROM gov_post").fetchone()[0]
    print("\n新增 %d 条，库内合计 %d 条 → %s" % (total_new, n, DB))
    c.close()


def show():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    print("按来源统计：")
    for r in c.execute("""SELECT source, channel_name, COUNT(*) n, MAX(publish_date) latest
                          FROM gov_post GROUP BY source, channel_name ORDER BY n DESC"""):
        print("  %-16s %-10s %3d 条  最新 %s" % (r["source"] or "-", r["channel_name"], r["n"], r["latest"]))
    print("\n最近 12 条：")
    for r in c.execute("SELECT publish_date,channel_name,title FROM gov_post ORDER BY publish_date DESC, id DESC LIMIT 12"):
        print("  %s [%s] %s" % (r["publish_date"], r["channel_name"], r["title"][:52]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    show() if a.show else run(a.refresh)