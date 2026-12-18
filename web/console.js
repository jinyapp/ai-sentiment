/* 控制台公共脚本（2026-12-09）：顶部导航 + 当前模型端点切换。
   为什么用 JS 注入而不是每页手写：五张页面各写一遍导航，改一次要改五处；
   而且模型切换要 /api/llm，集中在这里一处取数即可。

   用法：页面 <head> 里引 console.css，body 末尾引 console.js，
   并给 body 加 data-page="traffic" 之类标记高亮当前页。 */
(function () {
  var TABS = [
    ["index", "/index.html", "日报大屏"],
    ["gov", "/gov.html", "事件治理"],
    ["crawl", "/crawl.html", "采集运行"],
    ["traffic", "/traffic.html", "流量与出口"],
    ["words", "/words.html", "词表看板"],
    ["bulletin", "/bulletin.html", "公告台账"],
    ["explorer", "/event-profile/event-explorer.html", "专项画像"],
    ["lifecycle", "/event-profile/event-lifecycle.html", "事件生命周期"]
  ];
  var cur = document.body.getAttribute("data-page") || "";

  function el(tag, cls, html) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html != null) e.innerHTML = html;
    return e;
  }

  var bar = el("nav", "cbar");
  bar.appendChild(el("span", "brand", "AI全网太原舆情监测感知系统"));
  TABS.forEach(function (t) {
    var a = el("a", t[0] === cur ? "on" : "", t[2]);
    a.href = t[1];
    bar.appendChild(a);
  });
  bar.appendChild(el("span", "grow"));

  var llm = el("span", "llm", '<span class="dot"></span><span class="cur">模型 …</span>');
  var sel = el("select");
  llm.appendChild(sel);
  bar.appendChild(llm);
  document.body.insertBefore(bar, document.body.firstChild);

  var dot = llm.querySelector(".dot"), curTxt = llm.querySelector(".cur");

  function paint(d) {
    var c = d.current || {};
    dot.className = "dot " + (c.alive ? "ok" : "bad");
    curTxt.textContent = "模型 " + (c.model || c.name || "未知") +
      " · " + (c.base_url || "").replace(/^https?:\/\//, "");
    curTxt.title = "来源 " + (c.source || "") + (c.note ? "｜" + c.note : "");
    sel.innerHTML = "";
    var auto = document.createElement("option");
    auto.value = "auto";
    auto.textContent = "自动（按可用性选）";
    sel.appendChild(auto);
    (d.endpoints || []).forEach(function (e) {
      var o = document.createElement("option");
      o.value = e.id;
      o.textContent = e.name + (e.alive ? " ✓" : " ×");
      sel.appendChild(o);
    });
    sel.value = (c.id === "env") ? "auto" : (c.id || "auto");
  }

  function load() {
    fetch("/api/llm").then(function (r) { return r.json(); })
      .then(paint)
      .catch(function () { curTxt.textContent = "模型：服务未响应"; dot.className = "dot bad"; });
  }

  sel.addEventListener("change", function () {
    var id = sel.value;
    fetch("/api/llm", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: id })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (d.ok) { load(); }
      else {
        alert("切换失败：" + (d.error || "未知原因"));
        load();
      }
    }).catch(function () { alert("切换请求失败"); load(); });
  });

  load();
})();