"""报告输出：markdown 决策简报 + CSV 全量底表。

硬规矩：
- 不给「全区排名」，只给分维度评分与按场景加权的适配度；
- 每个结论后必须能追到来源档位（A/B/C）；
- 缺数据如实写「未取得」，不估算、不用「据说」。
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from . import config, db
from .score import SCENARIOS

OUT = config.EDU_DIR / "reports"


def _val(conn, eid: int, field: str) -> str:
    r = conn.execute("SELECT value FROM claim WHERE entity_id=? AND field=?"
                     " ORDER BY confidence DESC LIMIT 1", (eid, field)).fetchone()
    return r["value"] if r else ""


def _schools(conn):
    return list(conn.execute(
        "SELECT e.id, e.name, e.nature, e.stage, e.group_name, s.total, s.grade, s.dims,"
        " s.sample FROM entity e LEFT JOIN school_score s ON s.entity_id=e.id"
        " WHERE e.etype='school' AND e.stage='小学' ORDER BY e.id"))


def _short(s: str, n: int = 42) -> str:
    return s if len(s) <= n else s[:n] + "…"


def write_csv(conn) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "小店区小学_底表.csv"
    rows = _schools(conn)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["学校", "性质", "所属", "毕业去向", "去向确定性", "选择面",
                    "学区可操作性", "口碑", "口碑样本", "稳妥优先", "综合等级",
                    "咨询电话", "学区范围（原文摘录）"])
        for r in rows:
            d = json.loads(r["dims"] or "{}")
            dims, scen = d.get("dims", {}), d.get("scenarios", {})
            w.writerow([r["name"], r["nature"] or "", r["group_name"] or "",
                        _val(conn, r["id"], "feeder"), dims.get("去向确定性", ""),
                        dims.get("选择面", ""), dims.get("学区可操作性", ""),
                        "" if dims.get("口碑") is None else dims.get("口碑"),
                        r["sample"] or 0, scen.get("稳妥优先", ""), r["grade"] or "",
                        _val(conn, r["id"], "contact_phone"),
                        _val(conn, r["id"], "xuequ")])
    return path


def build(conn) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    rows = _schools(conn)
    total = len(rows)
    pub = [r for r in rows if r["nature"] == "公办"]
    phone = [r for r in rows if _val(conn, r["id"], "contact_phone")]
    xq = [r for r in rows if _val(conn, r["id"], "xuequ") and "未单列" not in _val(conn, r["id"], "xuequ")]
    feeder = [r for r in rows if _val(conn, r["id"], "feeder")
              and "未解析" not in _val(conn, r["id"], "feeder")]
    rep = [r for r in rows if (r["sample"] or 0) > 0]
    posts = conn.execute("SELECT COUNT(*) c FROM social_post").fetchone()["c"]
    opinions = conn.execute("SELECT COUNT(*) c FROM opinion").fetchone()["c"]
    srcs = list(conn.execute("SELECT * FROM source ORDER BY tier"))

    L: list[str] = []
    L.append(f"# {config.DISTRICT}小学择校情报简报（{config.YEAR} 学年）\n")
    L.append("> 自动生成，口径见文末。**本报告不构成学校质量排名**：义务教育阶段国家明令"
             "禁止排名与公布升学率，本文所有分数均为「按家庭约束加权的适配度」，"
             "权重可调、依据可查。\n")

    L.append("## 一、这份报告能回答什么\n")
    L.append("| 问题 | 能否回答 | 数据来源 |")
    L.append("|---|---|---|")
    L.append("| 我家小区对口哪所小学 | 能（原文划片边界） | 区教体局学区通知（B） |")
    L.append("| 这所小学毕业升哪所初中 | 能，分三档确定性 | 区小升初办法（A） |")
    L.append("| 公办要不要交学费 | 能，免收 | 义务教育法（A） |")
    L.append("| 民办一年多少钱 | **不能**，需发改委批复/学校公示 | 本期未采集 |")
    L.append("| 家长真实口碑怎么样 | 只能给样本，不能给结论 | 社媒（C） |")
    L.append("| 学校排第几 | **不存在**，官方禁止排名 | — |")
    L.append("| 班主任/老师电话 | **不做**，属个人信息 | — |\n")

    L.append("## 二、数据质量\n")
    L.append(f"- 学校实体 **{total}** 所（公办 {len(pub)} / 民办 {total - len(pub)}），"
             f"含校区与街道中心校下属校")
    L.append(f"- 学区范围覆盖 **{len(xq)}** 所，毕业去向覆盖 **{len(feeder)}** 所，"
             f"官方咨询电话 **{len(phone)}** 条")
    L.append(f"- 口碑样本 **{posts}** 帖 / **{opinions}** 条维度态度，覆盖 **{len(rep)}** 所学校")
    L.append(f"- 未取得项：民办收费标准、各校班数（附件为图片）、教师个人联系方式\n")

    L.append("## 三、按场景推荐（前 12 所）\n")
    for scen in ("稳妥优先", "操作优先", "口碑优先"):
        pool = rows
        if scen == "口碑优先":
            pool = [r for r in rows if (r["sample"] or 0) > 0]
            if len(pool) < 3:
                L.append(f"**{scen}**：本期口碑样本仅覆盖 {len(pool)} 所，不足 3 所，不出榜。"
                         f"（扩大采集后可出榜，见 `edu/social.py`）\n")
                continue
        ranked = sorted(pool, key=lambda r: -json.loads(r["dims"] or "{}")
                        .get("scenarios", {}).get(scen, 0))[:12]
        L.append(f"**{scen}**（权重见文末）\n")
        L.append("| # | 学校 | 适配度 | 去向确定性 | 口碑 | 毕业去向 |")
        L.append("|---|---|---|---|---|---|")
        for i, r in enumerate(ranked, 1):
            d = json.loads(r["dims"] or "{}").get("dims", {})
            L.append(f"| {i} | {r['name']} | {json.loads(r['dims'] or '{}').get('scenarios', {}).get(scen, '')} "
                     f"| {d.get('去向确定性', '')} | "
                     f"{'—' if d.get('口碑') is None else d.get('口碑')} | "
                     f"{_short(_val(conn, r['id'], 'feeder'), 30)} |")
        L.append("")

    L.append("## 四、全量明细（按适配度排序，完整字段见 CSV）\n")
    L.append("| 学校 | 性质 | 毕业去向 | 确定性 | 口碑(n) | 咨询电话 |")
    L.append("|---|---|---|---|---|---|")
    for r in sorted(rows, key=lambda x: -(x["total"] or 0)):
        d = json.loads(r["dims"] or "{}").get("dims", {})
        rep_v = d.get("口碑")
        rep_cell = "—" if rep_v is None else f"{rep_v}({r['sample'] or 0})"
        L.append(f"| {r['name']} | {r['nature'] or '—'} | {_short(_val(conn, r['id'], 'feeder'), 34)} "
                 f"| {d.get('去向确定性', '—')} | {rep_cell} "
                 f"| {_val(conn, r['id'], 'contact_phone') or '—'} |")
    L.append("")

    L.append("## 五、抽样档案\n")
    # 先放有口碑样本的（P2 效果可见），再补稳妥优先前列的
    card = sorted(rows, key=lambda x: -((x["sample"] or 0) * 100 + (x["total"] or 0)))[:4]
    for r in card:
        d = json.loads(r["dims"] or "{}")
        L.append(f"### {r['name']}\n")
        L.append(f"- 性质：{r['nature']}｜{r['group_name'] or '直属小学'}")
        L.append(f"- 毕业去向：{_val(conn, r['id'], 'feeder')}")
        extra = _val(conn, r["id"], "feeder_extra")
        if extra:
            L.append(f"- 补充条款：{extra}")
        L.append(f"- 学区范围：{_val(conn, r['id'], 'xuequ')}")
        L.append(f"- 官方咨询：{_val(conn, r['id'], 'contact_phone') or '未取得'}")
        L.append(f"- 分维度：{d.get('dims')}")
        L.append(f"- 场景适配度：{d.get('scenarios')}")
        q = conn.execute(
            "SELECT o.dim,o.polarity,o.strength,o.quote,p.url FROM opinion o"
            " JOIN social_post p ON p.id=o.post_id WHERE o.entity_id=? LIMIT 4",
            (r["id"],)).fetchall()
        if q:
            L.append("- 家长原话（样本）：")
            for x in q:
                L.append(f"  - [{x['dim']}/{x['polarity']}] 「{x['quote']}」")
        else:
            L.append("- 家长原话：本期未采到样本")
        L.append("")

    L.append("## 六、口径与边界\n")
    L.append("**来源分档**：A 官方原文（教育局文件/法规）；B 官方转载（区教体局通知经公众号/媒体转载，"
             "条目文字逐字未改）；C 第三方与网友内容。")
    L.append("\n**毕业去向三档**：")
    L.append("- 高（90+）：九年一贯直升、政策点名对口直升，学位基本锁定；")
    L.append("- 中（60-80）：单校划片对口街道初中，或多校划片进入片区池（志愿+随机派位，结果不确定）；")
    L.append("- 低（<40）：本期未能从公开文件解析，需人工核对原文。")
    L.append("\n**场景权重**：")
    for k, v in SCENARIOS.items():
        L.append(f"- {k}：去向确定性 {v['certainty']:.0%} / 选择面 {v['options']:.0%} / "
                 f"口碑 {v['reputation']:.0%} / 学区可操作性 {v['specificity']:.0%}")
    L.append("\n**明确不做**：学校排名（政策禁止）、教师个人联系方式（个人信息保护）、"
             "未公示的民办收费（不估算）。")

    L.append("\n## 附：信源台账\n")
    L.append("| 档 | 文件 | 发布方 | 适用期 | 链接 |")
    L.append("|---|---|---|---|---|")
    for s in srcs:
        L.append(f"| {s['tier']} | {s['title']} | {s['publisher']} | {s['as_of']} | {s['url']} |")
    L.append("")

    path = OUT / f"小店区小学_情报简报_{config.YEAR}.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path
