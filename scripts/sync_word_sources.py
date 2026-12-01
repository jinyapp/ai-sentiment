# coding=utf-8
"""词库唯一真源同步工具（#4 词库真源收敛，2026-09-15）。

问题背景
--------
关键词此前散落在 5 个互不相干的文件里，改词容易漏改、互相矛盾：
  1. vendor/MediaCrawler/config/base_config.py  KEYWORDS（14 词，仅 fallback）
  2. config/themes.yaml                          T1–T4 增量主题词
  3. config/topics.yaml                          4 个报告议题词（未接线）
  4. vendor/TrendRadar/config/frequency_words.txt 热榜过滤词组
  5. config/word_libs/*.txt                      5 个运行时词库（547 词）

收敛方案（与 config/risk.yaml 同思路：单一真源 + 派生生成）
----------------------------------------------------------
真源：``config/word_sources.yaml``（唯一需要手工编辑的文件）
派生：上面 1–5 中除 base_config（vendor 只读，仅登记）之外的**全部消费文件**。

用法
----
  python scripts/sync_word_sources.py export   # 从现状生成真源（仅首次建立真源用）
  python scripts/sync_word_sources.py check    # 检测消费文件与真源是否漂移（exit 1 = 有漂移）
  python scripts/sync_word_sources.py apply    # 从真源重生成全部消费文件（先自校验，失败不落盘）
  python scripts/sync_word_sources.py drift    # 跨消费方词表重叠/差集报告（提示性，只读）
  python scripts/sync_word_sources.py show     # 打印真源摘要

设计约束
--------
- **零行为变更**：首次 apply 生成的产物，其「功能契约」必须与现状完全一致
  （词库按 parse 后的条目集合比较；yaml 按解析后的对象比较；热榜按指令集合比较）。
  任一不一致 → apply 拒绝落盘并打印差异。
- 词库 txt 的定宽格式由本工具复刻：列右缘 = 表头列名的右缘，值右对齐，
  列宽取「表头名 / 全部值」的最大长度，故永不溢出、不丢列。
  （旧文件的 shudi 表头把「判定档位」「备注」粘连成一列，导致 judgment_tier
   永远读空——本工具生成的新表头分列，恢复该列语义。）
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORDLIB_DIR = ROOT / "config" / "word_libs"
SOURCES = ROOT / "config" / "word_sources.yaml"
THEMES = ROOT / "config" / "themes.yaml"
TOPICS = ROOT / "config" / "topics.yaml"
FREQ_WORDS = ROOT / "vendor" / "TrendRadar" / "config" / "frequency_words.txt"

# 词库 kind -> 文件名
WORDLIB_FILES = {
    "shudi": "属地兜底词库.txt",
    "scene": "负面预警场景词库.txt",
    "neg": "负面信号词库.txt",
    "hot": "热点主题词库.txt",
    "category": "内容分类标签库.txt",
}

# 属地「判定档位」取值（长词优先，避免「需伴随」被「强」误截）
_TIERS = ("需伴随", "专属", "强")

# 议题共享词表的键（与 topics.yaml / frequency_words.txt 的 4 个议题一一对应，按文件顺序）
TOPIC_KEYS = ["民生", "经济", "政务", "形象"]


# ══════════════════════════════════════════════════════════════════════
# 定宽表格：解析 / 生成
# ══════════════════════════════════════════════════════════════════════

def _content_runs(line: str) -> list[tuple[int, int]]:
    """行内最大连续非空格 run → [(start, end)]，1-based 闭区间。"""
    runs = []
    i = 0
    while i < len(line):
        if line[i] != " ":
            j = i
            while j < len(line) and line[j] != " ":
                j += 1
            runs.append((i + 1, j))
            i = j
        else:
            i += 1
    return runs


def parse_table(path: Path) -> tuple[int | None, list[str], list[list[str]]]:
    """解析词库定宽表 → (declared, columns, rows)。

    - 列边界 = 表头列名的右缘（与 keyword_utils.parse_wordlib_table 同规则）；
    - 末列取「自本列起至行尾」，故行尾溢出内容不丢（旧文件 shudi 备注曾因此被截）。
    """
    lines = path.read_text(encoding="utf-8-sig").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) < 3:
        raise ValueError(f"词库文件过短: {path.name}")
    m = re.search(r"\d+", lines[0])
    declared = int(m.group(0)) if m else None

    runs = _content_runs(lines[2])
    columns = [lines[2][s - 1:e] for s, e in runs]
    edges = [e for _, e in runs]

    rows = []
    for ln in lines[3:]:
        if not ln.strip():
            continue
        vals = []
        for i, _name in enumerate(columns):
            prev = edges[i - 1] if i > 0 else 0
            cell = ln[prev:] if i == len(columns) - 1 else ln[prev:edges[i]]
            vals.append(cell.strip())
        rows.append(vals)
    return declared, columns, rows


def _split_tier_note(value: str) -> tuple[str, str]:
    """把粘连的「判定档位+备注」拆成两列（shudi 旧表头兼容）。"""
    for t in _TIERS:
        if value.startswith(t):
            return t, value[len(t):].strip()
    return "", value.strip()


def render_table(columns: list[str], rows: list[list[str]]) -> str:
    """按定宽规则生成词库 txt（值右对齐到表头列名右缘，列宽足够 → 永不溢出）。"""
    widths = []
    for i, name in enumerate(columns):
        w = len(name)
        for r in rows:
            if i < len(r):
                w = max(w, len(r[i]))
        widths.append(w)

    edges: list[int] = []
    pos = 0
    for i, w in enumerate(widths):
        pos += w + (1 if i > 0 else 0)
        edges.append(pos)

    def line_of(cells: list[str]) -> str:
        buf = [" "] * (edges[-1] + 1)
        for i, c in enumerate(cells):
            if not c:
                continue
            start = edges[i] - len(c)
            for k, ch in enumerate(c):
                buf[start + k] = ch
        return "".join(buf).rstrip()

    out = [f"总词条数：{len(rows)}", "", line_of(columns)]
    out += [line_of(r) for r in rows]
    return "\n".join(out) + "\n"


# ══════════════════════════════════════════════════════════════════════
# 导出：现状 → 真源
# ══════════════════════════════════════════════════════════════════════

def export_wordlibs() -> dict:
    out = {}
    for kind, fn in WORDLIB_FILES.items():
        p = WORDLIB_DIR / fn
        declared, columns, rows = parse_table(p)
        if kind == "shudi" and columns[-1].endswith("备注") and "判定档位" not in columns:
            # 旧表头把「判定档位」「备注」粘成一列 → 恢复为两列
            fixed = []
            for r in rows:
                tier, note = _split_tier_note(r[-1])
                fixed.append(r[:-1] + [tier, note])
            columns = columns[:-1] + ["判定档位", "备注"]
            rows = fixed
        out[kind] = {"file": f"config/word_libs/{fn}", "columns": columns, "rows": rows,
                     "declared": declared}
    return out


def export_themes() -> dict:
    d = yaml.safe_load(THEMES.read_text(encoding="utf-8"))
    items = []
    for t in d.get("themes", []):
        items.append({
            "id": t.get("id"),
            "name": t.get("name"),
            "platforms": list(t.get("platforms") or []),
            "keywords": list(t.get("keywords") or []),
            **({"heat_min": t["heat_min"]} if "heat_min" in t else {}),
            **({"proxy": t["proxy"]} if "proxy" in t else {}),
            "note": (t.get("note") or "").strip(),
        })
    return {"header": _strip_notice(_leading_comment_block(
                THEMES.read_text(encoding="utf-8"))),
            "settings": d.get("settings", {}), "items": items}


def export_topics_and_vocab() -> tuple[dict, dict]:
    """导出报告议题 + 议题共享词表。

    topics.yaml 与 TrendRadar frequency_words.txt 先前各自维护「太原·民生/经济/
    政务/形象」四组词，实测 70 词重复且已漂移（26+21+15+8）。此处把两者**并集**
    收敛为 topic_vocab（议题共享词表），两个消费方此后均从它派生——改词只改一处。
    """
    d = yaml.safe_load(TOPICS.read_text(encoding="utf-8"))
    fq = parse_freq_words(FREQ_WORDS)
    groups = fq["groups"]
    items, vocab = [], {}
    for i, t in enumerate(d.get("topics", [])):
        key = TOPIC_KEYS[i] if i < len(TOPIC_KEYS) else f"议题{i + 1}"
        merged, seen = [], set()
        for w in list(groups[i]["any"] if i < len(groups) else []) + list(t.get("match_any") or []):
            if w and w not in seen:
                seen.add(w)
                merged.append(w)
        vocab[key] = merged
        items.append({
            "name": t.get("name"),
            "vocab": key,
            "required_any": list(t.get("required_any") or []),
            "priority": t.get("priority", "normal"),
        })
    return {"settings": d.get("settings", {}), "items": items}, vocab


def export_trendradar(vocab_keys: list[str]) -> dict:
    """导出热榜过滤配置；别名以「太原·」开头的组改为引用 topic_vocab。"""
    fq = parse_freq_words(FREQ_WORDS)
    groups, k = [], 0
    for g in fq["groups"]:
        grp = {"alias": g["alias"], "must": list(g.get("must") or [])}
        if g["alias"].startswith("太原·") and k < len(vocab_keys):
            grp["vocab"] = vocab_keys[k]
            k += 1
        else:
            grp["vocab"] = None
            grp["any"] = list(g.get("any") or [])
        if g.get("filters"):
            grp["filters"] = list(g["filters"])
        if g.get("limit"):
            grp["limit"] = g["limit"]
        groups.append(grp)
    return {"global_filter": list(fq["global_filter"]), "groups": groups}


def parse_freq_words(path: Path) -> dict:
    """解析 TrendRadar 频率词文件 → {global_filter: [...], groups: [{alias, must, any, filters, limit, alias_map}]}。

    TrendRadar 语法：+词 必须 / !词 过滤 / @N 限量 / 词 => 别名 / [组名] 分组。
    """
    text = path.read_text(encoding="utf-8")
    global_filter: list[str] = []
    groups: list[dict] = []
    section = None  # None | 'GLOBAL_FILTER' | 'WORD_GROUPS' | alias
    cur: dict | None = None
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip()
            if name == "GLOBAL_FILTER":
                section = "GLOBAL_FILTER"
                cur = None
            elif name == "WORD_GROUPS":
                section = "WORD_GROUPS"
                cur = None
            else:
                section = name
                cur = {"alias": name, "must": [], "any": [], "filters": [],
                       "limit": None, "alias_map": {}}
                groups.append(cur)
            continue
        if section == "GLOBAL_FILTER":
            global_filter.append(line)
            continue
        if section == "WORD_GROUPS" or cur is None:
            continue
        if line.startswith("+"):
            cur["must"].append(line[1:].strip())
        elif line.startswith("!"):
            cur["filters"].append(line[1:].strip())
        elif line.startswith("@"):
            try:
                cur["limit"] = int(line[1:].strip())
            except ValueError:
                pass
        elif "=>" in line:
            w, _, a = line.partition("=>")
            cur["alias_map"][w.strip()] = a.strip()
            cur["any"].append(w.strip())
        else:
            cur["any"].append(line)
    return {"global_filter": global_filter, "groups": groups}


def render_freq_words(src: dict, vocab: dict) -> str:
    L = [
        "# ═══════════════════════════════════════════════════════════════",
        "#            TrendRadar 频率词配置（ai-sentiment 定制）",
        "#                 主题：太原舆情监测",
        "# ═══════════════════════════════════════════════════════════════",
        "# 【生成物】由 scripts/sync_word_sources.py 从 config/word_sources.yaml 派生。",
        "#         请勿手改本文件——改词请改真源后执行：",
        "#           python scripts/sync_word_sources.py apply",
        "#         （[太原·*] 各组的过滤词来自真源 topic_vocab，与 topics.yaml 同源）",
        "# ═══════════════════════════════════════════════════════════════",
        "# 语法速查：",
        "#   +关键词          必须词（同组所有必须词都要命中才算匹配）",
        "#   /正则/           正则匹配（自动忽略大小写）",
        "#   关键词 => 别名   给关键词指定显示别名",
        "#   [组别名]         词组第一行，给整组指定显示名称",
        "#   !关键词          过滤词，匹配则排除该条新闻（仅限当前词组）",
        "#   @数字            限制该词组最多显示多少条",
        "# ═══════════════════════════════════════════════════════════════",
        "",
        "",
        "[GLOBAL_FILTER]",
    ]
    L += list(src.get("global_filter", []))
    L += ["", "", "[WORD_GROUPS]", ""]
    for g in src.get("groups", []):
        key = g.get("vocab")
        any_words = list(vocab.get(key, [])) if key else list(g.get("any") or [])
        L += ["", f"[{g['alias']}]"]
        L += [f"+{w}" for w in g.get("must", [])]
        for w in any_words:
            alias = (g.get("alias_map") or {}).get(w)
            L.append(f"{w} => {alias}" if alias else w)
        L += [f"!{w}" for w in g.get("filters", [])]
        if g.get("limit"):
            L.append(f"@{g['limit']}")
    return "\n".join(L).rstrip() + "\n"


def _strip_notice(text: str) -> str:
    """剥离生成器自带的 NOTICE 注释行（防止二次生成时反复叠加）。"""
    lines = set(THEMES_NOTICE.rstrip("\n").split("\n"))
    return "\n".join(l for l in text.split("\n") if l not in lines)


def render_themes(src: dict, orig_text: str) -> str:
    """抬头注释块优先取真源 header（可编辑），否则回落到磁盘现有抬头。"""
    head = _strip_notice(src.get("header") or _leading_comment_block(orig_text))
    if head and not head.endswith("\n"):
        head += "\n"
    d = {"settings": src.get("settings", {}), "themes": []}
    for it in src.get("items", []):
        t = {"id": it["id"], "name": it["name"], "keywords": list(it.get("keywords") or [])}
        t["platforms"] = list(it.get("platforms") or [])
        if "heat_min" in it:
            t["heat_min"] = it["heat_min"]
        if "proxy" in it:
            t["proxy"] = it["proxy"]
        if it.get("note"):
            t["note"] = it["note"]
        d["themes"].append(t)
    return head + THEMES_NOTICE + yaml.safe_dump(d, allow_unicode=True, sort_keys=False,
                                                 width=4096) + "\n"


TOPICS_HEADER = """\
# 监测主题配置 —— 太原舆情
# 规则：命中 = (必含词任一) 且 (匹配词任一)；match_any 留空则表示只要必含词
#
# 【生成物】由 scripts/sync_word_sources.py 从 config/word_sources.yaml 派生。
#           match_any 来自真源 topic_vocab（与 TrendRadar 热榜过滤词同源，
#           原先两处各写一遍、70 词重复且已漂移）。请勿手改本文件——改词请改真源：
#             python scripts/sync_word_sources.py apply
#
# settings 字段含义:
#   city_focus             监测城市
#   platforms              社媒采集平台（MediaCrawler --platform 短名；
#                          tt=今日头条走自带无登录搜索 pipeline/toutiao.py）
#   morning_top_n          晨报全网热点：另附全网 TOP N（不受关键词限制）
#   max_posts_per_topic    晚报每个主题最多分析帖子数
#   max_comments_per_post  每帖最多评论数（评论端点最易触发 461，2026-08-29 30→10）
#   negative_threshold     负面预警概率阈值（负面概率 ≥ 该值 且 热度 ≥ heat_min 才告警）
#   heat_min               负面预警热度下限
"""

THEMES_NOTICE = """\
# 【生成物】keywords 由 scripts/sync_word_sources.py 从 config/word_sources.yaml
#          的 themes 段派生。改词请改真源后执行 apply，请勿手改本文件的 keywords。
"""


def render_topics(src: dict, vocab: dict, orig_text: str) -> str:
    d = {"topics": [], "settings": src.get("settings", {})}
    for it in src.get("items", []):
        key = it.get("vocab")
        match_any = list(vocab.get(key, [])) if key else list(it.get("match_any") or [])
        d["topics"].append({
            "name": it["name"],
            "required_any": list(it.get("required_any") or []),
            "match_any": match_any,
            "priority": it.get("priority", "normal"),
        })
    return TOPICS_HEADER + yaml.safe_dump(d, allow_unicode=True, sort_keys=False, width=4096) + "\n"


def _leading_comment_block(text: str) -> str:
    """取文件开头的连续注释/空行块（保留人类可读的说明性抬头）。"""
    out = []
    for ln in text.split("\n"):
        if ln.strip().startswith("#") or not ln.strip():
            out.append(ln)
        else:
            break
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n" if out else ""


# ══════════════════════════════════════════════════════════════════════
# 真源读写
# ══════════════════════════════════════════════════════════════════════

class FlowList(list):
    """YAML 中以单行流式列表输出（词库表格行紧凑可读）。"""


def _dump_yaml(obj) -> str:
    yaml.add_representer(
        FlowList,
        lambda dumper, data: dumper.represent_sequence(
            "tag:yaml.org,2002:seq", data, flow_style=True),
        Dumper=yaml.SafeDumper)
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=4096,
                          default_flow_style=False)


def build_sources() -> dict:
    wl = export_wordlibs()
    for k in wl:
        wl[k]["rows"] = [FlowList(r) for r in wl[k]["rows"]]
    th = export_themes()
    tp, vocab = export_topics_and_vocab()
    tr = export_trendradar(list(vocab.keys()))
    return {
        "meta": {
            "version": 1,
            "updated": "2026-09-15",
            "note": "太原舆情监测 词库唯一真源。#4 词库真源收敛（2026-09-15）。"
                    "改词只改本文件，然后运行: python scripts/sync_word_sources.py apply",
            "generated_by": "scripts/sync_word_sources.py",
            "derived_files": [
                "config/word_libs/*.txt",
                "config/themes.yaml",
                "config/topics.yaml",
                "vendor/TrendRadar/config/frequency_words.txt",
            ],
            "not_derived": [
                "vendor/MediaCrawler/config/base_config.py KEYWORDS（vendor 只读 fallback，"
                "pipeline 恒以 --keywords 覆盖；改动会加重补丁维护成本，故只登记不生成）",
            ],
            "topic_vocab_note": "topic_vocab = 各议题的共享词表；topics 与 trendradar 组"
                                "均引用它（原来两处各写一遍，70 词重复且已漂移）。"
                                "改议题词只改 topic_vocab。",
        },
        "wordlibs": wl,
        "themes": th,
        "topic_vocab": vocab,
        "topics": tp,
        "trendradar": tr,
    }


def load_sources() -> dict:
    return yaml.safe_load(SOURCES.read_text(encoding="utf-8"))


# ══════════════════════════════════════════════════════════════════════
# 生成产物 + 功能契约校验
# ══════════════════════════════════════════════════════════════════════

def render_all(src: dict) -> dict[str, str]:
    """真源 → {相对路径: 文本}。"""
    out: dict[str, str] = {}
    for kind, fn in WORDLIB_FILES.items():
        spec = src["wordlibs"][kind]
        out[f"config/word_libs/{fn}"] = render_table(
            list(spec["columns"]), [list(r) for r in spec["rows"]])
    vocab = src.get("topic_vocab", {})
    out["config/themes.yaml"] = render_themes(src["themes"], THEMES.read_text(encoding="utf-8"))
    out["config/topics.yaml"] = render_topics(src["topics"], vocab,
                                              TOPICS.read_text(encoding="utf-8"))
    out["vendor/TrendRadar/config/frequency_words.txt"] = render_freq_words(src["trendradar"], vocab)
    return out


# —— 功能契约（用于证明「生成物 ≡ 现状」） ——

def _contract_wordlib(kind: str, columns: list[str], rows: list[list[str]]) -> list[dict]:
    """词库功能契约 = 依赖列的元组集合。

    注意 shudi：契约**不含** 判定档位/备注 —— 旧表头把这两列粘成一列导致
    判定档位恒读空，新格式分列后该列恢复可读，属**有意的修复**；
    其语义等价由 _shudi_tiers_contract() 单独证明。
    """
    idx = {c: i for i, c in enumerate(columns)}

    def g(r, name):
        i = idx.get(name)
        return (r[i] if i is not None and i < len(r) else "").strip()

    if kind == "shudi":
        keys = ["关键词", "子类", "词类型", "对应标准词", "匹配逻辑"]
    elif kind == "scene":
        keys = ["关键词", "场景分类", "词类型", "对应标准词", "备注"]
    elif kind == "neg":
        keys = ["关键词", "词类", "词类型", "对应标准词", "含义/备注"]
    elif kind == "hot":
        keys = ["关键词", "主题分类", "词类型", "对应标准词", "备注"]
    else:
        keys = ["分类标签", "用途说明"]
    return [tuple(g(r, k) for k in keys) for r in rows]


def _shudi_tiers_contract(columns: list[str], rows: list[list[str]]) -> dict:
    """属地判定档位集合（用生产同一份纯函数 derive_shudi_tiers 推导）。"""
    sys.path.insert(0, str(ROOT / "pipeline"))
    from crawl_common import derive_shudi_tiers  # noqa: E402
    idx = {c: i for i, c in enumerate(columns)}

    def g(r, name):
        i = idx.get(name)
        return (r[i] if i is not None and i < len(r) else "").strip()

    entries = [{"word": g(r, "关键词"), "category": g(r, "子类"),
                "word_type": g(r, "词类型"), "match_logic": g(r, "匹配逻辑"),
                "judgment_tier": g(r, "判定档位")} for r in rows]
    return derive_shudi_tiers(entries)


def _norm_note(o):
    """比较前归一化 note 字段（旧文件 `>` 折叠块 scalar 带尾换行，语义无关）。"""
    if isinstance(o, dict):
        return {k: (v.strip() if k == "note" and isinstance(v, str) else _norm_note(v))
                for k, v in o.items()}
    if isinstance(o, list):
        return [_norm_note(x) for x in o]
    return o


def verify(src: dict, generated: dict[str, str]) -> tuple[list[str], list[str]]:
    """生成物 vs 磁盘现状功能契约比较。

    返回 (problems, notes)：
      problems —— 阻断性差异（丢词、改语义、结构变化），apply 拒绝落盘；
      notes    —— 已知的**有意并集收敛**（topic_vocab 把 topics 与热榜过滤词表的
                  重复词合并为一份；各消费方只增词、不丢词），apply 照常落盘并打印。
    """
    problems: list[str] = []
    notes: list[str] = []

    # 1) 词库 txt
    for kind, fn in WORDLIB_FILES.items():
        rel = f"config/word_libs/{fn}"
        old_declared, old_cols, old_rows = parse_table(ROOT / rel)
        new_declared, new_cols, new_rows = parse_table_text(generated[rel])
        if old_declared != new_declared:
            problems.append(f"{rel}: 声明词条数 {old_declared} → {new_declared}")
        old_c = _contract_wordlib(kind, old_cols, old_rows)
        new_c = _contract_wordlib(kind, new_cols, new_rows)
        if old_c != new_c:
            n = sum(1 for a, b in zip(old_c, new_c) if a != b) + abs(len(old_c) - len(new_c))
            problems.append(f"{rel}: 功能契约不一致（{n} 行差异，共 {len(old_c)}→{len(new_c)}）")
            for a, b in list(zip(old_c, new_c)):
                if a != b:
                    problems.append(f"    旧={a}\n    新={b}")
                    break
        if kind == "shudi":
            old_t = _shudi_tiers_contract(old_cols, old_rows)
            new_t = _shudi_tiers_contract(new_cols, new_rows)
            for k in old_t:
                if old_t[k] != new_t[k]:
                    problems.append(
                        f"{rel}: 属地判定档位 '{k}' 集合变化 "
                        f"（旧 {len(old_t[k])} → 新 {len(new_t[k])}）："
                        f"仅新={sorted(new_t[k] - old_t[k])[:8]} "
                        f"仅旧={sorted(old_t[k] - new_t[k])[:8]}")

    # 2) themes.yaml —— 严格等价
    old_th = _norm_note(yaml.safe_load(THEMES.read_text(encoding="utf-8")))
    new_th = _norm_note(yaml.safe_load(generated["config/themes.yaml"]))
    if old_th != new_th:
        problems.append(f"config/themes.yaml: YAML 解析结果不一致\n    旧={old_th}\n    新={new_th}")

    # 3) topics.yaml —— settings/name/required_any/priority 严格；match_any 允许并集扩容
    old_tp = yaml.safe_load(TOPICS.read_text(encoding="utf-8"))
    new_tp = yaml.safe_load(generated["config/topics.yaml"])
    if old_tp.get("settings") != new_tp.get("settings"):
        problems.append(f"config/topics.yaml: settings 变化\n"
                        f"    旧={old_tp.get('settings')}\n    新={new_tp.get('settings')}")
    for o, n in zip(old_tp.get("topics", []), new_tp.get("topics", [])):
        for k in ("name", "required_any", "priority"):
            if o.get(k) != n.get(k):
                problems.append(f"config/topics.yaml: '{o.get('name')}' 字段 {k} 变化"
                                f"（{o.get(k)} → {n.get(k)}）")
        om, nm = set(o.get("match_any") or []), set(n.get("match_any") or [])
        if om - nm:
            problems.append(f"config/topics.yaml: '{o.get('name')}' match_any 丢词 {sorted(om - nm)}")
        elif nm - om:
            notes.append(f"config/topics.yaml: '{o.get('name')}' match_any 并入共享词表，"
                         f"新增 {len(nm - om)} 词 {sorted(nm - om)}")

    # 4) frequency_words.txt —— must/filters/limit/组序 严格；any 允许并集扩容
    old_f = parse_freq_words(FREQ_WORDS)
    new_f = parse_freq_words_text(generated["vendor/TrendRadar/config/frequency_words.txt"])
    if sorted(old_f.get("global_filter", [])) != sorted(new_f.get("global_filter", [])):
        problems.append("frequency_words.txt: GLOBAL_FILTER 变化")
    og, ng = old_f.get("groups", []), new_f.get("groups", [])
    if [g["alias"] for g in og] != [g["alias"] for g in ng]:
        problems.append("frequency_words.txt: 分组或顺序变化")
    for a, b in zip(og, ng):
        for k in ("must", "filters"):
            if sorted(a.get(k) or []) != sorted(b.get(k) or []):
                problems.append(f"frequency_words.txt [{a['alias']}]: {k} 变化"
                                f"（{a.get(k)} → {b.get(k)}）")
        if a.get("limit") != b.get("limit"):
            problems.append(f"frequency_words.txt [{a['alias']}]: limit 变化"
                            f"（{a.get('limit')} → {b.get('limit')}）")
        oa, na = set(a.get("any") or []), set(b.get("any") or [])
        if oa - na:
            problems.append(f"frequency_words.txt [{a['alias']}]: any 丢词 {sorted(oa - na)}")
        elif na - oa:
            notes.append(f"frequency_words.txt [{a['alias']}]: 并入共享词表，"
                         f"新增 {len(na - oa)} 词 {sorted(na - oa)}")
    return problems, notes


def parse_table_text(text: str) -> tuple[int | None, list[str], list[list[str]]]:
    tmp = ROOT / "logs" / "_wordlib_probe.txt"
    tmp.write_text(text, encoding="utf-8")
    try:
        return parse_table(tmp)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def parse_freq_words_text(text: str) -> dict:
    tmp = ROOT / "logs" / "_freq_probe.txt"
    tmp.write_text(text, encoding="utf-8")
    try:
        return parse_freq_words(tmp)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


# ══════════════════════════════════════════════════════════════════════
# 命令
# ══════════════════════════════════════════════════════════════════════

def cmd_export() -> int:
    src = build_sources()
    body = _dump_yaml(src)
    header = (
        "# ═══════════════════════════════════════════════════════════════\n"
        "#  太原舆情监测 —— 词库唯一真源（#4 词库真源收敛，2026-09-15）\n"
        "# ═══════════════════════════════════════════════════════════════\n"
        "#  改词只改本文件，然后：\n"
        "#    python scripts/sync_word_sources.py apply   # 派生到各消费文件\n"
        "#    python scripts/sync_word_sources.py check   # 检测漂移（不改文件）\n"
        "#    python scripts/sync_word_sources.py drift   # 跨消费方词表重叠报告\n"
        "#\n"
        "#  各段对应消费文件见 meta.derived_files。\n"
        "# ═══════════════════════════════════════════════════════════════\n"
    )
    SOURCES.write_text(header + body, encoding="utf-8")
    n_total = sum(len(v["rows"]) for v in src["wordlibs"].values())
    print(f"[export] 已写入 {SOURCES.relative_to(ROOT)}")
    for k, v in src["wordlibs"].items():
        print(f"    wordlibs.{k}: {len(v['rows'])} 词")
    print(f"    合计词库 {n_total} 词")
    print(f"    themes: {len(src['themes']['items'])} 主题；"
          f"topics: {len(src['topics']['items'])} 议题；"
          f"trendradar 组: {len(src['trendradar']['groups'])}")
    return 0


def cmd_check() -> int:
    if not SOURCES.exists():
        print(f"[check] 真源不存在：{SOURCES}（先跑 export）")
        return 2
    src = load_sources()
    generated = render_all(src)
    drift = []
    for rel, text in generated.items():
        cur = (ROOT / rel)
        if not cur.exists():
            drift.append(f"{rel}: 文件不存在")
        elif cur.read_text(encoding="utf-8") != text:
            drift.append(f"{rel}: 与真源派生结果不一致")
    if drift:
        print("[check] ✗ 检测到漂移（消费文件被手改或真源未 apply）：")
        for d in drift:
            print("   -", d)
        print("   修复：python scripts/sync_word_sources.py apply")
        return 1
    print("[check] ✓ 全部消费文件与真源一致")
    return 0


def cmd_apply(force: bool = False) -> int:
    src = load_sources()
    generated = render_all(src)
    problems, notes = verify(src, generated)
    if problems:
        if not force:
            print("[apply] ✗ 自校验失败，未落盘（生成物与现状功能契约不一致）：")
            for p in problems:
                print("   -", p)
            print("   有意改词/改库？用 --force 落盘（校验差异降级为警告打印）：")
            print("     python scripts/sync_word_sources.py apply --force")
            return 1
        print("[apply] ⚠ --force：自校验差异降级为警告（有意变更），仍落盘：")
        for p in problems:
            print("   -", p)
    if notes:
        print("[apply] ℹ 有意并集收敛（只增词、不丢词，可安全落盘）：")
        for n in notes:
            print("   -", n)
    changed = []
    for rel, text in generated.items():
        p = ROOT / rel
        old = p.read_text(encoding="utf-8") if p.exists() else None
        if old != text:
            p.write_text(text, encoding="utf-8")
            changed.append(rel)
    print(f"[apply] ✓ 自校验通过，已写入 {len(changed)} 个文件"
          f"（与现状无差异的未改动）")
    for c in changed:
        print("   -", c)
    return 0


def cmd_drift() -> int:
    """跨消费方词表重叠报告（只读，提示性）。

    收敛后 topics 与 trendradar 的 4 个议题共用 topic_vocab（重叠恒 100%，不再列出），
    本报告聚焦**仍然存在的跨维度重复**：themes(T1–T4) ↔ topic_vocab ↔ 打标词库。
    """
    src = load_sources()
    vocab = src.get("topic_vocab", {})
    th_words = {f"themes.{it['id']}({it['name']})": list(it.get("keywords") or [])
                for it in src["themes"]["items"]}
    tv_words = {f"topic_vocab.{k}": list(v) for k, v in vocab.items()}
    tr_extra = {f"trendradar.{g['alias']}": list(g.get("any") or [])
                for g in src["trendradar"]["groups"] if not g.get("vocab")}

    hot_words = {r[0] for r in src["wordlibs"]["hot"]["rows"]}
    scene_words = {r[0] for r in src["wordlibs"]["scene"]["rows"]}

    print("=" * 78)
    print("词库真源收敛状态")
    print("=" * 78)
    print("  ✓ topics.yaml 的 match_any  ←  topic_vocab（共享词表）")
    print("  ✓ frequency_words.txt 的 [太原·*] 过滤词  ←  topic_vocab（同一份）")
    print(f"  → 4 个议题各 1 份定义，取代原先 70 词重复维护（26+21+15+8）")
    print()

    print("=" * 78)
    print("仍然存在的跨维度重复（提示性，供判断是否进一步收敛）")
    print("=" * 78)
    pools = {**th_words, **tv_words, **tr_extra}
    names = list(pools)
    found = False
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            inter = sorted(set(pools[names[i]]) & set(pools[names[j]]))
            if len(inter) >= 3:
                found = True
                print(f"\n▸ {names[i]}  ∩  {names[j]}   ({len(inter)} 词)")
                print("   ", "、".join(inter))
    if not found:
        print("  （无 ≥3 词的跨维度重复）")

    print("\n" + "=" * 78)
    print("各池规模")
    print("=" * 78)
    for n in names:
        print(f"   {n:<34} {len(pools[n])}")

    print("\n" + "=" * 78)
    print("与运行时打标词库的关系（同词出现在打标库 = 同一语义维护了两遍）")
    print("=" * 78)
    for n in names:
        w = set(pools[n])
        tag = []
        if w & hot_words:
            tag.append(f"hot词库∩{len(w & hot_words)}")
        if w & scene_words:
            tag.append(f"scene词库∩{len(w & scene_words)}")
        print(f"   {n:<34} {'、'.join(tag) if tag else '-'}")
    return 0


def cmd_show() -> int:
    src = load_sources()
    print(f"真源: {SOURCES}")
    print("派生文件:")
    for d in src["meta"]["derived_files"]:
        print("   -", d)
    print("非派生（仅登记）:")
    for d in src["meta"]["not_derived"]:
        print("   -", d)
    print()
    for k, v in src["wordlibs"].items():
        print(f"wordlibs.{k:<10} {len(v['rows']):>4} 词   {v['file']}")
    print(f"themes       {len(src['themes']['items']):>4} 主题")
    for it in src["themes"]["items"]:
        print(f"    {it['id']} {it['name']:<12} keywords={len(it.get('keywords') or [])} "
              f"platforms={it.get('platforms')}")
    print(f"topics       {len(src['topics']['items']):>4} 议题（match_any ← topic_vocab）")
    for it in src["topics"]["items"]:
        key = it.get("vocab")
        print(f"    {it['name']:<22} vocab={key} "
              f"词数={len(src.get('topic_vocab', {}).get(key, []))}")
    print(f"topic_vocab  {len(src.get('topic_vocab', {})):>4} 组（共享词表）")
    for k, v in src.get("topic_vocab", {}).items():
        print(f"    {k:<22} {len(v)} 词")
    print(f"trendradar   {len(src['trendradar']['groups']):>4} 组")
    for g in src["trendradar"]["groups"]:
        n = len(src.get("topic_vocab", {}).get(g.get("vocab"), [])) if g.get("vocab") \
            else len(g.get("any") or [])
        print(f"    [{g['alias']}] must={len(g.get('must') or [])} "
              f"any={n} vocab={g.get('vocab')} limit={g.get('limit')}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="词库唯一真源同步工具")
    ap.add_argument("cmd", choices=["export", "check", "apply", "drift", "show"])
    ap.add_argument("--force", action="store_true",
                    help="apply 时跳过功能契约硬阻断（有意改词用；差异仍打印为警告）")
    args = ap.parse_args(argv)
    return {"export": cmd_export, "check": cmd_check,
            "apply": lambda: cmd_apply(force=args.force),
            "drift": cmd_drift, "show": cmd_show}[args.cmd]()


if __name__ == "__main__":
    sys.exit(main())
