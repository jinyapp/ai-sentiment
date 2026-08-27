"""舆情分析流水线：对未分析帖子逐条调用本地 vLLM，输出情感/主题/风险/观点。

用法:
  python pipeline/analyze.py [--limit 60]

结果写入 analyses 表；重复运行只处理新增帖子。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import get_conn, log_run, now_iso  # noqa: E402
import llm  # noqa: E402

SYSTEM_PROMPT = (
    "你是资深舆情分析师。给定一条社交媒体帖子及其热门评论，请输出 JSON 分析。"
    "直接输出一个 JSON 对象，不要输出任何解释、前缀、后缀或代码块。"
    "铁律：只依据帖子原文与评论内容作答，不得据采集关键词或自行推测添加"
    "原文未提及的属地（如「太原」）、地点、人物、机构等信息。"
)

USER_TEMPLATE = """平台: {platform}    采集关键词（仅搜索词，不代表帖子内容）: {keyword}
帖子内容:
{content}

热门评论（按点赞排序，可能为空）:
{comments}

请输出 JSON，字段如下:
{{
  "sentiment": "pos|neg|neu 三选一（帖子整体舆情倾向）",
  "emotions": ["最多2个情绪词，如 愤怒/担忧/赞赏/调侃/焦虑"],
  "topic": "民生|经济|政务突发|城市形象|其他 五选一",
  "risk": 0.0到1.0的小数（负面且传播风险越高越接近1，正面或中性给低分）,
  "summary": "30字以内概括该帖反映的情况（只概括帖子原文实际所述，不得据关键词或推测添加'太原'等属地/地点，原文未提及的一律不写）",
  "points": ["最多3条代表性网友观点，每条20字以内"]
}}"""


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def fetch_unanalyzed(conn, limit: int | None = None) -> list:
    """待分析帖子（热度优先）。

    limit <= 0 / None 时不限制条数（不加 LIMIT 子句）。修复事故：此前把
    --limit 0 直接拼成 LIMIT 0 → 返回 0 行 → crawl_full / crawl_incremental /
    run_daily 的 `analyze.py --limit 0`（本意"不限条数"）全部静默分析 0 条，
    08-27 起积压 2648 帖未分析（见 run_log 连续 3 次 "no pending posts"）。
    """
    sql = (
        """SELECT p.* FROM posts p
           LEFT JOIN analyses a ON a.post_id = p.id
           WHERE a.post_id IS NULL AND length(coalesce(p.content,'')) > 0
           ORDER BY (p.liked_count + p.comment_count + p.share_count) DESC""")
    if limit and limit > 0:
        return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
    return conn.execute(sql).fetchall()


def top_comments(conn, post_id: str, n: int = 8) -> list:
    return conn.execute(
        """SELECT content, liked_count FROM comments
           WHERE post_id = ? AND length(coalesce(content,'')) > 0
           ORDER BY liked_count DESC LIMIT ?""", (post_id, n)).fetchall()


def analyze_post(conn, post) -> bool:
    cms = top_comments(conn, post["id"])
    comment_block = "\n".join(
        f"{i}. {c['content'][:120]} (赞{c['liked_count']})" for i, c in enumerate(cms, 1)
    ) or "（无评论）"
    user_msg = USER_TEMPLATE.format(
        platform=post["platform"], keyword=post["keyword"] or "-",
        content=(post["content"] or "")[:800], comments=comment_block)
    try:
        raw = llm.chat([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ], temperature=0.2, max_tokens=1000)
    except Exception as e:
        print(f"[analyze] {post['id']} LLM 调用失败: {e}")
        return False
    data = _extract_json(raw)
    if not data:
        print(f"[analyze] {post['id']} JSON 解析失败: {raw[:120]}")
        return False
    conn.execute(
        """INSERT OR REPLACE INTO analyses(post_id, sentiment, emotions, topic, risk, summary, points, analyzed_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (post["id"], str(data.get("sentiment", "neu"))[:3],
         json.dumps(data.get("emotions", []), ensure_ascii=False),
         str(data.get("topic", "其他"))[:10],
         float(data.get("risk", 0) or 0),
         str(data.get("summary", ""))[:200],
         json.dumps(data.get("points", []), ensure_ascii=False),
         now_iso()),
    )
    conn.commit()
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=60,
                    help="本次最多分析帖子数（热度优先）；0=不限条数（受 --max-run 兜底）")
    ap.add_argument("--max-run", type=int, default=500,
                    help="--limit 0（不限条数）时的单次运行上限：防止无人值守单轮跑数小时"
                         "（2026-08-28 起积压 2600+ 帖，缺此上限单轮可达 ~10h）；"
                         "默认 500，按需调大/调小")
    args = ap.parse_args()

    effective = args.limit if args.limit and args.limit > 0 else args.max_run
    conn = get_conn()
    posts = fetch_unanalyzed(conn, effective)
    if not posts:
        print("[analyze] 没有待分析帖子")
        log_run(conn, "analyze", "no pending posts")
        return 0

    ok = fail = 0
    for i, post in enumerate(posts, 1):
        if i == 1 or i % 10 == 0 or i == len(posts):
            print(f"[analyze] {i}/{len(posts)} {post['id']}")
        if analyze_post(conn, post):
            ok += 1
        else:
            fail += 1
        time.sleep(0.3)  # 轻微间隔，避免打满并发
    detail = f"analyzed={ok} failed={fail} pending_skipped=0"
    log_run(conn, "analyze", detail)
    print(f"[done] {detail}")
    return 0 if ok > 0 or fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
