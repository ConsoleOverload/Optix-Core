"""Accounts and sessions. Stdlib only: PBKDF2-SHA256 password hashes, random session tokens
stored hashed, delivered as an HttpOnly SameSite=Lax cookie."""
import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import Request, Response

from . import config, db

COOKIE = "pd_session"
ITER = 240_000
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@+-]{3,64}$")


class AuthError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _hash_pw(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITER).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- brute-force protection: 8 failed logins per username+IP per 10 minutes
_fails = defaultdict(deque)
_fail_lock = threading.Lock()


def _throttle(key: str) -> None:
    with _fail_lock:
        q = _fails[key]
        while q and time.time() - q[0] > 600:
            q.popleft()
        if len(q) >= 8:
            raise AuthError("Too many failed attempts. Wait a few minutes and try again.", 429)


def _record_fail(key: str) -> None:
    with _fail_lock:
        _fails[key].append(time.time())


# ---------- users
def _public(row) -> dict:
    return {"id": row["id"], "username": row["username"], "display_name": row["display_name"],
            "is_guest": bool(row["is_guest"])}


def _validate_creds(username: str, password: str) -> None:
    if not USERNAME_RE.match(username or ""):
        raise AuthError("Username must be 3-64 characters: letters, digits or . _ @ + -")
    if not password or len(password) < 8:
        raise AuthError("Password must be at least 8 characters.")
    if len(password) > 256:
        raise AuthError("Password is too long.")


def signup(username: str, password: str, display_name: str = "") -> dict:
    username = (username or "").strip()
    _validate_creds(username, password)
    salt = secrets.token_bytes(16)
    with db.tx() as c:
        if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise AuthError("That username is taken.", 409)
        cur = c.execute(
            "INSERT INTO users(username, display_name, pw_hash, pw_salt, is_guest, created_at) VALUES (?,?,?,?,0,?)",
            (username, (display_name or username).strip()[:64], _hash_pw(password, salt), salt.hex(), db.now()))
        row = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return _public(row)


def login(username: str, password: str, ip: str) -> dict:
    username = (username or "").strip()
    key = f"{username.lower()}|{ip}"
    _throttle(key)
    with db.tx() as c:
        row = c.execute("SELECT * FROM users WHERE username=? AND is_guest=0", (username,)).fetchone()
    # constant work whether or not the user exists
    salt = bytes.fromhex(row["pw_salt"]) if row else b"\0" * 16
    ok = hmac.compare_digest(_hash_pw(password or "", salt), row["pw_hash"] if row else "0")
    if not row or not ok:
        _record_fail(key)
        raise AuthError("Incorrect username or password.", 401)
    return _public(row)


def create_guest() -> dict:
    name = "guest_" + secrets.token_hex(4)
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO users(username, display_name, is_guest, created_at) VALUES (?,?,1,?)",
            (name, "Demo Trader", db.now()))
        row = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return _public(row)


def upgrade_guest(user_id: int, username: str, password: str, display_name: str = "") -> dict:
    """Turn a guest into a full account, keeping its portfolio."""
    username = (username or "").strip()
    _validate_creds(username, password)
    salt = secrets.token_bytes(16)
    with db.tx() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not row["is_guest"]:
            raise AuthError("Only demo accounts can be upgraded.")
        if c.execute("SELECT 1 FROM users WHERE username=? AND id<>?", (username, user_id)).fetchone():
            raise AuthError("That username is taken.", 409)
        c.execute("UPDATE users SET username=?, display_name=?, pw_hash=?, pw_salt=?, is_guest=0 WHERE id=?",
                  (username, (display_name or username).strip()[:64], _hash_pw(password, salt), salt.hex(), user_id))
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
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
