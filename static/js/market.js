// Market data polling and the honest feed status shown in the top bar and market header.
import { S, emit } from './state.js';
import { api, serverNow } from './api.js';
import { chainKey, getChain } from './pricing.js';

export const POLL_ACTIVE_MS = 4000;
export const POLL_AUX_MS = 9000;
const STALE_AFTER_MS = 25000;   // our own polls failing this long => show data as stale

function store(d) {
  const u = d.sym;
  S.spot[u] = d.spot;
  S.prev[u] = d.prev_close;
  S.spotTime[u] = d.spot_time;
  if (d.perp != null) { S.perp[u] = d.perp; S.perpVenue[u] = d.perp_venue; }
  S.expiries[u] = d.expiries;
  S.chains[chainKey(u, d.expiry)] = d;
}

export async function fetchChain(u, exp, nSide = 20) {
  const qs = new URLSearchParams({ sym: u, strikes: String(nSide) });
  if (exp) qs.set('expiry', exp);
  const d = await api('GET', '/api/chain?' + qs);
  store(d);
  return d;
}

/** Nothing held or resting, and nobody is looking: polling can rest. With open positions or orders it
 *  must go on in the background, because stops, targets and limit orders are checked in this page. */
export const pollingPaused = () => document.hidden &&
  ['IN', 'GL'].every(dk => !S.pf[dk] || (!S.pf[dk].pos.length && !S.pf[dk].pendingOrders.length));

let seq = 0, activeKey = null;
/** Poll the selected instrument's selected expiry. A slow reply is waited for, not asked for twice. */
export async function pollActive() {
  const u = S.und, requested = S.active[u], want = chainKey(u, requested || '');
  if (activeKey === want) return;
  const mine = ++seq;
  activeKey = want;
  try {
    const d = await fetchChain(u, requested, 20);
    if (mine !== seq || u !== S.und) return;
    S.chainErr[u] = null;
    S.lastOk[u] = serverNow();
    if (d.rolled_from && requested === d.rolled_from) {
      S.rollNotice = { u, from: d.rolled_from, to: d.expiry, toLabel: d.expiry_label, desk: d.desk };
    }
    S.active[u] = d.expiry;
    emit('chain', d);
  } catch (e) {
    if (u !== S.und) return;
    S.chainErr[u] = { msg: e.message, at: serverNow() };
    emit('chain-error', { u, error: e });
  } finally {
    if (mine === seq) activeKey = null;
  }
}

let auxBusy = false;
/** Keep prices fresh for everything held or being built that is not on screen. */
export async function pollAux() {
  if (auxBusy) return;
  auxBusy = true;
  try { await fetchAux(); } finally { auxBusy = false; }
}
async function fetchAux() {
  const want = new Map(), perps = new Set(), now = serverNow();
  const add = (u, exp) => {
    if (!u || !exp || (u === S.und && exp === S.active[u])) return;
    want.set(chainKey(u, exp), [u, exp]);
  };
  for (const dk of ['IN', 'GL']) {
    const s = S.pf[dk];
    if (!s) continue;
    for (const p of [...s.pos, ...s.pendingOrders]) {
      if (p.c === 'F') { if (p.u !== S.und) perps.add(p.u); continue; }
      if (p.expTs && now >= p.expTs) continue;     // the server settles these
      add(p.u, p.exp);
    }
  }
  for (const l of S.basket) add(S.und, l.exp);
  await Promise.all([
    ...[...want.values()].map(([u, exp]) => fetchChain(u, exp, 40).catch(() => null)),
    ...[...perps].map(u => api('GET', '/api/quote?sym=' + encodeURIComponent(u)).then(q => {
      S.spot[u] = q.spot; S.spotTime[u] = q.spot_time;
      if (q.perp != null) { S.perp[u] = q.perp; S.perpVenue[u] = q.perp_venue; }
    }).catch(() => null)),
  ]);
  emit('aux');
}

export async function loadHealth() {
  try { S.health = await api('GET', '/api/health'); } catch { S.health = null; }
  return S.health;
}

const LABEL = { live: 'Live', model: 'Model', stale: 'Stale', closed: 'Closed', loading: 'Loading', error: 'No data' };
/**
 * Feed state for an instrument:
 *  live   - exchange data, fetched within the polling cycle, market open (or 24/7)
 *  closed - exchange data from the last session; the market is closed
 *  model  - Black-Scholes chain anchored to a live spot
 *  stale  - the server is serving cached data, or our polls have been failing
 */
export function feedStatus(u = S.und) {
  const ch = getChain(u, S.active[u]);
  const err = S.chainErr[u];
  if (!ch) return { state: err ? 'error' : 'loading', label: LABEL[err ? 'error' : 'loading'], ch: null, err };
  const pollAge = serverNow() - (S.lastOk[u] || 0);
  let state = ch.feed || (ch.stale ? 'stale' : ch.live ? 'live' : 'model');
  if (err || pollAge > STALE_AFTER_MS) state = 'stale';
  else if (state === 'live' && ch.session && ch.session.state === 'closed') state = 'closed';
  return { state, label: LABEL[state], ch, err, pollAge, dataAge: serverNow() - (ch.data_time || ch.server_time) };
}
