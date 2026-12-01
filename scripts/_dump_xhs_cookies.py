"""读取真实 Chrome（CDP 9222）里 xiaohongshu.com 的 cookie 概况（不打印明文）。

2026-10-23：探针报 pong=False，但 `login_by_cookies` 只注入 web_session 并**覆盖**同名
cookie —— 如果 config/xhs_cookies.txt 里存的是过期值，每次运行都会把真实 Chrome 里
本来有效的登录态顶掉。本脚本用于判断「浏览器里有新的有效会话，还是确实全都过期了」。

输出只给 name/长度/指纹/过期时间，不落明文。
用法：vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\_dump_xhs_cookies.py
"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime

from playwright.async_api import async_playwright

CDP = "http://127.0.0.1:9222"
KEYS = ("web_session", "a1", "webId", "gid", "xsecappid", "customerClientId")


async def main() -> None:
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        cks = await ctx.cookies("https://www.xiaohongshu.com")
        print(f"浏览器上下文 cookie 总数：{len(cks)}")
        names = {c["name"] for c in cks}
        print(f"关键键存在情况：{ {k: (k in names) for k in KEYS} }")
        print("-" * 70)
        for c in cks:
            v = str(c.get("value") or "")
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and exp and exp > 0:
                exp_s = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M")
            else:
                exp_s = "session"
            fp = hashlib.md5(v.encode()).hexdigest()[:8] if v else "-"
            print(f"{c['name'][:26]:26s} len={len(v):4d} fp={fp:8s} expires={exp_s}")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
