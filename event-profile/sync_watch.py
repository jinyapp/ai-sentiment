# -*- coding: utf-8 -*-
"""把事件卡里的追踪词同步成采集器认的 config/event_watch.yaml。

事件卡（events.json）是源：每张卡可以带 watch 字段，写着平台上真实会出现的词和到期日。
采集器每次跑增量批都会读 event_watch.yaml，把没过期的事件当成一个临时主题加采，
这样事件从苗头那天就在订阅里，而不是等它成了话题才回头捞。

    python sync_watch.py            按事件卡重写 event_watch.yaml
    python sync_watch.py --dry      只打印会写什么

注意：直接生成文件，手改 event_watch.yaml 会被下次同步覆盖。要手写临时事件，
请写进 config/event_watch.yaml 的话改用 --merge（保留不在事件卡里的条目）。
"""
import argparse
import json
import os
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
REG = os.path.join(HERE, "events.json")
TARGET = os.path.join(os.path.dirname(HERE), "config", "event_watch.yaml")

HEAD = """# 事件级追踪词 —— 临时加采通道（不写进词库真源）
#
# 本文件由 event-profile/sync_watch.py 从事件卡生成，手改会被覆盖。
# 要加临时事件：在事件卡里加 watch 字段（keywords / until / enabled），再跑同步。
#
# 关键词填平台上真实会出现的连续串，不是分析用的组合词——平台搜索按整串匹配，
# 「柳巷 火灾」这种带空格的词组多半搜出 0 条。
#
# 验证：cd pipeline && python event_watch.py
settings:
  default_platforms: [wb, xhs, dy, tt]
events:
"""


def render(reg, merge_path=None):
    lines = [HEAD]
    cases = set()
    for case, card in reg.items():
        w = card.get("watch") or {}
        kws = [str(k).strip() for k in (w.get("keywords") or []) if str(k).strip()]
        has_pairs = any(len([x for x in p if str(x).strip()]) >= 2
                        for p in (w.get("pairs") or []) if isinstance(p, (list, tuple)))
        if not kws and not has_pairs:
            continue
        cases.add(case)
        until = w.get("until") or (date.today() + timedelta(days=14)).isoformat()
        lines.append("- case: %s\n" % case)
        lines.append("  name: %s\n" % (card.get("name") or case))
        lines.append("  until: '%s'\n" % until)
        lines.append("  enabled: %s\n" % ("false" if w.get("enabled") is False else "true"))
        lines.append("  no_qualify: true\n")
        lines.append("  keywords:\n")
        for k in kws:
            lines.append("  - %s\n" % k)
        pairs = []
        for p in (w.get("pairs") or []):
            parts = [str(x).strip() for x in p if str(x).strip()]
            if len(parts) >= 2:
                pairs.append(parts)
        if pairs:
            lines.append("  pairs:\n")
            for p in pairs:
                lines.append("  - [%s]\n" % ", ".join(p))
    if merge_path and os.path.exists(merge_path):
        with open(merge_path, encoding="utf-8") as f:
            cur = f.read()
        block = cur.split("events:", 1)[-1]
        keep = []
        for seg in block.split("\n- ")[1:]:
            c = seg.split("\n", 1)[0].replace("case:", "").strip()
            if c and c not in cases:
                keep.append("- " + seg.rstrip("\n") + "\n")
        if keep:
            lines.append("# 以下来自手工维护，未进事件卡\n")
            lines.extend(keep)
    return "".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--merge", action="store_true", help="保留 event_watch.yaml 里不在事件卡中的条目")
    a = ap.parse_args()

    with open(REG, encoding="utf-8") as f:
        reg = json.load(f)
    text = render(reg, TARGET if a.merge else None)

    if a.dry:
        print(text)
        return
    with open(TARGET, "w", encoding="utf-8") as f:
        f.write(text)
    n = text.count("\n- case:")
    print("[ok] 写入 %s：%d 个事件在追踪" % (TARGET, n))


if __name__ == "__main__":
    main()