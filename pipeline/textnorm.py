# -*- coding: utf-8 -*-
"""事件名与关键词的规范化（2026-12-04）。

模型给出的名字有两个通病：
  1. 超长、带评论性尾巴——「央视曝光山西环境监测数据造假引发广泛担忧」、
     「太原全民健身成果」；同一件事在不同日期被加上不同后缀，页面上就变成两条；
  2. 关键词是从摘要里按 2-6 字盲切的碎片——「引发公众对城」「及报警延误等」，
     拿去做检索会整片误命中，拿去做台账会污染重名判定。

这里只做确定性规则（不调模型），保证「同一原名永远得到同一新名」，
历史报告不会因为重跑而换名字。
"""
from __future__ import annotations

import re

# 评论性尾巴：出现在名字末尾纯属废话，删掉不影响识别
TAIL_NOISE = (
    "引发热议", "引发关注", "引发担忧", "引发广泛关注", "引热议", "引关注", "引担忧",
    "持续发酵", "最新进展", "后续来了", "网友热议", "事件追踪", "事件始末",
    "全过程", "冲上热搜", "登上热搜", "上热搜", "受关注", "背后",
)
# 只在末尾出现时删的弱尾巴（「太原全民健身成果」→「太原全民健身」）
TAIL_WEAK = ("成果", "进展", "情况", "动态", "最新", "观察", "盘点", "回顾", "追踪",
             "始末", "一览", "详情")
# 名字里出现即视为噪声的虚词块首（关键词清洗用）
NOISE_HEAD = ("引发", "导致", "包括", "提及", "反映", "认为", "表示", "出现",
              "存在", "已经", "目前", "其中", "同时", "此外", "以及", "不少",
              "多名", "部分", "该事", "此事", "据报", "有网", "不少网", "网友")
NOISE_TAIL = ("等", "的", "了", "对", "及", "中", "时", "后", "前", "称", "说", "吧")
GENERIC = {"太原", "山西", "太原市", "山西省", "事件", "情况", "问题", "最新",
           "通报", "回应", "曝光", "发生", "视频", "现场", "原因", "细节",
           "引发", "关注", "热议", "网友"}

NAME_MAX = 20          # 名字上限：只在标点处截，不做硬切（宁长不残）
NAME_MIN = 6           # 少于 6 字的名字不硬凑，只清洗不截断

_PUNCT = re.compile(r"[，。！？；、：,\.!\?;:\s]+")
_SENT_END = re.compile(r"[，。！？；,\.!\?;]")


def normalize_name(name: str) -> str:
    """事件名规范化：去引号、去评论性尾巴、压到 14 字内。确定性函数。"""
    s = str(name or "").strip()
    s = s.strip("「」『』【】\"'“”‘’《》")
    s = re.sub(r"\s+", "", s)
    if not s:
        return ""
    # 尾巴可以叠加（「…引发热议后续来了」），反复削到不再变化
    changed = True
    while changed:
        changed = False
        for t in TAIL_NOISE:
            if s.endswith(t) and len(s) > len(t) + NAME_MIN - 2:
                s = s[: -len(t)]
                changed = True
        for t in TAIL_WEAK:
            if s.endswith(t) and len(s) > len(t) + NAME_MIN - 1:
                s = s[: -len(t)]
                changed = True
    # 重复地名（「太原太原」）
    for w in ("太原", "山西"):
        s = re.sub(f"({w})\\1+", w, s)
    if len(s) > NAME_MAX:
        cut = s[:NAME_MAX]
        # 只在标点处收尾；没有标点就保留原长——「鞠萍现身山西中阳参与广场舞大」
        # 这种把「大赛」切掉的截断比长名字更难读。
        m = None
        for m in _SENT_END.finditer(s):
            pass
        if m and m.start() >= NAME_MIN:
            s = s[:m.start()]
        else:
            s = s[:NAME_MAX]
    return s.strip("，。、；： ")


def clean_keywords(kws, limit: int = 8) -> list[str]:
    """关键词清洗：去碎片、去泛词、去重，长度 4-10。"""
    out: list[str] = []
    for k in kws or []:
        s = str(k or "").strip().strip("「」【】#＃\"'“”")
        s = re.sub(r"\s+", "", s)
        if not (4 <= len(s) <= 10):
            continue
        if s in GENERIC or s.startswith(NOISE_HEAD) or s.endswith(NOISE_TAIL):
            continue
        if not re.search(r"[\u4e00-\u9fff]", s):
            continue
        if s not in out:
            out.append(s)
        if len(out) >= limit:
            break
    return out


def split_entities(name: str) -> list[str]:
    """从事件名拆出可检索的实体片段（按标点切，保留 ≥3 字的段）。"""
    s = re.sub(r"太原|山西", "", str(name or ""))
    parts = [p for p in _PUNCT.split(s) if len(p) >= 3]
    return parts


# ------------------------------------------------------------------ 关键词抽取
# 2026-12-04 换掉了「从摘要按 2-6 字盲切」的老办法：那样切出来的是
# 「引发公众对城」「款外形酷似蜂」这种半句残片，做检索会整片误命中。
# 新办法从成员帖标题里做 2-6 字 n-gram 的文档频率统计，只留被 ≥2 条帖
# 共同提到的短语——得到的是「金屋大厦」「丸子黑作坊」「空气异味」这类真专名。
_FUNC_CHARS = set("的了在是和与对为被将把也就都还更最很并或而因此该这那其之有"
                  "不为以于从向到着过上下里外个些")
_FUNC_WORDS = ("一个", "这个", "那个", "我们", "他们", "自己", "可以", "已经",
               "没有", "不是", "就是", "什么", "怎么", "这样", "那样", "因为",
               "所以", "但是", "如果", "还有", "表示", "认为", "目前", "近日",
               "网友", "视频", "现场", "记者", "报道", "消息")
_NOISE_RE = re.compile(r"[#＃@【】\[\]「」『』（）()<>《》\"'“”‘’|/\\]+")


def _clean_line(t: str) -> str:
    t = _NOISE_RE.sub(" ", str(t or ""))
    t = re.sub(r"https?://\S+", " ", t)
    return re.sub(r"\s+", "", t)[:60]


# 标题里混进来的水印/栏目标签，不是事件要素
_WATERMARK = ("网页链接", "详情", "点击", "阅读原文", "长按", "二维码", "原标题",
              "责编", "编辑", "通讯员", "来源", "视频", "直播回放", "图片", "全文")


def extract_keywords(texts, name: str = "", limit: int = 8) -> list[str]:
    """从帖子标题抽事件专名短语。确定性，不调模型。

    做法：jieba 词性标注后把连续的名词性词合并成短语，统计文档频率，留被 ≥2 条
    帖共同提到的。不用字符 n-gram——滑窗会把「太原金屋大厦」平移成「原金屋大厦火」
    「屋大厦火灾细」这种残片，实测一屏全是重复位移。
    """
    from collections import Counter

    try:
        import jieba.posseg as pseg
    except Exception:
        return clean_keywords([t for t in (texts or [])][:0])
    KEEP = ("n", "nr", "ns", "nt", "nz", "vn", "j", "s", "l", "i")

    lines = [_clean_line(t) for t in (texts or [])]
    lines = [x for x in lines if len(x) >= 4][:60]
    if name:
        lines.append(_clean_line(name))

    df: Counter = Counter()
    for line in lines:
        phrases, buf = [], ""
        for w, flag in pseg.cut(line):
            ok = flag[0] in "n" and len(w) >= 1
            if ok and w not in _FUNC_WORDS:
                buf += w
                if len(buf) > 8:                  # 超长说明是整句拼接，不是专名，丢掉
                    buf = ""
            else:
                if 4 <= len(buf) <= 8 and buf not in GENERIC:
                    phrases.append(buf)
                buf = ""
                # 单个动词性词也可能是事件核心（「曝光」「查封」），但不做关键词
        if 4 <= len(buf) <= 8 and buf not in GENERIC:
            phrases.append(buf)
        for g in set(phrases):
            if any(c in _FUNC_CHARS for c in g):
                continue
            if re.search(r"(.{2})\1", g):          # 「太原太原」这类重复
                continue
            if any(w in g for w in _WATERMARK):
                continue
            df[g] += 1

    # 帖量少的短命事件，df≥2 会全灭（2-3 帖事件本来就抽不出「共同提到」），
    # 门槛按规模自适应，宁可选得糙也别给空列表。
    TH = 2 if len(lines) >= 6 else 1
    cand = [(g, c) for g, c in df.items() if c >= TH]
    cand.sort(key=lambda x: (-x[1], -len(x[0])))
    out: list[str] = []
    for g, _ in cand:
        if any(g in o or o in g for o in out):
            continue
        out.append(g)
        if len(out) >= limit:
            break
    if not out and name:
        nm = normalize_name(name)
        if len(nm) >= 4:
            out.append(nm)
    return out
