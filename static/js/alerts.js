// Alerts: watched by the server, so they also trigger while the app is closed. Shown as a tab of the
// workspace; each alert fires once.
import { S, curDesk, emit } from './state.js';
import { serverNow } from './api.js';
import { deskMetrics, getChain } from './pricing.js';
import { save } from './persist.js';
import { nextId } from './trade.js';
import { toast } from './ui.js';
import { $, esc, icon, money, px, DESKS } from './util.js';

const MAX = 50;
let kind = 'spot';

const nearest = u => (S.expiries[u] || []).find(e => e.ts > serverNow());
/** Current value of what an alert would watch, or null while unknown. */
function current(k, u, dk) {
  if (k === 'upl') { const m = deskMetrics(dk); return m && m.known && m.open ? m.upl : null; }
  if (k === 'spot') return S.spot[u] ?? null;
  const e = nearest(u), ch = e && getChain(u, e.code);
  return ch ? ch.atm_iv : null;
}
const show = (k, v, dk) => (k === 'spot' ? px(v, dk) : k === 'iv' ? `${(+v).toFixed(1)}%` : money(v, dk, { sign: true }));
const label = a => (a.kind === 'spot' ? `${a.u} price` : a.kind === 'iv' ? `${a.u} implied volatility` : 'Open P&L on this desk');

export function alertsPanel(dk) {
  const u = S.und, list = (S.pf[dk].alerts || []).slice().sort((a, b) => b.t - a.t), now = current(kind, u, dk);
  const canAsk = 'Notification' in window && Notification.permission === 'default';
  return `<form class="alert-form" id="alForm" novalidate>
      <label class="field">Watch<select class="select" id="alKind">
        ${[['spot', `${u} price`], ['iv', `${u} implied volatility`], ['upl', 'Open P&L on this desk']].map(([v, l]) => `<option value="${v}" ${v === kind ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></label>
      <label class="field">Level<input class="input num" id="alLevel" type="number" step="any" inputmode="${kind === 'upl' ? 'text' : 'decimal'}" data-focus="al-level" aria-describedby="alNow"></label>
      <button type="submit" class="btn btn-primary">${icon('bell', 'ic-sm')}Add alert</button>
      <p class="field-hint" id="alNow">${now == null ? (kind === 'upl' ? 'Open a position first to watch its P&amp;L.' : 'Waiting for a price…') : `Now ${show(kind, now, dk)}. The alert triggers when it reaches your level from here.`}</p>
    </form>
    ${canAsk ? `<div class="notice info">${icon('info')}<span class="grow">Turn on notifications to see alerts while you are in another tab or app.</span><button type="button" class="btn btn-secondary btn-sm" id="alNotify">Turn on</button></div>` : ''}
    ${list.length ? `<ul class="activity">${list.map(a => `<li>${icon('bell')}<span><b>${esc(label(a))}</b> ${a.op === 'ge' ? 'rises to' : 'falls to'} <b>${show(a.kind, a.level, dk)}</b></span>
        <button type="button" class="btn btn-quiet btn-sm" data-al-del="${esc(a.id)}" aria-label="Delete the alert for ${esc(label(a))} at ${show(a.kind, a.level, dk)}">Delete</button></li>`).join('')}</ul>`
      : `<div class="empty"><h3>No alerts on the ${DESKS[dk].name}</h3><p>The server checks alerts every few seconds, even while the app is closed${dk === 'IN' ? '. NSE and BSE alerts are checked in market hours' : ''}.</p></div>`}`;
}

function add(dk) {
  const el = $('#alLevel'), level = parseFloat(el.value), u = S.und, now = current(kind, u, dk);
  const bad = t => { el.setAttribute('aria-invalid', 'true'); el.focus(); toast(t, { kind: 'warn' }); };
  if (!Number.isFinite(level) || (kind !== 'upl' && level <= 0)) return bad('Enter the level to watch for.');
  if (now == null) return toast(kind === 'upl' ? 'Open a position before adding a P&L alert.' : 'The current value is still loading. Try again in a moment.', { kind: 'warn' });
  if (level === now) return bad('That is the current value. Enter a level above or below it.');
  const s = S.pf[dk];
  if ((s.alerts ||= []).length >= MAX) return toast(`You can have up to ${MAX} alerts on a desk. Delete one first.`, { kind: 'warn' });
  const a = { id: nextId(dk), kind, op: level > now ? 'ge' : 'le', level, t: serverNow() };
  if (kind !== 'upl') a.u = u;
  s.alerts.push(a);
  save(dk);
  emit('portfolio', { desk: dk });
  toast(`Alert set: ${label(a)} ${a.op === 'ge' ? 'rises to' : 'falls to'} ${show(kind, level, dk)}.`, { kind: 'success' });
}

/** Events for the workspace panel that hosts the tab. */
export function bindAlerts(root, rerender) {
  root.addEventListener('submit', e => { if (e.target.id === 'alForm') { e.preventDefault(); add(curDesk()); } });
  root.addEventListener('change', e => { if (e.target.id === 'alKind') { kind = e.target.value; rerender(); $('#alLevel').focus(); } });
  root.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.alDel) {
      const dk = curDesk();
      S.pf[dk].alerts = S.pf[dk].alerts.filter(a => a.id !== +b.dataset.alDel);
      save(dk);
      emit('portfolio', { desk: dk });
    } else if (b.id === 'alNotify') Notification.requestPermission().then(rerender);
  });
}

/** Show a system notification when the page is not being looked at and the user allowed it. */
export function notifyAway(text) {
  if (!document.hidden || !('Notification' in window) || Notification.permission !== 'granted') return;
  try { new Notification('Paper Desk', { body: text, tag: 'paperdesk-' + text.slice(0, 40) }); } catch { /* Android needs a service worker */ }
}
