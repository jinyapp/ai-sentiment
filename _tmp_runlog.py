import sqlite3, datetime, os
db = r"E:\workspace\ai-sentiment\data\sentiment.db"
con = sqlite3.connect(db)
con.row_factory = sqlite3.Row
cur = con.cursor()

print("=== now (localtime) ===")
print(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

print("\n=== table list ===")
for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
    print(" ", r["name"])

def cnt(table):
    try:
        n = cur.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
        print(f"  {table}: {n}")
        return n
    except Exception as e:
        print(f"  {table}: ERR {e}")
        return None

print("\n=== row counts ===")
for t in ["posts","comments","analyses","warnings","run_log","events"]:
    cnt(t)

print("\n=== posts by platform ===")
try:
    for r in cur.execute("SELECT substr(id,1,instr(id,':')-1) plat, COUNT(*) c FROM posts GROUP BY plat ORDER BY c DESC"):
        print(f"  {r['plat']}: {r['c']}")
except Exception as e:
    print("  ERR", e)

print("\n=== analyses sentiment distribution ===")
try:
    for r in cur.execute("SELECT sentiment, COUNT(*) c FROM analyses GROUP BY sentiment ORDER BY c DESC"):
        print(f"  {r['sentiment']}: {r['c']}")
except Exception as e:
    print("  ERR", e)

print("\n=== run_log latest 12 rows ===")
try:
    cols = [d[1] for d in cur.execute("PRAGMA table_info(run_log)")]
    print("  cols:", cols)
    for r in cur.execute("SELECT * FROM run_log ORDER BY rowid DESC LIMIT 12"):
        print("  " + " | ".join(f"{k}={r[k]}" for k in r.keys()))
except Exception as e:
    print("  ERR", e)

print("\n=== posts ingested in last 6h (by collected_at localtime) ===")
try:
    cutoff = (datetime.datetime.now() - datetime.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    for r in cur.execute("SELECT substr(id,1,instr(id,':')-1) plat, COUNT(*) c FROM posts WHERE collected_at >= ? GROUP BY plat", (cutoff,)):
        print(f"  {r['plat']}: {r['c']}  (collected_at >= {cutoff})")
except Exception as e:
    print("  ERR", e)

con.close()
