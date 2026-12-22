// JSON API client plus a server clock. Countdowns and expiry rolls use serverNow(), so a skewed
// browser clock cannot make a contract look expired (or alive) when the server says otherwise.

let offset = 0;
let synced = false;
let past = null;         // the Time Machine's clock, while it is on

export const serverNow = () => past ?? Date.now() + offset;
export const setClock = t => { past = t; };
export const clockSynced = () => synced;

function noteServerTime(st, t0, t1) {
  const est = st - (t0 + t1) / 2;
  offset = synced ? offset * 0.8 + est * 0.2 : est;
  synced = true;
}

export class ApiError extends Error {
  constructor(message, status, data = null) { super(message); this.status = status; this.data = data; }
}

function friendly(data, status) {
  const m = data && (data.error || (typeof data.detail === 'string' ? data.detail : null));
  if (m) return m;
  if (status === 422) return 'The server could not accept that data.';
  if (status >= 500) return 'The server hit an unexpected error. Try again in a moment.';
  return `The request failed (HTTP ${status}).`;
}

export async function api(method, url, body, { keepalive = false, timeout = 25000 } = {}) {
  const opt = { method, headers: { Accept: 'application/json' }, credentials: 'same-origin', keepalive, signal: AbortSignal.timeout(timeout) };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  const t0 = Date.now();
  let r;
  try {
    r = await fetch(url, opt);
  } catch (e) {
    if (e.name === 'TimeoutError') throw new ApiError('The server took too long to answer. Trying again shortly.', 0);
    throw new ApiError("Can't reach the Paper Desk server. Check that it is still running, then try again.", 0);
  }
  const t1 = Date.now();
  let data = null;
  try { data = await r.json(); } catch (e) {
    if (e.name === 'TimeoutError') throw new ApiError('The server took too long to answer. Trying again shortly.', 0);
    /* otherwise: not JSON */
  }
  if (data && typeof data.server_time === 'number') noteServerTime(data.server_time, t0, t1);
  if (r.status === 401 && !/^\/api\/auth\/(login|reset)/.test(url)) {
    location.href = '/login';
    throw new ApiError('Your session has ended. Please sign in again.', 401);
  }
  if (!r.ok) throw new ApiError(friendly(data, r.status), r.status, data);
  return data;
}
