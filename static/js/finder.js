// Strategy Finder: from a view on the price to an order. It tries every limited-risk strategy the chain
// allows, at the prices an order would get now and after charges, and ranks them by how well they fit the view.
//
// Where the price ends up: the market's own odds are a lognormal spread around the forward, as wide as
// at-the-money implied volatility says. The user's view changes them as little as possible: prices inside
// the view get the stated probability between them, prices outside share the rest, and within each group
// the market's proportions stay. Results are shown under both sets of odds.
import { S, curDesk, emit } from './state.js';
import { serverNow } from './api.js';
import { N, RATE, YEAR_MS, atmIv, carryOf, estFill, expiryInfo, getChain, intr, lotOf, margin } from './pricing.js';
import { orderFee, costsOn } from './costs.js';
import { fetchChain } from './market.js';
import { dialog, toast } from './ui.js';
import { loadLegs } from './ticket.js';
import { $, esc, money, px, strike, cpLabel, shortDate, tone, debounce } from './util.js';

const NODES = 160, WINGS = 6, WIDTHS = 10, MAX_LOTS = 50;
export const NAMES = {
  call: 'Buy call', put: 'Buy put', bull_call: 'Bull call spread', bear_put: 'Bear put spread', bull_put: 'Bull put spread', bear_call: 'Bear call spread',
  straddle: 'Long straddle', strangle: 'Long strangle', condor: 'Iron condor', fly: 'Iron butterfly', call_fly: 'Call butterfly', put_fly: 'Put butterfly',
};

/** Prices at expiry with their odds: [{ x, m (market), v (view) }], and the market's own chance of the view. */
export function odds(S0, vol, T, r, inside, sure) {
  const sd = vol * Math.sqrt(T), mid = Math.log(S0) + (r - vol * vol / 2) * T, Z = 4.5, w = 2 * Z / NODES, pts = [];
  let total = 0, hit = 0;
  for (let i = 0; i < NODES; i++) {
    const a = -Z + i * w, m = N(a + w) - N(a), x = Math.exp(mid + sd * (a + w / 2)), is = inside(x);
    pts.push({ x, m, is });
    total += m;
    if (is) hit += m;
  }
  const p = hit / total;
  for (const o of pts) {
    o.m /= total;
    o.v = p > 0 && p < 1 ? o.m * (o.is ? sure / p : (1 - sure) / (1 - p)) : o.m;
  }
  return { pts, p };
}

/** Every strategy worth trying on these strikes: { type, legs: [[strike index, 'C' | 'P', side]] }. */
export function* shapes(n) {
  for (let i = 0; i < n; i++) {
    yield { type: 'call', legs: [[i, 'C', 1]] };
    yield { type: 'put', legs: [[i, 'P', 1]] };
    yield { type: 'straddle', legs: [[i, 'C', 1], [i, 'P', 1]] };
    for (let w = 1; w <= WIDTHS; w++) {
      const j = i + w;
      if (j < n) {
        yield { type: 'bull_call', legs: [[i, 'C', 1], [j, 'C', -1]] };
        yield { type: 'bear_call', legs: [[i, 'C', -1], [j, 'C', 1]] };
        yield { type: 'bear_put', legs: [[j, 'P', 1], [i, 'P', -1]] };
        yield { type: 'bull_put', legs: [[j, 'P', -1], [i, 'P', 1]] };
      }
      if (i - w >= 0 && j < n) {
        yield { type: 'call_fly', legs: [[i - w, 'C', 1], [i, 'C', -2], [j, 'C', 1]] };
        yield { type: 'put_fly', legs: [[i - w, 'P', 1], [i, 'P', -2], [j, 'P', 1]] };
      }
    }
    for (let j = i; j < n; j++) {
      if (j > i) yield { type: 'strangle', legs: [[i, 'P', 1], [j, 'C', 1]] };
      for (let w = 1; w <= WINGS; w++) if (i - w >= 0 && j + w < n) yield { type: j === i ? 'fly' : 'condor', legs: [[i - w, 'P', 1], [i, 'P', -1], [j, 'C', -1], [j + w, 'C', 1]] };
    }
  }
}

/**
 * The best strategies for a view.
 * ks: strikes ; price(K, c, side): what an order would pay or get per unit (null: no price) ; fee(c, q, px) and
 * endFee(c, q, value, x): charges to enter and at expiry ; both: the view has two sides (a big move either
 * way), and a strategy has to pay on each of them ; lot ; risk: most that may be lost ; funds: buying power
 * Returns { best: [...], tried, p, least: smallest loss any strategy could be sized to }.
 */
export function search({ S0, vol, T, r = 0, ks, inside, sure, price, fee, endFee = () => 0, both = false, lot, risk, funds = Infinity, top = 5 }) {
  const { pts, p } = odds(S0, vol, T, r, inside, sure), n = ks.length;
  const buy = {}, sell = {}, worth = {};
  for (const c of ['C', 'P']) {
    buy[c] = ks.map(K => price(K, c, 1)); sell[c] = ks.map(K => price(K, c, -1));
    worth[c] = ks.map(K => pts.map(o => intr(o.x, K, c)));
  }
  let tried = 0, least = Infinity;
  const found = [];
  for (const { type, legs } of shapes(n)) {
    const e = legs.map(([i, c, s]) => (s > 0 ? buy : sell)[c][i]);
    if (e.some(v => v == null)) continue;
    tried++;
    const cost = legs.reduce((a, [, , s], k) => a + s * e[k], 0);
    // the loss is largest at a strike, at zero or far above; with these shapes nothing is lost without limit
    const at = x => legs.reduce((a, [i, c, s]) => a + s * intr(x, ks[i], c), 0) - cost;
    let low = Infinity, high = -Infinity;
    for (const x of [0, ...legs.map(([i]) => ks[i]), 10 * ks[n - 1]]) { const v = at(x); low = Math.min(low, v); high = Math.max(high, v); }
    if (low >= 0 && high <= 0) continue;
    const charges = q => legs.reduce((a, [, c, s], k) => a + fee(c, s * q, e[k]), 0), ending = (q, x) => legs.reduce((a, [i, c, s]) => a + endFee(c, s * q, intr(x, ks[i], c), x), 0);
    const loss = q => -low * q + charges(q) + ending(q, S0);
    const one = loss(lot);
    if (one <= 0) continue;                 // a price that promises free money is a stale one
    least = Math.min(least, one);
    let lots = Math.min(MAX_LOTS, Math.floor(risk / one));
    while (lots > 0 && loss(lots * lot) > risk) lots--;
    if (!lots) continue;
    const q = lots * lot, paid = charges(q);
    let mine = 0, market = 0, grow = 0, winMine = 0, winMarket = 0, up = 0, down = 0, inView = 0;
    for (let k = 0; k < NODES; k++) {
      const o = pts[k];
      let v = -cost;
      for (const [i, c, s] of legs) v += s * worth[c][i][k];
      v = v * q - paid - ending(q, o.x);
      mine += o.v * v; market += o.m * v;
      grow += o.v * Math.log(Math.max(0.05, 1 + 0.5 * v / risk));      // rewards gains that come often over rare large ones
      if (v > 0) { winMine += o.v; winMarket += o.m; }
      if (o.is) { if (o.x > S0) up += o.m * v; else down += o.m * v; inView += o.m; }
    }
    const right = up + down;
    if (mine <= 0 || right <= 0 || (both && (up <= 0 || down <= 0))) continue;
    found.push({ type, lots, q, cost: cost * q, fees: paid, maxLoss: loss(q), maxProfit: high > 1e6 * S0 || (type === 'call' || type === 'straddle' || type === 'strangle') ? Infinity : high * q - paid,
      mine, market, winMine, winMarket, right: right / inView, score: grow, legs: legs.map(([i, c, s], k) => ({ K: ks[i], c, s: Math.sign(s), n: Math.abs(s), e: e[k] })) });
  }
  found.sort((a, b) => b.score - a.score);
  const best = [], kinds = new Map();
  for (const x of found) {                  // one of a kind, so that the choices really differ
    if (kinds.has(x.type)) continue;
    if (x.need == null) x.need = Math.max(0, x.cost + x.fees + margin(x.legs.map(l => ({ u: S.und, c: l.c, K: l.K, q: l.s * l.n * x.q, e: l.e }))));
    if (x.need > funds) continue;
    kinds.set(x.type, 1);
    best.push(x);
    if (best.length === top) break;
  }
  return { best, tried, p, least };
}

// ------------------------------------------------------------------ a view in words
const NUM = '(\\d[\\d,]*(?:\\.\\d+)?\\s*k?)', num = t => { const v = parseFloat(t.replace(/,/g, '')); return /k\s*$/i.test(t) ? v * 1000 : v; };
const MONTHS = 'jan feb mar apr may jun jul aug sep oct nov dec'.split(' ');
/** { view, a, b, risk, sure, by } from text such as "between 25000 and 26000 by 29 Dec, risk 5000, 70% sure".
 *  Only what was said is filled in. spot: to turn "up 2%" into a price. */
export function parse(text, spot) {
  let t = ' ' + String(text).toLowerCase().replace(/[₹$]/g, '') + ' ';
  const out = {}, take = (re, f) => { const m = re.exec(t); if (m) { f(m); t = t.replace(m[0], ' '); } return !!m; };
  take(new RegExp(`(?:risk(?:ing)?|lose|loss)\\D{0,16}?${NUM}`), m => { out.risk = num(m[1]); });
  take(/(\d{1,2}(?:\.\d+)?)\s*%\s*(?:sure|certain|confident|chance|likely)/, m => { out.sure = Math.min(0.97, Math.max(0.05, +m[1] / 100)); });
  take(new RegExp(`(\\d{1,2})(?:st|nd|rd|th)?\\s*(${MONTHS.join('|')})[a-z]*`), m => { out.by = [MONTHS.indexOf(m[2]) + 1, +m[1]]; });
  if (take(new RegExp(`(?:between|from|range)?\\s*${NUM}\\s*(?:and|to|-|–)\\s*${NUM}`), m => { [out.a, out.b] = [num(m[1]), num(m[2])].sort((x, y) => x - y); })) out.view = 'between';
  else if (take(/(up|rise|rises|gain|gains|down|fall|falls|drop|drops)\D{0,6}(\d+(?:\.\d+)?)\s*%/, m => { const up = /up|rise|gain/.test(m[1]); out.view = up ? 'above' : 'below'; out.a = spot * (1 + (up ? 1 : -1) * m[2] / 100); }));
  else if (take(new RegExp(`(?:above|over|higher than|cross(?:es)?|>)\\s*${NUM}`), m => { out.a = num(m[1]); })) out.view = 'above';
  else if (take(new RegExp(`(?:below|under|lower than|<)\\s*${NUM}`), m => { out.a = num(m[1]); })) out.view = 'below';
  else if (/big move|volatile|breakout|either way|explode/.test(t)) out.view = 'move';
  else if (/sideways|flat|range|quiet|nowhere|stay/.test(t)) out.view = 'between';
  else if (/\b(up|rise|rises|bull|bullish|higher)\b/.test(t)) { out.view = 'above'; out.a = spot; }
  else if (/\b(down|fall|falls|bear|bearish|lower|crash)\b/.test(t)) { out.view = 'below'; out.a = spot; }
  return out;
}

const round = (v, S0) => { const s = S0 >= 5000 ? 50 : S0 >= 500 ? 5 : S0 >= 50 ? 0.5 : 0.01; return +(Math.round(v / s) * s).toFixed(4); };

/** Charges when an option expires, on average the same as the server's (app/costs.py). */
function endFee(dk, u) {
  if (!costsOn(dk)) return () => 0;
  if (dk === 'IN') { const r = S.costs.IN; return (_c, q, v) => (q ? r.brokerage * (1 + r.gst) + (q > 0 ? Math.abs(q) * v * r.stt_exercise : 0) : 0); }
  const r = S.costs.GL, d = r.delivery[u] ?? r.delivery_other;
  return (_c, q, v, x) => (v > 0 ? Math.abs(q) * Math.min(x * d, v * r.delivery_cap) : 0);
}

// ------------------------------------------------------------------ dialog
export async function open() {
  const u = S.und, dk = curDesk(), st = S.pf[dk], live = (S.expiries[u] || []).filter(e => e.ts > serverNow() + 60000);
  if (!S.spot[u] || !live.length) { toast('Prices are still loading. Try again in a moment.', { kind: 'info' }); return; }
  const S0 = S.spot[u], risk0 = (st.limits || {}).trade || Math.max(1, +(st.start * 0.01).toPrecision(2));
  let pick = null, last = null, token = 0;
  await dialog({
    title: `Find a strategy: ${u}`, wide: true, cancel: '', confirm: 'Close', focus: '#fiText',
    body: `<label class="field">What do you expect?<input class="input" id="fiText" autocomplete="off" placeholder="For example: between ${round(S0 * 0.98, S0)} and ${round(S0 * 1.02, S0)}, risk ${risk0}"></label>
      <div class="seg fi-view" role="group" aria-label="Your view">${[['above', 'Above'], ['below', 'Below'], ['between', 'Between'], ['move', 'Big move']].map(([v, l]) => `<button type="button" data-view="${v}">${l}</button>`).join('')}</div>
      <div class="fi-grid"><label class="field" id="fiAw"><span id="fiAl">Price</span><input class="input num" id="fiA" type="number" step="any" min="0" inputmode="decimal"></label>
        <label class="field" id="fiBw">and<input class="input num" id="fiB" type="number" step="any" min="0" inputmode="decimal"></label>
        <label class="field">At expiry<select class="select" id="fiExp">${live.map(e => `<option value="${esc(e.code)}" ${e.code === S.active[u] ? 'selected' : ''}>${esc(shortDate(e.code))}</option>`).join('')}</select></label>
        <label class="field">Most to lose<input class="input num" id="fiRisk" type="number" step="any" min="0" inputmode="decimal" value="${risk0}"></label></div>
      <label class="field fi-sure" for="fiSure"><span>How sure are you? <b id="fiSureOut"></b></span><input type="range" id="fiSure" min="5" max="95" step="1"></label>
      <div id="fiOut" aria-live="polite"></div>`,
    onOpen: d => {
      const f = id => d.querySelector('#' + id), st0 = { view: 'above', sureSet: false };
      const sd = () => atmIv(u, f('fiExp').value) * Math.sqrt(Math.max(1, expiryInfo(u, f('fiExp').value).ts - serverNow()) / YEAR_MS);
      const setView = (v, keep) => {
        st0.view = v; st0.sureSet = st0.sureSet && keep;
        d.querySelectorAll('[data-view]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.view === v)));
        f('fiBw').hidden = v !== 'between';
        f('fiAl').textContent = v === 'move' ? 'Move of at least (%)' : v === 'between' ? 'Between' : v === 'above' ? 'Above' : 'Below';
        if (keep) return;
        const m = sd();
        f('fiA').value = v === 'move' ? (m * 100).toFixed(1) : round(S0 * (v === 'above' ? 1 + m * 0.3 : v === 'below' ? 1 - m * 0.3 : 1 - m), S0);
        f('fiB').value = round(S0 * (1 + m), S0);
      };
      const run = async () => {
        const mine = ++token, code = f('fiExp').value, e = expiryInfo(u, code), out = f('fiOut'), a = +f('fiA').value, b = +f('fiB').value, risk = +f('fiRisk').value, v = st0.view;
        const bad = !(a > 0) || (v === 'between' && !(b > a)) || !(risk > 0);
        if (bad) { out.innerHTML = `<p class="faint">${v === 'between' && a > 0 && b > 0 && b <= a ? 'The second price must be above the first.' : 'Fill in the price and the most you want to lose.'}</p>`; return; }
        let ch = getChain(u, code);
        if (!ch) {
          out.innerHTML = '<p class="faint">Loading prices…</p>';
          try { ch = await fetchChain(u, code); } catch (x) { out.innerHTML = `<p class="neg">${esc(x.message)}</p>`; return; }
          if (mine !== token) return;
        }
        const inside = v === 'above' ? x => x >= a : v === 'below' ? x => x <= a : v === 'between' ? x => x >= a && x <= b : x => Math.abs(x / S0 - 1) >= a / 100;
        const T = (e.ts - serverNow()) / YEAR_MS, vol = atmIv(u, code), r = RATE[dk] + carryOf(u, code), quoted = ch.live && ch.rows.some(r => r.C.bid && r.C.ask);
        const at = ch.rows.findIndex(r => r.k === ch.atm_strike), ks = ch.rows.slice(Math.max(0, at - 16), at + 17).map(r => r.k);
        // where the exchange quotes prices, a strike without a quote on that side cannot be traded on it
        const price = (K, c, side) => { const p = estFill(u, K, c, code, e.ts, side); return !p || (quoted && p.basis !== (side > 0 ? 'ask' : 'bid')) ? null : p.px; };
        const base = { S0, vol, T, r, ks, inside, price, fee: (c, q, p) => orderFee(dk, u, c, q, p, S0), endFee: endFee(dk, u), both: v === 'move', lot: lotOf(u), risk, funds: st.cash - margin(st.pos) };
        const { p } = odds(S0, vol, T, r, inside, 0.5);
        if (!st0.sureSet) f('fiSure').value = Math.round(Math.min(0.92, p + (1 - p) * 0.35) * 100);
        const sure = +f('fiSure').value / 100;
        f('fiSureOut').textContent = `${Math.round(sure * 100)}%`;
        last = search({ ...base, sure });
        out.innerHTML = results(last, { dk, sure, risk, code, u });
      };
      const soon = debounce(run, 120);
      f('fiText').addEventListener('input', () => {
        const x = parse(f('fiText').value, S0);
        if (x.view) setView(x.view, x.a != null);
        if (x.a != null) f('fiA').value = round(x.a, S0);
        if (x.b != null) f('fiB').value = round(x.b, S0);
        if (x.risk) f('fiRisk').value = x.risk;
        if (x.sure) { f('fiSure').value = x.sure * 100; st0.sureSet = true; }
        if (x.by) { const e = live.find(q => { const [, m, day] = q.code.slice(0, 10).split('-').map(Number); return m > x.by[0] || (m === x.by[0] && day >= x.by[1]); }) || live[live.length - 1]; f('fiExp').value = e.code; }
        soon();
      });
      d.addEventListener('click', ev => {
        const v = ev.target.closest('[data-view]'), use = ev.target.closest('[data-use]');
        if (v) { setView(v.dataset.view); run(); }
        if (use) { pick = { ...last.best[+use.dataset.use], code: f('fiExp').value }; d.querySelector('[data-ok]').click(); }
      });
      for (const id of ['fiA', 'fiB', 'fiRisk']) f(id).addEventListener('input', soon);
      f('fiExp').addEventListener('change', run);
      f('fiSure').addEventListener('input', () => { st0.sureSet = true; f('fiSureOut').textContent = f('fiSure').value + '%'; soon(); });
      setView('above');
      run();
    },
  });
  if (pick) {
    const e = expiryInfo(u, pick.code);
    if (S.active[u] !== pick.code) emit('pick-expiry', pick.code);
    loadLegs(pick.legs.map(l => ({ u, K: l.K, c: l.c, s: l.s, lots: l.n * pick.lots, exp: e.code, expLabel: e.label, expTs: e.ts })));
    toast(`${NAMES[pick.type]} loaded. Check it, then place it.`, { kind: 'info' });
    if (matchMedia('(max-width: 860px)').matches) $('#ticket').scrollIntoView({ block: 'start' });
  }
}

function results({ best, tried, p, least }, { dk, sure, risk }) {
  const pc = v => `${Math.round(v * 100)}%`, m = v => money(v, dk, { sign: true });
  const market = `<p class="fi-odds">The market gives your view about <b>${pc(p)}</b>. You say <b>${pc(sure)}</b>.${sure <= p + 0.005 ? ' You are no more confident than the market, so there is little to gain from this view.' : ''}</p>`;
  if (!best.length) return `${market}<div class="empty"><h3>Nothing fits</h3><p>${Number.isFinite(least) && least > risk ? `The smallest strategy here can lose ${money(least, dk)}. Allow more, or choose another instrument.`
    : tried ? 'After the bid-ask gap and charges, no limited-risk strategy is expected to make money on this view.' : 'Too few strikes have a price right now.'}</p></div>`;
  return `${market}<p class="faint">${tried.toLocaleString()} limited-risk strategies compared, at the prices you would get now, after charges, sized to your limit.</p>
    <ol class="fi-list">${best.map((x, i) => `<li class="fi-card"><div class="fi-head"><b>${NAMES[x.type]}</b><span class="faint">${x.lots} lot${x.lots > 1 ? 's' : ''}</span><span class="grow"></span><button type="button" class="btn btn-primary btn-sm" data-use="${i}">Use this</button></div>
      <p class="fi-legs">${x.legs.map(l => `<span class="${l.s > 0 ? 'pos' : 'neg'}">${l.s > 0 ? 'Buy' : 'Sell'}${l.n > 1 ? ` ${l.n}×` : ''}</span> ${strike(l.K)} ${cpLabel(l.c)} <span class="faint">${px(l.e, dk)}</span>`).join(' · ')}</p>
      <dl class="fi-nums"><div><dt>Most you can lose</dt><dd class="neg">${money(x.maxLoss, dk)}</dd></div><div><dt>Most you can make</dt><dd class="pos">${x.maxProfit === Infinity ? 'No limit' : money(x.maxProfit, dk)}</dd></div>
        <div><dt title="Average result at expiry over the prices inside your view">Average if you are right</dt><dd class="${tone(x.right)}">${m(x.right)}</dd></div>
        <div><dt title="Average result at expiry, and how often it makes money, if your confidence is justified">By your odds</dt><dd class="${tone(x.mine)}">${m(x.mine)} <small>wins ${pc(x.winMine)}</small></dd></div>
        <div><dt title="The same if the market's odds are right instead. Usually negative: the bid-ask gap and charges have to be paid by somebody">By the market's odds</dt><dd class="${tone(x.market)}">${m(x.market)} <small>wins ${pc(x.winMarket)}</small></dd></div>
        <div><dt>Funds used</dt><dd>${money(x.need, dk)}</dd></div></dl></li>`).join('')}</ol>
    <p class="faint">These follow from what you entered and are not advice. If your view is wrong, expect to lose up to the amount shown.</p>`;
}
