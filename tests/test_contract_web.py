"""Contract market web layer: the user-started scan job (Jita/The Forge, no
background loop), inferred sales across two scans, partial-listing safety, the
Industry planner's contract channel, and the "what to craft now" endpoint over
the account's saved Industry scan. ESI is stubbed: tests never touch the net."""
import importlib.util
import json
import time
from pathlib import Path

import pytest

import contract_core
from lp_core import JITA_REGION_ID

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("lp_web_contracts", _ROOT / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)


class _Resp:
    def __init__(self, data, status=200, pages=1):
        self._data, self.status_code = data, status
        self.headers = {"X-Pages": str(pages), "X-ESI-Error-Limit-Remain": "100"}

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._data

    def raise_for_status(self):
        if not self.ok:
            raise lp_web.requests.HTTPError(f"HTTP {self.status_code}")


class _FakeESI:
    """Public contracts for one region: ``listing`` = contract rows, ``items``
    = contract_id -> item rows. Counts item calls."""

    def __init__(self):
        self.listing, self.items, self.item_calls, self.fail_page = [], {}, 0, None

    def get(self, url, params=None, headers=None, timeout=None):
        if "/contracts/public/items/" in url:
            self.item_calls += 1
            cid = int(url.rstrip("/").split("/")[-1])
            if cid not in self.items:
                return _Resp(None, status=404)
            return _Resp(self.items[cid])
        assert f"/contracts/public/{JITA_REGION_ID}/" in url, url
        page = (params or {}).get("page", 1)
        if self.fail_page == page:
            return _Resp(None, status=503)
        return _Resp(self.listing, pages=1)


def _contract(cid, price, expired="2099-01-01T00:00:00Z"):
    return {"contract_id": cid, "type": "item_exchange", "price": price,
            "issuer_id": 9, "date_issued": "2026-12-01T00:00:00Z",
            "date_expired": expired}


@pytest.fixture
def esi(tmp_path, monkeypatch):
    fake = _FakeESI()
    monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(lp_web, "IND_LAST_SCAN_PATH", tmp_path / "ind_last_scan.json")
    monkeypatch.setattr(lp_web.pg_store, "enabled", lambda: False)
    monkeypatch.setattr(lp_web, "SESSION", fake)
    monkeypatch.setattr(lp_web, "_CONTRACT_STORES", {})
    monkeypatch.setattr(lp_web, "_CONTRACT_SIGNALS", {})
    monkeypatch.setattr(lp_web, "_CONTRACT_JOB", {"status": "idle"})
    monkeypatch.setattr(lp_web, "resolve_names",
                        lambda ids, s, c: {i: f"Name {i}" for i in ids})
    lp_web._REQUEST.account = None
    yield fake
    lp_web._REQUEST.account = None


def _wait_job():
    for _ in range(200):
        if lp_web._CONTRACT_JOB.get("status") != "running":
            return lp_web._CONTRACT_JOB
        time.sleep(0.01)
    raise AssertionError("scan job never finished")


def _set_clock(monkeypatch, iso):
    """Pin contract_core's 'now' so two scans land at distinct times."""
    from datetime import datetime
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    monkeypatch.setattr(contract_core, "_now", lambda: dt)


class TestScanJob:
    def test_region_is_the_forge(self):
        assert lp_web.CONTRACT_REGION == JITA_REGION_ID == 10000002

    def test_no_background_loop(self):
        assert not hasattr(lp_web, "_bg_contract_loop")
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        assert "name=\"contracts\"" not in src

    def test_scan_is_user_started_and_async(self, esi):
        esi.listing = [_contract(1, 1000.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 10, "is_included": True}]}
        out = lp_web.do_contract_market_refresh({})
        assert out["started"] is True
        job = _wait_job()
        assert job["status"] == "done", job
        assert job["result"]["items_fetched"] == 1
        sig = lp_web._contract_signals()
        assert sig["34"]["ask_min"] == 100.0          # per unit

    def test_second_click_while_running_does_not_start_another(self, esi):
        assert lp_web._CONTRACT_LOCK.acquire(blocking=False)
        try:
            out = lp_web.do_contract_market_refresh({})
            assert out["started"] is False
        finally:
            lp_web._CONTRACT_LOCK.release()

    def test_items_fetched_once(self, esi, monkeypatch):
        esi.listing = [_contract(1, 50.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 1}]}
        _set_clock(monkeypatch, "2026-12-19T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)
        _set_clock(monkeypatch, "2026-12-20T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)
        assert esi.item_calls == 1

    def test_vanished_contract_becomes_a_sale(self, esi, monkeypatch):
        esi.listing = [_contract(1, 500.0), _contract(2, 600.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 5}],
                     2: [{"type_id": 34, "quantity": 5}]}
        _set_clock(monkeypatch, "2026-12-19T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)
        esi.listing = [_contract(2, 600.0)]
        _set_clock(monkeypatch, "2026-12-20T00:00:00Z")
        info = lp_web._contract_scan_region(JITA_REGION_ID)
        assert info["gone"] == 1
        s = contract_core.type_signals(lp_web._contract_load(JITA_REGION_ID),
                                       now="2026-12-20T00:00:00Z")["34"]
        assert s["n_sold"] == 1 and s["sold_median"] == 100.0
        assert s["n_listed"] == 1 and s["ask_min"] == 120.0
        assert s["exit_price"] == 100.0

    def test_failed_listing_page_marks_nothing_sold(self, esi, monkeypatch):
        esi.listing = [_contract(1, 500.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 5}]}
        _set_clock(monkeypatch, "2026-12-19T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)
        esi.fail_page = 1
        lp_web.do_contract_market_refresh({})
        job = _wait_job()
        assert job["status"] == "error"
        rec = lp_web._contract_load(JITA_REGION_ID)["contracts"]["1"]
        assert rec["gone_at"] is None

    def test_store_persisted(self, esi, tmp_path):
        esi.listing = [_contract(1, 5.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 1}]}
        lp_web._contract_scan_region(JITA_REGION_ID)
        saved = json.loads((tmp_path / f"contract_market_{JITA_REGION_ID}.json").read_text(encoding="utf-8"))
        assert "1" in saved["contracts"] and saved["scans"] == 1


class TestEndpoints:
    def _two_scans(self, esi, monkeypatch, sold_price=1000.0, unit_qty=1):
        esi.listing = [_contract(1, sold_price * unit_qty), _contract(2, 5000.0)]
        esi.items = {1: [{"type_id": 34, "quantity": unit_qty}],
                     2: [{"type_id": 34, "quantity": 1}]}
        _set_clock(monkeypatch, "2026-12-13T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)
        esi.listing = [_contract(2, 5000.0)]
        _set_clock(monkeypatch, "2026-12-20T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)

    def test_market_table(self, esi, monkeypatch):
        self._two_scans(esi, monkeypatch)
        d = lp_web.do_contract_market({"window_days": ["30"]})
        assert d["scans"] == 2 and d["n_proven"] == 1
        (row,) = d["rows"]
        assert row["name"] == "Name 34" and row["n_sold"] == 1

    def test_type_evidence(self, esi, monkeypatch):
        self._two_scans(esi, monkeypatch)
        d = lp_web.do_contract_market_type({"key": ["34"]})
        assert sorted(c["outcome"] for c in d["contracts"]) == ["listed", "sold"]

    def test_reference_prices_feed_industry(self, esi, monkeypatch):
        self._two_scans(esi, monkeypatch)
        assert lp_web.contract_reference_prices() == {34: 1000.0}

    def test_opportunities_needs_login(self, esi):
        assert lp_web.do_contract_opportunities({}) == {"state": "login"}

    def _login(self):
        a = lp_web.Account(1)
        a.characters[1] = {"character_id": 1, "name": "Pilot", "scopes": [],
                           "refresh_token": "x"}
        a.active_char_id = 1
        lp_web._REQUEST.account = a
        return a

    def test_opportunities_need_an_industry_scan(self, esi):
        self._login()
        assert lp_web.do_contract_opportunities({})["state"] == "no_scan"

    def test_opportunities_from_saved_scan(self, esi, monkeypatch):
        self._two_scans(esi, monkeypatch)
        acct = self._login()
        row = {"product_id": 34, "blueprint_id": 35, "product_name": "Widget",
               "out_qty": 1, "total_cost": 400.0, "build_time": 3600,
               "buildable": True, "bp_price": None, "requires_invention": False,
               "owned_bp_me_te": True, "owned_is_bpo": True, "owned_max_runs": -1,
               "other_owners": [], "missing_price": False}
        lp_web._save_last_scan(acct, "ind", {"scanned_at": 1.0, "station_name": "Jita",
                                             "market_group": "all", "rows": [row]})
        d = lp_web.do_contract_opportunities({"wallet": ["1e9"], "window_days": ["30"]})
        assert d["state"] == "ok"
        (o,) = d["proven"]
        assert o["name"] == "Widget" and o["exit_price"] == 1000.0
        assert o["profit_run"] == pytest.approx(990.0 - 400.0)
        poor = lp_web.do_contract_opportunities({"wallet": ["100"]})
        assert poor["proven"] == [] and poor["excluded"]["unaffordable"] == 1

    def test_capital_hulls_need_the_structure_opt_in(self, esi, monkeypatch):
        self._two_scans(esi, monkeypatch)
        acct = self._login()
        monkeypatch.setattr(lp_web, "_structure_only_ids", lambda: {34})
        row = {"product_id": 34, "blueprint_id": 35, "product_name": "Widget",
               "out_qty": 1, "total_cost": 400.0, "build_time": 3600,
               "buildable": True, "bp_price": None, "requires_invention": False,
               "owned_bp_me_te": True, "owned_is_bpo": True, "owned_max_runs": -1,
               "other_owners": [], "missing_price": False}
        lp_web._save_last_scan(acct, "ind", {"scanned_at": 1.0, "rows": [row],
                                             "char_name": "Pilot", "skills_known": True})
        d = lp_web.do_contract_opportunities({})
        assert d["proven"] == [] and d["excluded"]["needs_structure"] == 1
        assert d["ind_char_name"] == "Pilot" and d["capitals"] is False
        d = lp_web.do_contract_opportunities({"capitals": ["1"]})
        assert [o["name"] for o in d["proven"]] == ["Widget"]

    def test_preview_scan_is_not_a_real_scan(self, esi):
        acct = self._login()
        lp_web._save_last_scan(acct, "ind", {"owned_only": True, "rows": [{"product_id": 1}]})
        assert lp_web.do_contract_opportunities({})["state"] == "no_scan"


class TestStructureOnlyIds:
    def test_capital_groups_from_the_sde(self, monkeypatch, tmp_path):
        import sqlite3
        db = tmp_path / "sde.sqlite"
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE types (type_id INTEGER, group_id INTEGER)")
        c.executemany("INSERT INTO types VALUES (?, ?)",
                      [(19720, 485), (23757, 547), (20185, 513), (587, 25)])
        c.commit(); c.close()

        def connect(_):
            conn = sqlite3.connect(db); conn.row_factory = sqlite3.Row
            return conn
        monkeypatch.setattr(lp_web.ind_core, "sde_age_seconds", lambda _: 1.0)
        monkeypatch.setattr(lp_web.ind_core, "connect_sde", connect)
        monkeypatch.setattr(lp_web.ind_core, "sde_meta", lambda _: {"built_at": "t"})
        monkeypatch.setattr(lp_web, "_STRUCTURE_ONLY_IDS", {})
        # dread + carrier only; a freighter (513) and a frigate build anywhere
        assert lp_web._structure_only_ids() == {19720, 23757}


class TestScanAccounting:
    def test_first_scan_counts_every_contract_new_despite_checkpoints(self, esi, monkeypatch):
        monkeypatch.setattr(lp_web, "CONTRACT_CHECKPOINT_EVERY", 2)
        esi.listing = [_contract(i, 10.0) for i in range(1, 8)]
        esi.items = {i: [{"type_id": 34, "quantity": 1}] for i in range(1, 8)}
        info = lp_web._contract_scan_region(JITA_REGION_ID)
        assert info["new_contracts"] == 7 and info["items_fetched"] == 7

    def test_unpriced_contracts_not_stored_or_fetched(self, esi):
        esi.listing = [_contract(1, 0.0),
                       {"contract_id": 2, "type": "auction", "price": 1.0,
                        "date_expired": "2099-01-01T00:00:00Z"}]
        lp_web._contract_scan_region(JITA_REGION_ID)
        assert esi.item_calls == 0
        assert lp_web._contract_load(JITA_REGION_ID)["contracts"] == {}


class TestCraftableFilter:
    def test_table_keeps_only_manufacturable_products(self, esi, monkeypatch):
        esi.listing = [_contract(1, 10.0), _contract(2, 10.0), _contract(3, 10.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 1}],          # craftable product
                     2: [{"type_id": 47000, "quantity": 1}],       # abyssal module
                     3: [{"type_id": 35, "quantity": 1, "is_blueprint_copy": True}]}
        lp_web._contract_scan_region(JITA_REGION_ID)
        monkeypatch.setattr(lp_web, "_craftable_ids", lambda: ({34}, {35}))
        d = lp_web.do_contract_market({})
        assert [r["key"] for r in d["rows"]] == ["34"]   # no abyssal, no BPC
        assert d["craftable_only"] is True

    def test_no_sde_means_no_filter(self, esi, monkeypatch):
        esi.listing = [_contract(2, 10.0)]
        esi.items = {2: [{"type_id": 47000, "quantity": 1}]}
        lp_web._contract_scan_region(JITA_REGION_ID)
        monkeypatch.setattr(lp_web, "_craftable_ids", lambda: None)
        d = lp_web.do_contract_market({})
        assert [r["key"] for r in d["rows"]] == ["47000"] and d["craftable_only"] is False
