/* 治理台手工画像入口烟测（2026-12-16）
   目的：确认「生成画像」按钮、分层角标、状态机渲染都没把它们改坏。
   做法：jsdom 加载 gov.html 的真实 DOM，桩掉 fetch 返回构造好的 /api/events，
        断言渲染结果。不碰网络、不碰数据库。 */
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const ROOT = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(ROOT, "web", "gov.html"), "utf8");

let pass = 0, fail = 0;
const A = (cond, msg) => { if (cond) { pass++; console.log("  OK  " + msg); }
                           else { fail++; console.log("  FAIL " + msg); } };

const EVENTS = [
  { id: 670, name: "太原祥云桥初雪景观", first_day: "2026-12-10", last_day: "2026-12-10",
    posts_total: 119, heat_total: 1534, risk: "低", status: "active", ev_type: "weather",
    domains: ["cityscape"], has_report: true, state: "done" },
  { id: 799, name: "迎泽区文庙改造强拆争议", first_day: "2026-12-13", last_day: "2026-12-14",
    posts_total: 3, heat_total: 0, risk: "高", status: "active", ev_type: "demo",
    domains: ["tourism", "gov"], has_report: true, state: "done" },
  { id: 796, name: "山西产妇打包出院", first_day: "2026-12-15", last_day: "2026-12-15",
    posts_total: 23, heat_total: 137, risk: "低", status: "active", ev_type: "topic",
    domains: [], has_report: false, state: "idle" },
  { id: 805, name: "山西司机凤梨库尔勒爱心接力", first_day: "2026-12-15", last_day: "2026-12-16",
    posts_total: 22, heat_total: 15915, risk: "低", status: "active", ev_type: "topic",
    domains: [], has_report: false, state: "running" },
];

// 领域清单由接口给（真源 config/domains.yaml），烟测里只放筛选用到的几个
const DOMAINS = [
  { id: "tourism", label: "文旅" }, { id: "entertainment", label: "娱乐" },
  { id: "sports", label: "体育" }, { id: "education", label: "教育" },
  { id: "livelihood", label: "民生" }, { id: "cityscape", label: "城市景观" },
  { id: "gov", label: "政务" },
];

const SEEN_URLS = [];   // 记录前端实际发出的请求，用来断言筛选参数真的传了

// 地点热度桩数据（回答「近一周太原哪里在玩」）
const PLACE_HEAT = {
  days: 7,
  by_district: { 晋源区: 104, 迎泽区: 77, 小店区: 12 },
  play_kinds: { 古建文物: 61, 逛街购物: 56, 逛吃美食: 46 },
  // 玩法 × 地点交叉表
  cross: {
    逛街购物: [["钟楼街", 38], ["柳巷", 21]],
    古建文物: [["晋祠", 42], ["钟楼街", 22]],
  },
  items: [
    { place: "晋祠", district: "晋源区", kind: "景区", posts: 60, pos_posts: 53,
      neu_posts: 7, neg_posts: 0, pos_ratio: 0.88, heat: 187, active_days: 7,
      play_kinds: ["古建文物", "逛吃美食"] },
    { place: "钟楼街", district: "迎泽区", kind: "商圈", posts: 38, pos_posts: 32,
      neu_posts: 5, neg_posts: 1, pos_ratio: 0.84, heat: 403, active_days: 7,
      play_kinds: ["逛街购物"] },
  ],
};

const dom = new JSDOM(html, {
  url: "http://127.0.0.1:8787/gov.html",
  runScripts: "dangerously",
  pretendToBeVisual: true,
  beforeParse(w) {
    w.fetch = async (url) => {
      const u = String(url);
      SEEN_URLS.push(u);
      let body = { items: [] };
      if (u.includes("/api/domains")) body = { items: DOMAINS };
      else if (u.includes("/api/place-heat")) {
        // 按区筛选时桩也过滤，才能测出「点区分组真的收窄」
        const m = /[?&]district=([^&]+)/.exec(u);
        const d = m ? decodeURIComponent(m[1]) : "";
        const its = d ? PLACE_HEAT.items.filter((x) => x.district === d)
                      : PLACE_HEAT.items;
        body = Object.assign({}, PLACE_HEAT, { items: its });
      }
      else if (u.includes("/api/events")) {
        // 桩里也按 domain 过滤，才能测出「选了文旅就只剩文旅事件」
        const m = /[?&]domain=([^&]+)/.exec(u);
        const d = m ? decodeURIComponent(m[1]) : "";
        body = { items: d ? EVENTS.filter((e) => (e.domains || []).includes(d))
                          : EVENTS };
      } else if (u.includes("/api/profile/status")) {
        body = { ok: true, eid: 670, state: "done", level: "hot", has_report: true,
                 msg: "画像已生成", posts: 119, heat_total: 1534 };
      } else if (u.includes("/api/profile")) {
        body = { ok: true, state: "running", msg: "开始生成", eid: 670 };
      }
      return { ok: true, status: 200, json: async () => body, text: async () =>
               JSON.stringify(body) };
    };
    w.HTMLElement.prototype.scrollIntoView = () => {};
  },
});

const w = dom.window, doc = w.document;

(async () => {
  await new Promise((r) => w.addEventListener("load", r, { once: true }));
  try { w.doSearch(); } catch (e) { /* 由断言兜 */ }
  await new Promise((r) => setTimeout(r, 200));

  console.log("== ① 事件列表带分层角标 ==");
  const items = [...doc.querySelectorAll("#elist .eitem")];
  A(items.length === EVENTS.length, "事件条目渲染：" + items.length + " / " + EVENTS.length);
  const tags = items.map((it) => (it.querySelector(".lvt") || {}).textContent || "");
  A(tags[0] === "热点", "119 帖 → 体量分支判热点（实得「" + tags[0] + "」）");
  A(tags[1] === "高风险·低热度", "3 帖 + risk=高 → 高风险·低热度（实得「" + tags[1] + "」）");
  A(tags[2] === "非热点", "23 帖 / 137 热 → 非热点（实得「" + tags[2] + "」）");
  A(tags[3] === "热点", "22 帖 / 15915 热 → 互动分支判热点（实得「" + tags[3] + "」）");

  console.log("== ② 按钮文案跟着画像状态走 ==");
  const btns = items.map((it) => it.querySelector(".pfbtn"));
  A(btns[0].textContent.trim() === "重新生成", "已有报告 → 「重新生成」（实得「"
    + btns[0].textContent.trim() + "」）");
  A(btns[2].textContent.trim() === "生成画像", "无报告 → 「生成画像」（实得「"
    + btns[2].textContent.trim() + "」）");
  A(btns[3].disabled === true && btns[3].textContent.trim() === "生成中…",
    "生成中 → 按钮禁用且显示「生成中…」（实得「" + btns[3].textContent.trim()
    + "」 disabled=" + btns[3].disabled + "）");

  console.log("== ③ 热度也展示出来了（点之前能判断值不值得看）==");
  const m0 = items[0].querySelector(".m").textContent;
  A(/119\s*帖/.test(m0) && /1534\s*热/.test(m0), "列表显示帖数与总热度：" + m0.trim().slice(0, 60));

  console.log("== ④ 分层角标不与 ev_key「键」标冲突 ==");
  // 「键」标是 .tag 但**不是** .tag.dom，两者必须能分开
  const withKey = items.filter((it) => it.querySelector(".tag:not(.dom)")).length;
  A(withKey === 0, "这批样本无 ev_key，不渲染「键」标（" + withKey + " 个）");
  const withDom = items.filter((it) => it.querySelector(".tag.dom")).length;
  A(withDom === 2, "670（城市景观）+ 799（文旅·政务）带领域角标，无领域的 796/805 不渲染（"
    + withDom + " 个）");

  console.log("== ⑤ 点击数不影响选中态（按钮 stopPropagation）==");
  const before = doc.querySelector(".eitem.on");
  btns[2].click();
  await new Promise((r) => setTimeout(r, 120));
  A(doc.querySelector(".eitem.on") === before, "点「生成画像」不会顺带选中该事件");

  console.log("== ⑥ 领域筛选条 ==");
  const chips = [...doc.querySelectorAll("#dombar .dchip")];
  A(chips.length === DOMAINS.length, "领域块渲染：" + chips.length + " / " + DOMAINS.length);
  A(chips.map((c) => c.textContent.trim()).join(",") === "文旅,娱乐,体育,教育,民生,城市景观,政务",
    "标签用中文名而不是 id（实得 " + chips.map((c) => c.textContent.trim()).join(",") + "）");
  A(chips.every((c) => !c.classList.contains("on")), "初始无选中（默认看全部）");
  // 未筛选时，多领域事件应把「非当前领域」都标出来
  const nm799 = items.find((it) => it.dataset.id === "799").querySelector(".nm");
  A(/文旅/.test(nm799.textContent) && /政务/.test(nm799.textContent),
    "多领域事件列出全部领域角标（" + nm799.textContent.replace(/\s+/g, " ").trim() + "）");

  console.log("== ⑦ 点领域块 → 真带上 domain 参数并只剩该领域 ==");
  chips[0].click();                                  // 文旅
  await new Promise((r) => setTimeout(r, 200));
  const lastUrl = SEEN_URLS.filter((u) => u.includes("/api/events")).pop() || "";
  A(/[?&]domain=tourism/.test(lastUrl), "请求带上 domain=tourism（实得 "
    + lastUrl.replace(/^.*\/api/, "/api") + "）");
  A(chips[0].classList.contains("on"), "所选块高亮");
  const after = [...doc.querySelectorAll("#elist .eitem")];
  A(after.length === 1 && after[0].dataset.id === "799",
    "只剩文旅事件：" + after.map((x) => x.dataset.id).join(","));
  // 选中文旅后，799 的文旅角标本该省掉，只留「政务」
  const nmAfter = after[0].querySelector(".nm").textContent;
  A(!/文旅/.test(nmAfter), "当前领域的角标不再重复显示（" + nmAfter.replace(/\s+/g, " ").trim() + "）");

  console.log("== ⑧ 再点一次取消筛选，回到全部 ==");
  chips[0].click();
  await new Promise((r) => setTimeout(r, 200));
  A(!chips[0].classList.contains("on"), "同块再点一次 → 取消高亮");
  A([...doc.querySelectorAll("#elist .eitem")].length === EVENTS.length,
    "回到全部 " + EVENTS.length + " 条");

  console.log("== ⑨ 领域 + 关键词是「与」关系 ==");
  chips[0].click();                                  // 文旅
  await new Promise((r) => setTimeout(r, 150));
  doc.getElementById("q").value = "文庙";
  w.doSearch();
  await new Promise((r) => setTimeout(r, 200));
  const both = SEEN_URLS.filter((u) => u.includes("/api/events")).pop() || "";
  A(/q=/.test(both) && /domain=tourism/.test(both),
    "两个条件同时传：" + both.replace(/^.*\/api/, "/api"));
  doc.getElementById("q").value = "";
  chips[0].click();                                  // 复位，避免影响后续断言
  await new Promise((r) => setTimeout(r, 150));

  console.log("== ⑩ 排序：选领域自动切体量序，可手动改回时间序 ==");
  A(doc.getElementById("btnSort").textContent.trim() === "按时间",
    "无筛选时默认「按时间」（实得「" + doc.getElementById("btnSort").textContent.trim() + "」）");
  chips[0].click();                                  // 文旅
  await new Promise((r) => setTimeout(r, 180));
  A(doc.getElementById("btnSort").textContent.trim() === "按体量",
    "选中领域后自动变「按体量」（实得「" + doc.getElementById("btnSort").textContent.trim() + "」）");
  const uSort = SEEN_URLS.filter((u) => u.includes("/api/events")).pop() || "";
  A(/[?&]sort=posts/.test(uSort), "请求带 sort=posts（" + uSort.replace(/^.*\/api/, "/api") + "）");
  doc.getElementById("btnSort").click();             // 手动改回时间
  await new Promise((r) => setTimeout(r, 180));
  A(doc.getElementById("btnSort").textContent.trim() === "按时间",
    "手动切换 → 「按时间」");
  const uSort2 = SEEN_URLS.filter((u) => u.includes("/api/events")).pop() || "";
  A(/[?&]sort=time/.test(uSort2), "请求带 sort=time（" + uSort2.replace(/^.*\/api/, "/api") + "）");

  console.log("== ⑪ 地点热度（哪里在玩 · 都在玩什么）==");
  const phRows = [...doc.querySelectorAll("#phTable tbody tr")];
  A(phRows.length === PLACE_HEAT.items.length,
    "地点榜渲染：" + phRows.length + " / " + PLACE_HEAT.items.length);
  A(phRows[0] && /晋祠/.test(phRows[0].textContent), "首行是晋祠（正面帖数最多）");
  const distRows = [...doc.querySelectorAll("#phDist .phrow")];
  A(distRows.length === 3, "按区分组渲染：" + distRows.length + " / 3");
  A(/晋源区/.test(distRows[0].textContent), "区级排序：晋源区第一（实得 "
    + distRows[0].textContent.replace(/\s+/g, " ").trim() + "）");
  const kindRows = [...doc.querySelectorAll("#phKinds .phrow")];
  A(kindRows.length === 3, "玩法分组渲染：" + kindRows.length + " / 3");
  A(/古建文物/.test(kindRows[0].textContent), "玩法排序：古建文物第一");
  // 推荐力度条：53 正面对 max=53 应是 100% 宽
  const bar0 = phRows[0].querySelector(".bar");
  A(bar0 && /width:100%/.test(bar0.getAttribute("style") || ""),
    "首行推荐力度条满格（" + (bar0 ? bar0.getAttribute("style") : "无") + "）");
  A(!!doc.querySelector("#phNote b"), "有口径说明块（不是光给一堆数字）");

  console.log("== ⑪b 玩法 × 地点交叉表（想玩哪类去哪儿）==");
  const pcx = [...doc.querySelectorAll("#phCross .pcx")];
  A(pcx.length === 2, "交叉表分成 " + pcx.length + " 类（逛街购物/古建文物）");
  // 按总帖量降序：逛街购物 59 > 古建文物 64？实为 64 > 59，故古建文物应在前
  A(/古建文物/.test(pcx[0].textContent),
    "按总帖量降序，古建文物(64) 在前（实得 "
    + (pcx[0] ? pcx[0].querySelector(".hd span").textContent : "无") + "）");
  A(pcx[0] && /晋祠/.test(pcx[0].textContent), "古建文物类首个地点是晋祠");
  A(!!(pcx[0] && pcx[0].querySelector(".bb")), "每行有比例条");

  console.log("== ⑫ 点区分组 → 只留该区，再点取消 ==");
  distRows[1].click();                       // 迎泽区
  await new Promise((r) => setTimeout(r, 250));
  const uDist = SEEN_URLS.filter((u) => u.includes("/api/place-heat")).pop() || "";
  A(/district=/.test(uDist), "请求带上 district（" + uDist.replace(/^.*\/api/, "/api") + "）");
  const r2 = [...doc.querySelectorAll("#phTable tbody tr")];
  A(r2.length === 1 && /钟楼街/.test(r2[0].textContent),
    "只剩迎泽区的钟楼街（" + r2.map((x) => x.querySelector(".nm").textContent).join(",") + "）");
  [...doc.querySelectorAll("#phDist .phrow")].find(
    (x) => x.dataset.dist === "迎泽区").click();
  await new Promise((r) => setTimeout(r, 250));
  A([...doc.querySelectorAll("#phTable tbody tr")].length === PLACE_HEAT.items.length,
    "再点取消，回到全部");

  console.log("== ⑬ 天数切换会重新拉数 ==");
  const sel = doc.getElementById("phDays");
  sel.value = "30";
  sel.dispatchEvent(new w.Event("change"));
  await new Promise((r) => setTimeout(r, 250));
  const uD = SEEN_URLS.filter((u) => u.includes("/api/place-heat")).pop() || "";
  A(/days=30/.test(uD), "切到 30 天真的重新请求（" + uD.replace(/^.*\/api/, "/api") + "）");

  console.log("");
  console.log(fail === 0 ? "ALL PASS (" + pass + ")" : "FAIL " + fail + " / passed " + pass);
  process.exit(fail === 0 ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(1); });
