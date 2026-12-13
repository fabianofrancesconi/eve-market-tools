// Mining tab → "Find a location": where to mine a resource near Jita, what it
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
const _MSITE_SOURCE={belt:"belts", anomaly:"ore site", rare:"rare site", ice:"ice field",
                     mined:"you mined here"};
const _MSITE_SOURCE_TIP={
  belt:"Asteroid belts in this system should hold it (EVE University spawn rules by security and empire)",
  anomaly:"An Agency ore site that spawns in this kind of system: check the Agency for a live one",
  rare:"A rare Agency site: it may or may not be up. Check the Agency",
  ice:"This system has an ice field (EVE University's list of empire ice systems)",
  mined:"Not predicted by the rules, but your mining ledger shows you mined it here",
};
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
  const seq=++MSITE.seq;
  clearTimeout(MSITE.timer);
  if(!quiet){ MSITE.loading=true; renderMineSites(); }
  const qs=new URLSearchParams({jumps:String(MSITE.jumps), space:MSITE.spaces.join(",")});
  if(MSITE.resource) qs.set("resource", MSITE.resource);
  let data=null, err=null;
  try{
    const r=await fetch("/api/mining/sites?"+qs.toString());
    data=await r.json();
    if(data && data.error){ err=data.error; data=null; }
  }catch(e){ err="Couldn't reach the server."; }
  if(seq!==MSITE.seq) return;
  MSITE.loading=false;
  if(data){ MSITE.data=data; MSITE.err=null; } else { MSITE.err=err; }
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
  return `${_mineKindDot(r.kind)}${authEsc(r.name)}`;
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
  if(z.pending) bits.push(`<span class="msite-loading">loading mining-ship kills for ${z.pending} of ${z.regions} regions…</span>`);
  bits.push(d.stats_hours>=24 ? "ship kills: last 24h" :
    `ship kills: ${d.stats_hours||0}h sampled so far (builds up to 24h)`);
  return `<div class="lg-dimval msite-status">${bits.join(" · ")}</div>`;
}

function _msiteRow(r, chosen){
  const res=r.resources||[];
  const main=chosen ? res.find(x=>x.name===chosen) : res.find(x=>x.name===r.best);
  const others=res.filter(x=>x!==main);
  const mainHtml=main?`<div>${_msiteResName(main)} <span class="msite-src msite-src-${main.source}" data-tip="${authEsc(_MSITE_SOURCE_TIP[main.source]||"")}">${_MSITE_SOURCE[main.source]||main.source}</span>
      ${main.mined?`<span class="msite-mined" data-tip="You mined ${fmtNum(main.mined.units)} units here (last ${authEsc(main.mined.last)})">✓ mined ${authEsc(main.mined.last.slice(5))}</span>`:""}</div>`:"—";
  const otherHtml=others.length?`<div class="lg-dimval mine-sub">also ${others.map(x=>
      `<span data-tip="${authEsc(_MSITE_SOURCE_TIP[x.source]||"")}">${authEsc(x.name)}${x.source==="rare"?"*":""}${x.mined?" ✓":""}</span>`).join(", ")}</div>`:"";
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
    <td class="num">${r.isk_m3!=null?fmtNum(Math.round(r.isk_m3)):"—"}</td>
    <td class="num">${r.isk_h!=null?`<b>${fmtISK(r.isk_h)}</b>`:"—"}</td>
    <td>${_msiteDanger(r.danger)}</td>
    <td class="lg-item mine-why">${authEsc(r.danger.reasons.join("; "))}${act.length?`<div class="lg-dimval mine-sub">${act.join(" · ")}</div>`:""}</td>
  </tr>`;
}

function renderMineSites(){
  const body=$("#mine-body"); if(!body) return;
  _mineDestroyChart();
  const d=MSITE.data;
  const head=`<div class="stats-head">
      <div class="stats-head-title">Mining
        <span class="stats-head-sub">where to mine near Jita, what it pays, and how risky it is</span></div>
      <div class="mine-ctrls">${_mineViewSeg()}</div>
    </div>`;
  const ctrls=_msiteControls(d);
  if(MSITE.loading && !d){ body.innerHTML=head+ctrls+`<div class="sum-loading">Finding systems… (the first load fetches the star map)</div>`; return; }
  if(!d){ body.innerHTML=head+ctrls+`<div class="sum-empty-note">Couldn't load locations${MSITE.err?`: ${authEsc(MSITE.err)}`:""}.</div>`; return; }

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
        <th class="lg-item">${chosen?authEsc(chosen):"Best resource"}</th>
        ${th("iskm3","ISK/m³","num","Jita sell price ÷ volume, for the resource shown")}
        ${th("isk","Your ISK/h","num","Your measured m³/hour for this kind of resource × its ISK/m³. Measured from your own mining, so it reflects your ships and skills")}
        ${th("danger","Danger","","0–100, from security, recent mining-ship losses, kills and traffic")}
        <th class="lg-item">Why</th>
      </tr></thead>
      <tbody>${rows.map(r=>_msiteRow(r, chosen)).join("")}</tbody></table></div>`
    : `<div class="sum-empty-note">No system within ${d.jumps} jumps matches${chosen?` for ${authEsc(chosen)}`:""}. Try more jumps, another security band${sel.length?" or more danger levels":""}.</div>`;
  const note=`<div class="lg-dimval msite-note">What each system holds is predicted from EVE University's spawn rules
      (belts by security and empire, the empire ice-field list, Agency ore sites); the Agency itself has no API, so check it in game
      for live sites. * = rare site. ✓ = you've mined it there. Gas and moon ore show only where your ledger has them.</div>`;
  body.innerHTML=head+ctrls+_msiteStatus(d)+legend+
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
    const lv=e.target.closest&&e.target.closest(".msite-dgf");
    if(lv){
      const k=lv.dataset.lv;
      MSITE.danger=MSITE.danger.includes(k)?MSITE.danger.filter(x=>x!==k):MSITE.danger.concat([k]);
      _msiteSave(); renderMineSites(); return;
    }
    if(e.target.closest&&e.target.closest(".msite-dg-all")){ MSITE.danger=[]; _msiteSave(); renderMineSites(); return; }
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
