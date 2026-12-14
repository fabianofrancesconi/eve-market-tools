// Mining tab → "Locations": where to mine a resource near Jita, what it
// pays at your measured pace, and how dangerous each system is.
//
// The server predicts what each system holds from the published spawn rules
// (the Agency has no API), overrides that with what you've actually mined there,
// and rates danger from security, zKillboard mining-ship losses (7 days) and
// ESI's hourly kill / jump counts.

let MSITE = { data:null, loading:false, seq:0, err:null, resource:"", jumps:5,
              spaces:["high","low","null"], danger:[], sort:"isk", dir:-1, timer:null };

const _MSITE_KIND={ore:"ore", ice:"ice", gas:"gas", moon:"moon ore"};
const _MSITE_SAVED=["resource","jumps","spaces","danger","sort","dir"];
const _MSITE_LEVELS=["afk","low","alert","danger","extreme"];
// Where in the system you find it, in plain words (the server's WHERE text is
// the longer tooltip).
const _MSITE_WHERE={belt:"in the asteroid belts", anomaly:"in Agency ore sites, when one is up",
  rare:"in a rare Agency ore site (often not up)", ice:"in the ice field (an Agency anomaly)",
  mined:"where you mined it before"};
const _MSITE_GROUP={belt:"belts", anomaly:"ore sites", rare:"rare sites", ice:"ice field", mined:"you mined"};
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
  if(typeof v.sort==="string") MSITE.sort=v.sort;
  if(v.dir===1||v.dir===-1) MSITE.dir=v.dir;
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
  const key={
    name:r=>r.name, sec:r=>r.sec, jumps:r=>r.jumps, isk:r=>r.isk_h ?? (r.isk_m3!=null ? r.isk_m3/1e6 : -Infinity),
    iskm3:r=>r.isk_m3 ?? -Infinity, danger:r=>r.danger.score,
  }[MSITE.sort] || (r=>r.isk_h ?? -Infinity);
  return rows.slice().sort((a,b)=>{
    const x=key(a), y=key(b);
    const c=(typeof x==="string") ? x.localeCompare(y) : (x<y?-1:x>y?1:0);
    return c*MSITE.dir || a.danger.score-b.danger.score || a.jumps-b.jumps;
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
  return `<div class="msite-ctrls">
      <label>Resource <select id="msite-resource"><option value="">Anything: best per system</option>${groups}</select></label>
      <label>Within <select id="msite-jumps">${jumps}</select> jumps of Jita</label>
      <div class="stats-seg msite-spaces">${sp}</div>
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

function _msiteRow(r, chosen){
  const res=r.resources||[];
  const main=chosen ? res.find(x=>x.name===chosen) : res.find(x=>x.name===r.best);
  const others=res.filter(x=>x!==main);
  const where=((MSITE.data||{}).where)||{};
  const mainHtml=main?`<div>${_msiteResName(main)}
      ${main.mined?`<span class="msite-mined" data-tip="You mined ${fmtNum(main.mined.units)} units here (last ${authEsc(main.mined.last)})">✓ you mined it here ${authEsc(main.mined.last.slice(5))}</span>`:""}</div>
      <div class="mine-sub msite-where" data-tip="${authEsc(where[main.source]||"")}">Found ${_MSITE_WHERE[main.source]||authEsc(main.source)}</div>
      ${_msiteNeedHtml(main)}`:"—";
  const groups={};
  others.forEach(x=>(groups[x.source]=groups[x.source]||[]).push(x));
  const otherHtml=others.length?`<div class="lg-dimval mine-sub msite-also">Also here: ${["belt","ice","anomaly","rare","mined"].filter(k=>groups[k]).map(k=>
      `<span data-tip="${authEsc(where[k]||"")}"><i>${_MSITE_GROUP[k]}</i> ${groups[k].map(x=>authEsc(x.name)+(x.mined?" ✓":"")).join(", ")}</span>`).join(" · ")}</div>`:"";
  const route=r.space==="high" && r.hs_jumps==null ? `<div class="lg-dimval mine-sub msite-warn" data-tip="No all-high-sec route within the jump limit">via low-sec</div>`
    : (r.hs_jumps!=null && r.hs_jumps!==r.jumps ? `<div class="lg-dimval mine-sub" data-tip="Jumps on the shortest all-high-sec route">${r.hs_jumps} safe</div>` : "");
  const act=[];
  if(r.miner_losses) act.push(`<span class="msite-warn">${r.miner_losses} miner${r.miner_losses>1?"s":""} killed</span>`);
  if(r.npc_losses) act.push(`${r.npc_losses} lost to rats`);
  if(r.kills_24h) act.push(`${r.kills_24h} kills/24h`);
  if(r.jumps_per_hour!=null) act.push(`${Math.round(r.jumps_per_hour)} jumps/h`);
  if(r.fw) act.push(`<span data-tip="Faction Warfare system: war targets roam here">FW</span>`);
  return `<tr>
    <td class="lg-item"><b>${authEsc(r.name)}</b><div class="lg-dimval mine-sub">${authEsc(r.region)}</div></td>
    <td class="num">${_msiteSec(r.sec)}</td>
    <td class="num">${r.jumps}${route}</td>
    <td class="lg-item msite-res">${mainHtml}${otherHtml}</td>
    <td class="num">${r.isk_m3!=null?fmtNum(Math.round(r.isk_m3)):"—"}${_msiteTopGrade(main)}</td>
    <td class="num">${r.isk_h!=null?`<b>${fmtISK(r.isk_h)}</b>`:"—"}</td>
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
// only if nothing else trades).
function _msiteBestGrade(g){
  const priced=(g||[]).filter(x=>x.isk_m3!=null);
  const liquid=priced.filter(x=>!x.thin);
  return (liquid.length?liquid:priced).sort((a,b)=>b.isk_m3-a.isk_m3)[0];
}

// "Which ore pays best": every resource and its grades by ISK/m³, what that
// is per hour at your pace, how close and how safe the nearest systems are,
// and your best ship for it. Click a row to search for that resource.
function _msiteGradesHtml(d){
  const grades=d.grades||{}, fam=d.families||{}, pace=d.pace||{}, fleet=d.fleet||[];
  const kindOf=n=>((d.resources||[]).find(x=>x.name===n)||{}).kind||"ore";
  let list=Object.keys(grades).filter(n=>fam[n]);
  if(d.resource) list=list.filter(n=>n===d.resource);
  if(!list.length) return "";
  const rows=list.map(n=>{
    const g=grades[n].filter(x=>x.isk_m3!=null);
    const best=_msiteBestGrade(g);
    const kind=kindOf(n), need=n==="Mercoxit"?"mercoxit":(kind==="ice"?"ice":kind==="gas"?"gas":"ore");
    const iskh=best&&pace[kind]?best.isk_m3*pace[kind]:null;
    const ship=fleet.map(s=>({s,y:(s.yield||{})[need]})).filter(x=>x.y).sort((a,b)=>b.y-a.y)[0];
    return {n,kind,g,best,iskh,ship,f:fam[n]};
  }).sort((a,b)=>(b.iskh??-1)-(a.iskh??-1) || (b.best?b.best.isk_m3:0)-(a.best?a.best.isk_m3:0));
  const topIsk=rows[0] && rows[0].iskh;
  const limit=MSITE.gradesAll||d.resource?rows.length:8;
  const body=rows.slice(0,limit).map(x=>`<tr class="msite-pick" data-res="${authEsc(x.n)}" data-tip="Show where to mine ${authEsc(x.n)}">
      <td class="lg-item">${_mineKindDot(x.kind)}<b>${authEsc(x.n)}</b></td>
      <td class="lg-item msite-grades">${x.g.map(v=>`<span class="${v===x.best?"msite-gbest":""}${v.thin?" msite-thin":""}" data-tip="${authEsc(_msiteGradeTip(v))}">${v.grade==="base"?"base":v.grade} ${fmtNum(Math.round(v.isk_m3))}${v.thin?"?":""}${v.mined?" ✓":""}</span>`).join("")}</td>
      <td class="num ${x.iskh&&x.iskh===topIsk?"mine-best":""}">${x.iskh!=null?fmtISK(x.iskh):"—"}</td>
      <td class="lg-item">${_msitePlaceCell(x.f.nearest_place)}</td>
      <td class="lg-item">${x.f.safest&&x.f.nearest_place&&x.f.safest.name===x.f.nearest_place.name
          ?`<span class="lg-dimval">same as nearest</span>`:_msitePlaceCell(x.f.safest)}</td>
      <td class="num"><span data-tip="${authEsc(_msitePlacesTip(x.n, x.f))}">${x.f.systems}</span>${_msiteOnlyIn(x.f.sources)}</td>
      <td class="lg-item">${x.ship?`${authEsc(_msiteShipLabel(x.ship.s))}<div class="lg-dimval mine-sub">${_mineM3(x.ship.y)}/h</div>`:(d.fleet_known?`<span class="msite-warn">none fitted</span>`:"—")}</td>
    </tr>`).join("");
  const more=!d.resource && rows.length>8?`<button class="secondary mine-more" id="msite-grades-more">${MSITE.gradesAll?"Show top 8":`Show all ${rows.length}`}</button>`:"";
  return `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">Which ore pays best</span>
      <div class="lg-dimval mine-sub msite-cardsub">What each grade actually traded for at Jita (14-day average), per m³; ISK/hour at your measured pace for the best-paying grade with a real market. ? = thin market. Click a row to see where to mine it.</div></div>
    <table class="ledger-table mine-table msite-gtable"><thead><tr>
      <th class="lg-item">Resource</th><th class="lg-item" data-tip="ISK per m³ for each grade, from the average price it traded at in Jita over 14 days. Grades don't always sell for more: check here. ? = thin market. ✓ = a grade you've mined">ISK/m³ by grade</th>
      <th class="num" data-tip="Best grade's ISK/m³ × your measured m³/hour for this kind of resource">Your ISK/h</th>
      <th class="lg-item" data-tip="The closest system to Jita that should have it (the safer one on a tie)">Nearest system</th>
      <th class="lg-item" data-tip="The least dangerous system in range that should have it">Safest system</th>
      <th class="num" data-tip="How many systems within ${d.jumps} jumps of Jita should have it; hover a number for the list">Systems</th>
      <th class="lg-item" data-tip="Your ship that mines the most of it per hour as fitted (hull role bonus counted, skills not)">Your best ship</th>
    </tr></thead><tbody>${body}</tbody></table>${more}</section>`;
}

function _msiteOnlyIn(src){
  const s=new Set(src||[]);
  if(!s.size || s.has("belt") || s.has("ice") || s.has("mined")) return "";
  return s.has("anomaly") ? `<div class="mine-sub msite-warn" data-tip="Not in belts: only in Agency ore sites, which come and go">ore sites only</div>`
                          : `<div class="mine-sub msite-warn" data-tip="Only in rare Agency sites, which are often not up">rare sites only</div>`;
}
function _msitePlaceCell(p){
  if(!p) return "—";
  return `<b>${authEsc(p.name)}</b><div class="mine-sub"><span class="lg-dimval">${_msiteJumps(p.jumps)}</span> <span class="msite-dg msite-dg-${p.level} msite-dg-sm">${authEsc(p.label)}</span></div>`;
}
function _msiteJumps(n){ return n===0?"in Jita":`${n} jump${n===1?"":"s"}`; }
// Every system in range with the resource, nearest first, for the tooltip.
function _msitePlacesTip(name, f){
  const p=(f.places||[]).slice(0,25).map(x=>`${x.name} (${_msiteJumps(x.jumps)}, ${x.label})`);
  const more=(f.places||[]).length>25?`, and ${f.places.length-25} more`:"";
  return p.length?`${name} within range: ${p.join(", ")}${more}. Click the row to see them all.`:"";
}
function _msiteGradeTip(v){
  const per=v.units_per_day?`${fmtNum(Math.round(v.units_per_day))} units/day`:"no trades";
  const basis=v.basis==="traded"?"average traded price over 14 days":"lowest sell order (nothing traded)";
  return `${v.name}: ${fmtNum(Math.round(v.isk_m3))} ISK/m³, ${basis}, ${per}`+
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

// Raw view of what EVE's asset feed says, for when a ship you're sure is
// fitted doesn't show up: per character when assets were last read, and every
// fitted ship with its high slots and what each module was taken to mine.
function _msiteDiagHtml(d){
  const g=d.fleet_diag||{};
  if(!(g.chars||[]).length) return "";
  const t=x=>x?new Date(x*1000).toLocaleString([], {hour:"2-digit", minute:"2-digit", day:"numeric", month:"short"}):"?";
  const chars=g.chars.map(c=>`<div class="mine-sub">${authEsc(c.name||"?")}: ${c.status==="ok"
      ?`${fmtNum(c.items)} items, as EVE reported them at ${t(c.as_of)}${c.next?`, next update ${t(c.next)}`:""}${c.err?` <span class="msite-warn">(last refresh failed: ${authEsc(c.err)})</span>`:""}`
      :`<span class="msite-warn">${authEsc(c.status)}</span>`}</div>`).join("");
  const fitted=(g.fitted||[]);
  const rows=fitted.length?`<table class="ledger-table msite-guide-t"><thead><tr><th class="lg-item">Ship</th><th class="lg-item">Pilot</th><th class="lg-item">High slots → read as</th><th class="lg-item">Location</th></tr></thead><tbody>${fitted.map(f=>`<tr>
      <td class="lg-item"><b>${authEsc(f.ship)}</b>${f.listed?"":` <span class="lg-dimval">(not a listed mining hull)</span>`}</td>
      <td class="lg-item">${authEsc(f.pilot||"")}</td>
      <td class="lg-item">${f.hi.map(m=>`${m.count}× ${authEsc(m.name)} <span class="lg-dimval">[${authEsc(m.group||"group unknown")}]</span> → ${m.mines.length?authEsc(m.mines.join(", ")):`<span class="lg-dimval">not mining</span>`}`).join("<br>")}</td>
      <td class="lg-item lg-dimval">${authEsc(f.where)}</td></tr>`).join("")}</tbody></table>`
    :`<div class="lg-dimval mine-sub">EVE reports no fitted ships at all.</div>`;
  return `<details class="msite-guide"><summary>Ship missing? What EVE reports</summary>${chars}${rows}</details>`;
}

function _msiteFleetHtml(d){
  const how=d.how||{};
  const guide=`<details class="msite-guide"><summary>What you need to mine each resource</summary>
      <table class="ledger-table msite-guide-t"><tbody>${["ore","mercoxit","ice","gas"].filter(k=>how[k]).map(k=>
        `<tr><td class="lg-item"><b>${authEsc(how[k].label)}</b></td><td class="lg-item">${authEsc(how[k].modules)}</td>
         <td class="lg-item lg-dimval">skill: ${authEsc(how[k].skill)}</td></tr>`).join("")}</tbody></table>
      <div class="lg-dimval mine-sub">From the game's fitting rules. Moon ore mines like ore.</div></details>`;
  const fleet=d.fleet||[];
  let list;
  if(!d.fleet_known) list=`<div class="lg-dimval mine-sub">Your hangars aren't readable yet (the characters need the assets permission), so ships aren't matched.</div>`;
  else if(!fleet.length) list=`<div class="lg-dimval mine-sub">No mining ship in your hangars (Venture, Prospect, Endurance, a mining barge or an exhumer).</div>`;
  else list=`<table class="ledger-table mine-table msite-fleet"><thead><tr>
      <th class="lg-item">Ship</th><th class="lg-item">Pilot</th><th class="lg-item">Where</th>
      <th class="lg-item">Fitted</th><th class="lg-item">Can mine</th></tr></thead><tbody>${fleet.map(s=>`<tr>
      <td class="lg-item">${s.name?`<b>${authEsc(s.name)}</b><div class="lg-dimval mine-sub">${authEsc(s.hull)}</div>`:`<b>${authEsc(s.hull)}</b>`}</td>
      <td class="lg-item">${authEsc(s.character_name||"")}</td>
      <td class="lg-item">${authEsc(s.place)}${s.undocked?` <span class="msite-warn">undocked</span>`:""}</td>
      <td class="lg-item lg-dimval">${s.modules.length?s.modules.map(m=>`${m.count}× ${authEsc(m.name)}`).join(", "):"no mining modules fitted"}</td>
      <td class="lg-item">${s.can.length?s.can.map(k=>`<span class="msite-src">${authEsc((how[k]||{}).label||k)}${(s.yield||{})[k]?` ${_mineM3(s.yield[k])}/h`:""}</span>`).join(" "):`<span class="msite-warn">nothing as fitted</span>`}</td>
    </tr>`).join("")}</tbody></table>`;
  const age=(d.fleet_known && fleet.length)?`<div class="lg-dimval mine-sub msite-cardsub">${authEsc(_msiteFitsAge(d))}</div>`:"";
  return `<section class="stats-card msite-fleet-card"><div class="stats-card-head"><span class="stats-card-title">Your mining ships</span>${age}</div>${list}${_msiteDiagHtml(d)}${guide}</section>`;
}

function renderMineSites(){
  const body=$("#mine-body"); if(!body) return;
  _mineDestroyChart();
  const d=MSITE.data;
  const head=`<div class="stats-head">
      <div class="stats-head-title">Where to mine
        <span class="stats-head-sub">systems near Jita: what each pays and how risky it is</span></div>
      <button id="msite-refresh" class="secondary mine-refresh" ${MSITE.loading?"disabled":""}
        data-tip="Check locations, prices, ships and danger again. EVE and killboard cache times still apply."><span class="mine-refresh-icon" aria-hidden="true">&#8635;</span> ${MSITE.loading?"Refreshing…":"Refresh"}</button>
    </div>`;
  const ctrls=_msiteControls(d);
  const status=_mineLoadStatus(MSITE, true);
  if(!d){ body.innerHTML=head+ctrls+status; return; }

  const all=d.rows||[];
  const sel=MSITE.danger.filter(k=>(d.levels||[]).some(l=>l.key===k));
  const rows=_msiteSort(sel.length?all.filter(r=>sel.includes(r.danger.level)):all);
  const count={}; all.forEach(r=>count[r.danger.level]=(count[r.danger.level]||0)+1);
  const chosen=d.resource||"";
  const legend=`<div class="msite-legend"><span class="lg-dimval">Show</span>${(d.levels||[]).map(l=>{
      const on=sel.includes(l.key);
      return `<button class="msite-dg msite-dg-${l.key} msite-dgf ${sel.length?(on?"on":"off"):""}" data-lv="${l.key}"
        data-tip="${on?"Hide":"Show only"} ${authEsc(l.label)} systems${sel.length&&!on?" (adds to the selection)":""}">${authEsc(l.label)} <b>${count[l.key]||0}</b></button>`;}).join("")}
      ${sel.length?`<button class="secondary msite-dg-all">Show all</button>`:""}
      <span class="lg-dimval msite-how" data-tip="Security sets the floor (0.5 high-sec is where gankers work; low and null have no CONCORD). Mining ships killed in the system over the last 7 days (zKillboard) weigh the most; next-door miner kills, ship kills in the last 24h and, outside high-sec, traffic add to it.">How it's scored</span></div>`;
  const th=(k,l,cls,tip)=>`<th class="${cls||""}" data-sort="${k}"${tip?` data-tip="${authEsc(tip)}"`:""}>${l}${MSITE.sort===k?(MSITE.dir<0?" ▾":" ▴"):""}</th>`;
  const table=rows.length?`<div class="mine-tablewrap-inner"><table class="ledger-table mine-table msite-table">
      <thead><tr>
        ${th("name","System","lg-item")}
        ${th("sec","Sec","num")}
        ${th("jumps","Jumps","num","Gate jumps from Jita on the shortest route")}
        <th class="lg-item" data-tip="What to mine, where in the system it is, and what it takes">${chosen?authEsc(chosen):"Best resource"} · where · what you need</th>
        ${th("iskm3","ISK/m³","num","Average Jita traded price over 14 days ÷ volume, for the resource shown")}
        ${th("isk","Your ISK/h","num","Your measured m³/hour for this kind of resource × its ISK/m³. Measured from your own mining, so it reflects your ships and skills")}
        ${th("danger","Danger","","0–100, from security, recent mining-ship losses, kills and traffic")}
        <th class="lg-item">Why</th>
      </tr></thead>
      <tbody>${rows.map(r=>_msiteRow(r, chosen)).join("")}</tbody></table></div>`
    : `<div class="sum-empty-note">No system within ${d.jumps} jumps matches${chosen?` for ${authEsc(chosen)}`:""}. Try more jumps, another security band${sel.length?" or more danger levels":""}.</div>`;
  const note=`<div class="lg-dimval msite-note">What each system holds is predicted from EVE University's spawn rules
      (belts by security and empire, the empire ice-field list, Agency ore sites); the Agency itself has no API, so check it in game
      for live sites. ✓ = you've mined it there. Gas and moon ore show only where your ledger has them.</div>`;
  body.innerHTML=head+ctrls+status+_msiteStatus(d)+_msiteGradesHtml(d)+_msiteFleetHtml(d)+legend+
    `<section class="stats-card"><div class="stats-card-head"><span class="stats-card-title">${rows.length} system${rows.length===1?"":"s"} within ${d.jumps} jump${d.jumps===1?"":"s"} of ${authEsc(d.origin.name)}</span></div>${table}</section>`+note;
}

(function wireMineSites(){
  const body=$("#mine-body"); if(!body) return;
  body.addEventListener("change", e=>{
    if(MINE.view!=="sites") return;
    const id=e.target.id;
    if(id==="msite-resource"){ MSITE.resource=e.target.value; MSITE.sort="isk"; MSITE.dir=-1; _msiteSave(); msiteLoad(); }
    else if(id==="msite-jumps"){ MSITE.jumps=parseInt(e.target.value,10)||5; _msiteSave(); msiteLoad(); }
  });
  body.addEventListener("click", e=>{
    if(MINE.view!=="sites") return;
    if(e.target.closest&&e.target.closest("#msite-refresh")){ msiteLoad(); return; }
    const lv=e.target.closest&&e.target.closest(".msite-dgf");
    if(lv){
      const k=lv.dataset.lv;
      MSITE.danger=MSITE.danger.includes(k)?MSITE.danger.filter(x=>x!==k):MSITE.danger.concat([k]);
      _msiteSave(); renderMineSites(); return;
    }
    if(e.target.closest&&e.target.closest(".msite-dg-all")){ MSITE.danger=[]; _msiteSave(); renderMineSites(); return; }
    const pick=e.target.closest&&e.target.closest(".msite-pick");
    if(pick){ MSITE.resource=pick.dataset.res; MSITE.sort="isk"; MSITE.dir=-1; _msiteSave(); msiteLoad(); return; }
    if(e.target.closest&&e.target.closest("#msite-grades-more")){ MSITE.gradesAll=!MSITE.gradesAll; renderMineSites(); return; }
    const sp=e.target.closest&&e.target.closest(".msite-space");
    if(sp){
      const s=sp.dataset.s, on=MSITE.spaces.includes(s);
      if(on && MSITE.spaces.length===1) return;          // keep at least one band
      MSITE.spaces=on?MSITE.spaces.filter(x=>x!==s):MSITE.spaces.concat([s]);
      _msiteSave(); msiteLoad(); return;
    }
    const th=e.target.closest&&e.target.closest(".msite-table th[data-sort]");
    if(th){
      const col=th.dataset.sort;
      if(MSITE.sort===col) MSITE.dir*=-1; else { MSITE.sort=col; MSITE.dir=(col==="name"||col==="jumps"||col==="danger")?1:-1; }
      _msiteSave(); renderMineSites();
    }
  });
})();
