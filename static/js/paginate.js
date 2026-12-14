// ── Table pagination ──────────────────────────────────────────────────────────
// Every card / panel table in the app (Mining, Stats, Research, Character, the
// build ledger, price history…) shows one page of rows at a time with a pager
// under it, instead of running on for screens. It works on the rendered DOM: a
// MutationObserver notices tables as the tabs render them, so a renderer only
// has to emit a plain table. The big scanner tables (#tbl, #arb-tbl, #ind-tbl,
// #track-table) are the page itself and are left alone; so is any table marked
// data-no-page.
//
// The page survives a re-render of the same table (a background refresh) and
// goes back to the first one when the sort or the row count changes (a sort
// click, a filter). Rows per page is one setting for the whole app.

const PAGE_SIZES = [5, 10, 25, 50];
const PAGE_SIZE_DEFAULT = 5;
const _PAGE_TABLES = "table.ledger-table, table.ph-table, .char-card-scroll > table";
// Wrappers that scroll or frame a table: the pager goes after them, not inside.
const _PAGE_WRAPS = ".stats-table-wrap, .ph-table-wrap, .char-card-scroll, .ledger-scroll";
const _pageState = new Map();   // table key → {page, sig}

function tablePageSize(){
  const n = typeof getPref==="function" ? +getPref("table_page_size", PAGE_SIZE_DEFAULT) : PAGE_SIZE_DEFAULT;
  return PAGE_SIZES.includes(n) ? n : PAGE_SIZE_DEFAULT;
}

// Rows that page: not the totals row, not an empty-state row, not a row the
// renderer itself hid.
function _pageRows(table){
  const tb = table.tBodies[0]; if(!tb) return [];
  return [...tb.rows].filter(tr => !tr.classList.contains("total") && !tr.classList.contains("ledger-total")
    && !tr.classList.contains("hidden") && !tr.querySelector("td.ledger-empty"));
}

function _pageHeadText(table, withArrows){
  const t = table.tHead ? table.tHead.textContent : "";
  return (withArrows ? t : t.replace(/[▾▴▲▼]/g, "")).replace(/\s+/g, " ").trim();
}

// Which table this is, stable across re-renders: an explicit data-page-key, else
// the nearest id above it plus its column names.
function _pageKey(table){
  if(table.dataset.pageKey) return table.dataset.pageKey;
  const host = table.id ? table : table.parentElement && table.parentElement.closest("[id]");
  return (host ? host.id : "") + "|" + _pageHeadText(table, false);
}

function _pagerAnchor(table){
  const w = table.parentElement;
  return w && w.matches(_PAGE_WRAPS) && w.children.length===1 ? w : table;
}

function _pagerHtml(page, pages, from, to, total, size){
  const b = (pg, label, tip, off) =>
    `<button type="button" class="tbl-pg-btn" data-pg="${pg}" aria-label="${tip}" data-tip="${tip}"${off?" disabled":""}>${label}</button>`;
  return b("first", "«", "First page", page===0) + b("prev", "‹", "Previous page", page===0)
    + `<span class="tbl-pg-info">${from}–${to} <span class="tbl-pg-of">of ${total}</span></span>`
    + b("next", "›", "Next page", page>=pages-1) + b("last", "»", "Last page", page>=pages-1)
    + `<label class="tbl-pg-size" data-tip="Rows per page, for every table">Rows <select class="tbl-pg-sel">${
        PAGE_SIZES.map(n => `<option value="${n}"${n===size?" selected":""}>${n}</option>`).join("")}</select></label>`;
}

// Show the current page of one table and keep its pager in step. Idempotent:
// running it again on an unchanged table touches nothing.
function paginateTable(table){
  const anchor = _pagerAnchor(table);
  let pager = anchor.nextElementSibling;
  if(pager && !pager.classList.contains("tbl-pager")) pager = null;
  const rows = _pageRows(table), size = tablePageSize();
  if(table.hasAttribute("data-no-page") || rows.length <= size){
    rows.forEach(tr => tr.classList.contains("pg-off") && tr.classList.remove("pg-off"));
    if(pager) pager.remove();
    return;
  }
  const key = _pageKey(table), sig = _pageHeadText(table, true) + "|" + rows.length;
  let st = _pageState.get(key);
  if(!st || st.sig !== sig){ st = {page:0, sig}; _pageState.set(key, st); }
  const pages = Math.ceil(rows.length / size);
  st.page = Math.max(0, Math.min(st.page, pages - 1));
  const lo = st.page * size, hi = lo + size;
  rows.forEach((tr, i) => {
    const off = i < lo || i >= hi;
    if(off !== tr.classList.contains("pg-off")) tr.classList.toggle("pg-off", off);
  });
  if(!pager){
    pager = document.createElement("div");
    pager.className = "tbl-pager";
    pager.setAttribute("role", "navigation");
    pager.setAttribute("aria-label", "Table pages");
    anchor.after(pager);
  }
  pager._pgTable = table;
  const html = _pagerHtml(st.page, pages, lo + 1, Math.min(hi, rows.length), rows.length, size);
  if(pager._pgHtml !== html){ pager.innerHTML = html; pager._pgHtml = html; }
}

function paginateAll(root){
  (root || document).querySelectorAll(_PAGE_TABLES).forEach(paginateTable);
  // A pager whose table was re-rendered away (into an empty state, say) goes too.
  document.querySelectorAll(".tbl-pager").forEach(p => {
    const t = p._pgTable;
    if(!t || !t.isConnected || _pagerAnchor(t) !== p.previousElementSibling) p.remove();
  });
}

function _pageGo(pager, where){
  const table = pager._pgTable; if(!table || !table.isConnected) return;
  const st = _pageState.get(_pageKey(table)); if(!st) return;
  const pages = Math.ceil(_pageRows(table).length / tablePageSize());
  st.page = where==="first" ? 0 : where==="last" ? pages - 1
          : where==="prev" ? st.page - 1 : st.page + 1;
  paginateTable(table);
}

// A new rows-per-page keeps the first row you were looking at on screen.
function _pageResize(size){
  if(!PAGE_SIZES.includes(size)) return;
  const old = tablePageSize();
  _pageState.forEach(st => { st.page = Math.floor(st.page * old / size); });
  if(typeof setPref==="function") setPref("table_page_size", size);
  paginateAll();
}

// Whether a DOM change can add, drop or reorder table rows: rows or tables
// added or removed, or a table section's children changed. Everything else (a
// chart redrawing its tooltip on every mouse move, a ticking countdown, our own
// pager) is ignored, so the observer costs nothing while you hover a chart.
const _PAGE_TAGS = new Set(["TABLE", "TBODY", "THEAD", "TFOOT", "TR"]);
function _pageHasTable(n){
  return n.nodeType===1 && (_PAGE_TAGS.has(n.tagName) || (n.firstElementChild && !!n.querySelector("table")));
}
function _pageRelevant(r){
  if(r.type!=="childList") return false;
  const t = r.target;
  if(t.nodeType!==1 || (t.closest && t.closest(".tbl-pager, svg"))) return false;
  if(_PAGE_TAGS.has(t.tagName)) return true;
  for(const n of r.addedNodes) if(_pageHasTable(n)) return true;
  for(const n of r.removedNodes) if(_pageHasTable(n)) return true;
  return false;
}

(function wirePagination(){
  if(typeof document==="undefined" || !document.addEventListener) return;
  document.addEventListener("click", e => {
    const btn = e.target.closest && e.target.closest(".tbl-pager .tbl-pg-btn");
    if(btn && !btn.disabled) _pageGo(btn.closest(".tbl-pager"), btn.dataset.pg);
  });
  document.addEventListener("change", e => {
    if(e.target.classList && e.target.classList.contains("tbl-pg-sel")) _pageResize(+e.target.value);
  });
  if(typeof MutationObserver==="undefined") return;
  let queued = false;
  const run = () => { queued = false; paginateAll(); };
  new MutationObserver(recs => {
    if(queued) return;
    if(!recs.some(_pageRelevant)) return;
    queued = true;
    requestAnimationFrame(run);
  }).observe(document.body || document.documentElement, {childList:true, subtree:true});
})();
