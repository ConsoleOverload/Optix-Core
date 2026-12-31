"""Offline tests (no network): pricing, expiry calendars, settlement and data fallbacks.
Run:  py -m unittest discover -s tests -v
"""
import datetime as dt
import unittest
from unittest import mock

from tests.support import stored  # first: sets up the test database

from app import bs, db, expiry, market, portfolio  # noqa: E402
from app.instruments import BY_SYM, NIFTY50, resolve  # noqa: E402


class BlackScholes(unittest.TestCase):
    def test_put_call_parity(self):
        S, K, T, v, r = 100.0, 105.0, 0.25, 0.3, 0.05
        c = bs.greeks(S, K, T, v, "C", r)["price"]
        p = bs.greeks(S, K, T, v, "P", r)["price"]
        self.assertAlmostEqual(c - p, S - K * 2.718281828 ** (-r * T), places=4)

    def test_greek_signs(self):
        g = bs.greeks(100, 100, 0.1, 0.2, "C")
        self.assertTrue(0.45 < g["delta"] < 0.6 and g["gamma"] > 0 and g["theta"] < 0 and g["vega"] > 0)
        self.assertTrue(-0.55 < bs.greeks(100, 100, 0.1, 0.2, "P")["delta"] < -0.4)

    def test_implied_vol_roundtrip(self):
        px = bs.greeks(25000, 25500, 20 / 365, 0.14, "C", 0.065)["price"]
        self.assertAlmostEqual(bs.implied_vol(px, 25000, 25500, 20 / 365, "C", 0.065), 0.14, places=4)

    def test_nice_step(self):
        self.assertEqual(bs.nice_step(1240), 10)
        self.assertEqual(bs.nice_step(3000), 25)


class Calendars(unittest.TestCase):
    def test_nse_cutoff_is_1530_ist(self):
        ts = expiry.nse_ts(dt.date(2026, 12, 22))
        self.assertEqual(dt.datetime.fromtimestamp(ts / 1000, expiry.UTC).strftime("%H:%M"), "10:00")

    def test_global_cutoff_is_0800_utc(self):
        ts = expiry.global_ts(dt.date(2026, 12, 18))
        self.assertEqual(dt.datetime.fromtimestamp(ts / 1000, expiry.UTC).strftime("%H:%M"), "08:00")

    def test_nifty_weekly_tuesday_and_holiday_shift(self):
        dates = expiry.calendar_dates("nse_nifty", dt.date(2026, 12, 16))
        self.assertIn(dt.date(2026, 12, 22), dates)              # Tuesday weekly
        self.assertIn(dt.date(2026, 12, 29), dates)              # last Tuesday = monthly
        self.assertIn(dt.date(2027, 1, 25), dates)               # 26 Jan holiday -> Monday
        self.assertNotIn(dt.date(2027, 1, 26), dates)

    def test_monthly_only_for_banknifty(self):
        dates = expiry.calendar_dates("nse_monthly", dt.date(2026, 12, 16))
        self.assertEqual(dates[0], dt.date(2026, 12, 29))
        self.assertTrue(all(d.weekday() in (0, 1) for d in dates))

    def test_expired_dates_are_dropped(self):
        now = expiry.nse_ts(dt.date(2026, 12, 22)) + 1          # one ms after 15:30 IST
        exps = expiry.build_expiries([dt.date(2026, 12, 22), dt.date(2026, 12, 29)], "IN", now=now)
        self.assertEqual([e["code"] for e in exps], ["2026-12-29"])
        self.assertEqual(exps[0]["kind"], "monthly")

    def test_holiday_shift_is_flagged(self):
        exps = expiry.build_expiries([dt.date(2027, 1, 25), dt.date(2027, 2, 23)], "IN",
                                     now=expiry.nse_ts(dt.date(2027, 1, 1)), std_weekday=1)
        self.assertEqual(exps[0]["shifted_from"], "2027-01-26")   # Monday, moved from Tue 26 Jan
        self.assertIsNone(exps[1]["shifted_from"])

    def test_nse_session_by_schedule(self):
        at = lambda d, h, m: int(dt.datetime(d.year, d.month, d.day, h, m, tzinfo=expiry.IST).timestamp() * 1000)
        tue = dt.date(2026, 12, 22)
        self.assertEqual(expiry.session("IN", "index", at(tue, 9, 5))["state"], "pre_open")
        self.assertEqual(expiry.session("IN", "index", at(tue, 10, 0))["state"], "open")
        closed = expiry.session("IN", "index", at(tue, 16, 0))
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["next_ts"], at(dt.date(2026, 12, 23), 9, 15))
        friday_eve = expiry.session("IN", "stock", at(dt.date(2026, 12, 24), 18, 0))
        self.assertEqual(friday_eve["next_ts"], at(dt.date(2026, 12, 28), 9, 15))  # skips 25 Dec + weekend
        self.assertEqual(expiry.session("GL", "crypto")["state"], "24x7")

    def test_legacy_code(self):
        self.assertEqual(expiry.code_to_ts("061126", "GL"),
                         int(dt.datetime(2026, 11, 6, 12, tzinfo=expiry.UTC).timestamp() * 1000))


class Instruments(unittest.TestCase):
    def test_nifty50_complete_and_resolvable(self):
        self.assertEqual(len(NIFTY50), 50)
        self.assertEqual(resolve("RELIANCE.NS").sym, "RELIANCE")
        self.assertEqual(resolve("gold").sym, "XAUUSD")
        self.assertEqual(resolve("solusd").sym, "SOL")
        for s in ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "SOL", "XAUUSD"):
            self.assertIn(s, BY_SYM)


class Settlement(unittest.TestCase):
    def setUp(self):
        db.init()
        self.ts = expiry.nse_ts(dt.date(2026, 12, 15))
        db.put_settlement("NIFTY", self.ts, 25939.25, "test")

    def _state(self, pos, orders=()):
        st = portfolio.fresh_state("IN")
        st["pos"], st["pendingOrders"], st["costs"] = pos, list(orders), False   # charges: test_engine.py
        return st

    def test_itm_long_otm_short_and_order_cancel(self):
        pos = [
            {"id": 1, "u": "NIFTY", "K": 25000, "c": "C", "q": 130, "e": 500, "exp": "2026-12-15", "expTs": self.ts},
            {"id": 2, "u": "NIFTY", "K": 25000, "c": "P", "q": -65, "e": 40, "exp": "2026-12-15", "expTs": self.ts},
            {"id": 3, "u": "NIFTY", "K": 26000, "c": "C", "q": 65, "e": 10, "expTs": self.ts + 7 * 86400_000},
        ]
        orders = [{"id": 4, "u": "NIFTY", "K": 25500, "c": "P", "q": 65, "targetPx": 5, "expTs": self.ts}]
        st, events = portfolio.settle("IN", self._state(pos, orders), now=self.ts + 1)
        self.assertEqual([p["id"] for p in st["pos"]], [3])          # unexpired stays open
        self.assertEqual(st["pendingOrders"], [])
        self.assertAlmostEqual(st["cash"], 1_000_000 + 130 * 939.25)  # long ITM receives intrinsic
        self.assertAlmostEqual(st["real"], (939.25 - 500) * 130 + (0 - 40) * -65)
        self.assertEqual(len(events), 3)
        self.assertTrue(all(j["settled"] for j in st["journal"]))

    def test_not_settled_before_expiry(self):
        pos = [{"id": 1, "u": "NIFTY", "K": 25000, "c": "C", "q": 65, "e": 1, "expTs": self.ts}]
        st, events = portfolio.settle("IN", self._state(pos), now=self.ts - 1)
        self.assertEqual(len(st["pos"]), 1)
        self.assertEqual(events, [])

    def test_settlement_is_idempotent(self):
        pos = [{"id": 1, "u": "NIFTY", "K": 25000, "c": "C", "q": 65, "e": 1, "expTs": self.ts}]
        st, _ = portfolio.settle("IN", self._state(pos), now=self.ts + 1)
        cash = st["cash"]
        st, events = portfolio.settle("IN", st, now=self.ts + 2)
        self.assertEqual((st["cash"], events), (cash, []))

    def test_server_owns_expiry_timestamp(self):
        """A browser-supplied expTs cannot move a contract's expiry (or force settlement)."""
        tampered = {"u": "NIFTY", "K": 25000, "c": "C", "q": 65, "e": 1, "exp": "2030-01-01", "expTs": 1}
        st = portfolio.validate("IN", self._state([tampered]))
        self.assertEqual(st["pos"][0]["expTs"], expiry.nse_ts(dt.date(2030, 1, 1)))
        st, events = portfolio.settle("IN", st, now=expiry.now_ms())
        self.assertEqual(events, [])
        self.assertEqual(len(st["pos"]), 1)

    def test_equity_snapshots_are_sanitised(self):
        raw = [{"t": 3, "eq": 10.0}, {"t": "x", "eq": 1}, "junk", {"t": 1, "eq": 9.0, "real": 1, "upl": -1}]
        st = portfolio.validate("IN", dict(self._state([]), equity=raw))
        self.assertEqual([p["t"] for p in st["equity"]], [1, 3])
        many = [{"t": i + 1, "eq": 1.0} for i in range(portfolio.MAX_EQUITY + 10)]
        self.assertEqual(len(portfolio.validate("IN", dict(self._state([]), equity=many))["equity"]),
                         portfolio.MAX_EQUITY)

    def test_no_update_is_lost(self):
        """Another process storing the desk between our read and our write: both changes survive."""
        from app import auth
        uid = auth.create_guest()["id"]
        first = portfolio.current(uid, "IN")
        ran = []

        def change(st):
            if not ran:      # the other process gets in first
                other = portfolio._open(uid, "IN")
                was, other["rev"], other["start"] = other["rev"], other["rev"] + 1, 5.0
                self.assertTrue(portfolio._store(uid, "IN", other, was))
            ran.append(1)
            st["cash"] -= 100
            return [{"kind": "test"}]
        st, events = portfolio.update(uid, "IN", change)
        self.assertEqual((len(ran), len(events), st["cash"], st["start"], st["rev"]), (2, 1, first["cash"] - 100, 5.0, first["rev"] + 2))
        self.assertFalse(portfolio._store(uid, "IN", {**first, "cash": 1.0}, first["rev"]))      # based on an old revision
        self.assertEqual(stored(uid, "IN")["cash"], first["cash"] - 100)

    def test_validate_rejects_wrong_desk(self):
        with self.assertRaises(portfolio.StateError):
            portfolio.validate("IN", self._state([{"u": "SOL", "K": 50, "c": "C", "q": 1, "e": 1}]))


class Fallbacks(unittest.TestCase):
    """When every live option source fails, chains still render from the model."""

    def test_nse_down_uses_model_with_calendar(self):
        inst = resolve("NIFTY")
        boom = mock.Mock(side_effect=RuntimeError("blocked"))
        with mock.patch.object(market.nse, "contract_info", boom), mock.patch.object(market.nse, "chain", boom), \
                mock.patch.object(market.nse, "lot_sizes", return_value={}), \
                mock.patch.object(market, "get_spot", return_value={"price": 25600.0, "source": "t", "stale": False}), \
                mock.patch.object(market, "model_atm_vol", return_value=(0.13, "t")), \
                mock.patch.object(market, "prev_close", return_value=None):
            c = market.get_chain(inst)
        self.assertFalse(c["live"])
        self.assertEqual(len(c["rows"]), 41)
        self.assertEqual(c["atm_strike"], 25600)
        self.assertTrue(all(r["C"]["mark"] > 0 and r["P"]["mark"] > 0 for r in c["rows"]))
        self.assertTrue(c["expiries"] and all(e["ts"] > expiry.now_ms() for e in c["expiries"]))

    def test_crypto_venues_down_uses_model(self):
        inst = resolve("SOL")
        boom = mock.Mock(side_effect=RuntimeError("down"))
        with mock.patch.object(market.crypto, "bybit_options", boom), \
                mock.patch.object(market.crypto, "deribit_options", boom), \
                mock.patch.object(market, "get_spot", return_value={"price": 54.0, "source": "t", "stale": False}), \
                mock.patch.object(market, "model_atm_vol", return_value=(0.8, "t")), \
                mock.patch.object(market, "prev_close", return_value=None), \
                mock.patch.object(market, "perp_info", return_value=None):
            c = market.get_chain(inst)
        self.assertIn("Black-Scholes", c["source"])
        self.assertTrue(len(c["rows"]) > 10)
        self.assertEqual(c["feed"], "model")

    def test_model_cells_have_no_invented_quotes(self):
        """Without an exchange quote, bid/ask/last stay empty and every value is marked as model."""
        inst = resolve("XAUUSD")
        exps = expiry.build_expiries([dt.date(2030, 1, 4)], "GL")
        body = market._assemble(inst, 3600.0, exps, exps[0], {}, 0.16, 25, 5)
        for row in body["rows"]:
            for cp in ("C", "P"):
                cell = row[cp]
                self.assertIsNone(cell["bid"]); self.assertIsNone(cell["ask"]); self.assertIsNone(cell["ltp"])
                self.assertEqual(cell["src"], {"mark": "model", "iv": "model", "greeks": "model"})
                self.assertFalse(cell["quoted"])

    def test_exchange_cells_keep_their_provenance(self):
        inst = resolve("SOL")
        exps = expiry.build_expiries([dt.date(2030, 1, 4)], "GL")
        q = {54.0: {"C": {"mark": 1.2, "bid": 1.1, "ask": 1.3, "iv": 80.0, "delta": 0.5, "gamma": 0.1,
                          "theta": -0.05, "vega": 0.07},
                    "P": {"bid": 1.0, "ask": 1.2, "iv": 82.0}}}
        body = market._assemble(inst, 54.0, exps, exps[0], q, None, 0, 1)
        row = body["rows"][0]
        self.assertEqual(row["C"]["src"], {"mark": "exchange", "iv": "exchange", "greeks": "exchange"})
        self.assertEqual(row["P"]["src"], {"mark": "mid", "iv": "exchange", "greeks": "model"})
        self.assertAlmostEqual(row["P"]["mark"], 1.1)

    def test_fresh_spot_source_beats_stale_cache(self):
        inst = resolve("SOL")
        stale = {"price": 50.0, "fetched": 1, "stale": True}
        fresh = {"price": 54.0, "fetched": 2, "stale": False}
        with mock.patch.object(market, "_spot_sources",
                               return_value=iter([("A", lambda: stale), ("B", lambda: fresh)])), \
                mock.patch.object(market, "_remember"):
            s = market.get_spot(inst)
        self.assertEqual((s["price"], s["source"], s["stale"]), (54.0, "B", False))

    def test_only_stale_sources_report_stale(self):
        inst = resolve("SOL")
        stale = {"price": 50.0, "fetched": 1, "stale": True}
        with mock.patch.object(market, "_spot_sources", return_value=iter([("A", lambda: stale)])):
            s = market.get_spot(inst)
        self.assertTrue(s["stale"])
        self.assertIn("cached", s["source"])

    def test_expired_request_rolls_forward(self):
        exps = expiry.build_expiries([dt.date(2030, 1, 1), dt.date(2030, 1, 8)], "IN")
        chosen, rolled, note = market._pick_expiry(exps, "2020-01-07", BY_SYM["NIFTY"])
        self.assertEqual((chosen["code"], rolled), ("2030-01-01", "2020-01-07"))


if __name__ == "__main__":
    unittest.main()
