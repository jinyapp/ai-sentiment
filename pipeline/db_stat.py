"""数据库状态速查（只读，极简输出）。"""
import sqlite3
import sys
from pathlib import Path

db = Path(__file__).resolve().parent.parent / "data" / "sentiment.db"
con = sqlite3.connect(db)
cur = con.cursor()
tables = [r[0] for r in cur.execute("select name from sqlite_master where type='table'")]
print("tables:", tables)
for t in tables:
    n = cur.execute(f"select count(*) from {t}").fetchone()[0]
    print(f"{t}: {n}")
# 按平台/日期分布（若 posts 表有这些列）
cols = [r[1] for r in cur.execute("PRAGMA table_info(posts)")]
if "platform" in cols and "crawl_date" in cols:
    for row in cur.execute("select platform, crawl_date, count(*) from posts group by 1,2 order by 2"):
        print("posts:", row)
if "post_id" in cols:
    for row in cur.execute("select platform, count(*) from posts group by 1"):
        print("posts by platform:", row)
