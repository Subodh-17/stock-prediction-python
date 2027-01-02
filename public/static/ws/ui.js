/* Shared page parts and the quote strip. */
'use strict';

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
let _quoteSeq = 0;
let _quoteCtrl = null;
let _quoteInFlightSym = null;
let _quoteInFlightForce = false;
let _quoteInFlightPromise = null;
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
  } catch (error) {
    console.warn('The watchlists were not loaded; the default symbols stay', error);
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
