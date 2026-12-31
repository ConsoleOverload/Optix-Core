// "More" on a position: trailing stop, part exit, and closing the whole strategy it belongs to.
import { S } from './state.js';
import { priceInfo, lotOf } from './pricing.js';
import { exitPositions, setLevels } from './trade.js';
import { dialog, toast } from './ui.js';
import { esc, px, contract, money, tone } from './util.js';

export async function managePosition(dk, p) {
  const lots = Math.round(Math.abs(p.q) / lotOf(p.u, p.exp)), info = priceInfo(p.u, p.K, p.c, p.exp, p.expTs), group = p.g ? S.pf[dk].pos.filter(x => x.g === p.g) : [p];
  const pl = group.reduce((a, x) => { const i = priceInfo(x.u, x.K, x.c, x.exp, x.expTs); return a + (i ? (i.v - x.e) * x.q - (x.fee || 0) : 0); }, 0);
  let exit = null;
  const ok = await dialog({
    title: contract(p), confirm: 'Save trailing stop',
    body: `<p>${p.q > 0 ? 'Bought' : 'Sold'} at ${px(p.e, dk)}, now ${info ? px(info.v, dk) : '—'}.</p>
      <label class="field mt">Trailing stop distance<input class="input num" name="trail" type="number" min="0" step="any" inputmode="decimal" value="${esc(p.trail)}" placeholder="Off">
        <span class="field-hint">The stop-loss follows the price at this distance when it moves your way, and stays put when it does not. Checked on the server. Empty = off.</span></label>
      ${lots > 1 ? `<div class="mg-row"><label class="field">Exit part: lots of ${lots}<input class="input num" id="mgLots" type="number" min="1" max="${lots - 1}" step="1" value="${Math.floor(lots / 2)}" inputmode="numeric"></label>
        <button type="button" class="btn btn-secondary" id="mgPart">Exit these lots</button></div>` : ''}
      ${group.length > 1 ? `<div class="mg-row"><p>Part of a strategy with ${group.length} open legs, together <b class="${tone(pl)}">${money(pl, dk, { sign: true })}</b>.</p>
        <button type="button" class="btn btn-danger" id="mgAll">Exit all ${group.length} legs</button></div>` : ''}`,
    onOpen: d => {
      const leave = f => () => { exit = f; d.querySelector('[data-cancel]').click(); };
      const part = d.querySelector('#mgPart'), all = d.querySelector('#mgAll');
      if (part) part.addEventListener('click', () => {
        const n = Math.round(+d.querySelector('#mgLots').value);
        if (n >= 1 && n < lots) leave(() => exitPositions(dk, [p.id], n))();
        else d.querySelector('.dialog-err').textContent = `Enter 1 to ${lots - 1} lots, or use Exit to close all of it.`;
      });
      if (all) all.addEventListener('click', leave(() => exitPositions(dk, group.map(x => x.id))));
    },
    onSubmit: async fd => {
      const t = String(fd.get('trail') || '').trim();
      if (t && !(+t > 0)) throw new Error('Enter a distance greater than zero, or leave it empty.');
      if ((t ? +t : null) !== (p.trail ?? null)) await setLevels(dk, p.id, { trail: t ? +t : null });
    },
  });
  if (exit) await exit();
  else if (ok) toast('Saved.', { kind: 'success', timeout: 2500 });
}
