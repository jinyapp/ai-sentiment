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
# 分片级出口台账（2026-12-09）：一行 = 一片采集
# {ts, batch, platform, stage, chunk, words, slot, egress, phone_mb, rc, marker}
# 与 traffic_stages.jsonl 的分工：那边是「阶段总量」（谁在跑），这边是「哪一片走的
# 哪条出口、花了多少手机流量、结果如何」——流量页按这个回答「为什么用手机」。
EGRESS_LOG = ROOT / "logs" / "egress_chunks.jsonl"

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


# ─────────────────── 手机流量月度额度（2026-12-09）───────────────────
# 目的：手机热点只承载「少而关键」的请求（xhs、wb-T3），但代码写错/重跑/平台反复
# 触发时仍可能把套餐烧光。这里按月累计手机网卡的计费字节，超额度就让出口选择把
# 手机代理这条线整体跳过（采集退回直连），本月底/手动 --phone-reset 才恢复。
# 口径：手机网卡 recv+sent 累计字节的增量（读 .NET GetIPStatistics，与 egress_lib
# 同一数据源）；网卡重插导致计数清零时按「归零重算」处理，不虚增。
PHONE_STATE = ROOT / "logs" / "phone_quota.json"

_PHONE_PS = (
    "$n=[System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | "
    "Where-Object { $_.OperationalStatus -eq 'Up' -and ($_.Description -match "
    "'Apple Mobile Device|Remote NDIS|RNDIS|Mobile Broadband|WWAN|Cellular' -or "
    "$_.Name -match 'USB|手机') } | Select-Object -First 1; "
    "if($n){ $s=$n.GetIPStatistics(); \"$($s.BytesReceived) $($s.BytesSent)\" } else { '0 0' }"
)


def phone_bytes() -> int | None:
    """手机网卡累计收发字节（rx+tx）；网卡不在/读不到返回 None。"""
    try:
        r = subprocess.run(
            [_ps_exe(), "-NoProfile", "-NonInteractive", "-Command", _PHONE_PS],
            capture_output=True, text=True, timeout=20,
            encoding="utf-8", errors="replace")
        parts = (r.stdout or "").strip().split()
        if len(parts) == 2:
            return int(parts[0]) + int(parts[1])
    except Exception as exc:  # noqa: BLE001 —— 额度判断失败不影响采集
        print(f"[traffic] 手机网卡计数读取失败（忽略）: {exc}")
    return None


def _quota_gb() -> float:
    """config\\network.yaml 的 quota_gb；0/缺省 = 不限额。"""
    try:
        import yaml

        cfg = yaml.safe_load((ROOT / "config" / "network.yaml").read_text(encoding="utf-8")) or {}
        return float(cfg.get("quota_gb") or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def phone_usage(save: bool = True) -> dict:
    """本月手机流量用量与额度。

    返回 {month, used_gb, quota_gb, exceeded, last_gb}；额度为 0 时 exceeded 恒 False。
    只在进程真的发起请求时调用（每片一次），开销可忽略。
    """
    month = time.strftime("%Y-%m")
    quota = _quota_gb()
    st = {}
    try:
        raw = json.loads(PHONE_STATE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            st = raw
    except (OSError, ValueError):
        st = {}

    cur = phone_bytes()
    used = float(st.get("used") or 0)
    last = st.get("last")
    days = st.get("days") if isinstance(st.get("days"), dict) else {}
    today = time.strftime("%Y-%m-%d")
    if st.get("month") != month:
        used, last, days = 0.0, None, {}    # 换月：重新计
    if cur is not None:
        if isinstance(last, int) and cur >= last:
            delta = cur - last
            used += delta
            # 按天记账（流量页画趋势用）；只保留本月
            days[today] = float(days.get(today) or 0) + delta
        # cur < last：网卡重插/计数清零，本片增量算不出来，直接以当前值为新基线
        last = cur
    if save:
        try:
            PHONE_STATE.parent.mkdir(parents=True, exist_ok=True)
            PHONE_STATE.write_text(json.dumps(
                {"month": month, "used": used, "last": last, "days": days}), encoding="utf-8")
        except OSError:
            pass
    used_gb = used / (1024 ** 3)
    return {"month": month, "used_gb": used_gb, "quota_gb": quota,
            "exceeded": bool(quota > 0 and used_gb >= quota),
            "last_gb": (last or 0) / (1024 ** 3),
            "days": {d: round(v / (1024 ** 3), 4) for d, v in sorted(days.items())}}


def phone_reset() -> float:
    """手动清零本月用量（换套餐/换卡/误算时用）。"""
    st = {"month": time.strftime("%Y-%m"), "used": 0.0, "last": phone_bytes()}
    try:
        PHONE_STATE.parent.mkdir(parents=True, exist_ok=True)
        PHONE_STATE.write_text(json.dumps(st), encoding="utf-8")
    except OSError:
        pass
    return 0.0


def chunk_begin() -> int | None:
    """一片采集开始前：拿手机网卡字节基线（读不到就 None，后面 phone_mb 记 null）。"""
    return phone_bytes()


def chunk_log(begin: int | None, *, platform: str, stage: str = "",
              chunk: str = "", words: int | None = None, slot: str = "",
              egress: str = "", rc: int | None = None, marker: str = "",
              note: str = "") -> dict:
    """一片采集结束后落一行台账；phone_mb 为本次手机网卡增量（直连片≈0）。

    只做记账、不抛异常：埋点失败不能影响采集本身。
    """
    row = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "batch": os.environ.get("AI_BATCH_NAME", ""),
        "platform": platform, "stage": stage or "", "chunk": chunk,
        "words": words, "slot": slot or "", "egress": egress or "",
        "phone_mb": None, "rc": rc, "marker": marker or "", "note": note or "",
    }
    if begin is not None:
        cur = phone_bytes()
        if cur is not None and cur >= begin:
            row["phone_mb"] = round((cur - begin) / (1024 ** 2), 2)
    try:
        EGRESS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with EGRESS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return row


def egress_rows(days: int = 7, limit: int = 500) -> list[dict]:
    """读最近 N 天分片台账（新→旧），给流量页用。"""
    if not EGRESS_LOG.exists():
        return []
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))
    out: list[dict] = []
    try:
        lines = EGRESS_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in reversed(lines):
        if len(out) >= limit:
            break
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if str(r.get("ts") or "") >= cutoff:
            out.append(r)
    return out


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

    if "--phone-usage" in sys.argv:
        u = phone_usage(save=False)
        print(f"[phone] {u['month']} 已用 {u['used_gb']:.2f} GB"
              + (f" / 额度 {u['quota_gb']:.0f} GB" + ("（已超额，采集将退回直连）"
                                                      if u["exceeded"] else "（正常）")
                 if u["quota_gb"] else "（未设额度）"))
        sys.exit(0)
    if "--phone-reset" in sys.argv:
        phone_reset()
        print("[phone] 本月手机流量计数已清零")
        sys.exit(0)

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
