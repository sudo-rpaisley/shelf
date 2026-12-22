"""A short-lived, read-only review of one exact MusicBrainz pressing.

Carry the normalised pressing in the signed form, so Save needs neither a
second lookup nor a draft row. Local data only contributes to the signature.
"""

from datetime import date
import hashlib
import hmac
import json
import re
import time
from uuid import UUID

import jwt
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app import auth

SEARCH_LIMIT = 15
MAX_RESPONSE = 1024 * 1024
MAX_REVIEW = 256 * 1024
REVIEW_SECONDS = 10 * 60


def valid_id(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except (ValueError, AttributeError, TypeError):
        return False


class _Record(BaseModel):
    # Project only facts the review displays or music_catalog persists.
    model_config = ConfigDict(strict=True, str_max_length=1024)


class _Track(_Record):
    position: int
    number: str
    title: str
    artist_credit: str | None = None
    duration_ms: int | None = Field(default=None, ge=0, le=2**31 - 1)
    musicbrainz_recording_id: str | None = None


class _Medium(_Record):
    position: int | str
    format: str | None = None
    title: str | None = None
    track_count: int = Field(ge=0, le=10000)
    tracks: list[_Track] = Field(max_length=500)


class _Release(_Record):
    title: str
    artist_credit: str | None = None
    musicbrainz_release_id: str
    musicbrainz_release_group_id: str | None = None
    release_type: str | None = None
    release_status: str | None = None
    release_date: str | None = None
    first_release_date: str | None = None
    country: str | None = None
    label: str | None = None
    catalog_number: str | None = None
    barcode: str | None = None
    packaging: str | None = None
    media_count: int = Field(ge=0, le=100)
    format_summary: str | None = None
    media: list[_Medium] = Field(default_factory=list, max_length=100)

    @field_validator("release_date", "first_release_date")
    @classmethod
    def valid_date(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", value):
            raise ValueError("Invalid MusicBrainz date")
        # Validate the calendar date without inventing precision for storage.
        date.fromisoformat(value + "-01" * (2 - value.count("-")))
        return value


def candidate(payload: dict, *, expected_id: str | None = None) -> dict:
    """The same projection for a search hit and its full lookup."""
    release = _Release.model_validate(payload)
    rid = release.musicbrainz_release_id
    group = release.musicbrainz_release_group_id
    if not valid_id(rid) or (expected_id is not None and rid != expected_id):
        raise ValueError("Wrong MusicBrainz release")
    if group is not None and (not valid_id(group) or group == rid):
        raise ValueError("Invalid MusicBrainz release group")
    data = release.model_dump()
    # This fork's writer persists the positions verbatim. Sign exactly the
    # numbers the editor sees, even if two media claim the same number.
    used = set()
    for medium in data["media"]:
        raw = str(medium["position"]).strip()
        pos = int(raw) if raw.isdecimal() and len(raw) <= 10 else 0
        if not 1 <= pos <= 2**31 or pos in used:
            pos = max(used, default=0) + 1
        used.add(pos)
        medium["position"] = pos
    data["media"].sort(key=lambda m: m["position"])
    return data


def review_key() -> bytes:
    # A review must never be usable as a Shelf session (or vice versa).
    return hmac.digest(auth.get_secret_key().encode(), b"music-match-v1", "sha256")


def fingerprint(user, library_id, item, release) -> str:
    """Detect same-second edits and changes anywhere in the local release tree."""
    actor = [user[k] for k in ("id", "username", "token_version", "role")]
    state = json.dumps([actor, library_id, dict(item), release], sort_keys=True).encode()
    return hashlib.sha256(state).hexdigest()


def sign(state: str, release: dict) -> str:
    token = jwt.encode({"state": state, "release": release, "exp": int(time.time()) + REVIEW_SECONDS},
                       review_key(), algorithm="HS256")
    if len(token) > MAX_REVIEW:
        raise ValueError("Release too large to review")
    return token


def reviewed_release(key: bytes, token: str, state: str) -> dict | None:
    if not isinstance(token, str) or not token or len(token) > MAX_REVIEW:
        return None
    try:
        review = jwt.decode(token, key, algorithms=["HS256"], options={"require": ["exp"]})
    except (jwt.InvalidTokenError, RecursionError):
        return None
    return review["release"] if review["state"] == state else None


def action_ticket(state: str, action: str) -> str:
    """Bind a button to the copy and pressing the editor actually saw.

    The action namespace can never match a review's plain state digest. No
    provider response, local fields or credentials are needed in this form.
    """
    return sign(f'action:{action}:{state}', {})


def current_action(key: bytes, token: str, state: str, action: str) -> bool:
    return reviewed_release(key, token, f'action:{action}:{state}') == {}
