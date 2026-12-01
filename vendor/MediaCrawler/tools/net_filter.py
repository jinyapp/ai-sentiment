"""资源拦截补丁（ai-sentiment 2026-10-22）：页面导航时拦掉图片/视频/字体/样式。

为什么（流量复盘 2026-10-22）：采集本身只发 httpx API 请求（JSON 文本），但每个
**分片**都会新开一个页面并 `goto` 平台首页（微博/抖音/小红书）。CDP 模式下这个页面
是真实 Chrome，会把首页的封面图、头像、**抖音自动播放的短视频流**、CSS、字体一起拉下来。
全量批一天 7 个分片 × N 个平台，这部分纯属白烧流量——数据一个字节都不来自它。

做法：`page.route("**/*")` 里按 resource_type 直接 abort，只放行 document/script/xhr/fetch。
不放行 xhr/fetch 会打断页面自己的签名/风控探测，故只拦纯媒体资源。

开关：`config/base_config.py` 的 `BLOCK_HEAVY_ASSETS`，可用环境变量
`MC_BLOCK_HEAVY_ASSETS=0` 临时关闭（排查「页面行为异常」时第一时间先关它）。
"""
from __future__ import annotations

import re

import config
from tools import utils

# ① 按资源类型拦（微博/小红书首页的封面图、CSS、字体都走这个口径）
_BLOCKED_TYPES = {"image", "media", "font", "stylesheet"}

# ② 按 URL 特征拦（关键！2026-10-22 实测：抖音首页的短视频是 fetch/xhr 拉的分片，
#    resource_type 既不是 image 也不是 media，只按类型拦会漏 20~40MB/次导航）
_MEDIA_EXT = re.compile(
    r"\.(mp4|m4s|m3u8|flv|ts|webp|jpe?g|png|gif|avif|bmp|ico"
    r"|woff2?|ttf|otf|eot|css)(\?|#|$)", re.I)
# 视频/图片 CDN 域名（抖音系）；静态 JS 域名（douyinstatic 等）不在此列，避免打断页面脚本
_MEDIA_HOSTS = ("douyinvod.com", "douyinpic.com", "byteimg.com", "ibyteimg.com",
                "zjcdn.com", "ixigua.com", "douyinstatic.com/obj/tos-cn" )

# 轻量入口页：CDP 复用已登录 Chrome 时，导航首页只为让页面落到「平台 origin」上
# （抖音 client.pong 要读 window.localStorage，about:blank 会 SecurityError），
# 而首页正文会拉几十 MB 媒体。robots.txt 同源、几 KB，满足 origin 需求。
_LIGHT_ENTRY = {
    "wb": "https://weibo.com/robots.txt",
    "dy": "https://www.douyin.com/robots.txt",
    "xhs": "https://www.xiaohongshu.com/robots.txt",
}


def light_entry(platform: str, default_url: str) -> str:
    """CDP + SKIP_INDEX_GOTO 时返回轻量同源页，否则返回原首页地址。"""
    if getattr(config, "SKIP_INDEX_GOTO", False) and getattr(config, "CDP_CONNECT_EXISTING", False):
        return _LIGHT_ENTRY.get(platform, default_url)
    return default_url


def _is_heavy(req) -> bool:
    if req.resource_type in _BLOCKED_TYPES:
        return True
    url = req.url or ""
    if _MEDIA_EXT.search(url):
        return True
    low = url.lower()
    return any(h in low for h in _MEDIA_HOSTS)


async def block_heavy_assets(page, platform: str = "") -> None:
    """给页面挂一个拦媒体资源的 route；失败只告警，绝不影响采集主流程。"""
    if not getattr(config, "BLOCK_HEAVY_ASSETS", False):
        return
    blocked_hits = 0

    async def _handler(route):
        nonlocal blocked_hits
        try:
            if _is_heavy(route.request):
                blocked_hits += 1
                await route.abort()
            else:
                await route.continue_()
        except Exception:  # noqa: BLE001 - 页面关闭/超时时的竞态，直接放弃该请求控制
            try:
                await route.continue_()
            except Exception:
                pass

    try:
        await page.route("**/*", _handler)
        utils.logger.info(
            f"[net_filter]{('/' + platform) if platform else ''} 已拦截 image/media/font/"
            f"stylesheet（省流量；MC_BLOCK_HEAVY_ASSETS=0 可关）")
    except Exception as exc:  # noqa: BLE001
        utils.logger.warning(f"[net_filter] 注册资源拦截失败（忽略）: {exc}")
