# -*- coding: utf-8 -*-
"""今日头条搜索采集（无登录态，纯 requests）。

背景（运维笔记 / 2026-08-31，2026-12-15 三次修复收口）：
    MediaCrawler 无 toutiao 平台（v1.3.4.6，CrawlerFactory 仅 xhs/dy/ks/bili/wb/tieba/zhihu），
    为补足简报头条信源，走 so.toutiao.com 网页搜索 SSR：
    - 搜索结果是 `window.T && (T.qf || T.flow) && (T.qf || T.flow).call(T,{ data: {...} })`
      内嵌 JSON 卡片（每卡一块，平衡括号提取）。
    - 无 fe_token / msToken 签名依赖。

⚠️ 2026-12-15 收口：三次「恒 0 产出」，根因是三层叠加，最后只有一条路能走
------------------------------------------------------------------
① **marker 少前缀**。旧代码 `_CARD_MARKER = ".call(T,{ data: "`，页面实际是
   `(T.qf || T.flow).call(T,{ data: `。子串能命中，非致命，但改版时极易误判。已两值都试。
② **桌面 UA 被判自动化**（致命，且是本文档最后一版结论的核心）：
     - 无 cookie  → SSR 直出「抱歉，未找到相关结果」空壳页（1.12MB，`cards=1` 是无关卡）
     - 带 ttwid   → 直接给**滑块验证页**：`challenge_code=1366`，`decision_conf` 里
                    `type=verify, subtype=slide`
   **换 UA 版本号（126→158）、补全 sec-ch-ua/sec-fetch-* 全套头、切手机出口 IP
   （联通 218.26.158.184）、把 cookie 拆成「无/仅 ttwid/去登录态/全套」四种组合
   —— 全部无效**。更硬的证据：**用 CDP 打开真实 Chrome 158 访问同一 URL，
   窗口里是空的（bodyLen=87），页内 fetch 返回 `challenge:true`**。
   → 这是头条对桌面端搜索页的自动化检测，与 IP、cookie、UA 版本号都无关。
③ **改移动端 UA 即可**（实测 `iPhone OS 17_0` + Safari Mobile UA）：
   **不需要任何 cookie**；连打 12 次 **0 次滑块**；翻页 offset 0/15/30/45 返回
   互不相同的 item_id；单页 10 卡里 5~7 张是有效内容卡。
   → 所以本模块的 `TT_UA` 是移动端 UA，`_ensure_ttwid()` 已**不再是主路径**
     （保留函数体，仅供桌面 UA 对照排查）。

④ **时间字段是 `publish_time`**（秒级时间戳字符串）。旧代码读 `create_time`/`datetime`，
   移动端卡片里 `create_time` 其实是 "1795675178" 这种秒级字符串，`_to_ts` 能解；
   但仍有卡片只带 `publish_time`，所以现在 publish_time 优先、create_time 兜底。

⑤ **平台已取消时间窗过滤**。实测 `source_time_type=last24h` / `week` / `day` / 不传，
结果**完全一致**；`filter_period`/`time_type`/`time_range`/`period`/`tt_from` 也全无影响。
头条网页版搜索按相关度排序、不裁剪时间 → **必须应用层自卡**（`_fresh_enough`，
窗口 `TT_MAX_AGE_HOURS=27`）。实测「太原 火灾」返回的全是 11 月的稿（261~857 小时前），
不卡窗口就会把历史稿灌回当日库。

产出：data/social_raw/tt/jsonl/tt_{keyword}_contents.jsonl
（与 MediaCrawler AsyncFileWriter 产物同构，ingest_platform 零分支直接消化）
字段对齐 MediaCrawler schema：note_id / source_keyword / title / content /
nickname / creator_hash / note_url / like_count / comment_count / share_count /
create_time / tt_meta{item_id, read_count, is_video, media_name, group_source, crawl_time, ts_ms}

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

# ⚠️ 2026-12-15 关键结论：**必须用移动端 UA**。
#   桌面 UA（Chrome/126 或 /158，带不带 sec-ch-ua 都一样）会被判定为自动化：
#     - 不带 cookie → SSR 直出「抱歉，未找到相关结果」（1.12MB 空壳页）
#     - 带 ttwid    → 直接返回滑块验证页（challenge_code=1366, type=verify/subtype=slide）
#   实测**真实 Chrome 158 走 CDP 打开同一 URL 也被弹滑块**（页内 fetch 返回 challenge:true），
#   换手机出口 IP 同样如此 → 与 IP、与 cookie、与 UA 里的版本号都无关，是桌面端搜索页的
#   自动化检测。而移动端 UA 完全不被拦：连打 12 次 0 命中滑块，翻页 offset 0/15/30/45
#   返回互不相同的 ID，且**无需任何 cookie**。
TT_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
         "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
# 桌面 UA 保留：仅用于「移动端将来也被拦」时的手工对照排查，不要拿它跑采集
TT_UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

# 每关键词最多翻几页（每页 ~15~20 卡）；2 页足以覆盖 24h 内的本地相关帖
TT_MAX_PAGES = 2
TT_PAGE_COUNT = 15

# ⚠️ 2026-12-15 实证：这个参数**平台已经不认了**。
#    paper / information / synthesis × last24h / week / day / 不传 → 结果**完全一致**，
#    filter_period / time_type / time_range / period / tt_from 也全无影响。
#    头条网页版搜索已改为「按相关度排序、不做时间过滤」。
#    留着它只为兼容旧抓包对比，**不要指望它裁剪时间**；时效必须应用层自卡（见 _fresh_enough）。
TT_TIME_TYPE = "last24h"

# 应用层时效窗口（小时）。27h = 24h + 3h 容差：
#   - 增量批（白天跑「今天」）需要覆盖到前一天深夜发的稿；
#   - 全量批 03:00 跑「昨天」时，昨天 00:00 的帖距今 27h，正好卡在线上。
# 不设这个窗口的后果：「太原 火灾」这类词会把 11 月的老稿一直捞回来，
# 既浪费入库配额，又让当日属地统计失真。
TT_MAX_AGE_HOURS = 27.0

# 2026-12-15：真实标记是 `(T.qf || T.flow).call(T,{ data: `，旧值 `.call(T,{ data: `
# 虽然靠子串也能命中，但写成全量更不易在下次改版时误判；两者都试。
_CARD_MARKERS = ("(T.qf || T.flow).call(T,{ data: ", ".call(T,{ data: ")

# 没 cookie 时 SSR 会给这张「无结果」页，是「恒 0 产出」的直接特征
_NO_RESULT_MARK = "抱歉，未找到相关结果"

# 桌面 UA 被判定自动化时返回的滑块页特征（challenge_code=1366）
_CHALLENGE_MARK = "challenge_code"


def _extract_cards(page_text: str) -> list[dict[str, Any]]:
    """从搜索结果 HTML 中提取全部 data 卡片（平衡括号截取 JSON）。

    2026-12-15：两种 marker 都试（见 _CARD_MARKERS 注释），按出现位置合并去重。
    """
    seen_pos: set[int] = set()
    cards: list[dict[str, Any]] = []
    for marker in _CARD_MARKERS:
        pos = 0
        while True:
            i = page_text.find(marker, pos)
            if i < 0:
                break
            start = i + len(marker)
            if start in seen_pos:      # 同一块被两个 marker 都命中
                pos = start
                continue
            seen_pos.add(start)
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
                cards.append(json.loads(page_text[start:end]))
            except Exception:
                pass  # 坏块跳过，不阻断整页
            pos = end
    return cards


# ─────────────────────── ttwid（没有它就一定拿不到结果） ───────────────────────
# 2026-12-15 实测：匿名请求 so.toutiao.com/search 时，SSR 直接返回
#   <div id="results">…抱歉，未找到相关结果…</div>
# 与 pd / source_time_type / UA 全都无关；带上浏览器的 ttwid 后立刻正常。
# 首选从常开的 CDP Chrome 读（config/cdp.yaml，复用现有登录态基建，零成本）；
# 读不到再试让 toutiao.com 主动下发。
_TTWID_CACHE: dict[str, Any] = {"ck": {}, "at": 0.0}
_TTWID_TTL = 1800.0          # 30 分钟；ttwid 本身寿命很长，这里只是防止长期用陈旧值


def _cdp_cookies() -> dict[str, str]:
    """从 config/cdp.yaml 指定的 Chrome 读 so.toutiao.com 的 cookie。失败返回 {}。"""
    try:
        import yaml

        cfg_path = ROOT / "config" / "cdp.yaml"
        cfg = (yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}) if cfg_path.exists() else {}
        if not cfg.get("enabled", True):
            return {}
        port = int(cfg.get("debug_port") or 9222)
        # 只做 HTTP 探测（/json/version），不需要 websocket 就能确认 Chrome 在
        ver = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=3).json()
        if "Browser" not in ver:
            return {}
        import websocket

        # 新建一个空白标签页拿 ws 端点（做完就关，不干扰采集用的标签）
        tab = requests.put(f"http://127.0.0.1:{port}/json/new?about:blank", timeout=5).json()
        ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=10,
                                         suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
            ws.send(json.dumps({"id": 2, "method": "Network.getCookies",
                                "params": {"urls": ["https://so.toutiao.com/",
                                                    "https://www.toutiao.com/"]}}))
            got: dict[str, str] = {}
            for _ in range(8):
                m = json.loads(ws.recv())
                if m.get("id") == 2:
                    for c in (m.get("result") or {}).get("cookies", []):
                        got[c["name"]] = c["value"]
                    break
        finally:
            try:
                ws.close()
            except Exception:
                pass
            try:
                requests.get(f"http://127.0.0.1:{port}/json/close/{tab['id']}", timeout=3)
            except Exception:
                pass
        return got
    except Exception as exc:
        LOG.info(f"[tt] 读 CDP cookie 失败（{type(exc).__name__}），改走主动换取")
        return {}


def _ensure_ttwid(session: requests.Session) -> bool:
    """保证 session 里有可用的 ttwid；返回是否拿到。结果缓存 30 分钟。"""
    now = time.time()
    if _TTWID_CACHE["ck"] and now - _TTWID_CACHE["at"] < _TTWID_TTL:
        for k, v in _TTWID_CACHE["ck"].items():
            if not session.cookies.get(k):
                session.cookies.set(k, v, domain=".toutiao.com")
        return bool(session.cookies.get("ttwid"))

    ck = _cdp_cookies()
    if not ck.get("ttwid"):
        # 兜底：访问首页让服务端下发（有些网络环境不种，所以上面那条才是主路径）
        try:
            session.get("https://www.toutiao.com/", timeout=15,
                        headers={"User-Agent": TT_UA})
        except Exception:
            pass
        ck = {c.name: c.value for c in session.cookies}

    if not ck.get("ttwid"):
        LOG.info("[tt] 取不到 ttwid → 搜索结果会是「未找到相关结果」，本关键词跳过")
        return False

    _TTWID_CACHE.update(ck=ck, at=now)
    for k, v in ck.items():
        session.cookies.set(k, v, domain=".toutiao.com")
    LOG.info(f"[tt] ttwid 就绪（共 {len(ck)} 个 cookie）")
    return True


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

    2026-12-15 修：`seo_url` 在网页版是**相对路径**（`/group/7719…/`），旧代码要求
    `startswith("http")` 所以永远跳过它，退到 `article_url` / `open_url` 上；而
    `open_url` 常是 `article.zlink.toutiao.com/…` 那串 app scheme 包装，对下游无意义。
    现在优先拼绝对 URL（`https://www.toutiao.com` + seo_url），这是最干净的网页地址。
    """
    seo = card.get("seo_url")
    if isinstance(seo, str) and seo.strip():
        u = seo.strip()
        if u.startswith("http"):
            return u
        if u.startswith("/"):
            return "https://www.toutiao.com" + u
    for key in ("source_url", "item_source_url"):
        u = card.get(key)
        if isinstance(u, str) and u.startswith("http"):
            return u
    u = card.get("article_url") or card.get("open_url") or ""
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
    # 时间：2026-12-15 修 —— 网页版卡片的字段是 `publish_time`（秒级时间戳，字符串），
    # 旧代码读的是 `create_time` / `datetime`，网页版都不存在 → ts 恒 None →
    # 每条都被判「无时间」丢掉。这是「搜索恒 0 产出」的第三处原因。
    ts = _to_ts(card.get("publish_time"))
    publish_time = str(card.get("datetime") or "")
    if not ts:
        ts = _to_ts(card.get("create_time"))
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
            "ts_ms": ts,          # 供 _fresh_enough 用，省一次字符串反解
        },
    }


def _fresh_enough(ts_ms: int | None, max_age_hours: float) -> bool:
    """按发布时间过滤。

    2026-12-15：平台不再支持时间窗参数（实测 `source_time_type=last24h` / `week` /
    `day` 与不传**结果完全一致**，头条网页版已按相关度排序、不做时间过滤）。
    因此必须自己卡：否则「太原 火灾」这类词会把 11 月的老稿一直捞回来，
    既浪费入库配额，又会让当日属地统计失真。
    """
    if not ts_ms:
        return False
    age_h = (time.time() - ts_ms / 1000.0) / 3600.0
    return -1.0 <= age_h <= max_age_hours


def _search_page(keyword: str, offset: int, session: requests.Session) -> list[dict[str, Any]]:
    """取一页搜索结果。

    2026-12-15 三处修（每次都是同一症状「恒 0 产出」，根因逐层剥出来的）：
    ① `keyword` 原来先过 `quote()` 又交给 requests 编码 → `%25E5%25A4%25AA…` 双重编码；
    ② 桌面 UA 会被判自动化（无 cookie → 「未找到相关结果」；带 cookie → 滑块页）；
    ③ 因此改用移动端 UA，且**不再依赖任何 cookie**（实测移动端连打 12 次 0 滑块）。
    """
    params = {
        "keyword": keyword, "dvp": "1", "source": "input", "pd": "paper",
        "source_from": "search_logo", "from": "paper", "md": "content",
        "source_time_type": TT_TIME_TYPE, "offset": str(offset), "count": str(TT_PAGE_COUNT),
    }
    headers = {"User-Agent": TT_UA, "Referer": "https://so.toutiao.com/",
               "Accept-Language": "zh-CN,zh;q=0.9"}
    resp = session.get(TT_SEARCH_URL, params=params, headers=headers, timeout=25)
    resp.raise_for_status()
    text = resp.text

    cards = _extract_cards(text)
    # 滑块页：整页只有一张 challenge 卡（challenge_code=1366），没有真实内容。
    # 目前移动 UA 不会触发，留作未来改版的第一手信号 —— 别再让「0 产出」无声无息。
    if _CHALLENGE_MARK in text and cards and all(c.get("challenge_code") for c in cards):
        LOG.info(f"[tt] {keyword} offset={offset} 触发滑块验证（challenge_code）→ 本页无产出；"
                 f"移动 UA 已被识别，需重新找入口")
        return []
    if _NO_RESULT_MARK in text and not cards:
        LOG.info(f"[tt] {keyword} offset={offset} 返回「未找到相关结果」（真无结果或指纹被识别）")
        return []
    return cards


def crawl_toutiao_search(keyword: str, out_file: Path) -> int:
    """按关键词搜索头条，返回写入的新记录数（同一 keyword 覆盖写，跨关键词去重按 post_id）。"""
    out_file.parent.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 移动端 UA 路线**不需要任何 cookie**（见 TT_UA 注释）。
    # 2026-12-15 前的 `_ensure_ttwid()` 硬门槛已撤：它只在桌面 UA 下才救得回来，
    # 而桌面 UA 带着 ttwid 反而必被弹滑块 —— 那条路是死路，别再挂回去。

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
    stale = 0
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
                if not _fresh_enough(rec["tt_meta"].get("ts_ms"), TT_MAX_AGE_HOURS):
                    stale += 1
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

    if records or stale:
        LOG.info(f"[tt] {keyword} 新增 {len(records) - bumped} 条"
                 f" + 计数快照 {bumped} 条"
                 f"（按发布时间剔除陈旧 {stale} 条，窗口 {TT_MAX_AGE_HOURS:g}h）→ {out_file}")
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
