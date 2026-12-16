// Combat tab: where to rat near Jita, against which pirates, with which of
// your fitted ships and what to load, and what ratting has actually paid you.
//
// The server maps each region to its pirate faction (Dotlan's region list),
// rates danger like Mining → Locations, counts NPC kills per system (ESI,
// hourly: where people rat), scores your fitted ships against each faction's
// damage and weaknesses (hull + module resists from the game's dogma, no
// skills), and works out ISK/hour from your wallet's bounty ticks. Nothing
// public gives bounty totals per site, so there's no guessed ISK/hour.

let CMB = { data:null, loading:false, seq:0, err:null, updated:null, faction:"", jumps:5,
            spaces:["high","low"], danger:[], sort:"safe", timer:null };
const _CMB_SAVED=["faction","jumps","spaces","danger","sort"];
const _CMB_LEVELS=["afk","low","alert","danger","extreme"];
const _CMB_GRADE={good:"Good", ok:"OK", weak:"Weak"};
const _CMB_DMG_SHORT={em:"EM", therm:"Therm", kin:"Kin", exp:"Exp"};

function cmbApplyStored(v){
  if(!v || typeof v!=="object") return;
  if(typeof v.faction==="string") CMB.faction=v.faction;
  if(Number.isInteger(v.jumps) && v.jumps>=1 && v.jumps<=15) CMB.jumps=v.jumps;
  if(Array.isArray(v.spaces) && v.spaces.length) CMB.spaces=v.spaces.filter(s=>["high","low","null"].includes(s));
  if(Array.isArray(v.danger)) CMB.danger=v.danger.filter(k=>_CMB_LEVELS.includes(k));
  if(["safe","near","busy"].includes(v.sort)) CMB.sort=v.sort;
}
function _cmbSave(){
  if(typeof setPref!=="function") return;
  const v={}; _CMB_SAVED.forEach(k=>v[k]=CMB[k]);
  setPref("combat_view", v);
}

function cmbOnEnterTab(){
  if(!AUTH.loggedIn){ renderCombat(); return; }
  if(!CMB.data) cmbLoad(); else { renderCombat(); cmbLoad(true); }
}

async function cmbLoad(quiet){
  if(quiet && CMB.loading) return;
  const seq=++CMB.seq;
  clearTimeout(CMB.timer);
  CMB.loading=true; CMB.err=null;
  if(!quiet) renderCombat();
  const qs=new URLSearchParams({jumps:String(CMB.jumps), space:CMB.spaces.join(",")});
  let data=null, err=null;
  try{
    const r=await fetch("/api/combat/sites?"+qs.toString());
    if(!r.ok) throw new Error("HTTP "+r.status);
    data=await r.json();
    if(data && data.error){ err=data.error; data=null; }
  }catch(e){ err="Couldn't reach the server."; }
  if(seq!==CMB.seq) return;
  CMB.loading=false;
  if(data){ CMB.data=data; CMB.updated=Date.now(); }
  else CMB.err=err||"The server returned no data.";
  if(ACTIVE_TAB==="combat") renderCombat();
  if(data && data.zkill && data.zkill.pending>0)
    CMB.timer=setTimeout(()=>{ if(ACTIVE_TAB==="combat") cmbLoad(true); }, 8000);
}

// ── small pieces ─────────────────────────────────────────────────────────────
function _cmbDmg(t){ const n=((CMB.data||{}).damage_names||{})[t]||t; return `<span class="cmb-dmg cmb-dmg-${t}">${authEsc(n)}</span>`; }
function _cmbFaction(k){ return ((CMB.data||{}).factions||{})[k]||{name:k, deals:{}, weak:[]}; }
function _cmbGrade(g, tip){ return `<span class="cmb-grade cmb-grade-${g}"${tip?` data-tip="${authEsc(tip)}"`:""}>${_CMB_GRADE[g]||g}</span>`; }
function _cmbDeals(f){
  return Object.entries(f.deals||{}).sort((a,b)=>b[1]-a[1]).map(([t,p])=>`${_cmbDmg(t)} ${p}%`).join(" ")+(f.varies?` <span class="lg-dimval">(varies)</span>`:"");
}
function _cmbWeak(f){ return (f.weak||[]).map(_cmbDmg).join(" › "); }
function _cmbLvl(r){ const i=_CMB_LEVELS.indexOf((r.danger||{}).level); return i<0?9:i; }
function _cmbShipLabel(s){ return s.name?`${s.name} (${s.hull})`:s.hull; }
function _cmbPct(v){ return v==null?"—":`${Math.round(v*100)}%`; }
function _cmbIskH(e){ return e&&e.isk_h!=null?fmtISK(e.isk_h):"—"; }
function _cmbHours(h){ return h<1?`${Math.round(h*60)} min`:`${h.toFixed(1)} h`; }
function _cmbSec(v){ return typeof _msiteSec==="function"?_msiteSec(v):String(v); }
function _cmbDanger(d){ return d&&typeof _msiteDanger==="function"?_msiteDanger(d):"—"; }
function _cmbDest(r, big){ return typeof _msiteDestBtn==="function"?_msiteDestBtn(r, big):""; }
function _cmbTier(r){
  const t=((CMB.data||{}).tiers||{})[r.space]||{};
  return `<span data-tip="${authEsc(`${t.label||""}, e.g. ${(r.sites||[]).join(", ")}. Which ones a system has isn't published: open the Probe Scanner's anomalies in game.`)}">${authEsc(t.label||"")}</span>`;
}
function _cmbNpc(r){
  if(r.npc_24h==null) return `<span class="lg-dimval" data-tip="No NPC kills recorded here yet (counted hourly from ESI)">—</span>`;
  return `<span data-tip="NPCs killed here in the last 24h (ESI): people rat here, so sites keep spawning and paying">${fmtNum(r.npc_24h)}</span>`;
}

// Ships ranked against one faction, best first.
function _cmbShipsVs(k){
  return ((CMB.data||{}).fleet||[]).filter(s=>s.vs&&s.vs[k]).slice()
    .sort((a,b)=>b.vs[k].score-a.vs[k].score || (a.name||a.hull).localeCompare(b.name||b.hull));
}
// The systems shown (danger filter applied).
function _cmbShown(){
  const d=CMB.data||{}, all=d.rows||[];
  const sel=CMB.danger.filter(k=>(d.levels||[]).some(l=>l.key===k));
  return sel.length?all.filter(r=>sel.includes((r.danger||{}).level)):all;
}
// Where to go for a faction: the safest band, then where most is being
// ratted (sites are up and worth it), then the nearest.
function _cmbPlaceKey(r){ return [_cmbLvl(r), -(r.npc_24h||0), r.jumps]; }
function _cmbCmp(a,b){ for(let i=0;i<a.length;i++){ if(a[i]!==b[i]) return a[i]<b[i]?-1:1; } return 0; }
function _cmbSortRows(rows){
  const key={safe:_cmbPlaceKey, near:r=>[r.jumps, _cmbLvl(r)], busy:r=>[-(r.npc_24h||0), _cmbLvl(r), r.jumps]}[CMB.sort]||_cmbPlaceKey;
  return rows.slice().sort((a,b)=>_cmbCmp(key(a), key(b)) || a.name.localeCompare(b.name));
}

// One option per faction in range: its best place, your best ship for it and
// what it has paid you. Ranked by measured ISK/hour, then how well your best
// ship suits it, then the place's danger.
function _cmbOptions(rows){
  const d=CMB.data||{}, by={};
  rows.forEach(r=>{ (by[r.faction]=by[r.faction]||[]).push(r); });
  const paid=((d.bounties||{}).factions)||{};
  return Object.entries(by).map(([k, rs])=>{
    const best=rs.slice().sort((a,b)=>_cmbCmp(_cmbPlaceKey(a), _cmbPlaceKey(b)))[0];
    const ships=_cmbShipsVs(k);
    return {k, f:_cmbFaction(k), rows:rs, best, ship:ships[0]||null, paid:paid[k]||null,
            npc:rs.reduce((a,r)=>a+(r.npc_24h||0),0)};
  }).sort((a,b)=>((b.paid&&b.paid.isk_h)||-1)-((a.paid&&a.paid.isk_h)||-1) ||
    ((b.ship?b.ship.vs[b.k].score:-1)-(a.ship?a.ship.vs[a.k].score:-1)) ||
    _cmbLvl(a.best)-_cmbLvl(b.best) || b.npc-a.npc);
}

// ── render ───────────────────────────────────────────────────────────────────
function _cmbControls(d){
  const fs=Object.entries((d&&d.factions)||{});
  const opts=fs.map(([k,f])=>`<option value="${k}" ${k===CMB.faction?"selected":""}>${authEsc(f.name)}</option>`).join("");
  const jumps=Array.from({length:15},(_,i)=>i+1).map(n=>`<option value="${n}" ${n===CMB.jumps?"selected":""}>${n}</option>`).join("");
  const sp=[["high","High-sec"],["low","Low-sec"],["null","Null-sec"]].map(([k,l])=>
    `<button class="stats-seg-btn cmb-space ${CMB.spaces.includes(k)?"active":""}" data-s="${k}">${l}</button>`).join("");
  const back=CMB.faction?`<button class="secondary" id="cmb-back" data-tip="Back to every pirate in range">← All pirates</button>`:"";
  return `<div class="msite-ctrls">${back}
      <label>Pirates <select id="cmb-faction"><option value="">Anyone: rank my options</option>${opts}</select></label>
      <label>Within <select id="cmb-jumps">${jumps}</select> jumps of Jita</label>
      <div class="stats-seg msite-spaces">${sp}</div>
    </div>`;
}

function _cmbStatus(d){
  const bits=[];
  const b=d.bounties||{};
  bits.push(b.ticks?`${fmtNum(b.ticks)} bounty payout${b.ticks===1?"":"s"} in your wallet over the last 90 days`
    :"No bounty payouts in your wallets yet: ISK/hour appears once you've ratted (EVE keeps 30 days of wallet history)");
  if(!d.fleet_known) bits.push(`<span class="msite-warn">Your ships can't be read: log in again with the assets permission</span>`);
  const z=d.zkill||{};
  if(z.pending) bits.push(`<span class="msite-loading" role="status">Loading kills: ${z.regions-z.pending} of ${z.regions} regions ready; danger may change.</span>`);
  bits.push(d.stats_hours>=24?"kills and NPC kills: last 24h":`kills and NPC kills: ${d.stats_hours||0}h sampled so far`);
  return `<div class="lg-dimval msite-status">${bits.join(" · ")}</div>`;
}

function _cmbLoadNote(){
  if(CMB.loading) return `<div class="mine-update-note" role="status"><span class="mine-update-dot" aria-hidden="true"></span><span>${CMB.data?"Updating…":"Finding pirates, reading your ships and wallet… The first load can take a while."}</span></div>`;
  if(CMB.err) return `<div class="mine-banner warn" role="alert">Couldn't ${CMB.data?"refresh":"load"}: ${authEsc(CMB.err)}. Use Refresh to try again.</div>`;
  if(CMB.updated) return `<div class="mine-update-note"><span class="mine-update-dot" aria-hidden="true"></span><span>Last updated <b>${authEsc(new Date(CMB.updated).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"}))}</b><span class="mine-update-context"> · EVE caches assets and wallets up to an hour.</span></span></div>`;
  return "";
}

function _cmbLegend(d){
  const all=d.rows||[], sel=CMB.danger.filter(k=>(d.levels||[]).some(l=>l.key===k));
  const count={}; all.forEach(r=>{ const k=(r.danger||{}).level; count[k]=(count[k]||0)+1; });
  return `<div class="msite-legend"><span class="lg-dimval">Danger</span>${(d.levels||[]).map(l=>{
      const on=sel.includes(l.key);
      return `<button class="msite-dg msite-dg-${l.key} cmb-dgf ${sel.length?(on?"on":"off"):""}" data-lv="${l.key}"
        data-tip="${on?"Hide":"Show only"} ${authEsc(l.label)} systems">${authEsc(l.label)} <b>${count[l.key]||0}</b></button>`;}).join("")}
      ${sel.length?`<button class="secondary cmb-dg-all">Show all</button>`:""}</div>`;
}

// A ship's fit against one faction, as two graded chips with the why.
function _cmbFitCells(s, k){
  const v=s.vs[k], dm=v.damage, tk=v.tank;
  const dmg=`${_cmbGrade(dm.grade, dm.note)} <span class="lg-dimval">${dm.type?_cmbDmg(dm.type):"—"}</span>`;
  const res=s.resists&&s.resists[tk.layer];
  const resTip=res?`${tk.layer==="shield"?"Shield":"Armor"} resists as fitted, before skills: EM ${_cmbPct(res.em)}, Thermal ${_cmbPct(res.therm)}, Kinetic ${_cmbPct(res.kin)}, Explosive ${_cmbPct(res.exp)}`:"";
  const tank=`${_cmbGrade(tk.grade, (tk.fitted?"":"No tank modules fitted: hull resists only. ")+resTip)} <span class="lg-dimval">${tk.fitted?(tk.layer==="shield"?"shield":"armor"):"no tank"} ${_cmbPct(tk.resist)}</span>`;
  return {dmg, tank, advice:dm.advice||[], ehp:tk.ehp};
}

function _cmbOptionsHtml(opts){
  const d=CMB.data;
  const body=opts.map((o,i)=>{
    const r=o.best, s=o.ship;
    const fit=s?_cmbFitCells(s, o.k):null;
    return `<tr class="cmb-pick" data-f="${o.k}" data-tip="Your ships against ${authEsc(o.f.name)} and every system with them">
      <td class="num">${i+1}</td>
      <td class="lg-item"><b>${authEsc(o.f.name)}</b><div class="lg-dimval mine-sub">shoot ${_cmbWeak(o.f)} · they deal ${_cmbDeals(o.f)}</div></td>
      <td class="lg-item"><b>${authEsc(r.name)}</b> ${_cmbSec(r.sec)} ${_cmbDest(r)}<div class="lg-dimval mine-sub">${authEsc(r.region)} · ${r.jumps===0?"in Jita":`${r.jumps} jump${r.jumps===1?"":"s"}`} · ${_cmbTier(r)}${o.rows.length>1?` · +${o.rows.length-1} more`:""}</div></td>
      <td class="num">${_cmbNpc(r)}</td>
      <td class="lg-item">${s?`${authEsc(_cmbShipLabel(s))}<div class="mine-sub">${fit.dmg} ${fit.tank}</div>`:`<span class="msite-warn">${d.fleet_known?"No combat ship fitted":"—"}</span>`}</td>
      <td class="num">${o.paid?`<b>${_cmbIskH(o.paid)}</b><div class="lg-dimval mine-sub">${_cmbHours(o.paid.hours)} ratted</div>`:"—"}</td>
      <td>${_cmbDanger(r.danger)}</td>
    </tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Pirates in range</span>
      <span class="stats-card-note">one row per pirate faction, at its safest busy system within ${d.jumps} jump${d.jumps===1?"":"s"} of ${authEsc(d.origin.name)}. Click one for your ships against it and every system.</span></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-otable">
      <thead><tr><th class="num">#</th><th class="lg-item">Pirates</th><th class="lg-item">Best place</th>
        <th class="num" data-tip="NPCs killed there in the last 24h (ESI)">NPC kills</th>
        <th class="lg-item" data-tip="Your fitted ship that suits them best: damage you can deal to their weakness, and your tank against what they deal">Your best ship</th>
        <th class="num" data-tip="What ratting their systems has paid you per hour: your wallet's bounty payouts">Your ISK/h</th><th>Danger</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

function _cmbHeroHtml(o, detail){
  const d=CMB.data, r=o.best, s=o.ship, f=o.f;
  const fact=(label, value, sub, tip)=>`<div class="msite-fact"${tip?` data-tip="${authEsc(tip)}"`:""}>
      <div class="msite-fact-l">${label}</div><div class="msite-fact-v">${value}</div>${sub?`<div class="msite-fact-s">${sub}</div>`:""}</div>`;
  const fit=s?_cmbFitCells(s, o.k):null;
  const here=((d.bounties||{}).systems||{})[String(r.system_id)];
  return `<section class="stats-card msite-hero">
    <div class="msite-hero-kicker">${detail?"Best place for them":"Top pick"}</div>
    <div class="msite-hero-title">Rat <b>${authEsc(f.name)}</b> in <b>${authEsc(r.name)}</b>${s?` with <b>${authEsc(_cmbShipLabel(s))}</b>`:""}</div>
    <div class="msite-hero-sub">${_cmbSec(r.sec)} ${authEsc(r.region)} · ${r.jumps===0?"in Jita":`${r.jumps} jump${r.jumps===1?"":"s"} from Jita`} · ${_cmbTier(r)}${s?` · your ship is in ${authEsc(s.place)}`:""}</div>
    ${!s&&d.fleet_known?`<div class="msite-warn msite-hero-note">None of your ships has weapons or combat drones fitted.</div>`:""}
    ${fit&&fit.advice.length?`<div class="msite-hero-sub">Load: ${fit.advice.map(authEsc).join("; ")}</div>`:""}
    <div class="msite-facts">
      ${fact("Shoot them with", _cmbWeak(f), "their weakness, best first", "From EVE University's NPC damage table")}
      ${fact("They deal", _cmbDeals(f), `tank ${Object.keys(f.deals||{}).sort((a,b)=>f.deals[b]-f.deals[a]).slice(0,2).map(t=>(d.damage_names||{})[t]).join(" and ")}`, f.ewar?`Their electronic warfare: ${f.ewar}`:"")}
      ${fact("Your ship", s?`${fit.dmg} ${fit.tank}`:"—", s&&fit.ehp?`${fmtNum(Math.round(fit.ehp))} EHP vs them, before skills`:"no combat ship", "Damage: can it deal their weakness. Tank: average resistance of its tank layer against their damage (Good from 60%, OK from 40%)")}
      ${fact("Your ISK / hour", here?_cmbIskH(here):o.paid?_cmbIskH(o.paid):"—", here?`here, over ${_cmbHours(here.hours)}`:o.paid?`against them, over ${_cmbHours(o.paid.hours)}`:"no bounties against them yet", "From your wallet's bounty payouts (paid every 20 minutes). ESS payouts aren't counted")}
      ${fact("NPC kills", r.npc_24h!=null?fmtNum(r.npc_24h):"—", "here in the last 24h", "Where people rat, sites keep respawning")}
      ${fact("Danger", _cmbDanger(r.danger), authEsc(((r.danger||{}).reasons||[]).slice(0,1).join("")), ((r.danger||{}).reasons||[]).join("; "))}
    </div>
    <div class="msite-acts">${_cmbDest(r, true)}${detail?"":`<button class="msite-act cmb-pick" data-f="${o.k}">All ${o.rows.length} system${o.rows.length===1?"":"s"} and your ships →</button>`}</div>
  </section>`;
}

function _cmbShipsHtml(k){
  const d=CMB.data, f=_cmbFaction(k), ships=_cmbShipsVs(k);
  if(!ships.length) return `<section class="stats-card"><div class="sum-empty-note">${d.fleet_known?"None of your ships has weapons or combat drones fitted.":"Your ships can't be read yet."}</div></section>`;
  const body=ships.map((s,i)=>{
    const fit=_cmbFitCells(s, k);
    return `<tr>
      <td class="num">${i+1}</td>
      <td class="lg-item"><b>${authEsc(_cmbShipLabel(s))}</b><div class="lg-dimval mine-sub">${authEsc(s.character_name||"")} · ${s.flying?"flying it in ":""}${authEsc(s.place)}</div></td>
      <td class="lg-item">${fit.dmg}<div class="lg-dimval mine-sub">${authEsc(s.vs[k].damage.note)}</div>${fit.advice.length?`<div class="mine-sub">${fit.advice.map(authEsc).join("<br>")}</div>`:""}</td>
      <td class="lg-item">${fit.tank}<div class="lg-dimval mine-sub">${fit.ehp?`${fmtNum(Math.round(fit.ehp))} EHP vs them`:""}</div></td>
      <td class="lg-item lg-dimval">${(s.weapons||[]).map(w=>`${w.count}× ${authEsc(w.name)}`).concat((s.drones||[]).map(x=>`${x.count}× ${authEsc(x.name)}`)).join("<br>")}</td>
    </tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Your ships against ${authEsc(f.name)}</span>
      <span class="stats-card-note">best first. Damage: can it deal ${_cmbWeak(f)}. Tank: its fitted layer's resists against their ${_cmbDeals(f)}, before skills, hardeners on.</span></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-ships">
      <thead><tr><th class="num">#</th><th class="lg-item">Ship</th><th class="lg-item">Damage · what to load</th><th class="lg-item">Tank</th><th class="lg-item">Weapons</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

function _cmbSystemsHtml(rows){
  const d=CMB.data, paid=((d.bounties||{}).systems)||{};
  const seg=[["safe","Safest"],["near","Closest"],["busy","Most ratted"]].map(([k,l])=>
    `<button class="stats-seg-btn cmb-sort ${CMB.sort===k?"active":""}" data-sort="${k}">${l}</button>`).join("");
  const body=_cmbSortRows(rows).map(r=>{
    const e=paid[String(r.system_id)];
    return `<tr><td class="lg-item"><b>${authEsc(r.name)}</b> ${_cmbDest(r)}<div class="lg-dimval mine-sub">${authEsc(r.region)}</div></td>
      <td class="num">${_cmbSec(r.sec)}</td><td class="num">${r.jumps}</td>
      <td class="lg-item">${_cmbTier(r)}</td><td class="num">${_cmbNpc(r)}</td>
      <td class="num">${e?`${_cmbIskH(e)}<div class="lg-dimval mine-sub">${_cmbHours(e.hours)}</div>`:"—"}</td>
      <td>${_cmbDanger(r.danger)}</td></tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">${rows.length} system${rows.length===1?"":"s"} within ${d.jumps} jump${d.jumps===1?"":"s"}</span>
      <div class="stats-seg">${seg}</div></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-systems">
      <thead><tr><th class="lg-item">System</th><th class="num">Sec</th><th class="num">Jumps</th><th class="lg-item">Sites</th>
        <th class="num" data-tip="NPCs killed in the last 24h (ESI)">NPC kills</th><th class="num" data-tip="Your bounty income here">Your ISK/h</th><th>Danger</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

function _cmbPaidHtml(){
  const d=CMB.data, b=d.bounties||{};
  const rows=Object.entries(b.systems||{}).map(([sid,e])=>({sid, ...e})).sort((a,b)=>b.isk-a.isk);
  if(!rows.length) return "";
  const body=rows.map(e=>`<tr><td class="lg-item"><b>${authEsc(e.name||e.sid)}</b><div class="lg-dimval mine-sub">${authEsc(_cmbFaction(e.faction).name||"")}</div></td>
      <td class="num">${fmtISK(e.isk)}</td><td class="num">${_cmbHours(e.hours)}</td><td class="num"><b>${_cmbIskH(e)}</b></td>
      <td class="num lg-dimval">${new Date(e.last*1000).toLocaleDateString()}</td></tr>`).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">What ratting paid you</span>
      <span class="stats-card-note">bounty payouts per system from your wallets (last 90 days). Time counts from 20 minutes before a session's first payout to its last.${b.ess?` ESS payouts on top: ${fmtISK(b.ess)}.`:""}</span></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-paid">
      <thead><tr><th class="lg-item">System</th><th class="num">Bounties</th><th class="num">Time</th><th class="num">ISK/h</th><th class="num">Last</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

function renderCombat(){
  const body=$("#combat-body"); if(!body) return;
  const head=`<div class="stats-head">
      <div class="stats-head-title">Where to rat
        <span class="stats-head-sub">which pirates near Jita, where, with which of your ships and what to load</span></div>
      <button id="cmb-refresh" class="secondary mine-refresh" ${CMB.loading?"disabled":""}
        data-tip="Check systems, ships, wallets and danger again. EVE's cache times still apply."><span class="mine-refresh-icon" aria-hidden="true">&#8635;</span> ${CMB.loading?"Refreshing…":"Refresh"}</button>
    </div>`;
  if(!AUTH.loggedIn){
    body.innerHTML=head+`<div class="sum-empty-note">Log in with EVE to see which of your ships suits which pirates, and what ratting pays you.</div>`;
    return;
  }
  const d=CMB.data;
  if(!d){ body.innerHTML=head+_cmbControls(null)+_cmbLoadNote(); return; }
  const top=head+_cmbControls(d)+_cmbLoadNote()+_cmbStatus(d)+_cmbLegend(d);
  const note=`<div class="lg-dimval msite-note">Pirates per region from Dotlan's region list; damage and weaknesses from EVE University's NPC damage table.
      Combat anomalies get tougher (and pay more) from high-sec to low-sec to null; which ones a system has right now isn't published, so check the Probe Scanner in game.
      Ship scores use the hull and modules as fitted (EVE's own numbers), hardeners on, no skills.</div>`;
  const shown=_cmbShown();
  const opts=_cmbOptions(shown);
  if(!CMB.faction){
    body.innerHTML=top+(opts.length?_cmbHeroHtml(opts[0], false)+_cmbOptionsHtml(opts)
      :`<div class="sum-empty-note">No pirate systems within ${d.jumps} jumps match. Try more jumps, another security band or more danger levels.</div>`)+_cmbPaidHtml()+note;
    return;
  }
  const o=opts.find(x=>x.k===CMB.faction);
  const f=_cmbFaction(CMB.faction);
  body.innerHTML=top+(o?_cmbHeroHtml(o, true):`<div class="sum-empty-note">No ${authEsc(f.name)} systems within ${d.jumps} jumps match. They're in ${(f.regions||[]).map(authEsc).join(", ")}.</div>`)
    +_cmbShipsHtml(CMB.faction)+(o?_cmbSystemsHtml(o.rows):"")+note;
}

(function wireCombat(){
  const body=$("#combat-body"); if(!body) return;
  body.addEventListener("change", e=>{
    const id=e.target.id;
    if(id==="cmb-faction"){ CMB.faction=e.target.value; _cmbSave(); renderCombat(); }
    else if(id==="cmb-jumps"){ CMB.jumps=parseInt(e.target.value,10)||5; _cmbSave(); cmbLoad(); }
  });
  body.addEventListener("click", e=>{
    const at=sel=>e.target.closest&&e.target.closest(sel);
    if(at("#cmb-refresh")){ cmbLoad(); return; }
    const dest=at(".msite-dest");
    if(dest){ e.preventDefault(); e.stopPropagation(); if(typeof msiteSetDest==="function") msiteSetDest(dest, e.shiftKey); return; }
    const lv=at(".cmb-dgf");
    if(lv){ const k=lv.dataset.lv; CMB.danger=CMB.danger.includes(k)?CMB.danger.filter(x=>x!==k):CMB.danger.concat([k]); _cmbSave(); renderCombat(); return; }
    if(at(".cmb-dg-all")){ CMB.danger=[]; _cmbSave(); renderCombat(); return; }
    const so=at(".cmb-sort");
    if(so){ CMB.sort=so.dataset.sort; _cmbSave(); renderCombat(); return; }
    if(at("#cmb-back")){ CMB.faction=""; _cmbSave(); renderCombat(); return; }
    const pick=at(".cmb-pick");
    if(pick){ CMB.faction=pick.dataset.f; _cmbSave(); renderCombat(); const t=$("#combat-body"); if(t&&t.scrollIntoView) t.scrollIntoView({block:"start", behavior:"smooth"}); return; }
    const sp=at(".cmb-space");
    if(sp){
      const s=sp.dataset.s, on=CMB.spaces.includes(s);
      if(on && CMB.spaces.length===1) return;
      CMB.spaces=on?CMB.spaces.filter(x=>x!==s):CMB.spaces.concat([s]);
      _cmbSave(); cmbLoad();
    }
  });
})();
