"""
research_store.py -- the user's own research: notes, structured investment theses and saved snapshots (Sprint 6).

Everything here is USER-ENTERED content (opinions, plans, citations) plus explicit snapshots of what the provider returned
at a stated time. Nothing is computed into a verdict: a thesis is never marked right or wrong by the system, and the
optional confidence level (1-5) is the user's own label, not a probability.

One JSON document (config.RESEARCH_PATH) through json_store: atomic replace, process + OS locks, `.bak`, never overwriting
an unreadable file, recover(). Like the other workstation stores it lives on local disk and is only as durable as that
disk; it is included in the workstation backup.

    {"version": 1, "revision": 7,
     "notes":     [{"id": "n_…", "symbol": "NSE:TCS", "title": "…", "body": "…", "tags": ["q3"], "revision": 2,
                    "created_at": "…", "updated_at": "…", "edits": 1, "versions": [{"at", "title", "body"}]}],
     "theses":    [{"id": "t_…", "symbol": "AAPL", "title": "…", "stance": "bullish", "status": "open", "summary": "…",
                    "evidence": [{"text": "…", "source": "…" | null}], "risks": [...], "catalysts": [...],
                    "assumptions": [...], "invalidation": [...], "sources": [...], "time_horizon": "12 months",
                    "confidence": 3 | null, "revision": 4, "created_at", "updated_at", "status_changed_at",
                    "history": [{"rev", "at", "changes": {field: {"from", "to"}}}], "history_pruned": 0}],
     "snapshots": [{"id": "s_…", "symbol", "created_at", "label", "provider", "provider_retrieved_ts", "data": {…}}],
     "activity":  [{"at", "symbol", "type", "ref", "title"}], "activity_pruned": 0}

Concurrency: every edit or delete must send the item revision it was based on; a different stored revision is a 409 and
nothing is written (no silent overwrite). Limits: per-field sizes, item counts per symbol and in total, and the whole
document (config.RESEARCH_MAX_BYTES) -- a write that would exceed them is refused with a message, never truncated.
"""
from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Callable, List, Optional

import config
import json_store
import watchlists

VERSION = 1
TITLE_MAX = 120
NOTE_MAX = 5000
SUMMARY_MAX = 4000
ITEM_MAX = 500
LIST_MAX = 20
TAG_MAX, TAGS_MAX = 24, 8
HORIZON_MAX = 60
NOTE_VERSIONS_KEPT = 3
ACTIVITY_MAX = 2000
SEARCH_MAX = 100
STANCES = ("bullish", "bearish", "neutral")
STATUSES = ("open", "under_review", "invalidated", "closed")
LIST_FIELDS = ("evidence", "risks", "catalysts", "assumptions", "invalidation", "sources")
THESIS_FIELDS = ("title", "stance", "status", "summary", "time_horizon", "confidence") + LIST_FIELDS
NOTE_FIELDS = ("title", "body", "tags")
_ID_RE = {"note": re.compile(r"^n_[a-z0-9]{6,24}$"), "thesis": re.compile(r"^t_[a-z0-9]{6,24}$"),
          "snapshot": re.compile(r"^s_[a-z0-9]{6,24}$")}
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_BAD_CATS = ("Cc", "Cf", "Cs", "Co", "Cn")

ResearchError = json_store.StoreError


class StorageFull(json_store.StoreError):
    status, code = 413, "storage_full"


# ------------------------------------------------------------------------------------------------------- validation
def _text(raw, field: str, max_len: int, *, required=False, multiline=False) -> Optional[str]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if required:
            raise ResearchError(f"{field} is required.", "invalid_input")
        return None
    if not isinstance(raw, str):
        raise ResearchError(f"{field} must be text.", "invalid_input")
    s = unicodedata.normalize("NFC", raw)
    if multiline:
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        s = "\n".join(line.rstrip() for line in s.split("\n")).strip("\n")
        bad = [ch for ch in s if ch not in "\n\t" and unicodedata.category(ch) in _BAD_CATS]
    else:
        s = " ".join(s.split())
        bad = [ch for ch in s if unicodedata.category(ch) in _BAD_CATS]
    if bad:
        raise ResearchError(f"{field} contains control or unassigned characters.", "invalid_input")
    if not s.strip():
        if required:
            raise ResearchError(f"{field} is required.", "invalid_input")
        return None
    if len(s) > max_len:
        raise ResearchError(f"{field} is at most {max_len} characters (got {len(s)}).", "too_long")
    return s


def _tags(raw) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > TAGS_MAX:
        raise ResearchError(f"tags must be a list of at most {TAGS_MAX} tags.", "invalid_input")
    out = []
    for t in raw:
        if not isinstance(t, str) or not _TAG_RE.match(t.strip().lower()):
            raise ResearchError(f"Tags use lower-case letters, digits, - and _ (at most {TAG_MAX} characters).",
                                "invalid_input")
        t = t.strip().lower()
        if t not in out:
            out.append(t)
    return out


def _items(raw, field: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ResearchError(f"{field} must be a list.", "invalid_input")
    if len(raw) > LIST_MAX:
        raise ResearchError(f"{field} holds at most {LIST_MAX} entries.", "too_many")
    out = []
    for i, it in enumerate(raw):
        label = f"{field} entry {i + 1}"
        if field == "evidence":
            if isinstance(it, str):
                it = {"text": it, "source": None}
            if not isinstance(it, dict) or set(it) - {"text", "source"}:
                raise ResearchError(f"{label} must be {{text, source}}.", "invalid_input")
            text = _text(it.get("text"), label, ITEM_MAX)
            if text is None:
                continue
            out.append({"text": text, "source": _text(it.get("source"), f"{label} source", ITEM_MAX)})
        else:
            text = _text(it, label, ITEM_MAX)
            if text is not None:
                out.append(text)
    return out


def _confidence(raw) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 5:
        raise ResearchError("confidence is an optional whole number from 1 (low) to 5 (high).", "invalid_input")
    return raw


def _choice(raw, field, options) -> str:
    if raw not in options:
        raise ResearchError(f"{field} must be one of: {', '.join(options)}.", "invalid_input")
    return raw


def symbol_arg(raw) -> str:
    """Canonical symbol, as watchlists store it (NSE:TCS, AAPL, VOD.L). No network."""
    return watchlists.canonical_symbol(raw)


def _clean_thesis_fields(fields: dict, *, creating: bool) -> dict:
    out = {}
    if creating or "title" in fields:
        out["title"] = _text(fields.get("title"), "title", TITLE_MAX, required=True)
    if creating or "stance" in fields:
        out["stance"] = _choice(fields.get("stance", "neutral" if creating else None), "stance", STANCES)
    if creating or "status" in fields:
        out["status"] = _choice(fields.get("status", "open" if creating else None), "status", STATUSES)
    if creating or "summary" in fields:
        out["summary"] = _text(fields.get("summary"), "summary", SUMMARY_MAX, multiline=True)
    if creating or "time_horizon" in fields:
        out["time_horizon"] = _text(fields.get("time_horizon"), "time_horizon", HORIZON_MAX)
    if creating or "confidence" in fields:
        out["confidence"] = _confidence(fields.get("confidence"))
    for f in LIST_FIELDS:
        if creating or f in fields:
            out[f] = _items(fields.get(f), f)
    return out


# --------------------------------------------------------------------------------------------------------- document
def _fresh_doc() -> dict:
    return {"version": VERSION, "revision": 0, "notes": [], "theses": [], "snapshots": [], "activity": [],
            "activity_pruned": 0}


def _validate_doc(doc) -> Optional[str]:
    """Shape check used on every read (and by backup restore). Returns a short reason or None."""
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        return "unknown format version"
    if not isinstance(doc.get("revision"), int) or isinstance(doc.get("revision"), bool) or doc["revision"] < 0:
        return "bad revision"
    for key in ("notes", "theses", "snapshots", "activity"):
        if not isinstance(doc.get(key), list):
            return f"{key} is not a list"
    ids = set()
    for kind, key in (("note", "notes"), ("thesis", "theses"), ("snapshot", "snapshots")):
        for it in doc[key]:
            if not isinstance(it, dict) or not isinstance(it.get("id"), str) or not _ID_RE[kind].match(it["id"]):
                return f"a {kind} has an invalid id"
            if it["id"] in ids:
                return "duplicate id"
            ids.add(it["id"])
            if not isinstance(it.get("symbol"), str) or not it["symbol"] or len(it["symbol"]) > 32:
                return f"a {kind} has an invalid symbol"
            if kind != "snapshot" and (not isinstance(it.get("revision"), int) or isinstance(it.get("revision"), bool)):
                return f"a {kind} has an invalid revision"
            if kind == "note" and (not isinstance(it.get("body"), str) or len(it["body"]) > NOTE_MAX):
                return "a note has an invalid body"
            if kind == "thesis":
                if it.get("stance") not in STANCES or it.get("status") not in STATUSES:
                    return "a thesis has an invalid stance or status"
                if not isinstance(it.get("title"), str) or not isinstance(it.get("history"), list):
                    return "a thesis is incomplete"
                for f in LIST_FIELDS:
                    if not isinstance(it.get(f), list):
                        return f"a thesis has an invalid {f} list"
            if kind == "snapshot" and not isinstance(it.get("data"), dict):
                return "a snapshot has no data"
    if not isinstance(doc.get("activity_pruned", 0), int):
        return "bad activity counter"
    return None


_STORE = json_store.JsonDocStore("research notes", lambda: config.RESEARCH_PATH, _fresh_doc, _validate_doc,
                                 lambda: config.RESEARCH_LEGACY_PATH)


def _new_id(prefix: str, doc: dict) -> str:
    taken = {x["id"] for k in ("notes", "theses", "snapshots") for x in doc[k]}
    while True:
        i = f"{prefix}_{secrets.token_hex(6)}"
        if i not in taken:
            return i


def _log(doc: dict, symbol: str, typ: str, ref: str, title: Optional[str]) -> None:
    doc["activity"].append({"at": json_store.now_iso(), "symbol": symbol, "type": typ, "ref": ref,
                            "title": (title or "")[:TITLE_MAX]})
    extra = len(doc["activity"]) - ACTIVITY_MAX
    if extra > 0:
        del doc["activity"][:extra]
        doc["activity_pruned"] = int(doc.get("activity_pruned", 0)) + extra


def _check_size(doc: dict) -> None:
    size = len(json_store.serialize(doc))
    if size > config.RESEARCH_MAX_BYTES:
        raise StorageFull(f"Research storage is full ({size:,} of {config.RESEARCH_MAX_BYTES:,} bytes). Nothing was "
                          f"saved. Export your research, then delete old notes or snapshots.")


def _mutate(fn: Callable[[dict], object]):
    def op(doc):
        result = fn(doc)
        _check_size(doc)
        return result
    result, _ = _STORE.mutate(op)
    return result


def _find(doc: dict, key: str, iid, what: str) -> dict:
    kind = {"notes": "note", "theses": "thesis", "snapshots": "snapshot"}[key]
    if not isinstance(iid, str) or not _ID_RE[kind].match(iid):
        raise json_store.NotFound(f"No such {what}.")
    for it in doc[key]:
        if it["id"] == iid:
            return it
    raise json_store.NotFound(f"No such {what}. It may have been deleted in another tab.")


def _check_rev(item: dict, revision, what: str) -> None:
    rev = json_store.revision_arg(revision)
    if rev is None:
        raise ResearchError(f"revision is required to change a {what} (it protects against overwriting an edit made "
                            f"elsewhere).", "revision_required")
    if item["revision"] != rev:
        raise json_store.Conflict(f"This {what} was changed elsewhere (now revision {item['revision']}, you edited "
                                  f"revision {rev}). Nothing was saved; reload it and re-apply your change.")


def load() -> dict:
    return _STORE.load()


def limits() -> dict:
    return {"note_max_chars": NOTE_MAX, "title_max_chars": TITLE_MAX, "summary_max_chars": SUMMARY_MAX,
            "item_max_chars": ITEM_MAX, "list_max_items": LIST_MAX, "tags_max": TAGS_MAX,
            "notes_max": config.RESEARCH_MAX_NOTES, "notes_per_symbol_max": config.RESEARCH_MAX_NOTES_PER_SYMBOL,
            "theses_max": config.RESEARCH_MAX_THESES, "theses_per_symbol_max": config.RESEARCH_MAX_THESES_PER_SYMBOL,
            "revisions_kept": config.RESEARCH_MAX_REVISIONS,
            "snapshots_per_symbol_max": config.RESEARCH_MAX_SNAPSHOTS_PER_SYMBOL,
            "document_max_bytes": config.RESEARCH_MAX_BYTES, "stances": list(STANCES), "statuses": list(STATUSES)}


# ------------------------------------------------------------------------------------------------------------ notes
def _note_public(n: dict) -> dict:
    return {k: n.get(k) for k in ("id", "symbol", "title", "body", "tags", "revision", "created_at", "updated_at",
                                  "edits")} | {"previous_versions": len(n.get("versions") or [])}


def list_notes(symbol: Optional[str] = None, q: Optional[str] = None, limit: int = 200) -> dict:
    doc = _STORE.load()
    sym = symbol_arg(symbol) if symbol else None
    query = None
    if q is not None and q.strip():
        query = _text(q, "search", SEARCH_MAX)
        query = query.casefold() if query else None
    rows = []
    for pos, n in enumerate(doc["notes"]):
        if sym and n["symbol"] != sym:
            continue
        if query:
            hay = " ".join([n.get("title") or "", n.get("body") or "", " ".join(n.get("tags") or []), n["symbol"]]).casefold()
            if query not in hay:
                continue
        rows.append((n.get("updated_at") or "", pos, n))
    rows = [n for _, _, n in sorted(rows, key=lambda x: (x[0], x[1]), reverse=True)]   # ties: later in the file first
    total = len(rows)
    limit = max(1, min(int(limit), 500))
    return {"notes": [_note_public(n) for n in rows[:limit]], "total": total, "truncated": total > limit,
            "symbol": sym, "query": query, "revision": doc["revision"]}


def get_note(nid: str, *, versions: bool = False) -> dict:
    n = _find(_STORE.load(), "notes", nid, "note")
    out = _note_public(n)
    if versions:
        out["versions"] = list(reversed(n.get("versions") or []))
    return out


def create_note(symbol, title, body, tags=None) -> dict:
    sym = symbol_arg(symbol)
    title = _text(title, "title", TITLE_MAX)
    body = _text(body, "body", NOTE_MAX, required=True, multiline=True)
    tags = _tags(tags)

    def op(doc):
        if len(doc["notes"]) >= config.RESEARCH_MAX_NOTES:
            raise ResearchError(f"At most {config.RESEARCH_MAX_NOTES} notes can be saved. Delete some first.", "limit_reached")
        if sum(1 for n in doc["notes"] if n["symbol"] == sym) >= config.RESEARCH_MAX_NOTES_PER_SYMBOL:
            raise ResearchError(f"At most {config.RESEARCH_MAX_NOTES_PER_SYMBOL} notes per symbol.", "limit_reached")
        now = json_store.now_iso()
        n = {"id": _new_id("n", doc), "symbol": sym, "title": title, "body": body, "tags": tags, "revision": 1,
             "created_at": now, "updated_at": now, "edits": 0, "versions": []}
        doc["notes"].append(n)
        _log(doc, sym, "note_created", n["id"], title or body[:60])
        return _note_public(n)
    return _mutate(op)


def update_note(nid: str, fields: dict, revision) -> dict:
    if not isinstance(fields, dict) or set(fields) - set(NOTE_FIELDS) or not fields:
        raise ResearchError("Send one or more of: title, body, tags.", "invalid_input")
    clean = {}
    if "title" in fields:
        clean["title"] = _text(fields["title"], "title", TITLE_MAX)
    if "body" in fields:
        clean["body"] = _text(fields["body"], "body", NOTE_MAX, required=True, multiline=True)
    if "tags" in fields:
        clean["tags"] = _tags(fields["tags"])

    def op(doc):
        n = _find(doc, "notes", nid, "note")
        _check_rev(n, revision, "note")
        changed = {k: v for k, v in clean.items() if n.get(k) != v}
        if not changed:
            return _note_public(n)
        if "title" in changed or "body" in changed:
            n.setdefault("versions", []).append({"at": n["updated_at"], "title": n.get("title"), "body": n["body"]})
            n["versions"] = n["versions"][-NOTE_VERSIONS_KEPT:]
        n.update(changed)
        n["revision"] += 1
        n["edits"] = int(n.get("edits", 0)) + 1
        n["updated_at"] = json_store.now_iso()
        _log(doc, n["symbol"], "note_edited", n["id"], n.get("title") or n["body"][:60])
        return _note_public(n)
    return _mutate(op)


def delete_note(nid: str, revision) -> dict:
    def op(doc):
        n = _find(doc, "notes", nid, "note")
        _check_rev(n, revision, "note")
        doc["notes"] = [x for x in doc["notes"] if x["id"] != nid]
        _log(doc, n["symbol"], "note_deleted", nid, n.get("title") or n["body"][:60])
        return {"deleted": nid}
    return _mutate(op)


# ----------------------------------------------------------------------------------------------------------- theses
def _thesis_public(t: dict, history: bool = True) -> dict:
    out = {k: t.get(k) for k in ("id", "symbol", "title", "stance", "status", "summary", "time_horizon", "confidence",
                                 "revision", "created_at", "updated_at", "status_changed_at", "history_pruned")
           + LIST_FIELDS}
    out["history_count"] = len(t.get("history") or [])
    if history:
        out["history"] = list(reversed(t.get("history") or []))
    return out


def list_theses(symbol: Optional[str] = None) -> dict:
    doc = _STORE.load()
    sym = symbol_arg(symbol) if symbol else None
    rows = [t for t in doc["theses"] if not sym or t["symbol"] == sym]
    order = {s: i for i, s in enumerate(STATUSES)}
    rows.sort(key=lambda t: t.get("updated_at") or "", reverse=True)     # newest first within each status
    rows.sort(key=lambda t: order[t["status"]])
    return {"theses": [_thesis_public(t, history=False) for t in rows], "symbol": sym, "revision": doc["revision"]}


def get_thesis(tid: str) -> dict:
    return _thesis_public(_find(_STORE.load(), "theses", tid, "thesis"))


def create_thesis(symbol, fields: dict) -> dict:
    if not isinstance(fields, dict) or set(fields) - set(THESIS_FIELDS):
        raise ResearchError(f"Unknown thesis field: {sorted(set(fields) - set(THESIS_FIELDS))[0][:24]}.", "invalid_input")
    sym = symbol_arg(symbol)
    clean = _clean_thesis_fields(fields, creating=True)

    def op(doc):
        if len(doc["theses"]) >= config.RESEARCH_MAX_THESES:
            raise ResearchError(f"At most {config.RESEARCH_MAX_THESES} theses can be saved.", "limit_reached")
        if sum(1 for t in doc["theses"] if t["symbol"] == sym) >= config.RESEARCH_MAX_THESES_PER_SYMBOL:
            raise ResearchError(f"At most {config.RESEARCH_MAX_THESES_PER_SYMBOL} theses per symbol. Delete a closed "
                                f"one first.", "limit_reached")
        now = json_store.now_iso()
        t = {"id": _new_id("t", doc), "symbol": sym, **clean, "revision": 1, "created_at": now, "updated_at": now,
             "status_changed_at": now, "history": [{"rev": 1, "at": now, "changes": {"created": {"from": None, "to": clean["status"]}}}],
             "history_pruned": 0}
        doc["theses"].append(t)
        _log(doc, sym, "thesis_created", t["id"], t["title"])
        return _thesis_public(t)
    return _mutate(op)


def update_thesis(tid: str, fields: dict, revision) -> dict:
    if not isinstance(fields, dict) or not fields or set(fields) - set(THESIS_FIELDS):
        bad = sorted(set(fields or {}) - set(THESIS_FIELDS)) if isinstance(fields, dict) else []
        raise ResearchError(f"Unknown thesis field: {bad[0][:24]}." if bad else "Nothing to update.", "invalid_input")
    clean = _clean_thesis_fields(fields, creating=False)

    def op(doc):
        t = _find(doc, "theses", tid, "thesis")
        _check_rev(t, revision, "thesis")
        changes = {k: {"from": t.get(k), "to": v} for k, v in clean.items() if t.get(k) != v}
        if not changes:
            return _thesis_public(t)
        now = json_store.now_iso()
        t.update({k: c["to"] for k, c in changes.items()})
        t["revision"] += 1
        t["updated_at"] = now
        if "status" in changes:
            t["status_changed_at"] = now
        t["history"].append({"rev": t["revision"], "at": now, "changes": changes})
        extra = len(t["history"]) - config.RESEARCH_MAX_REVISIONS
        if extra > 0:
            del t["history"][:extra]
            t["history_pruned"] = int(t.get("history_pruned", 0)) + extra
        _log(doc, t["symbol"], "thesis_status" if set(changes) == {"status"} else "thesis_updated", t["id"],
             t["title"] + (f" → {changes['status']['to'].replace('_', ' ')}" if "status" in changes else ""))
        return _thesis_public(t)
    return _mutate(op)


def delete_thesis(tid: str, revision) -> dict:
    def op(doc):
        t = _find(doc, "theses", tid, "thesis")
        _check_rev(t, revision, "thesis")
        doc["theses"] = [x for x in doc["theses"] if x["id"] != tid]
        _log(doc, t["symbol"], "thesis_deleted", tid, t["title"])
        return {"deleted": tid}
    return _mutate(op)


# -------------------------------------------------------------------------------------------------------- snapshots
def create_snapshot(symbol, data: dict, *, label=None, provider_retrieved_ts=None) -> dict:
    """Store server-built snapshot data (never data sent by the client)."""
    sym = symbol_arg(symbol)
    label = _text(label, "label", TITLE_MAX)

    def op(doc):
        mine = [s for s in doc["snapshots"] if s["symbol"] == sym]
        if len(mine) >= config.RESEARCH_MAX_SNAPSHOTS_PER_SYMBOL:
            raise ResearchError(f"At most {config.RESEARCH_MAX_SNAPSHOTS_PER_SYMBOL} snapshots per symbol. Delete an "
                                f"older one first.", "limit_reached")
        s = {"id": _new_id("s", doc), "symbol": sym, "created_at": json_store.now_iso(), "label": label,
             "provider": "yahoo", "provider_retrieved_ts": provider_retrieved_ts, "data": data}
        doc["snapshots"].append(s)
        _log(doc, sym, "snapshot_saved", s["id"], label or "Snapshot")
        return s
    return _mutate(op)


def list_snapshots(symbol) -> List[dict]:
    sym = symbol_arg(symbol)
    rows = [s for s in _STORE.load()["snapshots"] if s["symbol"] == sym]
    return sorted(rows, key=lambda s: s["created_at"], reverse=True)


def get_snapshot(sid: str) -> dict:
    return _find(_STORE.load(), "snapshots", sid, "snapshot")


def delete_snapshot(sid: str) -> dict:
    def op(doc):
        s = _find(doc, "snapshots", sid, "snapshot")
        doc["snapshots"] = [x for x in doc["snapshots"] if x["id"] != sid]
        _log(doc, s["symbol"], "snapshot_deleted", sid, s.get("label") or "Snapshot")
        return {"deleted": sid}
    return _mutate(op)


# ---------------------------------------------------------------------------------------------- history / summaries
_EVENT_LABEL = {"note_created": "Note added", "note_edited": "Note edited", "note_deleted": "Note deleted",
                "thesis_created": "Thesis created", "thesis_updated": "Thesis revised",
                "thesis_status": "Thesis status changed", "thesis_deleted": "Thesis deleted",
                "snapshot_saved": "Snapshot saved", "snapshot_deleted": "Snapshot deleted"}


def history(symbol, limit: int = 300) -> dict:
    """Chronological research activity for one symbol (newest first), from the activity log, plus each thesis's
    field-level revisions. Everything is the user's own record; no market data is re-dated."""
    sym = symbol_arg(symbol)
    doc = _STORE.load()
    # The log is append-only; timestamps have one-second resolution, so ties keep log order (newest last appended first).
    events = [(e.get("at") or "", i, dict(e, label=_EVENT_LABEL.get(e["type"], e["type"])))
              for i, e in enumerate(doc["activity"]) if e.get("symbol") == sym]
    events = [e for _, _, e in sorted(events, key=lambda x: (x[0], x[1]), reverse=True)]
    limit = max(1, min(int(limit), 1000))
    theses = {t["id"]: {"title": t["title"], "revisions": list(reversed(t["history"])),
                        "history_pruned": t.get("history_pruned", 0)} for t in doc["theses"] if t["symbol"] == sym}
    return {"symbol": sym, "events": events[:limit], "truncated": len(events) > limit,
            "activity_pruned": doc.get("activity_pruned", 0), "thesis_revisions": theses,
            "snapshots": [{k: s.get(k) for k in ("id", "created_at", "label", "provider", "provider_retrieved_ts")}
                          for s in sorted((s for s in doc["snapshots"] if s["symbol"] == sym),
                                          key=lambda s: s["created_at"], reverse=True)]}


def summary_for(symbols: List[str]) -> dict:
    """Research status per canonical symbol from the local store only (no provider calls)."""
    doc = _STORE.load()
    out = {}
    for sym in symbols:
        notes = [n for n in doc["notes"] if n["symbol"] == sym]
        theses = [t for t in doc["theses"] if t["symbol"] == sym]
        active = sorted((t for t in theses if t["status"] in ("open", "under_review")),
                        key=lambda t: t.get("updated_at") or "", reverse=True)
        stamps = [n.get("updated_at") for n in notes] + [t.get("updated_at") for t in theses] + \
                 [s["created_at"] for s in doc["snapshots"] if s["symbol"] == sym]
        stamps = [s for s in stamps if s]
        out[sym] = {"notes": len(notes), "theses": len(theses), "active_theses": len(active),
                    "active": None if not active else {k: active[0].get(k) for k in ("id", "title", "stance", "status",
                                                                                    "confidence", "updated_at")},
                    "last_activity": max(stamps) if stamps else None,
                    "status": "active_thesis" if active else "notes_only" if notes else
                    "inactive_thesis" if theses else "none"}
    return out


def recover() -> dict:
    doc, restored, aside = _STORE.recover()
    return {"recovered_from": restored, "preserved_as": aside, "notes": len(doc["notes"]), "theses": len(doc["theses"])}


def export_markdown(symbol: Optional[str] = None) -> str:
    """Plain-text Markdown export of notes and theses (one symbol or all). User content is written as-is inside the
    document structure; it is a download, never rendered as HTML by this app."""
    doc = _STORE.load()
    sym = symbol_arg(symbol) if symbol else None
    syms = sorted({x["symbol"] for k in ("notes", "theses") for x in doc[k] if not sym or x["symbol"] == sym})
    lines = ["# Research export", "", f"Exported {json_store.now_iso()} from Quant Workstation. User-entered notes and "
             "theses; not investment advice.", ""]
    for s in syms:
        lines += [f"## {s}", ""]
        for t in sorted((t for t in doc["theses"] if t["symbol"] == s), key=lambda t: t["created_at"]):
            lines += [f"### Thesis: {t['title']}", "",
                      f"- Stance: {t['stance']} · Status: {t['status'].replace('_', ' ')} · Revision {t['revision']}",
                      f"- Created {t['created_at']} · Updated {t['updated_at']}",
                      f"- Time horizon: {t.get('time_horizon') or '—'} · Confidence (user-entered, 1-5): "
                      f"{t.get('confidence') or '—'}", ""]
            if t.get("summary"):
                lines += [t["summary"], ""]
            for f in LIST_FIELDS:
                if t.get(f):
                    lines.append(f"**{f.replace('_', ' ').capitalize()}**")
                    for it in t[f]:
                        if isinstance(it, dict):
                            lines.append(f"- {it['text']}" + (f" (source: {it['source']})" if it.get("source") else
                                                              " (no source given)"))
                        else:
                            lines.append(f"- {it}")
                    lines.append("")
        for n in sorted((n for n in doc["notes"] if n["symbol"] == s), key=lambda n: n["created_at"]):
            lines += [f"### Note: {n.get('title') or '(untitled)'}", "",
                      f"_Created {n['created_at']} · updated {n['updated_at']}_"
                      + (f" · tags: {', '.join(n['tags'])}" if n.get("tags") else ""), "", n["body"], ""]
    if not syms:
        lines.append("No notes or theses saved" + (f" for {sym}." if sym else "."))
    return "\n".join(lines) + "\n"
