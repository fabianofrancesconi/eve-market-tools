"""Mining → Locations: the ranked options ("what to mine, where, with which
ship"), exercised in node against the real mining_sites.js."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

HARNESS = """
const assert = require("node:assert/strict");
const body = {innerHTML:"", addEventListener:()=>{}};
const $ = () => body;
const document = {querySelectorAll:()=>[]};
const AUTH = {loggedIn:true};
const ACTIVE_TAB = "mine";
const authEsc = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll('"', "&quot;");
const fmtNum = String, fmtISK = String;
const fetch = () => new Promise(()=>{});
const setTimeout = () => 0, clearTimeout = () => {};
"""

CHECKS = """
const lvl = (level, score) => ({level, score, label:level, reasons:["r"]});
const R = (name, kind, source, isk_m3, isk_h, ship) => ({name, kind, need:kind, source, isk_m3, isk_h, ship, ships:ship?1:0});
const ore = {i:0, yield:1450, jumps:0}, harv = {i:1, yield:120, jumps:3};
const P = {name:"Perimeter", region:"The Forge", sec:1.0, space:"high", jumps:1, hs_jumps:1, danger:lvl("afk", 8),
  resources:[R("Veldspar","ore","belt",10,14500,ore), R("Kernite","ore","anomaly",462,670000,ore), R("Omber","ore","rare",900,1300000,ore)]};
const A = {name:"Aakari", region:"Lonetrek", sec:0.7, space:"high", jumps:4, hs_jumps:4, danger:lvl("low", 22),
  resources:[R("Kernite","ore","belt",462,670000,ore), R("White Glaze","ice","ice",182,null,harv)]};
const T = {name:"Tama", region:"The Citadel", sec:0.3, space:"low", jumps:6, hs_jumps:null, danger:lvl("danger", 62),
  resources:[R("Veldspar","ore","belt",10,14500,ore)]};
const d = {fleet:[{name:"Rocky", hull:"Retriever", place:"Jita"}, {name:"Glacier", hull:"Procurer", place:"Perimeter"}],
  fleet_known:true, how:{}, where:{}, jumps:6, origin:{name:"Jita"},
  grades:{Veldspar:[{grade:"base", units_per_day:9e7, isk_m3:10, volume:0.1, thin:false}],
          Kernite:[{type_id:20, name:"Kernite", grade:"base", units_per_day:3e5, isk_m3:462, volume:1.2, thin:false},
                   {type_id:17452, name:"Kernite II-Grade", grade:"II", units_per_day:0, isk_m3:510, volume:1.2, thin:true}],
          Omber:[{grade:"base", units_per_day:10, isk_m3:900, volume:0.6, thin:true}]}};
const rows = [P, A, T];
const names = rank => _msitePicks(d, rows, rank).map(p=>p.name);

// ISK/hour: rare-site Omber pays most but goes last (those sites are often
// not up); White Glaze has no measured pace, so its fit's yield stands in.
assert.deepEqual(names("iskh"), ["Kernite", "White Glaze", "Veldspar", "Omber"]);
const wg = _msitePicks(d, rows, "iskh").find(p=>p.name==="White Glaze");
assert.equal(wg.iskh, 182*120); assert.equal(wg.basis, "fit");
assert.equal(wg.ship.name, "Glacier");

// Its recommended place: dependable belts in Aakari beat Perimeter's ore site...
const k = _msitePicks(d, rows, "iskh")[0];
assert.equal(k.row.name, "Aakari"); assert.equal(k.source, "belt"); assert.equal(k.places, 2);
// ...unless you rank by distance, which takes the nearest.
assert.equal(_msitePicks(d, rows, "near").find(p=>p.name==="Kernite").row.name, "Perimeter");
// Veldspar's place is the safe one, not low-sec Tama.
assert.equal(_msitePicks(d, rows, "iskh").find(p=>p.name==="Veldspar").row.name, "Perimeter");

// Other ranks.
assert.deepEqual(names("value"), ["Kernite", "White Glaze", "Veldspar", "Omber"]);
assert.deepEqual(names("yield"), ["Kernite", "Veldspar", "White Glaze", "Omber"]);
assert.deepEqual(names("sells"), ["Kernite", "Veldspar", "White Glaze", "Omber"]);
assert.equal(_msiteSells("Kernite", d).iskDay, 3e5*462*1.2);
assert.equal(_msiteSells("White Glaze", d), null);
assert.deepEqual(names("safe"), ["Veldspar", "Kernite", "White Glaze", "Omber"]);

// The danger filter narrows the places: only Perimeter left, so Kernite's
// best place is its ore site there.
const afk = _msitePicks(d, [P], "iskh");
assert.equal(afk[0].name, "Kernite"); assert.equal(afk[0].source, "anomaly");

// The overview renders the top pick and the options, ranked column marked.
MINE.view = "sites";
MSITE.resource = ""; MSITE.rank = "sells"; MSITE.danger = [];
MSITE.data = {...d, rows, resources:[], pace:{}, zkill:{pending:0}, levels:[], where:{rare:"Agency ore sites, never the belts"}};
renderMineSites();
assert.match(body.innerHTML, /Top pick <span class="lg-dimval">· the easiest to sell/);
assert.match(body.innerHTML, /<b>Kernite<\\/b> in <b>Aakari<\\/b> with <b>Rocky \\(Retriever\\)<\\/b>/);
assert.match(body.innerHTML, /data-rank="sells"[^>]*>Sells \\/ day ▾<\\/th>/);
assert.match(body.innerHTML, /class="stats-seg-btn msite-rank active" data-rank="sells"/);
assert.match(body.innerHTML, /msite-src msite-warn" data-tip="Agency ore sites, never the belts">rare site/);
// ...and so does the "Best place" line's "rare site", which had no tooltip.
assert.match(body.innerHTML, /mine-sub">[^<]*· <span data-tip="Agency ore sites, never the belts">rare site<\\/span>/);
// Each option carries its Jita grade prices (each opens its price history)
// and, with two or more grades, "Compare".
const opts = body.innerHTML.slice(body.innerHTML.indexOf("msite-otable"));
assert.match(opts, /class="msite-gprice msite-gbest"[^>]*data-tid="20" data-name="Kernite"[^>]*>base 462/);
assert.match(opts, /data-tid="17452"[^>]*>II 510\\?/);
assert.match(opts, /msite-act-cmp msite-act-sm" data-res="Kernite"/);
assert.doesNotMatch(opts, /msite-act-cmp msite-act-sm" data-res="Veldspar"/);

// Gas: a gas site is a "comes and goes" place (probed down), ranked like an
// ore site, never sunk with the rare sites; unstable null-sec clouds warn.
const G = {name:"Ihakana", region:"The Forge", sec:0.4, space:"low", jumps:2, hs_jumps:null, danger:lvl("alert", 40),
  resources:[{...R("Amber Cytoserocin","gas","gas",3000,6e6,null)},
             {...R("Malachite Cytoserocin","gas","gas",2500,5e6,null), hazard:"Unstable: clouds explode"}]};
const gp = _msitePicks(d, [P, G], "iskh");
assert.deepEqual(gp.map(p=>p.name).slice(0,2), ["Amber Cytoserocin", "Malachite Cytoserocin"]);
assert.equal(gp[0].avail, 1); assert.equal(gp.at(-1).name, "Omber");
MSITE.data = {...d, rows:[G], resources:[], pace:{}, zkill:{pending:0}, levels:[], where:{gas:"Probe it down"}};
MSITE.rank = "iskh";
renderMineSites();
assert.match(body.innerHTML, /msite-src msite-warn" data-tip="Probe it down">gas site/);
// A gas pick is a region to scan, never "mine it in <system>": nothing public
// says which system has a site up.
assert.match(body.innerHTML, /Probe for <span[^>]*><\\/span><b>Amber Cytoserocin<\\/b> in <b>The Forge<\\/b>/);
assert.doesNotMatch(body.innerHTML, /Mine <span[^>]*><\\/span><b>Amber Cytoserocin<\\/b> in/);
assert.match(body.innerHTML, /Try first: <span class="msite-scan-sys"><b>Ihakana<\\/b>/);
assert.match(body.innerHTML, /<b>The Forge<\\/b> <span class="lg-dimval">region<\\/span>/);
assert.match(body.innerHTML, /msite-pick msite-plan-btn" data-res="Amber Cytoserocin"[^>]*>Scan plan: 1 system →/);
assert.match(body.innerHTML, /Scan plan: 1 system →/);
assert.equal(_msitePicks(d, [P], "iskh")[0].scan, undefined);   // ore keeps its place

// Likeliest first: low-sec, quiet, dead ends beat busy high-sec next door;
// your own scans override it all (found first, checked-empty last).
const now = Date.now()/1000;
const S = (name, system_id, o) => ({...G, name, system_id, danger:lvl("alert", 30), ...o});
const busyHigh = S("Perimeter", 1, {space:"high", sec:0.9, jumps:1, jumps_per_hour:300, gates:6});
const quietLow = S("Nourvukaiken", 2, {space:"low", sec:0.3, jumps:4, jumps_per_hour:4, gates:1});
const midHigh  = S("Saisio", 3, {space:"high", sec:0.7, jumps:3, jumps_per_hour:5, gates:1});
const checked  = S("Sobaseki", 4, {space:"low", sec:0.4, jumps:2, jumps_per_hour:2, gates:1});
const found    = S("Kaimon", 5, {space:"high", sec:0.8, jumps:6, jumps_per_hour:300, gates:4});
const scans = {"4":{verdict:"none", at:now-3600, gas:[]},
               "5":{verdict:"gas", at:now-7200, gas:[{id:"XTA-525", site:"Bandit Nebula", gas:"Amber Cytoserocin"}]}};
const plan = _msiteScanPlan("Amber Cytoserocin", [busyHigh, quietLow, midHigh, checked, found], scans, now);
assert.deepEqual(plan.map(x=>x.row.name), ["Kaimon", "Nourvukaiken", "Saisio", "Perimeter", "Sobaseki"]);
assert.deepEqual(plan.map(x=>x.odds.tier), ["found", "better", "fair", "low", "checked"]);
assert.match(plan[0].odds.reasons[0], /Bandit Nebula \\(XTA-525\\) found 2h ago/);
assert.match(plan[1].odds.reasons.join(";"), /quiet: ~4 jumps\\/h.*dead end/);
assert.match(plan[3].odds.reasons.join(";"), /busy: ~300 jumps\\/h/);
// Security weighs most: a quiet high-sec dead end is only "fair", an ordinary
// low-sec system with some traffic still beats it.
const lowBusy = S("Ikao", 6, {space:"low", sec:0.4, jumps:3, jumps_per_hour:60, gates:3});
const planSec = _msiteScanPlan("Amber Cytoserocin", [midHigh, lowBusy], {}, now);
assert.deepEqual(planSec.map(x=>[x.row.name, x.odds.tier]), [["Ikao","fair"], ["Saisio","fair"]]);
assert.match(planSec[1].odds.reasons[0], /high-sec: gas sites are rarer/);
// A gas site of another colour doesn't count as this one; an old "no gas" expires.
const other = {"5":{verdict:"gas", at:now-60, gas:[{gas:"Golden Mykoserocin"}]}, "4":{verdict:"none", at:now-3*86400, gas:[]}};
const plan2 = _msiteScanPlan("Amber Cytoserocin", [checked, found], other, now);
assert.deepEqual(plan2.map(x=>[x.row.name, x.odds.tier]), [["Sobaseki","better"], ["Kaimon","checked"]]);
assert.match(plan2[0].odds.reasons.join(";"), /no gas when you scanned it 3 days ago/);
// The overview anchors the gas on its likeliest system.
const op = _msitePicks({...d, scans}, [busyHigh, quietLow, found], "iskh").find(p=>p.name==="Amber Cytoserocin");
assert.equal(op.row.name, "Kaimon"); assert.equal(op.scan.length, 3);

// Drill-down: the scan plan with odds, reasons and the scan log.
MSITE.resource = "Amber Cytoserocin";
MSITE.data = {...MSITE.data, resource:"Amber Cytoserocin", scans, rows:[busyHigh, quietLow, midHigh, checked, found]};
renderMineSites();
assert.match(body.innerHTML, /Scan plan: 5 systems that can have Amber Cytoserocin/);
assert.match(body.innerHTML, /id="msite-scan-text"/);
assert.match(body.innerHTML, /data-sys="2" data-v="none"/);
assert.match(body.innerHTML, /<tr class="msite-plan-checked">/);
assert.ok(body.innerHTML.indexOf("<b>Kaimon</b>") < body.innerHTML.indexOf("<b>Nourvukaiken</b>"));
assert.doesNotMatch(body.innerHTML, /hidden by your danger filter/);
// A safe-only danger filter hides the low-sec systems: the plan says so.
MSITE.danger = ["afk"];
const safe = lvl("afk", 5);
MSITE.data = {...MSITE.data, levels:[{key:"afk", label:"AFK-safe"}],
  rows:[{...busyHigh, danger:safe}, quietLow, checked, {...found, danger:safe}]};
renderMineSites();
assert.match(body.innerHTML, /2 more systems that can have it are hidden by your danger filter, 2 of them in low or null-sec/);
MSITE.danger = [];
// Unstable null-sec clouds still warn in the drill-down's headline.
MSITE.resource = "Malachite Cytoserocin";
MSITE.data = {...MSITE.data, resource:"Malachite Cytoserocin", rows:[G]};
renderMineSites();
assert.match(body.innerHTML, /Unstable: clouds explode/);
MSITE.resource = "";

// A saved ranking survives; an unknown one is ignored.
MSITE.rank = "iskh";
msiteApplyStored({rank:"safe", sort:"isk"});
assert.equal(MSITE.rank, "safe");
msiteApplyStored({rank:"bogus"});
assert.equal(MSITE.rank, "safe");
"""


def test_locations_flow():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((ROOT / "static" / "js" / n).read_text(encoding="utf-8") for n in ("mining.js", "mining_sites.js"))
    script = HARNESS + sources + "\n(()=>{\n" + CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr
