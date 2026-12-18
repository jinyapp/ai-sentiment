"""标记与太原无关的帖子（post_scope.scope='out'）。

背景（2026-12-11）：综述事件 423「太原及山西多地频发火灾」里混进了「贵阳经开区消防
培训」「吕梁离石区商贸领域消防告知书」「公共场所禁烟倡议」这类帖——它们是被「太原」
搜索词带进来的，正文讲的不是太原的事。留在统计里会把属地负面率抬高，也让月报的
"涉事主体"出现外单位。

判定只用最保守的一档：正文出现外地地名（且不含太原/山西本地地名）+ 命中已知外部主体。
不认识的写法一律不标，交给人工。

用法：
  python scripts/mark_scope.py                 # dry-run，列出待标帖子
  python scripts/mark_scope.py --apply         # 落库
"""
import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline.db as _db   # noqa: E402

# 只认「明确的外地事」，不做通用地名匹配（2026-12-11 实测：按地名一刀切会命中
# 15013 条——「太原入围投资价值城市 50 强」正文提了成都、武汉也算外地，明显过头）。
# 每个模式都要求「外地地名 + 该机关动作」，且正文不出现任何太原本地地名。
PATTERNS: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("贵阳", ("消防", "培训"), ("贵阳经开区消防",)),
    ("离石", ("告知书", "工信"), ("离石区工信和科技局",)),
    ("毕节", ("消防", "火灾"), ()),
    ("黔东南", ("消防", "火灾"), ()),
]
LOCAL = ("太原", "小店", "迎泽", "杏花岭", "万柏林", "尖草坪", "晋源", "古交",
         "清徐", "阳曲", "娄烦")


def judge(content: str) -> tuple[str, str] | None:
    text = content or ""
    if not text or not re.search(r"[\u4e00-\u9fa5]", text):
        return None
    if any(c in text for c in LOCAL):
        return None
    for city, acts, phrases in PATTERNS:
        if city not in text:
            continue
        if phrases and any(p in text for p in phrases):
            return ("out", f"外地主体：{phrases[0]}")
        if all(a in text for a in acts):
            return ("out", f"外地地名+动作：{city}/{'、'.join(acts)}")
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--since", default=None, help="只看该日期之后的帖，默认全部")
    args = ap.parse_args()
    conn = _db.get_conn()
    conn.row_factory = None
    sql = "SELECT id, content FROM posts WHERE content IS NOT NULL AND content <> ''"
    params: tuple = ()
    if args.since:
        sql += " AND published_at >= ?"
        params = (args.since + " 00:00:00",)
    todo = []
    for pid, content in conn.execute(sql, params):
        if not re.search(r"[\u4e00-\u9fa5]", content or ""):
            continue
        r = judge(content)
        if r:
            todo.append((pid, r[0], r[1], (content or "")[:50].replace("\n", " ")))
    print(f"疑似外地帖 {len(todo)} 条")
    for pid, scope, note, head in todo[:20]:
        print(f"  {pid} [{scope}] {note} | {head}")
    if not args.apply:
        print("[dry-run] 加 --apply 落库")
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for pid, scope, note, _ in todo:
        conn.execute(
            """INSERT INTO post_scope(post_id, scope, note, created_at) VALUES (?,?,?,?)
               ON CONFLICT(post_id) DO UPDATE SET scope=excluded.scope, note=excluded.note""",
            (pid, scope, note, now))
    conn.commit()
    print(f"已标记 {len(todo)} 条")


if __name__ == "__main__":
    main()