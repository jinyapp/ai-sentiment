"""入库层去重：同一作者、同一段文字在 24 小时内重复发帖，标记为转载/刷屏（2026-12-08）。

背景：12-07 一个账号 3 分钟内把同一封举报信连发 8 遍，正文一字不差。归组层把
它当成 8 个来源，报告里显示「7 帖」，读者会误判成舆情在扩散。

原则：**不删数据**。只在 posts 上加两列——
  is_repost  1 = 本条是同文重复（不进事件归组、不计单帖、不进热度）
  repost_of  首次出现那条的 post_id
原始记录照旧留档，需要时能追到「到底重复发了几次」。

用法：
    python pipeline/dedupe_posts.py              # 只统计，不写库
    python pipeline/dedupe_posts.py --apply      # 写库
    python pipeline/dedupe_posts.py --apply --days 3   # 只扫最近 3 天
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
from datetime import datetime, timedelta

DB_PATH = r"E:\workspace\ai-sentiment\data\sentiment.db"
WINDOW_HOURS = 24


def _norm(text: str) -> str:
    """去空白、去常见话题标签后取前 200 字做指纹。"""
    s = re.sub(r"\s+", "", str(text or ""))
    s = re.sub(r"#.*?#", "", s)
    return s[:200]


def _ensure_columns(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    if "is_repost" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN is_repost INTEGER NOT NULL DEFAULT 0")
    if "repost_of" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN repost_of TEXT")
    conn.commit()


def run(days: int | None, apply: bool) -> int:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    _ensure_columns(conn)

    where = ""
    params: list = []
    if days:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        where = "WHERE published_at >= ?"
        params = [cutoff]

    rows = conn.execute(
        f"""SELECT id, platform, author_hash, nickname, content, published_at
              FROM posts {where}
             ORDER BY published_at ASC, id ASC""", params).fetchall()

    # 先清掉旧标记（重复跑要能重新算，例如窗口/规则变了）
    if apply:
        conn.execute("UPDATE posts SET is_repost=0, repost_of=NULL")
        conn.commit()

    seen: dict[str, tuple[str, datetime]] = {}   # 指纹 → (首次 id, 首次时间)
    dup = 0
    groups: dict[str, int] = {}
    for r in rows:
        key_text = _norm(r["content"])
        if len(key_text) < 20:          # 太短的内容（「转发」「??」）判不了，放过
            continue
        who = r["author_hash"] or r["nickname"] or ""
        fp = hashlib.md5(f"{who}|{key_text}".encode()).hexdigest()
        try:
            ts = datetime.fromisoformat(str(r["published_at"])[:19])
        except ValueError:
            continue
        hit = seen.get(fp)
        if hit and (ts - hit[1]) <= timedelta(hours=WINDOW_HOURS):
            dup += 1
            groups[hit[0]] = groups.get(hit[0], 1) + 1
            if apply:
                conn.execute("UPDATE posts SET is_repost=1, repost_of=? WHERE id=?",
                             (hit[0], r["id"]))
            continue
        seen[fp] = (r["id"], ts)

    if apply:
        conn.commit()
    conn.close()

    print(f"[dedupe] 扫描 {len(rows)} 条，同文重复 {dup} 条"
          f"（涉及 {len(groups)} 组，最多一组 {max(groups.values()) if groups else 0} 条）"
          f"{'，已写库' if apply else '，未写库（加 --apply 生效）'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库；不加只统计")
    ap.add_argument("--days", type=int, default=None, help="只扫最近 N 天")
    args = ap.parse_args()
    return run(args.days, args.apply)


if __name__ == "__main__":
    sys.exit(main())