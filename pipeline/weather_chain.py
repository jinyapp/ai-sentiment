# -*- coding: utf-8 -*-
"""天气身份键的「过程链」归位（2026-12-09，第二阶段准备件）。

问题：热点事件的 ev_key 直接用事件首日拼 `台站|灾种|起日`，同一场天气被拆成两条
事件时两边首日不同，键就不同，ev_key 永远促不成合并，只能防错并。

做法：对已建键的天气事件，按「同台站 + 同灾种」分组，按首日串成过程链（相邻间隔
≤GAP_DAYS，单条链跨度 ≤SPAN_DAYS，与公告台账同一套口径），把链首日写回键。
只改键的第三段，不动任何事件归属——仍是「只写不判」。

链规则与 pipeline/bulletin.py 的 GAP_DAYS / SPAN_DAYS 保持一致；不合并事件本身，
合并判定留给第二阶段。
"""
from __future__ import annotations

import sys
from datetime import date

GAP_DAYS = 2      # 相邻两次预警间隔 ≤2 天算同一次过程
SPAN_DAYS = 4     # 单条过程跨度上限


def _split(key: str) -> tuple[str, str, str] | None:
    parts = (key or "").split("|")
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def _d(s) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except (ValueError, TypeError):
        return None


def plan(rows: list[dict], gap_days: int = GAP_DAYS,
         span_days: int = SPAN_DAYS) -> dict[int, str]:
    """rows: [{id, first_day, ev_key}]，返回 {事件 id: 新的键日期}。

    只返回需要改的那批；链首日与现键日期相同的跳过。
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        sp = _split(r.get("ev_key") or "")
        if not sp:
            continue
        d = _d(r.get("first_day")) or _d(sp[2])
        if not d:
            continue
        groups.setdefault((sp[0], sp[1]), []).append({**r, "_d": d})

    out: dict[int, str] = {}
    for (_issuer, _types), items in groups.items():
        items.sort(key=lambda x: x["_d"])
        chain_start: date | None = None
        prev: date | None = None
        for it in items:
            d = it["_d"]
            if chain_start is None or prev is None \
                    or (d - prev).days > gap_days or (d - chain_start).days > span_days:
                chain_start, prev = d, d
            else:
                prev = d
            start_s = chain_start.isoformat()
            old = _split(it["ev_key"])[2]
            if start_s != old:
                out[int(it["id"])] = start_s
    return out


def rechain(conn, dry: bool = False) -> dict:
    rows = [dict(r) for r in conn.execute(
        """SELECT id, name, first_day, ev_key FROM events
            WHERE ev_type='weather' AND ev_key IS NOT NULL AND ev_key<>''""")]
    changes = plan(rows)
    if not dry:
        for eid, start in changes.items():
            row = conn.execute("SELECT ev_key FROM events WHERE id=?", (eid,)).fetchone()
            if not row or not row[0]:
                continue
            sp = _split(row[0])
            if not sp:
                continue
            conn.execute("UPDATE events SET ev_key=? WHERE id=?",
                         (f"{sp[0]}|{sp[1]}|{start}", eid))
        conn.commit()
    return {"scanned": len(rows), "changed": len(changes), "dry": dry,
            "detail": [(eid, s) for eid, s in sorted(changes.items())]}


def main() -> int:
    import argparse
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    import db
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只看不改")
    args = ap.parse_args()
    conn = db.get_conn()
    st = rechain(conn, dry=args.dry)
    print(f"[weather_chain] 扫描天气事件 {st['scanned']} 条，"
          f"{'待改' if st['dry'] else '已改'} {st['changed']} 条")
    for eid, start in st["detail"]:
        old = conn.execute("SELECT ev_key FROM events WHERE id=?", (eid,)).fetchone()[0]
        print(f"  #{eid} 键日期 → {start}（现 {old}）")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())