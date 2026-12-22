"""Offline tests for the trade ledger and the public track record.
Run:  py -m unittest discover -s tests -v
"""
import json
import random
import threading
import unittest
from unittest import mock

from tests.support import put, stored  # first: sets up the test database

from app import auth, config, db, desk, engine, expiry, ledger, market, portfolio  # noqa: E402
from tests.test_engine import OPEN, cell, chain, pos  # noqa: E402
from tests.test_hardening import HOST, SAME, call, post  # noqa: E402


class Books(unittest.TestCase):
    def setUp(self):
        db.init()
        self.uid = auth.create_guest()["id"]
        self.now, self.perp = OPEN, {"mark": 57.0, "stale": False, "venue": "Bybit", "fetched": 5}
        self.ch = {**chain(), "lot": 1.0, "atm_strike": 100.0, "expiry_label": "1 Jan", "source": "Bybit options", "data_time": 7}
        for p in (mock.patch.object(market, "get_chain", side_effect=lambda *_a, **_k: self.ch), mock.patch.object(market, "perp_info", side_effect=lambda *_a: self.perp),
                  mock.patch.object(expiry, "now_ms", side_effect=lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)

    def do(self, fn, **body):
        return json.loads(fn(desk.Live(self.uid), {"desk": "GL", **body}))

    def leg(self, **kw):
        return {"u": "SOL", "K": 100, "c": "C", "s": 1, "lots": 1, "exp": "2030-01-01", **kw}

    def buy(self, *legs, **kw):
        return self.do(desk.order, type="MKT", legs=list(legs or [self.leg()]), **kw)

    def entries(self):
        return [json.loads(t) for t, _ in ledger.rows(self.uid, "GL")]

    def audit(self):
        return ledger.audit(self.uid, "GL")

    def test_a_fill_carries_its_receipt(self):
        self.buy()
        begin, fill = self.entries()
        self.assertEqual((begin["k"], begin["cash"], begin["pos"]), ("begin", 10_000, []))
        self.assertEqual({k: fill[k] for k in ("n", "k", "px", "bid", "ask", "mark", "iv", "spot", "src", "at", "order")},
                         {"n": 2, "k": "open", "px": 11, "bid": 9, "ask": 11, "mark": 10, "iv": 20.0, "spot": 100.0, "src": "Bybit options", "at": 7, "order": "market"})
        self.assertTrue(self.audit()["ok"])

    def test_the_books_balance_after_anything(self):
        rnd = random.Random(3)
        for step in range(250):
            m = round(rnd.uniform(3, 20), 2)
            self.ch["rows"][0].update(C=cell(m, round(m * .95, 2), round(m * 1.05, 2)), P=cell(m))
            self.perp["mark"] = round(rnd.uniform(40, 70), 2)
            self.now += 40_000
            held, act = [p["id"] for p in stored(self.uid, "GL")["pos"]] if step else [], rnd.random()
            try:
                if act < .4:
                    self.buy(*[self.leg(c=rnd.choice("CP"), s=rnd.choice((1, -1)), lots=rnd.randint(1, 5)) for _ in range(rnd.randint(1, 3))])
                elif act < .5:
                    self.do(desk.order, type="MKT", legs=[{"u": "SOL", "c": "F", "s": rnd.choice((1, -1)), "lots": rnd.randint(1, 4), "lev": 10}])
                elif act < .6:
                    self.do(desk.order, type="LMT", legs=[self.leg(limit=round(m * rnd.uniform(.8, 1.3), 2), lots=2)])
                elif act < .75 and held:
                    self.do(desk.exit_positions, ids=[rnd.choice(held)], lots=1)
                elif act < .85 and held:
                    self.do(desk.exit_positions, ids=rnd.sample(held, min(len(held), 3)))
                elif act < .9 and held:
                    self.do(desk.levels, id=rnd.choice(held), sl=round(m * .8, 2))
                elif act < .93:
                    self.do(desk.settings, start=rnd.randint(9000, 12000))
                elif act < .94:
                    self.do(desk.settings, reset=True)
                elif act < .96:
                    self.do(desk.settings, costs=rnd.random() < .7)
                elif act < .97:
                    self.do(desk.journal, clear=True)
            except portfolio.StateError:
                pass
            engine.run_once(self.now)
            a = self.audit()
            self.assertTrue(a["ok"], (step, a["problem"]))
        kinds = {e["k"] for e in self.entries()}
        self.assertTrue({"begin", "open", "close", "capital", "reset"} <= kinds and {e.get("order") for e in self.entries()} >= {"market", "limit"}, kinds)
        self.assertTrue(any(e.get("why") == "stop" for e in self.entries()))

    def test_expiry_and_import_are_entries_too(self):
        put(self.uid, "IN")
        self.do(desk.import_old, data={"cash": 5000, "start": 6000, "real": 1, "pos": [pos(exp="2026-12-21"), pos(id=2)]})
        self.assertEqual([e["k"] for e in self.entries()], ["begin", "import"])
        with mock.patch.object(market, "settlement_price", return_value=(120.0, "test")):
            portfolio.current(self.uid, "GL")
        last = self.entries()[-1]
        self.assertEqual((last["k"], last["id"], last["px"], last["src"]), ("settle", 1, 20.0, "test"))
        self.assertTrue(self.audit()["ok"], self.audit())

    def test_a_desk_with_trades_from_before_starts_with_an_opening_balance(self):
        put(self.uid, "GL", pos=[pos(q=3.0, fee=0.5)], cash=9000.0, real=-20.0)
        with db.tx() as c:
            c.execute("DELETE FROM ledger WHERE user_id=?", (self.uid,))
            c.execute("UPDATE portfolios SET state_json=json_remove(state_json, '$.ln', '$.lh') WHERE user_id=?", (self.uid,))      # as before the ledger existed
        self.do(desk.exit_positions, ids=[1], lots=1)
        self.assertEqual([e["k"] for e in self.entries()], ["begin", "close"])
        self.assertEqual(self.entries()[0]["pos"], [[1, "C", 3.0, 10.0, 0.5]])
        self.assertTrue(self.audit()["ok"], self.audit())

    def test_every_kind_of_tampering_is_noticed(self):
        for _ in range(3):
            self.buy()
        self.do(desk.exit_positions, ids=[1])
        rows, core = ledger.rows(self.uid, "GL"), db.desk(self.uid, "GL")

        def with_rows(new, state=core):
            with db.tx() as c:
                c.execute("DELETE FROM ledger WHERE user_id=?", (self.uid,))
                c.executemany("INSERT INTO ledger VALUES (?,?,?,0,?,?)", [(self.uid, "GL", n, t, h) for n, (t, h) in enumerate(new, 1)])
                c.execute("UPDATE portfolios SET state_json=? WHERE user_id=? AND desk='GL'", (state, self.uid))
            return self.audit()["ok"]
        self.assertTrue(with_rows(rows))
        self.assertFalse(with_rows([(t.replace('"px":11', '"px":10', 1), h) for t, h in rows]))      # a better price
        self.assertFalse(with_rows(rows[:2] + rows[3:]))                                              # one trade gone
        self.assertFalse(with_rows(rows[:-1]))                                                        # the last one, a loss, gone
        self.assertFalse(with_rows(rows[:1] + [rows[1]] + rows[1:]))                                  # one twice
        self.assertFalse(with_rows(rows, json.dumps({**json.loads(core), "cash": 99_999})))           # the balance itself
        last, forged = "", []
        for t, _ in rows:                                                                             # everything rewritten, hashes included
            t = t.replace('"px":11', '"px":10', 1)
            last = ledger.link(last, t)
            forged.append((t, last))
        self.assertFalse(with_rows(forged))
        self.assertNotEqual(forged[-1][1], rows[-1][1])                                               # and whoever noted the old fingerprint sees it

    def test_many_at_once_keep_one_chain(self):
        self.buy()
        ts = [threading.Thread(target=self.buy) for _ in range(12)]
        [t.start() for t in ts]
        oks = [self.audit()["ok"] for _ in range(20)]
        [t.join() for t in ts]
        self.assertEqual((all(oks), self.audit()["ok"], self.audit()["entries"]), (True, True, 14))

    def test_switched_off_and_on_again(self):
        self.buy()
        with mock.patch.dict(config.FEATURES, proof=False):
            self.buy()
            self.assertEqual((len(self.entries()), self.audit()["ok"]), (2, True))
        self.buy()
        self.assertEqual([e["k"] for e in self.entries()], ["begin", "open", "begin", "open"])
        self.assertTrue(self.audit()["ok"])

    def test_figures_count_resets_and_open_losses(self):
        self.do(desk.settings, costs=False)
        self.buy(self.leg(lots=10))
        self.do(desk.exit_positions, ids=[1])                              # 11 -> 9: 20 lost of 10,000
        self.do(desk.settings, reset=True)
        self.do(desk.journal, clear=True)
        self.buy(self.leg(lots=100))
        f = ledger.figures(self.uid, "GL")
        self.assertEqual((f["trades"], f["won"], f["return"], f["worst"], f["resets"], f["open"], f["open_return"]), (1, 0, -0.2, -0.2, 1, 1, -1.0))


class PublicPage(unittest.TestCase):
    def setUp(self):
        db.init()
        for lim in (auth.LOGIN_FAILS, *auth.LIMITS.values()):
            lim.clear()
        with mock.patch.object(auth, "ITER", 10):
            _, h, d = post("/api/auth/signup", {"username": f"ann.private{id(self)}", "password": "copper kettle moon"})
        self.ck, self.uid = {"cookie": h["set-cookie"].split(";")[0]}, d["user"]["id"]
        put(self.uid, "GL")
        portfolio.update(self.uid, "GL", lambda st: ledger.note(st, "open", id=1, g=1, u="SOL", K=100.0, c="C", exp="2030-01-01", q=1.0, px=11.0, fee=0.1) or st.update(cash=st["cash"] - 11.1) or [1])
        portfolio.update(self.uid, "GL", lambda st: ledger.note(st, "close", id=1, g=1, u="SOL", K=100.0, c="C", exp="2030-01-01", q=1.0, e=11.0, px=9.0, fee=0.1, pl=-2.2, r=-0.022)
                         or st.update(cash=st["cash"] + 8.9, real=-2.2) or [1])

    def send(self, **body):
        return post("/api/proof", body, headers=self.ck)

    def page(self, path):
        return call("GET", path, HOST)

    def test_it_shows_figures_and_nothing_private(self):
        s, _, d = self.send(on=True, name='<img src=x onerror=alert(1)>"', detail=False)
        self.assertEqual((s, d["desks"][1]["ok"], d["desks"][1]["entries"]), (200, True, 3))
        s, h, b = self.page(d["link"]["path"])
        text = b.decode()
        self.assertEqual((s, h["x-robots-tag"], h["cache-control"]), (200, "noindex, nofollow", "no-store"))
        self.assertIn("Ledger intact", text)
        self.assertNotIn("<img", text)
        for private in ("ann.private", "10,000", "10000", "SOL", "−2.2", "$", "ledger.json"):
            self.assertNotIn(private, text)
        self.assertEqual(self.page(d["link"]["path"] + "/ledger.json")[0], 404)

    def test_anyone_can_check_a_shared_ledger(self):
        path = self.send(on=True, name="", detail=True)[2]["link"]["path"]
        self.assertIn(b"Sol", self.page(path)[2].title())
        data = json.loads(self.page(path + "/ledger.json")[2])
        self.assertIsNone(ledger.check([(x["entry"], x["hash"]) for x in data["GL"]]))
        self.assertNotIn("ann.private", json.dumps(data))

    def test_switching_it_off_ends_the_address(self):
        a = self.send(on=True)[2]["link"]["path"]
        self.assertEqual(self.send(on=True, name="B")[2]["link"]["path"], a)
        self.assertIsNone(self.send(on=False)[2]["link"])
        self.assertEqual((self.page(a)[0], self.page("/p/x" * 40)[0], self.page("/p/")[0]), (404, 404, 404))
        self.assertNotEqual(self.send(on=True)[2]["link"]["path"], a)

    def test_visitors_cannot_make_the_server_work_hard(self):
        path = self.send(on=True)[2]["link"]["path"]
        with mock.patch.object(ledger, "_build_page", wraps=ledger._build_page) as b:
            for _ in range(20):
                self.assertEqual(self.page(path)[0], 200)
            self.assertEqual(b.call_count, 1)
            self.send(on=True, name="New name")
            self.assertIn(b"New name", self.page(path)[2])
        auth.delete_account(self.uid, "copper kettle moon", "DELETE", "1.1.1.1")
        self.assertEqual(self.page(path)[0], 404)

    def test_who_may_share(self):
        self.assertEqual(post("/api/proof", {"on": True})[0], 401)
        self.assertEqual(call("POST", "/api/proof", {**SAME, **self.ck, "origin": "http://evil.example"}, b"{}")[0], 403)
        _, h, _ = post("/api/auth/guest", {})
        self.assertEqual(post("/api/proof", {"on": True}, headers={"cookie": h["set-cookie"].split(";")[0]})[0], 403)


if __name__ == "__main__":
    unittest.main()
