# coding=utf-8
"""事件地点解析（2026-12-09）：给事件一个"在哪"的稳定口径。

为什么要它：12-09 用户指出 3·28 金屋大厦火灾（小店区亲贤北街）与 11·8 豪生国际
公寓火灾（迎泽区柳巷街道）地点完全不同，却被归成同一条事件。查下来不是治理台
合并流水的问题——系统里根本没有"地点"这一维：名称匹配、共享专名、模型判定都只
看名字，而两起事故都长成「太原＋某楼＋火灾」，名字永远分不开。

口径：
- 区县名直接认（十个县市区）；
- 地标按 config/word_libs/地标归区.txt 折算（与词云、区域热力图同一张表，
  不另立一套说法）；
- 归属冲突的判据放在 event_lifecycle._accident_conflict()：事故类事件两边地点
  都明确、却不在同一个区县 → 直接不许归并。

注意：这张表只用来「判差异」，不用来「猜同一」——同区不等于同一件事。
"""
from __future__ import annotations

from pathlib import Path

DISTRICTS = ("小店区", "迎泽区", "杏花岭区", "尖草坪区", "万柏林区",
             "晋源区", "清徐县", "阳曲县", "娄烦县", "古交市")

_LANDMARK_FILE = (Path(__file__).resolve().parent.parent
                  / "config" / "word_libs" / "地标归区.txt")

_landmarks: dict[str, str] | None = None


def landmarks() -> dict[str, str]:
    """地标 → 区县（读 config/word_libs/地标归区.txt，缺文件时为空表）。"""
    global _landmarks
    if _landmarks is None:
        table: dict[str, str] = {}
        if _LANDMARK_FILE.exists():
            for ln in _LANDMARK_FILE.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                key, val = ln.split("=", 1)
                key, val = key.strip(), val.strip()
                if key and val in DISTRICTS:
                    table[key] = val
        _landmarks = table
    return _landmarks


def districts(*texts) -> set[str]:
    """从若干段文本里认出区县集合（区县名直接命中 + 地标折算）。"""
    blob = " ".join(str(t or "") for t in texts)
    out: set[str] = {d for d in DISTRICTS if d in blob}
    for key, val in landmarks().items():
        if key in blob:
            out.add(val)
    return out


def label(*texts) -> str:
    """给治理台看的短标签：区县（命中的地标）。没认出来就返回空串，不硬猜。"""
    blob = " ".join(str(t or "") for t in texts)
    ds = [d for d in DISTRICTS if d in blob]
    marks = [k for k in landmarks() if k in blob]
    if not ds and not marks:
        return ""
    head = "、".join(ds) if ds else "、".join(sorted({landmarks()[k] for k in marks}))
    if marks:
        return f"{head}（{'、'.join(sorted(marks)[:3])}）"
    return head