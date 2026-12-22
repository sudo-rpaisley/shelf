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
from app.routers import item_barcode_edit
from app.services import covers, item_write, libraries, lists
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


def _target(db, existing, isbn, upc, media_type):
    """Use the same canonical and legacy slots as the duplicate and restore paths."""
    slots = {'isbn': isbn, 'upc': upc, 'media_type': media_type}
    item_write._refuse_hidden_collisions(db, slots)
    hit = item_write._trashed_twin(db, slots)
    if upc:
        # A pre-#20 retail code can still occupy the ISBN column. Do not
        # choose between two holders or insert past a deleted legacy row.
        old = {'isbn': upc, 'media_type': media_type}
        item_write._refuse_hidden_collisions(db, old)
        legacy = item_barcode_edit.find_duplicate_item(db, upc, None, media_type)
        if item_write._trashed_twin(db, old) or (legacy and (hit or legacy != existing)):
            raise item_write.IdentifierUnavailable('This identifier is unavailable')
    if existing:
        return existing['id']
    if hit:
        return hit[0]['id']
    alias = item_barcode_edit._legacy_isbn_row(db, isbn, media_type)
    return alias['id'] if alias else None


def _stale():
    return item_write.ItemValueError(i18n.gettext('This match has changed or expired. Check your draft and save again.'))


def check(db, form, key, existing, isbn, upc, media_type, mode):
    """Return a question for the first submit, or validate a deliberate choice."""
    if key is None:
        return None
    if mode not in ('add', 'wishlist'):
        raise _stale()
    choice = form.get('add_review')
    item_id = _target(db, existing, isbn, upc, media_type) if isbn or upc else None
    wished = item_id and lists.is_member(db, lists.WISHLIST, item_id)
    if not item_id or (existing and (mode == 'wishlist' or not wished)):
        if choice != 'check':  # A stale decision must not turn into an insert or duplicate.
            raise _stale()
        return None

    row = require_item_role(db, item_id, 'editor', include_deleted=True)
    restoring = row['deleted_at'] is not None
    library = libraries.item_library_id(db, item_id)
    now = int(time.time())

    def signature(expiry):
        data = json.dumps([expiry, library, dict(row), wished], sort_keys=True).encode()
        return hmac.digest(key, data, 'sha256').hex()

    if choice == 'check':
        expiry = now + 600
        return {'choice': f'{expiry}.{signature(expiry)}', 'title': row['title'],
                'restoring': restoring, 'to_owned': bool(row['owned']) or mode != 'wishlist',
                'upload': bool(getattr(form.get('cover'), 'size', 0))}
    if not isinstance(choice, str) or not choice.isascii() or len(choice) > 80:
        raise _stale()
    expiry, _, supplied = choice.partition('.')
    if not expiry.isdigit() or int(expiry) <= now or not hmac.compare_digest(signature(int(expiry)), supplied):
        raise _stale()
    return None


def receipt(db, item_id):
    """Read shared ownership together with the decision, before releasing the lock."""
    row = require_item_role(db, item_id, 'viewer')
    ownership = 'owned' if row['owned'] else 'wishlist' if lists.is_member(db, lists.WISHLIST, item_id) else 'neither'
    return {'manual_ownership': ownership, 'media_type': row['media_type'],
            'title': row['title'], 'authors': row['authors']}
