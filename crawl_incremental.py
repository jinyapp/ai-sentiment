"""15:00 增量爬取（执行指令最终版 §四，指令 #4/#5 双分层之增量层）。

【2026-08-27 降频】增量批由 10/16/22 三批改为每日 15:00 单批：
  窗口 = [今日 03:00, 今日 15:00) ≈ 过去 12 小时，恰好接在 03:00 全量
  （[前日 03:00, 今日 03:00)）之后，避免与全量窗口重叠。
  原 10/16/22 三批（12h/6h/6h）已停用（风控降频，见运维笔记#33）。

流程（固定窗口，铁律 #1）：
  1. 按主题（config/themes.yaml T1-T4）逐主题搜索：
     - 非 proxy 主题用主题关键词；proxy 主题（T3 本地热榜）已停用
       （platforms 置空，T3 只在 03:00 全量跑——属地词由全量层负责）。
     - 每主题按其 platforms 配置逐平台搜索 + 单帖 Top N 评论
       （themes.yaml settings.max_comments_per_post，--max-comments 可覆盖）。
  2. 入库（按帖子 ID 去重，INSERT OR IGNORE，抓取层零损失）。
  3. 剪枝出窗/不满足 AND 的「本次新增」帖：
     保留条件 = 命中属地词 AND（命中任一主题关键词 OR 热度 ≥ heat_min(2000)）。
     只触碰本次新增，历史帖子与既有评论永不触碰（铁律 #2/#8）。
  4. analyze（仅本批新入库帖，--mode new 6h 窗；积压由 ai-sentiment-backlog 任务消化）→ 应用层（打标 + AND 预警）→ 批次简报写 reports/
     并邮件推送（reports/{日期}-15点批次-简报.md）。

与全量层的区别：增量批次不做 7 天热帖评论刷新（那是 03:00 全量层职责）。

用法：
  python crawl_incremental.py --batch 15              # 15:00 批次（完整流程，发邮件）
  python crawl_incremental.py --batch 15 --dry-run   # 仅爬取+入库+剪枝
  python crawl_incremental.py --batch 15 --no-send   # 简报落盘但不发邮件
  python crawl_incremental.py --batch 15 --themes T1,T4   # 只跑指定主题
  python crawl_incremental.py --batch 15 --platforms wb,dy # 每主题的平台白名单
  python crawl_incremental.py --batch 15 --start "2026-08-27 03:00:00" \
                              --end   "2026-08-27 15:00:00"  # 手工窗口（补爬用）
  python crawl_incremental.py --batch 15 --max-comments 5    # 覆盖单帖评论上限

耗时预估：约 132 次词搜索（T1/T2/T4 44 词 × 3 平台；T3 停用不参与）
≈ 1-2 小时 / 批次，每批约 9 次 MediaCrawler 进程。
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
from collect_social import crawl, ingest_platform  # noqa: E402
from crawl_common import (_ci, acquire_lock, all_post_ids, heat_of,  # noqa: E402
                          hits_any, is_shudi_text, load_themes, new_post_ids,
                          post_content, prune_posts, push_batch_brief,
                          release_lock, shudi_words, window_for)
from db import get_conn, log_run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(
        description="15:00 增量爬取（按主题关键词 + 窗口/AND 剪枝 + 批次简报）")
    ap.add_argument("--batch", required=True, choices=["15", "10", "16", "22"],
                    help="批次：15（当前启用）；10/16/22 为历史批次（已停用）")
    ap.add_argument("--dry-run", action="store_true",
                    help="仅爬取+入库+剪枝，不做 analyze/应用层/简报")
    ap.add_argument("--no-send", action="store_true", help="批次简报只写 reports/，不发邮件")
    ap.add_argument("--themes", default=None,
                    help="逗号分隔主题 ID 白名单，如 T1,T4；默认 themes.yaml 全部主题")
    ap.add_argument("--platforms", default=None,
                    help="逗号分隔平台白名单，如 wb,dy（对每个主题的平台列表取交集）")
    ap.add_argument("--start", default=None, help="手工窗口起点 'YYYY-MM-DD HH:MM:SS'（补爬用）")
    ap.add_argument("--end", default=None, help="手工窗口终点 'YYYY-MM-DD HH:MM:SS'（补爬用）")
    ap.add_argument("--max-comments", type=int, default=None,
                    help="单帖评论上限，默认 themes.yaml settings.max_comments_per_post")
    args = ap.parse_args()

    now = datetime.now()
    if (args.start and not args.end) or (args.end and not args.start):
        print(f"[inc] --start 与 --end 必须同时提供")
        return 2
    if args.start:
        start = datetime.strptime(args.start, "%Y-%m-%d %H:%M:%S")
        end = datetime.strptime(args.end, "%Y-%m-%d %H:%M:%S")
    else:
        start, end = window_for(args.batch, now)
    print(f"[inc] 窗口 [{start:%Y-%m-%d %H:%M:%S}, {end:%Y-%m-%d %H:%M:%S}) 批次={args.batch}")

    acquire_lock(f"inc-{args.batch}")
    try:
        return _run(args, start, end)
    finally:
        release_lock()


def _run(args, start: datetime, end: datetime) -> int:
    cfg = load_themes()
    settings = cfg.get("settings", {}) or {}
    heat_min = int(settings.get("heat_min", 1000))
    max_c = args.max_comments if args.max_comments is not None \
        else int(settings.get("max_comments_per_post", 10))
    shudi = shudi_words()

    themes = cfg.get("themes", []) or []
    theme_ids = [t.strip() for t in args.themes.split(",") if t.strip()] \
        if args.themes else None
    themes = [t for t in themes
              if not theme_ids
              or (t.get("id") or t.get("theme_id")) in theme_ids
              or (t.get("name") or "").strip() in theme_ids]
    if not themes:
        print(f"[inc] 没有匹配的主题（--themes {args.themes}）")
        return 2
    pf_whitelist = {p.strip() for p in args.platforms.split(",") if p.strip()} \
        if args.platforms else None

    kw_union: list[str] = []  # 非 proxy 主题关键词并集（keep_filter 用）
    for t in themes:
        if not (bool(t.get("proxy")) or not t.get("keywords")):
            kw_union.extend(t.get("keywords") or [])

    print(f"[inc] 主题 {[t.get('id') or t.get('theme_id') for t in themes]} | 热度阈值 ≥{heat_min} | "
          f"单帖评论 ≤{max_c} | 属地词 {len(shudi)} 个 | 主题词并集 {len(_ci(kw_union))} 个")

    conn = get_conn()
    snap = all_post_ids(conn)

    # ---- 1-2. 逐主题逐平台搜索 + 入库（抓取层零过滤） ----
    crawl_stats: dict[str, dict] = {}
    for t in themes:
        tid = t.get("id") or t.get("theme_id") or "?"
        name = t.get("name", "")
        kws = t.get("keywords") or []
        proxy = bool(t.get("proxy")) or not kws
        words = shudi if proxy else list(kws)
        pfs = [p for p in (t.get("platforms") or [])
               if not pf_whitelist or p in pf_whitelist]
        if not pfs:
            print(f"[inc] {tid} {name}: 无平台在本次白名单内，跳过")
            continue
        rc_worst = 0
        np_sum = nc_sum = 0
        for pf in pfs:
            rc = crawl(pf, words, max_comments=max_c)
            np_, nc_ = ingest_platform(conn, pf)
            rc_worst = max(rc_worst, rc)
            np_sum += np_
            nc_sum += nc_
            # 简报「爬取与入库」表按平台聚合（与 crawl_full 一致）——
            # 不能以主题名作 key，否则表格会把主题名渲染成"平台"列。
            st = crawl_stats.setdefault(pf, {"rc": 0, "new_posts": 0, "new_comments": 0})
            st["rc"] = max(st["rc"], rc)
            st["new_posts"] += np_
            st["new_comments"] += nc_
        log_run(conn, "crawl_inc",
                f"batch={args.batch} {tid} platforms={pfs} "
                f"words={len(words)} proxy={proxy} rc={rc_worst} "
                f"new_posts={np_sum} new_comments={nc_sum}")

    # ---- 3. 剪枝（仅本次新增）：属地 AND（主题词 OR 热度） ----
    # 属地口径 = is_shudi_text 两档判定（2026-08-29 统一，与全量爬取/报告/简报一致）：
    # 仅命中需伴随档词（解放路/滨河路/双塔…）且无城市名同帖共现的新增帖在此出窗。
    new_ids = new_post_ids(conn, snap)
    union_ci = _ci(kw_union)

    def keep_filter(row, _u=union_ci, _h=heat_min) -> bool:
        # 只看正文：keyword 是搜索词，不作为属地/主题证据（否则全国性热帖被误判属地）
        if not is_shudi_text(post_content(row)):
            return False
        if _u:
            return hits_any(post_content(row), _u) or heat_of(row) >= _h
        return heat_of(row) >= _h  # 主题词并集为空（仅 proxy 主题）→ 仅热度门槛

    prune = prune_posts(conn, new_ids, start, end, keep_filter)

    # 采集+剪枝阶段结束即释放锁：analyze/应用层/简报只用 DB，不再占锁（2026-08-28 P0-3）
    release_lock()

    # ---- 4. 分析 + 应用层 + 简报（增量批次无热帖刷新，hot_stats={}） ----
    hot_stats: dict[str, dict] = {}
    if args.dry_run:
        print(f"[inc][dry-run] 完成：新增 {len(new_ids)} 帖 → 保留 {prune['kept']}；"
              f"出窗删 {prune['dropped_window']} | AND 删 {prune['dropped_filter']}")
        log_run(conn, "crawl_inc",
                f"dry-run batch={args.batch} new={len(new_ids)} kept={prune['kept']} "
                f"window={start:%m-%d %H:%M}~{end:%m-%d %H:%M}")
    else:
        # 只分析本批新入库帖（2026-08-28 建议②）：--mode new 6h 采集窗；
        # 积压消化交给独立计划任务 ai-sentiment-backlog（*/30，--mode backlog，运维笔记 #36）
        r = subprocess.run([sys.executable, str(PIPE / "analyze.py"),
                            "--mode", "new", "--window-hours", "6",
                            "--limit", "0", "--max-run", "500"],
                           cwd=ROOT)
        if r.returncode != 0:
            print(f"[inc] analyze 退出码 {r.returncode}（继续后续步骤）")
        from application_layer import run_application_layer
        app_stats = run_application_layer(conn)
        print(f"[inc] 应用层: {app_stats}")
        push_batch_brief(conn, args.batch, start, end, crawl_stats, prune, hot_stats,
                         app_stats=app_stats, send=not args.no_send)
    return 0


if __name__ == "__main__":
    sys.exit(main())
