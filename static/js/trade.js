// Paper order handling. Market orders and manual exits run here. Stop-losses, targets, limit orders,
// alerts and expiry settlement are the server's job (app/engine.py, app/portfolio.py).
import { S, deskOf, emit } from './state.js';
import { serverNow } from './api.js';
import { estFill, price, quote, atmIv, margin, lotOf, levOf } from './pricing.js';
import { orderFee } from './costs.js';
import { save, recordEquity, requestSettle } from './persist.js';
import { toast, sound } from './ui.js';
import { openReview } from './coach.js';
import { contract, money, px as fpx, DESKS } from './util.js';

export function nextId(dk) {
  const s = S.pf[dk];
  s.uid = (s.uid || 0) + 1;
  return s.uid;
}

export const legQty = l => l.s * l.lots * lotOf(l.u);

/** Underlying price and implied volatility right now, recorded so the coach can explain the result later. */
function facts(x, n) {
  if (x.c === 'F') return {};
  const q = quote(x.u, x.K, x.c, x.exp), iv = q && q.iv ? q.iv : atmIv(x.u, x.exp) * 100, out = {};
  if (S.spot[x.u] > 0) out['s' + n] = S.spot[x.u];
  if (iv > 0) out['iv' + n] = iv;
  return out;
}

/** Cost, margin and funds check for a set of option legs at estimated market fills. */
export function orderCheck(legs) {
  const dk = legs.length ? deskOf(legs[0].u) : 'IN';
  const s = S.pf[dk];
  const fills = legs.map(l => estFill(l.u, l.K, l.c, l.exp, l.expTs, l.s));
  const missing = fills.some(f => !f);
  const add = legs.map((l, i) => ({ u: l.u, K: l.K, c: l.c, q: legQty(l), e: fills[i] ? fills[i].px : 0 }));
  const cost = add.reduce((a, p) => a + p.q * p.e, 0);           // > 0 debit, < 0 credit
  const each = add.map(p => orderFee(dk, p.u, p.c, p.q, p.e, S.spot[p.u])), fees = each.reduce((a, b) => a + b, 0);
  const mNow = margin(s.pos), mAfter = margin(s.pos.concat(add));
  const available = s.cash - mNow;
  const after = s.cash - cost - fees - mAfter;
  return { dk, fills, add, cost, fees, each, marginAdd: mAfter - mNow, available, after, ok: !missing && after >= 0, missing };
}

function blockReason(legs) {
  const now = serverNow();
  if (!legs.length) return 'Add at least one leg.';
  if (legs.some(l => l.expTs <= now)) return 'A leg is on an expiry that has closed. Remove it first.';
  if (legs.some(l => price(l.u, l.K, l.c, l.exp, l.expTs) == null)) return 'Prices are still loading.';
  return null;
}

/** Place option legs. Market: fills at ask/bid (mark if unquoted). Limit: one resting order per leg. */
export function placeOptions(legs, { type = 'MKT', pop = null } = {}) {
  const why = blockReason(legs);
  if (why) return { ok: false, message: why };
  const dk = deskOf(legs[0].u), s = S.pf[dk], now = serverNow(), group = { g: legs[0].id, ...(pop == null ? {} : { pop }) };
  if (type === 'LMT') {
    const bad = legs.find(l => !(l.limit > 0));
    if (bad) return { ok: false, message: `Enter a limit price for ${contract(bad)}.` };
    for (const l of legs) {
      s.pendingOrders.push({ id: l.id, u: l.u, K: l.K, c: l.c, q: legQty(l), targetPx: +l.limit, type: 'LIMIT', t: now,
        exp: l.exp, expLabel: l.expLabel, expTs: l.expTs, ...group });
    }
    save(dk);
    sound('order');
    emit('portfolio', { desk: dk });
    return { ok: true, message: legs.length > 1 ? `${legs.length} limit orders placed.` : 'Limit order placed.' };
  }
  const chk = orderCheck(legs);
  if (chk.missing) return { ok: false, message: 'Prices are still loading.' };
  if (!chk.ok) {
    return { ok: false, message: `Not enough virtual funds: this order needs about ${money(chk.cost + chk.fees + chk.marginAdd, dk)} ` +
      `(premium, charges and margin) and ${money(chk.available, dk)} is available.` };
  }
  legs.forEach((l, i) => {
    s.pos.push({ id: l.id, u: l.u, K: l.K, c: l.c, q: legQty(l), e: chk.fills[i].px, fill: chk.fills[i].basis, t: now,
      sl: null, tp: null, exp: l.exp, expLabel: l.expLabel, expTs: l.expTs, fee: chk.each[i], ...facts(l, 0), ...group });
  });
  s.cash -= chk.cost + chk.fees;
  save(dk);
  recordEquity(dk, true);
  sound('order');
  emit('portfolio', { desk: dk });
  return { ok: true, message: legs.length > 1 ? `${legs.length}-leg order filled.` : `Filled ${contract(legs[0])} at ${fpx(chk.fills[0].px, dk)}.` };
}

/** Perpetual futures order. side: 1 long, -1 short. */
export function placePerp({ u, side, contracts, lev, type = 'MKT', limit = null }) {
  const dk = deskOf(u), s = S.pf[dk], mark = price(u, 0, 'F');
  if (!mark) return { ok: false, message: 'The perpetual price has not loaded yet.' };
  const n = Math.max(1, Math.round(contracts) || 1);
  const q = side * n * lotOf(u);
  if (type === 'LMT') {
    if (!(limit > 0)) return { ok: false, message: 'Enter a limit price.' };
    s.pendingOrders.push({ id: nextId(dk), u, K: 0, c: 'F', q, lev, targetPx: +limit, type: 'LIMIT', t: serverNow(), exp: 'perpetual', expLabel: 'Perpetual' });
    save(dk); sound('order'); emit('portfolio', { desk: dk });
    return { ok: true, message: 'Perpetual limit order placed.' };
  }
  const add = { id: nextId(dk), u, K: 0, c: 'F', q, e: mark, lev, t: serverNow(), sl: null, tp: null, exp: 'perpetual', expLabel: 'Perpetual',
    fee: orderFee(dk, u, 'F', q, mark) };
  if (s.cash - add.fee - margin(s.pos.concat([add])) < 0) {
    s.uid--;   // give the id back
    return { ok: false, message: `Not enough virtual funds for the ${money(Math.abs(q) * mark / lev, dk)} margin and charges.` };
  }
  s.cash -= add.fee;
  s.pos.push(add);
  save(dk); recordEquity(dk, true); sound('order'); emit('portfolio', { desk: dk });
  return { ok: true, message: `${side > 0 ? 'Long' : 'Short'} ${n} contract${n > 1 ? 's' : ''} opened at ${fpx(mark, dk)}.` };
}

/** Close a position now: sold at the bid, bought back at the ask. kind: manual | exit_all */
export function exitPosition(dk, id, { why = 'Manual exit', kind = 'manual', quiet = false } = {}) {
  const s = S.pf[dk], i = s.pos.findIndex(p => p.id === id);
  if (i < 0) return false;
  const p = s.pos[i];
  if (p.c !== 'F' && p.expTs && serverNow() >= p.expTs) {
    requestSettle(true);
    if (!quiet) toast('This contract has expired. The server is settling it at intrinsic value.', { kind: 'info' });
    return false;
  }
  const fill = estFill(p.u, p.K, p.c, p.exp, p.expTs, -Math.sign(p.q));
  if (!fill) { if (!quiet) toast(`No price for ${contract(p)} yet. Try again in a moment.`, { kind: 'warn' }); return false; }
  const l = fill.px, fee = orderFee(dk, p.u, p.c, -p.q, l, S.spot[p.u]), paid = (p.fee || 0) + fee;
  s.cash += (p.c === 'F' ? (l - p.e) * p.q : p.q * l) - fee;
  const pl = (l - p.e) * p.q - paid;
  s.real += pl;
  const entry = { id: p.id, u: p.u, K: p.K, c: p.c, q: p.q, e: p.e, x: l, pl, fee: paid, t0: p.t || 0, t1: serverNow(),
    n: why, kind, exp: p.exp || '', expLabel: p.expLabel || '', lev: p.lev, s0: p.s0, iv0: p.iv0, g: p.g, pop: p.pop, ...facts(p, 1) };
  s.journal.push(entry);
  s.pos.splice(i, 1);
  if (!quiet) {
    sound(pl >= 0 ? 'gain' : 'loss');
    toast(`Closed ${contract(p)} at ${fpx(l, dk)}: ${money(pl, dk, { sign: true })} after charges.`,
      { kind: 'success', timeout: 8000, action: { label: 'Review', fn: () => openReview(dk, entry) } });
  }
  return true;
}

export function exitMany(dk, ids, kind = 'exit_all') {
  let n = 0;
  for (const id of ids) if (exitPosition(dk, id, { why: 'Exit all', kind, quiet: true })) n++;
  if (n) { save(dk); recordEquity(dk, true); sound('order'); emit('portfolio', { desk: dk }); }
  return n;
}

export function cancelOrders(dk, ids) {
  const s = S.pf[dk], set = new Set(ids);
  const before = s.pendingOrders.length;
  s.pendingOrders = s.pendingOrders.filter(o => !set.has(o.id));
  const n = before - s.pendingOrders.length;
  if (n) { save(dk); sound('cancel'); emit('portfolio', { desk: dk }); }
  return n;
}

export function setLevel(dk, id, field, value) {
  const p = S.pf[dk].pos.find(x => x.id === id);
  if (!p) return;
  p[field] = value > 0 ? value : null;
  save(dk);
}

// ------------------------------------------------------------------ desk-level account actions
export function resetDesk(dk) {
  const s = S.pf[dk];
  Object.assign(s, { cash: s.start, real: 0, pos: [], pendingOrders: [], alerts: [] });
  s.equity = [];
  save(dk); emit('portfolio', { desk: dk });
}
export function setStartCapital(dk, v) {
  const s = S.pf[dk];
  s.cash += v - s.start;
  s.start = v;
  save(dk); recordEquity(dk, true); emit('portfolio', { desk: dk });
}
/** Include charges and slippage in new orders on a desk, or not. Past trades are unchanged. */
export function setCosts(dk, on) {
  S.pf[dk].costs = on;
  save(dk); emit('portfolio', { desk: dk });
}
export function clearJournal(dk) {
  S.pf[dk].journal = [];
  save(dk); emit('portfolio', { desk: dk });
}
export const deskName = dk => DESKS[dk].name;
export { levOf };
