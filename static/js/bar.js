// The bar at the top: the price that follows you, the line that shows the trading day, today's result with its loss
// limit, previews of the other pages, and news of the desk. Everything that moves here moves by transform, opacity or
// clip-path alone, and nothing is written to the page unless it has changed.
import { S, on, curDesk } from './state.js';
import { serverNow } from './api.js';
import { deskMetrics, priceInfo, todayResult, dayStart, margin } from './pricing.js';
import { feedStatus } from './market.js';
import { watchQuotes } from './watchlist.js';
import { $, $$, esc, icon, money, px, pct, tone, contract, calm, timeIn, setText, setAttr, DESKS } from './util.js';

const HOUR = 3600e3, NSE_OPEN = 9.25 * HOUR, NSE_DAY = 6.5 * HOUR;

// ------------------------------------------------------------------ numbers whose digits roll
const DIGITS = [...'0123456789'].map(d => `<s>${d}</s>`).join('');
export function roll(el, text) {
  if (!el || el._roll === text) return;
  el._roll = text;
  el.setAttribute('role', 'img');
  el.setAttribute('aria-label', text);
  const shape = text.replace(/\d/g, '0');
  if (el._shape !== shape) {
    el._shape = shape;
    el.innerHTML = [...text].map(c => (/\d/.test(c) ? `<i>${DIGITS}</i>` : `<span>${esc(c)}</span>`)).join('');
  }
  [...el.children].forEach((c, i) => { if (c.tagName === 'I') { const v = `translateY(${-1.3 * text[i]}em)`; if (c.style.transform !== v) c.style.transform = v; } });
}

// ------------------------------------------------------------------ the trading day
/** Where the desk's day stands: { from, to, at } with at from 0 to 1. NSE and BSE: from the open to the close, empty on a
 *  day without trading. Crypto and gold never close: the day in UTC. In a practice session: the session. */
export function dayLine({ desk, now, session = null, dataTime = 0, replay = null }) {
  const part = (from, to) => ({ from, to, at: Math.max(0, Math.min(1, (now - from) / (to - from))) });
  if (replay) return part(replay.start, replay.end);
  const day = dayStart(desk, now);
  if (desk !== 'IN') return part(day, day + 24 * HOUR);
  const same = t => t && dayStart(desk, t) === day, from = day + NSE_OPEN, state = session && session.state;
  const to = state === 'open' && same(session.next_ts) && session.next_ts > from ? session.next_ts : from + NSE_DAY;
  if (state === 'open') return part(from, to);
  // closed: over if there were prices today, otherwise still to come, or a day off
  return { from, to, at: state === 'closed' && same(dataTime) && now >= from ? 1 : 0 };
}

/** What was done today, as [time, words], for the dots on the line. */
export function dayMarks(st, from) {
  const out = [], name = (p, q) => `${q > 0 ? 'Bought' : 'Sold'} ${contract(p)}`;
  for (const p of st.pos) if (p.t >= from) out.push([p.t, name(p, p.q)]);
  for (const j of st.journal.slice(-60)) {
    if (j.t0 >= from) out.push([j.t0, name(j, j.q)]);
    if (j.t1 >= from) out.push([j.t1, j.settled ? `${contract(j)} settled` : name(j, -j.q)]);
  }
  return [...new Map(out.map(m => [Math.round(m[0] / 6e4) + m[1], m])).values()].sort((a, b) => a[0] - b[0]).slice(-40);
}

let marksKey = '';
function drawDay() {
  const dk = curDesk(), r = S.replay, st = S.pf[dk], ch = feedStatus(S.und).ch;
  if (!st) return;
  const d = dayLine({ desk: dk, now: serverNow(), session: ch && ch.session, dataTime: ch && ch.data_time, replay: r });
  const at = d.at.toFixed(4), last = !r && ch && ch.session && ch.session.state === 'open' && d.to - serverNow() < 3e5 && d.at < 1;
  const el = $('#day');
  if (el._at !== at) {
    el._at = at;
    $('#dayFill').style.transform = `scaleX(${at})`;
    $('#dayNow').style.transform = `translateX(${at * 100}%)`;
  }
  el.classList.toggle('last', !!last);
  const key = r ? `r${r.id}|${r.cur}|${r.acts.length}` : `${dk}|${d.from}|${st.pos.length}|${st.journal.length}|${st.pos.reduce((a, p) => a + p.id, 0)}`;
  if (key !== marksKey) {
    marksKey = key;
    const marks = r ? r.acts.filter(a => a[1] !== 'alert').map(a => [a[0], a[2].replace(/\.$/, '')]) : dayMarks(st, dayStart(dk)), seen = el._seen || (el._seen = new Set());
    $('#dayMarks').innerHTML = marks.filter(([t]) => t >= d.from && t <= d.to).map(([t, text]) => {
      const id = t + text, fresh = el._ready && !seen.has(id);      // a new one drops onto the line
      seen.add(id);
      return `<b class="${fresh ? 'fresh' : ''}" style="left:${((t - d.from) / (d.to - d.from) * 100).toFixed(2)}%" title="${esc(`${text}, ${timeIn(t, dk)}`)}"></b>`;
    }).join('');
    el._ready = true;
  }
  if (r) {
    const s = $('#dayScrub'), t = $('#rpTime');      // the same slider as the one in the Time Machine's own bar
    if (+s.min !== r.start || +s.max !== r.end) { s.min = r.start; s.max = r.end; }
    if (t && document.activeElement !== s && s.value !== t.value) s.value = t.value;
    const shown = t ? (+t.value - r.start) / (r.end - r.start) : d.at;
    if (Math.abs(shown - d.at) > 0.002) { el._at = ''; $('#dayNow').style.transform = `translateX(${shown * 100}%)`; }
  }
}

// ------------------------------------------------------------------ funds and today's result
function drawFunds() {
  const dk = curDesk(), st = S.pf[dk], m = deskMetrics(dk), t = todayResult(dk);
  if (!m) return;
  setText($('#walletLabel'), `${S.replay ? 'Practice' : DESKS[dk].name}, available`);
  roll($('#walletSum'), money(m.available, dk));
  setAttr($('#wallet'), 'title', `Show the breakdown. Buying power on the ${DESKS[dk].name}: cash ${money(m.cash, dk)} less estimated margin ${money(margin(st.pos), dk)}`);
  roll($('#todaySum'), money(t.total, dk, { sign: true }));
  const used = limitUsed(dk, t.total);
  setAttr($('#ringUsed'), 'stroke-dashoffset', String(100 - Math.round((used || 0) * 100)));
  setAttr($('#today'), 'class', `today ${tone(Math.round(t.total * 100))}${used > 0.6 ? ' hot' : ''}`);
  setAttr($('#today'), 'title', used == null ? 'Today\'s result: closed today plus open positions' : `Today's result. ${Math.round(used * 100)}% of your daily loss limit is used`);
}
/** How much of the daily loss limit is used, 0 to 1; null without a limit. */
export function limitUsed(dk, total = (todayResult(dk) || {}).total) {
  const lim = ((S.pf[dk] || {}).limits || {}).day;
  return lim ? Math.max(0, Math.min(1, -total / lim)) : null;
}

// ------------------------------------------------------------------ the box: idle, price or news
let cardAway = false, newsUntil = 0;
const box = s => setAttr($('#pickerBtn'), 'data-s', s);
/** The price shows only while the page itself does not show it, or when it needs a warning. */
function drawBox() {
  const u = S.und, dk = curDesk(), spot = S.spot[u], prev = S.prev[u], st = feedStatus(u), old = st.state === 'stale' || st.state === 'error';
  roll($('#cmdPx'), spot != null ? px(spot, dk) : '—');
  const ch = spot != null && prev ? (spot / prev - 1) * 100 : null, c = $('#cmdChg');
  setText(c, old || ch == null ? '' : pct(ch));
  setAttr(c, 'class', `cmd-chg ${tone(ch)}`);
  $('#pickerBtn').classList.toggle('old', old);
  if (Date.now() >= newsUntil) box(S.replay || old || S.view !== 'terminal' || cardAway ? 'px' : 'idle');
}

const waiting = [];
let newsTimer = null;
const probe = text => { const p = $('#cmdNews').cloneNode(false); p.className = 'cmd-news probe'; p.innerHTML = text; $('#pickerBtn').append(p); const w = p.scrollWidth; p.remove(); return w; };
const line = (name, text) => `${icon(name)}<b>${esc(text)}</b>`;
/** Take an announcement (ui.js) if the box has room for all of it. If not, it still shows the first part. */
function news(e) {
  const btn = $('#pickerBtn');
  if (!btn || !btn.offsetWidth || waiting.length > 2) return;
  // all of it; without the charges, which the ticket has shown already; or its first part, and then it is a toast as well
  const plain = e.text.replace(/, charges [^,]*$| after charges\.$/, ''), room = btn.clientWidth;
  const text = [e.text, plain, plain.split(/: | \(/)[0]].find(t => probe(line(e.icon, t)) <= room);
  if (!text) return;
  e.taken = text === e.text || text === plain;
  waiting.push({ html: line(e.icon, text), kind: e.kind, say: e.taken ? e.text : '' });
  if (!newsTimer) next();
}
function next() {
  const n = waiting.shift();
  if (!n) { newsTimer = null; newsUntil = 0; drawBox(); return; }
  const el = $('#cmdNews'), ms = waiting.length ? 2000 : 3400;
  el.innerHTML = n.html;
  setAttr($('#pickerBtn'), 'data-tone', n.kind);
  if (n.say) $('#barSay').textContent = n.say;      // when it is not a toast as well, which speaks for itself
  newsUntil = Date.now() + ms + 200;
  box('news');
  newsTimer = setTimeout(next, ms);
}

// ------------------------------------------------------------------ page links: the marker, and previews
/** The active look is a second copy of the links on top; only its clip-path moves. */
function drawMarker() {
  const nav = $('#mainnav'), copy = nav.querySelector('.on'), a = nav.querySelector('a[aria-current]');
  if (!nav.offsetWidth) return;
  copy.style.setProperty('--l', `${a ? a.offsetLeft : 0}px`);
  copy.style.setProperty('--r', a ? `${nav.offsetWidth - a.offsetLeft - a.offsetWidth}px` : '100%');
}

const row = (l, v, cls = '') => `<div class="kv2"><span>${esc(l)}</span><b class="num ${cls}">${esc(v)}</b></div>`;
const PEEK = {
  terminal(dk) {
    const l = watchQuotes().slice(0, 4);
    if (l.length) return `<h3>Watchlist</h3>${l.map(q => `<div class="kv2"><span>${esc(q.sym)}</span><b class="num">${px(q.spot, q.desk)} <span class="${tone(q.ch)}">${q.ch == null ? '' : pct(q.ch, 1)}</span></b></div>`).join('')}`;
    return `<h3>${esc(S.und)}</h3>${row('Last price', S.spot[S.und] != null ? px(S.spot[S.und], dk) : '—')}<p>Star an instrument to see your watchlist here.</p>`;
  },
  portfolio(dk) {
    const s = S.pf[dk], list = s.pos.map(p => { const i = priceInfo(p.u, p.K, p.c, p.exp, p.expTs); return { p, pl: i ? (i.v - p.e) * p.q - (p.fee || 0) : null }; }).sort((a, b) => Math.abs(b.pl || 0) - Math.abs(a.pl || 0));
    if (!list.length) return `<h3>No open positions</h3>${row('Equity', money(deskMetrics(dk).eq, dk))}${row('Waiting orders', String(s.pendingOrders.length))}`;
    return `<h3>${list.length} open position${list.length > 1 ? 's' : ''}</h3>${list.slice(0, 4).map(({ p, pl }) => row(contract(p), money(pl, dk, { sign: true }), tone(pl))).join('')}`;
  },
  analytics(dk) {
    const m = deskMetrics(dk), e = (S.pf[dk].equity || []).slice(-120).map(x => x.eq);
    let chart = '<p>The chart starts after your first trades.</p>';
    if (e.length > 2) {
      const lo = Math.min(...e), hi = Math.max(...e), y = v => 70 - (hi > lo ? (v - lo) / (hi - lo) : 0.5) * 62;
      chart = `<svg viewBox="0 0 258 76" class="peek-line"><path d="${e.map((v, i) => `${i ? 'L' : 'M'}${(i / (e.length - 1) * 258).toFixed(1)} ${y(v).toFixed(1)}`).join('')}"/></svg>`;
    }
    return `<h3>Equity</h3>${row('Net P&L', money(m.pnl, dk, { sign: true }), tone(m.pnl))}${chart}`;
  },
  journal(dk) {
    const l = S.pf[dk].journal.slice(-10), won = l.filter(j => j.pl > 0), lost = l.filter(j => j.pl <= 0), mean = a => a.reduce((x, j) => x + j.pl, 0) / a.length;
    if (!l.length) return '<h3>No closed trades yet</h3><p>Every trade you close is kept here, with a review.</p>';
    return `<h3>Last ${l.length} trade${l.length > 1 ? 's' : ''}</h3>${row('Won', `${won.length} of ${l.length}`)}${won.length ? row('Average win', money(mean(won), dk, { sign: true }), 'pos') : ''}${lost.length ? row('Average loss', money(mean(lost), dk, { sign: true }), 'neg') : ''}`;
  },
};
function initPeek() {
  const nav = $('#mainnav'), peek = $('#peek');
  let timer, over = null;
  peek.innerHTML = Object.keys(PEEK).map(k => `<section data-k="${k}"></section>`).join('');
  const hide = () => { clearTimeout(timer); over = null; timer = setTimeout(() => { peek.hidden = true; }, 120); };
  const show = a => {
    if (a === over) return;
    over = a;
    clearTimeout(timer);
    timer = setTimeout(() => {
      const k = a.dataset.route, dk = S.view === 'terminal' ? curDesk() : S.viewDesk || curDesk(), r = a.getBoundingClientRect();
      if (!S.pf[dk]) return;
      peek.querySelector(`[data-k="${k}"]`).innerHTML = PEEK[k](dk);
      peek.querySelectorAll('section').forEach(s => s.classList.toggle('show', s.dataset.k === k));
      peek.style.setProperty('--x', `${Math.round(Math.max(8, Math.min(document.documentElement.clientWidth - 298, r.left + r.width / 2 - 145)))}px`);
      peek.hidden = false;
    }, peek.hidden ? 300 : 0);
  };
  nav.addEventListener('pointerover', e => { const a = e.pointerType === 'mouse' && e.target.closest('a'); if (a) show(a); });
  nav.addEventListener('pointerleave', hide);
  nav.addEventListener('focusin', e => { if (e.target.matches('a:focus-visible')) show(e.target); });
  nav.addEventListener('focusout', hide);
  nav.addEventListener('click', hide);
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !peek.hidden) hide(); });
}

// ------------------------------------------------------------------ changing page
/** Change the page with a transition if the browser can and motion is wanted. The price moves between its card and the bar. */
export function morph(change) {
  if (!document.startViewTransition || calm() || document.hidden) { change(); return; }
  const name = v => { const c = $('#mPx'), b = $('#cmdPx'), inBar = $('#pickerBtn').dataset.s === 'px'; if (b) b.style.viewTransitionName = v && inBar ? v : ''; if (c) c.style.viewTransitionName = v && !inBar && S.view === 'terminal' ? v : ''; };
  const root = document.documentElement;
  name('spot');
  root.classList.add('morphing');
  const t = document.startViewTransition(() => { change(); name('spot'); });
  for (const k of ['ready', 'updateCallbackDone']) t[k].catch(() => {});      // cut short by the next one, or by a hidden tab
  t.finished.catch(() => {}).then(() => { root.classList.remove('morphing'); name(''); });
}
const look = () => { const r = $('#mkt').getBoundingClientRect(); cardAway = !r.height || r.bottom <= $('#topbar').offsetHeight; };
/** After the page has changed. */
export function pageChanged() { look(); drawMarker(); drawBox(); }

// ------------------------------------------------------------------ start and refresh
export function initBar() {
  const nav = $('#mainnav'), copy = document.createElement('div');
  copy.className = 'on';
  copy.setAttribute('aria-hidden', 'true');
  copy.innerHTML = $$('a', nav).map(a => `<span class="link">${a.innerHTML}</span>`).join('');
  nav.append(copy);
  new ResizeObserver(drawMarker).observe(nav);
  new IntersectionObserver(() => { if (S.view === 'terminal') { look(); drawBox(); } }, { rootMargin: `-${$('#topbar').offsetHeight}px 0px 0px` }).observe($('#mkt'));
  initPeek();
  on('news', news);
  on('chain', d => {
    if (d.sym !== S.und) return;
    const dot = $('#feedDot');      // a price has just come in
    if (dot.classList.contains('live') && !calm() && dot.animate) dot.animate([{ boxShadow: '0 0 0 0 color-mix(in srgb, var(--pos) 55%, transparent)' }, { boxShadow: '0 0 0 7px transparent' }], { duration: 700, easing: 'ease-out' });
    drawBar();
  });
  // dragging the knob moves the slider of the Time Machine: it asks before going back
  $('#dayScrub').addEventListener('input', e => { const t = $('#rpTime'); if (t) { t.value = e.target.value; t.dispatchEvent(new Event('input', { bubbles: true })); drawDay(); } });
}
export function drawBar() { drawBox(); drawFunds(); drawDay(); }
