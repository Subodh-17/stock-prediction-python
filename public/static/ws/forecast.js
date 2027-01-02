/* Forecast page and its background job. */
'use strict';

function getActiveJob() {
  if (S.activeJob && S.activeJob.id) return S.activeJob;
  try {
    const raw = JSON.parse(sessionStorage.getItem('ws.activeJob') || 'null');
    if (raw && raw.id && raw.symbol) {
      S.activeJob = raw;
      return raw;
    }
  } catch (error) {
    console.warn('The running forecast could not be read back', error);
  }
  return null;
}
function setActiveJob(job) {
  S.activeJob = job || null;
  try {
    if (job) sessionStorage.setItem('ws.activeJob', JSON.stringify(job));
    else sessionStorage.removeItem('ws.activeJob');
  } catch (error) {
    console.warn('The running forecast will not be remembered after a reload', error);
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
    } catch (error) {
      console.warn('The forecast will not be remembered after a reload', error);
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
const verdictNote = f => note(f.evaluation.beats_naive ? 'ok' : 'warn', h('b', { text: f.evaluation.verdict || f.evaluation.conclusion }));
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
          h('div', { class: 'dim fs-xs' }, `${f.model_label} model estimate, generated ${tsLocal(f.generated_ts)}. Not an observed price.`)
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
