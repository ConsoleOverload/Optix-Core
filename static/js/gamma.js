// Gamma view of the chain: where option dealers' hedging would hold the price or push it (app/gamma.py),
// and what volatility the market asks at each strike and expiry. Loaded and fetched only when opened.
import { S, curDesk } from './state.js';
import { api } from './api.js';
import { pairedColumnChart, lineChart } from './charts.js';
import { strikeIndex } from './oi.js';
import { $, esc, compact, pct, px, shortDate, strike, timeIn, DESKS } from './util.js';

const FRESH = 15000, TERM_FRESH = 120000;
let got = { key: '', at: 0, d: null, err: '' }, term = { sym: '', at: 0, list: null }, busy = false, drawn = '';

export function init() {}
/** The box was used by another view: draw again next time. */
export const forget = () => { drawn = ''; };

/** ch: chain on screen, or null while loading. */
export function render(ch) {
  const box = $('#oiView');
  if (!ch) { drawn = ''; box.innerHTML = '<div class="empty"><h3>Loading…</h3></div>'; return; }
  if (S.replay) { drawn = ''; box.innerHTML = '<div class="empty"><h3>Not available in practice sessions</h3><p>It needs the open interest of every strike, which past sessions do not have.</p></div>'; return; }
  const key = ch.sym + '|' + ch.expiry;
  if (got.key !== key) { got = { key, at: 0, d: null, err: '' }; drawn = ''; box.innerHTML = '<div class="empty"><h3>Working out gamma exposure…</h3></div>'; }
  draw(ch);
  if (busy || Date.now() - got.at < FRESH) return;
  busy = true;
  const q = encodeURIComponent(ch.sym);
  api('GET', `/api/gamma?sym=${q}&expiry=${ch.expiry}`).then(d => { if (got.key === key) got = { key, at: Date.now(), d, err: '' }; }, e => { if (got.key === key) got = { key, at: Date.now(), d: null, err: e.message }; })
    .finally(() => { busy = false; if ($('#oiView').hidden) return; if (got.key === key) draw(ch); else render(ch); });
  if (term.sym !== ch.sym || Date.now() - term.at > TERM_FRESH) {
    term = { sym: ch.sym, at: Date.now(), list: term.sym === ch.sym ? term.list : null };
    api('GET', '/api/term?sym=' + q).then(d => { if (term.sym === d.sym) { term.list = d.term; draw(ch); } }, () => {});
  }
}

/** What the sign of the exposure would mean, in one sentence. */
export function regimeWords(d) {
  const calm = 'their hedging leans against moves: they would sell as the price rises and buy as it falls', wild = 'their hedging adds to moves: they would buy as the price rises and sell as it falls';
  return `If dealers hold the calls and are short the puts, ${d.net >= 0 ? calm : wild}.`;
}

function draw(ch) {
  const box = $('#oiView'), d = got.d, dk = curDesk(), cur = DESKS[dk].cur;
  if (got.err) { box.innerHTML = `<div class="empty"><h3>No gamma exposure for this chain</h3><p>${esc(got.err)}</p></div>`; drawn = ''; return; }
  if (!d || got.key !== `${ch.sym}|${ch.expiry}` || S.und !== d.sym) return;
  const key = JSON.stringify([got.at, term.list, box.clientWidth]);
  if (key === drawn) return;
  drawn = key;
  const near = v => `<small>${pct((v / d.spot - 1) * 100, 1)} from spot</small>`, m = v => (v < 0 ? '−' : '') + cur + (Math.abs(v) >= 1e9 ? `${Math.round(Math.abs(v) / 1e7).toLocaleString('en-IN')} Cr` : compact(Math.abs(v))), t = term.list;
  const inv = t && t.length > 1 && t[0].iv > t[t.length - 1].iv + 0.5;
  box.innerHTML = `
    <p class="plain"><b>${d.net >= 0 ? 'Points to calmer moves.' : 'Points to larger moves.'}</b> ${regimeWords(d)}</p>
    <dl class="metrics oi-metrics">
      <div><dt title="What dealers would have to trade for every 1% the price moves, calls less puts">Net gamma exposure</dt><dd>${m(d.net)} <small>per 1% move</small></dd></div>
      <div><dt title="The price nearest to spot at which the effect would turn round">Flip level</dt><dd>${d.flip == null ? 'None near' : `${px(d.flip, dk)} ${near(d.flip)}`}</dd></div>
      <div><dt title="Strike with the most call gamma: often read as a ceiling">Call wall</dt><dd>${d.call_wall == null ? '—' : `${strike(d.call_wall)} ${near(d.call_wall)}`}</dd></div>
      <div><dt title="Strike with the most put gamma: often read as a floor">Put wall</dt><dd>${d.put_wall == null ? '—' : `${strike(d.put_wall)} ${near(d.put_wall)}`}</dd></div>
      <div><dt title="Implied volatility of the 25-delta put less that of the 25-delta call">Skew (25 delta)</dt><dd>${d.skew ? `${d.skew.gap > 0 ? '+' : d.skew.gap < 0 ? '−' : ''}${Math.abs(d.skew.gap).toFixed(1)} pts <small>${d.skew.gap > 0.5 ? 'puts cost more' : d.skew.gap < -0.5 ? 'calls cost more' : 'even'}</small>` : '—'}</dd></div>
      <div><dt title="At-the-money implied volatility by expiry">Term structure</dt><dd>${t && t.length > 1 ? `${t[0].iv.toFixed(1)}% to ${t[t.length - 1].iv.toFixed(1)}% <small>${inv ? 'near-term stress' : 'usual shape'}</small>` : t ? '—' : '<small>loading…</small>'}</dd></div></dl>
    <div class="oi-head"><div class="legend"><span><i class="lg-call"></i>Calls</span><span><i class="lg-put"></i>Puts (negative)</span></div></div>
    <div class="chart-box" id="gxChart"></div><div class="chart-readout" id="gxRead">Touch, hover or use the arrow keys on the chart to read values.</div>
    <div class="grid-2"><div><h3 class="eyebrow">Volatility by strike</h3><div class="chart-box" id="gxSmile"></div><div class="chart-readout" id="gxSmileRead"></div></div>
      <div><h3 class="eyebrow">Volatility by expiry</h3><div id="gxTerm">${t && t.length ? `<table class="tbl"><tbody>${t.map(e => `<tr><td class="l">${esc(shortDate(e.code))}</td><td>${e.iv.toFixed(1)}%</td></tr>`).join('')}</tbody></table>` : '<p class="faint">Loading…</p>'}</div></div></div>
    <p class="oi-note"><b>An estimate, not a fact.</b> Open interest does not show who holds which side, and in India many option buyers are individuals, so dealers may well be short calls too. Covers this expiry only, from ${esc(d.venue)} open interest as of ${esc(timeIn(d.data_time, dk, true))}.</p>`;
  const at = d.strikes.reduce((b, x, i) => (Math.abs(x.k - d.spot) < Math.abs(d.strikes[b].k - d.spot) ? i : b), 0), show = d.strikes.slice(Math.max(0, at - 20), at + 21), ks = show.map(x => x.k);
  pairedColumnChart($('#gxChart'), { cols: show.map(x => ({ label: strike(x.k), a: x.c, b: x.p })), names: ['calls', 'puts'], colors: ['var(--c4)', 'var(--c1)'], fmt: m, readout: $('#gxRead'),
    markers: [{ at: strikeIndex(ks, d.spot), label: `Spot ${px(d.spot, dk)}`, color: 'var(--brass)' }, ...(d.flip ? [{ at: strikeIndex(ks, d.flip), label: `Flip ${px(d.flip, dk)}`, color: 'var(--c3)' }] : [])],
    ariaLabel: `Gamma exposure by strike for ${d.sym}. Net ${m(d.net)} per 1% move.` });
  lineChart($('#gxSmile'), { series: [{ name: 'Implied volatility', points: d.smile.map(([x, y]) => ({ x, y })), color: 'var(--c3)' }], xType: 'num', zero: false, height: 170, xFmt: v => strike(Math.round(v)), yFmt: v => v.toFixed(1) + '%',
    readout: $('#gxSmileRead'), vmarkers: [{ x: d.spot, label: 'Spot' }], ariaLabel: `Implied volatility by strike for ${d.sym}` });
}
