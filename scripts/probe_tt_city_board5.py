# -*- coding: utf-8 -*-
"""探查第五轮：移动 UA context 访问 m.toutiao.com 同城 + 探测 hot-event 城市榜变体路径。"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request

CDP_PORT = 9222
RX = re.compile(r"hot|board|city|local|rank|region", re.I)
MUA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
       "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


async def main() -> None:
    ws = json.loads(
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5).read()
    )["webSocketDebuggerUrl"]
    from playwright.async_api import async_playwright

    captured: list[tuple[str, int, str]] = []

    async def on_resp(resp):
        u = resp.url
        if any(x in u for x in (".js", ".css", ".png", ".svg", ".woff", ".webp", ".ico")):
            return
        if not RX.search(u):
            return
        try:
            ct = resp.headers.get("content-type", "")
            body = (await resp.text())[:400] if "json" in ct else "<" + ct[:40] + ">"
        except Exception:
            body = "<unreadable>"
        captured.append((u, resp.status, body))

    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        ctx = await b.new_context(user_agent=MUA, viewport={"width": 390, "height": 844},
                                  is_mobile=True, has_touch=True)
        m = await ctx.new_page()
        m.on("response", on_resp)
        for u in [
            "https://m.toutiao.com/",
            "https://m.toutiao.com/ch/local/",
            "https://m.toutiao.com/hot-board/",
        ]:
            try:
                before = len(captured)
                await m.goto(u, wait_until="domcontentloaded", timeout=30000)
                await m.wait_for_timeout(6000)
                print("B:", u, "->", m.url)
                body = re.sub(r"\s+", " ", await m.inner_text("body"))[:280]
                print("   body:", body)
                links = await m.eval_on_selector_all(
                    "a", "els=>els.map(e=>({t:(e.innerText||'').trim().slice(0,14),h:e.href||''}))"
                         ".filter(x=>/热榜|太原|同城|city|local|board/i.test(x.t+x.h))")
                for x in links[:15]:
                    print("   link:", x["t"], x["h"][:110])
                for uu, st, bb in captured[before:]:
                    print(f"   XHR {st} {uu[:170]}")
                    print("      ", bb[:200])
            except Exception as ex:
                print("B err", u, repr(ex)[:150])
        await ctx.close()
        await b.close()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    asyncio.run(main())
