"""What happens when an exchange is slow, silent or shut: pauses, estimates, and Delta India's own expiry time."""
import datetime as dt
import io
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

from tests.support import put, stored  # first: sets up the test database
from app import auth, bs, costs, db, expiry, gamma, market, net, portfolio, surface
from app.instruments import resolve
from app.net import CACHE
from app.providers import closes, crypto, nse, yahoo

DAY = dt.date(2030, 1, 4)
HEAD = "TradDt,TckrSymb,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,ClsPric,UndrlygPric,SttlmPric,TtlTradgVol\n"


def refused(code):
    e = RuntimeError(str(code))
    e.response = SimpleNamespace(status_code=code)
    return e


class Pauses(unittest.TestCase):
    def test_a_slow_moment_costs_seconds_and_an_outage_backs_off(self):
        b, pauses = net.Breaker("x", threshold=2, cooldown=60), []
        for _ in range(8):
            b.fail(TimeoutError())
            pauses.append(max(0, round(b.open_until - time.time())))
        self.assertEqual(pauses, [0, 5, 10, 20, 40, 60, 60, 60])
        b.ok()
        self.assertTrue(b.available())

    def test_a_refusal_is_respected_at_once(self):
        for code in (403, 429):
            b = net.Breaker("x", threshold=1, cooldown=60)
            b.fail(refused(code))
            self.assertGreater(b.open_until - time.time(), 55)

    def test_nse_asks_again_after_one_lost_request(self):
        good = mock.Mock(status_code=200, json=lambda: {"a": 1})
        with mock.patch.object(nse, "_turn", return_value={}), mock.patch.object(net, "get", side_effect=[nse.requests.Timeout(), good]) as g:
            self.assertEqual(nse._api("x", {}), {"a": 1})
        self.assertEqual(g.call_count, 2)
        self.assertEqual(nse._br.fails, 0)


class YahooTogether(unittest.TestCase):
    def setUp(self):
        for d in (yahoo._asked, yahoo._got):
            d.clear()

    def test_prices_share_a_request_and_missing_ones_are_asked_for_alone(self):
        ans = lambda *_a, **k: {t: {"fulldayPrice": 5.0, "timestamp": [100]} for t in k["params"]["symbols"].split(",") if t != "GONE"}
        with mock.patch.object(yahoo, "get_json", side_effect=ans) as g:
            yahoo._asked["B"] = time.time()
            self.assertEqual(yahoo._together("A"), {"price": 5.0, "time": 100_000})
            self.assertEqual(yahoo._together("B")["price"], 5.0)
            self.assertEqual(g.call_count, 1)
            self.assertIsNone(yahoo._together("GONE"))

    def test_an_unknown_ticker_does_not_pause_the_others(self):
        with mock.patch.object(yahoo, "get_json", return_value={"chart": {"result": None, "error": {"description": "No data"}}}):
            for _ in range(5):
                self.assertRaises(ValueError, yahoo._chart, "NOPE")
        self.assertTrue(yahoo._br.available())


class DailyFile(unittest.TestCase):
    TEXT = (HEAD + "2030-01-01,NIFTY,2030-01-04,2030-01-04,100.00,CE,3.5,101,3.4,10\n2030-01-01,NIFTY,2030-01-04,2030-01-04,100.00,PE,9,101,2.4,0\n"
            "2030-01-01,OTHER,2030-01-04,2030-01-04,100.00,CE,3.5,101,3.4,10\n2030-01-01,NIFTY,2030-01-29,,,,3,101,3,1\n2030-01-01,NIFTY,bad,bad,1,CE,x,101,nan,1\n")

    def test_close_if_it_traded_else_settlement_price(self):
        b = closes.parse(self.TEXT, {"NIFTY"})
        self.assertEqual(b, {"NIFTY": closes.Book(101.0, {DAY: {100.0: {"C": 3.5, "P": 2.4}}})})

    def test_zip_plain_missing_and_web_page(self):
        f = io.BytesIO()
        with zipfile.ZipFile(f, "w") as z:
            z.writestr("a.csv", self.TEXT)
        r = lambda status, body: SimpleNamespace(status_code=status, content=body, text=body.decode("latin-1"), raise_for_status=lambda: None)
        for status, body, want in ((200, f.getvalue(), self.TEXT), (200, self.TEXT.encode(), self.TEXT), (404, b"", None), (200, b"<html>", None)):
            with mock.patch.object(net, "get", return_value=r(status, body)):
                self.assertEqual(closes._download("NSE", DAY), want)


class Estimates(unittest.TestCase):
    """A chain made from earlier prices."""
    S, K = 1000.0, [940.0, 960.0, 980.0, 1000.0, 1020.0, 1040.0, 1060.0]

    def setUp(self):
        surface._done.clear()
        self.now = expiry.now_ms()
        self.day = max(expiry.prev_trading_day(dt.date.today() + dt.timedelta(days=9)), dt.date.today() + dt.timedelta(days=5))
        self.ts, self.code = expiry.nse_ts(self.day), self.day.isoformat()
        self.smile = {k: 0.20 + (1000 - k) / 2000 for k in self.K}
        T = bs.years_to(self.ts, self.now)
        self.px = {k: {s: bs.greeks(self.S, k, T, v, s, 0.065)["price"] for s in "CP"} for k, v in self.smile.items()}

    def test_volatility_is_recovered_and_gaps_are_filled(self):
        px = {**self.px, 990.0: {}}
        v = surface.vols(px, self.S, bs.years_to(self.ts, self.now), 0.065)
        for k, want in self.smile.items():
            self.assertAlmostEqual(v[k]["C" if k >= self.S else "P"]["iv"], want * 100, places=2)
        self.assertAlmostEqual(v[990.0]["C"]["iv"], 20.5, places=1)
        self.assertEqual(surface.vols({1000.0: {"C": 5}}, self.S, 0.01, 0), {})

    def test_an_old_trade_deep_in_the_money_is_not_believed(self):
        px = {**self.px, 940.0: {"C": 190.0, "P": self.px[940.0]["P"]}}
        v = surface.vols(px, self.S, bs.years_to(self.ts, self.now), 0.065)
        self.assertAlmostEqual(v[940.0]["C"]["iv"], 23.0, places=1)

    def test_the_curve_moves_with_the_price(self):
        v = surface.vols(self.px, self.S, bs.years_to(self.ts, self.now), 0.065)
        a = surface.Anchor(v, self.S, 0, "")
        self.assertIs(a.moved(self.S), v)
        self.assertAlmostEqual(a.moved(1020.0)[1020.0]["C"]["iv"], v[1000.0]["C"]["iv"], places=3)

    def chain(self, inst, book, spot=1000.0, **more):
        boom = mock.Mock(side_effect=RuntimeError("down"))
        with mock.patch.object(nse, "chain", boom), mock.patch.object(nse, "contract_info", boom), mock.patch.object(nse, "lot_sizes", return_value={}), \
             mock.patch.object(closes, "book", return_value=book), mock.patch.object(closes, "expiries", return_value=[self.day] if book else []), \
             mock.patch.object(market, "get_spot", return_value={"price": spot, "source": "t", "stale": False}), \
             mock.patch.object(market, "model_atm_vol", return_value=(0.6, "t")), mock.patch.object(market, "prev_close", return_value=None):
            return market.get_chain(resolve(inst), self.code, **more)

    def test_missing_live_chain_uses_real_closes_and_says_so(self):
        for inst in ("TCS", "SENSEX"):
            day = dt.datetime.now(expiry.IST).date()
            T = bs.years_to(self.ts, expiry.nse_ts(day))
            px = {k: {s: bs.greeks(self.S, k, T, v, s, 0.065)["price"] for s in "CP"} for k, v in self.smile.items()}
            c = self.chain(inst, (day, closes.Book(self.S, {self.day: px})), extra=[945.0])
            self.assertEqual((c["feed"], c["live"], c["venue"], c["expiry"]), ("model", False, None, self.code))
            self.assertEqual([r["k"] for r in c["rows"]], sorted([*self.K, 945.0]))
            for r in c["rows"]:
                for s in "CP":
                    self.assertEqual((r[s]["bid"], r[s]["ask"], r[s]["quoted"], set(r[s]["src"].values())), (None, None, False, {"model"}))
            atm = next(r for r in c["rows"] if r["k"] == 1000.0)
            self.assertAlmostEqual(atm["C"]["iv"], 20.0, delta=0.3)      # not the 60% of the guess
            self.assertTrue(any("estimated from" in n for n in c["notes"]))

    # ---- options that see the underlying elsewhere than the index
    def quoted(self, seen, wide=0.0):
        """A chain as NSE gives it: real prices, and volatilities it worked out from the index."""
        T, rows = bs.years_to(self.ts, self.now), {}
        for k in range(900, 1101, 20):
            for s in "CP":
                px = bs.greeks(seen, k, T, 0.20, s, 0.065)["price"]
                gap = px * (wide or 0.02)
                rows.setdefault(float(k), {})[s] = {"ltp": px, "bid": px - gap / 2, "ask": px + gap / 2, "oi": 10,
                                                    "iv": (bs.implied_vol(px, self.S, k, T, s, 0.065) or 0) * 100 or None, "delta": .9, "gamma": .9, "theta": .9, "vega": .9}
        return rows

    def test_call_and_put_of_a_strike_agree(self):
        T, rows = bs.years_to(self.ts, self.now), self.quoted(996.0)
        self.assertGreater(abs(rows[1000.0]["C"]["iv"] - rows[1000.0]["P"]["iv"]), 1.5)      # as NSE has it
        rows[1080.0]["C"] = {"oi": 3}
        out, seen = surface.solve(rows, self.S, T, 0.065)
        self.assertAlmostEqual(seen, 996.0, places=1)
        for k in (900.0, 1000.0, 1060.0):
            self.assertAlmostEqual(out[k]["C"]["iv"], 20.0, places=1)
            self.assertAlmostEqual(out[k]["P"]["iv"], 20.0, places=1)
        self.assertEqual((out[1000.0]["C"]["calc"], out[1000.0]["C"]["delta"], "calc" in out[1080.0]["C"], out[1080.0]["C"]["fill"]), (True, None, False, True))
        self.assertEqual(rows[1000.0]["C"]["delta"], .9)      # the chain that was handed in is left alone: the tape keeps it

    def test_prices_that_do_not_tell_are_not_compared(self):
        T = bs.years_to(self.ts, self.now)
        self.assertEqual(surface.solve(self.quoted(996.0, wide=0.6), self.S, T, 0.065)[1], self.S)      # quoted too loosely
        last = {k: {s: {"ltp": q["ltp"]} for s, q in row.items()} for k, row in self.quoted(996.0).items()}
        self.assertAlmostEqual(surface.solve(last, self.S, T, 0.065)[1], 996.0, places=1)              # a source without bid and ask
        few = {1000.0: {"C": {"ltp": 5, "iv": 9.0}, "P": {}}}
        self.assertEqual(surface.solve(few, self.S, T, 0.065), (few, None))

    def test_the_live_chain_of_nse_goes_by_its_prices(self):
        rows, kept = self.quoted(985.0), []
        answer = {"spot": self.S, "rows": rows, "as_of": self.now, "fetched": self.now, "stale": False}
        surface._solved.clear()
        with mock.patch.object(nse, "chain", return_value=answer), mock.patch.object(nse, "contract_info", return_value={"expiries": [self.day]}), \
             mock.patch.object(nse, "lot_sizes", return_value={}), mock.patch.object(closes, "lot", return_value=None), mock.patch.object(market, "prev_close", return_value=None), \
             mock.patch.object(market.brokers, "enabled", return_value=[]), mock.patch.object(market.tape, "offer", lambda *a: kept.append(a[4])):
            c = market.get_chain(resolve("NIFTY"), self.code)
            skew = gamma.exposure(resolve("NIFTY"), self.code)["skew"]
        by = {r["k"]: r for r in c["rows"]}
        for r in c["rows"]:
            for s in "CP":
                self.assertAlmostEqual(r[s]["iv"], 20.0, delta=.3)
                # every real quote counts, also those deep in the money that are worth less than the index says
                self.assertEqual(r[s]["src"]["mark"], "mid", (r["k"], s))
                self.assertEqual(r[s]["src"]["iv"], "price" if abs(r["k"] / 985 - 1) < .04 else r[s]["src"]["iv"])      # further out some are worth less than a tick
        self.assertLess(by[900.0]["C"]["mark"], 0.97 * 100)
        self.assertAlmostEqual(by[1000.0]["C"]["delta"] - by[1000.0]["P"]["delta"], 1.0, places=2)
        self.assertAlmostEqual(c["seen"], 985.0, delta=.1)
        self.assertAlmostEqual(skew["gap"], 0, delta=.2)      # one volatility for all: no skew
        self.assertIn("each option's price", c["methods"]["iv"])
        self.assertIs(kept[0], rows)

    def test_an_old_price_is_still_not_believed(self):
        rows = self.quoted(self.S)
        rows[900.0]["C"] = {"ltp": 60.0}                       # traded when the index stood lower
        exps = expiry.build_expiries([self.day], "IN")
        out, seen = surface.solve(rows, self.S, bs.years_to(self.ts, self.now), 0.065)
        body = market._assemble(resolve("NIFTY"), self.S, exps, exps[0], out, None, 20, 20, fwd=seen)
        q = next(r for r in body["rows"] if r["k"] == 900.0)["C"]
        self.assertEqual((q["src"]["mark"], q["mark"] > 100), ("model", True))

    def test_the_gap_to_the_index_lasts_for_its_day(self):
        T, px = bs.years_to(self.ts, self.now), {k: {s: q["ltp"] for s, q in row.items()} for k, row in self.quoted(996.0).items()}
        for t, want in ((self.now, 0.996), (self.now - 86_400_000, 1.0)):
            surface._done.clear()
            with mock.patch.object(surface, "_candidates", return_value=[(t, "x", self.S, px)]):
                self.assertAlmostEqual(surface.anchor(resolve("TCS"), self.code, self.ts, 0.065).premium, want, places=3)
        with mock.patch.object(surface, "_candidates", return_value=[(self.now, "x", self.S, px)]):
            surface._done.clear()
            c = self.chain("TCS", None)
        q = next(r for r in c["rows"] if r["k"] == 1000.0)["C"]
        self.assertAlmostEqual(q["mark"], px[1000.0]["C"], delta=.06)      # same moment, same index: the last real price

    def test_a_guess_is_called_one(self):
        self.assertIn("can be far off", " ".join(self.chain("TCS", None)["notes"]))


def delta(fetched=None, day=None):
    day = day or dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=3)
    q = lambda: {"mark": 20.0, "bid": 19.0, "ask": 21.0, "iv": 50.0, "delta": .5, "gamma": .001, "theta": -1.0, "vega": 1.0, "oi": 3.0}
    return {"chains": {day: {float(k): {"C": q(), "P": q()} for k in range(900, 1101, 50)}}, "underlying": 1000.0, "fetched": fetched or expiry.now_ms(), "stale": False}


class DeltaIndia(unittest.TestCase):
    def setUp(self):
        CACHE._slots.pop(("delta_opt", "BTC"), None)
        self.data = delta()
        self.day = next(iter(self.data["chains"]))
        self.code = self.day.isoformat() + "T12"
        p = [mock.patch.object(market, "perp_info", return_value=None), mock.patch.object(market, "prev_close", return_value=None),
             mock.patch.object(market, "get_spot", return_value={"price": 1000.0, "source": "t", "stale": False})]
        for x in p:
            x.start(); self.addCleanup(x.stop)

    def test_closes_at_1730_ist(self):
        self.assertEqual(expiry.code_to_ts("2026-12-25T12", "GL"), int(dt.datetime(2026, 12, 25, 17, 30, tzinfo=expiry.IST).timestamp() * 1000))
        self.assertEqual(expiry.code_to_ts("2026-12-25", "GL"), expiry.global_ts(dt.date(2026, 12, 25)))      # held from before: unchanged
        for bad, desk in (("2026-12-25T12", "IN"), ("2026-12-25T11", "GL"), ("2026-W01-1T12", "GL"), ("2026-13-25T12", "GL")):
            self.assertIsNone(expiry.code_to_ts(bad, desk), bad)
        self.assertFalse(costs._is_daily("2026-12-25T12"))
        self.assertTrue(costs._is_daily("2026-12-26T12"))

    def test_chain_comes_from_delta(self):
        with mock.patch.object(crypto, "delta_options", return_value=self.data):
            c = market.get_chain(resolve("BTC"))
            g = gamma.exposure(resolve("BTC"), self.code)
        self.assertEqual((c["venue"], c["feed"], c["expiry"], c["expiries"][0]["tz"]), ("Delta India", "live", self.code, "12:00 UTC"))
        self.assertEqual(next(r for r in c["rows"] if r["k"] == 1000)["C"]["src"], {"mark": "exchange", "iv": "exchange", "greeks": "exchange"})
        self.assertEqual(g["venue"], "Delta India")

    def test_contracts_held_from_bybit_keep_their_venue_and_time(self):
        with mock.patch.object(crypto, "delta_options", return_value=self.data), mock.patch.object(crypto, "bybit_options", return_value=self.data):
            c = market.get_chain(resolve("BTC"), self.day.isoformat())
        self.assertEqual((c["venue"], c["expiry"], c["expiry_ts"]), ("Bybit", self.day.isoformat(), expiry.global_ts(self.day)))
        self.assertEqual([e["code"] for e in c["expiries"]], [self.code])

    def test_delta_away(self):
        down = mock.Mock(side_effect=RuntimeError("down"))
        with mock.patch.object(crypto, "delta_options", down), mock.patch.object(crypto, "bybit_options", return_value=self.data):
            self.assertEqual(market.get_chain(resolve("BTC"))["venue"], "Bybit")
            c = market.get_chain(resolve("BTC"), self.code)
        self.assertEqual((c["feed"], c["expiry"], c["venue"]), ("model", self.code, None))
        self.assertEqual(c["atm_iv"], 50.0)
        with mock.patch.object(crypto, "delta_options", down), mock.patch.object(crypto, "bybit_options", down), \
             mock.patch.object(crypto, "deribit_options", down), mock.patch.object(market, "model_atm_vol", return_value=(0.5, "t")):
            self.assertEqual(market.get_chain(resolve("BTC"), self.code)["feed"], "model")

    def test_answer_is_read(self):
        t = {"symbol": "C-BTC-53000-251226", "mark_price": "29.03", "close": 24.2, "spot_price": "49760.2", "oi": "347.8", "volume": 936.5, "ltp_change_24h": "61.3",
             "quotes": {"best_bid": "25.1", "best_ask": "33.7", "mark_iv": "0.779"}, "greeks": {"delta": "0.04", "gamma": "0.00005", "theta": "-99.9", "vega": "1.98"}}
        with mock.patch.object(crypto, "get_json", return_value={"result": [t, {"symbol": "MV-BTC-1-2"}, {**t, "symbol": "C-ETH-1-251226"}]}):
            d = crypto.delta_options("BTC", 0.01)
        q = d["chains"][dt.date(2026, 12, 25)][53000.0]["C"]
        self.assertEqual((q["bid"], q["ask"], q["mark"], round(q["iv"], 1), q["oi"], d["underlying"]), (25.1, 33.7, 29.03, 77.9, 347.8, 49760.2))

    def test_settles_on_deltas_index_at_its_own_time(self):
        day = dt.date.today() - dt.timedelta(days=3)
        uid = auth.create_guest()["id"]
        base = {"u": "BTC", "K": 100, "c": "C", "q": 1, "e": 5, "t": 1}
        put(uid, "GL", pos=[{**base, "id": 1, "exp": day.isoformat() + "T12"}, {**base, "id": 2, "exp": day.isoformat()}])
        with db.tx() as c:
            c.execute("DELETE FROM settlement_prices")
        with mock.patch.object(crypto, "delta_index_at", return_value=130.0) as d, mock.patch.object(crypto, "index_price_at", return_value=120.0) as b:
            portfolio.load(uid, "GL")
        j = {x["id"]: x["settleSpot"] for x in stored(uid, "GL")["journal"]}
        self.assertEqual(j, {1: 130.0, 2: 120.0})
        d.assert_called_once_with("BTC", expiry.code_to_ts(day.isoformat() + "T12", "GL"))
        b.assert_called_once()


if __name__ == "__main__":
    unittest.main()
