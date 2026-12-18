# coding=utf-8
"""事件地点解析（2026-12-09）：给事件一个"在哪"的稳定口径。

为什么要它：12-09 用户指出 3·28 金屋大厦火灾（小店区亲贤北街）与 11·8 豪生国际
公寓火灾（迎泽区柳巷街道）地点完全不同，却被归成同一条事件。查下来不是治理台
合并流水的问题——系统里根本没有"地点"这一维：名称匹配、共享专名、模型判定都只
看名字，而两起事故都长成「太原＋某楼＋火灾」，名字永远分不开。

口径：
- 区县名直接认（十个县市区）；
- 地标按 config/word_libs/地标归区.txt 折算（与词云、区域热力图同一张表，
  不另立一套说法）；
- 归属冲突的判据放在 event_lifecycle._accident_conflict()：事故类事件两边地点
  都明确、却不在同一个区县 → 直接不许归并。

注意：这张表只用来「判差异」，不用来「猜同一」——同区不等于同一件事。
"""
from __future__ import annotations

from pathlib import Path

DISTRICTS = ("小店区", "迎泽区", "杏花岭区", "尖草坪区", "万柏林区",
             "晋源区", "清徐县", "阳曲县", "娄烦县", "古交市")

_LANDMARK_FILE = (Path(__file__).resolve().parent.parent
                  / "config" / "word_libs" / "地标归区.txt")

_landmarks: dict[str, str] | None = None


def landmarks() -> dict[str, str]:
    """地标 → 区县（读 config/word_libs/地标归区.txt，缺文件时为空表）。"""
    global _landmarks
    if _landmarks is None:
        table: dict[str, str] = {}
        if _LANDMARK_FILE.exists():
            for ln in _LANDMARK_FILE.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                key, val = ln.split("=", 1)
                key, val = key.strip(), val.strip()
                if key and val in DISTRICTS:
                    table[key] = val
        _landmarks = table
    return _landmarks


def districts(*texts) -> set[str]:
    """从若干段文本里认出区县集合（区县名直接命中 + 地标折算）。"""
    blob = " ".join(str(t or "") for t in texts)
    out: set[str] = {d for d in DISTRICTS if d in blob}
    for key, val in landmarks().items():
        if key in blob:
            out.add(val)
    return out


def label(*texts) -> str:
    """给治理台看的短标签：区县（命中的地标）。没认出来就返回空串，不硬猜。"""
    blob = " ".join(str(t or "") for t in texts)
    ds = [d for d in DISTRICTS if d in blob]
    marks = [k for k in landmarks() if k in blob]
    if not ds and not marks:
        return ""
    head = "、".join(ds) if ds else "、".join(sorted({landmarks()[k] for k in marks}))
    if marks:
        return f"{head}（{'、'.join(sorted(marks)[:3])}）"
    return head


# --------------------------------------------------------------------------- 事件级属地
# 2026-12-16：台账混入外地事件（河南滑县食堂、大同兽药猪肉、汾酒男篮…）的判定口径。
#
# 为什么不能直接用 posts.is_local：那是**帖级正文**判定，只回答「这句话里提没提太原」。
# 两个方向都会错：
#   ① 误放行——「山西太原韩先生向澎湃新闻反映，其父在山西吕梁某监狱…」正文提了太原，
#      判 is_local=1，但事件主体在吕梁。只用帖级闸的话这类条目照进台账。
#   ② 误拦截——女篮辱骂裁判在太原红灯笼体育馆，但正文写的是「山西女篮主场」，
#      188 帖里 171 帖判 is_local=0。只用帖级闸会把本地事件筛掉。
# 所以做成两档：先看事件自身的地点标签（place / 名称），认得出太原就放行；
# 认得出明确的外地就拦；两边都认不出时，才回落到「成员帖属地占比」这一票。
#
# 与采集端保持一致：山西各地市名一律视为「外地」（本地 = 太原市及所辖十县市区）。

# 山西省其余地市（太原除外）。事件名/地点里出现这些、且没有任何太原证据 → 外地。
SHANXI_OTHER = ("大同", "阳泉", "长治", "晋城", "朔州", "晋中", "运城", "忻州",
                "临汾", "吕梁")
# 山西其余地市下辖的县市区（2026-12-16 补）：「文水持箭杀人案」名称只写县名，
# 地市词表认不出，事件就混进了台账。只收确实会出现在事件名里的县级地名，
# 全量清单交给属地兜底词库维护；这里保证台账闸不漏。
SHANXI_COUNTY = ("文水", "交城", "孝义", "汾阳", "中阳", "柳林", "方山", "岚县",
                 "兴县", "临县", "石楼", "交口", "平遥", "介休", "祁县", "太谷",
                 "灵石", "昔阳", "和顺", "左权", "榆社", "寿阳", "平定", "盂县",
                 "襄垣", "屯留", "平顺", "黎城", "壶关", "长子", "武乡", "沁县",
                 "沁源", "高平", "泽州", "阳城", "陵川", "沁水", "山阴", "应县",
                 "右玉", "怀仁", "定襄", "五台", "代县", "繁峙", "宁武", "静乐",
                 "神池", "五寨", "岢岚", "河曲", "保德", "偏关", "原平", "曲沃",
                 "翼城", "襄汾", "洪洞", "古县", "安泽", "浮山", "吉县", "乡宁",
                 "大宁", "隰县", "永和", "蒲县", "汾西", "侯马", "霍州", "闻喜",
                 "稷山", "新绛", "绛县", "垣曲", "夏县", "平陆", "芮城", "永济",
                 "河津", "临猗", "万荣")
# 省外地名（只收高频、易与山西混淆的；不做通用地名匹配，避免误伤）。
OUTSIDE = ("河南", "河北", "山东", "陕西", "内蒙", "甘肃", "宁夏", "青海", "新疆",
           "四川", "云南", "贵州", "广西", "广东", "福建", "浙江", "江苏", "安徽",
           "江西", "湖南", "湖北", "辽宁", "吉林", "黑龙江", "海南", "西藏", "北京",
           "上海", "天津", "重庆", "香港", "澳门", "台湾")
# 国外（2026-12-16 补）：国际突发会被「山西/太原」相关词带进采集，再从摘要里
# 混进归组（实测「塞尔维亚军工爆炸」4 帖进了台账）。只收常见国名/城市，不做全量。
FOREIGN = ("塞尔维亚", "美国", "日本", "韩国", "俄罗斯", "乌克兰", "英国", "法国",
           "德国", "意大利", "西班牙", "印度", "巴基斯坦", "伊朗", "以色列", "土耳其",
           "埃及", "南非", "巴西", "阿根廷", "墨西哥", "加拿大", "澳大利亚", "新西兰",
           "泰国", "越南", "菲律宾", "马来西亚", "新加坡", "印尼", "朝鲜", "蒙古",
           "纽约", "华盛顿", "伦敦", "巴黎", "柏林", "东京", "首尔", "莫斯科",
           "贝尔格莱德", "基辅", "悉尼", "迪拜")
# 太原证据（用于「认得出太原就放行」）。
TAIYUAN = ("太原", "并州", "晋阳", "锦绣太原", "太忻")

# 判定结果三态，与 posts.is_local 同语义，便于前端沿用。
LOCAL, NONLOCAL, UNKNOWN = 1, 0, None


def _hit(blob: str, words) -> bool:
    return any(w in blob for w in words)


# 县级地名匹配的后接字黑名单（2026-12-16）：县名做子串匹配会撞上太原地名/店名，
# 实测「太原古县城」含「古县」、「汾西路」含「汾西」、「晋阳武乡村」含「武乡」、
# 「太原应县人家餐厅」含「应县」。这些词后面紧跟下列字符时，说明它是更长地名的
# 一部分，不是独立的外地县名，不能据此判外地。
_COUNTY_TAIL = ("城", "路", "街", "巷", "区", "镇", "村", "庄", "园", "河", "桥",
                "寺", "塔", "庙", "家", "人", "口")


def _hit_county(name: str, place: str) -> bool:
    """县级外地地名判定：要求该词不是更长地名的一部分（见 _COUNTY_TAIL）。"""
    for blob in (name, place):
        s = str(blob or "")
        if not s:
            continue
        for w in SHANXI_COUNTY:
            i = s.find(w)
            while i >= 0:
                nxt = s[i + len(w): i + len(w) + 1]
                if nxt not in _COUNTY_TAIL:
                    return True
                i = s.find(w, i + 1)
    return False


def event_scope(name: str = "", place: str = "", summary: str = "",
                keywords: str = "", name_latest: str = "") -> int | None:
    """事件级属地判定：1 太原属地 / 0 明确外地 / None 认不出。

    只看**地名证据**，不看成员帖——帖级判定由调用方作为兜底票另行提供。

    顺序（2026-12-16 实测调过）：
      ① 名称或地点字段写明太原/区县/地标 → 属地；
      ② 名称或地点字段写明外地地市 → **外地**。这一档必须排在「摘要提太原」
         之前：「吕梁服刑人员身亡」的摘要写着「山西太原韩先生向澎湃新闻反映」，
         若让摘要的太原证据先判，这条会被当成太原本地事留下来——但事在吕梁。
         事件发生地优先于当事人籍贯。
      ③ 摘要/关键词里才出现太原 → 属地（弱证据，兜「名称没地名但确实是本地事」）；
      ④ 都认不出 → None。

    2026-12-17 补 name_latest（只进第 ② 档，不进 ①）：
      e515  name=张恒反强拆案发声 / name_latest=陕西张恒反强拆案无罪判决及赔偿热议。
      `name` 里没有任何地名 → 第 ①② 都不命中 → 走到第 ③，摘要写着
      「在太原本地社媒引发广泛讨论」→ 判成属地，于是这条陕西的事进了太原台账，
      还是全库热度第一（182 万）。`name_latest` 是最新一天的标题，比 `name` 更常
      带地点（案发地往往在后续报道里才写清）。
      **只加进外地档不加进太原档**，是因为 `name` 才是稳定定名（见
      event_profile_v4.params_from_eid 的说明），拿口水话标题去「救回」属地
      容易把「太原人反映的外地事」误留；而拿它识别外地只是补充排除证据，
      方向上是收紧而非放宽。
    """
    nm = str(name or "")
    pl = str(place or "")
    nm2 = str(name_latest or "")
    head = f"{nm} {pl}"

    # ① 名称/地点里认得太原 → 属地
    if _hit(nm, TAIYUAN) or districts(nm) or districts(pl):
        return LOCAL
    # ② 名称/地点/最新名里认得外地 → 外地（先于摘要，见 docstring）
    if (_hit(f"{head} {nm2}", SHANXI_OTHER) or _hit(f"{head} {nm2}", OUTSIDE)
            or _hit(f"{head} {nm2}", FOREIGN) or _hit_county(nm, pl)):
        return NONLOCAL
    # ③ 摘要/关键词里的太原证据（弱）
    if _hit(f"{summary or ''} {keywords or ''}", TAIYUAN):
        return LOCAL
    return UNKNOWN


def event_scope_by_posts(local_n: int, nonlocal_n: int) -> int | None:
    """成员帖属地占这一票：**一条太原帖都没有**才判外地，否则不表态。

    为什么门槛放这么严（2026-12-16 实测调过）：这里只兜「事件名和地点都没写地名」
    的条目，本来就缺证据，再从帖级判一刀很容易错杀。反例是省域级事件——
    「山西多地低温降雪天气预警」9 条里只有 1 条带太原，但它确实覆盖太原，是本地
    该跟的预警；严格过半就会把它剔掉。反之河南滑县、大同猪肉这类 0 条太原帖的，
    一条太原都找不出来，剔掉不会有争议。

    即：宁可漏放一个外地事件（下次靠名称档拦住），也不要把覆盖本地的省域预警错杀。
    """
    if not local_n and not nonlocal_n:
        return None                # 帖级都没标过（老帖 is_local 全 NULL），不表态
    if local_n > 0:
        return None                # 有太原帖 → 不判外地
    return NONLOCAL                # 一条太原帖都没有 → 外地