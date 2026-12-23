"""Consistency batch for the static/ frontend (2026-12 review findings).

Seven convergence items, each guarded here:

1. Token plumbing — ``var(--text)`` never existed (the fg token is ``--fg``),
   ``--c8a040`` was a typo for ``--gold``, ``--orange``/``--amber`` fallbacks
   were dead (amber is now a real token), and raw ``#c8a040`` duplicated the
   gold token value outside ``:root``.
2. ``authEsc`` lives in shared.js (loaded before every module) instead of a
   char.js-local copy; lp.js's three innerHTML sinks escape through it.
3. Contracts per-unit headline prices use ``fmtISKFull``; aggregates stay
   ``fmtISK`` (the ISK rule, shared.js).
4. Accessibility floor — a global ``:focus-visible`` ring, a universal
   reduced-motion block, and explicit focus cues for the two controls whose
   base rules kill the UA ring without a replacement.
5. Copy convergence — ``(s)`` plurals became the ``${n===1?"":"s"}`` ternary,
   ind.js error alerts became toasts, the delete confirm names "your stats",
   and ellipses attach without a preceding comma-space.
6. (covered by the guards above — convention comments ship with the code)
7. Em-dash hygiene — user-facing copy never uses ``—`` as a connector;
   prose dashes are colon/comma/semicolon/period, and the only em dashes
   left in strings are null/unknown placeholders (allowlisted below).
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_CSS = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")
_INDEX = (_ROOT / "static" / "index.html").read_text(encoding="utf-8")
_SHARED = (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")
_LP = (_ROOT / "static" / "js" / "lp.js").read_text(encoding="utf-8")
_CHAR = (_ROOT / "static" / "js" / "char.js").read_text(encoding="utf-8")
_IND = (_ROOT / "static" / "js" / "ind.js").read_text(encoding="utf-8")
_CONTRACTS = (_ROOT / "static" / "js" / "contracts.js").read_text(encoding="utf-8")
_COMBAT = (_ROOT / "static" / "js" / "combat.js").read_text(encoding="utf-8")


# ── 1. Token plumbing ──────────────────────────────────────────────────────

def test_no_var_text_references():
    # The foreground token is --fg; var(--text) silently fell back to nothing.
    assert "var(--text" not in _CSS


def test_no_c8a040_typo_variable():
    # var(--c8a040, …) was a typo for var(--gold); the bare hex stayed token-free.
    assert "var(--c8a040" not in _CSS
    assert ".ind-d-grid b.bp-buy { color:var(--gold); }" in _CSS


def test_amber_defined_exactly_once():
    assert _CSS.count("--amber:") == 1
    assert "--amber:#d9a441" in _CSS


def test_no_orange_references():
    # --orange was never defined; the lone site converged onto --amber.
    assert "var(--orange" not in _CSS


def test_only_dynamic_custom_props_keep_fallbacks():
    # Every other token is defined in :root, so a fallback there is dead code.
    # --wc / --cmb-dmg are set inline by abyss.js — their fallbacks are real.
    # The allowlist is deliberately strict: a new fallback must be a conscious
    # decision (and get added here) rather than drift back in silently.
    names = set(re.findall(r"var\(--([a-z0-9-]+),", _CSS))
    assert names <= {"wc", "cmb-dmg"}


def test_gold_hex_only_in_root_definitions():
    # #c8a040 duplicates --gold; outside :root it must go through the token.
    for line in _CSS.splitlines():
        if "#c8a040" in line:
            assert line.lstrip().startswith("--"), line


# ── 2. authEsc promotion + lp.js sinks ─────────────────────────────────────

def test_authesc_defined_in_shared():
    assert "function authEsc(" in _SHARED


def test_char_does_not_redefine_authesc():
    assert "function authEsc(" not in _CHAR


def test_shared_loads_before_consumers():
    i = _INDEX.index('src="/static/js/shared.js')
    assert i < _INDEX.index('src="/static/js/lp.js')
    assert i < _INDEX.index('src="/static/js/char.js')


@pytest.fixture(scope="module")
def node():
    exe = shutil.which("node")
    if not exe:
        pytest.skip("node not installed")
    return exe


def _run_node(node, *snippets):
    script = "\n".join(snippets)
    out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                         timeout=20, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_authesc_escapes_the_dangerous_four(node):
    # Brace-match authEsc out of shared.js and exercise it directly.
    start = _SHARED.index("function authEsc(")
    depth, i = 0, _SHARED.index("{", start)
    while i < len(_SHARED):
        if _SHARED[i] == "{":
            depth += 1
        elif _SHARED[i] == "}":
            depth -= 1
            if depth == 0:
                break
        i += 1
    fn = _SHARED[start:i + 1]
    out = _run_node(node, fn,
                    'process.stdout.write(authEsc(\'<a href="x">&\'));')
    assert out == "&lt;a href=&quot;x&quot;&gt;&amp;"
    # null/undefined must render as the empty string, not "null".
    out2 = _run_node(node, fn,
                     'process.stdout.write("|" + authEsc(null) + "|" +'
                     ' authEsc(undefined) + "|");')
    assert out2 == "|||"


def test_lp_escapes_all_three_innerhtml_sinks():
    assert 'authEsc(corp)' in _LP                 # scan status line
    assert 'authEsc(d.corp_name)' in _LP          # corp pill
    assert 'authEsc(c.name)' in _LP               # corp dropdown
    # The half-escape (only "<") is gone — authEsc covers & too.
    assert '.replace(/</g,"&lt;")' not in _LP


# ── 3. ISK rule in contracts ───────────────────────────────────────────────

def test_headline_unit_prices_use_full_isk():
    assert "fmtISKFull(o.exit_price)" in _CONTRACTS   # contract sell-at
    assert "fmtISKFull(f.price)" in _CONTRACTS        # BPC copy price
    assert "fmtISKFull(o.unit_price)" in _CONTRACTS   # BPC market exit


def test_aggregates_stay_short_isk():
    # The rule's boundary: totals/capital stay fmtISK (compact, table-friendly).
    assert "fmtISK(o.capital)" in _CONTRACTS
    assert "fmtISK(o.unit_cost)" in _CONTRACTS


# ── 4. Accessibility floor ─────────────────────────────────────────────────

def test_global_focus_ring():
    m = re.search(r":focus-visible\s*\{([^}]*)\}", _CSS)
    assert m
    rule = m.group(1).replace(" ", "")
    assert "outline:2pxsolidvar(--cyan)" in rule
    assert "outline-offset:2px" in rule


def test_universal_reduced_motion_block():
    m = re.search(r"@media \(prefers-reduced-motion: reduce\) \{\s*\*, \*::before,"
                  r" \*::after \{([^}]*)\}", _CSS)
    assert m
    body = m.group(1).replace(" ", "")
    assert "animation-duration:.01ms!important" in body
    assert "animation-iteration-count:1!important" in body
    assert "transition-duration:.01ms!important" in body
    assert "scroll-behavior:auto!important" in body


def test_slider_keeps_a_focus_cue():
    # Base .bp-sim-slider rule sets outline:none — the ring must be explicit.
    assert ".bp-sim-slider:focus-visible" in _CSS


def test_notes_textarea_keeps_a_focus_cue():
    assert ".notes-editor-body textarea:focus-visible" in _CSS


# ── 5. Copy convergence ────────────────────────────────────────────────────

def test_no_s_paren_plurals_left():
    # ind.js + char.js converged on the ${n===1?"":"s"} ternary model.
    # Comment-only lines are skipped so a doc comment quoting the old style
    # doesn't false-positive the guard.
    for src, name in ((_IND, "ind.js"), (_CHAR, "char.js")):
        for line in src.splitlines():
            t = line.lstrip()
            if t.startswith(("//", "/*", "*")):
                continue
            assert "run(s)" not in line and "unit(s)" not in line, (name, line)


def test_ternary_model_used():
    assert 'run${job.runs===1?"":"s"}' in _IND
    assert 'unit${remain===1?"":"s"}' in _IND


def test_ind_errors_are_toasts_not_alerts():
    assert "alert(res.error)" not in _IND
    # A floor, not an exact count: new error paths may legitimately join
    # the toast model without breaking the guard.
    assert _IND.count("showToast(res.error)") >= 3


def test_delete_confirm_names_the_stats():
    assert "tracked realized profit from your stats" in _IND


def test_ellipses_attach_without_comma_space():
    assert '", …"' not in _COMBAT
    assert '", …"' not in _LP


# ── 6. Em-dash hygiene ──────────────────────────────────────────────────────

_DASH = "\u2014"

# Placeholders where the dash IS the value (a null/unknown marker), not prose
# punctuation. Everything else inside a string literal is a connector and must
# be colon/comma/semicolon/period. A new em dash in copy needs a ruling first:
# fix the punctuation, or add the line here with a comment saying why.
_JS_DASH_KEEPERS = {
    "ind.js": {127, 130, 4577},   # "— = no contract sale seen yet" tips
    "mining_sites.js": {433},     # "${v.grade} —" null grade cell
}


def _classify_js_line(line, state):
    """Walk one JS line tracking string/comment state; return [(col, kind)].

    kind is "str" for a dash inside a string literal, "comment" inside //
    or /* */. state carries the in_block flag across lines. Line-based and
    deliberately simple: it mirrors the triage classifier the sweep used.
    """
    res = []
    i, n = 0, len(line)
    quote = None
    in_block = state.get("in_block", False)
    while i < n:
        c = line[i]
        if in_block:
            if c == "*" and i + 1 < n and line[i + 1] == "/":
                in_block = False
                i += 2
                continue
            if c == _DASH:
                res.append((i, "comment"))
            i += 1
            continue
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
            elif c == _DASH:
                res.append((i, "str"))
            i += 1
            continue
        if c == "/" and i + 1 < n:
            nxt = line[i + 1]
            if nxt == "/":
                for j, ch in enumerate(line[i + 2:]):
                    if ch == _DASH:
                        res.append((i + 2 + j, "comment"))
                break
            if nxt == "*":
                in_block = True
                i += 2
                continue
        if c in ("'", '"', "`"):
            quote = c
        i += 1
    state["in_block"] = in_block
    return res


def _is_placeholder(line, col):
    """True when the dash at col is a null/unknown placeholder, not prose."""
    q = None
    for i in range(col - 1, -1, -1):
        if line[i] in ("'", '"', "`"):
            q = line[i]
            break
    if q:
        close = None
        i = col + 1
        while i < len(line):
            if line[i] == "\\":
                i += 2
                continue
            if line[i] == q:
                close = i
                break
            i += 1
        if close is not None:
            content = line[col + 1:close]
            if content.strip() in ("", _DASH):
                return True
            if len(content.strip()) <= 2 and _DASH in content:
                return True
    # HTML null cell: >—<
    before = line[max(0, col - 3):col]
    after = line[col + 1:col + 4]
    return bool(before.rstrip().endswith(">") and after.lstrip().startswith("<"))


def _js_prose_dash_lines(text):
    """Line numbers whose em dashes sit in string literals as prose."""
    state = {"in_block": False}
    prose = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        for col, kind in _classify_js_line(line, state):
            if kind == "str" and not _is_placeholder(line, col):
                prose.add(lineno)
    return prose


def test_no_prose_em_dashes_in_js():
    for path in sorted((_ROOT / "static" / "js").glob("*.js")):
        prose = _js_prose_dash_lines(path.read_text(encoding="utf-8"))
        allowed = _JS_DASH_KEEPERS.get(path.name, set())
        assert prose <= allowed, (path.name, sorted(prose - allowed))


def test_no_prose_em_dashes_in_index_html():
    # index.html has no allowlist: every dash there was a connector.
    prose = set()
    for lineno, line in enumerate(_INDEX.splitlines(), 1):
        if _DASH not in line or line.lstrip().startswith("<!--"):
            continue
        for m in re.finditer(re.escape(_DASH), line):
            if not _is_placeholder(line, m.start()):
                prose.add(lineno)
    assert not prose, sorted(prose)


def test_no_em_dash_in_css_content_strings():
    # style.css dashes are dev-facing comments; the only user-facing CSS
    # surface is content:, which must stay dash-free.
    for m in re.finditer(r"content:\s*([^;}]+)", _CSS):
        assert _DASH not in m.group(1), m.group(0)
