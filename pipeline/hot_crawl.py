# -*- coding: utf-8 -*-
"""热榜话题增量转采集（P2-1，2026-10-27）。

## 解决的问题（实测归因）

10-26 太原同城热搜全天 35 个话题（去重），报告里 21 条挂在「榜上热议 · 本地暂无
帖覆盖」脚注下。拆开看是两类完全不同的原因：

  ① **16 条 = 白天新上榜，从未被采集过**（主因）
     热榜每 2 小时刷一次（run_wb_city_hot.ps1），但话题词只被 T3 采集消费一次，
     且是 00:00 全量批读「00:00 那一刻的榜单」。白天 02:00~22:00 新冒出来的话题
     （#山西一小区物业把落叶做成好运熊#、#迪亚洛深情表白山西#…）进了 hot_topics
     表、进了晨报，却从未被投去搜索 —— 榜上有、库里没有。
  ② **5 条 = 采了但热门流 0 结果**
     T3 用 popular 热门流搜话题词，长尾词（#晋祠博物馆#、#太空水母火箭云形成有3个
     条件#）在热门流里没内容，返回 0 条。这类词在 real_time 实时流是有帖的。
     → 兜底逻辑在 weibo_city_hot.crawl_t3_hot_topics 里（本模块也复用同一兜底）。## 本模块做什么

把「抓榜」和「转采集」接成闭环：每 2 小时抓完榜，就把**这一轮新出现的话题**
投去微博搜索，只搜不抓评论（评论端点最易触发 216/461，评论仍由 00:00 批的
评论补齐走 detail 直采）。

## 风控预算（比现状更省，不是更多）

现状：每天 1 次 × 25 词，且**是同一批词反复搜**（00:00 榜单 12~17 词）。
本模块：全天才 25~35 个话题是新的，去掉域外大致 20~25 个可采，每个最多搜 2 次
（首次 + 8 小时热度上升后补一次）。净搜索量与现状同量级，但**不重复搜同一个词**。
单次限额 MAX_PER_RUN=6，避开榜单一刷就全量轰炸。

## 搜索流与窗口（两处实测坑，别再踩）

  - **窗口 = [今日 00:00, now)**，与日报自然日口径严格一致。首测图省事用了 72h
    宽窗，把 10-25/10-26 已被剪枝的历史帖重新灌回 82 条，已发布的 10-26 晚报
    数据会被事后改写 —— 口径不可回溯是大忌，宁可少采不可乱采。
  - **搜索流 = real_time 实时流**。首测用 popular 热门流，两个话题 1152 条命中
    全部出窗（热门流按互动排序，热度高的多是几天前的帖），入库 0 条。增量批要的
    是「今天刚发的」，只有实时流能把还没攒起互动的新帖顶上来。

## 台账

hot_crawl_log(city, keyword, ...) 记首次上榜/首次与末次转采/累计新增帖数，
让 report.py 能把脚注拆成「没去采」和「采了没属地帖」两档 —— 这是本模块存在的
另一半理由：**口径要能自证**。

## 用法

  python pipeline/hot_crawl.py --dry-run     # 只看本轮待采话题（不采集）
  python pipeline/hot_crawl.py               # 增量转采（时段/冷却/限额保护）
  python pipeline/hot_crawl.py --max 3       # 本轮最多 3 个话题
  python pipeline/hot_crawl.py --force       # 忽略时段限制（调试用）
  python pipeline/hot_crawl.py --report      # 打印台账覆盖概况
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from crawl_common import classify_hot_topic  # noqa: E402  (与报告/批次共用一套分档口径)
from db import get_conn, hot_crawl_mark, hot_crawl_seen, log_run  # noqa: E402

CITY = "太原"

# 单次最多转采几个话题（抓榜 2 小时一轮 → 一轮最多 6 个，全天最坏 12×6=72 次，
# 但真实新话题全天只有 25~35 个，限额只防「榜单一刷全变」的极端情况）。
MAX_PER_RUN = 6
# 同一话题两次搜索的最小间隔：热度还在爬升的话题，隔 8 小时补采一次能捞到新帖；
# 太密则纯烧配额（同一话题 2 小时内帖子增量极小）。
RESEARCH_GAP_H = 8.0
# 同一话题最多搜几次（首次 + 一次补采）。超过后即便还在榜上也不再采——
# 它已经被充分覆盖，继续搜是重复劳动。
MAX_SEARCHES = 2
# 只看最近几小时的榜单快照。抓榜 2 小时一轮，留 1 小时余量吃时钟抖动；
# 取太大（比如 24h）会把历史快照里的话题全倒灌进来，一次性打满风控。
LOOKBACK_H = 3.0
# 活跃时段：夜间留给 00:00 全量批，白天只做增量。深夜没人刷微博，采了也是空转。
ACTIVE_HOURS = (7, 23)

# 搜索流：**必须 real_time（实时）**，不能用 popular（热门）。
# 2026-10-27 实测踩坑：首跑用 popular，两个话题 1152 条命中**全部出窗**
# （发布时间早于当天 00:00），入库 0 条。原因是热门流按互动热度排序，热度高的
# 帖子往往是几天前的；而增量采集的窗口是 [今日 00:00, now)，只有实时流才会把
# 「刚刚发布、还没攒起互动」的本地帖顶上来 —— 而这正是热榜话题当天该抓的东西。
# （全量批 00:00 采昨天全天，同样以 real_time 为默认，见 collect_social.crawl 注释。）
SEARCH_TYPE = "real_time"
# 热门流/实时流命中少于该数时视为「没采到」，换流补搜。实测长尾话题常只回 0~2 条。
MIN_HITS = 3


def _now() -> datetime:
    return datetime.now()


def _in_active_hours(now: datetime) -> bool:
    return ACTIVE_HOURS[0] <= now.hour < ACTIVE_HOURS[1]


def latest_topics(conn, lookback_h: float = LOOKBACK_H) -> list[dict]:
    """取最近 lookback_h 小时内上榜的话题（同词聚合到最优名次）。

    返回 [{keyword, best_rank, heat, first_seen, last_seen}]，按热门程度降序。
    hot_topics 缺失/无数据 → 空列表（上层静默跳过，绝不阻断）。
    """
    since = (_now() - timedelta(hours=lookback_h)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = conn.execute(
            """SELECT keyword, MIN(rank_no) best_rank, MAX(heat) heat,
                      MIN(fetched_at) first_seen, MAX(fetched_at) last_seen
                 FROM hot_topics
                WHERE city=? AND fetched_at >= ?
                GROUP BY keyword""", (CITY, since)).fetchall()
    except Exception as e:  # noqa: BLE001
        print(f"[hot-crawl] 读榜单失败（跳过本轮）: {e}")
        return []
    out = [dict(r) for r in rows]
    out.sort(key=lambda r: ((r["best_rank"] or 999), -(r["heat"] or 0)))
    return out


def candidates(conn, lookback_h: float = LOOKBACK_H) -> tuple[list[dict], list[dict]]:
    """本轮待转采话题 → (待采, 已充分覆盖)。

    过滤：域外流量池（classify_hot_topic='out'）不采（实测这些话题拿去搜，
    正文含属地词的比例接近 0，纯烧配额）；已搜满 MAX_SEARCHES 的不采；
    8 小时内刚搜过的不采（等热度爬升）。

    去重与排序（2026-10-27 实测后补）：
      - **子串去重**：榜单常把同一事件拆成两条表述，「太原武宿国际机场开启冬航季
        航班」与「山西太原武宿国际机场开启冬航季航班」并存，搜索结果的交集极大。
        互为子串时只留更长的（信息更全），省一次配额。
      - **属地优先**：ty（太原本地）话题采到的帖属地率高，prov（省内泛话题）
        采回来大多是「山西某某事」、正文无太原信息。故 ty 排前面，把限额先给 ty
        —— 顺序决定谁进限额，不打乱 rank 视角（best_rank 仍原样保留给报告）。
    """
    topics = latest_topics(conn, lookback_h)
    if not topics:
        return [], []
    seen = hot_crawl_seen(conn, CITY)
    now = _now()
    todo, done = [], []
    for t in topics:
        kw = (t.get("keyword") or "").strip()
        if not kw:
            continue
        level = classify_hot_topic(kw)
        t["level"] = level
        if level == "out":
            continue                       # 域外流量池：调用方单独统计
        rec = seen.get(kw) or {}
        n = int(rec.get("searches") or 0)
        last = rec.get("last_searched")
        if n >= MAX_SEARCHES:
            done.append({**t, "reason": f"已采 {n} 次"})
            continue
        if last:
            try:
                gap = (now - datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
            except ValueError:
                gap = 1e9
            if gap < RESEARCH_GAP_H:
                done.append({**t, "reason": f"{gap:.1f}h 前刚采（{RESEARCH_GAP_H:g}h 内不重复）"})
                continue
        t["searches"] = n
        todo.append(t)

    # 子串去重：长话题吸收短话题（先按长度降序扫，长的一定先入选）
    todo.sort(key=lambda x: -len(x["keyword"]))
    kept: list[dict] = []
    for t in todo:
        short = t["keyword"]
        if any(short in k["keyword"] for k in kept):
            done.append({**t, "reason": f"与「{next(k['keyword'] for k in kept if short in k['keyword'])}」重复"})
            continue
        kept.append(t)
    # 属地优先，其次榜位
    kept.sort(key=lambda r: (0 if r["level"] == "ty" else 1, r["best_rank"] or 999,
                             -(r["heat"] or 0)))
    return kept, done


def _kw_stats(conn, keyword: str) -> tuple[int, int]:
    """某话题词当前落库帖数 → (总数, 属地数)。"""
    try:
        row = conn.execute(
            """SELECT COUNT(*) n, SUM(CASE WHEN is_local=1 THEN 1 ELSE 0 END) l
                 FROM posts WHERE platform='wb' AND keyword=?""", (keyword,)).fetchone()
    except Exception:  # noqa: BLE001
        return 0, 0
    return (row["n"] or 0), (row["l"] or 0)


def run(max_topics: int = MAX_PER_RUN, dry_run: bool = False, force: bool = False,
        lookback_h: float = LOOKBACK_H) -> dict:
    """本轮增量转采。返回统计 dict（供 CLI / log_run 消费）。"""
    now = _now()
    conn = get_conn()
    try:
        todo, done = candidates(conn, lookback_h)
        n_all = len(latest_topics(conn, lookback_h))
        print(f"[hot-crawl] 近 {lookback_h:g}h 榜单话题 {n_all} 个 → "
              f"待转采 {len(todo)} 个 / 已充分覆盖 {len(done)} 个")
        if not todo:
            print("[hot-crawl] 无待采话题，本轮跳过")
            return {"picked": 0, "new_posts": 0, "topics": []}

        picked = todo[:max_topics]
        if dry_run:
            for t in picked:
                print(f"  · #{t['best_rank']:<2} [{t['level']}] {t['keyword']}"
                      f"（热度 {t['heat']}，已采 {t['searches']} 次）")
            if len(todo) > len(picked):
                print(f"  …另有 {len(todo) - len(picked)} 个留到下一轮")
            return {"picked": len(picked), "new_posts": 0, "dry_run": True,
                    "topics": [t["keyword"] for t in picked]}

        if not force and not _in_active_hours(now):
            print(f"[hot-crawl] 当前 {now:%H:%M} 不在活跃时段 "
                  f"{ACTIVE_HOURS[0]}:00~{ACTIVE_HOURS[1]}:00（夜间留给全量批），跳过")
            return {"picked": 0, "new_posts": 0, "skipped": "off-hours"}

        from collect_social import crawl, ingest_platform, in_risk_cooldown
        if in_risk_cooldown("wb"):
            print("[hot-crawl] wb 风控冷却中，本轮跳过（不登记，下一轮再试）")
            return {"picked": 0, "new_posts": 0, "skipped": "cooldown"}

        # 采集互斥（与全量批共用 Chrome user-data-dir + SQLite 并写，
        # 冲突必须让路而不是硬跑）。锁被别人占 → 本轮静默跳过，2 小时后再来。
        from crawl_common import acquire_lock, release_lock
        try:
            acquire_lock("hot_crawl")
        except SystemExit as e:
            if e.code == 3:
                print("[hot-crawl] 另一采集任务在跑（锁占用），本轮跳过")
                return {"picked": 0, "new_posts": 0, "skipped": "locked"}
            raise
        try:
            return _run_crawl(conn, picked, todo, now)
        finally:
            release_lock()
    finally:
        conn.close()


def _run_crawl(conn, picked: list[dict], todo: list[dict], now: datetime) -> dict:
    """真正执行采集与台账登记（调用方已持有采集锁）。"""
    from collect_social import crawl, ingest_platform

    kws = [t["keyword"] for t in picked]
    before = {k: _kw_stats(conn, k) for k in kws}
    print(f"[hot-crawl] 投 wb 搜索 {len(kws)} 个新话题："
          + " ｜ ".join(f"#{t['best_rank']} {t['keyword']}" for t in picked))

    # **窗口必须与报告口径一致：当日 00:00 起**（2026-10-27 首测踩过）。
    # 一开始图省事用了 72h 宽窗，结果把 10-25/10-26 发布、凌晨全量批因出窗而
    # 未入库的 88 条历史帖一并灌进库 —— 已发布的 10-26 晚报数据会被事后改写，
    # 这是「统计口径不可回溯」的大忌。热榜话题帖绝大多数是当天发布的，
    # 卡当日 00:00 已经能覆盖；昨天的帖属于昨天口径，回补由「重生成当期报告」决定，
    # 不该由采集时序偷偷改。
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    win = (day0, now)
    since = day0.strftime("%Y-%m-%d")

    st: dict = {}
    rc = crawl("wb", kws, max_comments=0, weibo_search_type=SEARCH_TYPE, stats_out=st)
    ingest_platform(conn, "wb", window=win, files_since=since)

    # 命中太少 → 换另一条搜索流补搜一次（两个流的结果集差异很大：
    # 实时流给「刚发布的」，热门流给「已攒起互动的」，同一话题常常互补）。
    hit = {k: _kw_stats(conn, k)[0] - before[k][0] for k in kws}
    empty = [k for k in kws if hit[k] < MIN_HITS]
    if empty and not st.get("breaker_tripped"):
        alt = "popular" if SEARCH_TYPE == "real_time" else "real_time"
        print(f"[hot-crawl] {len(empty)} 个话题命中 <{MIN_HITS} 条，转 {alt} 流补搜："
              + " ｜ ".join(empty))
        rc2 = crawl("wb", empty, max_comments=0, weibo_search_type=alt)
        ingest_platform(conn, "wb", window=win, files_since=since)
        if rc2 != 0 and rc == 0:
            rc = rc2

    # 新采的帖 is_local 是 NULL（入库时不判定）——必须先物化属地标记，
    # 否则本模块统计的「属地 n」永远是 0，报告的属地口径也会漏掉这些帖。
    try:
        from local_flag import refresh_flags
        fl = refresh_flags(conn, only_unset=True)
        print(f"[hot-crawl] 属地标记回填：判 {fl.get('scanned', 0)} 条"
              f"（属地 {fl.get('local', 0)} / 非属地 {fl.get('nonlocal', 0)}）")
    except Exception as e:  # noqa: BLE001 —— 标记失败不该丢帖子
        print(f"[hot-crawl] 属地标记回填失败（不影响入库）: {e}")

    # 台账：只记真正执行了采集的话题（0 结果也记 —— 「采过但没帖」本身就是结论）
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    total_new = 0
    detail = []
    for t in picked:
        k = t["keyword"]
        n_after, l_after = _kw_stats(conn, k)
        n_new = max(0, n_after - before[k][0])
        l_new = max(0, l_after - before[k][1])
        total_new += n_new
        hot_crawl_mark(conn, CITY, k, t["level"], t.get("first_seen"),
                       n_new, l_new, t.get("best_rank"), searched_at=ts)
        detail.append(f"{k}:+{n_new}(属地{l_new})")
        print(f"  · {k[:28]:<30} 新增 {n_new:>3} 帖 / 属地 {l_new:>2}")

    # 本轮看到但没排进限额的，登记上榜（searches 仍为 0），供报告「未转采」口径
    rest = todo[len(picked):]
    for t in rest:
        hot_crawl_mark(conn, CITY, t["keyword"], t["level"], t.get("first_seen"),
                       0, 0, t.get("best_rank"), searched_at=None)

    log_run(conn, "hot_crawl",
            f"topics={len(picked)} new_posts={total_new} rc={rc} "
            f"empty={len(empty)} rest={len(rest)}")
    print(f"[hot-crawl] 完成：{len(picked)} 个话题 / 新增 {total_new} 帖"
          f"（rc={rc}；热门流空转 {len(empty)} 个已转实时流）")
    return {"picked": len(picked), "new_posts": total_new, "rc": rc,
            "empty": len(empty), "rest": len(rest), "topics": kws,
            "detail": detail, "stats": st}


def report(conn=None) -> None:
    """打印台账覆盖概况（运维自查用）。"""
    own = conn is None
    conn = conn or get_conn()
    try:
        rows = conn.execute(
            """SELECT level,
                      COUNT(*) n,
                      SUM(CASE WHEN searches>0 THEN 1 ELSE 0 END) searched,
                      SUM(CASE WHEN searches>0 AND posts_new=0 THEN 1 ELSE 0 END) empty,
                      SUM(CASE WHEN posts_local>0 THEN 1 ELSE 0 END) covered,
                      SUM(posts_new) posts
                 FROM hot_crawl_log WHERE city=? GROUP BY level""", (CITY,)).fetchall()
        if not rows:
            print("[hot-crawl] 台账为空（尚未跑过增量转采）")
            return
        print(f"热榜转采台账（{CITY}，累计）")
        print("  分档   话题数  已采过  采到0帖  有属地帖  累计新帖")
        for r in rows:
            print(f"  {r['level'] or '-':<6} {r['n']:>6} {r['searched'] or 0:>7} "
                  f"{r['empty'] or 0:>8} {r['covered'] or 0:>9} {r['posts'] or 0:>9}")
        never = conn.execute(
            """SELECT keyword, best_rank FROM hot_crawl_log
                WHERE city=? AND COALESCE(searches,0)=0
                ORDER BY best_rank LIMIT 12""", (CITY,)).fetchall()
        if never:
            print(f"  └ 上榜未采 {len(never)} 个（前 12）："
                  + " ｜ ".join(f"#{r['best_rank']} {r['keyword']}" for r in never))
    finally:
        if own:
            conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="热榜话题增量转采集")
    ap.add_argument("--max", type=int, default=MAX_PER_RUN, help=f"本轮最多采几个（默认 {MAX_PER_RUN}）")
    ap.add_argument("--dry-run", action="store_true", help="只列待采话题，不采集")
    ap.add_argument("--force", action="store_true", help="忽略活跃时段限制")
    ap.add_argument("--lookback", type=float, default=LOOKBACK_H, help=f"回看榜单小时数（默认 {LOOKBACK_H:g}）")
    ap.add_argument("--report", action="store_true", help="打印台账覆盖概况后退出")
    args = ap.parse_args()

    if args.report:
        report()
        return 0
    st = run(args.max, dry_run=args.dry_run, force=args.force, lookback_h=args.lookback)
    return 0 if st.get("picked") or st.get("skipped") or st.get("dry_run") else 0


if __name__ == "__main__":
    sys.exit(main())
