"""Guards the tracker board's stage-specific detail panels and the inline price
decider docked in the Built/Listed cards.

The focused card leads with ONE small insight per lifecycle stage and hides the
nitty gritty behind a Details drawer:
  • planned  → "start N runs in EVE" (or link a close-match job) + the stake
  • building → the countdown + how the market moved since you started
  • built    → one copyable list price, both exits' profit, week odds
  • listed   → the hold / re-price / dump Call and its one-line reason
  • sold     → real profit and how it landed against the plan
Details holds the pricing decider, market watch, plan-vs-reality, the frozen
economics and every management action.

The inline decider reuses the peek modal's pure market math at runtime but draws
its own compact skeleton and caches state on IND.decider[id] so board re-renders
don't lose an in-flight fetch or a dialled-in price. These are static-source
guards (no headless browser in CI); _sim_fn slices a named JS function body.
"""
from pathlib import Path
import shutil
import subprocess

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_IND_JS = (_ROOT / "static" / "js" / "ind.js").read_text(encoding="utf-8")
_CSS = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")


def _sim_fn(name, src=_IND_JS):
    """Slice a named function body from JS source for focused assertions."""
    start = src.index(f"function {name}(")
    rest = src[start + 1:]
    end = rest.find("\nfunction ")
    return rest if end < 0 else rest[:end]


def _bpo_js(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    names = ("indBpoLevelsHtml", "_indEsc", "indRowHtml", "indNoteMarkHtml",
             "_buildTileHtml", "_buildCardHtml")
    source = "\n".join("f" + _sim_fn(name) for name in names)
    script = """
const assert = require("node:assert/strict");
const AUTH = {loggedIn:true, data:{characters:[
  {character_id:1, name:"Main", bp_levels:{100:[8,14,true,-1]}},
  {character_id:2, name:"Alt", bp_levels:{100:[10,20,true,-1]}}
]}};
let cid=1;
function assignedCharId(){ return cid; }
const IND = {favorites:new Set(), hidden:new Set(), research:{},
             buildsExpanded:new Set(), sim:{100:{me:10,te:20}}};
function indVisCols(){ return [{k:"product_name"}]; }
function indNote(){ return ""; }
function indFlagPills(){ return ""; }
function _buildStage(){ return "planned"; }
function _buildStatus(){ return {key:"awaiting"}; }
function _batchEconomics(){ return {}; }
function _buildBadge(){ return {key:"awaiting",label:"Planned"}; }
function _findCloseJobForBuild(){ return null; }
function _buildStepperHtml(){ return ""; }
function _buildInsightHtml(){ return ""; }
function _tileActionFlag(){ return null; }
"""
    out = subprocess.run([node, "-e", script + source + "\n" + body],
                         capture_output=True, text=True, timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr


def _buy_note_js(body):
    """Execute the real _buyBidsRead/_buyBidsNote in node with stubbed decider
    state, build table and formatters. ``B`` maps a build id to its
    {cpu, remaining, bids} decider entry; ``IND.builds`` holds the sibling
    builds the note scans."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    names = ("_buyBidsRead", "_buyBidsNote")
    source = "\n".join("f" + _sim_fn(n) for n in names)
    script = """
const assert = require("node:assert/strict");
const IND = {builds: [], decider: {}};
function fmtISKFull(v){ return v==null ? "—" : String(v); }
function _signIsk(v){ return (v>=0?"+":"-") + String(Math.abs(v)); }
function _buildStage(b){ return b.stage||"planned"; }
const B = {};
function _deciderState(b){ const e=B[b.id];
  return (e&&e.bids)?{live:{buy_bids:e.bids}}:{live:null}; }
function _deciderCtx(b){ const e=B[b.id]||{};
  return {cpu:e.cpu==null?0:e.cpu, fees:{stax:0.02, bfee:0.01},
          remaining:e.remaining==null?1:e.remaining}; }
"""
    out = subprocess.run([node, "-e", script + source + "\n" + body],
                         capture_output=True, text=True, timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr


class TestBpoLevels:
    def test_current_levels_render_under_names_in_planner_and_tracker(self):
        _bpo_js("""
const b={id:"a",blueprint_id:100,product_name:"Drake",snapshot:{me:1,te:2}};
for(const html of [indRowHtml(b,0), _buildTileHtml(b), _buildCardHtml(b)]){
  assert.ok(html.indexOf("Drake") < html.indexOf("ind-bpo-levels"));
  assert.ok(html.includes('ME</span><span class="ind-bpo-v">8<'));
  assert.ok(html.includes('TE</span><span class="ind-bpo-v">14<'));
  assert.ok(!html.includes(" zero"));
  assert.ok(html.includes('width:80%') && html.includes('width:70%'));
  assert.ok(html.includes('aria-valuemax="10" aria-valuenow="8"'));
  assert.ok(html.includes('aria-valuemax="20" aria-valuenow="14"'));
}
AUTH.data.characters[0].bp_levels[100]=[9,16,true,-1];
assert.ok(_buildTileHtml(b).includes('aria-valuemax="10" aria-valuenow="9"'));
""")

    def test_assigned_character_first_then_best_owned_original(self):
        _bpo_js("""
cid=2;
assert.ok(indBpoLevelsHtml(100).includes("Alt's current BPO"));
cid=1;
AUTH.data.characters[0].bp_levels[100]=[10,20,false,100];
assert.ok(indBpoLevelsHtml(100).includes("Alt's current BPO"));
delete AUTH.data.characters[0].bp_levels[100];
assert.ok(indBpoLevelsHtml(100).includes('aria-valuemax="10" aria-valuenow="10"'));
""")

    def test_zero_and_max_levels_are_valid(self):
        _bpo_js("""
for(const [me,te,pct,zeros] of [[0,0,0,2],[10,20,100,0]]){
  AUTH.data.characters[0].bp_levels[100]=[me,te,true,-1];
  const html=indBpoLevelsHtml(100);
  assert.ok(html.includes(`aria-valuemax="10" aria-valuenow="${me}"`));
  assert.ok(html.includes(`aria-valuemax="20" aria-valuenow="${te}"`));
  assert.equal((html.match(new RegExp(`width:${pct}%`, "g"))||[]).length,2);
  // Unresearched stats are muted, researched ones keep their colour.
  assert.equal((html.match(/ zero"/g)||[]).length,zeros);
}
""")

    @pytest.mark.parametrize("levels", [
        "undefined", "[10,20,false,5]", "[null,null,true,-1]",
        "[-1,20,true,-1]", "[11,20,true,-1]", "[8,21,true,-1]",
    ])
    def test_unowned_copy_or_invalid_levels_render_nothing(self, levels):
        _bpo_js(f"""
AUTH.data.characters.length=1;
AUTH.data.characters[0].bp_levels[100]={levels};
assert.equal(indBpoLevelsHtml(100), "");
const b={{id:"a",blueprint_id:100,product_name:"Drake",snapshot:{{}}}};
for(const html of [indRowHtml(b,0), _buildTileHtml(b), _buildCardHtml(b)]){{
  assert.ok(!html.includes("ind-bpo-levels") && !html.includes("unavailable"));
}}
""")

    def test_logout_hides_cached_levels_and_owner_name_is_escaped(self):
        _bpo_js("""
AUTH.data.characters[0].name='<Main "pilot">';
assert.ok(indBpoLevelsHtml(100).includes('&lt;Main &quot;pilot&quot;&gt;'));
AUTH.loggedIn=false;
assert.equal(indBpoLevelsHtml(100), "");
""")


class TestStagePanels:
    """Every stage shares ONE anatomy: header → stepper → a single focused
    insight (eyebrow / headline / one line / ≤3 stats / ≤1 action) → a Details
    drawer, opened on demand, holding every number, tool and management action."""

    def test_card_anatomy_is_insight_then_details(self):
        fn = _sim_fn("_buildCardHtml")
        assert "_buildStepperHtml(b, stage)" in fn
        assert "_buildInsightHtml(b, stage, close)" in fn
        # The nitty gritty only renders once the user asks for it.
        assert "expanded?_buildDetailsHtml(b, stage)" in fn
        assert "ind-build-toggle" in fn and "Details ▾" in fn
        # The old stacked sell block is gone.
        assert "_buildSellHtml" not in _IND_JS

    def test_focus_panel_has_no_duplicate_head(self):
        # The card header carries the one close button; no separate panel head.
        assert "ind-focus-head" not in _IND_JS
        assert "ind-focus-close" in _sim_fn("_buildCardHtml")

    def test_each_stage_has_its_own_insight_branch(self):
        fn = _sim_fn("_insightInner")
        for stage in ("planned", "building", "built", "listed", "stopped"):
            assert f'stage==="{stage}"' in fn, stage
        # …and every branch goes through the same shell.
        assert fn.count("_insightShell({") >= 6

    def test_insight_shell_is_small_and_uniform(self):
        fn = _sim_fn("_insightShell")
        for cls in ("ind-ins-eyebrow", "ind-ins-title", "ind-ins-sub",
                    "ind-ins-bar", "ind-ins-stats", "ind-ins-acts"):
            assert cls in fn, cls

    def test_planned_asks_to_start_the_job(self):
        fn = _sim_fn("_insightInner")
        plan = fn[fn.index('stage==="planned"'):fn.index('stage==="building"')]
        assert "in EVE" in plan
        assert "econ.profitL" in plan
        # The close-match job link lives in the insight, where the decision is.
        assert "ind-build-linkclose" in plan

    def test_building_is_countdown_plus_drift(self):
        fn = _sim_fn("_insightInner")
        build = fn[fn.index('stage==="building"'):fn.index('stage==="built"')]
        assert "ind-live-timer" in build
        assert "Ready for delivery" in build
        assert "_buildWatchRead(b)" in build
        # No pricing tool before there's stock to price.
        assert "_buildDeciderHtml" not in build

    def test_building_watch_shows_drift_and_profit_impact(self):
        fn = _sim_fn("_renderBuildWatch")
        assert "Planned ask" in fn
        assert "_buildWatchRead(b)" in fn
        read = _sim_fn("_buildWatchRead")
        assert "st.live" in read
        assert "nowProfit" in read
        # It reuses the shared cached live quote (no separate fetch path).
        wire = _sim_fn("_wireBuildWatch")
        assert "_fetchDeciderLive(b)" in wire
        assert "_deciderState(b)" in wire

    def test_built_leads_with_one_copyable_price(self):
        fn = _sim_fn("_insightInner")
        built = fn[fn.index('stage==="built"'):fn.index('stage==="listed"')]
        assert "_builtRead(b)" in built
        assert "List at" in built
        assert "copyBtn(r.price)" in built
        # Both exits' profit as stats; flips to a dump when listing loses money.
        assert "Profit if listed" in built and "Profit if dumped now" in built
        assert "Dump into buy orders" in built
        read = _sim_fn("_builtRead")
        assert "eveUndercut(bestAsk)" in read
        assert "_dumpQuote(" in read

    def test_listed_shows_the_call_from_the_shared_read(self):
        fn = _sim_fn("_insightInner")
        listed = fn[fn.index('stage==="listed"'):fn.index('stage==="stopped"')]
        assert "_listedRead(b)" in listed
        assert "title:v.rec" in listed
        assert "lr.queueShort" in listed
        assert "accrue from your wallet automatically" in listed

    def test_sold_insight_is_the_verdict(self):
        fn = _sim_fn("_insightInner")
        sold = fn[fn.index('stage==="stopped"'):]
        assert "_soldRead(b)" in sold
        assert "ind-sell-archive" in sold
        assert "ind-sell-resume" in sold

    def test_details_hold_the_nitty_gritty(self):
        fn = _sim_fn("_buildDetailsHtml")
        # Pricing tool (built/listed), market watch (building), plan vs reality (sold).
        assert "_buildDeciderHtml(b, stage)" in fn
        assert "ind-watch" in fn and "ind-sell-analyze" in fn
        for s in ("You predicted", "beat plan by", "missed plan by",
                  "Patience paid off", "dumped at the frozen bid"):
            assert s in fn, s
        # Frozen economics + every management action live here, not up front.
        assert "_buildDetailHtml(b)" in fn
        for cls in ("ind-sell-abandon", "ind-sell-edit", "ind-sell-stop",
                    "ind-sell-delete", "ind-build-del"):
            assert cls in fn, cls

    def test_insight_repaints_when_market_lands(self):
        assert "_renderInsight(b)" in _sim_fn("_fetchDeciderLive")
        assert "_renderInsight(b)" in _sim_fn("_fetchDeciderMarket")
        assert "_wireInsight(card, b)" in _sim_fn("_wireSellCard")


class TestInlineDecider:
    def test_state_cached_per_build(self):
        # IND carries a per-build decider cache so a re-render restores the panel
        # without refetching or dropping a dialled-in price.
        assert "decider:{}" in _IND_JS
        st = _sim_fn("_deciderState")
        assert "IND.decider[b.id]" in st
        for key in ("live", "liveState", "market", "marketState", "price"):
            assert key in st, key

    def test_fetches_live_quote_and_order_book(self):
        # Two fetches fill the decider: /api/ind/detail (live ask/bid) and
        # /api/ind/sell-analysis (order book + history for the odds).
        live = _sim_fn("_fetchDeciderLive")
        assert "/api/ind/detail?" in live
        assert "refresh_prices" in live
        book = _sim_fn("_fetchDeciderMarket")
        assert "/api/ind/sell-analysis?" in book

    def test_drift_line_compares_predicted_vs_now(self):
        # The "market moved under me" signal: frozen planned ask → live ask,
        # with a plain-language good/bad-surprise verdict.
        fn = _sim_fn("_renderDeciderDrift")
        assert "Planned ask" in fn
        assert "st.live" in fn
        assert "ind-dec-drift-verdict" in fn

    def test_slider_reuses_modal_rail_and_chips(self):
        # The slider reuses the peek modal's rail tint + chip styling and offers
        # the four snap targets.
        fn = _sim_fn("_renderDeciderBody")
        assert "bp-sim-slider" in fn
        assert "bp-sim-chips" in fn
        assert "_peekRailStyle" in fn
        for chip in ("Undercut", "Best ask", "Break-even", "Predicted"):
            assert chip in fn, chip

    def test_readout_uses_fresh_broker_and_sellthrough(self):
        # Re-listing pays broker again, so net is price*(1-stax-bfee); the odds
        # come from the price-conditioned demand model over the remainder.
        fn = _sim_fn("_updateBuildDecider")
        assert "(1-stax-bfee)" in fn.replace(" ", "")
        assert "_priceConditionedDailyRate" in fn
        assert "_sellThroughProb" in fn

    def test_both_exit_routes_show_profit(self):
        # The slider only prices the LIST route; the decider must ALSO show the
        # instant (dump-now) route with its own profit, so both exits compare.
        fn = _sim_fn("_updateBuildDecider")
        # List route: chosen price, sales tax + fresh broker.
        assert "listProfit" in fn
        assert "(1-stax-bfee)" in fn.replace(" ", "")
        # Instant route: live bid, sales tax only (no broker on an immediate sell).
        assert "instProfit" in fn
        assert "bid*(1-stax)" in fn.replace(" ", "")
        # And the delta between them — what patience buys.
        assert "gain" in fn
        assert "ind-dec-route" in fn

    def test_listed_stage_adds_waiting_support(self):
        # "Keep waiting or re-price?" — the Listed stage gets queue depth (the
        # hidden reason nothing sells), a slow-vs-overpriced diagnosis from the
        # conditioned-vs-unconditioned demand rates, and a hold/re-price/dump call.
        upd = _sim_fn("_updateBuildDecider")
        # Only fires on the listed stage (built has no remainder-in-market yet).
        assert 'stage==="listed"' in upd
        assert "ind-wait" in upd and "_listedRead(b)" in upd
        fn = _sim_fn("_listedRead")
        # Queue position — units ahead at/below the chosen price.
        assert "_unitsAheadInQueue" in fn
        assert "Behind" in fn
        # The honest slow-vs-overpriced read (unconditioned baseline vs price).
        assert "baseRate" in fn
        assert "priced above market" in fn
        # A clear recommendation framing — the verdict itself is factored into the
        # shared _callVerdict helper (see test_call_verdict_is_a_shared_helper).
        assert "ind-wait-rec" in upd
        assert "_callVerdict({" in fn

    def test_waiting_support_uses_actual_listed_price(self):
        # The queue position / diagnosis / Call describe YOUR current listing, so
        # they must reason about the price you're actually listed at (your live
        # sell order), not the slider's exploratory undercut default — which had
        # claimed "you're at the front" while your real order sat mid-queue.
        helper = _sim_fn("_buildListedOrderPrice")
        assert "_peekLinkedOrder(b)" in helper
        fn = _sim_fn("_listedRead")
        assert "_buildListedOrderPrice(b)" in fn
        # Queue depth + demand are recomputed at the listed price, not `ahead`/`rate`
        # (those stay the slider-price odds read).
        assert "curPrice" in fn
        # …over the book with YOUR orders stripped (they're not competitors).
        assert "_deciderBook(b, m)" in fn
        assert "_unitsAheadInQueue(book, curPrice)" in fn
        # The Call reasons about the listed price too (profit at your real ask).
        assert "curListProfit" in fn
        # The board tile flag takes the very same read.
        assert "_listedRead(b)" in _sim_fn("_tileActionFlag")

    def test_queue_depth_reconciles_against_orders_real_market(self):
        # The decider fetches its sell book at the build snapshot's hub (the server
        # clamps a non-hub station to Jita). If your live order is actually listed
        # at a DIFFERENT market, walking that hub's book counts phantom competitors
        # — a genuinely-best order showed "Behind 1,395 units — re-price". The
        # order object carries its TRUE standing (is_best/queue_rank) computed at
        # its own location_id; defer to that when the markets differ.
        helper = _sim_fn("_linkedOrderStanding")
        # Reconciliation triggers only when the order's location ≠ the book's station.
        assert "o.location_id" in helper
        assert "bookStationId" in helper
        assert "return null" in helper  # same market / no rank ⇒ book wins
        assert "is_best" in helper and "queue_rank" in helper
        # The queue line consults it and, when best at its own market, says so
        # instead of inventing "Behind N units".
        fn = _sim_fn("_listedRead")
        assert "_linkedOrderStanding(b, m.station_id)" in fn
        assert "best ask at your market" in fn
        # And the Call doesn't tell you to re-price against a market you're not in:
        # the off-hub standing goes to the verdict and gates the re-price test.
        assert "offHub:standing" in fn.replace(" ", "")
        assert "(haveReal && !standing)" in fn
        # The board tile flag uses the same read, so tile and panel agree.
        assert "_listedRead(b)" in _sim_fn("_tileActionFlag")

    def test_linked_order_carries_location_id(self):
        # For the reconciliation above the client needs the order's real market —
        # the backend must expose location_id on each order it returns.
        src = (_ROOT / "lp-web.py").read_text(encoding="utf-8")
        assert '"location_id": loc,' in src

    def test_call_verdict_is_a_shared_helper(self):
        # The Listed-stage Call (dump / re-price / hold) is factored out so the
        # board tile reaches the SAME verdict as the decider from the same signals.
        # One read feeds the insight, the Details "why" and the tile flag.
        assert "_callVerdict({" in _sim_fn("_listedRead")
        assert "_listedRead(b)" in _sim_fn("_updateBuildDecider")
        assert "_listedRead(b)" in _sim_fn("_tileActionFlag")
        v = _sim_fn("_callVerdict")
        assert "Dump — buy orders pay nearly your price" in v
        assert "Re-price to move it" in v
        # Only the two act-now verdicts expose an `action`; every hold leaves it
        # null so a caller can cheaply ask "does this need me?". Behaviour is
        # covered in test_reprice_logic.py.
        assert '"warn", "dump")' in v
        assert '"warn", "reprice")' in v
        assert "action=null" in v.replace(" ", "")
        # Callers branch on the machine-readable kind, never on the copy.
        assert "switch(v.kind)" in _sim_fn("_insightInner")

    def test_reprice_is_gated_on_fee_aware_expected_value(self):
        # Re-pricing is NOT free: it burns a fresh broker fee and books less per
        # unit. The Call only tilts to "re-price" when undercutting beats holding
        # in ISK you'd bank over the week (expected units sold × net price), with
        # the relist fee charged in full up front. Numbers: test_reprice_logic.py.
        ev = _sim_fn("_repricePaysOff")
        assert "_expectedUnitsSold(" in ev
        assert "out.fee=bfee*target*qty" in ev.replace(" ", "")
        assert "-out.fee" in ev.replace(" ", "")
        # Undercut the cheapest COMPETING ask; only a move down is a re-price.
        assert "eveUndercut(compAsk)" in ev
        # Never re-price into a loss: break-even covers cost + both broker fees.
        assert "(cpu+bfee*curPrice)/(1-stax-bfee)" in ev.replace(" ", "")
        assert "!out.belowBE" in ev
        v = _sim_fn("_callVerdict")
        assert "Hold — re-pricing won't pay" in v
        assert "Hold — undercutting would sell at a loss" in v
        # The shared Listed read feeds the fee-aware gate in.
        assert "_repricePaysOff(" in _sim_fn("_listedRead")

    def test_listed_tile_shows_action_flag(self):
        # The kanban tile — not just the opened card — flags a lot that needs a
        # re-price/dump, so it's spottable across the board. Built from the shared
        # verdict over the prefetched market; only act-now verdicts render.
        tile = _sim_fn("_buildTileHtml")
        assert "_tileActionFlag(b)" in tile
        assert "ind-tile-action" in tile
        flag = _sim_fn("_tileActionFlag")
        # Needs the prefetched sell-analysis; silent (null) until it lands.
        assert 'st.marketState!=="done"' in _sim_fn("_listedRead")
        # No read yet → only the market-free break-even check can flag.
        assert "r?" in flag and ":_listedUnderBE(b)" in flag
        assert "r.v.action" in flag
        # The board prefetches planned/built/listed builds so tiles can flag
        # without the user opening each card, and repaints when the fetch lands.
        assert "_prefetchTileFlags(box, [].concat(buckets.planned||[], buckets.built||[], buckets.listed||[]))" in _IND_JS
        assert "_renderTileFlag(b)" in _sim_fn("_fetchDeciderMarket")
        # Tile carries data-stage so the async repaint can target listed tiles only.
        assert 'data-stage="${stage}"' in tile
        # And the flag has its own styling in the two act-now colours.
        assert ".ind-tile-action.reprice" in _CSS
        assert ".ind-tile-action.dump" in _CSS
        assert ".ind-tile-action.underbe" in _CSS

    def test_breakeven_is_shown_everywhere_a_price_is_chosen(self):
        # Break-even decides whether a sale makes or loses money, so it's a
        # first-class figure: a stat on the Built and Listed insights, a line in
        # the Details "why", and a ⚠ warning wherever a price is under it.
        ins = _sim_fn("_insightInner")
        assert ins.count('"Break-even"') >= 2
        assert "_beWarn(" in ins
        assert "ind-ins-warn" in _sim_fn("_insightShell")
        upd = _sim_fn("_updateBuildDecider")
        assert "ind-wait-be" in upd
        assert "every sale loses money" in upd
        # It's priced off the LIVE fees, not the ones frozen at tracking time.
        ctx = _sim_fn("_deciderCtx")
        assert "cpu/(1-fees.stax-fees.bfee)" in ctx.replace(" ", "")
        assert "_peekOwnerFees(b)" in ctx
        # The board tile warns too — even before the market read lands.
        flag = _sim_fn("_tileActionFlag")
        assert '"underbe"' in flag and "_listedUnderBE(b)" in flag
        assert ".ind-ins-warn" in _CSS
        # A green "Hold" never sits on top of a losing listing.
        assert '(under && v.recCls==="good")?"warn"' in ins

    def test_prices_shown_at_full_value_not_abbreviated(self):
        # The decider's prices must be exact — fmtISKFull
        # (14,589), never fmtISK's abbreviation (14.6K). The drift line, the
        # slider body/chips and the per-unit readout all format with fmtISKFull.
        for name in ("_renderDeciderDrift", "_renderDeciderBody",
                     "_updateBuildDecider"):
            fn = _sim_fn(name)
            assert "fmtISKFull" in fn, name
            # The isk helper in each is the full formatter, not the abbreviator.
            assert "fmtISK(v)" not in fn.replace("fmtISKFull(v)", ""), name

    def test_full_formatter_exists(self):
        shared = (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")
        assert "function fmtISKFull(" in shared
        # Cents only below 1,000 ISK; above it every valid EVE price is whole.
        assert "minimumFractionDigits:d" in shared.replace(" ", "")

    def test_full_market_link_opens_modal(self):
        # The deep-dive stays in the tested modal — one link opens it on Market.
        fn = _sim_fn("_wireBuildDecider")
        assert 'openBuildPeek(b.id, "market")' in fn

    def test_decider_wired_when_present(self):
        # _wireSellCard hooks the decider only when the card actually drew one.
        fn = _sim_fn("_wireSellCard")
        assert '.ind-decider' in fn
        assert "_wireBuildDecider(card, b)" in fn


class TestDeciderStyling:
    def test_new_panel_classes_are_styled(self):
        for cls in (".ind-insight", ".ind-ins-title", ".ind-ins-stats",
                    ".ind-ins-copy", ".ind-details", ".ind-dt-sec",
                    ".ind-dt-manage", ".ind-dec-routes",
                    ".ind-dec-route", ".ind-dec-route-profit",
                    ".ind-done-scenarios", ".ind-done-compare",
                    ".ind-decider", ".ind-dec-slider"):
            assert cls in _CSS, cls

    def test_old_stacked_panels_are_gone(self):
        for cls in (".ind-plan {", ".ind-sell-peek", ".ind-sell-live",
                    ".ind-listed-bar", ".ind-done-hero", ".ind-focus-head"):
            assert cls not in _CSS, cls

    def test_css_braces_balance(self):
        # A half-deleted rule silently unstyles everything after it.
        assert _CSS.count("{") == _CSS.count("}")

    def test_stage_colours_tint_the_rails(self):
        # Each stage's insight wears its lifecycle colour on the left rail.
        assert ".ind-insight.stage-listed" in _CSS
        assert "var(--stg-planned" in _CSS
        assert "var(--stg-built" in _CSS
        assert "var(--stg-listed" in _CSS
        assert "var(--stg-sold" in _CSS


class TestStoppedStage:
    def test_stopped_builds_get_their_own_badge_and_stepper(self):
        # The server marks a stopped build stage "stopped" (it's reachable — the
        # client keeps b.stage once done_at is set). It used to fall through to a
        # "✓ Sold" badge and an all-grey stepper.
        assert 'if(stage==="stopped") return {key:"stopped"' in _sim_fn("_buildBadge")
        assert '"stopped"' in _sim_fn("_buildStepperHtml")
        assert ".ind-build-status.stopped" in _CSS


class TestArchiveClosesDetail:
    def test_archiving_closes_the_focused_detail_view(self):
        fn = _sim_fn("archiveBuild")
        close = fn.index("if(IND.focusedBuild===b.id) IND.focusedBuild=null")
        # Only on archive (not unarchive), and before the board re-renders.
        assert "if(b.archived){" in fn[:close]
        assert "IND.buildsExpanded.delete(b.id)" in fn
        assert close < fn.index("renderIndBuilds()")


class TestContractSurfacing:
    """Contracts are a real third exit for tracked builds, so the prominent
    surfaces (stage insights + compare-to-now) show them — frozen economics
    stay frozen in Planned, live prices are used only where a live quote is
    already fetched (Built / ready-outlook / compare)."""

    def test_live_fetch_keeps_contract_fields(self):
        live = _sim_fn("_fetchDeciderLive")
        assert "contract_price:fresh.contract_price" in live
        assert "contract_signal:fresh.contract_signal" in live

    def test_contract_revenue_fee_per_lot(self):
        fn = _sim_fn("_contractRevenue")
        assert "0.01*gross" in fn and "500000" in fn
        assert "lotQty" in fn

    def test_built_read_computes_live_contract_profit(self):
        read = _sim_fn("_builtRead")
        assert "st.live.contract_price" in read
        assert "_contractRevenue(qty, cPrice, cLot)" in read
        assert "contractPrice:cPrice, contractProfit" in read

    def test_planned_shows_frozen_contract_only_when_it_beats_listing(self):
        fn = _sim_fn("_insightInner")
        planned = fn[fn.index('stage==="planned"'):fn.index('stage==="building"')]
        assert 'k:"Profit via contracts"' in planned
        assert "econ.profitC" in planned and "econ.profitL" in planned
        assert "frozen contract reference" in planned
        # ...but only as the fallback until a live read exists.
        assert "_plannedContractRead(b)" in planned
        assert "live contract reference" in planned

    def test_planned_live_read_mirrors_built_contract_math(self):
        read = _sim_fn("_plannedContractRead")
        assert "st.live.contract_price" in read
        assert "_contractRevenue(qty, cPrice, cLot)" in read
        # Compared against listing at the live undercut ask, live fees — the
        # same basis _builtRead uses, over the whole batch (ctx.remaining).
        assert "eveUndercut(st.live.ask)" in read
        assert "(1-stax-bfee)" in read.replace(" ", "")
        assert "qty=ctx.remaining" in read.replace(" ", "")
        # No live quote yet / fetch error → no live read, frozen stat stays.
        assert 'return {loading:true}' in read
        assert 'if(st.liveState!=="done"||!st.live) return null' in read
        # Planned insight is win-only on the LIVE numbers too.
        planned = _sim_fn("_insightInner")
        planned = planned[planned.index('stage==="planned"'):planned.index('stage==="building"')]
        assert "liveC.contractProfit>liveC.listProfit" in planned.replace(" ", "")

    def test_planned_insight_fetches_live_quote(self):
        wire = _sim_fn("_wireInsight")
        assert 'stage!=="planned"' in wire
        # Live quote only — no order book for a not-yet-built batch.
        assert 'stage!=="planned" && (stage!=="building"' in wire
        assert 'stage!=="planned"' in _sim_fn("_renderInsight")
        refresh = _sim_fn("indRefreshLiveMarket")
        assert 'stage==="planned"' in refresh

    def test_planned_contract_read_behaviour(self):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")
        source = "\n".join("f" + _sim_fn(n) for n in ("_contractRevenue", "_plannedContractRead"))
        script = """
let _state, _ctx;
function _deciderState(){ return _state; }
function _deciderCtx(){ return _ctx; }
function eveUndercut(p){ return p - 1; }
const ctx = {fees:{stax:0.06, bfee:0.03}, cpu:100, remaining:10,
             s:{ask:1500, product:{quantity:5}}};
const assert = require("node:assert/strict");
// Still fetching → caller keeps the frozen stat.
_state = {liveState:"loading", live:null}; _ctx = ctx;
assert.deepEqual(_plannedContractRead({}), {loading:true});
// Fetch error → no live read (frozen fallback).
_state = {liveState:"error", live:null}; _ctx = ctx;
assert.equal(_plannedContractRead({}), null);
// Live read: contract 1000/unit vs listing at 1999 (undercut of 2000).
// Revenue: 2 lots of 5 × 1000 = 10000, fee 1% = 100 → 9900 − cost 1000 = 8900.
_state = {liveState:"done", live:{ask:2000, contract_price:1000}}; _ctx = ctx;
let r = _plannedContractRead({});
assert.equal(r.contractPrice, 1000);
assert.equal(r.contractProfit, 8900);
assert.ok(Math.abs(r.listProfit - (1999*0.91 - 100)*10) < 1e-9);
// A hot contract price beats the listing profit.
_state = {liveState:"done", live:{ask:2000, contract_price:3000}};
r = _plannedContractRead({});
assert.equal(r.contractProfit, 28700);
assert.ok(r.contractProfit > r.listProfit);
// No proven contract reference → no contract exit at all.
_state = {liveState:"done", live:{ask:2000, contract_price:null}};
r = _plannedContractRead({});
assert.equal(r.contractProfit, null);
assert.equal(r.contractPrice, null);
"""
        out = subprocess.run([node, "-e", script + "\n" + source],
                             capture_output=True, text=True, timeout=20, encoding="utf-8")
        assert out.returncode == 0, out.stderr

    def test_built_shows_live_contract_only_when_it_beats_listing(self):
        fn = _sim_fn("_insightInner")
        built = fn[fn.index('stage==="built"'):fn.index('stage==="listed"')]
        assert 'k:"Profit via contracts"' in built
        assert "r.contractProfit" in built and "r.listProfit" in built
        assert "live contract reference" in built

    def test_ready_outlook_shows_live_contract_when_it_beats_listing(self):
        fn = _sim_fn("_readyOutlook")
        assert 'k:"Profit via contracts"' in fn
        assert "r.contractProfit" in fn

    def test_compare_to_now_fills_contract_slot(self):
        fn = _sim_fn("compareBuildToNow")
        assert "profitC:" in fn
        assert "_contractRevenue(qtyTot, fresh.contract_price" in fn
        assert "d.profit_contract!=null?d.profit_contract*n" in fn

    def test_listed_read_computes_live_contract_profit(self):
        read = _sim_fn("_listedRead")
        assert "st.live.contract_price" in read
        assert "_contractRevenue(qty, cPrice, cLot)" in read
        assert "contractPrice:cPrice, contractProfit" in read

    def test_listed_insight_shows_contract_only_when_it_beats_holding(self):
        fn = _sim_fn("_insightInner")
        listed = fn[fn.index('stage==="listed"'):fn.index('stage==="sold"')]
        assert 'k:"Profit via contracts"' in listed
        assert "lr.contractProfit" in listed and "lr.listProfit" in listed
        assert "live contract reference" in listed

    def test_tile_flag_surfaces_contracts_without_masking_actions(self):
        fn = _sim_fn("_tileActionFlag")
        assert "contracts" in fn
        assert "r.contractProfit>r.listProfit" in fn
        assert "r.contractProfit>r.instProfit" in fn
        # Dump / re-price warnings take precedence over the contract flag.
        assert fn.index("r.v.action") < fn.index("contracts")
        assert 'contracts:"Contracts"' in _IND_JS

    def test_decider_offers_contract_route_when_live_reference_exists(self):
        fn = _sim_fn("_updateBuildDecider")
        assert "Sell via contracts" in fn
        assert "contractProfit!=null" in fn
        assert "_contractRevenue(qty, cPrice, cLot)" in fn


class TestBuyBidsSurfacing:
    """Buy-side contracts (somebody asking *for* the product) show up in the
    tracker as a display-only note + a tile flag, comparing the best bid
    against the listing price — a bid is not a sale, so it never enters
    frozen economics, profitC, or the proven gate."""

    def test_live_fetch_keeps_buy_bids(self):
        assert "buy_bids:fresh.buy_bids" in _sim_fn("_fetchDeciderLive")

    def test_shell_has_a_note_slot(self):
        shell = _sim_fn("_insightShell")
        assert "note" in shell.split("{")[1]  # destructured parameter
        assert 'ind-ins-note' in shell

    def test_buy_bids_note_is_display_only(self):
        note = _sim_fn("_buyBidsNote")
        assert "st.live.buy_bids" in note
        assert "best_bid" in note and "A bid is not a sale" in note
        # The vs-listing comparison lives in the shared read helper; the note
        # itself only renders it and never touches frozen economics.
        assert "_buyBidsRead(b, listPrice)" in note
        code = "\n".join(ln for ln in note.splitlines()
                         if not ln.strip().startswith("//"))
        for token in ("profitC", "profitL", "contractRevenue", "revenue"):
            assert token not in code
        read = _sim_fn("_buyBidsRead")
        for token in ("profitC", "profitL", "contractRevenue", "revenue_contract"):
            assert token not in read

    def test_buy_bids_read_walks_top_bids_gross_vs_listing_net(self):
        read = _sim_fn("_buyBidsRead")
        # Highest bid first; whole contracts only, within the remaining units.
        assert "(y.unit_price||0)-(x.unit_price||0)" in read
        assert "cap=ctx.remaining" in read and "covered+q>cap" in read
        # Bids pay gross (issuer pays the fee); listing is net of tax+broker.
        assert "gross+=q*bid.unit_price" in read
        assert "(listPrice*(1-stax-bfee)-ctx.cpu)*covered" in read
        assert "gain:bidProfit-listProfit" in read
        # No bids / no cost basis / no listing price -> no comparison.
        assert "listPrice==null" in read and "ctx.cpu==null" in read

    def test_buy_bids_note_shows_alternative_exit_only_when_it_beats_listing(self):
        note = _sim_fn("_buyBidsNote")
        assert "vs your" in note
        assert "r.gain>0" in note and "Alternative exit" in note
        assert "below what listing" in note
        # Alternative-exit wording is inside the gain>0 branch only.
        assert note.index("r.gain>0") < note.index("Alternative exit")

    def test_buy_bids_note_too_big_softened_when_a_small_bid_fits(self):
        # Every SHOWN bid exceeds the batch, but smallest_bid_qty (spans ALL
        # bids, pre-truncation) says a fitting bid exists off-window: the note
        # must soften instead of claiming "none can take this batch".
        bb = ("{n_bids:2, best_bid:500, total_qty:50, smallest_bid_qty:5, "
              "bids:[{qty:20,unit_price:500},{qty:30,unit_price:400}]}")
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
const note=_buyBidsNote(b, 600);
assert(note.includes("Each of the 2 bids shown wants more than the 10 units"), note);
assert(note.includes("a smaller bid elsewhere on the board does fit this batch"), note);
assert(!note.includes("none can take this batch"), note);   // no over-claim
assert(note.includes("A bid is not a sale"), note);
        """)

    def test_buy_bids_note_too_big_softened_with_full_list_and_hidden_bid(self):
        # Regression: ensure that when the bid list is capped at 5, a 6th hidden bid
        # that is small enough to fit still triggers the softened wording.
        bb = ("{n_bids:6, best_bid:500, total_qty:100, smallest_bid_qty:5, "
              "bids:[{qty:20,unit_price:500},{qty:20,unit_price:450},{qty:20,unit_price:400},"
              "{qty:20,unit_price:350},{qty:20,unit_price:300}]}")
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
const note=_buyBidsNote(b, 600);
assert(note.includes("Each of the 5 bids shown wants more than the 10 units"), note);
assert(note.includes("a smaller bid elsewhere on the board does fit this batch"), note);
assert(!note.includes("none can take this batch"), note);
assert(note.includes("A bid is not a sale"), note);
        """)
        # Every SHOWN bid exceeds the batch, but smallest_bid_qty (spans ALL
        # bids, pre-truncation) says a fitting bid exists off-window: the note
        # must soften instead of claiming "none can take this batch".
        bb = ("{n_bids:2, best_bid:500, total_qty:50, smallest_bid_qty:5, "
              "bids:[{qty:20,unit_price:500},{qty:30,unit_price:400}]}")
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
const note=_buyBidsNote(b, 600);
assert(note.includes("Each of the 2 bids shown wants more than the 10 units"), note);
assert(note.includes("a smaller bid elsewhere on the board does fit this batch"), note);
assert(!note.includes("none can take this batch"), note);   // no over-claim
assert(note.includes("A bid is not a sale"), note);
""")

    def test_buy_bids_note_too_big_strong_when_all_bids_too_big(self):
        # smallest_bid_qty > cap: even the smallest lot on the board cannot
        # fit this batch, so the strong claim is exact.
        bb = ("{n_bids:2, best_bid:500, total_qty:50, smallest_bid_qty:20, "
              "bids:[{qty:20,unit_price:500},{qty:30,unit_price:400}]}")
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
const note=_buyBidsNote(b, 600);
assert(note.includes("so none can take this batch"), note);
assert(!note.includes("does fit this batch"), note);
assert(note.includes("A bid is not a sale"), note);
""")

    def test_buy_bids_note_too_big_missing_scalar_falls_back_to_strong(self):
        # Old payloads / harnesses without smallest_bid_qty: keep the strong
        # claim (typeof guard) rather than silently softening.
        bb = "{n_bids:1, best_bid:500, total_qty:20, bids:[{qty:20,unit_price:500}]}"
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
const note=_buyBidsNote(b, 600);
assert(note.includes("so none can take this batch"), note);
assert(!note.includes("does fit this batch"), note);
""")

    def test_buy_bids_note_sibling_builds_count_every_unsold_stage(self):
        # Siblings of the same product at ANY stage but sold compete for the
        # same bid demand — the built/listed ones are the units physically on
        # hand. Self, sold builds and other products must not count; a
        # snapshot-only product still matches.
        bb = "{n_bids:1, best_bid:500, total_qty:5, bids:[{qty:5,unit_price:500}]}"
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
B[2]={{remaining:7}}; B[3]={{remaining:4}}; B[4]={{remaining:6}};
B[5]={{remaining:2}}; B[6]={{remaining:3}};
IND.builds=[
  {{id:1, product_type_id:100, stage:"planned"}},          // self → excluded
  {{id:2, product_type_id:100, stage:"planned"}},          // counted (7)
  {{id:3, product_type_id:100, stage:"building"}},         // counted (4)
  {{id:4, product_type_id:100, stage:"built"}},            // counted (6)
  {{id:5, product_type_id:100, stage:"listed"}},           // counted (2)
  {{id:6, snapshot:{{product:{{type_id:100}}}}, stage:"building"}},  // fallback (3)
  {{id:7, product_type_id:200, stage:"planned"}},          // other product
  {{id:8, product_type_id:100, stage:"sold"}}              // sold → excluded
];
const note=_buyBidsNote(b, 600);
assert(note.includes("Other builds of this product: 5"), note);
assert(note.includes("22 unsold units between them"), note);
""")

    def test_buy_bids_note_sibling_singular_and_product_guard(self):
        bb = "{n_bids:1, best_bid:500, total_qty:5, bids:[{qty:5,unit_price:500}]}"
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
B[2]={{remaining:1}};
IND.builds=[{{id:2, product_type_id:100}}];   // stage stub defaults to "planned"
const note=_buyBidsNote(b, 600);
assert(note.includes("Other builds of this product: 1"), note);
assert(note.includes("1 unsold unit between them"), note);
// Build with no product at all → the sibling block is skipped entirely, even
// when a product-less sibling exists (undefined product must not match).
B[9]={{cpu:0, remaining:10, bids:{bb}}};
IND.builds=[{{id:8, stage:"planned"}}];
const note2=_buyBidsNote({{id:9}}, 600);
assert(!note2.includes("Other builds"), note2);
assert(note2.includes("A bid is not a sale"), note2);
""")

    def test_buy_bids_note_combined_fill_promise_when_too_big_and_covered(self):
        # Bid too big for this batch + sibling stock that together covers the
        # smallest real bid → the note promises a combined fill. With
        # smallest_bid_qty known it names the board-wide target.
        bb = ("{n_bids:1, best_bid:500, total_qty:20, smallest_bid_qty:20, "
              "bids:[{qty:20,unit_price:500}]}")
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb}}};
B[2]={{remaining:12}};
IND.builds=[{{id:2, product_type_id:100, stage:"listed"}}];
const note=_buyBidsNote(b, 600);
assert(note.includes("Together with this batch's 10 units"), note);
assert(note.includes("you could fill the smallest bid on the board (20 units)"), note);
""")
        # Old payload without smallest_bid_qty: fall back to the smallest bid
        # shown, worded as such (the board may hold smaller ones off-window).
        bb2 = "{n_bids:1, best_bid:500, total_qty:20, bids:[{qty:20,unit_price:500}]}"
        _buy_note_js(f"""
const b={{id:1, product_type_id:100}};
B[1]={{cpu:0, remaining:10, bids:{bb2}}};
B[2]={{remaining:12}};
IND.builds=[{{id:2, product_type_id:100, stage:"built"}}];
const note=_buyBidsNote(b, 600);
assert(note.includes("you could fill the smallest bid shown (20 units)"), note);
""")

    def test_buy_bids_note_combined_fill_promise_gated_off(self):
        # No promise unless the bid is too big for THIS batch AND the combined
        # units actually cover a real bid — otherwise we'd re-introduce the
        # over-claims v1.173.12 removed.
        _buy_note_js("""
// Combined units short of the target → no fill promise.
const b={id:1, product_type_id:100};
B[1]={cpu:0, remaining:10, bids:{n_bids:1, best_bid:500, total_qty:20, smallest_bid_qty:20, bids:[{qty:20,unit_price:500}]}};
B[2]={remaining:5};
IND.builds=[{id:2, product_type_id:100, stage:"listed"}];
let note=_buyBidsNote(b, 600);
assert(note.includes("Other builds of this product: 1"), note);   // info line stays
assert(!note.includes("you could fill"), note);
// The batch alone already fits the smallest bid (soft wording) → no promise.
B[1]={cpu:0, remaining:10, bids:{n_bids:1, best_bid:500, total_qty:20, smallest_bid_qty:5, bids:[{qty:20,unit_price:500}]}};
note=_buyBidsNote(b, 600);
assert(note.includes("does fit this batch"), note);
assert(!note.includes("you could fill"), note);
// Batch covers a bid on its own (not tooBig) → no promise.
B[1]={cpu:0, remaining:10, bids:{n_bids:1, best_bid:500, total_qty:5, bids:[{qty:5,unit_price:500}]}};
note=_buyBidsNote(b, 600);
assert(!note.includes("you could fill"), note);
// No siblings at all → nothing to fill together, even when tooBig.
IND.builds=[];
B[1]={cpu:0, remaining:10, bids:{n_bids:1, best_bid:500, total_qty:20, smallest_bid_qty:20, bids:[{qty:20,unit_price:500}]}};
note=_buyBidsNote(b, 600);
assert(note.includes("none can take this batch"), note);
assert(!note.includes("you could fill"), note);
""")

    def test_note_rendered_in_planned_built_and_listed(self):
        fn = _sim_fn("_insightInner")
        # Every call passes a listing price to compare against.
        assert fn.count("note:_buyBidsNote(b,") >= 8  # planned×2, ready×1, built×3, listed×2
        for stage in ('stage==="planned"', 'stage==="built"',
                      'stage==="listed"', 'stage==="building"'):
            assert stage in fn

    def test_ready_outlook_carries_the_note(self):
        fn = _sim_fn("_insightInner")
        ready = fn[fn.index('stage==="building"'):fn.index('stage==="built"')]
        assert "note:_buyBidsNote(b, o.price)" in ready
        # The outlook must actually expose the listing price (r is local to it).
        outlook = _sim_fn("_readyOutlook")
        assert "price:r.price" in outlook
        assert outlook.count("price:r.price") == 2  # dump + list returns

    def test_tile_flag_shows_buy_bid_win_only(self):
        flag = _sim_fn("_tileActionFlag")
        assert "buybid" in flag and "_buyBidsRead(b, listPrice)" in flag
        assert "bb.gain>0" in flag
        # Listed actions (re-price/dump/contracts/under-BE) take precedence.
        assert flag.index('r.v.action') < flag.index("buybid")
        assert 'buybid:"Buy bid"' in _IND_JS
        assert ".ind-tile-action.buybid" in _CSS

    def test_tile_flag_wired_for_planned_built_and_listed(self):
        tile = _sim_fn("_buildTileHtml")
        assert '_tileActionFlag(b)' in tile
        for marker in ('if(stage==="planned")', 'else if(stage==="built")',
                       'else if(stage==="listed")'):
            branch = tile[tile.index(marker):tile.index(marker) + 900]
            assert "tileFlag" in branch and "ind-tile-action" in branch
        assert "_prefetchTileFlags(box, [].concat(buckets.planned||[], buckets.built||[], buckets.listed||[]))" in _IND_JS
        render = _sim_fn("_renderTileFlag")
        assert '["planned","built","listed"].includes(tile.dataset.stage)' in render
