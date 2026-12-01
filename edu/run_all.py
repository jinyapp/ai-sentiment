"""一键编排：注册表 -> (口碑采集) -> 归属 -> 抽取 -> 评分 -> 报告。

用法：
    python -m edu.run_all                     # 只跑 P1（官方事实层）
    python -m edu.run_all --social seed       # P1 + 导入人工种子口碑
    python -m edu.run_all --social bilibili --limit 8
    python -m edu.run_all --social skip --no-llm
"""
from __future__ import annotations

import argparse

from . import config, db, registry, report, score, social, social_extract, social_web


def main() -> None:
    ap = argparse.ArgumentParser(description="小店区小学情报（P1+P2）")
    ap.add_argument("--social", default="skip",
                    choices=["skip", "seed", "web", "bilibili", "mediacrawler", "all"])
    ap.add_argument("--limit", type=int, default=10, help="采集/抽取的学校或帖子上限")
    ap.add_argument("--no-llm", action="store_true", help="跳过口碑抽取（无本地模型时）")
    ap.add_argument("--fresh", action="store_true", help="重建数据库")
    ap.add_argument("--extract-all", action="store_true",
                    help="对所有已归属帖子做口碑抽取（默认只抽 limit*3 条）")
    args = ap.parse_args()

    if args.fresh and config.DB_PATH.exists():
        config.DB_PATH.unlink()
    conn = db.connect()

    registry.build(conn)

    if args.social != "skip":
        if args.social in ("seed", "all"):
            n = social.load_seed(conn)
            print(f"[social] 导入种子 {n} 条")
        if args.social in ("web", "all"):
            qs = social_web.build_queries(conn, limit=args.limit)
            st = social_web.collect_web(conn, qs)
            print(f"[social] 百度->自媒体采集 {st}")
            n = social_web.collect_bilibili_api(conn, qs[:4])
            print(f"[social] bilibili API 新增 {n} 条")
        if args.social in ("bilibili", "all"):
            qs2 = social.build_queries(conn, limit=args.limit)
            n = social.collect_bilibili(conn, qs2)
            print(f"[social] bilibili 页解析 新增 {n} 条")
        if args.social in ("mediacrawler", "all"):
            qs = social.build_queries(conn, limit=max(1, args.limit // 2))
            n = social.collect_mediacrawler(conn, qs)
            print(f"[social] mediacrawler 新增 {n} 条")
        hit = social.attribute(conn)
        print(f"[social] 校名归属 {hit} 次")
        if not args.no_llm:
            social_extract.extract(conn, limit=None if args.extract_all else args.limit * 3)

    score.compute(conn)
    md = report.build(conn)
    csv_path = report.write_csv(conn)
    print(f"[report] {md}")
    print(f"[report] {csv_path}")


if __name__ == "__main__":
    main()
