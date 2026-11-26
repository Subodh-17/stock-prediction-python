"""Shared offline market-data fixtures for API tests (test-only; never imported by application code).

* ``no_network``     -- blocks outbound network for one test and FAILS it if anything tries: Python sockets to
                        non-loopback hosts, ``requests``, ``curl_cffi`` (yfinance 1.x uses libcurl, which bypasses
                        Python sockets) and ``yfinance.download/Ticker``. Every attempt is recorded and reported.
* ``offline_market`` -- a REAL ``market_data.MarketDataService`` injected through ``market_data.get_service`` (the
                        seam every /api/v2 route uses), fed by deterministic fixtures: one fake "yahoo" quote
                        provider and synthetic daily bars from ``tests/v17_helpers.fixture_bars`` in place of
                        ``data_sources.yfinance_source.fetch``. News feeds are switched off (real not-configured path).

Use them by importing into a test module:  ``from tests.offline_market import no_network, offline_market  # noqa: F401``
All patches are function-scoped (pytest ``monkeypatch``), so nothing leaks into other tests.
"""
import pytest

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", None}


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture
def no_network(monkeypatch):
    """Blocks outbound network for the duration of one test and fails it if anything tries.

    Python sockets are guarded (connect/connect_ex/getaddrinfo to non-loopback hosts). yfinance 1.x talks
    HTTP through curl_cffi (libcurl, in C), which bypasses Python sockets, so curl_cffi's Curl.perform and
    Session.request, yfinance.download/Ticker and requests.Session.request are blocked explicitly too.
    (config's import-time _native_preload Ticker("SPY") runs at collection, before this fixture, and makes
    no request.) Every attempt is recorded and reported at teardown.
    """
    import socket
    attempts = []

    def _deny(what):
        def _blocked(*args, **kwargs):
            attempts.append(what)
            raise NetworkBlocked(f"outbound network blocked in offline test: {what}")
        return _blocked

    real_connect, real_connect_ex, real_gai = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def _host(address):
        return address[0] if isinstance(address, tuple) else address

    def guarded_connect(self, address):
        if _host(address) not in _LOCAL_HOSTS:
            return _deny(f"socket.connect{address!r}")()
        return real_connect(self, address)

    def guarded_connect_ex(self, address):
        if _host(address) not in _LOCAL_HOSTS:
            return _deny(f"socket.connect_ex{address!r}")()
        return real_connect_ex(self, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        h = host.decode() if isinstance(host, bytes) else host
        if h not in _LOCAL_HOSTS:
            return _deny(f"socket.getaddrinfo({h!r})")()
        return real_gai(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)

    import requests
    monkeypatch.setattr(requests.Session, "request", _deny("requests.Session.request"))
    try:
        import curl_cffi
        import curl_cffi.requests as curl_requests
        monkeypatch.setattr(curl_cffi.Curl, "perform", _deny("curl_cffi.Curl.perform"))
        monkeypatch.setattr(curl_requests.Session, "request", _deny("curl_cffi.requests.Session.request"))
    except ImportError:                                   # pragma: no cover - optional transport
        pass
    import yfinance
    monkeypatch.setattr(yfinance, "download", _deny("yfinance.download"))
    monkeypatch.setattr(yfinance, "Ticker", _deny("yfinance.Ticker"))

    yield attempts
    assert not attempts, f"unexpected outbound network attempts: {attempts}"


@pytest.fixture
def offline_market(monkeypatch, no_network):
    """A real MarketDataService fed by deterministic fixtures, injected via market_data.get_service."""
    import config
    import market_data
    from data_sources import yfinance_source
    from tests.test_v17_market_data import Fake, raw
    from tests.v17_helpers import fixture_bars

    # ~1 trading year of business-day bars ending 2024-12-31: a realistic length for period="1y", and a settled
    # (past) last bar, so the result does not depend on today's date or on the market session.
    bars = fixture_bars(n=262, seed=17, start="2024-01-01", p0=185.0)
    quote_provider = Fake("yahoo", raw=raw(price=round(float(bars["Close"].iloc[-1]), 2)))
    history_calls = []

    def fake_fetch(ticker, period="2y", interval="1d", max_retries=None, timeout=None):
        history_calls.append((ticker, period, interval))
        return bars.copy()

    svc = market_data.MarketDataService([quote_provider])
    monkeypatch.setattr(market_data, "get_service", lambda: svc)
    monkeypatch.setattr(yfinance_source, "fetch", fake_fetch)
    # Several expensive calls run back to back here; the limiter itself is covered by test_v19/test_v20.
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 10_000)
    # News takes its real "not configured" path (no feed fetch), whatever NEWS_FEEDS a developer has in .env.
    monkeypatch.setattr(config, "NEWS_FEEDS", "")

    class _Market:
        pass
    m = _Market()
    m.service, m.bars, m.quote_provider = svc, bars, quote_provider
    m.history_calls, m.network_attempts = history_calls, no_network
    return m
