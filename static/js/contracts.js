// ══════════════════════════════════════════════════════════════════════════
// CONTRACTS TAB — "what should I craft right now?"
// ══════════════════════════════════════════════════════════════════════════
// The question this tab answers: given what Jita's public contracts actually
// pay, and what I can build (my last Industry scan: skills, blueprints, costs,
// wallet), what should I put in a manufacturing line now?
//
// Evidence: an ask is not a sale. Each scan snapshots every public contract
// in The Forge; a contract that was listed and is gone at the next
// scan before its expiry was bought. That is what "paid" means here. The exit
// price for a craft is the lower of what was paid and the cheapest ask still
// up (you'd have to match it). All of that is computed server-side
// (contract_core.py, unit-tested); this file renders and drives the scan.
//
// The store stays fresh on its own: a background "sentry" re-scans Jita on
// the schedule picked in Settings (Background scans), paused until the user
// arms it there. "⟳ Scan contracts + Industry" runs the contract scan (a
// server job the page polls) — which restarts the sentry's clock when it is
// armed — then re-runs the Industry scan with the Industry tab's current
// settings, so the craft list is computed against fresh costs and the
// Industry table picks up the new contract prices.
let CT = {rows:[], data:null, opp:null, sort:{key:"n_sold", dir:-1}, colw:{},
          loaded:false, loading:false, scanning:false, focusKey:null, filter:""};
let CT_RESIZING = false;

function ctEsc(s){ return s==null?"":String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }
function ctAgo(iso){
  if(!iso) return "—";
  const t=typeof iso==="number"?iso*1000:Date.parse(iso);
  if(isNaN(t)) return "—";
  return fmtAgo(Math.round(Date.now()/1000 - t/1000));
}
function ctPct(v){ return v==null?"—":Math.round(v*100)+"%"; }
function ctSpan(days){
  if(!days) return "no sales window yet";
  if(days<1) return `${Math.max(1,Math.round(days*24))}h`;
  return `${days.toFixed(days<10?1:0)} days`;
}
function ctSigned(v){ return v==null?"—":(v>=0?"+":"−")+fmtISK(Math.abs(v)); }
function ctISK(v){ return v==null?"—":fmtISK(v); }
function ctWindow(){ return $("#contract-window").value||"30"; }

// Tiny inline sparkline of what each sale paid, oldest → newest.
function ctSparkline(hist, W=96, H=24){
  if(!hist||!hist.length) return "";
  const pts=hist.map(h=>({t:Date.parse(h.ts)||0, p:h.price})).filter(h=>h.t>0);
  const t0=Math.min(...pts.map(p=>p.t)), t1=Math.max(...pts.map(p=>p.t));
  // Sales found by one scan share its timestamp: with a single scan's worth of
  // sales there is no "over time" to draw.
  if(!pts.length || t0===t1) return "";
  const P=3;
  const p0=Math.min(...pts.map(p=>p.p)), p1=Math.max(...pts.map(p=>p.p));
  const x=t=>t0===t1?W/2:P+(t-t0)/(t1-t0)*(W-2*P);
  const y=p=>p1===p0?H/2:H-P-(p-p0)/(p1-p0)*(H-2*P);
  const line=pts.map((p,i)=>`${i?"L":"M"}${x(p.t).toFixed(1)},${y(p.p).toFixed(1)}`).join(" ");
  const dots=pts.map(p=>`<circle cx="${x(p.t).toFixed(1)}" cy="${y(p.p).toFixed(1)}" r="1.7" fill="var(--green2)"/>`).join("");
  return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block"><path d="${line}" fill="none" stroke="var(--green2)" stroke-width="1.2" opacity=".6"/>${dots}</svg>`;
}
// Demand-stability verdict → badge. Computed server-side (contract_core
// _stability): sale days out of watched days, paid-price spread, trend.
const CT_STAB = {
  "regular":  {txt:"regular",   cls:"good",  tip:"People keep buying it at about the same price: bought on 3+ different days, early and late in the time watched, prices within ±15%, not falling. Likely still there when your build finishes."},
  "irregular":{txt:"irregular", cls:"warn",  tip:"Sells, but not regularly at a stable price (see why). Size the batch carefully."},
  "one-off":  {txt:"one-off",   cls:"bad",   tip:"Every sale came on a single day: could be one buyer stocking up. Risky to build for."},
  "early":    {txt:"too early", cls:"early", tip:"Fewer than 3 days of scans: keep scanning over a few days to see whether people buy it regularly."},
};
function ctDays(d){
  if(d==null) return "—";
  if(d<1) return `${Math.max(1,Math.round(d*24))}h`;
  if(d<14) return `${d.toFixed(d<3?1:0)}d`;
  return `${Math.round(d/7)}wk`;
}
function ctStabBadge(st, why){
  const b=CT_STAB[st]; if(!b) return "";
  const tip=b.tip+(why&&why.length?" Why not regular: "+why.join("; ")+".":"");
  return `<span class="ct-stab ${b.cls}" title="${ctEsc(tip)}">${b.txt}</span>`;
}
function ctTrendLabel(trend, pct){
  if(!trend) return {txt:"needs more scans", cls:""};
  const p=pct!=null?` ${pct>0?"+":""}${Math.round(pct*100)}%`:"";
  if(trend==="up") return {txt:"↑ rising"+p, cls:"up"};
  if(trend==="down") return {txt:"↓ falling"+p, cls:"down"};
  return {txt:"→ flat", cls:""};
}

// ── What to craft now ──────────────────────────────────────────────────────
function ctOppHtml(o){
  const badges=(o.requires_invention?'<span class="ct-badge t2" title="T2: the cost includes invention (datacores ÷ success chance)">T2 · invent</span>':"")
    +(o.bpo_needed?`<span class="ct-badge buy" title="You don't own this blueprint: the BPO purchase is counted against your wallet">buy BPO ${fmtISK(o.bpo_needed)}</span>`:"");
  const t=ctTrendLabel(o.trend, o.trend_pct);
  const demand=o.proven
    ? `<span class="big">${fmtNum(o.n_sold)} sold</span><span class="sub">≈${o.units_per_week>=10?fmtNum(o.units_per_week):o.units_per_week.toFixed(1)} units/wk · ${ctPct(o.sell_through)} sell-through</span>`
    : `<span class="big" style="color:var(--dim)">no buyer yet</span><span class="sub">${fmtNum(o.n_listed)} listed, none sold</span>`;
  const plan=`<span class="big ct-pos">${ctSigned(o.expected_profit)}</span>`
    +`<span class="sub">build ${o.runs} run${o.runs===1?"":"s"} (${fmtNum(o.units)} u) · needs ${fmtISK(o.capital)}</span>`;
  const notes=[];
  if(o.proven){
    const parts=[];
    if(o.build_days!=null) parts.push(`built in <b>${ctDays(o.build_days)}</b> on one line`);
    if(o.weeks_ahead!=null) parts.push(o.units_ahead>0
      ? `<b>${fmtNum(o.units_ahead)}</b> cheaper/equal unit${o.units_ahead===1?"":"s"} listed ahead (${ctDays(o.weeks_ahead*7)} of sales)`
      : "nothing listed at or below your price");
    if(o.days_to_sell!=null) parts.push(`past sales stayed listed ~<b>${ctDays(o.days_to_sell)}</b>`);
    if(parts.length) notes.push(`<b>Timeline:</b> ${parts.join(" · ")}${o.sold_by_days!=null?` → batch sold in roughly <b>${ctDays(o.sold_by_days)}</b>`:""}.`);
  }
  if(o.stability==="irregular" && o.stability_why && o.stability_why.length)
    notes.push(`<b class="ct-why">Not regular:</b> ${ctEsc(o.stability_why.join(" · "))}.`);
  if(o.market_better) notes.push(`Market pays more: listing on the Jita market nets <b>${ctSigned(o.market_profit_run)}/run</b> vs ${ctSigned(o.profit_run)} by contract.`);
  const note=notes.map(n=>`<div class="ct-opp-note">${n}</div>`).join("");
  const stab=o.proven
    ? `${ctStabBadge(o.stability, o.stability_why)}<span class="sub" title="Days with at least one sale, out of the days a scan could see one · spread of the prices paid · trend of the prices paid">bought ${o.sale_days}/${o.watched_days} days${o.price_spread!=null?` · ±${Math.round(o.price_spread*100)}%`:""} · <span class="ct-trend-i ${t.cls}">${t.txt}</span></span>`
    : `<span class="big" style="color:var(--dim)">unknown</span><span class="sub">no sales to judge</span>`;
  return `<div class="ct-opp">
    <div><div class="ct-opp-name" title="${ctEsc(o.name)}">${ctEsc(o.name)}${badges}</div>
      <span class="sub">cost ${fmtISK(o.unit_cost)}/u${o.out_qty>1?` · ${o.out_qty}/run`:""}</span></div>
    <div><span class="lbl">Sells at</span><span class="big">${fmtISKFull(o.exit_price)}</span>
      <span class="sub" title="${o.proven?`Median paid ${fmtISKFull(o.sold_median)} · cheapest listed ${o.ask_min!=null?fmtISKFull(o.ask_min):"none"}`:"Cheapest contract currently listed — nobody has bought one yet"}">${o.exit_basis}</span></div>
    <div><span class="lbl">Demand (${ctWindow()}d)</span>${demand}</div>
    <div><span class="lbl">Demand stability</span>${stab}</div>
    <div><span class="lbl">Profit / run</span><span class="big ct-pos">${ctSigned(o.profit_run)}</span><span class="sub">${ctPct(o.margin)} on cost</span></div>
    <div><span class="lbl">${o.proven?"A week's demand":"One run"}</span>${plan}</div>
    <button class="ct-go" data-pid="${o.product_id}" data-bp="${o.blueprint_id??""}" title="Open in the Industry planner: materials, live prices, sell paths">→ Industry</button>
    ${note}
  </div>`;
}

// Buy a blueprint copy on contract → build → sell on the market.
function ctBpcHtml(o){
  const f=o.offer||{};
  const t2=o.requires_invention?'<span class="ct-badge t2" title="T2: a bought copy replaces invention">T2</span>':"";
  const sell=o.days_to_sell!=null
    ? `${o.days_to_sell<1?"<1 day":o.days_to_sell.toFixed(1)+" days"} of volume`
    : "volume unknown";
  // The exit is the market: its stability is the Industry scan's read.
  const tr=o.tradeability;
  const mkt=o.spike
    ? `<span class="ct-stab bad" title="${ctEsc(typeof indSpikeTip==="function"?indSpikeTip(o.spike):"Recent price spike")}">price spike</span>`
    : tr!=null ? `<span class="ct-stab ${tr>=60?"good":tr>=30?"warn":"bad"}" title="Industry tradeability (0-100): how reliably the Jita market absorbs this item, from its daily volume">trade ${tr}</span>` : "";
  return `<div class="ct-opp">
    <div><div class="ct-opp-name" title="${ctEsc(o.name)}">${ctEsc(o.name)}${t2}</div>
      <span class="sub">no blueprint owned</span></div>
    <div><span class="lbl">Buy copy</span><span class="big">${fmtISKFull(f.price)}</span>
      <span class="sub" title="In game: search Jita contracts for '${ctEsc(o.name)} Blueprint' (copies). This one: ${f.copies>1?`${f.copies} copies, `:""}${f.runs} runs total, ME${f.me} TE${f.te}. ${fmtNum(o.n_offers)} copies on offer.">${f.runs} run${f.runs===1?"":"s"} · ${fmtISK(f.per_run)}/run · ME${f.me}</span></div>
    <div><span class="lbl">Build</span><span class="big">${o.runs} run${o.runs===1?"":"s"}</span>
      <span class="sub" title="${o.out_qty>1?`${fmtNum(o.units)} units · `:""}materials (at the copy's ME) + job cost, per run${o.build_time?` · ${fmtDur(o.build_time)} per run before the copy's TE`:""}">${fmtISK(o.cost_run)}/run inputs${o.out_qty>1?` · ${fmtNum(o.units)} u`:""}</span></div>
    <div><span class="lbl">Sell on market</span><span class="big">${fmtISKFull(o.unit_price)}</span>${mkt}
      <span class="sub" title="${o.market_exit==="list"?"Listing at the lowest Jita ask (after broker + tax)":"Into Jita buy orders (after tax)"}">${o.market_exit==="list"?"list":"instant"} · ${sell}</span></div>
    <div><span class="lbl">Profit</span><span class="big ct-pos">${ctSigned(o.profit)}</span><span class="sub">${ctPct(o.margin)} on capital</span></div>
    <div><span class="lbl">Needs</span><span class="big">${fmtISK(o.capital)}</span><span class="sub">copy + inputs</span></div>
    <button class="ct-go" data-pid="${o.product_id}" data-bp="${o.blueprint_id??""}" title="Open in the Industry planner: materials, live prices, sell paths">→ Industry</button>
  </div>`;
}

function ctExcludedHtml(o){
  const ex=o.excluded||{}, r=o.reasons||{};
  const parts=Object.keys(r).filter(k=>ex[k]).map(k=>`<b>${fmtNum(ex[k])}</b> ${ctEsc(r[k])}`);
  if(!parts.length) return "";
  return `<div class="ct-excluded">Contract sale: checked <b>${fmtNum(o.checked)}</b> items from your Industry scan. Left out: ${parts.join(" · ")}.</div>`;
}

function renderCraft(){
  const el=$("#contract-craft"); if(!el) return;
  const o=CT.opp, d=CT.data;
  const head=sub=>`<div class="ct-craft-head"><span class="ct-craft-title">⚒ What to craft now</span>${sub||""}</div>`;
  if(!o){ el.innerHTML=head()+`<div class="ct-empty">${_SPIN} Loading…</div>`; return; }
  if(o.state==="login"){
    el.innerHTML=head()+`<div class="ct-empty">Log in with EVE. The craft list needs what <b>you</b> can build: your skills, blueprints and wallet, from an Industry scan.</div>`;
    return;
  }
  if(o.state==="no_scan"){
    el.innerHTML=head()+`<div class="ct-empty">No Industry scan yet. Hit <b>⟳ Scan contracts + Industry</b>: it snapshots Jita's contracts, then runs your Industry scan (category and hub from the Industry tab).</div>`;
    return;
  }
  const scans=(d&&d.scans)||o.scans||0;
  const indAge=o.ind_scanned_at?(Date.now()/1000-o.ind_scanned_at):null;
  const scope=o.ind_group&&o.ind_group!=="all"?"one category":"all categories";
  let sub=`<span class="ct-craft-sub">Your Industry scan (<b>${fmtNum(o.ind_count)}</b> items, ${scope}, ${ctAgo(o.ind_scanned_at)}) × Jita contracts (${scans} scan${scans===1?"":"s"}${o.coverage_days?`, sales over <b>${ctSpan(o.coverage_days)}</b>`:""})`
    +`</span>`;
  // Whose skills / blueprints / wallet the list was filtered by.
  const who=o.ind_char_name?`<b>${ctEsc(o.ind_char_name)}</b>`:"your character";
  sub+=`<div class="ct-craft-who">Only what ${who} can build: manufacturing${o.reasons&&o.reasons.cant_invent?" and invention":""} skills, blueprints owned or buyable, `
    +(o.wallet!=null?`wallet <b>${fmtISK(o.wallet)}</b>`:`<span class="ct-warn-i">wallet unknown, affordability not checked</span>`)
    +`. <label class="ct-toggle-i" title="Carriers, dreadnoughts, FAX, supers, titans and the Rorqual can only be built in a low/null-sec Upwell structure. Tick if you have access to one."><input type="checkbox" id="ct-capitals"${o.capitals?" checked":""}> I can build capital ships (low/null-sec structure)</label></div>`;
  if(o.ind_skills_known===false) sub+=`<span class="ct-warn" title="The Industry scan ran without your character's skills, so it only counts items that need none. Log in (or re-link the character) and scan again.">no skills loaded</span>`;
  if(indAge!=null && indAge>12*3600) sub+=`<span class="ct-warn" title="Material prices move; the costs behind this list are from that scan. Scan again to refresh them.">Industry costs ${ctAgo(o.ind_scanned_at)}</span>`;
  if(o.coverage_days>0 && o.coverage_days<1) sub+=`<span class="ct-warn" title="Weekly demand is extrapolated from less than a day of observation. Scan again later for a steadier estimate.">early estimate</span>`;
  let html=head(sub);
  // ① Build & sell on contract: items Jita contract buyers are paying for.
  const steadyOnly=getPref('ct.regular_only',false)===true;
  const shown=(steadyOnly?o.proven.filter(x=>x.stability==="regular"):o.proven).slice(0,10);
  let sellSec=`<div class="ct-tier">Build &amp; sell on contract
      <label class="ct-toggle" title="Only items people keep buying at about the same price (3+ days with sales, early and late in the watch, ±15%, not falling): demand likely to outlast a long build"><input type="checkbox" id="ct-steady-only"${steadyOnly?" checked":""}> regular buyers only</label></div>`;
  if(scans<2){
    sellSec+=`<div class="ct-empty">Sales are found by comparing scans: a contract listed at one scan and gone at the next, before it expired, was bought.
      ${scans===0?"No contract scan yet. Hit <b>⟳ Scan contracts + Industry</b>, then scan again in a few hours."
                 :`One scan so far (${ctAgo(d&&d.updated_at)}). <b>Scan again in a few hours</b> (ESI refreshes Jita's list every 30 min) to see what's actually selling.`}</div>`;
  }else if(!shown.length){
    sellSec+=o.proven.length
      ? `<div class="ct-empty">${fmtNum(o.n_proven)} profitable item${o.n_proven===1?"":"s"} sell on contract, but none that people buy regularly at a stable price yet. Untick <b>regular buyers only</b> to see them, or keep scanning over a few days.</div>`
      : `<div class="ct-empty">Nothing you can build is selling on Jita contracts at a profit right now. Few manufactured goods trade on contract (mostly capitals and boosters); the market is the usual exit.</div>`;
  }else{
    sellSec+=`<div class="ct-tier-sub">Bought on Jita public contracts while we watched. Ranked by the profit of a week's contract demand, discounted when the buying is irregular or a one-off.</div>
      <div class="ct-opps">${shown.map(ctOppHtml).join("")}</div>`;
    if(o.n_proven>shown.length) sellSec+=`<div class="ct-tier-sub">+${o.n_proven-shown.length} more${steadyOnly?" (some hidden: not bought regularly)":" with smaller expected profit"}.</div>`;
  }
  if(o.unproven.length){
    sellSec+=`<div class="ct-tier-sub" style="margin-top:10px">Listed on contract with no buyer seen yet: profitable only if one shows up. Speculative.</div>
      <div class="ct-opps unproven">${o.unproven.map(ctOppHtml).join("")}</div>`;
  }
  sellSec+=ctExcludedHtml(o);
  // ② Buy a blueprint copy on contract, build, sell on the market. Half of
  // Jita's public contracts are blueprint copies: for a builder the contract
  // feed is first of all where to get the right to build.
  const bpc=o.bpc_buys||[];
  let bpcSec=`<div class="ct-tier">Buy a blueprint copy on contract → build → sell on the market</div>`;
  if(bpc.length){
    bpcSec+=`<div class="ct-tier-sub">Items you can build but hold no blueprint for, with a copy listed on Jita contracts right now. Runs capped at a quarter of a week's market volume, one line's week and your wallet. Ranked by profit after paying for the whole copy.</div>
      <div class="ct-opps">${bpc.map(ctBpcHtml).join("")}</div>`;
    if(o.n_bpc_buys>bpc.length) bpcSec+=`<div class="ct-tier-sub">+${o.n_bpc_buys-bpc.length} more with smaller profit.</div>`;
  }else{
    bpcSec+=`<div class="ct-empty">${scans?"No blueprint copy on Jita contracts turns a profit for what you can build right now.":"Scan to see which blueprint copies on Jita contracts you could build from."}</div>`;
  }
  html+= shown.length ? sellSec+bpcSec : bpcSec+sellSec;
  el.innerHTML=html;
  const cap=el.querySelector("#ct-capitals");
  if(cap) cap.onchange=()=>{ setPref('ct.capitals', cap.checked); loadOpportunities(); };
  const tog=el.querySelector("#ct-steady-only");
  if(tog) tog.onchange=()=>{ setPref('ct.regular_only', tog.checked); renderCraft(); };
  el.querySelectorAll(".ct-go").forEach(btn=>{
    btn.onclick=e=>{
      e.stopPropagation();
      const pid=parseInt(btn.dataset.pid), bp=btn.dataset.bp?parseInt(btn.dataset.bp):null;
      switchTab("ind");
      if(typeof indFocusProduct==="function") indFocusProduct(pid, bp, "Contracts");
    };
  });
}

async function loadOpportunities(){
  // Boot race: this can run before checkAuth's char-data refresh resolves
  // (the tab restores while the bundle is still in flight), and the wallet
  // below comes from that bundle. refreshCharData dedupes onto the running
  // fetch, so wait for it rather than render the craft list with "wallet
  // unknown" and never revisit it.
  if(typeof AUTH!=="undefined" && AUTH.loggedIn && !AUTH.data
     && typeof refreshCharData==="function"){
    try{ await refreshCharData(); }catch(_){ }   // no char data → render without the wallet
  }
  const p=new URLSearchParams({window_days:ctWindow()});
  const w=(typeof indWallet==="function")?indWallet():null;
  if(w!=null) p.set("wallet", w);
  if(getPref('ct.capitals',false)===true) p.set("capitals","1");
  try{
    const r=await fetch("/api/contract_market/opportunities?"+p);
    const d=await r.json();
    if(!r.ok||d.error) throw new Error(d.error||("HTTP "+r.status));
    CT.opp=d;
  }catch(err){
    CT.opp={state:"error"};
    $("#contract-craft").innerHTML=`<div class="ct-empty">Couldn't build the craft list: ${ctEsc(err.message)}</div>`;
    return;
  }
  renderCraft();
}

// The craft list's affordability check runs on the wallet in char data.
// Re-pull when the figure the rendered list was built with no longer matches
// the current one and the tab is on screen: a wallet-less first render that
// char data later corrects, or an SSE push / periodic refresh changing the
// wallet. The fast boot path is covered by loadOpportunities' own wait above.
function contractsOnCharData(){
  if(ACTIVE_TAB!=="contracts"||!CT.opp||CT.opp.state!=="ok") return;
  const w=(typeof indWallet==="function")?indWallet():null;
  if(w!==((CT.opp.wallet!=null)?CT.opp.wallet:null)) loadOpportunities();
}

// ── Evidence table: what Jita contracts are paying ─────────────────────────
const CT_COLS = [
  {k:"name",          t:"Item",          w:260, tip:"Manufacturable items sold on single-type Jita public contracts. Bundles carry no attributable price; abyssal/mutated modules and blueprint copies are left out (each one differs, so their prices don't compare)."},
  {k:"n_sold",        t:"Sold",          w:64,  tip:"Contracts bought in the window: listed at one scan, gone at the next before expiry.", f:fmtNum},
  {k:"units_per_week",t:"≈ units/wk",    w:88,  tip:"Units bought per week over the time we've been watching.", f:v=>v?(v>=10?fmtNum(v):v.toFixed(1)):"—"},
  {k:"sold_median",   t:"Paid",          w:110, tip:"Median per-unit price of those sales (outliers dropped).", f:ctISK},
  {k:"ask_min",       t:"Cheapest ask",  w:110, tip:"Cheapest per-unit price still listed: the price you'd have to match.", f:ctISK},
  {k:"n_listed",      t:"Listed",        w:64,  tip:"Contracts for this item still listed (competition).", f:fmtNum},
  {k:"sell_through",  t:"Sell-through",  w:92,  tip:"Of the contracts that ended, the share that sold rather than expired.", f:ctPct},
  {k:"stab_rank",     t:"Stability",     w:150, tip:"Do people buy it regularly at about the same price? regular (3+ days with sales, early and late in the watch, prices within ±15%, not falling), irregular (hover for why), one-off (all sales on one day) or too early (fewer than 3 days of scans). Then: days with a sale / days watched.", raw:true},
  {k:"days_to_sell",  t:"Listed → sold", w:100, tip:"Median time a sold contract was listed before someone bought it.", f:ctDays},
  {k:"trend",         t:"Paid over time",w:120, tip:"Each dot is one sale.", raw:true},
  {k:"last_sale",     t:"Last sale",     w:90,  tip:"When the most recent sale was seen.", f:ctAgo},
];

function ctSetColgroup(){
  $("#contract-cg").innerHTML=CT_COLS.map(c=>`<col style="width:${CT.colw[c.k]||c.w}px">`).join("");
}
const _CT_RESIZE_CTX={get resizing(){return CT_RESIZING;},set resizing(v){CT_RESIZING=v;},tblSel:'#contract-tbl',get colw(){return CT.colw;},setCg:ctSetColgroup,save:null};

function renderContractTable(){
  const thead=$("#contract-tbl thead"), tbody=$("#contract-tbl tbody");
  $("#contract-tbl").style.tableLayout="fixed";
  ctSetColgroup();
  thead.innerHTML="<tr>"+CT_COLS.map(c=>{
    const active=CT.sort.key===c.k;
    const arrow=active?(CT.sort.dir<0?" ▼":" ▲"):"";
    return `<th data-k="${c.k}" data-tip="${ctEsc(c.tip)}"${active?' class="sorted"':''}>${c.t}${arrow}<span class="resizer"></span></th>`;
  }).join("")+"</tr>";
  thead.querySelectorAll("th").forEach((th,i)=>{
    th.onclick=()=>{
      if(CT_RESIZING){ CT_RESIZING=false; return; }
      const k=th.dataset.k==="trend"?"trend_pct":th.dataset.k;
      if(CT.sort.key===k) CT.sort.dir*=-1; else CT.sort={key:k, dir:k==="name"?1:-1};
      renderContractTable();
    };
    th.querySelector(".resizer").addEventListener("mousedown",e=>startResize(e,CT_COLS[i].k,_CT_RESIZE_CTX));
  });
  const f=CT.filter.trim().toLowerCase();
  const rows=CT.rows.filter(r=>!f||(r.name||"").toLowerCase().includes(f)).sort((a,b)=>{
    const k=CT.sort.key, d=CT.sort.dir;
    let x=a[k], y=b[k];
    if(typeof x==="string"||typeof y==="string") return String(x||"").localeCompare(String(y||""))*d;
    if(x==null) x=-Infinity; if(y==null) y=-Infinity;
    return (x-y)*d || (b.n_listed-a.n_listed);
  });
  tbody.innerHTML=rows.map(r=>{
    const tds=CT_COLS.map(c=>{
      if(c.k==="name") return `<td title="${ctEsc(r.name)}">${ctEsc(r.name)}${r.bpc?'<span class="ct-bpc">BPC</span>':""}</td>`;
      if(c.k==="stab_rank"){
        return `<td>${r.stability?`${ctStabBadge(r.stability, r.stability_why)} <span style="color:var(--dim)">${r.sale_days}/${r.watched_days}d</span>`:'<span style="color:var(--dim2)">—</span>'}</td>`;
      }
      if(c.k==="trend"){
        const sp=ctSparkline(r.history);
        return `<td>${sp||`<span style="color:var(--dim2)">${r.n_sold?"one scan's sales":"no sales"}</span>`}</td>`;
      }
      const v=r[c.k];
      return `<td>${c.f?c.f(v):(v==null?"—":v)}</td>`;
    }).join("");
    return `<tr style="cursor:pointer" data-key="${ctEsc(r.key)}" class="${CT.focusKey===r.key?"ct-row-focus":""}">${tds}</tr>`;
  }).join("");
  if(!rows.length){
    const msg=!CT.data||!CT.data.scans
      ? "No contract scan yet: hit ⟳ Scan contracts + Industry."
      : (f?"No item matches the filter.":"Nothing in this window.");
    tbody.innerHTML=`<tr><td colspan="${CT_COLS.length}" style="text-align:center;color:var(--dim);padding:26px">${msg}</td></tr>`;
  }
  tbody.querySelectorAll("tr[data-key]").forEach(tr=>{
    tr.onclick=()=>{
      if(CT_RESIZING){ CT_RESIZING=false; return; }
      const key=tr.dataset.key;
      CT.focusKey=CT.focusKey===key?null:key;
      renderContractTable(); loadEvidence();
    };
  });
  const d=CT.data;
  $("#contract-table-sub").textContent=d&&d.scans
    ? `${d.craftable_only?"manufacturable products only · ":""}${fmtNum(d.n_proven)} with sales · ${fmtNum(d.n_types)} on contract${d.n_types>CT.rows.length?` · top ${CT.rows.length} shown`:""}`
    : "";
}

async function loadEvidence(){
  const el=$("#contract-evidence");
  if(!CT.focusKey){ el.innerHTML=""; return; }
  const key=CT.focusKey;
  const row=CT.rows.find(r=>r.key===key)||{};
  el.innerHTML=`<div class="ct-ev-head">${ctEsc(row.name||key)} ${_SPIN}</div>`;
  let d;
  try{ d=await (await fetch("/api/contract_market/type?"+new URLSearchParams({key}))).json(); }
  catch(e){ el.innerHTML=""; return; }
  if(CT.focusKey!==key) return;
  const cs=d.contracts||[];
  el.innerHTML=`<div class="ct-ev-head">${ctEsc(row.name||key)}: the ${cs.length} contract${cs.length===1?"":"s"} behind this row <span style="text-transform:none;letter-spacing:0;color:var(--dim2);font-weight:400">(click the row again to close)</span></div>`
    +cs.map(c=>{
      const when=c.outcome==="sold"?`bought ≈${ctAgo(c.gone_at)}`
        :c.outcome==="expired"?`expired unsold`
        :`listed since ${ctAgo(c.observed_at)}`;
      return `<div class="ct-ev-row"><span class="ct-ev-out ${c.outcome}">${c.outcome}</span>
        <span class="ct-ev-price">${fmtISKFull(c.unit_price)} /u</span>
        <span>${c.qty>1?`× ${fmtNum(c.qty)} = ${fmtISK(c.price)}`:""}${c.type==="auction"?" · auction buyout":""}</span>
        <span class="ct-ev-meta">${when}</span></div>`;
    }).join("");
}

async function loadContractMarket(){
  if(CT.loading) return;
  CT.loading=true;
  try{
    const r=await fetch("/api/contract_market?"+new URLSearchParams({window_days:ctWindow()}));
    const d=await r.json();
    if(!r.ok||d.error) throw new Error(d.error||("HTTP "+r.status));
    const STAB_ORDER={"regular":4,"irregular":3,"early":2,"one-off":1};
    CT.data=d; CT.loaded=true;
    CT.rows=(d.rows||[]).map(r=>({...r, stab_rank:r.stability
      ? STAB_ORDER[r.stability]*1000+(r.watched_days?r.sale_days/r.watched_days:0) : null}));
    if(CT.focusKey && !CT.rows.some(r=>r.key===CT.focusKey)) CT.focusKey=null;
    renderContractTable(); renderContractStatus(); loadEvidence();
    if(d.job&&d.job.status==="running"&&!CT.scanning) followContractScan(false);
  }catch(err){
    if(ACTIVE_TAB==="contracts") setStatus("Contract load failed: "+ctEsc(err.message), true);
  }finally{ CT.loading=false; }
  await loadOpportunities();
}

// The sentry's schedule as a status-bar fragment: the interval and when the
// next scan lands — or why none is scheduled (paused until the user arms it
// in Settings, or the interval set to off). The last line is a defensive
// fallback: armed but no deadline yet (the brief window after a restart).
function ctSentryNote(s){
  if(!s||!s.interval_hours) return " · auto-scan off";
  const every=s.interval_hours===1?"hourly":`every ${s.interval_hours}h`;
  if(!s.armed) return ` · auto-scan ${every} · paused: arm it in Settings`;
  return s.next_scan?` · auto-scan ${every} · next at ${sentryNextAt(s.next_scan)} (in ${fmtUntil(s.next_scan)})`
                    :` · auto-scan ${every} · armed: clock starts on the next tick`;
}

function renderContractStatus(){
  const d=CT.data; if(!d||ACTIVE_TAB!=="contracts"||CT.scanning) return;
  if(!d.scans){ setStatus(`<span class="pill"><b>Jita</b> public contracts</span><span class="ts">no scan yet${ctSentryNote(d.sentry)}</span>`); return; }
  setStatus(`<span class="pill"><b>Jita</b> public contracts</span>`
    +`<span class="pill"><b>${fmtNum(d.n_proven)}</b> items with sales · <b>${fmtNum(d.n_contracts)}</b> contracts tracked</span>`
    +`<span class="ts">last scan ${ctAgo(d.updated_at)} · ${d.scans} scan${d.scans===1?"":"s"}`
    +(d.coverage_days?` · sales seen over ${ctSpan(d.coverage_days)}`:" · scan again later to see what sells")
    +ctSentryNote(d.sentry)+`</span>`);
}

// ── Scan: contracts, then Industry ─────────────────────────────────────────
function renderScanBox(step, msg, pct, failed){
  const box=$("#contract-scanbox");
  if(!step){ box.classList.add("hidden"); box.innerHTML=""; return; }
  const order=["contracts","industry","done"];
  const at=order.indexOf(step);
  const cls=i=> failed&&i===at?"err":(i<at||step==="done"?"ok":(i===at?"on":""));
  box.classList.remove("hidden");
  box.innerHTML=`<div class="ct-scan-steps">
      <span class="ct-step ${cls(0)}">${cls(0)==="ok"?"✓":"①"} Jita contracts</span>
      <span class="ct-step ${cls(1)}">${cls(1)==="ok"?"✓":"②"} Industry costs</span>
      <span class="ct-step ${step==="done"?"ok":""}">${step==="done"?"✓":"③"} Craft list</span>
    </div>
    ${pct!=null&&step!=="done"?`<div class="prog-track"><div class="prog-fill" style="width:${Math.max(2,Math.min(100,pct))}%"></div></div>`:""}
    <div class="ct-scan-msg">${msg||""}</div>`;
}

function ctJobMsg(j){
  if(j.phase==="list") return [`Listing Jita public contracts… page ${j.done||0}${j.total?" of "+j.total:""}`, j.total?5*j.done/j.total:2];
  if(j.phase==="items"){
    const pct=j.total?5+90*(j.done||0)/j.total:50;
    return [`Reading item lines of new contracts… ${fmtNum(j.done||0)} / ${fmtNum(j.total||0)}`
      +(j.total>3000?" (a first scan reads every contract once: a few minutes)":""), pct];
  }
  if(j.phase==="save") return ["Working out what sold since the last scan…", 97];
  return ["Starting…", 1];
}

// Poll the contract job until it ends. Returns true when it completed.
async function followContractScan(chained){
  CT.scanning=true;
  setCtButtons();
  for(;;){
    let j=null;
    try{ j=(await (await fetch("/api/contract_market/status")).json()).job; }catch(e){}
    if(j && j.status==="running"){
      const [msg,pct]=ctJobMsg(j);
      renderScanBox("contracts", msg, pct);
    }else if(j && j.status==="error"){
      renderScanBox("contracts", "Contract scan failed: "+ctEsc(j.error||"unknown error")+". Nothing was marked sold.", null, true);
      CT.scanning=false; setCtButtons();
      return false;
    }else if(j && j.status!=="done"){
      // "idle": the server restarted mid-scan. Progress up to the last
      // checkpoint is kept; nothing was marked sold.
      renderScanBox("contracts", "The contract scan was interrupted (server restart). Scan again to finish it; items already read are kept.", null, true);
      CT.scanning=false; setCtButtons();
      return false;
    }else if(j){
      const r=j.result||{};
      renderScanBox(chained?"industry":"done",
        `Contracts: ${fmtNum(r.contracts_seen)} listed · ${fmtNum(r.new_contracts)} new · ${fmtNum(r.gone)} gone since the last scan (${r.elapsed_s}s)`, chained?0:null);
      if(!chained){ CT.scanning=false; setCtButtons(); await loadContractMarket(); }
      return true;
    }
    await new Promise(res=>setTimeout(res,1500));
  }
}

async function scanContractsAndIndustry(){
  if(CT.scanning) return;
  CT.scanning=true; setCtButtons();
  renderScanBox("contracts","Starting…",1);
  setStatus("Scanning Jita contracts…");
  try{
    const r=await fetch("/api/contract_market/refresh",{method:"POST"});
    const d=await r.json().catch(()=>({}));
    if(!r.ok||d.error) throw new Error(d.error||("HTTP "+r.status));
  }catch(err){
    renderScanBox("contracts","Couldn't start the scan: "+ctEsc(err.message),null,true);
    CT.scanning=false; setCtButtons(); return;
  }
  const ok=await followContractScan(true);
  if(!ok){ setStatus("Contract scan failed.", true); return; }
  CT.scanning=true; setCtButtons();
  await loadContractMarket();   // the table refreshes while Industry runs

  if(typeof AUTH!=="undefined" && AUTH.loggedIn && typeof scanInd==="function"){
    const contractsMsg=$("#contract-scanbox .ct-scan-msg").innerHTML;
    renderScanBox("industry", "Re-running your Industry scan with the Industry tab's settings…", 1);
    // The Industry category list loads lazily; wait for it so the scan uses
    // the category saved on the Industry tab, not the placeholder.
    if(!IND.groupsLoaded && typeof loadIndGroups==="function"){ try{ await loadIndGroups(); }catch(e){} }
    const res=await scanInd(false, {onProgress:(msg,pct,isErr)=>
      renderScanBox("industry", ctEsc(msg), pct, isErr)});
    if(!res){
      CT.scanning=false; setCtButtons();
      setStatus("Industry scan failed; the craft list uses your previous Industry scan.", true);
      await loadOpportunities();
      return;
    }
    renderScanBox("done", `${contractsMsg} · Industry: ${fmtNum(res.count)} items priced at ${ctEsc(res.station_name||"")}`);
  }else{
    renderScanBox("done", "Contracts scanned. Log in with EVE to refresh your Industry costs and get a craft list.");
  }
  CT.scanning=false; setCtButtons();
  await loadOpportunities();
  renderContractStatus();
  setTimeout(()=>{ if(!CT.scanning) renderScanBox(null); }, 20000);
}

function setCtButtons(){
  const btn=$("#contract-refresh"); if(!btn) return;
  btn.disabled=CT.scanning;
  btn.innerHTML=CT.scanning?`${_SPIN} Scanning…`:"⟳ Scan contracts + Industry";
}

// Entering the tab reads what the server already has (cheap; no ESI). Scans
// happen only on the button.
function contractsOnEnterTab(){
  if(!CT.loaded) loadContractMarket();
  else { renderContractStatus(); loadOpportunities(); }
}

// ── Wiring ─────────────────────────────────────────────────────────────────
(function initContractTab(){
  $("#contract-window").value=getPref('ct.window','30');
  $("#contract-refresh").onclick=()=>scanContractsAndIndustry();
  $("#contract-window").addEventListener("change",()=>{
    setPref('ct.window', $("#contract-window").value);
    if(CT.loaded) loadContractMarket();
  });
  $("#contract-filter").addEventListener("input",e=>{ CT.filter=e.target.value; renderContractTable(); });
})();
