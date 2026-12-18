"""按台账事件 / 显式帖 ID / 低覆盖扫描补采评论（评论补齐通道的独立入口，2026-12-14；低覆盖扫描 2026-12-16）。

背景：事件画像页（event-profile）显示「入库评论」远少于平台帖面显示评论数，
根因是历史批次单帖评论上限低（50），且很多帖从未走 detail 补采。本脚本把
`collect_social.crawl_by_ids`（detail 直采，自带分片+熔断+冷却+出口守卫）暴露成
命令行，供画像事件 / 单个爆帖定向补评 / 每周兜底扫描。

安全护栏（沿用主链，不新造）：
  - 钉 TEMP/TMP 到项目 .tmp（计划任务会话 tempfile 崩的老坑）；
  - in_risk_cooldown / breaker 退避由 crawl_by_ids 内部判，脚本不绕过；
  - 预算到点只丢评论、不丢帖；
  - wb 走办公网直连（config/egress.yaml 方案 A），遇 216 由守卫封出口，不硬跳手机。

低覆盖扫描（--scan-low-coverage，每天晚报后由 run_daily.ps1 调用）：
  - 基础判据：属地帖（is_local=1）且 标称 >= --min-claim 且 入库/标称 < --max-ratio（默认 0.3）
    且 绝对缺口 >= --min-gap；发布日期落在 [近 --days 天, --min-age-days 天前] 窗口
    （捞跨日爆帖、不翻多年前旧帖，也给刚发的帖留 48h 给主链自然采集）；
  - 默认排除 dy：近 7 天 dy 309 帖标称 36 万、实抓 3085，comment_count 与可抓评论量
    不是同一口径，按该判据会被全部扫进来、白烧预算；tt 同理（无 detail 评论通道）；
  - **分层并行**（避免大帖霸占全部名额）：
      · 深挖层 = 缺口 >= --deep-gap（默认 2000）的超大帖，且必须通过「价值门槛」
        （--deep-value-gate on，默认）：有事件归属（event_posts 有记录）OR 情绪判负
        （analyses.sentiment='neg'）。目的是挡掉按缺口降序排最前、却无分析价值的营销/宣传帖
        （如标称 15 万的城市星推官帖、正面宣传号），同时兜住「已采集判负但没归组进事件」的
        真舆情帖。价值门槛每天随 event_posts / analyses 重算，不是永久标签。
        每天 --deep-slots 条（默认 3），单帖 --deep-cap（默认 5000）封顶、
        --deep-budget-min（30）分钟；层预算由条数共享；深挖过的帖
        --deep-repeat-days 天（默认 7）内不再进深挖层，让别的超大帖轮到（status='deep'）；
      · 广覆盖层 = 缺口 < --deep-gap 的帖，每天 --max-posts 条（默认 5），
        单帖 --max-per-post 封顶、--wide-budget-min（30）分钟（同理按条数共享）；不受价值门槛限制；
      · 两层预算之和 = --budget-min（总硬上限 60），各自独立、互不挤占；深挖候选不重复占广覆盖名额。
  - 连续 RISK_SKIP_ALERT_DAYS（3）天某平台只记 skipped、无任何成功补采 → 打 WARN 日志
    （0 产出的可观测性盲区）；skipped 本身不判 exhausted、不占轮转，风控到期自动恢复。
  - backfill_attempts 记每次补采前后的入库量：连续 --exhaust-after 次（默认 3）增幅
    <5%（且 <5 条）的帖标记 exhausted，不再扫；--retry-hours 内的帖记 recent，
    避免短周期内重复跑；冷却/熔断整片跳过（rc=4）记 skipped，不参与三种判据，
    也不占用深挖轮转；
  - ingest 用 files_since=今天，只吃本轮 detail 写出的 jsonl，不回灌历史旧帖。

用法：
  python scripts\\backfill_event_comments.py --event-id 156 --max-per-post 5000 --platforms wb --budget-min 25
  python scripts\\backfill_event_comments.py --post-ids wb:5363111808732431,wb:5363424462900507 --max-per-post 5000
  python scripts\\backfill_event_comments.py --scan-low-coverage --max-posts 4 --budget-min 20 --dry-run
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# tempfile 崩坑：任何会起 playwright / MediaCrawler 的会话都先把 TEMP 钉进项目内
_tmp = ROOT / ".tmp"
_tmp.mkdir(exist_ok=True)
for _k in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_k] = str(_tmp)

sys.path.insert(0, str(ROOT / "pipeline"))
sys.path.insert(0, str(ROOT))
import risk_control as rc_ctl  # noqa: E402
from crawl_common import detail_id_form  # noqa: E402
from collect_social import crawl_by_ids, ingest_platform  # noqa: E402
from db import get_conn  # noqa: E402

# 默认低覆盖扫描平台：dy 的 comment_count 口径不可信、tt 无 detail 评论通道
SCAN_PLATFORMS = "wb,xhs,bili,tieba,zhihu,ks"
# 连续多少天纯风控跳过就告警（可观测性；不影响 exhausted/轮转逻辑）
RISK_SKIP_ALERT_DAYS = 3


def ids_from_event(conn, eid: int, platforms: list[str], min_claim: int):
    """从台账事件的成员帖取补采候选：平台匹配 + 标称评论 >= min_claim。"""
    placeholders = ",".join("?" * len(platforms))
    sql = f"""
        SELECT p.id, p.platform, p.url, COALESCE(p.comment_count, 0) cc,
               (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) ncm
        FROM event_posts ep JOIN posts p ON p.id = ep.post_id
        WHERE ep.event_id = ? AND p.platform IN ({placeholders})
        ORDER BY cc DESC
    """
    rows = [dict(r) for r in conn.execute(sql, [eid, *platforms])]
    picked = [r for r in rows if r["cc"] >= min_claim]
    return picked, rows


def ensure_attempts_table(conn) -> None:
    """补采尝试台账：exhausted/recent 判据的数据源，独立于业务表。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS backfill_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            run_at TEXT NOT NULL,
            before_n INTEGER NOT NULL,
            after_n INTEGER NOT NULL,
            claimed INTEGER NOT NULL,
            status TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bf_attempts_post "
                 "ON backfill_attempts(post_id, id DESC)")
    conn.commit()


def attempt_state(conn, post_id: str, retry_hours: float, exhaust_after: int = 3) -> str:
    """ok / recent（冷却中）/ exhausted（连续 exhaust_after 次几乎无增长）。"""
    rows = conn.execute(
        "SELECT run_at, before_n, after_n FROM backfill_attempts "
        "WHERE post_id=? AND status != 'skipped' ORDER BY id DESC LIMIT ?",
        (post_id, exhaust_after)).fetchall()
    if not rows:
        return "ok"
    try:
        last = datetime.fromisoformat(rows[0]["run_at"])
        if datetime.now() - last < timedelta(hours=retry_hours):
            return "recent"
    except (ValueError, TypeError):
        pass
    if len(rows) >= exhaust_after:
        def no_gain(r) -> bool:
            return (r["after_n"] - r["before_n"]) < max(5, 0.05 * max(r["before_n"], 1))
        if all(no_gain(r) for r in rows):
            return "exhausted"
    return "ok"


def deep_recently_done(conn, post_id: str, repeat_days: float) -> bool:
    """深挖轮转：最近 repeat_days 天内进过深挖层（status='deep'）则为 True。"""
    row = conn.execute(
        "SELECT run_at FROM backfill_attempts WHERE post_id=? AND status='deep' "
        "ORDER BY id DESC LIMIT 1", (post_id,)).fetchone()
    if not row:
        return False
    try:
        return datetime.now() - datetime.fromisoformat(row["run_at"]) < timedelta(days=repeat_days)
    except (ValueError, TypeError):
        return False


def scan_candidates(conn, platforms: list[str], min_claim: int, max_ratio: float,
                    min_gap: int, days: int, max_posts: int, retry_hours: float,
                    min_age_days: int = 2, exhaust_after: int = 3, deep_gap: int = 2000,
                    deep_slots: int = 1, deep_repeat_days: float = 7,
                    deep_value_gate: bool = True):
    """返回 (deep_picked, wide_picked, stat)：按绝对缺口降序，深挖层与广覆盖层分列。

    深挖层加价值门槛（deep_value_gate）：有事件归属 OR 情绪判负。挡掉无分析价值的
    营销/宣传帖；广覆盖层不受此限制。
    """
    placeholders = ",".join("?" * len(platforms))
    sql = f"""
        SELECT p.id, p.platform, p.url, COALESCE(p.comment_count, 0) cc,
               (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) ncm,
               EXISTS(SELECT 1 FROM event_posts ep WHERE ep.post_id=p.id) in_event,
               (SELECT a.sentiment FROM analyses a WHERE a.post_id=p.id LIMIT 1) senti
        FROM posts p
        WHERE p.is_local=1 AND p.platform IN ({placeholders}) AND COALESCE(p.comment_count, 0) >= ?
    """
    params: list = [*platforms, min_claim]
    if days > 0:
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        sql += " AND replace(p.published_at,'T',' ') >= ?"
        params.append(since)
    if min_age_days > 0:
        # 发布满 min_age_days 天才纳入：给主链 detail 采集留窗口，刚发的帖不算「低覆盖」
        until = (datetime.now() - timedelta(days=min_age_days)).strftime("%Y-%m-%d %H:%M:%S")
        sql += " AND replace(p.published_at,'T',' ') <= ?"
        params.append(until)
    rows = [dict(r) for r in conn.execute(sql, params)]
    rows = [r for r in rows
            if r["ncm"] < max_ratio * r["cc"] and r["cc"] - r["ncm"] >= min_gap]
    rows.sort(key=lambda r: r["cc"] - r["ncm"], reverse=True)

    deep_picked, wide_picked = [], []
    skip_recent, skip_exhausted, skip_deep_repeat, skip_deep_novalue = 0, 0, 0, 0
    for r in rows:
        st = attempt_state(conn, r["id"], retry_hours, exhaust_after)
        if st == "recent":
            skip_recent += 1
            continue
        if st == "exhausted":
            skip_exhausted += 1
            continue
        gap = r["cc"] - r["ncm"]
        if gap >= deep_gap:
            # 价值门槛：有事件归属 OR 情绪判负，才值得花深挖预算
            if deep_value_gate and not (r["in_event"] or r["senti"] == "neg"):
                skip_deep_novalue += 1
                continue
            if len(deep_picked) < deep_slots:
                if deep_recently_done(conn, r["id"], deep_repeat_days):
                    skip_deep_repeat += 1
                    continue
                deep_picked.append(r)
        elif gap < deep_gap and len(wide_picked) < max_posts:
            wide_picked.append(r)
        if len(deep_picked) >= deep_slots and len(wide_picked) >= max_posts:
            break
    stat = {"命中": len(rows), "recent跳过": skip_recent, "exhausted跳过": skip_exhausted,
            "深挖轮转跳过": skip_deep_repeat, "深挖无价值跳过": skip_deep_novalue}
    return deep_picked, wide_picked, stat


def comment_count(conn, post_id: str) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM comments WHERE post_id=?",
                            (post_id,)).fetchone()[0])


def consecutive_skip_days(conn, platform: str, today: datetime, status: str = "skipped") -> int:
    """统计某平台截至今天连续多少天（含今天）只记了 skipped、没有任何成功补采。

    用于「连续 N 天因风控没跑成」告警：skipped 本身不影响 exhausted/轮转（正确行为），
    但连续多天 0 产出是可观测性盲区，需要打日志让人知道。按自然日去重。
    """
    rows = conn.execute(
        "SELECT substr(run_at,1,10) d, status FROM backfill_attempts "
        "WHERE platform=? AND run_at >= ? ORDER BY run_at DESC",
        (platform, (today - timedelta(days=60)).isoformat(timespec="seconds"))).fetchall()
    by_day: dict[str, set] = {}
    for r in rows:
        by_day.setdefault(r["d"], set()).add(r["status"])
    streak = 0
    cur = today.date()
    while True:
        statuses = by_day.get(cur.isoformat())
        # 当天有 skipped 且没有任何成功记录（deep/ok）→ 算一天「纯风控跳过」
        if not statuses or status not in statuses or (statuses - {status}):
            break
        streak += 1
        cur -= timedelta(days=1)
    return streak


def record_attempts(conn, rows, before: dict[str, int], claimed: int, status: str) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    conn.executemany(
        "INSERT INTO backfill_attempts(post_id,platform,run_at,before_n,after_n,claimed,status) "
        "VALUES(?,?,?,?,?,?,?)",
        [(r["pid"], r["pf"], now, before.get(r["pid"], 0),
          comment_count(conn, r["pid"]), claimed, status) for r in rows])
    conn.commit()


def main() -> int:
    ap = argparse.ArgumentParser(description="按事件/帖 ID/低覆盖扫描补采评论")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--event-id", type=int, help="台账事件 id（取事件成员帖）")
    g.add_argument("--post-ids", help="显式帖 ID，逗号分隔（posts.id 形态，如 wb:xxx）")
    g.add_argument("--scan-low-coverage", action="store_true",
                   help="扫描标称>=min-claim 且 入库/标称<max-ratio 的历史帖（周补用）")
    ap.add_argument("--platforms", default=None, help="只补这些平台（逗号分隔）；扫描模式默认 wb,xhs,bili,tieba,zhihu,ks")
    ap.add_argument("--max-per-post", type=int, default=None,
                    help="单帖评论上限；默认取 risk.yaml comments.tiers.ceiling")
    ap.add_argument("--min-claim", type=int, default=50,
                    help="标称评论 >= 该值（默认 50）")
    ap.add_argument("--max-ratio", type=float, default=0.3,
                    help="扫描模式：入库/标称 < 该值（默认 0.3，只捞基本没补过的）")
    ap.add_argument("--min-gap", type=int, default=50,
                    help="扫描模式：绝对缺口 >= 该值（默认 50）")
    ap.add_argument("--days", type=int, default=90,
                    help="扫描模式：只看近 N 天发布的帖（默认 90；0=不限，但会捞到多年前的旧帖）")
    ap.add_argument("--min-age-days", type=float, default=2,
                    help="扫描模式：只补发布满 N 天的帖（默认 2；给主链 detail 留采集窗口）")
    ap.add_argument("--max-posts", type=int, default=5,
                    help="扫描模式：广覆盖层每天补几帖（默认 5）")
    ap.add_argument("--retry-hours", type=float, default=6,
                    help="扫描模式：多少小时内不重复补同一帖（默认 6）")
    ap.add_argument("--exhaust-after", type=int, default=3,
                    help="扫描模式：连续几次无增长判 exhausted 不再扫（默认 3）")
    ap.add_argument("--deep-gap", type=int, default=2000,
                    help="扫描模式：缺口>=该值进深挖层（默认 2000）")
    ap.add_argument("--deep-slots", type=int, default=3,
                    help="扫描模式：深挖层每天补几帖（默认 3）")
    ap.add_argument("--deep-cap", type=int, default=5000,
                    help="扫描模式：深挖层单帖评论上限（默认 5000）")
    ap.add_argument("--deep-repeat-days", type=float, default=7,
                    help="扫描模式：深挖过的帖几天内不再深挖（默认 7，轮转让位）")
    ap.add_argument("--deep-value-gate", choices=["on", "off"], default="on",
                    help="扫描模式：深挖层价值门槛 有事件归属 OR 负面情绪（默认 on；off=放宽到所有大帖）")
    ap.add_argument("--deep-budget-min", type=float, default=30,
                    help="扫描模式：深挖层预算分钟（默认 30）")
    ap.add_argument("--wide-budget-min", type=float, default=30,
                    help="扫描模式：广覆盖层预算分钟（默认 30）")
    ap.add_argument("--budget-min", type=float, default=60,
                    help="两阶段总预算硬上限分钟（默认 60；= deep + wide）")
    ap.add_argument("--window-start", default=None, help="入库窗口起点（显式模式用）")
    ap.add_argument("--window-end", default=None, help="入库窗口终点（显式模式用）")
    ap.add_argument("--dry-run", action="store_true", help="只看候选，不真跑")
    args = ap.parse_args()

    scan = args.scan_low_coverage
    # 扫描模式固定排除 dy/tt；显式 --platforms 只作为「再收窄」，不能把 dy 放进来
    if scan:
        allowed = SCAN_PLATFORMS.split(",")
        platforms = [p.strip() for p in (args.platforms or SCAN_PLATFORMS).split(",")
                     if p.strip() and p.strip() in allowed]
        if not platforms:
            if args.platforms:
                raise SystemExit("[backfill] 扫描模式不支持 dy/tt（帖面评论数口径不可信 / 无 detail 通道）")
            platforms = allowed
    else:
        platforms = [p.strip() for p in (args.platforms or "wb").split(",") if p.strip()]
    ceiling = int((rc_ctl.section("comments").get("tiers") or {}).get("ceiling", 5000) or 5000)
    cap = args.max_per_post if args.max_per_post is not None else ceiling
    cap = min(cap, ceiling)
    print(f"[backfill] 单帖上限 {cap}（ceiling {ceiling}）｜平台 {platforms}｜预算 {args.budget_min:g}min")

    conn = get_conn()
    try:
        window = None
        if args.window_start and args.window_end:
            window = (args.window_start, args.window_end)

        deep_bp: dict[str, list[dict]] = {}
        wide_bp: dict[str, list[dict]] = {}
        today = datetime.now().strftime("%Y-%m-%d")

        def add_to(bucket: dict, r: dict) -> None:
            form = detail_id_form(r["platform"], r["id"], r["url"])
            if form:
                bucket.setdefault(r["platform"], []).append(
                    {"pid": r["id"], "pf": r["platform"], "form": form, "claimed": r["cc"]})

        if scan:
            ensure_attempts_table(conn)
            deep_picked, wide_picked, stat = scan_candidates(
                conn, platforms, args.min_claim, args.max_ratio, args.min_gap,
                args.days, args.max_posts, args.retry_hours, args.min_age_days,
                args.exhaust_after, args.deep_gap, args.deep_slots, args.deep_repeat_days,
                args.deep_value_gate == "on")
            print(f"[backfill] 扫描判据：属地帖 + 标称>={args.min_claim} + 覆盖<{args.max_ratio:.0%} "
                  f"+ 缺口>={args.min_gap} + 发布满{args.min_age_days:g}天/近{args.days}天"
                  f"｜exhaust={args.exhaust_after}次｜深挖缺口>={args.deep_gap}/{args.deep_repeat_days:g}天轮转"
                  f"｜价值门槛={'有事件或负面' if args.deep_value_gate=='on' else '关闭'}")
            print(f"[backfill] 命中 {stat['命中']} 帖｜recent 跳 {stat['recent跳过']}"
                  f"｜exhausted 跳 {stat['exhausted跳过']}｜深挖轮转跳 {stat['深挖轮转跳过']}"
                  f"｜深挖无价值跳 {stat['深挖无价值跳过']}")
            print(f"[backfill] 深挖层 {len(deep_picked)} 帖：")
            for r in deep_picked:
                print(f"  · {r['platform']:5s} 标称 {r['cc']:5d} 库内 {r['ncm']:4d} "
                      f"缺口 {r['cc']-r['ncm']:5d}  {r['id']}")
                add_to(deep_bp, r)
            print(f"[backfill] 广覆盖层 {len(wide_picked)} 帖：")
            for r in wide_picked:
                print(f"  · {r['platform']:5s} 标称 {r['cc']:5d} 库内 {r['ncm']:4d} "
                      f"缺口 {r['cc']-r['ncm']:5d}  {r['id']}")
                add_to(wide_bp, r)
            layers = [
                ("深挖", deep_bp, min(args.deep_cap, ceiling), args.deep_budget_min, "deep"),
                ("广覆盖", wide_bp, cap, args.wide_budget_min, "ok"),
            ]
        else:
            if args.event_id:
                picked, rows = ids_from_event(conn, args.event_id, platforms, args.min_claim)
                print(f"[backfill] 事件 #{args.event_id} 成员 {len(rows)} 帖，"
                      f"标称评论>={args.min_claim} 的 {len(picked)} 帖入选")
                for r in picked:
                    print(f"  · {r['platform']:5s} 标称 {r['cc']:5d} 库内 {r['ncm']:4d}  {r['id']}")
                    add_to(wide_bp, r)
            else:
                for raw in [x.strip() for x in args.post_ids.split(",") if x.strip()]:
                    pid, platform = raw, raw.split(":", 1)[0]
                    row = conn.execute(
                        "SELECT id, platform, url FROM posts WHERE id=?", (pid,)).fetchone()
                    form = detail_id_form(row[1], row[0], row[2]) if row else detail_id_form(platform, raw, "")
                    if form:
                        wide_bp.setdefault(platform, []).append(
                            {"pid": pid, "pf": platform, "form": form, "claimed": 0})
                    else:
                        print(f"[backfill] 跳过（无法构造 detail 入参）：{raw}")
            layers = [("定向", wide_bp, cap, args.budget_min, "ok")]

        total = sum(len(v) for _, bp, _, _, _ in layers for v in bp.values())
        print(f"[backfill] 待补 {total} 帖" + ("（dry-run，不真跑）" if args.dry_run else ""))
        if args.dry_run or not total:
            return 0

        started = time.monotonic()
        global_budget_sec = args.budget_min * 60
        # 每层 (层名, 平台→帖, 单帖上限, 层预算min, 成功status)
        for layer_name, by_platform, layer_cap, layer_budget_min, ok_status in layers:
            layer_total = sum(len(v) for v in by_platform.values())
            if not layer_total:
                continue
            layer_started = time.monotonic()
            layer_budget_sec = layer_budget_min * 60
            print(f"\n[backfill] ===== {layer_name}层 {layer_total} 帖｜单帖上限 {layer_cap}"
                  f"｜预算 {layer_budget_min:g}min =====")
            for pf, items in by_platform.items():
                if time.monotonic() - started >= global_budget_sec:
                    print(f"[backfill] 总预算 {args.budget_min:g}min 到点，剩余层/平台跳过（只丢评论不丢帖）")
                    break
                if time.monotonic() - layer_started >= layer_budget_sec:
                    print(f"[backfill] {layer_name}层预算 {layer_budget_min:g}min 到点，本层剩余平台跳过")
                    break
                print(f"\n[backfill] === {pf} detail 直采 {len(items)} 帖 ===")
                before = {r["pid"]: comment_count(conn, r["pid"]) for r in items}
                st: dict = {}
                # 预算取「本层剩余」与「全局剩余」的较小值：层预算互不挤占，总预算是硬顶。
                left_min = max(0.5, min(
                    (layer_budget_sec - (time.monotonic() - layer_started)) / 60,
                    (global_budget_sec - (time.monotonic() - started)) / 60,
                ))
                rc = crawl_by_ids(pf, [r["form"] for r in items], max_comments=layer_cap,
                                  stats_out=st, budget_min=left_min, sub_comments=True)
                if scan:
                    # 只吃今天写出的 jsonl：不回灌历史帖、也不让窗口过滤掉老帖的评论
                    np_, nc_ = ingest_platform(conn, pf, files_since=today)
                    # rc=4（冷却/熔断整片跳过）记 skipped：不参与 exhausted，也不占用深挖轮转
                    rec_status = "skipped" if rc == 4 else ok_status
                    record_attempts(conn, items, before, layer_cap, rec_status)
                    # 连续 N 天纯风控跳过 → 告警（0 产出的可观测性盲区；不改动自动恢复逻辑）
                    if rc == 4:
                        streak = consecutive_skip_days(conn, pf, datetime.now())
                        if streak >= RISK_SKIP_ALERT_DAYS:
                            print(f"[backfill][WARN] {pf} 补采连续 {streak} 天因风控整片跳过"
                                  f"（0 产出）。风控到期会自动恢复，帖不会被判 exhausted；"
                                  f"若持续请检查 {pf} 登录态/冷却文件。")
                else:
                    np_, nc_ = ingest_platform(conn, pf, window=window)
                delta = sum(comment_count(conn, r["pid"]) - before[r["pid"]] for r in items)
                print(f"[backfill] {pf} 结果：本批帖评论 {sum(before.values())} → "
                      f"{sum(before.values()) + delta}（净增 {delta}）｜新增帖 {np_} / "
                      f"入库评论 {nc_}｜统计 {st}")
    finally:
        conn.close()
    print(f"\n[backfill] 完成 {datetime.now():%H:%M:%S}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
