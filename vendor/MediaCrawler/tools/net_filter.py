"""资源拦截补丁（ai-sentiment 2026-10-22，2026-12-10 扩到 context 层 + 加诊断）。

为什么（流量复盘 2026-10-22）：采集本身只发 httpx API 请求（JSON 文本），但每个
**分片**都会新开一个页面并 `goto` 平台首页（微博/抖音/小红书）。CDP 模式下这个页面
是真实 Chrome，会把首页的封面图、头像、**抖音自动播放的短视频流**、CSS、字体一起拉下来。
全量批一天 7 个分片 × N 个平台，这部分纯属白烧流量——数据一个字节都不来自它。

做法：`route("**/*")` 里按 resource_type 直接 abort，只放行 document/script/xhr/fetch。
不放行 xhr/fetch 会打断页面自己的签名/风控探测，故只拦纯媒体资源。

2026-12-10 两处改动：
  ① **挂到 context 而不是单页**：原来只 `page.route`，只有 `core.py:98` 那个
     context_page 受保护，之后任何 `new_page()` 出来的页面都是全裸的。改用
     `page.context.route`，一次覆盖该 context 下所有页面（含未来新建的）。
     注册失败的极端情况回落单页，行为与旧版一致。
  ② **加诊断（默认关）**：`MC_NET_DIAG=1` 时统计「没拦但单请求 > 150 KB」的请求，
     每 30 秒打印一次 Top 8（URL 去参数 + 资源类型 + 累计 MB）。用途：12-10 实测
     dy 单帖 detail 仍花 15.6 MB（关拦截是 42.9 MB），说明媒体层已经拦干净，剩下的是
     页面底噪，但具体落在哪个 URL 一直靠猜。开了这个开关跑几帖就能看见真身。
     关着的时候零开销（只多一个 env 判断）。

开关：`config/base_config.py` 的 `BLOCK_HEAVY_ASSETS`，可用环境变量
`MC_BLOCK_HEAVY_ASSETS=0` 临时关闭（排查「页面行为异常」时第一时间先关它）。
"""
from __future__ import annotations

import asyncio
import os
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

# 已挂过 route 的 context（按 id 去重：同一进程里重复注册会让每个请求走两遍 handler）
_ROUTED: set[int] = set()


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


# ─────────────────── 诊断（MC_NET_DIAG=1）───────────────────
_DIAG_MIN_BYTES = 150 * 1024
_DIAG_MAX_KEYS = 300


def _diag_key(url: str) -> str:
    """去掉 query 后截断，把同构请求聚成一类（抖音的 URL 查询串每次都不同）。"""
    return (url or "").split("?")[0][:90]


def _dump_diag(big: dict, platform: str) -> None:
    if not big:
        utils.logger.info(f"[net_filter]{('/' + platform) if platform else ''} 诊断："
                          f"未拦请求均 < {_DIAG_MIN_BYTES // 1024} KB")
        return
    top = sorted(big.items(), key=lambda kv: -kv[1][1])[:8]
    lines = [f"  {kb / 1024:7.1f} MB ×{cnt:4d} [{rt}] {u}"
             for u, (cnt, kb, rt) in top]
    utils.logger.info(f"[net_filter]{('/' + platform) if platform else ''} "
                      f"诊断：未拦大请求 Top {len(top)}（累计）\n" + "\n".join(lines))


async def _diag_loop(big: dict, platform: str) -> None:
    while True:
        await asyncio.sleep(15)
        _dump_diag(big, platform)


# ─────────────────── 主入口 ───────────────────

async def block_heavy_assets(page, platform: str = "") -> None:
    """给 context 挂一个拦媒体资源的 route；失败只告警，绝不影响采集主流程。"""
    if not getattr(config, "BLOCK_HEAVY_ASSETS", False):
        return
    blocked_hits = 0
    diag = os.getenv("MC_NET_DIAG", "0") == "1"
    big: dict[str, list] = {}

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

    # 优先挂 context：一次覆盖该 context 下所有页面（含后续 new_page 出来的）
    ctx = getattr(page, "context", None)
    registered = "page"
    try:
        if ctx is not None and id(ctx) not in _ROUTED:
            await ctx.route("**/*", _handler)
            _ROUTED.add(id(ctx))
            registered = "context"
        elif ctx is not None and id(ctx) in _ROUTED:
            registered = "context(已注册)"
        else:
            await page.route("**/*", _handler)
    except Exception as exc:  # noqa: BLE001
        utils.logger.warning(f"[net_filter] context 层注册失败（回落单页）: {exc}")
        try:
            await page.route("**/*", _handler)
            registered = "page(回落)"
        except Exception as exc2:  # noqa: BLE001
            utils.logger.warning(f"[net_filter] 注册资源拦截失败（忽略）: {exc2}")
            return

    utils.logger.info(
        f"[net_filter]{('/' + platform) if platform else ''} 已拦截 image/media/font/"
        f"stylesheet（{registered}；MC_BLOCK_HEAVY_ASSETS=0 可关）")

    if not diag:
        return

    async def _on_response(resp):
        try:
            req = resp.request
            if _is_heavy(req):
                return
            sizes = await req.sizes()
            n = int(sizes.get("responseBodySize") or 0)
            if n < _DIAG_MIN_BYTES:
                return
            key = _diag_key(req.url)
            e = big.get(key)
            if e is None:
                if len(big) >= _DIAG_MAX_KEYS:
                    return
                e = big[key] = [0, 0, req.resource_type]
            e[0] += 1
            e[1] += n // 1024
        except Exception:  # noqa: BLE001
            pass

    try:
        page.on("response", _on_response)
        asyncio.create_task(_diag_loop(big, platform))
        utils.logger.info(f"[net_filter] 诊断开启（MC_NET_DIAG=1）：统计单请求 > "
                          f"{_DIAG_MIN_BYTES // 1024} KB 的未拦请求，每 15s 打印 Top 8")
    except Exception as exc:  # noqa: BLE001
        utils.logger.warning(f"[net_filter] 诊断钩子注册失败（忽略）: {exc}")
