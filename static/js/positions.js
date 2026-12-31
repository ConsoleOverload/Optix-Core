// Positions / orders tables shared by the terminal workspace and the Portfolio view.
// Rows are keyed by position id: polls update cells in place, so typing a stop-loss is never lost.
import { S, deskOf } from './state.js';
import { serverNow } from './api.js';
import { priceInfo, greeksOf, lotOf, levOf } from './pricing.js';
import { esc, icon, money, px, qty, pct, tone, contract, shortDate, countdown, localDateTime, expiryLong } from './util.js';

const SRC_NOTE = { model: 'Black-Scholes estimate', intrinsic: 'Expired: intrinsic value, settlement pending', spot: 'Spot price (perpetual mark unavailable)' };

export function expPill(x) {
  if (x.c === 'F') return `<span class="pill">Perp${x.lev ? ' · ' + esc(x.lev) + '×' : ''}</span>`;
  const expired = x.expTs && serverNow() >= x.expTs;
  const title = x.expTs ? `Expires ${expiryLong(x.expTs, deskOf(x.u))}` : '';
  return `<span class="pill ${expired ? 'warn' : ''}" title="${esc(title)}">${esc(x.exp ? shortDate(x.exp) : x.expLabel || '')}${expired ? ' · settling' : ''}</span>`;
}

export function sortPositions(list, sort) {
  const out = list.slice();
  if (!sort) return out;
  const dir = sort.dir === 'asc' ? 1 : -1;
  const val = p => {
    if (sort.key === 'contract') return contract(p) + (p.exp || '');
    if (sort.key === 'pl') { const i = priceInfo(p.u, p.K, p.c, p.exp, p.expTs); return i ? (i.v - p.e) * p.q - (p.fee || 0) : 0; }
    if (sort.key === 'expiry') return p.expTs || Infinity;
    return 0;
  };
  return out.sort((a, b) => { const x = val(a), y = val(b); return (x > y ? 1 : x < y ? -1 : 0) * dir; });
}

const sortTh = (key, label, sort, cls = '') => {
  const s = sort && sort.key === key ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none';
  return `<th class="${cls}" aria-sort="${s}" scope="col"><button type="button" class="th-sort" data-sort="${key}">${label}</button></th>`;
};

/** full=true adds value and Greek columns (Portfolio). */
export function positionsTable(list, dk, { full = false, sort = null, emptyHtml = '' } = {}) {
  if (!list.length) return emptyHtml;
  const rows = sortPositions(list, sort).map(p => {
    const long = p.q > 0, id = esc(p.id);
    const lots = p.c === 'F' ? '' : `<span class="sub-line">${qty(Math.abs(p.q) / lotOf(p.u, p.exp), dk)} lot${Math.abs(p.q) / lotOf(p.u, p.exp) === 1 ? '' : 's'}</span>`;
    return `<tr data-pid="${id}">
      <td class="l title"><div class="contract"><b>${esc(contract(p))}</b>${expPill(p)}</div></td>
      <td class="c" data-l="Side"><span class="tag-side ${long ? 'buy' : 'sell'}">${long ? 'BUY' : 'SELL'}</span></td>
      <td data-l="Qty">${qty(p.q, dk)}${lots}</td>
      <td data-l="Avg price">${px(p.e, dk)}</td>
      <td data-l="Mark" data-cell="mark">—</td>
      <td data-l="P&amp;L" data-cell="pl">—</td>
      ${full ? '<td data-l="Value" data-cell="value">—</td><td data-l="Δ units" data-cell="delta">—</td><td data-l="Θ /day" data-cell="theta">—</td><td data-l="Expires in" data-cell="left">—</td>' : `
      <td class="c" data-l="Stop-loss"><label class="sr-only" for="sl-${id}">Stop-loss for ${esc(contract(p))}</label>
        <input class="input sm num" id="sl-${id}" type="number" step="any" min="0" inputmode="decimal" data-level="sl" data-pid="${id}" data-focus="sl-${id}" value="${esc(p.sl)}" ${p.trail ? `title="Trailing: follows the price at a distance of ${esc(p.trail)}"` : ''} placeholder="${long ? 'below' : 'above'}"></td>
      <td class="c" data-l="Target"><label class="sr-only" for="tp-${id}">Target for ${esc(contract(p))}</label>
        <input class="input sm num" id="tp-${id}" type="number" step="any" min="0" inputmode="decimal" data-level="tp" data-pid="${id}" data-focus="tp-${id}" value="${esc(p.tp)}" placeholder="${long ? 'above' : 'below'}"></td>`}
      <td class="act"><button type="button" class="btn btn-secondary btn-sm" data-exit="${id}" aria-label="Exit ${esc(contract(p))}">Exit</button>
        ${full ? '' : `<button type="button" class="btn btn-quiet btn-sm" data-manage="${id}" aria-label="More for ${esc(contract(p))}: part exit, trailing stop, whole strategy">More…</button>`}</td>
    </tr>`;
  }).join('');
  return `<table class="tbl cards"><thead><tr>
      ${sortTh('contract', 'Contract', sort, 'l')}<th class="c" scope="col">Side</th><th scope="col">Qty</th><th scope="col">Avg price</th>
      <th scope="col" title="Current mark used for P&amp;L">Mark</th>${sortTh('pl', '<span title="After the charges paid to open">P&amp;L</span>', sort)}
      ${full ? '<th scope="col" title="Market value of the position (options) or unrealised P&amp;L (perps)">Value</th><th scope="col" title="Position delta in units of the underlying">Δ units</th><th scope="col" title="Time decay of the position per calendar day">Θ /day</th>' + sortTh('expiry', 'Expires in', sort)
        : '<th class="c" scope="col" title="The server closes the position when the mark crosses this price, even with the app closed">Stop-loss</th><th class="c" scope="col" title="The server closes the position when the mark reaches this price, even with the app closed">Target</th>'}
      <th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>${rows}</tbody></table>`;
}

/** Update live cells of a rendered positions table. */
export function updatePositionCells(container, dk) {
  const s = S.pf[dk];
  if (!s || !container) return;
  const byId = new Map(s.pos.map(p => [p.id, p]));
  container.querySelectorAll('tr[data-pid]').forEach(tr => {
    const p = byId.get(+tr.dataset.pid);
    if (!p) return;
    const info = priceInfo(p.u, p.K, p.c, p.exp, p.expTs);
    const cell = n => tr.querySelector(`[data-cell="${n}"]`);
    const mk = cell('mark'), pl = cell('pl');
    if (!mk || !pl) return;
    if (!info) { mk.textContent = 'loading…'; pl.textContent = ''; return; }
    const note = SRC_NOTE[info.src];
    mk.innerHTML = `<span class="${note ? 'model-val' : ''}" ${note ? `title="${note}"` : ''}>${px(info.v, dk)}</span>`;
    const v = (info.v - p.e) * p.q - (p.fee || 0), r = p.e > 0 ? v / Math.abs(p.e * p.q) * 100 : 0;
    pl.className = tone(v);
    pl.innerHTML = `${money(v, dk, { sign: true })}<span class="sub-line">${pct(r, 1)}</span>`;
    const val = cell('value');
    if (val) {
      val.textContent = money(p.c === 'F' ? v : p.q * info.v, dk);
      const g = greeksOf(p), th = g && p.c !== 'F' ? p.q * g.theta : null;
      const set = (n, text, cls = '') => { const c = cell(n); if (c) { c.textContent = text; c.className = cls; } };
      set('delta', g ? (p.q * g.delta).toFixed(2) : '—');
      set('theta', th != null ? money(th, dk, { sign: true }) : '—', th != null ? tone(th) : '');
      set('left', p.c === 'F' ? '—' : countdown(p.expTs - serverNow()));
    }
  });
}

export function ordersTable(list, dk, { emptyHtml = '' } = {}) {
  if (!list.length) return emptyHtml;
  return `<table class="tbl cards"><thead><tr><th class="l" scope="col">Placed</th><th class="l" scope="col">Contract</th><th class="c" scope="col">Side</th>
    <th scope="col">Qty</th><th scope="col">Limit</th><th scope="col">Mark</th><th scope="col" title="How far the mark is from your limit price">Distance</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>
    ${list.map(o => `<tr data-oid="${esc(o.id)}"><td class="l" data-l="Placed">${esc(localDateTime(o.t))}</td>
      <td class="l title"><div class="contract"><b>${esc(contract(o))}</b>${expPill(o)}</div></td>
      <td class="c" data-l="Side"><span class="tag-side ${o.q > 0 ? 'buy' : 'sell'}">${o.q > 0 ? 'BUY' : 'SELL'}</span></td>
      <td data-l="Qty">${qty(o.q, dk)}</td><td data-l="Limit">${px(o.targetPx, dk)}</td><td data-l="Mark" data-cell="mark">—</td><td data-l="Distance" data-cell="dist">—</td>
      <td class="act"><button type="button" class="btn btn-quiet btn-sm" data-cancel="${esc(o.id)}" aria-label="Cancel limit order for ${esc(contract(o))}">Cancel</button></td></tr>`).join('')}
    </tbody></table>`;
}

export function updateOrderCells(container, dk) {
  const s = S.pf[dk];
  if (!s || !container) return;
  const byId = new Map(s.pendingOrders.map(o => [o.id, o]));
  container.querySelectorAll('tr[data-oid]').forEach(tr => {
    const o = byId.get(+tr.dataset.oid);
    if (!o) return;
    const info = priceInfo(o.u, o.K, o.c, o.exp, o.expTs);
    const mk = tr.querySelector('[data-cell="mark"]'), dist = tr.querySelector('[data-cell="dist"]');
    if (mk) mk.textContent = info ? px(info.v, dk) : 'loading…';
    if (dist) dist.textContent = info && o.targetPx ? pct((info.v / o.targetPx - 1) * 100, 1) : '—';
  });
}

export { icon, levOf };
