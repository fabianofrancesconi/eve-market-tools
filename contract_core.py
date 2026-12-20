"""Contract market — pure logic for the public-contract price signal.

EVE's public contract endpoints (no auth) expose every contract a player has
marked public in a region, for the last ~30 days. Most are ``item_exchange``
(buyout) and ``auction``. The contract-level ``price`` is the SELLER'S ASK for
the whole contract — not a fill — but for a **single-item** contract it is a
clean per-unit price point for an item the market often can't price well
(T2 blueprint copies, rigs, ships, PLEX).

This module is pure (no I/O) so the analysis is unit-testable: the web layer
fetches raw ESI rows, feeds them through :func:`normalize_contract` /
:func:`normalize_items`, accumulates them in a per-region store
(:func:`merge_observations`), and the UI reads :func:`analyze_series` /
:func:`reference_price`.

Store shape (one blob per region, persisted under the global KV key
``contract_market:<region_id>``)::

    {
      "region_id": 10000042,
      "updated_at": "2026-12-20T12:00:00Z",
      "scans": 42,
      "contracts": {
        "238449701": {
          "contract_id": 238449701,
          "type": "item_exchange",
          "price": 175000000.0,        # contract-level ask (total); None if absent
          "volume": 0.01,
          "title": "",
          "issuer_id": 624445101,
          "date_issued": "2026-11-22T12:46:43Z",
          "date_expired": "2026-12-20T12:46:43Z",
          "items": [{"type_id": 94072, "quantity": 1, "is_blueprint_copy": true}],
          "observed_at": "2026-12-20T11:58:00Z",   # first time WE saw it
          "last_seen":   "2026-12-20T11:58:00Z"    # last scan that listed it
        }
      }
    }
"""

from __future__ import annotations

import statistics
from datetime import datetime, timezone

# Contract fees (in-game rules): 1% of the sale, capped at 500,000 ISK.
# Unlike market sales there is NO sales tax and NO broker fee on top.
CONTRACT_FEE_RATE = 0.01
CONTRACT_FEE_CAP = 500_000.0

# Contract types that are item sales (the price signal). ``courier`` is
# logistics (reward + collateral, no item sale) — excluded from pricing.
SELLABLE_TYPES = ("item_exchange", "auction")


def contract_fee(gross):
    """ISK fee for a contract sale of ``gross`` ISK: 1%, capped at 500k.

    ``None`` in → ``None`` out (unknown price → no fee figure)."""
    if gross is None:
        return None
    return min(CONTRACT_FEE_RATE * gross, CONTRACT_FEE_CAP)


def normalize_contract(c, region_id=None):
    """One raw ESI list row → observation record (without items).

    Tolerates missing/extra fields; drops rows without a contract_id.
    ``price`` is the contract-level ask (``price`` for item_exchange,
    ``buyout`` for auction — ESI puts the ceiling there; the initial ``price``
    on auctions is the starting bid, so prefer ``buyout`` when present)."""
    cid = c.get("contract_id")
    if cid is None:
        return None
    ctype = c.get("type")
    price = c.get("price")
    if ctype == "auction" and c.get("buyout") is not None:
        price = c.get("buyout")
    return {
        "contract_id": cid,
        "region_id": region_id,
        "type": ctype,
        "price": float(price) if price is not None else None,
        "volume": float(c.get("volume") or 0.0),
        "title": c.get("title") or "",
        "issuer_id": c.get("issuer_id"),
        "date_issued": c.get("date_issued"),
        "date_expired": c.get("date_expired"),
        "items": [],
    }


def normalize_items(items):
    """Raw ESI items rows → [{type_id, quantity, is_blueprint_copy}].

    The public items endpoint carries NO per-item price — only type/qty — so a
    multi-item contract's total ``price`` cannot be attributed to items. That
    is why the price signal uses single-item contracts only."""
    out = []
    for it in items or []:
        tid = it.get("type_id")
        if tid is None:
            continue
        out.append({
            "type_id": tid,
            "quantity": float(it.get("quantity") or 0.0),
            "is_blueprint_copy": it.get("is_blueprint_copy"),
        })
    return out


def is_single_item(obs):
    """True when the observation is exactly one item line — the only case where
    the contract-level ask is a clean per-unit price for that item."""
    items = obs.get("items") or []
    return len(items) == 1 and items[0].get("type_id") is not None


def _parse_ts(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def merge_observations(store, new_obs, now_iso=None):
    """Fold freshly-fetched observations into a region store (mutates + returns
    it). Dedupes by contract_id: a re-observed contract updates ``last_seen``
    (still listed) and any changed fields, but keeps the original
    ``observed_at`` (when WE first saw it). ``store`` may be a fresh
    ``{"contracts": {}}`` dict. Returns (store, added_count)."""
    now_iso = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    contracts = store.setdefault("contracts", {})
    added = 0
    for obs in new_obs or []:
        if not obs or obs.get("contract_id") is None:
            continue
        key = str(obs["contract_id"])
        prev = contracts.get(key)
        if prev is None:
            rec = dict(obs)
            rec.setdefault("observed_at", now_iso)
            rec["last_seen"] = now_iso
            contracts[key] = rec
            added += 1
        else:
            prev["last_seen"] = now_iso
            # Refresh mutable fields (price can change on a live auction's buyout
            # ceiling; items were fetched once — keep the first non-empty copy).
            for f in ("price", "volume", "title", "date_expired"):
                if obs.get(f) is not None:
                    prev[f] = obs[f]
            if not prev.get("items") and obs.get("items"):
                prev["items"] = obs["items"]
    store["updated_at"] = now_iso
    store["scans"] = int(store.get("scans") or 0) + 1
    return store, added


def _window_cuts(obs, now, window_days):
    """A contract counts toward the signal while it was listed within the
    window: judged by ``last_seen`` (our freshest knowledge of it being up)."""
    if window_days is None:
        return True
    seen = _parse_ts(obs.get("last_seen")) or _parse_ts(obs.get("observed_at"))
    if seen is None:
        return False
    return (now - seen).total_seconds() <= window_days * 86400


def reference_price(type_id, store, now=None, window_days=14):
    """The industry-module signal: median per-unit ask for single-item
    contracts of ``type_id`` in this region, listed within ``window_days``.

    ``None`` when there is no clean price point in the window (the caller
    then has no contract channel for that product — same as no market)."""
    now = now or datetime.now(timezone.utc)
    prices = []
    for obs in (store.get("contracts") or {}).values():
        if not is_single_item(obs):
            continue
        if obs["items"][0]["type_id"] != type_id:
            continue
        if obs.get("price") is None:
            continue
        if not _window_cuts(obs, now, window_days):
            continue
        prices.append(obs["price"])
    if not prices:
        return None
    return float(statistics.median(prices))


def analyze_series(store, now=None, window_days=30):
    """Per-type price signal for the UI table.

    Returns ``{str(type_id): {n, min, median, max, sigma_pct, first_seen,
    last_seen, history: [{ts, price}]}}`` over single-item contracts listed
    within ``window_days``. ``sigma_pct`` is the population stdev as a percent
    of the median (price stability — None with fewer than 2 points or a zero
    median). Multi-item contracts are counted separately in ``n_multi`` (they
    prove demand for the bundle but carry no attributable price)."""
    now = now or datetime.now(timezone.utc)
    by_type = {}
    n_multi = 0
    for obs in (store.get("contracts") or {}).values():
        items = obs.get("items") or []
        if not items:
            continue
        if len(items) != 1:
            n_multi += 1
            continue
        if obs.get("price") is None:
            continue
        if not _window_cuts(obs, now, window_days):
            continue
        tid = str(items[0]["type_id"])
        # History points use observed_at (when WE first saw the contract), so
        # each contract lands at its own time — last_seen would collapse every
        # contract listed in the same scan onto the scan timestamp, which
        # makes the sparkline useless. last_seen still drives the window cut
        # above ("still listed recently").
        hist_ts = _parse_ts(obs.get("observed_at")) or _parse_ts(obs.get("last_seen"))
        seen = _parse_ts(obs.get("last_seen")) or _parse_ts(obs.get("observed_at"))
        by_type.setdefault(tid, []).append((obs["price"], hist_ts, seen))

    out = {}
    for tid, pts in by_type.items():
        prices = [p for p, _, _ in pts]
        median = float(statistics.median(prices))
        sigma = None
        if len(prices) >= 2 and median > 0:
            sigma = (statistics.pstdev(prices) / median) * 100.0
        seen = [s for _, _, s in pts if s is not None]
        out[tid] = {
            "n": len(prices),
            "min": min(prices),
            "median": median,
            "max": max(prices),
            "sigma_pct": sigma,
            "first_seen": min(seen).isoformat() if seen else None,
            "last_seen": max(seen).isoformat() if seen else None,
            "history": sorted(
                ({"ts": t.isoformat(), "price": p} for p, t, _ in pts if t is not None),
                key=lambda h: h["ts"]),
        }
    return {"types": out, "n_multi": n_multi,
            "updated_at": store.get("updated_at"),
            "scans": store.get("scans") or 0}


def contract_revenue(quantity, unit_price, fee_cap=CONTRACT_FEE_CAP,
                     fee_rate=CONTRACT_FEE_RATE):
    """Net ISK from selling ``quantity`` units at ``unit_price`` via contract:
    gross minus the 1%-capped-at-500k fee (applied once to the whole sale).
    ``None`` if either input is missing."""
    if quantity is None or unit_price is None:
        return None
    gross = quantity * unit_price
    return gross - min(fee_rate * gross, fee_cap)
