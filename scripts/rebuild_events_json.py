"""按事件台账还原某一期的 events.json（不调 LLM，可复现）。

背景（2026-11-16）：晚报的事件列表来自 data/events.json 这个**单期快照**。
批次一跑下一期，快照就被覆盖 → 回溯生成昨天的晚报时窗口对不上，
只能走 `crawl_common.window_events` 实时归组，而 LLM 归组**不确定**：
同样的帖两次能归出不同的事件集合（11-15 实测丢了「太原中小学推迟到校」
「太原车祸责任争议」两个各有 160 条评论的事件）。

本脚本从台账（events + event_posts + posts）还原指定日期的快照：
事件集合 = 当天窗口内有成员帖的台账事件，成员 = 窗口内帖，eid 原样带出。
report.py 的 _load_events 会用 event_lifecycle.annotate 再核一遍 eid，
所以这样还原出来的快照，评论聚合（event_comment_stats 按 eid 挂）必然能对上。

用法：
  python scripts/rebuild_events_json.py --day 2026-11-15
  python scripts/rebuild_events_json.py --day 2026-11-15 --out data/events_2026-11-15.json --no-replace
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))
os.environ.setdefault("TEMP", str(ROOT / ".tmp"))
os.environ.setdefault("TMP", str(ROOT / ".tmp"))

EVENTS_FILE = ROOT / "data" / "events.json"


def rebuild(conn: sqlite3.Connection, day: str, days_back: int = 1) -> dict:
    """day = 报告期（窗口结束日）；窗口 = (day - days_back) 20:00 ~ day 20:00。"""
    end_dt = datetime.fromisoformat(day + " 20:00:00")
    start_dt = end_dt - timedelta(days=days_back)
    ws, we = start_dt.strftime("%Y-%m-%d %H:%M:%S"), end_dt.strftime("%Y-%m-%d %H:%M:%S")

    rows = conn.execute(
        """SELECT p.id, p.platform, p.published_at, p.liked_count, p.comment_count,
                  p.share_count, ep.event_id
             FROM posts p
             JOIN event_posts ep ON ep.post_id = p.id
             JOIN events e ON e.id = ep.event_id
            WHERE p.published_at >= ? AND p.published_at < ?
              AND COALESCE(e.scope,-1) <> 0
            ORDER BY p.published_at""", (ws, we)).fetchall()

    members: dict[int, list] = {}
    seen: set[tuple[int, str]] = set()
    for r in rows:
        eid = int(r["event_id"])
        key = (eid, r["id"])
        if key in seen:            # event_posts 同一帖可能多天多行
            continue
        seen.add(key)
        members.setdefault(eid, []).append(dict(r))

    events = []
    for eid, ms in members.items():
        ev = conn.execute(
            """SELECT id, name, name_latest, sentiment, risk, summary, suggestion,
                      owner, first_day, last_day
                 FROM events WHERE id = ?""", (eid,)).fetchone()
        if not ev:
            continue
        heat = sum(int(m["liked_count"] or 0) + int(m["comment_count"] or 0)
                   + int(m["share_count"] or 0) for m in ms)
        events.append({
            "_heat": heat,
            "name": str(ev["name_latest"] or ev["name"])[:30],
            "stable_name": ev["name"],
            "post_ids": [m["id"] for m in ms],
            "post_count": len(ms),
            "total_comments": sum(int(m["comment_count"] or 0) for m in ms),
            "sentiment": ev["sentiment"] or "",
            "risk": ev["risk"] or "",
            "summary": ev["summary"] or "",
            "suggestion": ev["suggestion"] or "",
            "owner": ev["owner"] or None,
            "eid": eid,
            "first_day": ev["first_day"],
            "day_index": None,
            "cum_posts": None,
        })
    # 热度降序，与 events.py 产物顺序一致（report 再按 DB 实测重算热度排序）
    events.sort(key=lambda e: -e["_heat"])
    for e in events:
        e.pop("_heat", None)
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window_days": None,
        "window_start": ws,
        "window_end": we,
        "total_posts": sum(e["post_count"] for e in events),
        "chunks": 1,
        "failed_chunks": 0,
        "max_tokens_per_chunk": 0,
        "events": events,
        "_rebuilt_from_ledger": True,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="按事件台账还原某期 events.json（不调 LLM）")
    ap.add_argument("--day", required=True, help="报告期（窗口结束日）YYYY-MM-DD")
    ap.add_argument("--days-back", type=int, default=1, help="窗口回看天数（默认 1 = 昨20:00~今20:00）")
    ap.add_argument("--out", default="", help="输出路径（默认 data/events.json）")
    ap.add_argument("--no-replace", action="store_true", help="不覆盖 data/events.json（只写到 --out）")
    args = ap.parse_args()

    conn = sqlite3.connect(ROOT / "data" / "sentiment.db")
    conn.row_factory = sqlite3.Row
    data = rebuild(conn, args.day, args.days_back)
    conn.close()

    out = Path(args.out) if args.out else EVENTS_FILE
    if not out.is_absolute():
        out = ROOT / out
    if out == EVENTS_FILE and not args.no_replace and EVENTS_FILE.exists():
        bak = EVENTS_FILE.with_name(
            f"events_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        shutil.copy2(EVENTS_FILE, bak)
        print(f"[rebuild] 原 events.json 已备份 → {bak.relative_to(ROOT)}")
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[rebuild] {args.day} 台账还原：{len(data['events'])} 个事件 / "
          f"{data['total_posts']} 帖（窗口 {data['window_start']} ~ {data['window_end']}）→ "
          f"{out.relative_to(ROOT)}")
    for e in sorted(data["events"], key=lambda x: -x["post_count"])[:12]:
        print(f"    eid={e['eid']:>4} {e['name'][:22]:24s} risk={e['risk'] or '-':2s} "
              f"帖{e['post_count']:>2} 评论{e['total_comments']:>4}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
