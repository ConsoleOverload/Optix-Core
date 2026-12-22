"""Offline tests for server-priced trading and account management.
Run:  py -m unittest discover -s tests -v
"""
import base64
import json
import time
import unittest
from unittest import mock

from tests.support import put, stored  # first: sets up the test database

from app import auth, config, costs, db, desk, engine, expiry, market, portfolio  # noqa: E402
from tests.test_engine import CLOSED, EXP, OPEN, cell, chain, pos  # noqa: E402
from tests.test_hardening import HOST, SAME, call, post  # noqa: E402

PW = "copper kettle moon"


def leg(**kw):
    return {"u": "SOL", "K": 100, "c": "C", "s": 1, "lots": 1, "exp": EXP, **kw}


class Trading(unittest.TestCase):
    def setUp(self):
        db.init()
        self.uid = auth.create_guest()["id"]
        self.ch = {**chain(), "lot": 1.0, "atm_strike": 100.0, "expiry_label": "1 Jan"}
        self.perp = None
        self.now = OPEN
        for p in (mock.patch.object(market, "get_chain", side_effect=lambda *_a, **_k: self.ch),
                  mock.patch.object(market, "perp_info", side_effect=lambda *_a: self.perp),
                  mock.patch.object(expiry, "now_ms", side_effect=lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)

    def do(self, command, body):
        """What the browser gets back."""
        return json.loads(command(desk.Live(self.uid), body))

    def order(self, *legs, dk="GL", **kw):
        return self.do(desk.order, {"desk": dk, "type": "MKT", "legs": list(legs), **kw})

    def st(self, dk="GL"):
        return portfolio.load(self.uid, dk)

    def refused(self, pattern, *legs, **kw):
        before = self.st(kw.get("dk", "GL"))
        with self.assertRaisesRegex(portfolio.StateError, pattern):
            self.order(*legs, **kw)
        self.assertEqual(self.st(kw.get("dk", "GL")), before)          # a refusal changes nothing

    def test_the_server_sets_the_price(self):
        cash = self.st()["cash"]
        d = self.order({**leg(), "e": 0.01, "px": 0.01, "q": 999, "fee": -50, "id": 77}, cash=1e9)      # whatever else is sent is ignored
        p, fee = self.st()["pos"][0], costs.order_fee("GL", "SOL", "C", 1, 11, 100)
        self.assertEqual((p["e"], p["q"], p["fill"], p["fee"], p["s0"], p["iv0"], p["id"]), (11, 1, "ask", fee, 100, 20, 1))
        self.assertAlmostEqual(d["state"]["cash"], cash - 11 - fee)
        self.order(leg(s=-1))
        self.assertEqual(self.st()["pos"][1]["e"], 9)                  # sells at the bid

    def test_orders_that_make_no_sense(self):
        for kw in ({"lots": 0}, {"lots": -1}, {"lots": 1.5}, {"lots": 1e9}, {"lots": float("nan")}, {"s": 0}, {"s": "1"}, {"c": "X"},
                   {"u": "NIFTY"}, {"u": None}, {"K": -1}, {"K": 101}, {"exp": "2020-01-01"}, {"exp": "junk"}, {"sl": -1}, {"sl": 50}, {"tp": 1}):
            self.refused("", leg(**kw))
        self.refused("1 to 20")
        self.refused("1 to 20", *[leg()] * 21)
        self.refused("", leg(), pop=5)
        self.refused("", "x")

    def test_a_model_chain_accepts_only_its_own_strikes(self):
        self.ch.update(live=False, sym="XAUUSD", rows=[{"k": float(k), "C": cell(10), "P": cell(10)} for k in (75, 87.3, 100, 125, 150)])
        self.refused("not listed", leg(u="XAUUSD", K=87.3))
        self.order(leg(u="XAUUSD", K=125))

    def test_funds(self):
        self.do(desk.settings, {"desk": "GL", "start": 20})
        self.refused("Not enough virtual funds", leg(lots=2))
        self.order(leg())
        self.refused("Not enough virtual funds", leg(s=-1, c="P", lots=2))      # margin for a naked put

    def test_a_repeated_click_counts_once(self):
        a = self.order(leg(), key="k1")
        b = self.order(leg(), key="k1")
        self.assertEqual((len(self.st()["pos"]), b.get("repeated"), a["state"]["rev"]), (1, True, b["state"]["rev"]))
        self.order(leg(), key="k2")
        self.assertEqual(len(self.st()["pos"]), 2)

    def test_indian_orders_need_an_open_market(self):
        n = leg(u="NIFTY")
        self.ch.update(sym="NIFTY", lot=65.0, data_time=OPEN)
        self.order(n, dk="IN")
        self.assertEqual(self.st("IN")["pos"][0]["q"], 65)
        self.now = CLOSED
        self.refused("09:15 to 15:30 IST. The market opens Wed 23 Dec, 09:15", n, dk="IN")
        with self.assertRaisesRegex(portfolio.StateError, "09:15"):
            self.do(desk.exit_positions, {"desk": "IN", "ids": [1]})
        self.order({**n, "limit": 5}, dk="IN", type="LMT")               # waits for the open
        self.assertEqual(len(self.st("IN")["pendingOrders"]), 1)
        self.do(desk.levels, {"desk": "IN", "id": 1, "sl": 5})           # protection can be set meanwhile
        self.now = OPEN
        self.ch["data_time"] = OPEN - 3600_000
        self.refused("holiday", n, dk="IN")

    def test_no_trading_on_stale_or_stand_in_prices(self):
        for bad in ({"stale": True}, {"live": False}):
            self.ch.update(stale=False, live=True, **{})
            self.ch.update(bad)
            self.refused("no live price", leg())

    def test_exit_in_part_and_in_full(self):
        self.order(leg(lots=4))
        cash, fee = self.st()["cash"], self.st()["pos"][0]["fee"]
        d = self.do(desk.exit_positions, {"desk": "GL", "ids": [1], "lots": 1})
        st = self.st()
        out = costs.order_fee("GL", "SOL", "C", -1, 9, 100)
        self.assertEqual((st["pos"][0]["q"], st["journal"][0]["q"], st["journal"][0]["x"]), (3, 1, 9))
        self.assertAlmostEqual(st["pos"][0]["fee"], fee * 0.75)
        self.assertAlmostEqual(st["cash"], cash + 9 - out)
        self.assertAlmostEqual(d["pl"], -2 - fee / 4 - out)
        self.do(desk.exit_positions, {"desk": "GL", "ids": [1], "lots": 99})      # more than held: all of it
        self.assertEqual(self.st()["pos"], [])
        with self.assertRaisesRegex(portfolio.StateError, "no longer open"):
            self.do(desk.exit_positions, {"desk": "GL", "ids": [1]})

    def test_books_always_balance(self):
        self.perp = {"mark": 57.0, "stale": False}
        self.order(leg(lots=3), leg(s=-1, c="P", lots=2))
        self.order({"u": "SOL", "c": "F", "s": -1, "lots": 2, "lev": 10})
        self.do(desk.exit_positions, {"desk": "GL", "ids": [1], "lots": 1})
        self.perp = {"mark": 60.0, "stale": False}
        self.do(desk.exit_positions, {"desk": "GL", "ids": [3, 2]})
        st = self.st()
        held = sum(p["q"] * p["e"] for p in st["pos"] if p["c"] != "F") + sum(p["fee"] for p in st["pos"])
        self.assertAlmostEqual(st["cash"], st["start"] + st["real"] - held)
        self.assertAlmostEqual(st["real"], sum(j["pl"] for j in st["journal"]))

    def test_levels_must_be_on_the_right_side(self):
        self.order(leg())
        lv = lambda **kw: self.do(desk.levels, {"desk": "GL", "id": 1, **kw})
        for kw in ({"sl": 10.5}, {"tp": 9.5}, {"sl": -1}, {"trail": 10}, {"sl": "x"}):
            with self.assertRaises(portfolio.StateError, msg=str(kw)):
                lv(**kw)
        lv(sl=8, tp=15)
        lv(tp=None)
        p = self.st()["pos"][0]
        self.assertEqual((p["sl"], p["tp"]), (8, None))

    def test_trailing_stop(self):
        self.order(leg())
        self.do(desk.levels, {"desk": "GL", "id": 1, "trail": 2})
        self.assertEqual(self.st()["pos"][0]["sl"], 8)
        for mark, sl in ((12, 10), (11, 10), (15, 13), (13.5, 13)):       # follows up, never down
            self.ch["rows"][0]["C"] = cell(mark, mark - 0.1, mark + 0.1)
            engine.run_once(OPEN)
            self.assertEqual(self.st()["pos"][0]["sl"], sl, mark)
        self.ch["rows"][0]["C"] = cell(12.9, 12.8, 13)
        engine.run_once(OPEN)
        st = self.st()
        self.assertEqual((st["pos"], st["journal"][0]["kind"], st["journal"][0]["x"]), ([], "stop", 12.8))
        self.order(leg(s=-1))
        self.do(desk.levels, {"desk": "GL", "id": st["uid"] + 1, "trail": 2})
        self.assertEqual(self.st()["pos"][0]["sl"], 14.9)                 # a sold option: above the price

    def test_limit_order_carries_its_stop_and_target(self):
        self.order(leg(limit=11, sl=5, tp=20), type="LMT")
        engine.run_once(OPEN)
        p = self.st()["pos"][0]
        self.assertEqual((p["sl"], p["tp"], p["fill"]), (5, 20, "limit"))

    def test_risk_rules(self):
        rule = lambda **kw: self.do(desk.settings, {"desk": "GL", "limits": kw})
        rule(trade=20)
        self.order(leg())
        self.refused("could lose", leg(lots=2))
        self.refused("unlimited risk", leg(s=-1))
        rule(trade=None, day=1)
        self.refused("stop for the day", leg())                            # already down on the open position
        self.do(desk.exit_positions, {"desk": "GL", "ids": [1]})         # exits are never blocked
        self.refused("stop for the day", leg())
        rule()
        self.order(leg())

    def test_the_daily_limit_counts_positions_without_a_live_price(self):
        """After hours a losing position has no tradeable price; its last known one still counts."""
        put(self.uid, "IN", pos=[pos(u="NIFTY", q=65, e=100.0, expTs=None)], limits={"day": 1000})
        self.now = CLOSED
        self.ch.update(sym="NIFTY", lot=65.0, data_time=CLOSED - 4 * 3600_000)      # marked at 10: down 5,850
        self.refused("stop for the day", leg(u="NIFTY", limit=5), dk="IN", type="LMT")
        self.assertEqual(len(stored(self.uid, "IN")["pos"]), 1)

    def rules(self, **kw):
        return self.do(desk.settings, {"desk": "GL", "limits": kw})["message"]

    def test_orders_a_day(self):
        self.rules(count=2)
        self.order(leg())
        self.refused("", leg(lots=0))                                 # a refused order does not count
        self.order(leg(limit=5), type="LMT")
        self.refused("at most 2 orders", leg())
        self.do(desk.exit_positions, {"desk": "GL", "ids": [1]})
        self.now += 86_400_000
        self.order(leg())

    def test_pause_after_a_loss(self):
        self.rules(pause=30)
        self.order(leg())
        self.do(desk.exit_positions, {"desk": "GL", "ids": [1]})           # bought at 11, sold at 9
        self.refused("30 minutes to go", leg())
        self.now += 29 * 60_000 + 1
        self.refused("1 minute to go", leg())
        self.now += 60_000
        self.order(leg())
        self.assertEqual(desk._last_loss([{"t1": 5, "id": 1, "g": 1, "pl": -3}, {"t1": 5, "id": 2, "g": 1, "pl": 4}]), 0)      # a losing leg of a winning spread

    def test_locked_rules_hold_until_tomorrow(self):
        self.rules(trade=100, count=3, lock=True)
        self.assertEqual(self.rules(trade=50, count=3, lock=True), "Saved.")
        for looser in ({"trade": 60, "count": 3, "lock": True}, {"count": 3, "lock": True}, {"trade": 50, "count": 3}, {}):
            self.assertIn("from tomorrow", self.rules(**looser))
            self.assertEqual(self.st()["limits"], {"trade": 50, "count": 3, "lock": True})
        for way_round in ((desk.journal, {"clear": True}), (desk.settings, {"reset": True})):
            with self.assertRaisesRegex(portfolio.StateError, "locked"):
                self.do(way_round[0], {"desk": "GL", **way_round[1]})
        self.now += 86_400_000
        self.order(leg(lots=9))                                            # the last change, no rules at all, applies now
        self.assertEqual((self.st()["limits"], "next" in self.st()), ({}, False))
        self.do(desk.settings, {"desk": "GL", "reset": True})

    def test_no_calendar_relief_on_expiry_day(self):
        day = "2026-12-22"
        near = {"u": "NIFTY", "c": "C", "K": 25000.0, "q": -65.0, "e": 50.0, "exp": day, "expTs": expiry.code_to_ts(day, "IN")}
        far = {**near, "q": 65.0, "exp": "2026-12-29", "expTs": expiry.code_to_ts("2026-12-29", "IN")}
        m = lambda now: engine.margin([near, far], {"NIFTY": 25000.0}, None, now)
        self.assertEqual((m(OPEN - 86_400_000), m(0)), (0, 0))
        self.assertAlmostEqual(m(OPEN), 0.15 * 65 * 25000)                 # the 22nd: the short call stands alone
        crypto = [{**p, "u": "SOL", "exp": day, "expTs": expiry.code_to_ts(day, "GL")} for p in (near, far)]
        self.assertEqual(engine.margin(crypto, {"SOL": 25000.0}, None, OPEN), 0)

    def test_worst_case(self):
        L = lambda c, K, q, e: {"c": c, "K": K, "q": q, "e": e}
        self.assertEqual(desk.worst_case([L("C", 100, 1, 5), L("C", 110, -1, 2)]), 3)
        self.assertEqual(desk.worst_case([L("P", 100, -1, 5)]), 95)
        self.assertEqual(desk.worst_case([L("C", 100, -1, 5)]), float("inf"))

    def test_desk_settings(self):
        self.order(leg())
        with self.assertRaisesRegex(portfolio.StateError, "negative"):
            self.do(desk.settings, {"desk": "GL", "start": 1})
        for bad in (0, -5, "x", float("inf"), None):
            with self.assertRaises(portfolio.StateError):
                self.do(desk.settings, {"desk": "GL", "start": bad})
        self.do(desk.settings, {"desk": "GL", "reset": True})
        st = self.st()
        self.assertEqual((st["cash"], st["pos"], st["real"]), (st["start"], [], 0))
        with self.assertRaises(portfolio.StateError):
            self.do(desk.settings, {"desk": "XX", "reset": True})

    def test_notes_and_clearing(self):
        self.order(leg())
        self.do(desk.exit_positions, {"desk": "GL", "ids": [1]})
        j = self.st()["journal"][0]
        self.do(desk.journal, {"desk": "GL", "id": j["id"], "t1": j["t1"], "note": "n" * 999, "pl": 1e9})
        now = self.st()["journal"][0]
        self.assertEqual((len(now["note"]), now["pl"]), (200, j["pl"]))
        self.do(desk.journal, {"desk": "GL", "clear": True})
        self.assertEqual(self.st()["journal"], [])

    def test_import_only_into_an_unused_desk(self):
        data = {"cash": 5, "start": 10, "real": 1, "uid": 3, "pos": [pos()], "journal": []}
        self.do(desk.import_old, {"desk": "GL", "data": data})
        self.assertEqual((self.st()["cash"], self.st()["imported"]), (5, True))
        with self.assertRaisesRegex(portfolio.StateError, "already has trades"):
            self.do(desk.import_old, {"desk": "GL", "data": {**data, "cash": 1e9}})

    def test_equity_is_recorded_by_the_server(self):
        self.order(leg())
        self.now += 300_000
        desk.record_all()
        eq = self.st()["equity"]
        self.assertEqual((len(eq), eq[-1]["eq"]), (2, round(self.st()["cash"] + 10, 2)))
        self.ch["stale"] = True
        self.now += 300_000
        desk.record_all()
        self.assertEqual(len(self.st()["equity"]), 2)                      # no live price: no point


class Accounts(unittest.TestCase):
    ip = "10.0.0.1"

    def setUp(self):
        db.init()
        for lim in (auth.LOGIN_FAILS, *auth.LIMITS.values()):
            lim.clear()
        p = mock.patch.object(auth, "ITER", 10)
        p.start()
        self.addCleanup(p.stop)
        self.n = str(time.perf_counter_ns())

    def client(self, name="ann", **kw):
        """A signed-up browser: (request function, answer)."""
        s, h, d = post("/api/auth/signup", {"username": name + self.n, "password": PW, **kw})
        self.assertEqual(s, 200, d)
        return self.browser(h), d

    def browser(self, h):
        jar = {"cookie": h["set-cookie"].split(";")[0]}

        def go(method, path, body=None):
            s, head, b = call(method, path, {**SAME, **jar}, b"" if body is None else json.dumps(body).encode())
            if "set-cookie" in head:
                jar["cookie"] = head["set-cookie"].split(";")[0]
            return s, json.loads(b)
        go.jar = jar
        return go

    def login(self, name, pw=PW, **kw):
        return post("/api/auth/login", {"username": name + self.n, "password": pw, **kw})

    def test_weak_passwords_are_refused(self):
        for bad in ("short", "password", "Password123!", "qwerty12", "12345678", "87654321", "aaaaaaaa", "nifty2026", "x" * 300, "ann" + self.n):
            s, _, d = post("/api/auth/signup", {"username": "ann" + self.n, "password": bad})
            self.assertEqual(s, 400, bad)
        for good in (PW, "tr4velling-llama", "Zq9#mmpw"):
            auth.check_new_password(good, "ann")

    def test_change_password_signs_out_other_devices(self):
        me, _ = self.client()
        _, h, _ = self.login("ann")
        other = self.browser(h)
        old = dict(me.jar)
        self.assertEqual(me("POST", "/api/account/password", {"password": "wrong", "new_password": "violet harbour 9"})[0], 403)
        self.assertEqual(me("POST", "/api/account/password", {"password": PW, "new_password": "password1"})[0], 400)
        self.assertEqual(me("POST", "/api/account/password", {"password": PW, "new_password": PW})[0], 400)
        s, d = me("POST", "/api/account/password", {"password": PW, "new_password": "violet harbour 9"})
        self.assertEqual((s, d["signed_out"]), (200, 1))
        self.assertEqual((me("GET", "/api/auth/me")[0], other("GET", "/api/auth/me")[0]), (200, 401))
        self.assertEqual(call("GET", "/api/auth/me", {**HOST, **old})[0], 401)      # the old token is dead as well
        self.assertEqual((self.login("ann")[0], self.login("ann", "violet harbour 9")[0]), (401, 200))

    def test_forgotten_password(self):
        me, d = self.client()
        code, name = d["recovery_code"], "ann" + self.n
        self.assertRegex(code, r"^([A-Z2-9]{5}-){3}[A-Z2-9]{5}$")
        reset = lambda c, pw="violet harbour 9", n=name: post("/api/auth/reset", {"username": n, "recovery_code": c, "password": pw})
        self.assertEqual(reset("AAAAA-AAAAA-AAAAA-AAAAA")[0], 401)
        self.assertEqual(reset(code, n="nobody" + self.n)[2]["error"], reset("BAD")[2]["error"])      # does not say which part was wrong
        self.assertEqual(reset(code, "password")[0], 400)
        s, _, d = reset(code.lower().replace("-", " "))                   # as people type it
        self.assertEqual(s, 200)
        self.assertNotEqual(d["recovery_code"], code)
        self.assertEqual(me("GET", "/api/auth/me")[0], 401)
        self.assertEqual(reset(code)[0], 401)                              # a code works once
        self.assertEqual(self.login("ann", "violet harbour 9")[0], 200)
        with db.tx() as c:
            row = dict(c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone())
        self.assertNotIn(d["recovery_code"].replace("-", ""), json.dumps(row).replace("-", ""))

    def test_guessing_is_throttled(self):
        me, _ = self.client()
        codes = [me("POST", "/api/account/recovery", {"password": "wrong"})[0] for _ in range(9)]
        self.assertEqual((codes[0], codes[-1]), (403, 429))
        auth.LOGIN_FAILS.clear()
        codes = [post("/api/auth/reset", {"username": "ann" + self.n, "recovery_code": "X", "password": PW})[0] for _ in range(9)]
        self.assertEqual((codes[0], codes[-1]), (401, 429))

    def test_totp_matches_the_standard(self):
        key = base64.b32encode(b"12345678901234567890").decode()          # RFC 6238 test values, last six digits
        for t, code in ((59, "287082"), (1111111109, "081804"), (2000000000, "279037")):
            self.assertEqual(auth._totp(key, t // 30), code)

    def test_two_step_sign_in(self):
        me, _ = self.client()
        self.assertEqual(me("POST", "/api/account/two-step/start", {"password": "wrong"})[0], 403)
        secret = me("POST", "/api/account/two-step/start", {"password": PW})[1]["secret"]
        self.assertEqual(self.login("ann")[0], 200)                        # not on until a code was entered
        self.assertEqual(me("POST", "/api/account/two-step/enable", {"code": "000000"})[0], 400)
        now = int(time.time()) // 30
        self.assertEqual(me("POST", "/api/account/two-step/enable", {"code": auth._totp(secret, now)})[0], 200)
        s, _, d = self.login("ann")
        self.assertEqual((s, d["need"]), (401, "code"))
        self.assertNotIn("need", self.login("ann", "wrong pass word")[2])  # says nothing until the password is right
        self.assertEqual(self.login("ann", code=auth._totp(secret, now))[0], 401)         # already used
        self.assertEqual(self.login("ann", code=auth._totp(secret, now + 1))[0], 200)
        self.assertNotIn("secret", json.dumps(me("GET", "/api/account")[1]))
        self.assertEqual(me("POST", "/api/account/two-step/disable", {"password": PW})[0], 200)
        self.assertEqual(self.login("ann")[0], 200)

    def test_devices(self):
        me, _ = self.client()
        _, h, _ = self.login("ann")
        other = self.browser(h)
        ss = me("GET", "/api/account")[1]["sessions"]
        self.assertEqual((len(ss), sum(x["current"] for x in ss)), (2, 1))
        mine, theirs = [next(x["id"] for x in ss if x["current"] is c) for c in (True, False)]
        self.assertEqual(me("POST", "/api/account/sessions/end", {"id": mine})[1]["ended"], 0)
        self.assertEqual(me("POST", "/api/account/sessions/end", {"id": theirs})[1]["ended"], 1)
        self.assertEqual((me("GET", "/api/auth/me")[0], other("GET", "/api/auth/me")[0]), (200, 401))

    def test_one_user_cannot_touch_another(self):
        ann, _ = self.client("ann")
        bob, _ = self.client("bob")
        a = ann("GET", "/api/account")[1]
        self.assertEqual(bob("POST", "/api/account/sessions/end", {"id": a["sessions"][0]["id"]})[1]["ended"], 0)
        bob("POST", "/api/desk", {"desk": "GL", "start": 5, "user_id": a["user"]["id"], "id": a["user"]["id"]})
        self.assertNotEqual(ann("GET", "/api/portfolio")[1]["portfolios"]["GL"]["start"], 5)
        bob("POST", "/api/account/profile", {"display_name": "Eve", "id": a["user"]["id"], "is_guest": 1})
        self.assertNotEqual(ann("GET", "/api/account")[1]["user"]["display_name"], "Eve")
        self.assertEqual(bob("POST", "/api/account/profile", {"username": "ann" + self.n, "password": PW})[0], 409)

    def test_everything_needs_a_session(self):
        import server
        public = {"/api/config", "/api/instruments", "/api/chain", "/api/gamma", "/api/term", "/api/quote", "/api/health", "/api/auth/signup", "/api/auth/login",
                  "/api/auth/guest", "/api/auth/reset", "/api/auth/logout"}
        for r in server.app.routes:
            path = getattr(r, "path", "")
            if path.startswith("/api/") and path not in public:
                for m in r.methods - {"HEAD"}:
                    self.assertEqual(call(m, path, SAME, b"{}")[0], 401, path)

    def test_profile(self):
        me, _ = self.client()
        self.assertEqual(me("POST", "/api/account/profile", {"display_name": " Ann\n<b> "})[1]["user"]["display_name"], "Ann<b>")
        self.assertEqual(me("POST", "/api/account/profile", {"username": "new" + self.n})[0], 403)      # needs the password
        self.assertEqual(me("POST", "/api/account/profile", {"username": "no spaces!", "password": PW})[0], 400)
        self.assertEqual(me("POST", "/api/account/profile", {"username": "new" + self.n, "password": PW})[0], 200)
        self.assertEqual((self.login("ann")[0], self.login("new")[0]), (401, 200))

    def test_delete_removes_everything(self):
        me, d = self.client()
        me("GET", "/api/portfolio")
        uid = d["user"]["id"]
        self.assertEqual(me("POST", "/api/account/delete", {"password": PW})[0], 400)
        self.assertEqual(me("POST", "/api/account/delete", {"password": "wrong", "confirm": "DELETE"})[0], 403)
        self.assertEqual(me("POST", "/api/account/delete", {"password": PW, "confirm": "DELETE"})[0], 200)
        with db.tx() as c:
            left = [c.execute(f"SELECT COUNT(*) FROM {t} WHERE {k}=?", (uid,)).fetchone()[0]
                    for t, k in (("users", "id"), ("sessions", "user_id"), ("portfolios", "user_id"), ("account_events", "user_id"))]
        self.assertEqual(left, [0, 0, 0, 0])
        self.assertEqual((me("GET", "/api/auth/me")[0], self.login("ann")[0]), (401, 401))

    def test_demo_accounts(self):
        _, h, d = post("/api/auth/guest", {})
        demo = self.browser(h)
        for path, body in (("password", {"new_password": PW}), ("recovery", {}), ("two-step/start", {}), ("profile", {"username": "x" + self.n})):
            self.assertEqual(demo("POST", "/api/account/" + path, body)[0], 403, path)
        before = demo.jar["cookie"]
        s, up = demo("POST", "/api/auth/upgrade", {"username": "dee" + self.n, "password": PW})
        self.assertEqual((s, up["user"]["id"], up["user"]["is_guest"], bool(up["recovery_code"])), (200, d["user"]["id"], False, True))
        self.assertNotEqual(demo.jar["cookie"], before)                    # new rights, new session
        self.assertEqual(call("GET", "/api/auth/me", {**HOST, "cookie": before})[0], 401)

    def test_only_unreachable_demos_are_cleaned_up(self):
        old = db.now() - 30 * 86400_000

        def demo(session, created=old, traded=None):
            uid = auth.create_guest()["id"]
            with db.tx() as c:
                c.execute("UPDATE users SET created_at=? WHERE id=?", (created, uid))
                if session:
                    c.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?,?,1,?)", (str(uid), uid, db.now() + session))
                if traded:
                    c.execute("INSERT INTO portfolios(user_id, desk, state_json, updated_at) VALUES (?,'IN','{}',?)", (uid, traded))
            return uid
        gone, ended = demo(None), demo(-5)
        keep = [demo(60_000), demo(None, db.now()), demo(None, old, db.now())]
        user = auth.signup("kim" + self.n, PW)["id"]
        with db.tx() as c:
            c.execute("UPDATE users SET created_at=? WHERE id=?", (old, user))
        with mock.patch.object(config, "DEMO_KEEP_DAYS", 0):
            self.assertEqual(auth.purge_guests(), 0)
        auth.purge_guests()
        with db.tx() as c:
            left = {r["id"] for r in c.execute("SELECT id FROM users")}
        self.assertEqual(({gone, ended} & left, {*keep, user} <= left), (set(), True))

    def test_sessions_and_cookies(self):
        self.client()
        _, h, _ = self.login("ann", remember=False)
        self.assertNotIn("Max-Age", h["set-cookie"])
        with db.tx() as c:
            life = c.execute("SELECT MAX(id), expires_at - created_at AS t FROM (SELECT rowid AS id, * FROM sessions)").fetchone()["t"]
        self.assertLessEqual(life, 12 * 3600_000 + 1000)
        _, h, _ = self.login("ann")
        for want in ("Max-Age", "HttpOnly", "SameSite=lax"):
            self.assertIn(want, h["set-cookie"])

    def test_old_hashes_are_renewed(self):
        name = "old" + self.n
        salt = b"\1" * 16
        with db.tx() as c, mock.patch.object(auth, "OLD_ITER", 5):
            c.execute("INSERT INTO users(username, display_name, pw_hash, pw_salt, created_at) VALUES (?,?,?,?,1)", (name, "O", auth._hash_pw(PW, salt, 5), salt.hex()))
        with mock.patch.object(auth, "OLD_ITER", 5):
            self.assertEqual(self.login("old")[0], 200)
        with db.tx() as c:
            self.assertEqual(c.execute("SELECT pw_iter FROM users WHERE username=?", (name,)).fetchone()["pw_iter"], 10)
        self.assertEqual(self.login("old")[0], 200)

    def test_activity_and_export(self):
        me, _ = self.client()
        self.login("ann", "wrong pass word")
        kinds = [e["kind"] for e in me("GET", "/api/account")[1]["activity"]]
        self.assertEqual(kinds, ["signin_failed", "created"])
        text = json.dumps(me("GET", "/api/account/export")[1])
        self.assertIn('"IN"', text)
        for secret in ("pw_hash", "pw_salt", "token_hash", "recovery_hash", "totp_secret", me.jar["cookie"].split("=")[1]):
            self.assertNotIn(secret, text)

    def test_device_names(self):
        self.assertEqual(auth.device("Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36"), "Chrome on Windows")
        self.assertEqual(auth.device("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Safari/604.1"), "Safari on iPhone")
        self.assertEqual(auth.device("<script>"), "Unknown device")


if __name__ == "__main__":
    unittest.main()
