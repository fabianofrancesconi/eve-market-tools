"""Frontend-wiring checks for the industry portfolio Summary. It lives inside the
Industry tab as a Planner/Summary mode toggle (not a standalone tab).
FRONTEND_SOURCE is index.html + all JS, so these assert it's placed, wired and
bundled without needing a browser."""
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
lp_web = importlib.import_module("lp-web")


def test_summary_is_an_industry_mode_not_a_tab():
    src = lp_web.FRONTEND_SOURCE
    # The Planner/Summary switch and its two views live in the Industry tablewrap.
    assert 'class="ind-mode-btn active" data-mode="planner"' in src
    assert 'data-mode="summary"' in src
    assert 'id="ind-planner-view"' in src
    assert 'id="ind-summary-view"' in src
    # Mode toggling is driven by indSetMode/indApplyMode.
    assert "function indSetMode" in src
    assert "function indApplyMode" in src
    # No standalone Summary tab remains (nav button / clean-URL / pane).
    assert 'data-tab="sum"' not in src
    assert 'sum:"/summary"' not in src
    assert 'id="sum-tablewrap"' not in src


def test_summary_backend_route_registered():
    # The data endpoint stays; there is no /summary shell route (it's reached
    # inside /industry now).
    assert "/api/ind/summary" in lp_web._GET_ROUTES
    assert "/summary" not in lp_web.TAB_ROUTES


def test_summary_module_bundled():
    src = lp_web.FRONTEND_SOURCE
    assert "/static/js/summary.js" in src
    assert "function renderSummary" in src
    assert "_sumFigures" in src   # the strip's portfolio-figures helper


def test_mode_button_renamed_to_tracker():
    src = lp_web.FRONTEND_SOURCE
    # The user-facing label is Tracker; the internal data-mode stays "summary"
    # so saved mode prefs keep resolving.
    assert ">Tracker<" in src
    assert 'data-mode="summary"' in src
    # A count badge rides on the Tracker button.
    assert 'id="ind-track-count"' in src


def test_tracked_build_cards_live_in_tracker():
    src = lp_web.FRONTEND_SOURCE
    # #ind-builds now sits inside the Tracker view, not the planner view.
    sum_view = src.index('id="ind-summary-view"')
    plan_view = src.index('id="ind-planner-view"')
    builds = src.index('id="ind-builds"')
    assert plan_view < sum_view < builds  # #ind-builds comes after the summary view opens
    # The mode toggle renders cards + count on entry.
    assert "_updateTrackCount" in src


def test_track_guards_against_duplicate_builds():
    src = lp_web.FRONTEND_SOURCE
    # trackThisBuild runs a duplicate guard before saving: exact (same bp + runs)
    # is a hard warning, same bp / different runs is a softer nudge. The premise is
    # one blueprint per player, so a build still ON the blueprint (planned/building)
    # counts as a clash — but a built/listed/sold batch frees the blueprint, so it
    # does NOT block tracking a fresh one.
    assert "_confirmTrackNotDuplicate" in src
    guard = src.index("function _confirmTrackNotDuplicate")
    body = src[guard:src.index("function trackThisBuild", guard)]
    assert "_isInProgressStage(_buildStage(b))" in body   # only planned/building clash
    assert 'stage==="planned" || stage==="building"' in src  # in-progress definition
    assert "⚠ Already tracking" in body        # hard, near-error warning (exact runs)
    assert "may be double-tracking" in body     # soft nudge (different run count)
    # trackThisBuild bails out when the guard is declined.
    assert "if(!_confirmTrackNotDuplicate(d, runs)) return;" in src


def test_track_button_shows_persistent_already_tracking_state():
    src = lp_web.FRONTEND_SOURCE
    # An active build of the open blueprint shows a persistent "✓ Tracking"
    # status (survives reopening the panel) with a secondary "Track another".
    assert "✓ Tracking ${status}" in src
    assert "＋ Track another ${runsLbl}" in src
    assert '.ind-d-track-status' in src
    # After a successful track the detail re-renders so the button reflects it.
    assert ("IND.openDetail && IND.openDetail.blueprint_id===d.blueprint_id) "
            "renderIndDetail(d)") in src


def test_track_button_sits_in_batch_row_with_run_count():
    src = lp_web.FRONTEND_SOURCE
    detail = src[src.index('box.innerHTML=`\n    <div class="ind-d-head">'):]
    head = detail[:detail.index('<div class="ind-d-controls">')]
    controls = detail[detail.index('<div class="ind-d-controls">'):
                      detail.index('<div class="ind-d-layout">')]
    # Track is the final step of the batch row (pick runs → track), not a
    # header action far from the dial where it was easy to forget.
    assert "ind-track-btn" not in head
    assert "ind-track-btn" in controls
    assert controls.index("ind-d-maxwrap") < controls.index("ind-d-track")
    assert controls.index("ind-d-track") < controls.index("ind-d-source")
    # The label names exactly what gets frozen: the current run count.
    assert "＋ Track ${runsLbl}" in controls
    assert '.ind-track-btn.primary' in src     # filled-green primary action


def test_automatic_sale_rendering_wired():
    src = lp_web.FRONTEND_SOURCE
    # Sales are fully automatic in the pooled model: money accrues from wallet
    # transactions with no order linking, so both instant and listed sales are
    # treated uniformly — the panel just says sales accrue from the wallet.
    assert "accrue from your wallet" in src
    # Sell actions in the pooled model: Abandon (write off the unsold remainder),
    # Stop tracking (freeze sold, orphan held), Edit runs (correct the count), and
    # Archive (file a fully-sold build). The old order-linking machinery is gone.
    assert "ind-sell-abandon" in src
    assert "sell/abandon" in src
    assert "ind-sell-stop" in src
    assert "ind-sell-edit" in src
    assert "builds/stop" in src
    assert "builds/edit" in src
    for gone in ("ind-sell-start", "ind-sell-cancel", "ind-sell-close",
                 "ind-sell-unlink", "ind-sell-pick",
                 'sell.mode==="instant"', "needs_pick"):
        assert gone not in src, gone


def test_tracker_readout_strip_shows_portfolio_figures():
    src = lp_web.FRONTEND_SOURCE
    # The heavy dashboard is now a single slim readout strip: four figures on one
    # ribbon — realized / capital / ready / estimate.
    assert 'class="sum-strip"' in src
    assert 'read("Realized"' in src
    assert 'read("Capital in flight"' in src
    assert 'read("Ready to realize"' in src
    assert 'read("Est. total"' in src
    # The old dashboard chrome (KPI grid, capital-by-stage bar, stage strip,
    # needs-action queue, by-item table) is gone.
    assert "sum-capbar" not in src
    assert "sum-stagestrip" not in src
    assert "sum-queue" not in src
    assert "sum-table" not in src


def test_tracker_renders_a_pipeline_board():
    src = lp_web.FRONTEND_SOURCE
    # Builds render as a pipeline board of lanes + compact tiles, with a focus
    # panel for the clicked build, instead of collapsible stage groups.
    assert 'class="ind-board"' in src
    assert "_buildTileHtml" in src
    assert 'class="ind-lane' in src
    assert "ind-focus" in src
    # A clicked tile focuses that build; the focus panel reuses the full card.
    assert "IND.focusedBuild" in src


def test_ready_to_deliver_builds_are_flagged_on_the_board():
    src = lp_web.FRONTEND_SOURCE
    # A finished-but-undelivered build (countdown elapsed) lights its tile up
    # so it's easy to spot in a column of still-building tiles.
    assert "ready to deliver" in src
    assert "ind-tile-ready" in src
    assert "ind-tile.ready" in src
    # The 1s timer loop promotes a building tile to the ready style at zero.
    assert 'classList.add("ind-tile-ready")' in src


def test_build_ledger_modal_is_present_and_wired():
    src = lp_web.FRONTEND_SOURCE
    # The ledger modal shell + its opener on the readout strip.
    assert 'id="buildLedgerModal"' in src
    assert "onclick=\"openBuildLedger()\"" in src
    assert "function openBuildLedger" in src
    assert "function renderBuildLedger" in src
    # It reuses the summary payload the strip already loaded (no second fetch).
    assert "SUMMARY.data" in src
    # The register's columns: runs / units sold / cost / revenue / profit / stage.
    for col in ('"Runs"', '"Cost"', '"Revenue"', '"Profit"', '"Stage"'):
        assert col in src, col
    # A "bottom line" totals footer is the ledger's signature.
    assert "ledger-total" in src
    assert "Bottom line" in src
    # Sortable headers + open/closed filter chips.
    assert 'th[data-sort]' in src
    assert 'class="ledger-filter' in src
    # A row opens that build's existing quick-look peek.
    assert "openBuildPeek(tr.dataset.id)" in src


def test_sold_tiles_have_an_inline_archive_button():
    src = lp_web.FRONTEND_SOURCE
    # Sold builds can be archived straight from the board tile (not only from
    # the opened full card), reusing the existing archiveBuild() action.
    assert "ind-tile-archive" in src
    assert "ind-tile-foot" in src
