// The box at the top: search instruments, run an action, or type a trade such as "sell 25300 ce 2", which goes into
// the ticket to be checked. A combobox (ARIA 1.2 pattern) in a popover that grows out of the box.
import { S, deskOf, emit, getPref, setPref } from './state.js';
import { warm, fetchChain } from './market.js';
import { getChain, expiryInfo, estFill, lotOf } from './pricing.js';
import { addLeg } from './ticket.js';
import { announce, toast } from './ui.js';
import { parseTrade, tradeChoices, pickStrike, rank, matchesAction } from './command.js';
import { $, esc, icon, debounce, money, px, strike, cpLabel, shortDate, setText, GROUPS, KIND_LABEL } from './util.js';

let onSelect = () => {}, actions = () => [], toTerminal = () => {};
let hi = 0, flat = [];

/** select: opens an instrument; list: the actions on offer, [{ icon, label, hint, words, quick, run }]; terminal: shows the terminal. */
export function initPicker(select, list, terminal) {
  onSelect = select; actions = list; toTerminal = terminal;
  const root = $('#picker');
  root.innerHTML = `
    <button type="button" class="cmd" id="pickerBtn" data-s="idle" aria-haspopup="dialog" aria-expanded="false" aria-controls="pickerPanel">
      <span class="cmd-idle" aria-hidden="true">${icon('search')}<b class="cmd-sym"></b><span class="cmd-hint">Search or trade</span><span class="kbd">Ctrl K</span></span>
      <span class="cmd-px" aria-hidden="true"><b class="cmd-sym"></b><b class="roll" id="cmdPx"></b><span class="cmd-chg" id="cmdChg"></span></span>
      <span class="cmd-news" id="cmdNews" aria-hidden="true"></span>
      <span class="sr-only" id="pickerLabel"></span>
    </button>
    <div class="cmd-panel" id="pickerPanel" popover role="dialog" aria-label="Search, or type a trade">
      <div class="picker-search">${icon('search')}
        <input id="pickerInput" type="text" role="combobox" aria-expanded="true" aria-controls="pickerList" aria-autocomplete="list" aria-activedescendant="" autofocus
          autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="go" placeholder="Search, or type a trade: sell 25300 ce 2" aria-label="Search, or type a trade">
        <span class="kbd">Esc</span>
      </div>
      <div class="picker-list" id="pickerList" role="listbox" aria-label="Results"></div>
      <div class="picker-foot"><span><span class="kbd">↑</span> <span class="kbd">↓</span> move</span>
        <span><span class="kbd">Enter</span> select</span><span><span class="kbd">/</span> open</span></div>
    </div>`;
  const btn = $('#pickerBtn'), panel = $('#pickerPanel'), input = $('#pickerInput'), box = $('#pickerList');
  btn.addEventListener('click', openPicker);
  panel.addEventListener('toggle', e => btn.setAttribute('aria-expanded', String(e.newState === 'open')));
  input.addEventListener('input', () => { hi = 0; render(); });
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); move(1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
    else if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); choose(hi); }
    else if (e.key === 'Tab') close();
  });
  box.addEventListener('click', e => { const o = e.target.closest('[data-idx]'); if (o) choose(+o.dataset.idx); });
  box.addEventListener('pointermove', e => {
    const o = e.target.closest('[data-idx]');
    if (o && +o.dataset.idx !== hi) { hi = +o.dataset.idx; markActive(); }
  });
  document.addEventListener('keydown', e => {
    if (document.querySelector('dialog[open]') || isOpen()) return;
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) || document.activeElement.isContentEditable;
    if ((e.key === '/' && !typing && !e.ctrlKey && !e.metaKey && !e.altKey) || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k')) { e.preventDefault(); openPicker(); }
  });
}
/** Draw and lay out the list, unseen, before it is first asked for: then it opens without a hitch. */
export function preparePicker() {
  const p = $('#pickerPanel');
  if (isOpen()) return;
  render();
  p.style.cssText = 'transition: none; display: flex; visibility: hidden; width: 620px';
  p.getBoundingClientRect();
  p.style.cssText = 'transition: none';
  p.getBoundingClientRect();
  p.style.cssText = '';
}

export function setPickerLabel() {
  const i = S.inst[S.und];
  if (!i) return;
  document.querySelectorAll('.cmd-sym').forEach(e => setText(e, i.sym));
  setText($('#pickerLabel'), `Search, or type a trade. ${i.sym} is open.`);
}

const isOpen = () => $('#pickerPanel').matches(':popover-open');
export function openPicker() {
  const panel = $('#pickerPanel'), input = $('#pickerInput');
  if (isOpen()) return;
  const r = $('#pickerBtn').getBoundingClientRect(), vw = document.documentElement.clientWidth, w = Math.min(620, vw - 16);
  const x = Math.max(8, Math.min(vw - w - 8, r.left + r.width / 2 - w / 2)), y = Math.max(8, r.top - 8);
  for (const [k, v] of Object.entries({ x, y, w, t: r.top - y, l: r.left - x, r: x + w - r.right, b: r.bottom - y })) panel.style.setProperty('--' + k, `${v}px`);
  input.value = '';
  hi = 0;
  render();
  panel.showPopover();
  input.focus({ preventScroll: true });
}
const close = () => { if (isOpen()) $('#pickerPanel').hidePopover(); };
function choose(n) {
  const o = flat[n];
  if (!o) return;
  close();
  o.run();
}

const recent = () => (getPref('recent', '') || '').split(',').filter(s => S.inst[s]);
function openInstrument(sym) {
  setPref('recent', [sym, ...recent().filter(s => s !== sym)].slice(0, 5).join(','));
  onSelect(sym);
}

// ------------------------------------------------------------------ typed trades
const context = () => ({
  cur: S.und, find: x => !!S.inst[x] && (!S.replay || x === S.und), expiries: u => S.expiries[u] || [],
  spot: u => S.spot[u] ?? (S.active[u] && getChain(u, S.active[u]) || {}).spot ?? null,
});
const words = t => `${t.s > 0 ? 'Buy' : 'Sell'} ${t.lots} lot${t.lots > 1 ? 's' : ''}, ${t.u} ${t.atm && !t.K ? 'ATM' : strike(t.K)} ${cpLabel(t.c)}`;

/** The trade as it would go into the ticket, with an estimate if its prices are here already. */
function preview(t) {
  const code = t.exp || S.active[t.u], ch = code && getChain(t.u, code), e = code && expiryInfo(t.u, code), dk = deskOf(t.u);
  if (t.day) return { title: words(t), sub: `${t.u} has no expiry on ${t.day}.`, off: true };
  if (!ch || !e) return { title: words(t), sub: 'Goes into the ticket for you to check. Loading its price…' };
  const at = t.atm ? { K: ch.atm_strike, exact: true } : pickStrike(ch.rows.map(r => r.k), t.K);
  if (!at) return { title: words(t), sub: 'Far from the price: the strike is looked up when you choose this.' };
  const f = estFill(t.u, at.K, t.c, code, e.ts, t.s), one = { ...t, K: at.K };
  return { title: words(one), sub: `${at.exact ? '' : `${strike(t.K)} is not listed, this is the nearest strike. `}${f ? `About ${px(f.px, dk)} each, ${money(f.px * lotOf(t.u, code) * t.lots, dk)} in all. ` : ''}Expires ${shortDate(code)}. Fills the ticket; nothing is placed.` };
}

/** Put a typed trade into the ticket. Opens its instrument and loads its prices first. */
async function take(t) {
  toTerminal();
  if (t.u !== S.und) openInstrument(t.u);
  if (t.exp && t.exp !== S.active[t.u]) emit('pick-expiry', t.exp);
  const era = S.era;
  try {
    let ch = getChain(t.u, t.exp || S.active[t.u]) || await (t.exp ? fetchChain(t.u, t.exp) : warm(t.u, S.active[t.u]));
    if (!S.active[t.u]) S.active[t.u] = ch.expiry;
    let at = t.atm ? { K: ch.atm_strike } : pickStrike(ch.rows.map(r => r.k), t.K);
    if (!at) { ch = await fetchChain(t.u, ch.expiry, 60); at = pickStrike(ch.rows.map(r => r.k), t.K); }
    if (era !== S.era || S.und !== t.u) return;      // something else was opened meanwhile
    if (!at) { toast(`${t.u} has no strike near ${strike(t.K)} for the ${shortDate(ch.expiry)} expiry.`, { kind: 'warn' }); return; }
    addLeg(at.K, t.c, t.s, t.lots);
    const leg = S.basket.find(l => l.K === at.K && l.c === t.c && l.exp === S.active[t.u]);
    if (!leg) return;      // the expiry has just closed: addLeg said so
    if (!matchMedia('(max-width: 860px)').matches) announce(`In the ticket: ${t.s > 0 ? 'buy' : 'sell'} ${t.lots} × ${strike(at.K)} ${cpLabel(t.c)}`, { icon: 'bolt' });      // phones: the bar at the bottom already shows the legs
    // on to the number of lots, where Enter does nothing. Never to the button that places the order
    const lots = document.querySelector(`[data-lots="${leg.id}"]`);
    if (lots && matchMedia('(hover: hover)').matches) lots.focus({ preventScroll: true });
  } catch (e) { toast(`Couldn't load ${t.u}: ${e.message}`, { kind: 'warn' }); }
}

// ------------------------------------------------------------------ the list
const instrument = i => ({ sym: i.sym, run: () => openInstrument(i.sym), cls: i.sym === S.und ? 'current' : '',
  html: `<span class="sym">${esc(i.sym)}</span><span class="nm">${esc(i.name)}</span><span class="meta"><span class="pill">${KIND_LABEL[i.kind]}</span><span class="pill">${i.currency}</span>${i.has_perp ? '<span class="pill">Perp</span>' : ''}</span>` });
const action = a => ({ run: a.run, cls: 'act', html: `${icon(a.icon)}<span class="nm">${esc(a.label)}</span>${a.hint ? `<span class="meta">${a.hint.length < 3 ? `<span class="kbd">${esc(a.hint)}</span>` : esc(a.hint)}</span>` : ''}` });

let asked = '';
function render() {
  const text = $('#pickerInput').value.trim(), q = text.toUpperCase(), groups = [], open = S.replay ? [S.inst[S.und]] : S.instruments;
  let note = '';
  if (!text) {
    const r = S.replay ? [] : recent().map(s => S.inst[s]), quick = actions().filter(a => a.quick).map(action);
    if (r.length) groups.push(['Recent', r.map(instrument)]);
    for (const [kind, label] of GROUPS) {
      const list = open.filter(i => i.kind === kind);
      if (list.length) groups.push([kind === 'stock' && !S.replay ? `${label} (${list.length})` : label, list.map(instrument)]);
      if (kind === 'index' && quick.length) groups.push(['Actions', quick]);
    }
  } else {
    const t = parseTrade(text, context()), trades = tradeChoices(t);
    if (trades.length) {
      groups.push(['Trade', trades.map(x => { const p = preview(x); return { run: p.off ? () => toast(p.sub, { kind: 'warn' }) : () => take(x), cls: 'trade', html: `${icon('bolt')}<span class="nm"><b>${esc(p.title)}</b><small>${esc(p.sub)}</small></span>` }; })]);
      const key = `${t.u}|${t.exp || ''}`;      // its prices are on the way: show them when they arrive
      if (!getChain(t.u, t.exp || S.active[t.u]) && asked !== key) { asked = key; warm(t.u, t.exp || S.active[t.u]).then(() => { if (isOpen()) render(); }, () => {}).finally(() => { asked = ''; }); }
    } else if (t && t.far) note = `${strike(t.far)} is far from the price of ${t.u}. To trade something else, add its name, for example: ${t.s > 0 ? 'buy' : 'sell'} nifty ${strike(t.far)} ${cpLabel(t.c || 'C').toLowerCase()} ${t.lots}`;
    else if (t && t.more) note = `Add a strike and CE or PE, for example: ${t.s > 0 ? 'buy' : 'sell'} ${strike(((getChain(t.u, S.active[t.u]) || {}).atm_strike) || 25300)} ce 2`;
    const found = open.map(i => [rank(i, q), i]).filter(([r]) => r > 0).sort((a, b) => a[0] - b[0]);
    const acts = actions().filter(a => matchesAction(a, text));
    const inst = found.length ? [[`${found.length} instrument${found.length > 1 ? 's' : ''}`, found.map(([, i]) => instrument(i))]] : [], act = acts.length ? [['Actions', acts.map(action)]] : [];
    groups.push(...(found.length && found[0][0] <= 2 ? [...inst, ...act] : [...act, ...inst]));
  }
  flat = groups.flatMap(([, l]) => l);
  hi = Math.max(0, Math.min(hi, flat.length - 1));
  let n = 0;
  $('#pickerList').innerHTML = groups.map(([g, list], gi) => `
    <div role="group" aria-labelledby="pg-${gi}"><div class="picker-grp" id="pg-${gi}">${esc(g)}</div>
    ${list.map(o => `<div class="picker-opt ${o.cls}" role="option" id="po-${n}" data-idx="${n}" aria-selected="${n++ === hi}">${o.html}</div>`).join('')}</div>`).join('')
    + (note ? `<p class="picker-note">${esc(note)}</p>` : flat.length ? '' : `<div class="picker-empty">Nothing matches “${esc(text)}”. Try a ticker such as HDFCBANK, a name such as “Tata”, or a trade such as “buy 25300 pe”.</div>`);
  markActive();
}
const warmActive = debounce(() => { const o = flat[hi]; if (o && o.sym && isOpen() && !S.replay) warm(o.sym); }, 150);
function markActive() {
  warmActive();
  const list = $('#pickerList');
  list.querySelectorAll('[role="option"]').forEach(o => o.setAttribute('aria-selected', String(+o.dataset.idx === hi)));
  const el = list.querySelector(`#po-${hi}`);
  $('#pickerInput').setAttribute('aria-activedescendant', el ? el.id : '');
  if (el && isOpen()) el.scrollIntoView({ block: 'nearest' });
}
function move(d) {
  if (!flat.length) return;
  hi = (hi + d + flat.length) % flat.length;
  markActive();
}
