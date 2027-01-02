// Boot, routing, the menus of the top bar (feed, funds, account), settings and timers. What moves in the bar is in bar.js.
import { S, on, getPref, setPref, curDesk, emit } from './state.js';
import { api, serverNow } from './api.js';
import { deskMetrics, todayResult } from './pricing.js';
import { pollActive, pollAux, warm, pollingPaused, feedStatus, loadHealth, pace, POLL_AUX_MS, streaming, stopStream, refreshText } from './market.js';
import { adopt, sync, showUnseenNotices } from './persist.js';
import { setDesk } from './trade.js';
import { initWatchlist, renderWatchlist } from './watchlist.js';
import { initPicker, openPicker, preparePicker, setPickerLabel } from './picker.js';
import { initBar, drawBar, pageChanged, morph, limitUsed } from './bar.js';
import { initTerminal, selectInstrument, renderTerminal, onChainData, tickTerminal, renderWorkspace, updateChart, exitAllFlow } from './terminal.js';
import { updateTicket, loadPreset, presetList } from './ticket.js';
import { renderNotices, renderChain } from './chain.js';
import { bindMenu, bindPopover, dialog, toast, setSound, soundEnabled, unlockAudio } from './ui.js';
import { $, $$, esc, icon, money, timeIn, ago, tone, DESKS, expiryLong, setHtml, setText, setAttr, deviceCalm } from './util.js';

const TITLES = { terminal: 'Terminal', portfolio: 'Portfolio', analytics: 'Analytics', journal: 'Journal', account: 'Account' };
// every view but the terminal is a module of its own, loaded when it is first opened (or when the page is idle)
const LOAD = { portfolio: () => import('./portfolio.js'), analytics: () => import('./analytics.js'), journal: () => import('./journal.js'), account: () => import('./account.js') };
const loaded = {};
async function openView(view) {
  const box = $(`#view-${view}`);
  if (!loaded[view]) {
    const wait = setTimeout(() => { if (!box.childElementCount) box.innerHTML = '<p class="faint" role="status">Loading…</p>'; }, 150);
    try { loaded[view] = await LOAD[view](); }
    catch { box.innerHTML = '<div class="empty"><h3>This page could not be loaded</h3><p>Check that the server is running, then reload.</p></div>'; return; }
    finally { clearTimeout(wait); }
  }
  if (S.view === view) loaded[view].render();
}
/** Pass an event on to the view on screen, if it wants to know. */
const tellView = what => { const m = loaded[S.view]; if (m && m[what]) m[what](); };
let firstRoute = true;

// ------------------------------------------------------------------ router
async function route() {
  const r = (location.hash.match(/^#\/(\w+)/) || [])[1];
  const view = TITLES[r] ? r : 'terminal';
  const changed = view !== S.view, first = firstRoute;
  firstRoute = false;
  const settle = () => {
    if (!first && changed && S.view === view) {
      const h = document.querySelector(`#view-${view} h1`);
      if (h) { h.tabIndex = -1; h.focus({ preventScroll: true }); }
      window.scrollTo({ top: 0 });
    }
    pageChanged();
  };
  const show = () => {
    S.view = view;
    $$('.view').forEach(v => { v.hidden = v.dataset.view !== view; });
    $$('[data-route]').forEach(a => { if (a.dataset.route === view) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
    document.title = `${TITLES[view]} · Paper Desk`;
    if (view !== 'terminal' && !S.viewDesk) S.viewDesk = curDesk();
    if (view === 'terminal') { renderWorkspace(); updateTicket(); settle(); }
    else if (loaded[view]) { loaded[view].render(); settle(); }
    else { pageChanged(); return openView(view).then(settle); }      // opened before it was loaded: no transition, it may take a while
  };
  if (!first && changed && (view === 'terminal' || loaded[view])) morph(show);
  else await show();
}

// ------------------------------------------------------------------ top bar
function applyTheme(t) {
  document.documentElement.setAttribute('data-theme', t);
  const next = t === 'dark' ? 'light' : 'dark';
  setText($('#themeLabel'), `Switch to ${next} theme`);
  $('#themeBtn').title = `Switch to ${next} theme`;
}
function toggleTheme() {
  const t = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  setPref('theme', t);
  morph(() => {
    applyTheme(t);
    updateChart(true);
    if (S.view === 'portfolio' || S.view === 'analytics') tellView('render');      // their charts take colours from the theme
    updateTicket();
  });
}
function renderSound() {
  const onNow = soundEnabled();
  const b = $('#soundBtn');
  b.setAttribute('aria-pressed', String(onNow));
  b.title = onNow ? 'Sound alerts on' : 'Sound alerts off';
}

function toggleSound() { setSound(!soundEnabled()); renderSound(); }

/** Animation: as the device asks (the default), always, or as little as possible. */
const motionPref = () => { const m = getPref('motion'); return m === 'full' || m === 'less' ? m : 'auto'; };
function setMotion(m) {
  setPref('motion', m);
  if (m === 'auto') document.documentElement.removeAttribute('data-motion'); else document.documentElement.setAttribute('data-motion', m);
  $$('#acctMenu [data-motion]').forEach(b => b.setAttribute('aria-checked', String(b.dataset.motion === m)));
}

function updateFeedPill() {
  const st = feedStatus(S.und), ch = st.ch, age = ch ? ago(serverNow() - (ch.data_time || ch.server_time)) : '';
  setAttr($('#feedDot'), 'class', 'dot ' + st.state);
  setText($('#feedLabel'), st.label);
  setText($('#feedAge'), age);
  setAttr($('#feedBtn'), 'aria-label', `Market data: ${st.label}${age ? ', ' + age : ''}. Show source details.`);
}

function renderFeedPop() {
  const st = feedStatus(S.und), ch = st.ch, dk = curDesk(), pop = $('#feedPop');
  const STATE_TEXT = {
    live: 'Prices from the exchange, refreshed all the time.',
    closed: 'Exchange data from the last session. The market is closed, so these prices are not moving.',
    model: 'Black-Scholes prices anchored to a live spot price. These are estimates, not exchange quotes.',
    stale: 'The feed is not refreshing. Values shown are the last good data.',
    loading: 'Loading market data…', error: 'No market data could be loaded.',
    replay: S.replay ? `${esc(S.replay.about)}. This is a past session, for practice.` : '',
  };
  const prov = S.health && S.health.providers ? S.health.providers.map(p =>
    `<span class="badge ${p.available && !p.fails ? 'live' : p.available ? 'stale' : 'error'}" title="${esc(p.last_error || 'Responding normally')}">${esc(p.name)}: ${p.available && !p.fails ? 'no recent errors' : p.available ? 'retrying' : 'paused after errors'}</span>`).join('') : '<span class="faint">Checking providers…</span>';
  setHtml(pop, `<h3><span class="dot ${st.state}"></span>${esc(S.und)} · ${esc(st.label)}</h3>
    <p class="pop-note mt-0">${STATE_TEXT[st.state]}</p>
    ${ch ? `<dl class="kv mt-s">
      <dt>Source</dt><dd>${esc(ch.source)}</dd>
      <dt>Data as of</dt><dd>${esc(timeIn(ch.data_time || ch.server_time, dk, true))} (${esc(ago(serverNow() - (ch.data_time || ch.server_time)))})</dd>
      <dt>Spot</dt><dd>${esc(ch.spot_source)}${ch.spot_time ? ` · ${esc(timeIn(ch.spot_time, dk))}` : ''}</dd>
      <dt>Marks</dt><dd>${esc(ch.methods ? ch.methods.mark : '')}</dd>
      <dt>Implied vol</dt><dd>${esc(ch.methods ? ch.methods.iv : '')}</dd>
      <dt>Greeks</dt><dd>${esc(ch.methods ? ch.methods.greeks : '')}</dd>
      <dt>Session</dt><dd>${esc(ch.session ? ch.session.label : '')}${ch.session && ch.session.next_ts ? ` · ${ch.session.state === 'open' ? 'closes' : 'opens'} ${esc(expiryLong(ch.session.next_ts, dk))}` : ''}</dd>
      <dt>Refresh</dt><dd>${S.replay ? 'Follows the clock of the session' : refreshText().replace(/^./, c => c.toUpperCase())}.</dd>
    </dl>${st.err ? `<p class="pop-note neg">Last refresh failed: ${esc(st.err.msg)}</p>` : ''}` : ''}
    <div class="provider-list" aria-label="Data providers">${prov}</div>
    <p class="pop-note">${esc(sourceNote())} Providers that fail are paused briefly and retried.</p>`);
}

/** Who the prices come from in general: brokers set up on the server, or the public feeds. */
function sourceNote() {
  const x = (S.health && S.health.india) || {}, on = x.brokers || [], rest = 'Crypto and gold: Delta India, Bybit, Deribit, Binance and Yahoo Finance.';
  if (on.length) return `Indian prices come from ${on.join(', then ')}${x.only ? ' and nowhere else' : ', else from the public feeds'}. ${rest}`;
  return `Indian prices come from public feeds: NSE's website, Yahoo Finance, Upstox's open price history and the daily files of NSE and BSE.${x.sign_in ? ' Zerodha is set up on this server but not signed in today.' : ''} ${rest}`;
}

let savedAt = 0;
function renderSaveState({ state }) {
  const el = $('#saveState');
  if (!el.childElementCount) el.innerHTML = '<svg class="ic ic-sm" viewBox="0 0 24 24" aria-hidden="true"><path pathLength="1" d="M5 12.5l4.5 4.5L19 7"/></svg><span class="txt"></span>';
  el.classList.toggle('saving', state === 'saving');      // the tick draws itself when it goes
  setText(el.querySelector('.txt'), state === 'saving' ? 'Saving…' : 'Saved');
  if (state === 'saving') { el.title = ''; return; }
  savedAt = Date.now();
  el.title = `Everything is saved to your account (${new Date(savedAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })})`;
}

function renderAccount() {
  const u = S.user, initials = (u.display_name || u.username).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase();
  $('#acctAvatar').textContent = initials;
  $('#acctBtn').setAttribute('aria-label', `Account menu for ${u.display_name}${u.is_guest ? ' (demo)' : ''}`);
  const mo = motionPref(), rad = (v, l) => `<button type="button" role="menuitemradio" data-motion="${v}" aria-checked="${v === mo}">${l}</button>`;
  $('#acctMenu').innerHTML = `
    <div class="menu-head"><b>${esc(u.display_name)}</b><span>${esc(u.username)}${u.is_guest ? ' · <span class="badge brass">Demo</span>' : ''}</span></div>
    ${u.is_guest ? `<button type="button" role="menuitem" data-act="upgrade">${icon('save')}Save demo as an account…</button>` : ''}
    <button type="button" role="menuitem" data-act="account">${icon('user')}Account and security</button>
    <button type="button" role="menuitem" data-act="rules">${icon('shield')}Risk rules…</button>
    <button type="button" role="menuitem" data-act="capital">${icon('wallet')}Starting capital…</button>
    <button type="button" role="menuitem" data-act="theme" class="bar-only">${icon('moon')}Switch light or dark</button>
    <button type="button" role="menuitem" data-act="sound" class="bar-only">${icon('sound')}Sound on or off</button>
    <button type="button" role="menuitem" data-act="costs">${icon('sliders')}Trading charges…</button>
    <button type="button" role="menuitem" data-act="reset" class="danger">${icon('reset')}Reset a desk…</button>
    <div class="sep" role="separator"></div>
    <div class="menu-set" role="group" aria-label="Animation"><span aria-hidden="true">Animation</span><div class="seg">${rad('auto', 'Auto')}${rad('full', 'Full')}${rad('less', 'Less')}</div>
      ${deviceCalm() ? '<small>This device asks for less motion, so Auto keeps still.</small>' : ''}</div>
    <div class="sep" role="separator"></div>
    <button type="button" role="menuitem" data-act="keys">${icon('info')}Keyboard shortcuts</button>
    <button type="button" role="menuitem" data-act="logout">${icon('logout')}Sign out</button>`;
}

async function accountAction(act) {
  if (act === 'logout') {
    if (S.user.is_guest && !(await dialog({
      title: 'Leave this demo?',
      body: '<p>A demo has no password, so <b>you cannot get back into it</b> after signing out, and it will be deleted later. Save it as an account first if you want to keep it.</p>',
      confirm: 'Sign out anyway', cancel: 'Stay', tone: 'danger', focus: 'cancel', returnFocus: $('#acctBtn'),
    }))) return;
    try { await api('POST', '/api/auth/logout'); } finally { location.href = '/login'; }
  } else if (act === 'upgrade') upgradeFlow();
  else if (act === 'account') location.hash = '#/account';
  else if (act === 'rules') rulesFlow();
  else if (act === 'keys') keysHelp();
  else if (act === 'capital') capitalFlow();
  else if (act === 'costs') costsFlow();
  else if (act === 'theme') toggleTheme();
  else if (act === 'sound') { toggleSound(); toast(soundEnabled() ? 'Sounds are on.' : 'Sounds are off.', { kind: 'info', timeout: 2500 }); }
  else if (act === 'reset') resetFlow();
}

export function upgradeFlow() {
  let code = null;
  dialog({
    title: 'Save your demo account',
    body: `<p>Choose a username and password to keep this demo's balances, positions and journal. You can then sign in from any browser that can reach this Paper Desk server.</p>
      <label class="field mt">Username or email<input class="input" name="username" autocomplete="username" required minlength="3" maxlength="64"></label>
      <label class="field">Display name (optional)<input class="input" name="display_name" autocomplete="name" maxlength="40"></label>
      <label class="field">Password<input class="input" name="password" type="password" autocomplete="new-password" required minlength="8" maxlength="256">
        <span class="field-hint">At least 8 characters.</span></label>`,
    confirm: 'Save account', focus: 'first', returnFocus: $('#acctBtn'),
    onSubmit: async fd => {
      const username = String(fd.get('username') || '').trim(), password = String(fd.get('password') || '');
      if (username.length < 3) throw new Error('Enter a username of at least 3 characters.');
      if (password.length < 8) throw new Error('The password must be at least 8 characters.');
      const d = await api('POST', '/api/auth/upgrade', { username, password, display_name: String(fd.get('display_name') || '').trim() });
      S.user = d.user; code = d.recovery_code; renderAccount();
    },
  }).then(async ok => {
    if (!ok || !code) return;
    await (await LOAD.account()).showRecovery(code);
    if (S.view === 'account') tellView('render');
  });
}

function deskRadios(name, sel) {
  return `<fieldset class="radio-row" aria-label="Desk"><legend class="sr-only">Desk</legend>${['IN', 'GL'].map(d => `<label class="check">
    <input type="radio" name="${name}" value="${d}" ${d === sel ? 'checked' : ''}> ${DESKS[d].name} (${DESKS[d].code})</label>`).join('')}</fieldset>`;
}

function capitalFlow() {
  const dk0 = curDesk();
  dialog({
    title: 'Change starting capital',
    body: `<p>Starting capital is the baseline for your returns. Changing it adds or removes the difference from the desk's cash; positions and the journal are unchanged.</p>
      ${deskRadios('desk', dk0)}
      <label class="field mt">New starting capital<input class="input num" name="amount" type="number" min="1" step="any" inputmode="decimal" required>
        <span class="field-hint" id="capHint"></span></label>`,
    confirm: 'Set starting capital', focus: 'input[name="amount"]', returnFocus: $('#acctBtn'),
    onOpen: dlg => {
      const hint = () => { const d = dlg.querySelector('input[name="desk"]:checked').value; dlg.querySelector('#capHint').textContent = `Currently ${money(S.pf[d].start, d)}; cash ${money(S.pf[d].cash, d)}.`; dlg.querySelector('input[name="amount"]').value = S.pf[d].start; };
      dlg.querySelectorAll('input[name="desk"]').forEach(r => r.addEventListener('change', hint));
      hint();
    },
    onSubmit: async fd => {
      const d = String(fd.get('desk')), v = parseFloat(fd.get('amount'));
      if (!(v > 0)) throw new Error('Enter an amount greater than zero.');
      if (v > 1e12) throw new Error('That amount is too large.');
      const diff = v - S.pf[d].start;
      if (S.pf[d].cash + diff < 0) throw new Error(`That would make the ${DESKS[d].name}'s cash negative.`);
      await setDesk(d, { start: v });
      toast(`${DESKS[d].name} starting capital set to ${money(v, d)} (cash ${diff >= 0 ? '+' : '−'}${money(Math.abs(diff), d)}).`, { kind: 'success' });
    },
  });
}

function costsFlow() {
  const { IN, GL, slippage_unquoted: slip } = S.costs, p = (v, dp = 4) => `${+(v * 100).toFixed(dp)}%`;
  dialog({
    title: 'Trading charges', wide: true,
    body: `<p>Charges make your results closer to real trading. They are taken from cash on every order and included in P&amp;L. Changing this affects new orders only.</p>
      <div class="cost-opts">${['IN', 'GL'].map(d => `<label class="check"><input type="checkbox" name="${d}" ${S.pf[d].costs !== false ? 'checked' : ''}> Include charges on the ${DESKS[d].name}</label>`).join('')}</div>
      <h3 class="eyebrow mt">INR desk</h3>
      <dl class="kv"><dt>Brokerage</dt><dd>₹${IN.brokerage} per order, also at expiry</dd><dt>STT</dt><dd>${p(IN.stt_sell)} of premium when selling; ${p(IN.stt_exercise)} of intrinsic value at expiry</dd>
        <dt>Exchange</dt><dd>NSE ${p(IN.exchange.NSE, 5)}, BSE ${p(IN.exchange.BSE, 5)} of premium</dd><dt>Stamp duty</dt><dd>${p(IN.stamp_buy)} of premium when buying</dd><dt>SEBI fee</dt><dd>₹10 per crore of premium</dd><dt>GST</dt><dd>${p(IN.gst)} of brokerage, exchange and SEBI charges</dd></dl>
      <h3 class="eyebrow mt">USD desk</h3>
      <dl class="kv"><dt>Options</dt><dd>${p(GL.option_taker)} of the index price (limit orders ${p(GL.option_maker)}), at most ${p(GL.option_cap)} of the option's price</dd>
        <dt>Settlement</dt><dd>${p(GL.delivery.BTC)} for BTC and ETH, ${p(GL.delivery_other)} for others, if in the money; none on daily options</dd><dt>Perpetuals</dt><dd>${p(GL.perp_taker)} of value (limit orders ${p(GL.perp_maker)})</dd></dl>
      <p class="faint mt-s">Typical retail rates: Zerodha for India, Bybit for crypto (also applied to gold), checked December 2026. Options nobody is quoting also fill ${p(slip)} worse than the model price.</p>`,
    confirm: 'Save', returnFocus: $('#acctBtn'),
    onSubmit: async fd => { for (const d of ['IN', 'GL']) if ((S.pf[d].costs !== false) !== fd.has(d)) await setDesk(d, { costs: fd.has(d) }); },
  });
}

function rulesFlow() {
  const row = d => { const l = S.pf[d].limits || {}; return `<h3 class="eyebrow mt">${DESKS[d].name}</h3><div class="bracket">
      <label class="field">Most to lose on one trade<input class="input num" name="${d}trade" type="number" min="0" step="any" inputmode="decimal" value="${esc(l.trade)}" placeholder="No limit"></label>
      <label class="field">Stop for the day after losing<input class="input num" name="${d}day" type="number" min="0" step="any" inputmode="decimal" value="${esc(l.day)}" placeholder="No limit"></label>
      <label class="field">Orders a day<input class="input num" name="${d}count" type="number" min="0" step="1" inputmode="numeric" value="${esc(l.count)}" placeholder="No limit"></label>
      <label class="field">Minutes to pause after a loss<input class="input num" name="${d}pause" type="number" min="0" max="1440" step="1" inputmode="numeric" value="${esc(l.pause)}" placeholder="None"></label></div>
      <label class="check"><input type="checkbox" name="${d}lock" ${l.lock ? 'checked' : ''}> Lock: I can tighten these at once, but loosen them only from tomorrow</label>
      ${S.pf[d].next ? '<p class="field-hint">Looser rules are waiting and take over tomorrow.</p>' : ''}`; };
  dialog({
    title: 'Risk rules',
    body: `<p>Your own limits. The server refuses a new trade that breaks one. You can always exit, and change the rules here.</p>${row('IN')}${row('GL')}
      <p class="faint mt-s">The daily limit counts trades closed today plus open positions. Leave a box empty for no limit.</p>`,
    confirm: 'Save rules', focus: 'first', returnFocus: $('#acctBtn'),
    onSubmit: async fd => {
      let said = '';
      for (const d of ['IN', 'GL']) {
        const v = k => { const t = String(fd.get(d + k) || '').trim(); if (t && !(+t > 0)) throw new Error('Enter amounts greater than zero, or leave the box empty.'); return t ? +t : null; };
        const limits = { trade: v('trade'), day: v('day'), count: Math.floor(v('count')) || null, pause: Math.floor(v('pause')) || null, lock: fd.has(d + 'lock') || null }, old = S.pf[d].limits || {};
        if (Object.keys(limits).some(k => limits[k] !== (old[k] ?? null))) said = (await setDesk(d, { limits })).message;
      }
      toast(!said || said === 'Saved.' ? 'Risk rules saved.' : said, { kind: 'success', timeout: 7000 });
    },
  });
}

function keysHelp() {
  const k = (keys, what) => `<dt>${keys.map(x => `<span class="kbd">${x}</span>`).join(' ')}</dt><dd>${what}</dd>`;
  dialog({ title: 'Keyboard shortcuts', cancel: '', confirm: 'Close', body: `<dl class="kv">${k(['/'], 'Search, or type a trade such as “sell 25300 ce 2” (also Ctrl K)')}${k(['1', '2', '3', '4'], 'Terminal, Portfolio, Analytics, Journal')}
    ${k(['A'], 'New alert')}${k(['D'], 'Switch between the INR and USD desks')}${k(['?'], 'This list')}${k(['←', '→'], 'Read a chart, or move between tabs and expiries')}${k(['Esc'], 'Close a menu or dialog')}</dl>` });
}
function shortcuts(e) {
  if (e.ctrlKey || e.metaKey || e.altKey || document.querySelector('dialog[open]') || /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) return;
  const view = { 1: 'terminal', 2: 'portfolio', 3: 'analytics', 4: 'journal' }[e.key];
  if (view) location.hash = '#/' + view;
  else if (e.key === '?') keysHelp();
  else if (S.view === 'terminal' && e.key.toLowerCase() === 'a') { e.preventDefault(); $('#mAlert').click(); }
  else if (S.view === 'terminal' && e.key.toLowerCase() === 'd') $('#mDesk').click();
}

/** What the box at the top can do besides opening instruments. */
async function strategy(id) {
  if (S.view !== 'terminal') location.hash = '#/terminal';
  try { await warm(S.und, S.active[S.und]); } catch { /* loadPreset says that the chain is not there */ }
  loadPreset(id);
}
function commands() {
  const page = (id, n) => ({ icon: id, label: `Go to ${TITLES[id]}`, hint: String(n), words: 'open page', run: () => { location.hash = '#/' + id; } });
  const onTerminal = fn => () => { if (S.view !== 'terminal') location.hash = '#/terminal'; setTimeout(fn, 60); };
  const live = !S.replay, dk = curDesk(), other = DESKS[dk === 'IN' ? 'GL' : 'IN'], held = S.pf[dk].pos.length;
  const act = (id, label, ic, words = '') => ({ icon: ic, label, words, run: () => accountAction(id) });
  return [
    S.features.replay && live && { icon: 'history', label: 'Time Machine: practise on a past session', words: 'replay', quick: true, run: onTerminal(() => import('./replay.js').then(m => m.open())) },
    S.features.finder && { icon: 'bulb', label: 'Find a strategy for my view', words: 'finder idea', quick: true, run: onTerminal(() => import('./finder.js').then(m => m.open())) },
    { icon: 'bell', label: 'New price alert', hint: 'A', words: 'set notify', quick: true, run: onTerminal(() => $('#mAlert').click()) },
    live && { icon: 'swap', label: `Switch to the ${other.name}`, hint: 'D', words: other.scope, quick: true, run: onTerminal(() => $('#mDesk').click()) },
    held && { icon: 'x', label: 'Exit all positions…', words: 'close square off', quick: true, run: onTerminal(() => exitAllFlow(dk)) },
    page('terminal', 1), page('portfolio', 2), page('analytics', 3), page('journal', 4),
    ...presetList().map(([id, label]) => ({ icon: 'layers', label, hint: 'Strategy', words: 'strategy preset', run: () => strategy(id) })),
    live && { icon: 'candles', label: 'Show or hide the chart', words: 'tradingview candles', run: onTerminal(() => $('#mChart').click()) },
    act('rules', 'Risk rules', 'shield', 'daily loss limit lock'), act('capital', 'Starting capital', 'wallet', 'funds money'), act('costs', 'Trading charges', 'sliders', 'brokerage fees costs'), act('account', 'Account and security', 'user', 'password profile'),
    act('theme', 'Switch light or dark theme', 'moon', 'colour mode'), act('sound', soundEnabled() ? 'Turn sound off' : 'Turn sound on', 'sound', 'mute audio'), act('keys', 'Keyboard shortcuts', 'info', 'help keys'),
  ].filter(Boolean);
}

function walletPop() {
  const dk = curDesk(), m = deskMetrics(dk), t = todayResult(dk), lim = S.pf[dk].limits || {}, used = limitUsed(dk, t.total), sum = v => `<dd class="${tone(v)}">${money(v, dk, { sign: true })}</dd>`;
  $('#walletPop').innerHTML = `<h3>${DESKS[dk].name}</h3><dl class="kv"><dt>Cash</dt><dd>${money(m.cash, dk)}</dd><dt>Margin in use</dt><dd>${money(m.margin, dk)}</dd>
    <dt>Available</dt><dd><b>${money(m.available, dk)}</b></dd><dt>Open P&amp;L</dt><dd>${money(m.upl, dk, { sign: true })}</dd><dt>Equity</dt><dd>${money(m.eq, dk)}</dd>
    </dl><h3 class="mt">Today</h3><dl class="kv"><dt>Closed trades</dt>${sum(t.closed)}<dt>Open positions</dt>${sum(t.open)}<dt>Result</dt>${sum(t.total)}
    ${lim.day ? `<dt>Loss limit</dt><dd>${money(lim.day, dk)}, ${Math.round(used * 100)}% used</dd>` : ''}</dl>
    ${lim.day || S.replay ? '' : '<p class="pop-note">The ring beside today\'s result fills as you use up a daily loss limit. <button type="button" class="btn-link" data-act="rules">Set a limit</button></p>'}<p class="pop-note">Resting limit orders do not set funds aside; they are checked when they fill.</p>`;
}

function resetFlow() {
  const dk0 = curDesk();
  dialog({
    title: 'Reset a desk',
    body: `<p>Resetting closes nothing at market: it <b>deletes</b> the desk's open positions, pending orders and alerts, sets cash back to the starting capital, zeroes realised P&amp;L and clears equity history. The journal is kept.</p>
      ${deskRadios('desk', dk0)}<p class="faint mt-s">This can't be undone.</p>`,
    confirm: 'Reset desk', tone: 'danger-solid', focus: 'cancel', returnFocus: $('#acctBtn'),
    onSubmit: async fd => {
      const d = String(fd.get('desk'));
      await setDesk(d, { reset: true });
      toast(`${DESKS[d].name} reset to ${money(S.pf[d].start, d)}.`, { kind: 'info' });
    },
  });
}

// ------------------------------------------------------------------ boot
async function boot() {
  applyTheme(document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light');
  renderSound();
  let me, ins, pf;
  warm(getPref('und') || 'NIFTY');
  try {
    [me, ins, pf] = await Promise.all([api('GET', '/api/auth/me'), api('GET', '/api/instruments'), api('GET', '/api/portfolio')]);
  } catch (e) {
    if (e.status === 401) return;
    $('#main').innerHTML = `<section class="panel"><div class="empty"><h3>Paper Desk couldn't load your desk</h3><p>${esc(e.message)}</p>
      <button type="button" class="btn btn-primary" id="bootRetry">${icon('refresh', 'ic-sm')}Try again</button></div></section>`;
    $('#bootRetry').addEventListener('click', () => location.reload());
    return;
  }
  S.user = me.user;
  S.instruments = ins.instruments;
  S.costs = ins.costs;
  S.features = ins.features || {};
  ins.instruments.forEach(i => { S.inst[i.sym] = i; });
  adopt('IN', pf.portfolios.IN);
  adopt('GL', pf.portfolios.GL);
  const saved = getPref('und');
  S.und = S.inst[saved] ? saved : 'NIFTY';
  S.viewDesk = curDesk();

  renderAccount();
  bindMenu($('#acctBtn'), $('#acctMenu'));
  $('#acctMenu').addEventListener('click', e => { const b = e.target.closest('[data-act]'); if (b) accountAction(b.dataset.act); });
  const funds = bindPopover([$('#wallet'), $('#today')], $('#walletPop'), { onOpen: walletPop });
  $('#walletPop').addEventListener('click', e => { const b = e.target.closest('[data-act]'); if (b) { funds.close(); accountAction(b.dataset.act); } });
  $('#acctMenu').addEventListener('click', e => { const b = e.target.closest('[data-motion]'); if (b) setMotion(b.dataset.motion); });
  bindPopover($('#feedBtn'), $('#feedPop'), { onOpen: () => { renderFeedPop(); loadHealth().then(() => { if (!$('#feedPop').hidden) renderFeedPop(); }); } });
  $('#themeBtn').addEventListener('click', toggleTheme);
  $('#soundBtn').addEventListener('click', toggleSound);
  $('#dockSearch').addEventListener('click', openPicker);

  unlockAudio();
  initWatchlist(selectInstrument);
  initPicker(selectInstrument, commands, () => { if (S.view !== 'terminal') location.hash = '#/terminal'; });
  initTerminal();
  initBar();
  setPickerLabel();
  renderTerminal();
  showUnseenNotices();
  if (getPref('costsNote') !== '1') {
    setPref('costsNote', '1');
    if (['IN', 'GL'].some(d => S.pf[d].journal.length || S.pf[d].pos.length)) {
      toast('New orders now include brokerage, taxes and exchange charges, as in real trading. You can see the rates or switch them off.', { kind: 'info', timeout: 15000, action: { label: 'See charges', fn: costsFlow } });
    }
  }

  if (deviceCalm() && motionPref() === 'auto' && getPref('motionNote') !== '1') {      // said once: otherwise nobody would know why nothing moves
    setPref('motionNote', '1');
    toast('This device asks for less motion, so animations are off. You can turn them on for Paper Desk alone, and change it later in the account menu.', { kind: 'info', timeout: 15000, action: { label: 'Turn on', fn: () => setMotion('full') } });
  }

  on('chain', d => {
    if (d.sym === S.und) onChainData();
    updateFeedPill();
    tellView('update');
  });
  on('chain-same', () => { updateFeedPill(); if (S.basket.length) updateTicket(); });
  on('chain-error', () => { renderNotices(); renderChain(); updateFeedPill(); });
  on('aux', () => { updateTicket(); tellView('update'); });
  on('portfolio', () => {
    renderWorkspace(); updateTicket(); drawBar();
    tellView('refresh');
  });
  on('equity', () => tellView('renderEquity'));
  on('watchlist', renderWatchlist);
  on('instrument', () => { renderWatchlist(); S.viewDesk = curDesk(); drawBar(); updateFeedPill(); });
  on('save-status', renderSaveState);
  renderSaveState({ state: 'saved' });

  window.addEventListener('hashchange', route);
  route();
  drawBar();
  updateFeedPill();

  pollActive();
  pollAux();
  document.addEventListener('keydown', shortcuts);
  const next = () => setTimeout(() => { if (!streaming() && !pollingPaused()) pollActive(); next(); }, pace());
  next();
  setInterval(() => { if (!pollingPaused()) pollAux(); }, POLL_AUX_MS);
  let beat = 0;
  setInterval(() => { if (!document.hidden || ++beat % 4 === 0) sync(); }, 4000);   // every 16 s in the background, for notifications
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stopStream();
    else { sync(); pollActive(); pollAux(); }
  });
  setInterval(() => {
    if (document.hidden) return;
    tickTerminal();
    updateFeedPill();
    drawBar();
    if (!$('#feedPop').hidden) renderFeedPop();
    tellView('update');
  }, 1000);
  window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });   // back/forward cache
  emit('ready');
  if (me.practice) import('./replay.js').then(m => m.offerResume(me.practice));
  // the other views load once the page is at rest, so they open at once
  const idle = window.requestIdleCallback || (f => setTimeout(f, 1500));
  setTimeout(() => idle(() => Promise.all(Object.entries(LOAD).map(([k, f]) => f().then(m => { loaded[k] = m; }))).catch(() => {})), 1500);
  setTimeout(() => idle(preparePicker), 1000);
}

boot();
