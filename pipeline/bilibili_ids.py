"""B站 aid ↔ BV 号互转（2026-12-14 接 B站 时新增）。

## 为什么需要它

MediaCrawler 的 B站实现里，**搜索/详情入库用的是 aid**，但**detail 直采的入参只认 BV**：

    # media_platform/bilibili/core.py
    async def get_specified_videos(self, video_url_list):
        video_info = parse_video_info_from_url(video_url)   # 只匹配 /video/BV...
        ...  get_video_info_task(aid=0, bvid=video_info.video_id)

    # media_platform/bilibili/help.py
    bv_pattern = r'/video/(BV[a-zA-Z0-9]+)'     # 注释写了 av，正则只认 BV

而 bilibili store 落盘的是 `video_id = str(View.aid)` 和
`video_url = https://www.bilibili.com/video/av{aid}`。于是评论补齐通道
拿 `posts.url`（av 链接）去 detail 直采 → `parse_video_info_from_url` 抛 ValueError
→ 采集器只打一行 error 就 continue → **一片帖子 0 产出，日志里看着像「这些帖没评论」**。

结论：detail 通道必须把 av 换成 BV。换算不需要网络（纯算法）。

## 算法可信度

BV 号是 aid 的 base58 变体编码。这里按「(MAX_AID|aid) ^ XOR_CODE → base58 自右向左填充
→ 两次字符换位（下标 3↔9、4↔7）」实现：换位顺序是拿 10 组已知真值反推出来的
（其中 9 组来自 `api.bilibili.com/x/web-interface/view?aid=...` 实际返回的 bvid，
外加经典样例 av170001 ↔ BV17x411w7KC），10/10 命中。
`self_test()` 里内嵌这 10 组样例，改代码后可立刻回归。
"""
from __future__ import annotations

import re

XOR_CODE = 23442827791579
MAX_AID = 1 << 51
MASK_CODE = MAX_AID - 1
BASE = 58
TABLE = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"

_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV_RE = re.compile(r"/video/av(\d+)")
_DIGITS_RE = re.compile(r"^(\d+)$")


def av2bv(aid: int | str) -> str:
    """aid（纯数字）→ BV 号。"""
    aid = int(str(aid).strip())
    buf = list("BV1000000000")
    idx = len(buf) - 1
    tmp = (MAX_AID | aid) ^ XOR_CODE
    while tmp > 0:
        buf[idx] = TABLE[tmp % BASE]
        tmp //= BASE
        idx -= 1
    buf[3], buf[9] = buf[9], buf[3]
    buf[4], buf[7] = buf[7], buf[4]
    return "".join(buf)


def bv2av(bvid: str) -> int:
    """BV 号 → aid。与 av2bv 严格互逆（换位可交换，撤销顺序无所谓）。"""
    b = list(bvid.strip())
    if len(b) != 12:
        raise ValueError(f"not a BV id: {bvid!r}")
    b[3], b[9] = b[9], b[3]
    b[4], b[7] = b[7], b[4]
    tmp = 0
    for ch in b[3:]:
        tmp = tmp * BASE + TABLE.index(ch)
    return (tmp & MASK_CODE) ^ XOR_CODE


def to_bv(bvid_or_aid_or_url: str | int) -> str | None:
    """任意形态（BV 号 / aid 数字 / av 链接 / BV 链接）→ BV 号；无法识别返回 None。

    `detail_id_form` 用它兜住「库里 url 还是 av 形态」的历史行——
    2026-12-14 之前入过库的 B站 帖 URL 都是 av 链接，直接喂 detail 必然失败。
    """
    s = str(bvid_or_aid_or_url or "").strip()
    if not s:
        return None
    m = _BV_RE.search(s)
    if m:
        return m.group(1)
    m = _AV_RE.search(s)
    if m:
        try:
            return av2bv(m.group(1))
        except (ValueError, IndexError):
            return None
    m = _DIGITS_RE.match(s)
    if m:
        try:
            return av2bv(m.group(1))
        except (ValueError, IndexError):
            return None
    return None


def bv_url(bvid_or_aid_or_url: str | int) -> str | None:
    """→ 规范 BV 链接（`https://www.bilibili.com/video/BV...`）。"""
    bv = to_bv(bvid_or_aid_or_url)
    return f"https://www.bilibili.com/video/{bv}" if bv else None


# ---- 真值样例（来自 api.bilibili.com 实际返回，2026-12-14 抓取）----
_GOLDEN = [
    (116956271214741, "BV1EEK86PEvQ"),
    (115087490747492, "BV1i5exzBE2x"),
    (1156480346, "BV1AZ421K7VJ"),
    (113123835056113, "BV1Fo4JeDErv"),
    (113141283360645, "BV1dF4DeFEDG"),
    (113192554597267, "BV1PLsaenEGj"),
    (113328198257697, "BV1tHCUYNEq5"),
    (113451712119019, "BV12MD6Y4Eod"),
    (113485568541562, "BV1wrmRYnEEN"),
    (170001, "BV17x411w7KC"),
]


def self_test() -> bool:
    """对照真值回归。全部命中返回 True。"""
    bad = 0
    for aid, want in _GOLDEN:
        got = av2bv(aid)
        back = bv2av(want)
        ok = got == want and back == aid
        if not ok:
            bad += 1
        print(f"{'OK  ' if ok else 'FAIL'} av{aid} -> {got}（期望 {want}）"
              f" | 反解 {back}{'' if back == aid else f'（期望 {aid}）'}")
    # to_bv 的三条入口
    extra = [
        (f"https://www.bilibili.com/video/av170001", "BV17x411w7KC"),
        ("https://www.bilibili.com/video/BV17x411w7KC?p=2", "BV17x411w7KC"),
        ("170001", "BV17x411w7KC"),
        ("BV17x411w7KC", "BV17x411w7KC"),
        ("https://www.bilibili.com/video/av", None),
    ]
    for src, want in extra:
        got = to_bv(src)
        ok = got == want
        if not ok:
            bad += 1
        print(f"{'OK  ' if ok else 'FAIL'} to_bv({src!r}) -> {got!r}")
    print(f"---- {len(_GOLDEN) + len(extra) - bad}/{len(_GOLDEN) + len(extra)} 通过")
    return bad == 0


if __name__ == "__main__":
    import sys
    sys.exit(0 if self_test() else 1)
