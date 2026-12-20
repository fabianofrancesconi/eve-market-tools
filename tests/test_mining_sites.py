"""Mining location finder (mining_sites.py + the /api/mining/sites glue)."""
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
import mining_sites as ms  # noqa: E402

_spec = importlib.util.spec_from_file_location("lp_web_sites", _ROOT / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)

# A tiny map: Jita(0.95 Caldari) - A(0.5 Caldari, borders low) - L(0.3 low Caldari)
#             Jita - Ice(0.6, "Ahtulaima", on the Caldari ice list) - N(-0.6 null, Delve)
JITA, A, L, ICE, N, FAR = 30000142, 1, 2, 3, 4, 5
WORLD = {
    "systems": {
        JITA: {"n": "Jita", "r": 10, "s": 0.946, "f": 500001},
        A: {"n": "Alpha", "r": 10, "s": 0.52, "f": 500001},
        L: {"n": "Lowly", "r": 11, "s": 0.31, "f": 500001},
        ICE: {"n": "Ahtulaima", "r": 10, "s": 0.61, "f": 500001},
        N: {"n": "Nully", "r": 12, "s": -0.62, "f": None},
        FAR: {"n": "Faraway", "r": 10, "s": 0.9, "f": 500001},
    },
    "regions": {10: "The Forge", 11: "Black Rise", 12: "Delve"},
    "adj": {JITA: [A, ICE], A: [JITA, L], L: [A], ICE: [JITA, N], N: [ICE, FAR], FAR: [N]},
}
ALL = {"high", "low", "null"}


class TestSecurity:
    @pytest.mark.parametrize("true_sec,shown", [
        (0.946, 0.9), (0.45, 0.5), (0.449, 0.4), (0.03, 0.1), (0.0, 0.0), (-0.62, -0.6)])
    def test_display_sec(self, true_sec, shown):
        assert ms.display_sec(true_sec) == shown

    def test_space_bands(self):
        assert ms.space_of(0.45) == "high"
        assert ms.space_of(0.01) == "low"
        assert ms.space_of(0.0) == "null"


class TestGraph:
    def test_bfs_counts_jumps(self):
        d = ms.bfs(WORLD["adj"], JITA, 3)
        assert d == {JITA: 0, A: 1, ICE: 1, L: 2, N: 2, FAR: 3}

    def test_bfs_respects_limit_and_filter(self):
        assert FAR not in ms.bfs(WORLD["adj"], JITA, 2)
        hs = ms.bfs(WORLD["adj"], JITA, 5,
                    allow=lambda s: ms.space_of(WORLD["systems"][s]["s"]) == "high")
        assert FAR not in hs          # only reachable through null-sec
        assert L not in hs


class TestSpawnRules:
    def _names(self, res, source=None):
        return [r["name"] for r in res if source is None or r["source"] == source]

    def test_caldari_highsec_belts(self):
        sys_ = {"n": "X", "s": 0.95}
        assert self._names(ms.expected_resources(sys_, ms.CALDARI, "The Forge"), "belt") == \
            ["Veldspar", "Scordite"]                                  # 1.0–0.9: no Pyroxeres
        res = ms.expected_resources({"n": "X", "s": 0.62}, ms.CALDARI, "The Forge")
        assert self._names(res, "belt") == ["Veldspar", "Scordite", "Pyroxeres", "Plagioclase"]
        assert set(self._names(res, "rare")) == {"Omber", "Kernite"}

    def test_gallente_highsec_has_plagioclase_not_pyroxeres(self):
        res = ms.expected_resources({"n": "X", "s": 0.85}, ms.GALLENTE, "Sinq Laison")
        assert "Plagioclase" in self._names(res, "belt")
        assert "Pyroxeres" not in self._names(res)

    def test_border_05_gets_rare_border_ores(self):
        res = ms.expected_resources({"n": "X", "s": 0.5}, ms.CALDARI, "The Forge", borders_low=True)
        assert {"Mordunium", "Ducinium", "Eifyrium", "Ytirium"} <= set(self._names(res, "rare"))
        res = ms.expected_resources({"n": "X", "s": 0.5}, ms.CALDARI, "The Forge", borders_low=False)
        assert "Ducinium" not in self._names(res)

    def test_caldari_lowsec(self):
        res = ms.expected_resources({"n": "X", "s": 0.3}, ms.CALDARI, "Black Rise")
        assert self._names(res, "belt") == ["Kernite", "Pyroxeres"]
        assert "Gneiss" in self._names(res, "anomaly")
        assert "Mordunium" in self._names(res, "rare")
        res = ms.expected_resources({"n": "X", "s": 0.15}, ms.CALDARI, "Black Rise", fw=True)
        assert "Hedbergite" in self._names(res, "belt")
        assert "Mordunium" not in self._names(res)                    # not in FW space

    def test_nullsec_by_region_class(self):
        # Delve is class G: ≤0.0 Kernite, ≤-0.4 Pyroxeres, ≤-0.6 Bistot
        res = ms.expected_resources({"n": "X", "s": -0.62}, None, "Delve")
        assert self._names(res, "belt") == ["Kernite", "Pyroxeres", "Bistot"]
        res = ms.expected_resources({"n": "X", "s": -0.85}, None, "Pure Blind")   # J
        assert self._names(res, "belt") == ["Pyroxeres", "Bistot", "Mercoxit"]

    def test_ice_fields_from_the_list(self):
        res = ms.expected_resources({"n": "Ahtulaima", "s": 0.61}, ms.CALDARI, "The Forge")
        assert self._names(res, "ice") == ["White Glaze"]
        assert ms.ICE_QUARTER["Ahtulaima"] == ms.CALDARI
        assert not self._names(ms.expected_resources({"n": "Jita", "s": 0.95}, ms.CALDARI,
                                                     "The Forge"), "ice")

    def test_ice_lists_are_complete(self):
        assert {q: len(v.split()) for q, v in ms.ICE_SYSTEMS.items()} == \
            {ms.AMARR: 53, ms.CALDARI: 34, ms.GALLENTE: 41, ms.MINMATAR: 29}
        assert ms.ICE_QUARTER["Faspera"] == ms.AMARR                   # Ammatar list

    def test_region_quarter_fallback(self):
        systems = {1: {"r": 7, "f": 500004}, 2: {"r": 7, "f": 500004}, 3: {"r": 7, "f": 500006}}
        rq = ms.region_quarters(systems)
        assert ms.quarter_of(systems[3], rq) == ms.GALLENTE


class TestGas:
    """Known-space booster gas: Mykoserocin by region at any security,
    Cytoserocin in one empire region's low-sec and one null region per colour."""

    def _gas(self, sec, region):
        return {g["name"]: g for g in ms.expected_gas(sec, region)}

    def test_forge_highsec_has_amber_mykoserocin_only(self):
        assert set(self._gas(0.9, "The Forge")) == {"Amber Mykoserocin"}

    def test_forge_lowsec_adds_amber_cytoserocin(self):
        g = self._gas(0.3, "The Forge")
        assert set(g) == {"Amber Mykoserocin", "Amber Cytoserocin"}
        assert "hazard" not in g["Amber Cytoserocin"]           # low-sec clouds are stable

    def test_cytoserocin_needs_its_band(self):
        assert "Golden Cytoserocin" not in self._gas(0.7, "Lonetrek")   # high-sec: no
        assert "Golden Cytoserocin" in self._gas(0.4, "Lonetrek")
        assert set(self._gas(0.4, "Lonetrek")) >= {"Amber Mykoserocin", "Golden Mykoserocin"}

    def test_null_cytoserocin_is_flagged_unstable(self):
        g = self._gas(-0.4, "Delve")
        assert set(g) == {"Malachite Cytoserocin"}
        assert "explode" in g["Malachite Cytoserocin"]["hazard"]

    def test_region_without_gas(self):
        assert set(self._gas(0.6, "Kor-Azor")) == {"Lime Mykoserocin", "Malachite Mykoserocin"}
        assert self._gas(0.6, "Verge Vendor") == {}

    def test_every_gas_is_placed_and_priced(self):
        colours = {n.split()[0] for n in ms.GAS_IDS}
        assert colours == set(ms.MYKO_REGIONS) == set(ms.CYTO_LOW) == set(ms.CYTO_NULL)
        assert len(ms.GAS_IDS) == 16
        assert all(ms.resource_kind(n) == "gas" for n in ms.GAS_IDS)
        assert ms.resource_kind("White Glaze") == "ice" and ms.resource_kind("Kernite") == "ore"
        assert set(ms.GAS_IDS) <= set(ms.RESOURCE_IDS)

    def test_spawn_rules_include_gas(self):
        res = ms.expected_resources({"n": "Jita", "s": 0.95}, ms.CALDARI, "The Forge")
        gas = [r for r in res if r["source"] == "gas"]
        assert [r["name"] for r in gas] == ["Amber Mykoserocin"] and gas[0]["kind"] == "gas"

    def test_finder_lists_gas_but_never_picks_it_as_a_systems_default(self):
        rows, _ = ms.find_sites(WORLD, JITA, 0, ALL, isk_m3={"Amber Mykoserocin": 5000,
                                                              "Veldspar": 100},
                                pace={"ore": 10_000, "gas": 2_000})
        jita = rows[0]
        amber = next(r for r in jita["resources"] if r["name"] == "Amber Mykoserocin")
        assert amber["need"] == "gas" and amber["isk_h"] == pytest.approx(10e6)
        assert jita["best"] == "Veldspar"            # a probed-down site isn't the default
        rows, _ = ms.find_sites(WORLD, JITA, 3, ALL, resource="Amber Mykoserocin")
        assert {r["name"] for r in rows} == {"Jita", "Alpha", "Lowly", "Ahtulaima", "Faraway"}  # Forge + Black Rise
        assert rows[0]["best"] == "Amber Mykoserocin"
        rows, _ = ms.find_sites(WORLD, JITA, 3, ALL, resource="Malachite Cytoserocin")
        assert [r["name"] for r in rows] == ["Nully"]

    def test_mined_gas_marks_the_prediction(self):
        ev = ms.ledger_evidence([("2026-12-10", JITA, 28694, 400)],
                                {28694: {"name": "Amber Mykoserocin", "group_name": "Harvestable Cloud",
                                         "kind": "gas"}})
        rows, _ = ms.find_sites(WORLD, JITA, 0, ALL, resource="Amber Mykoserocin", evidence=ev)
        amber = [r for r in rows[0]["resources"] if r["name"] == "Amber Mykoserocin"]
        assert len(amber) == 1 and amber[0]["source"] == "gas" and amber[0]["mined"]["units"] == 400


# What the probe scanner puts on the clipboard (Ctrl+A, Ctrl+C): tab-separated.
SCAN_PASTE = "\n".join([
    "UQU-540\tCosmic Signature\tRelic Site\tForgotten Perimeter Gateway\t100.0%\t25.16 AU",
    "XTA-525\tCosmic Signature\tGas Site\tSmoking Nebula\t45.0%\t25.53 AU",
    "ABC-123\tCosmic Signature\t\t\t0.0%\t3.10 AU",
    "BED-188\tCosmic Anomaly\tCombat Site\tSalvage Research\t100.0%\t22.90 AU",
])


class TestScans:
    def test_nebulae_name_their_gas(self):
        assert ms.NEBULA_GAS["Smoking Nebula"] == "Golden Mykoserocin"
        assert ms.NEBULA_GAS["Diablo Nebula"] == "Amber Mykoserocin"
        assert ms.NEBULA_GAS["Bandit Nebula"] == "Amber Cytoserocin"
        assert ms.NEBULA_GAS["Polar Bear Nebula"] == "Viridian Cytoserocin"
        assert set(ms.NEBULA_GAS.values()) == set(ms.GAS_IDS)

    def test_parse_paste(self):
        r = ms.parse_probe_scan(SCAN_PASTE)
        assert r == {"sigs": 3, "unresolved": 1, "gas": [
            {"id": "XTA-525", "site": "Smoking Nebula", "gas": "Golden Mykoserocin"}]}

    def test_parse_rejects_non_scanner_text(self):
        assert ms.parse_probe_scan("hello\nworld") is None
        assert ms.parse_probe_scan("") is None

    def test_parse_unknown_gas_site(self):
        r = ms.parse_probe_scan("QQQ-111\tCosmic Signature\tGas Site\tSome New Nebula\t30.0%\t1 AU")
        assert r["gas"] == [{"id": "QQQ-111", "site": "Some New Nebula", "gas": None}]

    def test_record_verdicts(self):
        store = {}
        e = ms.record_scan(store, 7, ms.parse_probe_scan(SCAN_PASTE), 1000.0)
        assert e["verdict"] == "gas" and store["7"]["at"] == 1000.0
        no_gas = SCAN_PASTE.replace("Gas Site\tSmoking Nebula", "Data Site\tUnsecured Frontier")
        assert ms.record_scan(store, 7, ms.parse_probe_scan(no_gas), 2000.0)["verdict"] == "partial"
        resolved = no_gas.replace("ABC-123\tCosmic Signature\t\t", "ABC-123\tCosmic Signature\tWormhole\t")
        assert ms.record_scan(store, 7, ms.parse_probe_scan(resolved), 3000.0)["verdict"] == "none"
        e = ms.record_scan(store, 8, {"verdict": "gas", "gas": "Amber Mykoserocin"}, 3000.0)
        assert e["gas"] == [{"id": None, "site": None, "gas": "Amber Mykoserocin"}]
        assert ms.record_scan(store, 8, {"verdict": "none"}, 3100.0)["gas"] == []
        assert set(store) == {"7", "8"}                       # latest report per system

    def test_old_reports_are_dropped(self):
        store = {}
        ms.record_scan(store, 1, {"verdict": "none"}, 0.0)
        ms.record_scan(store, 2, {"verdict": "none"}, ms.SCAN_KEEP + 10)
        assert set(store) == {"2"}

    def test_rows_carry_gate_count(self):
        rows, _ = ms.find_sites(WORLD, JITA, 3, ALL)
        gates = {r["name"]: r["gates"] for r in rows}
        assert gates["Lowly"] == 1 and gates["Jita"] == 2


class TestEvidence:
    TYPES = {
        46689: {"name": "Concentrated Veldspar", "group_name": "Veldspar", "kind": "ore"},
        16265: {"name": "White Glaze", "group_name": "Ice", "kind": "ice"},
        34: {"name": "Tritanium", "kind": None},
    }

    def test_variants_fold_into_the_ore(self):
        ev = ms.ledger_evidence([("2026-12-01", A, 46689, 100), ("2026-12-03", A, 46689, 50),
                                 ("2026-12-13", ICE, 16265, 38), ("2026-12-13", A, 34, 9)],
                                self.TYPES)
        assert ev[A]["Veldspar"]["units"] == 150 and ev[A]["Veldspar"]["last"] == "2026-12-03"
        assert ev[ICE]["White Glaze"]["units"] == 38
        assert "Tritanium" not in ev[A]


class TestDanger:
    def test_quiet_high_sec_is_afk_safe(self):
        d = ms.danger(0.9)
        assert d["level"] == "afk" and "no recent kills" in d["reasons"]

    def test_gank_system(self):
        d = ms.danger(0.5, borders_low=True, miner_losses=6, kills_24h=10, hours_sampled=24)
        assert d["level"] in ("danger", "extreme")
        assert any("6 mining ships killed" in r for r in d["reasons"])

    def test_low_sec_floor(self):
        assert ms.danger(0.4)["level"] == "alert"
        assert ms.danger(0.1, miner_losses=3)["level"] in ("danger", "extreme")

    def test_null_with_losses_is_extreme(self):
        assert ms.danger(-0.5, miner_losses=4, kills_24h=20, jumps_per_hour=300)["level"] == "extreme"

    def test_monotonic_in_losses(self):
        scores = [ms.danger(0.7, miner_losses=n)["score"] for n in range(6)]
        assert scores == sorted(scores) and scores[-1] > scores[0]

    def test_partial_sampling_is_labelled(self):
        d = ms.danger(0.7, kills_24h=2, hours_sampled=5)
        assert any("5h sampled" in r for r in d["reasons"])


class TestSystemStats:
    def test_ingest_dedupes_and_aggregates(self):
        store, keep = {}, {A, L}
        now = 1_800_000_000
        assert ms.ingest_system_stats(store, "kills", [
            {"system_id": A, "ship_kills": 3, "pod_kills": 1},
            {"system_id": 999, "ship_kills": 5, "pod_kills": 0}], now, keep)
        assert not ms.ingest_system_stats(store, "kills", [], now, keep)      # same stamp
        ms.ingest_system_stats(store, "kills", [{"system_id": A, "ship_kills": 2}], now + 3600, keep)
        ms.ingest_system_stats(store, "jumps", [{"system_id": L, "ship_jumps": 40}], now, keep)
        ms.ingest_system_stats(store, "jumps", [{"system_id": L, "ship_jumps": 20}], now + 3600, keep)
        stats, hours = ms.system_stats(store, now + 3600)
        assert stats[A]["kills_24h"] == 5 and stats[A]["pods_24h"] == 1
        assert 999 not in stats
        assert stats[L]["jumps_per_hour"] == pytest.approx(30)
        assert hours == 2

    def test_prunes_after_a_week(self):
        store = {}
        t0 = 1_800_000_000
        ms.ingest_system_stats(store, "kills", [{"system_id": A, "ship_kills": 1}], t0, {A})
        ms.ingest_system_stats(store, "kills", [{"system_id": A, "ship_kills": 1}],
                               t0 + ms.WEEK_SECS + 7200, {A})
        assert len(store["kills"]) == 1 and len(store["kill_hours"]) == 1


class TestZkill:
    def test_url_and_slim(self):
        assert ms.zkill_url(("groupID", 463), 10000002) == \
            "https://zkillboard.com/api/losses/groupID/463/regionID/10000002/pastSeconds/604800/"
        slim = ms.slim_losses([{"killmail_id": 1, "solar_system_id": A, "killmail_time": "x",
                                "victim": {"ship_type_id": 17478},
                                "zkb": {"totalValue": 5.0, "npc": False}}, "junk"])
        assert slim == [{"id": 1, "sys": A, "t": "x", "ship": 17478, "isk": 5.0, "npc": False}]

    def test_losses_by_system(self):
        now = time.mktime(time.strptime("2026-12-13T12:00:00", "%Y-%m-%dT%H:%M:%S"))
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.localtime(now - 3600))
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.localtime(now - 10 * 86400))
        losses = {10: [{"id": 1, "sys": A, "t": stamp, "npc": False},
                       {"id": 2, "sys": A, "t": stamp, "npc": True},
                       {"id": 3, "sys": A, "t": old, "npc": False}],
                  11: [{"id": 1, "sys": A, "t": stamp, "npc": False}]}       # duplicate
        here, near, npc = ms.losses_by_system(losses, now, WORLD["adj"])
        assert here == {A: 1} and npc == {A: 1}
        assert near == {JITA: 1, L: 1}


class TestFinder:
    def test_ranks_by_isk_per_hour_and_filters(self):
        rows, _ = ms.find_sites(WORLD, JITA, 3, ALL, isk_m3={"White Glaze": 900, "Veldspar": 120,
                                                             "Pyroxeres": 300},
                                pace={"ore": 100_000, "ice": 40_000})
        names = [r["name"] for r in rows]
        assert names[0] == "Ahtulaima"               # 900 × 40k beats 300 × 100k
        assert rows[0]["best"] == "White Glaze" and rows[0]["isk_h"] == pytest.approx(36e6)
        assert set(names) == {"Jita", "Alpha", "Lowly", "Ahtulaima", "Nully", "Faraway"}

    def test_resource_filter_and_spaces(self):
        rows, _ = ms.find_sites(WORLD, JITA, 3, {"high"}, resource="White Glaze")
        assert [r["name"] for r in rows] == ["Ahtulaima"]
        rows, _ = ms.find_sites(WORLD, JITA, 3, {"low"})
        assert [r["name"] for r in rows] == ["Lowly"]

    def test_highsec_route_flag(self):
        rows, _ = ms.find_sites(WORLD, JITA, 3, {"high"})
        far = next(r for r in rows if r["name"] == "Faraway")
        assert far["jumps"] == 3 and far["hs_jumps"] is None        # only via null
        assert next(r for r in rows if r["name"] == "Alpha")["hs_jumps"] == 1

    def test_ledger_evidence_adds_unpredicted_resources(self):
        ev = {JITA: {"Fullerite-C50": {"units": 5, "last": "2026-12-10", "kind": "gas",
                                       "type_id": 30375}}}
        rows, _ = ms.find_sites(WORLD, JITA, 0, ALL, resource="Fullerite-C50", evidence=ev)
        assert rows[0]["resources"][-1]["source"] == "mined"

    def test_danger_inputs_flow_through(self):
        losses = ({A: 3}, {JITA: 3}, {})
        rows, _ = ms.find_sites(WORLD, JITA, 1, ALL, losses=losses,
                                stats={A: {"kills_24h": 4}}, hours_sampled=24)
        alpha = next(r for r in rows if r["name"] == "Alpha")
        assert alpha["miner_losses"] == 3 and alpha["border"] is True
        assert alpha["danger"]["score"] > next(r for r in rows if r["name"] == "Jita")["danger"]["score"]


class TestMapLoad:
    CSV = {
        "mapSolarSystems": [["regionID", "solarSystemID", "solarSystemName", "security", "factionID"],
                            ["10", "30000142", "Jita", "0.946", "500001"],
                            ["10", "30000144", "Perimeter", "0.95", "500001"],
                            ["11000001", "31000005", "J123", "-0.99", ""]],
        "mapRegions": [["regionID", "regionName"], ["10", "The Forge"]],
        "mapSolarSystemJumps": [["fromSolarSystemID", "toSolarSystemID"],
                                ["30000142", "30000144"], ["30000144", "30000142"],
                                ["30000144", "31000005"]],
    }

    def _stream(self, name):
        return iter(self.CSV[name])

    def test_build_skips_wormholes(self, tmp_path):
        m = ms.load_map(tmp_path, self._stream)
        assert set(m["systems"]) == {30000142, 30000144}
        assert m["adj"][30000144] == [30000142]
        assert m["systems"][30000142]["f"] == 500001

    def test_cached_until_stale(self, tmp_path):
        ms.load_map(tmp_path, self._stream)
        assert ms.load_map(tmp_path, lambda n: (_ for _ in ()).throw(AssertionError))["regions"]
        with pytest.raises(ValueError):
            ms.load_map(tmp_path, lambda n: iter(()), now=time.time() + ms.MAP_TTL + 1)


# ── glue ─────────────────────────────────────────────────────────────────────
class _Resp:
    def __init__(self, data, status=200, headers=None):
        self._d, self.status_code, self.headers = data, status, headers or {}

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def glue(monkeypatch, tmp_path):
    monkeypatch.setattr(lp_web.pg_store, "enabled", lambda: False)
    monkeypatch.setattr(lp_web, "MINING_SYSSTATS_PATH", tmp_path / "s.json")
    monkeypatch.setattr(lp_web, "MINING_ZKILL_PATH", tmp_path / "z.json")
    monkeypatch.setattr(lp_web, "MINING_LEDGER_PATH", tmp_path / "l.json")
    monkeypatch.setattr(lp_web, "MINING_STATE_PATH", tmp_path / "st.json")
    monkeypatch.setattr(lp_web, "MINING_SCANS_PATH", tmp_path / "scans.json")
    monkeypatch.setattr(lp_web, "_SITES", {
        "world": WORLD, "reach": frozenset(WORLD["systems"]), "fw": (time.time(), frozenset()),
        "stats": None, "zkill": None, "zkill_queue": [], "zkill_thread": None, "zkill_last": 0.0})
    monkeypatch.setattr(lp_web, "require_account", lambda: None)
    monkeypatch.setattr(lp_web, "_poll_mining_account", lambda *a, **k: None)
    monkeypatch.setattr(lp_web.mining, "resolve_type_info",
                        lambda ids, *a: {16265: {"name": "White Glaze", "volume": 1000.0,
                                                 "kind": "ice", "group_name": "Ice"},
                                         1230: {"name": "Veldspar", "volume": 0.1, "kind": "ore",
                                                "group_name": "Veldspar"}})
    monkeypatch.setattr(lp_web, "_mining_prices", lambda ids, *a: {16265: 800_000.0, 1230: 12.0})
    monkeypatch.setattr(lp_web, "fetch_history_series", lambda ids, *a, **k: {})
    monkeypatch.setattr(lp_web, "_mining_grades",
                        lambda fams, types: {f: [(t, f, "base")] for f, t in fams.items()})
    return tmp_path


def test_sites_endpoint(glue, monkeypatch):
    started = []
    monkeypatch.setattr(lp_web.threading, "Thread",
                        lambda **kw: type("T", (), {"start": lambda self: started.append(kw)})())
    out = lp_web.do_mining_sites({"resource": ["White Glaze"], "jumps": ["2"]})
    assert [r["name"] for r in out["rows"]] == ["Ahtulaima"]
    assert out["rows"][0]["isk_m3"] == pytest.approx(800)
    assert out["zkill"] == {"regions": 3, "pending": 3}           # all regions queued
    assert started and started[0]["name"] == "mining-zkill"
    assert {l["key"] for l in out["levels"]} == {"afk", "low", "alert", "danger", "extreme"}
    assert "/api/mining/sites" in lp_web._GET_ROUTES


def test_sites_endpoint_offers_gas(glue, monkeypatch):
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    out = lp_web.do_mining_sites({"jumps": ["1"]})
    kinds = {r["name"]: r["kind"] for r in out["resources"]}
    assert kinds["Amber Mykoserocin"] == "gas" and kinds["Vermillion Cytoserocin"] == "gas"
    assert "gas" in out["where"]
    out = lp_web.do_mining_sites({"resource": ["Amber Mykoserocin"], "jumps": ["1"]})
    assert {r["name"] for r in out["rows"]} == {"Jita", "Alpha", "Ahtulaima"}


def test_scan_endpoint_round_trip(glue, monkeypatch):
    monkeypatch.setattr(lp_web, "require_account", lambda: None)
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    out = lp_web.do_mining_scan({"system_id": [str(A)], "text": [SCAN_PASTE]})
    assert out["entry"]["verdict"] == "gas"
    assert out["entry"]["gas"][0]["gas"] == "Golden Mykoserocin"
    out = lp_web.do_mining_scan({"system_id": [str(L)], "verdict": ["none"],
                                 "resource": ["Amber Mykoserocin"]})
    assert out["entry"]["verdict"] == "none" and set(out["scans"]) == {str(A), str(L)}
    # The finder hands the reports to the page.
    assert set(lp_web.do_mining_sites({"jumps": ["2"]})["scans"]) == {str(A), str(L)}
    out = lp_web.do_mining_scan({"system_id": [str(L)], "verdict": ["clear"]})
    assert out["entry"] is None and set(out["scans"]) == {str(A)}
    assert "/api/mining/scan" in lp_web._POST_ROUTES


def test_scan_endpoint_rejects_bad_input(glue, monkeypatch):
    with pytest.raises(lp_web.LPError, match="Unknown system"):
        lp_web.do_mining_scan({"system_id": ["999"], "verdict": ["none"]})
    with pytest.raises(lp_web.LPError, match="Ctrl\\+A"):
        lp_web.do_mining_scan({"system_id": [str(A)], "text": ["not a scan"]})
    with pytest.raises(lp_web.LPError):
        lp_web.do_mining_scan({"system_id": [str(A)]})


def test_sites_endpoint_clamps_input(glue, monkeypatch):
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    out = lp_web.do_mining_sites({"jumps": ["99"], "space": ["bogus"]})
    assert out["jumps"] == ms.MAX_JUMPS and out["spaces"] == ["high", "low", "null"]
    out = lp_web.do_mining_sites({"jumps": ["x"]})
    assert out["jumps"] == 5


def test_zkill_worker_caches_and_backs_off(glue, monkeypatch):
    calls = []

    def get(url, headers=None, timeout=None):
        calls.append((url, headers))
        if "regionID/11/" in url:
            return _Resp({}, status=500)
        return _Resp([{"killmail_id": 9, "solar_system_id": A, "killmail_time": "t",
                       "victim": {"ship_type_id": 17478}, "zkb": {"npc": False}}])
    monkeypatch.setattr(lp_web.SESSION, "get", get)
    monkeypatch.setattr(lp_web, "MINING_ZKILL_SPACING", 0)
    lp_web._SITES["zkill_queue"] = [10, 11]
    lp_web._SITES["zkill_thread"] = object()
    lp_web._zkill_worker()
    cache = json.loads((glue / "z.json").read_text(encoding="utf-8"))
    assert len(cache["10"]["losses"]) == len(ms.ZKILL_FILTERS)
    assert cache["11"]["err"] is True and cache["11"]["losses"] == []
    assert "@" not in calls[0][1]["User-Agent"]                    # no personal contact
    assert lp_web._SITES["zkill_thread"] is None
    # a region in back-off is not refetched straight away, but is used
    have, pending = lp_web._zkill_losses([10])
    assert have[10] and pending == []


def test_system_stats_sampler(glue, monkeypatch):
    def get(url, headers=None, timeout=None):
        hdr = {"Last-Modified": "Sun, 13 Dec 2026 11:00:00 GMT"}
        if "system_kills" in url:
            return _Resp([{"system_id": A, "ship_kills": 2, "pod_kills": 1, "npc_kills": 40},
                          {"system_id": L, "ship_kills": 0, "pod_kills": 0, "npc_kills": 9}],
                         headers=hdr)
        return _Resp([{"system_id": A, "ship_jumps": 50}], headers=hdr)
    monkeypatch.setattr(lp_web.SESSION, "get", get)
    lp_web._sample_system_stats()
    saved = json.loads((glue / "s.json").read_text(encoding="utf-8"))
    assert list(saved["kills"].values()) == [{str(A): [2, 1, 40], str(L): [0, 0, 9]}]
    stats, hours = ms.system_stats(saved, 1_797_166_800 + 60)
    assert stats[A]["kills_24h"] == 2 and hours == 1
    assert stats[A]["npc_24h"] == 40 and stats[L]["npc_24h"] == 9 and stats[L]["kills_24h"] == 0
    # snapshots stored before NPC kills were kept still read
    old = {"kills": {"1797166800": {str(A): [3, 0]}}, "kill_hours": ["1797166800"]}
    assert ms.system_stats(old, 1_797_166_800 + 60)[0][A]["npc_24h"] == 0


def test_frontend_wiring():
    html = (_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "/static/js/mining_sites.js" in html
    js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    assert "function renderMineSites" in js and "/api/mining/sites" in js
    mining_js = (_ROOT / "static" / "js" / "mining.js").read_text(encoding="utf-8")
    assert '["sites","Locations"]' in mining_js
    assert "msiteApplyStored(s.mine_sites_view)" in (_ROOT / "static/js/init.js").read_text(encoding="utf-8")
    assert "mining_sites.py" in (_ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_danger_quick_filter_wiring():
    js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    assert 'class="msite-dg msite-dg-${l.key} msite-dgf' in js      # chips are buttons
    assert "msite-dg-all" in js and '"danger"' in js                # reset + saved
    assert "msite-maxdanger" not in js                              # old dropdown gone
    assert "v.maxDanger" in js                                      # old pref migrated


# ── what it takes / your fleet ──────────────────────────────────────────────
class TestRequirements:
    def test_need_of(self):
        assert ms.need_of("Kernite", "ore") == "ore"
        assert ms.need_of("Mercoxit", "ore") == "mercoxit"
        assert ms.need_of("White Glaze", "ice") == "ice"
        assert ms.need_of("Fullerite-C50", "gas") == "gas"
        assert ms.need_of("Zeolites", "moon") == "ore"

    @pytest.mark.parametrize("name,group,kinds", [
        ("Miner II", "Mining Laser", {"ore"}),
        ("Modulated Strip Miner II", "Frequency Mining Laser", {"ore"}),
        ("Strip Miner I", "Strip Miner", {"ore"}),
        ("Ice Harvester II", "Strip Miner", {"ice"}),
        ("Ice Mining Laser I", "Mining Laser", {"ice"}),
        ("Deep Core Mining Laser I", "Mining Laser", {"ore", "mercoxit"}),
        ("Modulated Deep Core Strip Miner II", "Frequency Mining Laser", {"ore", "mercoxit"}),
        ("Gas Cloud Scoop I", "Gas Cloud Scoops", {"gas"}),
        ("Gas Cloud Harvester I", "Gas Cloud Harvesters", {"gas"}),
        ("Mining Laser Upgrade II", "Mining Upgrade", set()),
    ])
    def test_module_mines(self, name, group, kinds):
        assert ms.module_mines({"name": name, "group_name": group}) == kinds

    def test_every_kind_has_guidance(self):
        assert set(ms.HOW_TO) == {"ore", "mercoxit", "ice", "gas"}
        assert "Venture can't mine ice" in ms.HOW_TO["ice"]["modules"]
        assert set(ms.WHERE) == {"belt", "anomaly", "rare", "ice", "gas", "mined"}
        assert "probe" in ms.WHERE["gas"].lower()
        # Sites aren't belts: say where to look in game and what "not listed" means.
        for k in ("anomaly", "rare"):
            assert "permanent asteroid belts" in ms.WHERE[k]
            assert "Resource Harvesting > Ore Sites" in ms.WHERE[k]
            assert "not up right now" in ms.WHERE[k]

    def test_find_sites_tags_need(self):
        rows, _ = ms.find_sites(WORLD, JITA, 1, ALL, resource="White Glaze")
        wg = next(x for x in rows[0]["resources"] if x["name"] == "White Glaze")
        assert wg["need"] == "ice"


STATION, STRUCT = 60003760, 1035466617946
FLEET_ASSETS = [
    # A Retriever docked in Jita with two ice harvesters and a drone
    {"item_id": 1, "type_id": 17478, "location_id": STATION, "location_type": "station",
     "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
    {"item_id": 2, "type_id": 16278, "location_id": 1, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 1},
    {"item_id": 3, "type_id": 16278, "location_id": 1, "location_type": "item",
     "location_flag": "HiSlot1", "quantity": 1},
    {"item_id": 4, "type_id": 2488, "location_id": 1, "location_type": "item",
     "location_flag": "DroneBay", "quantity": 1},
    # A Venture being flown in space, two miners
    {"item_id": 10, "type_id": 32880, "location_id": 30000144, "location_type": "solar_system",
     "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
    {"item_id": 11, "type_id": 483, "location_id": 10, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 1},
    {"item_id": 12, "type_id": 483, "location_id": 10, "location_type": "item",
     "location_flag": "HiSlot1", "quantity": 1},
    # A packaged Procurer in a container in a structure: nothing fitted
    {"item_id": 20, "type_id": 3465, "location_id": STRUCT, "location_type": "item",
     "location_flag": "Hangar", "quantity": 1},
    {"item_id": 21, "type_id": 17480, "location_id": 20, "location_type": "item",
     "location_flag": "Unlocked", "quantity": 1},
    # Not a mining hull
    {"item_id": 30, "type_id": 587, "location_id": STATION, "location_type": "station",
     "location_flag": "Hangar", "quantity": 1},
]


class TestFleet:
    def test_fleet_from_assets(self):
        ships = {s["type_id"]: s for s in ms.fleet_from_assets(FLEET_ASSETS, 7)}
        assert set(ships) == {17478, 32880, 17480}
        assert ships[17478]["modules"] == {16278: 2}                 # drone bay ignored
        assert ships[17478]["loc_kind"] == "station" and ships[17478]["loc_id"] == STATION
        assert ships[32880]["loc_kind"] == "space" and ships[32880]["loc_id"] == 30000144
        assert ships[17480]["loc_kind"] == "structure" and ships[17480]["loc_id"] == STRUCT
        assert ships[17480]["modules"] == {}
        assert ships[17478]["assembled"] and not ships[17480]["assembled"]    # packaged

    def test_fleet_glue(self, monkeypatch):
        acct = type("A", (), {"lock": __import__("threading").Lock(),
                              "characters": {7: {"character_id": 7, "name": "Ore Hauler"}}})()
        monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: {"assets": FLEET_ASSETS})
        monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
        asked = []

        def names(token, cid, ids, session):
            asked.append(set(ids))
            return {1: "Ice Queen"}
        monkeypatch.setattr(lp_web.sso_core, "fetch_asset_names", names)
        monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, *a: {
            16278: {"name": "Ice Harvester I", "group_name": "Strip Miner"},
            483: {"name": "Miner I", "group_name": "Mining Laser"}})
        monkeypatch.setattr(lp_web, "resolve_station_names",
                            lambda ids, *a, **k: {STATION: "Jita IV - Moon 4"})
        world = {"systems": {30000144: {"n": "Perimeter"}}}
        fleet, ok = lp_web._mining_fleet(acct, world)
        assert ok
        by = {s["hull"]: s for s in fleet}
        assert by["Retriever"]["can"] == ["ice"] and by["Retriever"]["place"] == "Jita IV - Moon 4"
        assert by["Retriever"]["modules"] == [{"name": "Ice Harvester I", "count": 2}]
        assert by["Venture"]["can"] == ["ore"] and by["Venture"]["undocked"] is True
        assert by["Venture"]["place"] == "Perimeter"
        assert by["Procurer"]["can"] == [] and by["Procurer"]["place"] == "a structure"
        assert fleet[-1]["hull"] == "Procurer"                       # unfitted last
        assert by["Retriever"]["name"] == "Ice Queen" and by["Venture"]["name"] is None
        assert asked == [{1, 10}]                                    # packaged Procurer not asked

    def test_fleet_without_assets(self, monkeypatch):
        acct = type("A", (), {"lock": __import__("threading").Lock(),
                              "characters": {7: {"character_id": 7, "name": "X"}}})()
        monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: None)
        assert lp_web._mining_fleet(acct, {"systems": {}}) == ([], False)


def test_sites_endpoint_sends_guidance(glue, monkeypatch):
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    out = lp_web.do_mining_sites({"jumps": ["1"]})
    assert out["how"] is ms.HOW_TO and out["where"] is ms.WHERE
    assert out["fleet"] == [] and out["fleet_known"] is False


def test_sites_endpoint_sends_pilots(glue, monkeypatch):
    """The "Route for" picker (Set destination) reads the account's characters
    from the sites response; a failure there must not break the finder."""
    acct = type("A", (), {"lock": __import__("threading").Lock(), "account_id": None,
                          "characters": {}})()
    monkeypatch.setattr(lp_web, "require_account", lambda: acct)
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    monkeypatch.setattr(lp_web, "_mining_fleet", lambda *a, **k: ([], False))
    pilots = [{"character_id": 1, "name": "Main", "scope_ok": True, "online": True}]
    monkeypatch.setattr(lp_web, "_pilots", lambda a: pilots)
    assert lp_web.do_mining_sites({"jumps": ["1"]})["pilots"] == pilots

    def boom(a):
        raise RuntimeError("esi down")
    monkeypatch.setattr(lp_web, "_pilots", boom)
    out = lp_web.do_mining_sites({"jumps": ["1"]})
    assert out["pilots"] == [] and out["rows"] is not None


def test_frontend_shows_where_and_needs():
    js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    for needle in ("function _msiteNeedHtml", "None of your ships is fitted for it",
                   "function _msiteBestShip", "Top pick", "function _msiteTopGrade"):
        assert needle in js


class TestShipNames:
    def test_cached_until_the_ships_change(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lp_web.sso_core, "fetch_asset_names",
                            lambda tok, cid, ids, s: calls.append(set(ids)) or {i: f"S{i}" for i in ids})
        entry = {}
        assert lp_web._mining_ship_names(entry, 7, "tok", [1, 2]) == {1: "S1", 2: "S2"}
        assert lp_web._mining_ship_names(entry, 7, "tok", [2, 1]) == {1: "S1", 2: "S2"}
        assert len(calls) == 1
        lp_web._mining_ship_names(entry, 7, "tok", [1, 2, 3])
        assert len(calls) == 2

    def test_failure_keeps_last_names(self, monkeypatch):
        import requests

        def boom(*a):
            raise requests.ConnectionError("down")
        monkeypatch.setattr(lp_web.sso_core, "fetch_asset_names", boom)
        entry = {"ship_names": {1: "Old"}, "ship_name_ids": frozenset({1})}
        assert lp_web._mining_ship_names(entry, 7, "tok", [1, 2]) == {1: "Old"}
        assert lp_web._mining_ship_names({}, 7, None, [1]) == {}        # no token: no call

    def test_fetch_asset_names(self):
        import sso_core

        class S:
            def __init__(self):
                self.posts = []

            def post(self, url, json=None, headers=None, timeout=None):
                self.posts.append((url, json))
                rows = [{"item_id": i, "name": "None" if i == 3 else f"N{i}"} for i in json]
                return type("R", (), {"raise_for_status": lambda self: None,
                                      "json": lambda self: rows})()
        s = S()
        out = sso_core.fetch_asset_names("tok", 7, [3, 1, 1, 2], s)
        assert out == {1: "N1", 2: "N2"}                               # "None" = unnamed
        assert s.posts == [(f"{sso_core.ESI}/characters/7/assets/names/", [1, 2, 3])]


# ── yields, grades, best ship ───────────────────────────────────────────────
MODS = {
    483: {"name": "Miner I", "group_name": "Mining Laser", "miningAmount": 10.0, "duration": 15000.0},
    90: {"name": "EP-S Gaussian Scoped Mining Laser", "group_name": "Mining Laser",
         "miningAmount": 13.0, "duration": 15000.0},
    25266: {"name": "Gas Cloud Scoop I", "group_name": "Gas Cloud Scoops",
            "miningAmount": 10.0, "duration": 30000.0},
    16278: {"name": "Ice Harvester I", "group_name": "Strip Miner",
            "miningAmount": 1000.0, "duration": 240000.0},
}
VENTURE = {"miningAmountMultiplier": 2.0, "shipRoleBonusGasHarvestingYield": 100.0}
RETRIEVER = {"shipRoleBonusOreMiningYield": 10.0, "shipRoleBonusIceHarvestingDuration": -12.5}


class TestYield:
    def test_venture_lasers_get_the_role_bonus(self):
        # 2 × 10 m³ / 15 s × 3600 × 2 (role bonus) = 9,600 m³/h
        assert ms.ship_yield({483: 2}, MODS, VENTURE, "ore") == pytest.approx(9600)
        assert ms.ship_yield({90: 2}, MODS, VENTURE, "ore") == pytest.approx(12480)

    def test_gas_and_ice(self):
        assert ms.ship_yield({25266: 2}, MODS, VENTURE, "gas") == pytest.approx(4800)
        # ice: 1000 m³ / (240 s × 0.875) × 3600 × 2
        assert ms.ship_yield({16278: 2}, MODS, RETRIEVER, "ice") == pytest.approx(34285.714, rel=1e-4)

    def test_wrong_modules_mine_nothing(self):
        assert ms.ship_yield({25266: 2}, MODS, VENTURE, "ore") is None
        assert ms.ship_yield({483: 2}, MODS, VENTURE, "mercoxit") is None
        assert ms.ship_yield({}, MODS, VENTURE, "ore") is None


class TestPlaces:
    IDX = {"Jita": 1, "Jouvulen": 2, "Old Man Star": 3, "Old": 4}

    @pytest.mark.parametrize("place,sid", [
        ("Jita IV - Moon 4 - Caldari Navy Assembly Plant", 1),
        ("Jouvulen III - Science and Trade Institute School", 2),
        ("Old Man Star VI - Moon 1 - Something", 3),          # longest prefix wins
        ("a structure", None), ("", None)])
    def test_system_of_place(self, place, sid):
        assert ms.system_of_place(place, self.IDX) == sid


class TestGrades:
    @pytest.mark.parametrize("name,grade", [
        ("Kernite", "base"), ("Kernite II-Grade", "II"), ("Kernite IV-Grade", "IV"),
        ("Compressed Kernite III-Grade", None), ("Batch Compressed Kernite", None),
        ("Lyavite", None), ("Pyroxeres 0-Grade", "0"), ("White Glaze IV-Grade", "IV")])
    def test_grade_of(self, name, grade):
        fam = name.replace("Compressed ", "").replace("Batch ", "").split(" ")[0]
        fam = "White Glaze" if "Glaze" in name else fam
        assert ms.grade_of(fam if grade or "Compressed" in name else "Kernite", name) == grade

    def test_sort(self):
        assert sorted(["IV", "base", "0", "II", "III"], key=ms.grade_sort_key) == \
            ["0", "base", "II", "III", "IV"]

    def test_moon_only_grade(self):
        # Ore IV-Grade only comes from moon-drill fields; ice IV-Grade is in ice fields.
        assert ms.moon_only_grade("Kernite", "IV") and ms.moon_only_grade("Dark Ochre", "IV")
        assert not ms.moon_only_grade("Kernite", "III")
        assert not ms.moon_only_grade("White Glaze", "IV")

    def test_sites_endpoint_flags_moon_grades(self, glue, monkeypatch):
        # IV-Grade ore stays on the page (its price is still worth seeing) but
        # is flagged moon-only, unless the ledger shows it was mined.
        monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
        monkeypatch.setattr(lp_web, "_mining_grades", lambda fams, types: {
            "Veldspar": [(1230, "Veldspar", "base"), (46689, "Veldspar IV-Grade", "IV")],
            "White Glaze": [(16265, "White Glaze", "base"), (17976, "White Glaze IV-Grade", "IV")]})
        out = lp_web.do_mining_sites({"jumps": ["2"]})
        assert [(g["grade"], g["moon_only"]) for g in out["grades"]["Veldspar"]] == \
            [("base", False), ("IV", True)]
        assert [(g["grade"], g["moon_only"]) for g in out["grades"]["White Glaze"]] == \
            [("base", False), ("IV", False)]
        monkeypatch.setattr(lp_web.mining, "type_ids_in", lambda ledger: {46689})
        out = lp_web.do_mining_sites({"jumps": ["2"]})
        assert [g["moon_only"] for g in out["grades"]["Veldspar"]] == [False, False]

    def test_grades_from_esi_groups(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp_web, "MINING_GRADES_PATH", tmp_path / "g.json")
        calls = []

        def get(url, headers=None, timeout=None):
            calls.append(url)
            return _Resp({"types": [20, 17452, 28410, 28620]})

        def post(url, json=None, headers=None, timeout=None):
            names = {20: "Kernite", 17452: "Kernite II-Grade", 28410: "Batch Compressed Kernite",
                     28620: "Lyavite"}
            return _Resp([{"id": i, "name": names[i]} for i in json])
        monkeypatch.setattr(lp_web.SESSION, "get", get)
        monkeypatch.setattr(lp_web.SESSION, "post", post)
        types = {20: {"group_id": 457}}
        out = lp_web._mining_grades({"Kernite": 20}, types)
        assert out == {"Kernite": [(20, "Kernite", "base"), (17452, "Kernite II-Grade", "II")]}
        lp_web._mining_grades({"Kernite": 20}, types)
        assert len(calls) == 1                                       # cached


class TestBestShip:
    def test_presence_and_best_ship(self):
        rows, _ = ms.find_sites(WORLD, JITA, 3, ALL, isk_m3={"White Glaze": 900})
        fam = ms.family_presence(rows)
        wg = fam["White Glaze"]
        assert wg["systems"] == 1 and wg["nearest"] == 1 and wg["sources"] == ["ice"]
        assert wg["nearest_name"] == "Ahtulaima" and wg["safest"]["name"] == "Ahtulaima"
        assert wg["places"] == [{"name": "Ahtulaima", "jumps": 1, "score": wg["safest"]["score"],
                                 "level": wg["safest"]["level"], "label": wg["safest"]["label"]}]
        assert wg["nearest_place"] == wg["places"][0]
        veld = fam["Veldspar"]["places"]
        assert [p["jumps"] for p in veld] == sorted(p["jumps"] for p in veld)
        assert fam["Veldspar"]["nearest_name"] == veld[0]["name"]
        assert fam["Veldspar"]["systems"] >= 3
        assert fam["Ducinium"]["sources"] == ["rare"]                # border 0.5 only
        fleet = [{"yield": {"ore": 9600}, "system_id": FAR},
                 {"yield": {"ore": 9600}, "system_id": JITA},          # same fit, nearer
                 {"yield": {"ore": 12480, "gas": 1}, "system_id": None},
                 {"yield": {"ice": 30000}, "system_id": JITA}]
        ms.attach_best_ships(rows, fleet, WORLD["adj"])
        jita = next(r for r in rows if r["name"] == "Jita")
        veld = next(x for x in jita["resources"] if x["name"] == "Veldspar")
        assert veld["ship"] == {"i": 2, "yield": 12480, "jumps": None} and veld["ships"] == 3
        ice = next(r for r in rows if r["name"] == "Ahtulaima")
        wg = next(x for x in ice["resources"] if x["name"] == "White Glaze")
        assert wg["ship"] == {"i": 3, "yield": 30000, "jumps": 1}

    def test_ties_go_to_the_nearer_ship(self):
        rows, _ = ms.find_sites(WORLD, JITA, 1, ALL)
        fleet = [{"yield": {"ore": 9600}, "system_id": FAR}, {"yield": {"ore": 9600}, "system_id": JITA}]
        ms.attach_best_ships(rows, fleet, WORLD["adj"])
        jita = next(r for r in rows if r["name"] == "Jita")
        assert jita["resources"][0]["ship"]["i"] == 1 and jita["resources"][0]["ship"]["jumps"] == 0


def test_fleet_reports_yield_and_system(monkeypatch):
    acct = type("A", (), {"lock": __import__("threading").Lock(),
                          "characters": {7: {"character_id": 7, "name": "Ore Hauler"}}})()
    monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: {"assets": FLEET_ASSETS})
    monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
    monkeypatch.setattr(lp_web.sso_core, "fetch_asset_names", lambda *a: {})
    monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, *a: {
        16278: {"name": "Ice Harvester I", "group_name": "Strip Miner"},
        483: {"name": "Miner I", "group_name": "Mining Laser"}})
    monkeypatch.setattr(lp_web, "_mining_dogma", lambda ids, modules=(): {
        16278: {"miningAmount": 1000.0, "duration": 240000.0},
        483: {"miningAmount": 10.0, "duration": 15000.0},
        17478: RETRIEVER, 32880: VENTURE})
    monkeypatch.setattr(lp_web, "resolve_station_names",
                        lambda ids, *a, **k: {STATION: "Jita IV - Moon 4 - Caldari Navy Assembly Plant"})
    world = {"systems": {30000142: {"n": "Jita"}, 30000144: {"n": "Perimeter"}}}
    fleet, _ = lp_web._mining_fleet(acct, world)
    by = {s["hull"]: s for s in fleet}
    assert by["Retriever"]["system_id"] == 30000142
    assert by["Retriever"]["yield"]["ice"] == pytest.approx(34285.714, rel=1e-4)
    assert by["Venture"]["system_id"] == 30000144 and by["Venture"]["yield"] == {"ore": 9600}
    assert by["Procurer"]["yield"] == {}


class TestTradedPrices:
    def test_weighted_average_and_thin(self, monkeypatch):
        day = lambda avg, vol: {"average": avg, "volume": vol}
        monkeypatch.setattr(lp_web, "fetch_history_series", lambda ids, *a, **k: {
            20: [day(999.0, 1)] * 20 + [day(500.0, 1_000_000), day(600.0, 1_000_000)],
            17452: [day(200.0, 10)] * 14,
        })
        monkeypatch.setattr(lp_web, "_mining_prices", lambda ids, *a: {46683: 300.0})
        out = lp_web._mining_traded_prices([20, 17452, 46683, 99])
        # last 14 days only: 12 × (999, 1) + (500, 1M) + (600, 1M)
        assert out[20]["price"] == pytest.approx((12 * 999 + 500e6 + 600e6) / (2e6 + 12))
        assert out[20]["thin"] is False and out[20]["basis"] == "traded"
        assert out[17452]["thin"] is True                                # 2,000 ISK/day
        assert out[46683] == {"price": 300.0, "units_per_day": 0, "basis": "listed", "thin": True}
        assert 99 not in out


def test_endpoint_grades_use_traded_prices(glue, monkeypatch):
    monkeypatch.setattr(lp_web, "_zkill_losses", lambda rids: ({}, []))
    monkeypatch.setattr(lp_web, "fetch_history_series", lambda ids, *a, **k: {
        16265: [{"average": 900_000.0, "volume": 100}] * 14})
    out = lp_web.do_mining_sites({"jumps": ["2"]})
    wg = out["grades"]["White Glaze"][0]
    assert wg["isk_m3"] == pytest.approx(900) and wg["basis"] == "traded"
    assert wg["volume"] == pytest.approx(1000)       # lets the page chart ISK/m³
    assert out["families"]["White Glaze"]["systems"] == 1


class TestFleetGaps:
    """A Retriever with ice harvesters read as "none of your ships is fitted":
    ships off the hull list, unknown yields and bad cached lookups must not
    hide a ship that is fitted for the job."""

    def test_unlisted_hull_with_mining_module_counts(self):
        assets = [
            {"item_id": 1, "type_id": 99999, "location_id": STATION, "location_type": "station",
             "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
            {"item_id": 2, "type_id": 16278, "location_id": 1, "location_type": "item",
             "location_flag": "HiSlot0", "quantity": 1},
            # an unlisted hull with only a gun fitted is not a mining ship
            {"item_id": 3, "type_id": 88888, "location_id": STATION, "location_type": "station",
             "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
            {"item_id": 4, "type_id": 2873, "location_id": 3, "location_type": "item",
             "location_flag": "HiSlot0", "quantity": 1},
        ]
        assert ms.high_slot_types(assets) == {16278, 2873}
        ships = ms.fleet_from_assets(assets, 7, mining_modules={16278})
        assert [s["type_id"] for s in ships] == [99999]
        assert ships[0]["modules"] == {16278: 1}
        assert ms.fleet_from_assets(assets, 7) == []

    def test_new_ore_hulls_listed(self):
        for tid in (91174, 89240, 89647, 89648):
            assert tid in ms.MINING_HULLS

    def test_fitted_ship_without_known_yield_still_counts(self):
        adj = {1: [2], 2: [1]}
        fleet = [{"yield": {}, "can": ["ice"], "system_id": 1},
                 {"yield": {"ore": 9600.0}, "can": ["ore"], "system_id": 1}]
        rows = [{"system_id": 2, "resources": [{"name": "White Glaze", "need": "ice"},
                                               {"name": "Veldspar", "need": "ore"}]}]
        ms.attach_best_ships(rows, fleet, adj)
        ice, ore = rows[0]["resources"]
        assert ice["ship"] == {"i": 0, "yield": None, "jumps": 1} and ice["ships"] == 1
        assert ore["ship"]["i"] == 1 and ore["ships"] == 1

    def test_measured_yield_beats_unknown(self):
        fleet = [{"yield": {}, "can": ["ice"], "system_id": None},
                 {"yield": {"ice": 34000.0}, "can": ["ice"], "system_id": None}]
        rows = [{"system_id": 2, "resources": [{"name": "White Glaze", "need": "ice"}]}]
        ms.attach_best_ships(rows, fleet, {})
        assert rows[0]["resources"][0]["ship"]["i"] == 1
        assert rows[0]["resources"][0]["ships"] == 2

    def test_dogma_refetches_module_cached_without_stats(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp_web, "MINING_DOGMA_PATH", tmp_path / "d.json")
        lp_web.save_json(tmp_path / "d.json", {"16278": {}, "17478": {}})
        calls = []

        class R:
            status_code = 200

            def __init__(self, tid):
                self.tid = tid

            def json(self):
                return {"dogma_attributes": [{"attribute_id": 77, "value": 1000.0},
                                             {"attribute_id": 73, "value": 240000.0}]}

        monkeypatch.setattr(lp_web.SESSION, "get",
                            lambda url, **k: calls.append(url) or R(url))
        out = lp_web._mining_dogma({16278, 17478}, modules={16278})
        assert out[16278] == {"miningAmount": 1000.0, "duration": 240000.0}
        assert len(calls) == 1 and "/16278/" in calls[0]      # the hull's {} is kept

    def test_type_info_retries_failed_group(self, tmp_path, monkeypatch):
        import mining
        lp_web.save_json(tmp_path / "mining_types.json",
                         {"16278": {"name": "Ice Harvester I", "group_id": 464,
                                    "group_name": None, "volume": 25, "kind": "other"}})

        class R:
            status_code = 200

            def __init__(self, body):
                self.body = body

            def json(self):
                return self.body

        def get(url, **k):
            if "/groups/" in url:
                return R({"name": "Strip Miner"})
            return R({"name": "Ice Harvester I", "group_id": 464, "volume": 25})
        sess = type("S", (), {"get": staticmethod(get)})()
        info = mining.resolve_type_info({16278}, sess, tmp_path)
        assert info[16278]["group_name"] == "Strip Miner"
        assert ms.module_mines(info[16278]) == {"ice"}

    def test_type_info_does_not_cache_failed_group(self, tmp_path):
        import mining

        class R:
            def __init__(self, code, body):
                self.status_code, self.body = code, body

            def json(self):
                return self.body

        def get(url, **k):
            if "/groups/" in url:
                return R(503, {})
            return R(200, {"name": "Ice Harvester I", "group_id": 464, "volume": 25})
        sess = type("S", (), {"get": staticmethod(get)})()
        assert 16278 not in mining.resolve_type_info({16278}, sess, tmp_path)


def test_fleet_reports_fit_age(monkeypatch):
    acct = type("A", (), {"lock": __import__("threading").Lock(),
                          "characters": {7: {"character_id": 7, "name": "Ore Hauler"}}})()
    monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: {
        "assets": FLEET_ASSETS, "last_modified": 1000.0, "expires": 4600.0})
    monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: None)
    monkeypatch.setattr(lp_web, "_mining_ship_names", lambda *a: {})
    monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, *a: {
        16278: {"name": "Ice Harvester I", "group_name": "Strip Miner"},
        483: {"name": "Miner I", "group_name": "Mining Laser"}})
    monkeypatch.setattr(lp_web, "_mining_dogma", lambda ids, modules=(): {})
    monkeypatch.setattr(lp_web, "resolve_station_names", lambda *a, **k: {})
    ships, ok = lp_web._mining_fleet(acct, {"systems": {}, "name_index": {}})
    retr = next(s for s in ships if s["hull"] == "Retriever")
    assert retr["can"] == ["ice"] and retr["as_of"] == 1000.0 and retr["next"] == 4600.0


def test_frontend_shows_fit_age():
    js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    assert "function _msiteFitsAge" in js and "m³/h unknown" in js


def test_fitted_items_lists_every_fitted_hull():
    items = {f["item_id"]: f for f in ms.fitted_items(FLEET_ASSETS)}
    assert set(items) == {1, 10}                       # packaged Procurer has nothing fitted
    assert items[1]["hi"] == {16278: 2} and items[1]["location_type"] == "station"
    assert items[10]["hi"] == {483: 2} and items[10]["location_type"] == "solar_system"


def test_fleet_diag_reports_chars_and_fits(monkeypatch):
    acct = type("A", (), {"lock": __import__("threading").Lock(), "characters": {
        7: {"character_id": 7, "name": "Ore Hauler"}, 8: {"character_id": 8, "name": "Alt"}}})()
    monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: {
        "assets": FLEET_ASSETS, "last_modified": 1000.0, "expires": 4600.0, "err": None}
        if cid == 7 else None)
    monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: None)
    monkeypatch.setattr(lp_web, "_mining_ship_names", lambda *a: {})
    monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, *a: {
        16278: {"name": "Ice Harvester I", "group_name": "Strip Miner"},
        483: {"name": "Miner I", "group_name": "Mining Laser"},
        17478: {"name": "Retriever"}, 32880: {"name": "Venture"}})
    monkeypatch.setattr(lp_web, "_mining_dogma", lambda ids, modules=(): {})
    monkeypatch.setattr(lp_web, "resolve_station_names", lambda *a, **k: {})
    diag = {}
    lp_web._mining_fleet(acct, {"systems": {}, "name_index": {}}, diag)
    chars = {c["name"]: c for c in diag["chars"]}
    assert chars["Ore Hauler"]["status"] == "ok" and chars["Ore Hauler"]["items"] == len(FLEET_ASSETS)
    assert chars["Alt"]["status"] == "no assets permission"
    retr = next(f for f in diag["fitted"] if f["ship"] == "Retriever")
    assert retr["listed"] and retr["hi"] == [{"name": "Ice Harvester I", "type_id": 16278,
                                              "group": "Strip Miner", "count": 2,
                                              "mines": ["ice"]}]


def test_mining_mode_bar_matches_industry():
    """Mining's Tracker / Locations switch is a mode bar above the page, like
    Industry's, not a toggle inside the page header."""
    html = (_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="mine-modebar"' in html and 'class="mine-mode-btn' in html
    assert html.index('id="ind-modebar"') < html.index('id="mine-modebar"') < html.index("<main>")
    css = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert ":is(#ind-modebar .ind-mode-btn, #mine-modebar .mine-mode-btn)" in css
    mining_js = (_ROOT / "static" / "js" / "mining.js").read_text(encoding="utf-8")
    sites_js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    assert "function mineApplyMode" in mining_js and "_mineViewSeg" not in mining_js + sites_js
    assert "mineApplyMode()" in (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")


def test_location_tables_sit_in_card_scroll_wrap():
    """Both Mining Locations tables sit in .stats-table-wrap like every other
    Mining card: with no wrapper their sticky header pinned to the whole tab's
    scroll area and floated over the rows as you scrolled."""
    js = (_ROOT / "static" / "js" / "mining_sites.js").read_text(encoding="utf-8")
    for cls in ("msite-table", "msite-otable"):
        assert f'<div class="stats-table-wrap"><table class="ledger-table mine-table {cls}">' in js
    assert "mine-tablewrap-inner" not in js
    css = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert ".stats-table-wrap { overflow:auto;" in css


def test_danger_legend_clears_card_above():
    """The danger legend sits between two cards; with no top margin it
    touched the bottom of "Which ore pays best"."""
    css = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    rule = next(l for l in css.splitlines() if l.strip().startswith(".msite-legend {"))
    assert "margin:14px 0 0;" in rule


# ── the ship you're flying ──────────────────────────────────────────────────
# In space, ESI's assets list what's fitted to your ship (located at the hull's
# item id) but not the hull itself, so a gas Venture you're flying looked unfitted.
BORDAN = 30001371
FLOWN_ASSETS = [
    {"item_id": 501, "type_id": 25266, "location_id": 500, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 1},
    {"item_id": 502, "type_id": 25266, "location_id": 500, "location_type": "item",
     "location_flag": "HiSlot1", "quantity": 1},
    {"item_id": 503, "type_id": 17938, "location_id": 500, "location_type": "item",
     "location_flag": "HiSlot2", "quantity": 1},
    {"item_id": 504, "type_id": 34, "location_id": 500, "location_type": "item",
     "location_flag": "Cargo", "quantity": 100},
    # a docked Retriever, listed as usual
    {"item_id": 1, "type_id": 17478, "location_id": STATION, "location_type": "station",
     "location_flag": "Hangar", "quantity": 1, "is_singleton": True},
    {"item_id": 2, "type_id": 17482, "location_id": 1, "location_type": "item",
     "location_flag": "HiSlot0", "quantity": 1},
]
GAZOSA = {"item_id": 500, "type_id": 32880, "name": "Gazosa", "loc_id": BORDAN,
          "loc_kind": "space"}


class TestFlownShip:
    def test_orphan_fits(self):
        assert ms.orphan_fits(FLOWN_ASSETS) == {500: {25266: 2, 17938: 1}}
        assert ms.orphan_fits(FLEET_ASSETS) == {}

    def test_flown_ship_rebuilt_from_its_fit(self):
        ships = ms.fleet_from_assets(FLOWN_ASSETS, 7, {25266, 17482}, GAZOSA)
        g = next(s for s in ships if s["item_id"] == 500)
        assert g["type_id"] == 32880 and g["name"] == "Gazosa" and g["active"]
        assert g["loc_kind"] == "space" and g["loc_id"] == BORDAN
        assert g["modules"] == {25266: 2, 17938: 1}               # cargo isn't a fit
        # without knowing what you fly, it can't be put together
        assert [s["item_id"] for s in ms.fleet_from_assets(FLOWN_ASSETS, 7, {25266})] == [1]

    def test_flown_ship_in_assets_not_doubled(self):
        docked = {**GAZOSA, "item_id": 1, "type_id": 17478}
        ships = ms.fleet_from_assets(FLOWN_ASSETS, 7, {17482}, docked)
        assert [s["item_id"] for s in ships] == [1]

    def test_flown_non_mining_ship_skipped(self):
        assets = [{"item_id": 9, "type_id": 10631, "location_id": 8, "location_type": "item",
                   "location_flag": "HiSlot0", "quantity": 1}]
        kestrel = {**GAZOSA, "item_id": 8, "type_id": 602}
        assert ms.fleet_from_assets(assets, 7, set(), kestrel) == []

    def test_fleet_glue_finds_flown_gas_ship(self, monkeypatch):
        acct = type("A", (), {"lock": __import__("threading").Lock(), "characters": {
            7: {"character_id": 7, "name": "fr4nz",
                "scopes": [lp_web._SHIP_SCOPE, lp_web._LOCATION_SCOPE]}}})()
        monkeypatch.setattr(lp_web, "_MINING_ACTIVE", {})
        monkeypatch.setattr(lp_web, "_mining_assets", lambda a, cid: {
            "assets": FLOWN_ASSETS, "last_modified": 1.0, "expires": 2.0, "err": None})
        monkeypatch.setattr(lp_web, "_access_token", lambda a, cid: "tok")
        monkeypatch.setattr(lp_web.sso_core, "fetch_ship", lambda t, cid, s: {
            "ship_item_id": 500, "ship_type_id": 32880, "ship_name": "Gazosa"})
        monkeypatch.setattr(lp_web.sso_core, "fetch_location", lambda t, cid, s: {
            "solar_system_id": BORDAN})
        asked = []

        def names(token, cid, ids, session):
            asked.append(set(ids))
            return {1: "Ore et Labore"}
        monkeypatch.setattr(lp_web.sso_core, "fetch_asset_names", names)
        monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, *a: {
            25266: {"name": "Gas Cloud Scoop I", "group_name": "Gas Cloud Scoops"},
            17938: {"name": "Core Probe Launcher I", "group_name": "Scan Probe Launcher"},
            17482: {"name": "Strip Miner I", "group_name": "Strip Miner"},
            32880: {"name": "Venture"}, 17478: {"name": "Retriever"}})
        monkeypatch.setattr(lp_web, "_mining_dogma", lambda ids, modules=(): {
            25266: {"miningAmount": 10.0, "duration": 30000.0},
            17482: {"miningAmount": 540.0, "duration": 180000.0}})
        monkeypatch.setattr(lp_web, "resolve_station_names", lambda *a, **k: {})
        diag = {}
        fleet, ok = lp_web._mining_fleet(acct, {"systems": {BORDAN: {"n": "Bordan"}},
                                               "name_index": {}}, diag)
        g = next(s for s in fleet if s["hull"] == "Venture")
        assert g["name"] == "Gazosa" and g["can"] == ["gas"] and g["undocked"]
        assert g["place"] == "Bordan" and g["system_id"] == BORDAN
        assert g["yield"]["gas"] == pytest.approx(2 * 10 * 3600 / 30)
        assert asked == [{1}]                       # the flown hull isn't an asset to name
        flown = next(f for f in diag["fitted"] if f["ship"] == "Venture")
        assert "flying it" in flown["where"] and flown["hi"][1]["mines"] == ["gas"]

    def test_active_ship_needs_scopes_and_caches(self, monkeypatch):
        monkeypatch.setattr(lp_web, "_MINING_ACTIVE", {})
        calls = []

        def ship(t, cid, s):
            calls.append(cid)
            return {"ship_item_id": 500, "ship_type_id": 32880, "ship_name": "Gazosa"}
        monkeypatch.setattr(lp_web.sso_core, "fetch_ship", ship)
        monkeypatch.setattr(lp_web.sso_core, "fetch_location", lambda t, cid, s: {
            "solar_system_id": BORDAN, "station_id": STATION})
        char = {"character_id": 7, "scopes": [lp_web._SHIP_SCOPE, lp_web._LOCATION_SCOPE]}
        assert lp_web._mining_active_ship({"character_id": 7, "scopes": []}, "tok") is None
        assert lp_web._mining_active_ship(char, None) is None
        a = lp_web._mining_active_ship(char, "tok")
        assert a == {"item_id": 500, "type_id": 32880, "name": "Gazosa",
                     "loc_id": STATION, "loc_kind": "station"}
        assert lp_web._mining_active_ship(char, "tok") == a and calls == [7]
