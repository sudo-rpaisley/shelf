"""Inputs shared by the catalogue writers. Resolve destinations under their lock."""

import re

from fastapi import HTTPException

from app import i18n
from app.config import STATUS_MEDIA_TYPES
from app.services import catalogue_security, isbn, item_write, libraries, upc
from app.services.item_write import ItemValueError


def editable_libraries(db, user):
    return [library for library in libraries.list_libraries(db)
            if libraries.has_library_role(db, user, library['id'], 'editor')]


def manual_destination(db, form):
    # Existing manual clients can restore in place. Add always targets one
    # library, even on an older page where the selector was not yet present.
    if 'library_id' not in form and 'add_review' not in form:
        return None
    raw = form.get('library_id', str(libraries.DEFAULT_LIBRARY_ID))
    if not re.fullmatch(r'[1-9][0-9]{0,18}', raw) or len(form.getlist('library_id')) > 1:
        raise ItemValueError(i18n.gettext('Choose a library'))
    library_id = int(raw)
    try:
        catalogue_security.require_add_library(db, library_id)
    except HTTPException:
        raise ItemValueError(i18n.gettext('You can no longer add items to this library. Choose another library.')) from None
    return library_id


def check_destination(db, item_id, library_id):
    if library_id is not None and libraries.item_library_id(db, item_id) != library_id:
        raise item_write.IdentifierUnavailable(i18n.gettext('This barcode is unavailable in the selected library.'))


def manual_fields(db, form, media_type):
    """Check even fields a duplicate or restoration would otherwise ignore."""
    fields = item_write.validate_item_fields(db, {
        'media_type': media_type, 'platform': form.get('platform'),
        'location_id': form.get('location_id'), 'reading_status': form.get('reading_status'),
    })
    if 'add_review' in form:
        if fields['platform'] and media_type not in ('video_game', 'digital_game'):
            raise ItemValueError(i18n.gettext('Unrecognised game platform — pick one and try again'))
        if fields['reading_status'] and media_type not in STATUS_MEDIA_TYPES:
            raise ItemValueError(i18n.gettext('This format does not support a status.'))
        if form.get('location_id') and not re.fullmatch(r'[1-9][0-9]{0,18}', form['location_id']):
            raise ItemValueError(i18n.gettext('Shelf location no longer exists'))
    return fields['platform'], fields['location_id']


def year(raw):
    raw = raw.strip()
    if not raw:
        return None
    if not re.fullmatch(r'[0-9]{1,4}', raw) or not int(raw):
        raise ItemValueError(i18n.gettext('Invalid publish year'))
    return int(raw)


def manual_codes(raw, *, reviewed):
    if not raw:
        return None, None
    if reviewed and not re.fullmatch(r'[0-9 -]+[Xx]?', raw):
        raise ItemValueError(i18n.gettext('Invalid barcode'))
    # Keep the Scan and Shelf Fill adapters for historical retail codes.
    # A reviewed draft accepts a complete retail barcode or a checked ISBN.
    if upc.detect_barcode_type(raw) == 'upc':
        if reviewed:
            valid, code = upc.canonical_retail_barcode(raw)
            if not valid or raw.endswith(('x', 'X')):
                raise ItemValueError(i18n.gettext('Invalid barcode'))
            return None, code
        return None, upc.normalize_upc(raw)
    pair = isbn.canonical_isbn_pair(raw)
    if not pair:
        raise ItemValueError(i18n.gettext('Invalid ISBN'))
    return pair[0], None
