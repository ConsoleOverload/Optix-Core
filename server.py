"""Paper Desk server.

Pages
  GET  /login                      sign in / sign up / demo
  GET  /                           trading app (redirects to /login without a session)
Market data (public, no login needed)
  GET  /api/config                 starting capital per desk (shown on the sign-in page)
  GET  /api/instruments            indices, global assets and the Nifty 50, charge rates, features switched on
  GET  /api/chain?sym=&expiry=     spot, expiries and a full option chain with Greeks
  GET  /api/stream?sym=&expiry=    the same chain, then each change as it happens (login required; live Upstox feed only)
  GET  /api/quote?sym=             spot (and perp mark where available)
  GET  /api/gamma?sym=&expiry=     dealer gamma by strike, walls, flip level, skew;  /api/term?sym= volatility by expiry
  GET  /api/health                 upstream provider status, and who gives the Indian prices
  GET  /connect/zerodha            the daily sign-in at Zerodha, for whoever sits at the server's own computer
Account (login required)
  POST /api/auth/signup|login|guest|reset|logout|upgrade,  GET /api/auth/me
  GET  /api/account                profile, signed-in devices, recent activity
  POST /api/account/profile|password|recovery|two-step/start|enable|disable|sessions/end|delete
  GET  /api/account/export         everything stored for the account, as JSON
Trading (login required; the server prices and checks everything)
  GET  /api/portfolio              both desks
  POST /api/orders                 market or limit order        /api/orders/cancel
  POST /api/positions/exit         all or part of a position    /api/positions/levels
  POST /api/alerts, /api/journal, /api/desk (reset, capital, charges, risk rules), /api/import
  *    /api/replay/...             practice on past sessions: start, the clock, and the same commands
  GET  /api/sync?IN=&GL=           desks whose revision differs from the one given

Requests that only read the database are answered on the event loop: such a read takes microseconds.
Whatever can wait for an exchange runs in one of two thread pools, one for market data and one for
commands, so a hanging exchange cannot hold up anything else.
"""
import asyncio
import datetime as dt
import html
import json
import logging
import signal
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from typing import Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from app import assets, auth, brokers, config, costs, db, desk, engine, expiry, history, ledger, market, portfolio, replay, shared, tape
from app.instruments import ALL, resolve
from app.net import BREAKERS, safe_error
from app.providers import closes, nse, upstox_stream, zerodha
from app.security import Guard

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("paperdesk")
COMMANDS = ThreadPoolExecutor(max_workers=24, thread_name_prefix="command")


async def _in(pool: ThreadPoolExecutor, fn, *args):
    return await asyncio.get_running_loop().run_in_executor(pool, fn, *args)


def _json(text: str) -> Response:
    """A response that is JSON already."""
    return Response(text, media_type="application/json")


async def _every(seconds, name: str, job):
    """seconds: a number, or a function that says how long to wait this time."""
    while True:
        try:
            n = await run_in_threadpool(job)
            if n:
                log.info("%s: %d event(s)", name, n)
        except Exception as e:  # keep the loop alive
            log.warning("%s loop error: %s", name, e)
        await asyncio.sleep(seconds() if callable(seconds) else seconds)


def _between_orders() -> float:
    """Stops and limit orders are checked every second while prices are streaming in."""
    return min(1.0, config.ORDER_LOOP_SECONDS) if upstox_stream.running() else config.ORDER_LOOP_SECONDS


def _warm_up() -> None:
    insts = [i for i in map(resolve, config.WARM_SYMBOLS) if i]
    for inst in insts:
        with suppress(Exception):      # a feed that is down is reported when somebody asks for it
            market.get_chain(inst)
    if any(i.desk == "IN" for i in insts):
        with suppress(Exception):      # what estimates start from, should a live chain be missing later
            surface_ready = [closes.latest(x) for x in ("NSE", "BSE")]
            log.info("daily closing prices: %s", ", ".join(f"{d.day}" if d else "none" for d in surface_ready))
    if any(i.nse for i in insts):
        with suppress(Exception):
            nse.contract_info("RELIANCE", True)      # the monthly expiries every stock shares


_stopping = threading.Event()


def _hear_stop() -> None:
    """Notice that the server is told to stop. It waits for every open answer first, and a live stream would never end."""
    if threading.current_thread() is not threading.main_thread():
        return
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        before = signal.getsignal(sig) if sig else None
        if callable(before):
            def heard(s, frame, before=before):
                _stopping.set()
                before(s, frame)
            signal.signal(sig, heard)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _hear_stop()
    db.init()
    assets.site()
    shared.POOL.submit(_warm_up)
    tasks = [asyncio.create_task(_every(config.SETTLE_LOOP_SECONDS, "settlement", portfolio.settle_all)),
             asyncio.create_task(_every(_between_orders, "orders", engine.run_once)),
             asyncio.create_task(_every(300, "equity", desk.record_all)),
             asyncio.create_task(_every(60, "tape", tape.record_once)),
             asyncio.create_task(_every(21_600, "tape clean-up", tape.purge)),
             asyncio.create_task(_every(1800, "trades saved", history.keep_trades)),
             asyncio.create_task(_every(43_200, "holidays", market.learn_holidays)),
             asyncio.create_task(_every(3600, "session clean-up", db.purge_sessions)),
             asyncio.create_task(_every(3600, "demo clean-up", auth.purge_guests))]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await run_in_threadpool(upstox_stream.close)
        db.close()


# the interactive API docs are off: they would publish the whole API surface to anyone who can connect
app = FastAPI(title="Paper Desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(Guard)  # same-origin writes, body size limits, security headers
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
app.add_route("/s/{version}/{path:path}", assets.serve)
app.add_route("/static/{path:path}", assets.serve)


@app.exception_handler(auth.AuthError)
async def _auth_err(_req, exc: auth.AuthError):
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse({"error": str(exc), **({"need": exc.need} if exc.need else {})}, status_code=exc.status, headers=headers)


@app.exception_handler(RequestValidationError)
async def _bad_request(_req, exc: RequestValidationError):
    # never echo the input back: it can hold a password, or values that are not valid JSON
    fields = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("loc")})
    return JSONResponse({"error": "The request was not valid" + (f" ({', '.join(fields)})." if fields else ".")},
                        status_code=422)


@app.exception_handler(market.NoData)
async def _no_data(_req, exc: market.NoData):
    return JSONResponse({"error": str(exc)}, status_code=503)


@app.exception_handler(portfolio.StateError)
async def _state_err(_req, exc: portfolio.StateError):
    return JSONResponse({"error": str(exc)}, status_code=422)


async def require_user(request: Request) -> dict:
    user, due = auth.look_up(request)
    if not user:
        raise HTTPException(status_code=401, detail="login required")
    if due:
        await run_in_threadpool(auth.note_use, request)      # a write, so not on the event loop
    return user


# ------------------------------------------------------------------ pages
@app.get("/", include_in_schema=False)
def index(request: Request):
    if not auth.current_user(request):
        return RedirectResponse("/login", status_code=303)
    return assets.page(request, "index.html")


@app.get("/login", include_in_schema=False)
def login_page(request: Request):
    if auth.current_user(request):
        return RedirectResponse("/", status_code=303)
    return assets.page(request, "login.html")


# ------------------------------------------------------------------ market data
@app.get("/api/config")
def public_config():
    return {"start_capital": config.START_CAPITAL, "currencies": {"IN": "INR", "GL": "USD"},
            "server_time": expiry.now_ms()}


INSTRUMENTS = db.dumps({"instruments": [i.public() for i in ALL], "costs": costs.RATES, "features": config.FEATURES})      # never changes while running


@app.get("/api/instruments")
async def instruments():
    return _json(INSTRUMENTS)


def _inst(sym: str):
    inst = resolve(sym)
    if not inst:
        raise HTTPException(status_code=404, detail=f"unknown instrument {sym!r}")
    return inst


def _strikes(text: str) -> tuple:
    out = set()
    for part in text.split(",")[:60]:
        with suppress(ValueError):
            v = float(part)
            if 0 < v < 1e9:
                out.add(v)
    return tuple(sorted(out))


def _answer(request: Request, a: shared.Answer, have: str) -> Response:
    ending = f'"server_time":{expiry.now_ms()}}}'
    if have == a.v:
        return _json('{"same":true,' + ending)
    zipped = "gzip" in request.headers.get("accept-encoding", "")
    return Response(a.body(ending.encode(), zipped), media_type="application/json",
                    headers={"Vary": "Accept-Encoding", **({"Content-Encoding": "gzip"} if zipped else {})})


@app.get("/api/chain")
async def chain(request: Request, sym: str = Query(..., max_length=32), expiry: Optional[str] = Query(None, max_length=16),
                strikes: int = Query(20, ge=5, le=60), ks: str = Query("", max_length=600), have: str = Query("", max_length=16)):
    """ks: comma-separated strikes to include even when they are outside the window around spot.
    have: the `v` of the chain the browser holds. If nothing has changed the answer is just {same: true}."""
    inst = _inst(sym)
    try:
        return _answer(request, await shared.CHAINS.get(inst.sym, expiry, strikes, _strikes(ks)), have)
    except market.NoData as e:
        return JSONResponse({"error": str(e), "sym": inst.sym}, status_code=503)


PUSH_EVERY = 0.5       # seconds between two looks for new prices
BEAT = 5.0             # seconds after which a stream without news says that it is still there
MOST_STREAMS = 12      # for each account: a browser opens one for each window that shows a chain
_streams: Counter = Counter()


@app.get("/api/stream")
async def stream(sym: str = Query(..., max_length=32), expiry_: str = Query(..., alias="expiry", pattern=r"^\d{4}-\d\d-\d\d$"),
                 strikes: int = Query(20, ge=5, le=60), ks: str = Query("", max_length=600), user: dict = Depends(require_user)):
    """Server-sent events: `chain` (as /api/chain gives it), then `change` (shared.changes) whenever a price moves, `beat`
    when none does, and `end` when the live feed no longer serves this chain. The browser then asks for chains again."""
    inst, extra, uid = _inst(sym), _strikes(ks), user["id"]
    if _streams[uid] >= MOST_STREAMS:
        raise HTTPException(status_code=429, detail="too many live streams for this account")

    def event(name: str, data: str) -> str:
        return f'event: {name}\ndata: {data}"server_time":{expiry.now_ms()}}}\n\n'

    async def events():
        _streams[uid] += 1
        try:
            sent, n, spoke = None, None, 0.0
            while not _stopping.is_set() and (now := upstox_stream.version(inst, expiry_)) is not None:
                if now != n:
                    try:
                        a = await shared.LIVE.get(inst.sym, expiry_, strikes, extra, now)
                    except market.NoData:
                        break
                    if b'"stream":true' not in a.text or f'"expiry":"{expiry_}"'.encode() not in a.text:
                        break
                    if sent is None or sent.v != a.v:
                        news = await _in(shared.POOL, shared.changes, sent, a) if sent else None
                        yield event("change", news) if news else event("chain", a.text.decode())
                        spoke = time.monotonic()
                    sent, n = a, now
                elif time.monotonic() - spoke > BEAT:
                    yield event("beat", "{")
                    spoke = time.monotonic()
                await asyncio.sleep(PUSH_EVERY)
            yield event("end", "{")
        finally:
            _streams[uid] -= 1
            if _streams[uid] <= 0:
                del _streams[uid]
    return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


@app.get("/api/gamma")
async def gamma_exposure(request: Request, sym: str = Query(..., max_length=32), expiry: str = Query(..., min_length=10, max_length=13, pattern=r"^\d{4}-\d\d-\d\d(T12)?$")):
    """Dealer gamma by strike, flip level, walls and skew of one expiry (app/gamma.py)."""
    try:
        return _answer(request, await shared.GAMMA.get(_inst(sym).sym, expiry), "")
    except ValueError:
        raise HTTPException(status_code=422, detail="expiry must be a date") from None


@app.get("/api/term")
async def term_structure(request: Request, sym: str = Query(..., max_length=32)):
    return _answer(request, await shared.TERM.get(_inst(sym).sym), "")


# near the top because it is asked for most often, and routes are tried in order
@app.get("/api/sync")
async def sync(IN: int = Query(-1), GL: int = Query(-1), hIN: str = Query("", max_length=60), hGL: str = Query("", max_length=60),
               settle: bool = Query(False), user: dict = Depends(require_user)):
    """What changed on the server since the browser last looked: usually nothing. settle: also settle
    contracts that have just expired."""
    book, have, held = desk.Live(user["id"]), {"IN": IN, "GL": GL}, {"IN": hIN, "GL": hGL}
    if settle:
        await _in(COMMANDS, lambda: [book.state(d) for d in portfolio.DESKS])
    changed = {d: held[d] for d, rev in db.revisions(user["id"]).items() if d in held and rev != have[d]}
    if changed:
        return _json(await _in(COMMANDS, desk.views, book, changed))
    return _json(f'{{"portfolios":{{}},"server_time":{expiry.now_ms()}}}')


@app.get("/api/quote")
async def quote(sym: str = Query(..., max_length=32)):
    inst = _inst(sym)
    try:
        return await _in(shared.POOL, market.get_quote, inst)
    except market.NoData as e:
        return JSONResponse({"error": str(e), "sym": inst.sym}, status_code=503)


@app.get("/api/health")
def health():
    on = {b.lower() for b in brokers.names()}
    hidden = {x for x in ("groww", "groww-history", "zerodha", "upstox", "upstox-stream") if x.split("-")[0] not in on}
    return {"ok": True, "providers": [b.status() for b in BREAKERS.values() if b.name not in hidden],
            "india": {"brokers": brokers.names(), "only": config.BROKER_ONLY, "sign_in": zerodha.can_sign_in() and not zerodha.enabled()}}


# ------------------------------------------------------------------ Zerodha's daily sign-in
def _note(title: str, text: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(f'<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{html.escape(title)}</title>'
                        f'<link rel="stylesheet" href="/static/app.css"><main class="note-page"><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p><p><a href="/">Open Paper Desk</a></p></main>',
                        status, headers={"Cache-Control": "no-store"})


@app.get("/connect/zerodha", include_in_schema=False)
def connect_zerodha(request: Request, request_token: str = Query("", max_length=200), state: str = Query("", max_length=100)):
    """Zerodha ends every sign-in at 06:00. This page sends the owner to Zerodha's own sign-in page and takes back the
    one-time token. Only from the computer the server runs on: whoever signs in decides whose prices are used."""
    if _ip(request) not in ("127.0.0.1", "::1"):
        return _note("Not from here", "Open this page on the computer Paper Desk runs on.", 403)
    if not zerodha.can_sign_in():
        return _note("Zerodha is not set up", "Put KITE_API_KEY and KITE_API_SECRET into the .env file first. The README explains how.", 404)
    if not request_token:
        return RedirectResponse(zerodha.login_url(), status_code=303)
    try:
        until = zerodha.finish_login(request_token, state)
    except Exception as e:  # noqa: BLE001 - said on the page
        return _note("That did not work", safe_error(e), 400)
    return _note("Zerodha is connected", f"Prices now come from your Zerodha account, until {dt.datetime.fromtimestamp(until, expiry.IST):%H:%M on %d %B}. You can close this tab.")


# ------------------------------------------------------------------ auth
def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _creds(body: dict):
    return str(body.get("username", "")), str(body.get("password", "")), str(body.get("display_name", ""))


def _split(user: dict) -> dict:
    """{user, recovery_code}: the code is shown once and is not part of the user."""
    return {"user": {k: v for k, v in user.items() if k != "recovery_code"}, "recovery_code": user.get("recovery_code")}


@app.post("/api/auth/signup")
def signup(request: Request, response: Response, body: dict = Body(...)):
    auth.limit("signup", _ip(request))
    u, p, d = _creds(body)
    user = auth.signup(u, p, d)
    auth.start_session(response, user["id"], request, body.get("remember") is not False, "created")
    return _split(user)


@app.post("/api/auth/login")
def login(request: Request, response: Response, body: dict = Body(...)):
    auth.limit("login", _ip(request))
    u, p, _ = _creds(body)
    user = auth.login(u, p, _ip(request), str(body.get("code") or ""))
    auth.start_session(response, user["id"], request, body.get("remember") is not False)
    return {"user": user}


@app.post("/api/auth/reset")
def reset_password(request: Request, response: Response, body: dict = Body(...)):
    auth.limit("reset", _ip(request))
    user = auth.reset_password(str(body.get("username", "")), str(body.get("recovery_code", "")), str(body.get("password", "")), _ip(request))
    auth.start_session(response, user["id"], request, True, "")
    return _split(user)


@app.post("/api/auth/guest")
def guest(request: Request, response: Response):
    auth.limit("guest", _ip(request))
    user = auth.create_guest()
    auth.start_session(response, user["id"], request, True, "created")
    return {"user": user}


@app.post("/api/auth/upgrade")
def upgrade(request: Request, response: Response, body: dict = Body(...), user: dict = Depends(require_user)):
    auth.limit("upgrade", _ip(request))
    u, p, d = _creds(body)
    new = auth.upgrade_guest(user["id"], u, p, d)
    auth.start_session(response, user["id"], request, True, "upgraded")      # new rights, new token
    return _split(new)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth.end_session(request, response)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(require_user)):
    practice = next((s for s in replay.sessions(user["id"]) if s["open"]), None) if config.FEATURES["replay"] else None
    return {"user": user, "start_capital": config.START_CAPITAL, "practice": practice}


# ------------------------------------------------------------------ account
# Which account is always taken from the session, never from the request.
def account_user(request: Request, user: dict = Depends(require_user)) -> dict:
    auth.limit("account", _ip(request))
    return user


@app.get("/api/account")
def account(request: Request, user: dict = Depends(require_user)):
    return auth.overview(user["id"], auth.session_hash(request))


@app.post("/api/account/profile")
def profile(request: Request, body: dict = Body(...), user: dict = Depends(account_user)):
    return {"user": auth.update_profile(user["id"], body, _ip(request))}


@app.post("/api/account/password")
def change_password(request: Request, response: Response, body: dict = Body(...), user: dict = Depends(account_user)):
    auth.change_password(user["id"], body.get("password"), str(body.get("new_password", "")), _ip(request))
    session = auth.start_session(response, user["id"], request, True, "")
    ended = auth.end_sessions(user["id"], session)
    return {"ok": True, "signed_out": ended}


@app.post("/api/account/recovery")
def recovery(request: Request, body: dict = Body(...), user: dict = Depends(account_user)):
    return {"recovery_code": auth.renew_recovery(user["id"], body.get("password"), _ip(request))}


@app.post("/api/account/two-step/start")
def two_step_start(request: Request, body: dict = Body(...), user: dict = Depends(account_user)):
    return auth.totp_start(user["id"], body.get("password"), _ip(request))


@app.post("/api/account/two-step/enable")
def two_step_enable(request: Request, body: dict = Body(...), user: dict = Depends(account_user)):
    auth.totp_enable(user["id"], str(body.get("code") or ""), _ip(request))
    return {"ok": True, "signed_out": auth.end_sessions(user["id"], auth.session_hash(request))}


@app.post("/api/account/two-step/disable")
def two_step_disable(request: Request, body: dict = Body(...), user: dict = Depends(account_user)):
    auth.totp_disable(user["id"], body.get("password"), _ip(request))
    return {"ok": True}


@app.post("/api/account/sessions/end")
def end_sessions(request: Request, body: dict = Body(...), user: dict = Depends(account_user)):
    """{id} ends one other session, {all: true} every other one."""
    only = None if body.get("all") is True else portfolio._int(body.get("id"), "session")
    n = auth.end_sessions(user["id"], auth.session_hash(request), only)
    if n:
        auth.event(user["id"], "sessions_ended", _ip(request))
    return {"ended": n}


@app.get("/api/account/export")
def export_account(request: Request, user: dict = Depends(account_user)):
    data = {"exported_at": expiry.now_ms(), "account": auth.overview(user["id"], auth.session_hash(request)),
            "desks": {d: portfolio.load(user["id"], d) for d in portfolio.DESKS}, "practice": replay.export(user["id"]),
            "ledger": {d: [{"entry": t, "hash": h} for t, h in ledger.rows(user["id"], d)] for d in portfolio.DESKS}}
    return Response(json.dumps(data, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="paper-desk-account.json"'})


@app.post("/api/account/delete")
def delete_account(request: Request, response: Response, body: dict = Body(...), user: dict = Depends(account_user)):
    auth.delete_account(user["id"], body.get("password"), str(body.get("confirm") or ""), _ip(request))
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


# ------------------------------------------------------------------ portfolio
@app.get("/api/portfolio")
async def get_portfolios(user: dict = Depends(require_user)):
    return _json(await _in(COMMANDS, desk.views, desk.Live(user["id"]), dict.fromkeys(portfolio.DESKS, "")))


# every command: {desk, h, key, ...} -> {state, message, ...}; see app/desk.py
COMMAND_PATHS = {"/orders": desk.order, "/orders/cancel": desk.cancel, "/positions/exit": desk.exit_positions, "/positions/levels": desk.levels,
                 "/alerts": desk.alert, "/journal": desk.journal, "/desk": desk.settings, "/import": desk.import_old}


def _post(path: str, pool: ThreadPoolExecutor, fn):
    """fn(user id, body) -> JSON text"""
    async def handler(body: dict = Body(...), user: dict = Depends(require_user)):
        return _json(await _in(pool, fn, user["id"], body))
    app.post(path)(handler)


for _path, _fn in COMMAND_PATHS.items():
    _post("/api" + _path, COMMANDS, lambda uid, body, fn=_fn: fn(desk.Live(uid), body))


# ------------------------------------------------------------------ Time Machine (app/replay.py)
OK = '{"ok":true}'


def _practice(what: str):
    return lambda uid, body: replay.act(uid, what, body)


if config.FEATURES["replay"]:
    for _path, _fn in COMMAND_PATHS.items():      # the same commands, on the practice desk
        if _path != "/import":
            _post("/api/replay" + _path, shared.POOL, lambda uid, body, fn=_fn: replay.command(uid, fn, body))
    for _what in ("advance", "rewind", "show", "next-day", "look"):
        _post("/api/replay/" + _what, shared.POOL, _practice(_what))
    _post("/api/replay/start", shared.POOL, replay.start)
    _post("/api/replay/finish", shared.POOL, lambda uid, _body: replay.finish(uid))
    _post("/api/replay/open", COMMANDS, lambda uid, body: replay.reopen(uid, portfolio._int(body.get("id"), "session")) or OK)
    _post("/api/replay/delete", COMMANDS, lambda uid, body: replay.delete(uid, portfolio._int(body.get("id"), "session")) or OK)

    @app.get("/api/replay/choices")
    async def replay_choices(sym: str = Query(..., max_length=32), user: dict = Depends(require_user)):
        return _json(db.dumps(await _in(shared.POOL, replay.choices, user["id"], sym)))


# ------------------------------------------------------------------ verified track record (app/ledger.py)
def _share(uid: int, body: dict) -> str:
    """{on, name, detail}: make, change or remove the public page."""
    if body.get("on") is False:
        ledger.unshare(uid)
    else:
        ledger.share(uid, portfolio._text(body.get("name"), 40).strip() or "A Paper Desk trader", body.get("detail") is True)
    return db.dumps(ledger.overview(uid))


if config.FEATURES["proof"]:
    @app.get("/api/proof")
    def proof(user: dict = Depends(require_user)):
        return _json(db.dumps(ledger.overview(user["id"])))

    @app.post("/api/proof")
    def proof_share(body: dict = Body(...), user: dict = Depends(account_user)):
        if user["is_guest"]:
            raise auth.AuthError("Save this demo as an account first: a demo is deleted once it is left.", 403)
        return _json(_share(user["id"], body))

    @app.get("/p/{token}", include_in_schema=False)
    def proof_page(token: str):
        page = ledger.public_page(token)
        return HTMLResponse(page or "<!DOCTYPE html><title>Not found</title><p>This track record is not shared, or no longer.</p>", 200 if page else 404,
                            headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"})

    @app.get("/p/{token}/ledger.json", include_in_schema=False)
    def proof_ledger(token: str):
        text = ledger.public_entries(token)
        return _json(text) if text else JSONResponse({"error": "This ledger is not shared."}, 404)
