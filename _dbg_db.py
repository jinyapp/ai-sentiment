import sqlite3

c = sqlite3.connect(r"E:\workspace\ai-sentiment\data\sentiment.db")
q = lambda s: c.execute(s).fetchall()

print("total posts:", q("SELECT count(*) FROM posts")[0][0])
print("unanalyzed+content:", q("""SELECT count(*) FROM posts p LEFT JOIN analyses a ON a.post_id=p.id
    WHERE a.post_id IS NULL AND length(coalesce(p.content,''))>0""")[0][0])
print("unanalyzed+empty-content:", q("""SELECT count(*) FROM posts p LEFT JOIN analyses a ON a.post_id=p.id
    WHERE a.post_id IS NULL AND length(coalesce(p.content,''))=0""")[0][0])
print("window(08-26 00:00+):", q("SELECT count(*) FROM posts WHERE published_at >= '2026-08-26 00:00:00'")[0][0])
print("window unanalyzed:", q("""SELECT count(*) FROM posts p LEFT JOIN analyses a ON a.post_id=p.id
    WHERE a.post_id IS NULL AND p.published_at >= '2026-08-26 00:00:00'""")[0][0])
print("window unanalyzed+content:", q("""SELECT count(*) FROM posts p LEFT JOIN analyses a ON a.post_id=p.id
    WHERE a.post_id IS NULL AND p.published_at >= '2026-08-26 00:00:00' AND length(coalesce(p.content,''))>0""")[0][0])
print("window analyzed:", q("""SELECT count(*) FROM posts p JOIN analyses a ON a.post_id=p.id
    WHERE p.published_at >= '2026-08-26 00:00:00'""")[0][0])
print("--- sample unanalyzed window posts (platform, clen, pub, head):")
for r in q("""SELECT p.platform, length(coalesce(p.content,'')), p.published_at, substr(coalesce(p.content,''),1,50)
    FROM posts p LEFT JOIN analyses a ON a.post_id=p.id
    WHERE a.post_id IS NULL AND p.published_at >= '2026-08-26 00:00:00' LIMIT 8"""):
    print(r)
print("--- unanalyzed by platform:")
for r in q("""SELECT p.platform, count(*), sum(case when length(coalesce(p.content,''))=0 then 1 else 0 end)
    FROM posts p LEFT JOIN analyses a ON a.post_id=p.id
    WHERE a.post_id IS NULL GROUP BY p.platform"""):
    print(r)
print("--- last collected posts by collected_at (top 5):")
for r in q("SELECT platform, collected_at, published_at, length(coalesce(content,'')) FROM posts ORDER BY collected_at DESC LIMIT 5"):
    print(r)
print("--- analyses analyzed_at max:", q("SELECT max(analyzed_at) FROM analyses")[0][0])
