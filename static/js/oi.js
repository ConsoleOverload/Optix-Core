// Open interest view of the chain: put-call ratio, max pain and open interest by strike.
// The totals come from the server and cover every listed strike; the chart shows the strikes on screen.
import { S, curDesk, getPref, setPref } from './state.js';
import { pairedColumnChart } from './charts.js';
import { $, esc, compact, pct, px, strike, timeIn } from './util.js';

let show = getPref('oiShow', 'total');   // total | change
let drawn = '';

export function initOi() {
  $('#oiView').addEventListener('click', e => {
    const b = e.target.closest('[data-oi]');
    if (!b) return;
    show = b.dataset.oi; setPref('oiShow', show); drawn = '';
    lastArgs && renderOi(...lastArgs);
    $(`#oiView [data-oi="${show}"]`).focus();
  });
}

/** Where a price sits among the strikes, as a fractional column index. */
export function strikeIndex(ks, x) {
  if (!ks.length || x < ks[0] || x > ks[ks.length - 1]) return -1;
  const i = ks.findIndex(k => k >= x);
  return i === 0 || ks[i] === x ? i : i - 1 + (x - ks[i - 1]) / (ks[i] - ks[i - 1]);
}

let lastArgs = null;
export const forget = () => { drawn = ''; };
export { initOi as init, renderOi as render };
/** ch: chain (or null while loading) ; rows: the strikes chosen in the "strikes shown" box. */
export function renderOi(ch, rows) {
  lastArgs = [ch, rows];
  const box = $('#oiView'), dk = curDesk();
  const key = ch ? JSON.stringify([ch.sym, ch.venue, ch.expiry, ch.spot, ch.oi, show, box.clientWidth, rows.map(r => [r.k, r.C.oi, r.P.oi, r.C.oi_chg, r.P.oi_chg])]) : 'none' + S.und;
  if (key === drawn) {
    const t = $('#oiAsOf');
    if (t && ch) t.textContent = timeIn(ch.data_time || ch.server_time, dk, true);
    return;
  }                     // unchanged: keep the reader's hover and focus
  drawn = key;
  if (!ch || !ch.oi) {
    box.innerHTML = `<div class="empty"><h3>${ch ? 'No open interest for this chain' : 'Loading open interest…'}</h3>${!ch ? ''
      : `<p>${ch.live ? 'The exchange reports no open interest for this expiry yet.' : `${esc(ch.sym)} options are priced by the model here because no free exchange feed covers them, so there is no open interest to show.`}</p>`}</div>`;
    return;
  }
  const o = ch.oi, hasChg = o.calls_chg != null || o.puts_chg != null, change = hasChg && show === 'change';
  const vs = k => `<small>${pct((k / ch.spot - 1) * 100, 1)} from spot</small>`;
  const chg = v => (v == null ? '' : `<small>${v >= 0 ? '+' : '−'}${compact(Math.abs(v))} on the day</small>`);
  const signed = v => (v < 0 ? '−' : '') + compact(Math.abs(v));
  const focus = document.activeElement && document.activeElement.id === 'oiChart';
  box.innerHTML = `
    <dl class="metrics oi-metrics">
      <div><dt title="Total put open interest divided by total call open interest">Put-call ratio</dt><dd>${o.pcr == null ? '—' : o.pcr.toFixed(2)} <small>${o.pcr == null ? '' : o.pcr > 1 ? 'more puts open' : o.pcr < 1 ? 'more calls open' : 'balanced'}</small></dd></div>
      <div><dt title="The strike at which option buyers would receive the least in total at expiry">Max pain</dt><dd>${strike(o.max_pain)} ${vs(o.max_pain)}</dd></div>
      <div><dt title="Strike with the most open calls. Often read as resistance.">Most calls at</dt><dd>${o.top_call == null ? '—' : `${strike(o.top_call)} ${vs(o.top_call)}`}</dd></div>
      <div><dt title="Strike with the most open puts. Often read as support.">Most puts at</dt><dd>${o.top_put == null ? '—' : `${strike(o.top_put)} ${vs(o.top_put)}`}</dd></div>
      <div><dt>Total call OI</dt><dd>${compact(o.calls)} ${chg(o.calls_chg)}</dd></div>
      <div><dt>Total put OI</dt><dd>${compact(o.puts)} ${chg(o.puts_chg)}</dd></div>
    </dl>
    <div class="oi-head"><div class="legend"><span><i class="lg-call"></i>Calls</span><span><i class="lg-put"></i>Puts</span></div>
      ${hasChg ? `<div class="seg" role="group" aria-label="Open interest shown"><button type="button" data-oi="total" aria-pressed="${!change}">Total</button><button type="button" data-oi="change" aria-pressed="${change}">Day change</button></div>` : ''}</div>
    <div class="chart-box" id="oiChart" aria-describedby="oiRead"></div>
    <div class="chart-readout" id="oiRead">Touch, hover or use the arrow keys on the chart to read values.</div>
    <p class="oi-note">Ratio, max pain and totals cover all ${o.strikes} listed strikes of this expiry; the chart shows the ${rows.length} nearest. Open interest is in contracts, from ${esc(ch.venue || 'the exchange')}, as of <span id="oiAsOf">${esc(timeIn(ch.data_time || ch.server_time, dk, true))}</span>. These are common reference points, not forecasts.</p>`;
  const ks = rows.map(r => r.k), f = change ? 'oi_chg' : 'oi';
  pairedColumnChart($('#oiChart'), {
    cols: rows.map(r => ({ label: strike(r.k), a: r.C[f], b: r.P[f] })),
    names: ['calls', 'puts'], colors: ['var(--c4)', 'var(--c1)'], fmt: signed, readout: $('#oiRead'),
    markers: [{ at: strikeIndex(ks, ch.spot), label: `Spot ${px(ch.spot, dk)}`, color: 'var(--brass)' },
      { at: strikeIndex(ks, o.max_pain), label: `Max pain ${strike(o.max_pain)}`, color: 'var(--c3)' }],
    ariaLabel: `${change ? 'Day change in open' : 'Open'} interest by strike for ${ch.sym}. Put-call ratio ${o.pcr ?? 'unknown'}, max pain ${strike(o.max_pain)}.`,
  });
  if (focus) $('#oiChart').focus({ preventScroll: true });
}
