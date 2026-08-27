"""03:00 每日全量爬取（执行指令最终版 §四 L1275-1318，指令 #4/#5）。

流程（固定窗口 [前日 03:00, 今日 03:00) ≈ 过去 24 小时）：
  1. 属地词表（shudi，约 106 词，OR）逐平台搜索 + 单帖 Top 30 评论
     （topics.yaml settings.max_comments_per_post）。
     属地词表覆盖全部主题范围（topics.yaml 4 大主题 ⊂ shudi 词表），无需第二轮关键词。
  2. 入库（按帖子 ID 去重，INSERT OR IGNORE，抓取层零损失）。
  3. 剪枝出窗新帖（连同其评论）—— MediaCrawler 无时间过滤，窗口后置生效。
  4. 7 天热帖评论增量刷新：每平台热度 Top 30，detail 模式（--specified_id）直采帖+评论；
     已有帖的新评论按评论 ID 去重入库，旧评论永不删除（铁律 #2/#8）。
  5. analyze（不限条数）→ 应用层（打标 + AND 预警）→ 批次简报写 reports/ 并邮件推送。

用法：
  python pipeline/crawl_full.py                 # 完整流程（发邮件）
  python pipeline/crawl_full.py --dry-run       # 仅步骤 1-4，不做 analyze/应用层/简报
  python pipeline/crawl_full.py --no-send       # 简报落盘但不发邮件
  python pipeline/crawl_full.py --platforms wb,dy
  python pipeline/crawl_full.py --start "2026-08-26 03:00:00" --end "2026-08-27 03:00:00"
                                                # 手工补爬窗口（仅剪枝/简报口径）
  python pipeline/crawl_full.py --hot-top 30    # 热帖刷新每平台取 Top N（默认 30）

耗时预估：约 318 次搜索（106 词 × 3 平台 + 90 条 detail）≈ 3-5 小时（03:00 低峰）。
运行互斥：logs/.crawl.lock 存在且不足 8 小时（另一全量/增量爬取运行中）
时直接退出码 3，避免两个 MediaCrawler 并行。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

from collect_social import crawl, crawl_by_ids, ingest_platform  # noqa: E402
from crawl_common import (_ci, acquire_lock, all_post_ids,               # noqa: E402
                          hits_any, hot_items_by_platform,
                          max_comments_from_topics, new_post_ids,
                          platforms_from_topics, post_content, prune_posts,
                          push_batch_brief, release_lock, shudi_words,
                          window_for)
from db import get_conn, log_run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="03:00 每日全量爬取（属地词表 OR + 窗口剪枝 + 热帖评论刷新）")
    ap.add_argument("--dry-run", action="store_true",
                    help="仅爬取+入库+剪枝+热帖刷新，不做 analyze/应用层/简报")
    ap.add_argument("--no-send", action="store_true", help="批次简报只写 reports/，不发邮件")
    ap.add_argument("--platforms", default=None, help="逗号分隔，如 wb,xhs,dy；默认 topics.yaml")
    ap.add_argument("--start", default=None, help="手工窗口起点 'YYYY-MM-DD HH:MM:SS'（补爬用）")
    ap.add_argument("--end", default=None, help="手工窗口终点 'YYYY-MM-DD HH:MM:SS'（补爬用）")
    ap.add_argument("--hot-top", type=int, default=30,
                    help="7 天热帖评论刷新每平台 Top N（默认 30）")
    args = ap.parse_args()

    now = datetime.now()
    if (args.start and not args.end) or (args.end and not args.start):
        print("[full] --start 与 --end 必须同时提供")
        return 2
    if args.start:
        start = datetime.strptime(args.start, "%Y-%m-%d %H:%M:%S")
        end = datetime.strptime(args.end, "%Y-%m-%d %H:%M:%S")
    else:
        start, end = window_for("full", now)
    print(f"[full] 窗口 [{start:%Y-%m-%d %H:%M:%S}, {end:%Y-%m-%d %H:%M:%S})")

    acquire_lock("full")
    try:
        return _run(args, start, end)
    finally:
        release_lock()


def _run(args, start: datetime, end: datetime) -> int:
    shudi = shudi_words()
    platforms = ([p.strip() for p in args.platforms.split(",") if p.strip()]
                 if args.platforms else platforms_from_topics())
    max_c = max_comments_from_topics()
    print(f"[full] 属地词 {len(shudi)} 个 | 平台 {platforms} | 单帖评论 ≤{max_c}")

    conn = get_conn()
    snap = all_post_ids(conn)

    # ---- 1-2. 属地词表搜索 + 入库 ----
    crawl_stats: dict[str, dict] = {}
    for pf in platforms:
        rc = crawl(pf, shudi, max_comments=max_c)
        np_, nc_ = ingest_platform(conn, pf)
        crawl_stats[pf] = {"rc": rc, "new_posts": np_, "new_comments": nc_}
    log_run(conn, "crawl_full", f"search {platforms} 词表=shudi({len(shudi)})")

    # ---- 3. 窗口剪枝（仅本次新增：出窗 + 正文属地过滤） ----
    # 只看正文 content 是否命中属地词——搜索词「太原」不代表帖子本身属地，
    # 否则全国性热帖（如育儿视频、全国新闻）会混入属地库（2026-08-27 用户反馈）。
    new_ids = new_post_ids(conn, snap)
    shudi_ci = _ci(shudi)
    prune = prune_posts(conn, new_ids, start, end,
                        keep_filter=lambda row: hits_any(post_content(row), shudi_ci))

    # ---- 4. 7 天热帖评论增量刷新（detail 直采） ----
    hot = hot_items_by_platform(conn, per_platform=args.hot_top)
    hot_stats: dict[str, dict] = {}
    for pf, ids in hot.items():
        if pf not in platforms:
            print(f"[full][hot] {pf} 不在本次平台范围，跳过")
            continue
        rc = crawl_by_ids(pf, ids, max_comments=max_c)
        np_, nc_ = ingest_platform(conn, pf)
        hot_stats[pf] = {"ids": len(ids), "rc": rc, "new_posts": np_, "new_comments": nc_}
        log_run(conn, "hot_refresh",
                f"{pf} ids={len(ids)} new_posts={np_} new_comments={nc_}")
    if not hot_stats:
        print("[full][hot] 无可刷新的热帖（或均无 URL）")

    # ---- 5. 分析 + 应用层 + 简报 ----
    if args.dry_run:
        print(f"[full][dry-run] 完成：新增 {len(new_ids)} 帖 → 保留 {prune['kept']}；"
              f"热帖刷新新增评论 "
              f"{ {k: v['new_comments'] for k, v in hot_stats.items()} }")
        log_run(conn, "crawl_full",
                f"dry-run new={len(new_ids)} kept={prune['kept']} "
                f"window={start:%m-%d %H:%M}~{end:%m-%d %H:%M}")
    else:
        r = subprocess.run([sys.executable, str(PIPE / "analyze.py"), "--limit", "0"],
                           cwd=ROOT)
        if r.returncode != 0:
            print(f"[full] analyze 退出码 {r.returncode}（继续后续步骤）")
        from application_layer import run_application_layer
        app_stats = run_application_layer(conn)
        print(f"[full] 应用层: {app_stats}")
        push_batch_brief(conn, "full", start, end, crawl_stats, prune, hot_stats,
                         app_stats=app_stats, send=not args.no_send)
    return 0


if __name__ == "__main__":
    sys.exit(main())
