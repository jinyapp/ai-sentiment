# -*- coding: utf-8 -*-
"""探查第八轮（映射轮）：逐个 JS 几何点击顶栏频道 TAB，抓每个 TAB 触发的
api/pc/list/feed 的 channel_id/category/city 参数，产出「TAB → 接口参数」映射表。
再用 python requests（无 cookie、去 msToken/a_bogus）重放城市 feed，验证纯 requests 直采可行性。

round7 教训：真实 tab 在 y≈376 且 rect.width=0（被 transform 折叠），locator.click 全 timeout；
本版用 page.evaluate 里强制 scrollIntoView + 直接对 feed-default-nav-item 逐字匹配点击。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode

CDP_PORT = 9222
OUT = Path(r"E:\workspace\ai-sentiment\data\tmp\tt_board_probe8.json")
report: dict = {"tabs": {}, "replay": [], "notes": []}
captured: list[dict] = []


def note(s: str) -> None:
    print(f"[note] {s}")
    report["notes"].append(s)


def short(u: str) -> str:
    return re.sub(r"(msToken|a_bogus|_signature)=[^&]*", r"\1=…", u)


async def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ws = json.loads(
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5).read()
    )["webSocketDebuggerUrl"]
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        ctx = b.contexts[0]
        page = await ctx.new_page()

        async def on_resp(resp):
            u = resp.url
            if "list/feed" not in u and "hot-board" not in u:
                return
            try:
                j = json.loads(await resp.text())
            except Exception:
                return
            q = parse_qs(urlsplit(u).query)
            data = j.get("data") or []
            titles = [str(d.get("title") or d.get("Title") or "") for d in data]
            captured.append({
                "url": u,
                "params": {k: v[0] for k, v in q.items()
                           if k in ("channel_id", "category", "city", "offset",
                                    "max_behot_time", "source", "device_platform")},
                "n": len(titles),
                "local_hits": sum(1 for t in titles if re.search("太原|山西", t)),
                "titles_head": [t[:40] for t in titles[:6]],
            })

        page.on("response", on_resp)
        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(7000)

        async def click_tab(text: str) -> bool:
            """DOM 精确文本匹配 + el.click()（不依赖可见性）。"""
            return await page.evaluate("""
            (text) => {
              const els = [...document.querySelectorAll(
                '.feed-default-nav-item, .ttp-city-selector-current-name, .more-btn, [class*=nav-item]')];
              for (const el of els) {
                if ((el.innerText || '').trim() === text) { el.click(); return true; }
              }
              // 兜底：全站任何叶子元素精确等于 text
              for (const el of document.querySelectorAll('body *')) {
                if (el.children.length === 0 && (el.innerText||'').trim() === text) { el.click(); return true; }
              }
              return false;
            }
            """, text)

        async def watch(label: str, before: int) -> None:
            await page.wait_for_timeout(7000)
            await page.mouse.wheel(0, 1400)
            await page.wait_for_timeout(3500)
            news = captured[before:]
            report["tabs"][label] = news[-3:] if news else []
            if news:
                f = news[-1]
                print(f"  [{label}] {json.dumps(f['params'], ensure_ascii=False)} "
                      f"n={f['n']} local={f['local_hits']} head={f['titles_head'][:3]}")
            else:
                note(f"[{label}] 未触发 feed 请求")

        # 普通频道 TAB
        for t in ["推荐", "视频", "财经", "科技", "热点", "国际"]:
            before = len(captured)
            if await click_tab(t):
                await watch(t, before)
            else:
                note(f"[{t}] 未找到可点元素")

        # 太原（城市选择器）：先点 current-name 展开，再点面板里的城市
        before = len(captured)
        if await click_tab("太原"):
            await page.wait_for_timeout(3000)
            # 展开面板里再点一次「太原」城市项（若有二级）
            await page.evaluate("""
            () => {
              const els = [...document.querySelectorAll('[class*=city-selector] [class*=item], [class*=city] li, [class*=dropdown] *')]
                 .filter(e => (e.innerText||'').trim()==='太原' && e.children.length===0);
              if (els[els.length-1]) els[els.length-1].click();
            }
            """)
            await watch("太原(城市)", before)
        else:
            note("[太原] 未找到可点元素")

        city_feed = next((f["url"] for f in reversed(captured)
                          if "list/feed" in f["url"] and
                          (f["params"].get("city") or f["params"].get("category", "").find("city") >= 0)), None)
        # 若没显式 city 参数，取太原那一段最后一条 feed
        if not city_feed:
            seg = report["tabs"].get("太原(城市)") or []
            city_feed = seg[-1]["url"] if seg else None

        note(f"城市 feed 原始 URL: {short(city_feed) if city_feed else 'None'}")
        await page.close()
        await b.close()

    # requests 无 cookie 去签名重放
    import requests
    s = requests.Session()
    h = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"),
         "Referer": "https://www.toutiao.com/", "Accept": "application/json, text/plain, */*"}

    def strip_replay(name, full_url):
        base = urlsplit(full_url)
        q = {k: v[0] for k, v in parse_qs(base.query).items()
             if k not in ("msToken", "a_bogus")}
        u = f"{base.scheme}://{base.netloc}{base.path}?" + urlencode(q)
        rec = {"name": name, "url": short(u)[:260]}
        try:
            r = s.get(u, headers=h, timeout=15)
            rec["status"] = r.status_code
            rec["len"] = len(r.text)
            try:
                j = r.json()
                data = j.get("data") or []
                tt = [str(d.get("title") or "") for d in data]
                rec.update(n=len(tt), local_hits=sum(1 for t in tt if re.search("太原|山西", t)),
                           titles_head=[t[:36] for t in tt[:6]])
            except Exception:
                rec["body_head"] = r.text[:140]
        except Exception as e:
            rec["error"] = repr(e)[:120]
        report["replay"].append(rec)
        print(f"== REPLAY [{name}] {json.dumps({k: v for k, v in rec.items() if k != 'url'}, ensure_ascii=False)[:420]}")

    if city_feed:
        strip_replay("城市feed-去签名无cookie", city_feed)
    # 全国热榜板（已知稳定，作对照基线）
    strip_replay("hot-board-全国无cookie",
                 "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc")

    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n== 报告已写 {OUT} ==")


if __name__ == "__main__":
    asyncio.run(main())
