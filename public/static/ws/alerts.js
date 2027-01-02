/* Alerts page. */
'use strict';

/* ---------------------------------------------------------------- alerts */
// Read-only condition alerts on completed daily bars. They are evaluated only on request (Evaluate now, or automatically
// when this page opens and the last run is older than 15 minutes); there is no background loop, and nothing here can
// place or change an order.
const ALERT_TYPES = [
  ['price_above', 'Close above a price'],
  ['price_below', 'Close below a price'],
  ['price_cross_above', 'Close crosses above a price'],
  ['price_cross_below', 'Close crosses below a price'],
  ['rsi_above', 'RSI above a level'],
  ['rsi_below', 'RSI below a level'],
  ['sma_cross', 'SMA crossover'],
  ['ema_cross', 'EMA crossover'],
  ['price_cross_sma', 'Close crosses an SMA'],
  ['price_cross_ema', 'Close crosses an EMA'],
  ['bb_breakout', 'Bollinger Band breakout'],
  ['volume_vs_avg', 'Volume vs its average'],
];
const ALERT_DEFAULTS = {
  price_above: { threshold: '' },
  price_below: { threshold: '' },
  price_cross_above: { threshold: '' },
  price_cross_below: { threshold: '' },
  rsi_above: { period: 14, threshold: 70 },
  rsi_below: { period: 14, threshold: 30 },
  sma_cross: { fast: 50, slow: 200, direction: 'up' },
  ema_cross: { fast: 12, slow: 26, direction: 'up' },
  price_cross_sma: { period: 50, direction: 'up' },
  price_cross_ema: { period: 20, direction: 'up' },
  bb_breakout: { period: 20, k: 2, side: 'upper' },
  volume_vs_avg: { period: 20, multiple: 2 },
};
const ALERT_PARAM = {
  threshold: 'Price',
  period: 'Period (bars)',
  fast: 'Fast period',
  slow: 'Slow period',
  direction: 'Direction',
  k: 'Multiplier (σ)',
  side: 'Band',
  multiple: 'Multiple of the average (×)',
};
const ALERT_CHOICE = {
  up: 'Crosses above',
  down: 'Crosses below',
  upper: 'Breaks above the upper band',
  lower: 'Breaks below the lower band',
};
// Key order is the default sort order: what needs attention first.
const ALERT_STATUS = {
  triggered: ['⚑', 'Triggered', 'up'],
  invalid: ['✕', 'Invalid', 'dn'],
  insufficient_data: ['…', 'Insufficient data', 'wn'],
  active: ['●', 'Active', 'ok'],
  paused: ['❚❚', 'Paused', 'mu'],
  expired: ['⌛', 'Expired', 'mu'],
};
const alertTag = a => {
  const [g, l, k] = ALERT_STATUS[a.status] || ['?', a.status, 'mu'];
  return h('span', { class: `tag st ${k}`, title: a.problem || a.last_reason || l, text: `${g} ${l}` });
};
const fmtVals = v =>
  !v || !Object.keys(v).length
    ? '—'
    : Object.entries(v)
        .filter(([k]) => k !== 'threshold')
        .map(([k, x]) => `${k.replace(/_/g, ' ')} ${typeof x === 'number' ? (Math.abs(x) >= 1e5 ? big(x) : nf(x, 2)) : x}`)
        .join(' · ');
const tzShort = tz => (!tz ? '' : tz.split('/').pop().replace(/_/g, ' '));
async function downloadFrom(path, fallbackName) {
  // same-origin GET -> in-memory blob -> save dialog (no server-side file)
  const apiBase = (window.__API_BASE__ || '').replace(/\/$/, '');
  const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
  const tid = ctrl ? setTimeout(() => ctrl.abort(), API_SLOW_TIMEOUT_MS) : null;
  let r;
  try {
    r = await fetch(apiBase + '/api/v2' + path, Object.assign({ credentials: 'include' }, ctrl ? { signal: ctrl.signal } : {}));
  } catch (err) {
    throw new Error(
      err && err.name === 'AbortError' ? 'Download timed out. Please try again.' : 'Network error: the server is unreachable.'
    );
  } finally {
    if (tid) clearTimeout(tid);
  }
  if (!r.ok) {
    let j = null;
    try {
      j = await r.json();
    } catch {
      /* not JSON */
    }
    const e = new Error((j && j.message) || `Download failed (${r.status})`);
    e.status = r.status;
    throw e;
  }
  const blob = await r.blob(),
    m = /filename="([^"]+)"/.exec(r.headers.get('Content-Disposition') || '');
  const a = h('a', { href: URL.createObjectURL(blob), download: (m && m[1]) || fallbackName, hidden: true });
  document.body.append(a);
  a.click();
  setTimeout(() => {
    URL.revokeObjectURL(a.href);
    a.remove();
  }, 2000);
  return r.headers.get('X-Backup-Warning') || '';
}
async function pollJob(id, onProgress, ctl) {
  for (;;) {
    let j;
    try {
      j = await api(`/jobs/${enc(id)}`);
    } catch (er) {
      if (er && er.status === 404) {
        const le = new Error('Job was lost (server restarted or expired) — run it again.');
        le.status = 404;
        throw le;
      }
      throw er;
    }
    if (onProgress) onProgress(j);
    if (['done', 'failed', 'cancelled', 'timeout'].includes(j.status)) return j;
    await sleep(600);
    if (ctl && ctl.dead) return null;
  }
}
function storageNote(d) {
  if (!d || d.durable !== false) return '';
  return note(
    'warn',
    h('b', { text: 'Storage on this server is not persistent. ' }),
    d.note,
    ' ',
    h('a', { href: '#/settings', text: 'Download a backup in Settings' }),
    '.'
  );
}

VIEWS.alerts = async root => {
  root.append(
    h('h1', { text: 'Alerts' }),
    h('p', {
      class: 'sub',
      text: 'Condition alerts on completed daily bars for any symbol. An alert only records a trigger here — it never places, changes or cancels an order. Alerts are evaluated when you press Evaluate now, and automatically when this page opens if the last run is more than 15 minutes old; nothing runs in the background.',
    })
  );
  const top = h('div', { class: 'c12 minw0' }, loading('Loading alerts…'));
  root.append(bento(top));
  let data;
  const reload = async () => {
    data = await api('/alerts?history=100');
    return data;
  };
  try {
    await reload();
  } catch (e) {
    top.replaceChildren(
      e && e.code === 'state_unreadable' ? recoverBox(e, () => render(), '/alerts/recover', 'alerts') : errBox(e, () => render())
    );
    return;
  }
  if (cur() !== 'alerts') return;
  const C = data.catalog.conditions,
    L = data.limits;
  const msg = msgLine(),
    runMsg = msgLine(),
    formBox = h('div', {}),
    listBox = h('div', {}),
    histBox = h('div', {}),
    runBox = h('div', { class: 'al-run' });
  const pend = store.get('ws.alert.prefill', null);
  store.set('ws.alert.prefill', null);
  const F = {
    editing: null,
    symbol: pend && typeof pend.symbol === 'string' ? pend.symbol.slice(0, 24) : S.symbol || '',
    type: 'price_above',
    params: { ...ALERT_DEFAULTS.price_above },
    frequency: 'once',
    note: '',
    expires_at: '',
  };

  // ---- create / edit form
  function renderForm() {
    const spec = C[F.type].params,
      isRsi = F.type.startsWith('rsi');
    const sym = h('input', {
      class: 'inp',
      id: 'al-sym',
      maxlength: '24',
      placeholder: 'e.g. AAPL, NSE:TCS',
      autocomplete: 'off',
      spellcheck: 'false',
      value: F.symbol,
      disabled: !!F.editing,
    });
    sym.addEventListener('input', () => {
      F.symbol = sym.value;
    });
    const typeSel = h(
      'select',
      { class: 'sel', id: 'al-type' },
      ALERT_TYPES.map(([v, l]) => h('option', { value: v, text: l }))
    );
    typeSel.value = F.type;
    typeSel.addEventListener('change', () => {
      F.type = typeSel.value;
      F.params = { ...ALERT_DEFAULTS[F.type] };
      renderForm();
      $('#al-type') && $('#al-type').focus();
    });
    const params = Object.entries(spec).map(([p, b]) => {
      const id = 'al-p-' + p,
        label = p === 'threshold' && isRsi ? 'RSI level' : ALERT_PARAM[p];
      let el;
      if (typeof b[0] === 'string') {
        el = h(
          'select',
          { class: 'sel', id },
          b.map(v => h('option', { value: v, text: ALERT_CHOICE[v] || v }))
        );
        el.value = String(F.params[p] ?? b[0]);
        el.addEventListener('change', () => {
          F.params[p] = el.value;
        });
      } else {
        el = h('input', {
          class: 'inp',
          id,
          type: 'number',
          inputmode: 'decimal',
          step: ['period', 'fast', 'slow'].includes(p) ? '1' : 'any',
          min: String(b[0]),
          max: String(b[1]),
          value: String(F.params[p] ?? ''),
          placeholder: p === 'threshold' && !isRsi ? 'e.g. 150' : '',
        });
        el.addEventListener('input', () => {
          F.params[p] = el.value;
        });
      }
      return h('div', { class: 'fld' }, h('label', { for: id, text: label }), el);
    });
    const freq = h(
      'select',
      { class: 'sel', id: 'al-freq' },
      h('option', { value: 'once', text: 'Once, then wait to be re-armed' }),
      h('option', { value: 'repeat', text: 'Every new occurrence (max once per daily bar)' })
    );
    freq.value = F.frequency;
    freq.addEventListener('change', () => {
      F.frequency = freq.value;
    });
    const noteIn = h('input', {
      class: 'inp',
      id: 'al-note',
      maxlength: String(L.note_max_length),
      placeholder: 'Optional note',
      value: F.note,
      autocomplete: 'off',
    });
    noteIn.addEventListener('input', () => {
      F.note = noteIn.value;
    });
    const exp = h('input', { class: 'inp', id: 'al-exp', type: 'date', value: F.expires_at });
    exp.addEventListener('change', () => {
      F.expires_at = exp.value;
    });
    const fld = (id, label, el, hint, wide) =>
      h(
        'div',
        { class: 'fld' + (wide ? ' al-fld-wide' : '') },
        h('label', { for: id, text: label }),
        el,
        hint ? h('span', { class: 'dim scr-hint', text: hint }) : ''
      );
    const submit = h('button', { class: 'btn pri', type: 'submit', text: F.editing ? 'Save changes' : 'Create alert' });
    const cancel = F.editing
      ? h('button', {
          class: 'btn',
          type: 'button',
          text: 'Cancel edit',
          onclick: () => {
            Object.assign(F, { editing: null, symbol: S.symbol || '', note: '', expires_at: '' });
            msg.clear();
            renderForm();
          },
        })
      : '';
    formBox.replaceChildren(
      h(
        'form',
        {
          class: 'al-form',
          'aria-label': F.editing ? 'Edit alert' : 'New alert',
          onsubmit: e => {
            e.preventDefault();
            saveAlert();
          },
        },
        h(
          'div',
          { class: 'al-grid' },
          fld('al-sym', 'Symbol', sym, F.editing ? 'The symbol of an existing alert cannot change.' : ''),
          fld('al-type', 'Condition', typeSel),
          ...params,
          fld('al-freq', 'Trigger', freq, null, true),
          fld('al-note', 'Note', noteIn, null, true),
          fld('al-exp', 'Expires on (optional)', exp, 'Within one year.')
        ),
        h('div', { class: 'row', style: 'margin-top:10px' }, submit, cancel),
        msg
      )
    );
  }
  function condFromForm() {
    // same bounds as the server; the server validates again
    const spec = C[F.type].params,
      cond = { type: F.type },
      errs = [];
    for (const [p, b] of Object.entries(spec)) {
      const v = F.params[p];
      if (typeof b[0] === 'string') {
        if (!b.includes(v)) errs.push(`Choose a ${ALERT_PARAM[p].toLowerCase()}.`);
        cond[p] = v;
        continue;
      }
      const x = Number(v),
        label = p === 'threshold' && F.type.startsWith('rsi') ? 'RSI level' : ALERT_PARAM[p];
      if (v === '' || v == null || !isFinite(x)) {
        errs.push(`${label} must be a number.`);
        continue;
      }
      if (['period', 'fast', 'slow'].includes(p) && !Number.isInteger(x)) {
        errs.push(`${label} must be a whole number.`);
        continue;
      }
      if (x < b[0] || x > b[1] || (p === 'threshold' && F.type.startsWith('price') && x <= 0)) {
        errs.push(`${label} must be between ${b[0]} and ${b[1]}${p === 'threshold' && F.type.startsWith('price') ? ' and above 0' : ''}.`);
        continue;
      }
      cond[p] = x;
    }
    if (cond.fast != null && cond.slow != null && cond.fast >= cond.slow)
      errs.push('The fast period must be shorter than the slow period.');
    return { cond, errs };
  }
  async function saveAlert() {
    const { cond, errs } = condFromForm();
    if (!F.editing && !F.symbol.trim()) errs.unshift('Enter a symbol.');
    if (errs.length) {
      msg.err(errs.join(' '));
      return;
    }
    try {
      if (F.editing) {
        const a = await api(
          `/alerts/${enc(F.editing.id)}`,
          { condition: cond, frequency: F.frequency, note: F.note, expires_at: F.expires_at || null, revision: F.editing.revision },
          'PUT'
        );
        msg.ok(`Saved: ${a.symbol} · ${a.description}.`);
      } else {
        const a = await api('/alerts', {
          symbol: F.symbol.trim(),
          condition: cond,
          frequency: F.frequency,
          note: F.note,
          expires_at: F.expires_at || null,
        });
        msg.ok(`Created: ${a.symbol} · ${a.description}. It is checked on the next evaluation.`);
      }
      Object.assign(F, { editing: null, symbol: S.symbol || '', note: '', expires_at: '' });
      await reload();
      renderForm();
      renderList();
      renderHist();
    } catch (x) {
      msg.err(x.message);
      if (x.code === 'stale_revision') {
        await reload();
        renderList();
      }
    }
  }
  function editAlert(a) {
    Object.assign(F, {
      editing: a,
      symbol: a.symbol,
      type: a.condition.type,
      params: { ...a.condition },
      frequency: a.frequency,
      note: a.note,
      expires_at: a.expires_at || '',
    });
    delete F.params.type;
    msg.clear();
    renderForm();
    const t = $('#al-type');
    if (t) {
      t.scrollIntoView({ block: 'center' });
      t.focus();
    }
  }

  // ---- list
  const act = async (fn, okText) => {
    try {
      await fn();
      runMsg.ok(okText);
      await reload();
      renderList();
      renderHist();
    } catch (x) {
      runMsg.err(x.message);
      if (x.status === 409) {
        await reload();
        renderList();
      }
    }
  };
  function actions(a) {
    const box = h('div', { class: 'btn-group al-acts' });
    const del = h('button', {
      class: 'btn sm',
      type: 'button',
      text: 'Delete…',
      'aria-label': `Delete alert ${a.symbol} ${a.description}`,
    });
    del.addEventListener('click', () => {
      box.replaceChildren(
        h('span', { class: 'dim', text: 'Delete? ' }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Yes, delete',
          onclick: () =>
            act(
              () => api(`/alerts/${enc(a.id)}?revision=${a.revision}`, undefined, 'DELETE'),
              `Deleted the ${a.symbol} alert. Its past triggers stay in the history.`
            ),
        }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Keep',
          onclick: () => {
            box.replaceWith(actions(a));
          },
        })
      );
      box.querySelector('button').focus();
    });
    box.append(
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Edit',
        'aria-label': `Edit alert ${a.symbol} ${a.description}`,
        onclick: () => editAlert(a),
      }),
      h('button', {
        class: 'btn sm',
        type: 'button',
        text: a.enabled ? 'Pause' : 'Resume',
        'aria-label': `${a.enabled ? 'Pause' : 'Resume'} alert ${a.symbol} ${a.description}`,
        onclick: () =>
          act(() => api(`/alerts/${enc(a.id)}`, { enabled: !a.enabled, revision: a.revision }, 'PUT'), a.enabled ? 'Paused.' : 'Resumed.'),
      }),
      a.fired
        ? h('button', {
            class: 'btn sm',
            type: 'button',
            text: 'Re-arm',
            'aria-label': `Re-arm alert ${a.symbol} ${a.description}`,
            onclick: () =>
              act(
                () => api(`/alerts/${enc(a.id)}/rearm`, { revision: a.revision }),
                'Re-armed: it will be checked again on the next evaluation.'
              ),
          })
        : '',
      del
    );
    return box;
  }
  function renderList() {
    const rows = data.alerts;
    const lr = data.last_run;
    runBox.replaceChildren(
      h(
        'span',
        {
          class: 'badge b-historical',
          title: 'Alerts use completed daily bars from the history provider; never live or intraday prices',
        },
        '▤ Historical · completed daily bars'
      ),
      ' ',
      lr
        ? h('span', {
            class: 'dim',
            text: `Last evaluated ${tsLocal(lr.at)} · ${lr.alerts} alert${lr.alerts === 1 ? '' : 's'} on ${lr.symbols} symbol${
              lr.symbols === 1 ? '' : 's'
            } · ${lr.triggered} triggered · ${lr.provider_requests} download${lr.provider_requests === 1 ? '' : 's'}, ${
              lr.cache_hits
            } from cache${lr.status !== 'complete' ? ` · ${lr.status}` : ''}${
              lr.changed_meanwhile ? ` · ${lr.changed_meanwhile} edited during the run (not applied)` : ''
            }`,
          })
        : h('span', { class: 'dim', text: 'Not evaluated yet.' })
    );
    if (!rows.length) {
      listBox.replaceChildren(empty('No alerts yet', 'Create one above, or use Alert… on a row in Watchlists.'));
      return;
    }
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
        k: 'cond',
        h: 'Condition',
        get: r => r.description,
        f: r =>
          h(
            'div',
            { class: 'al-cond' },
            h('span', { text: r.description }),
            h('span', {
              class: 'dim',
              text:
                (r.frequency === 'once' ? 'Once' : 'Repeat') +
                (r.expires_at ? ` · expires ${r.expires_at}` : '') +
                (r.note ? ` · ${r.note}` : ''),
            }),
            r.problem ? h('span', { class: 'dn', text: r.problem }) : ''
          ),
      },
      { k: 'status', h: 'Status', get: r => Object.keys(ALERT_STATUS).indexOf(r.status), f: r => alertTag(r) },
      {
        k: 'val',
        h: 'Last value',
        f: r =>
          r.last_result && r.last_result !== 'ok' && r.last_result !== 'insufficient_data'
            ? h('span', { class: 'dn', title: r.last_reason || '', text: r.last_result.replace(/_/g, ' ') })
            : h('span', { title: r.last_reason || '', text: fmtVals(r.last_values) }),
      },
      {
        k: 'bar',
        h: 'Data bar',
        get: r => r.last_data_bar,
        f: r =>
          r.last_data_bar
            ? h('span', {
                title: `Completed daily bar, exchange-local date (${r.timezone})`,
                text: `${r.last_data_bar} · ${tzShort(r.timezone)}`,
              })
            : '—',
      },
      {
        k: 'evald',
        h: 'Last evaluated',
        get: r => r.last_evaluated_at,
        f: r =>
          r.last_evaluated_at
            ? h('span', { title: tsLocal(r.last_evaluated_at), text: tsShort(r.last_evaluated_at) })
            : h('span', { class: 'dim', title: r.last_reason || '', text: r.last_reason ? 'not checked' : 'not yet' }),
      },
      {
        k: 'trig',
        h: 'Last triggered',
        get: r => r.last_triggered_at,
        f: r =>
          r.last_triggered_at
            ? h('span', {
                title: `Bar ${r.last_triggered_bar}; triggered ${r.trigger_count} time${r.trigger_count === 1 ? '' : 's'}`,
                text: `${r.last_triggered_bar} (${r.trigger_count}×)`,
              })
            : '—',
      },
      { k: 'act', h: '', f: r => actions(r) },
    ];
    listBox.replaceChildren(
      sortTable(cols, rows, { label: 'Alerts', page: 25, state: S.alSort || (S.alSort = { k: 'status', desc: false, page: 0 }) })
    );
  }
  function renderHist() {
    const rows = data.history.map(x => ({ ...x, symbol: x.symbol }));
    const clear = h('button', { class: 'btn sm', type: 'button', text: 'Clear history…', disabled: !rows.length });
    const bar = h('div', { class: 'row al-histbar' }, clear);
    clear.addEventListener('click', () => {
      bar.replaceChildren(
        h('span', { class: 'dim', text: `Delete all ${rows.length} history entries? This cannot be undone. ` }),
        h('button', {
          class: 'btn sm',
          type: 'button',
          text: 'Yes, clear',
          onclick: () => act(() => api('/alerts/history', undefined, 'DELETE'), 'History cleared.'),
        }),
        h('button', { class: 'btn sm', type: 'button', text: 'Keep', onclick: () => renderHist() })
      );
      bar.querySelector('button').focus();
    });
    if (!rows.length) {
      histBox.replaceChildren(bar, empty('No triggers yet', 'When an alert triggers it is recorded here with the bar it describes.'));
      return;
    }
    const cols = [
      { k: 'at', h: 'Triggered', get: r => r.triggered_at, f: r => tsLocal(r.triggered_at) },
      { k: 'bar', h: 'Daily bar', get: r => r.bar, f: r => `${r.bar} · ${tzShort(r.timezone)}` },
      { k: 'symbol', h: 'Symbol', row: 1, get: r => r.symbol, f: r => r.symbol },
      { k: 'desc', h: 'Condition', get: r => r.description, f: r => r.description },
      { k: 'vals', h: 'Values', f: r => fmtVals(r.values) },
    ];
    histBox.replaceChildren(bar, sortTable(cols, rows, { label: 'Alert history', page: 25, state: { k: 'at', desc: true, page: 0 } }));
  }

  // ---- evaluation
  const evalBtn = h('button', { class: 'btn pri', type: 'button', text: 'Evaluate now' }),
    prog = h('progress', { max: '1', value: '0', class: 'scr-prog', hidden: true, 'aria-label': 'Evaluation progress' });
  const ctl = { dead: false };
  window.addEventListener(
    'hashchange',
    () => {
      ctl.dead = true;
    },
    { once: true }
  );
  async function evaluate(auto) {
    evalBtn.disabled = true;
    prog.hidden = false;
    prog.value = 0;
    runMsg.clear();
    try {
      const j0 = await api('/alerts/evaluate', {});
      const j = await pollJob(
        j0.id,
        x => {
          const p = x.progress || {};
          prog.max = Math.max(1, p.total || 1);
          prog.value = p.done || 0;
          runMsg.className = 'wl-msg';
          runMsg.textContent =
            x.status === 'queued'
              ? 'Queued behind a screener scan…'
              : `Checking ${p.done || 0} of ${p.total || 0} symbols · ${p.provider_requests || 0} downloads · ${
                  p.cache_hits || 0
                } from cache`;
        },
        ctl
      );
      if (!j || ctl.dead) return;
      if (j.status === 'failed' || j.status === 'timeout') throw new Error(j.error || 'The evaluation did not finish.');
      await reload();
      renderList();
      renderHist();
      const lr = data.last_run;
      if (lr)
        runMsg.ok(
          `${auto ? 'Evaluated automatically' : 'Evaluated'}: ${lr.triggered} triggered${
            lr.skipped ? `, ${lr.skipped} not checked (limits)` : ''
          }${lr.errors ? `, ${lr.errors} with data errors` : ''}.`
        );
    } catch (x) {
      if (!ctl.dead) runMsg.err(x.message);
    } finally {
      if (!ctl.dead) {
        evalBtn.disabled = false;
        prog.hidden = true;
      }
    }
  }
  evalBtn.addEventListener('click', () => evaluate(false));

  top.replaceChildren(
    storageNote(data.durability),
    panel(
      F.editing ? 'Edit alert' : 'New alert',
      formBox,
      `Up to ${L.max_alerts} alerts, ${L.max_per_symbol} per symbol. A duplicate (same symbol and condition) is refused.`
    ),
    panel(
      'Your alerts',
      [h('div', { class: 'row al-toolbar' }, evalBtn, prog, runBox), runMsg, listBox],
      'Rules: each alert is checked on completed daily bars only (a bar still trading is ignored); every new bar since its last check is examined, up to 10. It triggers at most once per bar. “Above/below” alerts trigger when the condition becomes true and re-arm only after it has been false on a later bar; crossings and breakouts trigger on the bar they happen. “Once” alerts stop after their first trigger until you re-arm them.',
      null,
      'minw0'
    ),
    panel(
      'Trigger history',
      histBox,
      `The latest ${L.history_max} triggers are kept. Times are your local time; daily bars are exchange-local dates.`,
      null,
      'minw0'
    )
  );
  renderForm();
  renderList();
  renderHist();
  if (pend && pend.symbol) {
    const t = $('#al-type');
    if (t) t.focus();
  }
  const evaluable = data.alerts.some(
    a => ['active', 'insufficient_data'].includes(a.status) || (a.status === 'triggered' && a.frequency === 'repeat')
  );
  const stale = !data.last_run || Date.now() - new Date(data.last_run.at).getTime() > 15 * 60 * 1000;
  if (evaluable && stale && (!S.alAutoAt || Date.now() - S.alAutoAt > 15 * 60 * 1000)) {
    S.alAutoAt = Date.now();
    evaluate(true);
  }
};
