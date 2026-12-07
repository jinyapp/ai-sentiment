"""分段流量计量（2026-10-22）：把批次流量拆到「平台 / 阶段」。

为什么需要：10-22 00:00 批实测 280MB（收 177.9 / 发 102.1），但**不知道钱花在哪**——
是搜索页、详情页、评论，还是浏览器打开平台首页时的图片/视频，或者是批次期间
后台进程（百度网盘/抖音客户端/网易云…）蹭了手机默认路由。没有归因，任何省流改动
都是盲调。

实现：批次在进入/退出各阶段时打点，读「所有在线网卡」的累计收发字节做差分，
写 `logs/traffic_stages.jsonl`（一行一个阶段）。一次 snapshot 约 0.5~1s，
每批 15~20 次打点，对总耗时无影响。

数据源选择（踩过的坑）：
  ① `Get-NetAdapterStatistics` 在本机**不返回手机网卡行**（10-21 流量计量首次失败的原因）；
  ② 项目 venv 没有 psutil（且无 pip，装不了）；
  ③ 故沿用 `egress_lib.ps1` 已验证的 .NET `NetworkInterface.GetIPStatistics()`
     （IPv4 + IPv6 相加，与 IF-MIB 同口径）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAGE_LOG = ROOT / "logs" / "traffic_stages.jsonl"

_PS = (
    "$r=0; $s=0; "
    "$n=[System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | "
    "Where-Object { $_.NetworkInterfaceType -ne 'Loopback' -and $_.OperationalStatus -eq 'Up' }; "
    "foreach($i in $n){ "
    "  try { $v4=$i.GetIPv4Statistics(); $r+=$v4.BytesReceived; $s+=$v4.BytesSent } catch {} "
    "  try { $v6=$i.GetIPv6Statistics(); $r+=$v6.BytesReceived; $s+=$v6.BytesSent } catch {} "
    "}; "
    "\"$r $s\""
)


def _ps_exe() -> str:
    """Windows PowerShell 可执行文件路径。

    2026-12-07 修：原来直接写 "powershell"，靠 PATH 找。计划任务和用户桌面会话里
    PATH 带 System32 没问题，但 agent 的 pwsh 会话里 PATH 不含 System32，
    subprocess 抛 `[WinError 2] 系统找不到指定的文件`，计量整批静默变成 total_mb=None
    （当天 09:55~10:00 两个阶段就是这样丢的）。先 which，找不到就按绝对路径回落。
    """
    found = shutil.which("powershell") or shutil.which("powershell.exe")
    if found:
        return found
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(cand)


def snapshot() -> tuple[int, int] | None:
    """所有在线网卡的累计 (received, sent) 字节；读不到返回 None（不阻断批次）。"""
    try:
        r = subprocess.run(
            [_ps_exe(), "-NoProfile", "-NonInteractive", "-Command", _PS],
            capture_output=True, text=True, timeout=20,
            encoding="utf-8", errors="replace")
        parts = (r.stdout or "").strip().split()
        if len(parts) == 2:
            return int(parts[0]), int(parts[1])
    except Exception as exc:  # noqa: BLE001 - 计量本身绝不影响采集
        print(f"[traffic] 快照失败（忽略）: {exc}")
    return None


_APPEND_WARNED = False


def _append(row: dict) -> None:
    """追加一行阶段记录。

    写盘失败只告警、不抛异常（计量绝不影响采集），但**不能静默**：2026-12-07 之前
    这里是 `except: pass`，磁盘满/目录权限变化时整段计量会无声消失，汇总看上去只是
    「这批流量小」。现在把原因打到 stderr，且只喊第一声——磁盘坏掉时每阶段一次会
    把批次日志淹掉，喊一次足够让人去查 `logs/traffic_stages.jsonl`。
    """
    global _APPEND_WARNED
    try:
        STAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with STAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        _APPEND_WARNED = False
    except Exception as exc:  # noqa: BLE001
        if not _APPEND_WARNED:
            _APPEND_WARNED = True
            print(f"[traffic] 阶段记录写盘失败（计量数据丢失，采集继续）: "
                  f"{STAGE_LOG} -> {exc}", file=sys.stderr)


@contextmanager
def stage(label: str, batch: str = ""):
    """阶段计量：进入退出各取一次快照，结束时写一行 jsonl（含耗时/收发 MB）。"""
    a = snapshot()
    t0 = time.time()
    try:
        yield
    finally:
        b = snapshot()
        dt = round(time.time() - t0, 1)
        row = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "batch": batch,
               "stage": label, "sec": dt}
        if a and b:
            row["recv_mb"] = round((b[0] - a[0]) / 1048576, 2)
            row["sent_mb"] = round((b[1] - a[1]) / 1048576, 2)
            row["total_mb"] = round(row["recv_mb"] + row["sent_mb"], 2)
        else:
            row["total_mb"] = None
        _append(row)
        if row.get("total_mb") is not None:
            print(f"[traffic] {label}: 收 {row['recv_mb']} / 发 {row['sent_mb']} "
                  f"/ 合计 {row['total_mb']} MB（{dt}s）")


def report(batch: str | None = None, tail: int = 0) -> str:
    """按阶段汇总（同一阶段多次运行合并），供批次末尾打印/人工复核。"""
    if not STAGE_LOG.exists():
        return "[traffic] 尚无分段计量数据"
    rows = []
    for line in STAGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if batch and r.get("batch") != batch:
            continue
        rows.append(r)
    if tail:
        rows = rows[-tail:]
    agg: dict[str, list] = {}
    miss = 0
    for r in rows:
        if r.get("total_mb") is None:      # 打点失败的行：计入次数，但不计入流量
            miss += 1
        k = r.get("stage") or "?"
        a = agg.setdefault(k, [0, 0.0, 0.0, 0.0])  # 次数, recv, sent, sec
        a[0] += 1
        a[1] += r.get("recv_mb") or 0
        a[2] += r.get("sent_mb") or 0
        a[3] += r.get("sec") or 0
    out = ["[traffic] 分段汇总（MB）",
           f"{'阶段':<28}{'次数':>4}{'收':>9}{'发':>9}{'合计':>9}{'秒':>8}"]
    for k, (n, rv, sv, sec) in sorted(agg.items(), key=lambda x: -(x[1][1] + x[1][2])):
        out.append(f"{k:<28}{n:>4}{rv:>9.1f}{sv:>9.1f}{rv + sv:>9.1f}{sec:>8.0f}")
    tot = sum(v[1] + v[2] for v in agg.values())
    out.append(f"{'总计':<28}{'':>4}{'':>9}{'':>9}{tot:>9.1f}")
    if miss:
        # 静默丢数比报错更危险：不写这一行，汇总看起来「流量变小了」而不是「没测到」
        out.append(f"（其中 {miss} 个阶段没取到网卡计数，未计入流量；"
                   f"排查见 logs\\traffic_stages.jsonl 里 total_mb=null 的行）")
    return "\n".join(out)


if __name__ == "__main__":
    import sys

    b = None
    if "--batch" in sys.argv:
        b = sys.argv[sys.argv.index("--batch") + 1]
    if "--idle" in sys.argv:
        # 批次前「空转基线」：测出该时段后台流量速率（爬虫还没开始跑），
        # 用于把批次总流量拆成「爬虫」与「后台」两块（2026-10-22 就是这么发现
        # 残留抖音标签吃了 4MB/s 的）。
        sec = int(sys.argv[sys.argv.index("--idle") + 1])
        with stage(f"基线-批次前空转{sec}s", batch=b or ""):
            time.sleep(sec)
    print(report(batch=b))
