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
const html = _msiteGradesHtml(d);
assert.match(html, /class="msite-gprice msite-gbest"[^>]*data-tid="20" data-name="Kernite"/);
assert.match(html, /data-tid="17452" data-name="Luminous Kernite"/);
assert.match(html, /Click for its Jita price history/);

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
    sources = "\n".join((ROOT / "static" / "js" / n).read_text()
                        for n in ("mining.js", "mining_sites.js"))
    script = HARNESS + sources + "\n(()=>{\n" + CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


def test_price_history_modal_loaded_before_click():
    html = (ROOT / "static" / "index.html").read_text()
    assert "/static/js/pricehist.js" in html


BACK_CHECKS = """
MINE.view = "sites";
const fire = (ev, map) => handlers[ev].forEach(fn=>fn({target:{
  closest:sel=>map[sel]||null, id:map.id, value:map.value}}));

// The all-resources view has no back button.
MSITE.resource = ""; MSITE.sort = "danger"; MSITE.dir = 1;
renderMineSites();
assert.doesNotMatch(body.innerHTML, /id="msite-back"/);

// Picking a row shows it, sorted by ISK/h.
fire("click", {".msite-pick":{dataset:{res:"Kernite"}}});
assert.equal(MSITE.resource, "Kernite");
assert.equal(MSITE.sort, "isk");
assert.match(body.innerHTML, /id="msite-back"[^>]*>← All resources/);

// Picking another row from there keeps the original sort to go back to.
fire("click", {".msite-pick":{dataset:{res:"Omber"}}});
assert.deepEqual(MSITE.back, {sort:"danger", dir:1});

// Back clears the resource and restores the sort.
fire("click", {"#msite-back":{}});
assert.equal(MSITE.resource, "");
assert.equal(MSITE.sort, "danger");
assert.equal(MSITE.dir, 1);
assert.equal(MSITE.back, null);
assert.doesNotMatch(body.innerHTML, /id="msite-back"/);

// The dropdown: pick, then "Anything" goes back the same way.
fire("change", {id:"msite-resource", value:"Veldspar"});
assert.equal(MSITE.resource, "Veldspar");
fire("change", {id:"msite-resource", value:""});
assert.equal(MSITE.resource, "");
assert.equal(MSITE.sort, "danger");
"""


def test_back_button_returns_to_all_resources():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((ROOT / "static" / "js" / n).read_text()
                        for n in ("mining.js", "mining_sites.js"))
    script = HARNESS + sources + "\n(()=>{\n" + BACK_CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
