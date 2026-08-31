# coding=utf-8
"""
关键词处理工具库
- 拼音缩写三形态扩展（全小写/全大写/首字母大写）
- 数字双版本扩展（阿拉伯数字 <-> 中文数字）
- 谐音变体归一化
"""
import re
from pathlib import Path
from typing import Dict, List, Set


# 中文数字映射
CHINESE_NUMBERS = {
    '0': '零', '1': '一', '2': '二', '3': '三', '4': '四',
    '5': '五', '6': '六', '7': '七', '8': '八', '9': '九',
    '10': '十', '11': '十一', '12': '十二', '13': '十三', '14': '十四',
    '15': '十五', '16': '十六', '17': '十七', '18': '十八', '19': '十九',
    '20': '二十', '30': '三十', '40': '四十', '50': '五十',
    '100': '一百', '1000': '一千', '10000': '一万',
}

# 反向映射（中文数字 -> 阿拉伯数字）
CHINESE_TO_ARABIC = {v: k for k, v in CHINESE_NUMBERS.items()}


def expand_pinyin_abbr(word: str) -> List[str]:
    """
    对拼音缩写进行三形态扩展：全小写、全大写、首字母大写
    
    例：wtm -> ['wtm', 'WTM', 'Wtm']
    
    Args:
        word: 拼音缩写词
        
    Returns:
        三种形态的列表
    """
    # 只处理纯字母的拼音缩写
    if not re.match(r'^[a-zA-Z]+$', word):
        return [word]
    
    lower = word.lower()
    upper = word.upper()
    # 首字母大写，其余小写
    title = lower[0].upper() + lower[1:] if lower else lower
    
    # 去重并保持顺序
    result = []
    seen = set()
    for w in [lower, upper, title]:
        if w not in seen:
            seen.add(w)
            result.append(w)
    
    return result


def _is_pinyin_abbr(word: str) -> bool:
    """判断是否是拼音缩写（纯字母且长度<=5，一般是拼音缩写）"""
    if not re.match(r'^[a-zA-Z]+$', word):
        return False
    return len(word) <= 6  # 拼音缩写一般不超过6个字母


def expand_number_variants(word: str) -> List[str]:
    """
    对含数字的词进行双版本扩展：阿拉伯数字版本 + 中文数字版本
    
    例："地铁1号线" -> ["地铁1号线", "地铁一号线"]
        "三号线" -> ["三号线", "3号线"]
    
    Args:
        word: 待扩展的词
        
    Returns:
        双版本列表
    """
    result = [word]
    
    # 阿拉伯数字 -> 中文数字
    def replace_arabic_to_chinese(match):
        num = match.group(0)
        if num in CHINESE_NUMBERS:
            return CHINESE_NUMBERS[num]
        # 多位数的简单处理（逐位转）
        return ''.join([CHINESE_NUMBERS.get(d, d) for d in num])
    
    chinese_version = re.sub(r'\d+', replace_arabic_to_chinese, word)
    if chinese_version != word and chinese_version not in result:
        result.append(chinese_version)
    
    # 中文数字 -> 阿拉伯数字
    def replace_chinese_to_arabic(match):
        cn = match.group(0)
        if cn in CHINESE_TO_ARABIC:
            return CHINESE_TO_ARABIC[cn]
        return cn  # 不认识的保持原样
    
    arabic_version = re.sub(
        r'[零一二三四五六七八九十百千万]+',
        replace_chinese_to_arabic,
        word
    )
    if arabic_version != word and arabic_version not in result:
        result.append(arabic_version)
    
    return result


def expand_word_full(word: str) -> List[str]:
    """
    对单个词进行完整扩展：
    1. 如果是拼音缩写，生成三形态
    2. 如果含数字，生成阿拉伯/中文双版本
    3. 组合所有扩展结果
    
    Args:
        word: 原始词
        
    Returns:
        所有扩展形态的去重列表
    """
    # 第一步：数字扩展
    number_variants = expand_number_variants(word)
    
    # 第二步：拼音缩写扩展（对每个数字变体再做拼音扩展）
    all_variants: List[str] = []
    seen: Set[str] = set()
    
    for variant in number_variants:
        if _is_pinyin_abbr(variant):
            for pinyin_form in expand_pinyin_abbr(variant):
                if pinyin_form not in seen:
                    seen.add(pinyin_form)
                    all_variants.append(pinyin_form)
        else:
            if variant not in seen:
                seen.add(variant)
                all_variants.append(variant)
    
    return all_variants


def expand_word_list(words: List[str]) -> List[Dict[str, str]]:
    """
    批量扩展词列表
    
    Args:
        words: 原始词列表
        
    Returns:
        扩展后的词列表，每项包含：
        - word: 扩展后的词
        - standard_word: 对应的标准词（用于归一化统计）
    """
    result = []
    for word in words:
        expanded = expand_word_full(word)
        for expanded_word in expanded:
            result.append({
                "word": expanded_word,
                "standard_word": word,  # 原始词作为标准词，统计时归一
            })
    return result


def normalize_to_standard(word: str, word_list: List[Dict[str, str]]) -> str:
    """
    将任意变体词归一化为标准词
    
    Args:
        word: 待归一化的词
        word_list: 扩展后的词列表（由 expand_word_list 生成）
        
    Returns:
        标准词
    """
    for item in word_list:
        if word.lower() == item["word"].lower():
            return item["standard_word"]
    return word  # 没找到就返回原词


# ---------------------------------------------------------------------------
# 词库 txt 文件解析（权威来源：docs/archive/ 下「太原舆情系统爬取配置方案」xlsx）
#
# 文件结构（config/word_libs/ 5 个词库文件，运行时唯一真源）：
#   第 1 行：总词条数：N
#   第 2 行：空行
#   第 3 行：表头（序号/子类/关键词/词类型/对应标准词/...）
#   第 4 行起：数据行
#
# 列对齐规则（探针实测）：定字符宽、右对齐——每列值都结束于表头列的右缘
# （0-based 切片 [上一列右缘 : 本列右缘]），值过长时向左溢出、绝不截断。
# 因此按「表头右缘」切行，而不是按表头起始位置切。
#
# 词库已在 xlsx 层面把全部变体落实为独立行（拼音三形态、数字双版本、
# 错字/谐音变体各占一行，词类型列标注变体性质），load_wordlist 的返回
# 可直接作 MediaCrawler --keywords（逗号拼接、OR 全量抓取），无需再扩展。
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent

# kind -> 词库文件名
WORDLIB_FILES = {
    "shudi": "属地兜底词库.txt",            # 属地兜底（抓取层，109 词，OR 全量抓取）
    "scene": "负面预警场景词库.txt",        # 负面预警场景词（AND 左侧，148 词）
    "neg": "负面信号词库.txt",              # 负面预警信号词（AND 右侧，160 词）
    "hot": "热点主题词库.txt",              # 热点主题打标（应用层，109 词）
    "category": "内容分类标签库.txt",       # 内容分类打标（应用层，21 标签）
}

# kind -> 表头列名映射（各文件表头列名不同；负面信号库最后两列互换）
WORDLIB_COLUMNS = {
    "shudi": {"category": "子类", "word": "关键词", "word_type": "词类型",
              "standard_word": "对应标准词", "match_logic": "匹配逻辑",
              "judgment_tier": "判定档位", "note": "备注"},
    "scene": {"category": "场景分类", "word": "关键词", "word_type": "词类型",
              "standard_word": "对应标准词", "note": "备注"},
    "neg": {"category": "词类", "word": "关键词", "word_type": "词类型",
            "standard_word": "对应标准词", "note": "含义/备注"},
    "hot": {"category": "主题分类", "word": "关键词", "word_type": "词类型",
            "standard_word": "对应标准词", "note": "备注"},
    "category": {"word": "分类标签", "note": "用途说明"},
}

_WORDLIB_CACHE: Dict[str, List[Dict[str, str]]] = {}


def _content_runs(line: str):
    """行内最大连续非空格 run -> [(start, end)]，1-based 闭区间。"""
    runs = []
    i = 0
    while i < len(line):
        if line[i] != ' ':
            j = i
            while j < len(line) and line[j] != ' ':
                j += 1
            runs.append((i + 1, j))
            i = j
        else:
            i += 1
    return runs


def parse_wordlib_table(path):
    """
    解析词库 txt 表（右对齐定字符宽列）。

    返回 (declared, header, rows)：
        declared: 第 1 行「总词条数：N」的 N（int；无则 None）
        header:   表头列名（顺序）
        rows:     dict 列表 {列名: 值}，Excel 空单元格（NaN）已转为空串
    """
    path = Path(path)
    lines = path.read_text(encoding='utf-8').split('\n')
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) < 4:
        raise ValueError(f"词库文件过短: {path.name}")

    m = re.search(r'\d+', lines[0])
    declared = int(m.group(0)) if m else None

    header_runs = _content_runs(lines[2])
    header = [lines[2][s - 1:e] for s, e in header_runs]
    edges = [e for _, e in header_runs]

    rows = []
    for ln in lines[3:]:
        if not ln.strip():
            continue
        prev = 0
        row = {}
        for name, edge in zip(header, edges):
            row[name] = ln[prev:edge].strip()
            prev = edge
        for k in row:
            if row[k] == 'NaN':
                row[k] = ''
        rows.append(row)
    return declared, header, rows


def load_wordlib(kind: str) -> List[Dict[str, str]]:
    """
    加载单个词库（带缓存），返回结构化条目列表。

    kind: "shudi" | "scene" | "neg" | "hot" | "category"
    entry: {word, standard_word, category, word_type, judgment_tier?, note}
      - judgment_tier（仅 shudi 词库有）：判定档位（强 / 专属 / 需伴随）
      - 内容分类词库：word = 分类标签（标签即词），standard_word = word
      - 解析行数与声明行数不一致时抛 ValueError
    """
    if kind not in WORDLIB_FILES:
        raise ValueError(f"未知词库 kind: {kind!r}，可选: {sorted(WORDLIB_FILES)}")
    if kind in _WORDLIB_CACHE:
        return _WORDLIB_CACHE[kind]

    path = _REPO_ROOT / "config" / "word_libs" / WORDLIB_FILES[kind]
    declared, _header, rows = parse_wordlib_table(path)
    c = WORDLIB_COLUMNS[kind]

    def cell(row, name):
        return (row.get(name) or '').strip() if name else ''

    entries = []
    for row in rows:
        word = cell(row, c['word'])
        if not word:
            continue
        std = cell(row, c.get('standard_word', '')) or word
        entries.append({
            'word': word,
            'standard_word': std,
            'category': cell(row, c.get('category', '')),
            'word_type': cell(row, c.get('word_type', '')),
            'match_logic': cell(row, c.get('match_logic', '')),
            'judgment_tier': cell(row, c.get('judgment_tier', '')),
            'note': cell(row, c.get('note', '')),
        })
    if declared is not None and len(entries) != declared:
        raise ValueError(f"词库 {path.name}: 解析 {len(entries)} 条 ≠ 声明 {declared} 条")
    _WORDLIB_CACHE[kind] = entries
    return entries


def load_wordlist(kind: str) -> List[str]:
    """
    词库词表（按文件顺序、去重）。

    全部变体已在词库中落实为独立行（见模块 docstring），返回列表可直接
    传给 MediaCrawler --keywords（逗号拼接、OR 全量抓取）。
    """
    seen, out = set(), []
    for e in load_wordlib(kind):
        if e['word'] not in seen:
            seen.add(e['word'])
            out.append(e['word'])
    return out


def load_all_wordlibs():
    """全部 5 个词库 {kind: entries}。"""
    return {k: load_wordlib(k) for k in WORDLIB_FILES}


if __name__ == "__main__":
    # 测试
    print("=== 拼音缩写扩展测试 ===")
    print(f"wtm -> {expand_pinyin_abbr('wtm')}")
    print(f"WTM -> {expand_pinyin_abbr('WTM')}")
    
    print("\n=== 数字扩展测试 ===")
    print(f"地铁1号线 -> {expand_number_variants('地铁1号线')}")
    print(f"三号线 -> {expand_number_variants('三号线')}")
    print(f"2中 -> {expand_number_variants('2中')}")
    
    print("\n=== 完整扩展测试 ===")
    print(f"wtm -> {expand_word_full('wtm')}")
    print(f"地铁1号线 -> {expand_word_full('地铁1号线')}")
    print(f"太原 -> {expand_word_full('太原')}")
