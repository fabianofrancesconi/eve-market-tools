"""The "Value mined per day" chart: one category bar per calendar day.

A datetime x-axis with only a couple of days drew hourly ticks under day-wide
bars and put the hover band beside the bar it described.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

HARNESS = """
const assert = require("node:assert/strict");
const chartEl = {clientWidth:800, innerHTML:""};
const $ = sel => sel === "#mine-chart" ? chartEl : null;
const document = {querySelectorAll:()=>[]};
const AUTH = {loggedIn:true};
const ACTIVE_TAB = "mine";
const authEsc = s => String(s);
const fmtNum = String, fmtISK = String;
const fetch = () => new Promise(()=>{});
const setTimeout = () => 0, clearTimeout = () => {};
const requestAnimationFrame = () => 0;
let captured = null;
class ApexCharts { constructor(el, opts){ captured = opts; } render(){} destroy(){} }
"""

CHECKS = """
// Gaps between mined days are filled with zero days, in order.
const filled = _mineChartDays([
  {date:"2026-12-10", isk:5, m3:1, by_kind:{ore:5}},
  {date:"2026-12-13", isk:7, m3:2, by_kind:{ice:7}},
]);
assert.deepEqual(filled.map(x=>x.date), ["2026-12-10","2026-12-11","2026-12-12","2026-12-13"]);
assert.equal(filled[1].isk, 0);
assert.deepEqual(_mineChartDays([]), []);

MINE.data = {kind_labels:{ore:"Ore", ice:"Ice"}, daily:[
  {date:"2026-12-13", isk:16e6, m3:1, by_kind:{ice:15.5e6, ore:0.5e6}},
  {date:"2026-12-14", isk:4.08e6, m3:9476, by_kind:{ore:4.08e6}},
]};
_mineDrawChart(["ore","ice"]);
assert.ok(captured, "chart rendered");
assert.equal(captured.xaxis.type, "category");
assert.equal(captured.xaxis.categories.length, 2);
assert.equal(captured.xaxis.crosshairs.width, "tickWidth");
assert.equal(captured.states.active.filter.type, "none");
assert.deepEqual(captured.series[0].data, [0.5e6, 4.08e6]);
assert.deepEqual(captured.series[1].data, [15.5e6, 0]);
// The tooltip describes the hovered day.
const tip = captured.tooltip.custom({dataPointIndex:1});
assert.match(tip, /Total: <b>4080000 ISK<\\/b>/);
"""


def test_daily_chart_uses_one_category_per_day():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = (ROOT / "static" / "js" / "mining.js").read_text(encoding="utf-8")
    script = HARNESS + sources + "\n(()=>{\n" + CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr
