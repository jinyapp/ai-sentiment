"""临时：dump sentiment.db schema + 样本行 + 统计（用完即删）。"""
import sqlite3

con = sqlite3.connect(r"E:\workspace\ai-sentiment\data\sentiment.db")
for r in con.execute("select sql from sqlite_master where type in ('table','index') order by name"):
    print(r[0], end="\n\n")
print("---- stats ----")
for row in con.execute(
    "SELECT COUNT(*) posts, MIN(collected_at), MAX(collected_at) FROM posts"):
    print("posts:", row)
for row in con.execute(
    "SELECT COUNT(*) comments, MIN(collected_at), MAX(collected_at) FROM comments"):
    print("comments:", row)
print("---- posts by keyword ----")
for row in con.execute(
    "SELECT COALESCE(keyword,'(null)'), COUNT(*) FROM posts GROUP BY 1 ORDER BY 2 DESC"):
    print(row)
print("---- posts sample ----")
for r in con.execute(
    "SELECT id, platform, keyword, substr(content,1,50), liked_count, comment_count, "
    "share_count, published_at, collected_at FROM posts ORDER BY collected_at DESC LIMIT 5"):
    print(r)
print("---- analyses stats ----")
for row in con.execute(
    "SELECT sentiment, COUNT(*) FROM analyses GROUP BY 1"):
    print(row)
