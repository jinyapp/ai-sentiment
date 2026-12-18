# coding=utf-8
"""小红书扫码登录向导（2026-11-17）——弹窗给人扫，扫完自动写回 cookie 并做**真实校验**。

背景：xhs 会话寿命 ~24h，一过期就是「连续 0 帖 + 三词连击『登录已过期』熔断」；而
「登录态修好了」和「接口真能用」是两件事（2026-11-17 实测：浏览器 loggedIn=true、
文件 cookie 也同步成功，但搜索接口回『您当前登录的账号没有权限访问』）。所以本脚本
把「弹窗 → 等扫码 → 写回 → 校验 → 清冷却」串成一次双击：

  1. 确保 CDP 专用 Chrome 在线（不在就调 scripts\\ensure_chrome_cdp.ps1 拉起）；
  2. 在真实 Chrome 里开（或激活）小红书首页并把窗口提到前台 —— 这就是「弹窗」；
  3. 每 5s 读页面真实登录态（scripts\\xhs_login_state.py，判据 `__INITIAL_STATE__.user.loggedIn`
     ——**不能用 cookie 变化判断**：web_session 会被平台周期续期，拿它当信号必然误报）；
  4. 检测到已登录 → 同步 cookie（scripts\\xhs_cookie_from_cdp.py）→ 默认再跑一次
     scripts\\xhs_check_cookie.py 做服务端校验（约 10~60s，--no-verify 可跳过）；
  5. **只有校验通过**才清 logs\\risk_cooldown.json 的 xhs 项 + Breaker.reset('xhs','search'/'detail')
     —— 否则冷却/熔断会继续拦采集（begin_run() 只清 trip 闩，不碰冷却）。

用法（项目 venv）：
  .venv\\Scripts\\python.exe scripts\\xhs_login.py              # 弹窗 + 等扫码 + 校验（默认 15 分钟）
  .venv\\Scripts\\python.exe scripts\\xhs_login.py --open-only  # 只弹页面
  .venv\\Scripts\\python.exe scripts\\xhs_login.py --no-verify  # 不跑服务端校验（快，但可能是假好消息）
退出码：0 = cookie 已刷新且校验通过；2 = 已登录但校验失败（多为 IP/账号风控）；3 = 超时未检测到登录；1 = 环境异常。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 2026-12-14：管道场景下默认编码是 cp936，父进程（login_hub）按 utf-8 读会乱码。
# 显式钉 utf-8，和 login_hub/platform_login_state 保持一致。
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

LOGIN_URL = "https://www.xiaohongshu.com/explore"
MC_PY = ROOT / "vendor" / "MediaCrawler" / ".venv" / "Scripts" / "python.exe"
STATE_PROBE = ROOT / "scripts" / "xhs_login_state.py"
COOKIE_SYNC = ROOT / "scripts" / "xhs_cookie_from_cdp.py"
COOKIE_CHECK = ROOT / "scripts" / "xhs_check_cookie.py"
COOKIE_FILE = ROOT / "config" / "xhs_cookies.txt"


def _port() -> int:
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
        return int(cfg.get("debug_port", 9222))
    except Exception:  # noqa: BLE001
        return 9222


def _env() -> dict:
    env = os.environ.copy()
    tmp = ROOT / ".tmp"
    tmp.mkdir(exist_ok=True)
    env["TEMP"] = env["TMP"] = str(tmp)   # playwright mkdtemp 在受限环境会 EPERM
    # 子脚本（xhs_login_state / xhs_cookie_from_cdp / xhs_check_cookie）的输出都经管道
    # 回到本进程，若不钉 utf-8 它们会按 cp936 写、本进程按 utf-8 读 → 中文全变问号。
    # 只设 PYTHONIOENCODING（只管 stdio），不设 PYTHONUTF8：后者会改 open() 默认编码，
    # 波及 MediaCrawler 读写数据文件的行为，属于不必要的风险。
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_chrome(port: int) -> bool:
    if _cdp_alive(port):
        return True
    print("[xhs-login] CDP 未在线，正在拉起专用 Chrome ...")
    ps = ROOT / "scripts" / "ensure_chrome_cdp.ps1"
    try:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(ps)], timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        print(f"[xhs-login] 拉起 Chrome 失败：{e}")
    for _ in range(30):
        if _cdp_alive(port):
            return True
        time.sleep(1)
    return False


def open_page(port: int) -> None:
    """有 xhs 标签就激活，没有就新开一个，然后把 Chrome 窗口提到前台。"""
    targets = []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
            targets = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        print(f"[xhs-login] 读标签失败：{e}")
    tid = None
    for t in targets:
        if t.get("type") == "page" and "xiaohongshu.com" in (t.get("url") or ""):
            tid = t.get("id")
            break
    try:
        if tid:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/activate/{tid}", timeout=5).read()
            print("[xhs-login] 已激活现有小红书标签")
        else:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(LOGIN_URL, safe='')}",
                method="PUT")
            urllib.request.urlopen(req, timeout=10).read()
            print("[xhs-login] 已新开小红书页面")
    except Exception as e:  # noqa: BLE001
        print(f"[xhs-login] 打开页面失败（可手动在 CDP Chrome 里访问 {LOGIN_URL}）：{e}")
    _foreground()


def _foreground() -> None:
    """把 Chrome 窗口提到最前（WScript.AppActivate，按标题匹配）。"""
    for title in ("小红书", "Chrome"):
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"$s=New-Object -ComObject WScript.Shell; "
                 f"if(-not $s.AppActivate('{title}')){{exit 1}}"],
                timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:  # noqa: BLE001
            continue


def probe_login() -> dict:
    """读浏览器真实登录态；logged_in=None 表示读不到（页面加载中/被关）。"""
    try:
        r = subprocess.run([str(MC_PY), str(STATE_PROBE), "--json"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=90, env=_env())
        line = next((ln for ln in (r.stdout or "").splitlines() if ln.strip().startswith("{")), "")
        return json.loads(line) if line else {"logged_in": None, "error": "no output"}
    except Exception as e:  # noqa: BLE001
        return {"logged_in": None, "error": str(e)[:120]}


def sync_cookie() -> tuple[bool, str]:
    """CDP 浏览器 → config/xhs_cookies.txt（全量 12 个键，a1 必须带上）。"""
    if not MC_PY.exists():
        return False, f"缺少 MediaCrawler venv：{MC_PY}"
    try:
        r = subprocess.run([str(MC_PY), str(COOKIE_SYNC)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=180, env=_env())
    except subprocess.TimeoutExpired:
        return False, "cookie 同步超时"
    out = (r.stdout or "") + (r.stderr or "")
    line = next((ln for ln in out.splitlines() if "[sync]" in ln), out.strip()[:200])
    return r.returncode == 0, line


def verify_cookie() -> tuple[bool, str]:
    """服务端校验：真跑一次 5 条帖的小采集，看搜索接口是否真的能返回。"""
    if not COOKIE_CHECK.exists():
        return True, "无校验脚本，跳过"
    print("[xhs-login] 校验中（真跑一次小采集，约 10~60s）...")
    try:
        r = subprocess.run([sys.executable, str(COOKIE_CHECK)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=900, env=_env())
    except subprocess.TimeoutExpired:
        return False, "校验超时"
    out = (r.stdout or "") + (r.stderr or "")
    for ln in out.splitlines():
        if "PASS" in ln or "FAIL" in ln:
            return ("PASS" in ln), ln.strip()
    return False, out.strip()[:200]


def clear_blockers() -> None:
    """清冷却 + 熔断计数：不清理的话，cookie 修好了批次照样被跳过。"""
    sys.path.insert(0, str(ROOT / "pipeline"))
    # 同步把登录态状态文件改回 ok：否则 xhs_alert.txt 里还留着「captcha / 需扫码」，
    # 体检继续告警、保活还会按 12h 静默不再探测（2026-12-04）。
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        (ROOT / "logs" / "xhs_alert.txt").write_text(
            f"ok {ts} 扫码向导登录成功（cookie 已校验）\n", encoding="utf-8")
    except OSError as e:
        print(f"[xhs-login] 登录态状态文件写入失败（不影响采集）：{e}")
    try:
        import risk_control as rc
        import collect_social as cs
        for phase in ("search", "detail"):
            rc.breaker().reset("xhs", phase)
        d = cs._read_cooldown()
        if "xhs" in d:
            d.pop("xhs", None)
            cs._write_cooldown(d)
            print("[xhs-login] 已清除 risk_cooldown.json 的 xhs 冷却")
        print("[xhs-login] 已重置 xhs 熔断计数（search/detail）")
    except Exception as e:  # noqa: BLE001
        print(f"[xhs-login] 清理冷却失败（请手动清 logs/risk_cooldown.json 的 xhs 项）：{e}")


def finish(verify: bool) -> int:
    ok, line = sync_cookie()
    print(f"[xhs-login] cookie 同步：{'成功' if ok else '失败'} — {line}")
    if not ok:
        return 1
    if not verify:
        clear_blockers()
        print("[xhs-login] ✅ 已写回 cookie 并清冷却（未做服务端校验，下一批日志里看 "
              "`Login state result` 才算真通过）")
        return 0
    passed, detail = verify_cookie()
    if passed:
        clear_blockers()
        print(f"[xhs-login] ✅ 校验通过：{detail}")
        print("[xhs-login] 完成：cookie 已写回、冷却已清，下一批增量会用新登录态采集。")
        return 0
    print(f"[xhs-login] ⚠ 校验未通过：{detail}")
    print("[xhs-login] 判断顺序：")
    print("  ① 若报「您当前登录的账号没有权限访问」= 账号/IP 级限制，**扫码解决不了**：")
    print("     先确认手机 4G 出口是否在位（logs/egress.log 有 no phone adapter 就是回落办公网 IP），")
    print("     恢复出口后重跑本快捷方式；仍失败考虑换号。")
    print("  ② 若报「登录已过期」= 会话确实没续上，确认浏览器里是登录状态（右上角有头像）后重跑。")
    print("  冷却未清理，避免坏 cookie 反复惊动平台。")
    return 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=900, help="等扫码秒数（默认 900）")
    ap.add_argument("--open-only", action="store_true", help="只弹页面，不等扫码")
    ap.add_argument("--no-open", action="store_true", help="不弹页面（页面已开着）")
    ap.add_argument("--no-verify", action="store_true", help="跳过服务端校验")
    ap.add_argument("--force", action="store_true", help="已登录也立刻同步+校验，不等待")
    args = ap.parse_args()

    port = _port()
    if not ensure_chrome(port):
        print("[xhs-login] CDP Chrome 起不来，请手动运行 scripts\\ensure_chrome_cdp.ps1")
        return 1
    if not args.no_open:
        open_page(port)
    print("[xhs-login] 小红书页面已打开；若显示未登录，请扫码。脚本会自动检测登录完成。")
    if args.open_only:
        return 0

    t0 = time.time()
    n = 0
    captcha_told = False
    while time.time() - t0 < args.wait or args.force:
        n += 1
        st = probe_login()
        if st.get("logged_in"):
            print(f"[xhs-login] 检测到已登录（{st.get('nick') or '未知昵称'}，"
                  f"第 {n} 次探测 / {int(time.time() - t0)}s）")
            return finish(verify=not args.no_verify)
        if st.get("captcha"):
            # 461 验证页：窗口里是滑块，没有二维码可扫。以前这里只说「等待扫码」，
            # 用户拖了半天也等不到，最后 15 分钟超时——纯误导（2026-12-04 修）。
            if not captcha_told:
                print("[xhs-login] ⚠ 账号在 461 验证页：请在弹出的 Chrome 窗口里**拖动滑块**完成验证"
                      "（这一步不用扫码）。")
                print("[xhs-login]   验证通过后脚本会自动接上；一直不过就在窗口里手动打开"
                      " www.xiaohongshu.com 再试。")
                captcha_told = True
            else:
                print(f"[xhs-login] 仍在 461 验证页，等你在窗口里过滑块 … 已等 {int(time.time() - t0)}s")
        elif n % 12 == 1:
            state = "未登录（等待扫码）" if st.get("logged_in") is False else \
                    f"页面未就绪（{st.get('error') or st.get('url') or '读取中'}）"
            print(f"[xhs-login] {state} … 已等 {int(time.time() - t0)}s")
        time.sleep(5)
    print("[xhs-login] ⏱ 超时未检测到登录态。确认扫码后在窗口里重跑本快捷方式即可。")
    return 3


if __name__ == "__main__":
    sys.exit(main())
