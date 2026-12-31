"""Offline tests for the security and reliability hardening: request guard, rate limits, state
validation, locking, settlement fallbacks and provider parsing.
Run:  py -m unittest discover -s tests -v
"""
import asyncio
import datetime as dt
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.support import put, stored  # first: sets up the test database

import server  # noqa: E402
from app import auth, config, db, expiry, market, net, portfolio  # noqa: E402
from app.instruments import BY_SYM  # noqa: E402
from app.providers import crypto, groww, nse, yahoo  # noqa: E402
from app.security import RateLimiter  # noqa: E402

HOST = {"host": "localhost:8000"}
SAME = {**HOST, "origin": "http://localhost:8000", "sec-fetch-site": "same-origin"}


def call(method, path, headers=None, body=b"", ip="127.0.0.1", chunks=None, query=""):
    """Drive the real app through ASGI. Returns (status, {header: value}, body bytes)."""
    sent, parts = [], list(chunks if chunks is not None else [body])
    hs = dict(HOST if headers is None else headers)
    if body or chunks:
        hs.setdefault("content-type", "application/json")

    async def receive():
        if parts:
            return {"type": "http.request", "body": parts.pop(0), "more_body": bool(parts)}
        await asyncio.Event().wait()      # a real client stays connected until it has the answer

    async def send(msg):
        sent.append(msg)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
             "raw_path": path.encode(), "root_path": "", "scheme": "http", "query_string": query.encode(),
             "headers": [(k.encode(), v.encode()) for k, v in hs.items()], "client": (ip, 1), "server": ("localhost", 8000)}
    asyncio.run(server.app(scope, receive, send))
    head = {k.decode().lower(): v.decode() for k, v in sent[0]["headers"]}
    return sent[0]["status"], head, b"".join(m.get("body", b"") for m in sent[1:])


def post(path, data, ip="127.0.0.1", headers=None, method="POST"):
    s, h, b = call(method, path, {**SAME, **(headers or {})}, json.dumps(data).encode(), ip)
    return s, h, json.loads(b)


class Base(unittest.TestCase):
    def setUp(self):
        db.init()
        for lim in (auth.LOGIN_FAILS, *auth.LIMITS.values()):
            lim.clear()


class RequestGuard(Base):
    def test_cross_site_writes_are_refused(self):
        bad = [{"origin": "http://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"},
               {"sec-fetch-site": "same-site"}, {"referer": "http://evil.example/x"}, {"referer": "junk"},
               {"origin": "http://localhost:9999"}, {"origin": "http://[bad"},
               {"origin": "http://localhost:8000", "sec-fetch-site": "cross-site"},
               {"origin": "http://evil.example", "referer": "http://localhost:8000/"}]
        for h in bad:
            for path in ("/api/auth/guest", "/api/auth/logout"):
                self.assertEqual(call("POST", path, {**HOST, **h})[0], 403, h)

    def test_same_site_and_non_browser_writes_pass(self):
        for h in ({}, {"origin": "http://LOCALHOST:8000"}, {"referer": "http://localhost:8000/login"}, SAME):
            self.assertEqual(call("POST", "/api/auth/logout", {**HOST, **h})[0], 200, h)

    def test_security_headers(self):
        for path in ("/login", "/api/config", "/static/js/util.js", "/api/nope"):
            _, h, _ = call("GET", path)
            self.assertEqual(h["x-content-type-options"], "nosniff")
            self.assertEqual(h["x-frame-options"], "DENY")
            self.assertEqual(h["referrer-policy"], "same-origin")
            self.assertIn("frame-ancestors 'none'", h["content-security-policy"])
            script = h["content-security-policy"].split("script-src ")[1].split(";")[0]
            self.assertNotIn("unsafe", script)
            self.assertNotIn("strict-transport-security", h)
        self.assertEqual(call("GET", "/api/config")[1]["cache-control"], "no-store")
        self.assertEqual(call("GET", "/static/js/util.js")[1]["cache-control"], "no-cache")
        with mock.patch.object(config, "COOKIE_SECURE", True):
            self.assertIn("strict-transport-security", call("GET", "/login")[1])

    def test_refusals_carry_security_headers_too(self):
        _, h, _ = call("POST", "/api/auth/guest", {**HOST, "origin": "http://evil.example"})
        self.assertEqual(h["x-frame-options"], "DENY")

    def test_pages_have_no_inline_scripts(self):
        for name in ("index.html", "login.html"):
            html = (config.STATIC_DIR / name).read_text(encoding="utf-8")
            self.assertEqual(html.count("<script"), html.count("<script src=") + html.count('<script type="module" src='))

    def test_oversized_bodies_are_refused(self):
        big = b"x" * (config.MAX_BODY_BYTES + 1)
        self.assertEqual(call("POST", "/api/auth/login", {**SAME, "content-length": str(len(big))}, big)[0], 413)
        self.assertEqual(call("POST", "/api/auth/login", {**SAME, "content-length": "9" * 5000}, b"{}")[0], 413)
        piece = b"x" * (config.MAX_BODY_BYTES // 2 + 1)       # no Content-Length: counted as it arrives
        self.assertEqual(call("POST", "/api/auth/login", SAME, chunks=[piece, piece])[0], 413)

    def test_chunked_body_still_reaches_the_handler(self):
        raw = json.dumps({"username": "nobody", "password": "whatever1"}).encode()
        self.assertEqual(call("POST", "/api/auth/login", SAME, chunks=[raw[:9], raw[9:]])[0], 401)

    def test_a_full_desk_fits_the_limit(self):
        entry = {"id": 123456, "u": "BAJAJ-AUTO", "K": 123456.78, "c": "C", "q": -1234.5678, "e": 1234.5678, "x": 1234.5678,
                 "pl": -1234567.891234, "t0": 1797959305882, "t1": 1797959305882, "n": "n" * 130, "exp": "2026-12-29",
                 "expLabel": "29 Dec 26", "kind": "exit_all", "note": "y" * 150}
        size = len(json.dumps({"journal": [entry] * 5000, "equity": [
            {"t": 1797959305882, "eq": 1234567.89, "real": 1234567.89, "upl": 1234567.89}] * portfolio.MAX_EQUITY}))
        self.assertLess(size, config.MAX_STATE_BYTES)

    def test_bad_input_is_not_echoed_and_never_a_500(self):
        for raw in (b'["hunter2-secret"]', b"[NaN]", b"{bad", b"[" * 5000):
            s, _, b = call("POST", "/api/auth/signup", SAME, raw)
            self.assertIn(s, (400, 422), raw[:20])
            self.assertNotIn(b"hunter2", b)

    def test_api_docs_are_off(self):
        for p in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(call("GET", p)[0], 404)

    def test_malformed_expiry_does_not_crash_the_chain(self):
        exps = expiry.build_expiries([dt.date(2030, 1, 1)], "IN")
        for code in ("999999", "000000", "2026-99-99", "²²²²²²"):
            self.assertEqual(market._pick_expiry(exps, code, BY_SYM["NIFTY"])[0]["code"], "2030-01-01")


class Accounts(Base):
    def test_oversized_credentials_never_reach_the_hash(self):
        with mock.patch.object(auth, "_hash_pw", side_effect=AssertionError("hashed")):
            for u, p in (("bob", "x" * 257), ("u" * 65, "x" * 10), ("bad name", "x" * 10), ("", "")):
                with self.assertRaises(auth.AuthError) as cm:
                    auth.login(u, p, "ip")
                self.assertEqual(cm.exception.status, 401)

    def test_failed_logins_are_throttled_per_username(self):
        with mock.patch.object(auth, "_hash_pw", return_value="x"):
            for _ in range(8):
                with self.assertRaises(auth.AuthError) as cm:
                    auth.login("victim", "wrong-pass", "ip")
                self.assertEqual(cm.exception.status, 401)
            with self.assertRaises(auth.AuthError) as cm:
                auth.login("VICTIM", "wrong-pass", "ip")
        self.assertEqual(cm.exception.status, 429)
        self.assertGreater(cm.exception.retry_after, 0)

    def test_rotating_usernames_hits_the_ip_limit(self):
        with mock.patch.object(auth, "_hash_pw", return_value="x"):
            codes = [post("/api/auth/login", {"username": f"user{i}", "password": "wrong-pass"}, ip="9.9.9.9")[0]
                     for i in range(41)]
            other = post("/api/auth/login", {"username": "user1", "password": "wrong-pass"}, ip="8.8.8.8")[0]
        self.assertEqual((codes[:40], codes[40], other), ([401] * 40, 429, 401))

    def test_guest_and_signup_are_rate_limited(self):
        codes = [post("/api/auth/guest", {})[0] for _ in range(31)]
        self.assertEqual((codes[29], codes[30]), (200, 429))
        with mock.patch.object(auth, "_hash_pw", return_value="x"):
            codes = [post("/api/auth/signup", {"username": f"new_{i}", "password": "long-enough"})[0] for i in range(11)]
        self.assertEqual((codes[9], codes[10]), (200, 429))
        _, h, _ = post("/api/auth/signup", {"username": "new_x", "password": "long-enough"})
        self.assertGreater(int(h["retry-after"]), 0)

    def test_limiter_expires_and_stays_bounded(self):
        lim = RateLimiter(2, 10, max_keys=100)
        self.assertEqual([lim.hit("a", now=t) for t in (0, 1)], [0, 0])
        self.assertGreater(lim.hit("a", now=2), 0)
        self.assertEqual(lim.hit("a", now=11), 0)
        for i in range(1000):
            lim.hit(f"k{i}", now=20)
        self.assertLessEqual(len(lim), 100)

    def test_duplicate_username_is_409_even_in_a_race(self):
        with mock.patch.object(auth, "ITER", 1):
            auth.signup("racer", "plum-orbit-1")
            guest = auth.create_guest()
            for fn in (lambda: auth.signup("RACER", "plum-orbit-2"), lambda: auth.upgrade_guest(guest["id"], "racer", "plum-orbit-2")):
                with self.assertRaises(auth.AuthError) as cm:
                    fn()
                self.assertEqual(cm.exception.status, 409)
            self.assertEqual(auth.login("racer", "plum-orbit-1", "ip")["username"], "racer")

    def test_guest_name_collision_is_retried(self):
        taken = auth.create_guest()["username"].split("_")[1]
        with mock.patch.object(auth.secrets, "token_hex", side_effect=[taken, "feedface"]):
            self.assertEqual(auth.create_guest()["username"], "guest_feedface")

    def test_broken_unicode_does_not_crash(self):
        raw = b'{"username":"uni_1","password":"\\ud800\\ud800\\ud800\\ud800long","display_name":"A\\ud800B"}'
        s, _, b = call("POST", "/api/auth/signup", SAME, raw)
        self.assertEqual((s, json.loads(b)["user"]["display_name"]), (200, "AB"))


def position(**kw):
    return {"id": 1, "u": "NIFTY", "K": 25000, "c": "C", "q": 65, "e": 10.5, "t": 5, "exp": "2030-01-01", **kw}


def desk_state(**kw):
    return {**portfolio.fresh_state("IN"), **kw}


class StateValidation(Base):
    def bad(self, **kw):
        with self.assertRaises(portfolio.StateError, msg=str(kw)[:120]):
            portfolio.validate("IN", desk_state(**kw))

    def test_positions_reject_bad_values(self):
        nan, inf = float("nan"), float("inf")
        for kw in ({"q": nan}, {"q": inf}, {"q": 0}, {"q": None}, {"q": True}, {"q": "x"}, {"q": 10 ** 400}, {"q": 1e300},
                   {"K": -5}, {"K": 0}, {"K": []}, {"e": -1}, {"e": nan}, {"e": None},
                   {"sl": -1}, {"sl": nan}, {"tp": "<b>"}, {"tp": True}, {"id": '"><img src=x>'}, {"id": -1}, {"id": 1e300},
                   {"c": "X"}, {"c": ["C"]}, {"u": "SOL"}, {"t": 1e20},
                   {"exp": ""}, {"exp": "junk"}, {"exp": "999999"}, {"exp": "20300101"}):
            self.bad(pos=[position(**kw)])
        for lev in (0, -5, 1001, nan, '5"><script>'):
            with self.assertRaises(portfolio.StateError):
                portfolio.validate("GL", {**portfolio.fresh_state("GL"), "pos": [position(u="SOL", c="F", lev=lev)]})
        for v in (None, 0, -1, nan):
            self.bad(pendingOrders=[position(targetPx=v)])
        self.bad(cash=nan)
        self.bad(start=0)
        self.bad(uid=-1)
        self.bad(pos={})
        self.bad(journal=[position(pl=inf, x=1)])

    def test_unknown_fields_are_dropped_and_known_ones_kept(self):
        deep = {}
        for _ in range(200):
            deep = {"d": deep}
        st = portfolio.validate("IN", desk_state(pos=[position(evil=deep, sl=5, tp=None, fill="ask", expLabel="1 Jan")], hack=deep))
        self.assertNotIn("hack", st)
        self.assertEqual(st["pos"][0], {"id": 1, "u": "NIFTY", "K": 25000.0, "c": "C", "q": 65.0, "t": 5, "e": 10.5, "sl": 5.0,
                                        "tp": None, "fill": "ask", "exp": "2030-01-01", "expLabel": "1 Jan",
                                        "expTs": expiry.nse_ts(dt.date(2030, 1, 1))})

    def test_validation_is_stable(self):
        """What the server stores must pass its own validation unchanged on the next save."""
        raw = desk_state(pos=[position()], pendingOrders=[position(id=2, targetPx=3)], notices=[{"kind": "settled", "text": "a", "ts": 1}],
                         journal=[position(x=1, pl=-2, t0=1, t1=2, n="Stop-loss hit", kind="stop", note="hi", settled=True, settleSpot=9)])
        once = portfolio.validate("IN", raw)
        self.assertEqual(portfolio.validate("IN", json.loads(json.dumps(once))), once)
        self.assertEqual((once["journal"][0]["kind"], once["journal"][0]["note"]), ("stop", "hi"))

    def test_legacy_records(self):
        ts = expiry.nse_ts(dt.date(2030, 1, 1))
        st = portfolio.validate("IN", desk_state(pos=[position(exp="", expTs=ts)]))
        self.assertEqual((st["pos"][0]["exp"], st["pos"][0]["expTs"]), ("2030-01-01", ts))
        gl = portfolio.validate("GL", {**portfolio.fresh_state("GL"), "pos": [position(u="BTC", exp="261230")]})  # Delta DDMMYY
        self.assertEqual(gl["pos"][0]["expTs"], expiry.code_to_ts("261230", "GL"))
        old = portfolio.validate("IN", desk_state(journal=[{"u": "DELISTED", "c": "C", "K": 1, "q": 1, "e": 1, "x": None, "pl": 2}]))
        self.assertEqual((old["journal"][0]["u"], old["journal"][0]["x"]), ("DELISTED", 0.0))

    def test_text_is_trimmed_and_always_encodable(self):
        st = portfolio.validate("IN", desk_state(journal=[position(x=1, pl=1, n="a\x00b\ud83d" + "z" * 999, note={"x": 1})]))
        j = st["journal"][0]
        self.assertTrue(j["n"].startswith("a bz") and len(j["n"]) == 300)
        json.dumps(st, ensure_ascii=False).encode("utf-8")    # what the HTTP response does
        self.assertNotIn("{", j.get("note", ""))

    def test_database_refuses_non_json_numbers(self):
        uid = auth.create_guest()["id"]
        with self.assertRaises(ValueError):
            portfolio._store(uid, "IN", {**portfolio.fresh_state("IN"), "cash": float("nan")}, None)
        self.assertIsNone(stored(uid, "IN"))

    def test_a_desk_cannot_be_written_directly(self):
        _, h, _ = post("/api/auth/guest", {})
        cookie = {"cookie": h["set-cookie"].split(";")[0]}
        for method in ("PUT", "POST", "PATCH"):
            self.assertIn(call(method, "/api/portfolio/IN", {**SAME, **cookie}, b"{}")[0], (404, 405))


class ExpiryCodes(unittest.TestCase):
    def test_malformed_codes_are_none(self):
        for code in ("999999", "310226", "000000", "20261229", "2026-W01-1", "²²²²²²", "", None, 5, [], "perpetual", "x" * 9999):
            self.assertIsNone(expiry.code_to_ts(code, "IN"), code)
        self.assertEqual(expiry.code_to_ts("2026-12-29", "IN"), expiry.nse_ts(dt.date(2026, 12, 29)))

    def test_expiry_kinds(self):
        fri, sat, last = dt.date(2027, 1, 8), dt.date(2027, 1, 9), dt.date(2027, 1, 29)
        kinds = [e["kind"] for e in expiry.build_expiries([fri, sat, last], "GL", now=0)]
        self.assertEqual(kinds, ["weekly", "daily", "monthly"])
        kinds = [e["kind"] for e in expiry.build_expiries([last, last + dt.timedelta(days=1), last + dt.timedelta(days=2)], "GL", now=0)]
        self.assertEqual(kinds, ["monthly", "daily", "daily"])      # a daily one can be the last of its month
        self.assertEqual(expiry.build_expiries([dt.date(2027, 1, 4), last], "IN", now=0)[0]["kind"], "weekly")


class SettlementReliability(Base):
    def setUp(self):
        super().setUp()
        self.gold = BY_SYM["XAUUSD"]
        with db.tx() as c:
            c.execute("DELETE FROM settlement_prices")
        self.ts = expiry.now_ms() - 3600_000     # an hour ago: spot is not an acceptable substitute

    def test_gold_falls_back_to_yahoo_when_bybit_fails(self):
        for i, bybit in enumerate(({"side_effect": RuntimeError("down")}, {"return_value": None}, {"return_value": -1},
                                   {"return_value": float("nan")})):
            with mock.patch.object(crypto, "index_price_at", **bybit), \
                 mock.patch.object(yahoo, "price_at", return_value=4000.5):
                self.assertEqual(market.settlement_price(self.gold, self.ts + i), (4000.5, "Yahoo GC=F at expiry"))

    def test_no_price_is_not_stored(self):
        with mock.patch.object(crypto, "index_price_at", return_value=0), mock.patch.object(yahoo, "price_at", return_value=None):
            self.assertIsNone(market.settlement_price(self.gold, self.ts))
        self.assertIsNone(db.get_settlement("XAUUSD", self.ts))

    def test_first_stored_price_wins(self):
        def slow(*_a):
            db.put_settlement("XAUUSD", self.ts, 111.0, "other thread")
            return 222.0
        with mock.patch.object(crypto, "index_price_at", side_effect=slow):
            self.assertEqual(market.settlement_price(self.gold, self.ts), (111.0, "other thread"))

    def _expired_desk(self):
        uid = auth.create_guest()["id"]
        code = (dt.date.today() - dt.timedelta(days=3)).isoformat()
        put(uid, "GL", pos=[position(u="SOL", K=50, q=1, exp=code)])
        return uid

    def test_slow_price_lookup_blocks_nobody(self):
        """While one desk waits on the network for a settlement price, every desk can still save."""
        uid, other = self._expired_desk(), auth.create_guest()["id"]
        started, release = threading.Event(), threading.Event()

        def slow(_inst, _ts):
            started.set()
            release.wait(10)
            return 60.0, "test"
        with mock.patch.object(market, "settlement_price", side_effect=slow):
            t = threading.Thread(target=portfolio.load, args=(uid, "GL"))
            t.start()
            self.assertTrue(started.wait(5))
            done = threading.Event()

            def others():
                portfolio.load(other, "GL")
                with portfolio._lock(uid, "GL"):     # not held during the lookup, not even for the same desk
                    done.set()
            threading.Thread(target=others).start()
            free = done.wait(5)
            release.set()
            t.join(5)
        self.assertTrue(free)
        st = stored(uid, "GL")
        self.assertEqual((st["pos"], st["journal"][0]["x"]), ([], 10.0))

    def test_concurrent_loads_settle_once(self):
        uid = self._expired_desk()
        with mock.patch.object(market, "settlement_price", return_value=(60.0, "test")):
            ts = [threading.Thread(target=portfolio.load, args=(uid, "GL")) for _ in range(8)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        st = stored(uid, "GL")
        self.assertEqual((len(st["journal"]), st["cash"]), (1, 10_010.0))

    def test_background_pass_only_opens_desks_that_are_due(self):
        with db.tx() as c:
            c.execute("DELETE FROM portfolios")
        due, later = self._expired_desk(), auth.create_guest()["id"]
        put(later, "IN", pos=[position()])
        self.assertEqual({u for u, _ in db.portfolios_due(expiry.now_ms())}, {due})
        with mock.patch.object(market, "settlement_price", return_value=(60.0, "test")):
            self.assertEqual(portfolio.settle_all(), 1)
        self.assertEqual(db.portfolios_due(expiry.now_ms()), [])

    def _old_database(self, desks):
        """A database as the version of December 2026 left it: everything about a desk in one JSON text."""
        path = Path(tempfile.mkdtemp()) / "old.db"
        c = sqlite3.connect(path)
        c.executescript("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE, display_name TEXT NOT NULL, "
                        "pw_hash TEXT, pw_salt TEXT, is_guest INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);"
                        "CREATE TABLE portfolios (user_id INTEGER, desk TEXT, state_json TEXT, updated_at INTEGER, PRIMARY KEY (user_id, desk));"
                        "INSERT INTO users(id, username, display_name, created_at) VALUES (1, 'ann', 'Ann', 5), (2, 'bob', 'Bob', 5);")
        c.executemany("INSERT INTO portfolios VALUES (?,?,?,0)", [(u, d, json.dumps(st)) for u, d, st in desks])
        c.commit()
        c.close()
        return path

    def _with(self, path):
        for p in (mock.patch.object(config, "DB_PATH", path), mock.patch.object(db, "_ready", False)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(db.close)
        db.init()

    def test_old_database_is_upgraded_in_place(self):
        trades = [{"id": i, "u": "NIFTY", "c": "C", "K": 25000, "q": 65, "e": 1, "x": 2, "pl": i / 4, "t0": i, "t1": 1000 + i, "n": "₹"} for i in range(1, 5001)]
        path = self._old_database([
            (1, "IN", {"cash": 7, "start": 10, "rev": 41, "jv": 3, "ev": 2, "v": 3, "keys": ["k"], "imported": True, "pos": [position(sl=5)], "journal": trades,
                       "equity": [{"t": 2, "eq": 1.5}, {"t": 1, "eq": 1}, {"t": 2, "eq": 1.25}]}),
            (1, "GL", {"cash": 7}), (2, "IN", {"cash": 9, "pos": [position(), position(q="broken")], "journal": None}), (99, "IN", {"cash": 1})])
        self._with(path)
        st = stored(1, "IN")
        self.assertEqual((st["cash"], st["rev"], st["jv"], st["ev"], st["jn"], st["en"], st["et"], st["keys"], st["imported"]), (7, 41, 3, 2, 5000, 2, 2, ["k"], True))
        self.assertEqual([j["id"] for j in st["journal"]], list(range(1, 5001)))
        self.assertEqual([e["eq"] for e in st["equity"]], [1, 1.25])
        self.assertEqual((set(stored(1, "GL")), stored(1, "GL")["cash"]), (set(portfolio.fresh_state("GL")), 7))
        self.assertEqual((stored(2, "IN")["cash"], len(stored(2, "IN")["pos"])), (9, 2))      # a damaged record is kept, not dropped
        self.assertEqual([(u, d) for u, d, *_ in db.watched()], [(1, "IN")])                   # indexed for the background loops
        self.assertEqual({(u, d) for u, d, _ in db.desks_with_positions()}, {(1, "IN"), (2, "IN")})
        with db.tx() as c:
            self.assertEqual((c.execute("PRAGMA user_version").fetchone()[0], c.execute("PRAGMA foreign_key_check").fetchall()), (1, []))
        copy = sqlite3.connect(path.with_name("old-before-v1.db"))      # the original is still there
        self.assertEqual(len(json.loads(copy.execute("SELECT state_json FROM portfolios WHERE user_id=1 AND desk='IN'").fetchone()[0])["journal"]), 5000)
        copy.close()

    def test_upgrade_happens_once_and_completely(self):
        path = self._old_database([(1, "IN", {"cash": 7, "journal": [{"id": 1, "u": "NIFTY", "c": "C", "pl": 5, "t1": 9}]})])
        with mock.patch.object(portfolio, "index", side_effect=RuntimeError("power cut")), self.assertRaises(RuntimeError):
            self._with(path)
        c = sqlite3.connect(path)      # nothing half done
        self.assertEqual((json.loads(c.execute("SELECT state_json FROM portfolios").fetchone()[0])["cash"], c.execute("SELECT COUNT(*) FROM journal").fetchone()[0],
                          c.execute("PRAGMA user_version").fetchone()[0]), (7, 0, 0))
        c.close()
        self._with(path)
        first = stored(1, "IN")
        db._ready = False
        db.init()      # a second start changes nothing
        self.assertEqual((stored(1, "IN"), first["jn"]), (first, 1))

    def test_a_newer_database_is_not_touched(self):
        path = self._old_database([])
        c = sqlite3.connect(path)
        c.execute("PRAGMA user_version = 99")
        c.close()
        with self.assertRaisesRegex(SystemExit, "newer version"):
            self._with(path)

    def test_shutdown_waits_for_the_settlement_task(self):
        async def run():
            before = asyncio.all_tasks()
            with mock.patch.object(portfolio, "settle_all", return_value=0):
                async with server.lifespan(server.app):
                    await asyncio.sleep(0.05)
            return asyncio.all_tasks() - before
        self.assertEqual(asyncio.run(run()), set())


class Providers(Base):
    HEAD = "UNDERLYING ,SYMBOL ,DEC-26 ,JAN-27 ,FEB-27\n"

    def test_lot_file_is_read_by_its_headings(self):
        text = (self.HEAD + "NIFTY 50 ,NIFTY ,65 ,65 ,75\nNEW ,NEWIDX , ,120 ,120\n"
                "Derivatives on Individual Securities,Symbol ,DEC-26 ,JAN-27 ,FEB-27\nTCS LTD ,TCS ,175 ,175 ,175\nBad ,BAD ,x ,- ,\n")
        self.assertEqual(nse.parse_lots(text), {"NIFTY": 65.0, "NEWIDX": 120.0, "TCS": 175.0})
        moved = "SERIES,SYMBOL,ISIN,UNDERLYING,DEC-26\n1,NIFTY,999,NIFTY 50,65\n"
        self.assertEqual(nse.parse_lots(moved), {"NIFTY": 65.0})
        self.assertEqual(nse.parse_lots("<html>blocked</html>"), {})

    def test_junk_feed_values_do_not_crash_a_chain(self):
        q = {"ltp": 10, "bid": "-", "ask": float("inf"), "iv": "NaN", "oi": "-", "volume": None, "chg_pct": "n/a", "delta": "x"}
        exps = expiry.build_expiries([dt.date(2030, 1, 1)], "IN")
        body = market._assemble(BY_SYM["NIFTY"], 100.0, exps, exps[0], {100.0: {"C": q}}, 0.2, 1, 5)
        c = body["rows"][0]["C"]
        self.assertEqual((c["bid"], c["ask"], c["oi"], c["chg_pct"], c["src"]["greeks"]), (None, None, None, None, "model"))
        json.dumps(body, allow_nan=False)
        self.assertEqual(market._finite("1.5"), 1.5)

    def test_secrets_never_reach_error_messages(self):
        with mock.patch.object(config, "TWELVE_DATA_KEY", "s3cr3t-key"):
            err = RuntimeError("404 for url: https://api.twelvedata.com/price?symbol=XAU/USD&apikey=s3cr3t-key and s3cr3t-key")
            self.assertNotIn("s3cr3t", net.safe_error(err))
            with db.tx() as c:
                c.execute("DELETE FROM last_prices")
            with mock.patch.object(crypto, "twelvedata_xau", side_effect=err), \
                 mock.patch.object(crypto, "perp_ticker", side_effect=RuntimeError("down")), \
                 mock.patch.object(yahoo, "quote_price", side_effect=RuntimeError("down")):
                with self.assertRaises(market.NoData) as cm:
                    market.get_spot(BY_SYM["XAUUSD"])
        self.assertNotIn("s3cr3t", str(cm.exception))

    def test_perp_mark_falls_back_to_delta(self):
        fresh = {"mark": 57.0, "fetched": 1, "stale": False}
        with mock.patch.object(crypto, "perp_ticker", side_effect=RuntimeError("down")), \
             mock.patch.object(crypto, "delta_perp", return_value=fresh) as d:
            info = market.perp_info(BY_SYM["SOL"])
            d.assert_called_once_with("SOLUSD", config.SPOT_TTL)
        self.assertEqual((info["mark"], info["venue"]), (57.0, "Delta India"))
        old = {"mark": 56.0, "fetched": 1, "stale": True}
        with mock.patch.object(crypto, "perp_ticker", return_value=old), \
             mock.patch.object(crypto, "delta_perp", side_effect=RuntimeError("down")):
            info = market.perp_info(BY_SYM["SOL"])
        self.assertEqual((info["mark"], info["venue"], info["stale"]), (56.0, "Bybit", True))

    GROWW = {"underlying_ltp": 80000.0, "strikes": {str(k): {
        "CE": {"ltp": 300.0, "open_interest": 10, "volume": 5, "greeks": {"iv": 12.5}},
        "PE": {"ltp": 290.0, "open_interest": 11, "volume": 6, "greeks": {"iv": 13.0}}} for k in (79900, 80000, 80100)}}

    def test_groww_is_off_without_credentials(self):
        with mock.patch.object(config, "GROWW_ACCESS_TOKEN", ""), mock.patch.object(config, "GROWW_API_KEY", ""):
            self.assertFalse(groww.enabled())
            self.assertRaises(net.UpstreamError, groww.chain, BY_SYM["SENSEX"], dt.date(2030, 1, 1), 1)

    def test_groww_gives_sensex_a_live_chain(self):
        asked = []

        def answer(path, params, *_a):
            asked.append(path)
            return {"expiries": ["2030-01-03"]} if "expiries" in path else {} if "ltp" in path else self.GROWW
        with mock.patch.object(config, "GROWW_ACCESS_TOKEN", "tok"), mock.patch.object(groww, "_get", answer), \
             mock.patch.object(yahoo, "quote_price", side_effect=RuntimeError("down")), mock.patch.object(yahoo, "prev_close", return_value=79000.0):
            ch = market.get_chain(BY_SYM["SENSEX"])
        self.assertEqual((ch["live"], ch["venue"], ch["spot"], len(ch["rows"]), ch["prev_close"]), (True, "BSE via Groww", 80000.0, 3, 79000.0))
        atm = next(r for r in ch["rows"] if r["k"] == 80000)
        self.assertEqual((atm["C"]["bid"], atm["C"]["src"]["mark"], atm["C"]["src"]["iv"]), (None, "last", "price"))
        self.assertEqual(atm["C"]["iv"], atm["P"]["iv"])      # from the prices, not Groww's own 12.5 and 13
        self.assertIn("option-chain/exchange/BSE/underlying/SENSEX", asked)


class OpenInterest(Base):
    @staticmethod
    def q(oi, chg=None):
        return {"oi": oi, "oi_chg": chg, "ltp": 1}

    def test_summary(self):
        quotes = {90.0: {"C": self.q(10, 1), "P": self.q(50, 5)}, 100.0: {"C": self.q(30, -4), "P": self.q(40, 2)},
                  110.0: {"C": self.q(60, 8), "P": self.q(10, -1)}}
        s = market.oi_summary(quotes)
        self.assertEqual((s["calls"], s["puts"], s["pcr"], s["strikes"]), (100, 100, 1.0, 3))
        self.assertEqual((s["top_call"], s["top_put"], s["calls_chg"], s["puts_chg"]), (110, 90, 5, 6))
        # buyers receive 90: 40*10 + 10*20 = 600 | 100: 10*10 + 10*10 = 200 | 110: 10*20 + 30*10 = 500
        self.assertEqual(s["max_pain"], 100)

    def test_missing_or_junk_is_never_estimated(self):
        for quotes in ({}, {100.0: {"C": {"ltp": 5}}}, {100.0: {"C": self.q(0), "P": self.q(0)}},
                       {100.0: {"C": self.q("-"), "P": self.q(float("nan"))}}, {100.0: {"C": self.q(-5)}}):
            self.assertIsNone(market.oi_summary(quotes))
        s = market.oi_summary({100.0: {"P": self.q(7)}})
        self.assertEqual((s["pcr"], s["top_call"], s["calls_chg"], s["max_pain"]), (None, None, None, 100))

    def test_covers_strikes_outside_the_window(self):
        quotes = {float(k): {"C": self.q(1), "P": self.q(2)} for k in range(50, 151)}
        exps = expiry.build_expiries([dt.date(2030, 1, 1)], "IN")
        body = market._assemble(BY_SYM["NIFTY"], 100.0, exps, exps[0], quotes, 0.2, 1, 5)
        self.assertEqual((len(body["rows"]), body["oi"]["strikes"], body["oi"]["calls"]), (11, 101, 101))

    def test_model_chain_has_none(self):
        exps = expiry.build_expiries([dt.date(2030, 1, 1)], "IN")
        self.assertIsNone(market._assemble(BY_SYM["SENSEX"], 100.0, exps, exps[0], {}, 0.2, 1, 5)["oi"])


if __name__ == "__main__":
    unittest.main()
