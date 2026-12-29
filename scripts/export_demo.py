"""Record the static, read-only demo in public/demo: real answers of this app, computed from invented prices.

    python scripts/export_demo.py           # write public/demo/index.html and data.json (runs one real forecast)
    python scripts/export_demo.py --check   # write nothing; fail if the app now answers with other fields

Yahoo's prices may not be published, so every price is a seeded random walk that starts at 100 (indices: 1000) and yfinance
cannot be imported while this runs. Saved files go to a temporary folder.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "public" / "demo"
SYMBOLS = ["AAPL", "MSFT", "NVDA", "NSE:TCS", "NSE:RELIANCE", "VOD.L"]     # what the Overview page offers
TAPE = ["AAPL", "MSFT", "NVDA", "GOOG", "AMZN", "TSLA", "META", "NSE:TCS", "NSE:RELIANCE"]    # as in ws.js
INDICES = ["^GSPC", "^IXIC", "^FTSE", "^NSEI", "^BSESN", "^VIX"]                              # as in ws.js
BENCHMARK = "^GSPC"
RANGES = {"1d": ["3mo", "6mo", "1y", "2y"], "1w": ["1y", "2y"]}
LAST_DAY, DAYS = "2026-12-24", 522
PERIOD_DAYS = {"1mo": 21, "3mo": 63, "6mo": 126, "1y": 252}
CURRENCY = {"TCS.NS": "INR", "RELIANCE.NS": "INR", "^NSEI": "INR", "^BSESN": "INR", "VOD.L": "GBP", "^FTSE": "GBP"}
HELD = [("AAPL", 20), ("MSFT", 15), ("NVDA", 10)]
BANNER = ('<style>body{padding-bottom:34px}@media(min-width:861px){.rail{padding-bottom:34px}}</style>\n'
          '<div id="demo-banner" role="region" aria-label="Demo notice" style="position:fixed;inset:auto 0 0 0;z-index:60;padding:6px 12px;text-align:center;'
          'background:#7a4b00;color:#fff;font-weight:600">Demo: synthetic prices, not market data. Read-only: nothing is saved.</div>\n')


def yahoo(sym):
    return {"NSE:TCS": "TCS.NS", "NSE:RELIANCE": "RELIANCE.NS"}.get(sym, sym)


def bars(symbol):
    rng = np.random.default_rng(zlib.crc32(symbol.encode()))
    start = 1000.0 if symbol.startswith("^") else 100.0
    close = start * np.exp(np.cumsum(rng.normal(0.0003, 0.012, DAYS)))
    open_ = np.r_[start, close[:-1]] * (1 + rng.normal(0, 0.002, DAYS))
    return pd.DataFrame({"Open": open_, "High": np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.003, DAYS))),
                         "Low": np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.003, DAYS))), "Close": close,
                         "Volume": rng.integers(1_000_000, 5_000_000, DAYS).astype(float)},
                        index=pd.bdate_range(end=LAST_DAY, periods=DAYS, name="Date"))


def fetch(ticker, period="2y", interval="1d", **_):
    df = bars(ticker).tail(PERIOD_DAYS.get(period, DAYS))
    if interval == "1wk":
        df = df.resample("W-MON", closed="left", label="left").agg(
            {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
    return df


def page(normal):
    """The Vercel page with the banner, and the script that answers in place of the server."""
    out = normal.replace("<body>\n", "<body>\n" + BANNER)
    return out.replace('<script src="/static/cosmic.js">', '<script src="/demo/demo.js"></script>\n<script src="/static/cosmic.js">')


def clean(x, key=""):
    """The app names its price source; here that source is the random walk above."""
    if isinstance(x, dict):
        return {k: "" if k == "csrf_token" else clean(v, k) for k, v in x.items()}
    if isinstance(x, list):
        return [clean(v, key) for v in x]
    if isinstance(x, float):
        return round(x, 6)
    if key == "adjustment_note":
        return "Invented prices: there are no splits or dividends to adjust for."
    return "synthetic" if isinstance(x, str) and key.endswith("provider") else x


def record(with_forecast, folder):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY", "XAI_API_KEY",
                 "GROK_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY", "NEWS_RSS_FEEDS", "COSMIC_ENABLED"):
        os.environ[name] = ""                                  # an empty value also wins over a local .env file
    os.environ.update(WEBAPP_AUTH_ENABLED="false", ENABLE_LIVE_TRADING="false", FORECASTING_ENABLED="true", WARMUP_ON_START="false",
                      WORKSTATION_DATA_DIR=folder)
    sys.modules["yfinance"] = None                             # any real download now fails
    sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]
    import config
    import market_data as md
    from data_sources import yfinance_source
    from webapp.app import app
    config.WEBAPP_EXPENSIVE_RPM = 10_000
    config.CHECKPOINT_DIR = os.path.join(folder, "checkpoints")
    yfinance_source.fetch = fetch

    class Synthetic(md.QuoteProvider):
        name = "yahoo"

        def fetch_raw(self, inst):
            last, prev = (bars(inst.yahoo_symbol).iloc[i] for i in (-1, -2))
            return {"price": round(last.Close, 2), "open": round(last.Open, 2), "high": round(last.High, 2), "low": round(last.Low, 2),
                    "prev_close": round(prev.Close, 2), "volume": int(last.Volume), "currency": CURRENCY.get(inst.yahoo_symbol, "USD"),
                    # The app takes no order on a quote older than four days, and --check runs long after LAST_DAY.
                    "source_ts": max(datetime.fromisoformat(LAST_DAY + "T20:00:00+00:00"), datetime.now(timezone.utc) - timedelta(days=1)), "data_type": "eod", "delay_seconds": None,
                    "session": "closed", "timezone": "UTC"}
    md._service = md.MarketDataService([Synthetic()])

    client, got = app.test_client(), {}

    def call(path, body=None):
        r = client.get("/api/v2" + path) if body is None else client.post("/api/v2" + path, json=body, headers={"X-CSRF-Token": token})
        assert r.status_code < 300, (path, r.status_code, r.get_data(as_text=True)[:400])
        return r.get_json()

    def save(path):
        got[path] = clean(call(path))
        return got[path]

    token = call("/meta")["csrf_token"]
    default = call("/watchlists")["default_id"]
    for s in SYMBOLS:
        call(f"/watchlists/{default}/symbols", {"symbol": s})
    for s, n in HELD:
        call("/paper/order", {"symbol": s, "side": "BUY", "quantity": n, "confirm": True})

    for path in ("/auth/status", "/meta", "/watchlists", "/portfolio", "/alerts?history=3", "/chart/capabilities"):
        save(path)
    for group in (INDICES, SYMBOLS, TAPE, TAPE + ["VOD.L"]):
        save("/quotes?symbols=" + ",".join(group))
    caps = got["/chart/capabilities"]                          # offer only what is recorded below
    caps["timeframes"] = [{**t, "ranges": RANGES[t["id"]], "default_range": RANGES[t["id"]][-1 if t["id"] == "1w" else 2]}
                          for t in caps["timeframes"] if t["id"] in RANGES]
    caps["benchmarks"] = [b for b in caps["benchmarks"] if b["symbol"] == BENCHMARK]
    caps["provider_note"] = "Invented prices for the demo."
    for s in SYMBOLS:
        save(f"/quote?symbol={s}")
        save(f"/history?symbol={s}&period=1y")
        for tf, ranges in RANGES.items():
            for r in ranges:
                save(f"/chart?symbol={s}&timeframe={tf}&range={r}&sma=20,50")
                save(f"/chart/compare?symbol={s}&benchmark={BENCHMARK}&timeframe={tf}&range={r}")
    if with_forecast:
        job = call("/forecast", {"symbol": "AAPL", "period": "2y", "epochs": 15, "walk_forward": True})
        while job["status"] in ("queued", "running"):
            time.sleep(1)
            job = call(f"/jobs/{job['id']}")
        assert job["status"] == "done", job
        got["/forecast/result?key=demo"] = clean(call(f"/forecast/result?key={job['result_key']}"))
    return got


def shape(x):
    if isinstance(x, dict):
        return {k: shape(v) for k, v in x.items()}
    return [shape(x[0])] if isinstance(x, list) and x else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    check = ap.parse_args().check
    with tempfile.TemporaryDirectory(prefix="stock-demo-", ignore_cleanup_errors=True) as folder:
        got = record(not check, folder)
    if check:
        saved = json.loads((OUT / "data.json").read_text(encoding="utf-8"))
        saved.pop("/forecast/result?key=demo")
        bad = sorted(k for k in saved.keys() | got.keys() if shape(saved.get(k)) != shape(got.get(k)))
        print(f"{len(got)} answers checked, {len(bad)} changed" + "".join(f"\n  {k}" for k in bad))
        return 1 if bad else 0
    OUT.mkdir(exist_ok=True)
    (OUT / "data.json").write_text(json.dumps(got, separators=(",", ":"), allow_nan=False), encoding="utf-8", newline="\n")
    (OUT / "index.html").write_text(page((ROOT / "public/index.html").read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
    print(f"{len(got)} answers recorded at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    return 0


if __name__ == "__main__":
    sys.exit(main())
