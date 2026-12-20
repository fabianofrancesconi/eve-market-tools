"""Exercise mining loading, refresh and retry UI with deferred API responses."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _run(checks, sites=False):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    harness = """
const assert = require("node:assert/strict");
const handlers = {};
const body = {innerHTML:"", addEventListener:(name, fn)=>{
  (handlers[name] ||= []).push(fn);
}};
const $ = () => body;
const document = {querySelectorAll:()=>[]};
const AUTH = {loggedIn:true};
const ACTIVE_TAB = "mine";
const authEsc = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll('"', "&quot;");
const fmtNum = String, fmtISK = String;
const pending = [], timers = [];
const fetch = url => new Promise((resolve, reject)=>pending.push({url, resolve, reject}));
const setTimeout = (fn, delay) => {timers.push({fn, delay}); return timers.length;};
const clearTimeout = () => {};
function click(id){
  handlers.click.forEach(fn=>fn({target:{closest:sel=>sel==="#"+id?{}:null}}));
}
"""
    sources = "\n".join(
        (ROOT / "static" / "js" / name).read_text(encoding="utf-8")
        for name in ("mining.js", "mining_sites.js")
    )
    setup = """
MINE.view = SITES ? "sites" : "tracker";
const state = SITES ? MSITE : MINE;
const load = quiet => SITES ? msiteLoad(quiet) : loadMining(false, quiet);
const render = () => SITES ? renderMineSites() : renderMining();
const refreshId = SITES ? "msite-refresh" : "mine-refresh";
const sample = SITES
  ? {origin:{name:"Jita"}, jumps:5, rows:[], resources:[], zkill:{pending:0}}
  : {types:[], status:[{has_scope:true}]};
function reply(i, data=sample, ok=true){
  pending[i].resolve({ok, status:ok?200:503, json:async()=>data});
}
"""
    script = (
        harness + sources + "\nconst SITES=" + str(sites).lower() + ";\n"
        + setup + "\n(async()=>{\n" + checks
        + "\n})().catch(err=>{console.error(err); process.exitCode=1;});"
    )
    result = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, timeout=30
    , encoding="utf-8")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("sites", [False, True])
def test_initial_load_and_background_refresh_keep_feedback_and_results(sites):
    _run("""
const first = load();
assert.equal(state.loading, true);
assert.match(body.innerHTML, /role="progressbar" aria-label="[^"]+"/);
assert.doesNotMatch(body.innerHTML, /aria-valuenow=/);
assert.match(body.innerHTML, /aria-label="Data sources"/);
assert.match(body.innerHTML, /disabled/);
assert.match(body.innerHTML, SITES ? /star map/ : /mining ledgers/);
reply(0); await first;
assert.equal(state.loading, false);
assert.match(body.innerHTML, /Last updated/);
assert.doesNotMatch(body.innerHTML, /role="progressbar"|disabled/);
const results = SITES ? /Nothing within 5 jumps matches/ : /Nothing mined in this range/;
assert.match(body.innerHTML, results);

const background = load(true);
assert.match(body.innerHTML, /role="progressbar"/);
assert.match(body.innerHTML, /mine-load-status is-refresh/);
assert.match(body.innerHTML, /Showing previous results/);
assert.match(body.innerHTML, results);
await load(true);
assert.equal(pending.length, 2, "background updates must not supersede an active request");
reply(1); await background;
assert.doesNotMatch(body.innerHTML, /role="progressbar"/);
assert.match(body.innerHTML, /Last updated/);
""", sites)


@pytest.mark.parametrize("sites", [False, True])
def test_refresh_button_and_failure_allow_retry_without_losing_results(sites):
    _run("""
state.data = sample;
render();
click(refreshId);
assert.equal(pending.length, 1);
assert.match(pending[0].url, SITES ? /\\/api\\/mining\\/sites\\?/ : /refresh=1/);
assert.match(body.innerHTML, /Refreshing/);
reply(0, {error:"upstream <unavailable>"});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(state.loading, false);
assert.equal(state.data, sample);
assert.match(body.innerHTML, /role="alert"/);
assert.match(body.innerHTML, /upstream &lt;unavailable>/);
assert.match(body.innerHTML, /Previous results are still shown/);
assert.doesNotMatch(body.innerHTML, /role="progressbar"|disabled/);

click(refreshId);
reply(1);
await new Promise(resolve=>setImmediate(resolve));
assert.equal(state.err, null);
assert.match(body.innerHTML, /Last updated/);
assert.doesNotMatch(body.innerHTML, /role="alert"/);
""", sites)


@pytest.mark.parametrize("sites", [False, True])
@pytest.mark.parametrize("failure", ["http", "network"])
def test_initial_failure_clears_progress_and_offers_retry(sites, failure):
    _run("""
const first = load();
""" + (
        'reply(0, {}, false);' if failure == "http"
        else 'pending[0].reject(new Error("offline"));'
    ) + """
await first;
assert.equal(state.loading, false);
assert.match(body.innerHTML, /Couldn't load/);
assert.match(body.innerHTML, /Use Refresh to try again/);
assert.doesNotMatch(body.innerHTML, /role="progressbar"|disabled/);
click(refreshId);
reply(1);
await new Promise(resolve=>setImmediate(resolve));
assert.equal(state.err, null);
assert.match(body.innerHTML, /Last updated/);
""", sites)


@pytest.mark.parametrize("sites", [False, True])
def test_new_filter_request_owns_loading_state(sites):
    _run("""
const old = load();
if(SITES) MSITE.jumps=8; else MINE.days="90";
const current = load();
reply(0); await old;
assert.equal(state.loading, true);
assert.equal(state.data, null);
assert.match(body.innerHTML, /role="progressbar"/);
assert.match(pending[1].url, SITES ? /jumps=8/ : /days=90/);
reply(1); await current;
assert.equal(state.loading, false);
assert.equal(state.data, sample);
""", sites)


def test_pending_kill_data_reports_real_counts_and_polls_automatically():
    _run("""
const first = load();
reply(0, {...sample, zkill:{pending:2, regions:3}});
await first;
assert.match(body.innerHTML, /1 of 3 regions ready/);
assert.match(body.innerHTML, /danger ratings may change/);
assert.equal(timers.length, 1);
assert.equal(timers[0].delay, 8000);
timers[0].fn();
assert.match(body.innerHTML, /role="progressbar"/);
reply(1);
await new Promise(resolve=>setImmediate(resolve));
assert.doesNotMatch(body.innerHTML, /regions ready|role="progressbar"/);
""", sites=True)


def test_locations_keep_resource_ship_recommendations_without_standalone_fleet():
    _run("""
const place={name:"Perimeter", jumps:1, level:"low", label:"Low danger"};
MSITE.data={...sample,
  fleet_known:true,
  fleet:[
    {name:"Ore Runner", hull:"Venture", character_name:"Miner", place:"Jita",
     yield:{ore:3200}, modules:[{name:"Miner I", count:2}], can:["ore"]},
    {name:"Idle ship", hull:"Retriever", place:"Jita", modules:[], can:[]}
  ],
  how:{ore:{short:"mining laser", modules:"Miner I", skill:"Mining"}},
  resources:[{name:"Veldspar", kind:"ore"}],
  grades:{Veldspar:[{name:"Veldspar", grade:"base", isk_m3:10}]},
  families:{Veldspar:{systems:1, nearest_place:place, safest:place}},
  pace:{ore:3200},
  rows:[{name:"Perimeter", region:"The Forge", sec:0.9, space:"high",
    jumps:1, hs_jumps:1, best:"Veldspar", isk_m3:10, isk_h:32000,
    danger:{level:"low", label:"Low danger", score:8, reasons:["High security"]},
    resources:[{name:"Veldspar", kind:"ore", need:"ore", source:"belt",
      ship:{i:0, yield:3200, jumps:2}, ships:1}]}]
};
render();
assert.doesNotMatch(body.innerHTML, /Your mining ships|msite-fleet|Ship missing|Idle ship/);
// Overview: the top pick names the resource, the place and your ship.
assert.match(body.innerHTML, /Top pick/);
assert.match(body.innerHTML, /Mine <span[^>]*><\\/span><b>Veldspar<\\/b> in <b>Perimeter<\\/b> with <b>Ore Runner \\(Venture\\)<\\/b>/);
assert.match(body.innerHTML, /Your options/);
assert.match(body.innerHTML, /2 jumps away/);
// The resource view lists its places, with the ship and what it needs.
MSITE.resource = "Veldspar"; MSITE.data = {...MSITE.data, resource:"Veldspar"};
render();
assert.match(body.innerHTML, /Best place for it/);
assert.match(body.innerHTML, /Best ship: <b>Ore Runner \\(Venture\\)<\\/b>/);
assert.match(body.innerHTML, /Needs: mining laser/);
assert.match(body.innerHTML, /1 place with Veldspar within 5 jumps/);
""", sites=True)
