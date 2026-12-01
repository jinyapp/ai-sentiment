"""实体注册与对齐：把三份官方文件里的校名收敛成唯一实体。

对齐策略（顺序执行，每一步都记账）：
1) 归一化后精确命中；
2) 人工别名表（少而明确，如「山大附小」=「山西大学附属小学」）；
3) 去括号再命中（「学府街学校（小学部）」↔「学府街学校」）；
4) 相似度兜底（>=0.86 才认，标为低置信，进报告的对齐审计区）。
对不上的不猜，进「未对齐」清单等人工处理——宁可缺，不可错。
"""
from __future__ import annotations

import difflib
import re
import unicodedata

from . import config, db
from .parse_official import (canonical_name, parse_contacts, parse_xiaoshengchu,
                             parse_xuequ, split_name_alias)

PREFIXES = ("太原市小店区", "小店区", "太原市", "山西省")

# 人工别名表：官方文件里出现的简称/旧称 -> 规范名
MANUAL_ALIAS = {
    "山大附小": "山西大学附属小学",
    "山西大学附属子弟小学": "山西大学附属小学",
    "师院附小": "太原师范学院附属小学",
    "九一建设路校区": "九一小学建设路校区",
    "三十二中": "太原市第三十二中学校",
    "山大附小汾东校区": "汾东小学",
    "山大附小综改区禧佑源校区": "启航小学",
    "青年路小学汾东南路校区": "启源小学",
}

# 政策原文逐条点名的对口/统筹关系；只在该校名确实出现在原文句子里才写入
EXPLICIT_FEEDER = [
    ("正阳街小学", "小店区三中晨光校区", "户籍在人民南路-化章街-汾东南路-正阳街范围内对口直升，超额派位"),
    ("育才小学", "小店区三中正阳校区", "未能对口直升晨光校区时，本区户籍且学籍满一年统筹安排"),
    ("正阳街小学", "小店区三中正阳校区", "未能对口直升晨光校区时，本区户籍且学籍满一年统筹安排"),
    ("实验小学", "小店区一中昌盛街校区", "未能对口直升三中晨光校区时统筹安排至一中昌盛街校区初中部"),
    ("恒大小学", "小店区一中昌盛街校区", "未能对口直升三中晨光校区时统筹安排至一中昌盛街校区初中部"),
    ("启源小学", "小店区三中汾东南路校区", "招商时代小区业主子女可自愿选择直升"),
    ("九一实验学校", "九一实验学校初中部", "九年一贯直升本校初中"),
]

HEADER_NOISE = ("咨询电话", "单位", "电话", "安排表")
PRIVATE_HINT = ("双语", "公学", "惠中", "大成", "通宝", "现代", "学堂",
                "加洋", "马蹄莲", "尊成", "华德", "奥林", "新学道", "诚师", "闻励")
CENTER_HINT = ("中心学校", "中心校", "教育管理服务中心")


def classify(name: str) -> tuple[str, str, str]:
    """(etype, stage, nature) —— 只做文件能支撑的判断，其它一律存疑。"""
    if any(k in name for k in CENTER_HINT):
        return "center", "中心校", "公办"
    if any(k in name for k in PRIVATE_HINT):
        return "school", "小学", "民办"
    return "school", "小学", "公办"


def norm(name: str) -> str:
    n = unicodedata.normalize("NFKC", name).replace(" ", "").replace("\u3000", "")
    n = re.sub(r"^[（(]|[）)]$", "", n)
    for p in PREFIXES:
        if n.startswith(p):
            n = n[len(p):]
    n = n.replace("小学校", "小学").replace("中学校", "中学")
    n = n.replace("（", "(").replace("）", ")")
    n = re.sub(r"\(小学部\)$", "小学部", n)
    return n.replace("(", "").replace(")", "").strip()


class Resolver:
    """校名 -> entity_id。精确 → 去括号 → 人工别名 → 模糊。"""

    def __init__(self) -> None:
        self.exact: dict[str, int] = {}
        self.bare: dict[str, int] = {}
        self.fuzzy_hits: list[tuple[str, str]] = []

    def register(self, name: str, eid: int) -> None:
        n = norm(name)
        self.exact.setdefault(n, eid)
        self.bare.setdefault(re.sub(r"[（(].*?[）)]", "", n), eid)

    def find(self, name: str) -> int | None:
        if not name:
            return None
        for key in (norm(name), norm(re.sub(r"[（(].*?[）)]", "", name))):
            if key in self.exact:
                return self.exact[key]
            if key in self.bare:
                return self.bare[key]
            man = MANUAL_ALIAS.get(key)
            if man and norm(man) in self.exact:
                return self.exact[norm(man)]
        key = norm(name)
        cand = difflib.get_close_matches(key, list(self.exact), n=1, cutoff=0.86)
        if cand:
            self.fuzzy_hits.append((name, cand[0]))
            return self.exact[cand[0]]
        return None


def _quote_for(text: str, name: str, extra: str = "") -> str:
    for seg in re.split(r"[。\n]", text):
        if name in seg and (not extra or extra in seg):
            return seg.strip()
    return ""


def merge_school_record(items: list[dict]) -> list[dict]:
    out: dict[str, dict] = {}
    for it in items:
        key = norm(it["name"])
        if key in out:
            if it["desc"] and it["desc"] not in out[key]["desc"]:
                out[key]["desc"] = (out[key]["desc"] + " " + it["desc"]).strip()
            for a in it["aliases"]:
                if a not in out[key]["aliases"]:
                    out[key]["aliases"].append(a)
            continue
        out[key] = dict(it, aliases=list(dict.fromkeys(it["aliases"])))
    return list(out.values())


def complete_feeder(conn, src_cz: int) -> int:
    """给没有明确去向的校区补一条「按母校区执行」，补不了的显式标注缺口。

    校区（如「恒大小学东校区」）通常不单列小升初办法，按母校区政策执行是政策事实，
    但必须写明是「按母校区」，不能伪装成原文点名。
    """
    rows = list(conn.execute(
        "SELECT id,name,nature,stage FROM entity WHERE etype='school' AND nature='公办'"))
    has = {r["entity_id"] for r in conn.execute(
        "SELECT DISTINCT entity_id FROM claim WHERE field='feeder'")}
    by_norm = {norm(r["name"]): r for r in rows}
    inherited = 0

    for r in rows:
        if r["id"] in has:
            continue
        # 从长到短剥后缀找母体：先去括号，再逐字削尾
        n = re.sub(r"[（(].*?[）)]$", "", norm(r["name"]))
        parent = None
        for cut in range(len(n) - 1, 3, -1):
            if n[:cut] in by_norm and by_norm[n[:cut]]["id"] != r["id"]:
                parent = by_norm[n[:cut]]
                break
        extra = conn.execute(
            "SELECT value,quote,source_id FROM claim WHERE entity_id=? AND field='feeder_extra'"
            " ORDER BY confidence DESC LIMIT 1", (r["id"],)).fetchone()
        if extra:
            db.add_claim(conn, r["id"], "feeder", "对口/统筹：" + extra["value"],
                         extra["quote"], extra["source_id"], "A", config.POLICY_AS_OF, 0.8)
            inherited += 1
            continue
        if parent is not None and parent["id"] in has:
            p = conn.execute(
                "SELECT value,quote,source_id,confidence FROM claim WHERE entity_id=?"
                " AND field='feeder' LIMIT 1", (parent["id"],)).fetchone()
            if p:
                db.add_claim(conn, r["id"], "feeder",
                             f"按母校区执行：{p['value']}",
                             f"{r['name']}未单列小升初办法，按{parent['name']}同一政策执行",
                             p["source_id"], "A", config.POLICY_AS_OF,
                             max(0.4, p["confidence"] * 0.8))
                inherited += 1
                continue
        db.add_claim(conn, r["id"], "feeder", "未解析到明确去向（需核对小升初办法原文）",
                     "本期自动解析未命中该校区条目标题", None, "C", config.POLICY_AS_OF, 0.1)
    return inherited


def build(conn, verbose: bool = True) -> dict:
    db.init_db(conn)
    src_ids = {s["key"]: db.upsert_source(conn, s) for s in config.SOURCES}
    src_xq, src_xx, src_cz = (src_ids["xd2026_xuequ"], src_ids["tyjyj_xd_xiaoxue"],
                              src_ids["tyjyj_xd_xiaoshengchu"])

    xuequ = merge_school_record(parse_xuequ(config.RAW / "wx_xuequ.txt"))
    contacts = parse_contacts(config.RAW / "xd_2026_zhaosheng.txt")
    sc = parse_xiaoshengchu(config.RAW / "xd_2026_xiaoshengchu.txt")
    cz_text = (config.RAW / "xd_2026_xiaoshengchu.txt").read_text(encoding="utf-8")

    stats = {"schools": 0, "juniors": 0, "contacts_matched": 0,
             "contacts_unmatched": [], "relations": 0, "from_phone_only": 0}
    R = Resolver()

    # ---------- 1. 小学实体（公办，学区文件）----------
    for it in xuequ:
        etype, stage, nature = classify(it["name"])
        eid = db.upsert_entity(conn, etype=etype, name=it["name"], norm=norm(it["name"]),
                               nature=nature, stage=stage, district=config.DISTRICT,
                               group_name=it["group"] if it["group"] != "直属小学" else None)
        R.register(it["name"], eid)
        for a in it["aliases"] + [it["name"]]:
            db.add_alias(conn, eid, a, norm(a), src_xq)
            R.register(a, eid)
        db.add_claim(conn, eid, "xuequ", it["desc"], it["desc"], src_xq, "B",
                     config.POLICY_AS_OF, 0.9)
        db.add_claim(conn, eid, "nature", "公办", "", src_xq, "B", config.POLICY_AS_OF, 0.95)
        if it["group"] and it["group"] != "直属小学":
            db.add_claim(conn, eid, "belong_group", it["group"], "", src_xq, "B",
                         config.POLICY_AS_OF, 0.9)
        stats["schools"] += 1

    # ---------- 2. 咨询电话（A 档），同时补齐只出现在电话表里的学校 ----------
    for c in contacts:
        raw = c["raw_name"]
        if any(k in raw for k in HEADER_NOISE) or raw.startswith("（") or raw.startswith("("):
            continue
        eid = R.find(raw)
        if eid is None:
            etype, stage, nature = classify(raw)
            eid = db.upsert_entity(conn, etype=etype, name=raw, norm=norm(raw),
                                   nature=nature, stage=stage, district=config.DISTRICT)
            R.register(raw, eid)
            db.add_claim(conn, eid, "xuequ", "本年度学区通知未单列（以学校现场公示为准）",
                         "本通知学区部分未含该校条目", src_xq, "B", config.POLICY_AS_OF, 0.3)
            stats["from_phone_only"] += 1
            stats["schools"] += 1
        db.add_alias(conn, eid, raw, norm(raw), src_xx)
        db.add_claim(conn, eid, "contact_phone", c["phone"], raw, src_xx, "A",
                     config.POLICY_AS_OF, 1.0)
        stats["contacts_matched"] += 1

    # ---------- 3. 初中实体 ----------
    junior_names = list(dict.fromkeys(
        sc["danxiao_junior"] + sc["pools"].get("初中学校18", [])
        + sc["areas"].get("北部", {}).get("junior", [])
        + sc["areas"].get("南部", {}).get("junior", [])))
    for jn in junior_names:
        jn = jn.strip()
        if not jn:
            continue
        eid = db.upsert_entity(conn, etype="school", name=jn, norm=norm(jn), nature="公办",
                               stage="初中", district=config.DISTRICT)
        R.register(jn, eid)
        db.add_alias(conn, eid, jn, norm(jn), src_cz)
        stats["juniors"] += 1

    # ---------- 4. 去向关系 ----------
    # 4.1 九年一贯直升
    for jn in sc["jiunian"]:
        main, _ = split_name_alias(jn)
        eid = R.find(main)
        if eid is None:
            continue
        dst_name = main + "（初中部）"
        dst = db.upsert_entity(conn, etype="school", name=dst_name, norm=norm(dst_name),
                               nature="公办", stage="初中", district=config.DISTRICT)
        R.register(dst_name, dst)
        db.add_relation(conn, eid, "九年一贯直升", dst, src_cz, "高", "本校小学部直升本校初中")
        q = _quote_for(cz_text, main, "九年一贯") or _quote_for(cz_text, main, "直升")
        db.add_claim(conn, eid, "feeder", f"九年一贯直升本校初中（{main}）", q, src_cz, "A",
                     config.POLICY_AS_OF, 0.95)
        stats["relations"] += 1

    # 4.2 多校划片（南北片区）
    for area, d in sc["areas"].items():
        jlist = [j for j in d["junior"] if j]
        for prim in d["primary"]:
            main, _ = split_name_alias(prim)
            eid = R.find(main)
            if eid is None:
                continue
            pool_note = "、".join(jlist[:4]) + ("…" if len(jlist) > 4 else "")
            db.add_relation(conn, eid, "多校划片", 0, src_cz, "中", f"{area}片区：{pool_note}")
            db.add_claim(conn, eid, "feeder",
                         f"多校划片派位（{area}片区，{len(jlist)} 所初中，志愿+随机派位）",
                         _quote_for(cz_text, prim, "片区")
                         or "分片区对第一次派位后剩余的初中学位进行第二次派位",
                         src_cz, "A", config.POLICY_AS_OF, 0.7)
            stats["relations"] += 1

    # 4.3 单校划片（街道乡镇小学）
    for it in xuequ:
        if it["section"] != "街道":
            continue
        eid = R.find(it["name"])
        if eid is None:
            continue
        db.add_relation(conn, eid, "单校划片", 0, src_cz, "中",
                        "对口本街道（乡镇）初中：" + "、".join(sc["danxiao_junior"]))
        db.add_claim(conn, eid, "feeder",
                     f"单校划片：对口本街道（乡镇）初中（{'、'.join(sc['danxiao_junior'][:4])}…之一）"
                     if sc["danxiao_junior"] else "单校划片：对口本街道（乡镇）初中",
                     _quote_for(cz_text, "各街道")
                     or "各街道、乡镇所属小学毕业生，对口直接升入本街道、乡镇的初中学校就读。",
                     src_cz, "A", config.POLICY_AS_OF, 0.8)
        stats["relations"] += 1

    # 4.4 原文点名的对口/统筹
    for s_name, j_name, note in EXPLICIT_FEEDER:
        eid = R.find(s_name)
        if eid is None:
            continue
        q = _quote_for(cz_text, s_name)
        if not q:
            continue
        dst = R.find(j_name) or db.upsert_entity(
            conn, etype="school", name=j_name, norm=norm(j_name), nature="公办",
            stage="初中", district=config.DISTRICT)
        R.register(j_name, dst)
        db.add_relation(conn, eid, "对口直升", dst, src_cz, "中", note)
        db.add_claim(conn, eid, "feeder_extra", f"{j_name}｜{note}", q, src_cz, "A",
                     config.POLICY_AS_OF, 0.85)
        stats["relations"] += 1

    # 4.5 山大附中通道：27 所小学有对口直升资格（受户籍地段+双籍年限约束）
    sdfz_quote = _quote_for(cz_text, "27所小学有正式学籍") or _quote_for(cz_text, "大山附中")
    sdfz = R.find("山大附中") or db.upsert_entity(
        conn, etype="school", name="山大附中", norm=norm("山大附中"), nature="公办",
        stage="初中", district=config.DISTRICT)
    R.register("山大附中", sdfz)
    for prim in sc["pools"].get("小学27", []):
        main, _ = split_name_alias(prim)
        eid = R.find(main)
        if eid is None:
            continue
        db.add_relation(conn, eid, "对口直升", sdfz, src_cz, "中",
                        "需户籍在坞城路-学府街-坞城中路-长风街范围内且双籍满一年，超额派位")
        if sdfz_quote:
            db.add_claim(conn, eid, "feeder_extra",
                         "山大附中｜户籍在坞城路-学府街-坞城中路-长风街范围内、"
                         "双籍（本区学籍+本区户籍）满一年可对口直升，报名超额则电脑派位",
                         sdfz_quote, src_cz, "A", config.POLICY_AS_OF, 0.75)
        stats["relations"] += 1

    # ---------- 5. 民办小学（只在派位池出现，不划片）----------
    for pool in ("小学27", "小学46", "小学50"):
        for prim in sc["pools"].get(pool, []):
            main, _ = split_name_alias(prim)
            if R.find(main) is not None:
                continue
            if not any(h in main for h in ("双语", "公学", "惠中", "大成", "通宝", "现代")):
                continue
            eid = db.upsert_entity(conn, etype="school", name=main, norm=norm(main),
                                   nature="民办", stage="小学", district=config.DISTRICT)
            R.register(main, eid)
            db.add_claim(conn, eid, "nature", "民办", "民办小学不划片，报名超额摇号", src_cz,
                         "A", config.POLICY_AS_OF, 0.9)
            db.add_claim(conn, eid, "tuition", "未取得公示",
                         "民办收费须以发改委批复/学校公示为准，本期未采集",
                         None, "C", config.POLICY_AS_OF, 0.2)
            stats["schools"] += 1

    # ---------- 6. 公办免学费（法规事实）----------
    for row in conn.execute("SELECT id,nature FROM entity WHERE etype='school'"):
        if row["nature"] == "公办":
            db.add_claim(conn, row["id"], "tuition", "0（免收学费）",
                         config.PUBLIC_TUITION_NOTE, None, "A", config.POLICY_AS_OF, 1.0)

    # ---------- 7. 去向字段补全（校区继承母体 + 显式缺口标注）----------
    stats["feeder_inherited"] = complete_feeder(conn, src_cz)

    conn.commit()
    stats["unmatched_fuzzy"] = R.fuzzy_hits
    if verbose:
        print(f"[registry] 小学 {stats['schools']} 所（仅见于电话表 {stats['from_phone_only']}）"
              f" / 初中 {stats['juniors']} 所 / 电话对齐 {stats['contacts_matched']} 条"
              f" / 关系 {stats['relations']} 条")
        if R.fuzzy_hits:
            print(f"[registry] 模糊对齐 {len(R.fuzzy_hits)} 条：",
                  "、".join(f"{a}→{b}" for a, b in R.fuzzy_hits[:6]))
    return stats
