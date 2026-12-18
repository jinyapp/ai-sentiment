# -*- coding: utf-8 -*-
"""按事件卡重跑全部事件，然后重建四轨页。

事件卡存在 events.json，里面记着每个事件的窗口、检索参数和判定。
改完引擎或补完数据后，跑这一条就能把三份报告和页面全部重算，不用回忆当初的命令。

    python run_all.py                 重跑全部，不碰官方侧
    python run_all.py --pull          先做官方侧历史回抓，再重跑
    python run_all.py --only 迎泽火灾
"""
import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REG = os.path.join(HERE, "events.json")
ENGINE = os.path.join(HERE, "event_profile_v4.py")
BUILD = os.path.join(HERE, "build_tracks.py")
BUILD_LC = os.path.join(HERE, "build_lifecycle.py")

FLAGS = [("any", "--any"), ("place", "--place"), ("exclude", "--exclude"),
         ("core", "--core"), ("require", "--require"), ("topics", "--topics"),
         ("gov_any", "--gov-any"), ("dead", "--dead")]


def cmd_of(case, card, pull):
    p = card.get("params", {})
    w = card.get("window", ["", ""])
    a = [sys.executable, ENGINE,
         "--case", case,
         "--must", p.get("must", case),
         "--from", w[0], "--to", w[1],
         "--name", card.get("name", case)]
    for k, flag in FLAGS:
        if p.get(k):
            a += [flag, p[k]]
    # 回抓关键词要一直带着，否则重跑会把它从事件卡里冲掉
    if p.get("gov_kw"):
        a += ["--gov-kw", p["gov_kw"]]
    if pull:
        a.append("--pull")
    return a


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pull", action="store_true", help="先回抓官方侧历史发布")
    ap.add_argument("--only", default="", help="只跑某个事件（events.json 里的 case 名）")
    a = ap.parse_args()

    with open(REG, encoding="utf-8") as f:
        reg = json.load(f)

    cases = [a.only] if a.only else list(reg)
    for case in cases:
        if case not in reg:
            print("[跳过] %s 不在事件卡里" % case)
            continue
        print("\n=== %s ===" % reg[case].get("name", case))
        r = subprocess.run(cmd_of(case, reg[case], a.pull))
        if r.returncode != 0:
            print("[失败] %s 退出码 %d" % (case, r.returncode))
            return 1

    print("\n=== 重建页面 ===")
    rc = subprocess.run([sys.executable, BUILD]).returncode
    if rc == 0:
        subprocess.run([sys.executable, BUILD_LC])
        # 事件卡的追踪词同步给采集器，新事件从下一批采集起就在订阅里
        print("\n=== 同步事件追踪词 ===")
        subprocess.run([sys.executable, os.path.join(HERE, "sync_watch.py")])
    return rc


if __name__ == "__main__":
    sys.exit(main())