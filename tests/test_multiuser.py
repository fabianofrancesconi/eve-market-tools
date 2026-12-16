"""
Tests for the multi-user model (Postgres mode): browser sessions, per-account
isolation of settings / counters / last-scan, the auth gate, cookie handling,
and the one-time legacy→account migration.

Postgres itself isn't required — pg_store's accessors are replaced with a small
in-memory fake so the account/session logic can be exercised deterministically.
"""
import time
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest

import importlib.util
_spec = importlib.util.spec_from_file_location(
    "lp_web", Path(__file__).resolve().parent.parent / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)
from lp_core import LPError


class FakePG:
    """Minimal in-memory stand-in for the pg_store module (DATABASE_URL set)."""
    def __init__(self):
        self.kv = {}
        self.accounts = {}
        self.char_account = {}
        self.sessions = {}
        self.account_settings = {}
        self.user_settings = {}
        self.delivered_jobs = {}   # (aid, cid) -> data
        self.order_state = {}      # (aid, cid) -> (prev, sales)
        self.order_events = {}     # (aid, event_id) -> {ts, dismissed, data}
        self.prefs = {}            # (aid, key) -> value
        self.favorites = {}        # (aid, bp) -> added_at
        self.profiles = {}         # (aid, pid) -> row dict

    def enabled(self):
        return True

    # kv
    def kv_get(self, key, default=None):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value

    # accounts
    def account_get(self, aid):
        return self.accounts.get(aid)

    def accounts_all(self):
        return list(self.accounts.items())

    def kv_keys_with_suffix(self, suffix):
        return [k for k in self.kv if k.endswith(suffix)]

    def account_rows_merge(self, survivor, loser):
        for store in (self.prefs, self.favorites, self.profiles,
                      self.delivered_jobs, self.order_events):
            for (a, rest) in list(store):
                if a == loser and (survivor, rest) not in store:
                    store[(survivor, rest)] = store.pop((a, rest))
        for s in self.sessions.values():
            if s["account_id"] == loser:
                s["account_id"] = survivor

    def account_set(self, aid, data, ts):
        self.accounts[aid] = data

    def account_delete(self, aid):
        self.accounts.pop(aid, None)

    # char -> account
    def char_account_get(self, cid):
        return self.char_account.get(cid)

    def char_account_set(self, cid, aid):
        self.char_account[cid] = aid

    def char_account_delete(self, cid):
        self.char_account.pop(cid, None)

    # sessions
    def session_get(self, sid):
        s = self.sessions.get(sid)
        if s is None:
            return None
        s["last_seen"] = time.time()
        return s["account_id"]

    def session_set(self, sid, aid):
        self.sessions[sid] = {"account_id": aid, "last_seen": time.time()}

    def session_touch(self, sid):
        s = self.sessions.get(sid)
        if s is not None:
            s["last_seen"] = time.time()
            s["touches"] = s.get("touches", 0) + 1

    def session_delete(self, sid):
        self.sessions.pop(sid, None)

    def sessions_sweep(self, max_idle):
        return 0

    # per-account settings
    def account_settings_get(self, aid):
        return self.account_settings.get(aid)

    def account_settings_set(self, aid, data, ts):
        self.account_settings[aid] = data

    # legacy per-char settings (read during migration)
    def user_settings_get(self, cid):
        return self.user_settings.get(cid)

    def all_account_ids(self):
        return list(self.accounts)

    # row-per-setting store
    def prefs_get_all(self, aid):
        return {k: v for (a, k), v in self.prefs.items() if a == aid}

    def pref_set(self, aid, key, value):
        self.prefs[(aid, key)] = value

    def pref_delete(self, aid, key):
        self.prefs.pop((aid, key), None)

    def favorites_list(self, aid):
        return [bp for (a, bp) in self.favorites if a == aid]

    def favorite_add(self, aid, bp):
        self.favorites.setdefault((aid, bp), time.time())

    def favorite_remove(self, aid, bp):
        self.favorites.pop((aid, bp), None)

    def profiles_list(self, aid):
        rows = [r for (a, _p), r in self.profiles.items() if a == aid]
        return sorted(rows, key=lambda r: (r.get("pos", 0), r.get("profile_id", "")))

    def profile_upsert(self, aid, pid, name, si, rb, ft, scc, pos):
        self.profiles[(aid, pid)] = {"profile_id": pid, "name": name,
            "system_index": si, "role_bonus": rb, "facility_tax": ft,
            "scc_surcharge": scc, "pos": pos}

    def profile_delete(self, aid, pid):
        self.profiles.pop((aid, pid), None)

    # replica-safe counters
    def with_delivered_jobs(self, aid, cid, mutate):
        new_data, result = mutate(self.delivered_jobs.get((aid, cid)))
        if new_data is not None:
            self.delivered_jobs[(aid, cid)] = new_data
        return result

    def delivered_jobs_set(self, aid, cid, data):
        self.delivered_jobs[(aid, cid)] = data

    def with_order_state(self, aid, cid, mutate):
        prev, sales = self.order_state.get((aid, cid), ({}, {}))
        events, new_prev, new_sales, result = mutate(prev, sales)
        for ev in events:
            self.order_events.setdefault((aid, ev["id"]),
                {"ts": ev["ts"], "dismissed": False, "data": ev})
        self.order_state[(aid, cid)] = (new_prev, new_sales)
        return result

    def order_state_set(self, aid, cid, prev, sales):
        self.order_state[(aid, cid)] = (prev, sales)

    def order_events_active(self, aid, cutoff_ts):
        rows = [r for (a, _eid), r in self.order_events.items()
                if a == aid and not r["dismissed"] and r["ts"] >= cutoff_ts]
        rows.sort(key=lambda r: r["ts"], reverse=True)
        return [r["data"] for r in rows]

    def order_events_dismiss(self, aid, event_id):
        for (a, eid), r in self.order_events.items():
            if a == aid and (event_id == "all" or eid == event_id):
                r["dismissed"] = True


@pytest.fixture
def pg(monkeypatch):
    fake = FakePG()
    monkeypatch.setattr(lp_web, "pg_store", fake)
    # fresh in-memory caches for each test
    monkeypatch.setattr(lp_web, "_SESSIONS", {})
    monkeypatch.setattr(lp_web, "_ACCOUNTS", {})
    lp_web._REQUEST.account = None
    yield fake
    lp_web._REQUEST.account = None


def _acct(fake, cid, name="Char"):
    """Persist a one-character account into the fake store and return it."""
    a = lp_web.Account(cid)
    a.characters[cid] = {"character_id": cid, "name": name, "scopes": [],
                         "refresh_token": "rt", "access_token": None, "expires_at": 0}
    a.active_char_id = cid
    lp_web._persist_account(a)
    with lp_web._REGISTRY_LOCK:
        lp_web._ACCOUNTS[cid] = a
    return a


# ── Sessions ──────────────────────────────────────────────────────────────────

class TestSessions:
    def test_new_session_resolves_back_to_account(self, pg):
        a = _acct(pg, 100, "Main")
        sid = lp_web._new_session(a)
        assert lp_web._resolve_session(sid) is a

    def test_session_rehydrates_from_store_after_cache_clear(self, pg):
        a = _acct(pg, 100, "Main")
        sid = lp_web._new_session(a)
        # Drop the in-memory caches — a fresh process / redeploy.
        lp_web._SESSIONS.clear()
        lp_web._ACCOUNTS.clear()
        resolved = lp_web._resolve_session(sid)
        assert resolved is not None
        assert resolved.account_id == 100
        assert 100 in resolved.characters

    def test_unknown_or_empty_session_is_none(self, pg):
        assert lp_web._resolve_session("nope") is None
        assert lp_web._resolve_session(None) is None

    def test_cache_hit_touches_last_seen(self, pg, monkeypatch):
        """A cached-session resolution must still bump the DB last_seen (throttled),
        or an actively-used session's last_seen freezes at creation and the idle
        sweep eventually deletes it despite daily use."""
        monkeypatch.setattr(lp_web, "_SESSION_TOUCH_LAST", {})
        a = _acct(pg, 100, "Main")
        sid = lp_web._new_session(a)
        pg.sessions[sid]["touches"] = 0
        # A cache hit with no prior touch record bumps last_seen once.
        assert lp_web._resolve_session(sid) is a
        assert pg.sessions[sid]["touches"] == 1
        # Within the throttle window, further hits don't write again...
        assert lp_web._resolve_session(sid) is a
        assert pg.sessions[sid]["touches"] == 1
        # ...but once the window elapses, the next hit touches again.
        lp_web._SESSION_TOUCH_LAST[sid] = time.time() - (lp_web._SESSION_TOUCH_INTERVAL + 1)
        assert lp_web._resolve_session(sid) is a
        assert pg.sessions[sid]["touches"] == 2

    def test_cache_hit_touch_is_throttled(self, pg, monkeypatch):
        """Rapid repeated resolves must not write on every request."""
        monkeypatch.setattr(lp_web, "_SESSION_TOUCH_LAST", {})
        a = _acct(pg, 100, "Main")
        sid = lp_web._new_session(a)
        pg.sessions[sid]["touches"] = 0
        lp_web._SESSION_TOUCH_LAST[sid] = 0    # force the first resolve to touch
        for _ in range(10):
            lp_web._resolve_session(sid)
        assert pg.sessions[sid]["touches"] == 1   # only one write despite 10 hits

    def test_char_account_index_written(self, pg):
        _acct(pg, 100, "Main")
        assert pg.char_account.get(100) == 100

    def test_snapshot_accounts_survives_concurrent_mutation(self, pg):
        """The background refresh loop snapshots _ACCOUNTS under the registry
        lock. Hammering _ACCOUNTS from another thread while snapshotting must
        never raise 'dict changed size during iteration' (which would skip a
        whole refresh cycle → wallet-history gap)."""
        import threading
        for i in range(50):
            _acct(pg, 1000 + i, f"C{i}")
        stop = threading.Event()
        errors = []

        def churn():
            i = 5000
            while not stop.is_set():
                with lp_web._REGISTRY_LOCK:
                    lp_web._ACCOUNTS[i] = object()
                    lp_web._ACCOUNTS.pop(i - 1, None)
                i += 1

        def snap():
            try:
                for _ in range(2000):
                    assert isinstance(lp_web._snapshot_accounts(), list)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = threading.Thread(target=churn)
        t.start()
        snap()
        stop.set()
        t.join()
        assert not errors, f"_snapshot_accounts raced: {errors[:3]}"


# ── Per-account isolation ─────────────────────────────────────────────────────

class TestIsolation:
    def test_settings_isolated_per_account(self, pg):
        a1 = _acct(pg, 1, "A")
        a2 = _acct(pg, 2, "B")
        lp_web.pref_set(a1, "active_tab", "lp")
        lp_web.pref_set(a2, "active_tab", "ind")
        assert lp_web.prefs_all(a1) == {"active_tab": "lp"}
        assert lp_web.prefs_all(a2) == {"active_tab": "ind"}

    def test_object_valued_pref_roundtrips(self, pg):
        """The per-page character assignment is stored as a single object-valued
        pref (page_char = {ind: cid, ...}); it must survive a set/read round-trip
        unchanged like any scalar key."""
        a1 = _acct(pg, 1, "A")
        assignment = {"ind": 20, "exp": 30, "lp": 40}
        lp_web.pref_set(a1, "page_char", assignment)
        assert lp_web.prefs_all(a1)["page_char"] == assignment
        # Setting to None deletes the key.
        lp_web.pref_set(a1, "page_char", None)
        assert "page_char" not in lp_web.prefs_all(a1)

    def test_favorites_and_profiles_isolated_per_account(self, pg):
        a1 = _acct(pg, 1, "A")
        a2 = _acct(pg, 2, "B")
        lp_web.favorite_set(a1, 23560, True)
        lp_web.favorite_set(a2, 587, True)
        assert lp_web.favorites_all(a1) == [23560]
        assert lp_web.favorites_all(a2) == [587]
        lp_web.profile_upsert(a1, {"profile_id": "p1", "name": "Sotiyo"})
        assert [p["name"] for p in lp_web.profiles_all(a1)] == ["Sotiyo"]
        assert lp_web.profiles_all(a2) == []

    def test_counters_isolated_per_account(self, pg):
        a1 = _acct(pg, 1, "A")
        a2 = _acct(pg, 2, "B")
        job = {"job_id": 7, "status": "delivered", "runs": 3, "product_type_id": 9}
        # First sight is baseline for each account independently.
        lp_web._track_delivered_jobs(a1, 1, [job], {})
        lp_web._track_delivered_jobs(a1, 1, [job, {"job_id": 8, "status": "delivered",
                                                   "runs": 5, "product_type_id": 9}], {})
        rt2 = lp_web._track_delivered_jobs(a2, 2, [job], {})
        # a2 has only ever seen its baseline → zero counted; separate table rows.
        assert rt2["total_runs"] == 0
        assert (1, 1) in pg.delivered_jobs
        assert (2, 2) in pg.delivered_jobs
        # a1 counted the second delivery (job 8); a2 never counted anything.
        assert pg.delivered_jobs[(1, 1)]["total_runs"] == 5
        assert pg.delivered_jobs[(2, 2)]["total_runs"] == 0

    def test_last_scan_isolated_per_account(self, pg):
        a1 = _acct(pg, 1, "A")
        a2 = _acct(pg, 2, "B")
        lp_web._save_last_scan(a1, "lp", {"rows": [1]})
        lp_web._save_last_scan(a2, "lp", {"rows": [2, 3]})
        assert lp_web._load_last_scan(a1, "lp") == {"rows": [1]}
        assert lp_web._load_last_scan(a2, "lp") == {"rows": [2, 3]}

    def test_order_events_isolated_per_account(self, pg):
        a1 = _acct(pg, 1, "A")
        a2 = _acct(pg, 2, "B")
        orders0 = [{"order_id": 1, "type_id": 34, "type_name": "Trit",
                    "volume_remain": 100, "price": 5.0, "is_buy_order": False}]
        lp_web._track_order_changes(a1, 1, orders0, {})
        orders1 = [{"order_id": 1, "type_id": 34, "type_name": "Trit",
                    "volume_remain": 80, "price": 5.0, "is_buy_order": False}]
        lp_web._track_order_changes(a1, 1, orders1, {})
        # a2 never traded → no events for it; a1 has one.
        assert len(lp_web._get_order_events(a1)) == 1
        assert lp_web._get_order_events(a2) == []


# ── Auth gate + cookies (Handler pieces, no socket) ───────────────────────────

class _FakeHandler(lp_web.Handler):
    def __init__(self, cookie=""):
        self.headers = {"Cookie": cookie}
        self.sent = None

    def _send_json(self, obj, status=200, set_cookie=None):
        self.sent = (status, obj)
        self.set_cookie = set_cookie


class TestGate:
    def test_cookie_parsing(self, pg):
        h = _FakeHandler("emt_sid=abc123; other=x")
        assert h._cookies().get("emt_sid") == "abc123"

    def test_unauthenticated_non_public_is_blocked(self, pg):
        h = _FakeHandler("")               # no session cookie
        h._setup_request()
        assert lp_web.current_account() is None
        assert h._gate("/api/scan") is False
        assert h.sent[0] == 401
        assert h.sent[1].get("login_required") is True

    def test_public_paths_allowed_without_session(self, pg):
        h = _FakeHandler("")
        h._setup_request()
        for p in ("/", "/api/auth/login", "/api/auth/status", "/api/auth/logout",
                  "/callback", "/favicon.ico"):
            assert h._gate(p) is True

    def test_static_assets_public_without_session(self, pg):
        # The app shell at "/" loads its own CSS/JS from /static/; those must
        # never 401 or the login screen can't render.
        h = _FakeHandler("")
        h._setup_request()
        assert lp_web.current_account() is None
        for p in ("/static/css/style.css", "/static/js/lp.js",
                  "/static/js/boot.js"):
            assert h._gate(p) is True
        assert h.sent is None               # nothing was 401'd

    def test_valid_session_passes_gate(self, pg):
        a = _acct(pg, 100, "Main")
        sid = lp_web._new_session(a)
        h = _FakeHandler(f"emt_sid={sid}")
        h._setup_request()
        assert lp_web.current_account() is a
        assert h._gate("/api/scan") is True

    def test_legacy_mode_never_gates(self, monkeypatch):
        # No DATABASE_URL → legacy account, gate is a no-op even for API paths.
        monkeypatch.setattr(lp_web.pg_store, "enabled", lambda: False)
        h = _FakeHandler("")
        h._setup_request()
        assert lp_web.current_account() is lp_web._LEGACY_ACCOUNT
        assert h._gate("/api/scan") is True


class TestAuthStatus:
    def test_unauthenticated_needs_login(self, pg):
        # Multi-user, no session → the client must show the login landing.
        lp_web._REQUEST.account = None
        st = lp_web.do_auth_status({})
        assert st["needs_login"] is True
        assert st["logged_in"] is False

    def test_authenticated_does_not_need_login(self, pg):
        a = _acct(pg, 100, "Main")
        lp_web._REQUEST.account = a
        st = lp_web.do_auth_status({})
        assert st["needs_login"] is False
        assert st["logged_in"] is True

    def test_legacy_mode_does_not_need_login(self, monkeypatch):
        # Single-user deploy works with no EVE login — never gate the whole app.
        monkeypatch.setattr(lp_web.pg_store, "enabled", lambda: False)
        lp_web._REQUEST.account = lp_web._LEGACY_ACCOUNT
        st = lp_web.do_auth_status({})
        assert st["needs_login"] is False


class _OAuthHandler(_FakeHandler):
    def _send_html(self, html):
        self.html = html

    def _redirect(self, location, set_sid=None, oauth_state=None):
        self.redirect = (location, set_sid, oauth_state)


class TestOAuthBinding:
    @pytest.fixture
    def exchange(self, pg, monkeypatch):
        monkeypatch.setenv("EVE_CLIENT_ID", "test-client")
        monkeypatch.setenv("EVE_CALLBACK_URL", "https://example.test/callback")
        monkeypatch.setattr(lp_web, "_PKCE", {})
        exchange = Mock(return_value={
            "access_token": "test-token", "refresh_token": "test-refresh",
        })
        monkeypatch.setattr(lp_web.sso_core, "exchange_code", exchange)
        monkeypatch.setattr(lp_web.sso_core, "decode_jwt_payload", lambda token: {
            "character_id": 999, "name": "New character", "scopes": [],
        })
        monkeypatch.setattr(lp_web, "_refresh_skill_profile", lambda *a: None)
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints", lambda *a: None)
        return exchange

    def _begin(self, cookie=""):
        h = _OAuthHandler(cookie)
        h.path = "/api/auth/login"
        h.do_GET()
        state = parse_qs(urlparse(h.sent[1]["url"]).query)["state"][0]
        assert "HttpOnly" in h.set_cookie
        assert "Secure" in h.set_cookie
        assert "SameSite=Lax" in h.set_cookie
        assert "Path=/callback" in h.set_cookie
        assert f"Max-Age={lp_web._PKCE_TTL}" in h.set_cookie
        return state, h.set_cookie.split(";")[0]

    def _callback(self, state, cookie):
        h = _OAuthHandler(cookie)
        h._setup_request()
        h._handle_callback({"state": [state], "code": ["test-code"]})
        return h

    @pytest.mark.parametrize("mode", ["new", "returning", "link", "legacy"])
    def test_same_browser_callback_preserves_login_and_linking(self, pg, monkeypatch,
                                                             exchange, mode):
        cookie = ""
        expected = None
        if mode == "legacy":
            expected = lp_web.Account()
            monkeypatch.setattr(lp_web, "_LEGACY_ACCOUNT", expected)
            monkeypatch.setattr(pg, "enabled", lambda: False)
            monkeypatch.setattr(lp_web, "_persist_account", lambda acct: None)
        elif mode == "returning":
            expected = _acct(pg, 999)
        elif mode == "link":
            expected = _acct(pg, 100)
            cookie = f"emt_sid={lp_web._new_session(expected)}"
        state, nonce_cookie = self._begin(cookie)
        h = self._callback(state, f"{cookie}; {nonce_cookie}")
        exchange.assert_called_once()
        assert h.redirect[0] == "/"
        assert h.redirect[2] == state
        assert state not in lp_web._PKCE
        if expected is None:
            expected = lp_web._ACCOUNTS[999]
        assert 999 in expected.characters
        if mode != "legacy":
            assert pg.char_account_get(999) == expected.account_id
        if mode in ("new", "returning"):
            assert lp_web._resolve_session(h.redirect[1]) is expected

    @pytest.mark.parametrize("victim_logged_in", [False, True])
    def test_attacker_callback_cannot_be_used_in_another_browser(
            self, pg, exchange, victim_logged_in):
        state, attacker_cookie = self._begin()
        victim = _acct(pg, 100)
        cookie = f"emt_sid={lp_web._new_session(victim)}" if victim_logged_in else ""
        h = self._callback(state, cookie)
        assert "Invalid or expired" in h.html
        exchange.assert_not_called()
        assert 999 not in victim.characters
        assert pg.char_account_get(999) is None
        # A rejected foreign request must not burn the real browser's handshake.
        assert state in lp_web._PKCE
        assert self._callback(state, attacker_cookie).redirect[0] == "/"

    @pytest.mark.parametrize("change", ["logout", "account", "session", "login", "nonce"])
    def test_changed_browser_or_session_context_is_rejected(self, pg, exchange, change):
        acct = _acct(pg, 100)
        sid = lp_web._new_session(acct)
        initial = "" if change == "login" else f"emt_sid={sid}"
        state, nonce_cookie = self._begin(initial)
        cookie = f"emt_sid={sid}"
        if change == "logout":
            cookie = ""
        elif change == "account":
            cookie = f"emt_sid={lp_web._new_session(_acct(pg, 200))}"
        elif change == "session":
            cookie = f"emt_sid={lp_web._new_session(acct)}"
        elif change == "nonce":
            nonce_cookie = f"{lp_web._OAUTH_COOKIE_PREFIX}{state}=wrong"
        h = self._callback(state, f"{cookie}; {nonce_cookie}")
        assert "Invalid or expired" in h.html
        exchange.assert_not_called()
        assert 999 not in acct.characters

    def test_expired_handshake_is_rejected_without_waiting_for_sweep(self, pg, exchange):
        state, cookie = self._begin()
        lp_web._PKCE[state]["ts"] -= lp_web._PKCE_TTL + 1
        assert "Invalid or expired" in self._callback(state, cookie).html
        exchange.assert_not_called()

    def test_callback_is_single_use(self, pg, exchange):
        state, cookie = self._begin()
        self._callback(state, cookie)
        assert "Invalid or expired" in self._callback(state, cookie).html
        exchange.assert_called_once()

    def test_parallel_logins_have_independent_browser_cookies(self, pg, exchange):
        first_state, first_cookie = self._begin()
        second_state, second_cookie = self._begin()
        cookies = f"{first_cookie}; {second_cookie}"
        assert self._callback(first_state, cookies).redirect[0] == "/"
        assert self._callback(second_state, cookies).redirect[0] == "/"
        assert exchange.call_count == 2

    def test_success_redirect_sets_session_and_expires_only_completed_handshake(self, pg):
        h = _FakeHandler()
        h.send_response = Mock()
        h.send_header = Mock()
        h.end_headers = Mock()
        h._redirect("/", set_sid="new-session", oauth_state="completed")
        cookies = [call.args[1] for call in h.send_header.call_args_list
                   if call.args[0] == "Set-Cookie"]
        assert len(cookies) == 2
        assert cookies[0].startswith("emt_sid=new-session;")
        assert cookies[1].startswith("emt_oauth_completed=;")
        assert "Path=/callback" in cookies[1]
        assert "Max-Age=0" in cookies[1]


class TestStaticCacheBusting:
    def test_assets_carry_version_query(self):
        # Static assets are served Cache-Control: immutable, so their URLs must
        # change each release or returning users keep stale JS/CSS after a
        # deploy. The version query on every /static/ ref is what busts it.
        html = lp_web.INDEX_HTML
        v = lp_web.__version__
        for asset in ("style.css", "shared.js", "boot.js", "char.js"):
            assert f"{asset}?v={v}" in html, asset
        # No un-versioned /static/ asset refs slipped through.
        import re
        bare = re.findall(r'/static/[^"?]+\.(?:css|js)"', html)
        assert bare == [], bare
    def test_expire_cookie_header_clears(self, pg):
        h = lp_web._expire_cookie_header()
        assert h.startswith("emt_sid=;")
        assert "Max-Age=0" in h and "HttpOnly" in h

    def test_session_cookie_header_has_flags(self, pg):
        h = lp_web._cookie_header("abc")
        assert h.startswith("emt_sid=abc;")
        assert "HttpOnly" in h and "SameSite=Lax" in h and "Max-Age=" in h

    def test_logout_deletes_session_and_account(self, pg):
        a = _acct(pg, 100, "Main")
        sid = lp_web._new_session(a)
        lp_web._REQUEST.account = a
        lp_web.do_auth_logout({})       # full logout
        assert pg.session_get(sid) is None      # session row gone
        assert pg.account_get(100) is None      # account row gone
        assert sid not in lp_web._SESSIONS      # dropped from cache

    def test_logout_cannot_unlink_another_accounts_character(self, pg):
        caller = _acct(pg, 100)
        other = _acct(pg, 200)
        lp_web._REQUEST.account = caller
        with pytest.raises(LPError, match="does not belong"):
            lp_web.do_auth_logout({"char_id": ["200"]})
        assert pg.char_account_get(200) == other.account_id
        assert 100 in caller.characters


class TestScanCap:
    def test_saturated_scans_return_503(self, pg):
        acquired = 0
        while lp_web._SCAN_SLOTS.acquire(blocking=False):
            acquired += 1
        try:
            h = _FakeHandler("")
            h._handle_sse_scan({}, lambda q, emit=None: {}, "lp")
            assert h.sent[0] == 503
        finally:
            for _ in range(acquired):
                lp_web._SCAN_SLOTS.release()

    def test_slot_released_after_scan(self, pg):
        # A completed scan must return its slot (no leak). _FakeHandler lacks the
        # SSE socket methods, so stub the streaming bits to exercise the finally.
        h = _FakeHandler("")
        h.send_response = lambda *a, **k: None
        h.send_header = lambda *a, **k: None
        h.end_headers = lambda *a, **k: None
        h._sse_emit = lambda data: None
        before = lp_web._SCAN_SLOTS._value
        h._handle_sse_scan({}, lambda q, emit=None: {"rows": []}, "arb")
        assert lp_web._SCAN_SLOTS._value == before


# ── Legacy → account migration ────────────────────────────────────────────────

class TestMigration:
    def test_migrates_v2_blob_and_settings(self, pg):
        pg.kv["eve_auth"] = {
            "version": 2, "active_char_id": 100,
            "characters": [
                {"character_id": 100, "name": "Main", "scopes": [], "refresh_token": "rt1"},
                {"character_id": 200, "name": "Alt", "scopes": [], "refresh_token": "rt2"},
            ],
        }
        pg.user_settings[100] = {"active_tab": "ind"}
        lp_web._migrate_legacy_auth()
        # account created keyed by the active char, both chars indexed to it
        assert 100 in pg.accounts
        assert pg.char_account[100] == 100
        assert pg.char_account[200] == 100
        # old per-character settings carried over to the account key
        assert pg.account_settings[100] == {"active_tab": "ind"}
        assert pg.kv.get("eve_auth_migrated") is True

    def test_migration_is_idempotent(self, pg):
        pg.kv["eve_auth"] = {
            "version": 2, "active_char_id": 5,
            "characters": [{"character_id": 5, "name": "X", "scopes": [], "refresh_token": "r"}],
        }
        lp_web._migrate_legacy_auth()
        # second run must not raise or duplicate
        pg.accounts.clear()
        lp_web._migrate_legacy_auth()
        assert pg.accounts == {}   # flag already set → no re-migration

    def test_no_legacy_blob_just_sets_flag(self, pg):
        lp_web._migrate_legacy_auth()
        assert pg.kv.get("eve_auth_migrated") is True
        assert pg.accounts == {}


class TestCounterMigration:
    def test_delivered_jobs_from_bare_and_namespaced(self, pg):
        _acct(pg, 100, "Main")          # account 100, char_account[100]=100
        pg.char_account[200] = 100      # alt also on account 100
        # bare (pre-1.81.0) historical counts
        pg.kv["ind_jobs_delivered"] = {
            "100": {"seen_job_ids": [1, 2], "total_runs": 50, "total_jobs": 5,
                    "since": 1.0, "by_product": {}},
        }
        # namespaced (post-1.81.0) re-baselined entry — should only union seen ids
        pg.kv["ind_jobs_delivered:100"] = {
            "100": {"seen_job_ids": [2, 3], "total_runs": 0, "total_jobs": 0,
                    "since": 2.0, "by_product": {}},
            "200": {"seen_job_ids": [9], "total_runs": 7, "total_jobs": 1,
                    "since": 3.0, "by_product": {}},
        }
        lp_web._migrate_counters()
        e100 = pg.delivered_jobs[(100, 100)]
        assert e100["total_runs"] == 50                       # historical kept
        assert set(e100["seen_job_ids"]) == {1, 2, 3}         # ids unioned
        assert pg.delivered_jobs[(100, 200)]["total_runs"] == 7
        assert pg.kv["counters_migrated"] is True

    def test_idempotent(self, pg):
        _acct(pg, 5, "X")
        pg.kv["ind_jobs_delivered:5"] = {
            "5": {"seen_job_ids": [], "total_runs": 3, "total_jobs": 1,
                  "since": 1.0, "by_product": {}}}
        lp_web._migrate_counters()
        pg.delivered_jobs.clear()
        lp_web._migrate_counters()      # flag set → no re-migration
        assert pg.delivered_jobs == {}


# ── Re-login resolves to the existing account (via the char index) ────────────

class TestReLogin:
    def test_known_character_rejoins_its_account(self, pg):
        a = _acct(pg, 100, "Main")
        # A fresh visit (no cookie) for a character already tied to an account
        # should resolve to that same account, not a new one.
        assert pg.char_account_get(100) == 100
        resolved = lp_web._get_account_by_id(pg.char_account_get(100))
        assert resolved.account_id == a.account_id


# ── Split accounts: one character in two accounts must never strand data ───────

def _two_char_acct(fake, aid, cids):
    a = lp_web.Account(aid)
    for cid in cids:
        a.characters[cid] = {"character_id": cid, "name": f"C{cid}", "scopes": [],
                             "refresh_token": f"rt{aid}", "access_token": None,
                             "expires_at": 0}
    a.active_char_id = cids[0]
    lp_web._persist_account(a)
    with lp_web._REGISTRY_LOCK:
        lp_web._ACCOUNTS[aid] = a
    return a


class TestLogoutKeepsSession:
    def _logout(self, pg, acct, q):
        h = _FakeHandler(f"emt_sid={lp_web._new_session(acct)}")
        h.path = "/api/auth/logout" + q
        h.do_GET()
        return h

    def test_removing_one_char_keeps_the_cookie(self, pg):
        a = _two_char_acct(pg, 100, [100, 200])
        h = self._logout(pg, a, "?char_id=200")
        assert h.sent[1] == {"ok": True, "logged_out": False}
        assert h.set_cookie is None            # still logged in as 100
        assert 200 not in a.characters and pg.account_get(100) is not None

    def test_removing_last_char_or_full_logout_expires_cookie(self, pg):
        a = _two_char_acct(pg, 100, [100])
        h = self._logout(pg, a, "?char_id=100")
        assert h.sent[1]["logged_out"] is True
        assert "Max-Age=0" in h.set_cookie
        b = _two_char_acct(pg, 300, [300, 400])
        h = self._logout(pg, b, "")
        assert "Max-Age=0" in h.set_cookie


class TestMergeBlob:
    def test_lists_union_by_id_keep_wins(self):
        keep = [{"id": 1, "v": "k"}]
        other = [{"id": 1, "v": "o"}, {"id": 2, "v": "o"}]
        assert lp_web._merge_blob(keep, other) == [{"id": 1, "v": "k"}, {"id": 2, "v": "o"}]

    def test_empty_keep_list_takes_other(self):
        assert lp_web._merge_blob([], [{"id": 1}]) == [{"id": 1}]

    def test_nested_dicts_and_ledgers(self):
        keep = {"20": [{"transaction_id": 1, "units": 5}], "v": 1}
        other = {"20": [{"transaction_id": 2, "units": 3}], "183": [], "v": 9}
        out = lp_web._merge_blob(keep, other)
        assert [f["transaction_id"] for f in out["20"]] == [1, 2]
        assert out["183"] == [] and out["v"] == 1

    def test_unidentifiable_lists_keep_survivor(self):
        assert lp_web._merge_blob([1, 2], [3]) == [1, 2]


class TestSplitAccountHeal:
    """The Dec-15 incident: char A's account (all history) and a fresh account
    holding B + A. Every module read the fresh, empty account."""

    def _split(self, pg):
        old = _two_char_acct(pg, 100, [100])
        new = _two_char_acct(pg, 200, [200, 100])
        pg.char_account[100] = 100   # the old account keeps re-claiming the index
        pg.kv["ind_tracked_builds:100"] = [{"id": "b1"}, {"id": "b2"}]
        pg.kv["ind_tracked_builds:200"] = []
        pg.kv["mining_ledger:200"] = {"chars": {"200": {"rows": {"d|s|1": 5}}}}
        pg.kv["ind_last_scan:100"] = {"scan": "old"}
        pg.kv["ind_last_scan:200"] = {"scan": "new"}
        pg.prefs[(100, "tab")] = "industry"
        pg.prefs[(200, "tab")] = "combat"
        pg.prefs[(200, "only_new")] = 1
        sid = lp_web._new_session(new)
        return old, new, sid

    def test_heal_merges_into_the_account_with_history(self, pg):
        old, new, sid = self._split(pg)
        assert lp_web._heal_split_accounts() == 1
        assert pg.account_get(200) is None
        assert set(old.characters) == {100, 200}
        assert pg.char_account_get(200) == 100 and pg.char_account_get(100) == 100
        # the user's existing cookie now resolves to the merged account
        assert pg.session_get(sid) == 100
        assert lp_web._resolve_session(sid) is old
        assert [b["id"] for b in pg.kv["ind_tracked_builds:100"]] == ["b1", "b2"]
        assert pg.kv["mining_ledger:100"]["chars"]["200"]["rows"] == {"d|s|1": 5}
        assert pg.kv["ind_last_scan:100"] == {"scan": "old"}   # snapshot, not unioned
        assert pg.prefs[(100, "tab")] == "industry" and pg.prefs[(100, "only_new")] == 1
        assert 200 not in lp_web._ACCOUNTS
        assert lp_web._heal_split_accounts() == 0             # idempotent

    def test_no_split_no_merge(self, pg):
        _two_char_acct(pg, 100, [100, 101])
        _two_char_acct(pg, 300, [300])
        assert lp_web._heal_split_accounts() == 0
        assert pg.account_get(300) is not None


class TestLinkMerges:
    exchange = TestOAuthBinding.exchange
    _begin = TestOAuthBinding._begin
    _callback = TestOAuthBinding._callback

    def test_linking_another_accounts_character_merges(self, pg, exchange):
        # 999 (the character the SSO returns) already owns an account with history.
        owner = _acct(pg, 999)
        pg.kv["ind_tracked_builds:999"] = [{"id": "x"}]
        fresh = _acct(pg, 100)
        cookie = f"emt_sid={lp_web._new_session(fresh)}"
        state, nonce = self._begin(cookie)
        h = self._callback(state, f"{cookie}; {nonce}")
        assert h.redirect[0] == "/"
        assert pg.account_get(100) is None
        assert set(owner.characters) == {999, 100}
        assert pg.char_account_get(100) == 999
        assert lp_web._resolve_session(cookie.split("=", 1)[1]) is owner

    def test_linking_keeps_the_bigger_account(self, pg, exchange):
        _acct(pg, 999)                                  # stray, no history
        main = _acct(pg, 100)
        pg.kv["ind_tracked_builds:100"] = [{"id": "a"}, {"id": "b"}]
        cookie = f"emt_sid={lp_web._new_session(main)}"
        state, nonce = self._begin(cookie)
        self._callback(state, f"{cookie}; {nonce}")
        assert pg.account_get(999) is None
        assert set(main.characters) == {100, 999}
        assert pg.char_account_get(999) == 100
