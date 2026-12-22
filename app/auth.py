"""Accounts and sessions. Stdlib only: PBKDF2-SHA256 password hashes, random session tokens
stored hashed, delivered as an HttpOnly SameSite=Lax cookie."""
import hashlib
import hmac
import re
import secrets
import sqlite3
from typing import Optional

from fastapi import Request, Response

from . import config, db
from .security import RateLimiter

COOKIE = "pd_session"
ITER = 240_000
USERNAME_RE = re.compile(r"[A-Za-z0-9_.@+-]{3,64}")
MAX_USERNAME, MAX_PASSWORD = 64, 256


class AuthError(Exception):
    def __init__(self, msg: str, status: int = 400, retry_after: int = 0):
        super().__init__(msg)
        self.status = status
        self.retry_after = retry_after


def _hash_pw(password: str, salt: bytes) -> str:
    # surrogatepass: a lone surrogate in the JSON must hash (and fail) like any other text
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8", "surrogatepass"), salt, ITER).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- abuse limits, all per client IP
# Failed logins: 8 per username+IP, so one account cannot be guessed at speed. Every login, sign-up
# and upgrade costs a deliberately slow password hash and every guest a database row, so attempts are
# also capped per IP whatever username is used.
LOGIN_FAILS = RateLimiter(8, 600)
LIMITS = {
    "login": RateLimiter(40, 600),
    "signup": RateLimiter(10, 3600),
    "guest": RateLimiter(30, 3600),
    "upgrade": RateLimiter(20, 3600),
}


def limit(action: str, ip: str) -> None:
    wait = LIMITS[action].hit(ip)
    if wait:
        raise AuthError("Too many attempts from this address. Wait a few minutes and try again.", 429, wait)


# ---------- users
def _public(row) -> dict:
    return {"id": row["id"], "username": row["username"], "display_name": row["display_name"],
            "is_guest": bool(row["is_guest"])}


def _validate_creds(username: str, password: str) -> None:
    if not USERNAME_RE.fullmatch(username or ""):
        raise AuthError("Username must be 3-64 characters: letters, digits or . _ @ + -")
    if not password or len(password) < 8:
        raise AuthError("Password must be at least 8 characters.")
    if len(password) > MAX_PASSWORD:
        raise AuthError("Password is too long.")


def _display(display_name: str, username: str) -> str:
    text = (display_name or "")[:256].encode("utf-8", "ignore").decode()
    return "".join(ch for ch in text if ch.isprintable()).strip()[:64] or username


def signup(username: str, password: str, display_name: str = "") -> dict:
    username = (username or "").strip()
    _validate_creds(username, password)
    salt = secrets.token_bytes(16)
    pw = _hash_pw(password, salt)
    try:
        with db.tx() as c:
            cur = c.execute("INSERT INTO users(username, display_name, pw_hash, pw_salt, is_guest, created_at) "
                            "VALUES (?,?,?,?,0,?)",
                            (username, _display(display_name, username), pw, salt.hex(), db.now()))
            row = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    except sqlite3.IntegrityError:
        raise AuthError("That username is taken.", 409) from None
    return _public(row)


def login(username: str, password: str, ip: str) -> dict:
    username, password = (username or "").strip(), password or ""
    wrong = AuthError("Incorrect username or password.", 401)
    if not USERNAME_RE.fullmatch(username) or len(password) > MAX_PASSWORD:
        raise wrong  # cannot be a real account: refuse before spending CPU on a hash
    key = f"{username.lower()}|{ip}"
    wait = LOGIN_FAILS.wait(key)
    if wait:
        raise AuthError("Too many failed attempts. Wait a few minutes and try again.", 429, wait)
    with db.tx() as c:
        row = c.execute("SELECT * FROM users WHERE username=? AND is_guest=0", (username,)).fetchone()
    # constant work whether or not the user exists
    salt = bytes.fromhex(row["pw_salt"]) if row else b"\0" * 16
    ok = hmac.compare_digest(_hash_pw(password, salt), row["pw_hash"] if row else "0")
    if not row or not ok:
        LOGIN_FAILS.record(key)
        raise wrong
    return _public(row)


def create_guest() -> dict:
    for _ in range(5):
        try:
            with db.tx() as c:
                cur = c.execute("INSERT INTO users(username, display_name, is_guest, created_at) VALUES (?,?,1,?)",
                                ("guest_" + secrets.token_hex(4), "Demo Trader", db.now()))
                row = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
            return _public(row)
        except sqlite3.IntegrityError:
            continue  # name collision: draw another
    raise AuthError("Could not create a demo account. Try again.", 503)


def upgrade_guest(user_id: int, username: str, password: str, display_name: str = "") -> dict:
    """Turn a guest into a full account, keeping its portfolio."""
    username = (username or "").strip()
    _validate_creds(username, password)
    salt = secrets.token_bytes(16)
    pw = _hash_pw(password, salt)
    try:
        with db.tx() as c:
            cur = c.execute("UPDATE users SET username=?, display_name=?, pw_hash=?, pw_salt=?, is_guest=0 "
                            "WHERE id=? AND is_guest=1",
                            (username, _display(display_name, username), pw, salt.hex(), user_id))
            if not cur.rowcount:
                raise AuthError("Only demo accounts can be upgraded.")
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    except sqlite3.IntegrityError:
        raise AuthError("That username is taken.", 409) from None
    return _public(row)


# ---------- sessions
def start_session(response: Response, user_id: int) -> None:
    token = secrets.token_urlsafe(32)
    exp = db.now() + config.SESSION_DAYS * 86400_000
    with db.tx() as c:
        c.execute("INSERT INTO sessions VALUES (?,?,?,?)", (_token_hash(token), user_id, db.now(), exp))
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (db.now(),))
    response.set_cookie(COOKIE, token, max_age=config.SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=config.COOKIE_SECURE, path="/")


def end_session(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        with db.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
    response.delete_cookie(COOKIE, path="/")


def current_user(request: Request) -> Optional[dict]:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    with db.tx() as c:
        row = c.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash=? AND s.expires_at > ?",
            (_token_hash(token), db.now())).fetchone()
    return _public(row) if row else None
