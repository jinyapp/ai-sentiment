# -*- coding: utf-8 -*-
"""统一扫码登录入口（2026-12-14）——一个脚本管住八平台的登录态与扫码。

为什么要有这一层（而不是把 xhs 那套硬套到别的平台）：
  两个登录向导的**后半段根本不同**，混在一起会两头受损：
    · xhs：登录后必须「导出 cookie 到 config/xhs_cookies.txt → 服务端真跑一次校验 →
      清 risk_cooldown + Breaker → 写 logs/xhs_alert.txt」。它的 web_session 会被平台
      周期续期，文件与浏览器天然不一致，所以必须落一份文件、且只有校验通过才敢清冷却。
    · 其余平台：走纯 CDP，登录态就在 Chrome 里，无需导出；也不需要清冷却
      （未登录不是风控事件，不是风控事件就不该动冷却文件）。
  所以本入口统一「前半段」（查状态 / 确保 Chrome 在线 / 批量开登录页 / 并行轮询），
  后半段按平台转交：xhs → scripts/xhs_login.py（子进程，行为与旧快捷方式一致），
  其余 → 什么都不用做（cookie 出现即可用）。

2026-12-14 三个改动（用户反馈）：
  ① **多平台并行**：可一次选多个未登录平台，登录页各开一个标签同时弹出，用户挨个扫，
     脚本并行轮询（每轮只起一次 playwright 探 cookie，不是每平台一次），谁先好谁先标记。
     以前是「一个平台扫完 + 等几十秒校验」才进下一个，纯浪费人。
  ② **公众号式状态盲区**：xhs 曾经用 --no-open 探针，没有标签就返回 null → 明明已登录却
     显示「未知」。现在默认开页读真值（`--shallow` 可关，但关了就判不准）。
  ③ **接入 wb / dy / tt**：wb 判 SUB（weibo.com 与 weibo.cn 双域），dy 判 sessionid 或
     LOGIN_STATUS=1，tt 没有 MediaCrawler 平台（走 pipeline/toutiao.py 无登录搜索）→
     状态表标「免登录」，不提供登录入口，也不列入待处理。

用法：
  .venv\\Scripts\\python.exe scripts\\login_hub.py                    # 打状态表 + 菜单（可多选：3,4,5）
  .venv\\Scripts\\python.exe scripts\\login_hub.py --status           # 只看状态表
  .venv\\Scripts\\python.exe scripts\\login_hub.py --platform zhihu,ks,tieba
  .venv\\Scripts\\python.exe scripts\\login_hub.py --platform all      # 所有未登录平台一起弹
退出码：0 = 全部已登录（xhs 另需校验通过）/ 2 = xhs 校验失败 / 3 = 有平台超时未登录 / 1 = 环境异常。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # 控制台/管道都按 utf-8 出，杜绝乱码

MC_PY = ROOT / "vendor" / "MediaCrawler" / ".venv" / "Scripts" / "python.exe"
XHS_LOGIN = ROOT / "scripts" / "xhs_login.py"
XHS_STATE = ROOT / "scripts" / "xhs_login_state.py"
PLATFORM_STATE = ROOT / "scripts" / "platform_login_state.py"

# (标识, 中文, 登录页 or None=免登录, 判据类型)
# 顺序 = 表内顺序与建议扫码顺序：xhs 会话最短最急，wb/dy 已在采所以放后面
PLATFORMS = [
    ("xhs",   "小红书", "https://www.xiaohongshu.com/explore", "xhs"),
    ("bili",  "B站",   "https://www.bilibili.com/",            "cookie"),
    ("zhihu", "知乎",  "https://www.zhihu.com/",               "cookie"),
    ("ks",    "快手",  "https://www.kuaishou.com/",            "cookie"),
    ("tieba", "贴吧",  "https://tieba.baidu.com/",             "cookie"),
    ("wb",    "微博",  "https://weibo.com/login.php",          "cookie"),
    ("dy",    "抖音",  "https://www.douyin.com/",              "cookie"),
    ("tt",    "头条",  None,                                    "none"),
]
_META = {k: (cn, url, kind) for k, cn, url, kind in PLATFORMS}
_COOKIE_KEYS = [k for k, _c, _u, kind in PLATFORMS if kind == "cookie"]


def _env() -> dict:
    """子进程环境：PYTHONIOENCODING=utf-8 是关键。

    子进程 stdout 是管道时，Python 默认按 locale（cp936）编码写；父进程按 utf-8 解码
    就会看到 `？？h£？？？涞？？` 这种乱码（2026-12-14 用户截图里的 [sync] 行）。
    在环境里钉死编码，比逐个脚本 reconfigure 更可靠——子进程可能还有孙子进程。
    """
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    tmp = ROOT / ".tmp"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        e["TEMP"] = e["TMP"] = e["TMPDIR"] = str(tmp)
    except OSError:
        pass
    return e


# ---------------- 探针 ----------------

def probe_cookies(keys: list[str]) -> dict[str, bool | None]:
    """一次连接探多个平台的 cookie 判据（每轮只起一个 playwright，别按平台循环起）。"""
    out: dict[str, bool | None] = {k: None for k in keys}
    if not keys:
        return out
    if not (MC_PY.exists() and PLATFORM_STATE.exists()):
        return out
    try:
        r = subprocess.run([str(MC_PY), str(PLATFORM_STATE), "--platform", ",".join(keys),
                            "--json"],
                           cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, env=_env())
    except (subprocess.TimeoutExpired, OSError):
        return out
    for ln in (r.stdout or "").splitlines():
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        v = d.get("logged_in")
        if isinstance(v, bool):
            out[d.get("platform")] = v
    return out


def probe_xhs(open_page: bool = True) -> tuple[bool | None, str]:
    """xhs 走 DOM 探针（cookie 会被周期续期，不能当信号）。

    open_page=True 时没有小红书标签会新开一个再读——不加这一步，「没开页」会被读成
    「未登录/未知」，用户看到的就是「明明登录了却显示未知」。
    """
    if not (MC_PY.exists() and XHS_STATE.exists()):
        return None, "探针缺失"
    cmd = [str(MC_PY), str(XHS_STATE), "--json", "--reload-on-unknown"]
    if not open_page:
        cmd.append("--no-open")
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=150 if open_page else 90, env=_env())
    except subprocess.TimeoutExpired:
        return None, "探针超时"
    except OSError as e:
        return None, f"探针启动失败：{e}"
    line = next((ln for ln in (r.stdout or "").splitlines()
                 if ln.strip().startswith("{")), "")
    if not line:
        return None, "探针无输出"
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return None, "探针输出无法解析"
    if d.get("captcha"):
        return False, "461 验证页（要人工拖滑块，不是扫码）"
    v = d.get("logged_in")
    if isinstance(v, bool):
        return v, (d.get("nick") or "")
    return None, d.get("error") or "页面未就绪"


def collect_status(deep_xhs: bool = True) -> list[tuple[str, str, bool | None, str]]:
    """[(key, cn, logged_in|None, note)]，顺序同 PLATFORMS。"""
    ck = probe_cookies(_COOKIE_KEYS)
    xhs_ok, xhs_note = probe_xhs(open_page=deep_xhs)
    rows = []
    for k, cn, _url, kind in PLATFORMS:
        if kind == "none":
            rows.append((k, cn, None, "免登录（无登录网页搜索 + 热榜）"))
        elif kind == "xhs":
            rows.append((k, cn, xhs_ok, xhs_note))
        else:
            ok = ck.get(k)
            rows.append((k, cn, ok, ""))
    return rows


# ---------------- 输出 ----------------

def _w(s: str) -> int:
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F", "A") else 1 for ch in s)


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _w(s))


def _disabled_platforms() -> set[str]:
    """config/platforms.yaml 的 disabled：停采平台不参与采集，登录态仅供参考。"""
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "platforms.yaml").read_text(
            encoding="utf-8")) or {}
        return {str(x) for x in (cfg.get("disabled") or [])}
    except Exception:  # noqa: BLE001
        return set()


def print_status(rows: list[tuple[str, str, bool | None, str]]) -> None:
    dis = _disabled_platforms()
    print()
    print(_pad("平台", 10) + _pad("标识", 8) + _pad("状态", 12) + "备注")
    print("-" * 70)
    for k, cn, ok, note in rows:
        if k == "tt":
            mark = "— 免登录"
        else:
            mark = {True: "✓ 已登录", False: "✗ 未登录", None: "? 未知"}[ok]
        if k in dis:
            note = (note + "；" if note else "") + \
                "已停采（不参与采集；仅按 cookie 存在判断，未做服务端校验）"
        print(_pad(cn, 10) + _pad(k, 8) + _pad(mark, 12) + note)
    print("-" * 70)
    todo = [cn for k, cn, ok, _n in rows
            if k not in ("tt",) and k not in dis and ok is not True]
    if todo:
        print(f"待处理：{'、'.join(todo)}")
    else:
        print("在采平台的登录态都正常，无需扫码。")
    dis_names = [cn for k, cn, _ok, _n in rows if k in dis]
    if dis_names:
        print("已停采（不参与采集，状态仅供参考）：" + "、".join(dis_names))


# ---------------- 开页 / 前台 ----------------

def _foreground() -> None:
    for title in ("Chrome", "Google Chrome"):
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"$s=New-Object -ComObject WScript.Shell; "
                            f"if(-not $s.AppActivate('{title}')){{exit 1}}"],
                           timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:  # noqa: BLE001
            continue


def open_all(targets: list[str], port: int) -> None:
    """把选中平台的登录页各开一个标签，最后统一把 Chrome 提到前台。"""
    import platform_login as pl
    for k in targets:
        cn, url, kind = _META[k]
        if not url:
            continue
        pl.open_login_page(port, url.split("//", 1)[-1].split("/")[0], url, cn)
    _foreground()


def _run_xhs_finalize(no_verify: bool = False) -> int:
    """xhs 已登录后的收尾：导 cookie +（默认）服务端校验 + 清冷却（--no-open 不重开页）。"""
    print("[hub] 小红书登录成功 → 导出 cookie ...")
    if no_verify:
        print("[hub] 按 --no-verify 跳过服务端校验（快，但可能是假好消息）")
    else:
        print("[hub] 接着做服务端校验：真跑一次 5 帖小采集，约 10~60s（最长 600s）。")
        print("[hub] 这一步不能省——「登录态=true」不等于「接口可用」；嫌慢可加 --no-verify，"
              "但那样不清冷却。")
    cmd = [sys.executable, str(XHS_LOGIN), "--no-open", "--wait", "30"]
    if no_verify:
        cmd.append("--no-verify")
    try:
        return subprocess.run(cmd, cwd=str(ROOT), env=_env()).returncode
    except OSError as e:
        print(f"[hub] 启动 xhs_login.py 失败：{e}")
        return 1


# ---------------- 并行登录主流程 ----------------

def login_many(targets: list[str], timeout: int,
               shallow_xhs: bool = False, no_verify: bool = False) -> int:
    """一次弹出多个登录页，并行轮询；返回退出码。"""
    import platform_login as pl

    targets = [k for k in targets if k in _META]
    if not targets:
        print("[hub] 没有要登录的平台。")
        return 0
    tt = [k for k in targets if _META[k][2] == "none"]
    if tt:
        print(f"[hub] 头条不需要登录（走无登录网页搜索 + 热榜），已跳过。")
        targets = [k for k in targets if k not in tt]
    if not targets:
        return 0

    port = pl._cdp_port()
    if not pl.ensure_chrome(port):
        print("[hub] CDP Chrome 起不来，请手动运行 scripts\\ensure_chrome_cdp.ps1 后重试")
        return 1

    # 开页前先判一次：已登录的不用打扰，也不占标签
    cookie_keys = [k for k in targets if _META[k][2] == "cookie"]
    ck = probe_cookies(cookie_keys)
    done: dict[str, bool] = {}
    for k in targets:
        if _META[k][2] == "cookie" and ck.get(k) is True:
            done[k] = True
            print(f"[hub] {_META[k][0]} 已是登录态，跳过。")
    pending = [k for k in targets if k not in done]
    if not pending:
        print("[hub] 选中的平台都已是登录态。")
        return 0

    cn_list = "、".join(_META[k][0] for k in pending)
    print(f"[hub] 同时打开 {len(pending)} 个登录页：{cn_list}")
    print("[hub] 在 Chrome 里依次切标签扫码即可，扫完一个先不用管，脚本会并行检测。")
    open_all(pending, port)

    t0 = time.time()
    last_hint = 0.0
    while time.time() - t0 < timeout:
        time.sleep(4)
        cookie_keys = [k for k in pending if _META[k][2] == "cookie"]
        ck = probe_cookies(cookie_keys)
        for k in list(pending):
            if k == "xhs":
                continue
            if ck.get(k) is True:
                done[k] = True
                pending.remove(k)
                print(f"[hub] ✓ {_META[k][0]} 已登录（{time.strftime('%H:%M:%S')}）")
        if "xhs" in pending:
            ok, note = probe_xhs(open_page=False)
            if ok is True:
                done["xhs"] = True
                pending.remove("xhs")
                print(f"[hub] ✓ 小红书 已登录（{note or '已登录'}）")
            elif "461" in (note or ""):
                print(f"[hub] ⚠ 小红书 {note}——请在窗口里拖滑块，脚本会继续等")
        if not pending:
            break
        left = int(timeout - (time.time() - t0))
        if left <= 0:
            break
        if time.time() - last_hint >= 30:
            last_hint = time.time()
            print(f"[hub] 仍在等待：{'、'.join(_META[k][0] for k in pending)}"
                  f"（剩余约 {left}s）")

    # 收尾：只有 xhs 需要落 cookie + 服务端校验 + 清冷却
    rc = 0
    if done.get("xhs"):
        rc = _run_xhs_finalize(no_verify=no_verify)
        if rc not in (0, 2):
            rc = 1

    print()
    print("登录结果：")
    for k in targets:
        if k in done:
            extra = ""
            if k == "xhs":
                extra = "（已导 cookie + 校验通过）" if rc == 0 else "（cookie 已导，校验未通过）"
            print(f"  ✓ {_META[k][0]}{extra}")
        else:
            print(f"  ✗ {_META[k][0]} 未检测到登录（可重跑本脚本续扫）")
    if pending:
        print(f"\n超时未完成：{'、'.join(_META[k][0] for k in pending)}")
        return 3 if rc == 0 else rc
    return rc


# ---------------- 菜单 ----------------

def _parse_pick(raw: str) -> list[str]:
    import re
    raw = raw.replace("，", ",").replace("、", ",").replace(" ", ",")
    keys = []
    for tok in [t for t in raw.split(",") if t]:
        if tok.isdigit():
            i = int(tok)
            if 1 <= i <= len(PLATFORMS):
                keys.append(PLATFORMS[i - 1][0])
        elif tok.lower() in _META:
            keys.append(tok.lower())
    return keys


def _menu(rows: list[tuple[str, str, bool | None, str]]) -> list[str]:
    dis = _disabled_platforms()
    print()
    for i, (k, cn, _u, _kind) in enumerate(PLATFORMS, 1):
        st = next((r[2] for r in rows if r[0] == k), None)
        if k in dis:
            base = {True: "已登录", False: "未登录", None: "未知"}[st]
            tag = f"{base} · 已停采"
        elif k == "tt":
            tag = "免登录"
        else:
            tag = {True: "已登录", False: "未登录", None: "未知"}[st]
        print(f"  {i}. {cn}（{k}）— {tag}")
    try:
        raw = input("\n输入序号，多选用逗号（如 3,4,5；回车退出）：").strip()
    except (EOFError, KeyboardInterrupt):
        return []
    return _parse_pick(raw)


# ---------------- 入口 ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="统一扫码登录入口（8 平台）")
    ap.add_argument("--platform", help="逗号分隔：xhs,bili,zhihu,ks,tieba,wb,dy,tt 或 all")
    ap.add_argument("--status", action="store_true", help="只打印登录态，不开任何页面")
    ap.add_argument("--shallow", action="store_true",
                    help="小红书也不开页（快，但没标签时会显示「未知」）")
    ap.add_argument("--timeout", type=int, default=900, help="等扫码的秒数（默认 900）")
    ap.add_argument("--no-verify", action="store_true",
                    help="小红书登录后跳过服务端校验（快，但不清冷却、可能是假好消息）")
    args = ap.parse_args()

    rows = collect_status(deep_xhs=not args.shallow)
    print_status(rows)

    if args.status:
        return 0

    if args.platform:
        dis = _disabled_platforms()
        if args.platform.strip().lower() == "all":
            targets = [k for k, _c, ok, _n in rows
                       if k != "tt" and ok is not True and k not in dis]
        else:
            targets = _parse_pick(args.platform)
        if not targets:
            print("[hub] 没有匹配到平台。")
            return 0
        stopped = [k for k in targets if k in dis]
        if stopped:
            print(f"[hub] 注意：{'、'.join(stopped)} 已在 config/platforms.yaml 停采，"
                  f"扫码只更新登录态，不会恢复采集；恢复需把对应平台从 disabled 删除。")
        return login_many(targets, args.timeout, args.shallow, args.no_verify)

    # 无参数：终端里给菜单；非交互（管道/计划任务）只打状态，绝不默认开一堆页面
    if sys.stdin.isatty():
        targets = _menu(rows)
        if not targets:
            return 0
        return login_many(targets, args.timeout, args.shallow, args.no_verify)
    print("[hub] 非交互环境：只打印状态。要扫码请加 --platform <平台，可逗号多选>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
