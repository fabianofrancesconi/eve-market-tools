"""The Contracts tab must not stick on "wallet unknown" after a cold boot.

The craft list's affordability check runs on the wallet from the char-data
bundle. On page load the saved tab can restore while checkAuth's char-data
refresh is still in flight, so the first opportunities request went out
without a wallet and rendered "wallet unknown, affordability not checked" —
and nothing re-pulled when the data landed. Two guards fix that:

* loadOpportunities waits for the (already in-flight, deduped) char-data
  refresh when logged in but data hasn't arrived, so the first request
  carries the wallet (static check: the await is wired);
* contractsOnCharData — hooked into _doRefreshCharData — re-pulls when the
  figure the rendered list was built with no longer matches the current one
  and the Contracts tab is on screen (behavioural checks under node).
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_CONTRACTS_JS = (_ROOT / "static" / "js" / "contracts.js").read_text(encoding="utf-8")
_CHAR_JS = (_ROOT / "static" / "js" / "char.js").read_text(encoding="utf-8")


def _extract(name, src):
    """Brace-match `function <name>(...) { ... }` out of the given source.

    Naive count, so a brace inside a string or comment of the extracted
    function would skew the match. The functions under test keep their
    braces balanced, and a skew fails loudly (bad JS under node, or a
    missing assertion target) rather than passing silently — keep that
    invariant if you edit the JS.
    """
    header = "function " + name + "("
    start = src.find(header)
    assert start != -1, "could not find " + header + " in the source"
    depth, i = 0, src.index("{", start)
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1
    raise AssertionError("could not brace-match " + name)


def _run_repull(active_tab, opp, wallet_now):
    """Run contractsOnCharData under node with stubbed globals; return the
    number of times it re-pulled (1 = loadOpportunities called, 0 = no-op)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = "\n".join([
        "let repulls=0;",
        "const ACTIVE_TAB=%s;" % json.dumps(active_tab),
        "const CT={opp:%s};" % json.dumps(opp),
        "function indWallet(){ return %s; }" % json.dumps(wallet_now),
        "function loadOpportunities(){ repulls++; }",
        _extract("contractsOnCharData", _CONTRACTS_JS),
        "contractsOnCharData();",
        "process.stdout.write(String(repulls));",
    ])
    out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                         timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return int(out.stdout)


class TestRepullBehaviour:
    def test_wallet_lands_after_walletless_first_render(self):
        # The bug's slow path: first render had no wallet (char data still in
        # flight), char data arrives with one → re-pull so the list corrects.
        assert _run_repull("contracts", {"state": "ok", "wallet": None}, 5_000_000) == 1

    def test_wallet_changes_while_tab_open(self):
        # An SSE push or periodic refresh moved the wallet figure.
        assert _run_repull("contracts", {"state": "ok", "wallet": 1_000}, 2_000) == 1

    def test_wallet_lost_while_tab_open(self):
        # Wallet becomes unavailable (e.g. the character left the bundle):
        # the list must go back to affordability-unchecked, not keep a stale
        # filtered view.
        assert _run_repull("contracts", {"state": "ok", "wallet": 1_000}, None) == 1

    def test_unchanged_wallet_does_not_repull(self):
        # The 5-min refresh and heartbeat sweeps land here constantly; a
        # re-pull every time would churn the endpoint for nothing.
        assert _run_repull("contracts", {"state": "ok", "wallet": 1_000}, 1_000) == 0

    def test_both_wallets_absent_does_not_repull(self):
        assert _run_repull("contracts", {"state": "ok", "wallet": None}, None) == 0

    def test_other_tab_does_not_repull(self):
        assert _run_repull("ind", {"state": "ok", "wallet": 1_000}, 2_000) == 0

    def test_nothing_rendered_yet_does_not_repull(self):
        # CT.opp is null mid-first-load: the first load's own wait for char
        # data covers the boot race; the hook must not fire a second pull.
        assert _run_repull("contracts", None, 5_000_000) == 0

    def test_non_ok_states_do_not_repull(self):
        # login / no_scan / error renders show no wallet figure — changing
        # char data changes nothing on screen.
        for state in ("login", "no_scan", "error"):
            assert _run_repull("contracts", {"state": state}, 5_000_000) == 0


class TestBootRaceWait:
    def test_load_opportunities_waits_for_char_data(self):
        body = _extract("loadOpportunities", _CONTRACTS_JS)
        # Logged in but no char data yet → attach to the in-flight refresh
        # (deduped) before reading the wallet, so the first request carries it.
        assert "AUTH.loggedIn && !AUTH.data" in body
        assert "await refreshCharData()" in body

    def test_wait_failure_falls_through(self):
        # A failed char-data pull must not break the craft list: the wallet
        # is simply absent and the honest "wallet unknown" renders.
        body = _extract("loadOpportunities", _CONTRACTS_JS)
        assert "try{ await refreshCharData(); }catch" in body


class TestHookWiring:
    def test_char_data_refresh_calls_hook_guarded(self):
        assert 'typeof contractsOnCharData==="function"' in _CHAR_JS
        # …and inside the char-data refresh itself, not some other path.
        assert "contractsOnCharData" in _extract("_doRefreshCharData", _CHAR_JS)

    def test_hook_gates_on_tab_and_rendered_list(self):
        body = _extract("contractsOnCharData", _CONTRACTS_JS)
        assert 'ACTIVE_TAB!=="contracts"' in body
        assert "CT.opp.state!==\"ok\"" in body


class TestExtractHelper:
    def test_returns_the_whole_function_including_nested_blocks(self):
        # The depth counter must survive nested if/for/try blocks and stop at
        # the function's own closing brace — not an earlier one, not the next
        # function's.
        src = (
            "function target(a){\n"
            "  if(a){ for(;;){ b(); } }\n"
            "  try{ c(); }catch(e){ d(); }\n"
            "  return a;\n"
            "}\n"
            "function other(){ return 0; }\n"
        )
        body = _extract("target", src)
        assert body.startswith("function target(a){")
        assert body.endswith("}")
        assert "other" not in body
        assert body.count("{") == body.count("}")

    def test_missing_function_fails_loudly(self):
        with pytest.raises(AssertionError):
            _extract("nope", "function other(){ return 0; }")