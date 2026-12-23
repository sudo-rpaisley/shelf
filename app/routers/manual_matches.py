"""Review an existing item before the Add page restores it or marks it owned.

The barcode, never the submitted title or a client-supplied item ID, locates
the target. Check it again under the manual writer's BEGIN IMMEDIATE. No
preview, refusal or cancellation writes an item, scan log or pending record.
"""
import hashlib
import hmac
import json
import re
import sqlite3
import time
from dataclasses import dataclass

from fastapi import HTTPException
from fastapi.responses import HTMLResponse

from app import auth, i18n
from app.config import MEDIA_TYPES
from app.routers import add_values, items_common
from app.services import covers, isbn as isbn_svc, item_write, libraries, lists, restore_report
from app.services.catalogue_security import require_item_role


def invalid_image():
    return item_write.ItemValueError(i18n.gettext(
        'Choose one JPEG, PNG, GIF or WebP image (100 bytes to 10 MiB), or clear the selection.'))


async def _reviewed_image(form):
    """Read once before the lock. None means an empty control, not an empty file."""
    upload = form.get('cover')
    if len(form.getlist('cover')) > 1 or any(form.getlist('cover_url')):
        raise invalid_image()
    if not upload:
        return None
    if not hasattr(upload, 'read'):
        raise invalid_image()
    if not upload.filename and not upload.size:
        return None
    try:
        content = await upload.read(covers.MAX_COVER_SIZE + 1)
    except (OSError, ValueError):
        raise invalid_image() from None
    if len(content) != upload.size or len(content) > covers.MAX_COVER_SIZE:
        raise invalid_image()
    return content


@dataclass(frozen=True)
class ReviewedDraft:
    key: bytes | None
    image: bytes | None


async def draft_key(request, form) -> ReviewedDraft | None:
    """Bind the exact draft, including a selected file, before taking the lock."""
    if 'add_review' not in form:
        return None  # Scan, Shelf Fill and existing manual API clients
    content = await _reviewed_image(form)
    if form.get('add_review') == 'check' and not form.get('isbn', '').strip():
        return ReviewedDraft(None, content)  # No identity to match; still validate any cover.
    user = request.state.user
    actor = [user.get(k) for k in ('id', 'username', 'role', 'token_version', 'api_token_id')]
    fields = {k: str(form.get(k)) for k in form if k not in ('add_review', 'cover')}
    image = None
    if content is not None:
        image = [len(content), hashlib.sha256(content).hexdigest()]
    data = json.dumps(['manual-match-v1', actor, fields, image], sort_keys=True).encode()
    return ReviewedDraft(hmac.digest(auth.get_secret_key().encode(), data, 'sha256'), content)


def _slots(isbn, upc):
    """Stored spellings, including those left behind by migrations 20 and 21."""
    if isbn:
        yield 'isbn', isbn
        short = isbn_svc.isbn13_to_isbn10(isbn)
        if short:
            yield 'isbn', short
            if short.endswith('X'):
                yield 'isbn', short.lower()
    elif upc:
        codes = (upc, upc[1:]) if len(upc) == 13 and upc.startswith('0') else (upc,)
        for code in codes:
            yield 'upc', code
            yield 'isbn', code  # Retail barcodes used to be filed here.


def _target(db, isbn, upc, media_type):
    """Find every holder before choosing. Two spellings on one item are fine."""
    kinds = ('book', 'kids_book') if media_type == 'book' else (media_type,)
    live = {}
    deleted = set()
    restorable = set()
    for field, code in _slots(isbn, upc):
        for kind in kinds:
            slot = {field: code, 'media_type': kind}
            item_write._refuse_hidden_collisions(db, slot)
            hit = item_write._trashed_twin(db, slot)
            if hit:
                item_id = hit[0]['id']
                deleted.add(item_id)
                # Only the native insert and legacy book funnels can restore
                # here. Never fall through to an insert for a historical slot.
                if ((field == 'isbn' and code == isbn) or
                        (field == 'upc' and code == upc and kind == media_type)):
                    restorable.add(item_id)
                continue
            sql = ('SELECT id, title FROM items_live WHERE isbn = ? AND media_type = ?' if field == 'isbn'
                   else 'SELECT id, title FROM items_live WHERE upc = ? AND media_type = ?')
            row = db.execute(sql, (code, kind)).fetchone()
            if row:
                live[row['id']] = dict(row)
    if len(live) + len(deleted) > 1:
        raise item_write.IdentifierUnavailable('This identifier is unavailable')
    if deleted - restorable:
        raise item_write.IdentifierUnavailable('This identifier is unavailable. ' + i18n.gettext('Restore it from Trash'))
    return next(iter(live.values()), None), next(iter(deleted), None)


def _stale():
    return item_write.ItemValueError(i18n.gettext('This match has changed or expired. Check your draft and save again.'))


def check(db, form, key, isbn, upc, media_type, mode, library_id):
    """Return the live duplicate and any question still requiring a decision."""
    if mode not in ('add', 'wishlist'):
        raise _stale()
    choice = form.get('add_review')
    existing, deleted_id = _target(db, isbn, upc, media_type)
    item_id = existing['id'] if existing else deleted_id
    if item_id:
        add_values.check_destination(db, item_id, library_id)
    wished = item_id and lists.is_member(db, lists.WISHLIST, item_id)
    if not item_id or (existing and (mode == 'wishlist' or not wished)):
        if choice != 'check':  # A stale decision must not turn into an insert or duplicate.
            raise _stale()
        return existing, None

    row = require_item_role(db, item_id, 'editor', include_deleted=True)
    restoring = row['deleted_at'] is not None
    library = libraries.item_library_id(db, item_id)
    now = int(time.time())

    def signature(expiry):
        data = json.dumps([expiry, library, dict(row), wished], sort_keys=True).encode()
        return hmac.digest(key, data, 'sha256').hex()

    if choice == 'check':
        expiry = now + 600
        return existing, {'choice': f'{expiry}.{signature(expiry)}', 'title': row['title'],
                          'restoring': restoring, 'to_owned': bool(row['owned']) or mode != 'wishlist',
                          'upload': bool(getattr(form.get('cover'), 'size', 0))}
    if not isinstance(choice, str) or not choice.isascii() or len(choice) > 80:
        raise _stale()
    expiry, _, supplied = choice.partition('.')
    if not expiry.isdigit() or int(expiry) <= now or not hmac.compare_digest(signature(int(expiry)), supplied):
        raise _stale()
    return existing, None


def receipt(db, item_id):
    """Read shared ownership together with the decision, before releasing the lock."""
    row = require_item_role(db, item_id, 'viewer')
    ownership = 'owned' if row['owned'] else 'wishlist' if lists.is_member(db, lists.WISHLIST, item_id) else 'neither'
    return {'manual_ownership': ownership, 'media_type': row['media_type'],
            'title': row['title'], 'authors': row['authors']}


def _artwork(path, *, saved=None, failed=False, ignored=False):
    """Report the observed result, never a provider URL or a promise of queued work."""
    local = None
    if isinstance(path, str) and re.fullmatch(r'covers/[\w.-]+\.(?:jpg|jpeg|png|gif|webp)', path):
        name = path.removeprefix('covers/')
        file = covers.COVERS_DIR / name
        try:
            if not name.startswith(('pending_', 'preview_', '-')) and not file.is_symlink() and file.is_file() and file.stat().st_size:
                local = path
        except OSError:
            pass  # A missing or inaccessible file must not obscure a committed save.
    if failed:
        outcome = 'failed'
    elif local:
        outcome = 'saved' if local == saved else 'retained'
    else:
        outcome = 'unavailable' if path else 'missing'
    return {'cover_path': local, 'cover_pending': False, 'manual_cover': outcome, 'ignored_cover': ignored}


def saved_without_receipt(status):
    """Keep the refusal and disclose no item details, but acknowledge admission."""
    return HTMLResponse('', status_code=status, headers={'Cache-Control': 'no-store', 'X-Shelf-Add': 'saved'})


def finish(request, form, *, status, code, media_type, mode, item_id, title, stored, library_ids,
           cover_path=None, cover_failed=False, ignored=False):
    """Record history and show the result. Only reviewed Add supplies bindings."""
    reviewed = library_ids is not None
    try:
        current = items_common._log_scan(code, media_type, status, item_id, mode, library_ids=library_ids)
    except HTTPException as exc:
        if not reviewed or status == 'duplicate' or exc.status_code not in (403, 404):
            raise
        return saved_without_receipt(exc.status_code)
    except sqlite3.Error:
        if not reviewed or status == 'duplicate':
            raise
        return saved_without_receipt(503)

    existing = status in ('promoted', 'duplicate')
    card = {'status': status, 'isbn': code, 'item_id': item_id, 'title': title}
    if not existing:
        card.update(source='manual', media_type=media_type, media_type_label=i18n.gettext(MEDIA_TYPES.get(media_type, media_type)))
        if status == 'restored' and not reviewed:
            card.update(restore_report.restored_card(item_id))
            if cover_path:
                card['cover_path'] = cover_path
        else:
            card.update(authors=form.get('authors'), cover_path=cover_path)
    card.update(stored)
    if reviewed:
        card.update(_artwork(current['cover_path'], saved=cover_path, failed=cover_failed, ignored=ignored))
    response = request.app.state.templates.TemplateResponse(
        request, 'fragments/scan_result.html', card, headers={'Cache-Control': 'no-store'} if reviewed else None)
    if not existing:
        message = f'Added to wishlist: {title[:50]}' if mode == 'wishlist' else f'Added: {title[:50]}'
        if status == 'restored':
            message = i18n.gettext('Restored from Trash') + ': ' + card['title'][:50]
        if cover_failed:
            message += ' — cover could not be saved'
        response.headers['HX-Trigger'] = items_common._toast_header(message, 'warning' if cover_failed else 'success')
    return response
