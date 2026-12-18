# -*- coding: utf-8 -*-
"""发布日截断的影响评估（2026-12-11）。只读，不写库。

问题：库里 10819 条帖发布日早于 2026-01-01（9.2%，最早 2011）。它们会污染首现时间，
也会让老事故被重新推送时和当下同类事故混成一个事件。

但一刀切按 90 天截断会误伤最需要的那类内容——金屋大厦 2026-03-28 的事故，11 月才被
翻出来讨论，三月的原始报道正是判断「这是旧事故」的唯一证据。所以先出清单，看到底
哪些事件依赖超期帖，再决定截断线画在哪。

用法：
  python scripts/audit_old_posts.py [--days 90] [--top 20]
"""
import argparse
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "sentiment.db"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--top", type=int, default=20)
    a = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    cutoff = (datetime.now() - timedelta(days=a.days)).strftime("%Y-%m-%d %H:%M:%S")

    total = conn.execute("SELECT count(*) c FROM posts").fetchone()["c"]
    old = conn.execute("SELECT count(*) c FROM posts WHERE published_at < ?", (cutoff,)).fetchone()["c"]
    print(f"截断线 {cutoff[:10]}（{a.days} 天）｜全库 {total} 条，超期 {old} 条（{old / total * 100:.1f}%）")
    print("按平台：" + "  ".join(
        f"{r['platform']}={r['c']}" for r in conn.execute(
            "SELECT platform, count(*) c FROM posts WHERE published_at < ? "
            "GROUP BY 1 ORDER BY 2 DESC", (cutoff,))))

    # 哪些事件的成员帖里有超期内容：这些事件的事发时间/首现证据会被截断破坏
    rows = conn.execute(
        """SELECT e.id, e.name, e.occurred_at, e.first_day,
                  SUM(CASE WHEN p.published_at < ? THEN 1 ELSE 0 END) old_n,
                  COUNT(*) n,
                  MIN(p.published_at) earliest
             FROM event_posts ep
             JOIN events e ON e.id = ep.event_id
             JOIN posts p ON p.id = ep.post_id
            GROUP BY e.id
           HAVING old_n > 0
            ORDER BY old_n DESC""", (cutoff,)).fetchall()

    print(f"\n含超期成员帖的事件：{len(rows)} 个")
    print(f"{'事件':>5}  {'名称':<26} {'超期/总数':>9}  最早发布     事发时间")
    for r in rows[:a.top]:
        occ = (r["occurred_at"] or "-")[:16]
        print(f"{r['id']:>5}  {r['name'][:26]:<26} {r['old_n']:>3}/{r['n']:<6} "
              f"{(r['earliest'] or '-')[:10]}   {occ}")

    # 关键判断：超期帖是否是该事件「唯一」的时间证据
    fragile = [r for r in rows if r["old_n"] == r["n"]]
    print(f"\n完全依赖超期帖的事件（截断后证据链全空）：{len(fragile)} 个")
    for r in fragile[:a.top]:
        print(f"  {r['id']:>4} {r['name'][:30]:<32} {r['n']} 帖，最早 {r['earliest'][:10]}")

    print("\n结论提示：")
    print("  · 完全依赖超期帖的事件，如果直接截断会变成孤儿，必须保留（建议 is_archive=1）")
    print("  · 部分依赖的，截断后事发时间会退化为 unknown，属可接受但要在口径说明里写清")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())