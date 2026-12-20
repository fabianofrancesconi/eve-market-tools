"""Tests for contract_core: the pure public-contract price-signal logic.

Covers fee math, ESI-row normalization (both sale types + auction buyout
preference), single-item detection, store merge/dedup, the reference-price
window, and the per-type analysis (median/sigma/history).
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import contract_core as cc


def _obs(cid, price, type_id=94072, ctype="item_exchange",
         observed=None, last_seen=None, qty=1.0, n_items=1):
    items = [{"type_id": type_id, "quantity": qty, "is_blueprint_copy": True}]
    if n_items > 1:
        items.append({"type_id": 34, "quantity": 100.0, "is_blueprint_copy": None})
    return {
        "contract_id": cid, "type": ctype, "price": price, "volume": qty,
        "title": "", "issuer_id": 1, "date_issued": "2026-12-01T00:00:00Z",
        "date_expired": "2026-12-31T00:00:00Z", "items": items,
        "observed_at": observed or "2026-12-19T00:00:00Z",
        "last_seen": last_seen or "2026-12-19T00:00:00Z",
    }


class TestContractFee:
    def test_one_percent(self):
        assert cc.contract_fee(1_000_000) == 10_000.0

    def test_cap_at_500k(self):
        assert cc.contract_fee(100_000_000) == 500_000.0

    def test_none_in_none_out(self):
        assert cc.contract_fee(None) is None


class TestNormalizeContract:
    def test_item_exchange(self):
        o = cc.normalize_contract({
            "contract_id": 238449701, "type": "item_exchange",
            "price": 175_000_000.0, "volume": 0.01, "title": "",
            "issuer_id": 624445101,
            "date_issued": "2026-11-22T12:46:43Z",
            "date_expired": "2026-12-20T12:46:43Z"})
        assert o["contract_id"] == 238449701
        assert o["price"] == 175_000_000.0
        assert o["items"] == []

    def test_auction_prefers_buyout_ceiling(self):
        o = cc.normalize_contract({
            "contract_id": 1, "type": "auction",
            "price": 1_000.0, "buyout": 47_000_000_000.0})
        assert o["price"] == 47_000_000_000.0

    def test_auction_without_buyout_keeps_price(self):
        o = cc.normalize_contract({"contract_id": 1, "type": "auction",
                                  "price": 5_000.0})
        assert o["price"] == 5_000.0

    def test_missing_id_dropped(self):
        assert cc.normalize_contract({"type": "item_exchange", "price": 1.0}) is None

    def test_missing_price_is_none(self):
        o = cc.normalize_contract({"contract_id": 2, "type": "item_exchange"})
        assert o["price"] is None


class TestNormalizeItems:
    def test_maps_fields(self):
        out = cc.normalize_items([
            {"type_id": 94072, "quantity": 1, "is_blueprint_copy": True,
             "item_id": 123, "record_id": 456, "is_included": True}])
        assert out == [{"type_id": 94072, "quantity": 1.0,
                        "is_blueprint_copy": True}]

    def test_drops_rows_without_type(self):
        assert cc.normalize_items([{"quantity": 5}]) == []

    def test_empty(self):
        assert cc.normalize_items(None) == []


class TestIsSingleItem:
    def test_single(self):
        assert cc.is_single_item(_obs(1, 100.0)) is True

    def test_multi(self):
        assert cc.is_single_item(_obs(1, 100.0, n_items=2)) is False

    def test_no_items(self):
        assert cc.is_single_item({"items": []}) is False


class TestMergeObservations:
    def test_adds_new_and_dedupes(self):
        store = {"contracts": {}}
        o = _obs(1, 100.0)
        store, added = cc.merge_observations(store, [o], now_iso="2026-12-20T00:00:00Z")
        assert added == 1
        assert store["contracts"]["1"]["last_seen"] == "2026-12-20T00:00:00Z"
        # re-observe: no new key, last_seen moves, observed_at kept
        store, added = cc.merge_observations(store, [_obs(1, 100.0)],
                                             now_iso="2026-12-21T00:00:00Z")
        assert added == 0
        assert store["contracts"]["1"]["last_seen"] == "2026-12-21T00:00:00Z"
        assert store["contracts"]["1"]["observed_at"] == "2026-12-19T00:00:00Z"
        assert store["scans"] == 2

    def test_backfills_items(self):
        store = {"contracts": {}}
        bare = _obs(1, 100.0)
        bare["items"] = []
        cc.merge_observations(store, [bare], now_iso="2026-12-20T00:00:00Z")
        cc.merge_observations(store, [_obs(1, 100.0)],
                              now_iso="2026-12-21T00:00:00Z")
        assert store["contracts"]["1"]["items"][0]["type_id"] == 94072

    def test_skips_garbage(self):
        store = {"contracts": {}}
        store, added = cc.merge_observations(store, [None, {"no_id": 1}])
        assert added == 0


class TestReferencePrice:
    NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)

    def _store(self, *obs):
        store = {"contracts": {}}
        cc.merge_observations(store, list(obs), now_iso="2026-12-20T00:00:00Z")
        return store

    def test_median_of_single_item_asks(self):
        store = self._store(
            _obs(1, 100.0, last_seen="2026-12-19T00:00:00Z"),
            _obs(2, 200.0, last_seen="2026-12-18T00:00:00Z"),
            _obs(3, 300.0, last_seen="2026-12-17T00:00:00Z"))
        assert cc.reference_price(94072, store, now=self.NOW) == 200.0

    def test_ignores_multi_item(self):
        store = self._store(_obs(1, 999.0, n_items=2))
        assert cc.reference_price(94072, store, now=self.NOW) is None

    def test_ignores_other_type(self):
        store = self._store(_obs(1, 100.0, type_id=34))
        assert cc.reference_price(94072, store, now=self.NOW) is None

    def test_window_excludes_stale(self):
        # Seen 19 days before NOW, then dropped off the listing (no later
        # scans saw it) → last_seen stays at 12-01: outside a 14-day window,
        # inside 30.
        store = {"contracts": {}}
        cc.merge_observations(store, [_obs(1, 100.0)],
                              now_iso="2026-12-01T00:00:00Z")
        cc.merge_observations(store, [], now_iso="2026-12-20T00:00:00Z")
        assert cc.reference_price(94072, store, now=self.NOW,
                                  window_days=14) is None
        # …but a wider window catches it
        assert cc.reference_price(94072, store, now=self.NOW,
                                  window_days=30) == 100.0

    def test_no_data(self):
        assert cc.reference_price(94072, {"contracts": {}}, now=self.NOW) is None


class TestAnalyzeSeries:
    NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)

    def _store(self, *obs):
        store = {"contracts": {}}
        cc.merge_observations(store, list(obs), now_iso="2026-12-20T00:00:00Z")
        return store

    def test_stats(self):
        store = self._store(
            _obs(1, 100.0, observed="2026-12-18T00:00:00Z",
                 last_seen="2026-12-19T00:00:00Z"),
            _obs(2, 200.0, observed="2026-12-19T00:00:00Z",
                 last_seen="2026-12-18T00:00:00Z"))
        a = cc.analyze_series(store, now=self.NOW)
        t = a["types"]["94072"]
        assert t["n"] == 2
        assert t["min"] == 100.0 and t["max"] == 200.0
        assert t["median"] == 150.0
        assert t["sigma_pct"] is not None and t["sigma_pct"] > 0
        assert len(t["history"]) == 2
        assert t["history"][0]["ts"] < t["history"][1]["ts"]

    def test_single_point_no_sigma(self):
        store = self._store(_obs(1, 100.0))
        t = cc.analyze_series(store, now=self.NOW)["types"]["94072"]
        assert t["n"] == 1 and t["sigma_pct"] is None

    def test_multi_item_counted_separately(self):
        store = self._store(_obs(1, 100.0, n_items=2), _obs(2, 200.0, n_items=3))
        a = cc.analyze_series(store, now=self.NOW)
        assert a["types"] == {}
        assert a["n_multi"] == 2

    def test_empty_store(self):
        a = cc.analyze_series({"contracts": {}}, now=self.NOW)
        assert a["types"] == {} and a["n_multi"] == 0


class TestContractRevenue:
    def test_gross_minus_fee(self):
        assert cc.contract_revenue(10, 100_000.0) == 1_000_000.0 - 10_000.0

    def test_fee_cap_applies_to_batch(self):
        # 100 units x 1M = 100M gross; fee capped at 500k, not 1M
        assert cc.contract_revenue(100, 1_000_000.0) == 100_000_000.0 - 500_000.0

    def test_none_passthrough(self):
        assert cc.contract_revenue(None, 100.0) is None
        assert cc.contract_revenue(1, None) is None
