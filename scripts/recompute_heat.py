# -*- coding: utf-8 -*-
"""按指纹去重口径重算事件热度（2026-12-11）。

只动三个数：events.heat_total、events.heat_peak、event_days 的 day_heat/cum_heat。
不碰 status、owner、first_seen、posts_total——帖数保持事实值（含转载），
改的是「热度」这一个口径。

为什么单独写脚本而不直接跑 event_lifecycle._recompute：_recompute 会顺带重算
status/owner/place，那是另一个量级的行为变更，不该混在热度口径切换里。

用法：
  python scripts/recompute_heat.py            # dry-run，打印变化最大的 15 个
  python scripts/recompute_heat.py --apply
"""
import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

from pipeline.event_lifecycle import dedup_heat  # noqa: E402

DB = ROOT / "data" / "sentiment.db"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()

    conn = sqlite3.connect(str(DB), timeout=60)
    conn.row_factory = sqlite3.Row
    evs = conn.execute("SELECT id, name, heat_total, heat_peak FROM events").fetchall()

    changes = []
    new_days: dict[int, list[tuple[str, int, int]]] = {}
    for ev in evs:
        rows = conn.execute(
            """SELECT ep.day d, p.published_at, p.liked_count, p.comment_count,
                      p.share_count, p.content_hash
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id = ?""", (ev["id"],)).fetchall()
        if not rows:
            continue
        by_day: dict[str, list] = {}
        for r in rows:
            d = (r["d"] or str(r["published_at"] or ""))[:10]
            by_day.setdefault(d, []).append(r)
        days = sorted(by_day)
        cum, cum_days = 0, []
        for d in days:
            h = dedup_heat(by_day[d])
            cum += h
            cum_days.append((d, h, cum))
        new_total = cum
        new_peak = max(h for _, h, _ in cum_days)
        old_total = ev["heat_total"] or 0
        if (new_total, new_peak) != (old_total, ev["heat_peak"] or 0):
            changes.append((ev["id"], ev["name"], old_total, new_total, ev["heat_peak"] or 0, new_peak))
            new_days[ev["id"]] = cum_days

    changes.sort(key=lambda x: (x[2] - x[3]), reverse=True)
    print(f"热度会变的事件：{len(changes)} / {len(evs)}")
    print(f"{'事件':>5}  {'名称':<26} {'旧热':>9} {'新热':>9} {'缩水':>6}")
    for eid, name, ot, nt, opk, npk in changes[:a.top]:
        pct = (1 - nt / ot) * 100 if ot else 0
        print(f"{eid:>5}  {name[:26]:<26} {ot:>9} {nt:>9} {pct:>5.1f}%")

    if not a.apply:
        print("\n[dry-run] 加 --apply 落库（只改 heat_total/heat_peak/event_days 热度列）")
        return 0

    for eid, _, _, nt, _, npk in changes:
        conn.execute("UPDATE events SET heat_total=?, heat_peak=? WHERE id=?", (nt, npk, eid))
        for d, h, cum in new_days[eid]:
            conn.execute(
                "UPDATE event_days SET day_heat=?, cum_heat=? WHERE event_id=? AND day=?",
                (h, cum, eid, d))
    conn.commit()
    print(f"\n已重算 {len(changes)} 个事件的热度")
    print("注意：reports.json / 大屏仍是旧热度，需要重跑 patch_ledger.py 才会同步。")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())