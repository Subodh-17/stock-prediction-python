/* Overview panels: each one loads, fails and retries on its own. */
'use strict';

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
      h('div', { class: 'hero-main' }, h('span', { class: 'hero-sym', text: S.symbol }), h('div', { class: 'dim', text: 'Loading quote…' }))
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
                  } catch (error) {
                    return $('#wl')?.replaceChildren(wlErr(error, loadWatchQuotes));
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
