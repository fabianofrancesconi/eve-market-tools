"""Packaged-volume cargo math for the industry scan.

The scan's Cargo in/out columns (and the detail panel's Max-cargo sizing built
on them) must use ESI's *packaged* volume: a Nereus (type 650) packs into
20 000 m³, not its 240 000 m³ assembled footprint the SDE `types` table only
knows. Two pieces make that happen:

  * `lp_core.resolve_volumes` — fetches packaged_volume per type (fallback
    `volume`), persistently cached; now with a `workers` param so the scan can
    resolve thousands of types in parallel, and network failures leave the
    type uncached (retried next scan) instead of poisoning the cache.
  * `lp_core.overlay_packaged_volumes` — overlays those values on the SDE-only
    dict for the requested type_ids only, wired into `do_ind_scan`.
"""
import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from lp_core import overlay_packaged_volumes, resolve_volumes

_ROOT = Path(__file__).resolve().parent.parent


def _session(routes):
    """Stub session answering /universe/types/{id}/ from `routes`
    (type_id -> response dict, requests exception to raise, or a dict with
    "_json_raises" to make .json() blow up on an otherwise-200 body)."""
    def _get(url, headers=None, timeout=None):
        tid = int(url.rstrip("/").split("/")[-1])
        r = routes[tid]
        if isinstance(r, Exception):
            raise r
        resp = MagicMock()
        resp.status_code = r.get("_status", 200)
        if "_json_raises" in r:
            resp.json.side_effect = r["_json_raises"]
        else:
            resp.json.return_value = r
        return resp
    s = MagicMock()
    s.get.side_effect = _get
    return s


class TestResolveVolumes:
    def test_packaged_volume_wins_over_volume(self, tmp_path):
        # Nereus: ESI reports both; packaged (20 000) is the cargo number.
        routes = {650: {"packaged_volume": 20000.0, "volume": 240000.0}}
        cache = resolve_volumes([650], _session(routes), tmp_path)
        assert cache[650] == 20000.0
        on_disk = json.loads((tmp_path / "lp_volumes.json").read_text())
        assert on_disk["650"] == 20000.0

    def test_falls_back_to_plain_volume(self, tmp_path):
        routes = {34: {"volume": 0.05}}   # no packaged_volume key
        cache = resolve_volumes([34], _session(routes), tmp_path)
        assert cache[34] == 0.05

    def test_cached_types_are_not_refetched(self, tmp_path):
        (tmp_path / "lp_volumes.json").write_text(json.dumps({"34": 0.05}))
        s = _session({})   # any fetch would KeyError
        cache = resolve_volumes([34], s, tmp_path)
        assert cache[34] == 0.05
        s.get.assert_not_called()

    def test_non_200_caches_none(self, tmp_path):
        routes = {99: {"_status": 404}}
        cache = resolve_volumes([99], _session(routes), tmp_path)
        assert cache[99] is None
        on_disk = json.loads((tmp_path / "lp_volumes.json").read_text())
        assert on_disk["99"] is None

    def test_network_failure_left_uncached_and_retried(self, tmp_path):
        # A dropped connection must not stick: the type stays out of the cache
        # and the next call tries again.
        routes = {34: requests.ConnectionError("boom")}
        cache = resolve_volumes([34], _session(routes), tmp_path)
        assert 34 not in cache
        assert not (tmp_path / "lp_volumes.json").exists()
        cache = resolve_volumes([34], _session({34: {"volume": 0.05}}), tmp_path)
        assert cache[34] == 0.05

    def test_malformed_json_left_uncached_and_retried(self, tmp_path):
        # A 200 whose body won't parse must neither kill the scan (the scan
        # resolves thousands of types; one bad response can't abort it) nor
        # stick in the cache: the type stays out and is retried next call.
        routes = {34: {"_json_raises": ValueError("malformed")}}
        cache = resolve_volumes([34], _session(routes), tmp_path)
        assert 34 not in cache
        assert not (tmp_path / "lp_volumes.json").exists()
        cache = resolve_volumes([34], _session({34: {"volume": 0.05}}), tmp_path)
        assert cache[34] == 0.05

    def test_workers_fetch_in_parallel(self, tmp_path):
        # 16 uncached types, 8 workers: overlap is observable, so the scan
        # doesn't serialize thousands of one-type ESI calls.
        routes = {t: {"volume": float(t)} for t in range(1, 17)}
        live = {"n": 0, "max": 0}
        lock = threading.Lock()
        s = _session(routes)
        inner = s.get.side_effect

        def _counting(url, headers=None, timeout=None):
            with lock:
                live["n"] += 1
                live["max"] = max(live["max"], live["n"])
            try:
                time.sleep(0.05)
                return inner(url, headers=headers, timeout=timeout)
            finally:
                with lock:
                    live["n"] -= 1

        s.get.side_effect = _counting
        cache = resolve_volumes(range(1, 17), s, tmp_path, workers=8)
        assert all(cache[t] == float(t) for t in range(1, 17))
        assert live["max"] > 1, "workers=8 fetched strictly sequentially"

    def test_default_is_sequential(self, tmp_path):
        routes = {t: {"volume": float(t)} for t in range(1, 6)}
        live = {"n": 0, "max": 0}
        lock = threading.Lock()
        s = _session(routes)
        inner = s.get.side_effect

        def _counting(url, headers=None, timeout=None):
            with lock:
                live["n"] += 1
                live["max"] = max(live["max"], live["n"])
            try:
                return inner(url, headers=headers, timeout=timeout)
            finally:
                with lock:
                    live["n"] -= 1

        s.get.side_effect = _counting
        resolve_volumes(range(1, 6), s, tmp_path)   # no workers arg
        assert live["max"] == 1


class TestOverlayPackagedVolumes:
    def test_packaged_replaces_assembled(self):
        volumes = {650: 240000.0}   # SDE assembled footprint
        overlay_packaged_volumes(volumes, {650: 20000.0}, [650])
        assert volumes[650] == 20000.0

    def test_sde_value_kept_when_esi_unresolved(self):
        # ESI failed (None) or never answered: the SDE value must survive.
        volumes = {650: 240000.0, 34: 0.05}
        overlay_packaged_volumes(volumes, {650: None}, [650, 34])
        assert volumes[650] == 240000.0
        assert volumes[34] == 0.05

    def test_only_requested_ids_touched(self):
        # resolve_volumes returns the whole cache, which may hold types beyond
        # this scan's set — they must not leak into the scan's volumes dict.
        volumes = {650: 240000.0}
        overlay_packaged_volumes(volumes, {650: 20000.0, 999: 1.0}, [650])
        assert 999 not in volumes


class TestScanWiring:
    """Guard the do_ind_scan wiring at source level: the overlay must run
    before evaluate_industry, with parallel workers."""

    def _scan_body(self):
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        return src[src.index("def do_ind_scan("):src.index("def do_ind_liquidity(")]

    def test_overlay_wired_before_evaluation(self):
        body = self._scan_body()
        assert "resolve_volumes(type_ids, SESSION, CACHE_DIR, workers=" in body
        assert "overlay_packaged_volumes(volumes, pkg_vols, type_ids)" in body
        assert body.index("overlay_packaged_volumes") < body.index("evaluate_industry(")