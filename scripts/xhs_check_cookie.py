# coding=utf-8
"""验证 config/xhs_cookies.txt 里的小红书 cookie 是否有效（2026-08-31 方案 A）。

逻辑：用 collect_social._build_cmd 生成与定时任务完全相同的 xhs 命令
（cookie 登录 + 单关键词「太原」），headless 小量跑一遍，看日志里是否
真的搜出内容、有没有登录过期/CAPTCHA。PASS 才建议把 cookie 投入生产。

用法:
  python scripts/xhs_check_cookie.py                 # 验证（默认 headless）
  python scripts/xhs_check_cookie.py --show-log      # 打印本次运行日志尾部

输出：
  PASS = cookie 有效，之后 03:00 全量 / 15:00 增量将用它免扫码
  FAIL = cookie 无效/过期，重新从自己浏览器复制 web_session 后重试
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # 管道默认 cp936 → 父进程 utf-8 读会乱码
sys.path.insert(0, str(ROOT / "pipeline"))

from collect_social import MC_DIR, _build_cmd, _xhs_cookie  # noqa: E402

LOG = ROOT / "logs" / "xhs_cookie_check.log"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show-log", action="store_true", help="失败/通过时打印日志尾部")
    ap.add_argument("--headless", default="true", choices=["true", "false"])
    args = ap.parse_args()

    ck = _xhs_cookie()
    if not ck:
        print("[xhs-cookie] 未检测到 cookie：请先填 config/xhs_cookies.txt（web_session=你的值）")
        print("            获取：Chrome 登录 www.xiaohongshu.com → F12 → Application → "
              "Cookies → 复制 web_session 的值")
        return 2

    print("[xhs-cookie] 已读取 config/xhs_cookies.txt（web_session 已配置），开始验证……")
    cmd = _build_cmd("xhs", ["太原"], max_comments=1)
    cmd += ["--headless", args.headless, "--crawler_max_notes_count", "5"]
    print(f"[xhs-cookie] 命令: {' '.join(str(c) for c in cmd)}")

    LOG.parent.mkdir(exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as lf:
        lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} xhs cookie check =====\n")
        lf.flush()
        try:
            r = subprocess.run(cmd, cwd=MC_DIR, stdout=lf, stderr=subprocess.STDOUT,
                               timeout=600)
        except subprocess.TimeoutExpired:
            print("[xhs-cookie] 运行超时（600s）→ FAIL")
            return 1

    text = LOG.read_text(encoding="utf-8", errors="replace")
    # 只看本次运行段（从最后一个 ===== 头开始），避免长评论行把搜索标记挤出固定窗口
    # （2026-10-20 教训：评论行带大量图片 URL，120KB 尾窗看不到搜索标记 → 误报 FAIL）
    hdr = text.rfind("===== ")
    tail = text[hdr:] if hdr >= 0 else text[-120_000:]
    fail_markers = ["登录已过期", "CAPTCHA", "DataFetchError", "datafetcherror",
                    "Login xiaohongshu failed", "login failed", "sys.exit"]
    hard_fail = [m for m in fail_markers if m in tail]
    search_ran = ("Search notes response" in tail) or ("Current search keyword" in tail)
    search_ok = search_ran and ("Xhs Crawler finished" in tail)
    pong_true = "Login state result: True" in tail

    if args.show_log:
        print(f"--- 日志尾部（{LOG}） ---")
        print(tail[-4000:])

    if hard_fail:
        print(f"[xhs-cookie] FAIL：日志出现失败标记 {hard_fail} → cookie 无效/过期/风控")
        print("            请重新从自己浏览器复制 web_session 更新 config/xhs_cookies.txt 后重试；"
              "若连续失败，考虑换号（运维笔记 #39/#42）")
        return 1
    if search_ok:
        print("[xhs-cookie] PASS：cookie 有效，搜索「太原」正常返回，定时任务将用它免扫码")
        return 0
    if pong_true:
        # pong 直接 True（profile 会话仍有效）也算通过
        print("[xhs-cookie] PASS：profile 会话仍有效（pong=True），无需刷新 cookie")
        return 0
    print(f"[xhs-cookie] FAIL：未看到搜索执行（退出码 {r.returncode}），日志尾部见上")
    return 1


if __name__ == "__main__":
    sys.exit(main())
