"""Offline tests for charges, server-side stops, limit orders and alerts, and desk syncing.
Run:  py -m unittest discover -s tests -v
"""
import datetime as dt
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("PAPERDESK_DB", str(Path(tempfile.mkdtemp()) / "test.db"))

from app import auth, costs, db, engine, expiry, market, portfolio  # noqa: E402
from app.instruments import BY_SYM  # noqa: E402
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
            self.assertAlmostEqual(engine.margin(legs, {"SOL": c["spot"]}), c["margin"], msg=str(c))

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


class Engine(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.tx() as c:
            c.execute("DELETE FROM portfolios")
        for lim in auth.LIMITS.values():
            lim.clear()

    def desk(self, desk="GL", **kw):
        uid = auth.create_guest()["id"]
        st, _ = portfolio.save(uid, desk, {**portfolio.fresh_state(desk), **kw})
        return uid, st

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
            now = db.get_portfolio(uid, "GL")
            j, fee = now["journal"][0], costs.order_fee("GL", "SOL", "C", -p["q"], x, 100.0)
            self.assertEqual((now["pos"], j["kind"], j["x"], j["s1"], now["rev"]), ([], kind, x, 100.0, st["rev"] + 1))
            self.assertAlmostEqual(j["pl"], (x - 10) * p["q"] - fee)
            self.assertAlmostEqual(now["cash"], st["cash"] + p["q"] * x - fee)
            self.assertEqual((now["notices"][-1]["kind"], now["notices"][-1]["ref"]), (kind, 1))

    def test_nothing_happens_before_the_level(self):
        uid, st = self.desk(pos=[pos(sl=9.0, tp=12.0)], pendingOrders=[order(id=2, targetPx=8.0)])
        self.assertEqual(self.run_with(chain())[0], 0)
        self.assertEqual(db.get_portfolio(uid, "GL"), st)

    def test_unquoted_exit_pays_slippage(self):
        uid, _ = self.desk(pos=[pos(sl=9.0)])
        self.run_with(chain(call_=cell(8.0)))
        self.assertAlmostEqual(db.get_portfolio(uid, "GL")["journal"][0]["x"], 8.0 * 0.995)

    def test_no_charges_when_switched_off(self):
        uid, st = self.desk(pos=[pos(sl=9.0)], costs=False)
        self.run_with(chain(call_=cell(8.0)))
        now = db.get_portfolio(uid, "GL")
        self.assertEqual((now["journal"][0]["pl"], now["journal"][0]["fee"], now["cash"]), (-2.0, 0, st["cash"] + 8))

    def test_doubtful_prices_never_trigger(self):
        hit = cell(1, 1, 1)
        old = OPEN - 20 * 60_000
        gl = [chain(call_=hit, stale=True), chain(call_=hit, live=False), chain(call_=hit, exp="2030-01-08"), chain(call_=hit, K=90.0)]
        for ch in gl:
            uid, st = self.desk(pos=[pos(sl=9.0)])
            self.assertEqual(self.run_with(ch)[0], 0)
            self.assertEqual(len(db.get_portfolio(uid, "GL")["pos"]), 1)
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
        self.assertEqual(db.get_portfolio(uid, "GL")["pos"], [])

    def test_each_contract_is_priced_once_for_all_desks(self):
        for _ in range(5):
            self.desk(pos=[pos(sl=1.0), pos(id=2, K=105.0, sl=1.0)])
        _, g = self.run_with(chain())
        self.assertEqual(g.call_count, 1)
        self.assertEqual(g.call_args.kwargs["extra"], {100.0, 105.0})

    def test_perpetual_stop(self):
        uid, st = self.desk(pos=[pos(c="F", K=0, exp="perpetual", e=57.0, q=2.0, lev=10, sl=55.0)])
        self.run_with(chain(), perp={"mark": 54.0, "stale": True})
        self.assertEqual(len(db.get_portfolio(uid, "GL")["pos"]), 1)
        self.run_with(chain(), perp={"mark": 54.0, "stale": False})
        now, fee = db.get_portfolio(uid, "GL"), 2 * 54 * 0.00055
        self.assertAlmostEqual(now["cash"], st["cash"] - 6 - fee)

    def test_limit_orders(self):
        uid, st = self.desk(pendingOrders=[order(id=7, targetPx=11.0, g=7, pop=0.4), order(id=8, q=-1.0, targetPx=9.5)])
        self.assertEqual(self.run_with(chain())[0], 1)           # ask 11 reaches the buy; bid 9 does not reach the sell
        now = db.get_portfolio(uid, "GL")
        p, fee = now["pos"][0], costs.order_fee("GL", "SOL", "C", 1, 11.0, 100.0, maker=True)
        self.assertEqual((p["id"], p["e"], p["fill"], p["g"], p["pop"], p["s0"], p["iv0"]), (7, 11.0, "limit", 7, 0.4, 100.0, 20.0))
        self.assertAlmostEqual(now["cash"], st["cash"] - 11 - fee)
        self.assertEqual([o["id"] for o in now["pendingOrders"]], [8])
        self.assertEqual(now["notices"][-1]["kind"], "filled")

    def test_unaffordable_limit_order_is_cancelled(self):
        uid, st = self.desk(cash=5.0, pendingOrders=[order(targetPx=11.0)])
        self.run_with(chain())
        now = db.get_portfolio(uid, "GL")
        self.assertEqual((now["pos"], now["pendingOrders"], now["cash"], now["notices"][-1]["kind"]), ([], [], 5.0, "rejected"))

    def test_alerts_fire_once(self):
        al = [{"id": 1, "kind": "spot", "u": "SOL", "op": "ge", "level": 99, "t": 1}, {"id": 2, "kind": "spot", "u": "SOL", "op": "le", "level": 90, "t": 1},
              {"id": 3, "kind": "iv", "u": "SOL", "op": "le", "level": 55, "t": 1}, {"id": 4, "kind": "upl", "op": "le", "level": -1, "t": 1}]
        uid, _ = self.desk(alerts=al, pos=[pos(e=12.0, fee=0.5)])
        self.assertEqual(self.run_with(chain())[0], 3)
        now = db.get_portfolio(uid, "GL")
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
        self.assertEqual(len(db.get_portfolio(uid, "GL")["journal"]), 1)

    def test_a_save_made_before_the_stop_is_refused(self):
        uid, st = self.desk(pos=[pos(sl=9.0)])
        self.run_with(chain(call_=cell(8, 8, 9)))
        with self.assertRaises(portfolio.Conflict) as cm:
            portfolio.save(uid, "GL", st)
        self.assertEqual(cm.exception.state["pos"], [])

    def test_only_armed_desks_are_watched(self):
        self.desk(pos=[pos()])
        self.assertEqual(db.watched(), [])
        uid, st = self.desk(pos=[pos(), pos(id=2, sl=1.0)])
        (row,) = db.watched()
        self.assertEqual((row[0], len(row[2]["pos"])), (uid, 1))
        db.put_portfolio(uid, "GL", st)                      # as an older version stored it: not indexed
        self.assertIsNone(db.watched()[0][2])
        self.run_with(chain())
        self.assertEqual(len(db.watched()[0][2]["pos"]), 1)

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

    def put(self, st):
        return post("/api/portfolio/GL", st, headers=self.cookie, method="PUT")

    def test_history_is_sent_only_when_it_changed(self):
        old = {"id": 1, "u": "SOL", "c": "F", "K": 0, "q": 1, "e": 1, "x": 2, "pl": 1, "t0": 1, "t1": 2}
        s, _, d = self.put({**portfolio.fresh_state("GL"), "journal": [old], "equity": [{"t": 5, "eq": 1}]})
        self.assertEqual((s, len(d["state"]["journal"])), (200, 1))
        slim = {k: v for k, v in d["state"].items() if k not in portfolio.HISTORY}
        s, _, d = self.put({**slim, "cash": 5})
        self.assertEqual((s, d["state"]["cash"], "journal" in d["state"], "equity" in d["state"]), (200, 5, False, False))
        full = self.get("/api/portfolio")[1]["portfolios"]["GL"]
        self.assertEqual((len(full["journal"]), len(full["equity"]), full["cash"]), (1, 1, 5))
        s, _, d = self.put({**slim, "cash": 9})              # stale revision: refused, with the whole desk
        self.assertEqual((s, len(d["state"]["journal"])), (409, 1))

    def test_sync_returns_only_what_changed(self):
        self.assertEqual(self.get("/api/sync", "IN=0&GL=0")[1]["portfolios"], {})
        self.put({**portfolio.fresh_state("GL"), "cash": 5})
        s, d = self.get("/api/sync", "IN=0&GL=0")
        self.assertEqual((s, list(d["portfolios"]), d["portfolios"]["GL"]["cash"]), (200, ["GL"], 5))
        self.assertEqual(self.get("/api/sync", f"IN=0&GL={d['portfolios']['GL']['rev']}")[1]["portfolios"], {})
        self.assertEqual(call("GET", "/api/sync", HOST)[0], 401)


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

    def test_expired_cache_is_served_at_once_and_refreshed_behind(self):
        from app.net import TTLCache
        c, gate, n = TTLCache(), threading.Event(), []

        def fn():
            n.append(1)
            if len(n) > 1:
                gate.wait(5)
            return len(n)
        self.assertEqual(c.fetch("k", 10, fn).value, 1)
        c._data["k"] = (c._data["k"][0] - 12, 1)                # 12 s old: just expired
        hits = [c.fetch("k", 10, fn) for _ in range(5)]         # does not wait for the slow refresh
        self.assertEqual([(h.value, h.stale) for h in hits], [(1, False)] * 5)
        gate.set()
        c._pool.shutdown(wait=True)
        self.assertEqual((len(n), c.fetch("k", 10, fn).value), (2, 2))
        c._data["k"] = (c._data["k"][0] - 30, 2)                # long expired: waits for a real answer
        self.assertEqual(c.fetch("k", 10, fn).value, 3)

    def test_unchanged_chain_is_not_sent_again(self):
        d = {"sym": "SOL", "spot": 1.5, "rows": []}
        with mock.patch.object(market, "get_chain", side_effect=lambda *_a, **_k: {**d, "server_time": expiry.now_ms()}):
            one = json.loads(call("GET", "/api/chain", query="sym=SOL")[2])
            self.assertEqual((one["spot"], len(one["v"])), (1.5, 12))
            two = json.loads(call("GET", "/api/chain", query=f"sym=SOL&have={one['v']}")[2])
            self.assertEqual(sorted(two), ["same", "server_time"])
            d["spot"] = 1.6
            self.assertEqual(json.loads(call("GET", "/api/chain", query=f"sym=SOL&have={one['v']}")[2])["spot"], 1.6)

    def test_versioned_files_are_cached_for_good(self):
        from app import assets
        s, _, html = call("GET", "/login")
        self.assertIn(f"/s/{assets.version()}/app.css".encode(), html)
        self.assertNotIn(b'"/static/', html)
        _, h, body = call("GET", f"/s/{assets.version()}/js/util.js")
        self.assertIn("immutable", h["cache-control"])
        self.assertEqual(body, (Path("static/js/util.js").read_bytes()))
        s, h, _ = call("GET", "/s/oldversion/js/util.js")       # a page left open across an update still works
        self.assertEqual((s, h["cache-control"]), (200, "no-cache"))
        for bad in ("/s/x/../../server.py", "/s/x/..%2f..%2fserver.py", "/s/x", "/s/"):
            self.assertEqual(call("GET", bad)[0], 404, bad)
        page = assets.page("index.html").body.decode()
        mods = [p.name for p in Path("static/js").glob("*.js") if p.name not in assets.CLASSIC]
        self.assertTrue(all(f'rel="modulepreload" href="/s/{assets.version()}/js/{m}"' in page for m in mods))

    def test_responses_are_compressed(self):
        _, h, b = call("GET", "/static/app.css", {**HOST, "accept-encoding": "gzip"})
        self.assertEqual(h["content-encoding"], "gzip")
        self.assertLess(len(b), 20_000)


if __name__ == "__main__":
    unittest.main()
