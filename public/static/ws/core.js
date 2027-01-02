/* Workstation UI: page helpers, server calls, state and data freshness. No framework, no CDN (CSP: script-src 'self').
   All dynamic text goes through textContent / createTextNode -- never innerHTML -- so upstream strings cannot inject markup.
   The files of this folder are plain scripts that share one scope; the page loads them in order, shell.js last. */
'use strict';

// Element.append() stringifies arrays ("[object HTMLSpanElement]"): make every insertion flatten arrays, drop null/false and
// turn plain values into text nodes, so a call site can never render an object by accident.
// shortcut: patches Element.prototype for the whole page; fine while only our own scripts run (ws/, cosmic.js), revisit if third-party code is ever loaded.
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
    } catch (error) {
      console.warn('This setting will not be remembered', error);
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
  } catch (error) {
    console.warn('The theme will not be remembered', error);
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
          } catch (error) {
            console.warn('The server did not confirm the sign-out', error);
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
    q.from_cache ? [' ', h('span', { class: 'badge b-cached', title: `Served from cache, ${age(q.cache_age_seconds)} old` }, 'Cached')] : ''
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
