// Saving desks to the server (debounced, retried), server-side settlement requests, notices,
// equity snapshots and the one-off import of trades saved by the old localStorage version.
import { S, emit, getPref, setPref } from './state.js';
import { api, serverNow } from './api.js';
import { deskMetrics } from './pricing.js';
import { toast, sound } from './ui.js';

const DESK_IDS = ['IN', 'GL'];
const timers = {}, pending = {}, retryTimer = {}, running = {}, errors = {};
let leaving = false;

function status() {
  const error = DESK_IDS.map(d => errors[d]).find(Boolean) || null;
  const busy = DESK_IDS.some(d => pending[d] || running[d]);
  emit('save-status', { state: error ? 'error' : busy ? 'saving' : 'saved', error });
}

/** Use the server's copy of a desk. Ids handed out here since then (legs in the ticket) stay reserved. */
function adopt(dk, state) {
  const uid = (S.pf[dk] && S.pf[dk].uid) || 0;
  S.pf[dk] = { ...state, uid: Math.max(uid, state.uid || 0) };
}

/** Queue a save of one desk (debounced). */
export function save(dk) {
  pending[dk] = true;
  clearTimeout(timers[dk]);
  timers[dk] = setTimeout(() => doSave(dk), 400);
  status();
}

/** Save a desk now. One save per desk at a time: if one is running, this returns that one. */
function doSave(dk) {
  if (running[dk]) return running[dk];
  if (!pending[dk]) return Promise.resolve();
  pending[dk] = false;
  clearTimeout(retryTimer[dk]);
  running[dk] = sendDesk(dk).finally(() => {
    running[dk] = null;
    if (pending[dk] && !errors[dk]) { clearTimeout(timers[dk]); timers[dk] = setTimeout(() => doSave(dk), 50); }
    status();
  });
  status();
  return running[dk];
}

async function sendDesk(dk) {
  try {
    const d = await api('PUT', '/api/portfolio/' + dk, S.pf[dk]);
    errors[dk] = null;
    const settled = !!(d.events && d.events.length);
    if (!pending[dk]) adopt(dk, d.state);               // exactly what was stored
    else if (!settled) S.pf[dk].rev = d.state.rev;      // edited meanwhile: keep the edit, stay in step
    // edited while the server settled an expiry: the queued save is refused (409) and explained below
    if (settled) { announce(d.events); emit('portfolio', { desk: dk }); }
  } catch (e) {
    if (e.status === 409 && e.data && e.data.state) {
      // the desk changed elsewhere (another window, or an expiry settlement): adopt the
      // server's version rather than overwrite it, and say so
      pending[dk] = false;
      clearTimeout(timers[dk]);
      adopt(dk, e.data.state);
      errors[dk] = null;
      toast('This desk was updated in another window or by an expiry settlement, so your latest change was not saved. The current state has been loaded; please check it and repeat the change if needed.', { kind: 'warn', timeout: 14000 });
      emit('portfolio', { desk: dk });
    } else {
      pending[dk] = true;
      errors[dk] = e.message;
      retryTimer[dk] = setTimeout(() => doSave(dk), 5000);   // keep trying in the background
    }
  }
}

/** Wait until everything is saved, including a save already on its way. Stops at an error. */
export async function flushSaves() {
  await Promise.all(DESK_IDS.map(async dk => {
    clearTimeout(timers[dk]);
    if (running[dk]) await running[dk];
    while (pending[dk]) {
      clearTimeout(timers[dk]);
      await doSave(dk);
      if (errors[dk]) break;
    }
  }));
}
export const retrySaves = () => flushSaves();
export const hasUnsaved = () => DESK_IDS.some(d => pending[d] || running[d]);

/** Best-effort save while the page is closing. */
export function saveOnUnload() {
  if (leaving) return;
  leaving = true;
  for (const dk of DESK_IDS) {
    if (!pending[dk]) continue;
    fetch('/api/portfolio/' + dk, {
      method: 'PUT', keepalive: true, credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(S.pf[dk]),
    }).catch(() => {});
  }
}
export const isLeaving = () => leaving;

export function applyPortfolios(p) {
  // a desk edited since the request was sent keeps its edit; its own save sorts out any conflict
  for (const dk of DESK_IDS) if (p && p[dk] && !pending[dk] && !running[dk]) adopt(dk, p[dk]);
  emit('portfolio', {});
}

export function announce(events) {
  for (const e of events) {
    toast(e.text, { kind: e.kind === 'settled' ? 'warn' : 'info', timeout: 10000 });
    if (e.pl != null) sound(e.pl > 0 ? 'gain' : 'loss');
  }
  if (events.length) markNoticesSeen();
}

// ------------------------------------------------------------------ settlement (server decides)
let settleBusy = false, lastSettle = 0;
/** Ask the server to settle anything expired. The browser clock only triggers the check. */
export async function requestSettle(force = false) {
  if (settleBusy || (!force && serverNow() - lastSettle < 10000)) return;
  settleBusy = true; lastSettle = serverNow();
  try {
    await flushSaves();
    if (hasUnsaved()) return;      // the server is unreachable: settle once saving works again
    const d = await api('POST', '/api/portfolio/settle');
    applyPortfolios(d.portfolios);
    announce(d.events || []);
    if ((d.events || []).length) DESK_IDS.forEach(dk => recordEquity(dk, true));
  } catch (e) {
    toast('Could not check expired contracts: ' + e.message + ' It will retry automatically.', { kind: 'warn' });
  } finally { settleBusy = false; }
}

// ------------------------------------------------------------------ notices
const noticeKey = () => 'paperdesk.seen.' + (S.user ? S.user.id : '');
export function markNoticesSeen() { setPref(noticeKey(), String(serverNow())); }
export function showUnseenNotices() {
  const seen = +(getPref(noticeKey(), '0') || 0);
  const fresh = DESK_IDS.flatMap(dk => ((S.pf[dk] && S.pf[dk].notices) || []).filter(n => n.ts > seen));
  if (fresh.length) {
    toast(`While you were away: ${fresh.length} contract event${fresh.length > 1 ? 's' : ''}. Details are in the journal.`,
      { kind: 'warn', timeout: 12000 });
    fresh.slice(-3).forEach(n => toast(n.text, { kind: 'warn', timeout: 12000 }));
  }
  markNoticesSeen();
}

// ------------------------------------------------------------------ equity snapshots
const EVERY = 5 * 60e3, MAX_POINTS = 3000;
/**
 * Record desk equity at current marks. Only real values are stored: if any open position has no
 * price yet, nothing is recorded. Regular points every 5 minutes; after trades (force) at most
 * every 30 seconds.
 */
export function recordEquity(dk, force = false) {
  const s = S.pf[dk];
  const m = deskMetrics(dk);
  if (!s || !m || !m.known) return;
  const pts = (s.equity ||= []);
  const last = pts[pts.length - 1], now = serverNow();
  if (last && now - last.t < (force ? 30e3 : EVERY)) return;
  const r2 = v => Math.round(v * 100) / 100;
  pts.push({ t: now, eq: r2(m.eq), real: r2(m.real), upl: r2(m.upl) });
  if (pts.length > MAX_POINTS) pts.splice(0, pts.length - MAX_POINTS);
  save(dk);
}

// ------------------------------------------------------------------ legacy localStorage import
export function legacyData() {
  const out = {};
  for (const [old, dk] of [['IN', 'IN'], ['CX', 'GL']]) {
    try {
      const d = JSON.parse(localStorage.getItem('paperdesk.v2.' + old) || 'null');
      if (d && ((d.pos || []).length || (d.journal || []).length)) out[dk] = d;
    } catch { /* ignore corrupt data */ }
  }
  return out;
}
const hasExpiry = x => x.c === 'F' || /^(\d{4}-\d{2}-\d{2}|\d{6})$/.test(x.exp || '') || x.expTs > 0;
/** Returns how many positions could not be carried over (no expiry date); their cost is refunded. */
export async function importLegacy() {
  const L = legacyData();
  let dropped = 0;
  for (const dk of Object.keys(L)) {
    const d = L[dk], cur = S.pf[dk];
    const known = x => S.inst[x.u] && S.inst[x.u].desk === dk;
    const pos = (d.pos || []).filter(known), keep = pos.filter(hasExpiry), lost = pos.filter(x => !hasExpiry(x));
    dropped += lost.length;
    const next = {
      ...cur,
      cash: (d.cash ?? cur.cash) + lost.reduce((a, x) => a + x.q * x.e, 0), start: d.START || cur.start,
      real: d.real || 0, uid: Math.max(d.uid || 0, cur.uid || 0), pos: keep,
      pendingOrders: (d.pendingOrders || []).filter(o => known(o) && hasExpiry(o) && o.targetPx > 0),
      journal: (cur.journal || []).concat(d.journal || []),
    };
    const r = await api('PUT', '/api/portfolio/' + dk, next);
    adopt(dk, r.state);
    announce(r.events || []);
  }
  setPref('legacy', '1');
  emit('portfolio', {});
  return dropped;
}
