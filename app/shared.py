"""Finished option chains, shared by everyone looking at the same contract.

Building the answer to /api/chain (merging quotes, pricing, JSON, compression) takes about 2 ms of CPU.
Here it is done once, kept for a second and sent to every viewer; requests that arrive meanwhile wait
for that one instead of starting their own. The work runs in its own threads, so an exchange that hangs
can hold up chains but never sign-ins, orders or anything else.
"""
import asyncio
import hashlib
import json
import struct
import time
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Callable, Optional

from . import db, gamma, market
from .instruments import resolve

KEEP = 1.0             # seconds a finished answer is shared
MOST = 400             # finished answers remembered at once
POOL = ThreadPoolExecutor(max_workers=24, thread_name_prefix="market")      # everything that may wait for an exchange


class Answer:
    """A JSON object compressed once and sent many times, each time with a different last field.

    A gzip stream may end in an uncompressed block, and its checksum can be continued from where it
    stood, so adding the ending costs microseconds and the result is an ordinary gzip file."""
    __slots__ = ("v", "text", "packed", "crc", "at")

    def __init__(self, data: dict):
        text = db.dumps(data)
        self.v = hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()[:12]
        self.text = f'{text[:-1]},"v":"{self.v}",'.encode()
        z = zlib.compressobj(6, zlib.DEFLATED, -15)
        self.packed = b"\x1f\x8b\x08\0\0\0\0\0\0\xff" + z.compress(self.text) + z.flush(zlib.Z_SYNC_FLUSH)
        self.crc = zlib.crc32(self.text)
        self.at = time.monotonic()

    def body(self, ending: bytes, zipped: bool) -> bytes:
        """`ending` completes the object, for example b'"server_time":1}'."""
        if not zipped:
            return self.text + ending
        n = len(ending)
        return b"".join((self.packed, struct.pack("<BHH", 1, n, n ^ 0xFFFF), ending,
                         struct.pack("<II", zlib.crc32(ending, self.crc), (len(self.text) + n) & 0xFFFFFFFF)))


class Shared:
    def __init__(self, build: Callable[..., Answer], keep: float = KEEP, most: int = MOST):
        self._build, self._keep, self._most = build, keep, most
        self._ready: "OrderedDict[tuple, Answer]" = OrderedDict()
        self._jobs: dict = {}

    def ready(self, key: tuple) -> Optional[Answer]:
        hit = self._ready.get(key)
        return hit if hit and time.monotonic() - hit.at < self._keep else None

    async def get(self, *key) -> Answer:
        hit = self.ready(key)
        if hit:
            return hit
        loop = asyncio.get_running_loop()
        job = self._jobs.get((loop, key))
        if job is None:
            job = self._jobs[loop, key] = loop.run_in_executor(POOL, self._build, *key)
            job.add_done_callback(lambda j: self._done(loop, key, j))
        return await asyncio.shield(job)      # one viewer leaving does not stop it for the others

    def _done(self, loop, key, job) -> None:
        self._jobs.pop((loop, key), None)
        if job.cancelled() or job.exception():
            return
        self._ready[key] = job.result()
        self._ready.move_to_end(key)
        while len(self._ready) > self._most or time.monotonic() - next(iter(self._ready.values())).at > 90:
            self._ready.popitem(last=False)

    def clear(self) -> None:
        self._ready.clear()


def _chain(sym: str, expiry: Optional[str], strikes: int, extra: tuple, _version: int = 0) -> Answer:
    data = market.get_chain(resolve(sym), expiry, strikes, extra=extra)
    data.pop("server_time")
    return Answer(data)


@lru_cache(maxsize=32)
def _data(a: Answer) -> dict:
    return json.loads(a.text + b'"server_time":0}')


@lru_cache(maxsize=32)
def changes(old: Answer, new: Answer) -> Optional[str]:
    """What turns the chain `old` into `new`, as the beginning of a JSON object to be completed like Answer.body: {from, v,
    set: {field: value}, rows: [[index, what changed in the call, in the put]]}. None if their strikes differ."""
    a, b = _data(old), _data(new)
    if a.keys() != b.keys() or [r["k"] for r in a["rows"]] != [r["k"] for r in b["rows"]]:
        return None
    news = lambda x, y: {k: v for k, v in y.items() if k not in x or x[k] != v}
    rows = [[i, news(r["C"], s["C"]), news(r["P"], s["P"])] for i, (r, s) in enumerate(zip(a["rows"], b["rows"])) if r != s]
    top = {k: v for k, v in b.items() if k not in ("rows", "v", "server_time") and a[k] != v}
    return db.dumps({"from": old.v, "v": new.v, "set": top, "rows": rows})[:-1] + ","


CHAINS = Shared(_chain)
LIVE = Shared(_chain, 5, 40)      # the same with the number of its prices (upstox_stream.version), for /api/stream
GAMMA = Shared(lambda sym, code: Answer(gamma.exposure(resolve(sym), code)), 8)
TERM = Shared(lambda sym: Answer(gamma.term(resolve(sym))), 60)
