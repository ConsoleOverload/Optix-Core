"""Paper Desk server.

Pages
  GET  /login                      sign in / sign up / demo
  GET  /                           trading app (redirects to /login without a session)
Market data (public, no login needed)
  GET  /api/config                 starting capital per desk (shown on the sign-in page)
  GET  /api/instruments            indices, global assets and the Nifty 50, for the selector
  GET  /api/chain?sym=&expiry=     spot, expiries and a full option chain with Greeks
  GET  /api/quote?sym=             spot (and perp mark where available)
  GET  /api/health                 upstream provider status
Account (login required)
  POST /api/auth/signup|login|guest|logout|upgrade,  GET /api/auth/me
  GET  /api/portfolio              both desks (expired contracts settled on read)
  PUT  /api/portfolio/{desk}       save a desk (expired contracts settled on write)
  POST /api/portfolio/settle       force a settlement pass now
"""
import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import auth, config, db, expiry, market, portfolio
from app.instruments import ALL, resolve
from app.net import BREAKERS
from app.providers import groww
from app.security import Guard

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("paperdesk")


async def _settle_loop():
    while True:
        try:
            n = await run_in_threadpool(portfolio.settle_all)
            if n:
                log.info("background settlement: %d event(s)", n)
        except Exception as e:  # keep the loop alive
            log.warning("settlement loop error: %s", e)
        await asyncio.sleep(config.SETTLE_LOOP_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    task = asyncio.create_task(_settle_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


# the interactive API docs are off: they would publish the whole API surface to anyone who can connect
app = FastAPI(title="Paper Desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(Guard)  # same-origin writes, body size limits, security headers
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.exception_handler(auth.AuthError)
async def _auth_err(_req, exc: auth.AuthError):
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse({"error": str(exc)}, status_code=exc.status, headers=headers)


@app.exception_handler(RequestValidationError)
async def _bad_request(_req, exc: RequestValidationError):
    # never echo the input back: it can hold a password, or values that are not valid JSON
    fields = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("loc")})
    return JSONResponse({"error": "The request was not valid" + (f" ({', '.join(fields)})." if fields else ".")},
                        status_code=422)


@app.exception_handler(portfolio.Conflict)
async def _conflict(_req, exc: portfolio.Conflict):
    return JSONResponse({"error": str(exc), "state": exc.state, "server_time": expiry.now_ms()}, status_code=409)


@app.exception_handler(portfolio.StateError)
async def _state_err(_req, exc: portfolio.StateError):
    return JSONResponse({"error": str(exc)}, status_code=422)


def require_user(request: Request) -> dict:
    user = auth.current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="login required")
    return user


# ------------------------------------------------------------------ pages
@app.get("/", include_in_schema=False)
def index(request: Request):
    if not auth.current_user(request):
        return RedirectResponse("/login", status_code=303)
    return FileResponse(config.STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/login", include_in_schema=False)
def login_page(request: Request):
    if auth.current_user(request):
        return RedirectResponse("/", status_code=303)
    return FileResponse(config.STATIC_DIR / "login.html", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ market data
@app.get("/api/config")
def public_config():
    return {"start_capital": config.START_CAPITAL, "currencies": {"IN": "INR", "GL": "USD"},
            "server_time": expiry.now_ms()}


@app.get("/api/instruments")
def instruments():
    return {"instruments": [i.public() for i in ALL]}


def _inst(sym: str):
    inst = resolve(sym)
    if not inst:
        raise HTTPException(status_code=404, detail=f"unknown instrument {sym!r}")
    return inst


@app.get("/api/chain")
def chain(sym: str = Query(..., max_length=32), expiry: Optional[str] = Query(None, max_length=16),
          strikes: int = Query(20, ge=5, le=60)):
    inst = _inst(sym)
    try:
        return market.get_chain(inst, expiry, strikes)
    except market.NoData as e:
        return JSONResponse({"error": str(e), "sym": inst.sym}, status_code=503)


@app.get("/api/quote")
def quote(sym: str = Query(..., max_length=32)):
    inst = _inst(sym)
    try:
        return market.get_quote(inst)
    except market.NoData as e:
        return JSONResponse({"error": str(e), "sym": inst.sym}, status_code=503)


@app.get("/api/health")
def health():
    return {"ok": True, "providers": [b.status() for b in BREAKERS.values()
                                     if b.name != "groww" or groww.enabled()]}


# ------------------------------------------------------------------ auth
def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _creds(body: dict):
    return str(body.get("username", "")), str(body.get("password", "")), str(body.get("display_name", ""))


@app.post("/api/auth/signup")
def signup(request: Request, response: Response, body: dict = Body(...)):
    auth.limit("signup", _ip(request))
    u, p, d = _creds(body)
    user = auth.signup(u, p, d)
    auth.start_session(response, user["id"])
    return {"user": user}


@app.post("/api/auth/login")
def login(request: Request, response: Response, body: dict = Body(...)):
    auth.limit("login", _ip(request))
    u, p, _ = _creds(body)
    user = auth.login(u, p, _ip(request))
    auth.start_session(response, user["id"])
    return {"user": user}


@app.post("/api/auth/guest")
def guest(request: Request, response: Response):
    auth.limit("guest", _ip(request))
    user = auth.create_guest()
    auth.start_session(response, user["id"])
    return {"user": user}


@app.post("/api/auth/upgrade")
def upgrade(request: Request, body: dict = Body(...), user: dict = Depends(require_user)):
    auth.limit("upgrade", _ip(request))
    u, p, d = _creds(body)
    return {"user": auth.upgrade_guest(user["id"], u, p, d)}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth.end_session(request, response)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(require_user)):
    return {"user": user, "start_capital": config.START_CAPITAL}


# ------------------------------------------------------------------ portfolio
@app.get("/api/portfolio")
def get_portfolios(user: dict = Depends(require_user)):
    out, events = {}, []
    for desk in portfolio.DESKS:
        out[desk], ev = portfolio.load(user["id"], desk)
        events += ev
    return {"portfolios": out, "events": events, "server_time": expiry.now_ms()}


@app.put("/api/portfolio/{desk}")
def put_portfolio(desk: str, body: dict = Body(...), user: dict = Depends(require_user)):
    if desk not in portfolio.DESKS:
        raise HTTPException(status_code=404, detail="unknown desk")
    state, events = portfolio.save(user["id"], desk, body)
    return {"state": state, "events": events, "server_time": expiry.now_ms()}


@app.post("/api/portfolio/settle")
def settle_now(user: dict = Depends(require_user)):
    return get_portfolios(user)
