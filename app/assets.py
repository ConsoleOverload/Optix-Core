"""Static files, read into memory and compressed once, under a versioned path (/s/<version>/...). A browser
can keep them for ever, so a repeat visit downloads only the page itself. The version is a fingerprint of
the files: edit any of them and every page asks for the new path. Module imports are relative, so they
follow."""
import gzip
import hashlib
import mimetypes
import re
import threading
import time
from typing import Dict, NamedTuple, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import config

mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("text/javascript", ".js")      # Windows can have another idea of it in the registry
TEXT = (".js", ".css", ".html", ".svg", ".webmanifest", ".txt")
IMPORT = re.compile(r"(?:\bfrom|^import)\s*'\./([\w-]+\.js)'", re.M)      # not import(...): those load on demand


class File(NamedTuple):
    type: str
    raw: bytes
    packed: Optional[bytes]      # gzip, for text
    etag: str


class Site:
    """Every static file as it was at one moment."""

    def __init__(self, signature: str):
        self.signature, self.files, self.pages = signature, {}, {}
        for p in config.STATIC_DIR.rglob("*"):
            if p.is_file():
                raw = p.read_bytes()
                self.files[p.relative_to(config.STATIC_DIR).as_posix()] = File(
                    mimetypes.guess_type(p.name)[0] or "application/octet-stream", raw,
                    gzip.compress(raw, 9, mtime=0) if p.suffix in TEXT else None, f'"{hashlib.sha256(raw).hexdigest()[:16]}"')
        self.version = hashlib.sha256("".join(f"{k}{f.etag}" for k, f in sorted(self.files.items())).encode()).hexdigest()[:12]

    def modules(self) -> list:
        """main.js and every module it imports, directly or through others."""
        todo, seen = ["main.js"], []
        while todo:
            m = todo.pop()
            if m not in seen and f"js/{m}" in self.files:
                seen.append(m)
                todo += IMPORT.findall(self.files[f"js/{m}"].raw.decode())
        return sorted(seen)

    def page(self, name: str) -> File:
        """An HTML page pointing at the versioned files. The app page also lists the modules it starts with,
        so the browser fetches them together instead of discovering them one import at a time."""
        if name not in self.pages:
            html = self.files[name].raw.decode()
            if 'type="module"' in html:
                links = "\n".join(f'<link rel="modulepreload" href="/static/js/{m}">' for m in self.modules())
                html = html.replace("</head>", links + "\n</head>", 1)
            raw = re.sub(r'(href|src)="/static/', rf'\1="/s/{self.version}/', html).encode()
            self.pages[name] = File("text/html; charset=utf-8", raw, gzip.compress(raw, 9, mtime=0), "")
        return self.pages[name]


_lock = threading.Lock()
_site: Optional[Site] = None
_checked = 0.0


def site(look: bool = False) -> Site:
    """The files in use. look: see whether they have changed on disk, at most once a second."""
    global _site, _checked
    if _site is None or (look and time.monotonic() - _checked > 1):
        with _lock:
            sig = "|".join(f"{p}:{st.st_size}:{st.st_mtime_ns}" for p in sorted(config.STATIC_DIR.rglob("*")) if p.is_file() for st in [p.stat()])
            if _site is None or _site.signature != sig:
                _site = Site(sig)
            _checked = time.monotonic()
    return _site


def immutable(path: str) -> bool:
    return path.startswith(f"/s/{site().version}/")


def _send(request: Request, f: File, headers: Dict[str, str]) -> Response:
    if f.packed and "gzip" in request.headers.get("accept-encoding", ""):
        return Response(f.packed, media_type=f.type, headers={**headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(f.raw, media_type=f.type, headers={**headers, "Vary": "Accept-Encoding"})


def page(request: Request, name: str) -> Response:
    return _send(request, site(look=True).page(name), {"Cache-Control": "no-store"})


async def serve(request: Request) -> Response:
    """/s/<version>/<file> and /static/<file>. Only the current version is cached for good (security.py)."""
    f = site().files.get(request.path_params["path"])
    if not f:
        return JSONResponse({"detail": "Not Found"}, 404)
    if request.headers.get("if-none-match") == f.etag:
        return Response(status_code=304, headers={"ETag": f.etag})
    return _send(request, f, {"ETag": f.etag})
