/* Evaluation and backtest pages. */
'use strict';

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
              ev.drift_mean_return_used == null ? ' (unavailable: <30 prior returns)' : ` (${nf(ev.drift_mean_return_used * 100, 3)}%/day)`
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
