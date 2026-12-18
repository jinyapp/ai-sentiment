"""把「豪生 / 金屋」两个事件的 42+ 种主体写法登记进 owner_alias（实体+角色）。

默认 dry-run：只打印「原始写法 → 实体 / 角色 / 帖数」，确认无误后 --apply 落库。
只处理这两个案件，不做全库归一（全库 7195 种写法，一刀切必然造错）。

登记原则（与 docs 里的口径一致）：
- 场所 / 管理方 / 产权方 分开，因为派单对象不同；
- 「产权单位及物业公司」这种复合写法存成 "产权方+管理方"，两边各记一次；
- 拿不准的（如"太原豪生国际酒店"可能是楼内另一家经营主体）**不登记**，留给人工。
"""
import argparse
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import pipeline.db as _db            # noqa: E402
from pipeline.owner_norm import save_alias, load_aliases, display   # noqa: E402

HAOSHENG = "豪生国际公寓"
ANHUAXIN = "太原市安华信物业酒店管理有限公司"
CHANGTONG = "太原市昌通房地产开发有限公司"
JINWU = "金屋大厦"
JINWU_BBQ = "金屋大厦烤肉店"

# 人工确认的映射：原始写法 → (实体, 角色)
SEED: dict[str, tuple[str, str]] = {
    # —— 豪生国际公寓：场所
    "豪生国际公寓": (HAOSHENG, "场所"),
    "太原豪生国际公寓": (HAOSHENG, "场所"),
    "太原市豪生国际公寓": (HAOSHENG, "场所"),
    "山西太原豪生国际公寓": (HAOSHENG, "场所"),
    "豪生公寓": (HAOSHENG, "场所"),
    "太原豪生公寓": (HAOSHENG, "场所"),
    "山西太原豪生公寓": (HAOSHENG, "场所"),
    "豪生国际": (HAOSHENG, "场所"),
    "迎泽豪生国际公寓": (HAOSHENG, "场所"),
    "迎泽区豪生国际公寓": (HAOSHENG, "场所"),
    "柳巷街道豪生国际公寓": (HAOSHENG, "场所"),
    "迎泽区柳巷街道豪生国际公寓": (HAOSHENG, "场所"),
    "太原市迎泽区柳巷街道豪生国际公寓": (HAOSHENG, "场所"),
    # —— 豪生：管理方（物业）
    "豪生国际公寓物业": (HAOSHENG, "管理方"),
    "太原豪生国际公寓物业": (HAOSHENG, "管理方"),
    "豪生公寓物业": (HAOSHENG, "管理方"),
    "迎泽豪生国际公寓物业": (HAOSHENG, "管理方"),
    "迎泽区豪生国际商住公寓物业": (HAOSHENG, "管理方"),
    "豪生国际公寓物业公司": (HAOSHENG, "管理方"),
    "豪生国际公寓管理方": (HAOSHENG, "管理方"),
    "豪生国际公寓物业/管理方": (HAOSHENG, "管理方"),
    "豪生国际公寓/涉事物业公司": (HAOSHENG, "管理方"),
    "豪生国际公寓、涉事物业公司": (HAOSHENG, "管理方"),
    "豪生国际公寓物业/迎泽区消防": (HAOSHENG, "管理方"),
    # —— 复合：产权 + 物业，两家都要派单
    "豪生国际公寓产权单位及物业公司": (HAOSHENG, "产权方+管理方"),
    "太原市迎泽区豪生国际公寓产权单位及物业公司": (HAOSHENG, "产权方+管理方"),
    "迎泽区豪生国际公寓产权单位及物业公司": (HAOSHENG, "产权方+管理方"),
    "豪生国际公寓产权单位及物业": (HAOSHENG, "产权方+管理方"),
    "太原豪生国际公寓产权单位及物业": (HAOSHENG, "产权方+管理方"),
    "豪生国际公寓产权方及物业": (HAOSHENG, "产权方+管理方"),
    "豪生国际公寓物业及产权方": (HAOSHENG, "产权方+管理方"),
    "豪生国际公寓物业及产权单位": (HAOSHENG, "产权方+管理方"),
    "太原豪生国际公寓物业及产权单位": (HAOSHENG, "产权方+管理方"),
    # —— 物业公司（含分公司，分公司对外是一个责任主体）
    "太原市安华信物业酒店管理有限公司": (ANHUAXIN, "管理方"),
    "太原市安华信物业酒店管理有限公司柳南分公司": (ANHUAXIN, "管理方"),
    "安华信物业": (ANHUAXIN, "管理方"),
    # —— 产权单位（开发商）
    "太原市昌通房地产开发有限公司": (CHANGTONG, "产权方"),
    "太原市昌通房地产开发有限公司、太原市安华信物业酒店管理有限公": (CHANGTONG, "产权方+管理方"),
    # —— 金屋大厦
    "金屋大厦": (JINWU, "场所"),
    "山西太原金屋大厦": (JINWU, "场所"),
    "金屋大厦管理方": (JINWU, "管理方"),
    "金屋大厦管理方/相关监管部门": (JINWU, "管理方"),
    "金屋大厦物业": (JINWU, "管理方"),
    "金屋大厦物业/管理方": (JINWU, "管理方"),
    # 烤肉店：起火点也是被批捕的责任方，统称归到一处，不按店名拆（店名多是转述不准）
    "烤肉店": (JINWU_BBQ, "企业"),
    "金屋大厦烤肉店": (JINWU_BBQ, "企业"),
    "金屋大厦烧烤店": (JINWU_BBQ, "企业"),
    "金屋大厦餐饮店": (JINWU_BBQ, "企业"),
    "春天烤肉": (JINWU_BBQ, "企业"),
    "尹三顺韩式自助烤肉": (JINWU_BBQ, "企业"),
    "九田家黑牛烤肉": (JINWU_BBQ, "企业"),
    "大叹号烤肉": (JINWU_BBQ, "企业"),
    "青牧人家·齐齐哈尔鲜肉鲜切烤肉自助": (JINWU_BBQ, "企业"),
    "太原某烤肉店": (JINWU_BBQ, "企业"),
    "烤肉店负责人": (JINWU_BBQ, "企业"),
    "烤肉店负责人隆某": (JINWU_BBQ, "企业"),
    # 明确不登记（留给人工）：太原豪生国际酒店 / 豪生酒店 / 豪生国际大酒店/涉事物业公司
    # ——"豪生"本身是酒店品牌，可能是楼内另一家经营主体，先不动。
}

KEYS = ("豪生", "安华信", "昌通", "金屋", "烤肉")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    conn = _db.get_conn()
    alias = load_aliases(conn)

    rows = conn.execute(
        """SELECT owner, COUNT(*) n, SUM(sentiment='neg') neg
             FROM analyses WHERE owner IS NOT NULL AND owner <> ''
            GROUP BY owner ORDER BY n DESC""").fetchall()
    hit = [r for r in rows if any(k in (r[0] or "") for k in KEYS)]

    todo = [(r[0], SEED[r[0]], r[1], r[2] or 0) for r in hit if r[0] in SEED]
    skip = [r for r in hit if r[0] not in SEED]

    print(f"命中 {len(hit)} 种写法，将登记 {len(todo)} 种，未登记 {len(skip)} 种\n")
    last = None
    for raw, (ent, role), n, neg in todo:
        if ent != last:
            print(f"【{ent}】")
            last = ent
        print(f"  {n:>4} 帖 {neg:>4} 负  {raw}  →  {display(ent, role.replace('+', '/'))}")
    if skip:
        print("\n未登记（需人工确认）：")
        for r in skip:
            print(f"  {r[1]:>4} 帖  {r[0]}")
    if not args.apply:
        print(f"\n[dry-run] 待写入 {len(todo)} 条，加 --apply 落库")
        return

    n = 0
    for raw, (ent, role), _, _ in todo:
        save_alias(conn, raw, ent, role, "2026-12-11 人工确认（豪生/金屋）")
        n += 1
    conn.commit()
    print(f"\n已写入 {n} 条 owner_alias（原有 {len(alias)} 条）")


if __name__ == "__main__":
    main()