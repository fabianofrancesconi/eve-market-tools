"""Broker + relist fees: wallet-journal ``brokers_fee`` rows, matched to products
via observed order issue/relist events, allocated across live lots and netted out
of realized profit (tracker + statistics)."""
import datetime
import importlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
lp_web = importlib.import_module("lp-web")
import ind_track
import sso_core

from tests.test_ind_stats import T0, DAY, _acct, _bind, _build, _fill, _store


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _jrow(rid, ts, amount, ref="brokers_fee"):
    return {"id": rid, "date": _iso(ts), "ref_type": ref, "amount": amount}


def _order(oid, tid, ts, price=1000.0, vol=10):
    return {"order_id": oid, "type_id": tid, "issued": _iso(ts), "price": price,
            "volume_remain": vol, "is_buy_order": False}


# ── pure primitives ──────────────────────────────────────────────────────────

def test_merge_broker_fees_keeps_only_brokers_fee_and_dedups():
    store = []
    rows = [_jrow(1, T0, -300.0), _jrow(2, T0, -50.0, "transaction_tax"),
            _jrow(3, T0, +900.0)]
    rows[2]["ref_type"] = "market_transaction"
    _, changed = ind_track.merge_broker_fees(store, rows, lp_web._parse_iso_ts)
    assert changed and [e["id"] for e in store] == [1] and store[0]["amount"] == 300.0
    _, changed = ind_track.merge_broker_fees(store, rows, lp_web._parse_iso_ts)
    assert not changed and len(store) == 1


def test_merge_order_issues_records_each_relist_once():
    store = []
    ind_track.merge_order_issues(store, [_order(7, 34, T0)], 1, lp_web._parse_iso_ts)
    ind_track.merge_order_issues(store, [_order(7, 34, T0)], 1, lp_web._parse_iso_ts)
    assert len(store) == 1
    # a relist moves ``issued`` → a second, distinct fee-causing event
    ind_track.merge_order_issues(store, [_order(7, 34, T0 + 3600)], 1, lp_web._parse_iso_ts)
    assert len(store) == 2
    buy = dict(_order(8, 34, T0), is_buy_order=True)
    ind_track.merge_order_issues(store, [buy], 1, lp_web._parse_iso_ts)
    assert len(store) == 2


def test_match_fees_pairs_by_time_and_unmatched_is_reported():
    issues = [{"key": "a", "ts": T0, "type_id": 34, "value": 10000.0},
              {"key": "b", "ts": T0 + 3600, "type_id": 35, "value": 20000.0}]
    fees = [{"id": 1, "ts": T0 + 2, "amount": 300.0},
            {"id": 2, "ts": T0 + 3601, "amount": 600.0},
            {"id": 3, "ts": T0 + 9 * 3600, "amount": 77.0}]
    by, un = ind_track.match_fees(fees, issues)
    assert by["34"][0]["amount"] == 300.0 and by["35"][0]["amount"] == 600.0
    assert un == 77.0


def test_match_fees_bulk_relist_pairs_by_size():
    """Two items relisted in the same second: the bigger fee belongs to the
    bigger order."""
    issues = [{"key": "s", "ts": T0, "type_id": 1, "value": 10000.0},
              {"key": "l", "ts": T0, "type_id": 2, "value": 90000.0}]
    fees = [{"id": 1, "ts": T0, "amount": 270.0}, {"id": 2, "ts": T0 + 1, "amount": 30.0}]
    by, un = ind_track.match_fees(fees, issues)
    assert by["2"][0]["amount"] == 270.0 and by["1"][0]["amount"] == 30.0 and un == 0


def test_allocate_fees_weights_by_unsold_units_at_fee_time():
    lots = [{"id": "old", "units": 10, "done_at": T0},
            {"id": "new", "units": 10, "done_at": T0 + DAY}]
    ev = [{"lot_id": "old", "ts": T0 + DAY + 10, "units": 10}]   # old sold out later
    # fee while both held in full → split evenly
    a, un = ind_track.allocate_fees(lots, [{"ts": T0 + DAY + 5, "amount": 100.0}], ev)
    assert a == {"old": 50.0, "new": 50.0} and un == 0
    # fee after old sold out → all on new
    a, _ = ind_track.allocate_fees(lots, [{"ts": T0 + 2 * DAY, "amount": 100.0}], ev)
    assert a == {"old": 0.0, "new": 100.0}
    # fee before any lot existed → unallocated
    a, un = ind_track.allocate_fees(lots, [{"ts": T0 - 5, "amount": 40.0}], ev)
    assert un == 40.0 and sum(a.values()) == 0


def test_sales_stats_subtracts_fees():
    evs = [{"build_id": "b", "type_id": 1, "name": "X", "ts": T0, "done_at": T0 - DAY,
            "units": 2, "net": 500.0, "cost": 200.0, "writeoff": 0.0},
           {"build_id": "b", "type_id": 1, "name": "X", "ts": T0, "done_at": T0 - DAY,
            "units": 0, "net": None, "cost": None, "writeoff": 0.0, "fee": 30.0}]
    st = ind_track.sales_stats(evs)
    assert st["totals"]["fees"] == 30.0 and st["totals"]["profit"] == 270.0
    assert st["products"][0]["profit"] == 270.0
    assert st["timeline"]["day"][0]["profit"] == 270.0


# ── end to end through the summary / stats endpoints ─────────────────────────

def _setup(monkeypatch, tmp_path):
    acct = _acct()
    _bind(monkeypatch, tmp_path, acct)
    monkeypatch.setattr(lp_web, "IND_BROKER_FEES_PATH", tmp_path / "fees.json")
    monkeypatch.setattr(lp_web, "IND_ORDER_ISSUES_PATH", tmp_path / "issues.json")
    monkeypatch.setattr(lp_web, "_account_wallet_tx_expires", lambda a: None)
    monkeypatch.setattr(lp_web, "_wallet_only_sale_pending", lambda a, l: False)
    # The recorders prune against the REAL clock (now - ts < FEE_KEEP), but the
    # fixtures are pinned to T0 (2026-08-03). Once T0 aged past the 120-day window
    # every recorded fee/issue was pruned on write and these tests silently broke
    # (from 2026-12-01). Widen the window so the fixed fixtures never age out.
    monkeypatch.setattr(ind_track, "FEE_KEEP", 100 * 365 * DAY)
    return acct


def test_summary_nets_listing_and_relist_fees_out_of_realized_profit(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    _store(acct, [_build("b1", 34, "Trit", 1, T0, cost=100.0)] ,
           {"34": [_fill(1, T0 + 100, 1, 1000.0)]})
    # listed once, relisted once → two issues, two journal fees
    lp_web._record_order_issues(acct, 1, [_order(9, 34, T0 + 10)])
    lp_web._record_order_issues(acct, 1, [_order(9, 34, T0 + 50)])
    lp_web._record_broker_fees(acct, 1, [_jrow(1, T0 + 10, -30.0), _jrow(2, T0 + 50, -20.0)])
    out = lp_web.do_ind_summary({})
    rz = out["builds"][0]["realized"]
    assert rz["fees"] == 50.0
    assert rz["profit"] == 1000.0 - 100.0 - 50.0
    assert out["totals"]["realized_fees"] == 50.0
    assert out["totals"]["realized_profit"] == 850.0


def test_summary_unmatched_fees_are_reported_not_booked(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    _store(acct, [_build("b1", 34, "Trit", 1, T0, cost=100.0)],
           {"34": [_fill(1, T0 + 100, 1, 1000.0)]})
    lp_web._record_broker_fees(acct, 1, [_jrow(1, T0 + 10, -30.0)])   # no order seen
    out = lp_web.do_ind_summary({})
    assert out["builds"][0]["realized"]["fees"] == 0.0
    assert out["totals"]["fees_unattributed"] == 30.0
    assert out["totals"]["realized_profit"] == 900.0


def test_stats_match_tracker_with_fees(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    _store(acct, [_build("b1", 34, "Trit", 1, T0, cost=100.0)],
           {"34": [_fill(1, T0 + 100, 1, 1000.0)]})
    lp_web._record_order_issues(acct, 1, [_order(9, 34, T0 + 10)])
    lp_web._record_broker_fees(acct, 1, [_jrow(1, T0 + 10, -30.0)])
    st = lp_web.do_ind_stats({})
    summ = lp_web.do_ind_summary({})
    assert st["totals"]["fees"] == 30.0
    assert st["totals"]["profit"] == summ["totals"]["realized_profit"] == 870.0


def test_archived_build_freezes_fees(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    _store(acct, [_build("b1", 34, "Trit", 1, T0, cost=100.0)],
           {"34": [_fill(1, T0 + 100, 1, 1000.0)]})
    lp_web._record_order_issues(acct, 1, [_order(9, 34, T0 + 10)])
    lp_web._record_broker_fees(acct, 1, [_jrow(1, T0 + 10, -30.0)])
    assert lp_web.do_ind_builds_archive({"id": ["b1"]}).get("ok")
    rz = lp_web.do_ind_summary({})["builds"][0]["realized"]
    assert rz["fees"] == 30.0 and rz["profit"] == 870.0
    assert lp_web.do_ind_stats({})["totals"]["profit"] == 870.0


# ── ESI journal fetch ────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, rows, pages):
        self._rows, self.headers = rows, {"X-Pages": str(pages)}

    def raise_for_status(self):
        pass

    def json(self):
        return self._rows


class _Sess:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None, **kw):
        self.calls.append(params["page"])
        return _Resp(self.pages[params["page"] - 1], len(self.pages))


def test_fetch_wallet_journal_walks_pages_until_known():
    s = _Sess([[{"id": 5}, {"id": 4}], [{"id": 3}, {"id": 2}], [{"id": 1}]])
    out = sso_core.fetch_wallet_journal("t", 1, s, known_ids={3, 2})
    assert s.calls == [1, 2] and [r["id"] for r in out] == [5, 4, 3, 2]
    s2 = _Sess([[{"id": 5}], [{"id": 4}]])
    assert len(sso_core.fetch_wallet_journal("t", 1, s2)) == 2


def test_ledger_shows_fees_column():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "static", "js", "summary.js"), encoding="utf-8").read()
    assert 'th("fees","Fees","num")' in src and "fees:rz.fees||0" in src


def test_sold_breakdown_line_lists_fees():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "static", "js", "ind.js"), encoding="utf-8").read()
    assert "fees:r.fees||0" in src and "− fees ${isk(rz.fees)}" in src


# ── planner: relist allowance ────────────────────────────────────────────────

def test_measured_relists_needs_enough_orders_then_counts_extra_listings(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    now = T0 + DAY
    assert lp_web._measured_relists(acct, now=now) == 0.0
    # 10 orders, 5 of them relisted once → 15 events / 10 orders → 0.5 extra
    for oid in range(10):
        lp_web._record_order_issues(acct, 1, [_order(oid, 34, now - 3600)])
    for oid in range(5):
        lp_web._record_order_issues(acct, 1, [_order(oid, 34, now - 600)])
    assert lp_web._measured_relists(acct, now=now) == 0.5


def test_relists_param_explicit_overrides_measured(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    assert lp_web._ind_params({"relists": ["2"]})["relists"] == 2.0
    assert lp_web._ind_params({})["relists"] == 0.0
    assert lp_web._ind_params({"relists": ["99"]})["relists"] == 5.0


def test_relists_reduce_patient_profit_only_in_scan_and_detail():
    from tests.test_ind_core import _bp, _prices, _ADJUSTED, _params
    import ind_core
    base = ind_core.evaluate_industry([_bp()], _prices(), _ADJUSTED, _params())[0]
    rel = ind_core.evaluate_industry([_bp()], _prices(), _ADJUSTED,
                                     _params(relists=2.0))[0]
    # ask 2000, broker 2%: two extra listings cost 2 × 2% × 2000 = 80 ISK
    assert base["profit_patient"] - rel["profit_patient"] == pytest.approx(80.0)
    assert rel["profit_instant"] == pytest.approx(base["profit_instant"])
    assert rel["isk_per_hour_patient"] < base["isk_per_hour_patient"]


def test_detail_reports_effective_and_base_broker_rate():
    from tests.test_ind_core import _bp, _prices, _params
    import ind_core
    d = ind_core.build_industry_detail(_bp(), _prices(), {}, {}, _params(relists=1.0))
    assert d["relists"] == 1.0
    assert d["broker_fee_base"] == pytest.approx(0.02)
    assert d["broker_fee"] == pytest.approx(0.04)


# ── statistics: fees, sales tax and price adjustments (relists) ──────────────

def test_match_fees_flags_relists_after_first_issue_of_an_order():
    issues = [{"key": "9:100", "ts": T0, "type_id": 34, "value": 1000.0, "cid": 1},
              {"key": "9:200", "ts": T0 + 3600, "type_id": 34, "value": 1000.0, "cid": 1},
              {"key": "7:100", "ts": T0 + 7200, "type_id": 35, "value": 1000.0, "cid": 1}]
    fees = [{"id": 1, "ts": T0, "amount": 30.0},
            {"id": 2, "ts": T0 + 3600, "amount": 30.0},
            {"id": 3, "ts": T0 + 7200, "amount": 30.0}]
    by, _ = ind_track.match_fees(fees, issues)
    assert [f["relist"] for f in by["34"]] == [False, True]
    assert by["35"][0]["relist"] is False


def test_allocate_fees_shares_sum_to_one_charge_per_fee():
    lots = [{"id": "a", "units": 10, "done_at": T0}, {"id": "b", "units": 10, "done_at": T0}]
    shares = []
    out, _ = ind_track.allocate_fees(
        lots, [{"ts": T0 + 5, "amount": 100.0, "relist": True}], [], shares=shares)
    assert out == {"a": 50.0, "b": 50.0}
    assert sum(s["frac"] for s in shares) == 1.0 and all(s["relist"] for s in shares)
    assert sum(s["amount"] for s in shares) == 100.0


def test_allocate_fifo_events_carry_sales_tax():
    lots = [{"id": "a", "units": 5, "cost_per_unit": 10.0, "sales_tax": 0.1, "done_at": 0}]
    ev = []
    ind_track.allocate_fifo(lots, [_fill(1, 10, 2, 100.0)], events=ev)
    assert ev[0]["tax"] == pytest.approx(20.0) and ev[0]["net"] == pytest.approx(180.0)


def test_scale_to_frozen_scales_tax_with_net():
    ev = [{"ts": 1, "units": 1, "net": 90.0, "cost": 5.0, "tax": 10.0}]
    out = ind_track.scale_to_frozen(ev, {"units": 2, "net": 180.0, "cost_of_sold": 10.0}, 9)
    assert out[0]["tax"] == pytest.approx(20.0)


def test_sales_stats_reports_gross_tax_fees_and_relists():
    base = {"build_id": "b", "type_id": 1, "name": "X", "done_at": T0 - DAY, "writeoff": 0.0}
    evs = [dict(base, ts=T0, units=2, net=900.0, cost=200.0, tax=100.0),
           dict(base, ts=T0, units=0, net=None, cost=None, fee=30.0, listings=1.0),
           dict(base, ts=T0 + DAY, units=0, net=None, cost=None, fee=10.0, relists=0.5),
           dict(base, ts=T0 + DAY, units=0, net=None, cost=None, fee=10.0, relists=0.5)]
    st = ind_track.sales_stats(evs)
    t = st["totals"]
    assert t["gross"] == 1000.0 and t["tax"] == 100.0 and t["fees"] == 50.0
    assert t["listings"] == 1.0 and t["relists"] == 1.0
    # Sales − cost − tax − fees = profit
    assert t["profit"] == pytest.approx(1000.0 - 200.0 - 100.0 - 50.0)
    days = st["timeline"]["day"]
    assert days[0]["gross"] == 1000.0 and days[0]["tax"] == 100.0 and days[0]["fees"] == 30.0
    assert days[1]["relists"] == 1.0 and days[1]["fees"] == 20.0


def test_stats_count_listings_and_relists(monkeypatch, tmp_path):
    acct = _setup(monkeypatch, tmp_path)
    _store(acct, [_build("b1", 34, "Trit", 1, T0, cost=100.0, tax=0.05)],
           {"34": [_fill(1, T0 + 100, 1, 1000.0)]})
    for dt in (10, 50, 80):                          # listed, then two price changes
        lp_web._record_order_issues(acct, 1, [_order(9, 34, T0 + dt)])
    lp_web._record_broker_fees(acct, 1, [_jrow(1, T0 + 10, -30.0), _jrow(2, T0 + 50, -5.0),
                                         _jrow(3, T0 + 80, -5.0)])
    st = lp_web.do_ind_stats({})
    t = st["totals"]
    assert t["listings"] == 1.0 and t["relists"] == 2.0 and t["fees"] == 40.0
    assert t["gross"] == pytest.approx(1000.0) and t["tax"] == pytest.approx(50.0)
    assert t["profit"] == pytest.approx(1000.0 - 50.0 - 100.0 - 40.0)
    assert st["products"][0]["relists"] == 2.0


def test_archiving_does_not_double_count_a_shared_fee(monkeypatch, tmp_path):
    """A fee charged while two batches were held is split between them. Once one
    is archived its half is frozen with it — the survivor must not get the whole
    fee again (it used to: a 40 ISK fee booked as 60)."""
    acct = _setup(monkeypatch, tmp_path)
    _store(acct, [_build("a", 34, "Trit", 1, T0, cost=100.0),
                  _build("b", 34, "Trit", 1, T0 + 10, cost=100.0)],
           {"34": [_fill(1, T0 + 100, 1, 1000.0)]})
    lp_web._record_order_issues(acct, 1, [_order(9, 34, T0 + 50)])
    lp_web._record_broker_fees(acct, 1, [_jrow(1, T0 + 50, -40.0)])
    assert lp_web.do_ind_builds_archive({"id": ["a"]}).get("ok")
    summ = lp_web.do_ind_summary({})
    assert summ["totals"]["realized_fees"] == pytest.approx(40.0)
    st = lp_web.do_ind_stats({})
    assert st["totals"]["fees"] == pytest.approx(40.0)
    assert st["totals"]["listings"] == pytest.approx(1.0)
    assert st["totals"]["profit"] == pytest.approx(summ["totals"]["realized_profit"])


def test_stats_ui_shows_fees_and_relists():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "static", "js", "stats.js"), encoding="utf-8").read()
    assert 'read("Fees paid"' in src and 'read("Relists"' in src
    assert 'th("fees","Fees","num")' in src and 'th("relists","Relists","num")' in src
    assert "fees:{label:\"Fees\"" in src and "relists:{label:\"Relists\"" in src
