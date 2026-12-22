"""Measure the app over HTTP on synthetic data. Takes about 40 seconds; needs nothing but this repository.

  py bench/run.py [--save FILE] [--compare FILE] [--quick]

For each scenario: p50 / p95 / p99 latency with one client, throughput with 16, and what one request
costs the server: CPU time, SQL statements and database connections.
"""
import argparse
import gzip
import json
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--save")
ap.add_argument("--compare")
ap.add_argument("--quick", action="store_true")
ap.add_argument("--port", type=int, default=8131)
args = ap.parse_args()
SECONDS = 0.5 if args.quick else 1.2


class Client:
    """A keep-alive HTTP/1.1 client light enough not to be what is measured."""

    def __init__(self, token=None):
        self.cookie = f"Cookie: pd_session={token}\r\n" if token else ""
        self.s, self.buf, self.used = None, b"", 0.0

    def req(self, method, path, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        head = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{args.port}\r\nAccept-Encoding: gzip\r\n{self.cookie}"
        if body is not None:
            head += f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
        if time.perf_counter() - self.used > 4:      # the server closes a connection idle for 5 s
            self.s, self.buf = None, b""
        self.used = time.perf_counter()
        if self.s is None:
            self.s = socket.create_connection(("127.0.0.1", args.port), 30)
            self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.s.sendall((head + "\r\n").encode() + data)
        while b"\r\n\r\n" not in self.buf:
            self._more()
        h, self.buf = self.buf.split(b"\r\n\r\n", 1)
        low = h.lower()
        if b"content-length:" in low:
            n = int(re.search(rb"content-length: *(\d+)", low)[1])
            while len(self.buf) < n:
                self._more()
            out, self.buf = self.buf[:n], self.buf[n:]
        else:      # chunked
            out = b""
            while True:
                while b"\r\n" not in self.buf:
                    self._more()
                size, self.buf = self.buf.split(b"\r\n", 1)
                n = int(size, 16)
                while len(self.buf) < n + 2:
                    self._more()
                out, self.buf = out + self.buf[:n], self.buf[n + 2:]
                if not n:
                    break
        return int(h.split(b" ", 2)[1]), out, b"gzip" in low

    def _more(self):
        b = self.s.recv(262144)
        if not b:
            raise ConnectionError("closed")
        self.buf += b

    def json(self, method, path, body=None):
        s, b, gz = self.req(method, path, body)
        return s, json.loads(gzip.decompress(b) if gz else b)


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


admin = Client()
stats = lambda: admin.json("GET", "/__bench/stats")[1]


def drive(make, clients, seconds):
    """make(client index) -> function doing one request and returning its size."""
    lat, size, stop = [], [0], time.perf_counter() + seconds

    def work(i):
        fn, mine = make(i), []
        fn()      # connect first, outside the timing
        while time.perf_counter() < stop:
            a = time.perf_counter()
            size[0] = fn() or size[0]
            mine.append((time.perf_counter() - a) * 1000)
        lat.extend(mine)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(clients)]
    a = time.perf_counter()
    [t.start() for t in ts]
    [t.join() for t in ts]
    return lat, size[0], time.perf_counter() - a


def scenario(name, make, parallel=16):
    before = stats()
    lat, size, _ = drive(make, 1, SECONDS)
    after = stats()
    n = len(lat) + 1
    row = {"n": len(lat), "p50": pct(lat, .5), "p95": pct(lat, .95), "p99": pct(lat, .99), "bytes": size,
           "cpu_ms": (after["cpu"] - before["cpu"]) * 1000 / n, "sql": (after["statements"] - before["statements"]) / n,
           "connects": (after["connects"] - before["connects"]) / n}
    if parallel:
        lat, _, took = drive(make, parallel, SECONDS)
        row.update(rps=len(lat) / took, p99_16=pct(lat, .99))
    RESULT[name] = row


def get(path, token=None, check=200):
    def make(_i):
        c = Client(token)

        def go():
            s, b, _ = c.req("GET", path)
            assert s == check, (path, s, b[:200])
            return len(b)
        return go
    return make


RESULT = {}
t0 = time.perf_counter()
srv = subprocess.Popen([sys.executable, str(HERE / "serve.py"), str(args.port)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
try:
    line = srv.stdout.readline()
    if not line:
        sys.exit("the server did not start:\n" + srv.stderr.read()[-3000:])
    EXP = json.loads(line)["exp"]
    threading.Thread(target=lambda: [None for _ in srv.stderr], daemon=True).start()
    for _ in range(200):
        try:
            admin.req("GET", "/api/config")
            break
        except OSError:
            admin.s = None
            time.sleep(0.05)

    # ---- first request for an instrument nobody has looked at: how many upstream calls does it wait for?
    cold = []
    for sym in ("RELIANCE", "TCS", "INFY", "ITC", "SBIN"):
        c, a = Client(), time.perf_counter()
        c.req("GET", f"/api/chain?sym={sym}")
        cold.append((time.perf_counter() - a) * 1000)
    c, a = Client(), time.perf_counter()
    c.req("GET", "/api/chain?sym=BTC")
    RESULT["cold: NSE stock, first view"] = {"p50": pct(cold[1:], .5), "p95": max(cold)}
    RESULT["cold: BTC, first view"] = {"p50": (time.perf_counter() - a) * 1000}

    # ---- hot paths
    c = Client()
    _, ch = c.json("GET", "/api/chain?sym=NIFTY")
    scenario("chain NIFTY, full", get(f"/api/chain?sym=NIFTY&expiry={EXP}"))

    def same(_i):
        cl, v = Client(), [""]

        def go():
            s, d = cl.json("GET", f"/api/chain?sym=NIFTY&expiry={EXP}&have={v[0]}")
            v[0] = d.get("v", v[0])
        return go
    scenario("chain NIFTY, polling with 'have'", same)
    scenario("chain BTC, full", get("/api/chain?sym=BTC"))
    for who in ("light", "heavy"):
        c = Client(who)
        pf = c.json("GET", "/api/portfolio")[1]["portfolios"]
        q = "&".join(f"{d}={pf[d]['rev']}&h{d}={pf[d].get('h', '')}" for d in ("IN", "GL"))
        scenario(f"sync, nothing new ({who})", get("/api/sync?" + q, who))
        scenario(f"open the app: both desks ({who})", get("/api/portfolio", who), parallel=0)

        def orders(_i, who=who, h=pf["IN"].get("h", "")):
            cl, k = Client(who), [h]
            leg = {"u": "NIFTY", "K": 25450 // 50 * 50, "c": "C", "s": 1, "lots": 1, "exp": EXP}

            def go():
                s, d = cl.json("POST", "/api/orders", {"desk": "IN", "type": "MKT", "legs": [leg], "h": k[0]})
                assert s == 200, d
                k[0] = d["state"]["h"]
                pid = d["state"]["pos"][-1]["id"]
                s, d = cl.json("POST", "/api/positions/exit", {"desk": "IN", "ids": [pid], "h": k[0]})
                assert s == 200, d
                k[0] = d["state"]["h"]
            return go
        scenario(f"buy, then exit ({who})", orders, parallel=0)
    for name, path, n in (("engine: one pass, 300 desks with stops", "engine", 8), ("equity: one pass, 301 desks", "equity", 1)):
        before = stats()
        ms = admin.json("GET", f"/__bench/{path}?n={n}")[1]["ms"]
        after = stats()
        ms = ms[1:] or ms
        RESULT[name] = {"p50": pct(ms, .5), "p95": max(ms), "sql": (after["statements"] - before["statements"]) / n, "connects": (after["connects"] - before["connects"]) / n}

    # ---- first visit: the page and everything it links to, 6 at a time as browsers do
    page = Client("light").req("GET", "/")[1]
    html = (gzip.decompress(page) if page[:2] == b"\x1f\x8b" else page).decode()
    files = sorted(set(re.findall(r'(?:src|href)="(/s/[^"]+\.(?:js|css|webmanifest|png))"', html)))
    before, total, took = stats(), [len(page)], []
    for _ in range(3):
        todo, a = list(files), time.perf_counter()

        def fetcher():
            cl = Client("light")
            while todo:
                try:
                    f = todo.pop()
                except IndexError:
                    return
                total.append(len(cl.req("GET", f)[1]))
        ts = [threading.Thread(target=fetcher) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        took.append((time.perf_counter() - a) * 1000)
    after = stats()
    RESULT["first visit: all files"] = {"p50": pct(took, .5), "bytes": (sum(total) - total[0]) // 3 + total[0], "files": len(files), "cpu_ms": (after["cpu"] - before["cpu"]) * 1000 / 3}

    # ---- one exchange hangs while 60 browsers wait for it: does the rest of the app still answer?
    stocks = [i["sym"] for i in admin.json("GET", "/api/instruments")[1]["instruments"] if i["kind"] == "stock" and "&" not in i["sym"]]
    admin.req("GET", "/__bench/hang?seconds=2")
    waiting = [threading.Thread(target=lambda s=s: Client().req("GET", f"/api/chain?sym={s}"), daemon=True) for s in (stocks[10:] + stocks[10:])[:60]]
    [t.start() for t in waiting]
    lat, stop, c = [], time.perf_counter() + 5, Client("light")
    while time.perf_counter() < stop:
        a = time.perf_counter()
        c.req("GET", "/api/sync?IN=1&GL=1")
        lat.append((time.perf_counter() - a) * 1000)
        time.sleep(0.05)
    admin.req("GET", "/__bench/hang?seconds=0")
    RESULT["sync while NSE hangs"] = {"p50": pct(lat, .5), "p95": pct(lat, .95), "p99": max(lat)}
    [t.join(30) for t in waiting]

    # ---- memory with every instrument looked at once
    syms = [i["sym"] for i in Client().json("GET", "/api/instruments")[1]["instruments"]]
    base = stats()["rss_mb"]
    todo = list(syms)

    def viewer():
        cl = Client()
        while todo:
            try:
                sym = todo.pop()
            except IndexError:
                return
            _, d = cl.json("GET", f"/api/chain?sym={quote(sym, safe='')}")
            for e in d["expiries"][1:3]:
                cl.req("GET", f"/api/chain?sym={quote(sym, safe='')}&expiry={e['code']}")
    ts = [threading.Thread(target=viewer) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    RESULT["memory: all instruments viewed"] = {"mb": stats()["rss_mb"], "added_mb": stats()["rss_mb"] - base}
finally:
    srv.kill()

# what a browser with the Terminal open costs: one chain poll and one sync every 4 seconds
cost = (RESULT["chain NIFTY, polling with 'have'"]["cpu_ms"] + RESULT["sync, nothing new (light)"]["cpu_ms"]) / 4000
RESULT["open browsers one CPU core can serve"] = {"count": 1 / cost}

old = json.loads(Path(args.compare).read_text()) if args.compare else {}
f = lambda v, d=1: "" if v is None else f"{v:,.{d}f}"
cols = [("p50", "p50 ms", 2), ("p95", "p95 ms", 2), ("p99", "p99 ms", 2), ("rps", "req/s x16", 0), ("cpu_ms", "CPU ms", 2), ("sql", "SQL", 1), ("connects", "connects", 1), ("bytes", "bytes", 0)]
print(f"{'':44}" + "".join(f"{c[1]:>13}" for c in cols))
for k, r in RESULT.items():
    if "p50" in r:
        print(f"{k:44}" + "".join(f"{f(r.get(c), d):>13}" for c, _, d in cols))
        if k in old:
            print(f"{'  was':44}" + "".join(f"{f(old[k].get(c), d):>13}" for c, _, d in cols))
    else:
        print(f"{k:44}" + ", ".join(f"{a} {f(v, 0)}" for a, v in r.items()) + (f"   was {', '.join(f(v, 0) for v in old[k].values())}" if k in old else ""))
print(f"\n{time.perf_counter() - t0:.0f} s")
if args.save:
    Path(args.save).write_text(json.dumps(RESULT, indent=1))
