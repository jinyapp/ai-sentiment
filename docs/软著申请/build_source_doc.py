# -*- coding: utf-8 -*-
"""生成软著源程序文档（HTML → PDF）。

软著形式要求（中国版权保护中心）：
- A4 纸，每页不少于 50 行（末页可少）
- 页眉标注软件全称 + 版本号，页码连续
- 提交源代码前 30 页 + 后 30 页（不足 3000 行则全交）

分页在 HTML 里用固定高度页容器实现，无头浏览器打印时一页对一页，
不依赖 Word/Office（本机 COM 被策略拦截）。
"""
import html
import os
import subprocess

SOFT_NAME = "网络舆情属地化监测与事件分析系统"
SOFT_VER = "V1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))

LINES_PER_PAGE = 50
PAGES_PER_SIDE = 30
WRAP_WIDTH = 80          # 视觉宽度：ASCII 计 1，汉字计 2

ORDER = [
    "crawl_full.py",
    "crawl_incremental.py",
    "pipeline/crawl_common.py",
    "pipeline/collect_social.py",
    "pipeline/site_collect.py",
    "pipeline/db.py",
    "pipeline/analyze.py",
    "pipeline/events.py",
    "pipeline/event_lifecycle.py",
    "pipeline/report.py",
    "pipeline/weibo_city_hot.py",
    "pipeline/douyin_city_hot.py",
    "pipeline/hot_crawl.py",
    "pipeline/comment_backfill.py",
    "pipeline/comment_analyze.py",
    "pipeline/comment_premium.py",
    "pipeline/keyword_utils.py",
    "pipeline/risk_control.py",
    "pipeline/platform_switch.py",
    "pipeline/health_check.py",
    "pipeline/weekly_review.py",
    "pipeline/application_layer.py",
    "web/index.html",
]

CSS = """
@page { size: A4; margin: 0 }
* { box-sizing: border-box }
html, body { margin: 0; padding: 0 }
body { font-family: "Microsoft YaHei", sans-serif; -webkit-print-color-adjust: exact }
.page {
  position: relative; width: 210mm; height: 297mm; overflow: hidden;
  page-break-after: always; break-after: page;
}
.page:last-child { page-break-after: auto; break-after: auto }
.hd {
  position: absolute; top: 9mm; left: 16mm; right: 16mm;
  font-size: 9pt; color: #333; border-bottom: 0.5pt solid #999; padding-bottom: 1.5mm;
}
.hd .l { float: left } .hd .r { float: right }
.code {
  position: absolute; top: 16mm; left: 16mm; right: 16mm;
  font-family: Consolas, "Courier New", monospace; font-size: 9.5pt;
  line-height: 4.75mm; white-space: pre; color: #111;
}
.ft {
  position: absolute; bottom: 8mm; left: 0; right: 0; text-align: center;
  font-size: 9pt; color: #333;
}
"""


def collect_files():
    skip_dirs = {"vendor", ".venv", "browser_data", ".tmp", "__pycache__",
                 ".git", "node_modules", "logs", "data", "docs", ".workbuddy", "config"}
    found = {}
    for root, dirs, files in os.walk(ROOT):
        rel = os.path.relpath(root, ROOT).replace("\\", "/")
        parts = [] if rel == "." else rel.split("/")
        if parts and parts[0] == "edu" and len(parts) > 1 and parts[1] == "raw":
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for f in files:
            if f.endswith((".py", ".js", ".html", ".css", ".ps1")):
                p = (rel + "/" + f) if parts else f
                found[p] = os.path.join(root, f)
    ordered = [p for p in ORDER if p in found]
    rest = sorted(p for p in found if p not in ordered)
    return [(p, found[p]) for p in ordered + rest]


def wrap_line(line, width=WRAP_WIDTH):
    line = line.replace("\t", "    ").rstrip()
    if not line:
        return [""]
    out, cur, cur_w = [], [], 0
    for c in line:
        w = 2 if ord(c) > 0x2E80 else 1
        if cur_w + w > width:
            out.append("".join(cur))
            cur, cur_w = ["  "], 2
        cur.append(c)
        cur_w += w
    out.append("".join(cur))
    return out


def build_physical_lines(files):
    rows = []
    for _rel, path in files:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                for w in wrap_line(line):
                    rows.append(w)
    return rows


def render(pages):
    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        f"<title>{SOFT_NAME} {SOFT_VER} 源程序</title>",
        f"<style>{CSS}</style></head><body>",
    ]
    total = len(pages)
    for idx, chunk in enumerate(pages, 1):
        body = "\n".join(html.escape(t) if t else " " for t in chunk)
        parts.append(
            "<div class='page'>"
            f"<div class='hd'><span class='l'>{SOFT_NAME} {SOFT_VER}</span>"
            "<span class='r'>源程序</span></div>"
            f"<div class='code'>{body}</div>"
            f"<div class='ft'>第 {idx} 页  共 {total} 页</div>"
            "</div>"
        )
    parts.append("</body></html>")
    return "".join(parts)


def print_pdf(html_path, pdf_path):
    exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    profile = os.path.join(ROOT, ".tmp", "softreg", "edgeprofile")
    os.makedirs(profile, exist_ok=True)
    cmd = [
        exe, "--headless=new", "--disable-gpu", "--no-sandbox",
        f"--user-data-dir={profile}", "--no-pdf-header-footer",
        "--run-all-compositor-stages-before-draw", "--virtual-time-budget=8000",
        f"--print-to-pdf={pdf_path}", "file:///" + html_path.replace("\\", "/"),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if not os.path.exists(pdf_path):
        raise RuntimeError("打印失败: " + (r.stdout or "") + (r.stderr or ""))


def main():
    files = collect_files()
    rows = build_physical_lines(files)
    need = LINES_PER_PAGE * PAGES_PER_SIDE
    print(f"自有源码 {len(files)} 个文件，物理行 {len(rows)}")
    if len(rows) <= need * 2:
        head, tail = rows, []
        print("总行数不足 3000，按规范全部提交")
    else:
        head, tail = rows[:need], rows[-need:]
        print(f"取前 {len(head)} 行 + 后 {len(tail)} 行")

    pages = [head[i:i + LINES_PER_PAGE] for i in range(0, len(head), LINES_PER_PAGE)]
    pages += [tail[i:i + LINES_PER_PAGE] for i in range(0, len(tail), LINES_PER_PAGE)]

    html_path = os.path.join(HERE, "02-源程序文档.html")
    pdf_path = os.path.join(HERE, "02-源程序文档.pdf")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(render(pages))
    print("已生成 HTML:", html_path, f"（{len(pages)} 页）")
    print_pdf(html_path, pdf_path)
    print("已生成 PDF:", pdf_path, os.path.getsize(pdf_path), "bytes")


if __name__ == "__main__":
    main()
