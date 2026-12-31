// Formatting, escaping and small DOM helpers. Every number is formatted per desk (INR / USD).

export const $ = (s, root = document) => root.querySelector(s);
export const $$ = (s, root = document) => Array.from(root.querySelectorAll(s));

const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
export const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ESC[c]);

export const DESKS = {
  IN: { id: 'IN', code: 'INR', cur: '₹', loc: 'en-IN', tz: 'Asia/Kolkata', tzLabel: 'IST', name: 'INR desk', scope: 'NSE & BSE options' },
  GL: { id: 'GL', code: 'USD', cur: '$', loc: 'en-US', tz: 'UTC', tzLabel: 'UTC', name: 'USD desk', scope: 'Crypto & gold' },
};

const nfCache = new Map();
function nf(loc, min, max) {
  const k = `${loc}|${min}|${max}`;
  let f = nfCache.get(k);
  if (!f) { f = new Intl.NumberFormat(loc, { minimumFractionDigits: min, maximumFractionDigits: max }); nfCache.set(k, f); }
  return f;
}
const ok = v => v != null && Number.isFinite(+v);

/** Decimal places for a per-unit price on a desk (crypto options can trade below $1). */
export const priceDp = (v, desk) => (desk === 'GL' && Math.abs(v) > 0 && Math.abs(v) < 1 ? 4 : 2);
export const num = (v, desk = 'IN', max = 2, min = max) => (ok(v) ? nf(DESKS[desk].loc, min, max).format(+v) : '—');
export const px = (v, desk) => (ok(v) ? nf(DESKS[desk].loc, priceDp(v, desk), priceDp(v, desk)).format(+v) : '—');
export const qty = (v, desk) => num(Math.abs(v), desk, 4, 0);

/** Money amount with currency symbol. INR shows whole rupees (paise below 100), USD shows cents. */
export function money(v, desk, { dp, sign = false } = {}) {
  if (!ok(v)) return '—';
  const D = DESKS[desk];
  const d = dp ?? (desk === 'IN' && (Math.abs(v) >= 100 || Number.isInteger(+v)) ? 0 : 2);     // paise matter below ₹100
  const body = D.cur + nf(D.loc, d, d).format(Math.abs(v));
  const rounded = +Math.abs(v).toFixed(d);
  if (sign) return (rounded === 0 ? '' : v > 0 ? '+' : '−') + body;
  return (v < 0 && rounded !== 0 ? '−' : '') + body;
}
export const pct = (v, dp = 2, sign = true) => {
  if (!ok(v)) return '—';
  const s = Math.abs(v).toFixed(dp) + '%';
  if (+Math.abs(v).toFixed(dp) === 0) return s;
  return sign ? (v > 0 ? '+' : '−') + s : (v < 0 ? '−' : '') + s;
};
export const signed = (v, desk, dp) => (ok(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v), desk, dp) : '—');
/** Greek / small-number formatting with precision matched to magnitude (no 0.00 for tiny vegas). */
export function sig(v) {
  if (!ok(v)) return '—';
  const a = Math.abs(v);
  if (a === 0) return '0';
  if (a >= 100) return v.toFixed(0);
  if (a >= 1) return v.toFixed(2);
  if (a >= 0.01) return v.toFixed(3);
  if (a >= 0.0001) return v.toFixed(4);
  return v.toExponential(1);
}
export const tone = v => (v > 0 ? 'pos' : v < 0 ? 'neg' : '');
export const strike = K => { const n = +K; return Number.isInteger(n) ? String(n) : String(+n.toFixed(4)); };
export const compact = v => {
  if (!ok(v)) return '—';
  const a = Math.abs(v);
  if (a >= 1e7) return (v / 1e7).toFixed(2) + ' Cr';
  if (a >= 1e5) return (v / 1e5).toFixed(1) + ' L';
  if (a >= 1e4) return (v / 1e3).toFixed(1) + 'k';
  return nf('en-IN', 0, 0).format(v);
};

// ------------------------------------------------------------------ dates & times
const dfCache = new Map();
export function dfmt(ts, opts, tz) {
  const k = JSON.stringify(opts) + '|' + (tz || '');
  let f = dfCache.get(k);
  if (!f) { f = new Intl.DateTimeFormat('en-GB', tz ? { ...opts, timeZone: tz } : opts); dfCache.set(k, f); }
  return f.format(new Date(ts));
}
const DATE = { day: '2-digit', month: 'short', year: 'numeric' };
const TIME = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
/** "Tue 22 Dec 2026, 15:30 IST" in the instrument's own time zone. */
export const expiryLong = (ts, desk) =>
  `${dfmt(ts, { weekday: 'short', ...DATE }, DESKS[desk].tz)}, ${dfmt(ts, TIME, DESKS[desk].tz)} ${DESKS[desk].tzLabel}`;
export const dateIn = (ts, desk) => dfmt(ts, DATE, DESKS[desk].tz);
export const timeIn = (ts, desk, secs = false) =>
  `${dfmt(ts, secs ? { ...TIME, second: '2-digit' } : TIME, DESKS[desk].tz)} ${DESKS[desk].tzLabel}`;
/** Local date-time with the viewer's zone, e.g. "16 Dec 2026, 21:48 GMT+5:30". */
export const localDateTime = ts => dfmt(ts, { ...DATE, ...TIME, timeZoneName: 'short' });
export const localDate = ts => dfmt(ts, DATE);
/** Expiry codes are ISO dates; trades imported from the first version use DDMMYY. */
/** A contract of Delta India also carries its hour, 2026-12-25T12: it closes at 12:00 UTC, the others at 08:00. */
export const isoCode = code => /^\d{6}$/.test(code) ? `20${code.slice(4)}-${code.slice(2, 4)}-${code.slice(0, 2)}` : String(code ?? '').replace(/T12$/, '');
const codeDate = code => new Date(isoCode(code) + 'T00:00:00Z');
/** When contracts of an expiry stop trading. NSE and BSE: options on shares at 15:45 since 7 December 2026. */
export const cutoff = (code, desk, u) => desk === 'IN' ? `15:${!u || /^(NIFTY|BANKNIFTY|FINNIFTY|SENSEX)$/.test(u) || code < '2026-12-07' ? 30 : 45} IST` : /T12$|^\d{6}$/.test(code) ? '17:30 IST (12:00 UTC)' : '13:30 IST (08:00 UTC)';
export const shortDate = (code, withYearIfNot) => {
  const d = codeDate(code);
  if (Number.isNaN(d.getTime())) return String(code ?? '');
  const y = d.getUTCFullYear();
  const base = dfmt(d, { day: '2-digit', month: 'short' }, 'UTC');
  return y === withYearIfNot ? base : `${base} ’${String(y).slice(2)}`;
};
export const weekday = code => { const d = codeDate(code); return Number.isNaN(d.getTime()) ? '' : dfmt(d, { weekday: 'short' }, 'UTC'); };

export function ago(ms) {
  if (!ok(ms)) return '';
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 5) return 'just now';
  if (s < 60) return `${s}s ago`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h} h ago`;
  return `${Math.round(h / 24)} days ago`;
}
export function countdown(ms) {
  if (ms <= 0) return 'Expired';
  const d = Math.floor(ms / 864e5), h = Math.floor(ms % 864e5 / 36e5), m = Math.floor(ms % 36e5 / 6e4), s = Math.floor(ms % 6e4 / 1e3);
  const p = n => String(n).padStart(2, '0');
  return d ? `${d}d ${h}h ${p(m)}m` : h ? `${h}h ${p(m)}m` : `${m}m ${p(s)}s`;
}
export function duration(ms) {
  if (!ok(ms) || ms < 0) return '—';
  const m = Math.round(ms / 6e4);
  if (m < 60) return `${m}m`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h}h`;
  return `${Math.round(h / 24)}d`;
}

// ------------------------------------------------------------------ instruments & contracts
export const KIND_LABEL = { index: 'Index', stock: 'Equity', crypto: 'Crypto', metal: 'Metal' };
export const GROUPS = [
  ['index', 'Indian indices'],
  ['stock', 'Indian equities · Nifty 50'],
  ['crypto', 'Digital assets'],
  ['metal', 'Metals'],
];
export const cpLabel = c => (c === 'C' ? 'CE' : c === 'P' ? 'PE' : 'PERP');
/** "NIFTY 25650 CE" or "SOL PERP". */
export const contract = x => (x.c === 'F' ? `${x.u} PERP` : `${x.u} ${strike(x.K)} ${cpLabel(x.c)}`);

// ------------------------------------------------------------------ misc
/** Spreadsheet cell: text that Excel or Sheets would run as a formula gets a leading apostrophe.
 *  Real numbers are left as numbers. */
export const safeCell = v => (typeof v === 'string' && /^[=+\-@\t\r]/.test(v) ? "'" + v : v);
export const toCsv = rows => {
  const keys = Object.keys(rows[0]), cell = v => `"${String(safeCell(v) ?? '').replace(/"/g, '""')}"`;
  return [keys.map(cell).join(','), ...rows.map(r => keys.map(k => cell(r[k])).join(','))].join('\r\n');
};
export const icon = (name, cls = '') =>
  `<svg class="ic ${cls}" aria-hidden="true" focusable="false"><use href="#i-${name}"></use></svg>`;
export const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
/** Whether to keep still: the Animation setting (account menu), or what the device asks for. */
export const deviceCalm = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
export const calm = () => { const m = document.documentElement.getAttribute('data-motion'); return m ? m === 'less' : deviceCalm(); };
/** Scroll behaviour that respects it. */
export const motion = () => (calm() ? 'auto' : 'smooth');
/** Write text or an attribute only when it differs: the bar at the top is refreshed every second. */
export const setText = (el, t) => { if (el && el.textContent !== t) el.textContent = t; };
export const setAttr = (el, k, v) => { if (el && el.getAttribute(k) !== v) el.setAttribute(k, v); };
/** Set HTML only when it differs, and not while the reader has text selected in it. */
export function setHtml(el, html) {
  if (!el || el._html === html) return false;
  const sel = window.getSelection && getSelection();
  if (sel && !sel.isCollapsed && el.contains(sel.anchorNode)) return false;
  el._html = html;
  el.innerHTML = html;
  return true;
}
export function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
let uidSeq = 0;
export const uid = p => `${p}-${++uidSeq}`;
/** Replace children while keeping focus on an element with the same data-focus key if possible. */
export function keepFocus(container, render) {
  const a = document.activeElement;
  const at = n => a.getAttribute(n), inside = a && container.contains(a);
  const key = inside ? at('data-focus') : null;
  const by = inside && !key ? (a.id ? `#${CSS.escape(a.id)}` : ['data-desk', 'data-range', 'data-sort', 'data-jsort'].filter(at).map(n => `[${n}="${CSS.escape(at(n))}"]`)[0]) : null;
  const sel = key && 'selectionStart' in a ? [a.selectionStart, a.selectionEnd] : null;
  render();
  if (key || by) {
    const el = container.querySelector(by || `[data-focus="${CSS.escape(key)}"]`);
    if (el) { el.focus({ preventScroll: true }); if (sel && el.setSelectionRange) try { el.setSelectionRange(...sel); } catch { /* ignore */ } }
  }
}
