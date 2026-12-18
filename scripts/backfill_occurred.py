"""回填 events.occurred_at（事发时间）——与 first_day（首次采到）分开。

为什么单独一列：金屋大厦 2026-03-28 19:52 起火，我们 11-26 才有帖（那时已在谈批捕），
相隔 8 个月。台账只写「首现 11-26 / 第 13 天」，读者会当成系统把时间弄错了。

口径（2026-12-11 定）：
- occurred_at 可空，空 = 不知道，展示为「未标注」，绝不拿 first_day 顶替；
- occurred_precision: minute（有 时:分）/ day（只有日期）/ unknown；
- occurred_src: timeline（从已有帖子里抽）/ manual（人工认定，含库外信息）。

自动抽取只做最保守的一档：帖子里出现「20XX年M月D日H时M分」这类完整表述，且日期落在
first_day 前 7 天内、不晚于 first_day。其余一律留空等人工，避免模型把「发帖日」当事发日。

用法：
  python scripts/backfill_occurred.py                  # dry-run，只打印
  python scripts/backfill_occurred.py --apply          # 落盘自动抽取
  python scripts/backfill_occurred.py --apply --set 357=2026-03-28 19:52
"""
import argparse
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline.db as _db   # noqa: E402
DB = ROOT / "data" / "sentiment.db"

# 人工认定的口径（库内没有、只能从外部信息确认的），--manual 时写入
MANUAL: dict[int, tuple[str, str, str]] = {
    # 事件 id: (occurred_at, precision, note)
    357: ("2026-03-28 19:52", "minute", "新华网山西：03-28 19:52 接警，烤肉店油烟管道起火"),
    156: ("2026-11-08 16:59", "minute", "迎泽区委宣传部通报：11-08 16:59 起火"),
}

PAT = re.compile(
    r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})\s*[时點点]\s*(\d{1,2})?\s*分?")


def scan(conn: sqlite3.Connection) -> list[tuple[int, str, str, str]]:
    """返回 [(eid, occurred_at, precision, 凭据片段)]，只收保守命中的。"""
    out = []
    rows = conn.execute(
        """SELECT e.id, e.first_day FROM events e
            WHERE COALESCE(e.occurred_at,'')='' AND e.posts_total > 0""").fetchall()
    for eid, first_day in rows:
        try:
            fd = date.fromisoformat(str(first_day)[:10])
        except ValueError:
            continue
        lo = fd - timedelta(days=7)
        hit = None
        for (content,) in conn.execute(
                """SELECT p.content FROM event_posts ep JOIN posts p ON p.id=ep.post_id
                    WHERE ep.event_id=? ORDER BY p.published_at LIMIT 400""", (eid,)):
            if not content:
                continue
            for m in PAT.finditer(content):
                y, mo, d, h, mi = m.groups()
                try:
                    dt = date(int(y), int(mo), int(d))
                except ValueError:
                    continue
                if not (lo <= dt <= fd):
                    continue
                hh = int(h) if h else 0
                mm = int(mi) if mi else 0
                if not (0 <= hh <= 23 and 0 <= mm <= 59):
                    continue
                ts = f"{dt.isoformat()} {hh:02d}:{mm:02d}" if mi else f"{dt.isoformat()} {hh:02d}:00"
                hit = (ts, "minute", content[max(0, m.start() - 20):m.end() + 10].replace("\n", " "))
                break
            if hit:
                break
        if hit:
            out.append((eid, hit[0], hit[1], hit[2]))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--manual", action="store_true", help="同时写入人工认定表 MANUAL")
    ap.add_argument("--set", nargs="*", default=None,
                    help="临时指定 事件id=YYYY-MM-DD[ HH:MM]，可多个")
    args = ap.parse_args()

    conn = _db.get_conn()   # 走 db.py 的迁移，老库先补 occurred_* 三列
    conn.row_factory = sqlite3.Row
    todo: list[tuple[int, str, str, str]] = []

    if args.manual:
        for eid, (ts, prec, note) in MANUAL.items():
            todo.append((eid, ts, prec, note))
    for item in (args.set or []):
        eid_s, _, val = item.partition("=")
        prec = "minute" if len(val.strip()) > 10 else "day"
        todo.append((int(eid_s), val.strip(), prec, "命令行指定"))

    auto = scan(conn)
    print(f"自动抽取命中 {len(auto)} 条（仅保守档：年月日+时分，且在首现前 7 天内）")
    for eid, ts, prec, ev in auto[:10]:
        print(f"  {eid} → {ts}  ｜ {ev[:50]}")
    todo += [(e, t, p, f"正文抽取：{ev[:40]}") for e, t, p, ev in auto]

    # 同一事件多条来源时，人工认定优先于正文抽取（156 正文写"17 时左右"，
    # 官方通报是 16:59，不能反过来被粗口径覆盖）
    _pick: dict[int, tuple[int, str, str, str]] = {}
    for eid, ts, prec, note in todo:
        rank = 2 if ("人工" in note or "指定" in note) else 1
        if eid not in _pick or rank > _pick[eid][0]:
            _pick[eid] = (rank, ts, prec, note)
    todo = [(e, v[1], v[2], v[3]) for e, v in _pick.items()]

    if not todo:
        print("无可回填项。")
        return
    if not args.apply:
        print(f"\n[dry-run] 待写入 {len(todo)} 条，加 --apply 落盘")
        return

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for eid, ts, prec, note in todo:
        cur = conn.execute(
            """UPDATE events SET occurred_at=?, occurred_precision=?, occurred_src=?,
                      updated_at=? WHERE id=?""",
            (ts, prec, "manual" if ("人工" in note or "指定" in note) else "timeline",
             now, eid))
        if cur.rowcount:
            n += 1
            print(f"  ✓ {eid} {ts} [{prec}]")
    conn.commit()
    print(f"已写入 {n} 条")


if __name__ == "__main__":
    main()