# coding=utf-8
r"""小红书登录态保活 + 掉线告警（2026-12-03）。

背景：xhs 会话掉线后，系统仍每天照常跑搜索批，每个词都回「登录已过期」——
既拿不到数据，也看不出「是没登录还是没人发帖」，一停就是两周（11-19 ~ 12-03 实证）。
本脚本用**计划任务每 3 小时**做三件事：

  1. 在常开 CDP Chrome 里打开/复用小红书 explore 页（顺带刷新页面活跃度）；
  2. 读真实登录态（`__INITIAL_STATE__.user.loggedIn`，不用 cookie 变化判断）；
  3. 已登录 → 把最新 cookie 同步到 config/xhs_cookies.txt（保证 Playwright 回落口径也是新的），
     记 run_log kind='xhs_keepalive' detail='ok nick=…'；
     未登录 → 记 run_log detail='登录已失效，需扫码'，并写 logs/xhs_alert.txt（体检/日报可读），
     控制台给出扫码入口。同一状态不重复刷屏：连续未登录只在跨天时再记一条。

跑法（必须 MediaCrawler venv，依赖 playwright）：
  vendor\MediaCrawler\.venv\Scripts\python.exe scripts\xhs_keepalive.py
  加 --quiet 只写台账不打印。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))
sys.stdout.reconfigure(errors="replace")

STATE_PY = ROOT / "scripts" / "xhs_login_state.py"
SYNC_PY = ROOT / "scripts" / "xhs_cookie_from_cdp.py"
ALERT_FILE = ROOT / "logs" / "xhs_alert.txt"


def _write_state(state: str, msg: str) -> None:
    """写登录态状态文件（首词 ok / alert，供 health_check 判读）。

    为什么不是「恢复后删除文件」（2026-12-03）：本机 Python 进程的删除是**静默失效**的
    ——`Path.unlink()` / `os.remove()` 不报错但文件仍在（PowerShell 的 Remove-Item 正常）。
    因此旧的 `ALERT_FILE.unlink(missing_ok=True)` 一直是空操作：扫码恢复后告警文件留在原处，
    下一轮体检照样读到「需扫码」。改成「覆盖写状态」——写文件在本机是正常的。
    """
    ALERT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ALERT_FILE.write_text(f"{state} {ts} {msg}\n", encoding="utf-8")


def _port() -> int:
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


def _read_state() -> dict:
    env = os.environ.copy()
    env["TEMP"] = env["TMP"] = str(ROOT / ".tmp")
    try:
        r = subprocess.run([sys.executable, str(STATE_PY), "--json", "--reload"],
                           cwd=str(ROOT), capture_output=True, text=True,
                           timeout=180, env=env)
    except subprocess.TimeoutExpired:
        return {"logged_in": None, "error": "timeout"}
    lines = [x for x in (r.stdout or "").strip().splitlines() if x.strip()]
    if not lines:
        return {"logged_in": None, "error": (r.stderr or "").strip()[-160:]}
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError:
        return {"logged_in": None, "error": lines[-1][:160]}


def _clear_cooldown() -> str:
    """清 xhs 的风控冷却 + 熔断闩；返回可读结果（写台账用）。"""
    out = []
    try:
        f = ROOT / "logs" / "risk_cooldown.json"
        if f.exists():
            data = json.loads(f.read_text(encoding="utf-8")) or {}
            if "xhs" in data:
                data.pop("xhs", None)
                f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                out.append("冷却已清")
    except Exception as e:  # noqa: BLE001
        out.append(f"清冷却失败:{str(e)[:40]}")
    try:
        import risk_control as rc
        b = rc.breaker()
        b.reset("xhs", "search")
        b.reset("xhs", "detail")
        out.append("熔断闩已清")
    except Exception as e:  # noqa: BLE001
        out.append(f"清熔断失败:{str(e)[:40]}")
    return "·".join(out) if out else "无需清理"


def _log(detail: str) -> None:
    try:
        from db import get_conn, log_run
        conn = get_conn()
        log_run(conn, "xhs_keepalive", detail)
        conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[xhs-keepalive] 写台账失败：{e}")


def _last_logged_state(days: int = 1) -> str:
    try:
        from db import get_conn
        conn = get_conn()
        r = conn.execute(
            "SELECT detail FROM run_log WHERE kind='xhs_keepalive' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        return (r["detail"] if r else "") or ""
    except Exception:  # noqa: BLE001
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    port = _port()

    if not _cdp_alive(port):
        _log("CDP Chrome 未在线，跳过保活（登录态无从检测）")
        print("[xhs-keepalive] CDP Chrome 未在线（端口 %d）→ 跳过" % port)
        return 0

    st = _read_state()
    li = st.get("logged_in")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if li is True:
        _write_state("ok", f"nick={st.get('nick') or '-'}")
        # 登录态有效 → 清掉该平台的风控冷却/熔断闩，否则扫码恢复了也要白等到冷却结束
        cleared = _clear_cooldown()
        # 同步 cookie：CDP 里 web_session 会被平台周期轮换，文件版不能落后太多
        synced = ""
        try:
            env = os.environ.copy()
            env["TEMP"] = env["TMP"] = str(ROOT / ".tmp")
            r = subprocess.run([sys.executable, str(SYNC_PY)], cwd=str(ROOT),
                               capture_output=True, text=True, timeout=180, env=env)
            tail = (r.stdout or "").strip().splitlines()
            synced = tail[-1][:80] if tail else f"rc={r.returncode}"
        except Exception as e:  # noqa: BLE001
            synced = f"sync失败:{str(e)[:60]}"
        detail = f"ok nick={st.get('nick') or '-'} cookie={synced} {cleared}"
        _log(detail)
        if not args.quiet:
            print(f"[xhs-keepalive] {now} 已登录（{st.get('nick') or '无名'}）· {synced}")
        return 0

    if li is False:
        msg = "小红书会话已失效，需扫码登录（scripts\\xhs_login.py 或桌面「小红书扫码登录」）"
        _write_state("alert", msg)
        # 连续未登录不重复刷台账：上一次已是失败且同一天就只更新告警文件
        last = _last_logged_state()
        if last.startswith("fail") and last[5:15] == now[:10]:
            if not args.quiet:
                print(f"[xhs-keepalive] 仍未登录（今日已记过）")
            return 0
        _log(f"fail {now} {msg}")
        print(f"[xhs-keepalive] {now} {msg}")
        return 0

    _log(f"unknown error={st.get('error')}")
    print(f"[xhs-keepalive] 登录态未知：{st.get('error')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
