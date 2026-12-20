"""Tests for contract_core: the "what to craft now" contract signal.

Covers fees, ESI normalisation (auction buyout, zero/absent prices), single-type
item summaries (unstacked lines, bundles, exchanges, BPCs), folding scans into
the store (inferred sales on a complete scan only), pruning, per-type signals
(per-unit price, sold vs expired, exit price, outliers, trend, weekly demand)
and craft_opportunities' gates, batch sizing and ranking.
"""
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import contract_core as cc

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
T0 = "2026-12-13T12:00:00Z"   # first scan, 7 days before NOW
T1 = "2026-12-20T12:00:00Z"   # latest scan (= NOW)


def _obs(cid, price, type_id=100, qty=1.0, bpc=False, ctype="item_exchange",
         expired="2026-12-30T00:00:00Z", observed=T0, last_seen=T0, gone=None):
    return {
        "contract_id": cid, "type": ctype, "price": price, "issuer_id": 1,
        "date_issued": "2026-12-01T00:00:00Z", "date_expired": expired,
        "item": {"type_id": type_id, "qty": qty, "bpc": bpc}, "n_lines": 1,
        "observed_at": observed, "last_seen": last_seen, "gone_at": gone,
    }


def _store(*obs, scans=2, since=T0, updated=T1):
    return {"since": since, "updated_at": updated, "scans": scans,
            "contracts": {str(o["contract_id"]): o for o in obs}}


# ── fees ─────────────────────────────────────────────────────────────────────

class TestFees:
    def test_one_percent(self):
        assert cc.contract_fee(1_000_000) == 10_000.0

    def test_cap(self):
        assert cc.contract_fee(100_000_000) == 500_000.0

    def test_none(self):
        assert cc.contract_fee(None) is None
        assert cc.contract_revenue(None, 5) is None

    def test_revenue_fee_once_per_contract(self):
        assert cc.contract_revenue(10, 1_000_000) == pytest.approx(9_900_000)
        assert cc.contract_revenue(100, 1_000_000) == pytest.approx(99_500_000)


# ── normalisation ────────────────────────────────────────────────────────────

class TestNormalizeContract:
    def test_item_exchange(self):
        o = cc.normalize_contract({"contract_id": 7, "type": "item_exchange",
                                   "price": 5e6, "date_expired": "x"})
        assert o["price"] == 5e6 and o["n_lines"] is None and o["item"] is None

    def test_auction_uses_buyout(self):
        o = cc.normalize_contract({"contract_id": 1, "type": "auction",
                                   "price": 1.0, "buyout": 9e6})
        assert o["price"] == 9e6

    def test_auction_without_buyout_has_no_price(self):
        # The starting bid (often 1 ISK) is not a price anyone sells at.
        o = cc.normalize_contract({"contract_id": 1, "type": "auction", "price": 1.0})
        assert o["price"] is None

    def test_zero_price_is_none(self):
        o = cc.normalize_contract({"contract_id": 1, "type": "item_exchange", "price": 0})
        assert o["price"] is None

    def test_missing_id(self):
        assert cc.normalize_contract({"type": "item_exchange"}) is None

    def test_carries_issuer_id(self):
        # Display needs the issuer to skip the viewer's own contracts.
        o = cc.normalize_contract({"contract_id": 7, "type": "item_exchange",
                                   "price": 5e6, "issuer_id": 42})
        assert o["issuer_id"] == 42

    def test_missing_issuer_id_is_none(self):
        o = cc.normalize_contract({"contract_id": 7, "type": "item_exchange",
                                   "price": 5e6})
        assert o["issuer_id"] is None


class TestSummarizeItems:
    def test_single_line(self):
        it, n = cc.summarize_items([{"type_id": 5, "quantity": 3, "is_included": True}])
        assert it == {"type_id": 5, "qty": 3.0, "bpc": False} and n == 1

    def test_unstacked_same_type_lines_sum(self):
        rows = [{"type_id": 5, "quantity": 1, "is_included": True}] * 6
        it, n = cc.summarize_items(rows)
        assert it["qty"] == 6.0 and n == 6

    def test_bundle_has_no_item(self):
        it, n = cc.summarize_items([{"type_id": 5, "quantity": 1},
                                    {"type_id": 6, "quantity": 1}])
        assert it is None and n == 2

    def test_exchange_request_has_no_item(self):
        # The issuer WANTS this item back: not an ISK sale.
        it, _ = cc.summarize_items([{"type_id": 5, "quantity": 1, "is_included": True},
                                    {"type_id": 5, "quantity": 1, "is_included": False}])
        assert it is None

    def test_bpc_counts_copies_runs_and_worst_me(self):
        it, _ = cc.summarize_items([
            {"type_id": 9, "quantity": -2, "is_blueprint_copy": True,
             "runs": 10, "material_efficiency": 10, "time_efficiency": 20},
            {"type_id": 9, "quantity": 1, "is_blueprint_copy": True,
             "runs": 5, "material_efficiency": 8, "time_efficiency": 16}])
        assert it == {"type_id": 9, "qty": 2.0, "bpc": True, "runs": 15, "me": 8, "te": 16}

    def test_bpc_without_runs_has_no_runs(self):
        it, _ = cc.summarize_items([{"type_id": 9, "quantity": 1, "is_blueprint_copy": True}])
        assert "runs" not in it

    def test_bpc_and_original_mixed_is_bundle(self):
        it, _ = cc.summarize_items([{"type_id": 9, "quantity": 1, "is_blueprint_copy": True},
                                    {"type_id": 9, "quantity": 1}])
        assert it is None

    def test_empty(self):
        assert cc.summarize_items([]) == (None, 0)

    def test_legacy_items_list_read(self):
        o = {"price": 10.0, "items": [{"type_id": 5, "quantity": 2}]}
        assert cc.unit_price(o) == 5.0


class TestSummarizeBuyItems:
    """Pure buy contracts (every line requested) are captured as bids, never
    as offers: summarize_items still says no, summarize_buy_items says yes."""

    def test_pure_buy_single_line(self):
        rows = [{"type_id": 5, "quantity": 3, "is_included": False}]
        it, n = cc.summarize_buy_items(rows)
        assert it == {"type_id": 5, "qty": 3.0, "bpc": False} and n == 1
        assert cc.summarize_items(rows)[0] is None  # still not an offer

    def test_unstacked_same_type_lines_sum(self):
        rows = [{"type_id": 5, "quantity": 1, "is_included": False}] * 6
        it, n = cc.summarize_buy_items(rows)
        assert it["qty"] == 6.0 and n == 6

    def test_mixed_exchange_has_no_buy_item(self):
        rows = [{"type_id": 5, "quantity": 1, "is_included": True},
                {"type_id": 5, "quantity": 1, "is_included": False}]
        assert cc.summarize_buy_items(rows)[0] is None

    def test_two_types_have_no_buy_item(self):
        rows = [{"type_id": 5, "quantity": 1, "is_included": False},
                {"type_id": 6, "quantity": 1, "is_included": False}]
        assert cc.summarize_buy_items(rows)[0] is None

    def test_bpc_buy_counts_copies_runs_and_worst_me(self):
        it, _ = cc.summarize_buy_items([
            {"type_id": 9, "quantity": 1, "is_blueprint_copy": True,
             "is_included": False, "runs": 10, "material_efficiency": 10,
             "time_efficiency": 20},
            {"type_id": 9, "quantity": 1, "is_blueprint_copy": True,
             "is_included": False, "runs": 5, "material_efficiency": 8,
             "time_efficiency": 16}])
        assert it == {"type_id": 9, "qty": 2.0, "bpc": True, "runs": 15,
                      "me": 8, "te": 16}

    def test_missing_is_included_is_not_a_pure_buy(self):
        assert cc.summarize_buy_items([{"type_id": 5, "quantity": 1}])[0] is None

    def test_empty(self):
        assert cc.summarize_buy_items([]) == (None, 0)


def _buy_obs(cid, reward, type_id=100, qty=1.0, expired="2026-12-30T00:00:00Z",
             gone=None, observed=T0, price=None, issuer=None):
    # Real ESI shape of a buy ("WTB") contract: price 0 (normalised to None),
    # the ISK the issuer offers in ``reward``.
    return {"contract_id": cid, "type": "item_exchange", "price": price,
            "reward": reward, "issuer_id": issuer,
            "date_issued": "2026-12-01T00:00:00Z", "date_expired": expired,
            "buy_item": {"type_id": type_id, "qty": qty, "bpc": False},
            "n_lines": 1, "observed_at": observed, "last_seen": observed,
            "gone_at": gone}


class TestBuyBids:
    """buy_bids aggregates still-listed pure buy contracts, highest bid
    first, and stays out of every sell-side signal."""

    def test_highest_first_and_aggregates(self):
        store = _store(_buy_obs(1, 200.0, qty=2.0), _buy_obs(2, 150.0))
        got = cc.buy_bids(store, now=T1)["100"]
        assert got["n_bids"] == 2 and got["best_bid"] == 150.0
        assert got["total_qty"] == 3.0
        assert [b["contract_id"] for b in got["bids"]] == [2, 1]
        assert got["bids"][0]["unit_price"] == 150.0

    def test_gone_and_expired_excluded(self):
        store = _store(_buy_obs(1, 100.0, gone="2026-12-19T00:00:00Z"),
                       _buy_obs(2, 100.0, expired="2020-01-01T00:00:00Z"),
                       _buy_obs(3, 700.0))
        got = cc.buy_bids(store, now=T1)["100"]
        assert [b["contract_id"] for b in got["bids"]] == [3]

    def test_sell_contracts_and_others_excluded(self):
        store = _store(_obs(1, 100.0), _buy_obs(2, 100.0, type_id=101))
        assert set(cc.buy_bids(store, now=T1)) == {"101"}

    def test_limit_caps_bids_but_not_counts(self):
        store = _store(*[_buy_obs(i, 100.0 + i) for i in range(1, 8)])
        got = cc.buy_bids(store, now=T1, limit=5)["100"]
        assert got["n_bids"] == 7 and len(got["bids"]) == 5
        assert got["best_bid"] == 107.0

    def test_own_issuer_excluded_unknown_issuer_kept(self):
        # The viewer is never their own counterparty; records without an
        # issuer_id are kept (fail-open — display-only, never hide a bid).
        store = _store(_buy_obs(1, 100.0, issuer=7),      # mine → skipped
                       _buy_obs(2, 200.0),                # no issuer → kept
                       _buy_obs(3, 300.0, issuer=8))      # someone else's
        got = cc.buy_bids(store, now=T1, exclude_issuer=7)["100"]
        assert [b["contract_id"] for b in got["bids"]] == [3, 2]
        assert got["n_bids"] == 2 and got["best_bid"] == 300.0

    def test_exclude_issuer_iterable_skips_every_linked_character(self):
        # An account is a set of linked characters: a bid issued by ANY of
        # them is the viewer's own, not outside demand. A scalar still works
        # (see above); an empty iterable excludes nothing.
        store = _store(_buy_obs(1, 100.0, issuer=7),    # linked char A
                       _buy_obs(2, 200.0, issuer=8),    # linked char B
                       _buy_obs(3, 300.0, issuer=9),    # a stranger
                       _buy_obs(4, 400.0))              # no issuer → kept
        got = cc.buy_bids(store, now=T1, exclude_issuer={7, 8})["100"]
        assert [b["contract_id"] for b in got["bids"]] == [4, 3]
        assert got["n_bids"] == 2 and got["best_bid"] == 400.0
        assert cc.buy_bids(store, now=T1,
                           exclude_issuer=set())["100"]["n_bids"] == 4

    def test_without_exclude_own_bids_shown(self):
        store = _store(_buy_obs(1, 100.0, issuer=7))
        assert cc.buy_bids(store, now=T1)["100"]["n_bids"] == 1

    def test_smallest_bid_qty_spans_all_bids_before_limit(self):
        # The smallest lot sits at the bottom of the unit-price sort and is
        # truncated away by limit=3 — the scalar must still see it, or the
        # "no bid can take this batch" claim would over-claim.
        store = _store(_buy_obs(1, 10000.0, qty=10.0),   # unit 1000 → shown
                       _buy_obs(2, 9000.0, qty=10.0),   # unit  900 → shown
                       _buy_obs(3, 8000.0, qty=10.0),   # unit  800 → shown
                       _buy_obs(4, 200.0, qty=2.0))     # unit  100 → truncated
        got = cc.buy_bids(store, now=T1, limit=3)["100"]
        assert [b["qty"] for b in got["bids"]] == [10.0, 10.0, 10.0]
        assert got["smallest_bid_qty"] == 2.0

    def test_bpc_bid_carries_copy_detail_when_present(self):
        obs = _buy_obs(1, 100.0)
        obs["buy_item"] = {"type_id": 100, "qty": 2.0, "bpc": True,
                           "runs": 15, "me": 8, "te": 16}
        bid = cc.buy_bids(_store(obs), now=T1)["100:bpc"]["bids"][0]
        assert (bid["runs"], bid["me"], bid["te"]) == (15, 8, 16)

    def test_bpc_bid_without_copy_detail_omits_keys(self):
        obs = _buy_obs(1, 100.0)
        obs["buy_item"] = {"type_id": 100, "qty": 2.0, "bpc": True}
        bid = cc.buy_bids(_store(obs), now=T1)["100:bpc"]["bids"][0]
        assert "runs" not in bid and "me" not in bid and "te" not in bid

    def test_buy_only_store_feeds_no_sell_signal(self):
        store = _store(_buy_obs(1, 100.0), _buy_obs(2, 120.0))
        assert cc.buy_item_of(_buy_obs(1, 100.0))["type_id"] == 100
        assert cc.buy_unit_price(_buy_obs(1, 200.0, qty=2.0)) == 100.0
        assert cc.item_of(_buy_obs(1, 100.0)) is None
        assert "100" not in cc.type_signals(store, now=T1)
        assert cc.reference_prices(cc.type_signals(store, now=T1)) == {}

    def test_merge_scan_copies_buy_item_on_first_items_fetch(self):
        s = {}
        first = cc.normalize_contract({"contract_id": 1, "type": "item_exchange",
                                       "price": 100.0,
                                       "date_expired": "2026-12-30T00:00:00Z"})
        cc.merge_scan(s, [first], T0)
        second = dict(first)
        second.update(buy_item={"type_id": 5, "qty": 2.0, "bpc": False},
                      n_lines=1, buy_item_checked=True)
        cc.merge_scan(s, [second], T1)
        rec = s["contracts"]["1"]
        assert rec["buy_item"] == {"type_id": 5, "qty": 2.0, "bpc": False}
        assert rec["item"] is None  # a bid never becomes an offer


# ── store folding ────────────────────────────────────────────────────────────

class TestMergeScan:
    def _listed(self, cid, **kw):
        o = cc.normalize_contract({"contract_id": cid, "type": "item_exchange",
                                   "price": 100.0, "date_expired": "2026-12-30T00:00:00Z"})
        o.update(kw)
        return o

    def test_add_then_refresh_keeps_observed_at(self):
        s = {}
        cc.merge_scan(s, [self._listed(1)], T0)
        _, st = cc.merge_scan(s, [self._listed(1, price=90.0)], T1)
        rec = s["contracts"]["1"]
        assert rec["observed_at"] == T0 and rec["last_seen"] == T1
        assert rec["price"] == 90.0 and st["added"] == 0
        assert s["scans"] == 2 and s["since"] == T0 and s["updated_at"] == T1

    def test_complete_scan_marks_missing_gone(self):
        s = {}
        cc.merge_scan(s, [self._listed(1), self._listed(2)], T0)
        _, st = cc.merge_scan(s, [self._listed(1)], T1)
        assert st["gone"] == 1
        assert s["contracts"]["2"]["gone_at"] == T1
        assert s["contracts"]["1"]["gone_at"] is None

    def test_partial_checkpoint_never_marks_gone(self):
        s = {}
        cc.merge_scan(s, [self._listed(1), self._listed(2)], T0)
        _, st = cc.merge_scan(s, [self._listed(1)], T1, complete=False)
        assert st["gone"] == 0 and s["contracts"]["2"]["gone_at"] is None
        assert s["scans"] == 1   # a checkpoint is not a scan

    def test_reappearing_contract_is_revived(self):
        s = {}
        cc.merge_scan(s, [self._listed(1)], T0)
        cc.merge_scan(s, [], "2026-12-15T00:00:00Z")
        cc.merge_scan(s, [self._listed(1)], T1)
        assert s["contracts"]["1"]["gone_at"] is None

    def test_items_backfilled_once(self):
        s = {}
        cc.merge_scan(s, [self._listed(1)], T0, complete=False)
        assert cc.needs_items(s["contracts"]["1"])
        cc.merge_scan(s, [self._listed(1, item={"type_id": 5, "qty": 1.0, "bpc": False},
                                       n_lines=1, buy_item_checked=True)], T1)
        assert not cc.needs_items(s["contracts"]["1"])
        assert s["contracts"]["1"]["item"]["type_id"] == 5

    def test_legacy_record_without_buy_flag_is_refetched_once(self):
        # Records stored before buy capture have n_lines but no
        # buy_item_checked: they must be re-fetched exactly once so a pure
        # buy contract already in the store can surface as a bid.
        s = {}
        legacy = self._listed(1, item=None, n_lines=1)
        legacy.pop("buy_item_checked", None)
        cc.merge_scan(s, [legacy], T0, complete=False)
        assert cc.needs_items(s["contracts"]["1"])
        cc.merge_scan(s, [self._listed(1, buy_item={"type_id": 5, "qty": 2.0,
                                                    "bpc": False},
                                       n_lines=1, buy_item_checked=True)], T1)
        rec = s["contracts"]["1"]
        assert rec["buy_item"] == {"type_id": 5, "qty": 2.0, "bpc": False}
        assert not cc.needs_items(rec)
        # A checked record that is neither sell nor buy (bundle/exchange)
        # stays settled: no endless re-fetch.
        settled = self._listed(2, item=None, buy_item=None, n_lines=3,
                               buy_item_checked=True)
        assert not cc.needs_items(settled)

    def test_issuer_id_backfilled_into_legacy_record(self):
        # Records stored before issuer_id existed lack the key entirely;
        # the next scan adopts it (pure backfill, is-not-None guarded).
        s = {}
        legacy = self._listed(1)
        del legacy["issuer_id"]
        cc.merge_scan(s, [legacy], T0)
        assert "issuer_id" not in s["contracts"]["1"]
        cc.merge_scan(s, [self._listed(1, issuer_id=42)], T1)
        assert s["contracts"]["1"]["issuer_id"] == 42

    def test_issuer_id_never_wiped_by_a_scan_that_lacks_it(self):
        s = {}
        cc.merge_scan(s, [self._listed(1, issuer_id=42)], T0)
        cc.merge_scan(s, [self._listed(1)], T1)   # ESI gave no issuer this time
        assert s["contracts"]["1"]["issuer_id"] == 42


class TestPrune:
    def test_drops_old_gone_and_gone_bundles(self):
        old = _obs(1, 10.0, gone="2026-11-01T00:00:00Z")
        bundle = {**_obs(2, 10.0, gone=T1), "item": None}
        live = _obs(3, 10.0)
        fresh_sale = _obs(4, 10.0, gone=T1)
        s = _store(old, bundle, live, fresh_sale)
        assert cc.prune(s, NOW) == 2
        assert set(s["contracts"]) == {"3", "4"}


# ── outcome & signals ────────────────────────────────────────────────────────

class TestOutcome:
    def test_listed(self):
        assert cc.outcome(_obs(1, 1.0), NOW) == "listed"

    def test_sold_before_expiry(self):
        assert cc.outcome(_obs(1, 1.0, gone=T1), NOW) == "sold"

    def test_gone_after_expiry_is_expired(self):
        o = _obs(1, 1.0, expired="2026-12-19T00:00:00Z", gone=T1)
        assert cc.outcome(o, NOW) == "expired"

    def test_still_listed_past_expiry_is_expired(self):
        o = _obs(1, 1.0, expired="2026-12-19T00:00:00Z")
        assert cc.outcome(o, NOW) == "expired"


class TestTypeSignals:
    def test_per_unit_price_from_stack(self):
        # 10 units for 1,000 ISK: the unit price is 100, not 1,000.
        sig = cc.type_signals(_store(_obs(1, 1000.0, qty=10)), NOW)["100"]
        assert sig["ask_min"] == 100.0 and sig["n_listed"] == 1

    def test_sold_and_exit_price_is_min_of_paid_and_cheapest_ask(self):
        s = _store(_obs(1, 120.0, gone=T1), _obs(2, 100.0, gone=T1),
                   _obs(3, 110.0, gone=T1), _obs(4, 105.0))
        sig = cc.type_signals(s, NOW)["100"]
        assert sig["n_sold"] == 3 and sig["sold_median"] == 110.0
        assert sig["exit_price"] == 105.0          # you'd have to match the 105 ask
        assert sig["proven"] is True

    def test_exit_is_paid_when_asks_are_higher(self):
        s = _store(_obs(1, 100.0, gone=T1), _obs(2, 500.0))
        assert cc.type_signals(s, NOW)["100"]["exit_price"] == 100.0

    def test_asks_alone_are_not_proven(self):
        sig = cc.type_signals(_store(_obs(1, 100.0)), NOW)["100"]
        assert sig["proven"] is False and sig["exit_price"] is None

    def test_sell_through_and_weekly_rate(self):
        s = _store(_obs(1, 100.0, qty=2, gone=T1), _obs(2, 200.0, qty=2, gone=T1),
                   _obs(3, 100.0, expired="2026-12-19T00:00:00Z", gone=T1))
        sig = cc.type_signals(s, NOW)["100"]
        assert sig["n_expired"] == 1
        assert sig["sell_through"] == pytest.approx(2 / 3)
        # 4 units sold over 7 observed days → 4/week.
        assert sig["units_per_week"] == pytest.approx(4.0)

    def test_single_scan_has_no_demand(self):
        s = _store(_obs(1, 100.0), scans=1)
        assert cc.coverage_days(s, NOW) == 0.0
        assert cc.type_signals(s, NOW)["100"]["units_per_week"] == 0.0

    def test_outlier_sale_ignored(self):
        s = _store(*[_obs(i, 100.0, gone=T1) for i in range(1, 4)],
                   _obs(9, 10_000.0, gone=T1))
        sig = cc.type_signals(s, NOW)["100"]
        assert sig["sold_median"] == 100.0 and sig["sold_high"] == 100.0

    def test_window_excludes_old_sales(self):
        s = _store(_obs(1, 100.0, gone="2026-12-01T00:00:00Z"), since="2026-11-20T00:00:00Z")
        assert cc.type_signals(s, NOW, window_days=7)["100"]["n_sold"] == 0

    def test_bpc_keyed_apart(self):
        s = _store(_obs(1, 100.0, type_id=9), _obs(2, 5.0, type_id=9, bpc=True))
        sig = cc.type_signals(s, NOW)
        assert sig["9"]["ask_min"] == 100.0 and sig["9:bpc"]["ask_min"] == 5.0

    def test_bundle_and_unpriced_ignored(self):
        bundle = {**_obs(1, 100.0), "item": None}
        unpriced = _obs(2, None)
        assert cc.type_signals(_store(bundle, unpriced), NOW) == {}

    def test_trend_up(self):
        days = ["2026-12-14", "2026-12-15", "2026-12-18", "2026-12-19"]
        prices = [100.0, 100.0, 120.0, 120.0]
        s = _store(*[_obs(i, p, gone=f"{d}T00:00:00Z") for i, (d, p) in enumerate(zip(days, prices))])
        sig = cc.type_signals(s, NOW)["100"]
        assert sig["trend"] == "up" and sig["trend_pct"] == pytest.approx(0.2)
        assert [h["price"] for h in sig["history"]] == prices

    def test_no_trend_from_a_single_scan(self):
        # Four sales all found by the same scan: their order is arbitrary, so
        # there is no "older vs newer" to compare.
        prices = [100.0, 100.0, 300.0, 300.0]
        s = _store(*[_obs(i, p, gone=T1) for i, p in enumerate(prices)])
        assert cc.type_signals(s, NOW)["100"]["trend"] is None

    def test_trend_needs_enough_sales(self):
        s = _store(_obs(1, 100.0, gone=T1), _obs(2, 200.0, gone=T1))
        assert cc.type_signals(s, NOW)["100"]["trend"] is None

    def test_reference_prices_only_proven_items(self):
        s = _store(_obs(1, 100.0, gone=T1), _obs(2, 50.0, type_id=200),
                   _obs(3, 7.0, type_id=300, bpc=True, gone=T1))
        assert cc.reference_prices(cc.type_signals(s, NOW)) == {100: 100.0}


# ── craft opportunities ──────────────────────────────────────────────────────

def _row(pid=100, cost=50.0, **kw):
    r = {"product_id": pid, "blueprint_id": pid + 1, "product_name": f"Item {pid}",
         "tech_level": 1, "out_qty": 1, "total_cost": cost, "build_time": 3600,
         "buildable": True, "bp_price": 1000.0, "bp_available": True,
         "requires_invention": False, "owned_bp_me_te": True, "owned_is_bpo": True,
         "owned_max_runs": -1, "other_owners": [], "missing_price": False,
         "profit_patient": None, "profit_instant": None}
    r.update(kw)
    return r


def _sig(**kw):
    s = {"type_id": 100, "bpc": False, "n_listed": 2, "ask_min": 110.0,
         "ask_median": 120.0, "n_sold": 5, "units_sold": 5, "sold_median": 100.0,
         "sold_low": 90.0, "sold_high": 110.0, "n_expired": 1, "sell_through": 5 / 6,
         "units_per_week": 5.0, "exit_price": 100.0, "proven": True,
         "trend": "flat", "trend_pct": 0.0, "last_sale": T1, "history": []}
    s.update(kw)
    return {str(s["type_id"]): s}


class TestCraftOpportunities:
    def test_profitable_proven_item(self):
        res = cc.craft_opportunities([_row()], _sig(), wallet=1e9)
        (o,) = res["proven"]
        assert o["exit_price"] == 100.0
        assert o["profit_run"] == pytest.approx(99.0 - 50.0)
        assert o["margin"] == pytest.approx(49.0 / 50.0)
        assert o["runs"] == 5                      # the week's demand
        assert o["expected_profit"] == pytest.approx(49.0 * 5)
        assert o["exit_basis"] == "median paid"

    def test_each_gate_counts_its_reason(self):
        rows = [
            _row(pid=1),                                    # no contracts
            _row(buildable=False),                          # skills
        ]
        sig = _sig()
        assert cc.craft_opportunities(rows[:1], sig)["excluded"]["no_contracts"] == 1
        assert cc.craft_opportunities(rows[1:], sig)["excluded"]["missing_skills"] == 1
        nobp = _row(owned_bp_me_te=False, bp_price=None)
        assert cc.craft_opportunities([nobp], sig)["excluded"]["no_blueprint"] == 1
        unpriced = _row(missing_price=True)
        assert cc.craft_opportunities([unpriced], sig)["excluded"]["unpriced_inputs"] == 1
        loss = _row(cost=99.0)
        assert cc.craft_opportunities([loss], sig)["excluded"]["unprofitable"] == 1
        poor = _row()
        assert cc.craft_opportunities([poor], sig, wallet=10.0)["excluded"]["unaffordable"] == 1

    def test_thin_margin_is_noise(self):
        # 99 revenue on 95 cost = 4.2%: below MIN_MARGIN.
        res = cc.craft_opportunities([_row(cost=95.0)], _sig())
        assert res["proven"] == [] and res["excluded"]["unprofitable"] == 1

    def test_bpo_purchase_counts_against_wallet(self):
        r = _row(owned_bp_me_te=False, bp_price=1000.0)
        assert cc.craft_opportunities([r], _sig(), wallet=1020.0)["excluded"]["unaffordable"] == 1
        (o,) = cc.craft_opportunities([r], _sig(), wallet=1100.0)["proven"]
        assert o["bpo_needed"] == 1000.0
        assert o["runs"] == 2                       # (1100 − 1000) / 50
        assert o["capital"] == pytest.approx(1000.0 + 100.0)

    def test_alt_owned_blueprint_needs_no_purchase(self):
        r = _row(owned_bp_me_te=False, other_owners=[{"name": "alt"}], bp_price=1e12)
        (o,) = cc.craft_opportunities([r], _sig(), wallet=100.0)["proven"]
        assert o["bpo_needed"] is None

    def test_invention_needs_no_blueprint(self):
        r = _row(owned_bp_me_te=False, bp_price=None, requires_invention=True, tech_level=2)
        (o,) = cc.craft_opportunities([r], _sig(), wallet=1e9)["proven"]
        assert o["requires_invention"] is True

    def test_unknown_wallet_skips_affordability(self):
        (o,) = cc.craft_opportunities([_row(cost=60.0)], _sig(), wallet=None)["proven"]
        assert o["runs"] == 5

    def test_batch_capped_by_line_time_and_bpc_runs(self):
        slow = _row(build_time=3 * 86400)          # 2 runs fit in a week
        (o,) = cc.craft_opportunities([slow], _sig(units_per_week=50.0))["proven"]
        assert o["runs"] == 2
        bpc = _row(owned_is_bpo=False, owned_max_runs=3)
        (o,) = cc.craft_opportunities([bpc], _sig(units_per_week=50.0))["proven"]
        assert o["runs"] == 3

    def test_batch_sized_in_units_not_runs(self):
        r = _row(out_qty=100, cost=5000.0)         # 100 units/run, 50 ISK each
        (o,) = cc.craft_opportunities([r], _sig(units_per_week=250.0))["proven"]
        assert o["runs"] == 2 and o["units"] == 200

    def test_unproven_tier_undercuts_cheapest_ask(self):
        sig = _sig(n_sold=0, units_sold=0, sold_median=None, exit_price=None,
                   proven=False, units_per_week=0.0)
        res = cc.craft_opportunities([_row()], sig)
        assert res["proven"] == []
        (o,) = res["unproven"]
        assert o["exit_price"] == 110.0 and o["runs"] == 1
        assert o["exit_basis"] == "undercut cheapest ask"

    def test_ranking_by_expected_profit_not_margin(self):
        # A: huge margin, 1 sale/week. B: modest margin, 20 sales/week.
        a = _row(pid=100, cost=10.0)
        b = _row(pid=200, cost=70.0)
        sig = {**_sig(units_per_week=1.0),
               **_sig(type_id=200, units_per_week=20.0)}
        res = cc.craft_opportunities([a, b], sig)
        assert [o["product_id"] for o in res["proven"]] == [200, 100]

    def test_market_better_flag(self):
        r = _row(profit_patient=500.0)
        (o,) = cc.craft_opportunities([r], _sig())["proven"]
        assert o["market_better"] is True and o["market_profit_run"] == 500.0

    def test_duplicate_product_keeps_cheaper_build(self):
        rows = [_row(cost=80.0, blueprint_id=1), _row(cost=50.0, blueprint_id=2)]
        res = cc.craft_opportunities(rows, _sig())
        assert res["checked"] == 1 and res["proven"][0]["blueprint_id"] == 2

    def test_limits(self):
        rows = [_row(pid=i) for i in range(1, 30)]
        sig = {}
        for i in range(1, 30):
            sig.update(_sig(type_id=i))
        res = cc.craft_opportunities(rows, sig, limit=10)
        assert len(res["proven"]) == 10 and res["n_proven"] == 29


# ── buy a blueprint copy, build, sell on the market ─────────────────────────

def _bpc_obs(cid, price, runs, me=10, te=20, bp=101, **kw):
    o = _obs(cid, price, type_id=bp, bpc=True, **kw)
    o["item"].update(runs=runs, me=me, te=te)
    return o


def _unowned_row(**kw):
    # Market: list nets 900/run more than the scan's 500 cost (materials 400 at
    # ME0 + job 100); 2 units/day traded.
    base = dict(owned_bp_me_te=False, bp_price=5e6, material_cost=400.0,
                job_cost=100.0, total_cost=500.0, me_used=0, te_used=0,
                profit_patient=900.0, profit_instant=300.0, daily_vol=40.0,
                build_time=3600)
    base.update(kw)
    return _row(**base)


class TestBpcOffers:
    def test_offers_sorted_by_per_run_price(self):
        s = _store(_bpc_obs(1, 1000.0, runs=10), _bpc_obs(2, 300.0, runs=1),
                   _bpc_obs(3, 800.0, runs=10, gone=T1))       # sold: not on offer
        sig = cc.type_signals(s, NOW)["101:bpc"]
        assert [o["contract_id"] for o in sig["offers"]] == [1, 2]
        assert sig["offers"][0]["per_run"] == 100.0


class TestBpcOpportunities:
    def _sig(self, *offers):
        return cc.type_signals(_store(*offers), NOW)

    def test_buy_copy_build_sell(self):
        sig = self._sig(_bpc_obs(1, 1000.0, runs=10, me=10))
        (o,) = cc.bpc_opportunities([_unowned_row()], sig, wallet=1e9)
        # ME10 materials: 400 * 0.9 = 360, + job 100 → 460/run.
        assert o["cost_run"] == pytest.approx(460.0)
        assert o["market_exit"] == "list" and o["unit_price"] == pytest.approx(1400.0)
        assert o["runs"] == 10
        assert o["profit"] == pytest.approx(10 * (1400.0 - 460.0) - 1000.0)
        assert o["capital"] == pytest.approx(1000.0 + 4600.0)

    def test_market_volume_caps_runs(self):
        sig = self._sig(_bpc_obs(1, 1000.0, runs=100))
        (o,) = cc.bpc_opportunities([_unowned_row(daily_vol=4.0)], sig)
        assert o["runs"] == 7          # 4/day × 7 × 25%

    def test_market_too_thin_for_one_run(self):
        sig = self._sig(_bpc_obs(1, 10.0, runs=5))
        assert cc.bpc_opportunities([_unowned_row(daily_vol=0.1)], sig) == []

    def test_copy_must_fit_the_wallet(self):
        sig = self._sig(_bpc_obs(1, 1000.0, runs=10))
        assert cc.bpc_opportunities([_unowned_row()], sig, wallet=1200.0) == []
        (o,) = cc.bpc_opportunities([_unowned_row()], sig, wallet=2000.0)
        assert o["runs"] == 2          # (2000 − 1000) / 460

    def test_owned_blueprint_skipped(self):
        sig = self._sig(_bpc_obs(1, 10.0, runs=10))
        assert cc.bpc_opportunities([_unowned_row(owned_bp_me_te=True)], sig) == []
        assert cc.bpc_opportunities([_unowned_row(other_owners=[{"name": "alt"}])], sig) == []

    def test_unprofitable_copy_skipped(self):
        sig = self._sig(_bpc_obs(1, 100_000.0, runs=10))
        assert cc.bpc_opportunities([_unowned_row()], sig) == []

    def test_picks_the_most_profitable_copy_not_the_cheapest(self):
        # 1-run copy at 50/run vs 10-run at 100/run: more runs win.
        sig = self._sig(_bpc_obs(1, 50.0, runs=1), _bpc_obs(2, 1000.0, runs=10))
        (o,) = cc.bpc_opportunities([_unowned_row()], sig)
        assert o["offer"]["contract_id"] == 2

    def test_t2_copy_replaces_invention(self):
        sig = self._sig(_bpc_obs(1, 1000.0, runs=10, me=2, te=4))
        r = _unowned_row(requires_invention=True, tech_level=2, invention_cost=300.0,
                         total_cost=800.0, profit_patient=600.0)
        (o,) = cc.bpc_opportunities([r], sig)
        assert o["cost_run"] == pytest.approx(400 * 0.98 + 100.0)   # no invention
        assert o["unit_price"] == pytest.approx(1400.0)

    def test_included_in_craft_opportunities(self):
        sig = self._sig(_bpc_obs(1, 1000.0, runs=10))
        res = cc.craft_opportunities([_unowned_row()], sig, wallet=1e9)
        assert res["n_bpc_buys"] == 1 and res["bpc_buys"][0]["blueprint_id"] == 101


# ── demand stability ─────────────────────────────────────────────────────────

def _days(*ds):
    return [f"2026-12-{d:02d}T12:00:00Z" for d in ds]


def _stab_store(sales, scan_days=(14, 15, 16, 17, 18, 19, 20), asks=()):
    """``sales``: [(day, unit_price)] each a contract issued the day before."""
    obs = [_obs(i, p, gone=f"2026-12-{d:02d}T12:00:00Z") for i, (d, p) in enumerate(sales, 1)]
    for o, (d, _) in zip(obs, sales):
        o["date_issued"] = f"2026-12-{d - 1:02d}T12:00:00Z"
    obs += [_obs(100 + i, p * q, qty=q) for i, (p, q) in enumerate(asks)]   # (unit, qty)
    s = _store(*obs, scans=len(scan_days), since=_days(scan_days[0])[0])
    s["scan_times"] = _days(*scan_days)
    return s


class TestStability:
    def test_watched_days_skip_first_scan_and_collapse_rescans(self):
        s = {"scan_times": _days(13, 14, 14, 15) + ["2026-11-01T00:00:00Z"]}
        assert cc.watched_days(s, NOW, 30) == {datetime(2026, 12, 14).date(),
                                               datetime(2026, 12, 15).date()}

    def test_regular(self):
        sig = cc.type_signals(_stab_store([(15, 100.0), (16, 102.0), (18, 98.0), (19, 100.0)]), NOW)["100"]
        assert sig["sale_days"] == 4 and sig["watched_days"] == 6
        assert sig["stability"] == "regular" and sig["stability_why"] == []
        assert sig["days_to_sell"] == pytest.approx(1.0)

    def test_slow_but_regular_seller_is_regular(self):
        # One sale every other day at the same price: regular, whatever the volume.
        sig = cc.type_signals(_stab_store([(15, 100.0), (17, 100.0), (19, 100.0)]), NOW)["100"]
        assert sig["sale_days"] == 3 and sig["stability"] == "regular"

    def test_one_off_burst(self):
        sig = cc.type_signals(_stab_store([(16, 100.0)] * 5), NOW)["100"]
        assert sig["stability"] == "one-off"

    def test_too_few_sale_days(self):
        sig = cc.type_signals(_stab_store([(15, 100.0), (19, 100.0)]), NOW)["100"]
        assert sig["stability"] == "irregular"
        assert sig["stability_why"] == ["bought on only 2 days"]

    def test_demand_that_dried_up(self):
        # Bought daily at first, nothing in the later half of the watch.
        sig = cc.type_signals(_stab_store([(15, 100.0), (16, 100.0), (17, 100.0)]), NOW)["100"]
        assert sig["stability"] == "irregular"
        assert any("dried up" in w for w in sig["stability_why"])

    def test_demand_that_just_started(self):
        sig = cc.type_signals(_stab_store([(18, 100.0), (19, 100.0), (20, 100.0)]), NOW)["100"]
        assert any("may be new" in w for w in sig["stability_why"])

    def test_prices_must_be_about_the_same(self):
        sales = [(15, 80.0), (16, 120.0), (17, 85.0), (18, 115.0), (19, 100.0)]
        sig = cc.type_signals(_stab_store(sales), NOW)["100"]
        assert sig["price_spread"] > cc.REGULAR_MAX_SPREAD
        assert sig["stability"] == "irregular"
        assert sig["stability_why"][0].startswith("prices paid vary ±")

    def test_falling_prices_are_not_regular(self):
        sales = [(15, 110.0), (16, 110.0), (18, 95.0), (19, 95.0)]
        sig = cc.type_signals(_stab_store(sales), NOW)["100"]
        assert "prices paid are falling" in sig["stability_why"]

    def test_too_early_to_tell(self):
        sig = cc.type_signals(_stab_store([(19, 100.0), (20, 100.0)], scan_days=(18, 19, 20)), NOW)["100"]
        assert sig["stability"] == "early"

    def test_queue_ahead_of_you(self):
        # 4 units sold over 6 days ≈ 4.67/wk; 7 units listed at or below the
        # exit price (99 cheapest ask → exit 99) wait ahead of yours.
        sales = [(15, 100.0), (16, 100.0), (18, 100.0), (19, 100.0)]
        sig = cc.type_signals(_stab_store(sales, asks=[(99.0, 3), (99.0, 4), (150.0, 10)]), NOW)["100"]
        assert sig["exit_price"] == 99.0
        assert sig["units_ahead"] == 7
        assert sig["weeks_ahead"] == pytest.approx(7 / sig["units_per_week"])

    def test_no_sales_no_verdict(self):
        sig = cc.type_signals(_stab_store([], asks=[(10.0, 1)]), NOW)["100"]
        assert sig["stability"] is None

    def test_merge_scan_records_scan_times(self, monkeypatch):
        monkeypatch.setattr(cc, "MAX_SCAN_TIMES", 2)
        s = {}
        for t in _days(1, 2, 3):
            cc.merge_scan(s, [], t)
        cc.merge_scan(s, [], "2026-12-04T00:00:00Z", complete=False)
        assert s["scan_times"] == _days(2, 3)


class TestStabilityInCraftList:
    def test_regular_outranks_a_bigger_one_off(self):
        steady = {**_sig(type_id=100, units_per_week=5.0), }
        steady["100"]["stability"] = "regular"
        burst = _sig(type_id=200, units_per_week=5.0)
        burst["200"]["stability"] = "one-off"
        rows = [_row(pid=100, cost=50.0), _row(pid=200, cost=20.0)]   # 200 earns more
        res = cc.craft_opportunities(rows, {**steady, **burst})
        assert [o["product_id"] for o in res["proven"]] == [100, 200]
        assert res["proven"][1]["expected_profit"] > res["proven"][0]["expected_profit"]

    def test_sold_by_estimate(self):
        sig = _sig(units_per_week=7.0, weeks_ahead=1.0, days_to_sell=2.0)
        (o,) = cc.craft_opportunities([_row(build_time=86400)], sig)["proven"]
        # 7 runs × 1 day on one line + 1 week queue + 2 days listing.
        assert o["runs"] == 7
        assert o["build_days"] == pytest.approx(7.0)
        assert o["sold_by_days"] == pytest.approx(7.0 + 7.0 + 2.0)

    def test_bpc_path_carries_market_stability(self):
        sig = cc.type_signals(_store(_bpc_obs(1, 1000.0, runs=10)), NOW)
        r = _unowned_row(tradeability=42, spike={"ratio": 1.6})
        (o,) = cc.bpc_opportunities([r], sig)
        assert o["tradeability"] == 42 and o["spike"]["ratio"] == 1.6


class TestWhatYouCanBuild:
    """The list only proposes builds this character can actually do."""

    def test_capital_hulls_need_a_structure(self):
        res = cc.craft_opportunities([_row()], _sig(), structure_only={100})
        assert res["proven"] == [] and res["excluded"]["needs_structure"] == 1

    def test_capitals_shown_when_you_have_a_structure(self):
        assert cc.craft_opportunities([_row()], _sig(), structure_only=set())["proven"]

    def test_t2_you_cannot_invent_is_left_out(self):
        r = _row(requires_invention=True, owned_bp_me_te=False, can_invent=False)
        res = cc.craft_opportunities([r], _sig())
        assert res["proven"] == [] and res["excluded"]["cant_invent"] == 1

    def test_t2_you_can_invent_is_kept(self):
        r = _row(requires_invention=True, owned_bp_me_te=False, can_invent=True)
        assert cc.craft_opportunities([r], _sig())["proven"]

    def test_holding_the_t2_copy_needs_no_invention(self):
        r = _row(requires_invention=True, owned_bp_me_te=True, can_invent=False)
        assert cc.craft_opportunities([r], _sig())["proven"]

    def test_missing_manufacturing_skills(self):
        res = cc.craft_opportunities([_row(buildable=False)], _sig())
        assert res["proven"] == [] and res["excluded"]["missing_skills"] == 1

    def test_wallet_too_small(self):
        res = cc.craft_opportunities([_row(cost=50.0)], _sig(), wallet=10.0)
        assert res["proven"] == [] and res["excluded"]["unaffordable"] == 1

    def test_copy_path_skips_capital_hulls(self):
        sig = cc.type_signals(_store(_bpc_obs(1, 1000.0, runs=10)), NOW)
        assert cc.bpc_opportunities([_unowned_row()], sig, structure_only={100}) == []
        assert cc.bpc_opportunities([_unowned_row()], sig)


class TestBuyContractReward:
    """The bid of a buy contract is its ``reward`` (what the issuer pays):
    ESI lists real WTB contracts with ``price`` 0. Regression for v1.173.10,
    which read the bid from ``price`` and so never saw a real one."""

    def test_normalize_keeps_reward_for_item_exchange(self):
        o = cc.normalize_contract({"contract_id": 1, "type": "item_exchange",
                                   "price": 0.0, "reward": 2.2e9})
        assert o["price"] is None and o["reward"] == 2.2e9

    def test_normalize_zero_or_missing_reward_is_none(self):
        for c in ({"contract_id": 1, "type": "item_exchange", "price": 5.0, "reward": 0.0},
                  {"contract_id": 1, "type": "item_exchange", "price": 5.0}):
            assert cc.normalize_contract(c)["reward"] is None

    def test_normalize_ignores_reward_outside_item_exchange(self):
        o = cc.normalize_contract({"contract_id": 1, "type": "auction",
                                   "buyout": 10.0, "reward": 99.0})
        assert o["reward"] is None

    def test_bid_is_reward_per_unit(self):
        assert cc.buy_unit_price(_buy_obs(1, 2.2e9, qty=500.0)) == 4.4e6

    def test_acceptor_pays_too_is_not_a_bid(self):
        # Requested items AND an ISK price from the acceptor: not a buy offer.
        assert cc.buy_unit_price(_buy_obs(1, None, price=100.0)) is None
        assert cc.buy_unit_price(_buy_obs(1, 50.0, price=100.0)) is None
        store = _store(_buy_obs(1, None, price=100.0))
        assert cc.buy_bids(store, now=T1) == {}

    def test_bid_total_is_the_reward(self):
        got = cc.buy_bids(_store(_buy_obs(1, 900.0, qty=3.0)), now=T1)["100"]
        assert got["bids"][0]["price"] == 900.0 and got["best_bid"] == 300.0

    def test_merge_refreshes_reward(self):
        store = _store(_buy_obs(1, 100.0))
        store["contracts"]["1"]["buy_item_checked"] = True
        upd = dict(_buy_obs(1, 150.0), buy_item_checked=True)
        cc.merge_scan(store, [upd], complete=False)
        assert store["contracts"]["1"]["reward"] == 150.0
