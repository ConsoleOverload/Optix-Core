// Frontend unit tests (no browser, no dependencies).  Run:  node --test tests/
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';

// minimal browser stand-ins, enough for modules that only touch the DOM when they render
const store = new Map();
globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)) };
globalThis.document = { hidden: false, querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };
globalThis.window = globalThis;
globalThis.location = { href: '' };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });

const { esc, safeCell, toCsv, shortDate, weekday, money } = await import('../static/js/util.js');
const { S } = await import('../static/js/state.js');
const { positionsTable, ordersTable, updatePositionCells } = await import('../static/js/positions.js');
const { orderFee } = await import('../static/js/costs.js');
const { attribute, verdict, strategies, patterns, predictionScore } = await import('../static/js/coach.js');
const persist = await import('../static/js/persist.js');
const { api } = await import('../static/js/api.js');
const { margin, closedReason, toTick, probProfit, analyzePayoff, N, YEAR_MS, bs, carryOf, seenAt, priceInfo } = await import('../static/js/pricing.js');
const { placeOptions } = await import('../static/js/trade.js');
const { pollingPaused, pollActive, strikesHeld, warm } = await import('../static/js/market.js');
const { strikeIndex } = await import('../static/js/oi.js');
const { plainWords, dateSteps } = await import('../static/js/ticket.js');

const CASES = JSON.parse(readFileSync(new URL('./costs.json', import.meta.url)));
const RATES = JSON.parse(execFileSync(process.platform === 'win32' ? 'py' : 'python3', ['-c', 'import json; from app import costs; print(json.dumps(costs.RATES))'], { cwd: new URL('..', import.meta.url) }));   // the server's own rates
const desk = (o = {}) => ({ cash: 100, start: 100, real: 0, pos: [], pendingOrders: [], journal: [], uid: 0, notices: [], equity: [], rev: 0, ...o });
const near = (a, b, eps = 1e-3) => assert.ok(Math.abs(a - b) < eps, `${a} vs ${b}`);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const reply = (status, body) => ({ ok: status < 400, status, json: async () => body });

test('export cells cannot become formulas', () => {
  for (const s of ['=1+1', '+1', '-1', '@SUM(A1)', '\tx', '\rx']) assert.equal(safeCell(s), "'" + s);
  assert.equal(safeCell(-12.5), -12.5);
  assert.equal(safeCell('Stop-loss'), 'Stop-loss');
  assert.equal(toCsv([{ Note: '=HYPERLINK("x")', PL: -5, Z: null }]), '"Note","PL","Z"\r\n"\'=HYPERLINK(""x"")","-5",""');
});

test('dates tolerate legacy and malformed codes', () => {
  assert.equal(shortDate('2026-12-29', 2026), '29 Dec');
  assert.equal(shortDate('291226', 2026), '29 Dec');
  assert.equal(shortDate('garbage'), 'garbage');
  assert.equal(weekday('garbage'), '');
});

test('hostile stored fields are escaped in every table', () => {
  const x = '"><img src=x onerror=alert(1)>';
  S.inst = { SOL: { sym: 'SOL', desk: 'GL', lot: 1 } };
  const p = { id: x, u: 'SOL', K: x, c: 'F', q: 1, e: 1, sl: x, tp: x, lev: x, exp: x, targetPx: 1, t: 1 };
  for (const html of [positionsTable([p], 'GL'), positionsTable([p], 'GL', { full: true }), positionsTable([{ ...p, c: 'C' }], 'GL'), ordersTable([p], 'GL')]) {
    assert.ok(!html.includes('<img'), 'markup leaked');
  }
  assert.equal(esc(null), '');
});

test('a row without the expected cells is skipped', () => {
  S.pf.GL = desk({ pos: [{ id: 1, u: 'SOL', c: 'F', q: 1, e: 1 }] });
  updatePositionCells({ querySelectorAll: () => [{ dataset: { pid: '1' }, querySelector: () => null }] }, 'GL');
});

const answer = (dk, st, o = {}) => reply(200, { desk: dk, state: { ...desk(), h: '0.0.0.0', ...st }, ...o });
test('commands carry a key and take over the answer', async () => {
  persist.adopt('IN', desk({ h: '0.1.0.0', journal: [{ id: 1 }] }));
  let sent;
  globalThis.fetch = async (_u, o) => { sent = JSON.parse(o.body); const { journal: _j, equity: _e, ...st } = desk({ rev: 1, cash: 5, h: '0.2.0.0' }); return reply(200, { desk: 'IN', state: { ...st, append: { journal: [{ id: 2 }] } }, message: 'ok' }); };
  const d = await persist.act('/x', 'IN', { a: 1 });
  assert.deepEqual([d.message, sent.a, sent.desk, sent.h, sent.key.length > 10], ['ok', 1, 'IN', '0.1.0.0', true]);
  assert.deepEqual([S.pf.IN.cash, S.pf.IN.journal.map(j => j.id), 'append' in S.pf.IN], [5, [1, 2], false]);
});

test('a dropped connection repeats the same command once', async () => {
  persist.adopt('IN', desk());
  const keys = [];
  globalThis.fetch = async (_u, o) => { keys.push(JSON.parse(o.body).key); if (keys.length === 1) throw new Error('offline'); return answer('IN', { rev: 1 }); };
  await persist.act('/x', 'IN');
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
});

test('a refusal is passed on and changes nothing', async () => {
  persist.adopt('GL', desk({ cash: 7 }));
  S.inst = { SOL: { sym: 'SOL', desk: 'GL', lot: 1 } };
  globalThis.fetch = async u => (String(u).includes('sync') ? reply(200, { portfolios: {} }) : reply(422, { error: 'Not enough virtual funds' }));
  const r = await placeOptions([{ id: 1, u: 'SOL', K: 1, c: 'C', s: 1, lots: 1, exp: 'x', expTs: Date.now() + 1e9 }]);
  assert.deepEqual([r.ok, r.message, S.pf.GL.cash], [false, 'Not enough virtual funds', 7]);
});

test('polling rests whenever the page is hidden', () => {
  assert.equal(pollingPaused(), false);
  document.hidden = true;
  assert.equal(pollingPaused(), true);
  document.hidden = false;
});

test('charges and margin match the server', () => {
  S.costs = RATES; S.pf.IN = desk(); S.pf.GL = desk();
  for (const c of CASES.orders) near(orderFee(c.desk, c.sym, c.c, c.q, c.px, c.spot, c.maker), c.fee, 1e-5);
  S.inst.SOL = { sym: 'SOL', desk: 'GL', lot: 1 };
  for (const c of CASES.margins) { S.spot.SOL = c.spot; S.perp.SOL = c.perp ?? null; near(margin(c.legs.map(([x, K, q, e]) => ({ u: 'SOL', c: x, K, q, e, lev: 5 }))), c.margin, 1e-9); }
  S.perp.SOL = null;
  S.pf.IN.costs = false;
  assert.equal(orderFee('IN', 'NIFTY', 'C', 65, 100, 1), 0);
  S.costs = null;
});

test('sync adopts server changes, but never older ones', async () => {
  persist.adopt('IN', desk({ rev: 3, h: '0.0.0.0' })); persist.adopt('GL', desk({ rev: 1, h: '0.0.0.0' }));
  let url;
  globalThis.fetch = async u => { url = u; return reply(200, { portfolios: { GL: desk({ rev: 2, cash: 77 }), IN: desk({ rev: 2, cash: 1 }) } }); };
  await persist.sync();
  assert.match(url, /IN=3&GL=1&hIN=0\.0\.0\.0/);
  assert.deepEqual([S.pf.GL.cash, S.pf.IN.cash], [77, 100]);
});

test('the coach splits a result into parts that add up', () => {
  const t0 = Date.UTC(2029, 11, 1), t1 = Date.UTC(2029, 11, 11);
  const j = { u: 'SOL', c: 'C', K: 100, q: 2, e: 6, x: 5, pl: -2.5, fee: 0.5, t0, t1, exp: '2030-01-01', s0: 100, iv0: 60, s1: 104, iv1: 40 };
  const a = attribute(j, 'GL');
  near(a.dir + a.time + a.vol + a.other, -2, 1e-9);
  near(a.gross + a.fee, a.net, 1e-9);
  assert.ok(a.dir > 0 && a.time < 0 && a.vol < 0);
  assert.match(verdict(a, [j], 'GL').text, /^You were right about the price/);
  const sold = attribute({ ...j, q: -2, pl: 1.5 }, 'GL');
  near(sold.vol, -a.vol, 1e-9);                                            // the seller's result mirrors the buyer's
  const held = attribute({ ...j, t1: Date.UTC(2030, 0, 1, 8), iv1: undefined, settled: true, x: 4, pl: -4.5 }, 'GL');
  near(held.vol, 0, 1e-9); near(held.dir + held.time + held.other, -4, 1e-9);
  assert.equal(attribute({ ...j, s0: undefined }, 'GL'), null);            // not recorded: not guessed
  assert.deepEqual([attribute({ c: 'F', pl: 9, fee: 1 }, 'GL').dir], [10]);
});

test('coach patterns need enough trades and count strategies once', () => {
  const t = (pl, h, g) => ({ u: 'SOL', c: 'F', q: 1, pl, fee: 0, t0: 1e12, t1: 1e12 + h * 36e5, g, id: Math.random() });
  assert.equal(strategies([t(1, 1, 5), t(2, 1, 5), t(3, 1)]).length, 2);
  assert.deepEqual(patterns([t(-9, 1), t(-9, 1)], 'GL'), []);
  const p = patterns([t(1, 1), t(1, 1), t(1, 1), t(-5, 40), t(-5, 40)], 'GL').map(x => x.text).join(' ');
  assert.match(p, /average loss .* 5\.0 times/); assert.match(p, /hold losing trades/);
});

test('a slow chain request is not repeated', async () => {
  let n = 0;
  globalThis.fetch = async () => { n++; await sleep(20); return reply(200, { sym: 'NIFTY', expiry: 'x', spot: 1, expiries: [], rows: [] }); };
  S.und = 'NIFTY';
  await Promise.all([pollActive(), pollActive(), pollActive()]);
  assert.equal(n, 1);
  await pollActive();
  assert.equal(n, 2);
});

test('legacy import refunds options that have no expiry', async () => {
  S.inst = { NIFTY: { sym: 'NIFTY', desk: 'IN', lot: 65 } };
  S.pf.IN = desk(); S.pf.GL = desk();
  store.set('paperdesk.v2.IN', JSON.stringify({ cash: 50, START: 100, pos: [{ u: 'NIFTY', c: 'C', q: 2, e: 25 }, { u: 'NIFTY', c: 'P', q: 1, e: 1, exp: '2030-01-01' }] }));
  let sent;
  globalThis.fetch = async (_u, o) => { sent = JSON.parse(o.body).data; return answer('IN', { rev: 1 }); };
  assert.equal(await persist.importLegacy(), 1);
  assert.deepEqual([sent.cash, sent.pos.length], [100, 1]);
});

test('prediction score compares odds with results', () => {
  const t = (g, pop, pl) => ({ g, id: g, t1: g, pop, pl, fee: 0, c: 'F', q: 1 });
  assert.equal(predictionScore([{ id: 1, t1: 1, pl: 5 }]), null);
  const s = predictionScore([t(1, 0.6, 5), t(1, 0.6, -9), t(2, 0.6, 3), t(3, 0.2, -1)]);      // legs of one strategy count once
  assert.deepEqual([s.n, +s.actual.toFixed(2), s.bands.map(b => [b.n, b.actual])], [3, 0.33, [[1, 0], [2, 0.5]]]);
});

test('capital for a defined-risk spread equals its maximum loss', () => {
  S.inst = { NIFTY: { sym: 'NIFTY', desk: 'IN', lot: 1 } };
  S.spot.NIFTY = 100;
  const leg = (c, K, q, e) => ({ u: 'NIFTY', c, K, q, e });
  const need = legs => legs.reduce((a, l) => a + l.q * l.e, 0) + margin(legs);
  const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} vs ${b}`);
  near(need([leg('C', 100, 1, 5), leg('C', 110, -1, 2)]), 3);        // debit spread: lose the 3 paid
  near(need([leg('P', 100, -1, 5), leg('P', 95, 1, 3)]), 3);         // credit spread: 5 wide less 2 received
  near(need([leg('C', 105, -1, 2), leg('C', 110, 1, 1), leg('P', 95, -1, 2), leg('P', 90, 1, 1)]), 3);
  near(margin([leg('C', 100, -1, 5)]), 15);                          // naked call: SPAN-like estimate
  near(margin([leg('C', 100, 1, 5)]), 0);
});

test('probability of profit matches Black-Scholes', () => {
  const S0 = 100, vol = 0.2, T = 0.25, r = 0.065, sd = vol * Math.sqrt(T);
  const above = K => N((Math.log(S0 / K) + (r - vol * vol / 2) * T) / sd);
  near(probProfit(x => Math.max(0, x - 105) - 2, S0, vol, T, r), above(107));          // long call: above breakeven
  near(probProfit(x => 2 - Math.max(0, x - 105), S0, vol, T, r), 1 - above(107));      // the seller's side is the rest
  near(probProfit(x => 1 - Math.max(0, x - 105) - Math.max(0, 95 - x), S0, vol, T, r), above(94) - above(106));   // short strangle
  near(probProfit(() => 1, S0, vol, T), 1, 1e-6);
  assert.equal(probProfit(() => 0, S0, vol, T), 0);       // breaking even is not a profit
  for (const bad of [[0, vol, T], [S0, 0, T], [S0, vol, 0], [undefined, vol, T], [S0, NaN, T]]) assert.equal(probProfit(() => 1, ...bad), null);
});

test('prices start from where the options see the index', () => {
  const now = Date.now(), ts = now + 5 * 864e5, T = 5 / 365, S0 = 25300, seen = 25240, K = 25300, vol = 0.108;
  const keep = { chains: S.chains, spot: S.spot, inst: S.inst };
  Object.assign(S, { chains: { 'X|e': { sym: 'X', spot: S0, seen, atm_iv: 10.8, expiry_ts: ts, server_time: now, rows: [] }, 'X|f': { sym: 'X', spot: S0, seen: null, expiry_ts: ts, server_time: now, rows: [] } },
    spot: { X: S0 }, inst: { X: { desk: 'IN' } } });
  try {
    const carry = carryOf('X', 'e');
    near(seenAt(S0, carry, T), seen, 1e-6);
    assert.ok(Math.abs(seenAt(S0, carry, T / 100) - S0) < 1);                // gone by expiry
    assert.deepEqual([carryOf('X', 'f'), carryOf('X', 'none'), seenAt(7, 0, T)], [0, 0, 7]);
    const e = bs(seen, K, 'C', T, vol, 0.065).price, leg = { c: 'C', K, q: 65, e, iv: vol, expTs: ts, carry };
    const a = analyzePayoff([leg], S0, 'IN');
    near(a.today(S0), 0, 1);                                                 // bought at the real price: nothing gained or lost yet
    assert.ok(Math.abs(analyzePayoff([{ ...leg, carry: 0 }], S0, 'IN').today(S0)) > 1000);
    near(a.pnlAt(S0, a.horizon), a.atExp(S0), 1e-9);                         // settled at the index
    near(probProfit(a.atExp, S0, vol, T, 0.065 + carry), probProfit(a.atExp, seen, vol, T, 0.065), 1e-9);
    const at = priceInfo('X', K, 'C', 'e', ts);                              // a strike outside the chain
    assert.ok(at.src === 'model' && Math.abs(at.v - e) < 0.1);
  } finally { Object.assign(S, keep); }
});

test('what-if values agree with today and with expiry', () => {
  const exp = Date.now() + 20 * 864e5, leg = (c, K, q, e, more = 0) => ({ c, K, q, e, iv: 0.2, expTs: exp + more });
  const a = analyzePayoff([leg('C', 100, 1, 3), leg('C', 110, -1, 1)], 100, 'GL');
  for (const x of [80, 100, 105, 130]) {
    near(a.pnlAt(x, a.now), a.today(x), 1e-9);
    near(a.pnlAt(x, a.horizon), a.atExp(x), 1e-9);
    near(a.pnlAt(x, a.horizon, 15), a.atExp(x), 1e-9);    // volatility no longer matters at expiry
  }
  const long = analyzePayoff([leg('C', 100, 1, 3)], 100, 'GL');
  assert.ok(long.pnlAt(100, long.now, 5) > long.pnlAt(100, long.now));
  assert.ok(long.pnlAt(100, long.now + 10 * 864e5) < long.pnlAt(100, long.now));
  near(long.pnlAt(100, long.now, 5), bs(100, 100, 'C', 20 * 864e5 / YEAR_MS, 0.25).price - 3, 1e-4);
  assert.ok(Number.isFinite(long.pnlAt(100, long.now, -90)));
  const cal = analyzePayoff([leg('C', 100, -1, 3), leg('C', 100, 1, 5, 30 * 864e5)], 100, 'GL');   // calendar spread
  near(cal.pnlAt(103, cal.horizon), cal.atExp(103), 1e-9);
});

test('date slider reaches expiry in whole steps', () => {
  const h = 3600e3;
  assert.deepEqual(dateSteps(10 * h), { step: h, n: 10 });
  assert.deepEqual(dateSteps(7 * 24 * h), { step: 6 * h, n: 28 });
  assert.deepEqual(dateSteps(30 * 24 * h + 1), { step: 24 * h, n: 31 });
  assert.equal(dateSteps(60e3).n, 1);
});

test('prices are placed between strikes on the open interest chart', () => {
  assert.equal(strikeIndex([90, 100, 110], 105), 1.5);
  assert.equal(strikeIndex([90, 100, 110], 90), 0);
  assert.equal(strikeIndex([90, 100, 110], 110), 2);
  assert.equal(strikeIndex([90, 100, 110], 111), -1);
  assert.equal(strikeIndex([], 1), -1);
});

test('the payoff is explained in words', () => {
  const t = plainWords({ unlimitedProfit: true, maxLoss: -500, breakevens: [101, 105] }, 'IN');
  assert.equal(t, 'Profit has no upper limit. Worst case: you lose ₹500. You break even near 101.00 and 105.00.');
});

test('an edited trade replaces the old one, and only that one', () => {
  S.pf.GL = desk({ journal: [{ id: 1 }, { id: 2 }], equity: [{ t: 1 }] });
  const before = S.pf.GL.journal;
  persist.adopt('GL', { ...desk({ rev: 1 }), journal: undefined, equity: undefined, h: 'x', edit: [[2, { id: 2, note: 'plan' }]] });
  assert.deepEqual(S.pf.GL.journal, [{ id: 1 }, { id: 2, note: 'plan' }]);
  assert.deepEqual([before[1].note, S.pf.GL.equity.length, 'edit' in S.pf.GL], [undefined, 1, false]);
});

test('only strikes outside the window are asked for, so most viewers share one answer', () => {
  const rows = Array.from({ length: 41 }, (_, i) => ({ k: 100 + i }));
  S.chains = { 'SOL|E': { sym: 'SOL', rows, atm_strike: 120 } };
  S.pf = { IN: desk(), GL: desk({ pos: [120, 105, 101, 139, 300].map(K => ({ u: 'SOL', c: 'C', K, exp: 'E' })) }) };
  S.basket = [];
  assert.deepEqual(strikesHeld('SOL', 'E', 20).sort((a, b) => a - b), [101, 139, 300]);      // those at the edge as well: the window moves with the price
  assert.equal(strikesHeld('SOL', 'F', 20).length, 0);
  S.chains = {};
  assert.equal(strikesHeld('SOL', 'E', 20).length, 5);
});

test('a chain the user points at is fetched once and used when it is opened', async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; await sleep(20); return reply(200, { sym: 'ETH', expiry: 'E', spot: 1, expiries: [], rows: [], server_time: Date.now(), v: 'a' }); };
  Object.assign(S, { und: 'ETH', active: {}, chains: {}, chainErr: {}, basket: [], pf: { IN: desk(), GL: desk() } });
  warm('ETH'); warm('ETH');
  await pollActive();
  assert.equal(calls, 1);
  assert.equal(S.active.ETH, 'E');
  warm('ETH');                                            // fresh enough already
  assert.equal(calls, 1);
});

// ------------------------------------------------------------------ Strategy Finder
const finder = await import('../static/js/finder.js');
const flat = (o = {}) => {      // options at their fair price, no gap and no charges unless asked for
  const S0 = 100, vol = 0.2, T = 30 / 365, ks = Array.from({ length: 21 }, (_, i) => 90 + i), gap = o.gap || 0;
  const { pts } = finder.odds(S0, vol, T, 0, () => true, 0.5);
  const fair = (K, c) => pts.reduce((a, x) => a + x.m * Math.max(0, c === 'C' ? x.x - K : K - x.x), 0);
  return { S0, vol, T, ks, inside: x => x >= 103, sure: 0.6, price: (K, c, s) => fair(K, c) * (1 + s * gap), fee: () => 0, lot: 1, risk: 50, ...o };
};
test('the finder changes the odds only as far as the view says', () => {
  const inside = x => x > 103, { pts, p } = finder.odds(100, 0.2, 30 / 365, 0, inside, 0.6);
  near(pts.reduce((a, o) => a + o.v, 0), 1); near(pts.filter(o => o.is).reduce((a, o) => a + o.v, 0), 0.6);
  near(p, 1 - N((Math.log(1.03) + 0.02 * 30 / 365) / (0.2 * Math.sqrt(30 / 365))), 0.03);
  const out = pts.filter(o => !o.is);
  near(out[3].v / out[9].v, out[3].m / out[9].m);         // proportions inside each group stay as they were
});
test('at fair prices nothing has an edge without a view, and a gap costs exactly what it should', () => {
  const same = finder.odds(100, 0.2, 30 / 365, 0, x => x >= 103, 0.5).p;
  for (const x of finder.search(flat({ sure: 0.6 })).best) near(x.market, 0, 1e-6);
  assert.equal(finder.search(flat({ sure: same, gap: 0.01 })).best.length, 0);
});
test('every suggestion keeps to the risk limit, checked independently', () => {
  for (const [name, inside, kinds] of [['up', x => x >= 103, ['bull_call', 'call', 'bull_put', 'call_fly']], ['down', x => x <= 97, ['bear_put', 'put', 'bear_call', 'put_fly']],
    ['range', x => x > 96 && x < 104, ['condor', 'fly', 'call_fly', 'put_fly']], ['move', x => Math.abs(x - 100) > 7, ['straddle', 'strangle']]]) {
    const r = finder.search(flat({ inside, sure: 0.8, gap: 0.01, fee: () => 0.2, endFee: () => 0.1, both: name === 'move' }));
    if (name === 'move') assert.ok(r.best.every(x => ['straddle', 'strangle'].includes(x.type)), r.best.map(x => x.type).join());
    assert.ok(r.tried > 1000 && r.best.length, `${name} ${r.tried}`);
    assert.ok(kinds.includes(r.best[0].type), `${name}: ${r.best[0].type}`);
    assert.equal(new Set(r.best.map(x => x.type)).size, r.best.length);
    for (const x of r.best) {
      const pl = S1 => x.legs.reduce((a, l) => a + l.s * l.n * x.q * (Math.max(0, l.c === 'C' ? S1 - l.K : l.K - S1) - l.e), 0);
      const worst = -Math.min(...Array.from({ length: 4001 }, (_, i) => pl(i / 10))) + 0.3 * x.legs.length;
      assert.ok(x.maxLoss <= 50 && Math.abs(worst - x.maxLoss) < 1e-6, `${x.type} ${worst} ${x.maxLoss}`);
      assert.ok(x.right > x.market, x.type);
    }
  }
});
test('nothing is suggested when it cannot be afforded, sized or priced', () => {
  const poor = finder.search(flat({ risk: 0.001 }));
  assert.ok(!poor.best.length && poor.least > 0.001);
  assert.equal(finder.search(flat({ funds: 0 })).best.length, 0);
  assert.equal(finder.search(flat({ price: () => null })).tried, 0);
});
test('a view in words', () => {
  const p = t => finder.parse(t, 25000);
  assert.deepEqual(p('NIFTY between 25,000 and 26,000 by 29 Dec, risk ₹5000'), { risk: 5000, by: [12, 29], a: 25000, b: 26000, view: 'between' });
  assert.deepEqual(p('above 25.5k, 70% sure'), { sure: 0.7, a: 25500, view: 'above' });
  assert.deepEqual(p('falls 2% risking 10k'), { risk: 10000, view: 'below', a: 24500 });
  assert.deepEqual(p('I am bearish'), { view: 'below', a: 25000 });
  assert.deepEqual([p('a big move').view, p('sideways').view, p('24800-25200').view, p('hello').view], ['move', 'between', 'between', undefined]);
});

test('delta and gamma add up to the price movement', () => {
  const day = 864e5, exp = Date.UTC(2026, 11, 29, 10);
  const a = attribute({ c: 'C', K: 25000, q: 65, e: 100, x: 300, pl: 13000, fee: 0, exp: '2026-12-29', s0: 25000, s1: 25300, iv0: 12, iv1: 12, t0: exp - 7 * day, t1: exp - 6 * day }, 'IN');
  near(a.delta + a.gamma, a.dir, 1e-6);
  assert.ok(a.gamma > 0 && a.delta > a.gamma);             // a bought option gains exposure as it goes the right way
  near(a.dir + a.time + a.vol + a.other + a.fee, 13000, 1e-6);
});

test('the coach goes by where the options saw the index', () => {
  const day = 864e5, exp = Date.UTC(2026, 11, 29, 10), t0 = exp - 7 * day, t1 = exp - 6 * day, val = (x, t, v) => bs(x, 25000, 'C', (exp - t) / YEAR_MS, v / 100, 0.065).price;
  const e = val(24950, t0, 12), x = val(25260, t1, 13);
  const j = { c: 'C', K: 25000, q: 65, e, x, pl: (x - e) * 65, fee: 0, exp: '2026-12-29', s0: 25000, f0: 24950, s1: 25300, f1: 25260, iv0: 12, iv1: 13, t0, t1 };
  near(attribute(j, 'IN').other, 0, 1e-6);                                    // bought and sold at the model's price: no bid-ask gap to explain
  assert.ok(Math.abs(attribute({ ...j, f0: undefined, f1: undefined }, 'IN').other) > 100);
});
test('the ticket knows that calendars get no relief on expiry day', () => {
  const today = new Date(Date.now() + 198e5).toISOString().slice(0, 10), ts = Date.parse(today + 'T10:00:00Z'), p = { u: 'NIFTY', c: 'C', K: 25000, e: 50 };
  Object.assign(S, { inst: { NIFTY: { desk: 'IN' } }, spot: { NIFTY: 25000 }, perp: {} });
  assert.equal(margin([{ ...p, q: -65, expTs: ts + 864e5 }, { ...p, q: 65, expTs: ts + 7 * 864e5 }]), 0);
  assert.equal(margin([{ ...p, q: -65, expTs: ts }, { ...p, q: 65, expTs: ts + 7 * 864e5 }]), 0.15 * 65 * 25000);
});

test('strikes bought, sold, held or on order are marked', async () => {
  const { marks, markWords } = await import('../static/js/chain.js');
  const before = [S.und, S.pf, S.basket, S.inst];
  S.inst = { NIFTY: { sym: 'NIFTY', desk: 'IN', lot: 65 } };
  S.und = 'NIFTY';
  const x = (K, c, q, exp = '2026-12-29', u = 'NIFTY') => ({ u, K, c, exp, q });
  S.pf = { GL: desk(), IN: desk({ pos: [x(25000, 'C', 65), x(25000, 'C', 65), x(25200, 'C', -130), x(25000, 'C', 65, '2027-01-05'), x(25000, 'C', 1, '2026-12-29', 'TCS')], pendingOrders: [x(25000, 'P', 65)] }) };
  S.basket = [{ u: 'NIFTY', K: 25200, c: 'C', exp: '2026-12-29', s: 1, lots: 3 }, { u: 'NIFTY', K: 25400, c: 'P', exp: '2026-12-29', s: -1, lots: 1 }];
  const m = marks('NIFTY', '2026-12-29', 65);
  assert.deepEqual([...m.keys()].sort(), ['25000|C', '25000|P', '25200|C', '25400|P']);
  assert.deepEqual(m.get('25000|C'), { leg: 0, held: 2, order: 0 });
  assert.deepEqual(m.get('25200|C'), { leg: 3, held: -2, order: 0 });
  assert.equal(markWords(m.get('25200|C')), 'Buying 3 lots. You are short 2 lots');
  assert.equal(markWords(m.get('25400|P')), 'Selling 1 lot');
  assert.equal(markWords(m.get('25000|P')), 'Order to buy 1 lot');
  [S.und, S.pf, S.basket, S.inst] = before;
});

test('the Time Machine says where its prices come from', async () => {
  const { sourceText } = await import('../static/js/replay.js');
  const t = sourceText({ desk: 'IN', sym: 'SENSEX', who: 'Upstox', days: [{ how: 'trades' }, { how: 'daily' }] });
  assert.match(t, /Real trades.*really traded at.*Upstox/s);
  assert.match(t, /BSE's official file/);
  assert.doesNotMatch(t, /India VIX|bid and ask/);
  assert.match(sourceText({ desk: 'GL', sym: 'BTC', who: 'Upstox', days: [{ how: 'model' }] }), /volatility index/);
});

test('the server sets the pace, except in the Time Machine', async () => {
  const { pace } = await import('../static/js/market.js');
  const before = [S.und, S.active, S.chains, S.replay];
  S.und = 'NIFTY'; S.active = { NIFTY: 'X' }; S.chains = { 'NIFTY|X': { rows: [], every: 1500 } };
  assert.equal(pace(), 1500);
  S.chains['NIFTY|X'].every = null;
  assert.equal(pace(), 4000);
  S.chains['NIFTY|X'].every = 1500; S.replay = {};
  assert.equal(pace(), 4000);
  [S.und, S.active, S.chains, S.replay] = before;
});

test('options on shares stop a quarter of an hour later since December 2026', async () => {
  const { cutoff } = await import('../static/js/util.js');
  assert.deepEqual([cutoff('2026-12-29', 'IN', 'NIFTY'), cutoff('2026-12-29', 'IN', 'TCS'), cutoff('2026-11-23', 'IN', 'TCS')], ['15:30 IST', '15:45 IST', '15:30 IST']);
});

// ------------------------------------------------------------------ the bar at the top
const typed = async (text, o = {}) => (await import('../static/js/command.js')).parseTrade(text, {
  cur: 'NIFTY', find: x => ['NIFTY', 'BANKNIFTY', 'SOL', 'M&M', 'MARUTI', 'ITC'].includes(x), spot: u => ({ NIFTY: 25310, BANKNIFTY: 57800, SOL: 57, ITC: 402 })[u] ?? null,
  expiries: () => [{ code: '2027-01-05' }, { code: '2027-01-12' }], ...o });
const brief = t => t && [t.s, t.u, t.K, t.c, t.lots];

test('a typed trade is read in any order', async () => {
  const want = [-1, 'NIFTY', 25300, 'C', 2];
  for (const text of ['sell 25300 ce 2', 'SELL 25300CE x2', 's 25300 c 2', 'sell 2 25300 ce', 'sell 2 lots nifty 25,300 call', 'short nifty 25300ce 2 lots', '2x 25300 ce sell', 'write 2 lot 25300 calls']) assert.deepEqual(brief(await typed(text)), want, text);
  assert.deepEqual(brief(await typed('buy banknifty 57800 pe')), [1, 'BANKNIFTY', 57800, 'P', 1]);
  assert.deepEqual(brief(await typed('buy sol 57.5 put 10')), [1, 'SOL', 57.5, 'P', 10]);
  assert.deepEqual(brief(await typed('buy itc 400 ce 300')), [1, 'ITC', 400, 'C', 300]);      // of two numbers, the strike is the one near the price
  const atm = await typed('sell atm pe 3');
  assert.deepEqual([atm.atm, atm.K, atm.lots, atm.c], [true, null, 3, 'P']);
  assert.equal((await typed('buy 25300 ce 99999')).lots, 1000);
});

test('a typed expiry is matched to the listed ones, never taken for lots', async () => {
  const a = await typed('sell 25300 ce 12 jan'), b = await typed('sell 25300 ce jan 5 2'), c = await typed('sell 25300 ce 19 jan');
  assert.deepEqual([a.exp, a.lots, a.day], ['2027-01-12', 1, null]);
  assert.deepEqual([b.exp, b.lots], ['2027-01-05', 2]);
  assert.deepEqual([c.exp, c.day, c.lots], [null, '19 Jan', 1]);
});

test('searches are not taken for trades', async () => {
  for (const text of ['', 's', 'b', 'p', 'sol', 'reliance', 'tata 500', 'iron condor', 'short straddle', 'maruti', 'm&m', '500', 'risk', 'call']) assert.equal(await typed(text), null, text);
  assert.equal((await typed('buy')).more, true);
  const off = await typed('sell banknifty 25300 ce 2');      // a NIFTY strike: said so, not taken for lots or for a strike
  assert.deepEqual([off.far, off.K, off.lots, off.more], [25300, null, 2, true]);
  assert.equal((await typed('sell banknifty')).u, 'BANKNIFTY');
});

test('what was left out is offered as choices', async () => {
  const { tradeChoices } = await import('../static/js/command.js');
  const all = async text => tradeChoices(await typed(text)).map(t => t.s + t.c);
  assert.deepEqual(await all('25300'), ['1C', '1P', '-1C', '-1P']);
  assert.deepEqual(await all('sell 25300'), ['-1C', '-1P']);
  assert.deepEqual(await all('25300 pe'), ['1P', '-1P']);
  assert.deepEqual(await all('sell'), []);
});

test('an unlisted strike moves to the nearest one, a far one is refused', async () => {
  const { pickStrike } = await import('../static/js/command.js'), ks = [25200, 25250, 25300];
  assert.deepEqual(pickStrike(ks, 25250), { K: 25250, exact: true });
  assert.deepEqual(pickStrike(ks, 25290), { K: 25300, exact: false });
  for (const K of [25100, 26000]) assert.equal(pickStrike(ks, K), null);
  assert.equal(pickStrike([], 1), null);
});

test('actions are found by the start of any of their words', async () => {
  const { matchesAction } = await import('../static/js/command.js'), a = { label: 'Risk rules', words: 'daily loss limit' };
  for (const q of ['ris', 'rules', 'loss', 'limit daily']) assert.ok(matchesAction(a, q), q);
  assert.ok(!matchesAction(a, 'isk') && !matchesAction(a, 'risk sell'));
});

test('the line shows how much of the trading day has passed', async () => {
  const { dayLine } = await import('../static/js/bar.js'), t = h => Date.parse(`2026-12-31T${h}:00+05:30`), near4 = (a, b) => assert.ok(Math.abs(a - b) < 1e-4, `${a} vs ${b}`);
  const IN = (h, state, next, data = t(h)) => dayLine({ desk: 'IN', now: t(h), session: { state, next_ts: next }, dataTime: data }).at;
  near4(IN('12:30', 'open', t('15:45')), 0.5);
  assert.equal(IN('09:15', 'open', t('15:45')), 0);
  assert.equal(IN('20:30', 'closed', t('09:15') + 864e5, t('15:45')), 1);      // over
  assert.equal(IN('09:05', 'pre_open', t('09:15')), 0);
  assert.equal(IN('08:00', 'closed', t('09:15'), t('15:45') - 864e5), 0);      // not yet
  assert.equal(IN('12:00', 'closed', t('09:15') + 864e5, t('15:45') - 864e5), 0);      // a holiday
  near4(dayLine({ desk: 'GL', now: Date.parse('2026-12-31T06:00:00Z') }).at, 0.25);
  near4(dayLine({ desk: 'IN', now: 150, replay: { start: 100, end: 300 } }).at, 0.25);
});

test('today counts trades closed today and open positions, like the server\'s daily limit', async () => {
  const { todayResult, dayStart } = await import('../static/js/pricing.js'), { limitUsed, dayMarks } = await import('../static/js/bar.js'), { serverNow } = await import('../static/js/api.js');
  const before = [S.pf, S.inst], from = dayStart('IN'), now = serverNow();
  assert.equal(new Date(from + 19800000).getUTCHours(), 0);
  assert.ok(now >= from && now - from < 864e5);
  const j = (t1, pl, o = {}) => ({ id: t1, u: 'NIFTY', K: 25000, c: 'C', q: 65, t0: from - 1, t1, pl, ...o });
  S.pf = { ...S.pf, IN: desk({ journal: [j(from - 5, 900), j(from + 5, -400), j(from + 9, 100)], limits: { day: 1000 } }) };
  assert.deepEqual(todayResult('IN'), { closed: -300, open: 0, total: -300, known: true });
  near(limitUsed('IN'), 0.3);
  S.pf.IN.journal = [...S.pf.IN.journal, j(from + 12, -5000)];
  assert.equal(limitUsed('IN'), 1);
  S.pf.IN.limits = {};
  assert.equal(limitUsed('IN'), null);
  assert.deepEqual(dayMarks({ pos: [{ u: 'NIFTY', K: 25300, c: 'P', q: -65, t: from + 60000 }], journal: [j(from + 120000, 1)] }, from).map(m => m[1]), ['Sold NIFTY 25300 PE', 'Sold NIFTY 25000 CE']);
  [S.pf, S.inst] = before;
});

test('news goes to the bar if it fits, and stays a toast otherwise', async () => {
  const { announce } = await import('../static/js/ui.js'), { on } = await import('../static/js/state.js'), seen = [];
  const real = document.querySelector;
  let toasts = 0;
  document.querySelector = s => { if (s === '#toasts') toasts++; return null; };
  on('news', e => { seen.push(e.text); if (e.text.length < 20) e.taken = true; });
  announce('Sold NIFTY 25300 CE');
  assert.equal(toasts, 0);
  announce('Closed', { action: { label: 'Review', fn() {} } });      // something to press: both
  announce('A long message that the bar has no room for');
  assert.deepEqual([toasts, seen.length], [2, 3]);
  document.querySelector = real;
});

test('page links keep their names when only the icons show', () => {
  const css = readFileSync(new URL('../static/app.css', import.meta.url), 'utf8'), html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
  assert.doesNotMatch(css, /\.mainnav[^{]*span\s*\{\s*display:\s*none/);
  const nav = html.slice(html.indexOf('id="mainnav"'), html.indexOf('</nav>'));
  assert.deepEqual([...nav.matchAll(/<span>(\w+)<\/span><\/a>/g)].map(m => m[1]), ['Terminal', 'Portfolio', 'Analytics', 'Journal']);
});

test('a live stream replaces polling, and polling comes back when it ends', async () => {
  const m = await import('../static/js/market.js'), { on } = await import('../static/js/state.js');
  const cell = mark => ({ mark, bid: mark - 1, src: { mark: 'mid' } }), opened = [];
  const chain = { sym: 'NIFTY', expiry: '2026-12-29', expiries: [{ code: '2026-12-29' }], spot: 25000, v: 'a', stream: true, rows: [{ k: 1, C: cell(5), P: cell(6) }, { k: 2, C: cell(7), P: cell(8) }] };
  const d = { from: 'a', v: 'b', set: { spot: 25001 }, rows: [[1, { mark: 9 }, {}]], server_time: 5 };
  const next = m.withChange(chain, d);
  assert.deepEqual([next.spot, next.v, next.rows[1].C, next.rows[0] === chain.rows[0], chain.rows[1].C.mark], [25001, 'b', { mark: 9, bid: 6, src: { mark: 'mid' } }, true, 7]);
  assert.equal(m.withChange(next, d), null);

  class Source {
    constructor(url) { this.url = url; this.on = {}; this.closed = false; opened.push(this); }
    addEventListener(k, f) { this.on[k] = f; }
    close() { this.closed = true; }
    say(k, x) { this.on[k]({ data: JSON.stringify(x) }); }
  }
  const was = [S.und, S.active, S.chains, S.pf, S.basket, globalThis.fetch, document.hidden];
  let polls = 0, drawn = 0;
  globalThis.EventSource = Source;
  globalThis.fetch = async () => { polls++; return reply(200, { ...chain, stream: false, server_time: Date.now() }); };
  on('chain', () => { drawn++; });
  Object.assign(S, { und: 'NIFTY', active: { NIFTY: '2026-12-29' }, chains: { 'NIFTY|2026-12-29': chain }, pf: {}, basket: [], replay: null });
  document.hidden = false;
  assert.equal(m.streaming(), false);                      // opened, but nothing has come yet: go on polling
  const es = opened[0];
  assert.match(es.url, /^\/api\/stream\?sym=NIFTY&strikes=20&expiry=2026-12-29$/);
  es.say('chain', chain);
  es.say('change', d);
  assert.deepEqual([m.streaming(), opened.length, drawn, S.spot.NIFTY, S.chains['NIFTY|2026-12-29'].rows[1].C.mark, m.refreshText()], [true, 1, 2, 25001, 9, 'live, as prices change']);
  document.hidden = true;                                   // nobody is looking
  assert.equal(m.streaming(), false);
  assert.ok(es.closed);
  document.hidden = false;
  m.streaming();
  opened[1].say('chain', chain);
  assert.equal(m.streaming(), true);
  opened[1].on.end();
  assert.ok(opened[1].closed && polls === 1);               // asked at once
  await sleep(5);
  assert.deepEqual([m.streaming(), opened.length], [false, 2]);
  S.chains['NIFTY|2026-12-29'] = chain;
  assert.deepEqual([m.streaming(), opened.length], [false, 2]);      // not again right away
  delete globalThis.EventSource;
  [S.und, S.active, S.chains, S.pf, S.basket, globalThis.fetch, document.hidden] = was;
});
