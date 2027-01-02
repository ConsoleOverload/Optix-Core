// Expiry selector and option chain. The table is built once per (instrument, expiry, strikes,
// columns, spot position) and then updated cell by cell, so focus and scroll survive each poll.
// Strikes being bought or sold in the ticket, held, or on order are marked in the table (see marks).
import { S, getPref, setPref, curDesk } from './state.js';
import { serverNow } from './api.js';
import { getChain, expiryInfo } from './pricing.js';
import { feedStatus, warm, pace, refreshText } from './market.js';
import { $, esc, icon, px, pct, strike, compact, sig, expiryLong, countdown, shortDate, weekday, cutoff, timeIn, DESKS, cpLabel, motion, num, setHtml } from './util.js';

let nSide = +getPref('nside', 10);
let greeks = getPref('greeks', '0') === '1';
let panel = getPref('chainPanel', 'oi');        // which view: oi | gamma
let showOi = getPref('chainOi', '0') === '1';   // that view instead of the table
let built = { key: '', refs: new Map(), cols: null, painted: '' };
let centeredFor = '';
let handlers = { pick: () => {}, expiry: () => {}, retry: () => {} };

const C = {
  oi: { h: 'OI', t: 'Open interest, in contracts', get: q => q.oi, f: v => compact(v), opt: true, cls: 'g' },
  vol: { h: 'Volume', t: 'Traded volume, in contracts (NSE: today; crypto venues: last 24 h)', get: q => q.volume, f: v => compact(v), opt: true, cls: 'g' },
  chg: { h: 'Chg %', t: 'Price change (NSE: since previous close; crypto venues: last 24 h)', get: q => q.chg_pct, f: v => pct(v, 1), opt: true, tone: true },
  iv: { h: 'IV', t: 'Implied volatility, annualised %', get: q => q.iv, f: v => v.toFixed(1), src: 'iv', cls: 'g' },
  bid: { h: 'Bid', t: 'Best exchange bid. Select it to add a sell leg at the bid.', get: q => q.bid, btn: -1 },
  ask: { h: 'Ask', t: 'Best exchange ask. Select it to add a buy leg at the ask.', get: q => q.ask, btn: 1 },
  mark: { h: 'Mark', t: 'Fair value used for P&L: exchange mark, bid/ask midpoint, last trade, or Black-Scholes model', get: q => q.mark, src: 'mark', cls: 'mark' },
  delta: { h: 'Δ', t: 'Delta: change in option price per 1-point move in the underlying', get: q => q.delta, f: v => v.toFixed(2), src: 'greeks', cls: 'g' },
  gamma: { h: 'Γ', t: 'Gamma: change in delta per 1-point move', get: q => q.gamma, f: sig, src: 'greeks', cls: 'g' },
  theta: { h: 'Θ /day', t: 'Theta: change in option value per calendar day, in price units', get: q => q.theta, f: sig, src: 'greeks', cls: 'g' },
  vega: { h: 'ν /vol pt', t: 'Vega: change in option value per 1 volatility point', get: q => q.vega, f: sig, src: 'greeks', cls: 'g' },
};
const QUOTE_COLS = ['oi', 'vol', 'chg', 'iv', 'bid', 'ask', 'mark'];
// On narrow screens open interest, volume and change are left out (decided here, not with CSS,
// so the grouped Calls/Puts header spans stay aligned with the visible columns).
const narrow = window.matchMedia('(max-width: 860px)');
const GREEK_COLS = ['delta', 'gamma', 'theta', 'vega', 'iv', 'mark'];

const views = {};      // the open interest and gamma views: each loaded the first time it is shown
const LOAD = { oi: () => import('./oi.js'), gamma: () => import('./gamma.js') };
function drawPanel(ch) {
  const name = panel, v = views[name];
  if (v) { v.render(ch, ch ? visible(ch) : []); return; }
  LOAD[name]().then(m => { if (!views[name]) { views[name] = m; m.init(); } if (showOi && panel === name) renderChain(); });
}

export function initChain(h) {
  handlers = { ...handlers, ...h };
  const sel = $('#strikeCount');
  sel.value = String(nSide);
  sel.addEventListener('change', () => { nSide = +sel.value; setPref('nside', nSide); centeredFor = ''; renderChain(); });
  const setCols = (g, oi, which = panel) => {
    if (which !== panel) { $('#oiView').innerHTML = ''; panel = which; for (const v of Object.values(views)) v.forget?.(); }
    setPref('chainPanel', panel);
    const back = showOi && !oi;
    greeks = g; showOi = oi;
    setPref('greeks', g ? '1' : '0'); setPref('chainOi', oi ? '1' : '0');
    $('#colQuotes').setAttribute('aria-pressed', String(!g && !oi));
    $('#colGreeks').setAttribute('aria-pressed', String(g && !oi));
    $('#colOi').setAttribute('aria-pressed', String(oi && panel === 'oi'));
    $('#colGamma').setAttribute('aria-pressed', String(oi && panel === 'gamma'));
    $('#oiView').hidden = !oi;
    for (const id of ['#chainWrap', '#chainFoot', '#centerAtm']) $(id).hidden = oi;
    if (back) centeredFor = '';
    renderChain();
  };
  $('#colQuotes').addEventListener('click', () => setCols(false, false));
  $('#colGreeks').addEventListener('click', () => setCols(true, false));
  $('#colOi').addEventListener('click', () => setCols(greeks, true, 'oi'));
  $('#colGamma').addEventListener('click', () => setCols(greeks, true, 'gamma'));
  setCols(greeks, showOi);
  let resized;
  window.addEventListener('resize', () => { clearTimeout(resized); resized = setTimeout(() => { if (showOi) renderChain(); }, 150); });
  $('#centerAtm').addEventListener('click', () => centerAtm(true));
  narrow.addEventListener('change', () => { centeredFor = ''; renderChain(); });
  $('#chain').addEventListener('click', e => {
    const b = e.target.closest('button[data-k]');
    if (b) handlers.pick(+b.dataset.k, b.dataset.c, +b.dataset.s);
  });
  $('#expiryBar').addEventListener('click', e => {
    const chip = e.target.closest('[data-exp]');
    if (chip) { handlers.expiry(chip.dataset.exp); return; }
    if (e.target.closest('[data-next-exp]')) {
      const list = liveExpiries(), i = list.findIndex(x => x.code === S.active[S.und]);
      if (list[i + 1]) handlers.expiry(list[i + 1].code);
    }
  });
  // the next expiry is on its way before it is chosen
  for (const ev of ['pointerover', 'pointerdown', 'focusin']) {
    $('#expiryBar').addEventListener(ev, e => { const chip = e.target.closest('[data-exp]'); if (chip) warm(S.und, chip.dataset.exp); }, { passive: true });
  }
  $('#expiryBar').addEventListener('keydown', e => {
    if (!e.target.matches('[role="tab"]')) return;
    const tabs = Array.from($('#expiryBar').querySelectorAll('[role="tab"]')), i = tabs.indexOf(e.target);
    let j = null;
    if (e.key === 'ArrowRight') j = Math.min(tabs.length - 1, i + 1);
    else if (e.key === 'ArrowLeft') j = Math.max(0, i - 1);
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = tabs.length - 1;
    if (j == null) return;
    e.preventDefault();
    tabs[j].focus();
    handlers.expiry(tabs[j].dataset.exp);
  });
  $('#chainNotice').addEventListener('click', e => {
    if (e.target.closest('[data-dismiss-roll]')) { S.rollNotice = null; renderNotices(); }
    if (e.target.closest('[data-retry]')) handlers.retry();
  });
}

const liveExpiries = () => (S.expiries[S.und] || []).filter(e => e.ts > serverNow());

// ------------------------------------------------------------------ expiry bar
let barKey = '', shownExp = '';
export function renderExpiryBar() {
  const list = liveExpiries(), dk = curDesk(), year = new Date(serverNow()).getUTCFullYear();
  const bar = $('#expiryBar'), key = [S.und, S.active[S.und], year, ...list.map(e => e.code + e.kind + (e.shifted_from || ''))].join('|');
  if (key === barKey && list.length) { updateCountdown(); return; }      // same dates: leave scroll and focus alone
  barKey = key;
  const focused = document.activeElement && bar.contains(document.activeElement) ? document.activeElement.dataset.exp : null;
  if (!list.length) {
    bar.innerHTML = `<div class="exp-strip"><span class="skel exp-skel"></span></div>`;
    return;
  }
  const KIND = { weekly: ['W', 'Weekly'], monthly: ['M', 'Monthly'], daily: ['D', 'Daily'] };
  const a = expiryInfo(S.und, S.active[S.und]);
  bar.innerHTML = `
    <div class="exp-strip" role="tablist" aria-label="Expiry dates">
      ${list.map(e => {
        const on = e.code === S.active[S.und], k = KIND[e.kind] || ['', ''];
        const sh = e.shifted_from ? `Moved from ${weekday(e.shifted_from)} ${shortDate(e.shifted_from, year)} for an exchange holiday` : '';
        return `<button type="button" role="tab" class="exp-chip" data-exp="${e.code}" aria-selected="${on}" tabindex="${on ? 0 : -1}"
          title="${esc(expiryLong(e.ts, dk))} · ${k[1]}${sh ? ' · ' + esc(sh) : ''}">
          ${esc(shortDate(e.code, year))}<span class="k" aria-hidden="true">${k[0]}</span><span class="sr-only">${k[1]}${sh ? ', ' + esc(sh) : ''}</span>
          ${sh ? '<span class="sh" aria-hidden="true">Shifted</span>' : ''}</button>`;
      }).join('')}
    </div>
    <div class="exp-meta">
      ${a ? `<span>Expires <b>${esc(expiryLong(a.ts, dk))}</b><span class="tz-full faint"> · ${dk === 'IN' ? 'cutoff set by NSE/BSE' : cutoff(a.code, dk).split(' (')[0]}</span></span>
      <span class="countdown" id="expCountdown" role="timer" aria-label="Time to expiry">${icon('clock', 'ic-sm')}<span></span></span>` : ''}
      ${list.findIndex(x => x.code === S.active[S.und]) < list.length - 1
        ? `<button type="button" class="btn btn-quiet btn-sm" data-next-exp>Next expiry${icon('arrow-right', 'ic-sm')}</button>` : ''}
    </div>`;
  updateCountdown();
  if (focused) { const el = bar.querySelector(`[data-exp="${focused}"]`); if (el) el.focus({ preventScroll: true }); }
  const act = bar.querySelector('[aria-selected="true"]');
  if (act && shownExp !== S.und + S.active[S.und]) act.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  shownExp = S.und + S.active[S.und];
}

export function updateCountdown() {
  const el = $('#expCountdown');
  const a = expiryInfo(S.und, S.active[S.und]);
  if (!el || !a) return;
  const left = a.ts - serverNow();
  el.querySelector('span').textContent = countdown(left);
  el.classList.toggle('soon', left < 3600e3);
}

// ------------------------------------------------------------------ notices above the chain
export function renderNotices() {
  const box = $('#chainNotice'), u = S.und, dk = curDesk();
  const ch = getChain(u, S.active[u]);
  const st = feedStatus(u);
  const items = [];
  const r = S.rollNotice;
  if (r && r.u === u) {
    items.push(`<div class="notice">${icon('hourglass')}<span class="grow">The <b>${esc(shortDate(r.from))}</b> expiry closed at ${cutoff(r.from, dk, u)}, so it can no longer be traded. Now showing <b>${esc(r.to ? shortDate(r.to) : r.toLabel)}</b>. Positions on the closed expiry settle automatically at intrinsic value.</span>
      <button type="button" class="btn btn-quiet btn-sm" data-dismiss-roll>Dismiss</button></div>`);
  }
  const a = expiryInfo(u, S.active[u]);
  if (a && a.shifted_from) {
    items.push(`<div class="notice info">${icon('info')}<span class="grow">This expiry was moved from ${esc(weekday(a.shifted_from))} ${esc(shortDate(a.shifted_from))} to ${esc(weekday(a.code))} ${esc(shortDate(a.code))} because of an exchange holiday.</span></div>`);
  }
  if (ch && st.err) {
    items.push(`<div class="notice">${icon('alert')}<span class="grow">Couldn't refresh ${esc(u)}: ${esc(st.err.msg)} Showing data from ${esc(timeIn(ch.data_time || ch.server_time, dk, true))}. Retrying every ${pace() / 1000} s.</span>
      <button type="button" class="btn btn-secondary btn-sm" data-retry>${icon('refresh', 'ic-sm')}Retry now</button></div>`);
  } else if (ch && ch.stale) {
    items.push(`<div class="notice">${icon('alert')}<span class="grow">${esc(ch.source.split(' (')[0])} is not answering right now. These are the last prices received, from ${esc(timeIn(ch.data_time, dk, true))}. Paper Desk keeps asking.</span></div>`);
  }
  for (const n of (ch && ch.notes) || []) items.push(`<div class="notice info">${icon('info')}<span class="grow">${esc(n)}</span></div>`);
  box.hidden = !items.length;
  box.innerHTML = items.join('');
}

// ------------------------------------------------------------------ what the user has at each strike
/** Contracts of this expiry that are in the ticket (leg), held or on order: Map `${strike}|${C or P}` ->
 *  { leg: signed lots, held: signed lots, order: signed lots }. */
export function marks(u, exp, lot) {
  const out = new Map(), st = S.pf[curDesk()];
  const add = (x, what, lots) => {
    if (x.u !== u || x.exp !== exp || x.c === 'F') return;
    const k = `${+x.K}|${x.c}`, m = out.get(k) || { leg: 0, held: 0, order: 0 };
    m[what] += lots;
    out.set(k, m);
  };
  for (const l of S.basket) add(l, 'leg', l.s * l.lots);
  for (const p of st ? st.pos : []) add(p, 'held', p.q / lot);
  for (const o of st ? st.pendingOrders : []) add(o, 'order', o.q / lot);
  return out;
}
const lotsText = n => `${num(Math.abs(n), 'IN', 2, 0)} lot${Math.abs(n) === 1 ? '' : 's'}`;
/** The same in words, for the tooltip and for screen readers. */
export function markWords(m) {
  const say = (n, plus, minus) => (n ? `${n > 0 ? plus : minus} ${lotsText(n)}` : '');
  return [say(m.leg, 'Buying', 'Selling'), say(m.held, 'You hold', 'You are short'), say(m.order, 'Order to buy', 'Order to sell')].filter(Boolean).join('. ');
}
const pill = (cls, text) => `<span class="mk ${cls}">${text}</span>`;
function markTags(m) {
  const n = v => num(Math.abs(v), 'IN', 2, 0);
  const word = m.leg > 0 ? 'BUY' : 'SELL';
  return (m.leg ? pill(m.leg > 0 ? 'buy' : 'sell', `${narrow.matches ? word[0] : word} ${n(m.leg)}`) : '')
    + (m.held ? pill(`own ${m.held > 0 ? 'long' : 'short'}`, `${m.held > 0 ? '+' : '−'}${n(m.held)}`) : '')
    + (m.order ? pill('wait', `${m.order > 0 ? '+' : '−'}${n(m.order)}…`) : '');
}

/** Colour the cells and put the tags next to the strike. Only touches the page when something has changed. */
function paintMarks(ch) {
  const m = marks(S.und, ch.expiry, ch.lot), key = built.key + narrow.matches + JSON.stringify([...m]);
  if (key === built.painted) return;
  built.painted = key;
  for (const [k, ref] of built.refs) {
    for (const side of ['C', 'P']) {
      const x = m.get(`${+k}|${side}`), tone = x ? x.leg > 0 ? 'buying' : x.leg < 0 ? 'selling' : x.held > 0 ? 'holding long' : x.held < 0 ? 'holding short' : 'waiting' : '';
      for (const td of [...Object.values(ref[side]), ref.act[side]]) td.dataset.mark = tone;
      const tag = ref.tag[side], html = x ? markTags(x) : '', words = x ? markWords(x) : '';
      if (tag.innerHTML !== html) tag.innerHTML = html;
      tag.title = words;
      for (const b of ref.act[side].querySelectorAll('button')) b.setAttribute('aria-pressed', String(!!x && Math.sign(x.leg) === +b.dataset.s));
    }
  }
}

// ------------------------------------------------------------------ chain table
/** The strikes around the price, and any other strike the user has something at. */
function visible(ch) {
  const i = Math.max(0, ch.rows.findIndex(r => r.k === ch.atm_strike)), a = Math.max(0, i - nSide), z = i + nSide;
  const m = marks(S.und, ch.expiry, ch.lot);
  return ch.rows.filter((r, n) => (n >= a && n <= z) || m.has(`${+r.k}|C`) || m.has(`${+r.k}|P`));
}
function columns(ch) {
  const has = k => ch.rows.some(r => C[k].get(r.C) != null || C[k].get(r.P) != null);
  const call = (greeks ? GREEK_COLS : QUOTE_COLS).filter(k => has(k) && !(narrow.matches && C[k].opt));
  const put = greeks ? [...call].reverse() : ['mark', 'bid', 'ask', 'iv', 'chg', 'vol', 'oi'].filter(k => call.includes(k));
  const has2 = (f, v) => ch.rows.some(r => [r.C, r.P].some(q => q.src && q.src[f] === v));
  const mixed = f => has2(f, 'model') && (has2(f, 'exchange') || has2(f, 'price'));
  return { call, put, mixed: { mark: ch.feed !== 'model' && has2('mark', 'model'), iv: mixed('iv'), greeks: mixed('greeks') } };
}
const spotIndex = (rows, S0) => { let i = 0; while (i < rows.length && rows[i].k < S0) i++; return i; };

export function renderChain() {
  const u = S.und, ch = getChain(u, S.active[u]), table = $('#chain'), dk = curDesk();
  const lot = ch ? ch.lot : (S.inst[u] && S.inst[u].lot);
  $('#chainSub').textContent = S.inst[u] ? `${u} · lot ${lot}` : '';
  if (showOi && (ch || !S.chainErr[u])) {
    $('#chainWrap').hidden = true; $('#oiView').hidden = false;
    drawPanel(ch);
    return;
  }
  $('#chainWrap').hidden = false;                // also in the OI view when the chain failed: it holds the retry
  $('#oiView').hidden = true;
  if (!ch) {
    built = { key: '', refs: new Map(), cols: null, painted: '' };
    const err = S.chainErr[u];
    table.innerHTML = err
      ? `<tbody><tr><td class="chain-state"><p><b>Couldn't load the ${esc(u)} option chain.</b></p><p>${esc(err.msg)}</p>
         <button type="button" class="btn btn-secondary btn-sm mt-s" data-retry-chain>${icon('refresh', 'ic-sm')}Try again</button></td></tr></tbody>`
      : `<tbody>${Array.from({ length: 11 }, () => `<tr class="chain-skel"><td><span class="skel"></span></td><td><span class="skel"></span></td><td><span class="skel"></span></td><td><span class="skel"></span></td></tr>`).join('')}</tbody>`;
    const rb = table.querySelector('[data-retry-chain]');
    if (rb) rb.addEventListener('click', () => handlers.retry());
    setHtml($('#chainFoot'), '');
    return;
  }
  const rows = visible(ch), cols = columns(ch), si = spotIndex(rows, ch.spot);
  const key = [u, ch.expiry, rows.map(r => r.k).join(','), cols.call.join(','), greeks, si, ch.atm_strike].join('|');
  if (key === built.key) { updateChain(); return; }
  const refs = new Map();
  const head = k => `<th scope="col" class="${C[k].opt ? 'opt-col' : ''}" title="${esc(C[k].t)}">${C[k].h}</th>`;
  const sideCells = (r, side, list) => list.map(k => `<td class="${C[k].cls || ''} ${C[k].opt ? 'opt-col' : ''} ${side === 'P' ? 'puts-side' : ''}" data-col="${k}" data-side="${side}" data-k="${r.k}"></td>`).join('');
  const bs = (r, c) => `<td class="act"><span class="bs">
      <button type="button" class="b" data-k="${r.k}" data-c="${c}" data-s="1" aria-pressed="false" aria-label="Buy ${strike(r.k)} ${cpLabel(c)}">B</button>
      <button type="button" class="s" data-k="${r.k}" data-c="${c}" data-s="-1" aria-pressed="false" aria-label="Sell ${strike(r.k)} ${cpLabel(c)}">S</button></span></td>`;
  const total = cols.call.length + cols.put.length + 3;
  let body = '';
  rows.forEach((r, i) => {
    if (i === si) body += `<tr class="spot-row" aria-hidden="true"><td colspan="${total}"><div class="spot-line"><span>Spot ${esc(px(ch.spot, dk))}</span></div></td></tr>`;
    const atm = r.k === ch.atm_strike;
    body += `<tr data-row="${r.k}" class="${atm ? 'atm' : ''}">${sideCells(r, 'C', cols.call)}${bs(r, 'C')}
      <th scope="row" class="k"><div class="kw"><span class="mks c"></span><span>${strike(r.k)}${atm ? '<span class="atm-tag">ATM</span>' : ''}</span><span class="mks p"></span></div></th>
      ${bs(r, 'P')}${sideCells(r, 'P', cols.put)}</tr>`;
  });
  if (si === rows.length) body += `<tr class="spot-row" aria-hidden="true"><td colspan="${total}"><div class="spot-line"><span>Spot ${esc(px(ch.spot, dk))}</span></div></td></tr>`;
  table.innerHTML = `<caption class="sr-only">${esc(u)} options expiring ${esc(expiryLong(ch.expiry_ts, dk))}. Calls on the left, puts on the right, strike in the middle. Spot ${esc(px(ch.spot, dk))}. Shaded cells are in the money.</caption>
    <thead><tr><th colspan="${cols.call.length + 1}" class="side-h calls" scope="colgroup">Calls</th><th class="k" rowspan="2" scope="col">Strike</th><th colspan="${cols.put.length + 1}" class="side-h puts" scope="colgroup">Puts</th></tr>
    <tr>${cols.call.map(head).join('')}<th scope="col"><span class="sr-only">Trade call</span></th><th scope="col"><span class="sr-only">Trade put</span></th>${cols.put.map(head).join('')}</tr></thead>
    <tbody>${body}</tbody>`;
  table.querySelectorAll('td[data-col]').forEach(td => {
    const k = +td.dataset.k;
    if (!refs.has(k)) refs.set(k, { C: {}, P: {}, act: {}, tag: {} });
    refs.get(k)[td.dataset.side][td.dataset.col] = td;
    const itm = td.dataset.side === 'C' ? k < ch.spot : k > ch.spot;
    if (itm) td.classList.add('itm');
  });
  table.querySelectorAll('tr[data-row]').forEach(tr => {
    const k = +tr.dataset.row;
    const ref = refs.get(k);
    tr.querySelectorAll('td.act').forEach((td, i) => { if ((i === 0 ? k < ch.spot : k > ch.spot)) td.classList.add('itm'); ref.act[i ? 'P' : 'C'] = td; });
    ref.tag = { C: tr.querySelector('.mks.c'), P: tr.querySelector('.mks.p') };
  });
  built = { key, refs, cols, painted: '' };
  updateChain();
  const ck = `${u}|${ch.expiry}|${nSide}`;
  if (centeredFor !== ck) { centeredFor = ck; requestAnimationFrame(() => centerAtm(false)); }
}

export function updateChain() {
  const u = S.und, ch = getChain(u, S.active[u]);
  if (showOi || !ch || !built.cols) return renderChain();
  const rows = visible(ch), si = spotIndex(rows, ch.spot);
  const key = [u, ch.expiry, rows.map(r => r.k).join(','), built.cols.call.join(','), greeks, si, ch.atm_strike].join('|');
  if (key !== built.key) return renderChain();
  const dk = curDesk(), mixed = columns(ch).mixed, spot = `Spot ${px(ch.spot, dk)}`, line = $('#chain .spot-line span');
  built.cols.mixed = mixed;
  if (line && line.textContent !== spot) {
    line.textContent = spot;
    const cap = $('#chain caption');
    if (cap) cap.textContent = cap.textContent.replace(/Spot [\d.,]+\d/, spot);
  }
  for (const r of rows) {
    const ref = built.refs.get(r.k);
    if (!ref) continue;
    for (const side of ['C', 'P']) {
      const q = r[side];
      for (const [col, td] of Object.entries(ref[side])) {
        const def = C[col], v = def.get(q);
        if (def.btn) {
          const label = `${def.btn > 0 ? 'Buy' : 'Sell'} ${strike(r.k)} ${cpLabel(side)} at ${col} ${px(v, dk)}`;
          if (v == null) { if (td.textContent !== '—') td.innerHTML = '<span class="faint">—</span>'; continue; }
          let b = td.firstElementChild;
          if (!b || b.tagName !== 'BUTTON') {
            td.innerHTML = `<button type="button" class="qbtn ${col}" data-k="${r.k}" data-c="${side}" data-s="${def.btn}"></button>`;
            b = td.firstElementChild;
          }
          b.textContent = px(v, dk);
          b.setAttribute('aria-label', label);
          continue;
        }
        const text = v == null ? '—' : def.f ? def.f(v) : px(v, dk);
        if (td.textContent !== text) td.textContent = text;
        if (def.tone) td.className = `${v > 0 ? 'pos' : v < 0 ? 'neg' : ''} ${def.opt ? 'opt-col' : ''} ${side === 'P' ? 'puts-side' : ''} ${td.classList.contains('itm') ? 'itm' : ''}`.trim();
        const isModel = def.src && q.src && q.src[def.src] === 'model' && mixed[def.src === 'mark' ? 'mark' : def.src];
        td.classList.toggle('model-val', !!isModel);
        if (isModel) td.title = 'Black-Scholes estimate (no exchange value for this contract)';
        else if (td.title) td.removeAttribute('title');
      }
    }
  }
  paintMarks(ch);
  renderFoot(ch, built.cols);
}

function renderFoot(ch, cols) {
  const dk = curDesk(), how = ch.methods || {};
  const parts = [
    `<span><b>Marks:</b> ${esc(how.mark || ch.source)}</span>`,
    `<span><b>IV:</b> ${esc(how.iv || '')}</span>`,
    `<span><b>Greeks:</b> ${esc(how.greeks || '')} · Θ per day, ν per vol point</span>`,
    `<span><span class="legend-swatch" aria-hidden="true"></span>In the money</span>`,
  ];
  const m = [...marks(S.und, ch.expiry, ch.lot).values()];
  if (m.some(x => x.leg)) parts.push(`<span>${pill('buy', 'BUY')} ${pill('sell', 'SELL')} in your ticket, with the number of lots</span>`);
  if (m.some(x => x.held)) parts.push(`<span>${pill('own long', '+1')} ${pill('own short', '−1')} lots you hold or are short</span>`);
  if (m.some(x => x.order)) parts.push(`<span>${pill('wait', '+1…')} waiting order</span>`);
  if (cols.mixed.mark || cols.mixed.iv || cols.mixed.greeks) parts.push('<span><span class="model-val">Italic</span> = Black-Scholes estimate</span>');
  parts.push(`<span><b>Data as of</b> ${esc(timeIn(ch.data_time || ch.server_time, dk, true))}${S.replay ? '' : ` · refreshed ${refreshText()}`}</span>`);
  setHtml($('#chainFoot'), parts.join(''));
}

export function centerAtm(smooth) {
  const wrap = $('#chainWrap'), row = wrap.querySelector('tr.atm');
  if (!row) return;
  const top = row.offsetTop - wrap.clientHeight / 2 + row.offsetHeight / 2;
  wrap.scrollTo({ top: Math.max(0, top), behavior: smooth ? motion() : 'auto' });
  // centre the strike column horizontally. The column is sticky, so its offsetLeft reports the
  // pinned position; measure its natural position from the widths of the cells before it.
  const k = row.querySelector('th.k');
  if (k && wrap.scrollWidth > wrap.clientWidth) {
    let x = 0;
    for (const cell of row.children) { if (cell === k) break; x += cell.offsetWidth; }
    wrap.scrollLeft = Math.max(0, x - (wrap.clientWidth - k.offsetWidth) / 2);
    wrap.classList.add('scroll-hint');
  } else wrap.classList.remove('scroll-hint');
}

export const DESK_TZ = dk => DESKS[dk].tzLabel;
