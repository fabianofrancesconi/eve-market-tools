"""
Tests for multi-character (alt account) support + the multi-user account model.

Covers: v1→v2 auth migration (legacy file mode), per-character token refresh,
character switching, logout (single + all), cross-character blueprint
annotations, and combined char data output shape.
"""
import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import sso_core

# Import the web module for integration tests
import importlib.util
_spec = importlib.util.spec_from_file_location(
    "lp_web", Path(__file__).resolve().parent.parent / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)
from lp_core import LPError

@pytest.fixture(autouse=True)
def _no_live_wallet(monkeypatch):
    """The char sweep also reads wallet transactions and the wallet journal;
    tests that don't care about them get empty ones instead of a live ESI call.
    A test's own monkeypatch overrides these."""
    monkeypatch.setattr(lp_web.sso_core, "fetch_wallet_transactions",
                        lambda *a, **k: ([], {}))
    monkeypatch.setattr(lp_web.sso_core, "fetch_wallet_journal", lambda *a, **k: [])



def _acct(chars=None, active=None):
    """Build an Account from {cid: name} (or richer {cid: dict})."""
    ids = list((chars or {}).keys())
    a = lp_web.Account(ids[0] if ids else 1)
    for cid, val in (chars or {}).items():
        if isinstance(val, dict):
            a.characters[cid] = {"character_id": cid, "scopes": [],
                                 "refresh_token": "x", **val}
        else:
            a.characters[cid] = {"character_id": cid, "name": val,
                                 "scopes": [], "refresh_token": "x"}
    a.active_char_id = active if (active in a.characters) else (ids[0] if ids else None)
    return a


def _use_account(acct):
    lp_web._REQUEST.account = acct


@pytest.fixture(autouse=True)
def _legacy_mode(monkeypatch):
    """These tests exercise the legacy (file-backed, single-account) path."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    lp_web._REQUEST.account = None
    # do_char_data caches per-character bundles in module globals for 120s. Other
    # test files fetch data for the same character ids (1, 2), so a leaked entry
    # would satisfy this file's fetch from stale data instead of its own mocks —
    # a real, order-dependent flake. Clear the caches around every test here.
    lp_web._CHAR_DATA_CACHE.clear()
    lp_web._CHAR_DATA_SIG.clear()
    yield
    lp_web._REQUEST.account = None
    lp_web._CHAR_DATA_CACHE.clear()
    lp_web._CHAR_DATA_SIG.clear()


# ── Auth file migration (v1 → v2), legacy mode ───────────────────────────────

class TestAuthMigration:
    def test_v1_file_migrates_to_v2(self, tmp_path, monkeypatch):
        """Existing single-character eve_auth.json loads into the legacy account."""
        v1_data = {
            "refresh_token": "old_refresh",
            "character_id": 123,
            "name": "OldChar",
            "scopes": ["esi-skills.read_skills.v1"],
        }
        (tmp_path / "eve_auth.json").write_text(json.dumps(v1_data))
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "characters", {})
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "active_char_id", None)
        lp_web._startup_restore()
        acct = lp_web._LEGACY_ACCOUNT
        assert 123 in acct.characters
        assert acct.characters[123]["name"] == "OldChar"
        assert acct.characters[123]["refresh_token"] == "old_refresh"
        assert acct.active_char_id == 123
        # Verify it rewrote as v2
        saved = json.loads((tmp_path / "eve_auth.json").read_text(encoding="utf-8"))
        assert saved["version"] == 2
        assert len(saved["characters"]) == 1
        assert saved["characters"][0]["character_id"] == 123

    def test_v2_file_loads_multiple_characters(self, tmp_path, monkeypatch):
        v2_data = {
            "version": 2,
            "active_char_id": 100,
            "characters": [
                {"character_id": 100, "name": "Main", "scopes": [], "refresh_token": "rt1"},
                {"character_id": 200, "name": "Alt", "scopes": [], "refresh_token": "rt2"},
            ],
        }
        (tmp_path / "eve_auth.json").write_text(json.dumps(v2_data))
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "characters", {})
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "active_char_id", None)
        lp_web._startup_restore()
        acct = lp_web._LEGACY_ACCOUNT
        assert 100 in acct.characters
        assert 200 in acct.characters
        assert acct.active_char_id == 100

    def test_empty_file_means_no_login(self, tmp_path, monkeypatch):
        (tmp_path / "eve_auth.json").write_text("{}")
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "characters", {})
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "active_char_id", None)
        lp_web._startup_restore()
        assert lp_web._LEGACY_ACCOUNT.characters == {}
        assert lp_web._LEGACY_ACCOUNT.active_char_id is None

    def test_v2_with_deleted_active_char_falls_back(self, tmp_path, monkeypatch):
        """If active_char_id points to a character not in the list, pick first."""
        v2_data = {
            "version": 2,
            "active_char_id": 999,
            "characters": [
                {"character_id": 100, "name": "Main", "scopes": [], "refresh_token": "rt1"},
            ],
        }
        (tmp_path / "eve_auth.json").write_text(json.dumps(v2_data))
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "characters", {})
        monkeypatch.setattr(lp_web._LEGACY_ACCOUNT, "active_char_id", None)
        lp_web._startup_restore()
        assert lp_web._LEGACY_ACCOUNT.active_char_id == 100


# ── Token refresh per character ───────────────────────────────────────────────

class TestPerCharToken:
    def test_access_token_refreshes_correct_character(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        acct = _acct({
            1: {"name": "A", "refresh_token": "rt_A", "access_token": None, "expires_at": 0},
            2: {"name": "B", "refresh_token": "rt_B", "access_token": "valid_B",
                "expires_at": time.time() + 3600},
        }, active=1)
        monkeypatch.setenv("EVE_CLIENT_ID", "test123")  # client_id now comes from env

        # Mock token refresh for char 1
        fake_jwt = sso_core._b64url(b'{"a":1}') + "." + sso_core._b64url(
            json.dumps({"sub": "CHARACTER:EVE:1", "name": "A", "scp": []}).encode()
        ) + "." + sso_core._b64url(b'sig')
        mock_tok = {"access_token": fake_jwt, "refresh_token": "rt_A_new", "expires_in": 1200}
        monkeypatch.setattr(sso_core, "refresh_access_token", lambda *a, **k: mock_tok)

        token = lp_web._access_token(acct, 1)
        assert token == fake_jwt
        assert acct.characters[1]["access_token"] == fake_jwt

        # Char 2 doesn't need refresh — returns cached token
        assert lp_web._access_token(acct, 2) == "valid_B"

    def test_access_token_defaults_to_active(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        acct = _acct({
            2: {"name": "B", "refresh_token": "rt", "access_token": "tok_B",
                "expires_at": time.time() + 3600},
        }, active=2)
        assert lp_web._access_token(acct) == "tok_B"


# ── Env-based EVE login config (client_id + callback from env, not settings) ──

class TestEnvAuthConfig:
    def test_client_id_from_env(self, monkeypatch):
        monkeypatch.delenv("EVE_CLIENT_ID", raising=False)
        assert lp_web._eve_client_id() == ""
        monkeypatch.setenv("EVE_CLIENT_ID", "  cid-123  ")
        assert lp_web._eve_client_id() == "cid-123"  # trimmed

    def test_callback_from_env_overrides_localhost(self, monkeypatch):
        monkeypatch.setenv("EVE_CALLBACK_URL", "https://app.example/callback")
        assert lp_web._callback_url() == "https://app.example/callback"

    def test_callback_falls_back_to_localhost_when_unset(self, monkeypatch):
        monkeypatch.delenv("EVE_CALLBACK_URL", raising=False)
        monkeypatch.setattr(lp_web, "_SERVER_PORT", 8765)
        assert lp_web._callback_url() == "http://localhost:8765/callback"


# ── Auth status, switch, logout ───────────────────────────────────────────────

class TestAuthEndpoints:
    def _setup_two_chars(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp_web, "CACHE_DIR", tmp_path)
        acct = _acct({
            10: {"name": "Main", "scopes": ["s1"], "refresh_token": "rt1",
                 "access_token": None, "expires_at": 0},
            20: {"name": "Alt", "scopes": ["s2"], "refresh_token": "rt2",
                 "access_token": None, "expires_at": 0},
        }, active=10)
        acct.skill_profiles = {10: {}, 20: {}}
        acct.bp_me_tes = {10: {}, 20: {}}
        _use_account(acct)
        return acct

    def test_auth_status_returns_all_characters(self, monkeypatch, tmp_path):
        self._setup_two_chars(monkeypatch, tmp_path)
        st = lp_web.do_auth_status({})
        assert st["logged_in"] is True
        assert len(st["characters"]) == 2
        assert st["active_char_id"] == 10
        assert st["character_id"] == 10
        assert st["name"] == "Main"

    def test_switch_active_character(self, monkeypatch, tmp_path):
        acct = self._setup_two_chars(monkeypatch, tmp_path)
        # Stub skill/bp refresh to avoid actual ESI calls
        monkeypatch.setattr(lp_web, "_refresh_skill_profile", lambda a, cid: None)
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints", lambda a, cid: None)
        result = lp_web.do_auth_switch({"active_char_id": ["20"]})
        assert result["active_char_id"] == 20
        assert result["name"] == "Alt"
        assert acct.active_char_id == 20

    def test_switch_active_character_refreshes_skills_and_blueprints(self, monkeypatch, tmp_path):
        """Switching the active character re-pulls its skills + blueprints, since
        it now also drives the Industry planner."""
        self._setup_two_chars(monkeypatch, tmp_path)
        refreshed = []
        monkeypatch.setattr(lp_web, "_refresh_skill_profile", lambda a, cid: refreshed.append(("skills", cid)))
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints", lambda a, cid: refreshed.append(("bps", cid)))
        lp_web.do_auth_switch({"active_char_id": ["20"]})
        assert ("skills", 20) in refreshed
        assert ("bps", 20) in refreshed

    def test_switch_invalid_char_id_ignored(self, monkeypatch, tmp_path):
        acct = self._setup_two_chars(monkeypatch, tmp_path)
        monkeypatch.setattr(lp_web, "_refresh_skill_profile", lambda a, cid: None)
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints", lambda a, cid: None)
        lp_web.do_auth_switch({"active_char_id": ["999"]})
        assert acct.active_char_id == 10  # unchanged

    def test_logout_single_character(self, monkeypatch, tmp_path):
        acct = self._setup_two_chars(monkeypatch, tmp_path)
        lp_web.do_auth_logout({"char_id": ["10"]})
        assert 10 not in acct.characters
        assert 20 in acct.characters
        assert acct.active_char_id == 20

    def test_logout_all(self, monkeypatch, tmp_path):
        acct = self._setup_two_chars(monkeypatch, tmp_path)
        lp_web.do_auth_logout({})
        assert acct.characters == {}
        assert acct.active_char_id is None


# ── Cross-character blueprint annotations ─────────────────────────────────────

class TestCrossCharBlueprintAnnotations:
    def test_other_owners_populated_in_scan_rows(self, monkeypatch, tmp_path):
        """Industry scan rows should carry other_owners from alt characters."""
        acct = _acct({
            1: {"name": "Main", "refresh_token": "x"},
            2: {"name": "Alt", "refresh_token": "y"},
        }, active=1)
        acct.bp_me_tes = {
            1: {681: (10, 20, True, -1)},
            2: {681: (8, 16, True, -1), 999: (0, 0, False, 50)},
        }
        rows = [
            {"blueprint_id": 681, "product_name": "Item A"},
            {"blueprint_id": 999, "product_name": "Item B"},
            {"blueprint_id": 555, "product_name": "Item C"},
        ]
        # Build the other_owners_map the same way do_ind_scan does now.
        ind_cid = acct.active_char_id
        other_owners_map = {}
        with acct.lock:
            bp_snapshot = [(ocid, acct.characters.get(ocid, {}).get("name", "?"),
                            dict(bp_map)) for ocid, bp_map in acct.bp_me_tes.items()]
        for other_cid, other_name, bp_map in bp_snapshot:
            if other_cid == ind_cid:
                continue
            for tid, entry in bp_map.items():
                other_owners_map.setdefault(tid, []).append({
                    "character_id": other_cid,
                    "name": other_name,
                    "me": entry[0], "te": entry[1],
                    "is_bpo": entry[2],
                })
        for r in rows:
            r["other_owners"] = other_owners_map.get(r["blueprint_id"], [])

        # Blueprint 681: Alt also owns it
        assert len(rows[0]["other_owners"]) == 1
        assert rows[0]["other_owners"][0]["name"] == "Alt"
        assert rows[0]["other_owners"][0]["me"] == 8
        # Blueprint 999: only Alt owns it (Main doesn't)
        assert len(rows[1]["other_owners"]) == 1
        assert rows[1]["other_owners"][0]["name"] == "Alt"
        # Blueprint 555: nobody else owns it
        assert rows[2]["other_owners"] == []

    def test_other_owners_in_detail_endpoint(self, monkeypatch, tmp_path):
        """do_ind_detail should include other_owners from alt characters."""
        acct = _acct({
            1: {"name": "Main", "refresh_token": "x"},
            2: {"name": "Alt", "refresh_token": "y"},
        }, active=1)
        acct.bp_me_tes = {
            1: {},
            2: {681: (8, 16, True, -1)},
        }
        # Exercise the same logic do_ind_detail uses for other_owners
        blueprint_id = 681
        ind_cid = acct.active_char_id
        other_owners = []
        with acct.lock:
            for ocid, bp_map in acct.bp_me_tes.items():
                if ocid == ind_cid:
                    continue
                entry = bp_map.get(blueprint_id)
                if entry:
                    other_owners.append({
                        "name": acct.characters.get(ocid, {}).get("name", "?"),
                        "me": entry[0], "te": entry[1],
                        "is_bpo": entry[2] if len(entry) > 2 else True,
                        "max_runs": entry[3] if len(entry) > 3 else -1,
                    })
        assert len(other_owners) == 1
        assert other_owners[0]["name"] == "Alt"
        assert other_owners[0]["me"] == 8
        assert other_owners[0]["te"] == 16
        assert other_owners[0]["is_bpo"] is True
        assert other_owners[0]["max_runs"] == -1

    def test_other_owners_detail_empty_when_no_alt_owns(self, monkeypatch, tmp_path):
        """do_ind_detail should return empty other_owners when no alt has the BP."""
        acct = _acct({
            1: {"name": "Main", "refresh_token": "x"},
            2: {"name": "Alt", "refresh_token": "y"},
        }, active=1)
        acct.bp_me_tes = {1: {681: (10, 20, True, -1)}, 2: {}}
        blueprint_id = 681
        ind_cid = acct.active_char_id
        other_owners = []
        with acct.lock:
            for ocid, bp_map in acct.bp_me_tes.items():
                if ocid == ind_cid:
                    continue
                entry = bp_map.get(blueprint_id)
                if entry:
                    other_owners.append({
                        "name": acct.characters.get(ocid, {}).get("name", "?"),
                        "me": entry[0], "te": entry[1],
                        "is_bpo": entry[2] if len(entry) > 2 else True,
                        "max_runs": entry[3] if len(entry) > 3 else -1,
                    })
        assert other_owners == []


# ── Per-page Industry character assignment (char_id targeting) ────────────────

class TestIndTargetCid:
    def _acct2(self):
        return _acct({
            10: {"name": "Main", "refresh_token": "x"},
            20: {"name": "Alt", "refresh_token": "y"},
        }, active=10)

    def test_defaults_to_active_when_no_param(self):
        acct = self._acct2()
        assert lp_web._ind_target_cid(acct, {}) == 10

    def test_honours_linked_char_id(self):
        acct = self._acct2()
        assert lp_web._ind_target_cid(acct, {"char_id": ["20"]}) == 20

    def test_foreign_char_id_falls_back_to_active(self):
        """A char_id not linked to this account must not be honoured."""
        acct = self._acct2()
        assert lp_web._ind_target_cid(acct, {"char_id": ["999"]}) == 10

    def test_invalid_char_id_falls_back_to_active(self):
        acct = self._acct2()
        assert lp_web._ind_target_cid(acct, {"char_id": ["not-a-number"]}) == 10

    def test_empty_char_id_falls_back_to_active(self):
        acct = self._acct2()
        assert lp_web._ind_target_cid(acct, {"char_id": [""]}) == 10

    def test_assigned_char_selects_its_own_skills_and_blueprints(self):
        """The char resolved for the scan indexes the per-character skill and
        blueprint caches, so assigning an alt yields ITS skills/BPs — and the
        cross-character other_owners annotation still lists the active char."""
        acct = self._acct2()
        acct.skill_profiles = {10: {3380: 5}, 20: {3380: 1}}
        acct.bp_me_tes = {
            10: {681: (10, 20, True, -1)},
            20: {681: (2, 4, True, -1), 999: (0, 0, False, 50)},
        }
        # Assigned to the alt → the alt's caches drive the scan.
        ind_cid = lp_web._ind_target_cid(acct, {"char_id": ["20"]})
        assert ind_cid == 20
        with acct.lock:
            prof = dict(acct.skill_profiles.get(ind_cid, {}))
            bps = dict(acct.bp_me_tes.get(ind_cid, {}))
        assert prof == {3380: 1}                       # alt's skills, not Main's {3380: 5}
        assert bps == {681: (2, 4, True, -1), 999: (0, 0, False, 50)}
        # other_owners for the assigned char (20) lists the active char (10).
        other = {}
        for ocid, bp_map in acct.bp_me_tes.items():
            if ocid == ind_cid:
                continue
            for tid, entry in bp_map.items():
                other.setdefault(tid, []).append(acct.characters[ocid]["name"])
        assert other.get(681) == ["Main"]


# ── Blueprint-ownership refresh on scan (transfers between alts) ──────────────

class TestBlueprintRefreshOnScan:
    def test_refreshes_every_linked_character(self, monkeypatch):
        acct = _acct({1: "A", 2: "B"})
        calls = []
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints",
                            lambda a, cid: calls.append(cid))
        lp_web._refresh_all_blueprints(acct, force=True)
        assert sorted(calls) == [1, 2]

    def test_throttle_skips_rapid_repeat(self, monkeypatch):
        acct = _acct({1: "A"})
        calls = []
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints",
                            lambda a, cid: calls.append(cid))
        lp_web._refresh_all_blueprints(acct, force=True)    # sets bp_refreshed_at
        lp_web._refresh_all_blueprints(acct, force=False)   # within interval → skip
        assert calls == [1]

    def test_force_bypasses_throttle(self, monkeypatch):
        acct = _acct({1: "A"})
        calls = []
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints",
                            lambda a, cid: calls.append(cid))
        lp_web._refresh_all_blueprints(acct, force=True)
        lp_web._refresh_all_blueprints(acct, force=True)    # forced → refreshes again
        assert calls == [1, 1]

    def test_throttle_expires(self, monkeypatch):
        acct = _acct({1: "A"})
        calls = []
        monkeypatch.setattr(lp_web, "_refresh_char_blueprints",
                            lambda a, cid: calls.append(cid))
        lp_web._refresh_all_blueprints(acct, force=False)
        acct.bp_refreshed_at -= (lp_web._BP_REFRESH_MIN_INTERVAL + 1)
        lp_web._refresh_all_blueprints(acct, force=False)   # interval elapsed → refresh
        assert calls == [1, 1]


# ── Skill-profile refresh on scan (newly trained skills take effect at once) ──

class TestSkillRefreshOnScan:
    """A user-initiated Industry scan must re-pull the target character's skills
    so a skill trained since the last 5-min background sweep is reflected on the
    next scan — the reason the buildable flag could lag reality. The tab's
    lightweight preview scans (favorites/owned) keep the cheap lazy behaviour."""

    _Sentinel = type("_Sentinel", (Exception,), {})

    def _drive(self, monkeypatch, query, cached_profile):
        """Run do_ind_scan far enough to hit the skill-refresh decision, then
        abort inside load_sde_industry so we never touch the SDE/network.
        Returns the list of cids _refresh_skill_profile was called for."""
        acct = _acct({10: "Main", 20: "Alt"}, active=10)
        acct.skill_profiles = dict(cached_profile)
        acct.bp_me_tes = {10: {}, 20: {}}
        _use_account(acct)
        refreshed = []
        monkeypatch.setattr(lp_web, "_refresh_all_blueprints",
                            lambda a, force=True: None)
        monkeypatch.setattr(lp_web, "_refresh_skill_profile",
                            lambda a, cid: (refreshed.append(cid),
                                            a.skill_profiles.setdefault(cid, {})))
        def _boom(*a, **k):
            raise self._Sentinel
        monkeypatch.setattr(lp_web.ind_core, "load_sde_industry", _boom)
        with pytest.raises(self._Sentinel):
            lp_web.do_ind_scan(query)
        return refreshed

    def test_full_scan_always_refreshes_target(self, monkeypatch):
        # Profile already cached, yet a full scan re-pulls it anyway.
        refreshed = self._drive(monkeypatch, {}, {10: {3380: 5}})
        assert refreshed == [10]

    def test_full_scan_refreshes_assigned_alt(self, monkeypatch):
        refreshed = self._drive(monkeypatch, {"char_id": ["20"]}, {20: {3380: 5}})
        assert refreshed == [20]

    def test_preview_scan_skips_refresh_when_cached(self, monkeypatch):
        # favorites/owned preview scans don't re-pull an already-cached profile.
        for flag in ("favorites_only", "owned_only"):
            refreshed = self._drive(monkeypatch, {flag: ["1"]}, {10: {3380: 5}})
            assert refreshed == [], flag

    def test_preview_scan_lazy_populates_when_missing(self, monkeypatch):
        # ...but still populates it if the target has no cached profile at all.
        refreshed = self._drive(monkeypatch, {"favorites_only": ["1"]}, {})
        assert refreshed == [10]

    def test_active_job_bp_keeps_researched_me_te(self, monkeypatch):
        """A researched blueprint tied up in an active manufacturing job is
        omitted from /blueprints/, but its cached ME/TE must survive rather than
        resetting to 0/0 while it builds."""
        acct = _acct({1: "A"})
        acct.bp_me_tes = {1: {681: (10, 20, True, -1)}}   # previously known research
        monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
        # /blueprints/ no longer lists 681 (it's in a running job).
        monkeypatch.setattr(sso_core, "fetch_character_blueprints",
                            lambda t, c, s: [])
        monkeypatch.setattr(sso_core, "fetch_industry_jobs",
                            lambda t, c, s: [{"activity_id": 1, "status": "active",
                                              "blueprint_type_id": 681}])
        lp_web._refresh_char_blueprints(acct, 1)
        assert acct.bp_me_tes[1][681] == (10, 20, True, -1)

    def test_active_job_bp_unknown_defaults_to_zero(self, monkeypatch):
        """With no prior knowledge of a blueprint in an active job, ownership is
        still proven from the job, defaulting to 0/0 BPO."""
        acct = _acct({1: "A"})
        acct.bp_me_tes = {1: {}}
        monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
        monkeypatch.setattr(sso_core, "fetch_character_blueprints",
                            lambda t, c, s: [])
        monkeypatch.setattr(sso_core, "fetch_industry_jobs",
                            lambda t, c, s: [{"activity_id": 1, "status": "active",
                                              "blueprint_type_id": 999}])
        lp_web._refresh_char_blueprints(acct, 1)
        assert acct.bp_me_tes[1][999] == (0, 0, True, -1)


# ── Combined char data output ─────────────────────────────────────────────────

class TestCombinedCharData:
    def test_combined_output_shape(self, monkeypatch, tmp_path):
        """do_char_data returns combined_wallet, combined_jobs etc."""
        cache = tmp_path / "cache"
        cache.mkdir()
        monkeypatch.setattr(lp_web, "CACHE_DIR", cache)
        monkeypatch.setattr(lp_web, "JOBS_TRACK_PATH", cache / "jobs.json")
        monkeypatch.setattr(lp_web, "ORDER_EVENTS_PATH", cache / "order_events.json")
        acct = _acct({
            1: {"name": "Main", "refresh_token": "rt1", "access_token": "tok1",
                "expires_at": time.time() + 3600},
            2: {"name": "Alt", "refresh_token": "rt2", "access_token": "tok2",
                "expires_at": time.time() + 3600},
        }, active=1)
        acct.skill_profiles = {1: {}, 2: {}}
        acct.bp_me_tes = {1: {}, 2: {}}
        _use_account(acct)
        # Mock all ESI fetchers
        monkeypatch.setattr(lp_web.sso_core, "fetch_wallet", lambda *a, **k: 500_000.0)
        monkeypatch.setattr(lp_web.sso_core, "fetch_skills",
                            lambda *a, **k: {"total_sp": 1_000_000, "skills": []})
        monkeypatch.setattr(lp_web.sso_core, "fetch_skillqueue", lambda *a, **k: [])
        monkeypatch.setattr(lp_web.sso_core, "fetch_loyalty_points", lambda *a, **k: ([], {}))
        monkeypatch.setattr(lp_web.sso_core, "fetch_industry_jobs", lambda *a, **k: [])
        monkeypatch.setattr(lp_web.sso_core, "fetch_market_orders", lambda *a, **k: ([], {}))
        monkeypatch.setattr(lp_web.sso_core, "fetch_character_blueprints",
                            lambda token, cid, session: [{
                                "type_id": 100, "quantity": -1, "runs": -1,
                                "material_efficiency": cid,
                                "time_efficiency": cid * 2,
                            }])

        out = lp_web.do_char_data({})
        assert out["combined_wallet"] == 1_000_000.0  # 500k × 2 characters
        assert "characters" in out
        assert len(out["characters"]) == 2
        assert out["active_char_id"] == 1
        assert out["combined_jobs"] == []
        assert out["combined_orders"] == []
        assert [c["bp_levels"][100] for c in out["characters"]] == [
            (1, 2, True, -1), (2, 4, True, -1)]

    def test_combined_runs_tracked_merges_by_product(self, monkeypatch):
        """The combined bundle must sum each character's per-product delivered
        runs — the client renders combined_runs_tracked.by_product, which used to
        be left empty because only the scalar totals were aggregated."""
        acct = _acct({1: "Main", 2: "Alt"}, active=1)
        _use_account(acct)

        def fake_fetch(a, cid):
            if cid == 1:
                return {"character_id": 1, "name": "Main", "wallet": 0.0,
                        "runs_tracked": {"total_runs": 30, "total_jobs": 2,
                                         "since": 1.0, "by_product": {
                            "587": {"name": "Rifter", "runs": 20, "jobs": 1},
                            "588": {"name": "Punisher", "runs": 10, "jobs": 1}}}}
            return {"character_id": 2, "name": "Alt", "wallet": 0.0,
                    "runs_tracked": {"total_runs": 5, "total_jobs": 1,
                                     "since": 1.0, "by_product": {
                        "587": {"name": "Rifter", "runs": 5, "jobs": 1}}}}
        monkeypatch.setattr(lp_web, "_fetch_one_char_data", fake_fetch)

        out = lp_web.do_char_data({})
        combined = out["combined_runs_tracked"]
        assert combined["total_runs"] == 35
        assert combined["total_jobs"] == 3
        # Rifter delivered by both chars is summed; Punisher only by Main.
        assert combined["by_product"]["587"]["runs"] == 25
        assert combined["by_product"]["587"]["jobs"] == 2
        assert combined["by_product"]["587"]["name"] == "Rifter"
        assert combined["by_product"]["588"]["runs"] == 10
        # runs_tracked (what the client reads) mirrors the combined bundle.
        assert out["runs_tracked"]["by_product"]["587"]["runs"] == 25
