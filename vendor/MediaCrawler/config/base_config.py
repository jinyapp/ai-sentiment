# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/config/base_config.py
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

# Basic configuration
PLATFORM = "wb"  # Platform, xhs | dy | ks | bili | wb | tieba | zhihu（ai-sentiment：微博优先，运行时可用 --platform 覆盖）

# 是否使用海外版小红书 (rednote.com)
# 开启后 API 走 webapi.rednote.com，cookie 域使用 .rednote.com
XHS_INTERNATIONAL = False

KEYWORDS = "太原民生,太原经济,太原事故,太原维权,太原曝光,太原美食,太原旅游,太原企业,太原教育,太原医疗,太原建设,太原供暖,太原就业,太原房价"  # 太原舆情关键词（英文逗号分隔，三平台共用；2026-08-25 由 7 词扩至 14 词）
LOGIN_TYPE = "qrcode"  # qrcode or phone or cookie
COOKIES = ""
CRAWLER_TYPE = (
    "search"  # Crawling type, search (keyword search) | detail (post details) | creator (creator homepage data)
)
# Whether to enable IP proxy
# ai-sentiment 2026-09-15: 改为 env 驱动（MC_ENABLE_IP_PROXY=1 开启），
# 默认 "0" = 与旧硬编码 False 行为完全一致（不设 env 即回滚）。
# 注意：本文件顶部没有 import os（厂商在 L69 才 import），此处需自带。
import os  # noqa: E402
ENABLE_IP_PROXY = os.getenv("MC_ENABLE_IP_PROXY", "0") == "1"

# Number of proxy IP pools
IP_PROXY_POOL_COUNT = 2

# Proxy IP provider name
# ai-sentiment 2026-09-15: env 可覆盖（MC_IP_PROXY_PROVIDER_NAME），默认仍 kuaidaili。
IP_PROXY_PROVIDER_NAME = os.getenv("MC_IP_PROXY_PROVIDER_NAME", "kuaidaili")  # kuaidaili | wandouhttp | static

# Static proxy configuration (used when IP_PROXY_PROVIDER_NAME is set to "static")
# Format: "http://your_home_domain:port" or "http://user:password@your_home_domain:port"
# ai-sentiment 2026-09-15: env 可覆盖（MC_STATIC_PROXY_URL，由 pipeline/collect_social
# 读 config/proxy.yaml 注入，凭据不入 git）。
STATIC_PROXY_URL = os.getenv("MC_STATIC_PROXY_URL", "")

# Setting to True will not open the browser (headless browser)
# Setting False will open a browser
# If Xiaohongshu keeps scanning the code to log in but fails, open the browser and manually pass the sliding verification code.
# If Douyin keeps prompting failure, open the browser and see if mobile phone number verification appears after scanning the QR code to log in. If it does, manually go through it and try again.
HEADLESS = False

# Whether to save login status
SAVE_LOGIN_STATE = True

# ==================== CDP (Chrome DevTools Protocol) 配置 ====================
# 是否启用 CDP 模式 - 使用用户本地的 Chrome/Edge 浏览器进行爬取，具有更好的反检测能力
# 开启后，会自动检测并启动用户的 Chrome/Edge 浏览器，通过 CDP 协议进行控制
# 该方式使用真实浏览器环境，包括用户的扩展、Cookie 和设置，大幅降低被风控检测的风险
# ai-sentiment（2026-08-31 方案 B，运维笔记 #48）：CDP 开关支持环境变量覆盖
# （MC_ENABLE_CDP_MODE / MC_CDP_CONNECT_EXISTING / MC_CDP_DEBUG_PORT / MC_CDP_HEADLESS），
# 由 collect_social.py 按 config/cdp.yaml 注入；缺省保持厂商默认（关闭），
# 计划任务 / 手动 uv run 不受影响，pipeline 显式开启。注意：base_config 在 import 时
# 即求值，故须在进程启动前设置环境变量（collect_social 用 subprocess env= 注入）。
import os  # noqa: E402

ENABLE_CDP_MODE = os.getenv("MC_ENABLE_CDP_MODE", "0") == "1"

# CDP 调试端口，用于与浏览器通信
# 如果端口被占用，系统会自动尝试下一个可用端口
CDP_DEBUG_PORT = int(os.getenv("MC_CDP_DEBUG_PORT", "9222"))

# 自定义浏览器路径（可选）
# 如果为空，系统会自动检测 Chrome/Edge 的安装路径
# Windows 示例: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
# macOS 示例: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CUSTOM_BROWSER_PATH = ""

# 是否在 CDP 模式下启用无头模式
# 注意：即使设置为 True，某些反检测功能在无头模式下可能无法正常工作
CDP_HEADLESS = os.getenv("MC_CDP_HEADLESS", "0") == "1"

# 浏览器启动超时时间（秒）
BROWSER_LAUNCH_TIMEOUT = 60

# 是否连接用户已打开的浏览器，而不是启动新的浏览器
# 开启后，程序会连接一个已经启用了远程调试的浏览器
# 用户需要在 Chrome 中开启远程调试：chrome://inspect/#remote-debugging
# 或者使用命令行参数启动 Chrome：--remote-debugging-port=9222
# 这种方式反检测效果最好，因为直接使用用户真实浏览器的所有 Cookie、扩展和浏览历史
CDP_CONNECT_EXISTING = os.getenv("MC_CDP_CONNECT_EXISTING", "0") == "1"

# 程序结束时是否自动关闭浏览器
# 设置为 False 可以保持浏览器运行，方便调试
AUTO_CLOSE_BROWSER = True

# Data saving type option configuration, supports: csv, db, json, jsonl, sqlite, excel, postgres. It is best to save to DB, with deduplication function.
SAVE_DATA_OPTION = "jsonl"  # ai-sentiment：jsonl 落盘，由 pipeline/collect_social.py 统一入库

# Data saving path, if not specified by default, it will be saved to the data folder.
SAVE_DATA_PATH = "E:\\workspace\\ai-sentiment\\data\\social_raw"

# Browser file configuration cached by the user's browser
USER_DATA_DIR = "%s_user_data_dir"  # %s will be replaced by platform name

# The number of pages to start crawling starts from the first page by default
START_PAGE = 1

# Control the number of crawled videos/posts
# ai-sentiment：每关键词 20 帖（2026-08-25 由 10 上调，关键词扩至 14 个后提高单量上限）。
# 2026-10-22 流量治理：改为可经 MC_MAX_NOTES_COUNT 覆盖（config/platforms.yaml 的
# notes_per_keyword 按平台注入）——搜索页数≈省流的最直接杠杆，20→10 可省近一半。
CRAWLER_MAX_NOTES_COUNT = int(os.getenv("MC_MAX_NOTES_COUNT", "20") or 20)

# Controlling the number of concurrent crawlers
# ai-sentiment（2026-09-02 B.1 统一节流）：可经 MC_MAX_CONCURRENCY_NUM 覆盖，
# 由 pipeline/collect_social.py 按 config/risk.yaml throttle.max_concurrency 注入。
MAX_CONCURRENCY_NUM = int(os.getenv("MC_MAX_CONCURRENCY_NUM", "1"))

# Whether to enable crawling media mode (including image or video resources), crawling media is not enabled by default
ENABLE_GET_MEIDAS = False

# Whether to enable comment crawling mode. Comment crawling is enabled by default.
# ai-sentiment（2026-09-02 B.1 评论/搜索解耦）：可经 MC_ENABLE_GET_COMMENTS=0 关闭。
# 搜索批关评论（只采帖、快且不吃评论端点风控），评论改由 pipeline 的 detail 补齐批
# 按热度定向抓取——评论失败从此丢不到帖子，也拖不垮整批。
# 三平台 core.py::batch_get_note_comments 均有 `if not config.ENABLE_GET_COMMENTS: return`
# 早退（weibo L236 / xhs L354 / dy L238），故该开关是干净的总闸。
ENABLE_GET_COMMENTS = os.getenv("MC_ENABLE_GET_COMMENTS", "1") == "1"

# 页面媒体资源拦截（ai-sentiment 2026-10-22 流量复盘）。
# 每个分片会新开页面并 goto 平台首页，CDP 模式下真实 Chrome 会把封面图/头像/
# 抖音自动播放的视频流/CSS/字体全下载一遍——这些字节对采集毫无贡献。
# 置 True 后由 tools/net_filter.py 在 page.route 里 abort image/media/font/stylesheet，
# 只放行 document/script/xhr/fetch（API JSON 不受影响）。MC_BLOCK_HEAVY_ASSETS=0 可临时关闭。
BLOCK_HEAVY_ASSETS = os.getenv("MC_BLOCK_HEAVY_ASSETS", "1") == "1"

# CDP 复用已登录 Chrome 时跳过「打开平台首页」（ai-sentiment 2026-10-22）。
# 首页导航的唯一作用是建立登录态/cookie，而 CDP_CONNECT_EXISTING 下 cookie 本来就在
# 浏览器 context 里；导航代价却是整页资源（抖音首页实测 20~25MB/次，且会留下一个
# 后台自动播放的标签）。2026-10-22 实测：wb 6.7MB→1.6MB、dy 25MB→0.12MB/次，故默认 1；
# 置 0 可回退到「打开首页」的旧行为（疑似登录态/签名异常时先关它）。
SKIP_INDEX_GOTO = os.getenv("MC_SKIP_INDEX_GOTO", "1") == "1"

# Control the number of crawled first-level comments (single video/post)
CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = 10

# Whether to enable the mode of crawling second-level comments. By default, crawling of second-level comments is not enabled.
# If the old version of the project uses db, you need to refer to schema/tables.sql line 287 to add table fields.
# ai-sentiment（2026-12-04 分层评论）：改为环境变量驱动，默认仍关。
# 抖音 comment_count 含回复，热点帖主楼:回复 ≈ 1:3~1:5，只有 comment_tiers 的 full 档
# 才置 MC_ENABLE_GET_SUB_COMMENTS=1；其余档保持 0，避免长尾帖白翻回复页。
ENABLE_GET_SUB_COMMENTS = os.getenv("MC_ENABLE_GET_SUB_COMMENTS", "0") == "1"

# ai-sentiment（2026-12-04）：单条主楼的子评论最多翻几页。
# 为什么必须封顶：原实现 while has_more 一直翻，爆款帖某条主楼上千回复 → 单帖请求量失控
# （12-03 实测：主楼 116 条、楼中楼请求数百次，单帖跑半小时）。默认 3 页 ≈ 单楼 60 条。
CRAWLER_MAX_SUB_COMMENT_PAGES = int(os.getenv("MC_MAX_SUB_COMMENT_PAGES", "3") or 3)

# word cloud related
# Whether to enable generating comment word clouds
ENABLE_GET_WORDCLOUD = False
# Custom words and their groups
# Add rule: xx:yy where xx is a custom-added phrase, and yy is the group name to which the phrase xx is assigned.
CUSTOM_WORDS = {
    "零几": "年份",  # Recognize "zero points" as a whole
    "高频词": "专业术语",  # Example custom words
}

# Deactivate (disabled) word file path
STOP_WORDS_FILE = "./docs/hit_stopwords.txt"

# Chinese font file path
FONT_PATH = "./docs/STZHONGS.TTF"

# Crawl interval（请求间固定等待秒数，三平台共用；MediaCrawler 按页/按帖/按评论组等待）
# ai-sentiment：2→5（2026-08-29 风控降频第三轮：请求间距 2.5 倍，配合属地词隔天半量轮换）
# ai-sentiment（2026-09-02 B.1 统一节流）：真源移到项目侧 config/risk.yaml
#   throttle.crawl_max_sleep_sec，经 collect_social 注入 MC_CRAWLER_MAX_SLEEP_SEC。
#   这里只保留缺省值 5（未打本补丁/未注入 env 的手动 uv run 行为不变）。
CRAWLER_MAX_SLEEP_SEC = int(os.getenv("MC_CRAWLER_MAX_SLEEP_SEC", "5"))

# 关键词之间的停顿（秒，2026-11-16 风控补丁）
# 背景：三平台搜索循环**只在翻页后 sleep，词与词之间零间隔** —— 小批量任务
# （事件二次检索 / 热榜转采）把 6~8 个词连着打出去，请求特征极像脚本。
# ai-sentiment：真源为 config/risk.yaml throttle.keyword_gap_sec，经 collect_social
# 注入 MC_KEYWORD_GAP_SEC；缺失/未注入 = 0（旧行为，词间不停顿）。
# 实际等待 = gap × (1 + U(0,0.6)) 抖动，避免固定节拍。
CRAWLER_KEYWORD_GAP_SEC = int(os.getenv("MC_KEYWORD_GAP_SEC", "0"))

# 是否禁用 SSL 证书验证。仅在使用企业代理、Burp Suite、mitmproxy 等会注入自签名证书的中间人代理时设为 True。
# 警告：禁用 SSL 验证将使所有流量暴露于中间人攻击风险，请勿在生产环境中开启。
DISABLE_SSL_VERIFY = False

from .bilibili_config import *
from .xhs_config import *
from .dy_config import *
from .ks_config import *
from .weibo_config import *
from .tieba_config import *
from .zhihu_config import *
