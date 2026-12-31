// Pricing helpers shared by every view: marks (with where each value came from), Greeks,
// estimated fills, SPAN-like margin estimates, desk metrics and strategy payoff analysis.
import { S, deskOf, getPref } from './state.js';
import { serverNow } from './api.js';
import { costsOn, slippage } from './costs.js';
import { expiryLong } from './util.js';

export const YEAR_MS = 365 * 864e5;
export const RATE = { IN: 0.065, GL: 0 };   // same risk-free rates the server's model uses
const MIN_T = 1 / (365 * 288);

export function N(x) {
  const t = 1 / (1 + 0.2316419 * Math.abs(x)), d = 0.3989422804014337 * Math.exp(-x * x / 2);
  const p = d * t * (0.31938153 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
  return x > 0 ? 1 - p : p;
}
const pdf = x => 0.3989422804014337 * Math.exp(-x * x / 2);

/** Black-Scholes price and Greeks. Theta is per calendar day, vega per 1 volatility point. */
export function bs(Sx, K, c, T, vol, r = 0) {
  T = Math.max(T, MIN_T);
  vol = Math.max(1e-4, vol);
  const sq = Math.sqrt(T), v = vol * sq;
  const d1 = (Math.log(Sx / K) + (r + 0.5 * vol * vol) * T) / v, d2 = d1 - v, disc = Math.exp(-r * T);
  const call = c === 'C';
  const price = call ? Sx * N(d1) - K * disc * N(d2) : K * disc * N(-d2) - Sx * N(-d1);
  const theta = (-Sx * pdf(d1) * vol / (2 * sq) + (call ? -r * K * disc * N(d2) : r * K * disc * N(-d2))) / 365;
  return { price: Math.max(0, price), delta: call ? N(d1) : N(d1) - 1, gamma: pdf(d1) / (Sx * v), theta, vega: Sx * pdf(d1) * sq / 100 };
}
export const intr = (x, K, c) => (c === 'C' ? Math.max(0, x - K) : Math.max(0, K - x));

export const chainKey = (u, exp) => `${u}|${exp}`;
export const getChain = (u, exp) => S.chains[chainKey(u, exp)] || null;
export const anyChain = u => getChain(u, S.active[u]) || Object.values(S.chains).find(c => c.sym === u) || null;
export const expiryInfo = (u, code) => (S.expiries[u] || []).find(e => e.code === code) || null;

export function rowFor(u, exp, K) {
  const ch = getChain(u, exp);
  if (!ch) return null;
  if (!ch._byK) ch._byK = new Map(ch.rows.map(r => [+r.k, r]));
  return ch._byK.get(+K) || null;
}
export const quote = (u, K, c, exp) => { const r = rowFor(u, exp, K); return r ? r[c] : null; };
/**
 * Options do not see the underlying quite where the index stands: they follow the futures (`seen` in a chain, worked out
 * by the server). Volatilities go by that level, so anything priced with them here has to start from it as well. The
 * gap closes towards expiry, when options are settled at the index itself: hence a yearly rate, 0 where there is none.
 */
export function carryOf(u, exp) {
  const ch = getChain(u, exp);
  if (!ch || !(ch.seen > 0 && ch.spot > 0 && ch.expiry_ts > ch.server_time)) return 0;
  return Math.log(ch.seen / ch.spot) / Math.max(MIN_T, (ch.expiry_ts - ch.server_time) / YEAR_MS);
}
/** Where options with T years to go see an underlying that stands at x. */
export const seenAt = (x, carry, T) => (carry ? x * Math.exp(carry * Math.max(T, MIN_T)) : x);

export const atmIv = (u, exp) => { const ch = getChain(u, exp) || anyChain(u); return ch ? ch.atm_iv / 100 : 0.2; };
export const lotOf = (u, exp) => { const ch = (exp && getChain(u, exp)) || anyChain(u); return ch ? ch.lot : (S.inst[u] ? S.inst[u].lot : 1); };

/** Mark with provenance: {v, src} where src is exchange | mid | last | model | intrinsic | spot. */
export function priceInfo(u, K, c, exp, expTs) {
  if (c === 'F') {
    if (S.perp[u] != null) return { v: S.perp[u], src: 'exchange' };
    return S.spot[u] != null ? { v: S.spot[u], src: 'spot' } : null;
  }
  const Sx = S.spot[u];
  const ts = expTs || (expiryInfo(u, exp) || {}).ts;
  if (ts && serverNow() >= ts && Sx) return { v: intr(Sx, K, c), src: 'intrinsic' };
  const q = quote(u, K, c, exp);
  if (q && q.mark != null) return { v: q.mark, src: (q.src && q.src.mark) || 'model', q };
  if (!Sx || !ts) return null;
  const iv = q && q.iv ? q.iv / 100 : atmIv(u, exp), T = (ts - serverNow()) / YEAR_MS;
  return { v: toTick(bs(seenAt(Sx, carryOf(u, exp), T), K, c, T, iv, RATE[deskOf(u)]).price, deskOf(u)), src: 'model' };
}
export const price = (u, K, c, exp, expTs) => { const i = priceInfo(u, K, c, exp, expTs); return i ? i.v : null; };
export const markOf = p => price(p.u, p.K, p.c, p.exp, p.expTs) ?? p.e;

/** Per-unit Greeks for a position (perps: delta 1). null when no data yet. */
export function greeksOf(p) {
  if (p.c === 'F') return { delta: 1, gamma: 0, theta: 0, vega: 0, src: 'linear' };
  const q = quote(p.u, p.K, p.c, p.exp);
  if (q) return { delta: q.delta, gamma: q.gamma, theta: q.theta, vega: q.vega, src: (q.src && q.src.greeks) || 'model' };
  const Sx = S.spot[p.u], ts = p.expTs;
  if (!Sx || !ts || serverNow() >= ts) return null;
  const T = (ts - serverNow()) / YEAR_MS;
  return { ...bs(seenAt(Sx, carryOf(p.u, p.exp), T), p.K, p.c, T, atmIv(p.u, p.exp), RATE[deskOf(p.u)]), src: 'model' };
}

/** Estimated fill for a market order: buys at the ask, sells at the bid. Without a quote: the mark, plus
 *  (or less) the assumed slippage when charges are included. */
export function estFill(u, K, c, exp, expTs, side) {
  const q = quote(u, K, c, exp);
  if (q) {
    if (side > 0 && q.ask != null) return { px: q.ask, basis: 'ask' };
    if (side < 0 && q.bid != null) return { px: q.bid, basis: 'bid' };
  }
  const info = priceInfo(u, K, c, exp, expTs);
  if (!info) return null;
  const slip = c !== 'F' && costsOn(deskOf(u)) ? 1 + side * slippage() : 1;
  return { px: slip === 1 ? info.v : toTick(info.v * slip, deskOf(u)), basis: info.src === 'model' ? 'model' : 'mark' };
}

/** A price on the tick grid the server uses (never below one tick). */
export function toTick(v, dk) {
  const t = dk === 'IN' ? 0.05 : v >= 10 ? 0.01 : 0.0001;
  return Math.max(t, +(Math.round(v / t) * t).toFixed(6));
}

/** Why a market order or exit cannot be done now, or null. NSE and BSE trade in market hours only;
 *  crypto and gold trade around the clock. */
export function closedReason(u) {
  if (S.replay) return S.replay.over && S.replay.desk === 'IN' ? 'This session is over.' : null;
  if (deskOf(u) !== 'IN') return null;
  const ch = anyChain(u) || Object.values(S.chains).find(c => c.desk === 'IN');
  if (!ch || !ch.session) return 'Waiting for the market status.';
  const { state, next_ts: next } = ch.session;
  if (state !== 'open') return `NSE and BSE options trade from 09:15 to 15:45 IST. The market opens ${next ? expiryLong(next, 'IN') : 'on the next trading day'}.`;
  if (serverNow() - (ch.data_time || 0) > 15 * 60e3) return 'NSE and BSE prices are not updating right now, so orders are on hold. The exchange may be on holiday.';
  return null;
}

export const levOf = p => p.lev || +(getPref('lev', '5') || 5);

/** Approximate margin: perps = current value / leverage; short options = SPAN-like, capped by the most the
 *  position could have to pay out at expiry. Premiums are left out because they are already in cash:
 *  cash paid plus margin then equals the maximum loss of a defined-risk spread. */
export function margin(list) {
  let m = 0;
  for (const p of list) if (p.c === 'F') m += Math.abs(p.q) * (S.perp[p.u] || p.e) / levOf(p);
  // on their expiry day NSE and BSE options get no relief for a position in a later expiry
  const day = t => Math.floor((t + 198e5) / 864e5), today = day(serverNow()), groups = new Map();
  for (const p of list) {
    if (p.c === 'F') continue;
    const k = `${p.u}|${!!p.expTs && deskOf(p.u) === 'IN' && day(p.expTs) === today}`;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(p);
  }
  for (const ps of groups.values()) {
    const u = ps[0].u;
    const sh = ps.filter(p => p.q < 0);
    if (!sh.length) continue;
    const Sx = S.spot[u] || Math.max(...ps.map(p => p.K));
    const span = 0.15 * sh.reduce((a, p) => a - p.q * Math.max(p.K, Sx), 0);
    const far = Sx * 3, pts = [0, ...ps.map(p => p.K), far];
    const pay = x => ps.reduce((a, p) => a + p.q * intr(x, p.K, p.c), 0);
    const open = pay(far) - pay(far - 1) < -1e-6;
    m += open ? span : Math.min(span, Math.max(0, -Math.min(...pts.map(pay))));
  }
  return m;
}

/** Equity, P&L and buying power for a desk, valued at current marks. */
export function deskMetrics(dk) {
  const s = S.pf[dk];
  if (!s) return null;
  let upl = 0, optValue = 0, perpUpl = 0, known = true;
  for (const p of s.pos) {
    const m = price(p.u, p.K, p.c, p.exp, p.expTs);
    if (m == null) known = false;
    const mk = m ?? p.e;
    upl += (mk - p.e) * p.q - (p.fee || 0);        // charges paid to open are part of the result
    if (p.c === 'F') perpUpl += (mk - p.e) * p.q; else optValue += p.q * mk;
  }
  const eq = s.cash + optValue + perpUpl;
  const used = margin(s.pos);
  return {
    cash: s.cash, start: s.start, real: s.real, upl, eq, margin: used, available: s.cash - used,
    pnl: eq - s.start, ret: s.start ? (eq - s.start) / s.start : 0, known, open: s.pos.length, orders: s.pendingOrders.length,
  };
}

/** When the day of a desk began: midnight in India or UTC, as on the server (app/desk.py). */
export function dayStart(dk, now = serverNow()) {
  const off = dk === 'IN' ? 19800000 : 0;
  return Math.floor((now + off) / 864e5) * 864e5 - off;
}
const closedSums = new WeakMap();
/** Today's result: trades closed today plus open positions. The daily loss limit goes by the same sum. */
export function todayResult(dk) {
  const s = S.pf[dk], m = deskMetrics(dk);
  if (!m) return null;
  const from = dayStart(dk);
  let c = closedSums.get(s.journal);
  if (!c || c.from !== from) closedSums.set(s.journal, c = { from, sum: s.journal.reduce((a, j) => (j.t1 >= from ? a + (j.pl || 0) : a), 0) });
  return { closed: c.sum, open: m.upl, total: c.sum + m.upl, known: m.known };
}

/**
 * Payoff of a set of legs on one underlying.
 * legs: [{c, K, q (signed units), e (entry price), expTs, iv, carry (see carryOf)}] ; perps: {c:'F', q, e}
 * fees: charges already paid or due on entry, taken off every result.
 * "At expiry" = the nearest option expiry; legs expiring later are valued with Black-Scholes then.
 */
export function analyzePayoff(legs, S0, dk, fees = 0) {
  const now = serverNow(), r = RATE[dk] || 0;
  const opts = legs.filter(l => l.c !== 'F');
  const horizon = opts.length ? Math.min(...opts.map(l => l.expTs)) : now;
  /** Model value of a leg with the underlying at x and T years to go. */
  const worth = (l, x, T, iv = l.iv) => bs(seenAt(Math.max(x, 1e-9), l.carry, T), l.K, l.c, T, iv, r).price;
  const atExp = x => legs.reduce((a, l) => {
    if (l.c === 'F') return a + l.q * (x - l.e);
    if (l.expTs <= horizon + 1000) return a + l.q * (intr(x, l.K, l.c) - l.e);
    return a + l.q * (worth(l, x, (l.expTs - horizon) / YEAR_MS) - l.e);
  }, -fees);
  const today = x => legs.reduce((a, l) => (l.c === 'F' ? a + l.q * (x - l.e)
    : a + l.q * (worth(l, x, (l.expTs - now) / YEAR_MS) - l.e)), -fees);

  /** Model P&L with the underlying at x, at time ts, with every leg's IV moved by ivPts volatility points. */
  const pnlAt = (x, ts, ivPts = 0) => legs.reduce((a, l) => {
    if (l.c === 'F') return a + l.q * (x - l.e);
    if (l.expTs <= ts + 1000) return a + l.q * (intr(x, l.K, l.c) - l.e);
    return a + l.q * (worth(l, x, (l.expTs - ts) / YEAR_MS, Math.max(0.01, l.iv + ivPts / 100)) - l.e);
  }, -fees);

  const ks = opts.map(l => l.K);
  const hi = Math.max(S0, ...ks) * 3;
  const slopeR = (atExp(hi) - atExp(hi * 0.999)) / (hi * 0.001);
  const unlimitedProfit = slopeR > 1e-7, unlimitedLoss = slopeR < -1e-7;
  // dense grid for extrema and breakevens, from (almost) zero to 2.5x spot
  const grid = [1e-6, ...ks];
  for (let i = 0; i <= 600; i++) grid.push(S0 * (0.02 + 2.5 * i / 600));
  grid.sort((a, b) => a - b);
  const vals = grid.map(atExp);
  const maxProfit = unlimitedProfit ? Infinity : Math.max(...vals);
  const maxLoss = unlimitedLoss ? -Infinity : Math.min(...vals);
  const lossAtZero = atExp(1e-6);
  // losses keep growing all the way down (e.g. short puts): worst case is the underlying at zero
  const minK = ks.length ? Math.min(...ks) : S0;
  const lossToZero = lossAtZero < atExp(minK * 0.5) - Math.max(1e-9, Math.abs(lossAtZero) * 1e-9);
  const breakevens = [];
  for (let i = 1; i < grid.length; i++) {
    const a = vals[i - 1], b = vals[i];
    if ((a < 0 && b >= 0) || (a > 0 && b <= 0)) {
      const x = grid[i - 1] + (grid[i] - grid[i - 1]) * (-a) / (b - a);
      if (!breakevens.some(y => Math.abs(y - x) < S0 * 1e-4)) breakevens.push(x);
    }
  }
  // chart window: about two standard deviations to the horizon, widened to show breakevens
  const ivAvg = opts.length ? opts.reduce((a, l) => a + l.iv, 0) / opts.length : 0.3;
  const Th = Math.max((horizon - now) / YEAR_MS, 1 / 365);
  let w = Math.min(0.35, Math.max(0.04, 2 * ivAvg * Math.sqrt(Th)));
  for (const b of breakevens) w = Math.max(w, Math.min(0.6, Math.abs(b / S0 - 1) * 1.15));
  const sd = opts.length ? ivAvg * Math.sqrt(Th) : 0;
  const move = sd ? [S0 * Math.exp(-sd), S0 * Math.exp(sd)] : null;      // one standard deviation either way
  return { move, atExp, today, pnlAt, now, horizon, maxProfit, maxLoss, lossAtZero, lossToZero, unlimitedProfit, unlimitedLoss, breakevens, lo: S0 * (1 - w), hi: S0 * (1 + w) };
}

/**
 * Estimated chance (0 to 1) that pnl(x) is above zero at time T (years), if the underlying moves as its
 * at-the-money implied volatility says: a lognormal spread of prices around the forward. r: interest, plus carryOf
 * where options see the underlying elsewhere than the index.
 * Integrated over price, so it works for any payoff shape. null when an input is missing.
 */
export function probProfit(pnl, S0, vol, T, r = 0) {
  if (!(S0 > 0 && vol > 0 && T > 0)) return null;
  const sd = vol * Math.sqrt(T), mid = Math.log(S0) + (r - vol * vol / 2) * T, n = 1200, Z = 6;
  let sum = 0, z0 = -Z, v0 = pnl(Math.exp(mid + sd * z0));
  for (let i = 1; i <= n; i++) {
    const z1 = -Z + 2 * Z * i / n, v1 = pnl(Math.exp(mid + sd * z1));
    if (v0 > 0 && v1 > 0) sum += N(z1) - N(z0);
    else if (v0 > 0 || v1 > 0) {              // profit starts or ends inside this step
      const cut = z0 + (z1 - z0) * v0 / (v0 - v1);
      sum += v0 > 0 ? N(cut) - N(z0) : N(z1) - N(cut);
    }
    z0 = z1; v0 = v1;
  }
  return Math.min(1, Math.max(0, sum));
}
