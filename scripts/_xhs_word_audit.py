# -*- coding: utf-8 -*-
"""对比 xhs 今日各批次的词口径产出（临时分析脚本，用完可删）。

用法：python scripts/_xhs_word_audit.py [起止行号]
默认分析最后 60 行（= 最新一批），并按 source_keyword 分组。
"""
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "data" / "social_raw" / "xhs" / "jsonl" / f"search_contents_{datetime.now():%Y-%m-%d}.jsonl"

NEG = ["避雷", "必雷", "踩坑", "踩雷", "避坑", "翻车", "维权", "投诉", "差评",
       "退费", "退款", "劝退", "骗", "欠薪", "宰", "坑", "无语", "曝光",
       "恶心", "霸王", "虚假", "跑路", "智商税", "割韭菜", "态度差", "货不对板"]
# 噪音特征：广告/招租/招聘/引流
NOISE = ["招租", "出租", "直租", "转让", "招聘", "兼职", "雅思", "留学", "约拍",
         "拼票", "找搭子", "小程序", "代运营", "开锁", "代扔", "收房", "买房",
         "楼盘", "装企入驻", "免费量房", "优惠", "报价"]


def num(v):
    v = str(v or "0")
    if "万" in v:
        return int(float(v.replace("万", "")) * 10000)
    try:
        return int(v)
    except ValueError:
        return 0


def main():
    a, b = (180, 240) if len(sys.argv) < 3 else (int(sys.argv[1]), int(sys.argv[2]))
    rows = [json.loads(l) for l in P.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
    seg = rows[a:b]
    now = datetime.now()
    print(f"文件 {P.name} 共 {len(rows)} 行，分析 [{a}:{b}] = {len(seg)} 条\n")

    groups = {}
    for r in seg:
        groups.setdefault(r.get("source_keyword") or "?", []).append(r)

    hdr = f'{"词":<16}{"条数":>4}{"中位龄":>9}{"24h内":>7}{"负面":>6}{"噪音":>6}{"赞中位":>7}{"赞最高":>7}'
    print(hdr)
    print("-" * len(hdr.encode("gbk", errors="ignore")))
    for kw, rs in groups.items():
        ages, neg, noise, likes = [], 0, 0, []
        for r in rs:
            t = r.get("time") or 0
            ages.append((now - datetime.fromtimestamp(t / 1000)).total_seconds() / 3600 if t else 99999)
            txt = str(r.get("title") or "") + str(r.get("desc") or "")
            if any(k in txt for k in NEG):
                neg += 1
            if any(k in txt for k in NOISE):
                noise += 1
            likes.append(num(r.get("liked_count")))
        print(f'{kw:<16}{len(rs):>4}{statistics.median(ages):>8.1f}h'
              f'{sum(1 for x in ages if x < 24):>5}/{len(rs):<2}'
              f'{neg:>4}/{len(rs):<2}{noise:>4}/{len(rs):<2}'
              f'{statistics.median(likes):>6.0f}{max(likes):>7}')

    print("\n明细：")
    for kw, rs in groups.items():
        print(f"\n[{kw}]")
        for r in rs:
            t = r.get("time") or 0
            ts = datetime.fromtimestamp(t / 1000) if t else None
            age = round((now - ts).total_seconds() / 3600, 1) if ts else -1
            txt = (str(r.get("title") or "") or str(r.get("desc") or ""))[:34].replace("\n", " ")
            print(f'  {ts:%m-%d %H:%M} ({age:>5}h) 赞{num(r.get("liked_count")):>4} {txt}')


if __name__ == "__main__":
    main()
