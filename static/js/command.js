// What was typed into the box at the top of the page: a trade such as "sell 25300 ce 2", or a search.
// Nothing in here touches the page, so all of it is tested (tests/frontend.test.mjs).

const SIDE = { buy: 1, b: 1, long: 1, sell: -1, s: -1, short: -1, write: -1 };
const TYPE = { ce: 'C', c: 'C', call: 'C', calls: 'C', pe: 'P', p: 'P', put: 'P', puts: 'P' };
const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
const FAR = Math.log(1.6);      // a number further than this from the price is not taken for a strike

/**
 * Read a trade. Returns null if the text is something else, or
 *   { u, s, c, K, atm, lots, exp, day, more, far }
 * s: 1 buy, -1 sell, 0 not said; c: 'C', 'P' or ''; exp: the expiry's code, if one was named; day: an expiry that was
 * named but is not listed; more: true while the strike is still missing; far: a number too far from the price to be one.
 *
 * cur: the instrument on screen; find: symbol -> true if there is one; spot: symbol -> price or null;
 * expiries: symbol -> [{ code }].
 */
export function parseTrade(text, { cur, find = () => false, spot = () => null, expiries = () => [] }) {
  const words = text.toLowerCase().replace(/(\d),(?=\d)/g, '$1').split(/[^a-z0-9.&-]+/).filter(Boolean);
  const digits = words.some(w => /\d/.test(w)), nums = [];
  let s = 0, c = '', u = null, K = null, lots = null, atm = false, date = null, other = false;
  const count = v => { if (lots == null && v >= 1) lots = Math.min(1000, Math.round(v)); };
  words.forEach((w, i) => {
    const short = w.length === 1 && !digits;      // a lone "s" is the start of a name, "s 25300 ce" is a sale
    const mon = MONTHS.indexOf(w.slice(0, 3));
    let m;
    if (SIDE[w] && !short) s = s || SIDE[w];
    else if (TYPE[w] && !short) c = c || TYPE[w];
    else if (w === 'atm') atm = true;
    else if ((m = w.match(/^(\d+(?:\.\d+)?)(ce|pe|c|p)$/))) { K = +m[1]; c = c || TYPE[m[2]]; }
    else if ((m = w.match(/^(?:x(\d+)|(\d+)(?:x|lots?))$/))) count(+(m[1] || m[2]));
    else if (/^lots?$/.test(w)) { const n = nums.findLast(x => x.i === i - 1); if (n) { n.used = true; count(n.v); } }
    else if (/^\d+(?:\.\d+)?$/.test(w)) nums.push({ v: +w, i });
    else if (find(w.toUpperCase())) u = w.toUpperCase();
    else if (mon >= 0 && w.length <= 9 && (nums.some(x => x.i === i - 1) || /^\d{1,2}$/.test(words[i + 1] || ''))) date = { mon, i };
    else other = true;
  });
  u = u || cur;
  let exp = null, day = null;
  if (date) {      // "12 jan" or "jan 12"
    const n = nums.find(x => x.i === date.i - 1 && x.v <= 31) || nums.find(x => x.i === date.i + 1 && x.v <= 31);
    if (n) {
      n.used = true;
      const tail = `-${String(date.mon + 1).padStart(2, '0')}-${String(n.v).padStart(2, '0')}`, e = expiries(u).find(x => x.code.slice(4, 10) === tail);
      if (e) exp = e.code; else day = `${n.v} ${MONTHS[date.mon][0].toUpperCase()}${MONTHS[date.mon].slice(1)}`;
    }
  }
  let far = null;
  const left = nums.filter(x => !x.used), px = spot(u), off = v => (px ? Math.abs(Math.log(v / px)) : -v);
  if (K == null && !atm && left.length) {      // of several numbers, the strike is the one nearest to the price
    const best = left.reduce((a, x) => (off(x.v) < off(a.v) ? x : a));
    if (best.v > 0 && (!px || off(best.v) < FAR)) { K = best.v; best.used = true; }
    else if (best.v >= 10) { far = best.v; best.used = true; }
  }
  const rest = left.find(x => !x.used);
  if (rest) count(rest.v);
  const has = K != null || atm;
  if (has ? !(s || c || !other) : !s || other) return null;
  return { u, s, c, K, atm, lots: lots || 1, exp, day, more: !has, far };
}

/** Every complete trade the text can mean: "25300" alone could be a call or a put, bought or sold. */
export function tradeChoices(t) {
  if (!t || t.more) return [];
  return (t.s ? [t.s] : [1, -1]).flatMap(s => (t.c ? [t.c] : ['C', 'P']).map(c => ({ ...t, s, c })));
}

/** The strike to use from those listed: { K, exact }, or null if the wanted one lies outside them. */
export function pickStrike(listed, K) {
  if (!listed.length) return null;
  if (listed.includes(K)) return { K, exact: true };
  if (K < Math.min(...listed) || K > Math.max(...listed)) return null;
  return { K: listed.reduce((a, k) => (Math.abs(k - K) < Math.abs(a - K) ? k : a)), exact: false };
}

/** How well an instrument matches: 1 best, 6 weakest, 0 not at all. q in capitals. */
export function rank(i, q) {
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

/** Whether every word typed begins a word of the action's name or of its other names. */
export function matchesAction(a, text) {
  const have = `${a.label} ${a.words || ''}`.toLowerCase().split(/[^a-z0-9]+/);
  return text.toLowerCase().split(/\s+/).filter(Boolean).every(w => have.some(h => h.startsWith(w)));
}
