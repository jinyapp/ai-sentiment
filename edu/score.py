"""多维评分：只做「可解释的代理指标」，不产出学校质量排名。

义务教育阶段不存在官方排名（政策明令禁止），所以这里给出的是
「按家庭约束加权后的适配度」，权重可改、口径可见，且每项都能点回原始依据。
"""
from __future__ import annotations

import json
import re

from . import config, db

# 场景权重：同一批指标，不同家庭看重的东西不一样
SCENARIOS = {
    "稳妥优先": {"certainty": 0.50, "options": 0.20, "reputation": 0.20, "specificity": 0.10},
    "口碑优先": {"certainty": 0.20, "options": 0.10, "reputation": 0.60, "specificity": 0.10},
    "操作优先": {"certainty": 0.30, "options": 0.15, "reputation": 0.15, "specificity": 0.40},
}

CERTAINTY = {"九年一贯直升": 92, "对口直升": 80, "单校划片": 78, "多校划片": 60}


def _feeder_of(conn, eid: int):
    row = conn.execute(
        "SELECT value, quote, confidence FROM claim WHERE entity_id=? AND field='feeder'"
        " LIMIT 1", (eid,)).fetchone()
    extra = conn.execute(
        "SELECT value FROM claim WHERE entity_id=? AND field='feeder_extra' LIMIT 1",
        (eid,)).fetchone()
    return row, extra


def _certainty(conn, eid: int) -> tuple[float, str, int]:
    """返回 (0-100, 依据文本, 可选初中数)。"""
    row, extra = _feeder_of(conn, eid)
    value = (row["value"] if row else "") or ""
    options = 1
    m = re.search(r"(\d+)\s*所初中", value)
    if m:
        options = int(m.group(1))
    elif "单校划片" in value:
        options = 7  # 街道乡镇小学对口的是小店区四中~十中这 7 所之一，具体按街道
    for k, v in CERTAINTY.items():
        if value.startswith(k) or (k in value and "按母校区" not in value):
            return float(v), value, max(1, options)
    if "按母校区执行" in value:
        return 70.0, value, 1
    if extra:
        return 65.0, "对口/统筹：" + extra["value"], 1
    return 25.0, value or "未解析", 1


def _specificity(desc: str) -> float:
    """学区描述的「可操作性」：能点到具体小区/村，比只写东南西北边界更好用。"""
    if not desc:
        return 0.0
    hits = len(re.findall(r"[^、，；\s]{2,10}(小区|社区|村|宿舍|厂|局)", desc))
    return min(100.0, 20 + hits * 7 + min(len(desc), 240) / 20)


def _reputation(conn, eid: int) -> tuple[float | None, int]:
    rows = list(conn.execute(
        "SELECT polarity, strength FROM opinion WHERE entity_id=?", (eid,)))
    if not rows:
        return None, 0
    score = 0.0
    for r in rows:
        s = r["strength"] or 1
        score += {"pos": 1, "neg": -1, "neu": 0}.get(r["polarity"], 0) * s
    avg = score / max(1, sum((r["strength"] or 1) for r in rows))
    # 小样本向中性收缩，避免 1 条好评就满分
    n = len(rows)
    raw = 50 + avg * 50
    return 50 + (raw - 50) * (n / (n + 3)), n


def compute(conn, verbose: bool = True) -> int:
    schools = list(conn.execute(
        "SELECT id, name, nature, stage FROM entity WHERE etype='school' AND stage='小学'"))
    n = 0
    for s in schools:
        cert, basis, options = _certainty(conn, s["id"])
        xq = conn.execute("SELECT value FROM claim WHERE entity_id=? AND field='xuequ'"
                          " LIMIT 1", (s["id"],)).fetchone()
        spec = _specificity(xq["value"] if xq else "")
        rep, sample = _reputation(conn, s["id"])
        dims = {
            "去向确定性": round(cert, 1),
            "选择面": round(min(100.0, 30 + options * 5), 1),
            "学区可操作性": round(spec, 1),
            "口碑": None if rep is None else round(rep, 1),
        }
        scen = {}
        for name, w in SCENARIOS.items():
            total, weight = 0.0, 0.0
            for k, key in (("去向确定性", "certainty"), ("选择面", "options"),
                           ("学区可操作性", "specificity"), ("口碑", "reputation")):
                v = dims[k]
                if v is None:
                    continue  # 缺数据的维度不参与加权，避免用 0 分污名化
                total += v * w[key]
                weight += w[key]
            scen[name] = round(total / weight, 1) if weight else 0.0
        main = scen["稳妥优先"]
        grade = "A" if main >= 80 else "B" if main >= 68 else "C" if main >= 55 else "D"
        note = f"依据：{basis[:60]}；口碑样本 {sample} 条"
        conn.execute(
            "INSERT OR REPLACE INTO school_score(entity_id,as_of,dims,total,grade,sample,note)"
            " VALUES(?,?,?,?,?,?,?)",
            (s["id"], config.POLICY_AS_OF,
             json.dumps({"dims": dims, "scenarios": scen}, ensure_ascii=False),
             main, grade, sample, note))
        n += 1
    conn.commit()
    if verbose:
        cover = conn.execute("SELECT COUNT(*) c FROM school_score WHERE sample>0").fetchone()["c"]
        print(f"[score] 评分 {n} 所，其中有口碑样本 {cover} 所")
    return n
