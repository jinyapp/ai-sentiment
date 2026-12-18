# -*- coding: utf-8 -*-
"""从「正文自证」反推脱敏昵称对应的机构名，生成/校验 data/nickname_org_map.json。

背景
----
MediaCrawler 在落盘层（vendor/MediaCrawler/store/*/__init__.py）调用
tools/user_hash.py::mask_nickname()，把昵称压成「首字 + *** + 尾字」，例如
「太原晚报」→「太***报」。库和 raw_json 里都只有这个形态，不可还原。

但机构号有个习惯：在自己正文里写自家名字（「据黄河新闻网报道」「太原晚报记者」）。
于是可以反推：用脱敏名的首尾字限定候选机构名（候选来自「库里未脱敏的昵称」+
「data/taiyuan_gov_accounts.json 的政务账号清单」），统计该脱敏名的正文里
这些候选各出现多少次。

关键校验：一个脱敏名背后可能对应多个真实账号（author_hash）。必须按账号拆开看，
只要有一个账号主要在说「别的机构」，就说明这个脱敏名混了多家，任何单值映射都会错标。

用法
----
    python scripts/build_nick_map.py --dry     # 只打印候选与判定，不写文件
    python scripts/build_nick_map.py --write   # 用算出来的结果覆盖 nickname_org_map.json
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 计划任务会话下 TEMP 不可用会让 SQLite 的 GROUP BY 报 "unable to open database file"，
# 先钉到项目内的 .tmp（与 run_*.ps1 的做法一致）。必须强制赋值，setdefault 不够——
# 环境里 TEMP 往往已存在但指向一个不可写的临时目录。
os.environ["TEMP"] = os.environ["TMP"] = os.path.join(ROOT, ".tmp")

DB = os.path.join(ROOT, "data", "sentiment.db")
GOV = os.path.join(ROOT, "data", "taiyuan_gov_accounts.json")
OUT = os.path.join(ROOT, "data", "nickname_org_map.json")

MASK = "***"
# 只在这些自媒体平台里找脱敏号；site/tt 是直连信源，昵称没脱敏
SOCIAL = ("wb", "dy", "xhs", "ks", "bili", "zhihu", "tieba", "tt")


def load_known(conn):
    """候选机构名池：库里未脱敏的昵称 + 政务账号清单。"""
    known = set()
    for r in conn.execute(
            "SELECT DISTINCT nickname FROM posts "
            "WHERE nickname NOT LIKE '%*%' AND length(nickname) >= 3"):
        n = (r[0] or "").strip()
        if n:
            known.add(n)
    try:
        with open(GOV, encoding="utf-8") as f:
            g = json.load(f)
        for arr in (g.get("groups") or {}).values():
            for n in arr:
                n = (n or "").strip()
                if n:
                    known.add(n)
    except Exception:
        pass
    return sorted(n for n in known if len(n) >= 3)


def analyse(conn, known, nick, limit=400):
    """返回该脱敏名的判定结果。"""
    a, b = nick[0], nick[-1]
    cands = [k for k in known if k[0] == a and k[-1] == b]
    if not cands:
        return None

    rows = conn.execute(
        "SELECT author_hash, content FROM posts WHERE nickname=? LIMIT ?", (nick, limit)
    ).fetchall()

    overall = Counter()
    for r in rows:
        t = r[1] or ""
        for k in cands:
            if k in t:
                overall[k] += 1
    if not overall:
        return None

    # 按真实账号拆开判：每个账号自己指向谁
    per = {}
    for h, t in rows:
        if not h:
            continue
        per.setdefault(h, []).append(t or "")

    agree = disagree = silent = 0
    conflicts = []
    for h, texts in per.items():
        mine = sum(1 for t in texts if overall.most_common(1)[0][0] in t)
        others = {k: sum(1 for t in texts if k in t)
                  for k in cands if k != overall.most_common(1)[0][0]}
        others = {k: v for k, v in others.items() if v}
        top_other = max(others.values()) if others else 0
        if mine == 0 and not top_other:
            silent += 1
        elif mine >= top_other:
            agree += 1
        else:
            disagree += 1
            conflicts.append({"acct": h[:8], "points_to": others})

    org, ev = overall.most_common(1)[0]
    share = ev / sum(overall.values())
    return {
        "nick": nick, "org": org, "ev": ev, "cands": overall.most_common(4),
        "share": round(share, 2), "n_acct": len(per),
        "agree": agree, "disagree": disagree, "silent": silent,
        "conflicts": conflicts[:3],
        # 收录门槛：无反证 + 自证≥3 次 + 至少一个账号明确自证
        "ok": disagree == 0 and ev >= 3 and agree >= 1,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只打印，不写文件")
    ap.add_argument("--write", action="store_true", help="覆盖 nickname_org_map.json")
    ap.add_argument("--top", type=int, default=0, help="只看前 N 个高频脱敏号，0=全部")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    known = load_known(conn)
    print("候选机构名池 %d 个" % len(known))

    sql = ("SELECT nickname, COUNT(*) n FROM posts "
           "WHERE nickname LIKE ? AND platform IN (%s) "
           "GROUP BY nickname ORDER BY n DESC" % ",".join("?" * len(SOCIAL)))
    params = [f"%{MASK}%", *SOCIAL]
    if args.top:
        sql += " LIMIT ?"
        params.append(args.top)
    nicks = conn.execute(sql, params).fetchall()

    ok, bad = [], []
    for nick, n in nicks:
        if nick.count(MASK) != 1:
            continue
        res = analyse(conn, known, nick)
        if not res:
            continue
        res["posts"] = n
        (ok if res["ok"] else bad).append(res)

    print("\n=== 可收录 %d 个" % len(ok))
    for r in sorted(ok, key=lambda x: -x["posts"]):
        print("  %-11s → %-16s 帖%5d 自证%3d次(%.0f%%) 账号%d 支持%d 沉默%d"
              % (r["nick"], r["org"], r["posts"], r["ev"], r["share"] * 100,
                 r["n_acct"], r["agree"], r["silent"]))

    print("\n=== 不收录 %d 个" % len(bad))
    for r in sorted(bad, key=lambda x: -x["posts"]):
        why = "账号间冲突 %d 个" % r["disagree"] if r["disagree"] else "自证不足(%d 次)" % r["ev"]
        print("  %-11s ? %-16s 帖%5d %s" % (r["nick"], r["org"], r["posts"], why))
        for cf in r["conflicts"]:
            print("       账号 %s 更指向 %s" % (cf["acct"], cf["points_to"]))

    if args.write:
        cur = {}
        if os.path.exists(OUT):
            with open(OUT, encoding="utf-8") as f:
                cur = json.load(f)
        cur["map"] = {r["nick"]: {"org": r["org"], "ev": r["ev"],
                                  "note": "自证占比 %.0f%%、%d 个账号无反证"
                                          % (r["share"] * 100, r["n_acct"])}
                      for r in ok}
        cur["excluded"] = {r["nick"]: ("账号间指向冲突：%s" % "; ".join(
            "%s→%s" % (c["acct"], c["points_to"]) for c in r["conflicts"]))
            if r["disagree"] else "自证不足" for r in bad}
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
        print("\n[ok] 已写入 %s（%d 条映射）" % (OUT, len(cur["map"])))
    else:
        print("\n[dry] 未写文件，加 --write 落地")
    conn.close()


if __name__ == "__main__":
    main()
