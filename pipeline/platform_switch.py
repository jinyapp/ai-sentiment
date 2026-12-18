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
    """是否启用（只判 disabled，不含隔天轮换）。

    刻意不把轮换并进来：is_enabled 的语义是「这个平台配置上还采不采」，
    健康检查/status/报告口径都靠它判断「该不该有数据」——若把轮空也算成停采，
    轮空那天健康检查会误报「该平台今天没产出」。轮空是排班问题，不是开关问题。
    需要「今天实际跑哪些平台」请用 filter_enabled()。
    """
    return (platform or "").strip().lower() not in disabled()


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

    ⚠ 2026-12-15 实测源码：这个杠杆对 bili / tieba 基本无效，因为它们在 vendor core.py
    里把 page_size 写死了（bili 20 / tieba 10），且 MAX_NOTES_COUNT 小于该值时会被
    **反向抬回**整页大小（bilibili/core.py:209-211、tieba/core.py:157-159）。
    即：配 tieba=10 是有效下限（20→10），配 bili=8 等于没配。别拿它当 bili 的降本手段。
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


def alternate() -> list[str]:
    """隔天轮换的平台列表（config/platforms.yaml 的 platforms_alternate，2026-12-15）。

    返回配置顺序（顺序即轮换顺序），已去重、小写。
    """
    cfg = _cfg()
    raw = cfg.get("platforms_alternate") or []
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for p in raw:
        k = str(p).strip().lower()
        if k and k not in out:
            out.append(k)
    return out


def alternate_off(now=None) -> set[str]:
    """今天轮空（应当跳过）的轮换平台短名集合。

    轮换规则：把列表按「日期奇偶」分成两半，奇日跑前半、偶日跑后半。
    两个平台 → 严格交替；>2 个 → 每天一半在跑（余数日全部跑后半，避免长期饿死同一家）。
    单平台无法轮换，恒为启用（返回空集）。

    为什么用 toordinal() 而不是「距某个基准的天数」：与 shudi_words_daily 的口径一致，
    同一套日历假设，排查时不用记第二个基准日。
    """
    from datetime import datetime as _dt

    lst = alternate()
    if len(lst) < 2:
        return set()
    now = now or _dt.now()
    half = (len(lst) + 1) // 2
    # 奇日跑前半（0..half-1），偶日跑后半（half..end）
    group = 0 if now.toordinal() % 2 != 0 else 1
    run = set(lst[group * half:(group + 1) * half])
    return {p for p in lst if p not in run}


def filter_enabled(platforms, now=None) -> list[str]:
    """过滤掉停采平台 + 今日轮空的平台，保持原顺序。

    2026-12-15：原来只过 disabled()，现在叠加 platforms_alternate 的当日轮空判定。
    调用点（crawl_full / crawl_incremental / 评论补齐 / 热榜刷新）都走这里，
    所以「隔天轮换」是全局生效的，不需要各处分别判断。
    """
    off = disabled() | alternate_off(now)
    return [p for p in platforms if (p or "").strip().lower() not in off]


def summary(now=None) -> str:
    """一行摘要，供批次日志打印（无停采/无轮空时返回空串）。"""
    off = sorted(disabled())
    alt_off = sorted(alternate_off(now))
    parts = []
    if off:
        parts.append(f"停采平台 {off}（config/platforms.yaml）")
    if alt_off:
        parts.append(f"隔天轮空 {alt_off}（platforms_alternate）")
    return "；".join(parts)
