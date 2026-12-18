"""出口 IP 守卫（2026-12-08）。

问题：现有熔断是按「平台 + 阶段」算的，一个出口 IP 已经被平台标记了，下一轮换
个阶段还能接着打，等于在坏 IP 上反复撞。机房专线那 10 个连续地址、以及手机流量
卡这种补充通道，都需要一个「这条出口还能不能用」的判断，并且要按出口分别统计。

做法：
- 配置 config/egress.yaml 里列 slots（每个 slot = 一条出口，url 为空表示直连），
  并声明它服务哪些平台；
- 每跑完一个采集分片记一次成败（分片级样本，不是单请求级——MediaCrawler 是子
  进程，拿不到逐请求结果）；
- 滚动窗口内失败率达到阈值且样本数够，封该 slot 一段时间（cooldown），期间该平台
  不再走它；同一平台所有 slot 都封了，抛 EgressBlocked，让调用方跳过本轮而不是
  退回直连把主 IP 也搭进去；
- 状态写 logs/ip_guard.json，health_check 和 CLI 都能读。

用法：
  python pipeline\\ip_guard.py --status
  python pipeline\\ip_guard.py --unblock all
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = ROOT / "config" / "egress.yaml"
STATE_PATH = ROOT / "logs" / "ip_guard.json"

DEFAULTS = {
    "enabled": False,
    "window_min": 60,
    "min_samples": 4,
    "fail_rate": 0.4,
    "cooldown_min": 90,
    "max_events": 200,
}

# 退出时打的标记：这些算「出口失败」，正常运行的空结果不算
_FAIL_MARKERS = ("461", "216", "blocked", "captcha", "datafetcherror", "登录已过期",
                 "timeout")


class EgressBlocked(RuntimeError):
    """该平台名下所有出口都被封了：本轮跳过，不要退回直连。"""


def phone_nic_available() -> bool:
    """手机网卡当前是否在位（热点/数据线）。网卡不在 → 所有手机 slot 不可用。

    2026-12-18：手机出口是 xhs 的唯一线路。此前手机网卡掉了之后，`_proxy_env`
    的 `_ensure_local_proxy` 拉不起来会 pop 掉 slot、退回直连办公网——正是「绝不退回
    直连」要防的打脏办公网 IP 路径。统一的修法是让 pick 阶段就把手机 slot 视为不可用：
    xhs（仅手机 slot）→ 抛 EgressBlocked 跳过本片；wb/dy 主出口是办公网直连，照常跑。

    失败开放：读不到/判定异常时返回 True，不改变既有行为（宁可照旧走、也不要误杀）。
    """
    try:
        import netbind
        return netbind.phone_ip() is not None
    except Exception:
        return True


def _is_phone_slot(s: dict) -> bool:
    """slot 是否指向本机手机代理（本地回环地址 = netbind 的 7891）。"""
    url = str(s.get("url") or "")
    return any(h in url for h in ("127.0.0.1", "localhost", "[::1]"))


def _now() -> datetime:
    return datetime.now()


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def load_cfg() -> dict:
    cfg = dict(DEFAULTS)
    try:
        raw = yaml.safe_load(CFG_PATH.read_text(encoding="utf-8")) or {}
    except OSError:
        raw = {}
    for k in DEFAULTS:
        if k in raw:
            cfg[k] = raw[k]
    cfg["slots"] = []
    for i, s in enumerate(raw.get("slots") or [], 1):
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or f"slot-{i}").strip()
        cfg["slots"].append({
            "id": sid,
            "url": str(s.get("url") or "").strip(),
            "platforms": [str(p).strip().lower() for p in (s.get("platforms") or [])],
            "stages": [str(x).strip() for x in (s.get("stages") or [])],
            "fallback_after_min": int(s.get("fallback_after_min") or 0),
            "note": str(s.get("note") or ""),
        })
    return cfg


def slot_of(slot_id: str, cfg: dict | None = None) -> dict | None:
    """按 id 取 slot 定义（找不到返回 None）。"""
    cfg = cfg or load_cfg()
    for s in cfg["slots"]:
        if s["id"] == slot_id:
            return s
    return None


def slot_kind(platform: str, slot_id: str, cfg: dict | None = None) -> str:
    """这条 slot 的出口类型：phone（本机手机代理）/ office（直连）/ static（外部代理）。

    分片台账与流量页靠它把「走手机」和「走办公」分开统计。
    """
    if not slot_id or slot_id == "proxy.yaml":
        return "static" if slot_id else "office"
    s = slot_of(slot_id, cfg)
    if not s:
        return "office"
    url = s.get("url") or ""
    if not url:
        return "office"
    if any(h in url for h in ("127.0.0.1", "localhost", "[::1]")):
        return "phone"
    return "static"


def _load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("slots"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"slots": {}}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _slot_state(state: dict, sid: str) -> dict:
    st = state["slots"].get(sid)
    if not isinstance(st, dict):
        st = {"events": [], "blocked_until": ""}
        state["slots"][sid] = st
    st.setdefault("events", [])
    st.setdefault("blocked_until", "")
    return st


def _parse_ts(s) -> datetime | None:
    """'%Y-%m-%d %H:%M:%S' → datetime；空/格式不对返回 None。"""
    if not s:
        return None
    try:
        return datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _blocked_until(st: dict) -> datetime | None:
    s = str(st.get("blocked_until") or "")
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def is_blocked(sid: str, cfg: dict | None = None, state: dict | None = None) -> bool:
    cfg = cfg or load_cfg()
    state = state or _load_state()
    st = state["slots"].get(sid)
    if not st:
        return False
    until = _blocked_until(st)
    return bool(until and until > _now())


def slots_for(platform: str, cfg: dict | None = None,
              stage: str | None = None) -> list[dict]:
    """该平台在配置里挂了哪几条出口（不含封禁判断）。

    stage（2026-12-09）：可选的阶段标签（如 "T3"）。slot 写了 stages 时只有阶段命中才
    算候选，没写 stages 的 slot 对所有阶段都适用。这样「同城热搜词走手机、属地词走
    办公」能共存，且不必把出口选择拆成两套逻辑。
    """
    cfg = cfg or load_cfg()
    out = []
    for s in cfg["slots"]:
        if platform not in (s.get("platforms") or []):
            continue
        stages = s.get("stages") or []
        if stages and stage not in stages:
            continue
        out.append(s)
    return out


def pick(platform: str, stage: str | None = None) -> dict | None:
    """挑一条可用出口。返回 {id, url}；url 为空表示直连。

    返回 None 表示「配置里没有这个平台的 slot」——调用方沿用旧逻辑（proxy.yaml
    或直连）。若该平台配了 slot 但全被封，抛 EgressBlocked。
    """
    cfg = load_cfg()
    cands = slots_for(platform, cfg, stage)
    if not cands:
        return None
    if not cfg.get("enabled"):
        # 守卫关着：只读配置、不做封禁判断，仍然按第一个 slot 走，便于灰度
        s = cands[0]
        return {"id": s["id"], "url": s["url"]}
    state = _load_state()
    # 手机网卡不在位（2026-12-18）：本机手机代理 slot 全当不可用，避免退回直连打脏办公网 IP。
    # 只在确实没有手机网卡时生效，判定失败（phone_nic_available 返回 True）时行为不变。
    phone_ok = phone_nic_available()
    prev_block_at = None
    for s in cands:
        if not phone_ok and _is_phone_slot(s):
            continue
        if is_blocked(s["id"], cfg, state):
            st = state["slots"].get(s["id"]) or {}
            prev_block_at = _parse_ts(st.get("blocked_at") or st.get("blocked_until"))
            continue
        # 兜底延迟（2026-12-09）：主出口刚被封时不要立刻跳另一条出口，否则同一账号
        # 短时间换运营商更像异常。fallback_after_min=20 表示「被封满 20 分钟才启用兜底」，
        # 这段窗口内的分片直接跳过，不采也不换线。
        delay = int(s.get("fallback_after_min") or 0)
        if delay and prev_block_at:
            ready = prev_block_at + timedelta(minutes=delay)
            if _now() < ready:
                raise EgressBlocked(
                    f"{s['id']} 兜底冷却中（主出口封于 {_ts(prev_block_at)}，"
                    f"{delay} 分钟后即 {_ts(ready)} 才启用）")
        return {"id": s["id"], "url": s["url"]}
    reason = "手机网卡不在位（热点/数据线）" if not phone_ok else "封禁期"
    raise EgressBlocked(
        f"{platform} 的 {len(cands)} 条出口全部不可用（{reason}）：" +
        "、".join(s["id"] for s in cands))


def report(platform: str, slot_id: str, ok: bool, marker: str = "") -> dict | None:
    """记一次分片结果；返回被封禁的 slot 信息（本次刚触发）或 None。"""
    cfg = load_cfg()
    state = _load_state()
    st = _slot_state(state, slot_id)
    now = _now()
    st["events"].append({"ts": _ts(now), "platform": platform,
                         "ok": bool(ok), "marker": marker[:40]})
    keep = int(cfg.get("max_events") or 200)
    st["events"] = st["events"][-keep:]

    tripped = None
    window = int(cfg.get("window_min") or 60)
    cut = now - timedelta(minutes=window)
    recent = []
    for e in st["events"]:
        try:
            if datetime.strptime(e["ts"], "%Y-%m-%d %H:%M:%S") >= cut:
                recent.append(e)
        except (KeyError, ValueError):
            continue
    n = len(recent)
    fails = sum(1 for e in recent if not e.get("ok"))
    st["last_n"] = n
    st["last_fails"] = fails
    st["last_rate"] = round(fails / n, 3) if n else 0.0
    st["last_at"] = _ts(now)

    if (cfg.get("enabled") and n >= int(cfg.get("min_samples") or 4)
            and fails / n >= float(cfg.get("fail_rate") or 0.4)):
        st["blocked_until"] = _ts(now + timedelta(minutes=int(cfg.get("cooldown_min") or 90)))
        st["blocked_at"] = _ts(now)   # 兜底延迟用（fallback_after_min，2026-12-09）
        st["events"] = []          # 封禁后清样本，解封重新算
        tripped = {"slot": slot_id, "platform": platform, "n": n, "fails": fails,
                   "until": st["blocked_until"]}
        print(f"[ip-guard] {slot_id} 近 {window} 分钟 {fails}/{n} 次失败"
              f"（{fails / n:.0%}）→ 封到 {st['blocked_until']}，平台 {platform} 暂停走这条")
    _save_state(state)
    return tripped


def note_failed_marker(platform: str, slot_id: str, marker: str) -> dict | None:
    """子进程退出码为 0 但日志里出现风控标记时，按失败计。"""
    m = (marker or "").lower()
    if any(k in m for k in _FAIL_MARKERS):
        return report(platform, slot_id, False, marker)
    return report(platform, slot_id, True, marker)


def status() -> list[dict]:
    """给 health_check / CLI 看：每条出口的窗口内失败率与封禁状态。"""
    cfg = load_cfg()
    state = _load_state()
    out = []
    for s in cfg["slots"]:
        st = state["slots"].get(s["id"]) or {}
        until = _blocked_until(st) if st else None
        out.append({
            "id": s["id"],
            "platforms": s["platforms"],
            "direct": not s["url"],
            "n": st.get("last_n", 0),
            "fails": st.get("last_fails", 0),
            "rate": st.get("last_rate", 0.0),
            "blocked": bool(until and until > _now()),
            "blocked_until": st.get("blocked_until", ""),
            "last_at": st.get("last_at", ""),
            "note": s["note"],
        })
    return out


def unblock(slot_id: str = "all") -> int:
    state = _load_state()
    n = 0
    for sid, st in state["slots"].items():
        if slot_id in ("all", sid) and st.get("blocked_until"):
            st["blocked_until"] = ""
            n += 1
    _save_state(state)
    return n


def _main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="出口 IP 守卫")
    ap.add_argument("--status", action="store_true", help="打印各出口状态")
    ap.add_argument("--unblock", nargs="?", const="all", help="解封某条出口或 all")
    a = ap.parse_args()
    if a.unblock:
        print(f"[ip-guard] 已解封 {unblock(a.unblock)} 条出口")
    cfg = load_cfg()
    print(f"[ip-guard] enabled={cfg['enabled']} 窗口={cfg['window_min']}min "
          f"阈值={cfg['fail_rate']:.0%}（样本≥{cfg['min_samples']}）"
          f" 封禁={cfg['cooldown_min']}min")
    rows = status()
    if not rows:
        print("  （config/egress.yaml 未配置 slots，当前沿用 proxy.yaml / 直连）")
    for r in rows:
        flag = f"封禁至 {r['blocked_until']}" if r["blocked"] else "可用"
        kind = "直连" if r["direct"] else "代理"
        print(f"  - {r['id']:<12} {kind} {','.join(r['platforms']) or '-':<10} "
              f"{r['fails']}/{r['n']} 失败率 {r['rate']:.0%} {flag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())