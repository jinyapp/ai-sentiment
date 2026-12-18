# -*- coding: utf-8 -*-
"""正文指纹回填 + 转载去重统计（2026-12-11）。

背景：同一条内容被多个账号搬运，热度按帖子数累加会被放大——库里同一段正文出现
两次以上的有 2821 组。本脚本只做两件事：

1. `--backfill` 给存量帖补 content_hash（db.content_fingerprint 同一套算法）；
2. `--stats` 按事件算「去重后热度」，输出对照，不写任何统计口径。

刻意不做的事：不改 report.py 的热度计算，不改榜单。口径切换要单独决策，
这里只给证据。

用法：
  python scripts/content_dedup.py --backfill
  python scripts/content_dedup.py --stats --days 30
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.db import content_fingerprint, get_db  # noqa: E402
from pipeline.db import DB_PATH as _DB_PATH  # noqa: E402

DB = ROOT / "data" / "sentiment.db"


def backfill(batch: int = 5000) -> int:
    get_db().close()   # 触发 _migrate，确保 content_hash 列与索引已就位
    conn = sqlite3.connect(str(DB), timeout=60)
    todo = conn.execute(
        "SELECT count(*) FROM posts WHERE content_hash IS NULL "
        "AND content IS NOT NULL AND content <> ''").fetchone()[0]
    print(f"待回填 {todo} 条")
    done = 0
    while True:
        rows = conn.execute(
            "SELECT id, content FROM posts WHERE content_hash IS NULL "
            "AND content IS NOT NULL AND content <> '' LIMIT ?", (batch,)).fetchall()
        if not rows:
            break
        buf = []
        for pid, content in rows:
            fp = content_fingerprint(content)
            # 短文本算不出指纹，写空串占位，避免下一轮又被捞出来重算
            buf.append((fp or "", pid))
        conn.executemany("UPDATE posts SET content_hash=? WHERE id=?", buf)
        conn.commit()
        done += len(buf)
        print(f"  已回填 {done}/{todo}", end="\r", flush=True)
    print(f"\n回填完成：{done} 条")
    conn.close()
    return done


def stats(days: int = 30) -> None:
    conn = sqlite3.connect(str(DB), timeout=60)
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    total = conn.execute("SELECT count(*) FROM posts WHERE collected_at >= ?",
                         (since + " 00:00:00",)).fetchone()[0]
    hashed = conn.execute(
        "SELECT count(*) FROM posts WHERE collected_at >= ? AND coalesce(content_hash,'') <> ''",
        (since + " 00:00:00",)).fetchone()[0]
    uniq = conn.execute(
        "SELECT count(DISTINCT content_hash) FROM posts WHERE collected_at >= ? "
        "AND coalesce(content_hash,'') <> ''", (since + " 00:00:00",)).fetchone()[0]
    dup = hashed - uniq
    pct = (dup / total * 100) if total else 0
    print(f"窗口 {since} 起：发帖 {total} 条，可算指纹 {hashed} 条，独立内容 {uniq} 条")
    print(f"转载重复 {dup} 条，占全量 {pct:.2f}%")

    print("\n重复最集中的事件（去重前后热度对照）：")
    rows = conn.execute(
        """SELECT e.id, e.name, count(*) n,
                  count(DISTINCT coalesce(p.content_hash, p.id)) uniq_n
             FROM event_posts ep
             JOIN events e ON e.id = ep.event_id
             JOIN posts p ON p.id = ep.post_id
            WHERE p.collected_at >= ?
            GROUP BY e.id HAVING n - uniq_n > 0
            ORDER BY (n - uniq_n) DESC LIMIT 12""", (since + " 00:00:00",)).fetchall()
    if not rows:
        print("  无（或尚未回填指纹）")
    for eid, name, n, un in rows:
        print(f"  事件{eid:>4} {name[:26]:<28} 帖 {n:>4} → 去重 {un:>4}  "
              f"缩水 {(1 - un / n) * 100:5.1f}%")
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    a = ap.parse_args()
    if not a.backfill and not a.stats:
        a.stats = True
    if a.backfill:
        backfill()
    if a.stats:
        stats(a.days)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())