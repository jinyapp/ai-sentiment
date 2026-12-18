"""评论分层采集（2026-12-04）：按热度把当日属地帖分成 full / deep / base 三档采集。

## 为什么要有这个模块

旧口径只看「重点帖（risk≥0.6 或互动≥1000）→ 50 条；其余 → 10 条」。12-03 实测：
属地帖 627 条，标称评论 >0 的 195 帖，真正有评论行的只有 82 帖、632 行，
对平台标称 5099 条覆盖 **12.4%**，平均每帖 7.7 条。报告里「632/5099」那一行
看着像系统残废，实际不是过滤问题（`report._comment_sample` 只按 post_id 聚合，
不筛评论者属地/内容），而是**采得太浅**。

再往下拆，三个收窄环节：① 搜索批 max_comments=0（评论全走独立补齐批）；
② 补齐批只覆盖剪枝后的部分帖；③ 单帖 10 条天花板。

改法：按当日热度分档，热点帖吃全量，长尾帖保底 10 条。

## 排序分

score = Σ w·log10(1+n)，n 取 评论 / 赞 / 转。三项量纲差一个数量级（赞常是评论的 20 倍），
直接相加会退化成「按赞排序」，热点帖的争议量被点赞数掩盖。

12-03 实测：Top10 占标称评论 68%、Top30 占 82%；分档后合计覆盖 95%（原 12.4%）。

## 全量档的两个坑（都在这处理）

1. **楼中楼**：抖音 comment_count 含回复，`ENABLE_GET_SUB_COMMENTS` 默认关，
   过去「全量」实际只拿主楼（12-03 的 2103 条帖实采 98 条，parent_id 全是 "0"）。
   故 full 档传 `sub_comments=True`，其余档不开（长尾帖白翻回复页）。
2. **翻页终止**：只靠 has_more 会被置顶热评反复返回卡到天亮。三个条件：
   has_more=false / 连续 zero_gain_stop 页零新增 / 达 max_pages。

## 对账

每帖跑完写 `comment_crawl_log`（expected / fetched / main / sub / stop_reason）。
没有这张表，「全量」就是一句无法证伪的话；报告要靠它印「前 10 实采率」。

CLI:
    python pipeline\\comment_tiers.py --date 2026-12-03 --plan          # 只算不抓
    python pipeline\\comment_tiers.py --date 2026-12-03 --run --tiers full
    python pipeline\\comment_tiers.py --date 2026-12-03 --run --tiers deep,base --platforms dy,wb
"""
from __future__ import annotations

import argparse
import random
import sys
from datetime import date as _date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import risk_control as rc_ctl  # noqa: E402
from db import get_conn, log_run, now_iso  # noqa: E402
from collect_social import (DETAIL_PROFILE, DETAIL_PROFILE_BY_PLATFORM,  # noqa: E402
                           crawl_by_ids, ingest_platform)
from crawl_common import detail_id_form  # noqa: E402

# detail 通道的评论页码大小（估算请求量用；实际由平台接口决定）
# B站/知乎/快手/贴吧 未做实测校准，按各自接口默认 20 条/页计，只影响「预计耗时」
# 这个展示口径，不影响真实采集上限（上限是 max_comments）。
PAGE_SIZE = {"dy": 20, "wb": 20, "xhs": 10, "tt": 20,
             "bili": 20, "zhihu": 20, "ks": 20, "tieba": 20}
DEFAULT_PAGE_SIZE = 20
# 每帖的固定开销（打开详情页、签名、首屏），秒
PER_POST_OVERHEAD_S = 3.0
TIER_ORDER = ("full", "full2", "deep", "base", "rand")
# 夜间档（2026-12-09）：预算单独一组（comments.backfill_budget_min_night），
# 其余档（deep/base/rand）共用 18:00 批那份（comments.backfill_budget_min）。
NIGHT_TIERS = ("full", "full2")


# ---------------------------------------------------------------- 配置 / 选帖

def _cfg() -> dict:
    return rc_ctl.section("comments")


def tiers_cfg() -> dict:
    return _cfg().get("tiers") or {}


def score(cc: int, lk: int, sh: int, w: dict) -> float:
    import math
    return (float(w.get("comment", 1.0)) * math.log10(1 + max(cc, 0))
            + float(w.get("like", 1.0)) * math.log10(1 + max(lk, 0))
            + float(w.get("share", 1.0)) * math.log10(1 + max(sh, 0)))


def _rank_cfg(name: str) -> tuple[int, int]:
    t = tiers_cfg().get(name) or {}
    rk = t.get("rank") or [1, 10]
    return int(rk[0]) - 1, int(rk[1]) - 1      # 转成 0 起下标，右开


def ceiling_cap() -> int:
    """单帖评论硬天花板（comments.tiers.ceiling，2026-12-14）；0/未设 = 不限。"""
    c = int(tiers_cfg().get("ceiling", 0) or 0)
    return c if c > 0 else 0


def _cap_of(tier: str) -> int:
    """档位单帖上限；0 表示全量（这里折算成 max_pages×page_size 的硬顶）。

    最终值一律过一遍 ceiling（见 clamp_cap）——ceiling 是全局天花板，
    档位 cap / 运行时 caps 覆盖都不得越过它。
    """
    cap = int((tiers_cfg().get(tier) or {}).get("cap", 0) or 0)
    if cap > 0:
        return cap
    pages = int((_cfg().get("paging") or {}).get("max_pages", 120))
    return pages * 40          # 40 是各平台单页上限取大，防 hash 上限被低估


def clamp_cap(v: int) -> int:
    """把任意上限夹到单帖硬天花板内（ceiling=0 时不限）。"""
    ceil_ = ceiling_cap()
    v = int(v)
    return min(v, ceil_) if ceil_ else v


def select_tiers(conn, day: str, platforms: list[str] | None = None,
                 caps: dict[str, int] | None = None) -> dict:
    """返回 {tier: [post rows]}，每条带 _rank / _score / _cap。

    排序范围是**当日全部属地帖**（跨平台统一排名，不按平台各取 Top10）——
    「前 10 热点」应该是全市的 10 条，不是每平台 10 条。
    候选只取标称评论 ≥1 的帖：标称 0 的帖采了也是空，12-03 有 432 个这样的帖。

    caps（2026-12-09）：按档覆盖单帖上限。同一档位在晚报批和夜间批要不同的深度
    （full 晚报 100 条 / 夜间 2400 条），而配置里的 cap 只有一个值，靠运行时覆盖区分。
    """
    cfg = tiers_cfg()

    def cap_for(t: str) -> int:
        if caps and t in caps:
            return clamp_cap(int(caps[t]))
        return clamp_cap(_cap_of(t))
    w = cfg.get("score_weights") or {}
    min_cc = int(_cfg().get("backfill_min_comment_count", 1))
    rows = conn.execute(
        """SELECT p.id, p.platform, p.url, p.comment_count AS cc,
                  COALESCE(p.liked_count, 0) AS lk, COALESCE(p.share_count, 0) AS sh
             FROM posts p
            WHERE substr(p.published_at, 1, 10) = ?
              AND p.is_local = 1
              AND COALESCE(p.comment_count, 0) >= ?""",
        (day, max(min_cc, 1)),
    ).fetchall()
    rows = [dict(r) for r in rows]
    if platforms:
        rows = [r for r in rows if r["platform"] in platforms]
    # 2026-12-04：整平台豁免评论采集。xhs 的评论接口与搜索共用同一账号风控池，
    # 而它的帖量极小（12-03 仅 14 帖属地），为 100 多条评论去撞 461 不值。
    # 想恢复：把这个平台从 comments.exclude_platforms 里删掉即可。
    _ex = set(cfg.get("exclude_platforms") or [])
    if _ex:
        dropped = [r for r in rows if r["platform"] in _ex]
        rows = [r for r in rows if r["platform"] not in _ex]
        if dropped:
            by_pf: dict[str, int] = {}
            for r in dropped:
                by_pf[r["platform"]] = by_pf.get(r["platform"], 0) + 1
            print(f"[tiers] 豁免评论采集：{by_pf}（comments.exclude_platforms）")
    rows.sort(key=lambda r: score(r["cc"], r["lk"], r["sh"], w), reverse=True)
    for i, r in enumerate(rows):
        r["_rank"] = i + 1
        r["_score"] = round(score(r["cc"], r["lk"], r["sh"], w), 3)

    out: dict[str, list[dict]] = {t: [] for t in TIER_ORDER}
    f0, f1 = _rank_cfg("full")
    f2_0, f2_1 = _rank_cfg("full2")
    d0, d1 = _rank_cfg("deep")
    b0, b1 = _rank_cfg("base")
    for r in rows:
        i = r["_rank"] - 1
        if f0 <= i <= f1:
            out["full"].append({**r, "_cap": cap_for("full")})
        elif f2_0 <= i <= f2_1:
            out["full2"].append({**r, "_cap": cap_for("full2")})
        elif d0 <= i <= d1:
            out["deep"].append({**r, "_cap": cap_for("deep")})
        elif b0 <= i <= b1:
            out["base"].append({**r, "_cap": cap_for("base")})

    # base 分平台截断（2026-12-09）：预算按 (档位, 平台) 各给一份，但帖量不分平台。
    # 12-09 实测 base·dy 108 帖＝14 片、每片 11.5 分，90 分预算只够 8 片，剩下 6 片
    # 在到点后被弃；而被弃的长尾帖实采 1.1 条评论/帖（deep 档 28 条/帖）。
    # 先按平台截断，再叠跨平台的 max_posts_per_day，被砍的进 random 档抽样。
    dropped: list[dict] = []
    per_pf = (cfg.get("base") or {}).get("max_posts_per_platform") or {}
    if per_pf:
        kept: list[dict] = []
        kept_n: dict[str, int] = {}
        for r in out["base"]:
            lim = per_pf.get(r["platform"])
            if lim is not None and kept_n.get(r["platform"], 0) >= int(lim):
                dropped.append(r)
                continue
            kept_n[r["platform"]] = kept_n.get(r["platform"], 0) + 1
            kept.append(r)
        if dropped:
            print(f"[tiers] base 分平台截断：丢弃 {len(dropped)} 帖"
                  f"（上限 {per_pf}），余 {len(kept)} 帖")
        out["base"] = kept

    # base 超上限：按分截断，超出的部分随机补少量，保证长尾没被「按分静默丢弃」
    base_max = int((cfg.get("base") or {}).get("max_posts_per_day", 200) or 0)
    if base_max and len(out["base"]) > base_max:
        head, tail = out["base"][:base_max], out["base"][base_max:]
        dropped += tail
        out["base"] = head
    if dropped:
        rnd = cfg.get("random") or {}
        n = int(rnd.get("size", 20) or 0) if rnd.get("enabled", True) else 0
        pick = random.Random(day).sample(dropped, min(n, len(dropped))) if n else []
        cap_rand = clamp_cap(int(rnd.get("cap", 10) or 10))
        out["rand"] = [{**r, "_cap": cap_rand} for r in pick]

    for t in out:
        out[t].sort(key=lambda r: r["_rank"])
    return out


# ---------------------------------------------------------------- 对账表

def ensure_log_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS comment_crawl_log (
             day         TEXT NOT NULL,
             post_id     TEXT NOT NULL,
             platform    TEXT,
             tier        TEXT,            -- full / deep / base / rand
             tier_rank   INTEGER,         -- 当日在属地帖热度榜的名次
             expected    INTEGER,         -- 平台标称评论数（含回复）
             fetched     INTEGER,         -- 跑完后该帖在库里的评论行数
             main_cnt    INTEGER,         -- parent_id 为空/"0" 的主楼数
             sub_cnt     INTEGER,         -- parent_id 非零的楼中楼数
             pages_est   INTEGER,         -- 估算翻页数
             stop_reason TEXT,            -- done / capped / breaker / budget / skipped
             crawled_at  TEXT,
             PRIMARY KEY (day, post_id)
           )""")
    conn.commit()


def _counts(conn, post_id: str) -> tuple[int, int]:
    main = conn.execute(
        "SELECT COUNT(*) FROM comments WHERE post_id = ?"
        " AND (parent_id IS NULL OR parent_id = '' OR parent_id = '0')",
        (post_id,)).fetchone()[0]
    sub = conn.execute(
        "SELECT COUNT(*) FROM comments WHERE post_id = ?"
        " AND parent_id IS NOT NULL AND parent_id <> '' AND parent_id <> '0'",
        (post_id,)).fetchone()[0]
    return main, sub


def write_log(conn, day: str, rows: list[dict], tier: str, stop_reason: str) -> None:
    ts = now_iso()
    for r in rows:
        main, sub = _counts(conn, r["id"])
        conn.execute(
            "INSERT OR REPLACE INTO comment_crawl_log"
            " (day, post_id, platform, tier, tier_rank, expected, fetched,"
            "  main_cnt, sub_cnt, pages_est, stop_reason, crawled_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (day, r["id"], r["platform"], tier, r.get("_rank"), r["cc"], main + sub,
             main, sub, _pages_est(r["platform"], min(r["cc"], r["_cap"])), stop_reason, ts))
    conn.commit()


# ---------------------------------------------------------------- 估算

def _pages_est(platform: str, n: int) -> int:
    ps = PAGE_SIZE.get(platform, DEFAULT_PAGE_SIZE)
    return max(1, -(-max(n, 0) // ps))


def _detail_minutes(platform: str, rows: list[dict], sub: bool,
                    sec_page: float) -> tuple[float, int]:
    """单平台本档的实际耗时（分钟，含片间停顿）与页数。

    2026-12-09 修正：旧式只算 pages×sec_per_page，把 detail 通道真正的两大开销
    全漏了 ——「单帖间隔」throttle.crawl_max_sleep_sec（dy 24s / wb 28s）和
    「片间」detail_gap_sec + inter_run_sleep（dy 240+60~90s、wb 300+60~90s）。
    12-09 实测 base·dy 108 帖 14 片：旧式估 32 分、实际 154 分，干跑一直以为
    90 分预算够用，于是每晚都停在半路还以为是风控。这里按 crawl_by_ids 的真实
    节奏复算：每帖 = 页数×sec_per_page + 固定开销 + 一次单帖间隔；片间 = 停顿+抖动。

    校准（12-08/12-09 实测）：base·dy 8 帖 1 页/帖 → 8×18 + 8×(3+24) = 360s 采集
    + 240s 片间 + 75s 抖动 ≈ 11.2 分，与日志里 11.5 分/片吻合。
    """
    prof = DETAIL_PROFILE_BY_PLATFORM.get(platform, DETAIL_PROFILE)
    per_page = sec_page * (3.0 if sub else 1.0)
    t = rc_ctl.section("throttle", prof)
    sleep_s = float(t.get("crawl_max_sleep_sec", 5) or 0)
    inter = (float(t.get("inter_run_sleep_sec", 8) or 0)
             + float(t.get("inter_run_jitter_sec", 7) or 0) / 2.0)
    b = rc_ctl.section("breaker", prof)
    chunk_size = max(1, int(b.get("detail_chunk_size", 12) or 12))
    gap = float(b.get("detail_gap_sec", 0) or 0)
    pages = sum(_pages_est(r["platform"], min(r["cc"], r["_cap"])) for r in rows)
    crawl = pages * per_page + len(rows) * (PER_POST_OVERHEAD_S + sleep_s)
    n_chunks = -(-len(rows) // chunk_size)
    return (crawl + max(0, n_chunks - 1) * (gap + inter)) / 60.0, pages


def estimate(sel: dict) -> dict:
    """按档估算：帖数 / 标称 / 预计抓 / 页数 / 预计分钟。

    翻页耗时取 paging.sec_per_page（默认 18s/页，12-04 实测）。开着楼中楼的档
    按 ×3 估——每个带回复的主楼都要单独发请求，实测 24 页≈35 分钟就是这么来的。
    片间停顿与单帖间隔按平台档案计入（见 _detail_minutes），干跑的数才对得上
    真实日志；对不上的话「预算够不够」永远判断错。
    """
    paging = _cfg().get("paging") or {}
    sec_page = float(paging.get("sec_per_page", 18) or 18)
    out = {}
    for tier in TIER_ORDER:
        rows = sel.get(tier) or []
        if not rows:
            continue
        ex = sum(r["cc"] for r in rows)
        plan_n = sum(min(r["cc"], r["_cap"]) for r in rows)
        sub = bool((tiers_cfg().get(tier) or {}).get("sub_comments", False))
        by_pf: dict[str, int] = {}
        minutes = 0.0
        pages = 0
        for r in rows:
            by_pf[r["platform"]] = by_pf.get(r["platform"], 0) + 1
        for pf in by_pf:
            m, p = _detail_minutes(pf, [r for r in rows if r["platform"] == pf],
                                   sub, sec_page)
            minutes += m        # 预算是按平台各给一份的，故各平台耗时相加
            pages += p
        out[tier] = {"posts": len(rows), "expected": ex, "planned": plan_n,
                     "pages": pages, "minutes": minutes, "by_platform": by_pf}
    return out


def print_plan(day: str, sel: dict, est: dict, evening_all: bool = False) -> None:
    total_posts = sum(r["posts"] for r in est.values())
    all_rows = [r for t in TIER_ORDER for r in (sel.get(t) or [])]
    total_expected = sum(r["cc"] for r in all_rows)
    planned = sum(r["planned"] for r in est.values())
    pages = sum(r["pages"] for r in est.values())
    minutes = sum(r["minutes"] for r in est.values())
    print(f"\n===== 评论分层计划 {day} =====")
    print(f"候选帖（属地·标称评论≥1）：{len(all_rows)}　标称评论合计：{total_expected}")
    print(f"{'档位':<6}{'帖数':<6}{'标称':<8}{'预计抓':<8}{'页数':<7}{'预计耗时':<10}平台分布")
    for tier in TIER_ORDER:
        e = est.get(tier)
        if not e:
            continue
        print(f"{tier:<6}{e['posts']:<6}{e['expected']:<8}{e['planned']:<8}"
              f"{e['pages']:<7}{e['minutes']:>6.1f} 分   "
              + " ".join(f"{k}:{v}" for k, v in sorted(e["by_platform"].items())))
    pct = planned * 100.0 / max(total_expected, 1)
    print(f"{'合计':<6}{total_posts:<6}{total_expected:<8}{planned:<8}{pages:<7}{minutes:>6.1f} 分")
    print(f"           覆盖率 {planned}/{total_expected} = {pct:.0f}%（旧口径 12-03 为 12%）")

    # 预算对账（2026-12-09）：估算里加了片间停顿之后，这里直接判「跑不跑得完」。
    # 预算分组：夜间档（full/full2）各一份 night，其余档共用一份 evening。
    # 组内必须按**累计**比：逐档比的话 14.8/22.1/30.6/25.6 每档都小于 90，
    # 合计 93.1 却已经超出——12-09 干跑就是因为这条一直不告警，才误以为 78 分够用。
    cc = _cfg()
    evening_b = float(cc.get("backfill_budget_min", 90) or 0)
    night_b = float(cc.get("backfill_budget_min_night", 300) or 0)

    def _in_night(t: str) -> bool:
        return (t in NIGHT_TIERS) and not evening_all
    evening_sum = sum(e["minutes"] for t, e in est.items() if not _in_night(t))
    if evening_b and evening_sum > evening_b:
        share = evening_b / evening_sum
        print(f"           ⚠ 18:00 组合计预计 {evening_sum:.0f} 分 > 预算 {evening_b:.0f} 分："
              f"约 {share * 100:.0f}% 能跑完，尾部档位（base）到点弃片")
    for tier in TIER_ORDER:
        e = est.get(tier)
        if not e or not _in_night(tier):
            continue
        if night_b and e["minutes"] > night_b:
            share = night_b / e["minutes"]
            print(f"           ⚠ {tier} 预计 {e['minutes']:.0f} 分 > 预算 "
                  f"{night_b:.0f} 分：约 {share * 100:.0f}% 能跑完，其余到点弃片")

    for head_tier in ("full", "full2"):
        head = sel.get(head_tier) or []
        if head:
            print(f"\n{head_tier} 档明细（含楼中楼，单帖≤{head[0]['_cap']}）：")
            for r in head:
                print(f"  #{r['_rank']:<3}{r['platform']:>3}  标称 {r['cc']:<6}"
                      f"约 {_pages_est(r['platform'], min(r['cc'], r['_cap'])):>4} 页  "
                      f"score {r['_score']}  {r['id']}")


# ---------------------------------------------------------------- 执行

def expand_tiers(tiers: list[str]) -> list[str]:
    """档位别名展开（2026-12-04）。

    full  = 「全量档」这一组，包含 full(1~3 名) + full2(4~10 名) 两段。
    计划任务里写的是 `-Tiers full`，而改任务动作需要管理员（当前进程没有权限），
    所以在代码里展开——否则 4~10 名会掉回 deep 的 100 条上限，方案乙等于白做。
    想只跑前 3 名写 `-Tiers full1`。
    """
    out: list[str] = []
    for t in tiers or []:
        if t == "full":
            out += ["full", "full2"]
        elif t == "full1":
            out.append("full")
        else:
            out.append(t)
    return list(dict.fromkeys(out))


def run(conn, day: str, tiers: list[str] | None = None,
        platforms: list[str] | None = None, budget_min: float | None = None,
        caps: dict[str, int] | None = None, ignore_hours: bool = False,
        wall_deadline: str | None = None) -> dict:
    """按档采集。tiers 缺省 = full,deep,base（rand 随 base 一起）。

    caps / ignore_hours / wall_deadline 是 2026-12-09 晚报批的入口：
    晚报批要在 19:00~20:15 里采 full/full2（配置里它们是 0~6 点的夜间档），
    并只取浅层（100/60 条）。用参数显式声明，不靠改配置的单一 cap 值。
    """
    cfg = tiers_cfg()
    if not cfg.get("enabled", True):
        print("[tiers] comments.tiers.enabled=false，跳过分层采集")
        return {}
    # 夜间闸（2026-12-04）：深挖档单帖上百页连续翻页，白天跑必吃 216。
    # 12-04 09:00 实测：40 分钟触发 dy 账号级风控，detail 停跑到次日 00:00。
    # 逐档读自己的 only_hours（full / full2 都是夜间档），没配的档不受限。
    # ignore_hours=true 时不看这道闸——晚报批只浅采 100/60 条，不是上百页那种动作。
    hour = datetime.now().hour
    if tiers is None:
        tiers = ["full", "full2", "deep", "base", "rand"]
    else:
        tiers = expand_tiers(tiers)
    gated = []
    for t in list(tiers):
        oh = (cfg.get(t) or {}).get("only_hours")
        if oh and not ignore_hours and not (int(oh[0]) <= hour < int(oh[1])):
            gated.append(f"{t}（只跑 {oh[0]:02d}:00~{oh[1]:02d}:00，现在 {hour:02d} 点）")
            tiers = [x for x in tiers if x != t]
    if gated:
        print("[tiers] 夜间闸跳过：" + "、".join(gated))
    sel = select_tiers(conn, day, platforms, caps=caps)
    # 注意：tiers 为 None 才取默认全部档；空列表必须视为「没有要跑的档」并直接返回，
    # 否则会退回默认值把 full 档也跑起来（2026-12-04 踩过：夜间闸跳过 full 后
    # 传进来空列表，反而把 10 帖全量又跑了一遍）。
    want = [t for t in (["full", "full2", "deep", "base", "rand"] if tiers is None else tiers)
            if t in sel]
    if not want:
        print("[tiers] 本次没有要执行的档位（夜间闸/平台过滤后为空），退出")
        return {}
    ensure_log_table(conn)
    cc = _cfg()
    # 预算分组（2026-12-09）：同组共享一个截止时间，每次调用传「距截止还剩多少分钟」。
    # 旧口径是 crawl_by_ids 每调一次各建一份 Budget.minutes(90)，而这里是按
    # 「档位 × 平台」逐个调用的 —— 四份预算叠起来理论上能跑 6 小时。12-09 从 19:00
    # 跑到 21:12（越过 jobs.yaml 的 20:20 deadline 52 分钟）就是这么来的，
    # 而同一批 14 片又只够跑 8 片，两个方向的偏差同时存在。
    # 现在：18:00 批的 deep/base/rand 共用一份；夜间 full/full2 各一份（窗口 380 分钟兜底）。
    if budget_min is not None:          # CLI 显式指定：所有组都用这个值
        evening_min = night_min = float(budget_min)
    else:
        evening_min = float(cc.get("backfill_budget_min", 90) or 90)
        night_min = float(cc.get("backfill_budget_min_night", 300) or 300)
    evening_dl: datetime | None = None
    night_dl: dict[str, datetime] = {}
    print(f"[tiers] 预算：18:00 组 {evening_min:g} 分（各档共享）· "
          f"夜间档 每档 {night_min:g} 分")
    # 墙钟硬截止（2026-12-09）：预算原来是相对时间（now + N 分），帖量暴涨时
    # 19:00 开跑能一路顶到 21:00，跟 20:30 晚报的 comment_premium 抢同一账号。
    # 这里再叠一个绝对时刻，两者取早——预算只是上限，不是允许它跑到那儿。
    # 同时：有墙钟 = 晚报批，full/full2 也归 18:00 组（它们只是浅采 top 帖，
    # 不能按夜间档拿 300 分钟，否则永远撞不到截止）。
    wall_dt: datetime | None = None
    if wall_deadline:
        try:
            hh, mm = wall_deadline.split(":")
            _now = datetime.now()
            wall_dt = _now.replace(hour=int(hh), minute=int(mm),
                                   second=0, microsecond=0)
            # 跨零点：23:40 算「00:20」指的是次日，不是 16 小时前
            if wall_dt < _now - timedelta(hours=12):
                wall_dt += timedelta(days=1)
            if wall_dt <= _now:
                print(f"[tiers] 墙钟截止 {wall_deadline} 已过，本次不启动采集")
                wall_dt = _now - timedelta(minutes=1)
            else:
                print(f"[tiers] 墙钟截止 {wall_deadline}（全档共享）")
        except ValueError:
            print(f"[tiers] --deadline 格式应为 HH:MM，收到 {wall_deadline!r}，忽略")
    stats: dict[str, dict] = {}
    for tier in want:
        rows = sel.get(tier) or []
        if not rows:
            continue
        cap = rows[0]["_cap"]
        sub = bool((cfg.get(tier) or {}).get("sub_comments", False))
        night_group = (tier in NIGHT_TIERS) and wall_dt is None
        if night_group:
            if tier not in night_dl:
                night_dl[tier] = datetime.now() + timedelta(minutes=night_min)
        elif evening_dl is None:
            evening_dl = datetime.now() + timedelta(minutes=evening_min)
            if wall_dt is not None and wall_dt < evening_dl:
                evening_dl = wall_dt
        # 全量档按平台拆开跑（crawl_by_ids 一次只服务一个平台）
        for pf in sorted({r["platform"] for r in rows}):
            sub_rows = [r for r in rows if r["platform"] == pf]
            # 入参形态统一由 detail_id_form 分叉（2026-12-14 接 B站/知乎/快手后，
            # 只认 URL 的平台从 xhs 扩到 xhs/bili/ks/zhihu；贴吧反过来只认裸 note_id）。
            pairs = [(r, detail_id_form(pf, r["id"], r.get("url"))) for r in sub_rows]
            kept_rows = [r for r, form in pairs if form]
            n_nourl = len(pairs) - len(kept_rows)
            if n_nourl:
                print(f"[tiers] {tier} · {pf} 有 {n_nourl} 帖缺 URL（该平台 detail 只认 URL），跳过")
                write_log(conn, day, [r for r, form in pairs if not form], tier, "no_url")
            sub_rows = kept_rows
            ids = [form for _, form in pairs if form]
            if not ids:
                continue
            dl = night_dl[tier] if night_group else evening_dl
            left = (dl - datetime.now()).total_seconds() / 60.0
            if left < 2:        # 剩不到 2 分钟起不了一个片，直接记预算耗尽
                print(f"[tiers] {tier} · {pf} 本组预算已用尽（剩 {left:.1f} 分），跳过")
                write_log(conn, day, sub_rows, tier, "budget")
                stats.setdefault(tier, {})[pf] = {
                    "posts": len(ids), "new_comments": 0, "stop_reason": "budget"}
                continue
            st: dict = {}
            print(f"[tiers] {tier} · {pf} · {len(ids)} 帖 · 单帖≤{cap} · "
                  f"楼中楼{'开' if sub else '关'} · 本组余 {left:.0f} 分")
            crawl_by_ids(pf, ids, max_comments=cap, stats_out=st,
                         budget_min=left, sub_comments=sub)
            # 入库必须紧跟采集（坑：crawl_by_ids 只落 jsonl，ingest 在调用方）。
            # 漏了这步 → 日志显示"抓完了"、库里一条没多，对账表还会按入库前的旧数写。
            try:
                new_posts, new_cm = ingest_platform(conn, pf)
                print(f"[tiers] {tier} · {pf} 入库：新增帖 {new_posts} / 新增评论 {new_cm}")
            except Exception as e:      # 入库失败不影响采集结论，但要留痕
                print(f"[tiers] {tier} · {pf} 入库失败：{e}")
            stop = "breaker" if st.get("breaker_tripped") else (
                "budget" if st.get("budget_hit") else (
                    # crawl_by_ids 在平台冷却中会提前 return（不改 stats）→ 别记成 done
                    "skipped_cooldown" if "ids" not in st else "done"))
            write_log(conn, day, sub_rows, tier, stop)
            stats.setdefault(tier, {})[pf] = {
                "posts": len(ids), "new_comments": st.get("new_comments", 0),
                "stop_reason": stop}
        log_run(conn, "comment_tiers", f"day={day} tier={tier} stats={stats.get(tier)}")
    return stats


# ---------------------------------------------------------------- CLI

def main() -> int:
    ap = argparse.ArgumentParser(description="评论分层采集（full/deep/base）")
    ap.add_argument("--date", help="按帖子发布日分层，默认昨天")
    ap.add_argument("--plan", action="store_true", help="只出计划，不抓")
    ap.add_argument("--run", action="store_true", help="执行采集")
    ap.add_argument("--tiers", help="限定档位，逗号分隔：full,deep,base,rand")
    ap.add_argument("--platforms", help="限定平台，逗号分隔：dy,wb,xhs")
    ap.add_argument("--budget-min", type=float, help="本档预算（分钟），到点放弃剩余")
    ap.add_argument("--caps", help="按档覆盖单帖上限，如 full=100,full2=60,deep=30,base=10")
    ap.add_argument("--ignore-hours", action="store_true",
                    help="忽略 only_hours 夜间闸（晚报批浅采 top 帖时用）")
    ap.add_argument("--deadline", help="墙钟硬截止 HH:MM，到点不再起新片（与预算取早）")
    a = ap.parse_args()
    day = a.date or (_date.today() - timedelta(days=1)).isoformat()
    pfs = [x.strip() for x in a.platforms.split(",")] if a.platforms else None
    tiers = [x.strip() for x in a.tiers.split(",")] if a.tiers else None
    caps: dict[str, int] = {}
    if a.caps:
        for kv in a.caps.split(","):
            k, _, v = kv.partition("=")
            if not v.strip():
                print(f"[tiers] --caps 项 {kv!r} 缺值，忽略")
                continue
            caps[k.strip()] = int(v)
    conn = get_conn()
    sel = select_tiers(conn, day, pfs, caps=caps or None)
    if tiers:
        # 干跑也要跟执行同口径（full 展开成 full+full2），否则表里永远显示全部档，
        # 看不出「今晚实际会抓哪几档」。
        sel = {t: v for t, v in sel.items() if t in expand_tiers(tiers)}
    print_plan(day, sel, estimate(sel), evening_all=bool(a.deadline or a.ignore_hours))
    if a.run:
        run(conn, day, tiers=tiers, platforms=pfs, budget_min=a.budget_min,
            caps=caps or None, ignore_hours=a.ignore_hours,
            wall_deadline=a.deadline)
    elif not a.plan:
        print("\n（只出计划未采集；加 --run 执行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
