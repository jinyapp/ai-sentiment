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
  stats_refreshed_at TEXT,              -- 计数回写时刻（2026-09）：互动数最后一次
                                        -- 被更高重采值刷新时写入；NULL=从未刷新。
                                        -- collected_at 保持「首采时刻」语义不变。
  is_local      INTEGER,                -- 正文是否命中属地词：1 是 / 0 否 / NULL 未判定
                                        -- （2026-10-22「折叠不删除」标记：非属地帖保留在库、
                                        --  只在分析前置/热帖候选/SQL 统计层被跳过，content 不可变
                                        --  故标记一次即稳定；回扫见 pipeline/local_flag.py）
  source_id     TEXT,                   -- 信源 id（对应 sources 表；社媒暂填平台名）
  source_class  TEXT,                   -- 渠道大类：官媒 | 自媒体（2026-11-06 官媒直采）
  source_tier   TEXT,                   -- 官媒层级：央媒 | 省媒 | 市媒（2026-11-06）
                                        -- 同一站点聚合多家报纸时按稿件来源判档
                                        -- （山西新闻网：山西日报=省媒、太原日报=市媒）
  app_layer_at  TEXT,                   -- 应用层（打标+预警）最后处理时刻（2026-12-03）；
                                        -- 增量判据用它替代「无 tag 行」，零命中帖不再每批重算
  content_hash  TEXT,                   -- 正文指纹（2026-12-11）：剥 #话题# 与标点后取前 200 字
                                        -- 的 sha1 前 16 位，短于 20 字留 NULL。只用于转载去重
                                        -- （scripts/content_dedup.py），不参与入库判定。
  is_archive    INTEGER DEFAULT 0,      -- 超期内容标记（2026-12-11）：发布日早于 ARCHIVE_DAYS
                                        -- （默认 90 天）的老帖。只打标不删——事件候选池本来就
                                        -- 按 published_at 取窗口，实测 0 个事件依赖超期帖，
                                        -- 标记的实际用途是库容统计与将来物理清理的判据。
  raw_json      TEXT
);
-- 信源注册表（2026-11-06）：官媒直采与社媒平台的统一元数据，供「央媒看太原」
-- 这类按口径切分的模块复用。站点行由 pipeline/site_collect.py 从 config/sites.yaml
-- 同步；社媒平台行由 _migrate 种子写入。
CREATE TABLE IF NOT EXISTS sources (
  source_id    TEXT PRIMARY KEY,        -- tynews / sxtygdy / wb / dy / tt / xhs
  name         TEXT NOT NULL,
  org          TEXT,                    -- 归属单位（太原日报社 / 太原广播电视台）
  source_class TEXT NOT NULL,           -- 官媒 | 自媒体
  tier         TEXT,                    -- 央媒 | 省媒 | 市媒 | 平台
  type         TEXT,                    -- 采集器类型（html_list / json_api / platform）
  url          TEXT,
  enabled      INTEGER DEFAULT 1,
  updated_at   TEXT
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
  is_local_issue INTEGER,                -- 事件主体是否太原属地发生：1 是 / 0 否 / NULL 未判定
                                         --（2026-08-31 加，文燕帖：本地媒体转发全国灾害≠太原属地；
                                         --  负面预警据此把非属地负面降级为「关注事件」）
  summary     TEXT,
  points      TEXT,                      -- JSON 数组：代表性网友观点
  owner       TEXT,                      -- 责任主体（2026-10-27 P2-3）：帖子反映问题指向的
                                         -- 职能单位/企业/机构，如「市住建局」「太原地铁」；
                                         -- 泛指人群/无明确主体为 NULL。模型分析时顺带抽取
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
-- 评论情感（2026-10-23）：搭单帖分析的便车——analyze_post 的 prompt 本就带 top8 热门评论，
-- 让模型顺带输出每条评论的情感，零额外 LLM 调用。只覆盖分析时点已在库的热门评论；
-- 旧分析行无对应记录（报告层按「已判 X/Y」呈现，不回填历史）。
-- 2026-10-27 P2-2 评论抽样分析：新增 points / sample_kind / source 三列。
--   为什么必须记 sample_kind：高赞评论系统性偏正面（实测 pos 60% / neg 7%），
--   只报「评论区正面 60%」是错的；报告要能把「高赞样本」与「随机样本」分开，
--   两者差异大本身就是结论（说明高赞被点赞机制抬高，真实情绪在尾部）。
CREATE TABLE IF NOT EXISTS comment_sentiments (
  comment_id  TEXT PRIMARY KEY,           -- = comments.id（platform:comment_id）
  sentiment   TEXT NOT NULL,              -- pos | neg | neu
  analyzed_at TEXT NOT NULL,
  points      TEXT,                       -- 该评论的核心诉求/指责对象（≤20 字，非负面常为空）
  sample_kind TEXT,                       -- hot（高赞档）| rand（随机档）| ride（帖分析搭车，无抽样）
  source      TEXT                        -- ride（analyze.py 搭车）| sample（comment_analyze.py）
);
CREATE TABLE IF NOT EXISTS run_log (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  kind   TEXT,                           -- crawl | ingest | analyze | report | push | batch | app_layer
  detail TEXT,
  ts     TEXT NOT NULL
);
-- 负面预警（应用层）：双路触发
--   kw    = 场景词 AND 负面信号词 强共现（词表路径，证据链明确）
--   model = analyses.sentiment='neg' AND risk>=0.5（模型路径，2026-10-27 补召回：
--           实测近 7 天 risk>=0.6 有 82 条，词表路径只覆盖 25 条，召回 30%）
CREATE TABLE IF NOT EXISTS warnings (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  post_id        TEXT NOT NULL,
  platform       TEXT,
  scene_word     TEXT NOT NULL,          -- kw=命中的场景词（标准词）；model=固定「模型研判」
  neg_word       TEXT NOT NULL,          -- kw=命中的负面信号词；model=固定「负面」
  scene_category TEXT,                   -- 场景分类（基础民生/城市建设/本地消费/本地俗称/模型驱动）
  neg_category   TEXT,                   -- 负面信号词类；model=「risk≥0.5」
  evidence       TEXT,                   -- kw=共现片段；model=analyses.summary 摘要
  created_at     TEXT NOT NULL,
  source         TEXT NOT NULL DEFAULT 'kw',  -- kw / model（2026-10-27）
  model_risk     REAL                    -- model 路径：analyses.risk 原值
);
CREATE INDEX IF NOT EXISTS idx_warnings_post ON warnings(post_id);
-- 负面预警 LLM 复核结果（2026-10-22）：只影响简报展示（折叠误报），不删 warnings——保留审计
CREATE TABLE IF NOT EXISTS warning_reviews (
  post_id    TEXT NOT NULL,
  scene_word TEXT NOT NULL,
  neg_word   TEXT NOT NULL,
  verdict    INTEGER NOT NULL,           -- 1 真负面 / 0 误报
  reason     TEXT,                       -- 一句话理由（简报脚注展示）
  model      TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (post_id, scene_word, neg_word)
);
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
-- 同城热搜榜快照（2026-09 B 改造：热榜 rank/热度入库供晚报「热榜命中」加权；
-- 每次 weibo_city_hot 落盘都追加一行，同一话题多次快照取最优 rank / 最高热度）
CREATE TABLE IF NOT EXISTS hot_topics (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  city       TEXT NOT NULL,               -- 榜单城市（太原）
  fetched_at TEXT NOT NULL,               -- 榜单快照时刻 YYYY-MM-DD HH:MM:SS
  keyword    TEXT NOT NULL,               -- 剥 # 话题词（与 posts.keyword 同形态，可关联）
  topic      TEXT,                        -- 话题原文（带 #…#）
  rank_no    INTEGER,                     -- 快照时刻同城榜位（1 起；越小越热）
  heat       INTEGER,                     -- 平台热度值（微博热榜量纲，≠互动数和）
  source     TEXT,                        -- 榜单来源号（如 @潮咖娱乐）
  url        TEXT,
  UNIQUE (city, keyword, fetched_at)
);
CREATE INDEX IF NOT EXISTS idx_hot_topics_kw ON hot_topics(keyword, fetched_at);
-- 热榜话题转采集台账（2026-10-27 P2-1）：榜单话题「被投去搜索过」的账本。
-- 为什么需要它：hot_topics 只记「上榜」，posts.keyword 只记「采到了什么」——
-- 两者都为 0 时无法区分「没去采」和「采了没结果」，报告脚注只能笼统一句
-- 「本地暂无帖覆盖」。本表按 (city, keyword) 记首次上榜/首次与末次转采/累计
-- 新增帖数，让报告能如实分档，也让增量任务靠 last_searched 做去重。
CREATE TABLE IF NOT EXISTS hot_crawl_log (
  city          TEXT NOT NULL,            -- 榜单城市（太原）
  keyword       TEXT NOT NULL,            -- 剥 # 话题词（与 hot_topics.keyword 同形态）
  level         TEXT,                     -- 分档 ty/prov（out 不转采，不入表）
  first_seen    TEXT,                     -- 首次出现在榜单的时刻（快照 fetched_at）
  first_searched TEXT,                    -- 首次转采集的时刻
  last_searched TEXT,                     -- 末次转采集的时刻
  searches      INTEGER DEFAULT 0,        -- 累计转采次数（风控预算按此控）
  posts_new     INTEGER DEFAULT 0,        -- 累计采到的新帖数（0 = 采过但无结果）
  posts_local   INTEGER DEFAULT 0,        -- 累计采到且判属地的帖数
  best_rank     INTEGER,                  -- 上榜过的最好名次
  PRIMARY KEY (city, keyword)
);
CREATE INDEX IF NOT EXISTS idx_hot_crawl_searched ON hot_crawl_log(city, last_searched);
-- 舆情事件台账（2026-10-27 生命周期改造）：事件从「每次报告临时聚类的结果」变成
-- 「有稳定 id、跨天延续的对象」。动机：旧口径下每期报告都在当日帖子上重跑 LLM 聚类，
-- 事件名由模型临时起、无 id，同一件真实事件（如晋祠银杏）每天换一个名字出现，
-- 当天没新帖就整条消失，读者读到的是「每天都是新热点」，与舆情的真实生命周期不符。
-- 归属规则见 pipeline/event_lifecycle.py：帖子重叠 > 名称相似 > LLM 语义判定。
CREATE TABLE IF NOT EXISTS events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL,              -- 事件名：首次出现时定名，之后保持不变（身份稳定）
  name_latest TEXT,                       -- 最近一次模型的表述（供详情块对照，不覆盖 name）
  sentiment   TEXT,
  risk        TEXT,
  summary     TEXT,
  suggestion  TEXT,
  keywords    TEXT,                       -- 主题词（JSON 数组，匹配与展示用）
  platforms   TEXT,
  first_seen  TEXT NOT NULL,              -- 首条成员帖发布时间
  last_seen   TEXT NOT NULL,              -- 最新成员帖发布时间
  first_day   TEXT NOT NULL,              -- 首次出现的报告日 YYYY-MM-DD
  last_day    TEXT NOT NULL,              -- 最近一次有新帖的报告日
  active_days INTEGER DEFAULT 1,          -- 有成员帖的日期数（≠ 跨度天数）
  posts_total INTEGER DEFAULT 0,
  heat_total  INTEGER DEFAULT 0,          -- 累计互动热度（按当前 posts 计数重算）
  heat_peak   INTEGER DEFAULT 0,          -- 单日最高热度
  status      TEXT DEFAULT 'active',      -- active 今日有新帖 / cooling 3 天内活跃 / closed 已平息
  place       TEXT,                       -- 事件地点（2026-12-09）：区县+街道/地标，模型归组时给，缺省回退规则抽取
  ev_type     TEXT,                       -- 事件类型（2026-12-09）：weather/accident/notice/dispute/topic/other
  ev_key      TEXT,                       -- 身份键（见 pipeline/evkeys.py）；空=未登记，仍走名称相似度
  ev_place    TEXT,                       -- 区县枚举（小店区/迎泽区/…），跨类型统一筛选维度
  ev_key_parts TEXT,                      -- 模型给出的身份要素原文 JSON，只做审计不入查询
  merge_policy TEXT,                      -- identity 按 key 归并 / append 只追加不换身份 / none 每期独立
  digest      INTEGER DEFAULT 0,          -- 1=综述类合集（多起/多地），进统计但不进事件台账（2026-12-11）
  -- 事发时间（2026-12-11）：与 first_day（我们首次采到）分开。金屋大厦 03-28 起火、
  -- 11-26 才有帖，两者相差 8 个月，混在一栏会被读成"系统把时间搞错了"。
  occurred_at        TEXT,                -- 事发时间，可空；日粒度 'YYYY-MM-DD'，分粒度 'YYYY-MM-DD HH:MM'
  occurred_precision TEXT,                -- minute / day / unknown
  occurred_src       TEXT,                -- timeline 从已有官方节点抽 / llm 正文抽 / manual 人工认定
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_last_day ON events(last_day, status);
CREATE INDEX IF NOT EXISTS idx_events_first_day ON events(first_day);
-- 注意：ev_key / ev_place 的索引不能写在这里。老库在 _migrate 之前执行本脚本，
-- 那时还没有这两列，CREATE INDEX 会直接报 no such column（2026-10-22 同样踩过）。
-- 索引统一在 _migrate 末尾建。
-- 事件别名（2026-12-09）：同一件事在不同稿件里有多个叫法（金屋大厦 / 豪生国际公寓 /
-- 茂业天地），靠名称相似度永远对不上，只能人工登记。匹配时先按别名归一，再走其它规则。
CREATE TABLE IF NOT EXISTS event_alias (
  alias      TEXT PRIMARY KEY,        -- 规范化后的事件名/关键词（去标点、去空格）
  event_id   INTEGER NOT NULL,
  note       TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_alias_eid ON event_alias(event_id);
-- 主体别名与角色（2026-12-11）：模型给出的 owner 是自由文本，同一栋楼实测 42 种写法
-- （"豪生国际公寓""太原市迎泽区柳巷街道豪生国际公寓""豪生国际公寓物业"…）。但这些
-- 写法指的不是同一个主体：场所、物业（管理方）、产权方必须分开，因为派单对象不同。
-- 所以归一成「实体 + 角色」两键，不做纯字符串去后缀——那样会把"XX公寓物业"并进"XX公寓"。
CREATE TABLE IF NOT EXISTS owner_alias (
  alias      TEXT PRIMARY KEY,        -- 原始 owner 文本（原样，不做规范化）
  entity     TEXT NOT NULL,           -- 归并后的实体名
  role       TEXT,                    -- 场所 / 管理方 / 产权方 / 属地政府 / 行业部门 / 企业 / 其他
  note       TEXT,
  created_at TEXT NOT NULL
);
-- 人工改判覆盖（2026-12-09）：events.py 每次重跑都会按模型结果改写事件名/情感/风险/
-- 摘要，人工在治理台改的内容会被冲掉。这里存覆盖值，_recompute 落库后再盖回去。
CREATE TABLE IF NOT EXISTS event_override (
  event_id   INTEGER NOT NULL,
  field      TEXT NOT NULL,           -- name | sentiment | risk | summary | suggestion | owner
  value      TEXT,
  note       TEXT,
  decided_at TEXT NOT NULL,
  PRIMARY KEY (event_id, field)
);
-- 配对判定（2026-12-09）：治理台里点「不同事件」要留痕，否则每天都会重新问同一对。
CREATE TABLE IF NOT EXISTS event_pair_decision (
  a_id       INTEGER NOT NULL,        -- 两条事件 id，约定 a_id < b_id
  b_id       INTEGER NOT NULL,
  verdict    TEXT NOT NULL,           -- same | different | later
  note       TEXT,
  decided_at TEXT NOT NULL,
  PRIMARY KEY (a_id, b_id)
);
-- 合并流水（2026-12-09）：自动合并要能撤回。合并等于删事件 + 搬帖，撤不回来就没人
-- 敢让机器自动动手，所以删之前把整条事件（含成员帖、逐日快照、覆盖、别名）序列化进
-- snapshot，undo 时原样写回。
CREATE TABLE IF NOT EXISTS event_merge_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  at         TEXT NOT NULL,
  dup        INTEGER NOT NULL,
  keeper     INTEGER NOT NULL,
  mode       TEXT NOT NULL,           -- auto | manual
  dup_name   TEXT,
  keeper_name TEXT,
  reason     TEXT,
  snapshot   TEXT,                    -- JSON：事件行 + 成员帖 + 逐日 + 评论聚合 + 覆盖 + 别名
  undone     INTEGER DEFAULT 0
);
-- 帖子属地范围标记（2026-12-11）：正文写的是外地事（贵阳消防培训、吕梁离石告知书、
-- 公共场所禁烟倡议）却被「太原」搜索词带进来的，按帖打标，统计时剔除。
-- 只标「明确不是太原的事」，不用于表达「不重要」——那是 relevance 的事。
CREATE TABLE IF NOT EXISTS post_scope (
  post_id    TEXT PRIMARY KEY,
  scope      TEXT NOT NULL,               -- out：与太原无关；near：周边/省级但非本市
  note       TEXT,
  created_at TEXT NOT NULL
);
-- 事件成员帖（多对多；一条帖子只属于一个事件）
CREATE TABLE IF NOT EXISTS event_posts (
  event_id INTEGER NOT NULL,
  post_id  TEXT NOT NULL,
  day      TEXT NOT NULL,                 -- 成员帖发布日（YYYY-MM-DD），as-of 查询用
  PRIMARY KEY (event_id, post_id)
);
CREATE INDEX IF NOT EXISTS idx_event_posts_post ON event_posts(post_id);
CREATE INDEX IF NOT EXISTS idx_event_posts_day ON event_posts(day);
-- 事件逐日快照（报告回溯生成时按日取 as-of 状态，不能只看 events 表的「当前」值）
CREATE TABLE IF NOT EXISTS event_days (
  event_id  INTEGER NOT NULL,
  day       TEXT NOT NULL,
  new_posts INTEGER DEFAULT 0,            -- 该日发布的成员帖数
  cum_posts INTEGER DEFAULT 0,            -- 截至该日累计帖数
  day_heat  INTEGER DEFAULT 0,
  cum_heat  INTEGER DEFAULT 0,
  status    TEXT,                         -- 该日状态：active / cooling / closed
  PRIMARY KEY (event_id, day)
);
CREATE INDEX IF NOT EXISTS idx_event_days_day ON event_days(day);
-- 跨期主题线（2026-12-07）：同一主题下的一串事件，只关联不合并。事件仍是各自独立
-- 的生命周期与热度口径，topics 只回答「这几件事属于同一条线」（近 90 天共享专名）。
CREATE TABLE IF NOT EXISTS topics (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  label       TEXT NOT NULL,              -- 主题标签：成员共享的专名（如「太原武宿机场」）
  first_day   TEXT,
  last_day    TEXT,
  event_count INTEGER DEFAULT 0,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
"""


def _needs_bootstrap() -> bool:
    """库文件不存在或为 0 字节：这次连接要负责从零建库。"""
    return (not DB_PATH.exists()) or DB_PATH.stat().st_size == 0


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    bootstrap = _needs_bootstrap()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # 并发读（爬取写入期间跑 report/events/analyze）不再 "database is locked"：
    # WAL 模式 + busy_timeout 30s（2026-08-28 补，防 03:00 全量 ingest 与晚报读写互锁）
    conn.execute("PRAGMA busy_timeout=30000")
    # 2026-12-09：本机实测对「0 字节新库」用 delete（默认）或 wal，
    # CREATE TABLE 不报错但页写入被静默丢弃（schema_version 恒 0、文件仍 0 字节）；
    # memory/off/persist/truncate 四种模式正常。既有库（含 WAL）读写一切正常，
    # 所以只在新库初始化时绕开，建成后再维持 persist，不再切 WAL。
    # 探针见 .tmp/_jr.py、_sqlprobe9.py（系统 winsqlite3 同样复现，非 Python 问题）。
    if bootstrap:
        conn.execute("PRAGMA journal_mode=persist")
    else:
        conn.execute("PRAGMA journal_mode=WAL")
    # 2026-10-21：排序/临时索引一律走内存，不落临时文件。
    # 事故：计划任务会话里 python tempfile 找不到可用临时目录（tempfile.gettempdir()
    # 抛 FileNotFoundError），analyze 的 `ORDER BY 热度 DESC` 需要外部排序 → 建不了
    # 临时文件 → `sqlite3.OperationalError: unable to open database file`
    # （SQLITE_CANTOPEN/14），积压消化任务每 30min 全失败。实测 temp_store=MEMORY
    # 后同一查询正常返回。53k 行排序耗内存 < 100MB，本机 127GB 无压力。
    conn.execute("PRAGMA temp_store=MEMORY")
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
    content 一并返回（2026-10-22）：调用方 hot_items_by_platform 要做属地过滤，
    属地判定只能看正文；title/摘要字段没有，故带原文（每行几百字，量级可接受）。
    is_local 为库内折叠标记（1/0/NULL），供 SQL 侧快速过滤。
    """
    own = conn is None
    if own:
        conn = get_conn()
    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT id, url, platform, published_at, content, is_local,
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
    if "is_local_issue" not in cols:
        # 1 属地发生 / 0 非属地 / NULL 未判定（旧数据默认未判定，回填见 analyze --backfill-local）
        conn.execute("ALTER TABLE analyses ADD COLUMN is_local_issue INTEGER")
        conn.commit()
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    if "stats_refreshed_at" not in pcols:
        # 计数回写改造（2026-09）：见 bump_post_stats
        conn.execute("ALTER TABLE posts ADD COLUMN stats_refreshed_at TEXT")
        conn.commit()
    # 2026-12-10：头条热榜热度值（HotValue）。头条帖的赞/评/转从采集源头就是写死的 0
    # （TrendRadar 只存 title/rank/url，没有互动数），所以「热度」对它无意义；平台真正
    # 给的是榜单热度 HotValue。单列存放，不与 liked/comment/share 混算。
    if "hot_value" not in pcols:
        conn.execute("ALTER TABLE posts ADD COLUMN hot_value INTEGER")
        conn.commit()
    if "is_local" not in pcols:
        # 2026-10-22：属地折叠标记（1 属地 / 0 非属地 / NULL 未判定）。
        # 存量由 pipeline/local_flag.py 回扫；新帖在应用层处理时写入。
        conn.execute("ALTER TABLE posts ADD COLUMN is_local INTEGER")
        conn.commit()
    # 2026-11-06：渠道大类拆分（官媒直采 vs 社媒平台）。
    # 存量社媒帖按 platform 回填 source_id/source_class；官媒站点行由 site_collect 写入。
    if "source_id" not in pcols:
        conn.execute("ALTER TABLE posts ADD COLUMN source_id TEXT")
        conn.commit()
    if "source_class" not in pcols:
        conn.execute("ALTER TABLE posts ADD COLUMN source_class TEXT")
        conn.commit()
    if "source_tier" not in pcols:
        # 2026-11-06：稿件级档位。官媒站点可能聚合多家报纸（山西新闻网=
        # 《山西日报》《山西晚报》+ 各市党报），整站一个 tier 会把市媒稿算成省媒。
        # 存量官媒帖按来源信源回填，新帖由 site_collect 写入。
        conn.execute("ALTER TABLE posts ADD COLUMN source_tier TEXT")
        conn.commit()
        conn.execute(
            "UPDATE posts SET source_tier = (SELECT tier FROM sources s"
            " WHERE s.source_id = posts.source_id)"
            " WHERE source_tier IS NULL AND platform = 'site'")
        conn.commit()
    if "app_layer_at" not in pcols:
        # 2026-12-03：应用层处理进度标记。旧判据「无 post_tags 行」= 未处理——可一条帖
        # 全文没有命中任何词库（大量纯噪音帖）就永远「无 tag」，每批被重算一遍
        # （77k 帖/批），且顺带把 warnings 幂等重建一次（created_at 被冲到当天，
        # 周报预警质量指标失真）。存量一律视为已处理：app_layer 自 08-26 起每批都跑，
        # 且旧条件会兜住「无 tag 帖」，存量实际都已过一遍。
        conn.execute("ALTER TABLE posts ADD COLUMN app_layer_at TEXT")
        conn.execute("UPDATE posts SET app_layer_at = collected_at")
        conn.commit()
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_posts_source ON posts(source_class, published_at)")
    if "content_hash" not in pcols:
        # 2026-12-11：转载指纹。存量由 scripts/backfill_content_hash.py 回填；
        # 新帖在 insert_post 里算。只用于统计热度时去重，不参与入库判定。
        conn.execute("ALTER TABLE posts ADD COLUMN content_hash TEXT")
        conn.commit()
    conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_hash ON posts(content_hash)")
    if "is_archive" not in pcols:
        # 2026-12-11：超期内容标记。存量由 scripts/mark_archive.py 回填。
        conn.execute("ALTER TABLE posts ADD COLUMN is_archive INTEGER DEFAULT 0")
        conn.execute("UPDATE posts SET is_archive = 0 WHERE is_archive IS NULL")
        conn.commit()
    for sid, name, cls, tier in (
            ("wb", "微博", "自媒体", "平台"),
            ("dy", "抖音", "自媒体", "平台"),
            ("tt", "今日头条", "自媒体", "平台"),
            ("xhs", "小红书", "自媒体", "平台")):
        conn.execute(
            "INSERT OR IGNORE INTO sources"
            " (source_id, name, org, source_class, tier, type, url, enabled, updated_at)"
            " VALUES (?,?,?,?,?,?,?,1,?)",
            (sid, name, None, cls, tier, "platform", None, now_iso()))
    conn.execute(
        "UPDATE posts SET source_class='自媒体'"
        " WHERE source_class IS NULL AND platform IN ('wb','dy','tt','xhs')")
    conn.execute(
        "UPDATE posts SET source_id=platform"
        " WHERE source_id IS NULL AND platform IN ('wb','dy','tt','xhs')")
    conn.commit()
    # 索引放在迁移之后建：旧库的 posts 表建表时还没有 is_local 列，
    # 若写进 SCHEMA 会在 executescript 阶段直接报 no such column（2026-10-22 踩过）。
    conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_local ON posts(is_local, published_at)")
    conn.commit()
    wcols = {r[1] for r in conn.execute("PRAGMA table_info(warnings)")}
    if "evidence" not in wcols:
        # 2026-10-22：AND 收紧（同句+近距+排除搭配）后存命中片段，供简报/人工核验
        conn.execute("ALTER TABLE warnings ADD COLUMN evidence TEXT")
        conn.commit()
    if "source" not in wcols:
        # 2026-10-27：模型驱动预警路（neg AND risk>=0.5）。ADD COLUMN 带默认值时
        # SQLite 会把存量行统一填成 'kw'，旧数据无需回填。
        conn.execute("ALTER TABLE warnings ADD COLUMN source TEXT NOT NULL DEFAULT 'kw'")
        conn.execute("ALTER TABLE warnings ADD COLUMN model_risk REAL")
        conn.commit()
    acols = {r[1] for r in conn.execute("PRAGMA table_info(analyses)")}
    if acols and "owner" not in acols:
        # 2026-10-27 P2-3：责任主体。模型分析时顺带抽取；存量由 owner_backfill.py
        # 按需回填（只针对事件成员帖/属地负面帖，不整库重算）。
        conn.execute("ALTER TABLE analyses ADD COLUMN owner TEXT")
    ecols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if ecols and "owner" not in ecols:
        # 事件级主主体：成员帖 owner 多数票（_recompute 每次触碰重算），LLM 事件级兜底
        conn.execute("ALTER TABLE events ADD COLUMN owner TEXT")
        conn.commit()
    if ecols and "topic_id" not in ecols:
        # 2026-12-07：跨期主题线归属（topics 表）。只关联不合并，事件本身口径不变。
        conn.execute("ALTER TABLE events ADD COLUMN topic_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_topic ON events(topic_id)")
        conn.commit()
    if ecols and "place" not in ecols:
        # 2026-12-09：事件地点（区县＋街道/地标）。归组时由模型给出，缺省由
        # event_place 从名称/摘要回退抽取；用途是防「同城不同场」的错误归并。
        conn.execute("ALTER TABLE events ADD COLUMN place TEXT")
        conn.commit()
    # 2026-12-09 第一步：事件身份键。只写不判——本阶段唯一用途是统计「若按 key
    # 归并，会并掉/会拆开多少」，所以老数据（567 条）一律留空，不回填，避免把
    # 历史判定的结果当成观测样本。
    if ecols and "ev_type" not in ecols:
        conn.execute("ALTER TABLE events ADD COLUMN ev_type TEXT")
        conn.execute("ALTER TABLE events ADD COLUMN ev_key TEXT")
        conn.execute("ALTER TABLE events ADD COLUMN ev_place TEXT")
        conn.execute("ALTER TABLE events ADD COLUMN ev_key_parts TEXT")
        conn.execute("ALTER TABLE events ADD COLUMN merge_policy TEXT")
        conn.commit()
    # 2026-12-11：综述类事件标记。「太原多起火灾事故」「近期火灾事故及消防隐患」这类
    # 是若干场事故的合集，不是一场事，跟单场事件并排出现在台账里会让人以为又烧了一场。
    # 标 1 之后只进统计、不进事件台账，仍可在热点/负面里被引用。
    if ecols and "digest" not in ecols:
        conn.execute("ALTER TABLE events ADD COLUMN digest INTEGER DEFAULT 0")
        conn.commit()
    # 2026-12-11：事发时间三列（与 first_day 分离）。老库补列即可，回填见
    # scripts/backfill_occurred.py（LLM/人工认定，允许 unknown）。
    for _c, _t in (("occurred_at", "TEXT"), ("occurred_precision", "TEXT"),
                   ("occurred_src", "TEXT")):
        if ecols and _c not in ecols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {_c} {_t}")
            conn.commit()
    # 2026-12-16：事件级属地（1 太原 / 0 外地 / NULL 未判）。与 posts.is_local 的
    # 区别：那个是帖级正文判定，这个是事件主体在哪。台账据此剔除外地事件——
    # 此前台账每天混进 2~7 条「大同猪肉」「河南滑县食堂」这类非太原事件。
    # 老库不回填：NULL 一律按「未判定」放行，见 scripts/mark_event_scope.py。
    if ecols and "scope" not in ecols:
        conn.execute("ALTER TABLE events ADD COLUMN scope INTEGER")
        conn.commit()
    # 新老库都在这里建索引（SCHEMA 里不能建：老库执行 SCHEMA 时列还不存在）
    if "ev_key" in {r[1] for r in conn.execute("PRAGMA table_info(events)")}:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ev_key ON events(ev_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ev_place ON events(ev_place)")
        conn.commit()
    ocols = {r[1] for r in conn.execute("PRAGMA table_info(event_override)")}
    if ocols and "orig" not in ocols:
        # 2026-12-09：人工改判要能撤销。risk/owner 这类字段 _recompute 根本不动，
        # 只清掉覆盖记录等于把「低」永久写死在库里，所以登记时先记下当时的原值。
        conn.execute("ALTER TABLE event_override ADD COLUMN orig TEXT")
        conn.commit()
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(comment_sentiments)")}
    if ccols and "points" not in ccols:
        # 2026-10-27 P2-2：抽样标注 + 诉求。存量 727 条都是「帖分析搭车」的高赞评论，
        # 回填成 ride 才能让报告把新旧样本分开统计（否则新旧混算，偏倚看不出来）。
        conn.execute("ALTER TABLE comment_sentiments ADD COLUMN points TEXT")
        conn.execute("ALTER TABLE comment_sentiments ADD COLUMN sample_kind TEXT")
        conn.execute("ALTER TABLE comment_sentiments ADD COLUMN source TEXT")
        conn.execute("UPDATE comment_sentiments SET sample_kind='ride', source='ride' "
                     "WHERE source IS NULL")
        conn.commit()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


HASH_MIN_LEN = 20      # 短于此长度的正文不计算指纹：短文本天然撞车（"下雪了""注意安全"）
ARCHIVE_DAYS = 90      # 发布日早于此天数的帖标记 is_archive=1（只打标，不删、不挡入库）


def is_archive(published_at: str | None) -> int:
    """发布日是否超期（2026-12-11）。算不出来的一律 0，宁可漏标不可误标。"""
    from datetime import timedelta
    s = str(published_at or "").strip()
    if len(s) < 10:
        return 0
    try:
        day = datetime.fromisoformat(s[:10])
    except ValueError:
        return 0
    return 1 if day < datetime.now() - timedelta(days=ARCHIVE_DAYS) else 0


def content_fingerprint(content: str | None) -> str | None:
    """正文指纹，用于识别转载/搬运（2026-12-11）。

    先剥 #话题#（微博大量「#话题# + 转发语」结构，不剥会把一堆不同帖算成同指纹），
    再只保留汉字、字母、数字，取前 200 字做 sha1。短于 HASH_MIN_LEN 返回 None。

    只解决「同一段话被多个号搬」这一种重复，不处理近似改写（那需要 simhash）。
    """
    import hashlib
    import re
    text = str(content or "")
    if not text:
        return None
    text = re.sub(r"#[^#]{0,40}#", " ", text)
    text = "".join(ch for ch in text if ch.isalnum())
    if len(text) < HASH_MIN_LEN:
        return None
    return hashlib.sha1(text[:200].encode("utf-8")).hexdigest()[:16]


def insert_post(conn: sqlite3.Connection, p: dict) -> bool:
    cur = conn.execute(
        """INSERT OR IGNORE INTO posts
           (id, platform, keyword, content, nickname, author_hash, url,
            liked_count, comment_count, share_count, published_at, collected_at, raw_json,
            content_hash, is_archive)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (p["id"], p["platform"], p.get("keyword"), p.get("content"), p.get("nickname"),
         p.get("author_hash"), p.get("url"), p.get("liked_count", 0),
         p.get("comment_count", 0), p.get("share_count", 0), p.get("published_at"),
         p.get("collected_at") or now_iso(), p.get("raw_json"),
         p.get("content_hash") or content_fingerprint(p.get("content")),
         is_archive(p.get("published_at"))),
    )
    return cur.rowcount > 0


def bump_post_stats(conn: sqlite3.Connection, p: dict) -> bool:
    """热帖计数回写（2026-09）：重采/再入同一帖时，把互动数单调升到最新快照。

    背景：posts 计数原本冻结在首采时刻（insert_post 用 INSERT OR IGNORE，永不更新），
    「热度 6 的投诉帖后来爆了」报告里也永远是 6。ingest_platform 对重复帖调用本函数：
    任一新值 > 旧值才更新（接口抖动/缺字段带来的 0 不会冲掉已有计数），刷新时刻记入
    stats_refreshed_at；collected_at 首采语义、content/raw_json 原文快照均不触碰
    （铁律 #2/#8 只增不删）。返回是否实际更新了行。
    """
    liked = int(p.get("liked_count") or 0)
    comment = int(p.get("comment_count") or 0)
    share = int(p.get("share_count") or 0)
    if liked <= 0 and comment <= 0 and share <= 0:
        return False
    cur = conn.execute(
        """UPDATE posts
              SET liked_count   = MAX(liked_count, ?),
                  comment_count = MAX(comment_count, ?),
                  share_count   = MAX(share_count, ?),
                  stats_refreshed_at = ?
            WHERE id = ?
              AND (liked_count < ? OR comment_count < ? OR share_count < ?)""",
        (liked, comment, share, now_iso(), p["id"], liked, comment, share))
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


def save_hot_topics(conn: sqlite3.Connection, city: str, fetched_at: str,
                    items: list[dict]) -> int:
    """同城热搜榜快照入库（B 改造：热榜 rank/热度进晚报口径）。

    按 (city, keyword, fetched_at) 去重，返回实际新增行数；重复快照静默忽略。
    """
    n = 0
    for it in items:
        kw = (it.get("keyword") or "").strip()
        if not kw:
            continue
        cur = conn.execute(
            """INSERT OR IGNORE INTO hot_topics
               (city, fetched_at, keyword, topic, rank_no, heat, source, url)
               VALUES (?,?,?,?,?,?,?,?)""",
            (city, fetched_at, kw, it.get("topic") or f"#{kw}#",
             it.get("rank"), it.get("heat"), it.get("source"), it.get("url")))
        n += cur.rowcount
    conn.commit()
    return n


def hot_crawl_seen(conn: sqlite3.Connection, city: str) -> dict[str, dict]:
    """读热榜转采台账 → {keyword: {searches, last_searched, ...}}（P2-1）。"""
    try:
        rows = conn.execute(
            "SELECT * FROM hot_crawl_log WHERE city=?", (city,)).fetchall()
    except sqlite3.OperationalError:      # 老库未迁移
        return {}
    return {r["keyword"]: dict(r) for r in rows}


def hot_crawl_mark(conn: sqlite3.Connection, city: str, keyword: str, level: str,
                   first_seen: str | None, posts_new: int, posts_local: int,
                   best_rank: int | None, searched_at: str | None = None) -> None:
    """记一次话题转采（首次插入 / 之后累计），P2-1。

    幂等口径：searches 只增、posts_new/posts_local 累加（同词多次采到的新帖都算），
    last_searched 取本次、best_rank 取更小者。searched_at 为 None 表示「只登记上榜、
    尚未转采」（首次发现但本次没排进限额时用）。
    """
    from datetime import datetime as _dt
    ts = searched_at or _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    has = conn.execute("SELECT 1 FROM hot_crawl_log WHERE city=? AND keyword=?",
                       (city, keyword)).fetchone()
    if has:
        if searched_at:
            conn.execute(
                """UPDATE hot_crawl_log
                      SET last_searched=?, searches=COALESCE(searches,0)+1,
                          posts_new=COALESCE(posts_new,0)+?,
                          posts_local=COALESCE(posts_local,0)+?,
                          best_rank=MIN(COALESCE(best_rank, 999), COALESCE(?, 999)),
                          level=COALESCE(?, level)
                    WHERE city=? AND keyword=?""",
                (ts, posts_new, posts_local, best_rank, level, city, keyword))
        else:
            conn.execute(
                """UPDATE hot_crawl_log
                      SET best_rank=MIN(COALESCE(best_rank, 999), COALESCE(?, 999)),
                          first_seen=COALESCE(first_seen, ?),
                          level=COALESCE(?, level)
                    WHERE city=? AND keyword=?""",
                (best_rank, first_seen, level, city, keyword))
    else:
        conn.execute(
            """INSERT INTO hot_crawl_log
               (city, keyword, level, first_seen, first_searched, last_searched,
                searches, posts_new, posts_local, best_rank)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (city, keyword, level, first_seen,
             ts if searched_at else None, ts if searched_at else None,
             1 if searched_at else 0, posts_new, posts_local, best_rank))
    conn.commit()
