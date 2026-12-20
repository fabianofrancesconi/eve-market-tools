"""Mining location finder: where to mine a resource near a base, and how risky
each place is.

CCP's Agency window (which lists ore sites per system) has no API, so what a
system holds is predicted from the published spawn rules (EVE University,
"Asteroids and ore", "Ice harvesting" and "Gas cloud harvesting", read Dec
2026) and then overridden by evidence: what *you* actually mined there, from
your own mining ledger.

Danger is scored from public data only:
  * the system's security band (and whether a 0.5 system borders lowsec),
  * mining-ship losses in the last 7 days (zKillboard, per region),
  * ship / pod kills and traffic sampled hourly from ESI's public
    /universe/system_kills/ and /universe/system_jumps/.

Everything here is pure (no I/O) except the loaders at the bottom, so the rules
and the scoring are unit-tested directly.
"""
import json
import math
import re
import time
from collections import deque
from pathlib import Path

JITA_SYSTEM_ID = 30000142
MAX_JUMPS = 15
WEEK_SECS = 7 * 24 * 3600

# ── resources ────────────────────────────────────────────────────────────────
# Base type ids (verified against ESI /universe/ids, Dec 2026). Prices and m³
# come from these; ledger evidence is matched by ore *group* name, which is the
# base ore's name for every variant (Concentrated Veldspar → group "Veldspar").
ORE_IDS = {
    "Veldspar": 1230, "Scordite": 1228, "Pyroxeres": 1224, "Plagioclase": 18,
    "Omber": 1227, "Kernite": 20, "Jaspet": 1226, "Hemorphite": 1231,
    "Hedbergite": 21, "Gneiss": 1229, "Dark Ochre": 1232, "Crokite": 1225,
    "Bistot": 1223, "Arkonor": 22, "Mercoxit": 11396, "Spodumain": 19,
    "Mordunium": 74521, "Ducinium": 74533, "Eifyrium": 74529, "Ytirium": 74525,
}
ICE_IDS = {
    "Clear Icicle": 16262, "White Glaze": 16265, "Blue Ice": 16264,
    "Glacial Mass": 16263, "Glare Crust": 16266, "Dark Glitter": 16267,
    "Gelidus": 16268, "Krystallos": 16269,
}
# Booster gases, the only gas in known space (fullerenes are wormhole-only).
# 10 m³ a unit, all in group 711 "Harvestable Cloud".
GAS_IDS = {
    "Amber Mykoserocin": 28694, "Azure Mykoserocin": 28695, "Celadon Mykoserocin": 28696,
    "Golden Mykoserocin": 28697, "Lime Mykoserocin": 28698, "Malachite Mykoserocin": 28699,
    "Vermillion Mykoserocin": 28700, "Viridian Mykoserocin": 28701,
    "Amber Cytoserocin": 25268, "Azure Cytoserocin": 25279, "Celadon Cytoserocin": 25275,
    "Golden Cytoserocin": 25273, "Lime Cytoserocin": 25277, "Malachite Cytoserocin": 25276,
    "Vermillion Cytoserocin": 25278, "Viridian Cytoserocin": 25274,
}
RESOURCE_IDS = {**ORE_IDS, **ICE_IDS, **GAS_IDS}


def resource_kind(name):
    if name in ICE_IDS:
        return "ice"
    return "gas" if name in GAS_IDS else "ore"


# ── quarters (which empire's ore set a system gets) ─────────────────────────
AMARR, CALDARI, GALLENTE, MINMATAR = "amarr", "caldari", "gallente", "minmatar"
FACTION_QUARTER = {
    500003: AMARR, 500007: AMARR, 500008: AMARR, 500012: AMARR, 500019: AMARR,
    500001: CALDARI, 500010: CALDARI,
    500004: GALLENTE, 500020: GALLENTE,
    500002: MINMATAR, 500011: MINMATAR,
}

# Null-sec belts follow the region's security class letter, not a quarter.
NULL_CLASS = {}
for _cls, _regions in {
    "F": "Detorid, Cache, Insmother, Impass, Feythabolis, Tenerifis, Omist",
    "G": "Stain, Esoteria, Querious, Paragon Soul, Delve, Period Basis",
    "H": "Vale of the Silent, Tribute, Venal, Geminate, Deklein, Tenal, Branch",
    "I": "Wicked Creek, Scalding Pass, Great Wildlands, Curse, Catch, Immensea, Providence",
    "J": "Pure Blind, Syndicate, Fade, Cloud Ring, Outer Ring, Fountain",
    "K": "Cobalt Edge, Perrigen Falls, Malpais, Oasa, Kalevala Expanse, Outer Passage, "
         "Etherium Reach, The Spire",
}.items():
    for _r in _regions.split(", "):
        NULL_CLASS[_r] = _cls

# (true-sec threshold, {class: ore}) — a system gets every row at or above its sec.
_NULL_BELTS = [
    (0.0, {"G": "Kernite", "H": "Pyroxeres", "J": "Pyroxeres"}),
    (-0.4, {"G": "Pyroxeres"}),
    (-0.5, {"F": "Bistot", "H": "Kernite", "J": "Bistot"}),
    (-0.6, {"F": "Arkonor", "G": "Bistot"}),
    (-0.7, {"F": "Pyroxeres", "I": "Arkonor"}),
    (-0.8, {c: "Mercoxit" for c in "FGHIJ"}),
    (-0.9, {"H": "Bistot", "I": "Kernite", "J": "Arkonor"}),
]

# Empire systems with ice fields, by quarter (EVE University "Ice harvesting",
# "Locations in Empire Space"). The Ammatar list uses Amarr ice.
ICE_SYSTEMS = {
    AMARR: """Afivad Anath Avada Bashakru Bordan Bourar Cabeki Chanoun Claini Dantan Dihra
        Enal Erkinen Esteban Feshur Gasavak Gemodi Gosalav Haras Hezere Hoseen Illi
        Jarzalad Jerma Kamih Kothe Menri Miah Modun Moutid Naguton Nebian Oberen
        Ordion Pemsah Raravoss Riavayed Sadana Schmaeel Seil Sosala Sosan Talidal
        Tannakan Tisot Upt Ussad Vezila Warouh Yahyerer Zatamaka Zazamye Zorenyen""",
    CALDARI: """Aakari Ahtulaima Dantumi Elonaya Fuskunen Gekutami Halaima Hallanen Hasama
        Hentogaira Hurtoken Hysera Jotenen Kehjari Kiskoken Mitsolen Obe Oishami Osmon
        Oto Outuni Passari Pavanakka Piekura Prism Reitsato Silen Sirseshin Teimo
        Uchomida Uotila Vattuolen Wuos Yoma""",
    GALLENTE: """Actee Aeschee Agoze Alachene Alparena Alsavoinon Antollare Ardallabier Atlulle
        Aubenall Avaux Aydoteaux Brapelille Cadelanne Carirgnottin Carrou Chelien
        Costolle Cumemare Deninard Eugales Fliet Gallusiene Indregulle Jaschercis
        Lamadent Mannar Maut Mercomesier Misneden Niballe Palmon Rancer Ratillose
        Ruerrotta Stegette Thelan Tolle Uphallant Vaurent Vevelonel""",
    MINMATAR: """Abudban Asgeir Barkrik Dantbeinn Egmar Emolgranlan Endrulf Eszur Eygfe Finanar
        Gedugaud Hegfunden Helgatild Hodrold Hrokkur Nakugard Nein Oddelulf Oppold
        Osvetur Sirekur Teonusude Todifrauan Turnur Uisper Vard Varigne Weld Wiskeber""",
}


def _ice_quarter_by_name(extra=None):
    out = {}
    for q, names in ICE_SYSTEMS.items():
        for n in names.split():
            out[n] = q
    for n in (extra or {}).get("Ammatar", ()):
        out[n] = AMARR
    return out


ICE_AMMATAR = "Astabih Faspera Gamis Gelhan Kenobanala Lilmad Mahti Majamar Nakah Yishinoon".split()
ICE_QUARTER = _ice_quarter_by_name({"Ammatar": ICE_AMMATAR})
FACTION_ICE = {AMARR: "Clear Icicle", CALDARI: "White Glaze", GALLENTE: "Blue Ice",
               MINMATAR: "Glacial Mass"}


# Gas sites (EVE University "Gas cloud harvesting", read Dec 2026). They're
# cosmic signatures: probe them down. Each colour spawns per region, not in a
# set list of systems, so any system of the region can hold one.
# Mykoserocin: the regions of the colour's two nebulae (small + large), any
# security. The wiki calls its list "not exhaustive".
MYKO_REGIONS = {c: frozenset(r.split(", ")) for c, r in {
    "Lime": "Aridia, Curse, Derelik, Kador, Khanid, Kor-Azor, Omist, Solitude, Wicked Creek",
    "Malachite": "Aridia, Insmother, Kor-Azor, Curse, Omist, Solitude, Tash-Murkon, Khanid, "
                 "Scalding Pass",
    "Amber": "Black Rise, Lonetrek, Outer Passage, Sinq Laison, The Citadel, The Forge, "
             "The Spire, Everyshore, Vale of the Silent",
    "Golden": "Black Rise, Etherium Reach, Everyshore, Lonetrek, Outer Passage, Perrigen Falls, "
              "Sinq Laison, The Citadel, The Spire, Malpais",
    "Celadon": "Domain, Genesis, Placid, Solitude, Fountain, Essence, Pure Blind",
    "Viridian": "Essence, Fountain, Placid, Tenal, Venal, Domain, Genesis, Pure Blind",
    "Azure": "Curse, Derelik, Devoid, The Bleak Lands, Heimatar, Molden Heath, Insmother, "
             "Metropolis, Tenerifis",
    "Vermillion": "Curse, Derelik, Devoid, The Bleak Lands, Great Wildlands, Detorid, Heimatar, "
                  "Insmother, Metropolis, Omist, Tenerifis, Immensea",
}.items()}
# Cytoserocin: one empire region's low-sec systems per colour (safe, stable
# clouds), plus one null region per colour whose clouds are unstable.
CYTO_LOW = {"Lime": "Derelik", "Malachite": "Aridia", "Amber": "The Forge",
            "Golden": "Lonetrek", "Celadon": "Solitude", "Viridian": "Placid",
            "Azure": "Molden Heath", "Vermillion": "Heimatar"}
CYTO_NULL = {"Lime": "Catch", "Malachite": "Delve", "Amber": "Vale of the Silent",
             "Golden": "Tenal", "Celadon": "Fountain", "Viridian": "Cloud Ring",
             "Azure": "Wicked Creek", "Vermillion": "Feythabolis"}
CYTO_HAZARD = ("Null-sec Cytoserocin clouds are unstable: a harvester cycle can make one "
               "explode and damage your ship, and the bigger sites have NPCs")


def expected_gas(sec, region_name):
    """[{name, kind "gas", source "gas", hazard?}] a system's region can spawn."""
    ds = display_sec(sec)
    out = [{"name": f"{c} Mykoserocin", "kind": "gas", "source": "gas"}
           for c, regions in MYKO_REGIONS.items() if region_name in regions]
    for c, region in CYTO_LOW.items():
        if region == region_name and 0.0 < ds < 0.5:
            out.append({"name": f"{c} Cytoserocin", "kind": "gas", "source": "gas"})
    for c, region in CYTO_NULL.items():
        if region == region_name and ds <= 0.0:
            out.append({"name": f"{c} Cytoserocin", "kind": "gas", "source": "gas",
                        "hazard": CYTO_HAZARD})
    return out


# Which gas a site holds, from its name (the probe scanner shows the site's
# name once it's scanned past 25%).
_NEBULAE = {
    "Lime Mykoserocin": "Sister Helix", "Malachite Mykoserocin": "Wild Blackeye",
    "Amber Mykoserocin": "Sunspark Diablo", "Golden Mykoserocin": "Smoking Ring",
    "Celadon Mykoserocin": "Calabash Glass", "Viridian Mykoserocin": "Bright Sparking",
    "Azure Mykoserocin": "Ghost Eagle", "Vermillion Mykoserocin": "Flame Pipe",
    "Lime Cytoserocin": "Emerald Cheetah Duo Leopard Rimy",
    "Malachite Cytoserocin": "Crimson Cobra Crab_Spider Hazy Hidden Whirling",
    "Amber Cytoserocin": "Bandit Fluttering Rocky Dewy Foggy Shimmering Spacious",
    "Golden Cytoserocin": "Profiteer Moth Swarm Lion Shiny Gaseous",
    "Celadon Cytoserocin": "Phoenix Flowing Thick Diamond Massive Peacock",
    "Viridian Cytoserocin": "Forgotten Frosty Goose Icy Pale Polar_Bear",
    "Azure Cytoserocin": "Rapture Crystal Snowy_Owl Arctic_Fox Glistening Murky",
    "Vermillion Cytoserocin": "Saintly Boisterous Cardinal Red_Dragonfly Wispy",
}
NEBULA_GAS = {f"{w.replace('_', ' ')} Nebula": gas
              for gas, words in _NEBULAE.items() for w in words.split()}

_SIG_ID = re.compile(r"^[A-Z]{3}-\d{3}$")
_SIG_GROUPS = ("Gas Site", "Data Site", "Relic Site", "Combat Site", "Wormhole",
               "Ore Site", "Ice Site")


def parse_probe_scan(text):
    """What a pasted probe-scanner result says (select the results in game,
    Ctrl+C): {"sigs": cosmic signatures, "unresolved": those not yet scanned
    to 25% (group unknown), "gas": [{"id", "site", "gas"}]}. Anomalies are
    skipped. Returns None if the text holds no scanner rows at all."""
    sigs = unresolved = 0
    gas = []
    for line in (text or "").splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if not cols or not _SIG_ID.match(cols[0]):
            continue
        if "Cosmic Anomaly" in cols:
            continue
        sigs += 1
        group = next((g for g in _SIG_GROUPS if g in cols), None)
        if group is None:
            unresolved += 1
        elif group == "Gas Site":
            site = next((c for c in cols if c.endswith("Nebula") or c.endswith("Reservoir")), "")
            gas.append({"id": cols[0], "site": site or None, "gas": NEBULA_GAS.get(site)})
    if not sigs:
        return None
    return {"sigs": sigs, "unresolved": unresolved, "gas": gas}


SCAN_KEEP = 14 * 86400


def record_scan(store, system_id, report, now, who=None):
    """Fold one system's scan report into store (in place) and return the
    entry. report: parse_probe_scan()'s result, or a manual verdict
    {"verdict": "none"} / {"verdict": "gas", "gas": name or None}. A system
    keeps only its latest report: sites come and go, so older ones are moot."""
    if "verdict" in report:
        if report["verdict"] == "gas":
            entry = {"verdict": "gas", "gas": [{"id": None, "site": None,
                                                "gas": report.get("gas")}]}
        else:
            entry = {"verdict": "none", "gas": []}
    else:
        entry = {"verdict": "gas" if report["gas"] else
                 ("partial" if report["unresolved"] else "none"),
                 "gas": report["gas"], "sigs": report["sigs"],
                 "unresolved": report["unresolved"]}
    entry["at"] = now
    if who:
        entry["by"] = who
    store[str(int(system_id))] = entry
    prune_scans(store, now)
    return entry


def prune_scans(store, now):
    for k in [k for k, v in store.items() if now - (v.get("at") or 0) > SCAN_KEEP]:
        del store[k]
    return store


# ── security ─────────────────────────────────────────────────────────────────
def display_sec(sec):
    """The security status EVE shows: rounded to 0.1, but anything just above
    0.0 shows as 0.1 (it's still lowsec)."""
    if sec is None:
        return None
    if 0.0 < sec < 0.05:
        return 0.1
    return math.floor(sec * 10 + 0.5) / 10


def space_of(sec):
    ds = display_sec(sec)
    if ds >= 0.5:
        return "high"
    if ds > 0.0:
        return "low"
    return "null"


# ── map graph ────────────────────────────────────────────────────────────────
def bfs(adj, origin, max_jumps, allow=None):
    """{system_id: jumps} for every system within max_jumps gates of origin.
    allow(system_id) -> bool restricts which systems a route may pass through
    (e.g. highsec only); the origin is always allowed."""
    dist = {origin: 0}
    q = deque([origin])
    while q:
        s = q.popleft()
        if dist[s] >= max_jumps:
            continue
        for n in adj.get(s, ()):
            if n in dist or (allow and not allow(n)):
                continue
            dist[n] = dist[s] + 1
            q.append(n)
    return dist


def quarter_of(sys, region_quarter):
    q = FACTION_QUARTER.get(sys.get("f"))
    return q or region_quarter.get(sys.get("r"))


def region_quarters(systems):
    """{region_id: quarter} by majority of the region's faction-held systems, for
    the few empire systems without an empire faction (e.g. CONCORD's)."""
    votes = {}
    for s in systems.values():
        q = FACTION_QUARTER.get(s.get("f"))
        if q:
            votes.setdefault(s["r"], {}).setdefault(q, 0)
            votes[s["r"]][q] += 1
    return {r: max(v, key=v.get) for r, v in votes.items()}


# ── what spawns where ───────────────────────────────────────────────────────
def expected_resources(sys, quarter, region_name, borders_low=False, fw=False):
    """[{name, kind, source}] predicted for a system. Sources: "belt",
    "anomaly" (common Agency ore site), "rare" (rare Agency site), "ice",
    "gas" (a gas site: a cosmic signature you probe down)."""
    sec = sys["s"]
    ds = display_sec(sec)
    out = []

    def add(names, source, kind="ore"):
        for n in names:
            if not any(r["name"] == n for r in out):
                out.append({"name": n, "kind": kind, "source": source})

    if ds >= 0.5:
        add(["Veldspar", "Scordite"], "belt")
        if ds <= 0.9:
            add({AMARR: ["Pyroxeres"], CALDARI: ["Pyroxeres"], GALLENTE: ["Plagioclase"],
                 MINMATAR: ["Plagioclase"]}.get(quarter, []), "belt")
            if quarter == CALDARI and ds <= 0.7:
                add(["Plagioclase"], "belt")
        if ds <= 0.8:
            add(["Omber", "Kernite"], "rare")
        if ds == 0.5 and borders_low:
            add(["Mordunium", "Ducinium", "Eifyrium", "Ytirium"], "rare")
    elif ds > 0.0:
        add({AMARR: ["Pyroxeres", "Kernite", "Jaspet"], CALDARI: ["Kernite", "Pyroxeres"],
             GALLENTE: ["Omber", "Jaspet"], MINMATAR: ["Kernite", "Omber"]}.get(quarter, []),
            "belt")
        if ds <= 0.2:
            add({AMARR: ["Hemorphite"], CALDARI: ["Hedbergite"], GALLENTE: ["Hemorphite"],
                 MINMATAR: ["Hedbergite"]}.get(quarter, []), "belt")
        add(["Jaspet", "Gneiss", "Dark Ochre", "Crokite", "Hedbergite", "Hemorphite"], "anomaly")
        if not fw:
            add(["Mordunium"], "rare")
    else:
        cls = NULL_CLASS.get(region_name)
        if cls == "K":
            add(["Bistot", "Arkonor", "Mercoxit"], "belt")
        elif cls:
            for threshold, by_cls in _NULL_BELTS:
                if sec <= threshold and by_cls.get(cls):
                    add([by_cls[cls]], "belt")

    ice_q = ICE_QUARTER.get(sys["n"])
    if ice_q:
        ices = [FACTION_ICE[ice_q]]
        if ds <= 0.4:
            ices.append("Glare Crust")
        if ds <= 0.1:
            ices.append("Dark Glitter")
        add(ices, "ice", kind="ice")
    for g in expected_gas(sec, region_name):
        if not any(r["name"] == g["name"] for r in out):
            out.append(g)
    return out


def ledger_evidence(ledger_rows, types):
    """{system_id: {resource_name: {"units", "last"}}} from your mining ledger,
    keyed by ore group name (all variants of an ore share its group) or ice type
    name. ledger_rows: iterable of (date, system_id, type_id, units)."""
    out = {}
    for date, sid, tid, units in ledger_rows:
        info = types.get(tid) or {}
        kind = info.get("kind")
        if kind not in ("ore", "ice", "gas", "moon"):
            continue
        name = info.get("name") if kind in ("ice", "gas") else (info.get("group_name") or info.get("name"))
        if not name:
            continue
        e = out.setdefault(sid, {}).setdefault(name, {"units": 0, "last": None, "kind": kind,
                                                      "type_id": tid})
        e["units"] += units
        if not e["last"] or date > e["last"]:
            e["last"] = date
    return out


# ── danger ───────────────────────────────────────────────────────────────────
DANGER_LEVELS = [  # (upper bound, key, label)
    (12, "afk", "AFK-safe"),
    (25, "low", "Low risk"),
    (45, "alert", "Stay alert"),
    (65, "danger", "Dangerous"),
    (101, "extreme", "Absolute danger"),
]


def danger_level(score):
    for bound, key, label in DANGER_LEVELS:
        if score < bound:
            return key, label
    return DANGER_LEVELS[-1][1], DANGER_LEVELS[-1][2]


def danger(sec, borders_low=False, miner_losses=0, miner_losses_near=0,
           kills_24h=None, pods_24h=None, jumps_per_hour=None, hours_sampled=0):
    """{score 0..100, level, label, reasons[]}: how risky it is to mine here.

    Security sets the floor (high-sec 0.5 is where gankers work; low/null has
    no CONCORD). Mining ships actually killed here in the last week weigh most;
    other ship kills and (outside high-sec) traffic add to it."""
    ds = display_sec(sec)
    reasons = []
    if ds >= 0.5:
        base = {1.0: 2, 0.9: 2, 0.8: 3, 0.7: 6, 0.6: 9}.get(ds, 14)
        if ds == 0.5:
            reasons.append("0.5: the slowest CONCORD response in high-sec")
        if borders_low:
            base += 4
            reasons.append("borders low-sec")
    elif ds > 0.0:
        base = 40 + (0.4 - ds) * 25
        reasons.append(f"low-sec ({ds:.1f}): no CONCORD")
    else:
        base = 55
        reasons.append("null-sec: no CONCORD, bubbles")
    score = base
    if miner_losses:
        score += min(40, 15 * math.sqrt(miner_losses))
        reasons.append(f"{miner_losses} mining ship{'s' if miner_losses != 1 else ''} "
                       f"killed here in 7 days")
    if miner_losses_near:
        score += min(8, 3 * math.sqrt(miner_losses_near))
        reasons.append(f"{miner_losses_near} mining ship{'s' if miner_losses_near != 1 else ''} "
                       f"killed next door in 7 days")
    if kills_24h:
        score += min(15, 5 * math.log2(1 + kills_24h))
        span = "24h" if hours_sampled >= 24 else f"{hours_sampled}h sampled"
        reasons.append(f"{kills_24h} ship kill{'s' if kills_24h != 1 else ''} ({span})")
    if jumps_per_hour and ds < 0.5:
        score += min(10, jumps_per_hour / 20)
        if jumps_per_hour >= 40:
            reasons.append(f"busy: ~{round(jumps_per_hour)} jumps/hour")
    score = int(round(max(0, min(100, score))))
    key, label = danger_level(score)
    if not miner_losses and not kills_24h and ds >= 0.5:
        reasons.append("no recent kills")
    return {"score": score, "level": key, "label": label, "reasons": reasons}


# ── ESI system stats accumulation ────────────────────────────────────────────
def ingest_system_stats(store, kind, rows, stamp, keep):
    """Fold one hourly ESI snapshot into store (in place). kind "kills" rows are
    {system_id, ship_kills, pod_kills, npc_kills}; "jumps" rows are {system_id, ship_jumps}.
    stamp is the snapshot's Last-Modified epoch (dedupes repeats); only systems
    in keep are stored. Returns True if this snapshot was new."""
    seen = store.setdefault("seen", {})
    if seen.get(kind) == stamp:
        return False
    seen[kind] = stamp
    hour = str(int(stamp // 3600 * 3600))
    if kind == "kills":
        bucket = store.setdefault("kills", {}).setdefault(hour, {})
        for r in rows:
            sid = r.get("system_id")
            k, p = r.get("ship_kills") or 0, r.get("pod_kills") or 0
            n = r.get("npc_kills") or 0
            if sid in keep and (k or p or n):
                bucket[str(sid)] = [k, p, n]      # older snapshots hold [k, p]
        store.setdefault("kill_hours", [])
        if hour not in store["kill_hours"]:
            store["kill_hours"].append(hour)
    else:
        day = str(int(stamp // 86400 * 86400))
        bucket = store.setdefault("jumps", {}).setdefault(day, {})
        counted = store.setdefault("jump_hours", {})
        counted[day] = counted.get(day, 0) + 1
        for r in rows:
            sid = r.get("system_id")
            if sid in keep:
                bucket[str(sid)] = bucket.get(str(sid), 0) + (r.get("ship_jumps") or 0)
    prune_system_stats(store, stamp)
    return True


def prune_system_stats(store, now):
    cutoff = now - WEEK_SECS
    for key in ("kills", "jumps", "jump_hours"):
        for t in [t for t in store.get(key, {}) if int(t) < cutoff]:
            del store[key][t]
    store["kill_hours"] = [h for h in store.get("kill_hours", []) if int(h) >= cutoff]


def system_stats(store, now):
    """{system_id: {kills_24h, pods_24h, kills_7d, npc_24h, npc_7d,
    jumps_per_hour}} plus the number of hours of kill data in the last 24h.
    npc_* count NPCs killed (ratting), from snapshots taken since they were
    first stored."""
    out = {}
    day_ago = now - 86400
    hours_24 = sum(1 for h in store.get("kill_hours", []) if int(h) >= day_ago - 3600)
    for hour, bucket in store.get("kills", {}).items():
        recent = int(hour) >= day_ago - 3600
        for sid, v in bucket.items():
            k, p, n = (list(v) + [0])[:3]
            e = out.setdefault(int(sid), {"kills_24h": 0, "pods_24h": 0, "kills_7d": 0})
            e["kills_7d"] += k
            e["npc_7d"] = e.get("npc_7d", 0) + n
            if recent:
                e["kills_24h"] += k
                e["pods_24h"] += p
                e["npc_24h"] = e.get("npc_24h", 0) + n
    total_hours = sum(store.get("jump_hours", {}).values())
    if total_hours:
        sums = {}
        for bucket in store.get("jumps", {}).values():
            for sid, n in bucket.items():
                sums[int(sid)] = sums.get(int(sid), 0) + n
        for sid, n in sums.items():
            out.setdefault(sid, {"kills_24h": 0, "pods_24h": 0, "kills_7d": 0})
            out[sid]["jumps_per_hour"] = n / total_hours
    return out, min(hours_24, 24)


# ── zKillboard mining losses ─────────────────────────────────────────────────
# Mining hulls: barges (463), exhumers (543), expedition frigates (1283),
# industrial command ships (941), plus the Venture (a plain "Frigate" group).
ZKILL_FILTERS = [("groupID", 463), ("groupID", 543), ("groupID", 1283),
                 ("groupID", 941), ("shipTypeID", 32880)]


def zkill_url(filt, region_id):
    k, v = filt
    return (f"https://zkillboard.com/api/losses/{k}/{v}/regionID/{region_id}/"
            f"pastSeconds/{WEEK_SECS}/")


def slim_losses(killmails):
    out = []
    for km in killmails or []:
        if not isinstance(km, dict):
            continue
        z = km.get("zkb") or {}
        out.append({"id": km.get("killmail_id"), "sys": km.get("solar_system_id"),
                    "t": km.get("killmail_time"),
                    "ship": (km.get("victim") or {}).get("ship_type_id"),
                    "isk": z.get("totalValue"), "npc": bool(z.get("npc"))})
    return out


def losses_by_system(region_losses, now, adj):
    """({system: player-caused mining losses in 7d}, {system: same next door},
    {system: NPC losses}). region_losses: {region_id: [slim loss]}."""
    from datetime import datetime
    here, npc, seen = {}, {}, set()
    for losses in region_losses.values():
        for l in losses:
            if l.get("id") in seen:
                continue
            seen.add(l.get("id"))
            try:
                ts = datetime.strptime(l["t"], "%Y-%m-%dT%H:%M:%SZ").timestamp() + 0
            except (TypeError, ValueError, KeyError):
                ts = now
            if now - ts > WEEK_SECS + 3600:
                continue
            target = npc if l.get("npc") else here
            target[l["sys"]] = target.get(l["sys"], 0) + 1
    near = {}
    for sid, n in here.items():
        for nb in adj.get(sid, ()):
            near[nb] = near.get(nb, 0) + n
    return here, near, npc


# ── what it takes to mine it ─────────────────────────────────────────────────
# Fitting rules from the game's own dogma (canFitShipGroup on each module, read
# from ESI in Dec 2026): mining lasers fit anything; strip miners, ice
# harvesters and gas harvesters only fit mining barges and exhumers; the ice
# mining laser only fits expedition frigates (Prospect, Endurance).
MINING_HULLS = {
    32880: "Venture", 33697: "Prospect", 37135: "Endurance",
    17480: "Procurer", 17478: "Retriever", 17476: "Covetor",
    22546: "Skiff", 22548: "Mackinaw", 22544: "Hulk",
    42244: "Porpoise", 28606: "Orca", 28352: "Rorqual",
    89648: "Venture Consortium Issue", 89240: "Pioneer", 89647: "Pioneer Consortium Issue",
    91174: "Perseverance", 89607: "Odysseus",
}
HOW_TO = {
    "ore": {"label": "Ore", "skill": "Mining",
            "modules": "a mining laser (fits any ship: Venture, Prospect, Endurance) or a "
                       "strip miner (mining barges: Procurer, Retriever, Covetor; exhumers: "
                       "Skiff, Mackinaw, Hulk)",
            "short": "mining laser or strip miner"},
    "mercoxit": {"label": "Mercoxit", "skill": "Deep Core Mining",
                 "modules": "a deep core mining laser (any ship) or a modulated deep core "
                            "strip miner (barges, exhumers). Ordinary lasers can't touch it",
                 "short": "deep core miner only"},
    "ice": {"label": "Ice", "skill": "Ice Harvesting",
            "modules": "an ice harvester (mining barges, exhumers) or an ice mining laser "
                       "(expedition frigates only: Prospect, Endurance). A Venture can't mine ice",
            "short": "ice harvester or ice mining laser"},
    "gas": {"label": "Gas", "skill": "Gas Cloud Harvesting",
            "modules": "a gas cloud scoop (any ship: Venture, Prospect) or a gas cloud "
                       "harvester (barges, exhumers)",
            "short": "gas scoop or gas harvester"},
}
WHERE = {
    "belt": "Asteroid belts: always in the system. Warp to them from the Overview or the "
            "system's belt list in People & Places; they refill after downtime.",
    "anomaly": "An ore site (cosmic anomaly) that spawns in systems like this, not one of the "
               "system's permanent asteroid belts: it won't be in the Overview's belt list. "
               "Find a live one in the Agency (Alt+A) > Resource Harvesting > Ore Sites, or "
               "the probe scanner's anomaly list; no probes needed, warp straight to it. "
               "Not listed there = not up right now.",
    "rare": "A rare ore site (cosmic anomaly): this system can spawn it, but it's often not "
            "up. It's never in the system's permanent asteroid belts, so don't look for it "
            "in the Overview's belt list. Check the Agency (Alt+A) > Resource Harvesting > "
            "Ore Sites, or the probe scanner's anomaly list; no probes needed, warp straight "
            "to it. Not listed there = not up right now: mine the belts and check back later.",
    "ice": "An ice field (cosmic anomaly) in this system. It shows in the probe scanner and "
           "the Agency; no probes needed. Respawns 6 hours after it's mined out.",
    "gas": "A gas site (cosmic signature, a named Nebula): this region spawns it, but it can be "
           "in any of the region's systems, and often isn't up in this one. Probe it down with "
           "core scanner probes (the probe scanner's signature list, then warp). No NPCs at "
           "Mykoserocin or low-sec Cytoserocin sites.",
    "mined": "You mined it here (your mining ledger), though the spawn rules don't predict it.",
}


def need_of(name, kind):
    """Which kind of mining module a resource needs: ore, mercoxit, ice or gas."""
    if name == "Mercoxit":
        return "mercoxit"
    return {"ice": "ice", "gas": "gas"}.get(kind, "ore")


def module_mines(info):
    """What a fitted module can mine ({"ore","mercoxit","ice","gas"}), from its
    group and name; empty for anything that isn't a mining module."""
    group = (info or {}).get("group_name") or ""
    name = (info or {}).get("name") or ""
    if group in ("Gas Cloud Scoops", "Gas Cloud Harvesters"):
        return {"gas"}
    if group not in ("Mining Laser", "Strip Miner", "Frequency Mining Laser"):
        return set()
    if "Ice" in name:
        return {"ice"}
    if "Deep Core" in name:
        return {"ore", "mercoxit"}
    return {"ore"}


def high_slot_types(assets):
    """Type ids of everything fitted in a high slot, so the caller can look up
    which of them are mining modules."""
    return {a["type_id"] for a in assets or []
            if str(a.get("location_flag") or "").startswith("HiSlot") and a.get("type_id")}


def fitted_items(assets):
    """Every item with something in a high slot (in practice: every fitted
    ship), whatever its hull: [{item_id, type_id, location_id, location_type,
    location_flag, hi {type_id: count}}]. For the "what EVE reports" check."""
    hi = {}
    for a in assets or []:
        if str(a.get("location_flag") or "").startswith("HiSlot"):
            slot = hi.setdefault(a.get("location_id"), {})
            slot[a["type_id"]] = slot.get(a["type_id"], 0) + (a.get("quantity") or 1)
    out = []
    for a in assets or []:
        if a.get("item_id") in hi:
            out.append({"item_id": a["item_id"], "type_id": a.get("type_id"),
                        "location_id": a.get("location_id"),
                        "location_type": a.get("location_type"),
                        "location_flag": a.get("location_flag"), "hi": hi[a["item_id"]]})
    return out


def orphan_fits(assets):
    """{ship item_id: {type_id: count}} for high-slot modules whose ship isn't in
    the asset list. That's the ship the pilot is flying in space: ESI lists
    what's fitted to it (located at the hull's item id) but not the hull."""
    ids = {a.get("item_id") for a in assets or []}
    out = {}
    for a in assets or []:
        loc = a.get("location_id")
        if str(a.get("location_flag") or "").startswith("HiSlot") and loc not in ids:
            fit = out.setdefault(loc, {})
            fit[a["type_id"]] = fit.get(a["type_id"], 0) + (a.get("quantity") or 1)
    return out


def fleet_from_assets(assets, cid, mining_modules=(), active=None):
    """Your mining ships in one character's assets: [{cid, item_id, type_id,
    loc_id, loc_kind, modules {type_id: count}}]. A ship counts if its hull is a
    known mining hull, or if it has a mining module (type ids in
    `mining_modules`) in a high slot, so a hull we don't list is still found.
    loc_kind is station, structure, space (being flown / undocked) or other.
    Modules are what's fitted in high slots.

    active: the ship the character is flying ({item_id, type_id, name, loc_id,
    loc_kind}, from ESI's ship and location endpoints). In space it isn't in
    the assets, only its fitted modules are, so it's put back together from
    those (and gets "name" and "active": True)."""
    by_id = {a.get("item_id"): a for a in assets or [] if a.get("item_id") is not None}
    mining_modules = set(mining_modules or ())
    fitted_mining = {a.get("location_id") for a in assets or []
                     if a.get("type_id") in mining_modules
                     and str(a.get("location_flag") or "").startswith("HiSlot")}
    ships = []
    for a in assets or []:
        if a.get("type_id") not in MINING_HULLS and a.get("item_id") not in fitted_mining:
            continue
        loc, hops = a, 0
        while loc.get("location_type") == "item" and loc.get("location_id") in by_id and hops < 12:
            loc, hops = by_id[loc["location_id"]], hops + 1
        lt = loc.get("location_type")
        kind = {"station": "station", "solar_system": "space"}.get(
            lt, "structure" if lt == "item" else "other")
        mods = {}
        for m in assets:
            if m.get("location_id") == a.get("item_id") and \
                    str(m.get("location_flag") or "").startswith("HiSlot"):
                mods[m["type_id"]] = mods.get(m["type_id"], 0) + (m.get("quantity") or 1)
        ships.append({"cid": cid, "item_id": a.get("item_id"), "type_id": a["type_id"],
                      "assembled": bool(a.get("is_singleton")),
                      "loc_id": loc.get("location_id"), "loc_kind": kind, "modules": mods})
    if active and active.get("item_id") not in by_id and active.get("type_id"):
        mods = orphan_fits(assets).get(active["item_id"], {})
        if active["type_id"] in MINING_HULLS or set(mods) & mining_modules:
            ships.append({"cid": cid, "item_id": active["item_id"], "type_id": active["type_id"],
                          "assembled": True, "loc_id": active.get("loc_id"),
                          "loc_kind": active.get("loc_kind") or "other", "modules": mods,
                          "name": active.get("name"), "active": True})
    return ships


# ── how much a fit mines ─────────────────────────────────────────────────────
# Dogma attribute ids (ESI /dogma/attributes, Dec 2026). Modules: miningAmount
# (m³ per cycle) and duration (ms). Hulls: role bonuses, which every pilot gets
# regardless of skills. Per-level skill bonuses are left out, so yields are a
# like-for-like comparison of fits, not what a given pilot will see.
DOGMA_ATTRS = {77: "miningAmount", 73: "duration", 207: "miningAmountMultiplier",
               3177: "shipRoleBonusOreMiningYield", 3239: "shipRoleBonusGasHarvestingYield",
               3178: "shipRoleBonusIceHarvestingDuration",
               3225: "shipRoleBonusGasHarvesterDuration"}


def ship_yield(modules, mod_info, hull, need):
    """m³/hour a fit mines of a resource needing `need` (ore, mercoxit, ice,
    gas), from its fitted modules and the hull's role bonuses; None when no
    fitted module can mine it. modules: {type_id: count}; mod_info: {type_id:
    {name, group_name, miningAmount, duration}}; hull: {attr name: value}."""
    hull = hull or {}
    total, any_mod = 0.0, False
    for tid, n in (modules or {}).items():
        info = mod_info.get(tid) or {}
        if need not in module_mines(info):
            continue
        amt, dur = info.get("miningAmount"), info.get("duration")
        if not amt or not dur:
            continue
        any_mod = True
        if need in ("ore", "mercoxit"):
            amt *= (hull.get("miningAmountMultiplier") or 1.0) * \
                (1 + (hull.get("shipRoleBonusOreMiningYield") or 0) / 100)
        elif need == "gas":
            amt *= 1 + (hull.get("shipRoleBonusGasHarvestingYield") or 0) / 100
            dur *= 1 + (hull.get("shipRoleBonusGasHarvesterDuration") or 0) / 100
        elif need == "ice":
            dur *= 1 + (hull.get("shipRoleBonusIceHarvestingDuration") or 0) / 100
        total += n * amt * 3600.0 / (dur / 1000.0)
    return total if any_mod else None


def system_of_place(place, names_to_id):
    """Solar system id from a station or structure name: both start with the
    system's name ("Jita IV - Moon 4 - …", "Perimeter - Tranquility Trading
    Tower"). Longest matching prefix wins; None if nothing matches."""
    if not place:
        return None
    best = None
    for i, ch in enumerate(place):
        if ch == " ":
            sid = names_to_id.get(place[:i])
            if sid:
                best = sid
    return best or names_to_id.get(place)


# ── ore grades ───────────────────────────────────────────────────────────────
def grade_of(family, name):
    """"base", "II", "III", "IV", "0"… for a grade of `family`, or None if the
    type isn't one (compressed ore, other ores sharing the group)."""
    if name == family:
        return "base"
    if name.startswith(family + " ") and name.endswith("-Grade"):
        g = name[len(family) + 1:-len("-Grade")]
        if g and " " not in g:
            return g
    return None


_GRADE_ORDER = {"0": 0, "base": 1, "II": 2, "III": 3, "IV": 4}


def moon_only_grade(family, grade):
    """True for a grade you won't find in a belt or ore site: ore IV-Grade
    (the +15% variants, ex-"Stable Veldspar" etc.) only comes out of refinery
    moon-drill fields, per its own item description. Ice IV-Grade (ex-"Pristine")
    sits in ordinary ice fields, so it's not one. The page still shows these
    grades' prices, flagged, but never recommends one as the rock to mine."""
    return grade == "IV" and resource_kind(family) == "ore"


def grade_sort_key(grade):
    return _GRADE_ORDER.get(grade, 9)


def family_presence(rows):
    """{resource name: {systems, nearest, nearest_name, safest, places}} over a
    finder result: how many systems in range should hold it, the fewest jumps
    to one and which system that is (the safer one on a tie), the least
    dangerous of them, and every one of them nearest first (`places`, for the
    tooltip)."""
    out = {}
    for r in rows:
        for res in r.get("resources") or []:
            e = out.setdefault(res["name"], {"systems": 0, "nearest": None, "nearest_name": None,
                                             "safest": None, "sources": [], "places": []})
            e["systems"] += 1
            if res["source"] not in e["sources"]:
                e["sources"].append(res["source"])
            e["places"].append({"name": r["name"], "jumps": r["jumps"],
                                "score": r["danger"]["score"], "level": r["danger"]["level"],
                                "label": r["danger"]["label"]})
            s = e["safest"]
            if s is None or (r["danger"]["score"], r["jumps"]) < (s["score"], s["jumps"]):
                e["safest"] = {"name": r["name"], "jumps": r["jumps"],
                               "score": r["danger"]["score"], "level": r["danger"]["level"],
                               "label": r["danger"]["label"]}
    for e in out.values():
        e["places"].sort(key=lambda p: (p["jumps"], p["score"], p["name"]))
        e["nearest"] = e["places"][0]["jumps"]
        e["nearest_name"] = e["places"][0]["name"]
        e["nearest_place"] = e["places"][0]
    return out


def attach_best_ships(rows, fleet, adj, max_hops=40):
    """Tag every resource in every row with your best ship for it: the highest
    m³/hour fit that can mine it, nearer ships winning ties. A ship whose fit
    can mine it but whose m³/hour isn't known (stats unavailable) still counts,
    ranked after the measured ones. Adds resource["ship"] = {"i": fleet index,
    "yield" (or None), "jumps" (ship → system, or None if unknown)} and
    resource["ships"] = how many of yours can mine it."""
    dists = [bfs(adj, s["system_id"], max_hops) if s.get("system_id") else {} for s in fleet]
    for r in rows:
        for res in r.get("resources") or []:
            need = res.get("need")
            best = None
            n = 0
            for i, s in enumerate(fleet):
                y = (s.get("yield") or {}).get(need)
                if not y and need not in (s.get("can") or ()):
                    continue
                n += 1
                j = dists[i].get(r["system_id"])
                key = (y or 0, -(j if j is not None else 999))
                if best is None or key > best[0]:
                    best = (key, {"i": i, "yield": y, "jumps": j})
            res["ship"] = best[1] if best else None
            res["ships"] = n


# ── map data (Fuzzwork SDE dump) ─────────────────────────────────────────────
MAP_NAME = "mining_map.json"
MAP_TTL = 30 * 24 * 3600


def build_map(stream_rows):
    """{"systems": {id: {n, r, c, s, f}}, "regions": {id: name}, "adj": {id: [ids]}}
    from the SDE CSVs. stream_rows(basename) yields a header then data rows."""
    def table(name):
        it = stream_rows(name)
        header = next(it, None)
        if header is None:
            raise ValueError(f"SDE table {name} is empty")
        idx = {h: i for i, h in enumerate(header)}
        for row in it:
            yield {h: row[i] if i < len(row) else "" for h, i in idx.items()}

    systems = {}
    for r in table("mapSolarSystems"):
        sid = int(r["solarSystemID"])
        if sid >= 31000000:          # wormholes, abyssal: not known space
            continue
        systems[sid] = {"n": r["solarSystemName"], "r": int(r["regionID"]),
                        "s": float(r["security"]),
                        "f": int(r["factionID"]) if r.get("factionID") else None}
    regions = {int(r["regionID"]): r["regionName"] for r in table("mapRegions")}
    adj = {}
    for r in table("mapSolarSystemJumps"):
        a, b = int(r["fromSolarSystemID"]), int(r["toSolarSystemID"])
        if a in systems and b in systems:
            adj.setdefault(a, []).append(b)
    return {"systems": systems, "regions": regions, "adj": adj, "built_at": time.time()}


def load_map(cache_dir, stream_rows, now=None):
    """The cached map, rebuilt from the SDE when missing or a month old."""
    path = Path(cache_dir) / MAP_NAME
    now = time.time() if now is None else now
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
        if now - blob.get("built_at", 0) < MAP_TTL:
            return _thaw_map(blob)
    except (OSError, ValueError):
        pass
    m = build_map(stream_rows)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(m))
    tmp.replace(path)
    return _thaw_map(json.loads(json.dumps(m)))


def _thaw_map(blob):
    return {"systems": {int(k): v for k, v in blob["systems"].items()},
            "regions": {int(k): v for k, v in blob["regions"].items()},
            "adj": {int(k): v for k, v in blob["adj"].items()},
            "built_at": blob.get("built_at")}


# ── the finder ───────────────────────────────────────────────────────────────
def find_sites(world, origin, max_jumps, spaces, resource=None, evidence=None,
               fw_systems=frozenset(), losses=None, stats=None, hours_sampled=0,
               isk_m3=None, pace=None):
    """Rank systems within max_jumps of origin for mining.

    world: the map. spaces: subset of {"high","low","null"}. resource: a name
    from RESOURCE_IDS (or a ledger name), or None for "anything". evidence:
    ledger_evidence(). losses: (here, near, npc) from losses_by_system. stats:
    system_stats(). isk_m3: {resource name: ISK per m³}. pace: {kind: m³/h}.
    Returns rows sorted by estimated ISK/hour, then safety, then distance."""
    systems, regions, adj = world["systems"], world["regions"], world["adj"]
    evidence = evidence or {}
    here, near, npc = losses or ({}, {}, {})
    stats = stats or {}
    isk_m3 = isk_m3 or {}
    pace = pace or {}
    max_jumps = max(0, min(MAX_JUMPS, int(max_jumps)))
    dist = bfs(adj, origin, max_jumps)
    hs_dist = bfs(adj, origin, max_jumps,
                  allow=lambda s: space_of(systems[s]["s"]) == "high")
    rq = region_quarters(systems)
    rows = []
    for sid, jumps in dist.items():
        sys = systems.get(sid)
        if not sys:
            continue
        space = space_of(sys["s"])
        if space not in spaces:
            continue
        ds = display_sec(sys["s"])
        borders_low = ds == 0.5 and any(
            space_of(systems[n]["s"]) != "high" for n in adj.get(sid, ()) if n in systems)
        region = regions.get(sys["r"], "")
        res = expected_resources(sys, quarter_of(sys, rq), region, borders_low, sid in fw_systems)
        mined = evidence.get(sid, {})
        for name, e in mined.items():
            hit = next((r for r in res if r["name"] == name), None)
            if hit:
                hit["mined"] = e
            else:
                res.append({"name": name, "kind": e.get("kind", "ore"), "source": "mined",
                            "mined": e})
        if resource:
            res_hit = [r for r in res if r["name"] == resource]
            if not res_hit:
                continue
        for r in res:
            r["need"] = need_of(r["name"], r["kind"])
            v = isk_m3.get(r["name"])
            p = pace.get(r["kind"])
            r["isk_m3"] = v
            r["isk_h"] = (v * p) if (v is not None and p) else None
        pool = [r for r in res if r["name"] == resource] if resource else \
            [r for r in res if r["source"] in ("belt", "ice", "mined")] or res
        best = max(pool, key=lambda r: (r["isk_h"] or 0, r["isk_m3"] or 0), default=None)
        st = stats.get(sid, {})
        d = danger(sys["s"], borders_low, here.get(sid, 0), near.get(sid, 0),
                   st.get("kills_24h"), st.get("pods_24h"), st.get("jumps_per_hour"),
                   hours_sampled)
        rows.append({
            "system_id": sid, "name": sys["n"], "region": region, "sec": ds,
            "true_sec": sys["s"], "space": space, "jumps": jumps,
            "hs_jumps": hs_dist.get(sid) if space == "high" else None,
            "resources": res, "best": best["name"] if best else None,
            "best_source": best["source"] if best else None,
            "isk_m3": best["isk_m3"] if best else None,
            "isk_h": best["isk_h"] if best else None,
            "danger": d, "miner_losses": here.get(sid, 0), "npc_losses": npc.get(sid, 0),
            "kills_24h": st.get("kills_24h"), "kills_7d": st.get("kills_7d"),
            "jumps_per_hour": st.get("jumps_per_hour"),
            "fw": sid in fw_systems, "border": borders_low,
            "gates": len(adj.get(sid, ())),
        })
    rows.sort(key=lambda r: (-(r["isk_h"] or 0), -(r["isk_m3"] or 0),
                             r["danger"]["score"], r["jumps"]))
    return rows, dist
