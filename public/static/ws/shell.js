/* Ticker tape, router, keyboard shortcuts and start-up. Loaded last. */
'use strict';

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
  } catch (error) {
    console.warn('The moving price line was not updated', error);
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
    sess.textContent = !S.symbol ? 'No instrument' : !q ? 'Loading…' : q.session ? `${q.session} · ${symLabel(q) || S.symbol}` : 'Unknown';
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
let gPressedAt = 0;
let kbdReturnFocus = null;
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
let _forecastRestoreSeq = 0;
let _forecastRunSeq = 0;
let _forecastRestoredKey = null;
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
