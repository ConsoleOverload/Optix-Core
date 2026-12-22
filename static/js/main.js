// Boot, routing, top bar (feed status, wallet, save state, theme, sound, account) and timers.
import { S, on, getPref, setPref, curDesk, emit } from './state.js';
import { api, serverNow } from './api.js';
import { deskMetrics, margin } from './pricing.js';
import { pollActive, pollAux, prefetch, pollingPaused, feedStatus, loadHealth, POLL_ACTIVE_MS, POLL_AUX_MS } from './market.js';
import { flushSaves, retrySaves, hasUnsaved, isLeaving, saveOnUnload, adopt, sync, showUnseenNotices, recordEquity } from './persist.js';
import { resetDesk, setCosts, setStartCapital } from './trade.js';
import { initPicker, setPickerLabel } from './picker.js';
import { initTerminal, selectInstrument, renderTerminal, onChainData, tickTerminal, renderWorkspace, updateChart } from './terminal.js';
import { updateTicket } from './ticket.js';
import { renderNotices, renderChain } from './chain.js';
import { renderPortfolio, updatePortfolio } from './portfolio.js';
import { renderAnalytics, refreshAnalytics } from './analytics.js';
import { renderJournal } from './journal.js';
import { bindMenu, bindPopover, dialog, toast, setSound, soundEnabled } from './ui.js';
import { $, $$, esc, icon, money, timeIn, ago, DESKS, expiryLong } from './util.js';

const TITLES = { terminal: 'Terminal', portfolio: 'Portfolio', analytics: 'Analytics', journal: 'Journal' };
const VIEWS = { portfolio: renderPortfolio, analytics: renderAnalytics, journal: renderJournal };
let firstRoute = true;

// ------------------------------------------------------------------ router
function route() {
  const r = (location.hash.match(/^#\/(\w+)/) || [])[1];
  const view = TITLES[r] ? r : 'terminal';
  const changed = view !== S.view;
  S.view = view;
  $$('.view').forEach(v => { v.hidden = v.dataset.view !== view; });
  $$('[data-route]').forEach(a => { if (a.dataset.route === view) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
  document.title = `${TITLES[view]} · Paper Desk`;
  if (view !== 'terminal' && !S.viewDesk) S.viewDesk = curDesk();
  if (VIEWS[view]) VIEWS[view]();
  if (view === 'terminal') { renderWorkspace(); updateTicket(); }
  if (!firstRoute && changed) {
    const h = document.querySelector(`#view-${view} h1`);
    if (h) { h.tabIndex = -1; h.focus({ preventScroll: true }); }
    window.scrollTo({ top: 0 });
  }
  firstRoute = false;
}

// ------------------------------------------------------------------ top bar
function applyTheme(t) {
  document.documentElement.setAttribute('data-theme', t);
  const next = t === 'dark' ? 'light' : 'dark';
  $('#themeBtn').innerHTML = `${icon(t === 'dark' ? 'sun' : 'moon')}<span class="sr-only">Switch to ${next} theme</span>`;
  $('#themeBtn').title = `Switch to ${next} theme`;
}
function toggleTheme() {
  const t = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  setPref('theme', t);
  applyTheme(t);
  updateChart(true);
  if (S.view === 'portfolio') renderPortfolio();
  if (S.view === 'analytics') renderAnalytics();
  updateTicket();
}
function renderSound() {
  const onNow = soundEnabled();
  const b = $('#soundBtn');
  b.setAttribute('aria-pressed', String(onNow));
  b.innerHTML = `${icon(onNow ? 'sound' : 'mute')}<span class="sr-only">Sound alerts</span>`;
  b.title = onNow ? 'Sound alerts on' : 'Sound alerts off';
}

function updateFeedPill() {
  const st = feedStatus(S.und), ch = st.ch;
  $('#feedDot').className = 'dot ' + st.state;
  $('#feedLabel').textContent = st.label;
  $('#feedAge').textContent = ch ? ago(serverNow() - (ch.data_time || ch.server_time)) : '';
  $('#feedBtn').setAttribute('aria-label', `Market data: ${st.label}${ch ? ', ' + ago(serverNow() - (ch.data_time || ch.server_time)) : ''}. Show source details.`);
}

function renderFeedPop() {
  const st = feedStatus(S.und), ch = st.ch, dk = curDesk(), pop = $('#feedPop');
  const STATE_TEXT = {
    live: 'Exchange data, refreshed by polling.',
    closed: 'Exchange data from the last session. The market is closed, so these prices are not moving.',
    model: 'Black-Scholes prices anchored to a live spot price. These are estimates, not exchange quotes.',
    stale: 'The feed is not refreshing. Values shown are the last good data.',
    loading: 'Loading market data…', error: 'No market data could be loaded.',
  };
  const prov = S.health && S.health.providers ? S.health.providers.map(p =>
    `<span class="badge ${p.available && !p.fails ? 'live' : p.available ? 'stale' : 'error'}" title="${esc(p.last_error || 'Responding normally')}">${esc(p.name)}: ${p.available && !p.fails ? 'no recent errors' : p.available ? 'retrying' : 'paused after errors'}</span>`).join('') : '<span class="faint">Checking providers…</span>';
  pop.innerHTML = `<h3><span class="dot ${st.state}"></span>${esc(S.und)} · ${esc(st.label)}</h3>
    <p class="pop-note mt-0">${STATE_TEXT[st.state]}</p>
    ${ch ? `<dl class="kv mt-s">
      <dt>Source</dt><dd>${esc(ch.source)}</dd>
      <dt>Data as of</dt><dd>${esc(timeIn(ch.data_time || ch.server_time, dk, true))} (${esc(ago(serverNow() - (ch.data_time || ch.server_time)))})</dd>
      <dt>Spot</dt><dd>${esc(ch.spot_source)}${ch.spot_time ? ` · ${esc(timeIn(ch.spot_time, dk))}` : ''}</dd>
      <dt>Marks</dt><dd>${esc(ch.methods ? ch.methods.mark : '')}</dd>
      <dt>Implied vol</dt><dd>${esc(ch.methods ? ch.methods.iv : '')}</dd>
      <dt>Greeks</dt><dd>${esc(ch.methods ? ch.methods.greeks : '')}</dd>
      <dt>Session</dt><dd>${esc(ch.session ? ch.session.label : '')}${ch.session && ch.session.next_ts ? ` · ${ch.session.state === 'open' ? 'closes' : 'opens'} ${esc(expiryLong(ch.session.next_ts, dk))}` : ''}</dd>
      <dt>Refresh</dt><dd>Polled every ${POLL_ACTIVE_MS / 1000} s (server cache up to 8 s). Not a tick-by-tick stream.</dd>
    </dl>${st.err ? `<p class="pop-note neg">Last refresh failed: ${esc(st.err.msg)}</p>` : ''}` : ''}
    <div class="provider-list" aria-label="Data providers">${prov}</div>
    <p class="pop-note">Public, no-key feeds: NSE, Yahoo Finance, Bybit, Deribit, Delta India and Binance. Providers that fail are paused briefly and retried.</p>`;
}

function updateWallet() {
  const dk = curDesk(), m = deskMetrics(dk);
  $('#wallet').innerHTML = m ? `<small>${DESKS[dk].name} · available</small><b class="num">${money(m.available, dk)}</b>` : '';
  $('#wallet').title = m ? `Buying power on the ${DESKS[dk].name}: cash ${money(m.cash, dk)} less estimated margin ${money(margin(S.pf[dk].pos), dk)}` : '';
}

function renderSaveState({ state, error }) {
  const el = $('#saveState');
  if (state === 'error') {
    el.className = 'save-state error';
    el.innerHTML = `${icon('alert', 'ic-sm')}<span class="txt">Not saved</span><button type="button" class="btn btn-secondary btn-sm" id="saveRetry">Retry</button>`;
    el.title = `Your latest changes have not reached the server: ${error}. Retrying automatically.`;
    $('#saveRetry').addEventListener('click', () => retrySaves());
  } else if (state === 'saving') {
    el.className = 'save-state'; el.innerHTML = `<span class="txt">Saving…</span>`; el.title = '';
  } else {
    el.className = 'save-state'; el.innerHTML = `${icon('check', 'ic-sm')}<span class="txt">Saved</span>`; el.title = 'All changes saved to your account';
  }
}

function renderAccount() {
  const u = S.user, initials = (u.display_name || u.username).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase();
  $('#acctAvatar').textContent = initials;
  $('#acctName').textContent = u.display_name;
  $('#acctBtn').setAttribute('aria-label', `Account menu for ${u.display_name}${u.is_guest ? ' (demo)' : ''}`);
  $('#acctMenu').innerHTML = `
    <div class="menu-head"><b>${esc(u.display_name)}</b><span>${esc(u.username)}${u.is_guest ? ' · <span class="badge brass">Demo</span>' : ''}</span></div>
    ${u.is_guest ? `<button type="button" role="menuitem" data-act="upgrade">${icon('save')}Save demo as an account…</button>` : ''}
    <button type="button" role="menuitem" data-act="capital">${icon('wallet')}Starting capital…</button>
    <button type="button" role="menuitem" data-act="theme" class="phone-only">${icon('moon')}Switch light or dark</button>
    <button type="button" role="menuitem" data-act="sound" class="phone-only">${icon('sound')}Sound on or off</button>
    <button type="button" role="menuitem" data-act="costs">${icon('sliders')}Trading charges…</button>
    <button type="button" role="menuitem" data-act="reset" class="danger">${icon('reset')}Reset a desk…</button>
    <div class="sep" role="separator"></div>
    <button type="button" role="menuitem" data-act="logout">${icon('logout')}Sign out</button>`;
}

async function accountAction(act) {
  if (act === 'logout') {
    await flushSaves().catch(() => {});
    if (hasUnsaved() && !(await dialog({
      title: 'Sign out without saving?',
      body: '<p>Your latest changes have not reached the server, and signing out now would lose them.</p>',
      confirm: 'Sign out anyway', cancel: 'Stay signed in', tone: 'danger', focus: 'cancel', returnFocus: $('#acctBtn'),
    }))) return;
    try { await api('POST', '/api/auth/logout'); } finally { location.href = '/login'; }
  } else if (act === 'upgrade') upgradeFlow();
  else if (act === 'capital') capitalFlow();
  else if (act === 'costs') costsFlow();
  else if (act === 'theme') toggleTheme();
  else if (act === 'sound') { setSound(!soundEnabled()); renderSound(); toast(soundEnabled() ? 'Sounds are on.' : 'Sounds are off.', { kind: 'info', timeout: 2500 }); }
  else if (act === 'reset') resetFlow();
}

function upgradeFlow() {
  dialog({
    title: 'Save your demo account',
    body: `<p>Choose a username and password to keep this demo's balances, positions and journal. You can then sign in from any browser that can reach this Paper Desk server.</p>
      <label class="field mt">Username or email<input class="input" name="username" autocomplete="username" required minlength="3" maxlength="64"></label>
      <label class="field">Password<input class="input" name="password" type="password" autocomplete="new-password" required minlength="8" maxlength="256">
        <span class="field-hint">At least 8 characters.</span></label>`,
    confirm: 'Save account', focus: 'first', returnFocus: $('#acctBtn'),
    onSubmit: async fd => {
      const username = String(fd.get('username') || '').trim(), password = String(fd.get('password') || '');
      if (username.length < 3) throw new Error('Enter a username of at least 3 characters.');
      if (password.length < 8) throw new Error('The password must be at least 8 characters.');
      const d = await api('POST', '/api/auth/upgrade', { username, password });
      S.user = d.user; renderAccount();
      toast('Account saved. Sign in with it next time.', { kind: 'success' });
    },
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
      setStartCapital(d, v);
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
    onSubmit: async fd => { for (const d of ['IN', 'GL']) if ((S.pf[d].costs !== false) !== fd.has(d)) setCosts(d, fd.has(d)); },
  });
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
      resetDesk(d);
      toast(`${DESKS[d].name} reset to ${money(S.pf[d].start, d)}.`, { kind: 'info' });
    },
  });
}

// ------------------------------------------------------------------ boot
async function boot() {
  applyTheme(document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light');
  renderSound();
  let me, ins, pf;
  prefetch(getPref('und') || 'NIFTY');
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
  ins.instruments.forEach(i => { S.inst[i.sym] = i; });
  adopt('IN', pf.portfolios.IN);
  adopt('GL', pf.portfolios.GL);
  const saved = getPref('und');
  S.und = S.inst[saved] ? saved : 'NIFTY';
  S.viewDesk = curDesk();

  renderAccount();
  bindMenu($('#acctBtn'), $('#acctMenu'));
  $('#acctMenu').addEventListener('click', e => { const b = e.target.closest('[data-act]'); if (b) accountAction(b.dataset.act); });
  bindPopover($('#feedBtn'), $('#feedPop'), { onOpen: () => { renderFeedPop(); loadHealth().then(() => { if (!$('#feedPop').hidden) renderFeedPop(); }); } });
  $('#themeBtn').addEventListener('click', toggleTheme);
  $('#soundBtn').addEventListener('click', () => { setSound(!soundEnabled()); renderSound(); });

  initPicker(selectInstrument);
  initTerminal();
  setPickerLabel();
  renderTerminal();
  showUnseenNotices();
  if (getPref('costsNote') !== '1') {
    setPref('costsNote', '1');
    if (['IN', 'GL'].some(d => S.pf[d].journal.length || S.pf[d].pos.length)) {
      toast('New orders now include brokerage, taxes and exchange charges, as in real trading. You can see the rates or switch them off.', { kind: 'info', timeout: 15000, action: { label: 'See charges', fn: costsFlow } });
    }
  }

  on('chain', d => {
    if (d.sym === S.und) onChainData();
    updateFeedPill();
    if (S.view === 'portfolio') updatePortfolio();
  });
  on('chain-same', () => { updateFeedPill(); if (S.basket.length) updateTicket(); });
  on('chain-error', () => { renderNotices(); renderChain(); updateFeedPill(); });
  on('aux', () => { updateTicket(); if (S.view === 'portfolio') updatePortfolio(); });
  on('portfolio', () => {
    renderWorkspace(); updateTicket(); updateWallet();
    if (S.view === 'portfolio') renderPortfolio();
    if (S.view === 'analytics') refreshAnalytics();
    if (S.view === 'journal') renderJournal();
  });
  on('instrument', () => { S.viewDesk = curDesk(); updateWallet(); updateFeedPill(); });
  on('save-status', renderSaveState);
  renderSaveState({ state: 'saved' });

  window.addEventListener('hashchange', route);
  route();
  updateWallet();
  updateFeedPill();

  pollActive();
  pollAux();
  setInterval(() => { if (!pollingPaused()) pollActive(); }, POLL_ACTIVE_MS);
  setInterval(() => { if (!pollingPaused()) pollAux(); }, POLL_AUX_MS);
  let beat = 0;
  setInterval(() => { if (!document.hidden || ++beat % 4 === 0) sync(); }, 4000);   // every 16 s in the background, for notifications
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { sync(); pollActive(); pollAux(); } else if (!isLeaving()) flushSaves();
  });
  setInterval(() => {
    if (document.hidden) return;
    tickTerminal();
    updateFeedPill();
    updateWallet();
    if (!$('#feedPop').hidden) renderFeedPop();
    if (S.view === 'portfolio') updatePortfolio();
  }, 1000);
  setTimeout(() => ['IN', 'GL'].forEach(dk => recordEquity(dk)), 12000);
  setInterval(() => { if (!pollingPaused()) ['IN', 'GL'].forEach(dk => recordEquity(dk)); }, 60000);
  window.addEventListener('pagehide', saveOnUnload);
  window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });   // back/forward cache
  emit('ready');
}

boot();
