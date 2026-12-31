// Orders and exits. These functions send what the user wants; the server prices it, checks funds,
// market hours and risk rules, and records it (app/desk.py). Estimates for the ticket are made here.
import { S, deskOf } from './state.js';
import { serverNow } from './api.js';
import { estFill, margin, lotOf } from './pricing.js';
import { orderFee } from './costs.js';
import { act, review } from './persist.js';
import { announce, toast, sound } from './ui.js';

let ids = 0;
/** Ids for legs in the ticket. Orders and positions get theirs from the server. */
export const nextId = () => ++ids;
export const legQty = l => l.s * l.lots * lotOf(l.u, l.exp);

/** Estimated cost, margin and funds for a set of option legs at current market prices. */
export function orderCheck(legs) {
  const dk = legs.length ? deskOf(legs[0].u) : 'IN';
  const s = S.pf[dk];
  const fills = legs.map(l => estFill(l.u, l.K, l.c, l.exp, l.expTs, l.s));
  const missing = fills.some(f => !f);
  const add = legs.map((l, i) => ({ u: l.u, K: l.K, c: l.c, q: legQty(l), e: fills[i] ? fills[i].px : 0, expTs: l.expTs }));
  const cost = add.reduce((a, p) => a + p.q * p.e, 0);           // > 0 debit, < 0 credit
  const each = add.map(p => orderFee(dk, p.u, p.c, p.q, p.e, S.spot[p.u])), fees = each.reduce((a, b) => a + b, 0);
  const mNow = margin(s.pos), mAfter = margin(s.pos.concat(add));
  const available = s.cash - mNow, after = s.cash - cost - fees - mAfter;
  return { dk, fills, add, cost, fees, each, marginAdd: mAfter - mNow, available, after, ok: !missing && after >= 0, missing };
}

/** Run a command and turn a refusal into { ok: false, message }. */
async function attempt(fn, cue) {
  try {
    const d = await fn();
    if (cue) sound(cue);
    return { ok: true, message: d.message, d };
  } catch (e) { return { ok: false, message: e.message }; }
}

/** legs: [{u, K, c, s, lots, exp, limit?, sl?, tp?}]; type MKT or LMT; pop: probability of profit shown. */
export function placeOptions(legs, { type = 'MKT', pop = null } = {}) {
  if (!legs.length) return Promise.resolve({ ok: false, message: 'Add at least one leg.' });
  if (legs.some(l => l.expTs <= serverNow())) return Promise.resolve({ ok: false, message: 'A leg is on an expiry that has closed. Remove it first.' });
  const send = legs.map(({ u, K, c, s, lots, exp, limit, sl, tp }) => ({ u, K, c, s, lots, exp, limit: limit ?? null, sl: sl ?? null, tp: tp ?? null }));
  return attempt(() => act('/api/orders', deskOf(legs[0].u), { type, legs: send, pop }), 'order');
}

/** Perpetual futures order. side: 1 long, -1 short. */
export function placePerp({ u, side, contracts, lev, type = 'MKT', limit = null, sl = null, tp = null }) {
  return attempt(() => act('/api/orders', deskOf(u), { type, legs: [{ u, c: 'F', s: side, lots: Math.max(1, Math.round(contracts) || 1), lev, limit, sl, tp }] }), 'order');
}

/** Close positions at the bid or ask. lots: only that many of a single position. */
export async function exitPositions(dk, list, lots = null) {
  const r = await attempt(() => act('/api/positions/exit', dk, { ids: list, ...(lots ? { lots } : {}) }));
  if (!r.ok) { toast(r.message, { kind: 'warn' }); return false; }
  sound(r.d.pl >= 0 ? 'gain' : 'loss');
  const [id, t1] = r.d.closed[0] || [], j = S.pf[dk].journal.find(x => x.id === id && x.t1 === t1);
  announce(r.message, { kind: 'success', timeout: 8000, action: j ? { label: 'Review', fn: () => review(dk, j) } : null });
  return true;
}

export async function cancelOrders(dk, list) {
  const r = await attempt(() => act('/api/orders/cancel', dk, { ids: list }), 'cancel');
  (r.ok ? announce : toast)(r.message, { kind: r.ok ? 'info' : 'warn' });
}

/** Change stop-loss, target or trailing distance: { sl, tp, trail }, null to remove. Throws if refused. */
export const setLevels = (dk, id, change) => act('/api/positions/levels', dk, { id, ...change });

export const addAlert = (dk, alert) => act('/api/alerts', dk, { alert });
export const deleteAlert = (dk, id) => act('/api/alerts', dk, { delete: id });
export const setNote = (dk, j, note) => act('/api/journal', dk, { id: j.id, t1: j.t1, note });
export const clearJournal = dk => act('/api/journal', dk, { clear: true });
/** { reset: true } | { start } | { costs } | { limits: { trade, day } } */
export const setDesk = (dk, change) => act('/api/desk', dk, change);
