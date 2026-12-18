"""18:00 增量爬取（执行指令最终版 §四，指令 #4/#5 双分层之增量层）。

【2026-10-19 改点】增量批 15:00 → 18:00（用户要求），批次号 = 18，
  窗口 = [今日 00:00, 今日 18:00) ≈ 过去 18 小时（WINDOW_HOURS["18"]=18）。
【2026-09-02 锚点修订】全量改 00:00 起跑后，增量批窗口锚点对齐全量起点，
  恰好接在全量窗口（[前日 00:00, 今日 00:00)）之后，不重叠、不留凌晨缝。
【2026-08-27 降频】增量批由 10/16/22 三批改为每日单批（风控降频，见运维笔记#33）。

流程（固定窗口，铁律 #1）：
  1. 按主题（config/themes.yaml T1-T4）逐主题搜索：
     - 非 proxy 主题用主题关键词；proxy 主题（T3 本地热榜）已停用
       （platforms 置空，T3 只在 00:00 全量跑——属地词由全量层负责）。
     - 每主题按其 platforms 配置逐平台搜索 + 单帖 Top N 评论
       （themes.yaml settings.max_comments_per_post，--max-comments 可覆盖）。
  2. 入库（按帖子 ID 去重，INSERT OR IGNORE，抓取层零损失）。
  3. 剪枝出窗/不满足 AND 的「本次新增」帖：
     保留条件 = 命中属地词 AND（命中任一主题关键词 OR 热度 ≥ heat_min(2000)）。
     只触碰本次新增，历史帖子与既有评论永不触碰（铁律 #2/#8）。
  4. analyze（仅本批新入库帖，--mode new 6h 窗；积压由 ai-sentiment-backlog 任务消化）→ 应用层（打标 + AND 预警）→ 批次简报写 reports/
     并邮件推送（reports/{日期}-18点批次-简报.md）。

与全量层的区别：增量批次不做 7 天热帖评论刷新（那是 00:00 全量层职责）。

用法：
  python crawl_incremental.py --batch 18              # 18:00 批次（完整流程，发邮件）
  python crawl_incremental.py --batch 18 --dry-run   # 仅爬取+入库+剪枝
  python crawl_incremental.py --batch 18 --no-send   # 简报落盘但不发邮件
  python crawl_incremental.py --batch 18 --themes T1,T4   # 只跑指定主题
  python crawl_incremental.py --batch 18 --platforms wb,dy # 每主题的平台白名单
  python crawl_incremental.py --batch 18 --start "2026-10-19 00:00:00" \
                              --end   "2026-10-19 18:00:00"  # 手工窗口（补爬用）
  python crawl_incremental.py --batch 18 --max-comments 5    # 覆盖单帖评论上限

耗时预估：约 132 次词搜索（T1/T2/T4 44 词 × 3 平台；T3 停用不参与）
≈ 1-2 小时 / 批次，每批约 9 次 MediaCrawler 进程。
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
BATCH = "inc"   # 运行期被 _run 覆盖为 inc18 等
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
import risk_control as rc_ctl  # noqa: E402  (B.1 节流/熔断/解耦开关，config/risk.yaml)
import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)
import traffic_meter  # noqa: E402  (分段流量计量，logs/traffic_stages.jsonl，2026-10-22)
from event_watch import as_themes, hits as ev_hits  # noqa: E402  (config/event_watch.yaml 事件追踪词)
from collect_social import crawl, ingest_platform  # noqa: E402
from comment_backfill import run as run_comment_backfill  # noqa: E402  (B.1 评论补齐批)
from crawl_common import (_ci, acquire_lock, all_post_ids, heat_of,  # noqa: E402
                          hits_any, is_shudi_text, load_themes, new_post_ids,
                          post_content, prune_posts, push_batch_brief,
                          release_lock, shudi_words, window_for)
from db import get_conn, log_run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(
        description="18:00 增量爬取（按主题关键词 + 窗口/AND 剪枝 + 批次简报）")
    ap.add_argument("--batch", required=True, choices=["18", "15", "10", "16", "22"],
                    help="批次：18（当前启用）；15/10/16/22 为历史批次（已停用）")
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
    ap.add_argument("--no-event-watch", action="store_true",
                    help="本批不叠加事件追踪词（config/event_watch.yaml）")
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


def _qualify(words, qualifier: str) -> list[str]:
    """主题词加属地前缀，仅用于「搜索关键词」（2026-10-22）。

    背景：T1/T2/T4 的裸事件词（火灾/坠楼/打人/爆炸…）直搜返回的是全国内容，
    实测两日 2013 帖里仅 2 帖正文含太原属地词（0.1%），剪枝阶段又全部 AND 删掉
    —— 等于一半采集配额空转。改为「太原+事件词」组合检索，同量级查询预算换回属地命中。

    注意：keep_filter 的 kw_union 仍用**裸词**（见 _run），故只在构造搜索词时加前缀；
    若把前缀写进 kw_union，hits_any(content, union) 会要求正文出现「太原火灾」整串，
    导致所有帖子被误删。
    """
    q = (qualifier or "").strip()
    if not q:
        return [str(w).strip() for w in (words or []) if str(w).strip()]
    out = []
    for w in words or []:
        w = str(w).strip()
        if not w:
            continue
        out.append(w if w.startswith(q) else q + w)
    return out


def _strip_qualifier(words, qualifier: str) -> list[str]:
    """去掉主题词开头的属地前缀，专供 keep_filter 的 kw_union（2026-10-22 防御）。

    搜索用「太原火灾」，剪枝判定必须回到裸词「火灾」——hits_any 是**连续子串**匹配，
    正文只会写「小店区一小区火灾」，永远不会出现「太原火灾」这个整串；一旦把带前缀的
    词喂给 hits_any，命中率归零 → 剪枝把所有新帖都删掉（表现为「跑完整批、库里 0 新增」）。

    这里做一次幂等归一：词表里已经带前缀（人工手改 themes.yaml / 以后换限定词）时
    自动剥掉，保证 kw_union 恒为裸词；不带前缀的原样返回。
    """
    q = (qualifier or "").strip()
    out = []
    for w in words or []:
        w = str(w).strip()
        if not w:
            continue
        out.append(w[len(q):] if q and w.startswith(q) and len(w) > len(q) else w)
    return out


def _run(args, start: datetime, end: datetime) -> int:
    cfg = load_themes()
    settings = cfg.get("settings", {}) or {}
    heat_min = int(settings.get("heat_min", 1000))
    max_c = args.max_comments if args.max_comments is not None \
        else int(rc_ctl.section("comments").get("backfill_max_comments_per_post", 10))
    # 单帖上限统一真源（2026-11-09 P2-4）：原先读 themes.yaml settings.max_comments_per_post
    # （=5），与全量批读 topics.yaml（=10）各写一份、改一处另一处不生效。重点帖
    # （风险≥premium_risk_min 或 互动≥premium_heat_min）由评论补齐批放宽到 premium 档。
    # 2026-10-22：主题词搜索加属地前缀（真源 word_sources.yaml themes.settings.search_qualifier）
    qualifier = str(settings.get("search_qualifier") or "").strip()
    shudi = shudi_words()

    themes = cfg.get("themes", []) or []
    theme_ids = [t.strip() for t in args.themes.split(",") if t.strip()] \
        if args.themes else None
    # 事件级追踪词（config/event_watch.yaml）：临时主题，插在常规主题之前。
    # 目的是让「某场火」的专名当天就进订阅，而不是等它成了话题才回头捞——
    # 事后回捞受平台历史接口限制，捞不回来。未过期时才生效，到期自动消失。
    # 事件主题不受 --themes 白名单约束：18:00 批固定带 --themes T1,T2,T4,T5，
    # 若跟着白名单走，事件追踪在最主力的一批里永远进不来（2026-12-11 实测确认）。
    # 要临时跳过事件追踪，用 --no-event-watch。
    ev_themes = [] if args.no_event_watch else as_themes()
    if ev_themes:
        themes = ev_themes + themes
        print("[inc] 事件追踪 %s（config/event_watch.yaml）"
              % "、".join(t["name"] for t in ev_themes))
    themes = [t for t in themes
              if t.get("event_watch")
              or not theme_ids
              or (t.get("id") or t.get("theme_id")) in theme_ids
              or (t.get("name") or "").strip() in theme_ids]
    if not themes:
        print(f"[inc] 没有匹配的主题（--themes {args.themes}）")
        return 2
    pf_whitelist = {p.strip() for p in args.platforms.split(",") if p.strip()} \
        if args.platforms else None
    # 停采开关（2026-10-22，config/platforms.yaml）：themes.yaml 的 platforms 是词表生成物，
    # 停采走独立开关，避免改生成物、也便于一键恢复。
    # 2026-12-15：改为「停采 ∪ 今日轮空」——platforms_alternate 的隔天轮换要让增量批
    # 也生效，否则 18:00 批仍会去跑今天轮空的 bili/tieba（全量批省下的时间又被吃掉）。
    # 注意 is_enabled() 不含轮空（那是排班、不是开关），这里必须显式取并集。
    pf_off = platform_switch.disabled() | platform_switch.alternate_off()
    if pf_off:
        print(f"[inc] 跳过平台 {sorted(pf_off)}（停采∪隔天轮空，config/platforms.yaml）")

    kw_union: list[str] = []  # 非 proxy 主题关键词并集（keep_filter 用，必须是裸词）
    ev_kw_union: list[str] = []  # 事件追踪词：命中即保留，不看属地与热度
    for t in themes:
        if t.get("event_watch"):
            ev_kw_union.extend(t.get("match_terms") or t.get("keywords") or [])
            continue
        if not (bool(t.get("proxy")) or not t.get("keywords")):
            # 归一去前缀：即使词表被手改成「太原火灾」，剪枝仍按「火灾」判定
            kw_union.extend(_strip_qualifier(t.get("keywords") or [], qualifier))

    print(f"[inc] 主题 {[t.get('id') or t.get('theme_id') for t in themes]} | 热度阈值 ≥{heat_min} | "
          f"单帖评论 ≤{max_c} | 属地词 {len(shudi)} 个 | 主题词并集 {len(_ci(kw_union))} 个")

    conn = get_conn()
    snap = all_post_ids(conn)

    # ---- 1-2. 逐主题逐平台搜索 + 入库（抓取层零过滤） ----
    # B.1（2026-09-02）评论/搜索解耦：解耦口径下搜索批 max_comments=0，
    # 评论由剪枝后的「评论补齐批」统一 detail 直采（见 pipeline/comment_backfill.py）。
    decoupled = bool(rc_ctl.section("comments").get("decoupled", True))
    search_max_c = 0 if decoupled else max_c
    if decoupled:
        print("[inc] 评论解耦已启用：搜索批不抓评论，剪枝后走评论补齐批"
              "（回滚 config/risk.yaml comments.decoupled: false）")
    crawl_stats: dict[str, dict] = {}
    for t in themes:
        tid = t.get("id") or t.get("theme_id") or "?"
        name = t.get("name", "")
        kws = t.get("keywords") or []
        proxy = bool(t.get("proxy")) or not kws
        # 主题词搜索用「属地+事件词」组合；属地词主题（proxy）本身已是属地词，不加前缀
        # 事件追踪词（no_qualify）已是可搜的完整串，再套「太原」前缀会搜不到
        words = shudi if proxy else (kws if t.get("no_qualify") else _qualify(kws, qualifier))
        pfs = [p for p in (t.get("platforms") or [])
               if p not in pf_off and (not pf_whitelist or p in pf_whitelist)]
        if not pfs:
            print(f"[inc] {tid} {name}: 无平台在本次白名单内，跳过")
            continue
        rc_worst = 0
        np_sum = nc_sum = 0
        for pf in pfs:
            st: dict = {}
            # 分段流量计量（2026-10-22）：本主题本平台一段，便于按主题/平台归因
            with traffic_meter.stage(f"搜索-{pf}-{tid}({len(words)}词)", BATCH):
                rc = crawl(pf, words, max_comments=search_max_c, stats_out=st)
            np_, nc_ = ingest_platform(conn, pf, window=(start, end))
            st.update({"rc": rc, "new_posts": np_, "new_comments": nc_})
            rc_worst = max(rc_worst, rc)
            np_sum += np_
            nc_sum += nc_
            # 简报「爬取与入库」表按平台聚合（与 crawl_full 一致）——
            # 不能以主题名作 key，否则表格会把主题名渲染成"平台"列。
            agg = crawl_stats.setdefault(pf, {"rc": 0, "new_posts": 0, "new_comments": 0,
                                              "chunks_total": 0, "chunks_done": 0,
                                              "chunks_skipped": 0, "markers": []})
            agg["rc"] = max(agg["rc"], rc)
            agg["new_posts"] += np_
            agg["new_comments"] += nc_
            for k in ("chunks_total", "chunks_done", "chunks_skipped"):
                agg[k] = agg.get(k, 0) + int(st.get(k, 0) or 0)
            agg["markers"] = (agg.get("markers") or []) + list(st.get("markers") or [])
            agg["breaker_tripped"] = bool(agg.get("breaker_tripped")) or bool(st.get("breaker_tripped"))
            agg["budget_hit"] = bool(agg.get("budget_hit")) or bool(st.get("budget_hit"))
        log_run(conn, "crawl_inc",
                f"batch={args.batch} {tid} platforms={pfs} "
                f"words={len(words)} proxy={proxy} rc={rc_worst} "
                f"new_posts={np_sum} new_comments={nc_sum}")

    # ---- 3. 剪枝（仅本次新增）：属地 AND（主题词 OR 热度） ----
    # 属地口径 = is_shudi_text 两档判定（2026-08-29 统一，与全量爬取/报告/简报一致）：
    # 仅命中需伴随档词（解放路/滨河路/双塔…）且无城市名同帖共现的新增帖在此出窗。
    new_ids = new_post_ids(conn, snap)
    union_ci = _ci(kw_union)
    ev_terms = list(ev_kw_union)

    def keep_filter(row, _u=union_ci, _h=heat_min, _e=ev_terms) -> bool:
        # 只看正文：keyword 是搜索词，不作为属地/主题证据（否则全国性热帖被误判属地）
        body = post_content(row)
        # 事件追踪词命中即保留：这些词本身就是本地某场具体事件的专名，
        # 正文常只写「豪生公寓起火」不带「太原」，走属地判定会被误剪。
        # 组合词要求同帖全中（「迎泽」+「公寓火灾」），单个成分不作为证据。
        if _e and ev_hits(body, _e):
            return True
        if not is_shudi_text(body):
            return False
        if _u:
            return hits_any(body, _u) or heat_of(row) >= _h
        return heat_of(row) >= _h  # 主题词并集为空（仅 proxy 主题）→ 仅热度门槛

    prune = prune_posts(conn, new_ids, start, end, keep_filter)

    # ---- 3.4 域外热榜话题补采（2026-11-09）：标题不带属地词的本地大事 ----
    # 背景：out 话题被 classify 完全丢弃 → 11-07「无薪酬招募跟岗老师小学已叫停」
    # 上同城榜第 1 位却从未转采。折中：只取榜前 3 的 out 话题、每话题每天 1 次、
    # real_time 流补搜；搜回的帖**不走 AND 剪枝**（它们本来就无属地词，剪了等于白搜），
    # 由事件级属地继承（window_events/_load_events）决定是否进事件区展示。
    # 必须放在 prune_posts 之后：本批 new_ids 已定，补采帖不在其列，不会被剪掉。
    ots_ids: list[str] = []      # 补采入库的帖（2026-11-09：要并进评论补齐候选，见 3.5）
    if "wb" not in pf_off:
        try:
            from weibo_city_hot import out_top_topics, mark_out_topics
            ots = out_top_topics()
            if ots:
                ots_kws = [t["keyword"] for t in ots]
                ots_desc = " ｜ ".join(f"#{t['rank']} {t['keyword']}" for t in ots)
                print(f"[inc] 域外热榜话题补采（每话题每天 1 次）：{ots_desc}")
                _st: dict = {}
                _snap_ots = all_post_ids(conn)   # 记补采前的 id 快照，用于取回补采入库的帖
                with traffic_meter.stage("域外话题补采-wb", BATCH):
                    _rc = crawl("wb", ots_kws, max_comments=0, stats_out=_st,
                                weibo_search_type="real_time")
                _np, _nc = ingest_platform(conn, "wb", window=(start, end))
                ots_ids = new_post_ids(conn, _snap_ots)
                mark_out_topics(ots_kws)
                log_run(conn, "crawl_inc",
                        f"out-topics batch={args.batch} kws={len(ots_kws)} "
                        f"rc={_rc} new_posts={_np} new_comments={_nc}")
                print(f"[inc] 域外话题补采完成：新增帖 {_np}（rc={_rc}）；"
                      f"其中 {len(ots_ids)} 帖并入评论补齐候选")
        except Exception as exc:  # noqa: BLE001 —— 补采失败不阻断批次
            print(f"[inc] 域外话题补采跳过（{type(exc).__name__}: {exc}）")
    # 分段流量汇总（2026-10-22）：明细 logs/traffic_stages.jsonl
    print(traffic_meter.report(batch=BATCH))

    # ---- 3.5 评论补齐批（B.1 解耦）：本批新增 ∧ 存活 ∧ 搜索快照有评论 → detail 直采 ----
    # 平台范围 = 本批实际爬到的平台（crawl_stats 的 key）；tt 无 detail 通道，run() 内部已排除。
    # 2026-11-09：补采帖（ots_ids）不在 new_ids 里 → 旧实现跳过它们，恰恰是「最该看评论的
    # 核心事件帖」评论为空。现并入候选；补采只有 wb，批次主题没带 wb 时也要把 wb 补进平台列表。
    comment_stats: dict[str, dict] = {}
    # 2026-12-10：max_comments=0 表示「本批只采帖、不碰评论」（comment_backfill 文档口径），
    # 此前只把 normal 档上限压到 0，premium 档仍按 50 条/帖跑，带 300s 片间停顿——
    # 实测 20:00 补采批因此白跑 30 分钟、121 MB，直接顶穿 20:30 出报窗口。
    if decoupled and max_c <= 0:
        print("[inc] max_comments=0 → 跳过评论补齐批（本批只入库帖）")
    elif decoupled and (crawl_stats or ots_ids):
        _pfs = list(crawl_stats.keys())
        if ots_ids and "wb" not in _pfs:
            _pfs.append("wb")
        _cand_ids = list(dict.fromkeys([*new_ids, *ots_ids]))
        if ots_ids:
            print(f"[inc] 评论补齐候选 {len(_cand_ids)} 帖（含域外补采 {len(ots_ids)} 帖）")
        with traffic_meter.stage("评论补齐", BATCH):
            comment_stats = run_comment_backfill(conn, _cand_ids, _pfs,
                                                 max_comments=max_c, window=(start, end)) or {}
        if comment_stats:
            log_run(conn, "crawl_inc", "comment-backfill batch=" + args.batch + " " + ",".join(
                f"{pf}=ids{s.get('ids', 0)} nc{s.get('new_comments', 0)}"
                f"{'(breaker)' if s.get('breaker_tripped') else ''}"
                f"{'(budget)' if s.get('budget_hit') else ''}"
                for pf, s in comment_stats.items()))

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
                         app_stats=app_stats, send=not args.no_send,
                         comment_stats=comment_stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
