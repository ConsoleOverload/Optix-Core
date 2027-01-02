"""A stand-in for Upstox's live feed on this computer: the same messages over a real WebSocket."""
import json
import struct
import threading

from websockets.sync.server import serve


def _int(n):
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


def f(num, v):
    """One Protobuf field: float -> double, int -> varint, text and bytes -> length and content. Zeros are left out."""
    if isinstance(v, str):
        v = v.encode()
    if isinstance(v, bytes):
        return _int(num << 3 | 2) + _int(len(v)) + v
    if not v:
        return b""
    return _int(num << 3 | 1) + struct.pack("<d", v) if isinstance(v, float) else _int(num << 3) + _int(v)


def trade(ltp, close):
    return f(1, float(ltp)) + f(2, 1740729552723) + f(3, 75) + f(4, float(close))


def index(ltp, close=24900.0):
    return f(1, trade(ltp, close))


def option(ltp, bid, ask, volume=6500, oi=1300.0, close=80.0, iv=.125):
    depth = f(1, 75) + f(2, float(bid)) + f(3, 75) + f(4, float(ask))
    return f(3, f(1, trade(ltp, close)) + f(2, depth) + f(3, f(1, .5) + f(2, -9.0)) + f(4, volume) + f(5, float(oi)) + f(6, iv)) + f(4, 2)


def feed(ticks):
    return f(1, 1) + b"".join(f(2, f(1, k) + f(2, v)) for k, v in ticks.items()) + f(3, 1740729566039)


def status(**segments):
    return f(1, 2) + f(3, 1740729566039) + f(4, b"".join(f(1, f(1, k) + f(2, v)) for k, v in segments.items()))


class Fake:
    """prices: {instrument: message}. Everything subscribed to is sent at once, and again whenever `set` changes it."""

    def __init__(self, prices, segments=None):
        self.prices, self.asked, self.have = dict(prices), [], set()
        self.segments, self.mute = segments or {"NSE_FO": 2, "BSE_FO": 2}, False
        self._ws, self._lock = None, threading.Lock()
        self.server = serve(self._serve, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.server.socket.getsockname()[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _serve(self, ws):
        self._ws, self.have = ws, set()
        ws.send(status(**self.segments))
        for m in ws:
            if not isinstance(m, bytes):      # as Upstox does: requests sent as text are ignored
                continue
            r = json.loads(m)
            self.asked.append(r)
            keys = r["data"]["instrumentKeys"]
            if r["method"] == "unsub":
                self.have -= set(keys)
                continue
            self.have |= set(keys)
            if not self.mute:
                self.send(feed({k: self.prices[k] for k in keys if k in self.prices}))

    def send(self, message):
        with self._lock:
            self._ws.send(message)

    def set(self, ticks):
        self.prices.update(ticks)
        self.send(feed({k: v for k, v in ticks.items() if k in self.have}))

    def close(self):
        self.server.shutdown()
        if self._ws:
            self._ws.close()
