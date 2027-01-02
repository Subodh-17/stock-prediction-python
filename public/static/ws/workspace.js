/* Research workspace page. */
'use strict';

/* ---------------------------------------------------------------- research workspace */
// Two kinds of content, always labelled apart: PROVIDER DATA (fundamentals, technical context; read-only, with period,
// basis, source and retrieval time) and YOUR RESEARCH (notes, theses, snapshots; user-entered, stored on this server).
// Nothing here ranks, scores or recommends, and nothing can place an order.
const RW_TABS = [
  ['summary', 'Summary'],
  ['fundamentals', 'Fundamentals'],
  ['technical', 'Technical'],
  ['notes', 'Notes'],
  ['thesis', 'Thesis'],
  ['history', 'History'],
  ['compare', 'Compare'],
];
const RW_BASIS = {
  ttm: 'Trailing 12 months',
  annual: 'Fiscal year',
  quarterly: 'Quarter',
  point_in_time: 'As of',
  current: 'Current',
  forward: 'Forward estimate',
  price: 'Daily bars',
  profile: '',
};
const RW_KIND = {
  reported: 'Reported',
  computed: 'Computed here',
  provider_computed: 'Provider-computed',
  provider_estimate: 'Analyst estimate (provider)',
};
const RW_STATUS = {
  unavailable: ['∅', 'Unavailable', 'mu'],
  not_meaningful: ['≠', 'Not meaningful', 'wn'],
  withheld: ['⊘', 'Withheld', 'wn'],
};
const STANCE = { bullish: ['▲', 'Bullish', 'up'], bearish: ['▼', 'Bearish', 'dn'], neutral: ['■', 'Neutral', 'mu'] };
const TSTATUS = {
  open: ['●', 'Open', 'up'],
  under_review: ['◐', 'Under review', 'wn'],
  invalidated: ['✕', 'Invalidated', 'dn'],
  closed: ['◼', 'Closed', 'mu'],
};
const RW_LISTS = [
  ['evidence', 'Supporting evidence'],
  ['risks', 'Risks'],
  ['catalysts', 'Catalysts'],
  ['assumptions', 'Assumptions'],
  ['invalidation', 'Invalidation criteria'],
  ['sources', 'Research sources'],
];
const tagOf = (map, k) => {
  const [g, l, c] = map[k] || ['?', k, 'mu'];
  return h('span', { class: `tag st ${c}`, text: `${g} ${l}` });
};
const userTag = () => h('span', { class: 'tag rw-user', title: 'Entered by you; not provider data', text: 'Your research' });
const provTag = () => h('span', { class: 'tag rw-prov', title: 'Read-only data from the market-data provider', text: 'Provider data' });
const bigMoney = (v, cur) => (v == null ? '—' : (cur ? cur + ' ' : '') + (Math.abs(v) >= 1e12 ? nf(v / 1e12, 2) + 'T' : big(v)));
const GROWTH = new Set(['revenue_growth_annual', 'revenue_growth_quarter_yoy', 'eps_growth_annual']);
const RW_TILES = {
  equity: [
    ['market_cap', 'Market capitalisation'],
    ['pe_ttm', 'P/E (trailing)'],
    ['operating_margin', 'Operating margin'],
    ['revenue_growth_annual', 'Revenue growth (fiscal year)'],
  ],
  fund: [
    ['expense_ratio', 'Expense ratio (net)'],
    ['total_assets_fund', 'Total assets (fund)'],
    ['dividend_yield_ttm', 'Distribution yield (trailing 12 months)'],
    ['dividends_ttm', 'Distributions per share (trailing 12 months)'],
  ],
};
function rwValue(m) {
  if (m.status !== 'ok') return tagOf(RW_STATUS, m.status);
  const v = m.value;
  switch (m.unit) {
    case 'money':
      return bigMoney(v, m.currency);
    case 'percent':
      return GROWTH.has(m.id) || /^ret_/.test(m.id || '') ? pct(v, 1) : nf(v, Math.abs(v) < 0.1 ? 4 : Math.abs(v) < 1 ? 3 : 2) + '%'; // small values (e.g. a 0.0945% expense ratio) keep their precision
    case 'ratio':
      return nf(v, 2) + '×';
    case 'per_share':
      return (m.currency ? m.currency + ' ' : '') + nf(v, Math.abs(v) < 10 ? 4 : 2);
    case 'shares':
      return big(v);
    default:
      return String(v);
  }
}
function rwMetricRow(m) {
  const meta = [
    RW_BASIS[m.basis],
    m.period_end ? (m.basis === 'point_in_time' ? m.period_end : `period ends ${m.period_end}`) : '',
    RW_KIND[m.kind] || '',
  ]
    .filter(Boolean)
    .join(' · ');
  return h(
    'div',
    { class: 'rw-m', 'data-id': m.id },
    h('div', { class: 'rw-ml', text: m.label }),
    h('div', { class: 'rw-mv num' }, rwValue(m)),
    meta ? h('div', { class: 'rw-mm dim', text: meta }) : '',
    m.status !== 'ok' && m.reason ? h('div', { class: 'rw-mm rw-why', text: m.reason }) : '',
    m.formula && m.status === 'ok' ? h('div', { class: 'rw-mm dim', text: 'Formula: ' + m.formula }) : '',
    m.note && m.status === 'ok' ? h('div', { class: 'rw-mm dim', text: m.note }) : '',
    m.source && m.unit !== 'text' ? h('div', { class: 'rw-mm dim rw-src', text: 'Source: ' + m.source }) : ''
  );
}
const rwFind = (f, id) => {
  for (const s of (f && f.sections) || []) for (const m of s.metrics) if (m.id === id) return m;
  return null;
};
function rwLines(text) {
  return text
    .split('\n')
    .map(s => s.trim())
    .filter(Boolean);
}
// Evidence lines: "statement | source". The source is optional; without one the statement is shown as your own view.
const evToText = ev => ev.map(e => (e.source ? `${e.text} | ${e.source}` : e.text)).join('\n');
const evFromText = t =>
  rwLines(t).map(l => {
    const i = l.lastIndexOf(' | ');
    return i > 0 ? { text: l.slice(0, i).trim(), source: l.slice(i + 3).trim() || null } : { text: l, source: null };
  });

VIEWS.workspace = async root => {
  root.append(
    h('h1', {}, 'Research Workspace'),
    h('p', {
      class: 'sub',
      text: 'Research one instrument: provider fundamentals and technical context (read-only data with periods, sources and retrieval times) next to your own notes and investment theses. The workspace records your reasoning; it never ranks, scores, recommends or places an order, and it never judges a thesis right or wrong.',
    })
  );
  const cfg = Object.assign({ tab: 'summary', cmp: '' }, store.get('ws.rw', {}));
  if (!RW_TABS.some(t => t[0] === cfg.tab)) cfg.tab = 'summary';
  const save = () => store.set('ws.rw', cfg),
    sym = S.symbol;
  const symIn = h('input', {
    class: 'inp sm',
    id: 'rw-sym',
    value: sym || '',
    maxlength: '32',
    placeholder: 'Switch symbol…',
    autocomplete: 'off',
    spellcheck: 'false',
  });
  const symForm = h(
    'form',
    {
      class: 'row rw-symform',
      onsubmit: e => {
        e.preventDefault();
        const v = symIn.value.trim();
        if (v) setSymbol(v);
      },
    },
    h(
      'span',
      { class: 'rw-ctx-label' },
      sym ? ['Researching ', h('b', { text: sym })] : 'No symbol selected',
      h('span', { class: 'dim fs-xs', text: ' · synced with command bar' })
    ),
    h('label', { for: 'rw-sym', class: 'sr', text: 'Switch researched instrument' }),
    symIn,
    h('button', { class: 'btn sm', type: 'submit', text: 'Switch' }),
    sym ? h('a', { class: 'btn sm', href: '#/research', text: '⌕ Full chart' }) : ''
  );
  const tabs = h('div', { class: 'pi-tabs', role: 'tablist', 'aria-label': 'Research Workspace sections' }),
    panels = {},
    btns = {};
  for (const [id, label] of RW_TABS) {
    btns[id] = h('button', {
      type: 'button',
      role: 'tab',
      id: `rw-tab-${id}`,
      'aria-controls': `rw-panel-${id}`,
      class: 'pi-tab',
      text: label,
    });
    panels[id] = h('div', {
      role: 'tabpanel',
      id: `rw-panel-${id}`,
      'aria-labelledby': `rw-tab-${id}`,
      class: 'pi-panel',
      tabindex: '0',
    });
    btns[id].addEventListener('click', () => select(id, true));
    tabs.append(btns[id]);
  }
  tabs.addEventListener('keydown', e => {
    const ids = RW_TABS.map(t => t[0]),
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
  const shell = h('div', { class: 'c12 minw0', id: 'rw-root' }, symForm, tabs, ...Object.values(panels));
  root.append(bento(shell));
  const drawn = new Set(),
    alive = () => cur() === 'workspace' && S.symbol === sym && shell.isConnected;
  const cache = {};
  const once = (k, fn) =>
    (cache[k] =
      cache[k] ||
      fn().catch(e => {
        delete cache[k];
        throw e;
      }));
  const fund = force =>
    force
      ? (delete cache.fund, once('fund', () => api(`/research/fundamentals?symbol=${enc(sym)}&refresh=1`)))
      : once('fund', () => api(`/research/fundamentals?symbol=${enc(sym)}`));
  const tech = () => once('tech', () => api(`/research/technical?symbol=${enc(sym)}`));
  let caps = null;
  try {
    caps = S.rwCaps = S.rwCaps || (await api('/research/capabilities'));
  } catch (e) {
    shell.append(errBox(e, () => render()));
  }
  function select(id, user) {
    cfg.tab = id;
    if (user) save();
    for (const [k] of RW_TABS) {
      const on = k === id;
      btns[k].setAttribute('aria-selected', String(on));
      btns[k].tabIndex = on ? 0 : -1;
      btns[k].classList.toggle('act', on);
      panels[k].hidden = !on;
    }
    if (!drawn.has(id)) {
      drawn.add(id);
      DRAW[id](panels[id]);
    }
  }
  const redraw = id => {
    drawn.delete(id);
    if (cfg.tab === id) select(id);
  };
  const busy = (p, t) => {
    p.setAttribute('aria-busy', 'true');
    p.replaceChildren(loading(t));
  };
  const done = p => p.setAttribute('aria-busy', 'false');
  const storeErr = (e, after) =>
    e && e.code === 'state_unreadable' ? recoverBox(e, after, '/research/recover', 'research notes') : errBox(e, after);
  const needSym = p => {
    p.replaceChildren(needSymbol());
    done(p);
    return !sym;
  };
  const storageWarn = () => (caps && caps.storage ? storageNote(caps.storage.durability) : '');

  const DRAW = {
    async summary(p) {
      if (!sym) return needSym(p);
      busy(p, 'Loading research summary…');
      const [f, t, s] = await Promise.allSettled([fund(), tech(), api(`/research/summary?symbols=${enc(sym)}`)]);
      if (!alive()) return;
      const st = s.status === 'fulfilled' ? Object.values(s.value.symbols)[0] : null,
        fv = f.status === 'fulfilled' ? f.value : null,
        tv = t.status === 'fulfilled' ? t.value : null;
      // Headline tiles always carry a readable label, also when the metric is missing (no data, provider error, a fund).
      const kind = fv && ['ETF', 'MUTUALFUND'].includes(fv.asset_type) ? 'fund' : 'equity';
      const why = !fv
        ? f.status === 'rejected'
          ? `Fundamentals could not be loaded: ${f.reason.message}`
          : 'Fundamentals not loaded.'
        : fv.status === 'no_data'
        ? fv.message
        : fv.asset_type === 'INDEX'
        ? 'Company figures are not reported for indices.'
        : 'Not reported by the provider.';
      const tiles = h(
        'div',
        { class: 'grid g4 pi-tiles' },
        RW_TILES[kind].map(([id, label]) => {
          const m = rwFind(fv, id);
          return metric(
            m ? m.label : label,
            m
              ? m.status === 'ok'
                ? (v => (typeof v === 'string' ? v : v.textContent))(rwValue(m))
                : (RW_STATUS[m.status] || ['', 'Unavailable'])[1]
              : 'Unavailable',
            '',
            m ? (m.status === 'ok' ? [RW_BASIS[m.basis], m.period_end].filter(Boolean).join(' · ') : m.reason || '') : why
          );
        })
      );
      const research = st
        ? h(
            'dl',
            { class: 'kv' },
            h('dt', { text: 'Research status' }),
            h('dd', {
              text: {
                active_thesis: 'Active thesis',
                notes_only: 'Notes, no thesis',
                inactive_thesis: 'Only closed or invalidated theses',
                none: 'No research yet',
              }[st.status],
            }),
            h('dt', { text: 'Active thesis' }),
            h('dd', {}, st.active ? [tagOf(STANCE, st.active.stance), ' ', tagOf(TSTATUS, st.active.status), ' ', st.active.title] : '—'),
            h('dt', { text: 'Notes / theses' }),
            h('dd', { text: `${st.notes} / ${st.theses}` }),
            h('dt', { text: 'Last research' }),
            h('dd', { text: st.last_activity ? tsLocal(st.last_activity) : '—' })
          )
        : s.status === 'rejected'
        ? storeErr(s.reason, () => redraw('summary'))
        : '';
      const techBody =
        tv && tv.status === 'ok'
          ? h(
              'ul',
              { class: 'rw-desc' },
              tv.descriptions.map(d => h('li', {}, h('span', { text: d.text })))
            )
          : t.status === 'rejected'
          ? errBox(t.reason, () => redraw('summary'))
          : note('warn', tv ? tv.reason || 'No daily bars.' : 'Technical context unavailable.');
      p.replaceChildren(
        panel(
          fv && fv.name ? `${fv.name} (${sym})` : sym,
          [
            fv
              ? [tiles, fv.warnings && fv.warnings.length ? note('warn', fv.warnings[0]) : '']
              : f.status === 'rejected'
              ? errBox(f.reason, () => redraw('summary'))
              : '',
          ],
          fv
            ? `Fundamentals: ${fv.provider}, retrieved ${tsLocal(fv.retrieved_ts)}${
                fv.from_cache ? ` (cached ${age(fv.cache_age_seconds)})` : ''
              }. Open the Fundamentals tab for every figure with its period, basis and source.`
            : null,
          provTag()
        ),
        h(
          'div',
          { class: 'grid rw-two' },
          panel(
            'Your research',
            [
              research,
              h(
                'div',
                { class: 'row', style: 'margin-top:8px' },
                h('button', { class: 'btn sm', type: 'button', text: '+ Note', onclick: () => select('notes', true) }),
                h('button', { class: 'btn sm', type: 'button', text: '+ Thesis', onclick: () => select('thesis', true) })
              ),
            ],
            null,
            userTag()
          ),
          panel(
            `Technical context${tv && tv.evaluated_bar ? ` · daily bar ${tv.evaluated_bar}` : ''}`,
            [techBody, tv && tv.disclaimer ? h('div', { class: 'dim rw-small', text: tv.disclaimer }) : ''],
            null,
            provTag()
          )
        ),
        caps ? h('div', { class: 'dim rw-small', text: caps.disclaimer }) : ''
      );
      done(p);
    },

    async fundamentals(p, force) {
      if (!sym) return needSym(p);
      busy(p, 'Loading fundamentals from the provider…');
      let f;
      try {
        f = await fund(force);
      } catch (e) {
        if (alive()) {
          p.replaceChildren(
            errBox(e, () => DRAW.fundamentals(p, force)),
            note('', 'Nothing is substituted when the provider fails. Try again in a minute.')
          );
          done(p);
        }
        return;
      }
      if (!alive()) return;
      const refresh = h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Refresh from provider',
        title: 'Ask the provider again (rate limited; normally cached for 12 hours)',
        onclick: () => {
          drawn.add('fundamentals');
          DRAW.fundamentals(p, true);
        },
      });
      if (f.status === 'no_data') {
        p.replaceChildren(
          empty('No company data', f.message + ' Check the symbol (Indian listings need NSE: or .NS).'),
          h('div', {}, refresh)
        );
        done(p);
        return;
      }
      const cur0 = f.currency || {};
      const head = h(
        'div',
        { class: 'row rw-head' },
        provTag(),
        h('span', {
          class: 'dim',
          text: `${f.provider} · retrieved ${tsLocal(f.retrieved_ts)}${
            f.from_cache ? ` · cached ${age(f.cache_age_seconds)}` : ''
          } · trading currency ${cur0.trading || '—'} · reporting currency ${cur0.reporting || '—'}`,
        }),
        refresh
      );
      const secs = f.sections
        .filter(s => s.id !== 'profile')
        .map(s => panel(s.label, h('div', { class: 'rw-ms' }, s.metrics.map(rwMetricRow)), null, null, 'rw-sec'));
      const prof = f.sections.find(s => s.id === 'profile'),
        summ = prof && prof.metrics.find(m => m.id === 'summary');
      const profile = prof
        ? panel(
            'Company information',
            [
              h(
                'dl',
                { class: 'kv' },
                prof.metrics
                  .filter(m => m.id !== 'summary')
                  .map(m => [h('dt', { text: m.label }), h('dd', { text: m.value == null ? '—' : m.value })])
              ),
              summ && summ.value ? h('p', { class: 'rw-summary', text: summ.value }) : '',
            ],
            'Profile text is provided by the market-data provider.',
            null,
            'rw-sec'
          )
        : '';
      const ca = f.corporate_actions,
        actions = ca
          ? panel(
              'Corporate actions',
              [
                h(
                  'dl',
                  { class: 'kv' },
                  h('dt', { text: 'Splits (last 5 years)' }),
                  h('dd', { text: ca.splits.length ? ca.splits.map(s => `${s.ratio} on ${s.date}`).join(', ') : 'none recorded' }),
                  h('dt', { text: 'Last split (provider)' }),
                  h('dd', { text: ca.last_split ? `${ca.last_split.ratio} on ${ca.last_split.date}` : '—' }),
                  h('dt', { text: 'Dividend events (5 years)' }),
                  h('dd', { text: ca.dividend_events_5y == null ? '—' : String(ca.dividend_events_5y) })
                ),
                h('div', { class: 'dim rw-small', text: ca.note }),
              ],
              null,
              null,
              'rw-sec'
            )
          : '';
      p.replaceChildren(
        head,
        (f.warnings || []).length
          ? note(
              'warn',
              h('b', { text: 'Read before comparing: ' }),
              h(
                'ul',
                { class: 'pi-warn' },
                f.warnings.map(w => h('li', { text: w }))
              )
            )
          : '',
        h('div', { class: 'rw-grid' }, profile, ...secs, actions),
        h('div', { class: 'dim rw-small', text: f.disclaimer })
      );
      done(p);
    },

    async technical(p) {
      if (!sym) return needSym(p);
      busy(p, 'Loading completed daily bars…');
      const [techRes, chartRes] = await Promise.allSettled([
        tech(),
        api(`/chart?symbol=${enc(sym)}&timeframe=1d&range=1y&sma=50,200&bb=20,2`),
      ]);
      if (!alive()) return;
      if (techRes.status === 'rejected') {
        p.replaceChildren(errBox(techRes.reason, () => DRAW.technical(p)));
        done(p);
        return;
      }
      const t = techRes.value;
      if (t.status !== 'ok') {
        p.replaceChildren(empty('No technical context', (t.reason || 'No completed daily bars.') + ' Nothing is substituted.'));
        done(p);
        return;
      }
      const cd = chartRes.status === 'fulfilled' && chartRes.value && chartRes.value.status === 'ok' ? chartRes.value : null;
      const m = t.metrics,
        s = t.series,
        chart = h('div', {});
      const fresh = h(
        'div',
        { class: 'row rw-head' },
        provTag(),
        h(
          'span',
          { class: 'badge b-historical', title: 'Completed daily bars; a still-forming bar is never used' },
          '▤ Historical · daily bars'
        ),
        h('span', {
          class: 'dim',
          text: `${t.first_bar} → ${t.evaluated_bar} (${t.bars} completed bars, adjusted prices) · ${t.provider}${
            t.retrieved_ts ? `, retrieved ${tsLocal(t.retrieved_ts)}` : ''
          }${t.from_cache ? ` (cached ${age(t.cache_age_seconds)})` : ''}${
            t.partial_bar_excluded ? ' · today’s forming bar excluded' : ''
          }`,
        }),
        h('a', { class: 'btn sm', href: '#/research', text: '⌕ Open full research view' })
      );
      const kv = rows =>
        h(
          'dl',
          { class: 'kv' },
          rows.map(([k, v]) => [h('dt', { text: k }), h('dd', { text: v })])
        );
      const desc = h(
        'ul',
        { class: 'rw-desc' },
        t.descriptions.map(d =>
          h(
            'li',
            {},
            h('span', { text: d.text }),
            ' ',
            h('details', { class: 'rw-rule' }, h('summary', { text: 'Rule' }), h('span', { class: 'dim', text: d.rule }))
          )
        )
      );
      let chartRight = null;
      if (cd) {
        const view = { type: 'candles', volume: true, hidden: new Set(), colors: {}, fc: null };
        let k = 0;
        cd.indicators.forEach(e => {
          if (e.pane === 'price' && e.type !== 'bb') view.colors[e.id] = k++;
        });
        const pc = proChart(chart, {
          onToggle: id => {
            view.hidden.has(id) ? view.hidden.delete(id) : view.hidden.add(id);
            pc.setData(cd, view, true);
          },
        });
        const typeSel = h(
          'select',
          {
            class: 'sel sm',
            'aria-label': 'Technical chart type',
            onchange: e => {
              view.type = e.target.value;
              pc.setData(cd, view, true);
            },
          },
          CHART_TYPES.map(([v, l]) => h('option', { value: v, text: l }))
        );
        chartRight = h(
          'div',
          { class: 'btn-group' },
          typeSel,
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
          h('button', { type: 'button', class: 'btn sm', title: 'Fit full series (0)', text: 'Fit', onclick: () => pc.fit() })
        );
        requestAnimationFrame(() => {
          if (chart.isConnected) pc.setData(cd, view, false);
        });
      }
      p.replaceChildren(
        fresh,
        panel(
          'Price, SMA 50 / 200 and Bollinger Bands (20, 2)',
          chart,
          'Same daily bars and indicator definitions as the Market Screener and the interactive chart.',
          chartRight
        ),
        h(
          'div',
          { class: 'grid rw-two' },
          panel('Current state (rule-based descriptions)', [desc, h('div', { class: 'dim rw-small', text: t.disclaimer })]),
          panel(
            'Indicator values',
            kv([
              ['Close', nf(m.close)],
              ['Change (last bar)', pct(m.change_pct)],
              ['SMA 20 / 50 / 200', `${nf(m.sma_20)} / ${nf(m.sma_50)} / ${nf(m.sma_200)}`],
              ['EMA 20 / 50', `${nf(m.ema_20)} / ${nf(m.ema_50)}`],
              [`RSI ${m.rsi_period}`, nf(m.rsi, 1)],
              [`Bollinger ${m.bb_period}, ${m.bb_k}: lower / upper`, `${nf(m.bb_lower)} / ${nf(m.bb_upper)}`],
              ['%B', nf(m.pctb, 2)],
              ['Volatility 20d / window (annualised)', `${nf(m.volatility_20d, 1)}% / ${nf(m.volatility_window, 1)}%`],
              ['Relative volume (20 bars)', m.rvol == null ? 'not reported' : nf(m.rvol, 2) + '×'],
              ['Change 1m / 3m / 6m / window', ['1m', '3m', '6m', 'window'].map(k => pct(t.returns[k], 1)).join(' / ')],
              ['Window high / low (close)', `${nf(t.range.high)} (${t.range.high_date}) / ${nf(t.range.low)} (${t.range.low_date})`],
            ])
          )
        )
      );
      if (!cd) {
        lineChart(chart, {
          labels: s.t,
          height: 260,
          aria: `${sym} daily close with SMA 50, SMA 200 and Bollinger Bands`,
          yFmt: v => nf(v, 2),
          series: [
            { name: 'Close', color: 'var(--acc)', data: s.c, width: 2 },
            { name: 'SMA 50', color: 'var(--c1)', data: s.sma_50 },
            { name: 'SMA 200', color: 'var(--c2)', data: s.sma_200 },
            { name: 'BB upper', color: 'var(--mut)', data: s.bb_upper, dash: [4, 3], width: 1 },
            { name: 'BB lower', color: 'var(--mut)', data: s.bb_lower, dash: [4, 3], width: 1 },
          ],
        });
      }
      done(p);
    },

    async notes(p) {
      if (!sym) return needSym(p);
      const L = caps ? caps.limits : { note_max_chars: 5000, title_max_chars: 120 },
        draftKey = 'ws.rw.draft.' + sym,
        draft = store.get(draftKey, {});
      const title = h('input', {
        class: 'inp rw-wide',
        id: 'rw-n-title',
        maxlength: String(L.title_max_chars),
        value: draft.title || '',
        autocomplete: 'off',
      });
      const body = h('textarea', { class: 'inp rw-wide', id: 'rw-n-body', rows: '5', maxlength: String(L.note_max_chars) });
      body.value = draft.body || '';
      const tags = h('input', {
        class: 'inp rw-wide',
        id: 'rw-n-tags',
        value: draft.tags || '',
        placeholder: 'e.g. earnings, q3',
        autocomplete: 'off',
      });
      const count = h('span', { class: 'dim rw-count', 'aria-live': 'polite' }),
        msg = msgLine();
      const upd = () => {
        count.textContent = `${body.value.length} / ${L.note_max_chars}`;
        store.set(draftKey, { title: title.value, body: body.value, tags: tags.value });
      };
      [title, body, tags].forEach(x => x.addEventListener('input', upd));
      upd();
      const tagList = v =>
        v
          .split(',')
          .map(x => x.trim().toLowerCase())
          .filter(Boolean);
      const form = h(
        'form',
        {
          class: 'rw-form',
          onsubmit: async e => {
            e.preventDefault();
            try {
              await api('/research/notes', { symbol: sym, title: title.value || null, body: body.value, tags: tagList(tags.value) });
              title.value = body.value = tags.value = '';
              store.set(draftKey, {});
              upd();
              msg.ok('Note saved.');
              drawn.delete('history');
              drawn.delete('summary');
              loadList();
            } catch (x) {
              msg.err(x.message + ' Your text is still here.');
            }
          },
        },
        h('div', { class: 'fld' }, h('label', { for: 'rw-n-title', text: 'Title (optional)' }), title),
        h('div', { class: 'fld' }, h('label', { for: 'rw-n-body', text: 'Note' }), body, count),
        h('div', { class: 'fld' }, h('label', { for: 'rw-n-tags', text: 'Tags (comma-separated, optional)' }), tags),
        h('div', { class: 'row' }, h('button', { class: 'btn pri', type: 'submit', text: 'Save note' }), msg)
      );
      const q = h('input', {
          class: 'inp',
          id: 'rw-n-q',
          type: 'search',
          maxlength: '100',
          placeholder: 'Search notes',
          autocomplete: 'off',
        }),
        all = h('input', { type: 'checkbox', id: 'rw-n-all' });
      const list = h('div', { class: 'rw-list', 'aria-live': 'polite' }),
        exp = h('a', {
          class: 'btn sm',
          href: apiUrl(`/research/export.md?symbol=${enc(sym)}`),
          download: '',
          text: '⇩ Export notes & theses (Markdown)',
        });
      let t0 = null;
      q.addEventListener('input', () => {
        clearTimeout(t0);
        t0 = setTimeout(loadList, 250);
      });
      all.addEventListener('change', loadList);
      p.replaceChildren(
        storageWarn(),
        panel(
          `New note on ${sym}`,
          form,
          'Notes are your own text, saved on this server. They are never interpreted or acted on.',
          userTag()
        ),
        panel(
          'Notes',
          [
            h(
              'div',
              { class: 'row rw-head' },
              h('div', { class: 'fld' }, h('label', { for: 'rw-n-q', text: 'Search' }), q),
              h('label', { class: 'pc-chk', for: 'rw-n-all' }, all, 'All symbols'),
              exp
            ),
            list,
          ],
          null,
          userTag()
        )
      );
      done(p);
      let seqN = 0;
      async function loadList() {
        const my = ++seqN;
        list.replaceChildren(loading('Loading notes…'));
        try {
          const r = await api(`/research/notes?${all.checked ? '' : `symbol=${enc(sym)}&`}q=${enc(q.value.trim())}`);
          if (my !== seqN || !alive()) return;
          list.replaceChildren(
            r.notes.length
              ? r.notes.map(noteCard)
              : empty(q.value ? 'No matching notes' : 'No notes yet', q.value ? 'Try another word.' : 'Write your first note above.'),
            r.truncated ? note('', `Showing the newest ${r.notes.length} of ${r.total}.`) : ''
          );
        } catch (e) {
          if (my === seqN) list.replaceChildren(storeErr(e, loadList));
        }
      }
      function noteCard(n) {
        const card = h('article', { class: 'rw-card', 'data-id': n.id }),
          m = msgLine();
        const view = () =>
          card.replaceChildren(
            h(
              'div',
              { class: 'row rw-cardh' },
              h('b', { text: n.title || '(untitled)' }),
              h('span', {
                class: 'dim',
                text: `${n.symbol} · created ${tsLocal(n.created_at)}${
                  n.edits ? ` · edited ${n.edits}× (last ${tsLocal(n.updated_at)})` : ''
                }`,
              }),
              (n.tags || []).map(t => h('span', { class: 'tag', text: '#' + t }))
            ),
            h('div', { class: 'rw-body', text: n.body }),
            h(
              'div',
              { class: 'row' },
              h('button', { class: 'btn sm', type: 'button', text: 'Edit', onclick: edit }),
              n.previous_versions
                ? h('button', { class: 'btn sm', type: 'button', text: `Earlier versions (${n.previous_versions})`, onclick: versions })
                : '',
              h('button', { class: 'btn sm', type: 'button', text: 'Delete…', onclick: del }),
              m
            )
          );
        async function versions(e) {
          e.target.disabled = true;
          try {
            const full = await api(`/research/notes/${enc(n.id)}?versions=1`);
            card.append(
              h(
                'div',
                { class: 'rw-versions' },
                full.versions.map(v =>
                  h(
                    'details',
                    {},
                    h('summary', { text: `Version saved ${tsLocal(v.at)}${v.title ? ' — ' + v.title : ''}` }),
                    h('div', { class: 'rw-body', text: v.body })
                  )
                )
              )
            );
          } catch (x) {
            m.err(x.message);
            e.target.disabled = false;
          }
        }
        function edit() {
          const et = h('input', {
              class: 'inp rw-wide',
              value: n.title || '',
              maxlength: String(L.title_max_chars),
              'aria-label': 'Title',
            }),
            eb = h('textarea', { class: 'inp rw-wide', rows: '6', maxlength: String(L.note_max_chars), 'aria-label': 'Note text' });
          const etg = h('input', { class: 'inp rw-wide', value: (n.tags || []).join(', '), 'aria-label': 'Tags' });
          eb.value = n.body;
          card.replaceChildren(
            h(
              'form',
              {
                class: 'rw-form',
                onsubmit: async e => {
                  e.preventDefault();
                  try {
                    n = await api(
                      `/research/notes/${enc(n.id)}`,
                      { title: et.value || null, body: eb.value, tags: tagList(etg.value), revision: n.revision },
                      'PUT'
                    );
                    view();
                    m.ok('Saved.');
                  } catch (x) {
                    m.err(
                      x.status === 409 ? x.message + ' Your edit is kept in the box below; copy it, then reload the notes.' : x.message
                    );
                  }
                },
              },
              et,
              eb,
              etg,
              h(
                'div',
                { class: 'row' },
                h('button', { class: 'btn pri sm', type: 'submit', text: 'Save' }),
                h('button', { class: 'btn sm', type: 'button', text: 'Cancel', onclick: view }),
                h('button', { class: 'btn sm', type: 'button', text: 'Reload notes', onclick: loadList }),
                m
              )
            )
          );
          eb.focus();
        }
        function del() {
          card.append(
            note(
              'warn',
              h('b', { text: 'Delete this note? ' }),
              'It cannot be undone (a deletion entry stays in the history, without the text).',
              h(
                'div',
                { class: 'row', style: 'margin-top:6px' },
                h('button', {
                  class: 'btn sm',
                  type: 'button',
                  text: 'Yes, delete',
                  onclick: async () => {
                    try {
                      await api(`/research/notes/${enc(n.id)}?revision=${n.revision}`, undefined, 'DELETE');
                      drawn.delete('history');
                      drawn.delete('summary');
                      loadList();
                    } catch (x) {
                      m.err(x.message);
                    }
                  },
                }),
                h('button', { class: 'btn sm', type: 'button', text: 'Keep it', onclick: view })
              )
            )
          );
        }
        view();
        return card;
      }
      loadList();
    },

    async thesis(p) {
      if (!sym) return needSym(p);
      busy(p, 'Loading theses…');
      let r;
      try {
        r = await api(`/research/theses?symbol=${enc(sym)}`);
      } catch (e) {
        if (alive()) {
          p.replaceChildren(storeErr(e, () => redraw('thesis')));
          done(p);
        }
        return;
      }
      if (!alive()) return;
      const detail = h('div', {}),
        newBtn = h('button', { class: 'btn pri', type: 'button', text: '+ New thesis', onclick: () => editor(null) });
      const list = r.theses.length
        ? h(
            'ul',
            { class: 'rw-tlist' },
            r.theses.map(t =>
              h(
                'li',
                {},
                h(
                  'button',
                  { type: 'button', class: 'wl-item', onclick: () => show(t.id) },
                  tagOf(STANCE, t.stance),
                  tagOf(TSTATUS, t.status),
                  h('span', { class: 'wl-name', text: t.title }),
                  h('span', { class: 'dim', text: `updated ${tsLocal(t.updated_at)} · rev ${t.revision}` })
                )
              )
            )
          )
        : empty(
            'No thesis yet',
            'A thesis records your view, the evidence for it, its risks and what would prove it wrong. It is never scored by the system.'
          );
      p.replaceChildren(
        storageWarn(),
        panel(
          `Theses for ${sym}`,
          [
            h(
              'div',
              { class: 'row rw-head' },
              newBtn,
              h('span', {
                class: 'dim',
                text: 'Keep several theses per symbol (for example a bull and a bear case); closed and invalidated ones stay in the record.',
              })
            ),
            list,
          ],
          null,
          userTag()
        ),
        detail
      );
      done(p);
      if (r.theses.length) show(r.theses[0].id);
      async function show(id) {
        detail.replaceChildren(loading('Loading thesis…'));
        let t;
        try {
          t = await api(`/research/theses/${enc(id)}`);
        } catch (e) {
          detail.replaceChildren(errBox(e, () => show(id)));
          return;
        }
        const m = msgLine();
        const setStatus = st => async () => {
          try {
            await api(`/research/theses/${enc(t.id)}`, { status: st, revision: t.revision }, 'PUT');
            redraw('thesis');
            drawn.delete('history');
            drawn.delete('summary');
          } catch (x) {
            m.err(x.message);
          }
        };
        const items = (f, label) =>
          t[f] && t[f].length
            ? h(
                'div',
                { class: 'rw-tsec' },
                h('h3', { text: label }),
                h(
                  'ul',
                  {},
                  t[f].map(it =>
                    typeof it === 'string'
                      ? h('li', { text: it })
                      : h(
                          'li',
                          {},
                          h('span', { text: it.text }),
                          ' ',
                          it.source
                            ? h('span', { class: 'tag rw-src-tag', title: 'Source you cited', text: 'Source: ' + it.source })
                            : h('span', {
                                class: 'tag rw-op-tag',
                                title: 'No source given: your own statement',
                                text: 'Your view, unsourced',
                              })
                        )
                  )
                )
              )
            : '';
        const hist = h(
          'details',
          { class: 'rw-hist' },
          h('summary', {
            text: `Revision history (${t.history.length}${t.history_pruned ? ` kept, ${t.history_pruned} older pruned` : ''})`,
          }),
          h(
            'ol',
            { reversed: true },
            t.history.map(v =>
              h(
                'li',
                {},
                h('b', { text: `Revision ${v.rev}` }),
                ' ',
                h('span', { class: 'dim', text: tsLocal(v.at) }),
                h(
                  'ul',
                  {},
                  Object.entries(v.changes).map(([k, c]) =>
                    h('li', { text: k === 'created' ? 'Created' : `${k.replace('_', ' ')}: ${rwShort(c.from)} → ${rwShort(c.to)}` })
                  )
                )
              )
            )
          )
        );
        detail.replaceChildren(
          panel(
            t.title,
            [
              h(
                'div',
                { class: 'row rw-head' },
                tagOf(STANCE, t.stance),
                tagOf(TSTATUS, t.status),
                h('span', {
                  class: 'dim',
                  text: `Created ${tsLocal(t.created_at)} · updated ${tsLocal(t.updated_at)} · status since ${tsLocal(
                    t.status_changed_at
                  )} · revision ${t.revision}`,
                })
              ),
              h(
                'dl',
                { class: 'kv' },
                h('dt', { text: 'Time horizon' }),
                h('dd', { text: t.time_horizon || '—' }),
                h('dt', { text: 'Your confidence' }),
                h('dd', { text: t.confidence ? `${t.confidence} of 5 (your own label; not a probability)` : 'not set' })
              ),
              t.summary ? h('div', { class: 'rw-body', text: t.summary }) : '',
              ...RW_LISTS.map(([f, l]) => items(f, l)),
              hist,
              h(
                'div',
                { class: 'row', style: 'margin-top:8px' },
                h('button', { class: 'btn sm', type: 'button', text: 'Edit', onclick: () => editor(t) }),
                t.status !== 'under_review'
                  ? h('button', { class: 'btn sm', type: 'button', text: 'Mark under review', onclick: setStatus('under_review') })
                  : '',
                t.status !== 'invalidated'
                  ? h('button', { class: 'btn sm', type: 'button', text: 'Mark invalidated', onclick: setStatus('invalidated') })
                  : '',
                t.status !== 'closed' ? h('button', { class: 'btn sm', type: 'button', text: 'Close', onclick: setStatus('closed') }) : '',
                t.status !== 'open' ? h('button', { class: 'btn sm', type: 'button', text: 'Reopen', onclick: setStatus('open') }) : '',
                h('button', {
                  class: 'btn sm',
                  type: 'button',
                  text: 'Delete…',
                  onclick: () => {
                    detail.append(
                      note(
                        'warn',
                        h('b', { text: 'Delete this thesis and its revision history? ' }),
                        'This cannot be undone. Closing or invalidating keeps the record instead.',
                        h(
                          'div',
                          { class: 'row', style: 'margin-top:6px' },
                          h('button', {
                            class: 'btn sm',
                            type: 'button',
                            text: 'Yes, delete',
                            onclick: async () => {
                              try {
                                await api(`/research/theses/${enc(t.id)}?revision=${t.revision}`, undefined, 'DELETE');
                                drawn.delete('history');
                                drawn.delete('summary');
                                redraw('thesis');
                              } catch (x) {
                                m.err(x.message);
                              }
                            },
                          }),
                          h('button', { class: 'btn sm', type: 'button', text: 'Keep it', onclick: () => show(t.id) })
                        )
                      )
                    );
                  },
                }),
                m
              ),
            ],
            'Status changes only when you change it. The workspace never marks a thesis right or wrong.',
            userTag()
          )
        );
      }
      function editor(t) {
        const L = caps ? caps.limits : {},
          f = t || {
            title: '',
            stance: 'neutral',
            status: 'open',
            summary: '',
            time_horizon: '',
            confidence: null,
            evidence: [],
            risks: [],
            catalysts: [],
            assumptions: [],
            invalidation: [],
            sources: [],
          };
        const fld = (id, label, el, hint) =>
          h(
            'div',
            { class: 'fld' },
            h('label', { for: id, text: label }),
            el,
            hint ? h('span', { class: 'dim rw-small', text: hint }) : ''
          );
        const sel = (id, opts, v) => {
          const s = h(
            'select',
            { class: 'sel', id },
            opts.map(([k, l]) => h('option', { value: k, text: l }))
          );
          s.value = v == null ? '' : String(v);
          return s;
        };
        const ta = (id, v, rows) => {
          const x = h('textarea', { class: 'inp rw-wide', id, rows: String(rows || 3) });
          x.value = v || '';
          return x;
        };
        const title = h('input', {
          class: 'inp rw-wide',
          id: 'rw-t-title',
          value: f.title,
          maxlength: String(L.title_max_chars || 120),
          autocomplete: 'off',
        });
        const stance = sel(
            'rw-t-stance',
            [
              ['bullish', 'Bullish'],
              ['bearish', 'Bearish'],
              ['neutral', 'Neutral'],
            ],
            f.stance
          ),
          status = sel(
            'rw-t-status',
            [
              ['open', 'Open'],
              ['under_review', 'Under review'],
              ['invalidated', 'Invalidated'],
              ['closed', 'Closed'],
            ],
            f.status
          );
        const conf = sel(
          'rw-t-conf',
          [
            ['', 'Not set'],
            ['1', '1 (low)'],
            ['2', '2'],
            ['3', '3'],
            ['4', '4'],
            ['5', '5 (high)'],
          ],
          f.confidence
        );
        const horizon = h('input', {
          class: 'inp',
          id: 'rw-t-hz',
          value: f.time_horizon || '',
          maxlength: '60',
          placeholder: 'e.g. 12-18 months',
          autocomplete: 'off',
        });
        const summary = ta('rw-t-sum', f.summary, 4),
          lists = {};
        for (const [k] of RW_LISTS) lists[k] = ta(`rw-t-${k}`, k === 'evidence' ? evToText(f.evidence) : (f[k] || []).join('\n'), 3);
        const m = msgLine();
        const body = () => {
          const b = {
            title: title.value,
            stance: stance.value,
            status: status.value,
            summary: summary.value || null,
            time_horizon: horizon.value || null,
            confidence: conf.value ? Number(conf.value) : null,
          };
          for (const [k] of RW_LISTS) b[k] = k === 'evidence' ? evFromText(lists[k].value) : rwLines(lists[k].value);
          return b;
        };
        const form = h(
          'form',
          {
            class: 'rw-form',
            onsubmit: async e => {
              e.preventDefault();
              try {
                const out = t
                  ? await api(`/research/theses/${enc(t.id)}`, { ...body(), revision: t.revision }, 'PUT')
                  : await api('/research/theses', { symbol: sym, ...body() });
                drawn.delete('history');
                drawn.delete('summary');
                redraw('thesis');
                setTimeout(() => m.ok('Saved revision ' + out.revision + '.'), 0);
              } catch (x) {
                m.err(x.status === 409 ? x.message + ' Your text is still in the form.' : x.message);
              }
            },
          },
          fld('rw-t-title', 'Title', title),
          h(
            'div',
            { class: 'row' },
            fld('rw-t-stance', 'Stance', stance),
            fld('rw-t-status', 'Status', status),
            fld('rw-t-hz', 'Time horizon', horizon),
            fld('rw-t-conf', 'Your confidence (1-5)', conf, 'Your own label, never converted into a probability.')
          ),
          fld('rw-t-sum', 'Thesis summary', summary),
          ...RW_LISTS.map(([k, l]) =>
            fld(
              `rw-t-${k}`,
              l + ' (one per line)',
              lists[k],
              k === 'evidence'
                ? 'Add a source after “ | ”, e.g. “Services were 25% of revenue | FY2026 10-K”. Lines without a source are shown as your own view.'
                : k === 'invalidation'
                ? 'What would prove this thesis wrong?'
                : ''
            )
          ),
          h(
            'div',
            { class: 'row' },
            h('button', { class: 'btn pri', type: 'submit', text: t ? 'Save revision' : 'Create thesis' }),
            h('button', { class: 'btn', type: 'button', text: 'Cancel', onclick: () => (t ? show(t.id) : detail.replaceChildren()) }),
            m
          )
        );
        detail.replaceChildren(
          panel(
            t ? `Edit: ${t.title}` : `New thesis on ${sym}`,
            form,
            t ? 'Saving records which fields changed, from what to what.' : null,
            userTag()
          )
        );
        title.focus();
      }
    },

    async history(p) {
      if (!sym) return needSym(p);
      busy(p, 'Loading research history…');
      let r;
      try {
        r = await api(`/research/history?symbol=${enc(sym)}`);
      } catch (e) {
        if (alive()) {
          p.replaceChildren(storeErr(e, () => redraw('history')));
          done(p);
        }
        return;
      }
      if (!alive()) return;
      const label = h('input', {
          class: 'inp',
          id: 'rw-snap-label',
          maxlength: '120',
          placeholder: 'e.g. Before Q3 results',
          autocomplete: 'off',
        }),
        m = msgLine(),
        snapBox = h('div', {});
      const snapForm = h(
        'form',
        {
          class: 'row',
          onsubmit: async e => {
            e.preventDefault();
            const b = e.target.querySelector('button');
            b.disabled = true;
            m.clear();
            try {
              await api('/research/snapshots', { symbol: sym, label: label.value || null });
              redraw('history');
            } catch (x) {
              m.err(x.message);
              b.disabled = false;
            }
          },
        },
        h('div', { class: 'fld' }, h('label', { for: 'rw-snap-label', text: 'Snapshot label (optional)' }), label),
        h('button', { class: 'btn', type: 'submit', text: 'Save snapshot of current data' }),
        m
      );
      const ev = r.events.length
        ? h(
            'ol',
            { class: 'rw-timeline' },
            r.events.map(e =>
              h(
                'li',
                {},
                h('span', { class: 'dim rw-when', text: tsLocal(e.at) }),
                h('b', { text: e.label }),
                ' ',
                h('span', { text: e.title || '' })
              )
            )
          )
        : empty('No research recorded yet', 'Notes, thesis changes and snapshots for this symbol appear here, newest first.');
      const snaps = r.snapshots.length
        ? h(
            'ul',
            { class: 'rw-tlist' },
            r.snapshots.map(s =>
              h(
                'li',
                { class: 'row' },
                h('span', { text: `${tsLocal(s.created_at)}${s.label ? ' — ' + s.label : ''}` }),
                h('button', { class: 'btn sm', type: 'button', text: 'View', onclick: () => viewSnap(s.id) }),
                h('button', {
                  class: 'btn sm',
                  type: 'button',
                  text: 'Delete',
                  'aria-label': `Delete snapshot ${s.label || tsLocal(s.created_at)}`,
                  onclick: async () => {
                    try {
                      await api(`/research/snapshots/${enc(s.id)}`, undefined, 'DELETE');
                      redraw('history');
                    } catch (x) {
                      m.err(x.message);
                    }
                  },
                })
              )
            )
          )
        : h('div', { class: 'dim', text: 'No snapshots saved.' });
      const revs = Object.entries(r.thesis_revisions).map(([id, t]) =>
        h(
          'details',
          {},
          h('summary', { text: `${t.title} — ${t.revisions.length} revision(s)` }),
          h(
            'ol',
            { reversed: true },
            t.revisions.map(v =>
              h(
                'li',
                {},
                h('span', { class: 'dim', text: tsLocal(v.at) + ' · ' }),
                Object.entries(v.changes)
                  .map(([k, c]) => (k === 'created' ? 'created' : `${k.replace('_', ' ')}: ${rwShort(c.from)} → ${rwShort(c.to)}`))
                  .join('; ')
              )
            )
          )
        )
      );
      p.replaceChildren(
        note(
          '',
          h('b', { text: 'What each record is. ' }),
          'Notes and thesis revisions are your own entries with the time you made them. Snapshots store what the provider returned when you saved them — not a reconstruction of what was known earlier. The Fundamentals and Technical tabs always show current provider data.'
        ),
        h(
          'div',
          { class: 'grid rw-two' },
          panel(
            'Activity (newest first)',
            [ev, r.activity_pruned ? note('', `${r.activity_pruned} older entries were pruned to keep the file small.`) : ''],
            null,
            userTag()
          ),
          h(
            'div',
            {},
            panel(
              'Snapshots',
              [snapForm, snaps, snapBox],
              'A snapshot records a fixed set of fundamentals and technical values with their retrieval time.',
              null
            ),
            revs.length ? panel('Thesis revisions', revs, null, userTag()) : ''
          )
        )
      );
      done(p);
      async function viewSnap(id) {
        snapBox.replaceChildren(loading('Loading snapshot…'));
        try {
          const s = await api(`/research/snapshots/${enc(id)}`),
            d = s.data;
          snapBox.replaceChildren(
            h(
              'div',
              { class: 'rw-snap' },
              h('b', { text: `Saved ${tsLocal(s.created_at)}` }),
              h('div', {
                class: 'dim rw-small',
                text: `${d.note} Provider data retrieved ${tsLocal(s.provider_retrieved_ts)}${
                  d.technical_bar ? `; technical values on the daily bar of ${d.technical_bar}` : ''
                }.`,
              }),
              d.fundamentals
                ? h('div', { class: 'rw-ms' }, d.fundamentals.map(rwMetricRow))
                : note('warn', `Fundamentals were not available: ${d.fundamentals_status}`),
              d.technical
                ? h(
                    'dl',
                    { class: 'kv' },
                    Object.entries(d.technical)
                      .filter(([k]) => k !== 'returns')
                      .map(([k, v]) => [
                        h('dt', { text: k.replace(/_/g, ' ') }),
                        h('dd', { text: v == null ? '—' : typeof v === 'number' ? nf(v, 2) : String(v) }),
                      ])
                  )
                : note('warn', `Technical values were not available: ${d.technical_status}`)
            )
          );
        } catch (e) {
          snapBox.replaceChildren(errBox(e, () => viewSnap(id)));
        }
      }
    },

    async compare(p) {
      const max = caps ? caps.compare_max_symbols : 4;
      const inp = h('input', {
        class: 'inp rw-wide',
        id: 'rw-cmp',
        value: cfg.cmp || (sym ? sym + ', ' : ''),
        maxlength: '200',
        placeholder: 'e.g. AAPL, MSFT, NSE:TCS',
        autocomplete: 'off',
        spellcheck: 'false',
      });
      const out = h('div', { class: 'minw0', 'aria-live': 'polite' }),
        m = msgLine();
      const fromWl = h('button', {
        class: 'btn sm',
        type: 'button',
        text: `Use my default watchlist (first ${max})`,
        onclick: async () => {
          try {
            await wlLoad();
            const w = wlDefault();
            if (!w || !w.symbols.length) {
              m.err('Your default watchlist is empty.');
              return;
            }
            inp.value = w.symbols.slice(0, max).join(', ');
          } catch (x) {
            m.err(x.message);
          }
        },
      });
      const runCompare = async () => {
        const b = form.querySelector('button[type=submit]');
        cfg.cmp = inp.value;
        save();
        m.clear();
        b.disabled = true;
        out.setAttribute('aria-busy', 'true');
        out.replaceChildren(loading('Collecting evidence (fundamentals may need a few provider requests per symbol)…'));
        try {
          const r = await api(
            `/research/compare?symbols=${enc(
              inp.value
                .split(',')
                .map(s => s.trim())
                .filter(Boolean)
                .join(',')
            )}`
          );
          drawCompare(out, r);
        } catch (x) {
          out.replaceChildren(errBox(x, runCompare));
        } finally {
          b.disabled = false;
          out.setAttribute('aria-busy', 'false');
        }
      };
      const form = h(
        'form',
        {
          class: 'row',
          onsubmit: e => {
            e.preventDefault();
            runCompare();
          },
        },
        h(
          'div',
          { class: 'fld', style: 'flex:1 1 260px' },
          h('label', { for: 'rw-cmp', text: `Symbols to compare (2-${max}, comma-separated)` }),
          inp
        ),
        h('button', { class: 'btn pri', type: 'submit', text: 'Compare' }),
        fromWl,
        m
      );
      p.replaceChildren(
        panel(
          'Compare research evidence',
          [
            form,
            h('div', {
              class: 'dim rw-small',
              text: 'Columns stay in the order you enter them. Nothing is ranked or scored; rows that should not be compared directly (different currencies, reporting periods or bases) are flagged.',
            }),
          ],
          null,
          provTag()
        ),
        out
      );
      done(p);
    },
  };
  function drawCompare(out, r) {
    const cols = r.columns,
      groups = [];
    for (const row of r.rows) {
      let g = groups.find(x => x.name === row.group);
      if (!g) groups.push((g = { name: row.group, rows: [] }));
      g.rows.push(row);
    }
    const cell = (c, id) =>
      !c
        ? h('span', { class: 'dim', title: 'No data for this symbol', text: '—' })
        : c.status !== 'ok'
        ? h('span', { title: c.reason || '' }, tagOf(RW_STATUS, c.status === 'unavailable' ? 'unavailable' : c.status))
        : h(
            'span',
            {},
            c.unit === 'text' ? String(c.value) : c.unit === 'index' ? nf(c.value, 1) : rwValue({ ...c, id }),
            c.period_end ? h('span', { class: 'dim rw-cell-sub', text: (RW_BASIS[c.basis] || '') + ' ' + c.period_end }) : ''
          );
    const head = h(
      'tr',
      {},
      h('th', { scope: 'col', text: 'Metric' }),
      cols.map(c =>
        h(
          'th',
          { scope: 'col' },
          h('a', {
            href: '#/workspace',
            onclick: e => {
              e.preventDefault();
              setSymbol(c.symbol);
            },
            text: c.symbol,
          }),
          h('div', {
            class: 'dim rw-cell-sub',
            text: [
              c.name,
              c.currency && c.currency.trading,
              c.research
                ? { active_thesis: 'active thesis', notes_only: 'notes', inactive_thesis: 'closed thesis', none: 'no research' }[
                    c.research.status
                  ]
                : '',
            ]
              .filter(Boolean)
              .join(' · '),
          }),
          c.fundamentals_status && !['ok', 'partial'].includes(c.fundamentals_status)
            ? h('div', { class: 'dn rw-cell-sub', text: 'fundamentals: ' + c.fundamentals_status })
            : '',
          c.technical_status && c.technical_status !== 'ok'
            ? h('div', { class: 'dn rw-cell-sub', text: 'daily bars: ' + c.technical_status })
            : ''
        )
      )
    );
    const body = groups.map(g => [
      h('tr', { class: 'rw-grp' }, h('th', { scope: 'rowgroup', colspan: String(cols.length + 1), text: g.name })),
      ...g.rows.map(row =>
        h(
          'tr',
          { class: row.comparable ? '' : 'rw-flagged' },
          h(
            'th',
            { scope: 'row' },
            row.label,
            row.flags.map(f => h('div', { class: 'rw-flag', text: '⚠ ' + f.text }))
          ),
          row.cells.map(c => h('td', { class: 'num' }, cell(c, row.id)))
        )
      ),
    ]);
    const research = h(
      'tr',
      {},
      h('th', { scope: 'row', text: 'Active thesis (yours)' }),
      cols.map(c =>
        h(
          'td',
          {},
          c.research && c.research.active ? [tagOf(STANCE, c.research.active.stance), ' ', tagOf(TSTATUS, c.research.active.status)] : '—'
        )
      )
    );
    out.replaceChildren(
      (r.warnings || []).length
        ? note(
            'warn',
            h(
              'ul',
              { class: 'pi-warn' },
              r.warnings.map(w => h('li', { text: w }))
            )
          )
        : '',
      h(
        'div',
        { class: 'tw', tabindex: '0', role: 'region', 'aria-label': 'Research comparison (scrollable)' },
        h(
          'table',
          { class: 'rw-cmp' },
          h('caption', { class: 'sr', text: 'Research comparison' }),
          h('thead', {}, head),
          h(
            'tbody',
            {},
            body,
            h('tr', { class: 'rw-grp' }, h('th', { scope: 'rowgroup', colspan: String(cols.length + 1), text: 'Your research' })),
            research
          )
        )
      ),
      h('div', {
        class: 'dim rw-small',
        text: `${r.note} Generated ${tsLocal(r.generated_at)} · ${r.downloads.daily_history} daily-history download(s), ${
          r.downloads.daily_history_cache_hits
        } from cache. ${r.disclaimer}`,
      })
    );
  }
  select(cfg.tab);
};
const rwShort = v =>
  v == null
    ? '—'
    : Array.isArray(v)
    ? `${v.length} item${v.length === 1 ? '' : 's'}`
    : (s => (s.length > 60 ? s.slice(0, 59) + '…' : s))(String(v).replace(/_/g, ' '));
const apiUrl = path => (window.__API_BASE__ || '').replace(/\/$/, '') + '/api/v2' + path;
