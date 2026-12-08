"""负面单帖「相关度」复核（2026-12-08）。

背景：分析模型把「博主回忆分手经历」「博主讽刺商业精英虚张声势」这类纯情绪
帖子判成负面，进了负面章节的低互动/零互动折叠块。读者一眼就能看出不是本地
负面线索，但报告层直接删会误伤「没点名但真有事」的求助帖，所以这里只做三档
标记，不做删除：

  A 属地命中 —— 正文/标题出现属地词表里的地名（万柏林区、清徐、汾河…）
  B 主体/诉求命中 —— 出现机构主体（公司/物业/医院/学校/门店/小区…）或
     投诉诉求词（讨薪、退费、扰民、不作为、安全隐患…）
  C 都没命中 —— 疑似误判：模型判了负面，但正文既无本地主体、也无诉求，
                多半是情绪宣泄或模型噪声

用法：
  python scripts\\negative_relevance.py --days 30                 # 只出清单
  python scripts\\negative_relevance.py --days 30 --json out.json  # 落 JSON
  python scripts\\negative_relevance.py --days 30 --apply          # 写 analysis_review

写库只写进 analysis_review(post_id, verdict, reason, decided_at)，不改
analyses.sentiment 原值——原判定留档，报告层按复核结果排位/灰标。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

import crawl_common as cc  # noqa: E402

DB = ROOT / "data" / "sentiment.db"

# 机构/主体后缀：出现即认为帖子在讲一个具体对象，不是纯情绪
_SUBJ_RE = re.compile(
    r"[\u4e00-\u9fa5A-Za-z0-9]{2,12}"
    r"(?:公司|集团|有限|物业|医院|卫生院|学校|小学|中学|大学|学院|幼儿园|"
    r"门店|店|超市|商场|市场|小区|社区|村委会|街道办|镇政府|管理局|分局|"
    r"支队|大队|派出所|银行|保险|快递|中介|开发商|工地|项目部|合作社)")

# 诉求词：维权的动作或主张，命中即算「有具体诉求」
_DEMAND = (
    "举报", "投诉", "维权", "讨薪", "讨说法", "拖欠", "欠薪", "欠款", "克扣",
    "退费", "退款", "退钱", "理赔", "索赔", "曝光", "求助", "反映", "伸冤",
    "不作为", "慢作为", "推诿", "踢皮球", "没人管", "无人管", "态度差", "态度恶劣",
    "欺诈", "欺骗", "虚假宣传", "诱导", "套路", "霸王条款", "强制", "乱收费",
    "扰民", "噪音", "异味", "污染", "违规", "违法", "安全隐患", "质量", "塌",
    "停水", "停电", "停暖", "断供", "漏水", "供暖", "退租", "押金", "违约金",
    "处罚", "罚款", "约谈", "问责", "事故", "伤亡", "起火", "火灾",
    # 事件词（2026-12-08 补）：像「货车司机遇害」「大雪致车辆被困」这种纯叙述，
    # 没有主体后缀也没有诉求动词，但确实是事件，不能被判成情绪帖。
    "遇害", "身亡", "遇刺", "被困", "滞留", "停运", "封闭", "中断", "延误",
    "取消", "坍塌", "爆炸", "中毒", "失踪", "立案", "抓捕", "刑拘", "判刑",
    "通报", "回应", "调查", "整改", "禁行", "管制", "疏散", "救援", "赔付",
    "诈骗", "敲诈", "勒索", "涉黑", "涉恶", "霸凌", "殴打", "盗窃", "纵火",
)


def _hit_local(text: str) -> str | None:
    low = text.lower()
    for w in cc.shudi_words():
        if w and w.lower() in low:
            return w
    # 区县后缀兜底：正文写「小店」「迎泽」这类不带「区」的也认
    for w in ("小店", "迎泽", "杏花岭", "万柏林", "尖草坪", "晋源", "清徐",
              "阳曲", "娄烦", "古交"):
        if w in text:
            return w
    return None


def classify(text: str) -> tuple[str, str]:
    """返回 (verdict, reason)。verdict ∈ A/B/C。

    判据顺序（2026-12-08 修订）：先看有没有「实体证据」——具体主体或明确诉求；
    只有属地词不算，因为「去迎泽公园发呆」这类情绪帖同样带地名。有证据再按
    有没有属地词分 A/B；没证据就是 C，无论提到多少个地名。
    """
    text = text or ""
    m = _SUBJ_RE.search(text)
    dem = next((d for d in _DEMAND if d in text), None)
    if not m and not dem:
        return "C", "无具体主体、无明确诉求（情绪或泛论）"
    loc = _hit_local(text)
    why = f"主体「{m.group(0)[:14]}」" if m else f"诉求「{dem}」"
    if loc:
        return "A", f"{why}+属地「{loc}」"
    return "B", why


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="回看天数（按 published_at）")
    ap.add_argument("--json", dest="json_out", help="把明细写到这个 JSON")
    ap.add_argument("--apply", action="store_true", help="写 analysis_review 表")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（调试用）")
    args = ap.parse_args()

    since = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d 00:00:00")
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT p.id, p.platform, p.nickname, p.published_at, p.content,
                  p.liked_count, p.comment_count, p.share_count, p.is_local,
                  a.sentiment, a.risk, a.summary
             FROM posts p JOIN analyses a ON a.post_id = p.id
            WHERE a.sentiment = 'neg' AND p.published_at >= ?
            ORDER BY p.published_at DESC""", (since,)).fetchall()
    if args.limit:
        rows = rows[:args.limit]

    out, stat = [], {"A": 0, "B": 0, "C": 0}
    for r in rows:
        text = (r["content"] or "") + " " + (r["summary"] or "")
        verdict, reason = classify(text)
        stat[verdict] += 1
        if verdict == "C":
            out.append({
                "post_id": r["id"],
                "platform": r["platform"],
                "published_at": str(r["published_at"])[:16],
                "heat": (r["liked_count"] or 0) + (r["comment_count"] or 0)
                        + (r["share_count"] or 0),
                "is_local": r["is_local"],
                "risk": r["risk"],
                "reason": reason,
                "text": re.sub(r"\s+", " ", r["content"] or "")[:80],
            })

    total = sum(stat.values())
    print(f"[neg-rel] 近 {args.days} 天判负面的帖 {total} 条："
          f"A 属地 {stat['A']}（{stat['A'] * 100 // max(total, 1)}%）、"
          f"B 主体/诉求 {stat['B']}（{stat['B'] * 100 // max(total, 1)}%）、"
          f"C 疑似误判 {stat['C']}（{stat['C'] * 100 // max(total, 1)}%）")
    for x in out[:15]:
        print(f"  - {x['published_at']} {x['platform']} 热度{x['heat']:>4} | {x['text'][:52]}")

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[neg-rel] 明细 -> {args.json_out}")

    if args.apply:
        conn.execute("""CREATE TABLE IF NOT EXISTS analysis_review(
                          post_id TEXT PRIMARY KEY,
                          verdict TEXT NOT NULL,
                          reason TEXT,
                          decided_at TEXT NOT NULL)""")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 只重写本次范围内的行，范围外的历史复核结果保留
        conn.execute("DELETE FROM analysis_review WHERE post_id IN (%s)"
                     % ",".join("?" * len(rows)) if rows else "SELECT 1",
                     [r["id"] for r in rows] if rows else [])
        for r in rows:
            text = (r["content"] or "") + " " + (r["summary"] or "")
            verdict, reason = classify(text)
            conn.execute(
                "INSERT OR REPLACE INTO analysis_review(post_id, verdict, reason, decided_at)"
                " VALUES(?,?,?,?)", (r["id"], verdict, reason, now))
        conn.commit()
        print(f"[neg-rel] 已写入 analysis_review：{len(rows)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())