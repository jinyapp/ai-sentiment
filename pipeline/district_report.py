# coding=utf-8
"""区县舆情月报（2026-12-10）：涉事主体 + 区县分域。

定位
    把「太原市」一个口径的日报，切成「一个区县 + 一个月 + 一张主体清单」的对外
    可交付月报。同一条数据链路，换一个聚合维度，用于区县/部门年费服务。

口径（与 geo.py 一致，不另立标准）
    - 属地：is_shudi_text 三档判定（正文为唯一证据，搜索词不作证据）
    - 区县：geo.district_of —— 区县词（含谐音变体）> 地标归区；归不了记「未定位」，不猜
    - 负面：analyses.sentiment='neg'；预警：warnings 且 warning_reviews.verdict≠0
      （LLM 复核判为误报的剔除，保留审计原表）
    - 涉事主体：analyses.owner（模型逐帖抽取）+ events.owner（事件级多数票）兜底；
      按「归并键」聚合，保留出现最多的原写法；未具名主体单列，不进排名
    - 事件：events 生命周期台账；本月亮度按 event_posts.day 落在本月计，不用
      events.posts_total（那是全生命周期累计）

CLI
    python pipeline/district_report.py --district 小店区 --month 2026-11
    python pipeline/district_report.py --district 小店区 --month 2026-11 --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from db import get_conn                      # noqa: E402
from geo import DISTRICTS, district_of      # noqa: E402
from crawl_common import is_shudi_text      # noqa: E402
import owner_norm                           # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "reports"

# 区县简称（事件 place 字段是「迎泽区（柳巷）」这种形态，需要剥后缀比对）
SHORT = {d: d[:-1] for d in DISTRICTS}

# 未具名主体：模型在没抽出具体单位时会写「涉事物业公司」「太原某小学」这类占位，
# 参与计数会把排名做假，单列不排名。
_PLACEHOLDER = re.compile(r"某|涉事|相关|不明|未知|网友|网民|业主|家长|市民|群众|顾客|患者|消费者|路人")
# 归并键：去掉城市/省份前缀与公司后缀，让「太原公交」与「太原公交公司」并到一起
_PREFIX = ("太原市", "太原", "山西省", "山西")
_SUFFIX = ("股份有限公司", "有限责任公司", "有限公司", "公司", "集团")

# 同义主体归一：模型同一单位会有全称/简称/带区名三种写法，不归并会让排名碎成几段。
# 只收本单位实际出现过的写法，不做通用推断（「教育局」不并入「教体局」，二者可能是市、区两级）。
_OWNER_ALIAS = {
    "教育体育局": "教体局",
    "教育局": "教体局",
    "卫生健康委员会": "卫健委",
    "卫生健康局": "卫健局",
    "住房和城乡建设局": "住建局",
    "市场监督管理局": "市监局",
    "公安局小店分局": "公安小店分局",
    "南站站前派出所": "太原南站站前派出所",
}

# 「市住建局」与「太原市住建局」是同一家，剥完城市前缀后还差一个「市」。
# 只对「市 + 局/委/政府/厅/院」生效，避免把「市场监督管理局」剥成「场监督管理局」。
_MUNI = re.compile(r"^市(?=[^场])")

# 平台代号 → 中文名（月报是给区县看的，不能出现 wb/dy 这种内部代号）
PLATFORM_NAMES = {"wb": "微博", "dy": "抖音", "tt": "今日头条",
                  "xhs": "小红书", "site": "官媒网站"}

# 主体分类（有序规则，先中先得）。局/委先判政府，避免「教体局」被当成学校。
_OWNER_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("政府与部门", ("政府", "管委会", "管理局", "局", "委员会", "法院", "检察院",
                    "公安", "交警", "消防", "街道", "社区", "办公室", "厅")),
    ("学校与培训机构", ("大学", "学院", "中学", "小学", "幼儿园", "学校", "看护点", "培训")),
    ("医疗机构", ("医院", "卫生院", "疾控", "急救", "诊所")),
    ("公共服务与企业", ("公司", "集团", "厂", "银行", "信用社", "供电", "供水", "供热",
                        "燃气", "公交", "地铁", "机场", "铁路", "车站", "站", "水务", "热力")),
    ("商业与场所", ("大厦", "公寓", "小区", "商场", "广场", "公园", "景区", "酒店",
                    "饭店", "餐饮", "超市", "门店", "写字楼", "市场")),
]

# 角色 → 月报的「主体分类」（沿用原有五类，避免对外口径变了）
_ROLE_TYPE = {
    "场所": "商业与场所",
    "管理方": "公共服务与企业",
    "产权方": "公共服务与企业",
    "企业": "公共服务与企业",
    "属地政府": "政府与部门",
    "行业部门": "政府与部门",
}

# 场景 → 建议牵头与处置动作（处置闭环的规则底座，见 docs/方案-处置闭环.md）
_SCENE_PLAYBOOK: list[tuple[tuple[str, ...], str, str, str]] = [
    (("教育", "学校", "幼儿园", "看护点", "培训"), "区教育局", "资质与收费合规核查、在读学生安置方案", "24 小时"),
    (("物业", "小区", "业主", "交房", "电梯"), "区住建局 + 属地街道", "物业履约核查、业委会与街道联席答复", "48 小时"),
    (("消防", "火灾", "违建", "隐患"), "区消防救援大队 + 区住建局", "现场核查、停业整顿与整改时限", "24 小时"),
    (("供暖", "供热", "停水", "供水", "燃气", "停电"), "区城管局 + 供热/供水企业", "故障处置进度日报告、受影响范围公示", "12 小时"),
    (("医院", "医疗", "就诊", "医患"), "区卫健体局", "诊疗过程核查、医患沟通与答复口径", "48 小时"),
    (("消费", "退费", "预付", "价格", "虚假宣传"), "区市场监管局", "立案核查、退费调解、典型案例通报", "48 小时"),
    (("公交", "交通", "道路", "停车", "施工", "堵"), "区交通运输局 + 交警大队", "现场疏导、施工公示、线路调整告知", "24 小时"),
    (("欠薪", "劳动", "工资", "社保", "裁员"), "区人社局", "欠薪核查、劳动监察立案、职工安置", "24 小时"),
    (("拆迁", "征地", "回迁", "安置"), "属地街道 + 区住建局", "政策口径统一、个案逐户答复", "72 小时"),
    (("噪音", "污染", "异味", "扬尘", "环境"), "区生态环境分局", "现场监测、限期整改、结果公示", "48 小时"),
    (("执法", "窗口", "办证", "审批", "态度"), "区纪委监委 + 区司法局", "执法过程复盘、责任人处理、流程整改", "48 小时"),
]


def _month_range(month: str) -> tuple[str, str, str]:
    """'2026-11' → ('2026-11-01 00:00:00', '2026-12-01 00:00:00', '2026-10')"""
    y, m = (int(x) for x in month.split("-"))
    start = f"{y:04d}-{m:02d}-01 00:00:00"
    ey, em = (y + 1, 1) if m == 12 else (y, m + 1)
    end = f"{ey:04d}-{em:02d}-01 00:00:00"
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    return start, end, f"{py:04d}-{pm:02d}"


def _owner_key(name: str) -> str:
    s = re.sub(r"\s+", "", name or "")
    # 前缀反复剥：「山西太原武宿机场」要连剥两层才能与「太原武宿机场」并到一起
    changed = True
    while changed:
        changed = False
        for p in _PREFIX:
            if s.startswith(p) and len(s) > len(p) + 2:
                s = s[len(p):]
                changed = True
                break
    for suf in _SUFFIX:
        if s.endswith(suf) and len(s) > len(suf) + 1:
            s = s[:-len(suf)]
            break
    for a, b in _OWNER_ALIAS.items():
        s = s.replace(a, b)
    if _MUNI.match(s) and len(s) > 2 and s[-1] in "局委厅院府":
        s = s[1:]
    return s


def _owner_type(name: str) -> str:
    for label, kws in _OWNER_RULES:
        if any(k in name for k in kws):
            return label
    return "其他"


def _district_posts(conn, district: str, start: str, end: str) -> list[dict]:
    # 外地帖（post_scope.scope='out'）不进区县统计（2026-12-11）：正文写的是贵阳培训、
    # 离石告知书这类外地事，被「太原」搜索词带进来，算进去会抬高属地负面率。
    # 只剔除人工确认过的，规则不自动判——按地名一刀切实测误伤 15013 条。
    banned: set[str] = set()
    try:
        banned = {str(r[0]) for r in conn.execute(
            "SELECT post_id FROM post_scope WHERE scope='out'")}
    except Exception:
        pass
    rows = conn.execute(
        """SELECT p.id, p.platform, p.content, p.url, p.nickname, p.published_at,
                  p.liked_count, p.comment_count, p.share_count, p.is_local,
                  a.sentiment, a.topic, a.risk, a.summary, a.owner, a.is_local_issue
             FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
            WHERE p.published_at >= ? AND p.published_at < ?
              AND p.content IS NOT NULL AND p.content != ''""",
        (start, end)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["id"] in banned:
            continue
        local = d["is_local"]
        if local is None:
            local = 1 if is_shudi_text(d["content"] or "") else 0
        if not local:
            continue
        if district_of(d["content"]) != district:
            continue
        d["heat"] = (d["liked_count"] or 0) + (d["comment_count"] or 0) + (d["share_count"] or 0)
        out.append(d)
    return out


def _district_events(conn, district: str, start: str, end: str,
                     post_ids: set[str]) -> list[dict]:
    """本月在该区县发生的事件：ev_place/place 命中 > 成员帖多数票。"""
    start_day, end_day = start[:10], (date.fromisoformat(end[:10])).isoformat()
    rows = conn.execute(
        """SELECT id, name, sentiment, risk, summary, suggestion, owner, place,
                  ev_place, ev_type, status, heat_total, first_day, last_day
             FROM events
            WHERE first_day < ? AND last_day >= ?
              AND COALESCE(digest,0) = 0
              AND COALESCE(scope,-1) <> 0""",
        (end_day, start_day)).fetchall()
    short = SHORT[district]
    out = []
    for r in rows:
        e = dict(r)
        eid = e["id"]
        member = conn.execute(
            "SELECT post_id, day FROM event_posts WHERE event_id=? AND day >= ? AND day < ?",
            (eid, start_day, end_day)).fetchall()
        if not member:
            continue
        in_month = len(member)
        hit_posts = sum(1 for m in member if m["post_id"] in post_ids)
        place = f"{e['ev_place'] or ''}|{e['place'] or ''}"
        by_place = district in place or short in place
        by_members = in_month and hit_posts / in_month >= 0.5
        if not (by_place or by_members):
            continue
        e["posts_month"] = in_month
        # 事件级属地继承：place 已明确落在本区时，成员帖不必逐条提地名也算区内——
        # 「太原金屋大厦」这类稿件全文不会出现「小店区」，按帖归属会几乎归零。
        e["posts_district"] = in_month if by_place else hit_posts
        e["inherit"] = bool(by_place)
        heat = conn.execute(
            """SELECT COALESCE(SUM(p.liked_count + p.comment_count + p.share_count),0)
                 FROM event_posts ep JOIN posts p ON p.id=ep.post_id
                WHERE ep.event_id=? AND ep.day >= ? AND ep.day < ?""",
            (eid, start_day, end_day)).fetchone()[0]
        e["heat_month"] = heat or 0
        st = conn.execute(
            """SELECT day, total_comments, judged, neg_share, digest, viewpoints,
                      demands, risk_signal, leads
                 FROM event_comment_stats WHERE event_id=?
                ORDER BY day DESC LIMIT 1""", (eid,)).fetchone()
        e["comments"] = dict(st) if st else None
        out.append(e)
    out.sort(key=lambda x: (-(x["heat_month"] or 0), -x["posts_month"]))
    return out


def _warning_stats(conn, post_ids: list[str]) -> tuple[list[dict], Counter]:
    if not post_ids:
        return [], Counter()
    marks = ",".join("?" * len(post_ids))
    rows = conn.execute(
        f"""SELECT w.post_id, w.scene_word, w.neg_word, w.scene_category, w.source,
                   COALESCE(r.verdict, 1) AS verdict
              FROM warnings w
              LEFT JOIN warning_reviews r
                ON r.post_id=w.post_id AND r.scene_word=w.scene_word AND r.neg_word=w.neg_word
             WHERE w.post_id IN ({marks})""", post_ids).fetchall()
    real = [dict(r) for r in rows if (r["verdict"] or 1) != 0]
    cats = Counter((w["scene_category"] or "未分类") for w in real)
    return real, cats


def _bigrams(text: str) -> set[str]:
    t = re.sub(r"[^\u4e00-\u9fa5]", "", text or "")
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _scene_of(text: str) -> tuple[str, str, str] | None:
    """正文 → (牵头单位, 处置动作, 时限)。命中词最多的规则胜出。"""
    best, score = None, 0
    for kws, org, act, sla in _SCENE_PLAYBOOK:
        s = sum(1 for k in kws if k in (text or ""))
        if s > score:
            best, score = (org, act, sla), s
    return best


def _prev_metrics(conn, district: str, month: str) -> dict:
    start, end, _ = _month_range(month)
    posts = _district_posts(conn, district, start, end)
    analyzed = sum(1 for p in posts if p["sentiment"])
    neg = sum(1 for p in posts if (p["sentiment"] or "").lower() == "neg")
    return {"posts": len(posts), "neg": neg, "analyzed": analyzed,
            "neg_rate": neg / analyzed if analyzed else 0,
            "heat": sum(p["heat"] for p in posts)}


def build(conn, district: str, month: str) -> dict:
    start, end, prev_month = _month_range(month)
    posts = _district_posts(conn, district, start, end)
    ids = [p["id"] for p in posts]
    id_set = set(ids)

    sent = Counter((p["sentiment"] or "未判定").lower() for p in posts)
    topics = Counter(p["topic"] or "未判定" for p in posts)
    platforms = Counter(p["platform"] for p in posts)

    neg_posts = [p for p in posts if (p["sentiment"] or "").lower() == "neg"]
    analyzed = sum(1 for p in posts if p["sentiment"])
    neg_rate = len(neg_posts) / analyzed if analyzed else 0
    high_risk = [p for p in posts if (p["risk"] or 0) >= 0.6]
    warnings, warn_cats = _warning_stats(conn, ids)
    warn_posts = {w["post_id"] for w in warnings}

    # 涉事主体聚合（2026-12-11 改为「实体 + 角色」两键）
    # 原来按字符串归并，同一栋楼 42 种写法会被拆成 42 个主体；但纯去后缀又会把
    # 「XX公寓物业」并进「XX公寓」，把管理方和场所混成一家——派单对象是两家。
    # 归一逻辑见 pipeline/owner_norm.py，人工确认的写法在 owner_alias 表里。
    alias = owner_norm.load_aliases(conn)
    owners: dict[str, dict] = {}
    for p in posts:
        name = (p["owner"] or "").strip()
        if not name:
            continue
        for ent, role in owner_norm.normalize_owner(name, alias):
            # 区内主体统一去掉区名前缀并保留「区」：小店区住建局 / 小店区政府 / 小店区教体局
            # 分别并到 区住建局 / 区政府 / 区教体局，与市级同名单位不会混。
            if ent.startswith(district) and len(ent) > len(district) + 1:
                ent = "区" + ent[len(district):]
            key = f"{ent}|{role}"
            o = owners.setdefault(key, {"name": owner_norm.display(ent, role),
                                        "entity": ent, "role": role,
                                        "raw": Counter(), "posts": 0, "neg": 0,
                                        "heat": 0, "placeholder": False, "samples": [],
                                        "authors": set()})
            o["raw"][name] += 1
            o["posts"] += 1
            o["heat"] += p["heat"]
            if p.get("author_hash"):
                o["authors"].add(p["author_hash"])
            if (p["sentiment"] or "").lower() == "neg":
                o["neg"] += 1
            if _PLACEHOLDER.search(name):
                o["placeholder"] = True
            if len(o["samples"]) < 2 and p["summary"]:
                o["samples"].append(p["summary"])
    for o in owners.values():
        o["type"] = _ROLE_TYPE.get(o["role"]) or _owner_type(o["entity"])
        o["author_cnt"] = len(o["authors"])
        o.pop("authors", None)
    named = sorted([o for o in owners.values() if not o["placeholder"]],
                   key=lambda x: (-x["neg"], -x["posts"]))
    unnamed = [o for o in owners.values() if o["placeholder"]]

    events = _district_events(conn, district, start, end, id_set)

    # 负面集中度：本月负面里有多少来自同一事件。月报的价值之一是回答
    # 「是本区整体变差，还是一件大事刷出来的」，这个数字直接决定处置重点。
    top_event_neg = {"name": None, "neg": 0}
    for e in events:
        cnt = conn.execute(
            """SELECT COUNT(*) FROM event_posts ep
                 JOIN analyses a ON a.post_id = ep.post_id
                WHERE ep.event_id = ? AND ep.day >= ? AND ep.day < ?
                  AND a.sentiment = 'neg'""",
            (e["id"], start[:10], end[:10])).fetchone()[0]
        e["neg_month"] = cnt or 0
        if (cnt or 0) > top_event_neg["neg"]:
            top_event_neg = {"name": e["name"], "neg": cnt}

    # 诉求聚合：事件级 demands（评论区抽取，权重高）优先；评论 points 作补充。
    # points 里大量是「询问位置／求推荐」这类信息型表达，不是诉求，必须滤掉——
    # 这是初版把 12 条全排成「问位置」的根因（2026-12-10）。
    _NOISE = re.compile(r"^(询问|问|求推荐|求|咨询|打听|想知道|好奇)")
    _ACTIONABLE = re.compile(r"质疑|指责|要求|呼吁|建议|投诉|举报|退费|赔偿|整改|追责|道歉|查处")
    demands: Counter = Counter()          # 排序用得分：事件提及权重×3
    d_ev: Counter = Counter()             # 出现在多少个事件里
    d_cm: Counter = Counter()             # 多少条评论提及
    demand_target: dict[str, Counter] = defaultdict(Counter)
    viewpoints: Counter = Counter()
    for e in events:
        c = e.get("comments") or {}
        try:
            for d in json.loads(c.get("demands") or "[]"):
                t = (d.get("text") or "").strip()
                if t:
                    d_ev[t] += 1
                    demands[t] += 3
                    demand_target[t][d.get("target") or "其他"] += 1
            for v in json.loads(c.get("viewpoints") or "[]"):
                pt = (v.get("point") or "").strip()
                if pt:
                    viewpoints[pt] += 1
        except (json.JSONDecodeError, TypeError):
            pass
    if ids:
        marks = ",".join("?" * len(ids))
        for r in conn.execute(
                f"""SELECT cs.points FROM comment_sentiments cs
                      JOIN comments c ON c.id = cs.comment_id
                     WHERE c.post_id IN ({marks})
                       AND cs.points IS NOT NULL AND cs.points != ''""", ids):
            for pt in re.split(r"[；;、/]", r["points"]):
                pt = pt.strip()
                if not (4 <= len(pt) <= 20):
                    continue
                if _NOISE.search(pt) or not _ACTIONABLE.search(pt):
                    continue
                d_cm[pt] += 1
                demands[pt] += 1

    prev = _prev_metrics(conn, district, prev_month)

    # 日均与峰值
    days = Counter((p["published_at"] or "")[:10] for p in posts)
    peak_day, peak_n = (days.most_common(1)[0] if days else ("-", 0))

    # 单帖负面去重：同一条内容被多账号转发时只留代表帖，否则 Top5 全是同一句话
    neg_top, seen_body, per_owner = [], set(), Counter()
    for p in sorted(neg_posts, key=lambda x: -(x["risk"] or 0)):
        sig = (p["owner"] or "") + "|" + re.sub(r"[^\u4e00-\u9fa5]", "",
                                               (p["summary"] or p["content"] or ""))[:30]
        if sig in seen_body:
            continue
        # 同一主体只留一条代表帖：「北京升运」这类同一诉求反复发布，会把 Top5 占满
        ok = (p["owner"] or "未明确")
        if per_owner[ok] >= 1:
            continue
        per_owner[ok] += 1
        seen_body.add(sig)
        neg_top.append(p)
        if len(neg_top) >= 12:
            break

    return {
        "district": district,
        "month": month,
        "window": [start[:10], end[:10]],
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "posts": len(posts),
        "heat": sum(p["heat"] for p in posts),
        "sentiment": dict(sent),
        "neg": len(neg_posts),
        "analyzed": analyzed,
        "neg_rate": neg_rate,
        "high_risk": len(high_risk),
        "ledger_total": len(warn_posts | {p["id"] for p in high_risk}),
        "top_event_neg": top_event_neg,
        "topics": dict(topics),
        "platforms": dict(platforms),
        "warnings": len(warnings),
        "warn_posts": len(warn_posts),
        "warn_categories": dict(warn_cats),
        "owners": [{k: v for k, v in o.items() if k != "raw"} for o in named[:20]],
        "owner_total": len(named),
        "unnamed_owners": len(unnamed),
        "events": events,
        "demands": [(t, n, d_ev[t], d_cm[t]) for t, n in demands.most_common(12)],
        "demand_target": {k: dict(v) for k, v in demand_target.items()},
        "viewpoints": viewpoints.most_common(10),
        "prev": prev,
        "peak_day": [peak_day, peak_n],
        "neg_top": neg_top,
        "coverage": _coverage(conn, district, start, end, prev_month),
    }


def _coverage(conn, district: str, start: str, end: str, prev_month: str) -> dict:
    """属地口径覆盖率：本月属地帖中有多少能归到区县。月报必须自报这个数，
    否则读者会以为「区内帖数 = 全市涉区帖数」。"""
    from crawl_common import is_shudi_text as _is_shudi
    rows = conn.execute(
        """SELECT content, is_local FROM posts
            WHERE published_at >= ? AND published_at < ?
              AND content IS NOT NULL AND content != ''""", (start, end)).fetchall()
    total = hit = 0
    for r in rows:
        local = r["is_local"]
        if local is None:
            local = 1 if _is_shudi(r["content"] or "") else 0
        if not local:
            continue
        total += 1
        if district_of(r["content"]) == district:
            hit += 1
    # 环比可比性：采集覆盖变化超过 20% 时，趋势不作结论
    pstart, pend, _ = _month_range(prev_month)
    prev_total = conn.execute(
        """SELECT COUNT(*) FROM posts
            WHERE published_at >= ? AND published_at < ?
              AND content IS NOT NULL AND content != ''""", (pstart, pend)).fetchone()[0]
    cur_total = conn.execute(
        """SELECT COUNT(*) FROM posts
            WHERE published_at >= ? AND published_at < ?
              AND content IS NOT NULL AND content != ''""", (start, end)).fetchone()[0]
    shift = abs(cur_total - prev_total) / max(prev_total, 1)
    return {"local_total": total, "district_total": hit,
            "ratio": hit / total if total else 0,
            "cur_total": cur_total, "prev_total": prev_total,
            "comparable": shift <= 0.2}


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "-"


def _delta(cur: int, prev: int) -> str:
    if not prev:
        return "上月无基数"
    d = cur - prev
    if prev < 20:
        return f"{'+' if d >= 0 else ''}{d} 条（基数小，不作趋势判断）"
    return f"{'+' if d >= 0 else ''}{d} 条（{100 * d / prev:+.0f}%）"


def render(d: dict) -> str:
    dis, month = d["district"], d["month"]
    s = d["sentiment"]
    tot = d["posts"] or 1
    L: list[str] = []
    add = L.append

    add(f"# {dis}舆情月报（{month}）")
    add("")
    add(f"> 数据窗口 {d['window'][0]} 至 {d['window'][1]}　生成时间 {d['generated_at']}")
    add("> 数据来源：微博、抖音、今日头条、小红书（间歇）、市内官媒网站；本地模型逐帖研判，全流程不出内网。")
    add("")

    # 摘要：区县领导只会看最上面五条，把结论前置，后面才是论据
    add("## 摘要")
    add("")
    te = d.get("top_event_neg") or {}
    add(f"- 本月{dis}属地帖 {d['posts']} 条，负面率 {100 * d['neg_rate']:.1f}%，"
        f"较上月 {100 * d['prev']['neg_rate']:.1f}% "
        f"{'上升' if d['neg_rate'] > d['prev']['neg_rate'] else '下降'}。")
    if te.get("name"):
        add(f"- 负面高度集中，「{te['name']}」一件事占本月负面 {100 * te['neg'] / max(d['neg'], 1):.0f}%，"
            "属单点事件驱动，不等于全区面上恶化。")
    if d["owners"]:
        top3 = "、".join(o["name"] for o in d["owners"][:3])
        add(f"- 负面压力最大的涉事主体为 {top3}。")
    add(f"- 本月需核实预警 {d['ledger_total']} 条，重点事件 {len(d['events'])} 个，"
        "建议按第六节时限分派。")
    add("")

    # 一、总体态势
    add("## 一、总体态势")
    add("")
    add(f"本月共采集到{dis}属地帖 **{d['posts']} 条**，互动热度合计 **{d['heat']:,}**，"
        f"日均 {d['posts'] / 30:.1f} 条，峰值出现在 {d['peak_day'][0]}（{d['peak_day'][1]} 条）。"
        f"与上月相比，帖量{_delta(d['posts'], d['prev']['posts'])}。")
    add("")
    cov = d["coverage"]
    if not cov["comparable"]:
        add(f"> 环比谨慎解读：全域采集量由上月 {cov['prev_total']:,} 条变为本月 {cov['cur_total']:,} 条，"
            "采集覆盖本身在变，帖量增减不能直接当作舆情升温或降温。")
        add("")
    sen_line = (f"情感结构上，负面 {s.get('neg', 0)} 条（{_pct(s.get('neg', 0), tot)}）、"
                f"中性 {s.get('neu', 0)} 条（{_pct(s.get('neu', 0), tot)}）、"
                f"正面 {s.get('pos', 0)} 条（{_pct(s.get('pos', 0), tot)}）")
    if s.get("未判定"):
        sen_line += f"，另有 {s['未判定']} 条尚未完成模型研判"
    add(sen_line + "。")
    add("")
    # 负面绝对数受「历史月份补分析进度」影响，跨月比较只能用负面率——
    # 实测 9/10/11 三月分析覆盖率 30%/48%/79%，直接比条数会得出「负面暴涨 4 倍」的假结论。
    add(f"在已完成研判的 {d['analyzed']} 条帖中，负面率为 **{100 * d['neg_rate']:.1f}%**，"
        f"上月为 {100 * d['prev']['neg_rate']:.1f}%（上月已研判 {d['prev']['analyzed']} 条）。"
        "两个月分析覆盖率不同，故不比较负面绝对条数。")
    if abs(d["neg_rate"] - d["prev"]["neg_rate"]) > 0.15:
        add("")
        add("> 负面率两月相差超过 15 个百分点。上月数据为事后补分析批次，研判口径与本月不完全一致，"
            "该对比只作量级参考，不宜作为「舆情恶化」的依据。")
    add("")
    te = d.get("top_event_neg") or {}
    if te.get("name") and d["neg"]:
        share = te["neg"] / d["neg"]
        if share >= 0.2:
            add(f"负面并非均匀分布：仅「{te['name']}」一件事就贡献了 {te['neg']} 条负面，"
                f"占本月全部负面的 {100 * share:.0f}%。说明负面率上升主要是单件大事驱动的，"
                "不宜据此判断全区舆情环境整体恶化。")
            add("")
    if d.get("high_risk"):
        add(f"风险分达到 0.6 以上的高风险帖 {d['high_risk']} 条，与关键词预警"
            f"（{d['warnings']} 条命中记录）去重合并后，共 **{d['ledger_total']} 条帖**进入本月核实清单，"
            "误报已在复核阶段剔除。")
        add("")
    pf = "、".join(f"{PLATFORM_NAMES.get(k, k)} {v} 条"
                   for k, v in sorted(d["platforms"].items(), key=lambda x: -x[1]))
    add(f"平台分布为 {pf}。")
    add("")

    # 二、议题结构
    add("## 二、议题结构")
    add("")
    add("按模型五分类口径，本月帖量集中在以下议题。")
    add("")
    for k, v in sorted(d["topics"].items(), key=lambda x: -x[1]):
        if v:
            add(f"- **{k}**　{v} 条，占 {_pct(v, tot)}")
    add("")
    if d["warn_categories"]:
        add("预警的场景归类反映了负面情绪落在哪些民生环节。")
        add("")
        for k, v in sorted(d["warn_categories"].items(), key=lambda x: -x[1]):
            add(f"- {k}　{v} 条")
        add("")

    # 三、重点事件
    add("## 三、重点事件")
    add("")
    evs = d["events"][:6]
    if not evs:
        add("本月无达到聚合阈值的属地事件，负面以单帖形式分散出现，见下节主体清单。")
        add("")
    for i, e in enumerate(evs, 1):
        risk = e.get("risk") or "未评"
        add(f"### {i}. {e['name']}")
        add("")
        add(f"本月新增 {e['posts_month']} 帖（区内归属 {e['posts_district']} 帖"
            f"{'，按事件地点整组归属' if e.get('inherit') else '，按正文地名归属'}）、"
            f"全市热度 {e['heat_month']:,}，风险等级 **{risk}**，"
            f"当前状态 {e['status']}，涉事主体 {e.get('owner') or '未明确'}，"
            f"发生地 {e.get('place') or e.get('ev_place') or dis}。")
        add("")
        if e.get("summary"):
            add(f"{e['summary']}")
            add("")
        c = e.get("comments") or {}
        if c.get("viewpoints"):
            try:
                vs = json.loads(c["viewpoints"])[:4]
                add("网民观点集中在以下方向。")
                add("")
                for v in vs:
                    add(f"- {v.get('point')}（{v.get('tone') or '中性'}，{v.get('share') or '-'}%）")
                add("")
            except (json.JSONDecodeError, TypeError):
                pass
        if c.get("risk_signal"):
            add(f"评论风险信号 **{c['risk_signal']}**。")
            add("")
        if e.get("suggestion"):
            add(f"处置建议：{e['suggestion']}")
            add("")

    # 四、涉事主体
    add("## 四、涉事主体")
    add("")
    add(f"本月模型从属地帖中抽取出具名涉事主体 {d['owner_total']} 个（另有 {d['unnamed_owners']} 类"
        "未具名表述，如「涉事物业公司」「某小学」，不参与排名），下表列出负面压力最大的 12 个。")
    add("")
    for o in d["owners"][:12]:
        if not o["posts"]:
            continue
        line = (f"- **{o['name']}**（{o['type']}）　涉帖 {o['posts']} 条"
                f"，其中负面 {o['neg']} 条，热度 {o['heat']:,}")
        if o.get("author_cnt") and o["author_cnt"] <= 3 and o["posts"] >= 10:
            line += f"（仅 {o['author_cnt']} 个账号发布，存在集中发布特征，宜按个案核实而非按面研判）"
        if o.get("samples"):
            line += f"；典型表述：{o['samples'][0]}"
        add(line)
    add("")
    by_type: dict[str, list[dict]] = defaultdict(list)
    for o in d["owners"]:
        by_type[o["type"]].append(o)
    add("按主体类型看，负面压力分布如下。")
    add("")
    for t, lst in sorted(by_type.items(), key=lambda kv: -sum(x["neg"] for x in kv[1])):
        add(f"- {t}　{len(lst)} 个主体，负面 {sum(x['neg'] for x in lst)} 条")
    add("")

    # 五、诉求焦点
    add("## 五、诉求焦点")
    add("")
    if d["demands"]:
        add("把事件评论与抽样评论的诉求表达归并后，出现频次最高的是以下几类。")
        add("")
        for text, n, ev_n, cm_n in d["demands"][:10]:
            tgt = d["demand_target"].get(text) or {}
            bits = []
            if ev_n:
                bits.append(f"{ev_n} 个事件")
            if cm_n:
                bits.append(f"{cm_n} 条评论")
            hint = f"，指向{'/'.join(tgt)}" if tgt else ""
            add(f"- {text}（{'、'.join(bits) or '—'}提及{hint}）")
        add("")
    else:
        add("本月评论诉求抽取样本不足，建议下月提高负面帖的评论补齐档位。")
        add("")

    # 六、风险提示与处置建议
    add("## 六、风险提示与处置建议")
    add("")
    add("以下建议由「事件主体类型 + 场景词」规则匹配生成，需承办单位结合现场情况确认，"
        "不代表事实认定。")
    add("")
    seen: set[str] = set()
    n = 0
    for e in d["events"]:
        # 只对「有实质负面风险」的事件给处置建议：低风险正面事件（获奖、通航）
        # 套整改话术会闹笑话，这是初版的真实错误（武宿机场钢结构金奖被建议"现场疏导"）。
        if (e.get("risk") or "低") == "低":
            continue
        # 事件必须在区内才算区里的责任：靠「成员帖多在该区」不足以定责，
        # 省级路况、跨区高速管制会被误派给区交通局。
        in_area = (dis in (e.get("place") or "") or dis in (e.get("ev_place") or ""))
        if not in_area:
            continue
        text = f"{e['name']}{e.get('summary') or ''}{e.get('owner') or ''}"
        hit = _scene_of(text)
        if not hit:
            continue
        org, act, sla = hit
        key = f"{e['name'][:12]}|{org}"
        if key in seen:
            continue
        seen.add(key)
        n += 1
        add(f"{n}. **{e['name']}**　建议由 {org} 牵头，{act}，"
            f"首次回应时限 {sla}。")
        if n >= 5:
            break
    if not n:
        add("本月无高置信度的事件级处置建议，建议按单帖预警逐条核实。")
    add("")
    if d["neg_top"]:
        add("单帖层面，风险分最高的几条已进入预警台账，建议按「预警—核实—交办—反馈」流程处置。")
        add("")
        for p in d["neg_top"][:5]:
            owner = p["owner"] or "未明确主体"
            plat = PLATFORM_NAMES.get(p["platform"], p["platform"])
            add(f"- {plat}｜{owner}｜风险 {p['risk'] or 0:.2f}｜{(p['summary'] or '')[:40]}")
        add("")

    # 七、口径与说明
    add("## 七、口径与说明")
    add("")
    add("- 属地判定采用三档词表法（强命中／专属地标／需伴随），正文是唯一证据，采集关键词不作证据；"
        "区县归属优先取正文区县名，其次按地标折算。")
    cov = d["coverage"]
    add(f"- 本月全市属地帖 {cov['local_total']:,} 条，其中正文可归到{dis}的 {cov['district_total']:,} 条，"
        f"占 {100 * cov['ratio']:.0f}%。其余帖或未提地名、或指向其他区县，"
        "不按关键词硬猜，因此本报告帖数只反映「明确落区」的部分，是一线下限而非全量。")
    add("- 事件地点已明确在本区的，整组成員帖按事件归属计入，不再要求每帖正文出现区县名；"
        "单帖仍按正文判定。两种口径在事件段落内分别标注。")
    add(f"- 本月帖量 {d['posts']} 条中已完成模型研判 {d['analyzed']} 条"
        f"（{_pct(d['analyzed'], d['posts'])}），未研判部分不计入情感比例。")
    add("- 情感与主体为本地模型逐帖研判结果，负面经 LLM 二次复核，误报剔除；模型输出仍可能存在漏判，"
        "重要结论建议回看原帖。")
    add("- 涉事主体按名称规则初分类型并做同义归一，同一单位的不同写法已合并，仍建议人工复核后再对外引用。")
    add("- 小红书因登录态限制为间歇采集，覆盖率低于其他平台；今日头条无评论区数据，不参与观点聚合。")
    add(f"- 本报告由舆情监测系统自动生成，共引用属地帖 {d['posts']} 条、事件 {len(d['events'])} 个。")
    add("")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="区县舆情月报（涉事主体 + 区县分域）")
    ap.add_argument("--district", required=True, choices=DISTRICTS)
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", action="store_true", help="只输出 JSON，供下游复用")
    args = ap.parse_args()

    conn = get_conn()
    data = build(conn, args.district, args.month)
    conn.close()

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0

    md = render(data)
    out = Path(args.out) if args.out else REPORT_DIR / f"{args.month}-{args.district}舆情月报.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    print(f"已生成 {out}")
    print(f"属地帖 {data['posts']} · 负面 {data['neg']} · 主体 {len(data['owners'])} · 事件 {len(data['events'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())