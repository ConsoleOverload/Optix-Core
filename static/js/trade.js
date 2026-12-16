// Paper order handling. Fills, stops, targets and limit orders run here; expiry settlement is
// always the server's job (see persist.requestSettle).
import { S, deskOf, emit } from './state.js';
import { serverNow } from './api.js';
import { estFill, price, margin, lotOf, levOf } from './pricing.js';
import { save, recordEquity, requestSettle } from './persist.js';
import { toast, sound } from './ui.js';
import { contract, money, px as fpx, DESKS } from './util.js';

export function nextId(dk) {
  const s = S.pf[dk];
  s.uid = (s.uid || 0) + 1;
  return s.uid;
}

export const legQty = l => l.s * l.lots * lotOf(l.u);

/** Cost, margin and funds check for a set of option legs at estimated market fills. */
export function orderCheck(legs) {
  const dk = legs.length ? deskOf(legs[0].u) : 'IN';
  const s = S.pf[dk];
  const fills = legs.map(l => estFill(l.u, l.K, l.c, l.exp, l.expTs, l.s));
  const missing = fills.some(f => !f);
  const add = legs.map((l, i) => ({ u: l.u, K: l.K, c: l.c, q: legQty(l), e: fills[i] ? fills[i].px : 0 }));
  const cost = add.reduce((a, p) => a + p.q * p.e, 0);           // > 0 debit, < 0 credit
  const mNow = margin(s.pos), mAfter = margin(s.pos.concat(add));
  const available = s.cash - mNow;
  const after = s.cash - cost - mAfter;
  return { dk, fills, add, cost, marginAdd: mAfter - mNow, available, after, ok: !missing && after >= 0, missing };
}

function blockReason(legs) {
  const now = serverNow();
  if (!legs.length) return 'Add at least one leg.';
  if (legs.some(l => l.expTs <= now)) return 'A leg is on an expiry that has closed. Remove it first.';
  if (legs.some(l => price(l.u, l.K, l.c, l.exp, l.expTs) == null)) return 'Prices are still loading.';
  return null;
}

/** Place option legs. Market: fills at ask/bid (mark if unquoted). Limit: one resting order per leg. */
export function placeOptions(legs, { type = 'MKT' } = {}) {
  const why = blockReason(legs);
  if (why) return { ok: false, message: why };
  const dk = deskOf(legs[0].u), s = S.pf[dk], now = serverNow();
  if (type === 'LMT') {
    const bad = legs.find(l => !(l.limit > 0));
    if (bad) return { ok: false, message: `Enter a limit price for ${contract(bad)}.` };
    for (const l of legs) {
      s.pendingOrders.push({ id: l.id, u: l.u, K: l.K, c: l.c, q: legQty(l), targetPx: +l.limit, type: 'LIMIT', t: now,
        exp: l.exp, expLabel: l.expLabel, expTs: l.expTs });
    }
    save(dk);
    sound('order');
    emit('portfolio', { desk: dk });
    return { ok: true, message: legs.length > 1 ? `${legs.length} limit orders placed.` : 'Limit order placed.' };
  }
  const chk = orderCheck(legs);
  if (chk.missing) return { ok: false, message: 'Prices are still loading.' };
  if (!chk.ok) {
    return { ok: false, message: `Not enough virtual funds: this order needs about ${money(chk.cost + chk.marginAdd, dk)} ` +
      `(premium plus margin) and ${money(chk.available, dk)} is available.` };
  }
  legs.forEach((l, i) => {
    s.pos.push({ id: l.id, u: l.u, K: l.K, c: l.c, q: legQty(l), e: chk.fills[i].px, fill: chk.fills[i].basis, t: now,
      sl: null, tp: null, exp: l.exp, expLabel: l.expLabel, expTs: l.expTs });
  });
  s.cash -= chk.cost;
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
  const add = { id: nextId(dk), u, K: 0, c: 'F', q, e: mark, lev, t: serverNow(), sl: null, tp: null, exp: 'perpetual', expLabel: 'Perpetual' };
  if (s.cash - margin(s.pos.concat([add])) < 0) {
    s.uid--;   // give the id back
    return { ok: false, message: `Not enough virtual funds for the ${money(Math.abs(q) * mark / lev, dk)} margin.` };
  }
  s.pos.push(add);
  save(dk); recordEquity(dk, true); sound('order'); emit('portfolio', { desk: dk });
  return { ok: true, message: `${side > 0 ? 'Long' : 'Short'} ${n} contract${n > 1 ? 's' : ''} opened at ${fpx(mark, dk)}.` };
}

/** Close a position at its current mark. kind: manual | exit_all | stop | target */
export function exitPosition(dk, id, { why = 'Manual exit', kind = 'manual', quiet = false } = {}) {
  const s = S.pf[dk], i = s.pos.findIndex(p => p.id === id);
  if (i < 0) return false;
  const p = s.pos[i];
  if (p.c !== 'F' && p.expTs && serverNow() >= p.expTs) {
    requestSettle(true);
    if (!quiet) toast('This contract has expired. The server is settling it at intrinsic value.', { kind: 'info' });
    return false;
  }
  const l = price(p.u, p.K, p.c, p.exp, p.expTs);
  if (l == null) { if (!quiet) toast(`No price for ${contract(p)} yet. Try again in a moment.`, { kind: 'warn' }); return false; }
  s.cash += p.c === 'F' ? (l - p.e) * p.q : p.q * l;
  const pl = (l - p.e) * p.q;
  s.real += pl;
  s.journal.push({ id: p.id, u: p.u, K: p.K, c: p.c, q: p.q, e: p.e, x: l, pl, t0: p.t || 0, t1: serverNow(),
    n: why, kind, exp: p.exp || '', expLabel: p.expLabel || '', lev: p.lev });
  s.pos.splice(i, 1);
  if (!quiet) sound(pl >= 0 ? 'gain' : 'loss');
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

/** Stops, targets and resting limit orders on both desks. */
export function checkTriggers() {
  const now = serverNow();
  for (const dk of ['IN', 'GL']) {
    const s = S.pf[dk];
    if (!s) continue;
    let changed = false;
    for (const p of [...s.pos]) {
      if (p.c !== 'F' && p.expTs && now >= p.expTs) continue;
      if (!p.sl && !p.tp) continue;
      const m = price(p.u, p.K, p.c, p.exp, p.expTs);
      if (!m) continue;
      const long = p.q > 0;
      const hitSl = p.sl && (long ? m <= p.sl : m >= p.sl), hitTp = p.tp && (long ? m >= p.tp : m <= p.tp);
      if (!hitSl && !hitTp) continue;
      const label = hitSl ? 'Stop-loss' : 'Target';
      if (exitPosition(dk, p.id, { why: `${label} hit at ${fpx(m, dk)}`, kind: hitSl ? 'stop' : 'target', quiet: true })) {
        toast(`${label} triggered: ${contract(p)} closed at ${fpx(m, dk)}.`, { kind: hitSl ? 'warn' : 'success' });
        sound(hitSl ? 'loss' : 'gain');
        changed = true;
      }
    }
    for (const o of [...s.pendingOrders]) {
      if (o.c !== 'F' && o.expTs && now >= o.expTs) continue;
      const m = price(o.u, o.K, o.c, o.exp, o.expTs);
      if (!m || !((o.q > 0 && m <= o.targetPx) || (o.q < 0 && m >= o.targetPx))) continue;
      s.pendingOrders = s.pendingOrders.filter(x => x !== o);
      const np = { id: o.id, u: o.u, K: o.K, c: o.c, q: o.q, e: m, fill: 'limit', t: now, sl: null, tp: null,
        exp: o.exp, expLabel: o.expLabel, expTs: o.expTs, lev: o.lev };
      const cost = o.c === 'F' ? 0 : np.q * m;
      if (s.cash - cost - margin(s.pos.concat([np])) >= 0) {
        s.cash -= cost; s.pos.push(np);
        toast(`Limit order filled: ${contract(o)} at ${fpx(m, dk)}.`, { kind: 'success' });
        sound('order');
      } else {
        toast(`Limit order for ${contract(o)} cancelled: not enough virtual funds when it triggered.`, { kind: 'warn' });
      }
      changed = true;
    }
    if (changed) { save(dk); recordEquity(dk, true); emit('portfolio', { desk: dk }); }
  }
}

// ------------------------------------------------------------------ desk-level account actions
export function resetDesk(dk) {
  const s = S.pf[dk];
  Object.assign(s, { cash: s.start, real: 0, pos: [], pendingOrders: [] });
  s.equity = [];
  save(dk); emit('portfolio', { desk: dk });
}
export function setStartCapital(dk, v) {
  const s = S.pf[dk];
  s.cash += v - s.start;
  s.start = v;
  save(dk); recordEquity(dk, true); emit('portfolio', { desk: dk });
}
export function clearJournal(dk) {
  S.pf[dk].journal = [];
  save(dk); emit('portfolio', { desk: dk });
}
export const deskName = dk => DESKS[dk].name;
export { levOf };
