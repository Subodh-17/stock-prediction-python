/* The interactive research chart (canvas, no library). */
'use strict';

/* ---------------------------------------------------------------- interactive research chart (canvas, no library) */
// Draws /api/v2/chart payloads exactly as served. The x axis is bar-indexed, so overnight, weekend and holiday breaks
// take no space and nothing is interpolated; indicator warm-up values are null and are not drawn; a bar that is still
// forming is drawn dashed and labelled. Panes: price (+ overlays), volume (own scale, only if the provider reports
// volume), RSI (0-100). Interaction: drag / Shift+arrows pan, wheel / + - zoom, arrows step a keyboard cursor through
// bars, double-click / 0 fits the whole range.
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const tParts = t => {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?/.exec(t || '');
  return m ? { y: +m[1], mo: +m[2], d: +m[3], hm: m[4] ? `${m[4]}:${m[5]}` : null } : null;
};
const tFull = t => {
  const p = tParts(t);
  return !p ? t || '' : `${p.d} ${MON[p.mo - 1]} ${p.y}${p.hm ? ' ' + p.hm : ''}`;
};
const indLabel = e =>
  e.type === 'bb' ? `BB ${e.params.period}, ${e.params.k}` : `${e.type === 'vma' ? 'Vol MA' : e.type.toUpperCase()} ${e.params.period}`;
const IND_COLORS = ['--c1', '--c2', '--c3', '--c4', '--c5', '--c6'];

function proChart(box, o = {}) {
  box.replaceChildren();
  box.classList.add('chart', 'pchart');
  const ohlc = h('div', { class: 'pc-ohlc' }),
    chips = h('div', { class: 'pc-chips' });
  const c = h('canvas', { role: 'img', tabindex: '0', 'aria-roledescription': 'interactive chart' });
  const tip = h('div', { class: 'tip' }),
    state = h('div', { class: 'pc-state', hidden: true });
  const busy = h('div', { class: 'pc-busy', role: 'status', hidden: true }),
    live = h('div', { class: 'sr', 'aria-live': 'polite' });
  const stage = h('div', { class: 'pc-stage' }, c, tip, state, busy),
    tableSlot = h('div');
  box.append(h('div', { class: 'pc-legend' }, ohlc, chips), stage, live, tableSlot);
  const S2 = { d: null, view: null, vs: 0, ve: 0, cur: null, my: null, drag: null, raf: 0, g: null };
  const ind = id => S2.d.indicators.find(e => e.id === id);
  const shown = e => e.status === 'ok' && !S2.view.hidden.has(e.id);
  const colorOf = e =>
    e.type === 'bb'
      ? css('--mut')
      : e.type === 'rsi'
      ? css('--info')
      : e.type === 'vma'
      ? css('--warn')
      : css(IND_COLORS[S2.view.colors[e.id] % IND_COLORS.length]);
  const nSlots = () => (!S2.d ? 0 : S2.d.bars.length + (S2.view.fc ? 1 : 0));

  const setView = (vs, ve) => {
    const N = nSlots(),
      span = Math.min(Math.max(ve - vs, Math.min(N, 8)), N);
    if (vs < 0) vs = 0;
    if (vs + span > N) vs = N - span;
    S2.vs = vs;
    S2.ve = vs + span;
    schedule();
  };
  const fit = () => {
    const N = nSlots(),
      w = (stage.clientWidth || 800) - 70,
      vis = Math.min(N, Math.max(40, Math.floor(w / 3)));
    setView(N - vis, N);
  };
  const zoom = (f, anchor) => {
    const span = S2.ve - S2.vs,
      a = anchor == null ? (S2.vs + S2.ve) / 2 : anchor,
      ns = span * f;
    setView(a - ((a - S2.vs) / span) * ns, a - ((a - S2.vs) / span) * ns + ns);
  };
  const pan = k => setView(S2.vs + k, S2.ve + k);
  const schedule = () => {
    if (!S2.raf)
      S2.raf = requestAnimationFrame(() => {
        S2.raf = 0;
        draw();
      });
  };

  function layout(w) {
    const d = S2.d,
      vol = S2.view.volume && d.summary.volume_reported,
      rsi = d.indicators.find(e => e.pane === 'rsi' && shown(e));
    const panes = [{ id: 'price', h: w < 640 ? 280 : 360 }];
    if (vol) panes.push({ id: 'volume', h: 78 });
    if (rsi) panes.push({ id: 'rsi', h: 100, e: rsi });
    let y = 6;
    for (const p of panes) {
      p.top = y;
      p.bot = y + p.h;
      y = p.bot + 8;
    }
    return { panes, H: y - 8 + 24, L: 6, R: 64, w };
  }
  function draw() {
    if (!S2.d || !box.isConnected) return;
    const d = S2.d,
      bars = d.bars,
      n = bars.length,
      fc = S2.view.fc,
      dpr = window.devicePixelRatio || 1,
      w = stage.clientWidth || 800;
    const g = (S2.g = layout(w));
    c.width = w * dpr;
    c.height = g.H * dpr;
    c.style.height = g.H + 'px';
    const x = c.getContext('2d');
    x.setTransform(dpr, 0, 0, dpr, 0, 0);
    x.clearRect(0, 0, w, g.H);
    const pw = w - g.L - g.R,
      sw = pw / (S2.ve - S2.vs),
      X = i => g.L + (i - S2.vs + 0.5) * sw;
    g.sw = sw;
    g.X = X;
    const i0 = Math.max(0, Math.floor(S2.vs)),
      i1 = Math.min(n - 1, Math.ceil(S2.ve) - 1);
    const fcVis = fc && n >= S2.vs && n < S2.ve,
      mono = '12px ' + css('--num'),
      line = css('--line'),
      mut = css('--mut');
    const green = css('--gain'),
      red = css('--loss'),
      bg = css('--panel') || css('--bg');
    const overlays = d.indicators.filter(e => e.pane === 'price' && shown(e));
    // ---- price scale from the visible window only
    let lo = Infinity,
      hi = -Infinity;
    for (let i = i0; i <= i1; i++) {
      lo = Math.min(lo, bars[i].l);
      hi = Math.max(hi, bars[i].h);
    }
    for (const e of overlays)
      for (const k in e.lines)
        for (let i = i0; i <= i1; i++) {
          const v = e.lines[k][i];
          if (v != null) {
            lo = Math.min(lo, v);
            hi = Math.max(hi, v);
          }
        }
    if (fcVis) {
      lo = Math.min(lo, fc.low ?? fc.price);
      hi = Math.max(hi, fc.high ?? fc.price);
    }
    if (!isFinite(lo)) return;
    const pad = (hi - lo) * 0.06 || Math.abs(hi) * 0.01 || 1;
    lo -= pad;
    hi += pad;
    const P = g.panes[0],
      Y = v => P.top + ((hi - v) / (hi - lo)) * P.h;
    P.lo = lo;
    P.hi = hi;
    P.Y = Y;
    x.font = mono;
    x.lineWidth = 1;
    x.strokeStyle = line;
    x.fillStyle = mut;
    x.textAlign = 'left';
    const dec = hi < 2 ? 4 : 2;
    for (const t of niceTicks(lo, hi, 6)) {
      const yy = Math.round(Y(t)) + 0.5;
      if (yy < P.top || yy > P.bot) continue;
      x.beginPath();
      x.moveTo(g.L, yy);
      x.lineTo(w - g.R, yy);
      x.stroke();
      x.fillText(nf(t, dec), w - g.R + 6, yy + 4);
    }
    // session / day separators for intraday (they mark real breaks; nothing is drawn inside them)
    if (d.intraday) {
      x.save();
      x.strokeStyle = line;
      x.setLineDash([2, 4]);
      for (let i = Math.max(1, i0); i <= i1; i++)
        if (bars[i].t.slice(0, 10) !== bars[i - 1].t.slice(0, 10)) {
          const xx = Math.round(g.L + (i - S2.vs) * sw) + 0.5;
          x.beginPath();
          x.moveTo(xx, g.panes[0].top);
          x.lineTo(xx, g.panes[g.panes.length - 1].bot);
          x.stroke();
        }
      x.restore();
    }
    // ---- Bollinger fill, then overlays under the price
    x.save();
    x.beginPath();
    x.rect(g.L, P.top, pw, P.h);
    x.clip();
    for (const e of overlays.filter(e => e.type === 'bb')) {
      const U = e.lines.upper,
        Lw = e.lines.lower;
      x.globalAlpha = 0.07;
      x.fillStyle = css('--info');
      let run = [];
      const flush = () => {
        if (run.length > 1) {
          x.beginPath();
          run.forEach((i, k) => (k ? x.lineTo(X(i), Y(U[i])) : x.moveTo(X(i), Y(U[i]))));
          for (let k = run.length - 1; k >= 0; k--) x.lineTo(X(run[k]), Y(Lw[run[k]]));
          x.closePath();
          x.fill();
        }
        run = [];
      };
      for (let i = Math.max(0, i0 - 1); i <= Math.min(n - 1, i1 + 1); i++) {
        if (U[i] == null || Lw[i] == null) flush();
        else run.push(i);
      }
      flush();
      x.globalAlpha = 1;
    }
    const path = (arr, col, dash, width, Yf) => {
      x.strokeStyle = col;
      x.lineWidth = width || 1.4;
      x.setLineDash(dash || []);
      x.beginPath();
      let pen = false;
      for (let i = Math.max(0, i0 - 1); i <= Math.min(n - 1, i1 + 1); i++) {
        const v = arr[i];
        if (v == null) {
          pen = false;
          continue;
        }
        pen ? x.lineTo(X(i), Yf(v)) : x.moveTo(X(i), Yf(v));
        pen = true;
      }
      x.stroke();
      x.setLineDash([]);
    };
    // ---- price
    const type = S2.view.type,
      cw = Math.max(1, Math.min(14, sw * 0.7)),
      partialAt = d.last_bar_partial ? n - 1 : -1;
    if (type === 'line') {
      path(
        bars.map(b => b.c),
        css('--acc'),
        null,
        1.8,
        Y
      );
    } else
      for (let i = i0; i <= i1; i++) {
        const b = bars[i],
          up = b.c >= b.o,
          col = up ? green : red,
          cx = Math.round(X(i)) + 0.5;
        x.strokeStyle = col;
        x.fillStyle = col;
        x.lineWidth = 1;
        x.setLineDash(i === partialAt ? [3, 2] : []);
        if (type === 'ohlc') {
          const t = Math.max(2, cw / 2);
          x.beginPath();
          x.moveTo(cx, Y(b.h));
          x.lineTo(cx, Y(b.l));
          x.moveTo(cx - t, Math.round(Y(b.o)) + 0.5);
          x.lineTo(cx, Math.round(Y(b.o)) + 0.5);
          x.moveTo(cx, Math.round(Y(b.c)) + 0.5);
          x.lineTo(cx + t, Math.round(Y(b.c)) + 0.5);
          x.stroke();
        } else {
          x.beginPath();
          x.moveTo(cx, Y(b.h));
          x.lineTo(cx, Y(b.l));
          x.stroke();
          const top = Y(Math.max(b.o, b.c)),
            hh = Math.max(1, Math.abs(Y(b.o) - Y(b.c)));
          if ((up || i === partialAt) && cw > 2) {
            x.fillStyle = bg;
            x.fillRect(cx - cw / 2, top, cw, hh);
            x.strokeRect(cx - cw / 2, top, cw, hh);
          } else x.fillRect(cx - cw / 2, top, cw, hh);
        } // up = hollow, down = filled: direction is not colour-only
        x.setLineDash([]);
      }
    for (const e of overlays) {
      const col = colorOf(e);
      if (e.type === 'bb') {
        path(e.lines.upper, col, [4, 3], 1.1, Y);
        path(e.lines.lower, col, [4, 3], 1.1, Y);
        path(e.lines.middle, col, [1, 3], 1, Y);
      } else path(e.lines.value, col, e.type === 'ema' ? [6, 3] : null, 1.5, Y);
    }
    if (fcVis) {
      // MODEL ESTIMATE in its own slot to the right of the last observed bar: dashed whisker + open diamond, never a candle
      const fx = Math.round(X(n)) + 0.5,
        dv = Math.round(g.L + (n - S2.vs) * sw) + 0.5;
      x.strokeStyle = mut;
      x.setLineDash([2, 4]);
      x.beginPath();
      x.moveTo(dv, P.top);
      x.lineTo(dv, P.bot);
      x.stroke();
      x.strokeStyle = css('--acc');
      x.lineWidth = 1.6;
      x.setLineDash([5, 3]);
      if (fc.low != null) {
        x.beginPath();
        x.moveTo(fx, Y(fc.high));
        x.lineTo(fx, Y(fc.low));
        x.stroke();
      }
      x.setLineDash([]);
      const py = Y(fc.price),
        r = 6;
      x.beginPath();
      x.moveTo(fx, py - r);
      x.lineTo(fx + r, py);
      x.lineTo(fx, py + r);
      x.lineTo(fx - r, py);
      x.closePath();
      x.fillStyle = bg;
      x.fill();
      x.stroke();
    }
    x.restore();
    // ---- lower panes
    for (const p of g.panes.slice(1)) {
      x.strokeStyle = line;
      x.beginPath();
      x.moveTo(g.L, p.top - 4.5);
      x.lineTo(w - g.R, p.top - 4.5);
      x.stroke();
      x.fillStyle = mut;
      x.font = mono;
      x.textAlign = 'left';
      if (p.id === 'volume') {
        let vmax = 0;
        for (let i = i0; i <= i1; i++) vmax = Math.max(vmax, bars[i].v || 0);
        const vm = d.indicators.find(e => e.pane === 'volume' && shown(e));
        if (vm) for (let i = i0; i <= i1; i++) vmax = Math.max(vmax, vm.lines.value[i] || 0);
        vmax = vmax || 1;
        p.lo = 0;
        p.hi = vmax;
        p.Y = v => p.bot - (v / vmax) * (p.h - 4);
        for (let i = i0; i <= i1; i++) {
          const b = bars[i];
          if (b.v == null) continue;
          x.globalAlpha = 0.5;
          x.fillStyle = b.c >= b.o ? green : red;
          const hh = (b.v / vmax) * (p.h - 4);
          x.fillRect(Math.round(X(i) - cw / 2), p.bot - hh, Math.max(1, cw), hh);
        }
        x.globalAlpha = 1;
        if (vm) path(vm.lines.value, colorOf(vm), null, 1.3, p.Y);
        const vw = x.measureText('Vol').width;
        x.globalAlpha = 0.85;
        x.fillStyle = bg;
        x.fillRect(g.L + 1, p.top, vw + 6, 14);
        x.globalAlpha = 1;
        x.fillStyle = mut;
        x.fillText('Vol', g.L + 4, p.top + 11);
        x.fillText(big(vmax), w - g.R + 6, p.top + 10);
        x.fillText('0', w - g.R + 6, p.bot);
      } else {
        p.lo = 0;
        p.hi = 100;
        p.Y = v => p.top + ((100 - v) / 100) * p.h;
        x.save();
        x.setLineDash([3, 3]);
        [30, 70].forEach(v => {
          x.beginPath();
          x.moveTo(g.L, Math.round(p.Y(v)) + 0.5);
          x.lineTo(w - g.R, Math.round(p.Y(v)) + 0.5);
          x.stroke();
          x.fillText(v, w - g.R + 6, p.Y(v) + 4);
        });
        x.restore();
        x.save();
        x.beginPath();
        x.rect(g.L, p.top, pw, p.h);
        x.clip();
        path(p.e.lines.value, colorOf(p.e), null, 1.4, p.Y);
        x.restore();
        x.fillStyle = mut;
        x.fillText(indLabel(p.e), g.L + 4, p.top + 11);
      }
    }
    // ---- time axis: labels attached to absolute bar indices, so they move with the bars while panning
    const last = g.panes[g.panes.length - 1],
      k = Math.max(1, Math.ceil(84 / sw));
    x.fillStyle = mut;
    x.font = mono;
    x.textAlign = 'center';
    let prev = null;
    for (let i = Math.ceil(i0 / k) * k; i <= i1; i += k) {
      const p = tParts(bars[i].t);
      if (!p) continue;
      const lab = d.intraday
        ? prev && prev.d === p.d && prev.mo === p.mo
          ? p.hm
          : `${p.d} ${MON[p.mo - 1]}`
        : d.timeframe === '1w'
        ? `${MON[p.mo - 1]} ${p.y}`
        : prev && prev.y !== p.y
        ? String(p.y)
        : `${p.d} ${MON[p.mo - 1]}`;
      const xx = X(i);
      if (xx > g.L + 20 && xx < w - g.R - 20) x.fillText(lab, xx, last.bot + 16);
      prev = p;
    }
    // ---- crosshair
    if (S2.cur != null && S2.cur >= S2.vs && S2.cur < S2.ve) {
      const cx = Math.round(X(S2.cur)) + 0.5;
      x.save();
      x.strokeStyle = mut;
      x.setLineDash([3, 3]);
      x.beginPath();
      x.moveTo(cx, g.panes[0].top);
      x.lineTo(cx, last.bot);
      x.stroke();
      const pane = S2.my == null ? null : g.panes.find(p => S2.my >= p.top && S2.my <= p.bot);
      if (pane && pane.Y) {
        const yy = Math.round(S2.my) + 0.5,
          v = pane.lo + ((pane.bot - S2.my) / (pane.bot - pane.top)) * (pane.hi - pane.lo);
        x.beginPath();
        x.moveTo(g.L, yy);
        x.lineTo(w - g.R, yy);
        x.stroke();
        x.setLineDash([]);
        const txt = pane.id === 'volume' ? big(v) : nf(v, pane.id === 'rsi' ? 1 : dec);
        x.fillStyle = css('--raise');
        x.fillRect(w - g.R + 1, yy - 9, g.R - 2, 18);
        x.fillStyle = css('--tx');
        x.textAlign = 'left';
        x.fillText(txt, w - g.R + 5, yy + 4);
      }
      const tt = S2.cur < n ? tFull(bars[S2.cur].t) : 'next trading day (model)';
      x.setLineDash([]);
      x.font = mono;
      const tw = x.measureText(tt).width + 12,
        tx = Math.min(Math.max(g.L, cx - tw / 2), w - g.R - tw);
      x.fillStyle = css('--raise');
      x.fillRect(tx, last.bot + 4, tw, 18);
      x.fillStyle = css('--tx');
      x.textAlign = 'left';
      x.fillText(tt, tx + 6, last.bot + 16);
      x.restore();
    }
    readout();
  }
  function readout() {
    const d = S2.d,
      bars = d.bars,
      n = bars.length,
      i = S2.cur == null || S2.cur >= n + (S2.view.fc ? 1 : 0) ? n - 1 : S2.cur;
    if (i >= n) {
      const fc = S2.view.fc;
      ohlc.replaceChildren(
        h('b', { text: 'Model estimate (not an observation)' }),
        ` next trading day after ${fc.asOf}: ${nf(fc.price)}`,
        fc.low != null ? ` · interval ${nf(fc.low)} – ${nf(fc.high)}` : ' · interval unavailable'
      );
      tip.textContent = `MODEL ESTIMATE (not observed)\nnext trading day after ${fc.asOf}\n${nf(fc.price)}${
        fc.low != null ? `\ninterval ${nf(fc.low)} – ${nf(fc.high)}` : ''
      }`;
      return chipValues(null);
    }
    const b = bars[i],
      pc = i > 0 ? bars[i - 1].c : null,
      ch = pc ? (b.c / pc - 1) * 100 : null,
      [cls, gl] = dir(ch || 0),
      partial = d.last_bar_partial && i === n - 1;
    ohlc.replaceChildren(
      h('b', { text: tFull(b.t) }),
      partial ? h('span', { class: 'tag no', text: 'forming' }) : '',
      ' O ',
      h('span', { class: 'num', text: nf(b.o, 2) }),
      ' H ',
      h('span', { class: 'num', text: nf(b.h, 2) }),
      ' L ',
      h('span', { class: 'num', text: nf(b.l, 2) }),
      ' C ',
      h('span', { class: 'num', text: nf(b.c, 2) }),
      ch != null ? h('span', { class: cls }, ' ', gl, ' ', pct(ch)) : '',
      ' Vol ',
      h('span', { class: 'num', text: b.v == null ? 'n/a' : big(b.v) })
    );
    tip.textContent = `${tFull(b.t)}${partial ? ' (forming)' : ''}\nO ${nf(b.o)}  H ${nf(b.h)}\nL ${nf(b.l)}  C ${nf(b.c)}${
      ch != null ? `\nvs prev bar ${pct(ch)}` : ''
    }\nVol ${b.v == null ? 'n/a' : big(b.v)}`;
    chipValues(i);
  }
  function chipValues(i) {
    chips.querySelectorAll('[data-ind]').forEach(el => {
      const e = ind(el.dataset.ind),
        v = el.querySelector('.v');
      if (!e || !v) return;
      if (e.status !== 'ok') {
        v.textContent = `needs ${e.bars_needed} bars, have ${e.bars_available}`;
        return;
      }
      const at = k => (i == null ? null : e.lines[k][i]);
      v.textContent =
        e.type === 'bb'
          ? at('upper') == null
            ? '—'
            : `${nf(at('upper'))} / ${nf(at('middle'))} / ${nf(at('lower'))}`
          : at('value') == null
          ? '—'
          : e.type === 'vma'
          ? big(at('value'))
          : nf(at('value'), e.type === 'rsi' ? 1 : 2);
      v.title = at(e.type === 'bb' ? 'upper' : 'value') == null ? `No value: the first ${e.bars_needed} bars are warm-up` : '';
    });
  }
  function renderChips() {
    chips.replaceChildren(
      ...S2.d.indicators.map(e => {
        const hid = S2.view.hidden.has(e.id),
          lab = indLabel(e);
        return h(
          'span',
          { class: 'pc-chip' + (hid || e.status !== 'ok' ? ' off' : ''), 'data-ind': e.id },
          h('i', {
            class: 'sw',
            style: `border-color:${colorOf(e)};${e.type === 'ema' || e.type === 'bb' ? 'border-top-style:dashed' : ''}`,
          }),
          lab,
          ' ',
          h('span', { class: 'v num' }),
          e.status === 'ok'
            ? h('button', {
                type: 'button',
                class: 'pc-x',
                'aria-pressed': String(!hid),
                'aria-label': `${hid ? 'Show' : 'Hide'} ${lab}`,
                title: hid ? 'Show' : 'Hide',
                text: hid ? '○' : '◉',
                onclick: () => o.onToggle && o.onToggle(e.id),
              })
            : '',
          h('button', {
            type: 'button',
            class: 'pc-x',
            'aria-label': `Remove ${lab}`,
            title: 'Remove',
            text: '×',
            onclick: () => o.onRemove && o.onRemove(e.id),
          })
        );
      })
    );
  }
  // ---- pointer / wheel / keyboard
  const idxAt = px => {
    const g = S2.g;
    if (!g) return null;
    const i = Math.floor((px - g.L) / g.sw + S2.vs);
    return i >= 0 && i < nSlots() ? i : null;
  };
  const placeTip = (px, py) => {
    if (!S2.d || S2.cur == null || S2.drag) return;
    const r = stage.getBoundingClientRect();
    tip.style.display = 'block';
    const tw = tip.offsetWidth || 170,
      th = tip.offsetHeight || 90;
    tip.style.left = (px + 16 + tw > r.width ? Math.max(0, px - tw - 16) : px + 16) + 'px';
    tip.style.top = Math.max(4, Math.min(py - th / 2, r.height - th - 4)) + 'px';
  };
  c.addEventListener('pointermove', ev => {
    if (!S2.d) return;
    const r = c.getBoundingClientRect(),
      px = ev.clientX - r.left,
      py = ev.clientY - r.top;
    if (S2.drag) {
      const dx = px - S2.drag.x;
      if (Math.abs(dx) > 3) S2.drag.moved = true;
      setView(S2.drag.vs - dx / S2.g.sw, S2.drag.ve - dx / S2.g.sw);
    }
    S2.cur = idxAt(px);
    S2.my = py;
    schedule();
    if (S2.cur == null || S2.drag) tip.style.display = 'none';
    else requestAnimationFrame(() => placeTip(px, py));
  });
  c.addEventListener('pointerleave', () => {
    if (S2.drag) return;
    S2.cur = null;
    S2.my = null;
    tip.style.display = 'none';
    schedule();
  });
  c.addEventListener('pointerdown', ev => {
    if (!S2.d || ev.button !== 0) return;
    S2.drag = { x: ev.clientX - c.getBoundingClientRect().left, vs: S2.vs, ve: S2.ve, moved: false };
    c.setPointerCapture(ev.pointerId);
    c.classList.add('grab');
  });
  const endDrag = () => {
    S2.drag = null;
    c.classList.remove('grab');
  };
  c.addEventListener('pointerup', endDrag);
  c.addEventListener('pointercancel', endDrag);
  c.addEventListener('dblclick', () => {
    if (S2.d) fit();
  });
  c.addEventListener(
    'wheel',
    ev => {
      if (!S2.d) return;
      ev.preventDefault();
      const r = c.getBoundingClientRect();
      zoom(ev.deltaY > 0 ? 1.15 : 1 / 1.15, idxAt(ev.clientX - r.left));
    },
    { passive: false }
  );
  let liveT = 0;
  const announce = () => {
    clearTimeout(liveT);
    liveT = setTimeout(() => {
      live.textContent = ohlc.textContent;
    }, 250);
  };
  c.addEventListener('keydown', ev => {
    if (!S2.d || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const n = nSlots(),
      span = S2.ve - S2.vs,
      k = ev.key;
    let used = true;
    if ((k === 'ArrowLeft' || k === 'ArrowRight') && ev.shiftKey) pan((k === 'ArrowLeft' ? -1 : 1) * Math.max(1, Math.round(span * 0.15)));
    else if (k === 'ArrowLeft' || k === 'ArrowRight' || k === 'Home' || k === 'End') {
      const base = S2.cur == null ? Math.min(n - 1, Math.ceil(S2.ve) - 1) : S2.cur;
      S2.cur = k === 'Home' ? 0 : k === 'End' ? n - 1 : Math.max(0, Math.min(n - 1, base + (k === 'ArrowLeft' ? -1 : 1)));
      S2.my = null;
      if (S2.cur < S2.vs) setView(S2.cur, S2.cur + span);
      else if (S2.cur >= S2.ve) setView(S2.cur - span + 1, S2.cur + 1);
      else schedule();
      const g = S2.g;
      if (g) requestAnimationFrame(() => placeTip(g.X(S2.cur), g.panes[0].top + g.panes[0].h / 2));
      announce();
    } else if (k === '+' || k === '=') zoom(1 / 1.25, S2.cur);
    else if (k === '-' || k === '_') zoom(1.25, S2.cur);
    else if (k === '0') fit();
    else if (k === 'Escape') {
      S2.cur = null;
      tip.style.display = 'none';
      schedule();
    } else used = false;
    if (used) {
      ev.preventDefault();
      ev.stopPropagation();
    }
  });
  c.addEventListener('blur', () => {
    tip.style.display = 'none';
  });
  const ro = new ResizeObserver(() => {
    if (!box.isConnected) {
      ro.disconnect();
      return;
    }
    schedule();
  });
  ro.observe(stage);
  c.redraw = schedule;

  return {
    setData(d, view, keepView) {
      // view: {type, volume, hidden:Set, colors:{id:i}, fc}
      const prevN = nSlots();
      S2.d = d;
      S2.view = view;
      state.hidden = true;
      c.hidden = false;
      if (!keepView || nSlots() !== prevN) fit();
      else schedule();
      const bars = d.bars,
        first = bars[0].t,
        lastT = bars[bars.length - 1].t;
      c.setAttribute(
        'aria-label',
        `${d.timeframe_label} ${view.type === 'line' ? 'line' : view.type === 'ohlc' ? 'OHLC bar' : 'candlestick'} chart for ${symLabel(
          d.instrument
        )}, ${bars.length} bars from ${tFull(first)} to ${tFull(lastT)}, exchange time (${d.timezone})${
          d.last_bar_partial ? '; the newest bar is still forming' : ''
        }${
          view.fc ? '; the dashed marker after the last bar is a model estimate for the next trading day, not an observation' : ''
        }. Arrow keys step through bars, plus and minus zoom.`
      );
      renderChips();
      tableSlot.replaceChildren();
      const vis = d.indicators.filter(e => e.status === 'ok');
      dataTable(
        tableSlot,
        `${d.timeframe_label} bars for ${symLabel(d.instrument)} (${d.timezone})`,
        ['Time', 'Open', 'High', 'Low', 'Close', 'Volume', ...vis.map(indLabel)],
        () =>
          bars.map((b, i) => [
            tFull(b.t),
            nf(b.o),
            nf(b.h),
            nf(b.l),
            nf(b.c),
            b.v == null ? 'n/a' : big(b.v),
            ...vis.map(e => {
              const v = e.lines[e.type === 'bb' ? 'middle' : 'value'][i];
              return v == null ? 'n/a' : nf(v, 2);
            }),
          ])
      );
    },
    setState(node) {
      S2.d = null;
      c.hidden = true;
      tip.style.display = 'none';
      chips.replaceChildren();
      ohlc.replaceChildren();
      tableSlot.replaceChildren();
      state.replaceChildren(node);
      state.hidden = false;
    },
    setBusy(on, text) {
      busy.hidden = !on;
      box.setAttribute('aria-busy', on ? 'true' : 'false');
      busy.replaceChildren(h('span', { class: 'spin' }), text || 'Loading…');
    },
    zoomIn() {
      if (S2.d) zoom(1 / 1.25);
    },
    zoomOut() {
      if (S2.d) zoom(1.25);
    },
    fit() {
      if (S2.d) fit();
    },
    hasData: () => !!S2.d,
  };
}
