# -*- coding: utf-8 -*-
"""今日头条搜索采集（无登录态，纯 requests）。

背景（运维笔记 / 2026-08-31）：
    MediaCrawler 无 toutiao 平台（v1.3.4.6，CrawlerFactory 仅 xhs/dy/ks/bili/wb/tieba/zhihu），
    为补足简报头条信源，走 so.toutiao.com 网页搜索 SSR：
    - 搜索结果以 `window.T && (T.qf || T.flow) && (T.qf || T.flow).call(T,{ data: {...} })`
      内嵌 JSON 卡片形式存在于 HTML 中（每卡一块，平衡括号提取）。
    - 无 fe_token / msToken 签名依赖，匿名 UA 即可 200。
    - 搜索质量一般：部分词（尤其 last24h）会混入百度百科式「合成」长文，
      靠应用层 topics 命中规则（必含词 AND 匹配词）自然过滤；入库前按 item_id 去重（db 层 INSERT OR IGNORE）。
    - 只抓文章/图文卡（有 title + open_url/article_url + datetime），不抓评论。

产出：data/social_raw/tt/jsonl/tt_{keyword}_contents.jsonl
（与 MediaCrawler AsyncFileWriter 产物同构，ingest_platform 零分支直接消化）
字段对齐 MediaCrawler schema：note_id / source_keyword / title / content /
nickname / creator_hash / note_url / like_count / comment_count / share_count /
create_time / tt_meta{item_id, read_count, is_video, media_name, group_source, crawl_time}

风控：与 MediaCrawler 同守 logs/.crawl.lock 纪律（collect_social.crawl 统一处理），
      本模块只在搜索请求间加随机 2~4s 间隔、每关键词最多 2 页。
"""
from __future__ import annotations

import html
import json
import random
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from crawl_common import ROOT  # 项目根（RAW 与日志目录派生）

RAW = ROOT / "data" / "social_raw"
LOG_DIR = ROOT / "logs"


class _FileLogger:
    """极简日志：stdout + logs/tt_crawl.log（append，防中文乱码用 utf-8）。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def info(self, msg: str) -> None:
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        print(line)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


LOG = _FileLogger(LOG_DIR / "tt_crawl.log")

# so.toutiao.com 网页搜索（SSR 内嵌卡片）
TT_SEARCH_URL = "https://so.toutiao.com/search"
TT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 每关键词最多翻几页（每页 ~15~20 卡）；2 页足以覆盖 24h 内的本地相关帖
TT_MAX_PAGES = 2
TT_PAGE_COUNT = 15
# 搜索时间窗：last24h 对舆情批次最合适（全量 03:00 跑「昨天」，增量批跑「今天」）
TT_TIME_TYPE = "last24h"

_CARD_MARKER = ".call(T,{ data: "


def _extract_cards(page_text: str) -> list[dict[str, Any]]:
    """从搜索结果 HTML 中提取全部 data 卡片（平衡括号截取 JSON）。"""
    cards: list[dict[str, Any]] = []
    pos = 0
    while True:
        i = page_text.find(_CARD_MARKER, pos)
        if i < 0:
            break
        start = i + len(_CARD_MARKER)
        depth = 0
        in_str = False
        esc = False
        end: int | None = None
        for j in range(start, len(page_text)):
            ch = page_text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j + 1
                    break
        if end is None:
            pos = start
            continue
        try:
            obj = json.loads(page_text[start:end])
            cards.append(obj)
        except Exception:
            pass  # 坏块跳过，不阻断整页
        pos = end
    return cards


def _clean(text: str | None) -> str:
    """去 HTML 转义实体（&amp; &gt; 等）与多余空白。"""
    if not text:
        return ""
    s = html.unescape(text)
    return re.sub(r"\s+", " ", s).strip()


def _to_ts(raw: Any) -> int | None:
    """create_time（秒）→ 毫秒时间戳。"""
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw * 1000)
    if isinstance(raw, str) and raw.isdigit():
        v = int(raw)
        return v * 1000 if v < 10_000_000_000 else v
    return None


def _card_url(card: dict[str, Any]) -> str:
    """取可访问的文章 URL。

    open_url 头条 scheme 包装（article.zlink.toutiao.com 带 app scheme），
    优先 seo_url / source_url / item_source_url（纯净网页链接）。
    """
    for key in ("seo_url", "source_url", "item_source_url"):
        u = card.get(key)
        if isinstance(u, str) and u.startswith("http"):
            return u
    u = card.get("open_url") or card.get("article_url") or ""
    if u.startswith("http"):
        return u
    return ""


def _kw_filename(keyword: str) -> str:
    """文件名净化：空格→下划线（MediaCrawler 的 {keyword}_contents.jsonl 命名同构）。"""
    return keyword.strip().replace(" ", "_")


def _card_to_record(card: dict[str, Any], keyword: str, crawl_time: str) -> dict[str, Any] | None:
    """头条卡片 → 统一 jsonl 记录；无效卡（无标题/无时间/无链接）返回 None。"""
    title = _clean(card.get("title")) or _clean(card.get("abstract"))
    if not title:
        return None
    url = _card_url(card)
    if not url:
        return None
    # 时间：create_time（秒）优先，datetime 字符串兜底
    ts = _to_ts(card.get("create_time"))
    publish_time = str(card.get("datetime") or "")
    if not ts and publish_time:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                ts = int(datetime.strptime(publish_time[: len(fmt) + 6], fmt).timestamp() * 1000)
                break
            except Exception:
                continue
    if not ts:
        return None
    item_id = str(card.get("item_id") or card.get("tag_id") or "")
    if not item_id:
        return None
    title = re.sub(r"^(https?://\S+)\s*$", "", title).strip()
    if not title:
        return None
    url = url.rstrip()
    if url.startswith("http"):
        m = re.search(r"h5_url=([^\s&]+)", url)
        if m:
            try:
                decoded = urllib.parse.unquote(m.group(1))
                if decoded.startswith("http"):
                    url = decoded
            except Exception:
                pass
    # 字段名刻意对齐 MediaCrawler 产物（note_id/nickname/...），让 ingest_platform 的
    # 通用 glob（_contents_ / _comments_）+ _map_post 零分支直接消化。
    return {
        "note_id": item_id,                       # _map_post 用 note_id 作主键
        "source_keyword": keyword,                # _map_post 的 keyword 来源
        "title": title,
        "content": _clean(card.get("abstract")) or title,
        "nickname": _clean(card.get("source") or card.get("media_name")),
        "creator_hash": str(card.get("media_creator_id") or card.get("user_id") or ""),
        "note_url": url,
        "like_count": int(card.get("digg_count") or 0),
        "comment_count": int(card.get("comment_count") or 0),
        "share_count": int(card.get("forward_count") or 0),
        "create_time": publish_time or datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M:%S"),
        "tt_meta": {
            "item_id": item_id,
            "read_count": int(card.get("read_count") or 0),
            "is_video": bool(card.get("has_video")),
            "media_name": _clean(card.get("media_name")),
            "group_source": card.get("group_source"),
            "crawl_time": crawl_time,
        },
    }


def _search_page(keyword: str, offset: int, session: requests.Session) -> list[dict[str, Any]]:
    params = {
        "keyword": quote(keyword), "dvp": "1", "source": "input", "pd": "paper",
        "source_from": "search_logo", "from": "paper", "md": "content",
        "source_time_type": TT_TIME_TYPE, "offset": str(offset), "count": str(TT_PAGE_COUNT),
    }
    headers = {"User-Agent": TT_UA, "Referer": "https://so.toutiao.com/"}
    resp = session.get(TT_SEARCH_URL, params=params, headers=headers, timeout=25)
    resp.raise_for_status()
    return _extract_cards(resp.text)


def crawl_toutiao_search(keyword: str, out_file: Path) -> int:
    """按关键词搜索头条，返回写入的新记录数（同一 keyword 覆盖写，跨关键词去重按 post_id）。"""
    out_file.parent.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 先读已有（跨关键词去重，按 MediaCrawler 同构字段的 note_id）；
    # 首次运行时清理旧版脏数据（title 是 URL、无 item_id 的探测期产物），保证不污染 DB。
    if out_file.exists():
        try:
            old = [json.loads(l) for l in out_file.read_text(encoding="utf-8").splitlines()
                   if l.strip()]
            bad = [o for o in old
                   if (o.get("title") or "").startswith("http") or not o.get("note_id")]
            if bad:
                keep = [o for o in old if o not in bad]
                out_file.write_text(
                    "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in keep),
                    encoding="utf-8")
                LOG.info(f"[tt] 清理脏数据 {len(bad)} 条 → {out_file.name}")
        except Exception:
            pass
    seen: set[str] = set()
    last_stat: dict[str, tuple] = {}   # note_id → 文件内末次记录的 (like, comment, share)
    if out_file.exists():
        for line in out_file.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                nid = str(d.get("note_id"))
                seen.add(nid)
                last_stat[nid] = (int(d.get("like_count") or 0),
                                  int(d.get("comment_count") or 0),
                                  int(d.get("share_count") or 0))
            except Exception:
                pass

    records: list[dict[str, Any]] = []
    bumped = 0
    try:
        for page in range(TT_MAX_PAGES):
            offset = page * TT_PAGE_COUNT
            try:
                cards = _search_page(keyword, offset, session)
            except Exception as e:
                LOG.info(f"[tt] 搜索 {keyword} 第{page + 1}页失败: {e}")
                break
            if not cards:
                break
            added = 0
            for card in cards:
                rec = _card_to_record(card, keyword, crawl_time)
                if not rec:
                    continue
                nid = rec["note_id"]
                cur = (rec["like_count"], rec["comment_count"], rec["share_count"])
                if nid not in seen:
                    records.append(rec)
                    seen.add(nid)
                    last_stat[nid] = cur
                    added += 1
                elif any(c > o for c, o in zip(cur, last_stat.get(nid, (0, 0, 0)))):
                    # 2026-09 计数回写：seen 帖搜到更高互动数 → 追加一行新快照。
                    # 入库端 INSERT OR IGNORE 忽略重复帖行、bump_post_stats 单调升计数。
                    records.append(rec)
                    last_stat[nid] = cur
                    bumped += 1
            if page < TT_MAX_PAGES - 1:
                time.sleep(random.uniform(2, 4))
    finally:
        # 追加写入（保留同文件历史关键词结果，post_id 去重）
        with open(out_file, "a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    if records:
        LOG.info(f"[tt] {keyword} 新增 {len(records) - bumped} 条"
                 f" + 计数快照 {bumped} 条 → {out_file}")
    return len(records)


def crawl_toutiao(keywords: list[str]) -> int:
    """批量关键词采集（collect_social.crawl 的 tt 分支调用）。

    输出文件按 keyword 拆分，命名与 MediaCrawler 一致：
    social_raw/tt/jsonl/tt_{kw}_contents.jsonl → ingest_platform 零分支直接消化。
    """
    out_dir = RAW / "tt" / "jsonl"
    total = 0
    for kw in keywords:
        out_file = out_dir / f"tt_{_kw_filename(kw)}_contents.jsonl"
        total += crawl_toutiao_search(kw, out_file)
        time.sleep(random.uniform(2, 5))  # 关键词间隔（风控）
    return total


# ── TrendRadar 热榜适配 ───────────────────────────────────────────────────────

TR_NEWS_DIR = ROOT / "vendor" / "TrendRadar" / "output" / "news"


def _tr_date_str() -> str:
    """返回今天的日期字符串（TrendRadar 按日期建 db 文件）。"""
    return datetime.now().strftime("%Y-%m-%d")


def crawl_trendradar_toutiao() -> int:
    """从 TrendRadar 的 output/news/{date}.db 读取头条热榜条目，
    写入 social_raw/tt/jsonl/tt_热榜_contents.jsonl（MediaCrawler schema），
    让 ingest_platform 零分支消化。

    与搜索采集互补：搜索抓「太原关键词 24h 内容」，热榜抓「全网头条 Top 热点」。
    INSERT OR IGNORE by note_id 自动去重，重复运行无副作用。
    """
    date_str = _tr_date_str()
    db_path = TR_NEWS_DIR / f"{date_str}.db"
    if not db_path.exists():
        # 尝试前一天（TrendRadar 可能还在跑）
        from datetime import timedelta
        db_path = TR_NEWS_DIR / f"{(datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')}.db"
    if not db_path.exists():
        LOG.info(f"[tt-tr] TrendRadar DB 不存在（{date_str} / 前一日均无），跳过")
        return 0

    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT title, rank, url, first_crawl_time, last_crawl_time, crawl_count "
            "FROM news_items WHERE platform_id='toutiao' ORDER BY crawl_count DESC"
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        LOG.info("[tt-tr] TrendRadar 当日无头条热榜条目，跳过")
        return 0

    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out_file = RAW / "tt" / "jsonl" / "tt_热榜_contents.jsonl"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # 读已有去重
    seen: set[str] = set()
    if out_file.exists():
        for line in out_file.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(str(json.loads(line).get("note_id")))
            except Exception:
                pass

    records: list[dict[str, Any]] = []
    for title, rank, url, first_ct, last_ct, crawl_count in rows:
        if not title or not url:
            continue
        # 用 URL 路径末段做 note_id（热榜条目无独立 item_id）
        # 例: https://www.toutiao.com/trending/7678251470793362985/ → 7678251470793362985
        m = re.search(r"/(\d{5,})/", url)
        item_id = m.group(1) if m else title[:60]
        if item_id in seen:
            continue
        seen.add(item_id)
        # first_crawl_time 是 "HH-MM" 格式（如 "00-30"），拼上今天日期
        publish_time = crawl_time
        try:
            hh, mm = first_ct.split("-")
            publish_time = datetime.now().replace(hour=int(hh), minute=int(mm), second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        records.append({
            "note_id": item_id,
            "source_keyword": "热榜",
            "title": title.strip(),
            "content": title.strip(),
            "nickname": "头条热榜",
            "creator_hash": "",
            "note_url": url,
            "like_count": 0,
            "comment_count": 0,
            "share_count": 0,
            "create_time": publish_time,
            "tt_meta": {
                "item_id": item_id,
                "read_count": 0,
                "is_video": False,
                "media_name": "头条热榜",
                "group_source": f"rank_{rank}",
                "crawl_time": crawl_time,
                "tr_rank": rank,
                "tr_crawl_count": crawl_count,
                "tr_first_crawl": first_ct,
                "tr_last_crawl": last_ct,
            },
        })

    with open(out_file, "a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    LOG.info(f"[tt-tr] TrendRadar 头条热榜新增 {len(records)} 条 → {out_file.name}")
    return len(records)
