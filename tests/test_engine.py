"""Offline tests for charges, server-side stops, limit orders and alerts, and desk syncing.
Run:  py -m unittest discover -s tests -v
"""
import asyncio
import datetime as dt
import gzip
import json
import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import put, stored  # first: sets up the test database

from app import assets, auth, bs, costs, db, desk, engine, expiry, gamma, market, net, portfolio, shared  # noqa: E402
from app.instruments import BY_SYM  # noqa: E402
from app.providers import crypto, nse, yahoo  # noqa: E402
from tests.test_hardening import HOST, call, post  # noqa: E402

CASES = json.loads((Path(__file__).parent / "costs.json").read_text(encoding="utf-8"))
EXP = "2030-01-01"
OPEN = int(dt.datetime(2026, 12, 22, 11, 0, tzinfo=expiry.IST).timestamp() * 1000)     # a Tuesday, in market hours
CLOSED = int(dt.datetime(2026, 12, 22, 20, 0, tzinfo=expiry.IST).timestamp() * 1000)


def cell(mark, bid=None, ask=None, iv=20.0):
    return {"mark": mark, "bid": bid, "ask": ask, "iv": iv}


def chain(sym="SOL", spot=100.0, call_=None, put=None, K=100.0, live=True, stale=False, data_time=None, exp=EXP, atm_iv=50.0):
    return {"sym": sym, "spot": spot, "live": live, "stale": stale, "data_time": data_time, "expiry": exp, "atm_iv": atm_iv,
            "rows": [{"k": K, "C": call_ or cell(10, 9, 11), "P": put or cell(10, 9, 11)}]}


def pos(**kw):
    return {"id": 1, "u": "SOL", "K": 100.0, "c": "C", "q": 1.0, "e": 10.0, "t": 5, "sl": None, "tp": None, "exp": EXP,
            "expLabel": "1 Jan", "expTs": expiry.code_to_ts(EXP, "GL"), **kw}


def order(**kw):
    p = pos(**kw)
    for k in ("e", "sl", "tp"):
        p.pop(k)
    return {"targetPx": 10.0, "type": "LIMIT", **p}


class Costs(unittest.TestCase):
    def test_orders(self):
        for c in CASES["orders"]:
            fee = costs.order_fee(c["desk"], c["sym"], c["c"], c["q"], c["px"], c["spot"], c["maker"])
            self.assertAlmostEqual(fee, c["fee"], places=5, msg=str(c))

    def test_margin_matches_the_browser(self):
        for c in CASES["margins"]:
            legs = [{"u": "SOL", "c": x, "K": K, "q": q, "e": e} for x, K, q, e in c["legs"]]
            self.assertAlmostEqual(engine.margin(legs, {"SOL": c["spot"]}, {"SOL": c.get("perp")}), c["margin"], msg=str(c))

    def test_expiry(self):
        self.assertAlmostEqual(costs.expiry_fee("IN", "NIFTY", 65, 100, 25100), 23.6 + 9.75)      # buyer: STT on intrinsic
        self.assertAlmostEqual(costs.expiry_fee("IN", "NIFTY", -65, 100, 25100), 23.6)            # seller: brokerage only
        self.assertAlmostEqual(costs.expiry_fee("IN", "NIFTY", 65, 0, 25000), 23.6)               # worthless: still brokerage
        self.assertAlmostEqual(costs.expiry_fee("GL", "BTC", 0.3, 1050, 46000, "2027-01-01"), 2.07)   # Bybit's own example
        self.assertEqual(costs.expiry_fee("GL", "BTC", 0.3, 1050, 46000, "2026-12-23"), 0)        # daily option
        self.assertEqual(costs.expiry_fee("GL", "BTC", 0.3, 0, 46000, "2027-01-01"), 0)
        self.assertAlmostEqual(costs.expiry_fee("GL", "SOL", 1, 0.01, 57, "2027-01-01"), 0.00125)  # capped

    def test_settlement_includes_charges_unless_switched_off(self):
        ts = expiry.code_to_ts("2026-12-15", "IN")
        p = {"id": 1, "u": "NIFTY", "K": 25000.0, "c": "C", "q": 65.0, "e": 50.0, "exp": "2026-12-15", "fee": 25.0, "s0": 24900.0, "iv0": 12.0, "g": 1}
        for on, fee in ((True, 33.35), (False, 0.0)):
            st = {**portfolio.fresh_state("IN"), "pos": [dict(p)], "costs": on}
            cash = st["cash"]
            st, ev = portfolio.settle("IN", st, now=ts + 1, price=lambda *_: (25100.0, "test"))
            j = st["journal"][0]
            self.assertAlmostEqual(st["cash"], cash + 6500 - fee)
            self.assertAlmostEqual(j["pl"], 50 * 65 - 25 - fee)
            self.assertAlmostEqual(j["fee"], 25 + fee)
            self.assertEqual((j["s0"], j["s1"], j["iv0"], j["g"], len(ev)), (24900.0, 25100.0, 12.0, 1, 1))

    def test_a_trade_remembers_where_the_options_saw_the_underlying(self):
        st = {**portfolio.fresh_state("IN"), "pos": [{"id": 1, "u": "NIFTY", "K": 25000.0, "c": "C", "q": 65.0, "e": 50.0, "exp": "2026-12-15", "s0": 24900.0, "f0": 24880.0, "iv0": 12.0}]}
        j = engine.close("IN", st, st["pos"][0], engine.Quote(60.0, 59.0, 61.0, 13.0, 24950.0, 24940.0), "manual", "", 1)
        self.assertEqual((j["s0"], j["f0"], j["iv0"], j["s1"], j["f1"], j["iv1"]), (24900.0, 24880.0, 12.0, 24950.0, 24940.0, 13.0))
        kept = portfolio._journal_entry(j, "IN")
        self.assertEqual((kept["f0"], kept["f1"]), (24880.0, 24940.0))


class Engine(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.tx() as c:
            c.execute("DELETE FROM portfolios")
        for lim in auth.LIMITS.values():
            lim.clear()

    def desk(self, dk="GL", **kw):
        uid = auth.create_guest()["id"]
        return uid, put(uid, dk, **kw)

    def run_with(self, ch, now=OPEN, perp=None):
        with mock.patch.object(market, "get_chain", side_effect=ch if callable(ch) else lambda *_a, **_k: ch) as g, \
             mock.patch.object(market, "perp_info", return_value=perp):
            return engine.run_once(now), g

    def test_stops_and_targets_close_at_the_bid_or_ask(self):
        cases = [  # position, quote, exit kind, exit price
            (pos(sl=9.0), cell(8.5, 8.0, 9.0), "stop", 8.0),
            (pos(tp=12.0), cell(12.0, 11.5, 12.5), "target", 11.5),
            (pos(q=-1.0, sl=12.0), cell(12.5, 12.0, 13.0), "stop", 13.0),
            (pos(q=-1.0, tp=5.0), cell(5.0, 4.5, 5.5), "target", 5.5),
        ]
        for p, q, kind, x in cases:
            uid, st = self.desk(pos=[p])
            self.assertEqual(self.run_with(chain(call_=q))[0], 1, kind)
            now = stored(uid, "GL")
            j, fee = now["journal"][0], costs.order_fee("GL", "SOL", "C", -p["q"], x, 100.0)
            self.assertEqual((now["pos"], j["kind"], j["x"], j["s1"], now["rev"]), ([], kind, x, 100.0, st["rev"] + 1))
            self.assertAlmostEqual(j["pl"], (x - 10) * p["q"] - fee)
            self.assertAlmostEqual(now["cash"], st["cash"] + p["q"] * x - fee)
            self.assertEqual((now["notices"][-1]["kind"], now["notices"][-1]["ref"]), (kind, 1))

    def test_nothing_happens_before_the_level(self):
        uid, st = self.desk(pos=[pos(sl=9.0, tp=12.0)], pendingOrders=[order(id=2, targetPx=8.0)])
        self.assertEqual(self.run_with(chain())[0], 0)
        self.assertEqual(stored(uid, "GL"), st)

    def test_unquoted_exit_pays_slippage(self):
        uid, _ = self.desk(pos=[pos(sl=9.0)])
        self.run_with(chain(call_=cell(8.0)))
        self.assertAlmostEqual(stored(uid, "GL")["journal"][0]["x"], 8.0 * 0.995)

    def test_no_charges_when_switched_off(self):
        uid, st = self.desk(pos=[pos(sl=9.0)], costs=False)
        self.run_with(chain(call_=cell(8.0)))
        now = stored(uid, "GL")
        self.assertEqual((now["journal"][0]["pl"], now["journal"][0]["fee"], now["cash"]), (-2.0, 0, st["cash"] + 8))

    def test_doubtful_prices_never_trigger(self):
        hit = cell(1, 1, 1)
        old = OPEN - 20 * 60_000
        gl = [chain(call_=hit, stale=True), chain(call_=hit, live=False), chain(call_=hit, exp="2030-01-08"), chain(call_=hit, K=90.0)]
        for ch in gl:
            uid, st = self.desk(pos=[pos(sl=9.0)])
            self.assertEqual(self.run_with(ch)[0], 0)
            self.assertEqual(len(stored(uid, "GL")["pos"]), 1)
        with db.tx() as c:
            c.execute("DELETE FROM portfolios")
        p = pos(u="NIFTY", sl=9.0, expTs=expiry.code_to_ts(EXP, "IN"))
        self.desk("IN", pos=[p])
        for ch, now in ((chain("NIFTY", call_=hit, data_time=old), OPEN), (chain("NIFTY", call_=hit, data_time=CLOSED), CLOSED)):
            self.assertEqual(self.run_with(ch, now)[0], 0)
        self.assertEqual(self.run_with(chain("NIFTY", call_=hit, data_time=OPEN))[0], 1)

    def test_a_failing_feed_does_not_stop_other_desks(self):
        self.desk(pos=[pos(u="BTC", sl=9.0)])
        uid, _ = self.desk(pos=[pos(sl=9.0)])

        def ch(inst, *_a, **_k):
            if inst.sym == "BTC":
                raise RuntimeError("down")
            return chain(call_=cell(1, 1, 1))
        self.assertEqual(self.run_with(ch)[0], 1)
        self.assertEqual(stored(uid, "GL")["pos"], [])

    def test_each_contract_is_priced_once_for_all_desks(self):
        for _ in range(5):
            self.desk(pos=[pos(sl=1.0), pos(id=2, K=105.0, sl=1.0)])
        _, g = self.run_with(chain())
        self.assertEqual(g.call_count, 1)
        self.assertEqual(g.call_args.kwargs["extra"], {100.0, 105.0})

    def test_perpetual_stop(self):
        uid, st = self.desk(pos=[pos(c="F", K=0, exp="perpetual", e=57.0, q=2.0, lev=10, sl=55.0)])
        self.run_with(chain(), perp={"mark": 54.0, "stale": True})
        self.assertEqual(len(stored(uid, "GL")["pos"]), 1)
        self.run_with(chain(), perp={"mark": 54.0, "stale": False})
        now, fee = stored(uid, "GL"), 2 * 54 * 0.00055
        self.assertAlmostEqual(now["cash"], st["cash"] - 6 - fee)

    def test_limit_orders(self):
        uid, st = self.desk(pendingOrders=[order(id=7, targetPx=11.0, g=7, pop=0.4), order(id=8, q=-1.0, targetPx=9.5)])
        self.assertEqual(self.run_with(chain())[0], 1)           # ask 11 reaches the buy; bid 9 does not reach the sell
        now = stored(uid, "GL")
        p, fee = now["pos"][0], costs.order_fee("GL", "SOL", "C", 1, 11.0, 100.0, maker=True)
        self.assertEqual((p["id"], p["e"], p["fill"], p["g"], p["pop"], p["s0"], p["iv0"]), (7, 11.0, "limit", 7, 0.4, 100.0, 20.0))
        self.assertAlmostEqual(now["cash"], st["cash"] - 11 - fee)
        self.assertEqual([o["id"] for o in now["pendingOrders"]], [8])
        self.assertEqual(now["notices"][-1]["kind"], "filled")

    def test_unaffordable_limit_order_is_cancelled(self):
        uid, st = self.desk(cash=5.0, pendingOrders=[order(targetPx=11.0)])
        self.run_with(chain())
        now = stored(uid, "GL")
        self.assertEqual((now["pos"], now["pendingOrders"], now["cash"], now["notices"][-1]["kind"]), ([], [], 5.0, "rejected"))

    def test_alerts_fire_once(self):
        al = [{"id": 1, "kind": "spot", "u": "SOL", "op": "ge", "level": 99, "t": 1}, {"id": 2, "kind": "spot", "u": "SOL", "op": "le", "level": 90, "t": 1},
              {"id": 3, "kind": "iv", "u": "SOL", "op": "le", "level": 55, "t": 1}, {"id": 4, "kind": "upl", "op": "le", "level": -1, "t": 1}]
        uid, _ = self.desk(alerts=al, pos=[pos(e=12.0, fee=0.5)])
        self.assertEqual(self.run_with(chain())[0], 3)
        now = stored(uid, "GL")
        self.assertEqual([a["id"] for a in now["alerts"]], [2])
        self.assertIn("-$2.50", now["notices"][-1]["text"])
        ts = [n["ts"] for n in now["notices"]]
        self.assertEqual(len(set(ts)), 3)                    # strictly rising, so the browser misses none
        self.assertEqual(self.run_with(chain())[0], 0)

    def test_expired_contracts_are_left_to_settlement(self):
        code = (dt.date.today() - dt.timedelta(days=2)).isoformat()
        p = pos(sl=9.0, exp=code)
        w = engine.watch({"pos": [dict(p, expTs=expiry.code_to_ts(code, "GL"))], "pendingOrders": [], "alerts": []})
        self.assertEqual(engine.fetch([("GL", w)], expiry.now_ms()).chains, {})

    def test_two_passes_at_once_act_once(self):
        uid, _ = self.desk(pos=[pos(sl=9.0)])
        ch = chain(call_=cell(8, 8, 9))
        with mock.patch.object(market, "get_chain", return_value=ch), mock.patch.object(market, "perp_info", return_value=None):
            ts = [threading.Thread(target=engine.run_once, args=(OPEN,)) for _ in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual(len(stored(uid, "GL")["journal"]), 1)

    def test_only_armed_desks_are_watched(self):
        self.desk(pos=[pos()])
        self.assertEqual(engine._watched(), [])
        uid, _ = self.desk(pos=[pos(), pos(id=2, sl=1.0)])
        ((who, _, w),) = engine._watched()
        self.assertEqual((who, len(w["pos"])), (uid, 1))
        self.assertIs(engine._watched()[0][2], w)            # an unchanged desk is not parsed again
        portfolio.update(uid, "GL", lambda st: st["pos"].pop(0) and st["pos"][0].update(sl=2.0) or [1])
        self.assertEqual(engine._watched()[0][2]["pos"][0]["sl"], 2.0)

    def test_bad_alerts_are_refused(self):
        ok = {"id": 1, "kind": "spot", "u": "SOL", "op": "ge", "level": 5, "t": 1}
        for kw in ({"kind": "x"}, {"op": "eq"}, {"level": 0}, {"level": float("nan")}, {"u": "NIFTY"}, {"u": None}, {"id": "<b>"}):
            with self.assertRaises(portfolio.StateError, msg=str(kw)):
                portfolio.validate("GL", {**portfolio.fresh_state("GL"), "alerts": [{**ok, **kw}]})
        for kw in ({"fee": -1}, {"pop": 2}, {"s0": "x"}, {"iv0": float("inf")}):
            with self.assertRaises(portfolio.StateError, msg=str(kw)):
                portfolio.validate("GL", {**portfolio.fresh_state("GL"), "pos": [pos(**kw)]})


class Sync(unittest.TestCase):
    def setUp(self):
        db.init()
        for lim in auth.LIMITS.values():
            lim.clear()
        _, h, _ = post("/api/auth/guest", {})
        self.cookie = {"cookie": h["set-cookie"].split(";")[0]}
        self.get("/api/portfolio")

    def get(self, path, query=""):
        s, _, b = call("GET", path, {**HOST, **self.cookie}, query=query)
        return s, json.loads(b)

    def desk(self, **body):
        s, _, d = post("/api/desk", {"desk": "GL", **body}, headers=self.cookie)
        self.assertEqual(s, 200, d)
        return d

    def test_sync_returns_only_what_changed(self):
        self.assertEqual(self.get("/api/sync", "IN=0&GL=0")[1]["portfolios"], {})
        self.desk(start=500)
        s, d = self.get("/api/sync", "IN=0&GL=0")
        self.assertEqual((s, list(d["portfolios"]), d["portfolios"]["GL"]["start"]), (200, ["GL"], 500))
        self.assertEqual(self.get("/api/sync", f"IN=0&GL={d['portfolios']['GL']['rev']}")[1]["portfolios"], {})
        self.assertEqual(call("GET", "/api/sync", HOST)[0], 401)

    def test_history_is_sent_only_as_far_as_needed(self):
        j = lambda i: {"id": i, "u": "SOL", "c": "F", "K": 0, "q": 1, "e": 1, "x": 2, "pl": 1, "t0": 1, "t1": i}
        uid = auth.create_guest()["id"]
        put(uid, "GL", journal=[j(1), j(2)], equity=[{"t": 5, "eq": 1}])
        book = desk.Live(uid)
        view = lambda have="", edits=None: json.loads(desk.view(book, "GL", book.state("GL"), have, edits))
        full = view()
        self.assertEqual((len(full["journal"]), full["h"], "append" in full), (2, "0.2.0.5", False))
        self.assertEqual(set(full) & set(desk.PRIVATE), {"journal", "equity"})
        portfolio.update(uid, "GL", lambda st: st["journal"].append(j(3)) or [1])
        part = view(full["h"])
        self.assertEqual(([x["id"] for x in part["append"]["journal"]], "journal" in part, "equity" in part), ([3], False, False))
        self.assertNotIn("append", view(part["h"]))
        for junk in ("", "x", "1.2.3", "0.-5.0.0", "0.99.0.99", "9" * 60, "1.3.0.5"):
            self.assertEqual(len(view(junk)["journal"]), 3, junk)

    def test_editing_a_note_does_not_send_the_journal_again(self):
        uid = auth.create_guest()["id"]
        j = lambda i: {"id": i, "u": "SOL", "c": "F", "K": 0, "q": 1, "e": 1, "x": 2, "pl": 1, "t0": 1, "t1": i}
        put(uid, "GL", journal=[j(1), j(2)])
        book = desk.Live(uid)
        h = json.loads(desk.view(book, "GL", book.state("GL")))["h"]
        note = lambda have, text: json.loads(desk.journal(book, {"desk": "GL", "id": 2, "t1": 2, "note": text, "h": have}))["state"]
        st = note(h, "plan")
        self.assertEqual((st["edit"][0][0], st["edit"][0][1]["note"], "journal" in st, "append" in st), (2, "plan", False, False))
        old = note(h, "again")                              # this browser is behind by an edit: it gets everything
        self.assertEqual(([x.get("note") for x in old["journal"]], "edit" in old), ([None, "again"], False))
        self.assertEqual([x.get("note") for x in stored(uid, "GL")["journal"]], [None, "again"])


class Gamma(unittest.TestCase):
    CODE = "2030-01-01"

    def rows(self, calls, puts):
        return {float(k): {"C": {"iv": 20.0, "oi": calls.get(k, 0)}, "P": {"iv": 22.0, "oi": puts.get(k, 0)}} for k in range(90, 111)}

    def exposure(self, calls, puts, spot=100.0, seen=None):
        with mock.patch.object(gamma, "_quotes", return_value=(spot, self.rows(calls, puts), 5, "NSE", seen)), mock.patch.object(market, "_lot", return_value=10), \
             mock.patch.object(expiry, "now_ms", return_value=expiry.nse_ts(dt.date(2029, 12, 1))):
            return gamma.exposure(BY_SYM["NIFTY"], self.CODE)

    def test_exposure_matches_black_scholes(self):
        d = self.exposure({105: 7, 100: 1, 98: 1}, {})
        T = bs.years_to(expiry.nse_ts(dt.date(2030, 1, 1)), expiry.nse_ts(dt.date(2029, 12, 1)))
        want = bs.greeks(100, 105, T, .20, "C")["gamma"] * 7 * 10 * 100 * 100 * .01
        self.assertAlmostEqual(next(x["c"] for x in d["strikes"] if x["k"] == 105), want, places=1)
        self.assertEqual((d["call_wall"], d["put_wall"], d["flip"], d["net"] > 0), (105, None, None, True))

    def test_the_sign_changes_at_the_flip_level(self):
        calls, puts = {104: 100, 105: 100, 100: 1}, {96: 100, 95: 100}
        f = self.exposure(calls, puts)["flip"]
        self.assertTrue(98 < f < 102)
        self.assertTrue(self.exposure(calls, puts, f - .5)["net"] < 0 < self.exposure(calls, puts, f + .5)["net"])
        self.assertGreater(self.exposure(calls, puts)["skew"]["gap"], 0)

    def test_levels_are_those_of_the_index_wherever_the_options_see_it(self):
        calls, puts = {104: 100, 105: 100, 100: 1}, {96: 100, 95: 100}
        a, b = self.exposure(calls, puts), self.exposure(calls, puts, seen=101.0)
        self.assertAlmostEqual(b["flip"], a["flip"] / 1.01, delta=.05)      # the options get there while the index is still 1% lower
        self.assertEqual([x["k"] for x in b["strikes"]], [x["k"] for x in a["strikes"]])
        self.assertEqual(b["smile"], a["smile"])

    def test_what_cannot_be_known_is_said(self):
        shared.GAMMA.clear()
        get = lambda q: call("GET", "/api/gamma", query=q)
        self.assertEqual([get(q)[0] for q in ("sym=NIFTY", "sym=NOPE&expiry=2030-01-01", "sym=NIFTY&expiry=2030-99-99", "sym=NIFTY&expiry=junk")], [422, 404, 422, 422])
        s, _, b = get("sym=XAUUSD&expiry=2030-01-04")
        self.assertEqual((s, b"unknown" in b), (503, True))
        with mock.patch.object(nse, "chain", side_effect=net.UpstreamError("down")):
            self.assertEqual(get("sym=NIFTY&expiry=2030-01-01")[0], 503)
        with self.assertRaises(market.NoData):
            self.exposure({100: 1}, {})


class HeldStrikes(unittest.TestCase):
    def test_far_strikes_use_the_exchange_quote(self):
        quotes = {float(k): {"C": {"mark": 1.5, "oi": 1}, "P": {"mark": 1.5}} for k in range(50, 151)}
        exps = expiry.build_expiries([dt.date(2030, 1, 1)], "GL")
        a = market._assemble(BY_SYM["SOL"], 100.0, exps, exps[0], quotes, 0.2, 1, 5)
        b = market._assemble(BY_SYM["SOL"], 100.0, exps, exps[0], quotes, 0.2, 1, 5, extra=(140.0, 999.0))
        self.assertEqual([r["k"] for r in b["rows"]], [r["k"] for r in a["rows"]] + [140.0])     # 999 is not listed
        self.assertEqual((b["rows"][-1]["C"]["src"]["mark"], a["atm_iv"]), ("exchange", b["atm_iv"]))

    def test_strike_list_is_parsed_safely(self):
        import server
        self.assertEqual(server._strikes("100,57.5,x,-1,nan,inf,,1e99"), (57.5, 100.0))


class Audit(unittest.TestCase):
    """Regression tests for the December 2026 code audit."""

    def setUp(self):
        db.init()
        market._retry.clear()

    def test_no_trade_is_ever_dropped(self):
        """History used to be cut off at 5,000 trades."""
        uid, n = auth.create_guest()["id"], 5005
        j = lambda i: {"id": i, "u": "SOL", "c": "F", "K": 0, "q": 1, "e": 1, "x": 2, "pl": i, "t0": 1, "t1": i}
        put(uid, "GL", journal=[j(i) for i in range(1, n + 1)])
        portfolio.update(uid, "GL", lambda st: st["journal"].append(j(n + 1)) or [1])
        kept = stored(uid, "GL")
        self.assertEqual((len(kept["journal"]), kept["jn"], [x["id"] for x in kept["journal"][-2:]]), (n + 1, n + 1, [n, n + 1]))
        self.assertEqual(db.closed_since(uid, "GL", n), n + n + 1)

    def test_long_equity_history_is_thinned_not_cut(self):
        uid = auth.create_guest()["id"]
        put(uid, "GL", equity=[{"t": i, "eq": i} for i in range(1, 12)])

        def add(st):
            portfolio.thin_equity(st)
            st["equity"].append({"t": 99, "eq": 99.0, "real": 0.0, "upl": 0.0})
            return [1]
        st, _ = portfolio.update(uid, "GL", add)
        kept = [e["t"] for e in stored(uid, "GL")["equity"]]
        self.assertEqual(kept, [1, 3, 5, 6, 7, 8, 9, 10, 11, 99])
        self.assertEqual((st["en"], st["et"], st["ev"]), (len(kept), 99, 1))

    def test_equity_points_skip_a_desk_that_changed_meanwhile(self):
        a, b = auth.create_guest()["id"], auth.create_guest()["id"]
        for u in (a, b):
            put(u, "GL")
        rev = stored(a, "GL")["rev"]
        portfolio.update(b, "GL", lambda st: [1])
        db.add_equity([(a, "GL", rev, 50, 1.25, 0.5, -0.25), (b, "GL", rev, 50, 1.0, 0.0, 0.0)])
        self.assertEqual(stored(a, "GL")["equity"], [{"t": 50, "eq": 1.25, "real": 0.5, "upl": -0.25}])
        self.assertEqual((stored(a, "GL")["rev"], stored(a, "GL")["en"], stored(a, "GL")["et"]), (rev + 1, 1, 50))
        self.assertEqual((stored(b, "GL")["equity"], stored(b, "GL")["en"]), ([], 0))

    def test_nan_prices_never_get_through(self):
        inst = BY_SYM["SOL"]
        self.assertEqual([crypto._f(x) for x in ("nan", "inf", "-", None, "1.5")], [None, None, None, None, 1.5])
        srcs = lambda *_: iter([("bad", lambda: {"price": float("nan")}), ("inf", lambda: {"price": float("inf")}), ("ok", lambda: {"price": 57.0})])
        with mock.patch.object(market, "_spot_sources", srcs):
            self.assertEqual(market.get_spot(inst)["price"], 57.0)
        with mock.patch.object(market, "_spot_sources", lambda *_: iter([])), \
             mock.patch.object(db, "get_last_price", return_value={"price": float("nan"), "source": "x", "ts": 1}):
            self.assertRaises(market.NoData, market.get_spot, inst)

    def test_settlement_waits_for_the_real_price(self):
        inst, ts = BY_SYM["SOL"], expiry.now_ms() - 60_000
        with mock.patch.object(crypto, "index_price_at", return_value=None) as src, \
             mock.patch.object(market, "get_spot", return_value={"price": 99.0, "source": "live"}) as spot:
            self.assertIsNone(market.settlement_price(inst, ts))       # a minute after expiry: never today's price
            self.assertIsNone(market.settlement_price(inst, ts))
            self.assertEqual((src.call_count, spot.call_count), (1, 0))      # and not asked again at once
            market._retry.clear()
            src.return_value = 57.5
            self.assertEqual(market.settlement_price(inst, ts), (57.5, "Bybit index at expiry"))
            old = ts - 7 * 3600_000
            src.return_value = None
            self.assertIn("spot when settled", market.settlement_price(inst, old)[1])

    def test_yahoo_uses_only_bars_finished_by_expiry(self):
        now = int(time.time())
        chart = lambda rows: {"timestamp": [t for t, _ in rows], "indicators": {"quote": [{"close": [c for _, c in rows]}]}}

        def at(ts, rows, **kw):
            with mock.patch.object(yahoo, "_chart", return_value=chart(rows)):
                return yahoo.price_at("X", ts * 1000, **kw)
        ts = now - 7200
        self.assertEqual(at(ts, [(ts - 120, 1.0), (ts - 60, 2.0), (ts, 3.0)]), 2.0)       # the bar starting at expiry is too late
        ts = now - 120
        self.assertIsNone(at(ts, [(ts - 900, 1.0)]))                                      # final minutes not published yet
        ts = now - 90 * 86400
        self.assertEqual(at(ts, [(ts - 100_000, 1.0), (ts - 30_000, 2.0)]), 1.0)          # gold: that day had not ended
        self.assertEqual(at(ts, [(ts - 100_000, 1.0), (ts - 22_500, 2.0)], day_length=yahoo.NSE_DAY), 2.0)

    def test_sensex_model_prices_stand_in_only_without_a_feed(self):
        px, ch = engine.Prices(OPEN), chain("SENSEX", live=False, data_time=OPEN)
        for on, ok in ((False, True), (True, False)):
            with mock.patch.object(engine.brokers, "enabled", return_value=[1] if on else []):
                self.assertEqual(px.usable(BY_SYM["SENSEX"], ch), ok)
        self.assertFalse(px.usable(BY_SYM["NIFTY"], chain("NIFTY", live=False, data_time=OPEN)))

    def test_a_slow_nse_answer_does_not_block_others(self):
        gate, started = threading.Event(), threading.Event()

        def slow(_url, **kw):
            r = mock.Mock(status_code=200)
            if kw["params"]["s"] == "slow":
                started.set()
                gate.wait(5)
            r.json.return_value = kw["params"]["s"]
            return r
        with mock.patch.object(net, "get", slow), mock.patch.object(nse, "_new_session", return_value=mock.Mock(cookies={})), \
             mock.patch.object(nse, "_sess", None), mock.patch.object(nse, "MIN_GAP", 0), mock.patch.object(nse.config, "DISABLE_NSE", False):
            t = threading.Thread(target=nse._api, args=("x", {"s": "slow"}))
            t.start()
            self.assertTrue(started.wait(5))
            self.assertEqual(nse._api("x", {"s": "fast"}), "fast")
            gate.set()
            t.join(5)

    def test_settings(self):
        from app import config
        for raw, v in (("5 # note", "5"), ("5\t# note", "5"), ("# note", ""), ('"a # b" # c', "a # b"), ("a#b", "a#b"), ("'x'", "x"), ("", "")):
            self.assertEqual(config._env_value(raw), v, raw)
        for bad in ("abc", "nan", "0", "-1", "1e99"):
            with mock.patch.dict(os.environ, {"T_X": bad}), self.assertRaises(SystemExit, msg=bad):
                config.env_num("T_X", 5, 1, 100)
        with mock.patch.dict(os.environ, {"T_X": " 7 "}):
            self.assertEqual(config.env_num("T_X", 5, 1, 100), 7)

    def test_expired_sessions_are_removed(self):
        uid = auth.create_guest()["id"]
        with db.tx() as c:
            c.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES ('old',?,1,2)", (uid,))
        self.assertGreaterEqual(db.purge_sessions(), 1)


class Speed(unittest.TestCase):
    def test_max_pain_matches_the_definition(self):
        import random
        rnd = random.Random(7)
        for _ in range(60):
            ks = rnd.sample(range(50, 200), rnd.randint(1, 40))
            q = {float(k): {cp: {"oi": rnd.choice([0, rnd.randint(1, 999)])} for cp in "CP" if rnd.random() < .8} for k in ks}
            s = market.oi_summary(q)
            if not s:
                continue
            oi = lambda k, cp: (q[k].get(cp) or {}).get("oi", 0)
            pay = lambda x: sum(oi(k, "C") * max(0, x - k) + oi(k, "P") * max(0, k - x) for k in q)
            listed = [k for k in q if q[k]]
            self.assertAlmostEqual(pay(s["max_pain"]), min(pay(k) for k in listed))

    @staticmethod
    def _age(cache, key, seconds):
        slot = cache._slots[key]
        slot.hit = (slot.hit[0] - seconds, slot.hit[1])

    def test_expired_cache_is_served_at_once_and_refreshed_behind(self):
        c, gate, n = net.TTLCache(), threading.Event(), []

        def fn():
            n.append(1)
            if len(n) > 1:
                gate.wait(5)
            return len(n)
        self.assertEqual(c.fetch("k", 10, fn).value, 1)
        self._age(c, "k", 12)                                   # 12 s old: just expired
        hits = [c.fetch("k", 10, fn) for _ in range(5)]         # does not wait for the slow refresh
        self.assertEqual([(h.value, h.stale) for h in hits], [(1, False)] * 5)
        gate.set()
        c._slots["k"].job.result(5)
        self.assertEqual((len(n), c.fetch("k", 10, fn).value), (2, 2))
        self._age(c, "k", 30)                                   # long expired: waits for a real answer
        self.assertEqual(c.fetch("k", 10, fn).value, 3)

    def test_a_slow_exchange_shows_the_last_value_marked_stale(self):
        c, gate, n = net.TTLCache(), threading.Event(), []
        c.PATIENCE = 0.05

        def slow():
            n.append(1)
            gate.wait(5)
            return 2
        c.fetch("k", 1, lambda: 1)
        self._age(c, "k", 60)
        self.assertTrue(c.waits("k", 1))
        hits = [c.fetch("k", 1, slow) for _ in range(3)]
        self.assertEqual(([(h.value, h.stale) for h in hits], len(n)), ([(1, True)] * 3, 1))      # one call upstream, not three
        gate.set()
        c._slots["k"].job.result(5)
        self.assertEqual(c.fetch("k", 1, slow)[:2], (2, False))
        self._age(c, "k", 60)
        self.assertEqual(c.fetch("k", 1, mock.Mock(side_effect=RuntimeError("down")))[:2], (2, True))
        self._age(c, "k", 2000)                                 # too old to show
        self.assertRaises(RuntimeError, c.fetch, "k", 1, mock.Mock(side_effect=RuntimeError("down")))

    def test_the_cache_forgets_what_nobody_looks_at(self):
        c = net.TTLCache()
        for k in ("old", "recent"):
            c.fetch(k, 1, lambda: 1, stale_ttl=100)
        self._age(c, "old", 101)
        self._age(c, "recent", 50)
        c._swept -= 61
        c.fetch("new", 1, lambda: 1)
        self.assertEqual(sorted(c._slots), ["new", "recent"])

    def test_connections_are_shared_and_remember_no_cookies(self):
        self.assertTrue(net._session.cookies._policy.is_not_allowed("www.nseindia.com"))
        calls = []

        def flaky(_url, **_k):
            calls.append(1)
            if len(calls) == 1:
                raise net.requests.ConnectionError("('Connection aborted.', RemoteDisconnected('closed'))")
            return "ok"
        with mock.patch.object(net._session, "get", flaky):
            self.assertEqual((net.get("https://x"), len(calls)), ("ok", 2))
        with mock.patch.object(net._session, "get", side_effect=net.requests.ConnectTimeout("slow")) as g:
            self.assertRaises(net.requests.ConnectTimeout, net.get, "https://x")
            self.assertEqual(g.call_count, 1)                   # a time-out is not tried twice

    def test_a_new_stock_needs_one_request_not_two(self):
        day = expiry.last_weekday(2030, 1, 1)
        rows = {float(k): {"C": {"ltp": 5, "iv": 20}, "P": {"ltp": 5, "iv": 20}} for k in range(90, 111)}
        net.CACHE._slots.pop(("nse_ci", "TCS"), None)
        asked = []

        def chain_(sym, _kind, day_, _ttl):
            asked.append((sym, day_))
            if day_ != day:
                raise net.UpstreamError("empty")
            return {"spot": 100.0, "rows": rows, "as_of": 1, "fetched": 1, "stale": False}
        info = lambda sym, stock=False: {"expiries": [day], "strikes": []}
        with mock.patch.object(nse, "chain", chain_), mock.patch.object(nse, "contract_info", side_effect=info) as ci, \
             mock.patch.object(nse, "lot_sizes", return_value={}), mock.patch.object(market, "prev_close", return_value=None), \
             mock.patch.object(market, "ahead") as later:
            with mock.patch.object(nse, "stock_months", return_value=[day]):
                ch = market.get_chain(BY_SYM["TCS"])
                self.assertEqual((ch["expiry"], ch["live"], ci.call_count, asked), (day.isoformat(), True, 0, [("TCS", day)]))
                self.assertTrue(later.called)                   # its own list is fetched afterwards
            with mock.patch.object(nse, "stock_months", return_value=[dt.date(2029, 6, 26)]):      # a month this stock does not have
                ch = market.get_chain(BY_SYM["TCS"])
                self.assertEqual((ch["expiry"], ch["live"], ci.call_count), (day.isoformat(), True, 1))

    def test_yesterdays_close_is_not_asked_for_all_day(self):
        net.CACHE._slots.pop(("yprev", "T"), None)
        D = 86_400
        chart = {"meta": {"regularMarketTime": 5 * D + 100, "gmtoffset": 0}, "timestamp": [3 * D, 4 * D, 5 * D], "indicators": {"quote": [{"close": [98.0, 99.0, 97.0]}]}}
        with mock.patch.object(yahoo, "_chart", side_effect=lambda *_a, **_k: chart) as c:
            self.assertEqual([yahoo.prev_close("T", 5 * D * 1000) for _ in range(3)], [99.0] * 3)
            self._age(net.CACHE, ("yprev", "T"), 300)
            yahoo.prev_close("T", 5 * D * 1000)
            self.assertEqual(c.call_count, 1)
            chart["meta"]["regularMarketTime"] = 6 * D + 100
            chart["timestamp"].append(6 * D)
            chart["indicators"]["quote"][0]["close"].append(None)
            self.assertEqual(yahoo.prev_close("T", 6 * D * 1000), 97.0)      # a new session has opened since: ask until Yahoo knows
            self.assertEqual(c.call_count, 2)

    def test_a_missing_previous_close_holds_nothing_up(self):
        market._no_prev.clear()
        self.addCleanup(market._no_prev.clear)
        with mock.patch.object(yahoo, "prev_close", side_effect=ValueError("none")) as f:
            self.assertEqual([market.prev_close(BY_SYM["NIFTY"]) for _ in range(5)], [None] * 5)
            self.assertEqual(f.call_count, 1)

    def test_previous_close_comes_from_the_daily_closes(self):
        """December 2026: Yahoo's own field was a session late for NIFTY, so the day's change was wrong."""
        ist = lambda d, h, m: int(dt.datetime(2026, 12, d, h, m, tzinfo=expiry.IST).timestamp())
        chart = {"meta": {"chartPreviousClose": 25728.6, "regularMarketTime": ist(22, 15, 41), "gmtoffset": 19800},
                 "timestamp": [ist(d, 9, 15) for d in (18, 21, 22)], "indicators": {"quote": [{"close": [25728.55, 25562.55, None]}]}}
        with mock.patch.object(yahoo, "_chart", return_value=chart):
            net.CACHE._slots.pop(("yprev", "I"), None)
            self.assertEqual(yahoo.prev_close("I"), 25562.55)
            chart["meta"]["regularMarketTime"] = ist(23, 9, 16)      # the next morning the close of the 22nd is still empty
            chart["timestamp"].append(ist(23, 9, 15))
            chart["indicators"]["quote"][0]["close"].append(25500.0)
            net.CACHE._slots.pop(("yprev", "I"), None)
            with mock.patch.object(yahoo, "minutes", return_value=[(1, 25470.0), (2, 25465.2)]):
                self.assertEqual(yahoo.prev_close("I"), 25465.2)

    def test_unchanged_chain_is_not_sent_again(self):
        shared.CHAINS.clear()
        d = {"sym": "SOL", "spot": 1.5, "rows": []}
        with mock.patch.object(market, "get_chain", side_effect=lambda *_a, **_k: {**d, "server_time": expiry.now_ms()}) as g:
            one = json.loads(call("GET", "/api/chain", query="sym=SOL")[2])
            self.assertEqual((one["spot"], len(one["v"])), (1.5, 12))
            two = json.loads(call("GET", "/api/chain", query=f"sym=SOL&have={one['v']}")[2])
            self.assertEqual((sorted(two), g.call_count), (["same", "server_time"], 1))      # and was not built again either
            d["spot"] = 1.6
            shared.CHAINS.clear()
            self.assertEqual(json.loads(call("GET", "/api/chain", query=f"sym=SOL&have={one['v']}")[2])["spot"], 1.6)

    def test_an_answer_compressed_once_is_ordinary_gzip(self):
        a = shared.Answer({"name": "₹ é", "rows": [{"k": i} for i in range(3000)]})
        for ending in (b'"server_time":1}', b'"server_time":1798000000000}'):
            z = a.body(ending, True)
            self.assertEqual(gzip.decompress(z), a.body(ending, False))      # checks length and checksum
            self.assertEqual(json.loads(gzip.decompress(z))["v"], a.v)
        self.assertLess(len(z), len(a.text) / 4)
        shared.CHAINS.clear()
        with mock.patch.object(market, "get_chain", return_value={"sym": "SOL", "rows": [1] * 999, "server_time": 1}):
            _, h, b = call("GET", "/api/chain", {**HOST, "accept-encoding": "gzip, br"}, query="sym=SOL")
            self.assertEqual((h["content-encoding"], h["vary"], len(json.loads(gzip.decompress(b))["rows"])), ("gzip", "Accept-Encoding", 999))

    def test_viewers_of_one_contract_share_the_work(self):
        n = []

        def build(key):
            n.append(key)
            time.sleep(0.05)
            if key == "bad":
                raise market.NoData("none")
            return shared.Answer({"key": key})

        async def run():
            s = shared.Shared(build)
            got = await asyncio.gather(*[s.get("a") for _ in range(50)], *[s.get("b") for _ in range(50)])
            self.assertEqual((len({id(x) for x in got}), sorted(n)), (2, ["a", "b"]))
            leaving = asyncio.ensure_future(s.get("c"))
            staying = asyncio.ensure_future(s.get("c"))
            await asyncio.sleep(0.01)
            leaving.cancel()                                    # one viewer closes the page: the other still gets the answer
            self.assertIn(b'"c"', (await staying).text)
            for r in await asyncio.gather(s.get("bad"), s.get("bad"), return_exceptions=True):
                self.assertIsInstance(r, market.NoData)
            self.assertEqual(s._jobs, {})
        asyncio.run(run())

    def test_a_hanging_exchange_does_not_hold_up_the_rest(self):
        gate = threading.Event()
        shared.CHAINS.clear()
        _, h, _ = post("/api/auth/guest", {})
        ck = {**HOST, "cookie": h["set-cookie"].split(";")[0]}
        call("GET", "/api/portfolio", ck)
        with mock.patch.object(market, "get_chain", side_effect=lambda *_a, **_k: gate.wait(10) and {"server_time": 1}):
            jobs = [threading.Thread(target=call, args=("GET", "/api/chain"), kwargs={"query": f"sym=SOL&strikes={5 + i}"}) for i in range(50)]
            [j.start() for j in jobs]
            time.sleep(0.1)
            t = time.perf_counter()
            self.assertEqual(call("GET", "/api/sync", ck)[0], 200)
            self.assertEqual(post("/api/desk", {"desk": "GL", "start": 500}, headers=ck)[0], 200)
            took = time.perf_counter() - t
            gate.set()
            [j.join(10) for j in jobs]
        self.assertLess(took, 2)

    def test_versioned_files_are_cached_for_good(self):
        v = assets.site().version
        s, _, html = call("GET", "/login")
        self.assertIn(f"/s/{v}/app.css".encode(), html)
        self.assertNotIn(b'"/static/', html)
        _, h, body = call("GET", f"/s/{v}/js/util.js")
        self.assertIn("immutable", h["cache-control"])
        self.assertTrue(h["content-type"].startswith("text/javascript"))
        self.assertEqual(body, (Path("static/js/util.js").read_bytes()))
        self.assertEqual(call("GET", "/static/js/util.js", {**HOST, "if-none-match": h["etag"]})[0], 304)
        s, h, _ = call("GET", "/s/oldversion/js/util.js")       # a page left open across an update still works
        self.assertEqual((s, h["cache-control"]), (200, "no-cache"))
        for bad in ("/s/x/../../server.py", "/s/x/..%2f..%2fserver.py", "/s/x/../../data/paperdesk.db", "/s/x/", "/s/", "/static/../server.py", "/static/C:/Windows/win.ini"):
            self.assertEqual(call("GET", bad)[0], 404, bad)

    def test_the_page_lists_only_the_modules_it_starts_with(self):
        page, all_ = assets.site().page("index.html").raw.decode(), {p.name for p in Path("static/js").glob("*.js")}
        listed = set(assets.re.findall(r'modulepreload" href="/s/\w+/js/([\w-]+\.js)"', page))
        self.assertTrue({"main.js", "state.js", "terminal.js"} <= listed <= all_ - {"theme.js", "login.js"})
        for m in listed:
            for dep in assets.IMPORT.findall((Path("static/js") / m).read_text(encoding="utf-8")):
                self.assertIn(dep, listed)

    def test_an_edited_file_gets_a_new_address(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        (d / "js").mkdir()
        (d / "js" / "main.js").write_text("1", encoding="utf-8")
        with mock.patch.object(assets.config, "STATIC_DIR", d), mock.patch.object(assets, "_site", None), mock.patch.object(assets, "_checked", 0.0):
            a = assets.site()
            (d / "js" / "main.js").write_text("22", encoding="utf-8")
            self.assertIs(assets.site(), a)
            assets._checked -= 2
            b = assets.site(look=True)
            self.assertNotEqual(a.version, b.version)
            self.assertEqual(b.files["js/main.js"].raw, b"22")

    def test_responses_are_compressed(self):
        _, h, b = call("GET", "/static/app.css", {**HOST, "accept-encoding": "gzip"})
        self.assertEqual(h["content-encoding"], "gzip")
        self.assertLess(len(b), 20_000)


if __name__ == "__main__":
    unittest.main()
