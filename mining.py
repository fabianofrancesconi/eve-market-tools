#!/usr/bin/env python3
"""Mining tracker: a durable mining ledger plus *measured* time spent mining.

WHAT ESI GIVES US
=================
``/characters/{id}/mining/`` returns one row per UTC day × solar system ×
resource with that day's running quantity. It keeps 30 days, and its cache is
regenerated about every 10 minutes (``Last-Modified`` says when). The rows carry
no time of day, so on their own they can say *what* was mined but not *how long it
took*, and that time is what an ISK/hour comparison needs.

HOW TIME IS MEASURED
====================
The server polls the ledger continuously (see ``lp-web.py``). Every new snapshot
is diffed against the previous one: a row whose quantity grew means that resource
was mined in the window between the two snapshots. Each such growth is stored as
a *tick* ``{c: char, t: snapshot time, w: previous snapshot time, d/s/y: the
row's date/system/type, u: units gained}``.

A delta is only *timed* when the previous snapshot is recent
(``MAX_CONTIG_GAP``). After downtime (a deploy, a server restart, a long ESI
outage) one delta could hold hours of mining, and pinning all of it to a single
10-minute window would make ISK/hour wildly wrong. Those deltas still count
toward the quantity totals (the durable ``rows``); they just stay out of the
timed figures, and the UI reports the share it could time as *coverage*.

Ticks close together (within ``SESSION_GAP``) form a *session*. A session's
duration runs from its first tick to its last, plus half of the first window:
mining started somewhere inside the first window, and halfway is the unbiased
guess. Gaps shorter than ``SESSION_GAP`` (hauling to station, warping between
belts) stay inside the session on purpose. The question is "how much ISK per
hour of my time", and that time includes the overhead.

Within a session, time is split across resources by m³ share. Mining rate is
measured in m³/s, so m³ is the fair proxy for laser-time.

STORAGE
=======
One JSON blob per account (``mining_ledger:<account_id>`` in mono_kv)::

    {"v": 1,
     "chars": {"<cid>": {"rows": {"<date>|<system>|<type>": qty},
                          "last_obs": <epoch of last ingested snapshot>}},
     "ticks": [{c, t, w, d, s, y, u}, …]}

``rows`` only ever grows (max of what we have seen), so it outlives ESI's 30-day
window. Everything else here is pure: no I/O apart from ``resolve_type_info``.
"""
from datetime import datetime, timezone
from pathlib import Path

import sso_core
from lp_core import ESI, HEADERS, load_json, save_json

LEDGER_VERSION = 1

# ESI regenerates the mining ledger cache about every 10 minutes.
WINDOW_SECS = 600
# Two snapshots further apart than this: the delta between them can't be pinned
# to a short window, so it counts toward totals but isn't timed.
MAX_CONTIG_GAP = 1800
# Ticks further apart than this start a new session.
SESSION_GAP = 1800

KIND_ORE, KIND_ICE, KIND_GAS, KIND_MOON = "ore", "ice", "gas", "moon"
KINDS = (KIND_ORE, KIND_MOON, KIND_ICE, KIND_GAS)
KIND_LABELS = {KIND_ORE: "Ore", KIND_MOON: "Moon ore", KIND_ICE: "Ice", KIND_GAS: "Gas"}

_ICE_GROUP_IDS = {465}
_GAS_GROUP_IDS = {711}
_MOON_GROUP_IDS = {1884, 1920, 1921, 1922, 1923}


def empty_ledger():
    return {"v": LEDGER_VERSION, "chars": {}, "ticks": []}


def normalize_ledger(blob):
    """A well-formed ledger from whatever was stored (None, older shape, …)."""
    if not isinstance(blob, dict):
        return empty_ledger()
    blob.setdefault("v", LEDGER_VERSION)
    if not isinstance(blob.get("chars"), dict):
        blob["chars"] = {}
    if not isinstance(blob.get("ticks"), list):
        blob["ticks"] = []
    return blob


def row_key(date, system_id, type_id):
    return f"{date}|{int(system_id)}|{int(type_id)}"


def split_row_key(key):
    date, system_id, type_id = key.split("|")
    return date, int(system_id), int(type_id)


def ingest(ledger, cid, rows, observed_at):
    """Merge one ESI ledger snapshot for one character into ``ledger`` (in place).

    ``observed_at`` is the snapshot's time, ideally ESI's Last-Modified. A
    snapshot no newer than the last one ingested is ignored, so polling faster
    than the cache refreshes never double-counts. Returns ``(changed_rows,
    new_ticks)``: how many durable rows grew, and how many of those growths were
    timed."""
    ch = ledger["chars"].setdefault(str(cid), {"rows": {}, "last_obs": None})
    ch.setdefault("rows", {})
    prev_obs = ch.get("last_obs")
    if prev_obs is not None and observed_at <= prev_obs:
        return 0, 0
    # The first snapshot ever is a baseline: what it holds was mined at unknown
    # times. Later snapshots are timed only if the previous one is recent.
    timed = prev_obs is not None and (observed_at - prev_obs) <= MAX_CONTIG_GAP
    changed = new_ticks = 0
    for r in rows or []:
        try:
            date = str(r["date"])
            system_id = int(r["solar_system_id"])
            type_id = int(r["type_id"])
            qty = int(r["quantity"])
        except (KeyError, TypeError, ValueError):
            continue
        key = row_key(date, system_id, type_id)
        old = int(ch["rows"].get(key, 0))
        if qty <= old:
            continue
        ch["rows"][key] = qty
        changed += 1
        if timed:
            ledger["ticks"].append({"c": int(cid), "t": observed_at, "w": prev_obs,
                                    "d": date, "s": system_id, "y": type_id,
                                    "u": qty - old})
            new_ticks += 1
    ch["last_obs"] = observed_at
    return changed, new_ticks


def classify(info):
    """Resource kind (ore / moon / ice / gas) from a type's group."""
    gid = (info or {}).get("group_id")
    gname = ((info or {}).get("group_name") or "").lower()
    if gid in _ICE_GROUP_IDS or gname == "ice":
        return KIND_ICE
    if gid in _GAS_GROUP_IDS or "cloud" in gname:
        return KIND_GAS
    if gid in _MOON_GROUP_IDS or "moon asteroid" in gname:
        return KIND_MOON
    return KIND_ORE


def resolve_type_info(type_ids, session, cache_dir):
    """{type_id: {name, volume, group_id, group_name, kind}}, cached on disk.

    Built from ESI's /universe/types and /universe/groups. A mining ledger only
    holds a few dozen distinct resources, so the one-off fetch per new type is
    cheap. A failed fetch is not cached, so it's retried next time."""
    path = Path(cache_dir) / "mining_types.json"
    cache = {int(k): v for k, v in load_json(path, {}).items()}
    groups = {}
    for v in cache.values():
        if v.get("group_id") is not None and v.get("group_name"):
            groups[v["group_id"]] = v.get("group_name")
    changed = False
    for tid in sorted(set(type_ids)):
        hit = cache.get(tid)
        # An entry whose group lookup failed is fetched again, not kept for good.
        if hit and (hit.get("group_id") is None or hit.get("group_name")):
            continue
        try:
            r = session.get(f"{ESI}/universe/types/{tid}/", headers=HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            t = r.json()
            gid = t.get("group_id")
            if gid is not None and gid not in groups:
                g = session.get(f"{ESI}/universe/groups/{gid}/", headers=HEADERS, timeout=30)
                if g.status_code != 200 or not g.json().get("name"):
                    continue
                groups[gid] = g.json()["name"]
            info = {"name": t.get("name"), "volume": t.get("volume"),
                    "group_id": gid, "group_name": groups.get(gid)}
        except Exception:  # noqa: BLE001
            continue
        info["kind"] = classify(info)
        cache[tid] = info
        changed = True
    if changed:
        save_json(path, {str(k): v for k, v in cache.items()})
    return cache


def type_ids_in(ledger):
    ids = set()
    for ch in ledger["chars"].values():
        for key in ch.get("rows", {}):
            ids.add(split_row_key(key)[2])
    return ids


def system_ids_in(ledger):
    ids = set()
    for ch in ledger["chars"].values():
        for key in ch.get("rows", {}):
            ids.add(split_row_key(key)[1])
    return ids


def _date_of(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def build_sessions(ticks):
    """Group timed ticks into per-character sessions, oldest first.

    Each session: {cid, start, end, hours, ticks: [...]}. See the module
    docstring for how duration is estimated."""
    by_char = {}
    for t in ticks:
        by_char.setdefault(t["c"], []).append(t)
    sessions = []
    for cid, ts in by_char.items():
        ts.sort(key=lambda x: x["t"])
        cur = None
        for t in ts:
            if cur is not None and t["t"] - cur["last"] <= SESSION_GAP:
                cur["ticks"].append(t)
                cur["last"] = t["t"]
                continue
            cur = {"cid": cid, "first": t["t"], "last": t["t"], "ticks": [t],
                   "lead": min(WINDOW_SECS, max(0.0, t["t"] - (t.get("w") or t["t"])))}
            sessions.append(cur)
    out = []
    for s in sessions:
        # Mining began somewhere in the first window; half of it is the unbiased
        # guess. A window of 0 (shouldn't happen) still gives a small floor.
        lead = (s["lead"] or WINDOW_SECS) / 2
        start = s["first"] - lead
        out.append({"cid": s["cid"], "start": start, "end": s["last"],
                    "hours": (s["last"] - start) / 3600.0, "ticks": s["ticks"]})
    out.sort(key=lambda s: s["start"])
    return out


def pace_by_kind(ticks, types):
    """{kind: measured m³/hour or None}: your mining pace per kind of resource,
    from every timed session. Session time is split across resources by m³."""
    acc = {k: {"m3": 0.0, "hours": 0.0} for k in KINDS}
    for s in build_sessions(ticks):
        m3_by_kind = {}
        for t in s["ticks"]:
            info = types.get(t["y"]) or {}
            k = info.get("kind") or KIND_ORE
            m3_by_kind[k] = m3_by_kind.get(k, 0.0) + t["u"] * float(info.get("volume") or 0.0)
        total = sum(m3_by_kind.values())
        for k, m3 in m3_by_kind.items():
            share = (m3 / total) if total else 1.0 / len(m3_by_kind)
            acc[k]["m3"] += m3
            acc[k]["hours"] += s["hours"] * share
    return {k: _ratio(v["m3"], v["hours"]) for k, v in acc.items()}


def _day_start(date):
    return datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def first_mined_ts(ledger):
    """Epoch of the start of the first day anything was mined, or None."""
    dates = [split_row_key(k)[0] for ch in ledger["chars"].values() for k in ch.get("rows", {})]
    return _day_start(min(dates)) if dates else None


def holdings_from_assets(assets, type_ids, cid):
    """Where one character's mined resources physically are, from its assets.

    Returns one entry per asset stack of a mined type::

        {cid, type_id, units, loc_id, loc_kind, in_ship, ship_item_id,
         ship_type_id, undocked}

    ``loc_kind`` is where the outermost item sits: "station", "structure",
    "space" (a solar system: an undocked ship) or "unknown". ``in_ship`` means
    the stack is in a ship's hold (cargo, ore hold, fleet hangar …) somewhere in
    its container chain, i.e. *in transit*. ``undocked`` means that ship is in
    space, where it can be lost."""
    by_id = {a["item_id"]: a for a in assets or [] if a.get("item_id") is not None}
    out = []
    for a in assets or []:
        if a.get("type_id") not in type_ids or not a.get("quantity"):
            continue
        cur, ship, depth = a, None, 0
        while True:
            parent = by_id.get(cur.get("location_id"))
            if (ship is None and parent is not None
                    and cur.get("location_flag") in sso_core.CARGO_FLAGS):
                ship = parent
            if parent is None or depth > 12:
                break
            cur, depth = parent, depth + 1
        lt = cur.get("location_type")
        loc_kind = {"station": "station", "solar_system": "space",
                    "item": "structure"}.get(lt, "unknown")
        out.append({
            "cid": int(cid), "type_id": a["type_id"], "units": int(a["quantity"]),
            "loc_id": cur.get("location_id"), "loc_kind": loc_kind,
            "in_ship": ship is not None,
            "ship_item_id": ship.get("item_id") if ship else None,
            "ship_type_id": ship.get("type_id") if ship else None,
            "undocked": ship is not None and loc_kind == "space",
        })
    return out


def holdings_by_type(items):
    """{type_id: {"transit": units, "stored": units}} summed over characters."""
    out = {}
    for h in items or []:
        t = out.setdefault(h["type_id"], {"transit": 0, "stored": 0})
        t["transit" if h["in_ship"] else "stored"] += h["units"]
    return out


def locations(items, types, prices):
    """Mined resources grouped by where they are: one row per ship hold (in
    transit) or per station / structure (stored). Names are filled in by the
    caller; rows carry the ids it needs. Ships first, at-risk (undocked) first,
    then by value."""
    groups = {}
    for h in items or []:
        key = (f"ship:{h['ship_item_id']}" if h["in_ship"]
               else f"{h['loc_kind']}:{h['loc_id']}")
        g = groups.setdefault(key, {
            "key": key, "loc_id": h["loc_id"], "loc_kind": h["loc_kind"],
            "in_ship": h["in_ship"], "undocked": h["undocked"],
            "ship_type_id": h["ship_type_id"], "cid": h["cid"], "cids": set(),
            "units": 0, "m3": 0.0, "isk": 0.0, "res": {}})
        info = types.get(h["type_id"]) or {}
        m3 = h["units"] * float(info.get("volume") or 0.0)
        isk = h["units"] * float(prices.get(h["type_id"]) or 0.0)
        g["cids"].add(h["cid"])
        g["units"] += h["units"]
        g["m3"] += m3
        g["isk"] += isk
        r = g["res"].setdefault(h["type_id"], {"type_id": h["type_id"],
                                               "name": info.get("name") or str(h["type_id"]),
                                               "units": 0, "isk": 0.0})
        r["units"] += h["units"]
        r["isk"] += isk
    rows = []
    for g in groups.values():
        res = sorted(g.pop("res").values(), key=lambda r: -r["isk"])
        g["cids"] = sorted(g["cids"])
        rows.append({**g, "resources": res})
    rows.sort(key=lambda r: (not r["in_ship"], not r["undocked"], -r["isk"]))
    return rows


def _ts_of(iso):
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _walk_items(items, out):
    for it in items or []:
        if not isinstance(it, dict):
            continue
        tid = it.get("item_type_id")
        if tid is not None:
            e = out.setdefault(str(int(tid)), {"destroyed": 0, "dropped": 0})
            e["destroyed"] += int(it.get("quantity_destroyed") or 0)
            e["dropped"] += int(it.get("quantity_dropped") or 0)
        _walk_items(it.get("items"), out)   # containers carry their contents


def slim_killmail(km, character_ids):
    """One of your losses, reduced to what the mining flow needs, or None when
    the victim isn't one of ``character_ids``. ``items`` is every item in the
    wreck by type (nested containers included), split into destroyed and dropped:
    either way it's gone from your assets, as a dropped item is the killer's loot."""
    if not isinstance(km, dict):
        return None
    victim = km.get("victim") or {}
    cid = victim.get("character_id")
    if cid is None or int(cid) not in {int(c) for c in character_ids}:
        return None
    items = {}
    _walk_items(victim.get("items"), items)
    return {"id": km.get("killmail_id"), "cid": int(cid), "t": km.get("killmail_time"),
            "ts": _ts_of(km.get("killmail_time")), "sys": km.get("solar_system_id"),
            "ship": victim.get("ship_type_id"), "items": items}


def pipeline(ledger, types, prices, sales, listed, holdings=None, losses=None):
    """Where the mined resources went: sold, on the market, or still unsold.

    All time, per resource. ``sales`` is the account's wallet sell ledger
    ``{str(type_id): [{ts, units, price}, …]}`` and ``listed`` its open sell-order
    volume ``{str(type_id): units}`` (both recorded by the Industry tracker for
    every item). Sales only count from the first day that resource was mined, so
    older trades of the same item don't show up as selling your mining.

    ``holdings`` ({type_id: {transit, stored}}, see holdings_by_type) splits
    what's not sold or listed into *in transit* (in a ship's hold, at risk) and
    *stored* (resting in a station or structure). ``losses`` ([slim_killmail])
    adds *lost*: units of that resource destroyed or dropped when one of your
    ships died, counting only kills after you first mined it. Whatever is left
    is *other*: reprocessed, compressed, used in a build, given away, or simply
    not visible yet (assets lag by up to an hour). Without holdings (no asset
    access) it all stays in *other*.

    ``to_sell`` is what you can still sell: listed plus what's in your assets.
    Without holdings it falls back to listed plus everything unaccounted for.

    Sold ISK is what buyers actually paid (before sales tax and broker fees).
    Everything else is valued at the current hub price, an estimate.
    The same item bought or looted elsewhere can't be told apart from mined
    stock, so sold + listed is capped at what was mined (sold ISK pro rata), and
    ``extra_units`` reports the excess."""
    mined, first = {}, {}
    for ch in ledger["chars"].values():
        for key, qty in ch.get("rows", {}).items():
            date, _sid, tid = split_row_key(key)
            mined[tid] = mined.get(tid, 0) + int(qty)
            if tid not in first or date < first[tid]:
                first[tid] = date
    rows = []
    for tid, units in mined.items():
        info = types.get(tid) or {}
        p = float(prices.get(tid) or 0.0)
        since = _day_start(first[tid])
        fills = [f for f in (sales or {}).get(str(tid), [])
                 if f.get("ts") is not None and f["ts"] >= since]
        sold_units = sum(int(f.get("units") or 0) for f in fills)
        sold_isk = sum(int(f.get("units") or 0) * float(f.get("price") or 0.0) for f in fills)
        listed_units = int((listed or {}).get(str(tid)) or 0)
        held = (holdings or {}).get(tid) or {}
        transit_units = int(held.get("transit") or 0)
        stored_units = int(held.get("stored") or 0)
        kills = []
        for km in losses or []:
            ts, e = km.get("ts"), (km.get("items") or {}).get(str(tid))
            if not e or ts is None or ts < since:
                continue
            n = int(e.get("destroyed") or 0) + int(e.get("dropped") or 0)
            if n > 0:
                kills.append({"id": km.get("id"), "t": km.get("t"), "units": n,
                              "dropped": int(e.get("dropped") or 0)})
        lost_units = sum(k["units"] for k in kills)
        # Capped in this order, so the rarest/most actionable states win: what
        # sold, what's listed, what a killmail proves is gone, what's at risk in
        # a hold, what's safely stored.
        sold_c = min(sold_units, units)
        listed_c = min(listed_units, units - sold_c)
        lost_c = min(lost_units, units - sold_c - listed_c)
        transit_c = min(transit_units, units - sold_c - listed_c - lost_c)
        stored_c = min(stored_units, units - sold_c - listed_c - lost_c - transit_c)
        other = units - sold_c - listed_c - lost_c - transit_c - stored_c
        unsold = transit_c + stored_c + other
        to_sell = listed_c + (transit_c + stored_c if holdings is not None else unsold)
        rows.append({
            "type_id": tid, "name": info.get("name") or str(tid),
            "kind": info.get("kind") or KIND_ORE, "since": first[tid],
            "mined_units": units, "mined_isk": units * p,
            # Only the mined share of the sales: extra units sold from other
            # sources are reported in extra_units, at the average sale price.
            "sold_units": sold_c,
            "sold_isk": sold_isk * (sold_c / sold_units) if sold_units else 0.0,
            "avg_sale_price": _ratio(sold_isk, sold_units), "price": p or None,
            "listed_units": listed_c, "listed_isk": listed_c * p,
            "unsold_units": unsold, "unsold_isk": unsold * p,
            "transit_units": transit_c, "transit_isk": transit_c * p,
            "stored_units": stored_c, "stored_isk": stored_c * p,
            "lost_units": lost_c, "lost_isk": lost_c * p, "lost_kills": kills,
            "other_units": other, "other_isk": other * p,
            "to_sell_units": to_sell, "to_sell_isk": to_sell * p,
            "sold_share": _ratio(sold_c, units),
            "extra_units": max(0, sold_units + listed_units + lost_units
                               + transit_units + stored_units - units),
            "last_sale": max((f["ts"] for f in fills), default=None),
        })
    rows.sort(key=lambda r: -(r["mined_isk"] or r["mined_units"]))
    since_all = min(first.values()) if first else None
    tot = {k: sum(r[k] for r in rows) for k in
           ("mined_isk", "sold_isk", "listed_isk", "unsold_isk",
            "transit_isk", "stored_isk", "lost_isk", "other_isk", "to_sell_isk")}
    # The kills that took mined resources, newest first, with what each cost.
    by_kill = {}
    for r in rows:
        for k in r["lost_kills"]:
            e = by_kill.setdefault(k["id"], {"id": k["id"], "t": k["t"], "isk": 0.0, "units": 0})
            e["units"] += k["units"]
            e["isk"] += k["units"] * (r["price"] or 0.0)
    meta = {km.get("id"): km for km in losses or []}
    kills = []
    for e in by_kill.values():
        km = meta.get(e["id"]) or {}
        kills.append({**e, "sys": km.get("sys"), "ship": km.get("ship"), "cid": km.get("cid"),
                      "ship_isk": km.get("ship_isk"), "total_isk": km.get("total_isk")})
    kills.sort(key=lambda k: k.get("t") or "", reverse=True)
    # What the ships themselves (hull + fit, zKillboard's estimate) cost.
    tot["ships_lost_isk"] = sum(k["ship_isk"] or 0 for k in kills)
    return {"since": since_all, "totals": tot, "types": rows, "kills": kills,
            "holdings_known": holdings is not None,
            "losses_known": losses is not None}


def _union_hours(intervals):
    """Total hours covered by possibly-overlapping (start, end) intervals."""
    total, cur_s, cur_e = 0.0, None, None
    for s, e in sorted(intervals):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return total / 3600.0


def _ratio(a, b):
    return (a / b) if b else None


def summarize(ledger, types, prices, char_names=None, system_names=None,
              since_date=None, now=None):
    """Everything the Mining tab shows, for rows dated on/after ``since_date``
    (``YYYY-MM-DD``; None = all time).

    ``types``: {type_id: {name, volume, kind}} (see resolve_type_info).
    ``prices``: {type_id: ISK per unit}, the current hub price. Values use
    *current* prices: the point is comparing what each resource is worth now.

    Time comes in two flavours. *Measured* hours come from the timed ticks.
    *Estimated* hours cover the mining that couldn't be timed: its m³ divided by
    your pace (measured m³/h for that kind of resource, over all time, since
    pace is a property of your ship and skills, not of the date range)."""
    char_names = char_names or {}
    system_names = system_names or {}

    def vol(tid):
        return float((types.get(tid) or {}).get("volume") or 0.0)

    def price(tid):
        p = prices.get(tid)
        return float(p) if p else 0.0

    def kind(tid):
        return (types.get(tid) or {}).get("kind") or KIND_ORE

    def in_range(date):
        return since_date is None or date >= since_date

    # ── totals from the durable rows (timed or not) ──────────────────────────
    per_type = {}
    per_char = {}
    per_system = {}
    daily = {}
    for cid_s, ch in ledger["chars"].items():
        cid = int(cid_s)
        for key, qty in ch.get("rows", {}).items():
            date, system_id, tid = split_row_key(key)
            if not in_range(date):
                continue
            m3, isk = qty * vol(tid), qty * price(tid)
            t = per_type.setdefault(tid, {"units": 0, "m3": 0.0, "isk": 0.0,
                                          "timed_units": 0, "timed_m3": 0.0,
                                          "timed_isk": 0.0, "hours": 0.0})
            t["units"] += qty
            t["m3"] += m3
            t["isk"] += isk
            c = per_char.setdefault(cid, {"m3": 0.0, "isk": 0.0, "hours": 0.0,
                                          "timed_isk": 0.0})
            c["m3"] += m3
            c["isk"] += isk
            sy = per_system.setdefault(system_id, {"m3": 0.0, "isk": 0.0})
            sy["m3"] += m3
            sy["isk"] += isk
            d = daily.setdefault(date, {"isk": 0.0, "m3": 0.0,
                                        "by_kind": {k: 0.0 for k in KINDS}})
            d["isk"] += isk
            d["m3"] += m3
            d["by_kind"][kind(tid)] += isk

    # ── timed figures from the ticks ─────────────────────────────────────────
    ticks = [t for t in ledger["ticks"] if in_range(t.get("d") or _date_of(t["t"]))]
    sessions_out = []
    intervals = []
    for s in build_sessions(ticks):
        s_types = {}
        systems = set()
        for t in s["ticks"]:
            st = s_types.setdefault(t["y"], 0)
            s_types[t["y"]] = st + t["u"]
            systems.add(t["s"])
        s_m3 = sum(u * vol(tid) for tid, u in s_types.items())
        s_isk = sum(u * price(tid) for tid, u in s_types.items())
        for tid, u in s_types.items():
            share = (u * vol(tid) / s_m3) if s_m3 else 1.0 / len(s_types)
            tt = per_type.get(tid)
            if tt is not None:
                tt["timed_units"] += u
                tt["timed_m3"] += u * vol(tid)
                tt["timed_isk"] += u * price(tid)
                tt["hours"] += s["hours"] * share
        c = per_char.setdefault(s["cid"], {"m3": 0.0, "isk": 0.0, "hours": 0.0,
                                           "timed_isk": 0.0})
        c["hours"] += s["hours"]
        c["timed_isk"] += s_isk
        intervals.append((s["start"], s["end"]))
        top = sorted(s_types.items(), key=lambda kv: -(kv[1] * price(kv[0])))
        sessions_out.append({
            "character_id": s["cid"],
            "character_name": char_names.get(s["cid"], str(s["cid"])),
            "start": s["start"], "end": s["end"], "hours": s["hours"],
            "m3": s_m3, "isk": s_isk, "isk_per_hour": _ratio(s_isk, s["hours"]),
            "systems": sorted(system_names.get(x, str(x)) for x in systems),
            "resources": [{"type_id": tid,
                           "name": (types.get(tid) or {}).get("name") or str(tid),
                           "units": u, "isk": u * price(tid)} for tid, u in top],
        })
    sessions_out.sort(key=lambda s: -s["start"])

    # ── per-resource table, incl. "what would I make mining this instead" ───
    rate_by_kind = pace_by_kind(ledger["ticks"], types)
    types_out = []
    for tid, t in per_type.items():
        info = types.get(tid) or {}
        k = kind(tid)
        v = vol(tid)
        isk_per_m3 = (price(tid) / v) if v else None
        m3_per_hour = _ratio(t["timed_m3"], t["hours"])
        your_rate = rate_by_kind.get(k)
        untimed_m3 = max(0.0, t["m3"] - t["timed_m3"])
        est_hours = (untimed_m3 / your_rate) if (untimed_m3 and your_rate) else 0.0
        types_out.append({
            "type_id": tid, "name": info.get("name") or str(tid), "kind": k,
            "units": t["units"], "m3": t["m3"], "isk": t["isk"],
            "price": price(tid) or None, "isk_per_m3": isk_per_m3,
            "hours": t["hours"], "m3_per_hour": m3_per_hour,
            "untimed_m3": untimed_m3, "est_hours": est_hours,
            # Untimed mining of a kind you've never timed can't be estimated.
            "unestimated_m3": untimed_m3 if (untimed_m3 and not your_rate) else 0.0,
            "isk_per_hour": _ratio(t["timed_isk"], t["hours"]),
            # Your measured m³/h for this kind of resource × what a m³ of this one
            # is worth: the ISK/h you'd expect mining it at your usual pace.
            "potential_isk_per_hour": (your_rate * isk_per_m3
                                       if your_rate and isk_per_m3 is not None else None),
        })
    types_out.sort(key=lambda r: -r["isk"])

    chars_out = []
    for cid, c in per_char.items():
        chars_out.append({"character_id": cid,
                          "character_name": char_names.get(cid, str(cid)),
                          "m3": c["m3"], "isk": c["isk"], "hours": c["hours"],
                          "isk_per_hour": _ratio(c["timed_isk"], c["hours"])})
    chars_out.sort(key=lambda r: -r["isk"])

    systems_out = sorted(({"system_id": sid, "name": system_names.get(sid, str(sid)),
                           "m3": v["m3"], "isk": v["isk"]}
                          for sid, v in per_system.items()), key=lambda r: -r["isk"])

    total_isk = sum(t["isk"] for t in per_type.values())
    total_m3 = sum(t["m3"] for t in per_type.values())
    timed_isk = sum(t["timed_isk"] for t in per_type.values())
    timed_m3 = sum(t["timed_m3"] for t in per_type.values())
    char_hours = sum(s["hours"] for s in sessions_out)
    wall_hours = _union_hours(intervals)
    est_hours = sum(r["est_hours"] for r in types_out)
    unestimated_m3 = sum(r["unestimated_m3"] for r in types_out)
    return {
        "totals": {
            "isk": total_isk, "m3": total_m3,
            "timed_isk": timed_isk, "timed_m3": timed_m3,
            "char_hours": char_hours, "wall_hours": wall_hours,
            # ISK per hour of one character's time, and per hour of yours (alts
            # mining side by side overlap in wall-clock time).
            "isk_per_char_hour": _ratio(timed_isk, char_hours),
            "isk_per_hour": _ratio(timed_isk, wall_hours),
            "coverage": _ratio(timed_m3, total_m3),
            # Measured (wall-clock) + estimated hours for the untimed part. The
            # estimate is per character-time: alts' untimed overlap is unknown.
            "est_hours": est_hours,
            "total_hours": wall_hours + est_hours,
            "unestimated_m3": unestimated_m3,
            "sessions": len(sessions_out),
        },
        "rate_by_kind": rate_by_kind,
        "daily": [{"date": d, **v} for d, v in sorted(daily.items())],
        "types": types_out,
        "sessions": sessions_out,
        "characters": chars_out,
        "systems": systems_out,
    }
