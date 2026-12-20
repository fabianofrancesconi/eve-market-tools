"""Card tables page five rows at a time (static/js/paginate.js).

The behaviour test drives the real script and stylesheet in headless Chromium
through the repo's Playwright install, and is skipped where that isn't set up.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "static" / "js"


def test_paginator_loaded_after_shared():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert html.index("/static/js/shared.js") < html.index("/static/js/paginate.js") < html.index("/static/js/lp.js")


def test_scanner_tables_not_paged():
    """The full-page scanners are the view itself; only card tables page."""
    src = (JS / "paginate.js").read_text(encoding="utf-8")
    sel = src.split("_PAGE_TABLES = ")[1].split(";")[0]
    for tid in ("#tbl", "#arb-tbl", "#ind-tbl", "#track-table"):
        assert tid not in sel
    assert "table.ledger-table" in sel and "const PAGE_SIZE_DEFAULT = 5;" in src


def test_ad_hoc_row_caps_gone():
    """Paging replaced the per-table "Show all N" toggles and silent caps."""
    mining = (JS / "mining.js").read_text(encoding="utf-8")
    sites = (JS / "mining_sites.js").read_text(encoding="utf-8")
    for gone in ("flowAll", "mine-flow-toggle", "sessions.slice(0,50)", "systems.slice(0,15)", "Showing the latest"):
        assert gone not in mining
    for gone in ("gradesAll", "msite-grades-more", "rows.slice(0,limit)"):
        assert gone not in sites


SCRIPT = r"""
const { chromium } = require(process.argv[2]);
const fs = require("fs");
const CSS = fs.readFileSync(process.argv[3], "utf8"), JSRC = fs.readFileSync(process.argv[4], "utf8");
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.setContent(`<!DOCTYPE html><html><head><style>${CSS}</style></head><body>
    <div id="host"></div><div id="ledger"><div id="ledger-scroll" class="ledger-scroll"></div></div></body></html>`);
  await page.evaluate(() => {
    window.PREFS = {};
    window.getPref = (k, d) => (k in PREFS ? PREFS[k] : d);
    window.setPref = (k, v) => { PREFS[k] = v; };
  });
  await page.addScriptTag({content: JSRC});
  const out = await page.evaluate(async () => {
    const tick = () => new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)));
    const host = document.getElementById("host");
    const render = (n, arrow) => {
      host.innerHTML = `<section class="stats-card"><div class="stats-table-wrap"><table class="ledger-table">
        <thead><tr><th>Name${arrow || ""}</th></tr></thead>
        <tbody>${Array.from({length:n}, (_, i) => `<tr><td>r${i + 1}</td></tr>`).join("")}
        <tr class="total"><td>Totals</td></tr></tbody></table></div></section>`;
    };
    const visible = () => [...host.querySelectorAll("tbody tr")].filter(tr => getComputedStyle(tr).display !== "none")
      .map(tr => tr.textContent.trim());
    const info = () => { const p = host.querySelector(".tbl-pager .tbl-pg-info"); return p ? p.textContent.replace(/\s+/g, " ").trim() : null; };
    const click = async pg => { host.querySelector(`.tbl-pager [data-pg="${pg}"]`).click(); await tick(); };
    const r = {};
    render(13, " ▾"); await tick();
    r.first = visible(); r.firstInfo = info();
    r.pagerAfterWrap = host.querySelector(".stats-table-wrap").nextElementSibling.classList.contains("tbl-pager");
    r.prevDisabled = host.querySelector('.tbl-pager [data-pg="prev"]').disabled;
    await click("next"); r.second = visible(); r.secondInfo = info();
    render(13, " ▾"); await tick(); r.afterRefresh = info();
    render(13, " ▴"); await tick(); r.afterSort = info();
    await click("last"); r.last = visible(); r.lastNextDisabled = host.querySelector('.tbl-pager [data-pg="next"]').disabled;
    render(9, " ▴"); await tick(); r.afterFilter = info();
    const sel = host.querySelector(".tbl-pg-sel"); sel.value = "10"; sel.dispatchEvent(new Event("change", {bubbles:true})); await tick();
    r.size10 = info(); r.pagerGoneAt10 = !host.querySelector(".tbl-pager"); r.pref = PREFS.table_page_size;
    sel.value = "5";
    PREFS.table_page_size = 5; render(4); await tick(); r.fewRows = info();
    render(12); await tick(); r.many = info();
    host.querySelector(".stats-table-wrap").innerHTML = "<div>No data</div>"; await tick();
    r.orphanRemoved = !host.querySelector(".tbl-pager");
    // A re-render that replaces only the wrapper's contents reuses the pager after it.
    const scroll = document.getElementById("ledger-scroll");
    const led = n => { scroll.innerHTML = `<table class="ledger-table"><thead><tr><th>Item</th></tr></thead><tbody>${
      Array.from({length:n}, (_, i) => `<tr><td>b${i}</td></tr>`).join("")}</tbody></table>`; };
    led(11); await tick(); led(11); await tick();
    r.ledgerPagers = document.querySelectorAll("#ledger .tbl-pager").length;
    // DOM churn that can't touch a table (a chart's tooltip on every mouse
    // move, a countdown) doesn't rescan the page; a new table does.
    let scans = 0; const orig = window.paginateAll;
    window.paginateAll = (...a) => { scans++; return orig(...a); };
    const junk = document.createElement("div"); document.body.appendChild(junk); await tick();
    scans = 0;
    for(let i = 0; i < 5; i++){
      junk.innerHTML = `<svg><g><text>${i}</text></g></svg><span>${i}</span>`; await tick();
    }
    r.idleScans = scans;
    junk.innerHTML = `<table class="ledger-table"><thead><tr><th>N</th></tr></thead><tbody>${"<tr><td>z</td></tr>".repeat(7)}</tbody></table>`;
    await tick();
    r.tableScans = scans; r.newTablePaged = !!junk.querySelector("table").nextElementSibling;
    window.paginateAll = orig;
    return r;
  });
  console.log(JSON.stringify(out));
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });
"""


def _playwright():
    node = shutil.which("node")
    mod = ROOT / "node_modules" / "@playwright" / "test"
    if not node or not mod.is_dir():
        pytest.skip("node / Playwright not installed")
    return node, str(mod)


def test_paging_in_browser(tmp_path):
    node, mod = _playwright()
    script = tmp_path / "run.js"
    script.write_text(SCRIPT)
    css, js = ROOT / "static" / "style.css", JS / "paginate.js"
    p = subprocess.run([node, str(script), mod, str(css), str(js)], capture_output=True, text=True, timeout=120, encoding="utf-8")
    if p.returncode and "Executable doesn't exist" in p.stderr:
        pytest.skip("Playwright browser not installed")
    assert p.returncode == 0, p.stderr
    r = json.loads(p.stdout.strip().splitlines()[-1])
    # Five rows a page; the totals row always shows.
    assert r["first"] == ["r1", "r2", "r3", "r4", "r5", "Totals"]
    assert r["firstInfo"] == "1–5 of 13" and r["prevDisabled"] and r["pagerAfterWrap"]
    assert r["second"] == ["r6", "r7", "r8", "r9", "r10", "Totals"] and r["secondInfo"] == "6–10 of 13"
    # A refresh keeps the page; a new sort goes back to the first.
    assert r["afterRefresh"] == "6–10 of 13"
    assert r["afterSort"] == "1–5 of 13"
    assert r["last"] == ["r11", "r12", "r13", "Totals"] and r["lastNextDisabled"]
    # A filter that changes the row count starts over.
    assert r["afterFilter"] == "1–5 of 9"
    # Rows per page is one remembered setting; a table that fits has no pager.
    assert r["pref"] == 10 and r["pagerGoneAt10"] and r["size10"] is None
    assert r["fewRows"] is None and r["many"] == "1–5 of 12"
    assert r["orphanRemoved"]
    assert r["ledgerPagers"] == 1
    assert r["idleScans"] == 0
    assert r["tableScans"] == 1 and r["newTablePaged"]
