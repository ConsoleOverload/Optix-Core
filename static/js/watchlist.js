// Watchlist: instruments starred in the picker, with their latest price. Kept in this browser.
import { S, emit, getPref, setPref } from './state.js';
import { api } from './api.js';
import { warm, pollingPaused } from './market.js';
import { $, esc, px, pct, tone, setHtml } from './util.js';

const MAX = 12, last = {};
let choose = () => {};
export const watched = () => (getPref('watch', '') || '').split(',').filter(s => S.inst[s]);
/** What the watchlist shows, for the preview in the bar at the top. */
export const watchQuotes = () => watched().filter(s => last[s]).map(s => ({ sym: s, spot: last[s].spot, desk: S.inst[s].desk, ch: last[s].prev_close ? (last[s].spot / last[s].prev_close - 1) * 100 : null }));
export function toggleWatch(sym) {
  const l = watched(), on = !l.includes(sym);
  if (on && l.length >= MAX) return null;
  setPref('watch', (on ? [...l, sym] : l.filter(s => s !== sym)).join(','));
  emit('watchlist');
  if (on) refresh();
  return on;
}

export function initWatchlist(select) {
  choose = select;
  $('#watch').addEventListener('click', e => { const b = e.target.closest('[data-watch]'); if (b) choose(b.dataset.watch); });
  for (const ev of ['pointerover', 'pointerdown', 'focusin']) $('#watch').addEventListener(ev, e => { const b = e.target.closest('[data-watch]'); if (b) warm(b.dataset.watch); }, { passive: true });
  renderWatchlist();
  refresh();
  setInterval(() => { if (!pollingPaused() && S.view === 'terminal') refresh(); }, 15000);
}

let busy = false;
async function refresh() {
  const l = watched();
  if (busy || !l.length) return;
  busy = true;
  await Promise.all(l.map(async s => { try { last[s] = await api('GET', '/api/quote?sym=' + encodeURIComponent(s)); } catch { /* keep the last price */ } }));
  busy = false;
  renderWatchlist();
}

export function renderWatchlist() {
  const box = $('#watch'), l = watched();
  box.hidden = !l.length;
  setHtml(box, l.map(s => {
    const q = last[s], ch = q && q.prev_close ? (q.spot / q.prev_close - 1) * 100 : null;
    return `<button type="button" class="chip" data-watch="${esc(s)}" aria-pressed="${s === S.und}"><b>${esc(s)}</b> ${q ? `<span class="num">${px(q.spot, S.inst[s].desk)}</span>` : '<span class="faint">…</span>'} ${ch == null ? '' : `<span class="num ${tone(ch)}">${pct(ch, 1)}</span>`}${q && q.stale ? ' <span class="faint">old</span>' : ''}</button>`;
  }).join(''));
}
