# coding=utf-8
"""从真实 Chrome（CDP 9222）读取 xiaohongshu **完整 cookie**，刷新 config/xhs_cookies.txt。

方案 A cookie 与方案 B CDP 登录态保持同步：在 CDP Chrome 里重登 xhs 后跑一次本脚本。
实现：借用 MediaCrawler venv 的 Playwright connect_over_cdp（该路径已被 #48 验证
不会关闭真实 Chrome）；本脚本只取 context.cookies，不开页、不导航。
不向 stdout 打印 cookie 值（防进日志/会话）。CDP 不在/无 cookie → 非 0 退出，原文件不动。

⚠ 2026-11-16 修正：**只写 web_session 是错的**。xhs 的 x-s / x-s-common 签名由
`playwright_sign.sign_with_xhshow` 在浏览器里生成，签名体内含 a1；服务端会拿 a1 校验
签名一致性。历史上本脚本只导 web_session，签名缺 a1 → 搜索接口稳定返回
DataFetchError（11-10~11-16 每天固定两批、第一片即崩，一直被误判成「风控/压量问题」）。
现改为导出浏览器里**全部** xiaohongshu.com cookie（12 个），与真实浏览器请求完全一致。

用法: vendor\\MediaCrawler\\.venv\\Scripts\\python.exe scripts\\xhs_cookie_from_cdp.py
"""
import hashlib
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# playwright 连接时要在 TEMP 下 mkdtemp；系统 Temp 常 EPERM（项目已知坑）。
# 以前靠调用方（xhs_login._env）代为设置，直接运行本脚本就会
# `EPERM: mkdtemp 'C:\...\Temp\playwright-artifacts-XXXXXX'`，故在此自己钉一次（2026-12-14）。
_TMP = ROOT / ".tmp"
try:
    _TMP.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = str(_TMP)
except OSError:
    pass

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("[sync] 需用 MediaCrawler venv 的 python 运行：",
          r"vendor\MediaCrawler\.venv\Scripts\python.exe scripts\xhs_cookie_from_cdp.py")
    sys.exit(2)


def main():
    import yaml
    cfg = yaml.safe_load((ROOT / "config" / "cdp.yaml").read_text(encoding="utf-8")) or {}
    port = int(cfg.get("debug_port", 9222))
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        except Exception as e:  # noqa: BLE001
            print(f"[sync] CDP 连接失败（Chrome 未开？）：{e}")
            return 1
        ctx = browser.contexts[0] if browser.contexts else None
        if ctx is None:
            print("[sync] 无浏览器上下文 → 不动文件")
            browser.close()
            return 1
        cookies = ctx.cookies("https://www.xiaohongshu.com")
        browser.close()  # connect_over_cdp 的 close 仅断开 CDP 连接，不关真实 Chrome（#48 已验证）
    # 全量导出（2026-11-16）：a1 是签名底座，webId/gid/xsecappid 参与指纹，
    # 只导 web_session 会让 x-s 签名缺 a1 而被服务端判非法。
    pairs = [(c["name"], c.get("value") or "") for c in cookies if c.get("value")]
    ws = next((v for k, v in pairs if k == "web_session"), None)
    if not ws:
        print("[sync] Chrome 里无 xiaohongshu web_session（未登录？）→ 不动文件")
        return 3
    if not any(k == "a1" for k, _ in pairs):
        print("[sync] 警告：Chrome 里没有 a1 cookie，签名大概率仍会失败"
              "（可能未完整访问过 xiaohongshu.com）")
    val = ws
    ck_str = "; ".join(f"{k}={v}" for k, v in pairs)
    f = ROOT / "config" / "xhs_cookies.txt"
    old = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
    same = bool(re.search(re.escape(val), old))
    if not same and f.exists():
        # 2026-11-09：值变了才备份。修失败时能一键回滚到上一枚 cookie。
        bak = f.with_suffix(f".txt.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(f, bak)
        print(f"[sync] 旧值已备份 → config/{bak.name}")
    f.write_text(ck_str + "\n", encoding="utf-8")
    ws_obj = next((c for c in cookies if c["name"] == "web_session"), {})
    exp = ws_obj.get("expires", -1)
    exp_s = "session" if exp < 0 else datetime.fromtimestamp(exp).strftime("%Y-%m-%d")
    fp = hashlib.md5(val.encode()).hexdigest()[:8]
    has_a1 = any(k == "a1" for k, _ in pairs)
    print(f"[sync] {'已一致，仅规范格式' if same else '已刷新'}：config/xhs_cookies.txt "
          f"({len(pairs)} 个键, a1={'有' if has_a1 else '缺'}, web_session len={len(val)}, "
          f"fp={fp}, expires={exp_s})")
    if same:
        print("[sync] web_session 值未变化 → 登录动作可能没发生（Chrome 里仍是那枚旧会话）；"
              "但 a1 等其他键仍会按当前浏览器状态刷新。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
