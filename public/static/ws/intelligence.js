/* Portfolio intelligence page. */
'use strict';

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
