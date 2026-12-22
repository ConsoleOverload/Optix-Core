// Saving desks to the server (debounced, retried), server-side settlement requests, notices,
// equity snapshots and the one-off import of trades saved by the old localStorage version.
import { S, emit, getPref, setPref } from './state.js';
import { api, serverNow } from './api.js';
import { deskMetrics } from './pricing.js';
import { toast, sound } from './ui.js';
import { openReview } from './coach.js';
import { notifyAway } from './alerts.js';

const DESK_IDS = ['IN', 'GL'];
const timers = {}, pending = {}, retryTimer = {}, running = {}, errors = {};
let leaving = false;
const HISTORY = ['journal', 'equity'], stored = { IN: {}, GL: {} };

function status() {
  const error = DESK_IDS.map(d => errors[d]).find(Boolean) || null;
  const busy = DESK_IDS.some(d => pending[d] || running[d]);
  emit('save-status', { state: error ? 'error' : busy ? 'saving' : 'saved', error });
}

/** Use the server's copy of a desk. Ids handed out here since then (legs in the ticket) stay reserved. */
export function adopt(dk, state) {
  const cur = S.pf[dk] || {};
  const full = { ...state };
  for (const k of HISTORY) {
    if (full[k]) stored[dk][k] = JSON.stringify(full[k]);      // what the server now holds
    else full[k] = cur[k] || [];                                // left out: unchanged
  }
  S.pf[dk] = { ...full, uid: Math.max(cur.uid || 0, state.uid || 0) };
}

/** A desk as sent to the server: the journal and equity history go along only when they changed. */
function payload(dk) {
  const body = { ...S.pf[dk] };
  for (const k of HISTORY) if (stored[dk][k] && JSON.stringify(body[k]) === stored[dk][k]) delete body[k];
  return body;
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
    const d = await api('PUT', '/api/portfolio/' + dk, payload(dk));
    errors[dk] = null;
    const settled = !!(d.events && d.events.length);
    if (!pending[dk]) adopt(dk, d.state);               // exactly what was stored
    else if (!settled) {                                // edited meanwhile: keep the edit, stay in step
      S.pf[dk].rev = d.state.rev;
      for (const k of HISTORY) if (d.state[k]) stored[dk][k] = JSON.stringify(d.state[k]);
    }
    // edited while the server settled an expiry: the queued save is refused (409) and explained below
    if (settled) { tellNew(); emit('portfolio', { desk: dk }); }
  } catch (e) {
    if (e.status === 409 && e.data && e.data.state) {
      // the desk changed elsewhere (another window, or a stop, order or expiry handled by the server):
      // adopt the server's version rather than overwrite it, and say so
      pending[dk] = false;
      clearTimeout(timers[dk]);
      adopt(dk, e.data.state);
      errors[dk] = null;
      toast('This desk changed on the server just before your last change (a stop, an order, an expiry or another window), so that change was not saved. The current state has been loaded; check it and repeat the change if you still need it.', { kind: 'warn', timeout: 14000 });
      tellNew();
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
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload(dk)),
    }).catch(() => {});
  }
}
export const isLeaving = () => leaving;

export function applyPortfolios(p) {
  // a desk edited since the request was sent keeps its edit; its own save sorts out any conflict
  for (const dk of DESK_IDS) if (p && p[dk] && !pending[dk] && !running[dk]) adopt(dk, p[dk]);
  emit('portfolio', {});
}

// ------------------------------------------------------------------ keeping in step with the server
let syncing = false;
/** Pick up what the server did on its own: stops, targets, limit fills, alerts, settlements. */
export async function sync() {
  if (syncing || leaving) return;
  syncing = true;
  try {
    const d = await api('GET', `/api/sync?IN=${S.pf.IN.rev}&GL=${S.pf.GL.rev}`);
    let changed = false;
    for (const dk of DESK_IDS) {
      const st = d.portfolios[dk];
      // a desk with an edit on its way is left alone: the save itself reports any conflict
      if (!st || pending[dk] || running[dk] || st.rev === S.pf[dk].rev) continue;
      if (st.rev < S.pf[dk].rev) continue;      // a save finished while this reply was travelling
      adopt(dk, st);
      changed = true;
    }
    if (changed) { tellNew(); emit('portfolio', {}); }
  } catch { /* the next sync tries again; lost connections are reported by the market feed */ }
  finally { syncing = false; }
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
    tellNew();
    if ((d.events || []).length) DESK_IDS.forEach(dk => recordEquity(dk, true));
  } catch (e) {
    toast('Could not check expired contracts: ' + e.message + ' It will retry automatically.', { kind: 'warn' });
  } finally { settleBusy = false; }
}

// ------------------------------------------------------------------ notices
const noticeKey = dk => `paperdesk.seen.${S.user ? S.user.id : ''}.${dk}`;
const TONE = { stop: 'warn', target: 'success', filled: 'success', alert: 'warn', settled: 'warn', rejected: 'warn', cancelled: 'info' };

function unseen() {
  const out = [];
  for (const dk of DESK_IDS) {
    const list = (S.pf[dk] && S.pf[dk].notices) || [], seen = +(getPref(noticeKey(dk)) || getPref(`paperdesk.seen.${S.user ? S.user.id : ''}`, '0') || 0);
    out.push(...list.filter(n => n.ts > seen).map(n => ({ dk, n })));
    if (list.length) setPref(noticeKey(dk), String(Math.max(seen, ...list.map(n => n.ts))));
  }
  return out;
}
function show({ dk, n }, timeout = 12000) {
  const j = n.ref != null && n.pl != null ? S.pf[dk].journal.findLast(x => x.id === n.ref) : null;
  toast(n.text, { kind: TONE[n.kind] || 'info', timeout, action: j ? { label: 'Review', fn: () => openReview(dk, j) } : null });
}
/** Announce server events that have not been shown yet. */
export function tellNew() {
  for (const x of unseen()) {
    show(x);
    notifyAway(x.n.text);
    sound(x.n.pl != null ? (x.n.pl > 0 ? 'gain' : 'loss') : x.n.kind === 'cancelled' || x.n.kind === 'rejected' ? 'cancel' : 'order');
  }
}
export function showUnseenNotices() {
  const fresh = unseen();
  if (!fresh.length) return;
  if (fresh.length > 3) toast(`While you were away: ${fresh.length} events. The latest are shown here; the rest are under Activity.`, { kind: 'warn', timeout: 12000 });
  fresh.slice(-3).forEach(x => show(x));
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
    tellNew();
  }
  setPref('legacy', '1');
  emit('portfolio', {});
  return dropped;
}
