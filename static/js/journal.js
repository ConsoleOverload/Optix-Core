// Journal view: every closed, stopped, targeted and expiry-settled trade, with filters and export.
import { S } from './state.js';
import { clearJournal, setNote } from './trade.js';
import { dialog, toast } from './ui.js';
import { openReview } from './coach.js';
import { $, esc, icon, money, px, qty, tone, contract, shortDate, isoCode, duration, localDateTime, DESKS, cpLabel, strike, safeCell, toCsv, keepFocus } from './util.js';

export const KIND_NAMES = {
  manual: 'Manual exit', exit_all: 'Exit all', stop: 'Stop-loss', target: 'Target',
  expired_itm: 'Expired in the money', expired_otm: 'Expired worthless',
};
/** Exit type of a journal entry (older entries carry it only in their note text). */
export function classify(j) {
  if (j.settled) return j.x > 0 ? 'expired_itm' : 'expired_otm';
  if (KIND_NAMES[j.kind]) return j.kind;
  const n = String(j.n || '').toLowerCase();
  if (n.includes('stop')) return 'stop';
  if (n.includes('target')) return 'target';
  if (n.includes('exit all')) return 'exit_all';
  if (n.includes('expired') || n.includes('settled')) return j.x > 0 ? 'expired_itm' : 'expired_otm';
  return 'manual';
}

const F = { q: '', u: '', outcome: '', kind: '', ctype: '', from: '', to: '' };
let sort = { key: 't1', dir: 'desc' };
let limit = 100;
let bound = false;
let showFilters = false;      // phones only: filters start folded away

function filtered(dk) {
  const j = S.pf[dk].journal;
  const q = F.q.trim().toLowerCase();
  const from = F.from ? new Date(F.from + 'T00:00:00').getTime() : -Infinity;
  const to = F.to ? new Date(F.to + 'T23:59:59.999').getTime() : Infinity;
  const out = j.map((x, idx) => ({ x, idx })).filter(({ x }) => {
    if (F.u && x.u !== F.u) return false;
    if (F.outcome === 'win' && !(x.pl > 0)) return false;
    if (F.outcome === 'loss' && !(x.pl < 0)) return false;
    if (F.outcome === 'flat' && x.pl !== 0) return false;
    if (F.kind && classify(x) !== F.kind) return false;
    if (F.ctype === 'opt' && x.c === 'F') return false;
    if (F.ctype === 'perp' && x.c !== 'F') return false;
    if (x.t1 < from || x.t1 > to) return false;
    if (q && !`${contract(x)} ${x.n || ''} ${x.note || ''} ${KIND_NAMES[classify(x)]}`.toLowerCase().includes(q)) return false;
    return true;
  });
  const dir = sort.dir === 'asc' ? 1 : -1;
  const val = ({ x }) => sort.key === 'contract' ? contract(x) : sort.key === 'held' ? (x.t0 ? x.t1 - x.t0 : -1) : x[sort.key];
  out.sort((a, b) => { const p = val(a), r = val(b); return (p > r ? 1 : p < r ? -1 : 0) * dir; });
  return out;
}

/** After a change elsewhere. A note being typed is never interrupted: the table catches up afterwards. */
export function refreshJournal() {
  const a = document.activeElement;
  if (a && a.dataset && a.dataset.jnote) { stale = true; return; }
  renderJournal();
}
let stale = false;
export function renderJournal() { stale = false; keepFocus($('#view-journal'), draw); }
function draw() {
  const root = $('#view-journal'), dk = S.viewDesk, all = S.pf[dk].journal;
  const unds = [...new Set(all.map(x => x.u))].sort();
  if (F.u && !unds.includes(F.u)) F.u = '';
  root.innerHTML = `
    <div class="view-head"><div><h1 id="h-journal" tabindex="-1">Journal</h1>
      <p>Every closed trade on the ${DESKS[dk].name}: manual exits, stop-losses, targets and expiry settlements. Times are in your local time zone.</p></div>
      <div class="view-tools"><div class="seg" role="group" aria-label="Desk">${['IN', 'GL'].map(d => `<button type="button" data-desk="${d}" aria-pressed="${d === dk}">${DESKS[d].name}</button>`).join('')}</div></div></div>
    <section class="panel" aria-label="Trade journal">
      <form class="toolbar ${showFilters ? 'open' : ''}" id="jnFilters" role="search" aria-label="Filter the journal">
        <label class="field search">Search<span class="search-wrap">${icon('search')}<input class="input" type="search" name="q" value="${esc(F.q)}" placeholder="Contract, note or exit type" data-focus="jq"></span></label>
        <button type="button" class="btn btn-secondary phone-only" id="jnMoreF" aria-expanded="${showFilters}" aria-controls="jnFilters">${icon('sliders', 'ic-sm')}Filters${Object.entries(F).filter(([k, v]) => k !== 'q' && v).length ? ' on' : ''}</button>
        <label class="field">Instrument<select class="select" name="u"><option value="">All</option>${unds.map(u => `<option ${u === F.u ? 'selected' : ''}>${esc(u)}</option>`).join('')}</select></label>
        <label class="field">Outcome<select class="select" name="outcome">${[['', 'All'], ['win', 'Gains'], ['loss', 'Losses'], ['flat', 'Break-even']].map(([v, l]) => `<option value="${v}" ${v === F.outcome ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
        <label class="field">Exit type<select class="select" name="kind"><option value="">All</option>${Object.entries(KIND_NAMES).map(([v, l]) => `<option value="${v}" ${v === F.kind ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
        <label class="field">Contract<select class="select" name="ctype">${[['', 'All'], ['opt', 'Options'], ['perp', 'Perpetuals']].map(([v, l]) => `<option value="${v}" ${v === F.ctype ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
        <label class="field">From<input class="input" type="date" name="from" value="${esc(F.from)}"></label>
        <label class="field">To<input class="input" type="date" name="to" value="${esc(F.to)}"></label>
        <button type="reset" class="btn btn-quiet" id="jnReset">Reset filters</button>
      </form>
      <div class="summary-bar" id="jnSummary"></div>
      <div id="jnTable"></div>
    </section>`;
  root.querySelector('[aria-label="Desk"]').addEventListener('click', e => {
    const b = e.target.closest('[data-desk]'); if (b) { S.viewDesk = b.dataset.desk; limit = 100; renderJournal(); }
  });
  const form = $('#jnFilters');
  const sync = () => { const fd = new FormData(form); for (const k of Object.keys(F)) F[k] = String(fd.get(k) || ''); limit = 100; renderRows(); };
  form.addEventListener('input', e => { if (e.target.name === 'q') sync(); });
  form.addEventListener('change', sync);
  form.addEventListener('submit', e => e.preventDefault());
  form.addEventListener('reset', () => setTimeout(() => { for (const k of Object.keys(F)) F[k] = ''; limit = 100; renderJournal(); }, 0));
  if (!bound) { root.addEventListener('click', onClick); root.addEventListener('change', onNote);
    root.addEventListener('focusout', e => { if (stale && e.target.dataset.jnote) setTimeout(() => { if (S.view === 'journal') refreshJournal(); }, 0); });
    bound = true; }
  renderRows();
}

function renderRows() {
  const dk = S.viewDesk, all = S.pf[dk].journal, rows = filtered(dk);
  const net = rows.reduce((a, { x }) => a + x.pl, 0), wins = rows.filter(({ x }) => x.pl > 0).length;
  const active = Object.values(F).some(Boolean);
  $('#jnSummary').innerHTML = `<span>Showing <b>${rows.length}</b> of ${all.length} trade${all.length === 1 ? '' : 's'}${active ? ' (filtered)' : ''}</span>
    <span>Net <b class="${tone(net)}">${money(net, dk, { sign: true })}</b></span><span>${wins} gain${wins === 1 ? '' : 's'} · ${rows.length - wins} not</span>
    <span class="grow"></span>
    <button type="button" class="btn btn-secondary btn-sm" id="jnExport" ${rows.length ? '' : 'disabled'}>${icon('download', 'ic-sm')}Export ${rows.length} trade${rows.length === 1 ? '' : 's'}</button>
    <button type="button" class="btn btn-danger btn-sm" id="jnClear" ${all.length ? '' : 'disabled'}>${icon('trash', 'ic-sm')}Clear journal…</button>`;
  const th = (key, label, cls = '') => {
    const s = sort.key === key ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none';
    return `<th class="${cls}" scope="col" aria-sort="${s}"><button type="button" class="th-sort" data-jsort="${key}">${label}</button></th>`;
  };
  const box = $('#jnTable');
  if (!rows.length) {
    box.innerHTML = all.length
      ? `<div class="empty"><h3>No trades match these filters</h3><p>Change or reset the filters to see more of your ${all.length} trades.</p></div>`
      : `<div class="empty"><h3>Your journal is empty</h3><p>Closed positions, stop-loss and target exits, and contracts settled at expiry are recorded here automatically.</p><a class="btn btn-secondary" href="#/terminal">Go to the terminal</a></div>`;
    return;
  }
  const shown = rows.slice(0, limit);
  box.innerHTML = `<div class="ws-body free"><table class="tbl cards"><caption class="sr-only">Closed trades on the ${DESKS[dk].name}</caption><thead><tr>
      ${th('t1', 'Closed', 'l')}${th('contract', 'Contract', 'l')}<th class="c" scope="col">Side</th><th scope="col">Qty</th>
      <th scope="col">Entry</th><th scope="col">Exit</th><th scope="col" title="Brokerage, taxes and exchange fees, already taken off the P&amp;L">Charges</th>${th('pl', 'P&amp;L')}${th('held', 'Held')}
      <th class="l" scope="col">How it ended</th><th class="l" scope="col">Your note</th><th scope="col"><span class="sr-only">Review</span></th></tr></thead><tbody>
    ${shown.map(({ x, idx }) => {
      const kind = classify(x), why = String(x.n || '');
      return `<tr><td class="l" data-l="Closed">${esc(localDateTime(x.t1))}</td>
        <td class="l title"><div class="contract"><b>${esc(contract(x))}</b>${x.c === 'F' ? '<span class="pill">Perp</span>' : x.exp ? `<span class="pill">${esc(shortDate(x.exp))}</span>` : ''}</div></td>
        <td class="c" data-l="Side"><span class="tag-side ${x.q > 0 ? 'buy' : 'sell'}">${x.q > 0 ? 'BUY' : 'SELL'}</span></td>
        <td data-l="Qty">${qty(x.q, dk)}</td><td data-l="Entry">${px(x.e, dk)}</td><td data-l="Exit">${px(x.x, dk)}</td>
        <td data-l="Charges">${x.fee ? money(x.fee, dk, { dp: 2 }) : '—'}</td><td data-l="P&amp;L" class="${tone(x.pl)}">${money(x.pl, dk, { sign: true })}</td><td data-l="Held">${x.t0 ? duration(x.t1 - x.t0) : '—'}</td>
        <td class="l wide" data-l="How it ended"><span class="badge ${kind.startsWith('expired') ? 'brass' : kind === 'stop' ? 'neg' : kind === 'target' ? 'pos' : ''}">${KIND_NAMES[kind]}</span>
          ${why && !/^(manual exit|exit all)$/i.test(why) ? `<span class="sub-line" title="${esc(why)}">${esc(why.length > 70 ? why.slice(0, 68) + '…' : why)}</span>` : ''}</td>
        <td class="l wide" data-l="Note"><label class="sr-only" for="jn-${idx}">Note for ${esc(contract(x))}</label>
          <input class="input sm note-in" id="jn-${idx}" data-jnote="${idx}" maxlength="200" value="${esc(x.note || '')}" placeholder="Add a note"></td>
        <td class="act"><button type="button" class="btn btn-secondary btn-sm" data-jreview="${idx}" aria-label="Review ${esc(contract(x))}">Review</button></td></tr>`;
    }).join('')}</tbody></table></div>
    ${rows.length > limit ? `<div class="more-row"><button type="button" class="btn btn-secondary btn-sm" id="jnMore">Show ${Math.min(100, rows.length - limit)} more (${rows.length - limit} hidden)</button></div>` : ''}`;
}

function onClick(e) {
  const t = e.target.closest('button');
  if (!t) return;
  const dk = S.viewDesk;
  if (t.id === 'jnMoreF') {
    showFilters = !showFilters;
    $('#jnFilters').classList.toggle('open', showFilters);
    t.setAttribute('aria-expanded', String(showFilters));
  } else if (t.dataset.jsort) {
    const k = t.dataset.jsort;
    sort = sort.key === k ? { key: k, dir: sort.dir === 'asc' ? 'desc' : 'asc' } : { key: k, dir: k === 'contract' ? 'asc' : 'desc' };
    renderRows();
  } else if (t.dataset.jreview) openReview(dk, S.pf[dk].journal[+t.dataset.jreview]);
  else if (t.id === 'jnMore') { limit += 100; renderRows(); }
  else if (t.id === 'jnExport') exportRows(dk, filtered(dk).map(r => r.x));
  else if (t.id === 'jnClear') clearFlow(dk);
}

function onNote(e) {
  const el = e.target;
  if (!el.dataset.jnote) return;
  const dk = S.viewDesk, x = S.pf[dk].journal[+el.dataset.jnote];
  if (!x) return;
  const note = el.value.slice(0, 200).trim();
  if (note !== (x.note || '')) setNote(dk, x, note).catch(err => toast('Note not saved: ' + err.message, { kind: 'warn' }));      // the top bar shows Saving / Saved
}

async function clearFlow(dk) {
  const n = S.pf[dk].journal.length;
  const ok = await dialog({
    title: `Delete the ${DESKS[dk].name} journal?`,
    body: `<p>All <b>${n}</b> journal entr${n === 1 ? 'y' : 'ies'} on the <b>${DESKS[dk].name}</b> will be permanently deleted, including notes.
      Balances and open positions are not affected, but Analytics will no longer have this history.</p><p>This can't be undone. Export the journal first if you want a copy.</p>`,
    confirm: `Delete ${n} entr${n === 1 ? 'y' : 'ies'}`, tone: 'danger-solid', focus: 'cancel',
  });
  if (!ok) return;
  try { await clearJournal(dk); toast('Journal cleared.', { kind: 'info' }); } catch (e) { toast(e.message, { kind: 'warn' }); }
  renderJournal();
}

// ------------------------------------------------------------------ export (xlsx, falling back to csv)
const SHEETJS = {
  src: 'https://cdn.sheetjs.com/xlsx-0.20.3/package/dist/xlsx.full.min.js',
  integrity: 'sha384-EnyY0/GSHQGSxSgMwaIPzSESbqoOLSexfnSMN2AP+39Ckmn92stwABZynq1JyzdT',
};
let sheetJs = null;
/** Load the Excel writer once, on first export. The browser rejects it if a byte has changed. */
function loadSheetJs() {
  if (sheetJs) return sheetJs;
  sheetJs = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    const fail = why => { clearTimeout(timer); s.remove(); sheetJs = null; reject(new Error(why)); };
    const timer = setTimeout(() => fail('timeout'), 8000);
    s.src = SHEETJS.src;
    s.integrity = SHEETJS.integrity;
    s.crossOrigin = 'anonymous';
    s.onload = () => { if (!window.XLSX) return fail('unavailable'); clearTimeout(timer); resolve(window.XLSX); };
    s.onerror = () => fail('unavailable');
    document.head.appendChild(s);
  });
  return sheetJs;
}

async function exportRows(dk, list) {
  const D = DESKS[dk];
  const rows = list.map(x => ({
    'Closed (local time)': localDateTime(x.t1), 'Opened (local time)': x.t0 ? localDateTime(x.t0) : '', Desk: D.name, Currency: D.code,
    Underlying: x.u, Contract: contract(x), Type: cpLabel(x.c), Strike: x.c === 'F' ? '' : strike(x.K),
    Expiry: x.c === 'F' ? 'Perpetual' : (isoCode(x.exp) || x.expLabel || ''), Side: x.q > 0 ? 'BUY' : 'SELL', Quantity: Math.abs(x.q),
    'Entry price': +(+x.e).toFixed(6), 'Exit price': +(+x.x).toFixed(6), [`P&L (${D.code})`]: +(+x.pl).toFixed(2), [`Charges (${D.code})`]: +(+x.fee || 0).toFixed(2),
    'Held (hours)': x.t0 ? +((x.t1 - x.t0) / 36e5).toFixed(2) : '', 'Exit type': KIND_NAMES[classify(x)], 'Exit details': x.n || '', Note: x.note || '',
  }));
  const day = new Date().toISOString().slice(0, 10);
  let blob, name = `paper-desk-${D.code}-journal-${day}.xlsx`;
  try {
    const X = await loadSheetJs();
    const wb = X.utils.book_new();
    const safe = rows.map(r => Object.fromEntries(Object.entries(r).map(([k, v]) => [k, safeCell(v)])));
    X.utils.book_append_sheet(wb, X.utils.json_to_sheet(safe), 'Journal');
    blob = new Blob([X.write(wb, { bookType: 'xlsx', type: 'array' })], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  } catch {
    blob = new Blob(['\ufeff' + toCsv(rows)], { type: 'text/csv' });
    name = name.replace('.xlsx', '.csv');
  }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  toast(`Exported ${rows.length} trade${rows.length === 1 ? '' : 's'} matching your filters as ${name.endsWith('.csv') ? 'CSV (the Excel exporter could not load)' : 'an Excel file'}.`, { kind: 'success' });
}

// what main.js calls on the view on screen
export { renderJournal as render, refreshJournal as refresh };
