// Lightweight inline-SVG charts: line/area (with hover + keyboard readout), bars, columns, payoff.
// Charts only ever plot data they are given; callers pass real account or market values.
import { esc, dfmt, clamp } from './util.js';

export function niceTicks(min, max, n = 5) {
  if (!(isFinite(min) && isFinite(max))) return { lo: 0, hi: 1, ticks: [0, 1] };
  if (min === max) { const d = Math.abs(min) * 0.05 || 1; min -= d; max += d; }
  const raw = (max - min) / n, mag = 10 ** Math.floor(Math.log10(raw)), e = raw / mag;
  const step = (e >= 7.5 ? 10 : e >= 3.5 ? 5 : e >= 1.5 ? 2 : 1) * mag;
  const lo = Math.floor(min / step) * step, hi = Math.ceil(max / step) * step;
  const ticks = [];
  for (let v = lo; v <= hi + step / 2; v += step) ticks.push(+v.toFixed(10));
  return { lo, hi, ticks };
}

function timeTicks(min, max, n = 5) {
  const out = [];
  for (let i = 0; i <= n; i++) out.push(min + (max - min) * i / n);
  return out;
}
function timeFmt(span, tz) {
  if (span < 2 * 864e5) return t => dfmt(t, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }, tz);
  if (span < 300 * 864e5) return t => dfmt(t, { day: '2-digit', month: 'short' });
  return t => dfmt(t, { month: 'short', year: '2-digit' });
}

function measure(el, fallback = 640) {
  const w = el.clientWidth || el.getBoundingClientRect().width;
  return Math.max(260, Math.round(w || fallback));
}

/**
 * Line / area chart.
 * opts: { series: [{ name, points: [{x, y}], color, area, dash, step }], xType: 'time' | 'num',
 *         yFmt, xFmt, height, zero, ariaLabel, readout (element), vmarkers: [{x, label, color}], tz, xMax }
 */
export function lineChart(el, opts) {
  const { series, xType = 'time', yFmt = v => String(v), height = 220, zero = true, ariaLabel = 'Chart', readout } = opts;
  const pts = series.flatMap(s => s.points);
  if (!pts.length) { el.innerHTML = ''; return; }
  const W = measure(el), H = height, padL = 64, padR = 14, padT = 12, padB = 26;
  let xMin = Math.min(...pts.map(p => p.x)), xMax = Math.max(...pts.map(p => p.x));
  if (opts.xMax) xMax = Math.max(xMax, opts.xMax);
  if (xMin === xMax) { xMin -= 1; xMax += 1; }
  let yMin = Math.min(...pts.map(p => p.y)), yMax = Math.max(...pts.map(p => p.y));
  if (zero) { yMin = Math.min(yMin, 0); yMax = Math.max(yMax, 0); }
  // a minimum vertical span keeps tiny moves looking tiny (e.g. ±0.1% on an equity curve)
  if (opts.minSpan && yMax - yMin < opts.minSpan) { const mid = (yMax + yMin) / 2; yMin = mid - opts.minSpan / 2; yMax = mid + opts.minSpan / 2; }
  const yt = niceTicks(yMin, yMax, 4);
  const X = x => padL + (W - padL - padR) * (x - xMin) / (xMax - xMin);
  const Y = y => padT + (H - padT - padB) * (yt.hi - y) / (yt.hi - yt.lo);
  const xf = opts.xFmt || (xType === 'time' ? timeFmt(xMax - xMin, opts.tz) : v => String(Math.round(v)));
  const xticks = xType === 'time' ? timeTicks(xMin, xMax, W < 480 ? 3 : 5) : niceTicks(xMin, xMax, W < 480 ? 3 : 5).ticks.filter(v => v >= xMin && v <= xMax);

  let g = '';
  for (const t of yt.ticks) {
    g += `<line x1="${padL}" x2="${W - padR}" y1="${Y(t)}" y2="${Y(t)}" stroke="var(--hair)" />` +
      `<text x="${padL - 8}" y="${Y(t) + 4}" font-size="10.5" text-anchor="end" fill="var(--muted)">${esc(yFmt(t))}</text>`;
  }
  for (const t of xticks) {
    g += `<text x="${clamp(X(t), padL + 12, W - padR - 12)}" y="${H - 7}" font-size="10.5" text-anchor="middle" fill="var(--muted)">${esc(xf(t))}</text>`;
  }
  if (zero && yt.lo < 0 && yt.hi > 0) g += `<line x1="${padL}" x2="${W - padR}" y1="${Y(0)}" y2="${Y(0)}" stroke="var(--line-2)" />`;
  for (const m of opts.vmarkers || []) {
    if (m.x < xMin || m.x > xMax) continue;
    g += `<line x1="${X(m.x)}" x2="${X(m.x)}" y1="${padT}" y2="${H - padB}" stroke="${m.color || 'var(--brass)'}" stroke-dasharray="3 3" />` +
      (m.label ? `<text x="${X(m.x) + 4}" y="${padT + 10}" font-size="10.5" fill="${m.color || 'var(--brass)'}">${esc(m.label)}</text>` : '');
  }
  for (const s of series) {
    if (!s.points.length) continue;
    const P = s.points;
    let d = '';
    P.forEach((p, i) => {
      if (!i) d += `M${X(p.x).toFixed(1)} ${Y(p.y).toFixed(1)}`;
      else if (s.step) d += `H${X(p.x).toFixed(1)}V${Y(p.y).toFixed(1)}`;
      else d += `L${X(p.x).toFixed(1)} ${Y(p.y).toFixed(1)}`;
    });
    if (s.area) {
      const base = Y(Math.max(yt.lo, Math.min(0, yt.hi)));
      g += `<path d="${d}L${X(P[P.length - 1].x).toFixed(1)} ${base}L${X(P[0].x).toFixed(1)} ${base}Z" fill="${s.color}" opacity=".14" />`;
    }
    g += `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${s.width || 1.8}" ${s.dash ? `stroke-dasharray="${s.dash}"` : ''} stroke-linejoin="round" />`;
  }
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(ariaLabel)}">${g}
    <g class="hover" visibility="hidden"><line y1="${padT}" y2="${H - padB}" stroke="var(--ink-2)" stroke-width="1" stroke-dasharray="2 3"/>
    ${series.map(s => `<circle r="3.5" fill="${s.color}" stroke="var(--surface)" stroke-width="1.5"/>`).join('')}</g></svg>`;
  attachHover(el, { series, X, Y, xMin, xMax, padL, padR, W, xf, yFmt, readout, xType, tz: opts.tz });
}

function attachHover(el, c) {
  const svg = el.querySelector('svg');
  const hov = svg.querySelector('.hover');
  const base = c.series.find(s => s.points.length) || c.series[0];
  const xs = base.points.map(p => p.x);
  let idx = -1;
  const show = i => {
    idx = clamp(i, 0, xs.length - 1);
    const x = xs[idx];
    hov.setAttribute('visibility', 'visible');
    const line = hov.querySelector('line');
    line.setAttribute('x1', c.X(x)); line.setAttribute('x2', c.X(x));
    const parts = [];
    hov.querySelectorAll('circle').forEach((dot, k) => {
      const s = c.series[k];
      const p = nearest(s.points, x);
      if (!p) { dot.setAttribute('visibility', 'hidden'); return; }
      dot.setAttribute('visibility', 'visible');
      dot.setAttribute('cx', c.X(p.x)); dot.setAttribute('cy', c.Y(p.y));
      parts.push(`${s.name}: ${c.yFmt(p.y)}`);
    });
    if (c.readout) c.readout.textContent = `${c.xType === 'time' ? dfmt(x, { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }, c.tz) : c.xf(x)} · ${parts.join(' · ')}`;
  };
  const hide = () => { hov.setAttribute('visibility', 'hidden'); };
  svg.addEventListener('pointermove', e => {
    const r = svg.getBoundingClientRect();
    const vx = (e.clientX - r.left) * (c.W / r.width);
    const x = c.xMin + (c.xMax - c.xMin) * (vx - c.padL) / (c.W - c.padL - c.padR);
    let best = 0;
    for (let i = 1; i < xs.length; i++) if (Math.abs(xs[i] - x) < Math.abs(xs[best] - x)) best = i;
    show(best);
  });
  svg.addEventListener('pointerleave', hide);
  el.tabIndex = 0;
  el.setAttribute('aria-describedby', c.readout && c.readout.id ? c.readout.id : '');
  el.onkeydown = e => {
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      e.preventDefault();
      if (c.readout) c.readout.setAttribute('aria-live', 'polite');
      show(idx < 0 ? xs.length - 1 : idx + (e.key === 'ArrowRight' ? 1 : -1));
    } else if (e.key === 'Escape') hide();
  };
  el.onblur = () => { hide(); if (c.readout) c.readout.removeAttribute('aria-live'); };
}
function nearest(points, x) {
  let best = null;
  for (const p of points) if (!best || Math.abs(p.x - x) < Math.abs(best.x - x)) best = p;
  return best;
}

/** Horizontal bars, zero-centred when values are mixed. bars: [{label, value, note}] */
export function barChart(el, { bars, fmt = v => String(v), ariaLabel = 'Bar chart' }) {
  if (!bars.length) { el.innerHTML = ''; return; }
  const W = measure(el), row = 26, H = bars.length * row + 8, labW = Math.min(150, W * 0.32), valW = 92;
  const lo = Math.min(0, ...bars.map(b => b.value)), hi = Math.max(0, ...bars.map(b => b.value));
  const span = hi - lo || 1, x0 = labW + (W - labW - valW) * (-lo / span);
  const X = v => labW + (W - labW - valW) * ((v - lo) / span);
  let g = `<line x1="${x0}" x2="${x0}" y1="0" y2="${H}" stroke="var(--line-2)"/>`;
  bars.forEach((b, i) => {
    const y = i * row + 4, x1 = X(Math.min(0, b.value)), x2 = X(Math.max(0, b.value));
    const col = b.color || (b.value >= 0 ? 'var(--pos)' : 'var(--neg)');
    g += `<text x="${labW - 8}" y="${y + 15}" font-size="11.5" text-anchor="end" fill="var(--ink-2)">${esc(b.label)}</text>` +
      `<rect x="${x1}" y="${y + 4}" width="${Math.max(1, x2 - x1)}" height="${row - 10}" rx="3" fill="${col}" opacity=".85"><title>${esc(b.label)}: ${esc(fmt(b.value))}</title></rect>` +
      `<text x="${W - 4}" y="${y + 15}" font-size="11.5" text-anchor="end" fill="var(--ink)">${esc(fmt(b.value))}</text>`;
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(ariaLabel)}">${g}</svg>`;
}

/** Columns in sequence (e.g. P&L per trade). cols: [{label, value}] */
export function columnChart(el, { cols, fmt = v => String(v), height = 170, ariaLabel = 'Column chart' }) {
  if (!cols.length) { el.innerHTML = ''; return; }
  const W = measure(el), H = height, padL = 64, padR = 8, padT = 8, padB = 10;
  const yt = niceTicks(Math.min(0, ...cols.map(c => c.value)), Math.max(0, ...cols.map(c => c.value)), 4);
  const Y = v => padT + (H - padT - padB) * (yt.hi - v) / (yt.hi - yt.lo);
  const bw = Math.min(48, (W - padL - padR) / cols.length);
  const x0 = padL + ((W - padL - padR) - bw * cols.length) / 2;   // centre a short series
  let g = '';
  for (const t of yt.ticks) {
    g += `<line x1="${padL}" x2="${W - padR}" y1="${Y(t)}" y2="${Y(t)}" stroke="${t === 0 ? 'var(--line-2)' : 'var(--hair)'}"/>` +
      `<text x="${padL - 8}" y="${Y(t) + 4}" font-size="10.5" text-anchor="end" fill="var(--muted)">${esc(fmt(t))}</text>`;
  }
  cols.forEach((c, i) => {
    const y1 = Y(Math.max(0, c.value)), y2 = Y(Math.min(0, c.value));
    g += `<rect x="${x0 + i * bw + bw * 0.15}" y="${y1}" width="${Math.max(1, bw * 0.7)}" height="${Math.max(1, y2 - y1)}" rx="1.5" fill="${c.value >= 0 ? 'var(--pos)' : 'var(--neg)'}"><title>${esc(c.label)}: ${esc(fmt(c.value))}</title></rect>`;
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(ariaLabel)}">${g}</svg>`;
}

/**
 * Strategy payoff: P&L at expiry (solid, shaded green above zero / red below) and today (dashed).
 * a = analyzePayoff() result. fmtX formats underlying prices, fmtY money.
 */
export function payoffChart(el, a, { spot, fmtX, fmtY, readout, height = 190, ariaLabel, target = null }) {
  // target: { fn, price, label } replaces the "today" curve with a what-if curve and marks its price
  const curve = target ? target.fn : a.today, curveName = target ? target.label : 'today';
  const W = measure(el, 340), H = height, padL = 58, padR = 10, padT = 10, padB = 24, M = 160;
  const xs = [], ye = [], yt = [];
  for (let i = 0; i <= M; i++) { const x = a.lo + (a.hi - a.lo) * i / M; xs.push(x); ye.push(a.atExp(x)); yt.push(curve(x)); }
  const t = niceTicks(Math.min(0, ...ye, ...yt), Math.max(0, ...ye, ...yt), 4);
  const X = x => padL + (W - padL - padR) * (x - a.lo) / (a.hi - a.lo);
  const Y = y => padT + (H - padT - padB) * (t.hi - y) / (t.hi - t.lo);
  const z = Y(0);
  const path = ys => ys.map((y, i) => `${i ? 'L' : 'M'}${X(xs[i]).toFixed(1)} ${Y(y).toFixed(1)}`).join('');
  const line = path(ye), area = `${line}L${X(a.hi)} ${z}L${X(a.lo)} ${z}Z`;
  const id = 'pc' + Math.random().toString(36).slice(2, 8);
  let g = `<defs><clipPath id="${id}a"><rect x="0" y="0" width="${W}" height="${z}"/></clipPath><clipPath id="${id}b"><rect x="0" y="${z}" width="${W}" height="${H}"/></clipPath></defs>`;
  for (const v of t.ticks) {
    g += `<line x1="${padL}" x2="${W - padR}" y1="${Y(v)}" y2="${Y(v)}" stroke="${v === 0 ? 'var(--line-2)' : 'var(--hair)'}"/>` +
      `<text x="${padL - 6}" y="${Y(v) + 4}" font-size="10" text-anchor="end" fill="var(--muted)">${esc(fmtY(v))}</text>`;
  }
  if (a.move) {
    const x1 = X(Math.max(a.lo, a.move[0])), x2 = X(Math.min(a.hi, a.move[1]));
    g += `<rect x="${x1}" y="${padT}" width="${Math.max(0, x2 - x1)}" height="${H - padT - padB}" fill="var(--c3)" opacity=".10"><title>Expected range at expiry (68%)</title></rect>`;
  }
  g += `<path d="${area}" fill="var(--pos)" opacity=".16" clip-path="url(#${id}a)"/><path d="${area}" fill="var(--neg)" opacity=".16" clip-path="url(#${id}b)"/>`;
  g += `<path d="${path(yt)}" fill="none" stroke="var(--c3)" stroke-width="1.5" stroke-dasharray="5 4"/>`;
  g += `<path d="${line}" fill="none" stroke="var(--ink)" stroke-width="1.9"/>`;
  if (spot >= a.lo && spot <= a.hi) {
    g += `<line x1="${X(spot)}" x2="${X(spot)}" y1="${padT}" y2="${H - padB}" stroke="var(--brass)" stroke-dasharray="3 3"/>` +
      `<circle cx="${X(spot)}" cy="${Y(curve(spot))}" r="3.5" fill="var(--brass)"/>`;
  }
  if (target && target.price !== spot && target.price >= a.lo && target.price <= a.hi) {
    g += `<line x1="${X(target.price)}" x2="${X(target.price)}" y1="${padT}" y2="${H - padB}" stroke="var(--c3)" stroke-dasharray="3 3"/>` +
      `<circle cx="${X(target.price)}" cy="${Y(curve(target.price))}" r="4" fill="var(--c3)" stroke="var(--surface)" stroke-width="1.5"/>`;
  }
  for (const b of a.breakevens) {
    if (b < a.lo || b > a.hi) continue;
    g += `<path d="M${X(b)} ${z - 5}v10" stroke="var(--ink-2)" stroke-width="1.5"/>`;
  }
  const nT = W < 360 ? 3 : 4;
  for (let i = 0; i <= nT; i++) {
    const x = a.lo + (a.hi - a.lo) * i / nT;
    g += `<text x="${clamp(X(x), padL + 14, W - padR - 16)}" y="${H - 7}" font-size="10" text-anchor="middle" fill="var(--muted)">${esc(fmtX(x))}</text>`;
  }
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(ariaLabel || 'Payoff chart')}">${g}
    <g class="hover" visibility="hidden"><line y1="${padT}" y2="${H - padB}" stroke="var(--ink-2)" stroke-dasharray="2 3"/>
    <circle r="3.5" fill="var(--ink)"/><circle r="3.5" fill="var(--c3)"/></g></svg>`;
  const svg = el.querySelector('svg'), hov = svg.querySelector('.hover');
  let idx = -1;
  const show = i => {
    idx = clamp(i, 0, M);
    const x = xs[idx];
    hov.setAttribute('visibility', 'visible');
    hov.querySelector('line').setAttribute('x1', X(x)); hov.querySelector('line').setAttribute('x2', X(x));
    const [c1, c2] = hov.querySelectorAll('circle');
    c1.setAttribute('cx', X(x)); c1.setAttribute('cy', Y(ye[idx]));
    c2.setAttribute('cx', X(x)); c2.setAttribute('cy', Y(yt[idx]));
    if (readout) readout.textContent = `At ${fmtX(x)}: expiry ${fmtY(ye[idx], true)} · ${curveName} ${fmtY(yt[idx], true)}`;
  };
  svg.addEventListener('pointermove', e => {
    const r = svg.getBoundingClientRect();
    const vx = (e.clientX - r.left) * (W / r.width);
    show(Math.round((vx - padL) / (W - padL - padR) * M));
  });
  svg.addEventListener('pointerleave', () => hov.setAttribute('visibility', 'hidden'));
  el.tabIndex = 0;
  el.onkeydown = e => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    show(idx < 0 ? M / 2 : idx + (e.key === 'ArrowRight' ? 2 : -2));
  };
  el.onblur = () => hov.setAttribute('visibility', 'hidden');
}

/**
 * Two columns per category, e.g. call and put open interest by strike.
 * cols: [{ label, a, b }] (null = not reported) ; names/colors: for a and b ; markers: [{ at (fractional column index), label, color }]
 */
export function pairedColumnChart(el, { cols, names, colors, fmt, height = 260, markers = [], readout, ariaLabel = 'Column chart' }) {
  if (!cols.length) { el.innerHTML = ''; return; }
  const W = measure(el), H = height, padL = 52, padR = 8, padT = 24, padB = 26, n = cols.length;
  const vals = cols.flatMap(c => [c.a, c.b]).filter(v => v != null);
  const t = niceTicks(Math.min(0, ...vals), Math.max(0, ...vals), 4);
  const Y = v => padT + (H - padT - padB) * (t.hi - v) / (t.hi - t.lo);
  const slot = (W - padL - padR) / n, bar = Math.max(1, Math.min(18, slot * 0.38)), mid = i => padL + slot * (i + 0.5);
  let g = '';
  for (const v of t.ticks) {
    g += `<line x1="${padL}" x2="${W - padR}" y1="${Y(v)}" y2="${Y(v)}" stroke="${v === 0 ? 'var(--line-2)' : 'var(--hair)'}"/>` +
      `<text x="${padL - 6}" y="${Y(v) + 4}" font-size="10.5" text-anchor="end" fill="var(--muted)">${esc(fmt(v))}</text>`;
  }
  g += `<rect class="hl" x="0" y="${padT}" width="${slot}" height="${H - padT - padB}" fill="var(--ink)" opacity=".07" visibility="hidden"/>`;
  const every = Math.ceil(46 / slot);
  cols.forEach((c, i) => {
    [[c.a, mid(i) - bar - 0.5, colors[0]], [c.b, mid(i) + 0.5, colors[1]]].forEach(([v, x, col]) => {
      if (v == null) return;
      const y1 = Y(Math.max(0, v)), y2 = Y(Math.min(0, v));
      g += `<rect x="${x.toFixed(1)}" y="${y1.toFixed(1)}" width="${bar.toFixed(1)}" height="${Math.max(v ? 1 : 0, y2 - y1).toFixed(1)}" fill="${col}"/>`;
    });
    if ((i - Math.floor(n / 2)) % every === 0) g += `<text x="${mid(i)}" y="${H - 8}" font-size="10.5" text-anchor="middle" fill="var(--muted)">${esc(c.label)}</text>`;
  });
  markers.forEach((m, k) => {
    const x = padL + slot * (m.at + 0.5);
    if (x < padL || x > W - padR) return;
    const right = x > W * 0.7;
    g += `<line x1="${x}" x2="${x}" y1="${padT - 4}" y2="${H - padB}" stroke="${m.color}" stroke-dasharray="4 3"/>` +
      `<text x="${x + (right ? -4 : 4)}" y="${k % 2 ? 21 : 10}" font-size="10.5" font-weight="600" text-anchor="${right ? 'end' : 'start'}" fill="${m.color}">${esc(m.label)}</text>`;
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(ariaLabel)}">${g}</svg>`;
  const svg = el.querySelector('svg'), hl = svg.querySelector('.hl');
  let idx = -1;
  const show = i => {
    idx = clamp(i, 0, n - 1);
    const c = cols[idx], f = v => (v == null ? 'not reported' : fmt(v));
    hl.setAttribute('x', padL + slot * idx); hl.setAttribute('visibility', 'visible');
    if (readout) readout.textContent = `${c.label}: ${names[0]} ${f(c.a)} · ${names[1]} ${f(c.b)}`;
  };
  svg.addEventListener('pointermove', e => {
    const r = svg.getBoundingClientRect();
    show(Math.floor(((e.clientX - r.left) * (W / r.width) - padL) / slot));
  });
  svg.addEventListener('pointerleave', () => hl.setAttribute('visibility', 'hidden'));
  el.tabIndex = 0;
  el.onfocus = () => readout && readout.setAttribute('aria-live', 'polite');
  el.onblur = () => { hl.setAttribute('visibility', 'hidden'); if (readout) readout.removeAttribute('aria-live'); };
  el.onkeydown = e => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    show(idx < 0 ? Math.floor(n / 2) : idx + (e.key === 'ArrowRight' ? 1 : -1));
  };
}
