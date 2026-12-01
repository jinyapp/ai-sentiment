"""B.1 风控统一改造验证（熔断 + 评论/搜索解耦 + 节流真源）。

跑法（务必用项目 venv）：
    .venv\\Scripts\\python.exe scripts\\verify_risk_control.py
全部用例在临时目录里跑：改写 collect_social.ROOT / RISK_COOLDOWN_FILE /
risk_control.ROOT 与 breaker 状态文件，**不碰真实 logs/、不碰真实 DB、不起真实子进程**
（subprocess.run 被替换为假 MediaCrawler：按脚本设定往日志里写风控标记）。
厂商 vendor/MediaCrawler 的 core.py 需要 playwright 依赖，本脚本只做 AST 结构断言。
退出码 0 = 全过。
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time as _time
from datetime import datetime, timedelta
from pathlib import Path

_REAL_RUN = subprocess.run  # 第 9 节要用真子进程，先存住（第 4/5 节会劫持 subprocess.run）

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401,E402
import risk_control as rc_ctl  # noqa: E402
import collect_social as cs  # noqa: E402
import crawl_common as cc  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond, extra: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  PASS " if cond else "  FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


# ---------------- 假子进程 / 沙箱环境 ----------------

class FakeRun:
    """假 subprocess.run：按 script 决定本片日志内容与退出码。"""

    def __init__(self, script: dict, tmp: Path):
        self.script = script        # {片序号(1-based): {"marker": str|None, "rc": int}}
        self.tmp = tmp
        self.calls: list[dict] = []

    def __call__(self, cmd, cwd=None, stdout=None, stderr=None, timeout=None, env=None):
        self.calls.append({"cmd": list(cmd), "timeout": timeout, "env": dict(env or {})})
        idx = len(self.calls)
        spec = self.script.get(idx, {})
        pf = cmd[cmd.index("--platform") + 1]
        mode = cmd[cmd.index("--type") + 1]
        prefix = "detail" if mode == "detail" else "crawl"
        # 真实实现每片都先写段头（last_risk_marker 靠它切分本片日志），干净片也要写
        if stdout is not None:
            stdout.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} {prefix} {pf} =====\n")
            stdout.flush()
        if spec.get("sleep"):
            _time.sleep(float(spec["sleep"]))   # 模拟慢片：验证墙钟预算到点真会放弃剩余片
        if spec.get("raise_timeout"):
            if stdout is not None:
                stdout.write(f"===== {datetime.now():%Y-%m-%d %H:%M:%S} "
                             f"{prefix} {pf} TIMEOUT killed =====\n")
                stdout.flush()
            raise cs.subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 1)
        if stdout is not None and spec.get("marker"):
            stdout.write(f"MediaCrawler ERROR something: {spec['marker']}\n")
            stdout.flush()

        class R:
            returncode = spec.get("rc", 0)
        return R()


class Sandbox:
    """把 collect_social / risk_control 的路径与状态全部挪到临时目录。"""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="b1verify_"))
        (self.tmp / "logs").mkdir(parents=True)
        self._orig = (cs.ROOT, cs.RISK_COOLDOWN_FILE, rc_ctl.ROOT)
        cs.ROOT = self.tmp
        cs.RISK_COOLDOWN_FILE = self.tmp / "logs" / "risk_cooldown.json"
        rc_ctl.ROOT = self.tmp
        rc_ctl._breaker = rc_ctl.Breaker(persist=True)

    def close(self):
        cs.ROOT, cs.RISK_COOLDOWN_FILE, rc_ctl.ROOT = self._orig
        rc_ctl._breaker = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cooldown(self) -> dict:
        try:
            return json.loads(cs.RISK_COOLDOWN_FILE.read_text(encoding="utf-8"))
        except OSError:
            return {}


def with_script(sb: Sandbox, script: dict) -> FakeRun:
    fake = FakeRun(script, sb.tmp)
    cs.subprocess.run = fake  # type: ignore[attr-defined]
    return fake


def main() -> int:
    print("== 1. 配置真源 config/risk.yaml ==")
    cfg = rc_ctl.cfg()
    check("risk.yaml 可读且为 dict", isinstance(cfg, dict) and bool(cfg))
    for sec in ("throttle", "breaker", "comments", "observe"):
        check(f"{sec} 段存在（yaml 与 DEFAULTS 合并）", isinstance(cfg.get(sec), dict) and cfg[sec])
    yml_keys = set()
    try:
        import yaml
        raw = yaml.safe_load((ROOT / "config" / "risk.yaml").read_text(encoding="utf-8")) or {}
        for sec, v in raw.items():
            for k in (v or {}):
                yml_keys.add(f"{sec}.{k}")
    except Exception as e:  # noqa: BLE001
        check("risk.yaml 解析", False, str(e))
    flat = {f"{s}.{k}" for s, v in rc_ctl.DEFAULTS.items() for k in v}
    check("yaml 键都在 DEFAULTS 里（无漂移拼写）", yml_keys <= flat, str(sorted(yml_keys - flat)))

    print("\n== 2. 节流 env 注入 ==")
    e_on = rc_ctl.mc_env(enable_comments=True)
    e_off = rc_ctl.mc_env(enable_comments=False)
    check("MC_CRAWLER_MAX_SLEEP_SEC = yaml 值",
          e_on["MC_CRAWLER_MAX_SLEEP_SEC"] == str(cfg["throttle"]["crawl_max_sleep_sec"]))
    check("MC_MAX_CONCURRENCY_NUM 存在", "MC_MAX_CONCURRENCY_NUM" in e_on)
    check("MC_RISK_BREAK_LIMIT 传给厂商", e_on.get("MC_RISK_BREAK_LIMIT") ==
          str(cfg["breaker"]["mc_keyword_break_limit"]))
    check("enable_comments=False → MC_ENABLE_GET_COMMENTS=0",
          e_off.get("MC_ENABLE_GET_COMMENTS") == "0")
    check("enable_comments=True → 不下关评论开关",
          "MC_ENABLE_GET_COMMENTS" not in e_on)

    print("\n== 3. Breaker 判定 ==")
    sb = Sandbox()
    try:
        b = rc_ctl.breaker()
        check("trip_after_chunks=2 → 第 1 次不熔断",
              b.record("wb", "search", "461", skipped_chunks=4).get("tripped") is False)
        st = b.record("wb", "search", "461", skipped_chunks=3)
        check("连续 2 片 → 熔断", st.get("tripped") is True)
        check("熔断落盘状态文件", (sb.tmp / "logs" / "risk_breaker.json").exists())
        hist = (b.status("wb", "search").get("trip_log") or [])
        check("trip_log 记 skipped_chunks", hist and hist[-1]["skipped_chunks"] == 3)
        check("recent_trips 能看到本轮熔断",
              any(t["platform"] == "wb" and t["phase"] == "search" for t in b.recent_trips(1)))
        b.begin_run("wb", "search")
        check("begin_run 清 trip 闩（跨轮不永久停摆）",
              b.status("wb", "search").get("tripped") is False)
        check("begin_run 保留连击计数", b.status("wb", "search").get("consec") == 2)
        check("保留计数后下一次失败即熔断", b.record("wb", "search", "461").get("tripped") is True)
        check("干净片把连击清零",
              (b.record("wb", "search", None), b.status("wb", "search").get("consec") == 0)[1])
        check("硬标记 216 一片即熔断",
              b.record("xhs", "search", "216").get("tripped") is True)
        check("硬标记 登录已过期 一片即熔断",
              b.record("dy", "search", "登录已过期").get("tripped") is True)
        check("classify_marker 分级",
              rc_ctl.classify_marker("461") == "soft"
              and rc_ctl.classify_marker("216") == "hard"
              and rc_ctl.classify_marker(None) is None)
        check("chunk_items 12 词/片 → 53 词切 5 片",
              [len(c) for c in rc_ctl.chunk_items(list(range(53)), 12)] == [12, 12, 12, 12, 5])
        check("chunk_items size<=0 不分片",
              len(rc_ctl.chunk_items(list(range(53)), 0)) == 1)

        print("\n== 4. crawl() 分片 + 熔断（假子进程）==")
        kws = [f"词{i}" for i in range(53)]
        fake = with_script(sb, {})
        st: dict = {}
        rc = cs.crawl("wb", kws, max_comments=0, stats_out=st)
        check("全绿：rc=0", rc == 0, str(rc))
        check("全绿：53 词切成 5 片全跑完",
              (st["chunks_total"], st["chunks_done"], st["chunks_skipped"]) == (5, 5, 0), str(st))
        check("全绿：启动 5 次子进程", len(fake.calls) == 5)
        check("每片 --keywords 只带本片 12 词",
              len(fake.calls[0]["cmd"][fake.calls[0]["cmd"].index("--keywords") + 1].split(",")) == 12)
        check("搜索批关评论：--max_comments_count_singlenotes 0",
              "--max_comments_count_singlenotes" in fake.calls[0]["cmd"]
              and fake.calls[0]["cmd"][fake.calls[0]["cmd"].index("--max_comments_count_singlenotes") + 1] == "0")
        check("搜索批注入 MC_ENABLE_GET_COMMENTS=0",
              fake.calls[0]["env"].get("MC_ENABLE_GET_COMMENTS") == "0")
        check("CDP 开启时 env 里有 MC_ENABLE_CDP_MODE（回归：未被 env.update 覆盖掉）",
              fake.calls[0]["env"].get("MC_ENABLE_CDP_MODE") == "1" if cs.CDP["enabled"] else True)

        rc_ctl.breaker().reset("wb", "search")
        fake = with_script(sb, {1: {"marker": "461"}, 2: {"marker": "blocked"}})
        st = {}
        rc = cs.crawl("wb", kws, max_comments=0, stats_out=st)
        check("连续 2 片风控 → 熔断，只跑 2 片",
              (st["chunks_done"], st["chunks_skipped"], st["breaker_tripped"]) == (2, 3, True), str(st))
        check("熔断后不再起子进程", len(fake.calls) == 2)
        check("熔断写了自适应冷却", "wb" in sb.cooldown(), str(sb.cooldown()))
        check("标记进了 stats（简报可见）", st["markers"] == ["461", "blocked"], str(st["markers"]))

        rc_ctl.breaker().reset("xhs", "search")
        fake = with_script(sb, {1: {"marker": "登录已过期"}})
        st = {}
        cs.crawl("xhs", kws, max_comments=0, stats_out=st)
        check("硬标记一片即熔断（不重试）",
              (st["chunks_done"], st["breaker_tripped"]) == (1, True), str(st))

        rc_ctl.breaker().reset("dy", "search")
        fake = with_script(sb, {1: {"raise_timeout": True}, 2: {"raise_timeout": True}})
        st = {}
        rc = cs.crawl("dy", kws, max_comments=0, stats_out=st)
        check("片超时按 -1 记失败", rc == -1, str(rc))
        check("片超时计入连击 → 2 片后熔断",
              (st["chunks_done"], st["breaker_tripped"], st["markers"]) == (2, True, ["timeout", "timeout"]),
              str(st))
        check("单片超时受 chunk_timeout_min 约束（默认 45min）",
              abs(fake.calls[0]["timeout"] - 45 * 60) < 2, str(fake.calls[0]["timeout"]))

        rc_ctl.breaker().reset("wb", "search")
        sb2_cool = {"wb": {"until": (datetime.now() + timedelta(hours=2)).timestamp(),
                           "marker": "461", "set_at": "now"}}
        cs.RISK_COOLDOWN_FILE.write_text(json.dumps(sb2_cool), encoding="utf-8")
        fake = with_script(sb, {})
        st = {}
        rc = cs.crawl("wb", kws, max_comments=0, stats_out=st)
        check("冷却中整平台跳过 → rc=4 且零子进程", rc == 4 and len(fake.calls) == 0, str((rc, len(fake.calls))))
        cs.RISK_COOLDOWN_FILE.unlink(missing_ok=True)

        # 平台预算：预算 3s、每片耗时 5s → 第 1 片跑完即视为耗尽，放弃剩余 4 片
        rc_ctl.breaker().reset("wb", "search")
        orig_section = rc_ctl.section
        orig_sleep = rc_ctl.inter_run_sleep

        def fake_section(name, profile=None, _o=orig_section):
            d = dict(_o(name, profile))
            if name == "breaker":
                d["platform_budget_min"] = 0.05
                d["chunk_timeout_min"] = 100
            return d
        rc_ctl.section = fake_section          # type: ignore[assignment]
        rc_ctl.inter_run_sleep = lambda *a, **k: None  # type: ignore[assignment]
        try:
            fake = with_script(sb, {1: {"sleep": 5}, 2: {"sleep": 5}})
            st = {}
            cs.crawl("wb", kws, max_comments=0, stats_out=st)
            check("平台预算到点：跑 1 片后放弃剩余（已采数据不丢）",
                  (st["chunks_done"], st["chunks_skipped"], st["budget_hit"]) == (1, 4, True),
                  str(st))
        finally:
            rc_ctl.section = orig_section      # type: ignore[assignment]
            rc_ctl.inter_run_sleep = orig_sleep  # type: ignore[assignment]

        print("\n== 5. crawl_by_ids 分片熔断（评论通道）==")
        rc_ctl.breaker().reset("wb", "detail")
        # 分片数按配置现算（2026-11-09：detail_chunk_size 50→20，写死会假失败）；
        # 同时把片间停顿置 0 —— 真配 90s 时 6 片要跑 7 分钟，停顿逻辑另在 5b 测。
        orig_section = rc_ctl.section
        # 2026-11-16：detail 通道改用 PROFILES["detail"]，跨片 inter_run_sleep 涨到 60~90s，
        # 120 条 10 片的真等待会超过 10min。本节只验分片/熔断，跨片睡眠一律跳过（5b 另测）。
        orig_irs = rc_ctl.inter_run_sleep
        rc_ctl.inter_run_sleep = lambda *a, **k: None  # type: ignore[assignment]

        def _fake_section_detail(name, profile=None, _o=orig_section):
            d = dict(_o(name, profile))
            if name == "breaker":
                d["detail_gap_sec"] = 0
            return d

        rc_ctl.section = _fake_section_detail  # type: ignore[assignment]
        csz = int(orig_section("breaker").get("detail_chunk_size", 20) or 20)
        n_chunks = -(-120 // csz)
        _log_size = 0   # 5b 的日志回滚基准，提前定义防 finally 未绑定
        try:
            fake = with_script(sb, {1: {"marker": "blocked"}, 2: {"marker": "blocked"}})
            st = {}
            ids = [f"id{i}" for i in range(120)]
            rc = cs.crawl_by_ids("wb", ids, max_comments=10, stats_out=st, budget_min=90)
            check(f"detail 120 条 → {n_chunks} 片（detail_chunk_size={csz}）",
                  st["chunks_total"] == n_chunks, str(st))
            check("detail 连续 2 片风控 → 熔断跳过剩余片",
                  (st["chunks_done"], st["chunks_skipped"], st["breaker_tripped"])
                  == (2, n_chunks - 2, True), str(st))
            check("detail 熔断也写冷却", "wb" in sb.cooldown())
            det_log = sb.tmp / "logs" / "wb_crawl_detail.log"
            check("detail 段头为 `detail wb =====`（旧 x50 写法让 last_risk_marker 匹配不到分隔符，"
                  "会退化成扫全历史永久误报）",
                  det_log.exists() and "detail wb =====" in det_log.read_text(encoding="utf-8", errors="replace"))

            # 5b. 片间停顿生效：3 片 → 2 次停顿（用 0.05s 代替 90s，只验证「是否真睡」）
            print("\n== 5b. detail 片间停顿（错峰）==")
            rc_ctl.breaker().reset("wb", "detail")
            cs.RISK_COOLDOWN_FILE.unlink(missing_ok=True)
            _log_size = det_log.stat().st_size if det_log.exists() else 0

            def _fake_section_gap(name, profile=None, _o=orig_section):
                d = dict(_o(name, profile))
                if name == "breaker":
                    d["detail_gap_sec"] = 0.05
                return d

            rc_ctl.section = _fake_section_gap  # type: ignore[assignment]
            with_script(sb, {})
            st2 = {}
            t0 = _time.monotonic()
            cs.crawl_by_ids("wb", [f"g{i}" for i in range(60)], max_comments=10,
                            stats_out=st2, budget_min=90)
            elapsed = _time.monotonic() - t0
            # 片数按 detail 档案现算（2026-11-16：detail_chunk_size 20→12，写死 3 片会假失败）
            csz2 = int(orig_section("breaker", "detail").get("detail_chunk_size", 12) or 12)
            n2 = -(-60 // csz2)
            check(f"60 条 → {n2} 片 → 停顿 {n2 - 1} 次"
                  f"（实测 {elapsed:.2f}s ≥ {0.05 * (n2 - 1):.2f}s）",
                  st2["chunks_total"] == n2 and elapsed >= 0.05 * (n2 - 1),
                  f"{st2} elapsed={elapsed:.2f}")
        finally:
            rc_ctl.section = orig_section  # type: ignore[assignment]
            rc_ctl.inter_run_sleep = orig_irs  # type: ignore[assignment]
            # 5b 往同一个 detail 日志追加了段头，会让下面的 last_risk_marker 取到无标记的
            # 最后一段，故回滚到 5 段结束时的长度。
            if det_log.exists() and _log_size:
                with open(det_log, "r+b") as fh:
                    fh.truncate(_log_size)
        check("detail 本片标记可定位", cs.last_risk_marker("wb", prefix="detail") == "blocked")

        print("\n== 6. 评论补齐目标选择（隔离 DB，真 schema）==")
        import comment_backfill as cb
        import db as dbmod
        dbmod.DB_PATH = sb.tmp / "t.db"          # 隔离副本，绝不碰真实库
        conn = dbmod.get_conn()
        rows = [("wb:1", "wb", "u1", 5, 3), ("wb:2", "wb", "u2", 50, 1),
                ("wb:3", "wb", "u3", 999, 0), ("wb:9", "wb", "u9", 8888, 9),
                ("xhs:1", "xhs", None, 20, 5), ("xhs:2", "xhs", "http://x/2", 30, 2),
                ("dy:1", "dy", "d1", 10, 7)]
        for pid, pf, url, liked, cc_ in rows:
            conn.execute(
                "INSERT INTO posts (id,platform,url,content,liked_count,comment_count,"
                "share_count,published_at,collected_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (pid, pf, url, "正文" + pid, liked, cc_, 0, "2026-09-02 10:00:00",
                 "2026-09-03 01:00:00"))
        conn.commit()
        cand = [r[0] for r in rows if r[0] != "wb:9"]     # wb:9 = 不在本批候选里
        tgt = cb.select_targets(conn, cand, ["wb", "xhs", "dy"], per_platform=10,
                                min_comment_count=1)

        def _flat(b: dict) -> list[str]:
            """双档结构（2026-11-09 P2-4）拍平成有序列表：premium 在前、normal 在后。"""
            return [*b.get("premium", []), *b.get("normal", [])]

        check("零评论帖被排除（wb:3 comment_count=0）", "3" not in _flat(tgt.get("wb", {})), str(tgt))
        check("热度降序：wb 首位是热帖 2", _flat(tgt.get("wb", {}))[:1] == ["2"],
              str(_flat(tgt.get("wb", {}))))
        check("xhs 缺 URL 帖被跳过", _flat(tgt.get("xhs", {})) == ["http://x/2"], str(tgt.get("xhs")))
        check("不在本批候选集的帖不会被选（wb:9 热度最高但排除）",
              "9" not in _flat(tgt.get("wb", {})) and _flat(tgt.get("dy", {})) == ["1"], str(tgt))
        tgt2 = cb.select_targets(conn, cand, ["wb"], per_platform=1)
        check("per_platform 上限生效", len(_flat(tgt2.get("wb", {}))) == 1, str(tgt2))
        check("空候选 → 空结果", cb.select_targets(conn, [], ["wb"], per_platform=5) == {})

        print("\n== 7. 简报渲染（分片/熔断/评论补齐）==")
        cs.ROOT, rc_ctl.ROOT = sb.tmp, sb.tmp
        crawl_stats = {"wb": {"rc": 0, "new_posts": 12, "new_comments": 0,
                              "chunks_total": 5, "chunks_done": 2, "chunks_skipped": 3,
                              "markers": ["461", "blocked"], "breaker_tripped": True},
                       "xhs": {"rc": 4, "new_posts": 0, "new_comments": 0},
                       "wb_t3": {"rc": 0, "new_posts": 3, "new_comments": 0, "topics": 25}}
        comment_stats = {"wb": {"ids": 80, "rc": 0, "new_posts": 0, "new_comments": 210,
                                "chunks_total": 2, "chunks_done": 1, "chunks_skipped": 1,
                                "markers": ["blocked"], "breaker_tripped": True},
                         "xhs": {"ids": 20, "rc": 0, "new_posts": 0, "new_comments": 0,
                                 "budget_hit": True, "chunks_total": 0, "chunks_done": 0}}
        hot_stats = {"dy": {"ids": 30, "rc": 0, "new_posts": 1, "new_comments": 40,
                            "chunks_total": 1, "chunks_done": 1, "chunks_skipped": 0}}
        md = cc.build_batch_brief(conn, "full", datetime(2026, 9, 3), datetime(2026, 9, 3, 6),
                                  crawl_stats, {"kept": 12, "dropped_window": 3,
                                                "dropped_filter": 1},
                                  hot_stats, None, events=[], comment_stats=comment_stats)
        check("简报含评论补齐章节", "## 评论补齐" in md)
        check("简报含熔断标注", "已熔断" in md and "[风控]" in md, md[:400])
        check("简报含分片计数 2/5", "2/5 片" in md)
        check("T3 无分片信息渲染为 -", "| - | 3 |" in md or "wb_t3" not in md)
        check("预算到点在评论表标注", "阶段预算到点" in md)
        check("热帖刷新表含分片列", "1/1 片" in md)
        check("旧口径（comment_stats=None）不渲染补齐章节",
              "## 评论补齐" not in cc.build_batch_brief(
                  conn, "15", datetime(2026, 9, 3), datetime(2026, 9, 3, 15),
                  {"wb": {"rc": 0, "new_posts": 1, "new_comments": 5}},
                  {"kept": 1, "dropped_window": 0, "dropped_filter": 0}, {}, None,
                  events=[]))
        conn.close()
    finally:
        sb.close()

    print("\n== 8. 厂商补丁结构断言（AST）==")
    vendor = ROOT / "vendor" / "MediaCrawler"
    checks = {
        "media_platform/weibo/core.py": ["kw_breaker", "KeywordBreaker", "kw_failed"],
        "media_platform/xhs/core.py": ["kw_breaker", "KeywordBreaker", "kw_failed",
                                       "get_comments"],
        "media_platform/douyin/core.py": ["kw_breaker", "KeywordBreaker", "kw_failed"],
        "tools/risk_guard.py": ["class KeywordBreaker"],
    }
    for rel, needles in checks.items():
        p = vendor / rel
        text = p.read_text(encoding="utf-8")
        ok = all(n in text for n in needles)
        check(f"{rel} 含补丁标记", ok, str([n for n in needles if n not in text]))
        try:
            ast.parse(text)
            check(f"{rel} AST 可解析", True)
        except SyntaxError as e:
            check(f"{rel} AST 可解析", False, str(e))
    bc = (vendor / "config" / "base_config.py").read_text(encoding="utf-8")
    check("base_config: ENABLE_GET_COMMENTS 读 env", 'os.getenv("MC_ENABLE_GET_COMMENTS"' in bc)
    check("base_config: CRAWLER_MAX_SLEEP_SEC 读 env", 'os.getenv("MC_CRAWLER_MAX_SLEEP_SEC"' in bc)
    check("base_config: MAX_CONCURRENCY_NUM 读 env", 'os.getenv("MC_MAX_CONCURRENCY_NUM"' in bc)
    ast.parse(bc)

    print("\n== 9. 厂商 env 覆盖真的生效（子进程 + 文件中转，沙箱禁管道）==")
    out_file = Path(tempfile.mkdtemp(prefix="b1env_")) / "out.json"
    child = Path(tempfile.mkdtemp(prefix="b1env_")) / "child.py"
    child.write_text(
        "import json,os,sys\n"
        f"sys.path.insert(0, {str(vendor)!r})\n"
        "import config\n"
        "d={'sleep':config.CRAWLER_MAX_SLEEP_SEC,'conc':config.MAX_CONCURRENCY_NUM,"
        "'com':config.ENABLE_GET_COMMENTS}\n"
        f"open({str(out_file)!r},'w',encoding='utf-8').write(json.dumps(d))\n",
        encoding="utf-8")
    env = os.environ.copy()
    env.update({"MC_CRAWLER_MAX_SLEEP_SEC": "9", "MC_MAX_CONCURRENCY_NUM": "3",
                "MC_ENABLE_GET_COMMENTS": "0"})
    with open(out_file.with_suffix(".err"), "w", encoding="utf-8") as ef:
        r = subprocess_run_probe([sys.executable, str(child)], env=env, errfile=ef)
    got = {}
    if out_file.exists():
        try:
            got = json.loads(out_file.read_text(encoding="utf-8"))
        except ValueError:
            got = {}
    check(f"厂商 config 按 env 覆盖生效 rc={r}",
          got.get("sleep") == 9 and got.get("conc") == 3 and got.get("com") is False, str(got))
    env2 = os.environ.copy()
    for k in ("MC_CRAWLER_MAX_SLEEP_SEC", "MC_MAX_CONCURRENCY_NUM", "MC_ENABLE_GET_COMMENTS"):
        env2.pop(k, None)
    out_file.unlink(missing_ok=True)
    with open(out_file.with_suffix(".err2"), "w", encoding="utf-8") as ef:
        subprocess_run_probe([sys.executable, str(child)], env=env2, errfile=ef)
    got2 = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {}
    check("无 env 时保持厂商默认（sleep=5/并发=1/评论开）",
          got2.get("sleep") == 5 and got2.get("conc") == 1 and got2.get("com") is True, str(got2))

    print(f"\n=== 结果：{len(PASS)} PASS / {len(FAIL)} FAIL ===")
    if FAIL:
        for f in FAIL:
            print("  FAILED:", f)
        return 1
    return 0


def subprocess_run_probe(cmd, env, errfile):
    """沙箱友好子进程（stdout/stderr 走文件，不用管道）。用未被劫持的真 run。"""
    try:
        return _REAL_RUN(cmd, stdout=errfile, stderr=subprocess.STDOUT,
                         timeout=120, env=env).returncode
    except Exception as e:  # noqa: BLE001
        errfile.write(f"probe error: {e}\n")
        return -99


if __name__ == "__main__":
    sys.exit(main())
