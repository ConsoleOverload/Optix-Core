// Runs before the first paint (classic script in <head>) so the saved theme never flashes.
(function () {
  try {
    var t = localStorage.getItem('paperdesk.theme');
    if (t !== 'light' && t !== 'dark') t = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', t);
  } catch (e) { /* storage unavailable: keep the default theme */ }
})();
