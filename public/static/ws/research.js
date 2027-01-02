/* Research page. */
'use strict';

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
        const kk = x.type === 'bb' ? num(x.k, { min: L.bb.k_min, max: L.bb.k_max, step: 0.5, 'aria-label': 'Bollinger multiplier' }) : null;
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
        benchBody.replaceChildren(errBox(e, loadBench), note('', 'The benchmark failed on its own; the price chart above is unaffected.'));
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
