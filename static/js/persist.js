// The browser's copy of the desks. The server owns them: `act` sends a command and takes over the
// desk that comes back, `sync` picks up what the server did on its own.
import { S, emit, getPref, setPref } from './state.js';
import { api, serverNow } from './api.js';
import { announce, toast, sound } from './ui.js';
import { notifyAway } from './alerts.js';

const DESK_IDS = ['IN', 'GL'];

/** Take over a desk from the server. The long lists are sent only when they changed: whole, just their
 *  new entries under "append", or changed trades under "edit" as [number, trade]. */
export function adopt(dk, st) {
  const cur = S.pf[dk] || {}, { append = {}, edit = [], ...next } = st;
  for (const k of ['journal', 'equity']) next[k] = next[k] || (append[k] ? (cur[k] || []).concat(append[k]) : cur[k] || []);
  if (edit.length) {
    next.journal = next.journal.slice();
    for (const [n, j] of edit) next.journal[n - 1] = j;
  }
  S.pf[dk] = next;
}

/** The review of a closed trade. The coach is loaded the first time it is needed. */
export const review = (dk, j) => import('./coach.js').then(m => m.openReview(dk, j));

let running = 0;
const newKey = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2));
/**
 * Send a command for a desk. Resolves to the server's answer; throws with a message fit to show. If the
 * connection drops, it is sent once more with the same key, so it can never be carried out twice.
 */
export async function act(path, dk, body = {}) {
  const key = newKey(), era = S.era, practice = !!S.replay;
  if (practice) path = path.replace('/api/', '/api/replay/');      // the same commands, on the practice desk
  running++;
  emit('save-status', { state: 'saving' });
  try {
    const seen = practice ? { p: S.replay.path.length ? S.replay.path[S.replay.path.length - 1][0] : 0 } : {};
    const send = () => api('POST', path, { ...body, ...seen, desk: dk, key, h: S.pf[dk].h });
    let d;
    try { d = await send(); } catch (e) {
      if (e.status !== 0) throw e;
      await new Promise(r => setTimeout(r, 800));
      d = await send();
    }
    if (era !== S.era) return d;
    if (d.state.rev >= S.pf[dk].rev) adopt(dk, d.state);
    if (practice) emit('practice', d); else tellNew();
    emit('portfolio', { desk: dk });
    return d;
  } catch (e) {
    sync();      // show the desk as it really is
    throw e;
  } finally {
    running--;
    if (!running) emit('save-status', { state: 'saved' });
  }
}

let syncing = false;
/** Pick up stops, targets, limit fills, alerts and settlements done by the server. */
export async function sync(settle = false) {
  if (syncing || S.replay) return;      // practising: the real desks are caught up with afterwards
  syncing = true;
  try {
    const { IN, GL } = S.pf, d = await api('GET', `/api/sync?IN=${IN.rev}&GL=${GL.rev}&hIN=${IN.h}&hGL=${GL.h}${settle ? '&settle=true' : ''}`);
    let changed = false;
    for (const dk of DESK_IDS) {
      const st = d.portfolios[dk];
      // a command may have finished while this was travelling: then this answer is out of date
      if (!st || st.rev <= S.pf[dk].rev || S.pf[dk] !== { IN, GL }[dk]) continue;
      adopt(dk, st);
      changed = true;
    }
    if (changed) { tellNew(); emit('portfolio', {}); emit('equity', {}); }
  } catch { /* the next sync tries again; lost connections are reported by the market feed */ }
  finally { syncing = false; }
}

let lastSettle = 0;
/** Ask the server to settle anything expired. The browser clock only triggers the check. */
export function requestSettle(force = false) {
  if (!force && serverNow() - lastSettle < 10000) return;
  lastSettle = serverNow();
  sync(true);
}

// ------------------------------------------------------------------ notices
const noticeKey = dk => `paperdesk.seen.${S.user ? S.user.id : ''}.${dk}`;
const ICON = { stop: 'shield', target: 'target', alert: 'bell', settled: 'hourglass' };
const TONE = { stop: 'warn', target: 'success', filled: 'success', alert: 'warn', settled: 'warn', rejected: 'warn', cancelled: 'info' };

function unseen() {
  const out = [];
  for (const dk of DESK_IDS) {
    const list = (S.pf[dk] && S.pf[dk].notices) || [], seen = +(getPref(noticeKey(dk)) || getPref(`paperdesk.seen.${S.user ? S.user.id : ''}`, '0') || 0);
    out.push(...list.filter(n => n.ts > seen).map(n => ({ dk, n })));
    if (list.length) setPref(noticeKey(dk), String(Math.max(seen, ...list.map(n => n.ts))));
  }
  return out;
}
function show({ dk, n }, tell = toast) {
  const j = n.ref != null && n.pl != null ? S.pf[dk].journal.findLast(x => x.id === n.ref) : null;
  tell(n.text, { kind: TONE[n.kind] || 'info', icon: ICON[n.kind], timeout: 12000, action: j ? { label: 'Review', fn: () => review(dk, j) } : null });
}
/** Announce server events that have not been shown yet. */
export function tellNew() {
  for (const x of unseen()) {
    show(x, announce);
    notifyAway(x.n.text);
    sound(x.n.pl != null ? (x.n.pl > 0 ? 'gain' : 'loss') : x.n.kind === 'cancelled' || x.n.kind === 'rejected' ? 'cancel' : 'order');
  }
}
export function showUnseenNotices() {
  const fresh = unseen();
  if (!fresh.length) return;
  if (fresh.length > 3) toast(`While you were away: ${fresh.length} events. The latest are shown here; the rest are under Activity.`, { kind: 'warn', timeout: 12000 });
  fresh.slice(-3).forEach(x => show(x));
}

// ------------------------------------------------------------------ import from the first version (localStorage)
export function legacyData() {
  const out = {};
  for (const [old, dk] of [['IN', 'IN'], ['CX', 'GL']]) {
    try {
      const d = JSON.parse(localStorage.getItem('paperdesk.v2.' + old) || 'null');
      if (d && ((d.pos || []).length || (d.journal || []).length)) out[dk] = d;
    } catch { /* ignore corrupt data */ }
  }
  return out;
}
const hasExpiry = x => x.c === 'F' || /^(\d{4}-\d{2}-\d{2}(T12)?|\d{6})$/.test(x.exp || '') || x.expTs > 0;
/** Returns how many positions could not be carried over (no expiry date); their cost is refunded. */
export async function importLegacy() {
  const L = legacyData();
  let dropped = 0;
  for (const dk of Object.keys(L)) {
    const d = L[dk], cur = S.pf[dk], known = x => S.inst[x.u] && S.inst[x.u].desk === dk;
    const pos = (d.pos || []).filter(known), lost = pos.filter(x => !hasExpiry(x));
    dropped += lost.length;
    await act('/api/import', dk, { data: {
      cash: (d.cash ?? cur.cash) + lost.reduce((a, x) => a + x.q * x.e, 0), start: d.START || cur.start, real: d.real || 0, uid: d.uid || 0,
      pos: pos.filter(hasExpiry), pendingOrders: (d.pendingOrders || []).filter(o => known(o) && hasExpiry(o) && o.targetPx > 0), journal: d.journal || [],
    } });
  }
  setPref('legacy', '1');
  return dropped;
}
