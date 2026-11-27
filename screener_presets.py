"""
screener_presets.py -- saved Market Screener configurations (Sprint 4).

A preset stores WHAT to scan and HOW to show it -- universe, custom symbols, filters, sort -- never scan results.
Stored in one JSON document (config.SCREENER_PRESETS_PATH) through json_store (atomic, locked, .bak, recoverable).

    {"version": 1, "revision": 3,
     "presets": [{"id": "ps_…", "name": "Oversold large caps", "revision": 2, "created_at": "…", "updated_at": "…",
                  "config": {"universe": "us_large_caps", "filters": {"rsi": {"period": 14, "zone": "oversold", …}},
                             "sort": {"key": "rsi", "desc": false}}}]}

Validation
  * On save: strict. Unknown keys, wrong types, out-of-range filters (screener.normalize_filters), invalid or too many
    symbols, an unknown universe or a watchlist that does not exist are rejected (400/404). The stored config is the
    normalised form.
  * On every read: each preset is re-checked against today's rules (a watchlist may have been deleted, a limit lowered).
    A preset that no longer validates is returned with `valid: false` and the reason; it is never applied silently.
"""
from __future__ import annotations

import json
import re
import secrets
import unicodedata
from typing import Optional, Tuple

import config
import json_store
import screener

VERSION = 1
NAME_MAX = 60
CONFIG_MAX_BYTES = 4096
SORT_KEYS = ("symbol", "status", "close", "chg", "vol", "rvol", "rsi", "sma", "trend", "vola", "bar")
_ID_RE = re.compile(r"^ps_[a-z0-9]{1,24}$")
_NAME_RE = re.compile(r"^[\w .,&()'+#/:%<>=-]+$", re.UNICODE)
_CONFIG_KEYS = {"universe", "watchlist_id", "symbols", "filters", "sort"}

PresetError = json_store.StoreError


def clean_name(raw) -> str:
    if not isinstance(raw, str):
        raise PresetError("A preset name is required.", "invalid_name")
    name = " ".join(unicodedata.normalize("NFC", raw).split())
    if not name:
        raise PresetError("A preset name is required.", "invalid_name")
    if len(name) > NAME_MAX:
        raise PresetError(f"Preset names are at most {NAME_MAX} characters.", "invalid_name")
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn") for ch in name) or not _NAME_RE.match(name):
        raise PresetError("Use letters, digits, spaces and . , & ( ) ' + # / : % < > = - in preset names.", "invalid_name")
    return name


def normalize_config(cfg) -> dict:
    """Validate a preset configuration and return its canonical form. Raises PresetError (400) or json_store.NotFound
    (the watchlist it scans does not exist)."""
    if not isinstance(cfg, dict):
        raise PresetError("config must be an object.", "invalid_config")
    try:
        size = len(json.dumps(cfg, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        raise PresetError("config must be plain JSON.", "invalid_config") from None
    if size > CONFIG_MAX_BYTES:
        raise PresetError(f"A preset configuration is at most {CONFIG_MAX_BYTES} bytes.", "invalid_config")
    extra = set(cfg) - _CONFIG_KEYS
    if extra:
        raise PresetError(f"Unknown config field: {sorted(extra)[0][:24]}.", "invalid_config")
    body = {k: cfg[k] for k in ("universe", "watchlist_id", "symbols", "filters") if k in cfg}
    uid = body.get("universe")
    try:
        req = screener.resolve_request(body)
    except screener.ScreenerError as e:
        raise PresetError(str(e), "invalid_config") from None
    out = {"universe": req["universe"], "filters": req["filters"]}
    if uid == "watchlist":
        out["watchlist_id"] = body["watchlist_id"]
    if uid == "custom":
        out["symbols"] = req["symbols"]
    sort = cfg.get("sort")
    if sort is not None:
        if not isinstance(sort, dict) or set(sort) - {"key", "desc"}:
            raise PresetError("sort must be {key, desc}.", "invalid_config")
        key, desc = sort.get("key"), sort.get("desc", False)
        if key not in SORT_KEYS or not isinstance(desc, bool):
            raise PresetError(f"sort.key must be one of: {', '.join(SORT_KEYS)}; sort.desc true or false.", "invalid_config")
        out["sort"] = {"key": key, "desc": desc}
    return out


def check(cfg) -> Tuple[bool, Optional[str]]:
    """(valid, problem) for a stored config under today's rules and data (used on every read)."""
    try:
        normalize_config(cfg)
        return True, None
    except json_store.NotFound:
        return False, "The watchlist this preset scans no longer exists."
    except json_store.StoreError as e:
        return False, str(e)


# --------------------------------------------------------------------------------------------- document
def _fresh_doc() -> dict:
    return {"version": VERSION, "revision": 0, "presets": []}


def _validate_doc(doc) -> Optional[str]:
    """Structural validation of the stored file (semantic validity of each config is reported per preset)."""
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        return "unexpected document structure or version"
    rev, presets = doc.get("revision"), doc.get("presets")
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0 or not isinstance(presets, list):
        return "missing revision or presets"
    if len(presets) > max(config.SCREENER_MAX_PRESETS, 1) * 2:
        return "too many presets"
    ids, names = set(), set()
    for p in presets:
        if not isinstance(p, dict) or set(p) != {"id", "name", "revision", "created_at", "updated_at", "config"}:
            return "a preset has unexpected fields"
        if not isinstance(p["id"], str) or not _ID_RE.match(p["id"]) or p["id"] in ids:
            return "invalid or duplicate preset id"
        try:
            if clean_name(p["name"]) != p["name"] or p["name"].casefold() in names:
                return "invalid or duplicate preset name"
        except PresetError:
            return "invalid preset name"
        if isinstance(p["revision"], bool) or not isinstance(p["revision"], int) or p["revision"] < 0:
            return "invalid preset revision"
        if not isinstance(p["config"], dict) or len(json.dumps(p["config"])) > CONFIG_MAX_BYTES * 2:
            return "invalid preset config"
        for k in ("created_at", "updated_at"):
            if not isinstance(p[k], str) or len(p[k]) > 40:
                return "invalid timestamp"
        ids.add(p["id"])
        names.add(p["name"].casefold())
    return None


_STORE = json_store.JsonDocStore("screener presets", lambda: config.SCREENER_PRESETS_PATH, _fresh_doc, _validate_doc,
                                 legacy_path=lambda: config.SCREENER_PRESETS_LEGACY_PATH or None)


def _find(doc, pid) -> dict:
    if isinstance(pid, str) and _ID_RE.match(pid):
        for p in doc["presets"]:
            if p["id"] == pid:
                return p
    raise json_store.NotFound("Unknown preset.")


def _check_rev(p, expected):
    if expected is not None and expected != p["revision"]:
        raise json_store.Conflict("This preset was changed elsewhere (another tab or window). Reload and try again.",
                                  "stale_revision")


def _public(p: dict) -> dict:
    valid, problem = check(p["config"])
    return {"id": p["id"], "name": p["name"], "revision": p["revision"], "created_at": p["created_at"],
            "updated_at": p["updated_at"], "config": p["config"], "valid": valid, "problem": problem}


def limits() -> dict:
    return {"max_presets": config.SCREENER_MAX_PRESETS, "name_max_length": NAME_MAX,
            "config_max_bytes": CONFIG_MAX_BYTES, "max_symbols": config.SCREENER_MAX_SYMBOLS, "sort_keys": list(SORT_KEYS)}


def _unique_name(doc, name, skip_id=None):
    if any(p["id"] != skip_id and p["name"].casefold() == name.casefold() for p in doc["presets"]):
        raise json_store.Conflict(f"A preset named '{name}' already exists.", "duplicate_name")


def _new_id(doc) -> str:
    ids = {p["id"] for p in doc["presets"]}
    pid = "ps_" + secrets.token_hex(5)
    while pid in ids:
        pid = "ps_" + secrets.token_hex(5)
    return pid


# --------------------------------------------------------------------------------------------- operations
def list_all() -> dict:
    doc = _STORE.load()
    return {"presets": [_public(p) for p in doc["presets"]], "revision": doc["revision"], "limits": limits()}


def get(pid) -> dict:
    return _public(_find(_STORE.load(), pid))


def create(name, cfg) -> dict:
    name, cfg = clean_name(name), normalize_config(cfg)

    def op(doc):
        if len(doc["presets"]) >= config.SCREENER_MAX_PRESETS:
            raise PresetError(f"At most {config.SCREENER_MAX_PRESETS} presets.", "limit_reached")
        _unique_name(doc, name)
        now = json_store.now_iso()
        p = {"id": _new_id(doc), "name": name, "revision": 0, "created_at": now, "updated_at": now, "config": cfg}
        doc["presets"].append(p)
        return p
    p, _ = _STORE.mutate(op)
    return _public(p)


def update(pid, *, name=None, cfg=None, revision=None) -> dict:
    """Rename and/or replace the configuration. At least one of name / cfg."""
    if name is None and cfg is None:
        raise PresetError("Nothing to update: send name and/or config.", "invalid_input")
    name = None if name is None else clean_name(name)
    cfg = None if cfg is None else normalize_config(cfg)
    revision = json_store.revision_arg(revision)

    def op(doc):
        p = _find(doc, pid)
        _check_rev(p, revision)
        if name is not None:
            _unique_name(doc, name, skip_id=pid)
            p["name"] = name
        if cfg is not None:
            p["config"] = cfg
        p["revision"] += 1
        p["updated_at"] = json_store.now_iso()
        return p
    p, _ = _STORE.mutate(op)
    return _public(p)


def duplicate(pid, name=None) -> dict:
    def op(doc):
        src = _find(doc, pid)
        if len(doc["presets"]) >= config.SCREENER_MAX_PRESETS:
            raise PresetError(f"At most {config.SCREENER_MAX_PRESETS} presets.", "limit_reached")
        if name is not None:
            new = clean_name(name)
            _unique_name(doc, new)
        else:
            taken = {p["name"].casefold() for p in doc["presets"]}
            base = src["name"][: NAME_MAX - 12].strip() or "Preset"
            new, k = f"{base} (copy)", 2
            while new.casefold() in taken:
                new, k = f"{base} (copy {k})", k + 1
        now = json_store.now_iso()
        p = {"id": _new_id(doc), "name": new, "revision": 0, "created_at": now, "updated_at": now,
             "config": json.loads(json.dumps(src["config"]))}
        doc["presets"].append(p)
        return p
    p, _ = _STORE.mutate(op)
    return _public(p)


def delete(pid, revision=None) -> dict:
    revision = json_store.revision_arg(revision)

    def op(doc):
        p = _find(doc, pid)
        _check_rev(p, revision)
        doc["presets"] = [x for x in doc["presets"] if x["id"] != pid]
        return {"deleted": pid}
    out, _ = _STORE.mutate(op)
    return out


def recover() -> dict:
    doc, restored, aside = _STORE.recover()
    return {"presets": [_public(p) for p in doc["presets"]], "recovered_from": restored, "preserved_as": aside}
