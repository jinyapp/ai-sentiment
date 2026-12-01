"""官方文件解析：学区条目、咨询电话、小升初去向条款。

三份文件三种结构，都按「实体注册表驱动的字典切分」处理：
先拿到校名全集，再用校名去文本里定位，避免用规则硬猜校名边界。
"""
from __future__ import annotations

import re
from pathlib import Path

SCHOOL_SUFFIX = ("小学", "学校", "小学校", "校区", "小学部", "中学校", "中心校", "教育部")
PHONE_RE = re.compile(r"^(?:0\d{2,3}[-\s]?\d{7,8}|1[3-9]\d{9}|\d{7,8})$")
NUM_HEAD = re.compile(r"^\d+[.．、]\s*")
PAREN_RE = re.compile(r"[（(]([^（）()]{2,40})[）)]")


def strip_num(line: str) -> str:
    return NUM_HEAD.sub("", line.strip()).strip()


def split_cn_list(text: str) -> list[str]:
    """按中文顿号切分，括号内的顿号不切。"""
    out, buf, depth = [], [], 0
    for ch in text:
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        if ch == "、" and depth == 0:
            out.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if buf:
        out.append("".join(buf).strip())
    return [x.strip(" 。；;，,") for x in out if x.strip(" 。；;，,")]


def split_name_alias(raw: str) -> tuple[str, list[str]]:
    """'建南小学（九一小学建南校区）' -> ('建南小学', ['九一小学建南校区'])"""
    raw = raw.strip()
    aliases = [a.strip() for a in PAREN_RE.findall(raw)]
    main = PAREN_RE.sub("", raw).replace("（）", "").strip()
    return main, [a for a in aliases if a]


def canonical_name(main: str, aliases: list[str]) -> str:
    """括号里若是校区分址，并入主名，避免「实验小学」与「实验小学（许坦校区）」撞键。

    例：恒大小学（东校区）-> 恒大小学东校区；
        太原市第三实验中学（小学部）-> 太原市第三实验中学（小学部）。
    """
    for a in aliases:
        if a.endswith("校区") and "校区" not in main and len(a) <= 6:
            return main + a
        if a in ("小学部", "小学部由八一小学管理") and "小学部" not in main:
            return f"{main}（小学部）"
    return main


def looks_like_school(line: str) -> bool:
    if len(line) > 34:
        return False
    main, _ = split_name_alias(strip_num(line))
    return main.endswith(SCHOOL_SUFFIX)


def is_desc(line: str) -> bool:
    keys = ("东起", "南至", "西至", "北到", "北至", "西到", "东至", "包括", "不含",
            "社区", "小区", "范围内", "区域", "由", "统筹")
    return any(k in line for k in keys)


def parse_xuequ(path: Path) -> list[dict]:
    """解析「关于进一步明确全区小学学区的通知」，返回每所小学的学区条目。"""
    items: list[dict] = []
    section, group, cur = "", "", None

    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("一、"):
            section, group, cur = "直属", "", None
            continue
        if line.startswith("二、"):
            section, group, cur = "街道", "", None
            continue
        if line.startswith("注："):
            break

        if section == "街道":
            if re.match(r"^\d+\.\s*.+(中心校|教育管理服务中心|中心学校)$", line):
                group = strip_num(line)
                cur = import_center(items, group)
                continue
            if looks_like_school(line) and "学区" not in line:
                group = strip_num(line)
                cur = None
                continue
            if "学区" in line and ("：" in line or ":" in line):
                name_part, desc = re.split(r"学区[：:]", line, maxsplit=1)
                main, aliases = split_name_alias(strip_num(name_part))
                items.append({"group": group, "name": canonical_name(main, aliases),
                              "aliases": aliases + ([main] if main else []),
                              "desc": desc.strip(), "section": section, "kind": "school"})
                cur = items[-1]
                continue
            if cur is not None:
                cur["desc"] = (cur["desc"] + " " + line).strip()
            continue

        # 直属小学
        if looks_like_school(line) and not is_desc(line):
            main, aliases = split_name_alias(strip_num(line))
            items.append({"group": group or "直属小学", "name": canonical_name(main, aliases),
                          "aliases": aliases + ([main] if main else []),
                          "desc": "", "section": section, "kind": "school"})
            cur = items[-1]
            continue
        if cur is not None:
            cur["desc"] = (cur["desc"] + " " + line).strip()
    return [i for i in items if i["desc"]]


def import_center(items: list[dict], group: str) -> dict:
    """街道中心校/教育管理服务中心本身也可能直接对应一片区域（如龙城街道统筹）。"""
    items.append({"group": group, "name": group, "aliases": [group], "desc": "",
                  "section": "街道", "kind": "center"})
    return items[-1]


def parse_contacts(path: Path) -> list[dict]:
    """从招生办法正文里抽「学校 - 官方咨询电话」。"""
    lines = [l.strip() for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    start = next((i for i, l in enumerate(lines) if "咨询电话" in l), None)
    if start is None:
        return []
    out, cur_name = [], ""
    for line in lines[start:]:
        if PHONE_RE.match(line):
            if cur_name:
                out.append({"raw_name": cur_name, "phone": line})
                cur_name = ""
            continue
        # 校名折行时第二行是括号别名，拼回上一行而不是另起一条
        if cur_name and (line.startswith("（") or line.startswith("(")):
            cur_name += line
            continue
        if len(line) <= 40 and ("小学" in line or "学校" in line or "中心" in line
                                or line.endswith("）") or line.endswith(")")):
            cur_name = line
    # 版面折行会留下「中心」这类残片，丢掉
    return [x for x in out if re.search(r"(小学|学校|中心校|校区|幼儿园)", x["raw_name"])]


STOP_RE = re.compile(
    r"^(（\d+）|\d+\.|[一二三四五六七八九十]、|注：|第[一二三四五六七八九十]+次"
    r"|北部片区|南部片区|\S*(初中学校|小学校)[：:]|\S+学校[：:])")


def _collect_list(lines: list[str], i: int, expect: int) -> tuple[list[str], int]:
    """从 lines[i] 起累计条目直到凑够 expect 个或遇到新段落。"""
    got: list[str] = []
    buf = ""
    while i < len(lines):
        line = lines[i]
        if buf and STOP_RE.match(line):
            break
        buf += line
        i += 1
        got = split_cn_list(buf)
        if len(got) >= expect:
            break
    return got[:expect], i


def parse_xiaoshengchu(path: Path) -> dict:
    """解析小升初办法：九年一贯直升、单校划片初中、多校划片池与南北片区。"""
    lines = [l.strip() for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    res: dict = {"jiunian": [], "danxiao_junior": [], "pools": {}, "areas": {}}

    for idx, line in enumerate(lines):
        if line.startswith("九年一贯制学校") and "：" in line:
            res["jiunian"] = [strip_num(p) for p in split_cn_list(line.split("：", 1)[-1])]
        if "对口直接升入本街道、乡镇的初中学校" in line:
            j = idx + 1
            while j < len(lines) and re.match(r"^\d+\.", lines[j]) and "中" in lines[j]:
                res["danxiao_junior"].append(strip_num(lines[j]))
                j += 1
        m = re.match(r"^(\d+)所(小学|初中学校)[：:](.*)$", line)
        if m:
            expect, kind = int(m.group(1)), m.group(2)
            got, _ = _collect_list([line.split("：", 1)[1]] + lines[idx + 1:], 0, expect)
            key = f"{kind}{expect}"
            res["pools"].setdefault(key, [])
            for x in got:
                if x not in res["pools"][key]:
                    res["pools"][key].append(x)

    # 南北片区
    area = None
    for idx, line in enumerate(lines):
        if line.startswith("北部片区"):
            area = "北部"
            res["areas"].setdefault(area, {"junior": [], "primary": []})
            continue
        if line.startswith("南部片区"):
            area = "南部"
            res["areas"].setdefault(area, {"junior": [], "primary": []})
            continue
        if line.startswith("注：") or line.startswith("电脑随机派位未录取"):
            area = None
            continue
        if area and line.startswith("初中学校："):
            res["areas"][area]["junior"] = split_cn_list(line.split("：", 1)[1])
            continue
        if area and line.startswith("小学校："):
            got, _ = _collect_list([line.split("：", 1)[1]] + lines[idx + 1:], 0, 60)
            res["areas"][area]["primary"] = got
    return res


if __name__ == "__main__":
    from edu import config

    xs = parse_xuequ(config.RAW / "wx_xuequ.txt")
    ct = parse_contacts(config.RAW / "xd_2026_zhaosheng.txt")
    sc = parse_xiaoshengchu(config.RAW / "xd_2026_xiaoshengchu.txt")
    print(f"学区条目 {len(xs)} 条；电话 {len(ct)} 条")
    print("示例:", xs[0]["name"], "|", xs[0]["aliases"], "|", xs[0]["desc"][:40])
    print("九年一贯:", sc["jiunian"])
    print("单校划片初中:", sc["danxiao_junior"])
    for k, v in sc["pools"].items():
        print(f"池 {k}: {len(v)} 所 -> {v[:4]}")
    for k, v in sc["areas"].items():
        print(f"{k}片区 初中{len(v['junior'])} 小学{len(v['primary'])}")
