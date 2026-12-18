# coding=utf-8
"""画像分层元数据（2026-12-16）：给每份报告一个明确的身份与展示位。

为什么单独一步
--------------
画像页要按「热点默认展示 / 非热点折叠」分层，但判断依据（帖数、热度、风险）
存在库里，报告本身只记了生成时的帖数。若渲染时临时算，两个页面各算一遍必然漂移；
若把结果硬写进 HTML，热点一变就得重出整页。故：**算一次、落一份清单、渲染只读清单**。

产物 data/report_meta.json：

    {
      "e560": {"eid": 560, "kind": "event", "name": "...", "posts": 468,
               "heat_total": 754379, "risk": "低", "level": "hot",
               "why": "体量达标（468 帖 ≥ 30）",
               "source": "auto", "generated_at": "...", "report": "reports/e560-v4.json"},
      "男篮": {"eid": null, "kind": "topic", ...}        # 话题画像，无 eid
    }

kind 只有两种，含义不可混：
  event  绑定 eid，事件级，绝大多数；
  topic  无 eid，话题级（跨多条事件），目前只有「男篮」——11-20~12-11 之间
         山西男篮有 5 条独立事件（胜北京/淡厚然归队/胜辽宁/客场胜同曦/三连胜），
         按事件切会得到 5 份 20~86 帖的小报告，丢掉「这个月男篮怎么了」的话题视角。

level 三档（见 event_hot.level）：hot 进主区、must 进副区但标「高风险·低热度」、
cold 进折叠区。

用法：
    python scripts/build_report_meta.py            # 重算并落盘
    python scripts/build_report_meta.py --show     # 只打印，不落盘
    python scripts/build_report_meta.py --sweep    # 顺便清掉已无报告文件的注册表条目
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "pipeline")]

import event_hot as hot  # noqa: E402

PROFILE = ROOT / "event-profile"
REPORTS = PROFILE / "reports"
REG = PROFILE / "events.json"
OUT = ROOT / "data" / "report_meta.json"

# 无 eid 的话题画像白名单：这些报告按设计就不绑事件，不是脏数据。
TOPIC_CASES = {"男篮": "山西男篮月度话题（跨 5 条独立事件）"}


def load_reg() -> dict:
    if not REG.exists():
        return {}
    try:
        return json.loads(REG.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def event_row(conn: sqlite3.Connection, eid: int) -> dict | None:
    r = conn.execute(
        """SELECT id, name, posts_total, heat_total, heat_peak, risk, sentiment,
                  first_day, last_day, status, scope
             FROM events WHERE id = ?""", (eid,)).fetchone()
    return dict(r) if r else None


def collect(conn: sqlite3.Connection) -> tuple[dict, list[str]]:
    reg = load_reg()
    # 话题画像（男篮）历史上是纯文件、从未写入 events.json（它由 build_view.py 的
    # KEYS 直接按文件名读取）。这里补扫一遍白名单，免得它一直落在清单外。
    for case in TOPIC_CASES:
        if case in reg:
            continue
        p = REPORTS / f"{case}.json"
        if not p.exists():
            p_v4 = REPORTS / f"{case}-v4.json"
            p = p_v4 if p_v4.exists() else None
        if p is not None:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                ev = d.get("event") or {}
            except (ValueError, OSError):
                ev = {}
            reg[case] = {"name": ev.get("name") or case, "window": ev.get("window"),
                         "posts": ev.get("posts") or 0, "source": "manual",
                         "updated": "", "params": {}}

    meta: dict[str, dict] = {}
    dropped: list[str] = []

    for case, card in reg.items():
        # 报告文件是否存在：v4 用 <case>-v4.json，旧 schema 用 <case>.json
        f_v4 = REPORTS / f"{case}-v4.json"
        f_old = REPORTS / f"{case}.json"
        path = f_v4 if f_v4.exists() else (f_old if f_old.exists() else None)
        if not path:
            dropped.append(case)
            continue

        eid = card.get("eid")
        kind = "event" if eid else ("topic" if case in TOPIC_CASES else "orphan")
        item = {
            "case": case,
            "eid": int(eid) if eid else None,
            "kind": kind,
            "name": card.get("name") or case,
            "window": card.get("window"),
            "posts": int(card.get("posts") or 0),
            "source": card.get("source") or "manual",
            "generated_at": card.get("updated") or "",
            "report": str(path.relative_to(PROFILE)).replace("\\", "/"),
            "legacy_schema": path is f_old,
        }

        if kind == "event" and eid:
            ev = event_row(conn, int(eid))
            if ev:
                item["posts"] = int(ev["posts_total"] or item["posts"])
                item["heat_total"] = int(ev["heat_total"] or 0)
                item["heat_peak"] = int(ev["heat_peak"] or 0)
                item["risk"] = ev["risk"]
                item["sentiment"] = ev["sentiment"]
                item["scope"] = ev["scope"]
                lv = hot.level(ev["posts_total"], ev["heat_total"], ev["risk"])
                item["level"] = lv
                item["why"] = (f"高风险·低热度（{ev['posts_total']} 帖 / 热度 "
                               f"{ev['heat_total'] or 0}）" if lv == hot.MUST
                               else hot.reason(ev["posts_total"], ev["heat_total"]))
            else:
                # 事件行没了（被合并/删除）：报告保留，标记出来供人工处置
                item["level"] = hot.COLD
                item["why"] = "事件台账中已无此 eid（可能已被合并），报告留档"
                item["stale"] = True
        elif kind == "topic":
            ev_days = item.get("window") or ["", ""]
            item["level"] = hot.HOT      # 话题画像人工挑选，默认展示在主区的「话题」小节
            item["why"] = TOPIC_CASES[case]
        else:
            item["level"] = hot.COLD
            item["why"] = "无 eid 且不在话题白名单：按非事件存档，折叠显示"

        meta[case] = item

    return meta, dropped


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true", help="只打印不落盘")
    ap.add_argument("--sweep", action="store_true", help="清掉已无报告文件的注册表条目")
    a = ap.parse_args()

    conn = sqlite3.connect(f"file:{ROOT/'data'/'sentiment.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    meta, dropped = collect(conn)

    order = {"hot": 0, "must": 1, "cold": 2}
    rows = sorted(meta.values(),
                  key=lambda x: (order.get(x["level"], 3), -int(x.get("heat_total") or 0),
                                 -int(x.get("posts") or 0)))
    print(f"{'case':10} {'kind':6} {'level':5} {'来源':6} {'帖数':>5} {'热度':>9}  依据")
    print("-" * 96)
    for x in rows:
        print(f"{x['case']:10} {x['kind']:6} {x['level']:5} {x['source']:6} "
              f"{x['posts']:>5} {x.get('heat_total', 0):>9}  {x['why'][:38]}")

    n = {k: sum(1 for x in meta.values() if x["level"] == k) for k in order}
    print("-" * 96)
    print(f"共 {len(meta)} 份：主区(热点) {n['hot']} / 副区(必出) {n['must']} / 折叠(冷) {n['cold']}")
    if dropped:
        print(f"报告文件缺失、已从清单剔除 {len(dropped)} 条：{dropped}")

    if a.sweep and dropped:
        reg = load_reg()
        # 话题白名单永不清理：它们的卡片可能是本次补扫进来的，清掉就再也算不出来
        safe = [c for c in dropped if c not in TOPIC_CASES]
        for case in safe:
            reg.pop(case, None)
        if safe:
            REG.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[sweep] 注册表已清 {len(safe)} 条（话题画像跳过）")

    if not a.show:
        payload = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "thresholds": {"MIN_POSTS": hot.MIN_POSTS, "MIN_HEAT": hot.MIN_HEAT,
                           "POSTS_BAR": hot.POSTS_BAR, "HEAT_BAR": hot.HEAT_BAR,
                           "HEAT_MIN_POSTS": hot.HEAT_MIN_POSTS},
            "items": meta,
        }
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[ok] {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
