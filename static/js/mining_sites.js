// Mining tab → "Locations": what to mine near Jita, where, and with which of
// your ships: ranked options first, then every place for the one you pick.
//
// The server predicts what each system holds from the published spawn rules
// (the Agency has no API), overrides that with what you've actually mined there,
// and rates danger from security, zKillboard mining-ship losses (7 days) and
// ESI's hourly kill / jump counts.

let MSITE = { data:null, loading:false, seq:0, err:null, resource:"", jumps:5,
              spaces:["high","low","null"], danger:[], rank:"iskh",
              sort:"danger", dir:1,      // the places of one resource
              pilot:"",                  // who "Set destination" routes: "" = everyone in game
              scanSys:"",                // the system the scan-plan paste box logs to
              timer:null };

const _MSITE_KIND={ore:"ore", ice:"ice", gas:"gas", moon:"moon ore"};
const _MSITE_SAVED=["resource","jumps","spaces","danger","rank","sort","dir","pilot"];
const _MSITE_LEVELS=["afk","low","alert","danger","extreme"];
// Where in the system you find it, in plain words (the server's WHERE text is
// the longer tooltip).
const _MSITE_WHERE={belt:"in the asteroid belts", anomaly:"in Agency ore sites, when one is up",
  rare:"in a rare Agency ore site (often not up)", ice:"in the ice field (an Agency anomaly)",
  gas:"in a gas site, if one is up here (probe it down)", mined:"where you mined it before"};
const _MSITE_GROUP={belt:"belts", anomaly:"ore sites", rare:"rare sites", ice:"ice field", gas:"gas sites", mined:"you mined"};
const _MSITE_KIND_NAME={ore:"Ore", ice:"Ice", gas:"Gas", moon:"Moon ore"};
// EVE's own security colours, so the numbers read like the in-game map.
const _MSITE_SEC_COLOR={"1.0":"#2fefef","0.9":"#48f0c0","0.8":"#00ef47","0.7":"#00f000",
  "0.6":"#8fef2f","0.5":"#efef00","0.4":"#d77700","0.3":"#f06000","0.2":"#f04800","0.1":"#d73000"};

function msiteApplyStored(v){
  if(!v || typeof v!=="object") return;
  if(typeof v.resource==="string") MSITE.resource=v.resource;
  if(Number.isInteger(v.jumps) && v.jumps>=1 && v.jumps<=15) MSITE.jumps=v.jumps;
  if(Array.isArray(v.spaces) && v.spaces.length) MSITE.spaces=v.spaces.filter(s=>["high","low","null"].includes(s));
  if(Array.isArray(v.danger)) MSITE.danger=v.danger.filter(k=>_MSITE_LEVELS.includes(k));
  else if(typeof v.maxDanger==="string" && v.maxDanger)        // older "up to" setting
    MSITE.danger=_MSITE_LEVELS.slice(0, _MSITE_LEVELS.indexOf(v.maxDanger)+1);
  if(_MSITE_RANK_KEYS.includes(v.rank)) MSITE.rank=v.rank;
  if(["name","sec","jumps","danger"].includes(v.sort)) MSITE.sort=v.sort;
  if(v.dir===1||v.dir===-1) MSITE.dir=v.dir;
  if(typeof v.pilot==="string" && /^\d*$/.test(v.pilot)) MSITE.pilot=v.pilot;
}
function _msiteSave(){
  if(typeof setPref!=="function") return;
  const v={}; _MSITE_SAVED.forEach(k=>v[k]=MSITE[k]);
  setPref("mine_sites_view", v);
}

async function msiteLoad(quiet){
  if(quiet && MSITE.loading) return;
  const seq=++MSITE.seq;
  clearTimeout(MSITE.timer);
  MSITE.loading=true;
  MSITE.err=null;
  renderMineSites();
  const qs=new URLSearchParams({jumps:String(MSITE.jumps), space:MSITE.spaces.join(",")});
  if(MSITE.resource) qs.set("resource", MSITE.resource);
  let data=null, err=null;
  try{
    const r=await fetch("/api/mining/sites?"+qs.toString());
    if(!r.ok) throw new Error("HTTP "+r.status);
    data=await r.json();
    if(data && data.error){ err=data.error; data=null; }
  }catch(e){ err="Couldn't reach the server."; }
  if(seq!==MSITE.seq) return;
  MSITE.loading=false;
  if(data){ MSITE.data=data; MSITE.updated=Date.now(); MSITE.err=null; }
  else { MSITE.err=err||"The server returned no data."; }
  if(ACTIVE_TAB==="mine" && MINE.view==="sites") renderMineSites();
  // Kill data for some regions still loading on the server: check back soon.
  if(data && data.zkill && data.zkill.pending>0)
    MSITE.timer=setTimeout(()=>{ if(ACTIVE_TAB==="mine" && MINE.view==="sites") msiteLoad(true); }, 8000);
}

// ── Set destination in game ──────────────────────────────────────────────────
// ESI writes the route into a running EVE client. With several characters you
// pick which one under "Route for"; by default it goes to every character
// that's in game. The characters (and who's in game) come with the sites data.

// The saved pick, or "" when that character is no longer on the account.
function _msitePilots(){ return ((MSITE.data||{}).pilots)||null; }
function _msitePilot(){
  const ps=_msitePilots();
  if(!MSITE.pilot || !ps) return MSITE.pilot||"";
  return ps.some(p=>String(p.character_id)===MSITE.pilot)?MSITE.pilot:"";
}
function _msitePilotHtml(){
  const ps=_msitePilots();
  if(!ps || !ps.length) return "";
  const cur=_msitePilot();
  const pick=cur?ps.find(p=>String(p.character_id)===cur):null;
  const none=!ps.some(p=>p.scope_ok);
  const relogin=(none || (pick && !pick.scope_ok))
    ? `<span class="msite-warn msite-relogin-note" data-tip="Setting the destination in game is a new permission: log in with EVE again and pick ${none?"each character":"that character"}">${none?"Log in again":"Needs a new login"} to set destinations</span>
       <button class="secondary msite-act-sm" id="msite-relogin">Log in with EVE</button>` : "";
  if(ps.length<2) return relogin?`<div class="msite-pilot">${relogin}</div>`:"";
  const label=p=>authEsc(p.name)+(!p.scope_ok?" (needs login)":p.online?" · in game":p.online===false?" · offline":"");
  const opts=[`<option value="">Everyone in game</option>`].concat(ps.map(p=>
    `<option value="${p.character_id}" ${String(p.character_id)===cur?"selected":""}>${label(p)}</option>`)).join("");
  return `<div class="msite-pilot"><label data-tip="Which character's autopilot Set destination routes. Everyone in game: each of your characters logged into EVE right now">Route for <select id="msite-pilot">${opts}</select></label>${relogin}</div>`;
}
// A "Set destination" button for one system. Shift-click adds a waypoint.
function _msiteDestBtn(r, big){
  if(!r || !r.system_id) return "";
  const tip=`Set ${r.name} as your autopilot destination in EVE. Shift-click to add it as a waypoint instead`;
  return big
    ? `<button class="msite-act msite-dest" data-sys="${r.system_id}" data-name="${authEsc(r.name)}" data-tip="${authEsc(tip)}">Set destination</button>`
    : `<button class="msite-act msite-act-sm msite-dest" data-sys="${r.system_id}" data-name="${authEsc(r.name)}" data-tip="${authEsc(tip)}" aria-label="Set destination: ${authEsc(r.name)}">&#8982;</button>`;
}
async function msiteSetDest(btn, add){
  if(btn.disabled) return;
  btn.disabled=true;
  const name=btn.dataset.name;
  try{
    const r=await fetch("/api/ui/waypoint",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({destination_id:btn.dataset.sys, pilot:_msitePilot(), add:add?"1":"0"})});
    const d=await r.json().catch(()=>({}));
    if(!r.ok || d.error) throw new Error(d.error||("HTTP "+r.status));
    let msg=`${add?"Waypoint added":"Destination set"}: ${name} for ${(d.sent||[]).join(", ")}`;
    if(d.failed && d.failed.length) msg+=`. Failed for ${d.failed.map(f=>f.name).join(", ")}`;
    if(d.warning) msg+=`. ${d.warning}`;
    showToast(msg, d.warning||(d.failed&&d.failed.length)?6000:3000);
  }catch(err){
    showToast(String((err&&err.message)||err), 6000);
  }finally{ btn.disabled=false; }
}

function _msiteSec(v){
  const k=v<=0?null:v.toFixed(1);
  const c=k?_MSITE_SEC_COLOR[k]:"#f00000";
  return `<span class="msite-sec" style="color:${c}">${v.toFixed(1)}</span>`;
}
function _msiteDanger(d){
  return `<span class="msite-dg msite-dg-${d.level}" data-tip="Danger score ${d.score}/100">${authEsc(d.label)} <b>${d.score}</b></span>`;
}
function _msiteResName(r){
  const kind=r.need==="mercoxit"?"Ore (needs deep core)":(_MSITE_KIND_NAME[r.kind]||r.kind);
  return `${_mineKindDot(r.kind)}<b>${authEsc(r.name)}</b> <span class="msite-kind">${authEsc(kind)}</span>`;
}
function _msiteNeedHtml(r){
  const d=MSITE.data||{}, how=(d.how||{})[r.need]||{};
  const need=`<div class="lg-dimval mine-sub" data-tip="${authEsc((how.modules?`Mine it with ${how.modules}. Skill: ${how.skill}.`:""))}">Needs: ${authEsc(how.short||"mining laser")}</div>`;
  const fleet=d.fleet||[];
  if(r.ship && fleet[r.ship.i]) return need+_msiteBestShip(r, fleet[r.ship.i]);
  if(d.fleet_known) return need+`<div class="mine-sub msite-warn" data-tip="${authEsc(_msiteFitsAge(d)+" Refitted since? It shows up once EVE refreshes your assets.")}">None of your ships is fitted for it</div>`;
  return need;
}
function _msiteShipLabel(s){ return s.name?`${s.name} (${s.hull})`:s.hull; }
// "Best ship: Mineralosa (Venture) · 312 m³/h · 2 jumps away", with the other
// capable ships ranked in the tooltip.
function _msiteBestShip(r, s){
  const d=MSITE.data||{}, fleet=d.fleet||[];
  const others=fleet.filter(x=>x!==s && (x.yield||{})[r.need])
    .sort((a,b)=>b.yield[r.need]-a.yield[r.need]).map(x=>`${_msiteShipLabel(x)}: ${_mineM3(x.yield[r.need])}/h (${x.place})`);
  const far=r.ship.jumps==null?"":(r.ship.jumps===0?" · already in this system":` · ${r.ship.jumps} jump${r.ship.jumps===1?"":"s"} away`);
  const rate=r.ship.yield?`${_mineM3(r.ship.yield)}/h`:"m³/h unknown";
  const tip=(r.ship.yield
      ? `${_msiteShipLabel(s)} (${s.character_name}, ${s.place}) mines about ${_mineM3(r.ship.yield)} per hour of it as fitted, counting the hull's role bonus but not pilot skills.`
      : `${_msiteShipLabel(s)} (${s.character_name}, ${s.place}) is fitted for it; its m³/hour couldn't be worked out.`)+
    (others.length?` Your other ships: ${others.join("; ")}.`:"");
  return `<div class="mine-sub msite-have" data-tip="${authEsc(tip)}">Best ship: <b>${authEsc(_msiteShipLabel(s))}</b> · ${rate}${far}${r.ships>1?` <span class="lg-dimval">(+${r.ships-1} more)</span>`:""}</div>`;
}
function _msiteSort(rows){
  const fn={name:r=>r.name, sec:r=>r.sec, jumps:r=>r.jumps, danger:r=>r.danger.score}[MSITE.sort];
  const key=fn||(r=>r.danger.score), dir=fn?MSITE.dir:1;
  return rows.slice().sort((a,b)=>{
    const x=key(a), y=key(b);
    const c=(typeof x==="string") ? x.localeCompare(y) : (x<y?-1:x>y?1:0);
    return c*dir || a.danger.score-b.danger.score || a.jumps-b.jumps;
  });
}

function _msiteControls(d){
  const res=(d&&d.resources)||[];
  const opt=(r)=>`<option value="${authEsc(r.name)}" ${r.name===MSITE.resource?"selected":""}>${authEsc(r.name)}${r.mined?" ✓":""}</option>`;
  const byKind=k=>res.filter(r=>r.kind===k).sort((a,b)=>(b.isk_m3||0)-(a.isk_m3||0));
  const groups=[["ore","Ore"],["ice","Ice"],["gas","Gas"],["moon","Moon ore"]]
    .map(([k,l])=>{ const rs=byKind(k); return rs.length?`<optgroup label="${l}">${rs.map(opt).join("")}</optgroup>`:""; }).join("");
  const jumps=Array.from({length:15},(_,i)=>i+1).map(n=>`<option value="${n}" ${n===MSITE.jumps?"selected":""}>${n}</option>`).join("");
  const sp=[["high","High-sec"],["low","Low-sec"],["null","Null-sec"]].map(([k,l])=>
    `<button class="stats-seg-btn msite-space ${MSITE.spaces.includes(k)?"active":""}" data-s="${k}">${l}</button>`).join("");
  const back=MSITE.resource?`<button class="secondary msite-back" id="msite-back"
      data-tip="Back to the ranked options for every resource">← All options</button>`:"";
  return `<div class="msite-ctrls">${back}
      <label>Resource <select id="msite-resource"><option value="">Anything: rank my options</option>${groups}</select></label>
      <label>Within <select id="msite-jumps">${jumps}</select> jumps of Jita</label>
      <div class="stats-seg msite-spaces">${sp}</div>
      ${_msitePilotHtml()}
    </div>`;
}

function _msiteStatus(d){
  const bits=[];
  const pace=d.pace||{};
  const paceTxt=Object.keys(pace).map(k=>`${(_MSITE_KIND[k]||k)} ${_mineM3(pace[k])}/h`).join(", ");
  bits.push(paceTxt?`Your measured pace: ${paceTxt}`:"No measured pace yet: ISK/hour appears once the tracker has timed some of your mining");
  const z=d.zkill||{};
  if(z.pending) bits.push(`<span class="msite-loading" role="status">Loading mining-ship kills: ${z.regions-z.pending} of ${z.regions} regions ready; danger ratings may change. Updates automatically.</span>`);
  bits.push(d.stats_hours>=24 ? "ship kills: last 24h" :
    `ship kills: ${d.stats_hours||0}h sampled so far (builds up to 24h)`);
  return `<div class="lg-dimval msite-status">${bits.join(" · ")}</div>`;
}

// ── The flow ─────────────────────────────────────────────────────────────────
// Overview ("what should I mine?"): one option per resource (its best place in
// range and your best ship for it), ranked by what you pick: ISK/hour, value,
// yield, how easily it sells, safety or distance. The first is the top pick.
// Resource view ("where exactly?"): that resource's best spot, its grade
// prices, and every place in range that has it, safest or closest first.

const _MSITE_RANKS=[
  ["iskh","ISK/hour","Your measured m³/hour for this kind of resource × its ISK/m³ (from your best fit when nothing is measured yet)"],
  ["value","Value","ISK per m³ at Jita: what each m³ in your hold is worth"],
  ["yield","Yield","m³/hour your best fitted ship mines of it (hull bonus counted, skills not)"],
  ["sells","Sells easily","ISK traded a day at Jita across its grades: how much you can sell without crashing the price"],
  ["safe","Safest","Lowest danger at its best place"],
  ["near","Closest","Fewest jumps from Jita"],
];
const _MSITE_RANK_KEYS=_MSITE_RANKS.map(r=>r[0]);
// Why the top pick is on top, per rank.
const _MSITE_RANK_WHY={iskh:"the most ISK per hour", value:"the most ISK per m³", yield:"your ships mine the most of it",
  sells:"the easiest to sell", safe:"the safest", near:"the closest"};
const _MSITE_SRC_SHORT={belt:"belts", ice:"ice field", anomaly:"ore site", rare:"rare site", gas:"gas site", mined:"you mined here"};
// How sure it is to be there: belts and ice fields always are; Agency ore sites
// and gas sites (probed down, somewhere in the region) come and go; rare sites
// are often not up.
const _MSITE_AVAIL={belt:0, ice:0, mined:0, anomaly:1, gas:1, rare:2};

// ISK a day traded at Jita across a resource's grades; null with no grade data.
function _msiteSells(name, d){
  const g=((d.grades||{})[name])||[];
  if(!g.length) return null;
  const isk=g.reduce((a,x)=>a+((x.units_per_day&&x.isk_m3&&x.volume)?x.units_per_day*x.isk_m3*x.volume:0),0);
  return {iskDay:isk, thin:g.every(x=>x.thin)};
}

// One resource at one place, with everything the flow ranks and shows.
function _msitePick(row, res, d){
  const fleet=d.fleet||[];
  const s=res.ship && fleet[res.ship.i] ? res.ship : null;
  const y=s && s.yield || null;
  let iskh=res.isk_h, basis=iskh!=null?"pace":null;
  if(iskh==null && res.isk_m3!=null && y){ iskh=res.isk_m3*y; basis="fit"; }
  return {name:res.name, kind:res.kind, source:res.source, row, res,
    ship:s?fleet[s.i]:null, shipYield:y, shipJumps:s?s.jumps:null,
    isk_m3:res.isk_m3, iskh, basis, sells:_msiteSells(res.name, d),
    avail:_MSITE_AVAIL[res.source]??1};
}

function _msiteLvl(row){ const i=_MSITE_LEVELS.indexOf(row.danger.level); return i<0?9:i; }
function _msiteCmpArr(a, b){
  for(let i=0;i<a.length;i++){ if(a[i]!==b[i]) return a[i]<b[i]?-1:1; }
  return 0;
}
// Which of a resource's places to recommend: a dependable one (belts, ice) in
// the safest band, then the nearest; for "Closest", simply the nearest.
function _msitePlaceKey(p, rank){
  const r=p.row;
  return rank==="near" ? [p.avail===2?1:0, r.jumps, _msiteLvl(r), r.danger.score]
                       : [p.avail, _msiteLvl(r), r.jumps, r.danger.score];
}
// Higher is better for every rank.
const _MSITE_RANK_VAL={
  iskh:p=>p.iskh??-Infinity, value:p=>p.isk_m3??-Infinity, yield:p=>p.shipYield??-Infinity,
  sells:p=>p.sells?p.sells.iskDay:-Infinity, safe:p=>-p.row.danger.score, near:p=>-p.row.jumps,
};

// Gas has no fixed place: a colour spawns a few sites at a time anywhere in its
// regions, and nothing public says which systems have one up. So a gas pick is
// a scan plan: every system in range that can have it, likeliest first.
//
// "Likeliest" is a judgement, not a probability. Security weighs most: gas
// sites are more common in low and null than in high-sec (the one signal the
// gas guides back). Then a quiet system or a dead end is less likely to have
// been found and harvested already (our guess), and a nearer system is cheaper
// to check. Your own scans (pasted or a quick "no gas" / "gas
// here") override all of that: a site you found goes first, a system you
// checked recently goes last.
const _MSITE_SCAN_FOUND=7*86400, _MSITE_SCAN_EMPTY=2*86400;
const _MSITE_ODDS={found:"Found", better:"Better odds", fair:"Fair odds", low:"Long shot", checked:"Checked"};
function _msiteNow(){ return Date.now()/1000; }
function _msiteAgo(sec){
  const h=sec/3600;
  return h<1?`${Math.max(1,Math.round(sec/60))} min ago`:h<48?`${Math.round(h)}h ago`:`${Math.round(h/24)} days ago`;
}
function _msiteOdds(name, row, scans, now){
  const e=(scans||{})[String(row.system_id)], age=e?now-e.at:Infinity, ago=e?_msiteAgo(age):"";
  if(e && e.verdict==="gas" && age<_MSITE_SCAN_FOUND){
    const g=e.gas||[], mine=g.find(x=>x.gas===name), unknown=g.find(x=>!x.gas);
    if(mine||unknown) return {tier:"found", score:1e6-age, reasons:[
      `${mine&&mine.site?mine.site:"a gas site"}${mine&&mine.id?` (${mine.id})`:""} found ${ago}${mine?"":", gas not identified"}. It lasts until someone harvests it out`]};
    return {tier:"checked", score:-1e6+age, reasons:[`scanned ${ago}: its gas is ${[...new Set(g.map(x=>x.gas))].join(", ")}, not this one`]};
  }
  if(e && e.verdict==="none" && age<_MSITE_SCAN_EMPTY)
    return {tier:"checked", score:-1e6+age, reasons:[`scanned ${ago}: no gas site`]};
  const reasons=[]; let score=0;
  if(row.space==="null"){ score+=3.5; reasons.push("null-sec: gas sites are more common than in high-sec"); }
  else if(row.space==="low"){ score+=3; reasons.push("low-sec: gas sites are more common than in high-sec"); }
  else reasons.push("high-sec: gas sites are rarer here");
  const j=row.jumps_per_hour;
  if(j==null) reasons.push("traffic not sampled yet");
  else if(j<10){ score+=1.5; reasons.push(`quiet: ~${Math.round(j)} jumps/h, so fewer players to harvest it first`); }
  else if(j<40){ score+=0.5; reasons.push(`light traffic: ~${Math.round(j)} jumps/h`); }
  else if(j>=100){ score-=1; reasons.push(`busy: ~${Math.round(j)} jumps/h, so sites get found and harvested fast`); }
  if(row.gates===1){ score+=0.5; reasons.push("dead end: few pass through"); }
  if(e && e.verdict==="partial" && age<_MSITE_SCAN_EMPTY)
    reasons.push(`partly scanned ${ago}: ${e.unresolved} signature${e.unresolved===1?"":"s"} not identified`);
  else if(e && e.verdict!=="gas") reasons.push(`no gas when you scanned it ${ago}`);
  score-=row.jumps*0.1;
  return {tier:score>=3?"better":score>=1?"fair":"low", score, reasons};
}
// [{row, res, odds}] for a gas resource over the rows shown, likeliest first.
function _msiteScanPlan(name, rows, scans, now){
  const plan=[];
  rows.forEach(row=>{
    const res=(row.resources||[]).find(x=>x.name===name);
    if(res) plan.push({row, res, odds:_msiteOdds(name, row, scans, now)});
  });
  return plan.sort((a,b)=>b.odds.score-a.odds.score || a.row.jumps-b.row.jumps || a.row.name.localeCompare(b.row.name));
}
// A gas pick re-anchored on its plan: its "place" is the likeliest system,
// and p.scan holds the plan (gas only).
function _msiteScanList(p, rows, d){
  if(p.source!=="gas") return p;
  const plan=_msiteScanPlan(p.name, rows, (d||{}).scans, _msiteNow());
  if(!plan.length) return p;
  const q=_msitePick(plan[0].row, plan[0].res, d||{});
  q.places=p.places; q.scan=plan;
  return q;
}
function _msiteOddsChip(o){
  return `<span class="msite-odds msite-odds-${o.tier}" data-tip="${authEsc(o.reasons.join("; "))}">${_MSITE_ODDS[o.tier]}</span>`;
}

// One option per resource over the systems shown, best first by `rank`.
// Rare-site-only resources go last whatever the rank: those sites are often
// not up, so they make poor recommendations.
function _msitePicks(d, rows, rank){
  const best={}, places={};
  rows.forEach(row=>(row.resources||[]).forEach(res=>{
    const p=_msitePick(row, res, d);
    places[p.name]=(places[p.name]||0)+1;
    const cur=best[p.name];
    if(!cur || _msiteCmpArr(_msitePlaceKey(p, rank), _msitePlaceKey(cur, rank))<0) best[p.name]=p;
  }));
  const val=_MSITE_RANK_VAL[rank]||_MSITE_RANK_VAL.iskh;
  return Object.values(best).map(p=>(p.places=places[p.name], _msiteScanList(p, rows, d))).sort((a,b)=>{
    const x=val(a), y=val(b);
    return (a.avail===2)-(b.avail===2) || (x===y?0:(y>x?1:-1)) ||
      (b.iskh??-1)-(a.iskh??-1) || a.row.danger.score-b.row.danger.score ||
      a.row.jumps-b.row.jumps || a.name.localeCompare(b.name);
  });
}

function _msiteTrip(row){
  const j=row.jumps===0?"in Jita":`${row.jumps} jump${row.jumps===1?"":"s"}`;
  const route=row.space==="high" && row.hs_jumps==null ? ` <span class="msite-warn" data-tip="No all-high-sec route within the jump limit">via low-sec</span>`
    : (row.hs_jumps!=null && row.hs_jumps!==row.jumps ? ` <span class="lg-dimval" data-tip="Jumps on the shortest all-high-sec route">(${row.hs_jumps} safe)</span>` : "");
  return j+route;
}
function _msiteShipFar(j){
  return j==null?"":(j===0?"already there":`${j} jump${j===1?"":"s"} away`);
}

// The recommendation card: "Mine X in Y with Z", the numbers behind it, and
// where to go next.
function _msiteHeroHtml(p, d, why, detail){
  const r=p.row, how=(d.how||{})[p.res.need]||{};
  const fact=(label, value, sub, tip, on)=>`<div class="msite-fact${on?" msite-fact-on":""}"${tip?` data-tip="${authEsc(tip)}"`:""}>
      <div class="msite-fact-l">${label}</div><div class="msite-fact-v">${value}</div>${sub?`<div class="msite-fact-s">${sub}</div>`:""}</div>`;
  const rank=detail?"":MSITE.rank;
  const ship=p.ship
    ? ` with <b>${authEsc(_msiteShipLabel(p.ship))}</b>`
    : "";
  const noShip=!p.ship && d.fleet_known
    ? `<div class="msite-warn msite-hero-note" data-tip="${authEsc(_msiteFitsAge(d))}">None of your ships is fitted for it: it needs ${authEsc(how.short||"a mining laser")}${how.modules?` (${authEsc(how.modules)})`:""}.</div>` : "";
  const grades=((d.grades||{})[p.name]||[]).filter(x=>x.type_id && x.volume).length;
  const acts=[
    _msiteDestBtn(r, true),
    detail?"":p.scan
      ? `<button class="msite-act msite-pick" data-res="${authEsc(p.name)}" data-tip="Every system that can have it, likeliest first, where you log what you scan">Scan plan: ${p.scan.length} system${p.scan.length===1?"":"s"} →</button>`
      : `<button class="msite-act msite-pick" data-res="${authEsc(p.name)}" data-tip="Every place in range with ${authEsc(p.name)}, safest first">All ${p.places} place${p.places===1?"":"s"} with ${authEsc(p.name)} →</button>`,
    grades>=2?`<button class="msite-act msite-act-cmp" data-res="${authEsc(p.name)}" data-tip="Chart every grade's Jita price per m³ over time">Compare grades</button>`:"",
  ].join("");
  const sells=p.sells;
  return `<section class="stats-card msite-hero">
    <div class="msite-hero-kicker">${detail?"Best place for it":"Top pick"}${why?` <span class="lg-dimval">· ${why}</span>`:""}</div>
    ${p.scan?_msiteScanHtml(p, ship, detail):`<div class="msite-hero-title">Mine ${_mineKindDot(p.kind)}<b>${authEsc(p.name)}</b> in <b>${authEsc(r.name)}</b>${ship}</div>
    <div class="msite-hero-sub">${_msiteSec(r.sec)} ${authEsc(r.region)} · ${_msiteTrip(r)} from Jita · found ${_MSITE_WHERE[p.source]||authEsc(p.source)}${
      p.ship?` · your ship is ${_msiteShipFar(p.shipJumps)||"somewhere"}${p.ship.place?` (${authEsc(p.ship.place)})`:""}`:""}</div>`}
    ${noShip}
    ${p.res.hazard?`<div class="msite-warn msite-hero-note">${authEsc(p.res.hazard)}.</div>`:""}
    <div class="msite-facts">
      ${fact("ISK / hour", p.iskh!=null?fmtISK(p.iskh):"—", (p.basis==="pace"?"at your measured pace":p.basis==="fit"?"from your fit, before skills":"no pace or fit yet")+(p.scan&&p.basis==="fit"?", while harvesting":""),
        _MSITE_RANKS[0][2]+(p.scan&&p.basis==="fit"?". For gas this counts harvesting time only, not the scanning it takes to find a site":""), rank==="iskh")}
      ${fact("Value", p.isk_m3!=null?`${fmtNum(Math.round(p.isk_m3))} <small>ISK/m³</small>`:"—", _msiteTopGrade(p.res).replace(/<\/?div[^>]*>/g,""), _MSITE_RANKS[1][2], rank==="value")}
      ${fact("Yield", p.shipYield?`${_mineM3(p.shipYield)}<small>/h</small>`:"—", p.ship?authEsc(p.ship.hull):"no ship fitted", _MSITE_RANKS[2][2], rank==="yield")}
      ${fact("Sells", sells?`${fmtISK(sells.iskDay)}<small>/day</small>`:"—", sells?(sells.thin?`<span class="msite-warn">thin market</span>`:"traded at Jita"):"no market data", _MSITE_RANKS[3][2], rank==="sells")}
      ${fact("Danger", _msiteDanger(r.danger), authEsc(r.danger.reasons.slice(0,1).join("")), r.danger.reasons.join("; "), rank==="safe")}
      ${fact("Trip", r.jumps===0?"Jita":`${r.jumps} <small>jump${r.jumps===1?"":"s"}</small>`, r.hs_jumps!=null&&r.hs_jumps!==r.jumps?`${r.hs_jumps} on a high-sec route`:(r.space==="high"&&r.hs_jumps==null?`<span class="msite-warn">via low-sec</span>`:"from Jita"), "", rank==="near")}
    </div>
    ${detail?_msiteGradeStrip(p.name, d):""}
    ${acts?`<div class="msite-acts">${acts}</div>`:""}
  </section>`;
}

// A gas pick's headline: probe for it in a region, not "mine it in X", with
// the likeliest few systems to try (each one's ⌖ sets it as a destination;
// shift-click adds a waypoint). The full plan is the resource's own view.
const _MSITE_SCAN_SHOW=3;
function _msiteScanHtml(p, ship, detail){
  const n=p.scan.length, regions=[...new Set(p.scan.map(x=>x.row.region))];
  const regTxt=regions.length<=2?regions.map(authEsc).join("</b> or <b>"):`${authEsc(regions[0])}</b> and ${regions.length-1} other regions<b>`;
  const top=p.scan.slice(0, _MSITE_SCAN_SHOW).map(x=>
    `<span class="msite-scan-sys"><b>${authEsc(x.row.name)}</b> ${_msiteSec(x.row.sec)} ${_msiteOddsChip(x.odds)} ${_msiteDestBtn(x.row)}</span>`).join(" → ");
  const found=p.scan.filter(x=>x.odds.tier==="found").length;
  return `<div class="msite-hero-title">Probe for ${_mineKindDot(p.kind)}<b>${authEsc(p.name)}</b> in <b>${regTxt}</b>${ship}</div>
    <div class="msite-hero-sub">Not a fixed place: its gas sites spawn a few at a time across ${n} system${n===1?"":"s"} in range,
      so most won't have one up. ${found?`<b>You've found ${found===1?"one":found} recently.</b> `:""}In each system, scan its Cosmic Signatures until one shows <b>Gas Site</b>.${
      p.ship?` Your ship is ${_msiteShipFar(p.shipJumps)||"somewhere"}${p.ship.place?` (${authEsc(p.ship.place)})`:""}.`:""}</div>
    <div class="msite-hero-sub msite-scan">Try first: ${top}${!detail&&n>_MSITE_SCAN_SHOW?` <span class="lg-dimval">+${n-_MSITE_SCAN_SHOW} more in the scan plan</span>`:""}</div>`;
}

// "Jita price by grade": each grade's ISK/m³, clickable for its history.
// Compact (in the options list), it drops the label and adds "Compare".
function _msiteGradeStrip(name, d, compact){
  const g=((d.grades||{})[name])||[];
  if(!g.length) return "";
  const best=_msiteBestGrade(g);
  const cmp=compact && g.filter(x=>x.type_id && x.volume).length>=2
    ? `<button class="msite-act msite-act-cmp msite-act-sm" data-res="${authEsc(name)}" data-tip="Chart every grade's Jita price per m³ over time">Compare</button>` : "";
  return `<div class="lg-dimval msite-grades ${compact?"mine-sub msite-gchips":"msite-gstrip"}">${compact?"":`<span class="msite-gstrip-l">Jita ISK/m³ by grade:</span>`}${g.map(v=>v.isk_m3==null
      ?`<span>${v.grade==="base"?"base":v.grade} —</span>`
      :`<span class="msite-gprice${v===best?" msite-gbest":""}${v.thin?" msite-thin":""}${v.moon_only?" msite-moon":""}" role="button" tabindex="0" data-tid="${v.type_id}" data-name="${authEsc(v.name)}" data-tip="${authEsc(_msiteGradeTip(v))}. Click for its Jita price history">${v.grade==="base"?"base":v.grade} ${fmtNum(Math.round(v.isk_m3))}${v.thin?"?":""}${v.mined?" ✓":""}</span>`).join("")}${cmp}</div>`;
}

function _msiteRankBar(){
  return `<div class="msite-rankbar"><span class="lg-dimval">Rank by</span><div class="stats-seg">${_MSITE_RANKS.map(([k,l,tip])=>
    `<button class="stats-seg-btn msite-rank ${MSITE.rank===k?"active":""}" data-rank="${k}" data-tip="${authEsc(tip)}">${l}</button>`).join("")}</div></div>`;
}

// The overview's ranked options, one per resource; a row opens its places.
function _msiteOptionsHtml(picks, d){
  const rk=MSITE.rank, c=k=>rk===k?" msite-rk":"", m=k=>rk===k?" ▾":"";
  const body=picks.map((p,i)=>{
    const r=p.row;
    const ship=p.ship
      ? `${authEsc(_msiteShipLabel(p.ship))}<div class="lg-dimval mine-sub">${_msiteShipFar(p.shipJumps)||authEsc(p.ship.place||"")}</div>`
      : (d.fleet_known?`<span class="msite-warn" data-tip="${authEsc(`Needs ${((d.how||{})[p.res.need]||{}).short||"a mining laser"}`)}">None fitted</span>`:"—");
    const src=p.avail>0?` <span class="msite-src msite-warn" data-tip="${authEsc(((d.where||{})[p.source])||"")}">${_MSITE_SRC_SHORT[p.source]}</span>`:"";
    return `<tr class="msite-pick" data-res="${authEsc(p.name)}" data-tip="Every place in range with ${authEsc(p.name)}">
      <td class="num msite-rkn">${i+1}</td>
      <td class="lg-item msite-ores">${_msiteResName(p.res)}${p.res.mined?` <span class="msite-mined">✓</span>`:""}${src}${_msiteGradeStrip(p.name, d, true)}</td>
      <td class="lg-item${c("near")}">${p.scan
        ? `<b>${authEsc(r.region)}</b> <span class="lg-dimval">region</span><div class="lg-dimval mine-sub" data-tip="${authEsc(`Gas sites spawn a few at a time anywhere in its regions: probe system by system, likeliest first. Click for the scan plan`)}">try ${authEsc(r.name)} ${_msiteSec(r.sec)} ${_msiteOddsChip(p.scan[0].odds)} ${_msiteDestBtn(r)} · ${_msiteTrip(r)}</div><button class="msite-act msite-act-sm msite-pick msite-plan-btn" data-res="${authEsc(p.name)}" data-tip="Every system that can have it, likeliest first, where you log what you scan">Scan plan: ${p.scan.length} system${p.scan.length===1?"":"s"} →</button>`
        : `<b>${authEsc(r.name)}</b> ${_msiteSec(r.sec)} ${_msiteDestBtn(r)}<div class="lg-dimval mine-sub">${_msiteTrip(r)} · <span data-tip="${authEsc(((d.where||{})[p.source])||"")}">${_MSITE_SRC_SHORT[p.source]||authEsc(p.source)}</span>${p.places>1?` · +${p.places-1} more`:""}</div>`}</td>
      <td class="lg-item">${ship}</td>
      <td class="num${c("iskh")}">${p.iskh!=null?`<b>${fmtISK(p.iskh)}</b>${p.basis==="fit"?`<div class="lg-dimval mine-sub">${p.scan?"from fit, harvesting":"from fit"}</div>`:""}`:"—"}</td>
      <td class="num${c("value")}">${p.isk_m3!=null?fmtNum(Math.round(p.isk_m3)):"—"}</td>
      <td class="num${c("yield")}">${p.shipYield?`${_mineM3(p.shipYield)}/h`:"—"}</td>
      <td class="num${c("sells")}">${p.sells?`${fmtISK(p.sells.iskDay)}${p.sells.thin?` <span class="msite-warn">thin</span>`:""}`:"—"}</td>
      <td class="${c("safe").trim()}">${_msiteDanger(r.danger)}</td>
    </tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Your options</span>
      <span class="stats-card-note">one row per resource, at its best place within ${d.jumps} jump${d.jumps===1?"":"s"} of ${authEsc(d.origin.name)}. Click one for every place that has it.</span></div>
    <div class="stats-table-wrap"><table class="ledger-table mine-table msite-otable">
      <thead><tr><th class="num">#</th><th class="lg-item">Resource</th><th class="lg-item" data-rank="near" data-tip="A dependable place (belts, ice field) in the safest band, then the nearest. Click to rank by distance">Best place${m("near")}</th>
        <th class="lg-item" data-tip="Your ship that mines the most of it per hour as fitted">Your ship</th>
        <th class="num" data-rank="iskh" data-tip="${authEsc(_MSITE_RANKS[0][2])}">ISK/h${m("iskh")}</th><th class="num" data-rank="value" data-tip="${authEsc(_MSITE_RANKS[1][2])}">ISK/m³${m("value")}</th>
        <th class="num" data-rank="yield" data-tip="${authEsc(_MSITE_RANKS[2][2])}">Yield${m("yield")}</th><th class="num" data-rank="sells" data-tip="${authEsc(_MSITE_RANKS[3][2])}">Sells / day${m("sells")}</th>
        <th data-rank="safe" data-tip="Click to rank by safety">Danger${m("safe")}</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

// A place in the resource view: where in the system it is, your ship, what
// else is there.
function _msiteRow(r, chosen){
  const res=r.resources||[];
  const main=res.find(x=>x.name===chosen);
  const others=res.filter(x=>x!==main);
  const where=((MSITE.data||{}).where)||{};
  const mainHtml=main?`<div class="msite-where" data-tip="${authEsc(where[main.source]||"")}">Found ${_MSITE_WHERE[main.source]||authEsc(main.source)}
      ${main.mined?`<span class="msite-mined" data-tip="You mined ${fmtNum(main.mined.units)} units here (last ${authEsc(main.mined.last)})">✓ you mined it here ${authEsc(main.mined.last.slice(5))}</span>`:""}</div>
      ${main.hazard?`<div class="mine-sub msite-warn" data-tip="${authEsc(main.hazard)}">Unstable clouds: they can explode</div>`:""}
      ${_msiteNeedHtml(main)}`:"—";
  const groups={};
  others.forEach(x=>(groups[x.source]=groups[x.source]||[]).push(x));
  const otherHtml=others.length?`<div class="lg-dimval mine-sub msite-also">Also here: ${["belt","ice","anomaly","gas","rare","mined"].filter(k=>groups[k]).map(k=>
      `<span data-tip="${authEsc(where[k]||"")}"><i>${_MSITE_GROUP[k]}</i> ${groups[k].map(x=>authEsc(x.name)+(x.mined?" ✓":"")).join(", ")}</span>`).join(" · ")}</div>`:"";
  const act=[];
  if(r.miner_losses) act.push(`<span class="msite-warn">${r.miner_losses} miner${r.miner_losses>1?"s":""} killed</span>`);
  if(r.npc_losses) act.push(`${r.npc_losses} lost to rats`);
  if(r.kills_24h) act.push(`${r.kills_24h} kills/24h`);
  if(r.jumps_per_hour!=null) act.push(`${Math.round(r.jumps_per_hour)} jumps/h`);
  if(r.fw) act.push(`<span data-tip="Faction Warfare system: war targets roam here">FW</span>`);
  return `<tr>
    <td class="lg-item"><b>${authEsc(r.name)}</b> ${_msiteDestBtn(r)}<div class="lg-dimval mine-sub">${authEsc(r.region)}</div></td>
    <td class="num">${_msiteSec(r.sec)}</td>
    <td class="num">${_msiteTrip(r).replace(/^in Jita$/,"0").replace(/ jumps?/,"")}</td>
    <td class="lg-item msite-res">${mainHtml}${otherHtml}</td>
    <td>${_msiteDanger(r.danger)}</td>
    <td class="lg-item mine-why">${authEsc(r.danger.reasons.join("; "))}${act.length?`<div class="lg-dimval mine-sub">${act.join(" · ")}</div>`:""}</td>
  </tr>`;
}

// The best-paying grade of a resource, under its base ISK/m³.
function _msiteTopGrade(res){
  const g=res && (((MSITE.data||{}).grades)||{})[res.name];
  if(!g || g.length<2) return "";
  const top=_msiteBestGrade(g);
  if(!top || top.grade==="base") return "";
  return `<div class="lg-dimval mine-sub" data-tip="${authEsc(top.name)} trades for more per m³; belts mix grades, so mine the best rock you can see">${top.grade}: ${fmtNum(Math.round(top.isk_m3))}</div>`;
}
// The grade that pays most per m³ among those with a real market (thin ones
// only if nothing else trades). Moon-only grades never count: you won't find
// that rock in a belt.
function _msiteBestGrade(g){
  const priced=(g||[]).filter(x=>x.isk_m3!=null && !x.moon_only);
  const liquid=priced.filter(x=>!x.thin);
  return (liquid.length?liquid:priced).sort((a,b)=>b.isk_m3-a.isk_m3)[0];
}

// The scan plan for one gas: every system that can have it, likeliest first,
// with why, and where you log what you found (a pasted probe-scanner result
// or a quick verdict). Logs are per system, shared by your characters.
function _msitePlanHtml(p, d, hidden){
  const scans=d.scans||{}, now=_msiteNow();
  const sel=MSITE.scanSys && p.scan.some(x=>String(x.row.system_id)===String(MSITE.scanSys)) ? String(MSITE.scanSys) : String(p.scan[0].row.system_id);
  const opts=p.scan.map(x=>`<option value="${x.row.system_id}" ${String(x.row.system_id)===sel?"selected":""}>${authEsc(x.row.name)}</option>`).join("");
  const log=`<div class="msite-log">
      <label>Scanned <select id="msite-scan-sys">${opts}</select></label>
      <textarea id="msite-scan-text" rows="3" placeholder="Paste the probe scanner here: in game, click a result, Ctrl+A, Ctrl+C. Signatures under 25% count as not identified yet."></textarea>
      <button class="msite-act" id="msite-scan-save" data-res="${authEsc(p.name)}">Save scan</button>
    </div>`;
  const body=p.scan.map((x,i)=>{
    const r=x.row, e=scans[String(r.system_id)];
    const mine=e?`<div class="lg-dimval mine-sub">${e.verdict==="gas"?"gas site":e.verdict==="partial"?"partly scanned":"no gas"} · ${_msiteAgo(now-e.at)}
        <button class="msite-act msite-act-sm msite-scan-q" data-sys="${r.system_id}" data-v="clear" data-tip="Forget this scan">✕</button></div>`:"";
    return `<tr class="msite-plan-${x.odds.tier}">
      <td class="num">${i+1}</td>
      <td class="lg-item"><b>${authEsc(r.name)}</b> ${_msiteSec(r.sec)} ${_msiteDestBtn(r)}<div class="lg-dimval mine-sub">${authEsc(r.region)}</div></td>
      <td class="num">${r.jumps}</td>
      <td class="lg-item">${_msiteOddsChip(x.odds)}<div class="lg-dimval mine-sub">${authEsc(x.odds.reasons.join("; "))}</div></td>
      <td>${_msiteDanger(r.danger)}</td>
      <td class="lg-item msite-scan-cell">
        <button class="msite-act msite-act-sm msite-scan-q" data-sys="${r.system_id}" data-v="none" data-res="${authEsc(p.name)}" data-tip="You scanned it: no gas site. It drops to the bottom for two days">No gas</button>
        <button class="msite-act msite-act-sm msite-scan-q" data-sys="${r.system_id}" data-v="gas" data-res="${authEsc(p.name)}" data-tip="You found a ${authEsc(p.name)} site here. It goes to the top for a week">Gas here</button>
        <button class="msite-act msite-act-sm msite-scan-paste" data-sys="${r.system_id}" data-tip="Paste this system's probe scanner results">Paste…</button>${mine}</td>
    </tr>`;}).join("");
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Scan plan: ${p.scan.length} system${p.scan.length===1?"":"s"} that can have ${authEsc(p.name)}</span>
      <span class="stats-card-note">likeliest first: what you've found or checked, then low/null-sec, quiet systems and dead ends, then distance. Odds are a judgement, not a measurement: nothing public tracks gas sites.</span></div>
    ${_msiteHiddenNote(hidden)}${log}
    <div class="stats-table-wrap"><table class="ledger-table mine-table msite-table msite-plan">
      <thead><tr><th class="num">#</th><th class="lg-item">System</th><th class="num">Jumps</th><th class="lg-item">Odds</th><th>Danger</th><th class="lg-item">Your scan</th></tr></thead>
      <tbody>${body}</tbody></table></div></section>`;
}

// The danger filter drops systems from the plan, and low-sec never rates
// below "Stay alert", so a safe-only filter hides exactly the likelier half.
function _msiteHiddenNote(hidden){
  if(!hidden || !hidden.length) return "";
  const low=hidden.filter(r=>r.space!=="high").length;
  return `<div class="msite-warn msite-hero-note">${hidden.length} more system${hidden.length===1?"":"s"} that can have it ${hidden.length===1?"is":"are"} hidden by your danger filter${
    low?`, ${low} of them in low or null-sec, where gas is more common (low-sec rates "Stay alert" at best)`:""}.
    <button class="secondary msite-dg-all">Show all</button></div>`;
}

// Log a scan: a paste (text) or a quick verdict (none / gas / clear).
async function msiteLogScan(payload){
  try{
    const r=await fetch("/api/mining/scan",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok || d.error) throw new Error(d.error||("HTTP "+r.status));
    if(MSITE.data) MSITE.data.scans=d.scans||{};
    const e=d.entry;
    showToast(!e?"Scan forgotten":e.verdict==="gas"?`Gas site logged${(e.gas||[]).map(g=>g.site?`: ${g.site}${g.gas?` (${g.gas})`:""}`:"").join("")}`
      :e.verdict==="partial"?`Logged: ${e.unresolved} signature${e.unresolved===1?"":"s"} not identified yet`:"Logged: no gas site", 3000);
    renderMineSites();
    return true;
  }catch(err){
    showToast(String((err&&err.message)||err), 6000);
    return false;
  }
}

// Open one resource's places, safest first.
function _msiteOpen(name){
  MSITE.resource=name; MSITE.sort="danger"; MSITE.dir=1;
  _msiteSave(); msiteLoad(); _msiteToTop();
}
// Back to the overview.
function _msiteBack(){
  MSITE.resource="";
  _msiteSave(); msiteLoad(); _msiteToTop();
}
function _msiteToTop(){
  const top=$("#mine-body"); if(top && top.scrollIntoView) top.scrollIntoView({block:"start", behavior:"smooth"});
}

// The price history of one grade at Jita (The Forge), in the shared modal.
const _MSITE_JITA_REGION=10000002;
function _msiteOpenGradeHistory(el){
  const typeId=parseInt(el.dataset.tid,10);
  if(!typeId || typeof openPriceHistory!=="function") return;
  openPriceHistory({typeId, regionId:_MSITE_JITA_REGION, name:el.dataset.name||"", hub:"Jita"});
}

function _msiteGradeTip(v){
  const per=v.units_per_day?`${fmtNum(Math.round(v.units_per_day))} units/day`:"no trades";
  const basis=v.basis==="traded"?"average traded price over 14 days":"lowest sell order (nothing traded)";
  return (v.moon_only?`Moon fields only: ${v.grade}-Grade ore spawns only in the asteroid fields a corporation's refinery cracks off a moon, never in belts or ore sites. Shown for its price, not as a rock to look for. `:"")+
    `${v.name}: ${fmtNum(Math.round(v.isk_m3))} ISK/m³, ${basis}, ${per}`+
    (v.thin?". Thin market: hard to sell much at this price":"")+(v.mined?". You've mined this grade":"");
}

// When EVE last reported the fits we're reading, and when it will next: the
// assets API is cached for up to an hour, so a ship refitted just now still
// shows its old fit until then.
function _msiteFitsAge(d){
  const f=(d.fleet||[]).filter(s=>s.as_of);
  if(!f.length) return "Fits are as EVE last reported them (it updates up to an hour after a change).";
  const t=x=>new Date(x*1000).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"});
  const asOf=Math.min(...f.map(s=>s.as_of));
  const nxt=f.map(s=>s.next).filter(Boolean);
  const due=nxt.length?Math.max(...nxt):null;
  return `Fits as EVE reported them at ${t(asOf)}`+
    (due && due*1000>Date.now()?`; next update by ${t(due)}`:"")+
    `. EVE refreshes this up to an hour after you refit.`;
}

function renderMineSites(){
  const body=$("#mine-body"); if(!body) return;
  _mineDestroyChart();
  const d=MSITE.data;
  const head=`<div class="stats-head">
      <div class="stats-head-title">Where to mine
        <span class="stats-head-sub">what to mine near Jita, where, and with which of your ships</span></div>
      <button id="msite-refresh" class="secondary mine-refresh" ${MSITE.loading?"disabled":""}
        data-tip="Check locations, prices, ships and danger again. EVE and killboard cache times still apply."><span class="mine-refresh-icon" aria-hidden="true">&#8635;</span> ${MSITE.loading?"Refreshing…":"Refresh"}</button>
    </div>`;
  const ctrls=_msiteControls(d);
  const status=_mineLoadStatus(MSITE, true);
  if(!d){ body.innerHTML=head+ctrls+status; return; }

  const all=d.rows||[];
  const sel=MSITE.danger.filter(k=>(d.levels||[]).some(l=>l.key===k));
  const shown=sel.length?all.filter(r=>sel.includes(r.danger.level)):all;
  const count={}; all.forEach(r=>count[r.danger.level]=(count[r.danger.level]||0)+1);
  const chosen=d.resource||"";
  const legend=`<div class="msite-legend"><span class="lg-dimval">Danger</span>${(d.levels||[]).map(l=>{
      const on=sel.includes(l.key);
      return `<button class="msite-dg msite-dg-${l.key} msite-dgf ${sel.length?(on?"on":"off"):""}" data-lv="${l.key}"
        data-tip="${on?"Hide":"Show only"} ${authEsc(l.label)} systems${sel.length&&!on?" (adds to the selection)":""}">${authEsc(l.label)} <b>${count[l.key]||0}</b></button>`;}).join("")}
      ${sel.length?`<button class="secondary msite-dg-all">Show all</button>`:""}
      <span class="lg-dimval msite-how" data-tip="Security sets the floor (0.5 high-sec is where gankers work; low and null have no CONCORD). Mining ships killed in the system over the last 7 days (zKillboard) weigh the most; next-door miner kills, ship kills in the last 24h and, outside high-sec, traffic add to it.">How it's scored</span></div>`;
  const note=`<div class="lg-dimval msite-note">What each system holds is predicted from EVE University's spawn rules
      (belts by security and empire, the empire ice-field list, Agency ore sites, each booster gas's regions); the Agency itself has no API, so check it in game
      for live sites. Gas sites are signatures: a region's gas can be in any of its systems, so probe for it. ✓ = you've mined it there.
      Moon ore and wormhole gas show only where your ledger has them.</div>`;
  const empty=`<div class="sum-empty-note">Nothing within ${d.jumps} jumps matches${chosen?` for ${authEsc(chosen)}`:""}. Try more jumps, another security band${sel.length?" or more danger levels":""}.</div>`;
  const top=head+ctrls+status+_msiteStatus(d);

  if(!chosen){
    const picks=_msitePicks(d, shown, MSITE.rank);
    body.innerHTML=top+legend+_msiteRankBar()+(picks.length
      ? _msiteHeroHtml(picks[0], d, _MSITE_RANK_WHY[MSITE.rank]||_MSITE_RANK_WHY.iskh, false)+_msiteOptionsHtml(picks, d)
      : empty)+note;
    return;
  }

  const rows=_msiteSort(shown);
  const first=rows[0], res=first && (first.resources||[]).find(x=>x.name===chosen);
  let p=res?_msitePick(first, res, d):null;
  if(p){ p.places=rows.length; p=_msiteScanList(p, rows, d); }
  if(p && p.scan){
    // A background refresh mustn't wipe a scan you're halfway through pasting.
    const byId=id=>(typeof document.getElementById==="function")?document.getElementById(id):null;
    const was=byId("msite-scan-text"), kept=was?was.value:"";
    const hidden=all.filter(r=>!shown.includes(r) && (r.resources||[]).some(x=>x.name===chosen));
    body.innerHTML=top+legend+_msiteHeroHtml(p, d, "the likeliest system to have it", true)+_msitePlanHtml(p, d, hidden)+note;
    const now_=kept?byId("msite-scan-text"):null;
    if(now_) now_.value=kept;
    return;
  }
  const why=MSITE.sort==="danger"&&MSITE.dir===1?"the safest place with it":MSITE.sort==="jumps"&&MSITE.dir===1?"the closest place with it":"first in the list below";
  const th=(k,l,cls,tip)=>`<th class="${cls||""}" data-sort="${k}"${tip?` data-tip="${authEsc(tip)}"`:""}>${l}${MSITE.sort===k?(MSITE.dir<0?" ▾":" ▴"):""}</th>`;
  const seg=[["danger","Safest"],["jumps","Closest"]].map(([k,l])=>
    `<button class="stats-seg-btn msite-dsort ${MSITE.sort===k&&MSITE.dir===1?"active":""}" data-sort="${k}">${l}</button>`).join("");
  const table=rows.length?`<div class="stats-table-wrap"><table class="ledger-table mine-table msite-table">
      <thead><tr>
        ${th("name","System","lg-item")}
        ${th("sec","Sec","num")}
        ${th("jumps","Jumps","num","Gate jumps from Jita on the shortest route")}
        <th class="lg-item" data-tip="Where in the system it is, and your best ship for it">Where · your ship</th>
        ${th("danger","Danger","","0–100, from security, recent mining-ship losses, kills and traffic")}
        <th class="lg-item">Why</th>
      </tr></thead>
      <tbody>${rows.map(r=>_msiteRow(r, chosen)).join("")}</tbody></table></div>`:"";
  body.innerHTML=top+legend+(p?_msiteHeroHtml(p, d, why, true):"")+(rows.length
    ? `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">${rows.length} place${rows.length===1?"":"s"} with ${authEsc(chosen)} within ${d.jumps} jump${d.jumps===1?"":"s"} of ${authEsc(d.origin.name)}</span>
        <div class="stats-seg">${seg}</div></div>${table}</section>`
    : empty)+note;
}

(function wireMineSites(){
  const body=$("#mine-body"); if(!body) return;
  body.addEventListener("keydown", e=>{
    if(MINE.view!=="sites" || (e.key!=="Enter" && e.key!==" ")) return;
    const gp=e.target.closest&&e.target.closest(".msite-gprice");
    if(gp){ e.preventDefault(); _msiteOpenGradeHistory(gp); }
  });
  body.addEventListener("change", e=>{
    if(MINE.view!=="sites") return;
    const id=e.target.id;
    if(id==="msite-resource"){
      if(!e.target.value){ _msiteBack(); return; }
      _msiteOpen(e.target.value);
    }
    else if(id==="msite-scan-sys"){ MSITE.scanSys=e.target.value; }
    else if(id==="msite-pilot"){ MSITE.pilot=e.target.value; _msiteSave(); }
    else if(id==="msite-jumps"){ MSITE.jumps=parseInt(e.target.value,10)||5; _msiteSave(); msiteLoad(); }
  });
  body.addEventListener("click", e=>{
    if(MINE.view!=="sites") return;
    const at=sel=>e.target.closest&&e.target.closest(sel);
    if(at("#msite-refresh")){ msiteLoad(); return; }
    // Before the row: an options row opens its resource when clicked.
    const dest=at(".msite-dest");
    if(dest){ e.preventDefault(); e.stopPropagation(); msiteSetDest(dest, e.shiftKey); return; }
    if(at("#msite-relogin")){ if(typeof doLogin==="function") doLogin(); return; }
    const lv=at(".msite-dgf");
    if(lv){
      const k=lv.dataset.lv;
      MSITE.danger=MSITE.danger.includes(k)?MSITE.danger.filter(x=>x!==k):MSITE.danger.concat([k]);
      _msiteSave(); renderMineSites(); return;
    }
    if(at(".msite-dg-all")){ MSITE.danger=[]; _msiteSave(); renderMineSites(); return; }
    const rk=at(".msite-rank")||at(".msite-otable th[data-rank]");
    if(rk){ MSITE.rank=rk.dataset.rank; _msiteSave(); renderMineSites(); return; }
    const ds=at(".msite-dsort");
    if(ds){ MSITE.sort=ds.dataset.sort; MSITE.dir=1; _msiteSave(); renderMineSites(); return; }
    // A grade's price opens its Jita history (checked before the row, which
    // would otherwise open the resource).
    const gp=at(".msite-gprice");
    if(gp){ _msiteOpenGradeHistory(gp); return; }
    const cmp=at(".msite-act-cmp");
    if(cmp){ msiteCompareGrades(cmp.dataset.res); return; }
    const sq=at(".msite-scan-q");
    if(sq){ msiteLogScan({system_id:sq.dataset.sys, verdict:sq.dataset.v, resource:sq.dataset.res||""}); return; }
    const sp_=at(".msite-scan-paste");
    if(sp_){
      MSITE.scanSys=sp_.dataset.sys;
      const s_=document.getElementById("msite-scan-sys"), t_=document.getElementById("msite-scan-text");
      if(s_) s_.value=sp_.dataset.sys;
      if(t_){ t_.focus(); if(t_.scrollIntoView) t_.scrollIntoView({block:"center"}); }
      return;
    }
    if(at("#msite-scan-save")){
      const s_=document.getElementById("msite-scan-sys"), t_=document.getElementById("msite-scan-text");
      const text=t_?t_.value:"";
      if(!text.trim()){ showToast("Paste the probe scanner results first", 4000); return; }
      MSITE.scanSys=s_?s_.value:"";
      msiteLogScan({system_id:MSITE.scanSys, text});
      return;
    }
    const pick=at(".msite-pick");
    if(pick){ _msiteOpen(pick.dataset.res); return; }
    if(at("#msite-back")){ _msiteBack(); return; }
    const sp=at(".msite-space");
    if(sp){
      const s=sp.dataset.s, on=MSITE.spaces.includes(s);
      if(on && MSITE.spaces.length===1) return;          // keep at least one band
      MSITE.spaces=on?MSITE.spaces.filter(x=>x!==s):MSITE.spaces.concat([s]);
      _msiteSave(); msiteLoad(); return;
    }
    const th=at(".msite-table th[data-sort]");
    if(th){
      const col=th.dataset.sort;
      if(MSITE.sort===col) MSITE.dir*=-1; else { MSITE.sort=col; MSITE.dir=(col==="name"||col==="jumps"||col==="danger")?1:-1; }
      _msiteSave(); renderMineSites();
    }
  });
})();

// ── Compare grades ──────────────────────────────────────────────────────────
// Every grade of one resource on a single chart at Jita, so a grade that pays
// more or less than the rest stands apart as its own line rather than as one
// 14-day number. Priced per m³ (what a hold of it is worth) or per unit (the
// price on the market), the user's pick. Uses the same /api/history as the price-history
// popup; a grade's name in the table opens that popup for it.

const _MG_DAY=86400000;
const _MG_RANGES=[["30","1M"],["90","3M"],["180","6M"],["365","1Y"]];
// Stable per-grade ink (base, II, III, IV, …), readable on the dark panel.
const _MG_INK=["#5aa9e6","#d9a520","#b085f5","#66bb6a","#e06c6c","#c8d8e8"];
const MG={open:false, fam:"", grades:[], hist:{}, range:"90", smooth:true, thin:false,
          unit:"m3", off:new Set(), seq:0, chart:null};
const _MG_UNITS=[["m3","Per m³"],["unit","Per unit"]];
// What a grade's ISK price is divided by: its m³ per unit, or 1 per unit.
function _mgDiv(x){ return MG.unit==="unit"?1:x.volume; }
function _mgUnitLabel(){ return MG.unit==="unit"?"ISK/unit":"ISK/m³"; }
// Per-unit prices can be a few ISK, so small figures keep their decimals.
function _mgNum(v){
  if(v==null || !isFinite(v)) return "—";
  const a=Math.abs(v);
  if(a>=100) return fmtNum(v);
  const d=a>=10?1:2;
  return v.toLocaleString(undefined, {minimumFractionDigits:d, maximumFractionDigits:d});
}

function _mgT(date){ return Date.parse(date+"T00:00:00Z"); }

// Volume-weighted average price of some history rows (null if nothing traded).
function _mgVwap(rows){
  const u=rows.reduce((a,r)=>a+(r.volume||0),0);
  return u ? rows.reduce((a,r)=>a+r.average*(r.volume||0),0)/u : null;
}

// One grade's figures in ISK/m³: its last traded day, and the 14 / 90 / 365-day
// averages counted the way the page counts its 14-day figure (the last N traded
// days, volume-weighted), plus units a day over the last 14.
function _mgStats(hist, vol){
  if(!hist || !hist.length || !vol) return null;
  const last=hist[hist.length-1];
  const w=n=>{ const v=_mgVwap(hist.slice(-n)); return v==null?null:v/vol; };
  return {last:last.average/vol, lastDate:last.date, d14:w(14), d90:w(90), d365:w(365),
          perDay:hist.slice(-14).reduce((a,r)=>a+(r.volume||0),0)/14};
}

// [t, ISK per m³ or per unit (vol = the divisor)] points from `days` before `end` on. Smoothed, each point is the
// trailing 7-day volume-weighted average, so one odd day can't dominate.
function _mgSeries(hist, vol, end, days, smooth){
  const from=end-days*_MG_DAY, out=[];
  let lo=0, pv=0, u=0;
  hist.forEach(r=>{
    const t=_mgT(r.date);
    if(smooth){
      pv+=r.average*(r.volume||0); u+=r.volume||0;
      while(_mgT(hist[lo].date)<=t-7*_MG_DAY){
        pv-=hist[lo].average*(hist[lo].volume||0); u-=hist[lo].volume||0; lo++;
      }
    }
    if(t<from) return;
    const p=smooth && u>0 ? pv/u : r.average;
    out.push([t, Math.round(p/vol*100)/100]);
  });
  return out;
}

// Every grade on the same days, so the shared tooltip reads them all at the
// hovered day (and the chart has one x to look up per move, not one per
// grade). A grade with no trade that day shows its last smoothed value, which
// is still its trailing 7-day average; unsmoothed, the day is a gap.
function _mgAlign(data, smooth){
  const xs=[...new Set(data.flatMap(s=>s.map(p=>p[0])))].sort((a,b)=>a-b);
  return data.map(s=>{
    const at=new Map(s), first=s.length?s[0][0]:Infinity, last=s.length?s[s.length-1][0]:-Infinity;
    let prev=null;
    return xs.map(t=>{
      if(at.has(t)){ prev=at.get(t); return [t, prev]; }
      return [t, smooth && t>first && t<last ? prev : null];
    });
  });
}

// Y range for the chart. A few odd trades (2,499 ISK days between 250 ones) can
// tower over every other line, so the top sits a margin above the 95th
// percentile of what's drawn; anything higher runs off the chart (the tooltip
// still reads it) and `clipped` says so.
function _mgDomain(series){
  const vals=series.flatMap(s=>s.map(p=>p[1])).filter(v=>v!=null && isFinite(v)).sort((a,b)=>a-b);
  if(!vals.length) return {lo:0, hi:1, ticks:1, clipped:false};
  const max=vals[vals.length-1], p95=vals[Math.floor((vals.length-1)*0.95)];
  const cap=p95*1.5, clipped=max>cap;
  const top=clipped?cap:max, lo=vals[0];
  const pad=Math.max((top-lo)*0.06, top*0.01);
  const a=Math.max(0, lo-pad), b=top+pad;
  // Round to a 1 / 2 / 5 × 10ⁿ step so the axis reads 100, 200, … not 733.
  const raw=(b-a)/5, mag=Math.pow(10, Math.floor(Math.log10(raw)));
  const step=[1,2,5,10].map(m=>m*mag).find(x=>x>=raw);
  const nlo=Math.floor(a/step)*step, nhi=Math.ceil(b/step)*step;
  return {lo:nlo, hi:nhi, ticks:Math.round((nhi-nlo)/step), clipped};
}

function _mgEnsureModal(){
  let m=document.getElementById("mgModal");
  if(m) return m;
  m=document.createElement("div");
  m.id="mgModal"; m.className="hidden";
  m.innerHTML=`<div class="ph-box" role="dialog" aria-modal="true" aria-labelledby="mgTitle">
    <div class="ph-head">
      <div class="ph-title"><h3 id="mgTitle"></h3><span class="ph-sub" id="mgSub">Jita · price per m³ by grade</span></div>
      <span class="close" id="mgClose" title="Close (Esc)">✕</span>
    </div>
    <div class="ph-ctl" id="mgCtl"></div>
    <div class="ph-body" id="mgBody"></div>
    <div class="ph-foot"><span id="mgFootUnit">Daily average traded price at Jita (ESI market history for The Forge) ÷ m³ per unit.</span> Smoothing is a trailing 7-day volume-weighted average. Thin markets are hidden at first: a handful of trades can put them anywhere. Click a grade's name for its full price history.</div>
  </div>`;
  document.body.appendChild(m);
  m.addEventListener("click", e=>{
    if(e.target===m){ msiteCloseCompare(); return; }
    const leg=e.target.closest&&e.target.closest(".mg-leg");
    if(leg){
      const t=parseInt(leg.dataset.tid,10);
      MG.off.has(t)?MG.off.delete(t):MG.off.add(t);
      _mgRender(); return;
    }
    const g=e.target.closest&&e.target.closest(".mg-gname");
    if(g && typeof openPriceHistory==="function")
      openPriceHistory({typeId:parseInt(g.dataset.tid,10), regionId:_MSITE_JITA_REGION, name:g.dataset.name, hub:"Jita"});
  });
  m.querySelector("#mgClose").onclick=msiteCloseCompare;
  // Capture, so with the single-grade popup open on top, Esc closes only that.
  document.addEventListener("keydown", e=>{
    if(e.key!=="Escape" || !MG.open) return;
    if(typeof PH!=="undefined" && PH.open) return;
    msiteCloseCompare();
  }, true);
  return m;
}

async function msiteCompareGrades(fam){
  const grades=((((MSITE.data||{}).grades)||{})[fam]||[]).filter(x=>x.type_id && x.volume);
  if(grades.length<2) return;
  const m=_mgEnsureModal();
  const seq=++MG.seq;
  const unit=typeof getPref==="function"?getPref("mine_grade_unit", "m3"):"m3";
  Object.assign(MG, {open:true, fam, grades, hist:{}, off:new Set(),
    unit:_MG_UNITS.some(u=>u[0]===unit)?unit:"m3",
    thin:!grades.some(x=>!x.thin)});          // show thin ones only if that's all there is
  m.querySelector("#mgTitle").textContent=`${fam}: grades compared`;
  m.querySelector("#mgCtl").innerHTML="";
  _mgDestroy();
  m.querySelector("#mgBody").innerHTML=`<div class="ph-empty">Loading market history for ${grades.length} grades…</div>`;
  m.classList.remove("hidden");
  const got=await Promise.all(grades.map(x=>
    fetch(`/api/history?type_id=${x.type_id}&region_id=${_MSITE_JITA_REGION}`)
      .then(r=>r.json()).then(d=>(d.history||[]).filter(h=>h && h.date && h.average>0))
      .catch(()=>null)));
  if(seq!==MG.seq || !MG.open) return;
  grades.forEach((x,i)=>{ MG.hist[x.type_id]=got[i]; });
  if(got.every(h=>h===null)){
    m.querySelector("#mgBody").innerHTML=`<div class="ph-empty">Couldn't load market history. Try again in a moment.</div>`;
    return;
  }
  _mgRender();
}

function msiteCloseCompare(){
  MG.open=false; MG.seq++;
  _mgDestroy();
  const m=document.getElementById("mgModal");
  if(m) m.classList.add("hidden");
}

function _mgDestroy(){ if(MG.chart){ try{ MG.chart.destroy(); }catch(_){} MG.chart=null; } }

function _mgRender(){
  const ctl=document.getElementById("mgCtl"); if(!ctl) return;
  const nThin=MG.grades.filter(x=>x.thin).length;
  const sub=document.getElementById("mgSub");
  if(sub) sub.textContent=`Jita · price per ${MG.unit==="unit"?"unit":"m³"} by grade`;
  const foot=document.getElementById("mgFootUnit");
  if(foot) foot.textContent=MG.unit==="unit"
    ? "Daily average traded price at Jita (ESI market history for The Forge), per unit: the price you list at."
    : "Daily average traded price at Jita (ESI market history for The Forge) ÷ m³ per unit: what a hold of it is worth.";
  ctl.innerHTML=`
    <span class="ph-ctl-grp"><span class="ph-ctl-lbl">Range</span><span class="ph-seg" data-seg="range">${
      _MG_RANGES.map(([k,l])=>`<button data-v="${k}" class="${k===MG.range?"on":""}">${l}</button>`).join("")}</span></span>
    <span class="ph-ctl-grp"><span class="ph-ctl-lbl">Price</span><span class="ph-seg" data-seg="unit">${
      _MG_UNITS.map(([k,l])=>`<button data-v="${k}" class="${k===MG.unit?"on":""}" data-tip="${k==="unit"?"ISK per unit: the price on the market":"ISK per m³: what each m³ of your hold is worth, so grades and ores compare fairly"}">${l}</button>`).join("")}</span></span>
    <span class="ph-ctl-grp"><span class="ph-ctl-lbl">Show</span>
      <button class="ph-tog${MG.smooth?" on":""}" data-tog="smooth" data-tip="Trailing 7-day volume-weighted average instead of each day's price">7-day smoothing</button>
      ${nThin?`<button class="ph-tog${MG.thin?" on":""}" data-tog="thin" data-tip="Grades that trade under 5M ISK a day: their prices can be anywhere">Thin markets (${nThin})</button>`:""}
    </span>`;
  ctl.querySelectorAll('.ph-seg[data-seg="range"] button').forEach(b=>b.onclick=()=>{ MG.range=b.dataset.v; _mgRender(); });
  ctl.querySelectorAll('.ph-seg[data-seg="unit"] button').forEach(b=>b.onclick=()=>{
    MG.unit=b.dataset.v;
    if(typeof setPref==="function") setPref("mine_grade_unit", MG.unit);
    _mgRender();
  });
  ctl.querySelectorAll(".ph-tog").forEach(b=>b.onclick=()=>{ MG[b.dataset.tog]=!MG[b.dataset.tog]; _mgRender(); });
  document.getElementById("mgBody").innerHTML=_mgBodyHtml();
  _mgDraw(0);
}

// The grades in the legend (those with history, thin ones only when shown),
// each with its stable colour; `on` is false for one hidden from the legend.
function _mgLegendItems(){
  return MG.grades.map((x,i)=>({x, color:_MG_INK[i%_MG_INK.length], hist:MG.hist[x.type_id],
      on:!MG.off.has(x.type_id)}))
    .filter(s=>s.hist && s.hist.length && (MG.thin || !s.x.thin));
}
// The grades the chart draws.
function _mgShown(){ return _mgLegendItems().filter(s=>s.on); }

function _mgLabel(x){ return x.grade==="base"?"base":x.grade; }

function _mgBodyHtml(){
  const stats=MG.grades.map(x=>({x, s:_mgStats(MG.hist[x.type_id], _mgDiv(x))}));
  const base=(stats.find(r=>r.x.grade==="base")||{}).s;
  const liquid=stats.filter(r=>r.s && r.s.d14!=null && !r.x.thin);
  const best=(liquid.length?liquid:stats.filter(r=>r.s && r.s.d14!=null))
    .sort((a,b)=>b.s.d14-a.s.d14)[0];
  const n=_mgNum;
  const vsBase=s=>{
    if(!base || !base.d14 || !s || s.d14==null || s===base) return "—";
    const p=(s.d14/base.d14-1)*100;
    return `<span class="${p>0?"pos":p<0?"neg":""}">${p>0?"+":""}${p.toFixed(0)}%</span>`;
  };
  const rows=stats.map((r,i)=>`<tr class="${r===best?"mg-best":""}${r.x.thin?" msite-thin":""}">
      <td><i class="mg-sw" style="--c:${_MG_INK[i%_MG_INK.length]}"></i><button class="mg-gname" data-tid="${r.x.type_id}" data-name="${authEsc(r.x.name)}" data-tip="Full price history of ${authEsc(r.x.name)}">${authEsc(_mgLabel(r.x))}</button>${r.x.thin?" ?":""}${r.x.mined?" ✓":""}</td>
      <td class="num">${r.s?n(r.s.last):"—"}</td>
      <td class="num">${r.s?n(r.s.d14):"—"}</td>
      <td class="num">${r.s?n(r.s.d90):"—"}</td>
      <td class="num">${r.s?n(r.s.d365):"—"}</td>
      <td class="num">${r.s?vsBase(r.s):"—"}</td>
      <td class="num">${r.s?fmtNum(r.s.perDay):"no trades"}</td>
    </tr>`).join("");
  const items=_mgLegendItems();
  const legend=`<div class="ph-legend">${items.map(s=>`<button class="ph-leg mg-leg${s.on?"":" off"}" data-tid="${s.x.type_id}"
      data-tip="${s.on?"Hide":"Show"} ${authEsc(s.x.name)}"><i class="line" style="--c:${s.color}"></i>${authEsc(_mgLabel(s.x))}</button>`).join("")}
      <span class="ph-leg ph-leg-pane" id="mgClipNote"></span></div>`;
  const chart=!items.length
    ? `<div class="ph-empty">No grade with a real market has history to chart. Turn on thin markets to see the rest.</div>`
    : legend+(_mgShown().length?`<div class="ph-chart" id="mgChart"></div>`
      :`<div class="ph-empty">Every grade is hidden. Click one in the legend to show it.</div>`);
  return `${chart}
    <div class="ph-table-wrap mg-table-wrap"><table class="ph-table">
      <thead><tr><th data-tip="Prices in ${_mgUnitLabel()}">Grade · ${_mgUnitLabel()}</th><th class="num" data-tip="The last day it traded">Last day</th>
        <th class="num" data-tip="Volume-weighted average over its last 14 trading days: the figure on the page">14 days</th>
        <th class="num">90 days</th><th class="num">1 year</th>
        <th class="num" data-tip="14-day average against the base grade's">vs base</th>
        <th class="num" data-tip="Units traded a day at Jita over the last 14 days">Units/day</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

function _mgDraw(tries){
  const el=document.getElementById("mgChart");
  if(!el || typeof ApexCharts==="undefined") return;
  if(!el.clientWidth){ if(tries<30) requestAnimationFrame(()=>_mgDraw(tries+1)); return; }
  _mgDestroy();
  const shown=_mgShown();
  const end=Math.max(...shown.map(s=>_mgT(s.hist[s.hist.length-1].date)));
  const days=parseInt(MG.range,10)||90;
  const aligned=_mgAlign(shown.map(s=>_mgSeries(s.hist, _mgDiv(s.x), end, days, MG.smooth)), MG.smooth);
  const series=shown.map((s,i)=>({name:_mgLabel(s.x), data:aligned[i]}));
  const dom=_mgDomain(series.map(s=>s.data));
  const note=document.getElementById("mgClipNote");
  if(note) note.textContent=dom.clipped?`A few spikes run off the top; hover for their value`:"";
  MG.chart=new ApexCharts(el, {
    chart:{type:"line", height:320, background:"transparent", fontFamily:"inherit",
      toolbar:{show:true, tools:{download:false, selection:true, zoom:true, zoomin:true, zoomout:true, pan:true, reset:true}},
      zoom:{enabled:true, type:"x"}, animations:{enabled:false}},
    theme:{mode:"dark"},
    series, colors:shown.map(s=>s.color),
    stroke:{width:2, curve:"straight"}, markers:{size:0, hover:{size:4}},
    xaxis:{type:"datetime", labels:{datetimeUTC:true, style:{colors:"#5a7a95", fontSize:"10px"}},
      axisBorder:{color:"#1f3044"}, axisTicks:{color:"#1f3044"}, tooltip:{enabled:false}},
    yaxis:{min:dom.lo, max:dom.hi, tickAmount:dom.ticks, labels:{minWidth:56, style:{colors:"#5a7a95", fontSize:"10px"}, formatter:_mgNum},
      title:{text:_mgUnitLabel(), style:{color:"#5a7a95", fontSize:"10px", fontWeight:400}}},
    grid:{borderColor:"#1f3044", strokeDashArray:3},
    dataLabels:{enabled:false}, legend:{show:false},
    tooltip:{theme:"dark", shared:true, intersect:false, x:{format:"dd MMM yyyy"},
      y:{formatter:v=>v==null?"—":`${_mgNum(v)} ${_mgUnitLabel()}`}},
  });
  MG.chart.render();
}
