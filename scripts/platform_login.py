# -*- coding: utf-8 -*-
"""B站 / 知乎 / 快手 / 贴吧 扫码登录引导（2026-12-14，四平台接入配套）。

背景：这四个平台用 CDP 专用 Chrome 复用登录态（config/cdp.yaml）。用户只需在
【这个专用 Chrome 窗口】里扫码登录一次，之后 MediaCrawler 连 CDP 就能带上登录态采集。
本脚本把「确保 Chrome 在线 → 打开平台首页并提到前台 → 轮询登录态 → 报告结果」串成一次运行。

与 xhs_login.py 的差异：
  - xhs 登录后要同步 cookie 文件并做**服务端校验**（它的 web_session 会续期，文件与
    浏览器天然不一致，且「登录态=true ≠ 接口可用」）。这四个平台走纯 CDP，登录态就在
    Chrome 里、无需导出 cookie，所以只判「登录 cookie 出现即可用」——用与采集预检
    同一份 scripts/platform_login_state.py（读 CDP cookie，不开页）。
  - 不写 risk_cooldown：未登录不是风控，是「还没登录」，冷却该由真实风控命中才写。

用法（项目 venv 即可，探测走 MediaCrawler venv 子进程）：
  .venv\\Scripts\\python.exe scripts\\platform_login.py --platform bili
  .venv\\Scripts\\python.exe scripts\\platform_login.py --platform zhihu --timeout 600
  .venv\\Scripts\\python.exe scripts\\platform_login.py --list
退出码：0 = 检测到已登录；3 = 超时未检测到登录；1 = 环境异常（Chrome/探测不可用）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MC_PY = ROOT / "vendor" / "MediaCrawler" / ".venv" / "Scripts" / "python.exe"
STATE_PROBE = ROOT / "scripts" / "platform_login_state.py"

# 平台 -> 登录首页（用户在这个页面扫码/登录）。名称用于提示文案。
PLATFORMS = {
    "bili":  ("B站",   "https://www.bilibili.com/"),
    "zhihu": ("知乎",  "https://www.zhihu.com/"),
    "ks":    ("快手",  "https://www.kuaishou.com/"),
    "tieba": ("贴吧",  "https://tieba.baidu.com/"),
}


def _cdp_port() -> int:
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        return int(cfg.get("debug_port", 9222))
    except Exception:  # noqa: BLE001
        return 9222


def _cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_chrome(port: int) -> bool:
    if _cdp_alive(port):
        return True
    print("[login] CDP 专用 Chrome 未在线，正在拉起 ...")
    ps = ROOT / "scripts" / "ensure_chrome_cdp.ps1"
    try:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(ps)], timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        print(f"[login] 拉起 Chrome 失败：{e}")
    for _ in range(30):
        if _cdp_alive(port):
            return True
        time.sleep(1)
    return False


def _foreground(titles: tuple[str, ...]) -> None:
    """把 Chrome 窗口提到最前，尽量按平台标题/‘Chrome’ 匹配。"""
    for title in (*titles, "Chrome"):
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"$s=New-Object -ComObject WScript.Shell; "
                 f"if(-not $s.AppActivate('{title}')){{exit 1}}"],
                timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:  # noqa: BLE001
            continue


def open_login_page(port: int, domain_kw: str, url: str, title_cn: str) -> None:
    """已有该平台标签就激活，否则新开一个；随后把 Chrome 提到前台让用户扫码。"""
    targets = []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
            targets = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        print(f"[login] 读标签失败：{e}")
    tid = None
    for t in targets:
        if t.get("type") == "page" and domain_kw in (t.get("url") or ""):
            tid = t.get("id")
            break
    try:
        if tid:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/activate/{tid}", timeout=5).read()
            print(f"[login] 已激活现有{title_cn}标签")
        else:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(url, safe='')}",
                method="PUT")
            urllib.request.urlopen(req, timeout=10).read()
            print(f"[login] 已新开{title_cn}首页")
    except Exception as e:  # noqa: BLE001
        print(f"[login] 打开页面失败（可手动在 CDP Chrome 里访问 {url}）：{e}")
    _foreground((title_cn,))


def probe(platform: str) -> tuple[bool | None, str]:
    """调 platform_login_state.py，返回 (logged_in|None, 说明)。"""
    if not (MC_PY.exists() and STATE_PROBE.exists()):
        return None, "探测脚本或 MediaCrawler venv 缺失"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"   # 子进程管道默认 cp936 → 中文/字段会乱码
    try:
        r = subprocess.run([str(MC_PY), str(STATE_PROBE), "--platform", platform, "--json"],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90, env=env)
    except Exception as e:  # noqa: BLE001
        return None, f"探测失败：{e}"
    seg = (r.stdout or "").strip().splitlines()
    if not seg:
        return None, "探测无输出"
    try:
        d = json.loads(seg[-1])
    except json.JSONDecodeError:
        return None, "探测输出无法解析"
    v = d.get("logged_in")
    if isinstance(v, bool):
        return v, ""
    return None, d.get("error") or "未知（CDP 不在或读不到）"


def run_platform(pf: str, timeout: int = 900, open_only: bool = False) -> int:
    """单平台扫码引导（2026-12-14 抽出，供本脚本 main 与 scripts/login_hub.py 复用）。

    返回退出码：0=已登录 / 3=超时 / 1=环境异常。不做 cookie 导出、不写冷却——
    这四个平台的登录态就在 CDP Chrome 里，导出反而会造出第二份真相。
    """
    cn, url = PLATFORMS[pf]
    port = _cdp_port()
    print(f"[login] 目标：{cn}（{pf}）  平台首页：{url}")
    if not ensure_chrome(port):
        print("[login] CDP Chrome 起不来，请手动运行 scripts\\ensure_chrome_cdp.ps1 后重试")
        return 1

    # 先判一次：已登录就不用打扰
    ok, why = probe(pf)
    if ok is True:
        print(f"[login] ✓ 检测到{cn}已是登录态，无需扫码（可直接跑采集）")
        return 0
    if ok is None:
        print(f"[login] 登录态未知：{why}（仍继续打开页面，供你扫码）")

    open_login_page(port, url.split("//", 1)[-1].split("/")[0], url, cn)
    if open_only:
        return 0
    print(f"[login] 请在那个 Chrome 窗口里扫码/登录{cn}；"
          f"检测到登录后自动结束（最多等 {timeout}s，Ctrl+C 退出）")

    t0 = time.time()
    last = 0.0
    while time.time() - t0 < timeout:
        time.sleep(5)
        ok, why = probe(pf)
        if ok is True:
            print(f"[login] ✓ 已登录{cn}（{datetime.now():%H:%M:%S}）。可直接跑采集。")
            return 0
        left = int(timeout - (time.time() - t0))
        if left <= 0:
            break
        # 每 30s 提示一次进度，避免刷屏
        if time.time() - last >= 30:
            last = time.time()
            print(f"[login] 仍在等待{cn}登录...（剩余约 {left}s）")
    print(f"[login] ✗ {timeout}s 内未检测到{cn}登录。可重跑本脚本，"
          f"或手动在 CDP Chrome 里登录后运行采集。")
    return 3


def main() -> int:
    ap = argparse.ArgumentParser(description="B站/知乎/快手/贴吧 扫码登录引导（CDP 专用 Chrome）")
    ap.add_argument("--platform", choices=sorted(PLATFORMS), help="要登录的平台")
    ap.add_argument("--timeout", type=int, default=900, help="等待扫码的秒数（默认 900=15 分钟）")
    ap.add_argument("--open-only", action="store_true", help="只打开登录页，不等扫码")
    ap.add_argument("--list", action="store_true", help="列出支持的平台与登录页")
    args = ap.parse_args()

    if args.list:
        print("支持的平台：")
        for k, (cn, url) in PLATFORMS.items():
            print(f"  {k:6s} {cn:4s} {url}")
        return 0
    if not args.platform:
        ap.error("需要 --platform（或 --list 查看可选平台）")
    return run_platform(args.platform, args.timeout, args.open_only)


if __name__ == "__main__":
    raise SystemExit(main())
