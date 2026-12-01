# coding=utf-8
"""孤儿行清理：删除指向「已不存在的帖子」的派生数据。

背景（2026-10-22）：prune_posts 早期只删 comments/warnings/post_tags，没删 analyses
与 analyze_failures；加上历史多次清库，累计出 1711 条孤儿分析、12503 条孤儿评论。
这些行会让「按 analyses 全表统计」的口径（周报情感分布、漏抓率）虚高——和此前
12306 条孤儿 warnings 放大「难」类噪音是同一类问题。

只删派生数据，**不动 posts 本体**；默认 dry-run，确认后加 --apply 才真正删除。
用法：
  python scripts/cleanup_orphans.py            # 只看数量
  python scripts/cleanup_orphans.py --apply    # 执行删除
  python scripts/cleanup_orphans.py --apply --vacuum   # 删除并回收磁盘
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "pipeline"))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

from pipeline.db import get_db, log_run  # noqa: E402

# (表名, 产生原因) —— 均有 post_id 列，按「post_id 不在 posts 里」判定孤儿
TARGETS = [
    ("comments", "剪枝/清库时未级联删除"),
    ("analyses", "prune_posts 未删分析行（2026-10-22 已修根因）"),
    ("analyze_failures", "同上"),
    ("warnings", "旧版 prune 未删（app_layer 已有兜底）"),
    ("post_tags", "旧版 prune 未删"),
    ("warning_reviews", "复核缓存随预警行一起失效"),
]


def main() -> int:
    ap = argparse.ArgumentParser(description="清理指向已删帖的孤儿派生行")
    ap.add_argument("--apply", action="store_true", help="真正执行删除（默认只统计）")
    ap.add_argument("--vacuum", action="store_true", help="删除后 VACUUM 回收磁盘")
    args = ap.parse_args()

    conn = get_db()
    try:
        total_posts = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        print(f"[orphans] posts 共 {total_posts} 条；模式 = {'APPLY' if args.apply else 'dry-run'}")
        grand = 0
        for table, why in TARGETS:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not exists:
                continue
            n = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE post_id NOT IN (SELECT id FROM posts)"
            ).fetchone()[0]
            print(f"  {table:<18} 孤儿 {n:>6} 条  （{why}）")
            grand += n
            if args.apply and n:
                conn.execute(
                    f"DELETE FROM {table} WHERE post_id NOT IN (SELECT id FROM posts)")
                conn.commit()
        print(f"[orphans] 合计 {grand} 条" + ("，已删除" if args.apply else "，未删除（加 --apply 执行）"))
        if args.apply:
            if args.vacuum:
                conn.execute("VACUUM")
                print("[orphans] VACUUM 完成")
            log_run(conn, "cleanup_orphans", f"deleted_total={grand} vacuum={args.vacuum}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
