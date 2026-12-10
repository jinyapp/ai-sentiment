/* 烟测：分析闸（2026-10-27）
 *
 * 目的：证明「分析链失效」时页面不会把「不知道」渲染成「没问题」。
 * 真实库现在覆盖率都是 100%，没法自然触发，所以这里直接篡改
 * window.__REPORTS__ 里的 analysis_gate 再触发重渲染。
 *
 * 断言三处：日报视图（红条 + KPI + 负面空态 + 趋势断线）、大屏（红条 + KPI + 负面色）、
 * 以及恢复后红条收起（避免误报常驻）。
 */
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
    w.IntersectionObserver = class {
      constructor(cb){ this.cb = cb; }
      observe(){} unobserve(){} disconnect(){} takeRecords(){ return []; }
    };
  },
});

const d = dom.window.document;
const w = dom.window;
const $ = s => d.querySelector(s);
const sel = s => d.querySelectorAll(s);

setTimeout(() => {
  A(errors.length === 0, "无 jsdomError / console.error" + (errors.length ? " → " + errors.slice(0, 3).join(" | ") : ""));

  const DAYS = (w.__REPORTS__ || {}).days || {};
  const DAY = Object.keys(DAYS).sort().reverse()[0];
  const dd = DAYS[DAY];
  A(!!dd, "取到默认期 " + DAY);

  // 备份原始 gate 与负面数据，测完恢复
  const origGate = JSON.parse(JSON.stringify(dd.analysis_gate || {}));
  const origNeg = JSON.parse(JSON.stringify(dd.negative || {}));

  // —— 模拟最坏情况：覆盖率 42%，且没有任何负面事件（正是 10-24~10-26 的真实样子）——
  dd.analysis_gate = { ok: false, coverage: 0.42, analyzed: 120, local_posts: 285, min_cover: 0.8 };
  dd.negative = Object.assign({}, dd.negative, { count: 0, items: [] });

  const daySel = d.getElementById("day");
  daySel.value = DAY;
  daySel.dispatchEvent(new w.Event("change", { bubbles: true }));

  console.log("== 日报视图：分析闸 ==");
  const gate = $("#ana-gate");
  A(gate && !gate.hidden, "红条可见（#ana-gate 未隐藏）");
  const gTxt = gate ? gate.textContent : "";
  A(gTxt.indexOf("分析链异常") >= 0, "红条含「分析链异常」");
  A(gTxt.indexOf("42%") >= 0, "红条给出实际覆盖率 42%");
  A(gTxt.indexOf("未判") >= 0, "红条说明结论为「未判」");
  A(gTxt.indexOf("285") >= 0 && gTxt.indexOf("120") >= 0, "红条给出属地帖 285 / 已分析 120");

  const kpis = sel("#kpis .kpi");
  // 2026-12-10：原先写死 6 张。之后「分析异常」那张 KPI 被撤掉、改成趋势图竖虚线占位
  // （见下方 tna-line 断言），_smoke.js 已同步成 5 张，这里漏改，导致烟测长期一条红。
  A(kpis.length === 5, "KPI 卡仍 5 张（" + kpis.length + "）");
  const negKpi = kpis[3], pctKpi = kpis[4];
  A(negKpi.querySelector(".v").textContent.trim() === "—", "负面事件 KPI 显示「—」而非 0");
  A(negKpi.querySelector(".n").textContent.indexOf("未判") >= 0, "负面事件 KPI 副注为「未判」");
  A(negKpi.classList.contains("is-na"), "负面事件 KPI 打上 is-na 态");
  A(pctKpi.querySelector(".v").textContent.trim() === "—", "负面占比 KPI 显示「—」");
  A(pctKpi.querySelector(".n").textContent.indexOf("不可外推") >= 0, "负面占比副注注明不可外推");

  console.log("== 日报视图：负面章节空态 ==");
  A((d.getElementById("neg-cnt").textContent || "").indexOf("未判") >= 0, "章节计数为「未判 · 分析覆盖不足」");
  const negList = d.getElementById("neg-list");
  A(!(negList.textContent || "").includes("✅"), "负面空态不再出现绿色 ✅");
  A(!!negList.querySelector(".empty.gate"), "负面空态换成红色拦截条");
  A((negList.textContent || "").indexOf("这不是「无负面」") >= 0, "空态明确写出「这不是无负面」");

  console.log("== 趋势图：该日断线 ==");
  A(sel("#trend-chart .tna-line").length >= 1, "分析异常日画出竖虚线占位");
  const dots = sel("#trend-chart .tdot").length;
  const cols = sel("#trend-chart .tcol").length;
  A(dots === cols - 1, "折线节点数 = 柱数-1（异常日不落点，" + dots + "/" + cols + "）");
  const pts = Array.from(sel("#trend-chart .tline")).reduce(
    (n, p) => n + p.getAttribute("points").trim().split(/\s+/).length, 0);
  A(pts === cols - 1, "折线总点数 = 可信日数（" + pts + "）");
  const cap = d.getElementById("trend-cap").textContent || "";
  A(cap.indexOf(DAY) >= 0, "明细默认停在本期：" + cap.slice(0, 30));
  A(cap.indexOf("未判") >= 0, "明细把负面事件写成「未判」");
  A(!/负面事件 \d+ 个/.test(cap), "明细没有把它写成「N 个」");
  A(!!$("#trend .tlegend .lg-na"), "图例临时多出「分析异常（负面未判）」");

  console.log("== 大屏：分析闸 ==");
  d.getElementById("bigmode").dispatchEvent(new w.Event("click", { bubbles: true }));
  A(d.getElementById("view-wall").hidden === false, "进入大屏视图");
  const wg = $("#w-gate");
  A(wg && !wg.hidden, "大屏红条可见");
  const wgTxt = wg ? wg.textContent : "";
  A(wgTxt.indexOf("分析链异常") >= 0 && wgTxt.indexOf("未判") >= 0, "大屏红条含「分析链异常 · 未判」");
  const wk = sel("#w-kpis .w-kpi");
  A(wk[1].classList.contains("na"), "大屏负面 KPI 为 na 态");
  A(wk[1].querySelector(".n").textContent.trim() === "未判", "大屏负面 KPI 数字位写「未判」");
  A((d.getElementById("w-neg-list").textContent || "").indexOf("✅") < 0, "大屏负面列表不再打 ✅");
  A((d.getElementById("w-neg-list").textContent || "").indexOf("未判") >= 0, "大屏负面列表写明未判");
  A((d.getElementById("w-neg-n").textContent || "").indexOf("未判") >= 0, "大屏负面标题计数为「未判」");
  A(!!d.querySelector("#w-trend .tna-line"), "大屏迷你走势同样断开");
  d.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));

  console.log("== 恢复：红条收起 ==");
  // 注意：默认期（当天未完成报告）现在可能本身 gate.ok=false（14:30 增量帖还没被分析）。
  // 恢复阶段要验证的是「ok=true 时红条收起」，所以显式给一个可信 gate，再用完恢复原值。
  dd.analysis_gate = { ok: true, coverage: 1, analyzed: origGate.analyzed || 100,
                       local_posts: origGate.local_posts || 100, min_cover: origGate.min_cover || 0.8 };
  dd.negative = origNeg;
  daySel.dispatchEvent(new w.Event("change", { bubbles: true }));
  A($("#ana-gate").hidden === true, "gate.ok=true → 红条隐藏");
  A(($("#ana-gate").textContent || "") === "", "红条内容被清空（无残留）");
  const kpis2 = sel("#kpis .kpi");
  A(kpis2[3].querySelector(".v").textContent.trim() !== "—", "负面事件 KPI 恢复为数字");
  A(!$("#trend .tlegend .lg-na"), "图例中的分析异常项被移除");
  A(sel("#trend-chart .tna-line").length === 0, "趋势图恢复连续");
  dd.analysis_gate = origGate;   // 还原（jsdom 实例随即销毁，仅为完整性）

  console.log("");
  console.log(fail === 0 ? "ALL PASS (" + pass + ")" : "FAILED " + fail + " / passed " + pass);
  process.exit(fail === 0 ? 0 : 1);
}, 800);
