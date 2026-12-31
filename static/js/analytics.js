// Analytics view. Closed-trade performance comes from the journal; mark-to-market equity from
// snapshots recorded while the desk is open; scenarios reprice actual open positions.
import { S } from './state.js';
import { serverNow } from './api.js';
import { analyzePayoff, bs, intr, quote, atmIv, priceInfo, carryOf, seenAt, RATE, YEAR_MS } from './pricing.js';
import { lineChart, columnChart, barChart, payoffChart } from './charts.js';
import { classify, KIND_NAMES } from './journal.js';
import { renderCoach } from './coach.js';
import { $, esc, money, px, pct, tone, duration, DESKS, contract, localDate, keepFocus } from './util.js';

let range = 'All';
let scenU = null;
const RANGES = ['1W', '1M', '3M', 'YTD', 'All'];

function rangeStart(r) {
  const now = serverNow();
  if (r === '1W') return now - 7 * 864e5;
  if (r === '1M') return now - 30 * 864e5;
  if (r === '3M') return now - 91 * 864e5;
  if (r === 'YTD') return Date.UTC(new Date(now).getUTCFullYear(), 0, 1);
  return -Infinity;
}

export function renderAnalytics() { keepFocus($('#view-analytics'), draw); }
function draw() {
  const root = $('#view-analytics'), dk = S.viewDesk;
  root.innerHTML = `
    <div class="view-head"><div><h1 id="h-analytics" tabindex="-1">Analytics</h1>
      <p>How your paper trading is going on the ${DESKS[dk].name}. All amounts in ${DESKS[dk].code}.</p></div>
      <div class="view-tools">
        <div class="seg" role="group" aria-label="Desk">${['IN', 'GL'].map(d => `<button type="button" data-desk="${d}" aria-pressed="${d === dk}">${DESKS[d].name}</button>`).join('')}</div>
        <div class="seg" role="group" aria-label="Time range">${RANGES.map(r => `<button type="button" data-range="${r}" aria-pressed="${r === range}">${r}</button>`).join('')}</div>
      </div></div>
    <section class="panel" aria-labelledby="anClosedH">
      <div class="panel-head"><h2 id="anClosedH">Closed-trade performance <span class="sub" id="anRangeLbl"></span></h2></div>
      <div class="panel-body" id="anClosed"></div>
    </section>
    <section class="panel section-gap" aria-labelledby="anCoH">
      <div class="panel-head"><h2 id="anCoH">Trade coach</h2></div>
      <div class="panel-body" id="anCoach"></div>
    </section>
    <section class="panel section-gap" aria-labelledby="anEqH">
      <div class="panel-head"><h2 id="anEqH">Mark-to-market equity</h2></div>
      <div class="panel-body" id="anEquity"></div>
    </section>
    <section class="panel section-gap" aria-labelledby="anScH">
      <div class="panel-head"><h2 id="anScH">Scenario analysis <span class="sub">open positions</span></h2><div class="panel-tools" id="anScTools"></div></div>
      <div class="panel-body" id="anScen"></div>
    </section>`;
  root.querySelector('[aria-label="Desk"]').addEventListener('click', e => {
    const b = e.target.closest('[data-desk]'); if (b) { S.viewDesk = b.dataset.desk; scenU = null; renderAnalytics(); }
  });
  root.querySelector('[aria-label="Time range"]').addEventListener('click', e => {
    const b = e.target.closest('[data-range]'); if (b) { range = b.dataset.range; renderAnalytics(); }
  });
  renderClosed();
  renderEquity();
  renderScenarios();
}

// ------------------------------------------------------------------ closed trades
/** Longest run of gains (sign 1) or losses (sign -1). */
export function streak(list, sign) {
  let best = 0, run = 0;
  for (const x of list) { run = x.pl * sign > 0 ? run + 1 : 0; best = Math.max(best, run); }
  return best;
}
function renderClosed() {
  const dk = S.viewDesk, from = rangeStart(range), box = $('#anClosed');
  const all = S.pf[dk].journal.slice().sort((a, b) => a.t1 - b.t1);
  const j = all.filter(x => x.t1 >= from);
  renderCoach($('#anCoach'), j, dk);
  $('#anRangeLbl').textContent = range === 'All' ? 'all time' : range === 'YTD' ? 'year to date' : `last ${range.replace('W', ' week').replace('M', ' month').replace('3 month', '3 months')}`;
  if (!j.length) {
    box.innerHTML = `<div class="empty"><h3>${all.length ? 'No closed trades in this range' : 'No closed trades yet'}</h3>
      <p>${all.length ? 'Choose a longer time range to include older trades.' : 'Close a position, let a stop-loss or target trigger, or hold an option to expiry. Closed and settled trades feed these statistics.'}</p>
      ${all.length ? '' : '<a class="btn btn-secondary" href="#/terminal">Go to the terminal</a>'}</div>`;
    return;
  }
  const wins = j.filter(x => x.pl > 0), losses = j.filter(x => x.pl < 0);
  const gp = wins.reduce((a, x) => a + x.pl, 0), gl = -losses.reduce((a, x) => a + x.pl, 0);
  const net = gp - gl;
  let cum = 0, peak = 0, mdd = 0;
  // start the curve at zero when the earliest trade in range was opened (or at the range start)
  const firstOpen = Math.min(...j.map(x => x.t0 || x.t1));
  const curve = [{ x: Math.max(isFinite(from) ? from : -Infinity, firstOpen - 60e3), y: 0 }], dd = [];
  for (const x of j) {
    cum += x.pl; peak = Math.max(peak, cum); mdd = Math.max(mdd, peak - cum);
    curve.push({ x: x.t1, y: cum });
  }
  let pk = 0;
  for (const p of curve) { pk = Math.max(pk, p.y); dd.push({ x: p.x, y: p.y - pk }); }
  const held = j.filter(x => x.t0 > 0 && x.t1 > x.t0).map(x => x.t1 - x.t0);
  const best = j.reduce((a, x) => (x.pl > a.pl ? x : a), j[0]), worst = j.reduce((a, x) => (x.pl < a.pl ? x : a), j[0]);
  const k = (label, v, sub = '', cls = '', tip = '') => `<div class="kpi"><dt ${tip ? `title="${esc(tip)}"` : ''}>${label}</dt><dd class="${cls}">${v}</dd>${sub ? `<div class="sub">${sub}</div>` : ''}</div>`;
  box.innerHTML = `
    <dl class="kpis">
      ${k('Net realised P&amp;L', money(net, dk, { sign: true }), `${j.length} trade${j.length === 1 ? '' : 's'}`, tone(net))}
      ${k('Win rate', pct(wins.length / j.length * 100, 0, false), `${wins.length} won · ${losses.length} lost`, '', 'Share of closed trades with a positive P&L')}
      ${k('Profit factor', gl > 0 ? (gp / gl).toFixed(2) : gp > 0 ? '∞' : '—', 'Gross profit ÷ gross loss')}
      ${k('Expectancy', money(net / j.length, dk, { sign: true }), 'Average P&amp;L per trade', tone(net))}
      ${k('Average win / loss', `${wins.length ? money(gp / wins.length, dk) : '—'} / ${losses.length ? money(gl / losses.length, dk) : '—'}`)}
      ${k('Reward to risk', wins.length && losses.length ? ((gp / wins.length) / (gl / losses.length)).toFixed(2) : wins.length ? '∞' : '—', 'Average win ÷ average loss')}
      ${k('Best / worst', `<span class="${tone(best.pl)}">${money(best.pl, dk, { sign: true })}</span> / <span class="${tone(worst.pl)}">${money(worst.pl, dk, { sign: true })}</span>`, `${esc(contract(best))} / ${esc(contract(worst))}`)}
      ${k('Max drawdown', money(-mdd, dk), 'Largest fall in cumulative realised P&amp;L', mdd > 0 ? 'neg' : '')}
      ${k('Charges', money(j.reduce((a, x) => a + (x.fee || 0), 0), dk), 'Already taken off every figure here')}
      ${k('Longest streaks', `${streak(j, 1)} won / ${streak(j, -1)} lost`, 'In a row')}
      ${k('Average holding time', held.length ? duration(held.reduce((a, b) => a + b, 0) / held.length) : '—')}
    </dl>
    <div class="grid-2 section-gap">
      <div><h3 class="eyebrow">Cumulative realised P&amp;L</h3><p class="chart-cap">Running total of closed and settled trades in this range. The shaded red series is the drawdown from the previous peak.</p>
        <div class="chart-box" id="anCum"></div><div class="chart-readout" id="anCumRead"></div></div>
      <div><h3 class="eyebrow">P&amp;L per trade</h3><p class="chart-cap">Each column is one closed trade, oldest on the left${j.length > 80 ? ' (most recent 80 shown)' : ''}. Hover for details.</p>
        <div class="chart-box" id="anPer"></div></div>
    </div>
    <div class="grid-2 section-gap">
      <div><h3 class="eyebrow">Realised P&amp;L by instrument</h3><p class="chart-cap">Net result per underlying in this range.</p><div class="chart-box" id="anByU"></div></div>
      <div><h3 class="eyebrow">How trades ended</h3><p class="chart-cap">Net P&amp;L by exit type; the number of trades is in brackets.</p><div class="chart-box" id="anByK"></div></div>
    </div>`;
  const fmt = v => money(v, dk, { sign: true });
  lineChart($('#anCum'), {
    series: [{ name: 'Cumulative P&L', points: curve, color: 'var(--c1)', step: true, width: 2 },
      { name: 'Drawdown', points: dd, color: 'var(--neg)', area: true, step: true, width: 1 }],
    xType: 'time', yFmt: fmt, height: 210, readout: $('#anCumRead'),
    ariaLabel: `Cumulative realised P&L ending at ${fmt(net)}, maximum drawdown ${money(mdd, dk)}.`,
  });
  const last = j.slice(-80);
  columnChart($('#anPer'), {
    cols: last.map(x => ({ label: `${contract(x)} closed ${localDate(x.t1)}`, value: x.pl })), fmt, height: 210,
    ariaLabel: `P&L of the last ${last.length} trades: ${last.filter(x => x.pl > 0).length} gains and ${last.filter(x => x.pl < 0).length} losses.`,
  });
  const byU = new Map();
  for (const x of j) byU.set(x.u, (byU.get(x.u) || 0) + x.pl);
  const uBars = [...byU.entries()].sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, 10).map(([label, value]) => ({ label, value }));
  barChart($('#anByU'), { bars: uBars, fmt, ariaLabel: 'Realised P&L by underlying' });
  const byK = new Map();
  for (const x of j) { const kk = classify(x); const e = byK.get(kk) || { n: 0, pl: 0 }; e.n++; e.pl += x.pl; byK.set(kk, e); }
  barChart($('#anByK'), { bars: [...byK.entries()].map(([kk, e]) => ({ label: `${KIND_NAMES[kk]} (${e.n})`, value: e.pl })), fmt, ariaLabel: 'Realised P&L by exit type' });
}

// ------------------------------------------------------------------ equity snapshots
export function renderEquity() {
  if (!$('#anEquity')) return;
  const dk = S.viewDesk, from = rangeStart(range), box = $('#anEquity');
  const all = S.pf[dk].equity || [], pts = all.filter(p => p.t >= from);
  if (pts.length < 2) {
    box.innerHTML = `<div class="empty"><h3>Equity history is still building</h3>
      <p>Equity (cash plus open positions at mark) is recorded by the server every 5 minutes while you hold positions and the market is open, and after each trade. ${all.length ? `${all.length} snapshot${all.length === 1 ? '' : 's'} so far${range !== 'All' ? '; try the All range' : ''}.` : 'No snapshots yet on this desk.'}</p></div>`;
    return;
  }
  const first = pts[0], lastP = pts[pts.length - 1];
  box.innerHTML = `<p class="chart-cap">Equity (cash plus open positions at mark) from ${pts.length} snapshots recorded by the server (${esc(localDate(first.t))} to ${esc(localDate(lastP.t))}). Periods without live prices are not filled in.</p>
    <div class="chart-box" id="anEqChart"></div><div class="chart-readout" id="anEqRead"></div>`;
  lineChart($('#anEqChart'), {
    series: [{ name: 'Equity', points: pts.map(p => ({ x: p.t, y: p.eq })), color: 'var(--c1)', width: 2, area: true }],
    xType: 'time', zero: false, height: 220, yFmt: v => money(v, dk), readout: $('#anEqRead'), minSpan: Math.abs(lastP.eq) * 0.01,
    ariaLabel: `Equity from ${money(first.eq, dk)} to ${money(lastP.eq, dk)}.`,
  });
}

// ------------------------------------------------------------------ scenarios on open positions
function renderScenarios() {
  const dk = S.viewDesk, s = S.pf[dk], box = $('#anScen'), tools = $('#anScTools');
  const now = serverNow();
  const unds = [...new Set(s.pos.filter(p => p.c === 'F' || p.expTs > now).map(p => p.u))];
  if (!unds.length) {
    tools.innerHTML = '';
    box.innerHTML = '<div class="empty"><h3>No open positions to stress</h3><p>Open a position to see how its value changes if the underlying moves or implied volatility shifts.</p></div>';
    return;
  }
  if (!unds.includes(scenU)) scenU = unds.includes(S.und) ? S.und : unds[0];
  tools.innerHTML = `<label class="sr-only" for="anScU">Underlying</label><select class="select sm auto" id="anScU">${unds.map(u => `<option ${u === scenU ? 'selected' : ''}>${esc(u)}</option>`).join('')}</select>`;
  $('#anScU').addEventListener('change', e => { scenU = e.target.value; renderScenarios(); });
  const u = scenU, S0 = S.spot[u];
  const ps = s.pos.filter(p => p.u === u && (p.c === 'F' || p.expTs > now));
  if (!S0) { box.innerHTML = '<div class="empty"><p>Waiting for a price for ' + esc(u) + '…</p></div>'; return; }
  const r = RATE[dk];
  const legs = ps.map(p => {
    const q = quote(p.u, p.K, p.c, p.exp), info = priceInfo(p.u, p.K, p.c, p.exp, p.expTs);
    return { p, c: p.c, K: p.K, q: p.q, e: p.e, expTs: p.expTs, iv: q && q.iv ? q.iv / 100 : atmIv(p.u, p.exp), carry: carryOf(p.u, p.exp), mark: info ? info.v : p.e };
  });
  const horizon = legs.some(l => l.c !== 'F') ? Math.min(...legs.filter(l => l.c !== 'F').map(l => l.expTs)) : null;
  // "Now" columns compare model with model, so no move and no volatility change is exactly zero; the
  // expiry column compares the payoff with today's market price
  const worth = (l, x, T, iv) => bs(seenAt(x, l.carry, T), l.K, l.c, T, Math.max(0.01, iv), r).price;
  const now0 = new Map(legs.filter(l => l.c !== 'F').map(l => [l, worth(l, S0, (l.expTs - now) / YEAR_MS, l.iv)]));
  const valueAt = (x, ivShift, atHorizon) => legs.reduce((a, l) => {
    if (l.c === 'F') return a + l.q * (x - S0);
    let v;
    if (atHorizon && l.expTs <= horizon + 1000) v = intr(x, l.K, l.c);
    else {
      const T = ((atHorizon ? l.expTs - horizon : l.expTs - now)) / YEAR_MS;
      v = worth(l, x, T, l.iv + ivShift);
    }
    return a + l.q * (v - (atHorizon ? l.mark : now0.get(l)));
  }, 0);
  const crypto = S.inst[u] && S.inst[u].kind === 'crypto';
  const moves = crypto ? [-20, -10, -5, -2, 0, 2, 5, 10, 20] : [-10, -5, -2, -1, 0, 1, 2, 5, 10];
  const cell = v => `<td class="${tone(v)}">${money(v, dk, { sign: true })}</td>`;
  const hz = horizon ? new Date(horizon) : null;
  box.innerHTML = `<p class="chart-cap">Change in value of your ${ps.length} open ${esc(u)} position${ps.length === 1 ? '' : 's'} from current marks if ${esc(u)} moved instantly.
    “Now” columns reprice with Black-Scholes at each contract's current implied volatility, shifted by the amount shown; perpetuals move one-for-one. Charges to close are not included.
    ${hz ? `“At nearest expiry” values contracts expiring ${esc(localDate(horizon))} at intrinsic value and later ones with Black-Scholes.` : ''}</p>
    <div class="ws-body free"><table class="tbl scen-tbl"><thead><tr><th class="l" scope="col">${esc(u)} move</th><th scope="col">Level</th>
      <th scope="col">Now, IV −5 pts</th><th scope="col" class="base">Now, IV unchanged</th><th scope="col">Now, IV +5 pts</th>${hz ? '<th scope="col">At nearest expiry</th>' : ''}</tr></thead><tbody>
      ${moves.map(m => { const x = S0 * (1 + m / 100); return `<tr><td class="l ${m === 0 ? 'zero' : ''}">${m === 0 ? 'No move' : pct(m, 0)}</td><td>${px(x, dk)}</td>${cell(valueAt(x, -0.05))}${cell(valueAt(x, 0))}${cell(valueAt(x, 0.05))}${hz ? cell(valueAt(x, 0, true)) : ''}</tr>`; }).join('')}
    </tbody></table></div>
    ${legs.some(l => l.c !== 'F') ? `<div class="section-gap"><h3 class="eyebrow">Combined payoff against entry prices</h3>
      <div class="chart-box" id="anPay"></div><div class="chart-readout" id="anPayRead"></div></div>` : ''}`;
  if (legs.some(l => l.c !== 'F')) {
    const a = analyzePayoff(legs.map(l => ({ c: l.c, K: l.K, q: l.q, e: l.e, expTs: l.expTs, iv: l.iv, carry: l.carry })), S0, dk, ps.reduce((t, p) => t + (p.fee || 0), 0));
    payoffChart($('#anPay'), a, {
      spot: S0, fmtX: x => px(x, dk), fmtY: (v, full) => money(v, dk, { sign: !!full }), readout: $('#anPayRead'), height: 220,
      ariaLabel: `Combined payoff of open ${u} positions.`,
    });
  }
}

export function refreshAnalytics() { if (!$('#anClosed')) return; renderClosed(); renderEquity(); renderScenarios(); }

// what main.js calls on the view on screen
export { renderAnalytics as render, refreshAnalytics as refresh };
