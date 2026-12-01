# -*- coding: utf-8 -*-
"""生成 xhs 详情闸门的标题词表 config/xhs_title_gate.txt。

用途：小红书搜索结果的 `note_card.display_title` 先过这张表，命中才发详情请求。
搜索本身便宜（1 词 1 页 = 1 次），详情才是风控触发点（1 词 1 页 = 20 次）。

词源只取「内容相关性」两类，**刻意不含纯属地词**——搜「太原」时每条标题都含太原，
属地闸门形同虚设；真正需要挡的是「这条看着不像本地舆情」的广告、租房、招生贴。

  · config/themes.yaml 各主题 keywords（火灾/爆炸/投诉/维权/避雷/文旅…）
  · config/word_libs/负面信号词库.txt 的「关键词」列（避雷/踩坑/退费…）
  · config/word_libs/内容分类标签库.txt 的「分类标签」列（旅游攻略/太原美食…，正面侧词源）
  · POSITIVE_EXTRA：正面口语补词（攻略类标题常不含搜索词，如「太好拍」「一日游」）

改完词源后重跑本脚本即可，不要手改生成物。
"""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "config" / "xhs_title_gate.txt"

# 正面/城市形象口语补词（仅进标题闸门，不进搜索词——T6 搜「太原游玩」时，
# 标题往往是「封神夜太好拍」「一日游攻略」，不含搜索词本身，需要这些词放行）
POSITIVE_EXTRA = [
    "攻略", "好拍", "出片", "宝藏", "必去", "推荐", "夜市", "烟花", "灯会",
    "音乐节", "封神", "值得去", "周末去哪", "遛娃", "亲子", "夜景",
    "一日游", "两日游", "免费", "演出", "拍照", "露营", "爬山", "赏秋", "红叶",
]


def from_themes() -> list[str]:
    d = yaml.safe_load((ROOT / "config" / "themes.yaml").read_text(encoding="utf-8"))
    words = []
    for t in d.get("themes", []):
        words.extend(t.get("keywords") or [])
    return words


def from_negative_lib() -> list[str]:
    p = ROOT / "config" / "word_libs" / "负面信号词库.txt"
    words = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        toks = line.split()
        if len(toks) < 4 or not toks[0].isdigit():
            continue
        w = toks[2]
        if len(w) >= 2 and not w.isdigit():
            words.append(w)
    return words


def from_category_lib() -> list[str]:
    """内容分类标签库（旅游攻略/太原美食/打卡推荐…）：正面侧词源，只进闸门不进搜索词。"""
    p = ROOT / "config" / "word_libs" / "内容分类标签库.txt"
    words = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        toks = line.split()
        if len(toks) < 4 or not toks[0].isdigit():
            continue
        w = toks[1]
        if len(w) >= 2 and not w.isdigit():
            words.append(w)
    return words


def main() -> None:
    seen, out = set(), []
    for w in from_themes() + from_negative_lib() + from_category_lib() + POSITIVE_EXTRA:
        w = w.strip().strip("#")
        if len(w) < 2 or w in seen or re.fullmatch(r"[\d.]+", w):
            continue
        seen.add(w)
        out.append(w)
    header = (
        "# xhs 详情闸门标题词表（生成物，勿手改；词源见 scripts/gen_xhs_title_gate.py）\n"
        "# 命中任一 → 抓详情；都不命中 → 跳过该帖，省一次详情请求。\n"
        f"# 词数：{len(out)}\n"
    )
    OUT.write_text(header + "\n".join(out) + "\n", encoding="utf-8")
    print(f"写入 {OUT.name}：{len(out)} 个词")


if __name__ == "__main__":
    main()
