"""Persistence helpers for Shelf's music-specific relational model.

The generic ``items`` row remains the owned/catalogued object.  These helpers
store the exact release metadata beneath it and automatically link other owned
formats that MusicBrainz says belong to the same release group.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from functools import wraps

from app.services import libraries
from app.services.catalogue_security import current_actor, require_item_role
from app.services.item_write import _write_scope


def _catalogue_write(operation):
    @wraps(operation)
    def write(db, item_id, *args, **kwargs):
        with _write_scope(db):
            require_item_role(db, item_id, "editor")
            return operation(db, item_id, *args, **kwargs)
    return write


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def selected_discogs_release_id(db, item_id: int) -> int | None:
    """Translate retained/native pressing identity only when it is unambiguous."""
    if require_item_role(db, item_id, "viewer") is None:
        return None
    if not db.execute("SELECT 1 FROM items_live WHERE id = ?", (item_id,)).fetchone():
        return None
    row = db.execute("SELECT discogs_release_id FROM music_releases WHERE item_id = ?", (item_id,)).fetchone()
    values = {str(record["value"]).strip() for record in db.execute(
        "SELECT value FROM music_identifiers WHERE item_id = ? AND identifier_type = 'discogs_release_id'",
        (item_id,),
    ).fetchall()}
    if row and row["discogs_release_id"]:
        values.add(str(row["discogs_release_id"]))
    if not values:
        return None
    if len(values) != 1:
        raise ValueError("Conflicting Discogs pressing identities; select the exact pressing explicitly")
    value = values.pop()
    if not value.isascii() or not value.isdigit() or len(value) > 19 or not 0 < int(value) < 2**63:
        raise ValueError("Invalid saved Discogs pressing identity")
    return int(value)


def _discogs_is_fresh(value: str | None) -> bool:
    """Discogs API data older than six hours must not be displayed."""
    if not value:
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - stamp <= timedelta(hours=6)


@_catalogue_write
def replace_reviewed_release(db, item_id: int, previous_id: str, release: dict) -> None:
    """Only the confirmed review writer may switch an existing pressing.

    Claim the new identity and refresh its metadata in one savepoint. Keep
    the same row, Discogs selection, collector data and links. Format links
    have no provenance: an old one may have been made by hand.
    """
    from app.services.music_match import valid_id

    rid = release['musicbrainz_release_id']
    group = release['musicbrainz_release_group_id']
    if (not previous_id or previous_id.lower() in (rid, group) or not valid_id(rid)
            or not valid_id(group) or rid == group or not release.get('media')):
        raise ValueError('Invalid replacement pressing')
    if db.execute('SELECT 1 FROM music_releases WHERE musicbrainz_release_id = ? COLLATE NOCASE', (rid,)).fetchone():
        raise ValueError('Pressing already held')
    if db.execute('UPDATE music_releases SET musicbrainz_release_id = ? '
                  'WHERE item_id = ? AND musicbrainz_release_id = ?', (rid, item_id, previous_id)).rowcount != 1:
        raise ValueError('Saved pressing changed')
    save_release(db, item_id, release)


@_catalogue_write
def save_release(db, item_id: int, release: dict) -> None:
    """Upsert release metadata and replace its provider-owned media/track tree.

    Collector-entered condition and edition-note columns are deliberately not
    touched by the conflict update: re-enriching from MusicBrainz must never
    erase information about the user's particular copy.
    """
    require_item_role(db, item_id, "editor")
    incoming_id = str(release.get("musicbrainz_release_id") or "").strip()
    if not incoming_id:
        raise ValueError("An exact MusicBrainz release ID is required")
    current = db.execute(
        "SELECT musicbrainz_release_id FROM music_releases WHERE item_id = ?", (item_id,),
    ).fetchone()
    if current and current["musicbrainz_release_id"] and current["musicbrainz_release_id"] != incoming_id:
        raise ValueError("This item already has a different exact MusicBrainz release identity")
    db.execute(
        """
        INSERT INTO music_releases (
            item_id, artist_credit, musicbrainz_release_id,
            musicbrainz_release_group_id, release_type, release_status,
            release_date, first_release_date, country, label, catalog_number,
            packaging, media_count, format_summary, metadata_source,
            metadata_updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            artist_credit = excluded.artist_credit,
            musicbrainz_release_id = excluded.musicbrainz_release_id,
            musicbrainz_release_group_id = excluded.musicbrainz_release_group_id,
            release_type = excluded.release_type,
            release_status = excluded.release_status,
            release_date = excluded.release_date,
            first_release_date = excluded.first_release_date,
            country = excluded.country,
            label = excluded.label,
            catalog_number = excluded.catalog_number,
            packaging = excluded.packaging,
            media_count = excluded.media_count,
            format_summary = excluded.format_summary,
            metadata_source = excluded.metadata_source,
            metadata_updated_at = excluded.metadata_updated_at
        """,
        (
            item_id,
            release.get("artist_credit"),
            release.get("musicbrainz_release_id"),
            release.get("musicbrainz_release_group_id"),
            release.get("release_type"),
            release.get("release_status"),
            release.get("release_date"),
            release.get("first_release_date"),
            release.get("country"),
            release.get("label"),
            release.get("catalog_number"),
            release.get("packaging"),
            release.get("media_count"),
            release.get("format_summary"),
            release.get("source") or "musicbrainz",
            _now(),
        ),
    )

    # The media/track hierarchy is provider-owned. Replacing it atomically is
    # simpler and safer than trying to diff tracklists where provider edits can
    # insert/reorder tracks. Foreign-key cascade clears music_tracks.
    db.execute("DELETE FROM music_media WHERE item_id = ?", (item_id,))
    for medium_index, medium in enumerate(release.get("media") or [], start=1):
        cursor = db.execute(
            """
            INSERT INTO music_media (item_id, position, format, title, track_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                item_id,
                medium.get("position") or medium_index,
                medium.get("format"),
                medium.get("title"),
                medium.get("track_count"),
            ),
        )
        medium_id = cursor.lastrowid
        for track_index, track in enumerate(medium.get("tracks") or [], start=1):
            db.execute(
                """
                INSERT INTO music_tracks (
                    medium_id, position, number, title, artist_credit,
                    duration_ms, musicbrainz_recording_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    medium_id,
                    track.get("position") or track_index,
                    track.get("number"),
                    track.get("title") or "Untitled",
                    track.get("artist_credit"),
                    track.get("duration_ms"),
                    track.get("musicbrainz_recording_id"),
                ),
            )

    _link_release_group_siblings(db, item_id, release.get("musicbrainz_release_group_id"))



@_catalogue_write
def save_discogs_enrichment(db, item_id: int, release: dict) -> bool:
    """Cache one selected Discogs Release without changing MusicBrainz identity.

    Discogs-sourced identifiers are replaceable provider cache. Manually entered
    matrix/runout data is source='manual' and therefore survives every refresh.
    """
    require_item_role(db, item_id, "editor")
    try:
        release_id = int(str(release.get("discogs_release_id")).strip())
    except (TypeError, ValueError):
        raise ValueError("a Discogs release ID is required")
    if release_id <= 0:
        raise ValueError("a Discogs release ID is required")
    if not db.execute("SELECT 1 FROM music_releases WHERE item_id = ?", (item_id,)).fetchone():
        return False
    from app.services import discogs_selection
    # Explicit selection owns both representations and clears obsolete cache
    # before this transaction fills the newly selected provider response.
    discogs_selection.set_selected_release_id(db, item_id, release_id)

    cursor = db.execute(
        """
        UPDATE music_releases SET
            discogs_release_id = ?, discogs_master_id = ?, discogs_label = ?,
            discogs_catalog_number = ?, discogs_format_summary = ?,
            discogs_genres = ?, discogs_styles = ?, discogs_notes = ?,
            discogs_updated_at = ?
        WHERE item_id = ?
        """,
        (
            release_id,
            release.get("discogs_master_id"),
            release.get("label"),
            release.get("catalog_number"),
            release.get("format_summary"),
            json.dumps(release.get("genres") or [], ensure_ascii=False),
            json.dumps(release.get("styles") or [], ensure_ascii=False),
            release.get("notes"),
            _now(),
            item_id,
        ),
    )
    if cursor.rowcount == 0:
        return False

    db.execute(
        "DELETE FROM music_identifiers WHERE item_id = ? AND source = 'discogs' "
        "AND identifier_type != 'discogs_release_id'",
        (item_id,),
    )
    for identifier in release.get("identifiers") or []:
        if not isinstance(identifier, dict):
            continue
        if identifier.get("identifier_type") == "discogs_release_id":
            continue
        try:
            add_identifier(
                db,
                item_id,
                identifier.get("identifier_type") or "other",
                identifier.get("value") or "",
                identifier.get("description"),
                source="discogs",
            )
        except ValueError:
            continue
    return True


@_catalogue_write
def clear_discogs_enrichment(db, item_id: int) -> bool:
    """Remove the selected Discogs pressing and all provider-owned cache."""
    require_item_role(db, item_id, "editor")
    from app.services import discogs_selection
    changed = discogs_selection.clear_selected_release_id(db, item_id)
    return changed or bool(db.execute("SELECT 1 FROM music_releases WHERE item_id = ?", (item_id,)).fetchone())


def _link_release_group_siblings(db, item_id: int, release_group_id: str | None) -> None:
    """Use Shelf's existing format links for editions of the same album/work."""
    if not release_group_id:
        return
    siblings = db.execute(
        "SELECT mr.item_id FROM music_releases mr JOIN items_live i ON i.id = mr.item_id "
        "WHERE mr.musicbrainz_release_group_id = ? COLLATE NOCASE AND mr.item_id != ?",
        (release_group_id, item_id),
    ).fetchall()
    for row in siblings:
        # A visible sibling in a different library may be read-only. A match
        # in one library must not create a relationship in another.
        if current_actor() and libraries.item_library_id(db, row["item_id"]) != libraries.item_library_id(db, item_id):
            continue
        a, b = sorted((item_id, row["item_id"]))
        db.execute(
            "INSERT OR IGNORE INTO item_links (item_a_id, item_b_id, link_type) "
            "VALUES (?, ?, 'format')",
            (a, b),
        )


def get_media(db, item_id: int) -> list[dict]:
    """Tracks can exist on a manually catalogued item before a release does."""
    require_item_role(db, item_id, "viewer")
    media_rows = db.execute(
        "SELECT * FROM music_media WHERE item_id = ? ORDER BY position, id",
        (item_id,),
    ).fetchall()
    media = []
    for medium_row in media_rows:
        medium = dict(medium_row)
        medium["tracks"] = [
            dict(track)
            for track in db.execute(
                "SELECT * FROM music_tracks WHERE medium_id = ? ORDER BY position, id",
                (medium_row["id"],),
            ).fetchall()
        ]
        media.append(medium)
    return media


def get_identifiers(db, item_id: int) -> list[dict]:
    require_item_role(db, item_id, "viewer")
    return [
        dict(identifier)
        for identifier in db.execute(
            "SELECT * FROM music_identifiers WHERE item_id = ? "
            "ORDER BY identifier_type COLLATE NOCASE, value COLLATE NOCASE, id",
            (item_id,),
        ).fetchall()
    ]


def get_release(db, item_id: int) -> dict | None:
    """Hydrate one music release including media, tracks and identifiers."""
    row = db.execute(
        "SELECT mr.* FROM music_releases mr JOIN items_live i ON i.id = mr.item_id WHERE mr.item_id = ?", (item_id,)
    ).fetchone()
    if not row:
        return None
    release = dict(row)
    release["media"] = get_media(db, item_id)
    for field in ("discogs_genres", "discogs_styles"):
        raw = release.get(field)
        try:
            release[field] = json.loads(raw) if raw else []
        except (TypeError, ValueError, json.JSONDecodeError):
            release[field] = []
    release["discogs_fresh"] = _discogs_is_fresh(release.get("discogs_updated_at"))
    try:
        selected = selected_discogs_release_id(db, item_id)
    except ValueError:
        selected = None
        release["discogs_fresh"] = False
    if selected is not None and selected != release.get("discogs_release_id"):
        release["discogs_fresh"] = False
    if not release["discogs_fresh"]:
        for field in ("discogs_label", "discogs_catalog_number", "discogs_format_summary", "discogs_notes"):
            release[field] = None
        release["discogs_genres"] = release["discogs_styles"] = []

    identifiers = get_identifiers(db, item_id)
    release["identifiers"] = [
        identifier for identifier in identifiers if identifier.get("source") != "discogs"
    ]
    release["discogs_identifiers"] = (
        [identifier for identifier in identifiers if identifier.get("source") == "discogs"]
        if release["discogs_fresh"] else []
    )
    return release


@_catalogue_write
def update_copy_details(
    db,
    item_id: int,
    *,
    edition_notes: str | None,
    media_condition: str | None,
    packaging_condition: str | None,
    condition_notes: str | None,
) -> bool:
    """Update fields describing the user's copy, not provider metadata."""
    require_item_role(db, item_id, "editor")
    cursor = db.execute(
        """
        UPDATE music_releases
        SET edition_notes = ?, media_condition = ?, packaging_condition = ?,
            condition_notes = ?
        WHERE item_id = ?
        """,
        (
            edition_notes or None,
            media_condition or None,
            packaging_condition or None,
            condition_notes or None,
            item_id,
        ),
    )
    return cursor.rowcount > 0


@_catalogue_write
def add_identifier(
    db,
    item_id: int,
    identifier_type: str,
    value: str,
    description: str | None = None,
    *,
    source: str = "manual",
) -> None:
    require_item_role(db, item_id, "editor")
    identifier_type = (identifier_type or "").strip()
    value = (value or "").strip()
    source = (source or "manual").strip() or "manual"
    if not identifier_type or not value:
        raise ValueError("identifier type and value are required")
    db.execute(
        "INSERT OR IGNORE INTO music_identifiers "
        "(item_id, identifier_type, value, description, source) VALUES (?, ?, ?, ?, ?)",
        (item_id, identifier_type, value, (description or "").strip() or None, source),
    )


@_catalogue_write
def remove_identifier(db, item_id: int, identifier_id: int) -> bool:
    require_item_role(db, item_id, "editor")
    cursor = db.execute(
        "DELETE FROM music_identifiers WHERE id = ? AND item_id = ?",
        (identifier_id, item_id),
    )
    return cursor.rowcount > 0
