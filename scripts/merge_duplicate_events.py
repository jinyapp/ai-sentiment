"""台账层合并：把讲同一件事的重复事件并成一条（2026-12-08）。

归组层只保证「同一天能并的并掉」，跨天建出的事件靠名称/帖子/LLM 三档匹配，名称
不像、帖子也不重叠时会各建一条（12-07：「小店区农民工讨薪」5 帖 / 「农民工实名
讨薪」2 帖，同一封举报信，台账里两条各算各的生命周期，跨期统计双计）。

这里按「同机构实体 + 时间相邻」在台账里做一次归并：
  · 成员帖并入热量最高的一条（keeper），重算聚合与逐日快照
  · 被并事件的 event_days / event_posts 一并清掉，评论聚合改挂 keeper
  · 不删成员帖，任何一条原始记录都能追回

用法：
    python scripts/merge_duplicate_events.py            # 只列出将要合并的组
    python scripts/merge_duplicate_events.py --apply    # 执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline")]

DB_PATH = ROOT / "data" / "sentiment.db"

from event_lifecycle import _recompute, refresh_all_status, story_ents  # noqa: E402

GAP_DAYS = 7          # 两条事件的时间范围相距超过这个天数就不并（避免把半年内同类纠纷并掉）


def _ranges(conn, eid: int) -> tuple[str, str]:
    r = conn.execute("SELECT first_day, last_day FROM events WHERE id=?", (eid,)).fetchone()
    return str(r[0] or ""), str(r[1] or "")


def _gap(a: tuple[str, str], b: tuple[str, str]) -> int:
    try:
        a0, a1 = date.fromisoformat(a[0][:10]), date.fromisoformat(a[1][:10])
        b0, b1 = date.fromisoformat(b[0][:10]), date.fromisoformat(b[1][:10])
    except ValueError:
        return 10 ** 6
    if a1 < b0:
        return (b0 - a1).days
    if b1 < a0:
        return (a0 - b1).days
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    evs = [dict(r) for r in conn.execute(
        "SELECT id, name, name_latest, summary, keywords, heat_total, first_day, last_day"
        " FROM events ORDER BY id")]
    # 实体还要看成员帖正文：事件摘要常常只写「某公司」，实体在帖子里
    mem: dict[int, list[str]] = {}
    for r in conn.execute(
            """SELECT ep.event_id, p.content FROM event_posts ep
                 JOIN posts p ON p.id = ep.post_id"""):
        mem.setdefault(int(r["event_id"]), []).append(str(r["content"] or "")[:200])

    ents = {e["id"]: story_ents(e.get("name"), e.get("name_latest"), e.get("summary"),
                                e.get("keywords"), " ".join(mem.get(e["id"], [])[:8]))
            for e in evs}
    rng = {e["id"]: (str(e.get("first_day") or ""), str(e.get("last_day") or "")) for e in evs}

    parent = {e["id"]: e["id"] for e in evs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _bg(t):
        import re as _re
        x = _re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(t or ""))
        return {x[k:k + 2] for k in range(len(x) - 1)}

    txt = {e["id"]: " ".join([str(e.get("name") or ""), str(e.get("summary") or ""),
                              str(e.get("keywords") or "")]) for e in evs}
    grams = {i: _bg(txt[i]) for i in txt}

    ids = [e["id"] for e in evs]
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            inter = len(grams[a] & grams[b])
            jac = inter / max(len(grams[a] | grams[b]), 1)
            if not (ents[a] & ents[b]) and jac < 0.30:
                continue
            if _gap(rng[a], rng[b]) > GAP_DAYS:
                continue
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

    groups: dict[int, list[int]] = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    todo = [g for g in groups.values() if len(g) > 1]
    if not todo:
        print("[merge] 没有需要合并的事件组")
        return 0

    heat = {e["id"]: int(e.get("heat_total") or 0) for e in evs}
    name = {e["id"]: e.get("name") for e in evs}
    for g in todo:
        g.sort(key=lambda x: heat.get(x, 0), reverse=True)
        print(f"[merge] keeper={g[0]} {name[g[0]]!r} ← "
              + ", ".join(f"{x}({name[x]!r}, {heat[x]})" for x in g[1:]))
    if not args.apply:
        print("[merge] 未写库（加 --apply 执行）")
        return 0

    today = datetime.now().strftime("%Y-%m-%d")
    for g in todo:
        keeper, dups = g[0], g[1:]
        for d in dups:
            conn.execute(
                """INSERT OR IGNORE INTO event_posts(event_id, post_id, day)
                   SELECT ?, post_id, day FROM event_posts WHERE event_id=?""", (keeper, d))
            conn.execute("DELETE FROM event_posts WHERE event_id=?", (d,))
            # 评论聚合改挂 keeper（同一天已存在则保留 keeper 的）
            conn.execute("UPDATE OR IGNORE event_comment_stats SET event_id=? WHERE event_id=?",
                         (keeper, d))
            conn.execute("DELETE FROM event_comment_stats WHERE event_id=?", (d,))
            conn.execute("DELETE FROM event_days WHERE event_id=?", (d,))
            conn.execute("DELETE FROM events WHERE id=?", (d,))
        conn.commit()
        _recompute(conn, keeper, today)
    refresh_all_status(conn, today)
    print(f"[merge] 已合并 {len(todo)} 组")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())