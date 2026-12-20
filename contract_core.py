"""Contract market — pure logic for "what should I craft right now?".

EVE's public contract endpoints (no auth) list every contract a player has
marked public in a region (ESI keeps ~30 days). The contract-level ``price`` is
the seller's ASK for the whole contract. An ask is not a sale, so on its own it
says nothing about what the market actually *pays*.

The signal this module builds instead:

* **Per-unit price.** Only *single-type* contracts carry an attributable price:
  every included line is the same type (stacked or not) and nothing is
  requested in return. Unit price = contract price / total quantity.
* **Inferred sales.** Each user-started scan lists the region's full set of
  outstanding contracts. A contract that was listed in an earlier scan and is
  gone from a later one *before its expiry* was accepted, which is the only
  public evidence of a fill (an issuer can also delete it, so this is an upper
  bound, and a robust median keeps the odd cancelled troll ask from mattering).
  A contract that disappears after its expiry date is counted as expired, so it
  was not sold.
* **Exit price.** Of the evidence, the price you can realistically get selling
  one now is the lower of what has been paid (median of inferred sales) and the
  cheapest ask still listed (you would have to match it).

:func:`craft_opportunities` crosses that signal with the user's Industry scan
rows (what they can build, at what cost, with their skills, blueprints and
wallet) and returns a short ranked list of realistic opportunities, plus a count
of why everything else was excluded.

Everything here is pure (no I/O) so it is unit-tested; lp-web.py does the ESI
fetching and persistence.

Store shape (one blob per region, global KV key ``contract_market:<region>``)::

    {
      "region_id": 10000002,
      "since": "2026-12-20T12:00:00Z",       # first scan: start of observation
      "updated_at": "2026-12-21T09:00:00Z",  # last complete scan
      "scans": 4,
      "scan_times": ["...", ...],            # every complete scan (stability)
      "contracts": {
        "238449701": {
          "contract_id": 238449701, "type": "item_exchange",
          "price": 175000000.0, "date_issued": "...", "date_expired": "...",
          "item": {"type_id": 94072, "qty": 1.0, "bpc": false} | None,
          "n_lines": 1,                       # None until items were fetched
          "observed_at": "...",               # first scan that listed it
          "last_seen": "...",                 # last scan that listed it
          "gone_at": None | "..."             # first scan it was missing from
        }
      }
    }
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta, timezone

# Contract fees (in-game): 1% of the sale, capped at 500,000 ISK. Unlike market
# sales there is no sales tax and no broker fee on top.
CONTRACT_FEE_RATE = 0.01
CONTRACT_FEE_CAP = 500_000.0

# Contract types that are item sales. ``courier`` is logistics: excluded.
SELLABLE_TYPES = ("item_exchange", "auction")

# A craft must clear this margin on cost to count as an opportunity. Contract
# prices are noisy (a handful of player asks), so a 1-2% "profit" is noise, not
# an edge.
MIN_MARGIN = 0.05

# Gone contracts are kept this long for the sales history, then pruned. ESI
# itself only keeps ~30 days of outstanding contracts.
KEEP_DAYS = 35

# Sold/ask points further than this factor from the median are treated as
# outliers (troll asks, a deleted 10x listing counted as "sold").
OUTLIER_FACTOR = 3.0

# Trend needs this many sales to compare the older half with the newer half.
TREND_MIN_SALES = 4
TREND_THRESHOLD = 0.05

# Scan timestamps kept for the demand-stability read (a scan a few times a day
# for a month is well under this).
MAX_SCAN_TIMES = 400

# Demand stability. A verdict needs sales watched over at least this many days
# (days on which a scan was taken, after the first one).
STABLE_MIN_DAYS = 3
# "regular": people keep buying it at about the same price. Bought on at least
# REGULAR_MIN_SALE_DAYS different days, in both the earlier and the later half
# of the watched days (so it is still being bought, not a burst that ended),
# paid prices within ±REGULAR_MAX_SPREAD of the median, not trending down.
# Volume is NOT part of it: an item bought every third day is as regular as
# one bought daily; how much sells is the ranking's job.
REGULAR_MIN_SALE_DAYS = 3
REGULAR_MAX_SPREAD = 0.15
# Ranking weight per verdict: a one-off burst of sales is a poor reason to
# start a long build.
STABILITY_WEIGHT = {"regular": 1.0, "early": 0.7, "irregular": 0.6, "one-off": 0.3}

# BPC offers kept per blueprint (cheapest per run first).
BPC_OFFERS = 8

# Building from a bought copy and selling on the MARKET: plan to sell at most
# this share of a week's market volume (other sellers are there too).
MARKET_WEEK_SHARE = 0.25


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(s):
    if not s:
        return None
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── fees ─────────────────────────────────────────────────────────────────────

def contract_fee(gross):
    """ISK fee for a contract sale of ``gross`` ISK: 1%, capped at 500k."""
    if gross is None:
        return None
    return min(CONTRACT_FEE_RATE * gross, CONTRACT_FEE_CAP)


def contract_revenue(quantity, unit_price, fee_cap=CONTRACT_FEE_CAP,
                     fee_rate=CONTRACT_FEE_RATE):
    """Net ISK from selling ``quantity`` units at ``unit_price`` in ONE contract:
    gross minus the 1%-capped-at-500k fee. ``None`` if either input is missing."""
    if quantity is None or unit_price is None:
        return None
    gross = quantity * unit_price
    return gross - min(fee_rate * gross, fee_cap)


# ── normalising ESI rows ─────────────────────────────────────────────────────

def normalize_contract(c, region_id=None):
    """One raw ESI list row → observation record (items not fetched yet).

    ``price`` is the per-contract ask: ``price`` for item_exchange; for an
    auction the ``buyout`` (the only price a buyer can actually take it at). An
    auction with no buyout carries no usable price (its ``price`` is the
    starting bid, often 1 ISK), so it gets ``None``. A zero price (gifts,
    item-for-item swaps, buy contracts) is also ``None``.

    ``reward`` is the ISK the *issuer* pays the acceptor ("I will pay" in the
    in-game dialog). For an item_exchange that asks for items (a buy / "WTB"
    contract) this is the bid: ESI lists those with ``price`` 0 and the
    offered ISK in ``reward``. ``None`` when zero/absent or not an
    item_exchange.

    ``issuer_id`` is carried through so the display layer can skip the
    viewer's own contracts (you are never your own counterparty)."""
    cid = c.get("contract_id")
    if cid is None:
        return None
    ctype = c.get("type")
    price = c.get("buyout") if ctype == "auction" else c.get("price")
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None
    if price is not None and price <= 0:
        price = None
    reward = c.get("reward") if ctype == "item_exchange" else None
    try:
        reward = float(reward) if reward is not None else None
    except (TypeError, ValueError):
        reward = None
    if reward is not None and reward <= 0:
        reward = None
    return {
        "contract_id": cid,
        "type": ctype,
        "price": price,
        "reward": reward,
        "issuer_id": c.get("issuer_id"),
        "date_issued": c.get("date_issued"),
        "date_expired": c.get("date_expired"),
        "item": None,
        "buy_item": None,
        "n_lines": None,
        "buy_item_checked": False,
    }


def summarize_items(items):
    """Raw ESI contract-items rows → ``(item, n_lines)``.

    ``item`` is ``{type_id, qty, bpc}`` when the contract is *single-type*: every
    included line is the same type with the same blueprint-copy flag, and no
    line is requested from the buyer (``is_included: false``, an exchange).
    Sellers often list unstacked items as many qty-1 lines of one type, so
    lines are summed. Otherwise ``item`` is ``None``: the price of a bundle
    can't be attributed to any one item. ``n_lines`` is the line count."""
    items = [it for it in (items or []) if it.get("type_id") is not None]
    n_lines = len(items)
    if not items or any(it.get("is_included") is False for it in items):
        return None, n_lines
    tid = items[0]["type_id"]
    bpc = bool(items[0].get("is_blueprint_copy"))
    qty = 0.0
    for it in items:
        if it["type_id"] != tid or bool(it.get("is_blueprint_copy")) != bpc:
            return None, n_lines
        qty += float(it.get("quantity") or 0.0)
    # Blueprint copies never stack (and ESI can flag them with a negative
    # quantity): one line = one copy. A copy is bought for its RUNS, so keep
    # the total runs and the worst ME/TE across the copies.
    if bpc:
        qty = float(n_lines)
        out = {"type_id": tid, "qty": qty, "bpc": True}
        runs = [it.get("runs") for it in items]
        if all(isinstance(r, (int, float)) and r > 0 for r in runs):
            out["runs"] = int(sum(runs))
        out["me"] = min(int(it.get("material_efficiency") or 0) for it in items)
        out["te"] = min(int(it.get("time_efficiency") or 0) for it in items)
        return out, n_lines
    if qty <= 0:
        return None, n_lines
    return {"type_id": tid, "qty": qty, "bpc": False}, n_lines


def summarize_buy_items(items):
    """Raw ESI contract-items rows → ``(buy_item, n_lines)`` for a pure *buy*
    contract: every line is requested from the buyer (``is_included: false``)
    and all lines are the same type with the same blueprint-copy flag.

    This is the mirror of :func:`summarize_items` for the issuer asking *for*
    an item instead of offering one. Mixed contracts (some lines included,
    some requested — an exchange) and bundles return ``None``: the price
    can't be attributed to a single wanted item. ``buy_item`` is kept in a
    field separate from ``item`` so every sell-side consumer (``item_of``,
    ``unit_price``, ``type_signals``, ``reference_prices``) ignores it by
    construction — a buy contract is a bid, never a sale."""
    items = [it for it in (items or []) if it.get("type_id") is not None]
    n_lines = len(items)
    if not items or any(it.get("is_included") is not False for it in items):
        return None, n_lines
    tid = items[0]["type_id"]
    bpc = bool(items[0].get("is_blueprint_copy"))
    qty = 0.0
    for it in items:
        if it["type_id"] != tid or bool(it.get("is_blueprint_copy")) != bpc:
            return None, n_lines
        qty += float(it.get("quantity") or 0.0)
    if bpc:
        qty = float(n_lines)
        out = {"type_id": tid, "qty": qty, "bpc": True}
        runs = [it.get("runs") for it in items]
        if all(isinstance(r, (int, float)) and r > 0 for r in runs):
            out["runs"] = int(sum(runs))
        out["me"] = min(int(it.get("material_efficiency") or 0) for it in items)
        out["te"] = min(int(it.get("time_efficiency") or 0) for it in items)
        return out, n_lines
    if qty <= 0:
        return None, n_lines
    return {"type_id": tid, "qty": qty, "bpc": False}, n_lines


def item_of(obs):
    """The single-type item of an observation (``None`` for bundles/unknown).
    Reads the legacy ``items`` list shape too."""
    it = obs.get("item")
    if it is not None:
        return it
    legacy = obs.get("items")
    if legacy:
        return summarize_items(legacy)[0]
    return None


def signal_key(type_id, bpc=False):
    """Store/UI key for a type's signal: BPCs are priced apart from the item
    (a 10-run copy and the original are different goods)."""
    return f"{type_id}:bpc" if bpc else str(type_id)


def unit_price(obs):
    it = item_of(obs)
    if it is None or obs.get("price") is None or not it.get("qty"):
        return None
    return obs["price"] / it["qty"]


def buy_item_of(obs):
    """The single type a pure buy contract is asking for (``None`` for
    sell contracts, exchanges, bundles and unknown lines). Deliberately
    separate from :func:`item_of`: a wanted item is not an offer."""
    return obs.get("buy_item")


def buy_unit_price(obs):
    """Per-unit bid of a pure buy contract, or ``None``.

    The bid is the ``reward`` the issuer pays for the requested items. A
    contract that also asks the acceptor for ISK (``price`` set) is not a
    bid you can take at face value — hand over the items *and* pay — so it
    gets ``None``."""
    it = buy_item_of(obs)
    if it is None or obs.get("price") is not None or not it.get("qty"):
        return None
    if obs.get("reward") is None:
        return None
    return obs["reward"] / it["qty"]


# ── folding scans into the store ─────────────────────────────────────────────

def needs_items(obs):
    """True until we've fetched this contract's item lines once — and until
    its buy side has been checked. Records stored before buy capture existed
    have ``n_lines`` but no ``buy_item_checked`` flag, so they are re-fetched
    exactly once to see whether they are bids; after that the flag (not the
    mere presence of ``n_lines``) is what keeps them out of the fetch queue."""
    return (obs.get("n_lines") is None and not obs.get("items")) \
        or not obs.get("buy_item_checked")


def merge_scan(store, listed, now_iso=None, complete=True):
    """Fold one scan's listed contracts into ``store`` (mutated + returned).

    ``listed`` are normalised observations (items attached where fetched). A
    contract already known keeps its ``observed_at`` and gets ``last_seen``
    refreshed (and ``gone_at`` cleared if a flaky page had hidden it). When the
    scan is ``complete`` (every page of the listing fetched), every known
    contract missing from it is marked ``gone_at = now``, which is what turns
    disappearances into inferred sales. Partial checkpoints pass
    ``complete=False``.

    Returns ``(store, {"added": n, "gone": n})``."""
    now_iso = now_iso or _iso(_now())
    contracts = store.setdefault("contracts", {})
    seen = set()
    added = 0
    for obs in listed or []:
        if not obs or obs.get("contract_id") is None:
            continue
        key = str(obs["contract_id"])
        seen.add(key)
        prev = contracts.get(key)
        if prev is None:
            rec = dict(obs)
            rec.setdefault("observed_at", now_iso)
            rec["last_seen"] = now_iso
            rec["gone_at"] = None
            contracts[key] = rec
            added += 1
            continue
        prev["last_seen"] = now_iso
        prev["gone_at"] = None
        # ``issuer_id`` joins the refresh list so records stored before it
        # existed get backfilled on the next scan (the is-not-None guard makes
        # that a pure backfill: an old record lacking the field adopts it).
        for f in ("price", "reward", "issuer_id", "date_expired", "date_issued"):
            if obs.get(f) is not None:
                prev[f] = obs[f]
        if needs_items(prev) and not needs_items(obs):
            prev["item"] = obs.get("item")
            prev["buy_item"] = obs.get("buy_item")
            prev["n_lines"] = obs.get("n_lines")
            prev["buy_item_checked"] = True
            prev.pop("items", None)
    gone = 0
    if complete:
        for key, rec in contracts.items():
            if key not in seen and not rec.get("gone_at"):
                rec["gone_at"] = now_iso
                gone += 1
        store["updated_at"] = now_iso
        store["scans"] = int(store.get("scans") or 0) + 1
        store.setdefault("since", now_iso)
        times = store.setdefault("scan_times", [])
        times.append(now_iso)
        del times[:-MAX_SCAN_TIMES]
    return store, {"added": added, "gone": gone}


def prune(store, now=None, keep_days=KEEP_DAYS):
    """Drop what can no longer contribute: gone bundles/unpriced contracts
    (never part of a price) and gone contracts older than ``keep_days``.
    Returns the number dropped."""
    now = _parse_ts(now) or _now()
    cutoff = now - timedelta(days=keep_days)
    contracts = store.get("contracts") or {}
    drop = []
    for key, rec in contracts.items():
        gone = _parse_ts(rec.get("gone_at"))
        if gone is None:
            continue
        if item_of(rec) is None or rec.get("price") is None or gone < cutoff:
            drop.append(key)
    for key in drop:
        del contracts[key]
    return len(drop)


def outcome(obs, now=None):
    """``listed`` (still up), ``sold`` (vanished before expiry) or ``expired``."""
    now = _parse_ts(now) or _now()
    gone = _parse_ts(obs.get("gone_at"))
    exp = _parse_ts(obs.get("date_expired"))
    if gone is None:
        return "expired" if (exp is not None and exp <= now) else "listed"
    if exp is not None and gone >= exp:
        return "expired"
    return "sold"


# ── per-type signal ──────────────────────────────────────────────────────────

def _robust(values):
    """Drop points more than OUTLIER_FACTOR away from the median (needs ≥3)."""
    if len(values) < 3:
        return list(values)
    med = statistics.median(values)
    if med <= 0:
        return list(values)
    kept = [v for v in values if med / OUTLIER_FACTOR <= v <= med * OUTLIER_FACTOR]
    return kept or list(values)


def coverage_days(store, now=None, window_days=30):
    """Days of sales evidence the store holds inside the window: from the first
    scan (or the window start, if later) to the last complete scan. Zero with
    fewer than two scans: a single snapshot cannot show anything selling."""
    if int(store.get("scans") or 0) < 2:
        return 0.0
    since = _parse_ts(store.get("since"))
    last = _parse_ts(store.get("updated_at"))
    if since is None or last is None:
        return 0.0
    now = _parse_ts(now) or _now()
    start = max(since, now - timedelta(days=window_days))
    return max(0.0, (last - start).total_seconds() / 86400.0)


def _trend(sold):
    """Paid-price trend from ``[(gone_at, unit_price, qty)]`` sorted by time.

    Every sale found by one scan carries that scan's timestamp, so sales are
    split by *time* (older scans vs newer), never by list position: ordering
    within one scan is arbitrary. Needs sales from ≥2 different scans and
    ≥TREND_MIN_SALES in total, at least 2 on each side."""
    if len(sold) < TREND_MIN_SALES:
        return None, None
    times = sorted({t for t, _, _ in sold})
    if len(times) < 2:
        return None, None
    mid = times[len(times) // 2]
    old = [p for t, p, _ in sold if t < mid]
    new = [p for t, p, _ in sold if t >= mid]
    if len(old) < 2 or len(new) < 2:
        return None, None
    o, n = statistics.median(old), statistics.median(new)
    if o <= 0:
        return None, None
    pct = (n - o) / o
    return ("up" if pct > TREND_THRESHOLD
            else "down" if pct < -TREND_THRESHOLD else "flat"), pct


def watched_days(store, now=None, window_days=30):
    """UTC dates, inside the window, on which a scan could have detected sales:
    every scan after the first. Bucketing by day keeps a burst of quick
    rescans (ESI refreshes the list every 30 min) from counting as many
    observations."""
    now = _parse_ts(now) or _now()
    start = now - timedelta(days=window_days)
    times = [_parse_ts(t) for t in (store.get("scan_times") or [])]
    times = [t for t in times if t is not None]
    return {t.date() for t in times[1:] if t >= start}


def _quartiles(values):
    v = sorted(values)
    if len(v) < 4:
        return v[0], v[-1]
    q = statistics.quantiles(v, n=4)
    return q[0], q[2]


def _stability(sold, sold_prices, sold_median, trend, watched, ask_units,
               exit_price, units_per_week):
    """How dependable the contract demand is for an item: will buyers still
    be there when a build finishes?

    * ``sale_days`` / ``watched_days``: days with at least one sale, out of the
      days a scan could have seen one.
    * ``price_spread``: half the interquartile range of paid prices as a share
      of the median (the full range below 4 sales): ±spread around the median.
    * ``days_to_sell``: median time a sold contract was listed before it was
      bought (issue date → the scan that saw it gone, so an upper bound).
    * ``units_ahead`` / ``weeks_ahead``: units already listed at or below the
      exit price, i.e. sold before yours, in weeks of the current pace.
    * ``stability``: ``regular`` (people keep buying it at about the same
      price, see REGULAR_*) | ``irregular`` | ``one-off`` (every sale on one
      day) | ``early`` (not watched long enough to tell) | ``None`` (no sales);
      ``stability_why`` lists what an ``irregular`` item missed."""
    out = {"sale_days": 0, "watched_days": len(watched), "price_spread": None,
           "days_to_sell": None, "units_ahead": 0.0, "weeks_ahead": None,
           "stability": None, "stability_why": []}
    if exit_price:
        ahead = sum(q for p, q in ask_units if p <= exit_price)
        out["units_ahead"] = ahead
        if units_per_week > 0:
            out["weeks_ahead"] = ahead / units_per_week
    if not sold:
        return out
    sale_days = {s_[0].date() for s_ in sold} & watched
    out["sale_days"] = len(sale_days)
    if sold_median and sold_prices:
        lo, hi = _quartiles(sold_prices)
        out["price_spread"] = (hi - lo) / 2.0 / sold_median
    waits = [(s_[0] - s_[3]).total_seconds() / 86400.0 for s_ in sold
             if s_[3] is not None and s_[0] >= s_[3]]
    if waits:
        out["days_to_sell"] = float(statistics.median(waits))
    if len(watched) < STABLE_MIN_DAYS:
        out["stability"] = "early"
        return out
    if len(sale_days) <= 1:
        out["stability"] = "one-off"
        return out
    why = []
    if len(sale_days) < REGULAR_MIN_SALE_DAYS:
        why.append(f"bought on only {len(sale_days)} days")
    days = sorted(watched)
    mid = days[len(days) // 2]
    if not any(d < mid for d in sale_days):
        why.append("no sales early in the watch: demand may be new")
    if not any(d >= mid for d in sale_days):
        why.append("no sales lately: demand may have dried up")
    spread = out["price_spread"] or 0
    if spread > REGULAR_MAX_SPREAD:
        why.append(f"prices paid vary ±{round(spread * 100)}%")
    if trend == "down":
        why.append("prices paid are falling")
    out["stability"] = "irregular" if why else "regular"
    out["stability_why"] = why
    return out


def type_signals(store, now=None, window_days=30, history_points=24):
    """Per-type market evidence over the last ``window_days``.

    Returns ``{signal_key: {...}}`` with, per type:
    ``n_listed`` / ``ask_min`` / ``ask_median`` (outstanding asks, per unit);
    ``n_sold`` / ``units_sold`` / ``sold_median`` / ``sold_low`` / ``sold_high``
    (inferred sales in the window); ``n_expired``; ``sell_through`` (sold ÷
    (sold + expired)); ``units_per_week`` (sales rate over the observed span);
    ``exit_price`` (realistic per-unit price selling now: min(paid, cheapest
    ask), ``None`` without a sale); ``proven``; ``trend`` (``up``/``down``/
    ``flat``/``None``) with ``trend_pct``; ``last_sale``; ``history`` (sold
    points, oldest first)."""
    now = _parse_ts(now) or _now()
    start = now - timedelta(days=window_days)
    cover = coverage_days(store, now, window_days)
    watched = watched_days(store, now, window_days)
    acc = {}
    for obs in (store.get("contracts") or {}).values():
        it = item_of(obs)
        up = unit_price(obs)
        if it is None or up is None:
            continue
        state = outcome(obs, now)
        key = signal_key(it["type_id"], it.get("bpc"))
        a = acc.setdefault(key, {"type_id": it["type_id"], "bpc": bool(it.get("bpc")),
                                 "asks": [], "sold": [], "expired": 0, "offers": []})
        if state == "listed":
            a["asks"].append(up)
            a.setdefault("ask_units", []).append((up, it["qty"]))
            if it.get("bpc") and it.get("runs"):
                a["offers"].append({"contract_id": obs.get("contract_id"),
                                    "price": obs["price"], "runs": it["runs"],
                                    "copies": int(it["qty"]), "me": it.get("me", 0),
                                    "te": it.get("te", 0),
                                    "per_run": obs["price"] / it["runs"]})
        elif state == "sold":
            gone = _parse_ts(obs.get("gone_at"))
            if gone is not None and gone >= start:
                listed = _parse_ts(obs.get("date_issued")) or _parse_ts(obs.get("observed_at"))
                a["sold"].append((gone, up, it["qty"], listed))
        else:
            ref = _parse_ts(obs.get("gone_at")) or _parse_ts(obs.get("date_expired"))
            if ref is not None and ref >= start:
                a["expired"] += 1

    out = {}
    for key, a in acc.items():
        asks = sorted(a["asks"])
        sold = sorted(a["sold"], key=lambda s: s[0])
        sold_prices = _robust([s_[1] for s_ in sold])
        ask_min = asks[0] if asks else None
        sold_median = float(statistics.median(sold_prices)) if sold_prices else None
        n_sold = len(sold)
        units_sold = sum(s_[2] for s_ in sold)
        if sold_median is None:
            exit_price = None
        elif ask_min is None:
            exit_price = sold_median
        else:
            exit_price = min(sold_median, ask_min)
        trend, trend_pct = _trend([s_[:3] for s_ in sold])
        decided = n_sold + a["expired"]
        upw = (units_sold / cover * 7.0) if (cover > 0 and n_sold) else 0.0
        stab = _stability(sold, sold_prices, sold_median, trend, watched,
                          a.get("ask_units") or [], exit_price, upw)
        out[key] = {
            "type_id": a["type_id"],
            "bpc": a["bpc"],
            "n_listed": len(asks),
            "ask_min": ask_min,
            "ask_median": float(statistics.median(asks)) if asks else None,
            "n_sold": n_sold,
            "units_sold": units_sold,
            "sold_median": sold_median,
            "sold_low": min(sold_prices) if sold_prices else None,
            "sold_high": max(sold_prices) if sold_prices else None,
            "n_expired": a["expired"],
            "sell_through": (n_sold / decided) if decided else None,
            "units_per_week": upw,
            "exit_price": exit_price,
            "proven": n_sold > 0,
            "trend": trend,
            "trend_pct": trend_pct,
            "last_sale": _iso(sold[-1][0]) if sold else None,
            "history": [{"ts": _iso(s_[0]), "price": s_[1]} for s_ in sold[-history_points:]],
            **stab,
        }
        if a["bpc"]:
            # The cheapest copies on offer, per run: what a builder can buy now.
            out[key]["offers"] = sorted(a["offers"], key=lambda o: o["per_run"])[:BPC_OFFERS]
    return out


def reference_prices(signals):
    """``{type_id: exit_price}`` for items (not BPCs) with proven sales: the
    contract sell channel the Industry planner uses. Asks without a single
    observed sale are not an exit."""
    return {s["type_id"]: s["exit_price"] for s in signals.values()
            if not s["bpc"] and s["proven"] and s["exit_price"]}


def buy_bids(store, now=None, limit=5, exclude_issuer=None):
    """Still-listed pure buy contracts per type, highest bid first.

    Returns ``{signal_key: {...}}`` with ``type_id``/``bpc``, ``n_bids``,
    ``best_bid`` (highest per-unit bid), ``total_qty``, ``smallest_bid_qty``
    (the smallest single bid lot across **all** listed bids, before ``limit``
    truncation — the smallest lot that can never be taken in full by a greedy
    top-down walk over the bids, so a cap below it makes the whole bid set
    un-takeable) and ``bids`` — the top ``limit`` still-listed buys, each
    ``{contract_id, qty, unit_price, price, date_expired, observed_at}``
    (``price`` = the total ISK offered, the contract's ``reward``). A BPC bid
    additionally carries the copy's ``runs``/``me``/``te`` when ESI provided
    them.

    ``exclude_issuer`` skips contracts issued by any of those characters — a
    single character id or an iterable of them (an account is a set of linked
    characters; the viewer is never their own counterparty on any of them).
    Records predating ``issuer_id`` (the field missing) are kept: fail-open,
    since this is display-only.

    Display-only: a bid is not a sale, so this never feeds ``type_signals``
    or ``reference_prices`` and needs no proven sale to show. Note that BPC
    bids are carried here but not yet surfaced by the UI; any future consumer
    (e.g. auto-accept) must check compatibility first — a bid entry only
    describes what the issuer asked for."""
    now = _parse_ts(now) or _now()
    if exclude_issuer is None:
        excluded = frozenset()
    elif isinstance(exclude_issuer, (int, str)):
        excluded = frozenset((exclude_issuer,))
    else:
        excluded = frozenset(exclude_issuer)
    acc = {}
    for obs in (store.get("contracts") or {}).values():
        issuer = obs.get("issuer_id")
        if issuer is not None and issuer in excluded:
            continue
        it = buy_item_of(obs)
        up = buy_unit_price(obs)
        if it is None or up is None or outcome(obs, now) != "listed":
            continue
        key = signal_key(it["type_id"], it.get("bpc"))
        a = acc.setdefault(key, {"type_id": it["type_id"], "bpc": bool(it.get("bpc")),
                                 "bids": [], "total_qty": 0.0})
        entry = {"contract_id": obs.get("contract_id"), "qty": it["qty"],
                 "unit_price": up, "price": obs["reward"],
                 "date_expired": obs.get("date_expired"),
                 "observed_at": obs.get("observed_at")}
        for f in ("runs", "me", "te"):
            if f in it:
                entry[f] = it[f]
        a["bids"].append(entry)
        a["total_qty"] += it["qty"]
    out = {}
    for key, a in acc.items():
        bids = sorted(a["bids"], key=lambda b: b["unit_price"], reverse=True)
        out[key] = {"type_id": a["type_id"], "bpc": a["bpc"],
                    "n_bids": len(bids), "best_bid": bids[0]["unit_price"],
                    "total_qty": a["total_qty"],
                    "smallest_bid_qty": min(b["qty"] for b in bids),
                    "bids": bids[:limit]}
    return out


# ── crafting opportunities ───────────────────────────────────────────────────

# Ship groups whose hulls can only be built in a low/null-sec Upwell structure
# (an NPC station or high-sec structure can't): titans, dreadnoughts (incl.
# navy and lancer dreads), carriers, supercarriers, force auxiliaries and the
# Rorqual. Freighters, jump freighters and the Orca/Porpoise build in high-sec.
STRUCTURE_ONLY_GROUPS = frozenset({30, 485, 547, 659, 1538, 883, 4594})

EXCLUDE_REASONS = {
    "no_contracts": "never seen on a public contract",
    "needs_structure": "capital ship: built only in a low/null-sec structure",
    "missing_skills": "you lack the manufacturing skills",
    "cant_invent": "T2 you'd have to invent, and you lack the invention skills",
    "no_blueprint": "no blueprint you own or can buy",
    "unpriced_inputs": "an input has no market price",
    "unprofitable": f"would not clear a {int(MIN_MARGIN * 100)}% margin",
    "unaffordable": "costs more than your wallet",
}


def _sold_by_days(build_time, runs, sig):
    """Rough days from starting the build until the last unit sells: the
    batch on one line, plus the queue of cheaper listings at the current pace,
    plus the median listing time of past sales. ``None`` if unknown."""
    if not build_time:
        return None
    days = build_time * runs / 86400.0
    if sig.get("weeks_ahead") is not None:
        days += sig["weeks_ahead"] * 7.0
    if sig.get("days_to_sell") is not None:
        days += sig["days_to_sell"]
    return days


def _owns_blueprint(row):
    return bool(row.get("owned_bp_me_te") or row.get("other_owners"))


def _bpc_runs_cap(row):
    """Runs left on an owned blueprint COPY (None = unlimited / not a copy)."""
    if row.get("owned_bp_me_te") and not row.get("owned_is_bpo"):
        mr = row.get("owned_max_runs")
        if isinstance(mr, (int, float)) and mr > 0:
            return int(mr)
    return None


def craft_opportunities(rows, signals, wallet=None, min_margin=MIN_MARGIN,
                        limit=10, unproven_limit=5, structure_only=None):
    """Rank what to craft now for a contract sale.

    ``rows`` are Industry-scan rows (ind_core.evaluate_industry, per run:
    ``total_cost`` = materials + job + invention, ``out_qty``, ``build_time``,
    ``buildable``, ``bp_price`` / ``bp_available`` / ``requires_invention``,
    ownership fields, ``missing_price``, market ``profit_patient`` /
    ``profit_instant``). ``signals`` from :func:`type_signals`. ``wallet`` is the
    builder's ISK (``None`` = unknown → affordability not checked).
    ``structure_only``: product ids that can only be built in a low/null-sec
    structure (capital ships); they are excluded (pass an empty set if you
    have access to one).

    Gates, in order (first failure is the reason counted in ``excluded``): seen
    on a contract → buildable where you are → manufacturing skills → blueprint
    access (owned, buyable BPO, or invented with your invention skills)
    → priced inputs → margin ≥ ``min_margin`` at the exit price → wallet covers
    the first run (+ BPO purchase if needed).

    Two tiers:

    * ``proven``: someone has bought it on contract in the window. Exit price =
      :func:`type_signals` ``exit_price``. Suggested batch = what the market
      absorbed in a week (``units_per_week``), capped by one manufacturing line's
      week, your wallet and a copy's remaining runs. Ranked by the expected
      profit of that batch.
    * ``unproven``: only listed, never seen sold. Exit = undercutting the
      cheapest ask, batch = 1 run, ranked by profit per run. Shown apart: no
      buyer has shown up yet.
    """
    best = {}
    for r in rows or []:
        pid = r.get("product_id")
        if pid is None:
            continue
        prev = best.get(pid)
        # Several blueprints can make one product: keep the cheaper build.
        if prev is None or (r.get("total_cost") or math.inf) < (prev.get("total_cost") or math.inf):
            best[pid] = r

    excluded = {k: 0 for k in EXCLUDE_REASONS}
    proven, unproven = [], []
    for pid, r in best.items():
        sig = signals.get(signal_key(pid))
        if sig is None:
            excluded["no_contracts"] += 1
            continue
        if structure_only and pid in structure_only:
            excluded["needs_structure"] += 1
            continue
        if not r.get("buildable"):
            excluded["missing_skills"] += 1
            continue
        owns = _owns_blueprint(r)
        invent = bool(r.get("requires_invention"))
        # A T2 copy you don't hold has to be invented: that's your skills too.
        # (None = a scan from before this was recorded: not known, not blocked.)
        if invent and not owns and r.get("can_invent") is False:
            excluded["cant_invent"] += 1
            continue
        bpo_needed = 0.0
        if not owns and not invent:
            if r.get("bp_price") is None:
                excluded["no_blueprint"] += 1
                continue
            bpo_needed = float(r["bp_price"])
        cost = r.get("total_cost")
        if r.get("missing_price") or not cost or cost <= 0:
            excluded["unpriced_inputs"] += 1
            continue

        is_proven = sig["proven"]
        exit_price = sig["exit_price"] if is_proven else sig["ask_min"]
        if not exit_price:
            excluded["no_contracts"] += 1
            continue
        out_qty = r.get("out_qty") or 1
        rev_run = contract_revenue(out_qty, exit_price)
        profit_run = rev_run - cost
        margin = profit_run / cost
        if margin < min_margin:
            excluded["unprofitable"] += 1
            continue
        if wallet is not None and bpo_needed + cost > wallet:
            excluded["unaffordable"] += 1
            continue

        build_time = r.get("build_time") or 0
        caps = []
        if is_proven:
            caps.append(max(1, math.floor(sig["units_per_week"] / out_qty)))
        else:
            caps.append(1)
        if build_time > 0:
            caps.append(max(1, math.floor(7 * 86400 / build_time)))
        if wallet is not None:
            caps.append(max(1, math.floor((wallet - bpo_needed) / cost)))
        bpc_cap = _bpc_runs_cap(r)
        if bpc_cap:
            caps.append(bpc_cap)
        runs = max(1, min(caps))

        market = [v for v in (r.get("profit_patient"), r.get("profit_instant")) if v is not None]
        market_profit = max(market) if market else None
        opp = {
            "product_id": pid,
            "blueprint_id": r.get("blueprint_id"),
            "name": r.get("product_name") or f"Type {pid}",
            "tech_level": r.get("tech_level"),
            "requires_invention": invent,
            "owns_blueprint": owns,
            "bpo_needed": bpo_needed or None,
            "proven": is_proven,
            "exit_price": exit_price,
            "exit_basis": (("cheapest ask" if sig["ask_min"] is not None
                            and sig["ask_min"] <= (sig["sold_median"] or math.inf)
                            else "median paid") if is_proven else "undercut cheapest ask"),
            "sold_median": sig["sold_median"],
            "ask_min": sig["ask_min"],
            "unit_cost": cost / out_qty,
            "out_qty": out_qty,
            "profit_run": profit_run,
            "margin": margin,
            "runs": runs,
            "units": runs * out_qty,
            "expected_profit": profit_run * runs,
            "capital": bpo_needed + cost * runs,
            "build_time": build_time or None,
            "n_sold": sig["n_sold"],
            "n_listed": sig["n_listed"],
            "units_per_week": sig["units_per_week"],
            "sell_through": sig["sell_through"],
            "trend": sig["trend"],
            "trend_pct": sig["trend_pct"],
            "last_sale": sig["last_sale"],
            "history": sig["history"],
            "market_profit_run": market_profit,
            "market_better": market_profit is not None and market_profit > profit_run,
            # Demand stability (see _stability) and when the batch would sell:
            # build it on one line, wait behind the cheaper listings, then the
            # usual listing time.
            "stability": sig.get("stability"),
            "stability_why": sig.get("stability_why") or [],
            "sale_days": sig.get("sale_days"),
            "watched_days": sig.get("watched_days"),
            "price_spread": sig.get("price_spread"),
            "days_to_sell": sig.get("days_to_sell"),
            "units_ahead": sig.get("units_ahead"),
            "weeks_ahead": sig.get("weeks_ahead"),
            "build_days": (build_time * runs / 86400.0) if build_time else None,
            "sold_by_days": _sold_by_days(build_time, runs, sig) if is_proven else None,
        }
        (proven if is_proven else unproven).append(opp)

    # Rank by profit, discounted by how dependable the demand is: a long build
    # aimed at a one-off burst of sales is a worse bet than a regular seller.
    for o in proven:
        o["rank_score"] = o["expected_profit"] * STABILITY_WEIGHT.get(o["stability"], 0.6)
    proven.sort(key=lambda o: o["rank_score"], reverse=True)
    unproven.sort(key=lambda o: o["profit_run"], reverse=True)
    bpc = bpc_opportunities(rows, signals, wallet=wallet, min_margin=min_margin,
                            structure_only=structure_only)
    return {
        "proven": proven[:limit],
        "unproven": unproven[:unproven_limit],
        "n_proven": len(proven),
        "n_unproven": len(unproven),
        "bpc_buys": bpc[:limit],
        "n_bpc_buys": len(bpc),
        "excluded": excluded,
        "checked": len(best),
    }


def _eff_scale(new_pct, used_pct):
    """Factor turning a figure computed at ``used_pct`` ME/TE into one at
    ``new_pct`` (EVE's per-job rounding is ignored: a planning estimate)."""
    used = min(max(used_pct or 0, 0), 99)
    return (1 - (new_pct or 0) / 100.0) / (1 - used / 100.0)


def bpc_opportunities(rows, signals, wallet=None, min_margin=MIN_MARGIN,
                      structure_only=None):
    """Buy a blueprint copy on contract, build it, sell the output on the
    MARKET: for items whose blueprint you don't own.

    This is where Jita's contract feed matters most to a builder: about half
    of its public contracts are blueprint copies, and a listed copy's price is
    a real, actionable cost (you are the buyer). For each Industry row you
    can build but hold no blueprint for, every cheap copy on offer
    (``type_signals`` ``offers``) is costed:

    * per-run cost = materials rescaled to the copy's ME + job cost (a bought
      T2 copy replaces invention, so invention cost is dropped);
    * revenue per run = the row's better market exit (list or instant, from
      the Industry scan);
    * runs = the copy's runs, capped by MARKET_WEEK_SHARE of a week's market
      volume, one line's week (TE-adjusted) and the wallet;
    * profit = runs × (revenue − cost) − the copy's whole price.

    The best copy per blueprint is kept if it clears ``min_margin`` on the
    capital it needs; ranked by profit."""
    out = []
    seen = set()
    for r in rows or []:
        bp = r.get("blueprint_id")
        if bp is None or bp in seen:
            continue
        seen.add(bp)
        if _owns_blueprint(r) or not r.get("buildable") or r.get("missing_price"):
            continue
        if structure_only and r.get("product_id") in structure_only:
            continue
        sig = signals.get(signal_key(bp, True))
        if not sig or not sig.get("offers"):
            continue
        cost_now = r.get("total_cost")
        exits = [(name, v + cost_now) for name, v in
                 (("list", r.get("profit_patient")), ("instant", r.get("profit_instant")))
                 if v is not None and cost_now is not None]
        if not exits:
            continue
        exit_name, rev = max(exits, key=lambda e: e[1])
        out_qty = r.get("out_qty") or 1
        mat = r.get("material_cost") or 0.0
        job = r.get("job_cost") or 0.0
        daily = r.get("daily_vol")
        bt = r.get("build_time") or 0
        best = None
        for off in sig["offers"]:
            cost_run = mat * _eff_scale(off.get("me"), r.get("me_used")) + job
            bt_run = bt * _eff_scale(off.get("te"), r.get("te_used")) if bt else 0
            caps = [off["runs"]]
            if daily:
                caps.append(math.floor(daily * 7 * MARKET_WEEK_SHARE / out_qty))
            if bt_run > 0:
                caps.append(max(1, math.floor(7 * 86400 / bt_run)))
            if wallet is not None:
                caps.append(math.floor((wallet - off["price"]) / cost_run) if cost_run > 0 else off["runs"])
            runs = min(caps)
            if runs < 1:
                continue
            profit = runs * (rev - cost_run) - off["price"]
            capital = off["price"] + cost_run * runs
            if best is None or profit > best["profit"]:
                best = {"offer": off, "runs": runs, "cost_run": cost_run,
                        "profit": profit, "capital": capital}
        if best is None or best["capital"] <= 0:
            continue
        margin = best["profit"] / best["capital"]
        if margin < min_margin:
            continue
        units = best["runs"] * out_qty
        out.append({
            "product_id": r.get("product_id"),
            "blueprint_id": bp,
            "name": r.get("product_name") or f"Type {r.get('product_id')}",
            "tech_level": r.get("tech_level"),
            "requires_invention": bool(r.get("requires_invention")),
            "offer": best["offer"],
            "n_offers": sig["n_listed"],
            "runs": best["runs"],
            "units": units,
            "out_qty": out_qty,
            "market_exit": exit_name,
            "unit_price": rev / out_qty,
            "cost_run": best["cost_run"],
            "profit": best["profit"],
            "margin": margin,
            "capital": best["capital"],
            "daily_vol": daily,
            "days_to_sell": (units / daily) if daily else None,
            "build_time": bt or None,
            # The exit is the market: its stability is the Industry scan's own
            # read (tradeability 0-100 from daily volume, scaled down after a
            # recent price spike that may revert before the build sells).
            "tradeability": r.get("tradeability"),
            "spike": r.get("spike"),
        })
    out.sort(key=lambda o: o["profit"], reverse=True)
    return out
