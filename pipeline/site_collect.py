# -*- coding: utf-8 -*-
"""官媒直采（2026-11-06）：把本地官媒网站的稿件直接入库。

## 为什么不再只靠社媒

现有采集全部走 MediaCrawler（微博/抖音/头条），数据面有三处结构性缺口：
  ① 官媒首发常在自家网站，社媒转载有时滞、有时根本不转；
  ② 社媒搜索受平台风控与相关性漂移影响（11-06 定向命中率跌破 60% 即此类）；
  ③ 官媒与自媒体的**口径对照**（官媒没报、自媒体在炒 = 风险信号）无法做，
     因为库里只有自媒体一侧。

本模块补上「官媒渠道」，与社媒并列写入 posts（platform='site'），
用 source_id / source_class 区分信源与渠道大类，报告仍综合出。

## 设计要点

- **配置驱动**：源清单在 config/sites.yaml；加站点 = 加一行 + 一个解析函数。
- **幂等**：主键 `site:<source_id>:<url_md5>`，INSERT OR IGNORE；重复跑无副作用，
  不需要拿 logs/.crawl.lock（与 collect_social --ingest-only 同哲学）。
- **属地口径不偷懒**：太原新闻网会转载全国稿（学习新语/联播+…），整站标属地
  会把全国新闻灌进分析链。一律走 crawl_common.is_shudi_text 判定；只有
  `local_policy: always` 的源才强制属地。
- **正文可选**：官媒列表页只有标题；tynews 可抓详情正文（对新入库帖限流抓取）。
  太原广电网是电视稿件，正文是播放器，标题即事件。

## 用法

  python pipeline/site_collect.py --dry-run              # 只看解析结果，不入库
  python pipeline/site_collect.py                        # 全源增量入库
  python pipeline/site_collect.py --sources tynews       # 只跑一个源
  python pipeline/site_collect.py --hours 72 --no-detail # 放宽窗口、不抓正文
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from crawl_common import is_shudi_text  # noqa: E402
from db import get_conn, log_run, now_iso  # noqa: E402

CFG_PATH = ROOT / "config" / "sites.yaml"
LOG_PATH = ROOT / "logs" / "site_collect.log"
# 并发互斥（2026-12-08）：实测 12-07 10:00 与 12-08 08:00 各有两个实例同时起跑
# （08:00:00 / 08:00:02 两个进程交错写同一份日志，一个新增 40 条一个新增 0 条）。
# 幂等 INSERT OR IGNORE 兜得住数据，但请求量翻倍、日志互相打乱。与社媒批次不共用
# logs/.crawl.lock（官媒与它们解耦，不能因为跑批就让官媒停摆），单开一把短锁。
SITE_LOCK = ROOT / "logs" / ".site.lock"
SITE_LOCK_STALE_HOURS = 1.5   # 单轮实测 ~40s，1.5h 足够兜住卡死
# 真正互斥靠这把 OS 文件锁（2026-12-08）：标记文件 + O_EXCL 仍有「两个实例同时
# 走接管分支」的窗口，msvcrt.locking 是内核锁，进程在跑就一定抢不到。
SITE_FLOCK = ROOT / "logs" / ".site.flock"
_site_flock_handle = None
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
TIME_FMT = "%Y-%m-%d %H:%M:%S"


# ─────────────────────────── 工具 ───────────────────────────

def log(msg: str) -> None:
    line = f"[{datetime.now().strftime(TIME_FMT)}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def clean(text: str) -> str:
    """去标签残留/实体/全角空格，压成单行。"""
    if not text:
        return ""
    s = html_lib.unescape(text)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("\u3000", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def canon_url(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}{u.path}".lower()


def make_id(source_id: str, url: str) -> str:
    """稳定主键：同一 URL 永远同一 id（忽略 query 抖动）。"""
    return f"site:{source_id}:{hashlib.md5(canon_url(url).encode('utf-8')).hexdigest()[:12]}"


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    # 站点均为国内公开页面，显式绕开本机代理（代理 127.0.0.1:64454 时常 502）
    s.trust_env = False
    return s


# ─────────────────────────── 解析器 ───────────────────────────

def parse_tynews(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """太原新闻网：滚动列表（有时间）+ 首页版块（无时间，抓详情补）。

    列表项形态：
      <a class="link" href="http://qx.tynews.com.cn/system/2026/11/06/031089544.shtml">
        <div class="abox"><h4>标题</h4>
          <p class="time domPC"><span>2026-11-06 10:22:00　[热点关注]　太原晚报　李晓琳</span></p>

    为什么要首页补：滚动列表实测每天只有 3~7 条（只挂热点/新闻纵横），而首页
    「太原新闻/社会新闻/热点聚焦」版块有 30~50 条。首页链接不带时间，改抓详情页
    （一次请求同时拿时间+来源+正文），且只对库里没有的 URL 抓，日常增量很小。
    """
    r = sess.get(cfg["url"], timeout=30)
    r.encoding = cfg.get("encoding") or r.apparent_encoding or "utf-8"
    h = r.text
    items: list[dict] = []
    seen: set[str] = set()
    for m in re.finditer(r'<a class="link" href="([^"]+)"[^>]*>(.*?)</a>', h, re.S):
        href, body = m.group(1), m.group(2)
        tm = re.search(r"<h4>(.*?)</h4>", body, re.S)
        if not tm:
            continue
        title = clean(tm.group(1))
        if len(title) < 6:
            continue
        span = re.search(r"<span>(.*?)</span>", body, re.S)
        pub, channel, media = None, "", cfg["name"]
        if span:
            raw = clean(span.group(1))
            dm = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", raw)
            pub = dm.group(1) if dm else None
            parts = [p for p in re.split(r"[\[\]]", raw) if p.strip()]
            # parts ≈ ['2026-11-06 10:22:00 ', '热点关注', ' 太原晚报 李晓琳']
            if len(parts) >= 2:
                channel = parts[1].strip()
            if len(parts) >= 3:
                tail = parts[2].replace(raw[:19], "").strip()
                media = tail.split(" ")[0] if tail else cfg["name"]
        if not pub:
            continue
        url = urljoin(cfg["url"], href)
        key = canon_url(url)
        if key in seen:
            continue
        seen.add(key)
        items.append({
            "title": title,
            "url": url,
            "published_at": pub,
            "channel": channel or "滚动列表",
            "media": media or cfg["name"],
        })

    # ── 首页补全 ──
    home = cfg.get("home_url")
    if home:
        try:
            hp = sess.get(home, timeout=30)
            hp.encoding = cfg.get("encoding") or hp.apparent_encoding or "utf-8"
            budget = int(cfg.get("home_detail_budget") or 40)
            for m in re.finditer(
                    r'href="((?:https?://[^"]*)?/system/\d{4}/\d{2}/\d{2}/\d+\.shtml)"'
                    r'[^>]*?(?:title="([^"]*)")?[^>]*>(.*?)</a>', hp.text, re.S):
                href, title_attr, text = m.group(1), m.group(2), clean(m.group(3))
                url = urljoin(home, href)
                key = canon_url(url)
                if key in seen:
                    continue
                iid = make_id(cfg["source_id"], url)
                # 库里已有 = 以前采过，不再抓详情；本轮重复链接也跳过
                if iid in known_ids:
                    seen.add(key)
                    continue
                if budget <= 0:
                    break
                art = fetch_tynews_article(sess, url)
                budget -= 1
                time.sleep(0.6)
                if not art or not art.get("published_at"):
                    seen.add(key)
                    continue
                seen.add(key)
                items.append({
                    "title": art.get("title") or title_attr or text,
                    "url": url,
                    "published_at": art["published_at"],
                    "channel": "首页",
                    "media": art.get("media") or cfg["name"],
                    "detail": art.get("detail") or "",
                    "detail_fetched": True,
                })
        except Exception as e:  # noqa: BLE001
            log(f"[warn] {cfg['source_id']} 首页补全失败（不影响列表结果）: {e}")
    return items


def parse_sxtygdy(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """太原广电网（华云 CMS）JSON 接口，按 catalogs 逐栏目抓。

    POST /cmsback/api/article/findPage  header: tenantId
    body: {catalogId, pageSize, page, status:30}
    """
    items: list[dict] = []
    for cat in (cfg.get("catalogs") or [{"id": (cfg.get("params") or {}).get("catalogId", "1230"),
                                         "name": "新闻"}]):
        body = dict(cfg.get("params") or {})
        body["catalogId"] = str(cat["id"])
        body.setdefault("status", "30")
        body.setdefault("page", 1)
        try:
            r = sess.post(cfg["url"], json=body, headers=cfg.get("headers") or {}, timeout=30)
            r.raise_for_status()
            data = r.json()
        except Exception as e:  # noqa: BLE001
            log(f"[warn] sxtygdy catalog {cat['id']} 抓取失败: {e}")
            continue
        records = ((data.get("data") or {}).get("pageRecords")) or []
        for rec in records:
            title = clean(rec.get("title") or "")
            url = rec.get("url") or rec.get("h5Url") or ""
            pub = (rec.get("publishDate") or "").strip()
            if len(title) < 6 or not url or not pub:
                continue
            items.append({
                "title": title,
                "url": url,
                "published_at": pub[:19],
                "channel": cat.get("name") or rec.get("catalogName") or "",
                "media": cfg["name"],
                "summary": clean(rec.get("summary") or ""),
            })
    return items


def parse_cnr(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """央广网山西频道（2026-11-06）：静态频道页，GB18030。

    列表项形态（每页约 15 条，按频道 path 区分）：
      <div class="item url_http">
        <a href="https://www.cnr.cn/sx/yw/20261106/t20261106_527863921.shtml">
          <span class="text kuaixun"><strong>标题</strong><em>摘要</em></span>
          <span class="publishTime">2026-11-06  09:10</span>
        </a></div>

    为什么不用首页：首页只有头条 + 焦点图（8~10 条，且无统一时间），
    频道页才是完整列表，且带精确发布时间。
    """
    items: list[dict] = []
    enc = cfg.get("encoding") or "gb18030"
    for ch in (cfg.get("channels") or [{"path": "yw", "name": "要闻"}]):
        url = cfg["base_url"].rstrip("/") + "/" + ch["path"].strip("/") + "/index.html"
        try:
            r = sess.get(url, timeout=30)
            r.encoding = enc
            h = r.text
        except Exception as e:  # noqa: BLE001
            log(f"[warn] cnrsx 频道 {ch['name']} 抓取失败: {e}")
            continue
        n0 = len(items)
        for m in re.finditer(r'<div class="item[^"]*"[^>]*>(.*?)</div>', h, re.S):
            seg = m.group(1)
            lm = re.search(r'href="([^"]+)"', seg)
            tm = re.search(r"<strong>(.*?)</strong>", seg, re.S)
            pm = re.search(r'<span class="publishTime">\s*([\d\-: ]+?)\s*</span>', seg)
            if not (lm and tm and pm):
                continue
            title = clean(tm.group(1))
            if len(title) < 6:
                continue
            pub = pm.group(1).strip()
            # '2026-11-06  09:10' → '2026-11-06 09:10:00'
            dm = re.match(r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}):(\d{2})", pub)
            if not dm:
                continue
            pub = f"{dm.group(1)} {int(dm.group(2)):02d}:{dm.group(3)}:00"
            em = re.search(r"<em>(.*?)</em>", seg, re.S)
            items.append({
                "title": title,
                "url": urljoin(url, lm.group(1)),
                "published_at": pub,
                "channel": ch.get("name") or "",
                "media": cfg["name"],
                "summary": clean(em.group(1)) if em else "",
            })
        log(f"[cnrsx] {ch['name']} 解析 {len(items) - n0} 条")
    return items


def parse_xhsx(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """新华网山西频道（2026-11-06）：列表页 `data-pubtime` + 首页 h3 补全。

    列表项形态：
      <li data-pubtime="2026-11-05 11:07:06">
        <a href="../20261105/xxx/c.html">标题</a></li>

    首页 h3 链接不带时间（但 URL 路径含日期），补全时抓详情页取精确时间 + 正文，
    只对新 URL 抓、单轮有预算（与太原新闻网首页补全同策略）。
    """
    items: list[dict] = []
    for ch in (cfg.get("channels") or []):
        url = cfg["base_url"].rstrip("/") + "/" + ch["path"].strip("/") + "/index.htm"
        try:
            r = sess.get(url, timeout=30)
            r.encoding = cfg.get("encoding") or "utf-8"
            h = r.text
        except Exception as e:  # noqa: BLE001
            log(f"[warn] xhsx 频道 {ch['name']} 抓取失败: {e}")
            continue
        n0 = len(items)
        for m in re.finditer(r'<li[^>]*data-pubtime="([^"]+)"[^>]*>(.*?)</li>', h, re.S):
            pub = m.group(1).strip()[:19]
            am = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', m.group(2), re.S)
            if not am:
                continue
            title = clean(am.group(2))
            if len(title) < 6 or not pub:
                continue
            items.append({
                "title": title,
                "url": urljoin(url, am.group(1)),
                "published_at": pub,
                "channel": ch.get("name") or "",
                "media": cfg["name"],
            })
        log(f"[xhsx] {ch['name']} 解析 {len(items) - n0} 条")

    # ── 首页补全（h3 链接，无时间）──
    home = cfg.get("home_url")
    if not home:
        return items
    seen = {canon_url(it["url"]) for it in items}
    try:
        hp = sess.get(home, timeout=30)
        hp.encoding = cfg.get("encoding") or "utf-8"
        budget = int(cfg.get("home_detail_budget") or 25)
        for m in re.finditer(
                r'<h3[^>]*>\s*<a href="([^"]*/(\d{8})/[0-9a-f]+/c\.html)"[^>]*>(.*?)</a>',
                hp.text, re.S):
            href, ymd, text = m.group(1), m.group(2), clean(m.group(3))
            url = urljoin(home, href)
            key = canon_url(url)
            if key in seen:
                continue
            seen.add(key)
            if make_id(cfg["source_id"], url) in known_ids:
                continue
            if budget <= 0 or len(text) < 6:
                continue
            art = fetch_xhsx_article(sess, url)
            budget -= 1
            time.sleep(0.6)
            if not art.get("published_at"):
                continue
            items.append({
                "title": art.get("title") or text,
                "url": url,
                "published_at": art["published_at"],
                "channel": "首页",
                "media": art.get("media") or cfg["name"],
                "detail": art.get("detail") or "",
                "detail_fetched": True,
            })
    except Exception as e:  # noqa: BLE001
        log(f"[warn] xhsx 首页补全失败（不影响列表结果）: {e}")
    return items


def parse_people(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """人民网山西频道（2026-11-06 补入央媒档）：频道页列表 + 详情补时刻。

    列表项形态（频道页 GB/189130/index.html 等，每页 40~50 条）：
      <li><a href='/n2/2026/1105/c189130-41742290.html' target=_blank>标题</a>
          <em>2026-11-05</em></li>

    只有日期、没有时刻，所以先按 00:00 入库（窗口判定走日期兜底，见 run_source），
    再对库中没有的 URL 抓详情页，用 <b id="newstime">2026年11月05日08:47</b> 修正到分钟。
    「看山西」频道（189134）是人民日报记者报道山西的专栏，是「央媒看太原」的核心一路。
    """
    items: list[dict] = []
    base = cfg["base_url"].rstrip("/")
    for ch in (cfg.get("channels") or []):
        url = f"{base}/{ch['path'].strip('/')}/index.html"
        try:
            r = sess.get(url, timeout=30)
            r.encoding = cfg.get("encoding") or "utf-8"
            h = r.text
        except Exception as e:  # noqa: BLE001
            log(f"[warn] rmx 频道 {ch['name']} 抓取失败: {e}")
            continue
        n0 = len(items)
        pat = (r"<li><a href='([^']+)'[^>]*>(.*?)</a>\s*"
               r"<em>(\d{4}-\d{2}-\d{2})</em></li>")
        for m in re.finditer(pat, h, re.S):
            href, raw_title, date = m.group(1), m.group(2), m.group(3)
            title = clean(raw_title)
            if len(title) < 6:
                continue
            items.append({
                "title": title,
                "url": urljoin(url, href.strip()),
                "published_at": f"{date} 00:00:00",
                "channel": ch.get("name") or "",
                "media": cfg["name"],
                "date_only": True,
            })
        log(f"[rmx] {ch['name']} 解析 {len(items) - n0} 条")
    return items


def parse_chinanews(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """中新网山西「即时新闻」（2026-11-06 补入央媒档）：整页铺开历史，按窗口筛。

    列表项形态（/list/jishi.html 一页含全部历史，实测 600+ 条）：
      <li><a href="/news/2026/1106/252376.html" >标题</a>
          <div class="source">来源：中国新闻网</div>
          <div class="date">2026年11月6日</div></li>

    日期只到天；详情页 <div class="article_time fl">2026年11月06日 10:49</div> 有分钟。
    因为列表页本身就带「来源」，即使不抓详情也能判断是中新社原创还是转载。
    """
    r = sess.get(cfg["url"], timeout=40)
    r.encoding = cfg.get("encoding") or "gb18030"
    h = r.text
    items: list[dict] = []
    pat = (r'<li><a href="(/news/\d{4}/\d{4}/\d+\.html)"[^>]*>(.*?)</a>'
           r'\s*<div class="source">(.*?)</div>'
           r'\s*<div class="date">(\d{4})年(\d{1,2})月(\d{1,2})日</div>')
    for m in re.finditer(pat, h, re.S):
        href, raw_title, raw_src, y, mo, d = m.groups()
        title = clean(raw_title)
        if len(title) < 6:
            continue
        media = re.sub(r"^来源[：:]", "", clean(raw_src)).strip() or cfg["name"]
        # 中新网山西的列表页统一写「来源：中国新闻网」，详情页写「中新网山西」，
        # 那都是本站而非转载；保留原值会让报告标成「（转中国新闻网）」的假转载。
        if re.sub(r"[·\s]", "", media) in ("中国新闻网", "中新网", "中新社",
                                           "中国新闻社", "中新网山西"):
            media = cfg["name"]
        items.append({
            "title": title,
            "url": urljoin(cfg["base_url"], href),
            "published_at": f"{int(y):04d}-{int(mo):02d}-{int(d):02d} 00:00:00",
            "channel": "即时新闻",
            "media": media,
            "date_only": True,
        })
    log(f"[zwsx] 即时新闻 解析 {len(items)} 条")
    return items


def parse_sxrb(cfg: dict, sess: requests.Session, known_ids: set[str]) -> list[dict]:
    """山西新闻网（山西日报社，2026-11-06 补入省媒档）：频道页 + 分页。

    列表项形态（col45.html / col45_2.html …）：
      <dl class="noImg"><dd>
        <div class="n-title"><a href="…/c277117.html">标题</a></div>
        <div class="n-info">摘要…</div>
        <div class="n-time"><span></span><span>长治日报 &nbsp; 2026-11-06</span></div>
      </dd></dl>

    n-time 里同时给出「首发媒体 + 日期」，正好用来做 tier 分档：
    《山西日报》《山西晚报》→ 省媒，各市党报 → 市媒，人民日报/新华社 → 央媒。
    所以本源的 media 不是站名而是首发报纸，报告里的「转XX」才有意义。
    """
    items: list[dict] = []
    base = cfg["base_url"].rstrip("/")
    pages = max(1, int(cfg.get("max_pages") or 1))
    for ch in (cfg.get("channels") or []):
        col = ch["path"].strip("/")
        ch_start = len(items)
        for page in range(1, pages + 1):
            url = f"{base}/{col}.html" if page == 1 else f"{base}/{col}_{page}.html"
            try:
                r = sess.get(url, timeout=30)
                r.encoding = cfg.get("encoding") or "utf-8"
                h = r.text
            except Exception as e:  # noqa: BLE001
                log(f"[warn] sxrb {ch['name']} 第{page}页抓取失败: {e}")
                break
            n0 = len(items)
            for blk in re.finditer(r'<dl class="(?:noImg|hasImg)">(.*?)</dl>', h, re.S):
                seg = blk.group(1)
                am = re.search(r'<div class="n-title">\s*<a href="([^"]+)"[^>]*>(.*?)</a>',
                               seg, re.S)
                if not am:
                    continue
                title = clean(am.group(2))
                if len(title) < 6:
                    continue
                im = re.search(r'<div class="n-info">(.*?)</div>', seg, re.S)
                tm = re.search(r"<div class=\"n-time\">\s*<span>.*?</span>\s*"
                               r"<span>(.*?)</span>", seg, re.S)
                media, date = cfg["name"], None
                if tm:
                    nt = clean(tm.group(1))            # '长治日报   2026-11-06'
                    dm = re.search(r"(\d{4}-\d{2}-\d{2})", nt)
                    date = dm.group(1) if dm else None
                    media = clean(re.sub(r"\d{4}-\d{2}-\d{2}.*$", "", nt)) or cfg["name"]
                if not date:
                    continue
                items.append({
                    "title": title,
                    "url": urljoin(base, am.group(1).strip()),
                    "published_at": f"{date} 00:00:00",
                    "channel": ch.get("name") or "",
                    "media": media,
                    "summary": clean(im.group(1)) if im else "",
                    "date_only": True,
                })
            if len(items) == n0:                   # 该频道已无下一页
                break
            time.sleep(0.4)
        log(f"[sxrb] {ch['name']} 解析 {len(items) - ch_start} 条")
    return items


PARSERS = {
    "tynews_list": parse_tynews,
    "sxtygdy_api": parse_sxtygdy,
    "cnr_channels": parse_cnr,
    "xhsx_list": parse_xhsx,
    "people_channels": parse_people,
    "chinanews_list": parse_chinanews,
    "sxrb_list": parse_sxrb,
}


# ─────────────────────────── 正文 ───────────────────────────

def fetch_tynews_article(sess: requests.Session, url: str) -> dict:
    """抓太原新闻网详情页：一次请求同时取「时间 + 来源 + 正文」。

    详情页头信息形态：
      <span>来源：<a>太原晚报</a></span><span>作者：…</span>
      <span>2026年11月06日 07:15</span>
    正文：<div id="article"><div class="article"><div class="content"><p>…</p>
    失败返回 {}（调用方降级为标题）。
    """
    try:
        r = sess.get(url, timeout=20)
        r.encoding = "utf-8"
        h = r.text
        out: dict = {}
        t = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})", h)
        if t:
            out["published_at"] = (f"{int(t.group(1)):04d}-{int(t.group(2)):02d}-"
                                   f"{int(t.group(3)):02d} {int(t.group(4)):02d}:{t.group(5)}:00")
        m = re.search(r"来源[：:]\s*<a[^>]*>(.*?)</a>", h, re.S)
        if m:
            out["media"] = clean(m.group(1))
        tt = re.search(r'<h1 class="title">(.*?)</h1>', h, re.S)
        if tt:
            out["title"] = clean(tt.group(1))
        i = h.find('<div class="content">')
        if i >= 0:
            seg = h[i:i + 40000]
            for marker in ("<!--文章正文结束-->", '<div class="share', "<!-- 正文结束"):
                j = seg.find(marker)
                if j > 0:
                    seg = seg[:j]
                    break
            ps: list[str] = []
            for p in re.findall(r"<p[^>]*>(.*?)</p>", seg, re.S):
                s = clean(p)
                if len(s) >= 8 and not re.match(r"^(责任编辑|编辑|来源|分享|扫一扫)", s):
                    ps.append(s)
            out["detail"] = "\n".join(ps)[:2500]
        return out
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 正文抓取失败 {url} -> {e}")
        return {}


def fetch_cnr_article(sess: requests.Session, url: str, enc: str = "gb18030") -> dict:
    """央广网稿件详情：正文在 div.article-content，来源在「来源：太原日报」。

    列表页已给精确时间，这里只补正文与转载来源（央媒常转市媒稿，来源字段
    对「谁在首发」的判断有用，写入 posts.nickname）。
    """
    try:
        r = sess.get(url, timeout=20)
        r.encoding = enc
        h = r.text
        out: dict = {}
        m = re.search(r"来源[：:]\s*([^<\s]{2,20})", h)
        if m:
            out["media"] = clean(m.group(1))
        i = h.find('class="article-content"')
        if i >= 0:
            seg = h[i:i + 40000]
            for marker in ('<div class="article-comps', "<!-- 正文结束", 'class="editor"'):
                j = seg.find(marker)
                if j > 0:
                    seg = seg[:j]
                    break
            ps = []
            for p in re.findall(r"<p[^>]*>(.*?)</p>", seg, re.S):
                s = clean(p)
                if len(s) >= 8 and not re.match(r"^(责任编辑|编辑|来源|分享|扫一扫)", s):
                    ps.append(s)
            out["detail"] = "\n".join(ps)[:2500]
        return out
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 央广网正文抓取失败 {url} -> {e}")
        return {}


def fetch_xhsx_article(sess: requests.Session, url: str) -> dict:
    """新华网山西稿件详情：时间/标题/来源/正文。

    详情页形态：
      <div class="info"> 2026-11-05 11:07:06 <span> 来源：运城日报
      <h1>…</h1>
      <div id="detail"> <p>…</p>
    """
    try:
        r = sess.get(url, timeout=20)
        r.encoding = "utf-8"
        h = r.text
        out: dict = {}
        t = re.search(r'<div class="info">\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})', h)
        if t:
            out["published_at"] = re.sub(r"\s+", " ", t.group(1))
        tt = re.search(r"<h1[^>]*>\s*(?:<span[^>]*>)?(.*?)(?:</span>)?\s*</h1>", h, re.S)
        if tt:
            out["title"] = clean(tt.group(1))
        m = re.search(r"来源[：:]\s*([^<\s]{2,20})", h)
        if m:
            out["media"] = clean(m.group(1))
        i = h.find('<div id="detail"')
        if i >= 0:
            seg = h[i:i + 40000]
            ps = []
            for p in re.findall(r"<p[^>]*>(.*?)</p>", seg, re.S):
                s = clean(p)
                if len(s) >= 8 and not re.match(r"^(责任编辑|编辑|来源|分享|扫一扫)", s):
                    ps.append(s)
            out["detail"] = "\n".join(ps)[:2500]
        return out
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 新华网正文抓取失败 {url} -> {e}")
        return {}


def _paragraphs(seg: str, limit: int = 2500) -> str:
    """从一段 HTML 里抽正文段落；过滤版权/编辑署名等噪声行。"""
    ps: list[str] = []
    for p in re.findall(r"<p[^>]*>(.*?)</p>", seg, re.S):
        s = clean(p)
        if len(s) >= 8 and not re.match(
                r"^(责任编辑|编辑|来源|分享|扫一扫|原标题|【纠错】|上一篇|下一篇)", s):
            ps.append(s)
    return "\n".join(ps)[:limit]


def fetch_people_article(sess: requests.Session, url: str) -> dict:
    """人民网山西稿件详情：标题/精确时间/来源/正文。

    详情页形态：
      <h1 id="newstit">晋祠难老泉水位创复流以来新高</h1>
      <b id="newstime">2026年11月05日08:47</b> | 来源：<a …>山西日报</a>
      <div id="rm_txt_zw"> <p>…</p>
    """
    try:
        r = sess.get(url, timeout=20)
        r.encoding = "utf-8"
        h = r.text
        out: dict = {}
        t = re.search(r'id="newstime">\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*'
                      r'(\d{1,2}):(\d{2})', h)
        if t:
            out["published_at"] = (f"{int(t.group(1)):04d}-{int(t.group(2)):02d}-"
                                   f"{int(t.group(3)):02d} {int(t.group(4)):02d}:"
                                   f"{t.group(5)}:00")
        tt = re.search(r'<h1 id="newstit">(.*?)</h1>', h, re.S)
        if tt:
            out["title"] = clean(tt.group(1))
        m = re.search(r"来源[：:]\s*<a[^>]*>\s*(.*?)\s*</a>", h, re.S)   # 只认 <a> 链接：
        if m:                                                          # meta 里也有「来源：…」
            out["media"] = clean(m.group(1))[:20]                      # 直接抓会带出 '">' 尾巴
        i = h.find('<div id="rm_txt_zw"')
        if i >= 0:
            out["detail"] = _paragraphs(h[i:i + 40000])
        return out
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 人民网正文抓取失败 {url} -> {e}")
        return {}


def fetch_chinanews_article(sess: requests.Session, url: str) -> dict:
    """中新网山西稿件详情：时间/来源/正文。

    详情页形态：
      <div class="article_m_title">标题</div>
      <div class="article_time fl">2026年11月06日 10:49</div>
      <div class="article_source fl">来源：中国新闻网</div>
      <div class="article_content"> <p>…</p>
    """
    try:
        r = sess.get(url, timeout=20)
        r.encoding = "gb18030"
        h = r.text
        out: dict = {}
        t = re.search(r'class="article_time[^"]*">\s*(\d{4})年(\d{1,2})月(\d{1,2})日'
                      r'\s*(\d{1,2}):(\d{2})', h)
        if t:
            out["published_at"] = (f"{int(t.group(1)):04d}-{int(t.group(2)):02d}-"
                                   f"{int(t.group(3)):02d} {int(t.group(4)):02d}:"
                                   f"{t.group(5)}:00")
        tt = re.search(r'class="article_m_title">(.*?)</div>', h, re.S)
        if tt:
            out["title"] = clean(tt.group(1))
        m = re.search(r'class="article_source[^"]*">\s*来源[：:]\s*([^<]{2,20})', h)
        if m:
            out["media"] = clean(m.group(1))
        i = h.find('class="article_content"')
        if i >= 0:
            out["detail"] = _paragraphs(h[i:i + 40000])
        return out
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 中新网正文抓取失败 {url} -> {e}")
        return {}


def fetch_sxrb_article(sess: requests.Session, url: str) -> dict:
    """山西新闻网稿件详情：精确时间/来源/正文。

    详情页形态：
      <h1>太原市近期将有雨雪大风降温</h1>
      <span>时间：2026-11-06 11:44:41</span> <span>来源：太原日报</span>
      <div class="detail-d"><!--enpcontent--><p>…</p><!--/enpcontent-->
    """
    try:
        r = sess.get(url, timeout=20)
        r.encoding = "utf-8"
        h = r.text
        out: dict = {}
        t = re.search(r"时间[：:]\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", h)
        if t:
            out["published_at"] = re.sub(r"\s+", " ", t.group(1))
        tt = re.search(r'<div class="detail-h">\s*<h1>(.*?)</h1>', h, re.S)
        if tt:
            out["title"] = clean(tt.group(1))
        m = re.search(r"来源[：:]\s*([^<\s]{2,20})", h)
        if m:
            out["media"] = clean(m.group(1))
        i = h.find('<div class="detail-d">')
        if i >= 0:
            seg = h[i:i + 40000]
            j, k = seg.find("<!--enpcontent-->"), seg.find("<!--/enpcontent-->")
            if j >= 0 and k > j:
                seg = seg[j:k]
            out["detail"] = _paragraphs(seg)
        return out
    except Exception as e:  # noqa: BLE001
        log(f"[warn] 山西新闻网正文抓取失败 {url} -> {e}")
        return {}


def tier_from_media(media: str, default: str) -> str:
    """按稿件「来源」媒体判档（2026-11-06）：一站聚合多家报纸时用。

    山西新闻网同一列表里既有《山西日报》《山西晚报》，也有「长治日报」「太原日报」
    这类市媒稿。整站标省媒会让省媒口径虚高、市媒来源消失，所以按来源再分一档：
      央媒（人民日报/新华社/央广/中新社…）> 省媒（山西日报报系）> 市媒（XX日报/融媒/电视台）
    判不出（来源即站名/为空）时回落配置里的默认档。
    """
    s = (media or "").strip()
    if not s:
        return default
    # 先判省媒：「山西经济日报」含「经济日报」，若先跑央媒词会被误判成央媒。
    provincial = ("山西日报", "山西晚报", "山西经济日报", "山西新闻网", "山西云媒体",
                  "山西发布", "山西广播电视台", "山西卫视", "山西青年报", "三晋都市报",
                  "山西法制报", "山西农民报", "山西画报")
    if any(k in s for k in provincial):
        return "省媒"
    central = ("人民日报", "人民网", "新华社", "新华网", "新华每日电讯", "央广网", "央视",
               "中央电视台", "中央广播电视总台", "中国新闻网", "中新社", "中国新闻社",
               "光明日报", "经济日报", "中国日报", "中国青年报", "求是", "半月谈",
               "中央纪委", "国家监委", "中央政法委")
    if any(k in s for k in central):
        return "央媒"
    if re.search(r"(日报|晚报|晨报|商报|时报|导报|融媒|融媒体|电视台|广播电视台|"
                 r"新闻网|传媒|发布|广电)", s):
        return "市媒"
    return default


DETAILS = {
    "tynews_list": lambda s, u: fetch_tynews_article(s, u).get("detail", ""),
    # 央媒两个源返回完整 dict：详情页的「来源」常是市媒（央媒转载），
    # 写入 nickname 后可区分「央媒原创」与「央媒转载市媒稿」。
    "cnr_channels": fetch_cnr_article,
    "xhsx_list": fetch_xhsx_article,
    "people_channels": fetch_people_article,
    "chinanews_list": fetch_chinanews_article,
    # 山西新闻网：详情页来源同时决定 tier（省报系/市报系/央媒），必须抓。
    "sxrb_list": fetch_sxrb_article,
}


# ─────────────────────────── 入库 ───────────────────────────

def sync_sources(conn, sources: list[dict]) -> None:
    for s in sources:
        conn.execute(
            """INSERT INTO sources
                 (source_id, name, org, source_class, tier, type, url, enabled, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_id) DO UPDATE SET
                 name=excluded.name, org=excluded.org,
                 source_class=excluded.source_class, tier=excluded.tier,
                 type=excluded.type, url=excluded.url,
                 enabled=excluded.enabled, updated_at=excluded.updated_at""",
            (s["source_id"], s["name"], s.get("org"), s["source_class"], s.get("tier"),
             s.get("type"), s.get("url"), 1 if s.get("enabled", True) else 0, now_iso()))
    conn.commit()


def strip_dateline(text: str) -> str:
    """剥离稿件电头，避免「新华网太原11月4日电」把外地稿判成太原属地。

    央媒地方频道的电头统一发稿地是省会（太原），但稿件内容可能是晋城/运城的。
    电头只是「记者从哪发稿」，不是报道对象 —— 判属地前先摘掉。
    """
    if not text:
        return ""
    s = text
    # 新华网太原11月4日电（王亮） / 央广网太原11月5日消息（记者…）
    s = re.sub(r"(?:新华网|央广网|人民网|中国新闻网|中新网|光明网|经济日报|中国日报|"
               r"央视新闻|新华社|中新社|本报)\s*太原\s*\d{1,2}月\d{1,2}日\s*"
               r"(?:电|消息|报道)?\s*(?:[（(][^）)]{0,20}[）)])?", " ", s)
    # 太原11月4日电（记者 …）
    s = re.sub(r"太原\s*\d{1,2}月\d{1,2}日\s*电\s*(?:[（(][^）)]{0,20}[）)])?", " ", s)
    return s


def is_local_site(content: str, cfg: dict) -> int:
    """站点稿属地判定：local_policy=always 直接属地；strip_dateline 先剥电头。"""
    if cfg.get("local_policy") == "always":
        return 1
    text = strip_dateline(content) if cfg.get("strip_dateline") else content
    return 1 if is_shudi_text(text) else 0


def item_tier(item: dict, cfg: dict) -> str:
    """本条稿件归属哪一档：开启 tier_by_media 时按来源媒体判，否则用信源档。"""
    default = cfg.get("tier") or ""
    if cfg.get("tier_by_media"):
        return tier_from_media(item.get("media") or "", default)
    return default


def insert_item(conn, item: dict, cfg: dict) -> bool:
    content = item["title"]
    if item.get("summary"):
        content += "\n" + item["summary"]
    if item.get("detail"):
        content += "\n" + item["detail"]
    if cfg.get("local_policy") == "always":
        is_local = 1
    else:
        is_local = is_local_site(content, cfg)
    tier = item_tier(item, cfg)
    raw = {
        "source_id": cfg["source_id"],
        "source_name": cfg["name"],
        "tier": tier,
        "channel": item.get("channel"),
        "media": item.get("media"),
        "published_at": item["published_at"],
        "has_detail": bool(item.get("detail")),
        "time_est": bool(item.get("date_only")),
    }
    cur = conn.execute(
        """INSERT OR IGNORE INTO posts
             (id, platform, keyword, content, nickname, author_hash, url,
              liked_count, comment_count, share_count, published_at, collected_at,
              raw_json, is_local, source_id, source_class, source_tier)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (item["id"], "site", None, content, item.get("media") or cfg["name"], None,
         item["url"], 0, 0, 0, item["published_at"], now_iso(),
         json.dumps(raw, ensure_ascii=False), is_local,
         cfg["source_id"], cfg["source_class"], tier))
    return cur.rowcount > 0


# ─────────────────────────── 主流程 ───────────────────────────

def run_source(conn, cfg: dict, sess: requests.Session, hours: int,
               max_detail: int, no_detail: bool, dry: bool, limit: int) -> dict:
    sid = cfg["source_id"]
    stat = {"source": sid, "fetched": 0, "kept": 0, "new": 0, "local": 0, "detail": 0}
    parser = PARSERS.get(cfg["type"])
    if not parser:
        log(f"[skip] {sid}: 未知 type={cfg['type']}")
        return stat

    try:
        known_ids = {r[0] for r in conn.execute(
            "SELECT id FROM posts WHERE platform='site'")}
        items = parser(cfg, sess, known_ids)
    except Exception as e:  # noqa: BLE001
        log(f"[error] {sid} 列表抓取失败: {e}")
        return stat

    stat["fetched"] = len(items)
    cutoff = (datetime.now() - timedelta(hours=hours)).strftime(TIME_FMT)
    # 窗口过滤 + 同源去重（列表里偶有重复项）+ 时间倒序
    seen: set[str] = set()
    kept: list[dict] = []
    for it in sorted(items, key=lambda x: x["published_at"], reverse=True):
        # 窗口判定：日期级兜底（2026-11-06）。人民网/中新网/山西新闻网列表只给日期，
        # 统一按 00:00 入库；若严格比时刻，截止日 00:00 的稿会被判成窗口外而漏采。
        # 同日全收最多多抓半天，靠主键幂等与属地词兜住，不会重复入库。
        if not (it["published_at"] >= cutoff
                or it["published_at"][:10] >= cutoff[:10]):
            continue
        iid = make_id(sid, it["url"])
        if iid in seen:
            continue
        seen.add(iid)
        it["id"] = iid
        kept.append(it)
    kept = kept[:limit] if limit else kept
    stat["kept"] = len(kept)

    if dry:
        for it in kept[:10]:
            tag = it.get("channel") or "-"
            log(f"[dry] {sid} {it['published_at']} [{tag}] {it['title'][:40]}")
        return stat

    # 只给「库里还没有」的帖抓正文，避免每轮重复请求
    existing = {r[0] for r in conn.execute(
        f"SELECT id FROM posts WHERE id IN ({','.join('?' * len(kept))})",
        [it["id"] for it in kept])} if kept else set()

    detail_budget = min(max_detail, int(cfg.get("max_detail_per_run") or max_detail))
    for it in kept:
        if (not no_detail and cfg.get("fetch_detail") and detail_budget > 0
                and it["id"] not in existing and not it.get("detail_fetched")):
            fn = DETAILS.get(cfg["type"])
            if fn:
                res = fn(sess, it["url"])
                if isinstance(res, dict):
                    it["detail"] = res.get("detail") or ""
                    if res.get("media"):
                        it["media"] = res["media"]
                    if res.get("published_at"):
                        it["published_at"] = res["published_at"]
                else:
                    it["detail"] = res or ""
                detail_budget -= 1
                stat["detail"] += 1
                time.sleep(0.8)
        ok = insert_item(conn, it, cfg)
        if ok:
            stat["new"] += 1
            # 回读属地标记（insert 已算了，这里只为统计）
            row = conn.execute("SELECT is_local FROM posts WHERE id=?", (it["id"],)).fetchone()
            if row and row[0] == 1:
                stat["local"] += 1
    conn.commit()
    return stat


def _acquire_site_flock() -> bool:
    """拿 logs\\.site.flock 的内核文件锁（进程退出自动释放）。"""
    global _site_flock_handle
    try:
        SITE_FLOCK.parent.mkdir(parents=True, exist_ok=True)
        if not SITE_FLOCK.exists():
            SITE_FLOCK.touch()
        f = open(SITE_FLOCK, "r+b")
    except OSError as exc:
        log(f"[lock] 文件锁不可用（{exc}），退回标记锁")
        return True
    try:
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        return False
    except ImportError:      # 非 Windows：无内核锁，靠标记锁
        pass
    _site_flock_handle = f   # 一直持有到进程退出
    return True


def _acquire_site_lock() -> bool:
    """官媒采集并发互斥。拿不到锁返回 False（调用方直接退出 0，不算失败）。

    2026-12-08：改成「先原子占位再判残留」。原实现是「先 Test-Path 再 write」，
    08:00:00 与 08:00:02 两个实例同时启动（两个进程都还没落锁）时双双通过检查，
    同一轮把 7 家站各抓两遍（日志里 08:00:27 与 08:00:33 各一轮 tynews）。
    现在用 O_CREAT|O_EXCL 建文件，谁建成功谁独占，输家读到的必然是赢家写的锁。
    """
    from crawl_common import lock_owner_alive, parse_lock_content

    # ① 内核级互斥：抢不到说明确实有实例在跑，直接退出
    if not _acquire_site_flock():
        log("[lock] 另一官媒采集进程正持有文件锁，本次跳过")
        return False

    SITE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = f"pid={os.getpid()}\nlabel=site_collect\nstarted={started}\n"

    try:
        fd = os.open(SITE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        fd = None
    except OSError as exc:  # 锁写不进去也不能阻断采集
        log(f"[lock] 写锁失败（忽略）: {exc}")
        return True

    if fd is not None:
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return True

    # 已有锁：判是不是残留（崩溃/正常释放/进程已死）
    try:
        age_h = max(0.0, (time.time() - SITE_LOCK.stat().st_mtime) / 3600.0)
    except OSError:
        age_h = 0.0
    try:
        content = SITE_LOCK.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    info = parse_lock_content(content)
    alive = lock_owner_alive(content)
    released = "released=1" in content
    if not released and age_h < SITE_LOCK_STALE_HOURS and alive is not False:
        log(f"[lock] 已有另一官媒采集在跑（pid={info['pid']}，{age_h:.2f}h 前写入，"
            f"存活探测 {'不可判定' if alive is None else '进程存活'}），本次跳过")
        return False
    if released:
        pass  # 上一轮正常释放，直接接管，无需告警
    else:
        log(f"[lock] 覆盖残留锁（pid={info['pid']}，{age_h:.2f}h，存活={alive}）")
    try:
        SITE_LOCK.write_text(payload, encoding="utf-8")
    except OSError as exc:  # 锁写不进去也不能阻断采集
        log(f"[lock] 写锁失败（忽略）: {exc}")
    return True


def _release_site_lock() -> None:
    """释放锁：写「released=1」标记，而不是删文件。

    2026-12-08 实测：本机 Python 进程的 os.remove/unlink 静默失效（不抛错、文件仍在，
    同进程 exe 下 .tmp 只涨不清就是这个原因）；PowerShell 删得掉。因此释放走标记，
    下次 acquire 见标记直接覆盖，不再误报「残留锁」。
    """
    try:
        SITE_LOCK.write_text(f"pid={os.getpid()}\nlabel=site_collect\n"
                             f"released=1\n", encoding="utf-8")
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="官媒网站直采（太原新闻网/太原广电网…）")
    ap.add_argument("--sources", default="", help="逗号分隔的 source_id；空=全部启用源")
    ap.add_argument("--hours", type=int, default=0, help="回看窗口小时数（覆盖配置）")
    ap.add_argument("--max-detail", type=int, default=40, help="单源单轮最多抓几条正文")
    ap.add_argument("--no-detail", action="store_true", help="不抓正文，只入库标题")
    ap.add_argument("--dry-run", action="store_true", help="只解析打印，不入库")
    ap.add_argument("--limit", type=int, default=0, help="单源最多处理条数（调试用）")
    args = ap.parse_args()

    conf = yaml.safe_load(CFG_PATH.read_text(encoding="utf-8")) or {}
    sources = [s for s in (conf.get("sources") or []) if s.get("enabled", True)]
    if args.sources:
        want = {x.strip() for x in args.sources.split(",") if x.strip()}
        sources = [s for s in sources if s["source_id"] in want]
    if not sources:
        log("[warn] 没有启用的信源")
        return 1

    # dry-run 不取锁（只解析不入库，多个调试实例并存无害）
    if not args.dry_run and not _acquire_site_lock():
        return 0
    try:
        return _run(args, sources)
    finally:
        if not args.dry_run:
            _release_site_lock()


def _run(args: argparse.Namespace, sources: list[dict]) -> int:
    conn = get_conn()
    if not args.dry_run:
        sync_sources(conn, sources)

    sess = session()
    total = {"new": 0, "kept": 0, "local": 0, "fetched": 0}
    failed = 0
    for cfg in sources:
        hours = args.hours or int(cfg.get("window_hours") or 48)
        st = run_source(conn, cfg, sess, hours, args.max_detail,
                        args.no_detail, args.dry_run, args.limit)
        total["new"] += st["new"]
        total["kept"] += st["kept"]
        total["local"] += st["local"]
        total["fetched"] += st["fetched"]
        if st["fetched"] == 0:
            failed += 1
        log(f"[{st['source']}] 抓到 {st['fetched']} 条 / 窗口内 {st['kept']} 条"
            f" / 新增 {st['new']} 条（属地 {st['local']}）/ 正文 {st['detail']}")

    if not args.dry_run:
        # 2026-12-03：detail 里带上「抓到多少条」与全源失败标记。
        # 只记「新增 N 条」时，七家全挂与「都采过了、没有新稿」在 run_log 里长得一模一样，
        # 体检会按「运行新鲜」判在线，报告也把 0 条当「没有」。
        detail = (f"新增 {total['new']} 条（窗口内 {total['kept']}，属地 {total['local']}，"
                  f"抓到 {total['fetched']} 条/源 {len(sources)} 家）")
        if failed == len(sources):
            detail += "｜全部源抓取失败"
        log_run(conn, "site_collect", detail)
    log(f"=== 官媒直采结束：新增 {total['new']} 条 ===")
    conn.close()
    return 1 if failed == len(sources) else 0


if __name__ == "__main__":
    raise SystemExit(main())
