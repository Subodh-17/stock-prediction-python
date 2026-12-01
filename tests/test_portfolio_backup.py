"""Sprint 7 Phase 2 Round 3: exhaustive tests for v2 workstation backup, streaming raw CSV recovery,
transactional restore, N1-N8 remediations, mutant killers (B1, B6, B9, B12, B15, R3, R4, R6),
Windows cp1252/UTF-8 compatibility, auth/CSRF/Origin/rate-limit, concurrency, and Chromium E2E.

All tests are offline and strictly isolated in `tmp_path` -- live workspace files are never read or modified.
"""
import base64
import csv
import datetime as _dt
import glob
import hashlib
import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import alerts as al                                # noqa: E402
import config                                      # noqa: E402
import json_store                                  # noqa: E402
import portfolio_analytics as pa                   # noqa: E402
import portfolio_backup as pb                      # noqa: E402
import research_store as rs                        # noqa: E402
import screener_presets as ps                      # noqa: E402
import watchlists as wl                            # noqa: E402
from trading import risk_manager, trade_log        # noqa: E402
from trading.brokers.paper_broker import PaperBroker  # noqa: E402


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    monkeypatch.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "pr.json"))
    monkeypatch.setattr(config, "ALERTS_PATH", str(tmp_path / "al.json"))
    monkeypatch.setattr(config, "RESEARCH_PATH", str(tmp_path / "res.json"))
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    yield tmp_path


@pytest.fixture
def client(isolated):
    import app as webapp
    from webapp import api_v2
    api_v2._hits.clear()
    with pa._cache_lock:
        pa._CACHE.clear()
    c = webapp.app.test_client()
    c.environ_base["HTTP_X_CSRF_TOKEN"] = c.get("/api/v2/meta").get_json()["csrf_token"]
    yield c


def _seed_sample_state():
    w = wl.create("Swing")
    wl.add_symbol(w["id"], "AAPL")
    p = ps.create("TechRSI", {"universe": "us_large_caps", "filters": {"rsi": {"zone": "oversold"}}})
    a = al.create("AAPL", {"type": "price_above", "threshold": 200})
    n = rs.create_note("AAPL", "Thesis Note", "Margin expanding.")

    b = PaperBroker(starting_cash=100_000.0)
    with b.transaction():
        r1 = b.place_order("AAPL", "BUY", 10, price=150.0)
        assert r1["status"] == "FILLED"
        trade_log.log_trade(
            ticker="AAPL", action="BUY", mode="paper", broker="paper",
            predicted_pct_change=2.5, current_price=150.0, predicted_price=153.75,
            quantity=10, order_value=1500.0, status="FILLED",
            broker_order_id=r1["broker_order_id"], message=r1["message"],
        )
        r2 = b.place_order("AAPL", "BUY", 5, price=165.0)
        assert r2["status"] == "FILLED"
        trade_log.log_trade(
            ticker="AAPL", action="BUY", mode="paper", broker="paper",
            predicted_pct_change=1.1, current_price=165.0, predicted_price=166.815,
            quantity=5, order_value=825.0, status="FILLED",
            broker_order_id=r2["broker_order_id"], message=r2["message"],
        )
        b.get_day_start_value(100_075.0)
    trade_log.log_trade(
        ticker="MSFT", action="HOLD", mode="paper", broker="paper",
        predicted_pct_change=-1.25, current_price=400.0, predicted_price=395.0,
        quantity=0, order_value=0.0, status="N/A", message="Hold, signal flat",
    )
    return {"watchlist": w, "preset": p, "alert": a, "note": n}


def _make_rows(count: int, *, ticker: str = "AAPL", mode: str = "paper", day_prefix: str = "2026-01-"):
    rows = []
    for i in range(count):
        rows.append({
            "timestamp": f"{day_prefix}{(i % 28) + 1:02d}T10:{(i // 60) % 60:02d}:{i % 60:02d}.123456",
            "ticker": ticker,
            "action": "BUY",
            "mode": mode,
            "broker": "paper" if mode == "paper" else "upstox",
            "predicted_pct_change": "1.2500",
            "current_price": "150.0000",
            "predicted_price": "151.8750",
            "quantity": "1",
            "order_value": "150.00",
            "status": "FILLED",
            "broker_order_id": f"{mode.upper()}-{ticker}-BUY-{i}",
            "message": f"[{mode.upper()}] BUY 1 {ticker} @ 150.00.",
        })
    return rows


def test_empty_stores_export_does_not_create_files_or_fabricate_data(isolated, client):
    assert not Path(config.PAPER_PORTFOLIO_PATH).exists()
    assert not Path(config.TRADE_LOG_PATH).exists()

    snap = pb.export()
    assert snap["format"] == pb.FORMAT
    assert snap["version"] == 2
    assert snap["paper_portfolio"] == {"exists": False, "state": None}
    assert snap["trade_log"] == {"exists": False, "fieldnames": trade_log.FIELDNAMES, "rows": []}
    assert not Path(config.PAPER_PORTFOLIO_PATH).exists()
    assert not Path(config.TRADE_LOG_PATH).exists()

    st = client.get("/api/v2/workstation/storage").get_json()
    assert set(st["stores"]) == {"watchlists", "screener_presets", "alerts", "research"}
    assert st["trading"]["paper_portfolio"] == {"exists": False, "readable": True}
    assert st["trading"]["trade_log"] == {"exists": False, "readable": True}

    csv_resp = client.get("/api/v2/portfolio/trade-log.csv")
    assert csv_resp.status_code == 200
    assert csv_resp.headers["X-Content-Type-Options"] == "nosniff"
    assert list(csv.reader(io.StringIO(csv_resp.get_data(as_text=True)))) == [trade_log.FIELDNAMES]
    assert not Path(config.PAPER_PORTFOLIO_PATH).exists()
    assert not Path(config.TRADE_LOG_PATH).exists()


def test_v2_full_backup_and_restore_round_trip(isolated, client):
    seeded = _seed_sample_state()

    dl = client.get("/api/v2/workstation/backup")
    assert dl.status_code == 200
    assert dl.headers["Content-Disposition"].startswith('attachment; filename="workstation-backup-')
    assert dl.headers["X-Content-Type-Options"] == "nosniff"
    backup_text = dl.get_data(as_text=True)
    for forbidden in (str(isolated), "api_key"):
        assert forbidden not in backup_text

    backup = json.loads(backup_text)
    assert backup["format"] == "quant-workstation-backup" and backup["version"] == 2
    assert set(backup["stores"]) == {"watchlists", "screener_presets", "alerts", "research"}
    assert len(backup["trade_log"]["rows"]) == 3

    expected_paper_bytes = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    expected_trades = trade_log.read_all_trades()

    wl.delete(seeded["watchlist"]["id"])
    ps.delete(seeded["preset"]["id"])
    al.delete(seeded["alert"]["id"])
    rs.delete_note(seeded["note"]["id"], revision=seeded["note"]["revision"])
    PaperBroker.reset(1234.0)
    Path(config.TRADE_LOG_PATH).unlink()

    for bad_confirm in (None, False, "yes", 1):
        r_nc = client.post("/api/v2/workstation/restore", json={"backup": backup, "replace": bad_confirm})
        assert r_nc.status_code == 400 and r_nc.get_json()["error"] == "confirmation_required"
    assert PaperBroker().get_available_capital() == 1234.0

    r_ok = client.post("/api/v2/workstation/restore", json={"backup": backup, "replace": True})
    assert r_ok.status_code == 200
    out = r_ok.get_json()
    assert out["restored"]["watchlists"] == 2
    assert out["restored"]["paper_portfolio"] == 1
    assert out["restored"]["trade_log"] == 3

    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == expected_paper_bytes
    assert json.loads(Path(config.PAPER_PORTFOLIO_PATH + ".bak").read_text())["cash"] == 1234.0
    assert trade_log.read_all_trades() == expected_trades

    b2 = PaperBroker()
    assert b2.get_position("AAPL") == 15
    assert pa.reconcile(b2.state, trade_log.read_all_trades())["status"] == "reconciled"


def test_v1_backup_compatibility_leaves_trading_state_untouched(isolated, client):
    _seed_sample_state()
    v1_dl = client.get("/api/v2/workstation/backup?scope=v1")
    assert v1_dl.status_code == 200
    v1 = v1_dl.get_json()
    assert v1["version"] == 1 and "paper_portfolio" not in v1 and "trade_log" not in v1

    b = PaperBroker()
    with b.transaction():
        b.place_order("MSFT", "BUY", 2, price=300.0)
        trade_log.log_trade(
            ticker="MSFT", action="BUY", mode="paper", broker="paper",
            predicted_pct_change=1.0, current_price=300.0, predicted_price=303.0,
            quantity=2, order_value=600.0, status="FILLED",
        )
    wl.add_symbol(wl.DEFAULT_ID, "NVDA")
    paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    log_before = Path(config.TRADE_LOG_PATH).read_bytes()

    r = client.post("/api/v2/workstation/restore", json={"backup": v1, "replace": True})
    assert r.status_code == 200
    assert "NVDA" not in wl.get(wl.DEFAULT_ID)["symbols"]
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before


def test_trading_only_backup_leaves_workstation_stores_untouched(isolated, client):
    _seed_sample_state()
    dl = client.get("/api/v2/portfolio/backup")
    assert dl.status_code == 200
    trading_backup = dl.get_json()
    assert trading_backup["version"] == 2 and "stores" not in trading_backup

    wl.add_symbol(wl.DEFAULT_ID, "TSLA")
    PaperBroker.reset(500.0)
    Path(config.TRADE_LOG_PATH).unlink()

    r = client.post("/api/v2/workstation/restore", json={"backup": trading_backup, "replace": True})
    assert r.status_code == 200
    assert "TSLA" in wl.get(wl.DEFAULT_ID)["symbols"]
    assert PaperBroker().get_position("AAPL") == 15
    assert len(trade_log.read_all_trades()) == 3


def test_empty_existing_portfolio_and_absent_restore_semantics_and_r4(isolated, client):
    PaperBroker.reset(75_000.0)
    trade_log._ensure_log_exists()

    empty_b = {
        "format": pb.FORMAT, "version": 2,
        "paper_portfolio": {"exists": False, "state": None},
        "trade_log": {"exists": False, "fieldnames": trade_log.FIELDNAMES, "rows": []},
    }
    # Default delete_absent=False preserves live targets
    r_preserve = client.post("/api/v2/workstation/restore", json={"backup": empty_b, "replace": True})
    assert r_preserve.status_code == 200
    assert r_preserve.get_json()["details"]["paper_portfolio"]["action"] == "preserved_existing"
    assert r_preserve.get_json()["details"]["trade_log"]["action"] == "preserved_existing"
    assert Path(config.PAPER_PORTFOLIO_PATH).exists() and Path(config.TRADE_LOG_PATH).exists()

    # R4 mutant killer at module level: strict boolean identity (`delete_absent is True` only!)
    for bad_da in ("yes", 1, "true", None, False):
        out_keep = pb.restore(empty_b, True, delete_absent=bad_da)
        assert out_keep["details"]["paper_portfolio"]["action"] == "preserved_existing"
        assert Path(config.PAPER_PORTFOLIO_PATH).exists()

    assert client.post(
        "/api/v2/workstation/restore",
        json={"backup": empty_b, "replace": True, "delete_absent": "yes"},
    ).status_code == 400

    # Explicit delete_absent=True removes targets after backing up
    r_del = client.post(
        "/api/v2/workstation/restore",
        json={"backup": empty_b, "replace": True, "delete_absent": True},
    )
    assert r_del.status_code == 200
    assert not Path(config.PAPER_PORTFOLIO_PATH).exists()
    assert Path(config.PAPER_PORTFOLIO_PATH + ".bak").exists()
    assert not Path(config.TRADE_LOG_PATH).exists()
    assert Path(config.TRADE_LOG_PATH + ".bak").exists()


def test_n1_fail_closed_when_existing_log_unparseable_and_supports_over_10k_valid_merge(isolated, client):
    _seed_sample_state()
    backup_1row = pb.export()
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    backup_1row["paper_portfolio"]["state"] = {
        "cash": 99_850.0, "holdings": {"AAPL": 1}, "avg_price": {"AAPL": 150.0},
    }
    backup_1row["trade_log"]["rows"] = [{
        **backup_1row["trade_log"]["rows"][0], "timestamp": f"{yesterday}T10:00:00",
        "quantity": "1", "order_value": "150.00", "current_price": "150.0000", "predicted_price": "150.0000",
    }]

    # Case 1 (N1 + N11): wrong header / NUL / truncated / malformed / odd-quote EOF in existing disk log:
    # - trading-only backup MUST fail closed (503 state_unreadable) with zero disk changes;
    # - full backup (stores + trading) MUST restore valid workstation stores (207 partial) while preserving
    #   existing damaged trade_log & paper_portfolio byte-for-byte!
    hdr = (",".join(trade_log.FIELDNAMES) + "\r\n").encode()
    valid_today_line = (
        f"{_dt.date.today().isoformat()}T09:30:00,INFY.NS,BUY,live,upstox,1.0,100.0,101.0,1,100.0,FILLED,L1,ok\r\n"
    ).encode()
    bad_existing_samples = [
        b"wrong,header\r\n" + valid_today_line,
        hdr + valid_today_line + b"2026-11-29T10:00:00,\x00,BUY,live\r\n",
        hdr + valid_today_line + b"2026-11-29T10:00:00,TORN,BUY,pap\r\n",
        hdr + valid_today_line + b'2026-11-29T10:00:00,AAPL,BUY,paper,paper,1,10,10,1,10,FILLED,ID,"unclosed\r\n',
        hdr + (b"2026-11-29T10:00:00,TORN,BUY\r\n" * 1005),
    ]
    trading_only_1row = {k: v for k, v in backup_1row.items() if k != "stores"}
    for bad_disk in bad_existing_samples:
        wl.add_symbol(wl.DEFAULT_ID, "BEFOREFAIL")
        wl_before = Path(config.WATCHLIST_PATH).read_bytes()
        Path(config.TRADE_LOG_PATH).write_bytes(bad_disk)
        paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()

        # Trading-only backup: 503 fail-closed, nothing touched
        resp_tr = client.post("/api/v2/workstation/restore", json={"backup": trading_only_1row, "replace": True})
        assert resp_tr.status_code == 503 and resp_tr.get_json()["error"] == "state_unreadable"
        assert Path(config.TRADE_LOG_PATH).read_bytes() == bad_disk
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
        assert Path(config.WATCHLIST_PATH).read_bytes() == wl_before

        # Full backup (N11): 207 partial -> workstation stores restored cleanly, trading files byte-identical!
        resp_full = client.post("/api/v2/workstation/restore", json={"backup": backup_1row, "replace": True})
        assert resp_full.status_code == 207
        p_body = resp_full.get_json()
        assert p_body["status"] == "partial" and p_body["partial"] is True
        assert "watchlists" in p_body["succeeded"]
        assert p_body["failed"]["trading"]["error"] == "state_unreadable"
        assert "BEFOREFAIL" not in wl.get(wl.DEFAULT_ID)["symbols"]
        assert Path(config.TRADE_LOG_PATH).read_bytes() == bad_disk
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before

    # Case 2: Valid 10,052-row disk log (exceeding JSON 10k cap!) incl. 1 yesterday live + 1 today live row
    # MUST parse cleanly during restore merge and preserve both live & today rows!
    rows_10050 = _make_rows(10_050, ticker="HOLD", mode="paper")
    # Make them HOLD so reconcile stays focused on restored AAPL paper fills
    for r in rows_10050:
        r["action"] = "HOLD"
        r["status"] = "N/A"
    rows_10050.append({
        **rows_10050[0], "timestamp": f"{yesterday}T14:00:00", "ticker": "INFY.NS",
        "action": "BUY", "mode": "live", "broker": "upstox", "status": "FILLED", "broker_order_id": "LIVE-YEST",
    })
    rows_10050.append({
        **rows_10050[0], "timestamp": f"{_dt.date.today().isoformat()}T09:15:00", "ticker": "TCS.NS",
        "action": "BUY", "mode": "live", "broker": "upstox", "status": "FILLED", "broker_order_id": "LIVE-TODAY",
    })
    Path(config.TRADE_LOG_PATH).write_bytes(pb.serialize_trade_log_rows(rows_10050))

    r_ok = client.post("/api/v2/workstation/restore", json={"backup": backup_1row, "replace": True})
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    assert body["details"]["trade_log"]["preserved_live_rows"] == 2
    assert body["details"]["trade_log"]["preserved_today_rows"] == 1
    assert risk_manager.count_trades_today() == 1
    after = trade_log.read_all_trades()
    assert any(r["broker_order_id"] == "LIVE-YEST" for r in after)
    assert any(r["broker_order_id"] == "LIVE-TODAY" for r in after)
    assert len(after) == 3  # 2 preserved live/today + 1 backup paper fill


def test_n2_streaming_csv_recovery_handles_10050_25k_and_100k_rows(isolated, client, monkeypatch):
    _seed_sample_state()

    # 10,050 rows: JSON backup degrades trade_log (while keeping stores + paper_portfolio),
    # whereas CSV reporting AND ?raw=1 return 200 with ALL 10,050 rows!
    rows_10050 = _make_rows(10_050)
    raw_10050 = pb.serialize_trade_log_rows(rows_10050)
    Path(config.TRADE_LOG_PATH).write_bytes(raw_10050)

    dl = client.get("/api/v2/workstation/backup")
    assert dl.status_code == 200
    assert dl.get_json()["trade_log"]["readable"] is False and dl.get_json()["trade_log"]["error"] == "too_large"
    assert dl.get_json()["paper_portfolio"]["exists"] is True

    csv_safe = client.get("/api/v2/portfolio/trade-log.csv")
    csv_raw = client.get("/api/v2/portfolio/trade-log.csv?raw=1")
    assert csv_safe.status_code == 200 and csv_raw.status_code == 200
    assert csv_raw.get_data() == raw_10050
    assert len(pb.parse_trade_log_csv(csv_safe.get_data(), require_header=True, max_bytes=pb.MAX_CSV_EXPORT_BYTES, max_rows=None)) == 10_050

    # 25,000 rows (~5 MB): streams cleanly via both reporting CSV & raw=1
    rows_25k = _make_rows(25_000)
    raw_25k = pb.serialize_trade_log_rows(rows_25k)
    Path(config.TRADE_LOG_PATH).write_bytes(raw_25k)
    r_25k_raw = client.get("/api/v2/portfolio/trade-log.csv?raw=1")
    r_25k_safe = client.get("/api/v2/portfolio/trade-log.csv")
    assert r_25k_raw.status_code == 200 and r_25k_raw.get_data() == raw_25k
    assert r_25k_safe.status_code == 200 and r_25k_safe.get_data().count(b"\n") == 25_001

    # 100,000 rows (~12.4 MB): build directly without 100k dicts in memory, stream raw & reporting 200 OK
    hdr = ",".join(trade_log.FIELDNAMES) + "\r\n"
    line = "2026-01-01T10:00:00.123456,AAPL,BUY,paper,paper,1.2500,150.0000,151.8750,1,150.00,FILLED,PAPER-1,ok\r\n"
    raw_100k = (hdr + line * 100_000).encode("ascii")
    Path(config.TRADE_LOG_PATH).write_bytes(raw_100k)
    r_100k_raw = client.get("/api/v2/portfolio/trade-log.csv?raw=1")
    r_100k_safe = client.get("/api/v2/portfolio/trade-log.csv")
    assert r_100k_raw.status_code == 200 and r_100k_raw.get_data() == raw_100k
    assert r_100k_safe.status_code == 200 and r_100k_safe.get_data().count(b"\n") == 100_001

    # Exceeding MAX_CSV_EXPORT_BYTES fails cleanly with 413 BEFORE sending headers
    monkeypatch.setattr(pb, "MAX_CSV_EXPORT_BYTES", 100_000)
    assert client.get("/api/v2/portfolio/trade-log.csv?raw=1").status_code == 413


def test_n3_eliminates_unparsed_row_injection_and_validates_quarantine(isolated, client):
    _seed_sample_state()
    valid = pb.export()

    # Exact 5 forged lines from Second Review probe B
    today = _dt.date.today().isoformat()
    forged_line = f'{today}T10:00:00,=HYPERLINK("http:x"),BUY,live,upstox,inf,nan,-inf,99999999999999999999,1e400,FILLED,FORGED,x'
    forged_payload = "\r\n".join([",".join(trade_log.FIELDNAMES)] + [forged_line] * 5) + "\r\n"

    # 1. Legacy/forged `unparsed_rows` field is strictly rejected
    bad_unparsed = {
        **valid,
        "trade_log": {**valid["trade_log"], "unparsed_rows": [forged_line] * 5},
    }
    r_bad = client.post("/api/v2/workstation/restore", json={"backup": bad_unparsed, "replace": True})
    assert r_bad.status_code == 400 and r_bad.get_json()["error"] == "invalid_backup"

    # 2. Putting forged lines inside quarantine_raw_b64 CANNOT inject them into canonical audit log or daily cap!
    forged_raw_bytes = forged_payload.encode("utf-8")
    q_backup = {
        "format": pb.FORMAT, "version": 2,
        "trade_log": {
            "exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [],
            "quarantine_raw_b64": base64.b64encode(forged_raw_bytes).decode("ascii"),
            "quarantine_sha256": hashlib.sha256(forged_raw_bytes).hexdigest(),
        },
    }
    Path(config.PAPER_PORTFOLIO_PATH).unlink()
    Path(config.TRADE_LOG_PATH).unlink()

    # Log 1 real order today -> count_trades_today() == 1
    trade_log.log_trade(
        ticker="AAPL", action="BUY", mode="paper", broker="paper",
        predicted_pct_change=1.0, current_price=150.0, predicted_price=151.5,
        quantity=1, order_value=150.0, status="FILLED", broker_order_id="REAL-1",
    )
    assert risk_manager.count_trades_today() == 1

    r_q = client.post("/api/v2/workstation/restore", json={"backup": q_backup, "replace": True})
    assert r_q.status_code == 200
    assert r_q.get_json()["details"]["trade_log"].get("quarantine_file", "").endswith(".csv")

    # Canonical log STILL has ONLY the 1 real trade; count_trades_today is STILL 1 (NOT 6)!
    canonical_rows = trade_log.read_all_trades()
    assert len(canonical_rows) == 1 and canonical_rows[0]["broker_order_id"] == "REAL-1"
    assert risk_manager.count_trades_today() == 1
    risk_manager.check_daily_trade_limit(max_trades_per_day=5)  # does NOT trip!

    # Explicit promotion helper rejects forged quarantined rows strictly
    with pytest.raises(json_store.StoreError, match="failed canonical validation"):
        pb.promote_quarantined_rows(forged_raw_bytes)

    # Mismatched quarantine SHA-256 rejected
    bad_sha = {**q_backup, "trade_log": {**q_backup["trade_log"], "quarantine_sha256": "0" * 64}}
    assert client.post("/api/v2/workstation/restore", json={"backup": bad_sha, "replace": True}).status_code == 400


def test_n5_byte_exact_quarantine_and_raw_recovery_preserves_newlines_and_quotes(isolated, client):
    _seed_sample_state()
    # Build exact 2-row + crash-cut unclosed-quote multiline span (Claude's N5 Probe F scenario)
    hdr = ",".join(trade_log.FIELDNAMES) + "\r\n"
    r1 = f"{_dt.date.today().isoformat()}T09:00:00,AAPL,BUY,paper,paper,1.0,150.0,151.5,10,1500.0,FILLED,P1,ok\r\n"
    r2 = f"{_dt.date.today().isoformat()}T09:01:00,AAPL,BUY,paper,paper,1.0,165.0,166.65,5,825.0,FILLED,P2,ok\r\n"
    damaged = '2026-11-26T10:00:00,TORN,BUY,paper,paper,0,1,1,1,1,FILLED,ID,"unclosed\r\n2026-11-26T10:01:00,MSFT,SELL\n'
    orig_bytes = (hdr + r1 + r2 + damaged).encode("utf-8")
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    Path(config.TRADE_LOG_PATH).write_bytes(orig_bytes)

    # Raw CSV download matches byte-for-byte
    assert client.get("/api/v2/portfolio/trade-log.csv?raw=1").get_data() == orig_bytes

    # JSON export succeeds, keeps 2 valid rows + exact byte-identical quarantine_raw_b64 + SHA-256
    dl = client.get("/api/v2/workstation/backup")
    assert dl.status_code == 200 and "X-Backup-Warning" in dl.headers
    obj = dl.get_json()
    assert len(obj["trade_log"]["rows"]) == 2
    assert obj["trade_log"]["quarantine_sha256"] == orig_sha
    assert base64.b64decode(obj["trade_log"]["quarantine_raw_b64"]) == orig_bytes

    # Restore onto fresh disk writes clean canonical CSV AND exact byte-identical quarantine file
    Path(config.TRADE_LOG_PATH).unlink()
    r_res = client.post("/api/v2/workstation/restore", json={"backup": obj, "replace": True})
    assert r_res.status_code == 200
    q_name = r_res.get_json()["details"]["trade_log"]["quarantine_file"]
    q_path = Path(config.TRADE_LOG_PATH).parent / q_name
    assert q_path.read_bytes() == orig_bytes  # EXACT byte-for-byte match!
    assert len(trade_log.read_all_trades()) == 2


def test_n4_and_n7_archive_dedup_origin_preservation_pruning_and_failure_safety(isolated, monkeypatch):
    _seed_sample_state()
    b_orig = pb.export()
    b_wrong = pb.export()
    b_wrong["paper_portfolio"]["state"]["cash"] = 9_999.0
    b_wrong["paper_portfolio"]["state"]["holdings"] = {}
    b_wrong["paper_portfolio"]["state"]["avg_price"] = {}
    b_wrong["trade_log"]["rows"] = []

    # Probe D reproduction: restore the same wrong backup 6 times consecutively!
    # Deduplication prevents duplicates, and original portfolio remains preserved in archive[0]!
    for _ in range(6):
        pb.restore(b_wrong, True)

    archives_d = sorted(glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*"))
    assert len(archives_d) == 2  # initial pre-restore original + first overwrite copy of b_wrong (deduped thereafter!)
    assert json.loads(Path(archives_d[0]).read_text())["holdings"] == {"AAPL": 15}  # ORIGINAL STILL INTACT!

    # Restore > MAX_BACKUP_GENERATIONS distinct portfolios -> prunes middle copies, pins archives[0] origin + newest 4 (R6 killer!)
    for idx in range(1, 9):
        b_step = json.loads(json.dumps(b_wrong))
        b_step["paper_portfolio"]["state"]["cash"] = float(10_000 + idx)
        pb.restore(b_step, True)

    archives_many = sorted(glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*"))
    assert len(archives_many) == pb.MAX_BACKUP_GENERATIONS
    assert json.loads(Path(archives_many[0]).read_text())["holdings"] == {"AAPL": 15}  # Earliest origin pinned forever!

    # N7 reproduction: With 5 archives on disk, failed Stage 2 MUST NOT prune any archive (5 stay 5!)
    snap_archives = [(p, Path(p).read_bytes()) for p in archives_many]
    import trading.brokers.paper_broker as pb_mod
    orig_atomic = pb_mod._atomic_write

    def fail_on_trade_log(path, data):
        if os.path.abspath(path) == os.path.abspath(config.TRADE_LOG_PATH):
            raise OSError("Disk failure during trade log write")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", fail_on_trade_log)
        # Full backup with failed trading Stage 2 rolls back trading cleanly and returns 207 partial without pruning!
        partial_fail = pb.restore(b_orig, True)
        assert partial_fail["partial"] is True and partial_fail["failed"]["trading"]["error"] == "storage_error"
        # Trading-only backup raises StorageError directly without pruning!
        b_orig_trading = {k: v for k, v in b_orig.items() if k != "stores"}
        with pytest.raises(json_store.StorageError, match="rolled back"):
            pb.restore(b_orig_trading, True)

    archives_after_fail = sorted(glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*"))
    assert [(p, Path(p).read_bytes()) for p in archives_after_fail] == snap_archives


def test_n6_reconciliation_gate_and_live_mode_preservation_and_r3_r4(isolated, client):
    _seed_sample_state()
    old_aapl_backup = pb.export()
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    for r in old_aapl_backup["trade_log"]["rows"]:
        r["timestamp"] = f"{yesterday}T11:00:00"

    # Probe C reproduction: Live disk now holds today's MSFT x3 paper trade
    PaperBroker.reset(100_000.0)
    Path(config.TRADE_LOG_PATH).unlink()
    bm = PaperBroker()
    with bm.transaction():
        rm = bm.place_order("MSFT", "BUY", 3, price=200.0)
        trade_log.log_trade(
            ticker="MSFT", action="BUY", mode="paper", broker="paper",
            predicted_pct_change=1.0, current_price=200.0, predicted_price=202.0,
            quantity=3, order_value=600.0, status="FILLED", broker_order_id=rm["broker_order_id"],
        )
    paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    log_before = Path(config.TRADE_LOG_PATH).read_bytes()

    # Restoring old {AAPL: 15} over today's MSFT x3 introduces a merge mismatch -> trading MUST FAIL CLOSED!
    old_trading_only = {k: v for k, v in old_aapl_backup.items() if k != "stores"}
    r_tr_conflict = client.post("/api/v2/workstation/restore", json={"backup": old_trading_only, "replace": True})
    assert r_tr_conflict.status_code == 409 and r_tr_conflict.get_json()["error"] == "reconciliation_conflict"
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before

    # Full backup (stores + trading): 207 partial restores workstation stores cleanly while refusing trading!
    wl.add_symbol(wl.DEFAULT_ID, "BEFORECONF")
    r_conflict = client.post("/api/v2/workstation/restore", json={"backup": old_aapl_backup, "replace": True})
    assert r_conflict.status_code == 207
    c_body = r_conflict.get_json()
    assert c_body["partial"] is True and c_body["failed"]["trading"]["error"] == "reconciliation_conflict"
    assert "BEFORECONF" not in wl.get(wl.DEFAULT_ID)["symbols"]
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before
    assert risk_manager.count_trades_today() == 1

    # Coordinated live-mode + today live-row preservation DOES reconcile cleanly & keeps daily cap!
    PaperBroker.reset(100_000.0)
    Path(config.TRADE_LOG_PATH).unlink()
    trade_log.log_trade(
        ticker="INFY.NS", action="BUY", mode="live", broker="upstox",
        predicted_pct_change=1.2, current_price=1500.0, predicted_price=1518.0,
        quantity=3, order_value=4500.0, status="FILLED", broker_order_id="LIVE-YEST",
    )
    rows_live = pb.parse_trade_log_csv(Path(config.TRADE_LOG_PATH).read_bytes(), require_header=True)
    rows_live[0]["timestamp"] = f"{yesterday}T14:00:00"
    Path(config.TRADE_LOG_PATH).write_bytes(pb.serialize_trade_log_rows(rows_live))
    trade_log.log_trade(
        ticker="TCS.NS", action="BUY", mode="live", broker="upstox",
        predicted_pct_change=0.8, current_price=3800.0, predicted_price=3830.4,
        quantity=1, order_value=3800.0, status="FILLED", broker_order_id="LIVE-TODAY",
    )
    # Plus matching today AAPL rows to also kill mutant R3 (dedup off) when re-restoring!
    assert risk_manager.count_trades_today() == 1

    resp = client.post("/api/v2/workstation/restore", json={"backup": old_aapl_backup, "replace": True})
    assert resp.status_code == 200
    assert risk_manager.count_trades_today() == 1
    assert len(trade_log.read_all_trades()) == 5  # 2 live + 3 backup yesterday rows
    assert pa.reconcile(PaperBroker().state, trade_log.read_all_trades())["status"] == "reconciled"

    # R3 mutant killer: same-day backup rows re-restored MUST deduplicate identically cleanly
    same_day_backup = pb.export()
    resp2 = client.post("/api/v2/workstation/restore", json={"backup": same_day_backup, "replace": True})
    assert resp2.status_code == 200
    assert len(trade_log.read_all_trades()) == 5
    assert risk_manager.count_trades_today() == 1


def test_n8_windows_cp1252_append_existing_log_promotes_to_utf8_bom_no_mojibake(isolated, client, monkeypatch):
    # Exact Claude Probe G / G3 reproduction on cp1252 Windows!
    monkeypatch.setattr(trade_log, "_FILE_ENCODING", "cp1252")

    # 1. Start with plain ASCII row written in cp1252 (no BOM)
    trade_log.log_trade(
        ticker="AAPL", action="BUY", mode="paper", broker="paper",
        predicted_pct_change=1.0, current_price=150.0, predicted_price=151.5,
        quantity=1, order_value=150.0, status="FILLED", message="ASCII entry",
    )
    assert not Path(config.TRADE_LOG_PATH).read_bytes().startswith(b"\xef\xbb\xbf")

    # 2. Append Unicode row outside cp1252 (`₹`) -> atomically promotes file to UTF-8 BOM (NO mixed encoding!)
    trade_log.log_trade(
        ticker="TCS.NS", action="BUY", mode="paper", broker="paper",
        predicted_pct_change=1.0, current_price=2800.0, predicted_price=2828.0,
        quantity=1, order_value=2800.0, status="FILLED", message="Bought at ₹2,800",
    )
    # 3. Append cp1252-compatible accented row (`café`) afterwards -> written as UTF-8 consistently!
    trade_log.log_trade(
        ticker="MSFT", action="HOLD", mode="paper", broker="paper",
        predicted_pct_change=0.0, current_price=400.0, predicted_price=400.0,
        quantity=0, order_value=0.0, status="N/A", message="café",
    )

    raw_bytes = Path(config.TRADE_LOG_PATH).read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    rows = trade_log.read_all_trades()
    assert [r["message"] for r in rows] == ["ASCII entry", "Bought at ₹2,800", "café"]

    # JSON backup & CSV exports decode identically with ZERO mojibake!
    exp = pb.export(include_workstation=False, include_trading=True)
    assert [r["message"] for r in exp["trade_log"]["rows"]] == ["ASCII entry", "Bought at ₹2,800", "café"]
    csv_rows = pb.parse_trade_log_csv(
        client.get("/api/v2/portfolio/trade-log.csv").get_data(),
        require_header=True,
        encoding="utf-8",
    )
    assert [r["message"] for r in csv_rows] == ["ASCII entry", "Bought at ₹2,800", "café"]

    # Restore Render UTF-8 backup onto cp1252 host
    Path(config.TRADE_LOG_PATH).unlink()
    pb.restore(exp, True)
    assert [r["message"] for r in trade_log.read_all_trades()] == ["ASCII entry", "Bought at ₹2,800", "café"]


def test_invalid_csv_and_corrupted_sources_fail_closed(isolated, client):
    with pytest.raises(json_store.StoreError):
        pb.parse_trade_log_csv(b"", require_header=True)
    with pytest.raises(json_store.StateUnreadable):
        pb.parse_trade_log_csv(b"wrong,header\r\n1,2\r\n")
    hdr = ",".join(trade_log.FIELDNAMES).encode()
    with pytest.raises(json_store.StateUnreadable):
        pb.parse_trade_log_csv(hdr + b"\r\n2026-01-01T10:00:00,AAPL,BUY\r\n")
    with pytest.raises(json_store.StateUnreadable):
        pb.parse_trade_log_csv(hdr + b"\r\n" + b",".join([b"x"] * 15) + b"\r\n")
    with pytest.raises(json_store.StateUnreadable):
        pb.parse_trade_log_csv(hdr + b"\r\n\x00bad\r\n")

    Path(config.TRADE_LOG_PATH).write_bytes(b"corrupt,csv,data\r\n")
    assert client.get("/api/v2/portfolio/trade-log.csv").status_code == 503
    assert client.get("/api/v2/portfolio/trade-log.csv?raw=1").status_code == 503
    assert client.get("/api/v2/workstation/backup").status_code == 200
    assert client.get("/api/v2/workstation/storage").get_json()["trading"]["trade_log"]["readable"] is False

    Path(config.TRADE_LOG_PATH).unlink()
    Path(config.PAPER_PORTFOLIO_PATH).write_bytes(b"{not json")
    assert client.get("/api/v2/portfolio/backup").status_code == 503


def test_malformed_json_invalid_schema_numeric_bounds_and_path_traversal_rejected(isolated, client):
    _seed_sample_state()
    valid = pb.export()
    paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    log_before = Path(config.TRADE_LOG_PATH).read_bytes()

    assert client.post("/api/v2/workstation/restore", data=b"{not-json", content_type="application/json").status_code == 400
    assert client.get("/api/v2/workstation/backup?scope=evil").status_code == 400
    assert client.get("/api/v2/workstation/backup?path=../../etc/passwd").status_code == 400

    base_row = valid["trade_log"]["rows"][0]
    bad_payloads = [
        {"format": pb.FORMAT, "version": True, "paper_portfolio": valid["paper_portfolio"]},
        {"format": pb.FORMAT, "version": 3, "paper_portfolio": valid["paper_portfolio"]},
        {"format": pb.FORMAT, "version": 2},
        {"format": pb.FORMAT, "version": 1, "stores": valid["stores"], "paper_portfolio": valid["paper_portfolio"]},
        {**valid, "extra_field": "unexpected"},
        {**valid, "paper_portfolio": {"exists": False, "state": {"cash": 100, "holdings": {}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": -1, "holdings": {}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": True, "holdings": {}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 1e308, "holdings": {}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {"AAPL": 1e308}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {"AAPL": 1}, "avg_price": {"AAPL": 1e308}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {"../.env": 1}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {"AAPL/foo": 1}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {"AAPL": -5}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {}, "day_start": {"date": "not-a-date", "value": 100.0}}}},
        {**valid, "paper_portfolio": {"exists": True, "state": {"cash": 100.0, "holdings": {}, "path": "/tmp/evil"}}},
        {**valid, "trade_log": {"exists": False, "fieldnames": trade_log.FIELDNAMES, "rows": [base_row]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": ["timestamp"], "rows": []}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{"bad": "row"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "ticker": "../../secret"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "timestamp": "bad-ts"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "quantity": "not-a-num"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "predicted_pct_change": "nan"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "current_price": "inf"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "predicted_price": "-inf"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "order_value": "NaN"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "quantity": "inf"}]}},
        {**valid, "trade_log": {"exists": True, "fieldnames": trade_log.FIELDNAMES, "rows": [{**base_row, "current_price": "1e20"}]}},
    ]
    for bad in bad_payloads:
        resp = client.post("/api/v2/workstation/restore", json={"backup": bad, "replace": True})
        assert resp.status_code == 400 and resp.get_json()["error"] == "invalid_backup", bad

    inf_state = json.loads(json.dumps(valid))
    inf_state["paper_portfolio"]["state"]["holdings"]["AAPL"] = float("inf")
    with pytest.raises(json_store.StoreError) as exc_inf:
        pb.restore(inf_state, True)
    assert exc_inf.value.code == "invalid_backup"

    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before
    assert not (isolated.parent / "evil").exists()


def test_atomic_cross_store_rollback_double_fault_and_base_exception(isolated, monkeypatch):
    _seed_sample_state()
    backup_full = pb.export()
    backup_full["stores"]["watchlists"]["watchlists"][0]["name"] = "AfterRestoreWL"
    backup_full["paper_portfolio"]["state"]["cash"] = 42_000.0
    backup_full["trade_log"]["rows"] = backup_full["trade_log"]["rows"][:1]
    backup_trading = {k: v for k, v in backup_full.items() if k != "stores"}

    wl_before = Path(config.WATCHLIST_PATH).read_bytes()
    alerts_before = Path(config.ALERTS_PATH).read_bytes()
    paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    log_before = Path(config.TRADE_LOG_PATH).read_bytes()

    import alerts as alerts_mod
    import trading.brokers.paper_broker as pb_mod
    orig_atomic = pb_mod._atomic_write
    orig_alerts_save = alerts_mod._STORE._save

    # 1. Independent Phase A store-boundary rollback: alerts failure rolls back watchlists & screener_presets
    def fail_alerts_save(*a, **kw):
        raise json_store.StorageError("Simulated disk failure writing alerts")

    with monkeypatch.context() as mc:
        mc.setattr(alerts_mod._STORE, "_save", fail_alerts_save)
        with pytest.raises(json_store.StorageError, match="rolled back"):
            pb.restore(backup_full, True)
    assert Path(config.WATCHLIST_PATH).read_bytes() == wl_before
    assert Path(config.ALERTS_PATH).read_bytes() == alerts_before
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before

    # 2. Trading-boundary rollback (trading-only): trade_log failure rolls back paper_portfolio, .bak & archives
    def fail_on_trade_log(path, data):
        if os.path.abspath(path) == os.path.abspath(config.TRADE_LOG_PATH):
            raise OSError("Simulated disk failure writing trade_log.csv")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", fail_on_trade_log)
        with pytest.raises(json_store.StorageError, match="rolled back"):
            pb.restore(backup_trading, True)

    assert Path(config.WATCHLIST_PATH).read_bytes() == wl_before
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before
    assert not Path(config.TRADE_LOG_PATH + ".bak").exists()
    assert not glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*")

    # 2b. Full backup when trade_log fails Stage 2: stores stay restored (NOT unnecessarily rolled back) & trading rolls back cleanly!
    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", fail_on_trade_log)
        res_p = pb.restore(backup_full, True)
    assert res_p["partial"] is True and res_p["failed"]["trading"]["error"] == "storage_error"
    assert wl.list_all()["watchlists"][0]["name"] == "AfterRestoreWL"
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before

    # 3. Double fault within trading -> NEVER falsely claims "nothing was changed"
    calls = {"paper": 0}
    def double_fault(path, data):
        ap = os.path.abspath(path)
        if ap == os.path.abspath(config.TRADE_LOG_PATH):
            raise OSError("Disk full on trade_log")
        if ap == os.path.abspath(config.PAPER_PORTFOLIO_PATH):
            calls["paper"] += 1
            if calls["paper"] == 2:
                raise OSError("Disk full rolling back paper_portfolio")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", double_fault)
        with pytest.raises(json_store.StorageError) as exc_df:
            pb.restore(backup_trading, True)
    msg_df = str(exc_df.value)
    assert "nothing was changed" not in msg_df.lower()
    assert "rollback failed" in msg_df.lower() and "paper_portfolio" in msg_df

    pb_mod._atomic_write(config.PAPER_PORTFOLIO_PATH, paper_before)

    # 4. BaseException (KeyboardInterrupt) rolls back trading & re-raises cleanly
    def interrupt_on_trade_log(path, data):
        if os.path.abspath(path) == os.path.abspath(config.TRADE_LOG_PATH):
            raise KeyboardInterrupt("Simulated SIGINT mid-restore")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", interrupt_on_trade_log)
        with pytest.raises(KeyboardInterrupt):
            pb.restore(backup_trading, True)

    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before


def test_f7_csv_export_neutralizes_formulas_without_altering_stored_log(isolated, client):
    _seed_sample_state()
    trade_log.log_trade(
        ticker="AAPL", action="BUY", mode="paper", broker="paper",
        predicted_pct_change=-2.5, current_price=150.0, predicted_price=146.25,
        quantity=1, order_value=150.0, status="FILLED",
        broker_order_id="=cmd|'/C calc'!A0", message='=HYPERLINK("http://evil.example","click")',
    )
    trade_log.log_trade(
        ticker="MSFT", action="HOLD", mode="paper", broker="paper",
        predicted_pct_change=0.0, current_price=400.0, predicted_price=400.0,
        quantity=0, order_value=0.0, status="N/A", message="+1+1\t@SUM(A1:A2)",
    )

    safe_resp = client.get("/api/v2/portfolio/trade-log.csv")
    assert safe_resp.status_code == 200
    safe_rows = pb.parse_trade_log_csv(safe_resp.get_data(), require_header=True)
    assert safe_rows[-2]["broker_order_id"] == "'=cmd|'/C calc'!A0"
    assert safe_rows[-2]["message"] == '\'=HYPERLINK("http://evil.example","click")'
    assert safe_rows[-1]["message"].startswith("'+")
    assert safe_rows[-2]["predicted_pct_change"] == "-2.5000"

    raw_resp = client.get("/api/v2/portfolio/trade-log.csv?raw=1")
    assert raw_resp.status_code == 200
    raw_rows = pb.parse_trade_log_csv(raw_resp.get_data(), require_header=True)
    assert raw_rows[-2]["broker_order_id"] == "=cmd|'/C calc'!A0"
    assert trade_log.read_all_trades()[-2]["broker_order_id"] == "=cmd|'/C calc'!A0"
    assert client.get("/api/v2/portfolio/trade-log.csv?raw=maybe").status_code == 400
    assert client.get("/api/v2/portfolio/trade-log.csv?other=1").status_code == 400


def test_f9_deterministic_export_snapshot_locking_and_concurrent_restore(isolated, monkeypatch):
    PaperBroker.reset(100_000.0)
    b0 = PaperBroker()
    with b0.transaction():
        r0 = b0.place_order("AAPL", "BUY", 1, price=100.0)
        trade_log.log_trade(
            ticker="AAPL", action="BUY", mode="paper", broker="paper",
            predicted_pct_change=1.0, current_price=100.0, predicted_price=101.0,
            quantity=1, order_value=100.0, status="FILLED", broker_order_id=r0["broker_order_id"],
        )

    orig_read_log = pb._read_trade_log_snapshot_locked
    mid_export_entered = threading.Event()
    import trading.brokers.paper_broker as pb_mod

    def interleaved_read_log(*a, **kw):
        assert pb_mod._STATE_LOCK._is_owned()
        mid_export_entered.set()
        time.sleep(0.08)
        return orig_read_log(*a, **kw)

    def delayed_order():
        assert mid_export_entered.wait(timeout=5)
        b = PaperBroker()
        with b.transaction():
            r = b.place_order("AAPL", "BUY", 1, price=100.0)
            trade_log.log_trade(
                ticker="AAPL", action="BUY", mode="paper", broker="paper",
                predicted_pct_change=1.0, current_price=100.0, predicted_price=101.0,
                quantity=1, order_value=100.0, status="FILLED", broker_order_id=r["broker_order_id"],
            )

    with monkeypatch.context() as mc:
        mc.setattr(pb, "_read_trade_log_snapshot_locked", interleaved_read_log)
        t_writer = threading.Thread(target=delayed_order)
        t_writer.start()
        snap = pb.export(include_workstation=False, include_trading=True)
        assert snap["paper_portfolio"]["state"]["holdings"]["AAPL"] == 1
        assert len(snap["trade_log"]["rows"]) == 1
        assert pa.reconcile(snap["paper_portfolio"]["state"], snap["trade_log"]["rows"])["status"] == "reconciled"
        t_writer.join(timeout=5)

    target_snap = pb.export(include_workstation=False, include_trading=True)
    orig_pb_atomic = pb_mod._atomic_write
    restore_mid_stage2 = threading.Event()
    timeline: list[str] = []

    def gated_trade_log_commit(path, data):
        if os.path.abspath(path) == os.path.abspath(config.TRADE_LOG_PATH):
            restore_mid_stage2.set()
            time.sleep(0.08)
        return orig_pb_atomic(path, data)

    def blocked_order():
        assert restore_mid_stage2.wait(timeout=5)
        bk = PaperBroker()
        with bk.transaction():
            timeline.append("order_entered")
            r = bk.place_order("AAPL", "BUY", 1, price=100.0)
            trade_log.log_trade(
                ticker="AAPL", action="BUY", mode="paper", broker="paper",
                predicted_pct_change=1.0, current_price=100.0, predicted_price=101.0,
                quantity=1, order_value=100.0, status="FILLED", broker_order_id=r["broker_order_id"],
            )

    # Clear disk so concurrent restore matches empty target -> reconciles cleanly
    PaperBroker.reset(100_000.0)
    Path(config.TRADE_LOG_PATH).unlink()
    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", gated_trade_log_commit)
        tb = threading.Thread(target=blocked_order)
        tb.start()
        pb.restore(target_snap, True)
        timeline.append("restore_finished")
        tb.join(timeout=5)
    assert timeline == ["restore_finished", "order_entered"]

    # B15 mutant killer: verify _SIZE_AFTER_OUR_LAST_WRITE set directly by pb.restore
    abs_t = os.path.abspath(config.TRADE_LOG_PATH)
    trade_log._SIZE_AFTER_OUR_LAST_WRITE.pop(abs_t, None)
    pb.restore(pb.export(include_workstation=False, include_trading=True), True)
    assert trade_log._SIZE_AFTER_OUR_LAST_WRITE.get(abs_t) == os.path.getsize(abs_t)
    trade_log.log_trade("NVDA", "HOLD", "paper", "paper", 0.0, 100.0, 100.0)
    assert trade_log._SIZE_AFTER_OUR_LAST_WRITE.get(abs_t) == os.path.getsize(abs_t)


def test_auth_csrf_and_oversized_backup_enforcement(isolated, monkeypatch):
    import app as webapp
    from webapp import api_v2
    api_v2._hits.clear()
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "true")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("WEBAPP_ADMIN_PASSWORD", "test-secret-pass-123")
    monkeypatch.setattr(config, "WEBAPP_ADMIN_PASSWORD", "test-secret-pass-123")
    monkeypatch.delenv("WEBAPP_API_KEY", raising=False)
    monkeypatch.setattr(config, "WEBAPP_API_KEY", "")

    anon = webapp.app.test_client()
    for path in (
        "/api/v2/workstation/storage",
        "/api/v2/workstation/backup",
        "/api/v2/portfolio/backup",
        "/api/v2/portfolio/trade-log.csv",
        "/api/v2/portfolio/trade-log.csv?raw=1",
    ):
        assert anon.get(path).status_code == 401
    assert anon.post("/api/v2/workstation/restore", json={"backup": {}, "replace": True}).status_code == 401

    csrf_resp = anon.get("/api/v2/auth/status").get_json()
    login_r = anon.post(
        "/api/v2/auth/login",
        json={"username": "admin", "password": "test-secret-pass-123"},
        headers={"X-CSRF-Token": csrf_resp["csrf_token"]},
    )
    assert login_r.status_code == 200
    tok = login_r.get_json()["csrf_token"]

    assert anon.post("/api/v2/workstation/restore", json={"backup": pb.export(), "replace": True}).status_code == 403
    assert anon.post(
        "/api/v2/workstation/restore",
        json={"backup": pb.export(), "replace": True},
        headers={"X-CSRF-Token": tok, "Origin": "https://evil.example"},
    ).status_code == 403
    huge = ('{"backup": {"pad": "' + ("x" * (pb.MAX_BACKUP_BYTES + 1024)) + '"}, "replace": true}').encode()
    r_big = anon.post(
        "/api/v2/workstation/restore",
        data=huge,
        content_type="application/json",
        headers={"X-CSRF-Token": tok},
    )
    assert r_big.status_code in (400, 413)


def test_settings_and_portfolio_backup_ui_e2e(tmp_path):
    if os.environ.get("STOCK_E2E", "1") == "0":
        pytest.skip("STOCK_E2E=0")
    sync_api = pytest.importorskip("playwright.sync_api")
    import market_data as md
    import news_feed
    from werkzeug.serving import make_server
    from tests.test_v17_market_data import Fake, raw
    from webapp import app as webapp_mod, api_v2

    mp = pytest.MonkeyPatch()
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY",
              "XAI_API_KEY", "GROK_API_KEY", "UPSTOX_ACCESS_TOKEN", "GROWW_API_KEY", "RENDER"):
        mp.delenv(k, raising=False)
    mp.delenv("WEBAPP_AUTH_ENABLED", raising=False)
    mp.setattr(config, "WATCHLIST_PATH", str(tmp_path / "wl.json"))
    mp.setattr(config, "SCREENER_PRESETS_PATH", str(tmp_path / "pr.json"))
    mp.setattr(config, "ALERTS_PATH", str(tmp_path / "al.json"))
    mp.setattr(config, "RESEARCH_PATH", str(tmp_path / "res.json"))
    mp.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    mp.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "trade_log.csv"))
    mp.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10000)
    mp.setattr(md, "_service", md.MarketDataService([Fake("yahoo", raw=raw(price=150.0))]))
    mp.setattr(news_feed, "get_news", lambda *a, **k: {"status": "not_configured", "message": "none", "items": [], "errors": []})
    api_v2._hits.clear()

    b = PaperBroker(starting_cash=100_000.0)
    with b.transaction():
        r1 = b.place_order("AAPL", "BUY", 4, price=150.0)
        trade_log.log_trade(
            ticker="AAPL", action="BUY", mode="paper", broker="paper",
            predicted_pct_change=1.5, current_price=150.0, predicted_price=152.25,
            quantity=4, order_value=600.0, status="FILLED",
            broker_order_id=r1["broker_order_id"], message=r1["message"],
        )

    srv = make_server("127.0.0.1", 0, webapp_mod.app, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    pw_ctx = sync_api.sync_playwright().start()
    browser = None
    for ch in (None, "msedge", "chrome"):
        try:
            browser = pw_ctx.chromium.launch(headless=True, channel=ch) if ch else pw_ctx.chromium.launch(headless=True)
            break
        except Exception:  # noqa: BLE001
            continue
    if browser is None:
        srv.shutdown(); th.join(timeout=5); pw_ctx.stop(); mp.undo()
        pytest.skip("No headless Chromium/Edge/Chrome browser available")
    try:
        ctx = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 820})
        page = ctx.new_page()
        console_errors = []
        page.on("pageerror", lambda e: console_errors.append(str(e)))

        page.goto(f"{base_url}/#/portfolio", wait_until="domcontentloaded")
        page.get_by_role("button", name="⤓ Export trade log CSV").wait_for()
        page.get_by_role("button", name="⤓ Raw CSV (export only)").wait_for()
        with page.expect_download() as csv_dl:
            page.get_by_role("button", name="⤓ Export trade log CSV").click()
        assert len(pb.parse_trade_log_csv(Path(csv_dl.value.path()).read_bytes(), require_header=True)) == 1
        with page.expect_download() as raw_dl:
            page.get_by_role("button", name="⤓ Raw CSV (export only)").click()
        assert len(pb.parse_trade_log_csv(Path(raw_dl.value.path()).read_bytes(), require_header=True)) == 1

        page.goto(f"{base_url}/#/settings", wait_until="domcontentloaded")
        page.locator("#ws-restore-file").wait_for()
        body_text = page.locator("main").inner_text()
        assert "Paper portfolio" in body_text and "Trade log (CSV)" in body_text
        assert "Raw CSV (export only)" in body_text
        assert "NOT automatically restorable" in body_text
        with page.expect_download() as v2_dl:
            page.get_by_role("button", name="⤓ Download backup").click()
        v2_obj = json.loads(Path(v2_dl.value.path()).read_text(encoding="utf-8"))
        assert v2_obj["version"] == 2 and v2_obj["paper_portfolio"]["state"]["holdings"] == {"AAPL": 4}
        assert len(v2_obj["trade_log"]["rows"]) == 1

        PaperBroker.reset(10.0)
        Path(config.TRADE_LOG_PATH).unlink()
        f = tmp_path / "ui-v2.json"
        f.write_text(json.dumps(v2_obj), encoding="utf-8")
        page.set_input_files("#ws-restore-file", str(f))
        page.locator(".note.warn", has_text="Version 2 backup").wait_for()
        assert page.get_by_role("button", name="Restore backup").is_disabled()
        page.check("#ws-restore-ok")
        page.get_by_role("button", name="Restore backup").click()
        page.locator(".wl-msg.ok", has_text="Restored:").wait_for()
        assert PaperBroker().get_position("AAPL") == 4
        assert len(trade_log.read_all_trades()) == 1

        # UI partial-restore E2E verification (N11): corrupt existing disk log -> stores restore, trading untouched!
        corrupt_disk = b"wrong,header\r\ncorrupted,row\r\n"
        Path(config.TRADE_LOG_PATH).write_bytes(corrupt_disk)
        paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
        wl.add_symbol(wl.DEFAULT_ID, "PARTIALCHECK")
        page.set_input_files("#ws-restore-file", str(f))
        page.check("#ws-restore-ok")
        page.get_by_role("button", name="Restore backup").click()
        page.locator(".wl-msg.err", has_text="Partial restore:").wait_for()
        assert page.locator(".wl-msg.ok").count() == 0
        page.locator(".note.warn", has_text="Trading restoration was refused").wait_for()
        assert "PARTIALCHECK" not in wl.get(wl.DEFAULT_ID)["symbols"]
        assert Path(config.TRADE_LOG_PATH).read_bytes() == corrupt_disk
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before

        # UI double-fault E2E verification (R5-1): main rollback fails -> NEVER claims "remains unchanged" and keeps .bak!
        import trading.brokers.paper_broker as pb_mod
        PaperBroker.reset(77_000.0)
        Path(config.TRADE_LOG_PATH).unlink(missing_ok=True)
        trade_log._ensure_log_exists()
        log_valid = Path(config.TRADE_LOG_PATH).read_bytes()
        pre_77k = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
        orig_atomic = pb_mod._atomic_write
        df_calls = {"paper": 0}

        def ui_double_fault(path, data):
            ap = os.path.abspath(path)
            if ap == os.path.abspath(config.TRADE_LOG_PATH):
                raise OSError("Simulated trade_log write failure")
            if ap == os.path.abspath(config.PAPER_PORTFOLIO_PATH):
                df_calls["paper"] += 1
                if df_calls["paper"] == 2:
                    raise PermissionError("Simulated locked paper.json on rollback")
            return orig_atomic(path, data)

        with mp.context() as mc_df:
            mc_df.setattr(pb_mod, "_atomic_write", ui_double_fault)
            page.set_input_files("#ws-restore-file", str(f))
            page.check("#ws-restore-ok")
            page.get_by_role("button", name="Restore backup").click()
            err_loc = page.locator(".wl-msg.err", has_text="TRADING ROLLBACK FAILED")
            err_loc.wait_for()
            err_text = err_loc.inner_text()
            assert "remains unchanged" not in err_text.lower()
            assert "recovery copies retained" in err_text.lower()
        assert Path(config.PAPER_PORTFOLIO_PATH + ".bak").read_bytes() == pre_77k
        assert Path(config.TRADE_LOG_PATH).read_bytes() == log_valid
        assert not console_errors
        ctx.close()
    finally:
        browser.close(); pw_ctx.stop(); srv.shutdown(); th.join(timeout=10); mp.undo()


def test_n9b_inherited_inconsistency_recovers_while_introduced_conflict_fails_closed(isolated, client):
    import tracemalloc  # keep unused check harmless
    del tracemalloc
    # Probe 1a: Source host had watchlist 'Core', AAPL x2 + MSFT x3 + TCS x4 in paper_portfolio,
    # and crash-truncated audit log mid-TCS row (quarantined verbatim).
    core_wl = wl.create("Core")
    wl.add_symbol(core_wl["id"], "TCS.NS")
    b = PaperBroker(starting_cash=100_000.0)
    with b.transaction():
        r1 = b.place_order("AAPL", "BUY", 2, price=150.0)
        trade_log.log_trade("AAPL", "BUY", "paper", "paper", 1.0, 150.0, 151.5, 2, 300.0, "FILLED", r1["broker_order_id"], "aapl")
        r2 = b.place_order("MSFT", "BUY", 3, price=200.0)
        trade_log.log_trade("MSFT", "BUY", "paper", "paper", 1.0, 200.0, 202.0, 3, 600.0, "FILLED", r2["broker_order_id"], "msft")
        b.place_order("TCS.NS", "BUY", 4, price=3000.0)

    hdr = (",".join(trade_log.FIELDNAMES) + "\r\n").encode("utf-8")
    valid_bytes = Path(config.TRADE_LOG_PATH).read_bytes()
    damaged_tail = b'2026-11-29T10:00:00,TCS.NS,BUY,paper,paper,1.0,3000.0,3030.0,4,12000.0,FIL'
    crash_log_bytes = valid_bytes + damaged_tail
    Path(config.TRADE_LOG_PATH).write_bytes(crash_log_bytes)

    crash_backup = client.get("/api/v2/workstation/backup").get_json()
    assert len(crash_backup["trade_log"]["rows"]) == 2
    assert "quarantine_raw_b64" in crash_backup["trade_log"]

    # Wipe host (fresh Render container / empty disk) -> MUST restore Core + portfolio + 2 rows + quarantine!
    for p in (config.WATCHLIST_PATH, config.PAPER_PORTFOLIO_PATH, config.TRADE_LOG_PATH):
        if os.path.exists(p):
            os.unlink(p)

    r_crash = client.post("/api/v2/workstation/restore", json={"backup": crash_backup, "replace": True})
    assert r_crash.status_code == 200
    body_c = r_crash.get_json()
    assert body_c["status"] == "complete" and body_c["partial"] is False
    assert any("inherited reconciliation mismatch" in w.lower() for w in body_c.get("warnings", []))
    assert body_c["details"]["trading_reconciliation"]["inherited_from_backup"] is True
    assert body_c["details"]["trading_reconciliation"]["status"] == "inconsistent"
    assert any(w["name"] == "Core" for w in wl.list_all()["watchlists"])
    assert PaperBroker().state["holdings"] == {"AAPL": 2, "MSFT": 3, "TCS.NS": 4}
    assert len(trade_log.read_all_trades()) == 2
    q_name = body_c["details"]["trade_log"]["quarantine_file"]
    assert (Path(config.TRADE_LOG_PATH).parent / q_name).read_bytes() == crash_log_bytes

    # Probe 1b: Audit-gap source backup (/paper/order succeeded for TCS.NS but audit append failed -> missing row, NO quarantine)
    Path(config.TRADE_LOG_PATH).write_bytes(valid_bytes)  # clean valid 2 rows (AAPL, MSFT), missing TCS.NS in CSV
    gap_backup = client.get("/api/v2/workstation/backup").get_json()
    assert "quarantine_raw_b64" not in gap_backup["trade_log"]
    for p in (config.WATCHLIST_PATH, config.PAPER_PORTFOLIO_PATH, config.TRADE_LOG_PATH):
        if os.path.exists(p):
            os.unlink(p)

    r_gap = client.post("/api/v2/workstation/restore", json={"backup": gap_backup, "replace": True})
    assert r_gap.status_code == 200
    assert r_gap.get_json()["details"]["trading_reconciliation"]["inherited_from_backup"] is True
    assert PaperBroker().get_position("TCS.NS") == 4
    assert len(trade_log.read_all_trades()) == 2

    # Probe 1c: Restoring inherited backup onto host with live-mode today row succeeds & preserves live daily cap!
    PaperBroker.reset(100_000.0)
    Path(config.TRADE_LOG_PATH).unlink()
    trade_log.log_trade("INFY.NS", "BUY", "live", "upstox", 1.0, 1500.0, 1515.0, 1, 1500.0, "FILLED", "L-TODAY")
    r_live = client.post("/api/v2/workstation/restore", json={"backup": gap_backup, "replace": True})
    assert r_live.status_code == 200
    assert risk_manager.count_trades_today() == 3  # 2 restored today fills + 1 preserved today live row
    assert any(r["broker_order_id"] == "L-TODAY" for r in trade_log.read_all_trades())

    # Probe 1d: Restoring even a self-inconsistent backup onto a host holding today's NEW paper fill (NVDA)
    # introduces extra paper fill conflict -> MUST refuse trading (207 partial / 409 trading-only) cleanly!
    PaperBroker.reset(100_000.0)
    Path(config.TRADE_LOG_PATH).unlink()
    bm = PaperBroker()
    with bm.transaction():
        rn = bm.place_order("NVDA", "BUY", 1, price=120.0)
        trade_log.log_trade("NVDA", "BUY", "paper", "paper", 1.0, 120.0, 121.2, 1, 120.0, "FILLED", rn["broker_order_id"])
    paper_nvda = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    log_nvda = Path(config.TRADE_LOG_PATH).read_bytes()
    wl.delete(wl.list_all()["watchlists"][1]["id"]) if len(wl.list_all()["watchlists"]) > 1 else None

    r_mixed = client.post("/api/v2/workstation/restore", json={"backup": gap_backup, "replace": True})
    assert r_mixed.status_code == 207
    assert r_mixed.get_json()["failed"]["trading"]["error"] == "reconciliation_conflict"
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_nvda
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_nvda
    assert any(w["name"] == "Core" for w in wl.list_all()["watchlists"])

    gap_trading_only = {k: v for k, v in gap_backup.items() if k != "stores"}
    r_mixed_tr = client.post("/api/v2/workstation/restore", json={"backup": gap_trading_only, "replace": True})
    assert r_mixed_tr.status_code == 409 and r_mixed_tr.get_json()["error"] == "reconciliation_conflict"
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_nvda
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_nvda

    # Single-section paper_portfolio-only backup cannot blindly pair with incompatible disk trade_log!
    single_paper_backup = {"format": pb.FORMAT, "version": 2, "paper_portfolio": gap_backup["paper_portfolio"]}
    r_single = client.post("/api/v2/workstation/restore", json={"backup": single_paper_backup, "replace": True})
    assert r_single.status_code == 409 and r_single.get_json()["error"] == "reconciliation_conflict"
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_nvda


def test_n10_recovery_copy_failures_refuse_trading_and_preserve_all_protected_files(isolated, client, monkeypatch):
    _seed_sample_state()
    wl.add_symbol(wl.DEFAULT_ID, "N10SAVE")
    full_target = pb.export()
    full_target["stores"]["watchlists"]["watchlists"][0]["symbols"] = ["AAPL"]
    full_target["paper_portfolio"]["state"]["cash"] = 55_000.0
    trading_target = {k: v for k, v in full_target.items() if k != "stores"}

    # Mutate disk trading state so new restore differs cleanly and requires .bak + .bak-* creation
    PaperBroker.reset(80_000.0)
    trade_log._ensure_log_exists()
    paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    log_before = Path(config.TRADE_LOG_PATH).read_bytes()

    import trading.brokers.paper_broker as pb_mod
    orig_atomic = pb_mod._atomic_write

    # 1. Both .bak and .bak-* fail -> trading refused, ZERO files modified, stores still restore cleanly on full backup!
    def fail_recovery_copies(path, data):
        name = os.path.basename(path)
        if ".bak" in name:
            raise PermissionError("Simulated permission denied on recovery copy")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", fail_recovery_copies)
        with pytest.raises(json_store.StorageError, match="recovery copy creation failed"):
            pb.restore(trading_target, True)
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
        assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before
        assert not Path(config.PAPER_PORTFOLIO_PATH + ".bak").exists()
        assert not glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*")

        # Full backup restores valid stores (207 partial) while refusing destructive trading replacement!
        res_p = client.post("/api/v2/workstation/restore", json={"backup": full_target, "replace": True})
        assert res_p.status_code == 207
        body_p = res_p.get_json()
        assert body_p["failed"]["trading"]["error"] == "storage_error"
        assert "N10SAVE" not in wl.get(wl.DEFAULT_ID)["symbols"]
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
        assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before

    # 2. .bak succeeds (written fresh with had_bak=False) and .bak-* archive fails -> rolls back .bak cleanly too!
    def fail_archive_only(path, data):
        if ".bak-" in os.path.basename(path):
            raise OSError("Simulated disk full writing archive")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", fail_archive_only)
        with pytest.raises(json_store.StorageError, match="archive creation failed"):
            pb.restore(trading_target, True)
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before
    assert not Path(config.PAPER_PORTFOLIO_PATH + ".bak").exists()
    assert not Path(config.TRADE_LOG_PATH + ".bak").exists()

    # 3. Silent no-op on .bak (did not write) -> verification catches missing copy & refuses!
    def silent_noop_bak(path, data):
        if path.endswith(".bak"):
            return  # silently skip writing
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", silent_noop_bak)
        with pytest.raises(json_store.StorageError, match="Verification of recovery copy"):
            pb.restore(trading_target, True)
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before

    # 4. Existing .bak preserved byte-for-byte on archive failure + double-fault rollback reporting!
    old_bak = b'{"old_bak": true}'
    Path(config.PAPER_PORTFOLIO_PATH + ".bak").write_bytes(old_bak)
    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", fail_archive_only)
        with pytest.raises(json_store.StorageError, match="rolled back"):
            pb.restore(trading_target, True)
    assert Path(config.PAPER_PORTFOLIO_PATH + ".bak").read_bytes() == old_bak

    def double_fault_on_bak_rollback(path, data):
        if path.endswith(".bak") and data == old_bak:
            raise OSError("Simulated .bak rollback failure")
        if ".bak-" in os.path.basename(path):
            raise OSError("Archive write failed")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", double_fault_on_bak_rollback)
        with pytest.raises(json_store.StorageError, match="rollback failed"):
            pb.restore(trading_target, True)


def test_n9_bounded_restore_memory_and_limit_enforcement(isolated, client):
    import tracemalloc
    assert pb.MAX_EXISTING_LOG_RESTORE_BYTES == 10_000_000
    _seed_sample_state()
    full_b = pb.export()
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    full_b["paper_portfolio"]["state"] = {"cash": 99_850.0, "holdings": {"AAPL": 1}, "avg_price": {"AAPL": 150.0}}
    full_b["trade_log"]["rows"] = [{
        **full_b["trade_log"]["rows"][0], "timestamp": f"{yesterday}T10:00:00",
        "quantity": "1", "order_value": "150.00", "current_price": "150.0000", "predicted_price": "150.0000",
    }]
    trading_b = {k: v for k, v in full_b.items() if k != "stores"}

    # 1. Existing file just over MAX_EXISTING_LOG_RESTORE_BYTES (10.0 MB):
    #    refused BEFORE loading into memory (413 on trading-only, 207 partial on full backup)!
    hdr = (",".join(trade_log.FIELDNAMES) + "\r\n").encode("ascii")
    row_line = f"{yesterday}T10:00:00.000000,HOLD,HOLD,paper,paper,0,100.0,100.0,0,0.0,N/A,P,ok\r\n".encode("ascii")
    repeat_over = (pb.MAX_EXISTING_LOG_RESTORE_BYTES // len(row_line)) + 50
    with open(config.TRADE_LOG_PATH, "wb") as f:
        f.write(hdr)
        f.write(row_line * repeat_over)
    over_size = os.path.getsize(config.TRADE_LOG_PATH)
    assert over_size > pb.MAX_EXISTING_LOG_RESTORE_BYTES
    paper_before = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()

    wl.add_symbol(wl.DEFAULT_ID, "N9OVER")
    r_tr = client.post("/api/v2/workstation/restore", json={"backup": trading_b, "replace": True})
    assert r_tr.status_code == 413 and r_tr.get_json()["error"] == "too_large"
    assert os.path.getsize(config.TRADE_LOG_PATH) == over_size
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == paper_before

    r_full = client.post("/api/v2/workstation/restore", json={"backup": full_b, "replace": True})
    assert r_full.status_code == 207 and r_full.get_json()["failed"]["trading"]["error"] == "too_large"
    assert "N9OVER" not in wl.get(wl.DEFAULT_ID)["symbols"]
    assert os.path.getsize(config.TRADE_LOG_PATH) == over_size

    # 2. Realistic ~9.2 MB existing log (~110k historical HOLD rows + 1 live + 1 today row) UNDER 10 MB cap:
    #    streaming merge keeps peak Python heap sharply bounded (no 110k dict allocation -> < 60 MB peak)!
    live_line = f"{_dt.date.today().isoformat()}T09:15:00,TCS.NS,BUY,live,upstox,1.0,3000.0,3030.0,1,3000.0,FILLED,LIVE-N9,ok\r\n".encode("ascii")
    repeat_under = (9_200_000 // len(row_line))
    with open(config.TRADE_LOG_PATH, "wb") as f:
        f.write(hdr)
        f.write(row_line * repeat_under)
        f.write(live_line)
    assert os.path.getsize(config.TRADE_LOG_PATH) <= pb.MAX_EXISTING_LOG_RESTORE_BYTES

    tracemalloc.start()
    try:
        res_ok = pb.restore(full_b, True)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert res_ok["status"] == "complete"
    assert peak_bytes < 60_000_000, f"Unexpectedly high peak heap: {peak_bytes / 1e6:.1f} MB"
    final_rows = trade_log.read_all_trades()
    assert len(final_rows) == 2  # preserved LIVE-N9 + restored backup AAPL
    assert any(r["broker_order_id"] == "LIVE-N9" for r in final_rows)


def test_n12_export_trade_log_csv_bytes_both_modes(isolated):
    _seed_sample_state()
    trade_log.log_trade("AAPL", "HOLD", "paper", "paper", 0.0, 150.0, 150.0, 0, 0.0, "N/A", "=EVIL()", "=HYPERLINK()")
    safe_bytes = pb.export_trade_log_csv_bytes(raw=False)
    raw_bytes = pb.export_trade_log_csv_bytes(raw=True)
    assert isinstance(safe_bytes, bytes) and isinstance(raw_bytes, bytes)
    assert b"'=HYPERLINK()" in safe_bytes
    assert b"'=HYPERLINK()" not in raw_bytes


def test_r5_1_double_fault_rollback_preserves_recovery_copies_and_reports_truthfully(isolated, client, monkeypatch):
    """R5-1: when main-file rollback fails, preserve .bak & archive intact and NEVER claim live data is unchanged."""
    import trading.brokers.paper_broker as pb_mod
    _seed_sample_state()
    wl.add_symbol(wl.DEFAULT_ID, "R51MARK")
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()

    full_target = pb.export()
    full_target["stores"]["watchlists"]["watchlists"][0]["symbols"] = ["AAPL"]
    full_target["paper_portfolio"]["state"] = {"cash": 55_000.0, "holdings": {}, "avg_price": {}}
    full_target["trade_log"]["rows"] = [{
        **full_target["trade_log"]["rows"][0], "timestamp": f"{yesterday}T10:00:00",
        "action": "HOLD", "status": "N/A", "quantity": "0", "order_value": "0.0",
    }]
    trading_target = {k: v for k, v in full_target.items() if k != "stores"}

    # Setup disk with pre-restore 77,000 portfolio, an older .bak (cash=1.0), and clean historical log
    PaperBroker.reset(77_000.0)
    pre_77k = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    old_bak = b'{"cash": 1.0, "holdings": {}}'
    Path(config.PAPER_PORTFOLIO_PATH + ".bak").write_bytes(old_bak)
    trade_log._ensure_log_exists()
    log_before = Path(config.TRADE_LOG_PATH).read_bytes()

    orig_atomic = pb_mod._atomic_write

    # 1. Control: normal clean rollback (trade_log fails, paper rollback SUCCEEDS) reverts .bak to old_bak & removes archive
    def clean_single_fault(path, data):
        if os.path.abspath(path) == os.path.abspath(config.TRADE_LOG_PATH):
            raise OSError("Transient trade_log failure")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", clean_single_fault)
        res_clean = client.post("/api/v2/workstation/restore", json={"backup": full_target, "replace": True})
    assert res_clean.status_code == 207
    clean_j = res_clean.get_json()
    assert clean_j["status"] == "partial" and clean_j["preserved_unchanged"] is True and clean_j["rollback_failed"] is False
    assert clean_j["failed"]["trading"]["preserved_unchanged"] is True
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == pre_77k
    assert Path(config.PAPER_PORTFOLIO_PATH + ".bak").read_bytes() == old_bak
    assert not glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*")

    # 2. Genuine double fault (stores + trading via HTTP 207):
    #    paper.json main write succeeds (55k), trade_log main write fails, paper.json rollback ALSO fails!
    wl.add_symbol(wl.DEFAULT_ID, "R51STORE")
    calls = {"paper": 0}

    def double_fault(path, data):
        ap = os.path.abspath(path)
        if ap == os.path.abspath(config.TRADE_LOG_PATH):
            raise OSError("Simulated disk failure on trade_log write")
        if ap == os.path.abspath(config.PAPER_PORTFOLIO_PATH):
            calls["paper"] += 1
            if calls["paper"] == 2:
                raise PermissionError("Simulated locked paper.json during rollback")
        return orig_atomic(path, data)

    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", double_fault)
        r_df = client.post("/api/v2/workstation/restore", json={"backup": full_target, "replace": True})

    assert r_df.status_code == 207
    df_body = r_df.get_json()
    assert df_body["status"] == "partial_rollback_failed"
    assert df_body["partial"] is True
    assert df_body["rollback_failed"] is True
    assert df_body["preserved_unchanged"] is False
    assert "watchlists" in df_body["succeeded"] and "R51STORE" not in wl.get(wl.DEFAULT_ID)["symbols"]
    assert df_body["failed"]["trading"]["error"] == "rollback_failed"
    assert df_body["failed"]["trading"]["preserved_unchanged"] is False
    assert df_body["failed"]["trading"]["rollback_attempted"] is True
    assert df_body["failed"]["trading"]["rollback_succeeded"] is False
    assert df_body["failed"]["trading"]["recovery_copies_retained"] is True
    assert "paper_portfolio" in df_body["failed"]["trading"]["failed_rollback_components"]
    assert df_body["details"]["paper_portfolio"]["action"] == "rollback_failed"
    assert df_body["details"]["paper_portfolio"]["preserved_unchanged"] is False
    assert df_body["details"]["paper_portfolio"]["recovery_copies_retained"] is True
    assert len(df_body["details"]["paper_portfolio"]["retained_recovery_copies"]) >= 2
    assert df_body["details"]["trade_log"]["action"] == "rolled_back"
    assert df_body["details"]["trade_log"]["preserved_unchanged"] is True
    assert "remains unchanged" not in df_body["note"].lower()

    # CRITICAL recovery-copy preservation assertions: ZERO pre-restore 77k copies destroyed!
    assert json.loads(Path(config.PAPER_PORTFOLIO_PATH).read_text())["cash"] == 55_000.0
    assert Path(config.PAPER_PORTFOLIO_PATH + ".bak").read_bytes() == pre_77k
    archives = sorted(glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*"))
    assert len(archives) == 1 and Path(archives[0]).read_bytes() == pre_77k
    assert Path(config.TRADE_LOG_PATH).read_bytes() == log_before

    # 3. Trading-only double fault -> raises 500 StorageError AND still preserves pre-restore recovery copies!
    calls["paper"] = 0
    Path(config.PAPER_PORTFOLIO_PATH).write_bytes(pre_77k)
    Path(config.PAPER_PORTFOLIO_PATH + ".bak").write_bytes(old_bak)
    for a in glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*"):
        Path(a).unlink()
    with monkeypatch.context() as mc:
        mc.setattr(pb_mod, "_atomic_write", double_fault)
        r_tr_df = client.post("/api/v2/workstation/restore", json={"backup": trading_target, "replace": True})
    assert r_tr_df.status_code == 500
    assert "recovery copies" in r_tr_df.get_json()["message"].lower()
    assert Path(config.PAPER_PORTFOLIO_PATH + ".bak").read_bytes() == pre_77k
    tr_archives = sorted(glob.glob(glob.escape(config.PAPER_PORTFOLIO_PATH) + ".bak-*"))
    assert len(tr_archives) == 1 and Path(tr_archives[0]).read_bytes() == pre_77k

    # 4. Subsequent recovery succeeds cleanly using the retained verified recovery copy!
    recovered_state = json.loads(Path(tr_archives[0]).read_text(encoding="utf-8"))
    recovery_backup = {
        "format": pb.FORMAT, "version": 2,
        "paper_portfolio": {"exists": True, "state": recovered_state},
    }
    r_recover = client.post("/api/v2/workstation/restore", json={"backup": recovery_backup, "replace": True})
    assert r_recover.status_code == 200
    assert PaperBroker().get_available_capital() == 77_000.0


def test_r5_2_portfolio_only_restore_reconciliation_matrix(isolated, client):
    """R5-2: portfolio-only restores must assess reconciliation against retained disk log's paper fills."""
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()

    # Build a reconciled host with YESTERDAY paper fills ({AAPL: 2 @ 150, MSFT: 3 @ 200}, cash = 99,100)
    # Note: because rows are from yesterday, _stream_inspect preserved live/today alone would return []!
    wl.create("HostWL")
    b = PaperBroker(starting_cash=100_000.0)
    with b.transaction():
        r1 = b.place_order("AAPL", "BUY", 2, price=150.0)
        trade_log.log_trade("AAPL", "BUY", "paper", "paper", 1.0, 150.0, 151.5, 2, 300.0, "FILLED", r1["broker_order_id"], "a1")
        r2 = b.place_order("MSFT", "BUY", 3, price=200.0)
        trade_log.log_trade("MSFT", "BUY", "paper", "paper", 1.0, 200.0, 202.0, 3, 600.0, "FILLED", r2["broker_order_id"], "m1")
    rows = pb.parse_trade_log_csv(Path(config.TRADE_LOG_PATH).read_bytes(), require_header=True)
    for r in rows:
        r["timestamp"] = f"{yesterday}T11:00:00"
    Path(config.TRADE_LOG_PATH).write_bytes(pb.serialize_trade_log_rows(rows))

    base_export = pb.export()
    reconciled_paper = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    reconciled_log = Path(config.TRADE_LOG_PATH).read_bytes()
    assert pa.reconcile(PaperBroker().state, rows)["status"] == "reconciled"

    mismatched_state = {"cash": 95_000.0, "holdings": {"NVDA": 5}, "avg_price": {"NVDA": 100.0}}
    payload_cases = [
        ("missing_trade_log", {
            "format": pb.FORMAT, "version": 2,
            "stores": base_export["stores"],
            "paper_portfolio": {"exists": True, "state": mismatched_state},
        }),
        ("readable_false_trade_log", {
            "format": pb.FORMAT, "version": 2,
            "stores": base_export["stores"],
            "paper_portfolio": {"exists": True, "state": mismatched_state},
            "trade_log": {"exists": True, "readable": False, "error": "too_large", "fieldnames": trade_log.FIELDNAMES, "rows": []},
        }),
        ("exists_false_preserved_log", {
            "format": pb.FORMAT, "version": 2,
            "stores": base_export["stores"],
            "paper_portfolio": {"exists": True, "state": mismatched_state},
            "trade_log": {"exists": False, "fieldnames": trade_log.FIELDNAMES, "rows": []},
        }),
    ]

    # 1. Reconciled host MUST NOT become inconsistent after portfolio-only restore across ALL 3 payload shapes!
    for label, full_payload in payload_cases:
        wl.add_symbol(wl.DEFAULT_ID, "CHECKR52")
        res_full = client.post("/api/v2/workstation/restore", json={"backup": full_payload, "replace": True})
        assert res_full.status_code == 207, label
        assert res_full.get_json()["failed"]["trading"]["error"] == "reconciliation_conflict", label
        assert "CHECKR52" not in wl.get(wl.DEFAULT_ID)["symbols"], label
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == reconciled_paper, label
        assert Path(config.TRADE_LOG_PATH).read_bytes() == reconciled_log, label

        tr_only = {k: v for k, v in full_payload.items() if k != "stores"}
        res_tr = client.post("/api/v2/workstation/restore", json={"backup": tr_only, "replace": True})
        assert res_tr.status_code == 409 and res_tr.get_json()["error"] == "reconciliation_conflict", label
        assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == reconciled_paper, label
        assert Path(config.TRADE_LOG_PATH).read_bytes() == reconciled_log, label

    # 2. Compatible matching portfolio ({AAPL: 2, MSFT: 3}) against retained disk fills reconciles cleanly (200 complete)!
    compat_readable_false = {
        "format": pb.FORMAT, "version": 2,
        "paper_portfolio": base_export["paper_portfolio"],
        "trade_log": {"exists": True, "readable": False, "error": "too_large", "fieldnames": trade_log.FIELDNAMES, "rows": []},
    }
    res_ok = client.post("/api/v2/workstation/restore", json={"backup": compat_readable_false, "replace": True})
    assert res_ok.status_code == 200
    assert res_ok.get_json()["details"]["trading_reconciliation"]["status"] == "reconciled"

    # 3. Pre-existing mismatch on disk (audit gap: TCS.NS in portfolio, not in CSV) is inherited if unchanged,
    #    while changing to NVDA still introduces a conflict and fails closed!
    with PaperBroker().transaction():
        PaperBroker().place_order("TCS.NS", "BUY", 4, price=3000.0)
    gap_paper_bytes = Path(config.PAPER_PORTFOLIO_PATH).read_bytes()
    gap_state = PaperBroker().state
    assert pa.reconcile(gap_state, rows)["status"] == "inconsistent"

    gap_portfolio_only = {
        "format": pb.FORMAT, "version": 2,
        "stores": base_export["stores"],
        "paper_portfolio": {"exists": True, "state": gap_state},
    }
    r_inh = client.post("/api/v2/workstation/restore", json={"backup": gap_portfolio_only, "replace": True})
    assert r_inh.status_code == 200
    j_inh = r_inh.get_json()
    assert j_inh["details"]["trading_reconciliation"]["status"] == "inconsistent"
    assert j_inh["details"]["trading_reconciliation"]["inherited_from_existing"] is True
    assert any("pre-existing reconciliation mismatch" in w.lower() for w in j_inh.get("warnings", []))

    r_new_mismatch = client.post("/api/v2/workstation/restore", json={"backup": payload_cases[0][1], "replace": True})
    assert r_new_mismatch.status_code == 207
    assert r_new_mismatch.get_json()["failed"]["trading"]["error"] == "reconciliation_conflict"
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == gap_paper_bytes

    # 4. Retained disk log unreadable OR > 10 MB cap during portfolio-only restore:
    #    refuses trading with explicit not_assessed status + warning while restoring stores cleanly (207)!
    corrupt_log = b"bad,header\r\n1,2\r\n"
    Path(config.TRADE_LOG_PATH).write_bytes(corrupt_log)
    wl.add_symbol(wl.DEFAULT_ID, "R52CORR")
    r_corr_full = client.post("/api/v2/workstation/restore", json={"backup": payload_cases[1][1], "replace": True})
    assert r_corr_full.status_code == 207
    j_corr = r_corr_full.get_json()
    assert j_corr["failed"]["trading"]["error"] == "state_unreadable"
    assert j_corr["details"]["trading_reconciliation"]["status"] == "not_assessed"
    assert any("could not be safely assessed" in w.lower() for w in j_corr["warnings"])
    assert "R52CORR" not in wl.get(wl.DEFAULT_ID)["symbols"]
    assert Path(config.TRADE_LOG_PATH).read_bytes() == corrupt_log
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == gap_paper_bytes

    hdr = (",".join(trade_log.FIELDNAMES) + "\r\n").encode("ascii")
    hist_line = f"{yesterday}T10:00:00.000000,HOLD,HOLD,paper,paper,0,100.0,100.0,0,0.0,N/A,P,ok\r\n".encode("ascii")
    over_n = (pb.MAX_EXISTING_LOG_RESTORE_BYTES // len(hist_line)) + 50
    with open(config.TRADE_LOG_PATH, "wb") as f:
        f.write(hdr)
        f.write(hist_line * over_n)
    over_size = os.path.getsize(config.TRADE_LOG_PATH)
    wl.add_symbol(wl.DEFAULT_ID, "R52OVER")
    r_over_full = client.post("/api/v2/workstation/restore", json={"backup": payload_cases[0][1], "replace": True})
    assert r_over_full.status_code == 207
    j_over = r_over_full.get_json()
    assert j_over["failed"]["trading"]["error"] == "too_large"
    assert j_over["details"]["trading_reconciliation"]["status"] == "not_assessed"
    assert any("could not be safely assessed" in w.lower() for w in j_over["warnings"])
    assert "R52OVER" not in wl.get(wl.DEFAULT_ID)["symbols"]
    assert os.path.getsize(config.TRADE_LOG_PATH) == over_size
    assert Path(config.PAPER_PORTFOLIO_PATH).read_bytes() == gap_paper_bytes


