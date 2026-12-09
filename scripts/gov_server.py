"""事件治理台 + 运维控制台（2026-12-09）：本机 127.0.0.1:8787，单人用，不做登录。

为什么单独起一个服务：治理动作（合并、判不同、摘帖、改标题）都要落库并重算事件，
放在只读的 index.html 里做不到。这里也不做权限——只监听本机回环地址，
别人从内网也连不上。

2026-12-09 扩充为「控制台」：同一个端口静态服务 web/ 下的五张页面（大屏、治理、
采集运行、流量与出口、词表看板），避免为只读页再开一个服务/端口。

用法：
    python scripts/gov_server.py            # http://127.0.0.1:8787
    python scripts/gov_server.py --port 8790

接口：
    GET  /                     日报大屏（web/index.html）
    GET  /crawl.html /traffic.html /words.html /console.css /console.js   控制台页面
    GET  /api/queue            最近一次扫描的待审配对（缓存文件 data/gov_queue.json）
    POST /api/scan             重新扫描（后台线程，含模型判定时约 2-4 分钟）
    GET  /api/status           扫描进度
    GET  /api/events?q=        事件列表（按名称/摘要搜）
    GET  /api/event?id=        事件详情：概览、别名、人工覆盖、成员帖
    POST /api/merge            合并 {dup, keeper}
    POST /api/diff             判为两件事 {a, b}
    POST /api/override         人工改判 {id, field, value}，value 为空表示清除
    POST /api/post             摘帖/加帖 {id, post_id, action}
    POST /api/alias            增删别名 {alias, event_id} / {alias, remove:true}
    GET  /api/llm              当前模型端点 + 候选（含存活）
    POST /api/llm              切换 {id: llama|strata|remote|auto, force?}
    GET  /api/traffic          流量与出口（额度/阶段/分片/域名/槽位）
    GET  /api/crawl?day=       采集运行（job_runs/平台产量/评论/失败分片）
    GET  /api/words            词表看板（结构/产帖排行/零产出）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline"), str(ROOT / "scripts")]

import console_api as con  # noqa: E402
import event_alias as ea  # noqa: E402
import event_review as er  # noqa: E402
import llm  # noqa: E402 —— 端点展示与切换（config/llm.yaml）

WEB = ROOT / "web"
QUEUE_FILE = er.QUEUE_JSON   # 与 nightly 共用同一个缓存文件

_lock = threading.Lock()
_state = {"running": False, "msg": "空闲", "at": ""}

_CTYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
           ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
           ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon"}


def _static_file(path: str):
    """把 URL 路径映射到 web/ 下的文件；越界或后缀不在白名单就返回 None。"""
    rel = path.lstrip("/")
    if not rel or ".." in rel.replace("\\", "/").split("/"):
        return None
    f = (WEB / rel).resolve()
    try:
        f.relative_to(WEB.resolve())
    except ValueError:
        return None
    ctype = _CTYPES.get(f.suffix.lower())
    if not ctype or not f.is_file():
        return None
    return f, ctype


# ---------------------------------------------------------------- 业务包装

def _queue_payload() -> dict:
    if not QUEUE_FILE.exists():
        return {"items": [], "at": "", "note": "还没有扫描过，点「重新扫描」"}
    try:
        items = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"items": [], "at": "", "note": "缓存文件损坏，请重新扫描"}
    return {"items": items, "at": QUEUE_FILE.stat().st_mtime.__str__(), "note": ""}


def _scan_job(days: int, use_llm: bool) -> None:
    conn = None
    try:
        conn = er.connect()
        rows = er.scan(conn, days, 60, use_llm=use_llm)
        QUEUE_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        with _lock:
            _state.update(running=False, msg=f"完成，{len(rows)} 对")
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _state.update(running=False, msg=f"失败：{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if conn is not None:
            conn.close()


def _auto_job(days: int) -> None:
    conn = None
    try:
        conn = er.connect()
        done = er.automerge(conn, days, apply=True)
        # 合并完顺手把队列刷新一遍（被并掉的配对自然消失）
        try:
            fresh = er.scan(conn, days, 60, use_llm=True)
            QUEUE_FILE.write_text(json.dumps(fresh, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        except Exception:  # noqa: BLE001  队列刷新失败不影响合并结果
            pass
        with _lock:
            _state.update(running=False, msg=f"自动合并 {len(done)} 对")
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _state.update(running=False, msg=f"失败：{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if conn is not None:
            conn.close()


def _events(q: str, limit: int = 60) -> list[dict]:
    conn = er.connect()
    try:
        if q:
            rows = conn.execute(
                """SELECT id, name, name_latest, first_day, last_day, posts_total,
                          heat_total, sentiment, risk, status, ev_type, ev_key
                     FROM events WHERE name LIKE ? OR IFNULL(summary,'') LIKE ?
                    ORDER BY last_day DESC, heat_total DESC LIMIT ?""",
                (f"%{q}%", f"%{q}%", limit)).fetchall()
        else:
            rows = conn.execute(
                """SELECT id, name, name_latest, first_day, last_day, posts_total,
                          heat_total, sentiment, risk, status, ev_type, ev_key
                     FROM events ORDER BY last_day DESC, heat_total DESC LIMIT ?""",
                (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_KW_SYS = ("feed", "推荐", "同城", "热榜", "热门", "本地", "搜索", "新闻", "日报",
           "晚报", "时报", "网", "台", "融媒")
# 以这些字结尾的多是地名/场所类采集词（滨河西路、晋阳湖、钟楼街），
# 只代表抓取口径，不代表主题，一律不表态
_KW_PLACE = ("路", "街", "巷", "桥", "湖", "河", "山", "园", "区", "县", "镇",
             "村", "站", "城", "门", "寺", "塔", "广场", "公园", "景区", "机场",
             "医院", "大学", "学校", "小区", "社区")


def _kw_offtopic(kw: str, refs: str, content: str = "") -> bool:
    """采集关键词与事件主题、帖子正文都不搭 → 疑似误吸附（2026-12-09）。

    只做提示，不参与归组。起因：#156 里有一条 7.1 万热度的央视帖，按
    「太原食品安全」抓进来，正文是消防日逃生科普，与太原火灾无关，却靠文本
    相似度吸附进了事件。

    判据要两头都不搭才标，避免误伤：关键词剥掉地名后所剩无几（如「太原市」）
    或只是系统级抓取词（「太原本地feed」）时不表态；核心要 ≥3 字且在两处都
    找不到踪迹才提示——只看事件名会把「太原投诉」这类泛类目词全标红。
    """
    kw = re.sub(r"\s+", "", str(kw or ""))
    if not kw:
        return False
    core = kw
    for g in ("太原市", "太原", "山西省", "山西", "并州"):
        core = core.replace(g, "")
    low = core.lower()
    if "taiyuan" in low or "shanxi" in low:  # 英文地名同样是抓取口径
        return False
    if len(core) < 3:
        return False
    if any(s in low for s in _KW_SYS):
        return False
    if core.endswith(_KW_PLACE):
        return False
    grams = [core[i:i + 2] for i in range(len(core) - 1)]
    if any(g in (refs or "") for g in grams):
        return False
    if any(g in (content or "") for g in grams):
        return False
    # 正文与事件名/摘要有一处 4 字以上重合，说明讲的确实是同一件事（只是采集
    # 时挂的类目词不同），不表态。这一条挡掉了「太原校园安全」挂在无薪招聘、
    # 「太原医疗纠纷」挂在火灾救治通报上的噪声。
    body = re.sub(r"\s+", "", str(content or ""))
    for part in re.sub(r"\s+", "", str(refs or ""))[:200].split("|"):
        if len(part) < 4:
            continue
        for i in range(len(part) - 2):
            if part[i:i + 3] in body:
                return False
    return True


def _event_detail(eid: int) -> dict:
    conn = er.connect()
    try:
        row = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if not row:
            raise ValueError("事件不存在")
        ev = dict(row)
        # 地点（2026-12-09）：区县+地标折算，只做展示与人工判断依据；
        # 归组侧的硬约束在 event_lifecycle._accident_conflict()。
        try:
            import event_place as _ep
            # 现算为空时退回库里存的 place（拆帖重算可能把地名线索删掉了）
            ev["place"] = (_ep.label(ev.get("name"), ev.get("summary"), ev.get("keywords"))
                           or ev.get("place") or "")
        except Exception:  # noqa: BLE001
            ev["place"] = ev.get("place") or ""
        posts = [dict(r) for r in conn.execute(
            """SELECT p.id, p.platform, p.published_at, p.liked_count, p.comment_count,
                      p.keyword, p.content, ep.day
                 FROM event_posts ep JOIN posts p ON p.id = ep.post_id
                WHERE ep.event_id=? ORDER BY p.published_at DESC""", (eid,))]
        # 关键词与事件主题、正文两头都不搭的帖打标（只提示，不改归属）
        _ref = "|".join(str(x or "") for x in (
            ev.get("name"), ev.get("name_latest"), ev.get("summary"), ev.get("keywords")))
        for p in posts:
            p["kw_flag"] = 1 if _kw_offtopic(p.get("keyword"), _ref,
                                             str(p.get("content") or "")[:400]) else 0
        ovs = [dict(r) for r in conn.execute(
            "SELECT field, value, note, decided_at FROM event_override WHERE event_id=?",
            (eid,))]
        als = [dict(r) for r in conn.execute(
            "SELECT alias, note, created_at FROM event_alias WHERE event_id=?", (eid,))]
        days = [dict(r) for r in conn.execute(
            """SELECT day, new_posts, cum_posts, day_heat, cum_heat, status
                 FROM event_days WHERE event_id=? ORDER BY day DESC LIMIT 14""", (eid,))]
        return {"event": ev, "posts": posts, "overrides": ovs, "aliases": als, "days": days}
    finally:
        conn.close()


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "SentimentGov/1.0"

    def log_message(self, fmt, *args):  # 安静一点，只留错误
        if str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- 输出
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode(),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}

    # -- 路由
    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        if path == "/":
            # 首页给日报大屏（一打开就是今天的报告）；治理/采集/流量/词表在顶部导航里
            f = WEB / "index.html"
            if not f.exists():
                f = WEB / "gov.html"
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
        if path == "/gov.html":
            f = WEB / "gov.html"
            if not f.exists():
                return self._send(500, b"gov.html missing", "text/plain; charset=utf-8")
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
        # 控制台静态资源（2026-12-09）：/traffic.html、/crawl.html、/words.html、
        # /console.css，以及日报大屏要的 /data/reports.js。只允许 web/ 下的白名单后缀。
        if path != "/" and not path.startswith("/api/"):
            hit = _static_file(path)
            if hit:
                f, ctype = hit
                return self._send(200, f.read_bytes(), ctype)
        try:
            if path == "/api/queue":
                return self._json(_queue_payload())
            if path == "/api/status":
                with _lock:
                    return self._json(dict(_state))
            if path == "/api/events":
                q = (qs.get("q") or [""])[0]
                lim = int((qs.get("limit") or ["60"])[0])
                return self._json({"items": _events(q, lim)})
            if path == "/api/event":
                return self._json(_event_detail(int(qs["id"][0])))
            if path == "/api/alias":
                conn = er.connect()
                try:
                    return self._json({"items": ea.list_all(conn)})
                finally:
                    conn.close()
            if path == "/api/merges":
                conn = er.connect()
                try:
                    return self._json({"items": er.merges(conn, 30)})
                finally:
                    conn.close()
            if path == "/api/llm":
                # 当前端点 + 全部候选（含存活），页面顶部标签与「系统」页共用
                return self._json({"current": llm.current(),
                                   "endpoints": llm.endpoints()})
            if path == "/api/traffic":
                return self._json(con.traffic_payload())
            if path == "/api/crawl":
                return self._json(con.crawl_payload((qs.get("day") or [""])[0] or None))
            if path == "/api/words":
                return self._json(con.words_payload())
            if path == "/api/bulletin":
                eid = (qs.get("id") or [""])[0]
                return self._json(con.bulletin_payload(int(eid) if eid else None))
        except (KeyError, ValueError) as exc:
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 400)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
        return self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/scan":
                with _lock:
                    if _state["running"]:
                        return self._json({"ok": False, "msg": "已在扫描中"})
                    _state.update(running=True, msg="扫描中…", at="")
                threading.Thread(target=_scan_job,
                                 args=(int(body.get("days") or 45),
                                       bool(body.get("llm", True))),
                                 daemon=True).start()
                return self._json({"ok": True, "msg": "已开始"})
            if path == "/api/merge":
                conn = er.connect()
                try:
                    return self._json({"ok": True,
                                       **er.merge(conn, body["dup"], body["keeper"],
                                                  reason="治理台人工合并")})
                finally:
                    conn.close()
            if path == "/api/automerge":
                with _lock:
                    if _state["running"]:
                        return self._json({"ok": False, "msg": "已有任务在跑"})
                    _state.update(running=True, msg="自动合并中…")
                threading.Thread(target=_auto_job,
                                 args=(int(body.get("days") or 30),), daemon=True).start()
                return self._json({"ok": True, "msg": "已开始"})
            if path == "/api/undo":
                conn = er.connect()
                try:
                    return self._json({"ok": True, **er.undo_merge(conn, int(body["id"]))})
                finally:
                    conn.close()
            if path == "/api/redo":
                # 撤销点错了：把这次合并按原记录再合回去（2026-12-09）
                conn = er.connect()
                try:
                    return self._json({"ok": True, **er.redo_merge(conn, int(body["id"]))})
                finally:
                    conn.close()
            if path == "/api/diff":
                conn = er.connect()
                try:
                    ea.decide_pair(conn, int(body["a"]), int(body["b"]), "different")
                    return self._json({"ok": True})
                finally:
                    conn.close()
            if path == "/api/override":
                conn = er.connect()
                try:
                    eid, field = int(body["id"]), str(body["field"])
                    val = body.get("value")
                    if val is None or str(val).strip() == "":
                        return self._json({"ok": True,
                                           "cleared": ea.clear_override(conn, eid, field)})
                    ea.set_override(conn, eid, field, str(val).strip())
                    return self._json({"ok": True})
                finally:
                    conn.close()
            if path == "/api/post":
                conn = er.connect()
                try:
                    act = body.get("action")
                    fn = er.remove_post if act == "remove" else er.add_post
                    return self._json({"ok": True, **fn(conn, body["id"], body["post_id"])})
                finally:
                    conn.close()
            if path == "/api/llm":
                # 切端点：{id: "llama|strata|remote|auto", force?: true}
                # 目标没探活默认拒绝（见 llm.set_endpoint），避免一键把分析链路切空
                return self._json({"ok": True,
                                   "current": llm.set_endpoint(str(body["id"]),
                                                               bool(body.get("force")))})
            if path == "/api/alias":
                conn = er.connect()
                try:
                    if body.get("remove"):
                        return self._json({"ok": True, "n": ea.remove(conn, body["alias"])})
                    return self._json({"ok": True,
                                       "alias": ea.add(conn, body["alias"], int(body["event_id"]))})
                finally:
                    conn.close()
        except (KeyError, ValueError) as exc:
            return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 400)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        return self._json({"error": "not found"}, 404)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"事件治理台：http://{a.host}:{a.port}  （Ctrl+C 停止）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())