"""重算 Web 页面「事件台账」一节（2026-12-11）。

背景
----
`event_lifecycle.ledger()` 原来按「首现日 >= 近 7 天」筛事件，跨月还在发酵的大事件
会整条掉出台账：11·8 豪生公寓火灾（首现 11-08）在 11-22 之后查不到；11·26 起的
金屋大厦火灾（221 帖）在 12-08 当天台上也查不到。表现是「负面榜里有它、台账里没有」，
读者会以为事件已经平息，或以为两条是两件事。

台账口径已改为按「最近一次有帖的日子」判定在册。历史日期不会自动重算，本脚本只刷
`web/data/reports.json` 里的 `ledger` 字段，其余各节（负面、热点、geo、词云…）原样保留。

用法
----
    python scripts/patch_ledger.py                 # dry-run，只打印差异
    python scripts/patch_ledger.py --apply         # 写回 reports.json / reports.js
    python scripts/patch_ledger.py --days 2026-12-08 2026-12-10 --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

DB = ROOT / "data" / "sentiment.db"
DATA = ROOT / "web" / "data"
REPORTS_JSON = DATA / "reports.json"
REPORTS_JS = DATA / "reports.js"

# 2026-12-11 合并后的改挂表：11·8 豪生公寓火灾的碎片 → 主账
MERGED = {256: 156, 345: 156, 416: 156}
NAMES = {156: "太原豪生国际公寓火灾"}

from pipeline import event_lifecycle as el  # noqa: E402


def build_ledger(conn: sqlite3.Connection, day: str, old: list[dict]) -> list[dict]:
    """按 report.py 的 payload 口径重算一天的 ledger。"""
    items = el.ledger(conn, day)
    old_tl = {int(v["eid"]): v.get("tl") for v in old if v.get("eid") is not None}
    out = []
    for v in items:
        eid = int(v["eid"])
        tl = old_tl.get(eid)
        if not tl:
            # 新进台账的事件（例如原来被窗口挤掉的金屋火灾）补算时间线，
            # 否则这一行点不开，和其它行不一致。
            try:
                from event_timeline import brief, timeline

                t = timeline(conn, eid, day, v.get("status"))
                tl = brief(t) if t else {}
            except Exception:  # noqa: BLE001 —— 时间线不可用不影响台账
                tl = {}
        out.append({
            "eid": eid,
            "name": v["name"],
            "place": v.get("place") or "",
            "status": v["status"],
            "first_day": v["first_day"],
            # 事发视角（2026-12-11）：与首现分列；空=未标注
            "occurred_at": v.get("occurred_at") or "",
            "occurred_precision": v.get("occurred_precision") or "unknown",
            "elapsed_days": v.get("elapsed_days"),
            "first_seen": str(v.get("first_seen") or ""),
            "day_index": v["day_index"],
            "cum_posts": v["cum_posts"],
            "cum_heat": v["cum_heat"],
            "last_active": v["last_active"],
            "peak_day": ({"day": v["peak_day"][0], "heat": v["peak_day"][1]}
                         if v.get("peak_day") else None),
            "recent": v.get("recent") or [],
            "sentiment": v.get("sentiment") or "",
            "risk": v.get("risk") or "",
            "rep": ({"platform": v["rep"]["platform"], "url": v["rep"]["url"] or ""}
                    if v.get("rep") else None),
            "tl": tl or {},
        })
    return out


def remap_refs(payload: dict, names: dict[int, str], drop_ids: set[int]) -> None:
    """把页面里对已合并碎片的引用清掉，并把保留条目的名字改成人工定名。

    2026-12-11：11·8 火灾的 256/345/416 已并入 156，但已生成的日数据里负面/热点/
    区域下钻仍按旧 id 和旧名字列出，读者会当成另外几场火。碎片直接摘掉（同一场火
    在别的板块只留一条主账），名字统一成「太原豪生国际公寓火灾」。
    """

    def eid_of(o):
        for k in ("eid", "id"):
            v = o.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, str) and v.isdigit():
                return int(v)
        return None

    def walk(o):
        if isinstance(o, dict):
            eid = eid_of(o)
            if eid in names and "name" in o:
                o["name"] = names[eid]
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
            keep, seen = [], set()
            for v in o:
                eid = eid_of(v) if isinstance(v, dict) else None
                if eid is not None and eid in drop_ids:
                    continue                     # 已并入的碎片，摘掉
                if eid in names:                 # 只对保留条目去重，别的一般列表里
                    if eid in seen:              # 同 id 重复是正常的（话题+事件）
                        continue
                    seen.add(eid)
                keep.append(v)
            o[:] = keep

    walk(payload)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写回文件（默认只打印差异）")
    ap.add_argument("--days", nargs="*", default=None, help="只处理这些日期")
    args = ap.parse_args()

    data = json.loads(REPORTS_JSON.read_text(encoding="utf-8"))
    days = data.get("days") or {}
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row

    changed = 0
    for day in sorted(days):
        if args.days and day not in args.days:
            continue
        payload = days[day]
        before = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        old = payload.get("ledger") or []
        if "ledger" in payload:
            new = build_ledger(conn, day, old)
            payload["ledger"] = new
            old_ids = {int(v["eid"]) for v in old if v.get("eid") is not None}
            new_ids = {int(v["eid"]) for v in new}
            added = [(v["eid"], v["name"]) for v in new if int(v["eid"]) not in old_ids]
            dropped = [(v["eid"], v.get("name")) for v in old if int(v["eid"]) not in new_ids]
        # 已合并事件的旧引用（eid/名称）在别的板块里也顺手改挂
        remap_refs(payload, NAMES, set(MERGED))
        if json.dumps(payload, ensure_ascii=False, sort_keys=True) == before:
            continue
        changed += 1
        if "ledger" not in payload:
            print(f"[{day}] 其它板块的旧事件引用已清理")
            continue
        print(f"[{day}] {len(old)} -> {len(new)} 条")
        for eid, name in added:
            print(f"    + {eid} {name}")
        for eid, name in dropped:
            print(f"    - {eid} {name}")

    if not changed:
        print("没有需要改动的日期。")
        return 0
    if not args.apply:
        print(f"\n共 {changed} 天有差异（dry-run，未写文件）。加 --apply 落盘。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for p in (REPORTS_JSON, REPORTS_JS):
        if p.exists():
            shutil.copy2(p, p.with_suffix(p.suffix + f".bak-{stamp}"))
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    REPORTS_JSON.write_text(body, encoding="utf-8")
    REPORTS_JS.write_text("window.__REPORTS__ = " + body + ";\n", encoding="utf-8")
    print(f"已写回 {REPORTS_JSON.name} / {REPORTS_JS.name}，备份后缀 .bak-{stamp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())