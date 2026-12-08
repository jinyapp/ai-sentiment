"""给已导出的网页数据补「事件跨了几天」字段（2026-12-08）。

背景：`web/data/reports.js` 里的事件只有 `day_index`，单日事件同样显示「第 1 天」，
和「今天刚起、后面还会涨」分不开。`report.py::_ev_spans` 现在会算 `days_span` /
`single_day`，但已落盘的 100 多天数据要重算才会带上新字段，而 `export_web.py
--force` 每天都要调一次 LLM——纯为加个字段不值得。

这里的做法：直接按 `event_days` 台账回填（事件首现日 → 该报告日之间的自然日跨度），
不碰 LLM、不改正文，只补三个字段：days_span / single_day / last_active。

用法：
    python scripts\\backfill_event_span.py --dry-run     # 只看会改多少条
    python scripts\\backfill_event_span.py               # 写回 reports.js / reports.json
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))

import export_web as ew  # noqa: E402
from db import get_conn  # noqa: E402


def event_spans(conn) -> dict[int, tuple[str, str]]:
    """eid -> (首现日, 末次日) 全量台账跨度。"""
    out: dict[int, tuple[str, str]] = {}
    for eid, d0, d1 in conn.execute(
            "SELECT event_id, MIN(day), MAX(day) FROM event_days GROUP BY event_id"):
        out[int(eid)] = (str(d0)[:10], str(d1)[:10])
    return out


def span_of(eid: int, day: str, spans: dict[int, tuple[str, str]]) -> tuple[int, str] | None:
    """截至报告日 day，该事件跨了几个自然日；台账里没有这个 eid 返回 None。"""
    r = spans.get(int(eid))
    if not r:
        return None
    d0, _ = r
    try:
        return max(1, (date.fromisoformat(day) - date.fromisoformat(d0)).days + 1), d0
    except ValueError:
        return None


def walk(node, day: str, spans: dict[int, tuple[str, str]], stat: dict) -> None:
    """递归找带 eid 的字典（negative.items / watch / hot / tracking / ledger 都在里面）。"""
    if isinstance(node, dict):
        eid = node.get("eid")
        if eid:
            got = span_of(eid, day, spans)
            if got:
                span, _ = got
                last = min(spans[int(eid)][1], day)
                node["days_span"] = span
                node["single_day"] = bool(span == 1)
                node["last_active"] = last
                stat["changed"] += 1
                if span == 1:
                    stat["single"] += 1
                return
        for v in node.values():
            walk(v, day, spans, stat)
    elif isinstance(node, list):
        for v in node:
            walk(v, day, spans, stat)


def main() -> int:
    ap = argparse.ArgumentParser(description="回填网页数据的单日事件标识")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写盘")
    args = ap.parse_args()

    store = ew.load_existing()
    days = store.get("days") or {}
    conn = get_conn()
    spans = event_spans(conn)
    stat = {"changed": 0, "single": 0}
    for day, payload in days.items():
        walk(payload, day, spans, stat)

    print(f"[span] 台账事件 {len(spans)} 个；扫描 {len(days)} 天，"
          f"回填 {stat['changed']} 条，其中单日 {stat['single']} 条")
    if args.dry_run:
        print("[span] dry-run，未写盘")
        return 0
    ew.write_files(store)
    try:
        ew.write_agg(store)
    except Exception as exc:  # noqa: BLE001 —— 聚合失败不影响主数据
        print(f"[span] 聚合更新失败: {type(exc).__name__}: {exc}")
    print("[span] 已写回 web/data/reports.js 与 reports.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())