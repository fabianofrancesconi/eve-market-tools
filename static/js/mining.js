// Mining tab. Reads /api/mining/summary: the durable mining ledger (it outlives
// ESI's 30 days) plus the time actually spent mining, measured server-side from
// the ledger's ~10-minute snapshots (see mining.py). It answers two questions:
// "how much did I make, and how long did it take?", "which resource pays best
// for my time?" and "how much of it have I actually sold?".
//
// Layout: header (range · refresh), a scope banner for characters that must log
// in again, a KPI strip, ISK per day stacked by kind, where the mining went
// (sold / on the market / unsold), the resource ranking, recent sessions, and
// per-character / per-system tables. Estimates use the current Jita sell price;
// sold figures are what buyers actually paid.

let MINE = { data:null, loading:false, seq:0, days:"30", sort:"isk", dir:-1, err:null, view:"tracker" };
let _mineChart=null, _mineChartRetry=0;

const _MINE_RANGES=[["7","7d"],["30","30d"],["90","90d"],["365","1y"],["all","All"]];
// Categorical, fixed order by kind (validated for CVD on the dark panel).
const _MINE_KIND_ORDER=["ore","moon","ice","gas"];
const _MINE_KIND_COLOR={ore:"#2fa4dc", moon:"#b88f2c", ice:"#9d72e8", gas:"#4ea656"};
const _MINE_INK={axis:"#5a7a95", grid:"#1f3044", fg:"#c8d8e8", surface:"#162130"};
// Where the mining went — the app's stage colours (sold green, listed violet),
// orange for cargo at risk in a ship's hold, blue for stock resting in a hangar,
// and a neutral gray for the remainder (validated for CVD on the dark panel).
const _MINE_FLOW=[["sold","Sold","#4ea656"],["listed","On market","#9d72e8"],
                  ["transit","In transit","#d0742c"],["stored","Stored","#2fa4dc"],
                  ["lost","Lost","#e0475b"],["other","Other","#6b8399"]];
const _MINE_FLOW_TIP={
  sold:"Sold since you first mined it, at what buyers actually paid",
  listed:"In your open sell orders right now",
  transit:"In a ship's hold (cargo, ore hold, fleet hangar), at risk while undocked",
  stored:"Resting in a station or structure hangar (including containers)",
  lost:"Destroyed or dropped when one of your ships was killed after you mined it (from your killmails on zKillboard): gone, not something you can still sell",
  other:"Not sold, listed, lost in a kill or found in your assets: reprocessed, compressed, used in a build, moved to a corp hangar, or not visible yet (assets lag up to an hour)",
};

// View settings survive a reload (server pref ``mine_view``).
const _MINE_SAVED_KEYS=["days","sort","dir","view"];
function _mineSaveView(){
  if(typeof setPref!=="function") return;
  const v={}; _MINE_SAVED_KEYS.forEach(k=>v[k]=MINE[k]);
  setPref("mine_view", v);
}
function mineApplyStored(v){
  if(!v || typeof v!=="object") return;
  if(_MINE_RANGES.some(r=>r[0]===v.days)) MINE.days=v.days;
  if(typeof v.sort==="string") MINE.sort=v.sort;
  if(v.dir===1||v.dir===-1) MINE.dir=v.dir;
  if(v.view==="tracker"||v.view==="sites") MINE.view=v.view;
  if(typeof mineApplyMode==="function") mineApplyMode();
}
// Tracker ⇄ Locations: the mode bar above the page (#mine-modebar), laid out
// and styled like Industry's Planner / Tracker / Statistics / Research bar.
const _MINE_VIEWS=[["tracker","Tracker"],["sites","Locations"]];
function mineApplyMode(){
  document.querySelectorAll(".mine-mode-btn").forEach(b=>
    b.classList.toggle("active", b.dataset.mode===MINE.view));
}
function mineSetMode(k){
  if(!_MINE_VIEWS.some(([v])=>v===k) || MINE.view===k) return;
  MINE.view=k; _mineSaveView(); mineApplyMode();
  if(k==="sites"){ renderMining(); if(!MSITE.data) msiteLoad(); }
  else if(!MINE.data) loadMining(); else renderMining();
}
(function(){
  if(!document.querySelectorAll) return;
  document.querySelectorAll(".mine-mode-btn").forEach(b=>{ b.onclick=()=>mineSetMode(b.dataset.mode); });
})();

function mineOnEnterTab(){
  if(!AUTH.loggedIn){ renderMining(); return; }
  if(MINE.view==="sites"){ if(!MSITE.data) msiteLoad(); else { renderMining(); msiteLoad(true); } return; }
  if(!MINE.data) loadMining(); else { renderMining(); loadMining(false, true); }
}
// Live stream: the server bumps the account when a new mining snapshot lands.
function mineOnLivePush(){ if(ACTIVE_TAB==="mine" && AUTH.loggedIn && MINE.view!=="sites") loadMining(false, true); }

async function loadMining(refresh, quiet){
  if(quiet && MINE.loading) return;
  const seq=++MINE.seq;
  MINE.loading=true;
  MINE.err=null;
  renderMining();
  const qs=new URLSearchParams({days:MINE.days});
  if(refresh) qs.set("refresh","1");
  let data=null, err=null;
  try{
    const r=await fetch("/api/mining/summary?"+qs.toString());
    if(!r.ok) throw new Error("HTTP "+r.status);
    data=await r.json();
    if(data && data.error){ err=data.error; data=null; }
  }catch(e){ err="Couldn't reach the server."; }
  if(seq!==MINE.seq) return;            // a newer request superseded this one
  MINE.loading=false;
  if(data){ MINE.data=data; MINE.updated=Date.now(); MINE.err=null; }
  else { MINE.err=err||"The server returned no data."; }
  if(ACTIVE_TAB==="mine" && MINE.view!=="sites") renderMining();
}

// ── formatting ───────────────────────────────────────────────────────────────
function _mineHours(h){
  if(h==null || !isFinite(h)) return "—";
  const m=Math.round(h*60);
  if(m<60) return `${m}m`;
  return `${Math.floor(m/60)}h ${String(m%60).padStart(2,"0")}m`;
}
function _mineRate(v, unit){ return v==null ? "—" : `${fmtISK(v)}${unit||""}`; }
function _mineM3(v){
  if(v==null) return "—";
  if(v>=1e6) return (v/1e6).toLocaleString(undefined,{maximumFractionDigits:2})+"M m³";
  if(v>=1e4) return (v/1e3).toLocaleString(undefined,{maximumFractionDigits:1})+"k m³";
  return Math.round(v).toLocaleString()+" m³";
}
// Compact unit counts (12.3k, 4.5M) and the liquidity read for a resource.
function _mineQty(v){
  if(v==null) return "—";
  const a=Math.abs(v);
  if(a>=1e9) return (v/1e9).toFixed(2)+"B";
  if(a>=1e6) return (v/1e6).toFixed(a>=1e7?1:2)+"M";
  if(a>=1e4) return (v/1e3).toFixed(1)+"k";
  return Math.round(v).toLocaleString();
}
function _mineLiq(tid){ return (((MINE.data||{}).market)||{})[String(tid)]||{}; }
function _mineTradeHtml(v){
  if(v==null) return "—";
  return `<span style="color:hsl(${Math.round(v*1.2)},70%,58%);font-weight:600">${Math.round(v)}</span>`;
}
function _mineDays(d){
  if(d==null || !isFinite(d)) return "—";
  return d<1?`${Math.max(1,Math.round(d*24))}h`:(d<100?`${d.toFixed(d<10?1:0)}d`:"100d+");
}
function _minePct(v){ return v==null ? "—" : `${Math.round(v*100)}%`; }
function _mineKind(k){
  const lbl=((MINE.data||{}).kind_labels||{})[k]||k;
  return `<span class="mine-kind"><span class="mine-swatch" style="background:${_MINE_KIND_COLOR[k]||"#5a7a95"}"></span>${authEsc(lbl)}</span>`;
}
function _mineWhen(ts){
  const d=new Date(ts*1000);
  return d.toLocaleDateString(undefined,{day:"numeric", month:"short"})+" "+
         d.toLocaleTimeString(undefined,{hour:"2-digit", minute:"2-digit"});
}
function _mineSeg(group, opts, cur){
  return `<div class="stats-seg" data-group="${group}">${opts.map(([k,l])=>
    `<button class="stats-seg-btn ${k===cur?"active":""}" data-k="${k}">${l}</button>`).join("")}</div>`;
}

// ── render ───────────────────────────────────────────────────────────────────
function _mineDestroyChart(){ if(_mineChart){ try{ _mineChart.destroy(); }catch(_){} _mineChart=null; } }

function _mineLoadStatus(state, sites){
  if(state.loading){
    const label=sites?"Finding mining locations":"Loading mining tracker";
    const detail=sites
      ?"Checking the star map, resource prices, ship fittings and system danger. The first load can take a while."
      :"Reading your characters' mining ledgers, prices, sales and assets. EVE requests can take a while.";
    const sources=sites?["Star map","Market prices","Ship fittings","System danger"]
      :["Mining ledgers","Market prices","Sales & assets"];
    return `<div class="mine-load-status${state.data?" is-refresh":""}" role="status">
      <div class="mine-load-heading">
        <span class="mine-load-orbit" aria-hidden="true"></span>
        <div class="mine-load-copy"><div class="mine-load-eyebrow">${sites?"Location finder":"Mining tracker"}</div>
          <div class="mine-load-title">${label}…</div></div>
        <span class="mine-load-badge">${state.data?"Updating":"Connecting to EVE"}</span>
      </div>
      <div class="mine-load-rail" role="progressbar" aria-label="${label}"><span></span></div>
      <div class="mine-load-detail">${detail}</div>
      <div class="mine-load-sources" aria-label="Data sources">${sources.map(s=>`<span>${s}</span>`).join("")}</div>
      ${state.data?`<div class="mine-load-retained">Showing previous results until this finishes.</div>`:""}
    </div>`;
  }
  if(state.err) return `<div class="mine-banner warn" role="alert">Couldn't ${state.data?"refresh":"load"} ${sites?"locations":"the mining tracker"}: ${authEsc(state.err)}${state.data?" Previous results are still shown.":""} Use Refresh to try again.</div>`;
  if(state.updated) return `<div class="mine-update-note"><span class="mine-update-dot" aria-hidden="true"></span><span>Last updated <b>${authEsc(new Date(state.updated).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"}))}</b><span class="mine-update-context"> · ${sites?"EVE and killboard cache times still apply.":"EVE updates the mining ledger about every 10 minutes."}</span></span></div>`;
  return "";
}

function renderMining(){
  const body=$("#mine-body"); if(!body) return;
  _mineDestroyChart();
  if(!AUTH.loggedIn){
    body.innerHTML=`<div class="sum-empty-note">Log in with EVE to track your mining. The ledger, ISK value and time spent mining come from your characters' mining ledger.</div>`;
    return;
  }
  if(MINE.view==="sites" && typeof renderMineSites==="function"){ renderMineSites(); return; }
  const d=MINE.data;
  const head=`<div class="stats-head">
      <div class="stats-head-title">Mining ledger
        <span class="stats-head-sub">what you mined, what it's worth, and how long it took</span></div>
      <div class="mine-ctrls">
        ${_mineSeg("days", _MINE_RANGES, MINE.days)}
        <button id="mine-refresh" class="secondary mine-refresh" ${MINE.loading?"disabled":""} data-tip="Pull the mining ledger from EVE now (ESI refreshes it about every 10 minutes)."><span class="mine-refresh-icon" aria-hidden="true">&#8635;</span> ${MINE.loading?"Refreshing…":"Refresh"}</button>
      </div>
    </div>`+_mineLoadStatus(MINE, false);
  if(!d){ body.innerHTML=head; return; }

  const missing=(d.status||[]).filter(s=>!s.has_scope);
  const banner=missing.length?`<div class="mine-banner">
      <div><b>${missing.map(s=>authEsc(s.character_name)).join(", ")}</b>
        ${missing.length===1?"needs":"need"} to log in again to share the mining ledger
        (a new permission). Use <b>Log in with EVE</b> and pick ${missing.length===1?"that character":"each character"}.</div>
      <button class="primary" id="mine-relogin">Log in with EVE</button>
    </div>`:"";
  const errs=(d.status||[]).filter(s=>s.has_scope && s.health && s.health.err);
  const errNote=errs.length?`<div class="mine-banner warn"><div>Couldn't read the mining ledger for
      ${errs.map(s=>`<b>${authEsc(s.character_name)}</b> (${authEsc(s.health.err)})`).join(", ")}. Retrying automatically.</div></div>`:"";

  const t=d.totals||{};
  if(!(d.types||[]).length){
    const any=(d.status||[]).some(s=>s.has_scope);
    body.innerHTML=head+banner+errNote+`<div class="sum-empty-note">${any
      ? (MINE.days==="all" ? "No mining recorded yet. The ledger fills in as you mine; EVE updates it about every 10 minutes, and time tracking starts from your first mining after this."
                           : "Nothing mined in this range. Try a longer one.")
      : "None of your characters has shared the mining ledger yet."}</div>`;
    return;
  }

  const read=(label,val,cls,note,title)=>`<div class="sum-read"${title?` data-tip="${authEsc(title)}"`:""}>
    <div class="sum-read-label">${label}</div>
    <div class="sum-read-val ${cls||""}">${val}</div>
    ${note?`<div class="sum-read-note">${note}</div>`:""}</div>`;
  const multi=(t.char_hours||0)>(t.wall_hours||0)+1/60;
  const est=t.est_hours||0;
  const timeNote=est>0
    ? `${_mineHours(t.wall_hours)} measured + ~${_mineHours(est)} estimated`
    : `${t.sessions} session${t.sessions===1?"":"s"}${multi?` · ${_mineHours(t.char_hours)} across characters`:""}`;
  const timeTip="Measured: from the mining ledger's 10-minute snapshots (short breaks like hauling or moving belts count). "+
    "Estimated: mining that couldn't be timed (before tracking started, or while the server was down), "+
    `converted at your measured m³/hour for that kind of resource. ${_minePct(t.coverage)} of the m³ was timed.`+
    (t.unestimated_m3>0?` ${_mineM3(t.unestimated_m3)} can't be estimated yet: no timed mining of that kind.`:"");
  const flow=(d.pipeline||{}).totals||{};
  const strip=`<div class="sum-strip stats-strip">
      ${read("Value mined", fmtISK(t.isk), "", `${_mineM3(t.m3)} · est. at Jita sell`)}
      ${read("Time mining", (est>0?"~":"")+_mineHours(t.total_hours), "", timeNote, timeTip)}
      ${read("ISK / hour", _mineRate(t.isk_per_hour), "pos",
             multi?`${_mineRate(t.isk_per_char_hour)} per character`:"measured sessions only",
             "Value of the timed mining divided by the time it took.")}
      ${read("Sold", fmtISK(flow.sold_isk||0), "",
             `${fmtISK(flow.listed_isk||0)} on market`+((flow.transit_isk||0)>0?` · <span class="mine-risk">${fmtISK(flow.transit_isk)} in transit</span>`:"")
               +((flow.lost_isk||0)>0?` · <span class="mine-lost">${fmtISK(flow.lost_isk)} lost</span>`:""),
             "All time, since mining tracking started: what buyers actually paid for your mined resources (before tax and broker fees). On market, in transit and lost are valued at Jita sell.")}
    </div>`;

  const kindsPresent=_MINE_KIND_ORDER.filter(k=>(d.daily||[]).some(x=>(x.by_kind||{})[k]>0));
  body.innerHTML=head+banner+errNote+strip+`
    <section class="stats-card">
      <div class="stats-card-head"><h3>Value mined per day</h3>
        <span class="stats-card-note">estimated at today's Jita sell price</span></div>
      <div id="mine-chart" class="stats-chart"></div>
    </section>
    ${_mineFlowHtml(d.pipeline)}
    <section class="stats-card">
      <div class="stats-card-head"><h3>Resources</h3>
        <span class="stats-card-note"><b>At your pace</b>: your measured m³/h for that kind × what its m³ is worth. That's the ISK/h you'd expect mining it.</span></div>
      <div class="stats-table-wrap" id="mine-types">${_mineTypesHtml(d.types||[])}</div>
    </section>
    <section class="stats-card">
      <div class="stats-card-head"><h3>Sessions</h3>
        <span class="stats-card-note">a new session starts after 30 minutes without mining</span></div>
      <div class="stats-table-wrap">${_mineSessionsHtml(d.sessions||[])}</div>
    </section>
    <div class="mine-split">
      <section class="stats-card">
        <div class="stats-card-head"><h3>By character</h3></div>
        <div class="stats-table-wrap">${_mineCharsHtml(d.characters||[])}</div>
      </section>
      <section class="stats-card">
        <div class="stats-card-head"><h3>By system</h3></div>
        <div class="stats-table-wrap">${_mineSystemsHtml(d.systems||[])}</div>
      </section>
    </div>`;
  _mineChartRetry=0;
  _mineDrawChart(kindsPresent);
}

// Daily rows arrive only for days with mining; fill the calendar gaps with zero
// days so a category axis keeps time evenly spaced.
function _mineChartDays(daily){
  if(!daily.length) return [];
  const byDate=new Map(daily.map(x=>[x.date,x]));
  const out=[], DAY=86400000;
  const t0=Date.parse(daily[0].date+"T00:00:00Z"), t1=Date.parse(daily[daily.length-1].date+"T00:00:00Z");
  if(!(t1>=t0) || (t1-t0)/DAY>730) return daily;
  for(let t=t0; t<=t1; t+=DAY){
    const d=new Date(t).toISOString().slice(0,10);
    out.push(byDate.get(d)||{date:d, isk:0, m3:0, by_kind:{}});
  }
  return out;
}

function _mineDrawChart(kinds){
  const el=$("#mine-chart"); if(!el || !MINE.data) return;
  if(typeof ApexCharts==="undefined"){
    el.innerHTML=`<div class="wallet-chart-none">Chart unavailable (no internet). The tables below have every figure.</div>`;
    return;
  }
  if(!el.clientWidth){ if(_mineChartRetry++<30) requestAnimationFrame(()=>_mineDrawChart(kinds)); return; }
  const days=_mineChartDays(MINE.data.daily||[]);
  const labels=(MINE.data.kind_labels||{});
  const ts=x=>Date.parse(x.date+"T00:00:00Z");
  const dayLabel=x=>new Date(ts(x)).toLocaleDateString(undefined,{timeZone:"UTC", day:"numeric", month:"short"});
  // One category per calendar day (gaps filled with zero days): a datetime axis
  // with only a few days put hourly ticks under day-wide bars and drew the hover
  // band off to the side of the bar it was describing.
  const opts={
    chart:{type:"bar", stacked:true, height:240, background:"transparent", fontFamily:"inherit",
      toolbar:{show:false}, zoom:{enabled:false}, animations:{enabled:false}},
    theme:{mode:"dark"},
    series:kinds.map(k=>({name:labels[k]||k, data:days.map(x=>(x.by_kind||{})[k]||0)})),
    colors:kinds.map(k=>_MINE_KIND_COLOR[k]),
    stroke:{show:true, width:2, colors:[_MINE_INK.surface]},
    plotOptions:{bar:{columnWidth:days.length>40?"85%":(days.length<6?"40%":"60%"), borderRadius:3,
      borderRadiusApplication:"end", borderRadiusWhenStacked:"last"}},
    // Hover: a faint full-column band behind the hovered day (snapped to its
    // category) plus a slight lighten of the bar. Clicking selects nothing.
    states:{hover:{filter:{type:"lighten", value:0.06}},
      active:{allowMultipleDataPointsSelection:false, filter:{type:"none"}}},
    xaxis:{type:"category", categories:days.map(dayLabel),
      tickAmount:days.length>14?10:undefined,
      labels:{rotate:0, hideOverlappingLabels:true, style:{colors:_MINE_INK.axis, fontSize:"10px"}},
      axisBorder:{color:_MINE_INK.grid}, axisTicks:{color:_MINE_INK.grid},
      crosshairs:{show:true, width:"tickWidth", position:"back", opacity:1,
        fill:{type:"solid", color:"rgba(200,216,232,0.05)"}, stroke:{width:0}},
      tooltip:{enabled:false}},
    yaxis:{forceNiceScale:true, labels:{style:{colors:_MINE_INK.axis, fontSize:"10px"}, formatter:v=>fmtISK(v)}},
    grid:{borderColor:_MINE_INK.grid, strokeDashArray:3},
    dataLabels:{enabled:false},
    legend:{show:kinds.length>1, position:"top", horizontalAlign:"right",
      labels:{colors:_MINE_INK.fg}, markers:{width:10, height:10, radius:2}},
    tooltip:{theme:"dark", shared:true, intersect:false, custom:({dataPointIndex})=>{
      const x=days[dataPointIndex]; if(!x) return "";
      const dt=new Date(ts(x)).toLocaleDateString(undefined,{timeZone:"UTC", weekday:"short", day:"numeric", month:"short"});
      return `<div class="stats-tip"><div class="stats-tip-h">${dt}</div>
        <div class="stats-tip-v">Total: <b>${fmtISK(x.isk)} ISK</b> · ${_mineM3(x.m3)}</div>
        <table>${kinds.filter(k=>(x.by_kind||{})[k]>0).map(k=>`<tr><td>${_mineKind(k)}</td>
          <td class="num">${fmtISK(x.by_kind[k])}</td></tr>`).join("")}</table></div>`;
    }},
  };
  _mineChart=new ApexCharts(el, opts);
  _mineChart.render();
}

// ── where the mining went: sold / on market / unsold ─────────────────────────
function _mineFlowBar(parts, total, tall){
  if(!(total>0)) return `<div class="mine-flow-bar${tall?" tall":""} empty"></div>`;
  return `<div class="mine-flow-bar${tall?" tall":""}">${_MINE_FLOW.map(([k,l,c])=>{
    const v=parts[k]||0; if(!(v>0)) return "";
    return `<span style="flex:${v} 1 0;background:${c}" data-tip="${authEsc(`${l}: ${Math.round(v/total*100)}%`)}"></span>`;
  }).join("")}</div>`;
}
function _mineFlowHtml(p){
  if(!p || !(p.types||[]).length) return "";
  const t=p.totals||{};
  const since=p.since?new Date(p.since+"T00:00:00Z").toLocaleDateString(undefined,{timeZone:"UTC", day:"numeric", month:"short", year:"numeric"}):"";
  // Value view (ISK) for the headline bar: sold at what buyers paid, the rest at Jita sell.
  const known=p.holdings_known!==false;
  const anyLost=(t.lost_isk||0)>0 || (p.types||[]).some(r=>r.lost_units>0);
  const flowKeys=_MINE_FLOW.filter(([k])=>(known||(k!=="transit"&&k!=="stored")) && (k!=="lost"||anyLost));
  const legend=flowKeys.map(([k,l,c])=>`<span class="mine-flow-key" data-tip="${authEsc(_MINE_FLOW_TIP[k])}"><span class="mine-swatch" style="background:${c}"></span>${known||k!=="other"?l:"Unsold"}
      <b>${fmtISK(t[k+"_isk"]||0)}</b></span>`).join("");
  const parts=r=>({sold:r.sold_isk, listed:r.listed_isk, transit:r.transit_isk, stored:r.stored_isk,
    lost:r.lost_isk, other:r.other_isk});
  const shown=p.types||[];
  return `<section class="stats-card" id="mine-flow">
    <div class="stats-card-head"><h3>Where it went</h3>
      <span class="stats-card-note">all time, since ${since}: sold at what buyers paid, everything else at Jita sell</span></div>
    ${_mineFlowBar(parts(t), (t.sold_isk||0)+(t.listed_isk||0)+(t.lost_isk||0)+(t.unsold_isk||0), true)}
    <div class="mine-flow-legend">${legend}</div>
    ${known?"":`<div class="sum-none">Couldn't read your assets, so what's unsold isn't split into in transit and stored.</div>`}
    ${_mineKillsHtml(p)}
    <div class="stats-table-wrap"><table class="ledger-table stats-table">
      <thead><tr><th class="lg-item">Resource</th><th class="num">Mined</th>
        <th class="num" data-tip="Units sold since you first mined it, capped at what you mined">Sold</th>
        <th class="num" data-tip="What buyers paid, before sales tax and broker fees">Received</th>
        <th class="num" data-tip="Your average sale price vs. the current Jita sell price">Avg sale</th>
        <th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.listed)}">On market</th>
        ${known?`<th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.transit)}">In transit</th>
        <th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.stored)}">Stored</th>`:""}
        ${anyLost?`<th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.lost)}">Lost</th>`:""}
        <th class="num" data-tip="${authEsc(known?_MINE_FLOW_TIP.other:"Mined, not sold and not listed")}">${known?"Other":"Unsold"}</th>
        <th class="num" data-tip="${authEsc(known?"Current Jita sell value of what you can still sell: on the market plus what's in your assets":"Current Jita sell value of everything not sold yet")}">Still to sell</th>
        <th class="mine-flow-col">Split (units)</th></tr></thead>
      <tbody>${shown.map(r=>{
        const vs=(r.avg_sale_price&&r.price)?(r.avg_sale_price/r.price-1):null;
        return `<tr>
        <td class="lg-item">${_mineKindDot(r.kind)}${authEsc(r.name)}</td>
        <td class="num">${fmtNum(r.mined_units)}</td>
        <td class="num">${fmtNum(r.sold_units)}<span class="lg-dimval"> · ${_minePct(r.sold_share)}</span>${r.extra_units>0?
          ` <span class="mine-extra" data-tip="${authEsc(`${fmtNum(r.extra_units)} more units sold or listed than you mined: probably from other sources (bought, looted, mined before tracking).`)}">+${fmtNum(r.extra_units)}</span>`:""}</td>
        <td class="num">${r.sold_isk?fmtISK(r.sold_isk):"—"}</td>
        <td class="num">${r.avg_sale_price==null?"—":fmtISK(r.avg_sale_price)}${vs==null?"":
          `<span class="lg-dimval"> (${vs>=0?"+":""}${Math.round(vs*100)}%)</span>`}</td>
        <td class="num">${r.listed_units?fmtNum(r.listed_units):"—"}</td>
        ${known?`<td class="num ${r.transit_units?"mine-risk":""}">${r.transit_units?fmtNum(r.transit_units):"—"}</td>
        <td class="num">${r.stored_units?fmtNum(r.stored_units):"—"}</td>`:""}
        ${anyLost?`<td class="num ${r.lost_units?"mine-lost":""}">${r.lost_units?fmtNum(r.lost_units):"—"}</td>`:""}
        <td class="num lg-dimval">${(known?r.other_units:r.unsold_units)?fmtNum(known?r.other_units:r.unsold_units):"—"}</td>
        <td class="num lg-dimval">${fmtISK(r.to_sell_isk!=null?r.to_sell_isk:(r.listed_isk||0)+(r.unsold_isk||0))}</td>
        <td class="mine-flow-col">${_mineFlowBar({sold:r.sold_units, listed:r.listed_units,
          transit:r.transit_units, stored:r.stored_units, lost:r.lost_units, other:r.other_units}, r.mined_units)}</td>
      </tr>`;}).join("")}</tbody>
    </table></div>
  </section>${_mineSellHtml(p)}${known?_mineWhereHtml(MINE.data.locations||[], MINE.data.status||[]):""}`;
}

// The kills that took mined resources, each linked to its zKillboard page.
function _mineKillsHtml(p){
  const kills=p.kills||[];
  if(!kills.length){
    return p.losses_known===false?`<div class="sum-none">Couldn't check your losses on zKillboard yet, so anything lost in a kill is still counted under Other.</div>`:"";
  }
  const when=t=>t?new Date(t).toLocaleString(undefined,{day:"numeric", month:"short", hour:"2-digit", minute:"2-digit"}):"";
  const ships=kills.reduce((a,k)=>a+(k.ship_isk||0),0);
  const tip=k=>`${fmtNum(k.units)} units of mined resources destroyed or dropped, worth ${fmtISK(k.isk)}`+
    (k.ship_isk!=null?`. The ${k.ship_name||"ship"} itself (hull + fitted modules) was worth ${fmtISK(k.ship_isk)}`:"")+
    (k.total_isk!=null?`; the whole wreck ${fmtISK(k.total_isk)}`:"")+
    (k.ship_isk!=null||k.total_isk!=null?" (zKillboard's estimate)":"");
  return `<div class="mine-kills"><span class="mine-lost">Lost in ${kills.length} kill${kills.length===1?"":"s"}${ships?` <span class="lg-dimval" data-tip="Hull + fitted modules of the ships lost in these kills, zKillboard's estimate">(ships: ${fmtISK(ships)})</span>`:""}:</span>
    ${kills.slice(0,5).map(k=>`<a class="mine-kill" href="https://zkillboard.com/kill/${encodeURIComponent(k.id)}/" target="_blank" rel="noopener"
      data-tip="${authEsc(tip(k))}">${authEsc(k.ship_name||"Ship")}${k.system_name?` in ${authEsc(k.system_name)}`:""}
      · ${authEsc(when(k.t))} · <b>${fmtISK(k.isk)}</b> mined${k.ship_isk!=null?` + <b>${fmtISK(k.ship_isk)}</b> ship`:""}</a>`).join("")}
    ${kills.length>5?`<span class="lg-dimval">and ${kills.length-5} more</span>`:""}</div>`;
}

// ── where it is: one row per ship hold (in transit) or hangar (stored) ───────
function _mineWhereHtml(rows, status){
  const asOf=status.map(s=>s.assets&&s.assets.as_of).filter(Boolean);
  const oldest=asOf.length?Math.min(...asOf):null;
  const note=`your mined resources still in your assets${oldest?`, as of ${_mineWhen(oldest)} (EVE refreshes assets about hourly)`:""}`;
  if(!rows.length) return `<section class="stats-card"><div class="stats-card-head"><h3>Where it is</h3>
      <span class="stats-card-note">${note}</span></div>
      <div class="sum-none">None of your mined resources is in your assets right now.</div></section>`;
  const place=r=>{
    if(!r.in_ship) return `<span class="mine-swatch mine-dot" style="background:#2fa4dc"></span>${authEsc(r.place)}`;
    const where=r.undocked?`in space, ${authEsc(r.place)}`:`docked at ${authEsc(r.place)}`;
    return `<span class="mine-swatch mine-dot" style="background:#d0742c"></span>${authEsc(r.ship_name||"Ship")} hold <span class="lg-dimval">· ${where}</span>`;
  };
  return `<section class="stats-card">
    <div class="stats-card-head"><h3>Where it is</h3><span class="stats-card-note">${note}</span></div>
    <div class="stats-table-wrap"><table class="ledger-table stats-table">
      <thead><tr><th class="lg-item">Location</th><th>Status</th><th class="lg-item">Character</th>
        <th class="num">Volume</th><th class="num">Value</th><th class="lg-item">Resources</th></tr></thead>
      <tbody>${rows.map(r=>`<tr>
        <td class="lg-item" title="${authEsc(r.in_ship?`${r.ship_name||"Ship"} hold, ${r.undocked?"in space, ":"docked at "}${r.place}`:r.place)}">${place(r)}</td>
        <td>${r.in_ship?(r.undocked?`<span class="mine-risk">⚠ In transit, undocked</span>`:"In transit, docked"):"Stored"}</td>
        <td class="lg-item">${authEsc((r.character_names||[]).join(", "))}</td>
        <td class="num lg-dimval">${_mineM3(r.m3)}</td>
        <td class="num">${fmtISK(r.isk)}</td>
        <td class="lg-item lg-dimval">${(r.resources||[]).slice(0,4).map(x=>`${authEsc(x.name)} ×${fmtNum(x.units)}`).join(", ")}${(r.resources||[]).length>4?` +${r.resources.length-4}`:""}</td>
      </tr>`).join("")}</tbody>
    </table></div>
  </section>`;
}
function _mineKindDot(k){
  const lbl=((MINE.data||{}).kind_labels||{})[k]||k;
  return `<span class="mine-swatch mine-dot" style="background:${_MINE_KIND_COLOR[k]||"#5a7a95"}" data-tip="${authEsc(lbl)}"></span>`;
}

function _mineTypesHtml(types){
  const key={
    name:r=>r.name.toLowerCase(), kind:r=>_MINE_KIND_ORDER.indexOf(r.kind), units:r=>r.units,
    m3:r=>r.m3, isk:r=>r.isk, iskm3:r=>r.isk_per_m3??-Infinity, hours:r=>r.hours,
    rate:r=>r.m3_per_hour??-Infinity, iskh:r=>r.isk_per_hour??-Infinity,
    pot:r=>r.potential_isk_per_hour??-Infinity,
    tvol:r=>_mineLiq(r.type_id).daily_volume??-Infinity,
    trade:r=>_mineLiq(r.type_id).tradeability??-Infinity,
  }[MINE.sort]||(r=>r.isk);
  const rows=types.slice().sort((a,b)=>{ const ka=key(a), kb=key(b); return ka<kb?-MINE.dir:(ka>kb?MINE.dir:0); });
  const best=Math.max(...types.map(r=>r.potential_isk_per_hour||0));
  const th=(col,label,cls,tip)=>{
    const on=MINE.sort===col;
    return `<th class="${cls||""} ${on?"sorted":""}" data-sort="${col}"${tip?` data-tip="${authEsc(tip)}"`:""}>${label}${on?(MINE.dir<0?" ▾":" ▴"):""}</th>`;
  };
  return `<table class="ledger-table stats-table mine-table">
    <thead><tr>
      ${th("name","Resource","lg-item")}${th("kind","Kind")}${th("units","Units","num")}
      ${th("m3","Volume","num")}${th("isk","Value","num")}${th("iskm3","ISK / m³","num","Unit price ÷ volume: what one m³ of hold is worth")}
      ${th("hours","Time","num","Measured mining time, split across resources by m³ within each session")}
      ${th("rate","m³ / h","num")}${th("iskh","ISK / h","num","Measured: value of the timed mining ÷ its time")}
      ${th("pot","At your pace","num","Your measured m³/h for this kind of resource × its ISK/m³")}
      ${th("tvol","Traded / day","num","Average units traded per day at Jita over the last 30 days")}
      ${th("trade","Tradeability","num","0–100: how easily the market absorbs what you still have to sell. 100 = it trades at least your whole stock (listed + unsold) in a day, or 5,000+ units/day")}
    </tr></thead>
    <tbody>${rows.map(r=>`<tr>
      <td class="lg-item">${authEsc(r.name)}</td>
      <td>${_mineKind(r.kind)}</td>
      <td class="num">${fmtNum(r.units)}</td>
      <td class="num lg-dimval">${_mineM3(r.m3)}</td>
      <td class="num">${fmtISK(r.isk)}</td>
      <td class="num">${r.isk_per_m3==null?"—":fmtISK(r.isk_per_m3)}</td>
      <td class="num lg-dimval">${r.hours?_mineHours(r.hours):"—"}</td>
      <td class="num lg-dimval">${r.m3_per_hour==null?"—":_mineM3(r.m3_per_hour)}</td>
      <td class="num">${_mineRate(r.isk_per_hour)}</td>
      <td class="num ${r.potential_isk_per_hour&&r.potential_isk_per_hour===best?"mine-best":""}">${_mineRate(r.potential_isk_per_hour)}</td>
      <td class="num">${_mineQty(_mineLiq(r.type_id).daily_volume)}</td>
      <td class="num">${_mineTradeHtml(_mineLiq(r.type_id).tradeability)}</td>
    </tr>`).join("")}</tbody>
  </table>`;
}

function _mineSessionsHtml(sessions){
  if(!sessions.length) return `<div class="sum-none">No timed sessions yet. Time is measured from your next mining onwards.</div>`;
  const shown=sessions;
  return `<table class="ledger-table stats-table">
    <thead><tr><th>Started</th><th class="lg-item">Character</th><th class="num">Duration</th>
      <th>System</th><th class="num">Volume</th><th class="num">Value</th><th class="num">ISK / h</th><th class="lg-item">Mined</th></tr></thead>
    <tbody>${shown.map(s=>`<tr>
      <td class="mine-when">${_mineWhen(s.start)}</td>
      <td class="lg-item">${authEsc(s.character_name)}</td>
      <td class="num">${_mineHours(s.hours)}</td>
      <td>${authEsc((s.systems||[]).join(", "))}</td>
      <td class="num lg-dimval">${_mineM3(s.m3)}</td>
      <td class="num">${fmtISK(s.isk)}</td>
      <td class="num">${_mineRate(s.isk_per_hour)}</td>
      <td class="lg-item lg-dimval">${(s.resources||[]).slice(0,3).map(r=>authEsc(r.name)).join(", ")}${(s.resources||[]).length>3?` +${s.resources.length-3}`:""}</td>
    </tr>`).join("")}</tbody>
  </table>`;
}

function _mineCharsHtml(chars){
  return `<table class="ledger-table stats-table">
    <thead><tr><th class="lg-item">Character</th><th class="num">Volume</th><th class="num">Value</th>
      <th class="num">Time</th><th class="num">ISK / h</th></tr></thead>
    <tbody>${chars.map(c=>`<tr><td class="lg-item">${authEsc(c.character_name)}</td>
      <td class="num lg-dimval">${_mineM3(c.m3)}</td><td class="num">${fmtISK(c.isk)}</td>
      <td class="num lg-dimval">${c.hours?_mineHours(c.hours):"—"}</td>
      <td class="num">${_mineRate(c.isk_per_hour)}</td></tr>`).join("")}</tbody>
  </table>`;
}

function _mineSystemsHtml(systems){
  const shown=systems;
  return `<table class="ledger-table stats-table">
    <thead><tr><th class="lg-item">System</th><th class="num">Volume</th><th class="num">Value</th></tr></thead>
    <tbody>${shown.map(s=>`<tr><td class="lg-item">${authEsc(s.name)}</td>
      <td class="num lg-dimval">${_mineM3(s.m3)}</td><td class="num">${fmtISK(s.isk)}</td></tr>`).join("")}</tbody>
  </table>`;
}

// ── Selling: price advice for what's on the market or still to sell ─────────
// The same decision the Industry tracker makes for a listed build — the pure
// _repricePaysOff / _callVerdict / queue + demand helpers — fed with a mined
// resource instead of a build. Mined resources have no cost basis, so there's no
// break-even stop: the question is only "which choice banks more ISK".
//
// ctx = {order, ownOrders, qty, mk, fees}
//   order     — your live sell order to judge ({price, volume_remain, location_id,
//               is_best, queue_rank, queue_total}), or null for stock not listed
//   ownOrders — all your sell orders of this type (stripped from the book so you
//               never compete with yourself)
//   qty       — units to sell when there's no order (what's in your hangars/holds)
//   mk        — /api/mining/market: {station_id, sell_book, buy_book, series}
//   fees      — {stax, bfee} of the selling character
// Returns null until the market has landed.
function _mineSellRead(ctx){
  if(!ctx || !ctx.mk) return null;
  const mk=ctx.mk, stax=ctx.fees.stax, bfee=ctx.fees.bfee, series=mk.series;
  let book=mk.sell_book||[];
  for(const o of (ctx.ownOrders||[])){
    if(o.location_id!=null && mk.station_id!=null && Number(o.location_id)!==Number(mk.station_id)) continue;
    book=_bookWithoutOwn(book, o.price, o.volume_remain||0);
  }
  const compAsk=book.length?book[0][0]:null;
  const baseRate=_priceConditionedDailyRate(series, null);
  const warnings=[];
  if(ctx.order){
    const o=ctx.order, curPrice=o.price, qty=Math.max(1, o.volume_remain||1);
    // An order at another market: its competition is there, not in this book.
    const standing=(o.location_id!=null && mk.station_id!=null && Number(o.location_id)!==Number(mk.station_id)
                    && (o.is_best!=null || o.queue_rank!=null))
      ? {is_best:!!o.is_best, rank:o.queue_rank, total:o.queue_total, price:o.price} : null;
    const curRate=_priceConditionedDailyRate(series, curPrice);
    const ahead=standing?null:_unitsAheadInQueue(book, curPrice);
    const weekAll=curRate!=null?_sellThroughProb(ahead||0, curRate, qty, 7).all:null;
    const dq=walkBook(mk.buy_book||[], qty);
    const bid=dq.avg;
    const thinSpread=bid!=null && dq.filled>=qty && bid>=curPrice*0.99;
    const atFront=!standing && (compAsk==null || compAsk>curPrice+0.005);
    const reprice=standing?_repricePaysOff(null):_repricePaysOff({curPrice, compAsk, ahead, curRate,
      cpu:null, stax, bfee, series, qty, horizon:7, residual:bid!=null?bid*(1-stax):0});
    const v=_callVerdict({noOrder:false, reprice, offHub:standing, atFront,
                          noHistory:curRate==null, thinSpread, weekAll});
    // Priced too high: well above the cheapest other seller, or out of the flow.
    if(!standing && !atFront && compAsk!=null && curPrice>compAsk*1.05)
      warnings.push({cls:"high", text:`${Math.round((curPrice/compAsk-1)*100)}% above the cheapest other seller`});
    else if(!standing && !atFront && baseRate>0 && curRate!=null && curRate/baseRate<0.5)
      warnings.push({cls:"high", text:"Little of the market's volume trades at your price: priced above market"});
    // Priced too low: listed under what buy orders pay right now.
    if(bid!=null && curPrice<bid-0.005)
      warnings.push({cls:"low", text:`Listed below the buy orders (${fmtISKFull(bid)}): selling to them earns more`});
    const clearDays=(ahead>0 && curRate>0)?ahead/curRate:null;
    return {mode:"listed", v, curPrice, compAsk, bid, qty, ahead, standing, curRate,
            weekAll, reprice, warnings, clearDays, atFront};
  }
  const qty=Math.max(0, ctx.qty|0);
  if(!qty) return null;
  // Not listed: undercut the cheapest seller, or sell into buy orders if they
  // pay about as much as a listing nets (a listing also pays the broker fee).
  const target=compAsk!=null?eveUndercut(compAsk):null;
  const rate=target!=null?_priceConditionedDailyRate(series, target):null;
  const weekAll=(rate!=null)?_sellThroughProb(0, rate, qty, 7).all:null;
  const daysAll=(rate>0)?qty/rate:null;
  const dq=walkBook(mk.buy_book||[], qty);
  const bid=dq.avg;
  const listNet=target!=null?target*(1-stax-bfee):null;
  const instNet=bid!=null?bid*(1-stax):null;
  const mkv=(kind, rec, recCls, action=null)=>({kind, rec, recCls, action});
  let v;
  if(target==null && bid==null) v=mkv("nomarket", "No sellers or buyers at this hub", "muted");
  else if(instNet!=null && dq.filled>=qty*0.9 && (listNet==null || instNet>=listNet*0.98))
    v=mkv("dump", "Sell to buy orders: listing barely pays more", "warn", "dump");
  else if(target==null) v=mkv("nosellers", "Nobody's selling: list near recent prices", "muted");
  else if(rate==null) v=mkv("nohistory", `List at ${fmtISKFull(target)} (no trading history to judge)`, "muted", "list");
  else v=mkv("list", `List at ${fmtISKFull(target)}`, "good", "list");
  if(bid!=null && dq.filled<qty && dq.filled>0)
    warnings.push({cls:"low", text:`Buy orders only take ${fmtNum(dq.filled)} of your ${fmtNum(qty)}`});
  if(daysAll!=null && daysAll>30)
    warnings.push({cls:"high", text:`At that price the market takes ~${Math.round(daysAll)} days to absorb all ${fmtNum(qty)}`});
  return {mode:"unlisted", v, target, compAsk, bid, fill:dq.filled, qty, rate, listNet,
          instNet, weekAll, daysAll, warnings};
}

// Selling fees for a character bundle (same formula as the tracker's owner fees).
function _mineFees(c){
  const acc=c&&c.accounting_level, bro=c&&c.broker_relations_level;
  return {stax:Math.max(0, 7.5*(1-0.11*(acc||0)))/100,
          bfee:Math.max(0, 3.0-0.3*(bro||0))/100, who:c?c.name:null};
}
function _mineChars(){ return (typeof _peekChars==="function")?_peekChars():[]; }
function _mineOwnOrders(tid){
  const out=[];
  for(const c of _mineChars()) for(const o of (c.market_orders||[]))
    if(!o.is_buy_order && o.type_id===tid) out.push({...o, _char:c});
  return out;
}
// The hub a resource is judged at: where your order is (if that's a hub the
// server can read), else Jita. The server clamps anything else to Jita too.
const _MINE_HUBS=new Set([60003760, 60008494, 60004588, 60011866, 60005686]);
function _mineStation(orders){
  const o=orders.find(x=>_MINE_HUBS.has(Number(x.location_id)));
  return o?Number(o.location_id):60003760;
}
function _mineMarket(tid, station){
  MINE.market=MINE.market||{};
  const k=tid+":"+station, e=MINE.market[k];
  // Fresh for 5 minutes; a failure waits a minute before retrying, so the
  // redraw a failure triggers can't spin into a fetch loop.
  if(e && (e.state==="loading" || (e.state==="done" && Date.now()-e.at<5*60*1000)
           || (e.state==="error" && Date.now()-e.at<60*1000))) return e;
  const ne={state:"loading", data:e&&e.data, at:e?e.at:0};
  MINE.market[k]=ne;
  fetch(`/api/mining/market?type_id=${tid}&station=${station}`).then(r=>r.json()).then(d=>{
    if(d && !d.error){ ne.data=d; ne.state="done"; } else ne.state="error";
    ne.at=Date.now(); _mineRefreshSell();
  }).catch(()=>{ ne.state="error"; ne.at=Date.now(); _mineRefreshSell(); });
  return ne;
}
function _mineRefreshSell(){
  const el=$("#mine-sell"); if(!el || !MINE.data) return;
  el.outerHTML=_mineSellHtml(MINE.data.pipeline);
}
// Re-draw when fresh character data (your orders, skills) arrives.
function mineOnCharData(){ if(ACTIVE_TAB==="mine") _mineRefreshSell(); }

function _mineSellRows(p){
  const rows=[];
  const chars=_mineChars();
  const best=chars.reduce((b,c)=>{ const f=_mineFees(c); return (!b||f.stax+f.bfee<b.stax+b.bfee)?f:b; }, null)
             || _mineFees(null);
  for(const r of (p.types||[])){
    const orders=_mineOwnOrders(r.type_id);
    const held=(r.transit_units||0)+(r.stored_units||0);
    if(!orders.length && !held) continue;
    const station=_mineStation(orders);
    const m=_mineMarket(r.type_id, station);
    for(const o of orders)
      rows.push({r, o, station, m, read:m.data?_mineSellRead({order:o, ownOrders:orders, mk:m.data,
        fees:_mineFees(o._char)}):null, who:o._char&&o._char.name});
    if(held) rows.push({r, o:null, station, m, held, read:m.data?_mineSellRead({order:null,
      ownOrders:orders, qty:held, mk:m.data, fees:best}):null, who:best.who});
  }
  // What needs you first: act-now calls, then warnings, then the rest.
  const rank=x=>x.read&&x.read.v.action&&x.read.v.action!=="list"?0:(x.read&&x.read.warnings.length?1:(x.read&&x.read.v.action==="list"?2:3));
  rows.sort((a,b)=>rank(a)-rank(b) || (b.r.unsold_isk+b.r.listed_isk)-(a.r.unsold_isk+a.r.listed_isk));
  return rows;
}

function _mineSellMarket(x, rd){
  const dv=(x.m.data&&x.m.data.daily_volume!=null)?x.m.data.daily_volume:_mineLiq(x.r.type_id).daily_volume;
  if(dv==null) return "—";
  const qty=x.o?(x.o.volume_remain||0):(x.held||0);
  const days=dv>0&&qty?qty/dv:null;
  const t=_mineLiq(x.r.type_id).tradeability;
  return `${_mineQty(dv)}${t!=null?` <span class="mine-sub">· ${_mineTradeHtml(t)}</span>`:""}${days!=null
    ?`<div class="lg-dimval mine-sub" data-tip="This ${x.o?"order":"stock"} is ${days<1?"less than a day":`${days.toFixed(1)} days`} of the market's traded volume">${_mineDays(days)} of volume</div>`:""}`;
}
function _mineSellHtml(p){
  if(!p || !(p.types||[]).length) return `<div id="mine-sell"></div>`;
  if(!AUTH.data) return `<section class="stats-card" id="mine-sell"><div class="stats-card-head"><h3>Selling</h3></div>
    <div class="sum-loading">Loading your orders…</div></section>`;
  const rows=_mineSellRows(p);
  if(!rows.length) return `<div id="mine-sell"></div>`;
  const hub=id=>({60003760:"Jita",60008494:"Amarr",60004588:"Rens",60011866:"Dodixie",60005686:"Hek"})[id]||"Jita";
  const isk=v=>v==null?"—":fmtISKFull(v);
  const body=rows.map(x=>{
    const rd=x.read, r=x.r;
    const yours=x.o
      ? `${isk(x.o.price)}<span class="lg-dimval"> × ${fmtNum(x.o.volume_remain)}</span>`
      : `<span class="lg-dimval">Not listed · ${fmtNum(x.held)} held</span>`;
    if(!rd){
      const s=x.m.state==="error"?"Couldn't read the market":"Reading the market…";
      return `<tr><td class="lg-item">${_mineKindDot(r.kind)}${authEsc(r.name)}</td><td class="num">${yours}</td>
        <td colspan="5" class="lg-dimval">${s}</td></tr>`;
    }
    let queue="—";
    if(rd.mode==="listed"){
      if(rd.standing) queue=rd.standing.is_best?`<span class="mine-ok">Best ask</span>`:`#${rd.standing.rank} of ${rd.standing.total}`;
      else if(rd.atFront) queue=`<span class="mine-ok">Cheapest</span>`;
      else if(rd.ahead!=null) queue=`Behind ${fmtNum(rd.ahead)}${rd.clearDays!=null?`<span class="lg-dimval"> · ${rd.clearDays<1?Math.round(rd.clearDays*24)+"h":Math.round(rd.clearDays)+"d"}</span>`:""}`;
    } else if(rd.daysAll!=null){
      queue=`<span class="lg-dimval">~${rd.daysAll<1?Math.round(rd.daysAll*24)+"h":Math.round(rd.daysAll)+"d"} to sell all</span>`;
    }
    const copyPrice=rd.mode==="listed"?(rd.v.action==="reprice"?rd.reprice.target:null):(rd.v.action==="list"?rd.target:null);
    const why=[];
    if(rd.mode==="listed" && rd.v.action==="reprice" && rd.reprice.gain!=null)
      why.push(`undercut to ${isk(rd.reprice.target)}: about ${fmtISK(rd.reprice.gain)} more over a week, after the new broker fee`);
    if(rd.mode==="listed" && rd.v.kind==="fee") why.push("the new broker fee would cost more than selling sooner earns");
    if(rd.mode==="listed" && rd.weekAll!=null) why.push(`${Math.round(rd.weekAll*100)}% chance all of it sells within a week`);
    if(rd.mode==="unlisted" && rd.v.action==="list" && rd.instNet!=null && rd.listNet!=null)
      why.push(`nets ${isk(rd.listNet)}/unit vs ${isk(rd.instNet)} selling to buy orders now`);
    if(rd.mode==="unlisted" && rd.v.action==="dump" && rd.instNet!=null)
      why.push(`buy orders net ${isk(rd.instNet)}/unit${rd.listNet!=null?` vs ${isk(rd.listNet)} listed`:""}`);
    const warn=rd.warnings.map(w=>`<div class="mine-warn ${w.cls}">⚠ ${authEsc(w.text)}</div>`).join("");
    return `<tr>
      <td class="lg-item">${_mineKindDot(r.kind)}${authEsc(r.name)}${x.who?`<div class="lg-dimval mine-sub">${x.o?authEsc(x.who):`fees of ${authEsc(x.who)}`} · ${hub(x.station)}</div>`:""}</td>
      <td class="num">${yours}</td>
      <td class="num">${isk(rd.compAsk)}<div class="lg-dimval mine-sub">bid ${isk(rd.bid)}</div></td>
      <td class="num">${queue}</td>
      <td class="num">${_mineSellMarket(x, rd)}</td>
      <td><span class="mine-call ${rd.v.recCls}">${authEsc(rd.v.rec)}</span>${copyPrice!=null
        ?` <button class="secondary mine-copy" data-copy="${copyPrice}" data-tip="Copy ${isk(copyPrice)} to paste into the order">Copy</button>`:""}</td>
      <td class="mine-why">${why.length?`<div class="lg-dimval">${authEsc(why.join("; "))}</div>`:""}${warn}</td>
    </tr>`;
  }).join("");
  return `<section class="stats-card" id="mine-sell">
    <div class="stats-card-head"><h3>Selling</h3>
      <span class="stats-card-note">the Industry tracker's hold / re-price / dump call, for your ore orders and the stock you haven't listed</span></div>
    <div class="stats-table-wrap"><table class="ledger-table stats-table">
      <thead><tr><th class="lg-item">Resource</th><th class="num">Your order</th>
        <th class="num" data-tip="Cheapest other seller (your own orders excluded) and the best buy order">Best ask</th>
        <th class="num" data-tip="Units from other sellers at or under your price, and how long they take to clear">Queue</th>
        <th class="num" data-tip="Units traded per day at this hub (30-day average), the tradeability score, and how many days of that volume this stock is">Traded / day</th>
        <th>Call</th><th class="lg-item">Why</th></tr></thead>
      <tbody>${body}</tbody>
    </table></div>
  </section>`;
}

// ── wiring ───────────────────────────────────────────────────────────────────
(function wireMining(){
  const body=$("#mine-body"); if(!body) return;
  body.addEventListener("click", e=>{
    const btn=e.target.closest&&e.target.closest(".stats-seg-btn");
    if(btn && btn.parentElement.dataset.group){
      const group=btn.parentElement.dataset.group, k=btn.dataset.k;
      if(MINE[group]===k) return;
      MINE[group]=k; _mineSaveView();
      if(MINE.view==="sites") return;
      loadMining();
      return;
    }
    if(MINE.view==="sites") return;
    if(e.target.closest&&e.target.closest("#mine-refresh")){ loadMining(true); return; }
    const cp=e.target.closest&&e.target.closest(".mine-copy");
    if(cp){
      const v=cp.dataset.copy;
      (navigator.clipboard?navigator.clipboard.writeText(v):Promise.reject()).then(
        ()=>{ if(typeof showToast==="function") showToast(`Copied ${v}`); },
        ()=>{ if(typeof showToast==="function") showToast("Couldn't copy"); });
      return;
    }
    if(e.target.closest&&e.target.closest("#mine-relogin")){ if(typeof doLogin==="function") doLogin(); return; }
    const th=e.target.closest&&e.target.closest(".mine-table th[data-sort]");
    if(th && MINE.data){
      const col=th.dataset.sort;
      if(MINE.sort===col) MINE.dir*=-1; else { MINE.sort=col; MINE.dir=(col==="name"||col==="kind")?1:-1; }
      _mineSaveView();
      $("#mine-types").innerHTML=_mineTypesHtml(MINE.data.types||[]);
    }
  });
})();
