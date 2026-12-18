# coding=utf-8
"""热点判定对照表（2026-12-16）：改阈值前后，谁进谁出、为什么。

用法：
    python scripts/report_hot.py                 # 全库对照（按帖数降序）
    python scripts/report_hot.py --day 2026-12-16  # 只看某天台账
    python scripts/report_hot.py --diff          # 只列与旧专报门槛判定不一致的
    python scripts/report_hot.py --dist          # 看阈值分布（定阈值时用）

只读，不改库、不落盘。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline")]

import event_hot as hot  # noqa: E402


def _old_gate(posts, heat_peak, risk, sentiment) -> bool:
    """旧口径（event_bridge.candidates 里那一行），仅用于对照。"""
    neg = any(w in (sentiment or "") for w in
              ("负面", "偏负", "不满", "质疑", "担忧", "争议", "维权", "吐槽", "愤怒", "焦虑"))
    pos = any(w in (sentiment or "") for w in
              ("正面", "积极", "自豪", "温馨", "喜爱", "祝贺", "振奋"))
    return ((risk or "").strip() == "高"
            or (neg and int(posts or 0) >= 40)
            or (int(heat_peak or 0) >= 50000 and not pos))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default="", help="只列该日台账事件")
    ap.add_argument("--diff", action="store_true", help="只列新旧判定不一致的")
    ap.add_argument("--dist", action="store_true", help="打印阈值分布")
    ap.add_argument("--limit", type=int, default=60)
    a = ap.parse_args()

    import sqlite3
    db = ROOT / "data" / "sentiment.db"
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        """SELECT id, name, posts_total, heat_peak, heat_total, risk, sentiment,
                  status, first_day, last_day
             FROM events WHERE COALESCE(scope,-1) <> 0 AND posts_total > 0
          """).fetchall()
    if a.day:
        import event_lifecycle as el
        ids = {int(x["eid"]) for x in el.ledger(conn, a.day[:10])}
        rows = [r for r in rows if r["id"] in ids]

    if a.dist:
        def pct(vals, ps):
            vals = sorted(vals)
            n = len(vals)
            return [vals[min(n - 1, int(n * p))] for p in ps]
        print(f"样本 {len(rows)} 条（太原属地、有帖）")
        for col in ("posts_total", "heat_peak", "heat_total"):
            v = [int(r[col] or 0) for r in rows]
            p50, p75, p90, p95 = pct(v, [.5, .75, .9, .95])
            print(f"  {col:12} P50={p50:<7} P75={p75:<7} P90={p90:<8} P95={p95:<8} max={max(v)}")
        print()
        for name, fn in (("命中", hot.is_hot),):
            n = sum(1 for r in rows if fn(r["posts_total"], r["heat_total"]))
            print(f"  {name}: {n}/{len(rows)} = {100*n/max(len(rows),1):.1f}%")
        return 0

    recs = []
    for r in rows:
        lv = hot.level(r["posts_total"], r["heat_total"], r["risk"])
        old = _old_gate(r["posts_total"], r["heat_peak"], r["risk"], r["sentiment"])
        new = lv in (hot.HOT, hot.MUST)
        recs.append((r, lv, old, new))
    if a.diff:
        recs = [x for x in recs if x[2] != x[3]]

    recs.sort(key=lambda x: -int(x[0]["posts_total"]))
    print(f"{'eid':>6} {'帖数':>5} {'总热':>8} {'峰值':>9} {'风险':4} {'新判定':6} {'旧判定':6} 事件")
    print("-" * 104)
    for r, lv, old, new in recs[:a.limit]:
        mark = {"hot": "热点", "must": "必出", "cold": "冷点"}[lv]
        flag = "" if old == new else ("  ← 新增" if new else "  ← 移出")
        print(f"{r['id']:>6} {int(r['posts_total']):>5} {int(r['heat_total'] or 0):>8} "
              f"{int(r['heat_peak'] or 0):>9} {str(r['risk'] or '-'):4} "
              f"{mark:6} {'出' if old else '-':6} {str(r['name'] or '')[:26]}{flag}")
    n_hot = sum(1 for _, lv, _, _ in recs if lv == hot.HOT)
    n_must = sum(1 for _, lv, _, _ in recs if lv == hot.MUST)
    print("-" * 104)
    print(f"共 {len(recs)} 条：热点 {n_hot} / 必出(高风险低热) {n_must} / 冷点 {len(recs)-n_hot-n_must}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
