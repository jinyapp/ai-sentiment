# -*- coding: utf-8 -*-
"""把 reports/ 下的报告灌进 template.html，产出可交互画像页（分层版）。

2026-12-14：出页时顺手从库里补齐「全量清单」（posts_all / comments_all / comment_posts）。
JSON 本身只留代表帖与代表评论，页面上「看全部」｜「看原帖」都要真数据。

2026-12-16 重大改动：**不再硬编码选题**。
    原来 KEYS = ["迎泽火灾", "初雪-太原", "空气异味-定", "男篮"]，
    这行就是「事件台账 14 条、画像只有 4 件」的全部原因——不是过滤逻辑，
    是压根没有逻辑，只显示这 4 个固定名字。且这 4 件都是关键词选题、无 eid，
    与台账按 eid 的交集为 0。

    现在改为读 data/report_meta.json（scripts/build_report_meta.py 产物）：
      - kind=event  → 绑 eid，走 v4 报告 + schema_map 映射
      - kind=topic  → 无 eid 的话题画像（男篮），走旧 schema
      - level       → hot 进主区 / must 进副区 / cold 进折叠区

    热点判定在 pipeline/event_hot.py，此处只读结论，不重新判断。
"""
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import event_profile as ep  # noqa: E402
import schema_map as sm  # noqa: E402

REP = os.path.join(HERE, "reports")
META = os.path.join(os.path.dirname(HERE), "data", "report_meta.json")


def load_meta() -> dict:
    if not os.path.exists(META):
        print("[warn] 缺 data/report_meta.json，先跑 scripts/build_report_meta.py；"
              "本轮退回「全部报告平铺」")
        return {}
    with open(META, encoding="utf-8") as f:
        return json.load(f)


meta = load_meta()
items = meta.get("items") or {}

if not items:
    # 兜底：清单缺失时扫目录，至少不空页（不判分层，全部当 hotspots）
    print("[warn] 分层清单为空，改为扫 reports/ 目录")
    items = {}
    for fn in os.listdir(REP):
        if fn.endswith("-v4.json"):
            case = fn[:-8]
            items[case] = {"case": case, "kind": "event", "level": "hot",
                           "report": "reports/" + fn, "eid": int(case[1:]) if case[1:].isdigit() else None}
        elif fn.endswith(".json") and not fn.endswith("-v4.json"):
            case = fn[:-5]
            items.setdefault(case, {"case": case, "kind": "topic", "level": "hot",
                                    "report": "reports/" + fn, "eid": None})

conn = sqlite3.connect(ep.DB)
conn.row_factory = sqlite3.Row

data = {}
layers = {}
skipped = []
for case, it in items.items():
    path = os.path.join(HERE, it["report"])
    if not os.path.exists(path):
        skipped.append((case, "报告文件不存在"))
        continue
    try:
        prof = sm.load(case, path, conn, eid=it.get("eid"))
    except Exception as exc:  # noqa: BLE001  单份坏报告不该拖垮整页
        skipped.append((case, f"{type(exc).__name__}: {exc}"))
        continue
    e = prof["event"]
    got = len(prof.get("posts_all") or [])
    if got != e.get("posts"):
        print(f"[warn] {case}: 库里现有 {got} 帖，报告记的是 {e.get('posts')} 帖（窗口数据有变动）")
    data[case] = prof
    layers[case] = {
        "level": it.get("level") or "cold",
        "kind": it.get("kind") or "event",
        "source": it.get("source") or "manual",
        "eid": it.get("eid"),
        "why": it.get("why") or "",
    }
conn.close()

if skipped:
    print("[warn] 跳过 %d 份：" % len(skipped))
    for c, why in skipped:
        print("   ", c, "->", why)

with open(os.path.join(HERE, "template.html"), encoding="utf-8") as f:
    html = f.read()

# 主区在前：hot → must → cold，同档按数据里的帖数降序（ORDER 由模板再按日期排）
_payload = {"data": data, "layers": layers, "meta": meta.get("thresholds") or {}}
html = html.replace("__DATA__", json.dumps(data, ensure_ascii=False))
html = html.replace("__LAYERS__", json.dumps(layers, ensure_ascii=False))
html = html.replace("__THRESH__", json.dumps(meta.get("thresholds") or {}, ensure_ascii=False))

out = os.path.join(HERE, "event-explorer.html")
with open(out, "w", encoding="utf-8") as f:
    f.write(html)

n = {"hot": 0, "must": 0, "cold": 0}
for L in layers.values():
    n[L["level"]] = n.get(L["level"], 0) + 1
print("[ok]", out, len(html), "bytes",
      "| 报告", len(data), f"(主区 {n['hot']} / 副区 {n['must']} / 折叠 {n['cold']})",
      "| posts", sum(len(v.get("posts_all") or []) for v in data.values()),
      "comments", sum(len(v.get("comments_all") or []) for v in data.values()))
