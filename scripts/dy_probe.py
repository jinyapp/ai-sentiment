"""抖音 Argus 风控诊断探针（2026-11-16）

背景：dy detail 每次 `chunk 1/1 ids=2` 就被封，响应 msg =
`Blocked by ArgusSecurityPlugin Uifid Not Found`。两个请求即封说明不是频率问题，
是请求的**设备指纹**没通过 Argus 校验。

已知可疑点（vendor/MediaCrawler/media_platform/douyin/client.py::__process_req_params）：
请求参数里硬编码了一套 Mac 指纹 —— browser_platform=MacIntel / os_name=Mac OS /
browser_version=125.0.0.0 / screen 2560x1440 —— 而实际浏览器是 Windows + Chrome 157。
如果 CDP 页面读出来的真实值与这套硬编码不符，Argus 判定「参数与环境矛盾」即拒。
另外 uifid（localStorage 的 UIFID / cookie 的 UIFID_TT）根本没带。

本脚本只读不写：连 CDP 9222 → 打开 douyin.com 首页 → 罗列真实指纹、localStorage
里与风控相关的键、cookie 里的 uifid 类字段，并和 client.py 的硬编码值做对照。
不发任何业务请求、不入库、不动配置。

用法：
  set TEMP=E:\\workspace\\ai-sentiment\\.tmp && set TMP=%TEMP%
  .venv\\Scripts\\python.exe scripts\\dy_probe.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

# 沙箱内 Playwright 需要可写临时目录（见运维笔记：计划任务会话否则 mkdtemp EPERM）
_tmp = ROOT / ".tmp"
_tmp.mkdir(exist_ok=True)
os.environ.setdefault("TEMP", str(_tmp))
os.environ.setdefault("TMP", str(_tmp))

# client.py 里硬编码的指纹（改代码前先确认差异）
HARDCODED = {
    "browser_platform": "MacIntel",
    "browser_name": "Chrome",
    "browser_version": "125.0.0.0",
    "os_name": "Mac OS",
    "os_version": "10.15.7",
    "engine_name": "Blink",
    "engine_version": "109.0",
    "cpu_core_num": "8",
    "device_memory": "8",
    "screen_width": "2560",
    "screen_height": "1440",
}

# 与抖音风控相关的 localStorage / cookie 键（uifid 是关键）
LS_KEYS = ("UIFID", "UIFID_TT", "uifid", "xmst", "HasUserLogin", "LOGIN_STATUS",
           "s_v_web_id", "webid", "ttwid", "twfid", "msToken", "__ac_nonce")
CK_KEYS = ("UIFID_TT", "UIFID", "ttwid", "msToken", "s_v_web_id", "twfid",
           "sessionid", "sid_tt", "passport_csrf_token", "odin_tt", "LOGIN_STATUS")

JS_FP = """() => ({
  userAgent: navigator.userAgent,
  platform: navigator.platform,
  appVersion: navigator.appVersion,
  vendor: navigator.vendor,
  hardwareConcurrency: navigator.hardwareConcurrency,
  deviceMemory: navigator.deviceMemory,
  language: navigator.language,
  languages: navigator.languages,
  screen: { w: screen.width, h: screen.height, aw: screen.availWidth, ah: screen.availHeight,
            colorDepth: screen.colorDepth },
  dpr: window.devicePixelRatio,
  timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  webdriver: navigator.webdriver,
  plugins: navigator.plugins.length,
  uaData: navigator.userAgentData ? {
      platform: navigator.userAgentData.platform,
      brands: navigator.userAgentData.brands,
      mobile: navigator.userAgentData.mobile,
  } : null,
  uaCh: navigator.userAgent.match(/Chrome\\/(\\d+)/) ? navigator.userAgent.match(/Chrome\\/(\\d+)/)[1] : null,
})"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--url", default="https://www.douyin.com/")
    ap.add_argument("--json", action="store_true", help="输出原始 JSON（供脚本消费）")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    out: dict = {"url": args.url}
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        except Exception as exc:  # noqa: BLE001
            print(f"[dy-probe] 连不上 CDP {args.port}：{exc}")
            print("[dy-probe] 先跑 scripts/ensure_chrome_cdp.ps1 或确认 Chrome 开着远程调试")
            return 2
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.new_page()
        page.set_default_timeout(45000)
        try:
            page.goto(args.url, wait_until="domcontentloaded")
            page.wait_for_timeout(3500)
            out["final_url"] = page.url
            out["title"] = page.title()
            out["fp"] = page.evaluate(JS_FP)
            ls = page.evaluate("() => Object.fromEntries(Object.entries(window.localStorage))")
            out["localStorage"] = {k: v for k, v in (ls or {}).items() if k in LS_KEYS}
            out["localStorage_all_keys"] = sorted((ls or {}).keys())
            cookies = ctx.cookies("https://www.douyin.com")
            out["cookies"] = {c["name"]: (c["value"][:24] + "…" if len(c["value"]) > 24 else c["value"])
                              for c in cookies if c["name"] in CK_KEYS}
            out["cookie_all_names"] = sorted({c["name"] for c in cookies})
            # localStorage 里的大写 UIFID 可能藏在别的键名下，做一次模糊扫描
            fuzzy = {k: v for k, v in (ls or {}).items()
                     if "uifid" in k.lower() or "uif" in k.lower()}
            out["localStorage_uifid_like"] = fuzzy
        finally:
            page.close()

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    fp = out.get("fp") or {}
    scr = fp.get("screen") or {}
    print("=" * 66)
    print(f"页面：{out.get('title')}")
    print(f"URL ：{out.get('final_url')}")
    print("-" * 66)
    print("【真实浏览器指纹】")
    print(f"  UA            : {fp.get('userAgent')}")
    print(f"  platform      : {fp.get('platform')}   uaData.platform: {(fp.get('uaData') or {}).get('platform')}")
    print(f"  CPU 核 / 内存 : {fp.get('hardwareConcurrency')} / {fp.get('deviceMemory')} GB")
    print(f"  屏幕          : {scr.get('w')}x{scr.get('h')}  avail {scr.get('aw')}x{scr.get('ah')}  dpr={fp.get('dpr')}")
    print(f"  时区          : {fp.get('timezone')}")
    print(f"  webdriver     : {fp.get('webdriver')}   插件数: {fp.get('plugins')}")
    print("-" * 66)
    print("【client.py 硬编码 vs 真实值】")
    real = {
        "browser_platform": fp.get("platform"),
        "browser_version": (fp.get("uaCh") or "") + ".0.0.0" if fp.get("uaCh") else None,
        "os_name": "Windows" if "Windows" in (fp.get("userAgent") or "") else (
            "Mac OS" if "Mac OS" in (fp.get("userAgent") or "") else None),
        "cpu_core_num": str(fp.get("hardwareConcurrency")),
        "device_memory": str(fp.get("deviceMemory")),
        "screen_width": str(scr.get("w")),
        "screen_height": str(scr.get("h")),
    }
    bad = []
    for k, hw in HARDCODED.items():
        rv = real.get(k)
        if rv is None:
            continue
        same = (str(hw) == str(rv))
        if not same:
            bad.append(k)
        print(f"  {k:18s} 硬编码={hw:<12} 真实={rv:<14} {'一致' if same else '★不符'}")
    print("-" * 66)
    print(f"【localStorage 风控键】{len(out.get('localStorage') or {})} 个命中")
    for k, v in (out.get("localStorage") or {}).items():
        print(f"  {k:16s} = {str(v)[:70]}")
    if out.get("localStorage_uifid_like"):
        print(f"  （uifid 模糊命中：{list(out['localStorage_uifid_like'])}）")
    print(f"  localStorage 总键数：{len(out.get('localStorage_all_keys') or [])}")
    print("-" * 66)
    print(f"【Cookie 风控键】{len(out.get('cookies') or {})} 个命中")
    for k, v in (out.get("cookies") or {}).items():
        print(f"  {k:22s} = {v}")
    print(f"  cookie 总数：{len(out.get('cookie_all_names') or [])}")
    print("=" * 66)
    has_uifid = bool(out.get("cookies", {}).get("UIFID_TT")
                     or out.get("localStorage", {}).get("UIFID")
                     or out.get("localStorage_uifid_like"))
    print(f"结论：uifid {'存在（可从页面取用）' if has_uifid else '★完全缺失 → Argus 必拒'}"
          f"；指纹不一致字段 {len(bad)} 项 {bad if bad else '（全部一致）'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
