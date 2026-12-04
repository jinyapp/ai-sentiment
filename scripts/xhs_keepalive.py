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


def _read_state(reload_flag: str = "--reload-on-unknown") -> dict:
    env = os.environ.copy()
    env["TEMP"] = env["TMP"] = str(ROOT / ".tmp")
    try:
        r = subprocess.run([sys.executable, str(STATE_PY), "--json", reload_flag],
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


def _last_trip_age_h() -> float | None:
    """距 xhs 最近一次熔断（真实被平台挡）多少小时；读不到返回 None。"""
    try:
        import risk_control as rc
        st = rc.breaker()._state  # noqa: SLF001 —— 只读，不写
        ts = (st.get("xhs:search") or {}).get("last_trip_at") \
            or (st.get("xhs:detail") or {}).get("last_trip_at")
        if not ts:
            return None
        from datetime import datetime as _dt
        return (_dt.now() - _dt.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001
        return None


def _clear_cooldown(min_age_h: float = 12.0, force: bool = False) -> str:
    """清 xhs 的风控冷却 + 熔断闩；返回可读结果（写台账用）。

    2026-12-04 加门槛：以前只要探到「已登录」就无条件清，于是冷却刚拦下、
    保活 3 小时后又把它解开，下一轮搜索再去撞 461，越撞越重——保护被自己拆了。
    现在只有「距上次真实熔断 ≥ min_age_h 小时」或显式 --force-clear 才清。
    """
    out = []
    age = _last_trip_age_h()
    if not force and age is not None and age < min_age_h:
        return f"冷却未满 {min_age_h:.0f}h（上次熔断 {age:.1f}h 前）· 保留"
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


def _last_run_age_h() -> float | None:
    """距上一次保活探测多少小时（读 run_log 的最近一条 xhs_keepalive）。"""
    try:
        from db import get_conn
        conn = get_conn()
        r = conn.execute(
            "SELECT ts FROM run_log WHERE kind='xhs_keepalive' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if not r or not r["ts"]:
            return None
        from datetime import datetime as _dt
        return (_dt.now() - _dt.fromisoformat(str(r["ts"])[:19])).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--force-clear", action="store_true",
                    help="无视 12h 门槛，立即清 xhs 冷却/熔断（人工过完滑块、确认能用时再用）")
    ap.add_argument("--silence-h", type=float, default=12.0,
                    help="命中 461 验证页后静默多少小时内不再探测（默认 12h）")
    ap.add_argument("--min-interval-h", type=float, default=6.0,
                    help="两次探测的最小间隔（默认 6h）。计划任务每 3h 叫一次，"
                         "靠这个自己降到 6h——改任务触发器要管理员，改这里不用")
    ap.add_argument("--force", action="store_true", help="无视最小间隔，立即探测")
    args = ap.parse_args()
    port = _port()

    if not _cdp_alive(port):
        _log("CDP Chrome 未在线，跳过保活（登录态无从检测）")
        print("[xhs-keepalive] CDP Chrome 未在线（端口 %d）→ 跳过" % port)
        return 0

    # 最小间隔：计划任务是 3h 一次，但每次探测都是一次真实页面请求。健康态下没必要
    # 这么勤，6h 足够发现掉线；401/461 之后再加下面的 12h 静默。
    if not (args.force or args.force_clear):
        age = _last_run_age_h()
        if age is not None and age < args.min_interval_h:
            print(f"[xhs-keepalive] 距上次探测 {age:.1f}h < {args.min_interval_h:.0f}h → 跳过")
            return 0

    # 验证态静默：461 验证页上每 3 小时开一次页面只是继续喂风控
    try:
        last = ALERT_FILE.read_text(encoding="utf-8").splitlines()[0] if ALERT_FILE.exists() else ""
    except OSError:
        last = ""
    if last.startswith("captcha ") and not args.force_clear:
        try:
            ts = datetime.strptime(last[8:27], "%Y-%m-%d %H:%M:%S")
            age_h = (datetime.now() - ts).total_seconds() / 3600.0
            if age_h < args.silence_h:
                print(f"[xhs-keepalive] 验证页静默中（{age_h:.1f}h / {args.silence_h:.0f}h）→ 本轮不探测")
                return 0
        except ValueError:
            pass

    st = _read_state()
    li = st.get("logged_in")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if st.get("captcha"):
        msg = ("小红书账号处于 461 验证页（滑块/验证码），重新扫码无效——"
               "需在专用 Chrome 窗口里人工过验证，之后跑 scripts\\xhs_keepalive.py --force-clear")
        _write_state("captcha", msg)
        _log(f"captcha {now} url={st.get('url')}")
        print(f"[xhs-keepalive] {now} 461 验证页 → 静默 {args.silence_h:.0f}h，不清冷却")
        return 0

    if li is True:
        _write_state("ok", f"nick={st.get('nick') or '-'}")
        # 登录态有效 → 清掉该平台的风控冷却/熔断闩，否则扫码恢复了也要白等到冷却结束
        # （2026-12-04：加 12h 门槛 / --force-clear，见 _clear_cooldown 注释）
        cleared = _clear_cooldown(force=args.force_clear)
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
