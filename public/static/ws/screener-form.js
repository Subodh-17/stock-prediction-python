/* Screener: the scan request and the saved form. */
'use strict';

/* ---- Screener view */
const scrDefaults = () => ({
  universe: 'us_large_caps',
  watchlist_id: '',
  custom: '',
  as_of: '',
  price_min: '',
  price_max: '',
  chg_min: '',
  chg_max: '',
  chga_min: '',
  chga_max: '',
  psma_side: '',
  psma_period: 50,
  sma_cond: '',
  sma_fast: 50,
  sma_slow: 200,
  sma_within: 5,
  ema_cond: '',
  ema_fast: 12,
  ema_slow: 26,
  ema_within: 5,
  rsi_period: 14,
  rsi_min: '',
  rsi_max: '',
  rsi_zone: '',
  rsi_os: 30,
  rsi_ob: 70,
  vol_min: '',
  rvol_period: 20,
  rvol_min: '',
  rvol_max: '',
  bb_pos: '',
  bb_period: 20,
  bb_k: 2,
  bb_pctb_min: '',
  bb_pctb_max: '',
  bb_squeeze: false,
  bb_sq_lb: 120,
});
const SCR_CHOICES = {
  psma_side: ['', 'above', 'below'],
  sma_cond: ['', 'above', 'below', 'crossed_up', 'crossed_down'],
  ema_cond: ['', 'above', 'below', 'crossed_up', 'crossed_down'],
  rsi_zone: ['', 'oversold', 'overbought'],
  bb_pos: ['', 'above_upper', 'below_lower', 'inside'],
};
function loadScrCfg() {
  // a stale or hand-edited saved state is reset field by field; the server validates every value again
  const d = scrDefaults(),
    saved = store.get('ws.scr', {}),
    out = { ...d };
  if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return out;
  for (const k of Object.keys(d)) {
    const v = saved[k],
      dv = d[k];
    if (v === undefined) continue;
    if (SCR_CHOICES[k]) {
      if (SCR_CHOICES[k].includes(v)) out[k] = v;
      continue;
    }
    if (typeof dv === 'boolean') {
      if (typeof v === 'boolean') out[k] = v;
      continue;
    }
    if (typeof dv === 'number' || (dv === '' && /(min|max)$/.test(k))) {
      if (v === '' || (typeof v === 'number' && isFinite(v)) || (typeof v === 'string' && /^-?\d{0,13}(\.\d{0,8})?$/.test(v))) out[k] = v;
      continue;
    }
    if (typeof v === 'string' && v.length <= 1500) out[k] = v;
  }
  if (out.as_of && !/^\d{4}-\d{2}-\d{2}$/.test(out.as_of)) out.as_of = '';
  return out;
}
// Builds the API request from the form state, checking the same bounds the server enforces (from /screener/capabilities).
function scrBody(st, caps) {
  const B = caps.bounds,
    errs = [],
    f = {};
  const n = (label, v, b, int) => {
    if (v === '' || v == null) return null;
    const x = Number(v);
    if (!isFinite(x) || (int && !Number.isInteger(x))) {
      errs.push(`${label} must be ${int ? 'a whole number' : 'a number'}.`);
      return null;
    }
    if (x < b[0] || x > b[1]) {
      errs.push(`${label} must be between ${b[0]} and ${b[1]}.`);
      return null;
    }
    return x;
  };
  const pair = (label, lo, hi) => {
    if (lo != null && hi != null && lo > hi) errs.push(`${label}: the minimum is greater than the maximum.`);
  };
  const put = (k, v) => {
    if (v != null) f[k] = v;
  };
  put('price_min', n('Minimum price', st.price_min, B.price));
  put('price_max', n('Maximum price', st.price_max, B.price));
  pair('Price', f.price_min, f.price_max);
  put('change_pct_min', n('Minimum change %', st.chg_min, B.change_pct));
  put('change_pct_max', n('Maximum change %', st.chg_max, B.change_pct));
  pair('Change %', f.change_pct_min, f.change_pct_max);
  put('change_min', n('Minimum price change', st.chga_min, B.change));
  put('change_max', n('Maximum price change', st.chga_max, B.change));
  pair('Price change', f.change_min, f.change_max);
  put('volume_min', n('Minimum volume', st.vol_min, B.volume));
  if (st.psma_side) {
    const p = n('Price vs SMA period', st.psma_period, B.period, 1);
    if (p != null) f.price_vs_sma = { period: p, side: st.psma_side };
  }
  for (const [k, lab] of [
    ['sma', 'SMA'],
    ['ema', 'EMA'],
  ])
    if (st[k + '_cond']) {
      const fa = n(`${lab} fast period`, st[k + '_fast'], B.period, 1),
        sl = n(`${lab} slow period`, st[k + '_slow'], B.period, 1),
        wi = n(`${lab} cross window`, st[k + '_within'], B.within, 1);
      if (fa != null && sl != null && fa >= sl) errs.push(`${lab}: the fast period must be shorter than the slow period.`);
      if (fa != null && sl != null && wi != null) f[k + '_cross'] = { fast: fa, slow: sl, condition: st[k + '_cond'], within: wi };
    }
  const rp = n('RSI period', st.rsi_period, B.rsi_period, 1),
    rmin = n('RSI minimum', st.rsi_min, B.rsi_value),
    rmax = n('RSI maximum', st.rsi_max, B.rsi_value);
  pair('RSI', rmin, rmax);
  if (rp != null && (rmin != null || rmax != null || st.rsi_zone)) {
    const r = { period: rp };
    if (rmin != null) r.min = rmin;
    if (rmax != null) r.max = rmax;
    if (st.rsi_zone) {
      const os = n('Oversold threshold', st.rsi_os, B.rsi_value),
        ob = n('Overbought threshold', st.rsi_ob, B.rsi_value);
      if (os != null && ob != null && os >= ob) errs.push('RSI: the oversold threshold must be below the overbought threshold.');
      r.zone = st.rsi_zone;
      if (os != null) r.oversold = os;
      if (ob != null) r.overbought = ob;
    }
    f.rsi = r;
  }
  const vp = n('Relative volume period', st.rvol_period, B.rvol_period, 1),
    vmin = n('Minimum relative volume', st.rvol_min, B.rvol),
    vmax = n('Maximum relative volume', st.rvol_max, B.rvol);
  pair('Relative volume', vmin, vmax);
  if (vp != null && (vmin != null || vmax != null)) {
    f.rvol = { period: vp };
    if (vmin != null) f.rvol.min = vmin;
    if (vmax != null) f.rvol.max = vmax;
  }
  const bp = n('Bollinger period', st.bb_period, B.bb_period, 1),
    bk = n('Bollinger multiplier', st.bb_k, B.bb_k),
    pbl = n('Minimum %B', st.bb_pctb_min, B.pctb),
    pbh = n('Maximum %B', st.bb_pctb_max, B.pctb);
  pair('%B', pbl, pbh);
  if (bp != null && bk != null && (st.bb_pos || pbl != null || pbh != null || st.bb_squeeze)) {
    const b = { period: bp, k: bk };
    if (st.bb_pos) b.position = st.bb_pos;
    if (pbl != null) b.pctb_min = pbl;
    if (pbh != null) b.pctb_max = pbh;
    if (st.bb_squeeze) {
      const lb = n('Squeeze lookback', st.bb_sq_lb, B.squeeze_lookback, 1);
      if (lb != null) {
        b.squeeze = true;
        b.squeeze_lookback = lb;
      }
    }
    f.bollinger = b;
  }
  const body = { universe: st.universe, filters: f };
  if (st.universe === 'watchlist') {
    if (!st.watchlist_id) errs.push('Choose a watchlist.');
    body.watchlist_id = st.watchlist_id;
  }
  if (st.universe === 'custom') {
    const syms = st.custom
      .split(/[\s,]+/)
      .map(s => s.trim())
      .filter(Boolean);
    if (!syms.length) errs.push('Type at least one symbol for a custom list.');
    if (syms.length > caps.limits.max_symbols) errs.push(`A custom list holds at most ${caps.limits.max_symbols} symbols.`);
    body.symbols = syms;
  }
  if (st.as_of) body.as_of = st.as_of;
  return { body, errs };
}

// Inverse of scrBody(): a saved preset configuration -> form state (fields not in the preset keep their defaults).
function stFromConfig(c) {
  const f = c.filters || {},
    o = { universe: c.universe, watchlist_id: c.watchlist_id || '', custom: (c.symbols || []).join(' ') };
  const put = (k, v) => {
    if (v != null) o[k] = v;
  };
  put('price_min', f.price_min);
  put('price_max', f.price_max);
  put('chg_min', f.change_pct_min);
  put('chg_max', f.change_pct_max);
  put('chga_min', f.change_min);
  put('chga_max', f.change_max);
  put('vol_min', f.volume_min);
  if (f.price_vs_sma) {
    o.psma_side = f.price_vs_sma.side;
    o.psma_period = f.price_vs_sma.period;
  }
  for (const k of ['sma', 'ema']) {
    const x = f[k + '_cross'];
    if (x) {
      o[k + '_cond'] = x.condition;
      o[k + '_fast'] = x.fast;
      o[k + '_slow'] = x.slow;
      o[k + '_within'] = x.within;
    }
  }
  if (f.rsi) {
    o.rsi_period = f.rsi.period;
    put('rsi_min', f.rsi.min);
    put('rsi_max', f.rsi.max);
    if (f.rsi.zone) {
      o.rsi_zone = f.rsi.zone;
      put('rsi_os', f.rsi.oversold);
      put('rsi_ob', f.rsi.overbought);
    }
  }
  if (f.rvol) {
    o.rvol_period = f.rvol.period;
    put('rvol_min', f.rvol.min);
    put('rvol_max', f.rvol.max);
  }
  if (f.bollinger) {
    const b = f.bollinger;
    o.bb_period = b.period;
    o.bb_k = b.k;
    put('bb_pos', b.position);
    put('bb_pctb_min', b.pctb_min);
    put('bb_pctb_max', b.pctb_max);
    if (b.squeeze) {
      o.bb_squeeze = true;
      o.bb_sq_lb = b.squeeze_lookback;
    }
  }
  return o;
}
