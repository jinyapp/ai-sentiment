# -*- coding: utf-8 -*-
"""探查第三轮：枚举顶栏 DOM（含非 a 标签）→ 点「太原」→ 找「太原热榜」→ 抓城市榜接口。"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request

CDP_PORT = 9222
RX = re.compile(r"hot|board|city|local|rank|feed|region", re.I)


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
            if ".js" in u or ".css" in u or ".png" in u or ".svg" in u or ".woff" in u or ".webp" in u:
                return
            if not RX.search(u):
                return
            try:
                ct = resp.headers.get("content-type", "")
                body = (await resp.text())[:400] if "json" in ct else "<" + ct + ">"
            except Exception:
                body = "<unreadable>"
            captured.append((u, resp.status, body))

        page.on("response", on_resp)

        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(7000)

        # A) 顶栏 70px 内全部文本节点
        tops = await page.evaluate("""
        () => {
          const out = [];
          for (const el of document.querySelectorAll('body *')) {
            const r = el.getBoundingClientRect();
            if (r.top < 70 && r.height > 8 && r.width > 4 && el.children.length === 0) {
              const t = (el.innerText || '').trim();
              if (t && t.length < 12) out.push({t, tag: el.tagName, cls: (el.className||'').toString().slice(0,46), x: Math.round(r.left), y: Math.round(r.top)});
            }
          }
          return out.slice(0, 80);
        }
        """)
        print("== top bar items ==")
        seen = set()
        for x in tops:
            k = (x["t"], x["x"])
            if k in seen: continue
            seen.add(k)
            print(f"  [{x['tag']}] '{x['t']}' x={x['x']} y={x['y']} cls={x['cls']}")

        # B) 点击文字恰为「太原」的顶部元素
        ok = await page.evaluate("""
        () => {
          for (const el of document.querySelectorAll('body *')) {
            const r = el.getBoundingClientRect();
            const t = (el.innerText || '').trim();
            if (r.top < 70 && (t === '太原' || t === '太原市')) { el.click(); return t + '@' + Math.round(r.left); }
          }
          return null;
        }
        """)
        print("clicked:", ok)
        if ok:
            await page.wait_for_timeout(8000)
            print("city url:", page.url)
            # C) 城市页里找「太原热榜」并点它/点「更多」
            hb = await page.evaluate("""
            () => {
              const els = [...document.querySelectorAll('body *')].filter(e =>
                (e.innerText || '').trim().match(/^(太原热榜|头条热榜|热榜)$/) && e.children.length === 0);
              return els.map(e => {
                const r = e.getBoundingClientRect();
                const p = e.closest('a');
                return {t: e.innerText.trim(), tag: e.tagName, cls: (e.className||'').toString().slice(0,50),
                        x: Math.round(r.left), y: Math.round(r.top), href: p ? p.href : null};
              });
            }
            """)
            print("board entries:", json.dumps(hb, ensure_ascii=False)[:800])
            if hb:
                await page.evaluate("""
                () => {
                  const els = [...document.querySelectorAll('body *')].filter(e =>
                    (e.innerText || '').trim().match(/^(太原热榜|热榜)$/) && e.children.length === 0);
                  if (els.length) els[0].click();
                }
                """)
                await page.wait_for_timeout(8000)
                print("board url:", page.url)
                # 榜单页里提取榜单位文本
                titles = await page.evaluate("""
                () => [...document.querySelectorAll('a')].map(e => (e.innerText||'').trim())
                       .filter(t => t.length > 6 && t.length < 40).slice(0, 40)
                """)
                print("page titles:", json.dumps(titles, ensure_ascii=False)[:1500])
        else:
            # 城市 tab 不在首页顶部 → 直接访问同城频道猜测 URL
            for u in [
                "https://www.toutiao.com/?LOCAL_CITY=%E5%A4%AA%E5%8E%9F",
                "https://www.toutiao.com/ch/news_local/",
            ]:
                print("== try", u)
                before = len(captured)
                try:
                    await page.goto(u, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(6000)
                    print("  final url:", page.url)
                    body_txt = re.sub(r"\s+", " ", await page.inner_text("body"))[:300]
                    print("  body:", body_txt)
                    for uu, st, bb in captured[before:]:
                        if "board" in uu or "city" in uu or "local" in uu:
                            print(f"  XHR {st} {uu[:160]}")
                            print("   ", bb[:200])
                except Exception as e:
                    print("  goto err", repr(e)[:120])

        print(f"\n== all captured ({len(captured)}) ==")
        for u, st, body in captured:
            print(f"\n--- {st} {u[:210]}")
            print(body[:300])

        await page.close()
        await b.close()


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    asyncio.run(main())
