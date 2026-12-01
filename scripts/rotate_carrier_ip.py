"""rotate_carrier_ip.py - 手机流量出口换 IP（风控后快速恢复）.

原理: 手机蜂窝网络重连数据通常获得新 IP。通过 adb 切飞行模式 on -> off 触发重连,
轮询公网出口 IP 直到变化, 结果追加写 logs/rotate_ip.log。

依赖:
  1. 电脑安装 adb (Android platform-tools), PATH 可用或环境变量 ADB_PATH 指定;
  2. 手机开「USB 调试」, 用数据线连接同一台电脑;
  3. 电脑当前默认出口应为手机网卡 (scripts/net_egress.ps1 bind), 否则探测的是办公 IP。

用法:
  .venv\\Scripts\\python.exe scripts\\rotate_carrier_ip.py            # 自动切换
  .venv\\Scripts\\python.exe scripts\\rotate_carrier_ip.py --check     # 只看当前出口 IP
手动兜底: 手机飞行模式开 10 秒再关, 然后本脚本 --check 验证 IP 已变。
"""

import gbk_guard  # noqa: F401

import datetime
import os
import re
import subprocess
import sys
import time
import urllib.request

LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "rotate_ip.log")
IP_PROBES = (
    "http://members.3322.org/dyndns/getip",
    "http://myip.ipip.net",
    "http://cip.cc",
)
IPV4_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def _adb_path() -> str:
    return os.environ.get("ADB_PATH", "adb")


def _adb(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run([_adb_path(), *args], capture_output=True, text=True, timeout=timeout)


def get_public_ip(timeout: int = 8) -> str | None:
    """探测公网出口 IPv4, 多源兜底, 全失败返回 None."""
    for url in IP_PROBES:
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
            m = IPV4_RE.search(text)
            if m:
                return m.group(0)
        except Exception:
            continue
    return None


def _one_device_serial() -> str:
    r = _adb("devices")
    lines = [ln.strip() for ln in (r.stdout or "").splitlines()[1:] if ln.strip()]
    serials = [ln.split("\t")[0] for ln in lines if ln.endswith("\tdevice")]
    if not serials:
        raise SystemExit(
            "[!] 未发现 adb 设备: 确认手机已 USB 连接、已开 USB 调试、电脑已装 platform-tools"
        )
    if len(serials) > 1:
        raise SystemExit(f"[!] 检测到多台设备 {serials}, 暂不自动选择, 请只插一台")
    return serials[0]


def toggle_airplane(serial: str, off_wait: int = 10) -> None:
    print("[1/3] 开飞行模式 ...")
    _adb("-s", serial, "shell", "cmd", "connectivity", "airplane-mode", "enable", timeout=30)
    time.sleep(3)
    print(f"[2/3] 关飞行模式 (等 {off_wait}s 让数据业务重连) ...")
    _adb("-s", serial, "shell", "cmd", "connectivity", "airplane-mode", "disable", timeout=30)
    time.sleep(off_wait)


def wait_new_ip(old_ip: str | None, max_wait: int = 120) -> str | None:
    print(f"[3/3] 轮询新出口 IP (最长 {max_wait}s) ...")
    deadline = time.time() + max_wait
    while time.time() < deadline:
        ip = get_public_ip()
        if ip and ip != old_ip:
            return ip
        time.sleep(5)
    return None


def append_log(line: str) -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{stamp}] {line}\n")


def main() -> int:
    argv = [a for a in sys.argv[1:] if not a.startswith("-")]
    check_only = "--check" in sys.argv
    serial = _one_device_serial()
    print(f"adb 设备: {serial}")

    old_ip = get_public_ip()
    if old_ip is None:
        print("[!] 当前无法探测公网出口 IP (网络异常或探测源全部不可达)")
        return 2
    print(f"当前出口 IP: {old_ip}")

    if check_only:
        append_log(f"check ip={old_ip}")
        return 0

    toggle_airplane(serial)
    new_ip = wait_new_ip(old_ip)
    if new_ip:
        print(f"[OK] 出口 IP 已更换: {old_ip} -> {new_ip}")
        append_log(f"rotate ok {old_ip} -> {new_ip}")
        return 0
    print(f"[!] {120}s 内未观测到新 IP (旧: {old_ip})。")
    print("    兜底: 手动开关一次飞行模式, 再跑 --check 验证; 部分机型需用设置界面切飞行模式。")
    append_log(f"rotate fail old={old_ip}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
