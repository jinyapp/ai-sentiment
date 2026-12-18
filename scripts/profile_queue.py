# -*- coding: utf-8 -*-
"""手工画像队列处理器（2026-12-16）：把「点了生成」变成「排进队列，由外部执行」。

为什么是队列而不是直接跑
------------------------
治理台（8787）由沙箱/会话侧启动时，落在 Windows Job Object 里，**它创建的任何
子进程都 rc=5、零输出**（实测：连 python -c "print(1)" 都失败；自检接口
/api/profile/selftest 可复现）。而画像是必须跑 event_profile_v4.py 子进程的。

能脱离该 Job 的启动方式（wscript / cscript / schtasks / Start-Process wscript）
在本机安全策略下全被拦截，所以不能在服务里解决。改为：

  gov_server  POST /api/profile  →  只往 data/profile_queue.json 追加一条
  外部执行器  scripts/profile_worker.py  →  消费队列、跑 v4、刷页面
  前端        轮询 /api/profile/status  →  读队列状态 + 报告是否已产出

谁来跑 worker？两种都支持：
  ① 计划任务/采集编排顺带跑（推荐，零额外常驻进程）；
  ② 手动一条命令。worker 自己有锁，重复触发安全。

队列文件结构（原子写，避免半截 JSON）：
    {"items": [{"eid": 817, "state": "queued|running|done|failed",
                "at": "2026-12-16 23:30", "by": "gov", "msg": ""}]}
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline"), str(ROOT / "scripts")]

QUEUE = ROOT / "data" / "profile_queue.json"
LOCK = ROOT / "logs" / ".profile_worker.lock"


def load() -> dict:
    if not QUEUE.exists():
        return {"items": []}
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"items": []}


def save(d: dict) -> None:
    """原子写：先写临时文件再替换，避免 gov_server 读到半截 JSON。"""
    QUEUE.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, QUEUE)


def enqueue(eid: int, by: str = "gov") -> dict:
    """入队。同一 eid 已在队列里（未完成）就不重复加，返回现有条目。"""
    d = load()
    for it in d["items"]:
        if int(it.get("eid") or 0) == int(eid) and it.get("state") in ("queued", "running"):
            return {"ok": True, "state": it["state"], "msg": "已在队列中", "eid": eid,
                    "item": it}
    it = {"eid": int(eid), "state": "queued",
          "at": datetime.now().strftime("%Y-%m-%d %H:%M"), "by": by, "msg": ""}
    d["items"].append(it)
    # 只留最近 200 条，避免文件无限增长
    d["items"] = d["items"][-200:]
    save(d)
    return {"ok": True, "state": "queued", "msg": "已排入队列", "eid": eid, "item": it}


def find(eid: int) -> dict | None:
    for it in reversed(load()["items"]):
        if int(it.get("eid") or 0) == int(eid):
            return it
    return None


def mark(eid: int, state: str, msg: str = "") -> None:
    d = load()
    for it in reversed(d["items"]):
        if int(it.get("eid") or 0) == int(eid):
            it["state"] = state
            it["msg"] = msg
            it["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            break
    else:
        d["items"].append({"eid": int(eid), "state": state, "msg": msg,
                           "at": datetime.now().strftime("%Y-%m-%d %H:%M"), "by": "worker"})
    save(d)


def pending() -> list[dict]:
    return [it for it in load()["items"] if it.get("state") == "queued"]


def acquire_lock() -> bool:
    """文件锁：同机只允许一个 worker 在跑，避免并发重出同一份报告。"""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        # 锁文件超过 30 分钟视为残留（进程崩了没清）
        try:
            if (datetime.now().timestamp() - LOCK.stat().st_mtime) > 1800:
                LOCK.unlink()
                return acquire_lock()
        except OSError:
            pass
        return False


def heartbeat() -> None:
    """刷新锁文件 mtime，让 worker_alive() 能判断执行器还在不在。

    --loop 常驻模式每轮巡检都调一次；一次性调用正常跑完会 release_lock，
    所以不需要额外心跳。崩溃后 mtime 停住，ALIVE_WINDOW 秒后自动判离线。
    """
    try:
        os.utime(LOCK, None)
    except OSError:
        pass


ALIVE_WINDOW = 120   # 秒：锁 mtime 在此之内就算执行器在线


def worker_alive() -> bool:
    """执行器是否在线（供前端提示「排队中但没人消费」）。"""
    try:
        if not LOCK.exists():
            return False
        return (datetime.now().timestamp() - LOCK.stat().st_mtime) <= ALIVE_WINDOW
    except OSError:
        return False


def release_lock() -> None:
    try:
        LOCK.unlink()
    except OSError:
        pass
