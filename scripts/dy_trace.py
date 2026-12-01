"""抖音真实请求抓包（2026-11-16）

目的：让**真浏览器自己**发一次 detail / comment 请求，把完整 URL 与参数抄下来，
和 MediaCrawler `douyin/client.py::__process_req_params` 构造的参数逐项对照，
找出 Argus 报 `Uifid Not Found` 到底缺在哪。

只监听不发业务请求：打开一个抖音视频页 → 页面自身会请求 detail 与评论 →
抓 `/aweme/v1/web/` 的 URL。不滚动、不点赞、不改任何东西。

用法：
  set TEMP=E:\\workspace\\ai-sentiment\\.tmp && set TMP=%TEMP%
  vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\dy_trace.py --aweme 7708008682440674603
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = ROOT / ".tmp"
_tmp.mkdir(exist_ok=True)
os.environ.setdefault("TEMP", str(_tmp))
os.environ.setdefault("TMP", str(_tmp))

# 我们 client.py 里会自己拼的参数（common_params），抓包结果里去掉这些剩下的就是「页面独有」
OUR_PARAMS = {
    "device_platform", "aid", "channel", "version_code", "version_name",
    "update_version_code", "pc_client_type", "cookie_enabled", "browser_language",
    "browser_platform", "browser_name", "browser_version", "browser_online",
    "engine_name", "os_name", "os_version", "cpu_core_num", "device_memory",
    "engine_version", "platform", "screen_width", "screen_height", "effective_type",
    "round_trip_time", "webid", "msToken", "a_bogus",
}
# 真正的业务参数（不关心值，只看有没有）
BIZ = {"aweme_id", "cursor", "count", "item_type", "comment_id", "item_id",
       "aweme_type", "device_type", "filter_selected", "query_correct_type",
       "is_filter_search", "from_group_id"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--aweme", default="7708008682440674603")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--wait", type=float, default=12.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    hits: list[dict] = []

    def on_req(req):
        u = req.url
        if "/aweme/v1/web/" not in u:
            return
        if not any(k in u for k in ("/aweme/detail/", "/comment/list/", "/comment/list/reply/")):
            return
        q = urllib.parse.urlparse(u).query
        params = dict(urllib.parse.parse_qsl(q, keep_blank_values=True))
        hits.append({
            "path": urllib.parse.urlparse(u).path,
            "params": params,
            "extra": sorted(set(params) - OUR_PARAMS - BIZ),
            "missing_our": sorted(OUR_PARAMS - set(params)),
            "has_biz": sorted(BIZ & set(params)),
            "n_params": len(params),
        })

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        except Exception as exc:  # noqa: BLE001
            print(f"[dy-trace] 连不上 CDP：{exc}")
            return 2
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.new_page()
        page.on("request", on_req)
        page.set_default_timeout(45000)
        try:
            page.goto(f"https://www.douyin.com/video/{args.aweme}", wait_until="domcontentloaded")
            page.wait_for_timeout(int(args.wait * 1000))
        finally:
            page.close()

    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0 if hits else 3

    if not hits:
        print("[dy-trace] 没抓到 /aweme/v1/web/ 业务请求 —— 页面可能要求登录/验证，"
              "或视频页未自动加载评论（可加 --wait 30 再试）")
        return 3

    seen = set()
    for h in hits:
        key = h["path"]
        if key in seen:
            continue
        seen.add(key)
        print("=" * 70)
        print(f"路径：{h['path']}   参数总数 {h['n_params']}")
        print(f"  业务参数      : {h['has_biz']}")
        print(f"  页面独有参数  : {h['extra']}")
        print(f"  我们没有的    : {h['missing_our']}")
        uif = {k: v for k, v in h["params"].items() if "uif" in k.lower()}
        print(f"  含 uif 的参数 : {uif if uif else '（无）'}")
        a = {k: (v[:20] + "…" if len(v) > 20 else v)
             for k, v in h["params"].items() if k in ("a_bogus", "msToken", "webid", "verifyFp", "fp")}
        print(f"  签名类        : {a}")
    print("=" * 70)
    print(f"共抓到 {len(hits)} 个请求，{len(seen)} 类路径")
    return 0


if __name__ == "__main__":
    sys.exit(main())
