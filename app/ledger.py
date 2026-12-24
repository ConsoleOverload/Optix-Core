"""The ledger: every event that moved money on a desk, in order, each entry sealed with a hash that covers
the one before it. Change, remove or insert an entry and every later hash stops matching.

Entries are written in the same transaction as the desk itself, so there is no trade without an entry and no
entry without a trade. A fill carries its receipt: the bid, ask, mark, volatility and price of the underlying it
was made at, where they came from and when they were published. `audit` replays the entries and checks that
they lead to the desk as it is stored.

What it proves: that a record was not edited after the fact, to anyone who noted an earlier hash. It cannot
prove that the server runs unmodified software; the public page says so.

Kinds: begin (the desk when its ledger starts), open, close, settle (expiry), capital, reset, import
"""
import datetime as dt
import hashlib
import html
import json
import secrets
import time
from typing import Dict, List, Optional

from . import config, db, expiry

ROUND = 6


def note(st: dict, kind: str, **facts) -> None:
    """Record an event. It is sealed and stored together with the desk (see `seal`)."""
    st.setdefault("log", []).append({"k": kind, **{k: round(v, ROUND) if isinstance(v, float) else v for k, v in facts.items() if v is not None}})


def _books(st: dict) -> dict:
    return {"cash": round(st["cash"], ROUND), "start": st["start"], "real": round(st["real"], ROUND),
            "pos": [[p["id"], p["c"], p["q"], p["e"], round(p.get("fee", 0), ROUND)] for p in st["pos"]]}


def before(st: dict) -> Optional[dict]:
    """The opening balance, if this desk needs one: its ledger is new, or was switched off for a while.
    Taken before a change is made."""
    return _books(st) if not st.get("ln") or st.get("gap") else None


def seal(st: dict, opening: Optional[dict]) -> List[tuple]:
    """Turn the recorded events into rows (number, time, text, hash) that continue the chain."""
    log = st.pop("log", [])
    if not log:
        return []
    if not config.FEATURES["proof"]:
        st["gap"] = True      # the books moved on without entries: start afresh once it is on again
        return []
    if opening:
        log.insert(0, {"k": "begin", **opening})
        st.pop("gap", None)
    rows, n, last, now = [], st.get("ln", 0), st.get("lh", ""), expiry.now_ms()
    for e in log:
        n += 1
        text = db.dumps({"n": n, "t": now, **e})
        last = link(last, text)
        rows.append((n, now, text, last))
    st["ln"], st["lh"] = n, last
    return rows


def link(last: str, text: str) -> str:
    return hashlib.sha256(f"{last}\n{text}".encode()).hexdigest()


def receipt(px, p: dict) -> dict:
    """What the market showed when a contract was filled."""
    if p["c"] == "F":
        t = px.perps.get(p["u"]) or {}
        return {"mark": t.get("mark"), "src": t.get("venue"), "at": t.get("fetched")}
    ch, r = px.raw.get((p["u"], p["exp"])) or {}, px.row(p)
    q = r[p["c"]] if r else {}
    return {"bid": q.get("bid"), "ask": q.get("ask"), "mark": q.get("mark"), "iv": q.get("iv"), "spot": ch.get("spot"), "src": ch.get("source"), "at": ch.get("data_time")}


# ------------------------------------------------------------------ checking
def rows(user_id: int, desk: str) -> List[tuple]:
    with db.tx() as c:
        return [tuple(r) for r in c.execute("SELECT data, hash FROM ledger WHERE user_id=? AND desk=? ORDER BY n", (user_id, desk))]


def check(entries: List[tuple]) -> Optional[str]:
    """The first thing wrong with a chain of (text, hash), or None. Needs nothing but the entries."""
    last = ""
    for n, (text, h) in enumerate(entries, 1):
        last = link(last, text)
        if last != h or json.loads(text).get("n") != n:
            return f"Entry {n} does not match its hash."
    return None


def audit(user_id: int, desk: str) -> dict:
    """{entries, ok, problem, head, ...}: is the chain intact, and does it lead to the stored desk?"""
    with db.tx() as c:
        c.execute("BEGIN")      # both from the same moment, even while a trade is being stored
        r = c.execute("SELECT state_json FROM portfolios WHERE user_id=? AND desk=?", (user_id, desk)).fetchone()
        entries = [tuple(x) for x in c.execute("SELECT data, hash FROM ledger WHERE user_id=? AND desk=? ORDER BY n", (user_id, desk))]
    st = json.loads(r[0]) if r else None
    out = {"desk": desk, "entries": len(entries), "ok": True, "problem": "", "head": entries[-1][1] if entries else ""}
    if not st or not entries:
        return out
    problem = check(entries)
    if not problem and (st.get("ln"), st.get("lh")) != (len(entries), out["head"]):
        problem = "Entries are missing at the end."
    if not problem and not st.get("gap"):
        b = replay_books([json.loads(t) for t, _ in entries])
        want = _books(st)
        near = lambda x, y: abs(x - y) < 0.01 + 1e-9 * abs(y)
        if not (near(b["cash"], want["cash"]) and near(b["real"], want["real"]) and near(b["start"], want["start"])):
            problem = "The entries do not add up to the balance of this desk."
        elif {i: round(p[1], 6) for i, p in b["pos"].items()} != {p[0]: round(p[2], 6) for p in want["pos"]}:
            problem = "The entries do not lead to the positions of this desk."
    return {**out, "ok": not problem, "problem": problem or ""}


def replay_books(entries: List[dict]) -> dict:
    """Balances and positions worked out from the entries alone: {cash, start, real, pos: {id: [type, quantity, entry price, fee]}}."""
    b: dict = {"cash": 0.0, "start": 0.0, "real": 0.0, "pos": {}}
    for e in entries:
        k = e["k"]
        if k in ("begin", "import"):
            b = {"cash": e["cash"], "start": e["start"], "real": e["real"], "pos": {p[0]: list(p[1:]) for p in e["pos"]}}
        elif k == "capital":
            b["cash"] += e["to"] - b["start"]
            b["start"] = e["to"]
        elif k == "reset":
            b.update(cash=b["start"], real=0.0, pos={})
        elif k == "open":
            b["cash"] -= (0 if e["c"] == "F" else e["q"] * e["px"]) + e["fee"]
            b["pos"][e["id"]] = [e["c"], e["q"], e["px"], e["fee"]]
        else:      # close or settle; q is the signed quantity that was closed
            c, q, px, fee = b["pos"][e["id"]]
            share = e["q"] / q
            b["cash"] += ((e["px"] - px) * e["q"] if c == "F" else e["q"] * e["px"]) - e["fee"]
            b["real"] += (e["px"] - px) * e["q"] - fee * share - e["fee"]
            if abs(q - e["q"]) < 1e-9:
                del b["pos"][e["id"]]
            else:
                b["pos"][e["id"]] = [c, round(q - e["q"], 8), px, fee * (1 - share)]
    return b


# ------------------------------------------------------------------ the record in figures
def figures(user_id: int, desk: str) -> Optional[dict]:
    """Performance over the whole ledger. Resets do not wipe anything: they are counted and shown."""
    entries = [json.loads(t) for t, _ in rows(user_id, desk)]
    if not any(e["k"] in ("close", "settle") for e in entries):
        return None
    trades: Dict[object, float] = {}
    start, total, peak, worst, resets, curve = 0.0, 0.0, 0.0, 0.0, 0, []
    for e in entries:
        if e["k"] in ("begin", "import"):
            start = e["start"]
        elif e["k"] == "capital":
            start = e["to"]
        elif e["k"] == "reset":
            resets += 1
        elif e["k"] in ("close", "settle"):
            key = e.get("g") or f"#{e['id']}"
            trades[key] = trades.get(key, 0) + e["pl"]
            total += e["pl"] / start * 100
            peak = max(peak, total)
            worst = min(worst, total - peak)
            curve.append((e["t"], round(total, 3)))
    gains, losses = sum(v for v in trades.values() if v > 0), -sum(v for v in trades.values() if v < 0)
    with db.tx() as c:
        last = c.execute("SELECT upl FROM equity WHERE user_id=? AND desk=? ORDER BY t DESC LIMIT 1", (user_id, desk)).fetchone()
        held = c.execute("SELECT held FROM portfolios WHERE user_id=? AND desk=?", (user_id, desk)).fetchone()
    held = held[0] if held else 0
    return {"desk": desk, "since": entries[0]["t"], "trades": len(trades), "won": sum(v > 0 for v in trades.values()), "return": round(total, 2), "worst": round(worst, 2),
            "factor": round(gains / losses, 2) if losses else None, "resets": resets, "restarts": sum(e["k"] in ("begin", "import") for e in entries) - 1, "curve": curve,
            "open": held or 0, "open_return": round(last[0] / start * 100, 2) if held and last and start else None}


# ------------------------------------------------------------------ sharing
def link_of(user_id: int) -> Optional[dict]:
    with db.tx() as c:
        r = c.execute("SELECT token, name, detail FROM proofs WHERE user_id=?", (user_id,)).fetchone()
    return {"path": f"/p/{r['token']}", "name": r["name"], "detail": bool(r["detail"])} if r else None


def share(user_id: int, name: str, detail: bool) -> None:
    """Make the public page, or change what it shows. The address stays the same until it is switched off."""
    with db.tx() as c:
        c.execute("INSERT INTO proofs(user_id, token, name, detail, created_at) VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, detail=excluded.detail",
                  (user_id, secrets.token_urlsafe(18), name, int(detail), db.now()))
    _pages.clear()


def unshare(user_id: int) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM proofs WHERE user_id=?", (user_id,))
    _pages.clear()


def overview(user_id: int) -> dict:
    return {"desks": [audit(user_id, d) for d in ("IN", "GL")], "link": link_of(user_id)}


def _owner(token: str):
    with db.tx() as c:
        return c.execute("SELECT user_id, name, detail FROM proofs WHERE token=?", (token[:64],)).fetchone()


def public_entries(token: str) -> Optional[str]:
    """The ledger itself, for anyone who wants to check it, if its owner shares the trades."""
    o = _owner(token)
    if not o or not o["detail"]:
        return None
    return db.dumps({"how": "hash = sha256(previous hash + newline + entry); the first previous hash is empty",
                     **{d: [{"entry": t, "hash": h} for t, h in rows(o["user_id"], d)] for d in ("IN", "GL")}})


def _when(t: int, fmt: str = "%d %b %Y") -> str:
    return dt.datetime.fromtimestamp(t / 1000, expiry.IST).strftime(fmt)


def _chart(curve: List[tuple]) -> str:
    if len(curve) < 2:
        return ""
    W, H, ys = 640, 150, [0.0] + [y for _, y in curve]
    lo, hi = min(ys), max(ys)
    span = (hi - lo) or 1
    X, Y = lambda i: 8 + (W - 16) * i / (len(ys) - 1), lambda y: 10 + (H - 20) * (hi - y) / span
    d = "".join(f"{'L' if i else 'M'}{X(i):.1f} {Y(y):.1f}" for i, y in enumerate(ys))
    return (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Realised result after each closed trade, from 0 to {ys[-1]:+.2f} percent">'
            f'<line x1="8" x2="{W - 8}" y1="{Y(0):.1f}" y2="{Y(0):.1f}" stroke="var(--line-2)"/><path d="{d}" fill="none" stroke="var(--c1)" stroke-width="2"/></svg>')


_pages: Dict[str, tuple] = {}      # token -> (built at, page): anyone can ask for a page, so building it is limited


def public_page(token: str) -> Optional[str]:
    """The shared page, at most 20 seconds old."""
    now, old = time.monotonic(), _pages.get(token)
    if old and now - old[0] < 20:
        return old[1]
    page = _build_page(token)
    if page:
        if len(_pages) > 500:
            _pages.clear()
        _pages[token] = (now, page)
    return page


def _build_page(token: str) -> Optional[str]:
    """The shared page: plain HTML without scripts. It never names the account, and shows amounts only as a
    share of the starting capital."""
    o = _owner(token)
    if not o:
        return None
    esc, parts = html.escape, []
    pct = lambda v: f'<b class="{"pos" if v > 0 else "neg" if v < 0 else ""}">{"+" if v > 0 else "−" if v < 0 else ""}{abs(v):.2f}%</b>'
    for d in ("IN", "GL"):
        f, a = figures(o["user_id"], d), audit(o["user_id"], d)
        if not f:
            continue
        cell = lambda k, v: f"<div class='kpi'><dt>{k}</dt><dd>{v}</dd></div>"
        warn = [f"This desk was reset {f['resets']} time{'s' if f['resets'] > 1 else ''}; results from before are included." if f["resets"] else "",
                f"Its books were restarted {f['restarts']} time{'s' if f['restarts'] > 1 else ''}, by an import or because the ledger was switched off." if f["restarts"] else "",
                f"{f['open']} position{'s are' if f['open'] > 1 else ' is'} still open" + (f", at {pct(f['open_return'])} when last valued." if f["open_return"] is not None else ".") if f["open"] else ""]
        trades = ""
        if o["detail"]:
            closed = [e for e in (json.loads(t) for t, _ in rows(o["user_id"], d)) if e["k"] in ("close", "settle")][-50:][::-1]
            name = lambda e: f"{esc(e['u'])} perpetual" if e["c"] == "F" else f"{esc(e['u'])} {e['K']:g} {'CE' if e['c'] == 'C' else 'PE'}, {esc(str(e.get('exp', ''))[:10])}"
            trades = ("<h3 class='eyebrow mt'>Last closed trades</h3><div class='ws-body free'><table class='tbl'><thead><tr><th class='l'>Closed (IST)</th><th class='l'>Contract</th><th>Entry</th><th>Exit</th><th>Result</th></tr></thead><tbody>"
                      + "".join(f"<tr><td class='l'>{_when(e['t'], '%d %b %H:%M')}</td><td class='l'>{'Bought' if e['q'] > 0 else 'Sold'} {name(e)}</td><td>{e['e']:,.2f}</td><td>{e['px']:,.2f}</td><td>{pct(e['r'])}</td></tr>" for e in closed) + "</tbody></table></div>")
        state = '<span class="badge pos">Ledger intact, books balance</span>' if a["ok"] else f'<span class="badge neg">Check failed: {esc(a["problem"])}</span>'
        parts.append(f"<section class='panel section-gap'><div class='panel-head'><h2>{'NSE and BSE options' if d == 'IN' else 'Crypto and gold'}</h2>{state}</div><div class='panel-body'><dl class='kpis'>"
                     + cell("Realised return", pct(f["return"])) + cell("Trades", f["trades"]) + cell("Won", f"{f['won'] / f['trades'] * 100:.0f}%") + cell("Gains per 1 lost", f["factor"] if f["factor"] is not None else "No losses yet")
                     + cell("Worst fall", pct(f["worst"])) + cell("Since", _when(f["since"])) + f"</dl><div class='mt'>{_chart(f['curve'])}</div>" + "".join(f"<p class='chart-cap'>{w}</p>" for w in warn if w)
                     + trades + f"<p class='faint mt'>{a['entries']} entries. Fingerprint of the last one: <code class='fp'>{a['head']}</code></p></div></section>")
    body = "".join(parts) or "<section class='panel section-gap'><div class='empty'><h3>No closed trades yet</h3></div></section>"
    more = f"<a href='/p/{esc(token)}/ledger.json'>Download the ledger</a> to check it yourself. " if o["detail"] else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex, nofollow">
<title>Track record: {esc(o['name'])}</title><link rel="stylesheet" href="/static/app.css"><script src="/static/js/theme.js"></script></head><body><main class="proof">
<div class="view-head"><div><h1>{esc(o['name'])}</h1><p>Paper trading track record. Virtual money; no real trades. Every fill was priced by the server from market data, after charges.</p></div></div>{body}
<p class="faint">Returns are realised results as a share of the starting capital at the time. Each ledger entry is sealed with a hash of all entries before it: note the fingerprint, and a later visit shows whether anything before it was changed. {more}This shows that the record was not edited. It cannot show that whoever runs this server left the software unmodified, or that paper results would be repeated with real money.</p></main></body></html>"""

