# -*- coding: utf-8 -*-
"""事件聚类模块：调用本地 vLLM 识别舆情事件（分块 map + 截断修复容错 + 合并去重）。

原理：把近期高热度帖子（截断内容 + 热度 + 关键词 + 情感）打包成清单，
让 Qwen3.8 语义归组为若干事件（允许多帖共指同一事件），输出结构化 JSON。
相比 TF-IDF/Embedding 聚类：零额外依赖、语义准确、能识别"多帖同指一事"。

2026-08-26 20:30 生产事故根因与修复：
  300 帖单次调用、max_tokens=3000 → 输出 JSON 在 4254 字符处被截断，
  两次重试均解析失败 → events=[] 静默产出空事件。
  修复：
  1) 分块处理：默认 80 帖/块，每块独立一次调用（max_tokens=4000），
     单块失败重试后仍失败则跳过该块、不拖垮整体；
  2) 容错解析：JSON 截断时做"逐块抢救"——扫描文中所有平衡的 {...} 块，
     逐个 json.loads，抢救出已完整输出的事件对象；
  3) 幻觉过滤：post_ids 只保留真实存在的帖 id；单帖"事件"丢弃；
     post_count/total_comments 以数据库实测值重算，不信模型数字；
  4) 合并去重：跨块/重复事件按 post_ids 集合归并；
  5) reduce 二次归并：分块后跨块拆散的同一事件，用一次小 LLM 调用
     （只传事件名/摘要）按语义合并，失败时原样保留分块结果。

用法: python pipeline/events.py [--days 7] [--limit 300] [--chunk 80] [--window-start "YYYY-MM-DD HH:MM:SS"]
输出: data/events.json
"""
import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from llm import chat

# 计划任务控制台为 GBK(cp936)：print 非 GBK 字符(emoji 等)会抛 UnicodeEncodeError 中断本步
# → 错误处理降级为 replace（不可编码字符输出 ?），中文不受影响、日志仍可读
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass

ROOT = Path(__file__).parent.parent
DB_PATH = ROOT / "data" / "sentiment.db"

CHUNK_SIZE = 80      # 每块帖子数（控制单次输出规模，防截断）
MAX_OUT_TOKENS = 4000  # 每块输出预算
ATTEMPTS = 2         # 每块重试次数


def _estimate_tokens(text: str) -> int:
    """粗略 token 估算（中文≈1字/词元，英文按词计）。"""
    if not text:
        return 0
    cn = len(re.findall(r"[\u4e00-\u9fff]", text))
    en = len(re.findall(r"[a-zA-Z]+", text))
    others = len(text) - cn - en
    return int(cn + en * 1.3 + others * 0.5) + 1


def load_posts(days: int, limit: int, window_start: str | None = None):
    """加载近期帖子，附带情感分析结果；无分析的帖子也带上（情感=未知）。

    window_start: 本地时间 'YYYY-MM-DD HH:MM:SS'。指定时取 published_at >= window_start
    的帖子（DB 存本地时间字符串，直接比较即可；同时规避 datetime('now') 的
    UTC 口径偏移），--days 被忽略。用于对齐晚报窗口 [前一日 00:00, now]。
    """
    conn = sqlite3.connect(DB_PATH)
    if window_start:
        where, params = "WHERE p.published_at >= ?", (window_start, limit)
    else:
        # 本地时间口径：SQLite datetime('now') 是 UTC，与库内本地时间字符串比较偏 8h
        # （2026-08-28 修，见运维笔记 #27「窗口统计一律用 localtime」）
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        where, params = "WHERE p.published_at > ?", (cutoff, limit)
    rows = conn.execute(
        f"""
        SELECT p.id, p.platform, p.keyword, p.content, p.comment_count,
               p.liked_count, p.published_at,
               a.sentiment, a.risk, a.topic
        FROM posts p
        LEFT JOIN analyses a ON a.post_id = p.id
        {where}
        ORDER BY p.comment_count DESC, p.liked_count DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    conn.close()

    posts = []
    for r in rows:
        c = re.sub(r"\s+", " ", r[3] or "").strip()
        posts.append({
            "id": r[0],
            "platform": r[1],
            "keyword": r[2],
            "content": c[:120],
            "comment_count": r[4] or 0,
            "liked_count": r[5] or 0,
            "published_at": (r[6] or "")[:10],
            "sentiment": r[7] or "未知",
            "risk": r[8] or "未知",
            "topic": r[9] or "",
        })
    return posts


def build_prompt(chunk, idx: int, total: int) -> list[dict]:
    lines = []
    for i, p in enumerate(chunk, 1):
        lines.append(
            f"{i}. [id:{p['id']}] [{p['published_at']}] 关键词:{p['keyword']} "
            f"情感:{p['sentiment']} 风险:{p['risk']} 评论:{p['comment_count']} 赞:{p['liked_count']}\n"
            f"   内容: {p['content']}"
        )
    listing = "\n".join(lines)

    sys_prompt = (
        "你是一名太原舆情分析师。下面是采集到的社媒帖子清单（第 %d/%d 段，共 %d 条）。"
        "请做两件事：\n"
        "1) 事件归组：找出「多个帖子在讨论同一件事」的事件（如火灾事故、维权争议、旅游爆火等），"
        "将相关的帖子 id 归入同一事件；单个独立帖子不归组。\n"
        "2) 对每个事件给出：事件名（8字内）、涉及的帖子 id 列表、总评论数、"
        "主导情感(正面/中性/负面/争议)、风险等级(高/中/低)、一句话事件摘要、一条处置建议。\n"
        "只输出一个 JSON 对象，不要输出任何其他文字，格式：\n"
        '{"events": [{"name": "事件名", "post_ids": ["id1","id2"], '
        '"post_count": 2, "total_comments": 123, "sentiment": "负面", '
        '"risk": "高", "summary": "……", "suggestion": "……"}]}\n'
        "注意：post_ids 必须原样使用清单中的 id；post_count 必须等于 post_ids 长度；"
        "没有可归组的事件则 events 为空数组。" % (idx, total, len(chunk))
    )
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": listing},
    ]


def _balanced_blocks(text: str, opener: str) -> list[str]:
    """扫描文中所有"平衡"的 {...} / [...] 块（字符串感知）。

    未闭合的块（输出被截断）不会阻断扫描：从该块起始位置的下一字符继续，
    从而仍能抢救出内部已完整输出的子对象。
    """
    closer = "}" if opener == "{" else "]"
    blocks = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != opener:
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j < n:  # 闭合成功
            blocks.append(text[i:j + 1])
            i = j + 1
        else:      # 截断未闭合：退一格继续找内部块
            i += 1
    return blocks


def _normalize(evs, valid_ids: set) -> list[dict]:
    """过滤幻觉/残缺事件，重算数值字段。"""
    out = []
    for ev in evs:
        if not isinstance(ev, dict):
            continue
        name = str(ev.get("name") or "").strip()
        if not name:
            continue
        raw_ids = ev.get("post_ids", [])
        pids = []
        seen = set()
        if isinstance(raw_ids, list):
            for x in raw_ids:
                s = str(x).strip()
                if s in valid_ids and s not in seen:
                    seen.add(s)
                    pids.append(s)
        if len(pids) < 2:  # 单帖不归组（规格要求）
            continue
        out.append({
            "name": name[:30],
            "post_ids": pids,
            "post_count": len(pids),
            "total_comments": int(ev.get("total_comments") or 0),
            "sentiment": str(ev.get("sentiment") or "")[:10],
            "risk": str(ev.get("risk") or "")[:10],
            "summary": str(ev.get("summary") or "")[:200],
            "suggestion": str(ev.get("suggestion") or "")[:200],
        })
    out.sort(key=lambda e: e["total_comments"], reverse=True)
    return out


def parse_events(text: str, valid_ids: set) -> list[dict]:
    """容错解析：剥围栏 → 顶层对象 → 截断抢救（内部事件对象）→ 裸数组。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    obj_blocks = _balanced_blocks(text, "{")
    # 1) 完整顶层对象 {"events": [...]}
    for s in obj_blocks:
        try:
            data = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            return _normalize(data["events"], valid_ids)
    # 2) 外层被截断：抢救内部完整的事件对象
    rescued = []
    for s in obj_blocks:
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and "name" in d:
            rescued.append(d)
    if rescued:
        return _normalize(rescued, valid_ids)
    # 3) 裸数组 [...]
    for s in _balanced_blocks(text, "["):
        try:
            a = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(a, list) and a and all(isinstance(x, dict) for x in a):
            evs = [x for x in a if isinstance(x, dict) and "name" in x]
            if evs:
                return _normalize(evs, valid_ids)
    return []


def merge_events(evs: list[dict], posts_by_id: dict) -> list[dict]:
    """跨块/重复事件按 post_ids 集合归并；数值字段以数据库实测重算。"""
    groups = {}
    order = []
    for ev in evs:
        key = frozenset(ev["post_ids"])
        if key not in groups:
            groups[key] = {"pids": [], "seen": set(), "cands": []}
            order.append(key)
        g = groups[key]
        for pid in ev["post_ids"]:
            if pid not in g["seen"]:
                g["seen"].add(pid)
                g["pids"].append(pid)
        g["cands"].append(ev)

    merged = []
    for key in order:
        g = groups[key]
        best = max(g["cands"], key=lambda e: len(e.get("summary") or ""))
        total = sum(posts_by_id.get(pid, {}).get("comment_count", 0) for pid in g["pids"])
        merged.append({
            **best,
            "post_ids": g["pids"],
            "post_count": len(g["pids"]),
            "total_comments": total,
        })
    merged.sort(key=lambda e: e["total_comments"], reverse=True)
    return merged


def reduce_events(evs: list[dict], posts_by_id: dict) -> list[dict]:
    """二次归并（reduce）：跨块产生的同一事件碎片，用一次小 LLM 调用按语义合并。

    输入只有事件名/摘要（很小），输出 ≤ 输入条数；解析失败或输出异常时
    原样返回输入列表（兜底保证不劣于分块结果，事件数据永不丢失）。
    """
    if len(evs) < 2:
        return evs
    lines = []
    for i, ev in enumerate(evs, 1):
        lines.append(f"{i}. {ev['name']}（{ev['post_count']}帖, {ev['total_comments']}评论）{ev.get('summary', '')[:80]}")
    sys_p = (
        "你是一名太原舆情分析师。下面是同一批帖子分段归组产生的事件清单，"
        "不同分段可能对同一事件产生重复条目。请合并描述同一真实事件（同一人/同一事）的条目，"
        "不同事件保持独立。\n"
        '只输出一个 JSON 对象：{"events":[{"name":"事件名","from":[1,2],'
        '"sentiment":"情感","risk":"风险","summary":"事件摘要","suggestion":"处置建议"}]}。\n'
        "from 是应合并的输入事件编号（从1开始）；不重复的事件 from 只含自己的编号；"
        "name/summary/suggestion 可改写得更准确；不要遗漏任何输入事件。"
    )
    msgs = [{"role": "system", "content": sys_p},
            {"role": "user", "content": "\n".join(lines)}]
    try:
        text = chat(msgs, temperature=0.1, max_tokens=4000)
        data = None
        for s in _balanced_blocks(text, "{"):
            try:
                d = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and isinstance(d.get("events"), list):
                data = d
                break
        if not data:
            return evs
        out = []
        used = set()
        for item in data["events"]:
            if not isinstance(item, dict):
                continue
            idxs = []
            raw = item.get("from", [])
            if isinstance(raw, list):
                for x in raw:
                    try:
                        i = int(x)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= i <= len(evs) and i not in used and i not in idxs:
                        idxs.append(i)
            if not idxs:
                continue
            used.update(idxs)
            base = evs[idxs[0] - 1]
            pids = []
            seen = set()
            for i in idxs:
                for pid in evs[i - 1]["post_ids"]:
                    if pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
            out.append({
                "name": (str(item.get("name") or "").strip() or base["name"])[:30],
                "post_ids": pids,
                "post_count": len(pids),
                "total_comments": sum(posts_by_id.get(pid, {}).get("comment_count", 0) for pid in pids),
                "sentiment": (str(item.get("sentiment") or base["sentiment"]))[:10],
                "risk": (str(item.get("risk") or base["risk"]))[:10],
                "summary": (str(item.get("summary") or base["summary"]))[:200],
                "suggestion": (str(item.get("suggestion") or base["suggestion"]))[:200],
            })
        # 模型遗漏的事件原样保留（数据不丢失）
        for i, ev in enumerate(evs, 1):
            if i not in used:
                out.append(dict(ev))
        out.sort(key=lambda e: e["total_comments"], reverse=True)
        return out
    except Exception as e:
        print(f"[events] reduce 归并失败（{e}），保留分块结果")
        return evs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--chunk", type=int, default=CHUNK_SIZE)
    ap.add_argument("--window-start", default=None, metavar="'YYYY-MM-DD HH:MM:SS'",
                    help="本地时间窗口起点；指定时取 published_at >= 该时间的帖子"
                         "（--days 被忽略，用于对齐晚报窗口 [前一日 00:00, now]）")
    args = ap.parse_args()

    posts = load_posts(args.days, args.limit, args.window_start)
    if not posts:
        print("[events] 无帖子数据")
        return 0

    valid_ids = {p["id"] for p in posts}
    posts_by_id = {p["id"]: p for p in posts}
    chunks = [posts[i:i + args.chunk] for i in range(0, len(posts), args.chunk)]
    win_desc = (f"窗口 {args.window_start} 起" if args.window_start
                else f"近 {args.days} 天")
    print(f"[events] 加载 {len(posts)} 帖（{win_desc}），分 {len(chunks)} 块（{args.chunk} 帖/块）调用本地 vLLM 事件归组 ...")

    all_events = []
    failed_chunks = 0
    for ci, ch in enumerate(chunks, 1):
        msgs = build_prompt(ch, ci, len(chunks))
        est_in = _estimate_tokens(msgs[0]["content"] + msgs[1]["content"])
        print(f"[events] 块{ci} 输入估算 ~{est_in} tokens（输出预算 {MAX_OUT_TOKENS}）")
        evs = None
        for attempt in range(ATTEMPTS):
            try:
                text = chat(msgs, temperature=0.2, max_tokens=MAX_OUT_TOKENS)
                evs = parse_events(text, valid_ids)
                break
            except Exception as e:
                print(f"[events] 块{ci}/{len(chunks)} 第{attempt + 1}次失败: {e}")
                time.sleep(1)
        if evs is None:
            failed_chunks += 1
            print(f"[events] 块{ci}/{len(chunks)} 放弃（{len(ch)} 帖未参与归组，其余块不受影响）")
            continue
        print(f"[events] 块 {ci}/{len(chunks)}: {len(ch)} 帖 -> {len(evs)} 事件")
        all_events.extend(evs)

    merged = merge_events(all_events, posts_by_id)
    print(f"[events] 分块结果 {len(merged)} 事件，执行 reduce 跨块归并 ...")
    merged = reduce_events(merged, posts_by_id)
    print(f"[events] 归并后 {len(merged)} 事件")

    out = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window_days": args.days if not args.window_start else None,
        "window_start": args.window_start,
        "total_posts": len(posts),
        "chunks": len(chunks),
        "failed_chunks": failed_chunks,
        "max_tokens_per_chunk": MAX_OUT_TOKENS,
        "events": merged,
    }
    out_path = ROOT / "data" / "events.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # 摘要打印
    print("=" * 70)
    print(f"舆情事件识别: {len(posts)} 帖 -> {len(merged)} 个事件"
          f"（失败块 {failed_chunks}/{len(chunks)}）")
    print("=" * 70)
    for i, ev in enumerate(merged, 1):
        risk_icon = {"高": "[高]", "中": "[中]", "低": "[低]"}.get(ev.get("risk", ""), "[?]")
        print(f"\n{risk_icon} 事件{i}. {ev['name']}  [{ev.get('sentiment', '')} | 风险{ev.get('risk', '')}]")
        print(f"   帖数 {ev['post_count']} / 评论 {ev['total_comments']}")
        print(f"   {ev.get('summary', '')[:100]}")
        print(f"   建议: {ev.get('suggestion', '')[:80]}")
    print(f"\n[events] 已保存 -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
