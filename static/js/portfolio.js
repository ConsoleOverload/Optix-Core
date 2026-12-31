// Portfolio view: per-desk balances, open risk and Greek exposure. INR and USD are never summed.
import { S } from './state.js';
import { serverNow } from './api.js';
import { deskMetrics, greeksOf, margin, analyzePayoff, quote, atmIv, carryOf } from './pricing.js';
import { positionsTable, updatePositionCells } from './positions.js';
import { lineChart } from './charts.js';
import { $, esc, icon, money, px, num, pct, tone, sig, DESKS, timeIn, keepFocus, setHtml } from './util.js';

let range = '1W';
let sort = null;
const RANGES = { '1D': 864e5, '1W': 7 * 864e5, '1M': 30 * 864e5, All: Infinity };

let exposureAt = 0;
export function renderPortfolio() { exposureAt = 0; keepFocus($('#view-portfolio'), draw); }
function draw() {
  const root = $('#view-portfolio'), dk = S.viewDesk;
  root.innerHTML = `
    <div class="view-head"><div><h1 id="h-portfolio" tabindex="-1">Portfolio</h1>
      <p>Balances, open risk and Greek exposure for each desk. Each desk keeps its own currency; amounts are never converted or added together.</p></div>
      <div class="view-tools"><span class="faint" id="pfAsOf"></span></div></div>
    <div class="desk-cards" role="group" aria-label="Choose a desk">${['IN', 'GL'].map(deskCard).join('')}</div>
    <dl class="kpis" id="pfKpis"></dl>
    <section class="panel section-gap chart-card" aria-labelledby="pfEqH">
      <div class="panel-head"><h2 id="pfEqH">Equity <span class="sub">${DESKS[dk].name}, at current marks</span></h2>
        <div class="seg" role="group" aria-label="Equity chart range">${Object.keys(RANGES).map(r => `<button type="button" data-range="${r}" aria-pressed="${r === range}">${r}</button>`).join('')}</div></div>
      <div class="panel-body"><p class="chart-cap" id="pfEqCap"></p><div class="chart-box" id="pfEqChart"></div><div class="chart-readout" id="pfEqRead"></div></div>
    </section>
    <section class="panel section-gap" aria-labelledby="pfPosH">
      <div class="panel-head"><h2 id="pfPosH">Open positions <span class="sub" id="pfPosN"></span></h2>
        <a class="btn btn-quiet btn-sm" href="#/terminal">Trade in the terminal${icon('arrow-right', 'ic-sm')}</a></div>
      <div class="ws-body" id="pfPos"></div>
    </section>
    <section class="panel section-gap" aria-labelledby="pfExpH">
      <div class="panel-head"><h2 id="pfExpH">Exposure by underlying</h2></div>
      <div class="ws-body" id="pfExp"></div>
      <p class="foot-note">Greeks are per position and per underlying. Delta notional (Δ × spot) and theta are in ${DESKS[dk].code} and can be added across underlyings;
        gamma and vega cannot, because a 1-point move or a 1-volatility-point change means something different for each underlying.
        Worst case at expiry is measured against your entry prices; margin is a SPAN-like estimate.</p>
    </section>`;
  root.querySelector('.desk-cards').addEventListener('click', e => {
    const b = e.target.closest('[data-desk]');
    if (b) { S.viewDesk = b.dataset.desk; renderPortfolio(); }
  });
  root.querySelector('[aria-label="Equity chart range"]').addEventListener('click', e => {
    const b = e.target.closest('[data-range]');
    if (b) { range = b.dataset.range; renderPortfolio(); }
  });
  $('#pfPos').addEventListener('click', e => {
    const b = e.target.closest('[data-sort]');
    if (b) { sort = sort && sort.key === b.dataset.sort ? { key: sort.key, dir: sort.dir === 'asc' ? 'desc' : 'asc' } : { key: b.dataset.sort, dir: 'desc' }; renderPositions(); }
  });
  renderPositions();
  renderEquity();
  updatePortfolio();
}

function deskCard(dk) {
  const m = deskMetrics(dk), on = dk === S.viewDesk;
  return `<button type="button" class="desk-card" data-desk="${dk}" aria-pressed="${on}">
    <span class="dk">${DESKS[dk].name} · ${DESKS[dk].scope}</span>
    <span class="eq" data-dc-eq="${dk}">${m ? money(m.eq, dk) : '—'}</span>
    <span class="pl ${m ? tone(m.pnl) : ''}" data-dc-pl="${dk}">${m ? money(m.pnl, dk, { sign: true }) + ' · ' + pct(m.ret * 100) : ''}</span>
    <span class="meta" data-dc-meta="${dk}">${m ? `${m.open} open position${m.open === 1 ? '' : 's'} · ${m.orders} pending order${m.orders === 1 ? '' : 's'}` : ''}</span></button>`;
}

function renderPositions() {
  const dk = S.viewDesk, s = S.pf[dk], box = $('#pfPos');
  if (!box) return;
  $('#pfPosN').textContent = s.pos.length ? `${s.pos.length} on the ${DESKS[dk].name}` : '';
  box.innerHTML = positionsTable(s.pos, dk, { full: true, sort,
    emptyHtml: `<div class="empty"><h3>No open positions on the ${DESKS[dk].name}</h3><p>Positions you open in the terminal appear here with their value, P&amp;L and Greeks.</p><a class="btn btn-secondary" href="#/terminal">Go to the terminal</a></div>` });
  updatePositionCells(box, dk);
}

/** Live numbers, refreshed every second while the view is open. */
export function updatePortfolio() {
  const dk = S.viewDesk, m = deskMetrics(dk);
  if (!m || !$('#pfKpis')) return;
  for (const d of ['IN', 'GL']) {
    const x = deskMetrics(d);
    if (!x) continue;
    const eq = document.querySelector(`[data-dc-eq="${d}"]`), pl = document.querySelector(`[data-dc-pl="${d}"]`);
    if (eq) eq.textContent = money(x.eq, d);
    if (pl) { pl.textContent = `${money(x.pnl, d, { sign: true })} · ${pct(x.ret * 100)}`; pl.className = 'pl ' + tone(x.pnl); }
  }
  const k = (label, v, sub = '', cls = '', tip = '') => `<div class="kpi"><dt ${tip ? `title="${esc(tip)}"` : ''}>${label}</dt><dd class="${cls}">${v}</dd>${sub ? `<div class="sub">${sub}</div>` : ''}</div>`;
  setHtml($('#pfKpis'),
    k('Equity', money(m.eq, dk), m.known ? 'Cash plus positions at mark' : 'Some marks still loading', '', 'Cash plus the market value of option positions plus unrealised P&L on perpetuals') +
    k('Cash', money(m.cash, dk), `Starting capital ${money(m.start, dk)}`) +
    k('Margin in use', money(m.margin, dk), 'Estimate (SPAN-like)', '', 'Approximate margin for short options and perpetuals') +
    k('Buying power', money(m.available, dk), 'Cash less margin in use') +
    k('Unrealised P&amp;L', money(m.upl, dk, { sign: true }), `${m.open} open position${m.open === 1 ? '' : 's'}`, tone(m.upl)) +
    k('Realised P&amp;L', money(m.real, dk, { sign: true }), 'Closed and settled trades', tone(m.real)) +
    k('Total return', pct(m.ret * 100), money(m.pnl, dk, { sign: true }) + ' vs starting capital', tone(m.pnl)));
  $('#pfAsOf').textContent = `Valued ${timeIn(serverNow(), dk, true)}`;
  updatePositionCells($('#pfPos'), dk);
  if (Date.now() - exposureAt >= 5000) { exposureAt = Date.now(); renderExposure(); }      // the heavy table: every 5 s is plenty
}

export function renderEquity() {
  if (!$('#pfEqChart')) return;
  const dk = S.viewDesk, pts = (S.pf[dk].equity || []), from = serverNow() - RANGES[range];
  const inRange = pts.filter(p => p.t >= from);
  const cap = $('#pfEqCap'), box = $('#pfEqChart');
  if (inRange.length < 2) {
    box.innerHTML = `<div class="empty"><h3>Not enough equity history ${range === 'All' ? 'yet' : 'in this range'}</h3>
      <p>The server records this desk's equity every 5 minutes while you hold positions and the market is open, and after each trade. ${pts.length ? `${pts.length} snapshot${pts.length === 1 ? '' : 's'} recorded so far; try a longer range.` : 'Check back after some trading.'}</p></div>`;
    cap.textContent = '';
    $('#pfEqRead').textContent = '';
    return;
  }
  cap.textContent = `${inRange.length} snapshots recorded by the server (every 5 minutes and after trades). Gaps mean no positions or no live prices; no values are filled in.`;
  lineChart(box, {
    series: [{ name: 'Equity', points: inRange.map(p => ({ x: p.t, y: p.eq })), color: 'var(--c1)', area: true }],
    xType: 'time', zero: false, height: 200, yFmt: v => money(v, dk), readout: $('#pfEqRead'), minSpan: Math.abs(inRange[inRange.length - 1].eq) * 0.01,
    ariaLabel: `Equity of the ${DESKS[dk].name} over ${range}: from ${money(inRange[0].eq, dk)} to ${money(inRange[inRange.length - 1].eq, dk)}.`,
  });
}

function renderExposure() {
  const dk = S.viewDesk, s = S.pf[dk], box = $('#pfExp');
  if (!box) return;
  const unds = [...new Set(s.pos.map(p => p.u))];
  if (!unds.length) { box.innerHTML = '<div class="empty"><p>No open exposure.</p></div>'; return; }
  let totDn = 0, totTh = 0, complete = true;
  const rows = unds.map(u => {
    const ps = s.pos.filter(p => p.u === u), S0 = S.spot[u];
    let d = 0, g = 0, t = 0, v = 0, ok = true;
    for (const p of ps) {
      const gr = greeksOf(p);
      if (!gr) { ok = false; continue; }
      d += p.q * gr.delta; g += p.q * gr.gamma; t += p.q * gr.theta; v += p.q * gr.vega;
    }
    if (!ok || !S0) complete = false;
    const dn = S0 ? d * S0 : null;
    if (dn != null) totDn += dn;
    totTh += t;
    const legs = ps.map(p => {
      const q = quote(p.u, p.K, p.c, p.exp);
      return { c: p.c, K: p.K, q: p.q, e: p.e, expTs: p.expTs, iv: q && q.iv ? q.iv / 100 : atmIv(p.u, p.exp), carry: carryOf(p.u, p.exp) };
    });
    let worst = '—';
    if (S0 && ps.every(p => p.c === 'F' || p.expTs > serverNow())) {
      const a = analyzePayoff(legs, S0, dk, ps.reduce((x, p) => x + (p.fee || 0), 0));
      worst = a.unlimitedLoss ? '<span class="neg">Unlimited</span>' : `<span class="${tone(a.maxLoss)}">${money(Math.min(0, a.maxLoss), dk, { sign: true })}</span>`;
    }
    return `<tr><td class="l"><b>${esc(u)}</b><span class="sub-line">${ps.length} position${ps.length === 1 ? '' : 's'}</span></td>
      <td>${S0 ? px(S0, dk) : '—'}</td><td>${num(d, dk, 2)}</td><td class="${tone(dn)}">${dn != null ? money(dn, dk, { sign: true }) : '—'}</td>
      <td>${sig(g)}</td><td class="${tone(t)}">${money(t, dk, { sign: true })}</td><td>${money(v, dk, { sign: true })}</td>
      <td>${money(margin(ps), dk)}</td><td>${worst}</td></tr>`;
  }).join('');
  setHtml(box, `<table class="tbl"><thead><tr><th class="l" scope="col">Underlying</th><th scope="col">Spot</th>
      <th scope="col" title="Net delta in units of the underlying">Net Δ (units)</th><th scope="col" title="Delta × spot, in ${DESKS[dk].code}">Δ notional</th>
      <th scope="col" title="Change in delta per 1-point move">Γ per point</th><th scope="col" title="Value change per calendar day">Θ per day</th>
      <th scope="col" title="Value change per 1 point of implied volatility">ν per vol pt</th><th scope="col">Margin (est.)</th>
      <th scope="col" title="Worst P&amp;L at the nearest expiry, against entry prices">Worst case at expiry</th></tr></thead>
    <tbody>${rows}</tbody>
    <tfoot><tr><td class="l">Desk total</td><td></td><td>—</td><td class="${tone(totDn)}">${money(totDn, dk, { sign: true })}</td><td>—</td>
      <td class="${tone(totTh)}">${money(totTh, dk, { sign: true })}</td><td>—</td><td>${money(margin(s.pos), dk)}</td><td></td></tr></tfoot></table>
    ${complete ? '' : '<p class="foot-note">Some prices are still loading; totals will update.</p>'}`);
}

// what main.js calls on the view on screen
export { renderPortfolio as render, renderPortfolio as refresh, updatePortfolio as update };
