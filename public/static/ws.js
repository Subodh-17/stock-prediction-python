/* Workstation UI. No framework, no CDN (CSP: script-src 'self'). All dynamic text goes through
   textContent / createTextNode -- never innerHTML -- so upstream strings cannot inject markup. */
(() => {
  'use strict';
  // Element.append() stringifies arrays ("[object HTMLSpanElement]"): make every insertion flatten arrays, drop null/false and
  // turn plain values into text nodes, so a call site can never render an object by accident.
  // shortcut: patches Element.prototype for the whole page; fine while only our own scripts run (ws.js, cosmic.js), revisit if third-party code is ever loaded.
  for (const m of ['append', 'prepend', 'replaceChildren', 'after', 'before']) {
    const orig = Element.prototype[m];
    Element.prototype[m] = function (...kids) {
      return orig.apply(
        this,
        kids
          .flat(9)
          .filter(k => k != null && k !== false)
          .map(k => (k && k.nodeType ? k : document.createTextNode(String(k))))
      );
    };
  }
  const $ = (s, r = document) => r.querySelector(s);
  let _dynamicCsrf = '';
  const CSRF = () => _dynamicCsrf || ($('meta[name="csrf-token"]') || {}).content || '';
  function setCsrfToken(tok) {
    if (tok) {
      _dynamicCsrf = tok;
      const m = $('meta[name="csrf-token"]');
      if (m) m.content = tok;
      document.querySelectorAll('input[name="csrf_token"]').forEach(el => {
        el.value = tok;
      });
      const cf = $('#classic-form');
      if (cf && cf.content) {
        const i = $('input[name="csrf_token"]', cf.content);
        if (i) i.value = tok;
      }
    }
  }
  const view = $('#view');

  /* ---------------------------------------------------------------- DOM + format helpers */
  function h(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
      else if (k === 'text') e.textContent = v;
      else e.setAttribute(k, v === true ? '' : v);
    }
    for (const k of kids.flat(9)) if (k != null && k !== false) e.append(k.nodeType ? k : document.createTextNode(String(k)));
    return e;
  }
  const nf = (v, d = 2) =>
    v == null || !isFinite(v) ? '—' : Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
  const money = (v, cur) => (v == null ? '—' : (cur ? cur + ' ' : '') + nf(v, Math.abs(v) < 1 ? 4 : 2));
  const pct = (v, d = 2) => (v == null || !isFinite(v) ? '—' : (v > 0 ? '+' : '') + nf(v, d) + '%');
  const dir = v => (v > 0 ? ['up', '▲'] : v < 0 ? ['dn', '▼'] : ['mu', '■']);
  // Interval coverage always comes from the server (evaluation.INTERVAL_LEVEL), never a hard-coded "80%".
  const cov = iv => (iv && isFinite(iv.nominal_coverage) ? `${Math.round(iv.nominal_coverage * 100)}%` : 'nominal');
  // "US/UNSPECIFIED" is the backend's honest marker for a bare symbol (US hours assumed). Show it as plain text,
  // not as if it were an exchange prefix.
  const UNSPEC = 'US/UNSPECIFIED';
  const symLabel = q => (q && q.exchange && q.exchange !== UNSPEC ? `${q.exchange}:${q.symbol}` : (q && q.symbol) || '');
  const exchLabel = e => (!e ? '—' : e === UNSPEC ? 'not specified (US hours assumed)' : e);
  const big = v =>
    v == null
      ? '—'
      : Math.abs(v) >= 1e9
      ? nf(v / 1e9, 2) + 'B'
      : Math.abs(v) >= 1e6
      ? nf(v / 1e6, 2) + 'M'
      : Math.abs(v) >= 1e3
      ? nf(v / 1e3, 1) + 'K'
      : nf(v, 0);
  const tsLocal = iso => {
    if (!iso) return '—';
    const d = new Date(iso);
    return isNaN(d) ? '—' : d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'medium' });
  };
  const age = s =>
    s == null
      ? ''
      : s < 90
      ? `${Math.round(s)}s`
      : s < 5400
      ? `${Math.round(s / 60)}m`
      : s < 172800
      ? `${(s / 3600).toFixed(1)}h`
      : `${Math.round(s / 86400)}d`;
  const safeUrl = u => {
    try {
      const x = new URL(u);
      return /^https?:$/.test(x.protocol) ? x.href : null;
    } catch {
      return null;
    }
  };
  const store = {
    get: (k, d) => {
      try {
        const v = localStorage.getItem(k);
        return v == null ? d : JSON.parse(v);
      } catch {
        return d;
      }
    },
    set: (k, v) => {
      try {
        localStorage.setItem(k, JSON.stringify(v));
      } catch {
        /* private mode */
      }
    },
  };

  function getTheme() {
    try {
      const raw = localStorage.getItem('ws.theme');
      if (!raw) return 'auto';
      try {
        return JSON.parse(raw);
      } catch {
        return raw;
      }
    } catch {
      return 'auto';
    }
  }
  function setTheme(t) {
    try {
      localStorage.setItem('ws.theme', t);
    } catch {
      /* private mode */
    }
    applyTheme(t);
  }
  function applyTheme(t) {
    const pref = t === 'auto' || !t ? 'auto' : t;
    let effective = pref;
    if (effective === 'auto') {
      effective = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
    }
    document.documentElement.setAttribute('data-theme', effective);
    const sel = $('#theme-sel');
    if (sel && sel.value !== pref) sel.value = pref;
    window.dispatchEvent(new CustomEvent('ws-theme-changed', { detail: { theme: effective, preference: pref } }));
  }

  // Real API connectivity for the header status strip (replaces a hard-coded "SYSTEM OPERATIONAL" label).
  const API_STATE = { state: 'checking', at: null };
  const API_TIMEOUT_MS = Number(window.__API_TIMEOUT_MS__) || 20000;
  const API_SLOW_TIMEOUT_MS = Number(window.__API_SLOW_TIMEOUT_MS__) || 45000;
  const API_GET_TIMEOUT_MS = Number(window.__API_TIMEOUT_MS__) || API_SLOW_TIMEOUT_MS;
  function apiTimeoutFor(path, opts, method) {
    if (opts && Number(opts.timeoutMs) > 0) return Number(opts.timeoutMs);
    if (
      path.startsWith('/research/compare') ||
      path.startsWith('/screener/scan') ||
      path.startsWith('/portfolio/analytics') ||
      path.startsWith('/forecast') ||
      path.startsWith('/backtest')
    )
      return API_SLOW_TIMEOUT_MS;
    if (!method || method === 'GET') return API_GET_TIMEOUT_MS;
    return API_TIMEOUT_MS;
  }
  function setApiState(state) {
    API_STATE.state = state;
    API_STATE.at = new Date();
    renderSysStrip();
  }
  let _authModalOpen = false;
  function showAuthModal(reason) {
    if (_authModalOpen || document.getElementById('auth-modal')) return;
    _authModalOpen = true;
    const userIn = h('input', { class: 'inp', id: 'auth-u', value: 'admin', autocomplete: 'username', required: true });
    const passIn = h('input', { class: 'inp', id: 'auth-p', type: 'password', autocomplete: 'current-password', required: true });
    const subBtn = h('button', { class: 'btn pri', type: 'submit', text: 'Sign In' });
    const msg = msgLine();
    if (reason) msg.err(reason);
    const close = () => {
      _authModalOpen = false;
      const el = document.getElementById('auth-modal');
      if (el) el.remove();
    };
    const form = h(
      'form',
      {
        class: 'rw-form',
        onsubmit: async e => {
          e.preventDefault();
          subBtn.disabled = true;
          msg.replaceChildren();
          try {
            const st = await api('/auth/status');
            if (st && st.csrf_token) setCsrfToken(st.csrf_token);
            const r = await api('/auth/login', { username: userIn.value.trim(), password: passIn.value });
            if (r && r.csrf_token) setCsrfToken(r.csrf_token);
            S.auth = { auth_enabled: true, authenticated: true, user: r.user || userIn.value.trim() };
            close();
            renderRailAuth();
            try {
              await loadMeta();
            } catch {
              /* tracked in META_STATE */
            }
            loadTape();
            if (S.symbol) loadQuote();
            restoreSavedForecast();
            render();
          } catch (er) {
            msg.err(er && er.message ? er.message : 'Sign-in failed.');
          } finally {
            subBtn.disabled = false;
          }
        },
      },
      h('h2', { id: 'auth-title', text: 'Workstation Sign In', style: 'margin:0 0 6px' }),
      h('p', {
        class: 'dim',
        style: 'margin:0 0 12px',
        text: 'Authentication is required to access or modify protected workstation data.',
      }),
      h('div', { class: 'fld' }, h('label', { for: 'auth-u', text: 'Username' }), userIn),
      h('div', { class: 'fld' }, h('label', { for: 'auth-p', text: 'Password' }), passIn),
      h('div', { class: 'row', style: 'margin-top:10px' }, subBtn),
      msg
    );
    const modal = h(
      'div',
      { class: 'auth-modal', id: 'auth-modal', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'auth-title' },
      h('div', { class: 'auth-card' }, form)
    );
    document.body.append(modal);
    passIn.focus();
  }
  function renderRailAuth() {
    const ft = document.querySelector('.rail-footer');
    if (!ft) return;
    let box = document.getElementById('rft-auth-box');
    const serverAuth = ft.querySelectorAll('.rft-session-auth');
    if (!S.auth || !S.auth.auth_enabled) {
      if (box) box.remove();
      serverAuth.forEach(el => {
        el.hidden = false;
      });
      return;
    }
    serverAuth.forEach(el => {
      el.hidden = true;
    });
    if (!box) {
      box = h('div', { id: 'rft-auth-box', class: 'rft-auth' });
      ft.append(box);
    }
    if (S.auth.authenticated) {
      box.replaceChildren(
        h('span', { text: `Signed in: ${S.auth.user || 'admin'}` }),
        h('button', {
          type: 'button',
          class: 'btn sm',
          text: 'Sign Out',
          onclick: async e => {
            e.target.disabled = true;
            clearTimeout(S.timers.q);
            S.nextRefresh = 0;
            abortQuoteFetch();
            ++_forecastRestoreSeq;
            ++_forecastRunSeq;
            _forecastRestoredKey = null;
            clearActiveJob();
            try {
              await api('/auth/logout', {});
            } catch {
              /* clear local state anyway */
            }
            S.auth = { auth_enabled: true, authenticated: false, user: null };
            S.meta = null;
            META_STATE.status = 'loading';
            META_STATE.error = null;
            S.forecast = null;
            S.fkey = null;
            S.forecastExpired = null;
            renderRailAuth();
            renderSysStrip();
            renderFeatureNav();
            showAuthModal('Signed out.');
          },
        })
      );
    } else {
      box.replaceChildren(
        h('span', { class: 'dn', text: 'Signed out' }),
        h('button', { type: 'button', class: 'btn sm', text: 'Sign In', onclick: () => showAuthModal() })
      );
    }
  }
  const META_STATE = { status: 'loading', error: null };
  const isSignedOut = () => _authModalOpen || !S.auth || (S.auth.auth_enabled && !S.auth.authenticated);
  function aiFeatureState() {
    if (S.meta && S.meta.features) return S.meta.features.ai_configured_count > 0 ? 'enabled' : 'disabled';
    return 'unknown';
  }
  function forecastFeatureState() {
    if (S.meta && S.meta.forecasting) return S.meta.forecasting.enabled === false ? 'disabled' : 'enabled';
    return 'unknown';
  }
  const isAiDisabled = () => aiFeatureState() !== 'enabled';
  const isCosmicEnabled = () => !!(S.meta && S.meta.features && S.meta.features.cosmic_enabled); // off until the server says on
  function renderFeatureNav() {
    const aiAllowed = aiFeatureState() === 'enabled';
    const aiLink = document.querySelector('.rail nav a[href="#/ai"]');
    if (aiLink) aiLink.hidden = !aiAllowed && cur() !== 'ai';
    document.querySelectorAll('#kbd-help tr').forEach(tr => {
      const ks = [...tr.querySelectorAll('kbd')].map(el => el.textContent.trim().toLowerCase());
      if (ks.length === 2 && ks[0] === 'g' && ks[1] === 'a') tr.hidden = !aiAllowed;
    });
    document.querySelectorAll('[data-feature="cosmic"]').forEach(el => {
      el.hidden = !isCosmicEnabled();
    });
  }
  async function loadMeta() {
    if (isSignedOut()) return null;
    if (!S.meta) {
      META_STATE.status = 'loading';
      META_STATE.error = null;
    }
    try {
      const meta = await api('/meta');
      if (meta && meta.csrf_token) setCsrfToken(meta.csrf_token);
      S.meta = meta;
      META_STATE.status = 'ready';
      META_STATE.error = null;
      renderSysStrip();
      renderFeatureNav();
      return meta;
    } catch (e) {
      if (!S.meta) {
        META_STATE.status = 'error';
        META_STATE.error = e;
      }
      renderSysStrip();
      renderFeatureNav();
      throw e;
    }
  }
  const retryMetaAndRender = async () => {
    try {
      await loadMeta();
    } catch {
      /* error tracked in META_STATE */
    }
    render();
  };
  /* The free host stops an idle server and then answers 502-504 itself, without JSON, until it runs again. All reads share one
   wait (at most 2 minutes, one small request every 5 s) and are then sent once more. */
  let _waking = null;
  function serverAwake(apiBase) {
    _waking =
      _waking ||
      (async () => {
        for (const until = Date.now() + 120000; Date.now() < until; ) {
          await new Promise(r => setTimeout(r, 5000));
          try {
            if ((await fetch(apiBase + '/api/health', { cache: 'no-store', signal: AbortSignal.timeout(30000) })).ok) return true;
          } catch {
            /* not yet */
          }
        }
        return false;
      })().finally(() => {
        _waking = null;
      });
    return _waking;
  }
  async function api(path, body, method, opts) {
    // method defaults to GET (no body) or POST; PUT/DELETE carry the CSRF header too
    const apiBase = (window.__API_BASE__ || '').replace(/\/$/, '');
    const m = method || (body === undefined ? 'GET' : 'POST');
    const timeoutMs = apiTimeoutFor(path, opts, m);
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    let callerAborted = false;
    if (ctrl && opts && opts.signal) {
      if (opts.signal.aborted) {
        callerAborted = true;
        ctrl.abort();
      } else
        opts.signal.addEventListener(
          'abort',
          () => {
            callerAborted = true;
            ctrl.abort();
          },
          { once: true }
        );
    }
    const opt =
      m === 'GET'
        ? { credentials: 'include' }
        : {
            method: m,
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF() },
            body: body === undefined ? undefined : JSON.stringify(body),
            credentials: 'include',
          };
    if (ctrl) opt.signal = ctrl.signal;
    const tid = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    let r;
    try {
      r = await fetch(apiBase + '/api/v2' + path, opt);
    } catch (err) {
      if (callerAborted) {
        const e = new Error('Request cancelled.');
        e.isCancelled = true;
        e.isRetryable = false;
        throw e;
      }
      if (!(opts && opts.silent)) setApiState('down');
      const isAborted = err && err.name === 'AbortError';
      const e = new Error(
        isAborted ? `The server did not respond within ${Math.round(timeoutMs / 1000)}s.` : 'Network error: the server is unreachable.'
      );
      e.isTimeout = !!isAborted;
      e.isNetwork = !isAborted;
      e.isRetryable = m === 'GET';
      throw e;
    } finally {
      if (tid) clearTimeout(tid);
    }
    if (!(opts && opts.silent)) setApiState(r.status >= 500 ? 'degraded' : 'ok');
    let j = null;
    try {
      j = await r.json();
    } catch {
      /* non-JSON */
    }
    if (j && j.csrf_token) setCsrfToken(j.csrf_token);
    if (!j && [502, 503, 504].includes(r.status) && !(opts && opts.woken)) {
      const awake = serverAwake(apiBase);
      if (m === 'GET' && (await awake)) return api(path, body, method, Object.assign({}, opts, { woken: true }));
      const e = new Error(
        m === 'GET'
          ? 'The server has not started. Try again in a few minutes.'
          : 'The server is starting. Wait a minute and check whether this was saved before you repeat it.'
      );
      e.status = r.status;
      e.isRetryable = m === 'GET';
      throw e;
    }
    if (!r.ok) {
      if (r.status === 401 && !path.startsWith('/auth/')) {
        showAuthModal();
      }
      const e = new Error((j && j.message) || `Request failed (${r.status})`);
      e.status = r.status;
      e.code = j && j.error;
      e.isRetryable = m === 'GET' && r.status >= 500;
      throw e;
    }
    return j;
  }

  /* ---------------------------------------------------------------- state */
  const prefs = Object.assign({ period: '1y', refresh: 0, fperiod: '2y', epochs: 15 }, store.get('ws.prefs', {}));
  const S = {
    symbol: store.get('ws.symbol', ''),
    quote: null,
    hist: null,
    fkey: null,
    forecast: null,
    portfolioSyms: null,
    timers: {},
    retrieved: 0,
    nextRefresh: 0,
    lastRenderTs: null,
  };
  const watch = () => store.get('ws.watch', []);

  /* ---------------------------------------------------------------- freshness badge (never colour-only) */
  const FRESH = {
    live: ['●', 'Live'],
    delayed: ['◐', 'Delayed'],
    end_of_day: ['◼', 'End of day'],
    historical: ['▤', 'Historical'],
    stale: ['!', 'Stale'],
    unverified: ['?', 'Delay not stated'],
    unavailable: ['✕', 'Unavailable'],
  };
  function badge(q) {
    const f = q.freshness || 'unavailable',
      [g, label] = FRESH[f] || FRESH.unavailable;
    let t = label;
    if (f === 'delayed' && q.delay_seconds) t += ` ~${Math.round(q.delay_seconds / 60)}m`;
    const el = h(
      'span',
      { class: `badge b-${f}`, title: q.age_seconds != null ? `Source timestamp is ${age(q.age_seconds)} old` : 'No source timestamp' },
      g,
      ' ',
      t
    );
    return h(
      'span',
      { class: 'badges' },
      el,
      q.from_cache
        ? [' ', h('span', { class: 'badge b-cached', title: `Served from cache, ${age(q.cache_age_seconds)} old` }, 'Cached')]
        : ''
    );
  }
  const tsShort = iso => {
    if (!iso) return '—';
    const d = new Date(iso);
    if (isNaN(d)) return '—';
    return d.toLocaleString(
      undefined,
      d.toDateString() === new Date().toDateString() ? { timeStyle: 'medium' } : { dateStyle: 'medium', timeStyle: 'short' }
    );
  };
  function provenanceShort(q) {
    // header summary; the full chain stays one click away (provenance())
    const obs = q.exchange_ts || q.provider_ts || q.source_ts;
    return (
      `Source ${q.provider || '—'} · observed ${tsShort(obs)} · retrieved ${tsShort(q.retrieved_ts)}` +
      (q.downgraded_from ? ` · fallback from ${q.downgraded_from}` : '')
    );
  }
  function renderSysStrip() {
    const st = document.getElementById('api-state'),
      dot = document.getElementById('api-dot'),
      tm = document.getElementById('trade-mode');
    if (st) {
      const map = {
        checking: ['Checking API…', ''],
        ok: ['API reachable', 'ok-label'],
        degraded: ['API error (5xx)', 'warn-label'],
        down: ['API unreachable', 'dn-label'],
      };
      const [t, c] = map[API_STATE.state] || map.checking;
      st.textContent = t;
      st.className = c;
      if (dot) dot.className = 'dot ' + c;
      st.title = API_STATE.at ? `Last API response ${API_STATE.at.toLocaleTimeString()}` : 'No API response yet';
    }
    if (tm) {
      const live = S.meta && S.meta.trading ? S.meta.trading.live_orders_via_this_api : null;
      tm.textContent = live == null ? 'Trading mode unknown' : live ? 'Live orders enabled' : 'Paper trading only';
    }
    // Brand dot mirrors the same measured API state (it used to be a fixed green "Operational" pulse).
    const bd = document.getElementById('brand-dot');
    if (bd) {
      const t = st ? st.textContent : 'Checking API…';
      bd.className = 'status-dot ' + (st ? st.className : '');
      bd.setAttribute('aria-label', 'API status: ' + t);
      bd.title = t + (API_STATE.at ? ` · last response ${API_STATE.at.toLocaleTimeString()}` : '');
    }
    updateRailFooter(S.quote);
    const kv = document.getElementById('ov-health-kv');
    if (kv && kv.isConnected) kv.replaceWith(workstationHealthKv());
  }
  function provenance(q) {
    if (!q) return '';
    const exch = q.exchange_ts ? tsLocal(q.exchange_ts) : q.source_ts ? tsLocal(q.source_ts) : '—';
    const prov = q.provider_ts ? tsLocal(q.provider_ts) : q.source_ts ? tsLocal(q.source_ts) : '—';
    const ret = q.retrieved_ts ? tsLocal(q.retrieved_ts) : '—';
    const app = S.lastRenderTs ? tsLocal(S.lastRenderTs) : tsLocal(new Date().toISOString());
    return (
      `Observed (Exchange): ${exch} · Provider Feed: ${prov} · Backend Retrieved: ${ret} · UI Render: ${app} · Source: ${
        q.provider || '—'
      } · Exchange: ${exchLabel(q.exchange)}` + (q.downgraded_from ? ` · FALLBACK from ${q.downgraded_from}` : '')
    );
  }

  /* ---------------------------------------------------------------- accessible table equivalent for charts */
  function dataTable(box, caption, headers, rows) {
    if (typeof rows === 'function') {
      // large series: rows are built the first time the table is opened, not on every redraw
      const det = h('details', { class: 'dt' }, h('summary', { text: `Data table: ${caption}` }));
      det.addEventListener('toggle', () => {
        if (det.open && det.children.length === 1) {
          const tmp = h('div');
          dataTable(tmp, caption, headers, rows());
          const inner = tmp.querySelector('.dt-scroll');
          det.querySelector('summary').textContent = tmp.querySelector('summary').textContent;
          det.append(inner);
        }
      });
      box.append(det);
      return;
    }
    const wrap = h(
      'div',
      { class: 'dt-scroll', tabindex: '0', role: 'region', 'aria-label': `${caption} (scrollable table)` },
      h(
        'table',
        {},
        h('caption', { class: 'sr', text: caption }),
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            headers.map(x => h('th', { scope: 'col', text: x }))
          )
        ),
        h(
          'tbody',
          {},
          rows.map(r =>
            h(
              'tr',
              {},
              r.map((c, i) => h(i === 0 ? 'th' : 'td', i === 0 ? { scope: 'row', text: c } : { class: 'num', text: c }))
            )
          )
        )
      )
    );
    box.append(h('details', { class: 'dt' }, h('summary', { text: `Data table: ${caption} (${rows.length} rows)` }), wrap));
  }

  /* ---------------------------------------------------------------- charts (canvas) */
  function mount(box, height) {
    box.replaceChildren();
    const c = h('canvas', { role: 'img', tabindex: '0' }),
      tip = h('div', { class: 'tip' });
    box.append(c, tip);
    box.classList.add('chart');
    const fit = () => {
      const dpr = window.devicePixelRatio || 1,
        w = box.clientWidth || 600;
      c.width = w * dpr;
      c.height = height * dpr;
      c.style.height = height + 'px';
      const x = c.getContext('2d');
      x.setTransform(dpr, 0, 0, dpr, 0, 0);
      return [x, w, height];
    };
    return { c, tip, fit };
  }
  const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  const ink = c => c.replace(/^var\((.+)\)$/, (_, n) => css(n)); // chart options name a colour as 'var(--acc)' so a redraw follows the theme
  function niceTicks(lo, hi, n = 5) {
    if (!(hi > lo)) {
      hi = lo + 1;
    }
    const step0 = (hi - lo) / n,
      mag = Math.pow(10, Math.floor(Math.log10(step0))),
      r = step0 / mag;
    const step = (r < 1.5 ? 1 : r < 3 ? 2 : r < 7 ? 5 : 10) * mag,
      out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(v);
    return out;
  }
  function axes(x, w, ht, L, R, T, B, lo, hi, labels, yf) {
    x.strokeStyle = css('--line');
    x.fillStyle = css('--mut');
    x.font = '12px ' + css('--num');
    x.lineWidth = 1;
    x.textAlign = 'right';
    const y = v => T + ((hi - v) / (hi - lo)) * (ht - T - B);
    for (const t of niceTicks(lo, hi)) {
      const yy = Math.round(y(t)) + 0.5;
      x.beginPath();
      x.moveTo(L, yy);
      x.lineTo(w - R, yy);
      x.stroke();
      x.fillText(yf(t), L - 6, yy + 4);
    }
    // Width-aware tick count: a 10-character date label needs ~70px, so narrow (phone) charts get fewer
    // labels instead of overlapping into an unreadable run of text.
    const n = labels.length,
      fitK = Math.max(2, Math.floor((w - L - R) / 78)),
      k = Math.min(6, n, fitK);
    for (let i = 0; i < k; i++) {
      const idx = k === 1 ? 0 : Math.round((i * (n - 1)) / (k - 1));
      x.textAlign = i === 0 ? 'left' : i === k - 1 ? 'right' : 'center'; // edge labels stay inside the canvas
      x.fillText(String(labels[idx]).slice(0, 16), L + (w - L - R) * (n === 1 ? 0.5 : idx / (n - 1)), ht - 6);
    }
    return y;
  }
  function hover(m, labels, textFor, xOf) {
    const move = ev => {
      const r = m.c.getBoundingClientRect(),
        px = ev.clientX - r.left,
        i = xOf(px);
      if (i == null) {
        m.tip.style.display = 'none';
        return;
      }
      m.tip.textContent = textFor(i);
      m.tip.style.display = 'block';
      m.tip.style.left = Math.min(px + 12, r.width - 170) + 'px';
      m.tip.style.top = '8px';
    };
    m.c.onmousemove = move;
    m.c.onmouseleave = () => {
      m.tip.style.display = 'none';
    };
  }
  function lineChart(box, o) {
    // o: {labels, series:[{name,color,data,dash,width,area}], ranges:[{i,lo,hi,name,color}], yFmt, markers:[{i,y,glyph,color,title}], height}
    // `ranges` draws a vertical interval (e.g. a prediction interval at the forecast step). A one-point line
    // series cannot be stroked, so intervals must never be passed as `series` -- they would sit in the legend
    // while drawing nothing.
    const m = mount(box, o.height || 260);
    m.c.setAttribute('aria-label', o.aria || 'Line chart');
    const ranges = (o.ranges || []).filter(r => r && isFinite(r.lo) && isFinite(r.hi));
    const yf = o.yFmt || (v => nf(v, 2));
    let L = 62;
    const R = ranges.length ? 26 : 12,
      T = 10,
      B = 24,
      n = o.labels.length; // room for a whisker at the last step
    const draw = () => {
      const [x, w, ht] = m.fit();
      x.clearRect(0, 0, w, ht);
      let lo = Infinity,
        hi = -Infinity;
      for (const s of o.series)
        for (const v of s.data)
          if (v != null && isFinite(v)) {
            lo = Math.min(lo, v);
            hi = Math.max(hi, v);
          }
      for (const r of ranges) {
        lo = Math.min(lo, r.lo);
        hi = Math.max(hi, r.hi);
      }
      if (!isFinite(lo)) return;
      const pad = (hi - lo) * 0.06 || 1;
      lo -= pad;
      hi += pad;
      if (o.zero != null) {
        hi = Math.max(hi, o.zero);
        lo = Math.min(lo, o.zero);
      }
      x.font = '12px ' + css('--num');
      L = Math.max(62, Math.ceil(Math.max(...niceTicks(lo, hi).map(t => x.measureText(yf(t)).width))) + 16); // margin fits the widest tick label
      const y = axes(x, w, ht, L, R, T, B, lo, hi, o.labels, yf),
        xs = i => L + (w - L - R) * (n <= 1 ? 0.5 : i / (n - 1));
      if (o.zero != null) {
        x.strokeStyle = css('--line2');
        x.setLineDash([4, 3]);
        x.beginPath();
        x.moveTo(L, y(o.zero));
        x.lineTo(w - R, y(o.zero));
        x.stroke();
        x.setLineDash([]);
      }
      for (const s of o.series) {
        x.strokeStyle = ink(s.color);
        x.lineWidth = s.width || 1.6;
        x.setLineDash(s.dash || []);
        x.beginPath();
        let pen = false;
        s.data.forEach((v, i) => {
          if (v == null || !isFinite(v)) {
            pen = false;
            return;
          }
          pen ? x.lineTo(xs(i), y(v)) : x.moveTo(xs(i), y(v));
          pen = true;
        });
        x.stroke();
        x.setLineDash([]);
        if (s.area) {
          x.lineTo(xs(n - 1), y(o.zero ?? lo));
          x.lineTo(xs(0), y(o.zero ?? lo));
          x.closePath();
          x.globalAlpha = 0.18;
          x.fillStyle = ink(s.color);
          x.fill();
          x.globalAlpha = 1;
        }
      }
      for (const r of ranges) {
        // shaded band + whisker with end caps, so the interval reads without colour
        const cx = xs(r.i),
          half = Math.max(5, Math.min(12, ((w - L - R) / Math.max(n, 1)) * 0.35)),
          yt = y(r.hi),
          yb = y(r.lo);
        x.globalAlpha = 0.16;
        x.fillStyle = ink(r.color);
        x.fillRect(cx - half, yt, half * 2, yb - yt);
        x.globalAlpha = 1;
        x.strokeStyle = ink(r.color);
        x.lineWidth = 1.5;
        x.setLineDash([]);
        x.beginPath();
        x.moveTo(cx, yt);
        x.lineTo(cx, yb);
        x.moveTo(cx - half, yt);
        x.lineTo(cx + half, yt);
        x.moveTo(cx - half, yb);
        x.lineTo(cx + half, yb);
        x.stroke();
      }
      for (const mk of o.markers || []) {
        x.fillStyle = ink(mk.color);
        x.font = '12px ' + css('--sans');
        x.textAlign = 'center';
        const on = !'▲▼'.includes(mk.glyph);
        x.textBaseline = on ? 'middle' : 'alphabetic'; // a point marker sits on its value; trade arrows sit beside it
        x.fillText(mk.glyph, xs(mk.i), y(mk.y) + (on ? 0 : mk.glyph === '▲' ? 14 : -6));
        x.textBaseline = 'alphabetic';
      }
      const rangeAt = i => ranges.filter(r => r.i === i).map(r => `${r.name}: ${yf(r.lo)} – ${yf(r.hi)}`);
      hover(
        m,
        o.labels,
        i => [o.labels[i], ...o.series.map(s => `${s.name}: ${s.data[i] == null ? '—' : yf(s.data[i])}`), ...rangeAt(i)].join('\n'),
        px => {
          const i = Math.round(((px - L) / (w - L - R)) * (n - 1));
          return i >= 0 && i < n ? i : null;
        }
      );
    };
    draw();
    m.c.redraw = draw;
    new ResizeObserver(draw).observe(box);
    box.prepend(
      h(
        'div',
        { class: 'legend' },
        o.series.map(s =>
          h(
            'span',
            {},
            h('i', {
              class: 'sw',
              style: `border-color:${s.color};${s.dash ? `border-top-style:${s.dash[0] < 3 ? 'dotted' : 'dashed'}` : ''}`,
            }),
            s.name
          )
        ),
        ranges.map(r => h('span', {}, h('i', { class: 'sw sw-range', style: `border-color:${r.color};background:${r.color}` }), r.name))
      )
    );
    const rangeCols = ranges.map(r => r.name);
    dataTable(
      box,
      o.aria || 'Chart data',
      ['Date', ...o.series.map(s => s.name), ...rangeCols],
      o.labels.map((l, i) => [
        l,
        ...o.series.map(s => (s.data[i] == null ? 'n/a' : yf(s.data[i]))),
        ...ranges.map(r => (r.i === i ? `${yf(r.lo)} – ${yf(r.hi)}` : 'n/a')),
      ])
    );
  }
  function histChart(box, values, o = {}) {
    const m = mount(box, o.height || 200);
    m.c.setAttribute('aria-label', o.aria || 'Histogram');
    const nb = 24,
      lo = Math.min(...values),
      hi = Math.max(...values),
      bw = (hi - lo) / nb || 1,
      bins = Array(nb).fill(0);
    values.forEach(v => bins[Math.min(nb - 1, Math.floor((v - lo) / bw))]++);
    const draw = () => {
      const [x, w, ht] = m.fit();
      x.clearRect(0, 0, w, ht);
      const mx = Math.max(...bins),
        y = axes(x, w, ht, 40, 10, 8, 24, 0, mx * 1.05, [nf(lo, 2), '', '', '', '', nf(hi, 2)], v => nf(v, 0));
      const bwp = (w - 50) / nb;
      bins.forEach((c, i) => {
        x.fillStyle = css('--info');
        x.fillRect(40 + i * bwp + 1, y(c), bwp - 2, y(0) - y(c));
      });
      if (lo < 0 && hi > 0) {
        const zx = 40 + ((0 - lo) / (hi - lo)) * (w - 50);
        x.strokeStyle = css('--acc');
        x.beginPath();
        x.moveTo(zx, 8);
        x.lineTo(zx, ht - 24);
        x.stroke();
      }
      hover(
        m,
        [],
        i => `${nf(lo + i * bw, 2)} to ${nf(lo + (i + 1) * bw, 2)}\ncount ${bins[i]}`,
        px => {
          const i = Math.floor((px - 40) / bwp);
          return i >= 0 && i < nb ? i : null;
        }
      );
    };
    draw();
    m.c.redraw = draw;
    new ResizeObserver(draw).observe(box);
    dataTable(
      box,
      o.aria || 'Histogram',
      ['Bin (from to)', 'Count'],
      bins.map((c, i) => [`${nf(lo + i * bw, 3)} to ${nf(lo + (i + 1) * bw, 3)}`, String(c)])
    );
  }
  function candleChart(box, hist, opt) {
    // real OHLCV only; up = hollow, down = filled
    const bars = (hist && hist.bars) || [];
    if (!bars.length) {
      box.replaceChildren(empty('No historical bars', 'The provider returned no daily bars for this range.'));
      return;
    }
    const ind = hist.indicators.series,
      m = mount(box, opt.rsi ? 470 : 400);
    m.c.setAttribute(
      'aria-label',
      `Candlestick chart, ${bars.length} daily bars from ${bars[0].t} to ${bars[bars.length - 1].t}${
        opt.forecast ? '; a dashed marker to the right is a model estimate for the next trading day, not an observation' : ''
      }`
    );
    const draw = () => {
      const [x, w, ht] = m.fit();
      x.clearRect(0, 0, w, ht);
      const L = 62,
        R = 12,
        T = 8,
        B = 24,
        n = bars.length;
      const rsiH = opt.rsi ? 70 : 0,
        volH = 64,
        pB = ht - B - volH - rsiH - 8;
      let lo = Infinity,
        hi = -Infinity;
      bars.forEach(b => {
        lo = Math.min(lo, b.l);
        hi = Math.max(hi, b.h);
      });
      const fc = opt.forecast,
        FW = fc ? 56 : 0; // fixed-pixel zone for the model estimate, independent of how many bars there are
      if (fc) {
        lo = Math.min(lo, fc.low ?? fc.price);
        hi = Math.max(hi, fc.high ?? fc.price);
      }
      if (opt.bb)
        ind.bb_upper.concat(ind.bb_lower).forEach(v => {
          if (v != null) {
            lo = Math.min(lo, v);
            hi = Math.max(hi, v);
          }
        });
      const pad = (hi - lo) * 0.04;
      lo -= pad;
      hi += pad;
      const y = axes(
        x,
        w,
        ht,
        L,
        R + FW,
        T,
        ht - pB,
        lo,
        hi,
        bars.map(b => b.t),
        v => nf(v, 2)
      ); // price pane ends at pB; gridlines stop before the forecast zone
      const step = (w - L - R - FW) / n,
        cw = Math.max(1, Math.min(10, step * 0.68)),
        xs = i => L + step * (i + 0.5);
      const green = css('--gain'),
        red = css('--loss');
      bars.forEach((b, i) => {
        const up = b.c >= b.o,
          col = up ? green : red,
          cx = Math.round(xs(i)) + 0.5;
        x.strokeStyle = col;
        x.fillStyle = col;
        x.lineWidth = 1;
        x.beginPath();
        x.moveTo(cx, y(b.h));
        x.lineTo(cx, y(b.l));
        x.stroke();
        const top = y(Math.max(b.o, b.c)),
          hh = Math.max(1, Math.abs(y(b.o) - y(b.c)));
        if (up && cw > 2) {
          x.fillStyle = css('--bg');
          x.fillRect(cx - cw / 2, top, cw, hh);
          x.strokeRect(cx - cw / 2, top, cw, hh);
        } else x.fillRect(cx - cw / 2, top, cw, hh);
      });
      if (fc) {
        // MODEL ESTIMATE, not an observation: dashed whisker + open diamond, right of a divider, never a candle
        const fx = Math.round(L + n * step + FW * 0.6) + 0.5,
          dv = Math.round(L + n * step + 6) + 0.5;
        x.save();
        x.strokeStyle = css('--mut');
        x.setLineDash([2, 4]);
        x.beginPath();
        x.moveTo(dv, T);
        x.lineTo(dv, pB);
        x.stroke();
        x.strokeStyle = css('--acc');
        x.lineWidth = 1.6;
        x.setLineDash([5, 3]);
        if (fc.low != null) {
          x.beginPath();
          x.moveTo(fx, y(fc.high));
          x.lineTo(fx, y(fc.low));
          x.stroke();
          [fc.high, fc.low].forEach(v => {
            x.beginPath();
            x.moveTo(fx - 6, y(v));
            x.lineTo(fx + 6, y(v));
            x.stroke();
          });
        }
        x.setLineDash([]);
        x.fillStyle = css('--acc');
        x.font = '12px ' + css('--num');
        x.textAlign = 'center';
        x.fillText('next day', fx, ht - 6);
        const py = y(fc.price);
        x.beginPath();
        x.moveTo(fx, py - 7);
        x.lineTo(fx + 7, py);
        x.lineTo(fx, py + 7);
        x.lineTo(fx - 7, py);
        x.closePath();
        x.fillStyle = css('--bg');
        x.fill();
        x.stroke();
        x.restore();
      }
      const line = (arr, col, dash) => {
        x.strokeStyle = col;
        x.lineWidth = 1.2;
        x.setLineDash(dash || []);
        x.beginPath();
        let pen = false;
        arr.forEach((v, i) => {
          if (v == null) {
            pen = false;
            return;
          }
          pen ? x.lineTo(xs(i), y(v)) : x.moveTo(xs(i), y(v));
          pen = true;
        });
        x.stroke();
        x.setLineDash([]);
      };
      if (opt.sma20) line(ind.sma20, css('--c1'));
      if (opt.sma50) line(ind.sma50, css('--c2'), [6, 3]);
      if (opt.bb) {
        line(ind.bb_upper, css('--mut'), [3, 3]);
        line(ind.bb_lower, css('--mut'), [3, 3]);
      }
      const vmax = Math.max(...bars.map(b => b.v)) || 1,
        vy0 = pB + 8 + volH;
      x.fillStyle = css('--mut');
      x.font = '12px ' + css('--num');
      x.textAlign = 'left';
      x.fillText('Volume (max ' + big(vmax) + ')', L + 4, pB + 20);
      bars.forEach((b, i) => {
        x.globalAlpha = 0.55;
        x.fillStyle = b.c >= b.o ? green : red;
        const hh = (b.v / vmax) * (volH - 6);
        x.fillRect(Math.round(xs(i) - cw / 2), vy0 - hh, cw, hh);
        x.globalAlpha = 1;
      });
      if (opt.rsi) {
        const r0 = ht - B - rsiH,
          ry = v => r0 + ((100 - v) / 100) * rsiH;
        x.strokeStyle = css('--line');
        [30, 70].forEach(v => {
          x.beginPath();
          x.moveTo(L, ry(v));
          x.lineTo(w - R, ry(v));
          x.stroke();
          x.fillText(v, L - 6, ry(v) + 4);
        });
        x.strokeStyle = css('--info');
        x.beginPath();
        let pen = false;
        ind.rsi14.forEach((v, i) => {
          if (v == null) {
            pen = false;
            return;
          }
          pen ? x.lineTo(xs(i), ry(v)) : x.moveTo(xs(i), ry(v));
          pen = true;
        });
        x.stroke();
        x.fillText('RSI14', L - 6, r0 + 10);
      }
      hover(
        m,
        [],
        i => {
          if (i >= n)
            return fc
              ? `MODEL ESTIMATE (not observed)\nnext trading day after ${fc.asOf}\n${nf(fc.price)}${
                  fc.low != null
                    ? `\ninterval ${nf(fc.low)} – ${nf(fc.high)} (nominal ${Math.round(fc.level * 100)}%)`
                    : '\ninterval: insufficient evaluation data'
                }`
              : '';
          const b = bars[i],
            f = k => (ind[k][i] == null ? '—' : nf(ind[k][i], 2));
          return `${b.t}\nO ${nf(b.o)}  H ${nf(b.h)}\nL ${nf(b.l)}  C ${nf(b.c)}\nVol ${big(b.v)}\nSMA20 ${f('sma20')}  SMA50 ${f(
            'sma50'
          )}\nRSI14 ${f('rsi14')}`;
        },
        px => {
          if (fc && px > L + n * step + 10) return n;
          const i = Math.floor((px - L) / step);
          return i >= 0 && i < n ? i : null;
        }
      );
    };
    draw();
    m.c.redraw = draw;
    new ResizeObserver(draw).observe(box);
    box.prepend(
      h(
        'div',
        { class: 'legend' },
        opt.sma20 && h('span', {}, h('i', { class: 'sw', style: 'border-color:var(--c1)' }), '20-day average'),
        opt.sma50 && h('span', {}, h('i', { class: 'sw', style: 'border-color:var(--c2);border-top-style:dashed' }), '50-day average')
      )
    );
    const g = (k, i) => (ind[k][i] == null ? 'n/a' : nf(ind[k][i], 2));
    dataTable(
      box,
      `OHLC bars with indicators for ${symLabel(hist.instrument) || hist.instrument.key}`,
      ['Date', 'Open', 'High', 'Low', 'Close', 'Volume', 'SMA20', 'SMA50', 'RSI14'],
      bars.map((b, i) => [b.t, nf(b.o), nf(b.h), nf(b.l), nf(b.c), big(b.v), g('sma20', i), g('sma50', i), g('rsi14', i)])
    );
  }

  /* ---------------------------------------------------------------- interactive research chart (canvas, no library) */
  // Draws /api/v2/chart payloads exactly as served. The x axis is bar-indexed, so overnight, weekend and holiday breaks
  // take no space and nothing is interpolated; indicator warm-up values are null and are not drawn; a bar that is still
  // forming is drawn dashed and labelled. Panes: price (+ overlays), volume (own scale, only if the provider reports
  // volume), RSI (0-100). Interaction: drag / Shift+arrows pan, wheel / + - zoom, arrows step a keyboard cursor through
  // bars, double-click / 0 fits the whole range.
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const tParts = t => {
    const m = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?/.exec(t || '');
    return m ? { y: +m[1], mo: +m[2], d: +m[3], hm: m[4] ? `${m[4]}:${m[5]}` : null } : null;
  };
  const tFull = t => {
    const p = tParts(t);
    return !p ? t || '' : `${p.d} ${MON[p.mo - 1]} ${p.y}${p.hm ? ' ' + p.hm : ''}`;
  };
  const indLabel = e =>
    e.type === 'bb' ? `BB ${e.params.period}, ${e.params.k}` : `${e.type === 'vma' ? 'Vol MA' : e.type.toUpperCase()} ${e.params.period}`;
  const IND_COLORS = ['--c1', '--c2', '--c3', '--c4', '--c5', '--c6'];

  function proChart(box, o = {}) {
    box.replaceChildren();
    box.classList.add('chart', 'pchart');
    const ohlc = h('div', { class: 'pc-ohlc' }),
      chips = h('div', { class: 'pc-chips' });
    const c = h('canvas', { role: 'img', tabindex: '0', 'aria-roledescription': 'interactive chart' });
    const tip = h('div', { class: 'tip' }),
      state = h('div', { class: 'pc-state', hidden: true });
    const busy = h('div', { class: 'pc-busy', role: 'status', hidden: true }),
      live = h('div', { class: 'sr', 'aria-live': 'polite' });
    const stage = h('div', { class: 'pc-stage' }, c, tip, state, busy),
      tableSlot = h('div');
    box.append(h('div', { class: 'pc-legend' }, ohlc, chips), stage, live, tableSlot);
    const S2 = { d: null, view: null, vs: 0, ve: 0, cur: null, my: null, drag: null, raf: 0, g: null };
    const ind = id => S2.d.indicators.find(e => e.id === id);
    const shown = e => e.status === 'ok' && !S2.view.hidden.has(e.id);
    const colorOf = e =>
      e.type === 'bb'
        ? css('--mut')
        : e.type === 'rsi'
        ? css('--info')
        : e.type === 'vma'
        ? css('--warn')
        : css(IND_COLORS[S2.view.colors[e.id] % IND_COLORS.length]);
    const nSlots = () => (!S2.d ? 0 : S2.d.bars.length + (S2.view.fc ? 1 : 0));

    const setView = (vs, ve) => {
      const N = nSlots(),
        span = Math.min(Math.max(ve - vs, Math.min(N, 8)), N);
      if (vs < 0) vs = 0;
      if (vs + span > N) vs = N - span;
      S2.vs = vs;
      S2.ve = vs + span;
      schedule();
    };
    const fit = () => {
      const N = nSlots(),
        w = (stage.clientWidth || 800) - 70,
        vis = Math.min(N, Math.max(40, Math.floor(w / 3)));
      setView(N - vis, N);
    };
    const zoom = (f, anchor) => {
      const span = S2.ve - S2.vs,
        a = anchor == null ? (S2.vs + S2.ve) / 2 : anchor,
        ns = span * f;
      setView(a - ((a - S2.vs) / span) * ns, a - ((a - S2.vs) / span) * ns + ns);
    };
    const pan = k => setView(S2.vs + k, S2.ve + k);
    const schedule = () => {
      if (!S2.raf)
        S2.raf = requestAnimationFrame(() => {
          S2.raf = 0;
          draw();
        });
    };

    function layout(w) {
      const d = S2.d,
        vol = S2.view.volume && d.summary.volume_reported,
        rsi = d.indicators.find(e => e.pane === 'rsi' && shown(e));
      const panes = [{ id: 'price', h: w < 640 ? 280 : 360 }];
      if (vol) panes.push({ id: 'volume', h: 78 });
      if (rsi) panes.push({ id: 'rsi', h: 100, e: rsi });
      let y = 6;
      for (const p of panes) {
        p.top = y;
        p.bot = y + p.h;
        y = p.bot + 8;
      }
      return { panes, H: y - 8 + 24, L: 6, R: 64, w };
    }
    function draw() {
      if (!S2.d || !box.isConnected) return;
      const d = S2.d,
        bars = d.bars,
        n = bars.length,
        fc = S2.view.fc,
        dpr = window.devicePixelRatio || 1,
        w = stage.clientWidth || 800;
      const g = (S2.g = layout(w));
      c.width = w * dpr;
      c.height = g.H * dpr;
      c.style.height = g.H + 'px';
      const x = c.getContext('2d');
      x.setTransform(dpr, 0, 0, dpr, 0, 0);
      x.clearRect(0, 0, w, g.H);
      const pw = w - g.L - g.R,
        sw = pw / (S2.ve - S2.vs),
        X = i => g.L + (i - S2.vs + 0.5) * sw;
      g.sw = sw;
      g.X = X;
      const i0 = Math.max(0, Math.floor(S2.vs)),
        i1 = Math.min(n - 1, Math.ceil(S2.ve) - 1);
      const fcVis = fc && n >= S2.vs && n < S2.ve,
        mono = '12px ' + css('--num'),
        line = css('--line'),
        mut = css('--mut');
      const green = css('--gain'),
        red = css('--loss'),
        bg = css('--panel') || css('--bg');
      const overlays = d.indicators.filter(e => e.pane === 'price' && shown(e));
      // ---- price scale from the visible window only
      let lo = Infinity,
        hi = -Infinity;
      for (let i = i0; i <= i1; i++) {
        lo = Math.min(lo, bars[i].l);
        hi = Math.max(hi, bars[i].h);
      }
      for (const e of overlays)
        for (const k in e.lines)
          for (let i = i0; i <= i1; i++) {
            const v = e.lines[k][i];
            if (v != null) {
              lo = Math.min(lo, v);
              hi = Math.max(hi, v);
            }
          }
      if (fcVis) {
        lo = Math.min(lo, fc.low ?? fc.price);
        hi = Math.max(hi, fc.high ?? fc.price);
      }
      if (!isFinite(lo)) return;
      const pad = (hi - lo) * 0.06 || Math.abs(hi) * 0.01 || 1;
      lo -= pad;
      hi += pad;
      const P = g.panes[0],
        Y = v => P.top + ((hi - v) / (hi - lo)) * P.h;
      P.lo = lo;
      P.hi = hi;
      P.Y = Y;
      x.font = mono;
      x.lineWidth = 1;
      x.strokeStyle = line;
      x.fillStyle = mut;
      x.textAlign = 'left';
      const dec = hi < 2 ? 4 : 2;
      for (const t of niceTicks(lo, hi, 6)) {
        const yy = Math.round(Y(t)) + 0.5;
        if (yy < P.top || yy > P.bot) continue;
        x.beginPath();
        x.moveTo(g.L, yy);
        x.lineTo(w - g.R, yy);
        x.stroke();
        x.fillText(nf(t, dec), w - g.R + 6, yy + 4);
      }
      // session / day separators for intraday (they mark real breaks; nothing is drawn inside them)
      if (d.intraday) {
        x.save();
        x.strokeStyle = line;
        x.setLineDash([2, 4]);
        for (let i = Math.max(1, i0); i <= i1; i++)
          if (bars[i].t.slice(0, 10) !== bars[i - 1].t.slice(0, 10)) {
            const xx = Math.round(g.L + (i - S2.vs) * sw) + 0.5;
            x.beginPath();
            x.moveTo(xx, g.panes[0].top);
            x.lineTo(xx, g.panes[g.panes.length - 1].bot);
            x.stroke();
          }
        x.restore();
      }
      // ---- Bollinger fill, then overlays under the price
      x.save();
      x.beginPath();
      x.rect(g.L, P.top, pw, P.h);
      x.clip();
      for (const e of overlays.filter(e => e.type === 'bb')) {
        const U = e.lines.upper,
          Lw = e.lines.lower;
        x.globalAlpha = 0.07;
        x.fillStyle = css('--info');
        let run = [];
        const flush = () => {
          if (run.length > 1) {
            x.beginPath();
            run.forEach((i, k) => (k ? x.lineTo(X(i), Y(U[i])) : x.moveTo(X(i), Y(U[i]))));
            for (let k = run.length - 1; k >= 0; k--) x.lineTo(X(run[k]), Y(Lw[run[k]]));
            x.closePath();
            x.fill();
          }
          run = [];
        };
        for (let i = Math.max(0, i0 - 1); i <= Math.min(n - 1, i1 + 1); i++) {
          if (U[i] == null || Lw[i] == null) flush();
          else run.push(i);
        }
        flush();
        x.globalAlpha = 1;
      }
      const path = (arr, col, dash, width, Yf) => {
        x.strokeStyle = col;
        x.lineWidth = width || 1.4;
        x.setLineDash(dash || []);
        x.beginPath();
        let pen = false;
        for (let i = Math.max(0, i0 - 1); i <= Math.min(n - 1, i1 + 1); i++) {
          const v = arr[i];
          if (v == null) {
            pen = false;
            continue;
          }
          pen ? x.lineTo(X(i), Yf(v)) : x.moveTo(X(i), Yf(v));
          pen = true;
        }
        x.stroke();
        x.setLineDash([]);
      };
      // ---- price
      const type = S2.view.type,
        cw = Math.max(1, Math.min(14, sw * 0.7)),
        partialAt = d.last_bar_partial ? n - 1 : -1;
      if (type === 'line') {
        path(
          bars.map(b => b.c),
          css('--acc'),
          null,
          1.8,
          Y
        );
      } else
        for (let i = i0; i <= i1; i++) {
          const b = bars[i],
            up = b.c >= b.o,
            col = up ? green : red,
            cx = Math.round(X(i)) + 0.5;
          x.strokeStyle = col;
          x.fillStyle = col;
          x.lineWidth = 1;
          x.setLineDash(i === partialAt ? [3, 2] : []);
          if (type === 'ohlc') {
            const t = Math.max(2, cw / 2);
            x.beginPath();
            x.moveTo(cx, Y(b.h));
            x.lineTo(cx, Y(b.l));
            x.moveTo(cx - t, Math.round(Y(b.o)) + 0.5);
            x.lineTo(cx, Math.round(Y(b.o)) + 0.5);
            x.moveTo(cx, Math.round(Y(b.c)) + 0.5);
            x.lineTo(cx + t, Math.round(Y(b.c)) + 0.5);
            x.stroke();
          } else {
            x.beginPath();
            x.moveTo(cx, Y(b.h));
            x.lineTo(cx, Y(b.l));
            x.stroke();
            const top = Y(Math.max(b.o, b.c)),
              hh = Math.max(1, Math.abs(Y(b.o) - Y(b.c)));
            if ((up || i === partialAt) && cw > 2) {
              x.fillStyle = bg;
              x.fillRect(cx - cw / 2, top, cw, hh);
              x.strokeRect(cx - cw / 2, top, cw, hh);
            } else x.fillRect(cx - cw / 2, top, cw, hh);
          } // up = hollow, down = filled: direction is not colour-only
          x.setLineDash([]);
        }
      for (const e of overlays) {
        const col = colorOf(e);
        if (e.type === 'bb') {
          path(e.lines.upper, col, [4, 3], 1.1, Y);
          path(e.lines.lower, col, [4, 3], 1.1, Y);
          path(e.lines.middle, col, [1, 3], 1, Y);
        } else path(e.lines.value, col, e.type === 'ema' ? [6, 3] : null, 1.5, Y);
      }
      if (fcVis) {
        // MODEL ESTIMATE in its own slot to the right of the last observed bar: dashed whisker + open diamond, never a candle
        const fx = Math.round(X(n)) + 0.5,
          dv = Math.round(g.L + (n - S2.vs) * sw) + 0.5;
        x.strokeStyle = mut;
        x.setLineDash([2, 4]);
        x.beginPath();
        x.moveTo(dv, P.top);
        x.lineTo(dv, P.bot);
        x.stroke();
        x.strokeStyle = css('--acc');
        x.lineWidth = 1.6;
        x.setLineDash([5, 3]);
        if (fc.low != null) {
          x.beginPath();
          x.moveTo(fx, Y(fc.high));
          x.lineTo(fx, Y(fc.low));
          x.stroke();
        }
        x.setLineDash([]);
        const py = Y(fc.price),
          r = 6;
        x.beginPath();
        x.moveTo(fx, py - r);
        x.lineTo(fx + r, py);
        x.lineTo(fx, py + r);
        x.lineTo(fx - r, py);
        x.closePath();
        x.fillStyle = bg;
        x.fill();
        x.stroke();
      }
      x.restore();
      // ---- lower panes
      for (const p of g.panes.slice(1)) {
        x.strokeStyle = line;
        x.beginPath();
        x.moveTo(g.L, p.top - 4.5);
        x.lineTo(w - g.R, p.top - 4.5);
        x.stroke();
        x.fillStyle = mut;
        x.font = mono;
        x.textAlign = 'left';
        if (p.id === 'volume') {
          let vmax = 0;
          for (let i = i0; i <= i1; i++) vmax = Math.max(vmax, bars[i].v || 0);
          const vm = d.indicators.find(e => e.pane === 'volume' && shown(e));
          if (vm) for (let i = i0; i <= i1; i++) vmax = Math.max(vmax, vm.lines.value[i] || 0);
          vmax = vmax || 1;
          p.lo = 0;
          p.hi = vmax;
          p.Y = v => p.bot - (v / vmax) * (p.h - 4);
          for (let i = i0; i <= i1; i++) {
            const b = bars[i];
            if (b.v == null) continue;
            x.globalAlpha = 0.5;
            x.fillStyle = b.c >= b.o ? green : red;
            const hh = (b.v / vmax) * (p.h - 4);
            x.fillRect(Math.round(X(i) - cw / 2), p.bot - hh, Math.max(1, cw), hh);
          }
          x.globalAlpha = 1;
          if (vm) path(vm.lines.value, colorOf(vm), null, 1.3, p.Y);
          const vw = x.measureText('Vol').width;
          x.globalAlpha = 0.85;
          x.fillStyle = bg;
          x.fillRect(g.L + 1, p.top, vw + 6, 14);
          x.globalAlpha = 1;
          x.fillStyle = mut;
          x.fillText('Vol', g.L + 4, p.top + 11);
          x.fillText(big(vmax), w - g.R + 6, p.top + 10);
          x.fillText('0', w - g.R + 6, p.bot);
        } else {
          p.lo = 0;
          p.hi = 100;
          p.Y = v => p.top + ((100 - v) / 100) * p.h;
          x.save();
          x.setLineDash([3, 3]);
          [30, 70].forEach(v => {
            x.beginPath();
            x.moveTo(g.L, Math.round(p.Y(v)) + 0.5);
            x.lineTo(w - g.R, Math.round(p.Y(v)) + 0.5);
            x.stroke();
            x.fillText(v, w - g.R + 6, p.Y(v) + 4);
          });
          x.restore();
          x.save();
          x.beginPath();
          x.rect(g.L, p.top, pw, p.h);
          x.clip();
          path(p.e.lines.value, colorOf(p.e), null, 1.4, p.Y);
          x.restore();
          x.fillStyle = mut;
          x.fillText(indLabel(p.e), g.L + 4, p.top + 11);
        }
      }
      // ---- time axis: labels attached to absolute bar indices, so they move with the bars while panning
      const last = g.panes[g.panes.length - 1],
        k = Math.max(1, Math.ceil(84 / sw));
      x.fillStyle = mut;
      x.font = mono;
      x.textAlign = 'center';
      let prev = null;
      for (let i = Math.ceil(i0 / k) * k; i <= i1; i += k) {
        const p = tParts(bars[i].t);
        if (!p) continue;
        const lab = d.intraday
          ? prev && prev.d === p.d && prev.mo === p.mo
            ? p.hm
            : `${p.d} ${MON[p.mo - 1]}`
          : d.timeframe === '1w'
          ? `${MON[p.mo - 1]} ${p.y}`
          : prev && prev.y !== p.y
          ? String(p.y)
          : `${p.d} ${MON[p.mo - 1]}`;
        const xx = X(i);
        if (xx > g.L + 20 && xx < w - g.R - 20) x.fillText(lab, xx, last.bot + 16);
        prev = p;
      }
      // ---- crosshair
      if (S2.cur != null && S2.cur >= S2.vs && S2.cur < S2.ve) {
        const cx = Math.round(X(S2.cur)) + 0.5;
        x.save();
        x.strokeStyle = mut;
        x.setLineDash([3, 3]);
        x.beginPath();
        x.moveTo(cx, g.panes[0].top);
        x.lineTo(cx, last.bot);
        x.stroke();
        const pane = S2.my == null ? null : g.panes.find(p => S2.my >= p.top && S2.my <= p.bot);
        if (pane && pane.Y) {
          const yy = Math.round(S2.my) + 0.5,
            v = pane.lo + ((pane.bot - S2.my) / (pane.bot - pane.top)) * (pane.hi - pane.lo);
          x.beginPath();
          x.moveTo(g.L, yy);
          x.lineTo(w - g.R, yy);
          x.stroke();
          x.setLineDash([]);
          const txt = pane.id === 'volume' ? big(v) : nf(v, pane.id === 'rsi' ? 1 : dec);
          x.fillStyle = css('--raise');
          x.fillRect(w - g.R + 1, yy - 9, g.R - 2, 18);
          x.fillStyle = css('--tx');
          x.textAlign = 'left';
          x.fillText(txt, w - g.R + 5, yy + 4);
        }
        const tt = S2.cur < n ? tFull(bars[S2.cur].t) : 'next trading day (model)';
        x.setLineDash([]);
        x.font = mono;
        const tw = x.measureText(tt).width + 12,
          tx = Math.min(Math.max(g.L, cx - tw / 2), w - g.R - tw);
        x.fillStyle = css('--raise');
        x.fillRect(tx, last.bot + 4, tw, 18);
        x.fillStyle = css('--tx');
        x.textAlign = 'left';
        x.fillText(tt, tx + 6, last.bot + 16);
        x.restore();
      }
      readout();
    }
    function readout() {
      const d = S2.d,
        bars = d.bars,
        n = bars.length,
        i = S2.cur == null || S2.cur >= n + (S2.view.fc ? 1 : 0) ? n - 1 : S2.cur;
      if (i >= n) {
        const fc = S2.view.fc;
        ohlc.replaceChildren(
          h('b', { text: 'Model estimate (not an observation)' }),
          ` next trading day after ${fc.asOf}: ${nf(fc.price)}`,
          fc.low != null ? ` · interval ${nf(fc.low)} – ${nf(fc.high)}` : ' · interval unavailable'
        );
        tip.textContent = `MODEL ESTIMATE (not observed)\nnext trading day after ${fc.asOf}\n${nf(fc.price)}${
          fc.low != null ? `\ninterval ${nf(fc.low)} – ${nf(fc.high)}` : ''
        }`;
        return chipValues(null);
      }
      const b = bars[i],
        pc = i > 0 ? bars[i - 1].c : null,
        ch = pc ? (b.c / pc - 1) * 100 : null,
        [cls, gl] = dir(ch || 0),
        partial = d.last_bar_partial && i === n - 1;
      ohlc.replaceChildren(
        h('b', { text: tFull(b.t) }),
        partial ? h('span', { class: 'tag no', text: 'forming' }) : '',
        ' O ',
        h('span', { class: 'num', text: nf(b.o, 2) }),
        ' H ',
        h('span', { class: 'num', text: nf(b.h, 2) }),
        ' L ',
        h('span', { class: 'num', text: nf(b.l, 2) }),
        ' C ',
        h('span', { class: 'num', text: nf(b.c, 2) }),
        ch != null ? h('span', { class: cls }, ' ', gl, ' ', pct(ch)) : '',
        ' Vol ',
        h('span', { class: 'num', text: b.v == null ? 'n/a' : big(b.v) })
      );
      tip.textContent = `${tFull(b.t)}${partial ? ' (forming)' : ''}\nO ${nf(b.o)}  H ${nf(b.h)}\nL ${nf(b.l)}  C ${nf(b.c)}${
        ch != null ? `\nvs prev bar ${pct(ch)}` : ''
      }\nVol ${b.v == null ? 'n/a' : big(b.v)}`;
      chipValues(i);
    }
    function chipValues(i) {
      chips.querySelectorAll('[data-ind]').forEach(el => {
        const e = ind(el.dataset.ind),
          v = el.querySelector('.v');
        if (!e || !v) return;
        if (e.status !== 'ok') {
          v.textContent = `needs ${e.bars_needed} bars, have ${e.bars_available}`;
          return;
        }
        const at = k => (i == null ? null : e.lines[k][i]);
        v.textContent =
          e.type === 'bb'
            ? at('upper') == null
              ? '—'
              : `${nf(at('upper'))} / ${nf(at('middle'))} / ${nf(at('lower'))}`
            : at('value') == null
            ? '—'
            : e.type === 'vma'
            ? big(at('value'))
            : nf(at('value'), e.type === 'rsi' ? 1 : 2);
        v.title = at(e.type === 'bb' ? 'upper' : 'value') == null ? `No value: the first ${e.bars_needed} bars are warm-up` : '';
      });
    }
    function renderChips() {
      chips.replaceChildren(
        ...S2.d.indicators.map(e => {
          const hid = S2.view.hidden.has(e.id),
            lab = indLabel(e);
          return h(
            'span',
            { class: 'pc-chip' + (hid || e.status !== 'ok' ? ' off' : ''), 'data-ind': e.id },
            h('i', {
              class: 'sw',
              style: `border-color:${colorOf(e)};${e.type === 'ema' || e.type === 'bb' ? 'border-top-style:dashed' : ''}`,
            }),
            lab,
            ' ',
            h('span', { class: 'v num' }),
            e.status === 'ok'
              ? h('button', {
                  type: 'button',
                  class: 'pc-x',
                  'aria-pressed': String(!hid),
                  'aria-label': `${hid ? 'Show' : 'Hide'} ${lab}`,
                  title: hid ? 'Show' : 'Hide',
                  text: hid ? '○' : '◉',
                  onclick: () => o.onToggle && o.onToggle(e.id),
                })
              : '',
            h('button', {
              type: 'button',
              class: 'pc-x',
              'aria-label': `Remove ${lab}`,
              title: 'Remove',
              text: '×',
              onclick: () => o.onRemove && o.onRemove(e.id),
            })
          );
        })
      );
    }
    // ---- pointer / wheel / keyboard
    const idxAt = px => {
      const g = S2.g;
      if (!g) return null;
      const i = Math.floor((px - g.L) / g.sw + S2.vs);
      return i >= 0 && i < nSlots() ? i : null;
    };
    const placeTip = (px, py) => {
      if (!S2.d || S2.cur == null || S2.drag) return;
      const r = stage.getBoundingClientRect();
      tip.style.display = 'block';
      const tw = tip.offsetWidth || 170,
        th = tip.offsetHeight || 90;
      tip.style.left = (px + 16 + tw > r.width ? Math.max(0, px - tw - 16) : px + 16) + 'px';
      tip.style.top = Math.max(4, Math.min(py - th / 2, r.height - th - 4)) + 'px';
    };
    c.addEventListener('pointermove', ev => {
      if (!S2.d) return;
      const r = c.getBoundingClientRect(),
        px = ev.clientX - r.left,
        py = ev.clientY - r.top;
      if (S2.drag) {
        const dx = px - S2.drag.x;
        if (Math.abs(dx) > 3) S2.drag.moved = true;
        setView(S2.drag.vs - dx / S2.g.sw, S2.drag.ve - dx / S2.g.sw);
      }
      S2.cur = idxAt(px);
      S2.my = py;
      schedule();
      if (S2.cur == null || S2.drag) tip.style.display = 'none';
      else requestAnimationFrame(() => placeTip(px, py));
    });
    c.addEventListener('pointerleave', () => {
      if (S2.drag) return;
      S2.cur = null;
      S2.my = null;
      tip.style.display = 'none';
      schedule();
    });
    c.addEventListener('pointerdown', ev => {
      if (!S2.d || ev.button !== 0) return;
      S2.drag = { x: ev.clientX - c.getBoundingClientRect().left, vs: S2.vs, ve: S2.ve, moved: false };
      c.setPointerCapture(ev.pointerId);
      c.classList.add('grab');
    });
    const endDrag = () => {
      S2.drag = null;
      c.classList.remove('grab');
    };
    c.addEventListener('pointerup', endDrag);
    c.addEventListener('pointercancel', endDrag);
    c.addEventListener('dblclick', () => {
      if (S2.d) fit();
    });
    c.addEventListener(
      'wheel',
      ev => {
        if (!S2.d) return;
        ev.preventDefault();
        const r = c.getBoundingClientRect();
        zoom(ev.deltaY > 0 ? 1.15 : 1 / 1.15, idxAt(ev.clientX - r.left));
      },
      { passive: false }
    );
    let liveT = 0;
    const announce = () => {
      clearTimeout(liveT);
      liveT = setTimeout(() => {
        live.textContent = ohlc.textContent;
      }, 250);
    };
    c.addEventListener('keydown', ev => {
      if (!S2.d || ev.ctrlKey || ev.metaKey || ev.altKey) return;
      const n = nSlots(),
        span = S2.ve - S2.vs,
        k = ev.key;
      let used = true;
      if ((k === 'ArrowLeft' || k === 'ArrowRight') && ev.shiftKey)
        pan((k === 'ArrowLeft' ? -1 : 1) * Math.max(1, Math.round(span * 0.15)));
      else if (k === 'ArrowLeft' || k === 'ArrowRight' || k === 'Home' || k === 'End') {
        const base = S2.cur == null ? Math.min(n - 1, Math.ceil(S2.ve) - 1) : S2.cur;
        S2.cur = k === 'Home' ? 0 : k === 'End' ? n - 1 : Math.max(0, Math.min(n - 1, base + (k === 'ArrowLeft' ? -1 : 1)));
        S2.my = null;
        if (S2.cur < S2.vs) setView(S2.cur, S2.cur + span);
        else if (S2.cur >= S2.ve) setView(S2.cur - span + 1, S2.cur + 1);
        else schedule();
        const g = S2.g;
        if (g) requestAnimationFrame(() => placeTip(g.X(S2.cur), g.panes[0].top + g.panes[0].h / 2));
        announce();
      } else if (k === '+' || k === '=') zoom(1 / 1.25, S2.cur);
      else if (k === '-' || k === '_') zoom(1.25, S2.cur);
      else if (k === '0') fit();
      else if (k === 'Escape') {
        S2.cur = null;
        tip.style.display = 'none';
        schedule();
      } else used = false;
      if (used) {
        ev.preventDefault();
        ev.stopPropagation();
      }
    });
    c.addEventListener('blur', () => {
      tip.style.display = 'none';
    });
    const ro = new ResizeObserver(() => {
      if (!box.isConnected) {
        ro.disconnect();
        return;
      }
      schedule();
    });
    ro.observe(stage);
    c.redraw = schedule;

    return {
      setData(d, view, keepView) {
        // view: {type, volume, hidden:Set, colors:{id:i}, fc}
        const prevN = nSlots();
        S2.d = d;
        S2.view = view;
        state.hidden = true;
        c.hidden = false;
        if (!keepView || nSlots() !== prevN) fit();
        else schedule();
        const bars = d.bars,
          first = bars[0].t,
          lastT = bars[bars.length - 1].t;
        c.setAttribute(
          'aria-label',
          `${d.timeframe_label} ${view.type === 'line' ? 'line' : view.type === 'ohlc' ? 'OHLC bar' : 'candlestick'} chart for ${symLabel(
            d.instrument
          )}, ${bars.length} bars from ${tFull(first)} to ${tFull(lastT)}, exchange time (${d.timezone})${
            d.last_bar_partial ? '; the newest bar is still forming' : ''
          }${
            view.fc ? '; the dashed marker after the last bar is a model estimate for the next trading day, not an observation' : ''
          }. Arrow keys step through bars, plus and minus zoom.`
        );
        renderChips();
        tableSlot.replaceChildren();
        const vis = d.indicators.filter(e => e.status === 'ok');
        dataTable(
          tableSlot,
          `${d.timeframe_label} bars for ${symLabel(d.instrument)} (${d.timezone})`,
          ['Time', 'Open', 'High', 'Low', 'Close', 'Volume', ...vis.map(indLabel)],
          () =>
            bars.map((b, i) => [
              tFull(b.t),
              nf(b.o),
              nf(b.h),
              nf(b.l),
              nf(b.c),
              b.v == null ? 'n/a' : big(b.v),
              ...vis.map(e => {
                const v = e.lines[e.type === 'bb' ? 'middle' : 'value'][i];
                return v == null ? 'n/a' : nf(v, 2);
              }),
            ])
        );
      },
      setState(node) {
        S2.d = null;
        c.hidden = true;
        tip.style.display = 'none';
        chips.replaceChildren();
        ohlc.replaceChildren();
        tableSlot.replaceChildren();
        state.replaceChildren(node);
        state.hidden = false;
      },
      setBusy(on, text) {
        busy.hidden = !on;
        box.setAttribute('aria-busy', on ? 'true' : 'false');
        busy.replaceChildren(h('span', { class: 'spin' }), text || 'Loading…');
      },
      zoomIn() {
        if (S2.d) zoom(1 / 1.25);
      },
      zoomOut() {
        if (S2.d) zoom(1.25);
      },
      fit() {
        if (S2.d) fit();
      },
      hasData: () => !!S2.d,
    };
  }

  /* ---------------------------------------------------------------- shared UI pieces */
  const panel = (title, body, foot, right, cls) =>
    nameTables(
      title,
      h(
        'section',
        { class: 'pan' + (cls ? ' ' + cls : '') },
        h('div', { class: 'pan-hd' }, h('h2', { text: title }), right || ''),
        h('div', { class: 'bd' }, body),
        foot ? h('div', { class: 'pan-ft', text: foot }) : ''
      )
    );
  // A table without its own label takes its panel's title, so screen readers can tell the tables of a page apart.
  const nameTables = (title, el) => {
    for (const t of el.querySelectorAll(`.tw[aria-label="${TABLE_LABEL}"]`)) t.setAttribute('aria-label', title);
    return el;
  };
  const TABLE_LABEL = 'Data table (scrollable)';
  const bento = (...tiles) => h('div', { class: 'bento' }, ...tiles);
  const empty = (t, msg, action) =>
    h('div', { class: 'empty' }, h('b', { text: t }), msg, action ? h('div', { style: 'margin-top:10px' }, action) : '');
  const note = (kind, ...c) => h('div', { class: 'note ' + kind }, c);
  const MODEL_NAMES = {
    actual: 'Actual close',
    naive: 'Naive (last close)',
    drift: 'Drift',
    linear_regression: 'Linear Regression',
    lstm: 'LSTM',
    lr_lstm_ensemble: 'Ensemble (LR + LSTM)',
  };
  const modelName = k => MODEL_NAMES[k] || String(k).replace(/_/g, ' ');
  const verdictText = s =>
    String(s || '')
      .replace(/\b(linear_regression|lr_lstm_ensemble|lstm|drift|naive)(?=:)/g, modelName)
      .replace(/ -- /g, ', ')
      .replace(/\.$/, ''); // server verdicts carry model keys
  const metric = (l, v, cls, title) =>
    h('div', { class: 'metric', title }, h('div', { class: 'l', text: l }), h('div', { class: 'v ' + (cls || ''), text: v }));
  const loading = t => h('div', { class: 'empty' }, h('span', { class: 'spin' }), t || 'Loading…');
  function table(cols, rows, o = {}) {
    // Scrollable region must be keyboard-focusable (WCAG 2.1.1) and named, so arrow keys can scroll a wide table.
    return h(
      'div',
      { class: 'tw', tabindex: '0', role: 'region', 'aria-label': o.label || TABLE_LABEL },
      h(
        'table',
        {},
        h(
          'thead',
          {},
          h(
            'tr',
            {},
            cols.map(c => h('th', { scope: 'col', class: c.num ? 'num' : '', text: c.h }))
          )
        ),
        h(
          'tbody',
          {},
          rows.map(r =>
            h(
              'tr',
              {},
              cols.map(c => {
                const v = c.f(r);
                return h('td', { class: (c.num ? 'num ' : '') + (c.cls ? c.cls(r) : '') }, v);
              })
            )
          )
        )
      )
    );
  }
  const errBox = (e, retryFn) => {
    const act =
      retryFn && e && e.isRetryable
        ? h('button', { class: 'btn sm', type: 'button', style: 'margin-left:8px', text: 'Retry', onclick: () => retryFn() })
        : null;
    return note(
      'err',
      h('b', { text: e && e.isTimeout ? 'Request timed out. ' : 'Could not load. ' }),
      (e && e.message) || 'Unknown error.',
      act
    );
  };
  function go(route) {
    location.hash = '#/' + route;
  }
  function needSymbol() {
    return empty(
      'Choose an instrument',
      'Type a symbol in the bar above. Use NSE:RELIANCE or BSE:RELIANCE for Indian listings, VOD.L for London, or a bare symbol like AAPL for US.',
      h(
        'div',
        { class: 'row', style: 'justify-content:center' },
        DEFAULT_TOP_PILLS.map(sym => h('button', { class: 'btn sm', type: 'button', text: sym, onclick: () => setSymbol(sym) }))
      )
    );
  }

  /* ---------------------------------------------------------------- quote strip */
  let _quoteSeq = 0,
    _quoteCtrl = null,
    _quoteInFlightSym = null,
    _quoteInFlightForce = false,
    _quoteInFlightPromise = null;
  function abortQuoteFetch() {
    _quoteSeq++;
    if (_quoteCtrl) {
      try {
        _quoteCtrl.abort();
      } catch {
        /* ignore */
      }
      _quoteCtrl = null;
    }
    _quoteInFlightSym = null;
    _quoteInFlightForce = false;
    _quoteInFlightPromise = null;
  }
  function loadQuote(force) {
    const sym = S.symbol;
    if (!sym || isSignedOut()) return Promise.resolve();
    if (!force && _quoteInFlightPromise && _quoteInFlightSym === sym) return _quoteInFlightPromise;
    if (force && _quoteInFlightPromise && _quoteInFlightSym === sym && _quoteInFlightForce) return _quoteInFlightPromise;
    const mySeq = ++_quoteSeq;
    if (_quoteCtrl) {
      try {
        _quoteCtrl.abort();
      } catch {
        /* ignore */
      }
    }
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    _quoteCtrl = ctrl;
    _quoteInFlightSym = sym;
    _quoteInFlightForce = !!force;
    const run = (async () => {
      try {
        const q = await api(
          `/quote?symbol=${encodeURIComponent(sym)}${force ? '&force=1' : ''}`,
          undefined,
          'GET',
          ctrl ? { signal: ctrl.signal } : undefined
        );
        if (mySeq !== _quoteSeq || S.symbol !== sym) return;
        S.quote = q;
        S.retrieved = Date.now();
        S.lastRenderTs = new Date().toISOString();
      } catch (e) {
        if (mySeq !== _quoteSeq || S.symbol !== sym || (e && e.isCancelled)) return;
        S.quote = { symbol: sym, freshness: 'unavailable', error: e.message };
        S.lastRenderTs = new Date().toISOString();
      } finally {
        if (_quoteCtrl === ctrl) {
          _quoteCtrl = null;
          _quoteInFlightSym = null;
          _quoteInFlightForce = false;
          _quoteInFlightPromise = null;
        }
      }
      if (mySeq !== _quoteSeq || S.symbol !== sym) return;
      renderStrip();
      schedule();
    })();
    _quoteInFlightPromise = run;
    return run;
  }
  const DEFAULT_TOP_PILLS = ['AAPL', 'MSFT', 'NSE:TCS', 'NVDA'];
  function updateTopPills() {
    const box = document.getElementById('top-pills');
    if (box) {
      const seen = new Set(),
        syms = [];
      const push = s => {
        const u = String(s || '')
          .trim()
          .toUpperCase();
        if (u && !seen.has(u)) {
          seen.add(u);
          syms.push(u);
        }
      };
      if (Array.isArray(S.portfolioSyms)) S.portfolioSyms.forEach(push);
      const w = typeof wlDefault === 'function' ? wlDefault() : null;
      if (w && Array.isArray(w.symbols)) w.symbols.forEach(push);
      const list = syms.length ? syms.slice(0, 4) : DEFAULT_TOP_PILLS;
      const prev = [...box.querySelectorAll('.pill')].map(b => b.dataset.sym);
      if (prev.length !== list.length || prev.some((s, i) => s !== list[i])) {
        box.replaceChildren(...list.map(sym => h('button', { type: 'button', class: 'pill', 'data-sym': sym, text: sym })));
      }
    }
    document.querySelectorAll('#top-pills .pill').forEach(b => {
      b.classList.toggle('act', b.dataset.sym === S.symbol);
    });
  }
  async function hydrateTopPills() {
    if (isSignedOut()) return;
    try {
      if (!WL.data) WL.data = await api('/watchlists', undefined, undefined, { silent: true });
      updateTopPills();
    } catch {
      /* fallback defaults stay rendered */
    }
  }
  function syncQuoteTabindex() {
    const box = document.getElementById('quote');
    if (!box) return;
    if (box.scrollWidth > box.clientWidth + 1) box.setAttribute('tabindex', '0');
    else box.removeAttribute('tabindex');
  }
  function renderStrip() {
    const q = S.quote,
      box = $('#quote');
    box.replaceChildren();
    updateTopPills();
    if (!q) {
      box.append(h('span', { class: 'mu', text: 'No instrument selected' }));
      syncQuoteTabindex();
      return;
    }
    const chg = q.price != null && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null,
      [cls, g] = dir(chg || 0);
    box.append(
      h('b', { text: symLabel(q) || S.symbol }),
      h('span', { class: 'px', text: q.price != null ? nf(q.price, 2) : '—' }),
      h('span', { class: 'mu', text: q.currency || '' }),
      chg != null ? h('span', { class: cls, title: 'Change vs previous close' }, g, ' ', pct(chg)) : '',
      badge(q),
      h('span', { class: 'mu', text: q.session ? `session: ${q.session}` : '' })
    );
    const pv = $('#prov');
    if (q.error && q.price == null) pv.textContent = `No quote: ${q.error}`;
    else
      pv.replaceChildren(
        h('span', { text: provenanceShort(q) }),
        ' ',
        h('details', { class: 'prov-more' }, h('summary', { text: 'All timestamps' }), h('div', { text: provenance(q) }))
      );
    pv.className = 'dim prov' + (q.is_stale ? ' dn' : '');
    updateRailFooter(q);
    refreshOverviewHero();
    if (S.onQuote && cur() === 'research') S.onQuote();
    syncQuoteTabindex();
  }
  function schedule() {
    clearTimeout(S.timers.q);
    const sec = Number(prefs.refresh);
    if (!sec || isSignedOut()) {
      S.nextRefresh = 0;
      return;
    }
    S.nextRefresh = Date.now() + sec * 1000;
    S.timers.q = setTimeout(() => {
      if (isSignedOut()) {
        S.nextRefresh = 0;
        return;
      }
      if (!document.hidden) {
        loadQuote(true);
        if (cur() === 'overview') loadWatchQuotes(false);
      } else schedule();
    }, sec * 1000);
  }
  setInterval(() => {
    const el = $('#age');
    if (!el) return;
    const t = S.retrieved ? Math.round((Date.now() - S.retrieved) / 1000) : null;
    el.textContent =
      t == null
        ? ''
        : `updated ${age(t)} ago` +
          (S.nextRefresh ? ` · next in ${Math.max(0, Math.round((S.nextRefresh - Date.now()) / 1000))}s` : ' · auto-refresh off');
  }, 1000);
  function setSymbol(sym) {
    S.symbol = sym.trim().toUpperCase();
    store.set('ws.symbol', S.symbol);
    abortQuoteFetch();
    ++_forecastRestoreSeq;
    ++_forecastRunSeq;
    _forecastRestoredKey = null;
    clearActiveJob();
    S.hist = null;
    S.quote = null;
    S.retrieved = 0;
    S.forecast = null;
    S.fkey = null;
    try {
      sessionStorage.removeItem('ws.fkey');
    } catch {
      /* ignore */
    }
    S.forecastExpired = null;
    $('#sym').value = S.symbol;
    renderStrip();
    loadQuote();
    render();
  }

  /* ---------------------------------------------------------------- views */
  const VIEWS = {};

  VIEWS.overview = async root => {
    root.append(
      h('h1', { text: 'Market Overview' }),
      h('p', { class: 'sub', text: 'Indices, your watchlist, paper portfolio and alerts in one place. Every price says how fresh it is.' })
    );
    const heroCard = overviewHero();

    const wlBody = h('div', { id: 'wl' });
    const wlMsg = msgLine();
    const addForm = h(
      'form',
      {
        class: 'row',
        onsubmit: async e => {
          // adds to the DEFAULT server-side watchlist
          e.preventDefault();
          const v = $('#wl-in').value.trim();
          if (!v) return;
          try {
            const d = WL.data || (await wlLoad());
            const r = await wlAdd(d.default_id, v);
            $('#wl-in').value = '';
            wlMsg.ok(`Added ${r.added}.`);
          } catch (x) {
            wlMsg.err(x.message);
          }
          loadWatchQuotes();
        },
      },
      h(
        'div',
        { class: 'fld' },
        h('label', { for: 'wl-in', text: 'Add to watchlist' }),
        h('input', { class: 'inp', id: 'wl-in', placeholder: 'e.g. NSE:TCS', autocomplete: 'off' })
      ),
      h('button', { class: 'btn', type: 'submit', text: 'Add' }),
      h('button', { class: 'btn', type: 'button', text: 'Refresh now', onclick: () => loadWatchQuotes(true) })
    );
    const wlPanel = panel(
      'Watchlist',
      [addForm, wlMsg, h('div', { style: 'margin-top:10px' }, wlBody)],
      'Your default watchlist, saved on this server. Quotes are cached briefly.',
      h('a', { href: '#/watchlists', text: 'All watchlists' })
    );

    let centerTile;
    if (S.symbol) {
      const chartBox = h('div', {});
      const chartStats = h('div', { class: 'grid g3', style: 'margin-top:10px' });
      let chartMode = 'candles';
      let loadedHs = null;

      const renderCenter = () => {
        chartBox.replaceChildren();
        if (!loadedHs) return;
        const hs = loadedHs;
        const b = hs.bars || [];
        if (!b.length) {
          chartBox.replaceChildren(empty('No historical bars', 'The provider returned no daily bars for this range.'));
          chartStats.replaceChildren();
          return;
        }
        const last = b[b.length - 1],
          hi = Math.max(...b.map(x => x.h)),
          lo = Math.min(...b.map(x => x.l)),
          avgv = b.reduce((a, x) => a + x.v, 0) / b.length;
        const fcPayload =
          S.forecast && S.forecast.instrument && S.forecast.instrument.yahoo_symbol === hs.instrument.yahoo_symbol ? S.forecast : null;
        const fcOpt = () =>
          fcPayload
            ? {
                price: fcPayload.final_price,
                asOf: fcPayload.as_of_bar,
                level: (fcPayload.interval || {}).nominal_coverage || 0.8,
                low: fcPayload.interval && fcPayload.interval.status === 'ok' ? fcPayload.interval.low : null,
                high: fcPayload.interval && fcPayload.interval.status === 'ok' ? fcPayload.interval.high : null,
              }
            : null;

        if (
          chartMode === 'models' &&
          fcPayload &&
          fcPayload.evaluation &&
          fcPayload.evaluation.series &&
          fcPayload.evaluation.series.length
        ) {
          const ev = fcPayload.evaluation;
          const colMap = {
            actual: 'var(--tx)',
            naive: 'var(--dim)',
            drift: 'var(--mut)',
            linear_regression: 'var(--c2)',
            lstm: 'var(--c1)',
            lr_lstm_ensemble: 'var(--acc)',
          };
          const seriesList = ['actual', 'naive', 'drift', 'linear_regression', 'lstm', 'lr_lstm_ensemble']
            .filter(k => ev.series.some(s => s[k] != null))
            .map(k => ({
              name: modelName(k),
              color: colMap[k] || 'var(--mut)',
              data: ev.series.map(s => s[k] ?? null),
              dash: k === 'naive' || k === 'drift' ? [3, 3] : null,
              width: k === 'actual' ? 2 : 1.3,
            }));
          lineChart(chartBox, {
            labels: ev.series.map(s => s.date),
            aria: `Out-of-sample actual vs model predictions for ${S.symbol}`,
            series: seriesList,
          });
          chartStats.replaceChildren(
            metric('Test period', `${ev.period.start} → ${ev.period.end}`),
            metric('Held-out days', `${ev.n_obs} sessions`),
            metric('Ensemble RMSE', nf((ev.models.find(m => m.model === 'lr_lstm_ensemble') || {}).rmse, 3))
          );
        } else {
          candleChart(chartBox, hs, { sma20: true, sma50: true, forecast: fcOpt() });
          chartStats.replaceChildren(
            metric(`Last close, ${last.t}`, nf(last.c)),
            metric('High and low in range', `${nf(hi)} / ${nf(lo)}`),
            metric('Average volume', big(avgv))
          );
        }
      };

      let toggleGroup = null;
      const fcCheck =
        S.forecast && S.forecast.instrument && S.forecast.instrument.yahoo_symbol === (S.quote ? S.quote.yahoo_symbol : S.symbol)
          ? S.forecast
          : null;
      if (fcCheck && fcCheck.evaluation && fcCheck.evaluation.series && fcCheck.evaluation.series.length) {
        const bCandles = h('button', { class: 'btn sm act', type: 'button', text: 'Candlesticks' });
        const bModels = h('button', { class: 'btn sm', type: 'button', text: 'Actual vs models' });
        bCandles.onclick = () => {
          chartMode = 'candles';
          bCandles.className = 'btn sm act';
          bModels.className = 'btn sm';
          renderCenter();
        };
        bModels.onclick = () => {
          chartMode = 'models';
          bModels.className = 'btn sm act';
          bCandles.className = 'btn sm';
          renderCenter();
        };
        toggleGroup = h('div', { class: 'btn-group' }, bCandles, bModels);
      }

      let ovSeq = 0;
      const ovSym = S.symbol;
      centerTile = panel(
        `${S.symbol} daily prices`,
        [chartBox, chartStats],
        'Historical daily bars. A marker shows the model estimate once a forecast has run.',
        toggleGroup
      );
      function loadOverviewChart() {
        const my = ++ovSeq;
        chartBox.setAttribute('aria-busy', 'true');
        chartBox.replaceChildren(loading('Loading prices…'));
        api(`/history?symbol=${encodeURIComponent(ovSym)}&period=${prefs.period}`)
          .then(hs => {
            if (my !== ovSeq || cur() !== 'overview' || S.symbol !== ovSym || !chartBox.isConnected) return;
            S.hist = hs;
            loadedHs = hs;
            renderCenter();
          })
          .catch(e => {
            if (my !== ovSeq || cur() !== 'overview' || S.symbol !== ovSym || !chartBox.isConnected) return;
            chartBox.replaceChildren(errBox(e, loadOverviewChart));
          })
          .finally(() => {
            if (my === ovSeq) chartBox.setAttribute('aria-busy', 'false');
          });
      }
      loadOverviewChart();
    } else {
      centerTile = panel('Open an instrument', [
        h('p', { class: 'dim', style: 'margin:0 0 8px', text: 'Pick one here or type a symbol in the bar above.' }),
        h(
          'div',
          { class: 'ov-pick' },
          h(
            'button',
            { type: 'button', onclick: () => setSymbol('AAPL') },
            h('b', { text: 'AAPL' }),
            h('span', { class: 'dim', text: 'Apple Inc. (NASDAQ)' })
          ),
          h(
            'button',
            { type: 'button', onclick: () => setSymbol('MSFT') },
            h('b', { text: 'MSFT' }),
            h('span', { class: 'dim', text: 'Microsoft Corp. (NASDAQ)' })
          ),
          h(
            'button',
            { type: 'button', onclick: () => setSymbol('NVDA') },
            h('b', { text: 'NVDA' }),
            h('span', { class: 'dim', text: 'NVIDIA Corp. (NASDAQ)' })
          ),
          h(
            'button',
            { type: 'button', onclick: () => setSymbol('NSE:TCS') },
            h('b', { text: 'NSE:TCS' }),
            h('span', { class: 'dim', text: 'Tata Consultancy (NSE)' })
          ),
          h(
            'button',
            { type: 'button', onclick: () => setSymbol('NSE:RELIANCE') },
            h('b', { text: 'NSE:RELIANCE' }),
            h('span', { class: 'dim', text: 'Reliance Industries (NSE)' })
          ),
          h(
            'button',
            { type: 'button', onclick: () => setSymbol('VOD.L') },
            h('b', { text: 'VOD.L' }),
            h('span', { class: 'dim', text: 'Vodafone Group (LSE)' })
          )
        ),
      ]);
    }

    const fcCurrent =
      S.forecast && S.forecast.instrument && S.symbol && S.forecast.instrument.yahoo_symbol === (S.quote ? S.quote.yahoo_symbol : S.symbol)
        ? S.forecast
        : null;
    let evalTile;
    if (fcCurrent && fcCurrent.evaluation) {
      const ev = fcCurrent.evaluation;
      const na = (r, k) =>
        r[k] == null ? h('span', { class: 'dim', title: (r.unavailable || {})[k] || 'unavailable', text: 'n/a' }) : null;
      const evalCols = [
        { h: 'Model / Baseline', f: r => modelName(r.model) },
        { h: 'N', num: 1, f: r => r.n_obs },
        { h: 'Price RMSE ($)', num: 1, f: r => na(r, 'rmse') || nf(r.rmse, 3) },
        { h: 'Price MAE ($)', num: 1, f: r => na(r, 'mae') || nf(r.mae, 3) },
        { h: 'Dir. Acc. (%)', num: 1, f: r => na(r, 'directional_accuracy_pct') || nf(r.directional_accuracy_pct, 1) + '%' },
        {
          h: 'vs Naive RMSE (%)',
          num: 1,
          cls: r => (r.rmse_improvement_vs_naive_pct > 0 ? 'up' : r.rmse_improvement_vs_naive_pct < 0 ? 'dn' : ''),
          f: r =>
            r.model === 'naive'
              ? 'Baseline (0.0%)'
              : na(r, 'rmse_improvement_vs_naive_pct') ||
                (r.rmse_improvement_vs_naive_pct > 0 ? '▲ +' : '▼ ') +
                  pct(r.rmse_improvement_vs_naive_pct, 1) +
                  (r.rmse_improvement_vs_naive_pct < 0 ? ' (underperforms)' : ''),
        },
        {
          h: '95% Bootstrap CI',
          num: 1,
          f: r =>
            r.model === 'naive'
              ? '—'
              : r.rmse_improvement_ci95
              ? `[${nf(r.rmse_improvement_ci95[0], 1)}%, ${nf(r.rmse_improvement_ci95[1], 1)}%]`
              : 'n/a',
        },
      ];

      const iv = fcCurrent.interval;
      const intervalSummary =
        iv && iv.status === 'ok'
          ? h(
              'div',
              { class: 'dim dim-xs-mt' },
              `${cov(iv)} prediction interval: ${money(iv.low, fcCurrent.target.currency)} – ${money(
                iv.high,
                fcCurrent.target.currency
              )} (nominal ${Math.round(iv.nominal_coverage * 100)}% coverage, calibrated on ${iv.calibration.n} prior residuals).`
            )
          : h('div', { class: 'dim dim-xs-mt' }, 'Prediction interval: insufficient evaluation data.');

      evalTile = panel(
        `Models against the naive guess (${S.symbol})`,
        [
          table(evalCols, ev.models, { label: 'Model Benchmark vs Baselines' }),
          h(
            'div',
            { style: 'margin-top:10px' },
            note(
              ev.status === 'insufficient_evaluation_data' ? 'warn' : ev.beats_naive ? 'ok' : '',
              h('b', { text: 'Verdict: ' }),
              verdictText(ev.conclusion) + '.'
            ),
            intervalSummary,
            h(
              'div',
              { class: 'dim dim-xs' },
              `Held-out period: ${ev.period.start} → ${ev.period.end} (${ev.n_obs} trading days) · 1-day ahead horizon · Target: ${ev.target}. Statistical uncertainty is not guaranteed future accuracy or profitability.`
            )
          ),
        ],
        'Evaluated on strictly held-out chronological test split. Training sets and scalers never saw these observations.',
        h('a', { class: 'btn sm', href: '#/evaluation', text: 'Full evaluation' }),
        'c12'
      );
    } else {
      const fcState = forecastFeatureState();
      const isUnknown = fcState === 'unknown',
        isDis = fcState === 'disabled';
      evalTile = panel(
        'Models against the naive guess',
        [
          empty(
            isDis ? 'Model fitting is off on this server' : isUnknown ? 'Forecast Capabilities Unverified' : 'No comparison yet',
            isDis
              ? 'Forecasting and model fitting run in the local Model Lab only. In our recorded test on 4 US stocks over 99 days, these models did not beat naive persistence.'
              : isUnknown
              ? META_STATE.status === 'error'
                ? 'Could not load server capabilities (/api/v2/meta). Forecasting actions stay disabled until server capabilities are confirmed.'
                : 'Checking server capabilities…'
              : S.symbol
              ? `Optional Model Lab diagnostic for ${S.symbol}: compares LSTM and Linear Regression against naive persistence baselines. Models are not validated to outperform naive persistence.`
              : 'Select an instrument from the top bar to inspect quotes, historical price action, and experimental Model Lab diagnostics.',
            h(
              'div',
              { class: 'row', style: 'justify-content:center;gap:8px;margin-top:8px' },
              S.symbol && fcState === 'enabled' ? h('a', { class: 'btn pri sm', href: '#/forecast', text: 'Open Forecast Lab' }) : null,
              isUnknown && META_STATE.status === 'error'
                ? h('button', { class: 'btn pri sm', type: 'button', text: 'Retry capabilities check', onclick: retryMetaAndRender })
                : null,
              h('a', { class: 'btn sm', href: '#/evaluation', text: 'How models are scored' })
            )
          ),
        ],
        'Experimental comparison against naive persistence (t+1 = t) and drift baselines on held-out days.',
        null,
        'c12'
      );
    }

    let fcTile;
    const _fcState = forecastFeatureState();
    if (fcCurrent) {
      const fc = fcCurrent,
        [k, g] = dir(fc.pct_change);
      const iv = fc.interval;
      fcTile = panel(
        'Model Forecast Snapshot',
        [
          verdictNote(fc),
          h(
            'div',
            { class: 'grid g2' },
            metric('Next close, estimated', money(fc.final_price, fc.target.currency)),
            metric('Implied move', `${g} ${pct(fc.pct_change)}`, k)
          ),
          h(
            'div',
            { style: 'margin-top:10px' },
            h('div', { class: 'dim', text: `As of bar ${fc.as_of_bar} · Horizon: ${fc.horizon}` }),
            iv && iv.status === 'ok'
              ? h('div', {
                  class: 'dim',
                  text: `${cov(iv)} interval: ${money(iv.low, fc.target.currency)} – ${money(iv.high, fc.target.currency)}`,
                })
              : h('div', { class: 'dim', text: 'Interval: insufficient evaluation data' }),
            h(
              'div',
              { class: 'dim dim-xs' },
              `Ensemble weights: LR ${(fc.weights_used.linear_regression * 100).toFixed(0)}%, LSTM ${(fc.weights_used.lstm * 100).toFixed(
                0
              )}%, AI 0%`
            ),
            h('div', { style: 'margin-top:8px' }, h('a', { class: 'btn sm', href: '#/forecast', text: 'Open Forecast Lab' }))
          ),
        ],
        'Experimental Model Lab output only — not validated to beat naive persistence or predict returns.',
        null,
        'c4'
      );
    } else {
      fcTile = panel(
        'Model Forecast Snapshot',
        empty(
          _fcState === 'disabled' ? 'Local Model Lab Only' : _fcState === 'unknown' ? 'Capabilities Unknown' : 'No active forecast',
          _fcState === 'disabled'
            ? 'Forecast computation is disabled on cloud production hosts. Run locally to evaluate Model Lab experiments.'
            : _fcState === 'unknown'
            ? META_STATE.status === 'error'
              ? 'Server capabilities (/api/v2/meta) could not be loaded. Retry before opening Model Lab.'
              : 'Checking server capabilities…'
            : S.symbol
            ? `Inspect an experimental diagnostic in Forecast Lab for ${S.symbol}.`
            : 'Select an instrument to inspect experimental Model Lab tools.',
          _fcState === 'enabled'
            ? h('a', { class: 'btn pri sm', href: '#/forecast', text: 'Open Forecast Lab' })
            : _fcState === 'unknown' && META_STATE.status === 'error'
            ? h('button', { class: 'btn sm', type: 'button', text: 'Retry', onclick: retryMetaAndRender })
            : null
        ),
        null,
        null,
        'c4'
      );
    }

    const modelHealthTile = panel(
      'System status',
      [workstationHealthKv(), quoteDetails()],
      'Risk limits are enforced server-side on every order.',
      h('a', { class: 'btn sm', href: '#/health', text: 'Data & model health' }),
      'c12'
    );

    const indices = h('section', { class: 'ov-indices c12', 'aria-label': 'Market indices' }, loading('Loading market indices…'));
    const movers = h('div', { id: 'ov-movers' }),
      paper = h('div', {}, loading()),
      alertBox = h('div', {}, loading());
    const moversPanel = panel(
      'Gainers and losers',
      movers,
      'Change since the previous close, among the symbols in your watchlist and the tape. Not the whole market.'
    );
    const summary = cls => [
      panel('Paper portfolio', paper, 'Simulated money, not a real account.', h('a', { href: '#/portfolio', text: 'Open portfolio' }), cls),
      panel(
        'Alerts',
        alertBox,
        'Checked against completed daily bars, only when you run them.',
        h('a', { href: '#/alerts', text: 'Open alerts' }),
        cls
      ),
    ];
    // Without an instrument there is no forecast to show, and evalTile already explains the models.
    root.append(
      S.symbol
        ? bento(
            indices,
            heroCard,
            h('div', { class: 'ov-side c8' }, centerTile, evalTile),
            h('div', { class: 'ov-side c4' }, wlPanel, moversPanel),
            summary('c4'),
            fcTile,
            modelHealthTile
          )
        : bento(
            indices,
            heroCard,
            h('div', { class: 'ov-side c8' }, wlPanel, moversPanel, evalTile),
            h('div', { class: 'ov-side c4' }, centerTile, summary()),
            modelHealthTile
          )
    );
    drawMovers();
    loadIndices(indices);
    loadPaperSummary(paper);
    loadAlertSummary(alertBox);
    loadWatchQuotes();
  };

  /* ---- dashboard panels: each one loads, fails and retries on its own */
  const INDICES = [
    ['^GSPC', 'S&P 500'],
    ['^IXIC', 'Nasdaq'],
    ['^FTSE', 'FTSE 100'],
    ['^NSEI', 'Nifty 50'],
    ['^BSESN', 'Sensex'],
    ['^VIX', 'VIX'],
  ];
  const chgPct = q => (q.price != null && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null);
  const chgEl = c => (c == null ? '—' : h('span', { class: dir(c)[0], text: `${dir(c)[1]} ${pct(c)}` }));
  const freshEl = q => {
    const [g, label] = FRESH[q.freshness] || FRESH.unavailable;
    return h('span', {
      class: ['stale', 'unavailable'].includes(q.freshness) ? 'dn' : 'dim',
      title: q.error || provenanceShort(q),
      text: `${g} ${label}`,
    });
  };
  // Where the price sits between the day's low and high. Drawn only when the provider sent a usable range.
  function dayRange(q) {
    if (!(q.high > q.low) || !(q.price >= q.low && q.price <= q.high)) return h('span', { class: 'dim', text: 'No day range' });
    const label = `Day range ${nf(q.low)} to ${nf(q.high)}`;
    return h(
      'span',
      { class: 'ov-range', role: 'img', 'aria-label': label, title: label },
      h('i', { style: `left:${(((q.price - q.low) / (q.high - q.low)) * 100).toFixed(1)}%` })
    );
  }
  async function loadIndices(box) {
    try {
      const { quotes } = await api('/quotes?symbols=' + encodeURIComponent(INDICES.map(x => x[0]).join(',')));
      if (!box.isConnected) return;
      box.replaceChildren(
        ...quotes.map((q, i) =>
          h(
            'div',
            { class: 'ov-index' },
            h('b', { text: INDICES[i][1] }),
            h('span', { class: 'ov-level', text: nf(q.price) }),
            chgEl(chgPct(q)),
            dayRange(q),
            freshEl(q)
          )
        )
      );
    } catch (e) {
      if (box.isConnected) box.replaceChildren(errBox(e, () => loadIndices(box)));
    }
  }
  const SEEN_QUOTES = { tape: [], watchlist: [] }; // latest answers, so the movers panel needs no request of its own
  function rememberQuotes(from, quotes) {
    SEEN_QUOTES[from] = quotes;
    drawMovers();
  }
  function drawMovers() {
    const box = document.getElementById('ov-movers');
    if (!box) return;
    const seen = new Map([...SEEN_QUOTES.tape, ...SEEN_QUOTES.watchlist].map(q => [symLabel(q), q]));
    const usable = [...seen]
      .filter(([, q]) => chgPct(q) != null && !q.is_stale && !['stale', 'unavailable'].includes(q.freshness))
      .map(([sym, q]) => ({ sym, q, c: chgPct(q) }));
    if (!usable.length) {
      box.replaceChildren(h('p', { class: 'dim', text: seen.size ? 'No current quotes to rank.' : 'Loading quotes…' }));
      return;
    }
    const list = (title, rows, none) => [
      h('h3', { text: title }),
      rows.length
        ? h(
            'ul',
            { class: 'ov-list' },
            rows.slice(0, 3).map(r =>
              h(
                'li',
                {},
                h('a', {
                  href: '#/research',
                  text: r.sym,
                  onclick: e => {
                    e.preventDefault();
                    openResearch(r.sym);
                  },
                }),
                h('span', { class: 'num', text: money(r.q.price, r.q.currency) }),
                freshEl(r.q),
                chgEl(r.c)
              )
            )
          )
        : h('p', { class: 'dim', text: none }),
    ];
    box.replaceChildren(
      list(
        'Up',
        usable.filter(r => r.c > 0).sort((a, b) => b.c - a.c),
        'None are up.'
      ),
      list(
        'Down',
        usable.filter(r => r.c < 0).sort((a, b) => a.c - b.c),
        'None are down.'
      ),
      h('p', { class: 'dim', text: `${usable.length} symbols ranked.` })
    );
  }
  const signedMoney = (v, cur) => {
    const r = Math.round(v * 100) / 100 || 0;
    return `${dir(r)[1]} ${cur ? cur + ' ' : ''}${nf(r)}`;
  };
  async function loadPaperSummary(box) {
    try {
      const p = await api('/portfolio');
      if (!box.isConnected) return;
      const pos = p.positions,
        known = pos.length && !p.incomplete && pos.every(x => x.unrealized_pnl != null) && new Set(pos.map(x => x.currency)).size === 1;
      const pnl = known ? pos.reduce((a, x) => a + x.unrealized_pnl, 0) : null;
      box.replaceChildren(
        h(
          'p',
          { class: 'ov-equity' },
          h('span', { text: 'Estimated value ' }),
          h('b', { text: p.equity_available ? money(p.equity_estimate, p.currency) : 'Not available' })
        ),
        p.equity_available
          ? p.currency
            ? ''
            : h('p', { class: 'dim', text: 'Paper cash takes its currency from the first position you open.' })
          : h('p', { class: 'dim', text: p.equity_reason }),
        h(
          'dl',
          { class: 'kv' },
          h('dt', { text: 'Cash' }),
          h('dd', { text: p.currency ? money(p.cash, p.currency) : nf(p.cash) }),
          h('dt', { text: 'Open positions' }),
          h('dd', { text: pos.length }),
          h('dt', { text: 'Unrealized gain or loss' }),
          h('dd', {
            class: pnl == null ? '' : dir(Math.round(pnl * 100))[0],
            text: pnl == null ? (pos.length ? 'Not available' : '—') : signedMoney(pnl, pos[0].currency),
          }),
          pos.length
            ? [
                h('dt', { text: 'Prices used' }),
                h('dd', { text: [...new Set(pos.map(x => (FRESH[x.quote_freshness] || FRESH.unavailable)[1]))].join(', ') }),
              ]
            : '',
          h('dt', { text: 'Trades today' }),
          h('dd', { text: p.trades_today })
        )
      );
    } catch (e) {
      if (box.isConnected) box.replaceChildren(errBox(e, () => loadPaperSummary(box)));
    }
  }
  async function loadAlertSummary(box) {
    try {
      const d = await api('/alerts?history=3');
      if (!box.isConnected) return;
      if (!d.alerts.length && !d.history.length) {
        box.replaceChildren(
          empty(
            'No alerts yet',
            'Set one on a price, moving average, RSI or volume.',
            h('a', { class: 'btn sm', href: '#/alerts', text: 'Create an alert' })
          )
        );
        return;
      }
      box.replaceChildren(
        h('p', {
          text: `${d.alerts.filter(a => a.enabled).length} of ${d.alerts.length} alerts are on. ${
            d.last_run ? `Last checked ${tsLocal(d.last_run.at)}.` : 'They have not been checked yet.'
          }`,
        }),
        h('h3', { text: 'Latest triggers' }),
        d.history.length
          ? h(
              'ul',
              { class: 'ov-list ov-alerts' },
              d.history.map(t =>
                h(
                  'li',
                  {},
                  h('b', { text: t.symbol }),
                  h('span', { text: t.description }),
                  h('span', { class: 'dim', text: `Bar of ${t.bar}` })
                )
              )
            )
          : h('p', { class: 'dim', text: 'None so far.' })
      );
    } catch (e) {
      if (box.isConnected) box.replaceChildren(errBox(e, () => loadAlertSummary(box)));
    }
  }
  // Trading rows come from /api/v2/meta and the API row from measured responses; nothing here is a fixed claim.
  // renderSysStrip() replaces it in place whenever either changes.
  function workstationHealthKv() {
    const ts = tradingStatus(),
      apiLabel = (document.getElementById('api-state') || {}).textContent || 'Checking API…';
    return h(
      'dl',
      { class: 'kv', id: 'ov-health-kv' },
      h('dt', { text: 'Order routing' }),
      h('dd', { text: ts.orders }),
      h('dt', { text: 'Live trading (server)' }),
      h('dd', { text: ts.live, title: ts.liveTitle }),
      h('dt', { text: 'API connection' }),
      h('dd', { text: apiLabel + (API_STATE.at ? ` · last response ${API_STATE.at.toLocaleTimeString()}` : '') }),
      h('dt', { text: 'Forecast models' }),
      h('dd', {
        text:
          forecastFeatureState() === 'disabled'
            ? 'Disabled on cloud host (local Model Lab only)'
            : forecastFeatureState() === 'unknown'
            ? 'Unknown (capabilities unavailable)'
            : 'Experimental LSTM + LR (Model Lab)',
      }),
      h('dt', { text: 'Baselines' }),
      h('dd', { text: 'Naive (last close) and historical drift' })
    );
  }
  // Overview hero: the selected instrument's quote. It is replaced in place when the quote arrives
  // (refreshOverviewHero), because setSymbol() renders before loadQuote() resolves. Previously the overview kept
  // showing a "no instrument" hero with Load buttons next to the loaded instrument's chart. With no instrument
  // selected there is no hero: the single instrument picker is the launcher panel (plus the command bar).
  function overviewHero() {
    const q = S.quote;
    if (S.symbol && q) {
      const chg = q.price != null && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null,
        [cls, g] = dir(chg || 0);
      return h(
        'div',
        { class: 'hero-card c12', id: 'ov-hero' },
        h(
          'div',
          { class: 'hero-main' },
          h(
            'div',
            { class: 'row', style: 'align-items:center;gap:8px' },
            h('span', { class: 'hero-sym', text: symLabel(q) || S.symbol }),
            badge(q),
            q.session ? h('span', { class: 'tag', text: q.session }) : '',
            q.is_stale
              ? h('span', { class: 'badge b-stale', title: 'Data feed timestamp is older than session threshold' }, '! Stale feed')
              : ''
          ),
          h(
            'div',
            { class: 'hero-price-row' },
            h('span', { class: 'hero-px', text: q.price != null ? money(q.price, q.currency) : '—' }),
            chg != null ? h('span', { class: 'hero-chg ' + cls }, g, ' ', pct(chg)) : ''
          ),
          h('div', { class: 'dim dim-xs', text: provenanceShort(q) })
        ),
        h(
          'div',
          { class: 'hero-stats' },
          [
            ['Previous close', nf(q.prev_close)],
            ['Open', nf(q.open)],
            ['Day low', nf(q.low)],
            ['Day high', nf(q.high)],
            ['Volume', big(q.volume)],
          ].map(([l, v]) => h('div', { class: 'hero-stat' }, h('div', { class: 'l', text: l }), h('div', { class: 'v', text: v })))
        ),
        h(
          'div',
          { class: 'row', style: 'gap:8px' },
          h('a', { class: 'btn pri sm', href: '#/forecast', text: 'Forecast Lab' }),
          h('a', { class: 'btn sm', href: '#/evaluation', text: 'Model Evaluation' }),
          h('a', { class: 'btn sm', href: '#/research', text: 'Full chart' }),
          h('a', { class: 'btn sm', href: '#/portfolio', text: 'Paper order' })
        )
      );
    }
    if (S.symbol)
      return h(
        'div',
        { class: 'hero-card c12', id: 'ov-hero', 'aria-busy': 'true' },
        h(
          'div',
          { class: 'hero-main' },
          h('span', { class: 'hero-sym', text: S.symbol }),
          h('div', { class: 'dim', text: 'Loading quote…' })
        )
      );
    return h('div', { id: 'ov-hero', class: 'c12', hidden: true });
  }
  // Opens by itself when the quote is stale, missing or flagged. Redrawn with the hero when a quote arrives.
  function quoteDetails(wasOpen = false) {
    const q = S.quote;
    const needsLook =
      q && (q.price == null || q.is_stale || ['stale', 'unavailable'].includes(q.freshness) || (q.quality_flags || []).length > 0);
    return h(
      'details',
      { class: 'ov-quote', id: 'ov-quote', hidden: !q, open: !!needsLook || wasOpen },
      h('summary', { text: `Quote details for ${q ? symLabel(q) || S.symbol : ''}` }),
      q &&
        h(
          'dl',
          { class: 'kv' },
          h('dt', { text: 'Exchange and session' }),
          h('dd', { text: `${exchLabel(q.exchange)}, ${q.session || 'unknown'}` }),
          h('dt', { text: 'Provider and feed' }),
          h('dd', { text: `${q.provider || '—'} (${q.data_type || 'unknown'})` }),
          h('dt', { text: 'Observed' }),
          h('dd', { text: tsLocal(q.exchange_ts || q.provider_ts || q.source_ts) }),
          h('dt', { text: 'Retrieved' }),
          h('dd', { text: tsLocal(q.retrieved_ts) + (q.from_cache ? `, cached ${age(q.cache_age_seconds)} ago` : '') }),
          h('dt', { text: 'Quality flags' }),
          h('dd', {
            text:
              q.quality_flags && q.quality_flags.length
                ? q.quality_flags.map(k => k.replace(/_/g, ' ')).join(', ')
                : q.freshness === 'unavailable' || q.price == null
                ? 'unavailable (no usable quote)'
                : q.freshness === 'stale' || q.is_stale
                ? 'stale (fallback/expired quote)'
                : 'none reported',
          })
        )
    );
  }
  function refreshOverviewHero() {
    const old = document.getElementById('ov-hero');
    if (old && old.isConnected && cur() === 'overview') old.replaceWith(overviewHero());
    const qd = document.getElementById('ov-quote');
    if (qd) qd.replaceWith(quoteDetails(qd.open));
  }

  // The server-side DEFAULT watchlist (first 12 symbols; #/watchlists shows every list). Quote refreshes (header button,
  // auto-refresh) pass reloadList=false: the list already loaded is reused and only its quotes are fetched again.
  async function loadWatchQuotes(reloadList) {
    const box = $('#wl');
    if (!box) return;
    let w;
    try {
      if (reloadList !== false || !WL.data) await wlLoad();
      w = wlDefault();
    } catch (e) {
      if ($('#wl')) box.replaceChildren(wlErr(e, loadWatchQuotes));
      return;
    }
    if (!$('#wl')) return;
    if (!w.symbols.length) {
      rememberQuotes('watchlist', []);
      const quicks = ['AAPL', 'MSFT', 'NVDA', 'NSE:TCS'];
      const pillRow = h(
        'div',
        { class: 'row', style: 'margin-top:10px;justify-content:center;gap:6px' },
        quicks.map(sym =>
          h('button', {
            class: 'pill',
            type: 'button',
            text: '+ ' + sym,
            onclick: async () => {
              try {
                await wlAdd(w.id, sym);
              } catch {
                /* already listed: just redraw */
              }
              loadWatchQuotes();
            },
          })
        )
      );
      box.replaceChildren(
        empty('Your watchlist is empty', 'Add a symbol above or pick one of these popular instruments:', pillRow),
        legacyNote(w.id, loadWatchQuotes)
      );
      return;
    }
    const shown = w.symbols.slice(0, 12);
    try {
      const { quotes } = await api('/quotes?symbols=' + encodeURIComponent(shown.join(',')));
      if (!$('#wl')) return;
      rememberQuotes('watchlist', quotes);
      const rows = quotes.map((q, i) => Object.assign({}, q, { _sym: shown[i] }));
      box.replaceChildren(
        table(
          [
            {
              h: 'Symbol',
              f: q => [
                h('a', {
                  href: '#/research',
                  onclick: e => {
                    e.preventDefault();
                    openResearch(q._sym);
                  },
                  text: q._sym,
                }),
                h('span', { class: 'ov-fresh' }, freshEl(q)),
              ],
            },
            { h: 'Last', num: 1, f: q => nf(q.price, 2) },
            { h: 'Change', num: 1, f: q => chgEl(chgPct(q)) },
            {
              h: 'Remove',
              num: 1,
              f: q =>
                h('button', {
                  class: 'btn sm',
                  'aria-label': 'Remove ' + q._sym,
                  title: 'Remove',
                  text: '✕',
                  onclick: async e => {
                    e.target.disabled = true;
                    try {
                      await wlRemove(w.id, q._sym);
                    } catch {
                      /* redraw shows the real state */
                    }
                    loadWatchQuotes();
                  },
                }),
            },
          ],
          rows,
          { label: `Default watchlist (${w.name})` }
        ),
        w.symbols.length > shown.length
          ? h(
              'p',
              { class: 'dim', style: 'margin-top:6px' },
              `Showing the first ${shown.length} of ${w.symbols.length} symbols. `,
              h('a', { href: '#/watchlists', text: 'Open Watchlists' }),
              ' for all of them.'
            )
          : '',
        legacyNote(w.id, loadWatchQuotes)
      );
    } catch (e) {
      box.replaceChildren(errBox(e, () => loadWatchQuotes(false)));
    }
  }

  // Chart configuration is validated against /api/v2/chart/capabilities every time it is loaded, so a stale or hand-edited
  // localStorage entry can never produce an invalid request or a duplicate indicator.
  const CHART_TYPES = [
    ['candles', 'Candles'],
    ['ohlc', 'OHLC bars'],
    ['line', 'Line (close)'],
  ];
  const IND_TYPES = [
    ['sma', 'SMA'],
    ['ema', 'EMA'],
    ['bb', 'Bollinger Bands'],
    ['rsi', 'RSI'],
    ['vma', 'Volume MA'],
  ];
  const SINGLE_IND = new Set(['bb', 'rsi', 'vma']);
  const chartDefaults = () => ({
    tf: '1d',
    ranges: {},
    type: 'candles',
    volume: true,
    benchmark: '',
    ind: [
      { type: 'sma', period: 20, visible: true },
      { type: 'sma', period: 50, visible: true },
    ],
  });
  const fmtK = k => (Number.isInteger(+k) ? (+k).toFixed(1) : String(+k));
  const cfgIndId = x => (x.type === 'bb' ? `bb:${x.period},${fmtK(x.k)}` : `${x.type}:${x.period}`);
  function indError(caps, list, x, skip) {
    // returns a message, or '' when x may be added/kept
    const L = caps.indicators[x.type];
    if (!L) return 'Unknown indicator.';
    const name = (IND_TYPES.find(t => t[0] === x.type) || [0, x.type])[1];
    const lo = x.type === 'bb' ? L.period_min : L.min,
      hi = x.type === 'bb' ? L.period_max : L.max;
    if (!Number.isInteger(x.period) || x.period < lo || x.period > hi) return `${name} period must be a whole number from ${lo} to ${hi}.`;
    if (x.type === 'bb' && !(x.k >= L.k_min && x.k <= L.k_max)) return `Bollinger multiplier must be from ${L.k_min} to ${L.k_max}.`;
    const others = list.filter(y => y !== skip);
    if (SINGLE_IND.has(x.type) && others.some(y => y.type === x.type)) return `Only one ${name} can be shown; edit the existing one.`;
    if (others.some(y => cfgIndId(y) === cfgIndId(x))) return `${name} ${x.period} is already on the chart.`;
    if (L.max_count && others.filter(y => y.type === x.type).length >= L.max_count) return `At most ${L.max_count} ${name} lines.`;
    return '';
  }
  function loadChartCfg(caps) {
    let raw = store.get('ws.chart2', null);
    if (!raw) {
      const old = store.get('ws.chart', null);
      raw = chartDefaults(); // one-time carry-over of the previous chart toggles
      if (old)
        raw.ind = [
          old.sma20 !== false && { type: 'sma', period: 20 },
          old.sma50 !== false && { type: 'sma', period: 50 },
          old.bb && { type: 'bb', period: 20, k: 2 },
          old.rsi && { type: 'rsi', period: 14 },
        ]
          .filter(Boolean)
          .map(x => ({ ...x, visible: true }));
    }
    const cfg = chartDefaults(),
      tfs = Object.fromEntries(caps.timeframes.map(t => [t.id, t]));
    if (tfs[raw.tf]) cfg.tf = raw.tf;
    for (const [k, v] of Object.entries(raw.ranges || {})) if (tfs[k] && tfs[k].ranges.includes(v)) cfg.ranges[k] = v;
    if (!cfg.ranges['1d'] && tfs['1d'] && tfs['1d'].ranges.includes(prefs.period)) cfg.ranges['1d'] = prefs.period; // Settings > default chart range
    if (CHART_TYPES.some(t => t[0] === raw.type)) cfg.type = raw.type;
    cfg.volume = raw.volume !== false;
    if (!raw.benchmark || caps.benchmarks.some(b => b.symbol === raw.benchmark)) cfg.benchmark = raw.benchmark || '';
    if (Array.isArray(raw.ind)) {
      cfg.ind = [];
      for (const r of raw.ind) {
        const x = { type: r && r.type, period: r && +r.period, visible: !(r && r.visible === false) };
        if (x.type === 'bb') x.k = +r.k || 2;
        if (!indError(caps, cfg.ind, x)) cfg.ind.push(x);
      }
    }
    return cfg;
  }

  VIEWS.research = async root => {
    root.append(
      h('h1', { text: 'Instrument Research' }),
      h('p', {
        class: 'sub',
        text: `Interactive price chart with selectable timeframes, technical indicators, benchmark comparison, price and volume statistics, data quality and news for ${
          S.symbol || 'the selected instrument'
        }.`,
      })
    );
    if (!S.symbol) {
      root.append(needSymbol());
      return;
    }
    const sym = S.symbol,
      chartBox = h('div', {}),
      foot = h('div', { class: 'dim pc-foot' }),
      stats = h('div', {}),
      info = h('div', {}),
      news = h('div', {});
    const benchBody = h('div', {}),
      benchPanel = panel(
        'Benchmark comparison',
        benchBody,
        'Percentage change from the first bar both series share. Bars present in only one series are left out, never filled in.',
        null,
        'c12'
      );
    root.append(h('div', { class: 'bento' }, h('div', { class: 'c12' }, loading('Loading chart settings…'))));
    let caps;
    try {
      caps = S.chartCaps = S.chartCaps || (await api('/chart/capabilities'));
    } catch (e) {
      root.lastChild.replaceWith(errBox(e, () => render()));
      return;
    }
    if (cur() !== 'research' || S.symbol !== sym) return;
    const cfg = loadChartCfg(caps),
      save = () => store.set('ws.chart2', cfg);
    S.tfNoData = S.tfNoData && S.tfNoData.sym === sym ? S.tfNoData : { sym, set: new Set() };
    const tfOf = id => caps.timeframes.find(t => t.id === id),
      rangeOf = () => cfg.ranges[cfg.tf] || tfOf(cfg.tf).default_range;

    // ---- toolbar
    const tfBtns = caps.timeframes.map(t =>
      h('button', {
        type: 'button',
        class: 'btn sm',
        'data-tf': t.id,
        text: t.id === '1d' ? '1D' : t.id === '1w' ? '1W' : t.id,
        title: t.label,
        onclick: () => {
          if (cfg.tf !== t.id) {
            cfg.tf = t.id;
            save();
            syncToolbar();
            load(false);
          }
        },
      })
    );
    const rangeSel = h('select', {
      class: 'sel sm',
      id: 'pc-range',
      onchange: e => {
        cfg.ranges[cfg.tf] = e.target.value;
        save();
        load(false);
      },
    });
    const typeSel = h(
      'select',
      {
        class: 'sel sm',
        id: 'pc-type',
        onchange: e => {
          cfg.type = e.target.value;
          save();
          redraw(true);
        },
      },
      CHART_TYPES.map(([v, l]) => h('option', { value: v, text: l }))
    );
    const volChk = h('input', {
      type: 'checkbox',
      id: 'pc-vol',
      onchange: e => {
        cfg.volume = e.target.checked;
        save();
        redraw(true);
      },
    });
    const benchSel = h(
      'select',
      {
        class: 'sel sm',
        id: 'pc-bench',
        onchange: e => {
          cfg.benchmark = e.target.value;
          save();
          loadBench();
        },
      },
      h('option', { value: '', text: 'None' }),
      caps.benchmarks.map(b => h('option', { value: b.symbol, text: b.label }))
    );
    const indBtn = h('button', {
      type: 'button',
      class: 'btn sm',
      'aria-expanded': 'false',
      'aria-controls': 'pc-ind',
      text: 'Indicators',
      onclick: () => {
        const open = indPanel.hidden;
        indPanel.hidden = !open;
        indBtn.setAttribute('aria-expanded', String(open));
        indBtn.classList.toggle('act', open);
        if (open) renderIndPanel();
      },
    });
    const fld = (id, label, el) => h('div', { class: 'fld' }, h('label', { for: id, text: label }), el);
    const toolbar = h(
      'div',
      { class: 'pc-toolbar', role: 'toolbar', 'aria-label': 'Chart controls' },
      h(
        'div',
        { class: 'fld' },
        h('span', { class: 'lbl', id: 'pc-tf-l', text: 'Timeframe' }),
        h('div', { class: 'btn-group pc-tf', role: 'group', 'aria-labelledby': 'pc-tf-l' }, tfBtns)
      ),
      fld('pc-range', 'Range', rangeSel),
      fld('pc-type', 'Chart type', typeSel),
      h('div', { class: 'fld' }, h('span', { class: 'lbl', text: 'Panes' }), h('label', { class: 'pc-chk' }, volChk, 'Volume')),
      h('div', { class: 'fld' }, h('span', { class: 'lbl', text: 'Studies' }), indBtn),
      fld('pc-bench', 'Benchmark', benchSel),
      h(
        'div',
        { class: 'fld pc-actions' },
        h('span', { class: 'lbl', text: 'View' }),
        h(
          'div',
          { class: 'btn-group' },
          h('button', {
            type: 'button',
            class: 'btn sm',
            'aria-label': 'Zoom out',
            title: 'Zoom out (−)',
            text: '−',
            onclick: () => pc.zoomOut(),
          }),
          h('button', {
            type: 'button',
            class: 'btn sm',
            'aria-label': 'Zoom in',
            title: 'Zoom in (+)',
            text: '+',
            onclick: () => pc.zoomIn(),
          }),
          h('button', {
            type: 'button',
            class: 'btn sm',
            title: 'Show the whole range (0 or double-click)',
            text: 'Fit',
            onclick: () => pc.fit(),
          }),
          h('button', {
            type: 'button',
            class: 'btn sm',
            title: 'Restore the default timeframe, chart type, indicators and zoom',
            text: 'Reset chart',
            onclick: () => {
              Object.assign(cfg, chartDefaults());
              save();
              syncToolbar();
              renderIndPanel();
              load(false);
              loadBench();
            },
          }),
          h('button', {
            type: 'button',
            class: 'btn sm',
            title: 'Fetch again (the server may answer from its short-lived cache; the cache age is shown)',
            text: 'Refresh',
            onclick: () => {
              S.tfNoData.set.clear();
              syncToolbar();
              load(true);
              loadBench();
              loadQuote(true);
            },
          })
        )
      )
    );
    function syncToolbar() {
      tfBtns.forEach(b => {
        const on = b.dataset.tf === cfg.tf,
          nd = S.tfNoData.set.has(b.dataset.tf);
        b.classList.toggle('act', on);
        b.setAttribute('aria-pressed', String(on));
        b.disabled = nd && !on;
        b.title = tfOf(b.dataset.tf).label + (nd ? ' — the provider returned no bars for this instrument (Refresh to retry)' : '');
      });
      rangeSel.replaceChildren(...tfOf(cfg.tf).ranges.map(r => h('option', { value: r, text: r, selected: r === rangeOf() })));
      typeSel.value = cfg.type;
      volChk.checked = cfg.volume;
      benchSel.value = cfg.benchmark;
    }

    // ---- indicator settings
    const indPanel = h('div', { class: 'pc-ind', id: 'pc-ind', hidden: true, role: 'region', 'aria-label': 'Indicator settings' }),
      indErr = h('div', { class: 'pc-err', role: 'alert' });
    const num = (val, attrs) => h('input', Object.assign({ class: 'inp sm', type: 'number', value: val, style: 'width:72px' }, attrs));
    function renderIndPanel() {
      const L = caps.indicators,
        rows = cfg.ind.map((x, i) => {
          const name = IND_TYPES.find(t => t[0] === x.type)[1],
            pid = `pc-ip-${i}`;
          const per = num(x.period, {
            id: pid,
            min: x.type === 'bb' ? L.bb.period_min : L[x.type].min,
            max: x.type === 'bb' ? L.bb.period_max : L[x.type].max,
            step: 1,
          });
          const kk =
            x.type === 'bb' ? num(x.k, { min: L.bb.k_min, max: L.bb.k_max, step: 0.5, 'aria-label': 'Bollinger multiplier' }) : null;
          const apply = () => {
            const y = { ...x, period: +per.value, k: kk ? +kk.value : undefined };
            if (!kk) delete y.k;
            const m = indError(caps, cfg.ind, y, x);
            if (m) {
              indErr.textContent = m;
              per.value = x.period;
              if (kk) kk.value = x.k;
              return;
            }
            indErr.textContent = '';
            cfg.ind[i] = y;
            save();
            load(true);
          };
          per.addEventListener('change', apply);
          if (kk) kk.addEventListener('change', apply);
          return h(
            'div',
            { class: 'pc-irow' },
            h('label', { for: pid, class: 'pc-iname', text: name }),
            per,
            kk ? ['×σ', kk] : '',
            h(
              'label',
              { class: 'pc-chk' },
              h('input', {
                type: 'checkbox',
                checked: x.visible,
                onchange: e => {
                  x.visible = e.target.checked;
                  save();
                  redraw(true);
                },
              }),
              'Show'
            ),
            h('button', {
              type: 'button',
              class: 'btn sm',
              'aria-label': `Remove ${name} ${x.period}`,
              text: 'Remove',
              onclick: () => {
                cfg.ind.splice(i, 1);
                save();
                renderIndPanel();
                load(true);
              },
            })
          );
        });
      const tsel = h(
        'select',
        {
          class: 'sel sm',
          id: 'pc-add-type',
          onchange: () => {
            const t = tsel.value;
            aper.value = t === 'bb' ? L.bb.suggested[0] : t === 'rsi' ? L.rsi.suggested : t === 'vma' ? L.vma.suggested : 20;
          },
        },
        IND_TYPES.map(([v, l]) => h('option', { value: v, text: l, disabled: SINGLE_IND.has(v) && cfg.ind.some(y => y.type === v) }))
      );
      const aper = num(20, { id: 'pc-add-period', min: 2, max: 400, step: 1 });
      const add = () => {
        const t = tsel.value,
          x = { type: t, period: +aper.value, visible: true };
        if (t === 'bb') x.k = L.bb.suggested[1];
        const m = indError(caps, cfg.ind, x);
        if (m) {
          indErr.textContent = m;
          return;
        }
        indErr.textContent = '';
        cfg.ind.push(x);
        save();
        renderIndPanel();
        load(true);
      };
      indPanel.replaceChildren(
        rows.length ? rows : h('div', { class: 'dim', text: 'No indicators. Add one below.' }),
        h(
          'div',
          { class: 'pc-irow pc-add' },
          h('label', { for: 'pc-add-type', class: 'pc-iname', text: 'Add' }),
          tsel,
          h('label', { for: 'pc-add-period', class: 'sr', text: 'Period' }),
          aper,
          h('button', { type: 'button', class: 'btn sm pri', text: 'Add', onclick: add })
        ),
        indErr,
        h('div', {
          class: 'dim',
          text: 'SMA/EMA overlay the price; Bollinger Bands use the population standard deviation; RSI uses Wilder smoothing in its own pane; Volume MA is drawn in the volume pane. Values appear only once a full window of bars exists.',
        })
      );
    }

    // ---- chart + data
    const pc = proChart(chartBox, {
      onToggle: id => {
        const x = cfg.ind.find(y => cfgIndId(y) === id);
        if (x) {
          x.visible = !x.visible;
          save();
          redraw(true);
          if (!indPanel.hidden) renderIndPanel();
        }
      },
      onRemove: id => {
        const i = cfg.ind.findIndex(y => cfgIndId(y) === id);
        if (i >= 0) {
          cfg.ind.splice(i, 1);
          save();
          if (!indPanel.hidden) renderIndPanel();
          load(true);
        }
      },
    });
    let hs = null,
      seq = 0;
    const fcFor = d => {
      const f = S.forecast;
      if (!f || !f.instrument || d.timeframe !== '1d' || f.instrument.yahoo_symbol !== d.instrument.yahoo_symbol) return null;
      const ok = f.interval && f.interval.status === 'ok';
      return { price: f.final_price, asOf: f.as_of_bar, low: ok ? f.interval.low : null, high: ok ? f.interval.high : null };
    };
    function redraw(keep) {
      if (!hs || hs.status !== 'ok') return;
      const colors = {};
      let k = 0;
      hs.indicators.forEach(e => {
        if (e.pane === 'price' && e.type !== 'bb') colors[e.id] = k++;
      });
      pc.setData(
        hs,
        { type: cfg.type, volume: cfg.volume, hidden: new Set(cfg.ind.filter(x => !x.visible).map(cfgIndId)), colors, fc: fcFor(hs) },
        keep
      );
    }
    function query() {
      const by = t => cfg.ind.filter(x => x.type === t),
        one = t => by(t)[0],
        q = [`symbol=${encodeURIComponent(sym)}`, `timeframe=${cfg.tf}`, `range=${rangeOf()}`];
      if (by('sma').length)
        q.push(
          'sma=' +
            by('sma')
              .map(x => x.period)
              .join(',')
        );
      if (by('ema').length)
        q.push(
          'ema=' +
            by('ema')
              .map(x => x.period)
              .join(',')
        );
      if (one('bb')) q.push(`bb=${one('bb').period},${one('bb').k}`);
      if (one('rsi')) q.push('rsi=' + one('rsi').period);
      if (one('vma')) q.push('vma=' + one('vma').period);
      return q.join('&');
    }
    async function load(keep) {
      const my = ++seq,
        tf = tfOf(cfg.tf);
      pc.setBusy(true, `Loading ${tf.label.toLowerCase()} bars…`);
      try {
        const d = await api('/chart?' + query());
        if (my !== seq || !chartBox.isConnected) return;
        const sameShape = keep && hs && hs.status === 'ok' && hs.timeframe === d.timeframe && hs.range === d.range;
        hs = d;
        if (d.status !== 'ok') {
          S.tfNoData.set.add(d.timeframe);
          syncToolbar();
          pc.setState(
            empty(
              `No ${tf.label.toLowerCase()} bars`,
              `${d.message} This timeframe may not be offered for this instrument; nothing is substituted.`
            )
          );
        } else redraw(sameShape);
        renderFoot();
        renderStats();
        renderInfo();
      } catch (e) {
        if (my !== seq || !chartBox.isConnected) return;
        hs = null;
        pc.setState(
          h(
            'div',
            {},
            errBox(e, () => load(false)),
            note('', 'If this is a rate limit or outage, wait and press Refresh. The app never substitutes sample data.')
          )
        );
        renderFoot();
        renderStats();
        renderInfo();
      } finally {
        if (my === seq) pc.setBusy(false);
      }
    }
    function renderFoot() {
      if (!hs || hs.status !== 'ok') {
        foot.replaceChildren();
        return;
      }
      const when = hs.intraday
        ? `times are exchange-local (${hs.instrument.timezone})`
        : `dates are exchange-local trading days (${hs.instrument.timezone})`;
      foot.replaceChildren(
        h(
          'div',
          {},
          `${hs.timeframe_label} bars · ${when} · adjusted prices · source ${hs.provider}, retrieved ${tsLocal(hs.retrieved_ts)}`,
          hs.from_cache ? ` (served from cache, ${age(hs.cache_age_seconds)} old)` : '',
          '. ',
          hs.freshness_note
        ),
        hs.truncated
          ? h('div', {}, `Showing the newest ${hs.max_bars} bars of a longer series (indicators were computed on the full series).`)
          : '',
        fcFor(hs)
          ? (fc =>
              h(
                'div',
                {},
                '◇ The dashed whisker/diamond after the last bar is a model estimate for the next trading day after ',
                S.forecast.as_of_bar,
                ' (',
                nf(fc.price),
                fc.low != null ? `, interval ${nf(fc.low)} – ${nf(fc.high)}` : ', interval unavailable: insufficient evaluation data',
                '), generated ',
                tsLocal(S.forecast.generated_ts),
                '. It is not an observation.'
              ))(fcFor(hs))
          : ''
      );
    }
    function renderStats() {
      const q = S.quote && S.quote.symbol ? S.quote : null,
        dl = h('dl', { class: 'kv' }),
        row = (t, v, cls) => dl.append(h('dt', { text: t }), h('dd', { class: cls || '' }, v));
      row(
        'Quote',
        q && q.price != null
          ? [nf(q.price, 2), ' ', badge(q)]
          : h('span', { class: 'dim', text: q && q.error ? 'unavailable' : 'not loaded' })
      );
      const s = hs && hs.status === 'ok' ? hs.summary : null;
      if (!s) {
        stats.replaceChildren(dl, note('', 'Chart statistics appear once bars load.'));
        return;
      }
      const [cls, g] = dir(s.change || 0);
      row(`Last bar close (${FRESH[hs.freshness][1].toLowerCase()})`, [
        nf(s.last_close),
        s.last_bar_partial ? h('span', { class: 'tag no', text: 'forming' }) : '',
      ]);
      row('Last bar', tFull(s.last_bar_time));
      row(s.prev_close_label, nf(s.prev_close));
      row('Change', s.change == null ? '—' : h('span', { class: cls }, g, ' ', nf(s.change), ' (', pct(s.change_pct), ')'));
      row(`${s.session_label} open / high / low`, `${nf(s.session_open)} / ${nf(s.session_high)} / ${nf(s.session_low)}`);
      row(`${s.session_label} volume`, s.session_volume == null ? 'not reported' : big(s.session_volume));
      row('Range high', `${nf(s.range_high)} · ${tFull(s.range_high_time)}`);
      row('Range low', `${nf(s.range_low)} · ${tFull(s.range_low_time)}`);
      row(`Change over range (${hs.range})`, pct(s.range_return_pct));
      row('Avg volume / bar (last 20)', s.avg_volume_20 == null ? 'n/a' : big(s.avg_volume_20));
      stats.replaceChildren(
        dl,
        h(
          'div',
          { class: 'dim', style: 'margin-top:8px' },
          'Quote = the quote service (freshness badge shows live / delayed / cached). Every other row is computed from the chart bars, which are ',
          hs.intraday ? 'intraday bars with an unverified provider delay.' : 'historical bars.'
        ),
        s.volume_reported
          ? ''
          : note(
              'warn',
              'The provider reports no volume for this instrument (common for indices), so volume statistics and the volume pane are not shown.'
            )
      );
    }
    function renderInfo() {
      if (!hs || !hs.quality) {
        info.replaceChildren(hs && hs.status === 'no_data' ? note('warn', hs.message) : note('', 'No bars loaded.'));
        return;
      }
      const qd = hs.quality,
        dr = qd.dropped,
        removed = Object.entries(dr).filter(([, v]) => v > 0),
        gp = qd.gaps || {};
      const names = {
        missing_columns: 'missing OHLC columns',
        non_finite: 'NaN / infinite price',
        non_positive: 'zero or negative price',
        ohlc_inconsistent: 'impossible OHLC (high/low)',
        duplicate_timestamp: 'duplicate timestamp (kept the last)',
        invalid_time: 'unparseable or non-existent local time',
      };
      info.replaceChildren(
        h(
          'dl',
          { class: 'kv' },
          h('dt', { text: 'Bars from provider' }),
          h('dd', { text: String(qd.input_rows) }),
          h('dt', { text: 'Bars shown' }),
          h('dd', { text: String(hs.bars.length) }),
          h('dt', { text: 'Period' }),
          h('dd', { text: hs.bars.length ? `${tFull(hs.bars[0].t)} → ${tFull(hs.bars[hs.bars.length - 1].t)}` : '—' }),
          h('dt', { text: 'Freshness' }),
          h('dd', {}, badge(hs)),
          h('dt', { text: 'Gaps' }),
          h('dd', {
            text: gp.count ? `${gp.count}${gp.missing_intraday_slots ? ` (${gp.missing_intraday_slots} missing slots)` : ''}` : 'none',
          })
        ),
        removed.length
          ? note('warn', 'Removed (never repaired): ' + removed.map(([k, v]) => `${v} × ${names[k] || k}`).join('; ') + '.')
          : note('ok', 'No bars were removed by the data-quality checks.'),
        qd.volume_missing ? note('', `${qd.volume_missing} bar(s) have no usable volume; they are kept with volume shown as n/a.`) : '',
        gp.count ? note('', gp.detail + ' ' + gp.note) : '',
        hs.last_bar_partial
          ? note('warn', 'The newest bar is still forming: its values, and indicator values on it, will change until the period ends.')
          : ''
      );
    }
    async function loadBench() {
      if (!cfg.benchmark) {
        benchPanel.hidden = true;
        return;
      }
      benchPanel.hidden = false;
      benchBody.replaceChildren(loading('Loading benchmark…'));
      const my = ++loadBench.seq;
      try {
        const r = await api(
          `/chart/compare?symbol=${encodeURIComponent(sym)}&benchmark=${encodeURIComponent(cfg.benchmark)}&timeframe=${
            cfg.tf
          }&range=${rangeOf()}`
        );
        if (my !== loadBench.seq || !benchBody.isConnected) return;
        if (r.status !== 'ok') {
          benchBody.replaceChildren(empty('No comparison', r.message));
          return;
        }
        const box = h('div', {}),
          label = r.benchmark.label,
          [cls, g] = dir(r.relative_pct_points);
        benchBody.replaceChildren(
          h(
            'div',
            { class: 'grid g4' },
            metric(symLabel(r.instrument), pct(r.instrument_return_pct)),
            metric(label, pct(r.benchmark_return_pct)),
            metric(
              'Difference',
              `${g} ${nf(r.relative_pct_points)} pp`,
              cls,
              'Instrument return minus benchmark return, in percentage points'
            ),
            metric('Common bars', String(r.common_points), '', `Base: ${tFull(r.base_time)}`)
          ),
          box,
          h(
            'div',
            { class: 'dim', style: 'margin-top:6px' },
            `Method: ${r.method}; base ${tFull(r.base_time)}, end ${tFull(r.end_time)}. Excluded: ${
              r.excluded.instrument_only
            } instrument-only and ${r.excluded.benchmark_only} benchmark-only bar(s).`
          ),
          r.warnings.map(w => note('warn', w))
        );
        lineChart(box, {
          labels: r.points.map(p => tFull(p.t)),
          height: 220,
          zero: 0,
          yFmt: v => nf(v, 1) + '%',
          aria: `Percentage change of ${symLabel(r.instrument)} and ${label} from ${tFull(r.base_time)}`,
          series: [
            { name: symLabel(r.instrument), color: 'var(--acc)', data: r.points.map(p => p.instrument_pct), width: 2 },
            { name: label, color: 'var(--c1)', data: r.points.map(p => p.benchmark_pct), dash: [5, 3] },
          ],
        });
      } catch (e) {
        if (my === loadBench.seq && benchBody.isConnected)
          benchBody.replaceChildren(
            errBox(e, loadBench),
            note('', 'The benchmark failed on its own; the price chart above is unaffected.')
          );
      }
    }
    loadBench.seq = 0;

    const newsPanel = panel('News', news, null, null, 'c4');
    newsPanel.hidden = true;
    root.lastChild.replaceWith(
      bento(
        panel(
          `${symLabel(S.quote) || sym} — interactive chart`,
          [toolbar, indPanel, chartBox, foot],
          null,
          h('a', {
            class: 'btn sm',
            href: '#/workspace',
            title: 'Fundamentals, notes and theses for this symbol',
            text: 'Research Workspace',
          }),
          'c12'
        ),
        benchPanel,
        panel('Price & volume', stats, null, null, 'c6'),
        panel('Data quality & coverage', info, null, null, 'c6'),
        newsPanel
      )
    );
    S.onQuote = () => {
      if (stats.isConnected) renderStats();
    };
    syncToolbar();
    renderStats();
    load(false);
    loadBench();
    const hasFeeds = !(S.meta && S.meta.features && S.meta.features.news_feeds_configured === 0);
    if (hasFeeds) {
      newsPanel.hidden = false;
      const loadNews = () => {
        news.replaceChildren(loading('Checking configured news feeds…'));
        api(`/news?symbol=${encodeURIComponent(sym)}`)
          .then(n => {
            if (!news.isConnected || S.symbol !== sym) return;
            if (n.status === 'not_configured') {
              newsPanel.hidden = true;
              return;
            }
            news.replaceChildren(...newsList(n));
          })
          .catch(e => {
            if (news.isConnected && S.symbol === sym) news.replaceChildren(errBox(e, loadNews));
          });
      };
      loadNews();
    }
  };
  function newsList(n) {
    if (n.status === 'not_configured') return [empty('No news source configured', n.message)];
    const out = [];
    if (n.errors.length) out.push(note('warn', 'Some feeds failed: ' + n.errors.map(e => `${e.feed} (${e.error})`).join('; ')));
    if (!n.items.length) return [...out, empty('No headlines', 'The configured feeds returned nothing for this symbol.')];
    out.push(
      h(
        'ul',
        { style: 'list-style:none;padding:0;margin:0' },
        n.items.map(i =>
          h(
            'li',
            { style: 'padding:6px 0;border-bottom:1px solid var(--line)' },
            (u => (u ? h('a', { href: u, target: '_blank', rel: 'noopener noreferrer', text: i.title }) : h('span', { text: i.title })))(
              safeUrl(i.url)
            ),
            h('div', {
              class: 'dim',
              text: `${i.publisher} · ${i.published_ts ? tsLocal(i.published_ts) : 'publication time not provided'} · retrieved ${tsLocal(
                i.retrieved_ts
              )}`,
            })
          )
        )
      ),
      h('div', { class: 'dim', text: n.coverage_note })
    );
    return out;
  }

  /* ---------------------------------------------------------------- watchlists & screener */
  // Watchlists live on the server (/api/v2/watchlists, one local file). Edits that could overwrite another tab's change
  // send the revision they were based on (409 = changed elsewhere). Screener and watchlist technicals come from completed
  // DAILY bars (historical); prices with a freshness badge come from /quotes. Nothing here is presented as real-time.
  const WL = { data: null };
  async function wlLoad() {
    WL.data = await api('/watchlists');
    updateTopPills();
    return WL.data;
  }
  const wlById = id => WL.data && WL.data.watchlists.find(w => w.id === id);
  const wlDefault = () => WL.data && wlById(WL.data.default_id);
  const enc = encodeURIComponent;
  const wlAdd = (id, sym) => api(`/watchlists/${enc(id)}/symbols`, { symbol: sym });
  const wlRemove = (id, sym) => api(`/watchlists/${enc(id)}/symbols/${enc(sym)}`, undefined, 'DELETE');
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const legacyWatch = () => {
    const w = watch();
    return Array.isArray(w) && !store.get('ws.watch.imported', false) ? w.filter(s => typeof s === 'string' && s.trim()).slice(0, 50) : [];
  };
  function msgLine() {
    // one polite status line per form; errors are announced, never colour-only
    const el = h('div', { class: 'wl-msg', role: 'status', 'aria-live': 'polite' });
    el.ok = t => {
      el.className = 'wl-msg ok';
      el.textContent = '✓ ' + t;
    };
    el.err = t => {
      el.className = 'wl-msg err';
      el.textContent = '✕ ' + t;
    };
    el.clear = () => {
      el.className = 'wl-msg';
      el.textContent = '';
    };
    return el;
  }
  function recoverBox(e, after, path, what) {
    // path/what: the store's recover route and plural name (default: watchlists)
    path = path || '/watchlists/recover';
    what = what || 'watchlists';
    const btn = h('button', { class: 'btn', type: 'button', text: `Recover ${what}` }),
      out = msgLine();
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const r = await api(path, {});
        if (path === '/watchlists/recover') WL.data = r;
        out.ok(
          r.recovered_from === 'backup'
            ? `Restored the last good copy. The unreadable file was kept as ${r.preserved_as}.`
            : `Started ${what === 'watchlists' ? 'a fresh Default list' : 'with no saved ' + what}. The unreadable file was kept as ${
                r.preserved_as
              }.`
        );
        if (after) setTimeout(after, 600);
      } catch (x) {
        out.err(x.message);
        btn.disabled = false;
      }
    });
    return note(
      'err',
      h('b', { text: `Saved ${what} could not be read. ` }),
      e.message,
      h('div', {
        class: 'dim',
        style: 'margin-top:6px',
        text: 'Nothing has been changed. Recover moves the unreadable file aside (it is not deleted) and restores the last good backup if there is one, otherwise starts fresh.',
      }),
      h('div', { class: 'row', style: 'margin-top:8px' }, btn),
      out
    );
  }
  const wlErr = (e, after) => (e && e.code === 'state_unreadable' ? recoverBox(e, after) : errBox(e, after));
  async function quotesFor(syms) {
    // /quotes takes 12 symbols per call; chunks run one after another (bounded load)
    const out = {};
    for (let i = 0; i < syms.length; i += 12) {
      const part = syms.slice(i, i + 12);
      try {
        const { quotes } = await api('/quotes?symbols=' + enc(part.join(',')));
        quotes.forEach((q, j) => {
          out[part[j]] = q;
        });
      } catch (e) {
        part.forEach(s => {
          out[s] = { freshness: 'unavailable', error: e.message };
        });
      }
    }
    return out;
  }
  // Daily technicals for watchlist rows, via the screener (no filters). Kept in this tab for 5 minutes per symbol so adding
  // or removing one symbol does not rescan the whole list (scans share the expensive-route rate limit).
  const TECH = new Map(),
    TECH_TTL = 300000;
  async function techFor(syms, force) {
    const now = Date.now(),
      rows = {},
      notes = [];
    const need = syms.filter(s => {
      const c = TECH.get(s);
      if (!force && c && now - c.at < TECH_TTL) {
        rows[s] = c.row;
        return false;
      }
      return true;
    });
    if (!need.length) return { rows, notes, error: null };
    try {
      const out = await runScan({ universe: 'custom', symbols: need, filters: {} }, null, {});
      if (out && out.res) {
        out.res.rows.forEach(r => {
          rows[r.symbol] = r;
          if (r.status !== 'skipped' && r.status !== 'rate_limited') TECH.set(r.symbol, { at: now, row: r });
        });
        notes.push(...out.res.notes);
      }
      return { rows, notes, error: null };
    } catch (e) {
      return { rows, notes, error: e };
    }
  }
  async function importLegacy(targetId) {
    let added = 0,
      skipped = 0;
    for (const s of legacyWatch()) {
      try {
        await wlAdd(targetId, s);
        added++;
      } catch (e) {
        if (e.status === 409 || e.status === 400) skipped++;
        else throw e;
      }
    }
    store.set('ws.watch.imported', true); // the old browser list itself is kept, only marked as imported
    return { added, skipped };
  }
  function legacyNote(targetId, after) {
    const old = legacyWatch();
    if (!old.length) return '';
    const out = msgLine(),
      btn = h('button', { class: 'btn sm', type: 'button', text: `Import ${old.length} symbol${old.length > 1 ? 's' : ''}` });
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const r = await importLegacy(targetId);
        out.ok(`Imported ${r.added}${r.skipped ? `, skipped ${r.skipped} (already listed or invalid)` : ''}.`);
        setTimeout(after, 500);
      } catch (e) {
        out.err(e.message);
        btn.disabled = false;
      }
    });
    return note(
      'warn',
      h('b', { text: 'Earlier watchlist found in this browser. ' }),
      `It holds ${old.join(', ')}. Watchlists are now saved on the server; import them into your default list?`,
      h('div', { class: 'row', style: 'margin-top:6px' }, btn),
      out
    );
  }

  const ROW_STATUS = {
    match: ['✓', 'Match', 'up'],
    no_match: ['✕', 'No match', 'mu'],
    insufficient_data: ['…', 'Insufficient data', 'wn'],
    no_data: ['∅', 'No data', 'dn'],
    provider_error: ['!', 'Provider error', 'dn'],
    rate_limited: ['⏸', 'Rate limited', 'dn'],
    invalid_symbol: ['?', 'Invalid symbol', 'dn'],
    skipped: ['↷', 'Skipped', 'mu'],
  };
  const statusTag = r => {
    const [g, l, k] = ROW_STATUS[r.status] || ['?', r.status, 'mu'];
    return h('span', { class: `tag st ${k}`, title: r.reason || l, text: `${g} ${l}` });
  };
  const TREND = { up: ['▲', 'Up', 'up'], down: ['▼', 'Down', 'dn'], mixed: ['■', 'Mixed', 'mu'] };
  const trendEl = t => {
    if (!t) return h('span', { class: 'dim', title: 'Needs 200 completed daily bars', text: '—' });
    const [g, l, k] = TREND[t];
    return h('span', { class: k, title: 'Close vs SMA 50 vs SMA 200 (daily)', text: `${g} ${l}` });
  };
  const vsSma = m => (m && m.close != null && m.sma_50 ? (m.close / m.sma_50 - 1) * 100 : null);
  const signed = v => (v == null ? '—' : h('span', { class: dir(v)[0] }, pct(v)));
  function openResearch(sym) {
    setSymbol(sym);
    go('research');
  }
  function openWorkspace(sym, tab) {
    if (tab) store.set('ws.rw', Object.assign(store.get('ws.rw', {}), { tab }));
    setSymbol(sym);
    go('workspace');
  }
  function researchCell(row) {
    // watchlist "Research" column: your research status; fundamentals only when already cached
    const r = row.r,
      f = r && r.fundamentals,
      link = (text, tab) =>
        h('a', {
          href: '#/workspace',
          title: `Open ${row.symbol} in the Research Workspace`,
          onclick: e => {
            e.preventDefault();
            openWorkspace(row.symbol, tab);
          },
          text,
        });
    if (!r) return h('span', { class: 'dim', text: '—' });
    const main = r.active
      ? h(
          'span',
          { class: 'rw-wl' },
          tagOf(STANCE, r.active.stance),
          ' ',
          tagOf(TSTATUS, r.active.status),
          ' ',
          link(r.active.title.length > 28 ? r.active.title.slice(0, 27) + '…' : r.active.title, 'thesis')
        )
      : r.notes
      ? link(`${r.notes} note${r.notes === 1 ? '' : 's'}${r.theses ? `, ${r.theses} closed thesis` : ''}`, 'notes')
      : link(r.theses ? `${r.theses} closed thesis` : 'Start research', 'summary');
    const sub = [
      r.last_activity ? 'last ' + new Date(r.last_activity).toLocaleDateString(undefined, { dateStyle: 'medium' }) : '',
      f && f.sector ? f.sector : '',
      f && f.market_cap && f.market_cap.status === 'ok' ? 'mkt cap ' + bigMoney(f.market_cap.value, f.market_cap.currency) : '',
    ]
      .filter(Boolean)
      .join(' · ');
    return h(
      'div',
      { class: 'rw-wlcell' },
      main,
      sub
        ? h('div', {
            class: 'dim rw-cell-sub',
            title: f ? `Fundamentals cached on the server, retrieved ${tsLocal(f.retrieved_ts)}` : '',
            text: sub,
          })
        : ''
    );
  }

  // Sorting: missing values always sort last, in either direction; ties keep symbol order (stable and deterministic).
  function sortRows(rows, get, desc) {
    const miss = v => v == null || (typeof v === 'number' && !isFinite(v));
    return rows
      .map((r, i) => [r, get(r), i])
      .sort((a, b) => {
        const ma = miss(a[1]),
          mb = miss(b[1]);
        if (ma || mb) return ma === mb ? a[0].symbol.localeCompare(b[0].symbol) || a[2] - b[2] : ma ? 1 : -1;
        const c = typeof a[1] === 'string' ? a[1].localeCompare(b[1]) : a[1] - b[1];
        return (desc ? -c : c) || a[0].symbol.localeCompare(b[0].symbol) || a[2] - b[2];
      })
      .map(x => x[0]);
  }
  // A sortable, paged table. cols: {k, h, get, f, num, title}. Header buttons expose aria-sort; at most `page` rows render.
  function sortTable(cols, rows, o) {
    const st = o.state || { k: null, desc: false, page: 0 },
      size = o.page || 25,
      box = h('div', { class: 'st-wrap' });
    function draw() {
      const col = cols.find(c => c.k === st.k),
        sorted = col ? sortRows(rows, col.get, st.desc) : rows;
      const pages = Math.max(1, Math.ceil(sorted.length / size));
      st.page = Math.min(st.page, pages - 1);
      const vis = sorted.slice(st.page * size, (st.page + 1) * size);
      const th = c => {
        if (!c.get) return h('th', { scope: 'col', class: c.num ? 'num' : '', text: c.h });
        const on = st.k === c.k,
          sort = on ? (st.desc ? 'descending' : 'ascending') : 'none';
        return h(
          'th',
          { scope: 'col', class: c.num ? 'num' : '', 'aria-sort': sort },
          h('button', {
            type: 'button',
            class: 'th-sort',
            'data-k': c.k,
            title: c.title || `Sort by ${c.h}`,
            text: c.h + (on ? (st.desc ? ' ▼' : ' ▲') : ''),
            onclick: () => {
              if (st.k === c.k) st.desc = !st.desc;
              else {
                st.k = c.k;
                st.desc = !!c.num;
              }
              st.page = 0;
              draw();
              if (o.onSort) o.onSort(st);
            },
          })
        );
      };
      const pager =
        pages > 1
          ? h(
              'div',
              { class: 'row st-pager' },
              h('button', {
                type: 'button',
                class: 'btn sm',
                text: '‹ Previous',
                disabled: st.page === 0,
                onclick: () => {
                  st.page--;
                  draw();
                },
              }),
              h('span', { class: 'dim', text: `Rows ${st.page * size + 1}–${st.page * size + vis.length} of ${sorted.length}` }),
              h('button', {
                type: 'button',
                class: 'btn sm',
                text: 'Next ›',
                disabled: st.page >= pages - 1,
                onclick: () => {
                  st.page++;
                  draw();
                },
              })
            )
          : '';
      const cell = (c, r) => {
        const attrs = { class: (c.num ? 'num ' : '') + (c.cls ? c.cls(r) : '') };
        if (c.row) attrs.scope = 'row';
        const v = c.f ? c.f(r) : c.num ? nf(c.get(r)) : c.get(r) ?? '—';
        return h(c.row ? 'th' : 'td', attrs, v);
      };
      const tbody = h(
        'tbody',
        {},
        vis.map(r =>
          h(
            'tr',
            { 'data-sym': r.symbol },
            cols.map(c => cell(c, r))
          )
        )
      );
      const caption = h('caption', {
        class: 'sr',
        text: o.label + (col ? `, sorted by ${col.h} ${st.desc ? 'descending' : 'ascending'}` : ''),
      });
      box.replaceChildren(
        h(
          'div',
          { class: 'tw', tabindex: '0', role: 'region', 'aria-label': o.label },
          h('table', { class: 'st-table' }, caption, h('thead', {}, h('tr', {}, cols.map(th))), tbody)
        ),
        pager
      );
    }
    draw();
    return box;
  }

  // Runs a scan job and polls it (progress, cancellation). Returns {job, res}; res is null if nothing was evaluated.
  async function runScan(body, onProgress, ctl) {
    let j = await api('/screener/scan', body);
    ctl.id = j.id;
    while (!['done', 'failed', 'cancelled', 'timeout'].includes(j.status)) {
      if (onProgress) onProgress(j);
      await sleep(600);
      if (ctl.dead) return null;
      try {
        j = await api(`/jobs/${enc(j.id)}`);
      } catch (er) {
        if (er && er.status === 404) {
          const le = new Error('Job was lost (server restarted or expired) — run it again.');
          le.status = 404;
          throw le;
        }
        throw er;
      }
    }
    if (onProgress) onProgress(j);
    if (j.status === 'failed' || j.status === 'timeout') {
      const e = new Error(j.error || 'The scan did not finish in time.');
      e.status = j.http_status;
      throw e;
    }
    return { job: j, res: j.result_key ? await api(`/screener/result?key=${enc(j.result_key)}`) : null };
  }
  const scanSummary = res => {
    const c = res.counts,
      bars = res.evaluated_bars || [],
      when = bars.length ? (bars.length === 1 ? bars[0] : `${bars[0]} to ${bars[bars.length - 1]}`) : '—';
    const parts = [
      `${c.match} match`,
      `${c.no_match} no match`,
      c.insufficient_data && `${c.insufficient_data} insufficient data`,
      c.no_data && `${c.no_data} no data`,
      c.provider_error && `${c.provider_error} provider error`,
      c.rate_limited && `${c.rate_limited} rate limited`,
      c.invalid_symbol && `${c.invalid_symbol} invalid`,
      c.skipped && `${c.skipped} skipped`,
    ].filter(Boolean);
    return h(
      'div',
      { class: 'scan-sum' },
      h(
        'div',
        {},
        h(
          'span',
          { class: 'badge b-historical', title: 'Completed daily bars from the history provider; not live or intraday prices' },
          '▤ Historical · daily bars'
        ),
        ' ',
        h('b', { text: res.universe.label }),
        ` · ${c.total} symbols · ${parts.join(' · ')}`
      ),
      h('div', {
        class: 'dim',
        text: `Evaluated on the completed daily bar of ${when}${res.as_of ? ` (as of ${res.as_of})` : ''} · scanned ${tsLocal(
          res.scan_ts
        )} · ${res.provider_requests} provider download${res.provider_requests === 1 ? '' : 's'}, ${res.cache_hits} from cache · ${nf(
          res.duration_ms / 1000,
          1
        )}s`,
      }),
      res.status !== 'complete'
        ? note(
            'warn',
            h('b', { text: res.status === 'cancelled' ? 'Scan cancelled. ' : 'Partial scan. ' }),
            ...(res.notes.length ? res.notes : ['Some symbols were not evaluated.'])
          )
        : ''
    );
  };

  /* ---- Watchlists view */
  VIEWS.watchlists = async root => {
    root.append(
      h('h1', { text: 'Watchlists' }),
      h('p', {
        class: 'sub',
        text: 'Your saved lists of instruments, kept on this server. Prices carry their own freshness badge (quote provider); RSI and trend come from completed daily bars and say which bar they describe.',
      })
    );
    const listBody = h('div', {}),
      detail = h('div', {});
    root.append(
      bento(
        panel('Your watchlists', listBody, 'Up to 20 lists of 50 symbols. Names must be unique.', null, 'c12 minw0'),
        h('div', { class: 'c12 minw0' }, detail)
      )
    );
    let d;
    listBody.replaceChildren(loading('Loading watchlists…'));
    try {
      d = await wlLoad();
    } catch (e) {
      listBody.replaceChildren(wlErr(e, () => render()));
      detail.replaceChildren();
      return;
    }
    if (cur() !== 'watchlists') return;
    let sel = wlById(store.get('ws.wl.sel', '')) ? store.get('ws.wl.sel', '') : d.default_id;
    const seq = { n: 0 };
    const newIn = h('input', {
        class: 'inp',
        id: 'wl-new',
        maxlength: String(d.limits.name_max_length),
        placeholder: 'e.g. Swing ideas',
        autocomplete: 'off',
      }),
      newMsg = msgLine();
    const newForm = h(
      'form',
      {
        class: 'row',
        onsubmit: async e => {
          e.preventDefault();
          const name = newIn.value.trim();
          if (!name) {
            newMsg.err('Enter a name.');
            return;
          }
          try {
            const w = await api('/watchlists', { name });
            newIn.value = '';
            sel = w.id;
            store.set('ws.wl.sel', sel);
            await wlLoad();
            drawList();
            drawDetail();
            newMsg.ok(`Created “${w.name}”.`);
          } catch (x) {
            newMsg.err(x.message);
          }
        },
      },
      h('div', { class: 'fld', style: 'flex:1 1 160px' }, h('label', { for: 'wl-new', text: 'New watchlist' }), newIn),
      h('button', { class: 'btn', type: 'submit', text: 'Create' })
    );
    function drawList() {
      const items = WL.data.watchlists.map(w =>
        h(
          'li',
          {},
          h(
            'button',
            {
              type: 'button',
              class: 'wl-item' + (w.id === sel ? ' act' : ''),
              'aria-current': w.id === sel ? 'true' : 'false',
              'data-id': w.id,
              onclick: () => {
                sel = w.id;
                store.set('ws.wl.sel', sel);
                drawList();
                drawDetail();
              },
            },
            h('span', { class: 'wl-name', text: w.name }),
            w.is_default ? h('span', { class: 'tag ok', text: 'DEFAULT' }) : '',
            h('span', { class: 'dim num', text: String(w.count) })
          )
        )
      );
      listBody.replaceChildren(
        storageNote(WL.data.durability),
        h(
          'div',
          { class: 'wl-top' },
          h('ul', { class: 'wl-list', 'aria-label': 'Watchlists' }, items),
          h('div', { class: 'wl-new' }, newForm, newMsg)
        ),
        legacyNote(WL.data.default_id, () => render())
      );
    }
    async function drawDetail(keepMsg) {
      const w = wlById(sel);
      if (!w) {
        sel = WL.data.default_id;
        return drawDetail();
      }
      const my = ++seq.n,
        msg = keepMsg || msgLine();
      const addIn = h('input', {
        class: 'inp',
        id: 'wl-add',
        maxlength: String(WL.data.limits.symbol_max_length),
        placeholder: 'e.g. NSE:TCS, AAPL, VOD.L',
        autocomplete: 'off',
        spellcheck: 'false',
      });
      const refreshAll = async m => {
        await wlLoad();
        if (my === seq.n) {
          drawList();
          drawDetail(m);
        }
      };
      const addForm = h(
        'form',
        {
          class: 'row',
          onsubmit: async e => {
            e.preventDefault();
            const v = addIn.value.trim();
            if (!v) {
              msg.err('Enter a symbol.');
              return;
            }
            try {
              const r = await wlAdd(w.id, v);
              msg.ok(`Added ${r.added}.`);
              addIn.value = '';
              msg.refocus = true;
              refreshAll(msg);
            } catch (x) {
              msg.err(x.message);
              addIn.focus();
            }
          },
        },
        h('div', { class: 'fld', style: 'flex:1 1 200px' }, h('label', { for: 'wl-add', text: `Add a symbol to “${w.name}”` }), addIn),
        h('button', { class: 'btn pri', type: 'submit', text: 'Add' })
      );
      // rename / default / delete
      const renameIn = h('input', {
        class: 'inp',
        id: 'wl-rename',
        value: w.name,
        maxlength: String(WL.data.limits.name_max_length),
        autocomplete: 'off',
      });
      const renameForm = h(
        'form',
        {
          class: 'row',
          hidden: true,
          onsubmit: async e => {
            e.preventDefault();
            try {
              await api(`/watchlists/${enc(w.id)}`, { name: renameIn.value, revision: w.revision }, 'PUT');
              msg.ok('Renamed.');
              refreshAll(msg);
            } catch (x) {
              msg.err(x.message);
              if (x.status === 409 && x.code === 'stale_revision') refreshAll(msg);
            }
          },
        },
        h('div', { class: 'fld', style: 'flex:1 1 180px' }, h('label', { for: 'wl-rename', text: 'New name' }), renameIn),
        h('button', { class: 'btn', type: 'submit', text: 'Save name' }),
        h('button', {
          class: 'btn',
          type: 'button',
          text: 'Cancel',
          onclick: () => {
            renameForm.hidden = true;
          },
        })
      );
      const delBtn = h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Delete…',
        disabled: WL.data.watchlists.length === 1,
        title: WL.data.watchlists.length === 1 ? 'The last watchlist cannot be deleted' : 'Delete this watchlist',
      });
      const confirmRow = h(
        'div',
        { class: 'note warn', hidden: true },
        h('b', { text: `Delete “${w.name}” and its ${w.count} symbol${w.count === 1 ? '' : 's'}? ` }),
        'This cannot be undone.',
        h(
          'div',
          { class: 'row', style: 'margin-top:6px' },
          h('button', {
            class: 'btn sm',
            type: 'button',
            text: 'Yes, delete',
            onclick: async () => {
              try {
                const r = await api(`/watchlists/${enc(w.id)}?revision=${w.revision}`, undefined, 'DELETE');
                sel = r.default_id;
                store.set('ws.wl.sel', sel);
                const m = msgLine();
                m.ok(`Deleted “${w.name}”.`);
                refreshAll(m);
              } catch (x) {
                msg.err(x.message);
                confirmRow.hidden = true;
                if (x.status === 409) refreshAll(msg);
              }
            },
          }),
          h('button', {
            class: 'btn sm',
            type: 'button',
            text: 'Keep it',
            onclick: () => {
              confirmRow.hidden = true;
              delBtn.focus();
            },
          })
        )
      );
      delBtn.addEventListener('click', () => {
        confirmRow.hidden = false;
        confirmRow.querySelector('button').focus();
      });
      const actions = h(
        'div',
        { class: 'row', role: 'group', 'aria-label': 'Watchlist actions' },
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Rename',
          onclick: () => {
            renameForm.hidden = false;
            renameIn.focus();
            renameIn.select();
          },
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: w.is_default ? 'Default ✓' : 'Make default',
          disabled: w.is_default,
          title: 'The default list is the one shown on Market Overview',
          onclick: async () => {
            try {
              await api(`/watchlists/${enc(w.id)}/default`, {});
              msg.ok(`“${w.name}” is now the default list.`);
              refreshAll(msg);
            } catch (x) {
              msg.err(x.message);
            }
          },
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Screen this list',
          disabled: !w.count,
          onclick: () => {
            store.set('ws.scr.pending', { universe: 'watchlist', watchlist_id: w.id });
            go('screener');
          },
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Refresh',
          title: 'Reload quotes and recompute daily technicals',
          onclick: () => {
            msg.clear();
            msg.force = true;
            drawDetail(msg);
            msg.force = false;
          },
        }),
        delBtn
      );
      const tableBox = h('div', {});
      if (keepMsg && keepMsg.refocus) {
        keepMsg.refocus = false;
        setTimeout(() => addIn.focus(), 0);
      } // keep typing symbols
      detail.replaceChildren(
        panel(
          w.name,
          [
            h('div', { class: 'row wl-head' }, actions),
            renameForm,
            confirmRow,
            addForm,
            msg,
            h('div', { style: 'margin-top:10px' }, tableBox),
          ],
          'Last, change, volume and freshness come from the quote provider. RSI 14, trend (close vs SMA 50 vs SMA 200) and distance from SMA 50 are computed from completed daily bars (historical) and state the bar they describe.',
          h('span', { class: 'dim', text: `${w.count} / ${WL.data.limits.max_symbols} symbols · updated ${tsLocal(w.updated_at)}` })
        )
      );
      if (!w.symbols.length) {
        const quicks = ['AAPL', 'MSFT', 'NVDA', 'NSE:TCS', 'NSE:RELIANCE'];
        tableBox.replaceChildren(
          empty(
            'This watchlist is empty',
            'Add a symbol above, or start with one of these:',
            h(
              'div',
              { class: 'row', style: 'justify-content:center;gap:6px' },
              quicks.map(s =>
                h('button', {
                  class: 'pill',
                  type: 'button',
                  text: '+ ' + s,
                  onclick: async () => {
                    try {
                      await wlAdd(w.id, s);
                      msg.ok(`Added ${s}.`);
                      refreshAll(msg);
                    } catch (x) {
                      msg.err(x.message);
                    }
                  },
                })
              )
            )
          )
        );
        return;
      }
      tableBox.replaceChildren(loading(`Loading quotes and daily technicals for ${w.count} symbols…`));
      // Research status comes from your saved notes/theses (local store, no provider calls); fundamentals only if cached.
      const [quotes, tech, rsum] = await Promise.all([
        quotesFor(w.symbols),
        techFor(w.symbols, !!keepMsg && keepMsg.force),
        api(`/research/summary?symbols=${enc(w.symbols.join(','))}`).catch(e => ({ error: e, symbols: {} })),
      ]);
      if (my !== seq.n || cur() !== 'watchlists') return;
      const techBy = tech.rows;
      const rows = w.symbols.map(s => ({ symbol: s, q: quotes[s] || {}, t: techBy[s] || null, r: rsum.symbols[s] || null }));
      const qChg = q => (q.price != null && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null);
      const cols = [
        {
          k: 'symbol',
          h: 'Symbol',
          row: 1,
          get: r => r.symbol,
          f: r =>
            h('a', {
              href: '#/research',
              title: `Open ${r.symbol} in Instrument Research`,
              onclick: e => {
                e.preventDefault();
                openResearch(r.symbol);
              },
              text: r.symbol,
            }),
        },
        { k: 'last', h: 'Last', num: 1, get: r => r.q.price, f: r => (r.q.price == null ? '—' : money(r.q.price, r.q.currency)) },
        { k: 'chg', h: 'Chg %', num: 1, get: r => qChg(r.q), f: r => signed(qChg(r.q)) },
        { k: 'vol', h: 'Volume', num: 1, get: r => r.q.volume, f: r => big(r.q.volume) },
        { k: 'fresh', h: 'Freshness', f: r => (r.q.freshness ? badge(r.q) : '—') },
        {
          k: 'rsi',
          h: 'RSI 14 (daily)',
          num: 1,
          get: r => r.t && r.t.metrics && r.t.metrics.rsi,
          f: r =>
            r.t && r.t.metrics && r.t.metrics.rsi != null
              ? nf(r.t.metrics.rsi, 1)
              : h('span', {
                  class: 'dim',
                  title: r.t && r.t.bars_available ? `Needs at least 15 completed daily bars (has ${r.t.bars_available})` : 'No daily bars',
                  text: '—',
                }),
        },
        {
          k: 'trend',
          h: 'Trend (daily)',
          get: r => r.t && r.t.metrics && r.t.metrics.trend,
          f: r => trendEl(r.t && r.t.metrics && r.t.metrics.trend),
        },
        { k: 'sma', h: 'vs SMA 50', num: 1, get: r => vsSma(r.t && r.t.metrics), f: r => signed(vsSma(r.t && r.t.metrics)) },
        {
          k: 'bar',
          h: 'Daily bar',
          get: r => r.t && r.t.evaluated_bar,
          f: r =>
            r.t && r.t.evaluated_bar
              ? r.t.evaluated_bar
              : r.t
              ? statusTag(r.t)
              : tech.error
              ? h('span', { class: 'dn', title: tech.error.message, text: 'unavailable' })
              : '—',
        },
        {
          k: 'research',
          h: 'Research',
          get: r => r.r && r.r.last_activity,
          title: 'Sort by most recent research activity',
          f: r => researchCell(r),
        },
        {
          k: 'src',
          h: 'Source',
          f: r =>
            h('span', {
              class: r.q.error ? 'dn' : 'dim',
              title: r.q.error || (r.q.selection_trail ? r.q.selection_trail.map(t => `${t.provider}: ${t.outcome}`).join('; ') : ''),
              text: r.q.error ? 'quote unavailable' : (r.q.provider || '—') + (r.q.from_cache ? ' (cached)' : ''),
            }),
        },
        {
          k: 'rm',
          h: '',
          f: r =>
            h(
              'div',
              { class: 'btn-group' },
              h('button', {
                class: 'btn sm',
                type: 'button',
                'aria-label': `Create an alert for ${r.symbol}`,
                title: 'Create a condition alert for this symbol',
                text: 'Alert…',
                onclick: () => {
                  store.set('ws.alert.prefill', { symbol: r.symbol });
                  go('alerts');
                },
              }),
              h('button', {
                class: 'btn sm',
                type: 'button',
                'aria-label': `Remove ${r.symbol} from ${w.name}`,
                text: 'Remove',
                onclick: async e => {
                  e.target.disabled = true;
                  try {
                    await wlRemove(w.id, r.symbol);
                    msg.ok(`Removed ${r.symbol}.`);
                    refreshAll(msg);
                  } catch (x) {
                    msg.err(x.message);
                    e.target.disabled = false;
                  }
                },
              })
            ),
        },
      ];
      tableBox.replaceChildren(
        sortTable(cols, rows, {
          label: `Symbols in ${w.name}`,
          page: 25,
          state: S.wlSort || (S.wlSort = { k: null, desc: false, page: 0 }),
        }),
        rsum.error ? note('warn', h('b', { text: 'Research status unavailable. ' }), rsum.error.message) : '',
        tech.error ? note('warn', h('b', { text: 'Daily technicals unavailable. ' }), tech.error.message) : '',
        tech.notes.length ? note('warn', h('b', { text: 'Some technicals were not computed. ' }), ...tech.notes) : ''
      );
    }
    drawList();
    drawDetail();
  };

  /* ---- Screener view */
  const scrDefaults = () => ({
    universe: 'us_large_caps',
    watchlist_id: '',
    custom: '',
    as_of: '',
    price_min: '',
    price_max: '',
    chg_min: '',
    chg_max: '',
    chga_min: '',
    chga_max: '',
    psma_side: '',
    psma_period: 50,
    sma_cond: '',
    sma_fast: 50,
    sma_slow: 200,
    sma_within: 5,
    ema_cond: '',
    ema_fast: 12,
    ema_slow: 26,
    ema_within: 5,
    rsi_period: 14,
    rsi_min: '',
    rsi_max: '',
    rsi_zone: '',
    rsi_os: 30,
    rsi_ob: 70,
    vol_min: '',
    rvol_period: 20,
    rvol_min: '',
    rvol_max: '',
    bb_pos: '',
    bb_period: 20,
    bb_k: 2,
    bb_pctb_min: '',
    bb_pctb_max: '',
    bb_squeeze: false,
    bb_sq_lb: 120,
  });
  const SCR_CHOICES = {
    psma_side: ['', 'above', 'below'],
    sma_cond: ['', 'above', 'below', 'crossed_up', 'crossed_down'],
    ema_cond: ['', 'above', 'below', 'crossed_up', 'crossed_down'],
    rsi_zone: ['', 'oversold', 'overbought'],
    bb_pos: ['', 'above_upper', 'below_lower', 'inside'],
  };
  function loadScrCfg() {
    // a stale or hand-edited saved state is reset field by field; the server validates every value again
    const d = scrDefaults(),
      saved = store.get('ws.scr', {}),
      out = { ...d };
    if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return out;
    for (const k of Object.keys(d)) {
      const v = saved[k],
        dv = d[k];
      if (v === undefined) continue;
      if (SCR_CHOICES[k]) {
        if (SCR_CHOICES[k].includes(v)) out[k] = v;
        continue;
      }
      if (typeof dv === 'boolean') {
        if (typeof v === 'boolean') out[k] = v;
        continue;
      }
      if (typeof dv === 'number' || (dv === '' && /(min|max)$/.test(k))) {
        if (v === '' || (typeof v === 'number' && isFinite(v)) || (typeof v === 'string' && /^-?\d{0,13}(\.\d{0,8})?$/.test(v))) out[k] = v;
        continue;
      }
      if (typeof v === 'string' && v.length <= 1500) out[k] = v;
    }
    if (out.as_of && !/^\d{4}-\d{2}-\d{2}$/.test(out.as_of)) out.as_of = '';
    return out;
  }
  // Builds the API request from the form state, checking the same bounds the server enforces (from /screener/capabilities).
  function scrBody(st, caps) {
    const B = caps.bounds,
      errs = [],
      f = {};
    const n = (label, v, b, int) => {
      if (v === '' || v == null) return null;
      const x = Number(v);
      if (!isFinite(x) || (int && !Number.isInteger(x))) {
        errs.push(`${label} must be ${int ? 'a whole number' : 'a number'}.`);
        return null;
      }
      if (x < b[0] || x > b[1]) {
        errs.push(`${label} must be between ${b[0]} and ${b[1]}.`);
        return null;
      }
      return x;
    };
    const pair = (label, lo, hi) => {
      if (lo != null && hi != null && lo > hi) errs.push(`${label}: the minimum is greater than the maximum.`);
    };
    const put = (k, v) => {
      if (v != null) f[k] = v;
    };
    put('price_min', n('Minimum price', st.price_min, B.price));
    put('price_max', n('Maximum price', st.price_max, B.price));
    pair('Price', f.price_min, f.price_max);
    put('change_pct_min', n('Minimum change %', st.chg_min, B.change_pct));
    put('change_pct_max', n('Maximum change %', st.chg_max, B.change_pct));
    pair('Change %', f.change_pct_min, f.change_pct_max);
    put('change_min', n('Minimum price change', st.chga_min, B.change));
    put('change_max', n('Maximum price change', st.chga_max, B.change));
    pair('Price change', f.change_min, f.change_max);
    put('volume_min', n('Minimum volume', st.vol_min, B.volume));
    if (st.psma_side) {
      const p = n('Price vs SMA period', st.psma_period, B.period, 1);
      if (p != null) f.price_vs_sma = { period: p, side: st.psma_side };
    }
    for (const [k, lab] of [
      ['sma', 'SMA'],
      ['ema', 'EMA'],
    ])
      if (st[k + '_cond']) {
        const fa = n(`${lab} fast period`, st[k + '_fast'], B.period, 1),
          sl = n(`${lab} slow period`, st[k + '_slow'], B.period, 1),
          wi = n(`${lab} cross window`, st[k + '_within'], B.within, 1);
        if (fa != null && sl != null && fa >= sl) errs.push(`${lab}: the fast period must be shorter than the slow period.`);
        if (fa != null && sl != null && wi != null) f[k + '_cross'] = { fast: fa, slow: sl, condition: st[k + '_cond'], within: wi };
      }
    const rp = n('RSI period', st.rsi_period, B.rsi_period, 1),
      rmin = n('RSI minimum', st.rsi_min, B.rsi_value),
      rmax = n('RSI maximum', st.rsi_max, B.rsi_value);
    pair('RSI', rmin, rmax);
    if (rp != null && (rmin != null || rmax != null || st.rsi_zone)) {
      const r = { period: rp };
      if (rmin != null) r.min = rmin;
      if (rmax != null) r.max = rmax;
      if (st.rsi_zone) {
        const os = n('Oversold threshold', st.rsi_os, B.rsi_value),
          ob = n('Overbought threshold', st.rsi_ob, B.rsi_value);
        if (os != null && ob != null && os >= ob) errs.push('RSI: the oversold threshold must be below the overbought threshold.');
        r.zone = st.rsi_zone;
        if (os != null) r.oversold = os;
        if (ob != null) r.overbought = ob;
      }
      f.rsi = r;
    }
    const vp = n('Relative volume period', st.rvol_period, B.rvol_period, 1),
      vmin = n('Minimum relative volume', st.rvol_min, B.rvol),
      vmax = n('Maximum relative volume', st.rvol_max, B.rvol);
    pair('Relative volume', vmin, vmax);
    if (vp != null && (vmin != null || vmax != null)) {
      f.rvol = { period: vp };
      if (vmin != null) f.rvol.min = vmin;
      if (vmax != null) f.rvol.max = vmax;
    }
    const bp = n('Bollinger period', st.bb_period, B.bb_period, 1),
      bk = n('Bollinger multiplier', st.bb_k, B.bb_k),
      pbl = n('Minimum %B', st.bb_pctb_min, B.pctb),
      pbh = n('Maximum %B', st.bb_pctb_max, B.pctb);
    pair('%B', pbl, pbh);
    if (bp != null && bk != null && (st.bb_pos || pbl != null || pbh != null || st.bb_squeeze)) {
      const b = { period: bp, k: bk };
      if (st.bb_pos) b.position = st.bb_pos;
      if (pbl != null) b.pctb_min = pbl;
      if (pbh != null) b.pctb_max = pbh;
      if (st.bb_squeeze) {
        const lb = n('Squeeze lookback', st.bb_sq_lb, B.squeeze_lookback, 1);
        if (lb != null) {
          b.squeeze = true;
          b.squeeze_lookback = lb;
        }
      }
      f.bollinger = b;
    }
    const body = { universe: st.universe, filters: f };
    if (st.universe === 'watchlist') {
      if (!st.watchlist_id) errs.push('Choose a watchlist.');
      body.watchlist_id = st.watchlist_id;
    }
    if (st.universe === 'custom') {
      const syms = st.custom
        .split(/[\s,]+/)
        .map(s => s.trim())
        .filter(Boolean);
      if (!syms.length) errs.push('Type at least one symbol for a custom list.');
      if (syms.length > caps.limits.max_symbols) errs.push(`A custom list holds at most ${caps.limits.max_symbols} symbols.`);
      body.symbols = syms;
    }
    if (st.as_of) body.as_of = st.as_of;
    return { body, errs };
  }

  // Inverse of scrBody(): a saved preset configuration -> form state (fields not in the preset keep their defaults).
  function stFromConfig(c) {
    const f = c.filters || {},
      o = { universe: c.universe, watchlist_id: c.watchlist_id || '', custom: (c.symbols || []).join(' ') };
    const put = (k, v) => {
      if (v != null) o[k] = v;
    };
    put('price_min', f.price_min);
    put('price_max', f.price_max);
    put('chg_min', f.change_pct_min);
    put('chg_max', f.change_pct_max);
    put('chga_min', f.change_min);
    put('chga_max', f.change_max);
    put('vol_min', f.volume_min);
    if (f.price_vs_sma) {
      o.psma_side = f.price_vs_sma.side;
      o.psma_period = f.price_vs_sma.period;
    }
    for (const k of ['sma', 'ema']) {
      const x = f[k + '_cross'];
      if (x) {
        o[k + '_cond'] = x.condition;
        o[k + '_fast'] = x.fast;
        o[k + '_slow'] = x.slow;
        o[k + '_within'] = x.within;
      }
    }
    if (f.rsi) {
      o.rsi_period = f.rsi.period;
      put('rsi_min', f.rsi.min);
      put('rsi_max', f.rsi.max);
      if (f.rsi.zone) {
        o.rsi_zone = f.rsi.zone;
        put('rsi_os', f.rsi.oversold);
        put('rsi_ob', f.rsi.overbought);
      }
    }
    if (f.rvol) {
      o.rvol_period = f.rvol.period;
      put('rvol_min', f.rvol.min);
      put('rvol_max', f.rvol.max);
    }
    if (f.bollinger) {
      const b = f.bollinger;
      o.bb_period = b.period;
      o.bb_k = b.k;
      put('bb_pos', b.position);
      put('bb_pctb_min', b.pctb_min);
      put('bb_pctb_max', b.pctb_max);
      if (b.squeeze) {
        o.bb_squeeze = true;
        o.bb_sq_lb = b.squeeze_lookback;
      }
    }
    return o;
  }

  VIEWS.screener = async root => {
    root.append(
      h('h1', { text: 'Market Screener' }),
      h('p', {
        class: 'sub',
        text: 'Technical filters over a small, fixed universe of instruments — not the whole market. Every value comes from completed daily bars (historical data, not live prices); each row states the bar it was evaluated on.',
      })
    );
    const top = h('div', { class: 'c12 minw0' }, loading('Loading screener settings…'));
    root.append(bento(top));
    let caps;
    try {
      [caps] = await Promise.all([S.scrCaps ? Promise.resolve(S.scrCaps) : api('/screener/capabilities'), wlLoad().catch(() => null)]);
      S.scrCaps = caps;
    } catch (e) {
      top.replaceChildren(errBox(e, () => render()));
      return;
    }
    if (cur() !== 'screener') return;
    const st = loadScrCfg(),
      pend = store.get('ws.scr.pending', null);
    if (pend && pend.universe === 'watchlist') {
      st.universe = 'watchlist';
      st.watchlist_id = String(pend.watchlist_id || '');
      store.set('ws.scr.pending', null);
    }
    const save = () => store.set('ws.scr', st),
      lists = (WL.data && WL.data.watchlists) || [];
    if (st.universe === 'watchlist' && !lists.some(w => w.id === st.watchlist_id)) st.watchlist_id = lists.length ? WL.data.default_id : '';
    if (st.universe === 'watchlist' && !lists.length) st.universe = 'us_large_caps';
    if (st.universe === 'configured' && !caps.universes.some(u => u.id === 'configured')) st.universe = 'us_large_caps';
    const B = caps.bounds;

    // ---- form controls (each bound to one field of st)
    let uid = 0;
    const ctl = [];
    const field = (label, el, hint) => {
      const id = el.id || (el.id = 'scr-f' + ++uid);
      return h(
        'div',
        { class: 'fld' },
        h('label', { for: id, text: label }),
        el,
        hint ? h('span', { class: 'dim scr-hint', text: hint }) : ''
      );
    };
    const numIn = (k, b, step, ph) => {
      const el = h('input', {
        class: 'inp sm',
        type: 'number',
        inputmode: 'decimal',
        step: step || 'any',
        min: String(b[0]),
        max: String(b[1]),
        placeholder: ph || 'any',
        value: String(st[k] ?? ''),
      });
      el.addEventListener('input', () => {
        st[k] = el.value === '' ? '' : el.value;
        save();
      });
      ctl.push(() => {
        el.value = String(st[k] ?? '');
      });
      return el;
    };
    const selIn = (k, opts) => {
      const el = h(
        'select',
        { class: 'sel sm' },
        opts.map(([v, l]) => h('option', { value: v, text: l }))
      );
      el.value = String(st[k]);
      el.addEventListener('change', () => {
        st[k] = el.value;
        save();
        onChange();
      });
      ctl.push(() => {
        el.value = String(st[k]);
      });
      return el;
    };
    const chkIn = (k, label) => {
      const el = h('input', { type: 'checkbox', checked: !!st[k] });
      el.addEventListener('change', () => {
        st[k] = el.checked;
        save();
      });
      ctl.push(() => {
        el.checked = !!st[k];
      });
      return h('label', { class: 'pc-chk' }, el, label);
    };
    const uniOpts = caps.universes.filter(u => u.id !== 'watchlist' || lists.length).map(u => [u.id, u.size ? `${u.label}` : u.label]);
    const uniSel = selIn('universe', uniOpts);
    const wlSel = selIn(
      'watchlist_id',
      lists.map(w => [w.id, `${w.name} (${w.count})`])
    );
    const customIn = h('textarea', {
      class: 'inp',
      rows: '2',
      maxlength: '1500',
      placeholder: 'AAPL, MSFT, NSE:TCS, VOD.L',
      spellcheck: 'false',
      value: st.custom,
    });
    customIn.value = st.custom;
    customIn.addEventListener('input', () => {
      st.custom = customIn.value;
      save();
    });
    ctl.push(() => {
      customIn.value = st.custom;
    });
    const asOf = h('input', { class: 'inp sm', type: 'date', value: st.as_of });
    asOf.addEventListener('change', () => {
      st.as_of = asOf.value;
      save();
    });
    ctl.push(() => {
      asOf.value = st.as_of;
    });
    const wlFld = field('Watchlist', wlSel),
      customFld = field('Symbols (comma or space separated)', customIn, `At most ${caps.limits.max_symbols}.`);
    const members = h('div', {});
    function onChange() {
      wlFld.hidden = st.universe !== 'watchlist';
      customFld.hidden = st.universe !== 'custom';
      const u = caps.universes.find(x => x.id === st.universe),
        syms =
          u && u.symbols ? u.symbols : st.universe === 'watchlist' ? (lists.find(w => w.id === st.watchlist_id) || {}).symbols || [] : null;
      if (!syms) {
        members.replaceChildren();
        return;
      }
      const q = h('input', {
          class: 'inp sm',
          type: 'search',
          placeholder: 'Find a symbol',
          'aria-label': 'Find a symbol in this universe',
        }),
        list = h('ul', { class: 'uni-list' });
      const draw = () => {
        const t = q.value.trim().toUpperCase(),
          hit = syms.filter(s => !t || s.includes(t));
        list.replaceChildren(
          ...hit.map(s =>
            h(
              'li',
              {},
              h('button', {
                type: 'button',
                class: 'pill',
                title: `Open ${s} in Instrument Research`,
                text: s,
                onclick: () => openResearch(s),
              })
            )
          ),
          ...(hit.length ? [] : [h('li', { class: 'dim', text: 'No symbol in this universe matches.' })])
        );
      };
      q.addEventListener('input', draw);
      draw();
      members.replaceChildren(
        h(
          'details',
          { class: 'uni' },
          h('summary', {
            text: `${syms.length} symbol${syms.length === 1 ? '' : 's'} in this universe${u && u.description ? ' — ' + u.description : ''}`,
          }),
          q,
          list
        )
      );
    }
    const cond = [
      ['', 'Off'],
      ['above', 'Fast above slow'],
      ['below', 'Fast below slow'],
      ['crossed_up', 'Crossed above'],
      ['crossed_down', 'Crossed below'],
    ];
    const grpKeys = {
      price: ['price_min', 'price_max', 'chg_min', 'chg_max', 'chga_min', 'chga_max'],
      trend: ['psma_side', 'sma_cond', 'ema_cond'],
      rsi: ['rsi_min', 'rsi_max', 'rsi_zone'],
      volume: ['vol_min', 'rvol_min', 'rvol_max'],
      bb: ['bb_pos', 'bb_pctb_min', 'bb_pctb_max', 'bb_squeeze'],
    };
    const grpActiveCount = id => (grpKeys[id] || []).filter(k => (k === 'bb_squeeze' ? !!st[k] : String(st[k] ?? '').trim() !== '')).length;
    const grpBadges = [];
    const grp = (id, title, wide, defaultOpen, ...kids) => {
      const cnt = grpActiveCount(id),
        badgeEl = h('span', { class: 'tag', hidden: !cnt, text: cnt ? `${cnt} active` : '' });
      const det = h(
        'details',
        { class: 'scr-grp' + (wide ? ' wide' : ''), open: defaultOpen || cnt > 0 },
        h('summary', { class: 'scr-sum' }, h('span', { text: title }), badgeEl),
        h('fieldset', { class: 'scr-fs' }, h('legend', { class: 'sr', text: title }), h('div', { class: 'scr-fields' }, ...kids))
      );
      grpBadges.push(() => {
        const n = grpActiveCount(id);
        badgeEl.hidden = !n;
        badgeEl.textContent = n ? `${n} active` : '';
        if (n > 0) det.open = true;
      });
      return det;
    };
    const refreshGrpBadges = () => grpBadges.forEach(fn => fn());
    const form = h(
      'form',
      {
        class: 'scr-form',
        'aria-label': 'Screener filters',
        onsubmit: e => {
          e.preventDefault();
          scan();
        },
      },
      h(
        'div',
        { class: 'scr-uni' },
        field('Universe', uniSel),
        wlFld,
        customFld,
        field('Evaluate as of (optional)', asOf, 'Blank = the latest completed daily bar.'),
        members
      ),
      h(
        'div',
        { class: 'scr-grid' },
        grp(
          'price',
          'Price',
          false,
          true,
          field('Min price', numIn('price_min', B.price)),
          field('Max price', numIn('price_max', B.price)),
          field('Min change %', numIn('chg_min', B.change_pct)),
          field('Max change %', numIn('chg_max', B.change_pct)),
          field('Min price change', numIn('chga_min', B.change)),
          field('Max price change', numIn('chga_max', B.change))
        ),
        grp(
          'trend',
          'Moving Averages & Trend',
          true,
          true,
          field(
            'Close vs SMA',
            selIn('psma_side', [
              ['', 'Off'],
              ['above', 'Above'],
              ['below', 'Below'],
            ])
          ),
          field('SMA period', numIn('psma_period', B.period, 1)),
          field('SMA cross', selIn('sma_cond', cond)),
          field('SMA cross: within bars', numIn('sma_within', B.within, 1), 'For “crossed”'),
          field('SMA cross: fast', numIn('sma_fast', B.period, 1)),
          field('SMA cross: slow', numIn('sma_slow', B.period, 1)),
          field('EMA cross', selIn('ema_cond', cond)),
          field('EMA cross: within bars', numIn('ema_within', B.within, 1), 'For “crossed”'),
          field('EMA cross: fast', numIn('ema_fast', B.period, 1)),
          field('EMA cross: slow', numIn('ema_slow', B.period, 1))
        ),
        grp(
          'rsi',
          'RSI (Wilder)',
          false,
          false,
          field('Period', numIn('rsi_period', B.rsi_period, 1)),
          field(
            'Zone',
            selIn('rsi_zone', [
              ['', 'Off'],
              ['oversold', 'Oversold'],
              ['overbought', 'Overbought'],
            ])
          ),
          field('Min RSI', numIn('rsi_min', B.rsi_value)),
          field('Max RSI', numIn('rsi_max', B.rsi_value)),
          field('Oversold ≤', numIn('rsi_os', B.rsi_value)),
          field('Overbought ≥', numIn('rsi_ob', B.rsi_value))
        ),
        grp(
          'volume',
          'Volume',
          false,
          false,
          field('Min volume', numIn('vol_min', B.volume, 1)),
          field('Rel. volume period', numIn('rvol_period', B.rvol_period, 1), 'Prior bars averaged'),
          field('Min rel. volume ×', numIn('rvol_min', B.rvol), 'e.g. 2 = spike'),
          field('Max rel. volume ×', numIn('rvol_max', B.rvol))
        ),
        grp(
          'bb',
          'Bollinger Bands',
          true,
          false,
          field(
            'Position',
            selIn('bb_pos', [
              ['', 'Off'],
              ['above_upper', 'Above upper'],
              ['below_lower', 'Below lower'],
              ['inside', 'Inside bands'],
            ])
          ),
          field('Period', numIn('bb_period', B.bb_period, 1)),
          field('Multiplier (σ)', numIn('bb_k', B.bb_k, 0.5)),
          field('Squeeze lookback', numIn('bb_sq_lb', B.squeeze_lookback, 1)),
          field('Min %B', numIn('bb_pctb_min', B.pctb)),
          field('Max %B', numIn('bb_pctb_max', B.pctb)),
          h('div', { class: 'fld' }, h('span', { class: 'lbl', text: 'Squeeze' }), chkIn('bb_squeeze', 'Width at its low'))
        )
      )
    );
    form.addEventListener('change', refreshGrpBadges);
    form.addEventListener('input', refreshGrpBadges);
    const formErr = h('div', { class: 'pc-err', role: 'alert' });
    const scanBtn = h('button', { class: 'btn pri', type: 'button', text: 'Scan', onclick: () => scan() });
    const cancelBtn = h('button', { class: 'btn', type: 'button', text: 'Cancel scan', hidden: true });
    const resetBtn = h('button', {
      class: 'btn',
      type: 'button',
      text: 'Reset filters',
      title: 'Restore the default universe and clear every filter',
      onclick: () => {
        Object.assign(st, scrDefaults());
        save();
        ctl.forEach(f => f());
        onChange();
        refreshGrpBadges();
        formErr.textContent = '';
      },
    });
    const prog = h('progress', { max: '1', value: '0', class: 'scr-prog', 'aria-label': 'Scan progress' }),
      progTxt = h('span', { class: 'dim', role: 'status', 'aria-live': 'polite' });
    const progRow = h('div', { class: 'row scr-progrow', hidden: true }, prog, progTxt);
    const ctaBar = h('div', { class: 'scr-cta-bar' }, scanBtn, cancelBtn, resetBtn, formErr, progRow);
    const resBox = h('div', {}),
      addSel = h(
        'select',
        { class: 'sel sm', id: 'scr-addto' },
        lists.map(w => h('option', { value: w.id, text: w.name }))
      ),
      addMsg = msgLine();
    if (WL.data) addSel.value = store.get('ws.scr.addto', WL.data.default_id);
    if (!addSel.value && lists.length) addSel.value = WL.data.default_id;
    addSel.addEventListener('change', () => store.set('ws.scr.addto', addSel.value));
    const addBar = lists.length
      ? h(
          'div',
          { class: 'row scr-addbar' },
          h('div', { class: 'fld' }, h('label', { for: 'scr-addto', text: 'Add results to' }), addSel),
          addMsg
        )
      : '';
    // ---- saved presets (server-side): universe, symbols, filters and sort -- never scan results
    const P = { list: [], cur: store.get('ws.scr.preset', '') || '' };
    const presetSel = h('select', { class: 'sel sm', id: 'scr-preset' }),
      presetName = h('input', {
        class: 'inp sm',
        id: 'scr-preset-name',
        maxlength: '60',
        placeholder: 'Name for a new preset',
        autocomplete: 'off',
      });
    const presetMsg = msgLine(),
      presetRow = h('div', { class: 'row scr-presets' });
    const cfgFromSt = () => {
      const { body, errs } = scrBody(st, caps);
      if (errs.length) throw new Error(errs.join(' '));
      delete body.as_of;
      if (S.scrSort && S.scrSort.k) body.sort = { key: S.scrSort.k, desc: !!S.scrSort.desc };
      return body;
    };
    const curPreset = () => P.list.find(p => p.id === presetSel.value);
    const pAct = async (fn, ok, keep) => {
      try {
        const r = await fn();
        presetMsg.ok(typeof ok === 'function' ? ok(r) : ok);
        await loadPresets(keep === undefined ? (r && r.id) || presetSel.value : keep);
      } catch (x) {
        presetMsg.err(x.message);
        if (x.status === 409) loadPresets(presetSel.value);
      }
    };
    function applyPreset(p) {
      if (!p.valid) {
        presetMsg.err(`“${p.name}” cannot be loaded: ${p.problem} Edit the filters and use Update to repair it, or delete it.`);
        return;
      }
      Object.assign(st, scrDefaults(), stFromConfig(p.config));
      save();
      ctl.forEach(f => f());
      onChange();
      refreshGrpBadges();
      S.scrSort = p.config.sort ? { k: p.config.sort.key, desc: p.config.sort.desc, page: 0 } : { k: 'status', desc: false, page: 0 };
      P.cur = p.id;
      store.set('ws.scr.preset', p.id);
      formErr.textContent = '';
      presetMsg.ok(`Loaded “${p.name}”. Press Scan to run it.`);
      drawPresetRow();
    }
    function drawPresetRow() {
      const p = curPreset(),
        confirmDel = h('span', { class: 'row', hidden: true });
      const del = h('button', { class: 'btn sm', type: 'button', text: 'Delete…', disabled: !p });
      del.addEventListener('click', () => {
        confirmDel.hidden = false;
        del.hidden = true;
        confirmDel.querySelector('button').focus();
      });
      confirmDel.append(
        h('span', { class: 'dim', text: p ? `Delete “${p.name}”? ` : '' }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Yes, delete',
          onclick: () =>
            pAct(() => api(`/screener/presets/${enc(p.id)}?revision=${p.revision}`, undefined, 'DELETE'), `Deleted “${p && p.name}”.`, ''),
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Keep',
          onclick: () => {
            confirmDel.hidden = true;
            del.hidden = false;
            del.focus();
          },
        })
      );
      presetRow.replaceChildren(
        h('div', { class: 'fld' }, h('label', { for: 'scr-preset', text: 'Saved presets' }), presetSel),
        h('button', { class: 'btn sm', type: 'button', text: 'Load', disabled: !p, onclick: () => applyPreset(curPreset()) }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Update',
          disabled: !p,
          title: 'Save the current universe, filters and sort into the selected preset',
          onclick: () =>
            pAct(
              () => api(`/screener/presets/${enc(p.id)}`, { config: cfgFromSt(), revision: p.revision }, 'PUT'),
              r => `Updated “${r.name}”.`
            ),
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Duplicate',
          disabled: !p,
          onclick: () =>
            pAct(
              () => api(`/screener/presets/${enc(p.id)}/duplicate`, {}),
              r => `Created “${r.name}”.`
            ),
        }),
        h('div', { class: 'fld' }, h('label', { for: 'scr-preset-name', text: 'Preset name' }), presetName),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Save as new',
          onclick: () => {
            const n = presetName.value.trim();
            if (!n) {
              presetMsg.err('Type a name for the new preset.');
              presetName.focus();
              return;
            }
            pAct(
              async () => {
                const r = await api('/screener/presets', { name: n, config: cfgFromSt() });
                presetName.value = '';
                P.cur = r.id;
                store.set('ws.scr.preset', r.id);
                return r;
              },
              r => `Saved “${r.name}”.`
            );
          },
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Rename',
          disabled: !p,
          title: 'Rename the selected preset to the name typed in Preset name',
          onclick: () => {
            const n = presetName.value.trim();
            if (!n) {
              presetMsg.err('Type the new name in Preset name.');
              presetName.focus();
              return;
            }
            pAct(
              async () => {
                const r = await api(`/screener/presets/${enc(p.id)}`, { name: n, revision: p.revision }, 'PUT');
                presetName.value = '';
                return r;
              },
              r => `Renamed to “${r.name}”.`
            );
          },
        }),
        del,
        confirmDel
      );
      if (p && !p.valid) presetRow.append(h('span', { class: 'wn scr-hint', text: `⚠ ${p.problem}` }));
    }
    async function loadPresets(selectId) {
      try {
        const r = await api('/screener/presets');
        P.list = r.presets;
      } catch (e) {
        if (e.code === 'state_unreadable')
          presetRow.replaceChildren(recoverBox(e, () => loadPresets(), '/screener/presets/recover', 'presets'));
        else presetMsg.err(e.message);
        return;
      }
      presetSel.replaceChildren(
        h('option', { value: '', text: P.list.length ? 'Choose a preset…' : 'No saved presets yet' }),
        ...P.list.map(p => h('option', { value: p.id, text: (p.valid ? '' : '⚠ ') + p.name }))
      );
      presetSel.value = P.list.some(p => p.id === selectId) ? selectId : P.list.some(p => p.id === P.cur) ? P.cur : '';
      drawPresetRow();
    }
    presetSel.addEventListener('change', () => {
      presetMsg.clear();
      drawPresetRow();
    });
    loadPresets(P.cur);
    top.replaceChildren(
      panel(
        'Filters',
        [presetRow, presetMsg, ctaBar, form],
        `Daily completed bars over ${caps.lookback} from ${
          caps.provider === 'yahoo' ? 'Yahoo Finance (yfinance)' : caps.provider
        }. A scan covers at most ${caps.limits.max_symbols} symbols and makes at most ${caps.limits.max_fetches_per_scan} new downloads (${
          caps.limits.concurrency
        } at a time); downloaded symbols are reused from the cache.`
      )
    );
    root.append(
      bento(
        panel(
          'Results',
          [addBar, resBox],
          'Filters are combined with AND. “Insufficient data” means a filter could not be evaluated (too little history or no volume); it is never counted as a match or a miss. Missing values sort last.',
          null,
          'c12 minw0'
        )
      )
    );
    onChange();
    const ctlScan = { dead: false };
    window.addEventListener(
      'hashchange',
      () => {
        ctlScan.dead = true;
      },
      { once: true }
    );

    function renderResults(res) {
      if (!res) {
        resBox.replaceChildren(empty('Nothing evaluated', 'The scan was cancelled before any symbol was evaluated.'));
        return;
      }
      const shown = res.rows,
        inTarget = () => new Set((wlById(addSel.value) || { symbols: [] }).symbols);
      const m = r => r.metrics || {};
      const cols = [
        {
          k: 'symbol',
          h: 'Symbol',
          row: 1,
          get: r => r.symbol,
          f: r =>
            h('a', {
              href: '#/research',
              title: `Open ${r.symbol} in Instrument Research`,
              onclick: e => {
                e.preventDefault();
                openResearch(r.symbol);
              },
              text: r.symbol,
            }),
        },
        {
          k: 'status',
          h: 'Result',
          get: r => Object.keys(ROW_STATUS).indexOf(r.status),
          f: r => statusTag(r),
          title: 'Sort by result (matches first)',
        },
        { k: 'close', h: 'Close', num: 1, get: r => m(r).close, f: r => (m(r).close == null ? '—' : money(m(r).close, r.currency)) },
        { k: 'chg', h: 'Chg %', num: 1, get: r => m(r).change_pct, f: r => signed(m(r).change_pct) },
        { k: 'vol', h: 'Volume', num: 1, get: r => m(r).volume, f: r => big(m(r).volume) },
        {
          k: 'rvol',
          h: 'Rel. vol',
          num: 1,
          get: r => m(r).rvol,
          f: r => (m(r).rvol == null ? '—' : nf(m(r).rvol, 2) + '×'),
          title: 'Sort by relative volume (bar volume ÷ mean of the previous bars)',
        },
        { k: 'rsi', h: 'RSI', num: 1, get: r => m(r).rsi, f: r => (m(r).rsi == null ? '—' : nf(m(r).rsi, 1)) },
        { k: 'sma', h: 'vs SMA 50', num: 1, get: r => vsSma(m(r)), f: r => signed(vsSma(m(r))) },
        { k: 'trend', h: 'Trend', get: r => m(r).trend, f: r => trendEl(m(r).trend) },
        {
          k: 'vola',
          h: 'Vol. 20d',
          num: 1,
          get: r => m(r).volatility_20d,
          f: r => (m(r).volatility_20d == null ? '—' : nf(m(r).volatility_20d, 1) + '%'),
          title: 'Sort by annualised 20-day volatility',
        },
        { k: 'bar', h: 'Daily bar', get: r => r.evaluated_bar, f: r => r.evaluated_bar || '—' },
        {
          k: 'why',
          h: 'Checks',
          f: r =>
            r.checks.length
              ? h(
                  'details',
                  { class: 'why' },
                  h('summary', { text: `${r.checks.filter(c => c.pass === true).length}/${r.checks.length} pass` }),
                  h(
                    'ul',
                    {},
                    r.checks.map(c =>
                      h('li', {
                        class: c.pass === true ? 'up' : c.pass === false ? 'dn' : 'wn',
                        text: `${c.pass === true ? '✓' : c.pass === false ? '✕' : '?'} ${c.label}${
                          c.pass == null ? ' — not enough data' : ''
                        }`,
                      })
                    )
                  )
                )
              : r.reason
              ? h('span', { class: 'dim', title: r.reason, text: r.reason.length > 60 ? r.reason.slice(0, 59) + '…' : r.reason })
              : h('span', { class: 'dim', text: 'no filters' }),
        },
        {
          k: 'add',
          h: '',
          f: r => {
            const has = inTarget().has(r.symbol);
            return h('button', {
              class: 'btn sm',
              type: 'button',
              disabled: !lists.length || has,
              'aria-label': has ? `${r.symbol} is already in the selected watchlist` : `Add ${r.symbol} to the selected watchlist`,
              text: has ? 'Listed' : '+ Add',
              onclick: async e => {
                const b = e.target;
                b.disabled = true;
                try {
                  await wlAdd(addSel.value, r.symbol);
                  await wlLoad();
                  b.textContent = 'Listed';
                  addMsg.ok(`Added ${r.symbol} to “${(wlById(addSel.value) || {}).name}”.`);
                } catch (x) {
                  addMsg.err(x.message);
                  b.disabled = x.code === 'duplicate_symbol';
                  if (x.code === 'duplicate_symbol') b.textContent = 'Listed';
                }
              },
            });
          },
        },
      ];
      const st0 = S.scrSort || (S.scrSort = { k: 'status', desc: false, page: 0 });
      const matches = res.counts.match,
        csvMsg = msgLine();
      const csvBtn = h('button', {
        class: 'btn sm',
        type: 'button',
        text: '⤓ Export CSV',
        title: 'Download these results (all rows, every column) as a CSV file',
        onclick: async () => {
          csvBtn.disabled = true;
          try {
            await downloadFrom(`/screener/result.csv?key=${enc(res.key)}`, 'screener.csv');
            csvMsg.ok('CSV downloaded.');
          } catch (x) {
            csvMsg.err(
              x.status === 404 ? 'These results have expired on the server (kept 15 minutes). Scan again, then export.' : x.message
            );
          } finally {
            csvBtn.disabled = false;
          }
        },
      });
      resBox.replaceChildren(
        h('div', { class: 'row scr-export' }, csvBtn, csvMsg),
        scanSummary(res),
        matches === 0 && res.counts.evaluated
          ? note(
              'warn',
              h('b', { text: 'No symbol matched every filter. ' }),
              'Loosen a filter or choose a different universe. All evaluated symbols are listed below.'
            )
          : '',
        sortTable(cols, shown, { label: 'Screener results', page: 25, state: st0 })
      );
      addSel.onchange = () => {
        store.set('ws.scr.addto', addSel.value);
        renderResults(res);
      };
    }
    async function scan() {
      const { body, errs } = scrBody(st, caps);
      if (errs.length) {
        formErr.textContent = errs.join(' ');
        return;
      }
      formErr.textContent = '';
      scanBtn.disabled = true;
      cancelBtn.hidden = false;
      cancelBtn.disabled = false;
      progRow.hidden = false;
      prog.value = 0;
      progTxt.textContent = 'Starting scan…';
      const c = { dead: false };
      ctlScan.dead = false;
      const my = ++scanSeq.n;
      cancelBtn.onclick = async () => {
        cancelBtn.disabled = true;
        progTxt.textContent = 'Cancelling after the symbols already in progress…';
        if (c.id) {
          try {
            await api(`/jobs/${enc(c.id)}/cancel`, {});
          } catch {
            /* the scan finishes on its own */
          }
        }
      };
      try {
        const out = await runScan(
          body,
          j => {
            if (my !== scanSeq.n) return;
            const p = j.progress || { done: 0, total: 0 };
            prog.max = Math.max(1, p.total);
            prog.value = p.done;
            progTxt.textContent =
              j.status === 'queued'
                ? 'Queued behind another scan…'
                : `${p.done} of ${p.total} symbols · ${p.provider_requests || 0} downloads · ${p.cache_hits || 0} from cache`;
          },
          c
        );
        if (!out || my !== scanSeq.n || ctlScan.dead) return;
        S.scrLast = out.res;
        renderResults(out.res);
        progTxt.textContent = out.res ? `Done: ${out.res.counts.total} symbols in ${nf(out.res.duration_ms / 1000, 1)}s.` : 'Cancelled.';
      } catch (e) {
        if (my === scanSeq.n) {
          resBox.replaceChildren(errBox(e));
          progTxt.textContent = 'Scan failed.';
        }
      } finally {
        if (my === scanSeq.n) {
          scanBtn.disabled = false;
          cancelBtn.hidden = true;
        }
      }
    }
    const scanSeq = { n: 0 };
    if (S.scrLast) renderResults(S.scrLast);
    else
      resBox.replaceChildren(
        empty('No scan yet', 'Choose a universe and filters, then press Scan. With no filters every symbol that has data is listed.')
      );
  };

  /* ---------------------------------------------------------------- alerts */
  // Read-only condition alerts on completed daily bars. They are evaluated only on request (Evaluate now, or automatically
  // when this page opens and the last run is older than 15 minutes); there is no background loop, and nothing here can
  // place or change an order.
  const ALERT_TYPES = [
    ['price_above', 'Close above a price'],
    ['price_below', 'Close below a price'],
    ['price_cross_above', 'Close crosses above a price'],
    ['price_cross_below', 'Close crosses below a price'],
    ['rsi_above', 'RSI above a level'],
    ['rsi_below', 'RSI below a level'],
    ['sma_cross', 'SMA crossover'],
    ['ema_cross', 'EMA crossover'],
    ['price_cross_sma', 'Close crosses an SMA'],
    ['price_cross_ema', 'Close crosses an EMA'],
    ['bb_breakout', 'Bollinger Band breakout'],
    ['volume_vs_avg', 'Volume vs its average'],
  ];
  const ALERT_DEFAULTS = {
    price_above: { threshold: '' },
    price_below: { threshold: '' },
    price_cross_above: { threshold: '' },
    price_cross_below: { threshold: '' },
    rsi_above: { period: 14, threshold: 70 },
    rsi_below: { period: 14, threshold: 30 },
    sma_cross: { fast: 50, slow: 200, direction: 'up' },
    ema_cross: { fast: 12, slow: 26, direction: 'up' },
    price_cross_sma: { period: 50, direction: 'up' },
    price_cross_ema: { period: 20, direction: 'up' },
    bb_breakout: { period: 20, k: 2, side: 'upper' },
    volume_vs_avg: { period: 20, multiple: 2 },
  };
  const ALERT_PARAM = {
    threshold: 'Price',
    period: 'Period (bars)',
    fast: 'Fast period',
    slow: 'Slow period',
    direction: 'Direction',
    k: 'Multiplier (σ)',
    side: 'Band',
    multiple: 'Multiple of the average (×)',
  };
  const ALERT_CHOICE = {
    up: 'Crosses above',
    down: 'Crosses below',
    upper: 'Breaks above the upper band',
    lower: 'Breaks below the lower band',
  };
  // Key order is the default sort order: what needs attention first.
  const ALERT_STATUS = {
    triggered: ['⚑', 'Triggered', 'up'],
    invalid: ['✕', 'Invalid', 'dn'],
    insufficient_data: ['…', 'Insufficient data', 'wn'],
    active: ['●', 'Active', 'ok'],
    paused: ['❚❚', 'Paused', 'mu'],
    expired: ['⌛', 'Expired', 'mu'],
  };
  const alertTag = a => {
    const [g, l, k] = ALERT_STATUS[a.status] || ['?', a.status, 'mu'];
    return h('span', { class: `tag st ${k}`, title: a.problem || a.last_reason || l, text: `${g} ${l}` });
  };
  const fmtVals = v =>
    !v || !Object.keys(v).length
      ? '—'
      : Object.entries(v)
          .filter(([k]) => k !== 'threshold')
          .map(([k, x]) => `${k.replace(/_/g, ' ')} ${typeof x === 'number' ? (Math.abs(x) >= 1e5 ? big(x) : nf(x, 2)) : x}`)
          .join(' · ');
  const tzShort = tz => (!tz ? '' : tz.split('/').pop().replace(/_/g, ' '));
  async function downloadFrom(path, fallbackName) {
    // same-origin GET -> in-memory blob -> save dialog (no server-side file)
    const apiBase = (window.__API_BASE__ || '').replace(/\/$/, '');
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    const tid = ctrl ? setTimeout(() => ctrl.abort(), API_SLOW_TIMEOUT_MS) : null;
    let r;
    try {
      r = await fetch(apiBase + '/api/v2' + path, Object.assign({ credentials: 'include' }, ctrl ? { signal: ctrl.signal } : {}));
    } catch (err) {
      throw new Error(
        err && err.name === 'AbortError' ? 'Download timed out. Please try again.' : 'Network error: the server is unreachable.'
      );
    } finally {
      if (tid) clearTimeout(tid);
    }
    if (!r.ok) {
      let j = null;
      try {
        j = await r.json();
      } catch {
        /* not JSON */
      }
      const e = new Error((j && j.message) || `Download failed (${r.status})`);
      e.status = r.status;
      throw e;
    }
    const blob = await r.blob(),
      m = /filename="([^"]+)"/.exec(r.headers.get('Content-Disposition') || '');
    const a = h('a', { href: URL.createObjectURL(blob), download: (m && m[1]) || fallbackName, hidden: true });
    document.body.append(a);
    a.click();
    setTimeout(() => {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 2000);
    return r.headers.get('X-Backup-Warning') || '';
  }
  async function pollJob(id, onProgress, ctl) {
    for (;;) {
      let j;
      try {
        j = await api(`/jobs/${enc(id)}`);
      } catch (er) {
        if (er && er.status === 404) {
          const le = new Error('Job was lost (server restarted or expired) — run it again.');
          le.status = 404;
          throw le;
        }
        throw er;
      }
      if (onProgress) onProgress(j);
      if (['done', 'failed', 'cancelled', 'timeout'].includes(j.status)) return j;
      await sleep(600);
      if (ctl && ctl.dead) return null;
    }
  }
  function storageNote(d) {
    if (!d || d.durable !== false) return '';
    return note(
      'warn',
      h('b', { text: 'Storage on this server is not persistent. ' }),
      d.note,
      ' ',
      h('a', { href: '#/settings', text: 'Download a backup in Settings' }),
      '.'
    );
  }

  VIEWS.alerts = async root => {
    root.append(
      h('h1', { text: 'Alerts' }),
      h('p', {
        class: 'sub',
        text: 'Condition alerts on completed daily bars for any symbol. An alert only records a trigger here — it never places, changes or cancels an order. Alerts are evaluated when you press Evaluate now, and automatically when this page opens if the last run is more than 15 minutes old; nothing runs in the background.',
      })
    );
    const top = h('div', { class: 'c12 minw0' }, loading('Loading alerts…'));
    root.append(bento(top));
    let data;
    const reload = async () => {
      data = await api('/alerts?history=100');
      return data;
    };
    try {
      await reload();
    } catch (e) {
      top.replaceChildren(
        e && e.code === 'state_unreadable' ? recoverBox(e, () => render(), '/alerts/recover', 'alerts') : errBox(e, () => render())
      );
      return;
    }
    if (cur() !== 'alerts') return;
    const C = data.catalog.conditions,
      L = data.limits;
    const msg = msgLine(),
      runMsg = msgLine(),
      formBox = h('div', {}),
      listBox = h('div', {}),
      histBox = h('div', {}),
      runBox = h('div', { class: 'al-run' });
    const pend = store.get('ws.alert.prefill', null);
    store.set('ws.alert.prefill', null);
    const F = {
      editing: null,
      symbol: pend && typeof pend.symbol === 'string' ? pend.symbol.slice(0, 24) : S.symbol || '',
      type: 'price_above',
      params: { ...ALERT_DEFAULTS.price_above },
      frequency: 'once',
      note: '',
      expires_at: '',
    };

    // ---- create / edit form
    function renderForm() {
      const spec = C[F.type].params,
        isRsi = F.type.startsWith('rsi');
      const sym = h('input', {
        class: 'inp',
        id: 'al-sym',
        maxlength: '24',
        placeholder: 'e.g. AAPL, NSE:TCS',
        autocomplete: 'off',
        spellcheck: 'false',
        value: F.symbol,
        disabled: !!F.editing,
      });
      sym.addEventListener('input', () => {
        F.symbol = sym.value;
      });
      const typeSel = h(
        'select',
        { class: 'sel', id: 'al-type' },
        ALERT_TYPES.map(([v, l]) => h('option', { value: v, text: l }))
      );
      typeSel.value = F.type;
      typeSel.addEventListener('change', () => {
        F.type = typeSel.value;
        F.params = { ...ALERT_DEFAULTS[F.type] };
        renderForm();
        $('#al-type') && $('#al-type').focus();
      });
      const params = Object.entries(spec).map(([p, b]) => {
        const id = 'al-p-' + p,
          label = p === 'threshold' && isRsi ? 'RSI level' : ALERT_PARAM[p];
        let el;
        if (typeof b[0] === 'string') {
          el = h(
            'select',
            { class: 'sel', id },
            b.map(v => h('option', { value: v, text: ALERT_CHOICE[v] || v }))
          );
          el.value = String(F.params[p] ?? b[0]);
          el.addEventListener('change', () => {
            F.params[p] = el.value;
          });
        } else {
          el = h('input', {
            class: 'inp',
            id,
            type: 'number',
            inputmode: 'decimal',
            step: ['period', 'fast', 'slow'].includes(p) ? '1' : 'any',
            min: String(b[0]),
            max: String(b[1]),
            value: String(F.params[p] ?? ''),
            placeholder: p === 'threshold' && !isRsi ? 'e.g. 150' : '',
          });
          el.addEventListener('input', () => {
            F.params[p] = el.value;
          });
        }
        return h('div', { class: 'fld' }, h('label', { for: id, text: label }), el);
      });
      const freq = h(
        'select',
        { class: 'sel', id: 'al-freq' },
        h('option', { value: 'once', text: 'Once, then wait to be re-armed' }),
        h('option', { value: 'repeat', text: 'Every new occurrence (max once per daily bar)' })
      );
      freq.value = F.frequency;
      freq.addEventListener('change', () => {
        F.frequency = freq.value;
      });
      const noteIn = h('input', {
        class: 'inp',
        id: 'al-note',
        maxlength: String(L.note_max_length),
        placeholder: 'Optional note',
        value: F.note,
        autocomplete: 'off',
      });
      noteIn.addEventListener('input', () => {
        F.note = noteIn.value;
      });
      const exp = h('input', { class: 'inp', id: 'al-exp', type: 'date', value: F.expires_at });
      exp.addEventListener('change', () => {
        F.expires_at = exp.value;
      });
      const fld = (id, label, el, hint, wide) =>
        h(
          'div',
          { class: 'fld' + (wide ? ' al-fld-wide' : '') },
          h('label', { for: id, text: label }),
          el,
          hint ? h('span', { class: 'dim scr-hint', text: hint }) : ''
        );
      const submit = h('button', { class: 'btn pri', type: 'submit', text: F.editing ? 'Save changes' : 'Create alert' });
      const cancel = F.editing
        ? h('button', {
            class: 'btn',
            type: 'button',
            text: 'Cancel edit',
            onclick: () => {
              Object.assign(F, { editing: null, symbol: S.symbol || '', note: '', expires_at: '' });
              msg.clear();
              renderForm();
            },
          })
        : '';
      formBox.replaceChildren(
        h(
          'form',
          {
            class: 'al-form',
            'aria-label': F.editing ? 'Edit alert' : 'New alert',
            onsubmit: e => {
              e.preventDefault();
              saveAlert();
            },
          },
          h(
            'div',
            { class: 'al-grid' },
            fld('al-sym', 'Symbol', sym, F.editing ? 'The symbol of an existing alert cannot change.' : ''),
            fld('al-type', 'Condition', typeSel),
            ...params,
            fld('al-freq', 'Trigger', freq, null, true),
            fld('al-note', 'Note', noteIn, null, true),
            fld('al-exp', 'Expires on (optional)', exp, 'Within one year.')
          ),
          h('div', { class: 'row', style: 'margin-top:10px' }, submit, cancel),
          msg
        )
      );
    }
    function condFromForm() {
      // same bounds as the server; the server validates again
      const spec = C[F.type].params,
        cond = { type: F.type },
        errs = [];
      for (const [p, b] of Object.entries(spec)) {
        const v = F.params[p];
        if (typeof b[0] === 'string') {
          if (!b.includes(v)) errs.push(`Choose a ${ALERT_PARAM[p].toLowerCase()}.`);
          cond[p] = v;
          continue;
        }
        const x = Number(v),
          label = p === 'threshold' && F.type.startsWith('rsi') ? 'RSI level' : ALERT_PARAM[p];
        if (v === '' || v == null || !isFinite(x)) {
          errs.push(`${label} must be a number.`);
          continue;
        }
        if (['period', 'fast', 'slow'].includes(p) && !Number.isInteger(x)) {
          errs.push(`${label} must be a whole number.`);
          continue;
        }
        if (x < b[0] || x > b[1] || (p === 'threshold' && F.type.startsWith('price') && x <= 0)) {
          errs.push(
            `${label} must be between ${b[0]} and ${b[1]}${p === 'threshold' && F.type.startsWith('price') ? ' and above 0' : ''}.`
          );
          continue;
        }
        cond[p] = x;
      }
      if (cond.fast != null && cond.slow != null && cond.fast >= cond.slow)
        errs.push('The fast period must be shorter than the slow period.');
      return { cond, errs };
    }
    async function saveAlert() {
      const { cond, errs } = condFromForm();
      if (!F.editing && !F.symbol.trim()) errs.unshift('Enter a symbol.');
      if (errs.length) {
        msg.err(errs.join(' '));
        return;
      }
      try {
        if (F.editing) {
          const a = await api(
            `/alerts/${enc(F.editing.id)}`,
            { condition: cond, frequency: F.frequency, note: F.note, expires_at: F.expires_at || null, revision: F.editing.revision },
            'PUT'
          );
          msg.ok(`Saved: ${a.symbol} · ${a.description}.`);
        } else {
          const a = await api('/alerts', {
            symbol: F.symbol.trim(),
            condition: cond,
            frequency: F.frequency,
            note: F.note,
            expires_at: F.expires_at || null,
          });
          msg.ok(`Created: ${a.symbol} · ${a.description}. It is checked on the next evaluation.`);
        }
        Object.assign(F, { editing: null, symbol: S.symbol || '', note: '', expires_at: '' });
        await reload();
        renderForm();
        renderList();
        renderHist();
      } catch (x) {
        msg.err(x.message);
        if (x.code === 'stale_revision') {
          await reload();
          renderList();
        }
      }
    }
    function editAlert(a) {
      Object.assign(F, {
        editing: a,
        symbol: a.symbol,
        type: a.condition.type,
        params: { ...a.condition },
        frequency: a.frequency,
        note: a.note,
        expires_at: a.expires_at || '',
      });
      delete F.params.type;
      msg.clear();
      renderForm();
      const t = $('#al-type');
      if (t) {
        t.scrollIntoView({ block: 'center' });
        t.focus();
      }
    }

    // ---- list
    const act = async (fn, okText) => {
      try {
        await fn();
        runMsg.ok(okText);
        await reload();
        renderList();
        renderHist();
      } catch (x) {
        runMsg.err(x.message);
        if (x.status === 409) {
          await reload();
          renderList();
        }
      }
    };
    function actions(a) {
      const box = h('div', { class: 'btn-group al-acts' });
      const del = h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Delete…',
        'aria-label': `Delete alert ${a.symbol} ${a.description}`,
      });
      del.addEventListener('click', () => {
        box.replaceChildren(
          h('span', { class: 'dim', text: 'Delete? ' }),
          h('button', {
            class: 'btn sm',
            type: 'button',
            text: 'Yes, delete',
            onclick: () =>
              act(
                () => api(`/alerts/${enc(a.id)}?revision=${a.revision}`, undefined, 'DELETE'),
                `Deleted the ${a.symbol} alert. Its past triggers stay in the history.`
              ),
          }),
          h('button', {
            class: 'btn sm',
            type: 'button',
            text: 'Keep',
            onclick: () => {
              box.replaceWith(actions(a));
            },
          })
        );
        box.querySelector('button').focus();
      });
      box.append(
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Edit',
          'aria-label': `Edit alert ${a.symbol} ${a.description}`,
          onclick: () => editAlert(a),
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: a.enabled ? 'Pause' : 'Resume',
          'aria-label': `${a.enabled ? 'Pause' : 'Resume'} alert ${a.symbol} ${a.description}`,
          onclick: () =>
            act(
              () => api(`/alerts/${enc(a.id)}`, { enabled: !a.enabled, revision: a.revision }, 'PUT'),
              a.enabled ? 'Paused.' : 'Resumed.'
            ),
        }),
        a.fired
          ? h('button', {
              class: 'btn sm',
              type: 'button',
              text: 'Re-arm',
              'aria-label': `Re-arm alert ${a.symbol} ${a.description}`,
              onclick: () =>
                act(
                  () => api(`/alerts/${enc(a.id)}/rearm`, { revision: a.revision }),
                  'Re-armed: it will be checked again on the next evaluation.'
                ),
            })
          : '',
        del
      );
      return box;
    }
    function renderList() {
      const rows = data.alerts;
      const lr = data.last_run;
      runBox.replaceChildren(
        h(
          'span',
          {
            class: 'badge b-historical',
            title: 'Alerts use completed daily bars from the history provider; never live or intraday prices',
          },
          '▤ Historical · completed daily bars'
        ),
        ' ',
        lr
          ? h('span', {
              class: 'dim',
              text: `Last evaluated ${tsLocal(lr.at)} · ${lr.alerts} alert${lr.alerts === 1 ? '' : 's'} on ${lr.symbols} symbol${
                lr.symbols === 1 ? '' : 's'
              } · ${lr.triggered} triggered · ${lr.provider_requests} download${lr.provider_requests === 1 ? '' : 's'}, ${
                lr.cache_hits
              } from cache${lr.status !== 'complete' ? ` · ${lr.status}` : ''}${
                lr.changed_meanwhile ? ` · ${lr.changed_meanwhile} edited during the run (not applied)` : ''
              }`,
            })
          : h('span', { class: 'dim', text: 'Not evaluated yet.' })
      );
      if (!rows.length) {
        listBox.replaceChildren(empty('No alerts yet', 'Create one above, or use Alert… on a row in Watchlists.'));
        return;
      }
      const cols = [
        {
          k: 'symbol',
          h: 'Symbol',
          row: 1,
          get: r => r.symbol,
          f: r =>
            h('a', {
              href: '#/research',
              title: `Open ${r.symbol} in Instrument Research`,
              onclick: e => {
                e.preventDefault();
                openResearch(r.symbol);
              },
              text: r.symbol,
            }),
        },
        {
          k: 'cond',
          h: 'Condition',
          get: r => r.description,
          f: r =>
            h(
              'div',
              { class: 'al-cond' },
              h('span', { text: r.description }),
              h('span', {
                class: 'dim',
                text:
                  (r.frequency === 'once' ? 'Once' : 'Repeat') +
                  (r.expires_at ? ` · expires ${r.expires_at}` : '') +
                  (r.note ? ` · ${r.note}` : ''),
              }),
              r.problem ? h('span', { class: 'dn', text: r.problem }) : ''
            ),
        },
        { k: 'status', h: 'Status', get: r => Object.keys(ALERT_STATUS).indexOf(r.status), f: r => alertTag(r) },
        {
          k: 'val',
          h: 'Last value',
          f: r =>
            r.last_result && r.last_result !== 'ok' && r.last_result !== 'insufficient_data'
              ? h('span', { class: 'dn', title: r.last_reason || '', text: r.last_result.replace(/_/g, ' ') })
              : h('span', { title: r.last_reason || '', text: fmtVals(r.last_values) }),
        },
        {
          k: 'bar',
          h: 'Data bar',
          get: r => r.last_data_bar,
          f: r =>
            r.last_data_bar
              ? h('span', {
                  title: `Completed daily bar, exchange-local date (${r.timezone})`,
                  text: `${r.last_data_bar} · ${tzShort(r.timezone)}`,
                })
              : '—',
        },
        {
          k: 'evald',
          h: 'Last evaluated',
          get: r => r.last_evaluated_at,
          f: r =>
            r.last_evaluated_at
              ? h('span', { title: tsLocal(r.last_evaluated_at), text: tsShort(r.last_evaluated_at) })
              : h('span', { class: 'dim', title: r.last_reason || '', text: r.last_reason ? 'not checked' : 'not yet' }),
        },
        {
          k: 'trig',
          h: 'Last triggered',
          get: r => r.last_triggered_at,
          f: r =>
            r.last_triggered_at
              ? h('span', {
                  title: `Bar ${r.last_triggered_bar}; triggered ${r.trigger_count} time${r.trigger_count === 1 ? '' : 's'}`,
                  text: `${r.last_triggered_bar} (${r.trigger_count}×)`,
                })
              : '—',
        },
        { k: 'act', h: '', f: r => actions(r) },
      ];
      listBox.replaceChildren(
        sortTable(cols, rows, { label: 'Alerts', page: 25, state: S.alSort || (S.alSort = { k: 'status', desc: false, page: 0 }) })
      );
    }
    function renderHist() {
      const rows = data.history.map(x => ({ ...x, symbol: x.symbol }));
      const clear = h('button', { class: 'btn sm', type: 'button', text: 'Clear history…', disabled: !rows.length });
      const bar = h('div', { class: 'row al-histbar' }, clear);
      clear.addEventListener('click', () => {
        bar.replaceChildren(
          h('span', { class: 'dim', text: `Delete all ${rows.length} history entries? This cannot be undone. ` }),
          h('button', {
            class: 'btn sm',
            type: 'button',
            text: 'Yes, clear',
            onclick: () => act(() => api('/alerts/history', undefined, 'DELETE'), 'History cleared.'),
          }),
          h('button', { class: 'btn sm', type: 'button', text: 'Keep', onclick: () => renderHist() })
        );
        bar.querySelector('button').focus();
      });
      if (!rows.length) {
        histBox.replaceChildren(bar, empty('No triggers yet', 'When an alert triggers it is recorded here with the bar it describes.'));
        return;
      }
      const cols = [
        { k: 'at', h: 'Triggered', get: r => r.triggered_at, f: r => tsLocal(r.triggered_at) },
        { k: 'bar', h: 'Daily bar', get: r => r.bar, f: r => `${r.bar} · ${tzShort(r.timezone)}` },
        { k: 'symbol', h: 'Symbol', row: 1, get: r => r.symbol, f: r => r.symbol },
        { k: 'desc', h: 'Condition', get: r => r.description, f: r => r.description },
        { k: 'vals', h: 'Values', f: r => fmtVals(r.values) },
      ];
      histBox.replaceChildren(bar, sortTable(cols, rows, { label: 'Alert history', page: 25, state: { k: 'at', desc: true, page: 0 } }));
    }

    // ---- evaluation
    const evalBtn = h('button', { class: 'btn pri', type: 'button', text: 'Evaluate now' }),
      prog = h('progress', { max: '1', value: '0', class: 'scr-prog', hidden: true, 'aria-label': 'Evaluation progress' });
    const ctl = { dead: false };
    window.addEventListener(
      'hashchange',
      () => {
        ctl.dead = true;
      },
      { once: true }
    );
    async function evaluate(auto) {
      evalBtn.disabled = true;
      prog.hidden = false;
      prog.value = 0;
      runMsg.clear();
      try {
        const j0 = await api('/alerts/evaluate', {});
        const j = await pollJob(
          j0.id,
          x => {
            const p = x.progress || {};
            prog.max = Math.max(1, p.total || 1);
            prog.value = p.done || 0;
            runMsg.className = 'wl-msg';
            runMsg.textContent =
              x.status === 'queued'
                ? 'Queued behind a screener scan…'
                : `Checking ${p.done || 0} of ${p.total || 0} symbols · ${p.provider_requests || 0} downloads · ${
                    p.cache_hits || 0
                  } from cache`;
          },
          ctl
        );
        if (!j || ctl.dead) return;
        if (j.status === 'failed' || j.status === 'timeout') throw new Error(j.error || 'The evaluation did not finish.');
        await reload();
        renderList();
        renderHist();
        const lr = data.last_run;
        if (lr)
          runMsg.ok(
            `${auto ? 'Evaluated automatically' : 'Evaluated'}: ${lr.triggered} triggered${
              lr.skipped ? `, ${lr.skipped} not checked (limits)` : ''
            }${lr.errors ? `, ${lr.errors} with data errors` : ''}.`
          );
      } catch (x) {
        if (!ctl.dead) runMsg.err(x.message);
      } finally {
        if (!ctl.dead) {
          evalBtn.disabled = false;
          prog.hidden = true;
        }
      }
    }
    evalBtn.addEventListener('click', () => evaluate(false));

    top.replaceChildren(
      storageNote(data.durability),
      panel(
        F.editing ? 'Edit alert' : 'New alert',
        formBox,
        `Up to ${L.max_alerts} alerts, ${L.max_per_symbol} per symbol. A duplicate (same symbol and condition) is refused.`
      ),
      panel(
        'Your alerts',
        [h('div', { class: 'row al-toolbar' }, evalBtn, prog, runBox), runMsg, listBox],
        'Rules: each alert is checked on completed daily bars only (a bar still trading is ignored); every new bar since its last check is examined, up to 10. It triggers at most once per bar. “Above/below” alerts trigger when the condition becomes true and re-arm only after it has been false on a later bar; crossings and breakouts trigger on the bar they happen. “Once” alerts stop after their first trigger until you re-arm them.',
        null,
        'minw0'
      ),
      panel(
        'Trigger history',
        histBox,
        `The latest ${L.history_max} triggers are kept. Times are your local time; daily bars are exchange-local dates.`,
        null,
        'minw0'
      )
    );
    renderForm();
    renderList();
    renderHist();
    if (pend && pend.symbol) {
      const t = $('#al-type');
      if (t) t.focus();
    }
    const evaluable = data.alerts.some(
      a => ['active', 'insufficient_data'].includes(a.status) || (a.status === 'triggered' && a.frequency === 'repeat')
    );
    const stale = !data.last_run || Date.now() - new Date(data.last_run.at).getTime() > 15 * 60 * 1000;
    if (evaluable && stale && (!S.alAutoAt || Date.now() - S.alAutoAt > 15 * 60 * 1000)) {
      S.alAutoAt = Date.now();
      evaluate(true);
    }
  };

  function getActiveJob() {
    if (S.activeJob && S.activeJob.id) return S.activeJob;
    try {
      const raw = JSON.parse(sessionStorage.getItem('ws.activeJob') || 'null');
      if (raw && raw.id && raw.symbol) {
        S.activeJob = raw;
        return raw;
      }
    } catch {
      /* ignore */
    }
    return null;
  }
  function setActiveJob(job) {
    S.activeJob = job || null;
    try {
      if (job) sessionStorage.setItem('ws.activeJob', JSON.stringify(job));
      else sessionStorage.removeItem('ws.activeJob');
    } catch {
      /* ignore */
    }
  }
  function clearActiveJob(expectedId) {
    if (expectedId) {
      const curJob = getActiveJob();
      if (!curJob || curJob.id !== expectedId) return;
    }
    setActiveJob(null);
  }

  VIEWS.forecast = async root => {
    const fcState = forecastFeatureState(),
      fcBlocked = fcState !== 'enabled';
    root.append(
      h('h1', { text: 'Forecast Lab' }),
      h('p', {
        class: 'sub',
        text: 'Experimental next-trading-day model comparisons against naive baselines on held-out days. Empirical benchmark testing has not demonstrated superiority over naive persistence baselines.',
      })
    );
    if (fcState === 'disabled') {
      root.append(note('warn', h('b', { text: 'Disabled on cloud production host. ' }), S.meta.forecasting.reason));
    } else if (fcState === 'unknown') {
      root.append(
        META_STATE.status === 'error'
          ? errBox(META_STATE.error || new Error('Could not verify server capabilities (/api/v2/meta).'), retryMetaAndRender)
          : note('warn', h('b', { text: 'Capabilities unverified. ' }), 'Waiting for /api/v2/meta before enabling forecast submission.')
      );
    }
    if (!S.symbol) {
      root.append(needSymbol());
      return;
    }
    const out = h('div', {}),
      status = h('div', {}),
      cancelMsg = h('div', { role: 'status' }); // apart from `status`, which every poll redraws
    const runBtn = h('button', {
      class: 'btn pri',
      id: 'run',
      type: 'submit',
      disabled: fcBlocked,
      text: fcState === 'disabled' ? 'Local Model Lab Only' : fcState === 'unknown' ? 'Capabilities Unavailable' : 'Run Experimental Model',
    });
    const cancelBtn = h('button', { class: 'btn', id: 'cancel', type: 'button', text: 'Cancel', disabled: true });
    const form = h(
      'form',
      {
        class: 'row',
        onsubmit: async e => {
          e.preventDefault();
          if (!fcBlocked) run();
        },
      },
      h(
        'div',
        { class: 'fld' },
        h('label', { for: 'fp', text: 'History for training' }),
        h(
          'select',
          { class: 'sel', id: 'fp' },
          ['1y', '2y', '5y'].map(p => h('option', { value: p, selected: p === prefs.fperiod, text: p }))
        )
      ),
      h(
        'div',
        { class: 'fld' },
        h('label', { for: 'fe', text: 'LSTM epochs (if training)' }),
        h('input', { class: 'inp', id: 'fe', type: 'number', min: 1, max: 200, value: prefs.epochs, style: 'width:90px' })
      ),
      h(
        'label',
        { class: 'row', style: 'align-items:center;gap:4px' },
        h('input', { type: 'checkbox', id: 'fw' }),
        'Also run walk-forward (slower)'
      ),
      runBtn,
      cancelBtn
    );
    const classic = $('#classic-form');
    const classicBox =
      fcState === 'enabled' && classic
        ? h(
            'details',
            {},
            h('summary', { text: 'Classic full report (server-rendered; includes CSV/PDF export and the gated trade flow)' }),
            classic.content.cloneNode(true)
          )
        : '';
    root.append(
      bento(
        panel(
          `Run for ${S.symbol}`,
          [form, status, cancelMsg],
          'Experimental diagnostic only — not validated predictive guidance.',
          null,
          'c12'
        )
      ),
      out,
      classicBox
    );
    const tk = $('input[name=ticker]', root);
    if (tk) tk.value = S.symbol;
    const ct = $('input[name=csrf_token]', root);
    if (ct && CSRF()) ct.value = CSRF();
    if (S.forecast) renderForecast(out, S.forecast);
    else if (S.forecastExpired && S.forecastExpired.symbol === S.symbol)
      // say so instead of silently dropping it
      out.append(
        note(
          'warn',
          `Your previous ${S.symbol} forecast is no longer held by the server (results are kept in memory and are lost when the server restarts or the cache rotates). Run it again to recompute; nothing is shown from the old run.`
        )
      );

    async function trackJob(jobId, reqSym, runSeq, startedAt) {
      runBtn.disabled = true;
      cancelBtn.disabled = false;
      let ended = false;
      cancelBtn.onclick = async () => {
        cancelBtn.disabled = true;
        try {
          const r = await api(`/jobs/${jobId}/cancel`, {});
          if (!ended)
            cancelMsg.replaceChildren(
              note('warn', r.cancel_requested ? r.note : 'This run has already ended, so there was nothing to cancel.')
            );
        } catch (er) {
          if (ended) return;
          cancelMsg.replaceChildren(
            note(
              'err',
              h('b', { text: 'Not cancelled. ' }),
              `${(er && er.message) || 'Unknown error.'} The run continues; press Cancel to try again.`
            )
          );
          cancelBtn.disabled = false;
        }
      };
      let j;
      try {
        j = await poll(jobId, status, startedAt);
      } finally {
        ended = true;
        cancelMsg.replaceChildren();
      }
      if (j && j.status === '__detached__') return;
      if (runSeq !== _forecastRunSeq || S.symbol !== reqSym || isSignedOut() || !status.isConnected) return;
      if (j.status !== 'done') {
        clearActiveJob(jobId);
        throw new Error(j.status === 'cancelled' ? 'Cancelled.' : j.error || 'Forecast failed.');
      }
      const resultPayload = await api(`/forecast/result?key=${encodeURIComponent(j.result_key)}`);
      clearActiveJob(jobId); // only once the result is here: a failed request must not lose a finished forecast
      if (runSeq !== _forecastRunSeq || S.symbol !== reqSym || isSignedOut()) return;
      S.fkey = j.result_key;
      S.forecastExpired = null;
      S.forecast = resultPayload;
      _forecastRestoredKey = j.result_key;
      status.replaceChildren();
      try {
        sessionStorage.setItem('ws.fkey', JSON.stringify({ symbol: reqSym, key: S.fkey }));
      } catch {
        /* private mode */
      }
      if (cur() === 'forecast') {
        if (out.isConnected) renderForecast(out, S.forecast);
        else render();
      } else if (FORECAST_VIEWS.has(cur())) render();
    }

    async function resumeIfActive() {
      const aj = getActiveJob();
      if (!aj || aj.symbol !== S.symbol || fcBlocked || isSignedOut()) return;
      const reqSym = S.symbol;
      const runSeq = ++_forecastRunSeq;
      ++_forecastRestoreSeq;
      status.replaceChildren(loading('Resuming active forecast job…'));
      try {
        await trackJob(aj.id, reqSym, runSeq, aj.t0 || Date.now());
      } catch (e) {
        if (e && e.status === 404) {
          clearActiveJob(aj.id);
          restoreSavedForecast();
        } // the lost job no longer blocks the last saved forecast
        if (runSeq === _forecastRunSeq && S.symbol === reqSym && !isSignedOut() && status.isConnected)
          status.replaceChildren(errBox(e, getActiveJob() ? resumeIfActive : null));
      } finally {
        if (runSeq === _forecastRunSeq && S.symbol === reqSym && !isSignedOut() && status.isConnected) {
          runBtn.disabled = fcBlocked;
          cancelBtn.disabled = true;
        }
      }
    }
    resumeIfActive();

    async function run() {
      const reqSym = S.symbol;
      const runSeq = ++_forecastRunSeq,
        t0 = Date.now();
      ++_forecastRestoreSeq;
      _forecastRestoredKey = null;
      let activeJobId = null;
      prefs.fperiod = $('#fp').value;
      prefs.epochs = Number($('#fe').value) || 15;
      store.set('ws.prefs', prefs);
      runBtn.disabled = true;
      out.replaceChildren();
      status.replaceChildren(loading('Submitting…'));
      try {
        const job = await api('/forecast', { symbol: reqSym, period: prefs.fperiod, epochs: prefs.epochs, walk_forward: $('#fw').checked });
        if (runSeq !== _forecastRunSeq || S.symbol !== reqSym || isSignedOut()) return;
        activeJobId = job.id;
        setActiveJob({ id: job.id, symbol: reqSym, t0 });
        if (!status.isConnected) return;
        await trackJob(job.id, reqSym, runSeq, t0);
      } catch (e) {
        if (activeJobId && e && e.status === 404) clearActiveJob(activeJobId);
        if (runSeq === _forecastRunSeq && S.symbol === reqSym && !isSignedOut() && status.isConnected)
          status.replaceChildren(errBox(e, getActiveJob() ? resumeIfActive : null));
      } finally {
        if (runSeq === _forecastRunSeq && S.symbol === reqSym && !isSignedOut() && status.isConnected) {
          runBtn.disabled = fcBlocked;
          cancelBtn.disabled = true;
        }
      }
    }
  };
  async function poll(id, box, t0Start) {
    const t0 = t0Start || Date.now(),
      maxWaitMs = 15 * 60 * 1000;
    let consecutiveErrs = 0;
    for (;;) {
      if (!box.isConnected) return { status: '__detached__' };
      let j;
      try {
        j = await api(`/jobs/${id}`);
        consecutiveErrs = 0;
      } catch (er) {
        if (er && er.status === 404) {
          const le = new Error('Job was lost (server restarted or expired) — run it again.');
          le.status = 404;
          throw le;
        }
        if (er && (er.status === 401 || er.status === 403)) throw er;
        consecutiveErrs += 1;
        if (consecutiveErrs >= 4) throw er;
        if (!box.isConnected) return { status: '__detached__' };
        box.replaceChildren(
          h(
            'div',
            {},
            h('span', { class: 'spin' }),
            `Connection hiccup (${er && er.message ? er.message : 'retry'}) — retrying (${consecutiveErrs}/3)… · ${Math.round(
              (Date.now() - t0) / 1000
            )}s`
          )
        );
        await new Promise(r => setTimeout(r, 500 * consecutiveErrs));
        continue;
      }
      if (!box.isConnected) return { status: '__detached__' };
      box.replaceChildren(h('div', {}, h('span', { class: 'spin' }), `${j.status}: ${j.stage} · ${Math.round((Date.now() - t0) / 1000)}s`));
      if (['done', 'failed', 'cancelled', 'timeout'].includes(j.status)) return j;
      if (Date.now() - t0 > maxWaitMs) throw new Error('Timed out waiting for background job.');
      await new Promise(r => setTimeout(r, 1500));
    }
  }
  // Shown before any forecast price: how this forecast did against "tomorrow's close = today's close" on held-out days.
  const verdictNote = f =>
    note(f.evaluation.beats_naive ? 'ok' : 'warn', h('b', { text: f.evaluation.verdict || f.evaluation.conclusion }));
  function renderForecast(root, f) {
    root.replaceChildren();
    const cur0 = f.target.currency || '',
      [k, g] = dir(f.pct_change);
    const iv = f.interval,
      e = iv.evaluation || {};
    const ivEl =
      iv.status === 'ok'
        ? h(
            'div',
            {},
            h('div', { class: 'v num', text: `${nf(iv.low)} – ${nf(iv.high)}` }),
            h('div', {
              class: 'dim',
              text: `Nominal ${Math.round(iv.nominal_coverage * 100)}%. Calibrated on the ${
                iv.calibration.n
              } most recent out-of-sample residuals (ending ${iv.calibration.end}); every one is dated before the forecast target.`,
            }),
            h('div', {
              class: 'dim',
              text: `Historical coverage of this same procedure: ${nf(e.observed_coverage * 100, 0)}% observed over ${
                e.n_evaluated
              } past days (${e.evaluation_period.start} → ${e.evaluation_period.end}) — ${
                e.assessment
              }. This describes the method; it does not validate this particular interval.`,
            }),
            h('div', { class: 'dim', text: iv.caveat })
          )
        : h(
            'div',
            {},
            h('b', { text: 'Insufficient evaluation data' }),
            h('div', { class: 'dim', text: iv.message || 'An interval cannot be reliably estimated.' })
          );

    const chartBox = h('div', {});
    const explainerCard = h(
      'div',
      { class: 'grid g3', style: 'margin-top:14px' },
      h(
        'div',
        { class: 'metric' },
        h('div', { class: 'l', text: 'Last close (observed)' }),
        h('div', { class: 'v', text: money(f.last_close, cur0) }),
        h('div', { class: 'dim dim-xs-mt', text: `The market close of ${f.as_of_bar}. Not a model output.` })
      ),
      h(
        'div',
        { class: 'metric' },
        h('div', { class: 'l', text: 'Forecast (model estimate)' }),
        h('div', { class: 'v', text: money(f.final_price, cur0) }),
        h('div', {
          class: 'dim dim-xs-mt',
          text: `Next trading day, ${pct(f.pct_change)} from the last close. The real close can differ widely.`,
        })
      ),
      h(
        'div',
        { class: 'metric' },
        h('div', { class: 'l', text: 'Prediction interval (uncertainty)' }),
        h('div', { class: 'v', text: iv && iv.status === 'ok' ? `${money(iv.low, cur0)} – ${money(iv.high, cur0)}` : 'Insufficient data' }),
        h('div', {
          class: 'dim dim-xs-mt',
          text: `Nominal ${cov(iv)} coverage, calibrated on past forecast errors without assuming a normal distribution.`,
        })
      )
    );

    const forecastVisualTile = panel(
      `Recent closes and next-day forecast (${S.symbol})`,
      [chartBox, explainerCard],
      `As of bar ${f.as_of_bar}. Horizon: ${f.horizon} (${f.target.lstm}).`,
      null,
      'c12'
    );

    setTimeout(() => {
      const evSeries = f.evaluation && f.evaluation.series ? f.evaluation.series.slice(-25) : [];
      if (evSeries.length) {
        const labels = [...evSeries.map(s => s.date), 'Next day']; // axis labels are cut at 10 chars
        const actualData = [...evSeries.map(s => s.actual), null];
        const ensembleData = [...evSeries.map((s, idx) => (idx === evSeries.length - 1 ? s.actual : null)), f.final_price];
        const series = [
          { name: 'Observed close', color: 'var(--tx)', data: actualData, width: 2 },
          { name: `${f.model_label} forecast (◆)`, color: 'var(--acc)', data: ensembleData, width: 2, dash: [4, 3] },
        ];
        if (f.components) {
          if (f.components.linear_regression != null) {
            series.push({
              name: 'Linear regression',
              color: 'var(--c2)',
              data: [...evSeries.map((s, idx) => (idx === evSeries.length - 1 ? s.actual : null)), f.components.linear_regression],
              dash: [2, 3],
            });
          }
          if (f.components.lstm != null) {
            series.push({
              name: 'LSTM',
              color: 'var(--c1)',
              data: [...evSeries.map((s, idx) => (idx === evSeries.length - 1 ? s.actual : null)), f.components.lstm],
              dash: [2, 3],
            });
          }
        }
        const ranges =
          iv && iv.status === 'ok'
            ? [{ i: labels.length - 1, lo: iv.low, hi: iv.high, name: `Prediction interval (${cov(iv)})`, color: 'var(--acc)' }]
            : [];
        lineChart(chartBox, {
          labels,
          ranges,
          height: 240,
          aria: `Recent actual closes and model forecast target for ${S.symbol}`,
          markers: [
            { i: evSeries.length - 1, y: f.last_close, glyph: '●', color: 'var(--tx)' },
            { i: labels.length - 1, y: f.final_price, glyph: '◆', color: 'var(--acc)' },
          ],
          series,
        });
      }
    }, 0);

    root.append(
      bento(
        h('div', { class: 'c12' }, verdictNote(f)),
        h(
          'div',
          { class: 'hero-card c12' },
          h(
            'div',
            { class: 'hero-main' },
            h(
              'div',
              { class: 'row', style: 'align-items:center;gap:8px' },
              h('span', { class: 'hero-sym', text: `${S.symbol} next trading day: ${f.model_label} forecast` }),
              h('span', { class: 'tag', text: f.horizon })
            ),
            h(
              'div',
              { class: 'hero-price-row' },
              h('span', { class: 'hero-px', text: money(f.final_price, cur0) }),
              h('span', { class: 'hero-chg ' + k }, g, ' ', pct(f.pct_change))
            ),
            h(
              'div',
              { class: 'dim fs-xs' },
              `${f.model_label} model estimate, generated ${tsLocal(f.generated_ts)}. Not an observed price.`
            )
          ),
          h(
            'div',
            { class: 'hero-stats' },
            h(
              'div',
              { class: 'hero-stat' },
              h('div', { class: 'l', text: 'Last completed bar' }),
              h('div', { class: 'v', text: `${money(f.last_close, cur0)}` }),
              h('div', { class: 'dim fs-xs' }, f.as_of_bar)
            ),
            h('div', { class: 'hero-stat' }, h('div', { class: 'l', text: 'Target' }), h('div', { class: 'v', text: f.target.lstm })),
            h('div', { class: 'hero-stat' }, h('div', { class: 'l', text: 'Provider' }), h('div', { class: 'v', text: f.data_provider })),
            h(
              'div',
              { class: 'hero-stat' },
              h('div', { class: 'l', text: 'Beat naive?' }),
              h('div', { class: 'v', text: f.evaluation.beats_naive ? 'Yes' : 'No' })
            )
          )
        ),
        forecastVisualTile,
        f.dropped_partial_bar
          ? h(
              'div',
              { class: 'c12' },
              note('', `The ${f.dropped_partial_bar} bar belongs to a session that was still open, so it was excluded from modelling.`)
            )
          : '',
        panel(
          'Components & uncertainty',
          [
            table(
              [
                { h: 'Model', f: r => r[0] },
                { h: 'Predicted close', num: 1, f: r => nf(r[1]) },
                { h: 'vs last close', num: 1, f: r => pct((r[1] / f.last_close - 1) * 100) },
                { h: 'Weight', num: 1, f: r => nf((f.weights_used[r[2]] || 0) * 100, 0) + '%' },
              ],
              Object.entries(f.components).map(([n, v]) => [modelName(n), v, n])
            ),
            h('div', { style: 'height:10px' }),
            h('div', { class: 'l mu', text: 'Prediction interval' }),
            ivEl,
            note(
              '',
              'No AI model contributes to this number by default (its weight is 0%). Model agreement is not a probability of being right.'
            ),
            h(
              'details',
              {},
              h('summary', { text: 'Legacy heuristic confidence (not calibrated)' }),
              h('p', { class: 'mu', text: `Label: ${f.heuristic_confidence_legacy.label}. ${f.heuristic_confidence_legacy.note}` })
            ),
          ],
          `Horizon: ${f.horizon} · target: ${f.target.lstm} · ${f.target.adjustment}`,
          null,
          'c6'
        ),
        panel(
          'Run details',
          h(
            'dl',
            { class: 'kv' },
            h('dt', { text: 'Data' }),
            h('dd', { text: `${f.data_provider}, ${f.training.data_first_bar} → ${f.training.data_last_bar}` }),
            h('dt', { text: 'Train / test rows' }),
            h('dd', { text: `${f.training.train_rows} / ${f.training.test_rows}` }),
            h('dt', { text: 'Lookback · split · seed' }),
            h('dd', { text: `${f.training.lookback} · ${f.training.train_test_split} · ${f.training.seed}` }),
            h('dt', { text: 'LSTM' }),
            h('dd', { text: f.training.lstm_source + (f.training.epochs ? ` (${f.training.epochs} epochs)` : '') }),
            h('dt', { text: 'LSTM training data ends' }),
            h('dd', { text: `${f.training.lstm_training_data_ends} (first evaluated date ${f.training.first_evaluated_date})` }),
            h('dt', { text: 'Timings of the run that produced this result' }),
            h('dd', {
              text:
                Object.entries(f.timings_ms)
                  .map(([a, b]) => `${a} ${nf(b / 1000, 1)}s`)
                  .join(' · ') || 'n/a',
            }),
            h('dt', { text: 'Generated' }),
            h('dd', { text: tsLocal(f.generated_ts) })
          ),
          f.disclaimer,
          null,
          'c6'
        ),
        h(
          'div',
          { class: 'c12' },
          note(
            '',
            h('b', { text: 'Evaluation verdict: ' }),
            verdictText(f.evaluation_summary) + '. See Model Evaluation for the full comparison.'
          )
        )
      )
    );
  }

  VIEWS.evaluation = async root => {
    root.append(
      h('h1', { text: 'Model Evaluation' }),
      h('p', {
        class: 'sub',
        text: 'Every model is scored on the same held-out days with the same target. Training-set performance is never shown here.',
      })
    );
    const f = S.forecast;
    if (!f) {
      const fcState = forecastFeatureState();
      if (fcState === 'disabled') {
        root.append(
          empty(
            'Forecasting disabled on cloud host',
            (S.meta && S.meta.forecasting && S.meta.forecasting.reason) ||
              'Model fitting and out-of-sample evaluation are disabled on this cloud deployment (local Model Lab only).'
          )
        );
        return;
      }
      if (fcState === 'unknown') {
        root.append(
          META_STATE.status === 'error'
            ? errBox(META_STATE.error || new Error('Could not verify server capabilities (/api/v2/meta).'), retryMetaAndRender)
            : empty('Server capabilities unavailable', 'Waiting for /api/v2/meta before enabling Model Evaluation actions.')
        );
        return;
      }
      root.append(
        empty(
          'No forecast yet',
          'Run a forecast first; evaluation is computed with it.',
          h('a', { class: 'btn pri', href: '#/forecast', text: 'Open Forecast Lab' })
        )
      );
      return;
    }
    const ev = f.evaluation,
      na = (r, k) => (r[k] == null ? h('span', { class: 'dim', title: (r.unavailable || {})[k] || 'unavailable', text: 'n/a' }) : null);
    const cols = [
      { h: 'Model', f: r => modelName(r.model) },
      { h: 'n', num: 1, f: r => r.n_obs },
      { h: 'MAE', num: 1, f: r => na(r, 'mae') || nf(r.mae, 3) },
      { h: 'RMSE', num: 1, f: r => na(r, 'rmse') || nf(r.rmse, 3) },
      { h: 'Return RMSE', num: 1, f: r => (r.return_rmse == null ? 'n/a' : nf(r.return_rmse * 100, 3) + '%') },
      { h: 'MAPE', num: 1, f: r => na(r, 'mape') || nf(r.mape, 2) + '%' },
      { h: 'Direction', num: 1, f: r => na(r, 'directional_accuracy_pct') || nf(r.directional_accuracy_pct, 1) + '%' },
      { h: 'MASE', num: 1, f: r => na(r, 'mase') || nf(r.mase, 3) },
      {
        h: 'RMSE vs naive',
        num: 1,
        cls: r => (r.rmse_improvement_vs_naive_pct > 0 ? 'up' : r.rmse_improvement_vs_naive_pct < 0 ? 'dn' : ''),
        f: r =>
          r.model === 'naive'
            ? 'baseline'
            : na(r, 'rmse_improvement_vs_naive_pct') ||
              (r.rmse_improvement_vs_naive_pct > 0 ? '▲ ' : '▼ ') + pct(r.rmse_improvement_vs_naive_pct, 1),
      },
      {
        h: '95% CI of that',
        num: 1,
        f: r =>
          r.model === 'naive'
            ? ''
            : r.rmse_improvement_ci95
            ? `[${nf(r.rmse_improvement_ci95[0], 1)}, ${nf(r.rmse_improvement_ci95[1], 1)}]%`
            : h('span', { class: 'dim', title: (r.unavailable || {}).rmse_improvement_ci95 || 'unavailable', text: 'n/a' }),
      },
      {
        h: '99% CI (verdict)',
        num: 1,
        f: r =>
          r.model === 'naive'
            ? ''
            : r.rmse_improvement_ci99
            ? `[${nf(r.rmse_improvement_ci99[0], 1)}, ${nf(r.rmse_improvement_ci99[1], 1)}]%`
            : 'n/a',
      },
      {
        h: 'DM z (p)',
        num: 1,
        f: r =>
          r.diebold_mariano_vs_naive
            ? `${r.diebold_mariano_vs_naive.z} (${r.diebold_mariano_vs_naive.p_two_sided})`
            : r.model === 'naive'
            ? ''
            : 'n/a',
      },
    ];
    const reasons = ev.models.flatMap(r => Object.entries(r.unavailable || {}).map(([k, v]) => `${r.model} · ${k}: ${v}`));
    const a = h('div', {}),
      r1 = h('div', {}),
      r2 = h('div', {});
    const lab = ev.series.map(s => s.date);
    const ie = ev.interval_evaluation,
      ib = h('div', {});
    const wf = ev.walk_forward;
    const wfTile =
      wf.linear_regression || wf.lstm
        ? panel(
            'Walk-forward folds (expanding window)',
            table(
              [
                { h: 'Model', f: r => r.m.replace('_', ' ') },
                { h: 'Fold', num: 1, f: r => r.fold },
                { h: 'Train end', f: r => r.train_end_date },
                { h: 'Test window', f: r => `${r.test_start_date} → ${r.test_end_date}` },
                { h: 'n', num: 1, f: r => r.test_size },
                { h: 'MAE', num: 1, f: r => nf(r.mae, 3) },
                { h: 'RMSE', num: 1, f: r => nf(r.rmse, 3) },
                { h: 'Direction', num: 1, f: r => nf(r.directional_accuracy_pct, 1) + '%' },
              ],
              ['linear_regression', 'lstm'].flatMap(m => (wf[m] ? wf[m].folds.map(x => ({ m, ...x })) : []))
            ),
            'LSTM folds use fewer epochs than the main model; compare with care.',
            null,
            'c12'
          )
        : h(
            'div',
            { class: 'c12' },
            note('', 'Walk-forward was not run for this forecast. Tick “Also run walk-forward” in the Forecast Lab to add it.')
          );

    const emhExplainer = note(
      'info',
      h('b', { text: 'Why is the naive guess hard to beat? ' }),
      "Daily stock prices behave much like a random walk (Fama, 1970; Campbell, Lo & MacKinlay, 1997), so the simplest good guess for tomorrow is today's price. " +
        'A model has to estimate its parameters from past data. That adds its own error to the market noise, so on held-out days it often scores slightly worse than the naive guess.'
    );

    root.append(
      bento(
        h('div', { class: 'c12' }, emhExplainer),
        panel(
          `Out-of-sample comparison — ${ev.period.start} → ${ev.period.end} (${ev.n_obs} days)`,
          [
            table(cols, ev.blend_is_lstm ? ev.models.filter(m => m.model !== 'lr_lstm_ensemble') : ev.models, {
              label: 'Out-of-sample comparison (scrollable)',
            }),
            ev.blend_is_lstm
              ? h('div', {
                  class: 'dim',
                  text: 'The forecast shown in this app is the LSTM alone: Linear Regression has weight 0, so there is no separate ensemble result.',
                })
              : '',
            ev.status === 'insufficient_evaluation_data'
              ? note('warn', h('b', { text: 'Insufficient evaluation data. ' }), ev.conclusion)
              : note('', h('b', { text: 'Verdict: ' }), verdictText(ev.conclusion) + '.'),
            ev.n_dropped_nonfinite
              ? note('warn', `${ev.n_dropped_nonfinite} day(s) with non-finite values were excluded (not imputed).`)
              : '',
            reasons.length
              ? h(
                  'details',
                  {},
                  h('summary', { text: `Metrics that could not be computed (${reasons.length})` }),
                  h(
                    'ul',
                    {},
                    reasons.map(t => h('li', { text: t }))
                  )
                )
              : '',
            h('div', { class: 'dim', text: `Horizon: ${ev.horizon.definition}.` }),
            h('div', { class: 'dim', text: ev.mase_note }),
            h('div', { class: 'dim', text: ev.ci_note }),
            ev.n_dropped_gap
              ? note(
                  'warn',
                  `${ev.n_dropped_gap} target(s) were excluded because more than ${ev.max_gap_days} calendar days separated them from their base bar (missing data), so they are not next-day forecasts.`
                )
              : '',
            h('div', {
              class: 'dim',
              text: `Target: ${ev.target}. Drift baseline uses mean daily return before ${ev.period.start}${
                ev.drift_mean_return_used == null
                  ? ' (unavailable: <30 prior returns)'
                  : ` (${nf(ev.drift_mean_return_used * 100, 3)}%/day)`
              }. Direction excludes flat days. "DM z" is an approximate Diebold–Mariano test vs naive; positive = lower squared error.`,
            }),
          ],
          'Computed by evaluation.py on the pipeline’s chronological held-out split; scalers/models never saw these days.',
          null,
          'c12'
        ),
        panel('Actual vs predicted close (aligned by target date)', a, null, null, 'c12'),
        panel('Forecast residuals (actual − predicted), histogram', r1, null, null, 'c6'),
        panel('Forecast residuals over time', r2, null, null, 'c6'),
        panel(
          'Prediction-interval backtest (the intervals shown are the intervals scored)',
          ie.status === 'ok'
            ? [
                h(
                  'div',
                  { class: 'grid g3' },
                  metric('Nominal coverage', nf(ie.nominal_coverage * 100, 0) + '%'),
                  metric(
                    'Observed coverage',
                    nf(ie.observed_coverage * 100, 1) + '%',
                    ie.observed_coverage < ie.nominal_coverage - 0.1 ? 'dn' : '',
                    `${ie.n_covered} of ${ie.n_evaluated} days inside the interval`
                  ),
                  metric('Mean interval width', `${nf(ie.mean_relative_width * 100, 2)}% of price`)
                ),
                note(ie.observed_coverage < ie.nominal_coverage - 0.1 ? 'warn' : '', `${ie.assessment}. ${ie.caveat}`),
                ib,
              ]
            : [note('warn', h('b', { text: 'Insufficient evaluation data. ' }), ie.message || 'Intervals cannot be reliably estimated.')],
          ie.status === 'ok' ? `Window ${ie.evaluation_period.start} → ${ie.evaluation_period.end}. ${ie.method}.` : null,
          null,
          'c12'
        ),
        wfTile
      )
    );

    const col = {
      actual: 'var(--tx)',
      naive: 'var(--dim)',
      drift: 'var(--mut)',
      linear_regression: 'var(--c2)',
      lstm: 'var(--c1)',
      lr_lstm_ensemble: 'var(--acc)',
    };
    lineChart(a, {
      labels: lab,
      aria: 'Actual versus predicted closes',
      series: ['actual', 'naive', 'linear_regression', 'lstm', ...(ev.blend_is_lstm ? [] : ['lr_lstm_ensemble'])].map(k => ({
        name: modelName(k),
        color: col[k],
        data: ev.series.map(s => s[k] ?? null),
        dash: k === 'naive' ? [3, 3] : null,
        width: k === 'actual' ? 2 : 1.3,
      })),
    });
    const res = ev.residual_series.lr_lstm_ensemble;
    histChart(
      r1,
      res.map(x => x.residual),
      { aria: 'Histogram of ensemble residuals' }
    );
    lineChart(r2, {
      labels: res.map(x => x.date),
      zero: 0,
      height: 200,
      aria: 'Ensemble residuals over time',
      series: [{ name: 'residual', color: 'var(--info)', data: res.map(x => x.residual) }],
    });
    if (ie.status === 'ok')
      lineChart(ib, {
        labels: ie.series.map(x => x.date),
        height: 240,
        aria: 'Actual close against the evaluated prediction interval',
        series: [
          { name: 'Actual close', color: 'var(--tx)', data: ie.series.map(x => x.actual), width: 1.8 },
          { name: 'Interval low', color: 'var(--info)', data: ie.series.map(x => x.low), dash: [2, 3] },
          { name: 'Interval high', color: 'var(--info)', data: ie.series.map(x => x.high), dash: [7, 3] },
        ],
      });
  };

  VIEWS.backtest = async root => {
    root.append(
      h('h1', { text: 'Strategy Backtesting' }),
      h('p', {
        class: 'sub',
        text: 'Replays experimental BUY/SELL/HOLD rules on held-out days using historical adjusted prices. Models have not outperformed naive baselines; a simulation, never a forecast of future returns.',
      })
    );
    if (!S.fkey) {
      const fcState = forecastFeatureState();
      if (fcState === 'disabled') {
        root.append(
          empty(
            'Forecasting disabled on cloud host',
            (S.meta && S.meta.forecasting && S.meta.forecasting.reason) ||
              'Strategy backtesting uses out-of-sample predictions from a local Model Lab run and is disabled on this cloud deployment.'
          )
        );
        return;
      }
      if (fcState === 'unknown') {
        root.append(
          META_STATE.status === 'error'
            ? errBox(META_STATE.error || new Error('Could not verify server capabilities (/api/v2/meta).'), retryMetaAndRender)
            : empty('Server capabilities unavailable', 'Waiting for /api/v2/meta before enabling Strategy Backtesting actions.')
        );
        return;
      }
      root.append(
        empty(
          'No forecast yet',
          'A backtest uses the out-of-sample predictions from a forecast run.',
          h('a', { class: 'btn pri', href: '#/forecast', text: 'Open Forecast Lab' })
        )
      );
      return;
    }
    const ev = S.forecast.evaluation,
      d0 = ev.period.start,
      d1 = ev.period.end,
      out = h('div', {});
    const F = (id, label, val, extra) =>
      h(
        'div',
        { class: 'fld' },
        h('label', { for: id, text: label }),
        h('input', Object.assign({ class: 'inp sm', id, value: val }, extra || {}))
      );
    const btGrp = (title, ...kids) =>
      h('fieldset', { class: 'scr-grp' }, h('legend', { text: title }), h('div', { class: 'bt-fields' }, ...kids));
    const form = h(
      'form',
      {
        onsubmit: async e => {
          e.preventDefault();
          out.replaceChildren(loading('Running…'));
          const v = id => $('#' + id).value;
          try {
            out.replaceChildren(
              ...renderBacktest(
                await api('/backtest', {
                  key: S.fkey,
                  model: v('bm'),
                  initial_capital: +v('bc'),
                  transaction_cost_pct: +v('bt'),
                  slippage_bps: +v('bs'),
                  buy_threshold_pct: +v('bb'),
                  sell_threshold_pct: +v('bl'),
                  position_size_pct: +v('bp') / 100,
                  execution: v('be'),
                  start: v('b0'),
                  end: v('b1'),
                })
              )
            );
          } catch (er) {
            out.replaceChildren(errBox(er));
          }
        },
      },
      h(
        'div',
        { class: 'bt-grid' },
        btGrp(
          'Strategy & thresholds',
          h(
            'div',
            { class: 'fld' },
            h('label', { for: 'bm', text: 'Signal source' }),
            h(
              'select',
              { class: 'sel sm', id: 'bm' },
              ['lr_lstm_ensemble', 'linear_regression', 'lstm'].map(m => h('option', { value: m, text: modelName(m) }))
            )
          ),
          F('bc', 'Initial capital', 100000),
          F('bp', 'Position size %', 100),
          F('bb', 'Buy ≥ %', 0.5),
          F('bl', 'Sell ≤ %', -0.5)
        ),
        btGrp(
          'Costs & execution',
          F('bt', 'Cost % per side', 0.1),
          F('bs', 'Slippage bps', 2),
          h(
            'div',
            { class: 'fld' },
            h('label', { for: 'be', text: 'Execution' }),
            h(
              'select',
              { class: 'sel sm', id: 'be' },
              h('option', { value: 'next_open', text: 'Next open (default)' }),
              h('option', { value: 'close', text: 'Same-day close (MOC, optimistic)' })
            )
          )
        ),
        btGrp(
          'Held-out window',
          F('b0', 'From', d0, { type: 'date', min: d0, max: d1 }),
          F('b1', 'To', d1, { type: 'date', min: d0, max: d1 })
        )
      ),
      h('div', { class: 'bt-actions' }, h('button', { class: 'btn pri', type: 'submit', text: 'Run backtest' }))
    );
    root.append(
      bento(
        panel(
          `Backtest on ${S.symbol} — held-out window ${d0} → ${d1}`,
          form,
          'Tuning thresholds on this same window makes the result in-sample. Treat it as a stress test, not evidence.',
          null,
          'c12'
        )
      ),
      out
    );
  };
  function renderBacktest(r) {
    const [k] = dir(r.total_return_pct - r.buy_hold_return_pct),
      nfx = (v, d = 2) => (v == null ? 'n/a' : nf(v, d));
    const eq = h('div', {}),
      dd = h('div', {});
    const metricsTile = h(
      'div',
      { class: 'grid g3 bt-tiles' },
      metric('Strategy return', pct(r.total_return_pct), dir(r.total_return_pct)[0]),
      metric('Buy & Hold (same entry/costs)', pct(r.buy_hold_return_pct), dir(r.buy_hold_return_pct)[0]),
      metric('Strategy minus Buy & Hold', pct(r.total_return_pct - r.buy_hold_return_pct), k),
      metric('Max drawdown', pct(r.max_drawdown_pct), r.max_drawdown_pct ? 'dn' : ''),
      metric('Sharpe (rf as configured)', nfx(r.sharpe_ratio)),
      metric('Trades (round trips closed)', `${r.num_trades} fills`),
      metric('Win rate', r.win_rate_pct == null ? 'n/a (no closed trades)' : nf(r.win_rate_pct, 1) + '%'),
      metric('Costs paid', nf(r.total_transaction_costs)),
      metric('Skipped fills (no valid open)', r.skipped_fills),
      metric('Exposure (days in market)', r.exposure_pct == null ? 'n/a' : nf(r.exposure_pct, 1) + '%'),
      metric('Turnover (x capital traded)', r.turnover_x == null ? 'n/a' : nf(r.turnover_x, 2) + 'x')
    );

    let noteTile = null;
    const sd = r.signal_diagnostics;
    if (r.num_trades === 0) {
      const minP = sd ? sd.min_pct ?? sd.min_predicted_pct_change : null;
      const maxP = sd ? sd.max_pct ?? sd.max_predicted_pct_change : null;
      const diag =
        sd && sd.zero_trade_reason
          ? ` (${sd.zero_trade_reason} Forecast range: [${nfx(minP, 2)}%, ${nfx(maxP, 2)}%], Buy threshold: +${nfx(
              sd.buy_threshold_pct,
              2
            )}%).`
          : '';
      noteTile = note(
        'warn',
        h('b', { text: 'No trades were made. ' }),
        'The strategy stayed in cash, so "Strategy minus Buy & Hold" above only reflects how the market moved over this window (a falling market flatters cash). It is not evidence of skill.' +
          diag
      );
    } else if (r.exposure_pct != null && r.exposure_pct < 50) {
      noteTile = note(
        '',
        h('b', { text: `Invested only ${nf(r.exposure_pct, 0)}% of the time. ` }),
        'A strategy that is often in cash will beat Buy & Hold in a falling market and lag in a rising one without any forecasting skill; compare risk-adjusted metrics and drawdown, not just the return difference.'
      );
    }

    let diagTile = null;
    if (sd) {
      const minP = sd.min_pct ?? sd.min_predicted_pct_change;
      const maxP = sd.max_pct ?? sd.max_predicted_pct_change;
      const meanP = sd.mean_pct ?? sd.mean_predicted_pct_change;
      const stdP = sd.std_pct ?? sd.std_predicted_pct_change;
      const p = sd.percentiles || {};
      const sens = sd.threshold_sensitivity || [];

      const distMetrics = h(
        'div',
        { class: 'grid g4' },
        metric('Lowest predicted return', pct(minP), dir(minP || 0)[0]),
        metric('Highest predicted return', pct(maxP), dir(maxP || 0)[0]),
        metric('Average predicted return', pct(meanP), dir(meanP || 0)[0]),
        metric('Signal volatility (σ)', pct(stdP))
      );

      const pctRow =
        p.p50 != null
          ? h(
              'div',
              { class: 'grid g4', style: 'margin-top:12px' },
              metric('10th percentile', pct(p.p10)),
              metric('25th percentile', pct(p.p25)),
              metric('Median', pct(p.p50)),
              metric('75th percentile', pct(p.p75)),
              metric('90th percentile', pct(p.p90))
            )
          : '';

      const sensTable = sens.length
        ? table(
            [
              { h: 'Candidate Threshold', f: row => `+${nf(row.threshold_pct, 2)}%` },
              { h: 'Triggered Buys', num: 1, f: row => `${row.buy_count} days` },
              { h: '% of Out-of-Sample Days', num: 1, f: row => `${nf(row.pct_of_days, 1)}%` },
              {
                h: 'Execution Status',
                f: row =>
                  row.threshold_pct === (sd.buy_threshold_pct || 0.5)
                    ? row.buy_count > 0
                      ? '✓ Executed'
                      : '0 trades (stays in cash)'
                    : row.threshold_pct < (sd.buy_threshold_pct || 0.5)
                    ? 'More aggressive threshold'
                    : 'More conservative threshold',
              },
            ],
            sens
          )
        : null;

      diagTile = panel(
        'Signal distribution and threshold sensitivity',
        [
          distMetrics,
          pctRow,
          sensTable
            ? h(
                'div',
                { style: 'margin-top:12px' },
                h('div', { class: 'l mu', style: 'margin-bottom:6px', text: 'Results by threshold' }),
                sensTable
              )
            : '',
          note(
            'warn',
            h('b', { text: 'Scientific Caution: ' }),
            'Do NOT artificially lower thresholds merely to generate trades or maximize historical backtest returns. ' +
              'Selecting a threshold after observing the out-of-sample signal distribution is in-sample parameter snooping (p-hacking). ' +
              'In liquid efficient markets, daily predicted expected returns are naturally near zero (< 0.25%). ' +
              'All execution is strictly SIMULATED paper trading; live trading execution is permanently disabled server-side.'
          ),
        ],
        'Diagnostics of model predictions versus execution thresholds across the held-out window.',
        null,
        'c12'
      );
    }

    const idx = Object.fromEntries(r.equity_curve.map((e, i) => [e.date, i])),
      mk = r.trades
        .map(t => ({
          i: idx[t.date],
          y: r.equity_curve[idx[t.date]].portfolio_value,
          glyph: t.action === 'BUY' ? '▲' : '▼',
          color: t.action === 'BUY' ? 'var(--gain)' : 'var(--loss)',
        }))
        .filter(m => m.i != null);
    setTimeout(() => {
      lineChart(eq, {
        labels: r.equity_curve.map(e => e.date),
        aria: 'Equity curve versus buy and hold',
        markers: mk,
        series: [
          { name: 'Strategy', color: 'var(--acc)', data: r.equity_curve.map(e => e.portfolio_value), width: 2 },
          { name: 'Buy & Hold', color: 'var(--info)', data: r.benchmark_curve.map(e => e.portfolio_value), dash: [4, 3] },
        ],
      });
      lineChart(dd, {
        labels: r.drawdown_curve.map(e => e.date),
        zero: 0,
        height: 170,
        yFmt: v => nf(v, 1) + '%',
        aria: 'Drawdown',
        series: [{ name: 'Drawdown %', color: 'var(--loss)', data: r.drawdown_curve.map(e => e.drawdown_pct), area: true }],
      });
    }, 0);

    return [
      bento(
        h('div', { class: 'c12' }, metricsTile),
        noteTile ? h('div', { class: 'c12' }, noteTile) : '',
        diagTile || '',
        panel('Equity curve vs Buy & Hold', eq, r.assumptions, null, 'c8'),
        panel('Drawdown', dd, null, null, 'c4'),
        panel(
          `Trade ledger (${r.trades.length} fills) — ▲ buy, ▼ sell`,
          r.trades.length
            ? table(
                [
                  { h: 'Date', f: t => t.date },
                  { h: 'Side', f: t => (t.action === 'BUY' ? '▲ ' : '▼ ') + t.action },
                  { h: 'Fill price', num: 1, f: t => nf(t.price) },
                  { h: 'Shares', num: 1, f: t => nf(t.shares, 4) },
                  { h: 'Cost', num: 1, f: t => nf(t.cost) },
                  { h: 'P&L', num: 1, cls: t => (t.pnl > 0 ? 'up' : t.pnl < 0 ? 'dn' : ''), f: t => (t.pnl == null ? '' : nf(t.pnl)) },
                ],
                r.trades
              )
            : empty(
                'No trades',
                (r.signal_diagnostics && r.signal_diagnostics.zero_trade_reason ? r.signal_diagnostics.zero_trade_reason + '. ' : '') +
                  'The model never predicted a move beyond the buy/sell thresholds in this window. Lowering the thresholds will produce trades, but tuning them on this same window makes the result in-sample.'
              ),
          `Window ${r.window.start} → ${r.window.end} (${r.window.n_days} days)`,
          null,
          'c12'
        ),
        h('div', { class: 'c12' }, note('warn', h('b', { text: 'Limitations: ' }), r.caveats.join(' ')))
      ),
    ];
  }

  VIEWS.ai = async root => {
    root.append(
      h('h1', { text: 'AI Research' }),
      h('p', {
        class: 'sub',
        text: 'Optional qualitative commentary over computed figures when an AI provider key is configured on the server. It never forecasts prices, never votes on estimates, and cannot trade.',
      })
    );
    const testMsg = h('div', { id: 'ai-test-status', role: 'status', 'aria-live': 'polite' }),
      st = h('div', {}),
      out = h('div', {});
    const commPanel = panel(
      'Commentary on the current forecast',
      [
        h(
          'div',
          { class: 'row' },
          h('button', { class: 'btn pri', id: 'gen', text: 'Generate commentary', disabled: !S.fkey, onclick: () => gen(false) }),
          h('button', { class: 'btn', text: 'Regenerate (bypass cache)', disabled: !S.fkey, onclick: () => gen(true) }),
          S.fkey ? '' : h('span', { class: 'mu', text: 'Run a forecast first.' })
        ),
        out,
      ],
      null,
      null,
      'c12'
    );
    commPanel.hidden = true;
    root.append(
      bento(
        panel(
          'AI commentary availability',
          [testMsg, st],
          'API keys are read from .env on the server and never sent to this browser.',
          null,
          'c12'
        ),
        commPanel
      )
    );
    if (aiFeatureState() === 'unknown') {
      commPanel.hidden = true;
      st.replaceChildren(
        META_STATE.status === 'error'
          ? errBox(META_STATE.error || new Error('Could not verify AI availability (/api/v2/meta).'), retryMetaAndRender)
          : empty('AI availability unverified', 'Checking server capabilities (/api/v2/meta) before showing AI commentary options.')
      );
      return;
    }
    async function status() {
      try {
        const { providers } = await api('/ai/status');
        const configured = providers.filter(p => p.state !== 'missing_key');
        if (!configured.length) {
          commPanel.hidden = true;
          st.replaceChildren(
            empty(
              'AI research commentary is not configured',
              'No external LLM API keys are configured on this server. Optional qualitative commentary can be enabled locally by adding a provider key in .env and restarting.'
            )
          );
          return;
        }
        commPanel.hidden = false;
        st.replaceChildren(
          table(
            [
              { h: 'Provider', f: p => p.label },
              { h: 'Model', f: p => p.model || h('span', { class: 'dim', text: `not set (${p.model_env})` }) },
              {
                h: 'Status',
                f: p =>
                  h('span', {
                    class: 'tag ' + (p.state === 'verified' ? 'ok' : p.state === 'missing_key' || p.state === 'untested' ? '' : 'no'),
                    title: p.verified_ts ? `Verified ${p.verified_ts} via ${p.transport} transport` : '',
                    text: p.state === 'mock_verified' ? 'verified by TEST DOUBLE (not real)' : p.state.replace(/_/g, ' '),
                  }),
              },
              {
                h: 'Detail',
                f: p =>
                  h(
                    'div',
                    {},
                    p.last_error ? h('div', { class: 'dn', text: p.last_error }) : '',
                    p.action ? h('div', { class: 'mu', text: p.action }) : '',
                    p.free_tier_note ? h('div', { class: 'dim', text: p.free_tier_note }) : '',
                    p.data_use_note ? h('div', { class: 'dim', text: p.data_use_note }) : '',
                    p.last_success_ts
                      ? h('div', { class: 'dim', text: `Last success ${tsLocal(p.last_success_ts)} (${p.last_latency_ms} ms)` })
                      : ''
                  ),
              },
              {
                h: '',
                f: p =>
                  h('button', {
                    class: 'btn sm',
                    text: 'Test connection',
                    onclick: async ev => {
                      ev.target.disabled = true;
                      ev.target.textContent = 'Testing…';
                      try {
                        const r = await api('/ai/test', { provider: p.id });
                        testMsg.replaceChildren(
                          note(
                            r.ok ? 'ok' : 'err',
                            `${p.label}: ${r.ok ? 'verified (' + r.latency_ms + ' ms)' : r.kind + ' — ' + r.message}`,
                            r.available_models && r.available_models.length
                              ? h(
                                  'details',
                                  {},
                                  h('summary', { text: `Models this key can use (${r.available_models.length})` }),
                                  h('div', {
                                    class: 'num',
                                    style: 'text-align:left;white-space:normal',
                                    text: r.available_models.join(', '),
                                  })
                                )
                              : ''
                          )
                        );
                      } catch (e) {
                        testMsg.replaceChildren(errBox(e));
                      }
                      status();
                    },
                  }),
              },
            ],
            configured
          )
        );
      } catch (e) {
        st.replaceChildren(errBox(e, status));
      }
    }
    status();
    async function gen(force) {
      out.replaceChildren(loading('Asking configured providers (bounded by a global time budget)…'));
      try {
        const r = await api('/ai/research', { key: S.fkey, force });
        out.replaceChildren(...renderResearch(r));
      } catch (e) {
        out.replaceChildren(errBox(e));
        status();
      }
    }
  };
  function renderResearch(r) {
    if (r.status !== 'ok')
      return [
        note('warn', h('b', { text: 'No commentary generated. ' }), `${r.reason}. ${r.note || ''}`),
        table(
          [
            { h: 'Provider', f: a => a.provider },
            { h: 'Model', f: a => a.model || '' },
            { h: 'Outcome', f: a => a.outcome },
            { h: 'Detail', f: a => a.message || '' },
          ],
          r.attempts
        ),
      ];
    const c = r.commentary,
      facts = r.fact_pack.facts,
      fl = ids =>
        ids.length
          ? h('span', {
              class: 'tag ok',
              title: ids.map(i => `${i}: ${facts[i].label} = ${facts[i].value}`).join('\n'),
              text: 'grounded: ' + ids.join(', '),
            })
          : h('span', { class: 'tag no', text: 'no supporting fact cited' });
    const list = (t, items) =>
      items.length
        ? [
            h('h2', { text: t, style: 'margin-top:12px' }),
            h(
              'ul',
              {},
              items.map(i => h('li', {}, i.text, ' ', fl(i.fact_ids)))
            ),
          ]
        : [];
    return [
      h(
        'div',
        { class: 'row' },
        h('span', { class: 'tag', text: `AI-generated · ${r.provider} / ${r.model}` }),
        h('span', { class: 'dim', text: `${tsLocal(r.generated_ts)} · ${r.latency_ms} ms${r.from_cache ? ' · from cache' : ''}` })
      ),
      h(
        'div',
        { class: 'cmt' },
        h('p', { text: c.summary }),
        c.model_disagreement ? h('p', {}, h('b', { text: 'Model disagreement: ' }), c.model_disagreement) : '',
        list('Observations (from supplied facts)', c.observations),
        list('Risk factors', c.risk_factors),
        list('Hypotheses (not facts)', c.hypotheses),
        c.news.length
          ? [
              h('h2', { text: 'News summaries (generated; read the originals)', style: 'margin-top:12px' }),
              h(
                'ul',
                {},
                c.news.map(n => {
                  const it = r.news_items[Number(n.news_id.slice(1)) - 1];
                  return h(
                    'li',
                    {},
                    n.summary,
                    ' ',
                    it && safeUrl(it.url)
                      ? h('a', { href: safeUrl(it.url), target: '_blank', rel: 'noopener noreferrer', text: `[${it.publisher}: original]` })
                      : ''
                  );
                })
              ),
            ]
          : [],
        list('', []),
        h('h2', { text: 'Limitations & missing inputs', style: 'margin-top:12px' }),
        h(
          'ul',
          {},
          [...c.limitations, ...c.missing_information.map(t => 'Missing: ' + t)].map(t => h('li', { text: t }))
        )
      ),
      c.unverified_numbers.length
        ? note(
            'warn',
            h('b', { text: 'Numbers in this text that do not match any supplied fact: ' }),
            c.unverified_numbers.join(', '),
            '. Do not rely on them.'
          )
        : note('ok', 'Every number in the prose matches a supplied fact (within rounding).'),
      c.dropped_citations.length ? note('warn', 'Citations to unknown fact ids were discarded: ' + c.dropped_citations.join(', ')) : '',
      h(
        'details',
        {},
        h('summary', { text: 'Fact pack sent to the model' }),
        h('pre', { class: 'num fact-pack-pre', text: JSON.stringify(r.fact_pack, null, 1) })
      ),
      h('div', { class: 'dim', text: r.disclaimer }),
    ];
  }

  function equityMissingNote(positions, payload) {
    if (payload && payload.equity_reason) {
      const isMix = payload.equity_available === false;
      return {
        syms: (positions || [])
          .filter(x => x.market_value == null)
          .map(x => x.symbol)
          .join(', '),
        suffix: isMix ? '' : ' (incomplete)',
        banner: note('warn', h('b', { text: isMix ? 'Equity total unavailable: ' : 'Incomplete equity total: ' }), payload.equity_reason),
      };
    }
    const missing = (positions || []).filter(x => x.market_value == null);
    if (!missing.length) return null;
    const syms = missing.map(x => x.symbol).join(', ');
    return {
      syms,
      suffix: ' (incomplete)',
      banner: note(
        'warn',
        h('b', { text: 'Incomplete equity total: ' }),
        `missing usable quotes for ${syms}; excluded from total rather than valued at zero.`
      ),
    };
  }
  VIEWS.portfolio = async root => {
    root.append(
      h('h1', {}, 'Portfolio & Paper Trading ', h('span', { class: 'sim', text: 'Simulated' })),
      h('p', {
        class: 'sub',
        text: 'A local paper portfolio. Balances here are a simulation parameter you set, never a real account. Orders are priced from a freshly retrieved quote.',
      })
    );
    const body = h('div', {});
    root.append(body);
    await drawPortfolio(body);
  };
  async function drawPortfolio(body, done) {
    // `done`: a message to show above the redrawn order form
    body.replaceChildren(loading());
    try {
      const p = await api('/portfolio');
      if (!body.isConnected) return;
      body.replaceChildren();
      S.portfolioSyms = (p.positions || []).map(x => x.symbol);
      updateTopPills();
      const eqInfo = equityMissingNote(p.positions, p);
      const msg = h('div', { role: 'status' }, done || ''),
        resetConfirm = h('div', { id: 'paper-reset-confirm' }),
        resetMsg = msgLine();
      const openResetConfirm = cashVal => {
        const yes = h('button', {
          class: 'btn sm rft-logout-btn',
          type: 'button',
          text: 'Confirm reset',
          onclick: async () => {
            yes.disabled = true;
            resetMsg.clear();
            try {
              await api('/paper/reset', { starting_cash: cashVal, confirm: true });
              drawPortfolio(body);
            } catch (er) {
              resetMsg.err((er && er.message) || 'Reset failed.');
              yes.disabled = false;
            }
          },
        });
        const no = h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Cancel',
          onclick: () => {
            resetConfirm.replaceChildren();
            resetMsg.clear();
          },
        });
        resetConfirm.replaceChildren(
          note(
            'warn',
            h('b', { text: 'Confirm reset: ' }),
            `This deletes the current paper portfolio and starts over with cash ${nf(cashVal)}. `,
            h('span', { class: 'row', style: 'display:inline-flex;gap:6px;margin-left:6px;vertical-align:middle' }, yes, no)
          )
        );
        yes.focus();
      };
      const pMsg = msgLine(),
        csvBtn = h('button', {
          class: 'btn sm',
          type: 'button',
          text: '⤓ Export trade log CSV',
          onclick: async () => {
            csvBtn.disabled = true;
            try {
              await downloadFrom('/portfolio/trade-log.csv', 'trade-log.csv');
              pMsg.ok('Reporting CSV downloaded (spreadsheet formula-safe; export-only).');
            } catch (er) {
              pMsg.err(er.message);
            } finally {
              csvBtn.disabled = false;
            }
          },
        }),
        rawCsvBtn = h('button', {
          class: 'btn sm',
          type: 'button',
          text: '⤓ Raw CSV (export only)',
          onclick: async () => {
            rawCsvBtn.disabled = true;
            try {
              await downloadFrom('/portfolio/trade-log.csv?raw=1', 'trade-log-raw.csv');
              pMsg.ok('Byte-exact raw CSV downloaded (export-only archival copy; not auto-restorable via Restore).');
            } catch (er) {
              pMsg.err(er.message);
            } finally {
              rawCsvBtn.disabled = false;
            }
          },
        });
      body.append(
        bento(
          h(
            'div',
            { class: 'c12 grid g3' },
            metric('Paper cash', p.currency ? money(p.cash, p.currency) : nf(p.cash), '', p.cash_currency_note || ''),
            metric(
              'Paper equity (marked)' + (eqInfo ? eqInfo.suffix : ''),
              p.equity_estimate == null ? '—' : p.currency ? money(p.equity_estimate, p.currency) : nf(p.equity_estimate),
              eqInfo ? 'wn' : '',
              p.equity_note
            ),
            metric('Trades today', p.trades_today)
          ),
          eqInfo ? h('div', { class: 'c12' }, eqInfo.banner) : '',
          panel(
            'Paper positions',
            p.positions.length
              ? table(
                  [
                    { h: 'Symbol', f: x => x.symbol },
                    { h: 'Ccy', f: x => x.currency || '—' },
                    { h: 'Qty', num: 1, f: x => x.quantity },
                    { h: 'Avg entry', num: 1, f: x => money(x.avg_entry, x.currency) },
                    { h: 'Price', num: 1, f: x => money(x.price, x.currency) },
                    { h: 'Value', num: 1, f: x => money(x.market_value, x.currency) },
                    {
                      h: 'Unrealized',
                      num: 1,
                      cls: x => (x.unrealized_pnl == null ? '' : dir(Math.round(x.unrealized_pnl * 100))[0]),
                      f: x => (x.unrealized_pnl == null ? '—' : signedMoney(x.unrealized_pnl, x.currency)),
                    },
                    { h: 'Quote', f: x => badge({ freshness: x.quote_freshness }) },
                  ],
                  p.positions
                )
              : empty('No paper positions', 'Place a simulated order below.'),
            `Retrieved ${tsLocal(p.retrieved_ts)}. ${p.equity_note}`,
            null,
            'c12'
          ),
          panel(
            'Simulated order',
            [
              h(
                'form',
                {
                  class: 'row',
                  onsubmit: async e => {
                    e.preventDefault();
                    const f = e.target;
                    const btn = $('button[type=submit]', f);
                    if (btn && btn.disabled) return;
                    if (btn) btn.disabled = true;
                    try {
                      const r = await api('/paper/order', {
                        symbol: f.sym.value,
                        side: f.side.value,
                        quantity: +f.qty.value,
                        confirm: f.cf.checked,
                      });
                      await drawPortfolio(
                        body,
                        note(
                          r.result.status === 'FILLED' && r.market !== 'closed' ? 'ok' : 'warn',
                          `${r.result.message} Price source: ${r.quote_provider} (${(FRESH[r.quote_freshness] ||
                            FRESH.unavailable)[1].toLowerCase()}).`
                        )
                      );
                    } catch (er) {
                      msg.replaceChildren(errBox(er));
                    } finally {
                      if (btn && btn.isConnected) btn.disabled = false;
                    }
                  },
                },
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'osym', text: 'Symbol' }),
                  h('input', { class: 'inp', id: 'osym', name: 'sym', value: S.symbol, required: true })
                ),
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'oside', text: 'Side' }),
                  h(
                    'select',
                    { class: 'sel', id: 'oside', name: 'side' },
                    h('option', { value: 'BUY', text: 'Buy' }),
                    h('option', { value: 'SELL', text: 'Sell' })
                  )
                ),
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'oqty', text: 'Quantity (whole shares)' }),
                  h('input', {
                    class: 'inp',
                    id: 'oqty',
                    name: 'qty',
                    type: 'number',
                    min: 1,
                    step: 1,
                    required: true,
                    style: 'width:110px',
                  })
                ),
                h(
                  'label',
                  { class: 'row', style: 'align-items:center;gap:4px' },
                  h('input', { type: 'checkbox', name: 'cf', required: true }),
                  'I understand this is a simulated order'
                ),
                h('button', { class: 'btn pri', type: 'submit', text: 'Place simulated order' })
              ),
              msg,
            ],
            `${
              p.cost_pct == null ? '' : `Every buy and sell costs ${p.cost_pct}% of its value. `
            }When the market is closed, the order uses the last price and says so. Passes the same risk limits as every other paper order. Refused if no usable quote.`,
            null,
            'c7'
          ),
          panel(
            'Set starting balance',
            [
              h(
                'form',
                {
                  class: 'row',
                  onsubmit: e => {
                    e.preventDefault();
                    resetMsg.clear();
                    const v = +e.target.cash.value;
                    if (!Number.isFinite(v) || v < 1) {
                      resetMsg.err('Starting cash must be at least 1.');
                      return;
                    }
                    openResetConfirm(v);
                  },
                },
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'cash', text: 'Starting cash (simulation parameter)' }),
                  h('input', { class: 'inp', id: 'cash', name: 'cash', type: 'number', min: 1, value: p.starting_cash_config })
                ),
                h('button', { class: 'btn', type: 'submit', text: 'Reset paper portfolio' })
              ),
              resetConfirm,
              resetMsg,
            ],
            'Resetting clears simulated holdings only.',
            null,
            'c5'
          ),
          panel(
            'Trade log & audit exports',
            [
              h(
                'div',
                { class: 'row', style: 'align-items:center' },
                csvBtn,
                rawCsvBtn,
                h('a', { href: '#/settings', class: 'btn sm', text: 'Backup & restore in Settings →' })
              ),
              pMsg,
              h(
                'div',
                { style: 'margin-top:10px' },
                note(
                  '',
                  h('b', { text: 'Real accounts: ' }),
                  p.live_account.message,
                  ' ',
                  h('a', { href: '#/intelligence', text: 'Analyse this paper portfolio →' })
                )
              ),
            ],
            'CSV files are point-in-time audit exports. Full JSON restore lives in Settings.',
            null,
            'c12'
          )
        )
      );
    } catch (e) {
      body.replaceChildren(
        done || '',
        errBox(e, () => drawPortfolio(body, done))
      );
    } // a filled order must not look like a failed one
  }

  /* ---------------------------------------------------------------- portfolio intelligence */
  // Read-only analytics of the PAPER portfolio from GET /api/v2/portfolio/analytics (one request per load; the server
  // caches identical requests for 60 s). Every unavailable figure is shown as "—" with its reason, never as zero.
  const PI_TABS = [
    ['overview', 'Overview'],
    ['allocation', 'Allocation'],
    ['risk', 'Risk'],
    ['benchmark', 'Benchmark'],
    ['performance', 'Performance'],
    ['method', 'Methodology'],
  ];
  const PI_DEFS = [
    [
      'Market value',
      'Quantity × the latest usable quote (live, delayed or end-of-day; its freshness is shown). A holding without a usable quote has no market value.',
    ],
    [
      'Cost basis',
      'Quantity × average cost, exactly as stored by the paper portfolio (average-cost method). Trading costs are not part of it.',
    ],
    ['Unrealised P&L', 'Market value − cost basis, per holding and in total.'],
    ['Day change', 'Quantity × (quote price − previous close reported with the quote).'],
    [
      'Totals',
      'Added up only when every holding has a usable quote and all holdings are in one currency. Paper cash has no currency of its own and is counted in that currency. Otherwise the total is not shown, rather than a partial sum.',
    ],
    [
      'Weights, HHI',
      'Weight = market value ÷ equity (cash included). HHI = Σ wᵢ² over holdings only (weights of the invested part); effective number of holdings = 1 ÷ HHI.',
    ],
    [
      'Concentration warnings',
      'Largest holding, three largest holdings (with more than three), HHI and cash above the thresholds listed below (set on the server); also a single holding.',
    ],
    [
      'Hypothetical risk',
      'Today’s weights (cash earning 0) applied to each holding’s trailing completed daily returns over up to one year, rebalanced daily. It describes the risk of the current portfolio, not what it actually earned.',
    ],
    ['Volatility', 'Sample standard deviation of daily returns × √252.'],
    ['Downside deviation', '√(mean of min(r, 0)²) × √252 — only losing days count; target return 0.'],
    [
      'Sharpe ratio',
      '(mean daily return − risk-free rate ÷ 252) ÷ standard deviation × √252. The risk-free rate is the one you enter (default 0%).',
    ],
    [
      'Maximum drawdown',
      'Largest fall from a running peak of the cumulative wealth series; duration = longest run of days below a previous peak.',
    ],
    [
      'Beta, correlation, tracking error',
      'Beta = cov(portfolio, benchmark) ÷ var(benchmark); tracking error = standard deviation of the return difference × √252. Only on dates both traded; at least 60 observations.',
    ],
    [
      'Risk contribution',
      'Euler split of portfolio volatility: wᵢ(Σw)ᵢ ÷ σ, using the annualised sample covariance of the holdings. Contributions add up to 100%.',
    ],
    [
      'Actual performance',
      'Rebuilt from the paper trade log only when it reproduces today’s holdings and average costs exactly with non-negative cash. Daily equity = cash + quantity × completed close; returns are time-weighted (there are no deposits or withdrawals inside the window). Trading costs lower the cash, the realised P&L and the return.',
    ],
    [
      'Calendars',
      'Prices from different markets are compared only on dates when all of them traded; nothing is filled in. At least 60 aligned daily returns are required for any risk figure.',
    ],
  ];
  const fx = (v, d = 2) => (v == null ? '—' : nf(v, d));
  const fp = (v, d = 1) => (v == null ? '—' : nf(v, d) + '%');
  const fsp = (v, d = 2) => (v == null ? '—' : h('span', { class: dir(v)[0] }, pct(v, d)));
  const reasonNote = (title, x) => note('', h('b', { text: title + ' ' }), x && x.reason ? x.reason : 'Not available.');

  VIEWS.intelligence = async root => {
    root.append(
      h('h1', {}, 'Portfolio Intelligence ', h('span', { class: 'sim', text: 'Simulated' })),
      h('p', {
        class: 'sub',
        text: 'Read-only analytics of the paper portfolio: holdings, allocation, concentration, risk, benchmark comparison and — when the trade log allows it — actual performance. Nothing here can place, change or cancel an order. Descriptive only: not investment advice and not a forecast.',
      })
    );
    const cfg = Object.assign({ benchmark: 'auto', rf: 0, tab: 'overview' }, store.get('ws.pi', {}));
    if (!PI_TABS.some(t => t[0] === cfg.tab)) cfg.tab = 'overview';
    if (!(typeof cfg.rf === 'number' && cfg.rf >= 0 && cfg.rf <= 20)) cfg.rf = 0;
    const save = () => store.set('ws.pi', cfg);
    const benchSel = h(
      'select',
      { class: 'sel sm', id: 'pi-bench' },
      h('option', { value: 'auto', text: 'Automatic (by market)' }),
      h('option', { value: 'none', text: 'None' }),
      [
        ['^NSEI', 'NIFTY 50'],
        ['^BSESN', 'SENSEX'],
        ['^NSEBANK', 'NIFTY Bank'],
        ['^GSPC', 'S&P 500'],
        ['^IXIC', 'NASDAQ Composite'],
      ].map(([v, l]) => h('option', { value: v, text: l }))
    );
    benchSel.value = cfg.benchmark;
    const rfIn = h('input', {
      class: 'inp sm',
      id: 'pi-rf',
      type: 'number',
      min: '0',
      max: '20',
      step: '0.25',
      value: String(cfg.rf),
      style: 'width:90px',
    });
    const reloadBtn = h('button', { class: 'btn sm', type: 'button', text: 'Refresh' }),
      status = h('span', { class: 'dim pi-status', role: 'status', 'aria-live': 'polite' });
    const bar = h(
      'div',
      { class: 'row pi-bar' },
      h('div', { class: 'fld' }, h('label', { for: 'pi-bench', text: 'Benchmark' }), benchSel),
      h('div', { class: 'fld' }, h('label', { for: 'pi-rf', text: 'Risk-free rate (annual %)' }), rfIn),
      reloadBtn,
      status
    );
    const tabs = h('div', { class: 'pi-tabs', role: 'tablist', 'aria-label': 'Portfolio Intelligence sections' });
    const panels = {},
      btns = {};
    for (const [id, label] of PI_TABS) {
      btns[id] = h('button', {
        type: 'button',
        role: 'tab',
        id: `pi-tab-${id}`,
        'aria-controls': `pi-panel-${id}`,
        class: 'pi-tab',
        text: label,
      });
      panels[id] = h('div', {
        role: 'tabpanel',
        id: `pi-panel-${id}`,
        'aria-labelledby': `pi-tab-${id}`,
        class: 'pi-panel',
        tabindex: '0',
      });
      btns[id].addEventListener('click', () => select(id, true));
      tabs.append(btns[id]);
    }
    tabs.addEventListener('keydown', e => {
      // WAI-ARIA tabs: arrows move between tabs, Home/End jump
      const ids = PI_TABS.map(t => t[0]),
        i = ids.indexOf(cfg.tab);
      const next =
        e.key === 'ArrowRight'
          ? ids[(i + 1) % ids.length]
          : e.key === 'ArrowLeft'
          ? ids[(i - 1 + ids.length) % ids.length]
          : e.key === 'Home'
          ? ids[0]
          : e.key === 'End'
          ? ids[ids.length - 1]
          : null;
      if (next) {
        e.preventDefault();
        select(next, true);
        btns[next].focus();
      }
    });
    function select(id, user) {
      cfg.tab = id;
      if (user) save();
      for (const [k] of PI_TABS) {
        const on = k === id;
        btns[k].setAttribute('aria-selected', String(on));
        btns[k].tabIndex = on ? 0 : -1;
        btns[k].classList.toggle('act', on);
        panels[k].hidden = !on;
      }
      if (data) draw(id);
    }
    const shell = h('div', { class: 'c12 minw0', id: 'pi-root', 'aria-busy': 'true' }, bar, tabs, ...Object.values(panels));
    root.append(bento(shell));
    let data = null,
      seq = 0,
      drawn = new Set();
    async function load() {
      const my = ++seq;
      drawn = new Set();
      reloadBtn.disabled = true;
      shell.setAttribute('aria-busy', 'true');
      for (const p of Object.values(panels)) p.replaceChildren(loading('Calculating portfolio analytics…'));
      status.textContent = '';
      try {
        const d = await api(`/portfolio/analytics?benchmark=${enc(cfg.benchmark)}&rf=${enc(cfg.rf)}`);
        if (my !== seq || cur() !== 'intelligence') return;
        data = d;
        status.textContent = d.available
          ? `Calculated ${tsLocal(d.generated_at)}${d.from_cache ? ' (cached ≤ 60 s)' : ''} · ${d.data.downloads} download${
              d.data.downloads === 1 ? '' : 's'
            }, ${d.data.cache_hits} from cache${d.data.latest_bars.length ? ` · latest completed daily bar ${d.data.latest_bars[0]}` : ''}`
          : '';
        select(cfg.tab);
      } catch (e) {
        if (my !== seq) return;
        data = null;
        for (const p of Object.values(panels)) p.replaceChildren(errBox(e, load));
      } finally {
        if (my === seq) {
          reloadBtn.disabled = false;
          shell.setAttribute('aria-busy', 'false');
        }
      }
    }
    benchSel.addEventListener('change', () => {
      cfg.benchmark = benchSel.value;
      save();
      load();
    });
    rfIn.addEventListener('change', () => {
      const v = Number(rfIn.value);
      if (!isFinite(v) || v < 0 || v > 20) {
        status.textContent = 'The risk-free rate must be between 0 and 20%.';
        rfIn.value = String(cfg.rf);
        return;
      }
      cfg.rf = v;
      save();
      load();
    });
    reloadBtn.addEventListener('click', load);

    function draw(id) {
      if (drawn.has(id)) return;
      drawn.add(id);
      const p = panels[id],
        d = data;
      if (!d.available) {
        p.replaceChildren(
          empty(
            'No portfolio to analyse',
            d.reason + ' Create one by placing a simulated order in Portfolio & Paper.',
            h('a', { href: '#/portfolio', class: 'btn sm', text: 'Open Portfolio & Paper' })
          )
        );
        return;
      }
      ({ overview, allocation: alloc, risk, benchmark: bench, performance: perf, method })[id](p, d);
    }
    function freshnessNote(d) {
      const stale = d.holdings.filter(r => r.quote.error);
      return stale.length
        ? note(
            'warn',
            h('b', { text: 'Missing or unusable quotes: ' }),
            stale.map(r => `${r.symbol} (${r.quote.freshness || 'unavailable'})`).join(', '),
            '. Figures that need these prices are not shown.'
          )
        : '';
    }
    function overview(p, d) {
      const t = d.totals,
        cur0 = t.currency ? t.currency + ' ' : '';
      const tiles = h(
        'div',
        { class: 'grid g4 pi-tiles' },
        metric('Equity', t.equity == null ? '—' : cur0 + nf(t.equity), '', t.available ? 'Cash + market value of all holdings' : t.reason),
        metric(
          'Unrealised P&L',
          t.unrealized_pnl == null
            ? '—'
            : (t.unrealized_pnl >= 0 ? '+' : '') + nf(t.unrealized_pnl) + (t.unrealized_pct == null ? '' : ` (${pct(t.unrealized_pct)})`),
          t.unrealized_pnl > 0 ? 'up' : t.unrealized_pnl < 0 ? 'dn' : '',
          'Market value − cost basis'
        ),
        metric(
          'Day change',
          t.day_change == null
            ? '—'
            : (t.day_change >= 0 ? '+' : '') + nf(t.day_change) + (t.day_change_pct == null ? '' : ` (${pct(t.day_change_pct)})`),
          t.day_change > 0 ? 'up' : t.day_change < 0 ? 'dn' : '',
          'From each quote’s previous close'
        ),
        metric('Holdings', String(t.holdings_count), '', `Cash ${nf(t.cash)}`)
      );
      const rows = d.holdings;
      const cols = [
        {
          k: 'symbol',
          h: 'Symbol',
          row: 1,
          get: r => r.symbol,
          f: r =>
            h('a', {
              href: '#/research',
              onclick: e => {
                e.preventDefault();
                openResearch(r.symbol);
              },
              text: r.symbol,
            }),
        },
        { k: 'qty', h: 'Qty', num: 1, get: r => r.quantity, f: r => nf(r.quantity, 0) },
        { k: 'avg', h: 'Avg cost', num: 1, get: r => r.avg_cost, f: r => fx(r.avg_cost) },
        { k: 'px', h: 'Price', num: 1, get: r => r.price, f: r => fx(r.price) },
        { k: 'mv', h: 'Market value', num: 1, get: r => r.market_value, f: r => fx(r.market_value) },
        { k: 'cb', h: 'Cost basis', num: 1, get: r => r.cost_basis, f: r => fx(r.cost_basis) },
        {
          k: 'pnl',
          h: 'Unrealised',
          num: 1,
          get: r => r.unrealized_pnl,
          f: r =>
            r.unrealized_pnl == null
              ? '—'
              : h('span', {
                  class: dir(r.unrealized_pnl)[0],
                  text: `${r.unrealized_pnl >= 0 ? '+' : ''}${nf(r.unrealized_pnl)} (${pct(r.unrealized_pct)})`,
                }),
        },
        { k: 'day', h: 'Day', num: 1, get: r => r.day_change_pct, f: r => fsp(r.day_change_pct) },
        { k: 'cur', h: 'Ccy', get: r => r.currency, f: r => r.currency || '—' },
        {
          k: 'q',
          h: 'Quote',
          f: r =>
            h(
              'span',
              { title: r.quote.error || `${r.quote.provider || ''} · ${tsLocal(r.quote.source_ts)}` },
              badge({ freshness: r.quote.freshness || 'unavailable' })
            ),
        },
      ];
      p.replaceChildren(
        t.available ? '' : note('warn', h('b', { text: 'Totals not shown. ' }), t.reason),
        freshnessNote(d),
        tiles,
        rows.length
          ? sortTable(cols, rows, { label: 'Holdings', page: 25, state: S.piSort || (S.piSort = { k: 'mv', desc: true, page: 0 }) })
          : empty('All cash', 'The paper portfolio holds no positions.'),
        d.not_analysed.length
          ? note('warn', `${d.not_analysed.length} holding(s) beyond the analysis limit are not priced: ${d.not_analysed.join(', ')}.`)
          : '',
        h('p', { class: 'dim pi-foot', text: `${t.cash_currency_note} ${d.disclaimer}` })
      );
    }
    function alloc(p, d) {
      const a = d.allocation;
      if (!a.available) {
        p.replaceChildren(reasonNote('Allocation unavailable.', a));
        return;
      }
      if (!a.positions.length) {
        p.replaceChildren(empty('All cash', 'There is nothing to allocate.'));
        return;
      }
      const c = a.concentration;
      const barRow = x =>
        h(
          'div',
          { class: 'pi-barrow' },
          h('span', { class: 'pi-barlbl', text: x.symbol || x.name }),
          h(
            'div',
            { class: 'bar pi-bar-wide', role: 'img', 'aria-label': `${x.symbol || x.name} ${nf(x.weight_pct, 1)}% of equity` },
            h('i', { style: `width:${Math.max(0, Math.min(100, x.weight_pct))}%` })
          ),
          h('span', { class: 'num', text: fp(x.weight_pct) })
        );
      p.replaceChildren(
        a.warnings.length
          ? note(
              'warn',
              h('b', { text: 'Concentration: ' }),
              h(
                'ul',
                { class: 'pi-warn' },
                a.warnings.map(w => h('li', { text: w.text }))
              )
            )
          : note('ok', 'No concentration threshold is exceeded.'),
        h(
          'div',
          { class: 'grid g4 pi-tiles' },
          metric('Largest holding', `${fp(c.largest_pct)} ${c.largest_symbol || ''}`),
          metric('Top 3 / top 5', `${fp(c.top3_pct)} / ${fp(c.top5_pct)}`),
          metric('HHI (holdings)', c.hhi == null ? '—' : nf(c.hhi, 3), '', 'Sum of squared weights of the invested part'),
          metric('Effective holdings', c.effective_holdings == null ? '—' : nf(c.effective_holdings, 1), '', '1 ÷ HHI'),
          metric('Cash', fp(c.cash_pct))
        ),
        bento(
          panel('Weight by holding (of equity)', h('div', { class: 'pi-bars' }, a.positions.map(barRow)), null, null, 'c8 minw0'),
          panel(
            'By market and exchange',
            [
              h('div', { class: 'pi-bars' }, a.by_market.map(barRow)),
              h('div', { class: 'pi-bars', style: 'margin-top:10px' }, a.by_exchange.map(barRow)),
            ],
            a.sector.reason,
            null,
            'c4 minw0'
          )
        ),
        h('p', {
          class: 'dim pi-foot',
          text: `Warning thresholds: largest > ${a.thresholds.largest_position_pct}% · top 3 > ${a.thresholds.top3_pct}% · HHI > ${a.thresholds.hhi} · cash > ${a.thresholds.cash_pct_high}%. They describe concentration, not quality.`,
        })
      );
    }
    function risk(p, d) {
      const r = d.risk;
      if (!r.available) {
        p.replaceChildren(reasonNote('Risk figures unavailable.', r));
        return;
      }
      const curve = h('div', {}),
        ddBox = h('div', {});
      p.replaceChildren(
        note(
          '',
          h('b', { text: 'Hypothetical: ' }),
          `today’s weights applied to each holding’s completed daily returns from ${r.window.start} to ${r.window.end} (${r.window.observations} observations), rebalanced daily, cash earning 0. This is the risk of the current portfolio, not its past result.`
        ),
        h(
          'div',
          { class: 'grid g4 pi-tiles' },
          metric('Volatility (ann.)', fp(r.annualized_volatility_pct)),
          metric('Downside deviation', fp(r.downside_deviation_pct)),
          metric('Sharpe', r.sharpe == null ? '—' : nf(r.sharpe, 2), '', r.sharpe_note || `Risk-free rate ${nf(r.rf_annual_pct, 2)}%`),
          metric(
            'Max drawdown',
            fp(r.drawdown.max_drawdown_pct),
            'dn',
            `${r.drawdown.peak_date} → ${r.drawdown.trough_date}${
              r.drawdown.recovery_date ? `, recovered ${r.drawdown.recovery_date}` : ', not recovered'
            }`
          ),
          metric('Longest drawdown', `${r.drawdown.longest_drawdown_days} days`),
          metric('Return over window', fp(r.cumulative_return_pct))
        ),
        bento(
          panel('Hypothetical growth of 1', curve, 'Today’s weights over the trailing window; not actual performance.', null, 'c6 minw0'),
          panel('Drawdown', ddBox, null, null, 'c6 minw0')
        ),
        panel(
          'By holding',
          sortTable(
            [
              { k: 'symbol', h: 'Symbol', row: 1, get: x => x.symbol, f: x => x.symbol },
              { k: 'w', h: 'Weight', num: 1, get: x => x.weight_pct, f: x => fp(x.weight_pct) },
              { k: 'vol', h: 'Volatility', num: 1, get: x => x.annualized_volatility_pct, f: x => fp(x.annualized_volatility_pct) },
              { k: 'dvol', h: 'Downside dev.', num: 1, get: x => x.downside_deviation_pct, f: x => fp(x.downside_deviation_pct) },
              { k: 'dd', h: 'Max drawdown', num: 1, get: x => x.max_drawdown_pct, f: x => fp(x.max_drawdown_pct) },
              {
                k: 'rc',
                h: 'Risk contribution',
                num: 1,
                get: x => x.risk_contribution_pct,
                f: x => fp(x.risk_contribution_pct),
                title: 'Share of portfolio volatility (Euler decomposition); can be negative for a diversifier',
              },
            ],
            r.holdings,
            { label: 'Risk by holding', page: 30, state: { k: 'rc', desc: true, page: 0 } }
          ),
          'Risk contributions add up to 100% of portfolio volatility.'
        ),
        r.correlation
          ? panel(
              'Correlation of daily returns',
              corrTable(r.correlation),
              'Pearson correlation over the same aligned dates. 1 = move together, 0 = unrelated, −1 = opposite.'
            )
          : ''
      );
      lineChart(curve, {
        labels: r.equity_curve.map(x => x.t),
        height: 220,
        aria: 'Hypothetical growth of 1 with today’s weights',
        series: [{ name: 'Portfolio (hypothetical)', color: 'var(--acc)', data: r.equity_curve.map(x => x.value), width: 2 }],
        yFmt: v => nf(v, 3),
      });
      lineChart(ddBox, {
        labels: r.drawdown.series.map(x => x.t),
        height: 220,
        zero: 0,
        aria: 'Drawdown of the hypothetical portfolio',
        series: [{ name: 'Drawdown %', color: 'var(--loss)', data: r.drawdown.series.map(x => x.drawdown_pct), area: true }],
        yFmt: v => nf(v, 1) + '%',
      });
    }
    function corrTable(c) {
      const n = Math.min(c.symbols.length, 12),
        syms = c.symbols.slice(0, n);
      return h(
        'div',
        { class: 'tw', tabindex: '0', role: 'region', 'aria-label': 'Correlation matrix' },
        h(
          'table',
          { class: 'pi-corr' },
          h('caption', {
            class: 'sr',
            text: 'Correlation matrix of daily returns' + (c.symbols.length > n ? ` (first ${n} holdings)` : ''),
          }),
          h(
            'thead',
            {},
            h(
              'tr',
              {},
              h('th', { scope: 'col', text: '' }),
              syms.map(s => h('th', { scope: 'col', text: s }))
            )
          ),
          h(
            'tbody',
            {},
            syms.map((s, i) =>
              h(
                'tr',
                {},
                h('th', { scope: 'row', text: s }),
                syms.map((_, j) => {
                  const v = c.matrix[i][j];
                  return h('td', {
                    class: 'num' + (i === j ? ' dim' : v != null && v > 0.7 ? ' wn' : ''),
                    text: v == null ? '—' : nf(v, 2),
                  });
                })
              )
            )
          )
        )
      );
    }
    function bench(p, d) {
      const b = d.benchmark;
      if (!b.available) {
        p.replaceChildren(reasonNote('Benchmark comparison unavailable.', b));
        return;
      }
      const chart = h('div', {});
      p.replaceChildren(
        note(
          '',
          h('b', { text: `${b.label} (${b.benchmark}). ` }),
          `Hypothetical portfolio (today’s weights) vs the benchmark on the ${b.window.observations + 1} dates both traded, ${
            b.window.start
          } to ${b.window.end}.`
        ),
        h(
          'div',
          { class: 'grid g4 pi-tiles' },
          metric('Portfolio', fp(b.portfolio_return_pct)),
          metric(b.label, fp(b.benchmark_return_pct)),
          metric(
            'Difference',
            b.excess_return_pct_points == null
              ? '—'
              : (b.excess_return_pct_points >= 0 ? '+' : '') + nf(b.excess_return_pct_points, 1) + ' pts',
            dir(b.excess_return_pct_points || 0)[0]
          ),
          metric('Beta', b.beta == null ? '—' : nf(b.beta, 2), '', b.note || 'Sensitivity to the benchmark'),
          metric('Correlation', b.correlation == null ? '—' : nf(b.correlation, 2)),
          metric('Tracking error', fp(b.tracking_error_pct), '', 'Annualised volatility of the return difference'),
          metric('Relative drawdown', fp(b.relative_max_drawdown_pct), '', 'Worst fall of portfolio ÷ benchmark')
        ),
        panel('Cumulative return', chart, b.caveats.join(' '))
      );
      lineChart(chart, {
        labels: b.series.map(x => x.t),
        height: 260,
        zero: 0,
        aria: `Portfolio vs ${b.label}, cumulative %`,
        yFmt: v => nf(v, 1) + '%',
        series: [
          { name: 'Portfolio (hypothetical)', color: 'var(--acc)', data: b.series.map(x => x.portfolio_pct), width: 2 },
          { name: b.label, color: 'var(--c2)', data: b.series.map(x => x.benchmark_pct), dash: [5, 3] },
        ],
      });
    }
    function perf(p, d) {
      const f = d.performance;
      if (!f.available) {
        p.replaceChildren(
          reasonNote('Actual performance unavailable.', f),
          h('p', {
            class: 'dim pi-foot',
            text: 'Actual performance needs a paper trade log that reproduces today’s holdings and average costs exactly. Resets are not logged, so history before the last point the portfolio could have been empty is never used. The Risk tab shows the hypothetical risk of today’s holdings instead.',
          })
        );
        return;
      }
      const chart = h('div', {}),
        dd = f.drawdown;
      p.replaceChildren(
        note(
          'ok',
          h('b', { text: 'Reconciled with the trade log. ' }),
          `${f.trades} paper fills since ${f.window.start}; ${f.method}.${
            f.window.skipped_dates ? ` ${f.window.skipped_dates} date(s) without a close for a held symbol were skipped.` : ''
          }`
        ),
        h(
          'div',
          { class: 'grid g4 pi-tiles' },
          metric('Start equity', fx(f.start_equity), '', 'Cash just before the first fill in the window'),
          metric(
            'Return (closes)',
            fp(f.cumulative_return_pct),
            dir(f.cumulative_return_pct || 0)[0],
            'Time-weighted, valued at completed daily closes'
          ),
          metric('Realised P&L', fx(f.realized_pnl), dir(f.realized_pnl || 0)[0], 'Average-cost method, after trading costs'),
          metric('Trading costs paid', fx(f.costs_paid)),
          metric('Total P&L now', fx(f.total_pnl_now), dir(f.total_pnl_now || 0)[0], 'Equity now (quotes) − start equity'),
          metric('Max drawdown', fp(dd.max_drawdown_pct), 'dn'),
          metric('Volatility', f.risk.available === false ? '—' : fp(f.risk.annualized_volatility_pct), '', f.risk.reason || ''),
          metric('Sharpe', f.risk.available === false || f.risk.sharpe == null ? '—' : nf(f.risk.sharpe, 2))
        ),
        panel(
          'Equity (paper)',
          chart,
          'Daily equity = cash + holdings at completed closes. Closes are split/dividend-adjusted by the provider, so values near an ex-dividend date can differ slightly from what was traded.'
        ),
        panel(
          'Monthly returns',
          table(
            [
              { h: 'Month', f: m => m.month },
              { h: 'Return', num: 1, f: m => fsp(m.return_pct) },
            ],
            f.monthly_returns,
            { label: 'Monthly returns' }
          )
        ),
        f.benchmark && f.benchmark.available
          ? note(
              '',
              `Over the same dates ${f.benchmark.label} returned ${fp(f.benchmark.benchmark_return_pct)} (portfolio ${fp(
                f.benchmark.portfolio_return_pct
              )}).`
            )
          : ''
      );
      lineChart(chart, {
        labels: f.equity_curve.map(x => x.t),
        height: 240,
        aria: 'Reconstructed paper equity',
        series: [{ name: 'Equity', color: 'var(--acc)', data: f.equity_curve.map(x => x.value), width: 2 }],
      });
    }
    function method(p, d) {
      const th = (d.allocation && d.allocation.thresholds) || null;
      const thText = th
        ? `Concentration thresholds: largest holding > ${th.largest_position_pct}% of equity; three largest > ${th.top3_pct}%; HHI > ${th.hhi}; cash > ${th.cash_pct_high}%. `
        : '';
      p.replaceChildren(
        panel(
          'How every figure is calculated',
          h(
            'dl',
            { class: 'pi-defs' },
            PI_DEFS.flatMap(([k, v]) => [h('dt', { text: k }), h('dd', { text: v })])
          ),
          thText +
            `Assumptions: ${d.trading_days_per_year} trading days per year; risk-free rate ${nf(
              d.rf_annual_pct,
              2
            )}% (you can change it above); minimum ${
              d.min_observations
            } daily observations; daily history from Yahoo Finance, completed bars only. Full contract: docs/SPRINT5_PORTFOLIO_INTELLIGENCE.md.`
        )
      );
    }
    select(cfg.tab);
    load();
  };

  /* ---------------------------------------------------------------- research workspace */
  // Two kinds of content, always labelled apart: PROVIDER DATA (fundamentals, technical context; read-only, with period,
  // basis, source and retrieval time) and YOUR RESEARCH (notes, theses, snapshots; user-entered, stored on this server).
  // Nothing here ranks, scores or recommends, and nothing can place an order.
  const RW_TABS = [
    ['summary', 'Summary'],
    ['fundamentals', 'Fundamentals'],
    ['technical', 'Technical'],
    ['notes', 'Notes'],
    ['thesis', 'Thesis'],
    ['history', 'History'],
    ['compare', 'Compare'],
  ];
  const RW_BASIS = {
    ttm: 'Trailing 12 months',
    annual: 'Fiscal year',
    quarterly: 'Quarter',
    point_in_time: 'As of',
    current: 'Current',
    forward: 'Forward estimate',
    price: 'Daily bars',
    profile: '',
  };
  const RW_KIND = {
    reported: 'Reported',
    computed: 'Computed here',
    provider_computed: 'Provider-computed',
    provider_estimate: 'Analyst estimate (provider)',
  };
  const RW_STATUS = {
    unavailable: ['∅', 'Unavailable', 'mu'],
    not_meaningful: ['≠', 'Not meaningful', 'wn'],
    withheld: ['⊘', 'Withheld', 'wn'],
  };
  const STANCE = { bullish: ['▲', 'Bullish', 'up'], bearish: ['▼', 'Bearish', 'dn'], neutral: ['■', 'Neutral', 'mu'] };
  const TSTATUS = {
    open: ['●', 'Open', 'up'],
    under_review: ['◐', 'Under review', 'wn'],
    invalidated: ['✕', 'Invalidated', 'dn'],
    closed: ['◼', 'Closed', 'mu'],
  };
  const RW_LISTS = [
    ['evidence', 'Supporting evidence'],
    ['risks', 'Risks'],
    ['catalysts', 'Catalysts'],
    ['assumptions', 'Assumptions'],
    ['invalidation', 'Invalidation criteria'],
    ['sources', 'Research sources'],
  ];
  const tagOf = (map, k) => {
    const [g, l, c] = map[k] || ['?', k, 'mu'];
    return h('span', { class: `tag st ${c}`, text: `${g} ${l}` });
  };
  const userTag = () => h('span', { class: 'tag rw-user', title: 'Entered by you; not provider data', text: 'Your research' });
  const provTag = () => h('span', { class: 'tag rw-prov', title: 'Read-only data from the market-data provider', text: 'Provider data' });
  const bigMoney = (v, cur) => (v == null ? '—' : (cur ? cur + ' ' : '') + (Math.abs(v) >= 1e12 ? nf(v / 1e12, 2) + 'T' : big(v)));
  const GROWTH = new Set(['revenue_growth_annual', 'revenue_growth_quarter_yoy', 'eps_growth_annual']);
  const RW_TILES = {
    equity: [
      ['market_cap', 'Market capitalisation'],
      ['pe_ttm', 'P/E (trailing)'],
      ['operating_margin', 'Operating margin'],
      ['revenue_growth_annual', 'Revenue growth (fiscal year)'],
    ],
    fund: [
      ['expense_ratio', 'Expense ratio (net)'],
      ['total_assets_fund', 'Total assets (fund)'],
      ['dividend_yield_ttm', 'Distribution yield (trailing 12 months)'],
      ['dividends_ttm', 'Distributions per share (trailing 12 months)'],
    ],
  };
  function rwValue(m) {
    if (m.status !== 'ok') return tagOf(RW_STATUS, m.status);
    const v = m.value;
    switch (m.unit) {
      case 'money':
        return bigMoney(v, m.currency);
      case 'percent':
        return GROWTH.has(m.id) || /^ret_/.test(m.id || '') ? pct(v, 1) : nf(v, Math.abs(v) < 0.1 ? 4 : Math.abs(v) < 1 ? 3 : 2) + '%'; // small values (e.g. a 0.0945% expense ratio) keep their precision
      case 'ratio':
        return nf(v, 2) + '×';
      case 'per_share':
        return (m.currency ? m.currency + ' ' : '') + nf(v, Math.abs(v) < 10 ? 4 : 2);
      case 'shares':
        return big(v);
      default:
        return String(v);
    }
  }
  function rwMetricRow(m) {
    const meta = [
      RW_BASIS[m.basis],
      m.period_end ? (m.basis === 'point_in_time' ? m.period_end : `period ends ${m.period_end}`) : '',
      RW_KIND[m.kind] || '',
    ]
      .filter(Boolean)
      .join(' · ');
    return h(
      'div',
      { class: 'rw-m', 'data-id': m.id },
      h('div', { class: 'rw-ml', text: m.label }),
      h('div', { class: 'rw-mv num' }, rwValue(m)),
      meta ? h('div', { class: 'rw-mm dim', text: meta }) : '',
      m.status !== 'ok' && m.reason ? h('div', { class: 'rw-mm rw-why', text: m.reason }) : '',
      m.formula && m.status === 'ok' ? h('div', { class: 'rw-mm dim', text: 'Formula: ' + m.formula }) : '',
      m.note && m.status === 'ok' ? h('div', { class: 'rw-mm dim', text: m.note }) : '',
      m.source && m.unit !== 'text' ? h('div', { class: 'rw-mm dim rw-src', text: 'Source: ' + m.source }) : ''
    );
  }
  const rwFind = (f, id) => {
    for (const s of (f && f.sections) || []) for (const m of s.metrics) if (m.id === id) return m;
    return null;
  };
  function rwLines(text) {
    return text
      .split('\n')
      .map(s => s.trim())
      .filter(Boolean);
  }
  // Evidence lines: "statement | source". The source is optional; without one the statement is shown as your own view.
  const evToText = ev => ev.map(e => (e.source ? `${e.text} | ${e.source}` : e.text)).join('\n');
  const evFromText = t =>
    rwLines(t).map(l => {
      const i = l.lastIndexOf(' | ');
      return i > 0 ? { text: l.slice(0, i).trim(), source: l.slice(i + 3).trim() || null } : { text: l, source: null };
    });

  VIEWS.workspace = async root => {
    root.append(
      h('h1', {}, 'Research Workspace'),
      h('p', {
        class: 'sub',
        text: 'Research one instrument: provider fundamentals and technical context (read-only data with periods, sources and retrieval times) next to your own notes and investment theses. The workspace records your reasoning; it never ranks, scores, recommends or places an order, and it never judges a thesis right or wrong.',
      })
    );
    const cfg = Object.assign({ tab: 'summary', cmp: '' }, store.get('ws.rw', {}));
    if (!RW_TABS.some(t => t[0] === cfg.tab)) cfg.tab = 'summary';
    const save = () => store.set('ws.rw', cfg),
      sym = S.symbol;
    const symIn = h('input', {
      class: 'inp sm',
      id: 'rw-sym',
      value: sym || '',
      maxlength: '32',
      placeholder: 'Switch symbol…',
      autocomplete: 'off',
      spellcheck: 'false',
    });
    const symForm = h(
      'form',
      {
        class: 'row rw-symform',
        onsubmit: e => {
          e.preventDefault();
          const v = symIn.value.trim();
          if (v) setSymbol(v);
        },
      },
      h(
        'span',
        { class: 'rw-ctx-label' },
        sym ? ['Researching ', h('b', { text: sym })] : 'No symbol selected',
        h('span', { class: 'dim fs-xs', text: ' · synced with command bar' })
      ),
      h('label', { for: 'rw-sym', class: 'sr', text: 'Switch researched instrument' }),
      symIn,
      h('button', { class: 'btn sm', type: 'submit', text: 'Switch' }),
      sym ? h('a', { class: 'btn sm', href: '#/research', text: '⌕ Full chart' }) : ''
    );
    const tabs = h('div', { class: 'pi-tabs', role: 'tablist', 'aria-label': 'Research Workspace sections' }),
      panels = {},
      btns = {};
    for (const [id, label] of RW_TABS) {
      btns[id] = h('button', {
        type: 'button',
        role: 'tab',
        id: `rw-tab-${id}`,
        'aria-controls': `rw-panel-${id}`,
        class: 'pi-tab',
        text: label,
      });
      panels[id] = h('div', {
        role: 'tabpanel',
        id: `rw-panel-${id}`,
        'aria-labelledby': `rw-tab-${id}`,
        class: 'pi-panel',
        tabindex: '0',
      });
      btns[id].addEventListener('click', () => select(id, true));
      tabs.append(btns[id]);
    }
    tabs.addEventListener('keydown', e => {
      const ids = RW_TABS.map(t => t[0]),
        i = ids.indexOf(cfg.tab);
      const next =
        e.key === 'ArrowRight'
          ? ids[(i + 1) % ids.length]
          : e.key === 'ArrowLeft'
          ? ids[(i - 1 + ids.length) % ids.length]
          : e.key === 'Home'
          ? ids[0]
          : e.key === 'End'
          ? ids[ids.length - 1]
          : null;
      if (next) {
        e.preventDefault();
        select(next, true);
        btns[next].focus();
      }
    });
    const shell = h('div', { class: 'c12 minw0', id: 'rw-root' }, symForm, tabs, ...Object.values(panels));
    root.append(bento(shell));
    const drawn = new Set(),
      alive = () => cur() === 'workspace' && S.symbol === sym && shell.isConnected;
    const cache = {};
    const once = (k, fn) =>
      (cache[k] =
        cache[k] ||
        fn().catch(e => {
          delete cache[k];
          throw e;
        }));
    const fund = force =>
      force
        ? (delete cache.fund, once('fund', () => api(`/research/fundamentals?symbol=${enc(sym)}&refresh=1`)))
        : once('fund', () => api(`/research/fundamentals?symbol=${enc(sym)}`));
    const tech = () => once('tech', () => api(`/research/technical?symbol=${enc(sym)}`));
    let caps = null;
    try {
      caps = S.rwCaps = S.rwCaps || (await api('/research/capabilities'));
    } catch (e) {
      shell.append(errBox(e, () => render()));
    }
    function select(id, user) {
      cfg.tab = id;
      if (user) save();
      for (const [k] of RW_TABS) {
        const on = k === id;
        btns[k].setAttribute('aria-selected', String(on));
        btns[k].tabIndex = on ? 0 : -1;
        btns[k].classList.toggle('act', on);
        panels[k].hidden = !on;
      }
      if (!drawn.has(id)) {
        drawn.add(id);
        DRAW[id](panels[id]);
      }
    }
    const redraw = id => {
      drawn.delete(id);
      if (cfg.tab === id) select(id);
    };
    const busy = (p, t) => {
      p.setAttribute('aria-busy', 'true');
      p.replaceChildren(loading(t));
    };
    const done = p => p.setAttribute('aria-busy', 'false');
    const storeErr = (e, after) =>
      e && e.code === 'state_unreadable' ? recoverBox(e, after, '/research/recover', 'research notes') : errBox(e, after);
    const needSym = p => {
      p.replaceChildren(needSymbol());
      done(p);
      return !sym;
    };
    const storageWarn = () => (caps && caps.storage ? storageNote(caps.storage.durability) : '');

    const DRAW = {
      async summary(p) {
        if (!sym) return needSym(p);
        busy(p, 'Loading research summary…');
        const [f, t, s] = await Promise.allSettled([fund(), tech(), api(`/research/summary?symbols=${enc(sym)}`)]);
        if (!alive()) return;
        const st = s.status === 'fulfilled' ? Object.values(s.value.symbols)[0] : null,
          fv = f.status === 'fulfilled' ? f.value : null,
          tv = t.status === 'fulfilled' ? t.value : null;
        // Headline tiles always carry a readable label, also when the metric is missing (no data, provider error, a fund).
        const kind = fv && ['ETF', 'MUTUALFUND'].includes(fv.asset_type) ? 'fund' : 'equity';
        const why = !fv
          ? f.status === 'rejected'
            ? `Fundamentals could not be loaded: ${f.reason.message}`
            : 'Fundamentals not loaded.'
          : fv.status === 'no_data'
          ? fv.message
          : fv.asset_type === 'INDEX'
          ? 'Company figures are not reported for indices.'
          : 'Not reported by the provider.';
        const tiles = h(
          'div',
          { class: 'grid g4 pi-tiles' },
          RW_TILES[kind].map(([id, label]) => {
            const m = rwFind(fv, id);
            return metric(
              m ? m.label : label,
              m
                ? m.status === 'ok'
                  ? (v => (typeof v === 'string' ? v : v.textContent))(rwValue(m))
                  : (RW_STATUS[m.status] || ['', 'Unavailable'])[1]
                : 'Unavailable',
              '',
              m ? (m.status === 'ok' ? [RW_BASIS[m.basis], m.period_end].filter(Boolean).join(' · ') : m.reason || '') : why
            );
          })
        );
        const research = st
          ? h(
              'dl',
              { class: 'kv' },
              h('dt', { text: 'Research status' }),
              h('dd', {
                text: {
                  active_thesis: 'Active thesis',
                  notes_only: 'Notes, no thesis',
                  inactive_thesis: 'Only closed or invalidated theses',
                  none: 'No research yet',
                }[st.status],
              }),
              h('dt', { text: 'Active thesis' }),
              h('dd', {}, st.active ? [tagOf(STANCE, st.active.stance), ' ', tagOf(TSTATUS, st.active.status), ' ', st.active.title] : '—'),
              h('dt', { text: 'Notes / theses' }),
              h('dd', { text: `${st.notes} / ${st.theses}` }),
              h('dt', { text: 'Last research' }),
              h('dd', { text: st.last_activity ? tsLocal(st.last_activity) : '—' })
            )
          : s.status === 'rejected'
          ? storeErr(s.reason, () => redraw('summary'))
          : '';
        const techBody =
          tv && tv.status === 'ok'
            ? h(
                'ul',
                { class: 'rw-desc' },
                tv.descriptions.map(d => h('li', {}, h('span', { text: d.text })))
              )
            : t.status === 'rejected'
            ? errBox(t.reason, () => redraw('summary'))
            : note('warn', tv ? tv.reason || 'No daily bars.' : 'Technical context unavailable.');
        p.replaceChildren(
          panel(
            fv && fv.name ? `${fv.name} (${sym})` : sym,
            [
              fv
                ? [tiles, fv.warnings && fv.warnings.length ? note('warn', fv.warnings[0]) : '']
                : f.status === 'rejected'
                ? errBox(f.reason, () => redraw('summary'))
                : '',
            ],
            fv
              ? `Fundamentals: ${fv.provider}, retrieved ${tsLocal(fv.retrieved_ts)}${
                  fv.from_cache ? ` (cached ${age(fv.cache_age_seconds)})` : ''
                }. Open the Fundamentals tab for every figure with its period, basis and source.`
              : null,
            provTag()
          ),
          h(
            'div',
            { class: 'grid rw-two' },
            panel(
              'Your research',
              [
                research,
                h(
                  'div',
                  { class: 'row', style: 'margin-top:8px' },
                  h('button', { class: 'btn sm', type: 'button', text: '+ Note', onclick: () => select('notes', true) }),
                  h('button', { class: 'btn sm', type: 'button', text: '+ Thesis', onclick: () => select('thesis', true) })
                ),
              ],
              null,
              userTag()
            ),
            panel(
              `Technical context${tv && tv.evaluated_bar ? ` · daily bar ${tv.evaluated_bar}` : ''}`,
              [techBody, tv && tv.disclaimer ? h('div', { class: 'dim rw-small', text: tv.disclaimer }) : ''],
              null,
              provTag()
            )
          ),
          caps ? h('div', { class: 'dim rw-small', text: caps.disclaimer }) : ''
        );
        done(p);
      },

      async fundamentals(p, force) {
        if (!sym) return needSym(p);
        busy(p, 'Loading fundamentals from the provider…');
        let f;
        try {
          f = await fund(force);
        } catch (e) {
          if (alive()) {
            p.replaceChildren(
              errBox(e, () => DRAW.fundamentals(p, force)),
              note('', 'Nothing is substituted when the provider fails. Try again in a minute.')
            );
            done(p);
          }
          return;
        }
        if (!alive()) return;
        const refresh = h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Refresh from provider',
          title: 'Ask the provider again (rate limited; normally cached for 12 hours)',
          onclick: () => {
            drawn.add('fundamentals');
            DRAW.fundamentals(p, true);
          },
        });
        if (f.status === 'no_data') {
          p.replaceChildren(
            empty('No company data', f.message + ' Check the symbol (Indian listings need NSE: or .NS).'),
            h('div', {}, refresh)
          );
          done(p);
          return;
        }
        const cur0 = f.currency || {};
        const head = h(
          'div',
          { class: 'row rw-head' },
          provTag(),
          h('span', {
            class: 'dim',
            text: `${f.provider} · retrieved ${tsLocal(f.retrieved_ts)}${
              f.from_cache ? ` · cached ${age(f.cache_age_seconds)}` : ''
            } · trading currency ${cur0.trading || '—'} · reporting currency ${cur0.reporting || '—'}`,
          }),
          refresh
        );
        const secs = f.sections
          .filter(s => s.id !== 'profile')
          .map(s => panel(s.label, h('div', { class: 'rw-ms' }, s.metrics.map(rwMetricRow)), null, null, 'rw-sec'));
        const prof = f.sections.find(s => s.id === 'profile'),
          summ = prof && prof.metrics.find(m => m.id === 'summary');
        const profile = prof
          ? panel(
              'Company information',
              [
                h(
                  'dl',
                  { class: 'kv' },
                  prof.metrics
                    .filter(m => m.id !== 'summary')
                    .map(m => [h('dt', { text: m.label }), h('dd', { text: m.value == null ? '—' : m.value })])
                ),
                summ && summ.value ? h('p', { class: 'rw-summary', text: summ.value }) : '',
              ],
              'Profile text is provided by the market-data provider.',
              null,
              'rw-sec'
            )
          : '';
        const ca = f.corporate_actions,
          actions = ca
            ? panel(
                'Corporate actions',
                [
                  h(
                    'dl',
                    { class: 'kv' },
                    h('dt', { text: 'Splits (last 5 years)' }),
                    h('dd', { text: ca.splits.length ? ca.splits.map(s => `${s.ratio} on ${s.date}`).join(', ') : 'none recorded' }),
                    h('dt', { text: 'Last split (provider)' }),
                    h('dd', { text: ca.last_split ? `${ca.last_split.ratio} on ${ca.last_split.date}` : '—' }),
                    h('dt', { text: 'Dividend events (5 years)' }),
                    h('dd', { text: ca.dividend_events_5y == null ? '—' : String(ca.dividend_events_5y) })
                  ),
                  h('div', { class: 'dim rw-small', text: ca.note }),
                ],
                null,
                null,
                'rw-sec'
              )
            : '';
        p.replaceChildren(
          head,
          (f.warnings || []).length
            ? note(
                'warn',
                h('b', { text: 'Read before comparing: ' }),
                h(
                  'ul',
                  { class: 'pi-warn' },
                  f.warnings.map(w => h('li', { text: w }))
                )
              )
            : '',
          h('div', { class: 'rw-grid' }, profile, ...secs, actions),
          h('div', { class: 'dim rw-small', text: f.disclaimer })
        );
        done(p);
      },

      async technical(p) {
        if (!sym) return needSym(p);
        busy(p, 'Loading completed daily bars…');
        const [techRes, chartRes] = await Promise.allSettled([
          tech(),
          api(`/chart?symbol=${enc(sym)}&timeframe=1d&range=1y&sma=50,200&bb=20,2`),
        ]);
        if (!alive()) return;
        if (techRes.status === 'rejected') {
          p.replaceChildren(errBox(techRes.reason, () => DRAW.technical(p)));
          done(p);
          return;
        }
        const t = techRes.value;
        if (t.status !== 'ok') {
          p.replaceChildren(empty('No technical context', (t.reason || 'No completed daily bars.') + ' Nothing is substituted.'));
          done(p);
          return;
        }
        const cd = chartRes.status === 'fulfilled' && chartRes.value && chartRes.value.status === 'ok' ? chartRes.value : null;
        const m = t.metrics,
          s = t.series,
          chart = h('div', {});
        const fresh = h(
          'div',
          { class: 'row rw-head' },
          provTag(),
          h(
            'span',
            { class: 'badge b-historical', title: 'Completed daily bars; a still-forming bar is never used' },
            '▤ Historical · daily bars'
          ),
          h('span', {
            class: 'dim',
            text: `${t.first_bar} → ${t.evaluated_bar} (${t.bars} completed bars, adjusted prices) · ${t.provider}${
              t.retrieved_ts ? `, retrieved ${tsLocal(t.retrieved_ts)}` : ''
            }${t.from_cache ? ` (cached ${age(t.cache_age_seconds)})` : ''}${
              t.partial_bar_excluded ? ' · today’s forming bar excluded' : ''
            }`,
          }),
          h('a', { class: 'btn sm', href: '#/research', text: '⌕ Open full research view' })
        );
        const kv = rows =>
          h(
            'dl',
            { class: 'kv' },
            rows.map(([k, v]) => [h('dt', { text: k }), h('dd', { text: v })])
          );
        const desc = h(
          'ul',
          { class: 'rw-desc' },
          t.descriptions.map(d =>
            h(
              'li',
              {},
              h('span', { text: d.text }),
              ' ',
              h('details', { class: 'rw-rule' }, h('summary', { text: 'Rule' }), h('span', { class: 'dim', text: d.rule }))
            )
          )
        );
        let chartRight = null;
        if (cd) {
          const view = { type: 'candles', volume: true, hidden: new Set(), colors: {}, fc: null };
          let k = 0;
          cd.indicators.forEach(e => {
            if (e.pane === 'price' && e.type !== 'bb') view.colors[e.id] = k++;
          });
          const pc = proChart(chart, {
            onToggle: id => {
              view.hidden.has(id) ? view.hidden.delete(id) : view.hidden.add(id);
              pc.setData(cd, view, true);
            },
          });
          const typeSel = h(
            'select',
            {
              class: 'sel sm',
              'aria-label': 'Technical chart type',
              onchange: e => {
                view.type = e.target.value;
                pc.setData(cd, view, true);
              },
            },
            CHART_TYPES.map(([v, l]) => h('option', { value: v, text: l }))
          );
          chartRight = h(
            'div',
            { class: 'btn-group' },
            typeSel,
            h('button', {
              type: 'button',
              class: 'btn sm',
              'aria-label': 'Zoom out',
              title: 'Zoom out (−)',
              text: '−',
              onclick: () => pc.zoomOut(),
            }),
            h('button', {
              type: 'button',
              class: 'btn sm',
              'aria-label': 'Zoom in',
              title: 'Zoom in (+)',
              text: '+',
              onclick: () => pc.zoomIn(),
            }),
            h('button', { type: 'button', class: 'btn sm', title: 'Fit full series (0)', text: 'Fit', onclick: () => pc.fit() })
          );
          requestAnimationFrame(() => {
            if (chart.isConnected) pc.setData(cd, view, false);
          });
        }
        p.replaceChildren(
          fresh,
          panel(
            'Price, SMA 50 / 200 and Bollinger Bands (20, 2)',
            chart,
            'Same daily bars and indicator definitions as the Market Screener and the interactive chart.',
            chartRight
          ),
          h(
            'div',
            { class: 'grid rw-two' },
            panel('Current state (rule-based descriptions)', [desc, h('div', { class: 'dim rw-small', text: t.disclaimer })]),
            panel(
              'Indicator values',
              kv([
                ['Close', nf(m.close)],
                ['Change (last bar)', pct(m.change_pct)],
                ['SMA 20 / 50 / 200', `${nf(m.sma_20)} / ${nf(m.sma_50)} / ${nf(m.sma_200)}`],
                ['EMA 20 / 50', `${nf(m.ema_20)} / ${nf(m.ema_50)}`],
                [`RSI ${m.rsi_period}`, nf(m.rsi, 1)],
                [`Bollinger ${m.bb_period}, ${m.bb_k}: lower / upper`, `${nf(m.bb_lower)} / ${nf(m.bb_upper)}`],
                ['%B', nf(m.pctb, 2)],
                ['Volatility 20d / window (annualised)', `${nf(m.volatility_20d, 1)}% / ${nf(m.volatility_window, 1)}%`],
                ['Relative volume (20 bars)', m.rvol == null ? 'not reported' : nf(m.rvol, 2) + '×'],
                ['Change 1m / 3m / 6m / window', ['1m', '3m', '6m', 'window'].map(k => pct(t.returns[k], 1)).join(' / ')],
                ['Window high / low (close)', `${nf(t.range.high)} (${t.range.high_date}) / ${nf(t.range.low)} (${t.range.low_date})`],
              ])
            )
          )
        );
        if (!cd) {
          lineChart(chart, {
            labels: s.t,
            height: 260,
            aria: `${sym} daily close with SMA 50, SMA 200 and Bollinger Bands`,
            yFmt: v => nf(v, 2),
            series: [
              { name: 'Close', color: 'var(--acc)', data: s.c, width: 2 },
              { name: 'SMA 50', color: 'var(--c1)', data: s.sma_50 },
              { name: 'SMA 200', color: 'var(--c2)', data: s.sma_200 },
              { name: 'BB upper', color: 'var(--mut)', data: s.bb_upper, dash: [4, 3], width: 1 },
              { name: 'BB lower', color: 'var(--mut)', data: s.bb_lower, dash: [4, 3], width: 1 },
            ],
          });
        }
        done(p);
      },

      async notes(p) {
        if (!sym) return needSym(p);
        const L = caps ? caps.limits : { note_max_chars: 5000, title_max_chars: 120 },
          draftKey = 'ws.rw.draft.' + sym,
          draft = store.get(draftKey, {});
        const title = h('input', {
          class: 'inp rw-wide',
          id: 'rw-n-title',
          maxlength: String(L.title_max_chars),
          value: draft.title || '',
          autocomplete: 'off',
        });
        const body = h('textarea', { class: 'inp rw-wide', id: 'rw-n-body', rows: '5', maxlength: String(L.note_max_chars) });
        body.value = draft.body || '';
        const tags = h('input', {
          class: 'inp rw-wide',
          id: 'rw-n-tags',
          value: draft.tags || '',
          placeholder: 'e.g. earnings, q3',
          autocomplete: 'off',
        });
        const count = h('span', { class: 'dim rw-count', 'aria-live': 'polite' }),
          msg = msgLine();
        const upd = () => {
          count.textContent = `${body.value.length} / ${L.note_max_chars}`;
          store.set(draftKey, { title: title.value, body: body.value, tags: tags.value });
        };
        [title, body, tags].forEach(x => x.addEventListener('input', upd));
        upd();
        const tagList = v =>
          v
            .split(',')
            .map(x => x.trim().toLowerCase())
            .filter(Boolean);
        const form = h(
          'form',
          {
            class: 'rw-form',
            onsubmit: async e => {
              e.preventDefault();
              try {
                await api('/research/notes', { symbol: sym, title: title.value || null, body: body.value, tags: tagList(tags.value) });
                title.value = body.value = tags.value = '';
                store.set(draftKey, {});
                upd();
                msg.ok('Note saved.');
                drawn.delete('history');
                drawn.delete('summary');
                loadList();
              } catch (x) {
                msg.err(x.message + ' Your text is still here.');
              }
            },
          },
          h('div', { class: 'fld' }, h('label', { for: 'rw-n-title', text: 'Title (optional)' }), title),
          h('div', { class: 'fld' }, h('label', { for: 'rw-n-body', text: 'Note' }), body, count),
          h('div', { class: 'fld' }, h('label', { for: 'rw-n-tags', text: 'Tags (comma-separated, optional)' }), tags),
          h('div', { class: 'row' }, h('button', { class: 'btn pri', type: 'submit', text: 'Save note' }), msg)
        );
        const q = h('input', {
            class: 'inp',
            id: 'rw-n-q',
            type: 'search',
            maxlength: '100',
            placeholder: 'Search notes',
            autocomplete: 'off',
          }),
          all = h('input', { type: 'checkbox', id: 'rw-n-all' });
        const list = h('div', { class: 'rw-list', 'aria-live': 'polite' }),
          exp = h('a', {
            class: 'btn sm',
            href: apiUrl(`/research/export.md?symbol=${enc(sym)}`),
            download: '',
            text: '⇩ Export notes & theses (Markdown)',
          });
        let t0 = null;
        q.addEventListener('input', () => {
          clearTimeout(t0);
          t0 = setTimeout(loadList, 250);
        });
        all.addEventListener('change', loadList);
        p.replaceChildren(
          storageWarn(),
          panel(
            `New note on ${sym}`,
            form,
            'Notes are your own text, saved on this server. They are never interpreted or acted on.',
            userTag()
          ),
          panel(
            'Notes',
            [
              h(
                'div',
                { class: 'row rw-head' },
                h('div', { class: 'fld' }, h('label', { for: 'rw-n-q', text: 'Search' }), q),
                h('label', { class: 'pc-chk', for: 'rw-n-all' }, all, 'All symbols'),
                exp
              ),
              list,
            ],
            null,
            userTag()
          )
        );
        done(p);
        let seqN = 0;
        async function loadList() {
          const my = ++seqN;
          list.replaceChildren(loading('Loading notes…'));
          try {
            const r = await api(`/research/notes?${all.checked ? '' : `symbol=${enc(sym)}&`}q=${enc(q.value.trim())}`);
            if (my !== seqN || !alive()) return;
            list.replaceChildren(
              r.notes.length
                ? r.notes.map(noteCard)
                : empty(q.value ? 'No matching notes' : 'No notes yet', q.value ? 'Try another word.' : 'Write your first note above.'),
              r.truncated ? note('', `Showing the newest ${r.notes.length} of ${r.total}.`) : ''
            );
          } catch (e) {
            if (my === seqN) list.replaceChildren(storeErr(e, loadList));
          }
        }
        function noteCard(n) {
          const card = h('article', { class: 'rw-card', 'data-id': n.id }),
            m = msgLine();
          const view = () =>
            card.replaceChildren(
              h(
                'div',
                { class: 'row rw-cardh' },
                h('b', { text: n.title || '(untitled)' }),
                h('span', {
                  class: 'dim',
                  text: `${n.symbol} · created ${tsLocal(n.created_at)}${
                    n.edits ? ` · edited ${n.edits}× (last ${tsLocal(n.updated_at)})` : ''
                  }`,
                }),
                (n.tags || []).map(t => h('span', { class: 'tag', text: '#' + t }))
              ),
              h('div', { class: 'rw-body', text: n.body }),
              h(
                'div',
                { class: 'row' },
                h('button', { class: 'btn sm', type: 'button', text: 'Edit', onclick: edit }),
                n.previous_versions
                  ? h('button', { class: 'btn sm', type: 'button', text: `Earlier versions (${n.previous_versions})`, onclick: versions })
                  : '',
                h('button', { class: 'btn sm', type: 'button', text: 'Delete…', onclick: del }),
                m
              )
            );
          async function versions(e) {
            e.target.disabled = true;
            try {
              const full = await api(`/research/notes/${enc(n.id)}?versions=1`);
              card.append(
                h(
                  'div',
                  { class: 'rw-versions' },
                  full.versions.map(v =>
                    h(
                      'details',
                      {},
                      h('summary', { text: `Version saved ${tsLocal(v.at)}${v.title ? ' — ' + v.title : ''}` }),
                      h('div', { class: 'rw-body', text: v.body })
                    )
                  )
                )
              );
            } catch (x) {
              m.err(x.message);
              e.target.disabled = false;
            }
          }
          function edit() {
            const et = h('input', {
                class: 'inp rw-wide',
                value: n.title || '',
                maxlength: String(L.title_max_chars),
                'aria-label': 'Title',
              }),
              eb = h('textarea', { class: 'inp rw-wide', rows: '6', maxlength: String(L.note_max_chars), 'aria-label': 'Note text' });
            const etg = h('input', { class: 'inp rw-wide', value: (n.tags || []).join(', '), 'aria-label': 'Tags' });
            eb.value = n.body;
            card.replaceChildren(
              h(
                'form',
                {
                  class: 'rw-form',
                  onsubmit: async e => {
                    e.preventDefault();
                    try {
                      n = await api(
                        `/research/notes/${enc(n.id)}`,
                        { title: et.value || null, body: eb.value, tags: tagList(etg.value), revision: n.revision },
                        'PUT'
                      );
                      view();
                      m.ok('Saved.');
                    } catch (x) {
                      m.err(
                        x.status === 409 ? x.message + ' Your edit is kept in the box below; copy it, then reload the notes.' : x.message
                      );
                    }
                  },
                },
                et,
                eb,
                etg,
                h(
                  'div',
                  { class: 'row' },
                  h('button', { class: 'btn pri sm', type: 'submit', text: 'Save' }),
                  h('button', { class: 'btn sm', type: 'button', text: 'Cancel', onclick: view }),
                  h('button', { class: 'btn sm', type: 'button', text: 'Reload notes', onclick: loadList }),
                  m
                )
              )
            );
            eb.focus();
          }
          function del() {
            card.append(
              note(
                'warn',
                h('b', { text: 'Delete this note? ' }),
                'It cannot be undone (a deletion entry stays in the history, without the text).',
                h(
                  'div',
                  { class: 'row', style: 'margin-top:6px' },
                  h('button', {
                    class: 'btn sm',
                    type: 'button',
                    text: 'Yes, delete',
                    onclick: async () => {
                      try {
                        await api(`/research/notes/${enc(n.id)}?revision=${n.revision}`, undefined, 'DELETE');
                        drawn.delete('history');
                        drawn.delete('summary');
                        loadList();
                      } catch (x) {
                        m.err(x.message);
                      }
                    },
                  }),
                  h('button', { class: 'btn sm', type: 'button', text: 'Keep it', onclick: view })
                )
              )
            );
          }
          view();
          return card;
        }
        loadList();
      },

      async thesis(p) {
        if (!sym) return needSym(p);
        busy(p, 'Loading theses…');
        let r;
        try {
          r = await api(`/research/theses?symbol=${enc(sym)}`);
        } catch (e) {
          if (alive()) {
            p.replaceChildren(storeErr(e, () => redraw('thesis')));
            done(p);
          }
          return;
        }
        if (!alive()) return;
        const detail = h('div', {}),
          newBtn = h('button', { class: 'btn pri', type: 'button', text: '+ New thesis', onclick: () => editor(null) });
        const list = r.theses.length
          ? h(
              'ul',
              { class: 'rw-tlist' },
              r.theses.map(t =>
                h(
                  'li',
                  {},
                  h(
                    'button',
                    { type: 'button', class: 'wl-item', onclick: () => show(t.id) },
                    tagOf(STANCE, t.stance),
                    tagOf(TSTATUS, t.status),
                    h('span', { class: 'wl-name', text: t.title }),
                    h('span', { class: 'dim', text: `updated ${tsLocal(t.updated_at)} · rev ${t.revision}` })
                  )
                )
              )
            )
          : empty(
              'No thesis yet',
              'A thesis records your view, the evidence for it, its risks and what would prove it wrong. It is never scored by the system.'
            );
        p.replaceChildren(
          storageWarn(),
          panel(
            `Theses for ${sym}`,
            [
              h(
                'div',
                { class: 'row rw-head' },
                newBtn,
                h('span', {
                  class: 'dim',
                  text: 'Keep several theses per symbol (for example a bull and a bear case); closed and invalidated ones stay in the record.',
                })
              ),
              list,
            ],
            null,
            userTag()
          ),
          detail
        );
        done(p);
        if (r.theses.length) show(r.theses[0].id);
        async function show(id) {
          detail.replaceChildren(loading('Loading thesis…'));
          let t;
          try {
            t = await api(`/research/theses/${enc(id)}`);
          } catch (e) {
            detail.replaceChildren(errBox(e, () => show(id)));
            return;
          }
          const m = msgLine();
          const setStatus = st => async () => {
            try {
              await api(`/research/theses/${enc(t.id)}`, { status: st, revision: t.revision }, 'PUT');
              redraw('thesis');
              drawn.delete('history');
              drawn.delete('summary');
            } catch (x) {
              m.err(x.message);
            }
          };
          const items = (f, label) =>
            t[f] && t[f].length
              ? h(
                  'div',
                  { class: 'rw-tsec' },
                  h('h3', { text: label }),
                  h(
                    'ul',
                    {},
                    t[f].map(it =>
                      typeof it === 'string'
                        ? h('li', { text: it })
                        : h(
                            'li',
                            {},
                            h('span', { text: it.text }),
                            ' ',
                            it.source
                              ? h('span', { class: 'tag rw-src-tag', title: 'Source you cited', text: 'Source: ' + it.source })
                              : h('span', {
                                  class: 'tag rw-op-tag',
                                  title: 'No source given: your own statement',
                                  text: 'Your view, unsourced',
                                })
                          )
                    )
                  )
                )
              : '';
          const hist = h(
            'details',
            { class: 'rw-hist' },
            h('summary', {
              text: `Revision history (${t.history.length}${t.history_pruned ? ` kept, ${t.history_pruned} older pruned` : ''})`,
            }),
            h(
              'ol',
              { reversed: true },
              t.history.map(v =>
                h(
                  'li',
                  {},
                  h('b', { text: `Revision ${v.rev}` }),
                  ' ',
                  h('span', { class: 'dim', text: tsLocal(v.at) }),
                  h(
                    'ul',
                    {},
                    Object.entries(v.changes).map(([k, c]) =>
                      h('li', { text: k === 'created' ? 'Created' : `${k.replace('_', ' ')}: ${rwShort(c.from)} → ${rwShort(c.to)}` })
                    )
                  )
                )
              )
            )
          );
          detail.replaceChildren(
            panel(
              t.title,
              [
                h(
                  'div',
                  { class: 'row rw-head' },
                  tagOf(STANCE, t.stance),
                  tagOf(TSTATUS, t.status),
                  h('span', {
                    class: 'dim',
                    text: `Created ${tsLocal(t.created_at)} · updated ${tsLocal(t.updated_at)} · status since ${tsLocal(
                      t.status_changed_at
                    )} · revision ${t.revision}`,
                  })
                ),
                h(
                  'dl',
                  { class: 'kv' },
                  h('dt', { text: 'Time horizon' }),
                  h('dd', { text: t.time_horizon || '—' }),
                  h('dt', { text: 'Your confidence' }),
                  h('dd', { text: t.confidence ? `${t.confidence} of 5 (your own label; not a probability)` : 'not set' })
                ),
                t.summary ? h('div', { class: 'rw-body', text: t.summary }) : '',
                ...RW_LISTS.map(([f, l]) => items(f, l)),
                hist,
                h(
                  'div',
                  { class: 'row', style: 'margin-top:8px' },
                  h('button', { class: 'btn sm', type: 'button', text: 'Edit', onclick: () => editor(t) }),
                  t.status !== 'under_review'
                    ? h('button', { class: 'btn sm', type: 'button', text: 'Mark under review', onclick: setStatus('under_review') })
                    : '',
                  t.status !== 'invalidated'
                    ? h('button', { class: 'btn sm', type: 'button', text: 'Mark invalidated', onclick: setStatus('invalidated') })
                    : '',
                  t.status !== 'closed'
                    ? h('button', { class: 'btn sm', type: 'button', text: 'Close', onclick: setStatus('closed') })
                    : '',
                  t.status !== 'open' ? h('button', { class: 'btn sm', type: 'button', text: 'Reopen', onclick: setStatus('open') }) : '',
                  h('button', {
                    class: 'btn sm',
                    type: 'button',
                    text: 'Delete…',
                    onclick: () => {
                      detail.append(
                        note(
                          'warn',
                          h('b', { text: 'Delete this thesis and its revision history? ' }),
                          'This cannot be undone. Closing or invalidating keeps the record instead.',
                          h(
                            'div',
                            { class: 'row', style: 'margin-top:6px' },
                            h('button', {
                              class: 'btn sm',
                              type: 'button',
                              text: 'Yes, delete',
                              onclick: async () => {
                                try {
                                  await api(`/research/theses/${enc(t.id)}?revision=${t.revision}`, undefined, 'DELETE');
                                  drawn.delete('history');
                                  drawn.delete('summary');
                                  redraw('thesis');
                                } catch (x) {
                                  m.err(x.message);
                                }
                              },
                            }),
                            h('button', { class: 'btn sm', type: 'button', text: 'Keep it', onclick: () => show(t.id) })
                          )
                        )
                      );
                    },
                  }),
                  m
                ),
              ],
              'Status changes only when you change it. The workspace never marks a thesis right or wrong.',
              userTag()
            )
          );
        }
        function editor(t) {
          const L = caps ? caps.limits : {},
            f = t || {
              title: '',
              stance: 'neutral',
              status: 'open',
              summary: '',
              time_horizon: '',
              confidence: null,
              evidence: [],
              risks: [],
              catalysts: [],
              assumptions: [],
              invalidation: [],
              sources: [],
            };
          const fld = (id, label, el, hint) =>
            h(
              'div',
              { class: 'fld' },
              h('label', { for: id, text: label }),
              el,
              hint ? h('span', { class: 'dim rw-small', text: hint }) : ''
            );
          const sel = (id, opts, v) => {
            const s = h(
              'select',
              { class: 'sel', id },
              opts.map(([k, l]) => h('option', { value: k, text: l }))
            );
            s.value = v == null ? '' : String(v);
            return s;
          };
          const ta = (id, v, rows) => {
            const x = h('textarea', { class: 'inp rw-wide', id, rows: String(rows || 3) });
            x.value = v || '';
            return x;
          };
          const title = h('input', {
            class: 'inp rw-wide',
            id: 'rw-t-title',
            value: f.title,
            maxlength: String(L.title_max_chars || 120),
            autocomplete: 'off',
          });
          const stance = sel(
              'rw-t-stance',
              [
                ['bullish', 'Bullish'],
                ['bearish', 'Bearish'],
                ['neutral', 'Neutral'],
              ],
              f.stance
            ),
            status = sel(
              'rw-t-status',
              [
                ['open', 'Open'],
                ['under_review', 'Under review'],
                ['invalidated', 'Invalidated'],
                ['closed', 'Closed'],
              ],
              f.status
            );
          const conf = sel(
            'rw-t-conf',
            [
              ['', 'Not set'],
              ['1', '1 (low)'],
              ['2', '2'],
              ['3', '3'],
              ['4', '4'],
              ['5', '5 (high)'],
            ],
            f.confidence
          );
          const horizon = h('input', {
            class: 'inp',
            id: 'rw-t-hz',
            value: f.time_horizon || '',
            maxlength: '60',
            placeholder: 'e.g. 12-18 months',
            autocomplete: 'off',
          });
          const summary = ta('rw-t-sum', f.summary, 4),
            lists = {};
          for (const [k] of RW_LISTS) lists[k] = ta(`rw-t-${k}`, k === 'evidence' ? evToText(f.evidence) : (f[k] || []).join('\n'), 3);
          const m = msgLine();
          const body = () => {
            const b = {
              title: title.value,
              stance: stance.value,
              status: status.value,
              summary: summary.value || null,
              time_horizon: horizon.value || null,
              confidence: conf.value ? Number(conf.value) : null,
            };
            for (const [k] of RW_LISTS) b[k] = k === 'evidence' ? evFromText(lists[k].value) : rwLines(lists[k].value);
            return b;
          };
          const form = h(
            'form',
            {
              class: 'rw-form',
              onsubmit: async e => {
                e.preventDefault();
                try {
                  const out = t
                    ? await api(`/research/theses/${enc(t.id)}`, { ...body(), revision: t.revision }, 'PUT')
                    : await api('/research/theses', { symbol: sym, ...body() });
                  drawn.delete('history');
                  drawn.delete('summary');
                  redraw('thesis');
                  setTimeout(() => m.ok('Saved revision ' + out.revision + '.'), 0);
                } catch (x) {
                  m.err(x.status === 409 ? x.message + ' Your text is still in the form.' : x.message);
                }
              },
            },
            fld('rw-t-title', 'Title', title),
            h(
              'div',
              { class: 'row' },
              fld('rw-t-stance', 'Stance', stance),
              fld('rw-t-status', 'Status', status),
              fld('rw-t-hz', 'Time horizon', horizon),
              fld('rw-t-conf', 'Your confidence (1-5)', conf, 'Your own label, never converted into a probability.')
            ),
            fld('rw-t-sum', 'Thesis summary', summary),
            ...RW_LISTS.map(([k, l]) =>
              fld(
                `rw-t-${k}`,
                l + ' (one per line)',
                lists[k],
                k === 'evidence'
                  ? 'Add a source after “ | ”, e.g. “Services were 25% of revenue | FY2026 10-K”. Lines without a source are shown as your own view.'
                  : k === 'invalidation'
                  ? 'What would prove this thesis wrong?'
                  : ''
              )
            ),
            h(
              'div',
              { class: 'row' },
              h('button', { class: 'btn pri', type: 'submit', text: t ? 'Save revision' : 'Create thesis' }),
              h('button', { class: 'btn', type: 'button', text: 'Cancel', onclick: () => (t ? show(t.id) : detail.replaceChildren()) }),
              m
            )
          );
          detail.replaceChildren(
            panel(
              t ? `Edit: ${t.title}` : `New thesis on ${sym}`,
              form,
              t ? 'Saving records which fields changed, from what to what.' : null,
              userTag()
            )
          );
          title.focus();
        }
      },

      async history(p) {
        if (!sym) return needSym(p);
        busy(p, 'Loading research history…');
        let r;
        try {
          r = await api(`/research/history?symbol=${enc(sym)}`);
        } catch (e) {
          if (alive()) {
            p.replaceChildren(storeErr(e, () => redraw('history')));
            done(p);
          }
          return;
        }
        if (!alive()) return;
        const label = h('input', {
            class: 'inp',
            id: 'rw-snap-label',
            maxlength: '120',
            placeholder: 'e.g. Before Q3 results',
            autocomplete: 'off',
          }),
          m = msgLine(),
          snapBox = h('div', {});
        const snapForm = h(
          'form',
          {
            class: 'row',
            onsubmit: async e => {
              e.preventDefault();
              const b = e.target.querySelector('button');
              b.disabled = true;
              m.clear();
              try {
                await api('/research/snapshots', { symbol: sym, label: label.value || null });
                redraw('history');
              } catch (x) {
                m.err(x.message);
                b.disabled = false;
              }
            },
          },
          h('div', { class: 'fld' }, h('label', { for: 'rw-snap-label', text: 'Snapshot label (optional)' }), label),
          h('button', { class: 'btn', type: 'submit', text: 'Save snapshot of current data' }),
          m
        );
        const ev = r.events.length
          ? h(
              'ol',
              { class: 'rw-timeline' },
              r.events.map(e =>
                h(
                  'li',
                  {},
                  h('span', { class: 'dim rw-when', text: tsLocal(e.at) }),
                  h('b', { text: e.label }),
                  ' ',
                  h('span', { text: e.title || '' })
                )
              )
            )
          : empty('No research recorded yet', 'Notes, thesis changes and snapshots for this symbol appear here, newest first.');
        const snaps = r.snapshots.length
          ? h(
              'ul',
              { class: 'rw-tlist' },
              r.snapshots.map(s =>
                h(
                  'li',
                  { class: 'row' },
                  h('span', { text: `${tsLocal(s.created_at)}${s.label ? ' — ' + s.label : ''}` }),
                  h('button', { class: 'btn sm', type: 'button', text: 'View', onclick: () => viewSnap(s.id) }),
                  h('button', {
                    class: 'btn sm',
                    type: 'button',
                    text: 'Delete',
                    'aria-label': `Delete snapshot ${s.label || tsLocal(s.created_at)}`,
                    onclick: async () => {
                      try {
                        await api(`/research/snapshots/${enc(s.id)}`, undefined, 'DELETE');
                        redraw('history');
                      } catch (x) {
                        m.err(x.message);
                      }
                    },
                  })
                )
              )
            )
          : h('div', { class: 'dim', text: 'No snapshots saved.' });
        const revs = Object.entries(r.thesis_revisions).map(([id, t]) =>
          h(
            'details',
            {},
            h('summary', { text: `${t.title} — ${t.revisions.length} revision(s)` }),
            h(
              'ol',
              { reversed: true },
              t.revisions.map(v =>
                h(
                  'li',
                  {},
                  h('span', { class: 'dim', text: tsLocal(v.at) + ' · ' }),
                  Object.entries(v.changes)
                    .map(([k, c]) => (k === 'created' ? 'created' : `${k.replace('_', ' ')}: ${rwShort(c.from)} → ${rwShort(c.to)}`))
                    .join('; ')
                )
              )
            )
          )
        );
        p.replaceChildren(
          note(
            '',
            h('b', { text: 'What each record is. ' }),
            'Notes and thesis revisions are your own entries with the time you made them. Snapshots store what the provider returned when you saved them — not a reconstruction of what was known earlier. The Fundamentals and Technical tabs always show current provider data.'
          ),
          h(
            'div',
            { class: 'grid rw-two' },
            panel(
              'Activity (newest first)',
              [ev, r.activity_pruned ? note('', `${r.activity_pruned} older entries were pruned to keep the file small.`) : ''],
              null,
              userTag()
            ),
            h(
              'div',
              {},
              panel(
                'Snapshots',
                [snapForm, snaps, snapBox],
                'A snapshot records a fixed set of fundamentals and technical values with their retrieval time.',
                null
              ),
              revs.length ? panel('Thesis revisions', revs, null, userTag()) : ''
            )
          )
        );
        done(p);
        async function viewSnap(id) {
          snapBox.replaceChildren(loading('Loading snapshot…'));
          try {
            const s = await api(`/research/snapshots/${enc(id)}`),
              d = s.data;
            snapBox.replaceChildren(
              h(
                'div',
                { class: 'rw-snap' },
                h('b', { text: `Saved ${tsLocal(s.created_at)}` }),
                h('div', {
                  class: 'dim rw-small',
                  text: `${d.note} Provider data retrieved ${tsLocal(s.provider_retrieved_ts)}${
                    d.technical_bar ? `; technical values on the daily bar of ${d.technical_bar}` : ''
                  }.`,
                }),
                d.fundamentals
                  ? h('div', { class: 'rw-ms' }, d.fundamentals.map(rwMetricRow))
                  : note('warn', `Fundamentals were not available: ${d.fundamentals_status}`),
                d.technical
                  ? h(
                      'dl',
                      { class: 'kv' },
                      Object.entries(d.technical)
                        .filter(([k]) => k !== 'returns')
                        .map(([k, v]) => [
                          h('dt', { text: k.replace(/_/g, ' ') }),
                          h('dd', { text: v == null ? '—' : typeof v === 'number' ? nf(v, 2) : String(v) }),
                        ])
                    )
                  : note('warn', `Technical values were not available: ${d.technical_status}`)
              )
            );
          } catch (e) {
            snapBox.replaceChildren(errBox(e, () => viewSnap(id)));
          }
        }
      },

      async compare(p) {
        const max = caps ? caps.compare_max_symbols : 4;
        const inp = h('input', {
          class: 'inp rw-wide',
          id: 'rw-cmp',
          value: cfg.cmp || (sym ? sym + ', ' : ''),
          maxlength: '200',
          placeholder: 'e.g. AAPL, MSFT, NSE:TCS',
          autocomplete: 'off',
          spellcheck: 'false',
        });
        const out = h('div', { class: 'minw0', 'aria-live': 'polite' }),
          m = msgLine();
        const fromWl = h('button', {
          class: 'btn sm',
          type: 'button',
          text: `Use my default watchlist (first ${max})`,
          onclick: async () => {
            try {
              await wlLoad();
              const w = wlDefault();
              if (!w || !w.symbols.length) {
                m.err('Your default watchlist is empty.');
                return;
              }
              inp.value = w.symbols.slice(0, max).join(', ');
            } catch (x) {
              m.err(x.message);
            }
          },
        });
        const runCompare = async () => {
          const b = form.querySelector('button[type=submit]');
          cfg.cmp = inp.value;
          save();
          m.clear();
          b.disabled = true;
          out.setAttribute('aria-busy', 'true');
          out.replaceChildren(loading('Collecting evidence (fundamentals may need a few provider requests per symbol)…'));
          try {
            const r = await api(
              `/research/compare?symbols=${enc(
                inp.value
                  .split(',')
                  .map(s => s.trim())
                  .filter(Boolean)
                  .join(',')
              )}`
            );
            drawCompare(out, r);
          } catch (x) {
            out.replaceChildren(errBox(x, runCompare));
          } finally {
            b.disabled = false;
            out.setAttribute('aria-busy', 'false');
          }
        };
        const form = h(
          'form',
          {
            class: 'row',
            onsubmit: e => {
              e.preventDefault();
              runCompare();
            },
          },
          h(
            'div',
            { class: 'fld', style: 'flex:1 1 260px' },
            h('label', { for: 'rw-cmp', text: `Symbols to compare (2-${max}, comma-separated)` }),
            inp
          ),
          h('button', { class: 'btn pri', type: 'submit', text: 'Compare' }),
          fromWl,
          m
        );
        p.replaceChildren(
          panel(
            'Compare research evidence',
            [
              form,
              h('div', {
                class: 'dim rw-small',
                text: 'Columns stay in the order you enter them. Nothing is ranked or scored; rows that should not be compared directly (different currencies, reporting periods or bases) are flagged.',
              }),
            ],
            null,
            provTag()
          ),
          out
        );
        done(p);
      },
    };
    function drawCompare(out, r) {
      const cols = r.columns,
        groups = [];
      for (const row of r.rows) {
        let g = groups.find(x => x.name === row.group);
        if (!g) groups.push((g = { name: row.group, rows: [] }));
        g.rows.push(row);
      }
      const cell = (c, id) =>
        !c
          ? h('span', { class: 'dim', title: 'No data for this symbol', text: '—' })
          : c.status !== 'ok'
          ? h('span', { title: c.reason || '' }, tagOf(RW_STATUS, c.status === 'unavailable' ? 'unavailable' : c.status))
          : h(
              'span',
              {},
              c.unit === 'text' ? String(c.value) : c.unit === 'index' ? nf(c.value, 1) : rwValue({ ...c, id }),
              c.period_end ? h('span', { class: 'dim rw-cell-sub', text: (RW_BASIS[c.basis] || '') + ' ' + c.period_end }) : ''
            );
      const head = h(
        'tr',
        {},
        h('th', { scope: 'col', text: 'Metric' }),
        cols.map(c =>
          h(
            'th',
            { scope: 'col' },
            h('a', {
              href: '#/workspace',
              onclick: e => {
                e.preventDefault();
                setSymbol(c.symbol);
              },
              text: c.symbol,
            }),
            h('div', {
              class: 'dim rw-cell-sub',
              text: [
                c.name,
                c.currency && c.currency.trading,
                c.research
                  ? { active_thesis: 'active thesis', notes_only: 'notes', inactive_thesis: 'closed thesis', none: 'no research' }[
                      c.research.status
                    ]
                  : '',
              ]
                .filter(Boolean)
                .join(' · '),
            }),
            c.fundamentals_status && !['ok', 'partial'].includes(c.fundamentals_status)
              ? h('div', { class: 'dn rw-cell-sub', text: 'fundamentals: ' + c.fundamentals_status })
              : '',
            c.technical_status && c.technical_status !== 'ok'
              ? h('div', { class: 'dn rw-cell-sub', text: 'daily bars: ' + c.technical_status })
              : ''
          )
        )
      );
      const body = groups.map(g => [
        h('tr', { class: 'rw-grp' }, h('th', { scope: 'rowgroup', colspan: String(cols.length + 1), text: g.name })),
        ...g.rows.map(row =>
          h(
            'tr',
            { class: row.comparable ? '' : 'rw-flagged' },
            h(
              'th',
              { scope: 'row' },
              row.label,
              row.flags.map(f => h('div', { class: 'rw-flag', text: '⚠ ' + f.text }))
            ),
            row.cells.map(c => h('td', { class: 'num' }, cell(c, row.id)))
          )
        ),
      ]);
      const research = h(
        'tr',
        {},
        h('th', { scope: 'row', text: 'Active thesis (yours)' }),
        cols.map(c =>
          h(
            'td',
            {},
            c.research && c.research.active ? [tagOf(STANCE, c.research.active.stance), ' ', tagOf(TSTATUS, c.research.active.status)] : '—'
          )
        )
      );
      out.replaceChildren(
        (r.warnings || []).length
          ? note(
              'warn',
              h(
                'ul',
                { class: 'pi-warn' },
                r.warnings.map(w => h('li', { text: w }))
              )
            )
          : '',
        h(
          'div',
          { class: 'tw', tabindex: '0', role: 'region', 'aria-label': 'Research comparison (scrollable)' },
          h(
            'table',
            { class: 'rw-cmp' },
            h('caption', { class: 'sr', text: 'Research comparison' }),
            h('thead', {}, head),
            h(
              'tbody',
              {},
              body,
              h('tr', { class: 'rw-grp' }, h('th', { scope: 'rowgroup', colspan: String(cols.length + 1), text: 'Your research' })),
              research
            )
          )
        ),
        h('div', {
          class: 'dim rw-small',
          text: `${r.note} Generated ${tsLocal(r.generated_at)} · ${r.downloads.daily_history} daily-history download(s), ${
            r.downloads.daily_history_cache_hits
          } from cache. ${r.disclaimer}`,
        })
      );
    }
    select(cfg.tab);
  };
  const rwShort = v =>
    v == null
      ? '—'
      : Array.isArray(v)
      ? `${v.length} item${v.length === 1 ? '' : 's'}`
      : (s => (s.length > 60 ? s.slice(0, 59) + '…' : s))(String(v).replace(/_/g, ' '));
  const apiUrl = path => (window.__API_BASE__ || '').replace(/\/$/, '') + '/api/v2' + path;

  VIEWS.risk = async root => {
    root.append(
      h('h1', { text: 'Risk & Exposure' }),
      h(
        'p',
        { class: 'sub' },
        'Exposure of the paper portfolio, the limits every order must pass, and a position-size calculator. Portfolio-level volatility, drawdown, concentration and benchmark comparison: ',
        h('a', { href: '#/intelligence', text: 'Portfolio Intelligence' }),
        '.'
      )
    );
    const body = h('div', {});
    root.append(body);
    body.append(loading());
    try {
      const r = await api('/risk');
      if (!body.isConnected) return;
      body.replaceChildren();
      S.portfolioSyms = (r.positions || []).map(x => x.symbol);
      updateTopPills();
      const eqInfo = equityMissingNote(r.positions, r);
      const res = h('div', {});
      body.append(
        bento(
          h(
            'div',
            { class: 'c12 grid g3' },
            metric(
              'Equity (paper)' + (eqInfo ? eqInfo.suffix : ''),
              r.equity_estimate == null ? '—' : r.currency ? money(r.equity_estimate, r.currency) : nf(r.equity_estimate),
              eqInfo ? 'wn' : '',
              r.equity_reason || (eqInfo ? `Excludes unpriced holdings: ${eqInfo.syms}` : '')
            ),
            metric('Cash weight', r.cash_weight_pct == null ? '—' : nf(r.cash_weight_pct, 1) + '%'),
            metric('Largest position', r.largest_position_pct == null ? '—' : nf(r.largest_position_pct, 1) + '%')
          ),
          eqInfo ? h('div', { class: 'c12' }, eqInfo.banner) : '',
          panel(
            'Exposure by position',
            r.positions.length
              ? table(
                  [
                    { h: 'Symbol', f: p => p.symbol },
                    { h: 'Ccy', f: p => p.currency || '—' },
                    {
                      h: 'Weight',
                      f: p =>
                        p.weight_pct == null
                          ? '—'
                          : h(
                              'div',
                              { style: 'min-width:120px' },
                              h('div', { class: 'bar' }, h('i', { style: `width:${Math.min(100, p.weight_pct)}%` })),
                              nf(p.weight_pct, 1) + '%'
                            ),
                    },
                    { h: 'Vol (ann.)', num: 1, f: p => (p.vol_annualized_pct == null ? 'n/a' : nf(p.vol_annualized_pct, 1) + '%') },
                    { h: 'Max DD 1y', num: 1, f: p => (p.max_drawdown_1y_pct == null ? 'n/a' : nf(p.max_drawdown_1y_pct, 1) + '%') },
                  ],
                  r.positions
                )
              : empty('No exposure', 'The paper portfolio is all cash.'),
            r.note,
            null,
            'c7'
          ),
          panel(
            'Active limits',
            h(
              'dl',
              { class: 'kv' },
              Object.entries(r.limits).flatMap(([k, v]) => [
                h('dt', { text: k.replace(/_/g, ' ') }),
                h('dd', { text: v == null ? 'disabled' : String(v) }),
              ]),
              h('dt', { text: 'trades today' }),
              h('dd', { text: r.trades_today })
            ),
            'Configured in .env; enforced server-side on every order.',
            null,
            'c5'
          ),
          panel(
            'Position-size calculator',
            [
              h(
                'form',
                {
                  class: 'row',
                  onsubmit: async e => {
                    e.preventDefault();
                    const f = e.target;
                    const calcSize = async () => {
                      try {
                        const z = await api(
                          `/risk/size?symbol=${encodeURIComponent(f.sym.value)}&risk_pct=${f.rp.value}&stop_pct=${f.sp.value}`
                        );
                        res.replaceChildren(
                          note(
                            'ok',
                            `Suggested quantity ${z.suggested_quantity} at ${money(z.price, z.currency)} (quote ${
                              z.quote_freshness
                            }). By risk: ${z.quantity_by_risk}; cap from limits/cash: ${z.quantity_cap_by_limits}.`
                          ),
                          z.cash_currency_note ? h('div', { class: 'dim', text: z.cash_currency_note }) : null,
                          h('div', { class: 'dim', text: z.formula })
                        );
                      } catch (er) {
                        res.replaceChildren(errBox(er, calcSize));
                      }
                    };
                    calcSize();
                  },
                },
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'rs', text: 'Symbol' }),
                  h('input', { class: 'inp', id: 'rs', name: 'sym', value: S.symbol, required: true })
                ),
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'rp', text: 'Risk per trade, % of equity' }),
                  h('input', { class: 'inp', id: 'rp', name: 'rp', value: 1, style: 'width:90px' })
                ),
                h(
                  'div',
                  { class: 'fld' },
                  h('label', { for: 'sp', text: 'Stop distance, %' }),
                  h('input', { class: 'inp', id: 'sp', name: 'sp', value: 5, style: 'width:90px' })
                ),
                h('button', { class: 'btn', type: 'submit', text: 'Calculate' })
              ),
              res,
            ],
            null,
            null,
            'c12'
          )
        )
      );
    } catch (e) {
      body.replaceChildren(errBox(e, () => render()));
    }
  };

  VIEWS.health = async root => {
    root.append(
      h(
        'div',
        { class: 'page-head' },
        h('h1', { text: 'Data & Model Health' }),
        h('button', { class: 'btn sm', type: 'button', text: 'Refresh', onclick: () => render() })
      ),
      h('p', { class: 'sub', text: 'Measured, not claimed: provider outcomes, latencies, caches, background jobs and saved models.' })
    );
    const body = h('div', {});
    root.append(body);
    body.append(loading());
    try {
      const d = await api('/health'),
        m = d.market_data;
      body.replaceChildren();
      const lat = m.measured_latency_ms;
      const L = k => (lat[k].samples ? `median ${lat[k].median} ms · p95 ${lat[k].p95} ms (n=${lat[k].samples})` : 'no samples yet');
      body.append(
        bento(
          panel(
            'Market-data providers',
            table(
              [
                { h: 'Provider', f: p => p.provider },
                { h: 'Configured', f: p => (p.configured ? 'yes' : 'no') },
                { h: 'Real-time entitlement', f: p => (p.supplies_realtime ? 'yes (per credential)' : 'no — never labelled Live') },
                { h: 'Coverage', f: p => (Array.isArray(p.covers_exchanges) ? p.covers_exchanges.join(', ') : p.covers_exchanges) },
                { h: 'OK / fail', num: 1, f: p => `${p.successes} / ${p.failures}` },
                { h: 'Circuit', f: p => (p.circuit_open ? h('span', { class: 'dn', text: 'open (cooling down)' }) : 'closed') },
                { h: 'Last error', f: p => (p.last_error ? h('span', { class: 'dn', text: p.last_error }) : '—') },
              ],
              m.providers
            ),
            `Measured latency — quotes: ${L('quote')}; history: ${L('history')}`,
            null,
            'c12'
          ),
          panel(
            'Caches & coalescing',
            h(
              'dl',
              { class: 'kv' },
              ...['quote', 'history', 'candles']
                .filter(k => m.caches[k])
                .flatMap(k => [
                  h('dt', { text: `${k} cache` }),
                  h('dd', {
                    text: `${m.caches[k].entries}/${m.caches[k].maxsize} entries · ${m.caches[k].hits} hits · ${m.caches[k].misses} misses`,
                  }),
                ]),
              h('dt', { text: 'Coalesced upstream requests' }),
              h('dd', { text: m.coalesced_requests }),
              h('dt', { text: 'Cached forecasts' }),
              h('dd', { text: d.forecast_cache_entries }),
              h('dt', { text: 'News feeds configured' }),
              h('dd', { text: d.news_feeds_configured })
            ),
            null,
            null,
            'c6'
          ),
          panel(
            'AI providers',
            table(
              [
                { h: 'Provider', f: p => p.label },
                { h: 'State', f: p => p.state.replace(/_/g, ' ') },
                { h: 'Calls / fails', num: 1, f: p => `${p.calls} / ${p.failures}` },
                { h: 'Cooling down', f: p => (p.cooling_down ? 'yes' : 'no') },
              ],
              d.ai
            ),
            null,
            null,
            'c6'
          ),
          panel(
            'Measured performance (this server process only)',
            Object.keys(d.performance).length
              ? table(
                  [
                    { h: 'Operation', f: r => r.k },
                    { h: 'Samples', num: 1, f: r => r.v.samples },
                    { h: 'Median', num: 1, f: r => nf(r.v.median_ms, 1) + ' ms' },
                    { h: 'p95', num: 1, f: r => nf(r.v.p95_ms, 1) + ' ms' },
                    { h: 'Max', num: 1, f: r => nf(r.v.max_ms, 1) + ' ms' },
                  ],
                  Object.entries(d.performance).map(([k, v]) => ({ k, v })),
                  { label: 'Measured latencies' }
                )
              : empty('Nothing measured yet', 'Latencies appear here after the operations run. No value is pre-filled.'),
            'Wall-clock times recorded by the app itself (quote/history upstream calls, feature engineering, model train/load/inference, AI requests, backtests, API endpoints).',
            null,
            'c12'
          ),
          panel(
            'Provider verification records (real requests only)',
            d.verification.records.length
              ? table(
                  [
                    { h: 'Provider', f: r => r.provider },
                    { h: 'Endpoint class', f: r => r.endpoint_class },
                    { h: 'Instrument', f: r => r.instrument || '—' },
                    {
                      h: 'Outcome',
                      f: r =>
                        h('span', { class: 'tag ' + (r.outcome === 'PASS' ? 'ok' : r.outcome === 'FAIL' ? 'no' : ''), text: r.outcome }),
                    },
                    { h: 'UTC time', f: r => r.utc },
                    {
                      h: 'Evidence / detail',
                      f: r =>
                        r.detail ||
                        (r.evidence && r.evidence.freshness_category
                          ? `freshness: ${r.evidence.freshness_category}`
                          : r.evidence && r.evidence.rows
                          ? `${r.evidence.rows} bars to ${r.evidence.last_bar}`
                          : r.evidence && r.evidence.model
                          ? `model ${r.evidence.model}`
                          : ''),
                    },
                  ],
                  d.verification.records
                )
              : empty(
                  'Nothing has been verified against a real provider',
                  'Run  python scripts/verify_providers.py  on your machine with your credentials. Until then every provider is UNVERIFIED.'
                ),
            d.verification.note,
            null,
            'c12'
          ),
          panel(
            'Background jobs',
            d.jobs.length
              ? table(
                  [
                    { h: 'Job', f: j => j.id },
                    { h: 'Status', f: j => j.status },
                    { h: 'Stage', f: j => j.stage },
                    {
                      h: 'Timings (ms)',
                      f: j =>
                        Object.entries(j.timings || {})
                          .map(([a, b]) => `${a}:${b}`)
                          .join(' '),
                    },
                    { h: 'Error', f: j => j.error || '' },
                  ],
                  d.jobs
                )
              : empty('No jobs yet', 'Run a forecast to see training timings.'),
            null,
            null,
            'c6'
          ),
          panel(
            'Saved LSTM checkpoints',
            d.checkpoints.length
              ? table(
                  [
                    { h: 'Name', f: c => c.name },
                    { h: 'Ticker', f: c => c.ticker },
                    { h: 'Target', f: c => c.lstm_prediction_target },
                    { h: 'Lookback', num: 1, f: c => c.lookback },
                    { h: 'Saved', f: c => tsLocal(c.saved_at) },
                  ],
                  d.checkpoints
                )
              : empty('No checkpoints', 'Created automatically after the first forecast per instrument.'),
            null,
            null,
            'c6'
          )
        )
      );
    } catch (e) {
      body.replaceChildren(errBox(e, () => render()));
    }
  };

  async function drawWorkstationData(box) {
    box.replaceChildren(loading('Checking storage…'));
    let st;
    try {
      st = await api('/workstation/storage');
    } catch (e) {
      box.replaceChildren(errBox(e, () => drawWorkstationData(box)));
      return;
    }
    const msg = msgLine(),
      warnBox = h('div', { style: 'margin-top:6px' }),
      statusWrap = h('div');
    const NAMES = {
      watchlists: 'Watchlists',
      screener_presets: 'Screener presets',
      alerts: 'Alerts',
      research: 'Research notes & theses',
      paper_portfolio: 'Paper portfolio',
      trade_log: 'Trade log (CSV)',
    };
    const stateText = r => {
      if (!r.exists) return 'nothing saved yet';
      if (r.readable) {
        if (r.rows != null)
          return r.has_quarantined_data ? `saved (${r.rows} valid rows; damaged span will be quarantined)` : `saved (${r.rows} rows)`;
        return 'saved';
      }
      if (r.error === 'too_large')
        return 'exceeds JSON backup limit — use Raw CSV (export only, up to 50 MB; manual recovery beyond JSON limits)';
      const fix =
        r.k === 'paper_portfolio' || r.k === 'trade_log'
          ? `unreadable (${r.error || 'error'}) — export Raw CSV (export only) or restore a valid JSON backup`
          : 'unreadable — recover it on its page';
      return h('span', { class: 'dn', text: fix });
    };
    const renderStatus = s => {
      const d = s.durability;
      const rows = [...Object.entries(s.stores || {}), ...Object.entries(s.trading || {})].map(([k, v]) => ({ k, ...v }));
      statusWrap.replaceChildren(
        note(
          d.durable === false ? 'warn' : '',
          h('b', { text: d.durable === false ? 'Not persistent. ' : d.durable ? 'Persistent storage. ' : 'Local disk. ' }),
          d.note
        ),
        table(
          [
            { h: 'Saved data', f: r => NAMES[r.k] || r.k },
            { h: 'State', f: stateText },
            { h: 'Size', num: 1, f: r => (r.bytes ? `${nf(r.bytes / 1024, 1)} KB` : '—') },
          ],
          rows,
          { label: 'Workstation data files' }
        )
      );
    };
    renderStatus(st);
    const refreshStatus = async () => {
      try {
        renderStatus(await api('/workstation/storage'));
      } catch {
        /* keep visible messages intact */
      }
    };
    const showWarn = text => warnBox.replaceChildren(text ? note('warn', text) : '');
    const dl = h('button', {
      class: 'btn',
      type: 'button',
      text: '⤓ Download backup',
      onclick: async () => {
        dl.disabled = true;
        try {
          const w = await downloadFrom('/workstation/backup', 'workstation-backup.json');
          msg.ok(
            w
              ? 'Workstation backup downloaded with warnings (see below).'
              : 'Full backup downloaded (includes paper portfolio & trade log). Keep it somewhere safe.'
          );
          showWarn(w);
        } catch (x) {
          msg.err(x.message);
        } finally {
          dl.disabled = false;
        }
      },
    });
    const dlTrading = h('button', {
      class: 'btn sm',
      type: 'button',
      text: '⤓ Portfolio & trade log only',
      onclick: async () => {
        dlTrading.disabled = true;
        try {
          const w = await downloadFrom('/portfolio/backup', 'workstation-trading-backup.json');
          msg.ok(w ? 'Trading backup downloaded with warnings (see below).' : 'Paper portfolio & trade log backup downloaded.');
          showWarn(w);
        } catch (x) {
          msg.err(x.message);
        } finally {
          dlTrading.disabled = false;
        }
      },
    });
    const dlCsv = h('button', {
      class: 'btn sm',
      type: 'button',
      text: '⤓ Export trade log CSV',
      onclick: async () => {
        dlCsv.disabled = true;
        try {
          await downloadFrom('/portfolio/trade-log.csv', 'trade-log.csv');
          msg.ok('Reporting CSV downloaded (spreadsheet formula-safe; export-only).');
        } catch (x) {
          msg.err(x.message);
        } finally {
          dlCsv.disabled = false;
        }
      },
    });
    const dlRawCsv = h('button', {
      class: 'btn sm',
      type: 'button',
      text: '⤓ Raw CSV (export only)',
      onclick: async () => {
        dlRawCsv.disabled = true;
        try {
          await downloadFrom('/portfolio/trade-log.csv?raw=1', 'trade-log-raw.csv');
          msg.ok('Byte-exact raw CSV downloaded (export-only archival copy; cannot be uploaded to Restore backup).');
        } catch (x) {
          msg.err(x.message);
        } finally {
          dlRawCsv.disabled = false;
        }
      },
    });
    const file = h('input', { type: 'file', id: 'ws-restore-file', accept: 'application/json,.json', class: 'inp ws-file-input' });
    const fileMeta = h('div', {
      id: 'ws-restore-meta',
      class: 'dim fs-xs',
      text: 'No file selected — choose a .json backup (v1 or v2, max 8.0 MB compact payload; CSV files are export-only).',
    });
    const sure = h('input', { type: 'checkbox', id: 'ws-restore-ok' });
    const go2 = h('button', { class: 'btn', type: 'button', text: 'Restore backup', disabled: true });
    const sync = () => {
      go2.disabled = !(file.files && file.files.length && sure.checked);
    };
    file.addEventListener('change', async () => {
      sync();
      msg.clear();
      showWarn('');
      const f = file.files && file.files[0];
      if (!f) {
        fileMeta.textContent =
          'No file selected — choose a .json backup (v1 or v2, max 8.0 MB compact payload; CSV files are export-only).';
        return;
      }
      fileMeta.textContent = `Selected: ${f.name} (${nf(f.size / 1024, 1)} KB)`;
      if (f.size > 16000000) {
        showWarn('Selected file exceeds the 16.0 MB file read limit.');
        return;
      }
      try {
        const b = JSON.parse(await f.text());
        const wireBytes = new Blob([JSON.stringify({ backup: b, replace: true })]).size;
        if (wireBytes > 8000000) {
          showWarn('Compact restore payload exceeds the 8.0 MB server limit.');
          return;
        }
        if (b && b.version === 1)
          showWarn(
            'Version 1 backup selected: restores watchlists, presets, alerts and research only. Existing paper portfolio and trade log will remain untouched.'
          );
        else if (b && b.version === 2) {
          const parts = [];
          if (b.stores) parts.push(`workstation stores (${Object.keys(b.stores).join(', ')})`);
          if (b.paper_portfolio)
            parts.push(
              b.paper_portfolio.readable === false
                ? 'paper portfolio (unreadable in backup — skipped)'
                : b.paper_portfolio.exists
                ? 'paper portfolio'
                : 'paper portfolio (absent in backup — local file preserved)'
            );
          if (b.trade_log)
            parts.push(
              b.trade_log.readable === false
                ? 'trade log (excluded/unreadable — skipped)'
                : b.trade_log.exists
                ? `trade log (${
                    (b.trade_log.rows || []).length
                  } validated rows; merges live/today rows up to 10.0 MB; trading refusals leave workstation stores restored as partial restore)`
                : 'trade log (absent in backup — local log preserved)'
            );
          showWarn(`Version 2 backup (${nf(wireBytes / 1024, 1)} KB): ${parts.join(' · ')}.`);
        }
      } catch {
        /* wait for explicit Restore click so invalid JSON errors consistently in msg */
      }
    });
    sure.addEventListener('change', sync);
    go2.addEventListener('click', async () => {
      const f = file.files[0];
      if (!f) return;
      if (f.size > 16000000) {
        msg.err('This file is larger than 16.0 MB, the maximum readable backup file size.');
        return;
      }
      go2.disabled = true;
      try {
        let backup;
        try {
          backup = JSON.parse(await f.text());
        } catch {
          throw new Error('This file is not valid JSON.');
        }
        const wireBytes = new Blob([JSON.stringify({ backup, replace: true })]).size;
        if (wireBytes > 8000000) {
          msg.err('Compact backup payload exceeds the 8.0 MB maximum restore size.');
          return;
        }
        const r = await api('/workstation/restore', { backup, replace: true });
        const fmtCount = (k, n) => {
          const info = r.details && r.details[k];
          if (info && info.action === 'preserved_existing') return `${(NAMES[k] || k).toLowerCase()} preserved`;
          if (info && info.action === 'skipped_unreadable_in_backup') return `${(NAMES[k] || k).toLowerCase()} skipped`;
          if (info && info.action === 'rollback_failed') return `${(NAMES[k] || k).toLowerCase()} rollback failed`;
          if (info && info.action === 'rollback_incomplete') return `${(NAMES[k] || k).toLowerCase()} rollback incomplete`;
          if (info && (info.action === 'refused' || info.action === 'rolled_back'))
            return `${(NAMES[k] || k).toLowerCase()} refused (unchanged)`;
          if (k === 'paper_portfolio') return info && !info.exists ? 'empty paper portfolio' : `${n} paper position(s)`;
          if (k === 'trade_log') return `${n} trade log row(s)`;
          return `${n} ${(NAMES[k] || k).toLowerCase()}`;
        };
        const summary = Object.entries(r.restored || {})
          .map(([k, n]) => fmtCount(k, n))
          .join(', ');
        if (r.status === 'partial_rollback_failed' || r.rollback_failed || (r.partial && r.preserved_unchanged === false)) {
          const failInfo = r.failed && r.failed.trading ? r.failed.trading : null;
          const failDetail = failInfo && failInfo.message ? failInfo.message : 'rollback failed; recovery copies retained';
          msg.err(
            `Partial restore — TRADING ROLLBACK FAILED: restored ${
              summary || 'workstation stores'
            }; trading rollback attempted and failed (live trading state on disk may differ — verified recovery copies retained: ${failDetail}).`
          );
        } else if (r.partial || r.status === 'partial') {
          const failInfo = r.failed && r.failed.trading ? r.failed.trading : null;
          const failDetail = failInfo ? `${failInfo.error || 'refused'}: ${failInfo.message}` : 'trading section refused';
          msg.err(
            `Partial restore: restored ${
              summary || 'workstation stores'
            }; trading restore was refused/rolled back and existing trading data was verified unchanged (${failDetail}).`
          );
        } else if (r.warnings && r.warnings.length) {
          msg.ok(`Restored with warnings (see below): ${summary}. ${r.note || ''}`);
        } else {
          msg.ok(`Restored: ${summary}. ${r.note || ''}`);
        }
        showWarn(r.warnings && r.warnings.length ? r.warnings.join(' ') : '');
        WL.data = null;
        sure.checked = false;
        file.value = '';
        fileMeta.textContent =
          'No file selected — choose a .json backup (v1 or v2, max 8.0 MB compact payload; CSV files are export-only).';
        refreshStatus();
      } catch (x) {
        msg.err(x.message);
      } finally {
        sync();
      }
    });
    box.replaceChildren(
      statusWrap,
      h('div', { class: 'ws-dl-row' }, dl, dlTrading, dlCsv, dlRawCsv),
      h(
        'div',
        { class: 'ws-restore-box' },
        h('div', { class: 'ws-file-row' }, h('label', { for: 'ws-restore-file', text: 'Restore from JSON backup' }), file, fileMeta),
        h(
          'div',
          { class: 'ws-restore-actions' },
          h(
            'div',
            { class: 'ws-restore-check' },
            h('label', { class: 'pc-chk', for: 'ws-restore-ok' }, sure, 'Replace sections present in backup'),
            h('div', {
              class: 'dim fs-xs',
              text: 'Absent sections stay preserved; valid workstation stores still restore cleanly if trading is refused to protect existing disk state.',
            })
          ),
          go2
        )
      ),
      msg,
      warnBox
    );
  }

  VIEWS.settings = async root => {
    root.append(
      h('h1', { text: 'Settings' }),
      h('p', {
        class: 'sub',
        text: 'Server settings and secrets live in .env and need a restart. Nothing secret is shown or stored in the browser; the preferences below are non-secret and stay in this browser.',
      })
    );
    const pr = panel(
      'Browser preferences',
      h(
        'form',
        {
          class: 'row',
          onsubmit: e => {
            e.preventDefault();
            prefs.refresh = +e.target.rf.value;
            prefs.period = e.target.pp.value;
            store.set('ws.prefs', prefs);
            $('#refresh').value = prefs.refresh;
            schedule();
            setTheme(e.target.th.value);
            e.target.after(note('ok', 'Saved in this browser.'));
          },
        },
        h(
          'div',
          { class: 'fld' },
          h('label', { for: 'th', text: 'Color theme' }),
          h(
            'select',
            { class: 'sel', id: 'th', name: 'th' },
            [
              ['auto', 'Auto (system)'],
              ['dark', 'Dark (graphite)'],
              ['light', 'Light (paper)'],
            ].map(([v, t]) => h('option', { value: v, selected: getTheme() === v, text: t }))
          )
        ),
        h(
          'div',
          { class: 'fld' },
          h('label', { for: 'rf', text: 'Quote auto-refresh' }),
          h(
            'select',
            { class: 'sel', id: 'rf', name: 'rf' },
            [
              [0, 'Off (manual)'],
              [15, '15 s'],
              [30, '30 s'],
              [60, '1 min'],
              [300, '5 min'],
            ].map(([v, t]) => h('option', { value: v, selected: Number(prefs.refresh) === v, text: t }))
          )
        ),
        h(
          'div',
          { class: 'fld' },
          h('label', { for: 'pp', text: 'Default chart range' }),
          h(
            'select',
            { class: 'sel', id: 'pp', name: 'pp' },
            ['1mo', '3mo', '6mo', '1y', '2y', '5y'].map(p => h('option', { value: p, selected: p === prefs.period, text: p }))
          )
        ),
        h('button', { class: 'btn', type: 'submit', text: 'Save' })
      ),
      'Auto-refresh only re-fetches quotes; it never retrains models and pauses while the tab is hidden.',
      null,
      'c12'
    );
    const dataBox = h('div', {}),
      dataPanel = panel(
        'Workstation data & backup',
        dataBox,
        'Backup v2 JSON (max 8.0 MB compact payload; up to 10,000 trade rows) supports automated restore of workstation stores, paper portfolio state and validated trade logs (existing disk logs up to 10.0 MB can merge live/today rows; damaged bytes isolate into .quarantine-*.csv). Logs >10,000 rows download cleanly via Raw CSV (export only) up to 50.0 MB — CSV exports are NOT automatically restorable and recovery beyond JSON limits requires a separate manual process. Valid workstation stores still restore cleanly (partial restore) if trading restoration is refused to protect existing disk state. Excludes quotes, broker/AI/server secrets, live order ledger and file paths.',
        null,
        'c12'
      );
    const body = h('div', { class: 'c12' });
    root.append(bento(pr, dataPanel, body));
    drawWorkstationData(dataBox);
    try {
      const s = await api('/settings'),
        kv = o =>
          h(
            'dl',
            { class: 'kv' },
            Object.entries(o).flatMap(([k, v]) => [
              h('dt', { text: k.replace(/_/g, ' ') }),
              h('dd', { text: v == null ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v) }),
            ])
          );
      body.append(
        bento(
          panel('Data sources', kv(s.data), null, null, 'c6'),
          panel('Models', kv(s.models), null, null, 'c6'),
          panel(
            'Risk & trading',
            kv({ ...s.risk, ...s.trading }),
            'Paper is the default. Live trading needs ENABLE_LIVE_TRADING=true AND a 32+ character WEBAPP_LIVE_TRADING_TOKEN, and is available only through the gated classic flow.',
            null,
            'c6'
          ),
          panel(
            'AI provider readiness',
            (s.ai.providers || []).some(p => p.key_configured)
              ? table(
                  [
                    { h: 'Provider', f: p => p.id },
                    { h: 'Key variable', f: p => p.key_env },
                    { h: 'Key set', f: p => (p.key_configured ? 'yes' : 'no') },
                    { h: 'Model variable', f: p => p.model_env },
                    { h: 'Model', f: p => p.model || 'not set' },
                  ],
                  s.ai.providers.filter(p => p.key_configured)
                )
              : note('', 'No external AI provider keys are configured in .env.'),
            'Keys remain on the server.',
            null,
            'c6'
          ),
          h('div', { class: 'c12' }, note('', `${s.editable_in} News feeds: ${s.news.feeds_configured} configured (${s.news.env}).`))
        )
      );
    } catch (e) {
      body.append(errBox(e, () => render()));
    }
  };

  // Entertainment page, kept in its own files (cosmic.js, cosmic.css). It gets display helpers only, never S (quotes, forecasts, orders).
  if (window.CosmicView) VIEWS.cosmic = window.CosmicView({ h, api, panel, bento, note, errBox, loading, table, msgLine, store, tsLocal });

  /* ---------------------------------------------------------------- ticker tape (scrolling quote strip) */
  const TAPE_SYMBOLS = ['AAPL', 'MSFT', 'NVDA', 'GOOG', 'AMZN', 'TSLA', 'META', 'NSE:TCS', 'NSE:RELIANCE'];
  // Every tape item states its freshness (glyph + word), like the header quote does: a scrolling price with no
  // label reads as real-time even when the feed is delayed. Items are real buttons; the tape is ONE tab stop
  // (roving tabindex, ←/→ move between items) and the second, duplicated half exists only for the marquee
  // loop, so it is hidden from assistive tech and unfocusable.
  function buildTickerTape(quotes) {
    const scroll = $('#ticker-scroll');
    if (!scroll) return;
    if (scroll.contains(document.activeElement)) return; // never pull focus out from under a keyboard user; next refresh rebuilds
    const makeItem = (q, i, dup) => {
      const chg = q.price != null && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null;
      const [cls, g] = dir(chg || 0);
      const fullSym = symLabel(q) || q.symbol;
      const [fg, fl] = FRESH[q.freshness] || FRESH.unavailable;
      return h(
        'button',
        {
          type: 'button',
          class: `tick-item f-${q.freshness || 'unavailable'}`,
          tabindex: dup ? '-1' : i === 0 ? '0' : '-1',
          title: `${fullSym} · ${fl}${q.age_seconds != null ? ` (${age(q.age_seconds)} old)` : ''} · ${provenanceShort(q)}`,
          'aria-label': dup
            ? null
            : `${fullSym} ${q.price != null ? nf(q.price) : 'no price'}${
                chg != null ? ` ${g} ${nf(Math.abs(chg), 2)}%` : ''
              } ${fl}. Load instrument.`,
          onclick: () => setSymbol(fullSym),
        },
        h('span', { class: 'tick-sym', text: fullSym }),
        ' ',
        h('span', { class: 'tick-px', text: q.price != null ? nf(q.price) : '—' }),
        ' ',
        chg != null ? h('span', { class: `tick-chg ${cls}`, text: g + ' ' + nf(Math.abs(chg), 2) + '%' }) : '',
        h('span', { class: 'tick-fresh', 'aria-hidden': 'true', 'data-glyph': fg })
      );
    };
    scroll.replaceChildren(
      h(
        'div',
        { class: 'tick-half' },
        quotes.map((q, i) => makeItem(q, i, false))
      ),
      h(
        'div',
        { class: 'tick-half tick-dup', 'aria-hidden': 'true' },
        quotes.map((q, i) => makeItem(q, i, true))
      )
    );
    // Tape label summarises freshness so the strip never implies real-time data it does not have.
    const kinds = [...new Set(quotes.map(q => q.freshness || 'unavailable'))],
      lab = $('#tape-label');
    if (lab) {
      lab.textContent = !quotes.length
        ? 'Markets'
        : kinds.length === 1
        ? `Markets · ${(FRESH[kinds[0]] || FRESH.unavailable)[1]}`
        : 'Markets · Mixed freshness';
      lab.title = 'Freshness of the quotes in this tape; hover or focus an item for its source time.';
    }
  }
  function initTape() {
    const tape = $('#ticker-tape'),
      btn = $('#tape-toggle'),
      scroll = $('#ticker-scroll');
    if (!tape || !btn || !scroll) return;
    const apply = paused => {
      tape.classList.toggle('paused', paused);
      btn.setAttribute('aria-pressed', String(paused));
      btn.textContent = paused ? '▶' : '❚❚';
      const t = paused ? 'Resume market tape' : 'Pause market tape';
      btn.setAttribute('aria-label', t);
      btn.title = t;
    };
    apply(!!store.get('ws.tapePaused', false));
    btn.addEventListener('click', () => {
      const p = !tape.classList.contains('paused');
      store.set('ws.tapePaused', p);
      apply(p);
    });
    scroll.addEventListener('keydown', e => {
      // roving tabindex across the first (real) half only
      if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key)) return;
      const items = [...scroll.querySelectorAll('.tick-half:not(.tick-dup) .tick-item')],
        i = items.indexOf(document.activeElement);
      if (i < 0) return;
      e.preventDefault();
      const n =
        e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 : (i + (e.key === 'ArrowRight' ? 1 : -1) + items.length) % items.length;
      items.forEach((b, j) => b.setAttribute('tabindex', j === n ? '0' : '-1'));
      items[n].focus();
    });
  }
  async function loadTape() {
    try {
      const syms = [...new Set([...TAPE_SYMBOLS, ...(S.symbol ? [S.symbol] : [])])].slice(0, 10);
      const { quotes } = await api('/quotes?symbols=' + encodeURIComponent(syms.join(',')));
      buildTickerTape(quotes.filter(q => q.price != null));
      rememberQuotes('tape', quotes);
    } catch {
      /* non-critical, tape stays static */
    }
  }
  // Rail footer: every value comes from /api/v2/meta or the current quote. Until /meta answers it says so,
  // instead of asserting "Paper" / "Live Trading OFF" (which would be wrong on a server with ENABLE_LIVE_TRADING=true).
  function tradingStatus() {
    const t = S.meta && S.meta.trading;
    if (!t) return { orders: 'Checking…', live: 'Checking…', liveTitle: 'Waiting for the server (/api/v2/meta)' };
    return {
      orders: t.live_orders_via_this_api ? 'Live orders via this API' : 'Paper (simulated)',
      live: t.live_trading_enabled_in_env ? 'Enabled on server' : 'Disabled on server',
      liveTitle: t.live_trading_enabled_in_env
        ? 'ENABLE_LIVE_TRADING is on: real orders are possible only through the gated classic flow (second secret + typed confirmation). This workstation places paper orders only.'
        : 'ENABLE_LIVE_TRADING is off on the server: no real orders can be placed.',
    };
  }
  function updateRailFooter(q) {
    const mode = document.getElementById('rft-mode');
    const safe = document.getElementById('rft-safe');
    const sess = document.getElementById('rft-session');
    const fresh = document.getElementById('rft-fresh');
    const ts = tradingStatus();
    if (mode) mode.textContent = ts.orders;
    if (safe) {
      safe.textContent = ts.live;
      safe.title = ts.liveTitle;
      safe.className = S.meta && S.meta.trading && S.meta.trading.live_trading_enabled_in_env ? 'warn-label' : '';
    }
    if (sess)
      sess.textContent = !S.symbol
        ? 'No instrument'
        : !q
        ? 'Loading…'
        : q.session
        ? `${q.session} · ${symLabel(q) || S.symbol}`
        : 'Unknown';
    if (fresh) {
      const f = q && q.freshness,
        lab = FRESH[f] || FRESH.unavailable;
      fresh.textContent = !S.symbol
        ? '—'
        : !q
        ? 'Loading…'
        : `${lab[0]} ${lab[1]}${q.age_seconds != null ? ` · ${age(q.age_seconds)} old` : ''}${q.from_cache ? ' · cached' : ''}`;
      fresh.className = q && (q.is_stale || f === 'stale' || f === 'unavailable') ? 'dn-label' : '';
    }
  }

  /* ---------------------------------------------------------------- router */
  const cur = () => (location.hash.replace(/^#\//, '') || 'overview').split('?')[0];
  // Section names come from the navigation itself, so titles and shortcuts never drift from the visible labels.
  const navLabel = name => {
    const a = document.querySelector(`.rail nav a[href="#/${name}"]`);
    return a ? a.textContent.replace(/\s+/g, ' ').trim() : name;
  };
  let _renderGen = 0;
  function render() {
    const gen = ++_renderGen;
    renderFeatureNav();
    const name = VIEWS[cur()] && (cur() !== 'cosmic' || isCosmicEnabled()) ? cur() : 'overview';
    let active = null;
    document.querySelectorAll('.rail nav a').forEach(a => {
      if (a.getAttribute('href') === '#/' + name) {
        a.setAttribute('aria-current', 'page');
        active = a;
      } else a.removeAttribute('aria-current');
    });
    // Phone/tablet: the rail becomes a horizontally scrolling tab strip; keep the current section in view
    // (scrolling the strip only, never the page).
    const nav = document.querySelector('.rail nav');
    const mobCur = document.getElementById('mob-cur-sec');
    if (mobCur) mobCur.textContent = navLabel(name);
    if (active && nav && nav.scrollWidth > nav.clientWidth + 1 && !nav.classList.contains('open'))
      nav.scrollLeft = Math.max(0, active.offsetLeft - nav.offsetLeft - 12);
    view.replaceChildren();
    view.dataset.renderGen = String(gen);
    document.title = `${navLabel(name)}${S.symbol ? ' · ' + S.symbol : ''} · Quant Workstation`;
    VIEWS[name](view).catch(e => {
      if (gen === _renderGen) view.append(errBox(e, () => render()));
    });
  }
  window.addEventListener('hashchange', () => {
    render();
    window.scrollTo(0, 0);
    view.focus({ preventScroll: true });
  });

  /* ---------------------------------------------------------------- keyboard shortcuts */
  // "/" symbol box · "?" shortcut list · "g" then a letter jumps to a section. Ignored while typing in a field,
  // with Ctrl/Alt/Meta held (browser and OS shortcuts win), and while a modal dialog is open.
  const NAV_KEYS = {
    o: 'overview',
    r: 'research',
    t: 'workspace',
    w: 'watchlists',
    n: 'screener',
    l: 'alerts',
    i: 'intelligence',
    f: 'forecast',
    e: 'evaluation',
    b: 'backtest',
    a: 'ai',
    p: 'portfolio',
    k: 'risk',
    c: 'cosmic',
    h: 'health',
    s: 'settings',
  };
  let gPressedAt = 0,
    kbdReturnFocus = null;
  function openShortcuts() {
    const d = $('#kbd-help');
    if (!d || d.open) return;
    renderFeatureNav();
    kbdReturnFocus = document.activeElement && document.activeElement !== document.body ? document.activeElement : $('#kbd-btn');
    if (typeof d.showModal === 'function') d.showModal();
    else d.setAttribute('open', '');
    const c = $('#kbd-close');
    if (c) c.focus();
  }
  document.addEventListener('keydown', e => {
    if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
    const t = e.target,
      typing = !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
    if (e.key === 'Escape' && t === $('#sym')) {
      t.blur();
      return;
    }
    if (typing || document.querySelector('dialog[open]') || document.querySelector('#rail-nav.open')) return;
    if (e.key === '/') {
      e.preventDefault();
      const s = $('#sym');
      s.focus();
      s.select();
      gPressedAt = 0;
      return;
    }
    if (e.key === '?') {
      e.preventDefault();
      openShortcuts();
      gPressedAt = 0;
      return;
    }
    const k = e.key.toLowerCase();
    if (gPressedAt && Date.now() - gPressedAt < 1500 && NAV_KEYS[k]) {
      e.preventDefault();
      gPressedAt = 0;
      if (NAV_KEYS[k] === 'ai' && isAiDisabled()) return;
      if (NAV_KEYS[k] === 'cosmic' && S.meta && !isCosmicEnabled()) return;
      go(NAV_KEYS[k]);
      return;
    }
    gPressedAt = k === 'g' && !e.shiftKey ? Date.now() : 0;
  });
  {
    const kb = $('#kbd-btn');
    if (kb) kb.addEventListener('click', openShortcuts);
    const d = $('#kbd-help');
    if (d)
      d.addEventListener('close', () => {
        const r = kbdReturnFocus && kbdReturnFocus.isConnected ? kbdReturnFocus : kb;
        if (r) r.focus();
      });
  }
  {
    const nav = $('#rail-nav'),
      navBtn = $('#nav-toggle'),
      navClose = $('#nav-close'),
      backdrop = $('#nav-backdrop');
    const ctlBtn = $('#top-ctl-btn'),
      sec = $('#top-secondary');
    const mqMob =
      typeof window.matchMedia === 'function' ? window.matchMedia('(max-width: 860px)') : { matches: false, addEventListener: null };
    const setDrawer = (open, restoreFocus) => {
      if (!nav) return;
      const on = Boolean(open && (!mqMob || mqMob.matches));
      nav.classList.toggle('open', on);
      if (backdrop) backdrop.hidden = !on;
      if (navBtn) navBtn.setAttribute('aria-expanded', String(on));
      document.body.classList.toggle('drawer-open', on);
      if (on) {
        nav.setAttribute('role', 'dialog');
        nav.setAttribute('aria-modal', 'true');
        if (navClose) navClose.focus();
        nav.querySelector('a[aria-current="page"]')?.scrollIntoView({ block: 'nearest' }); // the menu is taller than some phones
      } else {
        nav.removeAttribute('role');
        nav.removeAttribute('aria-modal');
        if (restoreFocus && navBtn && navBtn.isConnected) navBtn.focus();
      }
    };
    if (navBtn) navBtn.addEventListener('click', () => setDrawer(!(nav && nav.classList.contains('open')), false));
    if (navClose) navClose.addEventListener('click', () => setDrawer(false, true));
    if (backdrop) backdrop.addEventListener('click', () => setDrawer(false, true));
    if (nav) {
      nav.addEventListener('click', e => {
        if (e.target.closest('a[href]') && nav.classList.contains('open')) setDrawer(false, false);
      });
      document.addEventListener('keydown', e => {
        if (!nav.classList.contains('open')) return;
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          setDrawer(false, true);
          return;
        }
        if (e.key !== 'Tab') return;
        const focusable = [...nav.querySelectorAll('button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])')].filter(
          el => !el.hidden && el.offsetParent !== null
        );
        if (!focusable.length) return;
        const first = focusable[0],
          last = focusable[focusable.length - 1];
        if (!nav.contains(document.activeElement)) {
          e.preventDefault();
          (e.shiftKey ? last : first).focus();
          return;
        }
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      });
    }
    if (ctlBtn && sec) {
      ctlBtn.addEventListener('click', () => {
        const on = !sec.classList.contains('open');
        sec.classList.toggle('open', on);
        ctlBtn.setAttribute('aria-expanded', String(on));
      });
    }
    if (mqMob && typeof mqMob.addEventListener === 'function') {
      mqMob.addEventListener('change', () => {
        if (!mqMob.matches) {
          setDrawer(false, false);
          if (sec) sec.classList.remove('open');
          if (ctlBtn) ctlBtn.setAttribute('aria-expanded', 'false');
        }
      });
    }
  }
  $('#symform').addEventListener('submit', e => {
    e.preventDefault();
    const v = $('#sym').value.trim();
    if (v) setSymbol(v);
  });
  {
    const tp = $('#top-pills');
    if (tp)
      tp.addEventListener('click', e => {
        const b = e.target.closest('.pill[data-sym]');
        if (b) setSymbol(b.dataset.sym);
      });
  }
  $('#refresh').value = prefs.refresh;
  $('#refresh').addEventListener('change', e => {
    prefs.refresh = +e.target.value;
    store.set('ws.prefs', prefs);
    schedule();
  });
  $('#refresh-now').addEventListener('click', () => {
    if (isSignedOut()) {
      showAuthModal();
      return;
    }
    loadQuote(true);
    if (cur() === 'overview') loadWatchQuotes(false);
  });
  const themeSel = $('#theme-sel');
  if (themeSel) {
    themeSel.value = getTheme();
    themeSel.addEventListener('change', e => setTheme(e.target.value));
  }
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if (getTheme() === 'auto') applyTheme('auto');
  });
  applyTheme(getTheme());
  // Everything but the charts is coloured by CSS variables, so only the charts are redrawn: render() would empty the forms.
  window.addEventListener('ws-theme-changed', () => document.querySelectorAll('canvas').forEach(c => c.redraw && c.redraw()));
  window.addEventListener('resize', syncQuoteTabindex);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !isSignedOut() && S.nextRefresh && Date.now() > S.nextRefresh) loadQuote(true);
  });
  $('#sym').value = S.symbol;
  renderStrip();
  updateTopPills();
  updateRailFooter(S.quote);
  initTape();
  let _forecastRestoreSeq = 0,
    _forecastRunSeq = 0,
    _forecastRestoredKey = null;
  const FORECAST_VIEWS = new Set(['overview', 'research', 'forecast', 'evaluation', 'backtest', 'ai']);
  async function restoreSavedForecast() {
    // restore this tab's last forecast after reload or sign-in while signed in.
    if (isSignedOut() || !S.symbol) return;
    const curAj = getActiveJob();
    if (curAj && curAj.symbol === S.symbol) return;
    let saved = null;
    try {
      saved = JSON.parse(sessionStorage.getItem('ws.fkey') || 'null');
    } catch {
      return;
    }
    if (!saved || !(saved.symbol === S.symbol && saved.key)) return;
    if (_forecastRestoredKey === saved.key && S.forecast) return;
    const reqSym = S.symbol,
      reqKey = saved.key,
      mySeq = ++_forecastRestoreSeq;
    try {
      const fc = await api(`/forecast/result?key=${encodeURIComponent(reqKey)}`);
      const nowAj = getActiveJob();
      if (mySeq !== _forecastRestoreSeq || isSignedOut() || S.symbol !== reqSym || (nowAj && nowAj.symbol === reqSym)) return;
      S.forecast = fc;
      S.fkey = reqKey;
      _forecastRestoredKey = reqKey;
      // Redraw only views that read S.forecast or S.fkey: redrawing any other view wipes a form already in use.
      if (FORECAST_VIEWS.has(cur())) render();
    } catch (e) {
      const nowAj = getActiveJob();
      if (mySeq !== _forecastRestoreSeq || isSignedOut() || S.symbol !== reqSym || (nowAj && nowAj.symbol === reqSym)) return;
      if (e && e.status === 404) {
        S.forecastExpired = { symbol: reqSym };
        try {
          sessionStorage.removeItem('ws.fkey');
        } catch {
          /* ignore */
        }
        if (cur() === 'forecast') render();
      }
    }
  }
  async function bootstrap() {
    try {
      const auth = await api('/auth/status');
      S.auth = auth;
      if (auth && auth.csrf_token) setCsrfToken(auth.csrf_token);
      renderRailAuth();
      if (auth && auth.auth_enabled && !auth.authenticated) {
        showAuthModal();
        return;
      }
    } catch (e) {
      S.auth = null;
      clearTimeout(S.timers.q);
      S.nextRefresh = 0;
      abortQuoteFetch();
      view.replaceChildren(
        h('h1', { text: 'Authentication Status Unavailable' }),
        note(
          'err',
          h('b', { text: e && e.isTimeout ? 'Authentication check timed out. ' : 'Could not verify authentication status. ' }),
          (e && e.message) || 'The server could not confirm session status.',
          h('button', { class: 'btn sm', type: 'button', style: 'margin-left:8px', text: 'Retry', onclick: () => bootstrap() })
        ),
        h(
          'div',
          { class: 'row', style: 'margin-top:8px' },
          h('button', { class: 'btn pri sm', type: 'button', text: 'Sign In', onclick: () => showAuthModal() })
        )
      );
      return;
    }
    if (S.symbol) loadQuote();
    try {
      await loadMeta();
    } catch {
      /* tracked cleanly in META_STATE (fail-closed) */
    }
    render();
    loadTape();
    hydrateTopPills();
    restoreSavedForecast();
  }
  bootstrap();
  // Refresh tape every 2 minutes while authenticated / auth-disabled
  setInterval(() => {
    if (!isSignedOut() && !document.hidden) loadTape();
  }, 120000); // a background tab must not keep the free server awake
})();
