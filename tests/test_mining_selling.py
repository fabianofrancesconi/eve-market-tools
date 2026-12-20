"""Behavioural tests for the Mining tab's Selling advice (static/js/mining.js).

``_mineSellRead`` feeds a mined resource into the Industry tracker's own pure
decider (``_repricePaysOff`` / ``_callVerdict`` and the queue + demand helpers),
so the hold / re-price / dump call means the same thing in both places. On top it
warns about a price set too high (well above the cheapest other seller, or out
of the market's flow) or too low (under what buy orders pay), and for stock that
isn't listed yet it suggests a list price or selling to buy orders.

Runs the real functions under node (skips cleanly if node isn't installed),
extracted with the tracker test's harness.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_reprice_logic import _extract_fn, _lib, _series

_ROOT = Path(__file__).resolve().parent.parent
_MINING_JS = (_ROOT / "static" / "js" / "mining.js").read_text(encoding="utf-8")
_SHARED_JS = (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")

JITA, AMARR = 60003760, 60008494
FEES = {"stax": 0.036, "bfee": 0.015}


def _read(ctx):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = "\n".join([
        _lib(),
        _extract_fn(_SHARED_JS, "fmtISK"), _extract_fn(_SHARED_JS, "fmtISKFull"),
        _extract_fn(_SHARED_JS, "fmtNum"),
        _extract_fn(_MINING_JS, "_mineSellRead"),
        "process.stdout.write(JSON.stringify(_mineSellRead(%s)));" % json.dumps(ctx),
    ])
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _mk(sell, buy=None, series=None, station=JITA):
    return {"station_id": station, "sell_book": sell, "buy_book": buy or [],
            "series": series if series is not None else _series(9.0, 12.0, vol=500_000)}


def _order(price, vol, loc=JITA, **kw):
    return {"price": price, "volume_remain": vol, "location_id": loc, **kw}


class TestListed:
    def test_cheapest_listing_holds_without_warnings(self):
        o = _order(11.0, 10_000)
        r = _read({"order": o, "ownOrders": [o], "fees": FEES,
                   "mk": _mk([[11.0, 10_000], [11.5, 50_000]], [[9.5, 1_000_000, 1]])})
        assert r["mode"] == "listed"
        assert r["atFront"] is True
        assert r["v"]["kind"] == "front" and r["v"]["action"] is None
        assert r["warnings"] == []

    def test_own_order_never_counts_as_competition(self):
        """Your order is the only seller → you're at the front, not 'behind'
        yourself."""
        o = _order(11.0, 10_000)
        r = _read({"order": o, "ownOrders": [o], "fees": FEES,
                   "mk": _mk([[11.0, 10_000]])})
        assert r["atFront"] is True and r["compAsk"] is None

    def test_far_above_cheapest_seller_warns_too_high(self):
        o = _order(14.0, 10_000)
        r = _read({"order": o, "ownOrders": [o], "fees": FEES,
                   "mk": _mk([[10.0, 2_000_000], [14.0, 10_000]], [[9.5, 1_000_000, 1]])})
        texts = [w["text"] for w in r["warnings"] if w["cls"] == "high"]
        assert texts and "40% above the cheapest other seller" in texts[0]
        assert r["ahead"] == 2_000_000

    def test_reprice_when_undercutting_pays(self):
        # A big queue at 10.50 in front of you, brisk demand down there: moving
        # to 10.49 beats waiting behind 3M units.
        o = _order(11.0, 50_000)
        r = _read({"order": o, "ownOrders": [o], "fees": FEES,
                   "mk": _mk([[10.5, 3_000_000], [11.0, 50_000]], [[9.0, 5_000_000, 1]],
                             _series(10.0, 11.0, vol=400_000))})
        assert r["v"]["action"] == "reprice"
        assert r["reprice"]["target"] == pytest.approx(10.49)

    def test_listed_under_buy_orders_warns_too_low_and_dumps(self):
        o = _order(9.0, 10_000)
        r = _read({"order": o, "ownOrders": [o], "fees": FEES,
                   "mk": _mk([[9.0, 10_000], [12.0, 1_000]], [[9.4, 1_000_000, 1]])})
        assert any(w["cls"] == "low" for w in r["warnings"])
        assert r["v"]["action"] == "dump"

    def test_off_hub_order_uses_its_own_standing(self):
        """An order in Amarr judged against the Jita book would count phantom
        competitors; it uses the server's queue standing instead."""
        o = _order(11.0, 10_000, loc=AMARR, is_best=False, queue_rank=3, queue_total=7)
        r = _read({"order": o, "ownOrders": [o], "fees": FEES,
                   "mk": _mk([[5.0, 9_000_000]])})
        assert r["standing"]["rank"] == 3
        assert r["v"]["kind"] == "offhub"
        assert not [w for w in r["warnings"] if w["cls"] == "high"]

    def test_no_market_yet_is_null(self):
        assert _read({"order": _order(1, 1), "fees": FEES, "mk": None}) is None


class TestUnlisted:
    def test_suggests_undercut_list_price(self):
        r = _read({"order": None, "qty": 20_000, "fees": FEES,
                   "mk": _mk([[11.0, 500_000]], [[9.0, 1_000_000, 1]])})
        assert r["mode"] == "unlisted"
        assert r["v"]["action"] == "list"
        assert r["target"] == pytest.approx(10.99)
        assert r["listNet"] == pytest.approx(10.99 * (1 - 0.036 - 0.015))
        assert r["instNet"] == pytest.approx(9.0 * (1 - 0.036))

    def test_dump_when_buy_orders_pay_about_a_listing(self):
        r = _read({"order": None, "qty": 20_000, "fees": FEES,
                   "mk": _mk([[10.0, 500_000]], [[9.95, 1_000_000, 1]])})
        assert r["v"]["action"] == "dump"

    def test_buy_orders_too_small_is_not_a_dump(self):
        """A bid that can't take most of the stock never sets the call."""
        r = _read({"order": None, "qty": 20_000, "fees": FEES,
                   "mk": _mk([[10.0, 500_000]], [[9.95, 1_000, 1]])})
        assert r["v"]["action"] == "list"
        assert any("only take" in w["text"] for w in r["warnings"])

    def test_min_volume_buyer_ignored(self):
        r = _read({"order": None, "qty": 5_000, "fees": FEES,
                   "mk": _mk([[10.0, 500_000]], [[9.99, 1_000_000, 60_000], [8.0, 1_000_000, 1]])})
        assert r["bid"] == pytest.approx(8.0)

    def test_slow_market_warns(self):
        r = _read({"order": None, "qty": 1_000_000, "fees": FEES,
                   "mk": _mk([[11.0, 10]], [], _series(10.0, 12.0, vol=1_000))})
        assert r["daysAll"] > 30
        assert any("days to absorb" in w["text"] for w in r["warnings"])

    def test_no_market_at_all(self):
        r = _read({"order": None, "qty": 10, "fees": FEES, "mk": _mk([], [], [])})
        assert r["v"]["kind"] == "nomarket"

    def test_nothing_to_sell_is_null(self):
        assert _read({"order": None, "qty": 0, "fees": FEES, "mk": _mk([[1.0, 1]])}) is None
