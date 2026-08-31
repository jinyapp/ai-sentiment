"""03:00 每日全量爬取（执行指令最终版 §四 L1275-1318，指令 #4/#5）。

流程（固定窗口 [前日 03:00, 今日 03:00) ≈ 过去 24 小时）：
  1. 属地词表（shudi，约 106 词，OR）逐平台搜索 + 单帖 Top 10 评论
     （topics.yaml settings.max_comments_per_post；2026-08-29 起属地词隔天
     半量轮换，单日只搜约 53 词，两天覆盖全量——风控降频第三轮）。
     属地词表覆盖全部主题范围（topics.yaml 4 大主题 ⊂ shudi 词表），无需第二轮关键词。
  2. 入库（按帖子 ID 去重，INSERT OR IGNORE，抓取层零损失）。
  3. 剪枝出窗新帖（连同其评论）—— MediaCrawler 无时间过滤，窗口后置生效。
  4. 7 天热帖评论增量刷新：每平台热度 Top 30，detail 模式（--specified_id）直采帖+评论；
     已有帖的新评论按评论 ID 去重入库，旧评论永不删除（铁律 #2/#8）。
  平台（2026-08-31 起）：wb/xhs/dy 走 MediaCrawler 浏览器爬取（评论端点有 461/216/blocked
  风控风险）；tt（今日头条）走自带 pipeline/toutiao.py 无登录 so.toutiao.com 网页搜索
  （轻量、无评论、不支持 detail 热帖刷新，第 4 步对 tt 自动跳过）。

  5. analyze（仅本批新入库帖：--mode new 6h 采集窗；积压由独立任务 ai-sentiment-backlog 消化）
     → 应用层（打标 + AND 预警）→ 批次简报写 reports/ 并邮件推送。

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

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from collect_social import crawl, crawl_by_ids, ingest_platform, last_risk_marker  # noqa: E402
from crawl_common import (acquire_lock, all_post_ids,               # noqa: E402
                          hot_items_by_platform, is_shudi_text,
                          max_comments_from_topics, new_post_ids,
                          platforms_from_topics, prune_posts,
                          push_batch_brief, release_lock, shudi_words,
                          shudi_words_daily, window_for)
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
    shudi = shudi_words_daily()   # 搜索关键词：隔天半量轮换（风控降频第三轮）
    shudi_full = shudi_words()    # 属地判定：全量（不因当日只搜一半而漏判/误删）
    platforms = ([p.strip() for p in args.platforms.split(",") if p.strip()]
                 if args.platforms else platforms_from_topics())
    max_c = max_comments_from_topics()
    print(f"[full] 属地词 {len(shudi)}/{len(shudi_full)}（隔天轮换） | "
          f"平台 {platforms} | 单帖评论 ≤{max_c}")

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
    # 口径 = is_shudi_text 两档判定（2026-08-29 统一）：地标词分专属/需伴随，
    # 仅命中需伴随档词（解放路/滨河路/双塔…）且无城市名同帖共现的新增帖在此出窗，
    # 与报告/简报层一致（此前用粗口径 hits_any，本溪「滨河路」帖即漏至此层）。
    new_ids = new_post_ids(conn, snap)
    prune = prune_posts(conn, new_ids, start, end,
                        keep_filter=lambda row: is_shudi_text(row.get("content") or ""))

    # ---- 4. 7 天热帖评论增量刷新（detail 直采） ----
    # tt（今日头条）不支持 detail 直采（无指定 ID 接口，自带搜索器只走关键词搜索），
    # 直接跳过；其增量覆盖完全由 03:00 属地词搜索 + 15:00 增量批承担。
    hot = {k: v for k, v in hot_items_by_platform(conn, per_platform=args.hot_top).items()
           if k != "tt"}
    hot_stats: dict[str, dict] = {}
    for pf, ids in hot.items():
        if pf not in platforms:
            print(f"[full][hot] {pf} 不在本次平台范围，跳过")
            continue
        if last_risk_marker(pf):
            print(f"[full][hot] {pf} 本批检测到风控/登录标记，跳过 detail 直采（避免 461/blocked 叠加）")
            hot_stats[pf] = {"ids": len(ids), "rc": -2, "new_posts": 0, "new_comments": 0, "risk": True}
            continue
        rc = crawl_by_ids(pf, ids, max_comments=max_c)
        np_, nc_ = ingest_platform(conn, pf)
        hot_stats[pf] = {"ids": len(ids), "rc": rc, "new_posts": np_, "new_comments": nc_}
        log_run(conn, "hot_refresh",
                f"{pf} ids={len(ids)} new_posts={np_} new_comments={nc_}")
    if not hot_stats:
        print("[full][hot] 无可刷新的热帖（或均无 URL）")

    # 采集阶段结束即释放锁：analyze/应用层/简报只用 DB（WAL 安全），不再占锁，
    # 避免长耗时分析拖长锁持有时间（2026-08-28 P0-3）；main 的 finally 兜底幂等。
    release_lock()

    # ---- 5. 分析 + 应用层 + 简报 ----
    if args.dry_run:
        print(f"[full][dry-run] 完成：新增 {len(new_ids)} 帖 → 保留 {prune['kept']}；"
              f"热帖刷新新增评论 "
              f"{ {k: v['new_comments'] for k, v in hot_stats.items()} }")
        log_run(conn, "crawl_full",
                f"dry-run new={len(new_ids)} kept={prune['kept']} "
                f"window={start:%m-%d %H:%M}~{end:%m-%d %H:%M}")
    else:
        # 只分析本批新入库帖（2026-08-28 建议②）：--mode new 6h 采集窗；
        # 积压消化交给独立计划任务 ai-sentiment-backlog（*/30，--mode backlog，运维笔记 #36）
        r = subprocess.run([sys.executable, str(PIPE / "analyze.py"),
                            "--mode", "new", "--window-hours", "6",
                            "--limit", "0", "--max-run", "500"],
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
