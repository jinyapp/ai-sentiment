"""控制台的数据接口（2026-12-09）：流量与出口、采集运行、词表看板。

为什么单独成模块：gov_server.py 只管事件治理的读写，这三块是只读聚合，逻辑不重叠；
放在一起会让那 380 行变成一个什么都干的文件。

数据来源（都是现成文件/库，不新增写路径）：
  流量   logs/phone_quota.json（月用量·按天）、logs/traffic_stages.jsonl（阶段总量）、
         logs/egress_chunks.jsonl（分片台账）、logs/netbind_stats.json（域名）、
         logs/netbind.pid（代理存活）、config/egress.yaml + logs/ip_guard.json（槽位状态）
  采集   sentiment.db 的 job_runs（批次成败）、posts（平台产量）、comment_crawl_log（评论止损原因）
  词表   config/word_sources.yaml（真源）+ posts.keyword 近 30 天命中数
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "logs"
DB = ROOT / "data" / "sentiment.db"
STAGE_LOG = LOGS / "traffic_stages.jsonl"
PHONE_STATE = LOGS / "phone_quota.json"
NET_STATS = LOGS / "netbind_stats.json"
NET_PID = LOGS / "netbind.pid"


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _db():
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


# ───────────────────────── 流量与出口 ─────────────────────────

def _proxy_state() -> dict:
    """代理是否在跑：直接连端口（不用 os.kill(pid,0)——Windows 上那是 TerminateProcess）。"""
    import socket

    try:
        pid = int((NET_PID.read_text(encoding="ascii").strip() or "0") or 0) or None
    except (OSError, ValueError):
        pid = None
    port = 7891
    try:
        import yaml

        cfg = yaml.safe_load((ROOT / "config" / "network.yaml").read_text(encoding="utf-8")) or {}
        port = int(cfg.get("port") or 7891)
    except Exception:  # noqa: BLE001
        pass
    alive = False
    try:
        with socket.create_connection(("127.0.0.1", port), 0.8):
            alive = True
    except OSError:
        alive = False
    return {"pid": pid, "alive": alive, "port": port,
            "url": f"http://127.0.0.1:{port}"}


def _stages_today() -> list[dict]:
    """今日各阶段流量（traffic_stages.jsonl 一行一次打点）。"""
    today = _today()
    agg: dict[str, dict] = {}
    if not STAGE_LOG.exists():
        return []
    for line in STAGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        if today not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not str(r.get("ts") or "").startswith(today):
            continue
        key = str(r.get("stage") or "未命名")
        a = agg.setdefault(key, {"stage": key, "runs": 0, "mb": 0.0, "minutes": 0.0})
        a["runs"] += 1
        a["mb"] += float(r.get("total_mb") or 0)
        a["minutes"] += float(r.get("sec") or 0) / 60
    rows = sorted(agg.values(), key=lambda x: -x["mb"])
    for r in rows:
        r["mb"] = round(r["mb"], 1)
        r["minutes"] = round(r["minutes"], 1)
    return rows


def _chunks(since_days: int = 7) -> list[dict]:
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import traffic_meter as tm

        return tm.egress_rows(days=since_days, limit=2000)
    except Exception:  # noqa: BLE001
        return []


def _chunk_agg(rows: list[dict]) -> list[dict]:
    """按 平台 × 出口 汇总：次数、手机 MB、失败数（rc≠0 或有风控标记）。"""
    agg: dict[tuple, dict] = {}
    for r in rows:
        k = (str(r.get("platform") or ""), str(r.get("egress") or ""))
        a = agg.setdefault(k, {"platform": k[0], "egress": k[1], "runs": 0,
                               "phone_mb": 0.0, "fail": 0, "markers": {}})
        a["runs"] += 1
        a["phone_mb"] += float(r.get("phone_mb") or 0)
        if (r.get("rc") not in (0, None)) or r.get("marker"):
            a["fail"] += 1
        mk = str(r.get("marker") or "")
        if mk:
            a["markers"][mk] = a["markers"].get(mk, 0) + 1
    out = sorted(agg.values(), key=lambda x: (-x["phone_mb"], -x["runs"]))
    for r in out:
        r["phone_mb"] = round(r["phone_mb"], 1)
    return out


def traffic_payload() -> dict:
    quota = {"month": time.strftime("%Y-%m"), "used_gb": 0.0, "quota_gb": 0.0,
             "exceeded": False, "days": {}}
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import traffic_meter as tm

        quota = tm.phone_usage(save=False)
    except Exception:  # noqa: BLE001
        raw = _read_json(PHONE_STATE, {}) or {}
        used = float(raw.get("used") or 0) / (1024 ** 3)
        quota.update(used_gb=used, days=raw.get("days") or {})

    slots: list[dict] = []
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import ip_guard

        slots = ip_guard.status()
    except Exception:  # noqa: BLE001
        slots = []

    rows = _chunks(7)
    return {
        "quota": quota,
        "proxy": _proxy_state(),
        "domains": _read_json(NET_STATS, {}) or {},
        "stages_today": _stages_today(),
        "chunks_7d": _chunk_agg(rows),
        "chunk_recent": rows[:40],
        "slots": slots,
        "policy": _policy(),
    }


def _policy() -> list[str]:
    """把当前出口策略读成几句人话（页面顶部展示，避免「为什么这条走手机」无处可查）。"""
    out = []
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import ip_guard

        cfg = ip_guard.load_cfg()
        for s in cfg["slots"]:
            kind = ip_guard.slot_kind("", s["id"], cfg)
            who = "/".join(s["platforms"]) or "-"
            stage = (" 仅 " + "/".join(s["stages"])) if s["stages"] else ""
            fb = (f"，主出口被封满 {s['fallback_after_min']} 分钟后启用"
                  if s["fallback_after_min"] else "")
            out.append(f"{s['id']}（{kind}）→ {who}{stage}{fb}")
    except Exception:  # noqa: BLE001
        pass
    return out


# ───────────────────────── 采集运行 ─────────────────────────

def crawl_payload(day: str | None = None) -> dict:
    day = day or _today()
    out = {"day": day, "jobs": [], "posts": [], "comments": [], "alerts": []}
    try:
        conn = _db()
    except sqlite3.Error as exc:
        out["alerts"].append(f"数据库打不开：{exc}")
        return out
    try:
        out["jobs"] = [dict(r) for r in conn.execute(
            "SELECT job, day, attempt, status, reason, rc, started_at, ended_at "
            "FROM job_runs WHERE day=? ORDER BY started_at", (day,))]
        # 平台产量：当日 vs 前一日
        cur = {r["platform"]: r["n"] for r in conn.execute(
            "SELECT platform, COUNT(*) n FROM posts WHERE date(collected_at)=? GROUP BY platform",
            (day,))}
        prev = {r["platform"]: r["n"] for r in conn.execute(
            "SELECT platform, COUNT(*) n FROM posts WHERE date(collected_at)=date(?, '-1 day') "
            "GROUP BY platform", (day,))}
        for p in sorted(set(cur) | set(prev)):
            out["posts"].append({"platform": p, "n": cur.get(p, 0),
                                 "prev": prev.get(p, 0)})
        # 评论：comment_crawl_log.day 是「被抓的那一天」，抓取动作常发生在次日凌晨，
        # 所以按 crawled_at 过滤，等于「这一天干活抓的评论」。
        out["comments"] = [dict(r) for r in conn.execute(
            "SELECT platform, COUNT(*) posts, SUM(expected) expected, SUM(fetched) fetched, "
            "SUM(CASE WHEN stop_reason='breaker' THEN 1 ELSE 0 END) breaker "
            "FROM comment_crawl_log WHERE date(crawled_at)=? GROUP BY platform ORDER BY posts DESC",
            (day,))]
        out["comment_reasons"] = [dict(r) for r in conn.execute(
            "SELECT platform, IFNULL(stop_reason,'') reason, COUNT(*) n "
            "FROM comment_crawl_log WHERE date(crawled_at)=? GROUP BY platform, reason "
            "ORDER BY n DESC", (day,))]
    finally:
        conn.close()

    rows = [r for r in _chunks(2) if str(r.get("ts") or "").startswith(day)]
    out["egress"] = _chunk_agg(rows)
    # 失败与风控（今日分片台账里 rc≠0 或带 marker 的）
    bad = [r for r in rows if (r.get("rc") not in (0, None)) or r.get("marker")]
    out["failures"] = bad[:30]
    mks: dict[str, int] = {}
    for r in bad:
        k = f"{r.get('platform')} · {r.get('marker') or ('rc=' + str(r.get('rc')))}"
        mks[k] = mks.get(k, 0) + 1
    out["alerts"] += [f"{k} × {v}" for k, v in sorted(mks.items(), key=lambda kv: -kv[1])]
    # 静默失败提示：job 说 done，当日产量却是 0。hot_only 平台（如 tt 只取热榜）
    # 本来就不做关键词搜索，产量 0 属正常，不能报成失败。
    hot_only: set[str] = set()
    try:
        import sys

        sys.path[:0] = [str(ROOT / "pipeline")]
        import platform_switch as ps

        for p in ("wb", "xhs", "dy", "tt"):
            try:
                if ps.is_hot_only(p):
                    hot_only.add(p)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        hot_only = {"tt"}
    out["hot_only"] = sorted(hot_only)
    done0 = [p["platform"] for p in out["posts"]
             if p["n"] == 0 and p["prev"] > 0 and p["platform"] not in hot_only]
    if done0:
        out["alerts"].append("产量归零（可能静默失败）：" + "、".join(done0))
    return out


# ───────────────────────── 词表看板 ─────────────────────────

def _word_sources() -> dict:
    try:
        import yaml

        return yaml.safe_load((ROOT / "config" / "word_sources.yaml").read_text(
            encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return {}


def _kw_hits(days: int = 30) -> dict[str, int]:
    """近 N 天各搜索词实际产出帖数（posts.keyword 是采集时的搜索词）。"""
    try:
        conn = _db()
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute(
            "SELECT IFNULL(keyword,'') k, COUNT(*) n FROM posts "
            "WHERE collected_at >= date('now', ?) GROUP BY k", (f"-{days} day",)).fetchall()
        return {(r["k"] or "").strip().lower(): r["n"] for r in rows}
    finally:
        conn.close()


def words_payload() -> dict:
    """词表看板：只读结构 + 命中统计 + 「疑似零产出」建议清单。

    只对**搜索词库**（属地兜底词库，抓取层真正拿去搜的词）算命中；scene/neg/hot/
    category 是分类判定词，本来就不当搜索词用，0 命中不说明任何问题。
    """
    src = _word_sources()
    hits = _kw_hits(30)
    libs, suggestions, ranked, search_words = [], [], [], []
    for key, lib in (src.get("wordlibs") or {}).items():
        rows = lib.get("rows") or []
        is_search = key == "shudi" or "属地" in str(lib.get("file") or "")
        words = []
        for r in rows:
            if isinstance(r, list) and len(r) >= 3:
                w = str(r[2]).strip()
                if w:
                    words.append({"word": w, "kind": str(r[1]), "type": str(r[3]),
                                  "std": str(r[4]) if len(r) > 4 else "",
                                  "level": str(r[6]) if len(r) > 6 else "",
                                  "note": str(r[7]) if len(r) > 7 else ""})
        zero = []
        if is_search:
            for w in words:
                n = hits.get(w["word"].lower(), 0)
                ranked.append({**w, "lib": key, "hits": n})
                if n == 0:
                    zero.append({**w, "lib": key, "hits": 0})
            search_words = words
        libs.append({"key": key, "file": lib.get("file") or "",
                     "rows": len(rows), "words": len(words), "search": is_search,
                     # 非搜索词库不算命中（它们用于分类判定，不是拿来搜的）
                     "hit": (len(words) - len(zero)) if is_search else None,
                     "zero": len(zero) if is_search else None})
        suggestions.extend(zero)

    # 产帖量的口径：posts.keyword 是采集时的搜索词，每个词每天都会被搜一遍，
    # 所以「命中」= 这条词确实带回了帖；真正要看的是**带回多少**。取后 25% 作观察项，
    # 而不是拍一个绝对阈值（不同城市/季节产出量差别很大）。
    ranked.sort(key=lambda w: w["hits"])
    weak_n = max(1, len(ranked) // 4)
    weak = [w for w in ranked[:weak_n] if w["hits"] > 0]
    themes = (src.get("themes") or {})
    topics = (src.get("topics") or {})
    trend = (src.get("trendradar") or {})

    def _items(node) -> int:
        if isinstance(node, dict):
            it = node.get("items")
            if isinstance(it, (list, dict)):
                return len(it)
        return 0

    vocab = src.get("topic_vocab") or {}
    mtimes = {}
    for f in ("word_sources.yaml", "themes.yaml", "topics.yaml"):
        p = ROOT / "config" / f
        try:
            mtimes[f] = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
        except OSError:
            mtimes[f] = ""
    return {
        "meta": src.get("meta") or {},
        "mtimes": mtimes,
        "libs": libs,
        "sections": {
            "themes": _items(themes),
            "topics": _items(topics),
            "topic_vocab": sum(len(v) if isinstance(v, (list, dict)) else 0
                               for v in vocab.values()) if isinstance(vocab, dict) else 0,
            "trendradar": len((trend.get("groups") or {})) if isinstance(trend, dict) else 0,
        },
        "suggestions": suggestions[:400],
        "suggestion_total": len(suggestions),
        "ranked": ranked,
        "weak": weak,
        "weak_total": len(weak),
        "hit_window_days": 30,
        "hint": "口径：posts.keyword 近 30 天产出帖数（每个属地词每天都会被搜到，"
                "所以「0 条」才是真问题，条数少多为「这段时间确实没新闻」或平台召回差）。"
                "判断后改 config/word_sources.yaml，再跑 scripts/sync_word_sources.py apply。",
    }

# ───────────────────────── 公告台账（气象预警） ─────────────────────────

def bulletin_payload(eid: int | None = None) -> dict:
    """公告通道的只读视图。

    数据来自 bulletin_events / bulletin_posts（pipeline/bulletin.py 建的独立表），
    还没有并入 events 台账，所以这里同时标出「这条帖是否已被热点台账收走」，
    方便判断合流时双挂多少。
    """
    conn = _db()
    try:
        evs = [dict(r) for r in conn.execute(
            """SELECT id, name, ev_type, start_day, end_day, types, level,
                      posts_total, heat_total, platforms, areas, status,
                      ev_key, ev_place, event_id
                 FROM bulletin_events ORDER BY start_day DESC""")]
        for e in evs:
            e["in_ledger"] = conn.execute(
                """SELECT COUNT(*) FROM bulletin_posts b
                     JOIN event_posts p ON p.post_id = b.post_id
                    WHERE b.bulletin_id = ?""", (e["id"],)).fetchone()[0]
        out = {
            "items": evs,
            "total_posts": sum(e["posts_total"] for e in evs),
            "days": len({e["start_day"] for e in evs}),
            "note": "规则识别 + 过程建键，不经过模型，不看热度。"
                    "属地只收太原市及所辖县区；省级不含太原、外地、无地名一律不收。",
        }
        if eid:
            ev = conn.execute("SELECT * FROM bulletin_events WHERE id=?", (eid,)).fetchone()
            if not ev:
                return {"error": "not found"}
            out["detail"] = dict(ev)
            out["members"] = [dict(r) for r in conn.execute(
                """SELECT b.post_id, b.day, p.platform, p.published_at, p.keyword,
                          substr(COALESCE(p.content,''), 1, 180) content,
                          (SELECT GROUP_CONCAT(ep.event_id) FROM event_posts ep
                            WHERE ep.post_id = b.post_id) ledger_ids
                     FROM bulletin_posts b JOIN posts p ON p.id = b.post_id
                    WHERE b.bulletin_id = ? ORDER BY p.published_at""", (eid,))]
        return out
    finally:
        conn.close()
