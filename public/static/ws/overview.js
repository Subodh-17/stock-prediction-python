/* Overview page. */
'use strict';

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
    const na = (r, k) => (r[k] == null ? h('span', { class: 'dim', title: (r.unavailable || {})[k] || 'unavailable', text: 'n/a' }) : null);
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
