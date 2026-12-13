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

let MINE = { data:null, loading:false, seq:0, days:"30", sort:"isk", dir:-1, err:null };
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
                  ["other","Other","#6b8399"]];
const _MINE_FLOW_TIP={
  sold:"Sold since you first mined it, at what buyers actually paid",
  listed:"In your open sell orders right now",
  transit:"In a ship's hold (cargo, ore hold, fleet hangar), at risk while undocked",
  stored:"Resting in a station or structure hangar (including containers)",
  other:"Not sold, listed or found in your assets: reprocessed, compressed, used in a build, moved to a corp hangar, lost, or not visible yet (assets lag up to an hour)",
};

// View settings survive a reload (server pref ``mine_view``).
const _MINE_SAVED_KEYS=["days","sort","dir"];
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
}

function mineOnEnterTab(){
  if(!AUTH.loggedIn){ renderMining(); return; }
  if(!MINE.data) loadMining(); else { renderMining(); loadMining(false, true); }
}
// Live stream: the server bumps the account when a new mining snapshot lands.
function mineOnLivePush(){ if(ACTIVE_TAB==="mine" && AUTH.loggedIn) loadMining(false, true); }

async function loadMining(refresh, quiet){
  const seq=++MINE.seq;
  if(!quiet){ MINE.loading=true; renderMining(); }
  const qs=new URLSearchParams({days:MINE.days});
  if(refresh) qs.set("refresh","1");
  let data=null, err=null;
  try{
    const r=await fetch("/api/mining/summary?"+qs.toString());
    data=await r.json();
    if(data && data.error){ err=data.error; data=null; }
  }catch(e){ err="Couldn't reach the server."; }
  if(seq!==MINE.seq) return;            // a newer request superseded this one
  MINE.loading=false;
  if(data){ MINE.data=data; MINE.err=null; } else if(!MINE.data){ MINE.err=err; }
  if(ACTIVE_TAB==="mine") renderMining();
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

function renderMining(){
  const body=$("#mine-body"); if(!body) return;
  _mineDestroyChart();
  if(!AUTH.loggedIn){
    body.innerHTML=`<div class="sum-empty-note">Log in with EVE to track your mining. The ledger, ISK value and time spent mining come from your characters' mining ledger.</div>`;
    return;
  }
  const d=MINE.data;
  const head=`<div class="stats-head">
      <div class="stats-head-title">Mining
        <span class="stats-head-sub">what you mined, what it's worth, and how long it took</span></div>
      <div class="mine-ctrls">
        ${_mineSeg("days", _MINE_RANGES, MINE.days)}
        <button id="mine-refresh" class="secondary mine-refresh" data-tip="Pull the mining ledger from EVE now (ESI refreshes it about every 10 minutes).">&#8635; Refresh</button>
      </div>
    </div>`;
  if(MINE.loading && !d){ body.innerHTML=head+`<div class="sum-loading">Loading mining ledger…</div>`; return; }
  if(!d){ body.innerHTML=head+`<div class="sum-empty-note">Couldn't load mining data${MINE.err?`: ${authEsc(MINE.err)}`:""}.</div>`; return; }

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
             `${fmtISK(flow.listed_isk||0)} on market`+((flow.transit_isk||0)>0?` · <span class="mine-risk">${fmtISK(flow.transit_isk)} in transit</span>`:""),
             "All time, since mining tracking started: what buyers actually paid for your mined resources (before tax and broker fees). On market and in transit are valued at Jita sell.")}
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

function _mineDrawChart(kinds){
  const el=$("#mine-chart"); if(!el || !MINE.data) return;
  if(typeof ApexCharts==="undefined"){
    el.innerHTML=`<div class="wallet-chart-none">Chart unavailable (no internet). The tables below have every figure.</div>`;
    return;
  }
  if(!el.clientWidth){ if(_mineChartRetry++<30) requestAnimationFrame(()=>_mineDrawChart(kinds)); return; }
  const days=MINE.data.daily||[];
  const labels=(MINE.data.kind_labels||{});
  const ts=x=>Date.parse(x.date+"T00:00:00Z");
  const opts={
    chart:{type:"bar", stacked:true, height:240, background:"transparent", fontFamily:"inherit",
      toolbar:{show:false}, zoom:{enabled:false}, animations:{enabled:false}},
    theme:{mode:"dark"},
    series:kinds.map(k=>({name:labels[k]||k, data:days.map(x=>[ts(x), (x.by_kind||{})[k]||0])})),
    colors:kinds.map(k=>_MINE_KIND_COLOR[k]),
    stroke:{show:true, width:2, colors:[_MINE_INK.surface]},
    plotOptions:{bar:{columnWidth:days.length>40?"85%":"60%", borderRadius:3,
      borderRadiusApplication:"end", borderRadiusWhenStacked:"last"}},
    xaxis:{type:"datetime", labels:{datetimeUTC:true, style:{colors:_MINE_INK.axis, fontSize:"10px"}},
      axisBorder:{color:_MINE_INK.grid}, axisTicks:{color:_MINE_INK.grid}},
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
  const flowKeys=known?_MINE_FLOW:_MINE_FLOW.filter(([k])=>k!=="transit"&&k!=="stored");
  const legend=flowKeys.map(([k,l,c])=>`<span class="mine-flow-key" data-tip="${authEsc(_MINE_FLOW_TIP[k])}"><span class="mine-swatch" style="background:${c}"></span>${known||k!=="other"?l:"Unsold"}
      <b>${fmtISK(t[k+"_isk"]||0)}</b></span>`).join("");
  const parts=r=>({sold:r.sold_isk, listed:r.listed_isk, transit:r.transit_isk, stored:r.stored_isk, other:r.other_isk});
  const rows=(p.types||[]).slice();
  const shown=MINE.flowAll?rows:rows.slice(0,10);
  return `<section class="stats-card" id="mine-flow">
    <div class="stats-card-head"><h3>Where it went</h3>
      <span class="stats-card-note">all time, since ${since}: sold at what buyers paid, everything else at Jita sell</span></div>
    ${_mineFlowBar(parts(t), (t.sold_isk||0)+(t.listed_isk||0)+(t.unsold_isk||0), true)}
    <div class="mine-flow-legend">${legend}</div>
    ${known?"":`<div class="sum-none">Couldn't read your assets, so what's unsold isn't split into in transit and stored.</div>`}
    <div class="stats-table-wrap"><table class="ledger-table stats-table">
      <thead><tr><th class="lg-item">Resource</th><th class="num">Mined</th>
        <th class="num" data-tip="Units sold since you first mined it, capped at what you mined">Sold</th>
        <th class="num" data-tip="What buyers paid, before sales tax and broker fees">Received</th>
        <th class="num" data-tip="Your average sale price vs. the current Jita sell price">Avg sale</th>
        <th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.listed)}">On market</th>
        ${known?`<th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.transit)}">In transit</th>
        <th class="num" data-tip="${authEsc(_MINE_FLOW_TIP.stored)}">Stored</th>`:""}
        <th class="num" data-tip="${authEsc(known?_MINE_FLOW_TIP.other:"Mined, not sold and not listed")}">${known?"Other":"Unsold"}</th>
        <th class="num" data-tip="Current Jita sell value of everything not sold yet">Still to sell</th>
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
        <td class="num lg-dimval">${(known?r.other_units:r.unsold_units)?fmtNum(known?r.other_units:r.unsold_units):"—"}</td>
        <td class="num lg-dimval">${fmtISK((r.listed_isk||0)+(r.unsold_isk||0))}</td>
        <td class="mine-flow-col">${_mineFlowBar({sold:r.sold_units, listed:r.listed_units,
          transit:r.transit_units, stored:r.stored_units, other:r.other_units}, r.mined_units)}</td>
      </tr>`;}).join("")}</tbody>
    </table></div>
    ${rows.length>10?`<button class="secondary mine-more" id="mine-flow-toggle">${MINE.flowAll?"Show top 10":`Show all ${rows.length}`}</button>`:""}
  </section>${known?_mineWhereHtml(MINE.data.locations||[], MINE.data.status||[]):""}`;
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
    </tr>`).join("")}</tbody>
  </table>`;
}

function _mineSessionsHtml(sessions){
  if(!sessions.length) return `<div class="sum-none">No timed sessions yet. Time is measured from your next mining onwards.</div>`;
  const shown=sessions.slice(0,50);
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
  </table>${sessions.length>shown.length?`<div class="sum-none">Showing the latest ${shown.length} of ${sessions.length} sessions.</div>`:""}`;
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
  const shown=systems.slice(0,15);
  return `<table class="ledger-table stats-table">
    <thead><tr><th class="lg-item">System</th><th class="num">Volume</th><th class="num">Value</th></tr></thead>
    <tbody>${shown.map(s=>`<tr><td class="lg-item">${authEsc(s.name)}</td>
      <td class="num lg-dimval">${_mineM3(s.m3)}</td><td class="num">${fmtISK(s.isk)}</td></tr>`).join("")}</tbody>
  </table>`;
}

// ── wiring ───────────────────────────────────────────────────────────────────
(function wireMining(){
  const body=$("#mine-body"); if(!body) return;
  body.addEventListener("click", e=>{
    const btn=e.target.closest&&e.target.closest(".stats-seg-btn");
    if(btn && btn.parentElement.dataset.group){
      const group=btn.parentElement.dataset.group, k=btn.dataset.k;
      if(MINE[group]===k) return;
      MINE[group]=k; _mineSaveView(); loadMining();
      return;
    }
    if(e.target.closest&&e.target.closest("#mine-refresh")){ loadMining(true); return; }
    if(e.target.closest&&e.target.closest("#mine-relogin")){ if(typeof doLogin==="function") doLogin(); return; }
    const fl=e.target.closest&&e.target.closest("#mine-flow-toggle");
    if(fl){ MINE.flowAll=!MINE.flowAll; renderMining(); return; }
    const th=e.target.closest&&e.target.closest(".mine-table th[data-sort]");
    if(th && MINE.data){
      const col=th.dataset.sort;
      if(MINE.sort===col) MINE.dir*=-1; else { MINE.sort=col; MINE.dir=(col==="name"||col==="kind")?1:-1; }
      _mineSaveView();
      $("#mine-types").innerHTML=_mineTypesHtml(MINE.data.types||[]);
    }
  });
})();
