# coding=utf-8
"""多渠道自适应渲染：同一份 Markdown 报告 → 邮件 HTML / 企业微信 Markdown。

设计（2026-08-31，运维笔记 #46）：内容只建一次模（report.py / crawl_common
产出的 markdown），渲染按渠道适配 —— 加新渠道只需加一个 renderer，不动业务。

- md_to_email_html: 响应式单列邮件（PC + 手机）
    * table 布局（老 Outlook/Gmail 稳）、max-width 600px 流体卡片
    * 样式以内联为主（<style> 兜底，不依赖 media query）
    * 标题/表格/列表/引用/分隔线/加粗/链接 全支持
- md_to_wecom: 企业微信群机器人 markdown 子集
    * 微信不支持表格 → 每行转 "｜" 分隔的紧凑列表
    * 按字节安全截断（正文上限 4096 字节，留余量）

用法:
  python pipeline/render.py --md reports/2026-08-31-舆情晚报.md --out preview.html   # 邮件 HTML 预览
  python pipeline/render.py --md reports/xxx.md --channel wecom                       # 打印企业微信文本
"""
from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

WECOM_MAX_BYTES = 4000  # 企业微信 markdown 正文上限 4096 字节，留余量

# ------------------------------------------------------------------ 内联
_INLINE_PATTERNS = [
    (re.compile(r"\*\*(.+?)\*\*", re.S), r"<strong>\1</strong>"),
    (re.compile(r"`([^`]+)`"), r"<code>\1</code>"),
    (re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)"),
     r'<a href="\2" style="color:#2563eb;text-decoration:none;">\1</a>'),
]


def _inline(s: str) -> str:
    s = html.escape(s)
    for pat, repl in _INLINE_PATTERNS:
        s = pat.sub(repl, s)
    return s


# ------------------------------------------------------------------ 块切分
def _split_blocks(lines: list[str]) -> list[tuple[str, object]]:
    """把 md 文本切成分块：table/heading/hr/quote/list/para。

    仅覆盖本项目报告实际用到的语法子集，不做通用 md 解析。
    """
    blocks: list[tuple[str, object]] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i].rstrip()
        if not line:
            i += 1
            continue
        # 表格
        if line.startswith("|"):
            j = i
            while j < n and lines[j].strip().startswith("|"):
                j += 1
            raw = [lines[k].strip() for k in range(i, j)]
            rows = [r for r in raw if not re.fullmatch(r"\|[\s:\-|]+\|", r)]
            parsed = [[c.strip() for c in r.strip("|").split("|")] for r in rows]
            blocks.append(("table", parsed))
            i = j
            continue
        # 标题
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            blocks.append(("heading", (len(m.group(1)), m.group(2).strip())))
            i += 1
            continue
        # 分隔线
        if re.match(r"^(-{3,}|\*{3,}|_{3,})\s*$", line):
            blocks.append(("hr", None))
            i += 1
            continue
        # 引用
        if line.startswith(">"):
            j = i
            q: list[str] = []
            while j < n and lines[j].lstrip().startswith(">"):
                q.append(lines[j].lstrip()[1:].strip())
                j += 1
            blocks.append(("quote", " ".join(q)))
            i = j
            continue
        # 列表
        if re.match(r"^\s*[-*]\s+", line) or re.match(r"^\s*\d+\.\s+", line):
            j = i
            items: list[str] = []
            while j < n:
                l2 = lines[j].rstrip()
                if not l2:
                    break
                m2 = re.match(r"^\s*(?:[-*]|\d+\.)\s+(.*)$", l2)
                if m2:
                    items.append(m2.group(1))
                    j += 1
                else:
                    break
            blocks.append(("list", items))
            i = j
            continue
        # 段落：累积到空行或新块起点
        j = i
        para: list[str] = []
        while j < n:
            l2 = lines[j].rstrip()
            if not l2:
                break
            if (re.match(r"^#{1,4}\s+", l2) or l2.startswith("|") or l2.startswith(">")
                    or re.match(r"^(-{3,}|\*{3,}|_{3,})\s*$", l2)):
                break
            para.append(l2)
            j += 1
        blocks.append(("para", " ".join(para)))
        i = j
    return blocks


# ------------------------------------------------------------------ 邮件 HTML
def _heading_html(level: int, text: str) -> str:
    t = _inline(text)
    if level == 1:
        return ('<tr><td style="padding:20px 24px 12px;border-bottom:3px solid #e11d48;">'
                f'<h1 style="margin:0;font-size:21px;line-height:1.4;color:#111827;">{t}</h1></td></tr>')
    if level == 2:
        return ('<tr><td style="padding:16px 24px 6px;">'
                f'<h2 style="margin:0;font-size:16px;color:#0f172a;border-left:4px solid #e11d48;'
                f'padding-left:9px;">{t}</h2></td></tr>')
    return ('<tr><td style="padding:10px 24px 2px;">'
            f'<h3 style="margin:0;font-size:14px;color:#334155;">{t}</h3></td></tr>')


def _table_html(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    head, *body = rows
    out = ['<table role="presentation" cellpadding="6" cellspacing="0" '
           'style="width:100%;border-collapse:collapse;font-size:13px;line-height:1.5;">']
    out.append("<thead><tr>")
    for c in head:
        out.append(f'<th style="background:#f5f7fa;border:1px solid #e3e6ea;color:#334155;'
                   f'text-align:left;white-space:nowrap;">{_inline(c)}</th>')
    out.append("</tr></thead><tbody>")
    for row in body:
        out.append("<tr>")
        for c in row:
            out.append(f'<td style="border:1px solid #e3e6ea;vertical-align:top;'
                       f'word-break:break-all;min-width:60px;">{_inline(c)}</td>')
        out.append("</tr>")
    out.append("</tbody></table>")
    return "\n".join(out)


EMAIL_CSS = """
  body { margin:0; padding:0; background:#f1f3f5; }
  @media (max-width:640px) {
    .pad { padding-left:12px !important; padding-right:12px !important; }
  }
"""


def md_to_email_html(md: str, subject: str = "舆情简报") -> str:
    blocks = _split_blocks(md.splitlines())
    body: list[str] = []
    for kind, data in blocks:
        if kind == "heading":
            body.append(_heading_html(data[0], data[1]))
        elif kind == "hr":
            body.append('<tr><td class="pad" style="padding:8px 24px;">'
                        '<div style="border-top:1px solid #e3e6ea;"></div></td></tr>')
        elif kind == "quote":
            body.append('<tr><td class="pad" style="padding:4px 24px;"><div '
                        'style="background:#f6f8fa;border-left:4px solid #cbd5e1;'
                        'border-radius:4px;padding:10px 12px;color:#475569;font-size:13px;'
                        'line-height:1.6;">' + _inline(data) + '</div></td></tr>')
        elif kind == "list":
            items = "".join(
                f'<li style="padding:3px 0;line-height:1.6;">{_inline(x)}</li>' for x in data)
            body.append(f'<tr><td class="pad" style="padding:4px 24px;">'
                        f'<ul style="margin:0;padding-left:18px;font-size:14px;color:#1f2937;">{items}</ul></td></tr>')
        elif kind == "para":
            body.append(f'<tr><td class="pad" style="padding:4px 24px;font-size:14px;'
                        f'line-height:1.7;color:#1f2937;">{_inline(data)}</td></tr>')
        elif kind == "table":
            body.append(f'<tr><td class="pad" style="padding:6px 24px;">{_table_html(data)}</td></tr>')
    body_html = "\n".join(body)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light dark">
<style>{EMAIL_CSS}</style>
</head>
<body style="margin:0;padding:0;background:#f1f3f5;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f3f5;">
<tr><td align="center" style="padding:16px 8px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;
                overflow:hidden;border:1px solid #e3e6ea;font-family:-apple-system,
                'PingFang SC','Microsoft YaHei','Hiragino Sans GB',sans-serif;">
    {body_html}
    <tr><td class="pad" style="padding:14px 24px 20px;">
      <div style="border-top:1px solid #eef1f4;padding-top:10px;color:#9aa4b2;
                  font-size:11px;line-height:1.6;">{html.escape(subject)} ·
      由 ai-sentiment 流水线生成 · 数据仅供参考，请以官方通报为准</div>
    </td></tr>
  </table>
</td></tr>
</table>
</body>
</html>"""


# ------------------------------------------------------------------ 企业微信
def _wecom_inline(s: str) -> str:
    """企业微信 markdown 子集：保留 **加粗**、`代码`、[文字](url)；其余原样。"""
    return s


def md_to_wecom(md: str, max_bytes: int = WECOM_MAX_BYTES) -> str:
    blocks = _split_blocks(md.splitlines())
    out: list[str] = []
    for kind, data in blocks:
        if kind == "heading":
            level, text = data
            h = min(level, 6)
            out.append(f"{'#' * h} {_wecom_inline(text)}")
        elif kind == "hr":
            out.append("---")
        elif kind == "quote":
            out.append(f"> {_wecom_inline(data)}")
        elif kind == "list":
            out.extend(f"- {_wecom_inline(x)}" for x in data)
        elif kind == "para":
            out.append(_wecom_inline(data))
        elif kind == "table":
            # 微信 markdown 不支持表格 → 每行转 "｜" 分隔的紧凑列表
            for row in data:
                out.append("｜ ".join(_wecom_inline(c) for c in row))
    text = "\n".join(out).strip()
    # 按字节安全截断（避免把多字节字符切断成乱码）
    while len(text.encode("utf-8")) > max_bytes:
        text = text[:-1]
    return text


# ------------------------------------------------------------------ CLI
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", required=True, help="Markdown 报告路径")
    ap.add_argument("--out", help="输出文件（channel=email 时写 HTML）")
    ap.add_argument("--channel", choices=["email", "wecom"], default="email")
    args = ap.parse_args()

    md = Path(args.md).read_text(encoding="utf-8")
    if args.channel == "wecom":
        print(md_to_wecom(md))
        return 0
    html_out = md_to_email_html(md, Path(args.md).stem)
    if args.out:
        Path(args.out).write_text(html_out, encoding="utf-8")
        print(f"[render] 已生成 {args.out}（用浏览器/手机打开预览）")
    else:
        print(html_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
