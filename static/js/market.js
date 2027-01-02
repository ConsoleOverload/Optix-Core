// Market data polling and the honest feed status shown in the top bar and market header.
import { S, emit } from './state.js';
import { api, serverNow } from './api.js';
import { chainKey, getChain } from './pricing.js';

const POLL_ACTIVE_MS = 4000;
/** How often the chain on screen is asked for. With a broker set up on the server its prices are newer than that,
 *  and the server says how often it is worth asking. */
export const pace = () => { const ch = getChain(S.und, S.active[S.und]); return (!S.replay && ch && ch.every) || POLL_ACTIVE_MS; };
export const POLL_AUX_MS = 9000;
const STALE_AFTER_MS = 25000;   // our own polls failing this long => show data as stale

export function store(d) {
  const u = d.sym;
  S.spot[u] = d.spot;
  S.prev[u] = d.prev_close;
  S.spotTime[u] = d.spot_time;
  if (d.perp != null) { S.perp[u] = d.perp; S.perpVenue[u] = d.perp_venue; }
  S.expiries[u] = d.expiries;
  d.fresh = true;
  S.chains[chainKey(u, d.expiry)] = d;
}

/** Strikes held, on order or being built that lie outside the window around spot: always asked for, however
 *  far away. Those well inside it come anyway; leaving them out lets the server send everybody the same answer. */
export function strikesHeld(u, exp, nSide) {
  const out = new Set(), add = x => { if (x.u === u && x.c !== 'F' && (!exp || x.exp === exp)) out.add(x.K); };
  for (const s of Object.values(S.pf)) if (s) { s.pos.forEach(add); s.pendingOrders.forEach(add); }
  S.basket.forEach(add);
  const ch = getChain(u, exp || S.active[u]), at = ch ? ch.rows.findIndex(r => r.k === ch.atm_strike) : -1;
  if (at >= 0) for (const r of ch.rows.slice(Math.max(0, at - nSide + 3), at + nSide - 2)) out.delete(r.k);
  return [...out].slice(0, 60);
}

/** Thrown for an answer that arrived after the Time Machine was entered or left. */
class Moved extends Error {}
let source = null;
/** Take chains from somewhere else than the live market; null: from there again. */
export const useSource = f => { source = f; stopStream(); };

function question(u, exp, nSide = 20) {
  const qs = new URLSearchParams({ sym: u, strikes: String(nSide) });
  if (exp) qs.set('expiry', exp);
  const held = strikesHeld(u, exp, nSide);
  if (held.length) qs.set('ks', held.join(','));
  return qs;
}

export async function fetchChain(u, exp, nSide = 20) {
  if (source) return source(u, exp);
  const era = S.era, qs = question(u, exp, nSide);
  const cur = exp && S.chains[chainKey(u, exp)];
  if (cur && cur.v) qs.set('have', cur.v);
  const d = await api('GET', '/api/chain?' + qs);
  if (era !== S.era) throw new Moved();
  if (d.same && cur) {              // nothing has moved since: keep what we have
    cur.server_time = d.server_time;
    cur.fresh = false;
    return cur;
  }
  store(d);
  return d;
}

const early = new Map();      // `${sym}|${expiry asked for}` -> request nobody is waiting for yet
/** Ask for a chain that is about to be needed: the first one while the account is still loading, or one the
 *  user is pointing at. When it is opened it is there, or at least on its way. Resolves to the chain. */
export function warm(u, exp) {
  const key = chainKey(u, exp || ''), have = getChain(u, exp || S.active[u]);
  if (early.has(key)) return early.get(key);
  if (have && serverNow() - have.server_time < 15000) return Promise.resolve(have);
  const p = fetchChain(u, exp);
  early.set(key, p);
  p.then(d => { if (!exp && !S.active[u]) S.active[u] = d.expiry; }, () => {}).finally(() => early.delete(key));
  return p;
}

/** Prices rest while nobody is looking: stops, orders and alerts are watched by the server. */
export const pollingPaused = () => document.hidden || !!S.replay;

let seq = 0, activeKey = null;
/** Poll the selected instrument's selected expiry. A slow reply is waited for, not asked for twice. */
export async function pollActive() {
  const u = S.und, requested = S.active[u], want = chainKey(u, requested || '');
  if (activeKey === want) return;
  const mine = ++seq;
  activeKey = want;
  try {
    const d = await (early.get(want) || fetchChain(u, requested));
    if (mine !== seq || u !== S.und) return;
    const recovered = !!S.chainErr[u];
    S.chainErr[u] = null;
    S.lastOk[u] = serverNow();
    if (d.rolled_from && requested === d.rolled_from) {
      S.rollNotice = { u, from: d.rolled_from, to: d.expiry, toLabel: d.expiry_label, desk: d.desk };
    }
    S.active[u] = d.expiries.some(e => e.code === d.expiry) || !d.expiries.length ? d.expiry : d.expiries[0].code;      // a contract no longer offered: move on
    emit(d.fresh || recovered ? 'chain' : 'chain-same', d);
  } catch (e) {
    if (u !== S.und || e instanceof Moved) return;
    S.chainErr[u] = { msg: e.message, at: serverNow() };
    emit('chain-error', { u, error: e });
  } finally {
    if (mine === seq) activeKey = null;
  }
}

// ------------------------------------------------------------------ live: the server sends each change as it happens
const QUIET_MS = 12000;      // the server says something every 5 s, even when no price moves
const REST_MS = 10000;       // after a stream has ended, how long before another is tried
let live = null;             // { es, url, key, era, chain, at } while a stream is open
let notBefore = 0;

/** The chain `ch` with what has changed since, as a new object; null if the change belongs to another chain. */
export function withChange(ch, d) {
  if (!ch || ch.v !== d.from) return null;
  const rows = ch.rows.slice();
  for (const [i, C, P] of d.rows) rows[i] = { ...rows[i], C: { ...rows[i].C, ...C }, P: { ...rows[i].P, ...P } };
  return { ...ch, ...d.set, rows, v: d.v, server_time: d.server_time };
}

export function stopStream() {
  if (live) live.es.close();
  live = null;
}

function streamFailed() {
  stopStream();
  notBefore = Date.now() + REST_MS;
  if (!pollingPaused()) pollActive();      // at once, so that no price on screen grows old
}

function openStream(url, u, exp) {
  const es = new EventSource(url), me = live = { es, url, key: chainKey(u, exp), era: S.era, chain: null, at: Date.now() };
  const heard = f => e => {
    if (live !== me) return;
    if (me.era !== S.era || me.key !== chainKey(S.und, S.active[S.und])) { stopStream(); return; }
    me.at = Date.now();
    const d = JSON.parse(e.data);
    S.lastOk[u] = serverNow();
    f(d);
  };
  const show = d => {
    if (!d) { streamFailed(); return; }
    me.chain = d;
    S.chainErr[u] = null;
    store(d);
    emit('chain', d);
  };
  es.addEventListener('chain', heard(show));
  es.addEventListener('change', heard(d => show(withChange(me.chain, d))));
  es.addEventListener('beat', heard(d => {
    if (!me.chain) return;
    me.chain.server_time = d.server_time;
    emit('chain-same', me.chain);
  }));
  es.addEventListener('end', () => { if (live === me) streamFailed(); });
  es.onerror = () => { if (live === me) streamFailed(); };
}

/** Whether the chain on screen is being streamed, so that nothing has to be asked for. Opens, replaces or closes the
 *  stream as needed: called before every poll. */
export function streaming() {
  const u = S.und, exp = S.active[u], ch = getChain(u, exp);
  if (pollingPaused() || !ch || !ch.stream || typeof EventSource === 'undefined') { stopStream(); return false; }
  const url = '/api/stream?' + question(u, exp);
  if (live && live.url === url) {
    if (Date.now() - live.at < QUIET_MS) return !!live.chain;
    stopStream();
    notBefore = Date.now() + REST_MS;
  }
  if (Date.now() < notBefore) return false;
  stopStream();
  openStream(url, u, exp);
  return false;      // until its first chain is here
}

/** "live, as prices change" or "every 4 s", for the texts that say how fresh the prices are. */
export const refreshText = () => (live && live.chain && live.key === chainKey(S.und, S.active[S.und]) ? 'live, as prices change' : `every ${pace() / 1000} s`);

let auxBusy = false;
/** Keep prices fresh for everything held or being built that is not on screen. */
export async function pollAux() {
  if (auxBusy) return;
  auxBusy = true;
  try { await fetchAux(); } finally { auxBusy = false; }
}
async function fetchAux() {
  const want = new Map(), perps = new Set(), now = serverNow(), era = S.era;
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
      if (era !== S.era) return;
      S.spot[u] = q.spot; S.spotTime[u] = q.spot_time;
      if (q.perp != null) { S.perp[u] = q.perp; S.perpVenue[u] = q.perp_venue; }
    }).catch(() => null)),
  ]);
  if (era === S.era) emit('aux');
}

export async function loadHealth() {
  try { S.health = await api('GET', '/api/health'); } catch { S.health = null; }
  return S.health;
}

const LABEL = { live: 'Live', model: 'Model', stale: 'Stale', closed: 'Closed', loading: 'Loading', error: 'No data', replay: 'Practice' };
/**
 * Feed state for an instrument:
 *  live   - exchange data, fetched within the polling cycle, market open (or 24/7)
 *  closed - exchange data from the last session; the market is closed
 *  model  - Black-Scholes chain anchored to a live spot
 *  stale  - the server is serving cached data, or our polls have been failing
 *  replay - the Time Machine: prices of a past session
 */
export function feedStatus(u = S.und) {
  const ch = getChain(u, S.active[u]);
  const err = S.chainErr[u];
  if (!ch) return { state: err ? 'error' : 'loading', label: LABEL[err ? 'error' : 'loading'], ch: null, err };
  if (S.replay && !ch.stale) return { state: 'replay', label: LABEL.replay, ch, err, pollAge: 0, dataAge: serverNow() - ch.data_time };
  const pollAge = serverNow() - (S.lastOk[u] || 0);
  let state = ch.feed || (ch.stale ? 'stale' : ch.live ? 'live' : 'model');
  if (err || pollAge > STALE_AFTER_MS) state = 'stale';
  else if (state === 'live' && ch.session && ch.session.state === 'closed') state = 'closed';
  return { state, label: LABEL[state], ch, err, pollAge, dataAge: serverNow() - (ch.data_time || ch.server_time) };
}
