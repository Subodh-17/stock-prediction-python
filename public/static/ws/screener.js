/* Screener page. */
'use strict';

VIEWS.screener = async root => {
  root.append(
    h('h1', { text: 'Market Screener' }),
    h('p', {
      class: 'sub',
      text: 'Technical filters over a small, fixed universe of instruments — not the whole market. Every value comes from completed daily bars (historical data, not live prices); each row states the bar it was evaluated on.',
    })
  );
  const top = h('div', { class: 'c12 minw0' }, loading('Loading screener settings…'));
  root.append(bento(top));
  let caps;
  try {
    [caps] = await Promise.all([S.scrCaps ? Promise.resolve(S.scrCaps) : api('/screener/capabilities'), wlLoad().catch(() => null)]);
    S.scrCaps = caps;
  } catch (e) {
    top.replaceChildren(errBox(e, () => render()));
    return;
  }
  if (cur() !== 'screener') return;
  const st = loadScrCfg(),
    pend = store.get('ws.scr.pending', null);
  if (pend && pend.universe === 'watchlist') {
    st.universe = 'watchlist';
    st.watchlist_id = String(pend.watchlist_id || '');
    store.set('ws.scr.pending', null);
  }
  const save = () => store.set('ws.scr', st),
    lists = (WL.data && WL.data.watchlists) || [];
  if (st.universe === 'watchlist' && !lists.some(w => w.id === st.watchlist_id)) st.watchlist_id = lists.length ? WL.data.default_id : '';
  if (st.universe === 'watchlist' && !lists.length) st.universe = 'us_large_caps';
  if (st.universe === 'configured' && !caps.universes.some(u => u.id === 'configured')) st.universe = 'us_large_caps';
  const B = caps.bounds;

  // ---- form controls (each bound to one field of st)
  let uid = 0;
  const ctl = [];
  const field = (label, el, hint) => {
    const id = el.id || (el.id = 'scr-f' + ++uid);
    return h(
      'div',
      { class: 'fld' },
      h('label', { for: id, text: label }),
      el,
      hint ? h('span', { class: 'dim scr-hint', text: hint }) : ''
    );
  };
  const numIn = (k, b, step, ph) => {
    const el = h('input', {
      class: 'inp sm',
      type: 'number',
      inputmode: 'decimal',
      step: step || 'any',
      min: String(b[0]),
      max: String(b[1]),
      placeholder: ph || 'any',
      value: String(st[k] ?? ''),
    });
    el.addEventListener('input', () => {
      st[k] = el.value === '' ? '' : el.value;
      save();
    });
    ctl.push(() => {
      el.value = String(st[k] ?? '');
    });
    return el;
  };
  const selIn = (k, opts) => {
    const el = h(
      'select',
      { class: 'sel sm' },
      opts.map(([v, l]) => h('option', { value: v, text: l }))
    );
    el.value = String(st[k]);
    el.addEventListener('change', () => {
      st[k] = el.value;
      save();
      onChange();
    });
    ctl.push(() => {
      el.value = String(st[k]);
    });
    return el;
  };
  const chkIn = (k, label) => {
    const el = h('input', { type: 'checkbox', checked: !!st[k] });
    el.addEventListener('change', () => {
      st[k] = el.checked;
      save();
    });
    ctl.push(() => {
      el.checked = !!st[k];
    });
    return h('label', { class: 'pc-chk' }, el, label);
  };
  const uniOpts = caps.universes.filter(u => u.id !== 'watchlist' || lists.length).map(u => [u.id, u.size ? `${u.label}` : u.label]);
  const uniSel = selIn('universe', uniOpts);
  const wlSel = selIn(
    'watchlist_id',
    lists.map(w => [w.id, `${w.name} (${w.count})`])
  );
  const customIn = h('textarea', {
    class: 'inp',
    rows: '2',
    maxlength: '1500',
    placeholder: 'AAPL, MSFT, NSE:TCS, VOD.L',
    spellcheck: 'false',
    value: st.custom,
  });
  customIn.value = st.custom;
  customIn.addEventListener('input', () => {
    st.custom = customIn.value;
    save();
  });
  ctl.push(() => {
    customIn.value = st.custom;
  });
  const asOf = h('input', { class: 'inp sm', type: 'date', value: st.as_of });
  asOf.addEventListener('change', () => {
    st.as_of = asOf.value;
    save();
  });
  ctl.push(() => {
    asOf.value = st.as_of;
  });
  const wlFld = field('Watchlist', wlSel),
    customFld = field('Symbols (comma or space separated)', customIn, `At most ${caps.limits.max_symbols}.`);
  const members = h('div', {});
  function onChange() {
    wlFld.hidden = st.universe !== 'watchlist';
    customFld.hidden = st.universe !== 'custom';
    const u = caps.universes.find(x => x.id === st.universe),
      syms =
        u && u.symbols ? u.symbols : st.universe === 'watchlist' ? (lists.find(w => w.id === st.watchlist_id) || {}).symbols || [] : null;
    if (!syms) {
      members.replaceChildren();
      return;
    }
    const q = h('input', {
        class: 'inp sm',
        type: 'search',
        placeholder: 'Find a symbol',
        'aria-label': 'Find a symbol in this universe',
      }),
      list = h('ul', { class: 'uni-list' });
    const draw = () => {
      const t = q.value.trim().toUpperCase(),
        hit = syms.filter(s => !t || s.includes(t));
      list.replaceChildren(
        ...hit.map(s =>
          h(
            'li',
            {},
            h('button', {
              type: 'button',
              class: 'pill',
              title: `Open ${s} in Instrument Research`,
              text: s,
              onclick: () => openResearch(s),
            })
          )
        ),
        ...(hit.length ? [] : [h('li', { class: 'dim', text: 'No symbol in this universe matches.' })])
      );
    };
    q.addEventListener('input', draw);
    draw();
    members.replaceChildren(
      h(
        'details',
        { class: 'uni' },
        h('summary', {
          text: `${syms.length} symbol${syms.length === 1 ? '' : 's'} in this universe${u && u.description ? ' — ' + u.description : ''}`,
        }),
        q,
        list
      )
    );
  }
  const cond = [
    ['', 'Off'],
    ['above', 'Fast above slow'],
    ['below', 'Fast below slow'],
    ['crossed_up', 'Crossed above'],
    ['crossed_down', 'Crossed below'],
  ];
  const grpKeys = {
    price: ['price_min', 'price_max', 'chg_min', 'chg_max', 'chga_min', 'chga_max'],
    trend: ['psma_side', 'sma_cond', 'ema_cond'],
    rsi: ['rsi_min', 'rsi_max', 'rsi_zone'],
    volume: ['vol_min', 'rvol_min', 'rvol_max'],
    bb: ['bb_pos', 'bb_pctb_min', 'bb_pctb_max', 'bb_squeeze'],
  };
  const grpActiveCount = id => (grpKeys[id] || []).filter(k => (k === 'bb_squeeze' ? !!st[k] : String(st[k] ?? '').trim() !== '')).length;
  const grpBadges = [];
  const grp = (id, title, wide, defaultOpen, ...kids) => {
    const cnt = grpActiveCount(id),
      badgeEl = h('span', { class: 'tag', hidden: !cnt, text: cnt ? `${cnt} active` : '' });
    const det = h(
      'details',
      { class: 'scr-grp' + (wide ? ' wide' : ''), open: defaultOpen || cnt > 0 },
      h('summary', { class: 'scr-sum' }, h('span', { text: title }), badgeEl),
      h('fieldset', { class: 'scr-fs' }, h('legend', { class: 'sr', text: title }), h('div', { class: 'scr-fields' }, ...kids))
    );
    grpBadges.push(() => {
      const n = grpActiveCount(id);
      badgeEl.hidden = !n;
      badgeEl.textContent = n ? `${n} active` : '';
      if (n > 0) det.open = true;
    });
    return det;
  };
  const refreshGrpBadges = () => grpBadges.forEach(fn => fn());
  const form = h(
    'form',
    {
      class: 'scr-form',
      'aria-label': 'Screener filters',
      onsubmit: e => {
        e.preventDefault();
        scan();
      },
    },
    h(
      'div',
      { class: 'scr-uni' },
      field('Universe', uniSel),
      wlFld,
      customFld,
      field('Evaluate as of (optional)', asOf, 'Blank = the latest completed daily bar.'),
      members
    ),
    h(
      'div',
      { class: 'scr-grid' },
      grp(
        'price',
        'Price',
        false,
        true,
        field('Min price', numIn('price_min', B.price)),
        field('Max price', numIn('price_max', B.price)),
        field('Min change %', numIn('chg_min', B.change_pct)),
        field('Max change %', numIn('chg_max', B.change_pct)),
        field('Min price change', numIn('chga_min', B.change)),
        field('Max price change', numIn('chga_max', B.change))
      ),
      grp(
        'trend',
        'Moving Averages & Trend',
        true,
        true,
        field(
          'Close vs SMA',
          selIn('psma_side', [
            ['', 'Off'],
            ['above', 'Above'],
            ['below', 'Below'],
          ])
        ),
        field('SMA period', numIn('psma_period', B.period, 1)),
        field('SMA cross', selIn('sma_cond', cond)),
        field('SMA cross: within bars', numIn('sma_within', B.within, 1), 'For “crossed”'),
        field('SMA cross: fast', numIn('sma_fast', B.period, 1)),
        field('SMA cross: slow', numIn('sma_slow', B.period, 1)),
        field('EMA cross', selIn('ema_cond', cond)),
        field('EMA cross: within bars', numIn('ema_within', B.within, 1), 'For “crossed”'),
        field('EMA cross: fast', numIn('ema_fast', B.period, 1)),
        field('EMA cross: slow', numIn('ema_slow', B.period, 1))
      ),
      grp(
        'rsi',
        'RSI (Wilder)',
        false,
        false,
        field('Period', numIn('rsi_period', B.rsi_period, 1)),
        field(
          'Zone',
          selIn('rsi_zone', [
            ['', 'Off'],
            ['oversold', 'Oversold'],
            ['overbought', 'Overbought'],
          ])
        ),
        field('Min RSI', numIn('rsi_min', B.rsi_value)),
        field('Max RSI', numIn('rsi_max', B.rsi_value)),
        field('Oversold ≤', numIn('rsi_os', B.rsi_value)),
        field('Overbought ≥', numIn('rsi_ob', B.rsi_value))
      ),
      grp(
        'volume',
        'Volume',
        false,
        false,
        field('Min volume', numIn('vol_min', B.volume, 1)),
        field('Rel. volume period', numIn('rvol_period', B.rvol_period, 1), 'Prior bars averaged'),
        field('Min rel. volume ×', numIn('rvol_min', B.rvol), 'e.g. 2 = spike'),
        field('Max rel. volume ×', numIn('rvol_max', B.rvol))
      ),
      grp(
        'bb',
        'Bollinger Bands',
        true,
        false,
        field(
          'Position',
          selIn('bb_pos', [
            ['', 'Off'],
            ['above_upper', 'Above upper'],
            ['below_lower', 'Below lower'],
            ['inside', 'Inside bands'],
          ])
        ),
        field('Period', numIn('bb_period', B.bb_period, 1)),
        field('Multiplier (σ)', numIn('bb_k', B.bb_k, 0.5)),
        field('Squeeze lookback', numIn('bb_sq_lb', B.squeeze_lookback, 1)),
        field('Min %B', numIn('bb_pctb_min', B.pctb)),
        field('Max %B', numIn('bb_pctb_max', B.pctb)),
        h('div', { class: 'fld' }, h('span', { class: 'lbl', text: 'Squeeze' }), chkIn('bb_squeeze', 'Width at its low'))
      )
    )
  );
  form.addEventListener('change', refreshGrpBadges);
  form.addEventListener('input', refreshGrpBadges);
  const formErr = h('div', { class: 'pc-err', role: 'alert' });
  const scanBtn = h('button', { class: 'btn pri', type: 'button', text: 'Scan', onclick: () => scan() });
  const cancelBtn = h('button', { class: 'btn', type: 'button', text: 'Cancel scan', hidden: true });
  const resetBtn = h('button', {
    class: 'btn',
    type: 'button',
    text: 'Reset filters',
    title: 'Restore the default universe and clear every filter',
    onclick: () => {
      Object.assign(st, scrDefaults());
      save();
      ctl.forEach(f => f());
      onChange();
      refreshGrpBadges();
      formErr.textContent = '';
    },
  });
  const prog = h('progress', { max: '1', value: '0', class: 'scr-prog', 'aria-label': 'Scan progress' }),
    progTxt = h('span', { class: 'dim', role: 'status', 'aria-live': 'polite' });
  const progRow = h('div', { class: 'row scr-progrow', hidden: true }, prog, progTxt);
  const ctaBar = h('div', { class: 'scr-cta-bar' }, scanBtn, cancelBtn, resetBtn, formErr, progRow);
  const resBox = h('div', {}),
    addSel = h(
      'select',
      { class: 'sel sm', id: 'scr-addto' },
      lists.map(w => h('option', { value: w.id, text: w.name }))
    ),
    addMsg = msgLine();
  if (WL.data) addSel.value = store.get('ws.scr.addto', WL.data.default_id);
  if (!addSel.value && lists.length) addSel.value = WL.data.default_id;
  addSel.addEventListener('change', () => store.set('ws.scr.addto', addSel.value));
  const addBar = lists.length
    ? h(
        'div',
        { class: 'row scr-addbar' },
        h('div', { class: 'fld' }, h('label', { for: 'scr-addto', text: 'Add results to' }), addSel),
        addMsg
      )
    : '';
  // ---- saved presets (server-side): universe, symbols, filters and sort -- never scan results
  const P = { list: [], cur: store.get('ws.scr.preset', '') || '' };
  const presetSel = h('select', { class: 'sel sm', id: 'scr-preset' }),
    presetName = h('input', {
      class: 'inp sm',
      id: 'scr-preset-name',
      maxlength: '60',
      placeholder: 'Name for a new preset',
      autocomplete: 'off',
    });
  const presetMsg = msgLine(),
    presetRow = h('div', { class: 'row scr-presets' });
  const cfgFromSt = () => {
    const { body, errs } = scrBody(st, caps);
    if (errs.length) throw new Error(errs.join(' '));
    delete body.as_of;
    if (S.scrSort && S.scrSort.k) body.sort = { key: S.scrSort.k, desc: !!S.scrSort.desc };
    return body;
  };
  const curPreset = () => P.list.find(p => p.id === presetSel.value);
  const pAct = async (fn, ok, keep) => {
    try {
      const r = await fn();
      presetMsg.ok(typeof ok === 'function' ? ok(r) : ok);
      await loadPresets(keep === undefined ? (r && r.id) || presetSel.value : keep);
    } catch (x) {
      presetMsg.err(x.message);
      if (x.status === 409) loadPresets(presetSel.value);
    }
  };
  function applyPreset(p) {
    if (!p.valid) {
      presetMsg.err(`“${p.name}” cannot be loaded: ${p.problem} Edit the filters and use Update to repair it, or delete it.`);
      return;
    }
    Object.assign(st, scrDefaults(), stFromConfig(p.config));
    save();
    ctl.forEach(f => f());
    onChange();
    refreshGrpBadges();
    S.scrSort = p.config.sort ? { k: p.config.sort.key, desc: p.config.sort.desc, page: 0 } : { k: 'status', desc: false, page: 0 };
    P.cur = p.id;
    store.set('ws.scr.preset', p.id);
    formErr.textContent = '';
    presetMsg.ok(`Loaded “${p.name}”. Press Scan to run it.`);
    drawPresetRow();
  }
  function drawPresetRow() {
    const p = curPreset(),
      confirmDel = h('span', { class: 'row', hidden: true });
    const del = h('button', { class: 'btn sm', type: 'button', text: 'Delete…', disabled: !p });
    del.addEventListener('click', () => {
      confirmDel.hidden = false;
      del.hidden = true;
      confirmDel.querySelector('button').focus();
    });
    confirmDel.append(
      h('span', { class: 'dim', text: p ? `Delete “${p.name}”? ` : '' }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Yes, delete',
        onclick: () =>
          pAct(() => api(`/screener/presets/${enc(p.id)}?revision=${p.revision}`, undefined, 'DELETE'), `Deleted “${p && p.name}”.`, ''),
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Keep',
        onclick: () => {
          confirmDel.hidden = true;
          del.hidden = false;
          del.focus();
        },
      })
    );
    presetRow.replaceChildren(
      h('div', { class: 'fld' }, h('label', { for: 'scr-preset', text: 'Saved presets' }), presetSel),
      h('button', { class: 'btn sm', type: 'button', text: 'Load', disabled: !p, onclick: () => applyPreset(curPreset()) }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Update',
        disabled: !p,
        title: 'Save the current universe, filters and sort into the selected preset',
        onclick: () =>
          pAct(
            () => api(`/screener/presets/${enc(p.id)}`, { config: cfgFromSt(), revision: p.revision }, 'PUT'),
            r => `Updated “${r.name}”.`
          ),
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Duplicate',
        disabled: !p,
        onclick: () =>
          pAct(
            () => api(`/screener/presets/${enc(p.id)}/duplicate`, {}),
            r => `Created “${r.name}”.`
          ),
      }),
      h('div', { class: 'fld' }, h('label', { for: 'scr-preset-name', text: 'Preset name' }), presetName),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Save as new',
        onclick: () => {
          const n = presetName.value.trim();
          if (!n) {
            presetMsg.err('Type a name for the new preset.');
            presetName.focus();
            return;
          }
          pAct(
            async () => {
              const r = await api('/screener/presets', { name: n, config: cfgFromSt() });
              presetName.value = '';
              P.cur = r.id;
              store.set('ws.scr.preset', r.id);
              return r;
            },
            r => `Saved “${r.name}”.`
          );
        },
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Rename',
        disabled: !p,
        title: 'Rename the selected preset to the name typed in Preset name',
        onclick: () => {
          const n = presetName.value.trim();
          if (!n) {
            presetMsg.err('Type the new name in Preset name.');
            presetName.focus();
            return;
          }
          pAct(
            async () => {
              const r = await api(`/screener/presets/${enc(p.id)}`, { name: n, revision: p.revision }, 'PUT');
              presetName.value = '';
              return r;
            },
            r => `Renamed to “${r.name}”.`
          );
        },
      }),
      del,
      confirmDel
    );
    if (p && !p.valid) presetRow.append(h('span', { class: 'wn scr-hint', text: `⚠ ${p.problem}` }));
  }
  async function loadPresets(selectId) {
    try {
      const r = await api('/screener/presets');
      P.list = r.presets;
    } catch (e) {
      if (e.code === 'state_unreadable')
        presetRow.replaceChildren(recoverBox(e, () => loadPresets(), '/screener/presets/recover', 'presets'));
      else presetMsg.err(e.message);
      return;
    }
    presetSel.replaceChildren(
      h('option', { value: '', text: P.list.length ? 'Choose a preset…' : 'No saved presets yet' }),
      ...P.list.map(p => h('option', { value: p.id, text: (p.valid ? '' : '⚠ ') + p.name }))
    );
    presetSel.value = P.list.some(p => p.id === selectId) ? selectId : P.list.some(p => p.id === P.cur) ? P.cur : '';
    drawPresetRow();
  }
  presetSel.addEventListener('change', () => {
    presetMsg.clear();
    drawPresetRow();
  });
  loadPresets(P.cur);
  top.replaceChildren(
    panel(
      'Filters',
      [presetRow, presetMsg, ctaBar, form],
      `Daily completed bars over ${caps.lookback} from ${
        caps.provider === 'yahoo' ? 'Yahoo Finance (yfinance)' : caps.provider
      }. A scan covers at most ${caps.limits.max_symbols} symbols and makes at most ${caps.limits.max_fetches_per_scan} new downloads (${
        caps.limits.concurrency
      } at a time); downloaded symbols are reused from the cache.`
    )
  );
  root.append(
    bento(
      panel(
        'Results',
        [addBar, resBox],
        'Filters are combined with AND. “Insufficient data” means a filter could not be evaluated (too little history or no volume); it is never counted as a match or a miss. Missing values sort last.',
        null,
        'c12 minw0'
      )
    )
  );
  onChange();
  const ctlScan = { dead: false };
  window.addEventListener(
    'hashchange',
    () => {
      ctlScan.dead = true;
    },
    { once: true }
  );

  function renderResults(res) {
    if (!res) {
      resBox.replaceChildren(empty('Nothing evaluated', 'The scan was cancelled before any symbol was evaluated.'));
      return;
    }
    const shown = res.rows,
      inTarget = () => new Set((wlById(addSel.value) || { symbols: [] }).symbols);
    const m = r => r.metrics || {};
    const cols = [
      {
        k: 'symbol',
        h: 'Symbol',
        row: 1,
        get: r => r.symbol,
        f: r =>
          h('a', {
            href: '#/research',
            title: `Open ${r.symbol} in Instrument Research`,
            onclick: e => {
              e.preventDefault();
              openResearch(r.symbol);
            },
            text: r.symbol,
          }),
      },
      {
        k: 'status',
        h: 'Result',
        get: r => Object.keys(ROW_STATUS).indexOf(r.status),
        f: r => statusTag(r),
        title: 'Sort by result (matches first)',
      },
      { k: 'close', h: 'Close', num: 1, get: r => m(r).close, f: r => (m(r).close == null ? '—' : money(m(r).close, r.currency)) },
      { k: 'chg', h: 'Chg %', num: 1, get: r => m(r).change_pct, f: r => signed(m(r).change_pct) },
      { k: 'vol', h: 'Volume', num: 1, get: r => m(r).volume, f: r => big(m(r).volume) },
      {
        k: 'rvol',
        h: 'Rel. vol',
        num: 1,
        get: r => m(r).rvol,
        f: r => (m(r).rvol == null ? '—' : nf(m(r).rvol, 2) + '×'),
        title: 'Sort by relative volume (bar volume ÷ mean of the previous bars)',
      },
      { k: 'rsi', h: 'RSI', num: 1, get: r => m(r).rsi, f: r => (m(r).rsi == null ? '—' : nf(m(r).rsi, 1)) },
      { k: 'sma', h: 'vs SMA 50', num: 1, get: r => vsSma(m(r)), f: r => signed(vsSma(m(r))) },
      { k: 'trend', h: 'Trend', get: r => m(r).trend, f: r => trendEl(m(r).trend) },
      {
        k: 'vola',
        h: 'Vol. 20d',
        num: 1,
        get: r => m(r).volatility_20d,
        f: r => (m(r).volatility_20d == null ? '—' : nf(m(r).volatility_20d, 1) + '%'),
        title: 'Sort by annualised 20-day volatility',
      },
      { k: 'bar', h: 'Daily bar', get: r => r.evaluated_bar, f: r => r.evaluated_bar || '—' },
      {
        k: 'why',
        h: 'Checks',
        f: r =>
          r.checks.length
            ? h(
                'details',
                { class: 'why' },
                h('summary', { text: `${r.checks.filter(c => c.pass === true).length}/${r.checks.length} pass` }),
                h(
                  'ul',
                  {},
                  r.checks.map(c =>
                    h('li', {
                      class: c.pass === true ? 'up' : c.pass === false ? 'dn' : 'wn',
                      text: `${c.pass === true ? '✓' : c.pass === false ? '✕' : '?'} ${c.label}${
                        c.pass == null ? ' — not enough data' : ''
                      }`,
                    })
                  )
                )
              )
            : r.reason
            ? h('span', { class: 'dim', title: r.reason, text: r.reason.length > 60 ? r.reason.slice(0, 59) + '…' : r.reason })
            : h('span', { class: 'dim', text: 'no filters' }),
      },
      {
        k: 'add',
        h: '',
        f: r => {
          const has = inTarget().has(r.symbol);
          return h('button', {
            class: 'btn sm',
            type: 'button',
            disabled: !lists.length || has,
            'aria-label': has ? `${r.symbol} is already in the selected watchlist` : `Add ${r.symbol} to the selected watchlist`,
            text: has ? 'Listed' : '+ Add',
            onclick: async e => {
              const b = e.target;
              b.disabled = true;
              try {
                await wlAdd(addSel.value, r.symbol);
                await wlLoad();
                b.textContent = 'Listed';
                addMsg.ok(`Added ${r.symbol} to “${(wlById(addSel.value) || {}).name}”.`);
              } catch (x) {
                addMsg.err(x.message);
                b.disabled = x.code === 'duplicate_symbol';
                if (x.code === 'duplicate_symbol') b.textContent = 'Listed';
              }
            },
          });
        },
      },
    ];
    const st0 = S.scrSort || (S.scrSort = { k: 'status', desc: false, page: 0 });
    const matches = res.counts.match,
      csvMsg = msgLine();
    const csvBtn = h('button', {
      class: 'btn sm',
      type: 'button',
      text: '⤓ Export CSV',
      title: 'Download these results (all rows, every column) as a CSV file',
      onclick: async () => {
        csvBtn.disabled = true;
        try {
          await downloadFrom(`/screener/result.csv?key=${enc(res.key)}`, 'screener.csv');
          csvMsg.ok('CSV downloaded.');
        } catch (x) {
          csvMsg.err(x.status === 404 ? 'These results have expired on the server (kept 15 minutes). Scan again, then export.' : x.message);
        } finally {
          csvBtn.disabled = false;
        }
      },
    });
    resBox.replaceChildren(
      h('div', { class: 'row scr-export' }, csvBtn, csvMsg),
      scanSummary(res),
      matches === 0 && res.counts.evaluated
        ? note(
            'warn',
            h('b', { text: 'No symbol matched every filter. ' }),
            'Loosen a filter or choose a different universe. All evaluated symbols are listed below.'
          )
        : '',
      sortTable(cols, shown, { label: 'Screener results', page: 25, state: st0 })
    );
    addSel.onchange = () => {
      store.set('ws.scr.addto', addSel.value);
      renderResults(res);
    };
  }
  async function scan() {
    const { body, errs } = scrBody(st, caps);
    if (errs.length) {
      formErr.textContent = errs.join(' ');
      return;
    }
    formErr.textContent = '';
    scanBtn.disabled = true;
    cancelBtn.hidden = false;
    cancelBtn.disabled = false;
    progRow.hidden = false;
    prog.value = 0;
    progTxt.textContent = 'Starting scan…';
    const c = { dead: false };
    ctlScan.dead = false;
    const my = ++scanSeq.n;
    cancelBtn.onclick = async () => {
      cancelBtn.disabled = true;
      progTxt.textContent = 'Cancelling after the symbols already in progress…';
      if (c.id) {
        try {
          await api(`/jobs/${enc(c.id)}/cancel`, {});
        } catch (error) {
          console.warn('The scan was not cancelled and finishes on its own', error);
        }
      }
    };
    try {
      const out = await runScan(
        body,
        j => {
          if (my !== scanSeq.n) return;
          const p = j.progress || { done: 0, total: 0 };
          prog.max = Math.max(1, p.total);
          prog.value = p.done;
          progTxt.textContent =
            j.status === 'queued'
              ? 'Queued behind another scan…'
              : `${p.done} of ${p.total} symbols · ${p.provider_requests || 0} downloads · ${p.cache_hits || 0} from cache`;
        },
        c
      );
      if (!out || my !== scanSeq.n || ctlScan.dead) return;
      S.scrLast = out.res;
      renderResults(out.res);
      progTxt.textContent = out.res ? `Done: ${out.res.counts.total} symbols in ${nf(out.res.duration_ms / 1000, 1)}s.` : 'Cancelled.';
    } catch (e) {
      if (my === scanSeq.n) {
        resBox.replaceChildren(errBox(e));
        progTxt.textContent = 'Scan failed.';
      }
    } finally {
      if (my === scanSeq.n) {
        scanBtn.disabled = false;
        cancelBtn.hidden = true;
      }
    }
  }
  const scanSeq = { n: 0 };
  if (S.scrLast) renderResults(S.scrLast);
  else
    resBox.replaceChildren(
      empty('No scan yet', 'Choose a universe and filters, then press Scan. With no filters every symbol that has data is listed.')
    );
};
