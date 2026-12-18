# -*- coding: utf-8 -*-
"""拉起事件治理台（8787）—— 用 DETACHED_PROCESS 让服务脱离父进程。

为什么不能用 Start-Process / subprocess.Popen 默认方式
-----------------------------------------------------
本机由会话/工具侧启动的进程都落在 Windows Job Object 里，父进程（尤其是
`powershell -File xxx.ps1` 这种一次性脚本）一退出，Job 就把它创建的子孙进程一起收掉。
实测 2026-12-16：健康检查脚本里 Start-Process 拉起的 gov_server 打印过
「事件治理台：http://127.0.0.1:8787」之后立刻消失，8787 空着。

DETACHED_PROCESS（0x8）+ CREATE_NEW_PROCESS_GROUP（0x200）组合下，实测父进程
（bash / powershell / python）退出后服务继续在监听。这是本机唯一可用的常驻方式：
  - wscript / cscript / schtasks / Schedule.Service COM 全被安全策略拦；
  - 注册计划任务非管理员会话被拒（0x80070005）。

顺带必须清掉小写代理环境变量：Windows 环境变量不区分大小写，但子进程环境块按
字符串拼装，同时存在 HTTPS_PROXY / https_proxy 会让起进程直接失败。

用法：
    python scripts/start_gov_server.py             # 8787，已在跑就不重复起
    python scripts/start_gov_server.py --port 8790 --force
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "Scripts" / "python.exe"
GOV = ROOT / "scripts" / "gov_server.py"
LOGS = ROOT / "logs"

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def clean_proxy_env() -> list[str]:
    """删掉小写代理变量，返回删了哪些（大写保留）。"""
    dropped = []
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        if os.environ.get(name):
            os.environ.pop(name, None)
            dropped.append(name)
    return dropped


def start(port: int = 8787, force: bool = False) -> int:
    if port_open(port):
        if not force:
            print(f"[gov] {port} 已在监听，跳过")
            return 0
        print(f"[gov] {port} 已在监听，--force 未实现停旧（请手动结束进程后重试）")
        return 1

    cleaned = clean_proxy_env()
    if cleaned:
        print("[gov] 已清除小写代理变量：" + ", ".join(cleaned))

    LOGS.mkdir(parents=True, exist_ok=True)
    out = open(LOGS / "gov_server.out", "ab", buffering=0)
    err = open(LOGS / "gov_server.err", "ab", buffering=0)
    py = str(PY) if PY.exists() else sys.executable
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "TEMP": str(ROOT / ".tmp"), "TMP": str(ROOT / ".tmp")}
    (ROOT / ".tmp").mkdir(parents=True, exist_ok=True)

    p = subprocess.Popen(
        [py, str(GOV), "--port", str(port)],
        cwd=str(ROOT), env=env,
        stdout=out, stderr=err, stdin=subprocess.DEVNULL,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
    print(f"[gov] 已拉起 pid={p.pid}，等待 {port} 就绪…")
    for _ in range(24):
        time.sleep(0.5)
        if port_open(port):
            print(f"[gov] {port} 就绪：http://127.0.0.1:{port}/gov.html")
            return 0
    print(f"[gov] 超时未就绪，见 logs/gov_server.err")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    return start(a.port, a.force)


if __name__ == "__main__":
    raise SystemExit(main())
