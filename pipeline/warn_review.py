# -*- coding: utf-8 -*-
"""负面预警 LLM 复核：Top N 条强共现预警，本地 vLLM 一次调用判真假。

动机（2026-10-22）：
  AND + 同句近距 + 排除搭配把存活预警 3560 → 692（-81%），但规则法到边际递减——
  残留仍有「垃圾信息举报:12321」「昂贵的仪器」「路面略有坑洼」这类边缘误报，
  再靠加排除表就是过拟合。改由模型判语义：给「场景词 / 负面词 / 命中片段 / 正文摘要」，
  判 real=true/false + 一句话理由。

成本与边界：
  - 只复核简报要展示的 Top N（默认 15 条），正文截断 400 字/条，单次调用；
  - 结果落 warning_reviews 表（post_id+scene+neg 主键）→ 跨窗口/跨批次复用，不重复付费；
  - 模型不可用 / 解析失败 → 全部判 None（未复核），简报照常展示，绝不阻断批次；
  - 复核只影响**展示**：false 的折叠到脚注，warnings 行永不删（审计可追溯）。

用法：
  from pipeline.warn_review import review_warnings
  shown, folded = review_warnings(conn, warns, limit=10)
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Optional

from pipeline.db import now_iso
from pipeline import llm

DEFAULTS = {
    "enabled": True,
    "top_n": 15,          # 单次复核条数上限
    "content_chars": 400,  # 每条正文截断长度
}


def load_review_cfg(rules: Optional[dict] = None) -> dict:
    """读取 llm_review 段参数（缺省回落 DEFAULTS）。

    rules=None 时自行读 config/warn_rules.yaml 的 llm_review 段——
    这样简报链路（crawl_common）不必关心判定参数结构。
    """
    cfg = dict(DEFAULTS)
    if rules is None:
        try:
            import yaml
            from pathlib import Path
            p = Path(__file__).resolve().parent.parent / "config" / "warn_rules.yaml"
            raw_all = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            rules = {"llm_review": raw_all.get("llm_review") or {}}
        except Exception:  # noqa: BLE001 —— 配置缺失/依赖缺失 → 用默认
            rules = {}
    raw = (rules.get("llm_review") or {})
    if "enabled" in raw:
        cfg["enabled"] = bool(raw["enabled"])
    for k in ("top_n", "content_chars"):
        try:
            if k in raw:
                cfg[k] = int(raw[k])
        except (TypeError, ValueError):
            pass
    return cfg


def _key(w: dict) -> tuple:
    return (w["id"], w["scene_word"], w["neg_word"])


def _ensure_table(conn: sqlite3.Connection) -> None:
    """复核结果表（db.py SCHEMA 已含；此处兜底，兼容只用裸连接的老脚本）。"""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS warning_reviews (
             post_id    TEXT NOT NULL,
             scene_word TEXT NOT NULL,
             neg_word   TEXT NOT NULL,
             verdict    INTEGER NOT NULL,
             reason     TEXT,
             model      TEXT,
             created_at TEXT NOT NULL,
             PRIMARY KEY (post_id, scene_word, neg_word)
           )""")
    conn.commit()


def _load_cache(conn: sqlite3.Connection, keys: list[tuple]) -> dict:
    if not keys:
        return {}
    _ensure_table(conn)
    out = {}
    for pid, s, n in keys:
        r = conn.execute(
            "SELECT verdict, reason FROM warning_reviews "
            "WHERE post_id=? AND scene_word=? AND neg_word=?", (pid, s, n)).fetchone()
        if r is not None:
            out[(pid, s, n)] = (bool(r[0]), r[1] or "")
    return out


def _save_cache(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    if not rows:
        return
    conn.executemany(
        "INSERT OR REPLACE INTO warning_reviews"
        "(post_id, scene_word, neg_word, verdict, reason, model, created_at) "
        "VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()


def _parse(text: str) -> list[dict]:
    """容错解析模型输出：优先顶层 {"reviews":[...]}，退化为逐对象扫描。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    for m in re.finditer(r"\{[^{}]*\"id\"[^{}]*\}", text, re.S):
        try:
            d = json.loads(m.group(0))
            if isinstance(d, dict) and "id" in d:
                yield_ = {"id": d.get("id"),
                          "real": bool(d.get("real", True)),
                          "reason": str(d.get("reason") or "")[:60]}
                yield yield_
        except json.JSONDecodeError:
            continue
    # 兜底：整体 JSON
    try:
        data = json.loads(text)
        items = data.get("reviews") if isinstance(data, dict) else data
        if isinstance(items, list):
            for d in items:
                if isinstance(d, dict) and "id" in d:
                    yield {"id": d.get("id"),
                           "real": bool(d.get("real", True)),
                           "reason": str(d.get("reason") or "")[:60]}
    except json.JSONDecodeError:
        return


def review_warnings(conn: sqlite3.Connection, warns: list[dict],
                    limit: int = 10, rules: Optional[dict] = None) -> tuple[list[dict], list[dict]]:
    """对 warns 前 N 条做 LLM 真假复核。

    返回 (展示列表, 折叠列表)：
      - 展示列表 = 真负面 + 未复核/复核失败的（保持原热度序），上限 limit；
      - 折叠列表 = 判为误报的，带 reason，供简报脚注说明。
    未复核时原样返回 (warns[:limit], [])，与无本功能时行为一致。
    """
    cfg = load_review_cfg(rules)
    if not warns:
        return [], []
    if not cfg["enabled"]:
        return warns[:limit], []

    # 模型驱动路（source='model'）本身就是模型研判产物，不再花一次 LLM 复核
    # （2026-10-27）：复核的动机是词表共现的边缘误报，对模型行没有意义。
    kw_warns = [w for w in warns if w.get("source") != "model"]
    cand = kw_warns[:max(limit, cfg["top_n"])]
    cache = _load_cache(conn, [_key(w) for w in cand])

    todo = [w for w in cand if _key(w) not in cache]
    if todo:
        todo = todo[:cfg["top_n"]]
        # 只做一次探测：模型没起就跳过复核（不在简报链路里冷启动 420s）
        try:
            alive = llm._probe_alive()  # noqa: SLF001 —— 同仓库内部约定，避免误触发 ensure_vllm 冷启动
        except Exception:
            alive = False
        if alive:
            lines = []
            for i, w in enumerate(todo, 1):
                body = re.sub(r"\s+", " ", (w.get("content") or ""))[:cfg["content_chars"]]
                lines.append(
                    f"{i}. 场景词={w['scene_word']}｜负面词={w['neg_word']}"
                    f"｜平台={w.get('platform') or '-'}\n"
                    f"   命中片段：{w.get('evidence') or '（无）'}\n"
                    f"   正文：{body}")
            sys_p = (
                "你是太原舆情审核员。下面是系统按「场景词 ∧ 负面词」自动生成的候选负面预警，"
                "请逐条判断它是否真的在反映一条负面舆情事件。\n"
                "判 real=true：片段确有负面事实（投诉/事故/纠纷/违规/扰民/欠薪/停水停电等），"
                "且负面对象就是场景词所指的事物（例如「物业」对应的小区物业）。\n"
                "判 real=false：负面词只是固定短语或中性描述（如“垃圾信息举报”“昂贵的仪器”"
                "“避坑提醒”“难题”“急难愁盼”）；是正面/整改/宣传语境；或负面指向与场景词无关"
                "（如讲地铁规划顺带吐槽工资）。\n"
                "拿不准时判 true（宁可保留，人工再看）。\n"
                '只输出 JSON：{"reviews":[{"id":1,"real":true,"reason":"不超过20字理由"}]}，'
                "不要输出任何其他文字；每条都要有结论。"
            )
            try:
                text = llm.chat([{"role": "system", "content": sys_p},
                                 {"role": "user", "content": "\n".join(lines)}],
                                temperature=0.1, max_tokens=1200)
                got = {}
                for item in _parse(text):
                    try:
                        i = int(item["id"])
                    except (TypeError, ValueError):
                        continue
                    if 1 <= i <= len(todo):
                        got[i] = item
                rows = []
                ts = now_iso()
                for i, w in enumerate(todo, 1):
                    item = got.get(i)
                    if item is None:
                        continue
                    cache[_key(w)] = (item["real"], item["reason"])
                    rows.append((w["id"], w["scene_word"], w["neg_word"],
                                 1 if item["real"] else 0, item["reason"],
                                 llm.model_name(), ts))
                _save_cache(conn, rows)
            except Exception as exc:  # noqa: BLE001 —— 复核失败绝不阻断简报
                print(f"[warn_review] LLM 复核失败，按未复核展示: {exc}")

    shown, folded = [], []
    for w in cand:
        v = cache.get(_key(w))
        if v is not None:
            w["review"], w["review_reason"] = v[0], v[1]
        else:
            w["review"], w["review_reason"] = None, ""
        if w["review"] is False:
            folded.append(w)
        elif len(shown) < limit:
            shown.append(w)
    # model 行不经复核、永不折叠：排在 kw 行之后进展示列表（占满 limit 为止）
    model_rows = [w for w in warns if w.get("source") == "model"]
    for w in model_rows:
        if len(shown) >= limit:
            break
        shown.append(w)
    print(f"[warn_review] 候选 {len(cand)} 条：复核 {len([w for w in cand if w['review'] is not None])} "
          f"| 判误报折叠 {len(folded)} | 展示 {len(shown)}（含模型路 {len(model_rows)}）")
    return shown, folded
