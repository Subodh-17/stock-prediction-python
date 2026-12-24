"""
wsgi.py
-------
WSGI entrypoint for production deployment (Render, Gunicorn, Waitress).
Binds to 0.0.0.0:$PORT in production environments.
"""
import os
import sys

# Ensure root directory is in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config  # noqa: E402

MIN_SECRET_LENGTH = 32


def _is_production(environ=None) -> bool:
    return config.is_production(environ)


def check_production_secret(environ=None) -> None:
    """Refuse to serve production traffic with a per-process random session secret.

    webapp/app.py falls back to secrets.token_hex(32) when WEBAPP_SECRET_KEY is unset, which is fine
    for a single local process but breaks every session and CSRF token as soon as a restart happens or
    a second process serves the next request (403 "csrf" in the UI). Local development is unaffected.
    """
    environ = os.environ if environ is None else environ
    if not _is_production(environ):
        return
    key = (environ.get("WEBAPP_SECRET_KEY") or "").strip()
    if len(key) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"WEBAPP_SECRET_KEY must be set to a stable random value of at least {MIN_SECRET_LENGTH} "
            "characters in production (Render: generateValue: true). Without it each process signs "
            "sessions with its own random key and CSRF tokens fail after restarts."
        )


def check_production_auth(environ=None) -> None:
    """Validate admin password configuration at startup when authentication is active."""
    environ = os.environ if environ is None else environ
    raw_hash = environ.get("WEBAPP_ADMIN_PASSWORD_HASH") or ""
    pwd_hash = raw_hash if raw_hash.strip() else ""
    pwd_plain = (environ.get("WEBAPP_ADMIN_PASSWORD") or "").strip()
    if pwd_hash and not config.is_valid_password_hash(pwd_hash):
        raise RuntimeError(
            "WEBAPP_ADMIN_PASSWORD_HASH is malformed (expected a Werkzeug scrypt/pbkdf2 hash such as "
            "'scrypt:...$salt$digest' generated via werkzeug.security.generate_password_hash)."
        )
    if not _is_production(environ) or not config.is_auth_enabled_in_env(environ):
        return
    if not (pwd_hash or pwd_plain):
        raise RuntimeError(
            "WEBAPP_ADMIN_PASSWORD_HASH must be set when authentication is enabled in production "
            "(or explicitly set WEBAPP_AUTH_ENABLED=false to run unauthenticated)."
        )


check_production_secret()
check_production_auth()

from webapp.app import app  # noqa: E402  (imported after the secret check on purpose)

# Ensure session cookie security is enabled in production
if _is_production(os.environ):
    app.config["SESSION_COOKIE_SECURE"] = True

if __name__ == "__main__":
    port = int(os.getenv("PORT", os.getenv("WEBAPP_PORT", 5000)))
    app.run(host="0.0.0.0", port=port)
