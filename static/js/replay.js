// Time Machine: the terminal on a past session (app/replay.py). While it is on, the desk, chains and prices
// in S belong to the session and the clock is the session's; everything is put back when it is left.
// The server keeps the clock and never sends anything later than the minute it shows.
import { S, on, emit } from './state.js';
import { api, setClock } from './api.js';
import { adopt, sync } from './persist.js';
import { store, strikesHeld, useSource, pollActive, pollAux } from './market.js';
import { lineChart } from './charts.js';
import { announce, dialog, toast, sound } from './ui.js';
import { renderTerminal } from './terminal.js';
import { $, esc, icon, money, px, tone, dfmt, DESKS } from './util.js';

const KEPT = ['pf', 'chains', 'expiries', 'spot', 'perp', 'perpVenue', 'prev', 'spotTime', 'active', 'chainErr', 'lastOk', 'rollNotice', 'basket', 'und', 'viewDesk'];
const blank = () => ({ cash: 0, start: 0, real: 0, pos: [], pendingOrders: [], journal: [], equity: [], alerts: [], notices: [], limits: {}, rev: 0, h: '' });
const SPEEDS = [1, 5, 15];
const LINES = ['var(--c1)', 'var(--c4)', 'var(--c3)', 'var(--c2)', 'var(--c5)', 'var(--ink)', 'var(--muted)', 'var(--brass)'];
const MIN = 60000;

let kept = null;                       // the live state, while practising
let playing = null, speed = 1, busy = false;
let chosen = null;                     // where the slider was dragged to, until it is used

const tz = () => DESKS[S.replay.desk].tz;
const dayName = (day, year = true) => dfmt(Date.parse(day + 'T00:00:00Z'), { weekday: 'short', day: '2-digit', month: 'short', ...(year ? { year: 'numeric' } : {}) }, 'UTC');
const clock = t => dfmt(t, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }, tz());
const flag = v => { try { if (v == null) return sessionStorage.getItem('paperdesk.replay'); if (v) sessionStorage.setItem('paperdesk.replay', '1'); else sessionStorage.removeItem('paperdesk.replay'); } catch { /* storage unavailable */ } return null; };

// ------------------------------------------------------------------ talking to the server
/** What this page has already, and the chains it needs to show its positions. */
function ask() {
  const r = S.replay, u = r.sym, st = S.pf[r.desk], at = S.active[u] || '', ks = {};
  for (const x of [...st.pos, ...st.pendingOrders, ...S.basket]) if (x.c !== 'F' && x.expTs > r.now) ks[x.exp] ||= [];
  for (const e of Object.keys(ks)) ks[e] = e === at ? strikesHeld(u, e, 20) : strikesHeld(u, e, 0);
  return { p: r.path.length ? r.path[r.path.length - 1][0] : 0, h: st.h || '', expiry: at, ks, more: Object.keys(ks).filter(e => e !== at) };
}

/** Take over an answer: the clock, the desk and the chains as they stood at that minute.
 *  whole: another attempt or another time, so nothing known before still holds. */
function take(d, whole = false) {
  const old = S.replay, r = d.replay;
  if (!whole && old && r.cur === old.cur && r.now < old.now) return false;      // overtaken by a later answer
  const last = old && old.path.length ? old.path[old.path.length - 1][0] : 0;      // answers can overlap
  S.replay = { ...r, path: whole || !old ? r.path : old.path.concat(r.path.filter(p => p[0] > last)) };
  setClock(r.now);
  const before = S.pf[r.desk];
  if (d.state) adopt(r.desk, d.state);
  if (d.chain && !d.chain.error) {
    store(d.chain);
    S.active[r.sym] = d.chain.expiry;
    S.chainErr[r.sym] = null;
    S.lastOk[r.sym] = r.now;
  } else if (d.chain) S.chainErr[r.sym] = { msg: d.chain.error, at: r.now };
  for (const c of d.more || []) store(c);
  return whole || before.rev !== S.pf[r.desk].rev ? 'desk' : 'prices';
}

let line = Promise.resolve();
/** Move the clock or change attempt, and show the result. One at a time: what the user asks for waits its
 *  turn, a tick of the running clock is skipped instead. */
async function go(what, body = {}, whole = false, tick = false) {
  if (tick && busy) return null;
  const turn = line;
  let done;
  line = new Promise(r => { done = r; });
  await turn;
  if (!S.replay || (tick && !playing)) { done(); return null; }
  busy = true;
  try {
    const d = await api('POST', '/api/replay/' + what, { ...ask(), ...(whole ? { p: 0, h: '' } : {}), ...body });
    if (!S.replay) return null;
    if (whole) { S.chains = {}; S.basket = []; chosen = null; }
    const changed = take(d, whole);
    if (whole) renderTerminal();
    draw();
    const ch = d.chain;
    if (ch && !ch.error) emit('chain', ch); else emit('chain-error', {});
    if (changed === 'desk') emit('portfolio', {}); else emit('equity', {});
    for (const e of d.events || []) {
      announce(e.text, { kind: e.kind === 'target' || e.kind === 'filled' ? 'success' : 'warn', timeout: 9000 });
      sound(e.pl != null ? (e.pl > 0 ? 'gain' : 'loss') : 'order');
    }
    if ((d.events || []).length || S.replay.over) pause();
    return d;
  } catch (e) {
    pause();
    toast(e.message, { kind: 'warn' });
    return null;
  } finally { busy = false; done(); }
}

/** Chains for the rest of the app (market.js), at the present minute of the session. */
async function chainNow(u, exp) {
  const d = await api('POST', '/api/replay/look', { ...ask(), expiry: exp || '' });
  if (!S.replay || !d.chain) throw new Error('The practice session was left.');
  if (d.chain.error) throw new Error(d.chain.error);
  const at = S.active[u];
  take(d);
  if (at) S.active[u] = at;              // only the caller decides what is shown
  store(d.chain);
  return d.chain;
}

// ------------------------------------------------------------------ entering and leaving
function enter(d) {
  const r = d.replay;
  kept = Object.fromEntries(KEPT.map(k => [k, S[k]]));
  Object.assign(S, { pf: { IN: blank(), GL: blank() }, chains: {}, expiries: {}, spot: {}, perp: {}, perpVenue: {}, prev: {}, spotTime: {}, active: {},
    chainErr: {}, lastOk: {}, rollNotice: null, basket: [], und: r.sym, viewDesk: r.desk, replay: null, era: S.era + 1 });
  document.body.dataset.replay = r.desk;
  flag(true);
  useSource(chainNow);
  take(d, true);
  build();
  refreshAll();
  location.hash = '#/terminal';
  window.scrollTo({ top: 0 });
}

function refreshAll() {
  renderTerminal();
  emit('instrument', S.und);
  emit('portfolio', {});
  draw();
}

async function leave() {
  pause();
  try { await api('POST', '/api/replay/open', { id: 0 }); } catch { /* it can be closed next time */ }
  Object.assign(S, kept, { replay: null, era: S.era + 1 });
  kept = null;
  setClock(null);
  useSource(null);
  delete document.body.dataset.replay;
  flag(false);
  $('#rpBar').remove();
  $('#rpPanel').remove();
  renderTerminal();
  emit('instrument', S.und);
  emit('portfolio', {});
  pollActive(); pollAux(); sync();
}

async function resume(id) {
  try {
    if (id) await api('POST', '/api/replay/open', { id });
    enter(await api('POST', '/api/replay/look', {}));
  } catch (e) { toast(e.message, { kind: 'warn' }); }
}

/** After a reload: go straight back in. In a new visit: ask. */
export function offerResume(s) {
  if (flag()) { resume(0); return; }
  const box = document.createElement('div');
  box.className = 'banner';
  box.innerHTML = `${icon('history')}<span class="grow">You left a practice session on ${esc(s.sym)}, ${esc(dayName(s.day))}.</span>
    <button type="button" class="btn btn-secondary btn-sm" data-go>Continue it</button><button type="button" class="btn btn-quiet btn-sm" data-no>Close it</button>`;
  box.querySelector('[data-go]').addEventListener('click', () => { box.remove(); resume(0); });
  box.querySelector('[data-no]').addEventListener('click', () => { box.remove(); api('POST', '/api/replay/open', { id: 0 }).catch(() => {}); });
  $('#view-terminal').prepend(box);
}

const HOW = { recorded: 'recorded quotes', trades: 'real trades', daily: 'real open and close', model: 'estimated' };
/** Sessions by month, newest first, each with what its option prices are. */
function sessionList(days) {
  const months = new Map();
  for (const d of days) { const m = d.day.slice(0, 7); if (!months.has(m)) months.set(m, []); months.get(m).push(d); }
  return [...months].map(([m, list]) => `<optgroup label="${esc(dfmt(Date.parse(m + '-01T00:00:00Z'), { month: 'long', year: 'numeric' }, 'UTC'))}">${list.map(d =>
    `<option value="${d.day}">${esc(dayName(d.day, false))} · ${HOW[d.how] || HOW.model}${d.expiry ? ' · expiry day' : ''}</option>`).join('')}</optgroup>`).join('');
}
/** Where the prices come from, in words: only the kinds this list has. */
export function sourceText(c) {
  const has = k => c.days.some(d => d.how === k), IN = c.desk === 'IN', x = c.sym === 'SENSEX' ? 'BSE' : 'NSE';
  const row = (k, text) => (has(k) ? `<dt>${HOW[k][0].toUpperCase()}${HOW[k].slice(1)}</dt><dd>${text}</dd>` : '');
  return `<dl class="kv rp-src">${row('recorded', 'What this server saw during the session, once a minute, with bid and ask.')}
    ${row('trades', `What each option really traded at, minute by minute (${c.who}).`)}
    ${row('daily', `Every option's real opening and closing price, from ${x}'s official file of that day. The minutes between are estimated along the real path of ${esc(c.sym)}.`)}
    ${row('model', IN ? `The real path of ${esc(c.sym)} with option prices estimated from India VIX.` : `The real path of ${esc(c.sym)} with option prices estimated from a volatility index.`)}</dl>`;
}

/** The start dialog. */
export async function open() {
  if (S.replay) return;
  let c;
  try { c = await api('GET', '/api/replay/choices?sym=' + encodeURIComponent(S.und)); } catch (e) { toast(e.message, { kind: 'warn' }); return; }
  if (!c.days.length) { toast(`There is no past session of ${S.und} to replay right now. Try NIFTY or BTC.`, { kind: 'warn' }); return; }
  const IN = c.desk === 'IN', i = S.inst[c.sym];
  const times = IN ? ['09:16', '09:30', '10:00', '11:00', '12:00', '13:00', '14:00', '15:00'] : ['00:01', '04:00', '08:00', '12:00', '16:00', '20:00'];
  let started = null, then = null;
  const ok = await dialog({
    title: 'Time Machine', wide: true, confirm: 'Start practising', focus: 'select[name="day"]',
    body: `<p>Trade a past session of <b>${esc(i.name)}</b> as it happened, minute by minute. Go back whenever you like and try another decision: each attempt is kept, so you can compare them. It uses a desk of its own and never touches your real ones.</p>
      <div class="rp-start"><label class="field">Session<select class="select" name="day">${sessionList(c.days)}</select></label>
        <label class="field">Start at (${DESKS[c.desk].tzLabel})<select class="select" name="at">${times.map(t => `<option ${t === (IN ? '09:30' : '08:00') ? 'selected' : ''}>${t}</option>`).join('')}</select></label>
        <button type="button" class="btn btn-secondary" id="rpAny">Surprise me</button></div>
      <h3 class="eyebrow mt">Where the prices come from</h3>
      <p class="faint mt-0">${c.days.length} sessions, back to ${esc(dayName(c.days[c.days.length - 1].day))}. ${esc(c.sym)} itself always moves as it really did.</p>
      ${sourceText(c)}
      ${IN && c.kept.length ? `<p class="faint">While it runs, this server keeps the real prices of ${esc(c.kept.join(', '))} from every session, for ${c.keep} days.</p>` : ''}
      ${c.sessions.length ? `<h3 class="eyebrow mt">Your practice sessions</h3><ul class="rp-list">${c.sessions.map(s => `<li><span><b>${esc(s.sym)}</b> ${esc(dayName(s.day))} <span class="faint">${s.tries} attempt${s.tries > 1 ? 's' : ''}, best</span> <b class="${tone(s.best)}">${money(s.best, s.desk, { sign: true })}</b></span>
        <button type="button" class="btn btn-secondary btn-sm" data-reopen="${s.id}">Open</button><button type="button" class="icon-btn sm" data-drop="${s.id}" aria-label="Delete the session of ${esc(s.sym)}, ${esc(dayName(s.day))}">${icon('trash')}</button></li>`).join('')}</ul>` : ''}`,
    onOpen: d => {
      d.querySelector('#rpAny').addEventListener('click', () => {
        const day = d.querySelector('[name="day"]'), at = d.querySelector('[name="at"]');
        day.selectedIndex = Math.floor(Math.random() * day.options.length);
        at.selectedIndex = Math.floor(Math.random() * (at.options.length - 2));
      });
      d.addEventListener('click', async e => {
        const b = e.target.closest('[data-reopen], [data-drop]');
        if (!b) return;
        if (b.dataset.reopen) { then = +b.dataset.reopen; d.querySelector('[data-cancel]').click(); return; }
        b.disabled = true;
        try { await api('POST', '/api/replay/delete', { id: +b.dataset.drop }); b.closest('li').remove(); } catch (x) { toast(x.message, { kind: 'warn' }); b.disabled = false; }
      });
    },
    onSubmit: async fd => { started = await api('POST', '/api/replay/start', { sym: c.sym, day: fd.get('day'), at: fd.get('at') }); },
  });
  if (then) resume(then);
  else if (ok && started) enter(started);
}

// ------------------------------------------------------------------ the clock
function play() {
  if (S.replay.over) return;
  pause();
  playing = setInterval(() => { if (!document.hidden) go('advance', { by: speed }, false, true); }, 1000);
  go('advance', { by: speed }, false, true);
  draw();
}
function pause() {
  clearInterval(playing);
  playing = null;
  if ($('#rpBar')) draw();
}

function build() {
  const r = S.replay, bar = document.createElement('section'), panel = document.createElement('section');
  bar.id = 'rpBar'; bar.className = 'rp-bar'; bar.setAttribute('aria-label', 'Time Machine');
  bar.innerHTML = `<div class="rp-id">${icon('history')}<span><b>Time Machine</b><small id="rpDay"></small></span></div>
    <output class="rp-clock num" id="rpClock" aria-label="Time in the session"></output>
    <div class="rp-play"><button type="button" class="btn btn-primary" id="rpPlay"></button>
      <div class="seg" role="group" aria-label="Speed, in minutes per second">${SPEEDS.map(v => `<button type="button" data-speed="${v}" aria-pressed="${v === speed}">${v}×</button>`).join('')}</div>
      <button type="button" class="btn btn-secondary" data-step="1" title="One minute on">+1 min</button></div>
    <label class="rp-time"><span class="sr-only">Go to another time in the session</span><input type="range" id="rpTime" step="${MIN}"></label>
    <button type="button" class="btn btn-secondary" id="rpGo" hidden></button>
    <div class="rp-end"><button type="button" class="btn btn-secondary" id="rpNext" hidden>Next day</button>
      <button type="button" class="btn btn-secondary" id="rpReview">Review</button><button type="button" class="btn btn-quiet" id="rpLeave">Leave</button></div>
    <div class="rp-tries" id="rpTries" role="group" aria-label="Attempts" hidden></div>`;
  $('.topbar').after(bar);
  panel.id = 'rpPanel'; panel.className = 'panel rp-panel'; panel.setAttribute('aria-labelledby', 'rpH');
  panel.innerHTML = `<div class="panel-head"><h2 id="rpH">${esc(r.sym)} so far <span class="sub">${esc(r.about)}</span></h2></div>
    <div class="rp-grid"><div><div class="chart-box" id="rpChart"></div><div class="chart-readout" id="rpRead">Touch, hover or use the arrow keys on the chart to read values.</div></div>
      <div><h3 class="eyebrow">What you did</h3><ul class="rp-acts" id="rpActs"></ul></div></div>`;
  $('#mkt').after(panel);
  bar.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.id === 'rpPlay') { if (playing) pause(); else play(); }
    else if (b.dataset.speed) { speed = +b.dataset.speed; bar.querySelectorAll('[data-speed]').forEach(x => x.setAttribute('aria-pressed', String(+x.dataset.speed === speed))); if (playing) play(); }
    else if (b.dataset.step) { pause(); go('advance', { by: +b.dataset.step }); }
    else if (b.id === 'rpGo') jump();
    else if (b.id === 'rpNext') go('next-day', {}, true);
    else if (b.id === 'rpReview') review();
    else if (b.id === 'rpLeave') leave();
    else if (b.dataset.try) { pause(); go('show', { i: +b.dataset.try }, true); }
  });
  $('#rpTime').addEventListener('input', e => { chosen = +e.target.value; pause(); });
  $('#rpActs').addEventListener('click', e => { const b = e.target.closest('[data-redo]'); if (b) redo(+b.dataset.redo); });
}

function jump() {
  const t = chosen, now = S.replay.now;
  if (t == null || Math.abs(t - now) < MIN) { chosen = null; draw(); return; }
  if (t < now) redo(t);
  else go('advance', { by: Math.round((t - now) / MIN) }).then(() => { chosen = null; if (S.replay) draw(); });
}
async function redo(t) {
  pause();
  const d = await go('rewind', { t }, true);
  if (d) toast(`Back at ${clock(S.replay.now)}. This is attempt ${S.replay.cur + 1}; the one before is kept.`, { kind: 'info' });
}

document.addEventListener('keydown', e => {
  if (e.key !== ' ' || !S.replay || document.querySelector('dialog[open]') || !/^(BODY|MAIN|H1)$/.test(document.activeElement.tagName)) return;
  e.preventDefault();
  if (playing) pause(); else play();
});

let drawnActs = '', drawnTries = '';
function draw() {
  const r = S.replay, dk = r.desk;
  if (!$('#rpBar')) return;
  $('#rpDay').textContent = `${r.sym} · ${dayName(r.day)}`;
  $('#rpClock').innerHTML = `${clock(r.now)} <small>${DESKS[dk].tzLabel}</small>`;
  const p = $('#rpPlay');
  p.innerHTML = playing ? `${icon('pause', 'ic-sm')}Pause` : `${icon('play', 'ic-sm')}${r.over ? 'Day over' : 'Play'}`;
  p.disabled = r.over;
  $('#rpBar [data-step]').disabled = r.over;
  $('#rpNext').hidden = !r.next;
  const el = $('#rpTime'), at = chosen ?? r.now;
  Object.assign(el, { min: r.start, max: r.end });
  el.value = at;
  el.setAttribute('aria-valuetext', clock(at));
  const goBtn = $('#rpGo'), far = chosen != null && Math.abs(chosen - r.now) >= MIN;
  goBtn.hidden = !far;
  if (far) goBtn.textContent = chosen < r.now ? `Go back to ${clock(chosen)}` : `Skip to ${clock(chosen)}`;
  const tries = r.tries.map((t, i) => `<button type="button" class="chip" data-try="${i}" aria-pressed="${i === r.cur}" title="${t.from ? `From attempt ${t.from[0] + 1} at ${clock(t.from[1])}` : 'From the start'}">Attempt ${i + 1} <b class="num ${tone(t.result)}">${money(t.result, dk, { sign: true })}</b></button>`).join('');
  if (tries !== drawnTries) { drawnTries = tries; $('#rpTries').innerHTML = tries; }
  $('#rpTries').hidden = r.tries.length < 2 && !S.pf[dk].journal.length && !S.pf[dk].pos.length;
  const acts = r.acts.map(([t, kind, text]) => `<li><b class="num">${clock(t)}</b><span>${esc(text)}</span>${kind === 'command' ? `<button type="button" class="btn-link" data-redo="${t}" title="Go back to ${clock(t)}, before this">Redo</button>` : ''}</li>`).reverse().join('')
    || '<li class="faint">Nothing yet. Place an order below, then press Play.</li>';
  if (acts !== drawnActs || !$('#rpActs').childElementCount) { drawnActs = acts; $('#rpActs').innerHTML = acts; }
  if (S.view === 'terminal' && r.path.length > 1) {
    lineChart($('#rpChart'), {
      series: [{ name: r.sym, points: r.path.map(([x, y]) => ({ x, y })), color: 'var(--c1)', width: 1.6 }], zero: false, height: 190, tz: tz(), xMax: r.end,
      yFmt: v => px(v, dk), readout: $('#rpRead'), minSpan: r.path[0][1] * 0.002,
      vmarkers: r.acts.filter(a => a[1] !== 'alert').map(([x]) => ({ x, label: '', color: 'var(--brass)' })),
      ariaLabel: `${r.sym} from ${clock(r.path[0][0])} to ${clock(r.now)}, last ${px(r.path[r.path.length - 1][1], dk)}. Dashed lines mark what you did.`,
    });
  }
}

// ------------------------------------------------------------------ looking back
/** What closing a trade early was worth, in words. */
export function heldWords(x, dk) {
  const d = x.pl - x.held, kept = money(Math.abs(d), dk);
  return Math.abs(d) < 1 ? 'Waiting for the close would have made no difference.' : d > 0 ? `Closing when you did was better by ${kept}.` : `Waiting for the close would have been better by ${kept}.`;
}

async function review() {
  pause();
  let d;
  try { d = await api('POST', '/api/replay/finish', {}); } catch (e) { toast(e.message, { kind: 'warn' }); return; }
  const r = S.replay, dk = r.desk, best = d.scores.reduce((a, s, i) => (s.result > d.scores[a].result ? i : a), 0), first = d.scores[0];
  const held = d.scores.flatMap((s, i) => s.held.map(x => ({ ...x, i }))).filter((x, k, l) => l.findIndex(y => y.id === x.id && y.t1 === x.t1 && y.pl === x.pl) === k);
  const traded = d.scores.some(s => s.trades || s.open);
  await dialog({
    title: `How it went: ${r.sym}, ${dayName(r.day)}`, wide: true, cancel: '', confirm: 'Back to the session',
    body: !traded ? '<p>You did not trade in this session yet. Place an order, let the clock run, then come back here.</p>' : `
      ${d.scores.length > 1 ? `<p class="rv-say">${best === 0 ? 'Your first attempt did best.' : `Attempt ${best + 1} did best: ${money(d.scores[best].result - first.result, dk)} more than the first.`}</p>` : ''}
      <div class="ws-body free"><table class="tbl"><thead><tr><th class="l" scope="col">Attempt</th><th scope="col">Result</th><th scope="col" title="Largest fall from a previous high">Worst dip</th><th scope="col">Trades</th><th scope="col">Charges</th></tr></thead><tbody>
      ${d.scores.map((s, i) => `<tr><td class="l"><i class="rp-key" style="background:${LINES[i]}"></i>${i + 1} <span class="faint">${s.from ? `from ${clock(s.from[1])}` : 'from the start'}${s.open ? `, ${s.open} still open` : ''}</span></td>
        <td class="${tone(s.result)}"><b>${money(s.result, dk, { sign: true })}</b></td><td>${s.worst ? money(s.worst, dk) : '—'}</td><td>${s.trades}</td><td>${money(s.fees, dk)}</td></tr>`).join('')}</tbody></table></div>
      <div class="chart-box mt" id="rpCompare"></div><div class="chart-readout" id="rpCompareRead"></div>
      ${held.length ? `<h3 class="eyebrow mt">If you had waited for the close</h3><ul class="rp-held">${held.slice(0, 8).map(x => `<li><b>${clock(x.t1)}</b> Closed ${esc(x.name)}: <b class="${tone(x.pl)}">${money(x.pl, dk, { sign: true })}</b>, against <b class="${tone(x.held)}">${money(x.held, dk, { sign: true })}</b> at the close. ${heldWords(x, dk)}</li>`).join('')}</ul>` : ''}
      <p class="faint mt-s">${esc(r.about)}. One session says little about a strategy: luck decides much of it.</p>`,
    onOpen: dlg => {
      const box = dlg.querySelector('#rpCompare'), series = d.scores.map((s, i) => ({ name: `Attempt ${i + 1}`, points: s.curve.map(([x, y]) => ({ x, y })), color: LINES[i] })).filter(s => s.points.length > 1);
      if (!box || !series.length) return;
      series.sort((a, b) => b.points.length - a.points.length);
      lineChart(box, { series, tz: tz(), height: 190, yFmt: v => money(v, dk), readout: dlg.querySelector('#rpCompareRead'), ariaLabel: `Result of each attempt over the session: ${d.scores.map((s, i) => `attempt ${i + 1} ${money(s.result, dk, { sign: true })}`).join(', ')}` });
    },
  });
}

// commands on the practice desk bring the timeline and the results along
on('practice', d => { if (S.replay && d.replay) { take({ replay: d.replay }); draw(); } });
