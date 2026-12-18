"""把 11·8 豪生公寓火灾的四条碎片并成一条，并把综述类火灾事件标为「合集」（2026-12-11）。

背景
----
同一场火在事件台账里散成四条，读者会当成四场事故：
    156 太原柳巷火灾（309 帖，主账，owner 豪生国际公寓）
    256 太原豪生公寓火灾及消防夜查（51 帖）
    345 太原迎泽区柳巷儿童托管场所火灾（3 帖，托管班在豪生公寓内）
    416 太原柳巷火灾事故（1 帖，摘要误写成「某小区」）
合并方向统一为 156（先出现的身份，名字最稳），再人工改名为准确的
「太原豪生国际公寓火灾」，并把「柳巷火灾」登记成别名，后续同题稿件仍能归到这条。

另外 3 / 73 / 338 / 423 是「多起/多地/近期」的汇总条目，不是单场事故，
标 digest=1：仍进统计与热点，但不再进事件台账。

用法
----
    python scripts/merge_fire_events.py           # dry-run，只打印将要发生什么
    python scripts/merge_fire_events.py --apply   # 备份后落盘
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
BACKUP_DIR = ROOT / "data" / "backups"

KEEP = 156
DROPS = [256, 416, 345]          # 345 最后并：risk 高，让合并后的风险取到「高」
RENAME = "太原豪生国际公寓火灾"
ALIASES = ["太原柳巷火灾", "柳巷火灾", "豪生公寓火灾", "太原豪生公寓火灾"]
DIGESTS = [3, 73, 338, 423]

from pipeline import event_lifecycle as el          # noqa: E402
from pipeline import event_alias as ea              # noqa: E402


def snapshot(conn: sqlite3.Connection, eid: int) -> dict:
    r = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
    if not r:
        return {}
    d = dict(r)
    d["posts"] = conn.execute("SELECT COUNT(*) FROM event_posts WHERE event_id=?",
                              (eid,)).fetchone()[0]
    d["comment_days"] = conn.execute(
        "SELECT COUNT(*) FROM event_comment_stats WHERE event_id=?", (eid,)).fetchone()[0]
    return d


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    if "digest" not in {r[1] for r in conn.execute("PRAGMA table_info(events)")}:
        conn.execute("ALTER TABLE events ADD COLUMN digest INTEGER DEFAULT 0")
        conn.commit()

    print("=== 合并前 ===")
    for eid in [KEEP] + DROPS:
        s = snapshot(conn, eid)
        if s:
            print(f"  {eid:3} {s['name'][:26]:28} {s['posts']:4} 帖  风险{s['risk']} "
                  f"{s['first_day']}~{s['last_day']} 评论日{s['comment_days']}")
    print("=== 待标为综述（不进台账）===")
    for eid in DIGESTS:
        s = snapshot(conn, eid)
        if s:
            print(f"  {eid:3} {s['name'][:26]:28} {s['posts']:4} 帖")

    if not args.apply:
        print("\ndry-run：加 --apply 落盘。")
        return 0

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = BACKUP_DIR / f"sentiment-{stamp}.db"
    shutil.copy2(DB, bak)
    print(f"\n已备份：{bak}")

    keeper_name = conn.execute("SELECT name FROM events WHERE id=?", (KEEP,)).fetchone()[0]

    for drop in DROPS:
        s = snapshot(conn, drop)
        if not s:
            print(f"  {drop} 不存在，跳过")
            continue
        conn.execute(
            """INSERT INTO event_merge_log(at, dup, keeper, mode, dup_name, keeper_name,
                                           reason, snapshot, undone)
               VALUES (?,?,?,?,?,?,?,?,0)""",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), drop, KEEP, "manual",
             s["name"], keeper_name,
             "11·8 豪生国际公寓同一场火灾的碎片：同楼同区，属问责/托管/救援侧面，"
             "并入主账留档（2026-12-11 人工整理）",
             json.dumps(s, ensure_ascii=False)))
        # 日报/月报用的评论聚合也要跟着走，否则并完评论统计成了孤儿
        conn.execute(
            """INSERT OR IGNORE INTO event_comment_stats
               SELECT ?, day, total_comments, judged, neg_share, digest, viewpoints,
                      demands, risk_signal, updated_at, leads
                 FROM event_comment_stats WHERE event_id=?""", (KEEP, drop))
        conn.execute("DELETE FROM event_comment_stats WHERE event_id=?", (drop,))
        conn.execute("UPDATE event_alias SET event_id=? WHERE event_id=?", (KEEP, drop))
        conn.execute("UPDATE event_pair_decision SET a_id=? WHERE a_id=?", (KEEP, drop))
        conn.execute("UPDATE event_pair_decision SET b_id=? WHERE b_id=?", (KEEP, drop))
        conn.commit()
        el.merge(conn, KEEP, drop)
        print(f"  已并入：{drop} {s['name']}")

    # 改名与纠偏（走 override，后续 _recompute 不会把这些值冲掉）
    ea.set_override(conn, KEEP, "name", RENAME,
                    "柳巷是街道/商圈名，不是事发主体；14 人遇难的是柳巷街道豪生国际公寓")
    ea.set_override(conn, KEEP, "risk", "高",
                    "14 人遇难、25 人住院（危重 9 人），此前判「中」偏低")
    for a in ALIASES:
        ea.add(conn, a, KEEP, "11·8 豪生公寓火灾的常见叫法")

    for eid in DIGESTS:
        conn.execute("UPDATE events SET digest=1 WHERE id=?", (eid,))
    conn.commit()
    # 338 的责任主体明显抽错（渤海钻探第二固井公司，实为老旧高层住宅话题），清掉
    if conn.execute("SELECT 1 FROM events WHERE id=338").fetchone():
        ea.set_override(conn, 338, "owner", "",
                        "「老旧高层建筑火灾」为话题合集，无单一责任主体，原抽取有误")

    el.refresh_all_status(conn, datetime.now().strftime("%Y-%m-%d"))

    print("\n=== 合并后 ===")
    s = snapshot(conn, KEEP)
    print(f"  {KEEP} {s['name']} | {s['posts']} 帖 | 风险{s['risk']} | "
          f"{s['first_day']}~{s['last_day']}")
    print("  剩余碎片：", [d for d in DROPS
                          if conn.execute("SELECT 1 FROM events WHERE id=?", (d,)).fetchone()])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())