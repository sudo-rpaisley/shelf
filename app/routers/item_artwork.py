"""Shared artwork checks for the detail picker and multipart editor Save."""

from fastapi import HTTPException

from app import features, i18n
from app.config import MUSIC_MEDIA_TYPES
from app.database import get_db, get_setting
from app.routers import items_common
from app.services import catalogue_security, covers, item_write, music_cover_picker
from app.services.transaction_resources import register_transaction_resource


def _target(db, item_id, *, library_ids=None, publishing=False):
    # Recheck the installed principal, account and item membership on the
    # locked connection. A library editor need not be a global editor.
    actor = catalogue_security.current_actor()
    if not actor:
        raise HTTPException(403, "Forbidden")
    bindings = items_common.authorize_item_targets(db, [item_id], user=actor, library_ids=library_ids)
    item = db.execute("SELECT * FROM items_live WHERE id = ?", (item_id,)).fetchone()
    if not item or item["media_type"] not in MUSIC_MEDIA_TYPES:
        raise HTTPException(404, "Not found")
    if get_setting(db, features.setting_key("music")) == "0":
        return item, None, None
    release = db.execute("SELECT * FROM music_releases WHERE item_id = ?", (item_id,)).fetchone()
    rid = music_cover_picker.release_id(release["musicbrainz_release_id"]) if release else None
    if publishing:
        # Start the transaction's file fence before the last version check.
        # CoverStage.store borrows it and owns the actual undo/cleanup journal.
        register_transaction_resource(db, publication_dir=covers.COVERS_DIR,
                                      after_commit=lambda: None, after_rollback=lambda: None)
    identity = [actor.get(k) for k in ("id", "username", "role", "token_version", "api_token_id")]
    state = music_cover_picker.fingerprint([identity, bindings[item_id]], item, release)
    return item, rid, state


def target(item_id):
    with get_db() as db, item_write._write_scope(db):
        return _target(db, item_id)


def stale():
    message = i18n.gettext("This artwork choice has expired or the item has changed. Open Find cover again.")
    return HTTPException(409, message, headers={"HX-Trigger": items_common._toast_header(message, "error")})


def checked_release(db, item_id, library_ids, url, choice, *, publishing=False):
    """Called under the caller's write lock before download and again before Save."""
    row = db.execute("SELECT media_type FROM items_live WHERE id = ?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Not found")
    if row["media_type"] not in MUSIC_MEDIA_TYPES and not choice:
        return None  # Ordinary, non-music provider selection.
    _, rid, state = _target(db, item_id, library_ids=library_ids, publishing=publishing)
    if state is None:
        raise HTTPException(403, features.disabled_message("music"))
    if not rid or not music_cover_picker.valid_choice(state, url, choice):
        raise stale()
    return rid


async def stage_choice(stage, url, rid):
    content = await music_cover_picker.download(url, rid)
    return covers.stage_uploaded_cover(stage, content) if content else None
