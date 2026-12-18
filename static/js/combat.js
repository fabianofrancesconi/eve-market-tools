// Combat tab: the most lucrative place near Jita to kill pirates, the site to
// run there, which of your ships to bring and how to refit it.
//
// The server maps each region to its pirate faction (Dotlan), lists each
// security band's combat anomalies with their bounty (EVE University, one page
// per site), rates danger like Mining → Locations and counts NPC kills per
// system (ESI, hourly). Your fitted ships are scored against each faction
// (hull + module resists from the game's dogma, no skills) and classed by hull
// (frigate … battleship), which caps the sites they can run. A place's ISK/hour
// is the best site your best ship can run there, or what your wallet's bounty
// ticks measured, once you've ratted it for an hour.

let CMB = { data:null, loading:false, seq:0, err:null, updated:null, faction:"", jumps:5,
            spaces:["high","low","null"], danger:[], sort:"pay", timer:null, efts:[] };
const _CMB_SAVED=["faction","jumps","spaces","danger","sort"];
const _CMB_LEVELS=["afk","low","alert","danger","extreme"];
const _CMB_GRADE={good:"Good", ok:"OK", weak:"Weak"};
const _CMB_SORTS=["pay","near","busy","safe"];
const _CMB_TOP=20;

function cmbApplyStored(v){
  if(!v || typeof v!=="object") return;
  if(typeof v.faction==="string") CMB.faction=v.faction;
  if(Number.isInteger(v.jumps) && v.jumps>=1 && v.jumps<=15) CMB.jumps=v.jumps;
  if(Array.isArray(v.spaces) && v.spaces.length) CMB.spaces=v.spaces.filter(s=>["high","low","null"].includes(s));
  if(Array.isArray(v.danger)) CMB.danger=v.danger.filter(k=>_CMB_LEVELS.includes(k));
  if(_CMB_SORTS.includes(v.sort)) CMB.sort=v.sort;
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
function _cmbIsk(v){ return v==null?"—":fmtISK(v); }
function _cmbSite(site){
  if(!site) return "—";
  return `<span data-tip="${authEsc(`About ${fmtISK(site.bounty)} in bounties per site (EVE University), ~${site.mins} min each with the warp to the next (our estimate). Which anomalies a system has right now isn't published: open the Probe Scanner in game.`)}">${authEsc(site.name)}</span>`;
}
function _cmbNpc(r){
  if(r.npc_24h==null) return `<span class="lg-dimval" data-tip="No NPC kills recorded here yet (counted hourly from ESI)">—</span>`;
  return `<span data-tip="NPCs killed here in the last 24h (ESI). Missions, events and belt rats count too, so it doesn't prove there are combat anomalies">${fmtNum(r.npc_24h)}</span>`;
}


// ── the plan for a place ─────────────────────────────────────────────────────
// The best-paying site a ship of class `cls` can run, from a site list.
function _cmbSiteFor(list, cls){ return (list||[]).filter(x=>x.bounty && x.needs<=cls).sort((a,b)=>b.isk_h-a.isk_h)[0]||null; }
// Your latest probe scan of a system, with its age and whether it still counts.
function _cmbScan(r){
  const d=CMB.data||{}, e=(d.scans||{})[String(r.system_id)];
  if(!e) return null;
  const age=Math.max(0, Date.now()/1000-e.at);
  return {...e, age, fresh:age<(d.scan_fresh||259200)};
}
function _cmbAgo(secs){
  if(secs<90) return "just now";
  if(secs<5400) return `${Math.round(secs/60)} min ago`;
  if(secs<129600) return `${Math.round(secs/3600)} h ago`;
  return `${Math.round(secs/86400)} days ago`;
}
function _cmbHasFleet(){ const d=CMB.data||{}; return !!(d.fleet_known && (d.fleet||[]).length); }
// What a place pays you: the best site your best ship for these pirates can
// run there (scaled down if it can't hit their weakness), or what you measured.
function _cmbPlan(r){
  const d=CMB.data||{};
  const scan=_cmbScan(r), state=scan&&scan.fresh?scan.verdict:null;   // "sites" | "none" | null
  const list=state==="sites"?scan.sites:r.sites;
  let best=null;
  (d.fleet||[]).forEach(s=>{
    const v=s.vs&&s.vs[r.faction]; if(!v) return;
    const site=_cmbSiteFor(list, v.class||3); if(!site) return;
    const isk=site.isk_h*(v.factor||1);
    if(!best || isk>best.isk || (isk===best.isk && v.score>best.ship.vs[r.faction].score)) best={ship:s, site, isk};
  });
  const top=_cmbSiteFor(list, 5);
  const paid=((d.bounties||{}).systems||{})[String(r.system_id)];
  const measured=paid&&paid.hours>=1?paid.isk_h:null;
  const est=best?best.isk:(_cmbHasFleet()?null:(top?top.isk_h:null));
  const value=state==="none"?0:(measured!=null?measured:(est||0));
  return {r, k:r.faction, f:_cmbFaction(r.faction), ship:best?best.ship:null, site:best?best.site:top, top,
          est:state==="none"?null:est, measured, paid, value, scan, state};
}
function _cmbCmp(a,b){ for(let i=0;i<a.length;i++){ if(a[i]!==b[i]) return a[i]<b[i]?-1:1; } return 0; }
// Systems you found empty go last whatever the sort; ones where you saw
// sites win ties.
function _cmbKey(p){
  const r=p.r, none=p.state==="none"?1:0, seen=p.state==="sites"?0:1;
  return {pay:[none, -p.value, seen, -(r.npc_24h||0), _cmbLvl(r), r.jumps],
          near:[none, r.jumps, seen, -p.value, _cmbLvl(r)],
          busy:[none, -(r.npc_24h||0), seen, -p.value, r.jumps],
          safe:[none, _cmbLvl(r), seen, -p.value, r.jumps]}[CMB.sort] || [none, -p.value, seen, -(r.npc_24h||0), _cmbLvl(r), r.jumps];
}
function _cmbPlans(rows, sort){
  const keep=CMB.sort; if(sort) CMB.sort=sort;
  const out=rows.map(_cmbPlan).sort((a,b)=>_cmbCmp(_cmbKey(a), _cmbKey(b)) || a.r.name.localeCompare(b.r.name));
  CMB.sort=keep; return out;
}
// The systems shown (danger filter applied).
function _cmbShown(){
  const d=CMB.data||{}, all=d.rows||[];
  const sel=CMB.danger.filter(k=>(d.levels||[]).some(l=>l.key===k));
  return sel.length?all.filter(r=>sel.includes((r.danger||{}).level)):all;
}
// Ships ranked against one faction, best first.
function _cmbShipsVs(k){
  return ((CMB.data||{}).fleet||[]).filter(s=>s.vs&&s.vs[k]).slice()
    .sort((a,b)=>(b.vs[k].class||0)-(a.vs[k].class||0) || b.vs[k].score-a.vs[k].score || (a.name||a.hull).localeCompare(b.name||b.hull));
}
function _cmbEarn(p){
  if(p.measured!=null) return `<b>${fmtISK(p.measured)}</b><div class="lg-dimval mine-sub" data-tip="Measured: your wallet's bounty payouts here${p.paid.loot?`, plus ${fmtISK(p.paid.loot)} of loot`:""}">yours, ${_cmbHours(p.paid.hours)}</div>`;
  if(p.est==null) return `<span class="lg-dimval">—</span>`;
  return `<b data-tip="Estimate: the site's bounty over its clear time${p.ship&&p.ship.vs[p.k].factor<1?", less because your ship can't hit their main weakness":""}. Loot and salvage on top.">~${fmtISK(p.est)}</b>`;
}

// ── render ───────────────────────────────────────────────────────────────────
function _cmbControls(d){
  const fs=Object.entries((d&&d.factions)||{});
  const opts=fs.map(([k,f])=>`<option value="${k}" ${k===CMB.faction?"selected":""}>${authEsc(f.name)}</option>`).join("");
  const jumps=Array.from({length:15},(_,i)=>i+1).map(n=>`<option value="${n}" ${n===CMB.jumps?"selected":""}>${n}</option>`).join("");
  const sp=[["high","High-sec"],["low","Low-sec"],["null","Null-sec"]].map(([k,l])=>
    `<button class="stats-seg-btn cmb-space ${CMB.spaces.includes(k)?"active":""}" data-s="${k}">${l}</button>`).join("");
  const back=CMB.faction?`<button class="secondary" id="cmb-back" data-tip="Back to every place in range">← All places</button>`:"";
  return `<div class="msite-ctrls">${back}
      <label>Pirates <select id="cmb-faction"><option value="">Any: the best-paying place</option>${opts}</select></label>
      <label>Within <select id="cmb-jumps">${jumps}</select> jumps of Jita</label>
      <div class="stats-seg msite-spaces">${sp}</div>
    </div>`;
}

function _cmbStatus(d){
  const bits=[];
  const b=d.bounties||{};
  bits.push(b.ticks?`${fmtNum(b.ticks)} bounty payout${b.ticks===1?"":"s"} in your wallets over the last 90 days${b.loot?`, ${fmtISK(b.loot)} of loot`:""}`
    :"No bounty payouts in your wallets yet: estimates until you've ratted (EVE keeps 30 days of wallet history)");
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
      return `<button class="msite-dg msite-dg-${l.key} msite-dgf cmb-dgf ${sel.length?(on?"on":"off"):""}" data-lv="${l.key}"
        data-tip="${on?"Hide":"Show only"} ${authEsc(l.label)} systems">${authEsc(l.label)} <b>${count[l.key]||0}</b></button>`;}).join("")}
      ${sel.length?`<button class="secondary msite-dg-all cmb-dg-all">Show all</button>`:""}</div>`;
}

// A ship's grades against one faction, as two chips with the why.
function _cmbFitCells(s, k){
  const v=s.vs[k], dm=v.damage, tk=v.tank;
  const dmg=`${_cmbGrade(dm.grade, dm.note)} <span class="lg-dimval">${dm.type?_cmbDmg(dm.type):"—"}</span>`;
  const res=s.resists&&s.resists[tk.layer];
  const resTip=res?`${tk.layer==="shield"?"Shield":"Armor"} resists as fitted, before skills: EM ${_cmbPct(res.em)}, Thermal ${_cmbPct(res.therm)}, Kinetic ${_cmbPct(res.kin)}, Explosive ${_cmbPct(res.exp)}`:"";
  const tank=`${_cmbGrade(tk.grade, (tk.fitted?"":"No tank modules fitted: hull resists only. ")+resTip)} <span class="lg-dimval">${tk.fitted?(tk.layer==="shield"?"shield":"armor"):"no tank"} ${_cmbPct(tk.resist)}</span>`;
  return {dmg, tank, advice:dm.advice||[], ehp:tk.ehp};
}

// How to fit a ship for these pirates: resist and drone swaps, what to load,
// and the refitted ship to import.
function _cmbRefitHtml(s, k, compact){
  const v=s.vs[k], rf=v.refit||{}, f=_cmbFaction(k);
  const items=[];
  (rf.swaps||[]).forEach(x=>items.push(`swap ${x.count}× ${authEsc(x.from)} → <b>${authEsc(x.to)}</b>`));
  if((rf.swaps||[]).length && rf.resist_after!=null)
    items.push(`<span class="lg-dimval">tank vs ${authEsc(f.short||f.name)}: ${_cmbPct(rf.resist_before)} → <b>${_cmbPct(rf.resist_after)}</b>, ${fmtNum(Math.round(rf.ehp_before||0))} → ${fmtNum(Math.round(rf.ehp_after||0))} EHP</span>`);
  (rf.drones||[]).forEach(x=>items.push(`swap ${x.count}× ${authEsc(x.from)} → <b>${authEsc(x.to)}</b> drones`));
  (v.damage.advice||[]).forEach(a=>items.push(`load ${authEsc(a)}`));
  if(!v.tank.fitted) items.push(`<span class="msite-warn">fit a ${v.tank.layer==="armor"?"armor":"shield"} tank: resist modules for ${Object.keys(f.deals||{}).sort((a,b)=>f.deals[b]-f.deals[a]).slice(0,2).map(t=>((CMB.data||{}).damage_names||{})[t]).join(" and ")}</span>`);
  if(v.damage.grade==="weak" && !(rf.drones||[]).length) items.push(`<span class="msite-warn">${authEsc(v.damage.note)}</span>`);
  if(!items.length) items.push(`<span class="lg-dimval">already fitted right for them</span>`);
  let copy="";
  if(rf.eft){ const i=CMB.efts.push(rf.eft)-1;
    copy=`<button class="secondary cmb-copy" data-i="${i}" data-tip="Copy this ship${(rf.swaps||[]).length||(rf.drones||[]).length?", refitted,":""} as an EFT fit: in game, Fitting window → Import from clipboard">Copy fit</button>`; }
  return compact?`<div class="mine-sub">${items.join("<br>")}</div>${copy}`
    :`<ul class="cmb-refit">${items.map(x=>`<li>${x}</li>`).join("")}</ul>${copy}`;
}

function _cmbUpgrade(p){
  const d=CMB.data||{};
  if(!p.top || (p.ship && p.top.needs<=p.ship.vs[p.k].class)) return "";
  if(!p.ship && !_cmbHasFleet()) return "";
  const cls=(d.classes||{})[p.top.needs]||"a bigger ship";
  return `<div class="msite-hero-sub cmb-upgrade">With ${authEsc(cls)} you could run <b>${authEsc(p.top.name)}</b> here: ~<b>${fmtISK(p.top.isk_h)}</b>/h.</div>`;
}

// What your scan of the place says, or a nudge to scan it.
function _cmbHeroScan(p){
  const r=p.r, sc=p.scan;
  const btns=`<button class="msite-act msite-act-sm cmb-scan-q" data-sys="${r.system_id}" data-v="none" data-tip="You looked: no combat anomalies here. It drops to the bottom for 3 days">No combat sites here</button>
      <button class="msite-act msite-act-sm cmb-scan-paste" data-sys="${r.system_id}" data-tip="Paste ${authEsc(r.name)}'s probe scanner results: the sites you saw rank it">Paste scan…</button>`;
  if(p.state==="sites") return `<div class="msite-hero-sub cmb-scanline">You saw <b>${authEsc((sc.anoms||[]).join(", "))}</b> here ${_cmbAgo(sc.age)}. ${btns}</div>`;
  if(p.state==="none") return `<div class="msite-warn msite-hero-note">No combat sites here when you checked ${_cmbAgo(sc.age)}. ${btns}</div>`;
  return `<div class="msite-hero-sub cmb-scanline">Which anomalies ${authEsc(r.name)} has right now isn't public: this assumes its band's best one. Check the Probe Scanner when you get there. ${btns}</div>`;
}

function _cmbHeroHtml(p, detail){
  const d=CMB.data, r=p.r, s=p.ship, f=p.f;
  const fact=(label, value, sub, tip)=>`<div class="msite-fact"${tip?` data-tip="${authEsc(tip)}"`:""}>
      <div class="msite-fact-l">${label}</div><div class="msite-fact-v">${value}</div>${sub?`<div class="msite-fact-s">${sub}</div>`:""}</div>`;
  const fit=s?_cmbFitCells(s, p.k):null;
  const earn=p.measured!=null?fmtISK(p.measured):p.est!=null?`~${fmtISK(p.est)}`:"—";
  return `<section class="stats-card msite-hero cmb-hero">
    <div class="msite-hero-kicker">${detail?`Best place for ${authEsc(f.short||f.name)}`:"Most lucrative"}</div>
    <div class="msite-hero-title">Run <b>${authEsc(p.site?p.site.name:"combat anomalies")}</b> in <b>${authEsc(r.name)}</b>${s?` with <b>${authEsc(_cmbShipLabel(s))}</b>`:""}</div>
    <div class="msite-hero-sub">${_cmbSec(r.sec)} ${authEsc(r.region)} · ${r.jumps===0?"in Jita":`${r.jumps} jump${r.jumps===1?"":"s"} from Jita`} · ${authEsc(f.name)}${s?` · your ship is in ${authEsc(s.place)}`:""}</div>
    ${_cmbHeroScan(p)}
    ${!s&&_cmbHasFleet()&&p.state!=="none"?`<div class="msite-warn msite-hero-note">None of your ships can run sites here.</div>`:""}
    ${_cmbUpgrade(p)}
    <div class="msite-facts">
      ${fact("ISK / hour", earn, p.measured!=null?`yours here, bounties${p.paid.loot?" + loot":""}, over ${_cmbHours(p.paid.hours)}`:"estimate, bounties only", "Bounty per site (EVE University) over our clear-time estimate; what you measured (wallet bounties plus loot from your cargo holds) replaces it once you've ratted here an hour. ESS payouts are on top")}
      ${fact("Per site", p.site?fmtISK(p.site.bounty):"—", p.site?`~${p.site.mins} min with the warp`:"", "Bounties for the full site, EVE University")}
      ${fact("Shoot them with", _cmbWeak(f), "their weakness, best first", "EVE University's NPC damage table")}
      ${fact("They deal", _cmbDeals(f), f.ewar?`e-war: ${authEsc(f.ewar)}`:"", "Fit resists for these")}
      ${fact("Your ship", s?`${fit.dmg} ${fit.tank}`:"—", s&&fit.ehp?`${fmtNum(Math.round(fit.ehp))} EHP vs them, before skills`:"", "Damage: can it deal their weakness. Tank: its tank layer's average resistance against their damage (Good from 60%, OK from 40%)")}
      ${fact("NPC kills", r.npc_24h!=null?fmtNum(r.npc_24h):"—", "here in the last 24h", "Where people rat, sites are being run; in high-sec that also means competition")}
      ${fact("Danger", _cmbDanger(r.danger), authEsc(((r.danger||{}).reasons||[]).slice(0,1).join("")), ((r.danger||{}).reasons||[]).join("; "))}
    </div>
    ${s?`<div class="cmb-fitbox"><div class="msite-fact-l">Best fit for ${authEsc(f.short||f.name)}</div>${_cmbRefitHtml(s, p.k, false)}</div>`:""}
    <div class="msite-acts">${_cmbDest(r, true)}${detail?"":`<button class="msite-act cmb-pick" data-f="${p.k}">${authEsc(f.name)}: your ships and every system →</button>`}</div>
  </section>`;
}

function _cmbScanCell(p){
  const r=p.r, sc=p.scan;
  let st="";
  if(sc){
    const x=`<button class="msite-act msite-act-sm cmb-scan-q" data-sys="${r.system_id}" data-v="clear" data-tip="Forget this scan">✕</button>`;
    st=sc.verdict==="sites"
      ?`<div class="lg-dimval mine-sub">${authEsc((sc.anoms||[]).slice(0,3).join(", "))}${(sc.anoms||[]).length>3?", …":""} · ${_cmbAgo(sc.age)}${sc.fresh?"":" (old)"} ${x}</div>`
      :`<div class="mine-sub ${sc.fresh?"msite-warn":"lg-dimval"}">no combat sites · ${_cmbAgo(sc.age)}${sc.fresh?"":" (old)"} ${x}</div>`;
  }
  return `<button class="msite-act msite-act-sm cmb-scan-q" data-sys="${r.system_id}" data-v="none" data-tip="You looked: no combat anomalies here. It drops to the bottom for 3 days">None</button>
    <button class="msite-act msite-act-sm cmb-scan-paste" data-sys="${r.system_id}" data-tip="Paste this system's probe scanner results">Paste…</button>${st}`;
}

// Where you paste a probe-scanner result. It starts on the system one of your
// ships is in, if that's in the list.
function _cmbLogHtml(plans){
  const d=CMB.data||{};
  const list=plans.slice(0, _CMB_TOP).map(p=>p.r);
  const here=(d.fleet||[]).filter(s=>s.flying && s.system_id).map(s=>String(s.system_id));
  (d.rows||[]).forEach(r=>{ if(here.includes(String(r.system_id)) && !list.includes(r)) list.unshift(r); });
  if(!list.length) return "";
  const ids=list.map(r=>String(r.system_id));
  const sel=ids.includes(String(CMB.scanSys))?String(CMB.scanSys):(ids.find(i=>here.includes(i))||ids[0]);
  const opts=list.map(r=>`<option value="${r.system_id}" ${String(r.system_id)===sel?"selected":""}>${authEsc(r.name)}${here.includes(String(r.system_id))?" (you're here)":""}</option>`).join("");
  return `<div class="msite-log">
      <label>Scanned <select id="cmb-scan-sys">${opts}</select></label>
      <textarea id="cmb-scan-text" rows="2" placeholder="Paste the probe scanner: in game, click a result, Ctrl+A, Ctrl+C. Combat anomalies show without probes."></textarea>
      <button class="msite-act" id="cmb-scan-save">Save scan</button>
    </div>`;
}

async function cmbLogScan(payload){
  try{
    const r=await fetch("/api/combat/scan",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok || d.error) throw new Error(d.error||("HTTP "+r.status));
    if(CMB.data) CMB.data.scans=d.scans||{};
    const e=d.entry;
    if(typeof showToast==="function")
      showToast(!e?"Scan forgotten":e.verdict==="sites"?`Logged: ${(e.anoms||[]).join(", ")}`:"Logged: no combat sites there", 3000);
    renderCombat();
    return true;
  }catch(err){
    if(typeof showToast==="function") showToast(String((err&&err.message)||err), 6000);
    return false;
  }
}

function _cmbPlacesHtml(plans){
  const d=CMB.data;
  const seg=[["pay","Best paying"],["near","Closest"],["busy","Most ratted"],["safe","Safest"]].map(([k,l])=>
    `<button class="stats-seg-btn cmb-sort ${CMB.sort===k?"active":""}" data-sort="${k}">${l}</button>`).join("");
  const shown=plans.slice(0, _CMB_TOP);
  const body=shown.map((p,i)=>{
    const r=p.r, s=p.ship;
    return `<tr class="cmb-pick" data-f="${p.k}" data-tip="Your ships against ${authEsc(p.f.name)}, how to fit them, and every system with them">
      <td class="num">${i+1}</td>
      <td class="lg-item"><b>${authEsc(r.name)}</b> ${_cmbSec(r.sec)} ${_cmbDest(r)}<div class="lg-dimval mine-sub">${authEsc(r.region)} · ${r.jumps===0?"in Jita":`${r.jumps} jump${r.jumps===1?"":"s"}`}</div></td>
      <td class="lg-item">${authEsc(p.f.short||p.f.name)}<div class="lg-dimval mine-sub">shoot ${_cmbWeak(p.f)}</div></td>
      <td class="lg-item">${_cmbSite(p.site)}<div class="lg-dimval mine-sub">${p.site?`${fmtISK(p.site.bounty)} a site`:""}</div></td>
      <td class="lg-item">${s?`${authEsc(_cmbShipLabel(s))}<div class="mine-sub">${_cmbFitCells(s, p.k).dmg} ${_cmbFitCells(s, p.k).tank}</div>`:`<span class="msite-warn">${_cmbHasFleet()?"none of yours fits":"—"}</span>`}</td>
      <td class="num">${_cmbEarn(p)}</td>
      <td class="num">${_cmbNpc(r)}</td>
      <td>${_cmbDanger(r.danger)}</td>
      <td class="lg-item msite-scan-cell">${_cmbScanCell(p)}</td>
    </tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Where to rat</span>
      <span class="stats-card-note">${plans.length>shown.length?`top ${shown.length} of ${plans.length}`:`${plans.length}`} system${plans.length===1?"":"s"} within ${d.jumps} jump${d.jumps===1?"":"s"} of ${authEsc(d.origin.name)}, by what your best ship would earn there. Click one for the fit.</span>
      <div class="stats-seg">${seg}</div></div>
    ${_cmbLogHtml(shown)}
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-otable">
      <thead><tr><th class="num">#</th><th class="lg-item">System</th><th class="lg-item">Pirates</th>
        <th class="lg-item" data-tip="The best-paying combat anomaly there that your ship can run">Run</th>
        <th class="lg-item" data-tip="Your fitted ship that earns most there: the sites its class can run, its damage against their weakness, its tank against their damage">Your ship</th>
        <th class="num" data-tip="Estimated bounties per hour, or what your wallet measured there">ISK/h</th>
        <th class="num" data-tip="NPCs killed there in the last 24h (ESI)">NPC kills</th><th>Danger</th>
        <th class="lg-item" data-tip="What you saw on the probe scanner there. A system with no combat sites drops to the bottom for 3 days; one where you saw sites ranks by them">Your scan</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

function _cmbShipsHtml(k){
  const d=CMB.data, f=_cmbFaction(k), ships=_cmbShipsVs(k);
  if(!ships.length) return `<section class="stats-card"><div class="sum-empty-note">${d.fleet_known?"None of your ships has weapons or combat drones fitted.":"Your ships can't be read yet."}</div></section>`;
  const body=ships.map((s,i)=>{
    const fit=_cmbFitCells(s, k), v=s.vs[k];
    return `<tr>
      <td class="num">${i+1}</td>
      <td class="lg-item"><b>${authEsc(_cmbShipLabel(s))}</b><div class="lg-dimval mine-sub">${authEsc(s.character_name||"")} · ${s.flying?"flying it in ":""}${authEsc(s.place)}</div></td>
      <td class="lg-item" data-tip="Its hull class (a weak tank steps it down one) caps the sites it can run">${authEsc(((d.classes||{})[v.class]||"").replace(/^an? /,""))}</td>
      <td class="lg-item">${fit.dmg}<div class="lg-dimval mine-sub">${authEsc(v.damage.note)}</div></td>
      <td class="lg-item">${fit.tank}<div class="lg-dimval mine-sub">${fit.ehp?`${fmtNum(Math.round(fit.ehp))} EHP vs them`:""}</div></td>
      <td class="lg-item">${_cmbRefitHtml(s, k, true)}</td>
    </tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Your ships against ${authEsc(f.name)}</span>
      <span class="stats-card-note">biggest class first. Damage: can it deal ${_cmbWeak(f)}. Tank: its fitted layer's resists against their ${_cmbDeals(f)}, before skills, hardeners on. Refits swap like for like (same size, same tech), so you can fit them.</span></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-ships">
      <thead><tr><th class="num">#</th><th class="lg-item">Ship</th><th class="lg-item">Class</th><th class="lg-item">Damage</th><th class="lg-item">Tank</th><th class="lg-item">Best fit for them</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

function _cmbPaidHtml(){
  const d=CMB.data, b=d.bounties||{};
  const rows=Object.entries(b.systems||{}).map(([sid,e])=>({sid, ...e})).sort((a,b)=>b.isk-a.isk);
  if(!rows.length) return "";
  const body=rows.map(e=>`<tr><td class="lg-item"><b>${authEsc(e.name||e.sid)}</b><div class="lg-dimval mine-sub">${authEsc(_cmbFaction(e.faction).name||"")}</div></td>
      <td class="num">${fmtISK(e.bounty!=null?e.bounty:e.isk)}</td><td class="num">${e.loot?fmtISK(e.loot):"—"}</td>
      <td class="num">${e.hours?_cmbHours(e.hours):"—"}</td><td class="num"><b>${_cmbIskH(e)}</b></td>
      <td class="num lg-dimval">${e.last?new Date(e.last*1000).toLocaleDateString():"—"}</td></tr>`).join("");
  const items=(b.loot_items||[]).slice(0, 12);
  const lootNote=items.length?`<div class="lg-dimval msite-note cmb-loot">Loot found: ${items.map(x=>`${fmtNum(x.qty)}× ${authEsc(x.name)}${x.isk?` (${fmtISK(x.isk)})`:""}`).join(", ")}${(b.loot_items||[]).length>items.length?", …":""}</div>`:"";
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">What ratting paid you</span>
      <span class="stats-card-note">bounty payouts per system from your wallets, plus loot: what turned up in your combat ships' cargo holds while you were ratting, at Jita sell prices (last 90 days). Time counts from 20 minutes before a session's first payout to its last.${b.ess?` ESS payouts on top: ${fmtISK(b.ess)}.`:""}</span></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table cmb-paid">
      <thead><tr><th class="lg-item">System</th><th class="num">Bounties</th>
        <th class="num" data-tip="New items in your ships' holds (not your own ammo) since the last look, valued at Jita's lowest sell. EVE refreshes assets about hourly: loot you unload before the next refresh isn't seen.">Loot</th>
        <th class="num">Time</th><th class="num" data-tip="Bounties plus loot, per hour">ISK/h</th><th class="num">Last</th></tr></thead>
      <tbody>${body}</tbody></table></div>${lootNote}</section>`;
}

function renderCombat(){
  const body=$("#combat-body"); if(!body) return;
  CMB.efts=[];
  const head=`<div class="stats-head">
      <div class="stats-head-title">Where to rat
        <span class="stats-head-sub">the best-paying pirates near Jita, the site to run, and the ship and fit to bring</span></div>
      <button id="cmb-refresh" class="secondary mine-refresh" ${CMB.loading?"disabled":""}
        data-tip="Check systems, ships, wallets and danger again. EVE's cache times still apply."><span class="mine-refresh-icon" aria-hidden="true">&#8635;</span> ${CMB.loading?"Refreshing…":"Refresh"}</button>
    </div>`;
  if(!AUTH.loggedIn){
    body.innerHTML=head+`<div class="sum-empty-note">Log in with EVE to see where your ships earn most ratting, and how to fit them.</div>`;
    return;
  }
  const d=CMB.data;
  if(!d){ body.innerHTML=head+_cmbControls(null)+_cmbLoadNote(); return; }
  const top=head+_cmbControls(d)+_cmbLoadNote()+_cmbStatus(d)+_cmbLegend(d);
  const note=`<div class="lg-dimval msite-note">Bounties per site from each anomaly's EVE University page; clear times and the hull class a site needs are our estimates, so treat ISK/hour as a ranking, and your wallet's measured rate as the truth.
      Higher tiers spawn in lower security: the lowest in high-sec, the middle in low-sec, the top (Havens, Sanctums) in null. Which anomalies a system has right now isn't published: check the Probe Scanner in game.
      Pirates per region from Dotlan; damage and weaknesses from EVE University. Ship scores use the hull and modules as fitted (EVE's own numbers), hardeners on, no skills.</div>`;
  const shown=_cmbShown();
  if(!CMB.faction){
    const plans=_cmbPlans(shown), best=_cmbPlans(shown, "pay")[0];
    body.innerHTML=top+(plans.length?_cmbHeroHtml(best, false)+_cmbPlacesHtml(plans)
      :`<div class="sum-empty-note">No pirate systems within ${d.jumps} jumps match. Try more jumps, another security band or more danger levels.</div>`)+_cmbPaidHtml()+note;
    return;
  }
  const f=_cmbFaction(CMB.faction);
  const mine=shown.filter(r=>r.faction===CMB.faction);
  const best=_cmbPlans(mine, "pay")[0];
  body.innerHTML=top+(best?_cmbHeroHtml(best, true):`<div class="sum-empty-note">No ${authEsc(f.name)} systems within ${d.jumps} jumps match. They're in ${(f.regions||[]).map(authEsc).join(", ")}.</div>`)
    +_cmbShipsHtml(CMB.faction)+(mine.length?_cmbPlacesHtml(_cmbPlans(mine)):"")+note;
}

function _cmbCopy(text, btn){
  const done=()=>{ if(btn){ btn.textContent="Copied"; setTimeout(()=>{ btn.textContent="Copy fit"; }, 1500); } };
  const fallback=()=>{ const t=document.createElement("textarea"); t.value=text; document.body.appendChild(t); t.select();
    try{ document.execCommand("copy"); done(); }catch(e){} t.remove(); };
  if(navigator.clipboard&&navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done).catch(fallback);
  else fallback();
}

(function wireCombat(){
  const body=$("#combat-body"); if(!body) return;
  body.addEventListener("change", e=>{
    const id=e.target.id;
    if(id==="cmb-faction"){ CMB.faction=e.target.value; _cmbSave(); renderCombat(); }
    else if(id==="cmb-scan-sys"){ CMB.scanSys=e.target.value; }
    else if(id==="cmb-jumps"){ CMB.jumps=parseInt(e.target.value,10)||5; _cmbSave(); cmbLoad(); }
  });
  body.addEventListener("click", e=>{
    const at=sel=>e.target.closest&&e.target.closest(sel);
    if(at("#cmb-refresh")){ cmbLoad(); return; }
    const dest=at(".msite-dest");
    if(dest){ e.preventDefault(); e.stopPropagation(); if(typeof msiteSetDest==="function") msiteSetDest(dest, e.shiftKey); return; }
    const sq=at(".cmb-scan-q");
    if(sq){ e.stopPropagation(); cmbLogScan({system_id:sq.dataset.sys, verdict:sq.dataset.v}); return; }
    const sp_=at(".cmb-scan-paste");
    if(sp_){
      e.stopPropagation(); CMB.scanSys=sp_.dataset.sys;
      let s_=document.getElementById("cmb-scan-sys");
      if(s_ && ![...s_.options].some(o=>o.value===sp_.dataset.sys)){ renderCombat(); s_=document.getElementById("cmb-scan-sys"); }
      const t_=document.getElementById("cmb-scan-text");
      if(s_) s_.value=sp_.dataset.sys;
      if(t_){ t_.focus(); if(t_.scrollIntoView) t_.scrollIntoView({block:"center"}); }
      return;
    }
    if(at("#cmb-scan-save")){
      const s_=document.getElementById("cmb-scan-sys"), t_=document.getElementById("cmb-scan-text");
      const text=t_?t_.value:"";
      if(!text.trim()){ if(typeof showToast==="function") showToast("Paste the probe scanner results first", 4000); return; }
      CMB.scanSys=s_?s_.value:"";
      cmbLogScan({system_id:CMB.scanSys, text});
      return;
    }
    const cp=at(".cmb-copy");
    if(cp){ e.stopPropagation(); const t=CMB.efts[parseInt(cp.dataset.i,10)]; if(t) _cmbCopy(t, cp); return; }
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
