// Terminal view: market header, chart panel, chain, ticket and the positions/orders/activity
// workspace. Also owns instrument switching and the expiry roll (judged on the server clock).
import { alertsPanel, bindAlerts } from './alerts.js';
import { S, on, curDesk, deskOf, emit, getPref, setPref } from './state.js';
import { serverNow } from './api.js';
import { getChain, chainKey, expiryInfo, priceInfo, deskMetrics, closedReason } from './pricing.js';
import { pollActive, feedStatus } from './market.js';
import { renderExpiryBar, renderChain, renderNotices, updateChain, updateCountdown, initChain } from './chain.js';
import { renderTicket, initTicket, addLeg, updateTicket, purgeExpiredLegs } from './ticket.js';
import { positionsTable, updatePositionCells, ordersTable, updateOrderCells } from './positions.js';
import { exitPositions, cancelOrders, setLevels } from './trade.js';
import { watched, toggleWatch } from './watchlist.js';
import { requestSettle, legacyData, importLegacy, review } from './persist.js';
import { setPickerLabel } from './picker.js';
import { dialog, toast, bindTabs, setTabState } from './ui.js';
import { $, esc, icon, money, px, pct, tone, timeIn, ago, contract, localDateTime, DESKS, KIND_LABEL, expiryLong, num, shortDate, keepFocus, motion, setHtml } from './util.js';

let wsTab = 'pos';
let wsSort = null;
let thisOnly = getPref('thisOnly', '0') === '1';
let showChart = getPref('chart', '0') === '1';
let tvFor = '', tvPick = '';   // chart now loaded; symbol chosen for the current instrument, if any

// ------------------------------------------------------------------ init
export function initTerminal() {
  initChain({
    pick: (K, c, s) => addLeg(K, c, s),
    expiry: showExpiry,
    retry: () => { S.chainErr[S.und] = null; renderChain(); renderNotices(); pollActive(); },
  });
  initTicket();
  initWorkspace();
  on('pick-expiry', showExpiry);
  for (const ev of ['basket', 'portfolio']) on(ev, () => { if (S.view === 'terminal') updateChain(); });      // strikes bought, sold or held are marked in the chain
  $('#tvTabs').addEventListener('click', e => { const b = e.target.closest('[data-tv]'); if (b) { tvPick = b.dataset.tv; updateChart(); } });
  $('#tvForm').addEventListener('submit', e => {
    e.preventDefault();
    const v = $('#tvCustom').value.trim().toUpperCase();
    if (!/^[A-Z0-9_.!&:/*+-]{1,40}$/.test(v)) { toast('Enter a TradingView symbol such as BSE:TCS or BINANCE:BTCUSDT.', { kind: 'warn' }); return; }
    tvPick = v;
    updateChart();
  });
  $('#tvClose').addEventListener('click', () => setChart(false));
  guardChart();
  $('#btnImportLegacy').addEventListener('click', async e => {
    const b = e.currentTarget;
    b.disabled = true; b.setAttribute('aria-busy', 'true');
    try {
      const lost = await importLegacy();
      $('#legacyBanner').hidden = true;
      toast('Imported trades saved in this browser.' + (lost ? ` ${lost} option${lost > 1 ? 's' : ''} without an expiry date could not be carried over; the cost was put back into cash.` : ''), { kind: 'success' });
    }
    catch (err) { toast('Import failed: ' + err.message, { kind: 'error' }); }
    finally { b.disabled = false; b.removeAttribute('aria-busy'); }
  });
  $('#btnDismissLegacy').addEventListener('click', () => { setPref('legacy', '1'); $('#legacyBanner').hidden = true; });
  if (!getPref('legacy') && Object.keys(legacyData()).length) $('#legacyBanner').hidden = false;
}

function showExpiry(code) {
  if (code === S.active[S.und]) return;
  S.active[S.und] = code;
  S.rollNotice = null;
  renderExpiryBar(); renderChain(); renderNotices(); updateTicket();
  pollActive();
}

export function selectInstrument(sym) {
  if (!S.inst[sym] || S.replay) return;
  S.und = sym;
  tvPick = '';
  setPref('und', sym);
  setPref('last' + deskOf(sym), sym);
  S.basket = [];
  S.rollNotice = null;
  setPickerLabel();
  renderTerminal();
  emit('instrument', sym);
  pollActive();
}

export function renderTerminal() {
  renderMarketHeader();
  renderExpiryBar();
  renderNotices();
  renderChain();
  renderTicket();
  renderWorkspace();
  if (showChart) updateChart();
}

/** Called after each chain poll. */
export function onChainData() {
  renderExpiryBar();
  renderNotices();
  updateChain();
  updateMarketHeader();
  updateTicket();
  updateWorkspaceCells();
}

/** Called every second. */
export function tickTerminal() {
  expiryTick();
  updateCountdown();
  updateMarketHeader();
  updateWorkspaceCells();
}

// ------------------------------------------------------------------ expiry roll (server clock)
function expiryTick() {
  const now = serverNow(), u = S.und, a = expiryInfo(u, S.active[u]);
  if (a && a.ts <= now) {
    const next = (S.expiries[u] || []).find(x => x.ts > now);
    S.rollNotice = { u, from: a.code, to: next ? next.code : null, toLabel: next ? next.label : 'the next listed expiry', desk: curDesk() };
    delete S.chains[chainKey(u, a.code)];
    S.expiries[u] = (S.expiries[u] || []).filter(x => x.ts > now);
    S.active[u] = next ? next.code : null;
    toast(`${u}: the ${shortDate(a.code)} expiry has closed. Showing ${next ? shortDate(next.code) : 'the next expiry'}.`, { kind: 'warn' });
    renderExpiryBar(); renderChain(); renderNotices();
    pollActive();
  }
  purgeExpiredLegs();
  const due = ['IN', 'GL'].some(dk => S.pf[dk] && [...S.pf[dk].pos, ...S.pf[dk].pendingOrders]
    .some(p => p.c !== 'F' && p.expTs && now >= p.expTs));
  if (due) requestSettle();
}

// ------------------------------------------------------------------ market header
function renderMarketHeader() {
  const i = S.inst[S.und];
  if (!i) return;
  const other = curDesk() === 'IN' ? 'GL' : 'IN';
  $('#mkt').innerHTML = `
    <div class="mkt-id">
      <div class="row"><span class="sym">${esc(i.sym)}</span><span class="badge">${KIND_LABEL[i.kind]}</span><span class="badge accent">${i.currency}</span></div>
      <div class="nm">${esc(i.name)}<span id="mVenue"></span></div>
    </div>
    <div class="mkt-px" aria-live="off">
      <span class="px" id="mPx">—</span><span class="chg" id="mChg"></span>
      <span class="ref" id="mRef"></span>
    </div>
    <dl class="mkt-stats">
      <div><dt>Session</dt><dd id="mSess">—</dd></div>
      <div><dt>Data</dt><dd id="mData">—</dd></div>
      <div><dt title="Implied volatility of the at-the-money strike, annualised">ATM IV</dt><dd id="mIv">—</dd></div>
      <div><dt>Lot size</dt><dd id="mLot">—</dd></div>
      ${i.has_perp && !S.replay ? '<div><dt title="Perpetual futures mark price">Perp mark</dt><dd id="mPerp">—</dd></div>' : ''}
    </dl>
    <div class="mkt-actions">
      <button type="button" class="icon-btn sm" id="mWatch" aria-pressed="${watched().includes(i.sym)}" title="Watchlist">${icon('star')}<span class="sr-only">On my watchlist</span></button>
      <button type="button" class="icon-btn sm" id="mAlert" title="Set an alert">${icon('bell')}<span class="sr-only">Set an alert</span></button>
      ${S.features.replay ? `<button type="button" class="btn btn-secondary btn-sm" id="mReplay" title="Practise on a past session, minute by minute">${icon('history', 'ic-sm')}Time Machine</button>` : ''}
      <button type="button" class="btn btn-secondary btn-sm" id="mDesk" title="Go to the ${DESKS[other].name} (${esc(DESKS[other].scope)})">${DESKS[other].name}${icon('arrow-right', 'ic-sm')}</button>
      <button type="button" class="btn btn-secondary btn-sm" id="mChart" aria-pressed="${showChart}" aria-controls="tvPanel">${icon('candles', 'ic-sm')}Chart</button>
    </div>`;
  $('#mChart').addEventListener('click', () => setChart(!showChart));
  if ($('#mReplay')) $('#mReplay').addEventListener('click', () => import('./replay.js').then(m => m.open()));
  $('#mWatch').addEventListener('click', e => {
    const on = toggleWatch(S.und);
    if (on == null) toast('The watchlist holds up to 12 instruments. Remove one first.', { kind: 'warn' });
    else e.currentTarget.setAttribute('aria-pressed', String(on));
  });
  $('#mAlert').addEventListener('click', () => { wsTab = 'al'; renderWorkspace(); $('#workspace').scrollIntoView({ block: 'nearest', behavior: motion() }); $('#alLevel').focus({ preventScroll: true }); });
  $('#mDesk').addEventListener('click', () => {
    const last = getPref('last' + other);
    selectInstrument(S.inst[last] && deskOf(last) === other ? last : other === 'IN' ? 'NIFTY' : 'BTC');
    $('#mDesk').focus();
  });
  updateMarketHeader();
}

function updateMarketHeader() {
  const u = S.und, dk = curDesk(), i = S.inst[u];
  const pxEl = $('#mPx');
  if (!pxEl || !i) return;
  const spot = S.spot[u], prev = S.prev[u];
  pxEl.textContent = spot != null ? px(spot, dk) : '—';
  const chg = $('#mChg'), ref = $('#mRef');
  if (spot != null && prev) {
    const d = spot - prev;
    chg.className = 'chg ' + tone(d);
    chg.textContent = `${d > 0 ? '+' : d < 0 ? '−' : ''}${num(Math.abs(d), dk, 2)} (${pct(d / prev * 100)})`;
    ref.textContent = i.kind === 'crypto' ? `24 h change, vs ${px(prev, dk)}` : `vs previous close ${px(prev, dk)}`;
  } else { chg.textContent = ''; ref.textContent = ''; }
  const st = feedStatus(u), ch = st.ch;
  const sess = ch && ch.session;
  if (sess) {
    const next = sess.next_ts ? (sess.state === 'open' ? ` · closes ${timeIn(sess.next_ts, dk)}` : ` · opens ${expiryLong(sess.next_ts, dk).replace(/ \d{4},/, ',')}`) : '';
    $('#mSess').innerHTML = `<span class="dot ${sess.state === '24x7' ? 'x24' : sess.state}"></span><span title="${esc(sess.detail)}">${esc(sess.label)}${esc(next)}</span>`;
  }
  if (ch) {
    const t = ch.data_time || ch.server_time;
    $('#mVenue').textContent = ch.venue ? ` · ${ch.venue} options` : ' · options priced by model';
    $('#mData').innerHTML = `<span class="badge ${st.state}">${st.label}</span><span title="${esc(ch.source)}">${esc(timeIn(t, dk, true))} · ${esc(ago(serverNow() - t))}</span>`;
    $('#mIv').textContent = ch.atm_iv != null ? ch.atm_iv.toFixed(2) + '%' : '—';
    $('#mLot').textContent = `${ch.lot} ${i.kind === 'crypto' ? u : i.kind === 'metal' ? 'oz' : 'units'}`;
  } else if (st.state === 'error') {
    $('#mData').innerHTML = `<span class="badge error">No data</span>`;
  }
  const pe = $('#mPerp');
  if (pe) { pe.textContent = S.perp[u] != null ? px(S.perp[u], dk) : '—'; pe.title = S.perpVenue[u] || ''; }
}

// ------------------------------------------------------------------ TradingView chart (optional, third-party)
function setChart(on) {
  showChart = on;
  setPref('chart', on ? '1' : '0');
  $('#tvPanel').hidden = !on;
  const b = $('#mChart');
  if (b) b.setAttribute('aria-pressed', String(on));
  if (on) updateChart(); else { $('#tvInner').innerHTML = ''; tvFor = ''; }
}
/** TradingView's chart takes the wheel (and, on a phone, the finger) for zooming, so the page would stop scrolling as
 *  soon as the pointer passes over it. A clear pane lies on top until the chart is clicked, and comes back when the
 *  pointer leaves: then the wheel scrolls the page again. */
function guardChart() {
  const box = $('#tvBox'), pane = $('#tvShield');
  let hint;
  const use = on => { box.classList.toggle('in-use', on); pane.tabIndex = on ? -1 : 0; };
  pane.addEventListener('click', () => use(true));
  pane.addEventListener('wheel', () => {
    pane.classList.add('hint');
    clearTimeout(hint);
    hint = setTimeout(() => pane.classList.remove('hint'), 1400);
  }, { passive: true });
  box.addEventListener('pointerleave', e => { if (e.pointerType !== 'touch') use(false); });
  document.addEventListener('pointerdown', e => { if (!box.contains(e.target)) use(false); }, { passive: true });
  document.addEventListener('scroll', () => { if (box.classList.contains('in-use') && !box.matches(':hover')) use(false); }, { passive: true });
}
/** TradingView does not let other sites embed NSE or Gift City charts; those open on tradingview.com. */
const canEmbed = v => !/^(NSE|NSEIX):/.test(v);
const tvUrl = v => `https://www.tradingview.com/chart/?symbol=${encodeURIComponent(v)}`;
export function updateChart(force = false) {
  if (!showChart) return;
  $('#tvPanel').hidden = false;      // also when the chart was left open last time
  const i = S.inst[S.und];
  const tabs = i ? [[i.tv, i.sym], ...(i.charts || [])] : [];
  if (!tabs.length) return;
  const sym = tvPick || (tabs.find(([v]) => canEmbed(v)) || tabs[0])[0];
  if (!tabs.some(([v]) => v === sym)) tabs.push([sym, sym]);
  $('#tvTabs').innerHTML = tabs.map(([v, label]) => (!canEmbed(v) && v !== sym)
    ? `<a class="chip" href="${esc(tvUrl(v))}" target="_blank" rel="noopener noreferrer" title="${esc(v)}: opens on tradingview.com, which does not allow this chart on other sites">${esc(label)} ↗</a>`
    : `<button type="button" class="chip" data-tv="${esc(v)}" aria-pressed="${v === sym}" title="${esc(v)}">${esc(label)}</button>`).join('');
  const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  if (!force && tvFor === sym + theme) return;
  tvFor = sym + theme;
  $('#tvSym').textContent = sym;
  $('#tvLink').href = tvUrl(sym);
  const box = $('#tvInner');
  box.innerHTML = '';
  const w = document.createElement('div');
  w.className = 'tradingview-widget-container';
  w.innerHTML = '<div class="tradingview-widget-container__widget"></div>';
  const sc = document.createElement('script');
  sc.src = 'https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js';
  sc.async = true;
  sc.textContent = JSON.stringify({ autosize: true, symbol: sym, interval: /^BSE:/.test(sym) ? 'D' : '15',   // BSE embeds have end-of-day data only
     timezone: i && i.desk === 'IN' ? 'Asia/Kolkata' : 'Etc/UTC',
    theme, style: '1', locale: 'en', allow_symbol_change: true, calendar: false, support_host: 'https://www.tradingview.com' });
  w.appendChild(sc);
  box.appendChild(w);
}

// ------------------------------------------------------------------ workspace (positions / orders / activity)
function initWorkspace() {
  const ws = $('#workspace');
  ws.innerHTML = `
    <div class="panel-head">
      <div class="ws-tabs" role="tablist" aria-label="Positions, orders, alerts and activity" id="wsTabs">
        <button type="button" role="tab" class="ws-tab" data-tab="pos" aria-controls="wsPanel">Positions <span class="count" id="wsPosN">0</span></button>
        <button type="button" role="tab" class="ws-tab" data-tab="ord" aria-controls="wsPanel">Orders <span class="count" id="wsOrdN">0</span></button>
        <button type="button" role="tab" class="ws-tab" data-tab="al" aria-controls="wsPanel">Alerts <span class="count" id="wsAlN">0</span></button>
        <button type="button" role="tab" class="ws-tab" data-tab="act" aria-controls="wsPanel">Activity</button>
      </div>
      <div class="ws-pl" id="wsPl"></div>
      <div class="panel-tools" id="wsTools"></div>
    </div>
    <div class="ws-body" id="wsPanel" role="tabpanel" tabindex="0" aria-label="Positions"></div>`;
  bindTabs($('#wsTabs'), t => { wsTab = t; renderWorkspace(); });
  bindAlerts(ws, renderWorkspace);
  ws.addEventListener('click', async e => {
    const t = e.target.closest('button, input[type="checkbox"]');
    if (!t) return;
    const dk = curDesk(), d = t.dataset;
    if (d.sort) {
      wsSort = wsSort && wsSort.key === d.sort ? { key: d.sort, dir: wsSort.dir === 'asc' ? 'desc' : 'asc' } : { key: d.sort, dir: d.sort === 'pl' ? 'desc' : 'asc' };
      renderWorkspace();
    } else if (d.exit) {
      t.disabled = true;
      if (!(await exitPositions(dk, [+d.exit]))) t.disabled = false;
    } else if (d.manage) {
      const p = S.pf[dk].pos.find(x => x.id === +d.manage);
      if (p) import('./manage.js').then(m => m.managePosition(dk, p));
    } else if (d.review) {
      const j = S.pf[dk].journal[+d.review];
      if (j) review(dk, j);
    } else if (d.cancel) {
      cancelOrders(dk, [+d.cancel]);
    } else if (t.id === 'wsExitAll') exitAllFlow(dk);
    else if (t.id === 'wsCancelAll') cancelAllFlow(dk);
    else if (t.id === 'wsThisOnly') { thisOnly = t.checked; setPref('thisOnly', thisOnly ? '1' : '0'); renderWorkspace(); }
  });
  ws.addEventListener('change', async e => {
    const el = e.target;
    if (!el.dataset.level) return;
    const dk = curDesk(), v = parseFloat(el.value);
    const p = S.pf[dk].pos.find(x => x.id === +el.dataset.pid);
    if (!p) return;
    if (el.value && !(v > 0)) { el.setAttribute('aria-invalid', 'true'); toast('Enter a positive price, or clear the box to remove it.', { kind: 'warn' }); return; }
    try { await setLevels(dk, p.id, { [el.dataset.level]: el.value ? v : null }); }
    catch (err) { el.setAttribute('aria-invalid', 'true'); toast(err.message, { kind: 'warn' }); return; }
    el.removeAttribute('aria-invalid');
    toast(el.value ? `${el.dataset.level === 'sl' ? 'Stop-loss' : 'Target'} for ${contract(p)} set at ${px(v, dk)}.` : `${el.dataset.level === 'sl' ? 'Stop-loss' : 'Target'} removed for ${contract(p)}.`, { kind: 'info' });
  });
}

const visiblePositions = dk => S.pf[dk].pos.filter(p => !thisOnly || p.u === S.und);
const visibleOrders = dk => S.pf[dk].pendingOrders.filter(o => !thisOnly || o.u === S.und);

export function renderWorkspace() {
  const dk = curDesk(), s = S.pf[dk];
  if (!s || !$('#wsPanel')) return;
  setTabState($('#wsTabs'), wsTab);
  $('#wsPosN').textContent = s.pos.length;
  $('#wsOrdN').textContent = s.pendingOrders.length;
  $('#wsAlN').textContent = (s.alerts || []).length;
  const panel = $('#wsPanel'), tools = $('#wsTools');
  const pos = visiblePositions(dk), ord = visibleOrders(dk);
  tools.innerHTML = `<label class="check"><input type="checkbox" id="wsThisOnly" ${thisOnly ? 'checked' : ''}> Only ${esc(S.und)}</label>
    <span class="badge">${DESKS[dk].name}</span>
    ${wsTab === 'pos' && pos.length ? `<button type="button" class="btn btn-danger btn-sm" id="wsExitAll">Exit ${thisOnly ? esc(S.und) + ' ' : ''}positions…</button>` : ''}
    ${wsTab === 'ord' && ord.length ? `<button type="button" class="btn btn-secondary btn-sm" id="wsCancelAll">Cancel ${ord.length > 1 ? 'all' : ''}…</button>` : ''}
    ${wsTab === 'act' ? '<a class="btn btn-quiet btn-sm" href="#/journal">Open journal' + icon('arrow-right', 'ic-sm') + '</a>' : ''}`;
  panel.setAttribute('aria-label', wsTab === 'pos' ? 'Open positions' : wsTab === 'ord' ? 'Pending limit orders' : wsTab === 'al' ? 'Alerts' : 'Recent activity');
  const scope = thisOnly ? `${S.und} on the ${DESKS[dk].name}` : `the ${DESKS[dk].name}`;
  if (wsTab === 'pos') {
    panel.innerHTML = positionsTable(pos, dk, { sort: wsSort, emptyHtml: `<div class="empty"><h3>No open positions on ${esc(scope)}</h3><p>Select a strike in the option chain or load a strategy preset, then place a paper order.</p></div>` });
    updatePositionCells(panel, dk);
  } else if (wsTab === 'ord') {
    panel.innerHTML = ordersTable(ord, dk, { emptyHtml: `<div class="empty"><h3>No pending orders on ${esc(scope)}</h3><p>Switch the ticket to <b>Limit</b> to rest an order at your price.</p></div>` });
    updateOrderCells(panel, dk);
  } else if (wsTab === 'al') keepFocus(panel, () => { const el = $('#alLevel'), v = el ? el.value : ''; panel.innerHTML = alertsPanel(dk); if (v) $('#alLevel').value = v; });
  else panel.innerHTML = activityList(dk);
  updateDeskPl(dk);
}

function updateWorkspaceCells() {
  const dk = curDesk(), panel = $('#wsPanel');
  if (!panel || !S.pf[dk]) return;
  updateDeskPl(dk);
  if (wsTab === 'pos') updatePositionCells(panel, dk);
  else if (wsTab === 'ord') updateOrderCells(panel, dk);
}

/** The desk's P&L at a glance, next to its positions. */
function updateDeskPl(dk) {
  const m = deskMetrics(dk), item = (label, v) => `<span>${label} <b class="num ${tone(v)}">${money(v, dk, { sign: true })}</b></span>`;
  setHtml($('#wsPl'), item('Unrealised', m.upl) + item('Realised', m.real) + item('Net P&amp;L', m.pnl));
  $('#wsPl').title = m.known ? `${DESKS[dk].name}. Net is equity less starting capital.` : 'Some prices are still loading.';
}

function activityList(dk) {
  const s = S.pf[dk];
  const items = [
    ...s.journal.slice(-30).map((j, i, a) => ({ t: j.t1, kind: j.settled ? 'settled' : 'closed', j, at: s.journal.length - a.length + i })),
    ...(s.notices || []).filter(n => ['cancelled', 'filled', 'rejected', 'alert'].includes(n.kind)).map(n => ({ t: n.ts, kind: 'notice', n })),
  ].sort((a, b) => b.t - a.t).slice(0, 15);
  if (!items.length) return `<div class="empty"><h3>No activity yet on the ${DESKS[dk].name}</h3><p>Closed trades, stop-loss and target exits, and expiry settlements appear here.</p></div>`;
  return `<ul class="activity">${items.map(it => {
    if (it.kind === 'notice') return `<li>${icon(it.n.kind === 'alert' ? 'bell' : it.n.kind === 'filled' ? 'check' : 'info')}<span>${esc(it.n.text)}</span><span class="when">${esc(ago(serverNow() - it.t))}</span></li>`;
    const j = it.j;
    return `<li>${icon(j.settled ? 'hourglass' : j.kind === 'stop' ? 'shield' : j.kind === 'target' ? 'target' : 'check')}
      <span><b>${esc(contract(j))}</b> ${j.settled ? 'settled at expiry' : 'closed'} · <span class="${tone(j.pl)}">${money(j.pl, dk, { sign: true })}</span>
      <span class="sub-line">${esc(j.n || '')}</span> <button type="button" class="btn-link" data-review="${it.at}">Review</button></span><span class="when" title="${esc(localDateTime(j.t1))}">${esc(ago(serverNow() - j.t1))}</span></li>`;
  }).join('')}</ul>`;
}

export async function exitAllFlow(dk) {
  const list = visiblePositions(dk);
  if (!list.length) return;
  const closed = closedReason(list[0].u);
  if (closed) { toast(`${closed} You can exit then, or set stop-losses and targets now.`, { kind: 'warn' }); return; }
  let est = 0, priced = true;
  for (const p of list) { const i = priceInfo(p.u, p.K, p.c, p.exp, p.expTs); if (i) est += (i.v - p.e) * p.q - (p.fee || 0); else priced = false; }
  const ok = await dialog({
    title: `Exit ${list.length} position${list.length > 1 ? 's' : ''}?`,
    body: `<p>Every ${thisOnly ? esc(S.und) + ' ' : ''}position on the <b>${DESKS[dk].name}</b> will be closed at the current bid or ask, less charges, and recorded in the journal. This can't be undone.</p>
      <p class="faint">${list.map(p => esc(contract(p))).join(', ')}</p>
      <p>Estimated P&amp;L at current marks, before exit charges: <b class="${tone(est)}">${money(est, dk, { sign: true })}</b>${priced ? '' : ' (some marks are still loading)'}.</p>`,
    confirm: `Exit ${list.length} position${list.length > 1 ? 's' : ''}`, tone: 'danger-solid', focus: 'cancel',
  });
  if (!ok) return;
  exitPositions(dk, list.map(p => p.id));
}

async function cancelAllFlow(dk) {
  const list = visibleOrders(dk);
  if (!list.length) return;
  if (list.length > 1) {
    const ok = await dialog({
      title: `Cancel ${list.length} limit orders?`,
      body: `<p>All ${thisOnly ? esc(S.und) + ' ' : ''}pending limit orders on the <b>${DESKS[dk].name}</b> will be removed.</p>`,
      confirm: `Cancel ${list.length} orders`, cancel: 'Keep orders', tone: 'danger', focus: 'cancel',
    });
    if (!ok) return;
  }
  cancelOrders(dk, list.map(o => o.id));
}

export const workspaceDesk = () => curDesk();
export { getChain };
