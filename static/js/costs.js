// Trading charges. The rates come from the server (app/costs.py); the formulas mirror it, and
// tests/costs.json checks that both give the same answers.
import { S } from './state.js';

/** Are charges included on this desk? On unless switched off in the account menu. */
export const costsOn = dk => !!S.costs && (!S.pf[dk] || S.pf[dk].costs !== false);
export const slippage = () => (S.costs ? S.costs.slippage_unquoted : 0);

const r6 = v => Math.round(v * 1e6) / 1e6;      // as the server rounds them
/** Charges for one executed order of signed quantity q at price px. */
export function orderFee(dk, sym, c, q, px, spot, maker = false) {
  if (!costsOn(dk)) return 0;
  const n = Math.abs(q);
  if (dk === 'IN') {
    const r = S.costs.IN, premium = n * px;
    const exch = premium * r.exchange[sym === 'SENSEX' ? 'BSE' : 'NSE'];
    return r6((r.brokerage + exch + premium * r.sebi) * (1 + r.gst) + premium * (q > 0 ? r.stamp_buy : r.stt_sell));
  }
  const r = S.costs.GL;
  if (c === 'F') return r6(n * px * (maker ? r.perp_maker : r.perp_taker));
  const cap = px * r.option_cap;
  return r6(n * (spot ? Math.min(spot * (maker ? r.option_maker : r.option_taker), cap) : cap));
}
