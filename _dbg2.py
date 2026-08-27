import sqlite3, yaml, sys
from collections import Counter

conn = sqlite3.connect(r"E:\workspace\ai-sentiment\data\sentiment.db", timeout=15)
conn.row_factory = sqlite3.Row

print("journal_mode:", conn.execute("PRAGMA journal_mode").fetchone()[0])

print("\n--- run_log last 20 ---")
for r in conn.execute("SELECT id, kind, detail, ts FROM run_log ORDER BY id DESC LIMIT 20"):
    print(f"#{r['id']} [{r['ts']}] {r['kind']}: {r['detail'][:160]}")

print("\n--- themes.yaml parse ---")
try:
    with open(r"E:\workspace\ai-sentiment\config\themes.yaml", encoding="utf-8") as f:
        d = yaml.safe_load(f)
    n = sum(len(v) if isinstance(v, (list, dict)) else 1 for v in (d or {}).values())
    print("OK keys:", list((d or {}).keys()), "entries~", n)
except Exception as e:
    print("FAIL:", type(e).__name__, e)

print("\n--- unanalyzed breakdown ---")
tot, withc = conn.execute("SELECT count(*), sum(length(coalesce(content,''))>0) FROM posts WHERE id NOT IN (SELECT post_id FROM analyses)").fetchone()
print("total unanalyzed:", tot, "with content:", withc)
nullpub = conn.execute("SELECT count(*) FROM posts WHERE id NOT IN (SELECT post_id FROM analyses) AND (published_at IS NULL OR published_at='')").fetchone()[0]
print("unanalyzed w/ NULL/empty published_at:", nullpub)
rows = conn.execute("""SELECT min(published_at), max(published_at) FROM posts
    WHERE id NOT IN (SELECT post_id FROM analyses) AND length(coalesce(content,''))>0 AND published_at IS NOT NULL AND published_at != ''""").fetchone()
print("unanalyzed+content published_at range:", rows)
print("unanalyzed by platform:", [(r['platform'], r['c']) for r in conn.execute(
    "SELECT platform, count(*) c FROM posts WHERE id NOT IN (SELECT post_id FROM analyses) GROUP BY platform")])

print("\n--- analyses by date ---")
for r in conn.execute("SELECT substr(analyzed_at,1,10) d, count(*) c FROM analyses GROUP BY d ORDER BY d DESC LIMIT 5"):
    print(r['d'], r['c'])
conn.close()
