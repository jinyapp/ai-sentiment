# coding=utf-8
"""处置闭环建表与历史回灌（2026-12-10）。

默认 dry-run，只读不写；加 --apply 才落盘。工单库独立在 data/disposal.db，
不与 sentiment.db 混——工单含承办单位与回应内容，敏感度高于舆情原文，
要能单独备份、单独授权（见 docs/方案-处置闭环.md 第七节）。

用法
    python scripts/migrate_disposal.py                      # 看会建什么、回灌多少
    python scripts/migrate_disposal.py --apply              # 只建表
    python scripts/migrate_disposal.py --apply --backfill 30  # 建表并回灌 30 条历史预警
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

SENTIMENT_DB = ROOT / "data" / "sentiment.db"
DISPOSAL_DB = ROOT / "data" / "disposal.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS disposal_ticket (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_no     TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  ref_id        TEXT,
  post_id       TEXT,
  district      TEXT,
  owner         TEXT,
  lead_org      TEXT,
  title         TEXT NOT NULL,
  summary       TEXT,
  risk_level    TEXT,
  status        TEXT NOT NULL DEFAULT 'pending',
  sla_due       TEXT,
  assigned_at   TEXT, assigned_to TEXT,
  replied_at    TEXT, reply_digest TEXT,
  closed_at     TEXT, close_type TEXT,
  reopen_count  INTEGER DEFAULT 0,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disposal_status ON disposal_ticket(status, sla_due);
CREATE INDEX IF NOT EXISTS idx_disposal_district ON disposal_ticket(district, created_at);
CREATE TABLE IF NOT EXISTS disposal_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id  INTEGER NOT NULL,
  from_status TEXT, to_status TEXT NOT NULL,
  actor      TEXT,
  note       TEXT,
  at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disposal_log_ticket ON disposal_log(ticket_id, at);
"""

# 时限（小时）：高 4 / 中 24 / 低 48，与方案文档一致
SLA_HOURS = {"高": 4, "中": 24, "低": 48}

# 与 district_report.py 的 _SCENE_PLAYBOOK 同源，这里只取牵头单位做回灌
SCENE_ORG = [
    (("教育", "学校", "幼儿园", "看护点", "培训"), "区教育局"),
    (("物业", "小区", "业主", "交房", "电梯"), "区住建局"),
    (("消防", "火灾", "违建", "隐患"), "区消防救援大队"),
    (("供暖", "供热", "停水", "供水", "燃气", "停电"), "区城管局"),
    (("医院", "医疗", "就诊", "医患"), "区卫健体局"),
    (("消费", "退费", "预付", "价格", "虚假宣传"), "区市场监管局"),
    (("公交", "交通", "道路", "停车", "施工", "堵"), "区交通运输局"),
    (("欠薪", "劳动", "工资", "社保", "裁员"), "区人社局"),
    (("拆迁", "征地", "回迁", "安置"), "属地街道"),
    (("噪音", "污染", "异味", "扬尘", "环境"), "区生态环境分局"),
    (("执法", "窗口", "办证", "审批", "态度"), "区纪委监委"),
]


def _org_of(text: str) -> str:
    for kws, org in SCENE_ORG:
        if any(k in (text or "") for k in kws):
            return org
    return ""


def _risk_of(risk: float | None) -> str:
    r = risk or 0
    return "高" if r >= 0.8 else "中" if r >= 0.5 else "低"


def _open() -> sqlite3.Connection:
    """新库必须用 persist 日志模式。

    2026-12-10 实测：0 字节新库用默认 delete 模式建表，CREATE TABLE 不报错但页写入
    被静默丢弃，紧接着的 CREATE INDEX 报 `no such table: main.disposal_ticket`。
    与 pipeline/db.py 里同一个坑（见其 get_conn 注释），此处照抄结论。
    """
    fresh = (not DISPOSAL_DB.exists()) or DISPOSAL_DB.stat().st_size == 0
    conn = sqlite3.connect(DISPOSAL_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA busy_timeout=30000")
    if fresh:
        conn.execute("PRAGMA journal_mode=persist")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def backfill(apply: bool, limit: int) -> None:
    from geo import district_of                      # noqa: E402
    from db import get_conn                          # noqa: E402

    src = get_conn()
    rows = src.execute(
        """SELECT w.id, w.post_id, w.scene_word, w.neg_word, w.evidence,
                  w.model_risk, COALESCE(r.verdict, 1) AS verdict,
                  p.content, p.platform, p.url, p.published_at,
                  a.owner, a.summary, a.risk
             FROM warnings w
             JOIN posts p ON p.id = w.post_id
             LEFT JOIN analyses a ON a.post_id = w.post_id
             LEFT JOIN warning_reviews r
               ON r.post_id = w.post_id AND r.scene_word = w.scene_word
              AND r.neg_word = w.neg_word
            WHERE COALESCE(r.verdict, 1) != 0
            ORDER BY p.published_at DESC, w.id DESC
            LIMIT ?""", (limit * 6,)).fetchall()
    src.close()

    if not apply:
        print(f"[dry-run] 将建表 disposal_ticket / disposal_log 于 {DISPOSAL_DB}")
        print(f"[dry-run] 将回灌 {len(rows)} 条预警工单，前 5 条：")
        for r in rows[:5]:
            d = district_of(r["content"]) or "未定位"
            print(f"  {r['platform']} | {d} | {_risk_of(r['model_risk'] or r['risk'])} | "
                  f"{(r['evidence'] or r['summary'] or '')[:40]}")
        return

    conn = _open()

    now = datetime.now()
    seq = 0
    added = 0
    # 回灌要像真实台账，不要 30 条都是同一起事故：按 (区县, 场景词) 限量
    per_key: dict[tuple, int] = {}
    for r in rows:
        if added >= limit:
            break
        district = district_of(r["content"]) or ""
        k = (district, r["scene_word"])
        if per_key.get(k, 0) >= 2:
            continue
        per_key[k] = per_key.get(k, 0) + 1
        seq += 1
        risk = _risk_of(r["model_risk"] or r["risk"])
        created = r["published_at"] or now.isoformat(timespec="seconds")
        try:
            base = datetime.fromisoformat(created.replace(" ", "T"))
        except ValueError:
            base = now
        due = (base + timedelta(hours=SLA_HOURS[risk])).isoformat(timespec="seconds")
        ticket_no = f"{now:%Y%m%d}-{seq:04d}"
        title = f"{r['scene_word']}·{r['neg_word']}"
        org = _org_of(r["scene_word"]) or _org_of(f"{r['evidence'] or ''}{r['summary'] or ''}")
        cur = conn.execute(
            """INSERT OR IGNORE INTO disposal_ticket
               (ticket_no, source, ref_id, post_id, district, owner, lead_org,
                title, summary, risk_level, status, sla_due, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ticket_no, "warning", str(r["id"]), r["post_id"], district,
             r["owner"], org, title, (r["evidence"] or r["summary"] or "")[:120],
             risk, "pending", due, created, now.isoformat(timespec="seconds")))
        if cur.rowcount:
            added += 1
            conn.execute(
                """INSERT INTO disposal_log(ticket_id, from_status, to_status, actor, note, at)
                   VALUES (?,?,?,?,?,?)""",
                (cur.lastrowid, None, "pending", "backfill", "历史预警回灌", 
                 now.isoformat(timespec="seconds")))
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM disposal_ticket").fetchone()[0]
    conn.close()
    print(f"已建表并回灌 {added} 条，工单库累计 {total} 条：{DISPOSAL_DB}")


def main() -> int:
    ap = argparse.ArgumentParser(description="处置闭环建表与历史回灌")
    ap.add_argument("--apply", action="store_true", help="真正落盘（默认 dry-run）")
    ap.add_argument("--backfill", type=int, default=0, help="回灌历史预警条数")
    args = ap.parse_args()

    if args.backfill:
        backfill(args.apply, args.backfill)
    else:
        if args.apply:
            _open().close()
            print(f"已建表：{DISPOSAL_DB}")
        else:
            print(f"[dry-run] 将建表 disposal_ticket / disposal_log 于 {DISPOSAL_DB}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())