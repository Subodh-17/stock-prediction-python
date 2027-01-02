/* Watchlist data, technical columns and the sortable table. */
'use strict';

/* ---------------------------------------------------------------- watchlists & screener */
// Watchlists live on the server (/api/v2/watchlists, one local file). Edits that could overwrite another tab's change
// send the revision they were based on (409 = changed elsewhere). Screener and watchlist technicals come from completed
// DAILY bars (historical); prices with a freshness badge come from /quotes. Nothing here is presented as real-time.
const WL = { data: null };
async function wlLoad() {
  WL.data = await api('/watchlists');
  updateTopPills();
  return WL.data;
}
const wlById = id => WL.data && WL.data.watchlists.find(w => w.id === id);
const wlDefault = () => WL.data && wlById(WL.data.default_id);
const enc = encodeURIComponent;
const wlAdd = (id, sym) => api(`/watchlists/${enc(id)}/symbols`, { symbol: sym });
const wlRemove = (id, sym) => api(`/watchlists/${enc(id)}/symbols/${enc(sym)}`, undefined, 'DELETE');
const sleep = ms => new Promise(r => setTimeout(r, ms));
const legacyWatch = () => {
  const w = watch();
  return Array.isArray(w) && !store.get('ws.watch.imported', false) ? w.filter(s => typeof s === 'string' && s.trim()).slice(0, 50) : [];
};
function msgLine() {
  // one polite status line per form; errors are announced, never colour-only
  const el = h('div', { class: 'wl-msg', role: 'status', 'aria-live': 'polite' });
  el.ok = t => {
    el.className = 'wl-msg ok';
    el.textContent = '✓ ' + t;
  };
  el.err = t => {
    el.className = 'wl-msg err';
    el.textContent = '✕ ' + t;
  };
  el.clear = () => {
    el.className = 'wl-msg';
    el.textContent = '';
  };
  return el;
}
function recoverBox(e, after, path, what) {
  // path/what: the store's recover route and plural name (default: watchlists)
  path = path || '/watchlists/recover';
  what = what || 'watchlists';
  const btn = h('button', { class: 'btn', type: 'button', text: `Recover ${what}` }),
    out = msgLine();
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try {
      const r = await api(path, {});
      if (path === '/watchlists/recover') WL.data = r;
      out.ok(
        r.recovered_from === 'backup'
          ? `Restored the last good copy. The unreadable file was kept as ${r.preserved_as}.`
          : `Started ${what === 'watchlists' ? 'a fresh Default list' : 'with no saved ' + what}. The unreadable file was kept as ${
              r.preserved_as
            }.`
      );
      if (after) setTimeout(after, 600);
    } catch (x) {
      out.err(x.message);
      btn.disabled = false;
    }
  });
  return note(
    'err',
    h('b', { text: `Saved ${what} could not be read. ` }),
    e.message,
    h('div', {
      class: 'dim',
      style: 'margin-top:6px',
      text: 'Nothing has been changed. Recover moves the unreadable file aside (it is not deleted) and restores the last good backup if there is one, otherwise starts fresh.',
    }),
    h('div', { class: 'row', style: 'margin-top:8px' }, btn),
    out
  );
}
const wlErr = (e, after) => (e && e.code === 'state_unreadable' ? recoverBox(e, after) : errBox(e, after));
async function quotesFor(syms) {
  // /quotes takes 12 symbols per call; chunks run one after another (bounded load)
  const out = {};
  for (let i = 0; i < syms.length; i += 12) {
    const part = syms.slice(i, i + 12);
    try {
      const { quotes } = await api('/quotes?symbols=' + enc(part.join(',')));
      quotes.forEach((q, j) => {
        out[part[j]] = q;
      });
    } catch (e) {
      part.forEach(s => {
        out[s] = { freshness: 'unavailable', error: e.message };
      });
    }
  }
  return out;
}
// Daily technicals for watchlist rows, via the screener (no filters). Kept in this tab for 5 minutes per symbol so adding
// or removing one symbol does not rescan the whole list (scans share the expensive-route rate limit).
const TECH = new Map();
const TECH_TTL = 300000;
async function techFor(syms, force) {
  const now = Date.now(),
    rows = {},
    notes = [];
  const need = syms.filter(s => {
    const c = TECH.get(s);
    if (!force && c && now - c.at < TECH_TTL) {
      rows[s] = c.row;
      return false;
    }
    return true;
  });
  if (!need.length) return { rows, notes, error: null };
  try {
    const out = await runScan({ universe: 'custom', symbols: need, filters: {} }, null, {});
    if (out && out.res) {
      out.res.rows.forEach(r => {
        rows[r.symbol] = r;
        if (r.status !== 'skipped' && r.status !== 'rate_limited') TECH.set(r.symbol, { at: now, row: r });
      });
      notes.push(...out.res.notes);
    }
    return { rows, notes, error: null };
  } catch (e) {
    return { rows, notes, error: e };
  }
}
async function importLegacy(targetId) {
  let added = 0,
    skipped = 0;
  for (const s of legacyWatch()) {
    try {
      await wlAdd(targetId, s);
      added++;
    } catch (e) {
      if (e.status === 409 || e.status === 400) skipped++;
      else throw e;
    }
  }
  store.set('ws.watch.imported', true); // the old browser list itself is kept, only marked as imported
  return { added, skipped };
}
function legacyNote(targetId, after) {
  const old = legacyWatch();
  if (!old.length) return '';
  const out = msgLine(),
    btn = h('button', { class: 'btn sm', type: 'button', text: `Import ${old.length} symbol${old.length > 1 ? 's' : ''}` });
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    try {
      const r = await importLegacy(targetId);
      out.ok(`Imported ${r.added}${r.skipped ? `, skipped ${r.skipped} (already listed or invalid)` : ''}.`);
      setTimeout(after, 500);
    } catch (e) {
      out.err(e.message);
      btn.disabled = false;
    }
  });
  return note(
    'warn',
    h('b', { text: 'Earlier watchlist found in this browser. ' }),
    `It holds ${old.join(', ')}. Watchlists are now saved on the server; import them into your default list?`,
    h('div', { class: 'row', style: 'margin-top:6px' }, btn),
    out
  );
}

const ROW_STATUS = {
  match: ['✓', 'Match', 'up'],
  no_match: ['✕', 'No match', 'mu'],
  insufficient_data: ['…', 'Insufficient data', 'wn'],
  no_data: ['∅', 'No data', 'dn'],
  provider_error: ['!', 'Provider error', 'dn'],
  rate_limited: ['⏸', 'Rate limited', 'dn'],
  invalid_symbol: ['?', 'Invalid symbol', 'dn'],
  skipped: ['↷', 'Skipped', 'mu'],
};
const statusTag = r => {
  const [g, l, k] = ROW_STATUS[r.status] || ['?', r.status, 'mu'];
  return h('span', { class: `tag st ${k}`, title: r.reason || l, text: `${g} ${l}` });
};
const TREND = { up: ['▲', 'Up', 'up'], down: ['▼', 'Down', 'dn'], mixed: ['■', 'Mixed', 'mu'] };
const trendEl = t => {
  if (!t) return h('span', { class: 'dim', title: 'Needs 200 completed daily bars', text: '—' });
  const [g, l, k] = TREND[t];
  return h('span', { class: k, title: 'Close vs SMA 50 vs SMA 200 (daily)', text: `${g} ${l}` });
};
const vsSma = m => (m && m.close != null && m.sma_50 ? (m.close / m.sma_50 - 1) * 100 : null);
const signed = v => (v == null ? '—' : h('span', { class: dir(v)[0] }, pct(v)));
function openResearch(sym) {
  setSymbol(sym);
  go('research');
}
function openWorkspace(sym, tab) {
  if (tab) store.set('ws.rw', Object.assign(store.get('ws.rw', {}), { tab }));
  setSymbol(sym);
  go('workspace');
}
function researchCell(row) {
  // watchlist "Research" column: your research status; fundamentals only when already cached
  const r = row.r,
    f = r && r.fundamentals,
    link = (text, tab) =>
      h('a', {
        href: '#/workspace',
        title: `Open ${row.symbol} in the Research Workspace`,
        onclick: e => {
          e.preventDefault();
          openWorkspace(row.symbol, tab);
        },
        text,
      });
  if (!r) return h('span', { class: 'dim', text: '—' });
  const main = r.active
    ? h(
        'span',
        { class: 'rw-wl' },
        tagOf(STANCE, r.active.stance),
        ' ',
        tagOf(TSTATUS, r.active.status),
        ' ',
        link(r.active.title.length > 28 ? r.active.title.slice(0, 27) + '…' : r.active.title, 'thesis')
      )
    : r.notes
    ? link(`${r.notes} note${r.notes === 1 ? '' : 's'}${r.theses ? `, ${r.theses} closed thesis` : ''}`, 'notes')
    : link(r.theses ? `${r.theses} closed thesis` : 'Start research', 'summary');
  const sub = [
    r.last_activity ? 'last ' + new Date(r.last_activity).toLocaleDateString(undefined, { dateStyle: 'medium' }) : '',
    f && f.sector ? f.sector : '',
    f && f.market_cap && f.market_cap.status === 'ok' ? 'mkt cap ' + bigMoney(f.market_cap.value, f.market_cap.currency) : '',
  ]
    .filter(Boolean)
    .join(' · ');
  return h(
    'div',
    { class: 'rw-wlcell' },
    main,
    sub
      ? h('div', {
          class: 'dim rw-cell-sub',
          title: f ? `Fundamentals cached on the server, retrieved ${tsLocal(f.retrieved_ts)}` : '',
          text: sub,
        })
      : ''
  );
}

// Sorting: missing values always sort last, in either direction; ties keep symbol order (stable and deterministic).
function sortRows(rows, get, desc) {
  const miss = v => v == null || (typeof v === 'number' && !isFinite(v));
  return rows
    .map((r, i) => [r, get(r), i])
    .sort((a, b) => {
      const ma = miss(a[1]),
        mb = miss(b[1]);
      if (ma || mb) return ma === mb ? a[0].symbol.localeCompare(b[0].symbol) || a[2] - b[2] : ma ? 1 : -1;
      const c = typeof a[1] === 'string' ? a[1].localeCompare(b[1]) : a[1] - b[1];
      return (desc ? -c : c) || a[0].symbol.localeCompare(b[0].symbol) || a[2] - b[2];
    })
    .map(x => x[0]);
}
// A sortable, paged table. cols: {k, h, get, f, num, title}. Header buttons expose aria-sort; at most `page` rows render.
function sortTable(cols, rows, o) {
  const st = o.state || { k: null, desc: false, page: 0 },
    size = o.page || 25,
    box = h('div', { class: 'st-wrap' });
  function draw() {
    const col = cols.find(c => c.k === st.k),
      sorted = col ? sortRows(rows, col.get, st.desc) : rows;
    const pages = Math.max(1, Math.ceil(sorted.length / size));
    st.page = Math.min(st.page, pages - 1);
    const vis = sorted.slice(st.page * size, (st.page + 1) * size);
    const th = c => {
      if (!c.get) return h('th', { scope: 'col', class: c.num ? 'num' : '', text: c.h });
      const on = st.k === c.k,
        sort = on ? (st.desc ? 'descending' : 'ascending') : 'none';
      return h(
        'th',
        { scope: 'col', class: c.num ? 'num' : '', 'aria-sort': sort },
        h('button', {
          type: 'button',
          class: 'th-sort',
          'data-k': c.k,
          title: c.title || `Sort by ${c.h}`,
          text: c.h + (on ? (st.desc ? ' ▼' : ' ▲') : ''),
          onclick: () => {
            if (st.k === c.k) st.desc = !st.desc;
            else {
              st.k = c.k;
              st.desc = !!c.num;
            }
            st.page = 0;
            draw();
            if (o.onSort) o.onSort(st);
          },
        })
      );
    };
    const pager =
      pages > 1
        ? h(
            'div',
            { class: 'row st-pager' },
            h('button', {
              type: 'button',
              class: 'btn sm',
              text: '‹ Previous',
              disabled: st.page === 0,
              onclick: () => {
                st.page--;
                draw();
              },
            }),
            h('span', { class: 'dim', text: `Rows ${st.page * size + 1}–${st.page * size + vis.length} of ${sorted.length}` }),
            h('button', {
              type: 'button',
              class: 'btn sm',
              text: 'Next ›',
              disabled: st.page >= pages - 1,
              onclick: () => {
                st.page++;
                draw();
              },
            })
          )
        : '';
    const cell = (c, r) => {
      const attrs = { class: (c.num ? 'num ' : '') + (c.cls ? c.cls(r) : '') };
      if (c.row) attrs.scope = 'row';
      const v = c.f ? c.f(r) : c.num ? nf(c.get(r)) : c.get(r) ?? '—';
      return h(c.row ? 'th' : 'td', attrs, v);
    };
    const tbody = h(
      'tbody',
      {},
      vis.map(r =>
        h(
          'tr',
          { 'data-sym': r.symbol },
          cols.map(c => cell(c, r))
        )
      )
    );
    const caption = h('caption', {
      class: 'sr',
      text: o.label + (col ? `, sorted by ${col.h} ${st.desc ? 'descending' : 'ascending'}` : ''),
    });
    box.replaceChildren(
      h(
        'div',
        { class: 'tw', tabindex: '0', role: 'region', 'aria-label': o.label },
        h('table', { class: 'st-table' }, caption, h('thead', {}, h('tr', {}, cols.map(th))), tbody)
      ),
      pager
    );
  }
  draw();
  return box;
}

// Runs a scan job and polls it (progress, cancellation). Returns {job, res}; res is null if nothing was evaluated.
async function runScan(body, onProgress, ctl) {
  let j = await api('/screener/scan', body);
  ctl.id = j.id;
  while (!['done', 'failed', 'cancelled', 'timeout'].includes(j.status)) {
    if (onProgress) onProgress(j);
    await sleep(600);
    if (ctl.dead) return null;
    try {
      j = await api(`/jobs/${enc(j.id)}`);
    } catch (er) {
      if (er && er.status === 404) {
        const le = new Error('Job was lost (server restarted or expired) — run it again.');
        le.status = 404;
        throw le;
      }
      throw er;
    }
  }
  if (onProgress) onProgress(j);
  if (j.status === 'failed' || j.status === 'timeout') {
    const e = new Error(j.error || 'The scan did not finish in time.');
    e.status = j.http_status;
    throw e;
  }
  return { job: j, res: j.result_key ? await api(`/screener/result?key=${enc(j.result_key)}`) : null };
}
const scanSummary = res => {
  const c = res.counts,
    bars = res.evaluated_bars || [],
    when = bars.length ? (bars.length === 1 ? bars[0] : `${bars[0]} to ${bars[bars.length - 1]}`) : '—';
  const parts = [
    `${c.match} match`,
    `${c.no_match} no match`,
    c.insufficient_data && `${c.insufficient_data} insufficient data`,
    c.no_data && `${c.no_data} no data`,
    c.provider_error && `${c.provider_error} provider error`,
    c.rate_limited && `${c.rate_limited} rate limited`,
    c.invalid_symbol && `${c.invalid_symbol} invalid`,
    c.skipped && `${c.skipped} skipped`,
  ].filter(Boolean);
  return h(
    'div',
    { class: 'scan-sum' },
    h(
      'div',
      {},
      h(
        'span',
        { class: 'badge b-historical', title: 'Completed daily bars from the history provider; not live or intraday prices' },
        '▤ Historical · daily bars'
      ),
      ' ',
      h('b', { text: res.universe.label }),
      ` · ${c.total} symbols · ${parts.join(' · ')}`
    ),
    h('div', {
      class: 'dim',
      text: `Evaluated on the completed daily bar of ${when}${res.as_of ? ` (as of ${res.as_of})` : ''} · scanned ${tsLocal(
        res.scan_ts
      )} · ${res.provider_requests} provider download${res.provider_requests === 1 ? '' : 's'}, ${res.cache_hits} from cache · ${nf(
        res.duration_ms / 1000,
        1
      )}s`,
    }),
    res.status !== 'complete'
      ? note(
          'warn',
          h('b', { text: res.status === 'cancelled' ? 'Scan cancelled. ' : 'Partial scan. ' }),
          ...(res.notes.length ? res.notes : ['Some symbols were not evaluated.'])
        )
      : ''
  );
};
