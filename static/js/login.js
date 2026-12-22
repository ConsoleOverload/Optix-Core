// Sign-in, sign-up and demo screen.
'use strict';
(function () {
  var $ = function (s) { return document.querySelector(s); };
  var mode = 'in';
  var busy = false;

  function setTheme(t) {
    document.documentElement.setAttribute('data-theme', t);
    $('#themeBtn').innerHTML = '<svg class="ic" aria-hidden="true"><use href="#i-' + (t === 'dark' ? 'sun' : 'moon') + '"/></svg><span class="sr-only">Switch to ' + (t === 'dark' ? 'light' : 'dark') + ' theme</span>';
  }
  setTheme(document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light');
  $('#themeBtn').addEventListener('click', function () {
    var t = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('paperdesk.theme', t); } catch (e) { /* ignore */ }
    setTheme(t);
  });

  // exact starting balances from the server's configuration
  fetch('/api/config', { credentials: 'same-origin' }).then(function (r) { return r.ok ? r.json() : null; }).then(function (c) {
    if (!c || !c.start_capital) return;
    $('#capIN').textContent = '₹' + new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 }).format(c.start_capital.IN);
    $('#capGL').textContent = '$' + new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 }).format(c.start_capital.GL);
  }).catch(function () { /* keep defaults */ });

  function setMode(m) {
    mode = m;
    var up = m === 'up';
    $('#modeIn').setAttribute('aria-pressed', String(!up));
    $('#modeUp').setAttribute('aria-pressed', String(up));
    $('#nameRow').hidden = !up;
    $('#passwordHint').hidden = !up;
    $('#authTitle').textContent = up ? 'Create your account' : 'Welcome back';
    $('#authSub').textContent = up ? 'Your balances, positions and journal will be saved to this account.' : 'Sign in to continue to your desk.';
    $('#submitBtn').textContent = up ? 'Create account' : 'Sign in';
    $('#password').setAttribute('autocomplete', up ? 'new-password' : 'current-password');
    clearErrors();
    (up ? $('#display_name') : $('#username')).focus();
  }
  $('#modeIn').addEventListener('click', function () { setMode('in'); });
  $('#modeUp').addEventListener('click', function () { setMode('up'); });

  function fieldError(id, text) {
    var input = $('#' + id), err = $('#' + id + 'Err');
    err.textContent = text || '';
    if (text) input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid');
  }
  function clearErrors() { fieldError('username'); fieldError('password'); $('#formErr').textContent = ''; }

  $('#showPw').addEventListener('click', function () {
    var p = $('#password'), show = p.type === 'password';
    p.type = show ? 'text' : 'password';
    this.setAttribute('aria-pressed', String(show));
    this.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    this.innerHTML = '<svg class="ic" aria-hidden="true"><use href="#i-' + (show ? 'eye-off' : 'eye') + '"/></svg>';
  });
  $('#password').addEventListener('keyup', function (e) {
    if (e.getModifierState) $('#capsHint').hidden = !e.getModifierState('CapsLock');
  });
  ['username', 'password'].forEach(function (id) {
    $('#' + id).addEventListener('input', function () { fieldError(id); $('#formErr').textContent = ''; });
  });

  function setBusy(b, btn) {
    busy = b;
    $('#submitBtn').disabled = b;
    $('#demoBtn').disabled = b;
    if (btn) { if (b) btn.setAttribute('aria-busy', 'true'); else btn.removeAttribute('aria-busy'); }
  }

  async function post(url, body) {
    var r;
    try {
      r = await fetch(url, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    } catch (e) {
      throw new Error("Can't reach the Paper Desk server. Check that it is running, then try again.");
    }
    var d = null;
    try { d = await r.json(); } catch (e) { /* non-JSON */ }
    if (!r.ok) throw new Error((d && (d.error || (typeof d.detail === 'string' && d.detail))) || 'Something went wrong (HTTP ' + r.status + '). Please try again.');
    return d;
  }

  $('#authForm').addEventListener('submit', async function (e) {
    e.preventDefault();
    if (busy) return;
    clearErrors();
    var u = $('#username').value.trim(), p = $('#password').value, bad = false;
    if (u.length < 3) { fieldError('username', 'Enter a username or email of at least 3 characters.'); bad = true; }
    else if (!/^[A-Za-z0-9_.@+-]+$/.test(u)) { fieldError('username', 'Use letters, digits and . _ @ + - only.'); bad = true; }
    if (p.length < 8) { fieldError('password', mode === 'up' ? 'Choose a password of at least 8 characters.' : 'Enter your password (at least 8 characters).'); bad = true; }
    if (bad) { ($('#username').getAttribute('aria-invalid') ? $('#username') : $('#password')).focus(); return; }
    setBusy(true, $('#submitBtn'));
    try {
      await post(mode === 'up' ? '/api/auth/signup' : '/api/auth/login', { username: u, password: p, display_name: $('#display_name').value.trim() });
      location.href = '/';
    } catch (err) {
      $('#formErr').textContent = err.message;
      setBusy(false, $('#submitBtn'));
    }
  });

  $('#demoBtn').addEventListener('click', async function () {
    if (busy) return;
    clearErrors();
    setBusy(true, this);
    try { await post('/api/auth/guest'); location.href = '/'; }
    catch (err) { $('#formErr').textContent = err.message; setBusy(false, this); }
  });
})();
