// Instrument picker: searchable combobox (ARIA 1.2 pattern) over the server's instrument list.
import { S, getPref, setPref } from './state.js';
import { warm } from './market.js';
import { $, esc, icon, debounce, GROUPS, KIND_LABEL } from './util.js';

let onSelect = () => {};
let hi = 0, flat = [];

export function initPicker(select) {
  onSelect = select;
  const root = $('#picker');
  root.innerHTML = `
    <button type="button" class="picker-btn" id="pickerBtn" aria-haspopup="listbox" aria-expanded="false" aria-controls="pickerPanel">
      <span class="sym" id="pickerSym">—</span><span class="nm" id="pickerName"></span>
      <span class="badge" id="pickerCcy"></span>${icon('chevron-down', 'ic-sm')}
      <span class="sr-only">Change instrument (shortcut: slash)</span>
    </button>
    <div class="picker-panel" id="pickerPanel" hidden>
      <div class="picker-search">${icon('search')}
        <input id="pickerInput" type="text" role="combobox" aria-expanded="true" aria-controls="pickerList"
          aria-autocomplete="list" aria-activedescendant="" autocomplete="off" spellcheck="false"
          placeholder="Search symbol or company, e.g. RELIANCE, SOL, gold" aria-label="Search instruments">
      </div>
      <div class="picker-list" id="pickerList" role="listbox" aria-label="Instruments"></div>
      <div class="picker-foot"><span><span class="kbd">↑</span> <span class="kbd">↓</span> move</span>
        <span><span class="kbd">Enter</span> select</span><span><span class="kbd">Esc</span> close</span><span><span class="kbd">/</span> open</span></div>
    </div>`;
  const btn = $('#pickerBtn'), panel = $('#pickerPanel'), input = $('#pickerInput');
  btn.addEventListener('click', () => (panel.hidden ? open() : close()));
  input.addEventListener('input', () => { hi = 0; render(); });
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); move(1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
    else if (e.key === 'Home') { e.preventDefault(); hi = 0; render(); }
    else if (e.key === 'End') { e.preventDefault(); hi = flat.length - 1; render(); }
    else if (e.key === 'Enter') { e.preventDefault(); if (flat[hi]) choose(flat[hi].sym); }
    else if (e.key === 'Escape') { e.preventDefault(); close(true); }
    else if (e.key === 'Tab') close(false);
  });
  $('#pickerList').addEventListener('click', e => {
    const o = e.target.closest('[data-pick]');
    if (o) choose(o.dataset.pick);
  });
  $('#pickerList').addEventListener('pointermove', e => {
    const o = e.target.closest('[data-idx]');
    if (o && +o.dataset.idx !== hi) { hi = +o.dataset.idx; markActive(); }
  });
  document.addEventListener('pointerdown', e => { if (!panel.hidden && !root.contains(e.target)) close(false); });
  document.addEventListener('keydown', e => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) || document.activeElement.isContentEditable;
    if (document.querySelector('dialog[open]')) return;
    if ((e.key === '/' && !typing) || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k')) {
      e.preventDefault();
      open();
    }
  });
}

export function setPickerLabel() {
  const i = S.inst[S.und];
  if (!i) return;
  $('#pickerSym').textContent = i.sym;
  $('#pickerName').textContent = i.name;
  $('#pickerCcy').textContent = i.currency;
}

function open() {
  if (S.replay) return;      // a practice session has one instrument
  const panel = $('#pickerPanel'), input = $('#pickerInput');
  panel.hidden = false;
  $('#pickerBtn').setAttribute('aria-expanded', 'true');
  input.value = '';
  hi = 0;
  render();
  input.focus();
}
function close(refocus) {
  const panel = $('#pickerPanel');
  if (panel.hidden) return;
  panel.hidden = true;
  $('#pickerBtn').setAttribute('aria-expanded', 'false');
  if (refocus) $('#pickerBtn').focus();
}
function choose(sym) {
  close(true);
  const rec = [sym, ...recent().filter(s => s !== sym)].slice(0, 5);
  setPref('recent', rec.join(','));
  onSelect(sym);
}
const recent = () => (getPref('recent', '') || '').split(',').filter(s => S.inst[s]);

function rank(i, q) {
  if (!q) return 0;
  const sym = i.sym.toUpperCase(), name = i.name.toUpperCase(), y = (i.yahoo || '').toUpperCase();
  if (sym === q || y === q) return 1;
  if (sym.startsWith(q)) return 2;
  if (name.startsWith(q)) return 3;
  if (sym.includes(q) || y.includes(q)) return 4;
  if (name.split(/[\s/&().-]+/).some(w => w.startsWith(q))) return 5;
  if (name.includes(q)) return 6;
  return 0;
}

function render() {
  const q = $('#pickerInput').value.trim().toUpperCase();
  const groups = [];
  if (!q) {
    const r = recent().map(s => S.inst[s]);
    if (r.length) groups.push(['Recent', r]);
    for (const [kind, label] of GROUPS) {
      const list = S.instruments.filter(i => i.kind === kind);
      if (list.length) groups.push([kind === 'stock' ? `${label} (${list.length})` : label, list]);
    }
  } else {
    const scored = S.instruments.map(i => [rank(i, q), i]).filter(([r]) => r > 0).sort((a, b) => a[0] - b[0]);
    if (scored.length) groups.push([`${scored.length} match${scored.length > 1 ? 'es' : ''}`, scored.map(([, i]) => i)]);
  }
  flat = groups.flatMap(([, l]) => l);
  hi = Math.max(0, Math.min(hi, flat.length - 1));
  let idx = 0;
  $('#pickerList').innerHTML = flat.length ? groups.map(([g, list], gi) => `
    <div role="group" aria-labelledby="pg-${gi}"><div class="picker-grp" id="pg-${gi}">${esc(g)}</div>
    ${list.map(i => {
      const n = idx++;
      return `<div class="picker-opt ${i.sym === S.und ? 'current' : ''}" role="option" id="po-${n}" data-idx="${n}" data-pick="${esc(i.sym)}" aria-selected="${n === hi}">
        <span class="sym">${esc(i.sym)}</span><span class="nm">${esc(i.name)}</span>
        <span class="meta"><span class="pill">${KIND_LABEL[i.kind]}</span><span class="pill">${i.currency}</span>${i.has_perp ? '<span class="pill">Perp</span>' : ''}</span></div>`;
    }).join('')}</div>`).join('')
    : `<div class="picker-empty">No instrument matches “${esc($('#pickerInput').value)}”. Try a ticker such as HDFCBANK or a name such as “Tata”.</div>`;
  markActive();
}
const warmActive = debounce(() => { const i = flat[hi]; if (i && !$('#pickerPanel').hidden) warm(i.sym); }, 150);
function markActive() {
  warmActive();
  const list = $('#pickerList');
  list.querySelectorAll('[role="option"]').forEach(o => o.setAttribute('aria-selected', String(+o.dataset.idx === hi)));
  const el = list.querySelector(`#po-${hi}`);
  $('#pickerInput').setAttribute('aria-activedescendant', el ? el.id : '');
  if (el) el.scrollIntoView({ block: 'nearest' });
}
function move(d) {
  if (!flat.length) return;
  hi = (hi + d + flat.length) % flat.length;
  markActive();
}
