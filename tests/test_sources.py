"""Where Indian prices come from: brokers, request budgets, the exchanges' daily files, trading hours, settlement and the
Time Machine's real history. Nothing here reaches the network."""
import datetime as dt
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import put  # first: sets up the test database
from tests.test_hardening import call
from app import auth, brokers, bs, config, db, desk, engine, expiry, gamma, history, market, net, portfolio, replay, surface, tape
from app.instruments import BY_SYM
from app.net import CACHE
from app.providers import Bar, closes, groww, nse, upstox, yahoo, zerodha

NIFTY, SENSEX, TCS = BY_SYM["NIFTY"], BY_SYM["SENSEX"], BY_SYM["TCS"]
D = dt.date(2026, 12, 22)                       # a Tuesday on which NIFTY options expire
FAR = dt.date(2026, 12, 29)
at = lambda h, m, d=D: expiry.ts_ms(d, dt.time(h, m), expiry.IST)
MIN = 60_000


def answer(status=200, body=None, text=""):
    def fail():
        if status >= 400:
            e = net.requests.HTTPError(f"{status} for url: https://x/y?secret=1")
            e.response = SimpleNamespace(status_code=status)
            raise e
    return SimpleNamespace(status_code=status, json=lambda: body, text=text, content=text.encode(), raise_for_status=fail)


class Isolated(unittest.TestCase):
    """Own recording file, empty caches, healthy providers."""

    def setUp(self):
        db.init()
        CACHE._slots.clear()
        for d in (brokers._changed, surface._solved, brokers._watched, brokers._asked, brokers._got, surface._done, closes._missing, expiry._published):
            d.clear()
        for b in net.BREAKERS.values():
            b.ok()
        for p in (upstox._live_pace, upstox._past_pace, groww._pace, zerodha._pace):
            p._at.clear()
        upstox._no_plus_until = 0.0
        self.addCleanup(CACHE._slots.clear)
        self.addCleanup(tape._pool.close)
        self.patch(config, "TAPE_DB", Path(tempfile.mkdtemp()) / "tape.db")

    def patch(self, *a, **k):
        p = mock.patch.object(*a, **k)
        m = p.start()
        self.addCleanup(p.stop)
        return m

    def clock(self, ms):
        self.patch(expiry, "now_ms", lambda: ms)


# ------------------------------------------------------------------ hours and expiry
class Hours(Isolated):
    def test_the_rules_of_each_period(self):
        rows = [("2026-07-28", "15:30", "15:30", "15:30"), ("2026-10-27", "15:40", "15:40", "15:40"), ("2026-12-04", "15:40", "15:40", "15:40"),
                ("2026-12-07", "15:45", "15:30", "15:45"), ("2027-01-25", "15:45", "15:30", "15:45")]
        for day, close, index, stock in rows:
            d = dt.date.fromisoformat(day)
            self.assertEqual([f"{x:%H:%M}" for x in (expiry.close_time(d), expiry.last_trade(d), expiry.last_trade(d, True))], [close, index, stock], day)

    def test_an_expiry_is_a_quarter_of_an_hour_later_for_shares(self):
        self.assertEqual(expiry.code_to_ts("2026-12-29", "IN"), at(15, 30, FAR))
        self.assertEqual(expiry.code_to_ts("2026-12-29", "IN", stock=True), at(15, 45, FAR))
        self.assertEqual((market.expiry_ts(NIFTY, "2026-12-29"), market.expiry_ts(TCS, "2026-12-29")), (at(15, 30, FAR), at(15, 45, FAR)))
        self.assertEqual([e["tz"] for e in expiry.build_expiries([FAR], "IN", now=at(9, 0), stock=True)], ["15:45 IST"])
        for sym, want in (("NIFTY", at(15, 30, FAR)), ("TCS", at(15, 45, FAR))):
            uid = auth.create_guest()["id"]
            self.clock(at(10, 0))
            st = put(uid, "IN", pos=[{"id": 1, "u": sym, "K": 100, "c": "C", "q": 1, "e": 5, "t": 1, "exp": "2026-12-29", "expTs": 5}])
            self.assertEqual(st["pos"][0]["expTs"], want)

    def test_the_market_is_open_until_1545(self):
        state = lambda t: expiry.session("IN", "index", t)["state"]
        self.assertEqual([state(at(h, m)) for h, m in ((9, 5), (9, 15), (15, 44), (15, 45))], ["pre_open", "open", "open", "closed"])
        self.assertEqual(expiry.session("IN", "index", at(12, 0))["next_ts"], at(15, 45))
        # the index options of the day are gone at 15:30, while next week's can be traded
        self.clock(at(15, 35))
        with self.assertRaisesRegex(portfolio.StateError, "has closed"):
            desk._leg({"u": "NIFTY", "c": "C", "s": 1, "lots": 1, "K": 25000, "exp": "2026-12-22"}, "IN", at(15, 35))
        self.assertEqual(desk._leg({"u": "TCS", "c": "C", "s": 1, "lots": 1, "K": 3000, "exp": "2026-12-22"}, "IN", at(15, 35))["expTs"], at(15, 45))

    def test_announced_holidays_close_the_market(self):
        self.assertEqual(expiry.session("IN", "index", at(12, 0))["state"], "open")
        with mock.patch.object(nse, "holidays", side_effect=net.UpstreamError("down")), mock.patch.object(upstox, "holidays", return_value=[D]):
            market.learn_holidays()
        s = expiry.session("IN", "index", at(12, 0))
        self.assertEqual((s["state"], s["next_ts"]), ("closed", at(9, 15, dt.date(2026, 12, 23))))
        self.assertEqual(expiry.last_close(at(12, 0)), at(15, 45, dt.date(2026, 12, 21)))


# ------------------------------------------------------------------ the exchanges' files
HEAD = "TradDt,Src,FinInstrmId,TckrSymb,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,OpnPric,HghPric,LwPric,ClsPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,NewBrdLotQty\n"


def file(rows):
    return HEAD + "".join(",".join(map(str, r)) + "\n" for r in rows)


class Files(Isolated):
    NSE = file([(D, "NSE", 7, "NIFTY", D, D, 25400, "CE", 10, 60, 1, 27, 90, 25465.2, 25426.75, 650, -65, 5000, 65), (D, "NSE", 8, "NIFTY", FAR, FAR, 25400, "PE", 100, 160, 80, 120, 90, 25465.2, 120, 1300, 130, 0, 65),
                (D, "NSE", 9, "OTHER", D, D, 1, "CE", 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1)])
    BSE = file([(D, "BSE", 1, "SENSEX", D, D, 82000, "CE", 5, 6, 4, 5, 7, 82179.2, 82141.19, 400, 200, 2000, 20), (D, "BSE", 2, "SENSEX", FAR, FAR, 82000, "CE", 5, 6, 4, 5, 7, 82179.2, 5, 250, 0, 2500, 25)])

    def test_what_a_file_says(self):
        n, b = closes.details(self.NSE, {"NIFTY"})["NIFTY"], closes.details(self.BSE, {"SENSEX"})["SENSEX"]
        o = n.exps[D][25400.0]["C"]
        self.assertEqual((o.id, o.open, o.high, o.low, o.close, o.prev, o.settle, o.oi, o.oi_chg, o.volume), (7, 10, 60, 1, 27, 90, 25426.75, 10, -1, 5000))
        self.assertEqual((n.exps[FAR][25400.0]["P"].open, n.exps[FAR][25400.0]["P"].close), (0, 0))      # did not trade: no prices
        self.assertEqual((b.lots, b.exps[D][82000.0]["C"].volume, b.exps[FAR][82000.0]["C"].volume), ({D: 20, FAR: 25}, 100, 100))      # BSE counts shares
        self.assertEqual(closes._unpack(closes._pack(b)), b)

    def test_a_file_is_fetched_once_for_all_its_instruments(self):
        self.patch(config, "DAILY_CLOSES", True)
        self.clock(at(20, 0))
        get = self.patch(closes, "_download", return_value=self.NSE)
        self.assertEqual(closes.listing(NIFTY, D).spot, 25465.2)
        CACHE._slots.clear()
        self.assertEqual(closes.listing(NIFTY, D).spot, 25465.2)
        self.assertEqual(get.call_count, 1)
        get.return_value = None                                            # a holiday: asked for, then left alone for a while
        self.assertIsNone(closes.listing(NIFTY, dt.date(2026, 12, 25)))
        self.assertIsNone(closes.listing(NIFTY, dt.date(2026, 12, 25)))
        self.assertEqual(get.call_count, 2)

    def test_lots_follow_the_expiry(self):
        self.assertIsNone(closes.lot(SENSEX, D))                           # nothing at hand: not fetched for this
        slot = CACHE._slot(("closes", "BSE"))
        slot.hit = (time.time(), closes.Day(D, {}, {"SENSEX": {D: 20.0, FAR: 25.0}}))
        self.assertEqual([market._lot(SENSEX, c) for c in ("2026-12-22", "2026-12-29", "2027-03-25", None)], [20.0, 25.0, 25.0, SENSEX.lot])


class Settlement(Isolated):
    def setUp(self):
        super().setUp()
        self.patch(config, "DAILY_CLOSES", True)
        with db.tx() as c:
            c.execute("DELETE FROM settlement_prices")
        market._retry.clear()
        self.ts = at(15, 30)
        self.get = self.patch(closes, "_download", return_value=None)
        self.patch(closes.dt, "datetime", closes.dt.datetime)
        self.bars = [Bar(at(15, 0) + i * MIN, 100 + i, 102 + i, 99 + i, 101 + i, 10.0 * (i + 1)) for i in range(30)]
        self.patch(upstox, "minutes", lambda *_a: self.bars)
        self.yahoo = self.patch(yahoo, "price_at", return_value=25446.3)

    def price(self, now, inst=NIFTY, ts=None):
        market._retry.clear()
        closes._missing.clear()
        with mock.patch.object(expiry, "now_ms", lambda: now):
            return market.settlement_price(inst, ts or self.ts)

    def test_the_official_value_is_waited_for_and_used(self):
        self.assertIsNone(self.price(at(15, 31)))                          # not settled at a price that is merely near
        self.assertIsNone(self.price(at(18, 0)))
        self.yahoo.assert_not_called()
        self.get.return_value = Files.NSE
        self.assertEqual(self.price(at(18, 10)), (25426.75, "NSE official settlement value"))
        self.get.return_value = None
        self.assertEqual(self.price(at(23, 0))[0], 25426.75)               # settled once, for good

    def test_the_average_of_the_last_half_hour_stands_in_late_in_the_evening(self):
        price, how = self.price(at(20, 45))
        self.assertEqual((price, how), (round(sum((102 + 99 + 101) / 3 + i for i in range(30)) / 30, 2), "average of the underlying from 15:00 to 15:30 IST"))

    def test_shares_are_weighted_by_volume(self):
        plain, heavy = history.average(NIFTY, D), history.average(TCS, D)
        self.assertGreater(heavy, plain)                                   # most was traded at the end, at higher prices
        self.bars = self.bars[:20]
        self.assertIsNone(history.average(NIFTY, D))                       # part of the half hour is missing

    def test_before_the_rule_the_close_counts(self):
        day = dt.date(2026, 11, 3)
        self.assertEqual(self.price(at(23, 0, day), ts=expiry.nse_ts(day)), (25446.3, "Yahoo close at 15:30 IST"))

    def test_without_the_files_it_does_not_wait(self):
        self.patch(config, "DAILY_CLOSES", False)
        self.assertIn("average", self.price(at(15, 36))[1])


# ------------------------------------------------------------------ budgets, secrets, arithmetic
class Budget(unittest.TestCase):
    def test_every_window_holds(self):
        p, clock = net.Pace((3, 1.0), (5, 10.0)), [100.0]
        with mock.patch.object(net.time, "monotonic", lambda: clock[0]), mock.patch.object(net.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            for _ in range(3):
                p.take()
            self.assertRaises(net.UpstreamError, p.take)
            p.take(2)
            self.assertGreaterEqual(clock[0], 101.0)
            p.take(2)
            self.assertRaises(net.UpstreamError, p.take, 2)                # five in ten seconds
            p.take(10)
            self.assertGreaterEqual(clock[0], 110.0)

    def test_published_limits_are_kept(self):
        for pace, limits in ((upstox._live_pace, {1: 50, 60: 500, 1800: 2000}), (upstox._past_pace, {1: 50, 60: 500, 1800: 2000}), (groww._pace, {1: 10, 60: 300})):
            for n, seconds in pace.limits:
                self.assertLess(n, limits[seconds])
        self.assertEqual(zerodha._pace.limits[0][0], 1)

    def test_no_key_or_token_is_ever_repeated(self):
        with mock.patch.object(config, "UPSTOX_TOKEN", "upx-secret"), mock.patch.object(config, "GROWW_TOTP_SECRET", "ABCDEFG"), mock.patch.object(net, "SECRETS", {"day-token"}):
            self.assertEqual(net.safe_error("upx-secret ABCDEFG day-token rest?x=1"), "[hidden] [hidden] [hidden] rest")

    def test_volatility_solver(self):
        for S, K, T, v, cp, r in ((25000, 25000, 5 / 365, .11, "C", .065), (25000, 27000, 2 / 365, .3, "C", 0), (100, 80, 1, .5, "P", .065), (82000, 81000, 1 / 365 / 24, .4, "P", .065)):
            self.assertAlmostEqual(bs.implied_vol(bs.greeks(S, K, T, v, cp, r)["price"], S, K, T, cp, r), v, places=5)
        for px in (0, None, 999.0, 1e9):
            self.assertIsNone(bs.implied_vol(px, 25000, 24000, .1, "C"))   # below what exercising is worth, or above anything


# ------------------------------------------------------------------ each broker
class Upstox(Isolated):
    DATA = [{"strike_price": k, "underlying_spot_price": 25000.0, "call_options": {"market_data": {"ltp": 100, "bid_price": 99.5, "ask_price": 100.5, "close_price": 80, "volume": 6500, "oi": 1300, "prev_oi": 650},
                                                                                     "option_greeks": {"iv": 12.5, "delta": .5, "gamma": .001, "theta": -9, "vega": 8}},
             "put_options": {"market_data": {"ltp": 0, "bid_price": 0, "ask_price": 0, "volume": 0, "oi": 0, "prev_oi": 0}, "option_greeks": {"iv": 0, "delta": 0, "gamma": 0, "theta": 0, "vega": 0}}} for k in range(24000, 26001, 100)]

    def test_chain(self):
        c = upstox.parse_chain(self.DATA, 65)
        q = c["rows"][25000.0]["C"]
        self.assertEqual((c["spot"], q["bid"], q["ask"], q["oi"], q["oi_chg"], q["volume"], q["chg_pct"], q["delta"]), (25000.0, 99.5, 100.5, 20, 10, 100, 25.0, .5))
        self.assertEqual(c["rows"][25000.0]["P"], {"ltp": None, "bid": None, "ask": None, "iv": None, "oi": 0, "oi_chg": 0, "volume": 0, "chg_pct": None})
        self.assertRaises(net.UpstreamError, upstox.parse_chain, [], 65)

    def test_the_token_goes_only_where_it_is_needed(self):
        self.patch(config, "UPSTOX_TOKEN", "tok")
        self.patch(config, "OPEN_HISTORY", True)
        self.clock(at(12, 0))
        get = self.patch(net, "get", return_value=answer(body={"data": {"candles": [["2026-12-21T09:15:00+05:30", 1, 2, .5, 1.5, 10, 20]]}}))
        self.assertEqual(upstox.minutes("NSE_FO|1", dt.date(2026, 12, 21)), [Bar(at(9, 15, dt.date(2026, 12, 21)), 1, 2, .5, 1.5, 10, 20)])
        self.assertNotIn("Authorization", get.call_args.kwargs["headers"])
        self.assertIn("/v3/historical-candle/NSE_FO%7C1/minutes/1/2026-12-21/2026-12-21", get.call_args.args[0])
        upstox.minutes("NSE_FO|1", D)
        self.assertIn("/intraday/", get.call_args.args[0])
        get.return_value = answer(body={"data": self.DATA})
        upstox.chain(NIFTY, FAR, 1, 65)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer tok")

    def test_an_unknown_contract_or_missing_plan_is_not_a_failure_of_upstox(self):
        self.patch(config, "UPSTOX_TOKEN", "tok")
        self.patch(config, "OPEN_HISTORY", True)
        err = lambda code: answer(400, {"errors": [{"errorCode": code}]})
        get = self.patch(net, "get", return_value=err("UDAPI100011"))
        for _ in range(5):
            self.assertRaises(upstox.Unknown, upstox.minutes, "NSE_FO|1", D)
        self.assertTrue(upstox._past.available())
        get.return_value = err("UDAPI1149")
        self.assertTrue(upstox.has_expired())
        self.assertRaises(upstox.NeedsPlus, upstox.expired_minutes, "NSE_FO|1", D, D)
        self.assertFalse(upstox.has_expired())
        get.return_value = answer(429)
        for _ in range(3):
            self.assertRaises(Exception, upstox.minutes, "NSE_FO|1", D)
        self.assertGreater(upstox._past.open_until - time.time(), 100)     # told to slow down: a long pause at once

    def test_a_split_share_gets_its_new_code(self):
        self.patch(upstox, "ISIN", {**upstox.ISIN, "TCS": "INE_OLD"})
        self.patch(upstox, "_looked", 0.0)
        packed = upstox.gzip.compress(b'[{"instrument_type": "EQ", "trading_symbol": "TCS", "instrument_key": "NSE_EQ|INE_NEW"}, {"instrument_key": "NSE_FO|5"}]')
        self.patch(net, "get", return_value=SimpleNamespace(content=packed, raise_for_status=lambda: None))
        asked = []

        def ask(k):
            asked.append(k)
            if k.endswith("OLD"):
                raise upstox.Unknown("x")
            return "ok"
        self.assertEqual((upstox.share(TCS, ask), asked), ("ok", ["NSE_EQ|INE_OLD", "NSE_EQ|INE_NEW"]))


class Groww(Isolated):
    def test_codes_are_those_of_an_authenticator_app(self):
        # RFC 6238, appendix B
        self.assertEqual([groww._six_digits("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", t) for t in (59, 1111111109, 20000000000)], ["287082", "081804", "353130"])

    def test_signs_in_and_again_when_the_token_is_ended(self):
        self.patch(config, "GROWW_API_KEY", "key")
        self.patch(config, "GROWW_API_SECRET", "sec")
        self.patch(groww, "_token", "")
        self.patch(net, "SECRETS", set())
        post = self.patch(net, "post", side_effect=[answer(body={"token": "t1"}), answer(body={"token": "t2"})])
        get = self.patch(net, "get", side_effect=[answer(401), answer(body={"status": "SUCCESS", "payload": {"NSE_NIFTY": 25000.5}})])
        self.assertEqual(groww.prices([NIFTY]), {"NIFTY": {"price": 25000.5, "prev": None}})
        body = post.call_args.kwargs["json"]
        self.assertEqual((body["key_type"], body["checksum"]), ("approval", hashlib.sha256(("sec" + body["timestamp"]).encode()).hexdigest()))
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer t2")
        self.assertEqual(net.SECRETS, {"t1", "t2"})
        self.assertEqual(groww._six_oclock(at(5, 0) / 1000), at(6, 0) / 1000)
        self.assertEqual(groww._six_oclock(at(7, 0) / 1000), at(6, 0, dt.date(2026, 12, 23)) / 1000)

    def test_expired_options_are_asked_for_by_name(self):
        get = self.patch(groww, "_get", return_value={"candles": [["2026-12-22T09:15:00", 1, 2, 1, 1.5, 65, 130]]})
        self.assertEqual(groww.option_minutes(NIFTY, D, 25400.0, "C", D)[0], Bar(at(9, 15), 1, 2, 1, 1.5, 65, 130))
        self.assertEqual(get.call_args.args[1]["groww_symbol"], "NSE-NIFTY-22Dec26-25400-CE")


class Zerodha(Isolated):
    LIST = "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\n" + "".join(
        f"1,1,NIFTY26DEC{k}{t},NIFTY,0,2026-12-29,{k},0.05,65,{t},NFO-OPT,NFO\n" for k in range(24500, 25501, 100) for t in ("CE", "PE")) + "1,1,X,OTHER,0,2026-12-29,5,0.05,1,CE,NFO-OPT,NFO\n"

    def setUp(self):
        super().setUp()
        self.patch(config, "KITE_API_KEY", "k")
        self.patch(config, "KITE_API_SECRET", "s")

    def test_a_chain_from_quotes_with_its_own_volatilities(self):
        self.patch(config, "KITE_ACCESS_TOKEN", "t")
        self.patch(config, "BROKERS", ["zerodha"])
        self.clock(at(11, 0))
        T, asked = bs.years_to(at(15, 30, FAR), at(11, 0)), []

        def data(url, **_k):
            asked.append(url)
            if "/instruments/" in url:
                return answer(text=self.LIST)
            if "/ohlc" in url:
                return answer(body={"data": {"NSE:NIFTY 50": {"last_price": 25000.0, "ohlc": {"close": 24900.0}}}})
            out = {"NSE:NIFTY 50": {"last_price": 25000.0}}
            for k in range(24500, 25501, 100):
                for t, cp in (("CE", "C"), ("PE", "P")):
                    px = bs.greeks(25040.0, k, T, .12, cp, .065)["price"]      # options that see a futures premium of 40
                    out[f"NFO:NIFTY26DEC{k}{t}"] = {"last_price": px, "volume": 650, "oi": 1300, "timestamp": "2026-12-22 10:59:58", "ohlc": {"close": px / 1.1},
                                                    "depth": {"buy": [{"price": px - .05}], "sell": [{"price": px + .05}]}}
            return answer(body={"data": out})
        self.patch(net, "get", data)
        self.patch(nse, "lot_sizes", dict)
        c = market.get_chain(NIFTY)
        r = next(r for r in c["rows"] if r["k"] == 25000)
        self.assertEqual((c["venue"], c["feed"], c["data_time"], c["prev_close"], c["lot"], r["C"]["oi"], r["C"]["volume"], r["C"]["src"]), ("NSE via Zerodha", "live", at(10, 59) + 58_000, 24900.0, 65, 20, 10, {"mark": "mid", "iv": "price", "greeks": "model"}))
        self.assertAlmostEqual(r["C"]["iv"], 12.0, delta=.1)
        self.assertAlmostEqual(r["C"]["iv"], r["P"]["iv"], delta=.1)       # the same strike, the same volatility
        self.assertIn("each option's price", c["methods"]["iv"])
        self.assertTrue(any("i=NSE:NIFTY%2050&i=NFO:NIFTY26DEC24500CE" in u for u in asked))
        self.assertGreaterEqual(c["every"], 1500)

    def test_the_daily_sign_in(self):
        self.patch(config, "KITE_ACCESS_TOKEN", "")
        self.patch(zerodha, "_token", "")
        self.patch(zerodha, "_until", 0.0)
        self.patch(net, "SECRETS", set())
        post = self.patch(net, "post", return_value=answer(body={"data": {"access_token": "day-token"}}))
        go = lambda q="", ip="127.0.0.1": call("GET", "/connect/zerodha", query=q, ip=ip)
        self.assertEqual(go(ip="192.168.1.9")[0], 403)                     # only from the server's own computer
        s, h, _ = go()
        self.assertTrue(s == 303 and h["location"].startswith("https://kite.zerodha.com/connect/login?v=3&api_key=k&"))
        state = h["location"].rsplit("%3D", 1)[1]
        self.assertEqual(go("request_token=abc&state=wrong")[0], 400)
        post.assert_not_called()
        s, h, _ = go()
        state = h["location"].rsplit("%3D", 1)[1]
        s, _, body = go(f"request_token=abc&state={state}")
        self.assertEqual((s, b"Zerodha is connected" in body, b"day-token" in body, zerodha.enabled()), (200, True, False, True))
        self.assertEqual(post.call_args.kwargs["data"]["checksum"], hashlib.sha256(b"kabcs").hexdigest())
        self.assertEqual(go(f"request_token=abc&state={state}")[0], 400)   # a link works once
        self.assertIn("day-token", net.SECRETS)


# ------------------------------------------------------------------ choosing between them
def quotes(spot=25000.0, ltp=100.0):
    return {"spot": spot, "rows": {float(k): {s: {"ltp": ltp, "iv": 12.0, "oi": 1, "volume": 5} for s in "CP"} for k in range(24500, 25501, 100)}}


class Brokers(Isolated):
    def setUp(self):
        super().setUp()
        self.clock(at(11, 0))
        self.patch(config, "BROKERS", ["groww", "upstox"])
        self.patch(config, "GROWW_ACCESS_TOKEN", "g")
        self.patch(config, "UPSTOX_TOKEN", "u")
        for b in (groww, upstox):
            self.patch(b, "expiries", return_value=[FAR])
            self.patch(b, "prices", lambda insts: {i.sym: {"price": 25000.0, "prev": 24900.0} for i in insts})
        self.g = self.patch(groww, "chain", side_effect=lambda *_a: {**quotes(), "fetched": at(11, 0), "stale": False})
        self.u = self.patch(upstox, "chain", side_effect=lambda *_a: {**quotes(25010.0), "fetched": at(11, 0), "stale": False})
        self.n = self.patch(nse, "chain", side_effect=net.UpstreamError("down"))
        self.patch(nse, "contract_info", side_effect=net.UpstreamError("down"))
        self.patch(nse, "lot_sizes", dict)

    def test_the_first_that_answers(self):
        c = market.get_chain(NIFTY)
        self.assertEqual((c["venue"], c["live"], c["prev_close"], c["notes"]), ("NSE via Groww", True, 24900.0, []))
        self.g.side_effect = net.UpstreamError("down")
        self.assertEqual(market.get_chain(NIFTY)["venue"], "NSE via Upstox")
        self.assertEqual(market.get_chain(SENSEX)["venue"], "BSE via Upstox")
        self.n.assert_not_called()

    def test_public_feeds_only_if_allowed_and_said_so(self):
        self.g.side_effect = self.u.side_effect = net.UpstreamError("down")
        self.patch(yahoo, "quote_price", return_value={"price": 25000.0, "fetched": at(11, 0), "stale": False})
        self.patch(market, "model_atm_vol", return_value=(.12, "t"))
        self.assertIn("Groww and Upstox", " ".join(market.get_chain(NIFTY)["notes"]))
        self.patch(config, "BROKER_ONLY", True)
        with self.assertRaisesRegex(market.NoData, "BROKER_ONLY"):
            market.get_chain(NIFTY)
        for b in (groww, upstox):
            self.patch(b, "prices", side_effect=net.UpstreamError("down"))
        brokers._got.clear()
        db.put_last_price("NIFTY", 1.0, "t")
        self.assertTrue(market.get_spot(NIFTY)["stale"])                   # not Yahoo's

    def test_a_brokers_old_prices_beat_an_estimate_but_nothing_trades_on_them(self):
        self.u.side_effect = net.UpstreamError("down")
        self.g.side_effect = lambda *_a: {**quotes(), "fetched": at(10, 59), "stale": True}
        self.patch(yahoo, "quote_price", return_value={"price": 25000.0, "fetched": at(11, 0), "stale": False})
        self.patch(market, "model_atm_vol", return_value=(.12, "t"))
        c = market.get_chain(NIFTY)
        self.assertEqual((c["venue"], c["feed"]), ("NSE via Groww", "stale"))
        self.assertFalse(engine.Prices(at(11, 0)).usable(NIFTY, c))

    def test_prices_that_do_not_move_are_not_called_new(self):
        """On a holiday nobody announced, a broker goes on answering with yesterday's prices."""
        first = market.get_chain(NIFTY)["data_time"]
        later = at(11, 20)
        self.patch(expiry, "now_ms", lambda: later)
        self.g.side_effect = lambda *_a: {**quotes(), "fetched": later, "stale": False}
        c = market.get_chain(NIFTY)
        self.assertEqual(c["data_time"], first)
        self.assertFalse(engine.Prices(later).usable(NIFTY, c))
        self.g.side_effect = lambda *_a: {**quotes(ltp=101.0), "fetched": later, "stale": False}
        c = market.get_chain(NIFTY)
        self.assertTrue(c["data_time"] == later and engine.Prices(later).usable(NIFTY, c))

    def test_after_the_close_the_time_is_that_of_the_close(self):
        self.patch(expiry, "now_ms", lambda: at(20, 0))
        self.g.side_effect = lambda *_a: {**quotes(), "fetched": at(20, 0), "stale": False}
        c = market.get_chain(NIFTY)
        self.assertEqual((c["data_time"], c["every"]), (at(15, 45), None))

    def test_more_chains_in_view_are_refreshed_less_often(self):
        a = brokers.ttl(upstox, NIFTY, FAR)
        for i in range(5):
            b = brokers.ttl(upstox, SENSEX, FAR + dt.timedelta(days=i))
        self.assertTrue(a == config.BROKER_TTL and b >= 6 * 1.1)

    def test_open_interest_views_work_from_a_broker(self):
        self.g.side_effect = lambda *_a: {**quotes(), "as_of": at(10, 59), "fetched": at(11, 0), "stale": False}
        self.assertEqual(gamma.exposure(SENSEX, "2026-12-29")["venue"], "BSE via Groww")

    def test_health_names_the_source(self):
        d = json.loads(call("GET", "/api/health")[2])
        self.assertEqual(d["india"], {"brokers": ["Groww", "Upstox"], "only": False, "sign_in": False})
        self.assertNotIn("zerodha", [p["name"] for p in d["providers"]])


# ------------------------------------------------------------------ the Time Machine's real prices
def price(t):
    return 25000.0 + (t - at(9, 15)) / MIN * .5


class History(Isolated):
    """A session whose options are worth what a volatility of 12% says; the file knows their open and close."""
    KS = range(24000, 26501, 100)

    def setUp(self):
        super().setUp()
        self.patch(config, "DAILY_CLOSES", True)
        self.now = at(20, 0, dt.date(2026, 12, 23))
        self.patch(expiry, "now_ms", lambda: self.now)
        self.patch(nse, "lot_sizes", dict)
        self.patch(yahoo, "sessions", lambda *_a: [at(9, 15, D)])
        self.patch(yahoo, "minutes", lambda tk, a, z: [(t, price(t)) for t in range(at(9, 16), at(15, 31), MIN)])
        self.patch(yahoo, "closes_before", lambda *_a: [24950.0] * 30)
        self.files = {D: self.listing()}
        self.patch(closes, "listing", lambda inst, day: self.files.get(day))
        self.ask = self.patch(upstox, "minutes", side_effect=self.minutes)
        self.missing = set()

    def worth(self, K, s, t):
        return round(max(.05, bs.greeks(price(t), K, bs.years_to(at(15, 30, FAR), t), .12, s, .065)["price"]), 2)

    def listing(self):
        o = lambda K, s, i: closes.Option(i, self.worth(K, s, at(9, 16)), 1e6, .05, self.worth(K, s, at(15, 22)), 0, 100, 30, 5000, 50.0)
        rows = {float(K): {s: o(K, s, K * 10 + (s == "P")) for s in "CP"} for K in self.KS}
        rows[24050.0] = {"C": closes.Option(5, 0, 0, 0, 0, 0, 7, 0, 0, 900.0)}      # listed, but nobody traded it
        return closes.Listing(25190.0, {FAR: 65}, {FAR: rows})

    def minutes(self, k, day, _patience=8):
        if not config.OPEN_HISTORY or not k.startswith("NSE_FO|"):
            raise net.UpstreamError("off")
        n = int(k.split("|")[1])
        if n in self.missing:
            raise net.UpstreamError("down")
        K, s = n // 10, "P" if n % 10 else "C"
        return [Bar(t - MIN, 1, 1, 1, self.worth(K, s, t) + 1, 65, 6500) for t in range(at(9, 16), at(15, 46), MIN) if not (K == 25500 and t > at(10, 0))]

    def day(self, src="market"):
        return replay.Day(NIFTY, D, src)

    def cell(self, ch, K, s):
        return next(r for r in ch["rows"] if r["k"] == K)[s]

    def test_between_the_real_open_and_close(self):
        d = self.day()
        self.assertIn("NSE's file of the day", d.about)
        for h, m in ((9, 30), (12, 0), (15, 15)):
            ch = d.chain(None, at(h, m))
            for K, s in ((25000, "C"), (25100, "P"), (25600, "C"), (24600, "P")):
                q = self.cell(ch, K, s)
                self.assertAlmostEqual(q["mark"], self.worth(K, s, at(h, m)), delta=max(.6, q["mark"] * .02))
                self.assertEqual((q["bid"], q["ask"], q["ltp"], q["volume"], q["src"]["mark"], q["src"]["iv"], q["oi"]), (None, None, None, None, "model", "model", 70))
            self.assertIn("estimated along the real path", ch["notes"][0])
        self.assertEqual((ch["oi"]["puts"], ch["lot"], ch["prev_close"], ch["feed"]), (70 * len(self.KS), 65, 24950.0, "market"))

    def test_real_trades_where_they_are_known(self):
        self.patch(config, "OPEN_HISTORY", True)
        d, t = self.day(), at(11, 0)
        ch = d.chain(None, t)
        q = self.cell(ch, 25100, "C")
        self.assertAlmostEqual(q["mark"], self.worth(25100, "C", t) + 1, delta=.03)
        self.assertEqual((q["ltp"], q["bid"], q["src"]["mark"], q["src"]["iv"], q["volume"]), (q["mark"], None, "last", "price", 105.0))
        old = self.cell(ch, 25500, "C")                                    # last traded an hour ago: moved to the present price
        self.assertAlmostEqual(old["ltp"], self.worth(25500, "C", at(10, 0)) + 1, delta=.03)
        self.assertEqual(old["src"]["mark"], "model")
        self.assertGreater(old["mark"], old["ltp"])
        self.assertTrue(d.chain(None, at(9, 20))["rows"] and "trades" in ch["source"])
        self.assertEqual(self.cell(d.chain(None, t, extra=[24050.0]), 24050, "C")["ltp"], None)

    def test_nothing_from_later_in_the_day(self):
        self.patch(config, "OPEN_HISTORY", True)
        t, before = at(11, 0), self.day().chain(None, at(11, 0))
        real = self.minutes
        self.ask.side_effect = lambda *a: [b if b.t < t else b._replace(close=9999.0) for b in real(*a)]
        with tape.tx() as c:
            c.execute("DELETE FROM bars")
        self.assertEqual(self.day().chain(None, t)["rows"], before["rows"])

    def test_no_trade_at_an_estimate_when_the_real_price_exists_but_did_not_arrive(self):
        self.patch(config, "OPEN_HISTORY", True)
        self.missing = {25600 * 10}
        d = self.day()
        self.assertEqual(self.cell(d.chain(None, at(11, 0)), 25600, "C")["src"]["mark"], "model")      # to look at: an estimate
        with self.assertRaisesRegex(market.NoData, "could not be loaded"):
            d.chain(None, at(11, 0), 2, [25600.0])
        self.missing = set()
        self.assertEqual(self.cell(d.chain(None, at(11, 0), 2, [25600.0]), 25600, "C")["src"]["mark"], "last")

    def test_what_was_loaded_stays_after_the_contract_has_expired(self):
        self.patch(config, "OPEN_HISTORY", True)
        first = self.day().chain(None, at(11, 0))
        self.now = at(20, 0, dt.date(2027, 2, 1))
        self.ask.side_effect = net.UpstreamError("Unknown")
        d = self.day()
        self.assertEqual(d.chain(None, at(11, 0))["rows"], first["rows"])
        self.assertEqual(history.how(NIFTY, [D])[D], "daily")               # another expiry was the nearest that day
        self.assertEqual(d.options.how(FAR), "trades")

    def test_expired_contracts_with_a_token(self):
        self.now = at(20, 0, dt.date(2027, 2, 1))
        self.patch(config, "UPSTOX_TOKEN", "u")
        self.assertEqual(history.how(NIFTY, [D])[D], "trades")
        get = self.patch(upstox, "expired_minutes", side_effect=lambda k, exp, day, _p: self.minutes.__func__(self, k, day) if config.UPSTOX_TOKEN else [])
        self.patch(config, "OPEN_HISTORY", True)
        self.assertEqual(self.cell(self.day().chain(None, at(11, 0)), 25100, "C")["src"]["mark"], "last")
        self.assertEqual(get.call_args.args[1:3], (FAR, D))

        def no_plus(*_a):
            upstox._no_plus_until = time.time() + 60
            raise upstox.NeedsPlus("x")
        get.side_effect = no_plus
        with tape.tx() as c:
            c.execute("DELETE FROM bars")
        ch = self.day().chain(None, at(11, 0))
        self.assertEqual(self.cell(ch, 25100, "C")["src"]["mark"], "model")
        self.assertIn("free Plus plan", ch["notes"][0])

    def test_expiry_day_settles_at_the_official_value(self):
        self.patch(closes, "settled", return_value=25123.45)
        self.assertEqual(self.day().settle(at(15, 30)), (25123.45, "the exchange's settlement value"))

    def test_the_file_of_the_day_is_missing(self):
        self.files = {}
        d = self.day()
        self.assertEqual((d.src, d.chain(None, at(11, 0))["feed"]), ("model", "model"))

    def test_each_evening_the_trades_of_the_day_are_saved(self):
        self.patch(config, "OPEN_HISTORY", True)
        self.patch(config, "TAPE", True)
        self.patch(config, "TAPE_SYMBOLS", ["NIFTY", "BTC"])
        self.patch(history.time, "sleep")
        self.patch(history, "sessions", lambda _i: [D])
        self.now = at(15, 50)
        self.assertEqual(history.keep_trades(), 0)                         # the last minutes may not be out yet
        self.now = at(16, 30)
        n = history.keep_trades()
        self.assertGreater(n, 40)
        self.assertEqual((history.keep_trades(), history._kept(NIFTY, D)), (0, {FAR: "Upstox"}))
        self.assertEqual(history._kept(NIFTY), {D.isoformat(): {FAR.isoformat()}})

    def test_at_least_three_months_are_on_offer(self):
        self.patch(config, "OPEN_HISTORY", True)
        self.patch(upstox, "days", side_effect=net.UpstreamError("down"))
        first = dt.date(2026, 9, 1)
        days = [first + dt.timedelta(days=i) for i in range(113)]
        self.patch(yahoo, "sessions", lambda *_a: [at(9, 15, d) for d in days])
        offer = replay.available(NIFTY)
        self.assertEqual((offer[-1]["day"], len(offer)), ("2026-09-01", sum(d.weekday() < 5 for d in days) + 1))      # and today, which is over
        self.assertGreater(len(offer), 63)
        with mock.patch.object(config, "OPEN_HISTORY", False):             # then only Yahoo has minutes, for two months
            self.assertEqual(replay.available(NIFTY)[-1]["day"], "2026-10-27")
        self.assertEqual({d["src"] for d in offer}, {"market"})
        self.assertGreaterEqual(len(replay.available(BY_SYM["BTC"])), 92)
        self.assertGreaterEqual(min(config.TAPE_DAYS, config.REPLAY_DAYS), 92)


class LastTrades(Isolated):
    def test_a_live_estimate_starts_from_todays_trades(self):
        self.patch(config, "OPEN_HISTORY", True)
        now = at(11, 0)
        self.clock(now)
        self.patch(history, "ahead", lambda *fns: [f() for f in fns])
        self.patch(history, "sessions", lambda _i: [dt.date(2026, 12, 21)])
        self.patch(closes, "book", return_value=None)
        ks = [float(k) for k in range(80000, 84001, 100)]
        rows = {k: {s: closes.Option(int(k) * 10 + (s == "P"), 1, 1, 1, 1, 0, 1, 0, 100, 1) for s in "CP"} for k in ks}
        self.patch(closes, "listing", lambda *_a: closes.Listing(82000.0, {FAR: 25}, {FAR: rows}))
        T = bs.years_to(expiry.nse_ts(FAR), now)

        def so_far(k, _p=4):
            if k == upstox.INDEX["SENSEX"]:
                return Bar(now, 0, 0, 0, 82000.0)
            n = int(k.split("|")[1])
            return Bar(now, 0, 0, 0, bs.greeks(82000.0, n // 10, T, .14, "P" if n % 10 else "C", .065)["price"], 1e5)
        asked = self.patch(upstox, "so_far", side_effect=so_far)
        self.assertIsNotNone(history.last_trades(SENSEX, FAR))
        self.assertLessEqual(asked.call_count, 32)
        self.patch(market, "get_spot", return_value={"price": 82300.0, "source": "t", "stale": False})
        self.patch(closes, "expiries", return_value=[FAR])
        self.patch(market, "prev_close", return_value=None)
        c = market.get_chain(SENSEX, "2026-12-29")
        self.assertIn("BSE prices of", c["source"])
        self.assertEqual((c["feed"], len(c["rows"]), {r["C"]["ltp"] for r in c["rows"]}), ("model", 38, {None}))      # the strikes there are around 82300
        self.assertAlmostEqual(next(r for r in c["rows"] if r["k"] == 82300)["C"]["iv"], 14.0, delta=.4)


class Recordings(Isolated):
    def test_recordings_without_a_source_are_upgraded(self):
        with sqlite3.connect(config.TAPE_DB) as c:
            c.executescript("CREATE TABLE snaps (sym TEXT, exp TEXT, t INTEGER, day TEXT, spot REAL, lot REAL, oi TEXT, data BLOB, UNIQUE (sym, exp, t));")
            c.execute("INSERT INTO snaps VALUES ('NIFTY','2026-12-29',?,'2026-12-22',25000,65,NULL,?)", (at(11, 0), tape.pack({25000.0: {"C": {"ltp": 5.0}}}, 25000.0)))
        self.assertEqual(tape.latest("NIFTY", "2026-12-29").src, "NSE")
        self.patch(config, "TAPE", True)
        self.patch(tape._writer, "submit", lambda fn, *a: fn(*a))
        tape._last.clear()
        tape.offer(NIFTY, "2026-12-29", at(11, 5), 25000.0, {25000.0: {"C": {"ltp": 5.0}}}, 65, None, "NSE via Groww")
        self.assertEqual(tape.at("NIFTY", "2026-12-29", "2026-12-22", at(11, 5)).src, "NSE via Groww")
        self.assertEqual(tape.path("NIFTY", "2026-12-22")[2], "NSE and NSE via Groww")


if __name__ == "__main__":
    unittest.main()
