# -*- coding: utf-8 -*-
"""事件全生命周期 → 专项报告 的自动打通桥。

做什么
------
日报的事件全生命周期台账（events 表）里有稳定 eid、成员帖、逐日快照、风险分级。
专项报告（event-profile/）此前靠人工配 --must/--any/--core 关键词重捞帖子，既费手工、
又容易和台账成员对不上。本桥把两件事接起来：

  1. 每天按「重大事件门槛」从台账里挑出值得深挖的负面/高风险事件；
  2. 调 event_profile_v4.py --eid <id>，用台账成员帖（event_posts）直接出四轨专项报告；
  3. 记账到 data/event_bridge.json（eid → 报告路径 / 生成时帖数 / 判定），保证幂等：
     帖数没明显增长就跳过，涨够了才重跑，报告卡片自动登记到 event-profile/events.json；
  4. 重建四轨页面，让报告可直接翻阅。

门槛（全部来自台账已算好的字段，可解释、可调）
---------------------------------------------
- 非综述类（digest=0），近 LOOKBACK 天仍 active/cooling；
- 满足任一：风险=高；或 负面 ∧ 累计帖数 ≥ NEG_POSTS；或 热度峰值 ≥ HEAT_PEAK；
- 专项报告已有但该事件成员帖比生成时增长 ≥ GROWTH 才重跑（新帖会带来新判定）。

用法
----
    python pipeline/event_bridge.py --day 2026-12-13          # 按当天台账跑（默认昨天）
    python pipeline/event_bridge.py --day 2026-12-13 --dry    # 只看会提升哪些，不落盘
    python pipeline/event_bridge.py --eid 762                 # 指定单个事件强制出报告
    python pipeline/event_bridge.py --day 2026-12-13 --force  # 忽略幂等，全部重跑
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))

import event_hot as hot  # noqa: E402  热点判定的唯一真源（pipeline/event_hot.py）

PROFILE_DIR = ROOT / "event-profile"
ENGINE = PROFILE_DIR / "event_profile_v4.py"
BUILD_TRACKS = PROFILE_DIR / "build_tracks.py"
BUILD_LC = PROFILE_DIR / "build_lifecycle.py"
# 2026-12-14：画像页（event-explorer.html）此前既不重建也不拷贝，
# 改了模板不会生效、新事件也不会出现在它的标签栏里。
BUILD_VIEW = PROFILE_DIR / "build_view.py"
REG = PROFILE_DIR / "events.json"
STATE = ROOT / "data" / "event_bridge.json"

LOOKBACK = 10        # 近 N 天有动静才算「还值得跟」
NEG_POSTS = 40       # 负面事件累计帖数门槛
HEAT_PEAK = 50000    # 单日热度峰值门槛（高热突发，即使中性也深挖）
GROWTH = 0.20        # 成员帖比上次生成增长 ≥20% 才重跑
MAX_PER_DAY = 4      # 每天最多新提升几个，防止一次刷屏式出报告

NEG_WORDS = ("负面", "偏负", "不满", "质疑", "担忧", "争议", "维权", "吐槽", "愤怒", "焦虑")
POS_WORDS = ("正面", "积极", "自豪", "温馨", "喜爱", "祝贺", "振奋")
# 太原属地证据：区县名 + 太原地标，专项报告只给本地事件（这是太原舆情系统）
LOCAL_WORDS = ("太原", "小店区", "迎泽区", "杏花岭区", "尖草坪区", "万柏林区", "晋源区",
               "清徐", "阳曲", "娄烦", "古交", "柳巷", "晋阳街", "长风", "亲贤", "红灯笼")


def _is_negative(sentiment: str, risk: str) -> bool:
    return any(w in (sentiment or "") for w in NEG_WORDS) or (risk or "").strip() == "高"


def _is_local(name: str, place: str, name_latest: str = "") -> bool:
    """是不是太原地名事件。

    2026-12-17 修：原来只传 `name_latest or name`，一个字段判生死。
    name_latest 是「某一天的口水话标题」，常把地名泛化成省域：
      e244 name=太原大风蓝色预警 / name_latest=山西7市大风蓝色预警
      e343 name=太原煤元素创意蛋糕走红 / name_latest=山西蜂窝煤蛋糕走红
      e633 name=甲亢哥太原话互动热梗 / name_latest=甲亢哥山西行及方言学习
    三条全被误拦（`name` 明明写着太原）。现在 name 与 name_latest **两个都看**，
    命中任一即算太原——名与最新名都指向同一件事，任一处有本地证据就够了。
    """
    blob = f"{name or ''} {name_latest or ''} {place or ''}"
    return any(w in blob for w in LOCAL_WORDS)


def _load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}
    return {}


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def candidates(conn, day: str, *, force: bool = False, specific: int = 0) -> list[dict]:
    """挑出今天该出/该更新专项报告的生命周期事件。

    2026-12-16：specific（--eid）改为**优先于窗口与状态过滤**。
    原来 SQL 先按 last_day>=近N天 和 status IN (active,cooling) 筛，之后才判
    specific 是否匹配，于是 python event_bridge.py --eid 156 会静默返回
    「无可提升的事件」并退出 0——手工重出任何稍早的事件都拿不到报告。
    手工产线本就不该受自动产线的窗口与额度约束。
    """
    day = day[:10]
    since = (date.fromisoformat(day) - timedelta(days=LOOKBACK)).isoformat()
    _cols = ("id, name, name_latest, sentiment, risk, summary, posts_total, heat_peak, "
             "heat_total, first_day, last_day, status, digest, keywords, place, owner")
    if specific:
        # 指定事件：只要求它存在且属地不是外地，不看新鲜度、不看状态
        rows = conn.execute(
            f"""SELECT {_cols} FROM events
                 WHERE id = ? AND COALESCE(scope,-1) <> 0""", (specific,)).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT {_cols} FROM events
                 WHERE COALESCE(digest,0)=0 AND last_day>=? AND status IN ('active','cooling')
                  AND COALESCE(scope,-1) <> 0
                 ORDER BY heat_peak DESC, posts_total DESC""", (since,)).fetchall()
    state = _load_state()
    out: list[dict] = []
    for r in rows:
        eid = int(r["id"])
        if specific and eid != specific:
            continue
        if not specific and not _is_local(r["name"], r["place"], r["name_latest"]):
            continue                      # 只给太原属地事件做专项报告
        neg = _is_negative(r["sentiment"], r["risk"])
        heat_total = int(r["heat_total"] or 0)
        lv = hot.level(r["posts_total"], heat_total, r["risk"])
        major = hot.should_report(r["posts_total"], heat_total, r["risk"])
        if not major and not specific:
            continue
        prev = state.get(str(eid))
        if prev and not force and not specific:
            growth = (int(r["posts_total"] or 0) - int(prev.get("posts_at_gen") or 0)) \
                / max(int(prev.get("posts_at_gen") or 1), 1)
            if growth < GROWTH:
                continue
        if lv == hot.MUST:
            _why = "高风险·低热度"
        elif lv == hot.HOT:
            _why = hot.reason(r["posts_total"], heat_total)
        else:
            _why = hot.reason(r["posts_total"], heat_total)
        out.append({
            "eid": eid,
            "name": r["name"] or r["name_latest"],
            "posts": int(r["posts_total"] or 0),
            "heat_peak": int(r["heat_peak"] or 0),
            "heat_total": heat_total,
            "level": lv,
            "risk": r["risk"], "sentiment": r["sentiment"],
            "first_day": r["first_day"], "last_day": r["last_day"],
            "reason": _why,
            "refresh": bool(prev),
        })
    if not specific and not force:
        out = out[:MAX_PER_DAY]
    return out


def promote_one(eid: int) -> tuple[bool, str, dict | None]:
    """调 v4 --eid 出一份专项报告。返回 (是否成功, 报告 tag, 事件卡)。"""
    proc = subprocess.run([sys.executable, str(ENGINE), "--eid", str(eid)],
                          cwd=str(PROFILE_DIR), capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    ok = proc.returncode == 0
    if not ok:
        print(f"[bridge] 事件 {eid} v4 失败: {(proc.stderr or proc.stdout)[-400:]}")
        return False, "", None
    tag = f"e{eid}"
    card = None
    if REG.exists():
        try:
            card = json.loads(REG.read_text(encoding="utf-8")).get(tag)
        except (ValueError, OSError):
            pass
    return True, tag, card


def rebuild_pages() -> bool:
    """重建四轨页 + 生命周期页；任一失败不阻断（报告 JSON/MD 已落盘）。

    2026-12-16：出页前先刷 data/report_meta.json（热点分层清单）。
    页面按它决定主区/副区/折叠，必须先于 build_* 生成，否则读到的是上一轮的分层。
    """
    ok = True
    try:
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "build_report_meta.py")],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if r.returncode != 0:
            # 分层失败不阻断出页：页面会退回「全部显示」，比整页不出好
            print(f"[bridge] 分层清单刷新失败: {(r.stderr or '')[-300:]}")
    except OSError as exc:
        print(f"[bridge] 分层清单刷新异常: {exc}")
    for script in (BUILD_TRACKS, BUILD_LC, BUILD_VIEW):
        try:
            r = subprocess.run([sys.executable, str(script)], cwd=str(PROFILE_DIR),
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            if r.returncode != 0:
                ok = False
                print(f"[bridge] 页面重建失败 {script.name}: {(r.stderr or '')[-300:]}")
        except OSError as exc:
            ok = False
            print(f"[bridge] 页面重建异常 {script.name}: {exc}")
    # 同步到 8787 控制台静态目录：gov_server 若尚未重启（_static_file 仍只映射 web/），
    # 副本保证日报里的「专项报告」链接点开就能看到；重启后服务端直接映射源目录，副本无害。
    try:
        import shutil
        web_dir = ROOT / "web" / "event-profile"
        web_dir.mkdir(parents=True, exist_ok=True)
        for src in (PROFILE_DIR / "event-tracks.html", PROFILE_DIR / "event-lifecycle.html",
                    PROFILE_DIR / "event-explorer.html"):
            if src.exists():
                shutil.copyfile(src, web_dir / src.name)
    except OSError as exc:  # noqa: BLE001
        print(f"[bridge] 专报页副本同步失败（不影响主产物）: {exc}")
    return ok


def run(conn, day: str, *, dry: bool = False, force: bool = False,
        specific: int = 0, no_pages: bool = False) -> int:
    picks = candidates(conn, day, force=force, specific=specific)
    if not picks:
        print(f"[bridge] {day} 无可提升的事件（口径见 pipeline/event_hot.py："
              f"热点=帖≥{hot.POSTS_BAR} 或 帖≥{hot.HEAT_MIN_POSTS}且热≥{hot.HEAT_BAR}；"
              f"另有高风险必出）")
        return 0
    print(f"[bridge] {day} 拟{'刷新' if any(p['refresh'] for p in picks) else '提升'} "
          f"{len(picks)} 个事件为专项报告：")
    for p in picks:
        _lv = {"hot": "热点", "must": "必出", "cold": "冷点"}.get(p.get("level"), "")
        print(f"  #{p['eid']} {p['name'][:24]:26} {p['posts']:>4}帖 "
              f"热{p.get('heat_total', 0):>7} [{_lv}|{p['reason']}]"
              f"{' 刷新' if p['refresh'] else ''}")
    if dry:
        print("[bridge] --dry，未落盘")
        return 0

    state = _load_state()
    done = 0
    for p in picks:
        ok, tag, card = promote_one(p["eid"])
        if not ok:
            continue
        state[str(p["eid"])] = {
            "eid": p["eid"], "name": p["name"], "tag": tag,
            "report_json": f"event-profile/reports/{tag}-v4.json",
            "report_md": f"event-profile/reports/{tag}-v4.md",
            "posts_at_gen": p["posts"],
            "verdicts": (card or {}).get("verdicts") or [],
            "source": "lifecycle",
            "day": day,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        done += 1
        print(f"[bridge] [OK] #{p['eid']} -> event-profile/reports/{tag}-v4.md")
    if done and not no_pages:
        rebuild_pages()
    if done:
        _save_state(state)
    print(f"[bridge] 完成：{done} 份专项报告")
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default="", help="台账视角日期，默认昨天")
    ap.add_argument("--eid", type=int, default=0, help="指定单个事件强制出报告")
    ap.add_argument("--dry", action="store_true", help="只打印拟提升清单")
    ap.add_argument("--force", action="store_true", help="忽略幂等，门槛内全部重跑")
    ap.add_argument("--no-pages", action="store_true", help="不重建四轨页面")
    a = ap.parse_args()
    day = a.day or (date.today() - timedelta(days=1)).isoformat()
    from db import get_conn
    conn = get_conn()
    conn.row_factory = __import__("sqlite3").Row
    rc = run(conn, day, dry=a.dry, force=a.force, specific=a.eid, no_pages=a.no_pages)
    conn.close()
    return 0 if rc >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
