// UI primitives: toasts, modal dialogs (native <dialog>), menus, tabs, popovers and sound cues.
import { $, esc, icon, uid } from './util.js';
import { emit, getPref, setPref } from './state.js';

// ------------------------------------------------------------------ toasts
const TOAST_ICON = { info: 'info', success: 'check', warn: 'alert', error: 'alert' };
export function toast(text, { kind = 'info', action = null, timeout } = {}) {
  const box = $('#toasts');
  if (!box) return;
  for (const old of [...box.children]) if (old.dataset.text === text) old.remove();      // repeated: show it once
  const el = document.createElement('div');
  el.dataset.text = text;
  if (kind === 'error') el.setAttribute('role', 'alert');
  el.className = `toast toast-${kind}`;
  el.innerHTML = `${icon(TOAST_ICON[kind] || 'info')}<span class="toast-text"></span>` +
    (action ? '<button type="button" class="act"></button>' : '') +
    `<button type="button" class="toast-x" aria-label="Dismiss notification">${icon('x', 'ic-sm')}</button>`;
  el.querySelector('.toast-text').textContent = text;
  const remove = () => el.remove();
  if (action) {
    const b = el.querySelector('.act');
    b.textContent = action.label;
    b.addEventListener('click', () => { remove(); action.fn(); });
  }
  el.querySelector('.toast-x').addEventListener('click', remove);
  box.appendChild(el);
  while (box.children.length > 4) box.firstElementChild.remove();
  let timer;
  const start = ms => { clearTimeout(timer); timer = setTimeout(remove, ms); };
  for (const ev of ['pointerenter', 'focusin']) el.addEventListener(ev, () => clearTimeout(timer));      // being read
  for (const ev of ['pointerleave', 'focusout']) el.addEventListener(ev, () => start(3000));
  start(timeout ?? (kind === 'warn' || kind === 'error' ? 9000 : 4500));
}

/** Something that happened on the desk. The bar at the top shows it if there is room for all of it (bar.js);
 *  otherwise, or when there is something to press, it is a toast as well. */
export function announce(text, opts = {}) {
  const e = { text, kind: opts.kind || 'info', icon: opts.icon || TOAST_ICON[opts.kind] || 'info', taken: false };
  emit('news', e);
  if (!e.taken || opts.action) toast(text, opts);
}

// ------------------------------------------------------------------ dialogs
/**
 * Modal dialog. body is trusted HTML built by the caller (all user text escaped).
 * onSubmit (optional, async) runs on the primary action; throw an Error to keep the dialog open
 * and show its message. Resolves true when confirmed, false when cancelled or closed.
 */
export function dialog({ title, body, confirm = 'Confirm', cancel = 'Cancel', tone = 'primary', wide = false,
  onSubmit = null, focus = 'confirm', onOpen = null, returnFocus = null }) {
  return new Promise(resolve => {
    const id = uid('dlg');
    const dlg = document.createElement('dialog');
    dlg.className = 'dialog' + (wide ? ' wide' : '');
    dlg.setAttribute('aria-labelledby', id + '-t');
    dlg.innerHTML = `<form method="dialog" class="dialog-card" novalidate>
      <header class="dialog-head"><h2 id="${id}-t">${esc(title)}</h2>
        <button type="button" class="icon-btn sm" data-close aria-label="Close dialog">${icon('x')}</button></header>
      <div class="dialog-body">${body}<p class="dialog-err" role="alert"></p></div>
      <footer class="dialog-foot">
        ${cancel ? `<button type="button" class="btn btn-secondary" data-close data-cancel>${esc(cancel)}</button>` : ''}
        <button type="submit" value="ok" class="btn btn-${tone}" data-ok>${esc(confirm)}</button>
      </footer></form>`;
    document.body.appendChild(dlg);
    const opener = document.activeElement;
    const form = dlg.querySelector('form');
    const okBtn = dlg.querySelector('[data-ok]');
    const err = dlg.querySelector('.dialog-err');
    let result = false;
    // close/cancel are plain buttons so that Enter in a field submits the primary action
    dlg.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => { dlg.close('cancel'); finish(); }));
    form.addEventListener('submit', async e => {
      const v = e.submitter ? e.submitter.value : 'ok';
      if (v !== 'ok') return;                  // cancel/close: let the dialog close
      e.preventDefault();
      if (!onSubmit) { result = true; dlg.close('ok'); finish(); return; }
      err.textContent = '';
      okBtn.disabled = true; okBtn.setAttribute('aria-busy', 'true');
      try {
        await onSubmit(new FormData(form), dlg);
        result = true;
        dlg.close('ok');
        finish();
      } catch (ex) {
        err.textContent = ex.message || String(ex);
      } finally {
        okBtn.disabled = false; okBtn.removeAttribute('aria-busy');
      }
    });
    let done = false;
    /** Called as soon as the dialog closes; the browser's own close event covers Escape. */
    function finish() {
      if (done) return;
      done = true;
      dlg.remove();
      // return focus to whatever opened the dialog; if that is now hidden (e.g. a closed menu), use returnFocus
      const back = opener && opener.isConnected && opener.offsetParent !== null ? opener : returnFocus;
      if (back) back.focus();
      resolve(result);
    }
    dlg.addEventListener('close', finish);
    dlg.showModal();
    if (onOpen) onOpen(dlg);
    const target = focus === 'cancel' ? dlg.querySelector('[data-cancel]')
      : focus === 'first' ? dlg.querySelector('.dialog-body input, .dialog-body select')
      : focus === 'confirm' ? okBtn : dlg.querySelector(focus);
    (target || okBtn).focus();
  });
}
export const confirmDialog = opts => dialog(opts);

// ------------------------------------------------------------------ menus (role=menu, arrow keys)
export function bindMenu(button, menu, { onOpen } = {}) {
  const items = () => Array.from(menu.querySelectorAll('[role^="menuitem"]:not([hidden])')).filter(b => b.offsetParent !== null);
  const close = (refocus = false) => {
    if (menu.hidden) return;
    menu.hidden = true; button.setAttribute('aria-expanded', 'false');
    if (refocus) button.focus();
  };
  const open = (first = true) => {
    if (onOpen) onOpen();
    menu.hidden = false; button.setAttribute('aria-expanded', 'true');
    const list = items();
    if (list.length) (first ? list[0] : list[list.length - 1]).focus();
  };
  button.addEventListener('click', () => (menu.hidden ? open() : close()));
  button.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); open(e.key === 'ArrowDown'); }
  });
  menu.addEventListener('keydown', e => {
    const list = items(), i = list.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') { e.preventDefault(); list[(i + 1) % list.length].focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); list[(i - 1 + list.length) % list.length].focus(); }
    else if (e.key === 'Home') { e.preventDefault(); list[0].focus(); }
    else if (e.key === 'End') { e.preventDefault(); list[list.length - 1].focus(); }
    else if (e.key === 'Escape') { e.preventDefault(); close(true); }
    else if (e.key === 'Tab') close(false);
  });
  menu.addEventListener('click', e => { if (e.target.closest('[role="menuitem"]')) close(false); });      // a choice (menuitemradio) leaves it open
  document.addEventListener('pointerdown', e => {
    if (!menu.hidden && !menu.contains(e.target) && !button.contains(e.target)) close(false);
  });
  return { open, close };
}

// ------------------------------------------------------------------ popover (non-modal)
/** button: one, or several that open the same popover. */
export function bindPopover(button, pop, { onOpen } = {}) {
  const buttons = [].concat(button);
  let by = buttons[0];
  const mark = on => buttons.forEach(b => b.setAttribute('aria-expanded', String(on)));
  const close = (refocus = false) => {
    if (pop.hidden) return;
    pop.hidden = true; mark(false);
    if (refocus) by.focus();
  };
  buttons.forEach(b => {
    b.addEventListener('click', () => {
      if (!pop.hidden) return close();
      by = b;
      if (onOpen) onOpen();
      pop.hidden = false; mark(true);
    });
    b.addEventListener('keydown', e => { if (e.key === 'Escape') close(false); });
  });
  pop.addEventListener('keydown', e => { if (e.key === 'Escape') { e.preventDefault(); close(true); } });
  document.addEventListener('pointerdown', e => {
    if (!pop.hidden && !pop.contains(e.target) && !buttons.some(b => b.contains(e.target))) close(false);
  });
  return { close, isOpen: () => !pop.hidden };
}

// ------------------------------------------------------------------ tabs (role=tablist, arrow keys)
export function bindTabs(list, onSelect) {
  list.addEventListener('click', e => {
    const t = e.target.closest('[role="tab"]');
    if (t && list.contains(t)) onSelect(t.dataset.tab, t);
  });
  list.addEventListener('keydown', e => {
    const tabs = Array.from(list.querySelectorAll('[role="tab"]:not([hidden])'));
    const i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    let j = null;
    if (e.key === 'ArrowRight') j = (i + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') j = (i - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = tabs.length - 1;
    if (j == null) return;
    e.preventDefault();
    tabs[j].focus();
    onSelect(tabs[j].dataset.tab, tabs[j]);
  });
}
export function setTabState(list, active) {
  list.querySelectorAll('[role="tab"]').forEach(t => {
    const on = t.dataset.tab === active;
    t.setAttribute('aria-selected', String(on));
    t.tabIndex = on ? 0 : -1;
  });
}

// ------------------------------------------------------------------ sound cues
let soundOn = getPref('sound', 'true') !== 'false';
let audio = null;
export const soundEnabled = () => soundOn;
/** Browsers keep audio silent until the page is touched once: unlock it then, so later alerts are heard. */
export function unlockAudio() {
  const go = () => {
    try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); audio.resume(); } catch { /* audio unavailable */ }
  };
  for (const ev of ['pointerdown', 'keydown']) window.addEventListener(ev, go, { once: true, capture: true });
}
export function setSound(on) { soundOn = on; setPref('sound', on); }
function tones(freqs, type = 'sine', dur = 0.14) {
  if (!soundOn) return;
  try {
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    if (audio.state === 'suspended') audio.resume();
    freqs.forEach((f, i) => {
      const o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime + i * 0.09;
      o.type = type; o.frequency.setValueAtTime(f, t);
      g.gain.setValueAtTime(0.12, t); g.gain.exponentialRampToValueAtTime(0.001, t + dur);
      o.connect(g); g.connect(audio.destination); o.start(t); o.stop(t + dur);
    });
  } catch { /* audio unavailable */ }
}
export function sound(kind) {
  if (kind === 'order') tones([600, 900]);
  else if (kind === 'gain') tones([523, 659, 784], 'triangle', 0.16);
  else if (kind === 'loss') tones([440, 330, 247], 'sine', 0.2);
  else if (kind === 'cancel') tones([350, 280], 'sine', 0.1);
}
