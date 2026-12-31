// Trade coach: splits the result of a closed trade into price movement, time, volatility, spread and
// charges, and looks for patterns across trades. It only uses values recorded when the trade was
// opened and closed; trades without them (made before the coach existed) are left out, not guessed.
import { S } from './state.js';
import { bs, intr, RATE, YEAR_MS } from './pricing.js';
import { barChart } from './charts.js';
import { dialog } from './ui.js';
import { $, esc, money, tone, contract, shortDate, duration, cutoff, DESKS } from './util.js';

const PARTS = [['dir', 'Price movement'], ['time', 'Time passing'], ['vol', 'Volatility'], ['other', 'Bid-ask gap'], ['fee', 'Charges']];
const PHRASE = { dir: 'the price move', time: 'time passing', vol: 'the change in implied volatility', other: 'the gap between buying and selling prices', fee: 'charges' };

function expiryTs(code, dk, u) {
  let m = /^(\d{4})-(\d{2})-(\d{2})(T12)?$/.exec(code || '');
  if (m) return Date.UTC(+m[1], m[2] - 1, +m[3], dk === 'IN' ? 10 : m[4] ? 12 : 8, dk === 'IN' && cutoff(code, dk, u).startsWith('15:45') ? 15 : 0);     // 15:30 or 15:45 IST; 12:00 UTC on Delta India, else 08:00 UTC
  m = /^(\d{2})(\d{2})(\d{2})$/.exec(code || '');
  return m ? Date.UTC(2000 + +m[3], m[2] - 1, +m[1], 12) : null;
}

/**
 * {dir, time, vol, other, fee, gross, net} of one closed trade, or null when it was not recorded.
 * Black-Scholes is evaluated with each of price, time and volatility changed alone and together, and
 * each factor gets its average effect over every order of change, so the parts do not depend on
 * which is counted first and always add up to the result.
 */
export function attribute(j, dk) {
  const fee = j.fee || 0, gross = j.pl + fee;
  if (j.c === 'F') return { delta: gross, gamma: 0, dir: gross, time: 0, vol: 0, other: 0, fee: -fee, gross, net: j.pl };
  const ts = expiryTs(j.exp, dk, j.u);
  if (!(j.s0 > 0 && j.iv0 > 0 && j.s1 > 0 && ts && j.t0 > 0)) return null;
  const iv1 = j.iv1 > 0 ? j.iv1 : j.iv0;      // settled at expiry: volatility no longer matters
  // f0 and f1: where the options saw the underlying, which is what their volatility goes by. At expiry the index counts.
  const seen = [j.f0 || j.s0, j.f1 || (j.settled ? j.s1 : j.s1 * (j.f0 || j.s0) / j.s0)];
  const v = (s, t, iv) => {
    const at = t ? j.t1 : j.t0, vol = (iv ? iv1 : j.iv0) / 100;
    return at >= ts ? intr(s ? j.s1 : j.s0, j.K, j.c) : bs(seen[s], j.K, j.c, (ts - at) / YEAR_MS, vol, RATE[dk]).price;
  };
  const f = {};
  for (const s of [0, 1]) for (const t of [0, 1]) for (const i of [0, 1]) f[`${s}${t}${i}`] = v(s, t, i);
  const avg = (a, b, c, d) => j.q * (a / 3 + b / 6 + c / 6 + d / 3);
  const dir = avg(f['100'] - f['000'], f['110'] - f['010'], f['101'] - f['001'], f['111'] - f['011']);
  const time = avg(f['010'] - f['000'], f['110'] - f['100'], f['011'] - f['001'], f['111'] - f['101']);
  const vol = avg(f['001'] - f['000'], f['101'] - f['100'], f['011'] - f['010'], f['111'] - f['110']);
  const delta = j.q * (seen[1] - seen[0]) * bs(seen[0], j.K, j.c, (ts - j.t0) / YEAR_MS, j.iv0 / 100, RATE[dk]).delta;      // had the option kept the delta it was bought with
  return { delta, gamma: dir - delta, dir, time, vol, other: gross - dir - time - vol, fee: -fee, gross, net: j.pl };
}

const sum = (list, k) => list.reduce((a, x) => a + x[k], 0);
export function combine(list) {
  return Object.fromEntries(['delta', 'gamma', 'dir', 'time', 'vol', 'other', 'fee', 'gross', 'net'].map(k => [k, sum(list, k)]));
}

/** One or two sentences on what decided the result, and what to take from it. */
export function verdict(a, legs, dk) {
  const m = v => money(Math.abs(v), dk), parts = ['dir', 'time', 'vol', 'other', 'fee'];
  const worst = parts.reduce((x, k) => (a[k] < a[x] ? k : x)), best = parts.reduce((x, k) => (a[k] > a[x] ? k : x));
  const big = parts.reduce((t, k) => t + Math.abs(a[k]), 0) * 0.05;     // ignore anything too small to matter
  let text;
  if (a.net <= 0 && a.gross > 0) text = `The trade made ${m(a.gross)} before charges, but ${m(a.fee)} of charges turned it into a loss.`;
  else if (a.net <= 0 && a.dir > big) text = `You were right about the price: its move was worth ${m(a.dir)}. But ${PHRASE[worst]} cost you ${m(a[worst])}.`;
  else if (a.net <= 0) text = a[worst] < 0 ? `The biggest cost was ${PHRASE[worst]}: ${m(a[worst])}.` : 'The trade ended where it began.';
  else text = `Most of the profit came from ${PHRASE[best]}: ${m(a[best])}.` + (a[worst] < -big ? ` ${PHRASE[worst][0].toUpperCase() + PHRASE[worst].slice(1)} took back ${m(a[worst])}.` : '');
  const one = legs.length === 1 ? legs[0] : null, k = a.net <= 0 && a.gross > 0 ? 'fee' : worst;
  const ivMove = one && one.iv0 > 0 && one.iv1 > 0 ? `Implied volatility went from ${one.iv0.toFixed(1)}% to ${one.iv1.toFixed(1)}% while you held it. ` : '';
  const lesson = a[k] >= -big ? '' : {
    dir: 'The price went against the position. Compare the loss with what you had planned to risk: a stop-loss or a spread fixes that amount in advance.',
    time: 'A bought option loses value every day, fastest near expiry. A later expiry, or a spread that also sells an option, loses less to time.',
    vol: ivMove + 'Bought options lose value when implied volatility falls, and sold options when it rises. Check whether it is unusually high or low before you enter, especially around events.',
    other: 'You buy at the ask and sell at the bid, so the gap is a cost on every trade. Strikes with more volume usually have a smaller gap.',
    fee: 'Charges are due whether a trade wins or loses, so they matter most when the possible gain is small. Compare the two before you enter.',
  }[k];
  return { text, lesson };
}

/** The price movement split into the exposure at entry (delta) and how it changed on the way (gamma). */
export const splitWords = (a, dk) => `Of the price movement, ${money(a.delta, dk, { sign: true })} came from the exposure you entered with (delta) and ${money(a.gamma, dk, { sign: true })} from that exposure changing as the price moved (gamma).`;

/** Closed trades grouped into the strategies they were opened as. */
export function strategies(journal) {
  const groups = new Map();
  for (const j of journal) {
    const k = j.g ? 'g' + j.g : `i${j.id}|${j.t1}`;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(j);
  }
  return [...groups.values()];
}

const chartOf = (el, a, dk) => barChart(el, {
  bars: PARTS.map(([k, label]) => ({ label, value: a[k] })), fmt: v => money(v, dk, { sign: true }),
  ariaLabel: PARTS.map(([k, l]) => `${l} ${money(a[k], dk, { sign: true })}`).join(', '),
});

/** The review of one closed trade, with every leg of the strategy it belonged to. */
export function openReview(dk, j) {
  const legs = j.g ? S.pf[dk].journal.filter(x => x.g === j.g) : [j];
  const open = j.g ? S.pf[dk].pos.filter(p => p.g === j.g).length : 0;
  const parts = legs.map(x => attribute(x, dk)), known = parts.every(Boolean), a = known ? combine(parts) : null;
  const net = sum(legs, 'pl'), says = a && verdict(a, legs, dk);
  const held = Math.max(...legs.map(x => x.t1)) - Math.min(...legs.map(x => x.t0 || x.t1));
  return dialog({
    title: legs.length > 1 ? `Review: ${legs[0].u} ${legs.length}-leg strategy` : `Review: ${contract(j)}`,
    wide: true, cancel: '', confirm: 'Done',
    body: `<p class="rv-net"><b class="${tone(net)}">${money(net, dk, { sign: true })}</b> <span>after charges · held ${duration(held)}</span></p>
      ${open ? `<p class="faint">${open} leg${open > 1 ? 's' : ''} of this strategy ${open > 1 ? 'are' : 'is'} still open, so this is not the final result.</p>` : ''}
      ${says ? `<p class="rv-say">${esc(says.text)}</p>${says.lesson ? `<p class="rv-lesson">${esc(says.lesson)}</p>` : ''}
        <h3 class="eyebrow mt">Where the result came from</h3><div class="chart-box" id="rvChart"></div>
        ${Math.abs(a.gamma) >= 0.5 ? `<p>${splitWords(a, dk)}</p>` : ''}<p class="faint">Estimated with Black-Scholes from the price and implied volatility recorded when you opened and closed. The parts add up to your result.</p>`
      : '<p>This trade was opened before the trade coach was added, so the prices and volatility it needs were not recorded. New trades can be reviewed in full.</p>'}
      ${legs.length > 1 ? `<table class="tbl mt"><thead><tr><th class="l">Leg</th><th>P&amp;L</th></tr></thead><tbody>${legs.map(x =>
        `<tr><td class="l">${x.q > 0 ? 'Bought' : 'Sold'} ${esc(contract(x))} ${x.exp && x.c !== 'F' ? `<span class="pill">${esc(shortDate(x.exp))}</span>` : ''}</td><td class="${tone(x.pl)}">${money(x.pl, dk, { sign: true })}</td></tr>`).join('')}</tbody></table>` : ''}`,
    onOpen: dlg => { if (a) chartOf(dlg.querySelector('#rvChart'), a, dk); },
  });
}

// ------------------------------------------------------------------ patterns across trades
const MIN = 5;      // fewer trades than this say nothing about habits
/** Observations about a list of closed trades: [{ tone, text }], most costly first. */
export function patterns(trades, dk) {
  const all = strategies(trades), rows = all.map(legs => ({ legs, pl: sum(legs, 'pl'), parts: legs.map(x => attribute(x, dk)) }));
  if (rows.length < MIN) return [];
  const out = [], m = v => money(Math.abs(v), dk), add = (cost, text) => out.push({ cost, text });
  const wins = rows.filter(r => r.pl > 0), losses = rows.filter(r => r.pl < 0);
  const fees = sum(trades.map(x => ({ fee: x.fee || 0 })), 'fee'), gross = sum(trades, 'pl') + fees;
  if (fees > 0 && gross > 0 && fees / gross > 0.2) add(fees, `Charges took ${m(fees)}, which is ${Math.round(fees / gross * 100)}% of what your trades made before charges.`);
  if (wins.length >= 2 && losses.length >= 2) {
    const aw = sum(wins, 'pl') / wins.length, al = -sum(losses, 'pl') / losses.length;
    if (al > aw * 1.5) add(al * losses.length - aw * losses.length, `Your average loss (${m(al)}) is ${(al / aw).toFixed(1)} times your average gain (${m(aw)}). You need to win ${Math.ceil(al / (al + aw) * 100)}% of trades just to break even, and you have won ${Math.round(wins.length / rows.length * 100)}%.`);
    const held = rs => rs.reduce((t, r) => t + Math.max(...r.legs.map(x => x.t1)) - Math.min(...r.legs.map(x => x.t0 || x.t1)), 0) / rs.length;
    if (held(losses) > held(wins) * 1.5) add(1, `You hold losing trades for ${duration(held(losses))} on average but winning ones for only ${duration(held(wins))}. Closing gains early and waiting on losses is a common and costly habit.`);
  }
  const bought = trades.filter(x => x.c !== 'F' && x.q > 0).map(x => attribute(x, dk)).filter(Boolean);
  const time = sum(bought, 'time'), move = sum(bought, 'dir');
  if (bought.length >= MIN && time < 0 && -time > Math.max(0, move)) add(-time, `On the options you bought, time decay cost ${m(time)}, more than price movement ${move >= 0 ? `earned (${m(move)})` : 'could make up'}.`);
  const known = rows.filter(r => r.parts.every(Boolean)), right = known.filter(r => r.pl < 0 && sum(r.parts, 'dir') > 0);
  if (right.length >= 2) add(-sum(right, 'pl'), `In ${right.length} losing trades you were right about the price but still lost, ${m(sum(right, 'pl'))} in total. Time, volatility or charges outweighed the move.`);
  return out.sort((a, b) => b.cost - a.cost).slice(0, 4);
}

/** How often trades turned out profitable against the probability shown when they were placed.
 *  { n, expected, actual, bands: [{ lo, hi, n, expected, actual }] } or null without such trades. */
export function predictionScore(trades) {
  const rows = strategies(trades).filter(l => l[0].pop != null).map(l => ({ p: l[0].pop, win: sum(l, 'pl') > 0 ? 1 : 0 }));
  if (!rows.length) return null;
  const mean = (l, k) => sum(l, k) / l.length;
  const bands = [[0, 0.3], [0.3, 0.5], [0.5, 0.7], [0.7, 1.01]].map(([lo, hi]) => ({ lo, hi, l: rows.filter(r => r.p >= lo && r.p < hi) }))
    .filter(b => b.l.length).map(b => ({ lo: b.lo, hi: Math.min(1, b.hi), n: b.l.length, expected: mean(b.l, 'p'), actual: mean(b.l, 'win') }));
  return { n: rows.length, expected: mean(rows, 'p'), actual: mean(rows, 'win'), bands };
}

function scoreHtml(trades) {
  const s = predictionScore(trades), pc = v => Math.round(v * 100) + '%';
  if (!s) return '';
  const gap = s.actual - s.expected, enough = s.n >= 20;
  return `<div class="section-gap"><h3 class="eyebrow">Prediction score</h3>
    <p class="chart-cap">When you placed ${s.n === 1 ? 'this trade' : `these ${s.n} trades`}, the ${s.n === 1 ? '' : 'average '}chance of profit shown was <b>${pc(s.expected)}</b>. <b>${pc(s.actual)}</b> made money.
      ${!enough ? `With fewer than 20, luck decides most of the difference.` : Math.abs(gap) < 0.1 ? 'That is about what the odds said.' : gap < 0 ? 'You win less often than the odds said: look at how you exit, and at charges.' : 'You win more often than the odds said.'}</p>
    <div class="ws-body free"><table class="tbl score"><thead><tr><th class="l" scope="col">Chance shown</th><th scope="col">Trades</th><th scope="col">Expected wins</th><th scope="col">Actual wins</th></tr></thead><tbody>
    ${s.bands.map(b => `<tr><td class="l">${pc(b.lo)} to ${pc(b.hi)}</td><td>${b.n}</td><td>${pc(b.expected)}</td><td>${pc(b.actual)}</td></tr>`).join('')}</tbody></table></div></div>`;
}

/** Coach panel in Analytics. */
export function renderCoach(box, trades, dk) {
  const parts = trades.map(x => attribute(x, dk)), known = parts.filter(Boolean);
  if (!known.length) {
    box.innerHTML = `<div class="empty"><h3>${trades.length ? 'No trades the coach can analyse yet' : 'The coach starts with your first closed trade'}</h3>
      <p>It splits each result into price movement, time, volatility and charges. ${trades.length ? 'Trades opened before it was added did not record the values it needs.' : ''}</p></div>`;
    return;
  }
  const a = combine(known), list = patterns(trades, dk), n = strategies(trades).length;
  box.innerHTML = `<div class="grid-2">
      <div><h3 class="eyebrow">Where your results came from</h3><p class="chart-cap">${known.length === trades.length ? `All ${known.length} closed contracts` : `${known.length} of ${trades.length} closed contracts; the rest were opened before the coach was added`} in this range, on the ${DESKS[dk].name}.</p>
        <div class="chart-box" id="coChart"></div></div>
      <div><h3 class="eyebrow">What stands out</h3>
        ${list.length ? `<ul class="coach-list">${list.map(x => `<li>${esc(x.text)}</li>`).join('')}</ul>`
        : `<p class="chart-cap">${n < MIN ? `Patterns appear after ${MIN} closed trades; you have ${n}. Until then, open <b>Review</b> next to a trade in the journal.` : 'No costly habit stands out in this range.'}</p>`}</div></div>${scoreHtml(trades)}`;
  chartOf($('#coChart'), a, dk);
}
