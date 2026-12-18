# -*- coding: utf-8 -*-
"""把 reports/*-v4.json 拼成「事件全生命周期」页：event-lifecycle.html

和四轨页的区别：四轨页回答「谁在哪个轨道上说了多久」，这一页回答
「这件事从冒出苗头到没人再说，中间到底发生了什么」，并且每个点都能点开看原文。

数据全部来自 v4 报告（lifecycle / tracks / verdicts / topics / gov），
页面只是把它摊开，不在这里做任何推断。
"""
import glob
import json
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(HERE)
REP = os.path.join(HERE, "reports")
DB = os.path.join(ROOT_DIR, "data", "sentiment.db")

cases = []
for path in sorted(glob.glob(os.path.join(REP, "*-v4.json"))):
    with open(path, encoding="utf-8") as f:
        cases.append(json.load(f))
cases.sort(key=lambda x: -x["event"]["posts"])

# ── 档案区（2026-12-17）─────────────────────────────────────────────
# 专项报告只覆盖「在办 + 达标」的一小撮（12~18 件）。台账里另有几百条已结束但
# 值得回看的事件（e244 太原大风 55 帖、e560 初雪 468 帖），它们永远等不到 v4 报告，
# 因为 v4 要花 LLM、且只给 active/cooling 出。
#
# 这里不生成报告、不调模型，直接用 event_days（已有的天级聚合，710/710 覆盖）
# 画一条日粒度曲线，补成「历史档案」区。页面上与专项报告分区展示：
#   · 专项报告 = 有人工/模型判定（phases/verdicts/轨道），回答「怎么起来的」
#   · 历史档案 = 只有日粒度曲线与头部帖，回答「量有多大、什么时候爆的」
# 区别写在标签上，不混为一谈。
ARCHIVE_MIN_POSTS = 30      # 档案区帖数门槛（与 POSTS_BAR 同口径）
ARCHIVE_MIN_HEAT = 15000    # 或峰值热度（与 HEAT_BAR 同口径）
ARCHIVE_MAX = 120           # 最多收录几条，防止页面无限膨胀


def _load_archive(have_ids: set[int]) -> list[dict]:
    """从库里捞「已结束但体量够」的事件，用 event_days 拼最小生命周期。"""
    try:
        conn = sqlite3.connect(DB)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            """SELECT id, name, posts_total, heat_total, heat_peak, first_day, last_day,
                      sentiment, risk, status, summary
                 FROM events
                WHERE COALESCE(scope,-1) <> 0 AND IFNULL(digest,0)=0
                  AND status='closed'
                  AND ( IFNULL(posts_total,0) >= ?
                     OR ( IFNULL(posts_total,0) >= 10 AND IFNULL(heat_peak,0) >= ? ) )
                ORDER BY IFNULL(posts_total,0) DESC
                LIMIT ?""",
            (ARCHIVE_MIN_POSTS, ARCHIVE_MIN_HEAT, ARCHIVE_MAX * 2)).fetchall()
        out = []
        for r in rows:
            eid = int(r["id"])
            if eid in have_ids:
                continue
            days = conn.execute(
                """SELECT day, new_posts, cum_posts, day_heat
                     FROM event_days WHERE event_id=? ORDER BY day""",
                (eid,)).fetchall()
            if not days:
                continue
            daily = [{"date": d["day"], "posts": int(d["new_posts"] or 0)} for d in days]
            peak = max(daily, key=lambda x: x["posts"])
            out.append({
                "archive": True,
                "case": f"e{eid}",
                "eid": eid,
                "event": {
                    "name": r["name"] or f"e{eid}",
                    "posts": int(r["posts_total"] or 0),
                    "comments": 0,
                    "heat": int(r["heat_total"] or 0),
                    "window": [r["first_day"] or "", r["last_day"] or ""],
                },
                "summary": r["summary"] or "",
                "risk": r["risk"], "sentiment": r["sentiment"],
                "daily": daily,
                "lifecycle": {
                    "daily": daily,
                    "peak_day": peak["date"],
                    "phases": _archive_phases(daily),
                    "nodes": [],
                    "excluded_routine": 0,
                },
                "verdicts": [],
                "tracks": {},
                "topics": [],
                "gov": {},
            })
            if len(out) >= ARCHIVE_MAX:
                break
        return out
    except sqlite3.Error as e:
        print("[warn] 档案区读取失败:", e)
        return []
    finally:
        conn.close()


def _archive_phases(daily: list[dict]) -> list[dict]:
    """把日曲线粗切成「起—峰—落」三段。没有大模型判定，纯按日帖数分。

    故意只给三段，不做精细归因：档案区本来就不声称自己知道「为什么」，
    只呈现「什么时候有多少」。
    """
    if not daily:
        return []
    n = len(daily)
    pk = max(range(n), key=lambda i: daily[i]["posts"])
    seg = [(0, max(pk, 0)), (pk, pk), (pk, n - 1)]
    names = ["起始", "峰值", "回落"]
    out = []
    for (a, b), nm in zip(seg, names):
        if b < a:
            continue
        sl = daily[a:b + 1]
        tot = sum(x["posts"] for x in sl)
        if not sl:
            continue
        out.append({
            "name": nm,
            "start": sl[0]["date"], "end": sl[-1]["date"],
            "posts": tot, "comments": 0, "days": len(sl),
            "note": f"{len(sl)} 天内 {tot} 条",
            "items": [],
        })
    # 合并重复段（峰值只有一天时，起始与峰值同一天）
    merged = []
    for p in out:
        if merged and merged[-1]["start"] == p["start"] and merged[-1]["end"] == p["end"]:
            continue
        merged.append(p)
    return merged


_have = {int(c["case"][1:]) for c in cases
         if c.get("case", "").startswith("e") and c["case"][1:].isdigit()}
archive_cases = _load_archive(_have)
cases.extend(archive_cases)

HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>事件全生命周期画像</title>
<style>
  :root{
    --ink:#1A2B4A; --accent:#C4553B; --paper:#F7F5F1; --line:#DED8CC;
    --mut:#758092; --soft:#FCFBF8; --green:#3E7A5E;
    --off:#1A2B4A; --med:#4A6B7C; --pub:#8C8478; --acc:#C4553B;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:var(--paper);color:var(--ink);
       font-family:"Microsoft YaHei","PingFang SC",sans-serif;
       -webkit-font-smoothing:antialiased;padding:48px 56px 80px}
  .wrap{max-width:1280px;margin:0 auto}
  .kicker{font-size:12px;letter-spacing:.24em;color:var(--mut)}
  h1{font-size:38px;letter-spacing:-1px;margin:12px 0 8px;line-height:1.2}
  .sub{font-size:15px;color:var(--mut);line-height:1.7}
  .tabs{display:flex;gap:8px;margin:26px 0 0;flex-wrap:wrap}
  .tab{padding:9px 18px;border:1px solid var(--line);background:transparent;border-radius:2px;
       font-size:14px;color:var(--mut);cursor:pointer;font-family:inherit}
  .tab:hover{border-color:var(--ink);color:var(--ink)}
  .tab.on{background:var(--ink);border-color:var(--ink);color:#fff}
  /* 档案区标签：虚线段落 + 淡色，与专项报告区分开（2026-12-17） */
  .tabgrp{flex-basis:100%;font-size:11px;letter-spacing:.18em;color:var(--mut);
          margin:14px 0 2px;padding-top:10px;border-top:1px solid var(--line)}
  .tabgrp:first-child{margin-top:0;padding-top:0;border-top:none}
  .tab.arc{border-style:dashed;color:var(--mut)}
  .tab.arc:hover{border-color:var(--ink);color:var(--ink)}
  .tab.arc.on{background:var(--mut);border-color:var(--mut);color:#fff}
  .arcnote{margin:18px 0 0;padding:12px 16px;background:var(--soft);
           border-left:3px solid var(--mut);font-size:12.5px;color:var(--mut);line-height:1.7}

  /* 阶段带 */
  .phases{display:flex;margin:34px 0 0;gap:0;align-items:stretch}
  .ph{flex:1;background:var(--soft);border:1px solid var(--line);border-right:none;
      padding:16px 18px 15px;cursor:pointer;position:relative;min-width:0}
  .ph:last-child{border-right:1px solid var(--line)}
  .ph:hover{background:#fff}
  .ph.on{background:#fff;box-shadow:inset 0 3px 0 var(--accent)}
  .ph .nm{font-size:11.5px;letter-spacing:.18em;color:var(--mut)}
  .ph .dt{font-size:12px;color:var(--mut);margin-top:7px;font-variant-numeric:tabular-nums}
  .ph .nm2{font-size:26px;letter-spacing:-.6px;margin-top:6px;line-height:1}
  .ph .nm2 em{font-style:normal;font-size:13px;color:var(--mut);margin-left:4px;letter-spacing:0}
  .ph .ad{position:absolute;right:-7px;top:50%;transform:translateY(-50%);z-index:2;
          width:14px;height:14px;background:var(--paper);border-right:1px solid var(--line);
          border-bottom:1px solid var(--line);rotate:-45deg}
  .ph:last-child .ad{display:none}
  .phnote{font-size:12.5px;color:var(--mut);margin-top:12px;line-height:1.7}

  /* 曲线 */
  .chart{margin-top:30px;background:var(--soft);border:1px solid var(--line);padding:20px 20px 8px}
  svg{width:100%;display:block}
  .grid{stroke:#E8E2D6;stroke-width:1}
  .axl{font-size:10.5px;fill:#8B8578;font-variant-numeric:tabular-nums}
  .area{fill:rgba(26,43,74,.07)}
  .ln{fill:none;stroke:var(--ink);stroke-width:1.6}
  .nd{cursor:pointer}
  .nd circle{stroke:#fff;stroke-width:2}
  .nd text{font-size:10.5px;fill:#5A6577}

  /* 节点 */
  .sec{margin-top:40px}
  .sec-h{font-size:12px;letter-spacing:.2em;color:var(--mut);padding-bottom:10px;
         border-bottom:1px solid var(--line);margin-bottom:18px;
         display:flex;justify-content:space-between;align-items:baseline}
  .sec-h em{font-style:normal;letter-spacing:0;font-size:12px;color:var(--mut)}

  .nodes{display:grid;grid-template-columns:repeat(auto-fill,minmax(232px,1fr));gap:12px}
  .node{background:#fff;border:1px solid var(--line);padding:14px 16px 15px;cursor:pointer;
        border-top:3px solid var(--ink);transition:box-shadow .12s}
  .node:hover{box-shadow:0 2px 10px rgba(26,43,74,.09)}
  .node .lb{font-size:11px;letter-spacing:.12em;color:var(--mut);display:flex;
           align-items:center;gap:6px}
  .node .no{display:inline-flex;align-items:center;justify-content:center;
            width:16px;height:16px;border-radius:50%;background:var(--ink);color:#fff;
            font-size:10px;letter-spacing:0;flex:none}
  .k-peak .no{background:var(--accent)} .k-media .no{background:var(--med)}
  .k-first .no{background:#8C8478} .k-last .no{background:#B8AE9A}
  .node .ts{font-size:12px;color:#4E5D76;margin-top:8px;font-variant-numeric:tabular-nums}
  .node .tt{font-size:13.5px;line-height:1.6;margin-top:8px;
            display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
  .node .mt{font-size:11.5px;color:var(--mut);margin-top:9px}
  .k-first{border-top-color:#8C8478}
  .k-peak{border-top-color:var(--accent)}
  .k-official{border-top-color:var(--off)}
  .k-media{border-top-color:var(--med)}
  .k-last{border-top-color:#B8AE9A}

  /* 判定 */
  .verdict{display:grid;grid-template-columns:4px 1fr;gap:16px;background:#fff;
           border:1px solid var(--line);margin-bottom:10px}
  .verdict .bar{width:4px}
  .verdict .in{padding:14px 18px 14px 0}
  .verdict h3{font-size:16px;line-height:1.4;margin-bottom:6px}
  .verdict .ev{font-size:13px;color:#4E5D76;line-height:1.65}
  .verdict .ad{font-size:12.5px;color:var(--mut);line-height:1.6;margin-top:6px;
               border-top:1px dashed var(--line);padding-top:6px}
  .lv-red .bar{background:var(--accent)}
  .lv-yellow .bar{background:#C99A3E}
  .lv-info .bar{background:#B8AE9A}

  /* 条目 */
  .items{margin-top:2px}
  .it{display:grid;grid-template-columns:104px 1fr 96px;gap:14px;padding:11px 0;
      border-bottom:1px solid #EDE8DE;cursor:pointer;align-items:baseline}
  .it:hover{background:#fff}
  .it .t{font-size:12px;color:var(--mut);font-variant-numeric:tabular-nums}
  .it .c{font-size:13.5px;line-height:1.6;
         display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
  .it .r{font-size:11.5px;color:var(--mut);text-align:right}
  .dotx{display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:6px;
        vertical-align:middle}

  .empty{font-size:13.5px;color:var(--mut);padding:16px 0}

  /* 抽屉 */
  .mask{position:fixed;inset:0;background:rgba(26,43,74,.18);opacity:0;
        pointer-events:none;transition:opacity .18s;z-index:40}
  .mask.on{opacity:1;pointer-events:auto}
  .drawer{position:fixed;top:0;right:0;bottom:0;width:520px;max-width:92vw;background:var(--paper);
          border-left:1px solid var(--line);transform:translateX(101%);transition:transform .2s;
          z-index:41;display:flex;flex-direction:column}
  .drawer.on{transform:none}
  .dh{padding:22px 26px 16px;border-bottom:1px solid var(--line);display:flex;
      justify-content:space-between;align-items:flex-start;gap:12px}
  .dh .k{font-size:11px;letter-spacing:.2em;color:var(--mut)}
  .dh h2{font-size:17px;line-height:1.45;margin-top:8px}
  .x{border:none;background:none;font-size:22px;color:var(--mut);cursor:pointer;
     line-height:1;padding:2px 4px;font-family:inherit}
  .x:hover{color:var(--ink)}
  .db{overflow-y:auto;padding:20px 26px 40px}
  .meta{display:flex;flex-wrap:wrap;gap:18px;font-size:12.5px;color:#4E5D76;
        padding-bottom:16px;border-bottom:1px dashed var(--line);margin-bottom:18px}
  .meta b{font-weight:400;color:var(--mut);margin-right:5px}
  .txt{font-size:14px;line-height:1.95;white-space:pre-wrap;word-break:break-word}
  .jump{display:inline-block;margin-top:22px;font-size:13px;color:var(--accent);
        text-decoration:none;border-bottom:1px solid currentColor;padding-bottom:2px}
  .jump:hover{opacity:.75}

  .foot{margin-top:46px;padding-top:16px;border-top:1px solid var(--line);
        font-size:11.5px;color:var(--mut);line-height:1.85}
  /* 回程入口（2026-12-14）：画像页由日报「专项报告」链入，原先只能靠浏览器后退 */
  .navbar{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--accent);
        text-decoration:none;margin-bottom:10px}
  .navbar:hover{text-decoration:underline}
</style>
</head>
<body>
<div class="wrap">
  <a class="navbar" href="/index.html">← 返回日报</a>
  <div class="kicker">EVENT LIFECYCLE</div>
  <h1>事件全生命周期</h1>
  <div class="sub">从第一条现场画面到最后一句话，中间谁先动、谁后动、谁先撤。每个点都可以点开看原文。<br>
  仅展示已登记在事件卡并成功生成专项报告的事件；不是全部事件自动生成。<br>
  自动触发：太原属地、非综述、近 10 天仍活跃或降温，且满足「风险高／负面且累计 ≥40 帖／热度峰值 ≥5 万」任一条件；每天最多新增 4 个。已有报告的事件成员帖增长 ≥20% 才刷新。也可按事件编号强制生成。</div>
  <div class="tabs" id="tabs"></div>
  <div id="app"></div>
  <div class="foot" id="foot"></div>
</div>

<div class="mask" id="mask"></div>
<aside class="drawer" id="drawer">
  <div class="dh">
    <div><div class="k" id="dk">DETAIL</div><h2 id="dtt"></h2></div>
    <button class="x" id="dx" aria-label="关闭">×</button>
  </div>
  <div class="db" id="db"></div>
</aside>

<script>
const DATA = __DATA__;
const ORDER = Object.keys(DATA);
const TRACK_C = {official:"#1A2B4A", media:"#4A6B7C", public:"#8C8478", accuse:"#C4553B"};
const TRACK_N = {official:"官方", media:"媒体", public:"公众", accuse:"问责"};
const LV = {red:["lv-red","必须处置"], yellow:["lv-yellow","建议处置"], info:["lv-info","口径提醒"]};

function esc(s){return String(s==null?"":s).replace(/[<>&"]/g,
  m=>({"<":"&lt;",">":"&gt;","&":"&amp;",'"':"&quot;"}[m]));}
function nfmt(n){n=n||0;return n>=10000?(n/10000).toFixed(1)+"万":String(n);}
function dnum(a){return new Date(a+"T00:00:00").getTime();}

/* ---------- 抽屉 ---------- */
const mask=document.getElementById("mask"), drawer=document.getElementById("drawer");
function closeDrawer(){mask.classList.remove("on");drawer.classList.remove("on");}
mask.onclick=closeDrawer; document.getElementById("dx").onclick=closeDrawer;
document.addEventListener("keydown",e=>{if(e.key==="Escape")closeDrawer();});

function openDetail(o){
  document.getElementById("dk").textContent=o.kindLabel||"内容详情";
  document.getElementById("dtt").textContent=o.title||"（无标题）";
  const rows=[];
  if(o.ts) rows.push(`<span><b>时间</b>${esc(o.ts)}</span>`);
  if(o.platform) rows.push(`<span><b>平台</b>${esc(o.platform)}</span>`);
  if(o.author) rows.push(`<span><b>来源</b>${esc(o.author)}</span>`);
  if(o.track) rows.push(`<span><b>轨道</b><span class="dotx" style="background:${TRACK_C[o.track]||"#999"}"></span>${TRACK_N[o.track]||""}</span>`);
  if(o.likes||o.comments) rows.push(`<span><b>互动</b>赞 ${nfmt(o.likes)} · 评 ${nfmt(o.comments)}</span>`);
  if(o.heat) rows.push(`<span><b>热度</b>${nfmt(o.heat)}</span>`);
  let h=`<div class="meta">${rows.join("")}</div>`;
  h+=`<div class="txt">${esc(o.text||"这条没有正文。")}</div>`;
  if(o.url) h+=`<a class="jump" href="${esc(o.url)}" target="_blank" rel="noopener">打开原文 ↗</a>`;
  document.getElementById("db").innerHTML=h;
  document.getElementById("db").scrollTop=0;
  mask.classList.add("on");drawer.classList.add("on");
}

/* ---------- 曲线 ---------- */
function chart(p){
  const lc=p.lifecycle, days=(lc.daily&&lc.daily.length)?lc.daily:p.daily;
  if(!days.length) return '<div class="empty">没有可画的时间序列。</div>';
  const W=1180,H=210,L=44,R=16,T=16,B=30;
  const n=days.length;
  const mx=Math.max(...days.map(d=>d.posts))||1;
  const x=i=>L+(n<=1?0:i*(W-L-R)/(n-1));
  const y=v=>H-B-(v/mx)*(H-T-B);
  let g="",ap="",ln="";
  days.forEach((d,i)=>{
    const px=x(i).toFixed(1), py=y(d.posts).toFixed(1);
    ln+=(i?"L":"M")+px+" "+py+" ";
  });
  ap=`M${x(0).toFixed(1)} ${(H-B)} `+days.map((d,i)=>`L${x(i).toFixed(1)} ${y(d.posts).toFixed(1)}`).join(" ")
     +` L${x(n-1).toFixed(1)} ${H-B} Z`;
  const ticks=4;
  for(let t=0;t<=ticks;t++){
    const v=Math.round(mx*t/ticks), py=y(v).toFixed(1);
    g+=`<line class="grid" x1="${L}" x2="${W-R}" y1="${py}" y2="${py}"/>`;
    g+=`<text class="axl" x="${L-8}" y="${(+py+3.5)}" text-anchor="end">${v}</text>`;
  }
  // 曲线上的点只标序号，文字交给下方卡片。
  // 第一版把标签直接写在曲线上，五条挤在一起互相压住，长短不一的日期段根本排不开。
  let nds="";
  (lc.nodes||[]).forEach((nd,i)=>{
    const k=days.findIndex(d=>d.date===nd.date);
    if(k<0) return;
    const cx=x(k), cy=y(days[k].posts);
    const col=TRACK_C[nd.track]||"#1A2B4A";
    nds+=`<g class="nd" data-nd="${i}">
      <title>${esc((nd.label||"")+" · "+(nd.date||""))}</title>
      <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="9" fill="${col}"/>
      <text x="${cx.toFixed(1)}" y="${(cy+3.4).toFixed(1)}" text-anchor="middle"
            style="fill:#fff;font-size:10.5px">${i+1}</text></g>`;
  });
  // 日期刻度
  let xs="";
  const step=Math.max(1,Math.ceil(n/8));
  days.forEach((d,i)=>{
    if(i%step===0||i===n-1){
      xs+=`<text class="axl" x="${x(i).toFixed(1)}" y="${H-10}" text-anchor="middle">${d.date.slice(5)}</text>`;
    }
  });
  return `<svg viewBox="0 0 ${W} ${H}">
    ${g}<path class="area" d="${ap}"/><path class="ln" d="${ln}"/>${nds}${xs}</svg>`;
}

/* ---------- 渲染 ---------- */
let CUR=null, PHASE=-1;

function render(k){
  const p=DATA[k]; CUR=k;
  const lc=p.lifecycle||{phases:[],nodes:[]};
  const nv=p.verdicts||[];
  const red=nv.filter(v=>v.level==="red").length;

  let ph=lc.phases.map((x,i)=>{
    const on=i===PHASE?" on":"";
    return `<div class="ph${on}" data-ph="${i}">
      <div class="nm">${x.name}</div>
      <div class="dt">${x.start.slice(5)}${x.end!==x.start?" – "+x.end.slice(5):""}</div>
      <div class="nm2">${x.posts}<em>条</em></div>
      <div class="ad"></div></div>`;
  }).join("");

  const nodes=(lc.nodes||[]).map((nd,i)=>`
    <div class="node k-${nd.kind}" data-nd="${i}">
      <div class="lb"><span class="no">${i+1}</span>${esc(nd.label)}</div>
      <div class="ts">${esc(nd.ts||nd.date||"")}</div>
      <div class="tt">${esc(nd.title||"")}</div>
      <div class="mt">${esc(nd.platform||"")}${nd.likes?" · 赞 "+nfmt(nd.likes):""}${nd.comments?" · 评 "+nfmt(nd.comments):""}</div>
    </div>`).join("");

  const vh=nv.length?nv.map(v=>`<div class="verdict ${LV[v.level][0]}"><div class="bar"></div><div class="in">
      <h3>${esc(v.title)}</h3><div class="ev">${esc(v.evidence)}</div>
      <div class="ad">${esc(v.advice)}</div></div></div>`).join("")
    :'<div class="empty">没有触发任何规则。</div>';

  // 阶段明细
  let detail="";
  if(PHASE>=0&&lc.phases[PHASE]){
    const q=lc.phases[PHASE];
    detail=`<div class="sec"><div class="sec-h">
        <span>${q.name} · ${q.start}${q.end!==q.start?" 至 "+q.end:""}</span>
        <em>${q.posts} 条 / ${q.comments} 评，下列 ${q.items.length} 条可点开</em></div>
      <div class="phnote">${esc(q.note)}</div>
      <div class="items">${itemList(q.items)}</div></div>`;
  }

  document.getElementById("app").innerHTML=`
    ${p.archive?`<div class="arcnote">
      <b>历史档案</b> · 这件事已结束，没有做专项深度报告。下面是按天统计的传播曲线，
      用来回答「量有多大、哪天爆的」；「谁先动、谁在推动」这类归因需要跑专项报告，
      请从事件治理页对该事件手动生成。本区不耗模型资源，故能覆盖到全部达标历史事件。
    </div>`:""}
    <div class="phases">${ph}</div>
    <div class="phnote">${lc.peak_day?"峰值日 "+lc.peak_day+"。":""}
      阶段按日量自动切分，不是预先写好的剧本；点任意一段看那段里到底说了什么。</div>
    <div class="chart">${chart(p)}</div>
    ${nodes?`<div class="sec"><div class="sec-h"><span>关键节点</span><em>点在曲线上，也在这里</em></div>
      <div class="nodes">${nodes}</div></div>`:""}
    ${detail}
    ${nv.length?`<div class="sec"><div class="sec-h"><span>判定</span><em>${nv.length} 条规则判定；一条判定可覆盖多条内容，不与内容数相加</em></div>${vh}</div>`:""}`;

  document.getElementById("app").querySelectorAll(".ph").forEach(el=>{
    el.onclick=()=>{const i=+el.dataset.ph;PHASE=(PHASE===i?-1:i);render(k);};
  });
  document.getElementById("app").querySelectorAll("[data-nd]").forEach(el=>{
    el.onclick=()=>{
      const nd=lc.nodes[+el.dataset.nd];
      if(nd) openDetail({...nd,kindLabel:nd.label});
    };
  });
  document.getElementById("app").querySelectorAll("[data-it]").forEach(el=>{
    el.onclick=()=>{
      const it=CUR_ITEMS[+el.dataset.it];
      if(it) openDetail({...it,kindLabel:"内容详情"});
    };
  });

  document.getElementById("foot").innerHTML=
    `阶段统计已剔除培训、演练、宣传、清理通道这类常规稿，共 ${lc.excluded_routine||0} 条不计入。`
    +`<br>评论只统计入库的部分，平台显示的评论总数远大于此，覆盖率差距见四轨页说明。`;
}

let CUR_ITEMS=[];
function itemList(items){
  CUR_ITEMS=items||[];
  if(!CUR_ITEMS.length) return '<div class="empty">这一段没有采到内容。</div>';
  return CUR_ITEMS.map((it,i)=>`
    <div class="it" data-it="${i}">
      <span class="t">${esc((it.ts||"").slice(5))}</span>
      <span class="c"><span class="dotx" style="background:${TRACK_C[it.track]||"#999"}"></span>${esc(it.title)}</span>
      <span class="r">${esc(it.platform)}${it.likes?" · "+nfmt(it.likes):""}</span>
    </div>`).join("");
}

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

// 档案区与专项报告分两组渲染（2026-12-17）。专项报告走过模型/A轨判定，
// 档案区只有 event_days 的日粒度计数——两者能回答的问题不同，不能混排，
// 否则读者会以为档案区也经过了「谁先动、谁先撤」的分析。
const isArc=k=>!!(DATA[k]&&DATA[k].archive);

const tabs=document.getElementById("tabs");
function addGroup(title,cls,keys){
  if(!keys.length) return;
  const h=document.createElement("div");
  h.className="tabgrp";
  h.textContent=title+" · "+keys.length;
  tabs.appendChild(h);
  keys.forEach(k=>{
    const b=document.createElement("button");
    b.className="tab "+cls;
    b.textContent=mdPrefix(DATA[k].event.name, DATA[k].event.window);
    b.title=(DATA[k].event.window||[]).join(" 至 ")+"｜"+(DATA[k].event.posts||0)+" 帖";
    b.dataset.k=k;
    b.onclick=()=>{
      document.querySelectorAll(".tab").forEach(x=>x.classList.remove("on"));
      b.classList.add("on"); PHASE=-1; render(k);
    };
    tabs.appendChild(b);
  });
}
const LIVE_CASES=CASES.filter(k=>!isArc(k));
const ARC_CASES=CASES.filter(k=>isArc(k));
addGroup("专项报告（有模型判定）","",LIVE_CASES);
addGroup("历史档案（仅日粒度，未做归因）","arc",ARC_CASES);
CASES[0]&&document.querySelector('.tab[data-k="'+CASES[0]+'"]')?.classList.add("on");
render(CASES[0]);

/* 深链：#case=迎泽火灾&nd=2 直接打开某个事件的第 3 个节点。
   画像要能发给人看，光给个首页链接没意义。 */
function applyHash(){
  const h=location.hash.replace(/^#/,"");
  if(!h) return;
  const q=new URLSearchParams(h);
  const c=q.get("case");
  if(c&&DATA[c]){
    const idx=CASES.indexOf(c);
    document.querySelectorAll(".tab").forEach((x,i)=>x.classList.toggle("on",i===idx));
    PHASE=-1; render(c);
  }
  const nd=q.get("nd");
  if(nd!==null){
    const nodes=DATA[c||CUR].lifecycle.nodes||[];
    const o=nodes[+nd];
    if(o) openDetail({...o,kindLabel:o.label});
  }
  const phv=q.get("ph");
  if(phv!==null){
    PHASE=+phv; render(c||CUR);
  }
}
applyHash();
window.addEventListener("hashchange",applyHash);
</script>
</body>
</html>"""

out = os.path.join(HERE, "event-lifecycle.html")
HTML = HTML.replace("__DATA__", json.dumps({c["case"]: c for c in cases}, ensure_ascii=False))
with open(out, "w", encoding="utf-8") as f:
    f.write(HTML)
print("[ok]", out, len(HTML), "bytes", "cases:", len(cases))