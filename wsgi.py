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

from webapp.app import app

# Ensure session cookie security is enabled in production
if os.getenv("FLASK_ENV") == "production" or os.getenv("RENDER"):
    app.config["SESSION_COOKIE_SECURE"] = True

if __name__ == "__main__":
    port = int(os.getenv("PORT", os.getenv("WEBAPP_PORT", 5000)))
    app.run(host="0.0.0.0", port=port)
