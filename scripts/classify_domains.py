# -*- coding: utf-8 -*-
"""事件领域归档（2026-12-17）—— 让台账能按「文旅/娱乐/体育」这类领域检索。

为什么要有这一层
----------------
`events.ev_type` 的六类（weather/accident/notice/dispute/topic/other）是按
**事件性质**分的，答不了「太原文旅有哪些事」这种按**领域**检索的问题。两个维度
正交：一起演唱会既可以是 `topic`（性质），也属于「娱乐」（领域）；一次景区纠纷
既可以是 `dispute`（性质），也属于「文旅」（领域）。

实测 `ev_type='topic'` 的 73 条里混着文旅、体育、教育、政务、人物故事——按它筛
等于没筛。所以领域必须单独算。

判定规则（全部确定性，不调模型，成本为零）
------------------------------------------
依 config/domains.yaml：
  1) hard_exclude 命中 → 直接排除（事故/预警类，ev_type 已覆盖，不必重复归档）
  2) domain.exclude 命中 → 该领域排除（**优先于 gate**）
  3) domain.gate 任一命中 → 归入该领域
  4) 一个事件可同时属于多个领域（文旅+娱乐很常见），不是单选

exclude 优先于 gate 是防误报的关键。不加负向词时实测：
  「大同强降雪与古城雪景」含「古城」→ 误判文旅（实为天气）
  「山西未开放古建付费参观乱象」含「古建」→ 误判文旅（实为消费纠纷）
  「晋源警方追回文物」含「文物」→ 误判文旅（实为公安案件）

结果落库：events.domains（JSON 数组，如 ["tourism","cityscape"]）。
另建索引表 domains 便于统计。

用法:
    python scripts/classify_domains.py            # 只报告，不写库
    python scripts/classify_domains.py --apply    # 写库
    python scripts/classify_domains.py --list 文旅  # 按领域名查事件
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))
DB = ROOT / "data" / "sentiment.db"
CFG = ROOT / "config" / "domains.yaml"

import yaml  # noqa: E402


def load_cfg() -> dict:
    with open(CFG, encoding="utf-8") as f:
        return yaml.safe_load(f)


def classify(name: str, keywords: str, cfg: dict) -> list[str]:
    """返回该事件所属领域 id 列表（可多个，空列表=未归档）。"""
    blob = f"{name or ''} {keywords or ''}"
    for w in cfg.get("hard_exclude") or []:
        if w in blob:
            return []
    out = []
    for d in cfg.get("domains") or []:
        if any(x in blob for x in (d.get("exclude") or [])):
            continue                      # 该领域排除，优先于 gate
        if any(g in blob for g in (d.get("gate") or [])):
            out.append(d["id"])
    return out


def ensure_col(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if "domains" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN domains TEXT")
        print("[db] 已加列 events.domains")


def run(apply: bool) -> int:
    cfg = load_cfg()
    labels = {d["id"]: d["label"] for d in cfg["domains"]}
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        ensure_col(conn)
        rows = conn.execute(
            "SELECT id, name, keywords, scope, posts_total FROM events").fetchall()
        stat: dict[str, int] = {}
        hits: list[tuple[int, list[str]]] = []
        payload: list[tuple[str | None, int]] = []   # 全量覆盖，未达标写 NULL
        for r in rows:
            ds = classify(r["name"], r["keywords"], cfg)
            if ds:
                hits.append((int(r["id"]), ds))
                for d in ds:
                    stat[d] = stat.get(d, 0) + 1
            payload.append((json.dumps(ds, ensure_ascii=False) if ds else None,
                            int(r["id"])))
        print(f"[domain] 事件 {len(rows)} 条，已归档 {len(hits)} 条"
              f"（{100 * len(hits) / max(len(rows), 1):.0f}%）")
        for d, n in sorted(stat.items(), key=lambda kv: -kv[1]):
            print(f"    {labels.get(d, d):8s} {n:4d}")

        # 属地内的命中率更值得看：外地事件本来就不该进台账
        # 口径与 as_of() 一致：COALESCE(scope,-1)<>0（scope 为 NULL 视为属地）
        loc = [r for r in rows if (r["scope"] if r["scope"] is not None else -1) != 0]
        loc_hit = sum(1 for r in loc if classify(r["name"], r["keywords"], cfg))
        print(f"[domain] 属地事件 {len(loc)} 条，已归档 {loc_hit} 条"
              f"（{100 * loc_hit / max(len(loc), 1):.0f}%）")

        if apply:
            # 一次覆盖全部行：词表改完重跑即刷新，不用管新增/过期
            conn.executemany("UPDATE events SET domains=? WHERE id=?", payload)
            conn.commit()
            print(f"[domain] 已写库 {len(rows)} 条（其中 {len(hits)} 条有领域）")
        return 0
    finally:
        conn.close()


def list_by(label: str, local_only: bool = True) -> int:
    cfg = load_cfg()
    want = None
    for d in cfg["domains"]:
        if label in (d["id"], d["label"]):
            want = d["id"]
            break
    if not want:
        print("未知领域:", label, "可选:",
              "/".join(f"{d['id']}({d['label']})" for d in cfg["domains"]))
        return 2
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        sql = ("SELECT id,name,posts_total,heat_total,first_day,last_day,domains,ev_type "
               "FROM events WHERE IFNULL(domains,'') LIKE ?")
        args: list = [f'%"{want}"%']
        if local_only:
            sql += " AND COALESCE(scope,-1) <> 0"
        sql += " ORDER BY IFNULL(posts_total,0) DESC"
        rows = conn.execute(sql, args).fetchall()
        print(f"[{label}] {len(rows)} 条" + ("（仅属地）" if local_only else ""))
        for r in rows:
            ds = json.loads(r["domains"] or "[]")
            print(f"  e{r['id']:4d} {r['name'][:32]:34s} {r['posts_total'] or 0:4d}帖 "
                  f"{r['first_day']} [{'+'.join(ds)}]")
        return 0
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认只报告）")
    ap.add_argument("--list", default="", help="按领域名/ id 列出事件")
    ap.add_argument("--all", action="store_true", help="含外地事件")
    a = ap.parse_args()
    if a.list:
        return list_by(a.list, local_only=not a.all)
    return run(a.apply)


if __name__ == "__main__":
    sys.exit(main())
