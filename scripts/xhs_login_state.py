# coding=utf-8
"""读取 CDP Chrome 里小红书页面的**真实登录态**（给 scripts/xhs_login.py 扫码检测用）。

为什么不用「cookie 变了」判断：xhs 的 web_session 会被平台周期性续期轮换，
文件与浏览器的值天然不一致，拿它当扫码信号必然误报（2026-11-17 实测第一次就成了假阳性）。

判据：`window.__INITIAL_STATE__.user.loggedIn`（Vue ref，取 .value）+ userInfo.nickname。
必须用 MediaCrawler venv 跑（依赖 playwright）：
  vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\xhs_login_state.py --json
输出：{"logged_in": true|false|null, "captcha": bool, "nick": "...", "url": "...", "error": null}
  null = 页面未就绪/读不到（导航中、标签被关），调用方应按「未知」处理而不是「已登录」。
  captcha=true = 落到了 xiaohongshu.com/website-login/captcha（verifyBiz=461）验证页。

2026-12-04：区分「会话过期」与「461 验证页」。两者表现都是 logged_in 读不到，
但处理方式不同——验证页是**账号级风控**，重新扫码也没用（扫完照样弹验证），
只能人工过滑块 + 静默一段时间。以前全被记成 loggedIn=None/未知，保活每 3 小时
继续打开页面、还在「已登录」时自动清冷却，等于自己把保护解开了。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

JS_LOGGED = ("() => String(((window.__INITIAL_STATE__||{}).user||{}).loggedIn"
             " && (window.__INITIAL_STATE__.user.loggedIn.value))")
JS_NICK = ("() => String((((((window.__INITIAL_STATE__||{}).user||{}).userInfo||{}).value||{})"
           ".nickname) || '')")


def _is_captcha(url: str | None) -> bool:
    """是不是 461 验证页（滑块/验证码）。

    实测 URL 形态（2026-12-04）：
      /website-login/captcha?redirectPath=...&verifyType=217&verifyBiz=461&verifyUuid=...
    另外登录失效时的跳转也带 /website-login/，那种要算「未登录」而不是「验证页」。
    """
    u = (url or "").lower()
    return "captcha" in u or "verifybiz=461" in u


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-open", action="store_true",
                    help="没有小红书标签时不要新开（默认会新开一个 explore 页再读状态，"
                         "2026-12-03：批处理里 CDP Chrome 通常没有 xhs 标签，不新开就永远读到 null）")
    ap.add_argument("--reload", action="store_true",
                    help="读状态前先刷新页面（2026-12-03：常开标签的 __INITIAL_STATE__ 是登录前的旧快照，"
                         "刚扫码完不刷新会一直读到 false，把采集闸误判成未登录）")
    ap.add_argument("--reload-on-unknown", action="store_true",
                    help="只在读不到状态时补刷一次再读（2026-12-04 默认走这个：常态下省掉一次完整页面请求，"
                         "验证态下也不会反复刷）")
    args = ap.parse_args()

    out = {"logged_in": None, "captcha": False, "nick": "", "url": None, "error": None}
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
                # 落到验证页时 __INITIAL_STATE__ 里根本没有 user，读出来是 null
                if not (raw in ("true", "false")) and args.reload_on_unknown and not args.reload:
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(3500)
                        raw = page.evaluate(JS_LOGGED)
                    except Exception as e:  # noqa: BLE001
                        out["error"] = f"reload failed: {str(e)[:120]}"
                out["url"] = page.url
                out["captcha"] = _is_captcha(out["url"])
                if out["captcha"]:
                    # 验证页 → 明确判「不可用」，别留 null 让上层当「未知、照跑」
                    out["logged_in"] = False
                    out["error"] = "captcha"
                elif "/website-login" in (out["url"] or "").lower():
                    # 被踢到登录页（无验证码）→ 会话真过期，需要扫码
                    out["logged_in"] = False
                    out["error"] = "login_page"
                else:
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
