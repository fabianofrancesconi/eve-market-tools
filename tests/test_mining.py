"""
Tests for the Mining tab.

  * ``mining.ingest`` — the ledger only grows, the first snapshot is an untimed
    baseline, stale snapshots are ignored, and deltas across a long gap count
    toward totals without being timed.
  * ``mining.build_sessions`` / ``mining.summarize`` — sessions split on idle
    gaps, time is split across resources by m³, coverage, alts overlapping in
    wall-clock time, the date range, and the "potential ISK/h" ranking.
  * ``sso_core.fetch_mining_ledger`` — pagination plus the cache headers.
  * the ``lp-web.py`` glue — polling respects ESI's Expires and the scope,
    persists the ledger + state, and ``do_mining_summary`` puts it together.
  * frontend wiring — tab, route and script are shipped.
"""
import importlib.util
from pathlib import Path

import pytest

import mining
import sso_core

_spec = importlib.util.spec_from_file_location(
    "lp_web", Path(__file__).resolve().parent.parent / "lp-web.py")
lp_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lp_web)

VELD, SCORD, ICE = 1230, 1228, 16264          # Veldspar, Scordite, Blue Ice
SYS_A, SYS_B = 30000142, 30000144
T0 = 1_765_000_000.0                          # an arbitrary epoch


def _row(date, tid, qty, system=SYS_A):
    return {"date": date, "solar_system_id": system, "type_id": tid, "quantity": qty}


TYPES = {
    VELD: {"name": "Veldspar", "volume": 0.1, "kind": "ore"},
    SCORD: {"name": "Scordite", "volume": 0.15, "kind": "ore"},
    ICE: {"name": "Blue Ice", "volume": 1000.0, "kind": "ice"},
}
PRICES = {VELD: 10.0, SCORD: 20.0, ICE: 500_000.0}


# ── ingest ────────────────────────────────────────────────────────────────────

class TestIngest:
    def test_first_snapshot_is_an_untimed_baseline(self):
        led = mining.empty_ledger()
        changed, ticks = mining.ingest(led, 1, [_row("2026-12-01", VELD, 5000)], T0)
        assert (changed, ticks) == (1, 0)
        assert led["chars"]["1"]["rows"] == {f"2026-12-01|{SYS_A}|{VELD}": 5000}
        assert led["ticks"] == []

    def test_growth_within_window_is_a_timed_tick(self):
        led = mining.empty_ledger()
        mining.ingest(led, 1, [_row("2026-12-01", VELD, 5000)], T0)
        changed, ticks = mining.ingest(
            led, 1, [_row("2026-12-01", VELD, 7000), _row("2026-12-01", SCORD, 300)], T0 + 600)
        assert (changed, ticks) == (2, 2)
        veld = next(t for t in led["ticks"] if t["y"] == VELD)
        assert veld == {"c": 1, "t": T0 + 600, "w": T0, "d": "2026-12-01",
                        "s": SYS_A, "y": VELD, "u": 2000}

    def test_same_or_older_snapshot_is_ignored(self):
        led = mining.empty_ledger()
        mining.ingest(led, 1, [_row("2026-12-01", VELD, 5000)], T0)
        assert mining.ingest(led, 1, [_row("2026-12-01", VELD, 9000)], T0) == (0, 0)
        assert mining.ingest(led, 1, [_row("2026-12-01", VELD, 9000)], T0 - 5) == (0, 0)
        assert led["chars"]["1"]["rows"][f"2026-12-01|{SYS_A}|{VELD}"] == 5000

    def test_growth_after_long_gap_counts_but_is_not_timed(self):
        led = mining.empty_ledger()
        mining.ingest(led, 1, [_row("2026-12-01", VELD, 5000)], T0)
        changed, ticks = mining.ingest(led, 1, [_row("2026-12-01", VELD, 50_000)],
                                       T0 + mining.MAX_CONTIG_GAP + 1)
        assert (changed, ticks) == (1, 0)
        assert led["chars"]["1"]["rows"][f"2026-12-01|{SYS_A}|{VELD}"] == 50_000

    def test_rows_outlive_esi_retention(self):
        """ESI drops days older than 30; our copy must not shrink with it."""
        led = mining.empty_ledger()
        mining.ingest(led, 1, [_row("2026-11-01", VELD, 100), _row("2026-12-01", VELD, 5)], T0)
        mining.ingest(led, 1, [_row("2026-12-01", VELD, 5)], T0 + 600)
        assert f"2026-11-01|{SYS_A}|{VELD}" in led["chars"]["1"]["rows"]

    def test_quantity_never_decreases(self):
        led = mining.empty_ledger()
        mining.ingest(led, 1, [_row("2026-12-01", VELD, 5000)], T0)
        assert mining.ingest(led, 1, [_row("2026-12-01", VELD, 10)], T0 + 600) == (0, 0)
        assert led["chars"]["1"]["rows"][f"2026-12-01|{SYS_A}|{VELD}"] == 5000

    def test_malformed_rows_skipped(self):
        led = mining.empty_ledger()
        changed, _ = mining.ingest(led, 1, [{"date": "x"}, _row("2026-12-01", VELD, 1)], T0)
        assert changed == 1

    def test_normalize_handles_garbage(self):
        assert mining.normalize_ledger(None) == mining.empty_ledger()
        assert mining.normalize_ledger({"chars": []})["chars"] == {}


def test_classify():
    assert mining.classify({"group_id": 465, "group_name": "Ice"}) == "ice"
    assert mining.classify({"group_id": 711, "group_name": "Harvestable Cloud"}) == "gas"
    assert mining.classify({"group_id": 1884, "group_name": "Ubiquitous Moon Asteroids"}) == "moon"
    assert mining.classify({"group_id": 462, "group_name": "Veldspar"}) == "ore"
    assert mining.classify(None) == "ore"


# ── sessions + summary ────────────────────────────────────────────────────────

def _tick(c, t, tid, u, w=None, d="2026-12-01", s=SYS_A):
    return {"c": c, "t": t, "w": t - 600 if w is None else w, "d": d, "s": s, "y": tid, "u": u}


class TestSessions:
    def test_split_on_idle_gap(self):
        ticks = [_tick(1, T0, VELD, 1), _tick(1, T0 + 600, VELD, 1),
                 _tick(1, T0 + 600 + mining.SESSION_GAP + 1, VELD, 1)]
        ss = mining.build_sessions(ticks)
        assert len(ss) == 2
        assert len(ss[0]["ticks"]) == 2

    def test_duration_is_span_plus_half_first_window(self):
        ss = mining.build_sessions([_tick(1, T0, VELD, 1), _tick(1, T0 + 1500, VELD, 1)])
        assert len(ss) == 1
        assert ss[0]["start"] == T0 - 300
        assert ss[0]["hours"] == pytest.approx(1800 / 3600)

    def test_single_tick_session_has_nonzero_duration(self):
        ss = mining.build_sessions([_tick(1, T0, VELD, 1)])
        assert ss[0]["hours"] == pytest.approx(300 / 3600)

    def test_characters_never_share_a_session(self):
        ss = mining.build_sessions([_tick(1, T0, VELD, 1), _tick(2, T0, VELD, 1)])
        assert len(ss) == 2


def _ledger(rows_by_char, ticks):
    led = mining.empty_ledger()
    for cid, rows in rows_by_char.items():
        led["chars"][str(cid)] = {
            "rows": {mining.row_key(d, s, t): q for (d, s, t), q in rows.items()},
            "last_obs": T0}
    led["ticks"] = ticks
    return led


class TestSummarize:
    def test_totals_coverage_and_isk_per_hour(self):
        # 10k Veldspar total that day, 6k of it timed over one 1h session.
        ticks = [_tick(1, T0 + i * 600, VELD, 1000) for i in range(6)]
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 10_000}}, ticks)
        out = mining.summarize(led, TYPES, PRICES)
        tot = out["totals"]
        assert tot["isk"] == pytest.approx(100_000)
        assert tot["timed_isk"] == pytest.approx(60_000)
        assert tot["coverage"] == pytest.approx(0.6)
        hours = (5 * 600 + 300) / 3600
        assert tot["char_hours"] == pytest.approx(hours)
        assert tot["isk_per_hour"] == pytest.approx(60_000 / hours)
        assert out["types"][0]["isk_per_hour"] == pytest.approx(60_000 / hours)
        assert out["sessions"][0]["isk_per_hour"] == pytest.approx(60_000 / hours)

    def test_session_time_split_by_m3(self):
        # One session, equal m³ of two ores → each gets half the time.
        ticks = [_tick(1, T0, VELD, 1500), _tick(1, T0, SCORD, 1000),
                 _tick(1, T0 + 600, VELD, 1500), _tick(1, T0 + 600, SCORD, 1000)]
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 3000,
                           ("2026-12-01", SYS_A, SCORD): 2000}}, ticks)
        out = mining.summarize(led, TYPES, PRICES)
        by = {t["type_id"]: t for t in out["types"]}
        assert by[VELD]["hours"] == pytest.approx(by[SCORD]["hours"])
        assert by[VELD]["m3_per_hour"] == pytest.approx(by[SCORD]["m3_per_hour"])
        # Scordite is worth more per m³ → higher ISK/h at the same pace.
        assert by[SCORD]["isk_per_hour"] > by[VELD]["isk_per_hour"]

    def test_potential_uses_kind_rate(self):
        ticks = [_tick(1, T0, VELD, 3600), _tick(1, T0 + 600, VELD, 3600)]
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 7200,
                           ("2026-11-30", SYS_A, SCORD): 100}}, ticks)
        out = mining.summarize(led, TYPES, PRICES)
        by = {t["type_id"]: t for t in out["types"]}
        ore_rate = out["rate_by_kind"]["ore"]
        assert ore_rate == pytest.approx(720 / (900 / 3600))
        # Scordite was never timed, but at the ore pace it would earn:
        assert by[SCORD]["hours"] == 0
        assert by[SCORD]["potential_isk_per_hour"] == pytest.approx(ore_rate * 20.0 / 0.15)
        # Ice has its own pace; no ice timed → no potential for ice types.
        assert out["rate_by_kind"]["ice"] is None

    def test_alts_overlap_in_wall_clock(self):
        ticks = [_tick(1, T0, VELD, 100), _tick(1, T0 + 600, VELD, 100),
                 _tick(2, T0, VELD, 100), _tick(2, T0 + 600, VELD, 100)]
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 200},
                       2: {("2026-12-01", SYS_A, VELD): 200}}, ticks)
        tot = mining.summarize(led, TYPES, PRICES)["totals"]
        assert tot["char_hours"] == pytest.approx(2 * tot["wall_hours"])
        assert tot["isk_per_hour"] == pytest.approx(2 * tot["isk_per_char_hour"])

    def test_since_date_filters_rows_and_ticks(self):
        ticks = [_tick(1, T0, VELD, 100, d="2026-11-01"), _tick(1, T0 + 99_999, VELD, 100)]
        led = _ledger({1: {("2026-11-01", SYS_A, VELD): 100,
                           ("2026-12-01", SYS_A, VELD): 100}}, ticks)
        out = mining.summarize(led, TYPES, PRICES, since_date="2026-11-15")
        assert out["totals"]["m3"] == pytest.approx(10)
        assert out["totals"]["sessions"] == 1
        assert [d["date"] for d in out["daily"]] == ["2026-12-01"]

    def test_daily_split_by_kind_and_systems(self):
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 100,
                           ("2026-12-01", SYS_B, ICE): 2}}, [])
        out = mining.summarize(led, TYPES, PRICES, system_names={SYS_A: "Jita"})
        day = out["daily"][0]
        assert day["by_kind"]["ore"] == pytest.approx(1000)
        assert day["by_kind"]["ice"] == pytest.approx(1_000_000)
        assert out["systems"][0]["name"] == str(SYS_B)   # unnamed falls back to id
        assert out["systems"][1]["name"] == "Jita"
        assert out["totals"]["coverage"] == 0
        assert out["totals"]["isk_per_hour"] is None

    def test_unpriced_resource_is_zero_not_crash(self):
        led = _ledger({1: {("2026-12-01", SYS_A, 999): 10}}, [_tick(1, T0, 999, 10)])
        out = mining.summarize(led, {}, {})
        assert out["totals"]["isk"] == 0
        assert out["types"][0]["name"] == "999"


# ── time estimate for untimed mining ─────────────────────────────────────────

class TestTimeEstimate:
    def test_untimed_m3_converted_at_your_pace(self):
        # Timed: 720 m³ of Veldspar in 15 min → 2880 m³/h ore pace. Untimed:
        # 2880 m³ more → about one more hour.
        ticks = [_tick(1, T0, VELD, 3600), _tick(1, T0 + 600, VELD, 3600)]
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 7200 + 28800}}, ticks)
        tot = mining.summarize(led, TYPES, PRICES)["totals"]
        assert tot["est_hours"] == pytest.approx(1.0)
        assert tot["total_hours"] == pytest.approx(tot["wall_hours"] + 1.0)
        assert tot["unestimated_m3"] == 0

    def test_kind_without_timed_mining_is_unestimated(self):
        ticks = [_tick(1, T0, VELD, 3600)]
        led = _ledger({1: {("2026-12-01", SYS_A, VELD): 3600,
                           ("2026-12-01", SYS_A, ICE): 3}}, ticks)
        tot = mining.summarize(led, TYPES, PRICES)["totals"]
        assert tot["est_hours"] == 0
        assert tot["unestimated_m3"] == pytest.approx(3000)

    def test_pace_ignores_date_range(self):
        """Pace is your ship and skills, not the date range: an old-only timed
        session still prices the recent untimed mining."""
        ticks = [_tick(1, T0, VELD, 3600, d="2026-11-01"),
                 _tick(1, T0 + 600, VELD, 3600, d="2026-11-01")]
        led = _ledger({1: {("2026-11-01", SYS_A, VELD): 7200,
                           ("2026-12-01", SYS_A, VELD): 28800}}, ticks)
        out = mining.summarize(led, TYPES, PRICES, since_date="2026-11-15")
        assert out["totals"]["est_hours"] == pytest.approx(1.0)

    def test_pace_by_kind(self):
        ticks = [_tick(1, T0, VELD, 3600), _tick(1, T0, ICE, 1),
                 _tick(1, T0 + 600, VELD, 3600)]
        pace = mining.pace_by_kind(ticks, TYPES)
        assert pace["ore"] > 0 and pace["ice"] > 0 and pace["gas"] is None


# ── where it went: sold / on market / unsold ─────────────────────────────────

class TestPipeline:
    def _led(self):
        return _ledger({1: {("2026-12-01", SYS_A, VELD): 600},
                        2: {("2026-12-03", SYS_B, VELD): 400}}, [])

    def test_split_and_values(self):
        day = mining._day_start("2026-12-01")
        sales = {str(VELD): [{"ts": day + 10, "units": 300, "price": 12.0},
                             {"ts": day + 99, "units": 100, "price": 8.0}]}
        out = mining.pipeline(self._led(), TYPES, PRICES, sales, {str(VELD): 250})
        r = out["types"][0]
        assert (r["mined_units"], r["sold_units"], r["listed_units"], r["unsold_units"]) == \
               (1000, 400, 250, 350)
        assert r["sold_isk"] == pytest.approx(4400)
        assert r["avg_sale_price"] == pytest.approx(11.0)
        assert r["listed_isk"] == pytest.approx(2500)        # at current price 10
        assert r["unsold_isk"] == pytest.approx(3500)
        assert r["sold_share"] == pytest.approx(0.4)
        assert out["since"] == "2026-12-01"
        assert out["totals"]["sold_isk"] == pytest.approx(4400)

    def test_sales_before_first_mined_day_ignored(self):
        before = mining._day_start("2026-12-01") - 1
        sales = {str(VELD): [{"ts": before, "units": 999, "price": 12.0},
                             {"ts": None, "units": 5, "price": 12.0}]}
        r = mining.pipeline(self._led(), TYPES, PRICES, sales, {})["types"][0]
        assert r["sold_units"] == 0 and r["unsold_units"] == 1000

    def test_more_sold_than_mined_is_capped(self):
        day = mining._day_start("2026-12-01")
        sales = {str(VELD): [{"ts": day + 1, "units": 1500, "price": 10.0}]}
        r = mining.pipeline(self._led(), TYPES, PRICES, sales, {str(VELD): 100})["types"][0]
        assert (r["sold_units"], r["listed_units"], r["unsold_units"]) == (1000, 0, 0)
        assert r["extra_units"] == 600
        assert r["sold_isk"] == pytest.approx(10_000)         # mined share only

    def test_empty(self):
        out = mining.pipeline(mining.empty_ledger(), {}, {}, None, None)
        assert out["since"] is None and out["types"] == []
        assert all(v == 0 for v in out["totals"].values())
        assert out["holdings_known"] is False

    def test_unsold_split_into_transit_stored_other(self):
        day = mining._day_start("2026-12-01")
        sales = {str(VELD): [{"ts": day + 1, "units": 100, "price": 10.0}]}
        out = mining.pipeline(self._led(), TYPES, PRICES, sales, {str(VELD): 200},
                              {VELD: {"transit": 300, "stored": 250}})
        r = out["types"][0]
        assert (r["sold_units"], r["listed_units"], r["transit_units"],
                r["stored_units"], r["other_units"]) == (100, 200, 300, 250, 150)
        assert r["unsold_units"] == 700
        assert r["transit_isk"] == pytest.approx(3000)
        assert out["totals"]["stored_isk"] == pytest.approx(2500)
        assert out["holdings_known"] is True

    def test_holdings_capped_transit_before_stored(self):
        out = mining.pipeline(self._led(), TYPES, PRICES, {}, {str(VELD): 900},
                              {VELD: {"transit": 300, "stored": 500}})
        r = out["types"][0]
        assert (r["listed_units"], r["transit_units"], r["stored_units"],
                r["other_units"]) == (900, 100, 0, 0)
        assert r["extra_units"] == 700


    def test_killmail_loss_is_its_own_bucket(self):
        day = mining._day_start("2026-12-01")
        km = mining.slim_killmail({
            "killmail_id": 9, "killmail_time": "2026-12-04T10:00:00Z",
            "solar_system_id": SYS_A,
            "victim": {"character_id": 1, "ship_type_id": 17480, "items": [
                {"item_type_id": VELD, "flag": 134, "quantity_destroyed": 120},
                {"item_type_id": 3467, "flag": 5, "quantity_dropped": 1, "items": [
                    {"item_type_id": VELD, "flag": 5, "quantity_dropped": 80}]},
            ]}}, [1, 2])
        assert km["items"][str(VELD)] == {"destroyed": 120, "dropped": 80}
        sales = {str(VELD): [{"ts": day + 1, "units": 100, "price": 10.0}]}
        out = mining.pipeline(self._led(), TYPES, PRICES, sales, {str(VELD): 200},
                              {VELD: {"transit": 0, "stored": 250}}, [km])
        r = out["types"][0]
        assert (r["sold_units"], r["listed_units"], r["lost_units"], r["stored_units"],
                r["other_units"]) == (100, 200, 200, 250, 250)
        assert r["unsold_units"] == 500                 # lost isn't unsold
        assert r["to_sell_units"] == 450               # listed + what's in assets
        assert out["totals"]["lost_isk"] == pytest.approx(2000)
        assert out["kills"] == [{"id": 9, "t": "2026-12-04T10:00:00Z", "isk": 2000.0,
                                 "units": 200, "sys": SYS_A, "ship": 17480, "cid": 1,
                                 "ship_isk": None, "total_isk": None}]
        assert out["losses_known"] is True

    def test_killmail_of_someone_else_or_before_mining_ignored(self):
        assert mining.slim_killmail({"victim": {"character_id": 77}}, [1]) is None
        km = mining.slim_killmail({"killmail_id": 1, "killmail_time": "2026-11-20T00:00:00Z",
                                   "victim": {"character_id": 1, "items": [
                                       {"item_type_id": VELD, "quantity_destroyed": 50}]}}, [1])
        r = mining.pipeline(self._led(), TYPES, PRICES, {}, {}, None, [km])["types"][0]
        assert r["lost_units"] == 0 and r["unsold_units"] == 1000
        assert r["to_sell_units"] == 1000               # no assets: unsold counts

    def test_lost_capped_after_sold_and_listed(self):
        km = {"id": 3, "t": "2026-12-05T00:00:00Z", "ts": mining._day_start("2026-12-05"),
              "items": {str(VELD): {"destroyed": 5000, "dropped": 0}}}
        r = mining.pipeline(self._led(), TYPES, PRICES, {}, {str(VELD): 900},
                            {VELD: {"transit": 0, "stored": 0}}, [km])["types"][0]
        assert (r["listed_units"], r["lost_units"], r["other_units"]) == (900, 100, 0)
        assert r["extra_units"] == 4900

# ── assets: in transit vs stored, and where ─────────────────────────────────

STATION, STRUCT, SHIP_T = 60003760, 1_035_466_617_946, 17480   # Jita 4-4, an Upwell, Procurer

def _assets():
    return [
        # docked Procurer in Jita with ore in its ore hold
        {"item_id": 1, "type_id": SHIP_T, "quantity": 1, "location_id": STATION,
         "location_type": "station", "location_flag": "Hangar"},
        {"item_id": 2, "type_id": VELD, "quantity": 500, "location_id": 1,
         "location_type": "item", "location_flag": "SpecializedOreHold"},
        # undocked Procurer in space with Scordite in cargo
        {"item_id": 3, "type_id": SHIP_T, "quantity": 1, "location_id": SYS_A,
         "location_type": "solar_system", "location_flag": "Hangar"},
        {"item_id": 4, "type_id": SCORD, "quantity": 80, "location_id": 3,
         "location_type": "item", "location_flag": "Cargo"},
        # Veldspar in a container in a structure hangar
        {"item_id": 5, "type_id": 3297, "quantity": 1, "location_id": STRUCT,
         "location_type": "item", "location_flag": "Hangar"},
        {"item_id": 6, "type_id": VELD, "quantity": 1000, "location_id": 5,
         "location_type": "item", "location_flag": "Unlocked"},
        # loose in the Jita hangar
        {"item_id": 7, "type_id": VELD, "quantity": 40, "location_id": STATION,
         "location_type": "station", "location_flag": "Hangar"},
        # not a mined type
        {"item_id": 8, "type_id": 34, "quantity": 9, "location_id": STATION,
         "location_type": "station", "location_flag": "Hangar"},
    ]


class TestHoldings:
    def test_classification(self):
        hs = {h["units"]: h for h in mining.holdings_from_assets(_assets(), {VELD, SCORD}, 7)}
        assert set(hs) == {500, 80, 1000, 40}
        assert hs[500]["in_ship"] and not hs[500]["undocked"] and hs[500]["loc_kind"] == "station"
        assert hs[500]["ship_item_id"] == 1 and hs[500]["ship_type_id"] == SHIP_T
        assert hs[80]["in_ship"] and hs[80]["undocked"] and hs[80]["loc_id"] == SYS_A
        assert not hs[1000]["in_ship"] and hs[1000]["loc_kind"] == "structure"
        assert hs[1000]["loc_id"] == STRUCT
        assert not hs[40]["in_ship"] and hs[40]["loc_kind"] == "station"

    def test_by_type(self):
        by = mining.holdings_by_type(mining.holdings_from_assets(_assets(), {VELD, SCORD}, 7))
        assert by[VELD] == {"transit": 500, "stored": 1040}
        assert by[SCORD] == {"transit": 80, "stored": 0}

    def test_locations_order_and_grouping(self):
        items = mining.holdings_from_assets(_assets(), {VELD, SCORD}, 7)
        rows = mining.locations(items, TYPES, PRICES)
        assert [r["key"] for r in rows] == ["ship:3", "ship:1", f"structure:{STRUCT}",
                                            f"station:{STATION}"]
        assert rows[0]["undocked"] and rows[0]["isk"] == pytest.approx(80 * 20.0)
        assert rows[3]["units"] == 40 and rows[3]["cids"] == [7]

    def test_cyclic_assets_do_not_hang(self):
        loop = [{"item_id": 1, "type_id": VELD, "quantity": 5, "location_id": 2,
                 "location_flag": "Cargo"},
                {"item_id": 2, "type_id": SHIP_T, "quantity": 1, "location_id": 1,
                 "location_flag": "Cargo"}]
        assert len(mining.holdings_from_assets(loop, {VELD}, 1)) == 1


# ── ESI fetch ─────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, body, headers=None, status=200):
        self._body, self.headers, self.status_code = body, headers or {}, status

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(response=self)


class _Session:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params))
        return self.pages[(params or {}).get("page", 1) - 1]


def test_mining_scope_requested():
    assert sso_core.MINING_SCOPE in sso_core.SCOPES


def test_fetch_mining_ledger_pages_and_headers():
    hdr = {"X-Pages": "2", "Last-Modified": "Sat, 12 Dec 2026 10:00:00 GMT",
           "Expires": "Sat, 12 Dec 2026 10:10:00 GMT"}
    sess = _Session([_Resp([_row("2026-12-12", VELD, 1)], hdr),
                     _Resp([_row("2026-12-11", VELD, 2)], {"X-Pages": "2"})])
    rows, lm, exp = sso_core.fetch_mining_ledger("tok", 7, sess)
    assert len(rows) == 2
    assert exp - lm == 600
    assert sess.calls[0][0].endswith("/characters/7/mining/")


# ── lp-web glue ───────────────────────────────────────────────────────────────

@pytest.fixture
def host(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(lp_web, "MINING_LEDGER_PATH", tmp_path / "ml.json")
    monkeypatch.setattr(lp_web, "MINING_STATE_PATH", tmp_path / "ms.json")
    monkeypatch.setattr(lp_web, "_MINING_NEXT_FETCH", {})
    monkeypatch.setattr(lp_web, "_MINING_HEALTH", {})
    monkeypatch.setattr(lp_web, "_access_token", lambda acct, cid=None: "tok")
    monkeypatch.setattr(lp_web, "MINING_LOSSES_PATH", tmp_path / "mloss.json")
    monkeypatch.setattr(lp_web, "_zkill_char_losses", lambda cid: [])
    acct = lp_web.Account(1)
    acct.characters = {
        1: {"character_id": 1, "name": "Miner", "scopes": [sso_core.MINING_SCOPE],
            "refresh_token": "x"},
        2: {"character_id": 2, "name": "Old Login", "scopes": [], "refresh_token": "x"},
    }
    acct.active_char_id = 1
    lp_web._REQUEST.account = acct
    feed = {"rows": [], "lm": T0, "exp": None, "calls": []}

    def fake_fetch(token, cid, session):
        feed["calls"].append(cid)
        return list(feed["rows"]), feed["lm"], feed["exp"]

    monkeypatch.setattr(lp_web.sso_core, "fetch_mining_ledger", fake_fetch)
    yield acct, feed
    lp_web._REQUEST.account = None


def test_poll_records_and_times_mining(host):
    acct, feed = host
    feed["rows"] = [_row("2026-12-01", VELD, 100)]
    lp_web._poll_mining_char(acct, 1, force=True)
    feed["rows"], feed["lm"] = [_row("2026-12-01", VELD, 400)], T0 + 600
    assert lp_web._poll_mining_char(acct, 1, force=True) == 1
    led = lp_web._load_mining_ledger(acct)
    assert led["ticks"][0]["u"] == 300
    assert led["chars"]["1"]["name"] == "Miner"
    assert led["chars"]["1"]["last_obs"] == T0 + 600


def test_idle_snapshots_advance_state_without_rewriting_ledger(host):
    """Nothing mined → only the small state blob moves, and the next mining
    delta is still timed against the latest (idle) snapshot."""
    acct, feed = host
    feed["rows"] = [_row("2026-12-01", VELD, 100)]
    lp_web._poll_mining_char(acct, 1, force=True)
    before = lp_web.MINING_LEDGER_PATH.read_text(encoding="utf-8")
    for i in range(1, 6):                       # an hour of idle snapshots
        feed["lm"] = T0 + i * 600
        lp_web._poll_mining_char(acct, 1, force=True)
    assert lp_web.MINING_LEDGER_PATH.read_text(encoding="utf-8") == before
    feed["rows"], feed["lm"] = [_row("2026-12-01", VELD, 300)], T0 + 6 * 600
    lp_web._poll_mining_char(acct, 1, force=True)
    assert len(lp_web._load_mining_ledger(acct)["ticks"]) == 1


def test_poll_respects_expires_and_scope(host):
    acct, feed = host
    import time
    feed["exp"] = time.time() + 500
    lp_web._poll_mining_account(acct)
    lp_web._poll_mining_account(acct)           # cache still fresh → no 2nd call
    assert feed["calls"] == [1]                 # char 2 lacks the scope


def test_poll_failure_is_recorded_not_raised(host, monkeypatch):
    acct, _ = host
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(lp_web.sso_core, "fetch_mining_ledger", boom)
    assert lp_web._poll_mining_char(acct, 1, force=True) == 0
    assert lp_web._MINING_HEALTH[1]["err"] == "ConnectionError"


def test_summary_endpoint(host, monkeypatch):
    acct, feed = host
    monkeypatch.setattr(lp_web.mining, "resolve_type_info", lambda ids, s, c: TYPES)
    monkeypatch.setattr(lp_web, "_mining_prices", lambda ids, st=None: PRICES)
    monkeypatch.setattr(lp_web, "_load_sell_ledger", lambda a: {
        str(VELD): [{"transaction_id": 1, "ts": T0 * 2, "units": 40, "price": 11.0}]})
    monkeypatch.setattr(lp_web, "_load_listed_units", lambda a: {str(VELD): 25})
    monkeypatch.setattr(lp_web, "_MINING_ASSETS", {})
    monkeypatch.setattr(lp_web, "fetch_history_volumes", lambda ids, *a, **k: {VELD: 70.0})
    monkeypatch.setattr(lp_web, "resolve_station_names",
                        lambda ids, *a, **k: {i: "Jita IV - Moon 4" for i in ids})
    monkeypatch.setattr(lp_web, "resolve_names", lambda ids, *a, **k: {i: "Procurer" for i in ids})
    monkeypatch.setattr(lp_web.sso_core, "fetch_assets", lambda tok, cid, s: (
        [a for a in _assets() if a["type_id"] != SCORD], T0, None))
    acct.characters[1]["scopes"] = [sso_core.MINING_SCOPE, "esi-assets.read_assets.v1"]
    monkeypatch.setattr(lp_web.arb_core, "resolve_system",
                        lambda sid, cache, s: {"name": "Jita"})
    import datetime as _dt
    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    feed["rows"] = [_row(today, VELD, 100)]
    out = lp_web.do_mining_summary({"days": ["7"]})
    assert out["days"] == "7"
    flow = out["pipeline"]["types"][0]
    # 100 mined: 40 sold, 25 listed, the remaining 35 found in the ore hold.
    assert (flow["sold_units"], flow["listed_units"], flow["transit_units"],
            flow["stored_units"], flow["other_units"]) == (40, 25, 35, 0, 0)
    assert flow["extra_units"] == 40 + 25 + 500 + 1040 - 100
    liq = out["market"][str(VELD)]
    assert liq["daily_volume"] == 70.0
    assert liq["stock_days"] == pytest.approx(60 / 70)     # 25 listed + 35 unsold
    places = {r["key"]: r for r in out["locations"]}
    assert places["ship:1"]["place"] == "Jita IV - Moon 4"
    assert places["ship:1"]["ship_name"] == "Procurer"
    assert places["ship:1"]["character_names"] == ["Miner"]
    st = {s["character_id"]: s for s in out["status"]}
    assert st[1]["assets"]["has_scope"] and st[2]["assets"] == {"has_scope": False}
    assert out["totals"]["isk"] == pytest.approx(1000)
    assert out["systems"][0]["name"] == "Jita"
    st = {s["character_id"]: s for s in out["status"]}
    assert st[1]["has_scope"] and not st[2]["has_scope"]


def test_assets_cached_until_expiry_and_failure_keeps_last_copy(host, monkeypatch):
    acct, _ = host
    import time, requests
    acct.characters[1]["scopes"].append("esi-assets.read_assets.v1")
    monkeypatch.setattr(lp_web, "_MINING_ASSETS", {})
    calls = []

    def ok(tok, cid, s):
        calls.append(cid)
        return _assets(), T0, time.time() + 3600
    monkeypatch.setattr(lp_web.sso_core, "fetch_assets", ok)
    lp_web._mining_assets(acct, 1)
    lp_web._mining_assets(acct, 1)
    assert calls == [1]
    lp_web._MINING_ASSETS[1]["expires"] = 0

    def boom(*a):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(lp_web.sso_core, "fetch_assets", boom)
    e = lp_web._mining_assets(acct, 1)
    assert e["err"] == "ConnectionError" and len(e["assets"]) == len(_assets())
    assert lp_web._mining_assets(acct, 2) is None          # no assets scope


def test_market_endpoint_adds_buy_book(monkeypatch):
    calls = []

    def book(tid, side, session, station_id=None, region_id=None):
        calls.append((tid, side, station_id))
        return [[10.0, 5, 1]] if side == "buy" else [[11.0, 7]]
    monkeypatch.setattr(lp_web, "require_account", lambda: object())
    monkeypatch.setattr(lp_web, "fetch_orderbook_jita", book)
    monkeypatch.setattr(lp_web, "fetch_history_series", lambda ids, *a, **k: {VELD: []})
    monkeypatch.setattr(lp_web, "fetch_history_volumes", lambda ids, *a, **k: {VELD: 1.0})
    out = lp_web.do_mining_market({"type_id": [str(VELD)], "station": ["60008494"]})
    assert out["sell_book"] == [[11.0, 7]] and out["buy_book"] == [[10.0, 5, 1]]
    assert (VELD, "buy", 60008494) in calls
    assert "/api/mining/market" in lp_web._GET_ROUTES


def test_liquidity_tradeability_is_relative_to_your_stock(monkeypatch):
    monkeypatch.setattr(lp_web, "fetch_history_volumes",
                        lambda ids, *a, **k: {VELD: 1_000_000.0, SCORD: 1_000_000.0, ICE: None})
    flow = {"types": [{"type_id": VELD, "listed_units": 0, "unsold_units": 500_000},
                      {"type_id": SCORD, "listed_units": 0, "unsold_units": 50_000_000}]}
    out = lp_web._mining_liquidity({VELD, SCORD, ICE}, flow)
    # The market moves Veldspar's whole stock in a day → 100; Scordite's stock
    # is 50 days of volume → well below.
    assert out[str(VELD)]["tradeability"] == 100
    assert out[str(SCORD)]["tradeability"] < 80
    assert out[str(SCORD)]["stock_days"] == pytest.approx(50)
    assert out[str(ICE)] == {"daily_volume": None, "tradeability": None, "stock_days": None}


def test_liquidity_survives_history_failure(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(lp_web, "fetch_history_volumes", boom)
    assert lp_web._mining_liquidity({VELD}, None)[str(VELD)]["daily_volume"] is None


def test_since_date():
    now = 1_765_584_000.0   # 2025-12-13 00:00 UTC
    assert lp_web._mining_since_date(None, now) is None
    assert lp_web._mining_since_date(1, now) == "2025-12-13"
    assert lp_web._mining_since_date(7, now) == "2025-12-07"


def test_mining_prices_sell_with_buy_fallback(monkeypatch):
    monkeypatch.setattr(lp_web, "_MINING_PRICES", {})
    monkeypatch.setattr(lp_web, "fetch_prices", lambda ids, s, st: {
        VELD: {"sell_min": 12.0, "buy_max": 10.0},
        SCORD: {"sell_min": None, "buy_max": 18.0}})
    assert lp_web._mining_prices([VELD, SCORD]) == {VELD: 12.0, SCORD: 18.0}


# ── frontend wiring ───────────────────────────────────────────────────────────

def test_mining_tab_wired():
    html = lp_web.INDEX_HTML
    assert 'data-tab="mine"' in html
    assert 'id="mine-tablewrap"' in html
    assert "/static/js/mining.js" in html
    assert "/mining" in lp_web.TAB_ROUTES
    assert "/api/mining/summary" in lp_web._GET_ROUTES
    src = lp_web.FRONTEND_SOURCE
    assert "function mineOnEnterTab" in src
    assert "function _mineFlowHtml" in src
    assert 'id="mine-hub"' not in src                       # price toggle removed
    assert "function _mineSellRead" in src and "function mineOnCharData" in src
    assert "mineOnCharData()" in (Path(lp_web.__file__).parent / "static/js/char.js").read_text(encoding="utf-8")
    assert 'mine:"/mining"' in src


def test_losses_from_killmails_feed_the_flow(host, monkeypatch):
    acct, feed = host
    import requests
    led = _ledger({1: {("2026-12-01", SYS_A, VELD): 600}}, [])
    zk = {1: [(30, "h30"), (20, "h20"), (10, "h10")], 2: []}
    monkeypatch.setattr(lp_web, "_zkill_char_losses", lambda cid: zk[cid])
    mails = {
        30: {"killmail_id": 30, "killmail_time": "2026-12-05T12:00:00Z", "solar_system_id": SYS_A,
             "victim": {"character_id": 1, "ship_type_id": 17480,
                        "items": [{"item_type_id": VELD, "quantity_destroyed": 70,
                                   "quantity_dropped": 30}]}},
        20: {"killmail_id": 20, "killmail_time": "2026-11-01T00:00:00Z",   # before mining
             "victim": {"character_id": 1, "items": [{"item_type_id": VELD,
                                                      "quantity_destroyed": 999}]}},
    }
    fetched = []

    def fake_km(kid, h):
        fetched.append(kid)
        return mails[kid]
    monkeypatch.setattr(lp_web, "_fetch_killmail", fake_km)
    chars = list(acct.characters.values())
    losses, status = lp_web._mining_losses(acct, chars, led)
    assert fetched == [30, 20]                  # stops at the first pre-mining kill
    assert [k["id"] for k in losses] == [30]
    assert status[1] == {"checked": True, "err": None}
    flow = mining.pipeline(led, TYPES, PRICES, {}, {}, {VELD: {"transit": 0, "stored": 0}}, losses)
    assert flow["types"][0]["lost_units"] == 100
    # Cached: no second round of fetches within the TTL.
    lp_web._mining_losses(acct, chars, led)
    assert fetched == [30, 20]

    # Kills stored before ship values were kept pick them up on the next check.
    assert "ship_isk" not in losses[0]
    zk[1] = [(30, "h30", {"ship": 50_700_000.0, "total": 54_200_000.0}), (20, "h20", {})]
    st = lp_web._acct_kv_load(acct, "mining_losses", lp_web.MINING_LOSSES_PATH, None)
    st["chars"]["1"]["at"] = 0                  # past the TTL
    lp_web._acct_kv_save(acct, "mining_losses", lp_web.MINING_LOSSES_PATH, st)
    losses, _ = lp_web._mining_losses(acct, chars, led)
    assert fetched == [30, 20]                  # values come from the list: no refetch
    assert (losses[0]["ship_isk"], losses[0]["total_isk"]) == (50_700_000.0, 54_200_000.0)
    flow = mining.pipeline(led, TYPES, PRICES, {}, {}, {VELD: {"transit": 0, "stored": 0}}, losses)
    assert flow["kills"][0]["ship_isk"] == 50_700_000.0
    assert flow["totals"]["ships_lost_isk"] == 50_700_000.0

    # zKillboard down and nothing ever checked → unknown, not "no losses".
    monkeypatch.setattr(lp_web, "MINING_LOSSES_PATH", lp_web.MINING_LOSSES_PATH.with_name("x.json"))

    def boom(cid):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(lp_web, "_zkill_char_losses", boom)
    losses, status = lp_web._mining_losses(acct, chars, led)
    assert losses is None and status[1]["err"] == "ConnectionError"
