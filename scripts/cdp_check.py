# coding=utf-8
"""验证 CDP 连真实 Chrome（方案 B，运维笔记 #48）是否就绪。

检查链：
  1. config/cdp.yaml enabled=true 且 debug_port 端口在监听（Chrome 常开）？
  2. /json/version 返回的是真实 Chrome（版本号 + webSocketDebuggerUrl）？
  3. MediaCrawler 的 CDP_CONNECT_EXISTING 能否真连上（playwright connect_over_cdp）？
  4. （可选 --smoke）用与定时任务完全相同的命令小量爬一个平台，确认 CDP 下真的出数据。

用法:
  python scripts/cdp_check.py                 # 检查 1-3
  python scripts/cdp_check.py --smoke         # 额外跑一次真实 CDP 冒烟（默认 xhs 太原，5 帖）
  python scripts/cdp_check.py --smoke xhs     # 指定平台（wb / xhs / dy）

输出：
  PASS = CDP Chrome 就绪，之后 03:00 全量 / 15:00 增量走真实浏览器指纹
  FAIL = 未就绪（Chrome 没开 / 端口不对 / 连接失败），按提示启动 ensure_chrome_cdp.ps1
"""
from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

import gbk_guard  # noqa: F401
import yaml  # noqa: E402
from collect_social import CDP, CDP_YAML, MC_DIR, _build_cmd  # noqa: E402

LOG = ROOT / "logs" / "cdp_check.log"


def _tcp_open(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _version_json(port: int) -> dict | None:
    """GET /json/version，返回 Chrome 版本信息；失败返回 None。"""
    try:
        import requests
        r = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=3)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def _check(port: int) -> int:
    if not CDP["enabled"]:
        print(f"[cdp-check] config/cdp.yaml enabled=false → CDP 已关闭，走标准 Playwright")
        return 0
    print(f"[cdp-check] config/cdp.yaml: enabled=true, port={port}")
    if not _tcp_open(port):
        print(f"[cdp-check] FAIL: 端口 {port} 未监听（Chrome 未常开）")
        print("            请执行: powershell -NoProfile -ExecutionPolicy Bypass "
              "-File scripts\\ensure_chrome_cdp.ps1")
        print("            并确认计划任务 ai-sentiment-chrome-cdp 已注册（保活）")
        return 1
    v = _version_json(port)
    if not v:
        print(f"[cdp-check] FAIL: 端口 {port} 有监听但 /json/version 无响应")
        return 1
    browser = v.get("Browser", "?")
    print(f"[cdp-check] OK: 真实 Chrome 在线 → {browser}")
    # 用 playwright 真连一次（MediaCrawler 同款路径；playwright 在 MC venv 里）
    try:
        import subprocess
        mc_py = MC_DIR / ".venv" / "Scripts" / "python.exe"
        probe = (
            "import asyncio, requests\n"
            "from playwright.async_api import async_playwright\n"
            "async def _p():\n"
            "    async with async_playwright() as pw:\n"
            "        ws = requests.get('http://127.0.0.1:%d/json/version', timeout=5).json()['webSocketDebuggerUrl']\n"
            "        b = await pw.chromium.connect_over_cdp(ws, timeout=15000)\n"
            "        n = len(b.contexts)\n"
            "        await b.close()\n"
            "        print(n)\n"
            "asyncio.run(_p())\n" % port
        )
        out = subprocess.run([str(mc_py), "-c", probe], capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip()[-500:])
        ctxs = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else "?"
        print(f"[cdp-check] OK: playwright connect_over_cdp 成功（contexts={ctxs}），"
              f"MediaCrawler 可直接连")
    except Exception as e:
        print(f"[cdp-check] FAIL: playwright 连接失败: {e}")
        return 1
    return 0


def _smoke(platform: str) -> int:
    """用与定时任务相同的命令（CDP 注入）小量爬一次，确认 CDP 下真出数据。"""
    from collect_social import _cdp_env
    print(f"[cdp-check] smoke: {platform}（CDP 模式，5 帖）……")
    cmd = _build_cmd(platform, ["太原"], max_comments=1)
    cmd += ["--crawler_max_notes_count", "5"]
    LOG.parent.mkdir(exist_ok=True)
    env = {**__import__("os").environ.copy()}
    cdp_env = _cdp_env(platform)
    if not cdp_env:
        print(f"[cdp-check] FAIL: {platform} 未进入 CDP 模式（Chrome 未就绪？）")
        return 1
    env.update(cdp_env)
    with open(LOG, "a", encoding="utf-8") as lf:
        lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} cdp_check smoke {platform} =====\n")
        lf.flush()
        try:
            r = subprocess.run(cmd, cwd=MC_DIR, stdout=lf, stderr=subprocess.STDOUT,
                               timeout=600, env=env)
        except subprocess.TimeoutExpired:
            print("[cdp-check] FAIL: 冒烟超时（600s）")
            return 1
    text = LOG.read_text(encoding="utf-8", errors="replace")
    tail = text[-120_000:]
    fail_markers = ["登录已过期", "CAPTCHA", "DataFetchError", "datafetcherror",
                    "Login failed", "login failed", "sys.exit", "CDP 模式启动失败"]
    hard_fail = [m for m in fail_markers if m in tail]
    cdp_used = "CDP模式" in tail or "CDP mode" in tail or "CDP browser" in tail
    search_ran = ("Search notes response" in tail) or ("Current search keyword" in tail) \
        or ("search_content" in tail) or ("aweme" in tail) or ("微博" in tail and "搜索" in tail)
    if hard_fail:
        print(f"[cdp-check] FAIL: 冒烟日志出现失败标记 {hard_fail}")
        print("            提示：若为登录过期，需在专用 Chrome 窗口登录该平台（小号）")
        return 1
    if search_ran:
        print(f"[cdp-check] PASS: {platform} CDP 冒烟出数据（{'CDP 模式确认' if cdp_used else 'CDP/标准混合'}）")
        return 0
    print(f"[cdp-check] FAIL: 未看到搜索执行（退出码 {r.returncode}），日志尾部见 {LOG}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", nargs="?", const="xhs", default=None,
                    metavar="PLATFORM", help="额外跑一次 CDP 冒烟（默认 xhs，可传 wb/xhs/dy）")
    args = ap.parse_args()
    port = int(CDP.get("debug_port", 9222))
    rc = _check(port)
    if rc == 0 and args.smoke:
        rc = _smoke(args.smoke)
    return rc


if __name__ == "__main__":
    sys.exit(main())
