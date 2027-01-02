/* Paper portfolio page. */
'use strict';

VIEWS.portfolio = async root => {
  root.append(
    h('h1', {}, 'Portfolio & Paper Trading ', h('span', { class: 'sim', text: 'Simulated' })),
    h('p', {
      class: 'sub',
      text: 'A local paper portfolio. Balances here are a simulation parameter you set, never a real account. Orders are priced from a freshly retrieved quote.',
    })
  );
  const body = h('div', {});
  root.append(body);
  await drawPortfolio(body);
};
async function drawPortfolio(body, done) {
  // `done`: a message to show above the redrawn order form
  body.replaceChildren(loading());
  try {
    const p = await api('/portfolio');
    if (!body.isConnected) return;
    body.replaceChildren();
    S.portfolioSyms = (p.positions || []).map(x => x.symbol);
    updateTopPills();
    const eqInfo = equityMissingNote(p.positions, p);
    const msg = h('div', { role: 'status' }, done || ''),
      resetConfirm = h('div', { id: 'paper-reset-confirm' }),
      resetMsg = msgLine();
    const openResetConfirm = cashVal => {
      const yes = h('button', {
        class: 'btn sm rft-logout-btn',
        type: 'button',
        text: 'Confirm reset',
        onclick: async () => {
          yes.disabled = true;
          resetMsg.clear();
          try {
            await api('/paper/reset', { starting_cash: cashVal, confirm: true });
            drawPortfolio(body);
          } catch (er) {
            resetMsg.err((er && er.message) || 'Reset failed.');
            yes.disabled = false;
          }
        },
      });
      const no = h('button', {
        class: 'btn sm',
        type: 'button',
        text: 'Cancel',
        onclick: () => {
          resetConfirm.replaceChildren();
          resetMsg.clear();
        },
      });
      resetConfirm.replaceChildren(
        note(
          'warn',
          h('b', { text: 'Confirm reset: ' }),
          `This deletes the current paper portfolio and starts over with cash ${nf(cashVal)}. `,
          h('span', { class: 'row', style: 'display:inline-flex;gap:6px;margin-left:6px;vertical-align:middle' }, yes, no)
        )
      );
      yes.focus();
    };
    const pMsg = msgLine(),
      csvBtn = h('button', {
        class: 'btn sm',
        type: 'button',
        text: '⤓ Export trade log CSV',
        onclick: async () => {
          csvBtn.disabled = true;
          try {
            await downloadFrom('/portfolio/trade-log.csv', 'trade-log.csv');
            pMsg.ok('Reporting CSV downloaded (spreadsheet formula-safe; export-only).');
          } catch (er) {
            pMsg.err(er.message);
          } finally {
            csvBtn.disabled = false;
          }
        },
      }),
      rawCsvBtn = h('button', {
        class: 'btn sm',
        type: 'button',
        text: '⤓ Raw CSV (export only)',
        onclick: async () => {
          rawCsvBtn.disabled = true;
          try {
            await downloadFrom('/portfolio/trade-log.csv?raw=1', 'trade-log-raw.csv');
            pMsg.ok('Byte-exact raw CSV downloaded (export-only archival copy; not auto-restorable via Restore).');
          } catch (er) {
            pMsg.err(er.message);
          } finally {
            rawCsvBtn.disabled = false;
          }
        },
      });
    body.append(
      bento(
        h(
          'div',
          { class: 'c12 grid g3' },
          metric('Paper cash', p.currency ? money(p.cash, p.currency) : nf(p.cash), '', p.cash_currency_note || ''),
          metric(
            'Paper equity (marked)' + (eqInfo ? eqInfo.suffix : ''),
            p.equity_estimate == null ? '—' : p.currency ? money(p.equity_estimate, p.currency) : nf(p.equity_estimate),
            eqInfo ? 'wn' : '',
            p.equity_note
          ),
          metric('Trades today', p.trades_today)
        ),
        eqInfo ? h('div', { class: 'c12' }, eqInfo.banner) : '',
        panel(
          'Paper positions',
          p.positions.length
            ? table(
                [
                  { h: 'Symbol', f: x => x.symbol },
                  { h: 'Ccy', f: x => x.currency || '—' },
                  { h: 'Qty', num: 1, f: x => x.quantity },
                  { h: 'Avg entry', num: 1, f: x => money(x.avg_entry, x.currency) },
                  { h: 'Price', num: 1, f: x => money(x.price, x.currency) },
                  { h: 'Value', num: 1, f: x => money(x.market_value, x.currency) },
                  {
                    h: 'Unrealized',
                    num: 1,
                    cls: x => (x.unrealized_pnl == null ? '' : dir(Math.round(x.unrealized_pnl * 100))[0]),
                    f: x => (x.unrealized_pnl == null ? '—' : signedMoney(x.unrealized_pnl, x.currency)),
                  },
                  { h: 'Quote', f: x => badge({ freshness: x.quote_freshness }) },
                ],
                p.positions
              )
            : empty('No paper positions', 'Place a simulated order below.'),
          `Retrieved ${tsLocal(p.retrieved_ts)}. ${p.equity_note}`,
          null,
          'c12'
        ),
        panel(
          'Simulated order',
          [
            h(
              'form',
              {
                class: 'row',
                onsubmit: async e => {
                  e.preventDefault();
                  const f = e.target;
                  const btn = $('button[type=submit]', f);
                  if (btn && btn.disabled) return;
                  if (btn) btn.disabled = true;
                  try {
                    const r = await api('/paper/order', {
                      symbol: f.sym.value,
                      side: f.side.value,
                      quantity: +f.qty.value,
                      confirm: f.cf.checked,
                    });
                    await drawPortfolio(
                      body,
                      note(
                        r.result.status === 'FILLED' && r.market !== 'closed' ? 'ok' : 'warn',
                        `${r.result.message} Price source: ${r.quote_provider} (${(FRESH[r.quote_freshness] ||
                          FRESH.unavailable)[1].toLowerCase()}).`
                      )
                    );
                  } catch (er) {
                    msg.replaceChildren(errBox(er));
                  } finally {
                    if (btn && btn.isConnected) btn.disabled = false;
                  }
                },
              },
              h(
                'div',
                { class: 'fld' },
                h('label', { for: 'osym', text: 'Symbol' }),
                h('input', { class: 'inp', id: 'osym', name: 'sym', value: S.symbol, required: true })
              ),
              h(
                'div',
                { class: 'fld' },
                h('label', { for: 'oside', text: 'Side' }),
                h(
                  'select',
                  { class: 'sel', id: 'oside', name: 'side' },
                  h('option', { value: 'BUY', text: 'Buy' }),
                  h('option', { value: 'SELL', text: 'Sell' })
                )
              ),
              h(
                'div',
                { class: 'fld' },
                h('label', { for: 'oqty', text: 'Quantity (whole shares)' }),
                h('input', {
                  class: 'inp',
                  id: 'oqty',
                  name: 'qty',
                  type: 'number',
                  min: 1,
                  step: 1,
                  required: true,
                  style: 'width:110px',
                })
              ),
              h(
                'label',
                { class: 'row', style: 'align-items:center;gap:4px' },
                h('input', { type: 'checkbox', name: 'cf', required: true }),
                'I understand this is a simulated order'
              ),
              h('button', { class: 'btn pri', type: 'submit', text: 'Place simulated order' })
            ),
            msg,
          ],
          `${
            p.cost_pct == null ? '' : `Every buy and sell costs ${p.cost_pct}% of its value. `
          }When the market is closed, the order uses the last price and says so. Passes the same risk limits as every other paper order. Refused if no usable quote.`,
          null,
          'c7'
        ),
        panel(
          'Set starting balance',
          [
            h(
              'form',
              {
                class: 'row',
                onsubmit: e => {
                  e.preventDefault();
                  resetMsg.clear();
                  const v = +e.target.cash.value;
                  if (!Number.isFinite(v) || v < 1) {
                    resetMsg.err('Starting cash must be at least 1.');
                    return;
                  }
                  openResetConfirm(v);
                },
              },
              h(
                'div',
                { class: 'fld' },
                h('label', { for: 'cash', text: 'Starting cash (simulation parameter)' }),
                h('input', { class: 'inp', id: 'cash', name: 'cash', type: 'number', min: 1, value: p.starting_cash_config })
              ),
              h('button', { class: 'btn', type: 'submit', text: 'Reset paper portfolio' })
            ),
            resetConfirm,
            resetMsg,
          ],
          'Resetting clears simulated holdings only.',
          null,
          'c5'
        ),
        panel(
          'Trade log & audit exports',
          [
            h(
              'div',
              { class: 'row', style: 'align-items:center' },
              csvBtn,
              rawCsvBtn,
              h('a', { href: '#/settings', class: 'btn sm', text: 'Backup & restore in Settings →' })
            ),
            pMsg,
            h(
              'div',
              { style: 'margin-top:10px' },
              note(
                '',
                h('b', { text: 'Real accounts: ' }),
                p.live_account.message,
                ' ',
                h('a', { href: '#/intelligence', text: 'Analyse this paper portfolio →' })
              )
            ),
          ],
          'CSV files are point-in-time audit exports. Full JSON restore lives in Settings.',
          null,
          'c12'
        )
      )
    );
  } catch (e) {
    body.replaceChildren(
      done || '',
      errBox(e, () => drawPortfolio(body, done))
    );
  } // a filled order must not look like a failed one
}
