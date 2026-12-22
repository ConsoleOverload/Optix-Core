// Account page: profile, password, two-step sign-in, recovery code, devices, activity, data, deletion.
// Anything sensitive asks for the password again; the server checks it (app/auth.py).
import { S } from './state.js';
import { api } from './api.js';
import { dialog, toast } from './ui.js';
import { upgradeFlow } from './main.js';
import { $, esc, icon, ago, localDateTime } from './util.js';
import { serverNow } from './api.js';

const EVENTS = {
  created: 'Account created', signin: 'Signed in', signin_failed: 'Failed sign-in attempt', upgraded: 'Demo saved as an account', password_changed: 'Password changed',
  password_reset: 'Password reset with the recovery code', recovery_renewed: 'New recovery code made', twostep_on: 'Two-step sign-in turned on',
  twostep_off: 'Two-step sign-in turned off', username_changed: 'Username changed', sessions_ended: 'Other devices signed out',
};
const pw = (label = 'Current password', name = 'password', auto = 'current-password', hint = '') =>
  `<label class="field">${label}<input class="input" name="${name}" type="password" autocomplete="${auto}" required maxlength="256">${hint ? `<span class="field-hint">${hint}</span>` : ''}</label>`;
const val = (fd, k) => String(fd.get(k) || '');

/** Show a recovery code once, and make sure it was noted. */
export function showRecovery(code) {
  return dialog({
    title: 'Your recovery code', cancel: '', confirm: 'I have saved it',
    body: `<p>If you forget your password, this code is the <b>only</b> way back in. Paper Desk has no e-mail reset. Write it down or put it in your password manager; it will not be shown again.</p>
      <p class="code-box" id="rcCode">${esc(code)}</p>
      <button type="button" class="btn btn-secondary btn-sm" id="rcCopy">${icon('save', 'ic-sm')}Copy code</button>`,
    onOpen: d => d.querySelector('#rcCopy').addEventListener('click', async e => {
      const b = e.currentTarget;
      try { await navigator.clipboard.writeText(code); b.textContent = 'Copied'; }
      catch { getSelection().selectAllChildren(d.querySelector('#rcCode')); b.textContent = 'Selected: press Ctrl C'; }
    }),
  });
}

export async function renderAccountPage() {
  const root = $('#view-account');
  if (!root.childElementCount) root.innerHTML = '<div class="empty"><p>Loading your account…</p></div>';
  let a;
  try { a = await api('GET', '/api/account'); }
  catch (e) { root.innerHTML = `<div class="empty"><h3>Your account could not be loaded</h3><p>${esc(e.message)}</p></div>`; return; }
  const u = S.user = a.user, demo = u.is_guest, when = t => `<span title="${esc(localDateTime(t))}">${esc(ago(serverNow() - t))}</span>`;
  const card = (id, title, body) => `<section class="panel section-gap" aria-labelledby="${id}"><div class="panel-head"><h2 id="${id}">${title}</h2></div><div class="panel-body">${body}</div></section>`;
  const row = (title, text, button) => `<div class="set-row"><div><b>${title}</b><p>${text}</p></div>${button}</div>`;
  const btn = (act, label, cls = 'btn-secondary') => `<button type="button" class="btn ${cls}" data-acc="${act}">${label}</button>`;
  root.innerHTML = `<div class="view-head"><div><h1 id="h-account" tabindex="-1">Account</h1><p>${demo ? 'You are using a demo account.' : `Signed in as <b>${esc(u.username)}</b>, since ${esc(localDateTime(a.created_at).split(',')[0])}.`}</p></div></div>
    ${demo ? card('acD', 'Save this demo', row('Keep your balances, positions and journal', 'A demo has no password. If you sign out or clear this browser, it is gone. Saving it takes a username and a password.', btn('upgrade', 'Save as an account…', 'btn-primary'))) : ''}
    ${card('acP', 'Profile', row('Display name', esc(u.display_name), btn('name', 'Change…')) + (demo ? '' : row('Username or e-mail', `${esc(u.username)}. You sign in with this.`, btn('username', 'Change…'))))}
    ${demo ? '' : card('acS', 'Sign-in and security',
      row('Password', a.password_changed_at ? `Last changed ${when(a.password_changed_at)}.` : 'Not changed since the account was made.', btn('password', 'Change…')) +
      row(`Two-step sign-in <span class="badge ${a.two_step ? 'pos' : ''}">${a.two_step ? 'On' : 'Off'}</span>`, 'Also asks for a code from an authenticator app on your phone, so a stolen password is not enough.', a.two_step ? btn('off2', 'Turn off…', 'btn-danger') : btn('on2', 'Turn on…')) +
      row(`Recovery code ${a.has_recovery ? '' : '<span class="badge stale">None yet</span>'}`, 'The only way back in if you forget your password. Making a new one cancels the old one.', btn('recovery', a.has_recovery ? 'Make a new one…' : 'Make one…', a.has_recovery ? 'btn-secondary' : 'btn-primary')))}
    ${card('acV', 'Where you are signed in', `<ul class="activity">${a.sessions.map(s => `<li>${icon('user')}<span><b>${esc(s.device || 'Unknown device')}</b>${s.current ? ' <span class="badge pos">This device</span>' : ''}
        <span class="sub-line">${esc(s.ip)} · active ${esc(ago(serverNow() - s.last_seen))}</span></span>${s.current ? '<span></span>' : `<button type="button" class="btn btn-quiet btn-sm" data-end="${s.id}" aria-label="Sign out ${esc(s.device)}">Sign out</button>`}</li>`).join('')}</ul>
      ${a.sessions.length > 1 ? `<div class="mt">${btn('endall', 'Sign out everywhere else')}</div>` : ''}`)}
    ${a.activity.length ? card('acA', 'Recent activity', `<p class="chart-cap">If something here was not you, change your password.</p><ul class="activity">${a.activity.map(e => `<li>${icon(e.kind === 'signin_failed' ? 'alert' : 'check')}<span>${esc(EVENTS[e.kind] || e.kind)}<span class="sub-line">${esc([e.device, e.ip].filter(Boolean).join(' · '))}</span></span><span class="when">${when(e.ts)}</span></li>`).join('')}</ul>`) : ''}
    ${card('acX', 'Your data', row('Download', 'Everything stored for this account, as a JSON file: desks, trades, equity history and activity.', '<a class="btn btn-secondary" href="/api/account/export" download>Download…</a>') +
      row('Delete account', 'Removes the account, both desks, the journal and all history, at once. This cannot be undone.', btn('delete', 'Delete account…', 'btn-danger')))}`;
  root.onclick = onClick;
  if (S.features.proof) import('./proof.js').then(m => m.render(root, demo));
}

const FLOWS = {
  upgrade: upgradeFlow,
  name: () => form('Change display name', `<label class="field">Display name<input class="input" name="v" maxlength="64" required value="${esc(S.user.display_name)}"></label>`, 'Save',
    fd => api('POST', '/api/account/profile', { display_name: val(fd, 'v') }), 'Display name changed.'),
  username: () => form('Change username', `<label class="field">New username or e-mail<input class="input" name="v" minlength="3" maxlength="64" autocomplete="username" required value="${esc(S.user.username)}"></label>${pw()}`, 'Change username',
    fd => api('POST', '/api/account/profile', { username: val(fd, 'v').trim(), password: val(fd, 'password') }), 'Username changed. Sign in with it from now on.'),
  password: () => form('Change password', `<input type="text" name="u" autocomplete="username" value="${esc(S.user.username)}" hidden>${pw()}${pw('New password', 'new', 'new-password', 'At least 8 characters. Three or four unrelated words work well.')}${pw('New password again', 'again', 'new-password')}`, 'Change password',
    async fd => {
      if (val(fd, 'new') !== val(fd, 'again')) throw new Error('The two new passwords are not the same.');
      return api('POST', '/api/account/password', { password: val(fd, 'password'), new_password: val(fd, 'new') });
    }, d => `Password changed.${d.signed_out ? ` ${d.signed_out} other device${d.signed_out > 1 ? 's were' : ' was'} signed out.` : ''}`),
  recovery: async () => {
    let code;
    if (await form('New recovery code', `<p>The old code, if there is one, stops working.</p>${pw()}`, 'Make code', async fd => { code = (await api('POST', '/api/account/recovery', { password: val(fd, 'password') })).recovery_code; })) await showRecovery(code);
  },
  on2: async () => {
    let d;
    if (!(await form('Turn on two-step sign-in', `<p>You need an authenticator app, such as Google Authenticator, Microsoft Authenticator or 1Password.</p>${pw()}`, 'Continue', async fd => { d = await api('POST', '/api/account/two-step/start', { password: val(fd, 'password') }); }))) return;
    await form('Add Paper Desk to your app', `<ol class="steps"><li>In the app, choose to add an account by <b>entering a setup key</b>.</li><li>Use any name, and this key (time-based):<p class="code-box">${esc(d.secret.replace(/(.{4})/g, '$1 ').trim())}</p>
        On this phone? <a href="${esc(d.uri)}">Open it in your app</a>.</li><li>Type the 6-digit code it shows.</li></ol>
        <label class="field">Code<input class="input num" name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="8" required></label>
        <p class="faint">Lost your phone later? Use your recovery code under “Forgot password?”.</p>`, 'Turn on',
      fd => api('POST', '/api/account/two-step/enable', { code: val(fd, 'code') }), 'Two-step sign-in is on.');
  },
  off2: () => form('Turn off two-step sign-in', `<p>Your password alone will be enough to sign in.</p>${pw()}`, 'Turn off', fd => api('POST', '/api/account/two-step/disable', { password: val(fd, 'password') }), 'Two-step sign-in is off.', 'danger'),
  endall: () => form('Sign out everywhere else?', '<p>Every other browser and phone will have to sign in again.</p>', 'Sign them out', () => api('POST', '/api/account/sessions/end', { all: true }), 'Other devices were signed out.'),
  delete: async () => {
    const ok = await form('Delete this account?', `<p><b>${esc(S.user.username)}</b>, both desks, all positions, the journal and all history will be deleted at once. There is no way to get them back.</p>
      <p>You can <a href="/api/account/export" download>download your data</a> first.</p>${S.user.is_guest ? '' : pw()}
      <label class="field">Type DELETE to confirm<input class="input" name="confirm" autocomplete="off" autocapitalize="characters" required></label>`, 'Delete account',
      fd => api('POST', '/api/account/delete', { password: val(fd, 'password'), confirm: val(fd, 'confirm') }), null, 'danger-solid');
    if (ok) location.href = '/login';
    return true;
  },
};

/** A dialog whose fields are sent by `send`; an error stays in the dialog. done: message, or function of the answer. */
async function form(title, body, confirm, send, done = null, tone = 'primary') {
  let d;
  const ok = await dialog({ title, body, confirm, tone, focus: /<input class/.test(body) ? 'input.input' : 'confirm', onSubmit: async fd => { d = await send(fd); } });
  if (ok && done) toast(typeof done === 'function' ? done(d) : done, { kind: 'success' });
  return ok;
}

async function onClick(e) {
  const b = e.target.closest('[data-acc], [data-end]');
  if (!b) return;
  if (b.dataset.end) {
    try { await api('POST', '/api/account/sessions/end', { id: +b.dataset.end }); toast('That device was signed out.', { kind: 'success' }); }
    catch (err) { toast(err.message, { kind: 'warn' }); }
  } else if ((await FLOWS[b.dataset.acc]()) && b.dataset.acc === 'delete') return;
  if (S.view === 'account') renderAccountPage();
}

// what main.js calls on the view on screen
export { renderAccountPage as render };
