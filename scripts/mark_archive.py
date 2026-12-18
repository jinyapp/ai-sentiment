# -*- coding: utf-8 -*-
"""回填 posts.is_archive（2026-12-11）。

只打标，不删任何数据。打标依据是 db.ARCHIVE_DAYS（默认 90 天）。
实测（scripts/audit_old_posts.py）：事件候选池本来按 published_at 取窗口，
库内 0 个事件依赖超期帖，所以标记不影响任何统计口径，只是给库容清理留判据。

用法：
  python scripts/mark_archive.py            # dry-run
  python scripts/mark_archive.py --apply
"""
import argparse
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.db import ARCHIVE_DAYS, get_db  # noqa: E402

DB = ROOT / "data" / "sentiment.db"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--days", type=int, default=ARCHIVE_DAYS)
    a = ap.parse_args()

    get_db().close()          # 触发迁移，确保 is_archive 列存在
    cutoff = (datetime.now() - timedelta(days=a.days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(str(DB), timeout=60)
    total = conn.execute("SELECT count(*) FROM posts").fetchone()[0]
    hit = conn.execute("SELECT count(*) FROM posts WHERE published_at < ?", (cutoff,)).fetchone()[0]
    print(f"截断线 {cutoff[:10]}｜全库 {total} 条，待标 {hit} 条（{hit / total * 100:.1f}%）")
    for plat, n in conn.execute(
            "SELECT platform, count(*) FROM posts WHERE published_at < ? GROUP BY 1 ORDER BY 2 DESC",
            (cutoff,)):
        print(f"  {plat:6} {n}")
    if not a.apply:
        print("[dry-run] 加 --apply 落库（只置标记，不删数据）")
        return 0
    conn.execute("UPDATE posts SET is_archive = CASE WHEN published_at < ? THEN 1 ELSE 0 END",
                 (cutoff,))
    conn.commit()
    marked = conn.execute("SELECT count(*) FROM posts WHERE is_archive = 1").fetchone()[0]
    print(f"已标记 is_archive=1 共 {marked} 条")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())