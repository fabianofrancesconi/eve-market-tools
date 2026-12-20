"""
A sudden, recent price rise must be treated with caution, not taken at face value.

The reported case: Capital Ancillary Current Router I traded flat at ~82.8M for a
month, then jumped to ~130M on Dec 9 and has been sliding since (110M, with a
72.5M fill on the last day). The ask (115.3M) is a price the market really paid
last week — so it isn't a troll listing to cap — but you sell after the build, so
the row is flagged, its tradeability scaled down, and the detail panel shows what
listing earns if the price settles back to the old ceiling.
"""
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import ind_core
import lp_core

_ROOT = Path(__file__).resolve().parent.parent
_IND_JS = _ROOT / "static" / "js" / "ind.js"
_LP_JS = _ROOT / "static" / "js" / "lp.js"

_spec = importlib.util.spec_from_file_location("lp_web", _ROOT / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)

# (date, average, highest, lowest, volume) in M ISK — the real Jita history.
_ROUTER = [
    ("2026-11-11", 83.6, 83.6, 83.6, 13), ("2026-11-12", 83.4, 83.5, 83.4, 6),
    ("2026-11-13", 79.4, 83.3, 71.8, 3), ("2026-11-14", 83.2, 83.2, 83.1, 6),
    ("2026-11-15", 83.0, 83.0, 83.0, 9), ("2026-11-16", 80.7, 82.8, 72.0, 5),
    ("2026-11-17", 82.7, 82.8, 82.7, 6), ("2026-11-18", 82.6, 82.6, 82.5, 5),
    ("2026-11-19", 82.4, 82.5, 82.4, 2), ("2026-11-20", 82.3, 82.3, 82.3, 4),
    ("2026-11-21", 82.2, 82.2, 82.2, 10), ("2026-11-22", 82.2, 82.2, 82.1, 20),
    ("2026-11-23", 81.4, 82.2, 71.8, 11), ("2026-11-24", 79.0, 82.6, 71.8, 3),
    ("2026-11-25", 82.8, 82.8, 82.8, 1), ("2026-11-26", 82.8, 82.8, 82.8, 3),
    ("2026-11-27", 82.8, 82.8, 82.8, 13), ("2026-11-28", 82.8, 82.8, 82.8, 5),
    ("2026-11-29", 82.8, 82.8, 82.8, 5), ("2026-11-30", 81.5, 82.8, 71.8, 9),
    ("2026-12-01", 82.8, 82.8, 82.8, 6), ("2026-12-02", 82.8, 82.8, 82.8, 3),
    ("2026-12-03", 82.8, 82.8, 82.8, 10), ("2026-12-04", 82.6, 82.8, 81.5, 10),
    ("2026-12-05", 82.8, 82.8, 82.8, 3), ("2026-12-06", 83.6, 84.2, 83.3, 9),
    ("2026-12-07", 84.4, 84.4, 84.2, 6), ("2026-12-08", 91.4, 97.9, 85.0, 8),
    ("2026-12-09", 129.8, 129.8, 129.8, 1), ("2026-12-10", 125.4, 126.8, 124.8, 4),
    ("2026-12-11", 123.7, 123.7, 123.7, 1), ("2026-12-12", 122.3, 122.5, 122.0, 7),
    ("2026-12-13", 121.0, 121.2, 120.2, 8), ("2026-12-14", 119.0, 119.8, 118.5, 5),
    ("2026-12-15", 110.3, 116.2, 72.5, 7),
]


def _hist(rows, scale=1e6):
    return [{"date": d, "average": a * scale, "highest": h * scale, "lowest": lo * scale,
             "volume": v, "order_count": 1} for d, a, h, lo, v in rows]


def _days(n, start="2026-11-11"):
    from datetime import date, timedelta
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


class TestPriceSpike:
    def test_router_spike_is_detected(self):
        sp = lp_core._price_spike(_hist(_ROUTER))
        assert sp is not None
        assert sp["base_high"] == pytest.approx(82.8e6, rel=0.01)
        assert sp["ratio"] == pytest.approx(1.48, abs=0.01)
        assert sp["days"] == 7                       # first above-ceiling day: Dec 9
        assert sp["peak"] == pytest.approx(129.8e6) and sp["last"] == pytest.approx(110.3e6)
        assert sp["recent_high"] == pytest.approx(122.5e6)

    def test_noisy_thin_market_is_not_a_spike(self):
        # Burst-Jammer-like: daily averages scatter 10K–55K around a stable level.
        import random
        random.seed(3)
        rows = []
        for d in _days(35):
            a = random.uniform(10e3, 55e3)
            rows.append((d, a, min(55e3, a * 1.3), a * 0.6, random.randint(1, 200)))
        assert lp_core._price_spike(_hist(rows, scale=1)) is None

    def test_flat_market_is_not_a_spike(self):
        rows = [(d, 100, 101, 99, 10) for d in _days(35)]
        assert lp_core._price_spike(_hist(rows)) is None

    def test_one_trade_is_not_a_trend(self):
        rows = [(d, 100, 101, 99, 10) for d in _days(34)] + [(_days(35)[-1], 200, 200, 200, 1)]
        assert lp_core._price_spike(_hist(rows)) is None

    def test_an_established_new_level_clears_the_flag(self):
        # The rise is 25 days old: the baseline has caught up, it's the new normal.
        rows = [(d, 100 if i < 10 else 150, 101 if i < 10 else 151, 99, 10)
                for i, d in enumerate(_days(35))]
        assert lp_core._price_spike(_hist(rows)) is None

    def test_no_history(self):
        assert lp_core._price_spike([]) is None


class TestCaution:
    def test_trade_factor(self):
        assert ind_core.spike_trade_factor(None) == 1.0
        assert ind_core.spike_trade_factor({"ratio": 1.48}) == pytest.approx(1 / 1.48)
        assert ind_core.spike_trade_factor({"ratio": 10}) == 0.3

    def test_entry_tradeability_scaled(self):
        sp = lp_core._price_spike(_hist(_ROUTER))
        plain = ind_core.liquidity_entry(1000, {})
        spiked = ind_core.liquidity_entry(1000, {}, 82.76e6, sp)
        assert spiked["tradeability"] == round(plain["tradeability"] / sp["ratio"])
        assert spiked["tradeability"] < plain["tradeability"]
        assert spiked["spike"] is sp

    def test_real_spike_is_not_capped_as_a_troll_listing(self):
        # Ask 125M is > 1.5× the 30-day median high (82.76M) — but the market
        # really paid ~122M this week, so the ask stands (and the row is flagged).
        sp = lp_core._price_spike(_hist(_ROUTER))
        assert ind_core.price_ceiling(82.76e6, sp) == sp["recent_high"]
        r = {"ask": 125e6, "out_qty": 1, "runs": 1, "total_cost": 89.67e6,
             "profit_patient": 125e6 * 0.92 - 89.67e6, "profit_instant": None,
             "build_time": 4800}
        ind_core.apply_liquidity(r, ind_core.liquidity_entry(6, {}, 82.76e6, sp))
        assert r["ask"] == 125e6 and "ask_capped" not in r
        assert r["spike"]["ratio"] == pytest.approx(1.48, abs=0.01)

    def test_troll_listing_is_still_capped_without_a_spike(self):
        r = {"ask": 25e6, "out_qty": 1, "runs": 1, "total_cost": 44.8e3,
             "profit_patient": 25e6 * 0.92 - 44.8e3, "profit_instant": None,
             "build_time": 1440}
        ind_core.apply_liquidity(r, ind_core.liquidity_entry(47, {}, 54.5e3, None))
        assert r["ask"] == 54.5e3 and r["ask_capped"] and r["spike"] is None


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


def _node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("spike", [None, {"ratio": 1.48}, {"ratio": 0.9}, {"ratio": 10}])
def test_js_spike_factor_matches_python(spike):
    js = _node(_extract_fn(_LP_JS.read_text(encoding="utf-8"), "_spikeFactor")
               + f"\nprocess.stdout.write(JSON.stringify(_spikeFactor({json.dumps(spike)})));")
    assert js == pytest.approx(ind_core.spike_trade_factor(spike))


@pytest.mark.parametrize("hist,spike", [(82.76e6, {"recent_high": 122.5e6}),
                                        (82.76e6, {"recent_high": 50e6}),
                                        (82.76e6, None), (None, {"recent_high": 9.0})])
def test_js_price_ceiling_matches_python(hist, spike):
    js = _node(_extract_fn(_IND_JS.read_text(encoding="utf-8"), "indPriceCeiling")
               + f"\nprocess.stdout.write(JSON.stringify(indPriceCeiling("
                 f"{json.dumps(hist)}, {json.dumps(spike)})));")
    assert js == ind_core.price_ceiling(hist, spike)


def test_tradeability_and_ui_apply_the_spike():
    lp = _LP_JS.read_text(encoding="utf-8")
    assert "_liveBookFactor(r, volTarget)*_spikeFactor(r.spike)" in lp
    ind = _IND_JS.read_text(encoding="utf-8")
    assert "r.spike=e.spike||null;" in ind            # fill poller carries it
    assert "ind-spike-warn" in ind and "If it settles back" in ind
    assert "listOverHigh && !d.spike" in ind          # spike alert replaces the generic one


def test_server_paths_fetch_spikes():
    import inspect
    assert "fetch_history_spikes" in inspect.getsource(lp_web._IndFillJob._fetch)
    assert "fetch_history_spikes" in inspect.getsource(lp_web.do_ind_liquidity)
    detail = inspect.getsource(lp_web.do_ind_detail)
    assert "fetch_history_spikes" in detail and 'detail["spike"]' in detail
    assert "spike_trade_factor(spike)" in detail
