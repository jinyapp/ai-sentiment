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
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
import risk_control as rc_ctl  # noqa: E402  (B.1 节流/熔断统一策略，config/risk.yaml 驱动)
import platform_switch  # noqa: E402  (config/platforms.yaml 平台停采开关，2026-10-22)
import tab_sweeper  # noqa: E402  (CDP 残留标签清扫，2026-10-22 流量复盘)
from db import get_conn, insert_post, insert_comment, bump_post_stats, log_run  # noqa: E402
from bilibili_ids import bv_url  # noqa: E402  (av↔BV 换算，detail 直采只认 BV)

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


def _tmp_env() -> dict:
    """把子进程的 TEMP/TMP 钉到项目内 .tmp（2026-10-20）。

    昨晚 00:00 全量批在系统 Temp 下 mkdtemp 被拒：
      Playwright: EPERM ... mkdtemp 'C:\\Users\\ADMINI~1\\AppData\\Local\\Temp\\playwright-artifacts-XXXXXX'
    → CDP 与标准模式双双启动失败，wb/xhs/dy 全平台 0 新增、批次 7 分钟空跑。
    系统 Temp 的 EPERM 是间歇性的（多为安全软件扫描/受控文件夹访问），
    换到项目目录可绕开；目录必须已存在且可写，失败则静默沿用系统默认。
    """
    tmp = ROOT / ".tmp"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        return {"TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp)}
    except OSError:
        return {}


def xhs_logged_in() -> bool | None:
    """CDP Chrome 里小红书的**真实**登录态（2026-12-03）。

    为什么要这个闸：会话一过期，搜索 API 每个词都回「登录已过期」，一天 6 次徒劳请求，
    既进不了数据、又继续叠风控，而 run_log 里只看到「xhs 0 帖」，与「真的没人发帖」
    无法区分。采前先判活 → 未登录直接跳过并写一次明确原因。
    返回 True / False / None（未知：CDP 不在、页面打不开、读不到状态 → 不阻断，按老路跑）。
    需要 MediaCrawler venv（playwright），故走子进程；脚本会自己新开 explore 页读状态。
    """
    if not (CDP["enabled"] and _cdp_alive()):
        return None
    state_py = ROOT / "scripts" / "xhs_login_state.py"
    if not (MC_PY.exists() and state_py.exists()):
        return None
    try:
        r = subprocess.run([str(MC_PY), str(state_py), "--json", "--reload-on-unknown"],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120,
                           env={**os.environ, **_tmp_env(), "PYTHONIOENCODING": "utf-8"})
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"[xhs] 登录态检测失败（不阻断）：{e}")
        return None
    line = (r.stdout or "").strip().splitlines()
    if not line:
        return None
    try:
        d = json.loads(line[-1])
    except json.JSONDecodeError:
        return None
    if d.get("captcha"):
        # 461 验证页 = 账号级风控。别再重试、别重扫（扫完照样弹），留给人工过滑块。
        print("[xhs] 账号处于 461 验证页（滑块/验证码）→ 跳过本平台；"
              "在专用 Chrome 里人工过验证后跑 scripts\\xhs_keepalive.py --force-clear")
        return False
    v = d.get("logged_in")
    if v is True or v is False:
        return v
    return None


# 2026-12-14 接入：这四个平台的点击登录态走 CDP 专用 Chrome，采前需判活（见 crawl()）。
_LOGIN_GATED_PLATFORMS = ("bili", "zhihu", "ks", "tieba")


def _platform_logged_in(platform: str) -> bool | None:
    """B站/知乎/快手/贴巴的登录态（2026-12-14）。

    为什么要判：MediaCrawler 的 start() 在 pong() 为假时会走 login_by_qrcode()，
    二维码在后台 Chrome 没人扫 → 每片空等约 10 分钟才抛错，整批拖死。
    这里直接读 CDP Chrome 的登录 cookie（scripts/platform_login_state.py，不开页）：
      返回 True 已登录 / False 未登录 / None 未知（CDP 不在、读不到）。
    None 时不阻断（按老路跑，可能走扫码等待）——与 xhs_logged_in 的语义一致。
    需要 MediaCrawler venv（playwright），故走子进程。
    """
    state_py = ROOT / "scripts" / "platform_login_state.py"
    if not (MC_PY.exists() and state_py.exists()):
        return None
    try:
        r = subprocess.run([str(MC_PY), str(state_py), "--platform", platform, "--json"],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90,
                           env={**os.environ, **_tmp_env(), "PYTHONIOENCODING": "utf-8"})
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"[{platform}] 登录态检测失败（不阻断）：{e}")
        return None
    seg = (r.stdout or "").strip().splitlines()
    if not seg:
        return None
    try:
        d = json.loads(seg[-1])
    except json.JSONDecodeError:
        return None
    v = d.get("logged_in")
    return v if isinstance(v, bool) else None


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

# 出口 IP 代理（2026-09-15，运维笔记 #62/#63：三平台出口 IP 被风控 461/216 停摆，
# 神龙代理拉黑微博域名弃用 → 快代理独享代理·静态型）。
# 作用面 = MediaCrawler 的 httpx API 请求（搜索/评论）；CDP Chrome 浏览器不走代理
# （--proxy-server 不支持账密内嵌认证，登录态/签名仍走本机网络——搜索 461 恰好只打 API 层）。
# 配置 config/proxy.yaml（gitignored）：enabled / platforms / static_url。
# 出口 IP 守卫（2026-12-08）：按出口统计失败率、超阈值封禁，见 pipeline/ip_guard.py。
import ip_guard

PROXY_YAML = ROOT / "config" / "proxy.yaml"


def _proxy_config() -> dict:
    try:
        cfg = yaml.safe_load(PROXY_YAML.read_text(encoding="utf-8")) or {}
    except OSError:
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "platforms": {str(p).strip().lower() for p in (cfg.get("platforms") or [])},
        "static_url": str(cfg.get("static_url") or ""),
    }


PROXY = _proxy_config()  # 模块加载时读取
_PROXY_PICKED: dict[str, str] = {}   # platform -> slot id（本轮实际出口）


def _is_local_proxy(url: str) -> bool:
    """slot 是否指本机（127.0.0.1/localhost）——只有本机代理才做存活探测。"""
    return any(h in str(url) for h in ("127.0.0.1", "localhost", "[::1]"))


def _local_proxy_alive(url: str, timeout: float = 1.5) -> bool:
    """本机代理端口能连上，且它绑定的手机源地址仍在位。

    2026-12-15：只判端口会漏掉「僵尸代理」——监听活着、TCP 握手成功，但启动时冻结的
    源地址（如热点断了之后的 172.20.10.8）早已失效，每条转发都在出站那步抛 OSError，
    客户端只看到 RemoteDisconnected。当天 7891 就是这个状态：requests=0，而批次以为
    出口正常，把所有平台都推到了这条死代理后面。

    判据用 netbind_stats.json 里记的绑定 IP 与当前网卡比对，零网络开销。
    读不到 stats 就只按端口判（老代理/刚起的两秒窗口，宁可放过也不要误杀）。
    """
    try:
        from urllib.parse import urlsplit

        u = urlsplit(str(url))
        host, port = u.hostname or "127.0.0.1", u.port or 80
        with socket.create_connection((host, port), timeout) as s:
            s.close()
    except OSError:
        return False

    try:
        bound = (json.loads((ROOT / "logs" / "netbind_stats.json")
                            .read_text(encoding="utf-8")).get("phone_ip") or "").strip()
    except Exception:
        return True
    if not bound:
        return True
    try:
        import netbind

        cur = netbind.phone_ip()
    except Exception:
        return True
    if cur is None:
        return False                      # 手机网卡不在 → 这条代理已无出口
    return cur == bound


def _kill_stale_proxy() -> bool:
    """结束 logs/netbind.pid 里那个进程（僵尸代理占着端口会让新进程 bind 失败）。"""
    try:
        pid = int((ROOT / "logs" / "netbind.pid").read_text(encoding="ascii").strip())
    except Exception:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.8)
        return True
    except Exception as exc:
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None) or "?"
        print(f"[net] 结束旧代理 pid={pid} 失败：{type(exc).__name__} {code}")
        return False


_SPAWN_TRIED: set[str] = set()


def _ensure_local_proxy(url: str) -> bool:
    """本地分流代理没起就自己拉起一次（每个进程只试一次）。

    采集批次无人值守，手机热点常在、代理进程却可能因重启没了；这里自愈比让整片
    采集白跑一轮划算。拉不起来就返回 False，调用方退回直连。
    """
    if _local_proxy_alive(url):
        return True
    if url in _SPAWN_TRIED:
        return False
    _SPAWN_TRIED.add(url)
    # 端口还占着却判不健康 = 僵尸，先收掉，否则下面 Popen 起来的进程 bind 会失败
    try:
        from urllib.parse import urlsplit as _us

        _u = _us(str(url))
        with socket.create_connection((_u.hostname or "127.0.0.1", _u.port or 7891), 1.0) as _s:
            _s.close()
        print(f"[net] 本地代理端口开着但不可用（源地址已失效）→ 收掉僵尸进程后重起")
        _kill_stale_proxy()
    except OSError:
        pass
    try:
        from urllib.parse import urlsplit

        port = urlsplit(url).port or 7891
        root = Path(__file__).resolve().parent.parent
        subprocess.Popen(
            [sys.executable, str(root / "pipeline" / "netbind.py"), "--serve", "--port", str(port)],
            cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x00000008 if os.name == "nt" else 0,  # DETACHED_PROCESS
        )
    except Exception as exc:
        print(f"[net] 拉起本地代理失败：{exc}")
        return False
    for _ in range(8):
        time.sleep(0.5)
        if _local_proxy_alive(url):
            print(f"[net] 本地分流代理已自愈启动：{url}")
            return True
    return False


def _phone_quota_ok() -> bool:
    """本月手机流量额度是否还没用完（config\\network.yaml 的 quota_gb，0=不限额）。

    超额后手机出口整条跳过 → 采集退回直连，等换月或 `traffic_meter.py --phone-reset`。
    """
    try:
        import traffic_meter

        u = traffic_meter.phone_usage()
        if u.get("exceeded"):
            print(f"[net] 手机流量本月已用 {u['used_gb']:.1f}/{u['quota_gb']:.0f} GB → "
                  f"本片不走手机（清零：traffic_meter.py --phone-reset）")
            return False
        return True
    except Exception as exc:  # noqa: BLE001 —— 额度判断失败不能拦采集
        print(f"[net] 手机额度检查失败（按可用处理）：{type(exc).__name__}: {exc}")
        return True


def _proxy_env(platform: str, stage: str | None = None) -> dict | None:
    """该平台走哪条出口 → 厂商 env。

    2026-12-08 起先问 ip_guard（config/egress.yaml）：配了 slots 就按 slot 走，
    该平台所有 slot 都在封禁期时抛 EgressBlocked，由调用方跳过本轮——不要退回
    直连，否则等于拿主出口去顶坏掉的代理。没配 slots 时沿用 proxy.yaml 旧口径。
    """
    picked = ip_guard.pick(platform, stage)   # 可能抛 EgressBlocked
    if picked:
        _PROXY_PICKED[platform] = picked["id"]
        if picked["url"]:
            # 本机代理（手机流量）两道闸（2026-12-09）：
            # ① 月度额度：本月手机流量已超 quota_gb 就直接不走手机（防重跑烧光套餐）；
            # ② 存活探测：代理没起就自愈拉一次，拉不起来当这条 slot 不存在。
            if _is_local_proxy(picked["url"]) and not _phone_quota_ok():
                _PROXY_PICKED.pop(platform, None)
            elif _is_local_proxy(picked["url"]) and not _ensure_local_proxy(picked["url"]):
                print(f"[net] slot={picked['id']} 本地代理不在（net_split.ps1 start？）→ 改用直连/默认出口")
                _PROXY_PICKED.pop(platform, None)
            else:
                return {
                    "MC_ENABLE_IP_PROXY": "1",
                    "MC_IP_PROXY_PROVIDER_NAME": "static",
                    "MC_STATIC_PROXY_URL": picked["url"],
                }
        else:
            return None                        # slot 显式直连
    if not PROXY["enabled"] or not PROXY["static_url"]:
        return None
    if platform not in PROXY["platforms"]:
        return None
    _PROXY_PICKED[platform] = "proxy.yaml"
    return {
        "MC_ENABLE_IP_PROXY": "1",
        "MC_IP_PROXY_PROVIDER_NAME": "static",
        "MC_STATIC_PROXY_URL": PROXY["static_url"],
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

# MediaCrawler 单次运行的**绝对**兜底超时（秒）。
# 2026-09-02 B.1 起，搜索批的实际超时由 config/risk.yaml 分级给出：
#   单片 chunk_timeout_min（默认 45min）< 单平台 platform_budget_min（默认 180min）<< 本常量；
#   detail 批（评论补齐/热帖刷新）用 min(本常量, 补齐批预算 comments.backfill_budget_min)。
# 保留本常量只为兜住「预算配置被写成 0/负数/None」的极端情况。
# 无人值守场景（00:00 全量等）若某平台登录态过期，--lt qrcode 会弹出二维码
# 无限等待扫码，进程挂死 → 互斥锁阻塞后续批次 → 级联故障，故必须有硬上限。
MC_RUN_TIMEOUT = 6 * 3600

# detail 通道专用节流档案（2026-11-16）：评论端点逐帖请求，密度远高于搜索，
# 走 risk_control.PROFILES["detail"]（18s/帖、12 帖/片、片间 180s）。
# 只在 crawl_by_ids 内生效，不污染同进程的搜索批。
DETAIL_PROFILE = "detail"
# 平台级覆盖（2026-12-08）：微博评论端点比抖音更敏感，单独再降一档
# （8 帖/片、28s/帖、片间 300s）。没列出的平台仍走 DETAIL_PROFILE。
# 2026-12-14 接入四平台：B站/知乎评论端点同样敏感，先沿用 detail 档；
# 未单独收紧（无实测数据前不盲目加码，等真跑出风控信号再降速）。
DETAIL_PROFILE_BY_PLATFORM = {"wb": "detail_wb", "dy": "detail_dy"}

# --platform 短名 -> jsonl 目录名（MediaCrawler AsyncFileWriter 的 platform 字符串；
# tt=今日头条走自带 pipeline/toutiao.py 无登录搜索，目录名与短名一致）
# 2026-12-14 接入 B站/知乎/快手/贴吧：目录名取自各平台 store/*_store_impl.py 里
# AsyncFileWriter(platform="…") 的硬编码值（bili 用 "bili" 不是 "bilibili"；
# ks 短名对 "kuaishou"）。改错这里 → ingest 读不到 jsonl，表现为「采集完新增 0」。
PLATFORM_DIR = {"wb": "weibo", "xhs": "xhs", "dy": "douyin", "tt": "tt",
                "bili": "bili", "zhihu": "zhihu", "ks": "kuaishou", "tieba": "tieba"}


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
    return platform_switch.filter_enabled(
        cfg.get("settings", {}).get("platforms", ["wb", "xhs", "dy"]))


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
    if max_comments is not None:
        # 显式传 0 = 不抓评论（MediaCrawler weibo get_note_all_comments 在
        # max_count=0 时 while len(result)<0 不进入循环，零评论接口调用）。
        # T3 同城热搜采集用它避免评论端点风控（评论由 7 天热帖刷新步骤负责）。
        cmd += ["--max_comments_count_singlenotes", str(int(max_comments))]
    return cmd


def _kw_list(keywords) -> list[str]:
    """keywords（逗号串 / 可迭代 / None）→ 去空保序列表；None/空 → []（用 base_config 默认词）。"""
    if keywords is None:
        return []
    kws = ([k.strip() for k in str(keywords).split(",")] if isinstance(keywords, str)
           else [str(k).strip() for k in keywords])
    return [k for k in kws if k]


def crawl(platform: str, keywords=None, max_comments: int | None = None,
          weibo_search_type: str | None = "real_time",
          stats_out: dict | None = None, budget_min: float | None = None,
          stage: str | None = None) -> int:
    """采集单平台关键词搜索，**按词分片跑 + 连续风控熔断 + 统一节流**（B.1，2026-09-02）。

    为什么分片（09-02 事故的结构性修复）：旧实现把 53 个属地词一次性交给一个
    MediaCrawler 进程，而厂商搜索循环遇风控/评论异常会 `break` 整轮关键词
    （xhs/weibo 尤甚，见 patches/media_crawler_risk_control.md）——一个词卡住 = 整平台
    跑不完 = 软停也救不回来（软停只能在「平台之间」生效）。现在：
      ① 词表按 `config/risk.yaml` breaker.chunk_size（默认 12 词/片）切片，每片一个子进程；
      ② 每片跑完扫本片日志段的风控标记 → `risk_control.Breaker` 记账，
         连续 trip_after_chunks 片命中（硬标记 216/登录已过期 一片即中）→ **熔断**：
         跳过该平台剩余片并写自适应冷却（命中后绝不立刻重试，运维笔记 #26/#27）；
      ③ 每片自带超时（chunk_timeout_min，默认 45min）+ 单平台总预算（platform_budget_min，
         默认 180min）——到点只放弃剩余片，**已采数据照常入库/分析/简报**；
      ④ 片间按 throttle.inter_run_sleep_sec + 抖动错峰（统一节流真源，含 MC 内部请求间距，
         经 MC_CRAWLER_MAX_SLEEP_SEC 等环境变量注入厂商进程）。
    返回码语义（与旧版兼容）：0 全 OK；4 全程冷却跳过；-1 有片超时；其余=首个非 0 退出码。
    `stats_out` 传入 dict 时回填本片级统计（chunks_done/skipped/markers/breaker_tripped…），
    供批次简报显式展示「微博熔断、放弃 3 片」——rc 只有一个数字，看不出这些。
    keywords 见 _build_cmd；抓取层脚本（crawl_full/crawl_incremental）传属地词表。
    max_comments: 单帖评论上限。**解耦口径下搜索批传 0**（不抓评论，评论由
      crawl_full/crawl_incremental 的「评论补齐批」按热度定向抓）——
      0 会同时经 --max_comments_count_singlenotes 0 与 MC_ENABLE_GET_COMMENTS=0 双保险关闭。
    weibo_search_type: 仅 wb 生效，经 MC_WEIBO_SEARCH_TYPE 覆盖厂商 config
      （real_time 实时 / default 综合 / popular 热门）。
      **默认 real_time（2026-10-20 修正）**：搜索批的目的是「窗口内新帖」，而
      default=综合流按热度排序、返回的多是历史热帖 —— 入库阶段 ID 全部已存在，
      表现为「5/5 片全跑完、新增 0」（10-16~10-20 连续多批实证）。T3 同城热搜
      话题词显式传 popular 采头部帖，不受此默认影响。
    platform=tt（今日头条）不走 MediaCrawler（无该平台支持），改走自带 pipeline/toutiao.py
    的 so.toutiao.com 无登录网页搜索，产物同样是 data/social_raw/tt/{kw}.jsonl。"""
    if platform == "tt":
        return _crawl_toutiao(keywords, stats_out)
    kws = _kw_list(keywords)
    chunks = rc_ctl.chunk_items(kws) if kws else [[]]   # 无词 = 走 base_config 默认词，单片
    brk_cfg = rc_ctl.section("breaker")
    breaker = rc_ctl.breaker()
    breaker.begin_run(platform, "search")               # 清 trip 闩（consec 计数保留）
    budget = rc_ctl.Budget.minutes(
        float(budget_min or brk_cfg.get("platform_budget_min", 180)),
        f"{platform} 搜索批（{len(chunks)} 片）")
    st = stats_out if stats_out is not None else {}
    st.update({"chunks_total": len(chunks), "chunks_done": 0, "chunks_skipped": 0,
               "markers": [], "breaker_tripped": False, "budget_hit": False,
               "words": len(kws), "worst_rc": 0})

    # 2026-12-03：xhs 采前判活（CDP 模式）。会话掉线时搜索批必然「每词一报登录已过期」，
    # 白跑 + 叠风控；直接跳过并留一条可读原因，让简报/体检看到的是「未登录，需扫码」。
    if platform == "xhs" and xhs_logged_in() is False:
        print("[xhs] CDP Chrome 里小红书**未登录**（会话已失效）→ 跳过本平台采集；"
              "请双击「小红书扫码登录」或跑 scripts\\xhs_login.py 扫码后重跑")
        st.update({"chunks_skipped": len(chunks), "markers": ["登录已过期"],
                   "breaker_tripped": True, "skip_reason": "xhs_not_logged_in"})
        set_risk_cooldown(platform, "登录已过期")
        return 4

    # 2026-12-14：B站/知乎/快手/贴吧 采前判活。这几个平台的 core.start() 在
    # `pong()` 为假时会走 login_by_qrcode()，而二维码在无头/后台 Chrome 没人扫 →
    # 每片要空等约 10 分钟（check_login_state 600×1s）才抛错，整批被拖死。
    # 明确判一次登录 cookie，未登录直接跳过并写明原因（不写冷却：不是风控，是没登录）。
    if platform in _LOGIN_GATED_PLATFORMS and not _platform_logged_in(platform):
        print(f"[{platform}] CDP Chrome 里**未登录**该平台 → 跳过本平台采集；"
              f"请跑 scripts\\platform_login.py --platform {platform} 扫码后重跑")
        st.update({"chunks_skipped": len(chunks), "markers": [],
                   "breaker_tripped": False, "skip_reason": f"{platform}_not_logged_in"})
        return 4

    for i, chunk in enumerate(chunks):
        remain = len(chunks) - i
        if in_risk_cooldown(platform) or breaker.status(platform, "search").get("tripped"):
            st["chunks_skipped"] = remain
            break
        t_s = budget.timeout_s(float(brk_cfg.get("chunk_timeout_min", 45)) * 60)
        if t_s <= 0:
            budget.note_hit()
            st["budget_hit"] = True
            st["chunks_skipped"] = remain
            break
        rc_ = _mc_run_once(platform, chunk, max_comments, weibo_search_type, t_s,
                           i + 1, len(chunks), stage)
        if rc_ == -2:                    # 出口全封：不再试下一片，直接收尾
            st["chunks_skipped"] = len(chunks) - i
            st["skip_reason"] = "egress_blocked"
            break
        st["chunks_done"] += 1
        marker = last_risk_marker(platform)
        if rc_ == -1 and not marker:
            marker = "timeout"          # 片超时（多为卡在扫码/慢请求）同样计入连击
        if marker:
            st["markers"].append(marker)
        if rc_ != 0 and st["worst_rc"] == 0:
            st["worst_rc"] = rc_
        bs = breaker.record(platform, "search", marker, skipped_chunks=max(0, remain - 1),
                            detail=f"chunk {i + 1}/{len(chunks)}")
        if bs.get("tripped"):
            st["breaker_tripped"] = True
            st["chunks_skipped"] = max(0, remain - 1)
            set_risk_cooldown(platform, marker or "timeout")
            break
        if i < len(chunks) - 1:
            rc_ctl.inter_run_sleep(platform, f"搜索片 {i + 2}/{len(chunks)} 前")
    # 未熔断但本片见过风控标记（如单次 461 后下一片就正常了）→ 批末仍写冷却，
    # 保住旧语义「命中后不立刻重试」（下一批/下一平台的该平台的运行会被冷却跳过）。
    if st["markers"] and not st["breaker_tripped"]:
        set_risk_cooldown(platform, st["markers"][-1])
    worst = st["worst_rc"]
    if worst == 0 and st["chunks_skipped"] == len(chunks):
        return 4      # 全程冷却/熔断跳过（与旧 rc=4 语义一致，非爬取失败）
    return worst


def _crawl_toutiao(keywords, stats_out: dict | None = None) -> int:
    """tt（今日头条）三通道：无登录网页搜索 + TrendRadar 热榜适配 + 太原本地 feed（#54）。
    无登录、无评论端点 → 不参与 MediaCrawler 熔断；三通道各自 try/except 互不阻断。"""
    from toutiao import crawl_toutiao, crawl_trendradar_toutiao
    import platform_switch as ps
    kws = _kw_list(keywords)
    t0 = time.time()
    n_search = 0
    if ps.is_hot_only("tt"):
        # 2026-12-08：tt 关键词搜索实测恒 0 产出，改「只取热榜」（config/platforms.yaml
        # hot_only）。仍保留热榜与太原本地 feed —— 后者是每日属地投稿的唯一入口。
        print("[crawl] 平台=tt: 配置为只取热榜（hot_only），跳过关键词搜索")
    elif kws:
        print(f"[crawl] 平台=tt: 搜索采集开始（头条无登录搜索，{len(kws)} 词）")
        try:
            n_search = crawl_toutiao(kws)
        except Exception as e:
            print(f"[crawl] 平台=tt 搜索异常: {e}")
    else:
        print("[crawl] 平台=tt: 无关键词，跳过搜索")
    n_tr = 0
    try:
        n_tr = crawl_trendradar_toutiao()
    except Exception as e:
        print(f"[crawl] 平台=tt TrendRadar 热榜异常: {e}")
    n_city = 0
    try:
        from toutiao_city import crawl_tt_city
        n_city = crawl_tt_city()
    except Exception as e:
        print(f"[crawl] 平台=tt 太原本地feed 异常: {e}")
    total = n_search + n_tr + n_city
    print(f"[crawl] 平台=tt: 完成（搜索 {n_search} + 热榜 {n_tr} + 本地feed {n_city} = {total} 条，{(time.time() - t0) / 60:.1f} min）")
    if stats_out is not None:
        stats_out.update({"words": len(kws), "chunks_total": 1, "chunks_done": 1,
                          "chunks_skipped": 0, "markers": [], "breaker_tripped": False,
                          "worst_rc": 0, "tt_items": total})
    return 0


def _log_chunk(platform: str, stage: str | None, idx: int, total: int, words: int,
               slot: str, phone_begin: int | None, rc: int | None,
               marker: str = "", note: str = "") -> None:
    """落一行分片台账到 logs\\egress_chunks.jsonl（失败静默，绝不影响采集）。"""
    try:
        import traffic_meter as tm

        kind = "phone" if slot and ip_guard.slot_kind(platform, slot) == "phone" else (
            "office" if slot else "direct")
        tm.chunk_log(phone_begin, platform=platform, stage=stage or "",
                     chunk=f"{idx}/{total}", words=words, slot=slot,
                     egress=kind, rc=rc, marker=marker, note=note)
    except Exception as exc:  # noqa: BLE001
        print(f"[traffic] 分片台账写入失败（忽略）：{type(exc).__name__}: {exc}")


def _mc_run_once(platform: str, kws: list[str], max_comments: int | None,
                 weibo_search_type: str | None, timeout_s: float,
                 idx: int = 1, total: int = 1, stage: str | None = None) -> int:
    """跑一个 MediaCrawler 搜索子进程（一个关键词分片）。详细日志重定向到
    `logs/{platform}_crawl.log`（不进会话上下文，省 token），屏幕只留极简结果。
    日志段头必须保持 `===== TS crawl {platform} =====` 原格式——
    last_risk_marker() 按该分隔符 rfind 取「本片」日志段判风控，分片信息写在下一行。"""
    cmd = _build_cmd(platform, kws or None, max_comments=max_comments)
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{platform}_crawl.log"
    # 日志轮转：单文件 >5MB 转 .old（与 run_health_check 同策略，防 crawl 日志无限增长）
    try:
        if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
            log_path.replace(log_path.with_suffix(log_path.suffix + ".old"))
    except OSError:
        pass
    tag = f"（片 {idx}/{total}" + (f"，{len(kws)} 词）" if kws else "，默认词表）")
    _phone_begin: int | None = None      # 手机网卡字节基线（直连片保持 None）
    print(f"[crawl] 平台={platform}: 开始{tag}（详细日志 -> {log_path}）")
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} crawl {platform} =====\n")
        lf.write(f"[ai-sentiment] chunk {idx}/{total} words={len(kws) or 'base_config'} "
                 f"timeout={timeout_s:.0f}s\n")
        lf.flush()
        env = os.environ.copy()
        env.update(_tmp_env())   # Playwright mkdtemp 绕开系统 Temp（2026-10-20 EPERM）
        cdp_env = _cdp_env(platform)
        if cdp_env:
            env.update(cdp_env)
        # 出口 IP 代理（2026-09-15）：仅对 config/proxy.yaml platforms 内的平台注入
        # 2026-12-08：改由 ip_guard 挑出口；全封时本片直接跳过（-2），不退回直连
        try:
            px_env = _proxy_env(platform, stage)
        except ip_guard.EgressBlocked as exc:
            lf.write(f"[ip-guard] {datetime.now():%H:%M:%S} 跳过本片：{exc}\n")
            print(f"[ip-guard] 平台={platform}{tag} 跳过：{exc}")
            return -2
        if px_env:
            env.update(px_env)
            print(f"[proxy] {platform}: 经静态代理出网（仅 httpx API 请求，Chrome 不走代理）")
            if _is_local_proxy(px_env.get("MC_STATIC_PROXY_URL", "")):
                # 手机出口片：记一次网卡基线，收尾时算出本片真正烧了多少手机流量
                try:
                    import traffic_meter as _tm

                    _phone_begin = _tm.chunk_begin()
                except Exception:  # noqa: BLE001
                    _phone_begin = None
        # B.1 统一节流 + 搜索批评论开关（vendor base_config 读这些 env）
        env.update(rc_ctl.mc_env(enable_comments=(max_comments != 0)))
        # 2026-09 A 改造：T3 同城热搜话题词走 popular 热门流（仅 wb；厂商 config 在
        # base_config 读取，import 时求值，故用 subprocess env 注入而非改命令行参数）。
        if weibo_search_type and platform == "wb":
            env["MC_WEIBO_SEARCH_TYPE"] = weibo_search_type
            print(f"[crawl] 平台=wb: 微博搜索流={weibo_search_type}（MC_WEIBO_SEARCH_TYPE 注入）")
        # 每词抓取条数（2026-10-22 流量治理）：config/platforms.yaml 的 notes_per_keyword
        # 按平台覆盖 vendor 默认 20；不配则保持 20，行为不变。
        _n = platform_switch.notes_per_keyword(platform)
        if _n:
            env["MC_MAX_NOTES_COUNT"] = str(_n)
            print(f"[crawl] 平台={platform}: 每词上限 {_n} 帖（config/platforms.yaml 注入）")
        if platform == "dy":
            # 2026-10-20：抖音搜索默认 PUBLISH_TIME_TYPE=0（不限时间）→ 搜回历史热门视频，
            # 入库阶段全被 ID 去重、偶有新 ID 也被窗口剪掉，表现为「跑完整批、新增 0」。
            # 批次窗口最长 24h（full），取 ONE_DAY=1 覆盖；窗口剪枝仍是最终守门人。
            env["MC_PUBLISH_TIME_TYPE"] = "1"
            print("[crawl] 平台=dy: 发布时限=1天（MC_PUBLISH_TIME_TYPE 注入）")
        if platform == "bili":
            # 2026-12-14：B站 搜索默认 order=DEFAULT（综合排序），搜「太原」召回的是
            # 好几年前的爆款（实测 20 帖里最新的一条也是 5 天前），当日窗内新帖进不来，
            # bili 会长期 0 产出、白占一轮平台时间。改为 pubdate（最新发布）——
            # 与 xhs 的 MC_XHS_SORT_TYPE=time_descending、dy 的 MC_PUBLISH_TIME_TYPE=1 同思路。
            # 窗口剪枝仍是最终守门人（宽召回不会污染报告）。
            env["MC_BILI_SEARCH_ORDER"] = "pubdate"
            print("[crawl] 平台=bili: 搜索排序=最新发布（MC_BILI_SEARCH_ORDER 注入）")
        if platform == "xhs":
            # 2026-10-21：xhs_config.SORT_TYPE 原为 popularity_descending（最热）→ 搜「太原」
            # 只召回历史爆款（corner_tag 显示 10-13/3天前），新帖进不了窗口，[ingest] xhs 长期 0。
            # 改 time_descending（最新）；窗内新帖靠批次窗口剪枝最终把关。
            env["MC_XHS_SORT_TYPE"] = "time_descending"
            print("[crawl] 平台=xhs: 搜索排序=最新（MC_XHS_SORT_TYPE 注入）")
            # 2026-10-23 详情闸门：实测 11:04–11:28 三轮共 180 次详情后会话被平台作废
            # （11:37 起详情全灭、搜索 DataFetchError、11:39 pong=False）。搜索 1 词 1 页只要
            # 1 次请求，详情要 20 次，风控真正卡的是详情。这里注入三道闸的阈值，
            # 逻辑在 vendor/MediaCrawler/tools/detail_gate.py，搜索流程一行未改。
            env["MC_XHS_DEDUP_DAYS"] = env.get("MC_XHS_DEDUP_DAYS", "7")
            # 2026-12-04 461 治理·第二轮：详情从「候选全开」改成「每词只开排序后前 1 条」。
            # 实测详情占请求 90%+（12-03：搜索 12 次 / 详情 219 次），词表与搜索不动，
            # 只砍详情：每天 ≤18 词 × 2 批 = 36 条详情上限（原 240+）。预算 20 作保险，
            # 排序逻辑见 vendor/MediaCrawler/media_platform/xhs/core.py::_xhs_card_rank。
            env["MC_XHS_DETAIL_BUDGET"] = env.get("MC_XHS_DETAIL_BUDGET", "20")
            env["MC_XHS_DETAIL_PER_KEYWORD"] = env.get("MC_XHS_DETAIL_PER_KEYWORD", "1")
            # 只对近 7 天内（含今天）的卡片开详情；超期卡片点了也进不了窗口，纯浪费额度
            env["MC_XHS_MAX_AGE_DAYS"] = env.get("MC_XHS_MAX_AGE_DAYS", "7")
            _gate = Path(__file__).resolve().parents[1] / "config" / "xhs_title_gate.txt"
            if _gate.exists() and not env.get("MC_XHS_TITLE_GATE"):
                env["MC_XHS_TITLE_GATE"] = str(_gate)
            print(f"[crawl] 平台=xhs: 详情闸门 去重回看 {env['MC_XHS_DEDUP_DAYS']} 天 / "
                  f"每词上限 {env['MC_XHS_DETAIL_PER_KEYWORD']} 条 / "
                  f"仅 {env['MC_XHS_MAX_AGE_DAYS']} 天内 / "
                  f"本轮上限 {env['MC_XHS_DETAIL_BUDGET']} 次 / "
                  + ("标题词表 " + Path(env["MC_XHS_TITLE_GATE"]).name
                     if env.get("MC_XHS_TITLE_GATE") else "标题闸门关闭"))
        try:
            r = subprocess.run(cmd, cwd=MC_DIR, stdout=lf, stderr=subprocess.STDOUT,
                               timeout=timeout_s, env=env)
        except subprocess.TimeoutExpired:
            lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} "
                     f"crawl {platform} TIMEOUT {timeout_s:.0f}s killed =====\n")
            print(f"[crawl] 平台={platform}{tag} 超时（>{timeout_s / 60:.0f}min，"
                  f"可能卡在扫码/慢请求），已强杀；本片记为失败")
            _log_chunk(platform, stage, idx, total, len(kws or []),
                       _PROXY_PICKED.get(platform) or "", _phone_begin, -1,
                       "timeout", note="超时强杀")
            return -1
    # 分片结束即清掉本次留下的平台标签：CDP 复用模式不会自动关页，抖音首页标签会在
    # 后台无限自动播视频（实测 23 个残留 = 4MB/s，关掉后 0.02MB/s，2026-10-22 流量复盘）。
    try:
        tab_sweeper.close_stray()
    except Exception:
        pass
    # 出口样本（2026-12-08）：一片记一次。退出码非 0 或日志里有风控标记都算这次
    # 出口不顺；pure 空结果（退出码 0、无标记）不算，避免把「今天真没内容」当成 IP 坏。
    _slot = _PROXY_PICKED.get(platform)
    _mk = ""
    try:
        _mk = last_risk_marker(platform) or ""
    except Exception:  # noqa: BLE001
        _mk = ""
    if _slot:
        try:
            if not _mk and r.returncode != 0:
                _mk = "exit"
            _trip = ip_guard.note_failed_marker(platform, _slot, _mk)
            if _trip:
                print(f"[ip-guard] {_trip['slot']} 已封禁至 {_trip['until']}")
        except Exception as exc:  # noqa: BLE001 —— 统计失败不影响采集结果
            print(f"[ip-guard] 记录失败（忽略）：{type(exc).__name__}: {exc}")
    # 分片台账（2026-12-09）：本片走哪条出口、烧了多少手机流量、结果如何
    _log_chunk(platform, stage, idx, total, len(kws or []),
               _PROXY_PICKED.get(platform) or "", _phone_begin, r.returncode, _mk)
    if r.returncode != 0:
        print(f"[crawl] 平台={platform}{tag} 退出码 {r.returncode}（详情见 {log_path}）")
    else:
        print(f"[crawl] 平台={platform}{tag}: 完成")
    return r.returncode


# 风控/登录失败标记（MediaCrawler 日志关键字）。461=小红书 CAPTCHA（评论端点为主）；
# 216=小红书账号级重风控（全端点拦截，光换号不换 IP 会立刻再被打）；blocked=微博
# 评论端点封禁；登录已过期=xhs 会话失效。命中即说明本平台本次运行受风控影响。
_RISK_MARKERS = ("461", "216", "blocked", "captcha", "登录已过期", "datafetcherror")


# ---- 风控自适应冷却（2026-08-29 风控降频第三轮） ----
# 命中风控标记后写入冷却状态文件，冷却期内该平台后续运行自动跳过——绝不立刻重试
# （命中后重试会加速封号，见运维笔记 #26/#27 经验：xhs 短时多次运行极易触发 461）。
# 冷却时长按平台分级：xhs 461/216 最重（216=账号级→当日停跑到次日 00:00）；
# wb blocked 常为评论端点软封/空帖误报 → 短冷却；dy 中。
RISK_COOLDOWN_FILE = ROOT / "logs" / "risk_cooldown.json"
# 2026-12-14 接入四平台：B站/知乎/快手/贴吧默认 4h（与 dy 同档，未实测前不激进）。
# 这些平台没有 xhs 那种「461 验证页 = 账号级风控需人工过滑块」的已知模式，
# 命中登录失效/频率限制时 4h 冷却足够，不占用整日停跑。
_COOLDOWN_H = {"xhs": 24.0, "wb": 2.0, "dy": 4.0,
               "bili": 4.0, "zhihu": 4.0, "ks": 4.0, "tieba": 4.0}
# xhs 2026-12-04 由 4h 提到 24h：461 落的是**验证页**（verifyBiz=461），属账号级风控，
# 4 小时连滑块都没人过就自动解冻，第二天接着撞——实测 12-03/12-04 连续两天同一枚会话被拦。
# 账号恢复只能靠人工过验证，冷却的职责是「别在坏号上继续打」，所以给足 24h。


def _next_midnight(now: datetime) -> datetime:
    """次日 00:00 = 全量批锚点（2026-09-02 起 03:00→00:00，见运维笔记 #56；
    若停在 03:00 会与 00:00 全量错身、当日 0~3 点帖缺一整天）。"""
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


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
    """记录一次风控命中 → 冷却截止。216=账号级重风控 → 当日停跑至次日 00:00；
    其余按 _COOLDOWN_H 分级。返回截止时间。"""
    now = datetime.now()
    if "216" in marker:
        until = _next_midnight(now)
        why = "216 账号级重风控 → 当日停跑至次日 00:00"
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
    seg = (text[idx:] if idx != -1 else text)
    # 09-15 修正：只在 WARNING/ERROR 级日志行里找标记。此前对整段做子串匹配，
    # 而成功采集时 INFO 行会打印帖/评论 JSON，creator_hash/计数字段可能恰好
    # 包含 "461" 等子串（实测 creator_hash '461b652b…' 触发假 461 → 误设 4h 冷却）。
    # 12-17 再修：只判断「行里有没有 error 字样」还不够——实测 00:16 那次 216 熔断
    # 是纯误报，命中的是一条 **INFO** 行：
    #   `Search notes response: {... user: {nickname: 'ERROR 404' ... cover: {height: 2160} ...}`
    # 昵称恰好叫「ERROR 404」+ 图片高 2160（216 是它的前缀）→ 判成「ERROR 行含 216」，
    # 直接把账号熔断到次日 00:00。该段日志真实告警只有 1 条 CDP 重连，12 次搜索全
    # `has_more: True` 正常。两条修正：
    #   ① 认**日志级别字段**（`MediaCrawler WARNING (` / `MediaCrawler ERROR (` /
    #      Traceback 块），不认正文里出现的 error 字样；
    #   ② 数字标记用**词边界**匹配，`2160` / `4616` 不算 216 / 461，且逐个标记
    #      独立校验（否则看到 216 会误报成 461）。
    # 注意日志级别的实际写法是 `MediaCrawler ERROR (core.py:300)`——级别词后面跟的是
    # 模块名括号，不是 `(ERROR)`。第一版按 `(ERROR)` 写导致真风控全漏，已改。
    _LEVEL_RE = re.compile(r"MediaCrawler (?:WARNING|ERROR|CRITICAL) \(")
    _NUM_MARK_RE = {m: re.compile(rf"(?<![0-9]){m}(?![0-9])")
                    for m in _RISK_MARKERS if m.isdigit()}
    in_tb = False
    for line in seg.splitlines():
        low = line.lower()
        is_level = bool(_LEVEL_RE.search(line))
        if line.lstrip().startswith("Traceback (most recent call last)"):
            in_tb = True
        elif is_level:
            in_tb = False
        if not (is_level or in_tb):
            continue
        for m in _RISK_MARKERS:
            if m.isdigit():
                if _NUM_MARK_RE[m].search(line):
                    return m
            elif m in low:
                return m
    return None


def crawl_by_ids(platform: str, id_or_urls: list[str],
                 max_comments: int | None = None,
                 stats_out: dict | None = None, budget_min: float | None = None,
                 sub_comments: bool = False) -> int:
    """detail 模式按指定 ID 直采帖子+评论：**评论补齐批 / 7 天热帖刷新的唯一通道**。

    wb/dy 传裸帖子 ID（posts.id 去掉平台前缀）；xhs 必须传完整笔记 URL（posts.url）。
    已有帖子的新评论按评论 id INSERT OR IGNORE 去重入库，旧评论永不删除
    （铁律 #2/#8: 按帖子 ID 去重保留首个，评论跟随帖子且只增不删）。

    B.1 解耦后的角色（2026-09-02）：搜索批 `max_comments=0` 只采帖，评论全部走这里
    ——评论端点（xhs 461 / wb blocked / dy 461）风险最高，独立成批后它再慢再挂也
    **丢不到帖子**（帖已在库里，简报/分析照常走）。本函数同样分片 + 熔断：
    连续 trip_after_chunks 片命中风控标记 → 跳过剩余片并写冷却；
    `budget_min` 到点（默认 comments.backfill_budget_min）放弃剩余片，只丢评论不丢时间。

    日志段头保持 `===== TS detail {platform} =====`（分隔符不带 x{N}）——
    last_risk_marker(prefix="detail") 靠它 rfind 取本片日志段；旧写法
    `detail wb x50 =====` 与分隔符不匹配，导致整份历史日志被当作「本次」扫，
    只要历史上出现过一次风控就永久误报（09-02 一并修复）。
    """
    ids = [str(x).strip() for x in id_or_urls if str(x).strip()]
    if not ids:
        return 0
    if in_risk_cooldown(platform):
        return 4   # 冷却中：跳过 detail 直采（热帖评论刷新）
    prof = DETAIL_PROFILE_BY_PLATFORM.get(platform, DETAIL_PROFILE)
    brk_cfg = rc_ctl.section("breaker", prof)
    chunks = rc_ctl.chunk_items(ids, int(brk_cfg.get("detail_chunk_size", 20)))
    # 片间停顿（2026-11-09）：detail 是逐帖请求评论，连续几十个请求贴合平台风控窗口。
    # 放在循环开头、冷却/预算判定之前 —— 睡醒后再判，看到的才是最新状态。
    gap_sec = float(rc_ctl.section("breaker", prof).get("detail_gap_sec", 0) or 0)
    # 失败退避（2026-12-08）：上一轮刚熔断就别立刻再来一次（12-08 03:10 → 03:11 的连击）。
    _wait, _marker = rc_ctl.trip_backoff_sec(platform)
    if _wait > 0:
        print(f"[crawl-byids] {platform}: 上一轮熔断（{_marker or '未知'}）还需退避 "
              f"{_wait / 60:.0f} 分钟，本轮不起子进程")
        if stats_out is not None:
            stats_out.setdefault("backoff_skipped", f"{_marker}:{_wait}s")
        return 0
    breaker = rc_ctl.breaker()
    breaker.begin_run(platform, "detail")
    budget = rc_ctl.Budget.minutes(
        float(budget_min if budget_min is not None
              else rc_ctl.section("comments").get("backfill_budget_min", 80)),
        f"{platform} 评论补齐批（{len(chunks)} 片）")
    st = stats_out if stats_out is not None else {}
    st.update({"ids": len(ids), "chunks_total": len(chunks), "chunks_done": 0,
               "chunks_skipped": 0, "markers": [], "breaker_tripped": False,
               "budget_hit": False, "worst_rc": 0})
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{platform}_crawl_detail.log"
    for i, chunk in enumerate(chunks):
        remain = len(chunks) - i
        if i > 0 and gap_sec > 0:
            print(f"[crawl-byids] {platform}: 片间停顿 {gap_sec:g}s（错峰，避免连续请求触发风控）")
            time.sleep(gap_sec)
        if in_risk_cooldown(platform) or breaker.status(platform, "detail").get("tripped"):
            st["chunks_skipped"] = remain
            break
        t_s = budget.timeout_s(MC_RUN_TIMEOUT)
        if t_s <= 0:
            budget.note_hit()
            st["budget_hit"] = True
            st["chunks_skipped"] = remain
            break
        cmd = _build_cmd(platform, None, crawl_type="detail",
                         specified_id=chunk, max_comments=max_comments)
        print(f"[crawl-byids] {platform}: 片 {i + 1}/{len(chunks)}（{len(chunk)} 条）开始"
              f"（详细日志 -> {log_path}）")
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} detail {platform} =====\n")
            lf.write(f"[ai-sentiment] detail chunk {i + 1}/{len(chunks)} ids={len(chunk)} "
                     f"timeout={t_s:.0f}s\n")
            lf.flush()
            env = os.environ.copy()
            env.update(_tmp_env())   # 同上：评论补齐通道也会起 Playwright
            cdp_env = _cdp_env(platform)
            if cdp_env:
                env.update(cdp_env)
            # detail/评论补齐通道同样支持出口代理（评论端点同样受 461 风控）
            try:
                px_env = _proxy_env(platform)
            except ip_guard.EgressBlocked as exc:
                lf.write(f"[ip-guard] {datetime.now():%H:%M:%S} 跳过本批：{exc}\n")
                print(f"[ip-guard] {platform} 详情批跳过：{exc}")
                st["chunks_skipped"] = remain
                st["skip_reason"] = "egress_blocked"
                return 0
            if px_env:
                env.update(px_env)
            env.update(rc_ctl.mc_env(enable_comments=True, profile=prof))  # 本通道就是来抓评论的
            # 楼中楼下钻（2026-12-04）：只有分层采集的 full 档会传 True。
            # MediaCrawler 侧 base_config.ENABLE_GET_SUB_COMMENTS 默认 0，这里显式置 1；
            # 不置时子进程继承不到该变量，行为与改造前完全一致。
            if sub_comments:
                env["MC_ENABLE_GET_SUB_COMMENTS"] = "1"
                env["MC_MAX_SUB_COMMENT_PAGES"] = str(int(
                    (rc_ctl.section("comments").get("paging") or {})
                    .get("max_sub_comment_pages", 3)))
            try:
                r = subprocess.run(cmd, cwd=MC_DIR, stdout=lf, stderr=subprocess.STDOUT,
                                   timeout=t_s, env=env)
            except subprocess.TimeoutExpired:
                lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} "
                         f"detail {platform} TIMEOUT {t_s:.0f}s killed =====\n")
                print(f"[crawl-byids] {platform}: 片 {i + 1}/{len(chunks)} 超时（>{t_s / 60:.0f}min），"
                      f"已强杀；剩余 {remain - 1} 片交由熔断/预算判定")
                st["chunks_done"] += 1
                if st["worst_rc"] == 0:
                    st["worst_rc"] = -1
                bs = breaker.record(platform, "detail", "timeout",
                                    skipped_chunks=remain - 1, detail=f"chunk {i + 1}")
                st["markers"].append("timeout")
                if bs.get("tripped"):
                    st["breaker_tripped"] = True
                    st["chunks_skipped"] = remain - 1
                    set_risk_cooldown(platform, "timeout")
                    break
                continue
        st["chunks_done"] += 1
        _slot = _PROXY_PICKED.get(platform)
        if _slot:
            try:
                _mk = last_risk_marker(platform, prefix="detail") or ""
                if not _mk and r.returncode != 0:
                    _mk = "exit"
                ip_guard.note_failed_marker(platform, _slot, _mk)
            except Exception as exc:  # noqa: BLE001
                print(f"[ip-guard] 记录失败（忽略）：{type(exc).__name__}: {exc}")
        if r.returncode != 0:
            print(f"[crawl-byids] {platform}: 片 {i + 1}/{len(chunks)} 退出码 {r.returncode}")
            if st["worst_rc"] == 0:
                st["worst_rc"] = r.returncode
        marker = last_risk_marker(platform, prefix="detail")
        if marker:
            st["markers"].append(marker)
        bs = breaker.record(platform, "detail", marker, skipped_chunks=max(0, remain - 1),
                            detail=f"chunk {i + 1}/{len(chunks)} ids={len(chunk)}")
        if bs.get("tripped"):
            st["breaker_tripped"] = True
            st["chunks_skipped"] = max(0, remain - 1)
            set_risk_cooldown(platform, marker or "timeout")
            break
        if i < len(chunks) - 1:
            rc_ctl.inter_run_sleep(platform, f"评论片 {i + 2}/{len(chunks)} 前", profile=prof)
    worst = st["worst_rc"]
    if worst == 0:
        done = st["chunks_done"]
        # 弃片原因分开写（2026-12-09）：旧版只要 chunks_skipped 非零就一律印
        # 「熔断跳过 N 片」，12-09 base·dy 明明是预算到点弃的 6 片，日志却记成熔断，
        # 交接里据此判成「出口被限流」，整整查错方向一晚。
        if st["chunks_skipped"]:
            if st["budget_hit"]:
                why = "预算到点弃"
            elif st["breaker_tripped"]:
                why = "熔断跳过"
            else:
                why = "平台冷却跳过"
            tail = f"，{why} {st['chunks_skipped']} 片"
        else:
            tail = ""
        print(f"[crawl-byids] {platform}: {done}/{len(chunks)} 片完成（{len(ids)} 条）{tail}")
    return 4 if (worst == 0 and st["chunks_skipped"] == len(chunks)) else worst


def _map_post(platform: str, d: dict) -> dict | None:
    """把各平台 jsonl 的一行归一成 posts 表字段；无 ID 返回 None（跳过）。

    字段差异（2026-12-14 接入四平台时按 store/*_store_impl.py 的实际落盘字段核对）：
      wb/xhs   : note_id, content/desc/text, note_url, attitudes/reposts
      dy       : aweme_id, desc, aweme_url
      bili     : video_id, title+desc, pubdate(epoch秒), like, reply(评论数), share, video_url
      zhihu    : content_id, content_text(+title/desc), created_time(epoch秒),
                 voteup_count(赞), comment_count, content_url
      ks       : video_id, title/desc(=caption), timestamp(epoch毫秒/秒), realLikeCount, video_url
      tieba    : note_id, title+desc, note_url, publish_time("YYYY-MM-DD HH:MM:SS" 字符串),
                 total_replay_num(回复数)
    """
    pid = str(d.get("note_id") or d.get("aweme_id") or d.get("video_id")
              or d.get("content_id") or d.get("id") or "").strip()
    if not pid:
        return None

    if platform == "bili":
        content = "\n".join(x for x in ((d.get("title") or "").strip(),
                                        (d.get("desc") or "").strip()) if x).strip()
        # URL 规范化到 BV 形态（2026-12-14）：B站 落盘的是 `/video/av{aid}`，而 detail
        # 直采的入参解析只认 `/video/BV…`（见 pipeline/bilibili_ids.py 头部说明）。
        # 存 BV 链接后，热帖刷新/评论补齐都能直接喂 posts.url，不必再转。
        url = bv_url(d.get("video_url") or d.get("url") or pid) \
            or d.get("video_url") or d.get("url")
        liked = d.get("liked_count")
        cmt = d.get("video_comment", d.get("comment_count"))
        shr = d.get("video_share_count", d.get("share_count"))
        ts = d.get("create_time") or d.get("pubdate")
    elif platform == "zhihu":
        content = "\n".join(x for x in ((d.get("title") or "").strip(),
                                        (d.get("content_text") or d.get("desc") or "").strip()) if x).strip()
        url = d.get("content_url") or d.get("url")
        liked = d.get("voteup_count", d.get("liked_count"))
        cmt = d.get("comment_count")
        shr = d.get("share_count")
        ts = d.get("created_time") or d.get("create_time")
    elif platform == "ks":
        content = "\n".join(x for x in ((d.get("title") or "").strip(),
                                        (d.get("desc") or "").strip()) if x).strip()
        if not content:
            content = (d.get("caption") or "").strip()
        url = d.get("video_url") or d.get("url")
        liked = d.get("liked_count")
        cmt = d.get("comment_count")  # 快手内容行无评论数，留空（评论数由评论表另计）
        shr = d.get("share_count")
        ts = d.get("create_time") or d.get("timestamp")
    elif platform == "tieba":
        content = "\n".join(x for x in ((d.get("title") or "").strip(),
                                        (d.get("desc") or "").strip()) if x).strip()
        url = d.get("note_url") or d.get("url")
        liked = d.get("liked_count")
        cmt = d.get("total_replay_num", d.get("comment_count"))
        shr = d.get("share_count")
        ts = d.get("publish_time") or d.get("create_time")
    else:  # wb / xhs / dy / tt —— 原逻辑不变
        content = (d.get("content") or d.get("desc") or d.get("text") or "").strip()
        title = (d.get("title") or "").strip()
        if title and title != content:
            content = f"{title}\n{content}".strip()
        url = d.get("note_url") or d.get("aweme_url") or d.get("url") or d.get("source")
        liked = d.get("liked_count", d.get("like_count", d.get("attitudes_count", 0)))
        cmt = d.get("comments_count", d.get("comment_count", 0))
        shr = d.get("shared_count", d.get("share_count", d.get("reposts_count", 0)))
        ts = (d.get("create_date_time") or d.get("create_time")
              or d.get("time") or d.get("publish_time"))

    return {
        "id": f"{platform}:{pid}",
        "platform": platform,
        "keyword": d.get("source_keyword"),
        "content": content,
        "nickname": d.get("nickname") or d.get("user_nickname"),
        "author_hash": d.get("creator_hash") or d.get("user_id"),
        "url": url,
        "liked_count": _int(liked),
        "comment_count": _int(cmt),
        "share_count": _int(shr),
        "published_at": _norm_ts(ts),
        "raw_json": json.dumps(d, ensure_ascii=False),
    }


def _map_comment(platform: str, d: dict) -> dict | None:
    """把各平台评论 jsonl 归一。评论的帖子外键字段各平台不同：
      wb/xhs: note_id | dy: aweme_id | bili/ks: video_id | zhihu: content_id | tieba: note_id
    时间字段：wb/xhs/dy 用 create_time/时间串；bili/ks 用 create_time；
             zhihu 用 publish_time；tieba 用 publish_time（字符串）。"""
    cid = str(d.get("comment_id") or d.get("id") or "").strip()
    note_id = str(d.get("note_id") or d.get("aweme_id") or d.get("video_id")
                  or d.get("content_id") or "").strip()
    if not cid or not note_id:
        return None
    if platform in ("bili", "ks"):
        ts = d.get("create_time") or d.get("timestamp")
    elif platform in ("zhihu", "tieba"):
        ts = d.get("publish_time") or d.get("create_time")
    else:
        ts = (d.get("create_date_time") or d.get("create_time")
              or d.get("time") or d.get("publish_time"))
    return {
        "id": f"{platform}:{cid}",
        "post_id": f"{platform}:{note_id}",
        "platform": platform,
        "content": (d.get("content") or d.get("text") or "").strip(),
        "nickname": d.get("nickname") or d.get("user_nickname"),
        "liked_count": _int(d.get("comment_like_count", d.get("like_count",
                            d.get("liked_count", 0)))),
        "parent_id": (d.get("parent_comment_id") or d.get("parent") or None) or None,
        "published_at": _norm_ts(ts),
        "raw_json": json.dumps(d, ensure_ascii=False),
    }


def ingest_platform(conn, platform: str, window=None,
                    files_since: str | None = None) -> tuple[int, int]:
    """把平台 jsonl 入库。

    window: 可选批窗口 (start, end)，datetime 或 "YYYY-MM-DD HH:MM:SS" 字符串。
    **2026-10-21 修复**：剪枝只处理「本批新增」，而剪枝之后评论补齐/热帖刷新还会再跑
    ingest——它们把刚被剪掉的历史帖从旧 jsonl 里重新灌回库（当天实测误灌 52834 条，
    积压从 0 涨到 5.3 万，analyze 被拖死）。修好文件名判据后这个问题才暴露（此前
    ingest 什么都不入，掩盖了它）。传 window 后：出窗帖不入库，其评论一并跳过。

    files_since: 可选 'YYYY-MM-DD'，只读文件名里日期 >= 该日的 jsonl（文件名形如
    search_contents_2026-10-27.jsonl）。2026-10-27 P2-1 加：热榜增量采集每 2 小时
    跑一次，而微博 jsonl 已积 80 个文件 / 145MB，全量重读一次要几十秒且纯属白干
    ——增量批只可能新增当天文件，限定文件集后 ingest 从「分钟级」降到「秒级」。
    文件名解析不出日期的一律**照读**（宁可多读不可漏读）。
    """
    jsonl_dir = RAW_DIR / PLATFORM_DIR[platform] / "jsonl"
    if not jsonl_dir.exists():
        print(f"[ingest] {platform}: 目录不存在 {jsonl_dir}")
        return 0, 0
    new_posts = new_comments = refreshed = skipped_win = 0
    ws = we = None
    if window:
        ws, we = (window[0], window[1])
        if hasattr(ws, "strftime"):
            ws, we = ws.strftime("%Y-%m-%d %H:%M:%S"), we.strftime("%Y-%m-%d %H:%M:%S")
    out_of_window: set[str] = set()   # 出窗帖 id：其评论一并跳过（避免孤儿评论）
    _date_re = re.compile(r"(\d{4}-\d{2}-\d{2})")
    files_skipped = 0
    for f in sorted(jsonl_dir.glob("*.jsonl")):
        if files_since:
            m = _date_re.search(f.stem)
            if m and m.group(1) < files_since:
                files_skipped += 1
                continue
        # 2026-10-20 真实缺陷修复：原判据是 `"contents." in f.name` / `"comments." in f.name`，
        # 只匹配「文件名里 contents 后面紧跟一个点」的旧版命名（如 tt_热榜_contents.jsonl）。
        # 而 MediaCrawler 现行按日期分文件写作 `search_contents_2026-10-20.jsonl`、
        # `search_comments_2026-10-19.jsonl`（下划线），两个判据**都为 False** → 整个文件
        # 被 `continue` 静默跳过。后果：微博/小红书/抖音抓多少都进不了库，
        # `[ingest] wb: 新增帖子 0`，而头条因文件名巧合含 `contents.` 照常入库
        # —— 这正是 8-31 起「每批保留 0~2 条」、系统静默空跑近两个月的真因。
        # 改为子串匹配（兼容 contents / contents_ / contents.），评论优先。
        name = f.name.lower()
        is_comment = "comment" in name
        is_content = (not is_comment) and ("content" in name)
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
                if p:
                    if ws:
                        pa = p.get("published_at")
                        if not (pa is not None and ws <= pa < we):
                            out_of_window.add(str(p.get("id")))
                            skipped_win += 1
                            continue
                    if insert_post(conn, p):
                        new_posts += 1
                    # 2026-09 计数回写：重复帖把互动数单调升到更高快照
                    # （jsonl 只增不删、每次全量重读，历史行里的旧值不会回退已有计数——
                    # bump 内部 MAX + 更大者才更新，幂等安全）
                    elif bump_post_stats(conn, p):
                        refreshed += 1
            else:
                c = _map_comment(platform, d)
                if c and str(c.get("post_id") or "") in out_of_window:
                    continue
                if c and insert_comment(conn, c):
                    new_comments += 1
    conn.commit()
    print(f"[ingest] {platform}: 新增帖子 {new_posts} / 新增评论 {new_comments}"
          f" / 计数回写 {refreshed}"
          + (f" / 出窗跳过 {skipped_win}" if ws else "")
          + (f" / 旧文件跳过 {files_skipped}" if files_skipped else ""))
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
