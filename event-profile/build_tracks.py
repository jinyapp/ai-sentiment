# -*- coding: utf-8 -*-
"""把 reports/*-v4.json 灌进四轨页面，生成 event-tracks.html"""
import glob
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
REP = os.path.join(HERE, "reports")

cases = []
for path in sorted(glob.glob(os.path.join(REP, "*-v4.json"))):
    with open(path, encoding="utf-8") as f:
        cases.append(json.load(f))

# 有多个时按内容量排序，大的在前
cases.sort(key=lambda x: -x["event"]["posts"])

HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>事件四轨画像</title>
<style>
  :root{
    --ink:#1A2B4A; --accent:#C4553B; --paper:#F7F5F1; --line:#DED8CC; --mut:#758092;
    --soft:#FCFBF8; --green:#3E7A5E; --grey:#B8AE9A;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--paper);color:var(--ink);font-family:"Microsoft YaHei","PingFang SC",sans-serif;
       -webkit-font-smoothing:antialiased;padding:52px 60px 70px}
  .wrap{max-width:1320px;margin:0 auto}
  .kicker{font-size:12px;letter-spacing:.24em;color:var(--mut)}
  h1{font-size:40px;letter-spacing:-1px;margin:12px 0 8px;line-height:1.2}
  .sub{font-size:15px;color:var(--mut)}
  .tabs{display:flex;gap:8px;margin:24px 0 0;flex-wrap:wrap}
  .tab{padding:9px 18px;border:1px solid var(--line);background:transparent;border-radius:2px;
       font-size:14px;color:var(--mut);cursor:pointer;font-family:inherit}
  .tab:hover{border-color:var(--ink);color:var(--ink)}
  .tab.on{background:var(--ink);border-color:var(--ink);color:#fff}

  .nums{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin:30px 0 0}
  .num{background:var(--soft);border:1px solid var(--line);padding:18px 20px}
  .num b{display:block;font-size:38px;line-height:1;letter-spacing:-1.4px}
  .num span{display:block;font-size:12px;color:var(--mut);margin-top:8px}

  .sec{margin-top:38px}
  .sec-h{font-size:12px;letter-spacing:.2em;color:var(--mut);padding-bottom:10px;
         border-bottom:1px solid var(--line);margin-bottom:20px;display:flex;justify-content:space-between}
  .sec-h em{font-style:normal;letter-spacing:0;color:var(--mut)}

  /* 判定 */
  .verdict{display:grid;grid-template-columns:4px 1fr;gap:18px;background:#fff;
           border:1px solid var(--line);margin-bottom:12px;padding:0}
  .verdict .bar{width:4px;height:100%}
  .verdict .in{padding:16px 20px 16px 0}
  .verdict h3{font-size:17px;line-height:1.4;margin-bottom:8px}
  .verdict .ev{font-size:13px;color:#4E5D76;line-height:1.65}
  .verdict .ad{font-size:13px;color:var(--mut);line-height:1.65;margin-top:6px;
               border-top:1px dashed var(--line);padding-top:7px}
  .lv-red .bar{background:var(--accent)}
  .lv-yellow .bar{background:#C99A3E}
  .lv-info .bar{background:var(--grey)}
  .none{font-size:14px;color:var(--mut);padding:14px 0}

  /* 四轨 */
  .track{display:grid;grid-template-columns:96px 1fr;gap:14px;margin-bottom:12px;align-items:center}
  .track .lb{font-size:13.5px;color:#2C3E5C}
  .track .lb i{display:block;font-size:11.5px;color:var(--mut);font-style:normal;margin-top:2px}
  .rail{position:relative;height:34px;background:var(--soft);border:1px solid var(--line)}
  .rail .cell{position:absolute;top:0;bottom:0;width:1px;background:#EDE8DE}
  .rail .dot{position:absolute;top:50%;transform:translate(-50%,-50%);border-radius:50%;
             background:var(--ink);min-width:7px;min-height:7px;opacity:.85}
  .rail .dot.acc{background:var(--accent)}
  .rail .empty{position:absolute;left:12px;top:50%;transform:translateY(-50%);
               font-size:12px;color:var(--mut)}
  .axis{display:flex;justify-content:space-between;font-size:11px;color:var(--mut);
        margin:6px 0 0 110px;font-variant-numeric:tabular-nums}
  .tracknote{font-size:12.5px;color:var(--mut);line-height:1.7;margin-top:10px}

  /* 小时柱 */
  .hours{display:flex;align-items:flex-end;gap:3px;height:130px;
         border-bottom:1px solid var(--line);padding-bottom:2px}
  .hours .h{flex:1;background:var(--ink);opacity:.82;min-height:2px;position:relative}
  .hours .h.peak{background:var(--accent);opacity:1}
  .hlabel{display:flex;gap:3px;margin-top:6px}
  .hlabel span{flex:1;font-size:10px;color:var(--mut);text-align:center;white-space:nowrap;
               overflow:hidden;font-variant-numeric:tabular-nums}

  /* 子话题 */
  .tp{display:grid;grid-template-columns:120px 1fr 150px;gap:14px;align-items:center;
      font-size:13.5px;margin-bottom:9px}
  .tp .bar{height:18px;background:#EFEBE2}
  .tp .bar i{display:block;height:18px;background:var(--ink);opacity:.8}
  .tp .v{text-align:right;color:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}

  .foot{margin-top:44px;padding-top:16px;border-top:1px solid var(--line);
        font-size:11.5px;color:var(--mut);line-height:1.8}
  /* 回程入口（2026-12-14）：画像页由日报「专项报告」链入，原先只能靠浏览器后退 */
  .navbar{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--accent);
        text-decoration:none;margin-bottom:10px}
  .navbar:hover{text-decoration:underline}
</style>
</head>
<body>
<div class="wrap">
  <a class="navbar" href="/index.html">← 返回日报</a>
  <div class="kicker">EVENT PROFILE · TRACKS</div>
  <h1>事件四轨画像</h1>
  <div class="sub">官方、媒体、公众、问责各自走到哪一步，在哪里断的</div>
  <div class="tabs" id="tabs"></div>
  <div id="app"></div>
  <div class="foot">
    判定由规则产出，不是模型推断。每条都能回溯到具体数据。<br>
    官方轨只收「对本事件的表态」：培训、演练、宣传类稿件不计入，零命中标注「没采到」而非「没发」。
  </div>
</div>
<script>
const DATA = __DATA__;
const ORDER = Object.keys(DATA);
const LV = {red:["lv-red","必须处置"], yellow:["lv-yellow","建议处置"], info:["lv-info","口径提醒"]};

function esc(s){return (s||"").replace(/[<>&]/g,m=>({"<":"&lt;",">":"&gt;","&":"&amp;"}[m]));}

function daysBetween(a,b){
  const d1=new Date(a+"T00:00:00"), d2=new Date(b+"T00:00:00");
  return Math.round((d2-d1)/86400000);
}

function renderTracks(p){
  const d1=p.event.window[0], d2=p.event.window[1];
  const span=Math.max(1,daysBetween(d1,d2));
  const keys=["official","media","public","accuse"];
  let maxn=1;
  keys.forEach(k=>{const t=p.tracks[k]; Object.values(t.daily).forEach(v=>{if(v>maxn)maxn=v;});});
  let h="";
  keys.forEach(k=>{
    const t=p.tracks[k];
    const off=t.first_day?daysBetween(d1,t.first_day):0;
    let dots="";
    if(t.first_day){
      Object.entries(t.daily).forEach(([d,v])=>{
        const x=(daysBetween(d1,d)/span*100).toFixed(2);
        const sz=(6+Math.sqrt(v/maxn)*16).toFixed(1);
        dots+=`<span class="dot ${k==="accuse"?"acc":""}" style="left:${x}%;width:${sz}px;height:${sz}px"></span>`;
      });
    }
    const empty=t.first_day?"":`<span class="empty">窗口内未采集到</span>`;
    const meta=t.first_day?`${t.first_day.slice(5)} → ${t.last_day.slice(5)} · ${t.active_days} 天有动静 · ${t.n} 条`
                          :`0 条`;
    h+=`<div class="track"><div class="lb">${t.label}<i>${meta}</i></div>
        <div class="rail">${dots}${empty}</div></div>`;
  });
  h+=`<div class="axis"><span>${d1}</span><span>${d2}</span></div>`;
  return h;
}

function renderHours(p){
  const hs=p.hourly||[];
  if(!hs.length) return '<div class="none">窗口内没有可用的时间字段。</div>';
  const mx=Math.max(...hs.map(x=>x.posts));
  let bars="",labs="";
  hs.forEach((x,i)=>{
    const hpx=Math.max(2,Math.round(x.posts/mx*126));
    const peak=x.posts===mx?"peak":"";
    bars+=`<div class="h ${peak}" style="height:${hpx}px" title="${x.hour} · ${x.posts} 条"></div>`;
    const hh=x.hour.slice(11,13);
    labs+= hh==="00" ? `<span style="color:#1A2B4A">${x.hour.slice(5,10)}</span>` : `<span>${hh}</span>`;
  });
  return `<div class="hours">${bars}</div><div class="hlabel">${labs}</div>` +
    (hs.filter(x=>x.posts>0).length<3
      ? `<div class="tracknote">这条事件内容稀疏，72 小时内只有 ${hs.reduce((a,b)=>a+b.posts,0)} 条，柱子反映的是围观密度而不是事件节奏。</div>`
      : "");
}

function renderTopics(p){
  const ts=p.topics||[];
  if(!ts.length) return '<div class="none">没有配置子话题。</div>';
  const mx=Math.max(...ts.map(t=>t.posts));
  return ts.map(t=>`<div class="tp"><span>${esc(t.topic)}</span>
    <span class="bar"><i style="width:${(t.posts/mx*100).toFixed(0)}%"></i></span>
    <span class="v">${t.posts} 条 / ${t.comments} 评</span></div>`).join("");
}

function render(k){
  const p=DATA[k];
  const nv=p.verdicts||[];
  const red=nv.filter(v=>v.level==="red").length;
  let vh="";
  if(nv.length){
    vh=nv.map(v=>`<div class="verdict ${LV[v.level][0]}"><div class="bar"></div><div class="in">
      <h3>${esc(v.title)}</h3>
      <div class="ev">${esc(v.evidence)}</div>
      <div class="ad">${esc(v.advice)}</div></div></div>`).join("");
  }else{
    vh='<div class="none">没有触发任何规则。</div>';
  }
  document.getElementById("app").innerHTML=`
    <div class="nums">
      <div class="num"><b>${p.event.posts}</b><span>条内容</span></div>
      <div class="num"><b>${p.event.comments}</b><span>条评论（入库）</span></div>
      <div class="num"><b>${nv.length}</b><span>条判定 · 其中 ${red} 条必须处置</span></div>
      <div class="num"><b>${p.tracks.media.active_days}</b><span>天有媒体点名报道</span></div>
    </div>
    <div class="sec"><div class="sec-h"><span>判定</span><em>规则产出，可回溯</em></div>${vh}</div>
    <div class="sec"><div class="sec-h"><span>四条轨道</span><em>点的面积对应当日条数</em></div>${renderTracks(p)}
      <div class="tracknote">官方轨来自政务站采集；媒体轨只认「媒体账号 + 点名本事件」，个人号转媒体稿不算媒体发声；公众与问责两轨互斥，问责是公众内容里明确提出追问的那部分。</div>
    </div>
    <div class="sec"><div class="sec-h"><span>前 72 小时</span><em>每小时一条</em></div>${renderHours(p)}</div>
    <div class="sec"><div class="sec-h"><span>子话题</span><em>一条内容可归入多个话题，不互斥</em></div>${renderTopics(p)}</div>`;
}

const tabs=document.getElementById("tabs");
/* 事件名统一带「月·日」（2026-12-16）：与专项画像页 event-explorer 同一写法。
   日期取事件窗口首日；名字里已经写了日期的直接用名字，不重复加。 */
function mdPrefix(name, window){
  const s=String(name||"");
  if(/^\s*\d{1,2}\s*[·\-\.月\/]\s*\d{1,2}/.test(s)) return s;
  const d=String((window||[])[0]||"").slice(5);          // 2026-11-08 → 11-08
  const m=d.match(/^(\d{2})-(\d{2})$/);
  return m ? (m[1]+"·"+m[2]+" "+s) : s;
}

/* 事件按时间倒序（2026-12-16）：最新的排最左。排序键取标签上的「月·日」，
   与显示的日期一致；同一天再按成员帖数（大事件在前）。 */
const sortKey=k=>{
  const m=mdPrefix(DATA[k].event.name,DATA[k].event.window).match(/^(\d{2})·(\d{2})/);
  return (m?m[1]+m[2]:"00")+"|"+String(DATA[k].event.posts||0).padStart(6,"0");
};
const CASES=ORDER.slice().sort((a,b)=>sortKey(b).localeCompare(sortKey(a)));

CASES.forEach((k,i)=>{
  const b=document.createElement("button");
  b.className="tab"+(i===0?" on":"");
  b.textContent=mdPrefix(DATA[k].event.name, DATA[k].event.window);
  b.title=(DATA[k].event.window||[]).join(" 至 ");
  b.onclick=()=>{document.querySelectorAll(".tab").forEach(x=>x.classList.remove("on"));
                 b.classList.add("on");render(k);location.hash="case="+k;};
  tabs.appendChild(b);
});
/* 深链：#case=e762 直接打开某个事件（日报「专项报告」入口即用此定位）。
   与 build_lifecycle.py 的 #case= 约定保持一致。 */
function applyHash(){
  const h=location.hash.replace(/^#/,"");
  if(!h) return;
  const c=new URLSearchParams(h).get("case");
  if(c&&DATA[c]){
    const idx=CASES.indexOf(c);
    document.querySelectorAll(".tab").forEach((x,i)=>x.classList.toggle("on",i===idx));
    render(c);
  }
}
window.addEventListener("hashchange",applyHash);
applyHash();
if(!location.hash) render(CASES[0]);
</script>
</body>
</html>"""

out = os.path.join(HERE, "event-tracks.html")
HTML = HTML.replace("__DATA__", json.dumps({c["case"]: c for c in cases}, ensure_ascii=False))
with open(out, "w", encoding="utf-8") as f:
    f.write(HTML)
print("[ok]", out, len(HTML), "bytes", "cases:", len(cases))