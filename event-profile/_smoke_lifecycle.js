/* 生命周期页烟测（2026-12-17）：event-lifecycle.html
   背景：12-17 给这页加了「历史档案」区（closed 事件用 event_days 画日粒度曲线），
   但这一页此前**完全没有自动断言** —— 改模板全靠肉眼看。档案区混进专项报告区、
   或空 nodes 导致脚本报错，都不会被发现。这里钉住四条：
   ① 两组标签分开渲染，专项在前、档案在后，不交错
   ② 档案区标签带 .arc 类（虚线段落，视觉上与专项区分）
   ③ 点档案事件能正常渲染，且出现「历史档案」说明块
   ④ 档案事件没有 nodes/verdicts 也不报错（模板用了 `` 兜底，要真的兜住）
*/
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs");
const path = require("path");

const HTML = path.join(__dirname, "event-lifecycle.html");
let pass = 0, fail = 0;
function A(ok, msg) {
  if (ok) { pass++; console.log("  OK  " + msg); }
  else { fail++; console.log("  FAIL " + msg); }
}

const errs = [];
const vc = new VirtualConsole();
vc.on("jsdomError", (e) => errs.push(String(e && e.message || e)));
vc.on("error", (...a) => errs.push(a.join(" ")));

const dom = new JSDOM(fs.readFileSync(HTML, "utf8"), {
  runScripts: "dangerously",
  virtualConsole: vc,
  url: "http://127.0.0.1:8787/event-profile/event-lifecycle.html",
});
const doc = dom.window.document;

console.log("== ① 两组标签分组渲染 ==");
const groups = [...doc.querySelectorAll(".tabgrp")].map((x) => x.textContent);
A(groups.length === 2, `两组分组标题（实际 ${groups.length} 组：${groups.join(" | ")}）`);
A(/专项报告/.test(groups[0] || ""), "第一组是专项报告");
A(/历史档案/.test(groups[1] || ""), "第二组是历史档案");

const tabs = [...doc.querySelectorAll(".tab")];
const arcTabs = tabs.filter((b) => b.classList.contains("arc"));
const liveTabs = tabs.filter((b) => !b.classList.contains("arc"));
A(liveTabs.length > 0, `专项标签 ${liveTabs.length} 个`);
A(arcTabs.length > 0, `档案标签 ${arcTabs.length} 个`);

console.log("== ② 不交错：所有档案标签都在专项之后 ==");
const idxFirstArc = tabs.findIndex((b) => b.classList.contains("arc"));
const idxLastLive = tabs.map((b) => b.classList.contains("arc")).lastIndexOf(false);
A(idxFirstArc > idxLastLive, `首个档案(${idxFirstArc}) 在末个专项(${idxLastLive}) 之后`);

console.log("== ③ 点档案事件能渲染 ==");
const arcBtn = arcTabs[0];
A(!!arcBtn, "存在档案标签可点");
if (arcBtn) {
  arcBtn.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));
  const app = doc.getElementById("app");
  A(!!app.querySelector(".arcnote"), "出现「历史档案」说明块");
  A(/历史档案/.test(app.textContent), "页面文案标明这是档案");
  A(!!app.querySelector(".chart svg"), "档案事件也画出了曲线");
  A(app.querySelectorAll(".ph").length > 0, "档案事件有阶段带（起—峰—落）");

  console.log("== ④ 空 nodes/verdicts 不报错、不留空壳 ==");
  // 档案区没有 nodes / verdicts，模板应整段不渲染，而不是留一个空标题
  const secs = [...app.querySelectorAll(".sec-h span")].map((x) => x.textContent);
  A(!secs.includes("关键节点"), "无节点时不渲染「关键节点」空段");
  A(!secs.includes("判定"), "无判定时不渲染「判定」空段");
}

console.log("== ⑤ 切换到专项报告仍正常 ==");
if (liveTabs[0]) {
  liveTabs[0].dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));
  const app = doc.getElementById("app");
  A(!app.querySelector(".arcnote"), "切回专项后档案说明块消失");
  A(!!app.querySelector(".chart svg"), "专项事件仍有曲线");
  A(app.querySelectorAll(".node").length > 0, "专项事件有关键节点");
}

console.log("== ⑥ 全程无脚本错误 ==");
A(errs.length === 0, `无 jsdom 错误（实际 ${errs.length} 条）`);
if (errs.length) errs.slice(0, 3).forEach((e) => console.log("       " + e.slice(0, 160)));

console.log(`\n${fail ? "FAILED" : "ALL PASS"} ${pass} / ${pass + fail}`);
process.exit(fail ? 1 : 0);
