"""Shared HTTP session, TTL cache with stale fallback, and per-provider circuit breakers."""
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

_local = threading.local()


def session() -> requests.Session:
    """One requests.Session per worker thread (Session is not guaranteed thread-safe)."""
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept": "application/json,text/plain,*/*"})
        _local.s = s
    return s


def get_json(url: str, params: Optional[dict] = None, timeout: float = 8, headers: Optional[dict] = None) -> Any:
    r = session().get(url, params=params, timeout=timeout, headers=headers)
    r.raise_for_status()
    return r.json()


class UpstreamError(Exception):
    pass


class Breaker:
    """Skip a provider for `cooldown` seconds after `threshold` consecutive failures."""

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
            self.last_error = f"{type(err).__name__}: {err}"[:200]
            if self.fails >= self.threshold:
                self.open_until = time.time() + self.cooldown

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


class TTLCache:
    """get(key, ttl, fn): fresh value if younger than ttl; otherwise recompute.
    If recompute fails and a value younger than `stale_ttl` exists, it is returned with stale=True.
    Concurrent callers for the same key wait for one fetch (no stampede on upstream APIs)."""

    def __init__(self):
        self._data: Dict[Any, Tuple[float, Any]] = {}
        self._locks: Dict[Any, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock_for(self, key) -> threading.Lock:
        with self._guard:
            lk = self._locks.get(key)
            if lk is None:
                lk = self._locks[key] = threading.Lock()
            return lk

    def peek(self, key) -> Optional[Tuple[float, Any]]:
        return self._data.get(key)

    def get(self, key, ttl: float, fn: Callable[[], Any], stale_ttl: float = 900) -> Tuple[Any, bool]:
        hit = self._data.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1], False
        with self._lock_for(key):
            hit = self._data.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1], False
            try:
                val = fn()
            except Exception:
                if hit and time.time() - hit[0] < stale_ttl:
                    return hit[1], True
                raise
            self._data[key] = (time.time(), val)
            return val, False


CACHE = TTLCache()
