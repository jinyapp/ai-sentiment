# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/media_platform/xhs/core.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

# 声明：本代码仅供学习和研究目的使用。使用者应遵守以下原则：
# 1. 不得用于任何商业用途。
# 2. 使用时应遵守目标平台的使用条款和robots.txt规则。
# 3. 不得进行大规模爬取或对平台造成运营干扰。
# 4. 应合理控制请求频率，避免给目标平台带来不必要的负担。
# 5. 不得用于任何非法或不当的用途。
#
# 详细许可条款请参阅项目根目录下的LICENSE文件。
# 使用本代码即表示您同意遵守上述原则和LICENSE中的所有条款。

import asyncio
import os
import random
import re
from asyncio import Task
from datetime import date
from typing import Dict, List, Optional

from playwright.async_api import (
    BrowserContext,
    BrowserType,
    Page,
    Playwright,
    async_playwright,
)
from tenacity import RetryError

import config
from base.base_crawler import AbstractCrawler
from model.m_xiaohongshu import NoteUrlInfo, CreatorUrlInfo
from proxy.proxy_ip_pool import IpInfoModel, create_ip_pool
from store import xhs as xhs_store
from tools import utils
from tools.cdp_browser import CDPBrowserManager
from tools.detail_gate import DetailGate  # ai-sentiment 补丁（2026-10-23 详情闸门）
from tools.risk_guard import KeywordBreaker  # ai-sentiment 补丁（2026-09-02 B.1 关键词熔断）
from var import crawler_type_var, source_keyword_var

from .client import XiaoHongShuClient
from .exception import (
    DataFetchError,
    IPBlockError,
    NoteNotFoundError,
    PlatformAccessError,
)
from .field import SearchSortType
from .help import parse_note_info_from_note_url, parse_creator_info_from_url, get_search_id
from .login import XiaoHongShuLogin


def _err_brief(ex: BaseException) -> str:
    """异常摘要：RetryError 默认 str 只有 'RetryError[<Future ... DataFetchError>]'，
    丢掉内层真实原因（服务端 msg / 461 / 登录过期），导致风控排查只能靠猜。
    2026-11-16：xhs 连续多日 datafetcherror 却拿不到原因，补此函数展开内层异常。"""
    if isinstance(ex, RetryError):
        try:
            inner = ex.last_attempt.exception() if ex.last_attempt else None
        except Exception:  # noqa: BLE001
            inner = None
        if inner is not None:
            return f"{type(inner).__name__}: {inner}"
    return f"{type(ex).__name__}: {ex}"


# ai-sentiment 补丁（2026-12-04 461 治理·第二轮）
# 背景：详情占全部请求 90%+（12-03 实测 12 次搜索 / 219 次详情、126 次详情），
# 且原实现「搜索结果候选全开详情」，一个词就能打出几十次，是 461 的主要来源。
# 改为：每词只给排序后的前 N 条开详情（默认 1 条），搜索与词表一行不动。
#   ① 时效优先：卡片无 time 字段，只有 corner_tag_info 相对标签（"3小时前"/"2天前"/
#      "11-22"），近 3 天记 3 分，3 天以前记 1 分，未知记 0 分；
#   ② 再看热度：liked + 2×comment + collected + shared（评论权重高，舆情更在意讨论量）。
# 目的：把每天有限的详情额度花在「新 + 热」的帖上，别让几个月前的爆款占满名额。

def _hx_num(v) -> int:
    """小红书计数串转整数：'1.2万' -> 12000，'3412' -> 3412，异常 -> 0。"""
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v or "").strip().replace(",", "")
    if not s:
        return 0
    try:
        if s.endswith("万"):
            return int(float(s[:-1]) * 10000)
        if s.endswith("亿"):
            return int(float(s[:-1]) * 100000000)
        return int(float(s))
    except (TypeError, ValueError):
        return 0


def _xhs_age_days(item: dict):
    """卡片相对今天的天数；判不出来返回 None（宁放行，不漏帖）。"""
    card = item.get("note_card") or {}
    tags = " ".join(str(t.get("text") or "") for t in (card.get("corner_tag_info") or []))
    if not tags:
        return None
    if any(k in tags for k in ("刚刚", "分钟前", "小时前", "今天")):
        return 0
    if "昨天" in tags:
        return 1
    m = re.search(r"(\d+)\s*天前", tags)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", tags)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(?<!\d)(\d{1,2})-(\d{1,2})(?!\d)", tags)
        if not m:
            return None
        mo, d = int(m.group(1)), int(m.group(2))
        t = date.today()
        y = t.year if (mo, d) <= (t.month, t.day) else t.year - 1
    try:
        return max(0, (date.today() - date(y, mo, d)).days)
    except ValueError:
        return None


def _xhs_card_rank(item: dict) -> tuple:
    card = item.get("note_card") or {}
    d = _xhs_age_days(item)
    fresh = 3 if (d is not None and d <= 3) else (1 if d is not None else 0)
    info = card.get("interact_info") or {}
    heat = (_hx_num(info.get("liked_count"))
            + 2 * _hx_num(info.get("comment_count"))
            + _hx_num(info.get("collected_count"))
            + _hx_num(info.get("shared_count")))
    return (fresh, heat)


def _xhs_max_age_days() -> int:
    """卡片超过 N 天就不发详情（0 = 不判）。缺省 7 天：不经 pipeline 调用时也保持收紧。"""
    try:
        return max(0, int(os.getenv("MC_XHS_MAX_AGE_DAYS", "7") or 0))
    except ValueError:
        return 7


def _xhs_per_kw_cap() -> int:
    """每词最多开几条详情（0 = 不限，退回原「候选全开」行为）。缺省 1。"""
    try:
        return max(0, int(os.getenv("MC_XHS_DETAIL_PER_KEYWORD", "1") or 0))
    except ValueError:
        return 1


def _xhs_per_kw_cap() -> int:
    """每词最多开几条详情（0 = 不限，退回原「候选全开」行为）。"""
    try:
        return max(0, int(os.getenv("MC_XHS_DETAIL_PER_KEYWORD", "0") or 0))
    except ValueError:
        return 0


class XiaoHongShuCrawler(AbstractCrawler):
    context_page: Page
    xhs_client: XiaoHongShuClient
    browser_context: BrowserContext
    cdp_manager: Optional[CDPBrowserManager]

    def __init__(self) -> None:
        self.index_url = "https://www.rednote.com" if config.XHS_INTERNATIONAL else "https://www.xiaohongshu.com"
        self.cookie_urls = [self.index_url]
        # self.user_agent = utils.get_user_agent()
        self.user_agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        self.cdp_manager = None
        self.ip_proxy_pool = None  # Proxy IP pool for automatic proxy refresh

    async def start(self) -> None:
        playwright_proxy_format, httpx_proxy_format = None, None
        if config.ENABLE_IP_PROXY:
            self.ip_proxy_pool = await create_ip_pool(config.IP_PROXY_POOL_COUNT, enable_validate_ip=True)
            ip_proxy_info: IpInfoModel = await self.ip_proxy_pool.get_proxy()
            playwright_proxy_format, httpx_proxy_format = utils.format_proxy_info(ip_proxy_info)

        async with async_playwright() as playwright:
            # Choose launch mode based on configuration
            if config.ENABLE_CDP_MODE:
                utils.logger.info("[XiaoHongShuCrawler] Launching browser using CDP mode")
                self.browser_context = await self.launch_browser_with_cdp(
                    playwright,
                    playwright_proxy_format,
                    self.user_agent,
                    headless=config.CDP_HEADLESS,
                )
            else:
                utils.logger.info("[XiaoHongShuCrawler] Launching browser using standard mode")
                # Launch a browser context.
                chromium = playwright.chromium
                self.browser_context = await self.launch_browser(
                    chromium,
                    playwright_proxy_format,
                    self.user_agent,
                    headless=config.HEADLESS,
                )
                # stealth.min.js is a js script to prevent the website from detecting the crawler.
                await self.browser_context.add_init_script(path="libs/stealth.min.js")

            self.context_page = await self.browser_context.new_page()
            # ai-sentiment 2026-10-22：拦掉首页图片/视频/字体/样式，只放行 API（省手机流量）
            from tools.net_filter import block_heavy_assets, light_entry
            await block_heavy_assets(self.context_page, "xhs")
            # ai-sentiment 2026-10-22：CDP 复用已登录 Chrome 时，首页导航只为建 cookie，
            # 而 cookie 已在 context 里；导航却要拉整页资源（抖音 20~25MB/次）。
            # SKIP_INDEX_GOTO=1 时跳过（默认 0，实测通过后再切）。
            # CDP 复用已登录 Chrome：导航改为轻量同源页（robots.txt），
            # 首页正文要拉几十 MB 媒体且抖音会留后台播放标签（2026-10-22）。
            await self.context_page.goto(light_entry("xhs", self.index_url))

            # Create a client to interact with the Xiaohongshu website.
            self.xhs_client = await self.create_xhs_client(httpx_proxy_format)
            if not await self.xhs_client.pong():
                login_obj = XiaoHongShuLogin(
                    login_type=config.LOGIN_TYPE,
                    login_phone="",  # input your phone number
                    browser_context=self.browser_context,
                    context_page=self.context_page,
                    cookie_str=config.COOKIES,
                )
                await login_obj.begin()
                await self.xhs_client.update_cookies(
                    browser_context=self.browser_context,
                    urls=self.cookie_urls,
                )

            crawler_type_var.set(config.CRAWLER_TYPE)
            if config.CRAWLER_TYPE == "search":
                # Search for notes and retrieve their comment information.
                await self.search()
            elif config.CRAWLER_TYPE == "detail":
                # Get the information and comments of the specified post
                await self.get_specified_notes()
            elif config.CRAWLER_TYPE == "creator":
                # Get creator's information and their notes and comments
                await self.get_creators_and_notes()
            else:
                pass

            utils.logger.info("[XiaoHongShuCrawler.start] Xhs Crawler finished ...")

    async def search(self) -> None:
        """Search for notes and retrieve their comment information."""
        utils.logger.info("[XiaoHongShuCrawler.search] Begin search Xiaohongshu keywords")
        xhs_limit_count = 20  # Xiaohongshu limit page fixed value
        if config.CRAWLER_MAX_NOTES_COUNT < xhs_limit_count:
            config.CRAWLER_MAX_NOTES_COUNT = xhs_limit_count
        start_page = config.START_PAGE
        # ai-sentiment 补丁（2026-09-02 B.1）：原实现单词失败即 `break` 出页循环且无连击
        # 统计，非 DataFetchError（RetryError / 网络 / JSON）更会直接冒泡终止整轮关键词。
        # 改为：单词失败只跳过该词剩余页；连续 MC_RISK_BREAK_LIMIT 词失败 → 熔断收尾。
        kw_breaker = KeywordBreaker("xhs")
        # ai-sentiment 补丁（2026-10-23）：搜索便宜、详情贵（1 词 1 页 = 1 次 vs 20 次），
        # 实测 180 次详情后会话被作废。闸门决定哪些搜索结果值得花详情额度。
        detail_gate = DetailGate(getattr(config, "SAVE_DATA_PATH", ""), "xhs")
        budget_hit = False
        for keyword in config.KEYWORDS.split(","):
            # ai-sentiment 补丁（2026-11-16）：词间停顿（值来自 risk.yaml
            # throttle.keyword_gap_sec，经 MC_KEYWORD_GAP_SEC 注入）。
            if getattr(config, "CRAWLER_KEYWORD_GAP_SEC", 0) > 0:
                _kw_gap = config.CRAWLER_KEYWORD_GAP_SEC * (1 + random.random() * 0.6)
                utils.logger.info(f"[keyword-gap] 词间停顿 {_kw_gap:.0f}s，下一个词: {keyword}")
                await asyncio.sleep(_kw_gap)
            source_keyword_var.set(keyword)
            utils.logger.info(f"[XiaoHongShuCrawler.search] Current search keyword: {keyword}")
            page = 1
            search_id = get_search_id()
            kw_failed = False
            while (page - start_page + 1) * xhs_limit_count <= config.CRAWLER_MAX_NOTES_COUNT:
                if page < start_page:
                    utils.logger.info(f"[XiaoHongShuCrawler.search] Skip page {page}")
                    page += 1
                    continue

                try:
                    utils.logger.info(f"[XiaoHongShuCrawler.search] search Xiaohongshu keyword: {keyword}, page: {page}")
                    note_ids: List[str] = []
                    xsec_tokens: List[str] = []
                    notes_res = await self.xhs_client.get_note_by_keyword(
                        keyword=keyword,
                        search_id=search_id,
                        page=page,
                        sort=(SearchSortType(config.SORT_TYPE) if config.SORT_TYPE != "" else SearchSortType.GENERAL),
                    )
                    utils.logger.info(f"[XiaoHongShuCrawler.search] Search notes response: {notes_res}")
                    if not notes_res or not notes_res.get("has_more", False):
                        utils.logger.info("[XiaoHongShuCrawler.search] No more content!")
                        break
                    semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY_NUM)
                    items = [it for it in (notes_res.get("items") or [])
                             if it.get("model_type") not in ("rec_query", "hot_query")]
                    # 详情闸门：去重 / 标题相关性 / 本轮预算，任一不过就不发详情请求
                    cand = []
                    for it in items:
                        card = it.get("note_card") or {}
                        if detail_gate.accept(it.get("id"), card.get("display_title") or ""):
                            cand.append(it)
                    # 2026-12-04：先过滤超期卡片（点了也进不了窗口，白花额度），
                    # 再按「新 + 热」排序，每词只取前 N 条开详情
                    max_age = _xhs_max_age_days()
                    if max_age and cand:
                        fresh_cand = []
                        for it in cand:
                            age = _xhs_age_days(it)
                            if age is not None and age > max_age:
                                continue
                            fresh_cand.append(it)
                        if len(fresh_cand) < len(cand):
                            utils.logger.info(
                                f"[xhs-gate] 词={keyword} 跳过超期卡片 "
                                f"{len(cand) - len(fresh_cand)}/{len(cand)} 张（>{max_age} 天）")
                        cand = fresh_cand
                    cand.sort(key=_xhs_card_rank, reverse=True)
                    cap = _xhs_per_kw_cap()
                    if cap and len(cand) > cap:
                        utils.logger.info(
                            f"[xhs-gate] 词={keyword} 候选 {len(cand)} → 按热度取前 {cap} 条开详情")
                        cand = cand[:cap]
                    if not cand:
                        # 该词没有可发详情的卡片，直接进入下一个词，省掉剩余页的搜索
                        utils.logger.info(f"[xhs-gate] 词={keyword} 无合格卡片，跳过该词")
                        break
                    allowed = detail_gate.reserve(len(cand))
                    if allowed < len(cand):
                        budget_hit = True
                        cand = cand[:allowed]
                    utils.logger.info(detail_gate.summary(len(items), len(cand)))
                    task_list = [
                        self.get_note_detail_async_task(
                            note_id=post_item.get("id"),
                            xsec_source=post_item.get("xsec_source"),
                            xsec_token=post_item.get("xsec_token"),
                            semaphore=semaphore,
                        ) for post_item in cand
                    ]
                    note_details = await asyncio.gather(*task_list)
                    for note_detail in note_details:
                        if note_detail:
                            await xhs_store.update_xhs_note(note_detail)
                            await self.get_notice_media(note_detail)
                            note_ids.append(note_detail.get("note_id"))
                            xsec_tokens.append(note_detail.get("xsec_token"))
                    page += 1
                    utils.logger.info(f"[XiaoHongShuCrawler.search] Note details: {note_details}")
                    await self.batch_get_note_comments(note_ids, xsec_tokens)

                    if budget_hit:
                        # 预算用尽：本页已入盘，直接收尾。不抛异常、不计关键词失败，
                        # 避免触发 KeywordBreaker 连击把整轮标成风控失败。
                        utils.logger.warning(
                            f"[xhs-gate] 本轮详情预算用尽（{detail_gate.used}），收尾退出关键词循环")
                        return

                    # Sleep after each page navigation
                    await asyncio.sleep(config.CRAWLER_MAX_SLEEP_SEC)
                    utils.logger.info(f"[XiaoHongShuCrawler.search] Sleeping for {config.CRAWLER_MAX_SLEEP_SEC} seconds after page {page-1}")
                except DataFetchError as ex:
                    kw_failed = True
                    utils.logger.error(
                        f"[XiaoHongShuCrawler.search] keyword={keyword} 详情/搜索 DataFetchError："
                        f"{_err_brief(ex)}")
                    break
                except Exception as ex:  # noqa: BLE001 - RetryError/网络/解析异常按该词失败处理
                    kw_failed = True
                    utils.logger.error(
                        f"[XiaoHongShuCrawler.search] keyword={keyword} 搜索异常，跳过该词剩余页："
                        f"{_err_brief(ex)}")
                    break
            if kw_failed:
                if kw_breaker.fail(keyword, "xhs search page error"):
                    return
            else:
                kw_breaker.ok()

    async def get_creators_and_notes(self) -> None:
        """Get creator's notes and retrieve their comment information."""
        utils.logger.info("[XiaoHongShuCrawler.get_creators_and_notes] Begin get Xiaohongshu creators")
        for creator_url in config.XHS_CREATOR_ID_LIST:
            try:
                # Parse creator URL to get user_id and security tokens
                creator_info: CreatorUrlInfo = parse_creator_info_from_url(creator_url)
                utils.logger.info(f"[XiaoHongShuCrawler.get_creators_and_notes] Parse creator URL info: {creator_info}")
                user_id = creator_info.user_id

                # get creator detail info from web html content
                createor_info: Dict = await self.xhs_client.get_creator_info(
                    user_id=user_id,
                    xsec_token=creator_info.xsec_token,
                    xsec_source=creator_info.xsec_source
                )
                if createor_info:
                    await xhs_store.save_creator(user_id, creator=createor_info)
            except ValueError as e:
                utils.logger.error(f"[XiaoHongShuCrawler.get_creators_and_notes] Failed to parse creator URL: {e}")
                continue
            except (IPBlockError, PlatformAccessError) as e:
                # Access restricted on the creator homepage, skip this creator instead of crashing the run.
                utils.logger.error(
                    f"[XiaoHongShuCrawler.get_creators_and_notes] Access restricted for creator {creator_url}: {e}. "
                    f"建议降低采集频率、更换 IP 或检查账号状态"
                )
                continue

            # Use fixed crawling interval
            crawl_interval = config.CRAWLER_MAX_SLEEP_SEC
            # Get all note information of the creator
            all_notes_list = await self.xhs_client.get_all_notes_by_creator(
                user_id=user_id,
                crawl_interval=crawl_interval,
                callback=self.fetch_creator_notes_detail,
                xsec_token=creator_info.xsec_token,
                xsec_source=creator_info.xsec_source,
            )

            note_ids = []
            xsec_tokens = []
            for note_item in all_notes_list:
                note_ids.append(note_item.get("note_id"))
                xsec_tokens.append(note_item.get("xsec_token"))
            await self.batch_get_note_comments(note_ids, xsec_tokens)

    async def fetch_creator_notes_detail(self, note_list: List[Dict]):
        """Concurrently obtain the specified post list and save the data"""
        semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY_NUM)
        task_list = [
            self.get_note_detail_async_task(
                note_id=post_item.get("note_id"),
                xsec_source=post_item.get("xsec_source"),
                xsec_token=post_item.get("xsec_token"),
                semaphore=semaphore,
            ) for post_item in note_list
        ]

        note_details = await asyncio.gather(*task_list)
        for note_detail in note_details:
            if note_detail:
                await xhs_store.update_xhs_note(note_detail)
                await self.get_notice_media(note_detail)

    async def get_specified_notes(self):
        """Get the information and comments of the specified post

        Note: Must specify note_id, xsec_source, xsec_token
        """
        get_note_detail_task_list = []
        for full_note_url in config.XHS_SPECIFIED_NOTE_URL_LIST:
            note_url_info: NoteUrlInfo = parse_note_info_from_note_url(full_note_url)
            utils.logger.info(f"[XiaoHongShuCrawler.get_specified_notes] Parse note url info: {note_url_info}")
            crawler_task = self.get_note_detail_async_task(
                note_id=note_url_info.note_id,
                xsec_source=note_url_info.xsec_source,
                xsec_token=note_url_info.xsec_token,
                semaphore=asyncio.Semaphore(config.MAX_CONCURRENCY_NUM),
            )
            get_note_detail_task_list.append(crawler_task)

        need_get_comment_note_ids = []
        xsec_tokens = []
        note_details = await asyncio.gather(*get_note_detail_task_list)
        for note_detail in note_details:
            if note_detail:
                need_get_comment_note_ids.append(note_detail.get("note_id", ""))
                xsec_tokens.append(note_detail.get("xsec_token", ""))
                await xhs_store.update_xhs_note(note_detail)
                await self.get_notice_media(note_detail)
        await self.batch_get_note_comments(need_get_comment_note_ids, xsec_tokens)

    async def get_note_detail_async_task(
        self,
        note_id: str,
        xsec_source: str,
        xsec_token: str,
        semaphore: asyncio.Semaphore,
    ) -> Optional[Dict]:
        """Get note detail

        Args:
            note_id:
            xsec_source:
            xsec_token:
            semaphore:

        Returns:
            Dict: note detail
        """
        note_detail = None
        utils.logger.info(f"[get_note_detail_async_task] Begin get note detail, note_id: {note_id}")
        async with semaphore:
            try:
                try:
                    note_detail = await self.xhs_client.get_note_by_id(note_id, xsec_source, xsec_token)
                except RetryError:
                    pass

                if not note_detail:
                    note_detail = await self.xhs_client.get_note_by_id_from_html(note_id, xsec_source, xsec_token,
                                                                                 enable_cookie=True)
                    if not note_detail:
                        utils.logger.warning(f"[skip] Failed to get note detail, Id: {note_id}, 跳过继续")
                        return None

                note_detail.update({"xsec_token": xsec_token, "xsec_source": xsec_source})

                # Sleep after fetching note detail
                await asyncio.sleep(config.CRAWLER_MAX_SLEEP_SEC)
                utils.logger.info(f"[get_note_detail_async_task] Sleeping for {config.CRAWLER_MAX_SLEEP_SEC} seconds after fetching note {note_id}")

                return note_detail

            except NoteNotFoundError as ex:
                utils.logger.warning(f"[XiaoHongShuCrawler.get_note_detail_async_task] Note not found: {note_id}, {ex}")
                return None
            except (IPBlockError, PlatformAccessError) as ex:
                # Access restricted (IP block / rate limit / account security).
                # Skip this note instead of aborting the whole asyncio.gather batch.
                utils.logger.error(
                    f"[XiaoHongShuCrawler.get_note_detail_async_task] Access restricted while getting note {note_id}: {ex}. "
                    f"建议降低采集频率、更换 IP 或检查账号状态"
                )
                return None
            except DataFetchError as ex:
                utils.logger.error(f"[XiaoHongShuCrawler.get_note_detail_async_task] Get note detail error: {ex}")
                return None
            except KeyError as ex:
                utils.logger.error(f"[XiaoHongShuCrawler.get_note_detail_async_task] have not fund note detail note_id:{note_id}, err: {ex}")
                return None
            except RetryError as ex:
                # ai-sentiment 2026-08-26: HTML 兜底解析失败（页面格式/风控）不应中止整批 asyncio.gather，按单帖跳过
                utils.logger.error(
                    f"[XiaoHongShuCrawler.get_note_detail_async_task] HTML fallback failed for note {note_id}, skip: {ex}"
                )
                return None

    async def batch_get_note_comments(self, note_list: List[str], xsec_tokens: List[str]):
        """Batch get note comments"""
        if not config.ENABLE_GET_COMMENTS:
            utils.logger.info(f"[XiaoHongShuCrawler.batch_get_note_comments] Crawling comment mode is not enabled")
            return

        utils.logger.info(f"[XiaoHongShuCrawler.batch_get_note_comments] Begin batch get note comments, note list: {note_list}")
        semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY_NUM)
        task_list: List[Task] = []
        for index, note_id in enumerate(note_list):
            task = asyncio.create_task(
                self.get_comments(note_id=note_id, xsec_token=xsec_tokens[index], semaphore=semaphore),
                name=note_id,
            )
            task_list.append(task)
        await asyncio.gather(*task_list)

    async def get_comments(self, note_id: str, xsec_token: str, semaphore: asyncio.Semaphore):
        """Get note comments with keyword filtering and quantity limitation

        ai-sentiment 补丁（2026-09-02 B.1 评论/搜索解耦）：原实现**没有任何异常处理**，
        评论端点 461/RetryError 会经 asyncio.gather 冒泡到 search() 的页级
        `except DataFetchError: break`，把「该词剩余页」甚至整轮搜索一起带走——
        即评论失败丢帖子。改为逐帖兜底（与 weibo/dy 同口径）：评论失败只丢这一帖的评论。
        """
        async with semaphore:
            utils.logger.info(f"[XiaoHongShuCrawler.get_comments] Begin get note id comments {note_id}")
            # Use fixed crawling interval
            crawl_interval = config.CRAWLER_MAX_SLEEP_SEC
            try:
                await self.xhs_client.get_note_all_comments(
                    note_id=note_id,
                    xsec_token=xsec_token,
                    crawl_interval=crawl_interval,
                    callback=xhs_store.batch_update_xhs_note_comments,
                    max_count=config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES,
                )

                # Sleep after fetching comments
                await asyncio.sleep(crawl_interval)
                utils.logger.info(f"[XiaoHongShuCrawler.get_comments] Sleeping for {crawl_interval} seconds after fetching comments for note {note_id}")
            except DataFetchError as ex:
                utils.logger.error(f"[XiaoHongShuCrawler.get_comments] get note_id: {note_id} comment error: {ex}")
            except Exception as ex:  # noqa: BLE001 - RetryError/网络/解析异常一律按单帖跳过
                utils.logger.error(f"[XiaoHongShuCrawler.get_comments] note_id: {note_id} 评论异常（可能被封禁），跳过该帖评论: {ex}")

    async def create_xhs_client(self, httpx_proxy: Optional[str]) -> XiaoHongShuClient:
        """Create Xiaohongshu client"""
        utils.logger.info("[XiaoHongShuCrawler.create_xhs_client] Begin create Xiaohongshu API client ...")
        cookie_str, cookie_dict = await utils.convert_browser_context_cookies(
            self.browser_context,
            urls=self.cookie_urls,
        )
        xhs_client_obj = XiaoHongShuClient(
            proxy=httpx_proxy,
            headers={
                "accept": "application/json, text/plain, */*",
                "accept-language": "zh-CN,zh;q=0.9",
                "cache-control": "no-cache",
                "content-type": "application/json;charset=UTF-8",
                "origin": self.index_url,
                "pragma": "no-cache",
                "priority": "u=1, i",
                "referer": f"{self.index_url}/",
                "sec-ch-ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-site",
                "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36",
                "Cookie": cookie_str,
            },
            playwright_page=self.context_page,
            cookie_dict=cookie_dict,
            proxy_ip_pool=self.ip_proxy_pool,  # Pass proxy pool for automatic refresh
        )
        return xhs_client_obj

    async def launch_browser(
        self,
        chromium: BrowserType,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """Launch browser and create browser context"""
        utils.logger.info("[XiaoHongShuCrawler.launch_browser] Begin create browser context ...")
        if config.SAVE_LOGIN_STATE:
            # feat issue #14
            # we will save login state to avoid login every time
            user_data_dir = os.path.join(os.getcwd(), "browser_data", config.USER_DATA_DIR % config.PLATFORM)  # type: ignore
            browser_context = await chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                accept_downloads=True,
                headless=headless,
                proxy=playwright_proxy,  # type: ignore
                viewport={
                    "width": 1920,
                    "height": 1080
                },
                user_agent=user_agent,
            )
            return browser_context
        else:
            browser = await chromium.launch(headless=headless, proxy=playwright_proxy)  # type: ignore
            browser_context = await browser.new_context(viewport={"width": 1920, "height": 1080}, user_agent=user_agent)
            return browser_context

    async def launch_browser_with_cdp(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """Launch browser using CDP mode"""
        try:
            self.cdp_manager = CDPBrowserManager()
            browser_context = await self.cdp_manager.launch_and_connect(
                playwright=playwright,
                playwright_proxy=playwright_proxy,
                user_agent=user_agent,
                headless=headless,
            )

            # Display browser information
            browser_info = await self.cdp_manager.get_browser_info()
            utils.logger.info(f"[XiaoHongShuCrawler] CDP browser info: {browser_info}")

            return browser_context

        except Exception as e:
            utils.logger.error(f"[XiaoHongShuCrawler] CDP mode launch failed, falling back to standard mode: {e}")
            # Fall back to standard mode
            chromium = playwright.chromium
            return await self.launch_browser(chromium, playwright_proxy, user_agent, headless)

    async def close(self):
        """Close browser context"""
        # Special handling if using CDP mode
        if self.cdp_manager:
            await self.cdp_manager.cleanup()
            self.cdp_manager = None
        else:
            await self.browser_context.close()
        utils.logger.info("[XiaoHongShuCrawler.close] Browser context closed ...")

    async def get_notice_media(self, note_detail: Dict):
        if not config.ENABLE_GET_MEIDAS:
            utils.logger.info(f"[XiaoHongShuCrawler.get_notice_media] Crawling image mode is not enabled")
            return
        await self.get_note_images(note_detail)
        await self.get_notice_video(note_detail)

    async def get_note_images(self, note_item: Dict):
        """Get note images. Please use get_notice_media

        Args:
            note_item: Note item dictionary
        """
        if not config.ENABLE_GET_MEIDAS:
            return
        note_id = note_item.get("note_id")
        image_list: List[Dict] = note_item.get("image_list", [])

        for img in image_list:
            if img.get("url_default") != "":
                img.update({"url": img.get("url_default")})

        if not image_list:
            return
        picNum = 0
        for pic in image_list:
            url = pic.get("url")
            if not url:
                continue
            content = await self.xhs_client.get_note_media(url)
            await asyncio.sleep(random.random())
            if content is None:
                continue
            extension_file_name = f"{picNum}.jpg"
            picNum += 1
            await xhs_store.update_xhs_note_image(note_id, content, extension_file_name)

    async def get_notice_video(self, note_item: Dict):
        """Get note videos. Please use get_notice_media

        Args:
            note_item: Note item dictionary
        """
        if not config.ENABLE_GET_MEIDAS:
            return
        note_id = note_item.get("note_id")

        videos = xhs_store.get_video_url_arr(note_item)

        if not videos:
            return
        videoNum = 0
        for url in videos:
            content = await self.xhs_client.get_note_media(url)
            await asyncio.sleep(random.random())
            if content is None:
                continue
            extension_file_name = f"{videoNum}.mp4"
            videoNum += 1
            await xhs_store.update_xhs_note_video(note_id, content, extension_file_name)
