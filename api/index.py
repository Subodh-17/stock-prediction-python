"""Vercel Python WSGI entrypoint for the full Flask workstation."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from wsgi import app  # noqa: E402, F401
