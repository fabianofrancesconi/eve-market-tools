"""Combat tab: pirates by region, ship scoring against each faction, bounty
income, the endpoint, and the page (in node against the real combat.js)."""
import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
import combat  # noqa: E402
import mining_sites as ms  # noqa: E402

_spec = importlib.util.spec_from_file_location("lp_web_combat", _ROOT / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)

JITA, A, L, N, CONC = 30000142, 1, 2, 3, 4
WORLD = {
    "systems": {
        JITA: {"n": "Jita", "r": 10, "s": 0.946},
        A: {"n": "Alpha", "r": 10, "s": 0.52},
        L: {"n": "Lowly", "r": 11, "s": 0.31},
        N: {"n": "Nully", "r": 12, "s": -0.4},
        CONC: {"n": "Yulai", "r": 13, "s": 1.0},
    },
    "regions": {10: "The Forge", 11: "Placid", 12: "Delve", 13: "Genesis-not"},
    "adj": {JITA: [A, CONC], A: [JITA, L], L: [A, N], N: [L], CONC: [JITA]},
}

# Real dogma (ESI, Dec 2026): a Caracal, Multispectrum Shield Hardener II,
# Damage Control II, Medium Kinetic Shield Reinforcer I, Hobgoblin I.
CARACAL = {"hp": 1400.0, "shieldCapacity": 1700.0, "armorHP": 1200.0,
           "emDamageResonance": .67, "thermalDamageResonance": .67,
           "kineticDamageResonance": .67, "explosiveDamageResonance": .67,
           "shieldEmDamageResonance": 1.0, "shieldThermalDamageResonance": .8,
           "shieldKineticDamageResonance": .6, "shieldExplosiveDamageResonance": .5,
           "armorEmDamageResonance": .5, "armorThermalDamageResonance": .55,
           "armorKineticDamageResonance": .75, "armorExplosiveDamageResonance": .9}
MSH = {"emDamageResistanceBonus": -32.5, "thermalDamageResistanceBonus": -32.5,
       "kineticDamageResistanceBonus": -32.5, "explosiveDamageResistanceBonus": -32.5}
DCU = {**{f"shield{t}DamageResonance": .875 for t in ("Em", "Thermal", "Kinetic", "Explosive")},
       **{f"armor{t}DamageResonance": .85 for t in ("Em", "Thermal", "Kinetic", "Explosive")},
       **{f"hull{t}DamageResonance": .6 for t in ("Em", "Thermal", "Kinetic", "Explosive")}}
KIN_RIG = {"kineticDamageResistanceBonus": -30.0}
HOBGOBLIN = {"thermalDamage": 20.0, "emDamage": 0.0, "kineticDamage": 0.0, "explosiveDamage": 0.0}


class TestReference:
    def test_regions(self):
        assert combat.RATS_BY_REGION["The Forge"] == "guristas"
        assert combat.RATS_BY_REGION["Heimatar"] == "angel"
        assert combat.RATS_BY_REGION["Delve"] == "blood"
        assert combat.RATS_BY_REGION["Domain"] == "sansha"
        assert combat.RATS_BY_REGION["Placid"] == "serpentis"
        assert combat.RATS_BY_REGION["Malpais"] == "drones"
        assert "Exordium" not in combat.RATS_BY_REGION
        assert set(combat.RATS_BY_REGION.values()) == set(combat.FACTIONS)

    def test_factions(self):
        g = combat.FACTIONS["guristas"]
        assert g["deals"] == {"kin": 79, "therm": 18} and g["weak"] == ["kin", "therm"]
        assert combat.FACTIONS["angel"]["weak"][0] == "exp"

    def test_site_names(self):
        assert combat.site_names("guristas", "high")[0] == "Guristas Hideaway"
        assert "Serpentis Sanctum" in combat.site_names("serpentis", "null")
        assert combat.site_names("drones", "low")[0] == "Drone Cluster"
        assert combat.site_names("angel", "wormhole") == []


class TestSites:
    def test_site_list_best_paying_first(self):
        null = combat.site_list("guristas", "null")
        assert [x["name"] for x in null] == ["Guristas Haven", "Guristas Sanctum",
                                            "Guristas Hub", "Guristas Port"]
        assert null[0]["isk_h"] == pytest.approx(30e6 * 60 / 22)
        high = combat.site_list("guristas", "high")
        assert high[0]["base"] == "Hidden Hideaway" and high[-1]["base"] == "Hideaway"
        assert {x["name"] for x in combat.site_list("drones", "null")} >= {"Drone Horde"}
        # every band pays more than the one above it
        best = [combat.site_list("angel", sp)[0]["isk_h"] for sp in ("high", "low", "null")]
        assert best == sorted(best)

    def test_ship_class_caps_sites(self):
        assert combat.ship_class("Frigate") == 1
        assert combat.ship_class("Cruiser") == 3
        assert combat.ship_class("Cruiser", 4) == 5          # Vexor Navy Issue, Gila
        assert combat.ship_class("Combat Battlecruiser", 4) == 5
        assert combat.ship_class("Heavy Assault Cruiser", 2) == 5
        assert combat.ship_class("Battleship") == 5
        assert combat.ship_class("Mystery") == 3
        null = combat.site_list("guristas", "null")
        assert combat.best_site(null, 3) is None             # a T1 cruiser can't run null sites
        assert combat.best_site(null, 4)["base"] == "Port"
        assert combat.best_site(null, 5)["base"] == "Haven"

    def test_weak_tank_steps_class_down(self):
        bare = {"weapons": [TestScore.LML], "drones": [], "tank": None,
                "profile": combat.tank_profile(CARACAL, []), "hull_group": "Battleship"}
        v = combat.score_ship(bare, "guristas")
        assert v["tank"]["grade"] == "weak" and v["class"] == 4 and v["factor"] == 1.0


EXP_RIG = {"explosiveDamageResistanceBonus": -30.0}
THERM_RIG = {"thermalDamageResistanceBonus": -30.0}


class TestRefit:
    def test_single_resist(self):
        assert combat.single_resist("Rig Shield", KIN_RIG) == "kin"
        assert combat.single_resist("Shield Hardener", MSH) is None
        assert combat.single_resist("Damage Control", DCU) is None

    def test_variants_from_the_name(self):
        v = combat.resist_variants("Medium Kinetic Shield Reinforcer I")
        assert v["exp"] == "Medium Explosive Shield Reinforcer I"
        assert combat.resist_variants("Medium Anti-Kinetic Pump I")["em"] == "Medium Anti-EM Pump I"
        assert combat.resist_variants("Multispectrum Shield Hardener II") == {}
        d = combat.drone_variants("Hammerhead II")
        assert d == {"em": "Infiltrator II", "therm": "Hammerhead II", "kin": "Vespa II",
                     "exp": "Valkyrie II"}
        assert combat.drone_variants("Federation Navy Hobgoblin")["kin"] == "Federation Navy Hornet"
        assert combat.drone_variants("Mining Drone I") == {}

    def test_refit_swaps_to_their_damage(self):
        units = [{"name": "Multispectrum Shield Hardener II", "group": "Shield Hardener", "attrs": MSH},
                 {"name": "Medium Kinetic Shield Reinforcer I", "group": "Rig Shield", "attrs": KIN_RIG},
                 {"name": "Medium Kinetic Shield Reinforcer I", "group": "Rig Shield", "attrs": KIN_RIG}]
        variants = {"Medium Kinetic Shield Reinforcer I": combat.resist_variants(
            "Medium Kinetic Shield Reinforcer I")}
        dogma = {"Medium Explosive Shield Reinforcer I": EXP_RIG,
                 "Medium Thermal Shield Reinforcer I": THERM_RIG}
        angels = combat.FACTIONS["angel"]["deals"]
        r = combat.refit(CARACAL, units, "shield", angels, variants, dogma)
        # Angels deal mostly explosive: one rig moves to explosive; the Caracal's
        # base 50% explosive and stacking make the second kinetic rig worth keeping
        assert {"from": "Medium Kinetic Shield Reinforcer I",
                "to": "Medium Explosive Shield Reinforcer I"} in \
            [{k: x[k] for k in ("from", "to")} for x in r["swaps"]]
        assert r["ehp_after"] > r["ehp_before"] and r["resist_after"] > r["resist_before"]
        assert r["units"][0]["name"] == "Multispectrum Shield Hardener II"
        # Guristas deal kinetic: nothing to change
        g = combat.refit(CARACAL, units, "shield", combat.FACTIONS["guristas"]["deals"],
                         variants, dogma)
        assert g["swaps"] == [] and g["ehp_after"] == pytest.approx(g["ehp_before"])

    def test_drone_swaps(self):
        hob = [{"name": "Hobgoblin II", "type": "therm", "count": 5}]
        assert combat.drone_swaps(hob, ["kin", "therm"], {"Hornet II"}) == \
            [{"from": "Hobgoblin II", "to": "Hornet II", "count": 5}]
        assert combat.drone_swaps(hob, ["kin", "therm"], set()) == []       # unknown name
        assert combat.drone_swaps(hob, ["therm", "em"], {"Acolyte II"}) == []  # already right

    def test_eft(self):
        slots = {"HiSlot": [("Light Missile Launcher II", "Missile Launcher Light", 2),
                            ("Scourge Light Missile", "Light Missile", 40)],
                 "MedSlot": [("Multispectrum Shield Hardener II", "Shield Hardener", 1)],
                 "LoSlot": [("Damage Control II", "Damage Control", 1)],
                 "RigSlot": [("Medium Kinetic Shield Reinforcer I", "Rig Shield", 2)],
                 "DroneBay": [("Hobgoblin I", "Combat Drone", 5)]}
        out = combat.eft("Caracal", "Kate", slots,
                         [{"from": "Medium Kinetic Shield Reinforcer I",
                           "to": "Medium Explosive Shield Reinforcer I", "count": 1}],
                         [{"from": "Hobgoblin I", "to": "Warrior I", "count": 5}])
        assert out == ("[Caracal, Kate]\nDamage Control II\n\nMultispectrum Shield Hardener II\n\n"
                       "Light Missile Launcher II\nLight Missile Launcher II\n\n"
                       "Medium Explosive Shield Reinforcer I\nMedium Kinetic Shield Reinforcer I\n\n\n"
                       "Warrior I x5\n")


class TestWeapons:
    def test_weapon_types(self):
        assert combat.weapon_types("Missile Launcher Heavy") == {"em", "therm", "kin", "exp"}
        assert combat.weapon_types("Hybrid Weapon") == {"kin", "therm"}
        assert combat.weapon_types("Energy Weapon") == {"em", "therm"}
        assert combat.weapon_types("Mining Laser") == set()

    def test_ammo(self):
        assert combat.ammo_advice("Missile Launcher Rapid Light", "kin") == "Scourge missiles"
        assert combat.ammo_advice("Projectile Weapon", "exp") == "Fusion ammo"
        assert "kinetic/thermal" in combat.ammo_advice("Hybrid Weapon", "kin")

    def test_drone_type(self):
        assert combat.drone_type(HOBGOBLIN) == "therm"
        assert combat.drone_type({}) is None


class TestTank:
    def test_caracal_profile(self):
        p = combat.tank_profile(CARACAL, [("Shield Hardener", MSH, 2), ("Damage Control", DCU, 1),
                                          ("Rig Shield", KIN_RIG, 1)])
        sh = {t: round(1 - r, 3) for t, r in p["shield"]["res"].items()}
        # two hardeners stack-penalized, the kinetic rig third in line; DCU not penalized
        assert sh == {"em": 0.576, "therm": 0.661, "kin": 0.789, "exp": 0.788}
        assert round(1 - p["hull"]["res"]["em"], 3) == 0.598
        assert p["shield"]["hp"] == 1700 and p["armor"]["hp"] == 1200
        assert combat.resist_vs(p, "shield", combat.FACTIONS["guristas"]["deals"]) == \
            pytest.approx(0.765, abs=0.001)
        assert combat.ehp_vs(p, {"kin": 1}) > combat.ehp_vs(p, {"em": 1})

    def test_shield_modules_dont_touch_armor(self):
        p = combat.tank_profile(CARACAL, [("Shield Hardener", MSH, 1)])
        assert p["armor"]["res"]["em"] == 0.5

    def test_tank_kind(self):
        assert combat.tank_kind(["Shield Extender", "Shield Hardener", "Damage Control"]) == "shield"
        assert combat.tank_kind(["Armor Repair Unit", "Armor Hardener"]) == "armor"
        assert combat.tank_kind(["Damage Control"]) is None


def _ship(weapons=(), drones=(), mods=(), tank="shield"):
    return {"weapons": list(weapons), "drones": list(drones), "tank": tank,
            "profile": combat.tank_profile(CARACAL, list(mods))}


class TestScore:
    LML = {"name": "Light Missile Launcher II", "group": "Missile Launcher Light", "count": 5}
    RAIL = {"name": "150mm Railgun I", "group": "Hybrid Weapon", "count": 3}
    LASER = {"name": "Small Focused Pulse Laser I", "group": "Energy Weapon", "count": 3}

    def test_missiles_vs_guristas(self):
        s = _ship([self.LML], mods=[("Shield Hardener", MSH, 2)])
        v = combat.score_ship(s, "guristas")
        assert v["damage"]["grade"] == "good" and v["damage"]["type"] == "kin"
        assert v["damage"]["advice"] == ["Light Missile Launcher II: Scourge missiles"]
        assert v["tank"]["grade"] == "good"

    def test_lasers_vs_angels(self):
        v = combat.score_ship(_ship([self.LASER]), "angel")
        assert v["damage"]["grade"] == "weak" and v["damage"]["type"] is None
        assert "can't deal" in v["damage"]["note"]

    def test_rails_vs_serpentis_and_drones_help(self):
        assert combat.score_ship(_ship([self.RAIL]), "serpentis")["damage"]["grade"] == "good"
        assert combat.score_ship(_ship([self.RAIL]), "blood")["damage"]["grade"] == "ok"   # thermal
        hob = {"name": "Hobgoblin I", "type": "therm", "count": 5}
        v = combat.score_ship(_ship([], [hob]), "sansha")
        assert v["damage"]["grade"] == "ok" and "Hobgoblin I" in v["damage"]["advice"][0]

    def test_better_ship_scores_higher(self):
        tanked = _ship([self.LML], mods=[("Shield Hardener", MSH, 2)])
        bare = _ship([self.LML], tank=None)
        assert combat.score_ship(tanked, "guristas")["score"] > combat.score_ship(bare, "guristas")["score"]
        assert combat.score_ship(bare, "guristas")["tank"]["fitted"] is False

    def test_is_combat_ship(self):
        assert combat.is_combat_ship({"weapons": [self.RAIL]})
        assert not combat.is_combat_ship({"weapons": [], "drones": [{"name": "Mining Drone", "type": None}]})


class TestWhere:
    def test_find_rat_systems(self):
        dist = ms.bfs(WORLD["adj"], JITA, 5)
        stats = {A: {"npc_24h": 120, "kills_24h": 1}}
        rows = combat.find_rat_systems(WORLD, dist, {"high", "low", "null"}, stats=stats,
                                       danger_fn=ms.danger)
        by = {r["name"]: r for r in rows}
        assert set(by) == {"Jita", "Alpha", "Lowly", "Nully"}     # no rats in "Genesis-not"
        assert by["Alpha"]["faction"] == "guristas" and by["Alpha"]["npc_24h"] == 120
        assert by["Lowly"]["faction"] == "serpentis" and by["Lowly"]["tier"] == 2
        assert by["Nully"]["sites"][0]["name"] == "Blood Haven" and by["Nully"]["danger"]["level"]
        only = combat.find_rat_systems(WORLD, dist, {"high"}, faction="guristas")
        assert {r["name"] for r in only} == {"Jita", "Alpha"}


def _ts(s):
    return lp_web._parse_iso_ts(s)


class TestBounties:
    def test_merge_and_rates(self):
        t0 = 1_797_000_000
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        journal = [
            {"id": 1, "ref_type": "bounty_prizes", "date": iso(t0), "amount": 3e6,
             "context_id": A, "context_id_type": "system_id"},
            {"id": 2, "ref_type": "bounty_prizes", "date": iso(t0 + 1200), "amount": 3e6,
             "context_id": A, "context_id_type": "system_id"},
            {"id": 3, "ref_type": "bounty_prizes", "date": iso(t0 + 86400), "amount": 2e6,
             "context_id": A, "context_id_type": "system_id"},       # a second session
            {"id": 4, "ref_type": "ess_escrow_transfer", "date": iso(t0 + 2000), "amount": 5e6},
            {"id": 5, "ref_type": "market_transaction", "date": iso(t0), "amount": 9e9},
        ]
        store = {}
        assert combat.merge_bounties(store, journal, 7, _ts, t0 + 90000)
        assert set(store["rows"]) == {"1", "2", "3", "4"}
        assert not combat.merge_bounties(store, journal, 7, _ts, t0 + 90000)   # already in
        rows = list(store["rows"].values())
        rates = combat.bounty_rates(rows)
        # sessions: 20 min + 20 min span, and 20 min → 1 hour of ratting for 8M
        assert rates[A]["isk"] == 8e6 and rates[A]["hours"] == pytest.approx(1.0)
        assert rates[A]["isk_h"] == pytest.approx(8e6) and rates[A]["ticks"] == 3
        assert combat.ess_total(rows) == 5e6
        assert combat.rates_by_faction(rates, WORLD)["guristas"]["isk_h"] == pytest.approx(8e6)
        # old rows age out
        assert combat.merge_bounties(store, [], 7, _ts, t0 + 200 * 86400)
        assert store["rows"] == {}


class TestLoot:
    INFO = {27361: {"name": "Caldari Navy Scourge Light Missile", "group_name": "Light Missile"},
            9001: {"name": "Guristas Scourge Light Missile", "group_name": "Light Missile"},
            25600: {"name": "Burned Logic Circuit", "group_name": "Salvaged Materials"},
            17208: {"name": "Dread Guristas Ballistic Control System", "group_name": "Ballistic Control system"}}

    def test_cargo_loot_drops_your_ammo(self):
        cargo = {27361: 500, 9001: 40, 25600: 3, 17208: 1}
        assert combat.cargo_loot(cargo, self.INFO) == {9001: 40, 25600: 3, 17208: 1}

    def test_record_cargo_counts_growth(self):
        st = {}
        assert combat.record_cargo(st, 7, 100, {25600: 3}, 1000, True, A, 1000)
        assert st["rows"] == []                                   # first look: baseline
        assert not combat.record_cargo(st, 7, 100, {25600: 9}, 1000, True, A, 1000)  # not newer
        combat.record_cargo(st, 7, 100, {25600: 5, 17208: 1}, 4600, True, A, 4600)
        assert st["rows"][-1]["items"] == {"25600": 2, "17208": 1}
        assert st["rows"][-1]["prev_ts"] == 1000 and st["rows"][-1]["in_space"]
        combat.record_cargo(st, 7, 100, {}, 8200, False, None, 8200)         # unloaded
        assert len(st["rows"]) == 1
        combat.record_cargo(st, 7, 100, {}, 8200 + 100 * 86400, False, None, 8200 + 100 * 86400)
        assert st["rows"] == []                                   # aged out

    def test_loot_belongs_to_ratting(self):
        ticks = [{"ts": 4000, "cid": 7, "system_id": A, "ref": "bounty_prizes", "amount": 1e6}]
        rows = [
            # docked, ticks in the window: Alpha's loot
            {"ts": 4600, "prev_ts": 1000, "cid": 7, "in_space": False, "system_id": None,
             "items": {"25600": 2}},
            # docked, no ratting anywhere near: a refit loaded in a station
            {"ts": 90000, "prev_ts": 86400, "cid": 7, "in_space": False, "system_id": None,
             "items": {"17208": 1}},
            # seen in space with no ticks yet: where the ship is
            {"ts": 99000, "prev_ts": 95400, "cid": 7, "in_space": True, "system_id": L,
             "items": {"9001": 40}},
        ]
        out = combat.loot_by_system(rows, ticks, {25600: 1e6, 17208: 50e6, 9001: 1000})
        assert set(out) == {A, L}
        assert out[A]["isk"] == 2e6 and out[A]["items"] == {25600: 2}
        assert out[L]["isk"] == 40000 and out[L]["last"] == 99000
        rates = combat.add_loot({A: {"isk": 8e6, "hours": 2.0, "ticks": 4, "last": 4000,
                                     "isk_h": 4e6}}, out)
        assert rates[A]["bounty"] == 8e6 and rates[A]["loot"] == 2e6 and rates[A]["isk_h"] == 5e6
        assert rates[L]["hours"] == 0 and rates[L]["isk_h"] is None and rates[L]["loot"] == 40000


# What EVE's probe scanner copies (Ctrl+A, Ctrl+C): ID, scan group, group,
# name, signal, distance, tab-separated. The first three are Alikara's, Dec 2026.
SCAN_EMPTY = ("JWJ-631\tCosmic Signature\tHomefront\tEmergency Aid: Convoy\t100.0%\t18.63 AU\n"
              "DJZ-414\tCosmic Signature\t\t\t0.0%\t22.88 AU\n"
              "ONM-576\tCosmic Signature\t\t\t0.0%\t22.34 AU\n")
SCAN_SITES = SCAN_EMPTY + (
    "ABC-123\tCosmic Anomaly\tCombat Site\tGuristas Hidden Hideaway\t100.0%\t3.1 AU\n"
    "XYZ-999\tCosmic Anomaly\tCombat Site\tDrone Cluster\t100.0%\t1 AU\n"
    "QQQ-111\tCosmic Signature\tCombat Site\tGuristas Kidnappers\t100.0%\t2 AU\n"
    "WWW-222\tCosmic Anomaly\tCombat Site\tGuristas Forlorn Hub\t100.0%\t2 AU\n")


class TestScans:
    def test_parse(self):
        assert combat.parse_combat_scan(SCAN_EMPTY) == {"rows": 3, "anoms": [], "sigs": []}
        r = combat.parse_combat_scan(SCAN_SITES)
        assert r["anoms"] == ["Guristas Hidden Hideaway", "Drone Cluster", "Guristas Forlorn Hub"]
        assert r["sigs"] == ["Guristas Kidnappers"]
        assert combat.parse_combat_scan("hello") is None

    def test_site_of(self):
        assert combat.site_of("Guristas Hidden Hideaway") == ("Hidden Hideaway", "guristas")
        assert combat.site_of("Drone Cluster") == ("Hideaway", "drones")
        assert combat.site_of("Guristas Forlorn Hub") == (None, "guristas")
        assert combat.site_of("Emergency Aid: Convoy") == (None, None)

    def test_record_and_seen(self):
        st = {}
        e = combat.record_scan(st, A, combat.parse_combat_scan(SCAN_EMPTY), 1000)
        assert e["verdict"] == "none" and st[str(A)]["at"] == 1000
        e = combat.record_scan(st, A, combat.parse_combat_scan(SCAN_SITES), 2000)
        assert e["verdict"] == "sites"
        seen = combat.seen_sites(e, "high")
        assert [x["name"] for x in seen] == ["Guristas Hidden Hideaway", "Drone Cluster",
                                            "Guristas Forlorn Hub"]
        assert seen[0]["bounty"] == 500_000 and seen[2]["bounty"] is None
        combat.record_scan(st, L, {"verdict": "none"}, 2000)
        combat.prune_scans(st, 2000 + 15 * 86400)
        assert st == {}


# ── server glue ─────────────────────────────────────────────────────────────
STATION = 60003760
ASSETS = [
    # a docked Caracal: 5 launchers + loaded charges, shield tank, a kinetic rig
    {"item_id": 100, "type_id": 621, "location_id": STATION, "location_type": "station",
     "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
    {"item_id": 101, "type_id": 2404, "location_id": 100, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 5},
    {"item_id": 102, "type_id": 27361, "location_id": 100, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 40},
    {"item_id": 103, "type_id": 2281, "location_id": 100, "location_type": "item",
     "location_flag": "MedSlot0", "quantity": 2},
    {"item_id": 104, "type_id": 31742, "location_id": 100, "location_type": "item",
     "location_flag": "RigSlot0", "quantity": 1},
    # a Vexor being flown in space: not in the assets, only its fit is
    {"item_id": 201, "type_id": 2454, "location_id": 200, "location_type": "item",
     "location_flag": "DroneBay", "quantity": 5},
    # a mining Venture: not a combat ship
    {"item_id": 300, "type_id": 32880, "location_id": STATION, "location_type": "station",
     "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
    {"item_id": 301, "type_id": 483, "location_id": 300, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 2},
]
TYPES = {
    621: {"name": "Caracal", "group_name": "Cruiser"},
    2404: {"name": "Light Missile Launcher II", "group_name": "Missile Launcher Light"},
    27361: {"name": "Caldari Navy Scourge Light Missile", "group_name": "Light Missile"},
    25600: {"name": "Burned Logic Circuit", "group_name": "Salvaged Materials"},
    2281: {"name": "Multispectrum Shield Hardener II", "group_name": "Shield Hardener"},
    31742: {"name": "Medium Kinetic Shield Reinforcer I", "group_name": "Rig Shield"},
    2454: {"name": "Hobgoblin I", "group_name": "Combat Drone"},
    626: {"name": "Vexor", "group_name": "Cruiser"},
    32880: {"name": "Venture", "group_name": "Frigate"},
    483: {"name": "Miner I", "group_name": "Mining Laser"},
}
DOGMA = {621: CARACAL, 2281: MSH, 31742: KIN_RIG, 2454: HOBGOBLIN, 626: {"metaGroupID": 1},
         31750: EXP_RIG, 2464: {"kineticDamage": 10.0}}


def test_fits_in_assets():
    active = {"item_id": 200, "type_id": 626, "loc_id": L, "loc_kind": "space"}
    fits = lp_web._fits_in_assets(ASSETS, active)
    assert fits[100]["slots"]["HiSlot"] == {2404: 5, 27361: 40}
    assert fits[100]["loc_kind"] == "station" and fits[100]["type_id"] == 621
    assert fits[200]["active"] and fits[200]["slots"] == {"DroneBay": {2454: 5}}
    assert 200 not in lp_web._fits_in_assets(ASSETS)              # unknown orphan dropped


@pytest.fixture
def glue(monkeypatch, tmp_path):
    acct = type("A", (), {"lock": threading.Lock(), "account_id": None, "characters": {
        7: {"character_id": 7, "name": "fr4nz",
            "scopes": [lp_web._SHIP_SCOPE, lp_web._LOCATION_SCOPE, lp_web._WALLET_SCOPE,
                       lp_web._ASSETS_SCOPE]}}})()
    monkeypatch.setattr(lp_web.pg_store, "enabled", lambda: False)
    monkeypatch.setattr(lp_web, "COMBAT_BOUNTIES_PATH", tmp_path / "b.json")
    monkeypatch.setattr(lp_web, "MINING_SYSSTATS_PATH", tmp_path / "s.json")
    monkeypatch.setattr(lp_web, "_MINING_ACTIVE", {})
    monkeypatch.setattr(lp_web, "_SITES", {
        "world": WORLD, "reach": frozenset(WORLD["systems"]), "fw": (time.time(), frozenset()),
        "stats": None, "zkill": None, "zkill_queue": [], "zkill_thread": None, "zkill_last": 0.0})
    monkeypatch.setattr(lp_web, "require_account", lambda: acct)
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    monkeypatch.setattr(lp_web, "_pilots", lambda a: [])
    look = {"assets": ASSETS, "last_modified": 1.0}
    monkeypatch.setattr(lp_web, "COMBAT_LOOT_PATH", tmp_path / "loot.json")
    monkeypatch.setattr(lp_web, "COMBAT_SCANS_PATH", tmp_path / "scans.json")
    monkeypatch.setattr(lp_web, "_mining_prices", lambda tids, *a: {25600: 1e6})
    monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: {
        "assets": look["assets"], "last_modified": look["last_modified"], "expires": 2.0, "err": None})
    monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
    monkeypatch.setattr(lp_web.sso_core, "fetch_ship", lambda t, cid, s: {
        "ship_item_id": 200, "ship_type_id": 626, "ship_name": "Ratty"})
    monkeypatch.setattr(lp_web.sso_core, "fetch_location", lambda t, cid, s: {"solar_system_id": L})
    asked = []

    def names(token, cid, ids, session):
        asked.append(set(ids))
        return {100: "Kinetic Kate"}
    monkeypatch.setattr(lp_web.sso_core, "fetch_asset_names", names)
    monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, *a: TYPES)
    monkeypatch.setattr(lp_web, "_combat_dogma", lambda ids: DOGMA)
    monkeypatch.setattr(lp_web, "_combat_type_ids", lambda names: {
        n: i for n, i in {"Medium Explosive Shield Reinforcer I": 31750,
                          "Hornet I": 2464}.items() if n in names})
    monkeypatch.setattr(lp_web, "resolve_station_names", lambda ids, *a, **k: {STATION: "Jita IV - Moon 4"})
    t0 = time.time() - 3600
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    journal = [{"id": 1, "ref_type": "bounty_prizes", "date": iso(t0), "amount": 4e6,
                "context_id": A, "context_id_type": "system_id"},
               {"id": 2, "ref_type": "bounty_prizes", "date": iso(t0 + 1200), "amount": 4e6,
                "context_id": A, "context_id_type": "system_id"}]
    fetched = []

    def jr(token, cid, session, known_ids=None, max_pages=20):
        fetched.append(cid)
        return journal
    monkeypatch.setattr(lp_web.sso_core, "fetch_wallet_journal", jr)
    return {"acct": acct, "asked": asked, "fetched": fetched, "tmp": tmp_path, "look": look}


def test_combat_fleet(glue):
    ships, ok = lp_web._combat_fleet(glue["acct"], dict(WORLD))
    assert ok
    by = {s["hull"]: s for s in ships}
    assert set(by) == {"Caracal", "Vexor"}                         # the Venture isn't combat
    c = by["Caracal"]
    assert c["name"] == "Kinetic Kate" and c["place"] == "Jita IV - Moon 4" and c["system_id"] == JITA
    assert c["weapons"] == [{"name": "Light Missile Launcher II", "group": "Missile Launcher Light",
                             "count": 5}]                         # loaded charges aren't weapons
    assert c["tank"] == "shield"
    v = by["Vexor"]
    assert v["name"] == "Ratty" and v["flying"] and v["place"] == "Lowly" and v["undocked"]
    assert v["drones"] == [{"name": "Hobgoblin I", "type": "therm", "count": 5}]
    assert glue["asked"] == [{100, 300}]                          # the flown hull isn't asked


def test_combat_endpoint(glue):
    out = lp_web.do_combat_sites({"jumps": ["5"], "space": ["high,low,null"]})
    assert {r["name"] for r in out["rows"]} == {"Jita", "Alpha", "Lowly", "Nully"}
    kate = next(s for s in out["fleet"] if s["hull"] == "Caracal")
    assert kate["vs"]["guristas"]["damage"]["type"] == "kin"
    assert kate["vs"]["guristas"]["tank"]["grade"] == "good"
    assert kate["resists"]["shield"]["kin"] > 0.7 and "profile" not in kate
    assert "_units" not in kate and "_fit" not in kate and kate["vs"]["guristas"]["class"] == 3
    # the best fit against Angels: the kinetic rig becomes explosive
    rf = kate["vs"]["angel"]["refit"]
    assert rf["swaps"] == [{"from": "Medium Kinetic Shield Reinforcer I",
                            "to": "Medium Explosive Shield Reinforcer I", "count": 1}]
    assert rf["resist_after"] > rf["resist_before"]
    assert rf["eft"].startswith("[Caracal, Kinetic Kate]\n") and "Explosive Shield Reinforcer" in rf["eft"]
    assert "Scourge" not in rf["eft"]                                # loaded charges left out
    assert kate["vs"]["guristas"]["refit"]["swaps"] == []
    vex = next(s for s in out["fleet"] if s["hull"] == "Vexor")
    assert vex["vs"]["guristas"]["refit"]["drones"] == [
        {"from": "Hobgoblin I", "to": "Hornet I", "count": 5}]
    assert "Hornet I x5" in vex["vs"]["guristas"]["refit"]["eft"]
    # combat has no "AFK-safe"
    assert {l["key"]: l["label"] for l in out["levels"]}["afk"] == "Quiet"
    assert all(r["danger"]["label"] != "AFK-safe" for r in out["rows"])
    assert out["classes"][5].startswith("a T2")
    b = out["bounties"]
    assert b["systems"][str(A)]["isk"] == 8e6 and b["systems"][str(A)]["faction"] == "guristas"
    assert b["factions"]["guristas"]["isk_h"] == pytest.approx(8e6 / (40 / 60))
    assert out["factions"]["guristas"]["regions"][0] == "Black Rise"
    # the journal is read at most hourly
    lp_web.do_combat_sites({"jumps": ["5"]})
    assert glue["fetched"] == [7]
    saved = json.loads((glue["tmp"] / "b.json").read_text(encoding="utf-8"))
    assert set(saved["rows"]) == {"1", "2"} and "7" in saved["synced"]


def test_combat_loot_tracked(glue):
    cargo = lambda n: [  # noqa: E731 — the Caracal's hold: its own ammo, then salvage
        {"item_id": 110, "type_id": 27361, "location_id": 100, "location_type": "item",
         "location_flag": "Cargo", "quantity": 1000}] + ([
        {"item_id": 111, "type_id": 25600, "location_id": 100, "location_type": "item",
         "location_flag": "Cargo", "quantity": n}] if n else [])
    t1 = time.time() - 3600 + 600              # around the journal's ratting at Alpha
    glue["look"].update(assets=ASSETS + cargo(0), last_modified=t1)
    lp_web.do_combat_sites({"jumps": ["5"]})
    glue["look"].update(assets=ASSETS + cargo(4), last_modified=t1 + 1800)
    out = lp_web.do_combat_sites({"jumps": ["5"]})
    b = out["bounties"]
    assert b["loot"] == 4e6
    a = b["systems"][str(A)]
    assert a["bounty"] == 8e6 and a["loot"] == 4e6 and a["isk"] == 12e6
    assert a["isk_h"] == pytest.approx(12e6 / (40 / 60))
    assert b["loot_items"] == [{"type_id": 25600, "name": "Burned Logic Circuit", "qty": 4,
                                "isk": 4e6}]
    saved = json.loads((glue["tmp"] / "loot.json").read_text(encoding="utf-8"))
    assert saved["ships"]["100"]["cargo"] == {"25600": 4}      # ammo never stored
    # the background poll looks too, without the tab open
    glue["look"].update(assets=ASSETS + cargo(6), last_modified=t1 + 2400)
    lp_web._combat_poll_account(glue["acct"])
    saved = json.loads((glue["tmp"] / "loot.json").read_text(encoding="utf-8"))
    assert saved["rows"][-1]["items"] == {"25600": 2}


def test_combat_scan_endpoint(glue):
    out = lp_web.do_combat_scan({"system_id": [str(A)], "text": [SCAN_SITES]})
    assert out["entry"]["verdict"] == "sites"
    assert out["scans"][str(A)]["sites"][0]["name"] == "Guristas Hidden Hideaway"
    lp_web.do_combat_scan({"system_id": [str(L)], "verdict": ["none"]})
    page = lp_web.do_combat_sites({"jumps": ["5"]})
    assert set(page["scans"]) == {str(A), str(L)} and page["scans"][str(L)]["verdict"] == "none"
    assert page["scan_fresh"] == 3 * 86400
    lp_web.do_combat_scan({"system_id": [str(L)], "verdict": ["clear"]})
    assert set(lp_web.do_combat_sites({"jumps": ["5"]})["scans"]) == {str(A)}
    with pytest.raises(lp_web.LPError):
        lp_web.do_combat_scan({"system_id": [str(A)], "text": ["nothing useful"]})
    with pytest.raises(lp_web.LPError):
        lp_web.do_combat_scan({"system_id": ["123"], "verdict": ["none"]})
    assert lp_web._POST_ROUTES["/api/combat/scan"] is lp_web.do_combat_scan


def test_combat_endpoint_filters(glue):
    out = lp_web.do_combat_sites({"jumps": ["1"], "space": ["high"], "faction": ["nope"]})
    assert out["faction"] is None and {r["name"] for r in out["rows"]} == {"Jita", "Alpha"}
    assert all(r["space"] == "high" for r in out["rows"])
    assert out["rows"][0]["hs_jumps"] is not None


def test_wiring():
    assert "/combat" in lp_web.TAB_ROUTES and "/api/combat/sites" in lp_web._GET_ROUTES
    assert "combat.py" in (_ROOT / "Dockerfile").read_text(encoding="utf-8")
    html = (_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'data-tab="combat"' in html and 'id="combat-body"' in html and "combat.js" in html
    shared = (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")
    assert 'combat:"/combat"' in shared and '"/combat":"combat"' in shared
    assert "cmbApplyStored" in (_ROOT / "static" / "js" / "init.js").read_text(encoding="utf-8")


# ── the page ────────────────────────────────────────────────────────────────
HARNESS = """
const assert = require("node:assert/strict");
const body = {innerHTML:"", addEventListener:()=>{}, scrollIntoView:()=>{}};
const $ = () => body;
const document = {querySelectorAll:()=>[], getElementById:()=>null};
const AUTH = {loggedIn:true};
let ACTIVE_TAB = "combat";
const authEsc = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll('"', "&quot;");
const fmtNum = String, fmtISK = v => (v/1e6).toFixed(1)+"M";
const fetch = () => new Promise(()=>{});
const setTimeout = () => 0, clearTimeout = () => {};
"""

CHECKS = """
const lvl = (level, score) => ({level, score, label:level, reasons:["r"]});
const F = {guristas:{name:"Guristas Pirates", short:"Guristas", deals:{kin:79, therm:18}, weak:["kin","therm"], ewar:"ECM", regions:["The Forge"]},
           serpentis:{name:"Serpentis", short:"Serpentis", deals:{therm:55, kin:45}, weak:["kin","therm"], ewar:"damps", regions:["Placid"]},
           blood:{name:"Blood Raiders", short:"Blood Raiders", deals:{em:50, therm:48}, weak:["em","therm"], regions:["Delve"]}};
const site = (name, bounty, mins, needs) => ({name, bounty, mins, needs, isk_h:bounty*60/mins});
const SITES = {high:[site("X Hidden Hideaway",5e5,10,3), site("X Refuge",15e4,8,2), site("X Hideaway",35e3,5,1)],
               low:[site("X Rally Point",3e6,18,4), site("X Den",4e5,12,3)],
               null:[site("X Haven",30e6,22,5), site("X Port",6e6,15,4)]};
const row = (system_id, name, faction, space, jumps, danger, npc) => ({system_id, name, region:"R", faction,
  sec:space==="high"?0.7:space==="low"?0.3:-0.2, space, jumps, sites:SITES[space], npc_24h:npc, danger});
const vs = (cls, dg, dt, tg, score, refit) => ({class:cls, factor:{good:1, ok:0.85, weak:0.7}[dg],
  damage:{grade:dg, type:dt, note:"n", advice:dt?["Launcher: Scourge missiles"]:[]},
  tank:{grade:tg, layer:"shield", resist:0.7, ehp:12000, fitted:true}, score,
  refit:refit||{swaps:[], drones:[], eft:"[Caracal, Kate]\\n"}});
const kate = {name:"Kinetic Kate", hull:"Caracal", character_name:"fr4nz", place:"Jita IV", weapons:[{name:"Launcher", count:5}], drones:[],
  resists:{shield:{em:.5, therm:.6, kin:.8, exp:.8}},
  vs:{guristas:vs(3,"good","kin","good",6.2), serpentis:vs(3,"good","kin","good",6.1),
      blood:vs(3,"ok","therm","ok",3,{swaps:[{from:"Kin Rig", to:"EM Rig", count:1}], drones:[], resist_before:.3, resist_after:.45,
        ehp_before:9000, ehp_after:11000, eft:"[Caracal, Kate]\\nEM Rig\\n"})}};
const bs = {name:null, hull:"Raven", character_name:"fr4nz", place:"Jita IV", weapons:[{name:"Torps", count:6}], drones:[],
  vs:{guristas:vs(5,"good","kin","good",7), serpentis:vs(5,"good","kin","good",7), blood:vs(5,"ok","therm","ok",4)}};
CMB.data = {origin:{name:"Jita"}, jumps:9, factions:F, damage_names:{em:"EM", therm:"Thermal", kin:"Kinetic", exp:"Explosive"},
  classes:{1:"a frigate",2:"a destroyer",3:"a cruiser",4:"a battlecruiser",5:"a T2, T3 or faction cruiser, or a battleship"},
  levels:[{key:"afk",label:"Quiet"},{key:"low",label:"Low risk"},{key:"danger",label:"Dangerous"}],
  rows:[row(1,"Alpha","guristas","high",1,lvl("afk",5),300), row(2,"Busy","guristas","high",3,lvl("low",22),900),
        row(3,"Lowly","serpentis","low",4,lvl("danger",60),50), row(4,"Nully","blood","null",8,lvl("danger",62),400)],
  fleet:[kate], fleet_known:true,
  bounties:{systems:{"1":{isk:9e6, bounty:7e6, loot:2e6, hours:1.5, isk_h:6e6, last:1797000000, name:"Alpha", faction:"guristas"}},
            factions:{}, ess:0, ticks:3, loot:2e6, loot_items:[{type_id:25600, name:"Burned Logic Circuit", qty:2, isk:2e6}]},
  zkill:{pending:0}, stats_hours:24};

// With only a cruiser: null's Haven is out of reach (Port needs a battlecruiser),
// high-sec's Hidden Hideaway (3M/h) beats low-sec's Den (2M/h), and Alpha's
// measured 6M/h beats both.
let plans = _cmbPlans(_cmbShown());
assert.deepEqual(plans.map(p=>p.r.name), ["Alpha", "Busy", "Lowly", "Nully"]);
assert.equal(plans[0].measured, 6e6);
assert.equal(plans[1].site.name, "X Hidden Hideaway");
assert.equal(plans[2].site.name, "X Den");
assert.equal(plans[2].est, 4e5*60/12);
assert.equal(plans[3].ship, null);                       // nothing of yours runs null sites
assert.equal(plans[3].top.name, "X Haven");

renderCombat();
let h = body.innerHTML;
assert.match(h, /Run <b>X Hidden Hideaway<\\/b> in <b>Alpha<\\/b> with <b>Kinetic Kate \\(Caracal\\)<\\/b>/);
assert.match(h, /Where to rat/);
assert.match(h, /What ratting paid you/);
assert.match(h, /Loot found: 2× Burned Logic Circuit \\(2.0M\\)/);
assert.match(h, /<td class="num">7.0M<\\/td><td class="num">2.0M<\\/td>/);
assert.match(h, /2.0M of loot/);
assert.match(h, /load Launcher: Scourge missiles/);
assert.match(h, /Copy fit/);
assert.ok(!/AFK/.test(h));
assert.match(h, /Quiet/);

// With a battleship, null-sec Havens are the most lucrative.
CMB.data.fleet = [kate, bs];
plans = _cmbPlans(_cmbShown());
assert.equal(plans[0].r.name, "Nully");
assert.equal(plans[0].ship.hull, "Raven");
assert.equal(plans[0].site.name, "X Haven");
assert.equal(plans[0].est, 30e6*60/22*0.85);             // OK damage: can't hit EM
renderCombat();
assert.match(body.innerHTML, /Run <b>X Haven<\\/b> in <b>Nully<\\/b> with <b>Raven<\\/b>/);

// The cruiser alone in null: the hero offers the upgrade.
CMB.data.fleet = [kate];
CMB.faction = "blood";
renderCombat();
h = body.innerHTML;
assert.match(h, /None of your ships can run sites here/);
assert.match(h, /With a T2, T3 or faction cruiser, or a battleship you could run <b>X Haven<\\/b>/);
assert.match(h, /Your ships against Blood Raiders/);
assert.match(h, /swap 1× Kin Rig → <b>EM Rig<\\/b>/);
assert.match(h, /30% → <b>45%<\\/b>/);
assert.ok(CMB.efts.includes("[Caracal, Kate]\\nEM Rig\\n"));

// Your scans: Busy had nothing when you looked, so it goes last; Alpha's
// scan shows a plain Hideaway, so that's what it ranks by (but your measured
// 6M/h still wins).
const now = Date.now()/1000;
CMB.faction = "";
CMB.data.scan_fresh = 259200;
CMB.data.scans = {"2":{verdict:"none", at:now-3600, anoms:[], sites:[]},
                  "3":{verdict:"sites", at:now-600, anoms:["X Den"], sites:[{...site("X Den",4e5,12,3), seen:true}]}};
plans = _cmbPlans(_cmbShown());
assert.equal(plans[plans.length-1].r.name, "Busy");
assert.equal(plans[plans.length-1].state, "none");
assert.equal(plans[plans.length-1].value, 0);
assert.equal(plans.find(p=>p.r.name==="Lowly").state, "sites");
CMB.sort = "near";
assert.equal(_cmbPlans(_cmbShown()).slice(-1)[0].r.name, "Busy");   // empty last whatever the sort
CMB.sort = "pay";
renderCombat();
h = body.innerHTML;
assert.match(h, /no combat sites · 60 min ago/);
assert.match(h, /X Den · 10 min ago/);
assert.match(h, /id="cmb-scan-text"/);
assert.match(h, /Check the Probe Scanner when you get there/);       // Alpha: not scanned
// An old scan stops counting.
CMB.data.scans["2"].at = now - 4*86400;
assert.equal(_cmbPlan(CMB.data.rows[1]).state, null);
CMB.data.scans = {};

// Sorting the places.
CMB.faction = "";
CMB.sort = "near";
assert.deepEqual(_cmbPlans(_cmbShown()).map(p=>p.r.name), ["Alpha", "Busy", "Lowly", "Nully"]);
CMB.sort = "busy";
assert.equal(_cmbPlans(_cmbShown())[0].r.name, "Busy");
CMB.sort = "pay";

// The danger filter: only Quiet systems.
CMB.danger = ["afk"];
assert.deepEqual(_cmbShown().map(r=>r.name), ["Alpha"]);
// Its chips share Mining's filter styles (dark chip, on/off states): without
// msite-dgf they fell back to the browser's light-grey button face.
renderCombat();
h = body.innerHTML;
assert.match(h, /class="msite-dg msite-dg-afk msite-dgf cmb-dgf on"/);
assert.match(h, /class="msite-dg msite-dg-low msite-dgf cmb-dgf off"/);
assert.match(h, /class="secondary msite-dg-all cmb-dg-all"/);
assert.match(h, /class="stats-card msite-hero cmb-hero"/);
CMB.danger = [];

// No ships known: rank by what the place could pay.
CMB.data.fleet_known = false; CMB.data.fleet = []; CMB.data.bounties.systems = {};
assert.equal(_cmbPlans(_cmbShown())[0].r.name, "Nully");
CMB.data.fleet_known = true;

// A faction with no systems in range still says where they are.
CMB.faction = "angel";
CMB.data.factions.angel = {name:"Angel Cartel", deals:{exp:62, kin:22}, weak:["exp","kin"], regions:["Heimatar"]};
renderCombat();
assert.match(body.innerHTML, /No Angel Cartel systems within 9 jumps match. They're in Heimatar/);

// Stored settings.
cmbApplyStored({faction:"angel", jumps:7, spaces:["low"], danger:["low","bogus"], sort:"busy"});
assert.equal(CMB.faction, "angel"); assert.equal(CMB.jumps, 7);
assert.deepEqual(CMB.spaces, ["low"]); assert.deepEqual(CMB.danger, ["low"]); assert.equal(CMB.sort, "busy");
cmbApplyStored({sort:"bogus"}); assert.equal(CMB.sort, "busy");

// Logged out: a note, no data needed.
AUTH.loggedIn = false; renderCombat();
assert.match(body.innerHTML, /Log in with EVE/);
"""


def test_combat_page():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    sources = "\n".join((_ROOT / "static" / "js" / n).read_text(encoding="utf-8")
                        for n in ("mining.js", "mining_sites.js", "combat.js"))
    script = HARNESS + sources + "\n(()=>{\n" + CHECKS + "\n})();"
    r = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert r.returncode == 0, r.stderr


def test_combat_colours():
    """Damage types wear EVE's colours as a dot, not as text colour: coloured
    text in the tab means good/bad (danger, grades), and Thermal/Explosive text
    used to match the Dangerous/Stay-alert oranges."""
    import re
    css = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    rules = dict(re.findall(r"\.(cmb-dmg(?:-\w+)?)\s*\{([^}]*)\}", css))
    assert "color:inherit" in rules["cmb-dmg"].replace(" ", "")
    for t in ("em", "therm", "kin", "exp"):
        decl = rules[f"cmb-dmg-{t}"].replace(" ", "")
        assert decl == f"--cmb-dmg:var(--dmg-{t});", decl
        assert re.search(rf"--dmg-{t}:#[0-9a-f]{{6}}", css)
    assert re.search(r"\.cmb-dmg::before\s*\{[^}]*background:var\(--cmb-dmg", css)
    # The filter chips' look lives on msite-dgf, which combat.js now sets.
    assert re.search(r"\.msite-dgf\s*\{[^}]*background:none", css)
    # Two damage types / two grade chips wrap instead of being clipped.
    assert re.search(r"\.cmb-hero \.msite-fact-v\s*\{\s*white-space:normal", css)
