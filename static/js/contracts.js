// ══════════════════════════════════════════════════════════════════════════
// CONTRACTS TAB — public-contract price signal
// ══════════════════════════════════════════════════════════════════════════
// Every public contract a player listed in a region (ESI keeps ~30 days).
// Single-item contracts give a clean per-unit ASK — a reference exit for
// items the market can't price well (T2 blueprint copies, rigs, ships).
// It is an ask, not a fill: treat it like an instant dump, not a sale.
// The Industry tab consumes the median as a third sell channel (1% fee,
// 500K cap, no market tax).
let CT = {rows:[], sort:{key:"median", dir:-1}, colw:{}, lastData:null,
          loaded:false, loading:false, rescanning:false, focusType:null, focusName:null};
let CT_RESIZING = false;

const CT_REGION_NAMES = {
  10000042:"The Citadel (Jita)",
  10000002:"The Forge (Amarr)",
  10000043:"Domain (Minmatar)",
  10000032:"Sinq Laison (Gallente)",
  10000030:"Heimatar (Caldari)",
};

const CT_COLS = [
  {k:"name",      t:"Item",       w:250, tip:"Item with public contracts in this region. Single-item contracts only — multi-item bundles carry no attributable price."},
  {k:"n",         t:"N",          w:52,  tip:"Number of single-item contracts for this item in the window — each is one price point."},
  {k:"median",    t:"Median ask", w:115, tip:"Median of the contract asks — the reference exit price the Industry tab uses. An ask, not a fill.", f:fmtISK},
  {k:"min",       t:"Low",        w:100, tip:"Lowest contract ask in the window.", f:fmtISK},
  {k:"max",       t:"High",       w:100, tip:"Highest contract ask in the window.", f:fmtISK},
  {k:"sigma_pct", t:"σ %",        w:70,  tip:"Price spread: stdev as % of the median. Low = sellers agree on a price (stable signal); high = the market can't price it.", f:v=>v===null||v===undefined?"—":v.toFixed(0)+"%"},
  {k:"last_seen", t:"Last seen",  w:95,  tip:"How recently the newest contract for this item was still listed publicly.", f:ctAgo},
  {k:"trend",     t:"Trend",      w:110, tip:"Asks over time — one dot per contract, placed when we first saw it listed. Click a row to see its individual contracts below.", raw:true},
];

function ctAgo(iso){
  if(!iso) return "—";
  const t = Date.parse(iso);
  if(isNaN(t)) return "—";
  return fmtAgo(Math.round(Date.now()/1000 - t/1000));
}
function ctExpiry(iso){
  if(!iso) return "";
  const t = Date.parse(iso);
  if(isNaN(t)) return "";
  const d = (t - Date.now())/86400000;
  if(d < 0) return "expired";
  if(d < 1) return "expires soon";
  return `expires in ${Math.round(d)}d`;
}
// Tiny inline SVG sparkline — one dot per contract, positioned by when we
// first observed it (the server already sorts history by that timestamp).
function ctSparkline(hist){
  if(!hist || hist.length===0) return "";
  const W=96, H=26, P=3;
  const pts = hist.map(h=>({t:Date.parse(h.ts)||0, p:h.price})).filter(h=>h.t>0);
  if(pts.length===0) return "";
  if(pts.length===1)
    return `<svg width="${W}" height="${H}"><circle cx="${W/2}" cy="${H/2}" r="2.5" fill="var(--cyan)"/></svg>`;
  const t0=Math.min(...pts.map(p=>p.t)), t1=Math.max(...pts.map(p=>p.t));
  const p0=Math.min(...pts.map(p=>p.p)), p1=Math.max(...pts.map(p=>p.p));
  const x = t => t0===t1 ? W/2 : P + (t-t0)/(t1-t0)*(W-2*P);
  const y = p => p1===p0 ? H/2 : H-P - (p-p0)/(p1-p0)*(H-2*P);
  const line = pts.map((p,i)=>`${i?"L":"M"}${x(p.t).toFixed(1)},${y(p.p).toFixed(1)}`).join(" ");
  const dots = pts.map(p=>`<circle cx="${x(p.t).toFixed(1)}" cy="${y(p.p).toFixed(1)}" r="1.8" fill="var(--cyan2)"/>`).join("");
  return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block"><path d="${line}" fill="none" stroke="var(--cyan)" stroke-width="1.2" opacity=".7"/>${dots}</svg>`;
}

function ctSetColgroup(){
  $("#contract-cg").innerHTML=CT_COLS.map(c=>{
    const w=CT.colw[c.k]; return `<col${w?` style="width:${w}px"`:""}>`;
  }).join("");
}
const _CT_RESIZE_CTX={get resizing(){return CT_RESIZING;},set resizing(v){CT_RESIZING=v;},tblSel:'#contract-tbl',get colw(){return CT.colw;},setCg:ctSetColgroup,save:null};
function startCtResize(e,key){ startResize(e,key,_CT_RESIZE_CTX); }

function renderContractTable(){
  const thead=$("#contract-tbl thead"), tbody=$("#contract-tbl tbody");
  const haveW=CT_COLS.every(c=>CT.colw[c.k]);
  $("#contract-tbl").style.tableLayout=haveW?"fixed":"auto";
  ctSetColgroup();
  thead.innerHTML="<tr>"+CT_COLS.map(c=>{
    const active=CT.sort.key===c.k;
    const arrow=active?(CT.sort.dir<0?" ▼":" ▲"):"";
    const tip=c.tip?` data-tip="${c.tip.replace(/"/g,'&quot;')}"`: "";
    return `<th data-k="${c.k}"${tip}${active?' class="sorted"':''}>${c.t}${arrow}<span class="resizer"></span></th>`;
  }).join("")+"</tr>";
  thead.querySelectorAll("th").forEach((th,i)=>{
    th.onclick=()=>{
      if(CT_RESIZING){ CT_RESIZING=false; return; }
      const k=th.dataset.k;
      if(CT.sort.key===k) CT.sort.dir*=-1;
      else CT.sort={key:k, dir:k==="name"?1:-1};
      renderContractTable();
    };
    th.querySelector(".resizer").addEventListener("mousedown",e=>startCtResize(e,CT_COLS[i].k));
  });
  if(!haveW){
    requestAnimationFrame(()=>{
      thead.querySelectorAll("th").forEach((th,i)=>{
        const c=CT_COLS[i];
        CT.colw[c.k]=CT.colw[c.k]||c.w||Math.ceil(th.getBoundingClientRect().width);
      });
      $("#contract-tbl").style.tableLayout="fixed"; ctSetColgroup();
    });
  }
  const rows=[...CT.rows].sort((a,b)=>{
    const k=CT.sort.key, d=CT.sort.dir;
    let x=a[k], y=b[k];
    if(typeof x==="string") return x.localeCompare(y)*d;
    if(x===null||x===undefined) x=-Infinity;
    if(y===null||y===undefined) y=-Infinity;
    return (x-y)*d;
  });
  tbody.innerHTML=rows.map((r,i)=>{
    const tds=CT_COLS.map(c=>{
      let v=r[c.k], txt;
      if(c.raw) txt=c.k==="trend"?ctSparkline(r.history):"-";
      else txt=c.f?c.f(v):(v===null||v===undefined?"-":v);
      const focused=CT.focusType===r.type_id;
      return `<td class="${focused?"ct-focused":""}">${txt}</td>`;
    }).join("");
    return `<tr style="cursor:pointer" data-tid="${r.type_id}" class="${CT.focusType===r.type_id?"ct-row-focus":""}">${tds}</tr>`;
  }).join("");
  if(!rows.length)
    tbody.innerHTML=`<tr><td colspan="${CT_COLS.length}" style="text-align:center;color:var(--dim);padding:26px">No single-item contracts in this window yet — the background scan runs every 30 minutes, or hit ⟳ Rescan.</td></tr>`;
  tbody.querySelectorAll("tr[data-tid]").forEach(tr=>{
    tr.onclick=()=>{
      if(CT_RESIZING){CT_RESIZING=false;return;}
      const tid=tr.dataset.tid;
      if(CT.focusType===tid){ CT.focusType=null; CT.focusName=null; }
      else{
        CT.focusType=tid;
        CT.focusName=(CT.rows.find(r=>r.type_id===tid)||{}).name||tid;
      }
      renderContractTable(); renderContractRecent();
    };
  });
}

function renderContractRecent(){
  const el=$("#contract-recent");
  const d=CT.lastData;
  if(!d){ el.innerHTML=""; return; }
  const names=d.names||{};
  let recent=d.recent||[];
  let heading=`Recent public contracts — ${recent.length}`;
  if(CT.focusType){
    recent=recent.filter(o=>(o.items||[]).length===1 && String(o.items[0].type_id)===CT.focusType);
    heading=`${CT.focusName} — ${recent.length} contract${recent.length===1?"":"s"} <span class="ct-clear-hint">(row clicked again clears)</span>`;
  }
  if(!recent.length){ el.innerHTML=""; return; }
  el.innerHTML=`<div class="ct-recent-head">${heading}</div>`+recent.map(o=>{
    const it=(o.items||[])[0]||{};
    const name=names[String(it.type_id)]||"Type "+it.type_id;
    const qty=it.quantity>1?` ×${Math.round(it.quantity)}`:"";
    const bpc=it.is_blueprint_copy?' <span class="ct-bpc">BPC</span>':"";
    const kind=o.type==="auction"?"auction":"buyout";
    const price=o.price!=null?fmtISKFull(o.price):"no price";
    const meta=[ctAgo(o.date_issued)&&`issued ${ctAgo(o.date_issued)}`,
                ctExpiry(o.date_expired),
                o.last_seen?`listed ${ctAgo(o.last_seen)}`:null]
               .filter(Boolean).join(" · ");
    return `<div class="ct-recent-row">
      <span class="ct-r-name">${name}${qty}${bpc}</span>
      <span class="ct-r-price">${price}</span>
      <span class="ct-r-kind ct-${kind}">${kind}</span>
      <span class="ct-r-meta">${meta}</span>
    </div>`;
  }).join("");
}

function renderContractStatus(){
  const d=CT.lastData; if(!d||ACTIVE_TAB!=="contracts") return;
  const a=d.analysis||{};
  const nTypes=Object.keys(a.types||{}).length;
  const nSingle=Object.values(a.types||{}).reduce((s,t)=>s+t.n,0);
  const region=CT_REGION_NAMES[d.region_id]||("Region "+d.region_id);
  const ls=d.last_scan;
  const scanTxt=ls
    ? `scan ${ctAgo(ls.scanned_at)} · ${ls.contracts_seen} contracts · ${ls.new_contracts} new · ${ls.elapsed_s}s`
    : "no scan recorded yet — hit ⟳ Rescan";
  setStatus(
    `<span class="pill"><b>${region}</b></span>`
    +`<span class="pill"><b>${nTypes}</b> types · <b>${nSingle}</b> single-item contracts · <b>${a.n_multi||0}</b> multi-item (no price)</span>`
    +`<span class="ts">${scanTxt} · window ${d.window_days}d</span>`);
}

function showContractProgress(msg, sub, pct){
  $("#contract-tbl").classList.add("hidden");
  $("#contract-recent").innerHTML="";
  $("#contract-progress").classList.remove("hidden");
  $("#contract-prog-label").textContent=msg;
  $("#contract-prog-sub").textContent=sub||"";
  $("#contract-prog-fill").style.width=(pct||0)+"%";
}
function hideContractProgress(){
  $("#contract-progress").classList.add("hidden");
  $("#contract-tbl").classList.remove("hidden");
}

async function loadContractMarket(){
  // Guarded entry point (button / tab-restore). rescanContractMarket calls
  // _doLoadContractMarket directly — it must NOT hit this guard, because it
  // runs while CT.rescanning is still true and would silently no-op, leaving
  // the progress overlay up forever.
  if(CT.loading||CT.rescanning) return;
  return _doLoadContractMarket();
}

async function _doLoadContractMarket(){
  if(CT.loading) return;
  CT.loading=true;
  const go=$("#contract-go"); go.disabled=true; go.textContent="Loading…";
  showContractProgress("Loading contract signal…","",30);
  setStatus("Loading…");
  try{
    const region=$("#contract-region").value;
    const windowDays=$("#contract-window").value;
    const r=await fetch(`/api/contract_market?region=${region}&window_days=${windowDays}`);
    const d=await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(d.error||("HTTP "+r.status));
    CT.lastData=d; CT.loaded=true; CT.focusType=null; CT.focusName=null;
    CT.rows=Object.entries(d.analysis.types||{}).map(([tid,s])=>({
      type_id:tid,
      name:d.names&&d.names[tid]?d.names[tid]:"Type "+tid,
      n:s.n, min:s.min, median:s.median, max:s.max, sigma_pct:s.sigma_pct,
      first_seen:s.first_seen, last_seen:s.last_seen, history:s.history||[],
    }));
    hideContractProgress();
    renderContractStatus(); renderContractTable(); renderContractRecent();
    renderCraftStrip();
  }catch(err){
    hideContractProgress();
    setStatus("Contract load failed: "+err.message, true);
  }finally{
    CT.loading=false; go.disabled=false; go.textContent="Load";
  }
}

async function rescanContractMarket(){
  if(CT.loading||CT.rescanning) return;
  CT.rescanning=true;
  const btn=$("#contract-refresh"); btn.disabled=true; btn.textContent="Scanning…";
  const go=$("#contract-go"); go.disabled=true;
  showContractProgress("Rescanning public contracts…",
    "Fetches ESI live. A first scan of a region pulls every contract's item list — can take a minute.", 5);
  setStatus("Rescanning…");
  try{
    const region=$("#contract-region").value;
    const r=await fetch(`/api/contract_market/refresh?region=${region}`,{method:"POST"});
    const d=await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(d.error||("HTTP "+r.status));
    setStatus(`Scan complete — ${d.contracts_seen} contracts, ${d.new_contracts} new, ${d.items_fetched} item-fetches (${d.elapsed_s}s)`);
    await _doLoadContractMarket();
  }catch(err){
    hideContractProgress();
    setStatus("Rescan failed: "+err.message, true);
  }finally{
    CT.rescanning=false;
    btn.disabled=false; btn.textContent="⟳ Rescan"; go.disabled=false;
  }
}

// ── Best to craft now ──────────────────────────────────────────────────────
// Cross-references the contract signal with the Industry scan (IND.rows) to
// surface realistic craft opportunities: buildable, affordable, profitable
// via contract, and not requiring T2 invention. Ranked by margin.

function ctCraftLookup(){
  if(typeof IND==="undefined"||!IND.rows||!IND.rows.length) return new Map();
  const m=new Map();
  for(const r of IND.rows){ if(r.product_id!=null) m.set(r.product_id,r); }
  return m;
}

function ctCraftable(r,wallet){
  // Structural filters only — profit is computed live in renderCraftStrip.
  if(!r.buildable) return false;
  if(r.requires_invention) return false;
  if(!r.bp_available && !r.owned_bp_me_te) return false;
  if(r.missing_price) return false;
  if(wallet!=null){
    const owns=r.owned_bp_me_te||(r.other_owners&&r.other_owners.length);
    if(owns){ if(r.total_cost>wallet) return false; }
    else if(r.bp_price!=null){ if(r.bp_price+r.total_cost>wallet) return false; }
  }
  return true;
}

// Compute contract profit/margin live from CT data (not the stale scan value).
function ctContractProfit(indRow,ctRow){
  const outQty=indRow.out_qty||1;
  const ask=ctRow.median;
  if(!ask||ask<=0) return null;
  // 1% fee capped at 500k per sale, no tax/broker.
  const fee=Math.min(ask*outQty*0.01,500000);
  const revenue=ask*outQty-fee;
  const cost=indRow.total_cost||0;
  const profit=revenue-cost;
  if(profit<=0) return null;
  return {profit,margin:profit/revenue};
}

function ctTrendLabel(hist){
  if(!hist||hist.length<2) return {label:"—",cls:""};
  const first=hist[0].price, last=hist[hist.length-1].price;
  if(!first||first===0) return {label:"—",cls:""};
  const ch=(last-first)/first;
  if(ch>0.05) return {label:"↑ rising",cls:"pos"};
  if(ch<-0.05) return {label:"↓ falling",cls:"neg"};
  return {label:"→ flat",cls:""};
}

function renderCraftStrip(){
  const el=$("#contract-craft-strip");
  if(!el) return;
  const lookup=ctCraftLookup();
  if(!lookup.size){
    el.innerHTML=`<div class="ct-craft-head"><span class="ct-craft-title">⚒ Best to craft now</span></div>
      <div class="ct-craft-empty">Run an <b>Industry scan</b> first — the craft strip cross-references contract prices with your buildable, affordable items.</div>`;
    el.classList.remove("hidden");
    return;
  }
  const wallet=(typeof indWallet==="function")?indWallet():null;
  const cands=[];
  let nNoContract=0,nUnbuildable=0,nUnaffordable=0,nUnprofitable=0;
  for(const [tid,indRow] of lookup){
    const ctRow=CT.rows.find(r=>String(r.type_id)===String(tid));
    if(!ctRow){ nNoContract++; continue; }
    if(!ctCraftable(indRow,wallet)){
      if(!indRow.buildable) nUnbuildable++;
      else if(indRow.missing_price) nUnbuildable++;
      else nUnaffordable++;
      continue;
    }
    const p=ctContractProfit(indRow,ctRow);
    if(!p){ nUnprofitable++; continue; }
    cands.push({
      type_id:tid, name:indRow.product_name,
      ask:ctRow.median, trend:ctRow.history||[],
      margin:p.margin, profit:p.profit,
      cost:indRow.total_cost, bp:indRow.bp_price,
      bpId:indRow.blueprint_id,
    });
  }
  cands.sort((a,b)=>(b.margin||0)-(a.margin||0));
  const top=cands.slice(0,10);
  if(!top.length){
    const diag=[];
    if(nNoContract) diag.push(nNoContract+" have no contract signal");
    if(nUnbuildable) diag.push(nUnbuildable+" unbuildable/unpriced");
    if(nUnaffordable) diag.push(nUnaffordable+" unaffordable");
    if(nUnprofitable) diag.push(nUnprofitable+" unprofitable via contract");
    const detail=diag.length?" "+diag.join(", ")+".":"";
    el.innerHTML=`<div class="ct-craft-head"><span class="ct-craft-title">⚒ Best to craft now</span></div>
      <div class="ct-craft-empty">No realistic craft opportunities right now.${detail} <b>${lookup.size}</b> Industry items checked against <b>${CT.rows.length}</b> contract types.</div>`;
    el.classList.remove("hidden");
    return;
  }
  el.innerHTML=`<div class="ct-craft-head">
      <span class="ct-craft-title">⚒ Best to craft now</span>
      <span class="ct-craft-sub">${top.length} realistic · ranked by margin · contract ask is a reference, not a guaranteed fill</span>
    </div>
    <div class="ct-craft-list">`+
    top.map(c=>{
      const t=ctTrendLabel(c.trend);
      const costStr=c.bp!=null?`cost ${fmtISK(c.cost)} + BPO ${fmtISK(c.bp)}`:`cost ${fmtISK(c.cost)}`;
      return `<div class="ct-craft-item">
        <span class="ct-craft-name">${c.name}</span>
        <span class="ct-craft-ask">ask ${fmtISK(c.ask)}</span>
        <span class="ct-craft-trend ${t.cls}">${t.label}</span>
        <span class="ct-craft-margin pos">+${fmtISK(c.profit)} · ${(c.margin*100).toFixed(1)}%</span>
        <span class="ct-craft-cost">${costStr}</span>
        <button class="ct-craft-go" data-pid="${c.type_id}" data-bp="${c.bpId}" title="Open in Industry tab">→ Industry</button>
      </div>`;
    }).join("")+"</div>";
  el.classList.remove("hidden");
  el.querySelectorAll(".ct-craft-go").forEach(btn=>{
    btn.onclick=(e)=>{
      e.stopPropagation();
      const pid=parseInt(btn.dataset.pid);
      switchTab("ind");
      setTimeout(()=>{ if(typeof indFocusProduct==="function") indFocusProduct(pid); },150);
    };
  });
}

// First entry into the tab: load once; afterwards the user drives it via
// Load / Rescan (the background loop keeps the server-side store fresh).
function contractsOnEnterTab(){
  if(!CT.loaded && !CT.loading && !CT.rescanning) loadContractMarket();
  else { renderContractStatus(); renderCraftStrip(); }
}

// ── Wiring ─────────────────────────────────────────────────────────────────
(function initContractTab(){
  // Restore prefs (server-side dotted keys, like the arb tab).
  const region=getPref('ct.region','10000042');
  const windowDays=getPref('ct.window','30');
  $("#contract-region").value=region;
  $("#contract-window").value=windowDays;
  $("#contract-go").onclick=()=>loadContractMarket();
  $("#contract-refresh").onclick=()=>rescanContractMarket();
  const saveCtPrefs=()=>{
    setPref('ct.region', $("#contract-region").value);
    setPref('ct.window', $("#contract-window").value);
  };
  $("#contract-region").addEventListener("change",()=>{ saveCtPrefs(); if(CT.loaded) loadContractMarket(); });
  $("#contract-window").addEventListener("change",()=>{ saveCtPrefs(); if(CT.loaded) loadContractMarket(); });
})();