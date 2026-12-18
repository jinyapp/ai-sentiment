# -*- coding: utf-8 -*-
"""把 data/nick_backfill.json 的缓存写回 posts.nickname。

单独成脚本是为了能「只写库不请求」——回填可能被限流中断，
已采到的部分要能立刻落库，不必等全量跑完。

规则与 backfill_nickname.apply_to_db 完全一致（直接复用它，不重写一遍）：
只改仍是脱敏形态、且 author_hash 对得上的行；不碰 raw_json。
"""
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(r"E:\workspace\ai-sentiment")
os.environ["TEMP"] = os.environ["TMP"] = str(ROOT / ".tmp")

spec = importlib.util.spec_from_file_location(
    "bf", str(ROOT / "scripts" / "backfill_nickname.py"))
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

cache = bf.load_cache()
cmap = cache.get("map") or {}
print(f"缓存 {len(cmap)} 个账号")

conn = sqlite3.connect(str(bf.DB))
conn.row_factory = sqlite3.Row
before = conn.execute("SELECT COUNT(*) FROM posts WHERE nickname LIKE '%*%'").fetchone()[0]
n = bf.apply_to_db(conn, cmap)
after = conn.execute("SELECT COUNT(*) FROM posts WHERE nickname LIKE '%*%'").fetchone()[0]
print(f"写回 {n} 条帖子；库中脱敏帖 {before} → {after}")
