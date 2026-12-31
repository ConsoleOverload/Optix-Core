"""Outgoing HTTP: pooled connections, a TTL cache with stale fallback, per-provider circuit breakers and budgets."""
import re
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from http.cookiejar import DefaultCookiePolicy
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from . import config

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json,text/plain,*/*"})
    s.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))      # keeps none, so threads can share it
    s.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))
    return s


# One set of open connections for every thread: a new secure connection costs 100-200 ms.
_session = _new_session()


def get(url: str, **kw) -> requests.Response:
    try:
        return _session.get(url, **kw)
    except requests.ConnectionError as e:
        if "RemoteDisconnected" in repr(e) or "ConnectionResetError" in repr(e):
            return _session.get(url, **kw)      # an idle connection the other side had just closed
        raise


def post(url: str, **kw) -> requests.Response:
    return _session.post(url, **kw)


def quoted(text: str) -> str:
    """Text as one piece of a path: M&M -> M%26M."""
    return quote(text, safe="")


def get_json(url: str, params: Optional[dict] = None, timeout: float = 8, headers: Optional[dict] = None) -> Any:
    r = get(url, params=params, timeout=timeout, headers=headers)
    r.raise_for_status()
    return r.json()


_ahead = ThreadPoolExecutor(max_workers=16, thread_name_prefix="ahead")


def ahead(*jobs: Callable[[], Any]) -> None:
    """Start calls whose values will be needed in a moment, so that they overlap instead of queueing. The
    same call made later finds its value in the cache, or waits for the one already under way."""
    def quiet(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001 - whoever needs the value will see the error
            pass
    for fn in jobs:
        try:
            _ahead.submit(quiet, fn)
        except RuntimeError:      # shutting down
            return


class UpstreamError(Exception):
    pass


SECRETS = set()      # the day's access tokens, which providers/ adds as it gets them


def safe_error(err: object) -> str:
    """Error text fit for logs and API responses. HTTP errors quote the full URL, whose query string
    can hold an API key, so query strings and every credential are removed."""
    text = re.sub(r"\?[^\s'\")]*", "", str(err))
    for secret in sorted(SECRETS | config.credentials(), key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    return text[:200]


class Pace:
    """A budget of requests to one provider: at most n in any `seconds`, for each (n, seconds) given. It stays below
    the limits the provider publishes, because going over them repeatedly gets an address or an account blocked."""

    def __init__(self, *limits: Tuple[int, float]):
        self.limits, self._at, self._lock = limits, deque(maxlen=max(n for n, _ in limits)), threading.Lock()

    def _free_in(self, now: float) -> float:
        """Seconds until another request fits."""
        at = self._at
        return max((at[-n] + span - now for n, span in self.limits if len(at) >= n), default=0.0)

    def take(self, patience: float = 0.0) -> None:
        """Wait for a turn, up to `patience` seconds, or refuse."""
        until = time.monotonic() + patience
        while True:
            with self._lock:
                now = time.monotonic()
                wait = self._free_in(now)
                if wait <= 0:
                    self._at.append(now)
                    return
            if now + wait > until:
                raise UpstreamError("the request budget for this provider is used up for the moment")
            time.sleep(min(wait, 0.25))


def _refused(err: Exception) -> bool:
    """The provider answered, and does not want more requests: unlike a slow answer, no reason to ask again soon."""
    return getattr(getattr(err, "response", None), "status_code", None) in (401, 403, 429)


class Breaker:
    """Skip a provider after `threshold` consecutive failures. The first pause is FIRST seconds and each further
    failure doubles it, up to `cooldown`: a slow moment costs seconds, a long outage is not hammered. A provider
    that refuses requests is left alone for the whole `cooldown` at once."""

    FIRST = 5

    def __init__(self, name: str, threshold: int = 2, cooldown: float = 60):
        self.name, self.threshold, self.cooldown = name, threshold, cooldown
        self.fails = 0
        self.open_until = 0.0
        self.last_error = ""
        self._lock = threading.Lock()

    def available(self) -> bool:
        return time.time() >= self.open_until

    def ok(self) -> None:
        with self._lock:
            self.fails = 0
            self.open_until = 0.0

    def fail(self, err: Exception) -> None:
        with self._lock:
            self.fails += 1
            self.last_error = f"{type(err).__name__}: {safe_error(err)}"[:200]
            if self.fails >= self.threshold:
                pause = self.cooldown if _refused(err) else min(self.cooldown, self.FIRST * 2 ** min(self.fails - self.threshold, 10))
                self.open_until = time.time() + pause

    def call(self, fn: Callable[[], Any]) -> Any:
        if not self.available():
            raise UpstreamError(f"{self.name} temporarily skipped after errors ({self.last_error})")
        try:
            out = fn()
        except Exception as e:  # noqa: BLE001 - we re-raise after recording
            self.fail(e)
            raise
        self.ok()
        return out

    def status(self) -> dict:
        return {"name": self.name, "available": self.available(), "fails": self.fails,
                "last_error": self.last_error}


BREAKERS: Dict[str, Breaker] = {}


def breaker(name: str, **kw) -> Breaker:
    if name not in BREAKERS:
        BREAKERS[name] = Breaker(name, **kw)
    return BREAKERS[name]


class Hit(NamedTuple):
    value: Any
    stale: bool      # True when the upstream call failed and an older cached value was served
    at: float        # epoch seconds when `value` was fetched from upstream

    @property
    def at_ms(self) -> int:
        return int(self.at * 1000)


class _Slot:
    """One cached value. The lock is held by whoever is fetching a newer one."""
    __slots__ = ("lock", "hit", "keep", "job")

    def __init__(self):
        self.lock = threading.Lock()
        self.hit: Optional[Tuple[float, Any]] = None      # (fetched at, value): replaced whole, so read without the lock
        self.keep = 0.0
        self.job: Optional[Future] = None


class TTLCache:
    """fetch(key, ttl, fn): fresh value if younger than ttl; otherwise recompute.
    Concurrent callers for the same key share one fetch (no stampede on upstream APIs).
    Just after expiry (within REFRESH_AHEAD of the ttl) the previous value is served at once and
    refreshed in the background, so a page that keeps polling never waits for an exchange.
    Later than that, a value younger than `stale_ttl` is still at hand: the new one gets PATIENCE seconds,
    then the old one is returned with stale=True. A slow or failing exchange therefore never freezes a page.
    The returned Hit carries the fetch time so callers can report data freshness honestly.
    Values too old to be served even as stale are forgotten, so memory follows what is being looked at."""

    REFRESH_AHEAD = 0.75
    PATIENCE = 2.5

    def __init__(self):
        self._pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="refresh")
        self._slots: Dict[Any, _Slot] = {}
        self._guard = threading.Lock()
        self._swept = time.time()

    def _slot(self, key) -> _Slot:
        slot = self._slots.get(key)
        if slot is None:
            with self._guard:
                slot = self._slots.setdefault(key, _Slot())
        return slot

    def __len__(self) -> int:
        return len(self._slots)

    def peek(self, key) -> Optional[Tuple[float, Any]]:
        """(fetched at, value) if there is one, however old."""
        slot = self._slots.get(key)
        return slot.hit if slot else None

    def waits(self, key, ttl: float) -> bool:
        """Whether a fetch of this key would have to wait for the network."""
        hit = self.peek(key)
        return not hit or time.time() - hit[0] >= ttl * (1 + self.REFRESH_AHEAD)

    def fetch(self, key, ttl: float, fn: Callable[[], Any], stale_ttl: float = 900) -> Hit:
        slot = self._slot(key)
        slot.keep = max(stale_ttl, ttl * (1 + self.REFRESH_AHEAD))
        hit = slot.hit
        age = time.time() - hit[0] if hit else float("inf")
        if age < ttl:
            return Hit(hit[1], False, hit[0])
        if age < ttl * (1 + self.REFRESH_AHEAD):
            self._refresh(slot, fn)
            return Hit(hit[1], False, hit[0])
        if age < stale_ttl:
            job = self._refresh(slot, fn)
            if job:
                wait([job], timeout=self.PATIENCE)
            new = slot.hit
            return Hit(new[1], new is hit, new[0])
        with slot.lock:
            if slot.hit is not hit:      # somebody fetched it while this caller waited
                return Hit(slot.hit[1], False, slot.hit[0])
            slot.hit = (time.time(), fn())
            hit = slot.hit
        self._sweep()
        return Hit(hit[1], False, hit[0])

    def _refresh(self, slot: _Slot, fn) -> Optional[Future]:
        """Fetch a new value in the background, unless that is already happening."""
        if not slot.lock.acquire(blocking=False):
            return slot.job

        def run():
            try:
                slot.hit = (time.time(), fn())
            except Exception:  # noqa: BLE001 - the old value stays, and is reported as stale once it is
                pass
            finally:
                slot.lock.release()
            self._sweep()
        try:
            slot.job = self._pool.submit(run)
        except RuntimeError:   # shutting down
            slot.lock.release()
            return None
        return slot.job

    def _sweep(self) -> None:
        now = time.time()
        if now - self._swept < 60:
            return
        self._swept = now
        with self._guard:
            for key, slot in list(self._slots.items()):
                if slot.hit and now - slot.hit[0] > slot.keep and not slot.lock.locked():
                    del self._slots[key]

    def get(self, key, ttl: float, fn: Callable[[], Any], stale_ttl: float = 900) -> Tuple[Any, bool]:
        hit = self.fetch(key, ttl, fn, stale_ttl)
        return hit.value, hit.stale


CACHE = TTLCache()
