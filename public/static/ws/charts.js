/* Line, histogram and candle charts on a canvas. */
'use strict';

/* ---------------------------------------------------------------- charts (canvas) */
function mount(box, height) {
  box.replaceChildren();
  const c = h('canvas', { role: 'img', tabindex: '0' }),
    tip = h('div', { class: 'tip' });
  box.append(c, tip);
  box.classList.add('chart');
  const fit = () => {
    const dpr = window.devicePixelRatio || 1,
      w = box.clientWidth || 600;
    c.width = w * dpr;
    c.height = height * dpr;
    c.style.height = height + 'px';
    const x = c.getContext('2d');
    x.setTransform(dpr, 0, 0, dpr, 0, 0);
    return [x, w, height];
  };
  return { c, tip, fit };
}
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const ink = c => c.replace(/^var\((.+)\)$/, (_, n) => css(n)); // chart options name a colour as 'var(--acc)' so a redraw follows the theme
function niceTicks(lo, hi, n = 5) {
  if (!(hi > lo)) {
    hi = lo + 1;
  }
  const step0 = (hi - lo) / n,
    mag = Math.pow(10, Math.floor(Math.log10(step0))),
    r = step0 / mag;
  const step = (r < 1.5 ? 1 : r < 3 ? 2 : r < 7 ? 5 : 10) * mag,
    out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(v);
  return out;
}
function axes(x, w, ht, L, R, T, B, lo, hi, labels, yf) {
  x.strokeStyle = css('--line');
  x.fillStyle = css('--mut');
  x.font = '12px ' + css('--num');
  x.lineWidth = 1;
  x.textAlign = 'right';
  const y = v => T + ((hi - v) / (hi - lo)) * (ht - T - B);
  for (const t of niceTicks(lo, hi)) {
    const yy = Math.round(y(t)) + 0.5;
    x.beginPath();
    x.moveTo(L, yy);
    x.lineTo(w - R, yy);
    x.stroke();
    x.fillText(yf(t), L - 6, yy + 4);
  }
  // Width-aware tick count: a 10-character date label needs ~70px, so narrow (phone) charts get fewer
  // labels instead of overlapping into an unreadable run of text.
  const n = labels.length,
    fitK = Math.max(2, Math.floor((w - L - R) / 78)),
    k = Math.min(6, n, fitK);
  for (let i = 0; i < k; i++) {
    const idx = k === 1 ? 0 : Math.round((i * (n - 1)) / (k - 1));
    x.textAlign = i === 0 ? 'left' : i === k - 1 ? 'right' : 'center'; // edge labels stay inside the canvas
    x.fillText(String(labels[idx]).slice(0, 16), L + (w - L - R) * (n === 1 ? 0.5 : idx / (n - 1)), ht - 6);
  }
  return y;
}
function hover(m, labels, textFor, xOf) {
  const move = ev => {
    const r = m.c.getBoundingClientRect(),
      px = ev.clientX - r.left,
      i = xOf(px);
    if (i == null) {
      m.tip.style.display = 'none';
      return;
    }
    m.tip.textContent = textFor(i);
    m.tip.style.display = 'block';
    m.tip.style.left = Math.min(px + 12, r.width - 170) + 'px';
    m.tip.style.top = '8px';
  };
  m.c.onmousemove = move;
  m.c.onmouseleave = () => {
    m.tip.style.display = 'none';
  };
}
function lineChart(box, o) {
  // o: {labels, series:[{name,color,data,dash,width,area}], ranges:[{i,lo,hi,name,color}], yFmt, markers:[{i,y,glyph,color,title}], height}
  // `ranges` draws a vertical interval (e.g. a prediction interval at the forecast step). A one-point line
  // series cannot be stroked, so intervals must never be passed as `series` -- they would sit in the legend
  // while drawing nothing.
  const m = mount(box, o.height || 260);
  m.c.setAttribute('aria-label', o.aria || 'Line chart');
  const ranges = (o.ranges || []).filter(r => r && isFinite(r.lo) && isFinite(r.hi));
  const yf = o.yFmt || (v => nf(v, 2));
  let L = 62;
  const R = ranges.length ? 26 : 12,
    T = 10,
    B = 24,
    n = o.labels.length; // room for a whisker at the last step
  const draw = () => {
    const [x, w, ht] = m.fit();
    x.clearRect(0, 0, w, ht);
    let lo = Infinity,
      hi = -Infinity;
    for (const s of o.series)
      for (const v of s.data)
        if (v != null && isFinite(v)) {
          lo = Math.min(lo, v);
          hi = Math.max(hi, v);
        }
    for (const r of ranges) {
      lo = Math.min(lo, r.lo);
      hi = Math.max(hi, r.hi);
    }
    if (!isFinite(lo)) return;
    const pad = (hi - lo) * 0.06 || 1;
    lo -= pad;
    hi += pad;
    if (o.zero != null) {
      hi = Math.max(hi, o.zero);
      lo = Math.min(lo, o.zero);
    }
    x.font = '12px ' + css('--num');
    L = Math.max(62, Math.ceil(Math.max(...niceTicks(lo, hi).map(t => x.measureText(yf(t)).width))) + 16); // margin fits the widest tick label
    const y = axes(x, w, ht, L, R, T, B, lo, hi, o.labels, yf),
      xs = i => L + (w - L - R) * (n <= 1 ? 0.5 : i / (n - 1));
    if (o.zero != null) {
      x.strokeStyle = css('--line2');
      x.setLineDash([4, 3]);
      x.beginPath();
      x.moveTo(L, y(o.zero));
      x.lineTo(w - R, y(o.zero));
      x.stroke();
      x.setLineDash([]);
    }
    for (const s of o.series) {
      x.strokeStyle = ink(s.color);
      x.lineWidth = s.width || 1.6;
      x.setLineDash(s.dash || []);
      x.beginPath();
      let pen = false;
      s.data.forEach((v, i) => {
        if (v == null || !isFinite(v)) {
          pen = false;
          return;
        }
        pen ? x.lineTo(xs(i), y(v)) : x.moveTo(xs(i), y(v));
        pen = true;
      });
      x.stroke();
      x.setLineDash([]);
      if (s.area) {
        x.lineTo(xs(n - 1), y(o.zero ?? lo));
        x.lineTo(xs(0), y(o.zero ?? lo));
        x.closePath();
        x.globalAlpha = 0.18;
        x.fillStyle = ink(s.color);
        x.fill();
        x.globalAlpha = 1;
      }
    }
    for (const r of ranges) {
      // shaded band + whisker with end caps, so the interval reads without colour
      const cx = xs(r.i),
        half = Math.max(5, Math.min(12, ((w - L - R) / Math.max(n, 1)) * 0.35)),
        yt = y(r.hi),
        yb = y(r.lo);
      x.globalAlpha = 0.16;
      x.fillStyle = ink(r.color);
      x.fillRect(cx - half, yt, half * 2, yb - yt);
      x.globalAlpha = 1;
      x.strokeStyle = ink(r.color);
      x.lineWidth = 1.5;
      x.setLineDash([]);
      x.beginPath();
      x.moveTo(cx, yt);
      x.lineTo(cx, yb);
      x.moveTo(cx - half, yt);
      x.lineTo(cx + half, yt);
      x.moveTo(cx - half, yb);
      x.lineTo(cx + half, yb);
      x.stroke();
    }
    for (const mk of o.markers || []) {
      x.fillStyle = ink(mk.color);
      x.font = '12px ' + css('--sans');
      x.textAlign = 'center';
      const on = !'▲▼'.includes(mk.glyph);
      x.textBaseline = on ? 'middle' : 'alphabetic'; // a point marker sits on its value; trade arrows sit beside it
      x.fillText(mk.glyph, xs(mk.i), y(mk.y) + (on ? 0 : mk.glyph === '▲' ? 14 : -6));
      x.textBaseline = 'alphabetic';
    }
    const rangeAt = i => ranges.filter(r => r.i === i).map(r => `${r.name}: ${yf(r.lo)} – ${yf(r.hi)}`);
    hover(
      m,
      o.labels,
      i => [o.labels[i], ...o.series.map(s => `${s.name}: ${s.data[i] == null ? '—' : yf(s.data[i])}`), ...rangeAt(i)].join('\n'),
      px => {
        const i = Math.round(((px - L) / (w - L - R)) * (n - 1));
        return i >= 0 && i < n ? i : null;
      }
    );
  };
  draw();
  m.c.redraw = draw;
  new ResizeObserver(draw).observe(box);
  box.prepend(
    h(
      'div',
      { class: 'legend' },
      o.series.map(s =>
        h(
          'span',
          {},
          h('i', {
            class: 'sw',
            style: `border-color:${s.color};${s.dash ? `border-top-style:${s.dash[0] < 3 ? 'dotted' : 'dashed'}` : ''}`,
          }),
          s.name
        )
      ),
      ranges.map(r => h('span', {}, h('i', { class: 'sw sw-range', style: `border-color:${r.color};background:${r.color}` }), r.name))
    )
  );
  const rangeCols = ranges.map(r => r.name);
  dataTable(
    box,
    o.aria || 'Chart data',
    ['Date', ...o.series.map(s => s.name), ...rangeCols],
    o.labels.map((l, i) => [
      l,
      ...o.series.map(s => (s.data[i] == null ? 'n/a' : yf(s.data[i]))),
      ...ranges.map(r => (r.i === i ? `${yf(r.lo)} – ${yf(r.hi)}` : 'n/a')),
    ])
  );
}
function histChart(box, values, o = {}) {
  const m = mount(box, o.height || 200);
  m.c.setAttribute('aria-label', o.aria || 'Histogram');
  const nb = 24,
    lo = Math.min(...values),
    hi = Math.max(...values),
    bw = (hi - lo) / nb || 1,
    bins = Array(nb).fill(0);
  values.forEach(v => bins[Math.min(nb - 1, Math.floor((v - lo) / bw))]++);
  const draw = () => {
    const [x, w, ht] = m.fit();
    x.clearRect(0, 0, w, ht);
    const mx = Math.max(...bins),
      y = axes(x, w, ht, 40, 10, 8, 24, 0, mx * 1.05, [nf(lo, 2), '', '', '', '', nf(hi, 2)], v => nf(v, 0));
    const bwp = (w - 50) / nb;
    bins.forEach((c, i) => {
      x.fillStyle = css('--info');
      x.fillRect(40 + i * bwp + 1, y(c), bwp - 2, y(0) - y(c));
    });
    if (lo < 0 && hi > 0) {
      const zx = 40 + ((0 - lo) / (hi - lo)) * (w - 50);
      x.strokeStyle = css('--acc');
      x.beginPath();
      x.moveTo(zx, 8);
      x.lineTo(zx, ht - 24);
      x.stroke();
    }
    hover(
      m,
      [],
      i => `${nf(lo + i * bw, 2)} to ${nf(lo + (i + 1) * bw, 2)}\ncount ${bins[i]}`,
      px => {
        const i = Math.floor((px - 40) / bwp);
        return i >= 0 && i < nb ? i : null;
      }
    );
  };
  draw();
  m.c.redraw = draw;
  new ResizeObserver(draw).observe(box);
  dataTable(
    box,
    o.aria || 'Histogram',
    ['Bin (from to)', 'Count'],
    bins.map((c, i) => [`${nf(lo + i * bw, 3)} to ${nf(lo + (i + 1) * bw, 3)}`, String(c)])
  );
}
function candleChart(box, hist, opt) {
  // real OHLCV only; up = hollow, down = filled
  const bars = (hist && hist.bars) || [];
  if (!bars.length) {
    box.replaceChildren(empty('No historical bars', 'The provider returned no daily bars for this range.'));
    return;
  }
  const ind = hist.indicators.series,
    m = mount(box, opt.rsi ? 470 : 400);
  m.c.setAttribute(
    'aria-label',
    `Candlestick chart, ${bars.length} daily bars from ${bars[0].t} to ${bars[bars.length - 1].t}${
      opt.forecast ? '; a dashed marker to the right is a model estimate for the next trading day, not an observation' : ''
    }`
  );
  const draw = () => {
    const [x, w, ht] = m.fit();
    x.clearRect(0, 0, w, ht);
    const L = 62,
      R = 12,
      T = 8,
      B = 24,
      n = bars.length;
    const rsiH = opt.rsi ? 70 : 0,
      volH = 64,
      pB = ht - B - volH - rsiH - 8;
    let lo = Infinity,
      hi = -Infinity;
    bars.forEach(b => {
      lo = Math.min(lo, b.l);
      hi = Math.max(hi, b.h);
    });
    const fc = opt.forecast,
      FW = fc ? 56 : 0; // fixed-pixel zone for the model estimate, independent of how many bars there are
    if (fc) {
      lo = Math.min(lo, fc.low ?? fc.price);
      hi = Math.max(hi, fc.high ?? fc.price);
    }
    if (opt.bb)
      ind.bb_upper.concat(ind.bb_lower).forEach(v => {
        if (v != null) {
          lo = Math.min(lo, v);
          hi = Math.max(hi, v);
        }
      });
    const pad = (hi - lo) * 0.04;
    lo -= pad;
    hi += pad;
    const y = axes(
      x,
      w,
      ht,
      L,
      R + FW,
      T,
      ht - pB,
      lo,
      hi,
      bars.map(b => b.t),
      v => nf(v, 2)
    ); // price pane ends at pB; gridlines stop before the forecast zone
    const step = (w - L - R - FW) / n,
      cw = Math.max(1, Math.min(10, step * 0.68)),
      xs = i => L + step * (i + 0.5);
    const green = css('--gain'),
      red = css('--loss');
    bars.forEach((b, i) => {
      const up = b.c >= b.o,
        col = up ? green : red,
        cx = Math.round(xs(i)) + 0.5;
      x.strokeStyle = col;
      x.fillStyle = col;
      x.lineWidth = 1;
      x.beginPath();
      x.moveTo(cx, y(b.h));
      x.lineTo(cx, y(b.l));
      x.stroke();
      const top = y(Math.max(b.o, b.c)),
        hh = Math.max(1, Math.abs(y(b.o) - y(b.c)));
      if (up && cw > 2) {
        x.fillStyle = css('--bg');
        x.fillRect(cx - cw / 2, top, cw, hh);
        x.strokeRect(cx - cw / 2, top, cw, hh);
      } else x.fillRect(cx - cw / 2, top, cw, hh);
    });
    if (fc) {
      // MODEL ESTIMATE, not an observation: dashed whisker + open diamond, right of a divider, never a candle
      const fx = Math.round(L + n * step + FW * 0.6) + 0.5,
        dv = Math.round(L + n * step + 6) + 0.5;
      x.save();
      x.strokeStyle = css('--mut');
      x.setLineDash([2, 4]);
      x.beginPath();
      x.moveTo(dv, T);
      x.lineTo(dv, pB);
      x.stroke();
      x.strokeStyle = css('--acc');
      x.lineWidth = 1.6;
      x.setLineDash([5, 3]);
      if (fc.low != null) {
        x.beginPath();
        x.moveTo(fx, y(fc.high));
        x.lineTo(fx, y(fc.low));
        x.stroke();
        [fc.high, fc.low].forEach(v => {
          x.beginPath();
          x.moveTo(fx - 6, y(v));
          x.lineTo(fx + 6, y(v));
          x.stroke();
        });
      }
      x.setLineDash([]);
      x.fillStyle = css('--acc');
      x.font = '12px ' + css('--num');
      x.textAlign = 'center';
      x.fillText('next day', fx, ht - 6);
      const py = y(fc.price);
      x.beginPath();
      x.moveTo(fx, py - 7);
      x.lineTo(fx + 7, py);
      x.lineTo(fx, py + 7);
      x.lineTo(fx - 7, py);
      x.closePath();
      x.fillStyle = css('--bg');
      x.fill();
      x.stroke();
      x.restore();
    }
    const line = (arr, col, dash) => {
      x.strokeStyle = col;
      x.lineWidth = 1.2;
      x.setLineDash(dash || []);
      x.beginPath();
      let pen = false;
      arr.forEach((v, i) => {
        if (v == null) {
          pen = false;
          return;
        }
        pen ? x.lineTo(xs(i), y(v)) : x.moveTo(xs(i), y(v));
        pen = true;
      });
      x.stroke();
      x.setLineDash([]);
    };
    if (opt.sma20) line(ind.sma20, css('--c1'));
    if (opt.sma50) line(ind.sma50, css('--c2'), [6, 3]);
    if (opt.bb) {
      line(ind.bb_upper, css('--mut'), [3, 3]);
      line(ind.bb_lower, css('--mut'), [3, 3]);
    }
    const vmax = Math.max(...bars.map(b => b.v)) || 1,
      vy0 = pB + 8 + volH;
    x.fillStyle = css('--mut');
    x.font = '12px ' + css('--num');
    x.textAlign = 'left';
    x.fillText('Volume (max ' + big(vmax) + ')', L + 4, pB + 20);
    bars.forEach((b, i) => {
      x.globalAlpha = 0.55;
      x.fillStyle = b.c >= b.o ? green : red;
      const hh = (b.v / vmax) * (volH - 6);
      x.fillRect(Math.round(xs(i) - cw / 2), vy0 - hh, cw, hh);
      x.globalAlpha = 1;
    });
    if (opt.rsi) {
      const r0 = ht - B - rsiH,
        ry = v => r0 + ((100 - v) / 100) * rsiH;
      x.strokeStyle = css('--line');
      [30, 70].forEach(v => {
        x.beginPath();
        x.moveTo(L, ry(v));
        x.lineTo(w - R, ry(v));
        x.stroke();
        x.fillText(v, L - 6, ry(v) + 4);
      });
      x.strokeStyle = css('--info');
      x.beginPath();
      let pen = false;
      ind.rsi14.forEach((v, i) => {
        if (v == null) {
          pen = false;
          return;
        }
        pen ? x.lineTo(xs(i), ry(v)) : x.moveTo(xs(i), ry(v));
        pen = true;
      });
      x.stroke();
      x.fillText('RSI14', L - 6, r0 + 10);
    }
    hover(
      m,
      [],
      i => {
        if (i >= n)
          return fc
            ? `MODEL ESTIMATE (not observed)\nnext trading day after ${fc.asOf}\n${nf(fc.price)}${
                fc.low != null
                  ? `\ninterval ${nf(fc.low)} – ${nf(fc.high)} (nominal ${Math.round(fc.level * 100)}%)`
                  : '\ninterval: insufficient evaluation data'
              }`
            : '';
        const b = bars[i],
          f = k => (ind[k][i] == null ? '—' : nf(ind[k][i], 2));
        return `${b.t}\nO ${nf(b.o)}  H ${nf(b.h)}\nL ${nf(b.l)}  C ${nf(b.c)}\nVol ${big(b.v)}\nSMA20 ${f('sma20')}  SMA50 ${f(
          'sma50'
        )}\nRSI14 ${f('rsi14')}`;
      },
      px => {
        if (fc && px > L + n * step + 10) return n;
        const i = Math.floor((px - L) / step);
        return i >= 0 && i < n ? i : null;
      }
    );
  };
  draw();
  m.c.redraw = draw;
  new ResizeObserver(draw).observe(box);
  box.prepend(
    h(
      'div',
      { class: 'legend' },
      opt.sma20 && h('span', {}, h('i', { class: 'sw', style: 'border-color:var(--c1)' }), '20-day average'),
      opt.sma50 && h('span', {}, h('i', { class: 'sw', style: 'border-color:var(--c2);border-top-style:dashed' }), '50-day average')
    )
  );
  const g = (k, i) => (ind[k][i] == null ? 'n/a' : nf(ind[k][i], 2));
  dataTable(
    box,
    `OHLC bars with indicators for ${symLabel(hist.instrument) || hist.instrument.key}`,
    ['Date', 'Open', 'High', 'Low', 'Close', 'Volume', 'SMA20', 'SMA50', 'RSI14'],
    bars.map((b, i) => [b.t, nf(b.o), nf(b.h), nf(b.l), nf(b.c), big(b.v), g('sma20', i), g('sma50', i), g('rsi14', i)])
  );
}
