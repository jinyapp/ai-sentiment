# -*- coding: utf-8 -*-
"""探查第四轮：A) PC 点右上「太原」→ dump 展开面板找热榜入口；B) 移动 UA 开 m.toutiao.com 找同城/热榜。"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request

CDP_PORT = 9222
RX = re.compile(r"hot|board|city|local|rank|feed|region|tongcheng", re.I)
MUA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
       "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


async def main() -> None:
    ws = json.loads(
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5).read()
    )["webSocketDebuggerUrl"]
    from playwright.async_api import async_playwright

    captured: list[tuple[str, str, int, str]] = []

    async def on_resp(resp):
        u = resp.url
        if any(x in u for x in (".js", ".css", ".png", ".svg", ".woff", ".webp", ".ico", "gif")):
            return
        if not RX.search(u):
            return
        try:
            ct = resp.headers.get("content-type", "")
            body = (await resp.text())[:400] if "json" in ct else "<" + ct[:40] + ">"
        except Exception:
            body = "<unreadable>"
        captured.append((u, resp.request.method if False else "GET", resp.status, body))

    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        ctx = b.contexts[0]

        # ---------- A) PC 城市面板 ----------
        page = await ctx.new_page()
        page.on("response", on_resp)
        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(6000)
        try:
            span = page.locator("span", has_text=re.compile(r"^太原$")).first
            box = await span.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                print("A: real-click 太原 @", {k: int(v) for k, v in box.items() if k in ('x','y')})
            await page.wait_for_timeout(4000)
            panel = await page.evaluate("""
            () => {
              const out = [];
              for (const el of document.querySelectorAll('body *')) {
                const r = el.getBoundingClientRect();
                if (r.top > 30 && r.top < 500 && r.right > 1100 && el.children.length === 0) {
                  const t = (el.innerText || '').trim();
                  if (t && t.length < 20) out.push({t, tag: el.tagName, href: el.closest('a') ? el.closest('a').href : null});
                }
              }
              return out.slice(0, 60);
            }
            """)
            print("A: panel items:")
            for x in panel:
                print(f"   [{x['tag']}] '{x['t']}' {x['href'] or ''}")
            # 面板里若有「热榜/更多本地」，真实点击它
            hb = await page.evaluate("""
            () => {
              const els=[...document.querySelectorAll('body *')].filter(e=>{
                const t=(e.innerText||'').trim();
                return e.children.length===0 && /热榜|更多本地|本地热点/.test(t) && t.length<12;
              });
              return els.map(e=>{const r=e.getBoundingClientRect();const a=e.closest('a');
                return {t:e.innerText.trim(),x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2),href:a?a.href:null};});
            }
            """)
            print("A: board-ish:", json.dumps(hb, ensure_ascii=False))
            for e in hb[:2]:
                if e.get("href"):
                    print("A: goto href", e["href"])
                    await page.goto(e["href"], wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(6000)
                    print("A: final", page.url)
                    break
                if e.get("x"):
                    await page.mouse.click(e["x"], e["y"])
                    await page.wait_for_timeout(6000)
                    print("A: clicked", e["t"], "->", page.url)
                    break
            titles = await page.evaluate("""() => [...document.querySelectorAll('a')].map(e=>(e.innerText||'').trim()).filter(t=>t.length>6&&t.length<45).slice(0,30)""")
            print("A: page titles:", json.dumps(titles, ensure_ascii=False)[:900])
        except Exception as ex:
            print("A err", repr(ex)[:200])
        finally:
            await page.close()

        # ---------- B) 移动 UA m.toutiao.com ----------
        m = await ctx.new_page()
        m.on("response", on_resp)
        await m.set_user_agent(MUA)
        for u in ["https://m.toutiao.com/", "https://m.toutiao.com/ch/local/"]:
            try:
                before = len(captured)
                await m.goto(u, wait_until="domcontentloaded", timeout=30000)
                await m.wait_for_timeout(6000)
                print("B:", u, "->", m.url)
                body = re.sub(r"\s+", " ", await m.inner_text("body"))[:260]
                print("   body:", body)
                for uu, mm, st, bb in captured[before:]:
                    print(f"   XHR {st} {uu[:170]}")
                    print("      ", bb[:220])
            except Exception as ex:
                print("B err", u, repr(ex)[:150])
        await m.close()

        await b.close()
        print(f"\n===== total captured {len(captured)} =====")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    asyncio.run(main())
