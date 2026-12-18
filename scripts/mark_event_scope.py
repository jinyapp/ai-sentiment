# -*- coding: utf-8 -*-
"""回填 events.scope（事件级属地）：1 太原 / 0 外地 / NULL 判不出（2026-12-16）。

为什么需要这个脚本
------------------
2026-12-16 用户发现台账里混着「大同兽药猪肉流入市场」「河南滑县学生食堂违纪」
这类非太原事件。查明原因：属地闸 2026-12-08 只加在「单帖高热补入」一条路径上，
主归组和散帖兜底两条路径完全没拦；而 `is_local` 是**帖级正文**判定，只回答
「这句话里提没提太原」，判不了「事件主体在哪」（吕梁服刑人员那条正文写着
「山西太原韩先生反映」，判 is_local=1，但事在吕梁）。

修法分两步，本脚本是第二步：
  ① pipeline/events.py 的 `_apply_scope_gate()` —— 新批次在写台账前统一判一次；
  ② 本脚本 —— 把库里已有的 710 条补齐 scope，让存量也从台账里退出去。

只打标，不删任何数据
--------------------
posts、event_posts、event_days 一律不动，只在 events 上加 scope 列。
`event_lifecycle.as_of()` 默认过滤 scope=0，所以台账、热点、负面区会立刻
不再显示这些事件；治理台要看全量可传 include_nonlocal=True。

口径同源
--------
判定全部走 `pipeline/event_place.py`（event_scope + event_scope_by_posts），
不在这里另写一套规则。'NULL' 的保留原值，不覆盖。

用法
----
    python scripts/mark_event_scope.py                 # dry-run，列出会标什么
    python scripts/mark_event_scope.py --apply         # 落库
    python scripts/mark_event_scope.py --apply --all   # 连已标过的一起重判
    python scripts/mark_event_scope.py --status active # 只看在册事件
"""
import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

from pipeline.db import get_db  # noqa: E402
from pipeline.event_place import (  # noqa: E402
    event_scope, event_scope_by_posts, LOCAL, NONLOCAL,
)
from pipeline.fiction_event_gate import is_fiction_event  # noqa: E402

DB = ROOT / "data" / "sentiment.db"


def judge(conn: sqlite3.Connection, eid: int, name: str, place: str,
          summary: str, keywords: str, name_latest: str = "") -> tuple[int | None, str]:
    """返回 (判定, 判据说明)。判据要打印出来，便于人工复核是否误杀。

    name_latest 必须传：它是「最新一天的标题」，常比 name 更早带出案发地
    （e515 张恒案：name 无地名，name_latest 写着「陕西」）。不传的话存量回填
    与运行时判定会用两套口径，同一事件在台账里和重新打标后属地不一致。
    """
    v = event_scope(name, place or "", summary or "", keywords or "", name_latest or "")
    # 2026-12-17 剧情伪事件闸：event_scope 判属地（本该放行）时复核是不是
    # 影视短剧冒充真实事件（822 型）；不碰「外地」判定。
    if v == LOCAL:
        fp = [dict(r) for r in conn.execute(
            "SELECT IFNULL(p.content,'') content, IFNULL(p.nickname,'') nickname "
            "FROM event_posts ep JOIN posts p ON p.id=ep.post_id WHERE ep.event_id=?",
            (eid,)).fetchall()]
        meta = " ".join(str(x or "") for x in (name, name_latest, summary, keywords))
        bad, why = is_fiction_event(meta, fp)
        if bad:
            return NONLOCAL, f"剧情伪事件[{why}]"
    if v is not None:
        return v, "事件地点"
    rows = conn.execute(
        """SELECT COALESCE(p.is_local,-9) f, COUNT(*) n
             FROM event_posts ep JOIN posts p ON p.id = ep.post_id
            WHERE ep.event_id=? GROUP BY 1""", (eid,)).fetchall()
    loc = sum(r["n"] for r in rows if r["f"] == 1)
    non = sum(r["n"] for r in rows if r["f"] == 0)
    return event_scope_by_posts(loc, non), f"成员帖 太原{loc}/非太原{non}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="落库（默认 dry-run）")
    ap.add_argument("--all", action="store_true", help="连已有 scope 的一起重判")
    ap.add_argument("--status", default="", help="只处理该状态，如 active")
    a = ap.parse_args()

    get_db().close()                    # 触发迁移，确保 scope 列存在
    conn = sqlite3.connect(str(DB), timeout=60)
    conn.row_factory = sqlite3.Row

    sql = ("SELECT id, name, IFNULL(name_latest,'') nl, IFNULL(place,'') p, "
           "IFNULL(summary,'') s, IFNULL(keywords,'') k, scope, status FROM events")
    cond = []
    if not a.all:
        cond.append("scope IS NULL")
    if a.status:
        cond.append("status = ?")
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    rows = conn.execute(sql, (a.status,) if a.status else ()).fetchall()
    if not rows:
        print("没有待判定的事件（加 --all 可全量重判）")
        return 0

    bucket = {LOCAL: [], NONLOCAL: [], None: []}
    for r in rows:
        v, why = judge(conn, r["id"], r["name"], r["p"], r["s"], r["k"], r["nl"])
        bucket[v].append((r, why))

    print(f"待判 {len(rows)} 条：太原 {len(bucket[LOCAL])} · "
          f"外地 {len(bucket[NONLOCAL])} · 判不出 {len(bucket[None])}")
    if bucket[NONLOCAL]:
        print(f"\n=== 判为外地（将从台账退出）{len(bucket[NONLOCAL])} 条")
        for r, why in bucket[NONLOCAL][:40]:
            star = "*" if r["status"] in ("active", "cooling") else " "
            print(f" {star}{r['id']:4d} {r['name'][:30]:32s} "
                  f"{str(r['p'])[:14]:15s} [{why}] {r['status']}")
        if len(bucket[NONLOCAL]) > 40:
            print(f"  … 其余 {len(bucket[NONLOCAL]) - 40} 条")
        live = [x for x in bucket[NONLOCAL] if x[0]["status"] in ("active", "cooling")]
        print(f"\n  其中在册（active/cooling）{len(live)} 条，标 * 者")
    if bucket[None]:
        print(f"\n=== 判不出（保持不动）{len(bucket[None])} 条，前 10：")
        for r, why in bucket[None][:10]:
            print(f"    {r['id']:4d} {r['name'][:30]:32s} [{why}]")

    if not a.apply:
        print("\n[dry-run] 未落库。确认无误后加 --apply")
        return 0

    for v, items in bucket.items():
        if v is None:
            continue
        conn.executemany("UPDATE events SET scope=? WHERE id=?",
                         [(v, r["id"]) for r, _ in items])
    conn.commit()
    print(f"\n[ok] 已写入：太原 {len(bucket[LOCAL])} 条 · 外地 {len(bucket[NONLOCAL])} 条"
          f"（判不出的 {len(bucket[None])} 条未改）")
    print("     台账/热点/负面区下次出报即生效（as_of 默认过滤 scope=0）")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
