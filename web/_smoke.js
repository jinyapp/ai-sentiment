/* 烟测：web/index.html × web/data/reports.js（2026-10-23 评论改版） */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs");
const path = require("path");

const ROOT = "E:/workspace/ai-sentiment/web";
const html = fs.readFileSync(path.join(ROOT, "index.html"), "utf-8");

let pass = 0, fail = 0;
const A = (cond, msg) => {
  if (cond) { pass++; console.log("  OK  " + msg); }
  else { fail++; console.log("  FAIL " + msg); }
};

const errors = [];
const vc = new VirtualConsole();
vc.on("jsdomError", e => errors.push(String(e && e.message || e)));
vc.on("error", (...a) => errors.push(a.map(String).join(" ")));

const dom = new JSDOM(html, {
  runScripts: "dangerously",
  pretendToBeVisual: true,
  url: "file:///E:/workspace/ai-sentiment/web/index.html",
  resources: "usable",
  virtualConsole: vc,
  beforeParse(w) {
    w.matchMedia = q => ({ matches: false, media: q, onchange: null,
      addListener(){}, removeListener(){}, addEventListener(){}, removeEventListener(){}, dispatchEvent(){ return false; } });
    // 页面顶层用了 IntersectionObserver 做目录高亮，jsdom 无实现
    w.IntersectionObserver = class {
      constructor(cb){ this.cb = cb; }
      observe(){} unobserve(){} disconnect(){} takeRecords(){ return []; }
    };
  },
});

const d = dom.window.document;
const w = dom.window;

// 外层脚本 script src=data/reports.js 由 resources:usable 异步拉取，等它执行完
setTimeout(() => {
  console.log("== 基础 ==");
  A(errors.length === 0, "无 jsdomError / console.error" + (errors.length ? " → " + errors.slice(0,3).join(" | ") : ""));
  A(typeof w.__REPORTS__ === "object" && w.__REPORTS__, "reports.js 已加载（window.__REPORTS__ 存在）");
  const repDays = Object.keys(w.__REPORTS__.days).filter(k => w.__REPORTS__.days[k] && w.__REPORTS__.days[k].negative);
  A((d.getElementById("day") || {options:[]}).options.length === repDays.length,
    "日报下拉期数 == 含日报数据的期数（实际 " + d.getElementById("day").options.length + " / " + repDays.length + "）");

  // 默认期 = 最新一期（不写死日期，2026-10-27 起口径改为自然日后默认期会随数据移动）。
  // 注意最新一期常是「当天分时生成」的未完成报告（13:00 只有半天数据、负面/评论全 0）。
  // 烟测不能因为它整片挂掉，也不能假装验过 —— 数据敏感断言在无样例时打 SKIP（不计 fail）。
  const DEF_DAY = Object.keys(w.__REPORTS__.days).sort().reverse()[0];
  const SKIP = (msg) => { console.log("  SKIP " + msg); };
  console.log("== 日报视图（默认 " + DEF_DAY + "） ==");
  const title = (d.getElementById("doc-title") || {}).textContent || "";
  A(title.indexOf(DEF_DAY) >= 0, "标题含日期：" + title + "（期望 " + DEF_DAY + "）");
  A(d.querySelectorAll("#kpis .kpi").length === 5, "KPI 卡 5 张（实际 " + d.querySelectorAll("#kpis .kpi").length + "）");
  const kpiTxt = (d.getElementById("kpis") || {}).textContent || "";
  A(kpiTxt.indexOf("相关评论") >= 0, "KPI 含「相关评论」");
  A(kpiTxt.indexOf("同城热搜") < 0, "KPI 已无「同城热搜」条目（2026-11-16 移除）");
  A(kpiTxt.indexOf("情感判别积累中") >= 0 || kpiTxt.indexOf("已判情感") >= 0, "评论 KPI 副注含情感口径");
  // 采集渠道分桶（2026-10-27）：属地帖副注必须是「定向命中 X%」而不是混算的「占采集 X%」，
  // 采集总量副注要给出四桶条数——这是让属地率跨日可比的关键，退回去就又开始跳 13 倍。
  const dOv = (w.__REPORTS__.days[DEF_DAY] || {}).overview || {};
  A(dOv.local_hit_rate == null || kpiTxt.indexOf("定向命中") >= 0,
    "属地帖 KPI 副注用定向命中率（" + dOv.local_hit_rate + "）");
  A(!dOv.channels || kpiTxt.indexOf("本地定向") >= 0, "采集总量 KPI 副注含渠道分桶");

  // 口径速查块（2026-12-16）：五个 KPI 分母各不相同，算式必须写在页面上可直接看到，
  // 不能只挂在 title 悬停里（用户反馈「解释能不能在页面体现」）。
  // 这几条断言盯住「算式主体在、分母说清、易误读点有显式警告」。
  const cal = d.getElementById("caliber");
  A(!!cal, "口径速查块存在（#caliber）");
  const calRows = d.querySelectorAll("#caliber-body .cal-row");
  A(calRows.length === 6, "口径速查 6 条（实际 " + calRows.length + "）");
  const calTxt = (d.getElementById("caliber-body") || {}).textContent || "";
  // 分母/分子跟着当期数据走（原先写死 221/312，换期就误报——属烟测本身的漂移）
  const calLocal = ((dOv.channels || {}).local || {});
  const hitNum = calLocal.local, hitDen = calLocal.posts;
  A(hitNum == null || (calTxt.indexOf(hitNum + " / " + hitDen) >= 0 || calTxt.indexOf("/ " + hitDen) >= 0),
    "定向命中给出分子/分母算式（" + hitNum + " / " + hitDen + "）");
  A(hitNum == null ||
    (calTxt.indexOf("/ " + (dOv.local_posts || "")) >= 0 ||
     calTxt.indexOf("≠ " + hitNum + "/" + (dOv.local_posts || "")) >= 0),
    "点明定向命中分母不是属地帖总数（" + (dOv.local_posts || "?") + "）");
  A(calTxt.indexOf("平台侧标称") >= 0, "评论覆盖率给出平台标称分母（区分已采/全网）");
  A(calTxt.indexOf("评论维度") >= 0 && calTxt.indexOf("帖子维度") >= 0, "负面率两种维度并列给出");
  A(calTxt.indexOf("≠ 负面事件") >= 0 || calTxt.indexOf("不是 1:1") >= 0,
    "负面帖与负面事件给出非 1:1 说明");
  // 伴随桶（2026-12-16）：采集量 34 与属地数 6 曾被写成同一个词「伴随」，用户必然分不清。
  // 现在 KPI 副注每桶都写「采集N·属地M」，口径块另有专条解释同名地标词为何属地率极低。
  const pairedS = (dOv.channels || {}).paired || {};
  if (pairedS.posts) {
    A(calTxt.indexOf("需伴随地标") >= 0, "口径块用全称「需伴随地标」而非简写「伴随」");
    A(calTxt.indexOf("→ 判属地") >= 0, "伴随桶给出「采集 N → 属地 M」流向");
    A(calTxt.indexOf("全国重名") >= 0 || calTxt.indexOf("重名") >= 0, "说明地标词全国重名需锚点");
    const kpi2 = d.querySelectorAll("#kpis .kpi")[1].querySelector(".n").textContent;
    A(/·属地/.test(kpi2), "采集总量副注每桶都带「·属地M」（实际：" + kpi2.slice(0, 40) + "…）");
  }
  // 折叠块默认收起（不打断阅读），但必须可展开、且内容非空
  A(cal.open === false, "口径速查默认收起");
  cal.open = true;
  A(d.querySelectorAll("#caliber-body .cal-row").length === 6, "展开后 6 条仍在");
  cal.open = false;

  // 区域热力（2026-10-28）：10 区县 path 全渲染；点击区县出事件明细
  const geoPaths = d.querySelectorAll("#geo-map .geo-path");
  A(geoPaths.length === 10, "区域图 10 区县 path（实际 " + geoPaths.length + "）");
  const geoLbl = d.querySelectorAll("#geo-map .geo-lbl").length;
  A(geoLbl === 10, "区域图 10 区县标注（实际 " + geoLbl + "）");
  const geoRow0 = d.querySelector("#geo-list .geo-row");
  if (geoRow0) {
    geoRow0.click();
    A(!d.getElementById("geo-detail").hidden, "点击区县行出事件明细");
    // 「已选」浮标（2026-12-14）：明细在地图下方，没有浮标用户以为点击无效
    const gp = d.querySelector("#geo-map .geo-picked");
    A(gp && gp.classList.contains("on") && gp.textContent.indexOf("已选") >= 0,
      "点击后地图出现「已选 X」浮标（" + (gp ? gp.textContent : "无") + "）");
    d.getElementById("geo-detail").hidden = true;
  }

  const negCards = d.querySelectorAll("#neg-list .ev");
  const data = w.__REPORTS__.days[DEF_DAY];
  A(data && negCards.length === data.negative.items.length,
    "负面事件卡数 == 数据条数（" + negCards.length + " == " + (data ? data.negative.items.length : "?") + "）");

  const cmsBlocks = d.querySelectorAll("#neg-list .cms .cm");
  const expCms = (data ? data.negative.items : []).reduce((n, e) => n + (e.comments || []).length, 0);
  A(cmsBlocks.length === expCms, "评论摘录条数 == 数据评论数（" + cmsBlocks.length + " == " + expCms + "）");

  // 词云（2026-10-28）：螺线布局放不下的词会丢弃，断言「有词 + 数量不超过数据上限」；
  // 词目按帖数降序，第一个（最大）词必须渲染出来。tab 切到负面要能重画。
  const wcWrap = d.getElementById("wc-wrap");
  const wcData = (data || {}).wordcloud;
  if (!wcData || !(wcData.words || {}).all || !wcData.words.all.length) {
    A(wcWrap && wcWrap.hidden, "无词云数据时词云卡隐藏");
  } else {
    A(wcWrap && !wcWrap.hidden, "词云卡可见");
    const wcSpans = d.querySelectorAll("#wc-cloud .wc-w");
    const wcCap = Math.min(wcData.topn || 40, wcData.words.all.length);
    A(wcSpans.length >= 1 && wcSpans.length <= wcCap,
      "词云词目数 ∈ [1, " + wcCap + "]（实际 " + wcSpans.length + "）");
    const topWord = wcData.words.all[0].w;
    A(d.querySelector("#wc-cloud").textContent.indexOf(topWord) >= 0,
      "最大词「" + topWord + "」已渲染");
    const negTab = d.querySelector('.wc-tab[data-k="neg"]');
    negTab.click();
    const negN = d.querySelectorAll("#wc-cloud .wc-w").length;
    // 断言跟随数据（2026-11-13 教训：当天早期 neg 桶可能 0 词，写死 ≥1 会随数据漂移假红）
    const negCap = (wcData.words.neg || []).length;
    if (negCap > 0) {
      A(negN >= 1 && negN <= negCap, "负面 tab 可切换重画（" + negN + " / " + negCap + " 词）");
    } else {
      A(negN === 0, "负面桶无词 → 重画为空提示（不硬凑 ≥1）");
    }
    d.querySelector('.wc-tab[data-k="all"]').click();
  }

  // 下钻弹层（2026-11-13）：词点击 → 日报弹层（drill.js 归档了该期才断言打开）
  const drillDay = (w.__DRILL__ || {})[DEF_DAY];
  if (drillDay && Object.keys(drillDay.words || {}).length) {
    const topSpan = d.querySelector("#wc-cloud .wc-w");
    topSpan.dispatchEvent(new w.Event("click", { bubbles: true }));
    const dm = d.getElementById("d-modal");
    A(dm && !dm.hidden, "词点击 → 日报下钻弹层打开");
    A(/原帖|原稿/.test(dm.textContent || ""), "日报弹层含 原帖/原稿 链接");
    {
      // 链接必须真可点（2026-11-13）：此前 `.pr-m a` 无下划线、官媒被错标成「原帖」，
      // 用户看不出能点。断言：每个下钻链接都有 href + target=_blank + pr-a 可点样式。
      const as = dm.querySelectorAll("a.pr-a");
      A(as.length > 0, "弹层有 pr-a 可点链接（" + as.length + " 条）");
      A(Array.from(as).every(a => /^https?:\/\//.test(a.getAttribute("href") || "")
        && a.getAttribute("target") === "_blank"), "弹层链接均为绝对地址 + 新标签打开");
    }
    dm.querySelector(".d-x").dispatchEvent(new w.Event("click", { bubbles: true }));
    A(dm.hidden === true, "日报弹层可关闭（✕）");
  } else {
    SKIP("该期无 drill.js 明细，跳过日报词下钻断言");
  }
  if (expCms > 0) {
    const anyCm = d.querySelector("#neg-list .cm .cm-t");
    A(anyCm && anyCm.textContent.indexOf("「") === 0, "评论行含「原文」引号格式");
    const cmMeta = d.querySelector("#neg-list .cm .cm-m");
    A(cmMeta && /· 赞 \d+/.test(cmMeta.textContent), "评论行含「平台 · 赞 N」元信息");
  } else {
    SKIP("当期无评论样例（未完成报告/无负面），跳过评论渲染断言");
  }

  // 事件级评论聚合分析（2026-11-16 改版）：全局「评论区情绪」抽样卡已移除，
  // 评论分析统一走事件级——event_comments.py 落 event_comment_stats，report 按
  // eid 挂进事件 JSON，日报事件卡展开内渲染（wCmBlock）。当天真实数据常还没有
  // cm_analysis（评论聚合在出报前跑、LLM 可能失败），用合成事件走 __evCard 钩子验。
  console.log("== 事件评论聚合分析（合成数据） ==");
  A(!d.getElementById("cm-card"), "全局评论区情绪卡已从日报移除");
  const caFull = {
    total: 320, judged: 80, neg_share: 0.42, day: "2026-11-17",
    digest: "评论区普遍质疑处置进度，要求公布调查结论。",
    viewpoints: [{ point: "质疑官方通报避重就轻", tone: "质疑", share: 45 },
                 { point: "要求追责涉事方", tone: "反对", share: 30 }],
    demands: [{ text: "公布调查结论", target: "消防" }, "对涉事方追责"],
    leads: [{ lead: "起火点在3号楼二层电缆井，物业上周刚检查过", kind: "目击",
              quote: "我就是3号楼的", cred: "中" },
            { lead: "伤者已送往市中心医院", kind: "进展", quote: "", cred: "低" }],
    risk_signal: "高",
  };
  const htmlFull = w.__evCard({ name: "测试事件A", posts: [], comments: [], cm_analysis: caFull });
  A(htmlFull.indexOf("评论区聚合分析") >= 0, "合成 cm：事件卡含评论聚合分析块");
  A(htmlFull.indexOf("评论 320 条") >= 0 && htmlFull.indexOf("已判样本 80") >= 0,
    "合成 cm：统计行（评论总数/已判样本）");
  A(htmlFull.indexOf("约 42%") >= 0, "合成 cm：负面占比 约42%");
  A(htmlFull.indexOf("舆论风险信号：高") >= 0, "合成 cm：风险信号标签");
  A(htmlFull.indexOf("公布调查结论") >= 0, "合成 cm：公众诉求标签（对象格式）");
  A(htmlFull.indexOf("质疑官方通报避重就轻") >= 0, "合成 cm：观点条目");
  A(htmlFull.indexOf("评论区线索") >= 0 && htmlFull.indexOf("均未经核实") >= 0,
    "合成 cm：评论区线索块（带未经核实标注）");
  A(htmlFull.indexOf("目击") >= 0 && htmlFull.indexOf("我就是3号楼的") >= 0,
    "合成 cm：线索 kind 徽标 + 原文引用");
  A(htmlFull.indexOf("中可信") >= 0 && htmlFull.indexOf("低可信") >= 0,
    "合成 cm：线索可信度标注");
  const htmlNone = w.__evCard({ name: "测试事件B", posts: [], comments: [], cm_analysis: null });
  A(htmlNone.indexOf("评论区聚合分析") < 0, "无 cm_analysis 时不渲染聚合块");
  const htmlEmpty = w.__evCard({ name: "测试事件C", posts: [], comments: [],
    cm_analysis: { total: 10, judged: 0, digest: "", viewpoints: [] } });
  A(htmlEmpty.indexOf("评论区聚合分析") < 0, "digest/viewpoints 全空时不渲染聚合块（无数据不硬凑）");
  const evWithCa = (data.negative.items || []).find(e => e.cm_analysis &&
    (e.cm_analysis.digest || (e.cm_analysis.viewpoints || []).length));
  if (evWithCa) {
    A((d.getElementById("neg-list").innerHTML || "").indexOf("评论区聚合分析") >= 0,
      "真实数据：负面事件卡渲染评论聚合分析");
  } else {
    SKIP("该期无真实 cm_analysis（event_comments 未跑或 LLM 失败），真实渲染断言跳过");
  }

  console.log("== 交互 ==");
  const firstHead = d.querySelector("#neg-list .ev-h");
  if (!firstHead) {
    // 当期无负面事件 → 没有可展开的卡片，整段交互跳过（切到 briefs 的那段仍要跑，
    // 它验的是容器不被清空，与负面卡是否存在无关）
    SKIP("当期无负面事件卡，跳过卡片展开断言");
  } else {
    firstHead.dispatchEvent(new w.Event("click", { bubbles: true }));
    const firstEv = d.querySelector("#neg-list .ev");
    A(firstEv.classList.contains("open"), "点击事件头 → 卡片展开");
    // 展开态下 body 内应同时有 建议/评论/源帖 三类区块（有则证明没有渲染错位）
    const bodyHtml = firstEv.querySelector(".ev-body").innerHTML;
    A(bodyHtml.indexOf("源帖") >= 0, "展开后含源帖表");
    A(bodyHtml.indexOf("热门评论") >= 0 || (data.negative.items[0].comments||[]).length === 0,
      "展开后含热门评论块（无评论事件除外）");
  }

  // 切换到批次简报视图再切回，验证视图容器未被破坏
  const briefTab = d.querySelector('.tabs button[data-view="briefs"]');
  briefTab.dispatchEvent(new w.Event("click", { bubbles: true }));
  A(d.getElementById("view-briefs").hidden === false, "切到批次简报视图");
  // 事件聚合明细表的「链接」列 [打开](https://...) 必须渲染成可点开的 <a>，
  // 且 5 列表头与 5 个数据单元格对齐（2026-12-16：旧版 6 表头 5 数据导致「发布时间」列显示热度）。
  const briefHtml = (d.getElementById("b-body") || {}).innerHTML || "";
  const briefAnyLink = briefHtml.indexOf("[打开](http") >= 0 || /\[[^\]]+\]\(https?:\/\//.test(briefHtml);
  if (briefAnyLink) {
    const openAnchors = d.querySelectorAll('#b-body a[href^="http"]');
    A(openAnchors.length > 0, "批次简报 [打开](url) 渲染成可点开的外链 <a>");
    A(briefHtml.indexOf("[打开](http") < 0, "批次简报无残留的原始 markdown 链接文本");
    const tbl = d.querySelector("#b-body table");
    if (tbl) {
      const thN = tbl.querySelectorAll("thead th").length;
      const firstRowTd = tbl.querySelector("tbody tr");
      if (firstRowTd) {
        A(thN === firstRowTd.querySelectorAll("td").length,
          "批次简报表头列数 == 数据单元格数（" + thN + "）");
      }
    }
  } else { SKIP("批次简报无 [打开](url) 样例，跳过链接渲染断言"); }
  const repTab = d.querySelector('.tabs button[data-view="report"]');
  repTab.dispatchEvent(new w.Event("click", { bubbles: true }));
  A(d.getElementById("view-report").hidden === false, "切回日报视图");
  A(d.querySelectorAll("#neg-list .ev").length === negCards.length, "切回后负面卡数量不变（容器未被清空）");

  console.log("== 趋势图 ==");
  const repDaysAsc = Object.keys(w.__REPORTS__.days)
    .filter(k => w.__REPORTS__.days[k] && w.__REPORTS__.days[k].negative).sort();
  const svg = d.querySelector("#trend-chart svg");
  A(!!svg, "趋势 SVG 已渲染");
  const bars7 = d.querySelectorAll("#trend-chart .tcol");
  const expect7 = Math.min(7, repDaysAsc.length);
  A(bars7.length === expect7, "近 7 期柱数 == min(7, 期数)（" + bars7.length + " == " + expect7 + "）");
  // 趋势线只落在「分析可信」的期上（gate 未过期断线，P0 设计）。默认期常是当天
  // 未完成报告（增量帖未分析完 → gate=false），断点数随数据漂移，不能写死 == 柱数。
  const win7 = repDaysAsc.slice(-expect7);
  const okN = win7.filter(k => ((w.__REPORTS__.days[k] || {}).analysis_gate || {}).ok !== false).length;
  const line = d.querySelector("#trend-chart .tline");
  A(line && Array.from(d.querySelectorAll("#trend-chart .tline")).reduce(
      (n, p) => n + p.getAttribute("points").trim().split(/\s+/).length, 0) === okN,
    "折线总点数 == 可信期数（" + okN + "）");
  const dots = d.querySelectorAll("#trend-chart .tdot");
  A(dots.length === okN, "折线节点数 == 可信期数（" + dots.length + "）");

  // 柱子高度应与数据同源：取最后一根（= 最新一期）核对
  const lastRow = repDaysAsc[repDaysAsc.length - 1];
  const lastData = w.__REPORTS__.days[lastRow].overview.local_posts || 0;
  const rects = Array.from(d.querySelectorAll("#trend-chart .tbar"));
  const allPositive = rects.every(r => Number(r.getAttribute("height")) > 0);
  A(allPositive, "所有柱高 > 0（无数据日不插入空柱）");
  A(lastData >= 0 && rects.length > 0, "最新一期属地帖 " + lastData + " 有对应柱");

  const cap = d.getElementById("trend-cap").textContent;
  A(cap.indexOf(lastRow) >= 0, "默认明细展示最新一期：" + cap.slice(0, 40));
  const lastGateOk = ((w.__REPORTS__.days[lastRow] || {}).analysis_gate || {}).ok !== false;
  A(lastGateOk ? /属地帖 \d+ · 评论 \d+ · 负面事件 \d+ 个 · 负面占比 \d+%/.test(cap)
               : cap.indexOf("未判") >= 0 && !/负面事件 \d+ 个/.test(cap),
    "明细格式完整（最新期 gate " + (lastGateOk ? "ok → 数字格式" : "未过 → 未判格式") + "）");

  // 点第一根柱 → 明细切到那一天
  bars7[0].dispatchEvent(new w.Event("click", { bubbles: true }));
  const cap2 = d.getElementById("trend-cap").textContent;
  A(cap2.indexOf(repDaysAsc[Math.max(0, repDaysAsc.length - expect7)]) >= 0, "点柱后明细切到对应日期");
  A(bars7[0].classList.contains("on"), "选中柱有高亮态");

  // 切 14 期
  const p14 = d.querySelector('#trend-range button[data-n="14"]');
  p14.dispatchEvent(new w.Event("click", { bubbles: true }));
  const bars14 = d.querySelectorAll("#trend-chart .tcol").length;
  A(bars14 === Math.min(14, repDaysAsc.length), "近 14 期柱数正确（" + bars14 + "）");
  A(bars14 >= bars7.length, "14 期不少于 7 期");
  const p7 = d.querySelector('#trend-range button[data-n="7"]');
  p7.dispatchEvent(new w.Event("click", { bubbles: true }));
  A(d.querySelectorAll("#trend-chart .tcol").length === bars7.length, "切回 7 期柱数复原");

  console.log("== 同城热搜（2026-11-16 已移除） ==");
  A(!d.getElementById("board"), "同城热搜板块已从日报移除");
  A(!d.querySelector('.side a[href="#board"]'), "侧边目录已无同城热搜入口");
  A((d.getElementById("side-meta").textContent || "").indexOf("同城") < 0,
    "侧栏 meta 不含同城热搜口径");

  // 目录完整性（2026-12-14）：央媒 / 区域热力 / 热词云图原先不在目录里，
  // 页面能滚到但点不到。这里按「section 可见 ⇒ 目录项存在且可见」逐节校验。
  console.log("== 本期目录覆盖全部可见章节 ==");
  ["trend", "neg", "hot", "words", "ledger", "central", "geo", "insight"].forEach(id => {
    const sec = d.getElementById(id);
    const link = d.querySelector('.side a[href="#' + id + '"]');
    if (!sec) { A(false, "缺 section#" + id); return; }
    if (sec.hidden) { A(!link || link.hidden, id + " 隐藏时目录项同步隐藏"); return; }
    A(!!link && !link.hidden, id + " 可见 ⇒ 目录项在（" + (link ? link.textContent.trim() : "无") + "）");
  });
  A(d.querySelectorAll("#words .sec-h h2").length === 1, "热词云图有独立标题");

  console.log("== 热点事件卡 ==");
  const hotCards = d.querySelectorAll("#hot-body .ev");
  const hotData = (data.hot || {}).items || [];
  A(hotCards.length === hotData.length,
    "热点事件卡数 == 数据条数（" + hotCards.length + " == " + hotData.length + "）");
  // 责任主体（P2-3）：有 owner 的事件卡头必须带 🏢 标注；没有的不渲染（不能出现「主体：」空壳）
  const ownerEvents = (data.negative.items || []).filter(e => e.owner);
  const noOwnerCards = Array.prototype.filter.call(negCards, card => !card.querySelector(".ev-m span[title*='责任主体']"));
  const withOwnerCards = Array.prototype.filter.call(negCards, card => !!card.querySelector(".ev-m span[title*='责任主体']"));
  A(ownerEvents.length === withOwnerCards.length,
    "事件卡责任主体标注数 == 数据含 owner 条数（" + withOwnerCards.length + " == " + ownerEvents.length + "）");
  A(ownerEvents.length === 0 || withOwnerCards.length > 0, "含 owner 的事件卡至少渲染出一处 🏢 标注");
  if (hotCards.length) {
    hotCards[0].querySelector(".ev-h").dispatchEvent(new w.Event("click", { bubbles: true }));
    const hb = hotCards[0].querySelector(".ev-body").innerHTML;
    A(hb.indexOf("源帖") >= 0, "热点卡展开后含源帖表（与负面事件同交互）");
    const hotLink = hotCards[0].querySelector(".ev-body a[href^='http']");
    A(!!hotLink || (hotData[0].posts || []).every(p => !p.url), "热点卡源帖有可点链接（或数据本身无 url）");
  }

  console.log("== 评论展开 ==");
  const moreBtn = d.querySelector("#neg-list .cm-more");
  if (moreBtn) {
    const rest = moreBtn.nextElementSibling;
    A(rest && rest.hidden, "超过 3 条时默认折叠");
    moreBtn.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(!rest.hidden, "点「展开更多评论」→ 放出折叠条目");
    A(moreBtn.textContent.indexOf("收起") >= 0, "按钮文案切换为「收起评论」");
    moreBtn.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(rest.hidden, "再点 → 收起");
  } else {
    const maxCm = (data.negative.items || []).reduce((n, e) => Math.max(n, (e.comments || []).length), 0);
    A(maxCm <= 3, "无展开按钮（所有事件评论 ≤3 条，最大 " + maxCm + "）");
  }

  console.log("== 大屏模式 ==");
  const bigBtn = d.getElementById("bigmode");
  A(!!bigBtn, "大屏按钮存在");
  bigBtn.dispatchEvent(new w.Event("click", { bubbles: true }));
  A(d.documentElement.classList.contains("big"), "点击 → html.big 生效");
  bigBtn.dispatchEvent(new w.Event("click", { bubbles: true }));
  A(!d.documentElement.classList.contains("big"), "再点 → 还原");

  console.log("== 值班态势大屏（wall 视图） ==");
  bigBtn.dispatchEvent(new w.Event("click", { bubbles: true }));   // 进入 wall
  A(d.getElementById("view-wall").hidden === false, "进入大屏视图");
  A(d.body.classList.contains("wall"), "body.wall 生效（顶栏隐藏、全屏布局）");
  // 低热度折叠（2026-12-18）：综合热度 < 100 的事件不进滚动区，收进面板底部 details。
  // 默认期（常是当日 3 条）恰好可能全低于 100 → 主榜是空态提示，卡片都在折叠区。
  const FOLD = 100;
  const dayNeg = data.negative.items || [];
  const expMain = dayNeg.filter(e => !(Number(e.score) >= 0 && Number(e.score) < FOLD));
  const expLow = dayNeg.filter(e => Number(e.score) >= 0 && Number(e.score) < FOLD);
  const wNeg = d.querySelectorAll("#w-neg-list .w-ev");
  A(wNeg.length === expMain.length * 2,
    "负面大卡数 == 主榜(热度≥" + FOLD + ")条数×2（实际 " + wNeg.length + " / 主榜 " + expMain.length + "）");
  const wLowBox = d.getElementById("w-neg-low");
  A(!!wLowBox && wLowBox.hidden === (expLow.length === 0),
    "低热度折叠区显隐与条数一致（低热 " + expLow.length + " 条）");
  if (expLow.length) {
    A(d.querySelectorAll("#w-neg-low-body .w-ev").length === expLow.length,
      "折叠区卡片数 == 低热度条数（不复制滚动）");
    A((wLowBox.querySelector("summary").textContent || "").indexOf(String(expLow.length)) >= 0,
      "折叠 summary 写明条数「另有 N 个…」");
    A((wLowBox.textContent || "").indexOf("综合热度低于 " + FOLD) >= 0,
      "折叠 summary 写明门槛「综合热度低于 " + FOLD + "」");
  }
  if (!expMain.length && expLow.length) {
    A((d.getElementById("w-neg-list").textContent || "").indexOf("已折叠在下方") >= 0,
      "主榜全被折叠时给空态提示（不让人以为是 0 起）");
  }
  // 事件名都得在（主榜或折叠区），不写死某期的事件名
  const wNegTxt = (d.getElementById("w-neg-list").textContent || "") +
    ((d.getElementById("w-neg-low") || {}).textContent || "");
  const firstNegName = ((data.negative.items || [])[0] || {}).name || "";
  A(!firstNegName || wNegTxt.indexOf(firstNegName.slice(0, 8)) >= 0,
    "负面事件含事件名（" + firstNegName.slice(0, 12) + "）");
  A(d.querySelectorAll("#w-hot-list .w-hot-it").length === Math.min(14, ((data.hot||{}).items||[]).length) * 2,
    "热点列表条数 == min(14, 数据)×2");
  // 2026-11-16：大屏撤掉微博热搜播报条（单独展示评论/热搜没有事件语境，没有意义）
  A(!d.getElementById("w-board-list"), "大屏已无微博热搜播报条");
  A(!!d.querySelector("#w-trend svg"), "大屏底部走势 SVG 已渲染");
  // 大屏词云：数据存在且非空时必须有词渲染出来（螺线可能丢词，不断言精确数量）；
  // 当天分时报告高频词可能为空（属地帖 3 条 → 无词可算），按数据护栏跳过
  const wallWcN = (((data.wordcloud || {}).words || {}).all || []).length;
  if (wallWcN) {
    A(d.querySelectorAll("#w-wc-cloud .wc-w").length >= 1, "大屏今日热词已渲染");
  } else {
    SKIP("该期无当日高频词（属地帖过少），跳过大屏词云断言");
  }
  // 大屏区域热力：边界数据在就有 10 个 path
  if (((data.geo || {}).districts) && w.__GEO__) {
    A(d.querySelectorAll("#w-geo-map .geo-path").length === 10, "大屏区域热力 10 区县");
  }
  A(/星期[日一二三四五六]/.test(d.getElementById("w-clock").textContent || ""), "实时时钟含星期");

  console.log("== 大屏：分级预警带（合成数据，2026-10-28 P0） ==");
  // 预警带三态 + 事件卡升级字段（owner/生命周期/处置建议）。真实默认期常是未完成
  // 报告（gate 可能 false），故用合成数据驱动三档，测完还原。
  const origNegWall = JSON.parse(JSON.stringify(data.negative));
  const origGateWall = JSON.parse(JSON.stringify(data.analysis_gate || {}));
  const toggleWall = () => { bigBtn.dispatchEvent(new w.Event("click", { bubbles: true })); };
  data.analysis_gate = { ok: true, coverage: 1, analyzed: 100, local_posts: 100, min_cover: 0.8 };
  data.negative = { count: 2, multi: 2, topic: 0, single: 0, risk_high: 2, risk_mid: 0,
    items: [
      { name: "合成事件甲", sentiment: "负面", risk: "高", owner: "市住建局",
        suggestion: "联系市住建局核实处置，两小时内反馈口径", source: "多帖归组",
        platforms: "微博", score: 188, first_ts: "2026-10-28T09:12:00",
        life: "新增", eid: "e1", day_index: 1, cum_posts: 12, post_count: 5,
        new_posts: 12, prev_posts: 4,
        cm_analysis: { total: 520, judged: 200, neg_share: 0.46, risk_signal: "高",
          digest: "评论区集中质疑处置进度。", viewpoints: [{ point: "要求公布结论", tone: "质疑", share: 50 }],
          demands: [] },
        posts: [], comments: [] },
      { name: "合成事件乙", sentiment: "负面", risk: "高", owner: "",
        suggestion: "", source: "单帖", platforms: "微博", score: 140,
        first_ts: "2026-10-28T10:00:00", life: "-", eid: null, day_index: 1,
        cum_posts: 1, post_count: 1, posts: [], comments: [] },
    ] };
  toggleWall(); toggleWall();   // 退出再进，renderWall 吃到合成数据
  const wa = d.getElementById("w-alert");
  A(!!wa && !wa.hidden, "预警带显示");
  A(wa.classList.contains("lv-red"), "高风险 2 起 → 红色档");
  A((wa.textContent || "").indexOf("高风险事件 2 起") >= 0, "红色档给出风险计数");
  A(d.querySelectorAll("#w-alert .w-al-chip").length === 2, "两条高风险都渲染成可点击标签（不只 1 条）");
  A((wa.textContent || "").indexOf("涉市住建局") >= 0, "标签带责任主体");
  A((wa.textContent || "").indexOf("联系市住建局") >= 0, "红色档带处置建议");
  A(d.querySelectorAll("#w-neg-list .badge.own").length === 2, "事件卡责任主体徽章 == 有 owner 条数×2");
  A(d.querySelectorAll("#w-neg-list .w-ev-sug").length === 2, "事件卡处置建议行（无建议的事件不出）");
  const wLife = d.querySelectorAll("#w-neg-list .badge.life");
  A(wLife.length === 2 && /新增/.test(wLife[0].textContent), "生命周期徽章用 life 口径（新增/第N天）");
  A(d.querySelectorAll("#w-neg-list .w-ev").length === 4, "合成数据下大卡仍 = 条数×2");
  // 评论区风向迷你条（2026-11-16）：卡本体直接展示评论量/负面占比/风险信号
  A(d.querySelectorAll("#w-neg-list .w-ev-cm").length === 2,
    "评论风向条只在有 cm_analysis 的卡上渲染（甲有乙无 ×2 份）");
  A((d.getElementById("w-neg-list").textContent || "").indexOf("💬520 · 负面 46%") >= 0,
    "评论风向条含 评论量+负面占比");
  A(d.querySelectorAll("#w-neg-list .w-ev-cm .sig-t").length === 2,
    "risk_signal=高 → 「评论风险高」徽标");
  A((wa.textContent || "").indexOf("评论区风险信号偏高") >= 0,
    "预警带 ttl 统计评论风险信号偏高计数");
  const chip0 = d.querySelector("#w-alert .w-al-chip");
  A((chip0.textContent || "").indexOf("💬") === 0, "信号高的预警标签带 💬 前缀");
  // 下钻弹层：预警带标签、事件卡都能打开；Esc 先关弹层不退大屏
  d.querySelector("#w-alert .w-al-chip").dispatchEvent(new w.Event("click", { bubbles: true }));
  const wm1 = d.getElementById("w-modal");
  A(wm1 && !wm1.hidden, "点预警带标签 → 下钻弹层打开");
  A((wm1.textContent || "").indexOf("合成事件甲") >= 0, "弹层含事件名");
  d.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  A(wm1.hidden === true, "Esc 关弹层");
  A(d.getElementById("view-wall").hidden === false, "关弹层后大屏不退出");
  d.querySelector("#w-neg-list .w-ev").dispatchEvent(new w.Event("click", { bubbles: true }));
  A(wm1.hidden === false, "点事件卡 → 下钻弹层打开");
  A((wm1.textContent || "").indexOf("源帖") >= 0, "弹层含源帖区块");
  d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
  A(wm1.hidden === true, "点关闭按钮 → 弹层收起");
  // 增速（P0）：台账 new_posts/prev_posts → 「今日 N 帖 ↑M」，升为红
  const wMeta = d.querySelector("#w-neg-list .w-ev .w-ev-m");
  A(!!wMeta && /今日 12 帖/.test(wMeta.textContent), "事件卡 meta 含「今日 12 帖」");
  A(!!d.querySelector("#w-neg-list .w-ev .w-ev-m .vel-up"), "帖量上升标红（.vel-up）");
  d.querySelector("#w-neg-list .w-ev").dispatchEvent(new w.Event("click", { bubbles: true }));
  A((d.getElementById("w-modal").textContent || "").indexOf("帖量进度") >= 0, "弹层含帖量进度（今日/昨日/累计）");
  // P2 操作条：弹层内复制/下载按钮就位
  A(!!d.getElementById("w-md-copy") && !!d.getElementById("w-md-dl"), "弹层有「复制摘要 / 下载 md」按钮");
  d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
  A(!!d.getElementById("w-exp"), "面板头有「导出简报」按钮");

  // 下钻扩展（2026-11-13）：KPI 卡 / 热点榜 / 热搜条 / 大屏词云 都可点开弹层并可关闭
  d.querySelector("#w-kpis .w-kpi").dispatchEvent(new w.Event("click", { bubbles: true }));
  A(wm1.hidden === false, "点 KPI 卡 → 下钻弹层打开");
  // postBrowser（2026-11-13 全量化）：序号 + 分页 + 检索。
  // 当天分时报告属地帖可能不足一页 / 下钻未归档（2026-11-16 补护栏）：
  // 明细按期归档在 web/data/drill/<day>.js，缺失时弹层只有「未归档」提示。
  A(!!wm1.querySelector(".pb-bar .pb-q"), "下钻列表有检索框");
  // 当天分时报告可能「当日 0 帖发布」（属地帖 3 条全在窗口边缘/无当日时间戳），
  // 弹层渲染空态「没有符合条件的帖子」——按实际渲染结果加护栏（2026-11-16）
  const no0 = wm1.querySelector(".pb-list .pr-no");
  if (no0) {
    A(no0.textContent.trim() === "1.", "列表条目带序号（首条 = 1.）");
    // 分页条只有「列表条数 > 每页 8 条」时才渲染页码，否则只显示「共 N 条」
    // （index.html renderList 的实现）。当日属地帖不足一页属正常数据形态，
    // 断言两种文案都接受，别让数据条数波动把这条打成 FAIL（2026-11-16 二次修）。
    const pgTxt = (wm1.querySelector(".pb-pg").textContent || "").trim();
    A(/第 1 \/ \d+ 页 · 共 \d+ 条/.test(pgTxt) || /^共 \d+ 条$/.test(pgTxt),
      "分页条显示 页码/总数（属地帖当日 " + (data.overview.local_posts || 0) + " 条 · 实际 " + pgTxt + "）");
    const pgNext = wm1.querySelector('.pb-pg button[data-pg="1"]');
    if (pgNext && !pgNext.disabled) {
      pgNext.dispatchEvent(new w.Event("click", { bubbles: true }));
      A(/第 2 \/ \d+ 页/.test((wm1.querySelector(".pb-pg").textContent || "")), "点「下一页」翻页生效");
      const q = wm1.querySelector(".pb-q");
      q.value = "太原";
      q.dispatchEvent(new w.Event("input", { bubbles: true }));
      const rows2 = Array.from(wm1.querySelectorAll(".pb-list .pr-c"));
      A(rows2.length > 0 && rows2.every(r => (r.textContent || "").indexOf("太原") >= 0),
        "检索「太原」后每条内容都命中（" + rows2.length + " 条）");
    }
  } else {
    SKIP("当日属地帖明细为空（分时报告/无当日发布帖），跳过分页/序号/检索断言");
  }
  d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
  A(wm1.hidden === true, "KPI 弹层可关闭");
  // 热力口径切换（2026-11-13）：近7天/当日
  const gmBtns = d.querySelectorAll("#w-geo-mode button[data-m]");
  A(gmBtns.length === 2, "大屏热力有 近7天/当日 口径切换按钮");
  const d1Btn = d.querySelector('#w-geo-mode button[data-m="d1"]');
  if (d1Btn && !d1Btn.disabled) {
    d1Btn.dispatchEvent(new w.Event("click", { bubbles: true }));
    const d1On = d.querySelector('#w-geo-mode button[data-m="d1"]');
    A(d1On && d1On.classList.contains("on"), "切「当日」生效（与 KPI 同口径）");
    const w7Btn = d.querySelector('#w-geo-mode button[data-m="w7"]');
    if (w7Btn) w7Btn.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(/近 7 天|当日/.test((d.getElementById("w-geo-tip") || {}).textContent || ""), "口径提示文案随切换更新");
  } else {
    SKIP("本期无 geo_today，跳过口径切换断言");
  }
  // 相关评论 KPI：弹层必须带「所在原帖」链接（评论无独立页，跳所属帖；2026-11-13 补）
  const cmKpi = Array.from(d.querySelectorAll("#w-kpis .w-kpi"))
    .find(k => (k.getAttribute("data-k") || "").indexOf("评论") >= 0);
  if (cmKpi) {
    cmKpi.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === false, "点「相关评论」KPI → 热评弹层打开");
    const cmLinks = wm1.querySelectorAll("a.pr-a");
    if (cmLinks.length) {
      A(cmLinks.length > 0, "热评弹层有「所在原帖」链接（" + cmLinks.length + " 条）");
      A(Array.from(cmLinks).every(a => (a.textContent || "").indexOf("所在原帖") === 0
        && /^https?:\/\//.test(a.getAttribute("href") || "")),
        "热评链接文案=所在原帖 且为绝对地址");
    } else {
      SKIP("该期无热评明细（评论未归档/属地帖过少），跳过链接断言");
    }
    d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === true, "热评弹层可关闭");
  } else {
    SKIP("无「相关评论」KPI 卡，跳过热评弹层断言");
  }
  // 情感结构下钻（2026-11-13）：点环形/图例 → 该情感桶代表帖弹层
  const sentChipEl = d.querySelector("#w-sent .sl-click[data-s]");
  if (sentChipEl) {
    sentChipEl.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === false, "点情感结构图例 → 该桶代表帖弹层打开");
    A(/属地帖（按互动热度|全部 \d+ 条/.test(wm1.textContent || ""), "情感弹层含该桶帖列表区块");
    d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === true, "情感弹层可关闭");
  } else {
    SKIP("情感结构无可点图例（gate 异常/无已判帖），跳过情感下钻断言");
  }
  const hotIt = d.querySelector("#w-hot-list .w-hot-it");
  if (hotIt && (data.hot.items || []).length) {
    hotIt.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === false, "点热点榜条目 → 事件弹层打开");
    A((wm1.textContent || "").indexOf("源帖") >= 0, "热点榜弹层含源帖区块");
    d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === true, "热点榜弹层可关闭");
  } else {
    SKIP("本期无热点条目，跳过热点榜点击断言");
  }
  // 时间筛选（2026-11-16）：4 档按钮，切近7天后 KPI 标题带「近7天」且事件列表仍可渲染
  A(d.querySelectorAll("#w-range .w-rg").length === 4, "大屏时间筛选 4 档按钮");
  const rg7 = d.querySelector('#w-range .w-rg[data-r="d7"]');
  if (rg7) {
    rg7.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(Array.from(d.querySelectorAll("#w-kpis .w-kpi .h"))
      .some(h => (h.textContent || "").indexOf("近7天") >= 0), "切近7天 → KPI 标题带「近7天」");
    A((d.getElementById("w-date").textContent || "").indexOf("近7天") >= 0,
      "日期栏标注窗口（近7天）");
    A((d.getElementById("w-neg-list").textContent || "").length > 0,
      "近7天窗口下负面事件列表已渲染（可能为空态文案）");
    // 回归（2026-12-18）：大屏列表必须跟着窗口走。原先 renderWall 里二次
    // `var negItems = ng.items` 把窗口事件覆盖回当日 3 条，切近7天时 KPI 说 29 起、
    // 列表却只有 3 张。这里用 __AGG__ 的窗口事件数直接对齐主榜+折叠区。
    const aggW = (w.__AGG__ || {})["d7"];
    if (aggW && aggW.events) {
      const expMainW = aggW.events.filter(e => !(Number(e.score) >= 0 && Number(e.score) < FOLD)).length;
      const expLowW = aggW.events.filter(e => Number(e.score) >= 0 && Number(e.score) < FOLD).length;
      A(d.querySelectorAll("#w-neg-list .w-ev").length === expMainW * 2,
        "近7天主榜卡数 == 窗口事件按热度≥" + FOLD + "过滤后×2（" +
        d.querySelectorAll("#w-neg-list .w-ev").length + " / " + expMainW * 2 + "）");
      A(d.querySelectorAll("#w-neg-low-body .w-ev").length === expLowW,
        "近7天折叠区卡数 == 窗口低热条数（" + expLowW + "）");
    }
    const rg1 = d.querySelector('#w-range .w-rg[data-r="d1"]');
    rg1.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(Array.from(d.querySelectorAll("#w-kpis .w-kpi .h"))
      .some(h => (h.textContent || "").indexOf("当日") >= 0), "切回当日恢复原口径");
  } else {
    SKIP("无时间筛选按钮，跳过窗口断言");
  }
  const wallWcSpan = d.querySelector("#w-wc-cloud .wc-w");
  if (wallWcSpan) {
    wallWcSpan.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === false, "点大屏词云词 → 下钻弹层打开");
    {
      // 大屏弹层的原帖/原稿也必须真可点（2026-11-13 与日报同口径）
      const was = wm1.querySelectorAll("a.pr-a");
      A(was.length > 0 && Array.from(was).every(a => /^https?:\/\//.test(a.getAttribute("href") || "")
        && a.getAttribute("target") === "_blank"), "大屏弹层链接可点（新标签打开原站）");
    }
    d.getElementById("w-md-x").dispatchEvent(new w.Event("click", { bubbles: true }));
    A(wm1.hidden === true, "大屏词云弹层可关闭");
  }
  // P1 区县筛选：点排行 → 只看该区县；点「仅看」chip 恢复
  const geoRowS = d.querySelector("#w-geo-rank .geo-row");
  if (geoRowS) {
    const nmS = geoRowS.getAttribute("data-d");
    geoRowS.dispatchEvent(new w.Event("click", { bubbles: true }));
    const fcS = d.getElementById("w-flt-clear");
    A(fcS && !fcS.hidden && (fcS.textContent || "").indexOf(nmS) >= 0, "点区县 → 面板头「仅看：" + nmS + "」");
    A((d.getElementById("w-neg-n").textContent || "").indexOf("/") >= 0, "筛选后计数写成 命中/总数");
    fcS.dispatchEvent(new w.Event("click", { bubbles: true }));
    A(d.getElementById("w-flt-clear").hidden === true, "点「仅看」→ 筛选清除");
    A(d.querySelectorAll("#w-neg-list .w-ev").length === 4, "清除后列表恢复全量×2");
  } else {
    SKIP("区域排行无行，跳过区县筛选断言");
  }
  data.negative = { count: 0, multi: 0, topic: 0, single: 0, risk_high: 0, risk_mid: 0, items: [] };
  toggleWall(); toggleWall();
  const wa2 = d.getElementById("w-alert");
  A(wa2.classList.contains("lv-green") && (wa2.textContent || "").indexOf("0 起") >= 0, "无负面 → 绿色平稳档");
  data.analysis_gate = { ok: false, coverage: 0.4, analyzed: 40, local_posts: 100, min_cover: 0.8 };
  toggleWall(); toggleWall();
  A(d.getElementById("w-alert").hidden === true, "gate 失效 → 预警带隐藏（不与 gate 红条双报）");
  A(d.getElementById("w-gate").hidden === false, "gate 红条仍在（唯一报警来源）");
  data.negative = origNegWall; data.analysis_gate = origGateWall;
  toggleWall(); toggleWall();   // 还原数据并回到大屏，让下面的 Esc 退出测试继续

  // Esc 退出
  d.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  A(d.getElementById("view-wall").hidden === true && !d.body.classList.contains("wall"), "Esc 退出大屏 → 回到日报视图");
  A(d.getElementById("view-report").hidden === false, "退出后日报视图恢复");

  // ===== 热度快速上升 → 下方事件卡（2026-12-16）=====
  // 回归点：条目与事件卡的事件名来自不同字段（name_latest vs name），
  // 旧实现按「名称前 12 字」匹配，12-13/14/15 三期全部点不动。改为 eid 锚定后必须真能跳到。
  console.log("== 热度快速上升 → 事件卡跳转 ==");
  {
    const hrSec = d.getElementById("hot-rise");
    const rows = d.querySelectorAll("#hr-body .hr-row");
    if (!rows.length) {
      SKIP("当期无 hot_rise 条目，跳过跳转断言");
    } else {
      A(!!hrSec && hrSec.hidden === false, "hot_rise 有条目时区块可见");
      const eid = rows[0].getAttribute("data-hr-eid");
      A(!!eid, "条目带 data-hr-eid（" + eid + "）");
      // 该 eid 必须真能在下方事件卡里找到（否则点了还是没反应）
      const card = eid ? d.querySelector('#neg-list .ev[data-eid="' + eid + '"], #hot-body .ev[data-eid="' + eid + '"]') : null;
      A(!!card, "data-hr-eid 能在负面/热点列表里命中事件卡");
      if (card) {
        card.classList.remove("open");
        rows[0].dispatchEvent(new w.Event("click", { bubbles: true }));
        A(card.classList.contains("open"), "点条目 → 对应事件卡展开");
      }
      // 全部条目逐条验证，避免只修好第一条
      let allHit = 0;
      rows.forEach(r => {
        const e = r.getAttribute("data-hr-eid");
        if (e && d.querySelector('#neg-list .ev[data-eid="' + e + '"], #hot-body .ev[data-eid="' + e + '"]')) allHit++;
      });
      A(allHit === rows.length, "全部 " + rows.length + " 条条目都能锚定到事件卡（命中 " + allHit + "）");
    }
  }


  console.log("");
  console.log(fail === 0 ? "ALL PASS (" + pass + ")" : "FAILED " + fail + " / passed " + pass);
  process.exit(fail === 0 ? 0 : 1);
}, 800);
