'use strict';
/* Paper Desk front end.
 * Market data: GET /api/chain (one shape for every instrument), polled.
 * Account state: two desks (IN = INR for NSE/BSE, GL = USD for crypto & gold), loaded from and
 * saved to /api/portfolio. The server settles expired options; this page asks it to as soon as
 * an expiry passes and rolls the chain view to the next expiry. */

const $ = s => document.querySelector(s);
const DESK_CFG = {
  IN: { cur: '₹', code: 'INR', loc: 'en-IN', label: 'INR wallet' },
  GL: { cur: '$', code: 'USD', loc: 'en-US', label: 'USD wallet' },
};
const YEAR_MS = 365 * 86400000;
const ACTIVE_POLL_MS = 4000, POS_POLL_MS = 9000;

let USER = null, INSTRUMENTS = [], INST = {};
let und = localStorage.getItem('paperdesk.und') || 'NIFTY';
let desk = 'IN', CUR = '₹', CODE = 'INR', LOC = 'en-IN';
let PF = { IN: null, GL: null };            // portfolio state per desk
const CHAINS = {};                          // `${sym}|${expiry}` -> chain response
const EXPIRIES = {};                        // sym -> latest expiry list from server
const SPOT = {}, PERP = {}, PREV = {};
const ACTIVE = {};                          // sym -> active expiry code
let chainErr = null, basket = [], LEV = 5;
let SHOW_GREEKS = localStorage.getItem('paperdesk.greeks') === '1';
let SHOW_CHART = localStorage.getItem('paperdesk.chart') === '1';
let SOUND_ON = localStorage.getItem('paperdesk.sound') !== 'false';
let ORDER_TYPE = 'MKT', N_SIDE = 10;

const st = () => PF[desk];

// ------------------------------------------------------------------ API
async function api(method, url, body) {
  const opt = { method, headers: {}, credentials: 'same-origin' };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(url, opt); } catch (e) { throw new Error('Network error - is the Paper Desk server running?'); }
  if (r.status === 401 && url.startsWith('/api/portfolio')) { location.href = '/login'; throw new Error('Signed out'); }
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON */ }
  if (!r.ok) throw new Error((data && (data.error || data.detail)) || `HTTP ${r.status}`);
  return data;
}

// ------------------------------------------------------------------ formatting
const f = (n, d = CODE === 'USD' ? 2 : 0) => {
  const num = Number(n) || 0;
  if (CODE === 'USD' && Math.abs(num) > 0 && Math.abs(num) < 1 && d >= 2) {
    return num.toLocaleString(LOC, { minimumFractionDigits: 4, maximumFractionDigits: 4 });
  }
  return num.toLocaleString(LOC, { minimumFractionDigits: d, maximumFractionDigits: d });
};
const qf = q => (+q).toLocaleString(LOC, { maximumFractionDigits: 4 });
const sgn = n => (n < 0 ? '−' : '+') + f(Math.abs(n), CODE === 'USD' ? 2 : 0);
const cls = n => n > 0 ? 'up' : (n < 0 ? 'dn' : '');
const fk = K => String(+K);
const lab = (K, c) => c === 'F' ? 'PERP' : fk(K) + (c === 'C' ? ' CE' : ' PE');
const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const fmtT = t => t ? new Date(t).toLocaleString(LOC, { dateStyle: 'medium', timeStyle: 'short' }) : '';
function setDeskFmt(dk) { ({ cur: CUR, code: CODE, loc: LOC } = DESK_CFG[dk]); }
function fmtLeft(ms) {
  if (ms <= 0) return 'expired';
  const d = Math.floor(ms / 86400000), h = Math.floor(ms % 86400000 / 3600000),
    m = Math.floor(ms % 3600000 / 60000), s = Math.floor(ms % 60000 / 1000);
  return d ? `${d}d ${h}h ${m}m` : (h ? `${h}h ${m}m ${s}s` : `${m}m ${s}s`);
}

// ------------------------------------------------------------------ toasts & sound
function msg(t, kind = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = t;
  $('#msgs').appendChild(el);
  setTimeout(() => el.remove(), kind === 'warn' ? 7000 : 3800);
  while ($('#msgs').children.length > 4) $('#msgs').firstChild.remove();
}
let audioCtx = null;
function playTone(freqs, type = 'sine', duration = 0.14) {
  if (!SOUND_ON) return;
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    freqs.forEach((freq, i) => {
      const o = audioCtx.createOscillator(), g = audioCtx.createGain(), t = audioCtx.currentTime + i * 0.09;
      o.type = type; o.frequency.setValueAtTime(freq, t);
      g.gain.setValueAtTime(0.15, t); g.gain.exponentialRampToValueAtTime(0.001, t + duration);
      o.connect(g); g.connect(audioCtx.destination); o.start(t); o.stop(t + duration);
    });
  } catch (e) { /* audio unavailable */ }
}
function snd(type) {
  ({ order: () => playTone([600, 900]), target: () => playTone([523, 659, 784, 1046], 'triangle', 0.18),
     sl: () => playTone([440, 320, 220], 'sawtooth', 0.22), cancel: () => playTone([350, 280], 'sine', 0.1) }[type] || (() => {}))();
}

// ------------------------------------------------------------------ Black-Scholes (client copy for payoff curves & off-chain strikes)
function N(x) {
  const t = 1 / (1 + 0.2316419 * Math.abs(x)), d = 0.3989422804014337 * Math.exp(-x * x / 2);
  const p = d * t * (0.31938153 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
  return x > 0 ? 1 - p : p;
}
function bsPrice(S, K, c, T, vol) {
  T = Math.max(T, 1 / (365 * 288));
  const v = Math.max(1e-4, vol) * Math.sqrt(T);
  const d1 = (Math.log(S / K) + 0.5 * v * v) / v, d2 = d1 - v;
  return Math.max(0, c === 'C' ? S * N(d1) - K * N(d2) : K * N(-d2) - S * N(-d1));
}
const intr = (x, K, c) => c === 'C' ? Math.max(0, x - K) : Math.max(0, K - x);

// ------------------------------------------------------------------ market data access
const chainKey = (u, exp) => `${u}|${exp}`;
function expiryInfo(u, code) {
  return (EXPIRIES[u] || []).find(e => e.code === code) || null;
}
function rowFor(u, exp, K) {
  const ch = CHAINS[chainKey(u, exp)];
  if (!ch) return null;
  if (!ch._byK) ch._byK = Object.fromEntries(ch.rows.map(r => [fk(r.k), r]));
  return ch._byK[fk(K)] || null;
}
function atmIv(u, exp) {
  const ch = CHAINS[chainKey(u, exp)] || Object.values(CHAINS).find(c => c.sym === u);
  return ch ? ch.atm_iv / 100 : 0.2;
}
function quote(u, K, c, exp) {
  const r = rowFor(u, exp, K);
  return r ? r[c] : null;
}
const markOf = p => price(p.u, p.K, p.c, p.exp, p.expTs) ?? p.e;   // entry price until data arrives
// Mark price for a contract (null when no data yet). expTs lets us value contracts that are off the loaded chain.
function price(u, K, c, exp, expTs) {
  if (c === 'F') return PERP[u] ?? SPOT[u] ?? null;
  const S = SPOT[u];
  const ts = expTs || (expiryInfo(u, exp) || {}).ts;
  if (ts && Date.now() >= ts && S) return intr(S, K, c);
  const q = quote(u, K, c, exp);
  if (q && q.mark != null) return q.mark;
  if (!S || !ts) return null;            // not loaded yet
  const iv = (q && q.iv ? q.iv / 100 : atmIv(u, exp));
  return bsPrice(S, K, c, (ts - Date.now()) / YEAR_MS, iv);
}

let pollSeq = 0;
async function fetchChain(u, exp, nSide = 20) {
  const qs = new URLSearchParams({ sym: u, strikes: String(nSide) });
  if (exp) qs.set('expiry', exp);
  const d = await api('GET', '/api/chain?' + qs);
  SPOT[u] = d.spot; PREV[u] = d.prev_close;
  if (d.perp != null) PERP[u] = d.perp;
  EXPIRIES[u] = d.expiries;
  CHAINS[chainKey(u, d.expiry)] = d;
  return d;
}

async function pollActive() {
  const u = und, seq = ++pollSeq, requested = ACTIVE[u];
  try {
    const d = await fetchChain(u, requested, 20);
    if (seq !== pollSeq || u !== und) return;
    chainErr = null;
    if (d.rolled_from && requested === d.rolled_from) {
      msg(`${u} ${d.rolled_from} expiry has closed - switched to ${d.expiry_label}`, 'warn');
    }
    ACTIVE[u] = d.expiry;
    renderHeaderSource(d);
    renderExpiryTabs();
    updChain();
  } catch (e) {
    if (u !== und) return;
    chainErr = e.message;
    renderHeaderSource(null);
    if (!CHAINS[chainKey(u, ACTIVE[u])]) renderChain();
  }
}

async function pollPositions() {
  const want = new Map(), perps = new Set();
  for (const dk of ['IN', 'GL']) {
    const s = PF[dk];
    if (!s) continue;
    for (const p of [...s.pos, ...s.pendingOrders]) {
      if (p.c === 'F') { perps.add(p.u); continue; }
      if (p.expTs && Date.now() >= p.expTs) continue;              // settles server-side
      if (p.u === und && p.exp === ACTIVE[und]) continue;          // polled already
      want.set(chainKey(p.u, p.exp), [p.u, p.exp]);
    }
  }
  perps.delete(und);
  await Promise.all([
    ...[...want.values()].map(([u, exp]) => fetchChain(u, exp, 40).catch(() => null)),
    ...[...perps].map(u => api('GET', '/api/quote?sym=' + encodeURIComponent(u)).then(q => {
      SPOT[u] = q.spot; if (q.perp != null) PERP[u] = q.perp;
    }).catch(() => null)),
  ]);
}

// ------------------------------------------------------------------ instrument picker
function pickerItems(filter) {
  const q = (filter || '').trim().toUpperCase();
  const match = i => !q || i.sym.toUpperCase().includes(q) || i.name.toUpperCase().includes(q) ||
    (i.yahoo || '').toUpperCase().includes(q);
  const groups = ['Indices', 'Global', 'Nifty 50'];
  return groups.map(g => [g, INSTRUMENTS.filter(i => i.group === g && match(i))]).filter(([, l]) => l.length);
}
let pickerHi = 0;
function renderPicker() {
  const groups = pickerItems($('#pickerSearch').value);
  const flat = groups.flatMap(([, l]) => l);
  pickerHi = Math.max(0, Math.min(pickerHi, flat.length - 1));
  let i = 0;
  $('#pickerList').innerHTML = flat.length ? groups.map(([g, l]) =>
    `<div class="picker-grp">${g}${g === 'Nifty 50' ? ` (${l.length})` : ''}</div>` + l.map(x => {
      const idx = i++;
      return `<div class="picker-item ${idx === pickerHi ? 'hi' : ''} ${x.sym === und ? 'cur' : ''}" role="option" data-pick="${esc(x.sym)}" data-idx="${idx}">
        <b>${esc(x.sym)}</b><span>${esc(x.name)} · ${x.currency}</span></div>`;
    }).join('')).join('') : '<div class="picker-empty">No matching instrument</div>';
  const hi = $('#pickerList .picker-item.hi');
  if (hi) hi.scrollIntoView({ block: 'nearest' });
  return flat;
}
function openPicker(open) {
  $('#pickerPanel').hidden = !open;
  $('#pickerBtn').setAttribute('aria-expanded', String(open));
  if (open) { $('#pickerSearch').value = ''; pickerHi = 0; renderPicker(); $('#pickerSearch').focus(); }
}
$('#pickerSearch').addEventListener('input', () => { pickerHi = 0; renderPicker(); });
$('#pickerSearch').addEventListener('keydown', e => {
  const flat = pickerItems($('#pickerSearch').value).flatMap(([, l]) => l);
  if (e.key === 'ArrowDown') { pickerHi = Math.min(flat.length - 1, pickerHi + 1); renderPicker(); e.preventDefault(); }
  else if (e.key === 'ArrowUp') { pickerHi = Math.max(0, pickerHi - 1); renderPicker(); e.preventDefault(); }
  else if (e.key === 'Enter' && flat[pickerHi]) { selectInstrument(flat[pickerHi].sym); openPicker(false); }
  else if (e.key === 'Escape') { openPicker(false); $('#pickerBtn').focus(); }
});

function selectInstrument(sym) {
  if (!INST[sym]) return;
  und = sym;
  localStorage.setItem('paperdesk.und', sym);
  desk = INST[sym].desk;
  setDeskFmt(desk);
  basket = [];
  chainErr = null;
  $('#pickerSym').textContent = sym;
  $('#pickerName').textContent = INST[sym].name;
  renderAll();
  updateChart();
  pollActive();
}

// ------------------------------------------------------------------ header
function renderHeaderSource(d) {
  const b = $('#srcBadge');
  if (!d) {
    b.className = 'badge err'; b.textContent = 'Data error'; b.title = chainErr || '';
    return;
  }
  if (d.stale) { b.className = 'badge stale'; b.textContent = 'Stale'; }
  else if (d.live) { b.className = 'badge live'; b.textContent = 'Live'; }
  else { b.className = 'badge model'; b.textContent = 'Model'; }
  b.title = d.source + (d.spot_source ? ` · spot: ${d.spot_source}` : '');
}
function renderTop() {
  const s = st();
  if (!s) return;
  const eq = s.cash + s.pos.reduce((a, p) => a + (p.c === 'F' ? p.q * (markOf(p) - p.e) : p.q * markOf(p)), 0);
  const pl = eq - s.start;
  $('#spot').textContent = SPOT[und] != null ? f(SPOT[und], 2) : '–';
  const chg = PREV[und] ? (SPOT[und] - PREV[und]) / PREV[und] * 100 : null;
  $('#chg').textContent = chg == null ? '–' : (chg >= 0 ? '+' : '−') + Math.abs(chg).toFixed(2) + '%';
  $('#chg').className = chg == null ? '' : cls(chg);
  $('#deskLabel').textContent = DESK_CFG[desk].label + ' · free';
  $('#funds').textContent = CUR + f(s.cash - margin(s.pos));
  const r = $('#real'); r.textContent = CUR + sgn(s.real); r.className = cls(s.real);
  const t = $('#tpl'); t.textContent = CUR + sgn(pl); t.className = cls(pl);
}

// ------------------------------------------------------------------ expiries & chain
function activeExp() { return expiryInfo(und, ACTIVE[und]); }
function renderExpiryTabs() {
  const list = EXPIRIES[und] || [];
  const now = Date.now();
  $('#expiryTabs').innerHTML = list.filter(e => e.ts > now).map(e => `
    <button type="button" class="exp-pill ${e.code === ACTIVE[und] ? 'active' : ''}" data-exp="${e.code}" role="tab"
      aria-selected="${e.code === ACTIVE[und]}" title="Expires ${new Date(e.ts).toLocaleString()} (${e.tz})">
      ${e.label}<i>${e.kind[0].toUpperCase()}</i></button>`).join('') || '<span class="greek-val">Loading expiries…</span>';
  updCountdown();
}
function updCountdown() {
  const e = activeExp();
  const el = $('#timeToExpiry');
  if (!e) { el.textContent = '⏱ –'; return; }
  const left = e.ts - Date.now();
  el.textContent = `⏱ ${fmtLeft(left)} · ${e.tz}`;
  el.classList.toggle('soon', left < 3600000);
}

function visibleStrikes() {
  const ch = CHAINS[chainKey(und, ACTIVE[und])];
  if (!ch) return { rows: [], atm: null, ch: null };
  const i = Math.max(0, ch.rows.findIndex(r => r.k === ch.atm_strike));
  return { rows: ch.rows.slice(Math.max(0, i - N_SIDE), i + N_SIDE + 1), atm: ch.atm_strike, ch };
}

let renderedKey = '';
function renderChain() {
  const { rows, atm, ch } = visibleStrikes();
  $('#chainTitle').textContent = INST[und] ? `${und} · lot ${qf(ch ? ch.lot : INST[und].lot)}` : und;
  if (!ch) {
    renderedKey = '';
    $('#chain').innerHTML = chainErr
      ? `<tr><td class="chain-err">Could not load ${esc(und)}: ${esc(chainErr)}<br><button class="btn sm" id="retryChain" style="margin-top:8px">Retry</button></td></tr>`
      : '<tr><td class="skeleton">Loading option chain…</td></tr>';
    $('#srcNote').textContent = '';
    return;
  }
  renderedKey = und + ch.expiry + rows.map(r => r.k).join() + (SHOW_GREEKS ? 'G' : '');
  const bs = (K, c) => `<span class="bs"><button class="b" data-k="${K}" data-c="${c}" data-s="1" aria-label="Buy ${lab(K, c)}">B</button><button class="s" data-k="${K}" data-c="${c}" data-s="-1" aria-label="Sell ${lab(K, c)}">S</button></span>`;
  const head = SHOW_GREEKS
    ? '<tr><th></th><th>Delta</th><th>Gamma</th><th>Theta</th><th>Vega</th><th>IV</th><th>Call</th><th style="text-align:center">Strike</th><th>Put</th><th>IV</th><th>Vega</th><th>Theta</th><th>Gamma</th><th>Delta</th><th></th></tr>'
    : '<tr><th></th><th>OI</th><th>Bid / Ask</th><th>Call</th><th style="text-align:center">Strike</th><th>Put</th><th style="text-align:left">Bid / Ask</th><th style="text-align:left">OI</th><th></th></tr>';
  const S = ch.spot;
  $('#chain').innerHTML = head + rows.map(r => {
    const ci = r.k < S ? 'itm' : '', pi = r.k > S ? 'itm' : '';
    const cells = SHOW_GREEKS
      ? ['cdel', 'cgam', 'cthe', 'cveg', 'civ'].map(x => `<td id="${x}${r.k}" class="greek-val ${ci}"></td>`).join('') +
        `<td id="cc${r.k}" class="${ci}" style="font-weight:600"></td><td class="k">${fk(r.k)}</td><td id="cp${r.k}" class="${pi}" style="font-weight:600"></td>` +
        ['piv', 'pveg', 'pthe', 'pgam', 'pdel'].map(x => `<td id="${x}${r.k}" class="greek-val ${pi}"></td>`).join('')
      : `<td id="coi${r.k}" class="greek-val ${ci}"></td><td id="cba${r.k}" class="greek-val ${ci}"></td><td id="cc${r.k}" class="${ci}" style="font-weight:600"></td>
         <td class="k">${fk(r.k)}</td><td id="cp${r.k}" class="${pi}" style="font-weight:600"></td><td id="pba${r.k}" class="greek-val ${pi}" style="text-align:left"></td><td id="poi${r.k}" class="greek-val ${pi}" style="text-align:left"></td>`;
    return `<tr class="${r.k === atm ? 'atm' : ''}"><td class="${ci}">${bs(r.k, 'C')}</td>${cells}<td class="${pi}">${bs(r.k, 'P')}</td></tr>`;
  }).join('');
  updChain();
}

const oi = v => v == null ? '–' : (v >= 1e5 ? (v / 1e5).toFixed(1) + 'L' : (+v).toLocaleString(LOC, { maximumFractionDigits: 0 }));
function updChain() {
  const { rows, ch } = visibleStrikes();
  if (!ch) { if (renderedKey) renderChain(); return; }
  const key = und + ch.expiry + rows.map(r => r.k).join() + (SHOW_GREEKS ? 'G' : '');
  if (key !== renderedKey) return renderChain();
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.innerHTML = v; };
  for (const r of rows) {
    for (const [c, p] of [['C', 'c'], ['P', 'p']]) {
      const q = r[c];
      set((c === 'C' ? 'cc' : 'cp') + r.k, `${f(q.mark, 2)}${SHOW_GREEKS ? '' : `<span class="sub-iv">IV ${q.iv.toFixed(1)}%</span>`}`);
      if (SHOW_GREEKS) {
        set(p + 'del' + r.k, q.delta.toFixed(2));
        set(p + 'gam' + r.k, q.gamma < 0.001 ? q.gamma.toExponential(1) : q.gamma.toFixed(4));
        set(p + 'the' + r.k, q.theta.toFixed(2));
        set(p + 'veg' + r.k, q.vega.toFixed(2));
        set(p + 'iv' + r.k, q.iv.toFixed(1) + '%');
      } else {
        set(p + 'ba' + r.k, q.bid != null && q.ask != null ? `${f(q.bid, 2)} / ${f(q.ask, 2)}` : '–');
        set(p + 'oi' + r.k, oi(q.oi));
      }
    }
  }
  const notes = [`Source: ${esc(ch.source)}`, `Spot ${f(ch.spot, 2)} (${esc(ch.spot_source)})`, `ATM IV ${ch.atm_iv.toFixed(1)}%`,
    `Expiry ${new Date(ch.expiry_ts).toLocaleString(LOC, { dateStyle: 'medium', timeStyle: 'short' })}`];
  if (ch.model_cells && ch.live) notes.push(`${ch.model_cells} illiquid quotes filled by Black-Scholes`);
  $('#srcNote').innerHTML = notes.join(' · ') + (ch.notes || []).map(n => `<br><span class="warn">⚠ ${esc(n)}</span>`).join('') +
    (chainErr ? `<br><span class="warn">⚠ Last refresh failed: ${esc(chainErr)} - showing previous data</span>` : '');
}

// ------------------------------------------------------------------ strategy builder
const legQty = l => l.s * l.lots * lotOf(und);
function lotOf(u) {
  const ch = Object.values(CHAINS).find(c => c.sym === u);
  return ch ? ch.lot : (INST[u] ? INST[u].lot : 1);
}
function addLeg(K, c, s) {
  const e = activeExp();
  if (!e || e.ts <= Date.now()) { msg('This expiry is closed for new orders.'); return; }
  const ex = basket.find(l => l.K === K && l.c === c && l.exp === e.code);
  if (ex) ex.s = s;
  else basket.push({ id: nextId(), K, c, s, lots: 1, exp: e.code, expLabel: e.label, expTs: e.ts });
  renderLegs(); renderPayoff();
}
function nextId() { const s = st(); s.uid = (s.uid || 0) + 1; return s.uid; }
function renderLegs() {
  $('#legs').innerHTML = basket.length ? basket.map(l => `
    <div class="leg">
      <button class="tag ${l.s > 0 ? 'B' : 'S'}" data-flip="${l.id}" aria-label="Switch side">${l.s > 0 ? 'BUY' : 'SELL'}</button>
      <span>${und} ${lab(l.K, l.c)} <span class="pill">${esc(l.expLabel)}</span> · <span id="lp${l.id}"></span></span>
      <span>Lots</span>
      <input type="number" min="1" max="1000" value="${l.lots}" data-lots="${l.id}" aria-label="Lots">
      <button class="x" data-del="${l.id}" aria-label="Remove leg">×</button>
    </div>`).join('') : '<div class="empty">Pick a strategy above or tap B / S in the option chain.</div>';
}

function renderPayoff() {
  const S = SPOT[und], svg = $('#pay'), stEl = $('#stats'), btn = $('#place');
  btn.disabled = !basket.length;
  if (!basket.length || !S) { svg.innerHTML = ''; stEl.innerHTML = ''; $('#plain').hidden = true; return; }
  let net = 0, dl = 0, buyPremium = 0;
  const sim = [];
  const en = basket.map(l => {
    const p = price(und, l.K, l.c, l.exp, l.expTs) ?? 0, q = quote(und, l.K, l.c, l.exp), Q = legQty(l);
    const el = $('#lp' + l.id);
    if (el) el.textContent = CUR + f(p, 2);
    net -= Q * p;
    dl += Q * (q ? q.delta : 0);
    if (Q > 0) buyPremium += Q * p;
    sim.push({ u: und, K: l.K, c: l.c, q: Q, e: p });
    return p;
  });
  const stratMargin = margin(sim);
  const lo = S * 0.9, hi = S * 1.1, M = 100, xs = [], ys = [], y0s = [];
  for (let i = 0; i <= M; i++) {
    const x = lo + (hi - lo) * i / M;
    xs.push(x);
    let a = 0, b = 0;
    basket.forEach((l, j) => {
      const Q = legQty(l), q = quote(und, l.K, l.c, l.exp);
      const iv = q ? q.iv / 100 : atmIv(und, l.exp);
      a += Q * (intr(x, l.K, l.c) - en[j]);
      b += Q * (bsPrice(x, l.K, l.c, (l.expTs - Date.now()) / YEAR_MS, iv) - en[j]);
    });
    ys.push(a); y0s.push(b);
  }
  const all = ys.concat(y0s), mx = Math.max(...all, 1), mn = Math.min(...all, -1), pad = (mx - mn) * 0.1, top = mx + pad, bot = mn - pad;
  const X = x => 10 + 380 * (x - lo) / (hi - lo), Y = y => 8 + 150 * (top - y) / (top - bot), z = Y(0);
  const P = a => a.map((v, i) => (i ? 'L' : 'M') + X(xs[i]).toFixed(1) + ' ' + Y(v).toFixed(1)).join('');
  const line = P(ys), area = line + `L${X(hi)} ${z}L${X(lo)} ${z}Z`;
  const be = [];
  for (let i = 1; i <= M; i++) if (ys[i - 1] * ys[i] < 0) be.push(xs[i - 1] + (xs[i] - xs[i - 1]) * (-ys[i - 1]) / (ys[i] - ys[i - 1]));
  svg.innerHTML = `<defs><clipPath id="ca"><rect x="0" y="0" width="400" height="${z}"/></clipPath><clipPath id="cb"><rect x="0" y="${z}" width="400" height="170"/></clipPath></defs>
  <path d="${area}" fill="var(--up)" opacity=".22" clip-path="url(#ca)"/><path d="${area}" fill="var(--dn)" opacity=".22" clip-path="url(#cb)"/>
  <line x1="10" x2="390" y1="${z}" y2="${z}" stroke="var(--mute)" stroke-dasharray="3 3"/>
  <line x1="${X(S)}" x2="${X(S)}" y1="8" y2="158" stroke="var(--mute)" stroke-dasharray="2 3"/>
  <path d="${P(y0s)}" fill="none" stroke="var(--acc)" stroke-width="1.5" stroke-dasharray="5 3"/>
  <path d="${line}" fill="none" stroke="var(--ink)" stroke-width="1.8"/>
  <text x="${X(S) + 4}" y="18" font-size="10" fill="var(--mute)">Spot ${f(S, 2)}</text>
  <text x="10" y="168" font-size="10" fill="var(--mute)">${f(lo, 2)}</text>
  <text x="390" y="168" font-size="10" text-anchor="end" fill="var(--mute)">${f(hi, 2)}</text>`;
  const sR = ys[M] - ys[M - 1], sL = ys[1] - ys[0], uMax = sR > 1e-6 || sL < -1e-6, uMin = sR < -1e-6 || sL > 1e-6;
  stEl.innerHTML = `
    <div class="invest-box"><small>Capital required</small><b style="color:var(--acc);font-size:16px">${CUR}${f(buyPremium + stratMargin, 2)}</b>
      <span style="font-size:11px;color:var(--mute);margin-left:4px">${buyPremium > 0 ? 'Premium ' + CUR + f(buyPremium) : ''}${stratMargin > 0 ? (buyPremium > 0 ? ' + ' : '') + 'Margin ' + CUR + f(stratMargin) : ''}</span></div>
    <div><small>Max profit</small><b class="up">${uMax ? 'Unlimited' : CUR + f(Math.max(...ys))}</b></div>
    <div><small>Max loss</small><b class="dn">${uMin ? 'Unlimited' : CUR + f(Math.min(...ys))}</b></div>
    <div><small>Breakeven</small><b>${be.length ? be.map(b => f(b, 2)).join(' · ') : '–'}</b></div>
    <div><small>Net ${net < 0 ? 'debit' : 'credit'}</small><b>${CUR}${f(Math.abs(net))}</b></div>
    <div><small>Net delta (units)</small><b>${sgn(dl)}</b></div>`;
  const mxv = Math.max(...ys), mnv = Math.min(...ys);
  $('#plain').hidden = false;
  $('#plain').textContent = (uMax ? 'Profit has no upper limit. ' : `Best case at expiry: +${CUR}${f(mxv)}. `) +
    (uMin ? 'Loss has no upper limit. ' : `Worst case: −${CUR}${f(Math.abs(mnv))}. `) +
    (be.length ? 'Break-even near ' + be.map(b => f(b, 2)).join(' and ') + '.' : '');
}

function preset(n) {
  const ch = CHAINS[chainKey(und, ACTIVE[und])], e = activeExp();
  if (!ch || !e) { msg('Option chain is still loading.'); return; }
  const ks = ch.rows.map(r => r.k), ai = Math.max(0, ks.indexOf(ch.atm_strike));
  const L = (off, c, s) => {
    const K = ks[Math.max(0, Math.min(ks.length - 1, ai + off))];
    return { id: nextId(), K, c, s, lots: 1, exp: e.code, expLabel: e.label, expTs: e.ts };
  };
  const S = {
    buy_call: [L(0, 'C', 1)], buy_put: [L(0, 'P', 1)],
    bcs: [L(0, 'C', 1), L(2, 'C', -1)], bps: [L(0, 'P', 1), L(-2, 'P', -1)],
    long_straddle: [L(0, 'C', 1), L(0, 'P', 1)], long_strangle: [L(2, 'C', 1), L(-2, 'P', 1)],
    short_straddle: [L(0, 'C', -1), L(0, 'P', -1)], short_strangle: [L(2, 'C', -1), L(-2, 'P', -1)],
    condor: [L(2, 'C', -1), L(4, 'C', 1), L(-2, 'P', -1), L(-4, 'P', 1)],
    iron_butterfly: [L(0, 'C', -1), L(0, 'P', -1), L(3, 'C', 1), L(-3, 'P', 1)],
    bull_put_spread: [L(-1, 'P', -1), L(-3, 'P', 1)], bear_call_spread: [L(1, 'C', -1), L(3, 'C', 1)],
  };
  basket = S[n] || [];
  renderLegs(); renderPayoff(); snd('order');
  msg(`${n.replace(/_/g, ' ')} loaded for ${e.label}`);
}

// ------------------------------------------------------------------ margin (approximate, SPAN-like)
function margin(list) {
  let m = list.filter(p => p.c === 'F').reduce((a, p) => a + Math.abs(p.q) * p.e / LEV, 0);
  const unds = [...new Set(list.filter(p => p.c !== 'F').map(p => p.u))];
  for (const u of unds) {
    const ps = list.filter(p => p.u === u && p.c !== 'F');
    const sh = ps.filter(p => p.q < 0);
    if (!sh.length) continue;
    const S = SPOT[u] || Math.max(...ps.map(p => p.K));
    const sn = 0.15 * sh.reduce((a, p) => a - p.q * Math.max(p.K, S), 0);
    const far = S * 3, pts = [0, ...ps.map(p => p.K), far];
    const pay = x => ps.reduce((a, p) => a + p.q * (intr(x, p.K, p.c) - p.e), 0);
    const open = pay(far) - pay(far - 1) < -1e-6;
    m += open ? sn : Math.min(sn, Math.max(0, -Math.min(...pts.map(pay))));
  }
  return m;
}

// ------------------------------------------------------------------ orders
function legsTradable() {
  const now = Date.now();
  if (basket.some(l => l.expTs <= now)) { msg('One of the legs has expired - remove it first.'); return false; }
  if (!CHAINS[chainKey(und, ACTIVE[und])]) { msg('Market data not loaded yet.'); return false; }
  return true;
}
function place() {
  if (!basket.length || !legsTradable()) return;
  const s = st();
  if (ORDER_TYPE === 'LMT') {
    const lmt = parseFloat($('#lmtPx').value);
    if (!(lmt > 0)) { msg('Enter a valid limit price.'); return; }
    basket.forEach(l => s.pendingOrders.push({
      id: l.id, u: und, K: l.K, c: l.c, q: legQty(l), targetPx: lmt, type: 'LIMIT', t: Date.now(),
      exp: l.exp, expLabel: l.expLabel, expTs: l.expTs,
    }));
    basket = []; save(); renderLegs(); renderPayoff(); renderOrders(); snd('order');
    msg('Limit order(s) queued.');
    return;
  }
  const add = basket.map(l => ({
    id: l.id, u: und, K: l.K, c: l.c, q: legQty(l),
    e: (() => { const q = quote(und, l.K, l.c, l.exp); const p = price(und, l.K, l.c, l.exp, l.expTs);
      // realistic fill: buy at ask, sell at bid when a quote exists
      return q ? (l.s > 0 ? (q.ask ?? p) : (q.bid ?? p)) : p; })(),
    t: Date.now(), sl: null, tp: null, exp: l.exp, expLabel: l.expLabel, expTs: l.expTs,
  }));
  const cost = add.reduce((a, p) => a + p.q * p.e, 0);
  if (s.cash - cost - margin(s.pos.concat(add)) < 0) { msg('Not enough virtual funds for premium plus margin.'); return; }
  s.cash -= cost;
  s.pos.push(...add);
  basket = [];
  save(); renderLegs(); renderPayoff(); renderPos(); renderTop(); snd('order');
  msg('Paper order filled.');
}

function exitPos(id, reason = '', explicit = null) {
  const s = st(), i = s.pos.findIndex(p => p.id === id);
  if (i < 0) return;
  const p = s.pos[i];
  if (p.c !== 'F' && p.expTs && Date.now() >= p.expTs) { requestSettle(true); return; }
  const l = explicit != null ? explicit : price(p.u, p.K, p.c, p.exp, p.expTs);
  if (l == null) { msg('No price for this contract yet - try again in a moment.'); return; }
  s.cash += p.c === 'F' ? (l - p.e) * p.q : p.q * l;
  const pl = (l - p.e) * p.q;
  s.real += pl;
  s.journal.push({ id: p.id, u: p.u, K: p.K, c: p.c, q: p.q, e: p.e, x: l, pl, t0: p.t || 0, t1: Date.now(),
    n: reason, exp: p.exp || '', expLabel: p.expLabel || '' });
  s.pos.splice(i, 1);
  snd(reason.includes('Target') || pl > 0 ? 'target' : (reason.includes('Stop') || pl < 0 ? 'sl' : 'cancel'));
}

function checkTriggers() {
  const s = st();
  if (!s) return;
  let changed = false;
  for (const p of [...s.pos]) {
    if (p.c !== 'F' && p.expTs && Date.now() >= p.expTs) continue;
    const px = price(p.u, p.K, p.c, p.exp, p.expTs);
    if (!px) continue;
    const long = p.q > 0;
    const hitSl = p.sl && (long ? px <= p.sl : px >= p.sl), hitTp = p.tp && (long ? px >= p.tp : px <= p.tp);
    if (hitSl || hitTp) {
      exitPos(p.id, hitSl ? `Stop-Loss hit at ${f(px, 2)}` : `Target reached at ${f(px, 2)}`);
      msg(`${hitSl ? 'Stop-Loss' : 'Target'} triggered: ${p.u} ${lab(p.K, p.c)} at ${f(px, 2)}`);
      changed = true;
    }
  }
  for (const o of [...s.pendingOrders]) {
    if (o.c !== 'F' && o.expTs && Date.now() >= o.expTs) continue;
    const px = price(o.u, o.K, o.c, o.exp, o.expTs);
    if (!px || !((o.q > 0 && px <= o.targetPx) || (o.q < 0 && px >= o.targetPx))) continue;
    s.pendingOrders = s.pendingOrders.filter(x => x !== o);
    const np = { id: o.id, u: o.u, K: o.K, c: o.c, q: o.q, e: px, t: Date.now(), sl: null, tp: null,
      exp: o.exp, expLabel: o.expLabel, expTs: o.expTs };
    const cost = o.c === 'F' ? 0 : np.q * px;
    if (s.cash - cost - margin(s.pos.concat([np])) >= 0) {
      s.cash -= cost; s.pos.push(np); snd('order');
      msg(`Limit filled: ${o.u} ${lab(o.K, o.c)} at ${f(px, 2)}`);
    } else msg('Limit order cancelled: insufficient funds at trigger.');
    changed = true;
  }
  if (changed) { save(); renderPos(); renderOrders(); renderJournal(); renderTop(); }
}

// ------------------------------------------------------------------ expiry lifecycle (client side)
let settleBusy = false, lastSettle = 0;
async function requestSettle(force = false) {
  if (settleBusy || (!force && Date.now() - lastSettle < 10000)) return;
  settleBusy = true; lastSettle = Date.now();
  try {
    await flushSave();
    const d = await api('POST', '/api/portfolio/settle');
    applyPortfolios(d.portfolios);
    (d.events || []).forEach(e => { msg(e.text, 'warn'); snd(e.pl > 0 ? 'target' : 'sl'); });
    if (d.events && d.events.length) markNoticesSeen();
  } catch (e) {
    msg('Settlement check failed: ' + e.message);
  } finally { settleBusy = false; }
}
function expiryTick() {
  const now = Date.now();
  // 1) the chain we are looking at expired: roll to the next expiry
  const e = activeExp();
  if (e && e.ts <= now) {
    const next = (EXPIRIES[und] || []).find(x => x.ts > now);
    msg(`${und} ${e.label} expiry closed${next ? ` - switched to ${next.label}` : ''}`, 'warn');
    delete CHAINS[chainKey(und, e.code)];
    EXPIRIES[und] = (EXPIRIES[und] || []).filter(x => x.ts > now);
    ACTIVE[und] = next ? next.code : null;
    renderExpiryTabs(); renderChain(); pollActive();
  }
  // 2) strategy legs on expired contracts cannot be traded
  const before = basket.length;
  basket = basket.filter(l => l.expTs > now);
  if (basket.length !== before) { msg('Removed strategy legs whose expiry has passed.'); renderLegs(); renderPayoff(); }
  // 3) open positions / orders on expired contracts: ask the server to settle
  const due = ['IN', 'GL'].some(dk => PF[dk] && [...PF[dk].pos, ...PF[dk].pendingOrders]
    .some(p => p.c !== 'F' && p.expTs && now >= p.expTs));
  if (due) requestSettle();
  updCountdown();
}

// ------------------------------------------------------------------ persistence
const saveTimers = {}, savePending = {};
function save(dk = desk) {
  savePending[dk] = true;
  clearTimeout(saveTimers[dk]);
  saveTimers[dk] = setTimeout(() => doSave(dk), 400);
}
async function doSave(dk) {
  if (!savePending[dk]) return;
  savePending[dk] = false;
  try {
    const d = await api('PUT', '/api/portfolio/' + dk, PF[dk]);
    if (d.events && d.events.length) {
      PF[dk] = d.state;
      d.events.forEach(e => msg(e.text, 'warn'));
      markNoticesSeen();
      renderAll();
    }
  } catch (e) {
    savePending[dk] = true;
    msg('Could not save: ' + e.message, 'warn');
  }
}
async function flushSave() {
  for (const dk of ['IN', 'GL']) { clearTimeout(saveTimers[dk]); await doSave(dk); }
}
function applyPortfolios(p) {
  for (const dk of ['IN', 'GL']) if (p[dk]) PF[dk] = p[dk];
  renderAll();
}
function noticeKey() { return 'paperdesk.seen.' + (USER ? USER.id : ''); }
function showUnseenNotices() {
  const seen = +(localStorage.getItem(noticeKey()) || 0);
  const fresh = ['IN', 'GL'].flatMap(dk => (PF[dk].notices || []).filter(n => n.ts > seen));
  if (fresh.length) {
    msg(`While you were away: ${fresh.length} contract event(s) - see the journal.`, 'warn');
    fresh.slice(-3).forEach(n => msg(n.text, 'warn'));
  }
  markNoticesSeen();
}
function markNoticesSeen() { localStorage.setItem(noticeKey(), String(Date.now())); }

// ------------------------------------------------------------------ positions, orders, journal
function expPill(x) {
  if (x.c === 'F') return '<span class="pill">Perpetual</span>';
  const expired = x.expTs && Date.now() >= x.expTs;
  return `<span class="pill ${expired ? 'expired' : ''}" title="${x.expTs ? 'Expires ' + new Date(x.expTs).toLocaleString() : ''}">${esc(x.expLabel || x.exp || '')}${expired ? ' · settling' : ''}</span>`;
}
function renderPos() {
  const s = st();
  $('#posCount').textContent = s.pos.length;
  if (!s.pos.length) { $('#pos').innerHTML = '<tr><td class="empty" style="text-align:left">No open positions on this desk.</td></tr>'; return; }
  $('#pos').innerHTML = `<tr><th style="text-align:left">Instrument</th><th style="text-align:center">Side</th><th>Qty</th><th>Entry</th><th>LTP</th><th>P&amp;L</th><th style="text-align:center">Stop-Loss</th><th style="text-align:center">Target</th><th></th></tr>` +
    s.pos.map(p => {
      const long = p.q > 0;
      return `<tr>
      <td style="text-align:left"><b>${esc(p.u)} ${lab(p.K, p.c)}</b>${expPill(p)}</td>
      <td style="text-align:center"><span class="tag ${long ? 'B' : 'S'}" style="cursor:default;font-size:11px">${long ? 'BUY' : 'SELL'}</span></td>
      <td>${qf(Math.abs(p.q))}</td><td>${f(p.e, 2)}</td><td id="lt${p.id}"></td><td id="pl${p.id}"></td>
      <td style="text-align:center"><input class="sl-tp-in" type="number" step="0.05" placeholder="${long ? 'below' : 'above'}" value="${p.sl ?? ''}" data-sl="${p.id}" aria-label="Stop-loss"></td>
      <td style="text-align:center"><input class="sl-tp-in" type="number" step="0.05" placeholder="${long ? 'above' : 'below'}" value="${p.tp ?? ''}" data-tp="${p.id}" aria-label="Target"></td>
      <td><button class="btn sm" data-exit="${p.id}">Exit</button></td></tr>`;
    }).join('');
  updPos();
}
function updPos() {
  st().pos.forEach(p => {
    const l = price(p.u, p.K, p.c, p.exp, p.expTs), pl = (l - p.e) * p.q;
    const a = $('#lt' + p.id), b = $('#pl' + p.id);
    if (!a) return;
    if (l == null) { a.textContent = '…'; b.textContent = ''; return; }
    a.textContent = f(l, 2);
    const pct = p.e > 0 ? (l - p.e) / p.e * 100 * Math.sign(p.q) : 0;
    b.innerHTML = `${sgn(pl)} <span style="font-size:11px">(${pct >= 0 ? '+' : '−'}${Math.abs(pct).toFixed(1)}%)</span>`;
    b.className = cls(pl);
  });
}
function renderOrders() {
  const s = st();
  $('#ordCount').textContent = s.pendingOrders.length;
  if (!s.pendingOrders.length) { $('#ordersTable').innerHTML = '<tr><td class="empty" style="text-align:left">No pending limit orders.</td></tr>'; return; }
  $('#ordersTable').innerHTML = '<tr><th style="text-align:left">Placed</th><th style="text-align:left">Instrument</th><th>Side</th><th>Qty</th><th>Limit</th><th>LTP</th><th></th></tr>' +
    s.pendingOrders.map(o => `<tr><td style="text-align:left">${fmtT(o.t)}</td>
      <td style="text-align:left"><b>${esc(o.u)} ${lab(o.K, o.c)}</b>${expPill(o)}</td>
      <td class="${o.q > 0 ? 'up' : 'dn'}" style="font-weight:700">${o.q > 0 ? 'BUY' : 'SELL'}</td>
      <td>${qf(Math.abs(o.q))}</td><td>${f(o.targetPx, 2)}</td><td>${(v => v == null ? '…' : f(v, 2))(price(o.u, o.K, o.c, o.exp, o.expTs))}</td>
      <td><button class="btn sm" data-cancelord="${o.id}">Cancel</button></td></tr>`).join('');
}
function renderJournal() {
  const j = st().journal;
  const wins = j.filter(x => x.pl > 0), losses = j.filter(x => x.pl < 0);
  const gp = wins.reduce((a, b) => a + b.pl, 0), gl = Math.abs(losses.reduce((a, b) => a + b.pl, 0));
  const tot = j.reduce((a, x) => a + x.pl, 0), wr = j.length ? Math.round(100 * wins.length / j.length) : 0;
  let peak = 0, dd = 0, run = 0;
  j.forEach(x => { run += x.pl; peak = Math.max(peak, run); dd = Math.max(dd, peak - run); });
  const settled = j.filter(x => x.settled).length;
  $('#dashMetrics').innerHTML = `
    <div class="metric-card"><small>Closed trades</small><b>${j.length}</b></div>
    <div class="metric-card"><small>Win rate</small><b class="${wr >= 50 ? 'up' : 'dn'}">${wr}% (${wins.length}W / ${losses.length}L)</b></div>
    <div class="metric-card"><small>Net realized P&amp;L</small><b class="${cls(tot)}">${CUR}${sgn(tot)}</b></div>
    <div class="metric-card"><small>Profit factor</small><b>${gl > 0 ? (gp / gl).toFixed(2) : (gp > 0 ? '∞' : '–')}</b></div>
    <div class="metric-card"><small>Max drawdown</small><b class="dn">${CUR}${f(dd)}</b></div>
    <div class="metric-card"><small>Settled at expiry</small><b>${settled}</b></div>`;
  $('#jr').innerHTML = j.length ? `<tr><th style="text-align:left">Closed</th><th style="text-align:left">Instrument</th><th>Side</th><th>Qty</th><th>Entry</th><th>Exit</th><th>P&amp;L</th><th style="text-align:left">Note</th></tr>` +
    j.slice().reverse().map(x => `<tr>
      <td style="text-align:left">${fmtT(x.t1)}</td>
      <td style="text-align:left"><b>${esc(x.u)} ${lab(x.K, x.c)}</b>${x.c === 'F' ? '' : `<span class="pill">${esc(x.expLabel || x.exp || '')}</span>`}</td>
      <td class="${x.q > 0 ? 'up' : 'dn'}">${x.q > 0 ? 'BUY' : 'SELL'}</td><td>${qf(Math.abs(x.q))}</td>
      <td>${f(x.e, 2)}</td><td>${f(x.x, 2)}</td><td class="${cls(x.pl)}">${sgn(x.pl)}</td>
      <td style="text-align:left">${x.settled ? `<span class="greek-val" title="${esc(x.n)}">⏳ ${esc(x.n)}</span>` :
        `<input class="note-in" data-note="${x.id}" data-t1="${x.t1}" value="${esc(x.n)}" placeholder="Add note" aria-label="Trade note">`}</td></tr>`).join('')
    : '<tr><td class="empty" style="text-align:left">Closed and expired trades appear here.</td></tr>';
}

function exportJ() {
  const j = st().journal;
  if (!j.length) { msg('No closed trades to export yet'); return; }
  const rows = j.map(x => ({
    'Closed at': fmtT(x.t1), 'Opened at': fmtT(x.t0), Instrument: x.u, Expiry: x.c === 'F' ? 'Perpetual' : (x.expLabel || x.exp || ''),
    Strike: x.K, Type: x.c === 'C' ? 'CE' : (x.c === 'P' ? 'PE' : 'PERP'), Side: x.q > 0 ? 'BUY' : 'SELL', Qty: Math.abs(x.q),
    'Entry price': +(+x.e).toFixed(4), 'Exit price': +(+x.x).toFixed(4), [`P&L (${CODE})`]: +(+x.pl).toFixed(2), Note: x.n || '',
  }));
  const day = new Date().toISOString().slice(0, 10);
  let data, name = `paper-desk-${desk}-${day}.xlsx`;
  try {
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, XLSX.utils.json_to_sheet(rows), 'Journal');
    data = XLSX.write(wb, { bookType: 'xlsx', type: 'array' });
  } catch (e) {
    const k = Object.keys(rows[0]);
    data = [k.join(',')].concat(rows.map(r => k.map(h => '"' + String(r[h]).replace(/"/g, '""') + '"').join(','))).join('\n');
    name = name.replace('.xlsx', '.csv');
  }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([data]));
  a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
}

// ------------------------------------------------------------------ futures
function applyView() {
  const hasPerp = !!(INST[und] && INST[und].has_perp);
  $('#futSec').hidden = !hasPerp;
  updFut();
}
function updFut() {
  if ($('#futSec').hidden) return;
  const n = Math.max(1, Math.round(+$('#fq').value) || 1), e = price(und, 0, 'F') || 0, lot = lotOf(und), no = n * lot * e;
  $('#fpx').textContent = `${und} perp · ${CUR}${f(e, 2)}`;
  $('#fnote').textContent = `${n} contract(s) = ${qf(n * lot)} ${und === 'XAUUSD' ? 'oz' : und} · notional ${CUR}${f(no, 2)} · margin at ${LEV}x ≈ ${CUR}${f(no / LEV, 2)}` +
    (und === 'XAUUSD' ? ' · priced off Bybit XAUTUSDT perp' : '');
}
function placeFut(sd) {
  const s = st(), n = Math.max(1, Math.round(+$('#fq').value) || 1), px = price(und, 0, 'F');
  if (!px) { msg('Perpetual price not loaded yet.'); return; }
  const q = sd * n * lotOf(und);
  if ($('#futOrdType').value === 'LMT') {
    const lmt = parseFloat($('#futLmtPx').value);
    if (!(lmt > 0)) { msg('Enter a valid limit price.'); return; }
    s.pendingOrders.push({ id: nextId(), u: und, K: 0, c: 'F', q, targetPx: lmt, type: 'LIMIT', t: Date.now(), exp: 'perpetual', expLabel: 'Perpetual' });
    save(); renderOrders(); snd('order'); msg('Perpetual limit order queued.');
    return;
  }
  const add = { id: nextId(), u: und, K: 0, c: 'F', q, e: px, t: Date.now(), sl: null, tp: null, exp: 'perpetual', expLabel: 'Perpetual' };
  if (s.cash - margin(s.pos.concat([add])) < 0) { msg('Not enough virtual funds for this margin.'); return; }
  s.pos.push(add);
  save(); renderPos(); renderTop(); updFut(); snd('order');
  msg(`${sd > 0 ? 'Bought' : 'Sold'} ${n} contract(s)`);
}

// ------------------------------------------------------------------ chart
let chartSym = '';
function updateChart(sym) {
  if (!SHOW_CHART) return;
  chartSym = sym || (INST[und] && INST[und].tv) || 'NSE:NIFTY';
  $('#chartSymLabel').textContent = chartSym;
  $('#tvExternalLink').href = `https://www.tradingview.com/chart/?symbol=${encodeURIComponent(chartSym)}`;
  const box = $('#tvChartInner');
  box.innerHTML = '';
  const w = document.createElement('div');
  w.className = 'tradingview-widget-container';
  w.style.cssText = 'height:100%;width:100%';
  w.innerHTML = '<div class="tradingview-widget-container__widget" style="height:100%;width:100%"></div>';
  const sc = document.createElement('script');
  sc.src = 'https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js';
  sc.async = true;
  sc.textContent = JSON.stringify({ autosize: true, symbol: chartSym, interval: '5', timezone: 'Asia/Kolkata',
    theme: document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light', style: '1',
    locale: 'en', allow_symbol_change: true, calendar: false, support_host: 'https://www.tradingview.com' });
  w.appendChild(sc); box.appendChild(w);
}
function setChart(show) {
  SHOW_CHART = show;
  localStorage.setItem('paperdesk.chart', show ? '1' : '0');
  $('#chartSec').hidden = !show;
  $('#toggleChart').classList.toggle('active', show);
  if (show) updateChart();
}

// ------------------------------------------------------------------ account UI
function renderUser() {
  $('#userName').textContent = USER.display_name;
  $('#userWho').innerHTML = `${esc(USER.username)}${USER.is_guest ? ' <span class="badge guest">DEMO</span>' : ''}`;
  $('#btnUpgrade').hidden = !USER.is_guest;
}
function modal(html, onSubmit) {
  const bg = document.createElement('div');
  bg.className = 'modal-bg';
  bg.innerHTML = `<form class="modal">${html}<div class="form-err"></div>
    <div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" class="btn" data-close>Cancel</button><button class="btn buy">Save</button></div></form>`;
  const close = () => bg.remove();
  bg.addEventListener('click', e => { if (e.target === bg || e.target.dataset.close !== undefined) close(); });
  bg.querySelector('form').addEventListener('submit', async e => {
    e.preventDefault();
    try { await onSubmit(new FormData(e.target)); close(); }
    catch (err) { bg.querySelector('.form-err').textContent = err.message; }
  });
  document.body.appendChild(bg);
  const first = bg.querySelector('input');
  if (first) first.focus();
}
function upgradeModal() {
  modal(`<h3>Save your demo account</h3><p>Pick a username and password. Your positions and journal are kept.</p>
    <div class="field"><label for="upU">Username or email</label><input id="upU" name="username" required minlength="3" autocomplete="username"></div>
    <div class="field"><label for="upP">Password (8+ characters)</label><input id="upP" name="password" type="password" required minlength="8" autocomplete="new-password"></div>`,
  async fd => {
    const d = await api('POST', '/api/auth/upgrade', { username: fd.get('username'), password: fd.get('password') });
    USER = d.user; renderUser(); msg('Account saved. You can sign in with it from any browser.');
  });
}

// ------------------------------------------------------------------ legacy localStorage import
function legacyData() {
  const out = {};
  for (const [old, dk] of [['IN', 'IN'], ['CX', 'GL']]) {
    try {
      const d = JSON.parse(localStorage.getItem('paperdesk.v2.' + old) || 'null');
      if (d && ((d.pos || []).length || (d.journal || []).length)) out[dk] = d;
    } catch (e) { /* ignore */ }
  }
  return out;
}
async function importLegacy() {
  const L = legacyData();
  for (const dk of Object.keys(L)) {
    const d = L[dk];
    const ok = x => INST[x.u] && INST[x.u].desk === dk;
    const pos = (d.pos || []).filter(ok);
    const orders = (d.pendingOrders || []).filter(ok);
    PF[dk] = Object.assign({}, PF[dk], {
      cash: d.cash, start: d.START || PF[dk].start, real: d.real || 0, uid: Math.max(d.uid || 0, PF[dk].uid || 0),
      pos, pendingOrders: orders, journal: (PF[dk].journal || []).concat(d.journal || []),
    });
    const r = await api('PUT', '/api/portfolio/' + dk, PF[dk]);
    PF[dk] = r.state;
    (r.events || []).forEach(e => msg(e.text, 'warn'));
  }
  localStorage.setItem('paperdesk.legacyImported', '1');
  $('#legacyBanner').hidden = true;
  renderAll();
  msg('Imported trades from this browser.');
}

// ------------------------------------------------------------------ render all
function renderAll() {
  if (!st()) return;
  renderExpiryTabs(); renderChain(); renderLegs(); renderPayoff();
  renderPos(); renderOrders(); renderJournal(); renderTop(); applyView();
}

// ------------------------------------------------------------------ events
document.addEventListener('click', e => {
  if (!e.target.closest('#picker')) openPicker(false);
  if (!e.target.closest('.user')) $('#userMenu').hidden = true;
  const pick = e.target.closest('[data-pick]');
  if (pick) { selectInstrument(pick.dataset.pick); openPicker(false); return; }
  const t = e.target.closest('button');
  if (!t) return;
  const d = t.dataset, s = st();
  if (t.id === 'pickerBtn') { openPicker($('#pickerPanel').hidden); return; }
  if (t.id === 'userBtn') { $('#userMenu').hidden = !$('#userMenu').hidden; return; }
  if (d.exp) {
    ACTIVE[und] = d.exp;
    renderExpiryTabs(); renderChain(); pollActive();
    return;
  }
  if (d.stab) {
    document.querySelectorAll('[data-stab]').forEach(b => b.classList.toggle('active', b === t));
    $('#buyingStratsGroup').hidden = d.stab === 'sell';
    $('#sellingStratsGroup').hidden = d.stab === 'buy';
    return;
  }
  if (d.k) { addLeg(+d.k, d.c, +d.s); return; }
  if (d.p) { preset(d.p); return; }
  if (d.flip) { const l = basket.find(x => x.id == d.flip); if (l) { l.s *= -1; renderLegs(); renderPayoff(); } return; }
  if (d.del) { basket = basket.filter(x => x.id != d.del); renderLegs(); renderPayoff(); return; }
  if (d.exit) { exitPos(+d.exit, 'Manual exit'); save(); renderPos(); renderJournal(); renderTop(); return; }
  if (d.cancelord) { s.pendingOrders = s.pendingOrders.filter(x => x.id != d.cancelord); save(); renderOrders(); snd('cancel'); return; }
  switch (t.id) {
    case 'retryChain': chainErr = null; renderChain(); pollActive(); break;
    case 'exitall':
      if (!s.pos.length) return;
      [...s.pos].forEach(p => exitPos(p.id, 'Exit all'));
      save(); renderPos(); renderJournal(); renderTop(); msg('All positions closed'); break;
    case 'cancelAllOrders': s.pendingOrders = []; save(); renderOrders(); break;
    case 'reset':
      if (!confirm(`Reset the ${DESK_CFG[desk].label}? Open positions, orders and P&L on this desk are cleared (journal is kept).`)) return;
      Object.assign(s, { cash: s.start, real: 0, pos: [], pendingOrders: [] });
      save(); renderAll(); msg('Desk reset to starting capital'); break;
    case 'export': exportJ(); break;
    case 'clearj':
      if (!s.journal.length || !confirm('Clear the trade journal for this desk?')) return;
      s.journal = []; save(); renderJournal(); break;
    case 'place': place(); break;
    case 'fbuy': placeFut(1); break;
    case 'fsell': placeFut(-1); break;
    case 'otMkt': case 'otLmt': {
      ORDER_TYPE = t.id === 'otLmt' ? 'LMT' : 'MKT';
      $('#otMkt').classList.toggle('sel', ORDER_TYPE === 'MKT'); $('#otLmt').classList.toggle('sel', ORDER_TYPE === 'LMT');
      $('#lmtBox').hidden = ORDER_TYPE === 'MKT';
      $('#place').textContent = ORDER_TYPE === 'LMT' ? 'Place limit order' : 'Place paper order';
      if (ORDER_TYPE === 'LMT' && basket.length) $('#lmtPx').value = (price(und, basket[0].K, basket[0].c, basket[0].exp, basket[0].expTs) || 0).toFixed(2);
      break;
    }
    case 'toggleGreeks':
      SHOW_GREEKS = !SHOW_GREEKS; localStorage.setItem('paperdesk.greeks', SHOW_GREEKS ? '1' : '0');
      t.classList.toggle('active', SHOW_GREEKS); renderChain(); break;
    case 'toggleChart': setChart(!SHOW_CHART); break;
    case 'btnLoadCustomSym': { const v = $('#chartCustomSym').value.trim(); if (v) updateChart(v); break; }
    case 'toggleTheme': {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('paperdesk.theme', next); updateChart(chartSym); break;
    }
    case 'toggleSound':
      SOUND_ON = !SOUND_ON; localStorage.setItem('paperdesk.sound', SOUND_ON);
      t.textContent = SOUND_ON ? '🔊' : '🔇'; break;
    case 'btnEditCap': {
      $('#userMenu').hidden = true;
      const v = parseFloat(prompt(`Starting capital for the ${DESK_CFG[desk].label} (${CUR}):`, s.start));
      if (v > 0) { s.cash += v - s.start; s.start = v; save(); renderTop(); msg(`Starting capital set to ${CUR}${f(v)}`); }
      break;
    }
    case 'btnUpgrade': $('#userMenu').hidden = true; upgradeModal(); break;
    case 'btnLogout':
      flushSave().finally(() => api('POST', '/api/auth/logout').finally(() => { location.href = '/login'; }));
      break;
    case 'btnImportLegacy': importLegacy().catch(err => msg('Import failed: ' + err.message, 'warn')); break;
    case 'btnDismissLegacy': localStorage.setItem('paperdesk.legacyImported', '1'); $('#legacyBanner').hidden = true; break;
    case 'tabPos': case 'tabOrders': {
      const pos = t.id === 'tabPos';
      $('#tabPos').classList.toggle('sel', pos); $('#tabOrders').classList.toggle('sel', !pos);
      $('#posView').hidden = !pos; $('#ordersView').hidden = pos; break;
    }
  }
});

document.addEventListener('change', e => {
  const el = e.target, s = st(), d = el.dataset;
  if (d.note) { const j = s.journal.find(x => x.id == d.note && String(x.t1) === d.t1); if (j) { j.n = el.value.slice(0, 200); save(); } }
  if (d.sl || d.tp) {
    const p = s.pos.find(x => x.id == (d.sl || d.tp));
    if (p) { p[d.sl ? 'sl' : 'tp'] = el.value ? parseFloat(el.value) : null; save(); msg(`${d.sl ? 'Stop-loss' : 'Target'} set for ${p.u} ${lab(p.K, p.c)}`); }
  }
  if (d.lots) {
    const l = basket.find(x => x.id == d.lots);
    if (l) { l.lots = Math.max(1, Math.min(1000, Math.round(+el.value) || 1)); el.value = l.lots; renderPayoff(); }
  }
  if (el.id === 'strikeCount') { N_SIDE = +el.value; localStorage.setItem('paperdesk.nside', el.value); renderChain(); }
  if (el.id === 'futOrdType') { $('#futLmtBox').hidden = el.value !== 'LMT'; if (el.value === 'LMT') $('#futLmtPx').value = (price(und, 0, 'F') || 0).toFixed(2); }
  if (el.id === 'lev') { LEV = +el.value; renderTop(); updFut(); }
});
$('#fq').addEventListener('input', updFut);
$('#chartCustomSym').addEventListener('keydown', e => { if (e.key === 'Enter' && e.target.value.trim()) updateChart(e.target.value.trim()); });
window.addEventListener('beforeunload', () => {
  for (const dk of ['IN', 'GL']) {
    if (!savePending[dk]) continue;
    fetch('/api/portfolio/' + dk, { method: 'PUT', keepalive: true, credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(PF[dk]) });
  }
});

// ------------------------------------------------------------------ boot
async function boot() {
  try {
    const [me, ins, pf] = await Promise.all([api('GET', '/api/auth/me'), api('GET', '/api/instruments'), api('GET', '/api/portfolio')]);
    USER = me.user;
    INSTRUMENTS = ins.instruments;
    INSTRUMENTS.forEach(i => { INST[i.sym] = i; });
    PF.IN = pf.portfolios.IN; PF.GL = pf.portfolios.GL;
    (pf.events || []).forEach(ev => msg(ev.text, 'warn'));
  } catch (e) {
    if (String(e.message).includes('login')) { location.href = '/login'; return; }
    $('#chain').innerHTML = `<tr><td class="chain-err">Could not start: ${esc(e.message)}</td></tr>`;
    return;
  }
  if (!INST[und]) und = 'NIFTY';
  N_SIDE = +(localStorage.getItem('paperdesk.nside') || 10);
  $('#strikeCount').value = String(N_SIDE);
  $('#toggleGreeks').classList.toggle('active', SHOW_GREEKS);
  $('#toggleSound').textContent = SOUND_ON ? '🔊' : '🔇';
  LEV = +$('#lev').value;
  renderUser();
  showUnseenNotices();
  if (!localStorage.getItem('paperdesk.legacyImported') && Object.keys(legacyData()).length) $('#legacyBanner').hidden = false;
  setChart(SHOW_CHART);
  selectInstrument(und);
  pollPositions();
  setInterval(pollActive, ACTIVE_POLL_MS);
  setInterval(pollPositions, POS_POLL_MS);
  setInterval(() => {
    expiryTick();
    checkTriggers();
    updChain(); renderPayoff(); updPos(); renderTop(); updFut();
  }, 1000);
}
boot();
