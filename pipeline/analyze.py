"""舆情分析流水线：对未分析帖子逐条调用本地 vLLM，输出情感/主题/风险/观点。

2026-10-23 评论情感搭车（comment_sentiments 表）：prompt 本就带 top8 热门评论，
模型顺带输出每条评论的情感（comment_sentiments，与评论按序一一对应），零额外
LLM 调用；报告层概览据此给「评论情感分布」，事件详情块高赞评论带情感标注。
只覆盖本次分析时点已在库的热门评论，历史无记录按「已判 X/Y」呈现，不回填。

2026-08-31 新增 is_local_issue（事件主体是否太原属地发生）：
  prompt 增加该布尔字段 → analyses.is_local_issue（1/0/NULL），晚报负面预警
  只收 负面∧属地，非属地负面降级为「关注事件」（见 report.py）。
  旧分析行该列为 NULL（视为未判定、按属地保留），一次性补判：
  python pipeline/analyze.py --backfill-local [--window-start "YYYY-MM-DD 00:00:00"] --limit 0

2026-10-22 属地前置 + 兜底语义调整（P1）：
  - **前置**：fetch_unanalyzed 加 `COALESCE(posts.is_local,1)=1`，非属地帖不进分析队列。
    改前 15732 条分析里 8214 条（52%）是外地内容，分析完只为了被报告层丢掉。
    判定来源 = posts.is_local（is_shudi_text 物化列，见 pipeline/local_flag.py）；
    NULL 仍纳入，保证未回扫的新帖不丢分析机会。
  - **prompt**：「无法从原文判断时给 true」→「给 null，不要猜」。旧口径下模型对
    「心情有点山体滑坡」「甲状腺癌是懒癌」这类完全无属地线索的帖子也判 true
    （实测 24h 内 443 条），把 LLM 闸变成了放行闸。
  - **报告层保守处理**：analyses.is_local_issue 现在三态更均衡，report.py 的
    `_post_nonlocal` / `_event_nonlocal` 只在**显式 0** 时降级进「关注事件」，
    NULL 一律按属地保留（不劣于修复前），二道闸只做减法、不做新增。

模式拆分（2026-08-28 建议②：积压消化与批次流程解耦，见 运维笔记 #36）:
  --mode new      批次模式：只分析 collected_at >= now --window-hours 的未分析帖
                  （默认 6h 窗口覆盖一批采集时长；调用方 crawl_full / crawl_incremental）。
  --mode window   晚报安全网：只分析 published_at >= --window-start 的未分析帖
                  （晚报窗口 [前一日 00:00, now]；调用方 run_daily.ps1，与 events.py 同窗）。
  --mode backlog  积压消化（默认）：独立计划任务 ai-sentiment-backlog 每 30 分钟跑一次
                  （--max-run 400 --workers 6），消化全部未分析帖。
                  独占 logs\.analyze.lock 互斥锁（TTL 6h；上一轮未结束则本轮直接跳过）。

失败台账 / 断点续跑（建议③）:
  逐帖 commit → 进程中途挂掉，下一轮天然续跑（DB 即检查点，无需额外 checkpoint）。
  失败帖记入 analyze_failures 表：
    - JSON 解析失败（确定性）→ attempts+1，连续 >=3 次判「隔离」（不再进待分析集，
      不再重复烧 GPU）；
    - LLM/环境类失败（vLLM 挂/超时/5xx）→ attempts 清零，下一轮照旧重试；
    - 分析成功 → 同事务删除该帖记录。
  `--show-failed` 查看台账（不跑 LLM、不取锁）；`--retry-failed` 把隔离帖也强制纳入本轮。

用法:
  python pipeline/analyze.py --mode backlog --limit 0 --max-run 400 --workers 6
  python pipeline/analyze.py --mode new --window-hours 6
  python pipeline/analyze.py --mode window --window-start "2026-08-27 00:00:00"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from db import get_conn, log_run, now_iso  # noqa: E402
import llm  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOCK_FILE = ROOT / "logs" / ".analyze.lock"
LOCK_STALE_HOURS = 6.0      # 400 帖/轮最多 ~1h；TTL 仅防崩溃残留（无心跳，见 运维笔记 #36）
MAX_JSON_ATTEMPTS = 3       # JSON 解析连续失败 >= 此次数 → 隔离（--show-failed 查看）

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
  "is_local_issue": true/false/null（该帖反映的事件主体是否发生在太原属地。判据是事件本身的发生地/指向对象，不是发布媒体：仅因本地媒体署名/转发全国或外地新闻（如外地灾害、跨省事故）一律 false；帖子里出现太原地名不代表事件在太原发生；确属太原（含所辖县区）本地事务才 true；**正文没有任何属地线索、无法判断时给 null，不要猜 true**）,
  "summary": "30字以内概括该帖反映的情况（只概括帖子原文实际所述，不得据关键词或推测添加'太原'等属地/地点，原文未提及的一律不写）",
  "owner": "责任主体（该帖反映的问题指向的职能单位/企业/机构，如 市住建局、迎泽区政府、太原地铁、涉事物业公司、某快递公司；指向个人纠纷/泛指网友情绪/原文看不出主体时给空字符串 ''，不要猜）",
  "points": ["最多3条代表性网友观点，每条20字以内"],
  "comment_sentiments": ["与上面热门评论列表按序一一对应的评论情感，每项 pos|neg|neu 三选一（判评论本身表达的情绪，不是帖子整体倾向）；无评论时给空数组 []，列表短于评论数时缺省项按 neu 处理"]
}}"""

# JSON 解析失败时轮内重试的追加指令（模型偶发套话/代码块包裹，降温到 0 再试一次）
RETRY_SUFFIX = (
    "\n\n注意：你上一次的输出无法解析为 JSON。请严格只输出一个 JSON 对象，"
    "不要任何解释、前缀、后缀或代码块围栏。"
)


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


def fetch_unanalyzed(conn, limit: int | None = None, mode: str = "backlog",
                      window_hours: float = 6.0, window_start: str | None = None,
                      include_quarantined: bool = False) -> list:
    """待分析帖子（热度优先）。

    limit <= 0 / None 时不限制条数（不加 LIMIT 子句）。修复事故：此前把
    --limit 0 直接拼成 LIMIT 0 → 返回 0 行 → crawl_full / crawl_incremental /
    run_daily 的 `analyze.py --limit 0`（本意"不限条数"）全部静默分析 0 条，
    08-27 起积压 2648 帖未分析（见 run_log 连续 3 次 "no pending posts"）。

    mode:
      new      只取 collected_at >= now - window_hours（本批新帖；入库统一
               now_iso() 的 "YYYY-MM-DDTHH:MM:SS" 格式，字符串比较安全）。
      window   只取 published_at >= window_start（调用方传 "YYYY-MM-DD HH:MM:SS"，
               与 posts.published_at 存储格式一致）。
      backlog  无时间过滤（消化全部未分析）。
    已隔离帖（analyze_failures.attempts >= MAX_JSON_ATTEMPTS）默认排除；
    include_quarantined=True（--retry-failed）时强制纳入。
    """
    sql = (
        """SELECT p.* FROM posts p
           LEFT JOIN analyses a ON a.post_id = p.id
           LEFT JOIN analyze_failures f ON f.post_id = p.id
           WHERE a.post_id IS NULL AND length(coalesce(p.content,'')) > 0""")
    params: list = []
    # 属地前置（2026-10-22）：is_local=0 的帖不进分析队列。
    # 依据 = posts.is_local（is_shudi_text 物化列，见 pipeline/local_flag.py）。
    # 省下的是实打实的 GPU：改前 15732 条分析里 8214 条（52%）是 is_local_issue=0 的
    # 外地内容，分析完只为了被报告层丢掉。
    # NULL 仍纳入（未回扫的新帖不丢分析机会，保守口径）。
    sql += " AND COALESCE(p.is_local, 1) = 1"
    if not include_quarantined:
        sql += f" AND (f.post_id IS NULL OR f.attempts < {int(MAX_JSON_ATTEMPTS)})"
    if mode == "new":
        since = (datetime.now() - timedelta(hours=float(window_hours))).isoformat(timespec="seconds")
        sql += " AND p.collected_at >= ?"
        params.append(since)
    elif mode == "window":
        if not window_start:
            raise SystemExit("[analyze] --mode window 需要 --window-start 'YYYY-MM-DD HH:MM:SS'")
        sql += " AND p.published_at >= ?"
        params.append(window_start)
    sql += " ORDER BY (p.liked_count + p.comment_count + p.share_count) DESC"
    if limit and limit > 0:
        return conn.execute(sql + " LIMIT ?", params + [limit]).fetchall()
    return conn.execute(sql, params).fetchall()


def fetch_backfill_local(conn, limit: int | None = None,
                         window_start: str | None = None) -> list:
    """回填清单：已分析但 is_local_issue 为 NULL 的帖子（旧数据补判新增的属地字段）。

    复用 analyze_post 全量重跑（LLM 一次调用，顺带刷新其余字段）。
    window_start 可选：只回填 published_at >= 该时间的帖（限定晚报窗，省 GPU）。
    热度降序；limit<=0/None 不限制。
    """
    sql = (
        """SELECT p.* FROM posts p
           JOIN analyses a ON a.post_id = p.id
           WHERE a.is_local_issue IS NULL AND length(coalesce(p.content,'')) > 0
             AND COALESCE(p.is_local, 1) = 1""")
    params: list = []
    if window_start:
        sql += " AND p.published_at >= ?"
        params.append(window_start)
    sql += " ORDER BY (p.liked_count + p.comment_count + p.share_count) DESC"
    if limit and limit > 0:
        return conn.execute(sql + " LIMIT ?", params + [limit]).fetchall()
    return conn.execute(sql, params).fetchall()


def top_comments(conn, post_id: str, n: int = 8) -> list:
    return conn.execute(
        """SELECT id, content, liked_count FROM comments
           WHERE post_id = ? AND length(coalesce(content,'')) > 0
           ORDER BY liked_count DESC LIMIT ?""", (post_id, n)).fetchall()


def _tri_bool(v):
    """LLM 输出的 is_local_issue 三态归一：True/False/None（无法判定→None，报告层按属地保留）。

    兼容模型可能给的：bool、"true"/"false"/"是"/"否"、1/0、"1"/"0"。缺失/无法识别→None。
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("true", "1", "是", "yes", "y"):
        return True
    if s in ("false", "0", "否", "no", "n"):
        return False
    return None


def analyze_post(conn, post) -> tuple[bool, str]:
    """返回 (ok, err)；err ∈ {"", "json:...", "llm:...", "exc:..."}。

    逐帖 commit = 断点续跑检查点；成功时同事务删除该帖的失败台账记录。
    """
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
        ], temperature=0.2, max_tokens=1200)
    except Exception as e:
        print(f"[analyze] {post['id']} LLM 调用失败: {e}")
        return False, f"llm:{e}"[:500]
    data = _extract_json(raw)
    if not data:
        # 轮内重试：追加严格 JSON 指令再试一次（确定性失败也最多只多烧 1 次调用）
        try:
            raw2 = llm.chat([
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg + RETRY_SUFFIX},
            ], temperature=0.0, max_tokens=1200)
            data = _extract_json(raw2)
        except Exception as e:
            print(f"[analyze] {post['id']} JSON 重试时 LLM 调用失败: {e}")
            return False, f"llm:{e}"[:500]
    if not data:
        print(f"[analyze] {post['id']} JSON 解析失败（含轮内重试）: {raw[:120]}")
        return False, f"json:{raw[:200]}"
    loc = _tri_bool(data.get("is_local_issue"))
    # 责任主体（2026-10-27 P2-3）：模型顺带抽取；洗到 30 字防跑飞。
    owner = str(data.get("owner") or "").strip()[:30] or None
    conn.execute(
        """INSERT OR REPLACE INTO analyses(post_id, sentiment, emotions, topic, risk, is_local_issue, summary, points, owner, analyzed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (post["id"], str(data.get("sentiment", "neu"))[:3],
         json.dumps(data.get("emotions", []), ensure_ascii=False),
         str(data.get("topic", "其他"))[:10],
         float(data.get("risk", 0) or 0),
         (None if loc is None else int(loc)),
         str(data.get("summary", ""))[:200],
         json.dumps(data.get("points", []), ensure_ascii=False),
         owner,
         now_iso()),
    )
    # 评论情感落库（2026-10-23）：与 prompt 里的 top_comments 按序一一对应，
    # 模型漏给/给短的按缺省跳过（不猜 neu，缺就是缺，报告层按已判数呈现）。
    # 2026-10-27 P2-2：标 sample_kind='hot' / source='ride' —— top_comments 按点赞取，
    # 属高赞档；与 comment_analyze.py 的抽样批次分开统计，才能看出高赞偏倚。
    cm_sents = data.get("comment_sentiments")
    if isinstance(cm_sents, list) and cms:
        for c, s in zip(cms, cm_sents):
            sv = str(s or "").strip().lower()[:3]
            if sv in ("pos", "neg", "neu"):
                conn.execute(
                    """INSERT INTO comment_sentiments
                           (comment_id, sentiment, analyzed_at, sample_kind, source)
                       VALUES (?,?,?,'hot','ride')
                       ON CONFLICT(comment_id) DO UPDATE SET
                           sentiment = excluded.sentiment,
                           analyzed_at = excluded.analyzed_at,
                           source = excluded.source""", (c["id"], sv, now_iso()))
    conn.execute("DELETE FROM analyze_failures WHERE post_id = ?", (post["id"],))
    conn.commit()
    return True, ""


def _analyze_worker(post) -> tuple[bool, str]:
    """单帖分析 worker：自建独立连接（SQLite 连接不可跨线程共享）。

    并发时主线程连接只用于取待分析清单/记失败台账/写 run_log；每帖的读评论/
    写分析在各自线程连接内完成（WAL + busy_timeout 已启用，写串行化安全）。
    """
    conn = get_conn()
    try:
        return analyze_post(conn, post)
    except Exception as e:
        return False, f"exc:{e}"
    finally:
        conn.close()


def _record_failure(conn, post_id: str, err: str) -> None:
    """失败台账：json 类累计次数（>=MAX_JSON_ATTEMPTS 即隔离）；
    llm/exc 环境类清零（vLLM 故障不应惩罚帖子，下一轮照旧重试）。"""
    if err.startswith("json:"):
        sql = (
            """INSERT INTO analyze_failures(post_id, attempts, last_error, last_attempt_at)
               VALUES (?,?,?,?)
               ON CONFLICT(post_id) DO UPDATE SET
                 attempts = attempts + 1,
                 last_error = excluded.last_error,
                 last_attempt_at = excluded.last_attempt_at""")
        params = (post_id, 1, err[:500], now_iso())
    else:
        sql = (
            """INSERT INTO analyze_failures(post_id, attempts, last_error, last_attempt_at)
               VALUES (?,?,?,?)
               ON CONFLICT(post_id) DO UPDATE SET
                 attempts = 0,
                 last_error = excluded.last_error,
                 last_attempt_at = excluded.last_attempt_at""")
        params = (post_id, 0, err[:500], now_iso())
    conn.execute(sql, params)
    conn.commit()


def show_failed(conn) -> int:
    """只列失败台账（不跑 LLM、不取锁）：隔离帖详情 + 普通失败计数。"""
    rows = conn.execute(
        """SELECT f.post_id, p.platform, p.published_at,
                  (p.liked_count + p.comment_count + p.share_count) AS heat,
                  f.attempts, f.last_error, f.last_attempt_at
           FROM analyze_failures f LEFT JOIN posts p ON p.id = f.post_id
           WHERE f.attempts >= ? ORDER BY f.attempts DESC, heat DESC""",
        (MAX_JSON_ATTEMPTS,)).fetchall()
    total = conn.execute("SELECT count(*) FROM analyze_failures").fetchone()[0]
    print(f"[show-failed] 台账共 {total} 条，其中隔离（attempts>={MAX_JSON_ATTEMPTS}）{len(rows)} 条：")
    for r in rows:
        heat = r["heat"] if r["heat"] is not None else 0
        print(f"  {r['post_id']} ({r['platform']} 热度{heat} 失败{r['attempts']}次 "
              f"last={r['last_attempt_at']}) err={str(r['last_error'])[:80]}")
    if not rows:
        print("  （无隔离帖）")
    log_run(conn, "analyze", f"show-failed quarantined={len(rows)} total={total}")
    return 0


def _lock_pid_alive() -> bool | None:
    """锁文件里 pid 的存活判定（2026-12-03）。

    为什么要它：TTL 6h 只管「写太久」，不管「进程死没死」。实测 10:59:39 pid=67388 起跑的
    backlog 崩了/被杀了，锁留到现在 3.4h，14:00 的 backlog 任务与手工补跑全被 `exit 3` 挡掉，
    最长要白等 2.6h —— 静默饿死的典型形态。crawl 锁早有 `lock_owner_alive`，这里补上同款。
    返回 True=活着 / False=已死 / None=读不到（按原 TTL 逻辑处理）。
    """
    try:
        txt = LOCK_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"pid=(\d+)", txt or "")
    if not m:
        return None
    pid = int(m.group(1))
    if pid == os.getpid():
        return False   # 自己上一轮没释放（不该发生），按残留处理
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return str(pid) in (out.stdout or "")


def _acquire_lock() -> None:
    """backlog 模式互斥锁：同 crawl 锁同款（mtime TTL，无心跳——单轮远短于 TTL）。
    锁未过期 → exit 3（与 crawl 锁约定一致，调用方按非零退出处理即可）。
    2026-12-03 增：锁里 pid 已不在 → 直接视为崩溃残留覆盖，不再干等 TTL。"""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        try:
            age_h = (time.time() - LOCK_FILE.stat().st_mtime) / 3600.0
        except OSError:
            age_h = 0.0
        try:
            content = LOCK_FILE.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""
        alive = None if content.lstrip().startswith("released") else _lock_pid_alive()
        # 刚写的锁不抢：tasklist 读取/进程刚 fork 的极短窗口里可能查不到 pid，
        # 宁可让这一轮等 3 分钟，也不要两个 backlog 同时写库。
        if content.lstrip().startswith("released"):
            print("[lock] .analyze.lock 标记为 released（上一轮已释放但删不掉），直接接管")
        elif alive is False and age_h * 60 >= 3:
            print(f"[lock] .analyze.lock 持有进程已退出（{age_h:.1f}h 前写入），视为崩溃残留并覆盖")
        elif age_h < LOCK_STALE_HOURS:
            sys.stderr.write(
                f"[lock] 已有积压消化在运行（.analyze.lock {age_h:.1f}h 前写入），本次跳过。\n")
            sys.exit(3)
        else:
            print(f"[lock] .analyze.lock 已 {age_h:.1f}h（> {LOCK_STALE_HOURS:g}h），"
                  f"视为崩溃残留并覆盖")
    LOCK_FILE.write_text(
        f"pid={os.getpid()} label=analyze-backlog "
        f"started={datetime.now():%Y-%m-%d %H:%M:%S}\n",
        encoding="utf-8")


def _release_lock() -> None:
    """释放锁。**这台机器上删除文件会静默失败**（unlink/os.remove 不报错但文件仍在，
    2026-12-03 实测：写正常、删不动，疑似安全软件防删除），所以不能只靠 unlink：
    删不掉就把锁内容改写成 `released`，下一次取锁见到该标记立即接管。"""
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass  # 已被覆盖/手工删除：幂等，不报错
    if LOCK_FILE.exists():
        try:
            LOCK_FILE.write_text(f"released pid={os.getpid()}\n", encoding="utf-8")
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(
        description="舆情情感分析（vLLM）：模式 new=本批新帖 / window=晚报窗口 / backlog=积压消化")
    ap.add_argument("--mode", choices=["new", "backlog", "window"], default="backlog",
                    help="new=仅本批新帖（--window-hours 窗，批次调用）/ "
                         "window=仅 published_at>=--window-start（晚报安全网）/ "
                         "backlog=积压消化（默认，独立后台任务，持 .analyze.lock）")
    ap.add_argument("--window-hours", type=float, default=6.0,
                    help="--mode new 的采集窗（小时）：只分析 collected_at >= now-Nh 的未分析帖")
    ap.add_argument("--window-start", type=str, default=None,
                    help="--mode window 的窗口起点 'YYYY-MM-DD HH:MM:SS'（按 published_at）")
    ap.add_argument("--limit", type=int, default=60,
                    help="本次最多分析帖子数（热度优先）；0=不限条数（受 --max-run 兜底）")
    ap.add_argument("--max-run", type=int, default=500,
                    help="--limit 0（不限条数）时的单次运行上限：防止无人值守单轮跑数小时；"
                         "默认 500，按需调大/调小")
    ap.add_argument("--workers", type=int, default=4,
                    help="并发 worker 数（本地 vLLM 支持并发批处理；默认 4，可 6~8）")
    ap.add_argument("--retry-failed", action="store_true",
                    help="把已隔离（JSON 连续解析失败 >=3 次）的帖子也强制纳入本轮；成功即移出台账")
    ap.add_argument("--show-failed", action="store_true",
                    help="只列出失败台账（不跑 LLM、不取锁）")
    ap.add_argument("--backfill-local", action="store_true",
                    help="回填模式：只重跑「已分析但 is_local_issue 为 NULL」的旧帖"
                         "（补判新增的属地发生地字段；可配 --window-start 限定晚报窗）")
    args = ap.parse_args()

    effective = args.limit if args.limit and args.limit > 0 else args.max_run
    workers = max(1, args.workers)
    conn = get_conn()
    try:
        if args.show_failed:
            return show_failed(conn)

        take_lock = args.mode == "backlog" and not args.backfill_local
        if take_lock:
            _acquire_lock()
        try:
            if args.backfill_local:
                posts = fetch_backfill_local(conn, effective, window_start=args.window_start)
                step = "backfill-local"
            else:
                posts = fetch_unanalyzed(conn, effective, mode=args.mode,
                                         window_hours=args.window_hours,
                                         window_start=args.window_start,
                                         include_quarantined=args.retry_failed)
                step = f"mode={args.mode}"
            # 属地前置挡下的待分析帖数（观测用：这些帖留在库里但不再烧 GPU）
            skipped_nonlocal = conn.execute(
                """SELECT count(*) FROM posts p
                   LEFT JOIN analyses a ON a.post_id = p.id
                   WHERE a.post_id IS NULL AND p.is_local = 0
                     AND length(coalesce(p.content,'')) > 0""").fetchone()[0]
            if not posts:
                print(f"[analyze] 没有待分析帖子（{step}，属地前置跳过 {skipped_nonlocal} 条非属地）")
                log_run(conn, "analyze",
                        f"{step} no pending posts skipped_nonlocal={skipped_nonlocal}")
                return 0
            if skipped_nonlocal:
                print(f"[analyze] 属地前置：{skipped_nonlocal} 条非属地帖不进入分析队列")

            # 提前确保 vLLM 就绪一次，避免并发 worker 各自触发唤醒/轮询
            try:
                llm.ensure_vllm()
            except Exception as e:
                print(f"[analyze] vLLM 未就绪: {e}")

            ok = fail = fail_json = fail_llm = 0
            done = 0
            t0 = time.time()
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(_analyze_worker, p): p for p in posts}
                for fut in as_completed(futs):
                    done += 1
                    post = futs[fut]
                    try:
                        is_ok, err = fut.result()
                    except Exception as e:
                        is_ok, err = False, f"exc:{e}"
                    if is_ok:
                        ok += 1
                    else:
                        fail += 1
                        if err.startswith("json:"):
                            fail_json += 1
                        else:
                            fail_llm += 1
                        _record_failure(conn, post["id"], err)
                    if done == 1 or done % 10 == 0 or done == len(futs):
                        print(f"[analyze] {done}/{len(futs)}")
            elapsed = int(time.time() - t0)
            remain = conn.execute(
                """SELECT count(*) FROM posts p
                   LEFT JOIN analyses a ON a.post_id = p.id
                   WHERE a.post_id IS NULL AND COALESCE(p.is_local, 1) = 1""").fetchone()[0]
            quarantined = conn.execute(
                "SELECT count(*) FROM analyze_failures WHERE attempts >= ?",
                (MAX_JSON_ATTEMPTS,)).fetchone()[0]
            detail = (f"{step} ok={ok} fail_json={fail_json} fail_llm={fail_llm} "
                      f"workers={workers} elapsed={elapsed}s remain={remain} "
                      f"quarantined={quarantined} skipped_nonlocal={skipped_nonlocal}")
            log_run(conn, "analyze", detail)
            print(f"[done] {detail}")
            return 0 if ok > 0 or fail == 0 else 1
        finally:
            if take_lock:
                _release_lock()
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
