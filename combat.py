"""Combat (ratting) finder: which pirates are where near a base, which of your
fitted ships suits each, and what ratting has paid you.

Sources (read Dec 2026):
- Rats per region: Dotlan's region list (evemaps.dotlan.net/region, "Rats"
  column), which EVE University's "Combat site" page points to. One faction
  per k-space region; Rogue Drone sites can also turn up anywhere.
- Damage dealt and weaknesses: EVE University "NPC damage types".
- Combat anomaly tiers by security band: EVE University "Combat site" (lowest
  tier in high-sec, middle in low-sec, highest in null). Which named sites a
  given system spawns isn't published, so the names are examples of the tier.
- Hull and module resistances, drone damage: the game's own dogma via ESI.
- Bounty per anomaly: each site's EVE University page (read Dec 2026); where
  the Guristas page gives none, the median of the factions' pages that do.
  Sites have the same layout across factions, so one figure stands for all.
The minutes a site takes (warp-in to last wave, plus the warp to the next)
and the hull class it needs are our estimates; your wallet's measured ISK/hour
replaces the estimate wherever you've ratted.
"""
import math
import re

from mining_sites import display_sec, space_of

DAMAGE_TYPES = ("em", "therm", "kin", "exp")
DAMAGE_NAME = {"em": "EM", "therm": "Thermal", "kin": "Kinetic", "exp": "Explosive"}
DAMAGE_NAME_ATTR = {"em": "Em", "therm": "Thermal", "kin": "Kinetic", "exp": "Explosive"}

# deals: share of the damage they deal; weak: what to shoot them with, best first.
FACTIONS = {
    "angel": {"name": "Angel Cartel", "short": "Angels",
              "deals": {"exp": 62, "kin": 22}, "weak": ["exp", "kin"],
              "ewar": "target painters"},
    "blood": {"name": "Blood Raiders", "short": "Blood Raiders",
              "deals": {"em": 50, "therm": 48}, "weak": ["em", "therm"],
              "ewar": "energy neutralizers, tracking disruptors"},
    "guristas": {"name": "Guristas Pirates", "short": "Guristas",
                 "deals": {"kin": 79, "therm": 18}, "weak": ["kin", "therm"],
                 "ewar": "ECM (jamming)"},
    "sansha": {"name": "Sansha's Nation", "short": "Sansha",
               "deals": {"em": 53, "therm": 47}, "weak": ["em", "therm"],
               "ewar": "tracking disruptors"},
    "serpentis": {"name": "Serpentis", "short": "Serpentis",
                  "deals": {"therm": 55, "kin": 45}, "weak": ["kin", "therm"],
                  "ewar": "sensor dampeners"},
    # The wiki: their damage "varies wildly"; low-level sites lean EM/thermal.
    "drones": {"name": "Rogue Drones", "short": "Rogue Drones",
               "deals": {"em": 25, "therm": 25, "kin": 25, "exp": 25}, "weak": ["em", "therm"],
               "ewar": "none listed", "varies": True},
}

_RATS = {
    "angel": "Heimatar, Metropolis, Molden Heath, Cache, Curse, Detorid, Feythabolis, "
             "Great Wildlands, Immensea, Impass, Insmother, Omist, Scalding Pass, Tenerifis, "
             "Wicked Creek",
    "blood": "Aridia, The Bleak Lands, Genesis, Kador, Khanid, Kor-Azor, Delve, Period Basis, "
             "Querious",
    "guristas": "Black Rise, The Citadel, The Forge, Lonetrek, Branch, Deklein, Geminate, "
                "Pure Blind, Tenal, Tribute, Vale of the Silent, Venal",
    "sansha": "Derelik, Devoid, Domain, Tash-Murkon, Catch, Esoteria, Paragon Soul, Providence, "
              "Stain",
    "serpentis": "Essence, Everyshore, Placid, Sinq Laison, Solitude, Verge Vendor, Cloud Ring, "
                 "Fade, Fountain, Outer Ring, Syndicate",
    "drones": "Cobalt Edge, Etherium Reach, The Kalevala Expanse, Malpais, Oasa, "
              "Outer Passage, Perrigen Falls, The Spire",
}
RATS_BY_REGION = {r: f for f, regions in _RATS.items() for r in regions.split(", ")}

# Combat anomaly tier by security band. Names are examples of the tier.
SITE_TIERS = {
    "high": {"tier": 1, "label": "Lowest-tier anomalies",
             "examples": ["Hideaway", "Hidden Hideaway", "Burrow", "Refuge"]},
    "low": {"tier": 2, "label": "Mid-tier anomalies",
            "examples": ["Forsaken Hideaway", "Den", "Yard", "Rally Point"]},
    "null": {"tier": 3, "label": "Top-tier anomalies",
             "examples": ["Port", "Hub", "Haven", "Sanctum"]},
}
DRONE_SITE = {"Hideaway": "Drone Cluster", "Hidden Hideaway": "Drone Cluster",
              "Burrow": "Drone Collection", "Refuge": "Drone Assembly",
              "Forsaken Hideaway": "Drone Cluster", "Den": "Drone Gathering",
              "Yard": "Drone Surveillance", "Rally Point": "Drone Menagerie",
              "Port": "Drone Herd", "Hub": "Drone Squad", "Haven": "Drone Patrol",
              "Sanctum": "Drone Horde"}


# bounty: ISK for the full site (EVE Uni); mins: our clear-time estimate;
# needs: the lightest hull class that runs it (see SHIP_CLASS).
SITES = {
    "Hideaway": {"bounty": 35_000, "mins": 5, "needs": 1},
    "Burrow": {"bounty": 70_000, "mins": 6, "needs": 1},
    "Refuge": {"bounty": 150_000, "mins": 8, "needs": 2},
    "Hidden Hideaway": {"bounty": 500_000, "mins": 10, "needs": 3},
    "Forsaken Hideaway": {"bounty": 400_000, "mins": 10, "needs": 3},
    "Den": {"bounty": 400_000, "mins": 12, "needs": 3},
    "Yard": {"bounty": 1_500_000, "mins": 15, "needs": 4},
    "Rally Point": {"bounty": 3_000_000, "mins": 18, "needs": 4},
    "Port": {"bounty": 6_000_000, "mins": 15, "needs": 4},
    "Hub": {"bounty": 13_000_000, "mins": 20, "needs": 5},
    "Haven": {"bounty": 30_000_000, "mins": 22, "needs": 5},
    "Sanctum": {"bounty": 35_000_000, "mins": 30, "needs": 5},
}
CLASS_NAME = {1: "a frigate", 2: "a destroyer", 3: "a cruiser", 4: "a battlecruiser",
              5: "a T2, T3 or faction cruiser, or a battleship"}
SHIP_CLASS = {
    1: {"Frigate", "Assault Frigate", "Interceptor", "Covert Ops", "Stealth Bomber",
        "Electronic Attack Ship", "Logistics Frigate", "Expedition Frigate", "Corvette"},
    2: {"Destroyer", "Tactical Destroyer", "Command Destroyer", "Interdictor"},
    3: {"Cruiser", "Combat Recon Ship", "Force Recon Ship", "Logistics"},
    4: {"Combat Battlecruiser", "Attack Battlecruiser"},
    5: {"Heavy Assault Cruiser", "Strategic Cruiser", "Heavy Interdiction Cruiser",
        "Flag Cruiser", "Command Ship", "Battleship", "Marauder", "Black Ops"},
}
FACTION_META = 4      # dogma metaGroupID of navy and pirate hulls (Tech II is 2)


def ship_class(hull_group, meta_group=None):
    """1..5: frigate, destroyer, cruiser, battlecruiser, and the class that runs
    top-tier sites (T2/T3/faction cruisers and battleships). Faction cruisers
    and battlecruisers (a Vexor Navy Issue, a Gila) count as the top class."""
    for rank, groups in SHIP_CLASS.items():
        if hull_group in groups:
            if rank in (3, 4) and meta_group is not None and int(meta_group) == FACTION_META:
                return 5
            return rank
    return 3


def site_list(faction, space):
    """The anomalies a faction has in a security band, with bounty, minutes,
    class needed and ISK/hour, best paying first."""
    t = SITE_TIERS.get(space)
    if not t:
        return []
    out = []
    for base, name in zip(t["examples"], site_names(faction, space, unique=False)):
        s = SITES[base]
        out.append({"name": name, "base": base, "bounty": s["bounty"], "mins": s["mins"],
                    "needs": s["needs"], "isk_h": s["bounty"] * 60 / s["mins"]})
    out.sort(key=lambda x: -x["isk_h"])
    return out


def best_site(sites, cls):
    """The best-paying site a ship of class `cls` can run, or None."""
    return next((s for s in sites if s["needs"] <= cls), None)


DAMAGE_FACTOR = {"good": 1.0, "ok": 0.85, "weak": 0.7}


def site_names(faction, space, unique=True):
    """Example anomaly names for a faction in a security band."""
    t = SITE_TIERS.get(space)
    if not t:
        return []
    if faction == "drones":
        names = [DRONE_SITE[e] for e in t["examples"]]
        return list(dict.fromkeys(names)) if unique else names
    prefix = {"angel": "Angel", "blood": "Blood", "guristas": "Guristas",
              "sansha": "Sansha", "serpentis": "Serpentis"}.get(faction, "")
    return [f"{prefix} {e}" for e in t["examples"]]


# ── weapons ──────────────────────────────────────────────────────────────────
# Damage types a weapon system can deal, by the module's inventory group.
# Missiles and projectiles pick their type with the ammo; hybrid charges are
# all kinetic/thermal, laser crystals all EM/thermal.
def weapon_types(group):
    g = group or ""
    if g.startswith("Missile Launcher"):
        return {"em", "therm", "kin", "exp"}
    if g == "Projectile Weapon":
        return {"em", "therm", "kin", "exp"}
    if g == "Hybrid Weapon":
        return {"kin", "therm"}
    if g == "Energy Weapon":
        return {"em", "therm"}
    if g == "Precursor Weapon":
        return {"therm", "exp"}
    return set()


MISSILE_AMMO = {"em": "Mjolnir", "therm": "Inferno", "kin": "Scourge", "exp": "Nova"}
PROJECTILE_AMMO = {"em": "EMP", "therm": "Phased Plasma", "kin": "Titanium Sabot",
                   "exp": "Fusion"}


def ammo_advice(group, dmg):
    """What to load to deal `dmg` with a weapon of this group, or None."""
    g = group or ""
    if g.startswith("Missile Launcher"):
        return f"{MISSILE_AMMO[dmg]} missiles"
    if g == "Projectile Weapon":
        return f"{PROJECTILE_AMMO[dmg]} ammo"
    if g == "Hybrid Weapon":
        return "any hybrid charge (all kinetic/thermal; Antimatter or Void hit hardest)"
    if g == "Energy Weapon":
        return "any crystal (all EM/thermal; Multifrequency or Conflagration hit hardest)"
    return None


def drone_type(attrs):
    """The damage type a combat drone deals (its largest), from dogma."""
    names = {"em": "emDamage", "therm": "thermalDamage", "kin": "kineticDamage",
             "exp": "explosiveDamage"}
    dmg = {k: (attrs or {}).get(n) or 0 for k, n in names.items()}
    best = max(dmg, key=dmg.get)
    return best if dmg[best] > 0 else None


# ── tank ─────────────────────────────────────────────────────────────────────
# Dogma attribute ids → names (ESI /dogma/attributes, Dec 2026). Resonance is
# 1 - resistance.
DOGMA_ATTRS = {
    9: "hp", 263: "shieldCapacity", 265: "armorHP",
    113: "emDamageResonance", 110: "thermalDamageResonance",
    109: "kineticDamageResonance", 111: "explosiveDamageResonance",
    267: "armorEmDamageResonance", 270: "armorThermalDamageResonance",
    269: "armorKineticDamageResonance", 268: "armorExplosiveDamageResonance",
    271: "shieldEmDamageResonance", 274: "shieldThermalDamageResonance",
    273: "shieldKineticDamageResonance", 272: "shieldExplosiveDamageResonance",
    974: "hullEmDamageResonance", 977: "hullThermalDamageResonance",
    976: "hullKineticDamageResonance", 975: "hullExplosiveDamageResonance",
    984: "emDamageResistanceBonus", 987: "thermalDamageResistanceBonus",
    986: "kineticDamageResistanceBonus", 985: "explosiveDamageResistanceBonus",
    114: "emDamage", 118: "thermalDamage", 117: "kineticDamage", 116: "explosiveDamage",
    1692: "metaGroupID",
}
HULL_RES = {
    "shield": {"em": "shieldEmDamageResonance", "therm": "shieldThermalDamageResonance",
               "kin": "shieldKineticDamageResonance", "exp": "shieldExplosiveDamageResonance"},
    "armor": {"em": "armorEmDamageResonance", "therm": "armorThermalDamageResonance",
              "kin": "armorKineticDamageResonance", "exp": "armorExplosiveDamageResonance"},
    "hull": {"em": "emDamageResonance", "therm": "thermalDamageResonance",
             "kin": "kineticDamageResonance", "exp": "explosiveDamageResonance"},
}
BONUS = {"em": "emDamageResistanceBonus", "therm": "thermalDamageResistanceBonus",
         "kin": "kineticDamageResistanceBonus", "exp": "explosiveDamageResistanceBonus"}
LAYER_HP = {"shield": "shieldCapacity", "armor": "armorHP", "hull": "hp"}
# Groups whose resistance bonus applies to shield or to armor.
SHIELD_RES_GROUPS = {"Shield Hardener", "Shield Resistance Amplifier", "Rig Shield"}
ARMOR_RES_GROUPS = {"Armor Hardener", "Energized Armor Membrane", "Armor Coating", "Rig Armor",
                    "Armor Resistance Shift Hardener"}
SHIELD_TANK_GROUPS = {"Shield Booster", "Shield Extender", "Shield Hardener",
                      "Shield Resistance Amplifier", "Ancillary Shield Booster"}
ARMOR_TANK_GROUPS = {"Armor Repair Unit", "Armor Plate", "Armor Reinforcer", "Armor Hardener",
                     "Energized Armor Membrane", "Armor Coating", "Ancillary Armor Repairer",
                     "Armor Resistance Shift Hardener"}


def _stack(resonance, bonuses):
    """Apply percentage resistance bonuses (negative numbers) with EVE's
    stacking penalty: the n-th strongest counts exp(-(n/2.67)^2)."""
    for i, b in enumerate(sorted(bonuses, key=lambda x: x)):
        resonance *= 1 + (b / 100.0) * math.exp(-((i / 2.67) ** 2))
    return resonance


def tank_profile(hull, modules):
    """{layer: {hp, res {type: resonance}}} for shield, armor and hull. hull:
    the hull's dogma attrs; modules: [(group_name, attrs, count)] for what's
    fitted in mid, low and rig slots. Active hardeners count as on; skills
    aren't counted. Damage controls aren't stacking-penalized."""
    hull = hull or {}
    out = {}
    for layer, names in HULL_RES.items():
        res = {}
        for t, attr in names.items():
            r = hull.get(attr)
            r = 1.0 if r is None else float(r)
            bonuses, direct = [], 1.0
            for group, attrs, n in modules:
                attrs = attrs or {}
                if group == "Damage Control":
                    key = {"shield": f"shield{DAMAGE_NAME_ATTR[t]}DamageResonance",
                           "armor": f"armor{DAMAGE_NAME_ATTR[t]}DamageResonance",
                           "hull": f"hull{DAMAGE_NAME_ATTR[t]}DamageResonance"}[layer]
                    if attrs.get(key):
                        direct *= float(attrs[key]) ** n
                    continue
                if layer == "armor" and group == "Armor Resistance Shift Hardener":
                    v = attrs.get(HULL_RES["armor"][t])
                    if v:
                        bonuses += [(float(v) - 1) * 100] * n
                    continue
                if (layer == "shield" and group in SHIELD_RES_GROUPS) or \
                        (layer == "armor" and group in ARMOR_RES_GROUPS):
                    b = attrs.get(BONUS[t])
                    if b:
                        bonuses += [float(b)] * n
            res[t] = _stack(r, bonuses) * direct
        out[layer] = {"hp": float(hull.get(LAYER_HP[layer]) or 0), "res": res}
    return out



def tank_kind(groups):
    """"shield", "armor" or None from the fitted modules' groups."""
    s = sum(1 for g in groups if g in SHIELD_TANK_GROUPS)
    a = sum(1 for g in groups if g in ARMOR_TANK_GROUPS)
    if not s and not a:
        return None
    return "shield" if s >= a else "armor"


def resist_vs(profile, layer, deals):
    """Average resistance (0..1) of a layer against a damage mix {type: share}."""
    total = sum(deals.values()) or 1
    res = profile[layer]["res"]
    return 1 - sum(res[t] * share for t, share in deals.items()) / total


def ehp_vs(profile, deals):
    """Effective hit points against a damage mix, all three layers."""
    total = sum(deals.values()) or 1
    out = 0.0
    for layer in ("shield", "armor", "hull"):
        p = profile[layer]
        mult = sum(p["res"][t] * share for t, share in deals.items()) / total
        if p["hp"] and mult:
            out += p["hp"] / mult
    return out


def grade(score):
    return "good" if score >= 2 else "ok" if score >= 1 else "weak"


def score_ship(ship, faction):
    """How a fitted ship suits a pirate faction. ship: {weapons [{group,
    count}], drones [{name, type, count}], profile, tank}. Returns {damage
    {grade, type, advice}, tank {grade, layer, resist, ehp}, score}."""
    f = FACTIONS[faction]
    weak = f["weak"]
    dmg_types = set()
    advice = []
    for w in ship.get("weapons") or []:
        types = weapon_types(w["group"])
        dmg_types |= types
        best = next((t for t in weak if t in types), None)
        if best:
            a = ammo_advice(w["group"], best)
            if a:
                advice.append(f"{w['name']}: {a}")
    drones = ship.get("drones") or []
    drone_best = next((t for t in weak if any(d.get("type") == t for d in drones)), None)
    if drone_best:
        names = sorted({d["name"] for d in drones if d.get("type") == drone_best})
        advice.append(f"launch {', '.join(names)} ({DAMAGE_NAME[drone_best]})")
    dmg_types |= {d["type"] for d in drones if d.get("type")}
    if weak[0] in dmg_types:
        d_score, d_type = 2, weak[0]
    elif weak[1] in dmg_types:
        d_score, d_type = 1, weak[1]
    else:
        d_score, d_type = 0, None
    if not dmg_types:
        d_note = "no weapons or combat drones fitted"
    elif d_type:
        d_note = f"can deal {DAMAGE_NAME[d_type]}" + ("" if d_score == 2 else
                                                       f" (their {DAMAGE_NAME[weak[0]]} weakness is better)")
    else:
        d_note = f"can't deal {DAMAGE_NAME[weak[0]]} or {DAMAGE_NAME[weak[1]]}, which they're weak to"
    prof = ship.get("profile")
    layer = ship.get("tank") or "shield"
    if prof:
        resist = resist_vs(prof, layer, f["deals"])
        ehp = ehp_vs(prof, f["deals"])
        t_score = 2 if resist >= 0.6 else 1 if resist >= 0.4 else 0
    else:
        resist, ehp, t_score = None, None, 0
    cls = ship_class(ship.get("hull_group"), ship.get("meta_group"))
    if t_score == 0 and cls > 1:
        cls -= 1          # a weak tank steps down a site class
    return {"class": cls, "factor": DAMAGE_FACTOR[grade(d_score)],
            "damage": {"grade": grade(d_score), "type": d_type, "note": d_note,
                       "advice": advice},
            "tank": {"grade": grade(t_score), "layer": layer, "resist": resist,
                     "ehp": ehp, "fitted": bool(ship.get("tank"))},
            "score": d_score * 2 + t_score + (min(ehp or 0, 60000) / 60000)}


def is_combat_ship(ship):
    return bool(ship.get("weapons") or any(d.get("type") for d in ship.get("drones") or []))


# ── where ────────────────────────────────────────────────────────────────────
def find_rat_systems(world, dist, spaces, losses=None, stats=None, hours_sampled=0,
                     danger_fn=None, faction=None):
    """Systems in range with their pirate faction, site tier, ratting activity
    (NPC kills) and danger. dist: {system_id: jumps}. Systems in regions with
    no rats (e.g. CONCORD's) are left out."""
    systems, regions, adj = world["systems"], world["regions"], world["adj"]
    here, near, npc = losses or ({}, {}, {})
    stats = stats or {}
    rows = []
    for sid, jumps in dist.items():
        sys = systems.get(sid)
        if not sys:
            continue
        space = space_of(sys["s"])
        if space not in spaces:
            continue
        region = regions.get(sys["r"], "")
        fac = RATS_BY_REGION.get(region)
        if not fac or (faction and fac != faction):
            continue
        ds = display_sec(sys["s"])
        borders_low = ds == 0.5 and any(
            space_of(systems[n]["s"]) != "high" for n in adj.get(sid, ()) if n in systems)
        st = stats.get(sid, {})
        d = danger_fn(sys["s"], borders_low, here.get(sid, 0), near.get(sid, 0),
                      st.get("kills_24h"), st.get("pods_24h"), st.get("jumps_per_hour"),
                      hours_sampled) if danger_fn else None
        rows.append({"system_id": sid, "name": sys["n"], "region": region, "faction": fac,
                     "sec": ds, "true_sec": sys["s"], "space": space, "jumps": jumps,
                     "tier": SITE_TIERS[space]["tier"], "sites": site_list(fac, space),
                     "npc_24h": st.get("npc_24h"), "npc_7d": st.get("npc_7d"),
                     "kills_24h": st.get("kills_24h"), "jumps_per_hour": st.get("jumps_per_hour"),
                     "danger": d})
    return rows


# ── refit ────────────────────────────────────────────────────────────────────
# Swap single-damage resist modules and combat drones for the ones that suit a
# faction. Candidates are made from the fitted item's own name (the damage
# word swapped), so they follow whatever EVE calls the module today; the
# server keeps only the names ESI resolves.
_DMG_WORD = {"em": "EM", "therm": "Thermal", "kin": "Kinetic", "exp": "Explosive"}
_WORD_RE = re.compile(r"\b(EM|Thermal|Kinetic|Explosive)\b")


def single_resist(group, attrs):
    """The one damage type a resist module boosts, or None (multispectrum,
    reactive, damage controls, non-resist modules)."""
    if group not in SHIELD_RES_GROUPS and group not in ARMOR_RES_GROUPS:
        return None
    attrs = attrs or {}
    on = [t for t in DAMAGE_TYPES if (attrs.get(BONUS[t]) or 0) < 0]
    return on[0] if len(on) == 1 else None


def resist_variants(name):
    """{damage type: name} made by swapping the damage word in a module name."""
    m = list(_WORD_RE.finditer(name or ""))
    if len(m) != 1:
        return {}
    a, b = m[0].span()
    return {t: name[:a] + w + name[b:] for t, w in _DMG_WORD.items()}


DRONE_NAMES = {
    "light": {"em": "Acolyte", "therm": "Hobgoblin", "kin": "Hornet", "exp": "Warrior"},
    "medium": {"em": "Infiltrator", "therm": "Hammerhead", "kin": "Vespa", "exp": "Valkyrie"},
    "heavy": {"em": "Praetor", "therm": "Ogre", "kin": "Wasp", "exp": "Berserker"},
    "sentry": {"em": "Curator", "therm": "Garde", "kin": "Warden", "exp": "Bouncer"},
}


def drone_variants(name):
    """{damage type: name} for the same size and tech of combat drone."""
    for names in DRONE_NAMES.values():
        for base in names.values():
            m = re.search(rf"\b{base}\b", name or "")
            if m:
                a, b = m.span()
                return {t: name[:a] + x + name[b:] for t, x in names.items()}
    return {}


def refit(hull, units, layer, deals, variants, dogma):
    """Best resist modules for a damage mix. units: [{name, group, attrs}],
    one per fitted mid, low and rig module. variants: {name: {type: name}};
    dogma: {name: attrs} for the variants ESI resolved. Greedy: each
    single-damage module on the tank layer moves to whichever variant adds most
    EHP, repeated until nothing improves. Returns {units, swaps [{from, to,
    count}], ehp_before, ehp_after, resist_before, resist_after}."""
    groups = SHIELD_RES_GROUPS if layer == "shield" else ARMOR_RES_GROUPS

    def prof(us):
        return tank_profile(hull, [(u["group"], u["attrs"], 1) for u in us])
    cur = [dict(u) for u in units]
    p0 = prof(cur)
    before, r_before = ehp_vs(p0, deals), resist_vs(p0, layer, deals)
    best = before
    for _ in range(3):
        improved = False
        for i in range(len(cur)):
            u = cur[i]
            if u["group"] not in groups or not single_resist(u["group"], u["attrs"]):
                continue
            for nm in (variants.get(units[i]["name"]) or {}).values():
                if nm == cur[i]["name"] or nm not in dogma:
                    continue
                trial = cur[:i] + [{**cur[i], "name": nm, "attrs": dogma[nm]}] + cur[i + 1:]
                e = ehp_vs(prof(trial), deals)
                if e > best * 1.001:
                    best, cur, improved = e, trial, True
        if not improved:
            break
    swaps = {}
    for old, new in zip(units, cur):
        if old["name"] != new["name"]:
            k = (old["name"], new["name"])
            swaps[k] = swaps.get(k, 0) + 1
    p1 = prof(cur)
    return {"units": cur,
            "swaps": [{"from": a, "to": b, "count": n} for (a, b), n in swaps.items()],
            "ehp_before": before, "ehp_after": ehp_vs(p1, deals),
            "resist_before": r_before, "resist_after": resist_vs(p1, layer, deals)}


def drone_swaps(drones, weak, known):
    """Swap combat drones for ones that hit the faction's main weakness (or
    its second, failing that), same size and tech, when `known` (names ESI
    resolves) has them. None if a flight already hits the main weakness."""
    if any(d.get("type") == weak[0] for d in drones):
        return []
    out = []
    for d in drones:
        v = drone_variants(d["name"])
        # a flight on their second weakness only moves to the first
        for t in weak[:1] if d.get("type") in weak else weak:
            if v.get(t) in known:
                out.append({"from": d["name"], "to": v[t], "count": d["count"]})
                break
    return out


_CHARGE_WORDS = ("Missile", "Rocket", "Torpedo", "Charge", "Ammo", "Crystal", "Script", "Bomb")


def is_charge(group):
    """Loaded charges sit in the module's slot in the assets; EFT leaves them out."""
    g = group or ""
    return any(w in g for w in _CHARGE_WORDS) and "Launcher" not in g


def eft(hull, name, slots, swaps=(), drone_swap=()):
    """An EFT-format fit, which EVE's Fitting window imports from the
    clipboard. slots: {"LoSlot"|"MedSlot"|"HiSlot"|"RigSlot"|"DroneBay":
    [(name, group, n)]}; swaps and drone_swap ([{from, to, count}]) applied."""
    todo = {}
    for s in list(swaps):
        todo.setdefault(s["from"], []).append([s["to"], s["count"]])

    def renamed(nm):
        for entry in todo.get(nm, []):
            if entry[1] > 0:
                entry[1] -= 1
                return entry[0]
        return nm
    lines = [f"[{hull}, {name or hull}]"]
    for slot in ("LoSlot", "MedSlot", "HiSlot", "RigSlot"):
        for nm, group, n in slots.get(slot, []):
            if not is_charge(group):
                lines += [renamed(nm) for _ in range(n)]
        lines.append("")
    lines.append("")
    dswap = {s["from"]: s["to"] for s in drone_swap}
    for nm, _group, n in slots.get("DroneBay", []):
        lines.append(f"{dswap.get(nm, nm)} x{n}")
    return "\n".join(lines).rstrip() + "\n"


# ── what it paid ─────────────────────────────────────────────────────────────
BOUNTY_REFS = ("bounty_prizes", "ess_escrow_transfer")
BOUNTY_KEEP = 90 * 86400
TICK_SECS = 20 * 60           # bounties are paid out every 20 minutes
SESSION_GAP = 45 * 60


def merge_bounties(store, journal, cid, parse_ts, now):
    """Fold wallet-journal bounty rows into store {"rows": {id: {ts, cid,
    system_id, amount, ref}}} (in place); returns True if anything changed."""
    rows = store.setdefault("rows", {})
    changed = False
    for e in journal or []:
        if e.get("ref_type") not in BOUNTY_REFS or e.get("id") is None:
            continue
        key = str(e["id"])
        if key in rows:
            continue
        ts = parse_ts(e.get("date"))
        if ts is None or now - ts > BOUNTY_KEEP:
            continue
        sid = e.get("context_id") if e.get("context_id_type") == "system_id" else None
        rows[key] = {"ts": ts, "cid": cid, "system_id": sid,
                     "amount": float(e.get("amount") or 0), "ref": e["ref_type"]}
        changed = True
    for k in [k for k, v in rows.items() if now - v["ts"] > BOUNTY_KEEP]:
        del rows[k]
        changed = True
    return changed


def bounty_rates(rows):
    """Per-system ratting income from bounty ticks: {system_id: {isk, hours,
    isk_h, ticks, last}}. Each character's ticks are grouped into sessions (a
    gap over 45 min starts a new one); a session lasts from 20 minutes before
    its first tick (one tick pays the 20 minutes before it) to its last. ESS
    payouts aren't tied to a system or a session, so they aren't counted."""
    by = {}
    for r in rows:
        if r.get("ref") != "bounty_prizes" or not r.get("system_id"):
            continue
        by.setdefault((r["cid"], r["system_id"]), []).append(r)
    out = {}
    for (_cid, sid), ticks in by.items():
        ticks.sort(key=lambda r: r["ts"])
        secs, start, prev = 0.0, None, None
        for t in ticks:
            if prev is None or t["ts"] - prev > SESSION_GAP:
                if start is not None:
                    secs += prev - start + TICK_SECS
                start = t["ts"]
            prev = t["ts"]
        secs += prev - start + TICK_SECS
        e = out.setdefault(sid, {"isk": 0.0, "secs": 0.0, "ticks": 0, "last": 0})
        e["isk"] += sum(t["amount"] for t in ticks)
        e["secs"] += secs
        e["ticks"] += len(ticks)
        e["last"] = max(e["last"], ticks[-1]["ts"])
    for e in out.values():
        e["hours"] = e.pop("secs") / 3600
        e["isk_h"] = e["isk"] / e["hours"] if e["hours"] else None
    return out


def rates_by_faction(rates, world):
    """{faction: {isk, hours, isk_h, systems}} from bounty_rates()."""
    out = {}
    for sid, e in rates.items():
        sys = world["systems"].get(sid)
        if not sys:
            continue
        fac = RATS_BY_REGION.get(world["regions"].get(sys["r"], ""))
        if not fac:
            continue
        f = out.setdefault(fac, {"isk": 0.0, "hours": 0.0, "systems": 0})
        f["isk"] += e["isk"]
        f["hours"] += e["hours"]
        f["systems"] += 1
    for f in out.values():
        f["isk_h"] = f["isk"] / f["hours"] if f["hours"] else None
    return out


def ess_total(rows):
    return sum(r["amount"] for r in rows if r.get("ref") == "ess_escrow_transfer")


# ── loot ─────────────────────────────────────────────────────────────────────
# Nothing in ESI logs loot, but a ratting ship's cargo hold holds nothing but
# your ammo until you start looting. So each time ESI serves new assets, every
# combat ship's cargo is compared with the last look: what grew is loot.
# Charges are your ammo unless they're pirate-faction (those drop from rats).
# Growth is only counted when the ship was in space, or its pilot was
# collecting bounties around then (so a refit loaded in a station isn't loot).
PIRATE_PREFIXES = ("Dread Guristas ", "Guristas ", "Domination ", "Angel ", "Dark Blood ",
                   "Blood ", "True Sansha ", "Sansha ", "Shadow Serpentis ", "Serpentis ")
LOOT_SLACK = 3600       # ticks within an hour either side of a look tie it to ratting


def cargo_loot(cargo, info):
    """{type_id: qty} of a hold without your own ammo. info: {type_id:
    {name, group_name}}."""
    out = {}
    for tid, n in (cargo or {}).items():
        ti = info.get(tid) or {}
        if is_charge(ti.get("group_name")) and not (ti.get("name") or "").startswith(PIRATE_PREFIXES):
            continue
        out[tid] = out.get(tid, 0) + n
    return out


def record_cargo(store, cid, ship_id, cargo, ts, in_space, system_id, now):
    """Fold one look at a ship's (ammo-free) cargo into store {"ships":
    {ship_id: {cargo, ts}}, "rows": [{ts, prev_ts, cid, in_space, system_id,
    items}]} in place. The first look only sets the baseline; a look no newer
    than the last is ignored. Returns True if the store changed."""
    if ts is None:
        return False
    ships = store.setdefault("ships", {})
    rows = store.setdefault("rows", [])
    key = str(ship_id)
    prev = ships.get(key)
    if prev and ts <= prev["ts"]:
        return False
    cur = {str(t): n for t, n in cargo.items()}
    ships[key] = {"cargo": cur, "ts": ts}
    if prev:
        gained = {t: n - prev["cargo"].get(t, 0) for t, n in cur.items()
                  if n > prev["cargo"].get(t, 0)}
        if gained:
            rows.append({"ts": ts, "prev_ts": prev["ts"], "cid": cid, "ship": key,
                         "in_space": bool(in_space), "system_id": system_id, "items": gained})
    store["rows"] = [r for r in rows if now - r["ts"] <= BOUNTY_KEEP]
    return True


def loot_by_system(loot_rows, bounty_rows, prices):
    """{system_id: {"isk", "items" {type_id: qty}}} for the cargo gains that
    are ratting loot, valued at `prices` ({type_id: ISK}). A gain belongs to
    the system of its pilot's last bounty tick in the window it was found in
    (or the ship's system, when it was seen in space)."""
    ticks = {}
    for r in bounty_rows:
        if r.get("ref") == "bounty_prizes" and r.get("system_id"):
            ticks.setdefault(r["cid"], []).append((r["ts"], r["system_id"]))
    for v in ticks.values():
        v.sort()
    out = {}
    for row in loot_rows:
        lo, hi = row["prev_ts"] - LOOT_SLACK, row["ts"] + LOOT_SLACK
        near = [s for t, s in ticks.get(row["cid"], []) if lo <= t <= hi]
        if near:
            sid = near[-1]
        elif row.get("in_space") and row.get("system_id"):
            sid = row["system_id"]
        else:
            continue
        e = out.setdefault(sid, {"isk": 0.0, "items": {}, "last": 0})
        e["last"] = max(e["last"], row["ts"])
        for t, n in row["items"].items():
            tid = int(t)
            e["items"][tid] = e["items"].get(tid, 0) + n
            e["isk"] += n * (prices.get(tid) or 0)
    return out


def add_loot(rates, loot):
    """Fold loot_by_system() into bounty_rates() in place: each system gets
    bounty, loot and isk = both, with ISK/hour over the bounty sessions' time."""
    for e in rates.values():
        e["bounty"], e["loot"] = e["isk"], 0.0
    for sid, l in loot.items():
        e = rates.setdefault(sid, {"isk": 0.0, "bounty": 0.0, "loot": 0.0, "hours": 0.0,
                                   "ticks": 0, "last": 0})
        e["loot"] += l["isk"]
        e["isk"] += l["isk"]
        e["last"] = max(e.get("last") or 0, l.get("last") or 0)
    for e in rates.values():
        e["isk_h"] = e["isk"] / e["hours"] if e["hours"] else None
    return rates


# ── your scans ───────────────────────────────────────────────────────────────
# Which anomalies a system has isn't public, and a band's best site isn't in
# every system (plenty of high-sec has none). So what you saw on the probe
# scanner (a paste, or "no combat sites") overrides the guess for a while.
SCAN_FRESH = 3 * 86400
SCAN_KEEP = 14 * 86400
_SIG_ID = re.compile(r"^[A-Z]{3}-\d{3}$")
_FACTION_PREFIX = {"Angel ": "angel", "Blood ": "blood", "Guristas ": "guristas",
                   "Sansha ": "sansha", "Serpentis ": "serpentis"}
_DRONE_BASE = {}
for _base, _drone in DRONE_SITE.items():
    _DRONE_BASE.setdefault(_drone, _base)


def site_of(name):
    """(base site name, faction) for an anomaly name, or (None, faction)."""
    for p, fac in _FACTION_PREFIX.items():
        if name.startswith(p):
            base = name[len(p):]
            return (base if base in SITES else None), fac
    if name in _DRONE_BASE:
        return _DRONE_BASE[name], "drones"
    return None, None


def parse_combat_scan(text):
    """What a pasted probe-scanner result (select the results in game, Ctrl+A,
    Ctrl+C) says about combat: {"rows", "anoms": combat anomaly names,
    "sigs": combat signature names}. None if it holds no scanner rows."""
    rows, anoms, sigs = 0, [], []
    for line in (text or "").splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if not cols or not _SIG_ID.match(cols[0]):
            continue
        rows += 1
        if "Combat Site" not in cols:
            continue
        i = cols.index("Combat Site")
        name = cols[i + 1] if i + 1 < len(cols) and cols[i + 1] and not cols[i + 1].endswith("%") else ""
        (anoms if "Cosmic Anomaly" in cols else sigs).append(name or "Combat Site")
    if not rows:
        return None
    return {"rows": rows, "anoms": anoms, "sigs": sigs}


def record_scan(store, system_id, report, now):
    """Keep a system's latest scan in store (in place): report is
    parse_combat_scan()'s result or {"verdict": "none"}. Returns the entry."""
    if "verdict" in report:
        entry = {"verdict": "none", "anoms": [], "sigs": []}
    else:
        entry = {"verdict": "sites" if report["anoms"] else "none",
                 "anoms": report["anoms"], "sigs": report["sigs"]}
    entry["at"] = now
    store[str(int(system_id))] = entry
    prune_scans(store, now)
    return entry


def prune_scans(store, now):
    for k in [k for k, v in store.items() if now - (v.get("at") or 0) > SCAN_KEEP]:
        del store[k]
    return store


def seen_sites(entry, space):
    """The scan's anomalies as site_list() entries (best paying first), with
    our bounty figures where the name is one we know."""
    out = []
    for name in dict.fromkeys(entry.get("anoms") or []):
        base, _fac = site_of(name)
        s = SITES.get(base)
        out.append({"name": name, "base": base, "seen": True,
                    "bounty": s["bounty"] if s else None, "mins": s["mins"] if s else None,
                    "needs": s["needs"] if s else 1,
                    "isk_h": s["bounty"] * 60 / s["mins"] if s else 0})
    out.sort(key=lambda x: -x["isk_h"])
    return out
