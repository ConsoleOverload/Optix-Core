"""Offline tests for the Time Machine (practice sessions) and the tape it can replay.
Run:  py -m unittest discover -s tests -v
"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import stored  # first: sets up the test database

from app import auth, config, db, desk, expiry, market, portfolio, replay, tape  # noqa: E402
from app.instruments import BY_SYM  # noqa: E402
from app.net import CACHE  # noqa: E402
from app.providers import nse, yahoo  # noqa: E402

D1, D2 = dt.date(2026, 12, 21), dt.date(2026, 12, 22)      # a Monday, and a Tuesday on which NIFTY options expire
NOW = expiry.ts_ms(dt.date(2026, 12, 23), dt.time(1, 0), expiry.IST)
at = lambda h, m, d=D2: expiry.ts_ms(d, dt.time(h, m), expiry.IST)
MIN = 60_000


def price(t):
    """Rises 1 point a minute until noon, then falls 2. The second day opens 300 lower."""
    day = D2 if t > at(0, 0, D2) else D1
    n = (t - at(9, 15, day)) // MIN
    return (25000 if day == D1 else 24865 - 300) + (n if n <= 165 else 165 - 2 * (n - 165))


def minutes(ticker, start, end):
    if ticker == "^INDIAVIX":
        return [(t, 13.0) for t in range(start + MIN, end + 1, MIN)]
    return [(t, float(price(t))) for t in range(start + MIN, end + 1, MIN)]


class Practice(unittest.TestCase):
    _real_minutes = staticmethod(yahoo.minutes)

    def setUp(self):
        db.init()
        self.uid = auth.create_guest()["id"]
        for k in [k for k in CACHE._slots if k[0] in ("replay", "sessions", "settle", "close_before")]:
            del CACHE._slots[k]
        self.addCleanup(tape._pool.close)
        for p in (mock.patch.object(config, "TAPE_DB", Path(tempfile.mkdtemp()) / "tape.db"), mock.patch.object(yahoo, "minutes", minutes), mock.patch.object(yahoo, "closes_before", lambda *_: [24990.0] * 40),
                  mock.patch.object(yahoo, "sessions", lambda *_: [at(9, 15, D1), at(9, 15, D2)]), mock.patch.object(nse, "lot_sizes", dict),
                  mock.patch.object(tape, "days", lambda *_a: []), mock.patch.object(expiry, "now_ms", lambda: NOW)):
            p.start()
            self.addCleanup(p.stop)

    def start(self, day=D2, when="10:00"):
        return json.loads(replay.start(self.uid, {"sym": "NIFTY", "day": day.isoformat(), "at": when}))

    def do(self, what, **body):
        return json.loads(replay.act(self.uid, what, body))

    def order(self, *legs, **kw):
        legs = [{"u": "NIFTY", "c": "C", "s": 1, "lots": 1, "exp": "2026-12-22", **x} for x in legs]
        return json.loads(replay.command(self.uid, desk.order, {"desk": "IN", "type": "MKT", "legs": legs, **kw}))

    def test_sessions_on_offer(self):
        days = replay.available(BY_SYM["NIFTY"])
        self.assertEqual([(d["day"], d["expiry"]) for d in days], [("2026-12-22", True), ("2026-12-21", False)])
        with mock.patch.object(expiry, "now_ms", lambda: at(15, 40)):      # today's last minutes may not be published yet
            self.assertEqual([d["day"] for d in replay.available(BY_SYM["NIFTY"])], ["2026-12-21"])
        for bad in ({"day": "2026-12-23"}, {"day": "2026-12-20"}, {"day": None}, {"sym": "NOPE", "day": "2026-12-22"}):
            with self.assertRaises(portfolio.StateError, msg=str(bad)):
                replay.start(self.uid, {"sym": "NIFTY", **bad})

    def test_nothing_later_than_the_clock_is_ever_sent(self):
        d = self.start()
        for by in (0, 45, 200):
            if by:
                d = self.do("advance", by=by)
            now = d["replay"]["now"]
            self.assertEqual(d["replay"]["path"][-1], [now, price(now)])
            self.assertEqual((d["chain"]["spot"], d["chain"]["data_time"], d["chain"]["feed"]), (price(now), now, "model"))
        later = self.do("look", p=d["replay"]["now"] - 2 * MIN)["replay"]["path"]
        self.assertEqual(len(later), 2)                                    # only what is new

    def test_yahoos_extra_bar_with_the_present_price_is_dropped(self):
        s = at(9, 15) // 1000
        chart = {"timestamp": [s, s + 60, s + 10 ** 6], "indicators": {"quote": [{"close": [1.0, None, 99.0]}]}}
        with mock.patch.object(yahoo, "_chart", return_value=chart):
            self.assertEqual(yahoo._bars("X", at(9, 15), at(15, 30), "1m"), [(at(9, 15), 1.0), (at(9, 16), None)])

    def test_the_closing_price_is_part_of_the_day(self):
        s, real = at(9, 15) // 1000, self._real_minutes
        chart = {"timestamp": [s, at(15, 29) // 1000], "indicators": {"quote": [{"close": [1237.4000244140625, 5.0]}]}}
        def only_two_minutes(*_a, interval, **_k):
            if interval == "1m":
                raise ValueError("too old")
            return chart
        with mock.patch.object(yahoo, "_chart", only_two_minutes):
            self.assertEqual(real("X", at(9, 15), at(15, 30)), [(at(9, 17), 1237.4), (at(15, 30), 5.0)])

    def test_no_quotes_are_made_up(self):
        for r in self.start()["chain"]["rows"]:
            for c in "CP":
                self.assertEqual([r[c][k] for k in ("bid", "ask", "ltp", "oi", "volume")], [None] * 5)
                self.assertEqual(r[c]["src"]["mark"], "model")

    def test_a_stop_triggers_at_its_own_minute_and_halts_the_clock(self):
        self.start(when="12:00")                                           # the high of the day: it falls from here
        d = self.order({"K": 24700})
        p = d["state"]["pos"][0]
        json.loads(replay.command(self.uid, desk.levels, {"desk": "IN", "id": p["id"], "sl": round(p["e"] * 0.8, 2)}))
        d = self.do("advance", by=200)
        self.assertEqual([e["kind"] for e in d["events"]], ["stop"])
        self.assertTrue(at(12, 0) < d["replay"]["now"] < at(15, 20) and d["state"]["pos"] == [])
        self.assertEqual(self.do("look")["state"]["journal"][0]["t1"], d["replay"]["now"])

    def test_going_back_keeps_the_old_attempt_and_repeats_exactly(self):
        self.start()
        d = self.order({"K": 24500})
        pid = d["state"]["pos"][0]["id"]
        json.loads(replay.command(self.uid, desk.levels, {"desk": "IN", "id": pid, "trail": 30}))
        d = self.do("advance", by=60)
        before = self.do("look")
        self.assertEqual(before["replay"]["now"], at(11, 0))
        self.assertGreater(before["state"]["pos"][0]["sl"], 0)
        self.do("advance", by=20)
        again = self.do("rewind", t=at(11, 0))                             # the trailing stop has moved every minute since
        self.assertEqual([again["state"][k] for k in ("cash", "pos", "alerts")], [before["state"][k] for k in ("cash", "pos", "alerts")])
        self.assertEqual(again["state"]["equity"], before["state"]["equity"])
        self.assertEqual((again["replay"]["cur"], again["replay"]["tries"][1]["from"], len(again["replay"]["tries"])), (1, [0, at(11, 0)], 2))
        first = self.do("rewind", t=at(10, 0))                             # to the minute of the order: before it was placed
        self.assertEqual((first["state"]["pos"], first["state"]["cash"], first["replay"]["acts"]), ([], 1_000_000, []))
        old = self.do("show", i=0)
        self.assertEqual((old["replay"]["now"], len(old["state"]["pos"])), (at(11, 20), 1))

    def test_holding_on_is_worth_what_the_review_says(self):
        self.start()
        pid = self.order({"K": 24700}, {"K": 24800, "s": -1})["state"]["pos"][0]["id"]
        self.do("advance", by=30)
        replay.command(self.uid, desk.exit_positions, {"desk": "IN", "ids": [pid, pid + 1]})
        self.do("rewind", t=at(10, 15))
        self.do("advance", by=999)
        f = json.loads(replay.finish(self.uid))
        (held,) = f["scores"][0]["held"]                                   # two legs closed together are one trade
        self.assertAlmostEqual(held["held"], f["scores"][1]["result"], places=1)
        self.assertAlmostEqual(held["pl"], f["scores"][0]["result"], places=1)
        self.assertEqual(f["path"][-1][0], at(15, 45))

    def test_a_stop_after_a_gap_fills_at_the_opening_price(self):
        self.start(D1, "15:00")
        p = self.order({"K": 24700, "exp": "2026-12-22"})["state"]["pos"][0]
        self.assertRaises(portfolio.StateError, self.do, "next-day")       # the day is not over
        replay.command(self.uid, desk.levels, {"desk": "IN", "id": p["id"], "sl": round(p["e"] * 0.5, 2)})
        d = self.do("advance", by=999)
        self.assertEqual((d["events"], d["replay"]["over"], d["replay"]["next"]), ([], True, True))
        d = self.do("next-day")
        self.assertEqual((d["replay"]["day"], d["events"][0]["kind"]), ("2026-12-22", "stop"))
        self.assertLess(self.do("look")["state"]["journal"][0]["x"], p["e"] * 0.45)      # far below the stop, as it would have been

    def test_a_position_survives_the_night_into_coarser_bars(self):
        """Sessions older than a month have 5-minute bars: no price is known until 09:20."""
        coarse = lambda tk, a, b: [x for x in minutes(tk, a, b) if (x[0] - a) % (5 * MIN) == 0]
        with mock.patch.object(yahoo, "minutes", coarse):
            self.start(D1, "15:00")
            self.order({"K": 24500, "exp": "2026-12-29"})
            self.do("advance", by=999)
            d = self.do("next-day")
            self.assertEqual((d["replay"]["now"], len(d["state"]["pos"])), (at(9, 20), 1))
            self.do("advance", by=30)
            self.assertEqual(self.do("rewind", t=at(9, 30))["replay"]["now"], at(9, 30))
            self.assertEqual(self.do("rewind", t=at(9, 20))["replay"]["now"], at(9, 20))

    def test_no_trading_after_the_close(self):
        self.start(when="15:44")
        self.do("advance", by=5)
        with self.assertRaisesRegex(portfolio.StateError, "09:15 to 15:45"):
            self.order({"K": 24700, "exp": "2026-12-29"})

    def test_the_real_desk_is_never_touched(self):
        portfolio.current(self.uid, "IN")
        before = stored(self.uid, "IN")
        self.start()
        self.order({"K": 24700})
        self.do("advance", by=999)
        self.assertEqual(stored(self.uid, "IN"), before)
        with self.assertRaisesRegex(portfolio.StateError, "INR desk"):
            replay.command(self.uid, desk.settings, {"desk": "GL", "reset": True})

    def test_a_refused_command_changes_nothing(self):
        self.start()
        a = self.do("look")
        for bad in ({"K": 24713}, {"K": 24700, "lots": 0}, {"K": 24700, "exp": "2026-12-15"}, {"K": 24300, "lots": 1000}):
            self.assertRaises(portfolio.StateError, self.order, bad)
        b = self.do("look")
        self.assertEqual((a["state"], a["replay"]), (b["state"], b["replay"]))

    def test_sessions_belong_to_their_user(self):
        self.start()
        (mine,) = replay.sessions(self.uid)
        other = auth.create_guest()["id"]
        replay.delete(other, mine["id"])
        replay.reopen(other, mine["id"])
        self.assertRaises(portfolio.StateError, replay.act, other, "look", {})
        self.assertEqual(len(replay.sessions(self.uid)), 1)
        replay.reopen(self.uid, None)
        self.assertRaises(portfolio.StateError, self.do, "look")
        replay.reopen(self.uid, mine["id"])
        self.do("look")

    def test_clearing_the_journal_and_going_back(self):
        self.start()
        pid = self.order({"K": 24700})["state"]["pos"][0]["id"]
        replay.command(self.uid, desk.exit_positions, {"desk": "IN", "ids": [pid]})
        self.do("advance", by=5)
        replay.command(self.uid, desk.journal, {"desk": "IN", "clear": True})
        self.do("rewind", t=at(10, 3))
        self.do("advance", by=1)
        self.order({"K": 24700})
        with replay.opened(self.uid) as b:
            self.assertEqual(b.a["st"]["jn"], len(b.a["journal"]))

    def test_starting_is_limited(self):
        for _ in range(40):
            replay.STARTS.hit(str(self.uid))
        self.assertRaisesRegex(portfolio.StateError, "many sessions", self.start)

    def test_attempts_are_limited(self):
        self.start()
        for _ in range(replay.MAX_TRIES - 1):
            self.do("rewind", t=at(10, 0))
        self.assertRaisesRegex(portfolio.StateError, "up to 8", self.do, "rewind", t=at(10, 0))


class Tape(unittest.TestCase):
    def setUp(self):
        db.init()
        tape._last.clear()
        for p in (mock.patch.object(config, "TAPE", True), mock.patch.object(config, "TAPE_DB", Path(tempfile.mkdtemp()) / "tape.db"),
                  mock.patch.object(tape._writer, "submit", lambda fn, *a: fn(*a))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(tape._pool.close)

    rows = {float(k): {"C": {"ltp": 10.5, "bid": 10.0, "ask": 11.0, "iv": 12.0, "oi": 5}, "P": {"ltp": 9.0, "iv": 12.5}} for k in range(24000, 26001, 50)}

    def offer(self, t, sym="NIFTY", spot=25010.0):
        tape.offer(BY_SYM[sym], "2026-12-29", t, spot, self.rows, 65, {"pcr": 1.2}, "NSE via Upstox")

    def count(self):
        with tape._tx() as c:
            return c.execute("SELECT COUNT(*) FROM snaps").fetchone()[0]

    def test_one_snapshot_a_minute_in_market_hours_only(self):
        for t in (at(9, 0), at(16, 0), at(11, 0, dt.date(2026, 12, 25)), None):
            self.offer(t)
        for t in (at(11, 0), at(11, 0) + 5000, at(11, 1), at(15, 45), at(15, 46)):
            self.offer(t)
        self.offer(at(11, 0), "BTC")                                       # trades day and night: only when asked for
        self.assertEqual(self.count(), 3)

    def test_a_recorded_day_replays_the_real_quotes(self):
        for i in range(60):
            self.offer(at(10, 0) + i * MIN, spot=24950.0 + i)
        self.assertEqual(tape.days("NIFTY"), ["2026-12-22"])
        s = tape.at("NIFTY", "2026-12-29", "2026-12-22", at(10, 5) + 10)
        self.assertEqual((s.t, s.spot, s.lot, len(s.rows), s.rows[25000.0]["C"]["ask"], s.rows[25000.0]["P"].get("bid")), (at(10, 5), 24955.0, 65, 41, 11.0, None))
        self.assertIsNone(tape.at("NIFTY", "2026-12-29", "2026-12-22", at(9, 59)))
        with mock.patch.object(yahoo, "closes_before", return_value=[24990.0]), mock.patch.object(nse, "lot_sizes", dict):
            day = replay.Day(BY_SYM["NIFTY"], D2, "recorded")
        ch = day.chain(None, at(10, 30))
        row = next(r for r in ch["rows"] if r["k"] == 25000)
        self.assertEqual((ch["feed"], ch["spot"], ch["oi"], row["C"]["bid"], row["C"]["src"]["mark"], row["P"]["ask"]), ("recorded", 24980.0, {"pcr": 1.2}, 10.0, "mid", None))
        self.assertEqual(next(r for r in ch["rows"] if r["k"] == 25600)["C"]["src"]["iv"], "price")      # as in the live chain, not what the exchange said
        late = day.chain(None, at(11, 30))                                 # the server was off after 10:59
        self.assertEqual((late["feed"], late["stale"]), ("stale", True))
        leg = {"u": "NIFTY", "K": 25000.0, "c": "C", "exp": "2026-12-29", "expTs": expiry.nse_ts(dt.date(2026, 12, 29))}
        self.assertEqual((day.prices(at(10, 30), [leg]).quote(leg).ask, day.prices(at(11, 30), [leg]).quote(leg)), (11.0, None))
        self.assertRaises(market.NoData, day.chain, None, at(9, 50))

    def test_old_days_are_removed(self):
        self.offer(at(10, 0))
        with mock.patch.object(config, "TAPE_DAYS", 36500):
            self.assertEqual(tape.purge(), 0)
        with tape._tx() as c:
            c.execute("UPDATE snaps SET day='2020-01-01'")
        self.assertEqual((tape.purge(), self.count()), (1, 0))


if __name__ == "__main__":
    unittest.main()
