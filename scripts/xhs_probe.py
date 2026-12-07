"""xhs 最小验证探针（2026-10-23）

目的：在不入库、不发简报、不动词表/config 的前提下，用少量属地词跑一片 xhs 搜索，
判断「461 到底是不是采集量导致的」——这是决定要不要恢复 xhs 采集的前置实验。

为什么只跑 3 个词：xhs 搜索一页固定返回 20 条，且 `core.py:147` 会把
CRAWLER_MAX_NOTES_COUNT < 20 的值强制抬回 20（config/platforms.yaml 的
notes_per_keyword 对 xhs 不生效）。所以 xhs 的采集量只能靠「词数」线性压，
3 词 × 1 页 = 3 次搜索 + ≤60 次详情，是能产生有效判读的最小样本。

判读口径（三种结局，对应三种完全不同的处置）：
  ① `Login state result: False`         → cookie 失效，换 web_session 即可（与量无关）
  ② 有 CAPTCHA/461 且搜索成功页数为 0    → 账号/设备/出口已被标记，**压量无用**
  ③ 搜索有返回、能落 note                → 链路可用，可以谈恢复

用法：
  .venv\\Scripts\\python.exe scripts\\xhs_probe.py
  .venv\\Scripts\\python.exe scripts\\xhs_probe.py --words 太原,小店区
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPE = ROOT / "pipeline"
if str(PIPE) not in sys.path:
    sys.path.insert(0, str(PIPE))

import gbk_guard  # noqa: F401  (计划任务 GBK 控制台守卫)
import platform_switch  # noqa: E402
from collect_social import RISK_COOLDOWN_FILE, crawl  # noqa: E402

CRAWL_LOG = ROOT / "logs" / "xhs_crawl.log"
# 默认取「大词 + 两个核心城区」：大词最容易被风控盯，城区词最贴近真实的属地发现需求
DEFAULT_WORDS = ["太原", "小店区", "迎泽区"]


def _log_size() -> int:
    try:
        return CRAWL_LOG.stat().st_size
    except OSError:
        return 0


def clear_cooldown(platform: str = "xhs") -> str:
    """清掉该平台的冷却记录。

    为什么默认要清：探针常在「刚失败一次、冷却 4h」之后马上重测（比如刚换了新 cookie），
    不清的话 crawl() 第一件事就是 in_risk_cooldown → 直接跳过，什么都验证不出来。
    """
    try:
        data = json.loads(RISK_COOLDOWN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "无冷却文件"
    if platform not in data:
        return "无冷却记录"
    try:
        until = datetime.fromtimestamp(float(data[platform].get("until")))
        old = f"原至 {until:%m-%d %H:%M}"
    except (TypeError, ValueError, OSError):
        old = "时间不可解析"
    data.pop(platform, None)
    RISK_COOLDOWN_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return f"已清除 {platform} 冷却（{old}）"


def _read_since(offset: int) -> str:
    """读本轮新增的 vendor 日志。

    2026-10-23 修复：crawl 启动时会把 xhs_crawl.log 截断重写，文件新尺寸可能小于
    运行前记下的 offset —— 此时 f.seek(offset) 落在 EOF 之后，读到空串，探针误判
    「无新增日志 / 采到帖子 0 条 / 判定 NO_LOGIN」，而实际采集是成功的
    （10-23 11:22 那轮即此情况：3 词 60 帖全部落库，报告却是 0）。
    判据：尺寸回缩即视为日志已轮转，从头读。
    """
    try:
        size = CRAWL_LOG.stat().st_size
        if size < offset:
            offset = 0
        with open(CRAWL_LOG, "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _today_notes() -> int:
    """今日 search_contents jsonl 的累计行数——日志轮转/偏移失误时的兜底证据。

    探针只认「跑前 → 跑后」的差值，所以这个值本身没有意义，差值才有。
    """
    p = ROOT / "data" / "social_raw" / "xhs" / "jsonl" / f"search_contents_{datetime.now():%Y-%m-%d}.jsonl"
    if not p.exists():
        return 0
    try:
        with open(p, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def _cookie_meta() -> str:
    """config/xhs_cookies.txt 里这枚 web_session 的概况（长度/指纹/写入时间，不含明文）。

    pong=False 时用它区分两种完全不同的情况：
      · 指纹和你刚粘贴的一致 → 这枚 cookie 本身已经死了（需要重新登录后再取）；
      · 指纹还是旧的         → 你换了但没生效（文件没保存 / 被注释 / 路径不对）。
    """
    p = ROOT / "config" / "xhs_cookies.txt"
    try:
        mtime = datetime.fromtimestamp(p.stat().st_mtime)
        txt = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "文件缺失（会回落 qrcode 扫码）"
    # cookie 既可能是「一行 web_session=xxx」，也可能是浏览器整段复制来的
    # 「a=1; b=2; web_session=xxx; c=3」单行串，两种都要认（2026-12-07 修）。
    for part in re.split(r"[;\n]", txt):
        part = part.strip()
        if part.startswith("web_session="):
            v = part.split("=", 1)[1]
            if not v:
                continue
            fp = hashlib.md5(v.encode()).hexdigest()[:8]
            return f"web_session 长度 {len(v)} / 指纹 {fp} / 写入 {mtime:%Y-%m-%d %H:%M}"
    return "未填 web_session（会回落 qrcode 扫码）"


def analyze(seg: str) -> dict:
    """从本片新增的 vendor 日志段里抽取判读指标。"""
    pong_false = "Login state result: False" in seg
    pong_true = "Login state result: True" in seg
    captcha = len(re.findall(r"CAPTCHA appeared", seg))
    verify_types = sorted(set(re.findall(r"Verifytype:\s*(\d+)", seg)))
    # 搜索请求序列（词, 页）；「Search notes response」= 该页真正拿到了数据
    tries = re.findall(r"search Xiaohongshu keyword:\s*(.+?),\s*page:\s*(\d+)", seg)
    ok_pages = len(re.findall(r"Search notes response", seg))
    notes = len(re.findall(r"\[store\.xhs\.update_xhs_note\]", seg))
    details = len(re.findall(r"\[get_note_detail_async_task\] Begin get note detail", seg))
    guard = re.findall(r"\[risk-guard:xhs\]\s*(.+)", seg)
    first_try = tries[0] if tries else None
    return {
        "pong_true": pong_true,
        "pong_false": pong_false,
        "captcha": captcha,
        "verify_types": verify_types,
        "tries": tries,
        "ok_pages": ok_pages,
        "notes": notes,
        "details": details,
        "guard": guard,
        "first_try": first_try,
    }


def verdict(a: dict) -> tuple[str, str]:
    """→ (结论短标签, 给人看的一句话解释)"""
    if a["pong_false"]:
        return ("COOKIE_EXPIRED",
                "登录态 pong=False：这枚 web_session 已失效。重新在浏览器登录小红书、"
                "复制新的 web_session 覆盖 config/xhs_cookies.txt 后再跑本探针。"
                "（若报告里的指纹与你刚粘贴的一致，说明取到的这枚本身也过期了。）")
    if not a["pong_true"]:
        return ("NO_LOGIN",
                "日志里没有 pong 结果——浏览器/登录态没跑起来，先查 CDP 9222 与 Chrome 登录状态。")
    if a["captcha"] and a["ok_pages"] == 0:
        vt = "/".join(a["verify_types"]) or "?"
        return ("BLOCKED_ON_FIRST",
                f"登录态有效，但第一次搜索就被 CAPTCHA(Verifytype {vt}) 拦下 —— "
                "账号/设备指纹/出口 IP 已被标记，**压缩采集量无效**，只能换出口或换号。")
    if a["ok_pages"] and a["notes"]:
        return ("USABLE",
                f"搜索成功 {a['ok_pages']} 页、落库 {a['notes']} 条帖 —— 链路可用，可以谈恢复采集。")
    if a["ok_pages"] and not a["notes"]:
        return ("PARTIAL",
                "搜索能通但没落到帖子（多为结果全被去重/剪枝），链路本身是通的，值得再跑一次看。")
    return ("NO_DATA",
            "没有搜索请求记录 —— 进程可能没真正启动，或超时被杀，看日志尾部。")


def main() -> int:
    ap = argparse.ArgumentParser(description="xhs 最小验证探针（少量词 / 不入库）")
    ap.add_argument("--words", default=",".join(DEFAULT_WORDS),
                    help="逗号分隔关键词（默认 3 个：太原,小店区,迎泽区）")
    ap.add_argument("--out", default=None, help="报告落盘路径（默认 logs/xhs_probe_<ts>.log）")
    ap.add_argument("--keep-cooldown", action="store_true",
                    help="保留既有冷却记录（默认先清掉，否则冷却期内会直接跳过验证）")
    args = ap.parse_args()

    words = [w.strip() for w in args.words.split(",") if w.strip()]
    if not words:
        print("[probe] 关键词为空")
        return 2

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    out = Path(args.out) if args.out else ROOT / "logs" / f"xhs_probe_{stamp}.log"
    lines: list[str] = []

    def emit(s: str = "") -> None:
        print(s)
        lines.append(s)

    off = _log_size()
    notes_before = _today_notes()
    emit(f"=== xhs 最小验证探针 {datetime.now():%Y-%m-%d %H:%M:%S} ===")
    emit(f"关键词 {len(words)} 个：{words}")
    emit(f"停采开关：{'xhs 仍停采（config/platforms.yaml）' if 'xhs' in platform_switch.disabled() else 'xhs 已启用'}")
    emit(f"cookie：{_cookie_meta()}")
    emit(f"每词条数：{platform_switch.notes_per_keyword('xhs') or '未配置（vendor 默认 20，xhs 实际恒 ≥20）'}")
    emit("说明：本探针只发搜索请求，不入库、不写简报、不改词表。")
    emit("⚠ 注意：本探针**复用 CDP 浏览器会话**，证明的是「浏览器里登录着」，"
         "**不代表 config/xhs_cookies.txt 对批次有效**——批次会走 login_by_cookies 注入该文件。"
         "2026-11-09 的 16 天零产出正是这种情况：文件 cookie 已于 10-24 失效，"
         "而浏览器会话被平台续期、探针恒为 True。要验文件 cookie 是否可用，"
         "看批次日志里的 `Login state result`（或跑 scripts/xhs_cookie_from_cdp.py 同步后再看）。")
    if not args.keep_cooldown:
        emit(f"冷却处理：{clear_cooldown('xhs')}")
    emit("")

    st: dict = {}
    # 探针目的是复现「这个词的真实供给」，必须关掉详情去重，否则第二次跑同一个词
    # 会被当成已采过而全部跳过，报告变成「采到 0 条」，看着像词没量。
    # 预算按「词数 × 20」给足，闸门的其余两档（标题词表）保持生产配置。
    os.environ["MC_XHS_DEDUP_DAYS"] = "0"
    os.environ.setdefault("MC_XHS_DETAIL_BUDGET", str(len(words) * 20))
    t0 = time.time()
    try:
        rc = crawl("xhs", words, max_comments=0, stats_out=st)
    except Exception as exc:  # 探针不能让异常吞掉判读
        emit(f"[probe] crawl 抛异常：{type(exc).__name__}: {exc}")
        rc = -999
    dur = time.time() - t0

    seg = _read_since(off)
    a = analyze(seg)
    fell_back = 0
    if not seg.strip():
        # 日志读不到（轮转/被外部清空）时，用 jsonl 增量兜底，避免把「成功」判成 NO_LOGIN
        fell_back = max(0, _today_notes() - notes_before)
    tag, why = verdict(a)

    emit("--- 结果 ---")
    emit(f"耗时 {dur / 60:.1f} min | crawl rc={rc} | 分片 {st.get('chunks_done', '?')}/"
         f"{st.get('chunks_total', '?')} 完成，跳过 {st.get('chunks_skipped', '?')}")
    emit(f"登录态 pong：{'True（有效）' if a['pong_true'] else '无记录'}"
         f"{' / False（已失效）' if a['pong_false'] else ''}")
    emit(f"搜索请求 {len(a['tries'])} 次 → 拿到数据 {a['ok_pages']} 页")
    if a["first_try"]:
        emit(f"首个请求：词「{a['first_try'][0]}」第 {a['first_try'][1]} 页")
    emit(f"CAPTCHA/461：{a['captcha']} 次"
         + (f"（Verifytype {'/'.join(a['verify_types'])}）" if a["verify_types"] else ""))
    emit(f"采到帖子 {a['notes']} 条 / 详情请求 {a['details']} 次")
    if fell_back:
        emit(f"日志不可读，改按 jsonl 增量统计：新增 {fell_back} 条"
             "（判定仅供参考，请看上面的 rc 与耗时）")
    if a["guard"]:
        emit("风控护栏：" + " | ".join(a["guard"][:3]))
    emit("")
    emit(f"判定【{tag}】{why}")
    emit("")

    # 原始段一并留档：判读有争议时可直接回看，不必翻 3MB 的 xhs_crawl.log
    emit("--- 原始日志段（截前 6000 字符）---")
    emit(seg[:6000] if seg else "(无新增日志)")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[probe] 报告已写入 {out}")
    return 0 if tag in ("USABLE", "PARTIAL") else 1


if __name__ == "__main__":
    sys.exit(main())
