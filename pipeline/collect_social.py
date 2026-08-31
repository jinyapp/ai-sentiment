"""驱动 MediaCrawler 采集微博/小红书/抖音 帖子+评论，并把 jsonl 落盘数据入库。

用法:
  python pipeline/collect_social.py                  # 采集 topics.yaml 配置的全部平台并入库
  python pipeline/collect_social.py --platforms wb   # 只采微博
  python pipeline/collect_social.py --ingest-only    # 跳过爬取，仅把已有 jsonl 入库
  python pipeline/collect_social.py --platforms wb --keywords "太原,晋源区"
                                                  # 指定关键词（运行时覆盖，不改 base_config）

首次运行每个平台会弹出浏览器要求扫码登录（小号！）；登录态保存在
vendor/MediaCrawler/{platform}_user_data_dir，之后定时任务可无人值守复用。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
from db import get_conn, insert_post, insert_comment, log_run  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MC_DIR = ROOT / "vendor" / "MediaCrawler"
RAW_DIR = ROOT / "data" / "social_raw"
UV_EXE = r"E:\miniconda3\Scripts\uv.exe"
# MediaCrawler venv 的 python：直接用它跑 main.py，绕开 `uv run`。
# 原因（2026-08-27 实测，DSH workspace-write 沙箱）：
#   1) uv 查询解释器要走 uv→python 管道，被沙箱拒绝（os error 5 拒绝访问）→ `uv run` 必挂；
#   2) uv 默认缓存 C:\Users\Administrator\AppData\Local\uv\cache 在工作区外，初始化同样被拒；
#   3) python 级 subprocess（文件重定向子进程）与直接启动 venv python 均正常。
# 若 venv 损坏，请在 vendor/MediaCrawler 下手动 `uv sync`（沙箱外/管理员终端执行）。
MC_PY = MC_DIR / ".venv" / "Scripts" / "python.exe"
TOPICS_YAML = ROOT / "config" / "topics.yaml"

# CDP 连真实 Chrome（2026-08-31 方案 B，运维笔记 #48）
# 原理：config/cdp.yaml enabled=true 时，MediaCrawler 用 CDP_CONNECT_EXISTING 连
# 「常开的真实 Chrome」（专用 profile + --remote-debugging-port=9222，由计划任务
# ai-sentiment-chrome-cdp 保活）。登录态在真实 Chrome 里、走真实浏览器指纹 →
# xhs 会话寿命远长于 Playwright 内置 Chromium 的 ~24-25h，免每天扫码。
# Chrome 未运行 → 回落标准 Playwright（cookie/qrcode，老行为）。
CDP_YAML = ROOT / "config" / "cdp.yaml"


def _cdp_config() -> dict:
    """读取 config/cdp.yaml；缺省关闭。返回 {'enabled': bool, 'debug_port': int}。"""
    try:
        cfg = yaml.safe_load(CDP_YAML.read_text(encoding="utf-8")) or {}
    except OSError:
        return {"enabled": False, "debug_port": 9222}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "debug_port": int(cfg.get("debug_port", 9222) or 9222),
    }


CDP = _cdp_config()  # 模块加载时读取；collect_social --no-cdp 运行时置 False


def _cdp_alive() -> bool:
    """CDP Chrome 是否在监听调试端口（socket 快速探测，300ms）。"""
    if not CDP["enabled"]:
        return False
    try:
        with socket.create_connection(("127.0.0.1", CDP["debug_port"]), timeout=0.5):
            return True
    except OSError:
        return False


def _cdp_env(platform: str) -> dict | None:
    """CDP 模式注入 MediaCrawler 的环境变量；关闭/Chrome 不在 → 返回 None（标准模式）。"""
    if not CDP["enabled"]:
        return None
    if not _cdp_alive():
        print(f"[cdp] {platform}: CDP Chrome 未运行（端口 {CDP['debug_port']}）→ "
              f"回落标准 Playwright 模式（cookie/qrcode）")
        return None
    print(f"[cdp] {platform}: 连真实 Chrome（端口 {CDP['debug_port']}）")
    return {
        "MC_ENABLE_CDP_MODE": "1",
        "MC_CDP_CONNECT_EXISTING": "1",
        "MC_CDP_DEBUG_PORT": str(CDP["debug_port"]),
    }

# xhs 登录 cookie（2026-08-31 方案 A，见运维笔记 #47）
# 作用：把「每天在 MediaCrawler 窗口扫码」换成「从自己浏览器复制 web_session cookie」——
# 刷新更省事、真实浏览器会话寿命更长；cookie 失效时自动回落 qrcode 扫码。
# 文件格式（config/xhs_cookies.txt，已 .gitignore）：每行一个 k=v，# 开头为注释。
#   获取：自己的 Chrome 登录 www.xiaohongshu.com → F12 → Application → Cookies →
#         https://www.xiaohongshu.com → 复制 web_session 的值 → 写一行 web_session=你的值
XHS_COOKIE_FILE = ROOT / "config" / "xhs_cookies.txt"


def _xhs_cookie() -> str | None:
    """读取 xhs 登录 cookie 字符串；文件缺失/未填/仅注释 → None（回落 qrcode）。"""
    if not XHS_COOKIE_FILE.exists():
        return None
    lines = [ln.strip() for ln in XHS_COOKIE_FILE.read_text(encoding="utf-8").splitlines()]
    parts = [ln for ln in lines if ln and not ln.startswith("#")]
    ck = "; ".join(parts).strip("; ").strip()
    if not ck or "待填" in ck:
        return None
    return ck

# MediaCrawler 单次运行的看门狗超时（秒）。
# 无人值守场景（03:00 全量等）若某平台登录态过期，--lt qrcode 会弹出二维码
# 无限等待扫码，进程挂死 → 互斥锁阻塞后续批次 → 级联故障。
# 正常平台全量耗时约 2~4 小时（2026-08-27 实测 wb ≈ 4h），6 小时留足余量；
# 超时强杀后该平台记 rc=-1、简报标注失败，其余平台继续（部分 jsonl 可入库，
# 去重安全）。注意：强杀只杀直接子进程（python），playwright 浏览器孙进程
# 可能残留，不影响下次运行（profile 锁由浏览器自身管理，退出即释放）。
MC_RUN_TIMEOUT = 6 * 3600

# --platform 短名 -> jsonl 目录名（MediaCrawler AsyncFileWriter 的 platform 字符串；
# tt=今日头条走自带 pipeline/toutiao.py 无登录搜索，目录名与短名一致）
PLATFORM_DIR = {"wb": "weibo", "xhs": "xhs", "dy": "douyin", "tt": "tt"}


def _int(v) -> int:
    try:
        return int(str(v).replace(",", "").strip() or 0)
    except (TypeError, ValueError):
        return 0


def _norm_ts(v) -> str | None:
    """把各平台发布时间统一归一化为本地时间 'YYYY-MM-DD HH:MM:SS'，无法解析返回 None。

    兼容来源：微博 create_date_time（ISO 带时区）、微博/抖音 create_time（epoch 秒）、
    小红书 time（epoch 毫秒）、头条 create_time（"YYYY-MM-DD HH:MM:SS" 字符串）；
    数值 >1e12 视为毫秒。
    """
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        num = float(v)
    else:
        s = str(v).strip()
        if s.isdigit():
            num = float(s)
        else:
            # 尝试 ISO 格式（含 'T' 分隔符和可选时区）
            try:
                dt = datetime.fromisoformat(s.replace(" ", "T") if " " in s and "T" not in s else s)
            except ValueError:
                # 兜底：常见中文日期格式 "YYYY-MM-DD HH:MM:SS"
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                    try:
                        dt = datetime.strptime(s[:len(fmt) + (6 if " " in fmt else 0)], fmt)
                        return dt.strftime("%Y-%m-%d %H:%M:%S")
                    except (ValueError, TypeError):
                        continue
                return None
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.strftime("%Y-%m-%d %H:%M:%S")
    if num > 1e12:  # 毫秒
        num /= 1000.0
    try:
        return datetime.fromtimestamp(num).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return None


def load_platforms() -> list[str]:
    cfg = yaml.safe_load(TOPICS_YAML.read_text(encoding="utf-8"))
    return cfg.get("settings", {}).get("platforms", ["wb", "xhs", "dy"])


def _build_cmd(platform: str, keywords=None, crawl_type: str = "search",
               specified_id=None, max_comments: int | None = None) -> list:
    """构造 MediaCrawler 命令。

    keywords 给定时（list 或逗号分隔字符串）追加 --keywords 覆盖 base_config.KEYWORDS
    （arg.py L193/L353，运行时覆盖、不落盘）；None 时走 base_config 默认 14 词，
    现役 20:30 晚报路径行为完全不变。
    crawl_type: search（关键词搜索，默认）| detail（--specified_id 直采，热帖评论刷新用）；
    specified_id: 帖子 ID 列表（wb/dy 传裸 note_id；xhs 必须传完整笔记 URL）；
    max_comments: 单帖评论上限 → --max_comments_count_singlenotes（None=base_config 默认 10）。
    """
    if MC_PY.exists():
        runner = [str(MC_PY), "main.py"]
    else:
        runner = [UV_EXE, "run", "main.py"]
    # 2026-08-31 方案 A：xhs 若配置了 cookie（config/xhs_cookies.txt），用 cookie 登录
    # 替代 qrcode；否则回落 qrcode（原行为）。cookie 失效时 search 会报登录过期并记风控标记。
    lt_args = ["--lt", "qrcode"]
    if platform == "xhs":
        ck = _xhs_cookie()
        if ck:
            lt_args = ["--lt", "cookie", "--cookies", ck]
    cmd = runner + ["--platform", platform, *lt_args, "--type", crawl_type]
    if crawl_type == "search" and keywords:
        kws = ([k.strip() for k in keywords.split(",")] if isinstance(keywords, str)
               else [str(k).strip() for k in keywords])
        kws = [k for k in kws if k]
        if kws:
            cmd += ["--keywords", ",".join(kws)]
    if specified_id:
        ids = [str(x).strip() for x in specified_id if str(x).strip()]
        if ids:
            cmd += ["--specified_id", ",".join(ids)]
    if max_comments:
        cmd += ["--max_comments_count_singlenotes", str(int(max_comments))]
    return cmd


def crawl(platform: str, keywords=None, max_comments: int | None = None) -> int:
    """采集单平台；MediaCrawler 详细日志重定向到文件，屏幕只留极简结果。
    这样详细日志不进入会话上下文（省 token），但仍存盘可排查。
    keywords 见 _build_cmd；抓取层脚本（crawl_full/crawl_incremental）传属地词表。
    max_comments: 单帖评论上限（03:00 全量用 topics.yaml 的 max_comments_per_post=30）。
    platform=tt（今日头条）不走 MediaCrawler（无该平台支持），改走自带 pipeline/toutiao.py
    的 so.toutiao.com 无登录网页搜索，产物同样是 data/social_raw/tt/{kw}.jsonl。"""
    if platform == "tt":
        # crawl_full/crawl_incremental 把 pipeline/ 注入 sys.path（无包），直接绝对导入
        from toutiao import crawl_toutiao, crawl_trendradar_toutiao
        kws = ([k.strip() for k in keywords.split(",")] if isinstance(keywords, str)
               else [str(k).strip() for k in (keywords or [])])
        kws = [k for k in kws if k]
        t0 = time.time()
        n_search = 0
        if kws:
            print(f"[crawl] 平台=tt: 搜索采集开始（头条无登录搜索，{len(kws)} 词）")
            try:
                n_search = crawl_toutiao(kws)
            except Exception as e:
                print(f"[crawl] 平台=tt 搜索异常: {e}")
        else:
            print("[crawl] 平台=tt: 无关键词，跳过搜索")
        # 补充：TrendRadar 热榜头条条目（当日 news db 存在则读，不存在静默跳过）
        n_tr = 0
        try:
            n_tr = crawl_trendradar_toutiao()
        except Exception as e:
            print(f"[crawl] 平台=tt TrendRadar 热榜异常: {e}")
        total = n_search + n_tr
        print(f"[crawl] 平台=tt: 完成（搜索 {n_search} + 热榜 {n_tr} = {total} 条，{(time.time() - t0) / 60:.1f} min）")
        return 0
    cmd = _build_cmd(platform, keywords, max_comments=max_comments)
    if in_risk_cooldown(platform):
        return 4   # 冷却中：跳过本次运行（rc=4 表示风控冷却跳过，非爬取失败）
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{platform}_crawl.log"
    # 日志轮转：单文件 >5MB 转 .old（与 run_health_check 同策略，防 crawl 日志无限增长）
    try:
        if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
            log_path.replace(log_path.with_suffix(log_path.suffix + ".old"))
    except OSError:
        pass
    print(f"[crawl] 平台={platform}: 开始（详细日志 -> {log_path}）")
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} crawl {platform} =====\n")
        lf.flush()
        env = os.environ.copy()
        cdp_env = _cdp_env(platform)
        if cdp_env:
            env.update(cdp_env)
        try:
            r = subprocess.run(cmd, cwd=MC_DIR, stdout=lf, stderr=subprocess.STDOUT,
                                timeout=MC_RUN_TIMEOUT, env=env)
        except subprocess.TimeoutExpired:
            lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} "
                     f"crawl {platform} TIMEOUT {MC_RUN_TIMEOUT}s killed =====\n")
            print(f"[crawl] 平台={platform} 超时（>{MC_RUN_TIMEOUT // 3600}h，可能卡在二维码扫码），已强杀，"
                  f"该平台本批次记为失败")
            return -1
    if r.returncode != 0:
        print(f"[crawl] 平台={platform} 退出码 {r.returncode}（详情见 {log_path}）")
    else:
        print(f"[crawl] 平台={platform}: 完成")
    risk = last_risk_marker(platform)
    if risk:
        print(f"[risk] {platform}: 本次运行检测到风控/登录标记 '{risk}'"
              f"（461/216 CAPTCHA / blocked / 登录过期）——该平台后续热帖刷新建议跳过")
        set_risk_cooldown(platform, risk)
    return r.returncode


# 风控/登录失败标记（MediaCrawler 日志关键字）。461=小红书 CAPTCHA（评论端点为主）；
# 216=小红书账号级重风控（全端点拦截，光换号不换 IP 会立刻再被打）；blocked=微博
# 评论端点封禁；登录已过期=xhs 会话失效。命中即说明本平台本次运行受风控影响。
_RISK_MARKERS = ("461", "216", "blocked", "captcha", "登录已过期", "datafetcherror")


# ---- 风控自适应冷却（2026-08-29 风控降频第三轮） ----
# 命中风控标记后写入冷却状态文件，冷却期内该平台后续运行自动跳过——绝不立刻重试
# （命中后重试会加速封号，见运维笔记 #26/#27 经验：xhs 短时多次运行极易触发 461）。
# 冷却时长按平台分级：xhs 461/216 最重（216=账号级→当日停跑到次日 03:00）；
# wb blocked 常为评论端点软封/空帖误报 → 短冷却；dy 中。
RISK_COOLDOWN_FILE = ROOT / "logs" / "risk_cooldown.json"
_COOLDOWN_H = {"xhs": 4.0, "wb": 2.0, "dy": 4.0}


def _next_3am(now: datetime) -> datetime:
    nxt = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return nxt


def _read_cooldown() -> dict:
    try:
        return json.loads(RISK_COOLDOWN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_cooldown(data: dict) -> None:
    RISK_COOLDOWN_FILE.parent.mkdir(parents=True, exist_ok=True)
    RISK_COOLDOWN_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def risk_cooldown_until(platform: str) -> datetime | None:
    """该平台冷却截止时间；未冷却返回 None。"""
    d = _read_cooldown().get(platform) or {}
    until = d.get("until")
    if not until:
        return None
    try:
        dt = datetime.fromtimestamp(float(until))
    except (TypeError, ValueError, OSError):
        return None
    return dt if dt > datetime.now() else None


def set_risk_cooldown(platform: str, marker: str) -> datetime:
    """记录一次风控命中 → 冷却截止。216=账号级重风控 → 当日停跑至次日 03:00；
    其余按 _COOLDOWN_H 分级。返回截止时间。"""
    now = datetime.now()
    if "216" in marker:
        until = _next_3am(now)
        why = "216 账号级重风控 → 当日停跑至次日 03:00"
    else:
        h = _COOLDOWN_H.get(platform, 4.0)
        until = now + timedelta(hours=h)
        why = f"{marker} → 冷却 {h:g}h"
    data = _read_cooldown()
    data[platform] = {"until": until.timestamp(),
                      "marker": marker, "set_at": now.strftime("%Y-%m-%d %H:%M:%S")}
    _write_cooldown(data)
    print(f"[risk] {platform}: {why}（至 {until:%m-%d %H:%M}）")
    return until


def in_risk_cooldown(platform: str) -> bool:
    """冷却期内返回 True（crawl 前检查，冷却则跳过本次运行）。"""
    dt = risk_cooldown_until(platform)
    if dt:
        print(f"[risk] {platform}: 冷却中（至 {dt:%m-%d %H:%M}），本次跳过——"
              f"命中后不立刻重试，避免加速封号")
        return True
    return False


def last_risk_marker(platform: str, prefix: str = "crawl") -> str | None:
    """扫描该平台最近一次运行段（最后一个 ===== {prefix} {platform} ===== 之后），
    返回首个风控/登录失败标记；未见返回 None。prefix: crawl（搜索）| detail（直采）。
    用于无人值守批次自动识别风控并降级/冷却。
    """
    log_path = ROOT / "logs" / (f"{platform}_crawl.log" if prefix == "crawl"
                                else f"{platform}_crawl_detail.log")
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    sep = f"{prefix} {platform} ====="
    idx = text.rfind(sep)
    seg = (text[idx:] if idx != -1 else text).lower()
    for m in _RISK_MARKERS:
        if m in seg:
            return m
    return None


def crawl_by_ids(platform: str, id_or_urls: list[str],
                 max_comments: int | None = None) -> int:
    """detail 模式按指定 ID 直采帖子+评论，用于 03:00 全量爬取的 7 天热帖评论增量刷新。

    wb/dy 传裸帖子 ID（posts.id 去掉平台前缀）；xhs 必须传完整笔记 URL（posts.url）。
    已有帖子的新评论按评论 id INSERT OR IGNORE 去重入库，旧评论永不删除
    （铁律 #2/#8: 按帖子 ID 去重保留首个，评论跟随帖子且只增不删）。
    ID 过多时分批（每批 50 条）避免命令行超长。
    """
    ids = [str(x).strip() for x in id_or_urls if str(x).strip()]
    if not ids:
        return 0
    if in_risk_cooldown(platform):
        return 4   # 冷却中：跳过 detail 直采（热帖评论刷新）
    CH = 50
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{platform}_crawl_detail.log"
    worst = 0
    for i in range(0, len(ids), CH):
        chunk = ids[i:i + CH]
        cmd = _build_cmd(platform, None, crawl_type="detail",
                         specified_id=chunk, max_comments=max_comments)
        print(f"[crawl-byids] {platform}: 批次 {i // CH + 1}（{len(chunk)} 条）开始"
              f"（详细日志 -> {log_path}）")
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} detail {platform} x{len(chunk)} =====\n")
            lf.flush()
            env = os.environ.copy()
            cdp_env = _cdp_env(platform)
            if cdp_env:
                env.update(cdp_env)
            try:
                r = subprocess.run(cmd, cwd=MC_DIR, stdout=lf, stderr=subprocess.STDOUT,
                                    timeout=MC_RUN_TIMEOUT, env=env)
            except subprocess.TimeoutExpired:
                lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} "
                         f"detail {platform} x{len(chunk)} TIMEOUT killed =====\n")
                print(f"[crawl-byids] {platform}: 批次 {i // CH + 1} 超时（>{MC_RUN_TIMEOUT // 3600}h），"
                      f"已强杀并跳过剩余批次")
                return -1
        if r.returncode != 0:
            print(f"[crawl-byids] {platform}: 批次 {i // CH + 1} 退出码 {r.returncode}")
            worst = r.returncode
    risk = last_risk_marker(platform, prefix="detail")
    if risk:
        print(f"[risk] {platform}: detail 直采检测到风控标记 '{risk}'，记录冷却")
        set_risk_cooldown(platform, risk)
    if worst == 0:
        print(f"[crawl-byids] {platform}: 共 {len(ids)} 条完成")
    return worst


def _map_post(platform: str, d: dict) -> dict | None:
    """微博/小红书用 note_id，抖音用 aweme_id；无 ID 返回 None（跳过）。"""
    pid = str(d.get("note_id") or d.get("aweme_id") or d.get("id") or "").strip()
    if not pid:
        return None
    content = (d.get("content") or d.get("desc") or d.get("text") or "").strip()
    title = (d.get("title") or "").strip()
    if title and title != content:
        content = f"{title}\n{content}".strip()
    return {
        "id": f"{platform}:{pid}",
        "platform": platform,
        "keyword": d.get("source_keyword"),
        "content": content,
        "nickname": d.get("nickname"),
        "author_hash": d.get("creator_hash") or d.get("user_id"),
        "url": d.get("note_url") or d.get("aweme_url") or d.get("url") or d.get("source"),
        "liked_count": _int(d.get("liked_count", d.get("like_count", d.get("attitudes_count", 0)))),
        "comment_count": _int(d.get("comments_count", d.get("comment_count", 0))),
        "share_count": _int(d.get("shared_count", d.get("share_count", d.get("reposts_count", 0)))),
        "published_at": _norm_ts(d.get("create_date_time") or d.get("create_time") or d.get("time") or d.get("publish_time")),
        "raw_json": json.dumps(d, ensure_ascii=False),
    }


def _map_comment(platform: str, d: dict) -> dict | None:
    cid = str(d.get("comment_id") or d.get("id") or "").strip()
    # 微博/小红书用 note_id 关联帖子，抖音用 aweme_id
    note_id = str(d.get("note_id") or d.get("aweme_id") or "").strip()
    if not cid or not note_id:
        return None
    return {
        "id": f"{platform}:{cid}",
        "post_id": f"{platform}:{note_id}",
        "platform": platform,
        "content": (d.get("content") or d.get("text") or "").strip(),
        "nickname": d.get("nickname"),
        "liked_count": _int(d.get("comment_like_count", d.get("like_count", d.get("liked_count", 0)))),
        "parent_id": d.get("parent_comment_id") or None,
        "published_at": _norm_ts(d.get("create_date_time") or d.get("create_time") or d.get("time") or d.get("publish_time")),
        "raw_json": json.dumps(d, ensure_ascii=False),
    }


def ingest_platform(conn, platform: str) -> tuple[int, int]:
    jsonl_dir = RAW_DIR / PLATFORM_DIR[platform] / "jsonl"
    if not jsonl_dir.exists():
        print(f"[ingest] {platform}: 目录不存在 {jsonl_dir}")
        return 0, 0
    new_posts = new_comments = 0
    for f in sorted(jsonl_dir.glob("*.jsonl")):
        is_comment = "comments." in f.name
        is_content = "contents." in f.name
        if not (is_comment or is_content):
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if is_content:
                p = _map_post(platform, d)
                if p and insert_post(conn, p):
                    new_posts += 1
            else:
                c = _map_comment(platform, d)
                if c and insert_comment(conn, c):
                    new_comments += 1
    conn.commit()
    print(f"[ingest] {platform}: 新增帖子 {new_posts} / 新增评论 {new_comments}")
    return new_posts, new_comments


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platforms", help="逗号分隔，如 wb,xhs,dy；默认读 topics.yaml")
    ap.add_argument("--ingest-only", action="store_true", help="跳过爬取，仅入库")
    ap.add_argument("--no-cdp", action="store_true",
                    help="关闭 CDP 连真实 Chrome（回落标准 Playwright cookie/qrcode 模式，调试用）")
    ap.add_argument("--keywords", default=None,
                    help="覆盖 MediaCrawler 关键词（逗号分隔，运行时不写 base_config）；"
                         "缺省用 base_config.py 的 14 词（现役路径不变）")
    args = ap.parse_args()

    if args.no_cdp:
        global CDP
        CDP = {"enabled": False, "debug_port": 9222}
        print("[cdp] --no-cdp：本次回落标准 Playwright 模式")

    platforms = args.platforms.split(",") if args.platforms else load_platforms()
    conn = get_conn()
    failures: list[str] = []
    total = [0, 0]
    for pf in platforms:
        pf = pf.strip()
        if pf not in PLATFORM_DIR:
            print(f"[warn] 未知平台 {pf}，跳过")
            continue
        if not args.ingest_only:
            rc = crawl(pf, keywords=args.keywords)
            if rc != 0:
                failures.append(pf)
        np_, nc_ = ingest_platform(conn, pf)
        total[0] += np_
        total[1] += nc_

    detail = f"platforms={','.join(platforms)} new_posts={total[0]} new_comments={total[1]} failures={','.join(failures) or '-'}"
    log_run(conn, "crawl", detail)
    print(f"[done] {detail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
