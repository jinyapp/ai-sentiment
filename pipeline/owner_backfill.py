# -*- coding: utf-8 -*-
"""责任主体回填（2026-10-27 P2-3）：为历史已分析帖补 analyses.owner。

analyze.py 的 prompt 加了 owner 字段后，**新帖**分析时自动带出责任主体；
但存量 1.6 万条没有。整库重跑不划算（≈23h GPU + 会改写已发布报告依赖的
sentiment/risk），也没必要——责任主体只在两个地方被消费：

  1. 事件卡「责任主体」：只需事件成员帖（event_posts 去重 ≈320 条）
  2. （后续可能的）预警/简报主体标注：属地域内负面帖（≈725 条）

所以默认只回填这两类的并集，去掉已有 owner 的行，批量 20 帖/次调用
（与 comment_analyze 同哲学：TTFT 固定开销是大头，打包摊薄）。

与重分析的本质区别：**只写 owner 列**（UPDATE，不是 INSERT OR REPLACE），
sentiment/risk/summary 一概不动，已发布的报告不受影响。

用法:
  python pipeline/owner_backfill.py               # 回填默认目标集
  python pipeline/owner_backfill.py --dry-run     # 只看目标集规模
  python pipeline/owner_backfill.py --post-id x   # 指定单帖
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from db import get_conn, log_run
from llm import chat
import gbk_guard  # noqa: F401

BATCH = 20          # 每次调用打包的帖子数
MAX_TOKENS = 1500

SYSTEM = (
    "你是舆情分析助手。给定若干社交媒体帖子的编号与内容，请为每条判断其反映问题"
    "指向的**责任主体**（职能单位/企业/机构，如 市住建局、迎泽区政府、太原地铁、"
    "涉事物业公司、某快递公司）。只输出一个 JSON 对象，不要任何解释或代码块。"
    "拿不准或看不出主体时 owner 给空字符串，不要猜。"
)

USER_TMPL = """帖子清单：
{listing}

请输出 JSON：{{"results": [{{"id": "原样返回编号", "owner": "主体名，≤12字，无则空字符串"}}]}}，与清单一一对应。"""


def targets(conn) -> list[str]:
    """回填目标：事件成员帖 ∪ 属地域内负面帖，排除已有 owner 的。"""
    rows = conn.execute(
        """
        SELECT DISTINCT a.post_id
          FROM analyses a
          LEFT JOIN posts p ON p.id = a.post_id
         WHERE (a.owner IS NULL OR TRIM(a.owner) = '')
           AND (a.post_id IN (SELECT DISTINCT post_id FROM event_posts)
                OR (a.sentiment = 'neg' AND p.is_local = 1))
        """).fetchall()
    return [r[0] for r in rows]


def contents(conn, ids: list[str]) -> dict[str, str]:
    out = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        qm = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT id, content FROM posts WHERE id IN ({qm})", chunk):
            txt = re.sub(r"\s+", " ", r["content"] or "").strip()[:200]
            out[r["id"]] = txt
    return out


def judge_batch(batch: dict[str, str]) -> dict[str, str]:
    """一次调用判一批。返回 {id: owner}（仅非空）。"""
    listing = "\n".join(f'{i}. {t}' for i, t in batch.items())
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": USER_TMPL.format(listing=listing)}]
    raw = chat(msgs, temperature=0.1, max_tokens=MAX_TOKENS)
    text = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    data = json.loads(text)
    out = {}
    for item in data.get("results", []):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        owner = str(item.get("owner") or "").strip()[:30]
        if pid in batch and owner:
            out[pid] = owner
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印目标集规模")
    ap.add_argument("--post-id", action="append", default=None, help="指定回填帖 id（可多次）")
    args = ap.parse_args()

    conn = get_conn()
    try:
        ids = args.post_id or targets(conn)
        print(f"[owner-backfill] 目标 {len(ids)} 帖"
              + ("（dry-run，不调用模型）" if args.dry_run else ""))
        if args.dry_run or not ids:
            return 0
        texts = contents(conn, ids)
        idl = [i for i in ids if texts.get(i)]
        ok = fail = written = 0
        t0 = time.time()
        for bi in range(0, len(idl), BATCH):
            chunk_ids = idl[bi:bi + BATCH]
            batch = {i: texts[i] for i in chunk_ids}
            try:
                res = judge_batch(batch)
                ok += 1
            except Exception as exc:  # noqa: BLE001 —— 单批失败不拖垮整体
                print(f"[owner-backfill] 批 {bi // BATCH + 1} 失败: "
                      f"{type(exc).__name__}: {str(exc)[:120]}")
                fail += 1
                continue
            for pid, owner in res.items():
                conn.execute("UPDATE analyses SET owner=? WHERE post_id=?", (owner, pid))
                written += 1
            conn.commit()
            done = min(bi + BATCH, len(idl))
            print(f"[owner-backfill] 进度 {done}/{len(idl)}（本批判定 {len(res)}）"
                  f" 用时 {time.time() - t0:.0f}s")
        log_run(conn, "owner_backfill", f"posts={len(idl)} written={written} fail={fail}")
        print(f"[owner-backfill] 完成：{len(idl)} 帖 / 写入 {written} / 批失败 {fail}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
