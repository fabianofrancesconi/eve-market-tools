"""Max-cargo / Max-both run sizing in the industry detail panel (ind.js).

A run occupies max(input m³, output m³) of cargo-hold space — one trip hauls
materials in OR product out, and the bigger side is the binding constraint.
The Nereus case made this concrete: ~1 000 m³ of inputs in vs a 20 000 m³
packaged ship out, so sizing on input alone offered ~20x too many runs.

The sizing block is plain JS with no dependencies, so we extract it from the
source and run it under node with a few scenarios. Skips cleanly if node
isn't installed.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_IND_JS = _ROOT / "static" / "js" / "ind.js"

_START = "const cargoCap="
_END = "// Cumulative runs delivered"


def _extract_sizing():
    """Pull the cargo-sizing consts (cargoCap → maxBothRuns) out of ind.js."""
    src = _IND_JS.read_text(encoding="utf-8")
    start = src.index(_START)
    end = src.index(_END, start)
    return src[start:end]


def _run(scenarios):
    """Run the extracted sizing block under node. Each scenario is a tuple
    (inVolRun, outVolRun, maxIskRuns, cargoCapPref, hasGetPref, caps);
    returns one dict per scenario with perRunVol, cargoCap and the
    maxCargoRuns result for every cap probed."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    block = _extract_sizing()
    cases = []
    for i, (inv, outv, isk, cap, has_pref, caps) in enumerate(scenarios):
        cases.append(f"""
function scenario{i}(inVolRun, outVolRun, maxIskRuns) {{
  const getPref = {json.dumps(has_pref)} ? ((k, d) => {json.dumps(cap)}) : undefined;
{block}
  return {{perRunVol, cargoCap,
           cargo: {json.dumps(caps)}.map(c => maxCargoRuns(c)),
           both: {json.dumps(caps)}.map(c => maxBothRuns(c))}};
}}
results.push(scenario{i}({json.dumps(inv)}, {json.dumps(outv)}, {json.dumps(isk)}));""")
    script = ("const results = [];\n" + "\n".join(cases) +
              "\nprocess.stdout.write(JSON.stringify(results));\n")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                         timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_source_guards_use_per_run_volume():
    # The button-disable, Max-both render, and apply guards must all key off
    # perRunVol (max of input/output), not input alone.
    src = _IND_JS.read_text(encoding="utf-8")
    assert 'ind-d-max-cargo"${perRunVol>0?"' in src
    assert "(maxIskRuns!=null&&perRunVol>0)" in src
    assert "if(perRunVol<=0) return;" in src
    assert 'ind-d-max-cargo"${inVolRun>0?' not in src


def test_output_binds_when_bigger_than_input():
    # Nereus: ~1 017 m³ of materials in, 20 000 m³ packaged ship out. A
    # 50 000 m³ hold fits 2 runs — the old input-only sizing said 49. Any
    # positive cap still yields at least 1 run (pre-existing floor).
    caps = [0, 1, 5000, 20000, 50000, 100000]
    (r,) = _run([(1017.0, 20000.0, None, None, False, caps)])
    assert r["perRunVol"] == 20000.0
    assert r["cargo"] == [None, 1, 1, 1, 2, 5]


def test_input_binds_when_bigger_than_output():
    caps = [0, 4999, 5000, 12000]
    (r,) = _run([(5000.0, 100.0, None, None, False, caps)])
    assert r["perRunVol"] == 5000.0
    assert r["cargo"] == [None, 1, 1, 2]


def test_unknown_output_falls_back_to_input():
    caps = [0, 1000, 5000]
    (r,) = _run([(1000.0, None, None, None, False, caps)])
    assert r["perRunVol"] == 1000.0
    assert r["cargo"] == [None, 1, 5]


def test_zero_volumes_give_no_sizing():
    caps = [0, 1, 50000]
    (r,) = _run([(0.0, 0.0, None, None, False, caps)])
    assert r["perRunVol"] == 0
    assert all(c is None for c in r["cargo"])


def test_max_both_takes_the_fewer_limit():
    caps = [50000]
    # Nereus runs: cargo 50 000 → 2 runs; wallet affords 3 → both = 2.
    (r,) = _run([(1017.0, 20000.0, 3, None, False, caps)])
    assert r["both"] == [2]
    # Wallet tighter than cargo: wallet wins.
    (r,) = _run([(1017.0, 20000.0, 1, None, False, caps)])
    assert r["both"] == [1]
    # No wallet info → no combined cap.
    (r,) = _run([(1017.0, 20000.0, None, None, False, caps)])
    assert r["both"] == [None]


def test_cargo_cap_pref_seeds_the_box():
    (r,) = _run([(1000.0, None, None, 7500.0, True, [5000])])
    assert r["cargoCap"] == 7500.0