"""P2 抽取层：帖子 -> 维度态度（opinion）。

防幻觉三闸门：
1) 只允许 DIM_WORDS 里的枚举维度，模型自创维度丢弃；
2) quote 必须是原文子串，否则整条丢弃（宁缺勿造）；
3) school 必须能对回该帖已命中的实体，否则丢弃。
"""
from __future__ import annotations

from . import db, llm_lite
from .social import DIM_WORDS

SYSTEM = (
    "你是教育口碑标注员。给定一条网友发言和它提到的学校，抽取家长对该校的具体评价。"
    "只输出 JSON 数组，不要解释。字段：school（学校名，必须与给定校名完全一致）、"
    "dim（只能是 师资/作业量/伙食/管理/硬件/生源/升学 之一）、"
    "polarity（pos/neg/neu）、strength（1-3 整数，3 表示语气强烈）、"
    "quote（从原文逐字摘录的最短证据片段，不超过 40 字）。"
    "没有明确评价就返回 []。不要根据常识补充原文没有的信息。"
)


def _norm_school(name: str) -> str:
    return name.replace(" ", "").replace("太原市", "").replace("小店区", "")


def extract(conn, limit: int | None = None, verbose: bool = True) -> dict:
    if not llm_lite.available():
        print("[opinion] 本地 LLM 不可用，跳过口碑抽取（后续可单独重跑）")
        return {"posts": 0, "opinions": 0, "rejected": 0}

    rows = list(conn.execute(
        "SELECT p.id, p.text, p.platform, p.url, e.name AS school, e.id AS eid"
        " FROM social_post p JOIN social_hit h ON h.post_id=p.id"
        " JOIN entity e ON e.id=h.entity_id"
        " WHERE p.id NOT IN (SELECT DISTINCT post_id FROM opinion)"
        + (" LIMIT ?" if limit else ""),
        ((limit,) if limit else ())))

    stats = {"posts": 0, "opinions": 0, "rejected": 0}
    for r in rows:
        dump = [{"school": r["school"], "text": r["text"][:1200]}]
        out = llm_lite.chat_json([
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"待标注：{dump}"},
        ])
        stats["posts"] += 1
        if not isinstance(out, list):
            stats["rejected"] += 1
            continue
        for item in out:
            if not isinstance(item, dict):
                stats["rejected"] += 1
                continue
            dim = str(item.get("dim", "")).strip()
            quote = str(item.get("quote", "")).strip()
            polar = str(item.get("polarity", "")).strip().lower()
            school = str(item.get("school", "")).strip()
            if dim not in DIM_WORDS:
                stats["rejected"] += 1
                continue
            if not quote or quote not in r["text"]:
                stats["rejected"] += 1
                continue
            if _norm_school(school) != _norm_school(r["school"]):
                stats["rejected"] += 1
                continue
            if polar not in ("pos", "neg", "neu"):
                stats["rejected"] += 1
                continue
            strength = item.get("strength", 1)
            strength = max(1, min(3, int(strength) if str(strength).isdigit() else 1))
            conn.execute(
                "INSERT OR REPLACE INTO opinion(post_id,entity_id,dim,polarity,strength,"
                "quote,model,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (r["id"], r["eid"], dim, polar, strength, quote,
                 llm_lite.model_id(), db.now()))
            stats["opinions"] += 1
    conn.commit()
    if verbose:
        print(f"[opinion] 处理 {stats['posts']} 帖，产出 {stats['opinions']} 条态度，"
              f"拒收 {stats['rejected']} 条（quote 不匹配/维度越界）")
    return stats
