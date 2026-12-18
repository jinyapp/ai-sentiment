"""爬取层共享原语（crawl_full / crawl_incremental 共用）。

- 属地词表 / 主题配置 / 平台与评论上限读取
- 时间窗口计算（xlsx L1314-1318 铁律 #1：固定窗口）
- 属地（shudi）/ 主题词命中判定（大小写不敏感子串，与应用层语义一致）
- 新帖剪枝（时间窗口 / AND 逻辑；删帖同步删评论，只增不删）
- 近 7 天热度 Top N（热帖评论刷新用）
- 批次简报 markdown + 邮件推送

设计约束（执行指令 #6/#7/#8 + 铁律）：
- 抓取层零过滤：入库仅按帖子 ID 去重（INSERT OR IGNORE）；
  时间窗口与 AND 剪枝只作用于「本次运行新增」的帖子，
  历史帖子及其全部评论永不触碰（评论跟随帖子，按 ID 去重保留首个）。
- MediaCrawler 无时间过滤 / 无热榜 API：窗口与热度都是后置过滤；
  主题3「本地热榜」用 属地词 + 热度阈值 作为文档化代用（themes.yaml proxy: true）。
"""
from __future__ import annotations

import difflib
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)
from bilibili_ids import bv_url  # noqa: E402  (B站 detail 只认 BV，见 pipeline/bilibili_ids.py)
from db import get_hot_articles, log_run  # noqa: E402
from keyword_utils import load_wordlist, load_wordlib  # noqa: E402

THEMES_PATH = ROOT / "config" / "themes.yaml"
CONFIG_DIR = ROOT / "config"
TOPICS_PATH = ROOT / "config" / "topics.yaml"
REPORTS = ROOT / "reports"
LOCK_FILE = ROOT / "logs" / ".crawl.lock"
# 2026-12-10：8.0 → 2.0。判定依据是锁文件 mtime，而心跳每 60s 刷新一次，
# 正常任务跑多久都不会被误判（最长 comment-full 约 5h，全程心跳在刷）。
# 只有进程崩溃、心跳停止后才会走这个 TTL，8h 意味着崩溃一次要卡住整个上午，
# 2h 足够覆盖"发现异常→确认→清理"的人工反应时间，且远大于心跳间隔。
LOCK_STALE_HOURS = 2.0
# 看门狗（2026-09-02 修订，03:00→00:00 起批 + 历史实测常态 6.4~7.9h）：
# 硬顶 8h（00:00 启动 → 08:00 自杀释放锁），避免超长停滞饿死 15:00 增量批次；
# 软停 6.5h——到点只放弃「剩余采集步骤」（见 crawl_full 各步前 full_soft_stop_hit()），
# 让已采数据照常入库/分析/简报收尾，不再出现「掐死在采集中间=当日简报整丢」。
FULL_MAX_HOURS = 8.0
FULL_SOFT_MAX_HOURS = 6.5

# 热帖刷新「无收益自动收窄」（2026-12-15，见 _hot_refresh_cap）：
# 连续 _NOYIELD_PATIENCE 次台账 new_comments 全为 0 → 该平台名额降到 _CAP_WHEN_DRY，
# 刷出评论即恢复。取 3 次（约 3 天）：一天为 0 可能是偶然（帖子确实没新评论），
# 3 天连续为 0 才是「这批帖不会再长出评论」的稳定信号，同时避免误伤刚爆出来的事件。
_NOYIELD_PATIENCE = 3
_CAP_WHEN_DRY = 8

# 锁心跳：合法长任务（03:00 全量 3 平台 + 热帖刷新可达 8~12h）期间持续刷新锁文件
# mtime，避免超过 LOCK_STALE_HOURS 后被 15:00 增量误判为 stale 并覆盖 → 双
# MediaCrawler 并行（2026-08-28 P0-3）。进程崩溃/被强杀时守护线程随之终止，
# mtime 停止刷新，锁按 LOCK_STALE_HOURS（2h）TTL 兜底过期。
# 2026-08-31 运维笔记 #52 增强：TTL 兜底有盲区——父进程死亡后心跳即停，但 8h
# 内死锁仍会静默跳过真实批次（08-31 实例：03:00 全量 08:58 死亡，15:00 批次被
# 6.0h 死锁跳过，当日简报丢失）。故取锁前先探测锁内 pid 的存活状态：主人在
# [最后心跳, 8h) 窗口内已死亡 → 立即视为崩溃残留覆盖，不必干等 TTL。
_HEARTBEAT_INTERVAL = 60.0
_heartbeat_thread: threading.Thread | None = None
_heartbeat_stop = threading.Event()
_lock_started: str | None = None
# 2026-12-10 按平台拆锁试点（运维笔记 #81/#82）：支持同一进程同时持有多把锁。
# label -> (锁文件路径, 开始时间)。心跳线程统一遍历刷新 mtime，不再绑定单一路径。
_held_locks: dict[str, tuple[Path, str]] = {}


# ---------------- 锁主人存活探测（运维笔记 #52） ----------------
# 注意：Windows 上禁用 os.kill(pid, 0)——CPython 对非 CTRL_* 信号走
# TerminateProcess(handle, sig)，"探测"会真的杀掉目标进程。必须用
# OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) + GetExitCodeProcess。

def parse_lock_content(content: str) -> dict:
    """解析锁文件文本 `pid=123 label=full started=YYYY-MM-DD HH:MM:SS last_hb=…`。

    容错：缺字段/格式异常 → 对应键为 None（调用方按「不可判定」保守处理）。
    """
    out: dict = {"pid": None, "started_dt": None, "label": None}
    m = re.search(r"pid=(\d+)", content)
    if m:
        out["pid"] = int(m.group(1))
    m = re.search(r"label=(\S+)", content)
    if m:
        out["label"] = m.group(1)
    m = re.search(r"started=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", content)
    if m:
        try:
            out["started_dt"] = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return out


def _owner_alive_windows(pid: int, started_dt: datetime | None) -> bool | None:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_errno=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        # OpenProcess 失败一律判死：锁主人恒为本计划任务同用户（Administrator）的
        # venv python 进程，PROCESS_QUERY_LIMITED_INFORMATION 对其必然可打开。
        # 打不开只有两种情况——① pid 不存在（INVALID_PARAMETER，主人已退出）；
        # ② 属他人进程（ACCESS_DENIED，主人已退出且 pid 已被复用）。均为死锁。
        return False
    try:
        exit_code = wintypes.DWORD()
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        if not k32.GetExitCodeProcess(h, ctypes.byref(exit_code)):
            return None
        if exit_code.value != STILL_ACTIVE:
            return False   # 已退出但内核对象未回收
        if started_dt is not None:
            # PID 复用防护：进程创建时间晚于锁 started（+3min 时钟容差）→
            # 锁主人的 pid 已被新进程占用，按「主人已死」处理
            ct = FILETIME(); tmp = FILETIME()
            k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(FILETIME)] * 4
            if k32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(tmp),
                                   ctypes.byref(tmp), ctypes.byref(tmp)):
                creation_100ns = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
                creation_unix = (creation_100ns - 116444736000000000) / 1e7  # FILETIME→unix 秒
                try:
                    if creation_unix > started_dt.timestamp() + 180:
                        return False
                except (OSError, OverflowError):
                    pass
        return True
    finally:
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(h)


def lock_owner_alive(content: str) -> bool | None:
    """锁主人（锁内 pid 字段）进程是否存活。

    返回 True 存活 / False 已死 / None 不可判定（无 pid 字段、API 失败、
    权限不足等）。调用方：False → 死锁，直接覆盖；True/None → 保守当活。
    """
    info = parse_lock_content(content)
    pid = info["pid"]
    if pid is None:
        return None
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return None  # PermissionError：进程存在但无权限探测
    try:
        return _owner_alive_windows(pid, info["started_dt"])
    except Exception:
        return None


def _write_lock(label: str, started: str, path: Path | None = None) -> None:
    (path or LOCK_FILE).write_text(
        f"pid={os.getpid()} label={label} started={started} "
        f"last_hb={datetime.now():%Y-%m-%d %H:%M:%S}\n", encoding="utf-8")


def full_soft_stop_hit() -> bool:
    """全量批是否已到软停线（运行超 FULL_SOFT_MAX_HOURS）。

    crawl_full 各采集步骤间检查：True → 放弃剩余采集、直进入库/分析/简报收尾
    （硬顶 8h 的 os._exit 只作最后保险丝，正常不该碰到）。未持锁/非 full 保守 False。
    """
    if _lock_started is None:
        return False
    try:
        started_dt = datetime.strptime(_lock_started, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return (datetime.now() - started_dt).total_seconds() / 3600.0 > FULL_SOFT_MAX_HOURS


def _heartbeat_loop() -> None:
    """统一心跳线程：遍历 _held_locks 逐个刷新 mtime（2026-12-10 多锁改造）。

    原先只服务一把锁，参数由 acquire_lock 传入；改为读全局字典后，同一进程
    可以同时持有全局锁和若干平台锁，不会互相覆盖心跳线程。
    """
    while not _heartbeat_stop.wait(_HEARTBEAT_INTERVAL):
        for label, (path, started) in list(_held_locks.items()):
            # 看门狗：全量超 FULL_MAX_HOURS 自杀，避免超长停滞饿死后续批次
            if label == "full":
                try:
                    elapsed_h = (datetime.now() - datetime.strptime(
                        started, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600.0
                except ValueError:
                    elapsed_h = 0.0
                if elapsed_h > FULL_MAX_HOURS:
                    sys.stderr.write(
                        f"[watchdog] 全量已运行 {elapsed_h:.1f}h > {FULL_MAX_HOURS:g}h，"
                        f"强制自杀释放锁\n")
                    os._exit(130)
            try:
                _write_lock(label, started, path)
            except OSError:
                pass  # 锁文件被外部删除：不重试，等下次心跳/正常释放


def acquire_lock(label: str, path: Path | None = None) -> None:
    """运行互斥（计划任务无人值守保护）。

    锁文件存在，且「主人进程存活（或不可判定）」并在 LOCK_STALE_HOURS 内
    → 本次运行退出码 3（另一 MediaCrawler 在跑：共用浏览器 user-data-dir
    会锁档冲突、SQLite 并写锁冲突）。
    视为崩溃残留并覆盖的两种情况：① mtime 超 LOCK_STALE_HOURS（旧兜底）；
    ② 锁内 pid 进程已死（含 PID 被新进程复用；运维笔记 #52，不必干等 8h）。
    获取成功后启动心跳线程持续刷新 mtime，见 _heartbeat_loop。
    看门狗：label=='full' 且心跳检测到已运行超 FULL_MAX_HOURS（8h）→ os._exit(130) 强制
    自杀释放锁，避免超长停滞（如网络/平台风控慢/子进程卡住）饿死后续 15:00 增量批次；
    正常超时应先由软停 FULL_SOFT_MAX_HOURS（6.5h）收尾采集步进分析/简报，硬顶只兜真卡死。
    """
    global _heartbeat_thread, _heartbeat_stop, _lock_started
    lp = Path(path) if path is not None else LOCK_FILE
    lp.parent.mkdir(parents=True, exist_ok=True)
    # 同一进程重复申请同一把锁：先释放旧的，避免自己挡自己（多平台循环常见）
    if label in _held_locks:
        release_lock(label)
    if lp.exists():
        try:
            age_h = max(0.0, (time.time() - lp.stat().st_mtime) / 3600.0)
        except OSError:
            age_h = 0.0
        try:
            content = lp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""
        alive = lock_owner_alive(content)
        info = parse_lock_content(content)
        who = f"pid={info['pid']} label={info['label']}" if info["pid"] else "主人未知"
        if age_h < LOCK_STALE_HOURS and alive is not False:
            sys.stderr.write(
                f"[lock] 已有另一爬取在运行（锁文件 {lp.name} {who}，"
                f"{age_h:.1f} 小时前写入，存活探测: "
                f"{'进程存活' if alive else '不可判定'}），本次运行跳过。\n")
            sys.exit(3)
        if alive is False:
            print(f"[lock] 锁文件 {who} 主人进程已退出（已写入 {age_h:.1f}h），"
                  f"直接视为死锁残留并覆盖（运维笔记 #52）")
        else:
            print(f"[lock] 锁文件已 {age_h:.1f} 小时（> {LOCK_STALE_HOURS:g}h）且"
                  f"主人存活不可证，视为崩溃残留并覆盖")
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if _lock_started is None:
        _lock_started = started          # full_soft_stop_hit 依赖进程首个开始时间
    _write_lock(label, started, lp)
    _held_locks[label] = (lp, started)
    # 心跳线程进程级单例：持多把锁时仍只有一个线程，遍历 _held_locks 逐个刷新
    if _heartbeat_thread is None or not _heartbeat_thread.is_alive():
        _heartbeat_stop = threading.Event()
        _heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
        _heartbeat_thread.start()


def release_lock(label: str | None = None, path: Path | None = None) -> None:
    """释放运行互斥（finally 中调用）；文件已被删/被覆盖时静默。幂等。

    2026-12-10 多锁改造后的三种调用形式（无参调用的行为与旧版完全一致）：
    - release_lock()               → 释放本进程持有的全部锁（旧行为即全局锁）
    - release_lock("dy")           → 只释放该 label 的锁
    - release_lock(path=lock_path) → 只释放该路径的锁
    全部释放后停心跳线程。
    """
    global _heartbeat_stop
    if label is not None:
        item = _held_locks.pop(label, None)
        if item:
            try:
                item[0].unlink()
            except OSError:
                pass
    elif path is not None:
        target = Path(path)
        for k, (p, _s) in list(_held_locks.items()):
            if p == target:
                _held_locks.pop(k, None)
        try:
            target.unlink()
        except OSError:
            pass
    else:
        for p, _s in list(_held_locks.values()):
            try:
                p.unlink()
            except OSError:
                pass
        _held_locks.clear()
    if not _held_locks and _heartbeat_stop is not None:
        _heartbeat_stop.set()


# ---------------- 按平台拆锁（2026-12-10，运维笔记 #81/#82） ----------------
LOCK_DIR = LOCK_FILE.parent


def lock_path_for(platform: str | None) -> Path:
    """平台锁路径；platform 为空 → 全局锁 logs/.crawl.lock（旧行为）。"""
    pf = (platform or "").strip().lower()
    if not pf:
        return LOCK_FILE
    return LOCK_DIR / f".crawl-{pf}.lock"


def per_platform_locks_enabled() -> bool:
    """是否启用按平台拆锁：config/jobs.yaml 的 locks.per_platform，默认 false。

    默认关闭 = 所有任务仍抢同一把 logs/.crawl.lock，行为与改造前完全一致；
    打开后 hot-crawl 与各平台采集段才会改用 .crawl-{dy,wb,xhs}.lock，
    dy 段与 wb 段互不阻塞。
    """
    try:
        cfg = yaml.safe_load(
            (ROOT / "config" / "jobs.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return False
    return bool((cfg.get("locks") or {}).get("per_platform", False))


def acquire_platform_lock(label: str, platform: str) -> None:
    """按平台段申请锁；开关关闭时退化为全局锁，保证灰度期行为不变。"""
    if per_platform_locks_enabled():
        acquire_lock(label, path=lock_path_for(platform))
    else:
        acquire_lock(label)


def release_platform_lock(label: str, platform: str) -> None:
    """与 acquire_platform_lock 配对；开关关闭时释放全局锁。"""
    if per_platform_locks_enabled():
        release_lock(label)
    else:
        release_lock()


# ---------------- 词表与配置 ----------------

def shudi_words() -> list[str]:
    """属地词表（去重后约 106 词）—— 全量爬取与主题3代用的关键词来源。"""
    return load_wordlist("shudi")


def shudi_words_daily(now: datetime | None = None) -> list[str]:
    """属地词「隔天半量」：按日期奇偶把词表拆成两组轮换，单日只搜一半关键词，
    两天覆盖全量（风控降频第三轮，2026-08-29——把单账号单日搜索量砍半）。

    仅用于「搜索关键词」；属地判定 keep_filter 仍用全量 shudi_words()
    （当日只搜了一半，但剪枝不因半量而漏判/误删）。拆分依赖 load_wordlist
    的稳定顺序（文件序，去重后）。
    """
    words = shudi_words()
    n = len(words)
    if n <= 1:
        return words
    now = now or datetime.now()
    half = (n + 1) // 2
    group = 0 if now.toordinal() % 2 == 0 else 1
    subset = words[group * half:(group + 1) * half]
    print(f"[shudi-daily] 隔天轮换 {'偶' if group == 0 else '奇'}日组：{len(subset)}/{n} 词")
    return subset


def load_themes() -> dict:
    """config/themes.yaml → {"settings": {...}, "themes": [{id,name,keywords,platforms,heat_min,proxy,note}]}。
    主题键为 id（T1-T4），yaml 原样透传、不做键名改写——消费方读 id 优先
    （历史 bug：docstring 曾误写 theme_id 致白名单恒不匹配，#35 更正，见运维笔记）。"""
    with open(THEMES_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_topics() -> dict:
    with open(TOPICS_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def platforms_from_topics() -> list[str]:
    """采集平台列表（topics.yaml settings.platforms）再剔除停采 + 今日轮空的平台。

    2026-10-22：config/platforms.yaml 的 disabled 列表在此统一生效——
    全量批、增量批的入口都经过本函数/同源过滤，停一个平台只需改那一行。
    2026-12-15：filter_enabled 叠加 platforms_alternate 的隔天轮换，
    所以「今日轮空」也在这里被剔除（bili/tieba 单日只跑一家）。
    """
    pf = list(load_topics().get("settings", {}).get("platforms", ["wb", "xhs", "dy"]))
    return platform_switch.filter_enabled(pf)


def max_comments_from_topics() -> int:
    """全量爬取单帖评论上限（topics.yaml settings.max_comments_per_post，默认 30）。"""
    return int(load_topics().get("settings", {}).get("max_comments_per_post", 30))


# ---------------- 命中判定 ----------------

def _ci(words) -> list[str]:
    """小写去重排序，供子串命中。"""
    return sorted({w.strip().lower() for w in words if w and w.strip()})


def hits_any(text: str, words_ci: list[str]) -> bool:
    if not text:
        return False
    t = text.lower()
    return any(w in t for w in words_ci)


def post_content(row: dict) -> str:
    """属地/主题判定文本 = 帖子正文 content。

    刻意不含 keyword：keyword 只是搜索词（如「太原」「太原曝光」），把搜索词
    当作帖子属地证据会导致全国性热帖被误判为太原属地（2026-08-27 用户反馈的
    「甲醛白菜/交通事故/宁宁和孩子」等非属地帖进入报告即由此而来）。
    """
    return row.get("content") or ""


# ---------------- 属地判定（三档，2026-08-29）----------------
# 背景：本溪消防帖（「滨河路消防救援站」，辽宁）命中属地词「滨河路」误入太原简报——
# 滨河路为全国通名，外地误命中概率高。修复：属地词库（属地兜底词库.txt）按
# 「判定档位」列分三档，逻辑内聚于词库单一文件：
#   ① 强档（城市标准名及别称 + 行政区划 + 官方媒体）：单命中即属地
#      （太原/并州/晋阳/小店区/太原发布…，无歧义）
#   ② 专属档（地标/俗称中判定档位=专属）：单命中即属地
#      （晋祠/汾河/柳巷/钟楼街/晋阳湖/南中环/太钢…，全国唯一或含城市名）
#   ③ 需伴随档（地标/俗称中判定档位=需伴随）：命中 + 同帖出现「城市标准名及别称」
#      才属地（解放路/体育路/城中村/双塔/龙城大街/滨河路…，全国通名或多城同名）
# 判定仅在展示/剪枝层生效（is_shudi_text）；抓取层 shudi_words() 仍为 OR 全量，
# 不因分级而漏抓（抓取靠搜索词召回，判定靠正文证据，2026-08-27 铁律）。
# 已知边界：专属档判定用子串匹配，「钟楼街」会匹配「钟楼街区」（无歧义、方向正确），
# 「汾河」会匹配「汾河水库」/「汾河边」等（均为太原语境、方向正确）。

_SHUDI_TIERS: dict[str, frozenset[str]] | None = None

# 官方媒体与政务账号子类词（黄河新闻网/山西晚报/太原晚报…）单独成档 "media"，
# 不再无条件强命中（2026-08-31 文燕帖事故）：这类媒体常以「（媒体名）」署名或
# #话题标签# 形式转发全国/外地新闻，正文本身不指向日志发生地，单独命中会把
# 全国性灾害报道误判为太原属地（如「女警文燕吉隆口岸失联」帖仅署名黄河新闻网）。
# 判定改法：命中前先剥离署名/媒体话题（见 _strip_signature），
#   - 仅以剥离形式出现（纯署名/纯媒体标签）→ 不算独立属地证据；
#   - 内联正文出现（如「黄河新闻网记者调查…」）→ 仍算强命中。
# 已知边界：含城市名的媒体词（太原晚报/太原发布…）即使纯署名出现，其子串「太原」
# 仍命中城市强档（不剥标签里的城市名是有意的——#太原身边事# 类标签是真属地信号）。
# 此类「本地媒体转发全国新闻」残留误判由第二道闸兜底：分析层 is_local_issue
# （见 analyze.py prompt 与 report.py 关注事件子节）。
_DECOR_HASHTAG = re.compile(r"#[^#\n]+#")
_DECOR_PAREN = re.compile(r"[（(]([^（）()]*)[）)]")


def _strip_signature(text: str, media_words: frozenset[str]) -> str:
    """剥离「（媒体名）」署名与含媒体名的 #话题标签#，返回剥离后的正文（小写）。

    只剥离**含媒体词**的括号/标签片段，避免误伤带真实属地信号的括号（如
    「（来源：太原市疫情防控指挥部）」不含媒体词 → 原样保留）：
      - #…# 标签：含媒体词才剥（保留 #太原身边事# 这类含城市名的真实属地标签）；
      - （…）/(…)：短署名式（≤24 字）且含媒体词才剥。
    """
    text = _DECOR_HASHTAG.sub(
        lambda m: " " if any(w in m.group(0) for w in media_words) else m.group(0), text)
    text = _DECOR_PAREN.sub(
        lambda m: " " if len(m.group(1)) <= 24
        and any(w in m.group(1) for w in media_words) else m.group(0), text)
    return text


def derive_shudi_tiers(entries) -> dict:
    """纯函数：属地词库条目 → 判定集合（供 _shudi_tiers 与校验工具共用）。

    entries: keyword_utils.load_wordlib("shudi") 形态的 dict 列表
             （word/category/word_type/match_logic/judgment_tier/note）。

    返回 dict，键：
      "city":      城市标准名及别称（强档中子类=城市标准名及别称的词，小写集合）
      "strong":    单命中即属地（城市标准名及别称 + 行政区划，不含官方媒体词）
      "media":     官方媒体与政务账号子类词（需先剥离署名/媒体标签再判命中，见上）
      "exclusive": 单命中即属地（档位=专属且匹配逻辑非「与X共现」）
      "paired":    需伴随档（匹配逻辑=「与X共现」或档位=需伴随）
      "pair_anchors": 伴随锚点集（从匹配逻辑列解析的具体伴随目标词 + city 档）
    需伴随档命中时须同帖命中 pair_anchors 中任一词才判属地；
    默认伴随目标为 city 档（城市标准名及别称），匹配逻辑列可声明具体词列表
    （如「太原/并州/晋阳」）覆盖之。
    """
    city: set[str] = set()
    strong: set[str] = set()
    media: set[str] = set()
    exclusive: set[str] = set()
    paired: set[str] = set()
    pair_anchors: set[str] = set()
    for e in entries:
        w = (e["word"] or "").strip().lower()
        tier = (e.get("judgment_tier") or "").strip()
        logic = (e.get("match_logic") or "").strip()
        cat = (e.get("category") or "").strip()
        if not w:
            continue
        # 判定档位为主，匹配逻辑列作覆盖：
        # 词库「匹配逻辑」列对绝大多数词统一写「单独命中即全量抓取（OR）」
        # ——这是抓取层语义（搜索召回，OR 全量），不改变判定层档位；
        # 仅当匹配逻辑声明「与X共现」时才覆盖档位 → 需伴随档（X=伴随目标）。
        if logic.startswith("与") and "共现" in logic:
            paired.add(w)
            target = logic[1:].split("共现")[0].strip()
            if target == "城市标准名及别称":
                pass  # 默认伴随 city 档
            elif target:
                # 具体词列表（/、,，分隔）→ 各自成为伴随锚点
                for t in re.split(r"[/、,，]", target):
                    t = t.strip().lower()
                    if t:
                        pair_anchors.add(t)
        elif cat == "官方媒体与政务账号":
            # 媒体词单独成档（不并入无条件强命中）；档位判断优先于子类的例外
            media.add(w)
        elif tier == "强":
            strong.add(w)
            if cat == "城市标准名及别称":
                city.add(w)
        elif tier == "专属":
            exclusive.add(w)
        elif tier == "需伴随":
            paired.add(w)
        else:
            # 未标注档位/逻辑（旧词库兼容）：按子类兜底
            if cat == "城市标准名及别称":
                strong.add(w)
                city.add(w)
            elif cat == "行政区划":
                strong.add(w)
            else:
                exclusive.add(w)
    # city 档词默认也是伴随锚点（「城市标准名及别称」即伴随目标）
    pair_anchors |= city
    return {"city": frozenset(city), "strong": frozenset(strong),
            "media": frozenset(media),
            "exclusive": frozenset(exclusive), "paired": frozenset(paired),
            "pair_anchors": frozenset(pair_anchors)}


def _shudi_tiers() -> dict:
    """属地词判定集合（懒加载缓存）。推导逻辑见 derive_shudi_tiers。"""
    global _SHUDI_TIERS
    if _SHUDI_TIERS is not None:
        return _SHUDI_TIERS
    _SHUDI_TIERS = derive_shudi_tiers(load_wordlib("shudi"))
    return _SHUDI_TIERS



def is_shudi_text(text: str) -> bool:
    """帖子正文是否太原属地（三档判定 + 媒体署名降档，正文 content 为唯一证据，搜索词不作证据）。

    - 命中强档（城市名/别称、行政区划，匹配逻辑=单独命中）→ 属地
    - 命中专属档地标词（晋祠/汾河/柳巷/钟楼街/晋阳湖/南中环/太钢…）→ 属地
    - 命中官方媒体词（media 档，黄河新闻网/山西晚报…）：**先剥离「（媒体名）」
      署名与含媒体词的 #话题标签# 再判**——内联正文出现才算独立属地证据；
      仅署名/标签形式出现不算（2026-08-31 文燕帖：全国性灾害稿仅以
      「（黄河新闻网）」结尾署名，此前被误判太原属地混入晚报负面预警）
    - 仅命中需伴随档词（解放路/体育路/城中村/双塔/龙城大街/滨河路…）→
      须同帖命中伴随锚点（城市标准名及别称 或 匹配逻辑列声明的具体词）才属地
    三档划分由词库「判定档位」+「匹配逻辑」列声明（属地兜底词库.txt），
    媒体降档为代码层统一规则（对全部官方媒体与政务账号子类词生效）。
    逻辑内聚于单一文件。口径与 report.py 展示层、批次简报预警层一致（共用本函数）；
    2026-08-29 本溪帖事故后引入（原 _SHUDI_WEAK 弱信号集被本逻辑覆盖）。
    """
    if not text:
        return False
    t = text.lower()
    tiers = _shudi_tiers()
    if any(w in t for w in tiers["strong"]):
        return True
    if any(w in t for w in tiers["exclusive"]):
        return True
    body = _strip_signature(t, tiers["media"])
    if any(w in body for w in tiers["media"]):
        return True
    if any(w in body for w in tiers["paired"]):
        return any(a in body for a in tiers["pair_anchors"])
    return False


# ---------------- 采集渠道分桶（属地率口径拆分，2026-10-27）----------------
# 背景：晚报/大屏的「属地率」把四类性质完全不同的采集输入混在同一个分母里：
#   ① local   本地定向词（太原/并州/晋祠/迎泽区…）——搜索词本身即本地专名，
#             抓回来的正文必然含本地名，属地率实测稳定在 78~96%
#   ② media   官方媒体账号词（太原晚报/黄河新闻网…）——常以署名形式转发全国新闻，
#             属地率 24~69%，且随当日新闻结构变化
#   ③ paired  需伴随档地标词（双塔/解放路/城中村/太重…）——判定规则本身要求
#             同帖另有城市锚点，属地率天然只有 0~7%
#   ④ generic 通用主题词（火灾/坠楼/医保/绕路/热榜…）——按「太原 X」搜，
#             平台仍返回全国内容，属地率 1~64%，随当日跑了哪批词剧烈跳动
# 四类混算的结果：属地率在 5.7%~75.7% 之间跳 13 倍（2026-10-20~26 实测），
# 既解释不了也无法做趋势。拆桶后**只用 ① 计算「定向命中率」**——这是跨日可比的
# 采集质量指标；②③④ 只报条数，不参与比率。
# 注意：分桶只影响「怎么读这个数」，不影响 is_local 判定本身（后者仍只看正文）。
CHANNEL_LOCAL = "local"
CHANNEL_MEDIA = "media"
CHANNEL_PAIRED = "paired"
CHANNEL_GENERIC = "generic"
CHANNEL_LABELS = {
    CHANNEL_LOCAL: "本地定向词",
    CHANNEL_MEDIA: "媒体账号词",
    CHANNEL_PAIRED: "需伴随地标词",
    CHANNEL_GENERIC: "通用主题词",
}


def keyword_channel(keyword: str | None) -> str:
    """采集关键词 → 采集渠道桶（local/media/paired/generic）。

    判定依据与 is_shudi_text 同源（都来自属地词库档位），因此改词库时分桶自动跟随。
    「热榜」是热榜通道的占位关键词（T3），归 generic（其正文来自域外流量池）。
    """
    k = (keyword or "").strip().lower()
    if not k:
        return CHANNEL_GENERIC
    tiers = _shudi_tiers()
    if k in tiers["strong"] or k in tiers["exclusive"]:
        return CHANNEL_LOCAL
    if k in tiers["media"]:
        return CHANNEL_MEDIA
    if k in tiers["paired"]:
        return CHANNEL_PAIRED
    return CHANNEL_GENERIC


def channel_stats(rows) -> dict:
    """按采集渠道统计「投放量 / 属地命中」，供报告与体检共用。

    rows: 至少含 keyword 与 is_local（或属地判定结果）的行；本函数不做判定，
          属地一律取行上的 is_local（与报告口径同源，已物化）。
    返回 {channel: {"posts": n, "local": m}}，另附 "total" 汇总与 "local_hit_rate"。
    """
    stats = {c: {"posts": 0, "local": 0} for c in CHANNEL_LABELS}
    for r in rows:
        ch = keyword_channel(r["keyword"] if "keyword" in r.keys() else "")
        stats[ch]["posts"] += 1
        if int(r["is_local"] or 0):
            stats[ch]["local"] += 1
    total = {"posts": sum(v["posts"] for v in stats.values()),
             "local": sum(v["local"] for v in stats.values())}
    stats["total"] = total
    # 定向命中率 = 本地定向词采集内的属地占比（分母为 0 时返回 None，避免假 0）
    stats["local_hit_rate"] = (stats[CHANNEL_LOCAL]["local"] / stats[CHANNEL_LOCAL]["posts"]
                               if stats[CHANNEL_LOCAL]["posts"] else None)
    return stats


def heat_of(row: dict) -> int:
    """热度 = 点赞 + 评论 + 转发（posts 表字段口径，与 get_hot_articles 一致）。"""
    return (int(row.get("liked_count") or 0) + int(row.get("comment_count") or 0)
            + int(row.get("share_count") or 0))


# ---------------- 同城热搜话题的属地分档（2026-10-22 P3）----------------
# 背景：微博「太原同城热搜」是官方按经纬度定位的榜单，但内容来自本地流量池，
# 域外话题同样会入榜（实测 12 条里 5 条纯域外：河南交通广播的社会新闻、
# 澎湃的劳动争议案、大皖的幼儿园视频、三湘的山西大同降雪…）。此前报告只在
# 文案里注一句「话题未必是太原事件」，实际仍把域外话题当本地热度加权，
# T3 采集也照单全收拿去当搜索词（域外话题的属地正文命中率接近 0，纯烧配额）。
# 分档口径（可解释、可回查，不用模型）：
#   ty   太原属地：话题含太原强/专属档词，或该话题已有属地帖命中（铁证）
#   prov 山西省内：话题含「山西」或省内地市名（省级政策/省内事件，对太原仍有相关性）
#   out  域外流量池：其余 → 报告折叠、不计热榜加权、不作 T3 搜索词
PROV_MARKERS = ("山西", "晋地", "三晋", "晋商", "晋剧", "晋菜",
                "大同", "朔州", "忻州", "阳泉", "晋中", "吕梁",
                "临汾", "运城", "长治", "晋城")


def classify_hot_topic(keyword: str, local_hits: int = 0) -> str:
    """同城热搜话题属地分档 → 'ty' / 'prov' / 'out'（见上注释）。

    local_hits：该话题下「正文命中属地词的帖数」，>0 视为铁证（即使话题词本身
    不含地名，如「闪身到太原赏秋景」被改写、或本地梗话题）。
    """
    kw = str(keyword or "").strip()
    if local_hits > 0:
        return "ty"
    if not kw:
        return "out"
    if is_shudi_text(kw):
        return "ty"
    if any(m in kw for m in PROV_MARKERS):
        return "prov"
    return "out"


# ---------------- 时间窗口 ----------------

# xlsx L1314-1318：full [前日启动锚点,今日启动锚点)≈(now-24h,now)（2026-09-02 起 00:00 起跑）；
# 18 [今日00:00, 今日18:00)≈(now-18h,now)——2026-10-19 由 15:00 批改点，锚点仍对齐 00:00 全量起点
# 15 [今日00:00, 今日15:00)≈(now-15h,now)——锚点对齐全量起点，消除 00:00~03:00 缝
#（旧 12h 配 03:00 全量；全量改 00:00 起后若仍取 12h，凌晨 0~3 点发布的帖子
#  会被 15:00 批出窗剪掉、要到次日全量才补回，晚报当日口径缺一截，2026-09-02 修订）。
# 10 [前日22:00,今日10:00)≈(now-12h,now)；16 [今日10:00,16:00)；22 [今日16:00,22:00)。【10/16/22 已停用】
WINDOW_HOURS = {"full": 24, "18": 18, "15": 15, "10": 12, "16": 6, "22": 6}


def window_for(batch: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """固定窗口（铁律 #1）。batch ∈ full/18/15（10/16/22 已停用，现跑 18）。"""
    if batch not in WINDOW_HOURS:
        raise ValueError(f"未知窗口类型: {batch}（可选 full/18/15/10/16/22）")
    now = now or datetime.now()
    return now - timedelta(hours=WINDOW_HOURS[batch]), now


# ---------------- 新帖与剪枝 ----------------

def all_post_ids(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM posts")}


def new_post_ids(conn, snapshot: set[str]) -> list[str]:
    return sorted(all_post_ids(conn) - snapshot)


def prune_posts(conn, new_ids: list[str], start: datetime, end: datetime,
                keep_filter=None) -> dict:
    """剪枝不合规的「本次新增」帖子（时间窗口 / AND 条件），删帖同步删其评论。

    只触碰 new_ids（本次运行新增），历史帖子与既有评论永不触碰（铁律 #2/#8）。
    keep_filter: fn(post_row dict) -> bool；None 时仅时间窗口过滤。
    published_at 为 None 的帖子无法验证窗口 → 按出窗处理（严格窗口）。
    返回 {"kept", "dropped_window", "dropped_filter"}。
    """
    if not new_ids:
        return {"kept": 0, "dropped_window": 0, "dropped_filter": 0}
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    kept = dw = df = 0
    drop: list[str] = []
    for pid in new_ids:
        row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
        if row is None:
            continue
        d = dict(row)
        pa = d.get("published_at")
        if not (pa is not None and s <= pa < e):
            drop.append(pid)
            dw += 1
            continue
        if keep_filter is not None and not keep_filter(d):
            drop.append(pid)
            df += 1
            continue
        kept += 1
    for pid in drop:
        conn.execute("DELETE FROM comments WHERE post_id=?", (pid,))
        # 2026-10-22：派生行同步清理（旧版漏删 → 实测 12306 条孤儿预警，
        # 把负面临界统计放大 7 倍；app_layer 每次运行也会兜底清一次）
        conn.execute("DELETE FROM warnings WHERE post_id=?", (pid,))
        conn.execute("DELETE FROM post_tags WHERE post_id=?", (pid,))
        # 2026-10-22 补：分析与失败台账也是帖子派生数据，漏删会留下 1711 条孤儿分析行，
        # 污染周报/情感分布等按 analyses 全表统计的口径（同 warnings 孤儿问题的同类）
        conn.execute("DELETE FROM analyses WHERE post_id=?", (pid,))
        conn.execute("DELETE FROM analyze_failures WHERE post_id=?", (pid,))
        conn.execute("DELETE FROM posts WHERE id=?", (pid,))
    conn.commit()
    print(f"[prune] 新增帖 {len(new_ids)}: 保留 {kept} | 出窗删 {dw} | AND 不满足删 {df}")
    return {"kept": kept, "dropped_window": dw, "dropped_filter": df}


# ---------------- 热帖刷新 ----------------

# detail 模式入参形态（2026-12-14 接 B站/知乎/快手/贴吧时踩到）：
# MediaCrawler 里这几个平台的 core 都拿**完整 URL** 再解析出真实 id——
#   bili/kuaishou: `parse_video_info_from_url(url)`；zhihu: `judge_zhihu_url(url)`
# 换成裸 id（posts.id 去掉 `平台:` 前缀）不会抛错，而是解析失败、整片**静默 0 产出**，
# 日志干净得像「这些帖没评论」，最难查。所以入参形态必须按平台分叉，
# 三处 detail 通道（热帖刷新 / 负面刷新 / 评论补齐 / 分层评论）统一走本函数。
URL_DETAIL_PLATFORMS = ("xhs", "bili", "ks", "zhihu")


def detail_id_form(platform: str, raw_id: str, url: str | None) -> str | None:
    """posts.id + posts.url → 该平台 detail 模式能吃的入参；无法构造时返回 None。

    需要 URL 的平台（URL_DETAIL_PLATFORMS）缺 URL 就返回 None，由调用方计跳过数；
    其余平台（wb/dy/tt/tieba）返回裸 id —— 贴吧的 `get_note_detail_async_task`
    收的就是 `note_id`，不能喂 URL。

    B站 额外收口（2026-12-14）：`parse_video_info_from_url` 只匹配 `/video/BV…`，
    而 store 落盘的是 `/video/av{aid}`。这里统一转成 BV 链接，历史行（URL 仍是 av）
    和未来行都能直接直采，见 pipeline/bilibili_ids.py。
    """
    if platform in URL_DETAIL_PLATFORMS:
        u = (url or "").strip()
        if platform == "bili":
            # url 可能是 av 链接（历史行）；没有 url 时退一步用 posts.id 去 `bili:` 前缀的 aid。
            return (bv_url(u) if u else None) or bv_url(str(raw_id or "").split(":", 1)[-1])
        return u or None
    rid = str(raw_id or "")
    return rid.split(":", 1)[1] if ":" in rid else rid


def _hot_refresh_cap(conn, platform: str, default_cap: int) -> int:
    """按「近几次实际有没有刷出新评论」动态收窄热帖刷新名额（2026-12-15）。

    背景（12-15 容量复盘）：热帖刷新是全量批里最贵的两个阶段之一
    （dy 4120s + wb 3928s = 2.24h，占 6.85h 的 33%），而 wb 侧近 9 天有 5 天
    新增评论为 0 —— 每次都刷 43~50 帖、每帖 28s + 8帖/片片间 300s，
    约 65 分钟换 0 条评论。这不是配置问题（已顶到 detail_wb 档的节流上限），
    是「刷了也不会有新评论」的帖在占配额。

    判据只认 run_log 的 hot_refresh 台账，不猜：连续 `_NOYIELD_PATIENCE` 次
    new_comments==0 → 名额降到 `_CAP_WHEN_DRY`（保留个位数，仍能发现爆点）；
    一旦某次刷出评论立即恢复原名额。这样「安静期省 50 分钟、有事立刻恢复」，
    不需人工调参。

    注意：dy 不走这个收窄的降级路径也无所谓——它几乎每天都有 60~180 条新增，
    台账判据自然不会命中，行为不变。
    """
    if default_cap <= _CAP_WHEN_DRY:
        return default_cap
    try:
        rows = conn.execute(
            """SELECT detail FROM run_log WHERE kind='hot_refresh'
                AND detail LIKE ? ORDER BY ts DESC LIMIT ?""",
            (f"{platform} ids=%", _NOYIELD_PATIENCE)).fetchall()
    except Exception:  # noqa: BLE001 —— 判据取不到就按原名额跑，绝不因此少采
        return default_cap
    if len(rows) < _NOYIELD_PATIENCE:
        return default_cap
    for r in rows:
        det = (r[0] if not isinstance(r, dict) else r.get("detail")) or ""
        m = re.search(r"new_comments=(\d+)", det)
        if not m or int(m.group(1)) > 0:
            return default_cap
    print(f"[hot] {platform} 近 {_NOYIELD_PATIENCE} 次热帖刷新新增评论均为 0 → "
          f"名额收窄 {default_cap} → {_CAP_WHEN_DRY}（刷出新评论即恢复）")
    return _CAP_WHEN_DRY


def hot_items_by_platform(conn, per_platform: int = 30, days: int = 7,
                          min_hot: int = 100) -> dict[str, list[str]]:
    """近 7 天热度 Top N（每平台）→ {platform: [id_or_url, ...]}。

    ID 形态见 detail_id_form：wb/dy/tt/tieba 用裸帖子 ID，xhs/bili/ks/zhihu 用
    完整 URL（无 URL 则跳过并提示）。

    属地过滤（2026-10-22）：先过 is_shudi_text 再计入每平台名额。
    改前 314 条候选里 266 条（85%）是非属地全国热帖——detail 直采配额被它们吃掉，
    而它们抓回来也进不了报告（report/简报都按属地过滤）。过滤放在「取满 N 条」
    之前，保证每个平台的名额都留给本地帖。
    """
    arts = get_hot_articles(conn, days=days, min_hot=min_hot)
    per: dict[str, list[str]] = {}
    skipped_nourl: dict[str, int] = {}
    skipped_nonlocal = 0
    # 每平台名额：默认 per_platform，若该平台近几次刷新都无收益则收窄（2026-12-15）
    cap_cache: dict[str, int] = {}

    def _cap(pf: str) -> int:
        if pf not in cap_cache:
            cap_cache[pf] = _hot_refresh_cap(conn, pf, per_platform)
        return cap_cache[pf]

    for a in arts:
        if not is_shudi_text(a.get("content") or ""):
            skipped_nonlocal += 1
            continue
        pf = a["platform"]
        if len(per.get(pf, [])) >= _cap(pf):
            continue
        form = detail_id_form(pf, a["id"], a.get("url"))
        if form is None:
            skipped_nourl[pf] = skipped_nourl.get(pf, 0) + 1
            continue
        per.setdefault(pf, []).append(form)
    if skipped_nourl:
        print(f"[hot] 缺 URL 跳过 detail 直采：{skipped_nourl}")
    if skipped_nonlocal:
        print(f"[hot] 属地过滤：{skipped_nonlocal} 条非属地热帖不占刷新配额")
    return per


def negative_refresh_ids(conn, days: int = 7, per_platform: int = 20,
                         min_heat: int = 2, max_heat: int = 100) -> dict[str, list[str]]:
    """近 N 天「负面 ∧ 属地未排除 ∧ 热度∈[min_heat, max_heat)」帖 → detail 刷新候选。

    2026-09 计数回写改造。定位是热帖刷新的**增量补充**，不与 hot_items_by_platform
    重叠：那条覆盖热度 ≥100（含负面热帖），本函数只管热度 [2,100) 的"温吞负面帖"——
    既够不上热榜刷新门槛、又高于近零互动噪音，正是最可能随时间发酵成事件的预警个案。
    降序取 Top N = 优先刷「接近 100 门槛、最可能爆发」的那批，热度真涨过 100 后自动
    毕业进热帖刷新通道；一直低迷的静态帖交给「搜索重命中自动 bump」兜底，不占 detail 配额。
    注：主通路其实是 ingest_platform 对任何重复命中帖的自动 bump；本通道是给
    增长候选的定向保底。ID 形态同 hot_items_by_platform（detail_id_form）。
    """
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT p.id, p.platform, p.url,
                  (p.liked_count + p.comment_count + p.share_count) AS hot_score
             FROM posts p JOIN analyses a ON a.post_id = p.id
            WHERE a.sentiment = 'neg'
              AND (a.is_local_issue IS NULL OR a.is_local_issue = 1)
              AND COALESCE(p.is_local, 1) = 1
              AND p.published_at >= ?
              AND (p.liked_count + p.comment_count + p.share_count) >= ?
              AND (p.liked_count + p.comment_count + p.share_count) < ?
            ORDER BY p.platform, hot_score DESC""",
        (cutoff, min_heat, max_heat)).fetchall()
    per: dict[str, list[str]] = {}
    for a in (dict(r) for r in rows):
        pf = a["platform"]
        if len(per.get(pf, [])) >= per_platform:
            continue
        form = detail_id_form(pf, a["id"], a.get("url"))
        if form is None:
            continue
        per.setdefault(pf, []).append(form)
    return per


# ---------------- 批次简报 ----------------

def window_stats(conn, start: datetime, end: datetime) -> dict:
    """窗口内帖子/评论统计（简报用，含历史运行入库的帖子）。

    2026-10-22 补 posts_local：同窗口内「正文命中属地词」的帖数（is_shudi_text，
    与事件聚合/负面预警/晚报同口径）。简报此前只报窗口总帖数（含非属地），
    实测近 24h 1021 帖里属地仅 64 帖（6%），读者会把全国性内容当成太原采集量。
    posts/comments 仍为全量口径（采集量），posts_local 为属地口径，两者并列展示。

    2026-10-22 P3 补 comments_local：评论数此前只有全量口径——窗口 1004 帖里
    941 条是非属地内容，它们的评论也被算进「窗口内相关评论」，与上面刚做的
    帖数双口径自相矛盾。现在评论同样给属地口径（属地帖的评论）。
    属地判定优先用物化列 posts.is_local（避免逐帖跑词库），NULL 时回落实时判定。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    posts = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at < ?",
        (s, e)).fetchone()["c"]
    comments = conn.execute(
        """SELECT COUNT(*) c FROM comments c JOIN posts p ON c.post_id = p.id
           WHERE c.published_at >= ? AND c.published_at < ?""",
        (s, e)).fetchone()["c"]
    per_pf = {r["platform"]: r["c"] for r in conn.execute(
        """SELECT platform, COUNT(*) c FROM posts
           WHERE published_at >= ? AND published_at < ? GROUP BY platform""",
        (s, e))}
    local = 0
    local_ids: list[str] = []
    for r in conn.execute(
            "SELECT id, content, is_local FROM posts"
            " WHERE published_at >= ? AND published_at < ?", (s, e)):
        flag = r["is_local"]
        ok = is_shudi_text(r["content"] or "") if flag is None else bool(flag)
        if ok:
            local += 1
            local_ids.append(r["id"])
    # 评论按属地帖归属统计（分块 IN，避免 SQLite 变量数上限）
    comments_local = 0
    for i in range(0, len(local_ids), 400):
        chunk = local_ids[i:i + 400]
        qm = ",".join("?" * len(chunk))
        comments_local += conn.execute(
            f"""SELECT COUNT(*) c FROM comments
                WHERE post_id IN ({qm}) AND published_at >= ? AND published_at < ?""",
            (*chunk, s, e)).fetchone()["c"]
    return {"posts": posts, "posts_local": local,
            "comments": comments, "comments_local": comments_local,
            "per_platform": per_pf}


def _warn_sig(text: str, n: int = 220) -> str:
    """预警去重用的正文指纹：去话题标签符号/空白，取前 n 字。"""
    return re.sub(r"[#\s\u200b\u3000]+", "", text or "")[:n]


def _bigrams(t: str) -> set[str]:
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _is_same_event(a: str, b: str, threshold: float | None = None) -> bool:
    """同一事件判定：二元组 Jaccard（对词序/#话题标签位置不敏感）。

    用于负面预警表的「同事件合并」。一次事件常被多平台转载、并被多组
    「场景词×负面词」同时命中（实测居委会借拆迁款一事件占 45 行），
    不合并的话 Top 表会被同一起事件塞满。

    阈值实测校准（2026-10-22，居委会事件 7 条不同写法）：
      同事件两两相似度 0.22～1.00；无关内容 0.01～0.08 → 取 0.22 分得很开。
    可在 config/warn_rules.yaml 的 dedupe.jaccard 调整。
    """
    if not a or not b:
        return False
    if a[:24] == b[:24]:
        return True
    # 短帖/视频文案：词面相似度会被话题标签稀释（如「怕你乱花钱，我来帮你花？
    # 太原一居委会借居民拆迁款逾期12年#威观点#」），改用「共享 10 字以上连续片段」兜底。
    # 10 字取的是实测值：同事件最小共享片段「居委会借居民拆迁款」=10；
    # 通用机构名（太原市小店区=6、「XX物业管理有限公司」类）不会误并。
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if sm.find_longest_match(0, len(a), 0, len(b)).size >= 10:
        return True
    if threshold is None:
        threshold = _dedupe_threshold()
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return False
    return len(A & B) / len(A | B) >= threshold


_DEDUPE_T = None


def _dedupe_threshold() -> float:
    """从 warn_rules.yaml 读 dedupe.jaccard（缺省 0.22，读一次后缓存）。"""
    global _DEDUPE_T
    if _DEDUPE_T is None:
        _DEDUPE_T = 0.22
        try:
            with open(CONFIG_DIR / "warn_rules.yaml", encoding="utf-8") as f:
                v = (yaml.safe_load(f) or {}).get("dedupe", {}).get("jaccard")
            if v is not None:
                _DEDUPE_T = float(v)
        except Exception:  # noqa: BLE001 —— 配置缺失/损坏时用默认值，不阻断简报
            pass
    return _DEDUPE_T


def top_warnings(conn, start: datetime, end: datetime, limit: int = 10):
    """窗口内负面预警 Top N（按热度降序）+ LLM 真假复核。

    只保留「正文命中属地词」的帖（is_shudi_text，与晚报 _is_shudi 口径一致），
    避免全国性帖因命中场景+负面词混入批次简报的负面预警（2026-08-28 核查发现）。
    2026-10-22 起 warnings 只存「强共现」（同句 + 间隔≤max_gap + 未命中排除搭配），
    evidence 为两词共现片段，随表展示供人工核验（见 config/warn_rules.yaml）。

    返回 (展示列表, 折叠列表)：
      - 展示列表 = 复核为真 / 未复核的，上限 limit；
      - 折叠列表 = 判为误报的（带 review_reason，fold_kind='llm'）
        与第二道闸挡下的外地事件（fold_kind='nonlocal'），简报脚注列出，不删库。
    复核取 limit*2 候选、单次调用、结果缓存（pipeline/warn_review.py）。

    二道闸（2026-10-22 P3）：正文命中属地词只是第一道闸，本地媒体署名转发
    全国新闻仍会漏过（「（来源：黄河新闻网）」类）。analyses.is_local_issue
    显式为 0（分析层判定事件主体不在太原）→ 折叠，不进 Top 表。
    NULL（未分析/模型拿不准）保守保留，与晚报 _post_nonlocal 口径一致。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT w.scene_word, w.neg_word, w.scene_category, w.neg_category,
                   w.evidence, w.source, w.model_risk,
                   p.id, p.platform, p.content, p.url,
                   a.is_local_issue AS li,
                   (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                    +COALESCE(p.share_count,0)) AS heat
           FROM warnings w JOIN posts p ON p.id = w.post_id
           LEFT JOIN analyses a ON a.post_id = p.id
           WHERE p.published_at >= ? AND p.published_at < ?
           ORDER BY heat DESC, p.published_at DESC""",
        (s, e)).fetchall()
    out = []
    gate_folded: list[dict] = []
    for r in rows:
        if not is_shudi_text(r["content"] or ""):
            continue
        d = dict(r)
        d["content"] = (r["content"] or "")[:400]
        if d.get("li") == 0:
            d["review"] = False
            d["review_reason"] = "分析层判为外地事件"
            d["fold_kind"] = "nonlocal"
            if len(gate_folded) < 30:
                gate_folded.append(d)
            continue
        out.append(d)
        if len(out) >= limit * 4:   # 多取几倍：先合并同事件，再供复核折叠，仍能填满表
            break

    # 同事件合并（2026-10-22）：按正文相似度聚簇，保留热度最高的一条，dup_n 记重复条数
    merged: list[dict] = []
    for d in out:
        sig = _warn_sig(d["content"])
        hit = next((k for k in merged if _is_same_event(sig, k["_sig"])), None)
        if hit is not None:
            hit["dup_n"] += 1
            continue
        d["_sig"] = sig
        d["dup_n"] = 1
        merged.append(d)
    out = merged[: limit * 2]

    try:
        from warn_review import review_warnings
        shown, folded = review_warnings(conn, out, limit=limit)
    except Exception as exc:  # noqa: BLE001 —— 复核不可用 → 原样展示
        print(f"[brief][warn] LLM 复核不可用，按未复核展示: {exc}")
        shown, folded = out[:limit], []
        for w in shown:
            w.setdefault("review", None)
            w.setdefault("review_reason", "")
    for w in folded:
        w["fold_kind"] = "llm"
    if gate_folded:
        print(f"[brief][warn] 二道闸：{len(gate_folded)} 条正文命属地但分析层判为外地事件，"
              f"折叠不展示")
    return shown, gate_folded + folded


# ---------------- 事件聚合（事件维度，LLM 语义归组） ----------------

PF_NAME = {"wb": "微博", "xhs": "小红书", "dy": "抖音", "tt": "今日头条",
           "site": "官媒网站", "bili": "B站", "zhihu": "知乎", "ks": "快手", "tieba": "贴吧"}

# 单帖事件下限（2026-11-06）：互动热度 ≥ 1 万的属地孤帖也进事件区，
# 避免单源突发热点（只有 1 帖）被「≥2 帖才算事件」整条过滤掉。
SINGLE_HOT_MIN = 10000


def _cell(v) -> str:
    """markdown 表格单元格：去换行、转义竖线。"""
    return re.sub(r"[\r\n]+", " ", str(v or "")).replace("|", "∣")


def _ts_disp(ts) -> str:
    """时间显示 'MM-DD HH:MM'（库内为 'YYYY-MM-DD HH:MM:SS' 本地时间字符串）。"""
    s = str(ts or "")
    if len(s) >= 16:
        return f"{s[5:10]} {s[11:16]}"
    return s[:10] or "-"


def _hashtag_set(text: str) -> set[str]:
    """提取正文里的 #话题标签#（微博/抖音共通的事件锚点），小写去空白。

    只收 ≥6 字的标签——短标签（#高考#、#加油#）是泛话题，作事件锚点会误并。
    """
    if not text:
        return set()
    return {t.strip().lower() for t in re.findall(r"#([^#\n]{6,40})#", text)
            if t.strip()}


def _merge_inherited_members(all_rows, out: list[dict], covered: set[str]) -> int:
    """事件级属地继承（2026-11-09）：正文无属地词的窗口帖，与已归组事件的成员
    共享话题标签或文本高度相似 → 并入该事件（同一事件=同一发生地）。

    背景：事件候选按属地过滤（2026-10-22 防「中国闪身步」类全国热帖混入），
    但同一事件的转载/外地视角讨论（正文不带「太原/山西」）也被挡在外面——
    11-06 跟岗教师事件 47 帖里 6 条因此进不了事件区。继承的前提是**事件本身
    已由属地成员确认**（out 里的事件全部由属地帖归组而来），故继承不会把
    外地事件放进事件区；全非属地事件不吸收任何帖（口径不变）。

    匹配规则（保守，宁缺勿滥）：
    - 只看窗口内热度 Top 100 的非属地帖（避免长尾噪声帖被误并）；
    - 三选一：话题标签交集（标签 ≥6 字）／ jieba 关键词 Top8 重叠 ≥2
      （中文改写场景比字符相似度鲁棒：转载常见「薪酬→薪资」同义替换）／
      正文前 200 字相似度 ≥0.55（difflib，兜底无关键词的长帖）；
    - analyses.is_local_issue=0（LLM 显式判外地）的不并。
    返回并入帖数。
    """
    import difflib
    try:
        import jieba.analyse as _ja
        _kw = lambda t: set(_ja.extract_tags(t or "", topK=8))
    except Exception:  # noqa: BLE001 —— jieba 不可用则退化到标签+相似度
        _kw = lambda t: set()
    cand = []
    for r in all_rows:
        d = dict(r)
        if str(d["id"]) in covered:
            continue
        if d.get("li") == 0:            # 分析层显式判外地 → 不继承
            continue
        if is_shudi_text(d.get("content") or ""):
            continue                    # 属地判定漏网/口径差异，归组候选已含
        if heat_of(d) < 10:             # 近零互动长尾帖不参与（防误并+省算力）
            continue
        cand.append(d)
    cand.sort(key=heat_of, reverse=True)
    cand = cand[:100]
    n = 0
    for d in cand:
        tags = _hashtag_set(d.get("content") or "")
        kws = _kw(d.get("content") or "")
        norm = re.sub(r"\s+", " ", (d.get("content") or "")).strip()[:200]
        for ev in out:
            # 事件级关键词池：全部属地成员正文的关键词并集（覆盖事件的多个侧面表述）
            if kws:
                ev_kws: set[str] = set()
                for m in ev["posts"]:
                    ev_kws |= _kw(m.get("content") or "")
            hit = False
            for m in ev["posts"]:
                if tags and (tags & _hashtag_set(m.get("content") or "")):
                    hit = True
                    break
                if kws and len(kws & ev_kws) >= 2:
                    hit = True
                    break
                mc = re.sub(r"\s+", " ", (m.get("content") or "")).strip()[:200]
                if norm and mc and difflib.SequenceMatcher(None, norm, mc).ratio() >= 0.55:
                    hit = True
                    break
            if not hit:
                continue
            ev["posts"].append(d)
            ev["heat"] = sum(heat_of(p) for p in ev["posts"])
            ev["post_count"] = len(ev["posts"])
            ev["single"] = False
            ev["platforms"] = "·".join(sorted({PF_NAME.get(p["platform"], p["platform"])
                                               for p in ev["posts"]}))
            ev["first_ts"] = min(str(p.get("published_at") or "") for p in ev["posts"])
            covered.add(str(d["id"]))
            n += 1
            break                       # 一帖只并入一个事件（热度最高者优先）
    if n:
        print(f"[brief][events] 事件级属地继承：{n} 条无属地词帖按标签/相似度并入已确认事件")
    return n


def window_events(conn, start: datetime, end: datetime,
                  top_n: int = 80) -> list[dict] | None:
    """窗口内帖子做事件归组：热度 Top top_n 帖一次本地 vLLM 调用，
    把「多篇稿件讨论同一事件」合并为一个事件；数值（热度/平台/时间）全部用 DB 实测重算。

    属地过滤（2026-10-22）：参与归组的帖子先过 is_shudi_text（与 top_warnings
    同口径）。搜索词含"太原"（如「闪身到太原赏秋景」）或单搜配置词（如「火灾」）
    抓回的全国性热帖，此前以高热度混入事件区（中国闪身步/中缅救火/印尼客轮火灾，
    2026-10-21 full 批核查）；2026-10-22 P3 起同时消费 analyses.is_local_issue
    （第二道闸，显式 0 剔除、NULL 保留），与预警区口径完全对齐。
    与 2026-08-28 预警区修复同类，本次事件区同步收口。

    返回：
    - 事件列表（可为空）：每项含 name/sentiment/risk/summary/suggestion/heat/
      post_count/platforms/first_ts/posts（posts 为 DB 行 dict，含 url）；
    - None：LLM 调用/解析失败 —— 调用方按逐帖降级展示，绝不阻断批次简报；
      属地过滤后不足 2 帖返回 []（简报显示"未发现多帖同事件"）。
    """
    s = start.strftime("%Y-%m-%d %H:%M:%S")
    e = end.strftime("%Y-%m-%d %H:%M:%S")
    total_n = conn.execute(
        "SELECT COUNT(*) c FROM posts WHERE published_at >= ? AND published_at < ?",
        (s, e)).fetchone()["c"]
    # 先属地过滤、再取热度 Top N（2026-10-22 修正顺序）：
    # 旧写法是 SQL 先 LIMIT top_n 再在 Python 里过滤属地，导致全国热帖先把 Top80 名额
    # 占满——实测近 24h Top80 中属地仅 15 帖，事件归组样本被压到几乎失效。
    # 属地判定 must 看正文，SQL 里做不到，故按热度降序取窗口全量候选（窗口由批次固定，
    # 24h 量级 1k~4k 帖），Python 过滤完再截 top_n。
    rows = conn.execute(
        """
        SELECT p.id, p.platform, p.keyword, p.content, p.url,
               p.comment_count, p.liked_count, p.share_count, p.published_at,
               a.sentiment, a.risk, a.topic, a.is_local_issue AS li
        FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
        WHERE p.published_at >= ? AND p.published_at < ?
        ORDER BY (COALESCE(p.liked_count,0)+COALESCE(p.comment_count,0)
                  +COALESCE(p.share_count,0)) DESC, p.published_at DESC""",
        (s, e)).fetchall()
    # 第一道闸：非属地帖不参与事件归组（正文判定，搜索词不作证据——与 is_shudi_text 口径一致）
    gated = [r for r in rows if is_shudi_text(r["content"] or "")]
    # 第二道闸（2026-10-22 P3）：分析层显式判为外地事件（is_local_issue=0）的剔除。
    # 本地媒体署名的外地新闻正文常带媒体标签里的城市名，第一道闸挡不住；NULL 保守保留。
    local_rows = [r for r in gated if r["li"] != 0]
    dropped_text = len(rows) - len(gated)
    dropped_llm = len(gated) - len(local_rows)
    if dropped_text or dropped_llm:
        print(f"[brief][events] 属地过滤：窗口 {len(rows)} 帖中剔除非属地 {dropped_text} 帖、"
              f"分析层判外地 {dropped_llm} 帖，取属地热度 Top {top_n} 参与归组")
    all_rows = rows                     # 全窗口行（含非属地），供事件级属地继承合并
    rows = local_rows[:top_n]
    if len(rows) < 2:
        return []
    by_id: dict[str, dict] = {}
    posts = []
    for r in rows:
        d = dict(r)
        d["content"] = re.sub(r"\s+", " ", d.get("content") or "").strip()[:120]
        d["sentiment"] = d.get("sentiment") or "未知"
        d["risk"] = d.get("risk") or "未知"
        by_id[d["id"]] = d
        posts.append(d)
    valid_ids = set(by_id)
    try:
        from events import build_prompt, parse_events
        from llm import chat
        text = chat(build_prompt(posts, 1, 1), temperature=0.2, max_tokens=4000)
        evs = parse_events(text, valid_ids)
    except Exception as exc:
        print(f"[brief][events] 事件归组不可用，降级逐帖展示: {exc}")
        return None
    out = []
    covered: set[str] = set()
    for ev in evs:
        members = [by_id[i] for i in ev.get("post_ids", []) if i in by_id]
        if not members:
            continue
        # 单帖事件的去留（2026-11-06）：多帖归组仍要求 ≥2 帖，但**单条高热孤帖**
        # 不能整条丢掉——2026-11-05「太原学校招聘薪酬为0」只有 1 帖，事件区完全看不到。
        # 规则：成员仅 1 帖且互动热度 ≥ SINGLE_HOT_MIN 时保留，标为「单帖」。
        if len(members) == 1 and heat_of(members[0]) < SINGLE_HOT_MIN:
            continue
        covered.update(str(m["id"]) for m in members)
        out.append({
            "name": str(ev.get("name") or "未命名事件")[:30],
            "sentiment": str(ev.get("sentiment") or ""),
            "risk": str(ev.get("risk") or ""),
            "summary": str(ev.get("summary") or ""),
            "suggestion": str(ev.get("suggestion") or ""),
            "heat": sum(heat_of(m) for m in members),
            "post_count": len(members),
            "single": len(members) == 1,
            "platforms": "·".join(sorted({PF_NAME.get(m["platform"], m["platform"])
                                          for m in members})),
            "first_ts": min(str(m.get("published_at") or "") for m in members),
            "posts": members,
        })
    # 兜底（2026-11-06）：模型归组通常不会把孤帖单独列成事件，这里把「没被任何事件
    # 覆盖、且热度 ≥ 阈值」的属地孤帖补成单帖事件，确保高热单源事件一定看得见。
    for r in rows:
        pid = str(r["id"])
        m = dict(r)          # heat_of 走 .get()，Row 不支持 → 先转 dict（2026-11-06）
        if pid in covered or heat_of(m) < SINGLE_HOT_MIN:
            continue
        _summ = re.sub(r"\s+", " ", (m.get("content") or "")).strip()
        out.append({
            "name": (_summ[:24] or "高热单帖"),
            "sentiment": str(m.get("sentiment") or "未知"),
            "risk": str(m.get("risk") or "未知"),
            "summary": _summ[:120],
            "suggestion": "",
            "heat": heat_of(m),
            "post_count": 1,
            "single": True,
            "platforms": PF_NAME.get(m["platform"], m["platform"]),
            "first_ts": str(m.get("published_at") or ""),
            "posts": [m],
        })
    # 事件级属地继承（2026-11-09）：无属地词帖按标签/相似度并入已确认属地事件
    #（同一事件=同一发生地；全非属地事件不吸收，2026-10-22 防外地热帖口径不变）
    _merge_inherited_members(all_rows, out, covered)
    out.sort(key=lambda x: x["heat"], reverse=True)
    print(f"[brief][events] 窗口内 {total_n} 帖 → 属地 {len(local_rows)} 帖，"
          f"取热度 Top {len(rows)} 参与归组")
    return out


# 风控/登录失败标记（与 collect_social._RISK_MARKERS 同口径；此处内联避免循环导入）。
# 命中即说明该平台本次运行受风控/登录失效影响，简报需显式标注（否则只有 rc 码，
# 邮件里看不出「xhs 是 461 风控挂的」）。
_BRIEF_RISK_MARKERS = ("461", "216", "blocked", "captcha", "登录已过期", "datafetcherror")


def _pf_risk_marker(platform: str) -> str | None:
    """扫描该平台 crawl.log 最近一次运行段，返回首个风控/登录标记；未见返回 None。"""
    log_path = ROOT / "logs" / f"{platform}_crawl.log"
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    sep = f"crawl {platform} ====="
    idx = text.rfind(sep)
    seg = (text[idx:] if idx != -1 else text)
    # 09-15 修正（与 collect_social.last_risk_marker 同步）：只在 WARNING/ERROR 行找
    # 标记——成功采集的 INFO 行会打印帖/评论 JSON，creator_hash 等字段可能恰好含
    # "461" 子串（实测 creator_hash '461b652b…' 触发假 461 标注到简报）。
    # 12-17 再同步：认**级别字段**而不是正文 error 字样，数字用词边界。
    # 原逻辑会把 xhs 一条 INFO 行 `nickname:'ERROR 404' + height:2160` 判成 216 风控，
    # 连带把简报标成「216 风控」并熔断 24h。详见 collect_social.last_risk_marker 注释。
    _level_re = re.compile(r"MediaCrawler (?:WARNING|ERROR|CRITICAL) \(")
    _num_re = {m: re.compile(rf"(?<![0-9]){m}(?![0-9])")
               for m in _BRIEF_RISK_MARKERS if m.isdigit()}
    in_tb = False
    for line in seg.splitlines():
        low = line.lower()
        is_level = bool(_level_re.search(line))
        if line.lstrip().startswith("Traceback (most recent call last)"):
            in_tb = True
        elif is_level:
            in_tb = False
        if not (is_level or in_tb):
            continue
        for m in _BRIEF_RISK_MARKERS:
            if m.isdigit():
                if _num_re[m].search(line):
                    return m
            elif m in low:
                return m
    return None


def _chunk_cell(s: dict) -> str:
    """「分片/风控」列（B.1）：`done/total 片`，有风控标记则追加标记与熔断/预算说明。

    crawl_by_ids / crawl 的 stats_out 才有这些键；T3 与旧数据（只带 rc）返回 '-'。
    """
    total = s.get("chunks_total")
    if not total:
        return "-"
    done = s.get("chunks_done", 0)
    txt = f"{done}/{total} 片"
    markers = [m for m in (s.get("markers") or []) if m]
    if markers:
        uniq: list[str] = []
        for m in markers:
            if m not in uniq:
                uniq.append(m)
        txt += f"（风控标记 {'/'.join(uniq[:3])}"
        if s.get("breaker_tripped"):
            txt += "·已熔断"
        txt += "）"
    if s.get("chunks_skipped"):
        txt += f" 弃 {s['chunks_skipped']} 片"
    if s.get("budget_hit") and not s.get("breaker_tripped"):
        txt += "（到预算上限）"
    return txt


def build_batch_brief(conn, batch: str, start: datetime, end: datetime,
                      crawl_stats: dict, prune: dict, hot_stats: dict,
                      app_stats: dict | None = None,
                      events: list[dict] | None = None,
                      comment_stats: dict | None = None) -> str:
    """批次简报 markdown（DB 为主；事件聚合为 LLM 可选，None 时降级逐帖）。

    crawl_stats: {platform: {rc, new_posts, new_comments[, chunks_*, markers, breaker_tripped]}}
    prune: prune_posts 返回（仅对本次新增生效）
    hot_stats: {platform: {ids, rc, new_posts, new_comments}} 或 {}（增量批次无热帖刷新）
    app_stats: run_application_layer 返回 或 None
    events: window_events 返回（事件 dict 列表）；None = LLM 不可用 → 标注降级
    comment_stats: 评论补齐批返回（B.1 解耦）；None/{} = 旧口径未拆评论
    """
    ws = window_stats(conn, start, end)
    pf_names = {"wb": "微博", "xhs": "小红书", "dy": "抖音", "tt": "今日头条", "site": "官媒网站",
                "wb_t3": "微博·同城热搜", "dy_t3": "抖音·太原热点",
                "bili": "B站", "zhihu": "知乎", "ks": "快手", "tieba": "贴吧"}
    L: list[str] = []
    L.append(f"# 舆情爬取批次简报 · {batch} 点批次")
    L.append("")
    L.append(f"> 窗口 **[{start:%Y-%m-%d %H:%M}, {end:%Y-%m-%d %H:%M})**（固定窗口，铁律 #1）")
    L.append("> 抓取层零损失：仅对本次运行新增帖子做窗口/AND 剪枝；历史帖子与全部评论永不删除。")
    L.append("")
    L.append("## 爬取与入库（本次运行）")
    L.append("")
    L.append("| 平台 | 爬取状态 | 分片/风控 | 新增帖子 | 新增评论 |")
    L.append("|---|---|---|---|---|")
    for pf, s in crawl_stats.items():
        rc = "OK" if s.get("rc") == 0 else {4: "跳过（冷却中）"}.get(s.get("rc"), f"退出码 {s.get('rc')}")
        risk = s.get("risk_marker") or _pf_risk_marker(pf)
        if risk:
            rc = f"[风控] 标记 `{risk}`" + (f"（退出码 {s.get('rc')}）" if s.get("rc") not in (0, 4) else "")
        elif s.get("rc") == 4:
            pass
        L.append(f"| {pf_names.get(pf, pf)} | {rc} | {_chunk_cell(s)} "
                 f"| {s.get('new_posts', 0)} | {s.get('new_comments', 0)} |")
    if not crawl_stats:
        L.append("| - | （未爬取） | - | - | - |")
    L.append("")
    L.append(f"剪枝（仅新增 {sum(s.get('new_posts', 0) for s in crawl_stats.values())} 帖）："
             f"保留 {prune.get('kept', 0)} | 出窗删 {prune.get('dropped_window', 0)} "
             f"| AND 不满足删 {prune.get('dropped_filter', 0)}")
    L.append("")
    L.append("## 窗口统计（库内，含历史运行）")
    L.append("")
    per = " ｜ ".join(f"{pf_names.get(k, k)} {v}" for k, v in sorted(ws["per_platform"].items())) or "无"
    n_local = ws.get("posts_local", 0)
    n_all = ws["posts"]
    L.append(f"- 窗口内帖子 **{n_all}** 条（{per}）")
    L.append(f"- 其中正文命中属地（太原）**{n_local}** 条"
             f"（{n_local * 100 // max(n_all, 1)}%，"
             f"另有 {n_all - n_local} 条为全国性/外地内容，仅计入采集量、不进事件与预警）")
    n_cmt = ws.get("comments", 0)
    n_cmt_local = ws.get("comments_local", 0)
    L.append(f"- 窗口内相关评论 **{n_cmt}** 条"
             + (f"（其中属地帖评论 **{n_cmt_local}** 条，"
                f"其余 {n_cmt - n_cmt_local} 条属外地/全国帖，不计入后续章节）"
                if n_cmt else ""))
    L.append("")
    # ---- 事件聚合（事件维度：LLM 把多帖同事件合并；数值以 DB 实测重算） ----
    L.append("## 事件聚合（窗口内，多帖同事件合并）")
    L.append("")
    if events is None:
        L.append("> ⚠️ LLM 事件归组本次不可用（服务未启动/调用失败），其余章节仍按逐帖展示。")
        L.append("")
    elif not events:
        L.append("窗口内未发现多帖同事件。")
        L.append("")
    else:
        L.append("| # | 事件 | 情感 | 风险 | 帖数 | 平台 | 总热度 | 摘要 |")
        L.append("|---|------|------|------|------|------|--------|------|")
        for i, ev in enumerate(events[:10], 1):
            L.append(f"| {i} | {_cell(ev['name'])} | {_cell(ev['sentiment'])} "
                     f"| {_cell(ev['risk'])} | {ev['post_count']} "
                     f"| {_cell(ev['platforms'])} | {ev['heat']} | {_cell(ev['summary'])} |")
        L.append("")
        # 详情块与上面的摘要表同为 events[:10]（events 已按 heat 降序），
        # 因此「第 i 行摘要 ↔ 第 i 个详情块」一一对应，页面可点击摘要行跳到详情。
        # 旧版详情只展开 5 个，18 点批 8 个事件时后 3 个只有摘要没有明细（2026-12-16 修）。
        for i, ev in enumerate(events[:10], 1):
            L.append(f"**事件 {i} · {ev['name']}**（{ev['post_count']} 帖 · "
                     f"总热度 {ev['heat']} · 首发 {_ts_disp(ev['first_ts'])}）")
            L.append("")
            if ev.get("summary"):
                L.append(f"> {ev['summary']}")
                L.append("")
            # 表头列数必须与下方数据单元格一致（平台/发布时间/热度/内容摘录/链接 共 5 列）。
            # 旧版表头多写了「源帖」一列（6 表头 vs 5 数据），导致整行左移一格：
            # 「发布时间」列显示成了热度值（2026-12-16 修复）。
            L.append("| 平台 | 发布时间 | 热度 | 内容摘录 | 链接 |")
            L.append("|------|----------|------|----------|------|")
            for p in sorted(ev["posts"], key=heat_of, reverse=True):
                link = f"[打开]({p['url']})" if p.get("url") else "-"
                L.append(f"| {pf_names.get(p['platform'], p['platform'])} "
                         f"| {_ts_disp(p.get('published_at'))} | {heat_of(p)} "
                         f"| {_cell(p.get('content') or '')[:40]} | {link} |")
            if ev.get("suggestion"):
                L.append("")
                L.append(f"> 建议: {ev['suggestion']}")
            L.append("")
    if comment_stats:
        L.append("## 评论补齐（B.1 评论/搜索解耦批）")
        L.append("")
        L.append("> 搜索批不抓评论（快、稳）；本批存活帖按热度降序走 detail 直采补评论。"
                 "本步失败/到预算只丢评论，不丢帖子、不丢简报。")
        L.append("")
        L.append("| 平台 | 目标帖 | 补齐评论 | 分片/风控 | 状态 |")
        L.append("|---|---|---|---|---|")
        for pf, s in comment_stats.items():
            if s.get("soft_stopped"):
                state = "软停跳过"
            elif s.get("budget_hit"):
                state = "阶段预算到点，放弃剩余"
            elif s.get("breaker_tripped"):
                state = "熔断（连续风控 " + "/".join(sorted(set(s.get("markers") or [])))[:24] + "）"
            else:
                state = "OK" if s.get("rc") in (0, None) else f"退出码 {s.get('rc')}"
            L.append(f"| {pf_names.get(pf, pf)} | {s.get('ids', 0)} | {s.get('new_comments', 0)} "
                     f"| {_chunk_cell(s)} | {state} |")
        L.append("")
    if hot_stats:
        L.append("## 7 天热帖评论增量刷新")
        L.append("")
        L.append("| 平台 | 直采 | 新增帖子 | 新增评论 | 分片/风控 |")
        L.append("|---|---|---|---|---|")
        for pf, s in hot_stats.items():
            rc = ("跳过（本批有风控标记）" if s.get("risk")
                  else ("OK" if s.get("rc") == 0
                        else {4: "跳过（冷却中）"}.get(s.get("rc"), f"退出码 {s.get('rc')}")))
            L.append(f"| {pf_names.get(pf, pf)} | {s.get('ids', 0)} 条（{rc}） "
                     f"| {s.get('new_posts', 0)} | {s.get('new_comments', 0)} | {_chunk_cell(s)} |")
        L.append("")
    warns, folded = top_warnings(conn, start, end)
    L.append(f"## 负面预警（场景词 ∧ 负面信号词，同句近距，窗口内 Top {len(warns)}）")
    L.append("")
    if warns:
        n_model = sum(1 for w in warns if w.get("source") == "model")
        reviewed = sum(1 for w in warns if w.get("review") is not None)
        L.append("> 判定：双路触发（2026-10-27 起）。**词表路**：场景词与负面词须同一句、"
                 "间隔≤40 字，且负面词不在「难道/难题/急难愁盼/贵州/温差/治理污染」等排除搭配内"
                 "（config/warn_rules.yaml），「命中片段」为两词共现原文，可直接核对；"
                 "**模型路**：情感分析判负面 ∧ 风险分≥0.5 且词表未命中，表中「模型研判」行"
                 "的命中片段为模型摘要。"
                 + (f" 本表词表路已过 LLM 复核（{reviewed} 条），模型路免复核。" if reviewed else
                    " 本次 LLM 复核不可用，词表路未复核。"))
        L.append("")
        L.append("| 场景词 | 负面词 | 场景/负面类别 | 平台 | 热度 | 命中片段 | 帖子 |")
        L.append("|---|---|---|---|---|---|---|")
        for w in warns:
            content = (w["content"] or "").replace("|", "/").replace("\n", " ")
            link = f"[链接]({w['url']})" if w["url"] else "-"
            if w.get("source") == "model":
                # 模型路：场景词/负面词是占位词，展示风险分更有信息量
                scene = f"模型研判(risk {w.get('model_risk') or 0:.2f})"
                cats = "模型驱动/-"
            else:
                scene = w["scene_word"]
                cats = f"{w['scene_category'] or '-'}/{w['neg_category'] or '-'}"
            ev = (w["evidence"] or "").replace("|", "/").replace("\n", " ")
            dup = w.get("dup_n") or 1
            if dup > 1:
                ev = f"{ev or '-'}（同事件另 {dup - 1} 条转载/组合命中，已合并）"
            L.append(f"| {scene} | {w['neg_word']} | {cats} "
                     f"| {pf_names.get(w['platform'], w['platform'])} | {w['heat']} "
                     f"| {ev or '-'} | {content[:26]}… {link} |")
        if folded:
            by_llm = [w for w in folded if w.get("fold_kind") != "nonlocal"]
            by_gate = [w for w in folded if w.get("fold_kind") == "nonlocal"]
            L.append("")

            def _fold_txt(ws):
                return "；".join(
                    f"{w['scene_word']}∧{w['neg_word']}「{(w.get('evidence') or '')[:18]}」"
                    f"（{w.get('review_reason') or '非负面语境'}）" for w in ws[:6])

            if by_llm:
                L.append(f"> LLM 复核判误报、已折叠 {len(by_llm)} 条（原始行保留在库，可追溯）："
                         + _fold_txt(by_llm))
            if by_gate:
                L.append(f"> 第二道闸折叠 {len(by_gate)} 条：正文命中属地词，但分析层判定"
                         f"事件主体不在太原（本地媒体转发外地新闻类），原始行保留在库："
                         + _fold_txt(by_gate))
    else:
        if folded:
            n_gate = sum(1 for w in folded if w.get("fold_kind") == "nonlocal")
            n_llm = len(folded) - n_gate
            parts = []
            if n_llm:
                parts.append(f"{n_llm} 条经 LLM 复核判为误报")
            if n_gate:
                parts.append(f"{n_gate} 条经第二道闸判为外地事件")
            L.append(f"（本窗口 {len(folded)} 条强共现预警全部折叠："
                     + "、".join(parts) + "；原始行保留在库。负面情感统计见上。）")
        else:
            L.append("（本窗口无「强共现」预警——场景词与负面词未在同一句内共现。"
                     "不等于无负面舆情：负面情感统计见上，跨句共现已按 2026-10-22 规则排除。）")
    L.append("")
    if app_stats:
        L.append("## 应用层（入库后处理）")
        L.append("")
        L.append(f"- 处理帖子 {app_stats.get('posts', 0)}：热点话题 {app_stats.get('hot_topic', 0)} "
                 f"| 场景 {app_stats.get('scene', 0)} | 类别 {app_stats.get('category', 0)}")
        L.append(f"- 负面预警（AND）{app_stats.get('warnings', 0)} 条 / "
                 f"{app_stats.get('warn_posts', 0)} 帖")
        L.append("")
    L.append(f"_生成时间 {datetime.now():%Y-%m-%d %H:%M:%S} · 太原舆情监测系统_")
    return "\n".join(L)


def push_batch_brief(conn, batch: str, start: datetime, end: datetime,
                     crawl_stats: dict, prune: dict, hot_stats: dict,
                     app_stats: dict | None = None, send: bool = True,
                     comment_stats: dict | None = None) -> Path:
    """生成简报 → 写 reports/ → （可选）邮件推送 → 记 runs 日志。返回文件路径。"""
    # 事件聚合（1 次 LLM 调用）：失败/服务不可用返回 None → 简报标注降级逐帖，绝不阻断批次
    events = None
    try:
        events = window_events(conn, start, end)
    except Exception as exc:
        print(f"[brief] 事件归组异常，降级逐帖展示: {exc}")
    md = build_batch_brief(conn, batch, start, end, crawl_stats, prune, hot_stats,
                           app_stats, events=events, comment_stats=comment_stats)
    REPORTS.mkdir(exist_ok=True)
    date_str = start.strftime("%Y-%m-%d")
    path = REPORTS / f"{date_str}-{batch}点批次-简报.md"
    path.write_text(md, encoding="utf-8")
    print(f"[brief] 已生成 {path}")
    # 批次简报同步进页面数据（web/data/reports.js）——否则白天看不到本批简报，
    # 要等 20:30 晚报跑完才被 collect_briefs 带进页面。失败不影响简报导盘与推送。
    try:
        from export_web import load_existing, collect_briefs, write_files
        store = load_existing()
        collect_briefs(store["days"])
        write_files(store)
        print("[brief] 页面数据已更新（批次简报）")
    except Exception as exc:  # noqa: BLE001
        print(f"[brief] 页面数据更新失败（不影响简报）: {type(exc).__name__}: {exc}")
    log_run(conn, "brief",
            f"{batch}点 窗口={start:%m-%d %H:%M}~{end:%m-%d %H:%M} "
            f"新增={sum(s.get('new_posts', 0) for s in crawl_stats.values())} "
            f"保留={prune.get('kept', 0)} 出窗={prune.get('dropped_window', 0)} "
            f"AND删={prune.get('dropped_filter', 0)}")
    if send:
        import notify
        notify.send_report(f"太原舆情爬取批次简报 {batch} 点 {start:%m-%d %H:%M}", md)
        print("[brief] 邮件已推送")
    return path
