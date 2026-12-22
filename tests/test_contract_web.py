"""Contract market web layer: the background sentry (settings-chosen schedule,
dormant until armed), the scan job (Jita/The Forge), inferred sales across two
scans, partial-listing safety, the Industry planner's contract channel, and
the "what to craft now" endpoint over the account's saved Industry scan.
ESI is stubbed: tests never touch the net."""
import importlib.util
import json
import threading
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
    # Sentry state is deployment-global module state: fresh deadline (dormant),
    # the config blob inside tmp_path (the path is captured at import time, so
    # patching CACHE_DIR alone does not redirect it) and a clean wake event —
    # no test ever sees another test's arming.
    monkeypatch.setattr(lp_web, "SENTRY_CONFIG_PATH", tmp_path / "sentry_config.json")
    monkeypatch.setattr(lp_web, "_SENTRY_NEXT_TS", 0.0)
    monkeypatch.setattr(lp_web, "_SENTRY_WAKE", threading.Event())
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

    def test_only_background_actor_is_the_sentry(self):
        # Scans never run on an account-scheduled job; the only background
        # actor is the settings-driven sentry, started by main() as its own
        # daemon thread — and dormant until something arms it.
        assert not hasattr(lp_web, "_bg_contract_loop")
        assert hasattr(lp_web, "_bg_contract_sentry_loop")
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        assert "name=\"contracts\"" not in src
        assert 'target=_bg_contract_sentry_loop, daemon=True' in src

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


class TestSentry:
    """The background scan schedule picked in Settings. Lazy by design: the
    deadline starts at 0 (dormant) and only a manual scan or a settings change
    arms it, so a fresh deploy never spends ESI calls on its own; a restart
    returns it to dormant, and 0 turns it off."""

    def test_dormant_at_boot(self, esi):
        # Nothing armed: no deadline, the view says dormant, and a tick does
        # nothing at all — not even touching the job.
        assert lp_web._SENTRY_NEXT_TS == 0.0
        assert lp_web.do_sentry_status({}) == {"interval_hours": 1,
                                               "next_scan": None,
                                               "choices": [1, 3, 6, 12, 24]}
        assert lp_web._sentry_tick() is False
        assert lp_web._CONTRACT_JOB["status"] == "idle" and esi.item_calls == 0

    def test_defaults_and_boot_wiring(self):
        # Hourly is the user's pick; the deadline starts dormant and main()
        # starts the loop as its own daemon thread.
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        assert "SENTRY_DEFAULT_INTERVAL = 1" in src
        assert "SENTRY_INTERVAL_CHOICES = (1, 3, 6, 12, 24)" in src
        assert "_SENTRY_NEXT_TS = 0.0" in src
        assert "_SENTRY_LOCK = threading.Lock()" in src   # serializes deadline writers
        assert 'name="contract-sentry"' in src

    def test_manual_scan_arms_it(self, esi):
        esi.listing = [_contract(1, 100.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 1}]}
        before = time.time()
        out = lp_web.do_contract_market_refresh({})
        assert out["started"] is True
        job = _wait_job()
        assert job["status"] == "done" and job["trigger"] == "manual"
        # The click re-arms the sentry: deadline = now + the default interval.
        assert before + 3600 <= lp_web._SENTRY_NEXT_TS <= time.time() + 3600
        assert lp_web.do_contract_market_status({})["sentry"]["next_scan"] \
            == lp_web._SENTRY_NEXT_TS

    def test_set_validates_the_interval(self, esi):
        for bad in ("2", "5", "-1", "99", "", "hourly", "1.5", "1e2"):
            with pytest.raises(lp_web.LPError, match="Invalid scan interval"):
                lp_web.do_sentry_set({"interval_hours": [bad]})
        with pytest.raises(lp_web.LPError, match="Invalid scan interval"):
            lp_web.do_sentry_set({})                    # missing field

    def test_set_persists_globally_and_arms(self, esi, tmp_path):
        v = lp_web.do_sentry_set({"interval_hours": ["6"]})
        assert v["interval_hours"] == 6 and v["next_scan"] is not None
        assert lp_web._SENTRY_NEXT_TS == pytest.approx(time.time() + 6 * 3600, abs=30)
        # Deployment-global kv blob (the store it schedules is shared too),
        # not an account-scoped pref.
        saved = json.loads((tmp_path / "sentry_config.json").read_text(encoding="utf-8"))
        assert saved == {"interval_hours": 6}

    def test_off_disarms_and_clears_the_deadline(self, esi):
        lp_web.do_sentry_set({"interval_hours": ["3"]})
        assert lp_web._SENTRY_NEXT_TS != 0.0
        v = lp_web.do_sentry_set({"interval_hours": ["0"]})
        assert v["interval_hours"] == 0 and v["next_scan"] is None
        assert lp_web._SENTRY_NEXT_TS == 0.0
        assert lp_web._sentry_tick() is False           # off stays off

    def test_malformed_blob_falls_back_to_the_default(self, esi, tmp_path):
        (tmp_path / "sentry_config.json").write_text("[1, 2, 3]", encoding="utf-8")
        assert lp_web._sentry_cfg()["interval_hours"] == 1
        (tmp_path / "sentry_config.json").write_text(
            json.dumps({"interval_hours": "99"}), encoding="utf-8")
        assert lp_web._sentry_cfg()["interval_hours"] == 1   # not a choice → default

    def test_due_tick_scans_and_pushes_a_full_interval(self, esi):
        esi.listing = [_contract(1, 100.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 1}]}
        lp_web._SENTRY_NEXT_TS = time.time() - 1         # due
        assert lp_web._sentry_tick() is True
        job = _wait_job()
        assert job["status"] == "done" and job["trigger"] == "sentry"
        assert esi.item_calls == 1
        # The deadline moved a full interval out — no retry storm.
        assert lp_web._SENTRY_NEXT_TS == pytest.approx(time.time() + 3600, abs=30)

    def test_due_tick_with_the_lock_busy_skips_and_waits_a_full_interval(self, esi):
        assert lp_web._CONTRACT_LOCK.acquire(blocking=False)
        try:
            lp_web._SENTRY_NEXT_TS = time.time() - 1     # due, manual scan runs
            assert lp_web._sentry_tick() is False        # skip, don't fight for it
            assert lp_web._SENTRY_NEXT_TS == pytest.approx(time.time() + 3600, abs=30)
        finally:
            lp_web._CONTRACT_LOCK.release()

    def test_config_off_between_ticks_disarms_without_a_restart(self, esi):
        # A settings change applies at the next tick: off clears the deadline.
        lp_web._SENTRY_NEXT_TS = time.time() - 1         # would be due...
        lp_web._sentry_save_cfg(0)                       # ...but it was turned off
        assert lp_web._sentry_tick() is False
        assert lp_web._SENTRY_NEXT_TS == 0.0

    def test_settings_change_mid_tick_is_not_overwritten(self, esi, monkeypatch):
        # Peer-review race: the tick reads the interval, then a settings change
        # re-arms the deadline while the tick is still starting its scan. The
        # tick's final deadline write must not clobber the fresh one with the
        # stale interval's — _SENTRY_LOCK makes the reschedule wait for the
        # tick, so the new-interval write lands last and wins.
        entered, gate = threading.Event(), threading.Event()

        def slow_start(trigger):
            entered.set()                     # tick is inside the critical section
            gate.wait(10)                     # ...held until we release it
            return {"status": "running", "phase": "list", "trigger": trigger}

        monkeypatch.setattr(lp_web, "_contract_scan_start", slow_start)
        lp_web._SENTRY_NEXT_TS = time.time() - 1     # due at the old 1h interval
        t = threading.Thread(target=lp_web._sentry_tick)
        t.start()
        try:
            assert entered.wait(5)                   # tick holds _SENTRY_LOCK here
            lp_web._sentry_save_cfg(3)               # user switches to 3h mid-tick
            done = threading.Event()

            def resched():
                lp_web._sentry_reschedule()
                done.set()

            threading.Thread(target=resched).start()
            time.sleep(0.2)
            assert not done.is_set()                 # blocked by the tick's lock
            gate.set()                               # tick finishes, releases it
            assert done.wait(5)
            t.join(5)
            assert not t.is_alive()
            # The fresh 3h deadline survived — not the stale 1h one.
            assert lp_web._SENTRY_NEXT_TS == pytest.approx(time.time() + 3 * 3600,
                                                           abs=30)
        finally:
            gate.set()
            t.join(5)
            # The stubbed start never spawns a job thread to release the scan
            # lock; hand it back so later tests see it free.
            try:
                lp_web._CONTRACT_LOCK.release()
            except RuntimeError:
                pass

    def test_status_and_market_payloads_carry_the_sentry(self, esi):
        st = lp_web.do_contract_market_status({})
        assert st["job"]["status"] == "idle"
        assert st["sentry"]["next_scan"] is None and st["sentry"]["interval_hours"] == 1
        esi.listing = [_contract(1, 10.0)]
        esi.items = {1: [{"type_id": 34, "quantity": 1}]}
        lp_web._contract_scan_region(JITA_REGION_ID)
        assert lp_web.do_contract_market({})["sentry"]["choices"] == [1, 3, 6, 12, 24]

    def test_sentry_endpoints_are_session_gated(self):
        # Deliberately not in _PUBLIC_PATHS: the schedule is server-wide state
        # and must stay behind the session gate like every other /api route.
        assert "/api/sentry" not in lp_web._PUBLIC_PATHS
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        assert '"/api/sentry": do_sentry_status' in src
        assert '"/api/sentry": do_sentry_set' in src

    def test_settings_panel_offers_the_schedule(self):
        js = (_ROOT / "static" / "js" / "char.js").read_text(encoding="utf-8")
        assert "Background scans" in js
        assert "set-sentry-sel" in js and "set-sentry-next" in js
        assert 'fetch("/api/sentry")' in js and 'method:"POST"' in js
        assert "loadSentryView" in js and "saveSentryInterval" in js
        sh = (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")
        assert "function fmtUntil" in sh                 # the countdown helper

    def test_contracts_page_reports_the_next_auto_scan(self):
        js = (_ROOT / "static" / "js" / "contracts.js").read_text(encoding="utf-8")
        assert "ctSentryNote" in js
        assert "auto-scan off" in js
        assert "dormant until the next scan" in js
        assert "next in ${fmtUntil(s.next_scan)}" in js


class TestSentryIndustry:
    """The sentry's Industry leg: on the same deadline as the contract scan,
    every account with a saved Industry scan gets one headless full scan —
    no browser, no notifications. The first manual Scan is the opt-in; per
    account failures are isolated; the pass owns _IND_SENTRY_LOCK for its
    whole run and releases it in finally, like the contract job thread."""

    @pytest.fixture(autouse=True)
    def _fresh_ind_lock(self, monkeypatch):
        # Every test starts with the Industry sentry lock free, whatever a
        # failed earlier test (or a leaked thread) might have left behind.
        monkeypatch.setattr(lp_web, "_IND_SENTRY_LOCK", threading.Lock())

    def _prefs_file(self, monkeypatch, tmp_path, prefs, favorites=None):
        """Point the legacy file-mode prefs/favorites at tmp files and seed
        them (the esi fixture redirects CACHE_DIR but not these two paths)."""
        monkeypatch.setattr(lp_web, "PREFS_PATH", tmp_path / "prefs.json")
        monkeypatch.setattr(lp_web, "FAVORITES_PATH", tmp_path / "favorites.json")
        (tmp_path / "prefs.json").write_text(json.dumps(prefs), encoding="utf-8")
        (tmp_path / "favorites.json").write_text(json.dumps(favorites or []),
                                                 encoding="utf-8")

    def test_q_rebuilds_the_frontend_params(self, esi, monkeypatch, tmp_path):
        # The headless q mirrors what the frontend's indParams() sends: list
        # values, the saved knobs, page_char["ind"] as char_id — and
        # deliberately no relists (the pass measures the account's own order
        # history) and no refresh_sde (the SDE cache belongs to the sweep).
        self._prefs_file(monkeypatch, tmp_path,
                         {"ind.market_group": "manufacturing",
                          "ind.station": 60003760,
                          "ind.job_rate": "5",
                          "ind.sales_tax": "10",
                          "ind.broker": "2.5",
                          "page_char": {"ind": 10, "exp": 20}},
                         favorites=[1234])
        q = lp_web._ind_sentry_q(lp_web.Account(1))
        assert q["market_group"] == ["manufacturing"]
        assert q["station"] == ["60003760"]
        assert q["job_rate"] == ["5"]
        assert q["sales_tax"] == ["10"]
        assert q["broker"] == ["2.5"]
        assert q["runs"] == ["1"]
        assert q["favorites"] == [json.dumps([1234])]
        assert q["char_id"] == ["10"]        # _ind_target_cid validates it later
        assert "relists" not in q and "refresh_sde" not in q

    def test_q_defaults_and_global_fallbacks(self, esi, monkeypatch, tmp_path):
        # Nothing saved: the Industry tab's HTML defaults, verbatim.
        self._prefs_file(monkeypatch, tmp_path, {})
        q = lp_web._ind_sentry_q(lp_web.Account(1))
        assert q["market_group"] == ["all"]
        assert q["station"] == [str(lp_web.JITA_STATION_ID)]
        assert q["job_rate"] == ["0"]
        assert q["sales_tax"] == ["7.5"]
        assert q["broker"] == ["3.0"]
        assert q["runs"] == ["1"]
        assert q["favorites"] == [json.dumps([])]
        assert "char_id" not in q
        # The derived global prefs (stored as fractions) fill an empty ind.*
        # tax/broker, ×100 back to percent — the way the page derives them.
        self._prefs_file(monkeypatch, tmp_path,
                         {"tax": 0.125, "broker": 0.0625, "ind.sales_tax": ""})
        q = lp_web._ind_sentry_q(lp_web.Account(1))
        assert q["sales_tax"] == ["12.5"]
        assert q["broker"] == ["6.25"]
        # A saved ind.* pref always wins over the global fallback.
        self._prefs_file(monkeypatch, tmp_path,
                         {"tax": 0.125, "ind.sales_tax": "9"})
        assert lp_web._ind_sentry_q(lp_web.Account(1))["sales_tax"] == ["9"]
        # A page_char that is not a dict (or has no "ind" entry) sends no
        # char_id — _ind_target_cid then falls back to the active character.
        self._prefs_file(monkeypatch, tmp_path, {"page_char": "nonsense"})
        assert "char_id" not in lp_web._ind_sentry_q(lp_web.Account(1))
        self._prefs_file(monkeypatch, tmp_path, {"page_char": {"exp": 20}})
        assert "char_id" not in lp_web._ind_sentry_q(lp_web.Account(1))

    def test_accounts_opt_in_via_a_saved_scan(self, esi, monkeypatch):
        # The first manual Scan is the opt-in: only accounts with a saved
        # Industry blob are re-run, and one corrupt blob never sinks the
        # selection of the others.
        opted, never, broken = (lp_web.Account(1), lp_web.Account(2),
                                lp_web.Account(3))
        monkeypatch.setattr(lp_web, "_snapshot_accounts",
                            lambda: [opted, never, broken])

        def fake_load(acct, tag):
            assert tag == "ind"
            if acct is broken:
                raise ValueError("corrupt blob")
            return {"rows": []} if acct is opted else None

        monkeypatch.setattr(lp_web, "_load_last_scan", fake_load)
        assert lp_web._ind_sentry_accounts() == [opted]

    def test_pass_isolates_failures_and_releases_the_lock(self, esi, monkeypatch):
        # One account's scan exploding must not sink the rest — nor a
        # _start_ind_fill failure — and the pass always hands the lock back.
        a, b, c = (lp_web.Account(1), lp_web.Account(2), lp_web.Account(3))
        scanned, filled = [], []
        monkeypatch.setattr(lp_web, "_ind_sentry_accounts", lambda: [a, b, c])
        monkeypatch.setattr(lp_web, "_ind_sentry_q",
                            lambda acct: {"marker": [acct.account_id]})

        def fake_scan(q, emit=None, acct=None):
            if acct is a:
                raise RuntimeError("scan exploded")
            scanned.append((acct, q, emit))
            return {"rows": [acct.account_id]}

        def fake_fill(acct, result):
            if acct is b:
                raise RuntimeError("fill exploded")
            filled.append((acct, result))

        monkeypatch.setattr(lp_web, "do_ind_scan", fake_scan)
        monkeypatch.setattr(lp_web, "_start_ind_fill", fake_fill)
        assert lp_web._IND_SENTRY_LOCK.acquire(blocking=False)   # the tick holds it
        lp_web._ind_sentry_run()
        # a's scan died, b's fill died, c went through; the lock is back.
        assert scanned == [(b, {"marker": [2]}, None), (c, {"marker": [3]}, None)]
        assert filled == [(c, {"rows": [3]})]
        assert not lp_web._IND_SENTRY_LOCK.locked()

    def test_tick_starts_both_scans_on_the_same_deadline(self, esi, monkeypatch):
        # A due tick starts the contract scan AND the headless Industry pass,
        # on its own daemon thread named "ind-sentry", then pushes the
        # deadline one full interval out.
        triggers, name_seen = [], []
        ind_ran = threading.Event()

        def fake_start(trigger):
            triggers.append(trigger)
            return {"status": "running", "trigger": trigger}

        def fake_ind_run():
            name_seen.append(threading.current_thread().name)
            ind_ran.set()
            try:
                lp_web._IND_SENTRY_LOCK.release()
            except RuntimeError:
                pass

        monkeypatch.setattr(lp_web, "_contract_scan_start", fake_start)
        monkeypatch.setattr(lp_web, "_ind_sentry_run", fake_ind_run)
        lp_web._SENTRY_NEXT_TS = time.time() - 1        # due
        try:
            assert lp_web._sentry_tick() is True
            assert triggers == ["sentry"]
            assert ind_ran.wait(5), "the Industry pass never started"
            assert name_seen == ["ind-sentry"]
            assert lp_web._SENTRY_NEXT_TS == pytest.approx(time.time() + 3600,
                                                           abs=30)
        finally:
            for lock in (lp_web._CONTRACT_LOCK, lp_web._IND_SENTRY_LOCK):
                try:
                    lock.release()
                except RuntimeError:
                    pass

    def test_busy_industry_lock_skips_only_industry(self, esi, monkeypatch):
        # A browser-held Industry pass: the contract scan still starts (its
        # own lock was free) and the deadline still moves — Industry waits
        # for the next round instead of deferring the whole tick.
        triggers, ind_ran = [], threading.Event()

        def fake_start(trigger):
            triggers.append(trigger)
            return {"status": "running", "trigger": trigger}

        def fake_ind_run():
            ind_ran.set()                    # must never fire this round
            try:
                lp_web._IND_SENTRY_LOCK.release()
            except RuntimeError:
                pass

        monkeypatch.setattr(lp_web, "_contract_scan_start", fake_start)
        monkeypatch.setattr(lp_web, "_ind_sentry_run", fake_ind_run)
        assert lp_web._IND_SENTRY_LOCK.acquire(blocking=False)   # held elsewhere
        try:
            lp_web._SENTRY_NEXT_TS = time.time() - 1
            assert lp_web._sentry_tick() is True
            assert triggers == ["sentry"]
            time.sleep(0.2)                  # give any stray thread a chance
            assert not ind_ran.is_set()
            assert lp_web._SENTRY_NEXT_TS == pytest.approx(time.time() + 3600,
                                                           abs=30)
        finally:
            try:
                lp_web._IND_SENTRY_LOCK.release()
            except RuntimeError:
                pass
            try:
                lp_web._CONTRACT_LOCK.release()
            except RuntimeError:
                pass

    def test_due_tick_runs_one_headless_scan_per_opted_in_account(
            self, esi, monkeypatch, tmp_path):
        # End to end through the real _ind_sentry_run: tick → thread → saved
        # prefs → q → do_ind_scan → _start_ind_fill → lock released.
        acct = lp_web.Account(7)
        self._prefs_file(monkeypatch, tmp_path,
                         {"ind.market_group": "manufacturing",
                          "ind.station": 60003760,
                          "ind.job_rate": "0",
                          "page_char": {"ind": 7}},
                         favorites=[500])
        monkeypatch.setattr(lp_web, "_snapshot_accounts", lambda: [acct])
        monkeypatch.setattr(lp_web, "_load_last_scan", lambda a, tag: {"rows": []})
        scanned, filled = [], []

        def fake_scan(q, emit=None, acct=None):
            scanned.append((acct, q))
            return {"rows": [{"blueprint_id": 1}]}

        monkeypatch.setattr(lp_web, "do_ind_scan", fake_scan)
        monkeypatch.setattr(lp_web, "_start_ind_fill",
                            lambda a, result: filled.append((a, result)))
        monkeypatch.setattr(lp_web, "_contract_scan_start",
                            lambda trigger: {"status": "running",
                                             "trigger": trigger})
        lp_web._SENTRY_NEXT_TS = time.time() - 1
        try:
            assert lp_web._sentry_tick() is True
            for _ in range(500):              # the pass runs on its own thread
                if filled and not lp_web._IND_SENTRY_LOCK.locked():
                    break
                time.sleep(0.01)
            assert scanned, "the headless scan never ran"
            got_acct, q = scanned[0]
            assert got_acct is acct
            assert q["market_group"] == ["manufacturing"]
            assert q["station"] == ["60003760"]
            assert q["job_rate"] == ["0"]
            assert q["sales_tax"] == ["7.5"]  # no tax pref → HTML default
            assert q["broker"] == ["3.0"]     # no broker pref → HTML default
            assert q["favorites"] == [json.dumps([500])]
            assert q["char_id"] == ["7"]
            assert "relists" not in q and "refresh_sde" not in q
            assert filled == [(acct, {"rows": [{"blueprint_id": 1}]})]
            assert not lp_web._IND_SENTRY_LOCK.locked()
        finally:
            try:
                lp_web._CONTRACT_LOCK.release()
            except RuntimeError:
                pass
            try:
                lp_web._IND_SENTRY_LOCK.release()
            except RuntimeError:
                pass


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


def _rec(cid, price, qty=1, type_id=34, bpc=False, gone_at=None,
         expired="2099-01-01T00:00:00Z"):
    return {"contract_id": cid, "price": price, "date_expired": expired,
            "gone_at": gone_at, "observed_at": "2026-12-20T00:00:00Z",
            "item": {"type_id": type_id, "qty": qty, "bpc": bpc}}


class TestOpenContractAsks:
    """_open_contract_asks: still-listed buyer offers for one item, cheapest
    first — independent of whether any sale has ever been proven."""

    def _asks(self, monkeypatch, recs, type_id=34, limit=5):
        monkeypatch.setattr(lp_web, "_contract_load",
                            lambda region: {"contracts": {str(r["contract_id"]): r
                                                          for r in recs}})
        return lp_web._open_contract_asks(type_id, limit=limit)

    def test_cheapest_first_capped(self, monkeypatch):
        prices = [900.0, 100.0, 500.0, 200.0, 800.0, 300.0, 400.0]
        asks = self._asks(monkeypatch, [_rec(i + 1, p) for i, p in enumerate(prices)])
        assert [a["unit_price"] for a in asks] == [100.0, 200.0, 300.0, 400.0, 500.0]
        assert [a["contract_id"] for a in asks] == [2, 4, 6, 7, 3]

    def test_unit_price_divides_by_qty(self, monkeypatch):
        (a,) = self._asks(monkeypatch, [_rec(1, 500.0, qty=5)])
        assert a["unit_price"] == 100.0 and a["qty"] == 5 and a["price"] == 500.0

    def test_sold_expired_bpc_and_other_types_excluded(self, monkeypatch):
        recs = [_rec(1, 100.0, gone_at="2026-12-19T00:00:00Z"),        # sold
                _rec(2, 100.0, gone_at="2099-01-01T00:00:00Z"),        # gone at expiry
                _rec(3, 100.0, expired="2020-01-01T00:00:00Z"),        # expired unseen
                _rec(4, 100.0, bpc=True),                              # BPC of same type
                _rec(5, 100.0, type_id=35),                            # other type
                _rec(6, 700.0)]                                        # the only ask
        (a,) = self._asks(monkeypatch, recs)
        assert a["contract_id"] == 6 and a["unit_price"] == 700.0

    def test_no_contracts(self, monkeypatch):
        assert self._asks(monkeypatch, []) == []
        assert self._asks(monkeypatch, [_rec(1, 100.0)], type_id=35) == []

    def test_detail_payload_carries_asks_without_a_proven_sale(self):
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        # contract_signal is no longer gated on a reference price, and the
        # payload gains the cheapest asks whenever any are still listed.
        assert '_sig = _contract_signals().get(contract_core.signal_key(pid))' in src
        assert 'detail["contract_asks"] = (_open_contract_asks(pid)' in src
        assert '"ask_median"' in src and '"proven"' in src
        # The proven gate itself is untouched.
        assert 'if not s["bpc"] and s["proven"] and s["exit_price"]' in (
            _ROOT / "contract_core.py").read_text(encoding="utf-8")

    def test_item_detail_renders_open_asks(self):
        js = (_ROOT / "static" / "js" / "ind.js").read_text(encoding="utf-8")
        assert "Open contracts asking for this item" in js
        assert "const asks=d.contract_asks||[];" in js
        assert "if(!asks.length) return \"\";" in js
        # Asks are display-only: they never feed the sell-path profit maths.
        block = js[js.index('<div class="ind-asks">'):]
        block = block[:block.index('</div></div>`;')]
        assert "profit" not in block.lower() and "contractRevenue" not in block


def _buy_rec(cid, reward, qty=1, type_id=34, gone_at=None,
             expired="2099-01-01T00:00:00Z", issuer=None):
    # Real ESI shape: a buy contract's price is 0 (None) and its bid is the reward.
    return {"contract_id": cid, "price": None, "reward": reward, "issuer_id": issuer,
            "date_expired": expired,
            "gone_at": gone_at, "observed_at": "2026-12-20T00:00:00Z",
            "buy_item": {"type_id": type_id, "qty": qty, "bpc": False}}


class TestBuyContractBids:
    """_buy_contract_bids: still-listed pure buy contracts asking for one
    type, highest bid first — display-only, never a sell price."""

    def _bids(self, monkeypatch, recs, type_id=34, limit=5, exclude_issuer=None):
        monkeypatch.setattr(lp_web, "_contract_load",
                            lambda region: {"contracts": {str(r["contract_id"]): r
                                                          for r in recs}})
        return lp_web._buy_contract_bids(type_id, limit=limit,
                                         exclude_issuer=exclude_issuer)

    def test_highest_first_with_aggregates(self, monkeypatch):
        got = self._bids(monkeypatch, [_buy_rec(1, 1800.0, qty=2),
                                       _buy_rec(2, 100.0), _buy_rec(3, 500.0)])
        assert got["n_bids"] == 3 and got["best_bid"] == 900.0
        assert got["total_qty"] == 4
        assert [b["contract_id"] for b in got["bids"]] == [1, 3, 2]
        assert got["bids"][0]["unit_price"] == 900.0

    def test_unit_price_divides_by_qty(self, monkeypatch):
        got = self._bids(monkeypatch, [_buy_rec(1, 500.0, qty=5)])
        assert got["bids"][0]["unit_price"] == 100.0

    def test_gone_expired_other_types_and_sells_excluded(self, monkeypatch):
        recs = [_buy_rec(1, 100.0, gone_at="2026-12-19T00:00:00Z"),  # gone
                _buy_rec(2, 100.0, expired="2020-01-01T00:00:00Z"),  # expired
                _buy_rec(3, 100.0, type_id=35),                      # other type
                _rec(4, 9999.0),                                     # a sell offer
                _buy_rec(5, 700.0)]                                  # the only bid
        got = self._bids(monkeypatch, recs)
        assert [b["contract_id"] for b in got["bids"]] == [5]

    def test_no_bids_is_none(self, monkeypatch):
        assert self._bids(monkeypatch, []) is None
        assert self._bids(monkeypatch, [_buy_rec(1, 100.0)], type_id=35) is None
        assert self._bids(monkeypatch, [_rec(1, 100.0)]) is None

    def test_own_issuer_excluded_unknown_issuer_kept(self, monkeypatch):
        # The viewer is never their own counterparty; a record without an
        # issuer_id is kept (fail-open — display-only, never hide a bid).
        recs = [_buy_rec(1, 500.0, issuer=7),   # the viewer's own → skipped
                _buy_rec(2, 300.0)]              # no issuer → kept
        got = self._bids(monkeypatch, recs, exclude_issuer=7)
        assert [b["contract_id"] for b in got["bids"]] == [2]
        assert got["best_bid"] == 300.0

    def test_own_issuers_as_set_excluded(self, monkeypatch):
        # The account is a set of linked characters: a bid from ANY of them is
        # the viewer's own, not outside demand — the active character alone
        # is not enough. Records without an issuer stay (fail-open).
        recs = [_buy_rec(1, 500.0, issuer=7),   # linked char A → skipped
                _buy_rec(2, 400.0, issuer=8),   # linked char B → skipped
                _buy_rec(3, 300.0, issuer=9),   # a stranger → kept
                _buy_rec(4, 200.0)]             # no issuer → kept
        got = self._bids(monkeypatch, recs, exclude_issuer={7, 8})
        assert [b["contract_id"] for b in got["bids"]] == [3, 4]
        assert got["n_bids"] == 2 and got["best_bid"] == 300.0

    def test_legacy_record_without_issuer_key_is_kept(self, monkeypatch):
        rec = _buy_rec(1, 100.0, issuer=7)
        del rec["issuer_id"]                     # stored before the field existed
        got = self._bids(monkeypatch, [rec], exclude_issuer=7)
        assert got["n_bids"] == 1

    def test_smallest_bid_qty_passed_through(self, monkeypatch):
        got = self._bids(monkeypatch, [_buy_rec(1, 500.0, qty=5),
                                       _buy_rec(2, 100.0, qty=2)])
        assert got["smallest_bid_qty"] == 2
        assert got["total_qty"] == 7

    def test_scan_captures_real_shaped_buy_contract(self, esi, monkeypatch):
        # As ESI lists a WTB contract: price 0, the bid in reward, every line
        # requested. v1.173.10 dropped these as "unpriced" before fetching.
        esi.listing = [{"contract_id": 7, "type": "item_exchange", "price": 0.0,
                        "reward": 2_200_000_000.0, "issuer_id": 9,
                        "date_issued": "2026-12-01T00:00:00Z",
                        "date_expired": "2099-01-01T00:00:00Z"},
                       _contract(8, 0.0)]  # a gift: no ISK either way
        esi.items = {7: [{"type_id": 34, "quantity": 500, "is_included": False}],
                     8: [{"type_id": 34, "quantity": 1, "is_included": True}]}
        _set_clock(monkeypatch, "2026-12-20T00:00:00Z")
        lp_web._contract_scan_region(JITA_REGION_ID)
        assert esi.item_calls == 1                       # the gift isn't fetched
        got = lp_web._buy_contract_bids(34)
        assert got["n_bids"] == 1 and got["best_bid"] == 4_400_000.0
        assert got["bids"][0]["price"] == 2_200_000_000.0
        assert got["total_qty"] == 500
        # Still no sell-side signal from a bid.
        assert "34" not in lp_web._contract_signals()

    def test_fetch_returns_buy_item_separately_from_item(self):
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        assert "buy_item, _ = contract_core.summarize_buy_items(data)" in src
        assert 'o["item"], o["buy_item"], o["n_lines"], o["buy_item_checked"] = got' in src
        assert 'obs["buy_item"] = contract_core.buy_item_of(prev)' in src

    def test_detail_payload_carries_buy_bids(self):
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        # Every linked character's contracts are filtered out at display time —
        # the account is a set of characters, none is its own counterparty.
        assert '_bids = _buy_contract_bids(pid, exclude_issuer=set(acct.characters))' in src
        assert 'detail["buy_bids"] = _bids' in src

    def test_tracker_and_detail_render_buy_bids_display_only(self):
        js = (_ROOT / "static" / "js" / "ind.js").read_text(encoding="utf-8")
        assert "buy_bids:fresh.buy_bids" in js
        assert "function _buyBidsNote(b, listPrice)" in js
        assert "note:_buyBidsNote(b," in js
        assert "ind-bids" in js and "Buy contracts asking for this item" in js
        note = js[js.index("function _buyBidsNote"):]
        note = note[:note.index("function _insightInner")]
        assert "profitC" not in note and "contractRevenue" not in note
        assert "not a sale" in note.lower()
