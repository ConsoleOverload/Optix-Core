"""The live feed: Upstox's messages, when they are relied on, and what the browser is sent."""
import asyncio
import json
import time
import unittest
from unittest import mock

import fake_upstox as fake
from test_sources import D, FAR, NIFTY, Isolated, answer, at

import server
from app import auth, config, engine, market, net, shared
from app.providers import closes, nse, upstox, upstox_stream as us

SPOT = "NSE_INDEX|Nifty 50"
KS = range(24500, 25501, 100)
KEY = {(float(k), cp): f"NSE_FO|{k}{cp}" for k in KS for cp in "CP"}
CODE = FAR.isoformat()


def worth(k, cp, spot=25000.0):
    return max(0.0, spot - k if cp == "C" else k - spot) + 100 - abs(k - spot) / 10


def rest():
    """What /v2/option/chain answers."""
    side = lambda k, cp: {"instrument_key": KEY[k, cp], "market_data": {"ltp": worth(k, cp), "bid_price": worth(k, cp) - .5, "ask_price": worth(k, cp) + .5, "close_price": 80, "volume": 6500, "oi": 1300, "prev_oi": 650}, "option_greeks": {"iv": 12.5}}
    return [{"strike_price": float(k), "underlying_spot_price": 25000.0, "call_options": side(float(k), "C"), "put_options": side(float(k), "P")} for k in KS]


def prices():
    return {SPOT: fake.index(25000.0), **{key: fake.option(worth(*at_), worth(*at_) - .5, worth(*at_) + .5) for at_, key in KEY.items()}}


def until(what, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        v = what()
        if v:
            return v
        time.sleep(.01)
    raise AssertionError("did not happen in time")


class Messages(unittest.TestCase):
    def test_an_option_an_index_and_the_state_of_the_market(self):
        ticks, status = us.decode(fake.feed({"NSE_FO|1": fake.option(225.7, 225.4, 225.7, 919725, 256800, 494.05, .1334), SPOT: fake.index(25000.5)}))
        self.assertEqual(ticks["NSE_FO|1"], {"ltp": 225.7, "close": 494.05, "bid": 225.4, "ask": 225.7, "volume": 919725, "oi": 256800.0, "iv": .1334})
        self.assertEqual((ticks[SPOT], status), ({"ltp": 25000.5, "close": 24900.0}, {}))
        self.assertEqual(us.decode(fake.status(NSE_FO=2, BSE_FO=3, NSE_EQ=0)), ({}, {"NSE_FO": 2, "BSE_FO": 3, "NSE_EQ": 0}))

    def test_an_empty_side_of_the_book_is_no_price(self):
        q = us.decode(fake.feed({"x": fake.option(10, 0, 10.5, 0, 0)}))[0]["x"]
        self.assertEqual((q["bid"], q["ask"], "volume" in q, "oi" in q), (None, 10.5, False, False))

    def test_a_damaged_message_is_an_error_not_a_price(self):
        whole = fake.feed({"x": fake.option(10, 9, 11)})
        for bad in (whole[:40], whole[:3], b"\xff" * 20):
            with self.assertRaises((ValueError, IndexError, KeyError, us.struct.error)):
                us.decode(bad)

    def test_a_quote_is_like_a_fetched_one(self):
        fetched = upstox.parse_chain(rest(), 65)["rows"][25000.0]["C"]
        sent = us._leg(us.decode(fake.feed({"x": prices()[KEY[25000.0, "C"]]}))[0]["x"], fetched, 65)
        self.assertEqual(sent, {k: v for k, v in fetched.items() if k in sent})


class Live(Isolated):
    def setUp(self):
        super().setUp()
        self.clock(at(11, 0))
        for name, v in (("BROKERS", ["upstox"]), ("UPSTOX_TOKEN", "tok"), ("STREAM", True)):
            self.patch(config, name, v)
        self.get = self.patch(net, "get", side_effect=lambda url, **_k: answer(body={"data": rest() if "option/chain" in url else {"x": {"instrument_token": SPOT, "last_price": 25000.0, "cp": 24900.0}}}))
        self.patch(upstox, "expiries", return_value=[FAR])
        self.patch(nse, "lot_sizes", dict)
        self.patch(closes, "lot", return_value=65)
        self.feed = fake.Fake(prices())
        self.patch(us, "_address", lambda: self.feed.url)
        self.addCleanup(self.stop)

    def stop(self):
        us.close()
        self.feed.close()
        us._stop.clear()
        us._books.clear()
        us._reset()
        us._thread = None

    def begin(self):
        first = market.get_chain(NIFTY)
        until(lambda: us.version(NIFTY, CODE))
        return first

    def cell(self, c, k=25000.0, cp="C"):
        return next(r for r in c["rows"] if r["k"] == k)[cp]

    def test_prices_arrive_without_being_asked_for(self):
        first = self.begin()
        self.assertEqual((first["stream"], first["live"]), (False, True))
        n, asked = us.version(NIFTY, CODE), self.get.call_count
        self.assertEqual({r["data"]["mode"] for r in self.feed.asked}, {"ltpc", "option_greeks"})
        self.feed.set({KEY[25000.0, "C"]: fake.option(123, 122, 124, 7150, 1950), SPOT: fake.index(25020.0)})
        until(lambda: us.version(NIFTY, CODE) > n)
        c = market.get_chain(NIFTY)
        q = self.cell(c)
        self.assertEqual((c["stream"], c["stale"], c["spot"], q["bid"], q["ask"], q["mark"], q["ltp"], q["volume"], q["oi"], q["oi_chg"]), (True, False, 25020.0, 122, 124, 123, 123, 110, 30, 20))
        self.assertEqual(c["prev_close"], 24900.0)
        self.assertEqual(self.get.call_count, asked)                      # neither the chain nor the index was fetched for this
        self.assertTrue(engine.Prices(at(11, 0)).usable(NIFTY, c))

    def test_silence_and_a_closed_segment_bring_back_ordinary_chains(self):
        self.begin()
        self.assertTrue(us.running())
        with mock.patch.object(us, "QUIET", -1):
            self.assertIsNone(us.version(NIFTY, CODE))
            self.assertIsNone(us.price(SPOT))
            self.assertFalse(market.get_chain(NIFTY)["stream"])
        self.feed.send(fake.status(NSE_FO=3))                               # a holiday nobody announced, or a halt
        until(lambda: us.version(NIFTY, CODE) is None)
        self.assertFalse(market.get_chain(NIFTY)["stream"])

    def test_a_lost_connection_forgets_its_prices_and_comes_back(self):
        self.begin()
        self.feed._ws.close()
        until(lambda: not us._thread.is_alive())
        self.assertEqual((us.version(NIFTY, CODE), us._ticks), (None, {}))
        c = market.get_chain(NIFTY)
        self.assertEqual((c["stream"], c["live"]), (False, True))
        us._br.ok()                                                        # the pause is over
        self.begin()

    def test_a_refusal_is_not_repeated_and_shows_no_token(self):
        calls = []

        def refuse():
            calls.append(1)
            answer(401).raise_for_status()
        self.patch(us, "_address", refuse)
        for _ in range(3):
            self.assertTrue(market.get_chain(NIFTY)["live"])
            if us._thread:
                us._thread.join(3)
        self.assertEqual(len(calls), 1)
        self.assertGreater(us._br.open_until - time.time(), 200)
        self.assertNotIn("secret", us._br.last_error)

    def test_only_as_many_contracts_as_allowed(self):
        with mock.patch.object(us, "MOST", 30), mock.patch.object(us, "_start"):
            us.watch(NIFTY, FAR, SPOT, KEY)
            us.watch(NIFTY, D, SPOT, KEY)
            self.assertEqual(list(us._books), [("NIFTY", CODE)])
            us._books["NIFTY", CODE].asked -= us.UNUSED + 1                # nobody looks at it any more
            self.assertEqual(us._wanted(), {})

    def test_nothing_is_opened_when_it_makes_no_sense(self):
        for patch in (mock.patch.object(config, "STREAM", False), mock.patch.object(us.expiry, "now_ms", lambda: at(20, 0))):
            with patch:
                market.get_chain(NIFTY)
        self.assertEqual((us._books, us._thread), ({}, None))

    def test_contracts_that_never_traded_do_not_hold_up_the_rest(self):
        del self.feed.prices[KEY[24500.0, "C"]]
        market.get_chain(NIFTY)
        b = until(lambda: us._books.get(("NIFTY", CODE)) and us._books["NIFTY", CODE].first and us._books["NIFTY", CODE])
        self.assertIsNone(us.version(NIFTY, CODE))
        b.first -= us.SETTLED + 1
        self.feed.set({SPOT: fake.index(25001.0)})
        until(lambda: us.version(NIFTY, CODE))
        self.assertEqual(self.cell(market.get_chain(NIFTY), 24500.0)["bid"], worth(24500.0, "C") - .5)      # from the fetched chain

    def events(self, steps, **q):
        """Read /api/stream as a browser does. steps: what to do after each event, by its number."""
        uid = auth.create_guest()["id"]
        args = {"sym": "NIFTY", "expiry_": CODE, "strikes": 20, "ks": "", "user": {"id": uid}, **q}

        async def read():
            r, out = await server.stream(**args), []
            async for text in r.body_iterator:
                head, data = text.strip().split("\n", 1)
                out.append((head[7:], json.loads(data[6:])))
                steps.get(len(out), lambda: None)()
                if out[-1][0] == "end":
                    break
            return out
        with mock.patch.object(server, "PUSH_EVERY", .01), mock.patch.object(server, "BEAT", .2):
            out = asyncio.run(asyncio.wait_for(read(), 10))
        self.assertEqual(server._streams[uid], 0)
        return out

    def test_the_browser_gets_a_chain_then_only_what_changed(self):
        self.begin()
        now = {}
        out = self.events({2: lambda: now.update(json.loads(shared._chain("NIFTY", CODE, 20, ()).text + b'"x":0}')),
                           1: lambda: self.feed.set({KEY[25000.0, "C"]: fake.option(123, 122, 124)}),
                           3: lambda: self.feed.send(fake.status(NSE_FO=3))})
        self.assertEqual([x[0] for x in out], ["chain", "change", "beat", "end"])
        c, d = out[0][1], out[1][1]
        self.assertEqual((c["stream"], d["from"]), (True, c["v"]))
        self.assertLess(len(json.dumps(d)), len(json.dumps(c)) / 3)
        for i, call, put in d["rows"]:
            c["rows"][i]["C"].update(call)
            c["rows"][i]["P"].update(put)
        c.update(d["set"], v=d["v"])
        self.assertEqual((c["rows"], self.cell(c)["ask"]), (now["rows"], 124))

    def test_without_a_live_feed_it_ends_at_once(self):
        self.assertEqual([x[0] for x in self.events({})], ["end"])

    def test_too_many_windows(self):
        uid = auth.create_guest()["id"]
        with mock.patch.dict(server._streams, {uid: server.MOST_STREAMS}), self.assertRaises(server.HTTPException) as e:
            asyncio.run(server.stream("NIFTY", CODE, 20, "", {"id": uid}))
        self.assertEqual(e.exception.status_code, 429)

    def test_orders_are_checked_more_often_meanwhile(self):
        self.assertEqual(server._between_orders(), config.ORDER_LOOP_SECONDS)
        self.begin()
        self.assertEqual(server._between_orders(), 1.0)


class Changes(unittest.TestCase):
    def test_other_strikes_need_a_whole_chain(self):
        a, b = (shared.Answer({"rows": [{"k": k, "C": {"mark": 1}, "P": {"mark": 2}} for k in ks], "spot": 1}) for ks in ((1, 2), (2, 3)))
        self.assertIsNone(shared.changes(a, b))

    def test_sign_in_is_needed(self):
        from test_hardening import call
        self.assertEqual(call("GET", "/api/stream", query=f"sym=NIFTY&expiry={CODE}")[0], 401)


if __name__ == "__main__":
    unittest.main()
