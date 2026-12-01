# coding=utf-8
"""属地折叠标记：把 is_shudi_text 的结果物化到 posts.is_local。

为什么需要这个字段（2026-10-22）：
  `is_shudi_text` 是 Python 函数，SQL 里调不到，导致每个消费方只能「先把行全取出来、
  再在 Python 里过滤」——analyze 于是把一半 GPU 花在外地内容上，热帖刷新把 85% 的
  detail 配额烧在外地热帖上，周报的 SQL 统计根本没法加属地口径。

  折中做法：把判定结果**物化**成一列（1 属地 / 0 非属地 / NULL 未判定）。
  帖子的 content 是首采快照、入库后不再改写（insert_post 用 INSERT OR IGNORE，
  热帖刷新只回写互动数），所以标记一次即稳定，不需要每次重算。

语义是「折叠不删除」：非属地帖照旧留在 posts 表里（可查、可回溯、可被将来的
判定规则修正），只是被分析和采集配额跳过；任何展示层仍用 is_shudi_text 原文判定，
两者口径同源，不会打架。

用法：
  python pipeline/local_flag.py --all            # 全量回扫（一次性收敛存量）
  python pipeline/local_flag.py                  # 只补 NULL（新帖/中断自愈）
  python pipeline/local_flag.py --dry-run        # 只统计不写库
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

from pipeline.db import get_db, log_run  # noqa: E402
from pipeline.crawl_common import is_shudi_text  # noqa: E402


def refresh_flags(conn: sqlite3.Connection, only_unset: bool = True,
                  limit: int | None = None, dry_run: bool = False,
                  batch: int = 2000) -> dict:
    """回填 posts.is_local。only_unset=True 只处理 NULL（增量/自愈）。

    返回 {scanned, local, nonlocal, changed}；dry_run 时不写库（changed=0）。
    """
    sql = "SELECT id, content, is_local FROM posts"
    params: list = []
    if only_unset:
        sql += " WHERE is_local IS NULL"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()

    stats = {"scanned": len(rows), "local": 0, "nonlocal": 0, "changed": 0}
    buf: list[tuple[int, str]] = []
    for r in rows:
        flag = 1 if is_shudi_text(r["content"] or "") else 0
        stats["local" if flag else "nonlocal"] += 1
        if r["is_local"] != flag:
            buf.append((flag, r["id"]))
    if not dry_run and buf:
        for i in range(0, len(buf), batch):
            conn.executemany("UPDATE posts SET is_local = ? WHERE id = ?", buf[i:i + batch])
            conn.commit()
        stats["changed"] = len(buf)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="属地折叠标记：回填 posts.is_local")
    ap.add_argument("--all", action="store_true", help="全量重扫（覆盖已有标记）")
    ap.add_argument("--limit", type=int, default=None, help="只处理前 N 条（抽样用）")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = ap.parse_args()

    conn = get_db()
    try:
        st = refresh_flags(conn, only_unset=not args.all, limit=args.limit,
                           dry_run=args.dry_run)
        total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        flagged = conn.execute("SELECT COUNT(*) FROM posts WHERE is_local IS NOT NULL").fetchone()[0]
        local_n = conn.execute("SELECT COUNT(*) FROM posts WHERE is_local = 1").fetchone()[0]
        print(f"[local_flag] {'dry-run' if args.dry_run else 'run'} "
              f"扫描 {st['scanned']} | 属地 {st['local']} | 非属地 {st['nonlocal']} "
              f"| 改写 {st['changed']}")
        print(f"[local_flag] 库内 {total} 帖：已标记 {flagged}（{flagged * 100 // max(total, 1)}%），"
              f"其中属地 {local_n}（{local_n * 100 // max(total, 1)}%），"
              f"未判定 {total - flagged}")
        if not args.dry_run:
            log_run(conn, "local_flag",
                    f"{'all' if args.all else 'unset'} scanned={st['scanned']} "
                    f"local={st['local']} nonlocal={st['nonlocal']} changed={st['changed']}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
