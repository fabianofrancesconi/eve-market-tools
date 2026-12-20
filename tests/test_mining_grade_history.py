"""Grade prices in "Which ore pays best" open that grade's Jita price history."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

HARNESS = """
const assert = require("node:assert/strict");
const handlers = {};
const body = {innerHTML:"", addEventListener:(name, fn)=>{ (handlers[name] ||= []).push(fn); }};
const $ = () => body;
const document = {querySelectorAll:()=>[]};
const AUTH = {loggedIn:true};
const ACTIVE_TAB = "mine";
const authEsc = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll('"', "&quot;");
const fmtNum = String, fmtISK = String;
const fetch = () => new Promise(()=>{});
const setTimeout = () => 0, clearTimeout = () => {};
const opened = [];
function openPriceHistory(o){ opened.push(o); }
"""

CHECKS = """
MINE.view = "sites";
const d = {resources:[{name:"Kernite", kind:"ore"}], pace:{ore:1000}, fleet:[],
  families:{Kernite:{systems:3, sources:["belt"]}},
  grades:{Kernite:[
    {type_id:20, name:"Kernite", grade:"base", isk_m3:462, units_per_day:3e6, thin:false, basis:"traded"},
    {type_id:17452, name:"Luminous Kernite", grade:"II", isk_m3:171, units_per_day:6e4, thin:false, basis:"traded"},
  ]}};
const html = _msiteGradeStrip("Kernite", d);
assert.match(html, /class="msite-gprice msite-gbest"[^>]*data-tid="20" data-name="Kernite"/);
assert.match(html, /data-tid="17452" data-name="Luminous Kernite"/);
assert.match(html, /Click for its Jita price history/);

// A moon-only grade is shown, dimmed and explained, but never the best one
// even when it pays more.
const moon = {grades:{Kernite:[...d.grades.Kernite,
  {type_id:46683, name:"Kernite IV-Grade", grade:"IV", isk_m3:900, units_per_day:3e6, thin:false, basis:"traded", moon_only:true}]}};
const mh = _msiteGradeStrip("Kernite", moon);
assert.match(mh, /class="msite-gprice msite-gbest"[^>]*data-tid="20"/);
assert.match(mh, /class="msite-gprice msite-moon" [^>]*data-tid="46683"[^>]*data-tip="Moon fields only: IV-Grade ore spawns only in the asteroid fields/);
assert.equal(_msiteBestGrade(moon.grades.Kernite).grade, "base");

// Clicking a price opens its history and does NOT pick the row.
const el = {dataset:{tid:"17452", name:"Luminous Kernite"}};
const row = {dataset:{res:"Kernite"}};
const before = MSITE.resource;
handlers.click.forEach(fn=>fn({target:{closest:sel=>
  sel===".msite-gprice" ? el : sel===".msite-pick" ? row : null}}));
assert.deepEqual(opened, [{typeId:17452, regionId:10000002, name:"Luminous Kernite", hub:"Jita"}]);
assert.equal(MSITE.resource, before);

// Enter on a focused price opens it too; other keys don't.
let prevented = false;
handlers.keydown.forEach(fn=>fn({key:"Enter", preventDefault:()=>{prevented=true;},
  target:{closest:sel=>sel===".msite-gprice" ? {dataset:{tid:"20", name:"Kernite"}} : null}}));
assert.equal(prevented, true);
assert.equal(opened.length, 2);
assert.equal(opened[1].typeId, 20);
handlers.keydown.forEach(fn=>fn({key:"a", preventDefault:()=>{},
  target:{closest:()=>({dataset:{tid:"20"}})}}));
assert.equal(opened.length, 2);
"""


def test_grade_price_opens_history():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((ROOT / "static" / "js" / n).read_text(encoding="utf-8")
                        for n in ("mining.js", "mining_sites.js"))
    script = HARNESS + sources + "\n(()=>{\n" + CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr


def test_price_history_modal_loaded_before_click():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "/static/js/pricehist.js" in html


BACK_CHECKS = """
MINE.view = "sites";
const fire = (ev, map) => handlers[ev].forEach(fn=>fn({target:{
  closest:sel=>map[sel]||null, id:map.id, value:map.value}}));

// The overview has no back button.
MSITE.resource = ""; MSITE.sort = "name"; MSITE.dir = -1;
renderMineSites();
assert.doesNotMatch(body.innerHTML, /id="msite-back"/);

// Picking an option opens its places, safest first.
fire("click", {".msite-pick":{dataset:{res:"Kernite"}}});
assert.equal(MSITE.resource, "Kernite");
assert.equal(MSITE.sort, "danger");
assert.equal(MSITE.dir, 1);
assert.match(body.innerHTML, /id="msite-back"[^>]*>← All options/);

// "Closest" re-sorts the places.
fire("click", {".msite-dsort":{dataset:{sort:"jumps"}}});
assert.equal(MSITE.sort, "jumps");

// Back returns to the overview.
fire("click", {"#msite-back":{}});
assert.equal(MSITE.resource, "");
assert.doesNotMatch(body.innerHTML, /id="msite-back"/);

// The dropdown: pick, then "Anything" goes back the same way.
fire("change", {id:"msite-resource", value:"Veldspar"});
assert.equal(MSITE.resource, "Veldspar");
assert.equal(MSITE.sort, "danger");
fire("change", {id:"msite-resource", value:""});
assert.equal(MSITE.resource, "");

// A rank button, or a ranked column's header, sets the ranking.
fire("click", {".msite-rank":{dataset:{rank:"sells"}}});
assert.equal(MSITE.rank, "sells");
fire("click", {".msite-otable th[data-rank]":{dataset:{rank:"near"}}});
assert.equal(MSITE.rank, "near");
"""


def test_back_button_returns_to_all_resources():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((ROOT / "static" / "js" / n).read_text(encoding="utf-8")
                        for n in ("mining.js", "mining_sites.js"))
    script = HARNESS + sources + "\n(()=>{\n" + BACK_CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr


COMPARE_CHECKS = """
MINE.view = "sites";
const day = (date, average, volume) => ({date, average, volume});

// Stats are ISK/m³, counted over the last N traded days like the page's figure.
const h = [day("2026-12-01", 120, 10), day("2026-12-02", 240, 30), day("2026-12-03", 360, 0)];
const st = _mgStats(h, 1.2);
assert.equal(st.last, 300);
assert.equal(Math.round(st.d14), Math.round((120*10 + 240*30) / 40 / 1.2));
assert.equal(st.perDay, 40/14);
assert.equal(_mgStats([], 1.2), null);

// Series: range cut from `end`; smoothing is a 7-day volume-weighted average.
const end = _mgT("2026-12-10");
const hist = [day("2026-12-01", 100, 1), day("2026-12-09", 200, 1), day("2026-12-10", 400, 3)];
assert.deepEqual(_mgSeries(hist, 2, end, 2, false).map(p=>p[1]), [100, 200]);
// 12-01 drops out of 12-09's 7-day window; 12-10 = (200*1 + 400*3) / 4
assert.deepEqual(_mgSeries(hist, 2, end, 30, true).map(p=>p[1]), [50, 100, 175]);

// The top pick links to every place and to "Compare grades"; one-grade
// resources get no compare, and the resource view no link to itself.
const d = {resources:[{name:"Kernite", kind:"ore"}, {name:"White Glaze", kind:"ice"}],
  pace:{}, fleet:[],
  families:{Kernite:{systems:3, sources:["belt"]}, "White Glaze":{systems:1, sources:["ice"]}},
  grades:{Kernite:[
    {type_id:20, name:"Kernite", grade:"base", volume:1.2, isk_m3:462, thin:false},
    {type_id:17452, name:"Kernite II-Grade", grade:"II", volume:1.2, isk_m3:171, thin:false},
    {type_id:17453, name:"Kernite III-Grade", grade:"III", volume:1.2, isk_m3:204, thin:true}],
   "White Glaze":[{type_id:16265, name:"White Glaze", grade:"base", volume:1000, isk_m3:182, thin:false}]}};
const row = {name:"Aakari", region:"Lonetrek", sec:0.7, space:"high", jumps:4, hs_jumps:4,
  danger:{level:"low", label:"Low risk", score:20, reasons:["High-sec"]}};
const pk = (name, kind) => ({..._msitePick(row, {name, kind, need:kind, source:"belt", isk_m3:100, isk_h:null}, d), places:3});
const html = _msiteHeroHtml(pk("Kernite", "ore"), d, "", false);
assert.match(html, /msite-pick" data-res="Kernite"[^>]*>All 3 places with Kernite/);
assert.match(html, /msite-act-cmp" data-res="Kernite"/);
const ice = _msiteHeroHtml(pk("White Glaze", "ice"), d, "", false);
assert.doesNotMatch(ice, /msite-act-cmp/);
assert.match(ice, /msite-pick" data-res="White Glaze"/);
// The resource view: no link to itself, and the grade prices instead.
const det = _msiteHeroHtml(pk("Kernite", "ore"), d, "", true);
assert.doesNotMatch(det, /msite-pick/);
assert.match(det, /msite-gstrip/);

// "Compare grades" opens the comparison, not the row's filter.
const compared = [];
msiteCompareGrades = fam => compared.push(fam);
const before = MSITE.resource;
handlers.click.forEach(fn=>fn({target:{closest:sel=>
  sel===".msite-act-cmp" ? {dataset:{res:"Kernite"}} : sel===".msite-pick" ? {dataset:{res:"Kernite"}} : null}}));
assert.deepEqual(compared, ["Kernite"]);
assert.equal(MSITE.resource, before);

// Comparison table: best liquid 14-day grade in bold, % vs base, thin dimmed.
Object.assign(MG, {fam:"Kernite", grades:d.grades.Kernite, thin:false, hist:{
  20:[day("2026-12-10", 554, 100)], 17452:[day("2026-12-10", 205, 100)], 17453:[day("2026-12-10", 999, 1)]}});
const body = _mgBodyHtml();
assert.match(body, /<tr class="mg-best">[\\s\\S]*?data-tid="20"/);          // base wins (III is thin)
assert.match(body, /data-tid="17452"[\\s\\S]*?class="neg">-63%/);
assert.match(body, /<tr class=" msite-thin">[\\s\\S]*?data-tid="17453"/);
assert.deepEqual(_mgShown().map(s=>s.x.grade), ["base", "II"]);          // thin hidden
// Per m³ by default; flipped to per unit, the figures are the market price.
assert.equal(MG.unit, "m3");
assert.match(body, /Grade · ISK\/m³/);
assert.match(body, /data-tid="20"[\s\S]*?<td class="num">461\.6/);      // 554 ÷ 1.2 m³
MG.unit = "unit";
const perUnit = _mgBodyHtml();
assert.match(perUnit, /Grade · ISK\/unit/);
assert.match(perUnit, /data-tid="20"[\s\S]*?<td class="num">554<\/td>/);
assert.match(perUnit, /data-tid="17452"[\s\S]*?class="neg">-63%/);     // same grades, same ratio
assert.equal(_mgDiv({volume:1.2}), 1);
MG.unit = "m3";
assert.equal(_mgDiv({volume:1.2}), 1.2);
// Small per-unit prices keep their decimals.
assert.equal(_mgNum(12.345), "12.3");
assert.equal(_mgNum(5.5), "5.50");
assert.equal(_mgNum(null), "—");
MG.thin = true;
assert.deepEqual(_mgShown().map(s=>s.x.grade), ["base", "II", "III"]);
// The legend hides a grade from the chart; it stays in the legend.
MG.off = new Set([17452]);
assert.deepEqual(_mgShown().map(s=>s.x.grade), ["base", "III"]);
assert.deepEqual(_mgLegendItems().map(s=>[s.x.grade, s.on]), [["base",true],["II",false],["III",true]]);

// Grades share one set of days, so the shared tooltip reads them all. A day a
// grade didn't trade: its last smoothed value inside its range, else a gap.
const A = [[1, 10], [3, 30]], B = [[2, 200], [3, 300], [4, 400]];
assert.deepEqual(_mgAlign([A, B], true), [
  [[1,10],[2,10],[3,30],[4,null]],
  [[1,null],[2,200],[3,300],[4,400]]]);
assert.deepEqual(_mgAlign([A, B], false)[0], [[1,10],[2,null],[3,30],[4,null]]);

// Y axis: a few spikes are capped above the 95th percentile, on round steps.
const flat = Array.from({length:100}, (_, i)=>[i, 150 + (i % 3) * 100]);   // 150..350
let dom = _mgDomain([flat]);
assert.equal(dom.clipped, false);
assert.ok(dom.hi >= 350 && dom.lo <= 150);
assert.equal((dom.hi - dom.lo) % dom.ticks, 0);
dom = _mgDomain([flat.concat([[200, 2499], [201, 2487]])]);
assert.equal(dom.clipped, true);
assert.ok(dom.hi < 1000 && dom.hi >= 350, String(dom.hi));
assert.deepEqual(_mgDomain([[]]), {lo:0, hi:1, ticks:1, clipped:false});
"""


def test_compare_grades():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((ROOT / "static" / "js" / n).read_text(encoding="utf-8")
                        for n in ("mining.js", "mining_sites.js"))
    script = HARNESS + sources + "\n(()=>{\n" + COMPARE_CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr
