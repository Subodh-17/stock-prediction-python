/* Astrology Stock Insights page: entertainment only. Talks to /api/v2/cosmic and nothing else, and shares no state with the
   forecast, risk or trading code. ws/shell.js registers it and passes its helpers in; all text goes through textContent. */
(() => {
  'use strict';
  // Shown even when the server cannot be reached. Must match cosmic.DISCLAIMER (tests/test_v25_cosmic.py).
  const DISCLAIMER =
    'Astrology-based insights are for entertainment and personal reflection only. They are not scientifically validated financial signals, investment research, or a substitute for financial analysis. Do not make investment decisions based on these insights.';
  const SIGNS = [
    'Aries',
    'Taurus',
    'Gemini',
    'Cancer',
    'Leo',
    'Virgo',
    'Libra',
    'Scorpio',
    'Sagittarius',
    'Capricorn',
    'Aquarius',
    'Pisces',
  ];
  const TEXT = '\uFE0E'; // asks the font for the plain symbol, not the emoji
  const SIGN_GLYPH = i => String.fromCodePoint(0x2648 + i) + TEXT;
  const GLYPH = {
    Sun: '☉',
    Moon: '☽',
    Mercury: '☿',
    Venus: '♀',
    Mars: '♂',
    Jupiter: '♃',
    Saturn: '♄',
    Uranus: '♅',
    Neptune: '♆',
    Pluto: '♇',
  };
  const DAY = { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' };
  const FULL_DAY = { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' };
  const CARD_BADGE = 'Symbolic sector theme — not a buy/sell recommendation';

  function svg(tag, attrs, ...kids) {
    const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
    e.append(...kids);
    return e;
  }

  /* The sky wheel: the zodiac band outside, today's planets inside it and, if saved, your birth positions on the inner ring. */
  function wheel(sky, birth) {
    const turn = birth && birth.ascendant ? birth.ascendant.longitude : 0; // the rising sign sits on the left
    const at = (lon, r) => {
      const a = ((180 + lon - turn) * Math.PI) / 180;
      return [250 + r * Math.cos(a), 250 - r * Math.sin(a)];
    };
    const line = (lon, r1, r2, cls) => {
      const [x1, y1] = at(lon, r1),
        [x2, y2] = at(lon, r2);
      return svg('line', { x1, y1, x2, y2, class: cls });
    };
    const text = (lon, r, cls, s) => {
      const [x, y] = at(lon, r);
      return svg('text', { x, y, class: cls, 'text-anchor': 'middle', 'dominant-baseline': 'central' }, s);
    };
    const g = [];
    for (const r of [240, 200, birth ? 112 : 0]) if (r) g.push(svg('circle', { cx: 250, cy: 250, r, class: 'cz-ring' }));
    for (let d = 0; d < 360; d += 5)
      g.push(line(d, d % 30 ? 200 : 240, d % 30 ? (d % 10 ? 196 : 192) : 188, d % 30 ? 'cz-tick' : 'cz-cusp'));
    SIGNS.forEach((s, i) => g.push(text(i * 30 + 15, 220, 'cz-sign', SIGN_GLYPH(i))));
    const where = Object.fromEntries(sky.positions.map(p => [p.body, p.longitude]));
    const inner = birth ? 112 : 128;
    for (const a of sky.aspects) {
      const [x1, y1] = at(where[a.a], inner),
        [x2, y2] = at(where[a.b], inner);
      g.push(svg('line', { x1, y1, x2, y2, class: `cz-aspect cz-${a.tone}` }));
    }
    const place = (items, radius, step, cls) => {
      // bodies closer than 9 degrees step inwards so their symbols do not overlap
      let last = -99,
        level = 0;
      for (const p of [...items].sort((a, b) => a.longitude - b.longitude)) {
        level = p.longitude - last < 9 ? (level + 1) % 3 : 0;
        last = p.longitude;
        g.push(
          line(p.longitude, radius + 20, radius + 12 - level * step, 'cz-tick'),
          text(p.longitude, radius - level * step, cls, GLYPH[p.body] + TEXT)
        );
      }
    };
    place(sky.positions, 172, 20, 'cz-body');
    if (birth)
      place(
        birth.bodies.filter(b => b.longitude != null),
        94,
        16,
        'cz-natal'
      );
    if (birth && birth.ascendant) g.push(line(turn, 240, 112, 'cz-asc'));
    return svg(
      'svg',
      {
        viewBox: '0 0 500 500',
        class: 'cz-wheel',
        role: 'img',
        'aria-label': `Zodiac wheel. Today: ${sky.positions.map(p => `${p.body} in ${p.sign}`).join(', ')}.${
          birth ? ' The inner ring shows your birth positions.' : ''
        } The tables on this page list the same positions.`,
      },
      ...g
    );
  }

  window.CosmicView = ui => {
    const { h, api, panel, bento, note, errBox, loading, table, msgLine, store, tsLocal } = ui;
    const deg = v => (v == null ? 'Not known' : `${v.toFixed(1)}°`);
    const fmtDate = iso => new Date(iso + 'T12:00:00Z').toLocaleDateString(undefined, FULL_DAY);
    const body = b => h('span', {}, h('span', { class: 'cz-glyph', 'aria-hidden': 'true', text: GLYPH[b] + TEXT }), ' ', b);
    const field = (id, label, input, why) => {
      input.id = id;
      input.setAttribute('aria-describedby', id + '-why');
      return h(
        'div',
        { class: 'fld' },
        h('label', { for: id, text: label }),
        input,
        h('p', { class: 'cz-why', id: id + '-why', text: why })
      );
    };

    return async root => {
      const wheelBox = h('div', { class: 'cz-sky', 'aria-busy': 'true' }, loading('Calculating today’s sky…'));
      const today = h('div', { class: 'cz-today' }),
        week = h('div', {}),
        positions = h('div', {}),
        method = h('div', {});
      const themesBox = h('div', { id: 'cz-themes', 'aria-busy': 'true' }, loading('Loading astrology-inspired sector themes…'));
      const historyBox = h('div', { id: 'cz-history', 'aria-busy': 'true' }, loading('Loading historical sky records…'));
      const birthBox = h('div', {}, loading('Loading your birth profile…')),
        formBox = h('div', {}),
        watchBox = h('div', {});
      let sky = null,
        mine = null,
        themesData = null,
        selectedDate = null,
        historyDays = 7;
      let themesSeq = 0,
        historySeq = 0,
        drawHistoryRows = () => {};

      root.append(
        h(
          'div',
          { class: 'cz' },
          h('h1', { text: 'Astrology Stock Insights' }),
          h('p', {
            class: 'sub',
            text: 'Real astronomical positions paired with traditional astrology themes for entertainment and reflection. Completely separate from Linear Regression, LSTM, ML confidence scores, risk limits and paper trades.',
          }),
          h('p', { class: 'cz-disclaimer', role: 'note', id: 'cz-disclaimer', text: DISCLAIMER }),
          h('section', { class: 'cz-hero', 'aria-label': 'Today’s sky' }, wheelBox, today),
          bento(
            panel(
              'Astrology-inspired market themes & stock suggestions',
              themesBox,
              'Illustrative tickers are grouped strictly by traditional planet-to-sector links. Every symbol inside one sector shares the exact same symbolic text and is never ranked.',
              null,
              'c12'
            ),
            panel('The week ahead', week, 'Counted from planetary angles only. No market data is used.', null, 'c12'),
            panel('Your birth chart', birthBox, null, null, 'c7'),
            panel('Birth details', formBox, null, null, 'c5'),
            panel(
              'Historical astrology insight records',
              historyBox,
              'Recalculated deterministically from astronomy-engine for each UTC date. No personal birth data is stored in these records.',
              null,
              'c12'
            ),
            panel(
              'Your watchlist in symbols',
              watchBox,
              'Themes follow the sector, so stocks in one sector always read the same. They say nothing about how a stock will do.',
              null,
              'c12'
            ),
            panel('Planet positions today', positions, null, null, 'c7'),
            panel('How this works', method, null, null, 'c5')
          )
        )
      );

      /* ---- today and the week: no personal information needed */
      const drawWheel = () => {
        if (sky)
          wheelBox.replaceChildren(
            h(
              'div',
              {},
              wheel(sky, mine && mine.chart),
              h('p', {
                class: 'dim cz-key',
                text: `${
                  mine ? 'Outer symbols are today, inner symbols are your birth chart. ' : ''
                }Solid lines are easy angles, dashed lines are difficult ones.`,
              })
            )
          );
      };
      function drawToday() {
        const saved = mine && mine.reading ? mine.reading.sign : null;
        let sign = saved || store.get('ws.cosmicSign', null);
        const reading = h('div', { class: 'cz-reading', 'aria-live': 'polite' });
        const show = () => {
          const s = sky.signs.find(x => x.sign === sign);
          reading.replaceChildren(
            s
              ? [
                  h('p', { class: 'cz-lead', text: s.daily }),
                  s.daily_aspect && h('p', { text: s.daily_aspect }),
                  h('p', { text: s.weekly }),
                  h('p', { class: 'dim', text: `${s.sign}: ${s.traits}` }),
                ]
              : h('p', { class: 'dim', text: 'Choose a sign to read its daily and weekly text. The choice stays in this browser.' })
          );
        };
        const pick = h(
          'select',
          {
            class: 'sel',
            id: 'cz-sign',
            onchange: e => {
              sign = e.target.value || null;
              store.set('ws.cosmicSign', sign);
              show();
            },
          },
          h('option', { value: '', text: 'Choose a sign' }),
          SIGNS.map(s => h('option', { value: s, text: s, selected: s === sign }))
        );
        today.replaceChildren(
          h('h2', { text: `${sky.mood.label} sky, ${sky.moon_phase.name.toLowerCase()}` }),
          h('p', { text: sky.mood.text }),
          h('p', {
            class: 'dim',
            text: `${sky.mood.flowing} easy and ${sky.mood.tense} difficult angles. The Moon is ${sky.moon_phase.illuminated_pct}% lit.`,
          }),
          h('div', { class: 'fld' }, h('label', { for: 'cz-sign', text: 'Your Sun sign' }), pick),
          reading,
          h('p', { class: 'dim cz-stamp', text: `Positions calculated for ${tsLocal(sky.calculated_for)} (noon UTC).` })
        );
        show();
      }
      async function loadSky() {
        try {
          sky = await api('/cosmic');
          if (!wheelBox.isConnected) return;
          drawWheel();
          drawToday();
          week.replaceChildren(
            h(
              'ol',
              { class: 'cz-week' },
              sky.week.map(d =>
                h(
                  'li',
                  { class: `cz-day cz-${d.mood.toLowerCase()}` },
                  h('b', { text: new Date(d.date + 'T12:00:00Z').toLocaleDateString(undefined, DAY) }),
                  h('span', { class: 'cz-mood', text: d.mood }),
                  h('span', { text: `Moon in ${d.moon_sign}` }),
                  h('span', { class: 'dim', text: `${d.flowing} easy, ${d.tense} difficult` })
                )
              )
            )
          );
          positions.replaceChildren(
            table(
              [
                { h: 'Body', f: p => body(p.body) },
                { h: 'Sign', f: p => p.sign },
                { h: 'Degree', num: 1, f: p => deg(p.degree) },
                { h: 'Motion', f: p => (p.retrograde ? 'Retrograde' : 'Direct') },
              ],
              sky.positions,
              { label: 'Planet positions today' }
            ),
            h('h3', { text: 'Angles between planets' }),
            h(
              'ul',
              { class: 'cz-list' },
              sky.aspects.map(a => h('li', { text: `${a.text} ${a.orb.toFixed(1)}° from exact.` }))
            )
          );
          const m = sky.methodology;
          method.replaceChildren(
            h(
              'dl',
              { class: 'cz-method' },
              [
                ['Zodiac', m.zodiac],
                ['Positions', m.source],
                ['Houses', m.houses],
                ['Daily and weekly texts', m.reading],
                ['Mood', m.mood],
                ['Sector themes', m.suggestions],
                ['Time zones', m.timezones],
                ['Missing birth details', m.missing],
              ].flatMap(([k, v]) => (v ? [h('dt', { text: k }), h('dd', { text: v })] : []))
            )
          );
        } catch (e) {
          if (!wheelBox.isConnected) return;
          wheelBox.replaceChildren(errBox(e, loadSky));
          today.replaceChildren();
          for (const box of [week, positions, method]) box.replaceChildren(h('p', { class: 'dim', text: 'Not available right now.' }));
        } finally {
          wheelBox.setAttribute('aria-busy', 'false');
        }
      }

      /* ---- sector themes & non-ranked illustrative stock suggestions */
      function drawThemes() {
        if (!themesData || !themesBox.isConnected) return;
        const personalSectors = new Set((!selectedDate && mine && mine.active_sectors) || []);
        const bar = h(
          'div',
          { class: 'cz-themes-bar' },
          h(
            'div',
            { class: 'cz-themes-meta' },
            h('strong', {
              text: selectedDate
                ? `Viewing historical themes for ${fmtDate(themesData.date)}`
                : `Today’s sky themes (${fmtDate(themesData.date)})`,
            }),
            h('span', {
              class: 'dim',
              text: ` · ${themesData.mood.label} sky · Moon in ${themesData.moon_sign} (${themesData.moon_phase.name})`,
            })
          ),
          selectedDate &&
            h('button', {
              class: 'btn sm',
              type: 'button',
              text: 'Back to today',
              onclick: async () => {
                if (await loadThemes(null)) drawHistoryRows();
              },
            })
        );
        const grid = h(
          'div',
          { class: 'cz-cards' },
          themesData.sectors.map(s => {
            const linked = personalSectors.has(s.sector);
            return h(
              'article',
              { class: `cz-card cz-tone-${s.mood.toLowerCase()}${linked ? ' cz-linked' : ''}`, 'data-sector': s.sector },
              h(
                'div',
                { class: 'cz-card-hd' },
                h(
                  'div',
                  {},
                  h('h3', { class: 'cz-card-title', text: s.sector }),
                  h(
                    'p',
                    { class: 'cz-card-planet' },
                    h('span', { class: 'cz-glyph', 'aria-hidden': 'true', text: GLYPH[s.planet] + TEXT }),
                    ` ${s.planet} in ${s.sign} (${s.degree.toFixed(1)}°)${s.retrograde ? ' · Retrograde' : ''}`
                  )
                ),
                h('span', { class: `cz-pill cz-pill-${s.mood.toLowerCase()}`, text: s.mood })
              ),
              h('p', { class: 'cz-card-badge', text: CARD_BADGE }),
              linked && h('p', { class: 'cz-personal-chip', text: `Personal chart link: today’s ${s.planet} meets your birth chart` }),
              h('p', { class: 'cz-card-text', text: s.explanation }),
              h(
                'div',
                { class: 'cz-tickers', 'aria-label': `Illustrative ${s.sector} symbols (not ranked)` },
                s.symbols.map(sym => h('span', { class: 'cz-ticker', text: sym }))
              )
            );
          })
        );
        themesBox.replaceChildren(bar, grid);
      }
      async function loadThemes(dateStr) {
        const target = dateStr === undefined ? selectedDate : dateStr;
        const seq = ++themesSeq;
        themesBox.setAttribute('aria-busy', 'true');
        const query = target ? `?date=${encodeURIComponent(target)}` : '';
        try {
          const next = await api('/cosmic/themes' + query);
          if (!themesBox.isConnected || seq !== themesSeq) return false;
          selectedDate = target;
          themesData = next;
          drawThemes();
          return true;
        } catch (e) {
          if (!themesBox.isConnected || seq !== themesSeq) return false;
          themesBox.replaceChildren(
            errBox(e, async () => {
              if (await loadThemes(target)) drawHistoryRows();
            })
          );
          return false;
        } finally {
          if (seq === themesSeq) themesBox.setAttribute('aria-busy', 'false');
        }
      }

      /* ---- historical astrology insight records */
      async function loadHistory(days = historyDays) {
        const seq = ++historySeq;
        historyBox.setAttribute('aria-busy', 'true');
        try {
          const res = await api('/cosmic/history' + `?days=${encodeURIComponent(days)}`);
          if (!historyBox.isConnected || seq !== historySeq) return;
          historyDays = days;
          const rangeBar = h(
            'div',
            { class: 'cz-history-bar', role: 'group', 'aria-label': 'Historical window' },
            h('span', { class: 'dim', text: 'Window:' }),
            [7, 14, 30].map(n =>
              h('button', {
                class: `btn sm${n === historyDays ? ' pri' : ''}`,
                type: 'button',
                'aria-pressed': String(n === historyDays),
                text: `${n} days`,
                onclick: () => loadHistory(n),
              })
            )
          );
          const rows = res.records;
          const listWrap = h('div', { class: 'cz-history-list' });
          drawHistoryRows = () => {
            listWrap.replaceChildren(
              table(
                [
                  { h: 'Date (UTC)', f: r => fmtDate(r.date) },
                  { h: 'Sky mood', f: r => h('span', { class: `cz-pill cz-pill-${r.mood.toLowerCase()}`, text: r.mood }) },
                  { h: 'Moon', f: r => `${r.moon_sign} · ${r.moon_phase}` },
                  { h: 'Retrograde', f: r => (r.retrograde_bodies.length ? r.retrograde_bodies.join(', ') : 'None') },
                  { h: 'Top angle', f: r => r.top_aspect || 'None within 3°' },
                  {
                    h: 'Themes',
                    f: r =>
                      h('button', {
                        class: `btn sm${selectedDate === r.date ? ' pri' : ''}`,
                        type: 'button',
                        text: selectedDate === r.date ? 'Viewing' : 'Inspect themes',
                        onclick: async () => {
                          if (await loadThemes(r.date)) {
                            drawHistoryRows();
                            const el = document.getElementById('cz-themes');
                            if (el && el.scrollIntoView) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
                          }
                        },
                      }),
                  },
                ],
                rows,
                { label: 'Historical astrology insight records' }
              )
            );
          };
          drawHistoryRows();
          historyBox.replaceChildren(rangeBar, listWrap);
        } catch (e) {
          if (!historyBox.isConnected || seq !== historySeq) return;
          historyBox.replaceChildren(errBox(e, () => loadHistory(days)));
        } finally {
          if (seq === historySeq) historyBox.setAttribute('aria-busy', 'false');
        }
      }

      /* ---- the optional birth profile */
      function drawBirth() {
        if (!mine) {
          birthBox.replaceChildren(
            h('p', { text: 'You have not added birth details, and you do not need to. Everything else on this page works without them.' }),
            h('p', {
              class: 'dim',
              text: 'If you add them, this panel shows your birth chart, how today’s planets meet it, and which sector theme cards link to your active transits.',
            })
          );
          return;
        }
        const c = mine.chart,
          asc = c.ascendant,
          linked = mine.active_sectors || [];
        birthBox.replaceChildren(
          !c.exact_moment &&
            note(
              '',
              `Your birth moment is known to within ${c.uncertain_hours} hours, so some values below are given as possible signs or left as not known.`
            ),
          h('p', { class: 'cz-lead', text: `Sun in ${mine.sun_signs.join(' or ')}${asc ? `, ${asc.sign} rising` : ''}` }),
          asc
            ? asc.near_boundary &&
                h('p', {
                  class: 'dim',
                  text: 'Your rising sign is close to the edge of a sign. A few minutes’ difference in birth time could change it.',
                })
            : h('p', { class: 'dim', text: c.ascendant_missing }),
          linked.length
            ? h(
                'div',
                { class: 'cz-linked-wrap' },
                h('p', {
                  class: 'cz-why',
                  text: 'Sectors symbolically linked to your active transits today (highlighted above, not ranked):',
                }),
                h(
                  'div',
                  { class: 'cz-tickers' },
                  linked.map(sec => h('span', { class: 'cz-personal-chip', text: sec }))
                )
              )
            : null,
          table(
            [
              { h: 'Body', f: b => body(b.body) },
              { h: 'Sign', f: b => b.possible_signs.join(' or ') },
              { h: 'Degree', num: 1, f: b => deg(b.degree) },
              ...(asc ? [{ h: 'House', num: 1, f: b => b.house }] : []),
            ],
            c.bodies,
            { label: 'Your birth chart' }
          ),
          h('h3', { text: 'Today meets your chart' }),
          mine.transits.length
            ? h(
                'ul',
                { class: 'cz-list' },
                mine.transits.map(t => h('li', { text: t.text }))
              )
            : h('p', { class: 'dim', text: 'No close angles between today’s planets and your chart.' })
        );
      }
      function drawForm(profile) {
        const p = profile || {},
          msg = msgLine();
        const inp = (type, value, extra) =>
          h('input', { class: 'inp', type, value: value == null ? '' : value, autocomplete: 'off', ...extra });
        const zones = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
        if (p.timezone && !zones.includes(p.timezone)) zones.unshift(p.timezone);
        const f = {
          birth_date: inp('date', p.birth_date, { required: true, min: '1900-01-01', max: new Date().toISOString().slice(0, 10) }),
          birth_time: inp('time', p.birth_time),
          timezone: h(
            'select',
            { class: 'sel' },
            h('option', { value: '', text: 'I don’t know' }),
            zones.map(z => h('option', { value: z, text: z.replace(/_/g, ' '), selected: z === p.timezone }))
          ),
          birthplace: inp('text', p.birthplace, { maxlength: 80 }),
          latitude: inp('number', p.latitude, { step: 'any', min: -90, max: 90 }),
          longitude: inp('number', p.longitude, { step: 'any', min: -180, max: 180 }),
        };
        const consent = h('input', { type: 'checkbox', id: 'cz-consent', required: true });
        const save = h('button', { class: 'btn pri', type: 'submit', text: 'Save birth details' });
        const form = h(
          'form',
          {
            class: 'cz-form',
            onsubmit: async e => {
              e.preventDefault();
              msg.clear();
              const latEmpty = f.latitude.value === '',
                lonEmpty = f.longitude.value === '';
              if (latEmpty !== lonEmpty) {
                msg.err('Enter both latitude and longitude, or leave both blank.');
                return;
              }
              save.disabled = true;
              const num = el => (el.value === '' ? null : Number(el.value));
              try {
                const r = await api(
                  '/cosmic/profile',
                  {
                    consent: consent.checked,
                    profile: {
                      birth_date: f.birth_date.value,
                      birth_time: f.birth_time.value || null,
                      timezone: f.timezone.value || null,
                      birthplace: f.birthplace.value || null,
                      latitude: num(f.latitude),
                      longitude: num(f.longitude),
                    },
                  },
                  'PUT'
                );
                apply(r);
                say('Birth details saved.');
              } catch (x) {
                msg.err(x.message);
                save.disabled = false;
              }
            },
          },
          h('p', { text: 'Optional. Skip this and the rest of the page still works.' }),
          field('cz-date', 'Date of birth', f.birth_date, 'Gives your Sun sign and most planet signs.'),
          field('cz-time', 'Time of birth (optional)', f.birth_time, 'Needed for the rising sign, the houses and an exact Moon.'),
          field('cz-zone', 'Time zone of the birthplace (optional)', f.timezone, 'Turns the local birth time into a moment in the sky.'),
          field('cz-place', 'Birthplace (optional)', f.birthplace, 'A label for you. It is not looked up anywhere.'),
          h(
            'div',
            { class: 'cz-pair' },
            field('cz-lat', 'Latitude (optional)', f.latitude, 'North is positive. Needed for the rising sign.'),
            field('cz-lon', 'Longitude (optional)', f.longitude, 'East is positive. Needed for the rising sign.')
          ),
          h('label', { class: 'pc-chk cz-consent', for: 'cz-consent' }, consent, 'Store these details in a private file on this server'),
          h('p', {
            class: 'cz-why',
            text: 'They are used only on this page. They are not logged, not sent to anyone else and not part of workstation backups. Your chart is recalculated each time and never saved.',
          }),
          h('div', { class: 'row' }, save, profile && deleteControl()),
          msg
        );
        formBox.replaceChildren(h('div', { class: 'cz-done' }), form);
      }
      const say = text => formBox.querySelector('.cz-done').replaceChildren(h('p', { role: 'status', text })); // survives the redraw of the form
      function deleteControl() {
        const wrap = h('span', { class: 'cz-delete' });
        const ask = h('button', {
          class: 'btn',
          type: 'button',
          text: 'Delete birth details',
          onclick: () => {
            wrap.replaceChildren(h('span', { text: 'Delete for good? ' }), yes, no);
            yes.focus();
          },
        });
        const no = h('button', {
          class: 'btn',
          type: 'button',
          text: 'Keep them',
          onclick: () => {
            wrap.replaceChildren(ask);
            ask.focus();
          },
        });
        const yes = h('button', {
          class: 'btn',
          type: 'button',
          text: 'Yes, delete',
          onclick: async () => {
            yes.disabled = true;
            try {
              await api('/cosmic/profile', undefined, 'DELETE');
              store.set('ws.cosmicSign', null);
              apply({ profile: null, personal: null });
              say('Birth details deleted from this server and this browser.');
            } catch (x) {
              yes.disabled = false;
              wrap.append(h('span', { class: 'dn', role: 'alert', text: ' ' + x.message }));
            }
          },
        });
        wrap.append(ask);
        return wrap;
      }
      function apply(r) {
        mine = r.personal;
        drawBirth();
        drawForm(r.profile);
        if (sky) {
          drawWheel();
          drawToday();
        }
        drawThemes();
      }
      async function loadProfile() {
        try {
          const r = await api('/cosmic/profile');
          if (birthBox.isConnected) apply(r);
        } catch (e) {
          if (birthBox.isConnected) {
            birthBox.replaceChildren(errBox(e, loadProfile));
            formBox.replaceChildren(
              h('div', { class: 'cz-done' }),
              h('p', { text: 'If the saved details are damaged you can delete them and start again.' }),
              deleteControl()
            );
          }
        }
      }

      /* ---- watchlist themes: only when asked for */
      const themes = h('button', {
        class: 'btn',
        type: 'button',
        text: 'Show themes for my watchlist',
        onclick: async () => {
          themes.disabled = true;
          try {
            const w = await api('/cosmic/watchlist');
            watchBox.replaceChildren(
              !w.items.length
                ? h('p', { text: 'Your default watchlist is empty.' })
                : [
                    table(
                      [
                        { h: 'Symbol', f: i => i.symbol },
                        {
                          h: 'Theme',
                          f: i =>
                            i.text ||
                            h('span', {
                              class: 'dim',
                              text: 'Sector not loaded yet. Open this symbol in Research Workspace, then try again.',
                            }),
                        },
                      ],
                      w.items,
                      { label: 'Watchlist themes' }
                    ),
                    w.total > w.items.length &&
                      h('p', { class: 'dim', text: `Showing the first ${w.items.length} of ${w.total} symbols.` }),
                  ]
            );
          } catch (e) {
            watchBox.replaceChildren(
              errBox(e, () => {
                watchBox.replaceChildren(themes);
                themes.disabled = false;
              })
            );
          }
        },
      });
      watchBox.append(themes);

      await Promise.all([loadSky(), loadProfile(), loadThemes(), loadHistory(7)]);
    };
  };
})();
