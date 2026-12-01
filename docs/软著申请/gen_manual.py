# -*- coding: utf-8 -*-
"""组装并生成软著说明书 PDF。"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import manual_content
import build_manual

OWNER = os.environ.get("SOFT_OWNER", "〔著作权人姓名〕")


def collect_toc(blocks):
    toc = []
    for b in blocks:
        if b[0] == "h1" and len(b) > 2 and b[2]:
            toc.append(("l1", b[1], b[2]))
        elif b[0] == "h2" and len(b) > 2 and b[2]:
            toc.append(("l2", b[1], b[2]))
    return toc


def main():
    toc = collect_toc(manual_content.BLOCKS)
    blocks = [("h1", "目  录", "toc-title"),
              ("toc", toc),
              ("pagebreak",)] + manual_content.BLOCKS
    out_html = os.path.join(HERE, "03-软件说明书.html")
    out_pdf = os.path.join(HERE, "03-软件说明书.pdf")
    size = build_manual.build(blocks, out_html, out_pdf, owner=OWNER)
    print("已生成:", out_pdf, size, "bytes")


if __name__ == "__main__":
    main()
