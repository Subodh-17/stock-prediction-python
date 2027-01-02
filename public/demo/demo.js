/* Static demo. There is no server: the app's /api/v2 calls are answered from data.json, which scripts/export_demo.py records.
   Runs before the scripts in static/ws, which are the same files the full application uses. */
(() => {
  'use strict';
  const PAGES = ['overview', 'research', 'forecast', 'evaluation', 'portfolio'];
  const realFetch = window.fetch.bind(window);
  const recorded = realFetch('/demo/data.json').then(r => {
    if (!r.ok) throw new Error('The demo data did not load.');
    return r.json();
  });
  recorded.catch(() => {}); // each call below reports it
  const reply = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

  window.fetch = async (url, opt) => {
    const u = new URL(url, location.href);
    if (!u.pathname.startsWith('/api/')) return realFetch(url, opt);
    if (opt && opt.method && opt.method !== 'GET')
      return reply(403, {
        error: 'read_only_demo',
        message: 'Read-only demo: nothing was saved or run. Reload the page to see the recorded AAPL forecast.',
      });
    const data = await recorded,
      key = decodeURIComponent(u.pathname.replace('/api/v2', '') + u.search).replace('&force=1', '');
    return Object.hasOwn(data, key)
      ? reply(200, data[key])
      : reply(404, {
          error: 'not_in_demo',
          message:
            'Not in this demo. It holds recorded pages for AAPL, MSFT, NVDA, NSE:TCS, NSE:RELIANCE and VOD.L with the default chart settings.',
        });
  };

  // Every visit starts with the instrument that has a recorded forecast.
  try {
    localStorage.setItem('ws.symbol', '"AAPL"');
    sessionStorage.setItem('ws.fkey', '{"symbol":"AAPL","key":"demo"}');
  } catch {
    /* private mode */
  }

  // "API reachable" would be untrue here.
  for (const id of ['api-dot', 'api-state', 'brand-dot']) document.getElementById(id).hidden = true;
  for (const a of document.querySelectorAll('.rail nav a')) a.hidden = !PAGES.includes(a.getAttribute('href').slice(2));
  for (const g of document.querySelectorAll('.rail nav .grp')) {
    let n = g.nextElementSibling,
      shown = false;
    for (; n && !n.classList.contains('grp'); n = n.nextElementSibling) shown = shown || (n.matches('a') && !n.hidden);
    g.hidden = !shown;
  }
})();
