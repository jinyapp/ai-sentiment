"""CDP Chrome 残留标签清扫（2026-10-22）。

问题（实测数据）：MediaCrawler 的 CDP 复用模式「关连接不关页面」，每个采集分片都会
留下一个平台首页标签。一天下来堆到 **23 个抖音首页标签，全部在后台自动播视频**：
空转 12 秒下载 50MB（≈4MB/s），关掉后 0.02MB/s（降 200 倍）。批次切手机出口时这些
标签直接烧手机流量——10-22 全量批「收 177MB / 发 102MB」里最说不通的那部分就是它。

调用点：
  ① `collect_social` 每个采集分片结束后（防止跨分片累积）；
  ② 批次收尾；
  ③ `health_check` 每轮（兜底，清掉手动跑/异常中断留下的残页）。
"""
from __future__ import annotations

import json
import urllib.request

CDP = "http://127.0.0.1:9222"
DOMAINS = ("douyin.com", "weibo.com", "xiaohongshu.com", "toutiao.com")

# 平台短名 → 域名（2026-10-22）：停采平台的标签一律关掉，即使别的平台正在跑批次，
# 也不会误伤正在用的页面（只关自己这一个域名）。
PLATFORM_DOMAINS = {
    "xhs": "xiaohongshu.com",
    "wb": "weibo.com",
    "dy": "douyin.com",
    "tt": "toutiao.com",
    "ks": "kuaishou.com",
    "bili": "bilibili.com",
    "tieba": "tieba.baidu.com",
    "zhihu": "zhihu.com",
}


def list_pages() -> list[dict]:
    try:
        with urllib.request.urlopen(f"{CDP}/json/list", timeout=5) as r:
            return [t for t in json.load(r) if t.get("type") == "page"]
    except Exception:
        return []


def close_for_platforms(platforms, dry_run: bool = False, verbose: bool = False) -> int:
    """关闭指定平台的标签页（按短名 → 域名映射），返回关闭数量。

    与 close_stray 的区别：只关点名的平台，可在**别的平台正在采集中**安全调用。
    用于停采平台（config/platforms.yaml disabled）——停采后浏览器里的残页不会自己消失，
    而残页会随 Chrome 保活重启被反复还原，表现成「明明停采了，窗口还天天弹」。
    """
    domains = tuple(PLATFORM_DOMAINS[p] for p in platforms if p in PLATFORM_DOMAINS)
    if not domains:
        return 0
    return close_stray(domains=domains, dry_run=dry_run, verbose=verbose)


def close_stray(domains=DOMAINS, dry_run: bool = False, verbose: bool = False) -> int:
    """关闭 URL 命中 domains 的标签页，返回关闭数量。CDP 未运行时静默返回 0。"""
    pages = list_pages()
    if not pages:
        return 0
    targets = [t for t in pages if any(d in (t.get("url") or "") for d in domains)]
    if not targets:
        return 0
    if dry_run:
        for t in targets:
            print("   -", (t.get("url") or "")[:100])
        return len(targets)
    ok = 0
    for t in targets:
        try:
            with urllib.request.urlopen(f"{CDP}/json/close/{t['id']}", timeout=5) as r:
                r.read()
            ok += 1
        except Exception:
            pass
    if verbose and ok:
        print(f"[tabs] 已关闭 {ok} 个残留平台标签（{len(pages) - ok} 个保留）")
    return ok
