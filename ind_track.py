"""Pure inventory + sales + listing reconciliation for tracked industry builds.

WHY THIS MODULE EXISTS (read this before touching anything below)
=================================================================
A tracked build is a *produced lot*: a number of units, a frozen per-unit craft
cost, and the time it was delivered. Three questions get asked of a product's
lots on every screen refresh:

  1. How much of it has *sold*, and for what profit?   (money)
  2. How much is *listed* on the market right now?      (inventory on sale)
  3. What *stage* is each lot at — built / listed / sold? (the card + the badge)

The bug this module was rewritten to kill (2026-07): those three answers used to
be computed by *separate* code with *separate* lot lists, so they drifted. The
market-order "🔗 LINKED" badge said one thing while the tracker card said
another, again and again, because "is it listed?" was answered twice — once by
the server's stage derivation and once by an independent client rule — over
subtly different lot sets.

THE ONE RULE
------------
:func:`reconcile` is now the **single source of truth**. Given a product's lots,
its wallet sell fills, and its current open-order volume, it returns — from ONE
ordered pass — every lot's sold / held / listed counts, its lifecycle stage, and
the single ``listed_anchor`` (the oldest still-held lot that carries the open
order). Both the tracker card's stage and the market order's LINKED badge read
these same numbers, so this is a *theorem*, not a hope:

    a product's order shows LINKED
      ⟺ reconcile.listed_anchor is not None
      ⟺ some delivered lot has stage == "listed"
      ⟺ reconcile.flow["listed"] > 0

There is no second way to decide "listed" anywhere in the app.

MODEL DETAILS
-------------
* Money is never tied to a market order. EVE items are fungible — ESI reports "a
  unit of type T sold at price P", never "this unit came from batch A" — so sold
  units are FIFO-allocated across a product's lots, oldest-produced first, and
  only onto lots already delivered when the sale happened (you can't sell a unit
  before you make it). Re-pricing an unsold order is invisible (profit is the
  real wallet fill, not the listing); a cancel fabricates no sale (no wallet
  transaction, nothing to accrue).
* Listing is laid against *held* (produced-but-unsold, non-abandoned) stock, also
  oldest-first — the same order sales fill — so one market order flags the oldest
  still-held batch, not every delivered batch of the product.
* Everything is recomputed from scratch each sweep from (a) the dedup'd wallet
  ledger and (b) the current lots + open-order volume. The only accumulated state
  is the ledger (dedup by ``transaction_id``); every per-lot figure is derived,
  so late ESI data self-heals on the next recompute.

Every function here is pure — plain dicts in, plain data out. ``lp-web`` owns all
fetching/persistence and feeds this module already-parsed lots / fills / volumes.

THE TWO-STREAM MODEL (read before debugging "sold looks wrong")
---------------------------------------------------------------
Sale tracking runs on TWO independent streams because no single ESI feed is both
timely AND authoritative for money:

  * UNITS (sold / held / stage) ← the ``observed_fills`` order-diff stream: units
    the app physically watched leave when an open order's ``volume_remain``
    dropped. Near-real-time (``/orders`` updates within a sweep), so the lifecycle
    is correct immediately.
  * MONEY (net / cost / profit) ← the ``fills`` wallet stream
    (``/wallet/transactions``): the true ISK, but ESI's transactions feed lags the
    real sale by up to hours (sometimes much longer than the ~1h it advertises).

Per lot, ``sold`` (units) is the UNION (max) of the two streams' FIFO allocations;
``sold_paid`` is the wallet-confirmed subset that ``net``/``cost``/``profit``
actually cover. So a build reads "sold" the instant its order empties, while its
profit trails until the wallet catches up — and because the streams are never
concatenated, nothing double-books. See :func:`reconcile`.

This split is the fix for the recurring bug where a build showed ``0 / N sold``
(or sat in BUILT with phantom "held" units) while its order had visibly sold out —
the wallet feed simply hadn't reported the sale yet. Reproduced on Standup Light
Missile (37848) twice: 2026-07-30 (``sold=0``) and 2026-07-31 (``sold=3206`` of a
4200 batch whose order had fully filled; the closing 994-unit sale was ~15h behind
in the wallet feed while ``/wallet`` balance and ``/orders`` both saw it instantly).

REMAINING SHARP EDGES (still true after the split — check before blaming the pass):

1. **Money still lags; ``sold_paid < sold`` is normal mid-settlement.** The UNIT
   view is right immediately, but realized profit / portfolio ISK only catch up
   when the wallet feed reports the fill. Archiving is gated on
   ``sold_paid == sold`` (see :func:`~lp-web.do_ind_builds_archive`) precisely so a
   build can't freeze its realized snapshot before the money lands — a frozen
   snapshot is never re-derived. If profit looks low but stage is "sold", the
   wallet is still behind; it converges. Still surface a failing feed:
   ``wallet_tx_health`` (a gold "sales sync failed" badge) flags a *broken* pull as
   opposed to a merely slow one.

2. **A wallet-only sale (instant-sell / dump) has no order-diff event.** Dumping to
   a buy order produces a wallet fill but no ``volume_remain`` drop, so the union
   counts it via the wallet side — but its UNITS then lag instead of leading. This
   is fine (an instant-sell is realized immediately in-game and the wallet feed is
   usually quick for it), just the opposite asymmetry from a listed sale.

3. **The delivery gate applies to BOTH streams.** A sale (observed or wallet) only
   lands on a lot with ``done_at <= fill.ts``. When a newer build is delivered
   while older stock of the same fungible item is still selling, pre-delivery sales
   fail the gate and pile into ``summary.unallocated``. The order-diff stream is
   attached to the CURRENT open order, so in practice its events post-date the live
   lot's delivery and attach cleanly — but a fill (either stream) that genuinely
   predates the only live lot is still stranded by design (older inventory belongs
   to now-archived builds whose sales are frozen).

4. **Dead (archived/stopped) builds keep their claim, nothing more.** They never
   list, never anchor, never get a record — their money is frozen at close-out. But
   they DO stay in both FIFO passes as ``dead`` lots whose capacity is exactly the
   units their frozen snapshot already booked. Dropping them outright (the old
   behaviour) handed the fills they had consumed back to the pool, and any such
   fill dated after a live batch's delivery — the "craft more while the old batch
   is still selling, then relist them as one order" overlap — landed on the live
   batch too: ONE sale counted twice (frozen in the archived build AND sold on the
   live one; prod 2026-12, Capital Command Processor read 12/13 sold for 11/13).
   Capped at the frozen count, a dead lot can't soak up a fresh sale either. In
   the price-free observed stream a dead lot only accepts fills up to a grace
   period past its last wallet-claimed sale, so a dead lot whose sales the order-
   diff never saw can't swallow the live batch's real-time lead.

5. **The observed ledger is append-only.** Like the wallet ledger, it only grows
   (deduped by event id). Rows are tiny; if it ever needs bounding, prune only fills
   already fully covered by the wallet stream — pruning a still-uncovered observed
   fill would revert a sold build to built.
"""

import datetime as _dt


# ── Wallet ledger maintenance ────────────────────────────────────────────────

def merge_sell_fills(ledger, transactions, parse_ts):
    """Fold new wallet *sell* transactions into a product-keyed ledger, deduping
    by ``transaction_id``.

    ``ledger`` is ``{str(product_type_id): [fill, ...]}`` where each fill is
    ``{transaction_id, ts, units, price}``. Product keys are strings so the
    ledger survives a JSON round-trip unchanged (JSON object keys are always
    strings) — callers must look up with ``str(pid)``. ``transactions`` is the
    raw ESI wallet-transactions list (each ``{transaction_id, date, type_id,
    quantity, unit_price, is_buy, ...}``); ``parse_ts`` turns an ESI date string
    into a unix timestamp (or None). Buy transactions and rows missing an id/qty
    are ignored. Returns ``(ledger, changed)`` with ``ledger`` mutated in place;
    ``changed`` is True iff at least one new fill was added.

    A transaction id is globally unique and immutable, so re-running every sweep
    never double-books and order re-pricing / cancellation is invisible to it by
    construction. This is the *entire* accumulated state of sale tracking.
    """
    seen = {str(f["transaction_id"])
            for fills in ledger.values() for f in fills
            if f.get("transaction_id") is not None}
    changed = False
    for t in transactions or []:
        if t.get("is_buy"):
            continue
        tid = t.get("transaction_id")
        if tid is None or str(tid) in seen:
            continue
        pid = t.get("type_id")
        qty = t.get("quantity") or 0
        if pid is None or qty <= 0:
            continue
        ts = parse_ts(t.get("date"))
        ledger.setdefault(str(pid), []).append({
            "transaction_id": tid,
            "ts": ts,
            "units": qty,
            "price": t.get("unit_price") or 0.0,
        })
        seen.add(str(tid))
        changed = True
    return ledger, changed


def merge_observed_fills(ledger, events):
    """Fold new order-diff *sale* events into a product-keyed observed-units
    ledger, deduping by the event's own ``id``.

    ``ledger`` is ``{str(type_id): [{event_id, ts, units}]}`` — the PHYSICAL
    record of units the app watched leave via an open order's ``volume_remain``
    dropping (or the order filling). It carries no price: money always comes from
    the wallet ledger (:func:`merge_sell_fills`); this one exists only so the unit
    lifecycle (sold / held / stage) tracks in real time instead of waiting on the
    laggy wallet-transactions feed. ``events`` is the order-event list from
    ``_compute_order_deltas`` (each ``{id, ts, type_id, sold, expired, ...}``).

    Only a **partial fill** (``e["partial"]`` — the order stayed open with less
    volume than before) is booked. Only a *buyer* can shrink an open order — you
    can't partially cancel, and a relist/contract moves the whole order — so a
    partial drop is a PROVABLE sale, safe to lead the wallet. A **full
    disappearance** (the order vanished entirely) is ambiguous: buyout, cancel,
    and contract-away are indistinguishable from ``/orders`` alone, so it is NOT
    booked here — the units stay held and only a wallet transaction can mark them
    sold (``sold`` means: another player has them and ISK came in). This is the
    fix for "cancel + relist showed as sold and settled forever". An **expired**
    order returned its units to the hangar (never sold); expired and buy-order
    events are skipped. Events missing an id / type_id / positive ``sold`` are
    ignored. The event id is unique per (order, sweep), so re-running never
    double-books. Returns ``(ledger, changed)``; ``ledger`` mutated in place.
    """
    seen = {str(f["event_id"])
            for fills in ledger.values() for f in fills
            if f.get("event_id") is not None}
    changed = False
    for e in events or []:
        if e.get("expired") or e.get("is_buy_order") or not e.get("partial"):
            continue
        eid = e.get("id")
        pid = e.get("type_id")
        units = e.get("sold") or 0
        if eid is None or pid is None or units <= 0 or str(eid) in seen:
            continue
        ledger.setdefault(str(pid), []).append({
            "event_id": eid,
            "ts": e.get("ts"),
            "units": units,
        })
        seen.add(str(eid))
        changed = True
    return ledger, changed


def prune_legacy_duplicates(ledger, window=3 * 86400):
    """Drop migration-synthesized ``legacy-*`` fills that a real wallet fill now
    duplicates — the double-booking that let FIFO over-allocate a lot to "sold".

    The one-time v1.150 migration seeded a synthetic ``legacy-<build>-<n>`` fill
    for every historical *order-diff* sale (inferred from an open order's
    ``volume_remain`` dropping, carrying no wallet ``transaction_id``). Any such
    sale still inside ESI's ~30-day wallet window later re-arrives as a *real*
    wallet transaction and is merged as its own fill — so the same units book
    twice, and FIFO fills the lot to capacity, reading it as fully sold.

    A legacy fill is a duplicate of a real (numeric-id) fill in the same product
    when they agree on ``units`` and their ``ts`` is within ``window`` seconds;
    among candidates the price-closest real is chosen (order-diff recorded the
    listed price, the wallet the actual fill, so they can drift by a few ISK).
    Matching is greedy and 1:1 — two legacy fills never collapse onto one real,
    and a legacy fill with no real twin (a sale older than the wallet window,
    whose synthetic fill is the *only* record of that profit) is kept untouched.
    Idempotent. ``ledger`` is mutated in place; returns ``(ledger, removed)``.
    """
    def _is_legacy(f):
        return str(f.get("transaction_id", "")).startswith("legacy-")

    removed = 0
    for pid, fills in ledger.items():
        reals = [f for f in fills if not _is_legacy(f)]
        claimed = [False] * len(reals)
        kept = []
        for f in fills:
            if not _is_legacy(f):
                kept.append(f)
                continue
            best = None
            best_dp = None
            for i, rf in enumerate(reals):
                if claimed[i] or f.get("units") != rf.get("units"):
                    continue
                if abs((f.get("ts") or 0) - (rf.get("ts") or 0)) > window:
                    continue
                dp = abs((f.get("price") or 0.0) - (rf.get("price") or 0.0))
                if best is None or dp < best_dp:
                    best, best_dp = i, dp
            if best is None:
                kept.append(f)
            else:
                claimed[best] = True
                removed += 1
        ledger[pid] = kept
    return ledger, removed


def confirm_filled_events(events, ledger, window=6 * 3600):
    """Reconcile ambiguous full-disappearance order events against the wallet
    sell ledger, tagging each one the wallet has since backed as confirmed sold.

    A ``filled`` (full-disappearance) order event is *ambiguous* on its own —
    buyout, cancel, and contract-away are indistinguishable from ``/orders`` — so
    the app never books it as sold from the order diff alone. But a genuine buyout
    leaves a **wallet transaction** for the same ``type_id`` at (about) the same
    time, which lands in the per-product sell ledger keyed by that transaction_id.
    This matches the two up so a confirmed sale stops nagging as "confirm in
    wallet": in the notification panel it becomes a plain ✓ sold, and in the
    Industry summary it leaves the "pending sale?" limbo and reads as sold.

    ``events`` is the order-event list from :func:`_compute_order_deltas` /
    ``_get_order_events`` (each ``{id, ts, type_id, sold, filled, partial,
    expired, is_buy_order, ...}``). ``ledger`` is the wallet sell ledger
    ``{str(type_id): [{transaction_id, ts, units, price}, ...]}``. A ``filled``
    event confirms iff the ledger holds one or more fills of the same product
    whose ``ts`` is within ``window`` seconds of the event (either side — a
    transaction can post slightly before *or* after the order diff notices the
    order gone) and whose units sum to at least the event's ``sold``.

    Matching is greedy and 1:1 on fills: each wallet fill can back at most one
    event, so two orders of the same item that vanished together don't both claim
    the same transaction (only one is confirmed until a second fill appears).
    Fills are consumed oldest-first; among events, oldest-first, so the earliest
    vanish binds to the earliest matching fill. Pure and idempotent: returns a NEW
    list of events (the inputs are not mutated), each a shallow copy carrying two
    added keys — ``wallet_confirmed`` (bool) and, when confirmed,
    ``confirmed_price`` (the units-weighted mean fill price, since the order's
    listed price can differ from the actual fill price). Non-``filled`` events
    (partials, expiries, buy orders) pass through untouched with
    ``wallet_confirmed=False``.
    """
    # Fills per product, oldest-first, with a per-fill "already claimed" flag so
    # one transaction never confirms two separate vanished orders.
    avail = {}
    for pid, fills in (ledger or {}).items():
        avail[str(pid)] = sorted(
            ({"ts": f.get("ts") or 0, "units": f.get("units") or 0,
              "price": f.get("price") or 0.0, "used": False}
             for f in fills if (f.get("units") or 0) > 0),
            key=lambda f: f["ts"])

    out = []
    # Oldest event first so the earliest vanish claims the earliest fill.
    for e in sorted(events or [], key=lambda x: x.get("ts") or 0):
        ev = dict(e)
        ev["wallet_confirmed"] = False
        need = ev.get("sold") or 0
        ambiguous = (ev.get("filled") and not ev.get("partial")
                     and not ev.get("expired") and not ev.get("is_buy_order"))
        if ambiguous and need > 0:
            ets = ev.get("ts") or 0
            cand = [f for f in avail.get(str(ev.get("type_id")), [])
                    if not f["used"] and abs(f["ts"] - ets) <= window]
            if sum(f["units"] for f in cand) >= need:
                got = 0
                cost = 0.0
                for f in cand:
                    if got >= need:
                        break
                    f["used"] = True
                    got += f["units"]
                    cost += f["units"] * f["price"]
                ev["wallet_confirmed"] = True
                ev["confirmed_price"] = (cost / got) if got else (ev.get("price") or 0.0)
        out.append(ev)
    return out


# ── Primitive allocators (building blocks of reconcile; individually tested) ──

def _open(lot):
    """Is this an *open, on-the-market-able* delivered lot? A lot is open iff it
    is delivered (``done_at`` set) and neither ``abandoned`` (unsold remainder
    written off) nor ``archived`` (a closed position the user filed away — the
    tracker board never shows it in a lane). Only open lots can carry a live sell
    order / the 🔗 badge; closed lots keep their already-realized sales but hold
    nothing the app treats as on the market, so an order never lands on them."""
    return (lot.get("done_at") is not None and not lot.get("abandoned")
            and not lot.get("archived") and not lot.get("dead"))


def _ordered_delivered(lots):
    """A product's delivered lots, oldest-produced first. The ONE ordering used
    everywhere sold/listed FIFO is laid down — by ``done_at`` (the production
    time), then ``id`` as a stable tiebreak. A lot is *delivered* iff it has a
    non-None ``done_at``; a lot with ``units`` <= 0 still sorts here but simply
    contributes no capacity. Sharing this key is what makes the sold-oldest-first
    and listed-oldest-first passes land on the *same* lots."""
    return sorted(
        (l for l in lots if l.get("done_at") is not None),
        key=lambda l: (l.get("done_at"), str(l.get("id"))))


def money_lots(lots):
    """The allocation view of rich lots (see :func:`reconcile`) that the WALLET
    money pass runs on: delivered lots only, capacity = ``cap`` (produced minus
    any abandoned write-off). Shared by :func:`reconcile` and the statistics
    replay (:func:`sales_stats` callers) so both allocate the exact same lots and
    the stats can never disagree with the tracker's realized figures."""
    return [{"id": l["id"], "units": l.get("cap") or 0,
             "cost_per_unit": l.get("cost_per_unit"),
             "sales_tax": l.get("sales_tax") or 0.0,
             "done_at": l.get("done_at")}
            for l in lots if l.get("done_at") is not None]


# How long after a dead lot's last wallet-claimed sale an order-diff (observed)
# fill can still be that same sale: the sweep that notices a volume drop runs
# after the sale itself, sometimes much later if the app wasn't open.
#
# The server sweeps every account's orders every few minutes (plus ESI's orders
# cache), so a twin normally trails its wallet sale by well under an hour. 6h
# tolerates a multi-hour outage. The trade-off runs both ways: an outage longer
# than this, right at a dead batch's final sale, lets that twin land on a live
# lot (a lasting +1, since sold is the max of the two streams); and a live
# batch's own listed sale inside the window can be taken by a dead lot with
# spare observed capacity (sold via instant-sells), which only delays that
# sale's real-time lead until the wallet reports it.
DEAD_OBSERVED_GRACE = 6 * 3600


def allocate_fifo(lots, fills, events=None):
    """FIFO-allocate a product's sold units across its produced lots.

    ``lots`` — delivered lots for one product, each
    ``{id, units, cost_per_unit, sales_tax, done_at}`` where ``units`` is the
    *allocatable capacity* (produced output, minus any abandoned write-off).
    Allocated oldest-produced first (see :func:`_ordered_delivered`). Dead
    (archived/stopped) lots come in with ``units`` = their frozen sold count, so
    they re-claim exactly the fills they already booked and never a fresh one.
    ``fills`` — sale fills for the same product, each
    ``{units, price, ts, transaction_id}``. Consumed oldest-sold first (by
    ``ts``); a fill spills across as many lots as needed.

    A fill only ever lands on a lot **already delivered when the sale happened**
    (``lot.done_at <= fill.ts``) — you can't sell a unit before you produce it.
    Without this gate the cumulative ledger's surplus fills (flipped stock,
    deleted/untracked builds, pre-tracking sales) would spill into a
    freshly-delivered lot and flip it straight to sold while the goods sit in the
    hangar. Such pre-delivery sales stay ``unallocated``. A fill with no ``ts``
    (legacy/migration) is treated as newest, so it can still land anywhere.
    A lot may also carry ``until``: fills dated after it (or undated) skip it
    — the observed-stream cutoff for a dead lot (see :func:`reconcile`).

    Returns ``(per_lot, summary)``:
      * ``per_lot`` — ``{lot_id: {sold, net, cost, profit}}`` for every lot
        (zero-filled). ``net`` uses that lot's frozen ``sales_tax`` (revenue
        after tax); ``cost`` its frozen ``cost_per_unit``; ``profit = net-cost``.
      * ``summary`` — ``{sold, net, cost, profit, unallocated}`` across the
        product. ``unallocated`` is units sold beyond total production (flipped
        stock) — excluded from every lot's profit; it isn't this batch's output.

    A lot missing cost/tax (old snapshot) still counts its ``sold`` units but
    contributes None-safe zeros to net/cost so it never poisons totals — its own
    ``profit`` is reported as None.

    ``events`` — optional list; when given, every individual allocation (one
    fill's slice landing on one lot) is appended as ``{lot_id, ts, units, net,
    cost}`` (``net``/``cost`` None on an uncostable lot). This is the *when* of
    each sale that the per-lot totals sum away — the statistics view buckets it
    over time — plus ``tax``, the sales tax that slice paid (``price × units ×
    rate``, the gap between gross and ``net``). Purely additive: the return
    value is identical either way.
    """
    ordered = [l for l in _ordered_delivered(lots) if (l.get("units") or 0) > 0]
    per_lot = {l["id"]: {"sold": 0, "net": 0.0, "cost": 0.0, "profit": 0.0,
                         "_costable": True}
               for l in lots}
    caps = [[l, l.get("units") or 0] for l in ordered]   # remaining capacity, in order
    fills_sorted = sorted(fills or [],
                          key=lambda f: (f.get("ts") if f.get("ts") is not None
                                         else float("inf")))
    total_sold = 0
    unallocated = 0
    for f in fills_sorted:
        remaining = f.get("units") or 0
        price = f.get("price") or 0.0
        fts = f.get("ts")
        total_sold += remaining
        # Scan every lot in FIFO order each fill: the oldest lot with free
        # capacity may be one this fill must skip (not yet delivered when it
        # sold), so a single monotonic pointer would wrongly stall.
        for cap_entry in caps:
            if remaining <= 0:
                break
            lot, cap = cap_entry
            if cap <= 0:
                continue
            done_at = lot.get("done_at")
            if fts is not None and done_at is not None and done_at > fts:
                continue    # lot not yet produced when this sale happened
            until = lot.get("until")
            if until is not None and (fts is None or fts > until):
                continue    # lot closed out before this sale (dead-lot cutoff)
            take = min(remaining, cap)
            cap_entry[1] -= take
            remaining -= take
            rec = per_lot[lot["id"]]
            rec["sold"] += take
            cpu = lot.get("cost_per_unit")
            tax = lot.get("sales_tax") or 0.0
            if cpu is None:
                rec["_costable"] = False
            else:
                rec["net"] += take * price * (1 - tax)
                rec["cost"] += take * cpu
            if events is not None:
                events.append({
                    "lot_id": lot["id"], "ts": fts, "units": take,
                    "net": None if cpu is None else take * price * (1 - tax),
                    "cost": None if cpu is None else take * cpu,
                    "tax": None if cpu is None else take * price * tax})
        if remaining > 0:
            unallocated += remaining
    net = cost = profit = 0.0
    sold = 0
    for rec in per_lot.values():
        sold += rec["sold"]
        if rec.pop("_costable") and rec["sold"] > 0:
            rec["profit"] = rec["net"] - rec["cost"]
            net += rec["net"]
            cost += rec["cost"]
            profit += rec["profit"]
        else:
            rec["profit"] = None if rec["sold"] > 0 else 0.0
    summary = {"sold": sold, "net": net, "cost": cost, "profit": profit,
               "unallocated": unallocated}
    return per_lot, summary


def allocate_listed(lots, per_lot, listed_units):
    """Distribute a product's live open-order volume across its lots' *held*
    (unsold) stock, oldest-produced first — so a single market order doesn't flag
    every delivered build of that product as "listed".

    ``lots`` — the product's delivered, non-abandoned lots, each
    ``{id, units, done_at}`` (``units`` = produced output).
    ``per_lot`` — the map from :func:`allocate_fifo` (each lot's ``sold`` count,
    so we list only its *unsold* remainder).
    ``listed_units`` — total ``volume_remain`` on the product's current open sell
    orders. Never tied to a specific order; laid against held stock oldest-first
    (the same order sales fill), so the oldest still-held batch shows on market.

    Returns ``{lot_id: listed_units}`` for every input lot (0 when nothing of it
    is on the market). Total listed is capped at units actually held — you can't
    have more of a tracked build on the market than you still hold.
    """
    out = {l["id"]: 0 for l in lots}
    remaining = max(0, listed_units or 0)
    for l in _ordered_delivered(lots):
        held = max(0, (l.get("units") or 0) - per_lot.get(l["id"], {}).get("sold", 0))
        take = min(remaining, held)
        out[l["id"]] = take
        remaining -= take
        if remaining <= 0:
            break
    return out


def product_pipeline(lots, per_lot, listed_units):
    """Aggregate one product's unit flow for the pipeline board.

    ``lots`` — every *non-abandoned* lot for the product (delivered or not), each
    carrying ``units`` and a ``done_at`` (None until delivered).
    ``per_lot`` — the map from :func:`allocate_fifo`.
    ``listed_units`` — units of this product on current open sell orders.

    Returns unit counts:
      * ``in_production`` — units of lots not yet delivered (planned/building).
      * ``produced``      — units of delivered lots.
      * ``sold``          — FIFO-allocated sold units (capped at ``produced``).
      * ``in_stock``      — ``produced - sold`` (held, whether listed or not).
      * ``listed``        — ``min(listed_units, in_stock)``.
      * ``unlisted``      — ``in_stock - listed``.
    """
    in_production = sum((l.get("units") or 0) for l in lots
                        if l.get("done_at") is None)
    produced = sum((l.get("units") or 0) for l in lots
                   if l.get("done_at") is not None)
    sold = sum(per_lot.get(l["id"], {}).get("sold", 0) for l in lots)
    sold = min(sold, produced)
    in_stock = max(0, produced - sold)
    listed = max(0, min(listed_units or 0, in_stock))
    return {
        "in_production": in_production,
        "produced": produced,
        "sold": sold,
        "in_stock": in_stock,
        "listed": listed,
        "unlisted": max(0, in_stock - listed),
    }


# ── The single authority ─────────────────────────────────────────────────────

def reconcile(lots, fills, listed_units, observed_fills=None):
    """Reconcile ONE product's lots against its wallet fills and open-order
    volume, in a single ordered pass — the sole place "sold", "listed" and the
    lifecycle stage are decided, so they can never disagree.

    TWO independent sale streams, on purpose (see KNOWN FAILURE MODES flaw 1):
      * ``fills`` — WALLET sell transactions. The source of truth for *money*
        (net / cost / profit), but ESI's ``/wallet/transactions`` feed lags the
        real sale by up to hours, so it must NOT gate the unit lifecycle.
      * ``observed_fills`` — units the app *physically watched leave* via the
        real-time order-diff (an open order's ``volume_remain`` dropping / the
        order filling). Timestamped ``{ts, units}`` (no price — money never comes
        from here). This is what drives ``sold`` / ``held`` / the stage, so a
        build reads "sold" the instant its order empties even while the wallet
        feed is still catching up. Money for those units lands later, from the
        wallet, and the two reconcile because each unit is capacity-capped and
        the streams are never merged (so nothing double-books).
    Per lot, ``sold`` (units) = ``max(wallet-allocated, observed-allocated)`` —
    the union, so a pure instant-sell the order-diff never saw (wallet-only) and
    a fresh listed sale the wallet hasn't reported yet (observed-only) both count.
    When ``observed_fills`` is None/empty the unit stream collapses to the wallet
    stream and behaviour is exactly as before (money and units share one FIFO).

    ``lots`` — every tracked build for the product, delivered or not, each a rich
    lot dict (see :func:`~lp-web._build_lot`):
      * ``id``
      * ``done_at``       — production timestamp (FIFO key + delivery gate), or
                            ``None`` while the lot is still in production.
      * ``planned_units`` — the batch's full output (used for in-production flow).
      * ``produced``      — produced units once delivered (0 while in production).
      * ``cap``           — allocatable capacity = produced − abandoned write-off.
      * ``cost_per_unit`` / ``sales_tax`` — frozen cost basis / tax for profit.
      * ``abandoned``     — the unsold remainder was written off; the lot is
                            closed, holds nothing, and can never be listed.

    Dead builds (archived / stopped) come in as lots flagged ``dead`` with
    ``cap`` = the units their frozen snapshot booked. They take part in the FIFO
    ONLY to keep the fills they already claimed (so one sale can't be frozen in
    a dead build and sold again on a live one — KNOWN FAILURE MODES flaw 4); they
    never list, never anchor, never count in flow/summary, and get no record in
    ``lots`` (the caller reads their frozen snapshot instead).
    ``fills`` — the product's wallet sell fills (``{units, price, ts,
    transaction_id}``).
    ``listed_units`` — total ``volume_remain`` on the product's open sell orders.

    Returns ``{lots, summary, flow, listed_anchor}``:
      * ``lots`` — ``{lot_id: {sold, held, listed, net, cost, profit, stage,
        is_listed_anchor}}``. ``stage`` is ``built`` / ``listed`` / ``sold`` for
        delivered lots, ``None`` for in-production lots (the caller resolves
        planned vs building from the live job). ``is_listed_anchor`` is True on
        exactly one lot — the oldest still-held lot carrying the open order —
        and only when the product actually has listed stock.
      * ``summary`` — product money roll-up from :func:`allocate_fifo`.
      * ``flow`` — unit-flow pipeline from :func:`product_pipeline`.
      * ``listed_anchor`` — the ``lot_id`` a market order's 🔗 badge links to, or
        ``None`` when nothing of the product is on the market. The badge shows
        **iff** this is not None — the same condition that makes some lot's stage
        ``listed`` — so the order badge and the tracker card always agree.

    INVARIANTS (checked by the chaos tests, relied on by the UI):
      * ``sum(lot.sold) == summary.sold ≤ total produced`` (overflow → unalloc).
      * ``sum(lot.listed) == flow.listed == min(listed_units, in_stock)``.
      * ``lot.stage == "listed"  ⟺  lot.listed > 0``.
      * ``lot.stage == "sold"    ⟺  abandoned, or produced>0 and sold≥produced``.
      * ``listed_anchor is not None  ⟺  any(lot.stage == "listed")  ⟺
        flow.listed > 0``  — the LINKED-badge theorem.
      * ``lot.listed ≤ lot.held``; a lot is only listed from held stock.
      * Idempotent: reconciling the same inputs again yields the same result.
    """
    # 1. Money: FIFO sold across delivered lots (capacity = cap). WALLET stream —
    #    the only source of net/cost/profit, but it lags the real sale.
    alloc_lots = money_lots(lots)
    dead_ids = {l["id"] for l in lots if l.get("dead")}
    events = [] if dead_ids else None
    per_lot, summary = allocate_fifo(alloc_lots, fills, events=events)
    lots = [l for l in lots if l["id"] not in dead_ids]
    if dead_ids:
        # Product money covers the live lots only (dead money is frozen).
        live_recs = [per_lot[l["id"]] for l in lots if l["id"] in per_lot]
        summary = dict(summary,
                       sold=sum(r["sold"] for r in live_recs),
                       net=sum(r["net"] for r in live_recs),
                       cost=sum(r["cost"] for r in live_recs),
                       profit=sum(r["profit"] or 0.0 for r in live_recs))

    # 1b. Units: the same FIFO over the PHYSICALLY-OBSERVED order-diff stream
    #     (price-free — money never comes from here). Real-time, so it's what the
    #     unit lifecycle (sold / held / stage) reads; the wallet only catches the
    #     money up later. Per lot, the unit "sold" is the UNION (max) of the two
    #     streams: a wallet-only instant-sell and an observed-only fresh listing
    #     sale both count, and because the streams are never concatenated the same
    #     unit can't book twice. No observed data → collapses to the wallet count.
    #     A dead lot competes here too, but only for fills up to a grace past its
    #     last wallet-claimed sale: past that, a sale can't be its stock.
    obs_lots = alloc_lots
    if dead_ids:
        last = {}
        for e in events:
            if e["lot_id"] in dead_ids and e.get("ts") is not None:
                last[e["lot_id"]] = max(last.get(e["lot_id"], e["ts"]), e["ts"])
        obs_lots = [dict(l, units=0) if l["id"] in dead_ids and l["id"] not in last
                    else dict(l, until=last[l["id"]] + DEAD_OBSERVED_GRACE)
                    if l["id"] in dead_ids else l
                    for l in alloc_lots]
    obs_per_lot, _obs_summary = allocate_fifo(obs_lots, observed_fills or [])
    sold_units = {l["id"]: max(per_lot.get(l["id"], {}).get("sold", 0),
                               obs_per_lot.get(l["id"], {}).get("sold", 0))
                  for l in lots}

    # 2. Listing: live order volume over held stock of *open* delivered lots,
    #    oldest-first (units = produced; held = produced − sold). Held uses the
    #    UNION sold (physical), so a build whose order emptied stops being listed
    #    the instant the units leave, not when the wallet feed catches up.
    #    Abandoned lots are closed positions holding nothing, so the order (and
    #    the 🔗 badge it drives) must NOT land on them or the badge would point at
    #    a written-off lot while the visible one reads Built. Dead lots were
    #    already dropped from ``lots`` after the FIFO passes.
    sold_view = {lid: {"sold": n} for lid, n in sold_units.items()}
    listable = [{"id": l["id"], "units": l.get("produced") or 0,
                 "done_at": l.get("done_at")}
                for l in lots if _open(l)]
    listed_map = allocate_listed(listable, sold_view, listed_units)

    # 3. Pipeline flow over *open* lots (in-production + delivered, not
    #    abandoned/archived) — the same visible set the listing pass draws on, so
    #    ``flow.listed`` equals the per-lot listed sum and the theorem holds.
    flow_lots = [{"id": l["id"],
                  "units": ((l.get("planned_units") or 0) if l.get("done_at") is None
                            else (l.get("produced") or 0)),
                  "done_at": l.get("done_at")}
                 for l in lots if not l.get("abandoned") and not l.get("archived")]
    flow = product_pipeline(flow_lots, sold_view, listed_units)

    # 4. Per-lot record: UNITS (sold/held/stage) from the physical union;
    #    MONEY (net/cost/profit) verbatim from the wallet stream. ``sold`` is the
    #    unit count the UI shows and the stage keys off; net/cost/profit trail it
    #    until the wallet feed reports the same units (then they converge).
    out_lots = {}
    for l in lots:
        lid = l["id"]
        money = per_lot.get(lid, {"sold": 0, "net": 0.0, "cost": 0.0,
                                  "profit": 0.0})
        sold_ct = sold_units.get(lid, 0)
        rec = {"sold": sold_ct,
               "net": money.get("net", 0.0), "cost": money.get("cost", 0.0),
               "profit": money.get("profit", 0.0),
               "sold_paid": money.get("sold", 0)}   # units the wallet has confirmed
        listed_ct = listed_map.get(lid, 0)
        rec["listed"] = listed_ct
        rec["is_listed_anchor"] = False
        if l.get("done_at") is None:
            rec["held"] = 0
            rec["stage"] = None                     # caller: planned vs building
        elif l.get("abandoned"):
            rec["held"] = 0
            rec["stage"] = "sold"                    # remainder written off
        elif (l.get("produced") or 0) > 0 and sold_ct >= (l.get("produced") or 0):
            rec["held"] = 0
            rec["stage"] = "sold"
        else:
            rec["held"] = max(0, (l.get("cap") or 0) - sold_ct)
            rec["stage"] = "listed" if listed_ct > 0 else "built"
        out_lots[lid] = rec

    # 5. The single anchor: oldest delivered lot carrying listed stock. Its
    #    existence is exactly the LINKED-badge condition — the ONE derivation
    #    both the market-order badge and the tracker card read.
    listed_anchor = None
    for l in _ordered_delivered(lots):
        if out_lots[l["id"]]["listed"] > 0:
            listed_anchor = l["id"]
            out_lots[l["id"]]["is_listed_anchor"] = True
            break

    # summary.sold is the UNION unit total (so sum(lot.sold) == summary.sold),
    # while net/cost/profit stay the wallet money — units lead, money trails.
    summary = dict(summary)
    summary["sold_paid"] = summary.get("sold", 0)     # wallet-confirmed units
    summary["sold"] = sum(sold_units.values())

    return {"lots": out_lots, "summary": summary, "flow": flow,
            "listed_anchor": listed_anchor}


# ── Market fees (broker + relist) ────────────────────────────────────────────
#
# Sales tax is a frozen per-build rate, but the broker fee you pay to LIST — and
# again every time you relist / reprice — is only ever visible in the wallet
# *journal* (``brokers_fee`` rows). Those rows carry no order id, so each fee is
# tied to a product by matching it against the order *issue* events the sweep
# observes (an order's ``issued`` timestamp moves on every list / modify, to the
# same instant the fee is charged). Fees that can't be matched stay unattributed
# rather than being guessed onto a build.

FEE_KEEP = 120 * 86400        # prune stored fees / issues older than this


def merge_broker_fees(store, entries, parse_ts, now=None):
    """Fold ESI wallet-journal rows into the fee store (a list of ``{id, ts,
    amount, cid}``), deduped by journal id. Only ``brokers_fee`` rows count; the
    stored ``amount`` is the positive ISK paid. Prunes anything older than
    :data:`FEE_KEEP`. Returns ``(store, changed)`` (mutated in place)."""
    seen = {e.get("id") for e in store}
    changed = False
    for r in entries or []:
        if r.get("ref_type") != "brokers_fee":
            continue
        rid = r.get("id")
        ts = parse_ts(r.get("date"))
        amt = abs(r.get("amount") or 0.0)
        if rid is None or rid in seen or ts is None or amt <= 0:
            continue
        store.append({"id": rid, "ts": ts, "amount": amt, "cid": r.get("_cid")})
        seen.add(rid)
        changed = True
    if now is not None:
        keep = [e for e in store if now - e["ts"] < FEE_KEEP]
        if len(keep) != len(store):
            store[:] = keep
            changed = True
    return store, changed


def merge_order_issues(store, orders, cid, parse_ts, now=None):
    """Record every distinct ``(order_id, issued)`` of a character's open SELL
    orders as a fee-causing event: a new listing, or a modify/relist (which resets
    ``issued``). ``store`` is a list of ``{key, ts, type_id, value, cid}`` where
    ``value`` is the order's remaining ISK value then (price × volume_remain) —
    what the broker fee is a percentage of. Returns ``(store, changed)``."""
    seen = {e.get("key") for e in store}
    changed = False
    for o in orders or []:
        if o.get("is_buy_order"):
            continue
        ts = parse_ts(o.get("issued"))
        oid = o.get("order_id")
        if ts is None or oid is None or o.get("type_id") is None:
            continue
        key = f"{oid}:{int(ts)}"
        if key in seen:
            continue
        store.append({"key": key, "ts": ts, "type_id": o["type_id"], "cid": cid,
                      "value": (o.get("price") or 0.0) * (o.get("volume_remain") or 0)})
        seen.add(key)
        changed = True
    if now is not None:
        keep = [e for e in store if now - e["ts"] < FEE_KEEP]
        if len(keep) != len(store):
            store[:] = keep
            changed = True
    return store, changed


def match_fees(fees, issues, window=120):
    """Attribute broker-fee journal rows to products via order-issue events.

    A fee and the issue that caused it share a timestamp (within ``window``
    seconds). Fees/issues are chained into time clusters; inside a cluster the
    fee rate is the cluster's total fee ÷ total issue value, and each fee (largest
    first) takes the unclaimed issue whose ``rate × value`` is closest to it, so a
    bulk relist of several items in the same second still pairs sensibly. One fee
    per issue. Returns ``({str(type_id): [{id, ts, amount, relist}]},
    unattributed)`` — ``unattributed`` is the ISK of fees with no matching issue.

    ``relist`` is True when the matched issue is NOT the first one seen for its
    order (``key`` = ``"<order_id>:<issued>"``, per character): a price
    adjustment of a live order rather than the fee for putting it up. An order
    already open when tracking began reads its first-seen issue as the listing,
    so the relist count is a floor."""
    items = sorted([(f["ts"], 0, f) for f in fees] + [(i["ts"], 1, i) for i in issues],
                   key=lambda t: (t[0], t[1]))
    clusters, cur, last = [], [], None
    for ts, kind, obj in items:
        if last is not None and ts - last > window:
            clusters.append(cur)
            cur = []
        cur.append((kind, obj))
        last = ts
    if cur:
        clusters.append(cur)
    first_issue = {}
    for i in issues:
        ok = (i.get("cid"), str(i.get("key", "")).split(":")[0])
        if ok not in first_issue or i["ts"] < first_issue[ok]:
            first_issue[ok] = i["ts"]
    by_type, unattributed = {}, 0.0
    for cl in clusters:
        cf = sorted([o for k, o in cl if k == 0], key=lambda f: -f["amount"])
        ci = [o for k, o in cl if k == 1]
        value = sum(i["value"] for i in ci)
        rate = (sum(f["amount"] for f in cf) / value) if value > 0 else 0.0
        free = list(ci)
        for f in cf:
            if not free:
                unattributed += f["amount"]
                continue
            best = min(free, key=lambda i: abs(f["amount"] - rate * i["value"]))
            free.remove(best)
            ok = (best.get("cid"), str(best.get("key", "")).split(":")[0])
            by_type.setdefault(str(best["type_id"]), []).append(
                {"id": f["id"], "ts": f["ts"], "amount": f["amount"],
                 "relist": best["ts"] > first_issue[ok]})
    return by_type, unattributed


def allocate_fees(lots, fees, events=None, shares=None):
    """Spread one product's attributed fees across its live lots.

    ``lots`` — the :func:`money_lots` view (``id``, ``units`` capacity, ``done_at``).
    ``fees`` — ``[{ts, amount}]`` for the product. ``events`` — the sale slices
    from :func:`allocate_fifo` (``lot_id``, ``ts``, ``units``).
    A fee is charged for listing the stock held at that moment, so it is split
    across the lots delivered by then, weighted by units still unsold at the fee's
    time (falling back to capacity when everything had already sold). A fee before
    any lot existed — stock this tracker never produced — is unallocated.

    ``shares`` — optional list; when given, every piece of a fee that lands on a
    lot is appended as ``{lot_id, ts, amount, frac, relist}`` where ``frac`` is
    that lot's fraction of the fee (so summing ``frac`` counts listings/relists
    per lot, and a fee split across lots still counts once overall). Purely
    additive: the return value is identical either way.
    Returns ``({lot_id: fees}, unallocated)``."""
    out = {l["id"]: 0.0 for l in lots}
    unallocated = 0.0
    for f in fees or []:
        ts = f.get("ts")
        elig = [l for l in lots
                if l.get("done_at") is not None and (ts is None or l["done_at"] <= ts)
                and (l.get("units") or 0) > 0]
        if not elig:
            unallocated += f["amount"]
            continue
        held = {}
        for l in elig:
            gone = sum((e.get("units") or 0) for e in (events or [])
                       if e.get("lot_id") == l["id"] and e.get("ts") is not None
                       and ts is not None and e["ts"] <= ts)
            held[l["id"]] = max(0, (l.get("units") or 0) - gone)
        if not sum(held.values()):
            held = {l["id"]: l.get("units") or 0 for l in elig}
        tot = sum(held.values())
        for lid, w in held.items():
            out[lid] += f["amount"] * w / tot
            if shares is not None and w:
                shares.append({"lot_id": lid, "ts": ts, "amount": f["amount"] * w / tot,
                               "frac": w / tot, "relist": bool(f.get("relist"))})
    return out, unallocated


# ── Instant-sell (dump) settling detector ────────────────────────────────────

def wallet_only_sale_pending(balances, tx_times, now, window=2 * 3600,
                             min_gap=90):
    """Heuristic: has ISK arrived that the itemized wallet feed hasn't reported?

    An instant-sell / dump is the one sale the app has NO per-build evidence for.
    You sell *into* someone's buy order, so — unlike a listed sale — none of YOUR
    open orders' ``volume_remain`` drops, so the real-time order-diff never sees
    it (:func:`merge_observed_fills` books nothing), and for up to ~1h ESI's
    ``/wallet/transactions`` feed hasn't itemized the fill either. In that gap the
    build honestly reads 0 sold even though the sale is realized in-game; there is
    no transaction to tie to a lot yet. The reconcile above can't flag it, and a
    per-build "pending?" badge would be a guess against every held unit.

    The ONE real-time signal a dump leaves is the **wallet balance**: it jumps the
    instant the sale settles (ESI caches ``/wallet`` only ~2 min), long before the
    transaction feed catches up. So we flag it at the ACCOUNT level, not per build:
    a *balance increase* that no ingested transaction near that time explains means
    ISK landed the feed hasn't priced — most likely a dump still working through.
    It self-clears the moment the transaction lands (a ``tx_times`` entry then sits
    in the gap) or the balance point ages out of ``window``.

    ``balances`` — ``[(ts, balance), ...]`` for ONE character (the wallet-history
    time-series), any order; only the two newest points are compared.
    ``tx_times`` — timestamps of that character's already-INGESTED wallet
    transactions (buys included: a buy also moves the balance, so it must be able
    to explain a *drop* or a jump-then-spend and not be mistaken for a pending
    sale). ``now`` — current epoch; the rise must be within ``window`` of it so a
    days-old jump doesn't nag. ``min_gap`` — ISK deltas smaller than this (station
    fees, tiny corrections) are ignored as noise.

    Returns True iff the newest balance sample is at least ``min_gap`` ISK above
    the previous one, that rise is within ``window`` of ``now``, and NO ingested
    transaction timestamp falls in the (prev_ts, latest_ts] interval to account
    for it. Pure and side-effect-free. Insufficient data → False.
    """
    pts = sorted((p for p in (balances or [])
                  if p and p[0] is not None and p[1] is not None),
                 key=lambda p: p[0])
    if len(pts) < 2:
        return False
    prev_ts, prev_bal = pts[-2]
    latest_ts, latest_bal = pts[-1]
    if latest_bal - prev_bal < min_gap:
        return False                      # no meaningful inflow (or a net outflow)
    if now - latest_ts > window:
        return False                      # the inflow is stale — don't nag forever
    # An ingested transaction inside the interval already explains the movement.
    for t in tx_times or []:
        if t is not None and prev_ts < t <= latest_ts:
            return False
    return True


# ── Sales statistics (the Industry → Statistics view) ────────────────────────
#
# The tracker answers "where is each batch now?"; statistics answers "what have
# I sold, when, and which blueprints actually pay?". Both read the SAME money:
# live builds replay reconcile's wallet FIFO (``allocate_fifo(money_lots(...),
# events=...)``) so every per-sale slice sums back to the build's realized
# figures, and dead (archived/stopped) builds — whose realized money is frozen
# with no timestamps — are placed in time by :func:`scale_to_frozen`. The
# totals here therefore always equal the tracker's realized profit.

_DAY = 86400


def scale_to_frozen(events, frozen, fallback_ts):
    """Re-weight a dead build's historically-replayed sale slices so they sum to
    its *frozen* realized snapshot exactly.

    A dead build's money is frozen at close-out and never re-derived, but the
    snapshot carries no timestamps. Replaying the all-lots FIFO (dead lots
    included, as they were when they sold) recovers *when* its units sold; that
    replay usually reproduces the frozen totals exactly, but a later archive
    order can shift a few fills between batches. So the replay supplies the time
    *shape* and the frozen snapshot the *amounts*: units, net and cost are each
    scaled by ``frozen / replayed``. When the replay has nothing usable for a
    figure (no slices, or zero of it) the whole frozen amount lands as one slice
    at ``fallback_ts`` (the replay's last sale, else delivery) — never lost.

    Sales tax isn't frozen, but it is a fixed fraction of the gross, so each
    slice's replayed ``tax`` is scaled by the same factor as its ``net``.

    ``events`` — ``[{ts, units, net, cost, tax}, ...]`` (net/cost/tax may be None).
    ``frozen`` — ``{units, net, cost_of_sold, ...}`` from the build.
    Returns a new list of ``{ts, units, net, cost, tax}``."""
    fz = frozen or {}
    want = {"units": fz.get("units") or 0, "net": fz.get("net") or 0.0,
            "cost": fz.get("cost_of_sold")}
    if not want["units"] and not want["net"]:
        return []
    have = {k: sum((e.get(k) or 0) for e in events) for k in want}
    have_tax = sum((e.get("tax") or 0) for e in events)
    # Tax per ISK of net, from the replay (0 when it has no net to read it off).
    tax_per_net = (have_tax / have["net"]) if have["net"] else 0.0
    usable = [e for e in events if (e.get("units") or 0) > 0]
    if not usable or not have["units"]:
        last = fallback_ts
        return [{"ts": last, "units": want["units"], "net": want["net"],
                 "cost": want["cost"], "tax": want["net"] * tax_per_net}]
    out = []
    for e in usable:
        r = {"ts": e.get("ts")}
        for k in ("units", "net", "cost"):
            if k == "cost" and want["cost"] is None:
                r[k] = None
            elif have[k]:
                r[k] = (e.get(k) or 0) * want[k] / have[k]
            else:
                # Replay has none of this figure (e.g. net 0 on an uncostable
                # lot) → spread it by units instead, so it still lands in time.
                r[k] = (e.get("units") or 0) * want[k] / have["units"]
        r["tax"] = r["net"] * tax_per_net
        out.append(r)
    return out


def _bucket_start(ts, period):
    """UTC start of the day / ISO week (Monday) / month containing ``ts``. EVE
    runs on UTC (downtime, market days), so buckets follow it, not local time."""
    d = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
    d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        d -= _dt.timedelta(days=d.weekday())
    elif period == "month":
        d = d.replace(day=1)
    return int(d.timestamp())


def _next_bucket(start, period):
    d = _dt.datetime.fromtimestamp(start, _dt.timezone.utc)
    if period == "day":
        d += _dt.timedelta(days=1)
    elif period == "week":
        d += _dt.timedelta(days=7)
    else:
        d = (d.replace(day=28) + _dt.timedelta(days=4)).replace(day=1)
    return int(d.timestamp())


def _margin(profit, cost):
    """Return on cost, in percent: profit over everything the sold (and written-
    off) units cost to build. None when there's no cost basis to divide by."""
    return (profit / cost * 100.0) if cost and cost > 0 else None


def _empty_bucket(start):
    return {"start": start, "units": 0.0, "revenue": 0.0, "gross": 0.0, "tax": 0.0,
            "fees": 0.0, "relists": 0.0, "profit": 0.0, "_p": {}}


def sales_stats(events, since=None, periods=("day", "week", "month")):
    """Aggregate per-sale slices into the Statistics view's three answers.

    ``events`` — one dict per sale slice (or write-off):
    ``{build_id, type_id, name, ts, done_at, units, net, cost, writeoff}`` plus
    optional ``tax`` (sales tax the slice paid, already out of ``net``), ``fee``
    (broker/relist ISK) and ``listings`` / ``relists`` (how many broker-fee
    charges — fractional when a fee was split across batches).
    ``net``/``cost`` are None for an uncostable lot (old snapshot): its units
    count, its money doesn't (same as the tracker). ``writeoff`` is the frozen
    cost of an abandoned remainder — a realized loss with no units.
    ``since`` — drop slices before this epoch (the range filter); None = all.

    Profit = net − cost − writeoff − fees, so the totals equal the tracker's
    realized profit over the same builds. Margin = profit ÷ (cost + writeoff):
    the return on everything that batch's sold-or-written-off units cost to make.

    Returns ``{totals, products, timeline}``:
      * ``totals``  — blueprints (distinct products sold), batches, units, revenue
        (net of sales tax), gross (revenue + tax: what buyers paid), tax, fees
        (broker + relist), listings, relists, cost, writeoff, profit, margin.
      * ``products`` — one row per product, sorted by profit desc: the totals'
        fields plus ``profit_per_unit``, ``avg_days_to_sell`` (unit-weighted
        delivery → sale), ``first_sale`` / ``last_sale``.
      * ``timeline`` — ``{period: [{start, blueprints, units, revenue, gross,
        tax, fees, relists, profit, products:[{type_id, name, units, profit}]}]}``
        for each period, gap-
        filled with empty buckets so the time axis is continuous.
    """
    evs = [e for e in (events or []) if e.get("ts") is not None
           and (since is None or e["ts"] >= since)]
    prods = {}
    for e in evs:
        p = prods.setdefault(e["type_id"], {
            "type_id": e["type_id"], "name": e.get("name") or "?",
            "units": 0.0, "revenue": 0.0, "tax": 0.0, "cost": 0.0, "writeoff": 0.0,
            "fees": 0.0, "listings": 0.0, "relists": 0.0,
            "_builds": set(), "_wait": 0.0, "_wait_units": 0.0,
            "first_sale": None, "last_sale": None})
        u = e.get("units") or 0
        p["units"] += u
        if e.get("net") is not None and e.get("cost") is not None:
            p["revenue"] += e["net"]
            p["tax"] += e.get("tax") or 0.0
            p["cost"] += e["cost"]
        p["writeoff"] += e.get("writeoff") or 0.0
        p["fees"] += e.get("fee") or 0.0
        p["listings"] += e.get("listings") or 0.0
        p["relists"] += e.get("relists") or 0.0
        if u > 0:
            p["_builds"].add(e.get("build_id"))
            p["first_sale"] = e["ts"] if p["first_sale"] is None else min(p["first_sale"], e["ts"])
            p["last_sale"] = e["ts"] if p["last_sale"] is None else max(p["last_sale"], e["ts"])
            if e.get("done_at") is not None:
                p["_wait"] += u * max(0, e["ts"] - e["done_at"])
                p["_wait_units"] += u
    products = []
    for p in prods.values():
        p["profit"] = p["revenue"] - p["cost"] - p["writeoff"] - p["fees"]
        p["gross"] = p["revenue"] + p["tax"]
        # Fractional fee shares sum back to whole charges per product; round
        # away the float dust so the UI can show plain counts.
        p["listings"] = round(p["listings"], 6)
        p["relists"] = round(p["relists"], 6)
        p["margin"] = _margin(p["profit"], p["cost"] + p["writeoff"])
        p["batches"] = len(p.pop("_builds"))
        p["profit_per_unit"] = p["profit"] / p["units"] if p["units"] else None
        wu = p.pop("_wait_units")
        w = p.pop("_wait")
        p["avg_days_to_sell"] = (w / wu / _DAY) if wu else None
        products.append(p)
    products.sort(key=lambda p: p["profit"], reverse=True)

    sold = [p for p in products if p["units"] > 0]
    tot = {k: sum(p[k] for p in products)
           for k in ("units", "revenue", "gross", "tax", "cost", "writeoff", "fees",
                     "listings", "relists", "profit")}
    tot["blueprints"] = len(sold)
    tot["batches"] = sum(p["batches"] for p in products)
    tot["margin"] = _margin(tot["profit"], tot["cost"] + tot["writeoff"])

    timeline = {}
    for period in periods:
        buckets = {}
        for e in evs:
            k = _bucket_start(e["ts"], period)
            bk = buckets.setdefault(k, _empty_bucket(k))
            u = e.get("units") or 0
            money = (e.get("net") is not None and e.get("cost") is not None)
            prof = (((e["net"] - e["cost"]) if money else 0.0)
                    - (e.get("writeoff") or 0.0) - (e.get("fee") or 0.0))
            bk["units"] += u
            if money:
                bk["revenue"] += e["net"]
                bk["tax"] += e.get("tax") or 0.0
                bk["gross"] += e["net"] + (e.get("tax") or 0.0)
            bk["fees"] += e.get("fee") or 0.0
            bk["relists"] += e.get("relists") or 0.0
            bk["profit"] += prof
            bp = bk["_p"].setdefault(e["type_id"], {
                "type_id": e["type_id"], "name": e.get("name") or "?",
                "units": 0.0, "profit": 0.0})
            bp["units"] += u
            bp["profit"] += prof
        rows = []
        if buckets:
            cur, last = min(buckets), max(buckets)
            while cur <= last:
                bk = buckets.get(cur) or _empty_bucket(cur)
                plist = sorted(bk.pop("_p").values(), key=lambda x: x["profit"],
                               reverse=True)
                bk["products"] = plist
                bk["relists"] = round(bk["relists"], 6)
                bk["blueprints"] = sum(1 for x in plist if x["units"] > 0)
                rows.append(bk)
                cur = _next_bucket(cur, period)
        timeline[period] = rows
    return {"totals": tot, "products": products, "timeline": timeline}
