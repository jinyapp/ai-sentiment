"""风控统一策略层（B.1，2026-09-02）：请求节流真源 + 失败熔断 + 评论/搜索解耦开关。

三件事对症 09-02 事故（运维笔记 #56：零评论重试风暴 + xhs 遇 461 直接 break 整轮关键词
→ 属地词批拖成 6h → 旧硬顶击杀 → 当日全量简报整丢）：

1. **节流统一**：`mc_env()` 产出注入 MediaCrawler 子进程的环境变量
   （`MC_CRAWLER_MAX_SLEEP_SEC` / `MC_MAX_CONCURRENCY_NUM` / `MC_ENABLE_GET_COMMENTS`），
   全部来自 `config/risk.yaml`；厂商 `config/base_config.py` 里不再手改数值
   （补丁见 patches/media_crawler_risk_control.md）。`inter_run_sleep()` 管两次进程之间。
2. **熔断**：`Breaker` 记录「同平台同阶段连续多少片命中风控标记」，达到阈值即 trip →
   调用方跳过该平台剩余词/剩余 ID 片，并由 collect_social 写自适应冷却。
   状态落 `logs/risk_breaker.json`，health_check 据此告警（`recent_trips()`）。
3. **评论/搜索解耦**：`comments.decoupled` 决定搜索批是否 `max_comments=0`（只采帖），
   评论由 `crawl_full/crawl_incremental` 的「评论补齐批」（detail 直采、独立预算）负责。
   置 false 一行回滚旧行为，无需改代码。

依赖方向：本模块只读配置 + 写自己的状态文件，**不 import collect_social / crawl_common**
（二者反向 import 本模块，避免循环）。冷却仍归 collect_social 管（`logs/risk_cooldown.json`），
本模块只负责「该不该熔断」的判定与记账。
"""
from __future__ import annotations

import json
import os
import random
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
RISK_YAML = ROOT / "config" / "risk.yaml"

# ---- 风控标记分级（与 collect_social._RISK_MARKERS / crawl_common._BRIEF_RISK_MARKERS 同词表） ----
HARD_MARKERS = ("登录已过期", "216")       # 登录失效 / 账号级重风控 → 一片即熔断，重试只会加速封号
SOFT_MARKERS = ("461", "blocked", "captcha", "datafetcherror")  # 端点级风控 / 抓取异常
ALL_MARKERS = HARD_MARKERS + SOFT_MARKERS


def classify_marker(marker: str | None) -> str | None:
    """'hard'（登录/账号级） | 'soft'（端点级） | None（未见标记）。"""
    if not marker:
        return None
    m = marker.lower()
    for h in HARD_MARKERS:
        if h.lower() in m:
            return "hard"
    for s in SOFT_MARKERS:
        if s.lower() in m:
            return "soft"
    return None


# ---------------- 配置 ----------------

DEFAULTS: dict = {
    "throttle": {
        "crawl_max_sleep_sec": 5,
        "max_concurrency": 1,
        "inter_run_sleep_sec": 8,
        "inter_run_jitter_sec": 7,
        # 词与词之间的停顿（秒），2026-11-16 新增；0=旧行为（词间不停顿）
        "keyword_gap_sec": 0,
    },
    "breaker": {
        "chunk_size": 12,
        "chunk_timeout_min": 45,
        "platform_budget_min": 180,
        "trip_after_chunks": 2,
        "hard_trip_on_first": True,
        "detail_chunk_size": 20,
        # 片间额外停顿（秒），2026-11-09 抖音 detail 连续 blocked 后新增；0=旧行为
        "detail_gap_sec": 90,
        "mc_keyword_break_limit": 3,
    },
    "comments": {
        "decoupled": True,
        "disable_in_search": True,
        "backfill_top_per_platform": 200,
        "backfill_min_comment_count": 1,
        "backfill_max_comments_per_post": 10,
        "backfill_budget_min": 80,          # 18:00 批整组共享（deep/base/rand）
        "backfill_budget_min_night": 300,   # 夜间批 full / full2 每档各一份
        # 重点帖档（2026-11-09 P2-4）：风险帖/热帖评论上限与判定阈值
        "premium_max_comments_per_post": 50,
        "premium_risk_min": 0.6,
        "premium_heat_min": 1000,
        "premium_top_per_platform": 40,
    },
    "observe": {
        "state_file": "logs/risk_breaker.json",
        "breaker_alert_hours": 12,
    },
}

_cache: dict | None = None
_cache_sig: tuple | None = None


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def cfg() -> dict:
    """config/risk.yaml 深合并到 DEFAULTS；文件缺失/损坏 → 全缺省（批次绝不因风控配置挂掉）。"""
    global _cache, _cache_sig
    try:
        sig = (RISK_YAML.stat().st_mtime_ns, RISK_YAML.stat().st_size) if RISK_YAML.exists() else None
    except OSError:
        sig = None
    if _cache is not None and _cache_sig == sig:
        return _cache
    data: dict = {}
    if sig is not None:
        try:
            data = yaml.safe_load(RISK_YAML.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError) as exc:
            print(f"[risk] config/risk.yaml 读取失败，走缺省策略: {exc}")
            data = {}
    _cache = _merge(DEFAULTS, data if isinstance(data, dict) else {})
    _cache_sig = sig
    return _cache


# ---------------- 运行期节流档案（2026-11-16） ----------------
#
# 动机：厂商 search 循环**只在翻页后 sleep，词与词之间零停顿**（weibo/core.py:209、
# xhs/core.py:226）——小批量任务（事件二次检索、热榜转采）把 6~8 个关键词连着打出去，
# 就是「几秒内连续 6~8 次搜索请求」，这是最像脚本的特征，风控最先抓这个。
#
# 慢速档案做两件事，代价可控（只给小批量任务用）：
#   ① 每词单独一片（chunk_size=1）→ 词间强制走 inter_run_sleep（20 + U(0,15)s）；
#   ② 单请求间距 crawl_max_sleep_sec 提到 12s（翻页/详情请求之间）。
# 单平台 6 词的代价 ≈ 6×(进程启动 ~15s + 词内请求 ~30s + 片间 20~35s) ≈ 7~10min。
#
# 用法：进程内 `apply_profile("slow")` 后再调 crawl()；不传则完全走 config/risk.yaml
# 现有节奏（全量/增量批行为零变化）。
PROFILES: dict[str, dict] = {
    # slow：人工搜索节奏。单请求 12s、每词之间 20~32s（抖动）、片间 20~35s。
    # 8 个词的代价 ≈ 8×12s 请求 + 7×20~32s 词间 + 进程开销 ≈ 6~9min/平台。
    "slow": {
        "throttle": {"crawl_max_sleep_sec": 12,
                     "inter_run_sleep_sec": 20,
                     "inter_run_jitter_sec": 15,
                     "keyword_gap_sec": 20},
    },
    # detail：评论补齐批（逐帖请求评论端点）。2026-11-16 实测微博 40 帖（2 片×20）
    # 即 blocked，而 detail 每帖除了评论页还有翻页/子评论请求，实际 HTTP 密度约
    # 10~15 次/分钟。故单帖间距 5s→18s、片 20→12 帖、片间 90→180s。
    # 60 帖的代价 ≈ 采集 18min + 4 次片间停顿 16min ≈ 35min（预算 90min 内）。
    # 只写需要偏离全局的键，throttle 其余项（inter_run 等）走 config/risk.yaml。
    "detail": {
        "throttle": {"crawl_max_sleep_sec": 18},
        "breaker": {"detail_chunk_size": 12, "detail_gap_sec": 180},
    },
    # detail_wb：微博专用，比 detail 再降一档（2026-12-08）。
    # 依据：12-07 19:43 与 12-08 01:43 两次 wb/detail 被判 blocked（后者弃 4 片），
    # 已 2 连击；而 detail 档案下 12 帖/片 × 18s 单帖 + 180s 片间，实际 HTTP 密度
    # 仍在 10 次/分钟上下，微博评论端点的容忍线看起来比抖音更低。
    # 改为 8 帖/片、单帖 28s、片间 300s：60 帖 ≈ 28min 采集 + 7×300s 片间 ≈ 63min，
    # 仍在 comments.backfill_budget_min(90) 以内，代价是评论补齐更慢、覆盖更窄。
    "detail_wb": {
        "throttle": {"crawl_max_sleep_sec": 28},
        "breaker": {"detail_chunk_size": 8, "detail_gap_sec": 300},
    },
    # detail_dy（2026-12-08）：抖音评论接口对签名/会话最敏感，2026-11 起 52 次熔断
    # （blocked 为主，12-04 出过 216 硬封），仍跑原 detail 18s/12 片等于一直在撞墙。
    # 单帖间隔 24s、片 8 帖、片间 240s；配合 collect_social 的失败退避一起用。
    "detail_dy": {
        "throttle": {"crawl_max_sleep_sec": 24},
        "breaker": {"detail_chunk_size": 8, "detail_gap_sec": 240},
    },
}

_override: dict = {}


def apply_profile(profile: str | dict | None) -> dict:
    """临时覆盖节流/分片参数（仅本进程生效，不写 config/risk.yaml）。

    profile='slow' 取 PROFILES 预设；也可传 dict（结构同 risk.yaml）；None 清除覆盖。
    """
    global _override
    if not profile:
        _override = {}
        return {}
    if isinstance(profile, str):
        if profile not in PROFILES:
            raise ValueError(f"未知节流档案: {profile}（可选 {sorted(PROFILES)}）")
        _override = PROFILES[profile]
    else:
        _override = profile
    return _override


def active_profile() -> dict:
    return dict(_override)


def _profile_override(profile: str | dict) -> dict:
    """档案名/字典 → 覆盖配置（不含全局 _override）。"""
    if isinstance(profile, str):
        if profile not in PROFILES:
            raise ValueError(f"未知节流档案: {profile}（可选 {sorted(PROFILES)}）")
        return PROFILES[profile]
    return profile or {}


def section(name: str, profile: str | dict | None = None) -> dict:
    """读配置节。

    profile 非 None：用该档案覆盖（一次调用内生效，**不改**进程级 _override）——
    评论补齐批要独立节奏，但同一进程随后可能还要跑搜索批，不能污染全局。
    profile 为 None：沿用 apply_profile 设定的进程级覆盖（旧行为）。
    """
    base = cfg().get(name) or {}
    if profile is not None:
        ov = _profile_override(profile).get(name) or {}
    else:
        ov = _override.get(name) or {}
    return _merge(base, ov) if ov else base


# ---------------- 节流 ----------------

def mc_env(enable_comments: bool = True, profile: str | dict | None = None) -> dict:
    """注入 MediaCrawler 子进程的环境变量（统一节流 + 搜索批评论开关 + 厂商侧熔断阈值）。

    profile 非 None：按该档案取节流值（如 detail 通道的 18s/帖），不影响进程级 __override__。
    厂商 base_config / tools.risk_guard 已改为读这些 env
    （见 patches/media_crawler_risk_control.md）；未打补丁的厂商副本读不到 env
    就走厂商默认，行为不变，不会报错。
    """
    t = section("throttle", profile)
    env = {
        "MC_CRAWLER_MAX_SLEEP_SEC": str(int(t.get("crawl_max_sleep_sec", 5))),
        "MC_KEYWORD_GAP_SEC": str(int(t.get("keyword_gap_sec", 0) or 0)),
        "MC_MAX_CONCURRENCY_NUM": str(int(t.get("max_concurrency", 1))),
        "MC_RISK_BREAK_LIMIT": str(int(section("breaker", profile).get("mc_keyword_break_limit", 3))),
    }
    if section("comments", profile).get("disable_in_search", True) and not enable_comments:
        env["MC_ENABLE_GET_COMMENTS"] = "0"
    return env


def inter_run_sleep(platform: str = "", why: str = "", profile: str | dict | None = None) -> None:
    """两次 MediaCrawler 进程之间的最小间隔 + 抖动（等量错峰，别贴着风控边界连打）。"""
    t = section("throttle", profile)
    base = float(t.get("inter_run_sleep_sec", 8) or 0)
    jit = float(t.get("inter_run_jitter_sec", 7) or 0)
    if base <= 0 and jit <= 0:
        return
    wait = base + (random.uniform(0, jit) if jit > 0 else 0.0)
    time.sleep(wait)
    if wait >= 1:
        print(f"[throttle] {platform or '-'}: 片间等待 {wait:.0f}s{('（' + why + '）') if why else ''}")


def chunk_items(items: list, size: int | None = None) -> list[list]:
    """按 chunk_size 切片（size<=0 或 None = 不分片，整批一片）。"""
    n = int(size if size is not None else section("breaker").get("chunk_size", 12))
    data = list(items or [])
    if n <= 0 or len(data) <= n:
        return [data] if data else []
    return [data[i:i + n] for i in range(0, len(data), n)]


def chunk_size(default_key: str = "chunk_size") -> int:
    return int(section("breaker").get(default_key, 12) or 0)


# ---------------- 熔断 ----------------

class Breaker:
    """按 (platform, phase) 记账的连续失败熔断器。

    phase: search（属地词/主题词搜索片）| detail（评论补齐/热帖刷新片）。
    用法：每片跑完 `st = b.record(pf, phase, marker)` → 若 `st["tripped"]` 则跳过剩余片。
    marker 来自 collect_social.last_risk_marker()（扫本片子进程日志段，天然按片隔离）。
    """

    def __init__(self, state_path: Path | None = None, persist: bool = True):
        o = section("observe")
        self.path = state_path or ROOT / o.get("state_file", "logs/risk_breaker.json")
        self.persist = persist
        self.b = section("breaker")
        self._state: dict = self._load()

    def _load(self) -> dict:
        if not self.persist:
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        if not self.persist:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._state, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        except OSError as exc:
            print(f"[risk] 熔断状态落盘失败（不影响采集）: {exc}")

    @staticmethod
    def _key(platform: str, phase: str) -> str:
        return f"{platform}:{phase}"

    def record(self, platform: str, phase: str, marker: str | None,
               skipped_chunks: int = 0, detail: str = "") -> dict:
        """记录一片的结果（marker=None 表示本片干净 → 连击清零）。返回本片状态。"""
        key = self._key(platform, phase)
        st = self._state.get(key) or {"consec": 0, "trips": 0}
        sev = classify_marker(marker)
        if marker is None:
            st["consec"] = 0
            st["last_marker"] = None
            st["tripped"] = False
        else:
            st["consec"] = int(st.get("consec", 0)) + 1
            st["last_marker"] = marker
            limit = max(1, int(self.b.get("trip_after_chunks", 2)))
            hard_first = bool(self.b.get("hard_trip_on_first", True)) and sev == "hard"
            st["tripped"] = hard_first or st["consec"] >= limit
        st["phase"] = phase
        st["platform"] = platform
        st["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if st.get("tripped"):
            st["trips"] = int(st.get("trips", 0)) + 1
            st["last_trip_at"] = st["updated_at"]
            hist = st.get("trip_log") or []
            hist.append({"ts": st["updated_at"], "marker": marker, "severity": sev,
                         "consec": st["consec"], "skipped_chunks": int(skipped_chunks),
                         "detail": detail})
            st["trip_log"] = hist[-20:]
            print(f"[breaker] {platform}/{phase}: 连续 {st['consec']} 片风控标记 "
                  f"`{marker}`（{sev}）→ **熔断**，跳过该平台剩余片"
                  + (f"（本次放弃 {skipped_chunks} 片）" if skipped_chunks else ""))
        self._state[key] = st
        self._save()
        return dict(st)

    def status(self, platform: str, phase: str) -> dict:
        return dict(self._state.get(self._key(platform, phase)) or {})

    def all_status(self) -> dict:
        """全部 (platform:phase) 当前计数快照（status.py / health 展示用，只读）。"""
        return {k: {"platform": v.get("platform"), "phase": v.get("phase"),
                    "consec": int(v.get("consec", 0)), "trips": int(v.get("trips", 0)),
                    "tripped": bool(v.get("tripped")), "last_marker": v.get("last_marker"),
                    "updated_at": v.get("updated_at")}
                for k, v in self._state.items() if isinstance(v, dict)}

    def begin_run(self, platform: str, phase: str) -> None:
        """新一轮（一次 crawl / crawl_by_ids）开始：清 trip 闩，**保留连击计数与历史**。
        trip 是「本轮内跳过剩余片」的开关，跨轮保留会让熔断后的所有批次永久停摆
        （跨轮保护归 risk_cooldown.json 管）。"""
        key = self._key(platform, phase)
        st = self._state.get(key)
        if st and st.get("tripped"):
            st["tripped"] = False
            self._save()

    def reset(self, platform: str, phase: str) -> None:
        self._state.pop(self._key(platform, phase), None)
        self._save()

    def recent_trips(self, hours: float | None = None) -> list[dict]:
        """近 N 小时内发生过的熔断（health_check 用）。"""
        hours = float(hours if hours is not None
                      else section("observe").get("breaker_alert_hours", 12))
        cut = datetime.now() - timedelta(hours=hours)
        out = []
        for st in self._state.values():
            ts = st.get("last_trip_at")
            if not ts:
                continue
            try:
                when = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if when >= cut:
                last = (st.get("trip_log") or [{}])[-1]
                out.append({"platform": st.get("platform"), "phase": st.get("phase"),
                            "at": ts, "marker": last.get("marker"),
                            "severity": last.get("severity"),
                            "skipped_chunks": last.get("skipped_chunks", 0)})
        return sorted(out, key=lambda d: d["at"])


_breaker: Breaker | None = None


# 失败退避（2026-12-08）：12-08 03:10:02 抖音详情一轮熔断，03:11:06 又起一轮，
# 间隔 64 秒——风控眼里就是连击，越重试越封。这里按上次熔断的标记给一个冷却窗，
# 窗口内同一 (平台, 阶段) 直接不起子进程。
TRIP_BACKOFF_MIN = {"timeout": 30, "216": 60, "blocked": 10, "461": 10, "default": 10}


def trip_backoff_sec(platform: str, phase: str = "detail") -> tuple[int, str]:
    """距上次熔断不足退避窗时返回 (还需等待秒数, 标记)，否则 (0, "")。"""
    st = breaker().status(platform, phase)
    ts = st.get("last_trip_at")
    if not ts:
        return 0, ""
    try:
        when = datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0, ""
    last = (st.get("trip_log") or [{}])[-1]
    marker = str(last.get("marker") or "")
    need = int(TRIP_BACKOFF_MIN.get(marker, TRIP_BACKOFF_MIN["default"])) * 60
    left = need - int((datetime.now() - when).total_seconds())
    return (left, marker) if left > 0 else (0, marker)


def breaker() -> Breaker:
    """进程内单例（配置改了重启即生效；状态文件每次 record 前不重读，单进程内一致）。"""
    global _breaker
    if _breaker is None:
        _breaker = Breaker()
    return _breaker


# ---------------- 预算 ----------------

class Budget:
    """墙钟预算（分钟）。用于「单平台总预算」「评论补齐批预算」——到点放弃剩余、
    已采数据照常入库/分析/简报，与 crawl_common.full_soft_stop_hit 同一哲学：
    **宁可少采，不可丢整份简报**。"""

    def __init__(self, minutes: float, label: str = ""):
        self.deadline = datetime.now() + timedelta(minutes=float(minutes)) if minutes else None
        self.label = label

    @classmethod
    def minutes(cls, minutes: float, label: str = "") -> "Budget":
        return cls(minutes, label)

    @classmethod
    def till(cls, until: datetime | None, label: str = "") -> "Budget":
        """按绝对截止点建预算（如软停时刻）；无截止点 → 不限。"""
        b = cls(0, label)
        b.deadline = until
        return b

    def left_min(self) -> float | None:
        if not self.deadline:
            return None
        return (self.deadline - datetime.now()).total_seconds() / 60.0

    def hit(self) -> bool:
        left = self.left_min()
        if left is None:
            return False
        if left <= 0:
            return True
        return False

    def timeout_s(self, cap_s: float) -> float:
        """本片可用超时 = min(单片上限, 剩余预算)；预算耗尽返回 0（调用方应放弃）。"""
        left = self.left_min()
        if left is None:
            return float(cap_s)
        return float(max(0.0, min(float(cap_s), left * 60.0)))

    def note_hit(self) -> None:
        if self.label and self.deadline:
            print(f"[budget] {self.label}: 已到预算上限（截止 "
                  f"{self.deadline:%H:%M}），放弃剩余，已采数据照常收尾")
