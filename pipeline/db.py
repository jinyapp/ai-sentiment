"""统一 SQLite 存储：帖子 / 评论 / 分析结果 / 运行日志。

库文件: data/sentiment.db（不入 git）。所有写入按主键 INSERT OR IGNORE 去重。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "sentiment.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
  id            TEXT PRIMARY KEY,        -- platform:note_id
  platform      TEXT NOT NULL,           -- wb | xhs | dy
  keyword       TEXT,                    -- 采集时命中的搜索关键词（MediaCrawler source_keyword）
  content       TEXT,
  nickname      TEXT,
  author_hash   TEXT,
  url           TEXT,
  liked_count   INTEGER DEFAULT 0,
  comment_count INTEGER DEFAULT 0,
  share_count   INTEGER DEFAULT 0,
  published_at  TEXT,
  collected_at  TEXT NOT NULL,
  raw_json      TEXT
);
CREATE TABLE IF NOT EXISTS comments (
  id           TEXT PRIMARY KEY,         -- platform:comment_id
  post_id      TEXT NOT NULL,
  platform     TEXT NOT NULL,
  content      TEXT,
  nickname     TEXT,
  liked_count  INTEGER DEFAULT 0,
  parent_id    TEXT,
  published_at TEXT,
  collected_at TEXT NOT NULL,
  raw_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id);
CREATE INDEX IF NOT EXISTS idx_posts_ct ON posts(platform, collected_at);
-- 窗口统计/剪枝/热帖/报告全部按 published_at 过滤，必须建索引（2026-08-28 补）
CREATE INDEX IF NOT EXISTS idx_posts_published ON posts(published_at);
CREATE INDEX IF NOT EXISTS idx_comments_published ON comments(published_at);
CREATE TABLE IF NOT EXISTS analyses (
  post_id     TEXT PRIMARY KEY,
  sentiment   TEXT,                      -- pos | neg | neu
  emotions    TEXT,                      -- JSON 数组
  topic       TEXT,
  risk        REAL DEFAULT 0,            -- 0~1 负面风险分（情感×热度归一）
  summary     TEXT,
  points      TEXT,                      -- JSON 数组：代表性网友观点
  analyzed_at TEXT
);
-- analyze 失败台账（2026-08-28 建议③ 断点续跑/失败隔离，见 运维笔记 #36）：
-- JSON 解析连续失败 >=3 次判「隔离」（不再进 analyze 待分析集，--show-failed 查看，
-- --retry-failed 强制重试）；LLM/环境类失败清零不累计；分析成功即删行（与 analyses 同事务）
CREATE TABLE IF NOT EXISTS analyze_failures (
  post_id        TEXT PRIMARY KEY,
  attempts       INTEGER DEFAULT 0,       -- JSON 解析连续失败次数（llm/exc 类清零）
  last_error     TEXT,
  last_attempt_at TEXT
);
CREATE TABLE IF NOT EXISTS run_log (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  kind   TEXT,                           -- crawl | ingest | analyze | report | push | batch | app_layer
  detail TEXT,
  ts     TEXT NOT NULL
);
-- 负面预警（应用层）：场景词 AND 负面信号词 同时命中触发
CREATE TABLE IF NOT EXISTS warnings (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  post_id        TEXT NOT NULL,
  platform       TEXT,
  scene_word     TEXT NOT NULL,          -- 命中的场景词（标准词）
  neg_word       TEXT NOT NULL,          -- 命中的负面信号词（标准词）
  scene_category TEXT,                   -- 场景分类（基础民生/城市建设/本地消费/本地俗称）
  neg_category   TEXT,                   -- 负面信号词类
  created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_warnings_post ON warnings(post_id);
-- 入库后打标（应用层）：热点主题 / 场景类别 / 内容分类
CREATE TABLE IF NOT EXISTS post_tags (
  post_id      TEXT NOT NULL,
  tag_type     TEXT NOT NULL,            -- hot_topic | scene | category
  tag_value    TEXT NOT NULL,            -- 命中的标准词
  tag_category TEXT,                     -- 主题分类 / 场景分类 / 分类标签
  PRIMARY KEY (post_id, tag_type, tag_value)
);
CREATE INDEX IF NOT EXISTS idx_tags_value ON post_tags(tag_type, tag_value);
-- 简单键值状态（记录各应用层步骤上次运行时间等）
CREATE TABLE IF NOT EXISTS state (
  key   TEXT PRIMARY KEY,
  value TEXT
);
"""


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # 并发读（爬取写入期间跑 report/events/analyze）不再 "database is locked"：
    # WAL 模式 + busy_timeout 30s（2026-08-28 补，防 03:00 全量 ingest 与晚报读写互锁）
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def get_db() -> sqlite3.Connection:
    """get_conn 的别名（新需求线模块统一用 get_db 取连接，调用方负责 close）。"""
    return get_conn()


def get_hot_articles(conn: sqlite3.Connection | None = None,
                     days: int = 7, min_hot: int = 100) -> list[dict]:
    """近 N 天高热度稿件（热度 = 点赞+评论+转发），用于评论增量刷新。

    传入 conn 时不关闭；未传则自建连接并在返回前关闭。
    """
    own = conn is None
    if own:
        conn = get_conn()
    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT id, url, platform, published_at,
                  liked_count, comment_count, share_count,
                  (liked_count + comment_count + share_count) AS hot_score
           FROM posts
           WHERE published_at >= ?
             AND (liked_count + comment_count + share_count) >= ?
           ORDER BY hot_score DESC""",
        (cutoff, min_hot),
    ).fetchall()
    out = [dict(r) for r in rows]
    if own:
        conn.close()
    return out


def _migrate(conn: sqlite3.Connection) -> None:
    """对已存在的旧库做轻量迁移。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(analyses)")}
    if "points" not in cols:
        conn.execute("ALTER TABLE analyses ADD COLUMN points TEXT")
        conn.commit()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def insert_post(conn: sqlite3.Connection, p: dict) -> bool:
    cur = conn.execute(
        """INSERT OR IGNORE INTO posts
           (id, platform, keyword, content, nickname, author_hash, url,
            liked_count, comment_count, share_count, published_at, collected_at, raw_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (p["id"], p["platform"], p.get("keyword"), p.get("content"), p.get("nickname"),
         p.get("author_hash"), p.get("url"), p.get("liked_count", 0),
         p.get("comment_count", 0), p.get("share_count", 0), p.get("published_at"),
         p.get("collected_at") or now_iso(), p.get("raw_json")),
    )
    return cur.rowcount > 0


def insert_comment(conn: sqlite3.Connection, c: dict) -> bool:
    cur = conn.execute(
        """INSERT OR IGNORE INTO comments
           (id, post_id, platform, content, nickname, liked_count, parent_id,
            published_at, collected_at, raw_json)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (c["id"], c["post_id"], c["platform"], c.get("content"), c.get("nickname"),
         c.get("liked_count", 0), c.get("parent_id"), c.get("published_at"),
         c.get("collected_at") or now_iso(), c.get("raw_json")),
    )
    return cur.rowcount > 0


def log_run(conn: sqlite3.Connection, kind: str, detail: str) -> None:
    conn.execute("INSERT INTO run_log(kind, detail, ts) VALUES (?,?,?)",
                 (kind, detail, now_iso()))
    conn.commit()
