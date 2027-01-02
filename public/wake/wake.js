/* Vercel shows this page for every page of the app until the browser holds the "server_awake" cookie (vercel.json).
   It asks for /api/health until the sleeping server answers, then reloads the same address, now served by the app. */
(() => {
  'use strict';
  const GIVE_UP_MS = 150000,
    WAIT_MS = 5000,
    AWAKE_S = 600; // the host stops the server after 15 minutes without requests
  const status = document.getElementById('wake-status'),
    retry = document.getElementById('wake-retry');
  let started;
  async function awake() {
    try {
      const r = await fetch('/api/health', { cache: 'no-store', signal: AbortSignal.timeout(60000) });
      return r.ok && (await r.json()).status === 'ok';
    } catch {
      return false;
    }
  }
  async function run() {
    started = Date.now();
    retry.hidden = true;
    while (Date.now() - started < GIVE_UP_MS) {
      if (await awake()) {
        document.cookie = `server_awake=1; Max-Age=${AWAKE_S}; Path=/; SameSite=Lax; Secure`;
        if (document.cookie.includes('server_awake=1')) return location.reload();
        status.textContent =
          'The server is ready, but this browser blocks cookies. Allow cookies for this site, then try again: signing in needs them too.';
        retry.hidden = false;
        return;
      }
      await new Promise(r => setTimeout(r, WAIT_MS));
    }
    status.textContent = 'The server has not started. Your saved data is not affected. Try again in a few minutes.';
    retry.hidden = false;
  }
  retry.addEventListener('click', () => {
    status.textContent = 'Checking again…';
    run();
  });
  run();
})();
