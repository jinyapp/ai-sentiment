# -*- coding: utf-8 -*-
"""软著说明书渲染器：内容块 → HTML（浏览器端自动分页）→ 无头打印 PDF。

分页策略：所有内容块先渲染为隐藏源容器，页面加载完成后由 JS 逐块测量高度、
装入固定尺寸的页容器（210mm × 297mm），并回填页眉、页码与目录页码。
"""
import html
import os
import subprocess

SOFT_NAME = "网络舆情属地化监测与事件分析系统"
SOFT_VER = "V1.0"
DOC_LABEL = "软件说明书"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))

CSS = """
@page { size: A4; margin: 0 }
* { box-sizing: border-box }
html, body { margin: 0; padding: 0; background: #fff }
body { font-family: "SimSun", "Microsoft YaHei", serif; color: #111; font-size: 10.5pt }
.page {
  position: relative; width: 210mm; height: 297mm; overflow: hidden;
  page-break-after: always; break-after: page; background: #fff;
}
.page:last-child { page-break-after: auto; break-after: auto }
.hd {
  position: absolute; top: 9mm; left: 16mm; right: 16mm;
  font-size: 9pt; color: #333; border-bottom: 0.5pt solid #999;
  padding-bottom: 1.5mm; display: flex; justify-content: space-between;
}
.body { position: absolute; top: 17mm; left: 18mm; right: 18mm; bottom: 15mm; overflow: hidden }
.ft { position: absolute; bottom: 7mm; left: 0; right: 0; text-align: center; font-size: 9pt; color: #333 }
#src { display: none }
/* 内容样式 */
h1 { font-family: "SimHei", "Microsoft YaHei", sans-serif; font-size: 15pt; margin: 6pt 0 8pt; }
h2 { font-family: "SimHei", "Microsoft YaHei", sans-serif; font-size: 12.5pt; margin: 10pt 0 6pt; }
h3 { font-family: "SimHei", "Microsoft YaHei", sans-serif; font-size: 11pt; margin: 8pt 0 4pt; }
p  { margin: 4pt 0; line-height: 1.65; text-indent: 2em; text-align: justify; }
p.ni { text-indent: 0 }
ul { margin: 3pt 0 3pt 0; padding-left: 2em; }
li { line-height: 1.6; margin: 1.5pt 0; }
table { border-collapse: collapse; width: 100%; margin: 5pt 0; font-size: 9.5pt; }
th, td { border: 0.5pt solid #666; padding: 2.5pt 5pt; text-align: left; line-height: 1.45; vertical-align: top; }
th { background: #efefef; font-family: "SimHei", sans-serif; }
pre {
  font-family: Consolas, monospace; font-size: 8.5pt; background: #f6f6f6;
  border: 0.5pt solid #bbb; padding: 5pt 7pt; margin: 5pt 0; line-height: 1.4;
  white-space: pre-wrap; word-break: break-all;
}
img.shot { width: 100%; border: 0.5pt solid #888; }
.figcap { font-size: 9pt; color: #444; text-align: center; margin: 2pt 0 6pt; }
.toc-item { line-height: 1.9; }
.toc-item.l1 { font-family: "SimHei", sans-serif; }
.toc-item.l2 { padding-left: 2em; }
.cover-page { position: relative; width: 210mm; height: 297mm; page-break-after: always; break-after: page; }
.cover { text-align: center; }
.cover .t1 { font-family: "SimHei", sans-serif; font-size: 26pt; margin-top: 55mm; }
.cover .t2 { font-family: "SimHei", sans-serif; font-size: 18pt; margin-top: 14mm; letter-spacing: 0.5em; }
.cover .meta { margin-top: 40mm; font-size: 12pt; line-height: 2.2; }
"""

JS = """
async function paginate() {
  // 等所有图片完成加载（load/error 计数 + 3s 兜底），避免分页时图片高度为 0
  await new Promise(res => {
    const ims = Array.from(document.images);
    if (!ims.length) return res();
    let n = 0;
    const done = () => { n++; if (n >= ims.length) res(); };
    ims.forEach(im => {
      if (im.complete) done();
      else {
        im.addEventListener('load', done);
        im.addEventListener('error', done);
      }
    });
    setTimeout(res, 3000);
  });
  const src = document.getElementById('src');
  const blocks = Array.from(src.children);
  const pages = [];
  let cur = null;
  function newPage() {
    const pg = document.createElement('div'); pg.className = 'page';
    const hd = document.createElement('div'); hd.className = 'hd';
    hd.innerHTML = '<span>' + SOFT + ' ' + VER + '</span><span>' + LABEL + '</span>';
    const body = document.createElement('div'); body.className = 'body';
    const ft = document.createElement('div'); ft.className = 'ft';
    pg.appendChild(hd); pg.appendChild(body); pg.appendChild(ft);
    pg.id = 'pg' + pages.length;
    document.body.appendChild(pg);
    const p = { pg, body, ft };
    pages.push(p);
    return p;
  }
  function place(b) {
    if (b.classList && b.classList.contains('pbmark')) { cur = newPage(); return; }
    if (!cur) cur = newPage();
    cur.body.appendChild(b);
    // 溢出判定：内容实际高超出容器自身高度（+1px 容忍亚像素舍入）
    if (cur.body.scrollHeight > cur.body.clientHeight + 1 && cur.body.children.length > 1) {
      cur.body.removeChild(b);
      cur = newPage();
      cur.body.appendChild(b);
    }
  }
  blocks.forEach(place);
  // 页码
  pages.forEach((p, i) => { p.ft.textContent = '第 ' + (i + 1) + ' 页  共 ' + pages.length + ' 页'; });
  // 目录页码回填：直接遍历各页内带 data-toc 的标题
  const tocNum = {};
  pages.forEach((p, i) => {
    p.body.querySelectorAll('[data-toc]').forEach(t => {
      tocNum[t.getAttribute('data-toc')] = i + 1;
    });
  });
  document.querySelectorAll('.toc-item').forEach(it => {
    const n = tocNum[it.getAttribute('data-key')];
    if (n) it.querySelector('.tp').textContent = n;
  });
  // 溢出诊断（写进 title，不影响打印）
  const ovf = pages.filter(p => p.body.scrollHeight > p.body.clientHeight + 1).map(p => pages.indexOf(p) + 1);
  document.title = 'DONE pages=' + pages.length + ' ovf=' + (ovf.join(',') || 'none');
  // 锚点滚动（.page 由 JS 创建，需在此处理 hash）
  if (location.hash && document.getElementById(location.hash.slice(1))) {
    document.getElementById(location.hash.slice(1)).scrollIntoView();
  }
}
window.addEventListener('load', paginate);
"""


def esc(s):
    return html.escape(str(s))


def render_block(b):
    kind = b[0]
    if kind == "h1":
        key = b[2] if len(b) > 2 else ""
        return f'<h1 data-toc="{key}">{esc(b[1])}</h1>'
    if kind == "h2":
        key = b[2] if len(b) > 2 else ""
        return f'<h2 data-toc="{key}">{esc(b[1])}</h2>'
    if kind == "h3":
        return f"<h3>{esc(b[1])}</h3>"
    if kind == "p":
        return f"<p>{b[1]}</p>"          # 允许内嵌 <b> 等标签
    if kind == "pn":
        return f'<p class="ni">{b[1]}</p>'
    if kind == "ul":
        lis = "".join(f"<li>{x}</li>" for x in b[1])
        return f"<ul>{lis}</ul>"
    if kind == "table":
        headers, rows = b[1], b[2]
        th = "".join(f"<th>{esc(h)}</th>" for h in headers)
        trs = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
        return f"<table><tr>{th}</tr>{trs}</table>"
    if kind == "pre":
        return f"<pre>{esc(b[1])}</pre>"
    if kind == "img":
        path, cap = b[1], b[2]
        return (f'<div><img class="shot" src="file:///{path}"></div>'
                f'<div class="figcap">{esc(cap)}</div>')
    if kind == "pagebreak":
        return '<div class="pbmark"></div>'
    if kind == "toc":
        items = "".join(
            f'<div class="toc-item {lv}" data-key="{key}"><span>{esc(t)}</span>'
            f'<span class="tp" style="float:right"></span></div>'
            for lv, t, key in b[1])
        return f"<div>{items}</div>"
    raise ValueError(kind)


def render(blocks, cover_html=""):
    inner = "\n".join(render_block(b) for b in blocks)
    js = (JS.replace("SOFT + ' ' + VER", f"'{SOFT_NAME} {SOFT_VER}'")
             .replace("LABEL", f"'{DOC_LABEL}'"))
    return ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>{SOFT_NAME} {SOFT_VER} {DOC_LABEL}</title>"
            f"<style>{CSS}</style></head><body>"
            f"{cover_html}"
            f"<div id='src'>{inner}</div>"
            f"<script>{js}</script></body></html>")


def print_pdf(html_path, pdf_path, budget=15000):
    exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    profile = os.path.join(ROOT, ".tmp", "softreg", "edgeprofile_manual")
    os.makedirs(profile, exist_ok=True)
    cmd = [exe, "--headless=new", "--disable-gpu", "--no-sandbox",
           f"--user-data-dir={profile}", "--no-pdf-header-footer",
           "--run-all-compositor-stages-before-draw",
           f"--virtual-time-budget={budget}",
           f"--print-to-pdf={pdf_path}", "file:///" + html_path.replace("\\", "/")]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if not os.path.exists(pdf_path):
        raise RuntimeError("打印失败: " + (r.stdout or "") + (r.stderr or ""))
    return os.path.getsize(pdf_path)


def cover(owner):
    return (
        "<div class='cover-page'><div class='cover'>"
        f"<div class='t1'>{SOFT_NAME}</div>"
        f"<div class='t1' style='font-size:20pt;margin-top:6mm'>{SOFT_VER}</div>"
        "<div class='t2'>软 件 说 明 书</div>"
        "<div class='meta'>"
        f"著作权人：{esc(owner)}<br>"
        "开发完成日期：2026 年 11 月 9 日<br>"
        "首次发表日期：未发表"
        "</div></div></div>"
    )


def build(blocks, out_html, out_pdf, owner=""):
    with open(out_html, "w", encoding="utf-8") as fh:
        fh.write(render(blocks, cover_html=cover(owner)))
    size = print_pdf(out_html, out_pdf)
    return size
