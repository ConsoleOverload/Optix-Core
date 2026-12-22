"""HTTP hardening: same-origin check for writes, request size limits, security headers and a
bounded sliding-window rate limiter. Written as plain ASGI so the size limit also covers bodies
sent without a Content-Length, before any JSON is parsed."""
import json
import threading
import time
from collections import OrderedDict, deque
from typing import Optional
from urllib.parse import urlsplit

from . import assets, config

WRITES = ("POST", "PUT", "PATCH", "DELETE")

# Scripts: our own files, plus the two optional third-party ones (TradingView's chart embed and the
# SheetJS exporter, which is also pinned by an integrity hash). Inline scripts are not allowed.
# Inline styles are, because the TradingView embed and the SVG charts set them.
CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self' https://s3.tradingview.com https://cdn.sheetjs.com",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "frame-src https://*.tradingview.com https://*.tradingview-widget.com",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
))


def security_headers(path: str) -> list:
    h = [
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "same-origin"),
        ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
        ("Content-Security-Policy", CSP),
    ]
    if config.COOKIE_SECURE:
        h.append(("Strict-Transport-Security", "max-age=31536000"))
    if path.startswith("/api/"):
        h.append(("Cache-Control", "no-store"))
    elif assets.immutable(path):
        h.append(("Cache-Control", "public, max-age=31536000, immutable"))
    elif path.startswith(("/static/", "/s/")):
        h.append(("Cache-Control", "no-cache"))  # revalidate (ETag) so edits show up at once
    return [(k.encode("latin-1"), v.encode("latin-1")) for k, v in h]


def cross_origin_reason(headers: dict) -> Optional[str]:
    """Why a state-changing request must be refused, or None if it is same-origin.
    Browsers send Origin and/or Sec-Fetch-Site on every cross-site write. A request carrying none
    of these headers comes from a non-browser client, which has no victim's cookies to abuse."""
    host = (headers.get("host") or "").strip().lower()
    site = (headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return "sec-fetch-site"
    for name in ("origin", "referer"):
        value = headers.get(name)
        if value is None:
            continue
        try:
            netloc = urlsplit(value.strip()).netloc.lower()
        except ValueError:
            netloc = ""
        return None if netloc and netloc == host else name  # Origin decides when present
    return None


def body_limit(path: str) -> int:
    return config.MAX_STATE_BYTES if path.startswith("/api/portfolio") else config.MAX_BODY_BYTES


class Guard:
    """Outermost ASGI middleware."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        extra = security_headers(path)
        replaced = {k.lower() for k, _ in extra}

        async def send_with_headers(msg):
            if msg["type"] == "http.response.start":
                kept = [(k, v) for k, v in msg.get("headers", []) if k.lower() not in replaced]
                msg = {**msg, "headers": kept + extra}
            await send(msg)

        async def refuse(status: int, text: str):
            body = json.dumps({"error": text}).encode()
            await send_with_headers({"type": "http.response.start", "status": status, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})

        if scope["method"] not in WRITES or not path.startswith("/api/"):
            return await self.app(scope, receive, send_with_headers)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if cross_origin_reason(headers):
            return await refuse(403, "cross-origin request blocked")

        limit = body_limit(path)
        declared = headers.get("content-length", "")
        if declared.isascii() and declared.isdigit() and (len(declared) > 15 or int(declared) > limit):
            return await refuse(413, "That request is too large.")
        chunks, size, more = [], 0, True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            chunk = msg.get("body", b"")
            size += len(chunk)
            if size > limit:
                return await refuse(413, "That request is too large.")
            chunks.append(chunk)
            more = msg.get("more_body", False)
        body, sent = b"".join(chunks), False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send_with_headers)


class RateLimiter:
    """Sliding-window counters per key. At most `max_keys` keys are remembered; the least recently
    used are dropped first, so memory stays bounded however many keys an attacker invents."""

    def __init__(self, limit: int, window: float, max_keys: int = 10_000):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self._hits: "OrderedDict[str, deque]" = OrderedDict()
        self._lock = threading.Lock()

    def _live(self, key: str, now: float) -> deque:
        q = self._hits.get(key)
        if q is None:
            return deque()
        while q and now - q[0] >= self.window:
            q.popleft()
        if not q:
            del self._hits[key]
        return q

    def _add(self, key: str, q: deque, now: float) -> None:
        q.append(now)
        self._hits[key] = q
        self._hits.move_to_end(key)
        while len(self._hits) > self.max_keys:
            self._hits.popitem(last=False)

    def wait(self, key: str, now: Optional[float] = None) -> int:
        """Seconds until `key` may act again; 0 if it may act now. Does not count as a hit."""
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._live(key, now)
            return int(self.window - (now - q[0])) + 1 if len(q) >= self.limit else 0

    def record(self, key: str, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._add(key, self._live(key, now), now)

    def hit(self, key: str, now: Optional[float] = None) -> int:
        """Count one action. Returns 0 if allowed, else the seconds to wait (and is not counted)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._live(key, now)
            if len(q) >= self.limit:
                return int(self.window - (now - q[0])) + 1
            self._add(key, q, now)
            return 0

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    def __len__(self) -> int:
        return len(self._hits)
