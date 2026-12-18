"""综述类事件（digest=1）的三级处置——把能归的帖子归到具体事件上。

背景：3/73/338/423 这四条是「多起/多地火灾」的合集，不是一场事。逐帖看下来，
大部分确实是泛化噪音，但少数帖子写明了具体是哪一场，把它们留在合集里等于让
主账少记一笔。处置分三级：

  1. 能归具体事件 → 迁到该事件（主账更完整，合集可能迁空而删除）；
  2. 真泛化（无主体/无地点）→ 留在 digest 事件里，只作话题背景，不进榜单（由 report 侧过滤）；
  3. 与属地无关（贵阳消防、吕梁告知书、禁烟倡议…）→ 标 is_local_issue=0 并从事件摘除。

用法：
  python scripts/migrate_digest.py            # dry-run
  python scripts/migrate_digest.py --apply
"""
import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline.db as _db          # noqa: E402
import pipeline.event_lifecycle as el   # noqa: E402

# 关键词 → 目标事件（按优先级从上到下匹配，命中即定）
RULES: list[tuple[str, list[str]]] = [
    ("357", ["金屋", "小店区亲贤", "烤肉店"]),
    ("156", ["豪生", "柳巷街道", "迎泽大街", "14死", "14 死", "11月8日", "11·8"]),
]
# 与太原无关：直接摘出，标非属地（不进任何榜单）
OUT_OF_SCOPE = ["贵阳", "离石", "黔东南", "毕节", "禁烟", "戒烟", "惠州", "渤海钻探"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    conn = _db.get_conn()
    conn.row_factory = sqlite3.Row
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    digests = [r["id"] for r in conn.execute(
        "SELECT id FROM events WHERE digest=1 ORDER BY id")]
    plan: list[tuple[int, str, str]] = []   # (post_id, 动作, 目标/原因)
    for eid in digests:
        for r in conn.execute(
                """SELECT p.id, COALESCE(p.content,'') c FROM event_posts ep
                     JOIN posts p ON p.id=ep.post_id WHERE ep.event_id=?
                     ORDER BY p.published_at""", (eid,)):
            text = r["c"]
            if any(k in text for k in OUT_OF_SCOPE):
                plan.append((r["id"], "out_of_scope", f"digest {eid}：非太原"))
                continue
            for target, kws in RULES:
                if any(k in text for k in kws):
                    plan.append((r["id"], f"move:{target}", f"digest {eid}：命中具体事件"))
                    break

    print(f"综述事件 {digests}，待处置 {len(plan)} 帖")
    for pid, act, why in plan:
        t = conn.execute("SELECT substr(COALESCE(content,''),1,42) FROM posts WHERE id=?",
                         (pid,)).fetchone()
        print(f"  {act:<14} {pid}  {why}  ｜ {(t[0] if t else '').replace(chr(10),' ')}")
    if not plan:
        print("无待处置项。")
        return
    if not args.apply:
        print("\n[dry-run] 加 --apply 落盘")
        return

    touched: set[int] = set()
    for pid, act, why in plan:
        if act.startswith("move:"):
            tgt = int(act.split(":")[1])
            row = conn.execute("SELECT day FROM event_posts WHERE post_id=?", (pid,)).fetchone()
            day = row["day"] if row else now[:10]
            conn.execute("DELETE FROM event_posts WHERE post_id=?", (pid,))
            conn.execute("INSERT OR IGNORE INTO event_posts(event_id,post_id,day) VALUES (?,?,?)",
                         (tgt, pid, day))
            touched.add(tgt)
        else:
            conn.execute("DELETE FROM event_posts WHERE post_id=?", (pid,))
            conn.execute("UPDATE analyses SET is_local_issue=0 WHERE post_id=?", (pid,))
    conn.commit()

    # 迁空/变瘦的综述事件：重算；没帖了就删
    for eid in digests:
        n = conn.execute("SELECT COUNT(*) FROM event_posts WHERE event_id=?", (eid,)).fetchone()[0]
        if n == 0:
            conn.execute("DELETE FROM event_days WHERE event_id=?", (eid,))
            conn.execute("DELETE FROM event_comment_stats WHERE event_id=?", (eid,))
            conn.execute("DELETE FROM events WHERE id=?", (eid,))
            print(f"  ✗ 删除空壳综述事件 {eid}")
        else:
            el._recompute(conn, eid, now[:10])
            touched.add(eid)
    for eid in touched:
        if conn.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
            el._recompute(conn, eid, now[:10])
    conn.commit()
    el.refresh_all_status(conn, now[:10])
    for eid in sorted(touched):
        r = conn.execute("SELECT id,name,posts_total,digest FROM events WHERE id=?", (eid,)).fetchone()
        if r:
            print(f"  ✓ {r['id']} {r['name']} {r['posts_total']} 帖 digest={r['digest']}")


if __name__ == "__main__":
    main()