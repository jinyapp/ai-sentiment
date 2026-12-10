"""日报数据导出：把 report.build_report 的一次计算同时落成 markdown + 页面数据。

为什么这样做（2026-10-22）
--------------------------
页面模板固定（web/index.html，样式与交互只维护一份），每天只覆盖数据文件
`web/data/reports.js`（`window.__REPORTS__ = {...}`）。相比「每天生成一份 HTML」：

  - 样式改一次全历史生效，不用回刷几百个文件；
  - 页面可直接双击打开（file:// 下 fetch JSON 会被 CORS 拦，script 标签不受限）；
  - 自带历史日期切换，旧报告不会因为模板升级而样式割裂；
  - 数据与 markdown 同源（同一次 build_report 计算），不存在两套口径。

用法
----
    python pipeline/export_web.py                    # 导出今天
    python pipeline/export_web.py --date 2026-10-22  # 指定日期
    python pipeline/export_web.py --days 7           # 最近 7 天（已存在的跳过）
    python pipeline/export_web.py --date ... --force # 强制重算（会重新调 LLM）
    python pipeline/export_web.py --prune-days 45    # 只保留最近 45 天

注意：build_report 内部可能触发一次实时事件归组 + 一次研判的 LLM 调用。
批量导出历史日期会慢，且旧日期的事件归组对当下没有价值，因此默认跳过已存在的日期。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline"))

WEB_DATA = ROOT / "web" / "data"
REPORTS_DIR = ROOT / "reports"
DATA_JS = WEB_DATA / "reports.js"
AGG_JS = WEB_DATA / "agg.js"

# 大屏时间筛选窗口（2026-11-16）：d1=当日，d7/d30/d60 跨期聚合。
# 负面/热点事件按 eid（无 eid 退回归一化名）跨期去重——同一事件连续在榜 N 天只算一起。
AGG_WINDOWS: list[tuple[str, int]] = [("d1", 1), ("d7", 7), ("d30", 30), ("d60", 60)]
_RISK_RANK = {"高": 3, "中": 2, "低": 1}


def _ev_key(e: dict) -> str:
    eid = e.get("eid")
    if eid:
        return "eid:" + str(eid)
    return "name:" + re.sub(r"[\s\W]+", "", str(e.get("name") or ""))[:40]


def _build_agg(store: dict) -> dict:
    """多窗口聚合（大屏时间筛选数据源，2026-11-16）。

    从 store["days"] 现算，不存历史——每次出报重算 60 期成本可忽略（纯内存遍历）。
    windows = {d1/d7/d30/d60: {start, end, local_posts, comments, neg_comments,
    events[≤40], hot[≤24], words[≤60]}}。事件跨期去重：帖子数/热度累加、days_seen 计数、
    风险取最高档、名称取最新一期（事件名会随 LLM 重述更新）。
    """
    days = store.get("days", {})
    dates = sorted(days.keys())
    if not dates:
        return {}
    out: dict = {}
    for key, n in AGG_WINDOWS:
        win = dates[-n:]
        local_posts = comments = neg_comments = 0
        ev_map: dict[str, dict] = {}
        hot_map: dict[str, dict] = {}
        words: dict[str, int] = {}
        for d in win:
            p = days[d]
            ov = p.get("overview") or {}
            local_posts += ov.get("local_posts") or 0
            comments += ov.get("comments") or 0
            neg_comments += ov.get("neg_comments") or 0
            for it in (p.get("negative") or {}).get("items") or []:
                k = _ev_key(it)
                e = ev_map.setdefault(k, {
                    "name": it.get("name") or "", "eid": it.get("eid"),
                    "sentiment": it.get("sentiment") or "", "risk": it.get("risk") or "",
                    "owner": it.get("owner") or "", "platforms": it.get("platforms") or "",
                    "first_ts": it.get("first_ts") or "", "first_day": it.get("first_day") or d,
                    "source": it.get("source") or "",
                    "posts": 0, "score": 0, "days": 0, "rr": 0})
                # 评论聚合跨期保留 total 最大的一份（事件累计口径天然单调）
                _ca = it.get("cm_analysis") or {}
                if _ca.get("total") and int(_ca["total"]) > int(
                        (e.get("cm_analysis") or {}).get("total") or 0):
                    e["cm_analysis"] = _ca
                e["posts"] += int(it.get("post_count") or 1)
                e["score"] += int(it.get("score") or 0)
                e["days"] += 1
                e["rr"] = max(e["rr"], _RISK_RANK.get(str(it.get("risk") or ""), 0))
                if it.get("name"):
                    e["name"] = it["name"]            # 最新一期的名称
                if it.get("first_day") and (not e["first_day"] or it["first_day"] < e["first_day"]):
                    e["first_day"] = it["first_day"]
                if it.get("owner") and not e["owner"]:
                    e["owner"] = it["owner"]
            for it in (p.get("hot") or {}).get("items") or []:
                k = _ev_key(it)
                e = hot_map.setdefault(k, {
                    "name": it.get("name") or "", "eid": it.get("eid"),
                    "sentiment": it.get("sentiment") or "", "risk": it.get("risk") or "",
                    "platforms": it.get("platforms") or "", "source": it.get("source") or "",
                    "posts": 0, "score": 0, "days": 0})
                _ca = it.get("cm_analysis") or {}
                if _ca.get("total") and int(_ca["total"]) > int(
                        (e.get("cm_analysis") or {}).get("total") or 0):
                    e["cm_analysis"] = _ca
                e["posts"] += int(it.get("post_count") or 1)
                e["score"] += int(it.get("score") or 0)
                e["days"] += 1
                if it.get("name"):
                    e["name"] = it["name"]
            wc = ((p.get("wordcloud") or {}).get("words") or {}).get("all") or []
            for it in wc:
                w = str(it.get("w") or "")
                if w:
                    words[w] = words.get(w, 0) + int(it.get("n") or 0)
        events = sorted(ev_map.values(),
                        key=lambda e: (-e["rr"], -e["posts"], -e["score"]))[:40]
        for e in events:
            e["risk"] = {3: "高", 2: "中", 1: "低"}.get(e.pop("rr"), e["risk"] or "低")
        hot = sorted(hot_map.values(), key=lambda e: (-e["score"], -e["posts"]))[:24]
        top_words = sorted(words.items(), key=lambda kv: -kv[1])[:60]
        out[key] = {
            "days": len(win), "start": win[0], "end": win[-1],
            "local_posts": local_posts, "comments": comments,
            "neg_comments": neg_comments,
            "events": events, "hot": hot,
            "words": [{"w": w, "n": c} for w, c in top_words],
        }
    return out


def write_agg(store: dict) -> None:
    """聚合多窗口数据 → web/data/agg.js（大屏时间筛选，2026-11-16）。"""
    data = _build_agg(store)
    WEB_DATA.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    AGG_JS.write_text("window.__AGG__ = " + body + ";\n", encoding="utf-8")
DRILL_JS = WEB_DATA / "drill.js"
DRILL_DIR = WEB_DATA / "drill"      # 按期分片目录（2026-11-13 全量化后体积大，点击时才加载）
DRILL_KEEP = 20          # 下钻明细保留近 N 期（体积控制，页面超出部分显式提示未归档）


def _drill_js(drill: dict, day: str) -> str:
    return ("window.__DRILL__ = window.__DRILL__ || {};\n"
            'window.__DRILL__["' + day + '"] = '
            + json.dumps(drill, ensure_ascii=False, separators=(",", ":")) + ";\n")


def write_drill(drill: dict, day: str) -> int:
    """当日下钻 → 分片 web/data/drill/<day>.js；drill.js = 最新期镜像（页面同步加载）。

    2026-11-13 全量化（词/区县/情感桶不再截 4/8 条）后单期可达 2MB+，
    不能 20 期全塞一个同步脚本 → 分片按需加载，drill.js 只镜像最新一期。
    滚动清理超 DRILL_KEEP 期分片。返回现存分片期数。
    """
    if drill and (drill.get("words") or drill.get("geo") or drill.get("posts")):
        DRILL_DIR.mkdir(parents=True, exist_ok=True)
        (DRILL_DIR / f"{day}.js").write_text(_drill_js(drill, day), encoding="utf-8")
    else:
        (DRILL_DIR / f"{day}.js").unlink(missing_ok=True)   # 无明细删旧分片
    keep = {(datetime.now().date() - timedelta(days=i)).isoformat()
            for i in range(DRILL_KEEP + 1)}
    if DRILL_DIR.exists():
        for f in DRILL_DIR.glob("*.js"):
            if f.stem not in keep:
                f.unlink()
    shards = sorted((f.stem for f in DRILL_DIR.glob("*.js")), reverse=True)
    if shards:
        DRILL_JS.write_text((DRILL_DIR / f"{shards[0]}.js").read_text(encoding="utf-8"),
                            encoding="utf-8")
    else:
        DRILL_JS.write_text("window.__DRILL__ = window.__DRILL__ || {};\n", encoding="utf-8")
    return len(shards)


def load_existing() -> dict:
    """读回已有数据（reports.js 是 `window.__REPORTS__ = {...};` 包裹的 JSON）。"""
    if not DATA_JS.exists():
        return {"updated_at": "", "days": {}}
    raw = DATA_JS.read_text(encoding="utf-8")
    m = re.search(r"window\.__REPORTS__\s*=\s*(\{.*\})\s*;?\s*$", raw, re.S)
    if not m:
        print(f"[web] 现有 {DATA_JS.name} 无法解析，将重建（旧数据保留在 .bak）")
        DATA_JS.with_suffix(".js.bak").write_text(raw, encoding="utf-8")
        return {"updated_at": "", "days": {}}
    try:
        d = json.loads(m.group(1))
        d.setdefault("days", {})
        return d
    except json.JSONDecodeError as exc:
        print(f"[web] 现有数据 JSON 损坏（{exc}），将重建")
        DATA_JS.with_suffix(".js.bak").write_text(raw, encoding="utf-8")
        return {"updated_at": "", "days": {}}


BRIEF_RE = re.compile(r"_?(\d{4}-\d{2}-\d{2})[-_](.+?批次)")   # 2026-10-22-18点批次-简报.md


def collect_briefs(days: dict) -> int:
    """把 reports/*批次-简报.md 归到对应日期，供页面的「批次简报」视图读取。

    简报是运行过程产物（每次采集一批一份），日报是成品。二者放同一日期下，
    页面用视图切换，不用记两套路径。返回收集到的文件数。
    """
    if not REPORTS_DIR.exists():
        return 0
    n = 0
    for f in sorted(REPORTS_DIR.glob("*批次-简报.md")):
        m = BRIEF_RE.search(f.stem)
        if not m:
            continue
        day, label = m.group(1), m.group(2)
        entry = days.setdefault(day, {"date": day, "briefs": []})
        entry.setdefault("briefs", [])
        # 同名标签以文件为准刷新（重新采集会覆盖同名简报）
        entry["briefs"] = [b for b in entry["briefs"] if b.get("label") != label]
        entry["briefs"].append({
            "label": label,
            "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%m-%d %H:%M"),
            "md": f.read_text(encoding="utf-8"),
        })
        n += 1
    for entry in days.values():
        if entry.get("briefs"):
            entry["briefs"].sort(key=lambda b: b["mtime"], reverse=True)
    return n


def export_one(conn, day: str, write_md: bool = False) -> dict:
    import report

    # 历史日期用当天 23:59:59 作窗口终点——否则「10-20 的日报」会一直统计到今天，
    # 历史各期内容互相包含、趋势图也失真。当天仍用当前时刻（晚报场景）。
    today = datetime.now().date().isoformat()
    now = None if day >= today else datetime.fromisoformat(day + " 23:59:59")
    payload: dict = {}
    md = report.build_report(conn, day, now=now, payload_out=payload)
    if now is not None:
        # 回溯导出：窗口终点是当天 23:59，但「生成时间」应显示真实导出时刻，别让人误读
        payload["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        payload["backfilled"] = True
    if write_md:
        REPORTS_DIR.mkdir(exist_ok=True)
        out = REPORTS_DIR / f"{day}-舆情快报.md"
        out.write_text(md, encoding="utf-8")
        print(f"[web] markdown → {out.relative_to(ROOT)}")
    return payload


def write_files(store: dict) -> Path:
    """同时写 .js（file:// 双击可用）与 .json（http 部署 / 其他消费方）。"""
    WEB_DATA.mkdir(parents=True, exist_ok=True)
    store["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store["days"] = dict(sorted(store["days"].items(), reverse=True))
    body = json.dumps(store, ensure_ascii=False, separators=(",", ":"))
    DATA_JS.write_text("window.__REPORTS__ = " + body + ";\n", encoding="utf-8")
    (WEB_DATA / "reports.json").write_text(body, encoding="utf-8")
    return DATA_JS


def save_day(payload: dict, prune_days: int = 0) -> dict:
    """把一天的 payload 合并进数据文件并落盘（report.py 生成晚报后直接调用）。

    保留该日期已收集的批次简报；顺带重扫 reports/ 让新简报即时可见。
    """
    store = load_existing()
    days = store["days"]
    day = payload["date"]
    # 同 main：drill 不落进 reports.js，只写分片（2026-12-10）
    drill = payload.pop("drill", None)
    briefs = days.get(day, {}).get("briefs")
    days[day] = payload
    if briefs:
        days[day]["briefs"] = briefs
    collect_briefs(days)
    if prune_days:
        keep = {(datetime.now().date() - timedelta(days=i)).isoformat()
                for i in range(prune_days)}
        keep |= {d for d, v in days.items() if not v.get("negative")}   # 简报不受日报窗口限制
        for d in [d for d in days if d not in keep]:
            days.pop(d, None)
    write_files(store)
    try:
        write_agg(store)
    except Exception as exc:  # noqa: BLE001 —— 聚合失败不影响主数据
        print(f"[web] 大屏时间筛选聚合更新失败: {type(exc).__name__}: {exc}")
    try:
        n_drill = write_drill(drill, day)
        print(f"[web] 下钻明细已更新：web/data/drill.js（{n_drill} 期）")
    except Exception as exc:  # noqa: BLE001 —— 下钻失败不影响日报数据
        print(f"[web] 下钻明细更新失败（页面点击将提示未归档）: {type(exc).__name__}: {exc}")
    return store


def main() -> int:
    ap = argparse.ArgumentParser(description="导出国情日报的页面数据（web/data/reports.js）")
    ap.add_argument("--date", action="append", default=None,
                    help="日期 YYYY-MM-DD，可多次或逗号分隔；默认今天")
    ap.add_argument("--days", type=int, default=0, help="导出最近 N 天（跳过已存在的）")
    ap.add_argument("--force", action="store_true", help="已存在的日期也重算（会调 LLM）")
    ap.add_argument("--write-md", action="store_true", help="同时写 reports/*.md")
    ap.add_argument("--briefs-only", action="store_true",
                    help="只收集批次简报（不重算日报，不调 LLM）")
    ap.add_argument("--prune-days", type=int, default=0, help="只保留最近 N 天数据")
    args = ap.parse_args()

    from db import get_db

    dates: list[str] = []
    if args.days:
        today = datetime.now().date()
        dates += [(today - timedelta(days=i)).isoformat() for i in range(args.days)]
    if args.date:
        for chunk in args.date:
            dates += [d.strip() for d in chunk.split(",") if d.strip()]
    if not dates and not args.briefs_only:
        dates = [datetime.now().date().isoformat()]
    dates = sorted(set(dates), reverse=True)

    store = load_existing()
    days = store["days"]
    conn = get_db()
    added = skipped = failed = 0
    for day in dates:
        # 只有真正导出过日报（有 negative 段）才跳过；仅收集了批次简报的日期仍需算日报
        if day in days and days[day].get("negative") and not args.force:
            skipped += 1
            continue
        try:
            payload = export_one(conn, day, write_md=args.write_md)
            # 下钻明细只走 drill/<day>.js + drill.js，不留在 reports.js 里（2026-12-10）：
            # 一份明细 ~900KB，104 期全塞进去 = 94MB，页面首屏直接卡死。
            # 页面读的是 window.__DRILL__（分片按需注入），从不读 days[].drill。
            drill = payload.pop("drill", None)
            # 保留该日期已收集的批次简报，不被日报覆盖
            entry = days.setdefault(day, {})
            briefs = entry.get("briefs")
            entry.clear()
            entry.update(payload)
            if briefs:
                entry["briefs"] = briefs
            write_drill(drill, day)   # 下钻明细单文件滚动（失败不阻断导出）
            write_agg(store)                          # 大屏时间筛选聚合（失败不阻断导出）
            added += 1
            # 2026-12-08：老日期/无热搜的日子 payload 里没有 hotboard 段，
            # 原来直接取 ['hotboard']['total'] 会在导出的最后一行抛 KeyError，
            # 数据已写入却把当天算成「失败」，补跑历史日时全是假失败。
            _hb = (days[day].get("hotboard") or {}).get("total", 0)
            print(f"[web] {day} 导出完成：负面 {days[day]['negative']['count']} · "
                  f"热点 {days[day]['hot']['count']} · 热搜 {_hb}")
        except Exception as exc:  # noqa: BLE001 —— 单日失败不影响其余日期
            failed += 1
            print(f"[web] {day} 导出失败：{type(exc).__name__}: {exc}")
    conn.close()

    n_briefs = collect_briefs(days)
    print(f"[web] 批次简报 {n_briefs} 份已归入对应日期")

    if args.prune_days:
        keep = {(datetime.now().date() - timedelta(days=i)).isoformat()
                for i in range(args.prune_days)}
        # 保留窗口内 + 任何仍在窗口外但被显式指定的日期
        keep |= set(dates)
        dropped = [d for d in days if d not in keep]
        for d in dropped:
            days.pop(d, None)
        if dropped:
            print(f"[web] 清理超出 {args.prune_days} 天的旧数据 {len(dropped)} 天")

    store["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store["days"] = dict(sorted(days.items(), reverse=True))
    WEB_DATA.mkdir(parents=True, exist_ok=True)
    body = json.dumps(store, ensure_ascii=False, separators=(",", ":"))
    # 同时写 .js（file:// 双击可用）与 .json（http 部署 / 其他消费方）
    DATA_JS.write_text("window.__REPORTS__ = " + body + ";\n", encoding="utf-8")
    (WEB_DATA / "reports.json").write_text(body, encoding="utf-8")
    size_kb = DATA_JS.stat().st_size / 1024
    print(f"[web] 写入 {DATA_JS.relative_to(ROOT)}（{len(store['days'])} 天 / {size_kb:.0f} KB）"
          f" 新增 {added} · 跳过 {skipped} · 失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
