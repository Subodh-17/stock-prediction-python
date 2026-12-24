"""The optional birth profile. It is sensitive personal data, so it is kept apart from everything else:

  * its own file (config.COSMIC_PROFILE_PATH), created only after explicit consent
  * no .bak copy, so an edited or deleted value is really gone
  * not part of the workstation backup, any export, any other API, or any log line
  * nothing derived from it is saved: charts and readings are computed when asked for
"""
from __future__ import annotations

import glob
import os
import re
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import config
import json_store

FIELDS = {"birth_date": "Date of birth", "birth_time": "Time of birth", "timezone": "Time zone", "birthplace": "Birthplace",
          "latitude": "Latitude", "longitude": "Longitude"}
EARLIEST = date(1900, 1, 1)


class ProfileError(json_store.StoreError):
    status, code = 400, "invalid_input"


def _validate_doc(doc):
    if not isinstance(doc, dict) or doc.get("schema_version") != 1 or not isinstance(doc.get("profile"), dict):
        return "unknown format"
    try:
        clean(doc["profile"])
    except ProfileError:
        return "invalid values"
    return None


_STORE = json_store.JsonDocStore("birth profile", lambda: config.COSMIC_PROFILE_PATH, dict, _validate_doc)


def _text(raw: dict, field: str, limit: int):
    v = raw.get(field)
    if v is None or v == "":
        return None
    if not isinstance(v, str) or len(v) > limit or any(ord(c) < 32 for c in v):
        raise ProfileError(f"{FIELDS[field]} must be text of at most {limit} characters.")
    return v.strip() or None


def _angle(raw: dict, field: str, limit: int):
    v = raw.get(field)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not -limit <= v <= limit:      # NaN fails the range test
        raise ProfileError(f"{FIELDS[field]} must be a number from -{limit} to {limit}.")
    return float(v)


def clean(raw: dict) -> dict:
    """Validated profile. Error messages name the field and never repeat the value."""
    if set(raw) - set(FIELDS):
        raise ProfileError("The profile has a field this server does not know.")
    out = {"birth_date": _text(raw, "birth_date", 10), "birth_time": _text(raw, "birth_time", 5),
           "timezone": _text(raw, "timezone", 64), "birthplace": _text(raw, "birthplace", 80),
           "latitude": _angle(raw, "latitude", 90), "longitude": _angle(raw, "longitude", 180)}
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", out["birth_date"] or ""):
            raise ValueError
        born = date.fromisoformat(out["birth_date"])
    except ValueError:
        raise ProfileError("Date of birth must be a real date written as YYYY-MM-DD.") from None
    if not EARLIEST <= born <= datetime.now(timezone.utc).date():
        raise ProfileError("Date of birth must be between 1900-01-01 and today.")
    if out["birth_time"] and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", out["birth_time"]):
        raise ProfileError("Time of birth must be written as HH:MM, from 00:00 to 23:59.")
    if out["timezone"]:
        try:
            zone = ZoneInfo(out["timezone"])
        except Exception:                                       # unknown name, or one that is not a safe key
            raise ProfileError("Time zone must be a name such as Asia/Kolkata or Europe/London.") from None
        if out["birth_time"]:
            local = datetime.combine(born, time.fromisoformat(out["birth_time"]), zone)
            if local.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
                raise ProfileError("That local time did not exist on that date: the clocks were moved forward.")
    if (out["latitude"] is None) != (out["longitude"] is None):
        raise ProfileError("Give both latitude and longitude, or neither.")
    return out


def load():
    raw = _STORE.read_raw()
    return None if raw is None else _STORE.parse(raw)["profile"]


def save(raw: dict, consent) -> dict:
    if consent is not True:
        raise ProfileError("Confirm that this birth information may be stored on this server.", "consent_required")
    profile = clean(raw)
    with _STORE.locked() as path:
        json_store.atomic_write(path, json_store.serialize({"schema_version": 1, "saved_at": json_store.now_iso(),
                                                            "profile": profile}), _STORE.label)
    return profile


def delete() -> bool:
    """Remove the profile and anything that could still hold it. Works even if the file is damaged."""
    with _STORE.locked() as path:
        found = os.path.exists(path)
        for p in [path, *glob.glob(glob.escape(path) + ".*")]:
            if p == path + ".lock":
                continue                                        # empty, and in use right now
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            except OSError as e:
                raise json_store.StorageError(f"Could not delete the birth profile ({type(e).__name__}). Try again.") from None
    return found
