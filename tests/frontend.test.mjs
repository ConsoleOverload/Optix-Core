// Frontend unit tests (no browser, no dependencies).  Run:  node --test tests/
import test from 'node:test';
import assert from 'node:assert/strict';

// minimal browser stand-ins, enough for modules that only touch the DOM when they render
const store = new Map();
globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)) };
globalThis.document = { hidden: false, querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };
globalThis.window = globalThis;
globalThis.location = { href: '' };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });

const { esc, safeCell, toCsv, shortDate, weekday } = await import('../static/js/util.js');
const { S } = await import('../static/js/state.js');
const { positionsTable, ordersTable, updatePositionCells } = await import('../static/js/positions.js');
const persist = await import('../static/js/persist.js');
const { margin, probProfit, analyzePayoff, N, YEAR_MS, bs } = await import('../static/js/pricing.js');
const { nextId } = await import('../static/js/trade.js');
const { pollingPaused, pollActive } = await import('../static/js/market.js');
const { strikeIndex } = await import('../static/js/oi.js');
const { plainWords, dateSteps } = await import('../static/js/ticket.js');

const desk = (o = {}) => ({ cash: 100, start: 100, real: 0, pos: [], pendingOrders: [], journal: [], uid: 0, notices: [], equity: [], rev: 0, ...o });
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

test('a save adopts what the server stored but keeps ids already handed out', async () => {
  S.pf.IN = desk({ junk: 1 }); S.pf.GL = desk();
  let sent = 0;
  globalThis.fetch = async (_u, o) => { sent++; await sleep(10); const b = JSON.parse(o.body); delete b.junk; return reply(200, { state: { ...b, rev: 1 }, events: [] }); };
  persist.save('IN');
  const flushed = persist.flushSaves();
  nextId('IN'); nextId('IN');
  await flushed;
  assert.deepEqual([sent, S.pf.IN.rev, S.pf.IN.uid, 'junk' in S.pf.IN], [1, 1, 2, false]);
});

test('flush waits for a running save and then sends the newer edit', async () => {
  S.pf.IN = desk();
  const seen = [];
  globalThis.fetch = async (_u, o) => { const b = JSON.parse(o.body); seen.push([b.cash, b.rev]); await sleep(20); return reply(200, { state: { ...b, rev: b.rev + 1 }, events: [] }); };
  persist.save('IN');
  const first = persist.flushSaves();
  S.pf.IN.cash = 42; persist.save('IN');
  await persist.flushSaves();
  await first;
  assert.deepEqual(seen, [[100, 0], [42, 1]]);
  assert.deepEqual([S.pf.IN.cash, S.pf.IN.rev, persist.hasUnsaved()], [42, 2, false]);
});

test('a failed save stays pending and is not lost', async () => {
  S.pf.IN = desk({ cash: 7 });
  globalThis.fetch = async () => { throw new Error('offline'); };
  persist.save('IN');
  await persist.flushSaves();
  assert.equal(persist.hasUnsaved(), true);
  persist.applyPortfolios({ IN: desk({ cash: 999 }) });
  assert.equal(S.pf.IN.cash, 7);
  globalThis.fetch = async (_u, o) => reply(200, { state: JSON.parse(o.body), events: [] });
  await persist.retrySaves();
  assert.equal(persist.hasUnsaved(), false);
});

test('a conflict loads the server state', async () => {
  S.pf.IN = desk({ cash: 1 });
  globalThis.fetch = async () => reply(409, { error: 'x', state: desk({ cash: 55, rev: 9 }) });
  persist.save('IN');
  await persist.flushSaves();
  assert.deepEqual([S.pf.IN.cash, S.pf.IN.rev, persist.hasUnsaved()], [55, 9, false]);
});

test('polling rests only when hidden with nothing at stake', () => {
  S.pf.IN = desk(); S.pf.GL = desk();
  assert.equal(pollingPaused(), false);
  document.hidden = true;
  assert.equal(pollingPaused(), true);
  S.pf.GL.pendingOrders.push({ id: 1 });
  assert.equal(pollingPaused(), false);
  document.hidden = false;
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
  globalThis.fetch = async (_u, o) => reply(200, { state: JSON.parse(o.body), events: [] });
  assert.equal(await persist.importLegacy(), 1);
  assert.deepEqual([S.pf.IN.cash, S.pf.IN.pos.length], [100, 1]);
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

const near = (a, b, eps = 1e-3) => assert.ok(Math.abs(a - b) < eps, `${a} vs ${b}`);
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

test('closing the page sends unsaved work once', () => {
  S.pf.IN = desk();
  let n = 0;
  globalThis.fetch = async () => { n++; return reply(200, { state: desk(), events: [] }); };
  persist.save('IN');
  persist.saveOnUnload(); persist.saveOnUnload();
  assert.equal(n, 1);
  setTimeout(() => process.exit(process.exitCode ?? 0), 50).unref();
});
