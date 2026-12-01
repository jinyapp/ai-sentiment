"""教育实体情报系统 · 全局配置与信源台账。

口径优先级：A 官方文件 > B 官方转载/官媒 > C 第三方/UGC。
任何字段都保留 tier，报告里必须显式标注来源档位。
"""
from __future__ import annotations

import os
from pathlib import Path

EDU_DIR = Path(__file__).resolve().parent
ROOT = EDU_DIR.parent
RAW = EDU_DIR / "raw"
DATA = EDU_DIR / "data"
DB_PATH = DATA / "edu.db"

DISTRICT = "小店区"
YEAR = 2026
POLICY_AS_OF = f"{YEAR}-07"

TIER_WEIGHT = {"A": 1.0, "B": 0.7, "C": 0.4}
TIER_LABEL = {"A": "官方原文", "B": "官方转载", "C": "第三方/网友"}

# 信源台账：key -> 元数据。抓取器按 key 落盘 raw/<key>.txt，可复现。
SOURCES = [
    {
        "key": "xd2026_xuequ",
        "title": "关于进一步明确全区小学学区的通知（2026）",
        "url": "https://mp.weixin.qq.com/s?__biz=MzI1NzEyMzE3Nw==&mid=2653268449&idx=2&sn=14d2c54a7e996b92505695a0f43d5186",
        "publisher": "小店区教育体育局（经学校公众号转载）",
        "tier": "B",
        "doc_type": "学区",
        "as_of": POLICY_AS_OF,
        "raw_path": "wx_xuequ.txt",
        "note": "原件由区教育体育局发布，公众号为逐字转载；条目文字未改，仅保留原文分段。",
    },
    {
        "key": "tyjyj_xd_xiaoxue",
        "title": "太原市小店区2026年小学招生入学实施办法",
        "url": "https://jyj.taiyuan.gov.cn/zswj/20260706/30307941.html",
        "publisher": "太原市教育局",
        "tier": "A",
        "doc_type": "招生计划",
        "as_of": POLICY_AS_OF,
        "raw_path": "xd_2026_zhaosheng.txt",
        "note": "含附件2 全区小学入学咨询电话（公办校官方号码）。",
    },
    {
        "key": "tyjyj_xd_xiaoshengchu",
        "title": "太原市小店区2026年小学毕业生升初中工作实施办法",
        "url": "https://jyj.taiyuan.gov.cn/zswj/20260706/30307940.html",
        "publisher": "太原市教育局",
        "tier": "A",
        "doc_type": "小升初",
        "as_of": POLICY_AS_OF,
        "raw_path": "xd_2026_xiaoshengchu.txt",
        "note": "含九年一贯直升名单、单校划片、多校划片18所初中/46所小学/南北片区。",
    },
]

SOURCE_BY_KEY = {s["key"]: s for s in SOURCES}

# 义务教育阶段公办校免收学费（《义务教育法》），作为 A 档事实写入；
# 民办校收费须以发改委批复/学校公示为准，未取得时留空，不估算。
PUBLIC_TUITION_NOTE = "公办义务教育阶段免收学费（《中华人民共和国义务教育法》第二条）"


def ensure_dirs() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    RAW.mkdir(parents=True, exist_ok=True)


def llm_base() -> str:
    return os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8000/v1").rstrip("/")
