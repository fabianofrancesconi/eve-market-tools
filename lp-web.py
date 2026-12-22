#!/usr/bin/env python3
"""
EVE Market Tools — unified web UI.

Three apps in one local server:
  • LP Store  — ranks LP-store offers by ISK/LP with drill-down shopping lists.
  • Arbitrage — scans a region for negative-spread (instant-flip) opportunities.
  • Industry  — ranks manufacturable items (T1 + T2 invention) by ISK/hour after
                material, job-install and blueprint cost, from a local SDE copy.

    pip install requests
    python lp-web.py            # opens http://localhost:8765
    python lp-web.py --port 9000 --no-browser
"""
__version__ = "1.173.20"

import argparse
import base64
import concurrent.futures
import datetime
import email.utils
import hashlib
import html
import json
import math
import os
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

_FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    b'<rect width="32" height="32" rx="4" fill="#080d11"/>'
    b'<rect x="3" y="21" width="7" height="8" rx="1" fill="#4fc3f7"/>'
    b'<rect x="12.5" y="15" width="7" height="14" rx="1" fill="#4fc3f7"/>'
    b'<rect x="22" y="8" width="7" height="21" rx="1" fill="#c8a040"/>'
    b'<polyline points="6.5,19 16,13 25.5,6" stroke="#4caf76"'
    b' stroke-width="2.5" fill="none" stroke-linecap="round"'
    b' stroke-linejoin="round"/>'
    b'</svg>'
)
_FAVICON_B64 = base64.b64encode(_FAVICON_SVG).decode()

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import arb_core
import contract_core
import lp_core
import ind_core
import ind_track
import ind_research
import combat
import mining
import mining_sites
import sso_core
import pg_store
from lp_core import (
    ESI, HEADERS, HIGH_SPREAD_PCT, JITA_STATION_ID, LPError, build_detail, default_cache_dir,
    TRADE_HUBS, enrich_liquidity, evaluate, fetch_history_highs, fetch_history_spikes,
    fetch_history_prices, fetch_history_series, fetch_history_volumes,
    fetch_orderbook_jita, fetch_order_rank, fetch_prices, fetch_prices_esi,
    fetch_sell_order_stats, get_offers,
    load_json, overlay_packaged_volumes, resolve_corp_id, resolve_corp_name, resolve_names,
    resolve_station_names, resolve_station_region,
    resolve_volumes, row_is_profitable, save_json, suggested_list_price,
)

SESSION = requests.Session()
# The server process (and this session's pooled keep-alive connections) lives
# for as long as the browser tab is open. ESI/Fuzzwork close idle connections
# server-side after a while, so the next reused pooled connection raises
# ConnectionError("Remote end closed connection without response") — retry
# transparently on a fresh connection instead of surfacing that to the UI.
# urllib3 treats that as a "read" error and, by default, only retries it for
# methods it considers safe to repeat — which excludes POST. Every POST this
# app makes through SESSION (bulk /universe/names/ and /universe/ids/ lookups,
# SSO token exchange/refresh) is either a pure read or already single-use-safe,
# so add POST to the retryable set rather than let a stale connection surface
# as a 500 on whichever endpoint happened to reuse it (e.g. /api/char/data).
_RETRY = Retry(total=3, connect=3, read=3, backoff_factor=0.3,
               status_forcelist=(502, 503, 504),
               allowed_methods=frozenset(Retry.DEFAULT_ALLOWED_METHODS | {"POST"}))
# pool_maxsize > the default 10: the Industry tradeability fill fetches with
# several worker threads per job, and an undersized pool just discards (and
# re-handshakes) the surplus connections.
SESSION.mount("https://", HTTPAdapter(max_retries=_RETRY, pool_maxsize=32))
SESSION.mount("http://", HTTPAdapter(max_retries=_RETRY, pool_maxsize=32))
CACHE_DIR = default_cache_dir()
JOBS_TRACK_PATH = CACHE_DIR / "ind_jobs_delivered.json"  # cumulative delivered-run counter
ORDER_EVENTS_PATH = CACHE_DIR / "order_events.json"  # market order sale/fill events
IND_BUILDS_PATH = CACHE_DIR / "ind_tracked_builds.json"  # frozen build-batch snapshots
IND_SELL_LEDGER_PATH = CACHE_DIR / "ind_sell_ledger.json"  # per-product wallet sell fills
IND_OBSERVED_LEDGER_PATH = CACHE_DIR / "ind_observed_ledger.json"  # per-product order-diff sell units
IND_LISTED_UNITS_PATH = CACHE_DIR / "ind_listed_units.json"  # per-char open sell-order volume
IND_BROKER_FEES_PATH = CACHE_DIR / "ind_broker_fees.json"  # wallet-journal broker/relist fees
IND_ORDER_ISSUES_PATH = CACHE_DIR / "ind_order_issues.json"  # observed order list/modify events
IND_TRACK_MIGRATED_PATH = CACHE_DIR / "ind_track_migrated.json"  # one-time migration sentinel
IND_ARCHIVED_FROZEN_PATH = CACHE_DIR / "ind_archived_frozen.json"  # archived-freeze sentinel
IND_RESEARCH_JOBS_PATH = CACHE_DIR / "ind_research_jobs.json"  # ME/TE research-job ledger
IND_BP_LEVELS_PATH = CACHE_DIR / "ind_bp_levels.json"  # per-item last-known blueprint ME/TE
WALLET_HISTORY_PATH = CACHE_DIR / "wallet_history.json"  # ISK balance time-series
LOCATION_TRAIL_PATH = CACHE_DIR / "location_trail.json"  # exploration system trail
LOCATION_TRACK_PATH = CACHE_DIR / "location_tracking.json"  # live-session state
EXPLORATION_SESSIONS_PATH = CACHE_DIR / "exploration_sessions.json"  # session journal
PREFS_PATH = CACHE_DIR / "prefs.json"            # row-per-setting store, file mode
FAVORITES_PATH = CACHE_DIR / "favorites.json"    # industry watchlist, file mode
PROFILES_PATH = CACHE_DIR / "profiles.json"      # build-location profiles, file mode
LP_LAST_SCAN_PATH = CACHE_DIR / "lp_last_scan.json"
IND_LAST_SCAN_PATH = CACHE_DIR / "ind_last_scan.json"
REFRESHED_CORPS = set()

# ── EVE SSO / accounts / sessions ────────────────────────────────────────────
# An *account* is a set of linked EVE characters; a browser *session* (cookie)
# points at one account. All per-user state lives on the Account object, so
# concurrent users on the public deploy never see each other's characters.
#
# Two modes, gated on pg_store.enabled() (i.e. DATABASE_URL):
#   • multi-user (Postgres): one Account per session, resolved from the cookie;
#     unauthenticated requests to non-public endpoints are rejected (401).
#   • legacy single-user (local `python lp-web.py`, tests): one implicit global
#     account, no cookie and no gate — behaviour is identical to before.

class Account:
    """All state for one user (a set of linked EVE characters).

    `characters`, `skill_profiles` and `bp_me_tes` are only ever mutated/iterated
    under `self.lock`, so a scan running in one request thread can't collide with
    a login/logout in another."""
    def __init__(self, account_id=None):
        self.account_id = account_id            # int, = the first linked char id
        # character_id -> {character_id, name, scopes, refresh_token,
        #                  access_token, expires_at}
        self.characters: dict = {}
        self.active_char_id: int | None = None
        # runtime-only caches (refetched from ESI; never persisted)
        self.skill_profiles: dict = {}          # cid -> {skill_id: level}
        self.bp_me_tes: dict = {}               # cid -> {type_id: (me,te,bpo,runs)}
        self.bp_refreshed_at = 0.0              # last owned-blueprint refresh (throttle)
        self.lock = threading.RLock()


# Pending PKCE handshakes keyed by `state` -> {verifier, redirect_uri, ts}.
_PKCE: dict = {}
_PKCE_LOCK = threading.Lock()
_PKCE_TTL = 600  # abandoned handshakes are swept after 10 minutes

# In-memory caches: cookie sid -> Account, and account_id -> Account. Both are
# hydrated lazily from Postgres and guarded by _REGISTRY_LOCK.
_SESSIONS: dict = {}
_ACCOUNTS: dict = {}
_REGISTRY_LOCK = threading.RLock()
_SESSION_TTL = 30 * 24 * 3600  # idle sessions expire after 30 days

# The single implicit account used only in legacy (no-Postgres) mode.
_LEGACY_ACCOUNT = Account()

# Per-request context (ThreadingHTTPServer = one thread per request). `.account`
# is the resolved Account (or None when unauthenticated in multi-user mode).
_REQUEST = threading.local()

# The host:port the server is actually bound to, for the suggested callback URL.
_SERVER_PORT = 8765

REGION_NAMES = {
    10000002: "The Forge (Jita)",
    10000043: "Domain (Amarr)",
    10000032: "Sinq Laison (Dodixie)",
    10000042: "Metropolis (Hek)",
    10000030: "Heimatar (Rens)",
}

HUB_SYSTEM_IDS = {
    60003760: 30000142,   # Jita
    60008494: 30002187,   # Amarr
    60004588: 30002510,   # Rens
    60011866: 30002659,   # Dodixie
    60005686: 30002053,   # Hek
}

# Arb lookup caches — loaded lazily from disk on first arb scan, updated in-memory.
_ARB_STATION_CACHE: dict = {}
_ARB_VOLUME_CACHE: dict = {}
_ARB_SYSTEM_CACHE: dict = {}
_ARB_ROUTE_CACHE: dict = {}
_ARB_CACHES_LOADED = False
_ARB_CACHE_LOCK = threading.Lock()

# Cap on cross-station spreads that get (expensive) station/route resolution,
# taken by ISK opportunity. When exceeded the scan reports how many were dropped
# rather than silently truncating.
ARB_ENRICH_CAP = 500


def _ensure_arb_caches():
    global _ARB_STATION_CACHE, _ARB_VOLUME_CACHE, _ARB_SYSTEM_CACHE, _ARB_ROUTE_CACHE, _ARB_CACHES_LOADED
    with _ARB_CACHE_LOCK:
        if not _ARB_CACHES_LOADED:
            _ARB_STATION_CACHE, _ARB_VOLUME_CACHE, _ARB_SYSTEM_CACHE, _ARB_ROUTE_CACHE = \
                arb_core.load_lookup_cache(CACHE_DIR)
            _ARB_CACHES_LOADED = True


def _persist_arb_caches(_attempts=3):
    """Serialize the shared arb lookup caches to disk, tolerating a concurrent
    scan mutating them. dict() over a dict that another thread grows can raise
    RuntimeError; since these are disposable disk caches, retry a few times and
    skip this round if it keeps racing rather than failing the scan."""
    for _ in range(_attempts):
        try:
            snapshot = (dict(_ARB_STATION_CACHE), dict(_ARB_VOLUME_CACHE),
                        dict(_ARB_SYSTEM_CACHE), dict(_ARB_ROUTE_CACHE))
        except RuntimeError:
            continue   # mutated mid-copy — try again
        arb_core.save_lookup_cache(CACHE_DIR, *snapshot)
        return True
    return False


# ── Settings service (server-authoritative, row-per-setting) ─────────────────
#
# The server owns every user-touchable preference. There is no "whole settings
# blob" the browser can push: each change writes exactly one thing — one pref
# key, one favorite, one build-location profile — so two edits made seconds
# apart never clobber each other, and a stale/booting browser can never overwrite
# the durable copy. The browser only ever READS the authoritative state on load
# and PATCHES individual keys as the user acts.
#
# Three stores, all account-scoped:
#   * prefs      — a flat {dotted-key: JSON-value} map (filters, columns, toggles,
#                  selected market/corp/category, tab, exploration recents, …)
#   * favorites  — the Industry watchlist (a set of blueprint ids)
#   * profiles   — build-location profiles (a small ordered list of dicts)
#
# Postgres (the Railway deploy) keeps each in its own table (mono_prefs /
# mono_favorites / mono_profiles), keyed by account_id. Local no-login dev keeps
# each in a single JSON file. Both are reached only through the helpers below,
# which take an Account (None ⇒ nothing to store).

# File-mode (no DATABASE_URL, local dev) keeps each store in one JSON file, so a
# write is read-modify-write. The threaded server can run several of these at once
# (e.g. the character refresh pushes tax/broker for several tools together), and
# without a lock two writes for DIFFERENT keys both read the same base and the
# last save_json wins — silently dropping the other key. This lock serialises the
# whole read-modify-write so file mode keeps the same "no key clobbers another"
# guarantee Postgres gets for free from its per-row upserts.
_SETTINGS_FILE_LOCK = threading.Lock()


def _acct_id(acct):
    return acct.account_id if (acct and acct.account_id is not None) else None


def _require_acct_id(acct):
    """The account_id for a write, or raise so the caller returns a clean 400
    instead of silently discarding the change. The auth gate guarantees a
    logged-in account here in Postgres mode, so this only trips on a genuinely
    unpersistable account (never a normal request)."""
    aid = _acct_id(acct)
    if aid is None:
        raise LPError("No account to save settings to — please log in again.")
    return aid


def prefs_all(acct):
    """Every stored preference for the account as a flat {key: value} map."""
    if pg_store.enabled():
        aid = _acct_id(acct)
        return pg_store.prefs_get_all(aid) if aid is not None else {}
    return load_json(PREFS_PATH, {})


def pref_set(acct, key, value):
    """Set (or, when value is None, delete) one preference. One row written."""
    if pg_store.enabled():
        aid = _require_acct_id(acct)
        if value is None:
            pg_store.pref_delete(aid, key)
        else:
            pg_store.pref_set(aid, key, value)
        return
    with _SETTINGS_FILE_LOCK:
        d = load_json(PREFS_PATH, {})
        if value is None:
            d.pop(key, None)
        else:
            d[key] = value
        save_json(PREFS_PATH, d)


def favorites_all(acct):
    if pg_store.enabled():
        aid = _acct_id(acct)
        return pg_store.favorites_list(aid) if aid is not None else []
    return load_json(FAVORITES_PATH, [])


def favorite_set(acct, blueprint_id, present):
    """Add (present=True) or remove one favorited blueprint. One row touched."""
    bp = int(blueprint_id)
    if pg_store.enabled():
        aid = _require_acct_id(acct)
        (pg_store.favorite_add if present else pg_store.favorite_remove)(aid, bp)
        return
    with _SETTINGS_FILE_LOCK:
        favs = load_json(FAVORITES_PATH, [])
        has = bp in favs
        if present and not has:
            favs.append(bp)
        elif not present and has:
            favs = [f for f in favs if f != bp]
        save_json(FAVORITES_PATH, favs)


# The fields of a build-location profile, in table-column order.
_PROFILE_FIELDS = ("name", "system_index", "role_bonus", "facility_tax",
                   "scc_surcharge")


def profiles_all(acct):
    if pg_store.enabled():
        aid = _acct_id(acct)
        return pg_store.profiles_list(aid) if aid is not None else []
    return load_json(PROFILES_PATH, [])


def profile_upsert(acct, profile):
    """Create/replace one build-location profile (identified by profile_id)."""
    pid = str(profile.get("profile_id") or "").strip()
    if not pid:
        raise LPError("Missing profile_id.")
    name = str(profile.get("name") or "")
    # Coerce numerics defensively: a non-numeric value is a bad request (400),
    # not an unhandled 500 from float()/int() blowing up mid-handler.
    try:
        nums = {k: float(profile.get(k) or 0) for k in _PROFILE_FIELDS if k != "name"}
        pos = int(profile.get("pos") or 0)
    except (TypeError, ValueError):
        raise LPError("Invalid build-location profile: numeric field expected.")
    if pg_store.enabled():
        aid = _require_acct_id(acct)
        pg_store.profile_upsert(aid, pid, name, nums["system_index"],
                                nums["role_bonus"], nums["facility_tax"],
                                nums["scc_surcharge"], pos)
        return
    with _SETTINGS_FILE_LOCK:
        rows = [p for p in load_json(PROFILES_PATH, []) if p.get("profile_id") != pid]
        rows.append({"profile_id": pid, "name": name, "pos": pos, **nums})
        rows.sort(key=lambda p: (p.get("pos", 0), p.get("profile_id", "")))
        save_json(PROFILES_PATH, rows)


def profile_delete(acct, profile_id):
    pid = str(profile_id)
    if pg_store.enabled():
        aid = _require_acct_id(acct)
        pg_store.profile_delete(aid, pid)
        return
    with _SETTINGS_FILE_LOCK:
        rows = [p for p in load_json(PROFILES_PATH, []) if p.get("profile_id") != pid]
        save_json(PROFILES_PATH, rows)


# ── Account-scoped durable blobs (counters, order events, last scan) ──────────
# Keyed per account in Postgres so users never see each other's data; a plain
# file in legacy mode (single user).

def _acct_kv_load(acct, key, path, default):
    if pg_store.enabled():
        return pg_store.kv_get(f"{key}:{acct.account_id}", default) if acct else default
    return load_json(path, default)


def _acct_kv_save(acct, key, path, data):
    if pg_store.enabled():
        if acct:
            pg_store.kv_set(f"{key}:{acct.account_id}", data)
    else:
        save_json(path, data)


def _load_last_scan(acct, tag):
    key, path = (("lp_last_scan", LP_LAST_SCAN_PATH) if tag == "lp"
                 else ("ind_last_scan", IND_LAST_SCAN_PATH))
    return _acct_kv_load(acct, key, path, None)


def _save_last_scan(acct, tag, blob):
    key, path = (("lp_last_scan", LP_LAST_SCAN_PATH) if tag == "lp"
                 else ("ind_last_scan", IND_LAST_SCAN_PATH))
    _acct_kv_save(acct, key, path, blob)


# ── EVE SSO helpers ───────────────────────────────────────────────────────────

def _eve_client_id():
    """The EVE application Client ID, from the EVE_CLIENT_ID environment variable
    (configured on the host, e.g. Railway) — not stored in the app settings."""
    return (os.environ.get("EVE_CLIENT_ID") or "").strip()


def _suggested_callback():
    return f"http://localhost:{_SERVER_PORT}/callback"


def _callback_url():
    """The redirect_uri to use — from the EVE_CALLBACK_URL environment variable
    when set (the deploy), else the suggested localhost callback (local dev)."""
    return (os.environ.get("EVE_CALLBACK_URL") or "").strip() or _suggested_callback()


# ── Account / session management ─────────────────────────────────────────────

def current_account():
    """The Account for the in-flight request, or None (unauthenticated)."""
    return getattr(_REQUEST, "account", None)


def require_account():
    """The current Account, or raise LPError. An account always has ≥1 linked
    character (login = EVE SSO), so this doubles as the login check."""
    acct = current_account()
    if acct is None or not acct.characters:
        raise LPError("Log in with EVE to continue.")
    return acct


# `_require_login` kept as an alias for the several handlers that used it.
def _require_login():
    require_account()


def _account_blob(acct):
    """The persistable form of an account (characters + active selection)."""
    return {
        "version": 2,
        "active_char_id": acct.active_char_id,
        "characters": [
            {"character_id": c["character_id"], "name": c["name"],
             "scopes": c["scopes"], "refresh_token": c["refresh_token"]}
            for c in acct.characters.values()
        ],
    }


def _persist_account(acct):
    """Durably store one account's characters + active selection."""
    data = _account_blob(acct)
    if pg_store.enabled():
        if acct.account_id is None:
            return
        pg_store.account_set(acct.account_id, data, time.time())
        for cid in acct.characters:
            pg_store.char_account_set(cid, acct.account_id)
    else:
        sso_core.save_tokens(CACHE_DIR, data)


def _hydrate_account(account_id, saved):
    """Build an Account from a persisted blob (v1 single-char or v2 multi)."""
    acct = Account(account_id)
    if saved.get("version") == 2:
        chars = saved.get("characters", [])
        active = saved.get("active_char_id")
    elif saved.get("refresh_token") and saved.get("character_id"):
        chars = [saved]
        active = saved["character_id"]
    else:
        chars, active = [], None
    for c in chars:
        cid = c["character_id"]
        acct.characters[cid] = {
            "character_id": cid, "name": c.get("name"),
            "scopes": c.get("scopes", []),
            "refresh_token": c["refresh_token"],
            "access_token": None, "expires_at": 0,
        }
    acct.active_char_id = active if active in acct.characters else next(iter(acct.characters), None)
    return acct


def _get_account_by_id(account_id):
    """Load (and cache) the account with this id from Postgres, or None."""
    with _REGISTRY_LOCK:
        acct = _ACCOUNTS.get(account_id)
    if acct is not None:
        return acct
    data = pg_store.account_get(account_id)
    if data is None:
        return None
    acct = _hydrate_account(account_id, data)
    # Two requests can race to hydrate the same account; keep whichever landed
    # first so every session shares ONE Account object — the live-update pubsub is
    # keyed on id(acct), and a split would leave a browser listening on the wrong one.
    with _REGISTRY_LOCK:
        return _ACCOUNTS.setdefault(account_id, acct)


_SESSION_TOUCH_INTERVAL = 3600           # bump DB last_seen at most hourly per sid
_SESSION_TOUCH_LAST = {}                 # {sid: monotonic-ish last touch time}
_SESSION_TOUCH_LOCK = threading.Lock()


def _touch_session_throttled(sid):
    """Advance a cache-hit session's DB last_seen, but at most once per hour per
    sid so we don't write on every request. Without this an active session's
    last_seen freezes at creation time and the idle sweep eventually deletes it."""
    if not pg_store.enabled():
        return
    now = time.time()
    with _SESSION_TOUCH_LOCK:
        if now - _SESSION_TOUCH_LAST.get(sid, 0) < _SESSION_TOUCH_INTERVAL:
            return
        _SESSION_TOUCH_LAST[sid] = now
    try:
        pg_store.session_touch(sid)
    except Exception:
        pass


def _resolve_session(sid):
    """Resolve a cookie session id to its Account (multi-user mode), or None."""
    if not sid:
        return None
    with _REGISTRY_LOCK:
        acct = _SESSIONS.get(sid)
    if acct is not None:
        _touch_session_throttled(sid)   # keep the DB last_seen fresh on cache hits
        return acct
    account_id = pg_store.session_get(sid)
    if account_id is None:
        return None
    acct = _get_account_by_id(account_id)
    if acct is not None:
        with _REGISTRY_LOCK:
            acct = _SESSIONS.setdefault(sid, acct)
    return acct


def _new_session(acct):
    """Mint a session id bound to an account, cache and persist it."""
    sid = secrets.token_urlsafe(32)
    with _REGISTRY_LOCK:
        _SESSIONS[sid] = acct
    if pg_store.enabled():
        pg_store.session_set(sid, acct.account_id)
    return sid


def _migrate_legacy_auth():
    """One-time: fold the pre-multiuser global `eve_auth` blob into a real
    account so the existing Railway deploy keeps its linked characters and
    settings (users just re-authenticate once to get a session cookie)."""
    if pg_store.kv_get("eve_auth_migrated"):
        return
    saved = pg_store.kv_get("eve_auth", {}) or {}
    acct = _hydrate_account(None, saved)
    if acct.characters:
        acct.account_id = acct.active_char_id or next(iter(acct.characters))
        _persist_account(acct)
        # Carry the old per-character settings row over to the new account key.
        old = pg_store.user_settings_get(acct.account_id)
        if old is not None:
            pg_store.account_settings_set(acct.account_id, old, time.time())
        print(f"[auth] migrated legacy eve_auth → account {acct.account_id} "
              f"({len(acct.characters)} character(s))", file=sys.stderr)
    pg_store.kv_set("eve_auth_migrated", True)


def _migrate_counters():
    """One-time: move the delivered-runs counter from the old JSON kv blobs into
    the per-(account,character) mono_delivered_jobs table. Sources: the bare
    pre-multiuser ``ind_jobs_delivered`` blob and the v1.81.0 per-account
    ``ind_jobs_delivered:<aid>`` blobs. Each character is mapped to its account
    via the char→account index; the bare (historical) entry is preferred and the
    per-account entry only unions in already-seen job ids so nothing recounts.
    Order events are ephemeral (7-day) so they're not migrated — they simply
    re-baseline on the next character fetch, producing no spurious events."""
    if pg_store.kv_get("counters_migrated"):
        return
    merged = {}  # (account_id, character_id) -> entry

    def _add(aid, cid, entry, historical):
        key = (aid, cid)
        if key not in merged:
            merged[key] = entry
        elif historical:
            entry["seen_job_ids"] = list(
                set(entry.get("seen_job_ids", [])) | set(merged[key].get("seen_job_ids", [])))
            merged[key] = entry
        else:
            merged[key]["seen_job_ids"] = list(
                set(merged[key].get("seen_job_ids", [])) | set(entry.get("seen_job_ids", [])))

    bare = pg_store.kv_get("ind_jobs_delivered", {}) or {}
    for cid_str, entry in bare.items():
        aid = pg_store.char_account_get(int(cid_str))
        if aid is not None:
            _add(aid, int(cid_str), entry, historical=True)
    for aid in pg_store.all_account_ids():
        ns = pg_store.kv_get(f"ind_jobs_delivered:{aid}", {}) or {}
        for cid_str, entry in ns.items():
            _add(aid, int(cid_str), entry, historical=False)

    for (aid, cid), entry in merged.items():
        pg_store.delivered_jobs_set(aid, cid, entry)
    if merged:
        print(f"[counters] migrated delivered-jobs for {len(merged)} character(s)",
              file=sys.stderr)
    pg_store.kv_set("counters_migrated", True)


def _explode_settings_blob(blob):
    """Split one legacy whole-account settings blob into the three row-per-setting
    shapes: (prefs {dotted-key: value}, favorites [bp_id], profiles [dict]).

    The old blob nested per-tool sections under ``arb`` / ``ind`` (as dicts, with
    some values themselves JSON strings). We flatten those to dotted keys
    (``arb.region``, ``ind.station``, …) to match the new pref-key scheme, and
    lift ``ind.favorites`` / ``ind.profiles`` out into their own stores. The
    ``*_cleared`` guard flags and the transient ``_server_synced`` / ``_logged_in``
    markers are dropped — they only existed to patch the old whole-blob races."""
    prefs, favorites, profiles = {}, [], []
    _DROP = {"profiles_cleared", "favorites_cleared", "_server_synced",
             "_logged_in"}

    def _as_list(v):
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            try:
                p = json.loads(v)
                return p if isinstance(p, list) else []
            except (ValueError, TypeError):
                return []
        return []

    for k, v in (blob or {}).items():
        if k in _DROP:
            continue
        if k in ("arb", "ind") and isinstance(v, dict):
            for sk, sv in v.items():
                if k == "ind" and sk == "favorites":
                    favorites = [int(x) for x in _as_list(sv)]
                    continue
                if k == "ind" and sk == "profiles":
                    profiles = _as_list(sv)
                    continue
                if sk in _DROP:
                    continue
                prefs[f"{k}.{sk}"] = sv
        else:
            prefs[k] = v
    return prefs, favorites, profiles


def _migrate_settings_to_rows():
    """One-time: explode every account's legacy whole-blob settings row into the
    row-per-setting tables (prefs / favorites / profiles), so existing users keep
    their filters, columns, watchlist and build locations after the redesign.
    The old mono_account_settings row is left untouched (harmless dead data)."""
    if pg_store.kv_get("settings_rows_migrated"):
        return
    migrated = 0
    for aid in pg_store.all_account_ids():
        blob = pg_store.account_settings_get(aid)
        if not blob:
            continue
        prefs, favorites, profiles = _explode_settings_blob(blob)
        for key, value in prefs.items():
            if value is not None:
                pg_store.pref_set(aid, key, value)
        for bp in favorites:
            pg_store.favorite_add(aid, bp)
        for i, p in enumerate(profiles):
            if not isinstance(p, dict):
                continue
            pid = str(p.get("profile_id") or f"legacy-{i}")
            pg_store.profile_upsert(
                aid, pid, str(p.get("name") or ""),
                float(p.get("system_index") or 0), float(p.get("role_bonus") or 0),
                float(p.get("facility_tax") or 0), float(p.get("scc_surcharge") or 0), i)
        migrated += 1
    if migrated:
        print(f"[settings] migrated whole-blob settings → rows for {migrated} "
              f"account(s)", file=sys.stderr)
    pg_store.kv_set("settings_rows_migrated", True)


def _startup_restore():
    """On boot: legacy mode loads the single file-backed account; multi-user mode
    runs the one-time legacy→account migration (sessions load lazily per cookie)."""
    if pg_store.enabled():
        try:
            _migrate_legacy_auth()
            _migrate_counters()
            _migrate_settings_to_rows()
        except Exception as e:  # noqa: BLE001
            print(f"[auth] legacy migration skipped: {type(e).__name__}: {e}",
                  file=sys.stderr)
        try:
            _heal_split_accounts()
        except Exception as e:  # noqa: BLE001
            print(f"[auth] split-account heal failed: {type(e).__name__}: {e}",
                  file=sys.stderr)
        return
    saved = sso_core.load_tokens(CACHE_DIR)
    acct = _hydrate_account(None, saved)
    _LEGACY_ACCOUNT.characters = acct.characters
    _LEGACY_ACCOUNT.active_char_id = acct.active_char_id
    if _LEGACY_ACCOUNT.characters:
        # Register the implicit account so the 5-min background refresh loop
        # (which iterates _ACCOUNTS) keeps its ESI data — and wallet history —
        # current after a restart, not just after an in-session login.
        _LEGACY_ACCOUNT.account_id = (_LEGACY_ACCOUNT.active_char_id
                                      or next(iter(_LEGACY_ACCOUNT.characters)))
        with _REGISTRY_LOCK:
            _ACCOUNTS[_LEGACY_ACCOUNT.account_id] = _LEGACY_ACCOUNT
    if saved.get("version") != 2 and _LEGACY_ACCOUNT.characters:
        _persist_account(_LEGACY_ACCOUNT)  # upgrade v1 file to v2


def _sweep_expired():
    """Drop abandoned PKCE handshakes and idle sessions. Cheap; run on login and
    on a background timer so it happens even when nobody logs in for a while."""
    now = time.time()
    with _PKCE_LOCK:
        for st in [s for s, h in _PKCE.items() if now - h.get("ts", 0) > _PKCE_TTL]:
            _PKCE.pop(st, None)
    if pg_store.enabled():
        try:
            pg_store.sessions_sweep(_SESSION_TTL)
        except Exception:  # noqa: BLE001
            pass
        try:
            _heal_split_accounts()
        except Exception as e:  # noqa: BLE001
            print(f"[auth] split-account heal failed: {type(e).__name__}: {e}",
                  file=sys.stderr)


def _sweep_loop(interval=3600):
    while True:
        time.sleep(interval)
        try:
            _sweep_expired()
        except Exception:  # noqa: BLE001
            pass


def _bg_refresh_interval():
    """Background-refresh cadence in seconds. Defaults to 300 (5 min) but can be
    overridden with the BG_REFRESH_INTERVAL_SECS env var. A bad or too-small value
    (ESI would just serve cache below ~a minute, and a tight loop hammers the API)
    falls back to the default; values are floored at 60s."""
    raw = (os.environ.get("BG_REFRESH_INTERVAL_SECS") or "").strip()
    if not raw:
        return 300
    try:
        return max(60, int(raw))
    except ValueError:
        return 300


_BG_REFRESH_INTERVAL = _bg_refresh_interval()  # seconds (default 300 = 5 min)
# Epoch of the next scheduled background refresh, so do_char_data can report an
# authoritative "next sync in …" that reflects the real server schedule rather
# than a value each browser invents on load. 0 until the loop establishes it.
_BG_NEXT_SYNC_TS = 0.0
# Set to wake the background loop early when a manual force-sync reschedules the
# next sweep — the loop is otherwise asleep until its old deadline and would both
# ignore the new schedule and run a now-redundant sweep at the stale time.
_BG_WAKE = threading.Event()


def _reschedule_bg_sync():
    """A manual force-sync just re-fetched every character, so the next background
    sweep can wait a full interval — and, crucially, the shared countdown every
    client shows should reset to that full interval. Push the schedule out, wake
    the loop so it honours the new deadline instead of sweeping at the old one, and
    announce the change so all open streams re-publish the reset countdown in
    lockstep (the UI only ever displays the schedule the server hands it)."""
    global _BG_NEXT_SYNC_TS
    _BG_NEXT_SYNC_TS = time.time() + _BG_REFRESH_INTERVAL
    _BG_WAKE.set()
    _CHAR_PUBSUB.announce_sweep()


def _snapshot_accounts():
    """A stable list of the currently-registered accounts, taken under the
    registry lock so a concurrent login/logout can't mutate _ACCOUNTS mid-copy."""
    with _REGISTRY_LOCK:
        return list(_ACCOUNTS.values())


def _bg_char_refresh_loop():
    """Background loop: periodically refresh all active accounts' ESI data
    so wallet history accumulates even when no browser is open. Runs on a fixed
    _BG_REFRESH_INTERVAL cadence (the sweep's own duration is absorbed into the
    interval) so the published next-sync time stays accurate."""
    global _BG_NEXT_SYNC_TS
    time.sleep(30)
    while True:
        _BG_NEXT_SYNC_TS = time.time() + _BG_REFRESH_INTERVAL
        _BG_WAKE.clear()
        try:
            # Snapshot under the registry lock: a concurrent login/logout mutates
            # _ACCOUNTS, and iterating it bare can raise "dict changed size during
            # iteration" — swallowed below, but it would skip the whole refresh
            # cycle for every account that tick (a wallet-history gap).
            accounts = _snapshot_accounts()
            for acct in accounts:
                with acct.lock:
                    char_ids = list(acct.characters.keys())
                if not char_ids:
                    continue
                for cid in char_ids:
                    try:
                        _fetch_one_char_data(acct, cid)
                    except Exception:
                        pass
        except Exception:
            pass
        # Tell every open stream the sweep is done so they re-publish the shared
        # countdown in lockstep (data-change nudges already fired per account).
        _CHAR_PUBSUB.announce_sweep()
        # Sleep until the scheduled deadline, but wake early if a manual force-sync
        # pushed it out (_reschedule_bg_sync). On such a wake we must NOT sweep —
        # the manual sync already fetched everything — so we loop back and wait for
        # the *new* deadline. Re-read _BG_NEXT_SYNC_TS each pass so a reschedule
        # mid-sleep is honoured rather than firing a redundant sweep at the old time.
        while True:
            remaining = _BG_NEXT_SYNC_TS - time.time()
            if remaining <= 0:
                break
            if _BG_WAKE.wait(remaining):
                _BG_WAKE.clear()   # rescheduled → re-wait against the new deadline
                continue
            break


def _warn_if_multi_replica():
    """This monolith caches sessions/accounts in-process and serializes token
    refresh per-process, so it must run as a single replica. Warn loudly if the
    host env suggests otherwise (the in-memory caches + per-account lock are only
    correct within one process — see the single-replica invariant)."""
    for var in ("RAILWAY_REPLICA_COUNT", "NUM_REPLICAS", "WEB_CONCURRENCY"):
        val = os.environ.get(var)
        if val and val.isdigit() and int(val) > 1:
            print(f"[WARN] {var}={val}: this app must run as a SINGLE replica — it "
                  "caches sessions/accounts in-process and serialises per-account "
                  "token refresh per-process. Multiple replicas can race.",
                  file=sys.stderr)


def _access_token(acct, cid=None):
    """A valid bearer token for one of the account's characters (defaults to the
    active one). Refreshes transparently when expired."""
    with acct.lock:
        if cid is None:
            cid = acct.active_char_id
        char = acct.characters.get(cid)
        if not char or not char.get("refresh_token"):
            raise LPError("Not logged in to EVE.")
        if char.get("access_token") and not sso_core.access_token_expired(char.get("expires_at")):
            return char["access_token"]
        client_id = _eve_client_id()
        if not client_id:
            raise LPError("EVE login is not configured (set EVE_CLIENT_ID).")
        tok = sso_core.refresh_access_token(client_id, char["refresh_token"], SESSION)
        claims = sso_core.decode_jwt_payload(tok["access_token"])
        char.update({
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token", char["refresh_token"]),
            "expires_at": time.time() + int(tok.get("expires_in", 1200)),
            "name": claims.get("name") or char["name"],
            "scopes": claims.get("scopes") or char["scopes"],
        })
        _persist_account(acct)
        return char["access_token"]


def _refresh_skill_profile(acct, cid):
    """Pull the character's skills and cache {skill_id: level} for Industry."""
    try:
        skills = sso_core.fetch_skills(_access_token(acct, cid), cid, SESSION)
        profile = sso_core.skill_profile_from_skills(skills)
    except (LPError, requests.RequestException):
        profile = {}
    with acct.lock:
        acct.skill_profiles.setdefault(cid, {})
        if profile:
            acct.skill_profiles[cid] = profile


def _refresh_char_blueprints(acct, cid):
    """Pull the character's owned blueprints and cache each type's best ME/TE.
    Supplements from active industry jobs (a running manufacturing job proves
    ownership even if the blueprints endpoint hasn't caught up)."""
    try:
        token = _access_token(acct, cid)
        bps = sso_core.fetch_character_blueprints(token, cid, SESSION)
        bp_map = sso_core.owned_blueprint_lookup(bps)
        _record_bp_levels(acct, cid, bps)
        try:
            with acct.lock:
                prev_map = dict(acct.bp_me_tes.get(cid, {}))
            jobs = sso_core.fetch_industry_jobs(token, cid, SESSION)
            for j in jobs:
                if j.get("activity_id") != 1 or j.get("status") != "active":
                    continue
                bp_tid = j.get("blueprint_type_id")
                # A blueprint tied up in a running manufacturing job is omitted
                # from /blueprints/ until the job delivers. Prove ownership from
                # the job, but preserve the last-known researched ME/TE (and BPO/
                # BPC + runs) rather than resetting it to 0/0 — otherwise a
                # researched blueprint reads as unresearched while it's building.
                if bp_tid and bp_tid not in bp_map:
                    bp_map[bp_tid] = prev_map.get(bp_tid, (0, 0, True, -1))
        except (LPError, requests.RequestException):
            pass
    except (LPError, requests.RequestException):
        bp_map = None
    with acct.lock:
        acct.bp_me_tes.setdefault(cid, {})
        if bp_map is not None:
            acct.bp_me_tes[cid] = bp_map


_BP_REFRESH_MIN_INTERVAL = 15  # seconds — dedupe the industry tab's preview burst


def _refresh_all_blueprints(acct, force=False):
    """Refresh owned-blueprint ownership for EVERY linked character, in parallel,
    so a blueprint transferred between alts is reflected on the next scan without
    a re-login. Throttled (unless forced) so the industry tab's rapid preview
    scans don't each re-hit ESI. Freshness is ultimately bounded by ESI's own
    ~1h cache on /characters/{id}/blueprints/."""
    with acct.lock:
        if not force and (time.time() - acct.bp_refreshed_at) < _BP_REFRESH_MIN_INTERVAL:
            return
        acct.bp_refreshed_at = time.time()
        char_ids = list(acct.characters.keys())
    if not char_ids:
        return
    if len(char_ids) == 1:
        _refresh_char_blueprints(acct, char_ids[0])
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(char_ids), 8)) as pool:
            list(pool.map(lambda c: _refresh_char_blueprints(acct, c), char_ids))


def do_auth_login(q, *, browser_nonce, session_id=None):
    """Begin the PKCE handshake — returns the authorize URL to send the browser to."""
    client_id = _eve_client_id()
    if not client_id:
        raise LPError("EVE login is not configured — set the EVE_CLIENT_ID environment variable on the server.")
    _sweep_expired()
    verifier, challenge = sso_core.make_pkce()
    state = secrets.token_urlsafe(16)
    redirect_uri = _callback_url()
    acct = current_account()
    with _PKCE_LOCK:
        _PKCE[state] = {"verifier": verifier, "redirect_uri": redirect_uri,
                        "ts": time.time(), "browser_nonce": browser_nonce,
                        "session_id": session_id,
                        "account_id": acct.account_id if acct is not None else None,
                        "intent": "link" if acct is not None else "login"}
    url = sso_core.build_authorize_url(client_id, redirect_uri, sso_core.SCOPES, state, challenge)
    return {"url": url}


def do_auth_status(q):
    acct = current_account()
    if acct is None:
        # acct is None only in multi-user mode with no valid session — the
        # visitor must log in before the app is usable at all. (Legacy mode
        # always resolves to _LEGACY_ACCOUNT, so needs_login stays False there
        # and the app works without any EVE login.)
        return {"logged_in": False, "needs_login": True, "characters": [],
                "active_char_id": None, "character_id": None, "name": None,
                "scopes": []}
    with acct.lock:
        chars = [{"character_id": c["character_id"], "name": c["name"]}
                 for c in acct.characters.values()]
        active = acct.characters.get(acct.active_char_id)
        return {
            "logged_in": bool(acct.characters),
            "needs_login": False,
            "characters": chars,
            "active_char_id": acct.active_char_id,
            "character_id": acct.active_char_id,
            "name": active["name"] if active else None,
            "scopes": active["scopes"] if active else [],
        }


def do_auth_switch(q):
    """Switch the active character. It drives the LP budget, the Industry
    skills/BP calculations and the header wallet, so refresh that character's
    skill profile and blueprints while we're here."""
    acct = require_account()
    cid = None
    with acct.lock:
        if "active_char_id" in q:
            want = int(q["active_char_id"][0])
            if want in acct.characters:
                acct.active_char_id = want
                cid = want
        _persist_account(acct)
    if cid is not None:
        _refresh_skill_profile(acct, cid)
        _refresh_char_blueprints(acct, cid)
    return do_auth_status({})


def _forget_account(acct):
    """Drop an account and all its sessions from the caches + store."""
    _CHAR_PUBSUB.forget(id(acct))
    _forget_tracker_digests(acct)
    with _REGISTRY_LOCK:
        _ACCOUNTS.pop(acct.account_id, None)
        for sid in [s for s, a in _SESSIONS.items() if a is acct]:
            _SESSIONS.pop(sid, None)
            if pg_store.enabled():
                pg_store.session_delete(sid)
    if pg_store.enabled() and acct.account_id is not None:
        for cid in list(acct.characters):
            pg_store.char_account_delete(cid)
        pg_store.account_delete(acct.account_id)


# ── Merging split accounts ────────────────────────────────────────────────────
# A character belongs to exactly one account. If it ever ends up in two (e.g. a
# lost cookie → logging in as a character the index no longer knows → a fresh
# account → linking a character that already has one), every account-scoped
# module silently shows the *other* account's (empty) data. Linking such a
# character, and a periodic heal pass, merge the two accounts back into one.

# Per-account blobs that are a snapshot, not a history: never union them — the
# survivor's copy (if any) is kept as-is.
_KV_MERGE_KEEP = {"ind_last_scan", "lp_last_scan"}
# Fields that identify an entry in a list-shaped blob (tracked builds, fills,
# fees, issues …), tried in order; a list whose entries share none of them is
# not unioned.
_MERGE_ID_FIELDS = ("id", "transaction_id", "event_id", "job_id", "key")


def _merge_blob(keep, other):
    """Union two account blobs, ``keep`` winning every conflict. Dicts merge key by
    key (recursively); lists of identifiable entries are unioned by id; anything
    else is ``keep`` — unless ``keep`` is an empty list, which takes ``other``."""
    if isinstance(keep, dict) and isinstance(other, dict):
        out = dict(keep)
        for k, v in other.items():
            out[k] = _merge_blob(out[k], v) if k in out else v
        return out
    if isinstance(keep, list) and isinstance(other, list):
        if not keep:
            return other
        both = keep + other
        idf = next((f for f in _MERGE_ID_FIELDS
                    if all(isinstance(e, dict) and f in e for e in both)), None)
        if idf is None:
            return keep
        try:
            seen = {e[idf] for e in keep}
            return keep + [e for e in other if e[idf] not in seen]
        except TypeError:   # unhashable ids — don't guess
            return keep
    return keep


def _account_weight(account_id):
    """How much history an account holds — (tracked builds, stored blobs) — so a
    merge keeps the established account's id rather than a day-old stray's."""
    builds = pg_store.kv_get(f"ind_tracked_builds:{account_id}") or []
    return (len(builds) if isinstance(builds, list) else 0,
            len(pg_store.kv_keys_with_suffix(f":{account_id}")))


def _pick_survivor(a, b):
    """The account of the two to keep (ties go to ``a``)."""
    if not pg_store.enabled():
        return a, b
    return (b, a) if _account_weight(b.account_id) > _account_weight(a.account_id) else (a, b)


def _merge_accounts(survivor, loser):
    """Fold ``loser`` into ``survivor``: its characters, every account-scoped blob
    and row, and its browser sessions (which then resolve to the survivor). The
    loser's account row goes; its kv blobs are left in place as a backup."""
    if survivor is loser or survivor.account_id == loser.account_id:
        return survivor
    sid_, lid = survivor.account_id, loser.account_id
    first, second = sorted((survivor, loser), key=lambda a: a.account_id or 0)
    with first.lock, second.lock:
        for cid, c in loser.characters.items():
            survivor.characters.setdefault(cid, c)   # survivor's token wins
        for cid, p in loser.skill_profiles.items():
            survivor.skill_profiles.setdefault(cid, p)
        for cid, p in loser.bp_me_tes.items():
            survivor.bp_me_tes.setdefault(cid, p)
        if survivor.active_char_id not in survivor.characters:
            survivor.active_char_id = next(iter(survivor.characters), None)
        loser.characters.clear()
    if pg_store.enabled() and lid is not None:
        for key in pg_store.kv_keys_with_suffix(f":{lid}"):
            name = key[: -len(f":{lid}")]
            theirs = pg_store.kv_get(key)
            mine = pg_store.kv_get(f"{name}:{sid_}")
            if mine is None:
                merged = theirs
            elif name in _KV_MERGE_KEEP:
                continue
            else:
                merged = _merge_blob(mine, theirs)
            if merged is not None and merged != mine:
                pg_store.kv_set(f"{name}:{sid_}", merged)
        pg_store.account_rows_merge(sid_, lid)
        pg_store.account_delete(lid)
    _persist_account(survivor)      # rewrites the char index for every character
    with _REGISTRY_LOCK:
        if _ACCOUNTS.get(lid) is loser:
            _ACCOUNTS.pop(lid, None)
        _ACCOUNTS[sid_] = survivor
        for s, a in list(_SESSIONS.items()):
            if a is loser:
                _SESSIONS[s] = survivor
    with _IND_FILL_LOCK:
        _IND_FILL_JOBS.pop(lid, None)
    _CHAR_PUBSUB.forget(id(loser))
    _forget_tracker_digests(loser)
    _CHAR_PUBSUB.bump(id(survivor))
    _CHAR_PUBSUB.bump_tracker(id(survivor))
    print(f"[auth] merged account {lid} into {sid_} "
          f"({len(survivor.characters)} character(s))", file=sys.stderr)
    return survivor


def _heal_split_accounts():
    """Merge any accounts that share a character. Idempotent and cheap (one read
    of the accounts table); run at boot and on the hourly sweep, so a split heals
    itself — including one an overlapping old deploy re-persists after a merge."""
    if not pg_store.enabled():
        return 0
    owners = {}   # character_id -> [account_id]
    for aid, data in pg_store.accounts_all():
        for c in (data or {}).get("characters", []) or []:
            cid = c.get("character_id")
            if cid is not None:
                owners.setdefault(cid, []).append(aid)
    merged = 0
    for cid, aids in owners.items():
        if len(aids) < 2:
            continue
        accts = []
        for aid in aids:
            a = _get_account_by_id(aid)
            if a is not None and a.characters and all(a is not x for x in accts):
                accts.append(a)
        if len(accts) < 2:
            continue
        # The account the index already maps this character to is the default
        # keeper on a tie.
        indexed = pg_store.char_account_get(cid)
        accts.sort(key=lambda a: a.account_id != indexed)
        survivor = accts[0]
        for other in accts[1:]:
            survivor, loser = _pick_survivor(survivor, other)
            survivor = _merge_accounts(survivor, loser)
            merged += 1
    return merged


def do_auth_logout(q):
    acct = current_account()
    if acct is None:
        return {"ok": True, "logged_out": True}
    char_id = q.get("char_id", [None])[0]
    with acct.lock:
        if char_id:
            cid = int(char_id)
            if cid not in acct.characters:
                raise LPError("Character does not belong to this account.")
            acct.characters.pop(cid, None)
            acct.skill_profiles.pop(cid, None)
            acct.bp_me_tes.pop(cid, None)
            if pg_store.enabled():
                pg_store.char_account_delete(cid)
            if acct.active_char_id == cid:
                acct.active_char_id = next(iter(acct.characters), None)
            remaining = bool(acct.characters)
        else:
            acct.characters.clear()
            acct.skill_profiles.clear()
            acct.bp_me_tes.clear()
            acct.active_char_id = None
            remaining = False
    if remaining:
        _persist_account(acct)
    else:
        _forget_account(acct)
    # Removing one character keeps the browser logged in as the account's others;
    # only a full logout ends the session (expiring the cookie on a single-char
    # removal used to log the browser out, and the next login forked the account).
    return {"ok": True, "logged_out": not remaining}


_JOBS_TRACK_LOCK = threading.Lock()


# Guards the file-mode order-events store's read-modify-write. do_char_data fans
# per-character fetches out across a thread pool, so two threads can otherwise
# load the whole JSON, each write back only its own char's keys, and the later
# write clobbers the other's _prev_<cid> snapshot — silently dropping sale/fill
# events. Postgres mode is already atomic via pg_store.with_order_state.
_ORDER_EVENTS_LOCK = threading.Lock()

ORDER_EVENT_EXPIRY = 7 * 24 * 3600  # auto-expire after 1 week


def _delivered_jobs_apply(entry, jobs, names):
    """Pure delivered-runs accumulator. Given a character's prior entry (or None
    for first sight), fold in newly-delivered jobs. Returns
    ``(new_entry_or_None, result)`` — new_entry is None when nothing changed."""
    first_seen = entry is None
    if entry is None:
        entry = {"seen_job_ids": [], "total_runs": 0, "total_jobs": 0,
                 "since": time.time(), "by_product": {}}
    seen = set(entry["seen_job_ids"])
    changed = first_seen
    for j in jobs:
        if j.get("status") != "delivered":
            continue
        jid = j.get("job_id")
        if jid is None or jid in seen:
            continue
        seen.add(jid)
        changed = True
        if first_seen:
            continue
        runs = j.get("runs") or 0
        entry["total_runs"] += runs
        entry["total_jobs"] += 1
        pid = str(j.get("product_type_id"))
        prod = entry["by_product"].setdefault(
            pid, {"name": names.get(j.get("product_type_id"), "?"), "runs": 0, "jobs": 0})
        prod["runs"] += runs
        prod["jobs"] += 1
    entry["seen_job_ids"] = list(seen)
    result = {"total_runs": entry["total_runs"], "total_jobs": entry["total_jobs"],
              "since": entry["since"], "by_product": entry["by_product"]}
    return (entry if changed else None), result


def _track_delivered_jobs(acct, cid, jobs, names):
    """Cumulative counter of runs/jobs the character has *delivered*, persisted
    across restarts. Only counts jobs newly seen as "delivered" — the first time
    a character is observed, its already-delivered jobs (ESI's 90-day completed
    window) are recorded as a baseline but not counted, so the counter only grows
    from the moment this feature started watching, as advertised to the user."""
    if pg_store.enabled():
        return pg_store.with_delivered_jobs(
            acct.account_id, cid,
            lambda entry: _delivered_jobs_apply(entry, jobs, names))
    with _JOBS_TRACK_LOCK:
        store = _acct_kv_load(acct, "ind_jobs_delivered", JOBS_TRACK_PATH, {})
        new_entry, result = _delivered_jobs_apply(store.get(str(cid)), jobs, names)
        if new_entry is not None:
            store[str(cid)] = new_entry
            _acct_kv_save(acct, "ind_jobs_delivered", JOBS_TRACK_PATH, store)
        return result


_WALLET_RECORD_LOCK = threading.Lock()
_WALLET_LAST_RECORDED = {}
_WALLET_PRUNE_LAST = 0.0


def _record_wallet_snapshot(acct, cid, balance):
    """Record a wallet balance data point for the given character."""
    if balance is None:
        return
    now = time.time()
    if now - _WALLET_LAST_RECORDED.get(cid, 0) < 60:
        return
    _WALLET_LAST_RECORDED[cid] = now
    if pg_store.enabled():
        pg_store.wallet_history_append(acct.account_id, cid, now, balance)
    else:
        with _WALLET_RECORD_LOCK:
            store = load_json(WALLET_HISTORY_PATH, {})
            series = store.setdefault(str(cid), [])
            series.append([now, balance])
            save_json(WALLET_HISTORY_PATH, store)
    _maybe_prune_wallet_history(acct)


def _compact_series(series, now):
    """Compact a list of [ts, balance] points:
    - Last 7 days: keep full resolution
    - 7–90 days old: one point per hour (average)
    - 90–365 days old: one point per day (average)
    - Older than 365 days: discard
    Returns (new_series, changed)."""
    cutoff_7d = now - 7 * 86400
    cutoff_90d = now - 90 * 86400
    cutoff_365d = now - 365 * 86400

    recent = []
    hourly_buckets = {}
    daily_buckets = {}

    for pt in series:
        ts = pt[0]
        if ts < cutoff_365d:
            continue
        elif ts < cutoff_90d:
            day_key = int(ts // 86400)
            daily_buckets.setdefault(day_key, []).append(pt)
        elif ts < cutoff_7d:
            hour_key = int(ts // 3600)
            hourly_buckets.setdefault(hour_key, []).append(pt)
        else:
            recent.append(pt)

    compacted = []
    for day_key in sorted(daily_buckets):
        pts = daily_buckets[day_key]
        avg_ts = sum(p[0] for p in pts) / len(pts)
        avg_bal = sum(p[1] for p in pts) / len(pts)
        compacted.append([avg_ts, avg_bal])
    for hour_key in sorted(hourly_buckets):
        pts = hourly_buckets[hour_key]
        avg_ts = sum(p[0] for p in pts) / len(pts)
        avg_bal = sum(p[1] for p in pts) / len(pts)
        compacted.append([avg_ts, avg_bal])
    compacted.extend(recent)

    changed = len(compacted) != len(series)
    return compacted, changed


def _maybe_prune_wallet_history(acct):
    """Compact old data at most once per hour."""
    global _WALLET_PRUNE_LAST
    now = time.time()
    if now - _WALLET_PRUNE_LAST < 3600:
        return
    _WALLET_PRUNE_LAST = now
    if pg_store.enabled():
        pg_store.wallet_history_compact(acct.account_id, now)
    else:
        with _WALLET_RECORD_LOCK:
            store = load_json(WALLET_HISTORY_PATH, {})
            any_changed = False
            for cid_str in list(store.keys()):
                series = store[cid_str]
                if not series:
                    continue
                new_series, changed = _compact_series(series, now)
                if changed:
                    store[cid_str] = new_series
                    any_changed = True
            if any_changed:
                save_json(WALLET_HISTORY_PATH, store)


def _order_expiry_ts(prev):
    """Unix timestamp at which a market order reaches the end of its listing
    duration (``issued`` + ``duration`` days). Returns None if we can't tell."""
    issued, duration = prev.get("issued"), prev.get("duration")
    if not issued or duration is None:
        return None
    try:
        s = issued.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        return dt.timestamp() + float(duration) * 86400
    except (ValueError, TypeError):
        return None


# An order that vanishes within this margin of its computed expiry time is
# treated as having expired rather than sold — covers clock skew and the gap
# between a sync and the exact expiry instant.
_EXPIRY_MARGIN = 6 * 3600


def _compute_order_deltas(prev_orders, last_sales, current_orders, names, char_name):
    """Pure diff of current vs previously-seen orders. Returns
    ``(new_events, new_prev, new_sales)`` — new_events are freshly-detected
    sale/fill/expiry events; new_prev/new_sales are the snapshots to persist."""
    now = time.time()
    last_sales = dict(last_sales)
    current_by_id = {str(o["order_id"]): o for o in current_orders if o.get("order_id")}

    new_events = []
    for oid_str, prev in prev_orders.items():
        cur = current_by_id.get(oid_str)
        prev_remain = prev.get("volume_remain", 0)
        # An order that disappeared with volume left may have expired (reached
        # its listing duration) rather than been fully bought out. Only sell
        # orders "expire" in a way worth flagging; a vanished order past its
        # computed end-of-life is counted as expired, not sold.
        expired = False
        if cur is None and prev_remain > 0:
            exp_ts = _order_expiry_ts(prev)
            if exp_ts is not None and now >= exp_ts - _EXPIRY_MARGIN:
                expired = True
        sold = prev_remain if cur is None else prev_remain - cur.get("volume_remain", 0)
        if sold > 0:
            # ``partial`` — the order is STILL OPEN with less volume than before.
            # Only a buyer can shrink an open order (you can't partially cancel,
            # and a contract/relist moves the whole order), so a partial drop is a
            # *provable* sale. A full disappearance (``cur is None``) is ambiguous
            # — buyout, cancel, or contract-away all look identical from /orders —
            # so it is NOT provable and must not be booked as an observed sale
            # (that fabricated the "cancelled shows as sold, settles forever" bug).
            # The wallet transaction is then the sole authority that it truly sold.
            new_events.append({
                "id": f"{oid_str}_{int(now)}",
                "ts": now,
                "order_id": int(oid_str),
                "type_id": prev.get("type_id"),
                "type_name": prev.get("type_name") or names.get(prev.get("type_id"), "?"),
                "sold": sold,
                "price": prev.get("price", 0),
                "is_buy_order": prev.get("is_buy_order", False),
                "filled": cur is None and not expired,
                "partial": cur is not None,
                "expired": expired,
                "character_name": char_name,
                "dismissed": False,
            })
            if cur is not None:
                last_sales[oid_str] = {"ts": now, "sold": sold}

    last_sales = {k: v for k, v in last_sales.items() if k in current_by_id}
    new_prev = {
        str(o["order_id"]): {
            "volume_remain": o.get("volume_remain"),
            "type_id": o.get("type_id"),
            "type_name": o.get("type_name"),
            "price": o.get("price"),
            "is_buy_order": o.get("is_buy_order"),
            "issued": o.get("issued"),
            "duration": o.get("duration"),
        }
        for o in current_orders if o.get("order_id")
    }
    return new_events, new_prev, last_sales


def _track_order_changes(acct, cid, current_orders, names):
    """Compare current market orders with previously seen ones, recording sale/
    fill events. Returns ``(events, last_sales)``; callers use last_sales for the
    per-order "last sale" annotation (the events are read back via
    _get_order_events)."""
    char_name = acct.characters.get(cid, {}).get("name", "")
    if pg_store.enabled():
        def mutate(prev, sales):
            events, new_prev, new_sales = _compute_order_deltas(
                prev, sales, current_orders, names, char_name)
            return events, new_prev, new_sales, (events, new_sales)
        return pg_store.with_order_state(acct.account_id, cid, mutate)

    with _ORDER_EVENTS_LOCK:
        store = _acct_kv_load(acct, "order_events", ORDER_EVENTS_PATH, {})
        char_key, prev_key, sales_key = str(cid), f"_prev_{cid}", f"_sales_{cid}"
        now = time.time()
        events = [e for e in store.get(char_key, [])
                  if now - e["ts"] < ORDER_EVENT_EXPIRY and not e.get("dismissed")]
        new_events, new_prev, new_sales = _compute_order_deltas(
            store.get(prev_key, {}), store.get(sales_key, {}), current_orders, names, char_name)
        events.extend(new_events)
        store[prev_key] = new_prev
        store[char_key] = events
        store[sales_key] = new_sales
        _acct_kv_save(acct, "order_events", ORDER_EVENTS_PATH, store)
    return events, new_sales


def _get_order_events(acct):
    """Return all non-dismissed, non-expired events across the account's chars,
    each reconciled against the wallet sell ledger. An ambiguous full-disappearance
    (``filled``) event the wallet has since backed carries ``wallet_confirmed=True``
    + ``confirmed_price`` — see :func:`ind_track.confirm_filled_events`. This is the
    ONE place the two subsystems meet, so the notification panel and the Industry
    summary's "pending sale?" hint agree on what actually sold."""
    now = time.time()
    if pg_store.enabled():
        events = pg_store.order_events_active(acct.account_id, now - ORDER_EVENT_EXPIRY)
    else:
        store = _acct_kv_load(acct, "order_events", ORDER_EVENTS_PATH, {})
        events = []
        for key, val in store.items():
            if key.startswith("_prev_") or key.startswith("_sales_"):
                continue
            if isinstance(val, list):
                events.extend(
                    e for e in val
                    if not e.get("dismissed") and now - e["ts"] < ORDER_EVENT_EXPIRY
                )
    # Fold in the wallet: a vanished order the sell ledger now backs is confirmed
    # sold, not "confirm in wallet" limbo. confirm_filled_events sorts oldest-first
    # for its greedy 1:1 fill matching; restore newest-first for display.
    events = ind_track.confirm_filled_events(events, _load_sell_ledger(acct))
    events.sort(key=lambda e: e["ts"], reverse=True)
    return events


def _dismiss_order_event(acct, event_id):
    """Mark a single event as dismissed, or dismiss all if event_id is 'all'."""
    if pg_store.enabled():
        pg_store.order_events_dismiss(acct.account_id, event_id)
        return
    with _ORDER_EVENTS_LOCK:
        store = _acct_kv_load(acct, "order_events", ORDER_EVENTS_PATH, {})
        for key, val in store.items():
            if key.startswith("_prev_") or key.startswith("_sales_"):
                continue
            if isinstance(val, list):
                for e in val:
                    if event_id == "all" or e.get("id") == event_id:
                        e["dismissed"] = True
        _acct_kv_save(acct, "order_events", ORDER_EVENTS_PATH, store)


# ── Tracked builds ───────────────────────────────────────────────────────────
# A "tracked build" freezes the Industry detail panel's stats at the moment the
# user kicks off a manufacturing job in-game, so the exact economics they
# committed to stay visible days later even as market prices drift. Stored
# per-account as a list of {id, created_at, runs, snapshot:{…the /api/ind/detail
# blob…}, status}. Status is derived from the character's live ESI jobs, never
# stored authoritatively: a build with no matching active job is "awaiting"
# (a warning), one matched to an active manufacturing job of the same blueprint
# and run count is "building", and once that linked job has left ESI's active
# list the build is "done". Linking is done client-side against AUTH.data.jobs
# (the same source as the timers) so the server just persists the frozen blobs.
_MAX_TRACKED_BUILDS = 200


def _load_tracked_builds(acct):
    store = _acct_kv_load(acct, "ind_tracked_builds", IND_BUILDS_PATH, None)
    if not isinstance(store, list):
        return []
    return store


def _save_tracked_builds(acct, builds):
    _acct_kv_save(acct, "ind_tracked_builds", IND_BUILDS_PATH, builds)
    _notify_tracker(acct, "ind_tracked_builds", builds)


def do_ind_builds_list(q):
    acct = current_account()
    if not acct:
        return {"builds": []}
    return {"builds": _load_tracked_builds(acct)}


def do_ind_builds_save(q):
    """Freeze a build snapshot. The client sends the full detail blob it is
    already showing (so the stored numbers exactly match what the user saw) plus
    the run count; the server stamps an id + created_at and prepends it."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    raw = q.get("snapshot", [None])[0]
    if not raw:
        return {"error": "missing snapshot"}
    try:
        snapshot = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return {"error": "bad snapshot"}
    if not isinstance(snapshot, dict):
        return {"error": "bad snapshot"}
    try:
        runs = max(1, int(q.get("runs", ["1"])[0]))
    except (TypeError, ValueError):
        runs = 1
    now = time.time()
    # secrets.token_hex keeps the fallback id unique even for two builds of the
    # same blueprint tracked within the same millisecond (the ms+blueprint form
    # alone collided, silently overwriting the first via the dedup below).
    build = {
        "id": (q.get("id", [""])[0]
               or f"{int(now * 1000)}-{snapshot.get('blueprint_id', 0)}-{secrets.token_hex(3)}"),
        "created_at": now,
        "runs": runs,
        "blueprint_id": snapshot.get("blueprint_id"),
        "product_type_id": (snapshot.get("product") or {}).get("type_id"),
        "product_name": (snapshot.get("product") or {}).get("name", "?"),
        "snapshot": snapshot,
    }
    builds = _load_tracked_builds(acct)
    builds = [b for b in builds if b.get("id") != build["id"]]
    builds.insert(0, build)
    del builds[_MAX_TRACKED_BUILDS:]
    _save_tracked_builds(acct, builds)
    return {"ok": True, "build": build}


def do_ind_builds_delete(q):
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    build_id = q.get("id", [""])[0]
    if not build_id:
        return {"error": "missing id"}
    builds = _load_tracked_builds(acct)
    kept = [b for b in builds if b.get("id") != build_id]
    if len(kept) != len(builds):
        _save_tracked_builds(acct, kept)
    return {"ok": True}


def do_ind_builds_edit(q):
    """Correct a tracked build's run count when reality didn't match the frozen
    plan (a job you actually ran for a different number of runs, or a mistaken
    entry). ``runs`` is the only editable field — it drives produced units, so
    the batch cost and the produced/sold/held split all re-derive from it on the
    next reconcile; sold units (wallet fills) are untouched. Refused on a *dead*
    build (archived/stopped): those are frozen done deals — resume tracking first
    if you really need to change one. Editing an abandoned build recomputes its
    write-off remainder on the next abandon toggle, so we clear the stale flag."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    build_id = q.get("id", [""])[0]
    if not build_id:
        return {"error": "missing id"}
    try:
        runs = max(1, int(q.get("runs", [""])[0]))
    except (TypeError, ValueError):
        return {"error": "bad runs"}
    with _TRACKED_BUILDS_LOCK:
        builds = _load_tracked_builds(acct)
        b = next((x for x in builds if x.get("id") == build_id), None)
        if not b:
            return {"error": "unknown build"}
        if _is_dead(b):
            return {"error": "Can't edit a closed build — resume tracking it first."}
        b["runs"] = runs
        # A stale write-off count would no longer match the new produced total;
        # drop the abandon so the user re-confirms it against the corrected batch.
        b.pop("abandoned", None)
        b.pop("writeoff_units", None)
        _save_tracked_builds(acct, builds)
    return {"ok": True, "build": b}


def do_ind_builds_archive(q):
    """Toggle a build's archived flag. Archiving files a *fully-sold* build away:
    it vanishes from the board's lanes, its realized profit is **frozen** at that
    instant, and reconcile only keeps its frozen claim on the fills it already
    booked (so a later sale of the same item can't disturb it, its old lot can't
    soak up that sale, and its booked sales can't land on a live build). Because it's
    a done deal, archiving is refused unless the build holds no unsold stock — a
    build you're done with but haven't sold out is a "stop tracking" case, not an
    archive. Pass archived=0 to unarchive (drops the frozen snapshot; reconcile
    picks it back up live)."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    build_id = q.get("id", [""])[0]
    if not build_id:
        return {"error": "missing id"}
    raw = q.get("archived", ["1"])[0]
    archived = str(raw).lower() not in ("0", "false", "")
    with _TRACKED_BUILDS_LOCK, _SELL_LEDGER_LOCK:
        builds = _load_tracked_builds(acct)
        b = next((x for x in builds if x.get("id") == build_id), None)
        if not b:
            return {"error": "unknown build"}
        if archived:
            # Only a fully-sold build can be archived. Reconcile the LIVE set
            # (this build still counts as live here) to read its current held
            # count; anything unsold means it isn't a closed position yet.
            ledger = _load_sell_ledger(acct)
            by_build, _ = _reconcile_products(builds, ledger,
                                              _load_listed_units(acct),
                                              _load_observed_ledger(acct),
                                              _fees_by_product(acct)[0])
            rec = by_build.get(build_id)
            held = (rec or {}).get("held", 0)
            if b.get("done_at") is None:
                return {"error": "Can't archive a build that isn't finished yet."}
            if held > 0 and not b.get("abandoned"):
                return {"error": f"{held} unsold — sell them, write them off, or "
                                 "stop tracking this build instead of archiving."}
            # Physical sell-out (held from the real-time order-diff) can lead the
            # WALLET feed by hours: the units are gone but the money hasn't landed.
            # Freezing now would lock in incomplete profit forever (the frozen
            # snapshot is never re-derived), so refuse until the wallet has
            # reported every sold unit. Abandoned builds carry a write-off, not a
            # pending sale, so they're exempt.
            sold_ct = (rec or {}).get("sold", 0)
            sold_paid = (rec or {}).get("sold_paid", sold_ct)
            if not b.get("abandoned") and sold_paid < sold_ct:
                pending = sold_ct - sold_paid
                return {"error": f"{pending} unit(s) just sold but the wallet "
                                 "feed hasn't confirmed the ISK yet — the sale is "
                                 "still settling. Try again in a few minutes."}
            b["archived"] = True
            b["frozen"] = _freeze_from_record(b, rec)  # lock realized history
        else:
            b.pop("archived", None)
            b.pop("frozen", None)
        _save_tracked_builds(acct, builds)
    # Return the build's realized view so the client can render frozen numbers.
    return {"ok": True, "build": b}


def do_ind_builds_stop(q):
    """Stop tracking a build that still holds unsold stock. Unlike *archive*
    (reserved for a fully-sold build) and *abandon* (a write-off that books the
    remainder as a realized loss), stopping is for a build you're simply done
    following: what already sold keeps its real profit (frozen, like archive),
    and the still-held units are **orphaned** — recorded on the build as
    ``stopped_held`` and flagged, NOT written off, because they may still sit on
    the market untracked. A stopped build is dead: reconcile only keeps its
    frozen claim on the sales it already booked, so a later sale of the same item
    flows to your live builds instead of landing on this one. Pass stopped=0 to resume tracking (reconcile picks its
    lots back up live). A fully-sold build has nothing to orphan — archive it."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    build_id = q.get("id", [""])[0]
    if not build_id:
        return {"error": "missing id"}
    raw = q.get("stopped", ["1"])[0]
    stop = str(raw).lower() not in ("0", "false", "")
    with _TRACKED_BUILDS_LOCK, _SELL_LEDGER_LOCK:
        builds = _load_tracked_builds(acct)
        b = next((x for x in builds if x.get("id") == build_id), None)
        if not b:
            return {"error": "unknown build"}
        if stop:
            # Reconcile the LIVE set (this build still counts as live here) to
            # read its realized + current held count before freezing it out.
            ledger = _load_sell_ledger(acct)
            by_build, _ = _reconcile_products(builds, ledger,
                                              _load_listed_units(acct),
                                              _load_observed_ledger(acct),
                                              _fees_by_product(acct)[0])
            rec = by_build.get(build_id)
            b["stopped"] = True
            b["stopped_held"] = int((rec or {}).get("held", 0))
            b["frozen"] = _freeze_from_record(b, rec)
        else:
            b.pop("stopped", None)
            b.pop("stopped_held", None)
            b.pop("frozen", None)
        _save_tracked_builds(acct, builds)
    return {"ok": True, "build": b}


def do_ind_builds_link(q):
    """Patch the ESI-job linkage on an existing tracked build without resending
    its (large) frozen snapshot. The client derives status from live jobs and
    calls this only on a transition — first link to a job, or the job finishing —
    so the linkage / completion date survives reloads on any device."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    build_id = q.get("id", [""])[0]
    if not build_id:
        return {"error": "missing id"}
    builds = _load_tracked_builds(acct)
    found = False
    for b in builds:
        if b.get("id") != build_id:
            continue
        found = True
        for f in ("job_id", "job_end", "char_name", "job_location"):
            if f in q:
                v = q.get(f, [None])[0]
                b[f] = None if (v is None or v == "" or v == "null") else v
        if "runs" in q:
            # Accepting a close-match job (different run count than tracked)
            # re-bases the frozen batch onto the real number of runs started.
            v = q.get("runs", [None])[0]
            try:
                if v not in (None, "", "null"):
                    b["runs"] = max(1, int(v))
            except (TypeError, ValueError):
                pass
        if "done_at" in q:
            # done_at is MONOTONIC: a finished build can never be un-finished.
            # Once set it is never cleared, and never moved later — the server's
            # FIFO delivery gate credits a sale to a lot only when done_at ≤ the
            # sale's time, so pushing done_at later would silently reject earlier
            # fills and collapse a sold lot back to "Built" (the regression this
            # guards against). We accept a new done_at only to set it the first
            # time, or to correct it *earlier* (min); a null/clear is ignored on an
            # already-finished build.
            v = q.get("done_at", [None])[0]
            if v in (None, "", "null"):
                if b.get("done_at") is None:
                    b["done_at"] = None      # still unfinished — no-op
                # else: refuse to clear a finished build's done_at.
            else:
                try:
                    nd = float(v)
                    cur = b.get("done_at")
                    b["done_at"] = nd if cur is None else min(cur, nd)
                    # Delivery is rare and IRREVERSIBLE (done_at is monotonic), and
                    # a spurious stamp on a still-building lot is exactly the bug we
                    # chase — so always leave a line recording it: which lot, when,
                    # and whether it still held a live job link at the moment.
                    if cur is None:
                        print(f"[build-done] stamped done_at={b['done_at']} on "
                              f"{b.get('product_name','?')} (id={build_id}, "
                              f"runs={b.get('runs')}, job_id={b.get('job_id')}, "
                              f"job_end={b.get('job_end')})", file=sys.stderr)
                except (TypeError, ValueError):
                    pass                     # bad value: leave done_at untouched
        break
    if found:
        _save_tracked_builds(acct, builds)
    return {"ok": found}


# ── Tracked-build sell tracking (realized profit) ────────────────────────────
# Money is read straight from the wallet, never from a market order. A build is
# a *produced lot* (units + frozen per-unit cost, dated at delivery); every sale
# is a wallet transaction (a stable transaction_id + the real fill price). Sold
# units of a product are FIFO-allocated across that product's lots, oldest built
# first — so two parallel batches of the same item each get an honest profit
# without ever tying a sale to a specific order (ESI can't tell you which batch a
# fungible unit came from anyway). The pure accounting lives in ind_track; this
# layer only loads/persists and feeds it parsed lots + wallet fills.
#
# Consequences that killed the old fragility: re-pricing an unsold order is
# invisible (profit is the real wallet price, not the listing), and a cancelled
# order can't fabricate a phantom sale (a cancel produces no transaction). The
# per-product sell ledger — {str(product_type_id): [{transaction_id, ts, units,
# price}, …]}, deduped by transaction_id — is the only accumulated sell state;
# allocation and every per-build/stage figure are recomputed on read, so late
# ESI data self-heals on the next sweep.
_TRACKED_BUILDS_LOCK = threading.Lock()
_SELL_LEDGER_LOCK = threading.Lock()


def _load_sell_ledger(acct):
    store = _acct_kv_load(acct, "ind_sell_ledger", IND_SELL_LEDGER_PATH, None)
    return store if isinstance(store, dict) else {}


def _save_sell_ledger(acct, ledger):
    _acct_kv_save(acct, "ind_sell_ledger", IND_SELL_LEDGER_PATH, ledger)
    _notify_tracker(acct, "ind_sell_ledger", ledger)


def _load_fee_list(acct, name, path):
    store = _acct_kv_load(acct, name, path, None)
    return store if isinstance(store, list) else []


def _fees_by_product(acct):
    """Broker/relist fees the wallet journal charged, attributed to products:
    ``({str(type_id): [{id, ts, amount}]}, unattributed_isk)``. Derived on read
    (see :func:`ind_track.match_fees`) from the two stored lists, so late data and
    a better matcher self-heal with no migration."""
    fees = _load_fee_list(acct, "ind_broker_fees", IND_BROKER_FEES_PATH)
    if not fees:
        return {}, 0.0
    return ind_track.match_fees(fees, _load_fee_list(
        acct, "ind_order_issues", IND_ORDER_ISSUES_PATH))


def _record_order_issues(acct, cid, orders):
    """Persist this character's observed order list/relist events (see
    :func:`ind_track.merge_order_issues`)."""
    with _SELL_LEDGER_LOCK:
        store = _load_fee_list(acct, "ind_order_issues", IND_ORDER_ISSUES_PATH)
        store, changed = ind_track.merge_order_issues(
            store, orders, cid, _parse_iso_ts, now=time.time())
        if changed:
            _acct_kv_save(acct, "ind_order_issues", IND_ORDER_ISSUES_PATH, store)
            _notify_tracker(acct, "ind_order_issues", store)


def _record_broker_fees(acct, cid, journal):
    """Fold wallet-journal broker-fee rows into the account's fee store."""
    with _SELL_LEDGER_LOCK:
        store = _load_fee_list(acct, "ind_broker_fees", IND_BROKER_FEES_PATH)
        rows = [dict(r, _cid=cid) for r in journal or []]
        store, changed = ind_track.merge_broker_fees(
            store, rows, _parse_iso_ts, now=time.time())
        if changed:
            _acct_kv_save(acct, "ind_broker_fees", IND_BROKER_FEES_PATH, store)
            _notify_tracker(acct, "ind_broker_fees", store)


def _load_observed_ledger(acct):
    """Per-product PHYSICALLY-observed sell units (order-diff), keyed
    ``{str(type_id): [{event_id, ts, units}]}``. Drives the real-time unit
    lifecycle so a build reads "sold" the instant its order empties, without
    waiting on the laggy wallet-transactions feed (money still comes from the
    wallet ledger). See :func:`ind_track.merge_observed_fills`."""
    store = _acct_kv_load(acct, "ind_observed_ledger", IND_OBSERVED_LEDGER_PATH, None)
    return store if isinstance(store, dict) else {}


def _save_observed_ledger(acct, ledger):
    _acct_kv_save(acct, "ind_observed_ledger", IND_OBSERVED_LEDGER_PATH, ledger)


def _build_lot(b):
    """A tracked build as the rich lot dict :func:`ind_track.reconcile` consumes.

    Field meanings (see ind_track for how each is used):
      * ``done_at``       — the lot's production time: ``None`` while the build is
        still in production (undelivered), else the *earliest* time its units
        could exist — the manufacturing job's real end (``job_end``) when known,
        else the observed delivery time ``done_at``. ``job_end`` matters because
        the build's ``done_at`` is only stamped when the client next *notices*
        the job left the active list, which can lag real completion by a sweep;
        a sale in that gap is legitimate and must not be gated out. (A build with
        ``job_end`` but no ``done_at`` is still *undelivered* — job_end only moves
        an already-delivered lot's gate earlier, never fabricates delivery.)
      * ``planned_units`` — the batch's full output (for in-production flow).
      * ``produced``      — units actually produced: the full output once
        delivered, 0 while still in production.
      * ``cap``           — allocatable capacity = produced minus any abandoned
        (written-off) remainder, so a lot the user gave up on stops absorbing
        future fills (they flow to the next batch) while its already-sold units
        keep their attribution.
      * ``cost_per_unit`` / ``sales_tax`` — frozen cost basis / tax for profit.
      * ``abandoned``     — the unsold remainder was written off (lot closed).
      * ``archived``      — a closed position the user filed away. The tracker
        board hides archived builds in a drawer (not a lane), so reconcile must
        keep them out of listing / the 🔗 anchor — otherwise a live order would
        flag a hidden archived lot as "listed" while the visible build reads
        "built", the exact LINKED-vs-built contradiction this module kills."""
    delivered = b.get("done_at") is not None
    total = _build_units_produced(b) or 0
    produced = total if delivered else 0
    cap = produced
    if b.get("abandoned"):
        cap = max(0, produced - int(b.get("writeoff_units") or 0))
    gate = None
    if delivered:
        gate = b.get("done_at")
        job_end_ts = _parse_iso_ts(b.get("job_end"))
        if job_end_ts is not None:
            gate = min(gate, job_end_ts)
    return {
        "id": b.get("id"),
        "done_at": gate,
        "planned_units": total,
        "produced": produced,
        "cap": cap,
        "cost_per_unit": _build_cost_per_unit(b),
        "sales_tax": (b.get("snapshot") or {}).get("sales_tax") or 0.0,
        "abandoned": bool(b.get("abandoned")),
        "archived": bool(b.get("archived")),
    }


def _reconcile_lots(group):
    """One product's builds as the lots :func:`ind_track.reconcile` takes: every
    live build, plus each *dead* (archived/stopped) build as a ``dead`` lot whose
    capacity is the units its frozen snapshot booked. The dead lot only keeps
    those already-claimed fills out of the live FIFO — without it, a sale frozen
    into an archived batch could land on a live batch as well (one unit counted
    twice when a new batch was delivered while the old one was still selling).
    A dead build with no frozen snapshot (pre-migration) is left out, as before."""
    lots = []
    for b in group:
        lot = _build_lot(b)
        if _is_dead(b):
            frozen = b.get("frozen")
            if not frozen or lot["done_at"] is None:
                continue
            lot["dead"] = True
            lot["cap"] = max(0, min(lot["produced"], int(frozen.get("units") or 0)))
        lots.append(lot)
    return lots


def _product_fee_shares(group, fills, pfees):
    """Split one product's attributed broker/relist fees across ALL its builds'
    lots — dead (archived/stopped) ones included — as :func:`ind_track.
    allocate_fees` ``shares``. A fee charged while a now-dead build still held
    stock belongs partly to that build, and its share is already in the build's
    frozen snapshot; allocating over the live lots alone would hand that share
    to the survivors a second time (a 40 ISK fee once booked as 60 after an
    archive). Callers keep the live lots' pieces and drop the dead ones'."""
    if not pfees:
        return []
    mlots = ind_track.money_lots([_build_lot(b) for b in group])
    ev = []
    ind_track.allocate_fifo(mlots, fills, events=ev)
    shares = []
    ind_track.allocate_fees(mlots, pfees, ev, shares=shares)
    return shares


def _reconcile_products(builds, ledger, listed, observed=None, fees=None):
    """Reconcile every product's *live* builds against the wallet ledger + open-
    order volume through the single :func:`ind_track.reconcile` authority — so
    sold, listed and stage can never disagree (that was the recurring
    LINKED-vs-built bug). ``ledger`` is the per-product wallet-fill ledger;
    ``listed`` is the per-product open sell-order volume ``{str(pid): units}``.

    **Archived builds are dead** — a done deal the board no longer looks into.
    They enter reconcile only as ``dead`` lots capped at the units their frozen
    snapshot booked (see :func:`_reconcile_lots`): enough to keep the fills they
    already claimed, never enough to absorb a fresh one, and never listed or
    anchored. Each dead build carries a ``frozen`` realized snapshot (taken when
    it was archived/stopped); the caller reads that instead of a live record, and
    no record for it is returned here.

    Returns ``(by_build, by_product)`` over the LIVE builds only:
      * ``by_build``   — build id → its per-lot record ``{sold, held, listed,
        net, cost, fees, profit, stage, is_listed_anchor}``. ``fees`` is the
        broker/relist fees allocated to the lot (``fees`` arg = the
        :func:`_fees_by_product` map) and is already netted out of ``profit``.
      * ``by_product`` — str(product_type_id) → ``{summary, flow,
        listed_anchor}`` (the money roll-up, the unit-flow pipeline, and the id
        of the one lot a market order's 🔗 links to, or None)."""
    everyone = {}
    for b in builds:
        everyone.setdefault(str(b.get("product_type_id")), []).append(b)
    live_pids = {str(b.get("product_type_id")) for b in _live_builds(builds)}
    by_build = {}
    by_product = {}
    observed = observed or {}
    for pid in live_pids:
        lots = _reconcile_lots(everyone[pid])
        r = ind_track.reconcile(lots, ledger.get(pid, []), listed.get(pid, 0),
                                observed_fills=observed.get(pid, []))
        recs = r["lots"]
        for rec in recs.values():
            rec["fees"] = 0.0
            rec["listings"] = 0.0
            rec["relists"] = 0.0
        for sh in _product_fee_shares(everyone[pid], ledger.get(pid, []),
                                      (fees or {}).get(pid)):
            rec = recs.get(sh["lot_id"])
            if rec is None:
                continue        # a dead build's share — already frozen with it
            rec["fees"] += sh["amount"]
            rec["relists" if sh["relist"] else "listings"] += sh["frac"]
        for rec in recs.values():
            if rec["fees"] and rec.get("profit") is not None:
                rec["profit"] -= rec["fees"]
        by_build.update(recs)
        by_product[pid] = {"summary": r["summary"], "flow": r["flow"],
                           "listed_anchor": r["listed_anchor"]}
    return by_build, by_product


def _is_dead(b):
    """A *dead* build is one the app has closed out — its realized profit is
    frozen and reconcile sees it only as a ``dead`` lot capped at that frozen
    count (:func:`_reconcile_lots`), so its old lots can't soak up new sales of
    the same item nor win the listing anchor, while the sales it already booked
    stay off the live builds. Two ways a build dies, both frozen:
      * ``archived`` — filed away *fully sold* (a clean done deal), and
      * ``stopped``  — the user stopped tracking it with stock still unsold; what
        had sold is frozen, the held remainder is orphaned (flagged, not written
        off — those units may still be on the market untracked).
    Abandoned builds are NOT dead: their write-off is live state reconcile must
    keep accounting for (capital clears, remainder can be un-abandoned)."""
    return bool(b.get("archived") or b.get("stopped"))


def _live_builds(builds):
    """The tracked builds reconcile should look at: everything not :func:`_is_dead`
    (archived or stopped). A dead build's realized profit is frozen at close-out
    time — the app never re-derives it, so it never gets a live record nor enters
    the listing/anchor election (reconcile sees it only as a capped ``dead`` lot,
    see :func:`_reconcile_lots`)."""
    return [b for b in builds if not _is_dead(b)]


# Sentinel schema version stamped once the one-time migration from the old
# per-build sell blobs to the shared ledger has run for an account.
_IND_TRACK_MIGRATED = "ind_track_migrated"


def _migrate_sell_state(acct):
    """One-time, idempotent migration from the legacy per-build ``sell`` blobs to
    the pooled wallet ledger. Seeds each historical realized fill into the ledger
    (preserving past profit) and folds a legacy 'closed early' write-off into the
    build's ``abandoned``/``writeoff_units`` fields, then strips the dead sell
    scaffolding (sell, no_auto_sell, unlinked_ids). Fills that carried a real
    transaction_id keep it (so a still-recent wallet row won't re-accrue);
    order-diff fills that never had one get a stable synthetic id."""
    if _acct_kv_load(acct, _IND_TRACK_MIGRATED, IND_TRACK_MIGRATED_PATH, False):
        return
    with _TRACKED_BUILDS_LOCK, _SELL_LEDGER_LOCK:
        if _acct_kv_load(acct, _IND_TRACK_MIGRATED, IND_TRACK_MIGRATED_PATH, False):
            return
        builds = _load_tracked_builds(acct)
        ledger = _load_sell_ledger(acct)
        for b in builds:
            sell = b.get("sell")
            if isinstance(sell, dict):
                pid = str(b.get("product_type_id"))
                fills = ledger.setdefault(pid, [])
                seen = {str(f["transaction_id"]) for f in fills
                        if f.get("transaction_id") is not None}
                for i, e in enumerate(sell.get("realized") or []):
                    tids = (e.get("transaction_ids")
                            or ([e["transaction_id"]]
                                if e.get("transaction_id") is not None else []))
                    primary = str(tids[0]) if tids else f"legacy-{b.get('id')}-{i}"
                    for t in tids:
                        seen.add(str(t))
                    if primary in seen and not tids:
                        continue
                    if primary in seen and tids and any(
                            str(f.get("transaction_id")) == primary for f in fills):
                        continue
                    fills.append({
                        "transaction_id": primary,
                        "ts": e.get("ts"),
                        "units": e.get("units") or 0,
                        "price": e.get("price") or 0.0,
                    })
                    seen.add(primary)
                if sell.get("closed_early"):
                    b["abandoned"] = True
                    b["writeoff_units"] = int(sell.get("writeoff_units") or 0)
            b.pop("sell", None)
            b.pop("no_auto_sell", None)
            b.pop("unlinked_ids", None)
        _save_sell_ledger(acct, ledger)
        _save_tracked_builds(acct, builds)
        _acct_kv_save(acct, _IND_TRACK_MIGRATED, IND_TRACK_MIGRATED_PATH, True)


# Sentinel: the one-time freeze of pre-existing archived builds has run. Before
# this, archived builds still flowed through reconcile (their old lots absorbed
# fresh sales of the same item — the "0 sold" bug). This snapshots each
# archived build's realized profit as it stands *today* (reconciling with the
# archived builds still included, so the frozen number equals what the user has
# been seeing) and then the app excludes them from reconcile forever after.
_IND_ARCHIVED_FROZEN = "ind_archived_frozen"


def _migrate_freeze_archived(acct):
    """One-time, idempotent: give every already-archived build a ``frozen``
    realized snapshot so reconcile can treat it as a capped ``dead`` lot without
    losing history or letting its old lots soak up new fills. Runs after :func:`_migrate_sell_state`
    (needs the pooled ledger in place). Freezes at the archived-INCLUDED value —
    the number the user has been seeing — so the portfolio total doesn't jump."""
    if _acct_kv_load(acct, _IND_ARCHIVED_FROZEN, IND_ARCHIVED_FROZEN_PATH, False):
        return
    with _TRACKED_BUILDS_LOCK, _SELL_LEDGER_LOCK:
        if _acct_kv_load(acct, _IND_ARCHIVED_FROZEN, IND_ARCHIVED_FROZEN_PATH, False):
            return
        builds = _load_tracked_builds(acct)
        archived = [b for b in builds if b.get("archived") and "frozen" not in b]
        if archived:
            ledger = _load_sell_ledger(acct)
            listed = _load_listed_units(acct)
            # Reconcile with archived builds STILL INCLUDED to reproduce exactly
            # what they were credited today, then lock that in.
            groups = {}
            for b in builds:
                groups.setdefault(str(b.get("product_type_id")), []).append(b)
            by_build = {}
            for pid, group in groups.items():
                lots = [_build_lot(x) for x in group]
                r = ind_track.reconcile(lots, ledger.get(pid, []), listed.get(pid, 0))
                by_build.update(r["lots"])
            for b in archived:
                rec = by_build.get(b.get("id"))
                # Compute the realized snapshot from the live-style record. b is
                # already flagged archived, so bypass _build_realized's archived
                # short-circuit by reading the reconciled record directly.
                b["frozen"] = _freeze_from_record(b, rec)
            _save_tracked_builds(acct, builds)
        _acct_kv_save(acct, _IND_ARCHIVED_FROZEN, IND_ARCHIVED_FROZEN_PATH, True)


def _freeze_from_record(b, rec):
    """Realized snapshot for a build from its (archived-included) reconcile
    record — the same shape :func:`_build_realized` returns, but computed from
    ``rec`` directly so it works even though ``b`` is already flagged archived.

    Freezes the WALLET-CONFIRMED units (``sold_paid``), not the physical union
    ``sold``: net/cost/profit are wallet money, so the frozen unit count must be
    the units that money actually covers or the closed snapshot would show more
    "sold" than it has ISK for. Archiving is already gated on the wallet having
    caught up (``sold_paid == sold``); a *stop* may freeze mid-settlement, and
    pinning to ``sold_paid`` keeps that frozen snapshot self-consistent."""
    a = rec or {"sold": 0, "net": 0.0, "cost": 0.0, "profit": 0.0}
    units = a.get("sold_paid", a.get("sold", 0))
    writeoff = 0.0
    profit = a.get("profit")
    if b.get("abandoned"):
        cpu = _build_cost_per_unit(b)
        writeoff = (int(b.get("writeoff_units") or 0) * cpu) if cpu is not None else 0.0
        if profit is not None:
            profit -= writeoff
    return {"units": units, "net": a.get("net", 0.0),
            "cost_of_sold": a.get("cost"), "writeoff": writeoff,
            "fees": a.get("fees", 0.0), "listings": a.get("listings", 0.0),
            "relists": a.get("relists", 0.0), "profit": profit}


def _reconcile_sell_ledger(acct, transactions):
    """The only per-sweep write for sell tracking: fold this character's new
    wallet sell transactions into the account's product ledger (dedup by
    transaction_id). Everything else — stages, realized profit, capital in
    flight — is derived on read from the ledger + the current build lots, so
    there is no per-build state to drift. Idempotent and lock-guarded."""
    if not acct or not transactions:
        return
    with _SELL_LEDGER_LOCK:
        ledger = _load_sell_ledger(acct)
        ledger, changed = ind_track.merge_sell_fills(
            ledger, transactions, _parse_iso_ts)
        # Self-heal the migration's double-booking: a legacy order-diff fill and
        # the real wallet transaction for the same sale would otherwise both
        # count, over-allocating every lot to "sold". Runs every sweep because a
        # legacy fill's real twin may only now have arrived in the wallet window.
        ledger, pruned = ind_track.prune_legacy_duplicates(ledger)
        if changed or pruned:
            _save_sell_ledger(acct, ledger)


def _reconcile_observed_ledger(acct, order_events):
    """Fold this character's order-diff *sale* events into the account's observed-
    units ledger (dedup by event id). This is the real-time PHYSICAL unit stream
    that drives sold/held/stage; the money still comes from the wallet ledger. A
    sale seen here shows the build "sold" immediately, hours before ESI's wallet-
    transactions feed catches up. Idempotent and lock-guarded (shares the sell-
    ledger lock — both are per-sweep sell-state writes)."""
    if not acct or not order_events:
        return
    with _SELL_LEDGER_LOCK:
        ledger = _load_observed_ledger(acct)
        ledger, changed = ind_track.merge_observed_fills(ledger, order_events)
        if changed:
            _save_observed_ledger(acct, ledger)


def _parse_iso_ts(s):
    """Unix timestamp for an ESI ISO-8601 string, or None if unparseable."""
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def _parse_http_date(s):
    """Unix timestamp for an HTTP-date header (RFC 7231, e.g. ESI's ``Expires``),
    or None if absent/unparseable. Distinct from :func:`_parse_iso_ts` because the
    two grammars don't overlap — ``Expires`` is ``Sat, 01 Aug 2026 12:00:00 GMT``."""
    if not s:
        return None
    try:
        return email.utils.parsedate_to_datetime(s).timestamp()
    except (ValueError, TypeError, AttributeError, IndexError):
        return None


def _build_units_produced(b):
    """Total units this batch yields: product quantity per run × run count."""
    d = b.get("snapshot") or {}
    per_run = (d.get("product") or {}).get("quantity")
    if per_run is None:
        return None
    return per_run * max(1, int(b.get("runs") or 1))


def _build_batch_cost(b):
    """Frozen total craft cost for the whole batch, mirroring the client's
    _batchEconomics: material cost uses job-level ME rounding, job + invention
    are linear in the run count. Falls back to total_cost × runs for snapshots
    saved before per-material base_qty was recorded."""
    d = b.get("snapshot") or {}
    n = max(1, int(b.get("runs") or 1))
    me = d.get("me_used") or 0
    items = d.get("required_items")
    mat_cost = None
    if isinstance(items, list) and any(m.get("base_qty") is not None for m in items):
        mat_cost = 0.0
        for m in items:
            up = m.get("unit_price")
            if up is None:
                continue
            bq = m.get("base_qty")
            qty = (ind_core.effective_qty(bq, me, n) if bq is not None
                   else (m.get("eff_qty") or 0) * n)
            mat_cost += qty * up
    job_plus_inv = (d.get("job_cost") or 0) + (
        (d.get("invention_cost") or 0) if d.get("invention") else 0)
    if mat_cost is not None:
        return mat_cost + job_plus_inv * n
    if d.get("total_cost") is not None:
        return d["total_cost"] * n
    return None


def _build_cost_per_unit(b):
    """Frozen craft cost of one produced unit — the cost basis for a sale."""
    cost = _build_batch_cost(b)
    units = _build_units_produced(b)
    if cost is None or not units:
        return None
    return cost / units


def _build_realized(b, rec):
    """Realized sale totals for one build from its reconciled per-lot record
    (``rec`` = the build's entry from :func:`ind_track.reconcile`, or None). Adds
    the abandoned-remainder write-off: a build the user gave up on books the
    frozen cost of its never-sold units as a realized loss, so profit and the
    portfolio totals stay honest.

    A **dead** build (archived or stopped) is a done deal: reconcile keeps only
    its frozen claim on fills and returns no live ``rec`` for it. Its realized totals are the snapshot frozen at
    close-out (``b["frozen"]``) — read verbatim, never re-derived, so a later sale
    of the same fungible item can't disturb closed history."""
    if _is_dead(b):
        fz = b.get("frozen") or {}
        return {"units": fz.get("units", 0), "net": fz.get("net", 0.0),
                "cost_of_sold": fz.get("cost_of_sold"),
                "writeoff": fz.get("writeoff", 0.0), "fees": fz.get("fees", 0.0),
                "profit": fz.get("profit")}
    a = rec or {"sold": 0, "net": 0.0, "cost": 0.0, "profit": 0.0}
    # Realized is a MONEY view: units are the wallet-confirmed count that net/cost/
    # profit actually cover, not the physical union ``sold`` (which can lead the
    # wallet feed by hours). The stage/held UI reads the physical ``sold`` instead.
    units = a.get("sold_paid", a.get("sold", 0))
    net = a.get("net", 0.0)
    cost_of_sold = a.get("cost")
    profit = a.get("profit")
    writeoff = 0.0
    if b.get("abandoned"):
        cpu = _build_cost_per_unit(b)
        writeoff = (int(b.get("writeoff_units") or 0) * cpu) if cpu is not None else 0.0
        if profit is not None:
            profit -= writeoff
    return {"units": units, "net": net, "cost_of_sold": cost_of_sold,
            "writeoff": writeoff, "fees": a.get("fees", 0.0), "profit": profit}


def _build_stage(b, rec=None):
    """Lifecycle stage: planned → building → built → listed → sold.

    A thin resolver, NOT a second derivation. The built/listed/sold decision for
    a *delivered* build is made once, in :func:`ind_track.reconcile`, and arrives
    here as ``rec["stage"]`` (``rec`` = the build's reconciled per-lot record).
    This function only adds the part reconcile can't see — the pre-delivery split
    between *planned* (no in-game job yet) and *building* (a job is running) —
    which is why the manufacturing job is effectively checked first: a build with
    no ``done_at`` is always planned/building, never listed/sold, regardless of
    market activity on the same fungible item.

    Keeping the delivered stage as reconcile's single output is exactly what
    stops the tracker card and the market-order 🔗 badge from disagreeing: both
    read the same reconciled record. ``rec`` is optional so a bare
    ``_build_stage(b)`` still gives the pre-delivery stage server-side; a
    delivered build with no ``rec`` falls back to ``built``."""
    if b.get("archived"):
        return "sold"          # archived = a closed, fully-sold position
    if b.get("stopped"):
        return "stopped"       # untracked with a remainder — a dead, frozen lot
    if b.get("done_at") is None:
        return "building" if b.get("job_id") is not None else "planned"
    stage = (rec or {}).get("stage")
    return stage or "built"


def do_ind_builds_sell_abandon(q):
    """Give up on the unsold remainder of a delivered build: its already-sold
    units keep their real profit, the never-sold units are written off as a
    realized loss (so capital-in-flight clears), and the lot stops absorbing
    future fills — later sales of the same item flow to the next batch instead.
    Pass abandoned=0 to undo. Purely a build-level flag; the wallet ledger is
    untouched, so re-computing is always consistent."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    build_id = q.get("id", [""])[0]
    if not build_id:
        return {"error": "missing id"}
    raw = q.get("abandoned", ["1"])[0]
    abandon = str(raw).lower() not in ("0", "false", "")
    with _TRACKED_BUILDS_LOCK, _SELL_LEDGER_LOCK:
        builds = _load_tracked_builds(acct)
        b = next((x for x in builds if x.get("id") == build_id), None)
        if not b:
            return {"error": "unknown build"}
        if b.get("done_at") is None:
            return {"error": "not built"}
        if abandon:
            ledger = _load_sell_ledger(acct)
            # Only the sold count matters here; open-order volume is irrelevant to
            # the write-off, so reconcile with an empty listed map. Use the
            # physical (union) sold — units actually gone set what's left to write
            # off, even if the wallet feed hasn't priced them yet.
            by_build, _ = _reconcile_products(builds, ledger, {},
                                              _load_observed_ledger(acct))
            sold = by_build.get(b.get("id"), {}).get("sold", 0)
            produced = _build_units_produced(b) or 0
            b["abandoned"] = True
            b["writeoff_units"] = max(0, produced - sold)
        else:
            b.pop("abandoned", None)
            b.pop("writeoff_units", None)
        _save_tracked_builds(acct, builds)
    return {"ok": True, "build": b}


def _load_listed_units(acct):
    """Per-account open sell-order volume, aggregated across characters:
    ``{str(product_type_id): total_volume_remain}``. Written each sweep by
    :func:`_record_listed_units`; read here to derive the listed/unlisted split
    without attributing any order to a build."""
    store = _acct_kv_load(acct, "ind_listed_units", IND_LISTED_UNITS_PATH, None)
    if not isinstance(store, dict):
        return {}
    totals = {}
    for per_char in store.values():
        if not isinstance(per_char, dict):
            continue
        for pid, units in per_char.items():
            totals[pid] = totals.get(pid, 0) + (units or 0)
    return totals


def _record_listed_units(acct, cid, orders):
    """Persist one character's current open sell-order volume by product, so the
    account-wide listed total (summed across characters) survives between the
    per-char sweeps that each only see their own orders."""
    per = {}
    for o in orders or []:
        if o.get("is_buy_order"):
            continue
        pid = str(o.get("type_id"))
        per[pid] = per.get(pid, 0) + (o.get("volume_remain") or 0)
    with _SELL_LEDGER_LOCK:
        store = _acct_kv_load(acct, "ind_listed_units", IND_LISTED_UNITS_PATH, None)
        if not isinstance(store, dict):
            store = {}
        store[str(cid)] = per
        _acct_kv_save(acct, "ind_listed_units", IND_LISTED_UNITS_PATH, store)
        # Inside the lock, so the recorded digest is always the blob last written.
        _notify_tracker(acct, "ind_listed_units", store)


def do_ind_summary(q):
    """Portfolio roll-up across every tracked build. Sold units, realized profit,
    the listed/held split and each build's lifecycle stage all come from the ONE
    :func:`ind_track.reconcile` pass (via :func:`_reconcile_products`) — never a
    second derivation — so the tracker card, the pipeline board and the market-
    order 🔗 badge can never disagree. Capital in flight is the frozen cost of
    unsold (un-abandoned) units. Each build row carries ``is_listed_anchor``: the
    one delivered lot of a product that a live sell order links to. The client
    adds the live-price 'ready to realize' projection and the needs-action queue
    off the per-build fields returned here."""
    acct = current_account()
    if not acct:
        return {"builds": []}
    _migrate_sell_state(acct)
    _migrate_freeze_archived(acct)
    builds = _load_tracked_builds(acct)
    ledger = _load_sell_ledger(acct)
    listed = _load_listed_units(acct)
    observed = _load_observed_ledger(acct)
    fees_map, fees_unattributed = _fees_by_product(acct)
    by_build, by_prod = _reconcile_products(builds, ledger, listed, observed, fees_map)
    # Products whose sell order recently VANISHED entirely (a full-disappearance
    # sale event — ``filled`` but not the provable ``partial``). That's ambiguous:
    # a genuine buyout, a cancel, or a contract-away all look the same, so we no
    # longer book it as sold — but a still-held build of such a product is in a
    # "pending sale?" limbo (maybe sold and the wallet hasn't confirmed; maybe you
    # cancelled/contracted it). The client shows a soft hint on those. Windowed so
    # a stale week-old vanish doesn't nag forever.
    _PENDING_WINDOW = 2 * 24 * 3600
    pending_products = set()
    _now = time.time()
    for e in _get_order_events(acct):
        if (e.get("filled") and not e.get("partial") and not e.get("expired")
                and not e.get("is_buy_order") and not e.get("wallet_confirmed")
                and (_now - (e.get("ts") or 0)) < _PENDING_WINDOW):
            pending_products.add(str(e.get("type_id")))
    realized_profit = realized_net = realized_fees = 0.0
    capital_in_flight = 0.0
    by_product = {}
    out = []
    for b in builds:
        pid = b.get("product_type_id")
        rec = by_build.get(b.get("id"))
        stage = _build_stage(b, rec)
        batch_cost = _build_batch_cost(b)
        rz = _build_realized(b, rec)
        # Capital in flight = frozen cost of produced-but-unsold units, plus the
        # full cost of builds still in the pipeline. An abandoned remainder is a
        # realized write-off, not capital in flight, so it's excluded.
        if _is_dead(b):
            pass                                         # closed: no capital held
        elif batch_cost is not None:
            cpu = _build_cost_per_unit(b)
            if b.get("done_at") is None:
                capital_in_flight += batch_cost          # nothing produced yet
            elif cpu is not None:
                produced = _build_units_produced(b) or 0
                unsold = max(0, produced - rz["units"])
                if b.get("abandoned"):
                    unsold = 0                            # written off, not held
                capital_in_flight += unsold * cpu
        if rz["profit"] is not None:
            realized_profit += rz["profit"]
        realized_net += rz["net"]
        realized_fees += rz.get("fees") or 0.0
        if pid is not None:
            agg = by_product.setdefault(pid, {
                "type_id": pid, "name": b.get("product_name", "?"),
                "realized_profit": 0.0, "units_sold": 0, "builds": 0})
            agg["builds"] += 1
            agg["units_sold"] += rz["units"]
            if rz["profit"] is not None:
                agg["realized_profit"] += rz["profit"]
        out.append({
            "id": b.get("id"),
            "product_type_id": pid,
            "product_name": b.get("product_name", "?"),
            "blueprint_id": b.get("blueprint_id"),
            "runs": b.get("runs"),
            "created_at": b.get("created_at"),
            "done_at": b.get("done_at"),
            "job_id": b.get("job_id"),
            "stage": stage,
            # The one lot a live sell order's 🔗 links to. The client's market-
            # order badge shows iff some build of the product carries this flag —
            # the same condition that makes this lot's stage "listed".
            "is_listed_anchor": bool((rec or {}).get("is_listed_anchor")),
            "listed_units": (rec or {}).get("listed", 0),
            "held_units": (rec or {}).get("held", 0),
            # Physical units gone from the market (order-diff union) vs the wallet-
            # confirmed count in ``realized.units`` (``sold_paid``). When the former
            # leads the latter the card is "sold" but its ISK is still settling
            # through ESI's laggy wallet-transactions feed; ``settling`` flags that
            # gap so the client can label the trailing profit as provisional.
            "sold_units": (rec or {}).get("sold", 0),
            "settling": (not _is_dead(b)
                         and (rec or {}).get("sold", 0) > rz["units"]),
            # A delivered build still HOLDING units whose product's sell order
            # recently vanished outright. The order left the market but nothing
            # here proves a sale (that would be a wallet transaction) — so it may
            # have sold (money incoming) or been cancelled/contracted (it stays
            # Built). The client shows a soft "pending sale?" hint. Cleared the
            # moment the wallet confirms (the build moves toward Sold) or the units
            # are re-listed (``listed`` > 0), and never on a dead/abandoned build.
            "pending_sale": bool(
                not _is_dead(b) and not b.get("abandoned")
                and b.get("done_at") is not None
                and (rec or {}).get("held", 0) > 0
                and (rec or {}).get("listed", 0) == 0
                and str(pid) in pending_products),
            "abandoned": bool(b.get("abandoned")),
            # A closed position the user filed away — hidden from the board's
            # lanes and (like abandoned) never listed or the 🔗 anchor.
            "archived": bool(b.get("archived")),
            # Stopped tracking with stock unsold: dead + frozen like archived,
            # but ``stopped_held`` units were left on the market untracked — the
            # client raises a per-product "posted but no longer tracked" badge.
            "stopped": bool(b.get("stopped")),
            "stopped_held": int(b.get("stopped_held") or 0) if b.get("stopped") else 0,
            "batch_cost": batch_cost,
            "units_produced": _build_units_produced(b),
            "cost_per_unit": _build_cost_per_unit(b),
            "ask": (b.get("snapshot") or {}).get("ask"),
            "bid": (b.get("snapshot") or {}).get("bid"),
            "sales_tax": (b.get("snapshot") or {}).get("sales_tax"),
            "broker_fee": (b.get("snapshot") or {}).get("broker_fee"),
            "realized": rz,
        })
    # Per-product unit-flow pipeline + listed anchor, straight from the reconcile
    # pass (no recompute — same lot set as every per-build figure above).
    for pid_str, pr in by_prod.items():
        try:
            pid_key = int(pid_str)
        except (TypeError, ValueError):
            pid_key = pid_str
        if pid_key in by_product:
            by_product[pid_key]["flow"] = pr["flow"]
            by_product[pid_key]["listed_anchor"] = pr["listed_anchor"]
    breakdown = sorted(by_product.values(),
                       key=lambda p: p["realized_profit"], reverse=True)
    return {
        "builds": out,
        "totals": {
            "realized_profit": realized_profit,
            "realized_net": realized_net,
            # Broker + relist fees paid (wallet journal) and already netted out of
            # realized_profit; ``fees_unattributed`` is ISK of fees the matcher
            # couldn't tie to a product (so it's in no build's profit).
            "realized_fees": realized_fees,
            "fees_unattributed": fees_unattributed,
            "capital_in_flight": capital_in_flight,
            "count": len(out),
        },
        "by_product": breakdown,
        # Epoch of the soonest moment ESI's wallet-transactions cache can serve a
        # newer page across this account's characters — i.e. the earliest a still-
        # settling build's profit could catch up. Lets the ⏳ badge show a real
        # countdown. None if no character has a known expiry yet.
        "wallet_tx_expires": _account_wallet_tx_expires(acct),
        # Account-level: a wallet balance recently rose by ISK the itemized
        # transaction feed hasn't reported yet — most likely an instant-sell
        # (dump) still settling. A dump leaves NO per-build signal (no order-diff,
        # no transaction for up to ~1h), so this is surfaced once for the whole
        # tracker rather than guessed onto a specific held build. Self-clears when
        # the transaction lands or the balance point ages out.
        "wallet_only_sale_pending": _wallet_only_sale_pending(acct, ledger),
    }


def _ind_sale_events(builds, ledger, fees=None):
    """Every tracked build's realized sales as timestamped slices for the
    Statistics view (see :func:`ind_track.sales_stats` for the event shape).

    * **Live** builds replay reconcile's exact wallet money pass (same lots, same
      fills, :func:`ind_track.money_lots`) with ``events`` on, so their slices sum
      to the tracker's realized net/cost to the ISK.
    * **Dead** builds (archived/stopped) have frozen money and no timestamps. An
      all-lots replay — dead lots included, as they were when they sold —
      recovers when their units went; :func:`ind_track.scale_to_frozen` then pins
      the amounts to the frozen snapshot, so closed history never drifts.
    * An abandoned remainder's write-off is a realized loss with no sale behind
      it; it lands at the build's last sale (else delivery) so it shows up in the
      period the batch wound down."""
    groups = {}
    for b in builds:
        if b.get("product_type_id") is None:
            continue
        groups.setdefault(str(b.get("product_type_id")), []).append(b)
    out = []
    for pid, group in groups.items():
        fills = ledger.get(pid, [])
        lots = {b.get("id"): _build_lot(b) for b in group}
        # Same lots reconcile allocates over (dead ones keep their frozen claim),
        # so live slices match the tracker's realized figures to the ISK.
        live_ev = []
        ind_track.allocate_fifo(ind_track.money_lots(_reconcile_lots(group)),
                                fills, events=live_ev)
        hist_ev = []
        if any(_is_dead(b) for b in group):
            ind_track.allocate_fifo(ind_track.money_lots(list(lots.values())),
                                    fills, events=hist_ev)
        # Same split reconcile uses (see _product_fee_shares): live builds book
        # their pieces; a dead build's ISK is its frozen figure, and these pieces
        # only stand in for its listing/relist counts if it froze before those
        # were snapshotted.
        shares = _product_fee_shares(group, fills, (fees or {}).get(pid))
        for b in group:
            bid = b.get("id")
            lot = lots[bid]
            base = {"build_id": bid, "type_id": b.get("product_type_id"),
                    "name": b.get("product_name", "?"), "done_at": lot["done_at"]}
            fallback = lot["done_at"] or b.get("created_at")
            if _is_dead(b):
                mine = [e for e in hist_ev if e["lot_id"] == bid]
                last = max((e["ts"] for e in mine if e.get("ts") is not None),
                           default=fallback)
                slices = ind_track.scale_to_frozen(mine, b.get("frozen"), last)
                writeoff = (b.get("frozen") or {}).get("writeoff") or 0.0
            else:
                slices = [e for e in live_ev if e["lot_id"] == bid]
                writeoff = _build_realized(b, None)["writeoff"] if b.get("abandoned") else 0.0
            for e in slices:
                out.append(dict(base, ts=e.get("ts") if e.get("ts") is not None else fallback,
                                units=e.get("units") or 0, net=e.get("net"),
                                cost=e.get("cost"), tax=e.get("tax"), writeoff=0.0))
            if _is_dead(b):
                # Frozen fees carry no timestamps — book them with the last sale.
                fz = b.get("frozen") or {}
                fz_fees = fz.get("fees") or 0.0
                if "relists" in fz:
                    n_list, n_rel = fz.get("listings") or 0.0, fz.get("relists") or 0.0
                else:   # frozen before counts were kept → best-effort replay
                    mine_sh = [x for x in shares if x["lot_id"] == bid]
                    n_list = sum(x["frac"] for x in mine_sh if not x["relist"])
                    n_rel = sum(x["frac"] for x in mine_sh if x["relist"])
                if fz_fees or n_list or n_rel:
                    last = max((e["ts"] for e in slices if e.get("ts") is not None),
                               default=fallback)
                    out.append(dict(base, ts=last, units=0, net=None, cost=None,
                                    writeoff=0.0, fee=fz_fees,
                                    listings=n_list, relists=n_rel))
            if writeoff:
                last = max((e["ts"] for e in slices if e.get("ts") is not None),
                           default=fallback)
                out.append(dict(base, ts=last, units=0, net=None, cost=None,
                                writeoff=writeoff))
        # Live builds' fees land when they were charged. Each piece also counts
        # as (a share of) one listing or one relist — a price adjustment.
        by_id = {b.get("id"): b for b in group}
        for sh in shares:
            lid = sh["lot_id"]
            b = by_id[lid]
            if _is_dead(b):
                continue
            out.append({"build_id": lid, "type_id": b.get("product_type_id"),
                        "name": b.get("product_name", "?"),
                        "done_at": lots[lid]["done_at"], "ts": sh["ts"],
                        "units": 0, "net": None, "cost": None,
                        "writeoff": 0.0, "fee": sh["amount"],
                        "listings": 0.0 if sh["relist"] else sh["frac"],
                        "relists": sh["frac"] if sh["relist"] else 0.0})
    return out


def do_ind_stats(q):
    """Industry → Statistics: what's sold over time and which blueprints pay.
    ``range`` = days to look back (``all`` / missing = everything). Built from
    the same wallet money as :func:`do_ind_summary` (see :func:`_ind_sale_events`),
    so all-time totals equal the tracker's realized profit."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    _migrate_sell_state(acct)
    _migrate_freeze_archived(acct)
    builds = _load_tracked_builds(acct)
    ledger = _load_sell_ledger(acct)
    raw = (q.get("range", ["all"])[0] or "all").lower()
    since = None
    if raw != "all":
        try:
            since = time.time() - max(1, int(raw)) * 86400
        except ValueError:
            since = None
    stats = ind_track.sales_stats(
        _ind_sale_events(builds, ledger, _fees_by_product(acct)[0]), since=since)
    stats["range"] = raw if since is not None else "all"
    stats["tracked_builds"] = len(builds)
    return stats


# ── Blueprint research (Industry → Research) ────────────────────────────────
# Two small append-only stores (see ind_research): the ME/TE research-job
# ledger, which outlives ESI's 90-day job window, and each blueprint item's
# last-known ME/TE, which survives the blueprint vanishing from /blueprints/
# while it sits in a job. Both are written from the per-character sweep.
_RESEARCH_LOCK = threading.Lock()


def _record_bp_levels(acct, cid, bps):
    """Persist one character's per-item blueprint levels after a successful
    ``/blueprints/`` pull (lets a research job know where it started)."""
    with _RESEARCH_LOCK:
        store = _acct_kv_load(acct, "ind_bp_levels", IND_BP_LEVELS_PATH, {})
        if not isinstance(store, dict):
            store = {}
        ind_research.merge_bp_levels(store, cid, bps, time.time())
        _acct_kv_save(acct, "ind_bp_levels", IND_BP_LEVELS_PATH, store)


def _record_research_jobs(acct, cid, char_name, jobs, names, locations):
    """Fold this sweep's ME/TE research jobs into the account's research ledger
    (only written when something actually changed)."""
    if not any(j.get("activity_id") in ind_research.RESEARCH_ACTIVITIES for j in jobs or []):
        return
    with _RESEARCH_LOCK:
        store = _acct_kv_load(acct, "ind_research_jobs", IND_RESEARCH_JOBS_PATH, {})
        if not isinstance(store, dict):
            store = {}
        levels = _acct_kv_load(acct, "ind_bp_levels", IND_BP_LEVELS_PATH, {})
        store, changed = ind_research.merge_jobs(
            store, jobs, cid, char_name, names, locations,
            levels if isinstance(levels, dict) else {}, _parse_iso_ts)
        if changed:
            _acct_kv_save(acct, "ind_research_jobs", IND_RESEARCH_JOBS_PATH, store)


_RESEARCH_PRICE_CACHE = {"ts": 0.0, "prices": {}}
_RESEARCH_PRICE_TTL = 900


def _research_prices(type_ids):
    """Jita best-sell per material, cached 15 min — the Research view's benefit
    estimates don't need the planner's live order books. Missing → absent."""
    cache = _RESEARCH_PRICE_CACHE
    if time.time() - cache["ts"] > _RESEARCH_PRICE_TTL:
        cache["prices"], cache["ts"] = {}, time.time()
    missing = [t for t in set(type_ids) if t not in cache["prices"]]
    if missing:
        try:
            got = fetch_prices(missing, SESSION)
        except requests.RequestException:
            got = {}
        for t in missing:
            cache["prices"][t] = (got.get(t) or {}).get("sell_min")
    return {t: cache["prices"].get(t) for t in type_ids if cache["prices"].get(t) is not None}


def _research_bp_info(type_ids):
    """``{blueprint_type_id: {name, product_name, isk_per_me_level, me0_cost,
    base_time, priced}}`` from the SDE + Jita prices — what one ME level saves
    per run and the build time TE shaves (see ind_research)."""
    ids = sorted({int(t) for t in type_ids if t is not None})
    if not ids:
        return {}
    try:
        ind_core.load_sde_industry(CACHE_DIR, SESSION)
        conn = ind_core.connect_sde(CACHE_DIR)
    except Exception:
        return {}
    try:
        products = {c["blueprint_id"]: c for c in ind_core.candidates_for_blueprints(conn, ids)}
        marks = ", ".join("?" for _ in ids)
        bp_names = {r["type_id"]: r["type_name"] for r in conn.execute(
            f"SELECT type_id, type_name FROM types WHERE type_id IN ({marks})", ids)}
        mats = {t: ind_core.materials_for(conn, t) for t in ids}
        times = {t: ind_core.activity_time(conn, t) for t in ids}
        research_skills = {t: {"ME": [], "TE": []} for t in ids}
        for r in conn.execute(
                f"SELECT s.blueprint_id, s.activity_id, s.skill_id, s.level, t.type_name "
                f"FROM skills s LEFT JOIN types t ON t.type_id = s.skill_id "
                f"WHERE s.blueprint_id IN ({marks}) AND s.activity_id IN (3, 4) "
                f"ORDER BY s.skill_id", ids):
            act = "TE" if r["activity_id"] == ind_research.ACT_TE else "ME"
            research_skills[r["blueprint_id"]][act].append({
                "skill_id": r["skill_id"], "name": r["type_name"] or str(r["skill_id"]),
                "required": r["level"]})
    finally:
        conn.close()
    prices = _research_prices([m for ms in mats.values() for m, _ in ms])
    out = {}
    for t in ids:
        per, me0, priced = ind_research.me_cost_per_level(mats[t], prices)
        out[t] = {"name": bp_names.get(t) or "?",
                  "product_name": (products.get(t) or {}).get("type_name"),
                  "isk_per_me_level": per if mats[t] else None,
                  "me0_cost": me0, "base_time": times.get(t), "priced": priced,
                  "research_skills": research_skills[t]}
    return out


def do_ind_research(q):
    """Industry → Research: ME/TE jobs in the lab and done, and what each level
    of research is worth (see :func:`ind_research.research_report`)."""
    acct = current_account()
    if not acct:
        return {"error": "not available"}
    jobs = _acct_kv_load(acct, "ind_research_jobs", IND_RESEARCH_JOBS_PATH, {})
    levels = _acct_kv_load(acct, "ind_bp_levels", IND_BP_LEVELS_PATH, {})
    jobs = list(jobs.values()) if isinstance(jobs, dict) else []
    levels = levels if isinstance(levels, dict) else {}
    tids = {j.get("blueprint_type_id") for j in jobs}
    tids |= {it["type_id"] for it in ind_research.owned_items(levels) if it.get("bpo")}
    cid = _ind_target_cid(acct, q)
    with acct.lock:
        needs_skills = cid and cid not in acct.skill_profiles
    if needs_skills:
        _refresh_skill_profile(acct, cid)
    with acct.lock:
        profile = dict(acct.skill_profiles.get(cid) or {}) or None
        character_name = (acct.characters.get(cid) or {}).get("name")
    report = ind_research.research_report(
        jobs, levels, _research_bp_info(tids), _load_tracked_builds(acct), time.time(),
        skill_profile=profile)
    report["levels_known"] = bool(levels)
    report["character_name"] = character_name
    return report


def _account_wallet_tx_expires(acct):
    """Soonest wallet-transactions ``Expires`` epoch across the account's linked
    characters (None if none known). The wallet feed is what a ⏳ settling build
    waits on, so this is the earliest its profit could land."""
    with acct.lock:
        cids = list(acct.characters.keys())
    exps = [e for e in (( _WALLET_TX_HEALTH.get(cid) or {}).get("expires")
                        for cid in cids) if e]
    return min(exps) if exps else None


def _wallet_only_sale_pending(acct, ledger):
    """True iff any linked character's wallet balance recently rose by ISK that
    the ingested transaction feed hasn't itemized — the account-level signal of a
    likely instant-sell (dump) still settling through ESI's laggy feed. See
    :func:`ind_track.wallet_only_sale_pending` for why a dump is invisible per
    build and this is the only real-time evidence it happened.

    ``ledger`` is the account's sell ledger — its fill timestamps are the
    ingested *sell* transactions; that suffices to clear the hint the moment the
    dump's own transaction lands (it then sits in the balance-rise interval). We
    don't have per-character buy timestamps handy, but a *buy* lowers the balance,
    so it can't be mistaken for the balance *rise* this looks for."""
    now = time.time()
    with acct.lock:
        cids = list(acct.characters.keys())
    if not cids:
        return False
    since = now - 6 * 3600      # only need the last few points; keep the query small
    if pg_store.enabled():
        raw = pg_store.wallet_history_query(acct.account_id, since)
        balances = {str(cid): raw.get(cid, []) for cid in cids}
    else:
        store = load_json(WALLET_HISTORY_PATH, {})
        balances = {str(cid): [(ts, bal) for ts, bal in store.get(str(cid), [])
                               if ts >= since]
                    for cid in cids}
    tx_times = [f.get("ts") for fills in (ledger or {}).values() for f in fills]
    return any(ind_track.wallet_only_sale_pending(balances.get(str(cid), []),
                                                  tx_times, now)
               for cid in cids)


_CHAR_DATA_CACHE = {}  # {cid: (timestamp, result)}
_CHAR_DATA_TTL = 120   # seconds
_CHAR_DATA_SIG = {}    # {cid: signature of the last-seen character-owned state}

# Per-character health of the wallet-transactions pull that feeds the sell ledger.
# {cid: {"ok_at": ts|None, "err_at": ts|None, "err": str|None, "count": int|None}}.
# The fetch is best-effort (a failure is swallowed so the rest of the sweep still
# runs), but a *silent* swallow once let the ledger stall for ~17h with sales
# happening and nobody the wiser. This makes the last good/failed pull observable
# (surfaced via /api/char/data) so a stall is visible instead of invisible.
_WALLET_TX_HEALTH = {}


class _CharPubSub:
    """Change + schedule notifier backing the /api/char/stream SSE push.

    Two signals share one Condition:

    * A per-account monotonic version. Whenever a freshly-fetched character bundle
      differs from the last one we saw (wallet / LP / SP / skill queue / jobs /
      own orders), we bump that account's version so the account's browsers re-pull
      /api/char/data. Keyed by the Account object's identity so it works in both
      legacy and multi-user mode without depending on account_id.
    * A global sweep counter, bumped once per background-refresh sweep. Every
      stream wakes on it and re-publishes the (server-defined, shared) next-sync
      time, so all connected clients' countdowns stay in lockstep — the UI only
      ever displays the schedule the server hands it.
    * A per-account *tracker* version, bumped whenever the account's tracked
      builds, sell ledger or listed-unit counts are saved. Build mutations (track,
      archive, delete, …) from another tab/device and background ledger fills
      don't change the character bundle, so without this an open tracker board
      only caught up on a manual reload."""

    def __init__(self):
        self._cond = threading.Condition()
        self._versions = {}   # id(acct) -> int
        self._tracker = {}    # id(acct) -> int (tracked builds / ledger saves)
        self._sweep = 0       # global background-sweep counter

    def version(self, key):
        with self._cond:
            return self._versions.get(key, 0)

    def state(self, key):
        """(account version, global sweep counter) — the pair a stream waits on."""
        with self._cond:
            return self._versions.get(key, 0), self._sweep

    def bump(self, key):
        with self._cond:
            self._versions[key] = self._versions.get(key, 0) + 1
            self._cond.notify_all()

    def tracker_version(self, key):
        with self._cond:
            return self._tracker.get(key, 0)

    def bump_tracker(self, key):
        with self._cond:
            self._tracker[key] = self._tracker.get(key, 0) + 1
            self._cond.notify_all()

    def announce_sweep(self):
        """Signal that a background sweep finished; wake every stream so they
        re-publish the next-sync countdown together."""
        with self._cond:
            self._sweep += 1
            self._cond.notify_all()

    def forget(self, key):
        with self._cond:
            self._versions.pop(key, None)
            self._tracker.pop(key, None)

    def wait(self, key, last_version, last_sweep, timeout, last_tracker=None):
        """Block until this account's version or the global sweep counter differs
        from what the caller last saw (or, when ``last_tracker`` is given, the
        account's tracker version does), or the timeout elapses. Returns the
        current ``(version, sweep)`` either way — read the tracker version with
        ``tracker_version``."""
        deadline = time.time() + timeout
        with self._cond:
            while True:
                ver = self._versions.get(key, 0)
                sweep = self._sweep
                if ver != last_version or sweep != last_sweep:
                    return ver, sweep
                if last_tracker is not None and self._tracker.get(key, 0) != last_tracker:
                    return ver, sweep
                remaining = deadline - time.time()
                if remaining <= 0:
                    return ver, sweep
                self._cond.wait(remaining)


_CHAR_PUBSUB = _CharPubSub()


_TRACKER_DIGESTS = {}           # (id(acct), blob name) -> digest of the last save
_TRACKER_DIGESTS_LOCK = threading.Lock()


def _notify_tracker(acct, name, data):
    """Tell this account's open browsers their tracker data changed on the server
    (see _CharPubSub's tracker version) so the board re-pulls it without a reload.

    Only a save whose content actually differs from the last one notifies: several
    read paths (summary, reconcile) re-save unchanged blobs, and waking the board
    for those would make it re-pull — which re-saves — in a loop."""
    if acct is None:
        return
    try:
        digest = hashlib.sha1(json.dumps(data, sort_keys=True, default=str)
                              .encode()).hexdigest()
    except (TypeError, ValueError):
        digest = None
    key = (id(acct), name)
    with _TRACKER_DIGESTS_LOCK:
        if digest is not None and _TRACKER_DIGESTS.get(key) == digest:
            return
        _TRACKER_DIGESTS[key] = digest
    _CHAR_PUBSUB.bump_tracker(id(acct))


def _forget_tracker_digests(acct):
    """Drop a forgotten account's save digests — id() values get reused, and a
    stale digest would swallow a new account's first change notification."""
    with _TRACKER_DIGESTS_LOCK:
        for key in [k for k in _TRACKER_DIGESTS if k[0] == id(acct)]:
            _TRACKER_DIGESTS.pop(key, None)


def _next_sync_in():
    """Seconds until the next scheduled background refresh — the single, server-
    defined sync cadence every client displays. Falls back to the interval before
    the loop has established a schedule (first 30s after boot)."""
    now = time.time()
    return (_BG_NEXT_SYNC_TS - now if _BG_NEXT_SYNC_TS > now else _BG_REFRESH_INTERVAL)


def _char_data_signature(result):
    """Stable signature of the character-*owned* state that should nudge the UI.

    Deliberately excludes market prices / order ranks so ordinary market movement
    (which changes on every fetch) doesn't spam pushes — only the capsuleer's own
    wallet, loyalty, SP, skill queue, industry jobs and open-order state count."""
    loyalty = sorted((l.get("corp_id"), l.get("loyalty_points"))
                     for l in (result.get("loyalty") or []))
    queue = [(q.get("skill_id"), q.get("finished_level"), q.get("finish_date"))
             for q in (result.get("skillqueue") or [])]
    jobs = sorted((j.get("job_id"), j.get("status"), j.get("end"))
                  for j in (result.get("jobs") or []))
    orders = sorted((o.get("order_id"), o.get("price"), o.get("volume_remain"))
                    for o in (result.get("market_orders") or []))
    return json.dumps([result.get("wallet"), result.get("total_sp"),
                       result.get("unallocated_sp"), loyalty, queue, jobs, orders,
                       result.get("bp_levels")],
                      sort_keys=True, default=str)


def _fetch_one_char_data(acct, cid):
    """Fetch all ESI data for a single character. Returns a dict bundle.
    Results are cached in-memory for _CHAR_DATA_TTL seconds. When the fetched
    state differs from what we last saw, the account's SSE version is bumped so
    open browsers get nudged to re-pull."""
    cached = _CHAR_DATA_CACHE.get(cid)
    if cached and (time.time() - cached[0]) < _CHAR_DATA_TTL:
        return cached[1]
    result = _fetch_one_char_data_uncached(acct, cid)
    _CHAR_DATA_CACHE[cid] = (time.time(), result)
    _record_wallet_snapshot(acct, cid, result.get("wallet"))
    sig = _char_data_signature(result)
    if _CHAR_DATA_SIG.get(cid) != sig:
        _CHAR_DATA_SIG[cid] = sig
        _CHAR_PUBSUB.bump(id(acct))
    return result


def _fetch_one_char_data_uncached(acct, cid):
    """Actually hit ESI for all character data."""
    token = _access_token(acct, cid)
    char_name = acct.characters[cid]["name"]
    _refresh_skill_profile(acct, cid)
    _refresh_char_blueprints(acct, cid)

    wallet = sso_core.fetch_wallet(token, cid, SESSION)
    transactions = []
    try:
        transactions, _tx_meta = sso_core.fetch_wallet_transactions(token, cid, SESSION)
        # ESI's Expires header is the earliest the feed can serve a newer page, so
        # it's exactly "when the next fill could land" — surface it (via the summary)
        # so a ⏳ settling build can show a real countdown instead of a vague "soon".
        _WALLET_TX_HEALTH[cid] = {"ok_at": time.time(), "err_at": None,
                                  "err": None, "count": len(transactions),
                                  "expires": _parse_http_date(_tx_meta.get("expires"))}
    except requests.RequestException as e:
        # Missing wallet scope / auth quirk / transient ESI error — instant-sell
        # accrual sits out this sweep; listed-order tracking is unaffected. Catch
        # the whole RequestException family (not just HTTPError): a Timeout /
        # ConnectionError here would otherwise abort the entire char sweep. NEVER
        # swallow silently — a silent failure once stalled the sell ledger for
        # ~17h. Log the status + body and record the failure so it's observable.
        transactions = []
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None)
        body = ""
        if resp is not None:
            try:
                body = resp.text[:300]
            except Exception:
                body = ""
        print(f"[wallet-tx] fetch failed for {char_name} ({cid}): "
              f"status={status} {type(e).__name__}: {e} {body}", file=sys.stderr)
        prev = _WALLET_TX_HEALTH.get(cid) or {}
        _WALLET_TX_HEALTH[cid] = {"ok_at": prev.get("ok_at"), "err_at": time.time(),
                                  "err": f"{status or type(e).__name__}",
                                  "count": prev.get("count"),
                                  "expires": prev.get("expires")}
    # Broker + relist fees live only in the wallet journal. Best-effort: a missing
    # scope or ESI hiccup just leaves fee tracking where it was.
    try:
        known = {e.get("id") for e in _load_fee_list(
            acct, "ind_broker_fees", IND_BROKER_FEES_PATH)}
        _record_broker_fees(acct, cid, sso_core.fetch_wallet_journal(
            token, cid, SESSION, known_ids=known))
    except Exception as e:
        print(f"[wallet-journal] fetch failed for {char_name} ({cid}): "
              f"{type(e).__name__}: {e}", file=sys.stderr)
    skills = sso_core.fetch_skills(token, cid, SESSION)
    queue = sso_core.fetch_skillqueue(token, cid, SESSION)
    loyalty, loyalty_meta = sso_core.fetch_loyalty_points(token, cid, SESSION)
    # Industry jobs drive the client's build reconcile (a linked job leaving the
    # active list = delivered). A SILENT failure here is dangerous: the character
    # drops out of the combined bundle, its still-active jobs vanish, and every
    # build linked to them can get wrongly stamped "built" (monotonic, permanent).
    # So catch the whole RequestException family, log loudly, and flag the sweep
    # incomplete so the client holds instead of delivering. (This mirrors the
    # wallet-tx guard above — same lesson, higher stakes.)
    jobs, jobs_ok = [], True
    try:
        jobs = sso_core.fetch_industry_jobs(token, cid, SESSION, include_completed=True)
    except requests.RequestException as e:
        jobs_ok = False
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None)
        body = ""
        if resp is not None:
            try:
                body = resp.text[:300]
            except Exception:
                body = ""
        print(f"[industry-jobs] fetch failed for {char_name} ({cid}): "
              f"status={status} {type(e).__name__}: {e} {body}", file=sys.stderr)
    orders, orders_error, orders_meta = [], None, {}
    try:
        orders, orders_meta = sso_core.fetch_market_orders(token, cid, SESSION)
        orders.sort(key=lambda o: o.get("issued") or "", reverse=True)
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else "?"
        orders_error = (f"Couldn't load market orders ({status}). Make sure "
                        "'esi-markets.read_character_orders.v1' is enabled for your "
                        "EVE application at developers.eveonline.com, then log out and "
                        "back in.")

    name_ids = set()
    for j in jobs:
        name_ids.add(j.get("blueprint_type_id"))
        name_ids.add(j.get("product_type_id"))
    for qd in queue:
        name_ids.add(qd.get("skill_id"))
    for o in orders:
        name_ids.add(o.get("type_id"))
    name_ids.discard(None)
    names = resolve_names(list(name_ids), SESSION, CACHE_DIR) if name_ids else {}

    job_facility_ids = {j.get("facility_id") for j in jobs
                        if j.get("status") in ("active", "paused", "ready")}
    job_facility_ids.discard(None)
    station_names = resolve_station_names(list(job_facility_ids), SESSION, CACHE_DIR,
                                          token=token)

    runs_tracked = _track_delivered_jobs(acct, cid, jobs, names)
    if jobs_ok:
        _record_research_jobs(acct, cid, char_name, jobs, names, station_names)

    activity_label = {1: "Manufacturing",
                      3: "TE Research",
                      4: "ME Research",
                      5: "Copying",
                      7: "Reverse Engineering",
                      8: "Invention",
                      9: "Reactions",
                      11: "Reactions"}
    out_jobs = []
    for j in jobs:
        if j.get("status") not in ("active", "paused", "ready"):
            continue
        act = j.get("activity_id")
        out_jobs.append({
            "job_id": j.get("job_id"),
            "activity": activity_label.get(act, f"Activity {act}"),
            "activity_id": act,
            "blueprint_type_id": j.get("blueprint_type_id"),
            "blueprint_name": names.get(j.get("blueprint_type_id"), "?"),
            "product_type_id": j.get("product_type_id"),
            "product_name": names.get(j.get("product_type_id"), "?"),
            "runs": j.get("runs"),
            "status": j.get("status"),
            "start": j.get("start_date"),
            "end": j.get("end_date"),
            "location": station_names.get(j.get("facility_id"), "Structure"),
            "character_name": char_name,
            "character_id": cid,
        })
    out_jobs.sort(key=lambda x: x.get("end") or "")

    loyalty_out = []
    for lp in loyalty:
        cid_lp = lp.get("corporation_id")
        loyalty_out.append({
            "corp_id": cid_lp,
            "corp_name": resolve_corp_name(cid_lp, SESSION) if cid_lp else "?",
            "loyalty_points": lp.get("loyalty_points", 0),
        })
    loyalty_out.sort(key=lambda x: -(x.get("loyalty_points") or 0))

    queue_out = []
    for qd in queue:
        queue_out.append({
            "skill_id": qd.get("skill_id"),
            "skill_name": names.get(qd.get("skill_id"), "?"),
            "finished_level": qd.get("finished_level"),
            "finish_date": qd.get("finish_date"),
            "character_name": char_name,
            "character_id": cid,
        })

    order_prices = (fetch_prices({o["type_id"] for o in orders if o.get("type_id")}, SESSION)
                    if orders else {})

    orders_out = []
    for o in orders:
        rank = None
        loc = o.get("location_id")
        region_id = (TRADE_HUBS.get(loc, {}).get("region_id")
                    or resolve_station_region(loc, SESSION, CACHE_DIR)) if loc else None
        if region_id:
            try:
                rank = fetch_order_rank(
                    o.get("type_id"), "buy" if o.get("is_buy_order") else "sell",
                    o.get("order_id"), SESSION, loc, region_id)
            except requests.RequestException:
                rank = None
        orders_out.append({
            "order_id": o.get("order_id"),
            "is_buy_order": bool(o.get("is_buy_order")),
            "type_id": o.get("type_id"),
            "type_name": names.get(o.get("type_id"), "?"),
            "price": o.get("price"),
            # The order's real market. The tracker's decider fetches its sell book
            # at the build snapshot's hub (clamped to Jita for non-hubs); if you
            # list somewhere else, that hub's queue is phantom competitors. Exposing
            # location_id lets the client reconcile "behind N units" against the
            # authoritative is_best/queue_rank computed here at loc.
            "location_id": loc,
            "market_sell": order_prices.get(o.get("type_id"), {}).get("sell_min"),
            "volume_remain": o.get("volume_remain"),
            "volume_total": o.get("volume_total"),
            "issued": o.get("issued"),
            "duration": o.get("duration"),
            "is_best": rank["is_best"] if rank else None,
            "queue_rank": rank["rank"] if rank else None,
            "queue_total": rank["total"] if rank else None,
            "character_name": char_name,
            "character_id": cid,
        })

    last_sales = {}
    if not orders_error:
        order_events, last_sales = _track_order_changes(acct, cid, orders_out, names)
        # Record this character's open sell-order volume by product so the
        # tracker can derive the listed/unlisted split (no order↔build linking).
        try:
            _record_listed_units(acct, cid, orders_out)
        except Exception:
            pass
        # Remember each list / relist (an order's ``issued`` moves on modify) so
        # the journal's broker-fee rows can be matched to a product.
        try:
            _record_order_issues(acct, cid, orders_out)
        except Exception:
            pass
        # Accrue the PHYSICALLY-observed sell units (order-diff) into the observed
        # ledger — the real-time unit stream that drives sold/held/stage without
        # waiting on the laggy wallet-transactions feed. Deduped by event id, so
        # replaying the active-events list every sweep never double-books.
        try:
            _reconcile_observed_ledger(acct, order_events)
        except Exception:
            pass
    # All sale money — listed and instant alike — comes from the wallet, deduped
    # by transaction_id into the per-product sell ledger. Realized profit and
    # stages are recomputed from that ledger + the build lots on read, so there's
    # no per-build sell state to drift and re-pricing/cancelling an order can't
    # fabricate or lose a sale.
    if transactions:
        try:
            _reconcile_sell_ledger(acct, transactions)
        except Exception:
            pass
    for o in orders_out:
        sale = last_sales.get(str(o.get("order_id")))
        if sale:
            o["last_sale_ts"] = sale["ts"]
            o["last_sale_qty"] = sale["sold"]

    with acct.lock:
        skill_profile = acct.skill_profiles.get(cid, {})
        bp_levels = dict(acct.bp_me_tes.get(cid, {}))
    accounting_lvl = skill_profile.get(16622, 0)
    broker_rel_lvl = skill_profile.get(3446, 0)

    return {
        "name": char_name,
        "character_id": cid,
        "bp_levels": bp_levels,
        "wallet": wallet,
        "total_sp": skills.get("total_sp"),
        "unallocated_sp": skills.get("unallocated_sp"),
        "skillqueue": queue_out,
        "loyalty": loyalty_out,
        "loyalty_last_modified": loyalty_meta.get("last_modified"),
        "loyalty_expires": loyalty_meta.get("expires"),
        "jobs": out_jobs,
        # Whether this character's industry-jobs fetch succeeded. Feeds the
        # combined bundle's jobs_complete flag so the client won't treat a job
        # missing due to a failed fetch as "delivered".
        "jobs_ok": jobs_ok,
        "runs_tracked": runs_tracked,
        "market_orders": orders_out,
        "market_orders_error": orders_error,
        "market_orders_expires": orders_meta.get("expires"),
        "accounting_level": accounting_lvl,
        "broker_relations_level": broker_rel_lvl,
        # Wallet-transaction pull health — lets the UI flag a stalled sell ledger
        # (sales stop being ingested) instead of silently showing "0 sold".
        "wallet_tx_health": _WALLET_TX_HEALTH.get(cid),
    }


def do_char_data(q):
    """Fetch data for all linked characters and return a combined bundle."""
    acct = require_account()
    forced = bool(q.get("refresh"))
    if forced:
        with acct.lock:
            for cid in list(acct.characters.keys()):
                _CHAR_DATA_CACHE.pop(cid, None)
    with acct.lock:
        char_ids = list(acct.characters.keys())
        active_char_id = acct.active_char_id
    results = {}

    dropped_chars = []          # chars whose whole fetch threw (jobs missing entirely)
    if len(char_ids) == 1:
        cid = char_ids[0]
        results[cid] = _fetch_one_char_data(acct, cid)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(char_ids)) as pool:
            futures = {pool.submit(_fetch_one_char_data, acct, cid): cid for cid in char_ids}
            for f in concurrent.futures.as_completed(futures):
                cid = futures[f]
                try:
                    results[cid] = f.result()
                except Exception as e:
                    # A whole-character fetch failure drops that char's jobs from
                    # the combined bundle. Never let that read as "no jobs" — log
                    # it and flag the sweep incomplete (jobs_complete below) so the
                    # client holds instead of wrongly marking builds delivered.
                    dropped_chars.append(cid)
                    print(f"[char-data] fetch failed for {cid}: "
                          f"{type(e).__name__}: {e}", file=sys.stderr)

    combined_wallet = sum(r.get("wallet") or 0 for r in results.values())
    combined_jobs = []
    combined_orders = []
    combined_queue = []
    combined_runs = {"total_runs": 0, "total_jobs": 0, "by_product": {}}
    combined_orders_expires = None
    for r in results.values():
        combined_jobs.extend(r.get("jobs", []))
        combined_orders.extend(r.get("market_orders", []))
        combined_queue.extend(r.get("skillqueue", []))
        rt = r.get("runs_tracked") or {}
        combined_runs["total_runs"] += rt.get("total_runs", 0)
        combined_runs["total_jobs"] += rt.get("total_jobs", 0)
        # Merge each character's per-product breakdown so the combined bundle's
        # by_product (what the client actually renders) isn't left empty.
        for pid, prod in (rt.get("by_product") or {}).items():
            agg = combined_runs["by_product"].setdefault(
                pid, {"name": prod.get("name", "?"), "runs": 0, "jobs": 0})
            agg["runs"] += prod.get("runs", 0)
            agg["jobs"] += prod.get("jobs", 0)
            if agg.get("name", "?") == "?" and prod.get("name"):
                agg["name"] = prod["name"]
        exp = r.get("market_orders_expires")
        if exp and (combined_orders_expires is None or exp > combined_orders_expires):
            combined_orders_expires = exp
    combined_jobs.sort(key=lambda x: x.get("end") or "")
    combined_orders.sort(key=lambda o: o.get("issued") or "", reverse=True)

    # jobs_complete: every linked character's industry-jobs actually loaded this
    # sweep. False if any character was dropped wholesale (dropped_chars) OR
    # reported its jobs fetch failed (jobs_ok=False). The client refuses to mark
    # a build delivered when this is False — a job missing from an incomplete
    # sweep is "unknown", not "finished".
    jobs_complete = (not dropped_chars
                     and all(r.get("jobs_ok", True) for r in results.values()))
    if not jobs_complete:
        print(f"[char-data] jobs incomplete this sweep (dropped={dropped_chars}, "
              f"jobs_ok={[ (r.get('character_id'), r.get('jobs_ok', True)) for r in results.values() ]}) "
              "— client will hold build reconcile", file=sys.stderr)

    active_data = results.get(active_char_id) or next(iter(results.values()), {})

    # A manual force-sync just re-fetched everything, so push the next background
    # sweep out to a full interval and reset the shared countdown — every client
    # (including this one, via next_sync_in below) then shows a fresh 5:00 rather
    # than whatever was left on the old timer.
    if forced:
        _reschedule_bg_sync()

    # Time until the next server-side background refresh — the authoritative sync
    # cadence, so every browser's countdown agrees and a page reload shows the
    # real remaining time instead of a fresh 5:00.
    next_sync_in = _next_sync_in()

    return {
        "characters": [results[cid] for cid in char_ids if cid in results],
        "combined_wallet": combined_wallet,
        "combined_jobs": combined_jobs,
        "combined_orders": combined_orders,
        "combined_queue": combined_queue,
        "combined_runs_tracked": combined_runs,
        "active_char_id": active_char_id,
        "name": active_data.get("name"),
        "character_id": active_data.get("character_id"),
        "wallet": active_data.get("wallet"),
        "total_sp": active_data.get("total_sp"),
        "unallocated_sp": active_data.get("unallocated_sp"),
        "skillqueue": active_data.get("skillqueue", []),
        "loyalty": active_data.get("loyalty", []),
        "loyalty_last_modified": active_data.get("loyalty_last_modified"),
        "loyalty_expires": active_data.get("loyalty_expires"),
        "jobs": combined_jobs,
        # False when any character's jobs failed to load — the client then holds
        # build reconcile rather than treating missing jobs as delivered.
        "jobs_complete": jobs_complete,
        "runs_tracked": combined_runs,
        "market_orders": combined_orders,
        "market_orders_error": active_data.get("market_orders_error"),
        "market_orders_expires": combined_orders_expires,
        "accounting_level": active_data.get("accounting_level", 0),
        "broker_relations_level": active_data.get("broker_relations_level", 0),
        "order_events": _get_order_events(acct),
        "next_sync_in": next_sync_in,
    }


def _downsample(series, max_points=500):
    """Reduce a [(ts, balance), ...] list to at most max_points via averaging."""
    if len(series) <= max_points:
        return series
    bucket_size = len(series) / max_points
    result = []
    i = 0.0
    while int(i) < len(series):
        end = min(int(i + bucket_size), len(series))
        chunk = series[int(i):end]
        avg_ts = sum(p[0] for p in chunk) / len(chunk)
        avg_bal = sum(p[1] for p in chunk) / len(chunk)
        result.append([avg_ts, avg_bal])
        i += bucket_size
    return result


def _resample_hourly(series):
    """Collapse a [(ts, balance), ...] list to one point per clock hour.

    Each bucket is timestamped exactly on the hour boundary (:00, UTC) so the
    chart's x-axis lands on precise hours rather than wherever a snapshot
    happened to be taken. The balance for a bucket is the last (most recent)
    reading within that hour — a wallet balance is a running total, so the
    latest value best represents "the balance at that hour", not an average."""
    buckets = {}
    for pt in series:
        hour_start = (int(pt[0]) // 3600) * 3600
        # Keep the most recent reading in the hour (series may be unsorted).
        prev = buckets.get(hour_start)
        if prev is None or pt[0] >= prev[0]:
            buckets[hour_start] = pt
    return [[hour_start, buckets[hour_start][1]] for hour_start in sorted(buckets)]


def do_wallet_history(q):
    """Return wallet balance time-series for all characters."""
    acct = require_account()
    days = min(int(q.get("days", ["30"])[0] or 30), 365)
    since_ts = time.time() - days * 86400

    with acct.lock:
        char_ids = list(acct.characters.keys())
        char_names = {cid: acct.characters[cid].get("name", "?")
                      for cid in char_ids}

    if pg_store.enabled():
        raw = pg_store.wallet_history_query(acct.account_id, since_ts)
    else:
        store = load_json(WALLET_HISTORY_PATH, {})
        raw = {}
        for cid in char_ids:
            pts = store.get(str(cid), [])
            filtered = [(ts, bal) for ts, bal in pts if ts >= since_ts]
            if filtered:
                raw[cid] = filtered

    series = {}
    for cid in char_ids:
        pts = raw.get(cid, [])
        if pts:
            series[str(cid)] = {
                "name": char_names.get(cid, "?"),
                "data": _resample_hourly(pts),
            }

    return {"series": series}


# ── Exploration journal (live location tracking + session history) ───────────
# The exploration journal is a per-character list of sessions (trips). One session
# is "live" at a time; the rest are history. While a session is active the
# background poll loop samples the character's ESI location every few seconds and
# appends a trail entry whenever the solar system changes. Trail rows carry an
# optional "scanned here" flag; the session as a whole carries an optional cargo
# value and freeform notes. Live-session state machine:
#
#   stopped  no live session for this character; the loop ignores it.
#   active   running + pilot online; location sampled every _LOCATION_POLL_INTERVAL.
#   paused   user paused, OR auto-paused after the pilot was offline through the
#            grace window. The loop keeps re-checking online status so an
#            auto-paused run resumes itself when the pilot returns; a user pause
#            stays put until Resume.
#
# Only "Stop & Finish" closes a run — it stamps the session's ended_at and the
# session drops into history. A logout leaves the run open indefinitely so a roam
# can span a break. Live state is persisted per-account (survives a restart; an
# active session rehydrates as paused/auto until the loop re-confirms online).
# The durable session record (name/started/ended/notes/cargo) lives in
# mono_exploration_sessions (Postgres) or the local sessions JSON.

_LOCATION_POLL_INTERVAL = 7      # seconds between location samples (ESI caches ~5s)
_ONLINE_RECHECK_INTERVAL = 60    # ESI online cache window — no point checking faster
# ESI's online flag is cached ~60s and lags a fresh login, so a single "offline"
# reading right after Start/Resume (or a transient hiccup) is not a real logout.
# Only auto-pause once a character has read offline continuously for longer than
# this grace window; until then an active session stays "live (waiting for pilot)".
_ONLINE_OFFLINE_GRACE = 150      # seconds of sustained offline before auto-pause

_TRACK_LOCK = threading.RLock()
_TRACK_SESSIONS = {}             # cid -> session dict (see state machine above)
_TRACK_LOADED_ACCTS = set()      # account_ids whose sessions are hydrated in-memory
_TRACK_SYSTEM_CACHE = {}         # system_id -> {name, sec} (never changes)
_TRACK_REGION_CACHE = {}         # system_id -> {region_id, region, constellation} (never changes)
_TRACK_REGION_PATH = CACHE_DIR / "system_regions.json"  # persistent system→region map
_TRACK_REGION_LOCK = threading.Lock()
_TRAIL_RECORD_LOCK = threading.Lock()


# ── exploration journal (extracted to exploration.py) ─────────────────────────
# The feature's functions live in ``exploration``; its state/constants above stay
# here so the module namespace tests monkeypatch is unchanged. The module resolves
# all shared state/services and its own siblings through the host we bind here, so
# ``lp_web.<name>`` (and host-level monkeypatches of it) keep working. We bind a
# thin proxy over this module's globals() rather than the module object, because
# the test-suite loads lp-web.py under several names (and via module_from_spec,
# which never registers it in sys.modules) — but globals() is always this exact
# namespace, and ``setattr(module, …)`` writes straight into it.
class _HostProxy:
    """Attribute access that reads this module's live globals, so every lookup
    (and every monkeypatch of a host attribute) resolves against one namespace."""
    def __init__(self, g):
        object.__setattr__(self, "_g", g)

    def __getattr__(self, name):
        try:
            return self._g[name]
        except KeyError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        self._g[name] = value


import exploration as _exploration
_EXPLORATION = _exploration.bind(_HostProxy(globals()))
for _name in _exploration.EXPORTS:
    globals()[_name] = getattr(_EXPLORATION, _name)
del _name


# ── mining tracker (pure logic in mining.py) ──────────────────────────────────
# The ledger itself is one durable blob per account (mono_kv
# "mining_ledger:<aid>"), rewritten only when a quantity actually grows. The
# "last snapshot seen" per character moves every ~10 minutes even when nobody is
# mining, so it lives in its own tiny blob ("mining_state:<aid>") to keep those
# frequent writes small. Timing mining depends on it: see mining.py.
MINING_LEDGER_PATH = CACHE_DIR / "mining_ledger.json"
MINING_STATE_PATH = CACHE_DIR / "mining_state.json"
MINING_POLL_INTERVAL = 60        # loop tick; ESI's Expires gates the real fetches
MINING_PRICE_TTL = 600
_MINING_LOCKS: dict = {}
_MINING_LOCKS_GUARD = threading.Lock()
_MINING_NEXT_FETCH: dict = {}    # cid -> epoch ESI's cache can next hold new data
_MINING_HEALTH: dict = {}        # cid -> {ok_at, err_at, err, last_modified, expires}
_MINING_PRICES: dict = {}        # station_id -> (fetched_at, {type_id: entry})
_MINING_PRICES_LOCK = threading.Lock()
_MINING_DAYS = {"7": 7, "30": 30, "90": 90, "365": 365, "all": None}
_ASSETS_SCOPE = "esi-assets.read_assets.v1"
_MINING_ASSETS: dict = {}        # cid -> {expires, last_modified, assets, err}


def _mining_lock(acct):
    with _MINING_LOCKS_GUARD:
        return _MINING_LOCKS.setdefault(_acct_id(acct), threading.Lock())


def _load_mining_ledger(acct):
    ledger = mining.normalize_ledger(
        _acct_kv_load(acct, "mining_ledger", MINING_LEDGER_PATH, None))
    state = _acct_kv_load(acct, "mining_state", MINING_STATE_PATH, None) or {}
    for cid_s, last_obs in state.items():
        ch = ledger["chars"].setdefault(cid_s, {"rows": {}, "last_obs": None})
        if last_obs and (ch.get("last_obs") or 0) < last_obs:
            ch["last_obs"] = last_obs
    return ledger


def _save_mining_state(acct, ledger):
    _acct_kv_save(acct, "mining_state", MINING_STATE_PATH,
                  {cid_s: ch.get("last_obs") for cid_s, ch in ledger["chars"].items()})


def _char_has_mining_scope(char):
    return sso_core.MINING_SCOPE in ((char or {}).get("scopes") or [])


def _poll_mining_char(acct, cid, force=False):
    """Fetch one character's mining ledger and fold it in. Skipped while ESI's
    cache can't hold anything newer (unless force). Returns the rows changed."""
    now = time.time()
    if not force and now < _MINING_NEXT_FETCH.get(cid, 0):
        return 0
    with acct.lock:
        char = acct.characters.get(cid)
        name = (char or {}).get("name")
    if not _char_has_mining_scope(char):
        return 0
    try:
        rows, last_modified, expires = sso_core.fetch_mining_ledger(
            _access_token(acct, cid), cid, SESSION)
    except (LPError, requests.RequestException) as e:
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None)
        print(f"[mining] ledger fetch failed for {name} ({cid}): "
              f"status={status} {type(e).__name__}: {e}", file=sys.stderr)
        _MINING_HEALTH[cid] = {**(_MINING_HEALTH.get(cid) or {}),
                               "err_at": now, "err": str(status or type(e).__name__)}
        _MINING_NEXT_FETCH[cid] = now + 300   # back off a little before retrying
        return 0
    _MINING_NEXT_FETCH[cid] = ((expires + 5) if expires and expires > now
                               else now + mining.WINDOW_SECS)
    _MINING_HEALTH[cid] = {"ok_at": now, "err_at": None, "err": None,
                           "last_modified": last_modified, "expires": expires}
    with _mining_lock(acct):
        ledger = _load_mining_ledger(acct)
        prev = (ledger["chars"].get(str(cid)) or {}).get("last_obs")
        changed, _ticks = mining.ingest(ledger, cid, rows, last_modified or now)
        ch = ledger["chars"][str(cid)]
        if name and ch.get("name") != name:
            ch["name"] = name
            changed = changed or 1
        if changed or prev is None:
            _acct_kv_save(acct, "mining_ledger", MINING_LEDGER_PATH, ledger)
        if ch.get("last_obs") != prev:
            _save_mining_state(acct, ledger)
    if changed:
        _CHAR_PUBSUB.bump(id(acct))
    return changed


def _poll_mining_account(acct, force=False):
    with acct.lock:
        cids = [cid for cid, c in acct.characters.items() if _char_has_mining_scope(c)]
    for cid in cids:
        try:
            _poll_mining_char(acct, cid, force=force)
        except Exception as e:  # noqa: BLE001 — never let one char stop the sweep
            print(f"[mining] poll error for {cid}: {type(e).__name__}: {e}", file=sys.stderr)


def _hydrate_mining_accounts():
    """Load every account that has a mining ledger, so its ledger keeps being
    polled (and its mining timed) after a restart, even before its owner opens
    the app. Without this, every deploy would leave a gap in the timing."""
    if not pg_store.enabled():
        return
    try:
        keys = pg_store.kv_keys_with_prefix("mining_ledger:")
    except Exception as e:  # noqa: BLE001
        print(f"[mining] could not list ledgers: {type(e).__name__}: {e}", file=sys.stderr)
        return
    for key in keys:
        try:
            _get_account_by_id(int(key.split(":", 1)[1]))
        except Exception:  # noqa: BLE001
            pass


def _bg_mining_poll_loop():
    """Poll every scoped character's mining ledger as soon as ESI can serve a
    new snapshot. Separate from the 5-min char sweep: tight, regular snapshots
    are what make the mining time measurable."""
    time.sleep(15)
    _hydrate_mining_accounts()
    while True:
        try:
            for acct in _snapshot_accounts():
                _poll_mining_account(acct)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(MINING_POLL_INTERVAL)


def _mining_prices(type_ids, station_id=JITA_STATION_ID):
    """{type_id: ISK/unit}: the hub's lowest sell order (what you'd list at),
    falling back to the highest buy order when nobody is selling."""
    now = time.time()
    with _MINING_PRICES_LOCK:
        fetched_at, cache = _MINING_PRICES.get(station_id, (0, {}))
    missing = [t for t in type_ids if t not in cache]
    if missing or now - fetched_at > MINING_PRICE_TTL:
        try:
            fresh = fetch_prices(sorted(set(type_ids) | set(cache)), SESSION, station_id)
            cache = {**cache, **fresh}
            with _MINING_PRICES_LOCK:
                _MINING_PRICES[station_id] = (now, cache)
        except requests.RequestException as e:
            print(f"[mining] price fetch failed: {type(e).__name__}: {e}", file=sys.stderr)
    out = {}
    for t in type_ids:
        e = cache.get(t) or {}
        out[t] = e.get("sell_min") or e.get("buy_max")
    return out


def _mining_assets(acct, cid):
    """One character's assets, cached until ESI's own cache expires (~1h). Only
    the Mining tab asks, and only when opened, so this stays cheap. Returns the
    cache entry ({assets, last_modified, err}) or None without the scope."""
    with acct.lock:
        char = acct.characters.get(cid)
    if _ASSETS_SCOPE not in ((char or {}).get("scopes") or []):
        return None
    now = time.time()
    entry = _MINING_ASSETS.get(cid)
    if entry and now < entry.get("expires", 0):
        return entry
    try:
        assets, last_modified, expires = sso_core.fetch_assets(
            _access_token(acct, cid), cid, SESSION)
        entry = {"assets": assets, "last_modified": last_modified, "err": None,
                 "expires": expires if expires and expires > now else now + 600}
    except (LPError, requests.RequestException) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        print(f"[mining] assets fetch failed for {cid}: status={status} "
              f"{type(e).__name__}: {e}", file=sys.stderr)
        # Keep serving the last good copy; retry in a few minutes.
        entry = {**(entry or {"assets": None, "last_modified": None}),
                 "err": str(status or type(e).__name__), "expires": now + 300}
    _MINING_ASSETS[cid] = entry
    return entry


def _mining_holdings(acct, chars, type_ids, types, prices, system_names):
    """(holdings_by_type or None, locations rows, per-char asset status). None
    when no character's assets could be read, so the breakdown can say the
    unsold part isn't split rather than claim it's all "other"."""
    items, status, tokens, known = [], {}, {}, False
    for c in chars:
        cid = c["character_id"]
        entry = _mining_assets(acct, cid)
        if entry is None:
            status[cid] = {"has_scope": False}
            continue
        status[cid] = {"has_scope": True, "as_of": entry.get("last_modified"),
                       "err": entry.get("err")}
        if entry.get("assets") is None:
            continue
        known = True
        items.extend(mining.holdings_from_assets(entry["assets"], type_ids, cid))
        try:
            tokens[cid] = _access_token(acct, cid)
        except (LPError, requests.RequestException):
            pass
    rows = mining.locations(items, types, prices)
    # Names: stations/structures (structures need a token with docking access,
    # so try each row's own character), systems for undocked ships, ship types.
    by_cid = {}
    for r in rows:
        if r["loc_kind"] in ("station", "structure") and r["loc_id"]:
            by_cid.setdefault(r["cid"], set()).add(r["loc_id"])
    loc_names = {}
    for cid, ids in by_cid.items():
        try:
            loc_names.update(resolve_station_names(sorted(ids), SESSION, CACHE_DIR,
                                                   token=tokens.get(cid)))
        except requests.RequestException:
            pass
    ship_ids = {r["ship_type_id"] for r in rows if r.get("ship_type_id")}
    try:
        ship_names = resolve_names(sorted(ship_ids), SESSION, CACHE_DIR) if ship_ids else {}
    except requests.RequestException:
        ship_names = {}
    names = {c["character_id"]: c["name"] for c in chars}
    for r in rows:
        if r["loc_kind"] == "space":
            sid = r["loc_id"]
            if sid not in system_names:
                try:
                    info = arb_core.resolve_system(sid, _TRACK_SYSTEM_CACHE, SESSION)
                except requests.RequestException:
                    info = None
                system_names[sid] = (info or {}).get("name") or str(sid)
            r["place"] = system_names[sid]
        else:
            r["place"] = loc_names.get(r["loc_id"]) or (
                "Unknown structure" if r["loc_kind"] == "structure" else str(r["loc_id"]))
        r["ship_name"] = ship_names.get(r.get("ship_type_id")) if r.get("ship_type_id") else None
        r["character_names"] = [names.get(x, str(x)) for x in r.pop("cids")]
        r.pop("cid", None)
    return (mining.holdings_by_type(items) if known else None), rows, status


# ── Mining losses: what your killmails say was destroyed or dropped ──────────
# zKillboard lists each character's losses (public, no extra SSO scope); ESI's
# public /killmails/{id}/{hash}/ gives the wreck's contents. Killmails never
# change, so each is fetched once and kept in "mining_losses:<aid>".
MINING_LOSSES_PATH = CACHE_DIR / "mining_losses.json"
MINING_LOSSES_TTL = 1800         # re-ask zKillboard about once per 30 minutes
MINING_LOSSES_MAX_FETCH = 25     # killmails fetched per request, newest first
# Public killmail reads name the app only (no personal contact details).
KILLMAIL_HEADERS = {"User-Agent": "eve-market-tools (mining losses)",
                    "Accept": "application/json"}


def _zkill_char_losses(cid):
    """[(killmail_id, hash, values)] newest first, from zKillboard. values is
    zKillboard's ISK estimate: {"ship": hull + fitted modules (its fittedValue),
    "total": everything in the wreck, cargo included}. Raises on failure."""
    wait = MINING_ZKILL_SPACING - (time.time() - _SITES["zkill_last"])
    if wait > 0:
        time.sleep(wait)
    _SITES["zkill_last"] = time.time()
    r = SESSION.get(f"https://zkillboard.com/api/losses/characterID/{int(cid)}/",
                    headers=ZKILL_HEADERS, timeout=15)
    r.raise_for_status()
    out = []
    for km in r.json() or []:
        if isinstance(km, dict) and km.get("killmail_id") and (km.get("zkb") or {}).get("hash"):
            zkb = km["zkb"]
            out.append((int(km["killmail_id"]), zkb["hash"],
                        {"ship": zkb.get("fittedValue"), "total": zkb.get("totalValue")}))
    out.sort(key=lambda x: -x[0])     # killmail ids grow with time
    return out


def _fetch_killmail(kid, khash):
    r = SESSION.get(f"{ESI}/killmails/{int(kid)}/{khash}/", headers=KILLMAIL_HEADERS,
                    timeout=15)
    r.raise_for_status()
    return r.json()


def _mining_losses(acct, chars, ledger):
    """([slim killmail] since mining began, {cid: status}). The list is None when
    no character's losses could be checked, so the flow doesn't claim "no losses"
    without having looked."""
    first = mining.first_mined_ts(ledger)
    store = _acct_kv_load(acct, "mining_losses", MINING_LOSSES_PATH, None) or {}
    store.setdefault("chars", {})
    store.setdefault("kills", {})
    cids = [c["character_id"] for c in chars]
    now, changed, status = time.time(), False, {}
    for cid in cids:
        st = store["chars"].get(str(cid)) or {}
        if now - (st.get("at") or 0) > MINING_LOSSES_TTL and first is not None:
            try:
                fetched = 0
                for kid, h, *zv in _zkill_char_losses(cid):
                    known = store["kills"].get(str(kid))
                    if known is None:
                        if fetched >= MINING_LOSSES_MAX_FETCH:
                            break      # the rest next time
                        raw = _fetch_killmail(kid, h)
                        fetched += 1
                        known = mining.slim_killmail(raw, cids) or {
                            "id": kid, "ts": mining._ts_of(raw.get("killmail_time")),
                            "items": {}}
                        store["kills"][str(kid)] = known
                        changed = True
                    # zKillboard's value of the ship (and of the whole wreck);
                    # also fills in kills stored before values were kept.
                    vals = (zv[0] if zv else None) or {}
                    for key, v in (("ship_isk", vals.get("ship")),
                                   ("total_isk", vals.get("total"))):
                        if v is not None and known.get(key) != v:
                            known[key] = v
                            changed = True
                    if known.get("ts") is not None and known["ts"] < first:
                        break          # everything older predates your mining
                st = {"at": now, "err": None, "ok": True}
            except (requests.RequestException, ValueError) as e:
                print(f"[mining] losses check failed for {cid}: {type(e).__name__}: {e}",
                      file=sys.stderr)
                # Back off ~5 minutes; keep whatever was learned before.
                st = {**st, "at": now - MINING_LOSSES_TTL + 300,
                      "err": str(getattr(getattr(e, "response", None), "status_code", None)
                                 or type(e).__name__)}
            store["chars"][str(cid)] = st
            changed = True
        status[cid] = {"checked": bool(st.get("ok")), "err": st.get("err")}
    if changed:
        _acct_kv_save(acct, "mining_losses", MINING_LOSSES_PATH, store)
    if not any(v["checked"] for v in status.values()):
        return None, status
    mine = {int(c) for c in cids}
    losses = [k for k in store["kills"].values()
              if k.get("cid") in mine and k.get("items")
              and (first is None or (k.get("ts") or 0) >= first)]
    return losses, status


def _mining_name_kills(flow, system_names):
    """Ship and system names for the kills listed under "Where it went"."""
    kills = flow.get("kills") or []
    ships = {k["ship"] for k in kills if k.get("ship")}
    try:
        ship_names = resolve_names(sorted(ships), SESSION, CACHE_DIR) if ships else {}
    except requests.RequestException:
        ship_names = {}
    for k in kills:
        sid = k.get("sys")
        if sid and sid not in system_names:
            try:
                info = arb_core.resolve_system(sid, _TRACK_SYSTEM_CACHE, SESSION)
            except requests.RequestException:
                info = None
            system_names[sid] = (info or {}).get("name") or str(sid)
        k["system_name"] = system_names.get(sid) if sid else None
        k["ship_name"] = ship_names.get(k.get("ship")) if k.get("ship") else None


def _mining_liquidity(type_ids, flow):
    """{str(type_id): {daily_volume, tradeability, stock_days}} at Jita.

    daily_volume: mean units traded per day (30-day history, cached ~12h).
    tradeability: the planner's 0–100 score, but with the "fully tradeable" bar
    raised to what you still have to sell (listed + in your assets) when that's more than
    the default. Ore trades millions a day, so against the default bar every ore
    scores 100; against your stock, 100 means the market moves all of it daily.
    stock_days: how many days of the market's volume your unsold stock is."""
    if not type_ids:
        return {}
    try:
        vols = fetch_history_volumes(sorted(type_ids), TRADE_HUBS[JITA_STATION_ID]["region_id"],
                                     SESSION, CACHE_DIR)
    except requests.RequestException as e:
        print(f"[mining] history volumes failed: {type(e).__name__}: {e}", file=sys.stderr)
        vols = {}
    to_sell = {r["type_id"]: r.get("to_sell_units", (r.get("listed_units") or 0)
                                    + (r.get("unsold_units") or 0))
               for r in (flow or {}).get("types", [])}
    out = {}
    for tid in type_ids:
        dv = vols.get(tid)
        stock = to_sell.get(tid, 0)
        out[str(tid)] = {
            "daily_volume": dv,
            "tradeability": ind_core.tradeability(
                dv, full=max(ind_core.TRADEABILITY_FULL, float(stock))),
            "stock_days": (stock / dv) if (dv and stock) else None,
        }
    return out


# ── Mining location finder ───────────────────────────────────────────────────
# Map from the SDE (cached a month), ESI's public kill/jump counts sampled every
# hour into a 7-day window, and zKillboard's mining-ship losses per region (1h
# cache). All global (not account data); only your ledger evidence and pace are
# per account.
MINING_SYSSTATS_PATH = CACHE_DIR / "mining_sysstats.json"
MINING_ZKILL_PATH = CACHE_DIR / "mining_zkill.json"
MINING_SYSSTATS_INTERVAL = 600
MINING_ZKILL_TTL = 3600
MINING_ZKILL_SPACING = 1.1       # seconds between zKillboard requests
MINING_FW_TTL = 6 * 3600
# zKillboard asks for a descriptive User-Agent; this one names the app only.
ZKILL_HEADERS = {"User-Agent": f"eve-market-tools/{__version__} (mining location finder)",
                 "Accept-Encoding": "gzip"}
_SITES_LOCK = threading.Lock()
_SITES = {"world": None, "reach": None, "fw": (0.0, frozenset()), "stats": None,
          "zkill": None, "zkill_queue": [], "zkill_thread": None, "zkill_last": 0.0}


def _glob_kv_load(key, path, default):
    if pg_store.enabled():
        return pg_store.kv_get(key, default)
    return load_json(path, default)


def _glob_kv_save(key, path, data):
    if pg_store.enabled():
        pg_store.kv_set(key, data)
    else:
        save_json(path, data)


def _sites_world():
    with _SITES_LOCK:
        if _SITES["world"] is not None:
            return _SITES["world"]
    world = mining_sites.load_map(
        CACHE_DIR, lambda name: ind_core._stream_csv_rows(SESSION, name))
    reach = frozenset(mining_sites.bfs(world["adj"], mining_sites.JITA_SYSTEM_ID,
                                       mining_sites.MAX_JUMPS + 1))
    with _SITES_LOCK:
        _SITES["world"], _SITES["reach"] = world, reach
    return world


def _sites_fw_systems():
    now = time.time()
    with _SITES_LOCK:
        at, fw = _SITES["fw"]
    if now - at < MINING_FW_TTL:
        return fw
    try:
        r = SESSION.get(f"{ESI}/fw/systems/", headers=HEADERS, timeout=30)
        r.raise_for_status()
        fw = frozenset(x["solar_system_id"] for x in r.json())
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"[mining-sites] fw systems failed: {type(e).__name__}: {e}", file=sys.stderr)
        at = now - MINING_FW_TTL + 600          # retry in 10 min
    else:
        at = now
    with _SITES_LOCK:
        _SITES["fw"] = (at, fw)
    return fw


def _sites_stats_store():
    with _SITES_LOCK:
        if _SITES["stats"] is None:
            _SITES["stats"] = _glob_kv_load("mining_sysstats", MINING_SYSSTATS_PATH, None) or {}
        return _SITES["stats"]


def _sample_system_stats():
    """Fold ESI's latest hourly kill and jump counts into the 7-day store."""
    try:
        _sites_world()
    except Exception as e:  # noqa: BLE001
        print(f"[mining-sites] map load failed: {type(e).__name__}: {e}", file=sys.stderr)
        return
    keep = _SITES["reach"]
    store = _sites_stats_store()
    changed = False
    for kind, path in (("kills", "system_kills"), ("jumps", "system_jumps")):
        try:
            r = SESSION.get(f"{ESI}/universe/{path}/", headers=HEADERS, timeout=30)
            r.raise_for_status()
            stamp = _http_date_epoch(r.headers.get("Last-Modified")) or time.time()
            with _SITES_LOCK:
                changed |= mining_sites.ingest_system_stats(store, kind, r.json(), stamp, keep)
        except (requests.RequestException, ValueError) as e:
            print(f"[mining-sites] {path} failed: {type(e).__name__}: {e}", file=sys.stderr)
    if changed:
        with _SITES_LOCK:
            snapshot = json.loads(json.dumps(store))
        _glob_kv_save("mining_sysstats", MINING_SYSSTATS_PATH, snapshot)


def _http_date_epoch(value):
    if not value:
        return None
    try:
        return email.utils.parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None


def _bg_mining_sites_loop():
    time.sleep(30)
    while True:
        try:
            _sample_system_stats()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(MINING_SYSSTATS_INTERVAL)


def _sites_zkill_cache():
    with _SITES_LOCK:
        if _SITES["zkill"] is None:
            _SITES["zkill"] = _glob_kv_load("mining_zkill", MINING_ZKILL_PATH, None) or {}
        return _SITES["zkill"]


def _zkill_fetch_region(region_id):
    """Every mining-ship loss in a region over the last 7 days ([slim loss]),
    or None if any request failed."""
    out = []
    for filt in mining_sites.ZKILL_FILTERS:
        wait = MINING_ZKILL_SPACING - (time.time() - _SITES["zkill_last"])
        if wait > 0:
            time.sleep(wait)
        _SITES["zkill_last"] = time.time()
        try:
            r = SESSION.get(mining_sites.zkill_url(filt, region_id),
                            headers=ZKILL_HEADERS, timeout=30)
            if r.status_code == 429:
                time.sleep(min(60, float(r.headers.get("Retry-After") or 10)))
                return None
            r.raise_for_status()
            out.extend(mining_sites.slim_losses(r.json()))
        except (requests.RequestException, ValueError) as e:
            print(f"[mining-sites] zkill {filt} region {region_id} failed: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
            return None
    return out


def _zkill_worker():
    while True:
        with _SITES_LOCK:
            if not _SITES["zkill_queue"]:
                _SITES["zkill_thread"] = None
                return
            region_id = _SITES["zkill_queue"][0]
        losses = _zkill_fetch_region(region_id)
        cache = _sites_zkill_cache()
        with _SITES_LOCK:
            _SITES["zkill_queue"].pop(0)
            if losses is not None:
                cache[str(region_id)] = {"at": time.time(), "losses": losses}
            else:   # keep any older copy; back off before trying this region again
                prev = cache.get(str(region_id)) or {"losses": []}
                cache[str(region_id)] = {**prev, "at": time.time() - MINING_ZKILL_TTL + 300,
                                         "err": True}
            snapshot = json.loads(json.dumps(cache))
        _glob_kv_save("mining_zkill", MINING_ZKILL_PATH, snapshot)


def _zkill_losses(region_ids):
    """({region_id: [loss]}, regions still loading). Stale or missing regions are
    queued for the background fetcher; whatever is cached is used meanwhile."""
    now = time.time()
    cache = _sites_zkill_cache()
    have, pending = {}, []
    with _SITES_LOCK:
        for rid in region_ids:
            e = cache.get(str(rid))
            if e:
                have[rid] = e.get("losses") or []
            if not e or now - e.get("at", 0) > MINING_ZKILL_TTL:
                if rid not in _SITES["zkill_queue"]:
                    _SITES["zkill_queue"].append(rid)
                if not e:
                    pending.append(rid)
        if _SITES["zkill_queue"] and _SITES["zkill_thread"] is None:
            t = threading.Thread(target=_zkill_worker, daemon=True, name="mining-zkill")
            _SITES["zkill_thread"] = t
            t.start()
        queued = list(_SITES["zkill_queue"])
    return have, [r for r in pending if r in queued]


# Your gas scouting: per system, the latest probe-scanner report (gas site
# found, none, or partly scanned), shared by all of an account's characters.
# "mining_scans:<aid>"; kept for two weeks (mining_sites.SCAN_KEEP).
MINING_SCANS_PATH = CACHE_DIR / "mining_scans.json"
MINING_DOGMA_PATH = CACHE_DIR / "mining_dogma.json"
MINING_GRADES_PATH = CACHE_DIR / "mining_grades.json"
MINING_GRADES_TTL = 30 * 24 * 3600


def _mining_dogma(type_ids, modules=()):
    """{type_id: {attr name: value}} for the mining-relevant dogma attributes
    (module yield and cycle, hull role bonuses), cached on disk: type stats only
    change with game patches, and a stale cache just means a slightly off
    comparison. A mining module cached without its yield or cycle (a bad ESI
    answer) is fetched again rather than kept for good."""
    cache = {int(k): v for k, v in load_json(MINING_DOGMA_PATH, {}).items()}
    changed = False
    modules = set(modules)
    todo = {t for t in type_ids if t not in cache or (
        t in modules and not (cache[t].get("miningAmount") and cache[t].get("duration")))}
    for tid in sorted(todo):
        try:
            r = SESSION.get(f"{ESI}/universe/types/{tid}/", headers=HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            attrs = {mining_sites.DOGMA_ATTRS[a["attribute_id"]]: a["value"]
                     for a in r.json().get("dogma_attributes") or []
                     if a.get("attribute_id") in mining_sites.DOGMA_ATTRS}
        except (requests.RequestException, ValueError) as e:
            print(f"[mining-sites] dogma {tid} failed: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        cache[tid] = attrs
        changed = True
    if changed:
        save_json(MINING_DOGMA_PATH, {str(k): v for k, v in cache.items()})
    return cache


def _mining_grades(families, types):
    """{family: [(type_id, name, grade)]}: every grade of each ore / ice (base,
    II-, III-, IV-Grade…), from its ESI inventory group. Cached a month."""
    blob = load_json(MINING_GRADES_PATH, {}) or {}
    if time.time() - blob.get("at", 0) > MINING_GRADES_TTL:
        blob = {"at": time.time(), "groups": {}}
    groups, changed = blob.setdefault("groups", {}), False
    out = {}
    for fam, base in families.items():
        gid = (types.get(base) or {}).get("group_id")
        if gid is None:
            out[fam] = [(base, fam, "base")]
            continue
        members = groups.get(str(gid))
        if members is None:
            try:
                r = SESSION.get(f"{ESI}/universe/groups/{gid}/", headers=HEADERS, timeout=30)
                r.raise_for_status()
                ids = r.json().get("types") or []
                n = SESSION.post(f"{ESI}/universe/names/", json=ids, headers=HEADERS, timeout=30)
                n.raise_for_status()
                members = [[x["id"], x["name"]] for x in n.json()]
            except (requests.RequestException, ValueError) as e:
                print(f"[mining-sites] grades for {fam} failed: {type(e).__name__}: {e}",
                      file=sys.stderr)
                out[fam] = [(base, fam, "base")]
                continue
            groups[str(gid)] = members
            changed = True
        rows = [(tid, name, mining_sites.grade_of(fam, name)) for tid, name in members]
        rows = [r for r in rows if r[2]] or [(base, fam, "base")]
        out[fam] = sorted(rows, key=lambda r: mining_sites.grade_sort_key(r[2]))
    if changed:
        save_json(MINING_GRADES_PATH, blob)
    return out


MINING_PRICE_DAYS = 14
MINING_THIN_ISK_PER_DAY = 5_000_000   # less than this traded a day: a thin market


def _mining_traded_prices(type_ids):
    """{type_id: {"price", "units_per_day", "thin", "basis"}} at Jita: the
    volume-weighted average of what actually traded over the last two weeks
    (ESI market history), so one silly order can't move it. Falls back to the
    lowest sell order for types with no trades."""
    ids = sorted(set(type_ids))
    try:
        series = fetch_history_series(ids, TRADE_HUBS[JITA_STATION_ID]["region_id"],
                                      SESSION, CACHE_DIR)
    except requests.RequestException as e:
        print(f"[mining-sites] history failed: {type(e).__name__}: {e}", file=sys.stderr)
        series = {}
    out, missing = {}, []
    for tid in ids:
        rows = (series.get(tid) or [])[-MINING_PRICE_DAYS:]
        units = sum(r.get("volume") or 0 for r in rows)
        if units:
            avg = sum((r.get("average") or 0) * (r.get("volume") or 0) for r in rows) / units
            per_day = units / MINING_PRICE_DAYS
            out[tid] = {"price": avg, "units_per_day": per_day, "basis": "traded",
                        "thin": avg * per_day < MINING_THIN_ISK_PER_DAY}
        else:
            missing.append(tid)
    if missing:
        sells = _mining_prices(missing)
        for tid in missing:
            if sells.get(tid):
                out[tid] = {"price": sells[tid], "units_per_day": 0, "basis": "listed",
                            "thin": True}
    return out


def _mining_ship_names(entry, cid, token, item_ids, key="ship"):
    """{item_id: custom name} for your ships, kept on the assets cache entry so
    ESI is only asked again when the set of ships changes. `key` keeps each
    caller's set apart (Mining and Combat ask about different ships)."""
    want = frozenset(item_ids)
    if not want or not token:
        return entry.get(f"{key}_names") or {}
    if entry.get(f"{key}_name_ids") == want:
        return entry.get(f"{key}_names") or {}
    try:
        names = sso_core.fetch_asset_names(token, cid, want, SESSION)
    except requests.RequestException as e:
        print(f"[mining-sites] ship names for {cid} failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        return entry.get(f"{key}_names") or {}
    entry[f"{key}_names"], entry[f"{key}_name_ids"] = names, want
    return names


_SHIP_SCOPE = "esi-location.read_ship_type.v1"
_LOCATION_SCOPE = "esi-location.read_location.v1"
_MINING_ACTIVE: dict = {}        # cid -> (checked_at, active ship or None)
_MINING_ACTIVE_TTL = 60


def _mining_active_ship(char, token):
    """The ship a character is flying, {item_id, type_id, name, loc_id,
    loc_kind}, or None when it can't be told (no scope, no token, ESI error).
    In space it's missing from the assets, so the finder needs it from here."""
    scopes = char.get("scopes") or []
    if not token or _SHIP_SCOPE not in scopes or _LOCATION_SCOPE not in scopes:
        return None
    cid = char["character_id"]
    now = time.time()
    hit = _MINING_ACTIVE.get(cid)
    if hit and now - hit[0] < _MINING_ACTIVE_TTL:
        return hit[1]
    try:
        ship = sso_core.fetch_ship(token, cid, SESSION)
        loc = sso_core.fetch_location(token, cid, SESSION)
    except (LPError, requests.RequestException, ValueError) as e:
        print(f"[mining-sites] active ship for {cid} failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        return None
    if loc.get("station_id"):
        where = (loc["station_id"], "station")
    elif loc.get("structure_id"):
        where = (loc["structure_id"], "structure")
    else:
        where = (loc.get("solar_system_id"), "space")
    out = {"item_id": ship.get("ship_item_id"), "type_id": ship.get("ship_type_id"),
           "name": ship.get("ship_name"), "loc_id": where[0], "loc_kind": where[1]}
    if not out["item_id"] or not out["type_id"]:
        out = None
    _MINING_ACTIVE[cid] = (now, out)
    return out


def _mining_fleet(acct, world, diag=None):
    """(ships, assets_ok): your mining hulls across characters, with what each
    can mine as fitted and where it is. assets_ok is False when no character
    shares its assets, so the page can say why the list is empty."""
    with acct.lock:
        chars = [dict(c) for c in acct.characters.values()]
    ships, tokens, ok = [], {}, False
    entries = []
    for c in chars:
        entry = _mining_assets(acct, c["character_id"])
        if entry and entry.get("assets") is not None:
            entries.append((c, entry))
        if diag is not None:
            diag.setdefault("chars", []).append({
                "name": c.get("name"),
                "status": "no assets permission" if not entry else
                          (f"can't read assets ({entry.get('err')})"
                           if entry.get("assets") is None else "ok"),
                "items": len(entry["assets"]) if entry and entry.get("assets") is not None else None,
                "as_of": (entry or {}).get("last_modified"),
                "next": (entry or {}).get("expires"),
                "err": (entry or {}).get("err")})
    hi = set()
    for _, entry in entries:
        hi |= mining_sites.high_slot_types(entry["assets"])
    hi_info = mining.resolve_type_info(hi, SESSION, CACHE_DIR) if hi else {}
    mining_mods = {t for t in hi if mining_sites.module_mines(hi_info.get(t))}
    if diag is not None:
        fitted = [(c, f) for c, entry in entries
                  for f in mining_sites.fitted_items(entry["assets"])]
        tinfo = mining.resolve_type_info({f["type_id"] for _, f in fitted}, SESSION,
                                         CACHE_DIR) if fitted else {}
        diag["fitted"] = [{
            "pilot": c.get("name"),
            "ship": (tinfo.get(f["type_id"]) or {}).get("name") or str(f["type_id"]),
            "type_id": f["type_id"], "listed": f["type_id"] in mining_sites.MINING_HULLS,
            "where": f"{f['location_type']} {f['location_id']} ({f['location_flag']})",
            "hi": [{"name": (hi_info.get(t) or {}).get("name") or str(t), "type_id": t,
                    "group": (hi_info.get(t) or {}).get("group_name"), "count": n,
                    "mines": sorted(mining_sites.module_mines(hi_info.get(t)))}
                   for t, n in sorted(f["hi"].items())]} for c, f in fitted]
    for c, entry in entries:
        ok = True
        cid = c["character_id"]
        try:
            tokens[cid] = _access_token(acct, cid)
        except (LPError, requests.RequestException):
            pass
        orphans = mining_sites.orphan_fits(entry["assets"])
        active = _mining_active_ship(c, tokens.get(cid)) if orphans else None
        if diag is not None and active and active["item_id"] in orphans:
            tn = mining.resolve_type_info({active["type_id"]}, SESSION, CACHE_DIR)
            diag.setdefault("fitted", []).append({
                "pilot": c.get("name"),
                "ship": (tn.get(active["type_id"]) or {}).get("name") or str(active["type_id"]),
                "type_id": active["type_id"],
                "listed": active["type_id"] in mining_sites.MINING_HULLS,
                "where": f"flying it ({active['loc_kind']} {active['loc_id']}, not in assets)",
                "hi": [{"name": (hi_info.get(t) or {}).get("name") or str(t), "type_id": t,
                        "group": (hi_info.get(t) or {}).get("group_name"), "count": n,
                        "mines": sorted(mining_sites.module_mines(hi_info.get(t)))}
                       for t, n in sorted(orphans[active["item_id"]].items())]})
        mine = mining_sites.fleet_from_assets(entry["assets"], cid, mining_mods, active)
        # The flown ship isn't an asset: asking ESI for its name would fail the batch.
        names = _mining_ship_names(entry, cid, tokens.get(cid),
                                   [sh["item_id"] for sh in mine
                                    if sh["assembled"] and not sh.get("active")])
        for sh in mine:
            sh["character_name"] = c.get("name")
            sh["name"] = sh.get("name") or names.get(sh["item_id"])
            sh["as_of"] = entry.get("last_modified")
            sh["next"] = entry.get("expires")
            ships.append(sh)
    mod_ids = {t for sh in ships for t in sh["modules"]}
    mod_info = {t: hi_info[t] for t in mod_ids if t in hi_info}
    hull_info = {}
    unknown_hulls = {sh["type_id"] for sh in ships} - set(mining_sites.MINING_HULLS)
    if unknown_hulls:
        hull_info = mining.resolve_type_info(unknown_hulls, SESSION, CACHE_DIR)
    dogma = _mining_dogma(mod_ids | {sh["type_id"] for sh in ships},
                          modules=mod_ids & mining_mods) if ships else {}
    mod_stats = {t: {**(mod_info.get(t) or {}), **(dogma.get(t) or {})} for t in mod_ids}
    name_to_sys = world.get("name_index")
    if name_to_sys is None:
        name_to_sys = {v["n"]: k for k, v in world["systems"].items()}
        world["name_index"] = name_to_sys
    loc_names = {}
    for cid in {sh["cid"] for sh in ships}:
        ids = sorted({sh["loc_id"] for sh in ships if sh["cid"] == cid and
                      sh["loc_kind"] in ("station", "structure") and sh["loc_id"]})
        if not ids:
            continue
        try:
            loc_names.update(resolve_station_names(ids, SESSION, CACHE_DIR, token=tokens.get(cid)))
        except requests.RequestException:
            pass
    out = []
    for sh in ships:
        can = set()
        mods = []
        for tid, n in sorted(sh["modules"].items()):
            info = mod_info.get(tid) or {}
            kinds = mining_sites.module_mines(info)
            if kinds:
                can |= kinds
                mods.append({"name": info.get("name") or str(tid), "count": n})
        if sh["loc_kind"] == "space":
            place = (world["systems"].get(sh["loc_id"]) or {}).get("n") or str(sh["loc_id"])
        else:
            place = loc_names.get(sh["loc_id"]) or (
                "a structure" if sh["loc_kind"] == "structure" else "unknown")
        yields = {}
        for need in ("ore", "mercoxit", "ice", "gas"):
            y = mining_sites.ship_yield(sh["modules"], mod_stats, dogma.get(sh["type_id"]), need)
            if y:
                yields[need] = y
        system_id = sh["loc_id"] if sh["loc_kind"] == "space" else \
            mining_sites.system_of_place(place, name_to_sys)
        out.append({"character_name": sh["character_name"], "type_id": sh["type_id"],
                    "name": sh.get("name"), "yield": yields, "system_id": system_id,
                    "hull": mining_sites.MINING_HULLS.get(sh["type_id"]) or
                    (hull_info.get(sh["type_id"]) or {}).get("name") or str(sh["type_id"]),
                    "place": place,
                    "undocked": sh["loc_kind"] == "space", "modules": mods,
                    "can": sorted(can), "as_of": sh.get("as_of"), "next": sh.get("next")})
    out.sort(key=lambda x: (not x["can"], x["hull"], x["character_name"] or ""))
    return out, ok


def _load_mining_scans(acct):
    store = _acct_kv_load(acct, "mining_scans", MINING_SCANS_PATH, None)
    return mining_sites.prune_scans(store if isinstance(store, dict) else {}, time.time())


def do_mining_scan(q):
    """Record what you found scanning one system: a pasted probe-scanner
    result (text), or a quick verdict (verdict=none / verdict=gas with the
    resource you were looking for). Returns every stored report."""
    acct = require_account()
    try:
        sid = int(q.get("system_id", [""])[0])
    except (TypeError, ValueError):
        sid = 0
    if sid not in _sites_world()["systems"]:
        raise LPError("Unknown system.")
    text = q.get("text", [""])[0] or ""
    verdict = (q.get("verdict", [""])[0] or "").strip()
    if text.strip():
        report = mining_sites.parse_probe_scan(text)
        if report is None:
            raise LPError("No probe scanner rows in that paste. In game, click a result in "
                          "the probe scanner, press Ctrl+A then Ctrl+C, and paste here.")
    elif verdict in ("none", "gas"):
        gas = (q.get("resource", [""])[0] or "").strip()
        report = {"verdict": verdict,
                  "gas": gas if gas in mining_sites.GAS_IDS else None}
    elif verdict == "clear":
        report = None
    else:
        raise LPError("Paste the probe scanner results, or say whether you found gas.")
    with _mining_lock(acct):
        store = _load_mining_scans(acct)
        if report is None:
            store.pop(str(sid), None)
            entry = None
        else:
            entry = mining_sites.record_scan(store, sid, report, time.time())
        _acct_kv_save(acct, "mining_scans", MINING_SCANS_PATH, store)
    return {"ok": True, "system_id": sid, "entry": entry, "scans": store}


def do_mining_sites(q):
    """Where to mine near Jita: systems within N jumps that should hold a
    resource, with your ISK/hour there and a danger rating."""
    acct = require_account()
    resource = (q.get("resource", [""])[0] or "").strip() or None
    try:
        jumps = max(0, min(mining_sites.MAX_JUMPS, int(q.get("jumps", ["5"])[0])))
    except ValueError:
        jumps = 5
    spaces = {s for s in (q.get("space", ["high,low,null"])[0] or "").split(",")
              if s in ("high", "low", "null")} or {"high", "low", "null"}
    world = _sites_world()
    origin = mining_sites.JITA_SYSTEM_ID

    with _mining_lock(acct):
        ledger = _load_mining_ledger(acct)
    ledger_types = mining.type_ids_in(ledger)
    types = mining.resolve_type_info(
        set(ledger_types) | set(mining_sites.RESOURCE_IDS.values()), SESSION, CACHE_DIR)
    rows = []
    for ch in ledger["chars"].values():
        for key, units in (ch.get("rows") or {}).items():
            date, sid, tid = mining.split_row_key(key)
            rows.append((date, sid, tid, units))
    evidence = mining_sites.ledger_evidence(rows, types)
    pace = {k: v for k, v in mining.pace_by_kind(ledger["ticks"], types).items() if v}

    names = dict(mining_sites.RESOURCE_IDS)
    for by_name in evidence.values():
        for name, e in by_name.items():
            names.setdefault(name, e["type_id"])
    grades = _mining_grades(mining_sites.RESOURCE_IDS, types)
    grade_ids = {tid for rows_ in grades.values() for tid, _, _ in rows_}
    traded = _mining_traded_prices(set(names.values()) | grade_ids)
    prices = {tid: v["price"] for tid, v in traded.items()}
    isk_m3 = {}
    for name, tid in names.items():
        vol = float((types.get(tid) or {}).get("volume") or 0)
        if prices.get(tid) and vol:
            isk_m3[name] = prices[tid] / vol

    dist = mining_sites.bfs(world["adj"], origin, jumps)
    region_ids = sorted({world["systems"][s]["r"] for s in dist if s in world["systems"]})
    region_losses, zk_pending = _zkill_losses(region_ids)
    losses = mining_sites.losses_by_system(region_losses, time.time(), world["adj"])
    store = _sites_stats_store()
    with _SITES_LOCK:
        stats, hours = mining_sites.system_stats(store, time.time())
    fleet_diag = {}
    try:
        fleet, fleet_ok = _mining_fleet(acct, world, fleet_diag) if acct else ([], False)
    except Exception as e:  # noqa: BLE001 — the finder works without it
        print(f"[mining-sites] fleet failed: {type(e).__name__}: {e}", file=sys.stderr)
        fleet, fleet_ok = [], False
    fw = _sites_fw_systems()
    found, _ = mining_sites.find_sites(
        world, origin, jumps, spaces, resource, evidence, fw, losses, stats, hours, isk_m3, pace)
    every = found if not resource else mining_sites.find_sites(
        world, origin, jumps, spaces, None, evidence, fw, losses, stats, hours, isk_m3, pace)[0]
    mined_types = set(ledger_types)
    grade_out = {}
    for fam, rows_ in grades.items():
        vol = float((types.get(names.get(fam)) or {}).get("volume") or 0)
        grade_out[fam] = [{"type_id": tid, "name": nm, "grade": g, "volume": vol or None,
                           "isk_m3": (prices[tid] / vol) if (prices.get(tid) and vol) else None,
                           "units_per_day": (traded.get(tid) or {}).get("units_per_day"),
                           "thin": (traded.get(tid) or {}).get("thin", True),
                           "basis": (traded.get(tid) or {}).get("basis"),
                           "mined": tid in mined_types,
                           # Moon-drill fields only, so not a rock to go looking
                           # for, unless the ledger shows you did mine it.
                           "moon_only": (mining_sites.moon_only_grade(fam, g)
                                         and tid not in mined_types)}
                          for tid, nm, g in rows_]
    families = mining_sites.family_presence(every)
    mining_sites.attach_best_ships(found, fleet, world["adj"])
    try:
        pilots = _pilots(acct) if acct else []
    except Exception as e:  # noqa: BLE001 — only the "Route for" picker needs it
        print(f"[mining-sites] pilots failed: {type(e).__name__}: {e}", file=sys.stderr)
        pilots = []
    with _mining_lock(acct):
        scans = _load_mining_scans(acct)
    return {
        "origin": {"system_id": origin, "name": world["systems"][origin]["n"]},
        "jumps": jumps, "spaces": sorted(spaces), "resource": resource,
        "rows": found,
        "resources": [{"name": n, "kind": mining_sites.resource_kind(n)
                       if n in mining_sites.RESOURCE_IDS else
                       (types.get(names[n]) or {}).get("kind", "ore"),
                       "isk_m3": isk_m3.get(n), "mined": any(n in e for e in evidence.values())}
                      for n in names],
        "pace": pace,
        "fleet": fleet, "fleet_known": fleet_ok, "fleet_diag": fleet_diag,
        "pilots": pilots,
        "grades": grade_out, "families": families,
        "how": mining_sites.HOW_TO, "where": mining_sites.WHERE,
        "scans": scans,
        "zkill": {"regions": len(region_ids), "pending": len(zk_pending)},
        "stats_hours": hours,
        "levels": [{"key": k, "label": lbl, "max": b} for b, k, lbl in mining_sites.DANGER_LEVELS],
    }



# ── Combat (ratting) finder ──────────────────────────────────────────────────
# Which pirates are where near Jita, which of your fitted ships suits each and
# what to load, and what ratting has paid you (your wallet's bounty ticks).
COMBAT_DOGMA_PATH = CACHE_DIR / "combat_dogma_v2.json"   # v2: + metaGroupID
COMBAT_NAMES_PATH = CACHE_DIR / "combat_type_ids.json"
COMBAT_BOUNTIES_PATH = CACHE_DIR / "combat_bounties.json"
_WALLET_SCOPE = "esi-wallet.read_character_wallet.v1"
COMBAT_BOUNTY_SYNC = 3600          # ESI caches the journal ~1h
_COMBAT_LOCKS: dict = {}
_COMBAT_LOCKS_GUARD = threading.Lock()
_FIT_SLOTS = ("HiSlot", "MedSlot", "LoSlot", "RigSlot", "DroneBay")


def _combat_lock(acct):
    key = getattr(acct, "account_id", None)
    with _COMBAT_LOCKS_GUARD:
        return _COMBAT_LOCKS.setdefault(key, threading.Lock())


def _combat_dogma(type_ids):
    """{type_id: {attr name: value}} for the tank and drone-damage attributes
    (combat.DOGMA_ATTRS), cached on disk: they only change with game patches."""
    cache = {int(k): v for k, v in load_json(COMBAT_DOGMA_PATH, {}).items()}
    changed = False
    for tid in sorted(t for t in set(type_ids) if t and t not in cache):
        try:
            r = SESSION.get(f"{ESI}/universe/types/{tid}/", headers=HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            cache[tid] = {combat.DOGMA_ATTRS[a["attribute_id"]]: a["value"]
                          for a in r.json().get("dogma_attributes") or []
                          if a.get("attribute_id") in combat.DOGMA_ATTRS}
            changed = True
        except (requests.RequestException, ValueError) as e:
            print(f"[combat] dogma {tid} failed: {type(e).__name__}: {e}", file=sys.stderr)
    if changed:
        save_json(COMBAT_DOGMA_PATH, {str(k): v for k, v in cache.items()})
    return cache


def _combat_type_ids(names):
    """{name: type_id} for item names, via ESI /universe/ids, cached on disk
    (a name ESI doesn't know is remembered as such: refit candidates are
    guesses, and most don't exist)."""
    cache = load_json(COMBAT_NAMES_PATH, {})
    want = sorted({n for n in names if n and n not in cache})
    changed = False
    for i in range(0, len(want), 500):
        chunk = want[i:i + 500]
        try:
            r = SESSION.post(f"{ESI}/universe/ids/", json=chunk, headers=HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            found = {t["name"]: t["id"] for t in r.json().get("inventory_types") or []}
        except (requests.RequestException, ValueError) as e:
            print(f"[combat] ids failed: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        for n in chunk:
            cache[n] = found.get(n)
        changed = True
    if changed:
        save_json(COMBAT_NAMES_PATH, cache)
    return {n: cache[n] for n in names if cache.get(n)}


def _fits_in_assets(assets, active=None):
    """{ship item_id: {"type_id", "loc", "slots": {flag prefix: {type_id: n}}}}
    for every item with something fitted or in its drone bay; the ship you're
    flying in space (not an asset itself) is added from `active`."""
    by_id = {a.get("item_id"): a for a in assets or [] if a.get("item_id") is not None}
    fits = {}
    for a in assets or []:
        flag = str(a.get("location_flag") or "")
        slot = next((p for p in _FIT_SLOTS if flag.startswith(p)), None)
        if not slot:
            continue
        sid = a.get("location_id")
        ship = by_id.get(sid)
        if ship is None and not (active and active.get("item_id") == sid):
            continue
        f = fits.setdefault(sid, {"slots": {}, "cargo": {}})
        bucket = f["slots"].setdefault(slot, {})
        bucket[a["type_id"]] = bucket.get(a["type_id"], 0) + (a.get("quantity") or 1)
    for a in assets or []:        # what's in each fitted ship's hold (loot, ammo)
        if a.get("location_flag") == "Cargo" and a.get("location_id") in fits:
            c = fits[a["location_id"]]["cargo"]
            c[a["type_id"]] = c.get(a["type_id"], 0) + (a.get("quantity") or 1)
    for sid, f in fits.items():
        ship = by_id.get(sid)
        if ship is None:
            f.update(type_id=active["type_id"], loc_id=active.get("loc_id"),
                     loc_kind=active.get("loc_kind") or "other", active=True)
            continue
        loc, hops = ship, 0
        while loc.get("location_type") == "item" and loc.get("location_id") in by_id and hops < 12:
            loc, hops = by_id[loc["location_id"]], hops + 1
        lt = loc.get("location_type")
        f.update(type_id=ship["type_id"], loc_id=loc.get("location_id"),
                 loc_kind={"station": "station", "solar_system": "space"}.get(
                     lt, "structure" if lt == "item" else "other"))
    return fits


def _combat_fleet(acct, world):
    """(ships, assets_ok): your fitted combat ships across characters, each
    with its weapons, combat drones, tank profile and where it is."""
    with acct.lock:
        chars = [dict(c) for c in acct.characters.values()]
    raw, ok, tokens = [], False, {}
    for c in chars:
        cid = c["character_id"]
        entry = _mining_assets(acct, cid)
        if not entry or entry.get("assets") is None:
            continue
        ok = True
        try:
            tokens[cid] = _access_token(acct, cid)
        except (LPError, requests.RequestException):
            pass
        assets = entry["assets"]
        ids = {a.get("item_id") for a in assets}
        orphaned = any(a.get("location_id") not in ids and
                       str(a.get("location_flag") or "").startswith(_FIT_SLOTS) for a in assets)
        active = _mining_active_ship(c, tokens.get(cid)) if orphaned else None
        fits = _fits_in_assets(assets, active)
        names = _mining_ship_names(entry, cid, tokens.get(cid),
                                   [i for i, f in fits.items() if not f.get("active")],
                                   key="combat")
        for item_id, f in fits.items():
            nm = active["name"] if f.get("active") else names.get(item_id)
            raw.append((c, item_id, f, nm, entry))
    tids = {f["type_id"] for _, _, f, _, _ in raw}
    for _, _, f, _, _ in raw:
        for slot in f["slots"].values():
            tids |= set(slot)
        tids |= set(f.get("cargo") or {})
    info = mining.resolve_type_info(tids, SESSION, CACHE_DIR) if tids else {}
    dogma = _combat_dogma(tids) if tids else {}
    name_to_sys = world.get("name_index")
    if name_to_sys is None:
        name_to_sys = {v["n"]: k for k, v in world["systems"].items()}
        world["name_index"] = name_to_sys
    loc_names = {}
    for cid in {c["character_id"] for c, *_ in raw}:
        ids = sorted({f["loc_id"] for c, _, f, _, _ in raw if c["character_id"] == cid and
                      f["loc_kind"] in ("station", "structure") and f["loc_id"]})
        if ids:
            try:
                loc_names.update(resolve_station_names(ids, SESSION, CACHE_DIR,
                                                       token=tokens.get(cid)))
            except requests.RequestException:
                pass
    ships = []
    for c, item_id, f, nm, entry in raw:
        weapons, drones, tank_mods, groups, units, fit = [], [], [], [], [], {}
        for slot, mods in f["slots"].items():
            for tid, n in mods.items():
                ti = info.get(tid) or {}
                g = ti.get("group_name") or ""
                fit.setdefault(slot, []).append((ti.get("name") or str(tid), g, n))
                if slot in ("MedSlot", "LoSlot", "RigSlot") and not combat.is_charge(g):
                    units += [{"name": ti.get("name") or str(tid), "group": g,
                               "attrs": dogma.get(tid) or {}}] * n
                if slot == "DroneBay":
                    t = combat.drone_type(dogma.get(tid))
                    if g == "Combat Drone" and t:
                        drones.append({"name": ti.get("name") or str(tid), "type": t, "count": n})
                elif slot == "HiSlot":
                    if combat.weapon_types(g):
                        weapons.append({"name": ti.get("name") or str(tid), "group": g, "count": n})
                else:
                    groups.append(g)
                    tank_mods.append((g, dogma.get(tid), n))
        ship = {"weapons": weapons, "drones": drones}
        if not combat.is_combat_ship(ship):
            continue
        hull = info.get(f["type_id"]) or {}
        if f["loc_kind"] == "space":
            place = (world["systems"].get(f["loc_id"]) or {}).get("n") or str(f["loc_id"])
            system_id = f["loc_id"]
        else:
            place = loc_names.get(f["loc_id"]) or (
                "a structure" if f["loc_kind"] == "structure" else "unknown")
            system_id = mining_sites.system_of_place(place, name_to_sys)
        ship.update({
            "character_name": c.get("name"), "item_id": item_id, "type_id": f["type_id"],
            "name": nm, "hull": hull.get("name") or str(f["type_id"]),
            "hull_group": hull.get("group_name"), "place": place, "system_id": system_id,
            "undocked": f["loc_kind"] == "space", "flying": bool(f.get("active")),
            "meta_group": (dogma.get(f["type_id"]) or {}).get("metaGroupID"),
            "tank": combat.tank_kind(groups),
            "profile": combat.tank_profile(dogma.get(f["type_id"]), tank_mods),
            "_hull": dogma.get(f["type_id"]) or {}, "_units": units, "_fit": fit,
            "_cid": c["character_id"],
            "_loot": combat.cargo_loot(f.get("cargo") or {}, info),
            "as_of": entry.get("last_modified")})
        ships.append(ship)
    ships.sort(key=lambda s: (s["hull"], s["character_name"] or "", s["name"] or ""))
    return ships, ok


def _combat_refits(fleet):
    """Per ship and faction: resist modules and drones to swap in, the EHP and
    resist it gains, and the refitted ship as an EFT fit to import."""
    cands = {}
    for s in fleet:
        for u in s["_units"]:
            if combat.single_resist(u["group"], u["attrs"]):
                cands[u["name"]] = combat.resist_variants(u["name"])
        for d in s.get("drones") or []:
            cands[d["name"]] = combat.drone_variants(d["name"])
    ids = _combat_type_ids({n for v in cands.values() for n in v.values()})
    dg = _combat_dogma(set(ids.values())) if ids else {}
    by_name = {n: dg.get(tid) or {} for n, tid in ids.items() if tid in dg}
    variants = {n: {t: x for t, x in v.items() if x in by_name} for n, v in cands.items()}
    for s in fleet:
        for k, f in combat.FACTIONS.items():
            v = s["vs"][k]
            layer = s.get("tank")
            r = combat.refit(s["_hull"], s["_units"], layer, f["deals"], variants, by_name) \
                if layer else None
            swaps = r["swaps"] if r else []
            dsw = combat.drone_swaps(s.get("drones") or [], f["weak"], ids)
            v["refit"] = {"swaps": swaps, "drones": dsw,
                          "resist_before": r and r["resist_before"],
                          "resist_after": r and r["resist_after"],
                          "ehp_before": r and r["ehp_before"], "ehp_after": r and r["ehp_after"],
                          "eft": combat.eft(s["hull"], s.get("name"), s["_fit"], swaps, dsw)}


COMBAT_LOOT_PATH = CACHE_DIR / "combat_loot.json"
COMBAT_SCANS_PATH = CACHE_DIR / "combat_scans.json"


def _load_combat_scans(acct):
    store = _acct_kv_load(acct, "combat_scans", COMBAT_SCANS_PATH, None)
    return combat.prune_scans(store if isinstance(store, dict) else {}, time.time())


def do_combat_scan(q):
    """Record what the probe scanner showed in one system: a pasted result
    (text), verdict=none (no combat sites), or verdict=clear (forget it).
    Returns every stored scan."""
    acct = require_account()
    try:
        sid = int(q.get("system_id", [""])[0])
    except (TypeError, ValueError):
        sid = 0
    if sid not in _sites_world()["systems"]:
        raise LPError("Unknown system.")
    text = q.get("text", [""])[0] or ""
    verdict = (q.get("verdict", [""])[0] or "").strip()
    if text.strip():
        report = combat.parse_combat_scan(text)
        if report is None:
            raise LPError("No probe scanner rows in that paste. In game, click a result in "
                          "the probe scanner, press Ctrl+A then Ctrl+C, and paste here.")
    elif verdict == "none":
        report = {"verdict": "none"}
    elif verdict == "clear":
        report = None
    else:
        raise LPError("Paste the probe scanner results, or say there are no combat sites.")
    with _combat_lock(acct):
        store = _load_combat_scans(acct)
        if report is None:
            store.pop(str(sid), None)
            entry = None
        else:
            entry = combat.record_scan(store, sid, report, time.time())
        _acct_kv_save(acct, "combat_scans", COMBAT_SCANS_PATH, store)
    return {"ok": True, "system_id": sid, "entry": entry, "scans": _combat_scan_view(store)}


def _combat_scan_view(store):
    """Stored scans as the page uses them: each with the seen sites priced."""
    world = _sites_world()
    out = {}
    for k, e in store.items():
        sysinfo = world["systems"].get(int(k)) or {}
        space = mining_sites.space_of(sysinfo["s"]) if sysinfo else None
        out[k] = {**e, "sites": combat.seen_sites(e, space)}
    return out
COMBAT_POLL_INTERVAL = 300       # loop tick; ESI's asset cache gates real fetches


def _combat_record_loot(acct, fleet):
    """Fold the combat ships' cargo holds into combat_loot:<aid> (see
    combat.record_cargo). Returns the stored loot rows."""
    with _combat_lock(acct):
        store = _acct_kv_load(acct, "combat_loot", COMBAT_LOOT_PATH, None)
        store = store if isinstance(store, dict) else {}
        changed = False
        now = time.time()
        for s in fleet:
            if "_loot" not in s:
                continue
            changed |= combat.record_cargo(store, s["_cid"], s["item_id"], s["_loot"],
                                           s.get("as_of"), s.get("undocked"),
                                           s.get("system_id"), now)
        if changed:
            _acct_kv_save(acct, "combat_loot", COMBAT_LOOT_PATH, store)
        return list(store.get("rows") or [])


def _combat_loot_rows(acct):
    with _combat_lock(acct):
        store = _acct_kv_load(acct, "combat_loot", COMBAT_LOOT_PATH, None)
    return list((store or {}).get("rows") or []) if isinstance(store, dict) else []


def _combat_poll_account(acct):
    """Keep bounties and cargo looks coming while no one has the tab open:
    loot is only seen if the hold is looked at before you unload it."""
    with acct.lock:
        chars = [dict(c) for c in acct.characters.values()]
    if not any(_ASSETS_SCOPE in (c.get("scopes") or []) for c in chars):
        return
    fleet, _ok = _combat_fleet(acct, _sites_world())
    _combat_record_loot(acct, fleet)
    _combat_bounties(acct)


def _bg_combat_poll_loop():
    time.sleep(45)
    while True:
        for acct in _snapshot_accounts():
            try:
                _combat_poll_account(acct)
            except Exception as e:  # noqa: BLE001
                print(f"[combat] poll failed: {type(e).__name__}: {e}", file=sys.stderr)
        time.sleep(COMBAT_POLL_INTERVAL)


def _combat_bounties(acct):
    """The account's stored bounty ticks, topped up from each character's
    wallet journal at most hourly. Returns the rows list."""
    with acct.lock:
        chars = [dict(c) for c in acct.characters.values()]
    with _combat_lock(acct):
        store = _acct_kv_load(acct, "combat_bounties", COMBAT_BOUNTIES_PATH, None)
        store = store if isinstance(store, dict) else {}
        now = time.time()
        synced = store.setdefault("synced", {})
        changed = False
        for c in chars:
            cid = c["character_id"]
            if _WALLET_SCOPE not in (c.get("scopes") or []):
                continue
            if now - (synced.get(str(cid)) or 0) < COMBAT_BOUNTY_SYNC:
                continue
            try:
                journal = sso_core.fetch_wallet_journal(
                    _access_token(acct, cid), cid, SESSION,
                    known_ids={int(k) for k, v in store.get("rows", {}).items()
                               if v.get("cid") == cid})
            except (LPError, requests.RequestException, ValueError) as e:
                print(f"[combat] journal for {cid} failed: {type(e).__name__}: {e}",
                      file=sys.stderr)
                continue
            combat.merge_bounties(store, journal, cid, _parse_iso_ts, now)
            synced[str(cid)] = now
            changed = True
        if changed:
            _acct_kv_save(acct, "combat_bounties", COMBAT_BOUNTIES_PATH, store)
        return list(store.get("rows", {}).values())


def _sum_items(loot):
    out = {}
    for e in loot.values():
        for t, n in e["items"].items():
            out[t] = out.get(t, 0) + n
    return out


# Mining's "AFK-safe" means nothing when you're shooting rats.
_COMBAT_LEVEL_LABEL = {"afk": "Quiet"}


def do_combat_sites(q):
    """Where to rat near Jita: pirates by system, your ships scored against
    each, and your measured bounty income."""
    acct = require_account()
    faction = (q.get("faction", [""])[0] or "").strip() or None
    if faction not in combat.FACTIONS:
        faction = None
    try:
        jumps = max(0, min(mining_sites.MAX_JUMPS, int(q.get("jumps", ["5"])[0])))
    except ValueError:
        jumps = 5
    spaces = {s for s in (q.get("space", ["high,low,null"])[0] or "").split(",")
              if s in ("high", "low", "null")} or {"high", "low", "null"}
    world = _sites_world()
    origin = mining_sites.JITA_SYSTEM_ID
    dist = mining_sites.bfs(world["adj"], origin, jumps)
    region_ids = sorted({world["systems"][s]["r"] for s in dist if s in world["systems"]})
    region_losses, zk_pending = _zkill_losses(region_ids)
    losses = mining_sites.losses_by_system(region_losses, time.time(), world["adj"])
    store = _sites_stats_store()
    with _SITES_LOCK:
        stats, hours = mining_sites.system_stats(store, time.time())
    rows = combat.find_rat_systems(world, dist, spaces, losses, stats, hours,
                                   mining_sites.danger, faction)
    hs = mining_sites.bfs(world["adj"], origin, jumps,
                          allow=lambda s: mining_sites.space_of(world["systems"][s]["s"]) == "high")
    for r in rows:
        r["hs_jumps"] = hs.get(r["system_id"]) if r["space"] == "high" else None
        d = r.get("danger")
        if d and d.get("level") in _COMBAT_LEVEL_LABEL:
            d["label"] = _COMBAT_LEVEL_LABEL[d["level"]]
    try:
        fleet, fleet_ok = _combat_fleet(acct, world) if acct else ([], False)
    except Exception as e:  # noqa: BLE001 — the finder works without it
        print(f"[combat] fleet failed: {type(e).__name__}: {e}", file=sys.stderr)
        fleet, fleet_ok = [], False
    for s in fleet:
        s["vs"] = {k: combat.score_ship(s, k) for k in combat.FACTIONS}
    try:
        _combat_refits(fleet)
    except Exception as e:  # noqa: BLE001 — the advice works without it
        print(f"[combat] refit failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        _combat_record_loot(acct, fleet)
    except Exception as e:  # noqa: BLE001
        print(f"[combat] loot failed: {type(e).__name__}: {e}", file=sys.stderr)
    for s in fleet:
        for k in [k for k in s if k.startswith("_")]:
            s.pop(k, None)
        prof = s.pop("profile", None)
        if prof:
            s["resists"] = {layer: {t: round(1 - v, 3) for t, v in p["res"].items()}
                            for layer, p in prof.items()}
            s["hp"] = {layer: p["hp"] for layer, p in prof.items()}
    try:
        bounty_rows = _combat_bounties(acct) if acct else []
    except Exception as e:  # noqa: BLE001
        print(f"[combat] bounties failed: {type(e).__name__}: {e}", file=sys.stderr)
        bounty_rows = []
    rates = combat.bounty_rates(bounty_rows)
    prices = {}
    try:
        loot_rows = _combat_loot_rows(acct) if acct else []
        loot_tids = sorted({int(t) for r in loot_rows for t in r["items"]})
        prices = _mining_prices(loot_tids) if loot_tids else {}
        loot = combat.loot_by_system(loot_rows, bounty_rows, prices)
    except Exception as e:  # noqa: BLE001
        print(f"[combat] loot value failed: {type(e).__name__}: {e}", file=sys.stderr)
        loot = {}
    combat.add_loot(rates, loot)
    loot_names = mining.resolve_type_info(
        {t for e in loot.values() for t in e["items"]}, SESSION, CACHE_DIR) if loot else {}
    names = {sid: (world["systems"].get(sid) or {}).get("n") for sid in rates}
    try:
        pilots = _pilots(acct) if acct else []
    except Exception as e:  # noqa: BLE001
        print(f"[combat] pilots failed: {type(e).__name__}: {e}", file=sys.stderr)
        pilots = []
    return {
        "origin": {"system_id": origin, "name": world["systems"][origin]["n"]},
        "jumps": jumps, "spaces": sorted(spaces), "faction": faction,
        "rows": rows,
        "factions": {k: {**v, "regions": sorted(r for r, f in combat.RATS_BY_REGION.items()
                                                if f == k)}
                     for k, v in combat.FACTIONS.items()},
        "tiers": combat.SITE_TIERS, "damage_names": combat.DAMAGE_NAME,
        "classes": combat.CLASS_NAME,
        "scans": _combat_scan_view(_load_combat_scans(acct)) if acct else {},
        "scan_fresh": combat.SCAN_FRESH, "now": time.time(),
        "fleet": fleet, "fleet_known": fleet_ok,
        "bounties": {
            "loot": sum(e["isk"] for e in loot.values()),
            "loot_items": sorted(
                ({"type_id": t, "name": (loot_names.get(t) or {}).get("name") or str(t), "qty": n,
                  "isk": n * (prices.get(t) or 0)}
                 for t, n in _sum_items(loot).items()), key=lambda x: (-x["isk"], -x["qty"]))[:50],
            "systems": {str(sid): {**e, "name": names.get(sid),
                                   "faction": combat.RATS_BY_REGION.get(
                                       world["regions"].get(
                                           (world["systems"].get(sid) or {}).get("r"), ""))}
                        for sid, e in rates.items()},
            "factions": combat.rates_by_faction(rates, world),
            "ess": combat.ess_total(bounty_rows),
            "ticks": len(bounty_rows),
        },
        "pilots": pilots,
        "zkill": {"regions": len(region_ids), "pending": len(zk_pending)},
        "stats_hours": hours,
        "levels": [{"key": k, "label": _COMBAT_LEVEL_LABEL.get(k, lbl), "max": b}
                   for b, k, lbl in mining_sites.DANGER_LEVELS],
    }


# ── In-game autopilot ────────────────────────────────────────────────────────
# "Set destination" in the browser: ESI writes the route into the character's
# running EVE client. Which character it goes to is the user's pick; by default
# every character that is in game right now.

_ONLINE_SCOPE = "esi-location.read_online.v1"
_PILOT_ONLINE: dict = {}         # cid -> (checked_at, online)
_PILOT_ONLINE_TTL = 30           # ESI caches /online/ ~60s anyway


def _pilot_online(acct, cid, char):
    """Whether the character is in game (ESI, briefly cached), or None when
    that can't be told (no scope, ESI error)."""
    if _ONLINE_SCOPE not in (char.get("scopes") or []):
        return None
    now = time.time()
    hit = _PILOT_ONLINE.get(cid)
    if hit and now - hit[0] < _PILOT_ONLINE_TTL:
        return hit[1]
    try:
        online = bool(sso_core.fetch_online(_access_token(acct, cid), cid, SESSION).get("online"))
    except (LPError, requests.RequestException) as e:
        print(f"[waypoint] online check failed for {cid}: {type(e).__name__}: {e}", file=sys.stderr)
        return None
    _PILOT_ONLINE[cid] = (now, online)
    return online


def _pilots(acct):
    """Every character on the account: may we set its destination, is it in game."""
    with acct.lock:
        chars = [dict(c) for c in acct.characters.values()]
    out = []
    for c in chars:
        cid = c["character_id"]
        ok = sso_core.WAYPOINT_SCOPE in (c.get("scopes") or [])
        out.append({"character_id": cid, "name": c.get("name") or str(cid),
                    "scope_ok": ok, "online": _pilot_online(acct, cid, c) if ok else None})
    out.sort(key=lambda p: (not p["online"], not p["scope_ok"], p["name"].lower()))
    return out


def do_ui_pilots(q):
    acct = require_account()
    return {"pilots": _pilots(acct)}


_RELOGIN_HINT = ("log in with EVE again and pick that character, to allow "
                 "setting destinations (a new permission)")


def do_ui_waypoint(q):
    """Set (or, with add=1, append) the autopilot destination in game.
    pilot = a character id, or empty for every character in game."""
    acct = require_account()
    try:
        dest = int(q.get("destination_id", [""])[0])
    except (TypeError, ValueError):
        dest = 0
    if dest <= 0:
        raise LPError("No destination given.")
    add = (q.get("add", ["0"])[0] or "").lower() in ("1", "true")
    who = (q.get("pilot", [""])[0] or "").strip()
    pilots = _pilots(acct)
    warning = None
    if who:
        try:
            p = next(x for x in pilots if x["character_id"] == int(who))
        except (ValueError, StopIteration):
            raise LPError("That character isn't on this account.") from None
        if not p["scope_ok"]:
            raise LPError(f"{p['name']} can't take destinations yet: {_RELOGIN_HINT}.")
        targets = [p]
        if p["online"] is False:
            warning = (f"{p['name']} doesn't look logged into EVE (EVE reports this up to "
                       "a minute late), so the route may not show.")
    else:
        scoped = [p for p in pilots if p["scope_ok"]]
        if not scoped:
            raise LPError(f"None of your characters can take destinations yet: {_RELOGIN_HINT}.")
        targets = [p for p in scoped if p["online"]]
        if not targets:
            if len(scoped) > 1:
                raise LPError("None of your characters is logged into EVE right now (EVE reports "
                              "logins up to a minute late). Pick one under \"Route for\".")
            targets = scoped
            warning = (f"{scoped[0]['name']} doesn't look logged into EVE (EVE reports this up "
                       "to a minute late), so the route may not show.")
    sent, failed = [], []
    for p in targets:
        cid = p["character_id"]
        try:
            sso_core.set_waypoint(_access_token(acct, cid), cid, dest, SESSION,
                                  clear_others=not add)
            sent.append(p["name"])
        except (LPError, requests.RequestException) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            print(f"[waypoint] {p['name']} ({cid}) -> {dest} failed: "
                  f"status={status} {type(e).__name__}: {e}", file=sys.stderr)
            failed.append({"name": p["name"], "error": str(status or type(e).__name__)})
    if not sent:
        raise LPError("EVE didn't take the destination: " + ", ".join(
            f"{f['name']} ({f['error']})" for f in failed) + ".")
    return {"ok": True, "sent": sent, "failed": failed, "warning": warning, "added": add}

def do_mining_market(q):
    """One mined resource's market at a hub, for the Mining tab's pricing Call:
    exactly the tracker's sell analysis (live sell book + daily history), plus
    the live buy book so "dump into buy orders" honours each order's
    min_volume. Params: type_id, station (a trade hub; else Jita)."""
    out = do_ind_sell_analysis(q)
    out["buy_book"] = fetch_orderbook_jita(
        out["type_id"], "buy", SESSION, station_id=out["station_id"],
        region_id=out["region_id"])
    return out


def _mining_since_date(days, now=None):
    """First UTC date (YYYY-MM-DD) inside a trailing ``days``-day range."""
    if days is None:
        return None
    now = now or time.time()
    d = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).date()
    return (d - datetime.timedelta(days=days - 1)).isoformat()


def do_mining_summary(q):
    """The Mining tab: totals, daily chart, sessions, the resource ranking, and
    where the mined resources went (sold / on the market / unsold)."""
    acct = require_account()
    days_key = (q.get("days", ["30"])[0] or "30")
    if days_key not in _MINING_DAYS:
        days_key = "30"
    # Opening the tab pulls anything new right away (a no-op while ESI's cache is
    # still fresh), so a newly enabled character shows data without waiting.
    _poll_mining_account(acct, force=q.get("refresh", ["0"])[0] == "1")
    with _mining_lock(acct):
        ledger = _load_mining_ledger(acct)
    type_ids = mining.type_ids_in(ledger)
    types = mining.resolve_type_info(type_ids, SESSION, CACHE_DIR) if type_ids else {}
    prices = _mining_prices(type_ids) if type_ids else {}
    system_names = {}
    for sid in mining.system_ids_in(ledger):
        try:
            info = arb_core.resolve_system(sid, _TRACK_SYSTEM_CACHE, SESSION)
        except requests.RequestException:
            info = None
        system_names[sid] = (info or {}).get("name") or str(sid)
    with acct.lock:
        chars = [dict(c) for c in acct.characters.values()]
    char_names = {int(k): v.get("name") for k, v in ledger["chars"].items() if v.get("name")}
    char_names.update({c["character_id"]: c["name"] for c in chars})
    summary = mining.summarize(ledger, types, prices, char_names=char_names,
                               system_names=system_names,
                               since_date=_mining_since_date(_MINING_DAYS[days_key]))
    # Sales and listings come from the Industry tracker's account-wide records,
    # which cover every item sold or listed, not just tracked builds.
    try:
        sales = _load_sell_ledger(acct)
        listed = _load_listed_units(acct)
    except Exception as e:  # noqa: BLE001
        print(f"[mining] couldn't load sales/listings: {type(e).__name__}: {e}", file=sys.stderr)
        sales, listed = {}, {}
    holdings, where, asset_status = _mining_holdings(
        acct, chars, set(type_ids), types, prices, system_names)
    losses, loss_status = _mining_losses(acct, chars, ledger)
    flow = mining.pipeline(ledger, types, prices, sales, listed, holdings, losses)
    _mining_name_kills(flow, system_names)
    market = _mining_liquidity(type_ids, flow)
    status = []
    for c in chars:
        cid = c["character_id"]
        status.append({
            "character_id": cid, "character_name": c["name"],
            "has_scope": _char_has_mining_scope(c),
            "last_obs": (ledger["chars"].get(str(cid)) or {}).get("last_obs"),
            "health": _MINING_HEALTH.get(cid),
            "assets": asset_status.get(cid),
            "losses": loss_status.get(cid),
        })
    return {**summary, "pipeline": flow, "locations": where, "market": market,
            "status": status,
            "days": days_key,
            "kind_labels": mining.KIND_LABELS}



def _all_type_ids(offers):
    ids = set()
    for o in offers:
        ids.add(o["type_id"])
        for req in o.get("required_items", []):
            ids.add(req["type_id"])
    return ids




def do_scan(q, emit=None):
    """Scan a corp's LP store. Optionally streams SSE progress via emit(dict) so
    the browser can show a progress bar instead of an indefinite spinner."""
    def _emit(d):
        if emit:
            emit(d)

    corp_arg = (q.get("corp", [""])[0] or "").strip()
    corp_id_arg = q.get("corp_id", [""])[0].strip()
    lp = float(q.get("lp", ["0"])[0] or 0)
    tax = float(q.get("tax", ["0.045"])[0] or 0.045)
    broker = float(q.get("broker", ["0.015"])[0] or 0.015)
    max_spread = q.get("max_spread", [""])[0].strip()
    max_spread = float(max_spread) if max_spread else None

    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID

    # Scan no longer persists settings as a side effect: the browser writes each
    # LP/cost/market field to the server the moment the user changes it, so the
    # authoritative copy is always current before a scan even runs.

    if corp_id_arg:
        corp_id = int(corp_id_arg)
        corp_name = resolve_corp_name(corp_id, SESSION)
    elif corp_arg:
        corp_id, corp_name = resolve_corp_id(corp_arg, SESSION)
    else:
        raise LPError("Enter a corporation name (or id).")

    force = q.get("refresh", ["0"])[0] in ("1", "true", "on")
    fresh = force or corp_id not in REFRESHED_CORPS
    if fresh:
        reason = "forced by user" if force else "first scan this session"
        print(f"[LP] Refreshing offers for {corp_name} ({reason})", file=sys.stderr)
    _emit({"type": "progress", "pct": 6,
           "msg": (f"Fetching LP-store offers for {corp_name}…" if fresh
                   else f"Loading LP-store offers for {corp_name}…"), "sub": ""})
    offers = get_offers(corp_id, SESSION, CACHE_DIR, refresh=fresh)
    REFRESHED_CORPS.add(corp_id)
    offers_meta = load_json(CACHE_DIR / f"lpstore_{corp_id}.json", {})

    type_ids = _all_type_ids(offers)
    station_name = TRADE_HUBS[station_id]["name"]
    _emit({"type": "progress", "pct": 15,
           "msg": f"Fetching {station_name} prices…",
           "sub": f"{len(offers):,} offers · {len(type_ids):,} item types"})

    def price_progress(done, total, batch, batches):
        # Pricing is the slow phase — sweep the bar across 15→75% as batches land.
        pct = 15 + round(done / max(total, 1) * 60)
        _emit({"type": "progress", "pct": pct,
               "msg": f"Fetching {station_name} prices…",
               "sub": f"batch {batch} of {batches} — {done:,} of {total:,} types priced"})

    prices = fetch_prices(type_ids, SESSION, station_id=station_id,
                          progress_cb=price_progress)

    _emit({"type": "progress", "pct": 80,
           "msg": "Evaluating offers…", "sub": "Computing ISK/LP and profitability"})
    sellable, unsellable = evaluate(offers, prices, lp, tax, broker)

    _emit({"type": "progress", "pct": 90,
           "msg": "Resolving item names & volumes…", "sub": ""})
    names = resolve_names(type_ids, SESSION, CACHE_DIR)
    volumes = resolve_volumes(
        {r["name_id"] for r in sellable} | {r["name_id"] for r in unsellable},
        SESSION, CACHE_DIR)
    _emit({"type": "progress", "pct": 97, "msg": "Formatting results…", "sub": ""})
    rows = []
    for r in sellable:
        sp = r["spread_pct"]
        _vol = volumes.get(r["name_id"])
        rows.append({
            "offer_id": r["offer_id"],
            "name": names.get(r["name_id"], str(r["name_id"])),
            "qty": r["qty"],
            "lp_cost": r["lp_cost"],
            "cost_ea": r["isk_cost"] + r["req_cost"],
            "ask": r["ask"],
            "bid": r["bid"],
            "spread_pct": sp,
            "isk_per_lp_patient": r["isk_per_lp_patient"],
            "isk_per_lp_instant": r["isk_per_lp_instant"],
            "isk_per_lp_best": r["isk_per_lp_best"],
            "max_units": r["max_units"],
            "total_profit_patient": r["total_profit_patient"],
            "total_profit_instant": r["total_profit_instant"],
            "total_profit_best": r["total_profit_best"],
            "buy_volume": r["buy_volume"],
            "output_volume": None if _vol is None else _vol * r["qty"],
            "req_missing": r["req_missing"],
            "ak_cost": r["ak_cost"],
            "illiquid": sp is None or sp >= HIGH_SPREAD_PCT,
            "type_id": r["name_id"],
            "sell_volume": r.get("sell_volume"),
            "daily_vol": None,
            "days_to_clear": None,
            "tradeability": None,
            "list_price": None,
            "floor_age": None,
            "liq_loaded": False,
            "unsellable": False,
        })
    for r in unsellable:
        lp_cost = r["lp_cost"]
        max_units = math.floor(lp / lp_cost) if lp else 0
        _vol = volumes.get(r["name_id"])
        rows.append({
            "offer_id": r["offer_id"],
            "name": names.get(r["name_id"], str(r["name_id"])),
            "qty": r["qty"],
            "lp_cost": lp_cost,
            "cost_ea": None,
            "ask": None,
            "bid": None,
            "spread_pct": None,
            "isk_per_lp_patient": None,
            "isk_per_lp_instant": None,
            "isk_per_lp_best": None,
            "max_units": max_units,
            "total_profit_patient": None,
            "total_profit_instant": None,
            "total_profit_best": None,
            "buy_volume": None,
            "output_volume": None if _vol is None else _vol * r["qty"],
            "req_missing": False,
            "ak_cost": 0,
            "illiquid": True,
            "type_id": r["name_id"],
            "sell_volume": None,
            "daily_vol": None,
            "days_to_clear": None,
            "tradeability": None,
            "list_price": None,
            "floor_age": None,
            "liq_loaded": False,
            "unsellable": True,
        })
    return {
        "corp_id": corp_id,
        "corp_name": corp_name,
        "lp": lp,
        "tax": tax,
        "broker": broker,
        "station_id": station_id,
        "station_name": TRADE_HUBS[station_id]["name"],
        "high_spread_pct": HIGH_SPREAD_PCT,
        "count": len(rows),
        "unsellable": sum(1 for r in rows if r["unsellable"]),
        "rows": rows,
        "scanned_at": time.time(),
        "offers_fetched_at": offers_meta.get("fetched_at"),
    }


def do_liquidity(q, emit=None):
    """Background fill for the market-saturation columns. Recomputes the same
    sellable rows as /api/scan (so capped figures use the identical LP budget /
    fees), fetches daily traded volume per reward type from region history, and
    returns {offer_id: {daily_vol, days_to_clear, capped_units, capped_profit}}.

    Split out from the scan because it costs one live order-book call per reward
    type -- the front end fires it after the table is already on screen. When an
    emit(dict) callback is given the fill streams SSE ``progress`` events (with a
    partial ``liquidity`` payload) so the browser can de-spin rows and show an
    ``N / M`` counter as each type resolves, instead of one indefinite spinner."""
    def _emit(d):
        if emit:
            emit(d)

    corp_id = int(q["corp_id"][0])
    lp = float(q.get("lp", ["0"])[0] or 0)
    tax = float(q.get("tax", ["0.045"])[0] or 0.045)
    broker = float(q.get("broker", ["0.015"])[0] or 0.015)
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    region_id = TRADE_HUBS[station_id]["region_id"]

    offers = get_offers(corp_id, SESSION, CACHE_DIR, refresh=False)
    prices = fetch_prices(_all_type_ids(offers), SESSION, station_id=station_id)
    sellable, _ = evaluate(offers, prices, lp, tax, broker)
    # Tradeability / market-saturation figures only matter for offers worth
    # redeeming — an offer that loses ISK in every sell mode gets no market fetch
    # (one live order-book call per reward type is the expensive part). The front
    # end already blanks the tradeability score for these rows; skipping them here
    # keeps the ESI spend to the offers the user could actually profit from.
    sellable = [r for r in sellable if row_is_profitable(r)]
    reward_ids = {r["name_id"] for r in sellable}
    daily_vols = fetch_history_volumes(reward_ids, region_id, SESSION, CACHE_DIR)
    # Fair-value anchor for the suggested list price -- reuses the same cached
    # history files the volume fetch just wrote, so no extra ESI round-trips.
    fair_prices = fetch_history_prices(reward_ids, region_id, SESSION, CACHE_DIR)
    liq = enrich_liquidity(sellable, daily_vols)

    # Offers grouped by reward type, so one live order-book lookup de-spins every
    # offer sharing that type. Freshness of the current cheapest sell order is the
    # slow part of the fill (order books aren't cacheable), so we stream the
    # answer type-by-type rather than blocking on the whole set.
    offers_by_type = {}
    for r in sellable:
        offers_by_type.setdefault(r["name_id"], []).append(r)
    type_ids = list(offers_by_type)
    total = len(type_ids)

    done = 0
    pending = {}   # offers resolved since the last emit, keyed by offer_id
    step = max(1, total // 50)   # coalesce into ~2% chunks to bound SSE chatter
    for tid in type_ids:
        stats = fetch_sell_order_stats(tid, SESSION, station_id=station_id,
                                       region_id=region_id)
        age = stats["age_seconds"] if stats else None
        for r in offers_by_type[tid]:
            liq[r["offer_id"]]["list_price"] = suggested_list_price(
                r.get("ask"), fair_prices.get(tid))
            liq[r["offer_id"]]["floor_age"] = age
            pending[str(r["offer_id"])] = liq[r["offer_id"]]
        done += 1
        # Stream partial fills so rows de-spin as data lands and the status line
        # can show real progress, rather than one indefinite spinner.
        if emit and (done == total or done % step == 0):
            _emit({"type": "progress",
                   "pct": round(done / max(total, 1) * 100),
                   "done": done, "total": total,
                   "liquidity": pending})
            pending = {}

    return {"liquidity": liq}


def _resolve_corp_names(ids):
    """POST ids to /universe/names/ → list of corporation entries.

    ESI returns 404 for the *entire* batch if even one id is unresolvable
    (some ids from /npccorps/ are stale). Binary-split on failure so a single
    bad id only drops itself instead of poisoning the whole batch.
    """
    if not ids:
        return []
    nr = SESSION.post(f"{ESI}/universe/names/", json=ids, headers=HEADERS, timeout=30)
    if nr.status_code == 200:
        body = nr.json()
        if isinstance(body, list):
            return [{"id": e["id"], "name": e["name"]}
                    for e in body
                    if isinstance(e, dict) and e.get("category") == "corporation"]
        return []
    if len(ids) == 1:
        print(f"[corps] dropping unresolvable id {ids[0]} "
              f"({nr.status_code})", file=sys.stderr)
        return []
    mid = len(ids) // 2
    return _resolve_corp_names(ids[:mid]) + _resolve_corp_names(ids[mid:])


def _load_npc_corps():
    path = CACHE_DIR / "npc_corps.json"
    cached = load_json(path, None)
    if cached:
        return cached
    print("[corps] fetching NPC corporation list from ESI…", file=sys.stderr)
    r = SESSION.get(f"{ESI}/corporations/npccorps/", headers=HEADERS, timeout=15)
    r.raise_for_status()
    ids = r.json()
    corps = []
    for i in range(0, len(ids), 1000):
        corps.extend(_resolve_corp_names(ids[i:i + 1000]))
    corps.sort(key=lambda c: c["name"])
    print(f"[corps] resolved {len(corps)} of {len(ids)} NPC corporations",
          file=sys.stderr)
    save_json(path, corps)
    return corps


NPC_CORPS = []


def get_npc_corps():
    global NPC_CORPS
    if not NPC_CORPS:
        try:
            NPC_CORPS = _load_npc_corps()
        except Exception as e:  # noqa: BLE001
            print(f"[corps] failed to load NPC corporations: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
            return []
    return NPC_CORPS


def read_settings(acct):
    """The full authoritative settings state for the account: the flat pref map
    plus the favorites and build-location lists from their own tables. This is
    what the browser loads on boot and applies as-is — it never merges against
    anything local. Empty (not None) for a brand-new or logged-out account."""
    return {
        "prefs": prefs_all(acct),
        "favorites": favorites_all(acct),
        "profiles": profiles_all(acct),
    }


def do_settings(q):
    """GET /api/settings — return the authoritative server-side settings."""
    return read_settings(current_account())


# A JSON value small enough to store as one pref. Reject oversized values so a
# bug/abuse can't stuff megabytes into a single row.
_MAX_PREF_BYTES = 64 * 1024


def do_prefs(q):
    """POST /api/prefs — set preference keys, each in its own row.

    The body carries ``patch`` as a JSON-encoded object ``{key: value, ...}``.
    Values are stored with their JSON type intact (a string stays a string, a
    list stays a list); a null value deletes the key. Every key is an
    independent row, so several keys set at once — or two requests racing — can
    never clobber one another. This is what kills the old "one save overwrote a
    different change" bug: there is no shared blob to overwrite."""
    acct = current_account()
    raw = q.get("patch", [None])[0]
    if raw is None:
        raise LPError("Missing prefs patch.")
    try:
        patch = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        raise LPError("Invalid prefs patch.")
    if not isinstance(patch, dict):
        raise LPError("Prefs patch must be an object.")
    for key, value in patch.items():
        if value is not None and len(json.dumps(value)) > _MAX_PREF_BYTES:
            raise LPError(f"Preference '{key}' is too large.")
        pref_set(acct, str(key), value)
    return {"ok": True}


def do_favorites(q):
    """POST /api/favorites — add/remove one watchlisted blueprint. One row."""
    acct = current_account()
    bp = q.get("blueprint_id", [None])[0]
    if bp is None:
        raise LPError("Missing blueprint_id.")
    on = str(q.get("on", ["1"])[0]) in ("1", "true", "on", "True")
    favorite_set(acct, int(bp), on)
    return {"ok": True, "favorites": favorites_all(acct)}


def do_profiles_save(q):
    """POST /api/profiles/save — create/replace one build-location profile."""
    acct = current_account()
    raw = q.get("profile", [None])[0]
    try:
        profile = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        raise LPError("Invalid profile payload.")
    if not isinstance(profile, dict):
        raise LPError("Profile must be an object.")
    profile_upsert(acct, profile)
    return {"ok": True, "profiles": profiles_all(acct)}


def do_profiles_delete(q):
    """POST /api/profiles/delete — remove one build-location profile."""
    acct = current_account()
    pid = q.get("profile_id", [None])[0]
    if pid is None:
        raise LPError("Missing profile_id.")
    profile_delete(acct, str(pid))
    return {"ok": True, "profiles": profiles_all(acct)}


def do_detail(q):
    corp_id = int(q["corp_id"][0])
    offer_id = int(q["offer_id"][0])
    lp = float(q.get("lp", ["0"])[0] or 0)
    tax = float(q.get("tax", ["0.045"])[0] or 0.045)
    broker = float(q.get("broker", ["0.015"])[0] or 0.015)
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    region_id = TRADE_HUBS[station_id]["region_id"]

    offers = get_offers(corp_id, SESSION, CACHE_DIR)
    offer = next((o for o in offers if o.get("offer_id") == offer_id), None)
    if offer is None:
        raise LPError(f"Offer {offer_id} not found for corp {corp_id}.")

    tids = {offer["type_id"]} | {r["type_id"] for r in offer.get("required_items", [])}
    prices = fetch_prices(tids, SESSION, station_id=station_id)
    names = resolve_names(tids, SESSION, CACHE_DIR)
    volumes = resolve_volumes(tids, SESSION, CACHE_DIR)
    detail = build_detail(offer, prices, names, volumes, lp, tax, broker)
    detail["high_spread_pct"] = HIGH_SPREAD_PCT

    # Market saturation for the reward item (one cached history call).
    out_tid = offer["type_id"]
    daily_vol = fetch_history_volumes({out_tid}, region_id, SESSION, CACHE_DIR).get(out_tid)
    detail["daily_vol"] = daily_vol
    detail["days_to_clear"] = (
        detail["sell_volume"] / daily_vol if daily_vol and daily_vol > 0 else None)
    # Suggested per-unit sell-order price, anchored to the 30-day fair value
    # (shares the cached history just fetched above -- no extra ESI call).
    fair = fetch_history_prices({out_tid}, region_id, SESSION, CACHE_DIR).get(out_tid)
    detail["fair_price"] = fair
    detail["suggested_list"] = suggested_list_price(detail["ask"], fair)
    # Freshness of the current cheapest sell order (one live order-book call).
    detail["sell_order_stats"] = fetch_sell_order_stats(
        out_tid, SESSION, station_id=station_id, region_id=region_id)

    for it in detail["required_items"]:
        it["book"] = fetch_orderbook_jita(it["type_id"], "sell", SESSION,
                                          station_id=station_id, region_id=region_id)
    # Always fetch the output buy-order book so the instant-sell column can walk
    # it (the patient column values the reward at the lowest sell order / ask).
    detail["output"]["buy_book"] = fetch_orderbook_jita(
        detail["output"]["type_id"], "buy", SESSION,
        station_id=station_id, region_id=region_id)
    return detail


def do_history(q):
    type_id = int(q["type_id"][0])
    region_id = int(q.get("region_id", ["10000002"])[0])
    cache_path = CACHE_DIR / f"mhist_{region_id}_{type_id}.json"
    cached = load_json(cache_path, None)
    if cached and time.time() - cached.get("_ts", 0) < 43200:  # 12-hour cache
        return {"history": cached["data"]}
    r = SESSION.get(
        f"{ESI}/markets/{region_id}/history/",
        params={"type_id": type_id},
        headers=HEADERS,
        timeout=20,
    )
    r.raise_for_status()
    data = sorted(r.json(), key=lambda x: x["date"])
    save_json(cache_path, {"_ts": time.time(), "data": data})
    return {"history": data}


def do_ind_sell_analysis(q):
    """Sell-side market analysis for one product at a trade hub: the live sell
    order book (aggregated price levels), the recent daily-history series, and —
    for a proposed price + batch size — the chance of the whole batch selling
    across EVE's order durations (1d … 3mo).

    The demand rate is *price-conditioned*: rather than a flat mean, we credit the
    share of each recent day's volume that plausibly traded at/above the proposed
    price (from that day's low/high range). A price the market rarely paid yields a
    low rate and low odds even over 3 months — the data-driven read of "does it
    actually clear at this price". The Market tab calls this once per open, then
    recomputes the curve live as the slider moves, reusing the returned `series`.

    Params: type_id (required), region/station (hub id; defaults to Jita),
    price (optional proposed per-unit price), qty (optional batch size)."""
    require_account()
    type_id = int(q["type_id"][0])
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    region_id = TRADE_HUBS[station_id]["region_id"]
    # Live aggregated sell book (cheapest-first) — the queue a new order joins.
    sell_book = fetch_orderbook_jita(type_id, "sell", SESSION,
                                     station_id=station_id, region_id=region_id)
    # Recent per-day {volume, low, high, average} history — feeds both the flat
    # daily rate (for display) and the price-conditioned rate the model uses.
    series = fetch_history_series([type_id], region_id, SESSION,
                                  CACHE_DIR).get(type_id)
    daily_volume = fetch_history_volumes([type_id], region_id, SESSION,
                                         CACHE_DIR).get(type_id)
    price = None
    raw_price = q.get("price", [None])[0]
    if raw_price not in (None, ""):
        try:
            price = float(raw_price)
        except (TypeError, ValueError):
            price = None
    try:
        qty = max(1, int(float(q.get("qty", ["1"])[0])))
    except (TypeError, ValueError):
        qty = 1
    units_ahead = ind_core.units_ahead_in_queue(sell_book, price)
    # Demand rate that history shows trading at/above the proposed price.
    rate = ind_core.price_conditioned_daily_rate(series, price)
    curve = ind_core.sell_through_curve(units_ahead, rate, qty)
    return {
        "type_id": type_id,
        "station_id": station_id,
        "station_name": TRADE_HUBS[station_id]["name"],
        "region_id": region_id,
        "sell_book": sell_book,
        "series": series,
        "daily_volume": daily_volume,
        "sell_orders_total": sum(v for _, v in sell_book),
        "best_ask": sell_book[0][0] if sell_book else None,
        "price": price,
        "qty": qty,
        "units_ahead": units_ahead,
        "price_daily_rate": rate,
        "curve": curve,
    }


# ── Arbitrage scanner ───────────────────────────────────────────────────────

def _parse_arb_params(q):
    """Parse the arb-scan query params with defaults. Each `... or <default>`
    guards a present-but-empty field (e.g. "sales_tax=") which would otherwise
    raise float("")/int("") and surface as an SSE error event instead of the
    same fallback the LP scan applies. Returns a dict of coerced values."""
    return {
        "region": int(q.get("region", ["10000002"])[0] or 10000002),
        "sales_tax": float(q.get("sales_tax", ["0.075"])[0] or 0.075),
        "cross_station": q.get("cross_station", ["1"])[0] in ("1", "true", "on"),
        "min_isk": float(q.get("min_isk", ["0"])[0] or 0),
        "max_jumps": int(q.get("max_jumps", ["6"])[0] or 6),
        "avoid_lowsec": q.get("avoid_lowsec", ["0"])[0] in ("1", "true", "on"),
        "route_flag": q.get("route_flag", ["shortest"])[0],
    }


def do_arb_scan(q, emit=None):
    """Run the arb scan, optionally streaming SSE progress via emit(dict)."""
    def _emit(d):
        if emit:
            emit(d)

    ap = _parse_arb_params(q)
    region = ap["region"]
    sales_tax = ap["sales_tax"]
    cross_station = ap["cross_station"]
    min_isk = ap["min_isk"]
    max_jumps = ap["max_jumps"]
    avoid_lowsec = ap["avoid_lowsec"]
    route_flag = ap["route_flag"]

    # Arb settings are persisted by the browser per-field on change (server is
    # authoritative), so the scan doesn't write them back here.

    _ensure_arb_caches()

    # Phase 1 — type list
    def types_progress(stage, **kw):
        if stage == "cache":
            _emit({"type": "progress", "pct": 8,
                   "msg": f"Type list cached ({kw['count']:,} types)", "sub": ""})
        elif stage == "page":
            pages = kw.get("pages", 1)
            pct = max(2, min(8, round(2 + kw["page"] / pages * 6)))
            _emit({"type": "progress", "pct": pct,
                   "msg": f"Fetching type list — page {kw['page']} of {pages}",
                   "sub": f"{kw['count']:,} types found"})

    all_types = arb_core.fetch_region_types(region, SESSION, CACHE_DIR,
                                            progress_cb=types_progress)

    # Phase 2 — Fuzzwork region aggregates → candidate types
    def fuzzwork_progress(stage, **kw):
        pct = 8 + round(kw["chunk"] / kw["total"] * 52)
        _emit({"type": "progress", "pct": pct,
               "msg": f"Price aggregates — batch {kw['chunk']} of {kw['total']}",
               "sub": f"{kw['types_done']:,} of {len(all_types):,} types priced"})

    _emit({"type": "progress", "pct": 8,
           "msg": f"Querying price aggregates for {len(all_types):,} types…", "sub": ""})
    prices = arb_core.fetch_fuzzwork_region(all_types, region, SESSION,
                                            progress_cb=fuzzwork_progress)
    candidates = arb_core.arb_candidates(prices, sales_tax)

    # Phase 3 — per-candidate orders from ESI
    _emit({"type": "progress", "pct": 60,
           "msg": f"Found {len(candidates)} candidate types — fetching orders…", "sub": ""})
    all_orders = []
    for i, type_id in enumerate(candidates):
        all_orders.extend(arb_core.fetch_type_orders(region, type_id, SESSION))
        if i % 10 == 0 or i == len(candidates) - 1:
            pct = 60 + round((i + 1) / max(len(candidates), 1) * 25)
            _emit({"type": "progress", "pct": pct,
                   "msg": f"Fetching orders — {i + 1} of {len(candidates)} types",
                   "sub": f"{len(all_orders):,} orders collected"})

    _emit({"type": "progress", "pct": 85,
           "msg": f"Analyzing {len(all_orders):,} orders…", "sub": "Finding profitable spreads"})

    results = [r for r in arb_core.find_spreads(all_orders, sales_tax, not cross_station)
               if r["isk_opportunity"] >= min_isk]

    if cross_station:
        # Enrich the top ARB_ENRICH_CAP results (by ISK opportunity) then filter
        # to Jita-leg deals within max_jumps. round_trip=True so jumps counts the
        # haul both ways. The cap bounds route-resolution cost; when it actually
        # drops spreads, say so — a valid Jita-leg deal ranked past the cap by
        # gross opportunity would otherwise vanish with no indication.
        capped = len(results) > ARB_ENRICH_CAP
        cap_note = (f" (top {ARB_ENRICH_CAP:,} by ISK opportunity; "
                    f"{len(results) - ARB_ENRICH_CAP:,} lower-ranked spreads not resolved)"
                    if capped else "")
        _emit({"type": "progress", "pct": 87,
               "msg": f"Found {len(results):,} cross-station spreads — resolving stations…",
               "sub": f"Filtering to Jita legs ≤{max_jumps} jumps round-trip{cap_note}"})
        enriched = arb_core.enrich_locations(
            results[:ARB_ENRICH_CAP], round_trip=True, route_flag=route_flag,
            session=SESSION, station_cache=_ARB_STATION_CACHE, route_cache=_ARB_ROUTE_CACHE,
        )
        from_jita = arb_core.filter_from_jita(enriched, max_jumps)
        _emit({"type": "progress", "pct": 92,
               "msg": f"{len(from_jita)} deals within {max_jumps} jumps of Jita — checking security…",
               "sub": ""})
        shown = []
        for r in from_jita:
            arb_core.enrich_security([r], SESSION, _ARB_SYSTEM_CACHE)
            if avoid_lowsec and arb_core.sec_band(arb_core.row_risk_sec(r)) != "high":
                continue
            shown.append(r)
        shown.sort(key=lambda r: r["isk_opportunity"], reverse=True)
    else:
        # Same-station: just take the top 40 by ISK opportunity
        _emit({"type": "progress", "pct": 87,
               "msg": f"Found {len(results):,} same-station spreads — resolving stations…",
               "sub": "Looking up station names and security status"})
        shown = arb_core.build_shown(
            results, 40, False, avoid_lowsec, False, route_flag,
            SESSION, _ARB_STATION_CACHE, _ARB_ROUTE_CACHE, _ARB_SYSTEM_CACHE,
        )

    _emit({"type": "progress", "pct": 90,
           "msg": "Resolving item names & cargo volumes…", "sub": ""})

    if shown:
        names = arb_core.resolve_names({r["type_id"] for r in shown}, SESSION)
    else:
        names = {}

    for r in shown:
        vol = arb_core.resolve_volume(r["type_id"], _ARB_VOLUME_CACHE, SESSION)
        r["total_volume"] = vol * r["flippable_qty"] if vol is not None else None

    # Persist the shared lookup dicts. Another concurrent scan mutates these same
    # module globals via enrich_*/resolve_volume, so serializing (or even shallow-
    # copying) one while it grows can raise "dict changed size during iteration".
    # These are best-effort disk caches, so snapshot with a short retry and, if it
    # keeps racing, skip this round rather than aborting the scan with an error.
    _persist_arb_caches()

    _emit({"type": "progress", "pct": 97, "msg": "Formatting results…", "sub": ""})

    rows = []
    for r in shown:
        risk_sec = arb_core.row_risk_sec(r)
        risk_band = arb_core.sec_band(risk_sec)
        from_sec_raw = r.get("from_sec")
        to_sec_raw = r.get("to_sec")
        rows.append({
            "type_id": r["type_id"],
            "name": names.get(r["type_id"], str(r["type_id"])),
            "sell_price": r["sell_price"],
            "buy_price": r["buy_price"],
            "net_per_unit": r["net_per_unit"],
            "margin_pct": r["margin_pct"],
            "flippable_qty": r["flippable_qty"],
            "isk_opportunity": r["isk_opportunity"],
            "total_volume": r["total_volume"],
            "sell_station": r.get("sell_station_name", str(r["sell_location"])),
            "buy_station": r.get("buy_station_name", str(r["buy_location"])),
            "from_sec": arb_core.round_sec(from_sec_raw),
            "from_sec_band": arb_core.sec_band(from_sec_raw),
            "to_sec": arb_core.round_sec(to_sec_raw),
            "to_sec_band": arb_core.sec_band(to_sec_raw),
            "jumps": r.get("jumps_total", 0),
            "risk": arb_core._RISK_LABEL[risk_band],
            "risk_band": risk_band,
        })

    return {
        "region": region,
        "region_name": REGION_NAMES.get(region, f"Region {region}"),
        "cross_station": cross_station,
        "max_jumps": max_jumps,
        "sales_tax": sales_tax,
        "count": len(rows),
        "total_spreads": len(results),
        "total_orders": len(all_orders),
        "snap_expires": None,
        "snap_fetched_at": time.time(),
        "scanned_at": time.time(),
        "rows": rows,
    }


# ── Industry planner ────────────────────────────────────────────────────────

# After ranking by ISK/hour, only the top rows get a (cached, one-call-per-type)
# market-history lookup for the "days to sell" column — bounds the work on a
# broad scan while still covering everything worth looking at.
IND_HISTORY_TOP_N = 80

def do_ind_groups(q):
    """Top-level market groups for the category dropdown (builds the SDE first
    if needed)."""
    ind_core.load_sde_industry(CACHE_DIR, SESSION)
    conn = ind_core.connect_sde(CACHE_DIR)
    try:
        return {"groups": ind_core.top_market_groups(conn)}
    finally:
        conn.close()


def _measured_relists(acct, now=None, window=30 * 86400, min_orders=10):
    """Average EXTRA broker fees per sell order, measured from the order list /
    relist events the sweep has recorded: ``events ÷ distinct orders − 1`` over the
    last ``window``. 0.0 until ``min_orders`` orders have been seen (too little
    to trust). A floor — a relist done twice between sweeps is seen once."""
    if not acct:
        return 0.0
    now = time.time() if now is None else now
    issues = [i for i in _load_fee_list(acct, "ind_order_issues", IND_ORDER_ISSUES_PATH)
              if now - i.get("ts", 0) <= window]
    orders = {(i.get("cid"), str(i.get("key", "")).split(":")[0]) for i in issues}
    if len(orders) < min_orders:
        return 0.0
    return round(min(5.0, max(0.0, len(issues) / len(orders) - 1)), 1)


def _ind_relists(q, acct=None):
    """Relist/reprice fees per patient sale, in percent. An explicit ``relists``
    param wins; else the account's own order history measures it. ``acct``
    overrides the request's account — the headless sentry passes it explicitly
    since no browser request is attached; the browser path passes nothing."""
    raw = (q.get("relists", [""])[0] or "").strip()
    if raw:
        try:
            return min(5.0, max(0.0, float(raw)))
        except ValueError:
            pass
    return _measured_relists(acct or current_account())


def _ind_params(q, acct=None):
    """Parse the shared scan/detail knobs. Percentages (job rate, taxes) come
    from the UI as whole numbers and are converted to fractions here.

    me/te/skills_level are NOT user-settable: they're the real (0 = unresearched
    / untrained) baseline, overridden per-blueprint in do_ind_scan/do_ind_detail
    with the logged-in character's actual owned-blueprint ME/TE and trained
    skill levels wherever ESI has that data.

    ``acct`` overrides the request's account for the measured-relist lookup
    (the headless sentry scan); every other knob comes from ``q`` either way."""
    return {
        "me": 0,
        "te": 0,
        "job_rate": float(q.get("job_rate", ["6"])[0] or 0) / 100.0,
        "sales_tax": float(q.get("sales_tax", ["4.5"])[0] or 0) / 100.0,
        "broker_fee": float(q.get("broker", ["1.5"])[0] or 0) / 100.0,
        "runs": max(1, int(float(q.get("runs", ["1"])[0] or 1))),
        "skills_level": 0,
        # Relist/reprice fees per patient sale: explicit ``relists`` wins, else the
        # value measured from your own order history (0 until enough is seen).
        "relists": _ind_relists(q, acct),
    }


def _ind_target_cid(acct, q):
    """Which character's skills + owned blueprints the Industry scan/detail
    should compute against. Honours an explicit ``char_id`` request param (the
    per-page assignment) when it names a character linked to this account, else
    falls back to the account's active character. Mirrors
    ``exploration._track_target_cid``."""
    raw = q.get("char_id", [None])[0]
    if raw:
        try:
            cid = int(raw)
        except (TypeError, ValueError):
            cid = None
        with acct.lock:
            known = cid in acct.characters
        if cid is not None and known:
            return cid
    return acct.active_char_id


def _patch_group_names(rows):
    """Backfill group_name (and market_group_id) for cached rows that predate
    the feature. Older caches lack market_group_id entirely, so we resolve it
    from the product_id via the SDE types table first."""
    missing = [r for r in rows if not r.get("group_name")]
    if not missing:
        return
    try:
        conn = ind_core.connect_sde(CACHE_DIR)
    except Exception:
        return
    try:
        # Backfill market_group_id from SDE for rows that lack it
        need_mgid = [r for r in missing if not r.get("market_group_id")]
        if need_mgid:
            pids = list({r["product_id"] for r in need_mgid if r.get("product_id")})
            if pids:
                marks = ",".join("?" for _ in pids)
                mgid_map = {row[0]: row[1] for row in conn.execute(
                    f"SELECT type_id, market_group_id FROM types WHERE type_id IN ({marks})",
                    pids)}
                for r in need_mgid:
                    mgid = mgid_map.get(r.get("product_id"))
                    if mgid:
                        r["market_group_id"] = mgid
        # Now resolve group names
        gids = {r["market_group_id"] for r in missing if r.get("market_group_id")}
        if gids:
            gnames = ind_core.market_group_names(conn, gids)
            for r in missing:
                r["group_name"] = gnames.get(r.get("market_group_id"), "")
    finally:
        conn.close()


def do_ind_scan(q, emit=None, acct=None):
    """Rank manufacturable items by profitability. Streams SSE progress.
    ``acct`` overrides the request's account — the background sentry headlessly
    scans each opted-in account on its schedule with no browser attached; the
    browser path passes nothing and behaves exactly as before."""
    acct = acct or require_account()

    def _emit(d):
        if emit:
            emit(d)

    market_group = q.get("market_group", ["all"])[0]
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    region_id = TRADE_HUBS[station_id]["region_id"]
    refresh_sde = q.get("refresh_sde", ["0"])[0] in ("1", "true", "on")
    # Buildable-only / Include-unobtainable / Hide-T2 are applied client-side now
    # (see renderIndTable) — the scan returns the full superset (every candidate,
    # obtainable or not) so toggling any of the three never triggers a rescan.
    # A lightweight scan that evaluates ONLY the favorited blueprints, regardless
    # of category — used to show favorites immediately on tab load, before the
    # user runs a real scan. Doesn't touch saved settings.
    favorites_only = q.get("favorites_only", ["0"])[0] in ("1", "true", "on")
    # Like favorites_only but also includes all ESI-owned blueprints — used to
    # show "My Blueprints" + watchlist immediately on tab open.
    owned_only = q.get("owned_only", ["0"])[0] in ("1", "true", "on")
    try:
        fav_ids = set(int(b) for b in json.loads(q.get("favorites", ["[]"])[0]))
    except (ValueError, TypeError):
        fav_ids = set()
    params = _ind_params(q, acct)
    # Refresh owned-blueprint ownership across ALL linked characters so transfers
    # between alts show up here without a re-login. Full (user-initiated) scans
    # always refresh; the tab's auto-fired preview scans share a short throttle so
    # they don't triple-hit ESI on tab open.
    _emit({"type": "progress", "pct": 2, "msg": "Refreshing blueprint ownership…", "sub": ""})
    _refresh_all_blueprints(acct, force=not (favorites_only or owned_only))
    ind_cid = _ind_target_cid(acct, q)
    # A full (user-initiated) scan always re-pulls the target's skills so newly
    # trained skills take effect immediately — a rescan should never compute
    # against the (up to _CHAR_DATA_TTL/5-min-sweep) stale cached profile. The
    # tab's lightweight preview scans (favorites/owned) only lazily populate the
    # profile if it's missing, so tab-open doesn't triple-hit ESI. The assigned
    # character may not be the active one (whose profile is loaded on
    # login/switch), so the lazy path still ensures it's present before we read.
    if ind_cid and (not (favorites_only or owned_only)
                    or ind_cid not in acct.skill_profiles):
        _refresh_skill_profile(acct, ind_cid)
    with acct.lock:
        ind_skill_profile = dict(acct.skill_profiles.get(ind_cid, {})) if ind_cid else {}
        ind_bp_me_te = dict(acct.bp_me_tes.get(ind_cid, {})) if ind_cid else {}
    if ind_skill_profile:
        params["skill_profile"] = ind_skill_profile
    if ind_bp_me_te:
        params["owned_me_te"] = ind_bp_me_te

    # Industry filters/columns are persisted by the browser per-field on change
    # (server-authoritative), so the scan no longer writes settings as a side
    # effect.

    _emit({"type": "progress", "pct": 4, "msg": "Loading blueprint database…", "sub": ""})
    ind_core.load_sde_industry(
        CACHE_DIR, SESSION, refresh=refresh_sde,
        emit=lambda m: _emit({"type": "progress", "pct": 6, "msg": m, "sub": ""}))
    conn = ind_core.connect_sde(CACHE_DIR)
    try:
        if favorites_only:
            candidates = ind_core.candidates_for_blueprints(conn, fav_ids)
        elif owned_only:
            bp_ids = set(ind_bp_me_te.keys()) | fav_ids
            candidates = ind_core.candidates_for_blueprints(conn, bp_ids)
        else:
            if market_group and market_group != "all":
                group_ids = ind_core.expand_market_groups(conn, [int(market_group)])
                candidates = ind_core.manufacturing_candidates(conn, group_ids)
            else:
                candidates = ind_core.manufacturing_candidates(conn)
            # Favorited blueprints are always included, even outside the chosen
            # category, so they're "always visible regardless".
            present_bp = {c["blueprint_id"] for c in candidates}
            extra_fav = [b for b in fav_ids if b not in present_bp]
            if extra_fav:
                candidates += ind_core.candidates_for_blueprints(conn, extra_fav)
        _emit({"type": "progress", "pct": 18,
               "msg": f"{len(candidates):,} manufacturable items — loading recipes…", "sub": ""})
        bps = ind_core.assemble_blueprints(conn, candidates)
        ind_core.assemble_invention(conn, bps)

        type_ids = set()
        for bp in bps:
            type_ids.add(bp["product_id"])
            type_ids.add(bp["blueprint_id"])
            type_ids.update(mid for mid, _ in bp["materials"])
            if bp.get("invention"):
                type_ids.update(dc for dc, _ in bp["invention"]["datacores"])

        _emit({"type": "progress", "pct": 30,
               "msg": f"Pricing {len(type_ids):,} item types at "
                      f"{TRADE_HUBS[station_id]['name']}…", "sub": ""})
        prices = fetch_prices(type_ids, SESSION, station_id)
        adjusted = ind_core.fetch_adjusted_prices(SESSION, CACHE_DIR)
        volumes = ind_core.volumes_for(conn, type_ids)
        # Refine the cargo volumes with ESI's packaged volume: a Nereus packs
        # into 20 000 m³, not its 240 000 m³ assembled footprint, and the scan's
        # Cargo in/out columns (and the Max-cargo sizing built on them) must
        # match the detail panel's numbers. The SDE value stays as the per-type
        # fallback where ESI has no entry.
        _emit({"type": "progress", "pct": 34,
               "msg": "Refining cargo volumes (packaged m³)…", "sub": ""})
        pkg_vols = resolve_volumes(type_ids, SESSION, CACHE_DIR, workers=8)
        overlay_packaged_volumes(volumes, pkg_vols, type_ids)

        # Blueprint (BPO) prices for T1 items come from the whole REGION, not the
        # single source station — NPC-seeded BPOs and Jita relists rarely sit at
        # the hub we price materials at. T2 blueprints (BPCs) aren't sold; their
        # cost is invention, handled separately. A BPO with no region sell order
        # is treated as unobtainable (you can neither buy nor own it here).
        t1_bp_ids = {bp["blueprint_id"] for bp in bps if not bp.get("invention")}
        _emit({"type": "progress", "pct": 62,
               "msg": f"Pricing {len(t1_bp_ids):,} blueprints region-wide…", "sub": ""})
        bpo_region = (arb_core.fetch_fuzzwork_region(t1_bp_ids, region_id, SESSION)
                      if t1_bp_ids else {})
        bpo_prices = {bid: v["sell_min"] for bid, v in bpo_region.items()
                      if v.get("sell_min")}

        _emit({"type": "progress", "pct": 78, "msg": "Computing profitability…", "sub": ""})
        # Contract sell channel: the realistic per-unit exit price (what Jita
        # public contracts actually paid, capped at the cheapest live ask) for
        # items with inferred sales. Jita is the contract hub whatever the
        # pricing hub. No evidence yet → empty map → no contract figures.
        params["contract_prices"] = contract_reference_prices()
        params.update({"bpo_prices": bpo_prices, "volumes": volumes})
        rows = ind_core.evaluate_industry(bps, prices, adjusted, params)
        # Training time for unbuildable items (direct skills only, fast).
        train_map = ind_core.bulk_training_time(
            bps, params.get("skill_profile"), conn,
            params.get("skills_level", 0))
        for r in rows:
            r["train_hours"] = train_map.get(r["blueprint_id"])
        # Resolve market group names for display in the table.
        gids = {r["market_group_id"] for r in rows if r.get("market_group_id")}
        gnames = ind_core.market_group_names(conn, gids) if gids else {}
        for r in rows:
            r["group_name"] = gnames.get(r.get("market_group_id"), "")
        # Flag favourites; favourites are exempt from every filter so
        # they're always visible regardless of the current settings.
        for r in rows:
            r["favorite"] = r["blueprint_id"] in fav_ids
        # NOTE: Buildable-only / Include-unobtainable / Hide-T2 are NOT applied
        # here anymore. Each row already carries every field those toggles test
        # (buildable, bp_available, owned_bp_me_te, requires_invention,
        # tech_level), so the scan returns the full superset and the front end
        # filters live in renderIndTable() — toggling them no longer costs a
        # rescan. (Category / hub / cost rates still require a scan: they change
        # which candidates load or the profit math itself.)
    finally:
        conn.close()

    # Market history for the top of BOTH ISK/hr rankings (listed and instant)
    # plus every favourite and owned BP, so the rows you look at first — and the
    # pinned sections — already carry a score. The long tail is scored by the
    # server-side background fill (_start_ind_fill) after the result returns.
    # Only rows that turn a profit in some sell mode are worth a market fetch —
    # tradeability is meaningless for a build that loses ISK however you sell it
    # — so those are retired right here with no score (read "—", no spinner).
    for r in rows:
        if not row_is_profitable(r):
            r["tradeability"] = None
            r["liq_loaded"] = True
    head = set(ind_core.fill_priority(rows)[:IND_HISTORY_TOP_N])
    scored = [r for r in rows if row_is_profitable(r)
              and (r["product_id"] in head or r["favorite"] or r["owned_bp_me_te"])]
    if scored:
        _emit({"type": "progress", "pct": 88,
               "msg": f"Checking market depth for {len(scored)} items…", "sub": ""})
        product_ids = {r["product_id"] for r in scored}
        daily = fetch_history_volumes(product_ids, region_id, SESSION, CACHE_DIR,
                                      workers=IND_FILL_WORKERS)
        # Same history cache (no extra ESI calls): value a troll-priced ask at
        # what the market actually pays — these outliers are exactly what tops
        # the ISK/hr ranking, so the head is where it matters most.
        highs = fetch_history_highs(product_ids, region_id, SESSION, CACHE_DIR,
                                    workers=IND_FILL_WORKERS)
        spikes = fetch_history_spikes(product_ids, region_id, SESSION, CACHE_DIR,
                                      workers=IND_FILL_WORKERS)
        for r in scored:
            spike = spikes.get(r["product_id"])
            r["spike"] = spike
            ind_core.apply_ask_cap(r, ind_core.list_price_cap(
                r.get("ask"), ind_core.price_ceiling(highs.get(r["product_id"]), spike)))
        for r in scored:
            dv = daily.get(r["product_id"])
            r["daily_vol"] = dv
            r["days_to_sell"] = ((r["out_qty"] * r["runs"]) / dv) if dv else None
            t = ind_core.tradeability(dv)
            r["tradeability"] = (None if t is None else
                                 int(round(t * ind_core.spike_trade_factor(r["spike"]))))
            r["liq_loaded"] = True   # the rest get scored by the background fill

    _emit({"type": "progress", "pct": 97, "msg": "Formatting results…", "sub": ""})
    # Cross-character blueprint ownership annotations (this account's chars only)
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
                "max_runs": entry[3] if len(entry) > 3 else -1,
            })
    for r in rows:
        r["other_owners"] = other_owners_map.get(r["blueprint_id"], [])
    return {
        "station_id": station_id,
        "station_name": TRADE_HUBS[station_id]["name"],
        "market_group": market_group,
        "runs": params["runs"],
        "count": len(rows),
        "scanned_at": time.time(),
        "favorites_only": favorites_only,
        "owned_only": owned_only,
        # Whose skills the rows were judged against (buildable / can_invent):
        # the Contracts tab says so next to its list.
        "char_id": ind_cid,
        "char_name": (acct.characters.get(ind_cid) or {}).get("name") if ind_cid else None,
        "skills_known": bool(ind_skill_profile),
        "rows": rows,
    }


def do_ind_liquidity(q):
    """On-demand tradeability for a handful of Industry products (station +
    comma-separated product type_ids in -> {type_id: {daily_vol, tradeability,
    buy_volume, sell_volume, bid, ask}} out). The whole-catalogue fill after a
    Scan runs server-side (_IndFillJob); this stays for ad-hoc lookups.
    daily_vol/tradeability are None for a product the market has never traded;
    the caller derives days-to-sell from its own batch size."""
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    region_id = TRADE_HUBS[station_id]["region_id"]
    raw = q.get("type_ids", [""])[0]
    type_ids = [int(x) for x in raw.split(",") if x.strip().isdigit()]
    refresh = q.get("refresh", ["0"])[0] in ("1", "true", "on")
    daily = fetch_history_volumes(set(type_ids), region_id, SESSION, CACHE_DIR,
                                  workers=IND_FILL_WORKERS)
    # Live order-book depth (real bids/asks on the book right now), so the client
    # can suppress a phantom instant-sell price and score sellability against the
    # current market — not just 30-day region history. Cached 5 min per type,
    # unless refresh forces a fresh pull.
    live = fetch_prices_esi(set(type_ids), SESSION, station_id=station_id,
                            region_id=region_id, cache_dir=CACHE_DIR,
                            refresh=refresh, workers=IND_FILL_WORKERS)
    # Same history cache as the volumes above — no extra ESI calls.
    highs = fetch_history_highs(set(type_ids), region_id, SESSION, CACHE_DIR,
                                workers=IND_FILL_WORKERS)
    spikes = fetch_history_spikes(set(type_ids), region_id, SESSION, CACHE_DIR,
                                  workers=IND_FILL_WORKERS)
    return {"liquidity": {str(tid): ind_core.liquidity_entry(daily.get(tid), live.get(tid),
                                                             highs.get(tid), spikes.get(tid))
                          for tid in type_ids}}


# ── Industry tradeability fill: a server-side background job ─────────────────
# A Scan scores only the head of the rankings inline (to return fast). The rest
# of the catalogue — thousands of products, one ESI history + one order-book
# call each — used to be walked by the BROWSER in serial chunks: it took ~20
# minutes, died the moment the tab navigated away, and its results were saved by
# a sendBeacon of the whole (multi-MB) scan that the browser's 64 KB beacon cap
# silently dropped. Now the server owns it: one job per account, started when
# the scan finishes, fetching in parallel in priority order (ind_core.
# fill_priority) and checkpointing into the saved scan, so leaving or reloading
# the page loses nothing. The page polls /api/ind/fill-status for progress.
#
# Limitation: the job lives in memory — a server restart mid-fill keeps every
# checkpointed score but doesn't resume; unscored rows read "—" until a rescan.
IND_FILL_WORKERS = max(1, int(os.environ.get("IND_FILL_WORKERS", "8") or 8))
IND_FILL_BATCH = 48            # products per fetch round (between cancel checks)
IND_FILL_SAVE_EVERY = 10.0     # seconds between checkpoint saves of the scan
_IND_FILL_JOBS = {}            # account_id -> _IndFillJob (latest scan's job)
_IND_FILL_LOCK = threading.Lock()        # guards _IND_FILL_JOBS
_IND_FILL_SAVE_LOCK = threading.Lock()   # orders checkpoint saves vs. cancellation
# Cap concurrent fills across accounts so several users scanning at once can't
# multiply the ESI fan-out without bound; later jobs queue.
_IND_FILL_SLOTS = threading.BoundedSemaphore(3)


class _IndFillJob:
    def __init__(self, acct, scan):
        self.acct = acct
        # The job owns a private copy: the caller's dict is still being streamed
        # to the browser while the fill starts patching rows.
        self.scan = {**scan, "rows": [dict(r) for r in scan.get("rows") or []]}
        self.scanned_at = scan.get("scanned_at")
        station_id = scan.get("station_id")
        self.station_id = station_id if station_id in TRADE_HUBS else JITA_STATION_ID
        self.cancelled = threading.Event()
        self.lock = threading.Lock()   # guards scan rows, entries and counters
        self.entries = []   # [(product_id, entry|None)], append-only; status cursor indexes it
        self.status = "running"
        self._by_product = {}
        for r in self.scan["rows"]:
            self._by_product.setdefault(r["product_id"], []).append(r)
        self.pending = [pid for pid in ind_core.fill_priority(self.scan["rows"])
                        if any(not r.get("liq_loaded") for r in self._by_product[pid])]
        self.total = len(self.pending)
        self.done = 0

    def snapshot(self):
        """A consistent copy of the scan as filled so far (rows copied, so the
        caller may mutate / serialise it while the fill keeps patching)."""
        with self.lock:
            if self.scan is None:
                return None
            return {**self.scan, "rows": [dict(r) for r in self.scan["rows"]]}

    def _save(self):
        # Under the save lock and re-checking cancellation, so a superseded job
        # can never land a checkpoint AFTER the newer scan's job has saved.
        with _IND_FILL_SAVE_LOCK:
            if self.cancelled.is_set():
                return
            blob = self.snapshot()
            if blob is not None:
                _save_last_scan(self.acct, "ind", blob)

    def _fetch(self, chunk, region_id):
        """{product_id: entry} for one round, or None per product when both
        attempts fail (e.g. ESI error-limited) — the row is then retired with no
        score rather than spinning forever."""
        for attempt in range(2):
            try:
                daily = fetch_history_volumes(chunk, region_id, SESSION, CACHE_DIR,
                                              workers=IND_FILL_WORKERS)
                live = fetch_prices_esi(chunk, SESSION, station_id=self.station_id,
                                        region_id=region_id, cache_dir=CACHE_DIR,
                                        workers=IND_FILL_WORKERS)
                highs = fetch_history_highs(chunk, region_id, SESSION, CACHE_DIR,
                                            workers=IND_FILL_WORKERS)
                spikes = fetch_history_spikes(chunk, region_id, SESSION, CACHE_DIR,
                                              workers=IND_FILL_WORKERS)
                return {pid: ind_core.liquidity_entry(daily.get(pid), live.get(pid),
                                                      highs.get(pid), spikes.get(pid))
                        for pid in chunk}
            except Exception as e:  # noqa: BLE001
                print(f"[ind-fill] round failed (attempt {attempt + 1}): "
                      f"{type(e).__name__}: {e}", file=sys.stderr)
                if self.cancelled.wait(5):
                    break
        return {pid: None for pid in chunk}

    def run(self):
        with _IND_FILL_SLOTS:
            try:
                self._run()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                with self.lock:
                    self.status = "error"
            finally:
                if self.status == "running":
                    with self.lock:
                        self.status = "cancelled" if self.cancelled.is_set() else "done"
                # Free the scan copy once it's durably saved; the status endpoint
                # only needs `entries`.
                if self.status == "done":
                    with self.lock:
                        self.scan = None
                        self._by_product = {}

    def _run(self):
        self._save()   # the scan as returned — durable before the long tail starts
        region_id = TRADE_HUBS[self.station_id]["region_id"]
        last_save = time.time()
        for i in range(0, len(self.pending), IND_FILL_BATCH):
            if self.cancelled.is_set():
                return
            chunk = self.pending[i:i + IND_FILL_BATCH]
            got = self._fetch(chunk, region_id)
            if self.cancelled.is_set():
                return
            with self.lock:
                for pid in chunk:
                    for r in self._by_product.get(pid, ()):
                        ind_core.apply_liquidity(r, got[pid])
                    self.entries.append((pid, got[pid]))
                self.done += len(chunk)
            if time.time() - last_save >= IND_FILL_SAVE_EVERY:
                self._save()
                last_save = time.time()
        self._save()


def _ind_fill_job(acct):
    with _IND_FILL_LOCK:
        return _IND_FILL_JOBS.get(getattr(acct, "account_id", None))


def _start_ind_fill(acct, scan, background=True):
    """Supersede the account's previous fill (if any) and start scoring `scan`'s
    long tail. The job also performs the scan's initial save."""
    job = _IndFillJob(acct, scan)
    with _IND_FILL_LOCK:
        old = _IND_FILL_JOBS.get(getattr(acct, "account_id", None))
        if old is not None:
            old.cancelled.set()
        _IND_FILL_JOBS[getattr(acct, "account_id", None)] = job
    if background:
        threading.Thread(target=job.run, daemon=True, name="ind-fill").start()
    return job


def do_ind_fill_status(q):
    """Progress of the account's tradeability fill for the scan the page shows
    (`scanned_at`), plus every entry landed since the `since` cursor, so a page
    that opens mid-fill (or reconnects) picks up exactly where it left off.
    status: running | done | cancelled | error | none (no job for that scan)."""
    acct = require_account()
    job = _ind_fill_job(acct)
    try:
        scanned_at = float(q.get("scanned_at", ["0"])[0] or 0)
        since = max(0, int(q.get("since", ["0"])[0] or 0))
    except ValueError:
        raise LPError("bad scanned_at / since")
    if job is None:
        return {"status": "none"}
    if job.scanned_at != scanned_at:
        # The page holds an older scan than the account's latest (e.g. it was
        # reopened while that scan was still running) — tell it to reload.
        return {"status": "none", "latest_scanned_at": job.scanned_at}
    with job.lock:
        new = job.entries[since:]
        return {"status": job.status, "total": job.total, "done": job.done,
                "cursor": since + len(new),
                "entries": {str(pid): e for pid, e in new}}


def do_ind_detail(q):
    """Full breakdown for one blueprint, with accurate (ESI packaged) cargo
    volumes resolved lazily for just this item's inputs and output."""
    acct = require_account()
    blueprint_id = int(q["blueprint_id"][0])
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    region_id = TRADE_HUBS[station_id]["region_id"]
    params = _ind_params(q)
    ind_cid = _ind_target_cid(acct, q)
    if ind_cid and ind_cid not in acct.skill_profiles:
        _refresh_skill_profile(acct, ind_cid)
    with acct.lock:
        ind_skill_profile = dict(acct.skill_profiles.get(ind_cid, {})) if ind_cid else {}
        ind_bp_me_te = dict(acct.bp_me_tes.get(ind_cid, {})) if ind_cid else {}
    if ind_skill_profile:
        params["skill_profile"] = ind_skill_profile
    owned_me_te = ind_bp_me_te.get(blueprint_id)
    if owned_me_te:
        params["me"], params["te"] = owned_me_te[0], owned_me_te[1]
    # "What-if" ME/TE: the planner lets you override the ME/TE this build is
    # computed against (e.g. to see the economics of a fully-researched BPO you
    # don't own yet). Session-only — the browser never persists it, so it wins
    # over both the character default and any owned-blueprint value for this one
    # request. Clamped to EVE's valid ranges (ME 0–10, TE 0–20).
    def _sim(name, hi):
        raw = q.get(name, [None])[0]
        if raw in (None, ""):
            return None
        try:
            return max(0, min(hi, int(float(raw))))
        except (TypeError, ValueError):
            return None
    sim_me, sim_te = _sim("sim_me", 10), _sim("sim_te", 20)
    if sim_me is not None:
        params["me"] = sim_me
    if sim_te is not None:
        params["te"] = sim_te

    conn = ind_core.connect_sde(CACHE_DIR)
    try:
        row = conn.execute(
            "SELECT p.blueprint_id, p.product_id, p.quantity AS out_qty, "
            "t.type_name, t.market_group_id, t.tech_level, t.volume AS out_volume "
            "FROM products p JOIN types t ON t.type_id = p.product_id "
            "WHERE p.blueprint_id = ? AND p.activity_id = ?",
            (blueprint_id, ind_core.ACT_MANUFACTURING)).fetchone()
        if not row:
            raise LPError(f"No manufacturing blueprint {blueprint_id}.")
        bp = ind_core.assemble_blueprints(conn, [dict(row)])[0]
        ind_core.assemble_invention(conn, [bp])

        # Missing skills (needs conn for skill names and training ranks)
        skill_profile = params.get("skill_profile") or {}
        default_level = params.get("skills_level", 0)
        skills_missing = ind_core.missing_skills(
            bp, skill_profile, conn, default_level)
    finally:
        conn.close()

    type_ids = {bp["product_id"], bp["blueprint_id"]}
    type_ids.update(mid for mid, _ in bp["materials"])
    if bp.get("invention"):
        type_ids.update(dc for dc, _ in bp["invention"]["datacores"])
    refresh_prices = q.get("refresh_prices", ["0"])[0] in ("1", "true", "on")
    if refresh_prices:
        prices = fetch_prices_esi(type_ids, SESSION, station_id=station_id,
                                  region_id=region_id, cache_dir=CACHE_DIR,
                                  refresh=True)
    else:
        prices = fetch_prices(type_ids, SESSION, station_id)
    params["adjusted"] = ind_core.fetch_adjusted_prices(SESSION, CACHE_DIR)
    # BPO price + where it's sold, region-wide (The Forge). T1 only; T2 is invented.
    params["bpo_prices"] = {}
    bp_market = None
    if not bp.get("invention"):
        orders = arb_core.fetch_type_orders(region_id, bp["blueprint_id"], SESSION)
        loc = ind_core.cheapest_sell_location(orders)
        if loc:
            params["bpo_prices"][bp["blueprint_id"]] = loc["price"]
            loc_name = resolve_names([loc["location_id"]], SESSION, CACHE_DIR).get(
                loc["location_id"], f"location {loc['location_id']}")
            bp_market = {"price": loc["price"], "station": loc_name,
                         "orders": loc["orders"],
                         "region": REGION_NAMES.get(region_id, f"region {region_id}")}
    volumes = resolve_volumes(type_ids, SESSION, CACHE_DIR)
    names = resolve_names(type_ids, SESSION, CACHE_DIR)
    # Realistic price ceiling: the 30-day median of the daily HIGH — the most the
    # market actually paid on a typical day (shares the history cache, no extra
    # ESI call). A lowest ask far above it is a lone aspirational listing, not a
    # price you'll get: value "List & wait" at the ceiling instead (the live ask
    # is kept as ask_live for display). Optional: an ESI hiccup leaves no ceiling.
    # A recent spike (lp_core._price_spike) is a real price, so it lifts the
    # ceiling rather than being capped — the panel warns about it instead.
    pid = bp["product_id"]
    try:
        hist_high = fetch_history_highs([pid], region_id, SESSION, CACHE_DIR).get(pid)
        spike = fetch_history_spikes([pid], region_id, SESSION, CACHE_DIR).get(pid)
    except requests.RequestException as e:
        print(f"[ind] history highs for {pid} failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        hist_high = spike = None
    live_ask = (prices.get(pid) or {}).get("sell_min")
    ask_cap = ind_core.list_price_cap(live_ask, ind_core.price_ceiling(hist_high, spike))
    if ask_cap is not None:
        prices = {**prices, pid: {**prices[pid], "sell_min": ask_cap}}
    # Public-contract reference price for the product (third sell channel) so
    # the panel's profit_best agrees with the table's.
    _cp = contract_reference_prices().get(pid)
    params["contract_prices"] = {pid: _cp} if _cp is not None else {}
    detail = ind_core.build_industry_detail(bp, prices, names, volumes, params)
    detail["hist_high"] = hist_high
    detail["spike"] = spike
    # The evidence behind the contract exit, for the ③ Contract card's note.
    # Returned even with no proven sale: n_listed / ask_min / ask_median are
    # what the open-asks section shows, and asks alone are not an exit.
    _sig = _contract_signals().get(contract_core.signal_key(pid))
    detail["contract_signal"] = ({k: _sig[k] for k in (
        "n_sold", "n_listed", "units_per_week", "sold_median", "ask_min", "ask_median",
        "sell_through", "stability", "stability_why", "sale_days", "watched_days",
        "days_to_sell", "price_spread", "proven")}
        if _sig else None)
    detail["contract_asks"] = (_open_contract_asks(pid)
                               if _sig and _sig.get("n_listed") else [])
    # Buy-side contracts: somebody is *asking* for this product. Display-only
    # (a bid is not a sale); absent when no buy contract is still listed.
    # Every linked character's contracts are excluded — an account is a set of
    # characters, and nobody is their own counterparty on any of them.
    try:
        _bids = _buy_contract_bids(pid, exclude_issuer=set(acct.characters))
    except Exception as e:  # noqa: BLE001
        print(f"[ind] buy contract bids for {pid} failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        _bids = None
    if _bids:
        detail["buy_bids"] = _bids
    detail["ask_live"] = live_ask if ask_cap is not None else None
    detail["ask_capped"] = ask_cap is not None
    detail["product"]["tech_level"] = bp.get("tech_level")
    detail["station_id"] = station_id
    detail["station_name"] = TRADE_HUBS[station_id]["name"]
    detail["region_name"] = REGION_NAMES.get(region_id, f"region {region_id}")
    detail["bp_market"] = bp_market
    detail["missing_skills"] = skills_missing
    # Flags the panel is showing hypothetical ME/TE rather than the real value.
    detail["sim_me_te"] = (sim_me is not None or sim_te is not None)
    detail["owned_me_te"] = ({"me": owned_me_te[0], "te": owned_me_te[1],
                              "is_bpo": owned_me_te[2] if len(owned_me_te) > 2 else True,
                              "max_runs": owned_me_te[3] if len(owned_me_te) > 3 else -1}
                             if owned_me_te else None)
    # Cross-character ownership: show if any other linked char owns this BPO/BPC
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
    detail["other_owners"] = other_owners
    # Tradeability for this product (daily units traded, ~30d median).
    dv = fetch_history_volumes([bp["product_id"]],
                               TRADE_HUBS[station_id]["region_id"],
                               SESSION, CACHE_DIR).get(bp["product_id"])
    detail["daily_units"] = dv
    t = ind_core.tradeability(dv)
    detail["tradeability"] = (None if t is None
                              else int(round(t * ind_core.spike_trade_factor(spike))))
    detail["esi_prices"] = refresh_prices
    # Live buy-order book for the product so the client can value an instant
    # ("dump now") sale HONESTLY for the current batch size: each buy order carries
    # a min_volume it won't transact below, and a batch smaller than that can't fill
    # it at all. The aggregate bid/buy_volume above ignore that, so a 60k-min buyer
    # would otherwise mint a phantom instant-sell price for a 4k batch. Batch size
    # changes client-side (no refetch), so we ship the book and gate there.
    try:
        detail["buy_book"] = fetch_orderbook_jita(
            bp["product_id"], "buy", SESSION, station_id=station_id, region_id=region_id)
    except requests.RequestException as e:
        print(f"[ind] buy book for {bp['product_id']} failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        detail["buy_book"] = None
    return detail


_BPO_SEARCH_REGIONS = [
    10000002, 10000043, 10000032, 10000042, 10000030,  # main hubs
    10000016, 10000020, 10000028, 10000033, 10000036,  # Lonetrek, Tash-Murkon, Molden Heath, The Citadel, Devoid
    10000037, 10000038, 10000041, 10000044, 10000048,  # Everyshore, The Bleak Lands, Syndicate, Solitude, Placid
    10000049, 10000052, 10000054, 10000064, 10000065,  # Khanid, Kador, Aridia, Essence, Kor-Azor
    10000067, 10000068, 10000001, 10000005, 10000007,  # Genesis, Verge Vendor, Derelik, Detorid, Domain (dup safe)
    10000069, 10000046, 10000010, 10000011, 10000015,  # Black Rise, Fade, Tribute, Vale of the Silent, Venal
]


def do_ind_bpo_search(q):
    """Search all major regions for a BPO that isn't available in the user's
    current region. Returns the cheapest sell with jump distance."""
    _require_login()
    _ensure_arb_caches()
    blueprint_id = int(q["blueprint_id"][0])
    station_id = int(q.get("station", [str(JITA_STATION_ID)])[0] or JITA_STATION_ID)
    if station_id not in TRADE_HUBS:
        station_id = JITA_STATION_ID
    current_region = TRADE_HUBS[station_id]["region_id"]
    origin_system = HUB_SYSTEM_IDS[station_id]
    regions_to_check = [r for r in _BPO_SEARCH_REGIONS if r != current_region]

    def _search_region(region_id):
        orders = arb_core.fetch_type_orders(region_id, blueprint_id, SESSION)
        return region_id, ind_core.cheapest_sell_location(orders)

    best = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for region_id, loc in pool.map(_search_region, regions_to_check):
            if loc and (best is None or loc["price"] < best["price"]):
                best = {"price": loc["price"], "location_id": loc["location_id"],
                        "system_id": loc.get("system_id"),
                        "orders": loc["orders"], "region_id": region_id}

    if not best:
        return {"bp_market": None}

    loc_name = resolve_names(
        [best["location_id"]], SESSION, CACHE_DIR
    ).get(best["location_id"], f"location {best['location_id']}")
    jumps = None
    if best.get("system_id"):
        jumps, _ = arb_core.route_info(
            origin_system, best["system_id"], "shorter", _ARB_ROUTE_CACHE, SESSION)
    region_name = REGION_NAMES.get(best["region_id"], f"region {best['region_id']}")
    return {"bp_market": {"price": best["price"], "station": loc_name,
                          "orders": best["orders"], "region": region_name,
                          "jumps": jumps}}


# ── Notes API ──────────────────────────────────────────────────────────────

def do_notes_list(q):
    acct = current_account()
    if not acct or not pg_store.enabled():
        return {"notes": []}
    return {"notes": pg_store.notes_list(acct.account_id)}


def do_notes_save(q):
    acct = current_account()
    if not acct or not pg_store.enabled():
        return {"error": "not available"}
    note_id = q.get("id", [""])[0]
    raw_parent = q.get("parent_id", [None])[0]
    parent_id = None if (not raw_parent or raw_parent == "None" or raw_parent == "null") else raw_parent
    kind = q.get("kind", ["note"])[0]
    title = q.get("title", [""])[0]
    body = q.get("body", [""])[0]
    pos = int(q.get("pos", ["0"])[0])
    if not note_id:
        return {"error": "missing id"}
    ts = pg_store.notes_upsert(acct.account_id, note_id, parent_id, kind, title, body, pos)
    return {"ok": True, "updated_at": ts}


def do_notes_delete(q):
    acct = current_account()
    if not acct or not pg_store.enabled():
        return {"error": "not available"}
    note_id = q.get("id", [""])[0]
    if not note_id:
        return {"error": "missing id"}
    pg_store.notes_delete(acct.account_id, note_id)
    return {"ok": True}


# ── Contract market — "what to craft now" ──────────────────────────────────
# EVE's public contract endpoints (no auth) list every outstanding public
# contract in a region. Each scan snapshots that list; contracts that vanish
# between two scans before their expiry are inferred sales (the only public
# evidence of what the market actually pays). contract_core holds all the
# analysis (pure, unit-tested); this layer fetches, persists and runs the scan
# as a job the page polls. Scans run when the user clicks "⟳ Scan" and, on the
# schedule picked in Settings (the "sentry" below, default hourly), so the
# store stays fresh without anyone opening the tab. A first Jita scan is
# expensive (the item list of ~30k contracts); follow-ups only fetch new ones.

CONTRACT_REGION = lp_core.JITA_REGION_ID   # The Forge: Jita is the contract hub
CONTRACT_REGIONS = [CONTRACT_REGION]
CONTRACT_ITEM_WORKERS = max(1, int(os.environ.get("CONTRACT_ITEM_WORKERS", "8") or 8))
CONTRACT_CHECKPOINT_EVERY = 5000       # item fetches between partial saves
CONTRACT_TABLE_LIMIT = 600             # types returned to the price table
CONTRACT_WINDOWS = (7, 14, 30)

_CONTRACT_LOCK = threading.Lock()      # one scan at a time
_CONTRACT_STORE_LOCK = threading.Lock()  # guards the in-memory store cache
_CONTRACT_STORES = {}                  # region -> store (loaded once per process)
_CONTRACT_SIGNALS = {}                 # (region, window, updated_at, hour) -> signals
_CONTRACT_JOB = {"status": "idle"}     # the running / last scan, for the page

# The contract store is deployment-global (shared by every account), so the
# scan schedule is too: one global kv blob rather than per-account prefs.
# The blob carries the interval plus an explicit ``armed`` flag — the
# settings panel's Arm/Disarm toggle. The sentry is paused by default
# (``armed`` missing or false), so a fresh deploy never spends ESI calls on
# its own; arming starts the clock (the first scan lands one interval out),
# and the flag persists, so a restart keeps whatever state the user left it
# in — an armed sentry scans on across restarts, a paused one stays paused.
# A manual scan never flips ``armed``; it only restarts the clock when the
# sentry is already armed.
SENTRY_CONFIG_KEY = "sentry_config"
SENTRY_CONFIG_PATH = CACHE_DIR / "sentry_config.json"
SENTRY_INTERVAL_CHOICES = (1, 3, 6, 12, 24)   # hours; 0 = off
SENTRY_DEFAULT_INTERVAL = 1                   # hourly, the user's pick
# Epoch of the next automatic scan; 0.0 = off or disarmed. Read and written
# from the loop thread and request handlers alike; writers serialize on
# _SENTRY_LOCK so a settings change landing mid-tick cannot be overwritten
# by the old interval's deadline.
_SENTRY_NEXT_TS = 0.0
# Set by _sentry_reschedule so the loop wakes immediately instead of sleeping
# past a deadline it just moved (or noticing the sentry was just armed).
_SENTRY_WAKE = threading.Event()
# Serializes the two deadline writers: _sentry_tick (read config → decide →
# write) and _sentry_reschedule (reset the deadline after a manual scan /
# settings change). The tick's _CONTRACT_LOCK acquire inside is non-blocking, so
# there is no lock-order inversion with do_contract_market_refresh, which
# holds the scan lock while re-arming.
_SENTRY_LOCK = threading.Lock()
# Industry's own lock, held for a whole headless pass (every opted-in account
# in turn) where the contract lock covers one region scan. _ind_sentry_spawn
# (called by the contract job thread after a successful sentry scan, once
# _CONTRACT_LOCK is already released) acquires it non-blocking — same
# discipline, no inversion — and the pass thread releases it in finally, like
# _contract_job_run does for _CONTRACT_LOCK.
_IND_SENTRY_LOCK = threading.Lock()
# account_id keys whose browser Industry scan is in flight right now, marked
# by the SSE handler and checked by the headless sentry so the two never run
# at once on the same account. Plain set: add/discard are GIL-atomic, and no
# lock is needed because membership only gates a best-effort skip (a race
# costs at most one redundant scan, never correctness).
_IND_BROWSER_SCANNING = set()


def _contract_kv(region):
    return (f"contract_market:{region}",
            CACHE_DIR / f"contract_market_{region}.json")


def _contract_load(region):
    """The region's store, cached in memory: the Forge blob is several MB, so it
    is read from Postgres once per process and written back after each scan."""
    with _CONTRACT_STORE_LOCK:
        store = _CONTRACT_STORES.get(region)
        if store is None:
            key, path = _contract_kv(region)
            store = _glob_kv_load(key, path, None)
            if not isinstance(store, dict):
                store = {}
            store.setdefault("contracts", {})
            store["region_id"] = region
            _CONTRACT_STORES[region] = store
        return store


def _contract_save(region, store):
    key, path = _contract_kv(region)
    with _CONTRACT_STORE_LOCK:
        _CONTRACT_STORES[region] = store
        _CONTRACT_SIGNALS.clear()
    _glob_kv_save(key, path, store)


def _contract_signals(region=CONTRACT_REGION, window_days=30):
    """contract_core.type_signals for the region, memoised until the store
    changes (or the hour turns, so window edges and expiries move on)."""
    store = _contract_load(region)
    ck = (region, window_days, store.get("updated_at"), int(time.time() // 3600))
    sig = _CONTRACT_SIGNALS.get(ck)
    if sig is None:
        with _CONTRACT_STORE_LOCK:
            sig = contract_core.type_signals(store, window_days=window_days)
        _CONTRACT_SIGNALS[ck] = sig
    return sig


def _open_contract_asks(type_id, limit=5):
    """Cheapest still-listed public contracts for one type (items, not BPCs).

    These are *asks*: somebody is offering to buy at this price, but nobody
    has bought yet — unlike ``reference_prices``, which requires a proven
    sale. Sorted cheapest first, so the first entry is the live ``ask_min``.
    """
    store = _contract_load(CONTRACT_REGION)
    now = datetime.datetime.now(datetime.timezone.utc)
    key = contract_core.signal_key(type_id)
    out = []
    with _CONTRACT_STORE_LOCK:
        for o in (store.get("contracts") or {}).values():
            it = contract_core.item_of(o)
            if it is None or contract_core.signal_key(it["type_id"], it.get("bpc")) != key:
                continue
            up = contract_core.unit_price(o)
            if up is None or contract_core.outcome(o, now) != "listed":
                continue
            out.append({"contract_id": o["contract_id"], "qty": it["qty"],
                        "unit_price": up, "price": o["price"],
                        "date_expired": o.get("date_expired"),
                        "observed_at": o.get("observed_at")})
    out.sort(key=lambda c: c["unit_price"])
    return out[:limit]


def _buy_contract_bids(type_id, limit=5, exclude_issuer=None):
    """Still-listed pure buy contracts asking for one type (items, not BPCs),
    highest bid first. Display-only: a bid is not a sale, so this feeds no
    profit maths and needs no proven sale to show. ``exclude_issuer`` (a
    character id or an iterable of them — every linked character of the
    account) skips the viewer's own contracts. ``None`` when there are no
    bids, so the caller can omit the field entirely."""
    store = _contract_load(CONTRACT_REGION)
    with _CONTRACT_STORE_LOCK:
        got = contract_core.buy_bids(store, limit=limit,
                                     exclude_issuer=exclude_issuer).get(
            contract_core.signal_key(type_id))
    if not got:
        return None
    return {"n_bids": got["n_bids"], "best_bid": got["best_bid"],
            "total_qty": got["total_qty"],
            "smallest_bid_qty": got["smallest_bid_qty"], "bids": got["bids"]}


def contract_reference_prices():
    """{type_id: realistic contract exit price} for the Industry planner's
    contract sell channel. Empty (no channel) until two scans have run."""
    try:
        return contract_core.reference_prices(_contract_signals())
    except Exception as e:  # noqa: BLE001
        print(f"[contracts] reference prices failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        return {}


def _fetch_contract_rows(region):
    """Every public contract in the region (all pages), sellable types only.
    Any page failure raises: a partial listing must never be mistaken for a
    complete one, or every contract on the missing page would read as sold."""
    rows = []
    page, pages = 1, 1
    while page <= pages:
        r = SESSION.get(f"{ESI}/v1/contracts/public/{region}/",
                        params={"page": page}, headers=HEADERS, timeout=30)
        lp_core.check_esi_rate_limit(r)
        r.raise_for_status()
        pages = int(r.headers.get("X-Pages") or 1)
        rows.extend(r.json())
        _CONTRACT_JOB.update(phase="list", done=page, total=pages)
        page += 1
    return [c for c in rows if c.get("type") in contract_core.SELLABLE_TYPES]


def _fetch_contract_items(cid):
    """(item, buy_item, n_lines, checked) for one contract, or None on a
    transient failure (the next scan retries it). A contract that is already
    gone (204/403/404) comes back as an empty, unpriceable summary so it is
    not asked for again. Pure buy contracts (every line
    ``is_included: false``) carry their wanted type in ``buy_item`` only —
    never ``item`` — so no sell-side consumer can mistake a bid for an
    offer. ``checked`` marks that the buy side was examined, so records
    stored before buy capture existed get one re-fetch and then settle."""
    try:
        r = SESSION.get(f"{ESI}/v1/contracts/public/items/{cid}/",
                        headers=HEADERS, timeout=30)
        lp_core.check_esi_rate_limit(r)
    except (requests.RequestException, LPError) as e:
        print(f"[contracts] items {cid}: {type(e).__name__}: {e}", file=sys.stderr)
        return None
    if r.status_code in (204, 403, 404):
        return (None, None, 0, True)
    if not r.ok:
        return None
    try:
        data = r.json() or []
    except ValueError:
        return None
    item, n_lines = contract_core.summarize_items(data)
    buy_item, _ = contract_core.summarize_buy_items(data)
    if int(r.headers.get("X-Pages") or 1) > 1:
        item = buy_item = None  # hundreds of lines: a bundle in all but name
    return (item, buy_item, n_lines, True)


def _contract_scan_region(region):
    """One user-started scan: list the region, fetch item lines for contracts
    we haven't seen (in parallel, checkpointing so a restart keeps progress),
    fold into the store (complete → vanished contracts become inferred sales),
    prune, save. Returns a summary dict."""
    started = time.time()
    _CONTRACT_JOB.update(phase="list", done=0, total=0)
    rows = _fetch_contract_rows(region)
    store = _contract_load(region)
    known = store.get("contracts") or {}
    known_before = set(known)
    listed, todo = [], []
    for c in rows:
        obs = contract_core.normalize_contract(c, region_id=region)
        # Contracts with no ISK either way (gifts, item swaps, bid-only
        # auctions) can never be a price point: not stored, not fetched. A
        # buy contract has price 0 but its bid in ``reward``, so it stays.
        if obs is None or (obs["price"] is None and obs.get("reward") is None):
            continue
        prev = known.get(str(obs["contract_id"]))
        if prev is not None and not contract_core.needs_items(prev):
            obs["item"] = contract_core.item_of(prev)
            obs["buy_item"] = contract_core.buy_item_of(prev)
            obs["n_lines"] = prev.get("n_lines") or len(prev.get("items") or [])
            obs["buy_item_checked"] = True
        else:
            todo.append(obs)
        listed.append(obs)
    n_new = sum(1 for o in listed if str(o["contract_id"]) not in known_before)

    _CONTRACT_JOB.update(phase="items", done=0, total=len(todo))
    fetched = 0
    pending_ck = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=CONTRACT_ITEM_WORKERS) as pool:
        futs = {pool.submit(_fetch_contract_items, o["contract_id"]): o for o in todo}
        for fut in concurrent.futures.as_completed(futs):
            o = futs[fut]
            got = fut.result()
            if got is not None:
                o["item"], o["buy_item"], o["n_lines"], o["buy_item_checked"] = got
                fetched += 1
                pending_ck.append(o)
            _CONTRACT_JOB["done"] = _CONTRACT_JOB.get("done", 0) + 1
            if len(pending_ck) >= CONTRACT_CHECKPOINT_EVERY:
                with _CONTRACT_STORE_LOCK:
                    contract_core.merge_scan(store, pending_ck, complete=False)
                _contract_save(region, store)
                pending_ck = []

    _CONTRACT_JOB.update(phase="save")
    with _CONTRACT_STORE_LOCK:
        store, stats = contract_core.merge_scan(store, listed, complete=True)
        pruned = contract_core.prune(store)
    _contract_save(region, store)
    return {
        "region_id": region,
        "contracts_seen": len(rows),
        "new_contracts": n_new,
        "gone": stats["gone"],
        "items_fetched": fetched,
        "pruned": pruned,
        "scanned_at": store.get("updated_at"),
        "elapsed_s": round(time.time() - started, 1),
    }


def _contract_job_run(region, trigger):
    ok = False
    try:
        info = _contract_scan_region(region)
        _CONTRACT_JOB.update(status="done", phase=None, result=info,
                             finished_at=time.time(), error=None)
        ok = True
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _CONTRACT_JOB.update(status="error", phase=None, finished_at=time.time(),
                             error=f"{type(e).__name__}: {e}")
    finally:
        _CONTRACT_LOCK.release()
    # A successful sentry-triggered scan hands off to the Industry pass:
    # do_ind_scan prices rows against the contract store, so running the two
    # scans concurrently would price Industry against the previous interval.
    # The spawn happens after the lock release — it never holds the contract
    # lock while starting anything — and an errored scan skips it entirely.
    if ok and trigger == "sentry":
        _ind_sentry_spawn()


def _contract_job_state():
    j = dict(_CONTRACT_JOB)
    j.pop("thread", None)
    return j


def _sentry_cfg():
    """The configured scan schedule: interval in hours (0 = off) and the
    explicit ``armed`` flag from the settings panel's Arm/Disarm toggle. The
    blob is deployment-global, like the contract store itself. A missing or
    malformed blob falls back to the defaults — hourly but disarmed, so a
    fresh deploy never scans on its own until the user arms it."""
    cfg = _glob_kv_load(SENTRY_CONFIG_KEY, SENTRY_CONFIG_PATH, None)
    out = {"interval_hours": SENTRY_DEFAULT_INTERVAL, "armed": False}
    if isinstance(cfg, dict):
        try:
            hours = int(cfg.get("interval_hours"))
        except (TypeError, ValueError):
            hours = SENTRY_DEFAULT_INTERVAL
        if hours == 0 or hours in SENTRY_INTERVAL_CHOICES:
            out["interval_hours"] = hours
        out["armed"] = cfg.get("armed") is True
    return out


def _sentry_save_cfg(interval_hours, armed):
    _glob_kv_save(SENTRY_CONFIG_KEY, SENTRY_CONFIG_PATH,
                  {"interval_hours": interval_hours, "armed": bool(armed)})


def _sentry_reschedule():
    """(Re)set the deadline from the current config — call after a manual
    scan, a settings change or boot. Armed (and an interval picked) starts
    the clock now: the first scan lands one interval out. Disarmed or an
    interval of 0 leaves the deadline at 0. Takes _SENTRY_LOCK so a tick
    already in flight (which read the config before this call) cannot
    overwrite the fresh deadline with the old interval's."""
    global _SENTRY_NEXT_TS
    with _SENTRY_LOCK:
        cfg = _sentry_cfg()
        hours = cfg["interval_hours"]
        _SENTRY_NEXT_TS = time.time() + hours * 3600 if hours and cfg["armed"] else 0.0
    _SENTRY_WAKE.set()


def _sentry_view():
    """The schedule as the page sees it: configured interval, the Arm/Disarm
    flag, the live deadline epoch (null when paused or off) and the UI's
    choices."""
    cfg = _sentry_cfg()
    return {"interval_hours": cfg["interval_hours"],
            "armed": cfg["armed"],
            "next_scan": _SENTRY_NEXT_TS or None,
            "choices": list(SENTRY_INTERVAL_CHOICES)}


def _contract_scan_start(trigger):
    """Start a scan while _CONTRACT_LOCK is held (the caller acquires it; the
    job thread releases it when done). ``trigger`` — "manual" or "sentry" —
    is recorded on the job so the page can tell a click from the loop."""
    _CONTRACT_JOB.clear()
    _CONTRACT_JOB.update(status="running", phase="list", done=0, total=0,
                         started_at=time.time(), region_id=CONTRACT_REGION,
                         trigger=trigger)
    threading.Thread(target=_contract_job_run, args=(CONTRACT_REGION, trigger),
                     daemon=True, name="contract-scan").start()
    return _contract_job_state()


def do_contract_market_refresh(q):
    """Start a scan (the user's click). Returns at once; the page polls
    /api/contract_market/status. A second click while one runs just reports
    the running scan. A manual scan never flips the sentry's Arm/Disarm
    state — it only restarts the clock when the sentry is already armed, so
    the background schedule keeps flowing from the moment the data is fresh."""
    if not _CONTRACT_LOCK.acquire(blocking=False):
        return {"started": False, "job": _contract_job_state()}
    job = _contract_scan_start("manual")
    _sentry_reschedule()
    return {"started": True, "job": job}


def do_contract_market_status(q):
    return {"job": _contract_job_state(), "sentry": _sentry_view()}


def _ind_sentry_accounts():
    """Accounts with a saved Industry scan — the first manual Scan opts an
    account in; the sentry re-runs those headless on the contract schedule.
    An account that never opened the Industry tab is left alone."""
    out = []
    for acct in _snapshot_accounts():
        try:
            if _load_last_scan(acct, "ind") is not None:
                out.append(acct)
        except Exception:   # noqa: BLE001
            continue
    return out


def _ind_sentry_q(acct):
    """Rebuild the query do_ind_scan expects from the account's saved prefs —
    the same knobs the frontend's indParams() sends, headless. Values are
    lists, like parse_qs produces. Defaults mirror the Industry tab's HTML
    defaults (all groups, Jita, 0% job cost); sales_tax/broker fall back to
    the derived global prefs (stored as fractions, ×100 back to percent) the
    page itself uses, then to the HTML defaults. No ``relists`` key:
    _ind_relists measures the account's own order history instead; no
    ``refresh_sde``: the SDE cache refresh belongs to the scheduled sweep."""
    prefs = prefs_all(acct) or {}

    def pct(key, frac_key, default):
        v = prefs.get(key)
        if (v is None or v == "") and frac_key:
            frac = prefs.get(frac_key)
            if isinstance(frac, (int, float)) and not isinstance(frac, bool):
                v = f"{frac * 100:g}"
        return str(v) if v is not None and v != "" else default

    q = {
        "market_group": [str(prefs.get("ind.market_group") or "all")],
        "station": [str(prefs.get("ind.station") or JITA_STATION_ID)],
        "job_rate": [pct("ind.job_rate", None, "0")],
        "sales_tax": [pct("ind.sales_tax", "tax", "7.5")],
        "broker": [pct("ind.broker", "broker", "3.0")],
        "runs": ["1"],
        "favorites": [json.dumps(favorites_all(acct))],
    }
    page_char = prefs.get("page_char")
    if isinstance(page_char, dict) and page_char.get("ind") is not None:
        q["char_id"] = [str(page_char["ind"])]
    return q


def _ind_skills_regression(acct, result):
    """True when a fresh scan lost skill knowledge the saved scan had (the
    ESI token died and the skill profile came back empty): the fill job's
    first act is to save the scan, so starting one would overwrite the last
    good blob — with its buildable flags stripped — on the way to scoring
    tradeability. The caller then skips the fill; the saved scan survives to
    the next pass, which retries with (hopefully) working skills."""
    if result.get("skills_known", True):
        return False
    saved = _load_last_scan(acct, "ind")
    return bool(isinstance(saved, dict) and saved.get("skills_known"))


def _ind_sentry_run():
    """Headless Industry pass for every opted-in account, one after another —
    the same full scan the browser runs, minus the browser: no relists param
    (measured from the account's own history), no SDE refresh, no _SCAN_SLOTS
    (only the SSE handler takes those; the sentry must not queue behind a
    full browser). An account whose browser scan is in flight or whose
    tradeability fill is still running is skipped this round — the next
    interval retries. Each account's failure is isolated: one bad scan never
    sinks the others'. Released in finally like _contract_job_run: the
    spawner holds _IND_SENTRY_LOCK until the whole pass is done."""
    try:
        for acct in _ind_sentry_accounts():
            try:
                if not acct.characters:
                    continue          # nothing to scan against (logged out?)
                if getattr(acct, "account_id", None) in _IND_BROWSER_SCANNING:
                    continue          # the browser is mid-scan on this account
                job = _ind_fill_job(acct)
                if job is not None and job.status == "running":
                    continue          # a tradeability fill is still running
                result = do_ind_scan(_ind_sentry_q(acct), emit=None, acct=acct)
                if _ind_skills_regression(acct, result):
                    continue          # keep the last good scan on disk
                _start_ind_fill(acct, result)
            except Exception:   # noqa: BLE001
                traceback.print_exc()
    finally:
        _IND_SENTRY_LOCK.release()


def _ind_sentry_spawn():
    """Start the headless Industry pass when its lock is free — called by the
    contract job thread after a successful sentry-triggered scan, once
    _CONTRACT_LOCK is already released (no nesting, no inversion). Non-
    blocking like the old tick: when a browser pass holds the lock, Industry
    waits for the next interval instead of queueing. Returns whether the pass
    started; a Thread.start failure hands the lock back and is swallowed."""
    if not _IND_SENTRY_LOCK.acquire(blocking=False):
        return False
    try:
        threading.Thread(target=_ind_sentry_run, daemon=True,
                         name="ind-sentry").start()
    except Exception:   # noqa: BLE001
        _IND_SENTRY_LOCK.release()
        traceback.print_exc()
        return False
    return True


def _sentry_tick():
    """One loop iteration: re-read the config (a settings change — including
    pausing or turning the schedule off — applies without a restart) and,
    when armed and a scan is due and the lock is free, start one. Returns
    True when a scan was started. A due tick that finds the lock busy (a
    manual scan running) skips and pushes the deadline a full interval out
    rather than fight for it.
    Industry rides the same deadline but not this code: a successful
    sentry-triggered contract scan spawns the headless Industry pass when the
    job finishes (see _contract_job_run / _ind_sentry_spawn), so Industry
    prices against the contract data the scan just refreshed — and a tick
    that skips because the contract lock is busy defers Industry too.
    The whole read-decide-write sequence runs under _SENTRY_LOCK, so a
    settings change landing mid-tick cannot be overwritten: _sentry_reschedule
    takes the same lock, so it either runs before the tick (which then sees
    the fresh deadline and does nothing) or after (and its write wins)."""
    global _SENTRY_NEXT_TS
    with _SENTRY_LOCK:
        cfg = _sentry_cfg()
        hours = cfg["interval_hours"]
        if not hours or not cfg["armed"]:
            _SENTRY_NEXT_TS = 0.0
            return False    # off or paused: no clock runs
        now = time.time()
        if not _SENTRY_NEXT_TS:
            # Armed but no deadline (boot, or the config flipped outside the
            # API): start the clock now — the first scan lands one interval
            # out, like arming from the settings panel.
            _SENTRY_NEXT_TS = now + hours * 3600
            return False
        if _SENTRY_NEXT_TS > now:
            return False
        if not _CONTRACT_LOCK.acquire(blocking=False):
            _SENTRY_NEXT_TS = now + hours * 3600
            return False
        _contract_scan_start("sentry")
        _SENTRY_NEXT_TS = now + hours * 3600
        return True


def _bg_contract_sentry_loop():
    """Background loop: keeps the contract store fresh on the schedule picked
    in Settings (the "sentry"). Paused until the user arms it there — the
    arm/disarm flag persists, so a restart keeps the state it was left in
    (a fresh deploy is paused and never spends ESI calls on its own; an
    armed sentry scans on across restarts). Every tick re-reads the config,
    so changing, pausing or turning off the schedule applies without a
    restart."""
    time.sleep(30)   # let the server finish booting before the first tick
    while True:
        _SENTRY_WAKE.clear()
        try:
            _sentry_tick()
        except Exception:
            traceback.print_exc()
        # Sleep until the deadline, waking early if something arms or pauses
        # it (_sentry_reschedule) — then re-read the deadline rather than
        # sleep past it. Paused (0.0) parks on the wake event with an
        # occasional poll, so an arm is noticed at once and nothing else
        # ever needs to fire.
        while True:
            deadline = _SENTRY_NEXT_TS
            if not deadline:
                if _SENTRY_WAKE.wait(300):
                    _SENTRY_WAKE.clear()
                continue
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            if _SENTRY_WAKE.wait(remaining):
                _SENTRY_WAKE.clear()
                continue


def do_sentry_status(q):
    """The sentry's schedule for the settings panel: configured interval,
    the Arm/Disarm flag, live deadline (null when paused or off) and the
    UI's choices."""
    return _sentry_view()


def do_sentry_set(q):
    """Save the schedule from the settings panel. Both fields are optional —
    a missing one keeps its current value, so the interval dropdown and the
    Arm/Disarm toggle can post independently. Arming (or changing the
    interval while already armed) starts the clock now: the first scan lands
    one interval out. Disarming or an interval of 0 stops it; a manual scan
    never flips ``armed``."""
    cfg = _sentry_cfg()
    changed = False
    if "interval_hours" in q:
        raw = (q.get("interval_hours") or [""])[0]
        try:
            hours = int(raw)
        except (TypeError, ValueError):
            raise LPError("Invalid scan interval.")
        if hours != 0 and hours not in SENTRY_INTERVAL_CHOICES:
            raise LPError("Invalid scan interval.")
        cfg["interval_hours"] = hours
        changed = True
    if "armed" in q:
        raw = str((q.get("armed") or [""])[0]).strip().lower()
        if raw in ("1", "true", "yes", "on"):
            cfg["armed"] = True
        elif raw in ("0", "false", "no", "off", ""):
            cfg["armed"] = False
        else:
            raise LPError("Invalid armed state.")
        changed = True
    if not changed:
        raise LPError("Nothing to set.")
    _sentry_save_cfg(cfg["interval_hours"], cfg["armed"])
    _sentry_reschedule()
    return _sentry_view()


def _contract_window(q):
    try:
        w = int((q.get("window_days") or [30])[0])
    except (ValueError, TypeError):
        w = 30
    return w if w in CONTRACT_WINDOWS else 30


_CRAFTABLE_IDS = {}                    # SDE built_at -> (product ids, blueprint ids)
_STRUCTURE_ONLY_IDS = {}               # SDE built_at -> capital-hull product ids


def _craftable_ids():
    """(manufacturable product type_ids, their blueprint type_ids) from the
    local SDE, or None when no SDE has been built yet (the contracts tab never
    triggers that download: the Industry scan does)."""
    if ind_core.sde_age_seconds(CACHE_DIR) is None:
        return None
    try:
        conn = ind_core.connect_sde(CACHE_DIR)
    except Exception:  # noqa: BLE001
        return None
    try:
        stamp = ind_core.sde_meta(conn).get("built_at")
        got = _CRAFTABLE_IDS.get(stamp)
        if got is None:
            prods, bps = set(), set()
            for r in conn.execute("SELECT blueprint_id, product_id FROM products "
                                  "WHERE activity_id = ?", [ind_core.ACT_MANUFACTURING]):
                prods.add(r["product_id"])
                bps.add(r["blueprint_id"])
            got = _CRAFTABLE_IDS[stamp] = (prods, bps)
        return got
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()


def _structure_only_ids():
    """Product type_ids that only build in a low/null-sec structure (capital
    hulls, see contract_core.STRUCTURE_ONLY_GROUPS), from the local SDE; an
    empty set without one."""
    if ind_core.sde_age_seconds(CACHE_DIR) is None:
        return set()
    try:
        conn = ind_core.connect_sde(CACHE_DIR)
    except Exception:  # noqa: BLE001
        return set()
    try:
        stamp = ind_core.sde_meta(conn).get("built_at")
        got = _STRUCTURE_ONLY_IDS.get(stamp)
        if got is None:
            groups = sorted(contract_core.STRUCTURE_ONLY_GROUPS)
            marks = ", ".join("?" for _ in groups)
            got = _STRUCTURE_ONLY_IDS[stamp] = {
                r["type_id"] for r in conn.execute(
                    f"SELECT type_id FROM types WHERE group_id IN ({marks})", groups)}
        return got
    except Exception:  # noqa: BLE001
        return set()
    finally:
        conn.close()


def do_contract_market(q):
    """The price table: per-type evidence (what sold, for how much, how fast)
    for the most-evidenced types, plus scan metadata. Limited to things a
    player can manufacture: Jita's contract
    feed is dominated by abyssal/mutated modules, whose rolls share one type
    id, so their prices aren't comparable, and nobody can build them."""
    window = _contract_window(q)
    store = _contract_load(CONTRACT_REGION)
    signals = _contract_signals(CONTRACT_REGION, window)
    # Blueprint copies are left out too: a 1-run and a 10-run copy share a
    # type id, so per-copy prices aren't comparable, and they aren't what you
    # sell after a build.
    signals = {k: s for k, s in signals.items() if not s["bpc"]}
    craftable = _craftable_ids()
    if craftable is not None:
        prods = craftable[0]
        signals = {k: s for k, s in signals.items() if s["type_id"] in prods}
    ranked = sorted(signals.items(),
                    key=lambda kv: (kv[1]["n_sold"], kv[1]["n_listed"]), reverse=True)
    rows = []
    for key, s in ranked[:CONTRACT_TABLE_LIMIT]:
        rows.append({"key": key, **s})
    ids = sorted({r["type_id"] for r in rows})
    names = resolve_names(ids, SESSION, CACHE_DIR) if ids else {}
    for r in rows:
        r["name"] = names.get(r["type_id"]) or f"Type {r['type_id']}"
    contracts = store.get("contracts") or {}
    return {
        "region_id": CONTRACT_REGION,
        "window_days": window,
        "scans": int(store.get("scans") or 0),
        "since": store.get("since"),
        "updated_at": store.get("updated_at"),
        "coverage_days": contract_core.coverage_days(store, window_days=window),
        "n_contracts": len(contracts),
        "n_types": len(signals),
        "n_proven": sum(1 for s in signals.values() if s["proven"]),
        "craftable_only": craftable is not None,
        "rows": rows,
        "job": _contract_job_state(),
        "sentry": _sentry_view(),
    }


def do_contract_market_type(q):
    """Evidence behind one row: that type's contracts (listed / sold / expired)."""
    key = (q.get("key") or [""])[0]
    store = _contract_load(CONTRACT_REGION)
    now = datetime.datetime.now(datetime.timezone.utc)
    out = []
    with _CONTRACT_STORE_LOCK:
        for o in (store.get("contracts") or {}).values():
            it = contract_core.item_of(o)
            if it is None or contract_core.signal_key(it["type_id"], it.get("bpc")) != key:
                continue
            up = contract_core.unit_price(o)
            if up is None:
                continue
            out.append({"contract_id": o["contract_id"], "type": o.get("type"),
                        "qty": it["qty"], "unit_price": up, "price": o["price"],
                        "outcome": contract_core.outcome(o, now),
                        "observed_at": o.get("observed_at"), "gone_at": o.get("gone_at"),
                        "date_expired": o.get("date_expired")})
    out.sort(key=lambda c: c.get("gone_at") or c.get("observed_at") or "", reverse=True)
    return {"key": key, "contracts": out[:100]}


def do_contract_opportunities(q):
    """What to craft now: the account's last Industry scan × the contract
    signal. ``wallet`` comes from the page (the Industry character's wallet,
    the same figure the Industry tab's affordability filter uses)."""
    acct = current_account()
    if acct is None or not acct.characters:
        return {"state": "login"}
    scan = _load_last_scan(acct, "ind")
    if not scan or not scan.get("rows") or scan.get("favorites_only") or scan.get("owned_only"):
        return {"state": "no_scan"}
    window = _contract_window(q)
    try:
        wallet = float((q.get("wallet") or [""])[0])
    except (ValueError, TypeError):
        wallet = None
    # Capital hulls only build in a low/null-sec structure: left out unless
    # the player says they have one.
    capitals = (q.get("capitals") or ["0"])[0] in ("1", "true", "on")
    store = _contract_load(CONTRACT_REGION)
    signals = _contract_signals(CONTRACT_REGION, window)
    # More than the page shows (10): its "regular buyers only" toggle filters
    # client-side and still needs a full list to pick from.
    res = contract_core.craft_opportunities(
        scan["rows"], signals, wallet=wallet, limit=30,
        structure_only=None if capitals else _structure_only_ids())
    res.update({
        "state": "ok",
        "wallet": wallet,
        "window_days": window,
        "scans": int(store.get("scans") or 0),
        "coverage_days": contract_core.coverage_days(store, window_days=window),
        "ind_scanned_at": scan.get("scanned_at"),
        "ind_station": scan.get("station_name"),
        "ind_group": scan.get("market_group"),
        "ind_count": len(scan.get("rows") or []),
        "ind_char_name": scan.get("char_name"),
        "ind_skills_known": scan.get("skills_known"),
        "capitals": capitals,
        "reasons": contract_core.EXCLUDE_REASONS,
    })
    return res


# ── HTTP handler ────────────────────────────────────────────────────────────

# Clean URLs the SPA uses for each tab — all serve the app shell so a refresh
# or bookmark on any module reloads straight back into it.
TAB_ROUTES = {"/lp", "/arbitrage", "/arb", "/industry", "/ind",
              "/character", "/char", "/notes", "/exploration", "/exp",
              "/abyss", "/aby", "/mining", "/mine", "/combat",
              "/contracts", "/contract"}

_GET_ROUTES = {
    "/api/corps": lambda q: get_npc_corps(),
    "/api/detail": do_detail,
    "/api/history": do_history,
    "/api/ind/groups": do_ind_groups,
    "/api/ind/liquidity": do_ind_liquidity,
    "/api/ind/fill-status": do_ind_fill_status,
    "/api/ind/detail": do_ind_detail,
    "/api/ind/sell-analysis": do_ind_sell_analysis,
    "/api/ind/bpo-search": do_ind_bpo_search,
    "/api/ind/builds": do_ind_builds_list,
    "/api/ind/summary": do_ind_summary,
    "/api/ind/stats": do_ind_stats,
    "/api/ind/research": do_ind_research,
    "/api/auth/switch": do_auth_switch,
    "/api/char/data": do_char_data,
    "/api/char/wallet-history": do_wallet_history,
    "/api/track/status": do_track_status,  # noqa: F821
    "/api/track/sessions": do_track_sessions,  # noqa: F821
    "/api/track/session": do_track_session,  # noqa: F821
    "/api/notes": do_notes_list,
    "/api/mining/summary": do_mining_summary,
    "/api/mining/market": do_mining_market,
    "/api/mining/sites": do_mining_sites,
    "/api/combat/sites": do_combat_sites,
    "/api/contract_market": do_contract_market,
    "/api/contract_market/status": do_contract_market_status,
    "/api/contract_market/type": do_contract_market_type,
    "/api/contract_market/opportunities": do_contract_opportunities,
    "/api/sentry": do_sentry_status,
    "/api/ui/pilots": do_ui_pilots,
    "/api/settings": do_settings,
    # Auth login/status/logout are handled explicitly in do_GET so they can
    # issue, refresh, or clear browser cookies.
}

# Uniform POST endpoints: take the merged query/body params, return a JSON dict.
# (Routes needing the raw body or the current account stay inline in do_POST.)
_POST_ROUTES = {
    "/api/prefs": do_prefs,
    "/api/favorites": do_favorites,
    "/api/profiles/save": do_profiles_save,
    "/api/profiles/delete": do_profiles_delete,
    "/api/notes/save": do_notes_save,
    "/api/notes/delete": do_notes_delete,
    "/api/track/start": do_track_start,  # noqa: F821
    "/api/track/pause": do_track_pause,  # noqa: F821
    "/api/track/resume": do_track_resume,  # noqa: F821
    "/api/track/stop": do_track_stop,  # noqa: F821
    "/api/track/scanned": do_track_scanned,  # noqa: F821
    "/api/track/cargo": do_track_cargo,  # noqa: F821
    "/api/track/cargo/fetch": do_track_cargo_fetch,  # noqa: F821
    "/api/track/note": do_track_note,  # noqa: F821
    "/api/track/hide": do_track_hide,  # noqa: F821
    "/api/track/session/update": do_track_session_update,  # noqa: F821
    "/api/track/session/delete": do_track_session_delete,  # noqa: F821
    "/api/ind/builds/save": do_ind_builds_save,
    "/api/ind/builds/delete": do_ind_builds_delete,
    "/api/ind/builds/archive": do_ind_builds_archive,
    "/api/ind/builds/stop": do_ind_builds_stop,
    "/api/ind/builds/edit": do_ind_builds_edit,
    "/api/ind/builds/link": do_ind_builds_link,
    "/api/ind/builds/sell/abandon": do_ind_builds_sell_abandon,
    "/api/ui/waypoint": do_ui_waypoint,
    "/api/mining/scan": do_mining_scan,
    "/api/combat/scan": do_combat_scan,
    "/api/contract_market/refresh": do_contract_market_refresh,
    "/api/sentry": do_sentry_set,
}

# Session cookie + the endpoints reachable without one (multi-user mode). The app
# shell and the login handshake must stay public; everything else needs a session.
_COOKIE_NAME = "emt_sid"
_OAUTH_COOKIE_PREFIX = "emt_oauth_"
# /api/auth/logout is public so it always clears the browser cookie, even when
# the session is already gone/expired (otherwise a stale cookie could never be
# cleared — the gate would 401 the logout before it ran).
_PUBLIC_PATHS = ({"/", "/favicon.ico", "/callback", "/api/corps",
                  "/api/auth/login", "/api/auth/status", "/api/auth/logout"} | TAB_ROUTES)
_MAX_BODY = 2 * 1024 * 1024  # reject request bodies larger than 2 MiB


def _cookie_header(sid):
    secure = "; Secure" if _callback_url().startswith("https") else ""
    return (f"{_COOKIE_NAME}={sid}; HttpOnly; Path=/; SameSite=Lax; "
            f"Max-Age={_SESSION_TTL}{secure}")


def _expire_cookie_header():
    """A Set-Cookie that clears the session cookie in the browser (logout)."""
    secure = "; Secure" if _callback_url().startswith("https") else ""
    return f"{_COOKIE_NAME}=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0{secure}"


def _oauth_cookie_header(state, nonce, max_age=_PKCE_TTL):
    secure = "; Secure" if _callback_url().startswith("https") else ""
    return (f"{_OAUTH_COOKIE_PREFIX}{state}={nonce}; HttpOnly; Path=/callback; "
            f"SameSite=Lax; Max-Age={max_age}{secure}")


# Cap concurrent scans so a burst / crawler on the public URL can't pile up
# unbounded worker threads on the threaded http.server. Excess requests get 503.
_MAX_CONCURRENT_SCANS = 8
_SCAN_SLOTS = threading.BoundedSemaphore(_MAX_CONCURRENT_SCANS)

# Long-lived SSE nudge streams each hold a worker thread; cap them independently
# of scans so a burst of tabs can't exhaust the thread pool.
_MAX_CHAR_STREAMS = 64
_STREAM_SLOTS = threading.BoundedSemaphore(_MAX_CHAR_STREAMS)
_CHAR_STREAM_HEARTBEAT = 25  # seconds between keep-alive comments


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send_json(self, obj, status=200, set_cookie=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    _MIME = {".css": "text/css", ".js": "application/javascript",
             ".json": "application/json", ".svg": "image/svg+xml",
             ".png": "image/png", ".ico": "image/x-icon"}

    def _serve_static(self, rel):
        target = (_STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(_STATIC_DIR.resolve())):
            self.send_error(403)
            return
        if not target.is_file():
            self.send_error(404)
            return
        data = target.read_bytes()
        ext = target.suffix.lower()
        ct = self._MIME.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location, set_sid=None, oauth_state=None):
        self.send_response(302)
        self.send_header("Location", location)
        if set_sid:
            self.send_header("Set-Cookie", _cookie_header(set_sid))
        if oauth_state:
            self.send_header("Set-Cookie", _oauth_cookie_header(oauth_state, "", 0))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cookies(self):
        jar = {}
        for part in (self.headers.get("Cookie", "") or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                jar[k.strip()] = v.strip()
        return jar

    def _setup_request(self):
        """Resolve the request's Account into the per-thread context. Legacy mode
        always uses the single implicit account; multi-user resolves the cookie."""
        _REQUEST.account = None
        if not pg_store.enabled():
            _REQUEST.account = _LEGACY_ACCOUNT
            return
        try:
            _REQUEST.account = _resolve_session(self._cookies().get(_COOKIE_NAME))
        except Exception:  # noqa: BLE001 — never let a session-store hiccup 500
            _REQUEST.account = None

    def _gate(self, path):
        """In multi-user mode, reject non-public requests without a session.

        Static assets stay public: the app shell served at "/" pulls its own
        CSS/JS from /static/, and without them the login screen can't even
        render (every asset would 401). Path traversal is blocked in
        _serve_static, so exposing the static tree carries no extra risk."""
        if path.startswith("/static/"):
            return True
        if pg_store.enabled() and path not in _PUBLIC_PATHS and current_account() is None:
            self._send_json({"error": "Log in with EVE to continue.",
                             "login_required": True}, 401)
            return False
        return True

    def _handle_auth_login(self, q):
        nonce = secrets.token_urlsafe(32)
        sid = self._cookies().get(_COOKIE_NAME) if pg_store.enabled() else None
        result = do_auth_login(q, browser_nonce=nonce, session_id=sid)
        state = parse_qs(urlparse(result["url"]).query)["state"][0]
        self._send_json(result, set_cookie=_oauth_cookie_header(state, nonce))

    def _handle_callback(self, q):
        """EVE SSO redirect target: validate state, exchange the code for tokens,
        attach the character to an account, mint a session cookie, bounce back."""
        if "error" in q:
            self._send_html(f"<h2>EVE login failed</h2><p>{html.escape(q['error'][0])}</p>"
                            "<p><a href='/'>Back to app</a></p>")
            return
        state = q.get("state", [""])[0]
        code = q.get("code", [""])[0]
        cookies = self._cookies()
        acct = current_account()
        sid = cookies.get(_COOKIE_NAME) if pg_store.enabled() else None
        with _PKCE_LOCK:
            handshake = _PKCE.get(state)
            valid = (
                handshake is not None and bool(code)
                and 0 <= time.time() - handshake["ts"] <= _PKCE_TTL
                and secrets.compare_digest(
                    handshake["browser_nonce"],
                    cookies.get(_OAUTH_COOKIE_PREFIX + state, ""))
                and handshake["session_id"] == sid
                and handshake["account_id"] == (
                    acct.account_id if acct is not None else None)
                and handshake["intent"] == ("link" if acct is not None else "login")
            )
            if valid:
                _PKCE.pop(state)
        if not valid:
            self._send_html("<h2>EVE login failed</h2><p>Invalid or expired login "
                            "request. Please try again.</p><p><a href='/'>Back to app</a></p>")
            return
        try:
            client_id = _eve_client_id()
            tok = sso_core.exchange_code(client_id, handshake["redirect_uri"],
                                         code, handshake["verifier"], SESSION)
            claims = sso_core.decode_jwt_payload(tok["access_token"])
            cid = claims["character_id"]
            # Which account does this character join? An existing session's
            # account (adding a character), else the account this character is
            # already known to belong to (re-login), else a brand-new account.
            acct = current_account()
            if acct is None:
                account_id = pg_store.char_account_get(cid) if pg_store.enabled() else None
                acct = _get_account_by_id(account_id) if account_id is not None else None
                if acct is None:
                    acct = Account(cid)
            elif pg_store.enabled():
                # Linking a character that already belongs to another account:
                # merge the two rather than fork it into this one (which strands
                # all of the other account's data behind the character).
                owner_id = pg_store.char_account_get(cid)
                if owner_id is not None and owner_id != acct.account_id:
                    owner = _get_account_by_id(owner_id)
                    if owner is not None and owner is not acct and owner.characters:
                        acct = _merge_accounts(*_pick_survivor(owner, acct))
            with acct.lock:
                if acct.account_id is None:
                    acct.account_id = cid
                acct.characters[cid] = {
                    "character_id": cid,
                    "name": claims["name"],
                    "scopes": claims.get("scopes", []),
                    "refresh_token": tok["refresh_token"],
                    "access_token": tok["access_token"],
                    "expires_at": time.time() + int(tok.get("expires_in", 1200)),
                }
                if acct.active_char_id is None:
                    acct.active_char_id = cid
                _persist_account(acct)
            with _REGISTRY_LOCK:
                _ACCOUNTS[acct.account_id] = acct
            _refresh_skill_profile(acct, cid)
            _refresh_char_blueprints(acct, cid)
            set_sid = None
            if pg_store.enabled():
                existing = self._cookies().get(_COOKIE_NAME)
                if not existing or _resolve_session(existing) is not acct:
                    set_sid = _new_session(acct)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            self._send_html(f"<h2>EVE login failed</h2><p>{html.escape(f'{type(e).__name__}: {e}')}</p>"
                            "<p><a href='/'>Back to app</a></p>")
            return
        self._redirect("/", set_sid, oauth_state=state)

    def _sse_emit(self, data):
        """Write one SSE ``data:`` frame. Returns False once the socket is gone
        (so streaming loops can stop); scan callers ignore the return value."""
        try:
            self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _sse_comment(self, text=""):
        """Write an SSE comment line (``: ...``) — used as a keep-alive heartbeat
        and the earliest detection of a browser that has closed the stream."""
        try:
            self.wfile.write(f": {text}\n\n".encode())
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _handle_sse_scan(self, q, scan_fn, tag):
        if not _SCAN_SLOTS.acquire(blocking=False):
            self._send_json({"error": "Server busy — too many scans in progress. "
                             "Try again in a moment."}, 503)
            return
        # Mark this account's browser Industry scan in flight so the headless
        # sentry skips it this round; discarded in finally. Unauthenticated
        # requests are not marked (their scans fail the login check anyway).
        ind_scanning = False
        ind_key = None
        if tag == "ind":
            acct = current_account()
            if acct is not None:
                ind_key = getattr(acct, "account_id", None)
                _IND_BROWSER_SCANNING.add(ind_key)
                ind_scanning = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            emit = self._sse_emit
            try:
                result = scan_fn(q, emit=emit)
                # A full Industry scan hands off to the background tradeability
                # fill BEFORE the result streams out, so the page's first
                # fill-status poll already finds the job. The job saves the scan
                # — unless the scan lost skill knowledge the saved scan had, in
                # which case that save would clobber the last good blob.
                if tag == "ind" and not result.get("favorites_only") and not result.get("owned_only"):
                    if not _ind_skills_regression(current_account(), result):
                        _start_ind_fill(current_account(), result)
                emit({"type": "result", **result})
                if tag == "lp":
                    _save_last_scan(current_account(), "lp", result)
            except LPError as e:
                print(f"[{tag}] LPError: {e}", file=sys.stderr)
                emit({"type": "error", "error": str(e)})
            except Exception as e:  # noqa: BLE001
                traceback.print_exc(file=sys.stderr)
                emit({"type": "error", "error": f"{type(e).__name__}: {e}"})
        finally:
            if ind_scanning:
                _IND_BROWSER_SCANNING.discard(ind_key)
            _SCAN_SLOTS.release()

    def _handle_arb_scan(self, q):
        self._handle_sse_scan(q, do_arb_scan, "arb")

    def _handle_char_stream(self):
        """SSE stream. Pushes a ``sync`` event to the browser (a) whenever the
        background refresh detects new data for this account (``changed:true`` →
        the browser re-pulls /api/char/data) and (b) once per background sweep so
        every client re-publishes the shared, server-defined ``next_sync_in``
        countdown in lockstep. A heartbeat comment every _CHAR_STREAM_HEARTBEAT
        seconds keeps the socket alive and reveals a closed browser."""
        acct = current_account()
        if acct is None or not acct.characters:
            self._send_json({"error": "Not logged in."}, 401)
            return
        if not _STREAM_SLOTS.acquire(blocking=False):
            self._send_json({"error": "Too many open streams — try again shortly."}, 503)
            return
        key = id(acct)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last_ver, last_sweep = _CHAR_PUBSUB.state(key)
            last_tr = _CHAR_PUBSUB.tracker_version(key)
            if not self._sse_emit({"type": "hello",
                                   "next_sync_in": round(_next_sync_in())}):
                return
            while True:
                ver, sweep = _CHAR_PUBSUB.wait(key, last_ver, last_sweep,
                                               _CHAR_STREAM_HEARTBEAT,
                                               last_tracker=last_tr)
                tr = _CHAR_PUBSUB.tracker_version(key)
                tracker_changed = tr != last_tr
                if tracker_changed:
                    # Tracker-only change (builds / ledger saved): the browser
                    # re-pulls just the board, not the whole character bundle.
                    last_tr = tr
                    if not self._sse_emit({"type": "tracker",
                                           "next_sync_in": round(_next_sync_in())}):
                        return
                if ver != last_ver or sweep != last_sweep:
                    changed = ver != last_ver
                    last_ver, last_sweep = ver, sweep
                    if not self._sse_emit({"type": "sync", "changed": changed,
                                           "next_sync_in": round(_next_sync_in())}):
                        return
                elif not tracker_changed and not self._sse_comment("ping"):
                    return
        finally:
            _STREAM_SLOTS.release()

    def do_GET(self):
        parsed = urlparse(self.path)
        q = parse_qs(parsed.query)
        try:
            self._setup_request()
            if not self._gate(parsed.path):
                return
            if parsed.path == "/" or parsed.path in TAB_ROUTES:
                self._send_html(INDEX_HTML)
            elif parsed.path.startswith("/static/"):
                self._serve_static(parsed.path[len("/static/"):])
            elif parsed.path == "/favicon.ico":
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(_FAVICON_SVG)))
                self.end_headers()
                self.wfile.write(_FAVICON_SVG)
            elif parsed.path == "/api/last-scan":
                acct = current_account()
                lp_data = _load_last_scan(acct, "lp")
                # Mid-fill, the running job's in-memory scan is fresher than its
                # last checkpoint.
                job = _ind_fill_job(acct) if acct is not None else None
                ind_data = job.snapshot() if job is not None and job.status == "running" else None
                if ind_data is None:
                    ind_data = _load_last_scan(acct, "ind")
                if ind_data and ind_data.get("rows"):
                    _patch_group_names(ind_data["rows"])
                self._send_json({"lp": lp_data, "ind": ind_data})
            elif parsed.path == "/api/scan":
                self._handle_sse_scan(q, do_scan, "lp")
            elif parsed.path == "/api/liquidity":
                self._handle_sse_scan(q, do_liquidity, "liq")
            elif parsed.path == "/api/char/stream":
                self._handle_char_stream()
            elif parsed.path == "/api/arb/scan":
                self._handle_arb_scan(q)
            elif parsed.path == "/api/ind/scan":
                self._handle_sse_scan(q, do_ind_scan, "ind")
            elif parsed.path == "/callback":
                self._handle_callback(q)
            elif parsed.path == "/api/auth/login":
                self._handle_auth_login(q)
            elif parsed.path == "/api/auth/status":
                st = do_auth_status(q)
                # Sliding expiration: re-issue the cookie with a fresh Max-Age on
                # each app load so an actively-used session doesn't hit the hard
                # 30-day cap. (last_seen is also refreshed server-side.)
                cookie = None
                if pg_store.enabled() and current_account() is not None:
                    sid = self._cookies().get(_COOKIE_NAME)
                    if sid:
                        cookie = _cookie_header(sid)
                self._send_json(st, set_cookie=cookie)
            elif parsed.path == "/api/auth/logout":
                result = do_auth_logout(q)
                expire = pg_store.enabled() and result.get("logged_out", True)
                self._send_json(result,
                                set_cookie=_expire_cookie_header() if expire else None)
            elif parsed.path in _GET_ROUTES:
                self._send_json(_GET_ROUTES[parsed.path](q))
            else:
                self._send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except LPError as e:
            self._send_json({"error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            try:
                self._send_json({"error": f"{type(e).__name__}: {e}"}, 500)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def do_POST(self):
        parsed = urlparse(self.path)
        q = parse_qs(urlparse(self.path).query)
        try:
            self._setup_request()
            if not self._gate(parsed.path):
                return
            length = int(self.headers.get("Content-Length", 0))
            if length > _MAX_BODY:
                self._send_json({"error": "request too large"}, 413)
                return
            body = self.rfile.read(length) if length else b""
            if body:
                try:
                    body_params = json.loads(body)
                    if isinstance(body_params, dict):
                        for k, v in body_params.items():
                            q.setdefault(k, []).append(str(v) if not isinstance(v, str) else v)
                except json.JSONDecodeError:
                    pass
            if parsed.path == "/api/save-scan":
                data = json.loads(body) if body else {}
                tab = data.get("tab", "")
                blob = data.get("blob")
                # LP only: the Industry scan is saved server-side by its
                # tradeability fill job — a browser copy (possibly stale or
                # mid-fill) must never overwrite it.
                if tab == "lp" and blob:
                    _save_last_scan(current_account(), tab, blob)
                self._send_json({"ok": True})
            elif parsed.path == "/api/orders/dismiss":
                event_id = q.get("id", [""])[0]
                if event_id:
                    _dismiss_order_event(current_account(), event_id)
                self._send_json({"ok": True})
            elif parsed.path in _POST_ROUTES:
                self._send_json(_POST_ROUTES[parsed.path](q))
            else:
                self._send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except LPError as e:
            # A user-facing / bad-request error is a 400, matching do_GET (and so
            # a rejected settings write surfaces cleanly instead of as a 500).
            self._send_json({"error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            try:
                self._send_json({"error": f"{type(e).__name__}: {e}"}, 500)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass


# ── Front-end ───────────────────────────────────────────────────────────────

_STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = (_STATIC_DIR / "index.html").read_text(encoding="utf-8").replace(
    "__VERSION__", __version__).replace("__FAVICON__", _FAVICON_B64)

# Full concatenation of all frontend source for test assertions.
_JS_DIR = _STATIC_DIR / "js"
FRONTEND_SOURCE = INDEX_HTML + "\n" + (
    (_STATIC_DIR / "style.css").read_text(encoding="utf-8") + "\n" +
    "\n".join((_JS_DIR / f).read_text(encoding="utf-8") for f in sorted(_JS_DIR.iterdir()) if f.suffix == ".js")
) if _JS_DIR.is_dir() else INDEX_HTML


def main():
    ap = argparse.ArgumentParser(description="EVE Market Tools web UI.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    global _SERVER_PORT
    _SERVER_PORT = args.port
    _warn_if_multi_replica()
    _startup_restore()

    url = f"http://{args.host if args.host != '0.0.0.0' else 'localhost'}:{args.port}"
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=get_npc_corps, daemon=True).start()
    threading.Thread(target=_sweep_loop, daemon=True).start()
    threading.Thread(target=_bg_char_refresh_loop, daemon=True).start()
    threading.Thread(target=_bg_location_poll_loop, daemon=True).start()  # noqa: F821
    threading.Thread(target=_bg_mining_poll_loop, daemon=True, name="mining-poll").start()
    threading.Thread(target=_bg_mining_sites_loop, daemon=True, name="mining-sites").start()
    threading.Thread(target=_bg_contract_sentry_loop, daemon=True,
                     name="contract-sentry").start()
    threading.Thread(target=_bg_combat_poll_loop, daemon=True, name="combat-poll").start()
    print(f"EVE Market Tools running at {url}", file=sys.stderr)
    print("Press Ctrl+C to stop.", file=sys.stderr)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", file=sys.stderr)
        server.shutdown()


if __name__ == "__main__":
    main()
