# -*- coding: utf-8 -*-
"""手工画像产线（2026-12-16）：在治理台搜事件 → 当场出画像 → 按热点自动归位。

为什么要有手工产线
------------------
自动产线（pipeline/event_bridge.py）只看「今天台账里达标的事件」，受三个约束：
  - 新鲜度：last_day 在近 10 天内；
  - 状态：active / cooling；
  - 额度：MAX_PER_DAY=4，且已有报告的帖数不涨 20% 就不重跑。
这三个约束对「用户想现在看某件事的画像」都不适用——他要的是任意事件、立刻出。

与自动产线的关系
----------------
**产物同一份，入口各走各的**：
  - 手工入口直接调 event_profile_v4.py --eid，不经过 event_bridge.candidates，
    因而绕开窗口/额度/幂等三重约束（那三条是给自动产线防重复防刷屏的）；
  - 出完报告照样写 events.json 与 data/report_meta.json，展示层无法区分来源，
    只在卡片上标 source=manual。
  - 归位不反问用户：热则进主区、冷则自动收进折叠区。用户不用做判断题，
    但能在画像页页签末端的「非热点画像」里找到自己刚生成的那份。

**两条执行路径，按环境自动选**（2026-12-16 晚，二次改）
------------------------------------------------------
1. **进程内**（首选，当前生效）：直接 `event_profile_v4.run_eid(eid)`，在服务进程里跑。
   因为 v4 只依赖标准库（sqlite3/json/re/datetime），import 进来就能用，不需要子进程。
2. **队列兜底**：一次进程内实测失败（比如服务所在解释器缺依赖）才退回队列，
   由外部 scripts/profile_worker.py 消费。

为什么不再默认起子进程：治理台 8787 由计划任务/会话侧启动时落在 Windows Job Object 里，
它创建的任何子进程都 rc=5、零输出（连 python -c "print(1)" 都失败，
/api/profile/selftest 可复现）。这是进程创建层面的限制，不是代码问题，
所有能脱离 Job 的启动方式（wscript/cscript/schtasks/Start-Process wscript）本机全被拦截。

  POST /api/profile          → profile_api.start()  起后台线程，进程内跑 v4
  GET  /api/profile/status   → profile_api.status() 读内存状态 + 报告是否已产出

失败只影响这一次，不落半成品：v4 自己写文件，失败时文件不更新。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline"), str(ROOT / "scripts"),
                str(ROOT / "event-profile")]

import profile_queue as pq  # noqa: E402

# 一律用 venv 的解释器（项目铁律：python 一律 .venv\Scripts\python.exe）。
# 队列兜底路径会起子进程，必须指定 venv（gov_server 本身可能由系统 python 启动）。
_VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
PY = str(_VENV_PY) if _VENV_PY.exists() else sys.executable

PROFILE_DIR = ROOT / "event-profile"
ENGINE = PROFILE_DIR / "event_profile_v4.py"
REG = PROFILE_DIR / "events.json"

_lock = threading.Lock()
_JOBS: dict[int, dict] = {}          # eid -> {state, msg, started, ended, mode}


def _job(eid: int) -> dict:
    with _lock:
        return dict(_JOBS.get(eid) or {})


def _set(eid: int, **kw) -> None:
    with _lock:
        j = _JOBS.setdefault(eid, {})
        j.update(kw)


def _queue_job(eid: int) -> dict:
    """队列里这个 eid 的最新状态，映射成前端认的 {state, msg, ...}。

    队列里没有记录（从没点过）→ 返回空 dict，前端按 has_report 决定显示
    「有报告」还是「可以生成」。
    """
    it = pq.find(eid)
    if not it:
        return {}
    return {"state": it.get("state") or "", "msg": it.get("msg") or "",
            "at": it.get("at") or "", "updated": it.get("updated") or "",
            "by": it.get("by") or ""}


def list_state(eids: list[int]) -> dict:
    """批量：eid -> {has_report, state, level, msg}，供事件搜索列表渲染按钮文案。

    一次读注册表 + 一次读队列，不逐条查库分区——60 条列表逐条 describe() 会有
    60 次 sqlite 连接，翻页会明显卡。
    """
    reg = {}
    if REG.exists():
        try:
            reg = json.loads(REG.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            reg = {}
    q = {}
    try:
        for it in pq.load()["items"]:
            q[int(it.get("eid") or 0)] = it
    except (ValueError, OSError):
        pass

    out = {}
    for eid in eids:
        eid = int(eid)
        card = reg.get(f"e{eid}") or {}
        j = _job(eid) or (q.get(eid) or {})
        st = j.get("state") or ""
        if st not in ("running", "queued", "failed"):
            st = "done" if card else "idle"
        out[eid] = {"has_report": bool(card), "state": st,
                    "msg": j.get("msg") or "",
                    "report_at": card.get("updated") or ""}
    return out


def _has_report(eid: int) -> bool:
    if not REG.exists():
        return False
    try:
        return bool(json.loads(REG.read_text(encoding="utf-8")).get(f"e{eid}"))
    except (ValueError, OSError):
        return False


def describe(eid: int) -> dict:
    """给前端展示：这个 eid 现在能不能出、出过没有、热不热。

    注意：draw 期间（v4 写库 + attach_lists）本库会被独占，只读连接也可能
    `database is locked`。这里**绝不因为读不到库就返回错误** ——
    否则「生成中」这一最需要轮询的时刻反而 500，前端只能干等。
    读不到就用队列/内存状态兜一个最小响应回去，下一轮再取。
    """
    import sqlite3
    import event_hot as hot
    job = _job(eid) or _queue_job(eid)
    ev = None
    try:
        # 不要用 ?mode=ro：WAL 库在只读连接下需要能访问 -shm，某些写者持有
        # exclusive 时会直接报 locked，而且 URI 上的 timeout 不生效。
        # 这里用普通连接 + busy_timeout，只做 SELECT，不写。
        conn = sqlite3.connect(str(ROOT / "data" / "sentiment.db"), timeout=3.0)
        conn.execute("PRAGMA busy_timeout=3000")
        conn.row_factory = sqlite3.Row
        try:
            r = conn.execute(
                """SELECT id, name, name_latest, posts_total, heat_total, heat_peak, risk,
                          sentiment, first_day, last_day, status, scope
                     FROM events WHERE id=?""", (eid,)).fetchone()
            ev = dict(r) if r else None
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        # 锁等待超时：库此刻正被写（v4/采集批/事件归组），本轮降级返回
        if "locked" not in str(exc).lower():
            raise
        return {"ok": True, "eid": eid, "name": "", "posts": 0, "heat_total": 0,
                "risk": "", "sentiment": "", "first_day": "", "last_day": "",
                "status": "", "scope": None, "level": job.get("level") or "",
                "why": job.get("why") or "", "has_report": _has_report(eid),
                "report_at": "", "report_posts": 0, "job": job,
                "busy": True,
                "note": "库正被占用（生成中/采集批），状态稍后再刷新"}
    if not ev:
        return {"ok": False, "msg": f"事件 {eid} 不存在"}
    lv = hot.level(ev["posts_total"], ev["heat_total"], ev["risk"])
    card = {}
    if REG.exists():
        try:
            card = json.loads(REG.read_text(encoding="utf-8")).get(f"e{eid}") or {}
        except (ValueError, OSError):
            pass
    return {
        "ok": True,
        "eid": eid,
        "name": ev["name"] or ev["name_latest"],
        "posts": int(ev["posts_total"] or 0),
        "heat_total": int(ev["heat_total"] or 0),
        "risk": ev["risk"], "sentiment": ev["sentiment"],
        "first_day": ev["first_day"], "last_day": ev["last_day"],
        "status": ev["status"], "scope": ev["scope"],
        "level": lv,
        "why": ("高风险·低热度" if lv == hot.MUST
                else hot.reason(ev["posts_total"], ev["heat_total"])),
        "has_report": bool(card),
        "report_at": card.get("updated") or "",
        "report_posts": int(card.get("posts") or 0),
        "job": (_job(eid) or _queue_job(eid)),
    }


def selftest() -> dict:
    """诊断用：在服务进程内实测子进程能不能起来。GET /api/profile/selftest

    2026-12-16：rc=5 的成因一直没定论（Windows error 5 = ACCESS_DENIED），
    所以这里把可能的几种目标都试一遍，用来隔离「是不是 venv launcher 的问题」：
      sys_exec   —— 服务自己的解释器（uv base python）
      venv_py    —— .venv 的 python.exe（venv redirector，会再拉起 base python）
      cmd_echo   —— 非 python 的原生程序
    三个全 rc=5 才是真的「进程创建被限制」。
    """
    import platform
    out = {"py": PY, "py_exists": os.path.exists(PY), "cwd": str(PROFILE_DIR),
           "os": platform.platform(), "cwd_exists": PROFILE_DIR.exists(),
           "sys_executable": sys.executable}
    tests = [
        ("sys_exec", [sys.executable, "-c", "print('hello')"]),
        ("venv_py", [PY, "-c", "print('hello')"]),
        ("cmd_echo", ["C:\\Windows\\System32\\cmd.exe", "/c", "echo hi"]),
    ]
    for name, cmd in tests:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                               encoding="utf-8", errors="replace",
                               stdin=subprocess.DEVNULL)
            out[name] = {"rc": r.returncode, "out": (r.stdout or "")[:200],
                         "err": (r.stderr or "")[:300]}
        except Exception as exc:  # noqa: BLE001
            out[name] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


_PAGES = ("scripts/build_report_meta.py", "event-profile/build_view.py",
          "event-profile/build_tracks.py", "event-profile/build_lifecycle.py")


def _run_pages() -> str:
    """报告落盘后重建分层清单与三个页面，返回告警串（空串=全成功）。

    页面重建失败**不算生成失败**——报告本身是好的，页面下次出批也会重刷。

    一律用 runpy 以 `__main__` 跑，**不能** import 后调 main()：
      - 三个 build_*.py 是顶层执行脚本，没有 main()；
      - build_report_meta.py 的 main() 会 argparse.parse_args()，
        而服务进程的 sys.argv 是 gov_server 的参数 → 直接 exit=2。
    用 runpy 等于「在同一进程里执行一条命令行」，argv 用临时替换清空。
    """
    import runpy
    warn = []
    argv_bak = sys.argv
    try:
        for script in _PAGES:
            p = ROOT / script
            sys.argv = [script]          # 空参数：既有脚本的默认行为
            try:
                runpy.run_path(str(p), run_name="__main__")
            except SystemExit as exc:    # 脚本里 raise SystemExit(main()) 正常结束
                if exc.code not in (0, None):
                    warn.append(f"{script}(exit={exc.code})")
            except Exception:            # noqa: BLE001
                warn.append(f"{script}(异常)")
                _log("[page] " + script + "\n" + traceback.format_exc()[-2000:])
    finally:
        sys.argv = argv_bak
    return "；".join(warn)


def _log(s: str) -> None:
    try:
        with open(ROOT / "logs" / "profile_run.log", "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S}\n{s}")
    except OSError:
        pass


def _run_inproc(eid: int) -> tuple[bool, str]:
    """在服务进程内跑 v4（首选路径）。返回 (成功, 消息)。"""
    import event_profile_v4 as v4
    prof = v4.run_eid(eid)
    if not prof:
        return False, "台账里没有这个事件（或成员帖为空），无法生成"
    ev = prof.get("event") or {}
    return True, ("画像已生成：%s（内容 %s / 评论 %s）"
                  % (ev.get("name") or f"eid={eid}", ev.get("posts"),
                     ev.get("comments")))


def _run_queue(eid: int) -> None:
    """兜底：入队，由 scripts/profile_worker.py 消费。"""
    pq.enqueue(eid, by="gov")


def _run(eid: int) -> None:
    """后台线程主体：先试进程内，失败退回队列。"""
    _set(eid, state="running", msg="正在生成画像…", mode="inproc",
         started=datetime.now().strftime("%H:%M:%S"), ended="")
    try:
        ok, msg = _run_inproc(eid)
    except Exception:                  # noqa: BLE001
        tb = traceback.format_exc()
        _log(f"eid={eid} 进程内失败\n{tb}")
        # 进程内失败（多半是服务所在解释器缺依赖）→ 退回队列，让 venv 里的 worker 跑
        try:
            _run_queue(eid)
        except Exception as exc:       # noqa: BLE001
            _set(eid, state="failed", msg=f"生成失败：{type(exc).__name__}: {exc}",
                 ended=datetime.now().strftime("%H:%M:%S"))
            return
        _set(eid, state="queued", mode="queue",
             msg="进程内生成失败，已转队列，等执行器消费",
             ended=datetime.now().strftime("%H:%M:%S"))
        return

    if not ok:
        _set(eid, state="failed", msg=msg, ended=datetime.now().strftime("%H:%M:%S"))
        return

    warn = _run_pages()
    d = describe(eid)
    _set(eid, state="done",
         msg=msg + (f"（页面重建告警：{warn}）" if warn else ""),
         level=d.get("level"), why=d.get("why"),
         ended=datetime.now().strftime("%H:%M:%S"))


def start(eid: int) -> dict:
    """发起生成：起后台线程，进程内跑 v4。已在跑就直接返回 running（防手抖双击）。"""
    with _lock:
        j = _JOBS.get(eid) or {}
        if j.get("state") == "running":
            return {"ok": True, "state": "running", "msg": "正在生成中，不用重复点", "eid": eid}
    info = describe(eid)
    if not info.get("ok"):
        return {"ok": False, "msg": info.get("msg") or "事件不存在"}
    if info.get("scope") == 0:
        return {"ok": False,
                "msg": "这是外地事件（属地判定 scope=0），太原系统不出它的画像"}

    threading.Thread(target=_run, args=(eid,), daemon=True).start()
    return {"ok": True, "state": "running", "msg": "开始生成，约十几秒", "eid": eid,
            "level": info.get("level"), "why": info.get("why")}


def status(eid: int) -> dict:
    """前端轮询：内存状态优先（进程内跑），队列状态兜底，报告是否已产出一并带回。

    state 取值：
      idle     —— 从没点过，也没有报告
      done     —— 有报告（没点过也算 done，因为能看到成品）
      running  —— 正在生成
      queued   —— 已入队，等外部执行器（进程内失败时的兜底路径）
      failed   —— 上次失败（前端提示可重试）
    """
    info = describe(eid)
    if not info.get("ok"):
        return info
    j = info.get("job") or {}
    st = j.get("state") or ""
    if st in ("running", "queued", "failed"):
        info["state"] = st
    elif info.get("has_report"):
        info["state"] = "done"
    else:
        info["state"] = "idle"
    info["msg"] = j.get("msg") or ""
    info["mode"] = j.get("mode") or ""
    if info["state"] == "queued" and not pq.worker_alive():
        info["note"] = ("执行器当前不在线：队列会在下一次采集批（或手动跑 "
                        "scripts/profile_worker.py）时被消费")
    return info