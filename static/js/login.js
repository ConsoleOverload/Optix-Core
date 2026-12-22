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

  var TEXT = {      // title, line below it, button
    in: ['Welcome back', 'Sign in to continue to your desk.', 'Sign in'],
    up: ['Create your account', 'Your balances, positions and journal will be saved to this account.', 'Create account'],
    reset: ['Reset your password', 'Use the recovery code from when you made the account. You will be signed out everywhere else, and two-step sign-in is turned off.', 'Set new password'],
  };
  function setMode(m) {
    mode = m;
    $('#modeIn').setAttribute('aria-pressed', String(m !== 'up'));
    $('#modeUp').setAttribute('aria-pressed', String(m === 'up'));
    $('#nameRow').hidden = m !== 'up';
    $('#recoveryRow').hidden = m !== 'reset';
    $('#passwordHint').hidden = m === 'in';
    $('#codeRow').hidden = true;
    $('#code').value = '';
    $('#signinRow').hidden = m !== 'in';
    $('#passwordLabel').textContent = m === 'reset' ? 'New password' : 'Password';
    $('#authTitle').textContent = TEXT[m][0];
    $('#authSub').textContent = TEXT[m][1];
    $('#submitBtn').textContent = TEXT[m][2];
    $('#password').setAttribute('autocomplete', m === 'in' ? 'current-password' : 'new-password');
    clearErrors();
    (m === 'up' ? $('#display_name') : $('#username')).focus();
  }
  $('#forgotBtn').addEventListener('click', function () { $('#password').value = ''; setMode('reset'); });

  /** Show the recovery code once before going in. */
  function showCode(code) {
    ['#authForm', '#authTitle', '#authSub', '.auth-card > .seg', '.divider', '#demoBtn'].forEach(function (s) { $(s).hidden = true; });
    $('#cpCode').textContent = code;
    $('#codePanel').hidden = false;
    $('#cpH').focus();
  }
  $('#cpGo').addEventListener('click', function () { location.href = '/'; });
  $('#cpCopy').addEventListener('click', function () {
    var b = this;
    navigator.clipboard.writeText($('#cpCode').textContent).then(function () { b.textContent = 'Copied'; }, function () {
      getSelection().selectAllChildren($('#cpCode')); b.textContent = 'Selected: press Ctrl C';
    });
  });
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
    if (!r.ok) throw Object.assign(new Error((d && (d.error || (typeof d.detail === 'string' && d.detail))) || 'Something went wrong (HTTP ' + r.status + '). Please try again.'), { need: d && d.need });
    return d;
  }

  $('#authForm').addEventListener('submit', async function (e) {
    e.preventDefault();
    if (busy) return;
    clearErrors();
    var u = $('#username').value.trim(), p = $('#password').value, bad = false;
    if (u.length < 3) { fieldError('username', 'Enter a username or email of at least 3 characters.'); bad = true; }
    else if (!/^[A-Za-z0-9_.@+-]+$/.test(u)) { fieldError('username', 'Use letters, digits and . _ @ + - only.'); bad = true; }
    if (p.length < 8) { fieldError('password', mode !== 'in' ? 'Choose a password of at least 8 characters.' : 'Enter your password (at least 8 characters).'); bad = true; }
    if (bad) { ($('#username').getAttribute('aria-invalid') ? $('#username') : $('#password')).focus(); return; }
    setBusy(true, $('#submitBtn'));
    try {
      var d = await post('/api/auth/' + { in: 'login', up: 'signup', reset: 'reset' }[mode], { username: u, password: p, display_name: $('#display_name').value.trim(),
        remember: $('#remember').checked, code: $('#code').value.trim(), recovery_code: $('#recovery').value.trim() });
      if (d.recovery_code) showCode(d.recovery_code); else location.href = '/';
    } catch (err) {
      setBusy(false, $('#submitBtn'));
      if (err.need === 'code') {
        var first = $('#codeRow').hidden;
        $('#codeRow').hidden = false;
        $('#code').value = '';
        $('#code').focus();
        if (first) { $('#authSub').textContent = err.message; return; }
      }
      $('#formErr').textContent = err.message;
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
