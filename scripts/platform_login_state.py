# -*- coding: utf-8 -*-
"""通用平台登录态探测（2026-12-14，八平台统一）。

为什么需要它：MediaCrawler 的 core.start() 是 `if not client.pong(): login.begin()`——
未登录时会走 login_by_qrcode()，而二维码在**无头/后台 Chrome** 里没人扫 →
`check_login_state` 装饰器要重试 600 次 × 1s ≈ 10 分钟才抛 RetryError，
每片都这么等 = 整批采集被拖死。所以采前先判一次登录态，未登录直接跳过并写明原因。

判据来源（照抄各平台 login.py 的 check_login_state，别自己发明）：
  bili : SESSDATA / DedeUserID
  zhihu: z_c0
  ks   : passToken
  tieba: STOKEN / PTOKEN
  wb   : SUB / SSOLoginState        （weibo.com 与 weibo.cn 双域，两边的 SUB 不共享）
  dy   : sessionid / LOGIN_STATUS=1 （游客态只有 s_v_web_id、ttwid，没有 sessionid）
  xhs  : 不在这里判——它的 web_session 会被周期续期，cookie 变化不是信号，
         必须读 DOM `__INITIAL_STATE__.user.loggedIn`（见 scripts/xhs_login_state.py）。
  tt   : 无 MediaCrawler 平台，走 pipeline/toutiao.py 的无登录网页搜索，不需要登录。

2026-12-14 两个修正：
  ① 判据支持「值断言」（dy 的 LOGIN_STATUS 必须是 "1"，光有这个名字不算）；
  ② 支持一次连 CDP 探多个平台（`--platform zhihu,ks,tieba`）——多平台并行扫码时
     每轮只起一次 playwright，否则每平台 2s 的进程启动开销会把轮询拖慢一倍。

必须用 MediaCrawler venv 的 python（依赖 playwright）：
  vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\platform_login_state.py --platform bili --json
  vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\platform_login_state.py --platform wb,dy --json

输出：**每个平台一行 JSON**（单平台时就是原来那一行）
  {"platform":"bili","logged_in":true|false|null,"found":["SESSDATA",...],
   "cdp":true|false,"error":null}
  logged_in=null = CDP 不在/读不到（调用方应按「未知」处理，不要当未登录去跳过一个可能正常的平台）。
退出码：0 正常输出（无论登录与否）；2 环境问题（playwright 缺失）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # 管道默认 cp936，父进程按 utf-8 读会乱码

# playwright 起 CDP 连接时要在 TEMP 下 mkdtemp；系统 Temp 常 EPERM（项目已知坑，
# 见 collect_social._tmp_env），钉到项目内 .tmp 才稳。
_TMP = ROOT / ".tmp"
try:
    _TMP.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = str(_TMP)
except OSError:
    pass

# 平台 -> (cookie 域关键词元组, [(cookie 名, 期望值 or None=只要存在)])
PLATFORMS: dict[str, tuple[tuple[str, ...], list[tuple[str, str | None]]]] = {
    "bili":  (("bilibili.com",), [("SESSDATA", None), ("DedeUserID", None)]),
    "zhihu": (("zhihu.com",), [("z_c0", None)]),
    "ks":    (("kuaishou.com",), [("passToken", None)]),
    "tieba": (("baidu.com",), [("STOKEN", None), ("PTOKEN", None)]),
    "wb":    (("weibo.com", "weibo.cn"), [("SUB", None), ("SSOLoginState", None)]),
    "dy":    (("douyin.com",), [("sessionid", None), ("LOGIN_STATUS", "1")]),
}


def _cdp_port() -> int:
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        return int(cfg.get("debug_port", 9222))
    except Exception:  # noqa: BLE001
        return 9222


def _value_ok(val: str, want: str | None) -> bool:
    v = (val or "").strip().strip('"')
    if not v:
        return False
    return True if want is None else v == want


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True,
                    help="平台标识，逗号分隔可多个（bili,zhihu,ks,tieba,wb,dy）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    names = [s.strip() for s in args.platform.split(",") if s.strip()]
    bad = [n for n in names if n not in PLATFORMS]
    if bad:
        print(json.dumps({"platform": ",".join(bad), "logged_in": None, "found": [],
                          "cdp": False, "error": f"unknown platform: {bad}"},
                         ensure_ascii=False))
        return 0

    outs = {n: {"platform": n, "logged_in": None, "found": [], "cdp": False, "error": None}
            for n in names}
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        for o in outs.values():
            o["error"] = "need MediaCrawler venv (playwright)"
            print(json.dumps(o, ensure_ascii=False))
        return 2

    port = _cdp_port()
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            cookies = []
            for ctx in browser.contexts:
                cookies.extend(ctx.cookies())
            for n in names:
                domains, preds = PLATFORMS[n]
                out = outs[n]
                out["cdp"] = True
                hit: dict[str, str] = {}
                for c in cookies:
                    dom = c.get("domain") or ""
                    if any(d in dom for d in domains):
                        hit[c.get("name") or ""] = c.get("value") or ""
                out["found"] = sorted(k for k in hit if k)
                out["logged_in"] = any(_value_ok(hit.get(name, ""), want)
                                       for name, want in preds)
    except Exception as e:  # noqa: BLE001
        for o in outs.values():
            o["error"] = f"{type(e).__name__}: {str(e)[:160]}"

    for n in names:
        print(json.dumps(outs[n], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
