/* Risk, health, saved data and settings pages. */
'use strict';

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
    } catch (error) {
      console.warn('The storage status was not refreshed', error);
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
      fileMeta.textContent = 'No file selected — choose a .json backup (v1 or v2, max 8.0 MB compact payload; CSV files are export-only).';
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
      fileMeta.textContent = 'No file selected — choose a .json backup (v1 or v2, max 8.0 MB compact payload; CSV files are export-only).';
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
