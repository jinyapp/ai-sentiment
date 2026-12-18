-- 接 sentiment.db 的新增表，只加不改，原有 posts/comments/analyses 一律不动
PRAGMA foreign_keys = ON;

-- 1. 点位主表
CREATE TABLE IF NOT EXISTS poi (
  poi_id        TEXT PRIMARY KEY,
  poi_name      TEXT NOT NULL,
  alias         TEXT,
  district      TEXT,
  category      TEXT NOT NULL DEFAULT 'other',
  lng           REAL,
  lat           REAL,
  coordinate_accuracy TEXT DEFAULT 'unverified',
  official_url  TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 2. 官方展期与活动
CREATE TABLE IF NOT EXISTS official_event (
  event_id      TEXT PRIMARY KEY,
  poi_id        TEXT NOT NULL,
  title         TEXT NOT NULL,
  start_date    TEXT,
  end_date      TEXT,
  price         REAL NOT NULL DEFAULT 0,
  open_hours    TEXT,
  booking       TEXT NOT NULL DEFAULT 'unknown',
  source_url    TEXT,
  publish_date  TEXT,
  status        TEXT NOT NULL DEFAULT 'active',
  updated_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 3. UGC 打标结果，从 posts 派生，不重复存正文
CREATE TABLE IF NOT EXISTS ugc_tagged (
  post_id       TEXT PRIMARY KEY,
  platform      TEXT NOT NULL,
  poi_id        TEXT,
  published_at  TEXT NOT NULL,
  author        TEXT,
  author_type   TEXT NOT NULL DEFAULT 'unknown',
  form          TEXT NOT NULL DEFAULT 'text',
  like_cnt      INTEGER NOT NULL DEFAULT 0,
  comment_cnt   INTEGER NOT NULL DEFAULT 0,
  share_cnt     INTEGER NOT NULL DEFAULT 0,
  sentiment     INTEGER,
  crowd_hit     INTEGER NOT NULL DEFAULT 0,
  photo_cnt     INTEGER NOT NULL DEFAULT 0,
  time_slot     INTEGER,
  quote         TEXT,
  is_commercial INTEGER NOT NULL DEFAULT 0,
  url           TEXT,
  tagged_at     TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_ugc_poi_time ON ugc_tagged(poi_id, published_at);
CREATE INDEX IF NOT EXISTS idx_ugc_filter ON ugc_tagged(is_commercial, published_at);

-- 4. 干净视图：三道筛写死在这里
DROP VIEW IF EXISTS v_ugc_clean;
CREATE VIEW v_ugc_clean AS
SELECT u.*, date(u.published_at) AS stat_date
FROM ugc_tagged u
WHERE u.is_commercial = 0
  AND u.photo_cnt >= 1
  AND date(u.published_at) >= date('now','localtime','-7 day');

-- 5. 双轨对照
DROP VIEW IF EXISTS v_official_vs_real;
CREATE VIEW v_official_vs_real AS
SELECT
  e.event_id,
  e.title,
  p.poi_name,
  e.end_date,
  CAST(julianday(e.end_date) - julianday(date('now','localtime')) AS INTEGER) AS days_left,
  e.booking AS official_booking,
  e.price,
  COUNT(u.post_id) AS ugc_cnt_7d,
  ROUND(AVG(u.crowd_hit), 2) AS avg_crowd_hit,
  ROUND(AVG(u.sentiment), 2) AS avg_sentiment,
  ROUND(AVG(u.photo_cnt), 2) AS avg_photo_cnt
FROM official_event e
JOIN poi p ON p.poi_id = e.poi_id
LEFT JOIN v_ugc_clean u ON u.poi_id = e.poi_id
WHERE e.status = 'active'
GROUP BY e.event_id, e.title, p.poi_name, e.end_date, e.booking, e.price;