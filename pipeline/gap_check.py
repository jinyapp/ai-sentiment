# -*- coding: utf-8 -*-
"""日缺口探测（2026-12-08）：给「开机自检补偿」用，也可手工查。

背景：12-05、12-06 机器被关机，两天的 events 归组与日报全部没跑，台账与
reports 目录永久留洞。health_check 只能在事后发告警，人不在就没人补。

判据（逐日）：
  posts        当日入库帖数
  event_days   当日事件台账行数（0 = 归组没跑过，或当日确实无事件）
  report       当日终版日报文件是否存在
  gap          需要补跑的动作：events / report / both / none

「当日无事件」与「归组没跑」在 event_days 上都表现为 0，用 posts 兜底：
当日帖数 ≥ MIN_POSTS_FOR_EVENTS 却 0 条事件 → 视为归组缺失。

用法：
  python pipeline/gap_check.py --days 4
  python pipeline/gap_check.py --days 4 --json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "pipeline") not in sys.path:
    sys.path.insert(0, str(ROOT / "pipeline"))

from db import get_conn  # noqa: E402

MIN_POSTS_FOR_EVENTS = 80   # 低于此帖数的一天，归组 0 条大概率是真的没事件
REPORT_DIR = ROOT / "reports"


def check_day(conn, day: str) -> dict:
    n_posts = conn.execute(
        "SELECT COUNT(*) FROM posts WHERE published_at >= ? AND published_at < ?",
        (f"{day} 00:00:00", f"{day} 23:59:59"),
    ).fetchone()[0]
    n_evd = conn.execute(
        "SELECT COUNT(*) FROM event_days WHERE day = ?", (day,)
    ).fetchone()[0]
    report = REPORT_DIR / f"{day}-舆情日报.md"
    has_report = report.exists()
    need_events = n_evd == 0 and n_posts >= MIN_POSTS_FOR_EVENTS
    need_report = (not has_report) and n_posts > 0
    if need_events and need_report:
        gap = "both"
    elif need_events:
        gap = "events"
    elif need_report:
        gap = "report"
    else:
        gap = "none"
    return {
        "day": day,
        "posts": n_posts,
        "event_days": n_evd,
        "report": has_report,
        "gap": gap,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="逐日缺口探测（帖数/事件台账/日报）")
    ap.add_argument("--days", type=int, default=4, help="回溯自然日数（不含今天）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 数组")
    args = ap.parse_args()

    today = datetime.now().date()
    days = [(today - timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(args.days, 0, -1)]
    conn = get_conn()
    try:
        rows = [check_day(conn, d) for d in days]
    finally:
        conn.close()

    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        print(f"{'日期':<12}{'帖数':>7}{'事件':>6}{'日报':>6}   缺口")
        for r in rows:
            print(f"{r['day']:<12}{r['posts']:>7}{r['event_days']:>6}"
                  f"{'有' if r['report'] else '无':>6}   {r['gap']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())