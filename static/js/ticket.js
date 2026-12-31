// Order ticket: option strategy builder (presets, legs, estimates, payoff) and the perpetual
// futures ticket for instruments that have one.
import { S, curDesk, getPref, setPref, emit } from './state.js';
import { serverNow } from './api.js';
import { fetchChain } from './market.js';
import { getChain, expiryInfo, closedReason, estFill, quote, priceInfo, lotOf, analyzePayoff, probProfit, atmIv, carryOf, margin, RATE, YEAR_MS } from './pricing.js';
import { orderCheck, placeOptions, placePerp, legQty, nextId } from './trade.js';
import { payoffChart } from './charts.js';
import { announce, dialog, toast, bindTabs, setTabState } from './ui.js';
import { orderFee, costsOn } from './costs.js';
import { $, esc, icon, money, px, num, qty, strike, cpLabel, contract, shortDate, DESKS, tone, pct, countdown, clamp, motion, expiryLong } from './util.js';

let mode = 'options';           // options | perp
let orderType = 'MKT';
let perpSide = 1;
let showPresets = getPref('presets', '1') !== '0';
let presetSide = getPref('presetSide', 'all');   // all | buy | sell

const PRESETS = [
  ['Bullish', [['buy_call', 'Buy call', 'Long ATM call: profits if the underlying rises; risk limited to the premium'],
    ['bull_call', 'Bull call spread', 'Buy ATM call, sell a higher call: cheaper, capped upside'],
    ['bull_put', 'Bull put spread', 'Sell a put below spot, buy a lower put: collect a credit, defined risk']]],
  ['Bearish', [['buy_put', 'Buy put', 'Long ATM put: profits if the underlying falls; risk limited to the premium'],
    ['bear_put', 'Bear put spread', 'Buy ATM put, sell a lower put: cheaper, capped downside payoff'],
    ['bear_call', 'Bear call spread', 'Sell a call above spot, buy a higher call: collect a credit, defined risk']]],
  ['Range', [['iron_condor', 'Iron condor', 'Short strangle with protective wings: profits in a range, defined risk'],
    ['iron_fly', 'Iron butterfly', 'Short ATM straddle with wings: higher credit, narrower range, defined risk'],
    ['short_straddle', 'Short straddle', 'Sell ATM call and put: maximum time decay, unlimited risk on a big move'],
    ['short_strangle', 'Short strangle', 'Sell OTM call and put: wider range, unlimited risk on a big move']]],
  ['Big move', [['long_straddle', 'Long straddle', 'Buy ATM call and put: profits from a large move either way'],
    ['long_strangle', 'Long strangle', 'Buy OTM call and put: cheaper, needs a larger move']]],
];
/** [id, name] of every strategy, for the box at the top. */
export const presetList = () => PRESETS.flatMap(([, l]) => l.map(([id, label]) => [id, label]));
const PRESET_LEGS = {
  buy_call: [[0, 'C', 1]], buy_put: [[0, 'P', 1]],
  bull_call: [[0, 'C', 1], [2, 'C', -1]], bear_put: [[0, 'P', 1], [-2, 'P', -1]],
  bull_put: [[-1, 'P', -1], [-3, 'P', 1]], bear_call: [[1, 'C', -1], [3, 'C', 1]],
  long_straddle: [[0, 'C', 1], [0, 'P', 1]], long_strangle: [[2, 'C', 1], [-2, 'P', 1]],
  short_straddle: [[0, 'C', -1], [0, 'P', -1]], short_strangle: [[2, 'C', -1], [-2, 'P', -1]],
  iron_condor: [[2, 'C', -1], [4, 'C', 1], [-2, 'P', -1], [-4, 'P', 1]],
  iron_fly: [[0, 'C', -1], [0, 'P', -1], [3, 'C', 1], [-3, 'P', 1]],
};

/** Buying strategies start with a debit and a limited loss; selling strategies collect a credit. */
const BUYING = new Set(['buy_call', 'buy_put', 'bull_call', 'bear_put', 'long_straddle', 'long_strangle']);
function presetRows() {
  const show = id => presetSide === 'all' || BUYING.has(id) === (presetSide === 'buy');
  return PRESETS.map(([g, list]) => [g, list.filter(([id]) => show(id))]).filter(([, list]) => list.length)
    .map(([g, list]) => `<div class="preset-row"><span>${g}</span><div class="chips">
      ${list.map(([id, label, tip]) => `<button type="button" class="chip" data-preset="${id}" title="${esc(tip)}">${label}</button>`).join('')}</div></div>`).join('');
}

// ------------------------------------------------------------------ structure
export function renderTicket() {
  const i = S.inst[S.und], dk = curDesk(), perp = !!(i && i.has_perp && !S.replay);      // only options have a past to practise on
  if (!perp && mode === 'perp') mode = 'options';
  $('#ticket').innerHTML = `
    <div class="ticket-tabs" role="tablist" aria-label="Order ticket" id="tkTabs">
      <h2 class="sr-only" id="h-ticket">Order ticket</h2>
      <button type="button" role="tab" class="ticket-tab" data-tab="options" aria-controls="tkOptions">${icon('layers')}Options</button>
      <button type="button" role="tab" class="ticket-tab perp" data-tab="perp" aria-controls="tkPerp" ${perp ? '' : 'hidden'}>${icon('bolt')}Perpetual</button>
      <span class="grow"></span><span class="badge" title="Orders for ${esc(i ? i.sym : '')} use the ${DESKS[dk].name}">${DESKS[dk].name}</span>
    </div>
    <div class="ticket-body" id="tkOptions" role="tabpanel" aria-label="Options strategy">
      <section class="ticket-sec">
        <div class="sec-title"><h3>Strategy presets</h3>
          ${S.features.finder ? `<button type="button" class="btn btn-secondary btn-sm" id="tkFind">${icon('bulb', 'ic-sm')}Find one for my view</button>` : ''}
          <button type="button" class="btn btn-quiet btn-sm" id="tkPresetToggle" aria-expanded="${showPresets}" aria-controls="tkPresets">${showPresets ? 'Hide' : 'Show'}</button></div>
        <div class="presets" id="tkPresets" ${showPresets ? '' : 'hidden'}>
          <div class="seg" role="group" aria-label="Show strategies">${[['all', 'All'], ['buy', 'Buying'], ['sell', 'Selling']].map(([v, l]) =>
            `<button type="button" data-pside="${v}" aria-pressed="${v === presetSide}">${l}</button>`).join('')}</div>
          <div class="presets" id="tkPresetRows">${presetRows()}</div>
        </div>
      </section>
      <section class="ticket-sec">
        <div class="sec-title"><h3 id="tkLegsH">Legs</h3><button type="button" class="btn btn-quiet btn-sm" id="tkClear" hidden>${icon('trash', 'ic-sm')}Clear</button></div>
        <div class="leg-expiry"><label for="tkExpiry">Expiry</label><select class="select sm auto" id="tkExpiry" data-focus="tk-exp"></select>
          <span class="faint" id="tkExpLeft"></span></div>
        <div class="legs" id="tkLegs" aria-labelledby="tkLegsH"></div>
      </section>
      <section class="ticket-sec" id="tkOrderSec" hidden>
        <div class="sec-title"><h3>Order</h3>
          <div class="seg" role="radiogroup" aria-label="Order type">
            <button type="button" role="radio" data-ot="MKT" aria-checked="${orderType === 'MKT'}">Market</button>
            <button type="button" role="radio" data-ot="LMT" aria-checked="${orderType === 'LMT'}">Limit</button></div></div>
        <div class="bracket" id="tkBracket"><label class="field">Stop-loss (optional)<input class="input num" id="tkSl" type="number" step="any" min="0" inputmode="decimal"></label>
          <label class="field">Target (optional)<input class="input num" id="tkTp" type="number" step="any" min="0" inputmode="decimal"></label></div>
        <p class="assume" id="tkAssume">${icon('info', 'ic-sm')}<span></span></p>
        <dl class="metrics mt-s" id="tkMetrics"></dl>
        <p class="plain" id="tkPlain"></p>
      </section>
      <section class="ticket-sec" id="tkPayoffSec" hidden>
        <div class="sec-title"><h3>Payoff</h3><span class="faint" id="tkHorizon"></span></div>
        <div class="payoff-box chart-box" id="tkPayoff" aria-describedby="tkReadout"></div>
        <div class="chart-readout" id="tkReadout">Touch, hover or use the arrow keys on the chart to read values.</div>
        <div class="legend"><span><i class="lg-exp"></i>At expiry</span><span><i class="lg-today"></i><span id="tkCurve">Today (model)</span></span><span><i class="lg-spot"></i>Spot</span><span>Ticks on zero line = breakevens</span></div>
        <div class="whatif" role="group" aria-labelledby="wiH">
          <div class="sec-title"><h3 id="wiH">What if</h3><button type="button" class="btn btn-quiet btn-sm" id="wiReset" hidden>Reset</button></div>
          ${[['wiDate', 'Date'], ['wiPx', 'Price'], ['wiIv', 'Volatility']].map(([id, l]) =>
            `<label for="${id}">${l}</label><input type="range" id="${id}" value="0"><output for="${id}" id="${id}Out"></output>`).join('')}
          <p class="wi-res" id="wiRes" aria-live="polite"></p>
        </div>
      </section>
    </div>
    <div class="ticket-body" id="tkPerp" role="tabpanel" aria-label="Perpetual futures" hidden>${perp ? perpMarkup(i) : ''}</div>
    <div class="ticket-foot" id="tkFoot">
      <div class="funds-row"><span>Available <b id="tkAvail">—</b></span><span id="tkAfterWrap">After order <b id="tkAfter">—</b></span></div>
      <p class="form-msg err" id="tkMsg" role="alert"></p>
      <button type="button" class="btn-link" id="tkReplay" hidden>Practise on a past session meanwhile</button>
      <div class="ticket-actions"><button type="button" class="btn btn-primary btn-lg" id="tkPlace" disabled>Place order</button></div>
    </div>`;
  bindTabs($('#tkTabs'), t => setMode(t));
  if (whatFor !== S.und) { whatFor = S.und; resetWhatIf(); }
  setMode(mode);
  renderLegs();
}

function perpMarkup(i) {
  const lev = getPref('lev', '5');
  return `<section class="ticket-sec">
      <div class="sec-title"><h3>${esc(i.perp)} perpetual</h3><span class="badge brass" id="pfVenue">Linear perp</span></div>
      <div class="seg side" role="radiogroup" aria-label="Direction" id="pfSide">
        <button type="button" role="radio" data-side="1" aria-checked="${perpSide > 0}" aria-pressed="${perpSide > 0}">Long</button>
        <button type="button" role="radio" data-side="-1" aria-checked="${perpSide < 0}" aria-pressed="${perpSide < 0}">Short</button></div>
      <div class="perp-grid mt">
        <label class="field">Contracts<input class="input num" id="pfQty" type="number" min="1" step="1" value="1" inputmode="numeric">
          <span class="field-hint" id="pfQtyHint"></span></label>
        <label class="field">Leverage<select class="select" id="pfLev">${[2, 5, 10, 20, 25, 50].map(l => `<option value="${l}" ${String(l) === lev ? 'selected' : ''}>${l}×</option>`).join('')}</select>
          <span class="field-hint">Sets the margin estimate</span></label>
        <label class="field">Order type<select class="select" id="pfType"><option value="MKT">Market</option><option value="LMT">Limit</option></select></label>
        <label class="field" id="pfLmtWrap" hidden>Limit price<input class="input num" id="pfLmt" type="number" step="any" inputmode="decimal"></label>
        <label class="field">Stop-loss (optional)<input class="input num" id="pfSl" type="number" step="any" min="0" inputmode="decimal"></label>
        <label class="field">Target (optional)<input class="input num" id="pfTp" type="number" step="any" min="0" inputmode="decimal"></label>
      </div>
    </section>
    <section class="ticket-sec"><dl class="metrics" id="pfMetrics"></dl>
      <p class="perp-note mt-s">${icon('info', 'ic-sm')} Simulated at the exchange's mark price${i.sym === 'XAUUSD' ? ' for a token backed by one troy ounce of gold' : ''}: Bybit, or Delta India if Bybit is down. Funding payments and automatic liquidation are not modelled.</p>
    </section>`;
}

function setMode(m) {
  mode = m;
  setTabState($('#tkTabs'), m);
  $('#tkOptions').hidden = m !== 'options';
  $('#tkPerp').hidden = m !== 'perp';
  updateTicket();
}

// ------------------------------------------------------------------ legs
export function addLeg(K, c, s, lots = 0) {
  const e = expiryInfo(S.und, S.active[S.und]);
  if (!e || e.ts <= serverNow()) { toast('This expiry has closed and no longer accepts orders.', { kind: 'warn' }); return; }
  if (mode !== 'options') setMode('options');
  const ex = S.basket.find(l => l.K === K && l.c === c && l.exp === e.code);
  if (ex) Object.assign(ex, { s }, lots && { lots, limit: null });
  else S.basket.push({ id: nextId(), u: S.und, K, c, s, lots: lots || 1, exp: e.code, expLabel: e.label, expTs: e.ts });
  basketChanged();
}

export function loadPreset(id) {
  const ch = getChain(S.und, S.active[S.und]), e = expiryInfo(S.und, S.active[S.und]);
  if (!ch || !e) { toast('The option chain is still loading.', { kind: 'info' }); return; }
  const ks = ch.rows.map(r => r.k), ai = Math.max(0, ks.indexOf(ch.atm_strike));
  S.basket = PRESET_LEGS[id].map(([off, c, s]) => ({
    id: nextId(), u: S.und, K: ks[Math.max(0, Math.min(ks.length - 1, ai + off))], c, s, lots: 1,
    exp: e.code, expLabel: e.label, expTs: e.ts,
  }));
  basketChanged();
  if (window.matchMedia('(max-width: 860px)').matches) return;    // phones: the bar at the bottom already shows the legs
  const name = PRESETS.flatMap(([, l]) => l).find(([k]) => k === id)[1];
  toast(`${name} loaded for the ${shortDate(e.code)} expiry. Adjust strikes or lots, then place it.`, { kind: 'info' });
}

/** Take over a strategy found elsewhere. */
export function loadLegs(legs) {
  if (mode !== 'options') setMode('options');
  S.basket = legs.map(l => ({ ...l, id: nextId() }));
  basketChanged();
}

export function clearBasket() { S.basket = []; basketChanged(); }
export function purgeExpiredLegs() {
  const before = S.basket.length;
  S.basket = S.basket.filter(l => l.expTs > serverNow() && l.u === S.und);
  if (S.basket.length !== before) {
    toast('Removed strategy legs on an expiry that has closed.', { kind: 'warn' });
    basketChanged();
  }
}

let expKey = '';
/** The strategy's expiry. Changing it moves every leg; legs picked from other expiries show as mixed. */
function renderLegExpiry() {
  const sel = $('#tkExpiry');
  if (!sel) return;
  const now = serverNow(), dk = curDesk(), list = (S.expiries[S.und] || []).filter(e => e.ts > now);
  const codes = [...new Set(S.basket.map(l => l.exp))];
  const cur = codes.length > 1 ? '' : codes[0] || S.active[S.und] || '';
  const key = [S.und, list.map(e => e.code).join(), codes.length > 1, cur].join('|');
  if (key !== expKey || !sel.options.length) {
    expKey = key;
    sel.innerHTML = (codes.length > 1 ? '<option value="" selected disabled>Mixed expiries</option>' : '') +
      list.map(e => `<option value="${esc(e.code)}" ${e.code === cur ? 'selected' : ''}>${esc(shortDate(e.code))} · ${esc(e.kind || '')}</option>`).join('');
    sel.disabled = !list.length;
  }
  const e = list.find(x => x.code === cur);
  $('#tkExpLeft').textContent = e ? `${countdown(e.ts - now)} left (${DESKS[dk].tzLabel})` : '';
}

async function moveToExpiry(code) {
  const u = S.und, e = expiryInfo(u, code), sel = $('#tkExpiry');
  if (!e) return;
  let ch;
  sel.disabled = true;
  try { ch = await fetchChain(u, code, 40); }
  catch (err) { toast(`Couldn't load the ${shortDate(code)} expiry: ${err.message}`, { kind: 'warn' }); }
  sel.disabled = false;
  expKey = '';
  if (!ch || ch.expiry !== code || u !== S.und) { renderLegExpiry(); return; }
  let snapped = 0;
  for (const l of S.basket) {
    // the new expiry may not list the same strikes: use the nearest one that exists
    const K = ch.rows.reduce((a, r) => (Math.abs(r.k - l.K) < Math.abs(a - l.K) ? r.k : a), ch.rows[0].k);
    if (K !== l.K) snapped++;
    Object.assign(l, { K, exp: e.code, expLabel: e.label, expTs: e.ts, limit: null });
  }
  emit('pick-expiry', code);
  basketChanged();
  if (S.basket.length) toast(`Strategy moved to the ${shortDate(code)} expiry.${snapped ? ` ${snapped} strike${snapped > 1 ? 's were' : ' was'} not listed there and moved to the nearest one.` : ''}`, { kind: 'info' });
}

function basketChanged() { renderLegs(); emit('basket'); }

function strikeOptions(l) {
  const ch = getChain(l.u, l.exp);
  const ks = ch ? ch.rows.map(r => r.k) : [l.K];
  if (!ks.includes(l.K)) ks.push(l.K);
  ks.sort((a, b) => a - b);
  return ks.map(k => `<option value="${k}" ${k === l.K ? 'selected' : ''}>${strike(k)}</option>`).join('');
}

export function renderLegs() {
  const box = $('#tkLegs');
  if (!box) return;
  const dk = curDesk(), legs = S.basket;
  $('#tkClear').hidden = !legs.length;
  $('#tkOrderSec').hidden = !legs.length;
  $('#tkPayoffSec').hidden = !legs.length;
  const year = new Date(serverNow()).getUTCFullYear();
  box.innerHTML = legs.length ? legs.map(l => `
    <div class="leg" data-leg="${l.id}">
      <div class="side"><button type="button" class="${l.s > 0 ? 'buy' : 'sell'}" data-flip="${l.id}" data-focus="flip-${l.id}"
        aria-label="${l.s > 0 ? 'Buy' : 'Sell'} leg. Switch to ${l.s > 0 ? 'sell' : 'buy'}">${l.s > 0 ? 'BUY' : 'SELL'}</button></div>
      <div class="what">
        <label class="sr-only" for="lk-${l.id}">Strike</label>
        <select class="select sm auto" id="lk-${l.id}" data-strike="${l.id}" data-focus="k-${l.id}">${strikeOptions(l)}</select>
        <span class="cp">${cpLabel(l.c)}</span><span class="pill" title="Expires ${esc(l.expLabel)}">${esc(shortDate(l.exp, year))}</span>
      </div>
      <div class="lots"><div class="stepper" role="group" aria-label="Lots for ${esc(contract(l))}">
        <button type="button" data-lots-dec="${l.id}" aria-label="One lot fewer">${icon('minus', 'ic-sm')}</button>
        <input type="number" min="1" max="1000" value="${l.lots}" data-lots="${l.id}" data-focus="lots-${l.id}" aria-label="Lots" inputmode="numeric">
        <button type="button" data-lots-inc="${l.id}" aria-label="One lot more">${icon('plus', 'ic-sm')}</button></div></div>
      <button type="button" class="icon-btn sm x" data-del="${l.id}" aria-label="Remove ${esc(contract(l))} leg">${icon('x')}</button>
      <div class="px"><span>${qty(Math.abs(legQty(l)), dk)} qty</span><span id="lp-${l.id}"></span>
        ${orderType === 'LMT' ? `<label class="nowrap">Limit <input class="input num sm" type="number" step="${dk === 'IN' ? 0.05 : 'any'}" min="0" data-limit="${l.id}" data-focus="lim-${l.id}" value="${l.limit ?? ''}" aria-label="Limit price for ${esc(contract(l))}"></label>` : ''}</div>
    </div>`).join('')
    : `<div class="legs-empty">Select <b>B</b> or <b>S</b> (or a bid/ask) in the chain, or pick a preset, to build an order.</div>`;
  updateTicket();
}

// ------------------------------------------------------------------ live numbers
export function updateTicket() {
  if (!$('#tkFoot')) return;
  renderLegExpiry();
  if (mode === 'perp') return updatePerp();
  const dk = curDesk(), legs = S.basket, s = S.pf[dk];
  const avail = s ? s.cash - margin(s.pos) : null;
  $('#tkAvail').textContent = money(avail, dk);
  const place = $('#tkPlace'), msg = $('#tkMsg');
  if (!legs.length) {
    $('#tkAfter').textContent = '—';
    place.disabled = true; place.className = 'btn btn-primary btn-lg'; place.textContent = 'Place order';
    msg.textContent = '';
    offerReplay();
    renderTicketBar(null);
    return;
  }
  offerReplay();
  // per-leg estimates
  for (const l of legs) {
    const f = estFill(l.u, l.K, l.c, l.exp, l.expTs, l.s), el = $('#lp-' + l.id);
    if (el) el.innerHTML = f ? `Est. <b>${px(f.px, dk)}</b> <span class="faint">${f.basis === 'model' ? 'model price' : esc(f.basis)}</span>` : 'Est. <span class="faint">loading…</span>';
    if (orderType === 'LMT' && l.limit == null && f) {
      l.limit = +f.px.toFixed(dk === 'IN' ? 2 : 4);
      const inp = document.querySelector(`[data-limit="${l.id}"]`);
      if (inp && document.activeElement !== inp) inp.value = l.limit;
    }
  }
  const chk = orderCheck(legs);
  const now = serverNow();
  const expired = legs.some(l => l.expTs <= now);
  let block = null;
  if (expired) block = 'A leg is on an expiry that has closed. Remove it to continue.';
  else if (chk.missing) block = 'Waiting for prices…';
  else if (orderType === 'MKT' && closedReason(S.und)) block = `${closedReason(S.und)} Switch to Limit to place an order that waits for the open.`;
  else if (orderType === 'MKT' && !chk.ok) block = `Not enough virtual funds: about ${money(chk.cost + chk.fees + chk.marginAdd, dk)} needed (premium, charges and margin), ${money(chk.available, dk)} available.`;
  else if (orderType === 'LMT' && legs.some(l => !(l.limit > 0))) block = 'Enter a limit price for each leg.';
  msg.textContent = block && block !== 'Waiting for prices…' ? block : '';
  $('#tkAfter').textContent = orderType === 'MKT' && !chk.missing ? money(chk.after, dk) : '—';
  $('#tkAfterWrap').title = orderType === 'LMT' ? 'Funds are checked when each limit order fills' : 'Cash after premium and charges, less estimated margin';
  place.disabled = !!block;
  const multi = legs.length > 1;
  place.className = 'btn btn-lg ' + (multi ? 'btn-primary' : legs[0].s > 0 ? 'btn-buy' : 'btn-sell');
  place.textContent = multi ? `Review ${legs.length}-leg ${orderType === 'LMT' ? 'limit ' : ''}order`
    : `${legs[0].s > 0 ? 'Buy' : 'Sell'} ${legs[0].lots} lot${legs[0].lots > 1 ? 's' : ''} · ${strike(legs[0].K)} ${cpLabel(legs[0].c)}${orderType === 'LMT' ? ' (limit)' : ''}`;
  $('#tkAssume span').textContent = orderType === 'MKT'
    ? `Market orders fill at the quoted ask (buy) or bid (sell). With no quote they fill at the mark${costsOn(dk) ? ' plus 0.5% assumed slippage' : ''}. Margin is a SPAN-like estimate.`
    : `Each leg rests on the server as its own order and fills when the market reaches your price, even with the app closed${dk === 'IN' ? ' (NSE and BSE: in market hours)' : ''}. Legs can fill at different times, and funds are not set aside: they are checked when each order fills.`;
  $('#tkBracket').hidden = multi;
  renderMetrics(legs, chk, dk);
  renderPayoff(legs, chk, dk);
  renderTicketBar(chk);
}

/** While NSE and BSE are closed, point to the Time Machine. */
function offerReplay() { $('#tkReplay').hidden = !S.features.replay || !!S.replay || !closedReason(S.und) || closedReason(S.und).startsWith('Waiting'); }

function basketGreeks(legs) {
  let d = 0, t = 0, v = 0, ok = true;
  for (const l of legs) {
    const q = quote(l.u, l.K, l.c, l.exp), n = legQty(l);
    if (!q) { ok = false; continue; }
    d += n * q.delta; t += n * q.theta; v += n * q.vega;
  }
  return { d, t, v, ok };
}

/** Chance of any profit at the nearest expiry, from the at-the-money IV of that expiry. */
function popOf(legs, a, dk) {
  const near = legs.reduce((m, l) => (l.expTs < m.expTs ? l : m));
  return probProfit(a.atExp, S.spot[S.und], atmIv(near.u, near.exp), (a.horizon - a.now) / YEAR_MS, RATE[dk] + carryOf(near.u, near.exp));
}

let lastAnalysis = null;
function analysis(legs, chk, dk) {
  const S0 = S.spot[S.und];
  if (!S0 || chk.missing) return null;
  const pl = legs.map((l, i) => {
    const q = quote(l.u, l.K, l.c, l.exp);
    return { c: l.c, K: l.K, q: legQty(l), e: chk.fills[i].px, expTs: l.expTs, iv: q && q.iv ? q.iv / 100 : atmIv(l.u, l.exp), carry: carryOf(l.u, l.exp) };
  });
  return analyzePayoff(pl, S0, dk, chk.fees);
}

function renderMetrics(legs, chk, dk) {
  const box = $('#tkMetrics');
  const a = lastAnalysis = analysis(legs, chk, dk);
  const g = basketGreeks(legs);
  const u = S.und;
  const cost = chk.missing ? null : chk.cost;
  const maxP = !a ? '—' : a.unlimitedProfit ? 'Unlimited' : money(a.maxProfit, dk, { sign: true });
  const maxL = !a ? '—' : a.unlimitedLoss ? 'Unlimited' : money(a.maxLoss, dk, { sign: true });
  const lossNote = a && a.unlimitedLoss ? `<small>Loss keeps growing if ${esc(u)} rises (net short calls)</small>`
    : a && a.lossToZero && a.maxLoss < 0 ? `<small>Reached only if ${esc(u)} falls to zero</small>` : '';
  const pop = a ? popOf(legs, a, dk) : null;
  const need = cost == null ? null : Math.max(0, cost + chk.fees + chk.marginAdd);
  const out = cost == null || !costsOn(dk) ? null : legs.reduce((t, l, i) => t + orderFee(dk, l.u, l.c, -legQty(l), chk.fills[i].px, S.spot[u]), 0);
  $('#tkPlain').textContent = a ? plainWords(a, dk) : '';
  box.innerHTML = `
    <div class="wide"><dt title="Virtual cash this order uses: net premium plus the margin it adds">Capital needed</dt><dd>${money(need, dk)}${need == null ? '' : ` <small>${cost > 0 ? `premium ${money(cost, dk)}` : `credit ${money(-cost, dk)} received`}${chk.marginAdd > 0 ? `, margin ${money(chk.marginAdd, dk)}` : ''}${chk.fees > 0 ? `, charges ${money(chk.fees, dk, { dp: 2 })}` : ''}</small>`}</dd></div>
    ${out == null ? '' : `<div class="wide"><dt title="${dk === 'IN' ? 'Brokerage, STT, exchange and SEBI charges, stamp duty and GST, at typical retail rates' : 'Exchange trading fees at standard retail rates'}">Charges (est.)</dt><dd>${money(chk.fees, dk, { dp: 2 })} <small>to enter, about ${money(out, dk, { dp: 2 })} to exit at the same price</small></dd></div>`}
    <div class="wide"><dt title="Estimated chance of ending with any profit at expiry, if ${esc(u)} moves as much as its at-the-money implied volatility suggests. It says nothing about how large the profit or loss is.">Probability of profit (est.)</dt>
      <dd>${pop == null ? '—' : `${pop > 0.99 ? 'Over 99' : pop < 0.01 ? 'Under 1' : Math.round(pop * 100)}% <small>of any profit at ${new Set(legs.map(l => l.expTs)).size > 1 ? 'the nearest ' : ''}expiry</small>`}</dd></div>
    <div><dt>Net premium</dt><dd>${cost == null ? '—' : `${money(Math.abs(cost), dk)} <small>${cost > 0 ? 'debit' : cost < 0 ? 'credit' : ''}</small>`}</dd></div>
    <div><dt title="Estimated SPAN-like margin added by this order">Margin (est.)</dt><dd>${chk.missing ? '—' : money(chk.marginAdd, dk)}</dd></div>
    <div><dt>Max profit</dt><dd class="pos">${maxP}</dd></div>
    <div><dt>Max loss</dt><dd class="neg">${maxL}${lossNote}</dd></div>
    <div class="wide"><dt>Breakeven${a && a.breakevens.length > 1 ? 's' : ''} at expiry</dt><dd>${!a ? '—' : a.breakevens.length ? a.breakevens.map(b => `${px(b, dk)} <small>(${pct((b / S.spot[u] - 1) * 100, 1)})</small>`).join(' · ') : 'None in range'}</dd></div>
    ${a && a.move ? `<div class="wide"><dt title="Where ${esc(u)} is likely to be at expiry, about two times in three, going by its implied volatility">Expected range at expiry (68%)</dt><dd>${px(a.move[0], dk)} to ${px(a.move[1], dk)}</dd></div>` : ''}
    ${ruleRow(a, legs, dk)}
    <div><dt title="Change in value per 1-point move in ${esc(u)}">Net Δ (units)</dt><dd>${g.ok ? num(g.d, dk, 2) : '—'}</dd></div>
    <div><dt title="Value change per calendar day (time decay)">Θ per day</dt><dd class="${tone(g.t)}">${g.ok ? money(g.t, dk, { sign: true, dp: 2 }) : '—'}</dd></div>
    <div class="wide"><dt title="Value change per 1 point of implied volatility">ν per vol point</dt><dd>${g.ok ? money(g.v, dk, { sign: true, dp: 2 }) : '—'}</dd></div>`;
}

/** How the order compares with the user's own limit per trade, and how many lots would fit. */
function ruleRow(a, legs, dk) {
  const max = (S.pf[dk].limits || {}).trade;
  if (!max || !a) return '';
  const loss = a.unlimitedLoss ? Infinity : Math.max(0, -a.maxLoss), n = Math.floor(max / loss * Math.min(...legs.map(l => l.lots)));
  const say = loss <= max ? `Within your limit of ${money(max, dk)}` : loss === Infinity ? `Unlimited risk is over your limit of ${money(max, dk)}` : `Over your limit of ${money(max, dk)}${legs.length === 1 && n > 0 ? `; ${n} lot${n > 1 ? 's' : ''} would fit` : ''}`;
  return `<div class="wide"><dt>Your risk rule</dt><dd class="${loss <= max ? 'pos' : 'neg'}">${say}</dd></div>`;
}

/** The payoff at expiry in one or two sentences. */
export function plainWords(a, dk) {
  const best = a.unlimitedProfit ? 'Profit has no upper limit.' : a.maxProfit > 0 ? `Best case at expiry: you make ${money(a.maxProfit, dk)}.` : 'This cannot make a profit at expiry.';
  const worst = a.unlimitedLoss ? 'Loss has no upper limit.' : a.maxLoss < 0 ? `Worst case: you lose ${money(-a.maxLoss, dk)}.` : 'It cannot lose money at expiry at these prices.';
  const be = a.breakevens.map(b => px(b, dk));
  return `${best} ${worst}${be.length ? ` You break even near ${be.length > 1 ? be.slice(0, -1).join(', ') + ' and ' + be[be.length - 1] : be[0]}.` : ''}`;
}

// ------------------------------------------------------------------ what-if sliders
const HOUR = 3600e3;
let what = { date: 0, px: 0, iv: 0 }, whatFor = '';   // date: steps from now ; px: % move ; iv: volatility points
function resetWhatIf() { what = { date: 0, px: 0, iv: 0 }; }
/** Slider steps to the nearest expiry: hourly in the last two days, then 6-hourly, then daily. */
export function dateSteps(ms) {
  const step = ms <= 48 * HOUR ? HOUR : ms <= 14 * 24 * HOUR ? 6 * HOUR : 24 * HOUR;
  return { step, n: Math.max(1, Math.ceil(ms / step)) };
}

/** Bring the sliders in line with the strategy and return the chosen scenario (null when all are at zero). */
function whatIf(a, dk) {
  const S0 = S.spot[S.und], { step, n } = dateSteps(a.horizon - a.now);
  const reach = [5, 10, 20, 35, 60].find(m => m >= (a.hi / S0 - 1) * 100 - 1e-6) || 60, pxMax = Math.max(reach, Math.ceil(Math.abs(what.px)));
  what.date = clamp(what.date, 0, n);
  const set = (id, min, max, st, v, out) => {
    const el = $('#' + id);
    Object.assign(el, { min, max, step: st });
    if (+el.value !== v) el.value = v;
    el.setAttribute('aria-valuetext', out);
    $(`#${id}Out`).textContent = out;
  };
  const ts = Math.min(a.horizon, a.now + what.date * step), price = S0 * (1 + what.px / 100), atEnd = what.date === n;
  const when = what.date === 0 ? 'Now' : atEnd ? 'At expiry' : expiryLong(ts, dk).replace(/^\w+, /, '').replace(/ \d{4}/, '');
  const sign = v => (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v);
  set('wiDate', 0, n, 1, what.date, when);
  set('wiPx', -pxMax, pxMax, reach > 10 ? 0.5 : 0.1, what.px, `${px(price, dk)} (${sign(what.px)}%)`);
  set('wiIv', -20, 40, 1, what.iv, what.iv ? `${sign(what.iv)} pts` : 'As now');
  const on = !!(what.date || what.px || what.iv);
  $('#wiReset').hidden = !on;
  return on ? { ts, price, when, atEnd, fn: x => a.pnlAt(x, ts, what.iv) } : null;
}

function renderPayoff(legs, chk, dk) {
  const a = lastAnalysis, el = $('#tkPayoff');
  if (!a || !el) return;
  const w = whatIf(a, dk), v = w ? w.fn(w.price) : a.today(S.spot[S.und]);
  $('#tkCurve').textContent = w ? `${w.when}${what.iv ? `, IV ${what.iv > 0 ? '+' : '−'}${Math.abs(what.iv)}` : ''} (model)` : 'Today (model)';
  const res = `<b class="${tone(v)}">${money(v, dk, { sign: true })}</b> ${w ? 'estimated P&amp;L in this scenario' : 'estimated P&amp;L if you closed now at model prices'}`;
  if ($('#wiRes').innerHTML !== res) $('#wiRes').innerHTML = res;
  const exp = legs.map(l => l.expTs);
  const mixed = new Set(exp).size > 1;
  $('#tkHorizon').textContent = mixed ? `At ${shortDate(new Date(a.horizon).toISOString().slice(0, 10))} (nearest expiry)` : '';
  payoffChart(el, a, {
    spot: S.spot[S.und],
    fmtX: x => px(x, dk),
    fmtY: (v, full) => (full ? money(v, dk, { sign: true }) : money(v, dk, { dp: 0 }).replace('.00', '')),
    readout: $('#tkReadout'),
    target: w && { fn: w.fn, price: w.price, label: w.when === 'Now' ? 'what if' : w.when.toLowerCase() === 'at expiry' ? 'what if' : w.when },
    ariaLabel: `Payoff at expiry for ${legs.length} legs. Max profit ${a.unlimitedProfit ? 'unlimited' : money(a.maxProfit, dk)}, max loss ${a.unlimitedLoss ? 'unlimited' : money(a.maxLoss, dk)}.`,
  });
}

function renderTicketBar(chk) {
  const bar = $('#ticketBar');
  if (!bar) return;
  const legs = S.basket, dk = curDesk();
  if (!legs.length || mode !== 'options') { bar.hidden = true; return; }
  bar.hidden = false;
  const cost = chk && !chk.missing ? chk.cost : null;
  bar.innerHTML = `<span class="grow"><b>${legs.length} leg${legs.length > 1 ? 's' : ''}</b> · ${cost == null ? 'pricing…' : `${money(Math.abs(cost), dk)} ${cost > 0 ? 'debit' : 'credit'}`}</span>
    <button type="button" class="btn btn-primary" id="tbGo">Review order${icon('arrow-right', 'ic-sm')}</button>`;
  $('#tbGo').addEventListener('click', () => { $('#ticket').scrollIntoView({ behavior: motion(), block: 'start' }); $('#tkPlace').focus({ preventScroll: true }); });
}

// ------------------------------------------------------------------ perpetual ticket
function perpInputs() {
  return {
    n: Math.max(1, Math.round(+$('#pfQty').value) || 1),
    lev: +$('#pfLev').value,
    type: $('#pfType').value,
    limit: parseFloat($('#pfLmt').value),
  };
}
function updatePerp() {
  const u = S.und, dk = curDesk(), s = S.pf[dk];
  if (!$('#pfQty')) return;
  const { n, lev, type, limit } = perpInputs();
  const lot = lotOf(u), info = priceInfo(u, 0, 'F'), mark = info ? info.v : null;
  const unit = u === 'XAUUSD' ? 'oz' : u;
  $('#pfQtyHint').textContent = `1 contract = ${qty(lot, dk)} ${unit} · ${qty(n * lot, dk)} ${unit} total`;
  $('#pfLmtWrap').hidden = type !== 'LMT';
  $('#pfVenue').textContent = `${S.perpVenue[u] || 'Linear'} perp`;
  const entry = type === 'LMT' && limit > 0 ? limit : mark;
  const notional = entry ? n * lot * entry : null, im = notional ? notional / lev : null;
  const move = 100 / lev, adverse = entry ? entry * (1 - perpSide * move / 100) : null;
  const avail = s.cash - margin(s.pos), fee = entry ? orderFee(dk, u, 'F', perpSide * n * lot, entry, null, type === 'LMT') : null;
  $('#pfMetrics').innerHTML = `
    <div><dt>Mark price</dt><dd>${mark ? px(mark, dk) : '—'} <small>${info && info.src === 'spot' ? 'spot (perp unavailable)' : esc(S.perpVenue[u] || '')}</small></dd></div>
    <div><dt>Notional</dt><dd>${money(notional, dk)}</dd></div>
    <div><dt title="Notional divided by leverage">Initial margin (est.)</dt><dd>${money(im, dk)}</dd></div>
    <div><dt title="Exchange fee for this order; closing costs about the same">Charges (est.)</dt><dd>${money(fee, dk)}</dd></div>
    <div class="wide"><dt title="Price move against the position that would use up the initial margin">Margin used up at (est.)</dt>
      <dd>${adverse ? `${px(adverse, dk)} <small>a ${move.toFixed(1)}% move ${perpSide > 0 ? 'down' : 'up'}; Paper Desk does not auto-liquidate</small>` : '—'}</dd></div>`;
  $('#tkAvail').textContent = money(avail, dk);
  $('#tkAfter').textContent = im != null ? money(avail - im - fee, dk) : '—';
  const place = $('#tkPlace'), msg = $('#tkMsg');
  let block = null;
  if (!mark) block = 'Waiting for the perpetual price…';
  else if (type === 'LMT' && !(limit > 0)) block = 'Enter a limit price.';
  else if (type === 'MKT' && im + fee > avail) block = `Not enough virtual funds for ${money(im + fee, dk)} of margin and charges.`;
  msg.textContent = block && !block.startsWith('Waiting') ? block : '';
  place.disabled = !!block;
  place.className = 'btn btn-lg ' + (perpSide > 0 ? 'btn-buy' : 'btn-sell');
  place.textContent = `${type === 'LMT' ? 'Place limit ' : 'Open '}${perpSide > 0 ? 'long' : 'short'} · ${qty(n * lot, dk)} ${unit}`;
  renderTicketBar(null);
}

// ------------------------------------------------------------------ events
export function initTicket() {
  const root = $('#ticket');
  root.addEventListener('click', async e => {
    const t = e.target.closest('button');
    if (!t || !root.contains(t)) return;
    const d = t.dataset;
    if (t.id === 'tkPresetToggle') {
      showPresets = !showPresets; setPref('presets', showPresets ? '1' : '0');
      $('#tkPresets').hidden = !showPresets; t.setAttribute('aria-expanded', String(showPresets)); t.textContent = showPresets ? 'Hide' : 'Show';
    } else if (t.id === 'tkFind') import('./finder.js').then(m => m.open());
    else if (d.pside) {
      presetSide = d.pside; setPref('presetSide', presetSide);
      root.querySelectorAll('[data-pside]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.pside === presetSide)));
      $('#tkPresetRows').innerHTML = presetRows();
    } else if (d.preset) loadPreset(d.preset);
    else if (t.id === 'tkClear') clearBasket();
    else if (t.id === 'wiReset') { resetWhatIf(); updateTicket(); $('#wiDate').focus(); }
    else if (d.flip) { const l = S.basket.find(x => x.id === +d.flip); if (l) { l.s *= -1; l.limit = null; basketChanged(); } }
    else if (d.del) { S.basket = S.basket.filter(x => x.id !== +d.del); basketChanged(); }
    else if (d.lotsInc || d.lotsDec) {
      const l = S.basket.find(x => x.id === +(d.lotsInc || d.lotsDec));
      if (l) { l.lots = Math.max(1, Math.min(1000, l.lots + (d.lotsInc ? 1 : -1))); basketChanged(); }
    } else if (d.ot) {
      orderType = d.ot;
      root.querySelectorAll('[data-ot]').forEach(b => b.setAttribute('aria-checked', String(b.dataset.ot === orderType)));
      S.basket.forEach(l => { l.limit = null; });
      renderLegs();
    } else if (d.side) {
      perpSide = +d.side;
      root.querySelectorAll('#pfSide [data-side]').forEach(b => { const on = +b.dataset.side === perpSide; b.setAttribute('aria-checked', String(on)); b.setAttribute('aria-pressed', String(on)); });
      updatePerp();
    } else if (t.id === 'tkReplay') import('./replay.js').then(m => m.open());
    else if (t.id === 'tkPlace') submit(t);
  });
  root.addEventListener('change', e => {
    const el = e.target, d = el.dataset;
    if (el.id === 'tkExpiry') moveToExpiry(el.value);
    else if (d.strike) { const l = S.basket.find(x => x.id === +d.strike); if (l) { l.K = +el.value; l.limit = null; basketChanged(); } }
    else if (d.lots) { const l = S.basket.find(x => x.id === +d.lots); if (l) { l.lots = Math.max(1, Math.min(1000, Math.round(+el.value) || 1)); basketChanged(); } }
    else if (d.limit) { const l = S.basket.find(x => x.id === +d.limit); if (l) { l.limit = parseFloat(el.value) || null; updateTicket(); } }
    else if (el.id === 'pfLev') { setPref('lev', el.value); updatePerp(); }
    else if (el.id === 'pfType') { if (el.value === 'LMT') { const m = priceInfo(S.und, 0, 'F'); if (m) $('#pfLmt').value = m.v.toFixed(2); } updatePerp(); }
  });
  const WI = { wiDate: 'date', wiPx: 'px', wiIv: 'iv' };
  root.addEventListener('input', e => {
    if (!WI[e.target.id]) return;
    what[WI[e.target.id]] = +e.target.value;
    if (lastAnalysis) renderPayoff(S.basket, null, curDesk());
  });
  root.addEventListener('input', e => { if (e.target.id === 'pfQty' || e.target.id === 'pfLmt') updatePerp(); });
}

let submitting = false;
async function submit(btn) {
  if (submitting) return;
  submitting = true;
  btn.disabled = true;
  try {
    if (mode === 'perp') {
      const { n, lev, type, limit } = perpInputs();
      const r = await placePerp({ u: S.und, side: perpSide, contracts: n, lev, type, limit, sl: parseFloat($('#pfSl').value) || null, tp: parseFloat($('#pfTp').value) || null });
      if (r.ok) { $('#pfSl').value = ''; $('#pfTp').value = ''; }
      (r.ok ? announce : toast)(r.message, { kind: r.ok ? 'success' : 'warn' });
      return;
    }
    const legs = S.basket.slice(), type = orderType, pop = lastAnalysis ? popOf(legs, lastAnalysis, curDesk()) : null;
    if (legs.length > 1 && !(await reviewOrder(legs))) return;
    const [sl, tp] = legs.length === 1 ? [$('#tkSl'), $('#tkTp')].map(x => parseFloat(x && x.value) || null) : [null, null];
    const r = await placeOptions(legs.length === 1 ? [{ ...legs[0], sl, tp }] : legs, { type, pop });
    if (r.ok) { S.basket = []; for (const id of ['#tkSl', '#tkTp']) if ($(id)) $(id).value = ''; basketChanged(); }
    (r.ok ? announce : toast)(r.message, { kind: r.ok ? 'success' : 'warn' });
  } finally {
    submitting = false;
    setTimeout(() => updateTicket(), 300);
  }
}

function reviewOrder(legs) {
  const dk = curDesk(), chk = orderCheck(legs), lmt = orderType === 'LMT';
  const rows = legs.map((l, i) => `<tr><td class="l"><span class="tag-side ${l.s > 0 ? 'buy' : 'sell'}">${l.s > 0 ? 'BUY' : 'SELL'}</span></td>
    <td class="l">${esc(contract(l))} <span class="pill">${esc(shortDate(l.exp))}</span></td><td>${l.lots} × ${qty(lotOf(l.u, l.exp), dk)}</td>
    <td>${lmt ? px(l.limit, dk) : chk.fills[i] ? px(chk.fills[i].px, dk) : '—'}</td><td class="l faint basis">${lmt ? 'limit' : chk.fills[i] ? esc(chk.fills[i].basis) : ''}</td></tr>`).join('');
  const body = `<p>${lmt ? 'Each leg will rest as a separate limit order' : 'All legs fill now at the estimated prices below'} on the <b>${DESKS[dk].name}</b>. This is a paper order: no real order is sent.</p>
    <table class="tbl review"><thead><tr><th class="l">Side</th><th class="l">Contract</th><th>Lots × size</th><th>${lmt ? 'Limit' : 'Est. price'}</th><th class="l basis">Basis</th></tr></thead><tbody>${rows}</tbody></table>
    ${lmt ? '' : `<dl class="kv mt">
      <dt>Net premium</dt><dd>${money(Math.abs(chk.cost), dk)} ${chk.cost > 0 ? 'debit' : 'credit'}</dd>
      ${chk.fees > 0 ? `<dt>Charges (est.)</dt><dd>${money(chk.fees, dk, { dp: 2 })}</dd>` : ''}
      <dt>Margin (est.)</dt><dd>${money(chk.marginAdd, dk)}</dd>
      <dt>Available after</dt><dd>${money(chk.after, dk)}</dd></dl>`}`;
  return dialog({ title: `Review ${legs.length}-leg order`, body, confirm: lmt ? `Place ${legs.length} limit orders` : `Place ${legs.length}-leg order`, wide: true });
}

export const ticketMode = () => mode;
