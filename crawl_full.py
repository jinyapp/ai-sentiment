"""每日全量爬取（执行指令最终版 §四 L1275-1318，指令 #4/#5；2026-09-02 起 03:00→00:00）。

流程（固定窗口 [前日 00:00, 今日 00:00) ≈ 过去 24 小时，锚点=执行时刻）：
  1. T3 本地热榜：微博太原同城热搜话题词在 wb 搜索 + 桥接投 dy 搜索
     （2026-08-31 接入，见 pipeline/weibo_city_hot.py + douyin_city_hot.py +
     运维笔记 #50/#51；--no-t3 关闭；max_comments=0 只搜不抓评论，防 216/461 风控；
     2026-09 A 改造：wb 侧话题词走 popular 热门流采话题下头部帖，属地词主批仍综合流；
     热榜快照同时落库 hot_topics，供晚报「热榜命中」加权，见 pipeline/report.py）。
     2026-09-15 顺序前置：原排在属地词批之后必被属地批冷却挡掉（09-03 起 0 次执行），
     T3 最轻（~50 次纯搜索）故最先跑，见运维笔记 #60。
  2. 属地词表（shudi，约 106 词，OR）逐平台搜索 + 单帖 Top 10 评论
     （topics.yaml settings.max_comments_per_post；2026-08-29 起属地词隔天
     半量轮换，单日只搜约 53 词，两天覆盖全量——风控降频第三轮）。
     属地词表覆盖全部主题范围（topics.yaml 4 大主题 ⊂ shudi 词表），无需第二轮关键词。
  2. 入库（按帖子 ID 去重，INSERT OR IGNORE，抓取层零损失）。
  3. 剪枝出窗新帖（连同其评论）—— MediaCrawler 无时间过滤，窗口后置生效。
  4. 7 天热帖评论增量刷新：每平台热度 Top 30，detail 模式（--specified_id）直采帖+评论；
     已有帖的新评论按评论 ID 去重入库，旧评论永不删除（铁律 #2/#8）。
     4.5（2026-12-03）抖音互动数刷新：dy 的 detail 元数据要 secsdk 签名，httpx 侧拿不到，
     只能刷到评论；改由 pipeline/dy_stats_refresh.py 用 CDP 打开视频页、截页面自己发的
     /aweme/detail 响应取 statistics，回写点赞/评论/分享数（--dy-stats-top，默认 15）。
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

耗时实测（2026-08-29 起，含入库/分析/简报尾部）：6.4 ~ 7.9h，非预估的 3-5h——大头是
各平台 5s/请求的降频与零评论帖重试（vendor 已补 还没有人评论 短路，见
patches/media_crawler_weibo_zero_comments.md）。故 2026-09-02 起：任务改 00:00 起跑，
软停 FULL_SOFT_MAX_HOURS=6.5h（到点放弃剩余采集、照常入库/分析/简报），
硬顶 FULL_MAX_HOURS=8h（08:00 watchdog 自杀释放锁，只兜底真卡死，正常应走软停）。
运行互斥：logs/.crawl.lock 存在且不足 8 小时、且锁内 pid 进程存活（或不可判定）
时直接退出码 3，避免两个 MediaCrawler 并行；锁主人已退出（含 PID 被复用）视为
死锁残留立即自动覆盖，不必干等 8h TTL（2026-08-31 运维笔记 #52）。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PIPE = ROOT / "pipeline"
BATCH = "full"   # 分段流量计量的批次标签（logs/traffic_stages.jsonl）
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
import risk_control as rc_ctl  # noqa: E402  (B.1 节流/熔断/解耦开关，config/risk.yaml)
import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)
import traffic_meter  # noqa: E402  (分段流量计量，logs/traffic_stages.jsonl，2026-10-22)
from collect_social import (MC_PY, crawl, crawl_by_ids, ingest_platform,  # noqa: E402
                            last_risk_marker)
from comment_backfill import run as run_comment_backfill  # noqa: E402  (B.1 评论补齐批)
from crawl_common import (_ci, acquire_lock, all_post_ids,               # noqa: E402
                          FULL_SOFT_MAX_HOURS,
                          full_soft_stop_hit, hits_any, hot_items_by_platform, is_shudi_text,
                          negative_refresh_ids,
                          new_post_ids, platforms_from_topics, prune_posts,
                          push_batch_brief, release_lock, shudi_words,
                          shudi_words_daily, window_for)
from event_watch import as_themes, hits as ev_hits  # noqa: E402  (config/event_watch.yaml 事件追踪词)
from db import get_conn, log_run  # noqa: E402
from weibo_city_hot import crawl_t3_hot_topics  # noqa: E402  (T3 本地热榜：微博同城热搜话题词)
from douyin_city_hot import crawl_t3_dy_topics  # noqa: E402  (T3 本地热榜：抖音侧，微博话题词桥接)


def main() -> int:
    ap = argparse.ArgumentParser(description="00:00 每日全量爬取（属地词表 OR + 窗口剪枝 + 热帖评论刷新）")
    ap.add_argument("--dry-run", action="store_true",
                    help="仅爬取+入库+剪枝+热帖刷新，不做 analyze/应用层/简报")
    ap.add_argument("--no-send", action="store_true", help="批次简报只写 reports/，不发邮件")
    ap.add_argument("--platforms", default=None, help="逗号分隔，如 wb,xhs,dy；默认 topics.yaml")
    ap.add_argument("--start", default=None, help="手工窗口起点 'YYYY-MM-DD HH:MM:SS'（补爬用）")
    ap.add_argument("--end", default=None, help="手工窗口终点 'YYYY-MM-DD HH:MM:SS'（补爬用）")
    ap.add_argument("--hot-top", type=int, default=30,
                    help="7 天热帖评论刷新每平台 Top N（默认 30）")
    ap.add_argument("--refresh-neg", type=int, default=20,
                    help="负面帖计数刷新每平台 Top N（2026-09 计数回写；0=关闭）")
    ap.add_argument("--dy-stats-top", type=int, default=15,
                    help="抖音互动数刷新 Top N（2026-12-03；detail 接口需 secsdk 签名，"
                         "改走 CDP 页面截详情响应；0=关闭）")
    ap.add_argument("--no-t3", action="store_true",
                    help="关闭 T3 本地热榜（微博同城热搜话题词搜索）")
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
    # 事件追踪词（config/event_watch.yaml）：不参与隔天轮换，每批都搜。
    # 全量批按属地词表搜，事件专名（豪生公寓）不属于地名，落不进 shudi，得单独加。
    ev_themes = as_themes()
    ev_words: list[str] = []
    ev_match: list[str] = []
    for _t in ev_themes:
        ev_words.extend(_t.get("keywords") or [])
        ev_match.extend(_t.get("match_terms") or _t.get("keywords") or [])
    if ev_words:
        print(f"[full] 事件追踪 {[t['name'] for t in ev_themes]} → 加搜 {len(ev_words)} 词")
    platforms = ([p.strip() for p in args.platforms.split(",") if p.strip()]
                 if args.platforms else platforms_from_topics())
    # 停采开关（2026-10-22，config/platforms.yaml）：--platforms 显式指定也服从，
    # 避免手跑时又把已停采平台带回来。
    # 2026-12-15：filter_enabled 现在同时剔除「停采」与「隔天轮空」两类平台，
    # 两者的日志要分开说，否则排查时看不出到底是停采了还是今天排班轮空。
    _off_cfg = platform_switch.disabled()
    _off_alt = platform_switch.alternate_off()
    _kept = platform_switch.filter_enabled(platforms)
    _dropped = [p for p in platforms if p not in _kept]
    if _dropped:
        _by_cfg = [p for p in _dropped if p.lower() in _off_cfg]
        _by_alt = [p for p in _dropped if p.lower() in _off_alt]
        if _by_cfg:
            print(f"[full] 停采平台 {_by_cfg}（config/platforms.yaml disabled），本批跳过")
        if _by_alt:
            print(f"[full] 隔天轮空 {_by_alt}（config/platforms.yaml platforms_alternate），"
                  f"本批跳过、明日再采")
    platforms = _kept
    # 单帖评论上限（2026-11-09 P2-4）：统一读 config/risk.yaml，不再读 topics.yaml。
    # 重点帖（风险≥premium_risk_min 或 互动≥premium_heat_min）由评论补齐批自动放宽到
    # premium_max_comments_per_post，这里给的是普通档上限。
    max_c = int(rc_ctl.section("comments").get("backfill_max_comments_per_post", 10))
    # B.1（2026-09-02）评论/搜索解耦：解耦口径下**搜索批不抓评论**（max_comments=0，
    # 另经 MC_ENABLE_GET_COMMENTS=0 双保险），评论由剪枝后的「评论补齐批」按热度定向
    # detail 直采（见 pipeline/comment_backfill.py）。回滚：config/risk.yaml
    # comments.decoupled: false。
    decoupled = bool(rc_ctl.section("comments").get("decoupled", True))
    search_max_c = 0 if decoupled else max_c
    print(f"[full] 属地词 {len(shudi)}/{len(shudi_full)}（隔天轮换） | "
          f"平台 {platforms} | 单帖评论 ≤{max_c}"
          + ("｜评论解耦：搜索批不抓评论，剪枝后走评论补齐批" if decoupled else "｜旧口径：批内抓评论"))

    conn = get_conn()
    snap = all_post_ids(conn)
    crawl_stats: dict[str, dict] = {}
    soft_stopped = False

    # ---- 1. T3 本地热榜：微博同城热搜话题词搜索（2026-09-15 顺序前置）----
    # 替代 themes.yaml 文档化的「属地词+热度阈值」代用方案（proxy: true）：
    # 话题词直接来自微博太原同城热搜（data/hot/weibo_taiyuan_hot.json，pipeline/
    # weibo_city_hot.py 经 CDP 登录态抓取），天生太原/山西本地，命中率远高于属地词
    # OR 搜索。wb 用微博话题词直搜；dy 用微博话题词桥接 + 抖音太原过滤词（2026-xx
    # 接入，见 pipeline/douyin_city_hot.py）。xhs 暂不投（无同城热榜数据源，461 风控最重）。
    # 任一步骤不可用（CDP 未开/微博未登录/接口异常/平台冷却）→ 静默跳过，绝不阻断批次。
    # 负载：wb 25 词 + dy 25 词 ≈ 50 次搜索/天（相对属地词半量 53 词/平台量级更轻）。
    # 只搜帖子不抓评论（max_comments=0）：评论端点最易触发 216/461 风控，
    # 评论由热帖刷新统一负责（2026-08-31 实测见运维笔记 #50）。
    #
    # 【顺序前置（2026-09-15，运维笔记 #60）】T3 原排在属地词批之后 → 属地批一熔断
    # 就写 2~4h 冷却 → T3 的 in_risk_cooldown 必命中并静默跳过，自 09-03 起 T3
    # 0 次执行（run_log 全历史仅 1 条）。T3 仅 ~50 次纯搜索、最轻，前置可吃到
    # 未冷却窗口；反向保护仍保留：T3 若先撞风控写下的冷却会让属地批退避——
    # 同一出口 IP/同一搜索端点，该退避是正确行为，故无需拆独立冷却 key（wb:t3）。
    t3_stats: dict[str, dict] = {}
    if args.no_t3:
        print("[full] --no-t3：跳过同城热搜话题词搜索")
    elif full_soft_stop_hit():
        soft_stopped = True
        print("[full][soft-stop] 跳过 T3 本地热榜搜索")
    else:
        with traffic_meter.stage("T3-微博同城热搜词", BATCH):
            t3_stats.update(crawl_t3_hot_topics(["wb"], conn, window=(start, end)) or {})
        with traffic_meter.stage("T3-抖音热点词", BATCH):
            t3_stats.update(crawl_t3_dy_topics(conn, window=(start, end)) or {})
        if t3_stats:
            crawl_stats.update({f"{pf}_t3": s for pf, s in t3_stats.items()})
            log_run(conn, "crawl_full",
                    "t3 hot-topics " + ",".join(
                        f"{pf}={s['topics']}词 new={s['new_posts']} nc={s['new_comments']}"
                        for pf, s in t3_stats.items()))

    # ---- 2. 属地词表搜索 + 入库 ----
    for pf in platforms:
        if full_soft_stop_hit():
            soft_stopped = True
            print(f"[full][soft-stop] 已运行超 {FULL_SOFT_MAX_HOURS:g}h，"
                  f"跳过剩余采集（自 {pf} 起），直接进剪枝/分析/简报收尾")
            break
        st: dict = {}
        words = shudi + ev_words if ev_words else shudi
        with traffic_meter.stage(f"搜索-{pf}({len(words)}词)", BATCH):
            rc = crawl(pf, words, max_comments=search_max_c, stats_out=st)
        np_, nc_ = ingest_platform(conn, pf, window=(start, end))
        st.update({"rc": rc, "new_posts": np_, "new_comments": nc_})
        crawl_stats[pf] = st
    log_run(conn, "crawl_full", f"search {platforms} 词表=shudi({len(shudi)})"
            + (" soft-stop" if soft_stopped else ""))

    # ---- 3. 窗口剪枝（仅本次新增：出窗 + 正文属地过滤） ----
    # 只看正文 content 是否命中属地词——搜索词「太原」不代表帖子本身属地，
    # 否则全国性热帖（如育儿视频、全国新闻）会混入属地库（2026-08-27 用户反馈）。
    # 口径 = is_shudi_text 两档判定（2026-08-29 统一）：地标词分专属/需伴随，
    # 仅命中需伴随档词（解放路/滨河路/双塔…）且无城市名同帖共现的新增帖在此出窗，
    # 与报告/简报层一致（此前用粗口径 hits_any，本溪「滨河路」帖即漏至此层）。
    new_ids = new_post_ids(conn, snap)
    _ev_terms = list(ev_match) if ev_match else []

    def _keep(row, _e=_ev_terms):
        body = row.get("content") or ""
        # 事件追踪词命中即保留：专名（豪生公寓）本身已界定本地某场具体事件，
        # 正文常不带「太原」，按属地判定会被剪掉。组合词要求同帖全中。
        if _e and ev_hits(body, _e):
            return True
        return is_shudi_text(body)

    prune = prune_posts(conn, new_ids, start, end, keep_filter=_keep)

    # ---- 3.5 评论补齐批（B.1 解耦，2026-09-02）----
    # 搜索批 max_comments=0 只采帖；本步对「本批新增 ∧ 剪枝后存活 ∧ 搜索快照显示有评论」
    # 的帖按热度降序 detail 直采评论（每平台上限 comments.backfill_top_per_platform，
    # 阶段共享墙钟预算 comments.backfill_budget_min，自带分片 + 连续风控熔断）。
    # 放在剪枝之后 = 不给会被报告丢弃的帖白烧评论配额；失败最多丢评论，不丢帖、不丢简报。
    comment_stats: dict[str, dict] = {}
    if decoupled:
        with traffic_meter.stage("评论补齐", BATCH):
            comment_stats = run_comment_backfill(
                conn, new_ids, platforms, max_comments=max_c, window=(start, end)) or {}
        if comment_stats:
            log_run(conn, "crawl_full", "comment-backfill " + ",".join(
                f"{pf}=ids{s.get('ids', 0)} nc{s.get('new_comments', 0)}"
                f"{'(breaker)' if s.get('breaker_tripped') else ''}"
                f"{'(budget)' if s.get('budget_hit') else ''}"
                for pf, s in comment_stats.items()))

    # ---- 4. 7 天热帖评论增量刷新（detail 直采） ----
    # tt（今日头条）不支持 detail 直采（无指定 ID 接口，自带搜索器只走关键词搜索），
    # 直接跳过；其增量覆盖完全由 00:00 属地词搜索 + 18:00 增量批承担。
    # 2026-09 计数回写改造：候选 = 热帖 Top N（min_hot=100）∪ 负面帖 Top N（每平台
    # --refresh-neg，低热度预警个案也随时间刷新）；重采所得更高互动数由
    # ingest_platform → bump_post_stats 单调回写 posts 计数。
    hot = {k: v for k, v in hot_items_by_platform(conn, per_platform=args.hot_top).items()
           if k != "tt"}
    if args.refresh_neg > 0:
        neg = {k: v for k, v in negative_refresh_ids(conn, per_platform=args.refresh_neg).items()
               if k != "tt"}
        for pf, ids in neg.items():
            before = len(hot.get(pf, []))
            hot[pf] = list(dict.fromkeys(hot.get(pf, []) + ids))
            if len(hot[pf]) > before:
                print(f"[full][hot] {pf} 并入负面刷新候选 +{len(hot[pf]) - before} ids")
    hot_stats: dict[str, dict] = {}
    # 2026-12-03：热帖刷新与第 3.5 步评论补齐共用同一批候选（本批新增热帖 ≈ 热帖 Top N），
    # 两步都对同一帖 detail 直采评论 → 第 4 步恒 new_comments=0，日志看着像空转，
    # 实际白烧配额（每帖约 18s）并叠加微博「博主已开启防火墙」风控。
    # 用第 3.5 步回报的 covered 做差集，只刷它没覆盖到的帖。
    covered: dict[str, set[str]] = {
        pf: {str(i) for i in (s.get("covered") or [])}
        for pf, s in (comment_stats or {}).items()}
    for pf, ids in hot.items():
        if pf not in platforms:
            print(f"[full][hot] {pf} 不在本次平台范围，跳过")
            continue
        cov = covered.get(pf) or set()
        n_covered = 0
        if cov:
            before = len(ids)
            ids = [i for i in ids if str(i) not in cov]
            n_covered = before - len(ids)
            if n_covered:
                print(f"[full][hot] {pf} {n_covered} 帖评论已由第 3.5 步补齐覆盖，"
                      f"跳过重复直采（剩 {len(ids)} 帖）")
        if not ids:
            hot_stats[pf] = {"ids": 0, "rc": 0, "new_posts": 0, "new_comments": 0,
                             "covered_by_backfill": n_covered, "all_covered": True}
            log_run(conn, "hot_refresh",
                    f"{pf} ids=0 covered_by_backfill={n_covered} meta=skip(评论补齐已全覆盖)")
            continue
        if soft_stopped or full_soft_stop_hit():
            soft_stopped = True
            print(f"[full][soft-stop] 跳过热帖评论刷新（自 {pf} 起）")
            break
        if last_risk_marker(pf):
            print(f"[full][hot] {pf} 本批检测到风控/登录标记，跳过 detail 直采（避免 461/blocked 叠加）")
            hot_stats[pf] = {"ids": len(ids), "rc": -2, "new_posts": 0, "new_comments": 0,
                             "risk": True, "covered_by_backfill": n_covered}
            continue
        st: dict = {}
        # dy 的 detail 接口要 x-secsdk 签名（浏览器 JS 现算），httpx 侧必然 404/403 →
        # get_aweme_detail 返回 None，只能刷到评论、刷不到互动数。stage/log 里点明，
        # 别再让「new_posts=0」看起来像正常空跑；计数由 4.5 步走 CDP 补（2026-12-03）。
        tag = "·仅评论" if pf == "dy" else ""
        with traffic_meter.stage(f"热帖刷新-{pf}({len(ids)}帖){tag}", BATCH):
            rc = crawl_by_ids(pf, ids, max_comments=max_c, stats_out=st)
        np_, nc_ = ingest_platform(conn, pf, window=(start, end))
        st.update({"ids": len(ids), "rc": rc, "new_posts": np_, "new_comments": nc_,
                   "covered_by_backfill": n_covered})
        hot_stats[pf] = st
        log_run(conn, "hot_refresh",
                f"{pf} ids={len(ids)} new_posts={np_} new_comments={nc_}"
                f" covered_by_backfill={n_covered}"
                + (" meta=skip(secsdk，计数由 dy_stats 补)" if pf == "dy" else "")
                + (" meta=no-new(重采无新评论，均为库里已有)" if (nc_ == 0 and pf != "dy") else "")
                + (f" chunks={st.get('chunks_done')}/{st.get('chunks_total')}"
                   f" skipped={st.get('chunks_skipped')}"
                   f"{' breaker' if st.get('breaker_tripped') else ''}"
                   if st.get("chunks_total") else ""))
    if not hot_stats:
        print("[full][hot] 无可刷新的热帖（或均无 URL）")

    # ---- 4.5 抖音互动数刷新（2026-12-03）----
    # 上一步对 dy 只刷到评论（detail 元数据需 secsdk 签名），点赞/评论/分享数一直冻在首采。
    # 走 CDP：打开视频页，截页面自己发出的 /aweme/detail 响应取 statistics。
    # 放在热帖刷新之后，复用同一批候选（ids 已按热度排好），只取前 --dy-stats-top 条。
    dy_ids = hot.get("dy") or []
    if dy_ids and "dy" in platforms and args.dy_stats_top > 0 and not soft_stopped:
        sel = dy_ids[:args.dy_stats_top]
        if not full_soft_stop_hit():
            print(f"[full][dy-stats] 互动数刷新 {len(sel)} 帖（CDP，媒体请求已 abort）")
            with traffic_meter.stage(f"dy计数刷新({len(sel)}帖)", BATCH):
                r = subprocess.run([str(MC_PY), str(PIPE / "dy_stats_refresh.py"),
                                    "--ids", ",".join(sel)],
                                   cwd=ROOT, capture_output=True, text=True, timeout=1800)
            out = (r.stdout or "").strip().splitlines()
            print("[full][dy-stats] " + (out[-1] if out else f"退出码 {r.returncode}"))
            if r.returncode != 0 and r.stderr:
                print("[full][dy-stats][stderr] " + r.stderr.strip().splitlines()[-1][:200])
        else:
            print("[full][dy-stats] 软停时间到，跳过抖音互动数刷新")

    # 分段流量汇总（2026-10-22）：一眼看出本批流量花在哪个平台/阶段，
    # 明细见 logs/traffic_stages.jsonl（python pipeline/traffic_meter.py 可复查）
    print(traffic_meter.report(batch=BATCH))

    # 采集阶段结束即释放锁：analyze/应用层/简报只用 DB（WAL 安全），不再占锁，
    # 避免长耗时分析拖长锁持有时间（2026-08-28 P0-3）；main 的 finally 兜底幂等。
    release_lock()

    # ---- 5. 分析 + 应用层 + 简报 ----
    if args.dry_run:
        print(f"[full][dry-run] 完成：新增 {len(new_ids)} 帖 → 保留 {prune['kept']}；"
              f"评论补齐 "
              f"{ {k: v.get('new_comments', 0) for k, v in comment_stats.items()} }；"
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
                         app_stats=app_stats, send=not args.no_send,
                         comment_stats=comment_stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
