// Runs before the first paint (classic script in <head>) so the saved theme and animation setting never flash.
(function () {
  try {
    var t = localStorage.getItem('paperdesk.theme');
    if (t !== 'light' && t !== 'dark') t = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', t);
    var m = localStorage.getItem('paperdesk.motion');      // full or less: the Animation setting; otherwise the device decides
    if (m === 'full' || m === 'less') document.documentElement.setAttribute('data-motion', m);
  } catch (e) { /* storage unavailable: keep the default theme */ }
})();
