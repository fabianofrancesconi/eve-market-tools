"""
The page itself must never scroll: every tab pins its layout to 100vh and scrolls
inside its own panes. With body at `overflow:hidden`, scrollIntoView() still
scrolled the page — clicking a Tracker tile slid the whole app (header included)
up by the panel's offset, which read as "the header shrinks". Verified in headless
Chromium: old CSS → window.scrollY 446, header at -446; clip → 0 / 0.
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_CSS = (_ROOT / "static" / "style.css").read_text(encoding="utf-8")
_SHARED = (_ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")


def _rule(selector):
    m = re.search(r"(?m)^\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", _CSS)
    assert m, selector
    return m.group(1)


def test_body_clips_instead_of_hiding():
    # hidden is still programmatically scrollable; clip is not.
    assert "overflow:clip" in _rule("body").replace(" ", "")


def test_html_hidden_so_body_clip_is_not_propagated():
    # Propagated to the viewport, clip would be treated as hidden again.
    assert "overflow:hidden" in _rule("html").replace(" ", "")


def test_stray_viewport_scroll_is_snapped_back():
    assert 'window.addEventListener("scroll"' in _SHARED
    assert "window.scrollTo(0, 0)" in _SHARED
