"""Frontend-wiring checks for per-blueprint notes in the Industry Planner.

Notes are a purely client-side feature riding on the existing per-key pref path
(``ind.notes`` — a ``{blueprint_id: text}`` blob, like ``ind.hidden_bps``), so
there is no new server endpoint to exercise. FRONTEND_SOURCE is index.html + all
JS bundled, so these assert the marker, the editor and the persistence are wired
without needing a browser. The dict-valued pref round-trip itself is covered by
tests/test_multiuser.py::test_object_valued_pref_roundtrips."""
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
lp_web = importlib.import_module("lp-web")


def test_note_state_and_helpers_present():
    src = lp_web.FRONTEND_SOURCE
    # State bucket + the read/write helpers.
    assert "notes:{}" in src
    assert "function indNote(" in src
    assert "function setIndNote(" in src
    # Writes go through the one pref funnel under ind.notes.
    assert "setPref('ind.notes'" in src


def test_note_marker_in_item_cell():
    src = lp_web.FRONTEND_SOURCE
    # A 📝 marker is appended to the Item cell when a note exists, carrying the
    # note text as a hover tooltip.
    assert "ind-note-mark" in src
    assert "indNote(r.blueprint_id)" in src


def test_note_editor_in_detail_panel():
    src = lp_web.FRONTEND_SOURCE
    # The detail panel exposes an editable textarea that autosaves on input.
    assert "ind-d-note-box" in src
    assert "setIndNote(d.blueprint_id" in src


def test_notes_restored_on_boot():
    src = lp_web.FRONTEND_SOURCE
    # loadSettings applies the stored ind.notes blob back into IND.notes.
    assert "ind.notes" in src
    assert "IND.notes=nt" in src


def test_notes_cloned_on_boot_not_aliased():
    src = lp_web.FRONTEND_SOURCE
    # The restored blob is deep-cloned, never aliased to the SETTINGS.prefs mirror
    # — otherwise the first edit mutates the mirror in place and setPref's
    # unchanged-check silently drops the write (notes stop saving). See
    # tests/test_pref_note_persistence.py for the behavioural proof.
    assert "JSON.parse(JSON.stringify(ind.notes))" in src


def test_note_save_shows_toast():
    src = lp_web.FRONTEND_SOURCE
    # A transient "Note saved" / "Note cleared" toast confirms the background save.
    assert 'id="app-toast"' in src
    assert "function showToast(" in src
    assert 'showToast("Note saved")' in src or "showToast(emptied" in src


def test_note_has_clear_button():
    src = lp_web.FRONTEND_SOURCE
    # A Clear button wipes the blueprint's note (only shown when a note exists).
    assert "ind-d-note-clear" in src
    # It clears the textarea and persists the empty note through the same path.
    assert 'noteBox.value=""' in src


def test_note_callout_heads_the_side_column():
    # The note is read before deciding: it is the first thing in the side column,
    # level with the sell decision on wide screens, and ordered first when the
    # layout stacks on narrow ones.
    js = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "static", "js", "ind.js"), encoding="utf-8").read()
    side = js.index('<aside class="ind-d-side">')
    assert side < js.index('<div class="ind-d-note"') < js.index("${alertsHtml}")
    src = lp_web.FRONTEND_SOURCE
    assert ".ind-d-layout .ind-d-note { order:1; }" in src


def test_row_preview_hidden_while_its_panel_is_open():
    # The open panel already shows the note; the row line would duplicate it.
    assert "tr.ind-active .ind-note-mark { display:none; }" in lp_web.FRONTEND_SOURCE


def test_note_callout_collapses_with_add_button():
    src = lp_web.FRONTEND_SOURCE
    # Empty note → callout hidden, "Add note" header action opens it.
    assert "ind-d-note-add" in src
    assert "📝 Add note" in src
    assert "showNote(" in src
    # The box grows to fit the whole note (no inner scrollbar).
    assert "fitNote" in src


def test_row_shows_note_preview_text():
    src = lp_web.FRONTEND_SOURCE
    # The table row shows the note's opening words, not just a tiny icon.
    assert "ind-note-ico" in src
    assert "-webkit-line-clamp:2" in src       # up to two lines, not a lone icon
    # Edits patch the preview in place — never renderIndTable(), which rebuilds
    # the open panel and steals focus from the note box after one keystroke.
    assert "function indRefreshNoteMarks(" in src
    assert "indRefreshNoteMarks(d.blueprint_id)" in src
