# -*- coding: utf-8 -*-
"""探查第九轮（定性轮）：api/pc/list/feed（太原 channel_id=3202164697）的**最小凭证**是什么。

round8 事实：浏览器内 fetch 去签名可通；python requests 去签名无 cookie → 200 空 body。
逐个变量测试：
  1) 仅浏览器化 headers（无 cookie 无签名）
  2) + ttwid（纯 requests 向 ttwid.bytedance.com 注册，无浏览器）
  3) + CDP Chrome 的完整 cookie（ttwid/s_v_web_id/...）
  4) 全参（msToken/a_bogus 用 round8 抓的）——测旧签名多久失效
  5) 对照组：hot-board 无 cookie（应通）
每个组合跑 2 次看稳定性。结论直接决定接入用 requests 还是 CDP。
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode

import requests

OUT = Path(r"E:\workspace\ai-sentiment\data\tmp\tt_board_probe9.json")
report: dict = {"experiments": [], "notes": []}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")
CITY_FEED = ("https://www.toutiao.com/api/pc/list/feed?channel_id=3202164697"
             "&max_behot_time={ts}&offset=0&category=pc_profile_channel"
             "&client_extra_params=%7B%22short_video_item%22%3A%22filter%22%7D"
             "&aid=24&app_name=toutiao_web")


def browser_headers() -> dict:
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.toutiao.com/",
        "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin",
        "sec-ch-ua": '"Not:A-Brand";v="99", "Chromium";v="151", "Google Chrome";v="151"',
        "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
    }


def get_ttwid(s: requests.Session) -> str | None:
    """无浏览器注册 ttwid（公开做法）。"""
    try:
        r = s.post("https://ttwid.bytedance.com/ttwid/union/register/",
                   headers={"content-type": "application/json", "User-Agent": UA},
                   data=json.dumps({
                       "region": "cn", "aid": 24, "needFid": False,
                       "service": "www.toutiao.com",
                       "migrate_priority": 0,
                       "scene": "create_cookie",
                       "callback": "https://www.toutiao.com/pages/signin_for_sso",
                   }), timeout=15)
        t = r.cookies.get("ttwid") or ""
        if not t and r.text:
            m = re.search(r'"ttwid"\s*:\s*"([^"]+)"', r.text)
            t = m.group(1) if m else ""
        return t or None
    except Exception as e:
        print(f"  ttwid register err: {e!r}")
        return None


def cdp_cookies() -> dict:
    """从 CDP Chrome 拿 toutiao.com 的 cookie（只读）。"""
    try:
        tabs = json.loads(urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=5).read())
        ws_page = next((t for t in tabs if t.get("type") == "page"), None)
        import asyncio
        async def _get():
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                b = await pw.chromium.connect_over_cdp(
                    json.loads(urllib.request.urlopen(
                        "http://127.0.0.1:9222/json/version", timeout=5).read())["webSocketDebuggerUrl"],
                    timeout=10000)
                c = await b.contexts[0].cookies("https://www.toutiao.com")
                await b.close()
                return {x["name"]: x["value"] for x in c}
        return asyncio.run(_get())
    except Exception as e:
        print(f"  cdp cookies err: {e!r}")
        return {}


def run_case(s: requests.Session, name: str, url: str, has_cookie: bool, note_extra: str = "", rounds: int = 2):
    for i in range(rounds):
        rec = {"name": name, "round": i + 1, "url": re.sub(r"(msToken|a_bogus)=[^&]*", r"\1=…", url)[:220]}
        try:
            r = s.get(url, headers=browser_headers(), timeout=15)
            body = r.text
            rec.update(status=r.status_code, len=len(body))
            try:
                j = json.loads(body) if body else {}
                data = j.get("data") or []
                tt = [str(d.get("title") or d.get("Title") or "") for d in data]
                rec.update(items=len(tt),
                           local_hits=sum(1 for t in tt if re.search("太原|山西", t)),
                           titles_head=[t[:34] for t in tt[:4]])
            except Exception:
                rec["body_head"] = body[:120]
        except Exception as e:
            rec["error"] = repr(e)[:100]
        rec["cookie"] = "yes" if has_cookie else "no"
        if note_extra:
            rec["extra"] = note_extra
        report["experiments"].append(rec)
        print(f"[{name} #{i+1}] status={rec.get('status')} len={rec.get('len')} "
              f"items={rec.get('items')} local={rec.get('local_hits')} head={str(rec.get('titles_head'))[:120]}")
        time.sleep(2)


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ts = int(time.time())
    city_url = CITY_FEED.format(ts=ts)

    # 1) 无 cookie 无签名
    s1 = requests.Session()
    run_case(s1, "1-无cookie无签名", city_url, False)

    # 2) ttwid（requests 注册）
    s2 = requests.Session()
    t = get_ttwid(s2)
    print(f"  ttwid 注册: {'成功 len=' + str(len(t)) if t else '失败'}")
    report["notes"].append(f"ttwid via requests register: {'ok' if t else 'fail'}")
    run_case(s2, "2-仅ttwid", city_url, bool(t))

    # 3) 完整浏览器 cookie（CDP 读取）
    ck = cdp_cookies()
    report["notes"].append(f"cdp cookie keys: {sorted(ck)}")
    print(f"  CDP cookie keys: {sorted(ck)}")
    s3 = requests.Session()
    for k, v in ck.items():
        s3.cookies.set(k, v, domain=".toutiao.com")
    run_case(s3, "3-完整浏览器cookie", city_url, True)

    # 4) round8 抓的旧签名还能用多久
    p8 = json.loads(Path(r"E:\workspace\ai-sentiment\data\tmp\tt_board_probe8.json").read_text(encoding="utf-8"))
    old = None
    for seg in p8.get("tabs", {}).get("太原(城市)", []):
        if "msToken" in seg.get("url", ""):
            old = seg["url"]
            break
    if old:
        run_case(requests.Session(), "4-round8旧签名(无cookie)", old, False,
                 note_extra=f"距抓取约 {int(time.time()) - ts + 60}s")

    # 5) 对照：hot-board 无 cookie
    run_case(requests.Session(), "5-hot-board对照",
             "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", False)

    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n== 报告已写 {OUT} ==")


if __name__ == "__main__":
    main()
