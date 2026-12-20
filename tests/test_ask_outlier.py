"""
A lone troll/aspirational sell order must not become the "list & wait" price.

The reported case: Burst Jammer I in Jita had exactly one sell order — 7 units at
25,000,000 ISK — over a market whose 30-day median daily high is ~54.5K and which
trades ~47/day. The scan valued listing at the 25M ask: +22M profit per run, a
49,000% margin, and the row topped the ISK/hr ranking. A lowest ask more than
ASK_OUTLIER_FACTOR above the median daily high is now valued at that high.
"""
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import ind_core

_ROOT = Path(__file__).resolve().parent.parent
_IND_JS = _ROOT / "static" / "js" / "ind.js"

_spec = importlib.util.spec_from_file_location("lp_web", _ROOT / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)

FEE = 1 - 0.0585 - 0.021      # sales tax + broker → patient fee factor
COST = 44_800.0
HIGH = 54_500.0


def _row(ask=25_000_000.0, bid=12_700.0, runs=1, build_time=1440, bp_price=416_600.0):
    """A scan row shaped like evaluate_industry's, for 1× Burst Jammer I."""
    prof_p = ask * FEE - COST
    prof_i = bid * (1 - 0.0585) - COST
    return {
        "out_qty": 1, "runs": runs, "total_cost": COST, "ask": ask, "bid": bid,
        "build_time": build_time, "bp_price": bp_price,
        "profit_patient": prof_p, "profit_instant": prof_i,
        "profit_best": max(prof_p, prof_i),
        "total_profit_patient": prof_p * runs, "total_profit_instant": prof_i * runs,
        "margin_patient": prof_p / COST, "margin_instant": prof_i / COST,
        "margin_best": max(prof_p, prof_i) / COST,
        "isk_per_hour_patient": prof_p / (build_time / 3600),
        "isk_per_hour_best": max(prof_p, prof_i) / (build_time / 3600),
        "payback_runs": 1, "payback_runs_patient": 1,
    }


class TestListPriceCap:
    def test_troll_ask_is_capped_at_the_median_high(self):
        assert ind_core.list_price_cap(25_000_000.0, HIGH) == HIGH

    @pytest.mark.parametrize("ask", [HIGH * 0.8, HIGH, HIGH * 1.2, HIGH * 1.5])
    def test_normal_or_drifting_ask_stands(self, ask):
        assert ind_core.list_price_cap(ask, HIGH) is None

    @pytest.mark.parametrize("ask,high", [(None, HIGH), (25e6, None), (25e6, 0)])
    def test_missing_signal_never_caps(self, ask, high):
        assert ind_core.list_price_cap(ask, high) is None


class TestApplyAskCap:
    def test_burst_jammer_profit_becomes_realistic(self):
        r = _row(runs=3)
        ind_core.apply_ask_cap(r, HIGH)
        want = HIGH * FEE - COST
        assert r["ask"] == HIGH and r["ask_live"] == 25_000_000.0 and r["ask_capped"]
        assert r["profit_patient"] == pytest.approx(want)
        assert r["total_profit_patient"] == pytest.approx(want * 3)
        assert r["margin_patient"] == pytest.approx(want / COST)
        assert r["isk_per_hour_patient"] == pytest.approx(want / 0.4)
        # best is re-picked from the now-honest patient vs. the (losing) instant
        assert r["profit_best"] == pytest.approx(want)
        assert r["isk_per_hour_best"] == pytest.approx(want / 0.4)
        # a 416.6K BPO at ~5.4K/run takes ~78 runs to pay back, not 1
        assert r["payback_runs"] == r["payback_runs_patient"] == 78

    def test_capped_list_can_lose_and_best_falls_to_instant(self):
        r = _row(bid=50_000.0)
        ind_core.apply_ask_cap(r, 45_000.0)   # high barely above cost after fees
        assert r["profit_patient"] < 0
        assert r["profit_best"] == pytest.approx(r["profit_instant"])

    def test_idempotent_and_no_op_without_cap(self):
        r = _row()
        ind_core.apply_ask_cap(r, HIGH)
        snap = dict(r)
        ind_core.apply_ask_cap(r, HIGH)
        assert r == snap
        r2 = _row(ask=50_000.0)
        before = dict(r2)
        ind_core.apply_ask_cap(r2, None)
        assert r2 == before

    def test_apply_liquidity_caps_from_the_fill_entry(self):
        r = _row()
        e = ind_core.liquidity_entry(47, {"buy_volume": 355, "sell_volume": 7,
                                          "buy_max": 12_700.0, "sell_min": 25e6}, HIGH)
        assert e["hist_high"] == HIGH
        ind_core.apply_liquidity(r, e)
        assert r["ask"] == HIGH and r["profit_patient"] == pytest.approx(HIGH * FEE - COST)
        assert r["liq_loaded"] is True

    def test_apply_liquidity_without_history_leaves_ask(self):
        r = _row()
        ind_core.apply_liquidity(r, ind_core.liquidity_entry(47, {}))
        assert r["ask"] == 25_000_000.0 and "ask_capped" not in r


def _extract_fn(src, name):
    start = src.index("function " + name + "(")
    depth, i = 0, src.index("{", start)
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


@pytest.mark.parametrize("high", [HIGH, 45_000.0, 16_000_000.0, None])
def test_js_mirror_matches_python(high):
    """The fill poller patches rows client-side with applyAskCap — it must agree
    with ind_core.apply_ask_cap (which patches the saved scan) to the ISK."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = _IND_JS.read_text(encoding="utf-8")
    script = ("const IND_ASK_OUTLIER=%s;\n%s\nconst r=%s; applyAskCap(r, {hist_high:%s});\n"
              "process.stdout.write(JSON.stringify(r));"
              % (ind_core.ASK_OUTLIER_FACTOR,
                 _extract_fn(src, "indPriceCeiling") + "\n" + _extract_fn(src, "applyAskCap"),
                 json.dumps(_row(runs=2)), json.dumps(high)))
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    js = json.loads(out.stdout)
    py = _row(runs=2)
    ind_core.apply_ask_cap(py, ind_core.list_price_cap(py["ask"], high))
    assert js.keys() == py.keys()
    for k, v in py.items():
        assert js[k] == (pytest.approx(v) if isinstance(v, float) else v), k


def test_js_outlier_factor_matches_python():
    assert f"const IND_ASK_OUTLIER={ind_core.ASK_OUTLIER_FACTOR};" in _IND_JS.read_text(encoding="utf-8")


def test_fill_poller_and_detail_use_the_cap():
    src = _IND_JS.read_text(encoding="utf-8")
    assert "applyAskCap(r, e);\n            applyLiveDepth(r, e);" in src
    assert 'd.ask_capped?"at 30-day high":"at ask"' in src


def test_server_paths_fetch_highs_and_cap():
    import inspect
    detail = inspect.getsource(lp_web.do_ind_detail)
    assert "list_price_cap" in detail and '"ask_live"' in detail
    # the detail is BUILT from the capped price, not just warned about
    assert detail.index("list_price_cap") < detail.index("build_industry_detail(")
    fill = inspect.getsource(lp_web._IndFillJob._fetch)
    assert "fetch_history_highs" in fill and "highs.get(pid)" in fill
    assert "fetch_history_highs" in inspect.getsource(lp_web.do_ind_liquidity)
