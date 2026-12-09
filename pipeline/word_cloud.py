# coding=utf-8
"""
词云计算（2026-10-28）：当日窗口帖子正文 jieba 分词 → 三层过滤 → 按情感分桶。

为什么不用 wordcloud 库：它依赖 PIL/matplotlib，而渲染端（页面）用字号/颜色
按词频映射即可，md 报告只需 topN 行流——库的位图输出两头都用不上。

口径与晚报一致：
- 窗口 = day 00:00 起（build 时由调用方传入，与报告窗口同源，避免"累计全量
  固化成一朵太原"）；
- 三层过滤：通用停用词 + 属地词（必然出现的背景词，无信息量）+ 平台/交互噪声；
- 三桶：all / neg / pos，负面桶是值班真正会看的那张。

CLI:
    python pipeline/word_cloud.py --day 2026-10-27 --show
    python pipeline/word_cloud.py --day 2026-10-27 --out data/wordcloud.json
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

TOPN = 40          # 每桶保留词数
MIN_LEN = 2        # 中文词最短长度（单字信息量低）
MIN_COUNT = 2      # 出现次数下限（只出现 1 次的多为噪声/错字）

# ---------------- 词表 ----------------

# 内置兜底停用词：config/word_libs/词云停用词.txt 缺失时使用。
# 原则：滤「背景噪声」不滤「观点内容」——太原/网友/转发滤，欠薪/拥堵/投诉留。
_BASE_STOP = {
    # 平台与传播行为
    "视频", "链接", "转发", "评论", "点赞", "关注", "微博", "热搜", "话题",
    "超话", "直播", "抖音", "小红书", "头条", "截图", "原图", "置顶", "主页",
    "网页", "应用", "客户端", "附件", "图文", "全文", "展开", "收起",
    # 通用高频功能词
    "网友", "用户", "有人", "有人吗", "大家", "自己", "我们", "你们", "他们",
    "这个", "那个", "什么", "怎么", "为什么", "怎样", "如何", "可以", "应该",
    "没有", "不是", "就是", "还是", "已经", "现在", "今天", "昨天", "明天",
    "时候", "时间", "地方", "问题", "事情", "东西", "一下", "一直", "一定",
    "感觉", "觉得", "以为", "知道", "看到", "发现", "出现", "发生", "开始",
    "表示", "认为", "指出", "介绍", "发布", "消息", "记者", "报道", "新闻",
    "相关", "人员", "工作", "进行", "通过", "对于", "关于", "由于", "目前",
    "情况", "方面", "内容", "信息", "数据", "方式", "方法", "结果", "原因",
    "现场", "附近", "旁边", "上面", "下面", "里面", "外面", "时候", "地方",
    "一模一样", "网友表示", "网友称", "据报道", "资料显示", "消息称",
    # 官媒稿的排版/署名/版权用语（2026-12-09）：这些词每条官媒稿都有，纯噪声
    "版权所有", "主办", "承办", "协办", "举报", "侵权", "涉企", "专区", "邮编",
    "通讯员", "摄影", "摄像", "供图", "供稿", "撰文", "图片新闻", "责任编辑",
    "掌握", "提供", "推动", "进入", "集中", "场所", "扩容", "驿站", "出行",
    # 公文套话（2026-12-09）：官媒稿与通报的高频填充词，字号再大也读不出事
    "重点", "全面", "持续", "推进", "提升", "覆盖", "统筹", "针对", "完成",
    "启动", "有序", "正式", "核心", "模式", "区域", "机构", "部门", "管理",
    "平台", "企业", "组织", "生活", "活动", "建设", "中心", "服务", "举措",
    "进一步", "扎实", "深入", "切实", "有效",
    # 时间与量词
    "一些", "一点", "一次", "一种", "一条", "一个", "两个", "几个", "多少",
    "第一", "第二", "最后", "然后", "不过", "但是", "可是", "所以", "因此",
    "如果", "虽然", "而且", "并且", "或者", "除了", "之间", "之后", "以前",
    "任何", "可能", "存在", "这种", "那种", "最终", "准备", "只有", "还有",
    "这么", "那么", "非常", "特别", "真的", "确实", "其实", "似乎", "几乎",
    "一样", "一样吗", "一样啊", "而已", "罢了", "总之", "另外", "此外",
}

# 词表文件（缺省时退回内置表）
STOP_FILE = Path(__file__).resolve().parent.parent / "config" / "word_libs" / "词云停用词.txt"

_geo: list[str] | None = None
_stop: set[str] | None = None
_jieba_ready = False


def _load_geo() -> list[str]:
    """属地词表（复用采集侧 shudi_words，~106 词）——必然出现的背景词。"""
    global _geo
    if _geo is None:
        try:
            from crawl_common import shudi_words
            _geo = [w for w in shudi_words() if len(w) >= 2]
        except Exception:
            _geo = ["太原", "山西", "并州", "龙城", "晋源", "迎泽", "小店",
                    "尖草坪", "万柏林", "清徐", "阳曲", "娄烦", "古交"]
    return _geo


def _load_stop() -> set[str]:
    global _stop
    if _stop is None:
        stop = set(_BASE_STOP)
        if STOP_FILE.exists():
            for ln in STOP_FILE.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    stop.add(ln)
        # 属地词并入停用集（词云滤背景，属地判定另有 keep_filter，互不影响）
        stop.update(_load_geo())
        # 省份级背景词：属地词表是太原视角，「山西」单独不在其中，
        # 但对词云它和「太原」一样是必然出现的背景词，必须滤。
        # 「龙城」同理是太原别称，采集侧 shudi_words 只有「龙城大街」没有单称，
        # 也不宜为词云去改采集属地判定口径，这里补滤（2026-11-13，实测词云 27 次）。
        stop.update({"山西", "山西省", "三晋", "龙城"})
        _stop = stop
    return _stop


def _ensure_jieba() -> None:
    """加载 jieba 并注入自定义词，防止领域词被切碎。"""
    global _jieba_ready
    if _jieba_ready:
        return
    import jieba
    # 属地词整词注册（否则「清徐县」会被切成 清徐/县）
    for w in _load_geo():
        jieba.add_word(w, freq=2000)
    # 负面场景词整词注册（欠薪/乱收费/停水 这类复合词易被切开）
    for fn in ("负面信号词库.txt", "负面预警场景词库.txt"):
        p = Path(__file__).resolve().parent.parent / "config" / "word_libs" / fn
        if p.exists():
            for ln in p.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if len(ln) >= 2 and not ln.startswith("#"):
                    jieba.add_word(ln, freq=1000)
    jieba.add_word("晋善晋美", freq=500)   # 文旅口号，防切成两个假词
    _jieba_ready = True


# ---------------- 清洗与分词 ----------------

_RE_URL = re.compile(r"https?://\S+|www\.\S+")
_RE_MENTION = re.compile(r"@\w+")
_RE_HASHTAG = re.compile(r"#([^#\n]{1,40})#")
_RE_EMOJI = re.compile(r"\[[\w\u4e00-\u9fff]{1,8}\]")   # [赞][捂脸] 类表情
_RE_AGE = re.compile(r"(\d+)\s*岁")                     # 74岁学AI → 74 岁 学AI（防切出「岁学」碎片）
_RE_NONWORD = re.compile(r"[\W]+", re.UNICODE)
_RE_CN = re.compile(r"[\u4e00-\u9fff]")

# 官媒稿脚（2026-12-09）：官媒网站直采的正文尾部常带整段版权/举报声明，
# 分词后「版权所有/主办/涉企/侵权/专区」天天上榜，值班看着像热词，实际零信息量。
# 这些段落一定在文末，遇到就整段截断，不做逐词删（删词会留下半句）。
_RE_FOOTER = re.compile(r"(?:版权所有|涉企侵权|侵权举报|主办\s*[:：]|举报专区|太原邮政|ICP备)")

# 记者/摄影署名（2026-12-09）：词云里冒出「米国伟」——太原晚报摄影记者，
# 49 条属地帖提及，全是「［图片新闻］太原晚报 贾鹏 米国伟」这类署名。人名进了
# 词云会被当成舆情主体，必须在分词前把整段署名剥掉，而不是靠停用词一个个补。
_RE_BYLINE = re.compile(
    r"(?:[［\[【(（]?\s*(?:图片新闻|图片|视频|图|摄)\s*[］\]】)）]?\s*)?"
    r"(?:太原晚报|太原日报|山西晚报|山西日报|山西经济日报|山西新闻网|山西发布|"
    r"太原广播电视台|央视新闻|新华网|人民网|中国新闻网|新华社|黄河新闻网)"
    r"(?:\s*[·•]?\s*(?:记者|通讯员|摄影记者|摄影|摄像|编辑|文|图))?"
    r"(?:\s*[\u4e00-\u9fff]{2,4}){0,4}")
_RE_CREDIT_NAME = re.compile(
    r"(?:记者|通讯员|摄影记者|摄影|摄像|撰文|供稿|供图|文/|图/|编辑)"
    r"\s*[·:：]?\s*(?:[\u4e00-\u9fff]{2,4}\s*){1,4}")


def _clean(text: str) -> str:
    text = str(text or "")
    text = _RE_URL.sub(" ", text)
    text = _RE_EMOJI.sub(" ", text)
    text = _RE_AGE.sub(r" \1 岁 ", text)
    _fm = _RE_FOOTER.search(text)
    if _fm:                                  # 版权/举报脚：从标记处截断
        text = text[:_fm.start()]
    text = _RE_BYLINE.sub(" ", text)         # 媒体名 + 署名
    text = _RE_CREDIT_NAME.sub(" ", text)    # 记者/通讯员/摄影 + 人名
    text = _RE_HASHTAG.sub(r" \1 ", text)   # 话题标签剥壳留芯（#太原赏秋# → 太原赏秋）
    text = _RE_MENTION.sub(" ", text)
    return text


def tokenize(text: str) -> list[str]:
    """单条文本 → 过滤后的词列表。"""
    import jieba
    _ensure_jieba()
    stop = _load_stop()
    out: list[str] = []
    for w in jieba.cut(_clean(text)):
        w = w.strip()
        if len(w) < MIN_LEN or w in stop:
            continue
        if w.isdigit() or _RE_NONWORD.fullmatch(w):   # 纯数字/纯英文数字串
            continue
        if not _RE_CN.search(w):                      # 必须含中文（英文专名走话题/事件，不进词云）
            continue
        out.append(w)
    return out


# ---------------- 汇总 ----------------

def build(conn: sqlite3.Connection, day: str, topn: int = TOPN) -> dict:
    """day 当日窗口词频。返回 {"all"/"neg"/"pos": [{"w","n"}...], 元信息}。

    只统计**属地帖**（is_shudi_text，与报告/预警同一判定口径）——全国性财经、
    灾害稿会把词云带偏（实测 10-27 负面桶被「索赔/股份/有限公司」污染）。

    口径 = **文档频率**（多少条帖提到该词），不是原始出现次数：律师索赔
    公告这类长模板一条帖里「索赔」出现十几次，按次数统计会 dominate 负面桶；
    按帖数计，刷屏模板只算它实际的几条帖，对值班人也更好解读（「X 条帖提到」）。

    情感取 analyses.sentiment（分析口径，与报告一致）；无分析的帖子计入
    all 桶（词是客观存在的，只是没判情感）。
    """
    from crawl_common import is_shudi_text
    ws = f"{day} 00:00:00"
    rows = [r for r in conn.execute(
        """SELECT p.id, p.content, a.sentiment
             FROM posts p LEFT JOIN analyses a ON a.post_id = p.id
            WHERE p.published_at >= ? AND p.content IS NOT NULL AND p.content != ''""",
        (ws,)) if is_shudi_text(r["content"])]

    buckets: dict[str, Counter] = {"all": Counter(), "neg": Counter(), "pos": Counter()}
    n_posts = len(rows)
    n_empty = 0
    for r in rows:
        toks = set(tokenize(r["content"]))   # set：帖内去重 → 文档频率口径
        if not toks:
            n_empty += 1
            continue
        buckets["all"].update(toks)
        s = (r["sentiment"] or "").lower()
        if s in ("neg", "negative"):
            buckets["neg"].update(toks)
        elif s in ("pos", "positive"):
            buckets["pos"].update(toks)

    words = {}
    for k, c in buckets.items():
        words[k] = [{"w": w, "n": n} for w, n in c.most_common(topn) if n >= MIN_COUNT]

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "day": day,
        "window_start": ws,
        "posts": n_posts,
        "posts_no_words": n_empty,
        "topn": topn,
        "words": words,
    }


def summarize_line(items: list[dict], limit: int = 15) -> str:
    """md 行流：`词×次数` 用顿号连。"""
    return "、".join(f"{it['w']}（{it['n']}）" for it in items[:limit])


# ---------------- CLI ----------------

def main() -> int:
    import argparse
    from db import get_conn
    ap = argparse.ArgumentParser(description="当日窗口词云计算")
    ap.add_argument("--day", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--topn", type=int, default=TOPN)
    ap.add_argument("--out", default=None, help="写入 JSON 文件路径")
    ap.add_argument("--show", action="store_true", help="打印 top15")
    args = ap.parse_args()

    conn = get_conn()
    data = build(conn, args.day, args.topn)
    conn.close()

    if args.show:
        for k, label in (("all", "全部"), ("neg", "负面"), ("pos", "正面")):
            print(f"[{label}] 帖 {data['posts']} · 词目 {len(data['words'][k])}")
            print("   " + summarize_line(data["words"][k]))
    if args.out:
        Path(args.out).write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print(f"[word_cloud] 已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
