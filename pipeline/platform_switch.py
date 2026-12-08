"""平台采集开关（2026-10-22 新增）：config/platforms.yaml 的 disabled 列表。

背景：小红书（xhs）依赖扫码登录态，寿命约 24h；到期后每批只跑到
`pong: Login state result: False` → `DataFetchError` 连续熔断，需要人工反复扫码。
与其把 xhs 从 themes.yaml / topics.yaml 的平台列表里删掉（那两个是词表生成物，
恢复时得逐主题改回来），不如加一个独立开关：**列在这里就停采，删掉就恢复**。

作用范围：只控制「发不发采集请求」——00:00 全量批、18:00 增量批、评论补齐、
热榜刷新全部走本开关。库内历史帖、分析与简报统计口径不受影响（历史 xhs 帖
照常计入报告，只是不再有新数据）。

用法：
    config/platforms.yaml
        disabled:
          - xhs
    恢复：删掉该行即可，无需改代码。
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SWITCH_PATH = ROOT / "config" / "platforms.yaml"

_CACHE: tuple[float, set[str]] | None = None


def _mtime() -> float:
    try:
        return SWITCH_PATH.stat().st_mtime
    except OSError:
        return 0.0


def disabled() -> set[str]:
    """当前停采的平台短名集合（文件不存在/为空 → 空集，即全部启用）。"""
    global _CACHE
    mt = _mtime()
    if _CACHE is not None and _CACHE[0] == mt:
        return _CACHE[1]
    out: set[str] = set()
    if mt:
        try:
            cfg = yaml.safe_load(SWITCH_PATH.read_text(encoding="utf-8")) or {}
            raw = cfg.get("disabled") or []
            if isinstance(raw, str):
                raw = [raw]
            out = {str(p).strip().lower() for p in raw if str(p).strip()}
        except Exception as exc:  # 配置坏掉不能拖垮批次：降级为「全部启用」并提示
            print(f"[switch] config/platforms.yaml 解析失败（{exc}），按全部启用处理")
            out = set()
    _CACHE = (mt, out)
    return out


def is_enabled(platform: str) -> bool:
    return (platform or "").strip().lower() not in disabled()


def filter_enabled(platforms) -> list[str]:
    """过滤掉停采平台，保持原顺序。"""
    off = disabled()
    return [p for p in platforms if (p or "").strip().lower() not in off]


def summary() -> str:
    """一行摘要，供批次日志打印（无停采时返回空串）。"""
    off = sorted(disabled())
    return f"停采平台 {off}（config/platforms.yaml）" if off else ""


def _cfg() -> dict:
    if not _mtime():
        return {}
    try:
        return yaml.safe_load(SWITCH_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def hot_only() -> set[str]:
    """只取热榜的平台（config/platforms.yaml 的 hot_only，2026-12-08）。

    头条的关键词搜索自 12-03 起恒为 0 产出（12-07 18:00 实测「搜索 0 + 热榜 98 +
    本地 feed 6」，T2/T4 同样 0），但它仍每批打 44 次请求、烧几百 MB 流量。
    列在这里的平台跳过「关键词搜索」通道，只保留热榜与太原本地 feed
    （后者是每日属地投稿的唯一来源，只有 1 个请求，保留）。
    """
    cfg = _cfg()
    raw = cfg.get("hot_only") or []
    if isinstance(raw, str):
        raw = [raw]
    return {str(p).strip().lower() for p in raw if str(p).strip()}


def is_hot_only(platform: str) -> bool:
    return (platform or "").strip().lower() in hot_only()


def notes_per_keyword(platform: str) -> int | None:
    """每关键词抓取条数（config/platforms.yaml 的 notes_per_keyword，可只配某些平台）。

    流量治理杠杆（2026-10-22）：搜索页数 ≈ 词数 × ceil(N/每页条数)，N 从 20 降到 10
    搜索响应量近乎减半。未配置返回 None（沿用 vendor 默认 20，不改变现有行为）。
    """
    cfg = _cfg()
    raw = cfg.get("notes_per_keyword") or {}
    if not isinstance(raw, dict):
        return None
    v = raw.get((platform or "").strip().lower())
    try:
        n = int(v)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None
