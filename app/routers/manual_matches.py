"""Review an existing item before the Add page restores it or marks it owned.

The barcode, never the submitted title or a client-supplied item ID, locates
the target. Check it again under the manual writer's BEGIN IMMEDIATE. No
preview, refusal or cancellation writes an item, scan log or pending record.
"""
import hashlib
import hmac
import json
import time

from app import auth, i18n
from app.routers import add_values
from app.services import covers, isbn as isbn_svc, item_write, libraries, lists
from app.services.catalogue_security import require_item_role


async def draft_key(request, form):
    """Bind the exact draft, including a selected file, before taking the lock."""
    if 'add_review' not in form:
        return None  # Scan, Shelf Fill and existing manual API clients
    if form.get('add_review') == 'check' and not form.get('isbn', '').strip():
        return None  # No identity to match. A submitted decision is still checked.
    user = request.state.user
    actor = [user.get(k) for k in ('id', 'username', 'role', 'token_version', 'api_token_id')]
    fields = {k: str(form.get(k)) for k in form if k not in ('add_review', 'cover')}
    upload = form.get('cover')
    image = None
    if getattr(upload, 'size', 0):
        content = await upload.read(covers.MAX_COVER_SIZE + 1)
        await upload.seek(0)
        image = [upload.size, hashlib.sha256(content).hexdigest()]
    data = json.dumps(['manual-match-v1', actor, fields, image], sort_keys=True).encode()
    return hmac.digest(auth.get_secret_key().encode(), data, 'sha256')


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
