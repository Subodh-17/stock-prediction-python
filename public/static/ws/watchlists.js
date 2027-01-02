/* Watchlists page. */
'use strict';

/* ---- Watchlists view */
VIEWS.watchlists = async root => {
  root.append(
    h('h1', { text: 'Watchlists' }),
    h('p', {
      class: 'sub',
      text: 'Your saved lists of instruments, kept on this server. Prices carry their own freshness badge (quote provider); RSI and trend come from completed daily bars and say which bar they describe.',
    })
  );
  const listBody = h('div', {}),
    detail = h('div', {});
  root.append(
    bento(
      panel('Your watchlists', listBody, 'Up to 20 lists of 50 symbols. Names must be unique.', null, 'c12 minw0'),
      h('div', { class: 'c12 minw0' }, detail)
    )
  );
  let d;
  listBody.replaceChildren(loading('Loading watchlists…'));
  try {
    d = await wlLoad();
  } catch (e) {
    listBody.replaceChildren(wlErr(e, () => render()));
    detail.replaceChildren();
    return;
  }
  if (cur() !== 'watchlists') return;
  let sel = wlById(store.get('ws.wl.sel', '')) ? store.get('ws.wl.sel', '') : d.default_id;
  const seq = { n: 0 };
  const newIn = h('input', {
      class: 'inp',
      id: 'wl-new',
      maxlength: String(d.limits.name_max_length),
      placeholder: 'e.g. Swing ideas',
      autocomplete: 'off',
    }),
    newMsg = msgLine();
  const newForm = h(
    'form',
    {
      class: 'row',
      onsubmit: async e => {
        e.preventDefault();
        const name = newIn.value.trim();
        if (!name) {
          newMsg.err('Enter a name.');
          return;
        }
        try {
          const w = await api('/watchlists', { name });
          newIn.value = '';
          sel = w.id;
          store.set('ws.wl.sel', sel);
          await wlLoad();
          drawList();
          drawDetail();
          newMsg.ok(`Created “${w.name}”.`);
        } catch (x) {
          newMsg.err(x.message);
        }
      },
    },
    h('div', { class: 'fld', style: 'flex:1 1 160px' }, h('label', { for: 'wl-new', text: 'New watchlist' }), newIn),
    h('button', { class: 'btn', type: 'submit', text: 'Create' })
  );
  function drawList() {
    const items = WL.data.watchlists.map(w =>
      h(
        'li',
        {},
        h(
          'button',
          {
            type: 'button',
            class: 'wl-item' + (w.id === sel ? ' act' : ''),
            'aria-current': w.id === sel ? 'true' : 'false',
            'data-id': w.id,
            onclick: () => {
              sel = w.id;
              store.set('ws.wl.sel', sel);
              drawList();
              drawDetail();
            },
          },
          h('span', { class: 'wl-name', text: w.name }),
          w.is_default ? h('span', { class: 'tag ok', text: 'DEFAULT' }) : '',
          h('span', { class: 'dim num', text: String(w.count) })
        )
      )
    );
    listBody.replaceChildren(
      storageNote(WL.data.durability),
      h(
        'div',
        { class: 'wl-top' },
        h('ul', { class: 'wl-list', 'aria-label': 'Watchlists' }, items),
        h('div', { class: 'wl-new' }, newForm, newMsg)
      ),
      legacyNote(WL.data.default_id, () => render())
    );
  }
  async function drawDetail(keepMsg) {
    const w = wlById(sel);
    if (!w) {
      sel = WL.data.default_id;
      return drawDetail();
    }
    const my = ++seq.n,
      msg = keepMsg || msgLine();
    const addIn = h('input', {
      class: 'inp',
      id: 'wl-add',
      maxlength: String(WL.data.limits.symbol_max_length),
      placeholder: 'e.g. NSE:TCS, AAPL, VOD.L',
      autocomplete: 'off',
      spellcheck: 'false',
    });
    const refreshAll = async m => {
      await wlLoad();
      if (my === seq.n) {
        drawList();
        drawDetail(m);
      }
    };
    const addForm = h(
      'form',
      {
        class: 'row',
        onsubmit: async e => {
          e.preventDefault();
          const v = addIn.value.trim();
          if (!v) {
            msg.err('Enter a symbol.');
            return;
          }
          try {
            const r = await wlAdd(w.id, v);
            msg.ok(`Added ${r.added}.`);
            addIn.value = '';
            msg.refocus = true;
            refreshAll(msg);
          } catch (x) {
            msg.err(x.message);
            addIn.focus();
          }
        },
      },
      h('div', { class: 'fld', style: 'flex:1 1 200px' }, h('label', { for: 'wl-add', text: `Add a symbol to “${w.name}”` }), addIn),
      h('button', { class: 'btn pri', type: 'submit', text: 'Add' })
    );
    // rename / default / delete
    const renameIn = h('input', {
      class: 'inp',
      id: 'wl-rename',
      value: w.name,
      maxlength: String(WL.data.limits.name_max_length),
      autocomplete: 'off',
    });
    const renameForm = h(
      'form',
      {
        class: 'row',
        hidden: true,
        onsubmit: async e => {
          e.preventDefault();
          try {
            await api(`/watchlists/${enc(w.id)}`, { name: renameIn.value, revision: w.revision }, 'PUT');
            msg.ok('Renamed.');
            refreshAll(msg);
          } catch (x) {
            msg.err(x.message);
            if (x.status === 409 && x.code === 'stale_revision') refreshAll(msg);
          }
        },
      },
      h('div', { class: 'fld', style: 'flex:1 1 180px' }, h('label', { for: 'wl-rename', text: 'New name' }), renameIn),
      h('button', { class: 'btn', type: 'submit', text: 'Save name' }),
      h('button', {
        class: 'btn',
        type: 'button',
        text: 'Cancel',
        onclick: () => {
          renameForm.hidden = true;
        },
      })
    );
    const delBtn = h('button', {
      class: 'btn sm',
      type: 'button',
      text: 'Delete…',
      disabled: WL.data.watchlists.length === 1,
      title: WL.data.watchlists.length === 1 ? 'The last watchlist cannot be deleted' : 'Delete this watchlist',
    });
    const confirmRow = h(
      'div',
      { class: 'note warn', hidden: true },
      h('b', { text: `Delete “${w.name}” and its ${w.count} symbol${w.count === 1 ? '' : 's'}? ` }),
      'This cannot be undone.',
      h(
        'div',
        { class: 'row', style: 'margin-top:6px' },
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Yes, delete',
          onclick: async () => {
            try {
              const r = await api(`/watchlists/${enc(w.id)}?revision=${w.revision}`, undefined, 'DELETE');
              sel = r.default_id;
              store.set('ws.wl.sel', sel);
              const m = msgLine();
              m.ok(`Deleted “${w.name}”.`);
              refreshAll(m);
            } catch (x) {
              msg.err(x.message);
              confirmRow.hidden = true;
              if (x.status === 409) refreshAll(msg);
            }
          },
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Keep it',
          onclick: () => {
            confirmRow.hidden = true;
            delBtn.focus();
          },
        })
      )
    );
    delBtn.addEventListener('click', () => {
      confirmRow.hidden = false;
      confirmRow.querySelector('button').focus();
    });
    const actions = h(
      'div',
      { class: 'row', role: 'group', 'aria-label': 'Watchlist actions' },
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Rename',
        onclick: () => {
          renameForm.hidden = false;
          renameIn.focus();
          renameIn.select();
        },
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: w.is_default ? 'Default ✓' : 'Make default',
        disabled: w.is_default,
        title: 'The default list is the one shown on Market Overview',
        onclick: async () => {
          try {
            await api(`/watchlists/${enc(w.id)}/default`, {});
            msg.ok(`“${w.name}” is now the default list.`);
            refreshAll(msg);
          } catch (x) {
            msg.err(x.message);
          }
        },
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Screen this list',
        disabled: !w.count,
        onclick: () => {
          store.set('ws.scr.pending', { universe: 'watchlist', watchlist_id: w.id });
          go('screener');
        },
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Refresh',
        title: 'Reload quotes and recompute daily technicals',
        onclick: () => {
          msg.clear();
          msg.force = true;
          drawDetail(msg);
          msg.force = false;
        },
      }),
      delBtn
    );
    const tableBox = h('div', {});
    if (keepMsg && keepMsg.refocus) {
      keepMsg.refocus = false;
      setTimeout(() => addIn.focus(), 0);
    } // keep typing symbols
    detail.replaceChildren(
      panel(
        w.name,
        [
          h('div', { class: 'row wl-head' }, actions),
          renameForm,
          confirmRow,
          addForm,
          msg,
          h('div', { style: 'margin-top:10px' }, tableBox),
        ],
        'Last, change, volume and freshness come from the quote provider. RSI 14, trend (close vs SMA 50 vs SMA 200) and distance from SMA 50 are computed from completed daily bars (historical) and state the bar they describe.',
        h('span', { class: 'dim', text: `${w.count} / ${WL.data.limits.max_symbols} symbols · updated ${tsLocal(w.updated_at)}` })
      )
    );
    if (!w.symbols.length) {
      const quicks = ['AAPL', 'MSFT', 'NVDA', 'NSE:TCS', 'NSE:RELIANCE'];
      tableBox.replaceChildren(
        empty(
          'This watchlist is empty',
          'Add a symbol above, or start with one of these:',
          h(
            'div',
            { class: 'row', style: 'justify-content:center;gap:6px' },
            quicks.map(s =>
              h('button', {
                class: 'pill',
                type: 'button',
                text: '+ ' + s,
                onclick: async () => {
                  try {
                    await wlAdd(w.id, s);
                    msg.ok(`Added ${s}.`);
                    refreshAll(msg);
                  } catch (x) {
                    msg.err(x.message);
                  }
                },
              })
            )
          )
        )
      );
      return;
    }
    tableBox.replaceChildren(loading(`Loading quotes and daily technicals for ${w.count} symbols…`));
    // Research status comes from your saved notes/theses (local store, no provider calls); fundamentals only if cached.
    const [quotes, tech, rsum] = await Promise.all([
      quotesFor(w.symbols),
      techFor(w.symbols, !!keepMsg && keepMsg.force),
      api(`/research/summary?symbols=${enc(w.symbols.join(','))}`).catch(e => ({ error: e, symbols: {} })),
    ]);
    if (my !== seq.n || cur() !== 'watchlists') return;
    const techBy = tech.rows;
    const rows = w.symbols.map(s => ({ symbol: s, q: quotes[s] || {}, t: techBy[s] || null, r: rsum.symbols[s] || null }));
    const qChg = q => (q.price != null && q.prev_close ? (q.price / q.prev_close - 1) * 100 : null);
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
      { k: 'last', h: 'Last', num: 1, get: r => r.q.price, f: r => (r.q.price == null ? '—' : money(r.q.price, r.q.currency)) },
      { k: 'chg', h: 'Chg %', num: 1, get: r => qChg(r.q), f: r => signed(qChg(r.q)) },
      { k: 'vol', h: 'Volume', num: 1, get: r => r.q.volume, f: r => big(r.q.volume) },
      { k: 'fresh', h: 'Freshness', f: r => (r.q.freshness ? badge(r.q) : '—') },
      {
        k: 'rsi',
        h: 'RSI 14 (daily)',
        num: 1,
        get: r => r.t && r.t.metrics && r.t.metrics.rsi,
        f: r =>
          r.t && r.t.metrics && r.t.metrics.rsi != null
            ? nf(r.t.metrics.rsi, 1)
            : h('span', {
                class: 'dim',
                title: r.t && r.t.bars_available ? `Needs at least 15 completed daily bars (has ${r.t.bars_available})` : 'No daily bars',
                text: '—',
              }),
      },
      {
        k: 'trend',
        h: 'Trend (daily)',
        get: r => r.t && r.t.metrics && r.t.metrics.trend,
        f: r => trendEl(r.t && r.t.metrics && r.t.metrics.trend),
      },
      { k: 'sma', h: 'vs SMA 50', num: 1, get: r => vsSma(r.t && r.t.metrics), f: r => signed(vsSma(r.t && r.t.metrics)) },
      {
        k: 'bar',
        h: 'Daily bar',
        get: r => r.t && r.t.evaluated_bar,
        f: r =>
          r.t && r.t.evaluated_bar
            ? r.t.evaluated_bar
            : r.t
            ? statusTag(r.t)
            : tech.error
            ? h('span', { class: 'dn', title: tech.error.message, text: 'unavailable' })
            : '—',
      },
      {
        k: 'research',
        h: 'Research',
        get: r => r.r && r.r.last_activity,
        title: 'Sort by most recent research activity',
        f: r => researchCell(r),
      },
      {
        k: 'src',
        h: 'Source',
        f: r =>
          h('span', {
            class: r.q.error ? 'dn' : 'dim',
            title: r.q.error || (r.q.selection_trail ? r.q.selection_trail.map(t => `${t.provider}: ${t.outcome}`).join('; ') : ''),
            text: r.q.error ? 'quote unavailable' : (r.q.provider || '—') + (r.q.from_cache ? ' (cached)' : ''),
          }),
      },
      {
        k: 'rm',
        h: '',
        f: r =>
          h(
            'div',
            { class: 'btn-group' },
            h('button', {
              class: 'btn sm',
              type: 'button',
              'aria-label': `Create an alert for ${r.symbol}`,
              title: 'Create a condition alert for this symbol',
              text: 'Alert…',
              onclick: () => {
                store.set('ws.alert.prefill', { symbol: r.symbol });
                go('alerts');
              },
            }),
            h('button', {
              class: 'btn sm',
              type: 'button',
              'aria-label': `Remove ${r.symbol} from ${w.name}`,
              text: 'Remove',
              onclick: async e => {
                e.target.disabled = true;
                try {
                  await wlRemove(w.id, r.symbol);
                  msg.ok(`Removed ${r.symbol}.`);
                  refreshAll(msg);
                } catch (x) {
                  msg.err(x.message);
                  e.target.disabled = false;
                }
              },
            })
          ),
      },
    ];
    tableBox.replaceChildren(
      sortTable(cols, rows, {
        label: `Symbols in ${w.name}`,
        page: 25,
        state: S.wlSort || (S.wlSort = { k: null, desc: false, page: 0 }),
      }),
      rsum.error ? note('warn', h('b', { text: 'Research status unavailable. ' }), rsum.error.message) : '',
      tech.error ? note('warn', h('b', { text: 'Daily technicals unavailable. ' }), tech.error.message) : '',
      tech.notes.length ? note('warn', h('b', { text: 'Some technicals were not computed. ' }), ...tech.notes) : ''
    );
  }
  drawList();
  drawDetail();
};
