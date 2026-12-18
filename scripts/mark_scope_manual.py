"""人工确认的外地帖标记（一次性，2026-12-11）。

为什么不用规则批量扫：实测按「正文出现外地地名」一刀切会命中 15013 条，
连「太原入围中国最具投资价值城市 50 强」（正文提到成都、武汉）都会被判成外地。
属地范围只能一案一议 + 人工确认，规则只做候选提示（scripts/mark_scope.py）。

这里登记的是综述事件 423 里确认与太原无关的三条：
- 贵阳经开区消防「百乡千村」培训（外地动态，正文引用了太原事故作教训）
- 吕梁离石区工信和科技局 商贸领域消防告知书（外地机关文件）
- 公共场所禁烟的倡议帖（话题与太原无属地关系）
"""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline.db as _db   # noqa: E402

CASES = [
    ("wb:5371637990949486", "out", "贵阳经开区消防培训（外地动态，引用太原事故仅作教训）"),
    ("wb:5371640919098316", "out", "吕梁离石区工信和科技局 商贸领域消防告知书（外地机关文件）"),
    ("dy:7714533848348003547", "out", "公共场所禁烟倡议（与太原无属地关系）"),
]


def main() -> None:
    conn = _db.get_conn()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for pid, scope, note in CASES:
        exists = conn.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone()
        if not exists:
            print(f"  跳过（帖不存在）{pid}")
            continue
        conn.execute(
            """INSERT INTO post_scope(post_id, scope, note, created_at) VALUES (?,?,?,?)
               ON CONFLICT(post_id) DO UPDATE SET scope=excluded.scope, note=excluded.note""",
            (pid, scope, note, now))
        print(f"  ✓ {pid} {note}")
    conn.commit()
    print("已标记", len(CASES), "条")


if __name__ == "__main__":
    main()