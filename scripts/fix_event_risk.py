# -*- coding: utf-8 -*-
"""修正 events.risk 里的非枚举脏值（2026-12-11）。

库里有 0.1 / 0.2 / 0.75 / 未知 这类值——来源是 analyses.risk 的 0.0-1.0 分数
被 events.py 直接当等级写进 events.risk。杀伤在于：_cool_days() 查不到就静默退回
默认 3 天观察期，_absorb 的「风险取更高」也永远把它排最低。

本脚本按 event_lifecycle.norm_risk 的同一把尺子归一，并把原值记进 event_override
留痕（field='risk_raw'），不丢证据。

用法：
  python scripts/fix_event_risk.py            # dry-run，只打印
  python scripts/fix_event_risk.py --apply    # 落库
"""
import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

from pipeline.event_lifecycle import COOL_DAYS, COOL_DAYS_BY_RISK, RISK_RANK, norm_risk  # noqa: E402

VALID = tuple(RISK_RANK)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=str(ROOT / "data" / "sentiment.db"))
    a = ap.parse_args()

    conn = sqlite3.connect(a.db, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, name, risk, status, posts_total, last_day FROM events "
        "WHERE risk IS NULL OR risk NOT IN (?,?,?)", VALID).fetchall()

    print(f"非枚举 risk 的事件：{len(rows)} 条")
    changed, total_days_delta = 0, 0
    for r in rows:
        old = str(r["risk"] or "")
        new = norm_risk(old)
        old_days = COOL_DAYS_BY_RISK.get(old.strip(), COOL_DAYS)
        new_days = COOL_DAYS_BY_RISK.get(new, COOL_DAYS)
        total_days_delta += new_days - old_days
        changed += 1
        print(f"  {r['id']:>4} {r['name'][:24]:<26} {old!r:>8} → {new}  "
              f"观察期 {old_days}d → {new_days}d  帖 {r['posts_total']}  {r['status']}")

    if not changed:
        print("无需修正。")
        return 0
    print(f"\n合计 {changed} 条，观察期净变化 {total_days_delta:+d} 天")
    print("注意：risk 参与台账排序与观察期判定，改完需要重跑 patch_ledger.py 让 reports.json 跟上。")
    if not a.apply:
        print("[dry-run] 加 --apply 落库")
        return 0

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in rows:
        old = str(r["risk"] or "")
        new = norm_risk(old)
        conn.execute("UPDATE events SET risk=?, updated_at=? WHERE id=?", (new, now, r["id"]))
        conn.execute(
            "INSERT OR REPLACE INTO event_override(event_id, field, value, note, decided_at, orig) "
            "VALUES (?,?,?,?,?,?)",
            (r["id"], "risk_raw", new, f"risk 归一：{old or '(空)'} → {new}", now, old))
    conn.commit()
    print(f"已修正 {changed} 条，原值记入 event_override.field='risk_raw'")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())