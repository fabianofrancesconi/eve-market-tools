"""Mined resources lost in a kill show as their own "Lost" bucket, with the kills."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

HARNESS = """
const assert = require("node:assert/strict");
const $ = () => null;
const document = {querySelectorAll:()=>[]};
const AUTH = {loggedIn:true};
const ACTIVE_TAB = "mine";
const authEsc = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll('"', "&quot;");
const fmtNum = String, fmtISK = v => String(Math.round(v));
const fetch = () => new Promise(()=>{});
const setTimeout = () => 0, clearTimeout = () => {};
"""

CHECKS = """
const row = {type_id:20, name:"Kernite", kind:"ore", mined_units:3080, sold_units:0, sold_isk:0,
  sold_share:0, listed_units:0, listed_isk:0, transit_units:0, transit_isk:0,
  stored_units:656, stored_isk:400000, lost_units:2000, lost_isk:1200000,
  other_units:424, other_isk:240000, unsold_units:1080, unsold_isk:640000,
  to_sell_units:656, to_sell_isk:400000, extra_units:0, price:600};
const p = {since:"2026-12-13", holdings_known:true, losses_known:true, types:[row],
  totals:{sold_isk:0, listed_isk:0, transit_isk:0, stored_isk:400000, lost_isk:1200000,
          other_isk:240000, unsold_isk:640000, to_sell_isk:400000},
  kills:[{id:123, t:"2026-12-14T12:00:00Z", isk:1200000, units:2000,
          ship_name:"Retriever", system_name:"Osmon"}]};
MINE.data = {pipeline:p, locations:[], status:[]};
_mineSellHtml = () => ""; _mineWhereHtml = () => "";
const html = _mineFlowHtml(p);
assert.match(html, />Lost\\s*<b>1200000<\\/b>/);                       // legend
assert.match(html, /<th class="num" data-tip="[^"]*killed[^"]*">Lost<\\/th>/);
assert.match(html, /class="num mine-lost">2000</);
assert.match(html, /href="https:\\/\\/zkillboard.com\\/kill\\/123\\/"/);
assert.match(html, /Retriever in Osmon/);
// Still to sell is what you still have (656 stored), not the lost or missing units.
assert.match(html, /<td class="num lg-dimval">400000<\\/td>/);

// No losses: no Lost column or legend entry.
const q = {...p, kills:[], types:[{...row, lost_units:0, lost_isk:0}],
           totals:{...p.totals, lost_isk:0}};
const h2 = _mineFlowHtml(q);
assert.doesNotMatch(h2, />Lost</);
// The ship's own value (zKillboard's hull + fit), per kill and in total.
const withShip = {...p, kills:[{...p.kills[0], ship_isk:50700000, total_isk:54200000}]};
const ks = _mineKillsHtml(withShip);
assert.match(ks, /\\(ships: 50700000\\)/);
assert.match(ks, /<b>1200000<\\/b> mined \\+ <b>50700000<\\/b> ship/);
assert.match(ks, /The Retriever itself \\(hull \\+ fitted modules\\) was worth 50700000; the whole wreck 54200000/);
// No value known (old kill, zKillboard not asked again yet): just the mined loss.
assert.doesNotMatch(_mineKillsHtml(p), /ship<\\/|ships:/);
// Couldn't check: say so.
assert.match(_mineKillsHtml({...q, losses_known:false}), /Couldn't check your losses/);
"""


def test_lost_bucket_and_kills():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = (ROOT / "static" / "js" / "mining.js").read_text(encoding="utf-8")
    script = HARNESS + src + "\n(()=>{\n" + CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr
