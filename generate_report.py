# -*- coding: utf-8 -*-
"""生成"锦小绣"智能助手排查情况说明 Word 文档（机要格式，简短版）。"""
from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn


def set_run_font(run, name_cn, size, bold=False):
    run.font.name = name_cn
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name_cn)
    run.font.size = Pt(size)
    run.font.bold = bold


def add_para(doc, text, name_cn="仿宋_GB2312", size=16, bold=False,
             align=WD_ALIGN_PARAGRAPH.LEFT, first_indent=True, space_after=0):
    p = doc.add_paragraph()
    p.alignment = align
    pf = p.paragraph_format
    pf.space_after = Pt(space_after)
    pf.line_spacing = 1.5
    if first_indent:
        pf.first_line_indent = Pt(size * 2)
    r = p.add_run(text)
    set_run_font(r, name_cn, size, bold)
    return p


def main():
    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = Pt(72)
    sec.bottom_margin = Pt(72)
    sec.left_margin = Pt(79.4)
    sec.right_margin = Pt(79.4)

    # 密级
    add_para(doc, "机密★", name_cn="黑体", size=14, bold=True,
             align=WD_ALIGN_PARAGRAPH.LEFT, first_indent=False)

    # 标题
    add_para(doc, "关于“锦小绣”智能助手排查情况的说明",
             name_cn="方正小标宋简体", size=22,
             align=WD_ALIGN_PARAGRAPH.CENTER, first_indent=False, space_after=12)

    # 正文（一段话）
    body = ("经排查，我单位的“锦小绣”智能助手有提供生成式人工智能服务，它是面向太原市民"
            "提供限行、供暖、社保、挂号、公交、本地资讯等服务，所调用的生成式人工智能基础模型"
            "均为国内合规模型（火山引擎doubao-seed、阿里云qwen），已做统一封装并按规定完成"
            "登记备案。经全面安全性评估，平台所有模型调用均通过国内服务商境内节点完成，数据均"
            "存储于境内合规环境，不存在数据违规出境情况，不存在境外违规调用及算力窃取情况。"
            "我单位将持续强化日常风险动态监测，切实提升AI平台整体安全防护能力。")
    add_para(doc, body, name_cn="仿宋_GB2312", size=16, first_indent=True)

    # 落款
    add_para(doc, "我单位", name_cn="仿宋_GB2312", size=16,
             align=WD_ALIGN_PARAGRAPH.RIGHT, first_indent=False, space_after=6)
    add_para(doc, "2026年　　月　　日", name_cn="仿宋_GB2312", size=16,
             align=WD_ALIGN_PARAGRAPH.RIGHT, first_indent=False)

    out = r"E:\workspace\ai-sentiment\关于“锦小绣”智能助手排查情况的说明.docx"
    doc.save(out)
    print("saved:", out)


if __name__ == "__main__":
    main()
