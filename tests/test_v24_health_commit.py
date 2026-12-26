"""V24 T2b (PROD-02 part 1): /api/health names the commit it runs, so a release can prove which build is live.

Render sets RENDER_GIT_COMMIT on Git-backed services. Anything that is not a plain hex SHA is reported as "unknown",
so the endpoint (public, no auth) can never echo arbitrary environment text.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webapp"))
import app as webapp_module  # noqa: E402

SHA = "2b10699ed18bcd2cc5e295d96d7cb231f135ff38"


def _health():
    resp = webapp_module.app.test_client().get("/api/health")
    assert resp.status_code == 200
    return resp.get_json()


def test_health_reports_the_render_commit(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", SHA)
    assert _health() == {"status": "ok", "service": "stock-prediction-ensemble", "commit": SHA}


def test_health_reports_unknown_without_a_commit(monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    assert _health()["commit"] == "unknown"


@pytest.mark.parametrize("value", ["", "main", "2b10699; rm -rf /", "<script>", "G" * 40, "a" * 41, "abc123"])
def test_health_never_echoes_a_value_that_is_not_a_commit_sha(monkeypatch, value):
    monkeypatch.setenv("RENDER_GIT_COMMIT", value)
    assert _health()["commit"] == "unknown"
