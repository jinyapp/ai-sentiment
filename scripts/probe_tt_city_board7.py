# -*- coding: utf-8 -*-
"""探查第七轮：锁定顶栏频道 TAB（关注/推荐/太原/视频/财经/科技/热点/国际/更多）行，
点真·「太原」tab，抓城市 feed 的 channel_id/category 参数，并用页内 fetch 做免签名/免 cookie 实验，
回答接入成本问题：api/pc/list/feed 的 msToken/a_bogus 是否必需。

用法：vendor/MediaCrawler/.venv/Scripts/python.exe scripts/probe_tt_city_board7.py
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

CDP_PORT = 9222
OUT = Path(r"E:\workspace\ai-sentiment\data\tmp\tt_board_probe7.json")
TAB_NAMES = ["关注", "推荐", "太原", "视频", "财经", "科技", "热点", "国际", "更多"]
report: dict = {"tab_row": [], "city_feed_requests": [], "experiments": [], "notes": []}


def note(s: str) -> None:
    print(f"[note] {s}")
    report["notes"].append(s)


def short(u: str) -> str:
    return re.sub(r"(msToken|a_bogus|_signature|as|cp|verifyFp|fp)=[^&]*", r"\1=…", u)


async def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ws = json.loads(
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5).read()
    )["webSocketDebuggerUrl"]
    from playwright.async_api import async_playwright

    feeds: list[dict] = []
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        ctx = b.contexts[0]
        page = await ctx.new_page()

        async def on_resp(resp):
            u = resp.url
            if "api/pc/list/feed" not in u and "hot-board" not in u and "api/pc/feed" not in u:
                return
            try:
                body = await resp.text()
            except Exception:
                body = ""
            q = parse_qs(urlsplit(u).query)
            titles: list[str] = []
            try:
                j = json.loads(body)
                for d in (j.get("data") or [])[:20]:
                    titles.append(str(d.get("title") or d.get("Title") or "")[:40])
            except Exception:
                pass
            feeds.append({
                "when": "pre-click" if not report["tab_row"] else "post",
                "url": short(u)[:400],
                "params": {k: v[0][:60] for k, v in q.items()},
                "n_titles": len(titles),
                "local_hits": sum(1 for t in titles if re.search("太原|山西", t)),
                "titles_head": titles[:6],
            })

        page.on("response", on_resp)
        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(7000)

        # 1) 枚举精确等于 TAB 名的元素（不限 y，拿坐标）
        row = await page.evaluate("""
        (names) => {
          const out = [];
          for (const el of document.querySelectorAll('body *')) {
            const t = (el.innerText || '').trim();
            if (names.includes(t) && el.children.length === 0) {
              const r = el.getBoundingClientRect();
              const a = el.closest('a');
              out.push({t, tag: el.tagName, cls: (el.className||'').toString().slice(0,60),
                        x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width),
                        href: a ? a.href : null});
            }
          }
          return out;
        }
        """, TAB_NAMES)
        report["tab_row"] = row
        for x in row:
            print(f"  tab '{x['t']}' y={x['y']} x={x['x']} {x['tag']} cls={x['cls']} href={x['href']}")

        # 2) 点 nav 行（y>60）里文本=太原 的元素；记录点击前后 feeds
        clicked = await page.evaluate("""
        (names) => {
          for (const el of document.querySelectorAll('body *')) {
            const t = (e => (e.innerText||'').trim())(el);
            const r = el.getBoundingClientRect();
            if (t === '太原' && el.children.length === 0 && r.top > 60 && r.top < 200 && r.width < 80) {
              el.click(); return {y: Math.round(r.top), x: Math.round(r.left)};
            }
          }
          return null;
        }
        """, TAB_NAMES)
        note(f"点击 nav 行「太原」: {clicked}")
        mark = len(feeds)
        await page.wait_for_timeout(9000)
        # 滚动触发分页
        for _ in range(2):
            await page.mouse.wheel(0, 1500)
            await page.wait_for_timeout(3000)
        new_feeds = feeds[mark:]
        report["city_feed_requests"] = new_feeds
        for f in new_feeds:
            print(f"  FEED params: {json.dumps({k: f['params'].get(k) for k in ('channel_id','category','city','source')}, ensure_ascii=False)}"
                  f" local_hits={f['local_hits']}/{f['n_titles']} head={f['titles_head'][:3]}")

        # 找城市 feed 的完整原始 URL（重取一次以便重放）
        city_url = None
        for f in new_feeds:
            if f["params"].get("category") in ("pc_city", "news_city", "pc_inbox") or \
               (f["params"].get("channel_id") not in (None, "0")):
                city_url = f["url"]
                break
        # 页面里现成抓一个 list/feed 请求 URL 全参
        cap: dict = {}

        async def grab(req):
            if "api/pc/list/feed" in req.url and "full" not in cap:
                cap["full"] = req.url
        page.on("request", grab)
        await page.mouse.wheel(0, 2000)
        await page.wait_for_timeout(4000)
        raw_feed = cap.get("full")

        # 3) 页内实验：签名参数 / cookie 是否为服务端必需（credentials:'omit' 去 cookie）
        async def exp(name: str, url: str, omit: bool) -> None:
            r = await page.evaluate("""
            async ([u, omit]) => {
              try {
                const res = await fetch(u, {credentials: omit ? 'omit' : 'same-origin'});
                const txt = await res.text();
                return {status: res.status, len: txt.length, head: txt.slice(0, 160)};
              } catch (e) { return {err: String(e).slice(0, 120)} }
            }
            """, [url, omit])
            rec = {"name": name, "url": short(url)[:300], **({"resp": r} if r else {})}
            report["experiments"].append(rec)
            print(f"  EXP [{name}] -> {json.dumps(r, ensure_ascii=False)[:220]}")

        if raw_feed:
            q = parse_qs(urlsplit(raw_feed).query)
            keep = {k: v[0] for k, v in q.items() if k not in ("msToken", "a_bogus")}
            base = urlsplit(raw_feed)
            from urllib.parse import urlencode
            mk = lambda d: f"{base.scheme}://{base.netloc}{base.path}?" + urlencode(d)
            await exp("feed-无签名带cookie", mk(keep), False)
            await exp("feed-无签名去cookie", mk(keep), True)
            await exp("feed-全参去cookie", raw_feed, True)
        else:
            note("未抓到城市 feed 原始 URL，跳过 feed 实验")

        # 4) 城市热榜探测：hot-board 带 city 参数 + 头条同城页 SSR
        await exp("hot-board带city=140100去cookie",
                  "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc&city=140100", True)
        await exp("hot-board全国去cookie",
                  "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", True)

        # 5) 城市 tab 最终 URL + RENDER_DATA 里的城市线索
        report["final_url"] = page.url
        hint = await page.evaluate("""
        () => {
          const out = {};
          const m = document.cookie.match(/local_city_cache=([^;]+)/);
          out.local_city_cache = m ? decodeURIComponent(m[1]).slice(0, 80) : null;
          const rd = document.getElementById('RENDER_DATA');
          if (rd) { const d = decodeURIComponent(rd.textContent || ''); 
            const i = d.search(/city|local/i); out.render_data_city = i >= 0 ? d.slice(Math.max(0,i-60), i+160) : null; }
          return out;
        }
        """)
        report["city_hint"] = hint
        note(f"cookie local_city_cache / RENDER_DATA: {json.dumps(hint, ensure_ascii=False)[:260]}")

        await page.close()
        await b.close()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n== 报告已写 {OUT} ==")


if __name__ == "__main__":
    asyncio.run(main())
