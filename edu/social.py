"""P2 口碑采集层：发现 -> 落库 -> 归属到校。

三个后端，priority 从高到低可插拔：
- seed        人工/半自动收集的 JSONL（最稳，永远可用；本机无登录态时的主通道）
- bilibili    公开搜索页 SSR 数据（无需登录，稳定性中）
- mediacrawler 复用仓库 vendor/MediaCrawler 的微博/抖音/小红书关键词搜索（需登录态，缺则跳过）

一条帖子必须**原文出现校名**才归属到该校，不做「太原小学」这类泛称推断。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

import requests

from . import config, db

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

# 口碑维度词：既用于检索扩词，也用于后续抽取的枚举约束
DIM_WORDS = {
    "师资": ["老师", "师资", "教师", "班主任", "负责", "教学"],
    "作业量": ["作业", "刷题", "压力", "负担"],
    "伙食": ["食堂", "伙食", "午饭", "饭菜"],
    "管理": ["管理", "校风", "纪律", "安全", "接送"],
    "硬件": ["硬件", "操场", "教室", "设施", "新校区"],
    "生源": ["生源", "家长群", "摇号", "学区房"],
    "升学": ["对口", "直升", "初中", "升学", "派位"],
}


def _dedup_key(platform: str, url: str, text: str) -> str:
    raw = f"{platform}|{url}|{text[:120]}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _find_entity(conn, name: str) -> int | None:
    from .registry import norm
    n = norm(name)
    r = conn.execute("SELECT entity_id FROM alias WHERE alias_norm=? LIMIT 1", (n,)).fetchone()
    if r:
        return r["entity_id"]
    r = conn.execute("SELECT id FROM entity WHERE norm=? OR norm LIKE ? LIMIT 1",
                     (n, n + "%")).fetchone()
    return r["id"] if r else None


def load_seed(conn, path: Path | None = None) -> int:
    """导入 JSONL 种子：{platform,url,title,text,author,published_at,query[,school]}

    school 字段是**人工归属**：原文段落本身可能只写「本校」「一年级」，
    没有全称，靠机器猜会错。人工指定的一律在 social_hit.hit_quote 里标「人工指定」。
    """
    path = path or (config.DATA / "social_seed.jsonl")
    if not path.exists():
        return 0
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        text = (d.get("text") or "").strip()
        if len(text) < 8:
            continue
        key = _dedup_key(d.get("platform", "web"), d.get("url", ""), text)
        cur = conn.execute(
            "INSERT OR IGNORE INTO social_post(platform,url,title,text,author,published_at,"
            "fetched_at,query,dedup_key) VALUES(?,?,?,?,?,?,?,?,?)",
            (d.get("platform", "web"), d.get("url", ""), d.get("title", ""), text,
             d.get("author", ""), d.get("published_at", ""), db.now(),
             d.get("query", ""), key),
        )
        n += cur.rowcount
        if d.get("school"):
            eid = _find_entity(conn, d["school"])
            if eid:
                pid = conn.execute("SELECT id FROM social_post WHERE dedup_key=?",
                                   (key,)).fetchone()["id"]
                conn.execute(
                    "INSERT OR IGNORE INTO social_hit(post_id,entity_id,hit_quote)"
                    " VALUES(?,?,?)", (pid, eid, f"人工指定:{d['school']}"))
    conn.commit()
    return n


def collect_bilibili(conn, queries: list[str], sleep: float = 2.0) -> int:
    """B 站搜索页 SSR 数据，免登录。标题+简介作为口碑文本。"""
    n = 0
    for q in queries:
        try:
            r = requests.get("https://search.bilibili.com/all",
                             params={"keyword": q}, headers={"User-Agent": UA}, timeout=20)
            if r.status_code != 200:
                print(f"[social] bilibili {q} HTTP {r.status_code}，跳过")
                continue
            m = re.search(r"window\.__INITIAL_STATE__=(\{.*?\});\(function", r.text, re.S)
            if not m:
                continue
            data = json.loads(m.group(1))
            items = (((data.get("searchResult") or {}).get("video") or {}).get("data") or [])
            for it in items:
                title = re.sub(r"<[^>]+>", "", it.get("title") or "")
                desc = it.get("description") or ""
                text = f"{title}。{desc}".strip("。")
                if len(text) < 8:
                    continue
                key = _dedup_key("bilibili", it.get("arcurl", ""), text)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO social_post(platform,url,title,text,author,"
                    "published_at,fetched_at,query,dedup_key) VALUES(?,?,?,?,?,?,?,?,?)",
                    ("bilibili", it.get("arcurl", ""), title, text,
                     (it.get("author") or ""), it.get("pubdate", ""), db.now(), q, key),
                )
                n += cur.rowcount
        except Exception as e:  # 采集层失败不阻断主流程
            print(f"[social] bilibili {q} 失败：{e}")
        time.sleep(sleep)
    conn.commit()
    return n


def mediacrawler_available() -> tuple[bool, str]:
    vendor = config.ROOT / "vendor" / "MediaCrawler"
    if not vendor.exists():
        return False, "未找到 vendor/MediaCrawler"
    cookies = list(vendor.glob("**/cookies*.json")) + list((config.ROOT / "browser_data").glob("*"))
    if not cookies:
        return False, "无登录态（cookies）"
    return True, "可用"


def collect_mediacrawler(conn, queries: list[str]) -> int:
    """调用 MediaCrawler 关键词搜索。未登录/未安装则跳过并说明原因。"""
    ok, why = mediacrawler_available()
    if not ok:
        print(f"[social] mediacrawler 跳过：{why}")
        return 0
    import subprocess
    import sys
    added = 0
    vendor = config.ROOT / "vendor" / "MediaCrawler"
    out_dir = config.RAW / "mediacrawler"
    out_dir.mkdir(parents=True, exist_ok=True)
    for q in queries:
        cmd = [sys.executable, "main.py", "--platform", "wb", "--lt", "cookie",
               "--type", "search", "--keywords", q, "--save_data_option", "json"]
        try:
            subprocess.run(cmd, cwd=str(vendor), timeout=600, check=False,
                           capture_output=True, text=True)
        except Exception as e:
            print(f"[social] mediacrawler {q} 失败：{e}")
            continue
        for f in vendor.glob("data/**/*.json"):
            try:
                rows = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            for d in rows if isinstance(rows, list) else []:
                text = (d.get("content") or d.get("desc") or "").strip()
                if len(text) < 8:
                    continue
                key = _dedup_key("weibo", d.get("note_url") or d.get("url") or "", text)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO social_post(platform,url,title,text,author,"
                    "published_at,fetched_at,query,dedup_key) VALUES(?,?,?,?,?,?,?,?,?)",
                    ("weibo", d.get("note_url") or d.get("url") or "", "", text,
                     d.get("nickname") or "", d.get("create_time") or "", db.now(), q, key),
                )
                added += cur.rowcount
    conn.commit()
    return added


REGION_WORDS = ("太原", "小店", "山西", "并州", "坞城", "亲贤", "长风街")


def attribute(conn) -> int:
    """把帖子归属到校：原文出现校名别名才算命中（长别名优先，避免误命中）。

    **地域闸门（2026-11-06 加）**：机器采集的帖子必须同时出现属地词。
    「八一小学」「实验小学校」这类名字全国都有，只靠校名会把南昌/北京的帖算到太原头上。
    seed 是人工指定归属，不受此限。
    """
    aliases = [(r["alias"], r["entity_id"]) for r in
               conn.execute("SELECT alias, entity_id FROM alias")]
    aliases.sort(key=lambda x: -len(x[0]))
    n = 0
    skipped_region = 0
    posts = list(conn.execute(
        "SELECT id, text, COALESCE(origin,'seed') AS origin FROM social_post p WHERE NOT EXISTS"
        " (SELECT 1 FROM social_hit h WHERE h.post_id=p.id)"))
    for p in posts:
        text = p["text"] or ""
        if p["origin"] != "seed" and not any(w in text for w in REGION_WORDS):
            skipped_region += 1
            continue
        used: set[int] = set()
        for alias, eid in aliases:
            if len(alias) < 4 or eid in used:
                continue
            if alias in text:
                conn.execute("INSERT OR IGNORE INTO social_hit(post_id,entity_id,hit_quote)"
                             " VALUES(?,?,?)", (p["id"], eid, alias))
                used.add(eid)
                n += 1
    conn.commit()
    if skipped_region:
        print(f"[social] 地域闸门拦下 {skipped_region} 帖（未出现属地词，疑似外地同名校）")
    return n


def build_queries(conn, limit: int = 12) -> list[str]:
    """按学校生成检索词：校名 + 家长视角维度词。"""
    rows = list(conn.execute(
        "SELECT name FROM entity WHERE etype='school' AND stage='小学'"
        " AND nature='公办' ORDER BY id LIMIT ?", (limit,)))
    out = []
    for r in rows:
        name = r["name"]
        out.append(f"{name} 怎么样")
        out.append(f"{name} 家长")
    return out
