# coding=utf-8
"""读取 CDP Chrome 里小红书页面的**真实登录态**（给 scripts/xhs_login.py 扫码检测用）。

为什么不用「cookie 变了」判断：xhs 的 web_session 会被平台周期性续期轮换，
文件与浏览器的值天然不一致，拿它当扫码信号必然误报（2026-11-17 实测第一次就成了假阳性）。

判据：`window.__INITIAL_STATE__.user.loggedIn`（Vue ref，取 .value）+ userInfo.nickname。
必须用 MediaCrawler venv 跑（依赖 playwright）：
  vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\xhs_login_state.py --json
输出：{"logged_in": true|false|null, "nick": "...", "url": "...", "error": null}
  null = 页面未就绪/读不到（导航中、标签被关），调用方应按「未知」处理而不是「已登录」。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(errors="replace")

JS_LOGGED = ("() => String(((window.__INITIAL_STATE__||{}).user||{}).loggedIn"
             " && (window.__INITIAL_STATE__.user.loggedIn.value))")
JS_NICK = ("() => String((((((window.__INITIAL_STATE__||{}).user||{}).userInfo||{}).value||{})"
           ".nickname) || '')")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-open", action="store_true",
                    help="没有小红书标签时不要新开（默认会新开一个 explore 页再读状态，"
                         "2026-12-03：批处理里 CDP Chrome 通常没有 xhs 标签，不新开就永远读到 null）")
    ap.add_argument("--reload", action="store_true",
                    help="读状态前先刷新页面（2026-12-03：常开标签的 __INITIAL_STATE__ 是登录前的旧快照，"
                         "刚扫码完不刷新会一直读到 false，把采集闸误判成未登录）")
    args = ap.parse_args()

    out = {"logged_in": None, "nick": "", "url": None, "error": None}
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        out["error"] = "need MediaCrawler venv"
        print(json.dumps(out, ensure_ascii=False))
        return 2

    port = 9222
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        port = int(cfg.get("debug_port", 9222))
    except Exception:  # noqa: BLE001
        pass

    try:
        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            page = None
            ctx0 = None
            for ctx in b.contexts:
                for pg in ctx.pages:
                    if "xiaohongshu.com" in (pg.url or ""):
                        page, ctx0 = pg, ctx
                        break
                if page:
                    break
            if page is None and not args.no_open:
                ctx0 = ctx0 or (b.contexts[0] if b.contexts else None)
                if ctx0 is not None:
                    try:
                        page = ctx0.new_page()
                        page.goto("https://www.xiaohongshu.com/explore",
                                  wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(2500)
                    except Exception as e:  # noqa: BLE001
                        out["error"] = f"open page failed: {str(e)[:120]}"
                        page = None
            if page is None:
                out["error"] = out["error"] or "no xhs page"
            else:
                out["url"] = page.url
                if args.reload:
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(3500)
                    except Exception as e:  # noqa: BLE001
                        out["error"] = f"reload failed: {str(e)[:120]}"
                raw = page.evaluate(JS_LOGGED)
                out["logged_in"] = (raw == "true") if raw in ("true", "false") else None
                if out["logged_in"]:
                    out["nick"] = page.evaluate(JS_NICK)
            b.close()
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:200]

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
