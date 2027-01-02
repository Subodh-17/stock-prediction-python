/* Applies the saved theme before first paint (avoids a flash of the wrong theme).
 * Loaded as an external file because the CSP is script-src 'self': the previous inline copy was blocked. */
(function () {
  try {
    var s = localStorage.getItem('ws.theme');
    var t = 'dark';
    if (s) {
      try {
        t = JSON.parse(s);
      } catch (e) {
        t = s;
      }
    }
    if (t === 'auto') {
      t = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
    }
    document.documentElement.setAttribute('data-theme', t || 'dark');
  } catch (e) {}
})();
