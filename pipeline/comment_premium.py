"""晚报前「重点帖」评论定向补采（2026-11-09 P2-4）。

为什么需要它（时滞问题）：
评论补齐批挂在采集批上（00:00 全量 / 18:00 增量），而晚报 20:30 生成——当天 18:00 之后
发布的帖子，评论要等次日 01:00 才补，晚报里必然显示「评论 0」。实测 11-07 晚报报头写
「窗口内相关评论 16 条」，同一窗口次日重算 322 条（差 20 倍）——报告是快照，不会重算。

本步只做一件事：把**本期窗口内、已判为高风险或高互动**的帖（评论区是次生舆情主战场）
在出报前定向补一轮评论：
  - 判定：analyses.risk ≥ comments.premium_risk_min（默认 0.6）
          或 互动（赞+评+转）≥ comments.premium_heat_min（默认 1000）；
  - 上限：comments.premium_max_comments_per_post（默认 50）——**天花板，不是目标**：
          翻页以 has_more/max_id 判尾，帖上不足 50 条就自然抓全；
  - 只取「平台侧评论数 ≥ 1」的帖（0 评论帖没有可抓的内容，白烧配额）；
  - 只打 detail 端点、带熔断 + 时刻预算，失败只丢评论，绝不阻断晚报。

用法：python pipeline/comment_premium.py --window-start "2026-11-09 20:00:00" \
          --window-end "2026-11-10 20:00:00" --budget-min 10
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import risk_control as rc_ctl  # noqa: E402
from comment_backfill import run as run_backfill  # noqa: E402
from crawl_common import acquire_lock, is_shudi_text, release_lock  # noqa: E402
from db import get_conn, log_run  # noqa: E402


def select_premium(conn, ws: str, we: str, limit: int | None = None) -> list[dict]:
    """窗口内「重点帖」候选：属地判定命中 + 平台侧评论≥1 + (风险≥阈值 或 互动≥阈值)。

    属地判定用 is_shudi_text（与晚报 ty_posts 同一口径），不读 posts.is_local——
    后者是批次物化的，窗口内新帖可能还没标记（NULL），混用会和报告对不上。
    """
    cfg = rc_ctl.section("comments")
    risk_min = float(cfg.get("premium_risk_min", 0.6))
    heat_min = int(cfg.get("premium_heat_min", 1000))
    rows = conn.execute(
        """SELECT p.id, p.platform, p.content,
                  COALESCE(p.comment_count, 0) AS cc,
                  COALESCE(p.liked_count, 0) + COALESCE(p.comment_count, 0)
                    + COALESCE(p.share_count, 0) AS hot,
                  COALESCE(a.risk, 0) AS risk
             FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
            WHERE p.published_at >= ? AND p.published_at < ?
              AND COALESCE(p.comment_count, 0) >= 1
            ORDER BY hot DESC""", (ws, we)).fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        if not is_shudi_text(d.get("content") or ""):
            continue
        if (d["risk"] or 0) < risk_min and (d["hot"] or 0) < heat_min:
            continue
        out.append(d)
    return out[:limit] if limit else out


def main() -> int:
    ap = argparse.ArgumentParser(description="晚报前重点帖评论定向补采")
    ap.add_argument("--window-start", required=True, help="窗口起点（发布时间，含）")
    ap.add_argument("--window-end", required=True, help="窗口终点（发布时间，不含）")
    ap.add_argument("--budget-min", type=float, default=10.0, help="本步墙钟预算（分钟）")
    ap.add_argument("--limit", type=int, default=None,
                    help="最多补多少帖（默认由 premium_top_per_platform 分平台限流）")
    ap.add_argument("--dry-run", action="store_true", help="只打印候选，不抓取")
    ap.add_argument("--skip-if-done-today", action="store_true",
                    help="今天已有 comment_premium 记录就跳过（2026-12-10 合并进评论批后，"
                         "本步降级为兜底，避免同一天采两遍）")
    args = ap.parse_args()

    conn = get_conn()
    try:
        # 兜底语义：评论批内联补采过了就不再采第二遍（2026-12-10 合并改造）
        if args.skip_if_done_today:
            done = conn.execute(
                "SELECT ts FROM run_log WHERE kind='comment_premium' "
                "AND substr(ts,1,10)=date('now','localtime') "
                "ORDER BY ts DESC LIMIT 1").fetchone()
            if done:
                print(f"[cm-prem] 今日已由评论批内联补采（{done[0]}），本次兜底跳过")
                return 0
        cand = select_premium(conn, args.window_start, args.window_end, args.limit)
        print(f"[cm-prem] 窗口 {args.window_start} ~ {args.window_end}："
              f"重点帖 {len(cand)} 条")
        if not cand:
            return 0
        by_pf: dict[str, int] = {}
        for d in cand:
            by_pf[d["platform"]] = by_pf.get(d["platform"], 0) + 1
        print(f"[cm-prem] 按平台：{by_pf}")
        if args.dry_run:
            for d in cand[:20]:
                print(f"  · {d['id']} 风险 {d['risk']} / 热度 {d['hot']} / "
                      f"平台评论 {d['cc']}")
            return 0
        platforms = [p for p in by_pf if p != "tt"]
        if not platforms:
            print("[cm-prem] 候选全在 tt（不支持 detail 直采），跳过")
            return 0
        # 2026-12-10：本步原先不拿 .crawl.lock，20:30 会与仍在跑的评论分层批
        # （19:00 起、12-09 跑到 21:12）在同一个 Chrome / SQLite 上裸奔并发。
        # 合并进评论批后仍在批尾调用，正常时锁早已释放；这里加锁是为了兜住
        # 「批还没跑完」的异常情况——拿不到就退出码 3，由上层当跳过处理。
        acquire_lock("comment_premium")
        try:
            stats = run_backfill(conn, [d["id"] for d in cand], platforms,
                                 window=(args.window_start, args.window_end),
                                 budget_min=args.budget_min, premium_only=True) or {}
        finally:
            release_lock()
        new_cm = sum(int(s.get("new_comments", 0) or 0) for s in stats.values())
        detail = (f"window={args.window_start}~{args.window_end} posts={len(cand)} "
                  f"new_comments={new_cm} " + ",".join(
                      f"{pf}=ids{s.get('premium_ids', 0)}/nc{s.get('new_comments', 0)}"
                      f"{'(breaker)' if s.get('breaker_tripped') else ''}"
                      f"{'(budget)' if s.get('budget_hit') else ''}"
                      for pf, s in stats.items()))
        log_run(conn, "comment_premium", detail)
        conn.commit()
        print(f"[cm-prem] 完成：新增评论 {new_cm} 条")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
