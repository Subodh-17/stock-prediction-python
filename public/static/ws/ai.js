/* AI research page. */
'use strict';

VIEWS.ai = async root => {
  root.append(
    h('h1', { text: 'AI Research' }),
    h('p', {
      class: 'sub',
      text: 'Optional qualitative commentary over computed figures when an AI provider key is configured on the server. It never forecasts prices, never votes on estimates, and cannot trade.',
    })
  );
  const testMsg = h('div', { id: 'ai-test-status', role: 'status', 'aria-live': 'polite' }),
    st = h('div', {}),
    out = h('div', {});
  const commPanel = panel(
    'Commentary on the current forecast',
    [
      h(
        'div',
        { class: 'row' },
        h('button', { class: 'btn pri', id: 'gen', text: 'Generate commentary', disabled: !S.fkey, onclick: () => gen(false) }),
        h('button', { class: 'btn', text: 'Regenerate (bypass cache)', disabled: !S.fkey, onclick: () => gen(true) }),
        S.fkey ? '' : h('span', { class: 'mu', text: 'Run a forecast first.' })
      ),
      out,
    ],
    null,
    null,
    'c12'
  );
  commPanel.hidden = true;
  root.append(
    bento(
      panel(
        'AI commentary availability',
        [testMsg, st],
        'API keys are read from .env on the server and never sent to this browser.',
        null,
        'c12'
      ),
      commPanel
    )
  );
  if (aiFeatureState() === 'unknown') {
    commPanel.hidden = true;
    st.replaceChildren(
      META_STATE.status === 'error'
        ? errBox(META_STATE.error || new Error('Could not verify AI availability (/api/v2/meta).'), retryMetaAndRender)
        : empty('AI availability unverified', 'Checking server capabilities (/api/v2/meta) before showing AI commentary options.')
    );
    return;
  }
  async function status() {
    try {
      const { providers } = await api('/ai/status');
      const configured = providers.filter(p => p.state !== 'missing_key');
      if (!configured.length) {
        commPanel.hidden = true;
        st.replaceChildren(
          empty(
            'AI research commentary is not configured',
            'No external LLM API keys are configured on this server. Optional qualitative commentary can be enabled locally by adding a provider key in .env and restarting.'
          )
        );
        return;
      }
      commPanel.hidden = false;
      st.replaceChildren(
        table(
          [
            { h: 'Provider', f: p => p.label },
            { h: 'Model', f: p => p.model || h('span', { class: 'dim', text: `not set (${p.model_env})` }) },
            {
              h: 'Status',
              f: p =>
                h('span', {
                  class: 'tag ' + (p.state === 'verified' ? 'ok' : p.state === 'missing_key' || p.state === 'untested' ? '' : 'no'),
                  title: p.verified_ts ? `Verified ${p.verified_ts} via ${p.transport} transport` : '',
                  text: p.state === 'mock_verified' ? 'verified by TEST DOUBLE (not real)' : p.state.replace(/_/g, ' '),
                }),
            },
            {
              h: 'Detail',
              f: p =>
                h(
                  'div',
                  {},
                  p.last_error ? h('div', { class: 'dn', text: p.last_error }) : '',
                  p.action ? h('div', { class: 'mu', text: p.action }) : '',
                  p.free_tier_note ? h('div', { class: 'dim', text: p.free_tier_note }) : '',
                  p.data_use_note ? h('div', { class: 'dim', text: p.data_use_note }) : '',
                  p.last_success_ts
                    ? h('div', { class: 'dim', text: `Last success ${tsLocal(p.last_success_ts)} (${p.last_latency_ms} ms)` })
                    : ''
                ),
            },
            {
              h: '',
              f: p =>
                h('button', {
                  class: 'btn sm',
                  text: 'Test connection',
                  onclick: async ev => {
                    ev.target.disabled = true;
                    ev.target.textContent = 'Testing…';
                    try {
                      const r = await api('/ai/test', { provider: p.id });
                      testMsg.replaceChildren(
                        note(
                          r.ok ? 'ok' : 'err',
                          `${p.label}: ${r.ok ? 'verified (' + r.latency_ms + ' ms)' : r.kind + ' — ' + r.message}`,
                          r.available_models && r.available_models.length
                            ? h(
                                'details',
                                {},
                                h('summary', { text: `Models this key can use (${r.available_models.length})` }),
                                h('div', {
                                  class: 'num',
                                  style: 'text-align:left;white-space:normal',
                                  text: r.available_models.join(', '),
                                })
                              )
                            : ''
                        )
                      );
                    } catch (e) {
                      testMsg.replaceChildren(errBox(e));
                    }
                    status();
                  },
                }),
            },
          ],
          configured
        )
      );
    } catch (e) {
      st.replaceChildren(errBox(e, status));
    }
  }
  status();
  async function gen(force) {
    out.replaceChildren(loading('Asking configured providers (bounded by a global time budget)…'));
    try {
      const r = await api('/ai/research', { key: S.fkey, force });
      out.replaceChildren(...renderResearch(r));
    } catch (e) {
      out.replaceChildren(errBox(e));
      status();
    }
  }
};
function renderResearch(r) {
  if (r.status !== 'ok')
    return [
      note('warn', h('b', { text: 'No commentary generated. ' }), `${r.reason}. ${r.note || ''}`),
      table(
        [
          { h: 'Provider', f: a => a.provider },
          { h: 'Model', f: a => a.model || '' },
          { h: 'Outcome', f: a => a.outcome },
          { h: 'Detail', f: a => a.message || '' },
        ],
        r.attempts
      ),
    ];
  const c = r.commentary,
    facts = r.fact_pack.facts,
    fl = ids =>
      ids.length
        ? h('span', {
            class: 'tag ok',
            title: ids.map(i => `${i}: ${facts[i].label} = ${facts[i].value}`).join('\n'),
            text: 'grounded: ' + ids.join(', '),
          })
        : h('span', { class: 'tag no', text: 'no supporting fact cited' });
  const list = (t, items) =>
    items.length
      ? [
          h('h2', { text: t, style: 'margin-top:12px' }),
          h(
            'ul',
            {},
            items.map(i => h('li', {}, i.text, ' ', fl(i.fact_ids)))
          ),
        ]
      : [];
  return [
    h(
      'div',
      { class: 'row' },
      h('span', { class: 'tag', text: `AI-generated · ${r.provider} / ${r.model}` }),
      h('span', { class: 'dim', text: `${tsLocal(r.generated_ts)} · ${r.latency_ms} ms${r.from_cache ? ' · from cache' : ''}` })
    ),
    h(
      'div',
      { class: 'cmt' },
      h('p', { text: c.summary }),
      c.model_disagreement ? h('p', {}, h('b', { text: 'Model disagreement: ' }), c.model_disagreement) : '',
      list('Observations (from supplied facts)', c.observations),
      list('Risk factors', c.risk_factors),
      list('Hypotheses (not facts)', c.hypotheses),
      c.news.length
        ? [
            h('h2', { text: 'News summaries (generated; read the originals)', style: 'margin-top:12px' }),
            h(
              'ul',
              {},
              c.news.map(n => {
                const it = r.news_items[Number(n.news_id.slice(1)) - 1];
                return h(
                  'li',
                  {},
                  n.summary,
                  ' ',
                  it && safeUrl(it.url)
                    ? h('a', { href: safeUrl(it.url), target: '_blank', rel: 'noopener noreferrer', text: `[${it.publisher}: original]` })
                    : ''
                );
              })
            ),
          ]
        : [],
      list('', []),
      h('h2', { text: 'Limitations & missing inputs', style: 'margin-top:12px' }),
      h(
        'ul',
        {},
        [...c.limitations, ...c.missing_information.map(t => 'Missing: ' + t)].map(t => h('li', { text: t }))
      )
    ),
    c.unverified_numbers.length
      ? note(
          'warn',
          h('b', { text: 'Numbers in this text that do not match any supplied fact: ' }),
          c.unverified_numbers.join(', '),
          '. Do not rely on them.'
        )
      : note('ok', 'Every number in the prose matches a supplied fact (within rounding).'),
    c.dropped_citations.length ? note('warn', 'Citations to unknown fact ids were discarded: ' + c.dropped_citations.join(', ')) : '',
    h(
      'details',
      {},
      h('summary', { text: 'Fact pack sent to the model' }),
      h('pre', { class: 'num fact-pack-pre', text: JSON.stringify(r.fact_pack, null, 1) })
    ),
    h('div', { class: 'dim', text: r.disclaimer }),
  ];
}

function equityMissingNote(positions, payload) {
  if (payload && payload.equity_reason) {
    const isMix = payload.equity_available === false;
    return {
      syms: (positions || [])
        .filter(x => x.market_value == null)
        .map(x => x.symbol)
        .join(', '),
      suffix: isMix ? '' : ' (incomplete)',
      banner: note('warn', h('b', { text: isMix ? 'Equity total unavailable: ' : 'Incomplete equity total: ' }), payload.equity_reason),
    };
  }
  const missing = (positions || []).filter(x => x.market_value == null);
  if (!missing.length) return null;
  const syms = missing.map(x => x.symbol).join(', ');
  return {
    syms,
    suffix: ' (incomplete)',
    banner: note(
      'warn',
      h('b', { text: 'Incomplete equity total: ' }),
      `missing usable quotes for ${syms}; excluded from total rather than valued at zero.`
    ),
  };
}
