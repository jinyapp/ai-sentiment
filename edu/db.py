"""SQLite 存取层：建库、写入实体/关系/声明、查询。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from . import config


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(db_path or config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    sql = (Path(__file__).resolve().parent / "schema.sql").read_text(encoding="utf-8")
    conn.executescript(sql)
    conn.commit()


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def upsert_source(conn: sqlite3.Connection, meta: dict) -> int:
    cur = conn.execute("SELECT id FROM source WHERE key=?", (meta["key"],))
    row = cur.fetchone()
    fields = dict(meta)
    fields["fetched_at"] = now()
    if row:
        conn.execute(
            "UPDATE source SET title=?,url=?,publisher=?,tier=?,doc_type=?,as_of=?,fetched_at=?,raw_path=?,note=? WHERE id=?",
            (fields["title"], fields["url"], fields["publisher"], fields["tier"],
             fields["doc_type"], fields["as_of"], fields["fetched_at"],
             fields.get("raw_path"), fields.get("note"), row["id"]),
        )
        return row["id"]
    cur = conn.execute(
        "INSERT INTO source(key,title,url,publisher,tier,doc_type,as_of,fetched_at,raw_path,note)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (fields["key"], fields["title"], fields["url"], fields["publisher"], fields["tier"],
         fields["doc_type"], fields["as_of"], fields["fetched_at"],
         fields.get("raw_path"), fields.get("note")),
    )
    return int(cur.lastrowid)


def upsert_entity(conn: sqlite3.Connection, *, etype: str, name: str, norm: str,
                  nature: str | None = None, stage: str | None = None,
                  district: str | None = None, street: str | None = None,
                  group_name: str | None = None, note: str | None = None) -> int:
    row = conn.execute("SELECT id FROM entity WHERE norm=?", (norm,)).fetchone()
    if row:
        conn.execute(
            "UPDATE entity SET name=COALESCE(?,name), nature=COALESCE(?,nature),"
            " stage=COALESCE(?,stage), district=COALESCE(?,district),"
            " street=COALESCE(?,street), group_name=COALESCE(?,group_name),"
            " note=COALESCE(?,note) WHERE id=?",
            (name, nature, stage, district, street, group_name, note, row["id"]),
        )
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO entity(etype,name,norm,nature,stage,district,street,group_name,note)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (etype, name, norm, nature, stage, district, street, group_name, note),
    )
    return int(cur.lastrowid)


def add_alias(conn: sqlite3.Connection, entity_id: int, alias: str, alias_norm: str,
              source_id: int | None = None) -> None:
    if not alias_norm:
        return
    conn.execute(
        "INSERT OR IGNORE INTO alias(entity_id,alias,alias_norm,src_id) VALUES(?,?,?,?)",
        (entity_id, alias, alias_norm, source_id),
    )


def add_relation(conn: sqlite3.Connection, src: int, rel: str, dst: int,
                 source_id: int | None, confidence: str, note: str = "") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO relation(src_id_ent,rel,dst_id_ent,source_id,confidence,note)"
        " VALUES(?,?,?,?,?,?)",
        (src, rel, dst, source_id, confidence, note),
    )


def add_claim(conn: sqlite3.Connection, entity_id: int, field: str, value: str,
              quote: str, source_id: int | None, tier: str, as_of: str,
              confidence: float = 1.0) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO claim(entity_id,field,value,quote,source_id,tier,as_of,confidence,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (entity_id, field, value[:2000], (quote or "")[:1500], source_id, tier, as_of,
         confidence, now()),
    )


def set_score(conn: sqlite3.Connection, entity_id: int, dims: dict, total: float,
              grade: str, sample: int, note: str = "") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO school_score(entity_id,as_of,dims,total,grade,sample,note)"
        " VALUES(?,?,?,?,?,?,?)",
        (entity_id, config.POLICY_AS_OF, json.dumps(dims, ensure_ascii=False),
         round(total, 1), grade, sample, note),
    )


def claims_of(conn: sqlite3.Connection, entity_id: int) -> dict[str, list[sqlite3.Row]]:
    out: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute(
        "SELECT c.*, s.publisher, s.url FROM claim c LEFT JOIN source s ON s.id=c.source_id"
        " WHERE c.entity_id=? ORDER BY c.field", (entity_id,)
    ):
        out.setdefault(r["field"], []).append(r)
    return out


def alias_index(conn: sqlite3.Connection) -> dict[str, int]:
    """alias_norm -> entity_id，用于在自由文本里定位学校。"""
    return {r["alias_norm"]: r["entity_id"] for r in conn.execute("SELECT alias_norm, entity_id FROM alias")}
