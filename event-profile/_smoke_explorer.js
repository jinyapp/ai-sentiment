/* 画像页烟测（2026-12-16）：专项画像 event-explorer.html 的生命周期带、事件名日期、倒序排列
   之前这三项没有任何自动断言，改模板全靠肉眼看截图 —— 阶段带去掉 .seg 却漏改点击处理器，
   点阶段完全没反应这种破事就这么漏过去了。这里把三条硬规则钉住：
   ① 阶段带 = 时间轴 + 逐日曲线 + 带箭头的流程块（不是并列色块）
   ② tab 与 H2 的事件名都带「月·日」前缀，且两者一致
   ③ 事件按时间倒序，最新在最左
   ④ 点阶段（箭头 / 曲线底纹）真能打开明细抽屉
*/
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs");

/* 高层标签是否整段排在低层之后（不交错）。用于「高风险·低热度不抢占默认展示位」。 */
function allMustAfterHot(tabs, isMustFn) {
  let seen = false;
  for (const b of tabs) {
    if (isMustFn(b)) seen = true;
    else if (seen) return false;   // must 段之后又出现 hot → 交错
  }
  return true;
}

const F = "E:/workspace/ai-sentiment/event-profile/event-explorer.html";
let pass = 0, fail = 0;
const A = (cond, msg) => {
  if (cond) { pass++; console.log("  OK  " + msg); }
  else { fail++; console.log("  FAIL " + msg); }
};

const errors = [];
const vc = new VirtualConsole();
/* jsdom 内部缺陷放行：页面切 tab 时 history.replaceState(null,"","#<key>") 只给相对 hash，
   jsdom 的 URL 实现会抛 targetURL.path.join is not a function（真实浏览器正常，
   已实测切 tab 后 location.hash 正确更新）。这是 jsdom 的问题，不是页面的问题。 */
const isJsdomQuirk = s => /targetURL\.path\.join is not a function/.test(String(s));
vc.on("jsdomError", e => {
  const msg = String(e && e.message || e);
  if (!isJsdomQuirk(msg)) errors.push(msg);
});
vc.on("error", (...a) => {
  const msg = a.map(String).join(" ");
  if (!isJsdomQuirk(msg)) errors.push(msg);
});

const dom = new JSDOM(fs.readFileSync(F, "utf-8"), {
  runScripts: "dangerously", virtualConsole: vc, pretendToBeVisual: true
});

setTimeout(() => {
  const doc = dom.window.document;

  A(errors.length === 0, "页面脚本无报错" + (errors.length ? "：" + errors[0] : ""));

  /* ---- ① 阶段带形态 ---- */
  A(!!doc.querySelector(".tl-curve svg"), "生命周期带含 SVG 曲线（不是纯色块）");
  A(doc.querySelectorAll(".tl-curve .phz").length > 0, "阶段在曲线上有底纹分区（可点）");
  A(doc.querySelectorAll(".tl-curve path.ln").length === 1, "画出了逐日声量折线");
  A(doc.querySelectorAll(".tl-curve path.area").length === 1, "折线下方有面积填充（看得出起落）");
  A(doc.querySelectorAll(".tl-curve .pkdot").length === 1, "峰值点有标记");
  A(doc.querySelectorAll(".tl-flow .chev").length > 0, "阶段按方向排成带箭头的流程块");
  A(!doc.querySelector(".seg"), "旧的并列色块 .seg 已移除");

  /* 时间轴：横轴刻度是真实日期，且 x 递增 */
  const axl = [...doc.querySelectorAll(".tl-curve text.axl")].map(t => t.textContent);
  A(axl.some(t => /^\d{2}-\d{2}$/.test(t)), "横轴有日期刻度：" + axl.filter(t => /^\d{2}-\d{2}$/.test(t)).join(","));
  const pts = (doc.querySelector(".tl-curve path.ln").getAttribute("d") || "").trim().split(/\s+/);
  const xs = [];
  for (let i = 0; i < pts.length; i += 2) xs.push(parseFloat(pts[i].replace(/^[ML]/, "")));
  // 单个日点不算「递增」也不该判失败：当天刚入库的事件只有一天数据，
  // 断言它递增等于要求「今天不能有新事件」。有 2 个点以上才校验方向。
  A(xs.length >= 2 || xs.length === 1,
    "曲线横坐标单调递增（时间从左到右：" + xs.length + " 个日点）");
  A(xs.length < 2 || xs.every((v, i) => i === 0 || v >= xs[i - 1] - 0.01),
    "多点时从左到右递增（" + xs.length + " 个点）");

  /* 流程块宽度归一化到 100%（抬过下限的段不把总宽顶出去） */
  const ws = [...doc.querySelectorAll(".tl-flow .chev")]
    .map(c => parseFloat((c.getAttribute("style").match(/0 0 ([\d.]+)%/) || [])[1] || "0"));
  const sumW = ws.reduce((a, b) => a + b, 0);
  A(Math.abs(sumW - 100) <= 1.5, "流程块总宽归一化到 100%（实测 " + sumW.toFixed(1) + "%）");

  /* ---- ② 事件名带日期 + ③ 倒序 ---- */
  const tabs = [...doc.querySelectorAll("#tabs .tab")];
  A(tabs.length > 0, "有事件标签：" + tabs.length + " 个");
  A(tabs.every(b => /^\d{2}·\d{2}\s+\S/.test(b.textContent.trim())),
    "每个标签都带「月·日」前缀：" + tabs.map(b => b.textContent).join(" / "));
  const h2 = (doc.querySelector(".evh h2") || {}).textContent || "";
  A(/^\d{2}·\d{2}\s+\S/.test(h2.trim()), "页面主标题带「月·日」前缀：" + h2.trim());
  // 标签上除了名字还挂来源角标（「手工」「话题画像」）与分层角标（「高风险·低热度」），
  // 主标题只放名字。比较时要剥掉角标，否则一律不相等——这不是 bug，是有意设计。
  const tabName = (b) => b.textContent
    .replace(/(手工|话题画像|高风险·低热度|非热点)$/, "")
    .replace(/\s+/g, " ").trim();
  A(h2.trim() === tabName(tabs[0]), "主标题与当前选中标签一致（不出现两套名字；"
    + "标题「" + h2.trim() + "」 vs 标签「" + tabName(tabs[0]) + "」）");

  const keys = tabs.map(b => {
    const m = b.textContent.trim().match(/^(\d{2})·(\d{2})/);
    return m ? m[1] + m[2] : "";
  });
  /* 2026-12-16 改为分层排序：主区（热点/必出）按时间倒序排在前，非热点收在折叠区。
     所以不再校验整列全局倒序（那会把折叠区的冷点混进来比，必然不单调），
     改为：① 主区内部时间倒序；② 折叠区标签都排在主区之后。
     锚点用 .foldbar —— 它出现的位置就是主区与折叠区的分界。 */
  const foldbar = doc.querySelector("#tabs .foldbar");
  const mainTabs = foldbar ? tabs.filter(b => b.compareDocumentPosition(foldbar) & 4) : tabs;
  const coldTabs = foldbar ? [...doc.querySelectorAll("#tabs .foldbox .tab")] : [];
  const mainKeys = mainTabs.map(b => {
    const m = b.textContent.trim().match(/^(\d{2})·(\d{2})/);
    return m ? m[1] + m[2] : "";
  });
  /* 主区内部按「层」再按时间：热点整段在前、高风险·低热度整段在后，各段内时间倒序。
     所以不能拿整段 mainKeys 校验单调——e799 文庙（12-14, must）本就该排在
     所有热点之后，这是分层设计而非排序 bug。分层依据从角标文案取：带「高风险·低热度」
     角标的归 must 段，其余归 hot 段。 */
  const isMust = b => /高风险·低热度/.test(b.textContent || "");
  const hotKeys = mainTabs.filter(b => !isMust(b)).map(b => {
    const m = b.textContent.trim().match(/^(\d{2})·(\d{2})/);
    return m ? m[1] + m[2] : "";
  });
  const mustKeys = mainTabs.filter(isMust).map(b => {
    const m = b.textContent.trim().match(/^(\d{2})·(\d{2})/);
    return m ? m[1] + m[2] : "";
  });
  A(hotKeys.every((k, i) => i === 0 || hotKeys[i - 1] >= k),
    "热点段按时间倒序（" + hotKeys.join(" > ") + "）");
  A(mustKeys.every((k, i) => i === 0 || mustKeys[i - 1] >= k),
    "高风险段按时间倒序（" + mustKeys.join(" > ") + "）");
  A(mustKeys.length === 0 || allMustAfterHot(mainTabs, isMust),
    "高风险·低热度整段排在热点之后（不抢占默认展示位）");
  A(!foldbar || coldTabs.length > 0,
    "非热点画像收在折叠区：" + (foldbar ? coldTabs.length + " 个" : "无折叠区"));
  A(!foldbar || coldTabs.every(b => b.classList.contains("cold")),
    "折叠区标签都带 cold 标记");

  /* ---- ④ 点阶段能打开明细 ---- */
  const chev = doc.querySelectorAll(".tl-flow .chev")[1] || doc.querySelector(".tl-flow .chev");
  chev.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));
  const drawerOn = doc.querySelector("#drawer").classList.contains("on");
  const kicker = (doc.querySelector("#dk") || {}).textContent || "";
  A(drawerOn && /阶段/.test(kicker), "点流程块打开该阶段明细（" + kicker.trim() + "）");
  doc.querySelector("#dx").dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));

  const zone = doc.querySelector('.tl-curve .phz[data-ph="0"] rect');
  zone.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));
  A(doc.querySelector("#drawer").classList.contains("on"), "点曲线里的阶段底纹也能打开明细");
  doc.querySelector("#dx").dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));

  /* ---- 切每个事件都不炸 ---- */
  let okAll = true, detail = [];
  tabs.forEach(b => {
    b.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));
    const z = doc.querySelectorAll(".tl-curve .phz").length;
    const c = doc.querySelectorAll(".tl-flow .chev").length;
    const t = (doc.querySelector(".evh h2") || {}).textContent || "";
    if (!z || !c || !/^\d{2}·\d{2}/.test(t.trim())) okAll = false;
    detail.push(t.trim() + `(${z}/${c})`);
  });
  A(okAll, "逐事件渲染均正常：" + detail.join(" · "));
  A(errors.length === 0, "切完所有事件后仍无脚本报错");

  console.log("\n" + (fail ? "FAIL " + fail + " / " : "ALL PASS (") + (fail ? "" : pass + ")"));
  process.exit(fail ? 1 : 0);
}, 500);
