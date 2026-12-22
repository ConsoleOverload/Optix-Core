"""Accounts and sessions. Stdlib only: PBKDF2-SHA256 password hashes, random session tokens
stored hashed, delivered as an HttpOnly SameSite=Lax cookie.

There is no e-mail service, so a forgotten password is reset with a recovery code: shown once when the
account is made, stored hashed, and replaced each time it is used. Anything that could lock the owner
out or destroy data (password, username, two-step sign-in, recovery code, deletion) asks for the
password again, so an unattended or stolen session is not enough.
"""
import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import struct
import time
from typing import Optional, Tuple
from urllib.parse import quote

from fastapi import Request, Response

from . import config, db, ledger
from .security import RateLimiter

COOKIE = "pd_session"
ITER = 600_000            # rounds for new hashes; older ones (240,000) are renewed at the next sign-in
OLD_ITER = 240_000
USERNAME_RE = re.compile(r"[A-Za-z0-9_.@+-]{3,64}")
MAX_USERNAME, MAX_PASSWORD = 64, 256


class AuthError(Exception):
    def __init__(self, msg: str, status: int = 400, retry_after: int = 0, need: str = ""):
        super().__init__(msg)
        self.need = need      # "code": the password was right, a two-step code is wanted as well
        self.status = status
        self.retry_after = retry_after


def _hash_pw(password: str, salt: bytes, rounds: Optional[int] = None) -> str:
    # surrogatepass: a lone surrogate in the JSON must hash (and fail) like any other text
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8", "surrogatepass"), salt, rounds or ITER).hex()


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
    "reset": RateLimiter(10, 3600),
    "account": RateLimiter(60, 600),
}


def limit(action: str, ip: str) -> None:
    wait = LIMITS[action].hit(ip)
    if wait:
        raise AuthError("Too many attempts from this address. Wait a few minutes and try again.", 429, wait)


# ---------- users
def _public(row) -> dict:
    return {"id": row["id"], "username": row["username"], "display_name": row["display_name"],
            "is_guest": bool(row["is_guest"])}


# Refused as new passwords: the ones attackers try first. Compared without case, digits at the end or symbols.
COMMON = set("password passw0rd p@ssword qwerty qwertyuiop asdfghjkl zxcvbnm letmein welcome admin administrator iloveyou "
             "monkey dragon sunshine princess football cricket baseball superman batman trustno1 abcdef abcdefgh abc changeme secret "
             "master shadow michael jordan india bharat krishna ganesh sairam omnamahshivaya hello login test testing guest demo "
             "paperdesk paper trading trader nifty sensex zerodha groww sensibull".split())


def check_new_password(password: str, username: str = "") -> None:
    if not password or len(password) < 8:
        raise AuthError("Password must be at least 8 characters.")
    if len(password) > MAX_PASSWORD:
        raise AuthError("Password is too long.")
    low = password.lower()
    core = re.sub(r"[\W_\d]+$", "", low)
    name = username.lower().split("@")[0]
    if core in COMMON or low in COMMON or len(set(low)) < 4 or low in "01234567890123456789" or low in "98765432109876543210":
        raise AuthError("That password is one of the first an attacker would try. Choose something less common, such as three or four unrelated words.")
    if len(name) >= 4 and (low == name or core == name):
        raise AuthError("The password must not be your username.")


def _validate_creds(username: str, password: str) -> None:
    if not USERNAME_RE.fullmatch(username or ""):
        raise AuthError("Username must be 3-64 characters: letters, digits or . _ @ + -")
    check_new_password(password, username)


def new_recovery_code() -> str:
    """100 random bits, without letters that are easily confused: XXXXX-XXXXX-XXXXX-XXXXX."""
    raw = "".join(secrets.choice("ABCDEFGHJKMNPQRSTVWXYZ23456789") for _ in range(20))
    return "-".join(raw[i:i + 5] for i in range(0, 20, 5))


def _recovery_hash(code: str) -> str:
    return _token_hash("recovery:" + re.sub(r"[^A-Z0-9]", "", (code or "").upper()[:64]))


def _display(display_name: str, username: str) -> str:
    text = (display_name or "")[:256].encode("utf-8", "ignore").decode()
    return "".join(ch for ch in text if ch.isprintable()).strip()[:64] or username


def signup(username: str, password: str, display_name: str = "") -> dict:
    """Creates the account. The result also carries its recovery code, which is never shown again."""
    username = (username or "").strip()
    _validate_creds(username, password)
    salt, code = secrets.token_bytes(16), new_recovery_code()
    pw = _hash_pw(password, salt)
    try:
        with db.tx() as c:
            cur = c.execute("INSERT INTO users(username, display_name, pw_hash, pw_salt, pw_iter, recovery_hash, is_guest, created_at) "
                            "VALUES (?,?,?,?,?,?,0,?)",
                            (username, _display(display_name, username), pw, salt.hex(), ITER, _recovery_hash(code), db.now()))
            row = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    except sqlite3.IntegrityError:
        raise AuthError("That username is taken.", 409) from None
    return {**_public(row), "recovery_code": code}


def _matches(row, password: str) -> bool:
    """Constant work whether or not the account exists."""
    has = row is not None and row["pw_hash"]
    salt = bytes.fromhex(row["pw_salt"]) if has else b"\0" * 16
    rounds = (row["pw_iter"] or OLD_ITER) if has else ITER
    return hmac.compare_digest(_hash_pw(password, salt, rounds), row["pw_hash"] if has else "0") and bool(has)


def login(username: str, password: str, ip: str, code: str = "") -> dict:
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
    if not _matches(row, password):
        LOGIN_FAILS.record(key)
        if row:
            event(row["id"], "signin_failed", ip)
        raise wrong
    if row["totp_on"]:
        if not (code or "").strip():
            raise AuthError("Enter the 6-digit code from your authenticator app.", 401, need="code")
        if not _use_totp(row["id"], code):
            LOGIN_FAILS.record(key)
            event(row["id"], "signin_failed", ip)
            raise AuthError("That code is not right, or was already used. Wait for the next one.", 401, need="code")
    if (row["pw_iter"] or OLD_ITER) < ITER:
        _set_password(row["id"], password, changed=False)
    return _public(row)


def _set_password(user_id: int, password: str, changed: bool = True) -> None:
    salt = secrets.token_bytes(16)
    with db.tx() as c:
        c.execute("UPDATE users SET pw_hash=?, pw_salt=?, pw_iter=?" + (", pw_changed_at=?" if changed else "") + " WHERE id=? AND is_guest=0",
                  (_hash_pw(password, salt), salt.hex(), ITER, *([db.now()] if changed else []), user_id))


def confirm(user_id: int, password: str, ip: str) -> None:
    """The password again, before a sensitive change. Guessing is limited like a sign-in."""
    key = f"#{user_id}|{ip}"
    wait = LOGIN_FAILS.wait(key)
    if wait:
        raise AuthError("Too many failed attempts. Wait a few minutes and try again.", 429, wait)
    with db.tx() as c:
        row = c.execute("SELECT * FROM users WHERE id=? AND is_guest=0", (user_id,)).fetchone()
    if row is None:
        raise AuthError("Save this demo as an account first.", 403)
    if not isinstance(password, str) or len(password) > MAX_PASSWORD or not _matches(row, password):
        LOGIN_FAILS.record(key)
        raise AuthError("That is not your current password.", 403)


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
    salt, code = secrets.token_bytes(16), new_recovery_code()
    pw = _hash_pw(password, salt)
    try:
        with db.tx() as c:
            cur = c.execute("UPDATE users SET username=?, display_name=?, pw_hash=?, pw_salt=?, pw_iter=?, recovery_hash=?, is_guest=0 "
                            "WHERE id=? AND is_guest=1",
                            (username, _display(display_name, username), pw, salt.hex(), ITER, _recovery_hash(code), user_id))
            if not cur.rowcount:
                raise AuthError("Only demo accounts can be upgraded.")
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    except sqlite3.IntegrityError:
        raise AuthError("That username is taken.", 409) from None
    return {**_public(row), "recovery_code": code}


# ---------- two-step sign-in (TOTP, RFC 6238: what authenticator apps use)
def _totp(secret: str, step: int) -> str:
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), "sha1").digest()
    n = struct.unpack(">I", mac[mac[-1] & 15:][:4])[0] & 0x7FFFFFFF
    return f"{n % 1_000_000:06d}"


def _use_totp(user_id: int, code: str) -> bool:
    """Accept a code from half a minute either side, once."""
    code = re.sub(r"\s", "", str(code))[:12]
    step = int(time.time()) // 30
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT totp_secret, totp_step FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not row["totp_secret"]:
            return False
        for s in (step - 1, step, step + 1):
            if s > row["totp_step"] and hmac.compare_digest(_totp(row["totp_secret"], s).encode(), code.encode("utf-8", "replace")):
                c.execute("UPDATE users SET totp_step=? WHERE id=?", (s, user_id))
                return True
    return False


def totp_start(user_id: int, password: str, ip: str) -> dict:
    confirm(user_id, password, ip)
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    with db.tx() as c:
        row = c.execute("SELECT username, totp_on FROM users WHERE id=?", (user_id,)).fetchone()
        if row["totp_on"]:
            raise AuthError("Two-step sign-in is already on.")
        c.execute("UPDATE users SET totp_secret=?, totp_step=0 WHERE id=?", (secret, user_id))
    return {"secret": secret, "uri": f"otpauth://totp/Paper%20Desk:{quote(row['username'])}?secret={secret}&issuer=Paper%20Desk"}


def totp_enable(user_id: int, code: str, ip: str) -> None:
    key = f"#{user_id}|{ip}"
    if LOGIN_FAILS.wait(key):
        raise AuthError("Too many failed attempts. Wait a few minutes and try again.", 429, LOGIN_FAILS.wait(key))
    if not _use_totp(user_id, code):
        LOGIN_FAILS.record(key)
        raise AuthError("That code is not right. Check that the app was set up with this key and try the next code.")
    with db.tx() as c:
        c.execute("UPDATE users SET totp_on=1 WHERE id=?", (user_id,))
    event(user_id, "twostep_on", ip)


def totp_disable(user_id: int, password: str, ip: str) -> None:
    confirm(user_id, password, ip)
    with db.tx() as c:
        c.execute("UPDATE users SET totp_on=0, totp_secret=NULL WHERE id=?", (user_id,))
    event(user_id, "twostep_off", ip)


# ---------- changing an account
def change_password(user_id: int, old: str, new: str, ip: str) -> None:
    confirm(user_id, old, ip)
    with db.tx() as c:
        name = c.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()["username"]
    check_new_password(new, name)
    if new == old:
        raise AuthError("The new password is the same as the current one.")
    _set_password(user_id, new)
    event(user_id, "password_changed", ip)


def reset_password(username: str, code: str, new: str, ip: str) -> dict:
    """Forgotten password: the recovery code stands in for it. Ends every session and turns two-step
    sign-in off, since a lost phone is the usual reason to be here. Returns the next recovery code."""
    username = (username or "").strip()
    key = f"reset:{username.lower()[:64]}|{ip}"
    wait = LOGIN_FAILS.wait(key)
    if wait:
        raise AuthError("Too many failed attempts. Wait a few minutes and try again.", 429, wait)
    check_new_password(new, username)
    with db.tx() as c:
        row = c.execute("SELECT * FROM users WHERE username=? AND is_guest=0", (username[:64],)).fetchone()
    if not hmac.compare_digest(_recovery_hash(code), (row["recovery_hash"] if row else None) or "0"):
        LOGIN_FAILS.record(key)
        raise AuthError("That username and recovery code do not match.", 401)
    _set_password(row["id"], new)
    fresh = new_recovery_code()
    with db.tx() as c:
        c.execute("UPDATE users SET recovery_hash=?, totp_on=0, totp_secret=NULL WHERE id=?", (_recovery_hash(fresh), row["id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    event(row["id"], "password_reset", ip)
    return {**_public(row), "recovery_code": fresh}


def renew_recovery(user_id: int, password: str, ip: str) -> str:
    confirm(user_id, password, ip)
    code = new_recovery_code()
    with db.tx() as c:
        c.execute("UPDATE users SET recovery_hash=? WHERE id=?", (_recovery_hash(code), user_id))
    event(user_id, "recovery_renewed", ip)
    return code


def update_profile(user_id: int, body: dict, ip: str) -> dict:
    """Display name freely; username only with the password."""
    with db.tx() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if "display_name" in body:
        with db.tx() as c:
            c.execute("UPDATE users SET display_name=? WHERE id=?", (_display(str(body["display_name"]), row["username"]), user_id))
    name = str(body.get("username") or "").strip()
    if name and name != row["username"]:
        if not USERNAME_RE.fullmatch(name):
            raise AuthError("Username must be 3-64 characters: letters, digits or . _ @ + -")
        confirm(user_id, body.get("password"), ip)
        try:
            with db.tx() as c:
                c.execute("UPDATE users SET username=? WHERE id=?", (name, user_id))
        except sqlite3.IntegrityError:
            raise AuthError("That username is taken.", 409) from None
        event(user_id, "username_changed", ip)
    with db.tx() as c:
        return _public(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())


def delete_account(user_id: int, password: str, confirmation: str, ip: str) -> None:
    """Delete the account and everything stored for it, at once and for good."""
    if confirmation != "DELETE":
        raise AuthError("Type DELETE to confirm.")
    with db.tx() as c:
        guest = c.execute("SELECT is_guest FROM users WHERE id=?", (user_id,)).fetchone()["is_guest"]
    if not guest:
        confirm(user_id, password, ip)
    with db.tx() as c:      # desks, sessions and activity go with it (ON DELETE CASCADE)
        c.execute("DELETE FROM users WHERE id=?", (user_id,))
    ledger._pages.clear()


def purge_guests() -> int:
    """Demo accounts nobody can reach any more: no password, no live session, and unused for a while."""
    if not config.DEMO_KEEP_DAYS:
        return 0
    old = db.now() - int(config.DEMO_KEEP_DAYS * 86400_000)
    with db.tx() as c:
        return c.execute(
            "DELETE FROM users WHERE is_guest=1 AND created_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.user_id=users.id AND s.expires_at > ?) "
            "AND NOT EXISTS (SELECT 1 FROM portfolios p WHERE p.user_id=users.id AND p.updated_at > ?)", (old, db.now(), old)).rowcount


# ---------- activity shown to the owner
def device(agent: str) -> str:
    """A short, readable name for a browser, such as "Chrome on Windows"."""
    find = lambda pairs: next((name for word, name in pairs if word in agent), "")
    app = find((("Edg", "Edge"), ("OPR", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"),
                ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari")))
    system = find((("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux")))
    return f"{app or 'Unknown browser'} on {system}" if system else app or "Unknown device"


def event(user_id: int, kind: str, ip: str = "", agent: str = "") -> None:
    with db.tx() as c:
        c.execute("INSERT INTO account_events(user_id, ts, kind, ip, device) VALUES (?,?,?,?,?)",
                  (user_id, db.now(), kind, ip[:64], device(agent) if agent else ""))
        c.execute("DELETE FROM account_events WHERE user_id=? AND id NOT IN "
                  "(SELECT id FROM account_events WHERE user_id=? ORDER BY id DESC LIMIT 50)", (user_id, user_id))


def overview(user_id: int, session: str) -> dict:
    with db.tx() as c:
        u = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        ss = c.execute("SELECT rowid AS id, * FROM sessions WHERE user_id=? AND expires_at>? ORDER BY COALESCE(last_seen, created_at) DESC", (user_id, db.now())).fetchall()
        ev = c.execute("SELECT ts, kind, ip, device FROM account_events WHERE user_id=? ORDER BY id DESC LIMIT 20", (user_id,)).fetchall()
    return {"user": _public(u), "created_at": u["created_at"], "password_changed_at": u["pw_changed_at"], "two_step": bool(u["totp_on"]),
            "has_recovery": bool(u["recovery_hash"]), "activity": [dict(e) for e in ev],
            "sessions": [{"id": s["id"], "device": s["device"], "ip": s["ip"], "created_at": s["created_at"],
                          "last_seen": s["last_seen"] or s["created_at"], "current": s["token_hash"] == session} for s in ss]}


# ---------- sessions
def start_session(response: Response, user_id: int, request: Optional[Request] = None, remember: bool = True, kind: str = "signin") -> str:
    """A new session with a new token. Any session this browser had before is ended. Without
    `remember` the cookie goes when the browser closes, and the session ends within 12 hours.
    Returns the new session's id (the hash of its token)."""
    token = secrets.token_urlsafe(32)
    life = config.SESSION_DAYS * 86400 if remember else 12 * 3600
    ip = request.client.host if request and request.client else ""
    agent = request.headers.get("user-agent", "")[:400] if request else ""
    before = request.cookies.get(COOKIE) if request else None
    with db.tx() as c:
        if before:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(before),))
        c.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at, last_seen, ip, device) VALUES (?,?,?,?,?,?,?)",
                  (_token_hash(token), user_id, db.now(), db.now() + life * 1000, db.now(), ip[:64], device(agent)))
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (db.now(),))
    if kind:
        event(user_id, kind, ip, agent)
    response.set_cookie(COOKIE, token, max_age=life if remember else None, httponly=True,
                        samesite="lax", secure=config.COOKIE_SECURE, path="/")
    return _token_hash(token)


def end_session(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        with db.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
    response.delete_cookie(COOKIE, path="/")


def end_sessions(user_id: int, session: str, only: Optional[int] = None) -> int:
    """End one other session of this user, or all of them, but never the current one."""
    with db.tx() as c:
        return c.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?" + (" AND rowid=?" if only is not None else ""),
                         (user_id, session, *([only] if only is not None else []))).rowcount


def session_hash(request: Request) -> str:
    return _token_hash(request.cookies.get(COOKIE) or "")


def look_up(request: Request) -> Tuple[Optional[dict], bool]:
    """(who is signed in, whether it is time to note that the session is in use). Only reads."""
    token = request.cookies.get(COOKIE)
    if not token:
        return None, False
    now = db.now()
    with db.tx() as c:
        row = c.execute("SELECT u.id, u.username, u.display_name, u.is_guest, s.last_seen AS seen FROM sessions s JOIN users u ON u.id = s.user_id "
                        "WHERE s.token_hash=? AND s.expires_at > ?", (_token_hash(token), now)).fetchone()
    return (_public(row), now - (row["seen"] or 0) > 300_000) if row else (None, False)


def note_use(request: Request) -> None:
    with db.tx() as c:
        c.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (db.now(), session_hash(request)))


def current_user(request: Request) -> Optional[dict]:
    user, due = look_up(request)
    if due:
        note_use(request)
    return user
