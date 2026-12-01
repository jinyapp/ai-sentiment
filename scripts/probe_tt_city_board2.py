# -*- coding: utf-8 -*-
"""探查第二轮：进「太原」同城 tab，找「太原热榜」卡片，抓城市榜接口。"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request

CDP_PORT = 9222
RX = re.compile(r"hot|board|city|local|rank|feed", re.I)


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
            if ".js" in u or ".css" in u or ".png" in u or ".woff" in u:
                return
            if not RX.search(u):
                return
            try:
                ct = resp.headers.get("content-type", "")
                if "json" in ct:
                    body = (await resp.text())[:300]
                else:
                    body = "<" + ct + ">"
            except Exception:
                body = "<unreadable>"
            captured.append((u, resp.status, body))

        page.on("response", on_resp)

        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(7000)

        # 顶栏导航（header/nav/所有精确文本为太原的可点元素）
        nav = await page.eval_on_selector_all(
            "header a, nav a, [class*=nav] a, [class*=tab] a, [class*=Tab] *",
            "els => els.map(e => ({t:(e.innerText||'').trim().slice(0,12), h:e.href||'', tag:e.tagName, cls:(e.className||'').toString().slice(0,40)}))"
            ".filter(x=>x.t)",
        )
        seen = set(); 
        print("== top nav ==")
        for x in nav:
            k = (x["t"], x["h"][:60])
            if k in seen: continue
            seen.add(k)
            print(f"  [{x['tag']} {x['t']}] {x['h'][:100]} cls={x['cls']}")

        shot = r"E:\workspace\ai-sentiment\data\tmp\tt_home.png"
        import os
        os.makedirs(os.path.dirname(shot), exist_ok=True)
        await page.screenshot(path=shot, full_page=False)
        print("home shot:", shot)

        # 点「太原」：任何精确文本=太原 的元素
        clicked = False
        for sel in ["text='太原'", "a:has-text('太原')", "li:has-text('太原')", "span:has-text('太原')", "div:has-text('太原')"]:
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0 and await loc.is_visible():
                    txt = (await loc.inner_text()).strip()
                    if txt in ("太原", "太原市") or len(txt) <= 4:
                        print(f"== click {sel} text={txt} ==")
                        await loc.click(timeout=6000)
                        clicked = True
                        break
            except Exception as e:
                print("  try", sel, repr(e)[:80])
        if clicked:
            await page.wait_for_timeout(7000)
            print("city url:", page.url)
            shot2 = r"E:\workspace\ai-sentiment\data\tmp\tt_city.png"
            await page.screenshot(path=shot2, full_page=False)
            print("city shot:", shot2)
            # 城市页找「太原热榜」
            try:
                hb = page.locator("text='太原热榜'").first
                if await hb.count() > 0:
                    print("== found 太原热榜, click ==")
                    await hb.click(timeout=6000)
                    await page.wait_for_timeout(7000)
                    print("board url:", page.url)
                    await page.mouse.wheel(0, 900)
                    await page.wait_for_timeout(3500)
                    shot3 = r"E:\workspace\ai-sentiment\data\tmp\tt_board.png"
                    await page.screenshot(path=shot3, full_page=False)
                    print("board shot:", shot3)
                else:
                    print("no 太原热榜 text on city page; links w/ board:")
                    links = await page.eval_on_selector_all(
                        "a", "els=>els.map(e=>({t:(e.innerText||'').trim().slice(0,16),h:e.href||''}))"
                             ".filter(x=>/热榜|board|hot/i.test(x.t+x.h))")
                    for x in links[:20]: print("  ", x["t"], x["h"][:110])
            except Exception as e:
                print("hb click err", repr(e)[:150])
        else:
            print("太原 tab not found")

        print(f"\n== captured ({len(captured)}) ==")
        last = set()
        for u, st, body in captured:
            key = re.sub(r"_signature=[^&]*", "", u.split("?")[0])
            if key in last and "feed" not in key and "board" not in key:
                continue
            print(f"\n--- {st} {u[:200]}")
            print(body[:280])
        await page.close()
        await b.close()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    asyncio.run(main())
