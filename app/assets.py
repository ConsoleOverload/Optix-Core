"""Static files under a versioned path (/s/<version>/...), so a browser can keep them forever and a
repeat visit downloads only the page itself. The version is taken from the files' sizes and times:
edit any file and every page asks for the new path. Module imports are relative, so they follow."""
import hashlib
import mimetypes
import os
import re
import threading
import time

from starlette.responses import HTMLResponse
from starlette.staticfiles import StaticFiles

from . import config

mimetypes.add_type("application/manifest+json", ".webmanifest")
_lock = threading.Lock()
_state = {"checked": 0.0, "version": "", "pages": {}}
CLASSIC = {"theme.js", "login.js"}     # plain scripts; everything else in static/js is a module of the app


def version() -> str:
    """Fingerprint of the static folder, looked at no more than once a second."""
    with _lock:
        now = time.monotonic()
        if not _state["version"] or now - _state["checked"] > 1:
            sig = "|".join(f"{p.relative_to(config.STATIC_DIR)}:{st.st_size}:{st.st_mtime_ns}"
                           for p in sorted(config.STATIC_DIR.rglob("*")) if p.is_file() for st in [os.stat(p)])
            v = hashlib.sha256(sig.encode()).hexdigest()[:12]
            if v != _state["version"]:
                _state.update(version=v, pages={})
            _state["checked"] = now
        return _state["version"]


def page(name: str) -> HTMLResponse:
    """An HTML page pointing at the current versioned files. The app page also lists its modules, so
    the browser fetches them together instead of discovering them one import at a time."""
    v = version()
    html = _state["pages"].get(name)
    if html is None:
        html = (config.STATIC_DIR / name).read_text(encoding="utf-8")
        if 'type="module"' in html:
            mods = sorted(p.name for p in (config.STATIC_DIR / "js").glob("*.js") if p.name not in CLASSIC)
            links = "\n".join(f'<link rel="modulepreload" href="/static/js/{m}">' for m in mods)
            html = html.replace("</head>", links + "\n</head>", 1)
        html = re.sub(r'(href|src)="/static/', rf'\1="/s/{v}/', html)
        _state["pages"][name] = html
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def immutable(path: str) -> bool:
    return path.startswith(f"/s/{version()}/")


class Versioned(StaticFiles):
    """Serves /s/<anything>/file from the static folder; only the current version is cached for good."""

    def get_path(self, scope) -> str:
        return os.path.join(*(super().get_path(scope).split(os.sep)[1:] or ["."]))
