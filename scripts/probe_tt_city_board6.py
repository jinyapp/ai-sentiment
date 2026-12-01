# -*- coding: utf-8 -*-
"""探查第六轮（收口轮）：www.toutiao.com 顶栏 TAB（关注/推荐/太原/…）背后的真实接口。

与前五轮的差别：
  A) 不只抓 response，还抓 feed 类请求的 **完整请求头 + cookie**（判断可复刻性）；
  B) 浏览器阶段结束后，用**无登录 requests** 直接重放发现的关键端点 + 一批候选端点，
     得出「纯 requests 能否直采」的结论（决定接入成本：so.toutiao.com 搜索同款 vs 必须 CDP）；
  C) 全部结果落盘 data/tmp/tt_board_probe6.json，输出人类可读报告（此前五轮无留档）。

用法（MediaCrawler venv，playwright 同款通道）：
  vendor/MediaCrawler/.venv\Scripts\python.exe scripts/probe_tt_city_board6.py
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import urllib.request
from pathlib import Path

CDP_PORT = 9222
OUT = Path(r"E:\workspace\ai-sentiment\data\tmp\tt_board_probe6.json")
RX = re.compile(r"hot|board|city|local|rank|feed|region|group", re.I)
SKIP_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".woff", ".webp", ".ico", ".gif", ".mp4", ".m3u8")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")

report: dict = {"nav_tabs": [], "requests": [], "replay": [], "notes": []}


def note(s: str) -> None:
    print(f"[note] {s}")
    report["notes"].append(s)


# ---------------------------------------------------------------- 浏览器阶段
async def browser_phase(ws: str) -> None:
    from playwright.async_api import async_playwright

    seen_req: dict[str, dict] = {}

    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)
        ctx = b.contexts[0]
        page = await ctx.new_page()

        async def on_req(req):
            u = req.url
            if any(x in u for x in SKIP_EXT) or not RX.search(u):
                return
            if "toutiao" not in u and "snssdk" not in u and "byted" not in u:
                return
            key = u.split("?")[0] + "|" + req.method
            if key not in seen_req:
                seen_req[key] = {
                    "url": u[:600], "method": req.method,
                    "headers": {k: v for k, v in (await req.all_headers()).items()
                                if k.lower() in ("cookie", "referer", "user-agent",
                                                 "accept", "x-", "sec-fetch-site")},
                }

        async def on_resp(resp):
            u = resp.url
            if any(x in u for x in SKIP_EXT) or not RX.search(u):
                return
            try:
                ct = resp.headers.get("content-type", "")
                if "json" not in ct and "text" not in ct:
                    return
                body = (await resp.text())[:2000]
            except Exception:
                return
            key = u.split("?")[0]
            entry = seen_req.setdefault(key, {"url": u[:600], "method": resp.request.method,
                                              "headers": {}})
            entry.setdefault("responses", []).append(
                {"status": resp.status, "url": u[:600], "body_head": body[:1500]})

        page.on("request", on_req)
        page.on("response", on_resp)

        note("goto www.toutiao.com")
        await page.goto("https://www.toutiao.com/", wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(7000)

        # 1) 顶栏 TAB 枚举（任何 70px 内短文本 + 链接）
        tabs = await page.evaluate("""
        () => {
          const out = [];
          for (const el of document.querySelectorAll('body *')) {
            const r = el.getBoundingClientRect();
            if (r.top >= 0 && r.top < 80 && r.height > 8 && el.children.length === 0) {
              const t = (el.innerText || '').trim();
              if (t && t.length <= 6) {
                const a = el.closest('a');
                out.push({t, x: Math.round(r.left), href: a ? a.href : null});
              }
            }
          }
          return out;
        }
        """)
        seen_t = set()
        for x in tabs:
            k = x["t"]
            if k in seen_t:
                continue
            seen_t.add(k)
            report["nav_tabs"].append(x)
        note(f"顶栏文本项 {len(report['nav_tabs'])} 个：" +
             "、".join(str(x["t"]) for x in report["nav_tabs"][:20]))

        # 2) 点「太原」
        ok = await page.evaluate("""
        () => {
          for (const el of document.querySelectorAll('body *')) {
            const r = el.getBoundingClientRect();
            const t = (el.innerText || '').trim();
            if (r.top < 80 && (t === '太原' || t === '太原市')) { el.click(); return t; }
          }
          return null;
        }
        """)
        note(f"点击顶栏「太原」: {ok}")
        if ok:
            await page.wait_for_timeout(9000)
            cur = page.url
            note(f"城市页 URL: {cur}")
            # 滚动 3 次触发 feed 分页接口
            for i in range(3):
                await page.mouse.wheel(0, 1600)
                await page.wait_for_timeout(3000)
            # 页面可见标题抽样（判断本地命中率）
            titles = await page.evaluate("""
            () => [...document.querySelectorAll('a,h3,[class*=title]')]
                   .map(e => (e.innerText||'').trim()).filter(t => t.length >= 8 && t.length <= 45).slice(0, 30)
            """)
            titles = list(dict.fromkeys(titles))
            local_hits = [t for t in titles if re.search("太原|山西", t)]
            note(f"当前页标题抽样 {len(titles)} 条，含『太原/山西』{len(local_hits)} 条")
            report["city_sample_titles"] = {"total": titles[:30], "local": local_hits[:15]}
            OUT.parent.mkdir(parents=True, exist_ok=True)
            try:
                await page.screenshot(path=str(OUT.parent / "tt6_city.png"),
                                      animations="disabled", timeout=10000)
            except Exception as e:
                note(f"city 截图失败（不阻断）：{e!r}"[:120])

            # 3) 城市页里找「热榜」入口
            hb = await page.evaluate("""
            () => {
              const els = [...document.querySelectorAll('body *')].filter(e =>
                /^(太原热榜|同城热榜|热榜)$/.test((e.innerText||'').trim()) && e.children.length === 0);
              return els.map(e => ({t: e.innerText.trim(), x: Math.round(e.getBoundingClientRect().left),
                                    y: Math.round(e.getBoundingClientRect().top)}));
            }
            """)
            note(f"城市页热榜入口: {json.dumps(hb, ensure_ascii=False)[:200]}")
            if hb:
                await page.evaluate("""
                () => {
                  const els = [...document.querySelectorAll('body *')].filter(e =>
                    /^(太原热榜|同城热榜|热榜)$/.test((e.innerText||'').trim()) && e.children.length === 0);
                  if (els.length) els[0].click();
                }
                """)
                await page.wait_for_timeout(9000)
                note(f"热榜页 URL: {page.url}")
                try:
                    await page.screenshot(path=str(OUT.parent / "tt6_board.png"),
                                          animations="disabled", timeout=10000)
                except Exception as e:
                    note(f"board 截图失败（不阻断）：{e!r}"[:120])
        else:
            note("顶栏未找到「太原」，改走 URL 参数")
            await page.goto("https://www.toutiao.com/?LOCAL_CITY=%E5%A4%AA%E5%8E%9F",
                            wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(9000)

        report["requests"] = list(seen_req.values())
        # cookie 概况（只看 key，不落值）
        try:
            cookies = await ctx.cookies("https://www.toutiao.com")
            report["cookie_keys"] = sorted({c["name"] for c in cookies})
            lc = [c["value"] for c in cookies if c["name"] == "LOCAL_CITY"]
            report["LOCAL_CITY"] = lc
            note(f"cookie keys: {report['cookie_keys']}  LOCAL_CITY={lc}")
        except Exception as e:
            note(f"cookies err {e!r}")

        await page.close()
        await b.close()


# ---------------------------------------------------------------- 无登录重放
def replay_phase() -> None:
    import requests

    s = requests.Session()  # 全新 session：无 cookie、无登录
    base_headers = {"User-Agent": UA, "Referer": "https://www.toutiao.com/",
                    "Accept": "application/json, text/plain, */*"}

    # 从浏览器发现的关键 feed/board 端点里挑头两个重放
    dyn: list[str] = []
    for r in report["requests"]:
        for resp in r.get("responses", []):
            u = resp["url"]
            if re.search(r"(feed|hot-board|hot_board|board)", u, re.I) and resp["status"] == 200:
                dyn.append(u)
                break
        if len(dyn) >= 3:
            break

    static = [
        "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "https://www.toutiao.com/weibo/config/?",  # 占位探测
        "https://www.toutiao.com/api/pc/feed/?category=news_local&max_behot_time=0&as=A1B2C3&cp=D4E5F6",
        "https://m.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    ]
    for u in dyn + [x for x in static if x not in dyn]:
        rec = {"url": u[:300], "source": "browser" if u in dyn else "guess"}
        try:
            r = s.get(u, headers=base_headers, timeout=15)
            rec["status"] = r.status_code
            ct = r.headers.get("content-type", "")
            rec["content_type"] = ct[:60]
            body = r.text
            rec["len"] = len(body)
            rec["body_head"] = body[:900]
            # 快速判效
            if "json" in ct:
                try:
                    j = json.loads(body)
                    rec["keys"] = list(j.keys())[:8]
                    data = j.get("data")
                    if isinstance(data, list):
                        rec["data_count"] = len(data)
                        tt = [str(d.get("Title") or d.get("title") or "") for d in data[:30]]
                        rec["local_hits"] = sum(1 for t in tt if re.search("太原|山西", t))
                        rec["titles_head"] = tt[:8]
                except Exception as e:
                    rec["json_err"] = repr(e)[:80]
        except Exception as e:
            rec["error"] = repr(e)[:120]
        report["replay"].append(rec)
        print(f"\n== replay [{rec['source']}] {rec['url'][:160]}")
        print(f"   status={rec.get('status')} len={rec.get('len')} ct={rec.get('content_type','')[:40]}")
        print(f"   {json.dumps({k: v for k, v in rec.items() if k in ('keys','data_count','local_hits')}, ensure_ascii=False)}")
        if rec.get("body_head"):
            print("   body:", rec["body_head"][:260].replace("\n", " "))


async def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ws = json.loads(
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=5).read()
    )["webSocketDebuggerUrl"]
    await browser_phase(ws)
    replay_phase()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n== 报告已写 {OUT} ==")


if __name__ == "__main__":
    asyncio.run(main())
