-- 教育实体情报库（P1 官方事实层 / P2 口碑层）
-- 设计要点：entity / relation / claim 三张表构成轻量知识图谱，
-- 每条 claim 必须带 quote + src_id，保证「结论可点回原文」。

PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS source (
    id          INTEGER PRIMARY KEY,
    key         TEXT UNIQUE NOT NULL,   -- 稳定标识，如 xd2026_xuequ
    title       TEXT,
    url         TEXT,
    publisher   TEXT,                   -- 发布方
    tier        TEXT,                   -- A 官方 / B 官方转载·官媒 / C 第三方·UGC
    doc_type    TEXT,                   -- 学区 招生计划 小升初 收费 口碑
    as_of       TEXT,                   -- 政策适用年份或发布日期
    fetched_at  TEXT,
    raw_path    TEXT,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS entity (
    id          INTEGER PRIMARY KEY,
    etype       TEXT NOT NULL,          -- school / community / district
    name        TEXT NOT NULL,          -- 规范名
    norm        TEXT UNIQUE NOT NULL,    -- 归一化键
    nature      TEXT,                   -- 公办 / 民办 / 未知
    stage       TEXT,                   -- 小学 / 初中 / 九年一贯
    district    TEXT,
    street      TEXT,
    group_name  TEXT,                   -- 所属教育集团/中心校
    note        TEXT
);

CREATE TABLE IF NOT EXISTS alias (
    entity_id   INTEGER NOT NULL,
    alias       TEXT NOT NULL,
    alias_norm  TEXT NOT NULL,
    src_id      INTEGER,
    PRIMARY KEY (alias_norm, entity_id)
);

CREATE TABLE IF NOT EXISTS relation (
    src_id_ent  INTEGER NOT NULL,
    rel         TEXT NOT NULL,          -- 对口直升 九年一贯直升 多校划片 单校划片 集团成员
    dst_id_ent  INTEGER NOT NULL,
    source_id   INTEGER,
    confidence  TEXT,                   -- 高 / 中 / 低
    note        TEXT,
    PRIMARY KEY (src_id_ent, rel, dst_id_ent)
);

CREATE TABLE IF NOT EXISTS claim (
    entity_id   INTEGER NOT NULL,
    field       TEXT NOT NULL,          -- xuequ / contact_phone / feeder_basis / tuition ...
    value       TEXT NOT NULL,
    quote       TEXT,
    source_id   INTEGER,
    tier        TEXT,
    as_of       TEXT,
    confidence  REAL,
    created_at  TEXT,
    PRIMARY KEY (entity_id, field, value)
);

-- P2 口碑层
CREATE TABLE IF NOT EXISTS social_post (
    id          INTEGER PRIMARY KEY,
    platform    TEXT,
    url         TEXT,
    title       TEXT,
    text        TEXT,
    author      TEXT,
    published_at TEXT,
    fetched_at  TEXT,
    query       TEXT,
    origin      TEXT,           -- seed / web / bilibili / weixin
    dedup_key   TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS social_hit (
    post_id     INTEGER NOT NULL,
    entity_id   INTEGER NOT NULL,
    hit_quote   TEXT,
    PRIMARY KEY (post_id, entity_id)
);

-- 口碑维度抽取结果：一条帖子对一所学校的某个维度表态
CREATE TABLE IF NOT EXISTS opinion (
    post_id     INTEGER NOT NULL,
    entity_id   INTEGER NOT NULL,
    dim         TEXT NOT NULL,          -- 师资 作业量 伙食 管理 生源 硬件 升学
    polarity    TEXT NOT NULL,          -- pos / neg / neu
    strength    INTEGER,                -- 1..3
    quote       TEXT,
    model       TEXT,
    created_at  TEXT,
    PRIMARY KEY (post_id, entity_id, dim)
);

CREATE TABLE IF NOT EXISTS school_score (
    entity_id   INTEGER PRIMARY KEY,
    as_of       TEXT,
    dims        TEXT,                   -- JSON
    total       REAL,
    grade       TEXT,
    sample      INTEGER,
    note        TEXT
);

CREATE INDEX IF NOT EXISTS idx_claim_ent ON claim(entity_id, field);
CREATE INDEX IF NOT EXISTS idx_rel_src ON relation(src_id_ent);
CREATE INDEX IF NOT EXISTS idx_opinion_ent ON opinion(entity_id, dim);
