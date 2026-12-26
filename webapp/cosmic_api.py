"""HTTP routes for Cosmic Market Insights (/api/v2/cosmic). Sign-in, CSRF and rate limits are the shared /api/v2 ones.

This is the only file that knows both sides: it READS the default watchlist and already-cached sector names, and gives
nothing back. No route here writes anything except the birth profile.
"""
from datetime import datetime, timezone

from flask import Blueprint, jsonify

import config
import fundamentals
import json_store
import watchlists
from cosmic import DISCLAIMER, insights, profile
from webapp.api_v2 import _bad, _Bad, _err, _json_body, _unexpected, check_rate, state_changing

bp = Blueprint("cosmic", __name__, url_prefix="/api/v2/cosmic")
bp.register_error_handler(_Bad, _bad)
bp.register_error_handler(Exception, _unexpected)
MAX_SYMBOLS = 12


@bp.errorhandler(json_store.StoreError)
def _store_error(e):
    return _err(e.code, str(e), e.status)


@bp.before_request
def _gate():
    if not config.is_cosmic_enabled():
        return _err("not_found", "The astrology page is switched off on this server.", 404)
    return check_rate("cosmic", 120)


def _today():
    return datetime.now(timezone.utc).date()


def _reply(**body):
    return jsonify({"disclaimer": DISCLAIMER, "generated_at": json_store.now_iso(), **body})


@bp.get("")
def general():
    return _reply(**insights.general(_today()))


def _personal(saved):
    return _reply(profile=saved, personal=insights.personal(saved, _today()) if saved else None)


@bp.get("/profile")
def profile_get():
    return _personal(profile.load())


@bp.put("/profile")
@state_changing
def profile_put():
    body = _json_body({"profile", "consent"})
    if not isinstance(body.get("profile"), dict):
        raise _Bad("profile must be an object.")
    return _personal(profile.save(body["profile"], body.get("consent")))


@bp.delete("/profile")
@state_changing
def profile_delete():
    return _reply(deleted=profile.delete())


@bp.get("/watchlist")
def watchlist():
    doc = watchlists.list_all()
    default = next((w for w in doc["watchlists"] if w["id"] == doc["default_id"]), None)
    symbols = (default or {}).get("symbols", [])
    items = []
    for symbol in symbols[:MAX_SYMBOLS]:
        known = fundamentals.cached(symbol)                    # cache only: entertainment never costs a provider request
        sector = fundamentals.metric(known, "sector") if known else None
        items.append(insights.symbol_theme(symbol, (sector or {}).get("value"), _today()))
    return _reply(watchlist=(default or {}).get("name"), total=len(symbols), items=items)
