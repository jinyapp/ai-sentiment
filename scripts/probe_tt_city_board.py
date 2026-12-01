# -*- coding: utf-8 -*-
"""探查：今日头条网页「太原」tab + 「太原热榜」入口背后的真实接口（一次性侦察脚本）。

原理：connect_over_cdp 连本机保活 Chrome（config/cdp.yaml，9222），
新开 tab 打开 www.toutiao.com → 列出导航里含城市名/热榜的链接 →
点击「太原」tab → 再找「热榜」入口点击 → 全程记录匹配
hot|board|city|local 的 JSON XHR，输出 URL + 响应样本。

用法（MediaCrawler venv，playwright 同款通道）：
  vendor/MediaCrawler/.venv/Scripts/python.exe scripts/probe_tt_city_board.py
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request

CDP_PORT = 9222
RX = re.compile(r"hot|board|city|local|rank", re.I)


async def main() -> None:
    ws = json.loads(
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5).read()
    )["webSocketDebuggerUrl"]

    from playwright.async_api import async_playwright

    captured: list[tuple[str, int, str]] = []

    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        ctx = b.contexts[0]
        page = await ctx.new_page()

        async def on_resp(resp):
            u = resp.url
            if not RX.search(u) or ".js" in u or ".css" in u or ".png" in u:
                return
            try:
                ct = resp.headers.get("content-type", "")
                if "json" not in ct:
                    return
                body = (await resp.text())[:260]
            except Exception:
                body = "<unreadable>"
            captured.append((u, resp.status, body))

        page.on("response", on_resp)

        print("== goto www.toutiao.com ==")
        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(6000)

        # 导航栏链接清单（文本 + href），找「太原」tab 与热榜入口
        links = await page.eval_on_selector_all(
            "a",
            "els => els.map(e => ({t: (e.innerText||'').trim().slice(0,20), h: e.href||''}))"
            ".filter(x => x.t || x.h)",
        )
        nav = [x for x in links if re.search(r"太原|同城|城市|热榜|board|hot|city|local", (x["t"] + x["h"]), re.I)]
        print("== candidate nav links ==")
        for x in nav[:40]:
            print(f"  [{x['t']}] {x['h']}")

        # 尝试点「太原」tab
        city_tab = page.locator("a", has_text=re.compile(r"^太原$")).first
        try:
            if await city_tab.count() > 0:
                print("== click 太原 tab ==")
                await city_tab.click(timeout=8000)
                await page.wait_for_timeout(6000)
                print("  url now:", page.url)
                # 城市页里再找 热榜 入口
                hb = page.locator("a, div, span", has_text=re.compile(r"太原热榜|热榜")).first
                if await hb.count() > 0:
                    print("== click 热榜 entry ==")
                    await hb.click(timeout=8000)
                    await page.wait_for_timeout(7000)
                    print("  url now:", page.url)
                    # 滚动触发懒加载 XHR
                    await page.mouse.wheel(0, 800)
                    await page.wait_for_timeout(3000)
        except Exception as e:
            print("  click failed:", repr(e)[:200])

        # 页面里嵌入的 RENDER_DATA 也搜一遍 board 线索
        try:
            html = await page.content()
            for kw in ["sub_city", "city_board", "hot-board", "hotBoard", "cityName", "热榜"]:
                for m in list(re.finditer(re.escape(kw), html))[:2]:
                    i = m.start()
                    print(f"RENDER[{kw}] ->", html[max(0, i - 90): i + 160].replace("\n", " ")[:240])
        except Exception as e:
            print("html err", repr(e)[:120])

        print(f"\n== captured JSON XHR ({len(captured)}) ==")
        for u, st, body in captured:
            print(f"\n--- {st} {u[:180]}")
            print(body[:240])

        await page.close()
        await b.close()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    asyncio.run(main())
