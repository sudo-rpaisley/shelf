"""Text-only evidence for Add. A result never grants permission to save a release."""

import html
import json
import re
from urllib.parse import unquote, urlsplit

import httpx

from app import i18n
from app.config import MUSIC_MEDIA_TYPES
from app.services import discogs, music_match, musicbrainz, outbound, shop_metadata, upc

_FORMATS = {'cassette': 'Cassette', 'cd': 'CD', 'vinyl': 'Vinyl'}
_UNSAFE = re.compile(r'//|www\.|(?:https?|data|javascript|mailto):|[<>\\\x00-\x1f\ud800-\udfff]', re.I)


class PreviewError(ValueError):
    pass


def _text(value, limit=500):
    if not isinstance(value, str) or len(value) > limit:
        return ''
    check = value
    for _ in range(4):
        if _UNSAFE.search(check):
            return ''
        decoded = html.unescape(unquote(check))
        if check == decoded:
            return ' '.join(value.split())
        check = decoded
    return ''


def _link(query):
    try:
        url = shop_metadata.product_url(query)
    except ValueError:
        raise PreviewError(i18n.gettext('Could not read this link. Use a public HTTPS product page or an exact release link.')) from None
    target = urlsplit(url)
    if not shop_metadata.provider_host(target.hostname):
        return 'shop', url
    if not target.query:
        if target.hostname in ('musicbrainz.org', 'www.musicbrainz.org'):
            match = re.fullmatch(r'/release/([a-f0-9-]{36})/?', target.path.lower())
            if match and music_match.valid_id(match[1]):
                return 'musicbrainz', match[1]
        if target.hostname in ('discogs.com', 'www.discogs.com'):
            match = re.fullmatch(r'/release/([1-9][0-9]{0,18})(?:-[^/]+)?/?', target.path)
            if match and int(match[1]) < 2**63:
                return 'discogs', int(match[1])
    raise PreviewError(i18n.gettext('Use an exact release link, not a release group, artist or master.'))


def _discogs_tracks(rows, depth=0):
    if depth > 8 or not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get('sub_tracks'):
            yield from _discogs_tracks(row['sub_tracks'], depth + 1)
        elif row.get('type_', 'track') == 'track':
            yield {'number': row.get('position'), 'title': row.get('title'),
                   'duration_ms': discogs._duration_ms(row.get('duration'))}


async def _discogs(client, token, release_id, query, artist, medium):
    if not token.strip():
        raise PreviewError(i18n.gettext('Configure a Discogs API token in Settings first.'))
    path = f'/releases/{release_id}' if release_id else '/database/search'
    params = {'type': 'release', 'release_title': query, 'per_page': '15', 'page': '1'}
    if artist:
        params['artist'] = artist
    if medium:
        params['format'] = medium
    response, body = await outbound.fetch_capped(
        client, discogs.DISCOGS_BASE + path, params=None if release_id else params,
        headers=discogs._headers(token), max_bytes=shop_metadata.MAX_BYTES, timeout=15, retries=0, follow_redirects=False,
    )
    if response.status_code in (401, 403):
        raise PreviewError(i18n.gettext('Discogs rejected the configured token.'))
    if response.status_code != 200 or not body:
        raise ValueError
    raw = json.loads(body)
    if token.strip() in json.dumps(raw, ensure_ascii=False):
        raise ValueError
    if release_id:
        # A master may share its number with an unrelated pressing. The
        # ordinary detail response, unlike search hits, has no type marker.
        if (type(raw.get('id')) is not int or raw['id'] != release_id or not _text(raw.get('title'))
                or raw.get('type', 'release') != 'release'
                or {'main_release', 'main_release_url', 'versions_url', 'most_recent_release'} & raw.keys()):
            raise ValueError
        row = discogs.normalise_release(raw)
        codes = {i['value'] for i in row['identifiers'] if i['identifier_type'] == 'barcode'}
        if len(codes) == 1:
            row['barcode'] = codes.pop()
        row['tracks'] = _discogs_tracks(raw.get('tracklist'))
        return [row]
    if not isinstance(raw.get('results'), list):
        raise ValueError
    return [discogs._search_summary(r) for r in raw['results'][:15]
            if r.get('type') == 'release' and type(r.get('id')) is int and _text(r.get('title'))]


def _formats(summary):
    names = re.sub(r'format\b', '', summary.casefold())
    return {key for key, pattern in (
        ('cassette', r'\b(?:cassette|audiocassette|compactcassette)\b'),
        ('vinyl', r'\b(?:vinyl|lp)\b|\b(?:7|10|12)\s*["″]'), ('cd', r'\b(?:cd|cd-r|compact disc|compactdisc)\b'),
        ('digital_music', r'\b(?:digital|digitalmedia|digitaldownload|download|file|mp3|flac)\b'),
        ('music_other', r'\b(?:dvd|blu-?ray|8-track|eighttrack|minidisc|sacd|digitalaudiotape|laserdisc)\b'),
    ) if re.search(pattern, names)}


def _tracks(row):
    tracks = row.get('tracks')
    if tracks is None:
        tracks = (track for medium in row.get('media', []) for track in medium['tracks'])
    for index, track in enumerate(tracks, 1):
        if index > 500:
            raise ValueError
        title = _text(track.get('title'))
        if not title:
            continue
        ms = track.get('duration_ms')
        duration = f'{ms // 60000}:{ms // 1000 % 60:02d}' if type(ms) is int and 0 < ms < 2**31 else ''
        yield _text(track.get('number'), 32) or str(index), title, duration


def _proposal(row, provider, media_type, search):
    title = _text(row.get('title'))
    if not title:
        raise ValueError
    link = ''
    if provider == 'musicbrainz':
        rid = row['musicbrainz_release_id'].lower()
        if not music_match.valid_id(rid) or rid == str(row.get('musicbrainz_release_group_id')).lower():
            raise ValueError
        link = 'https://musicbrainz.org/release/' + rid
    elif provider == 'discogs':
        rid = row['discogs_release_id']
        if type(rid) is not int or not 0 < rid < 2**63:
            raise ValueError
        link = f'https://www.discogs.com/release/{rid}'
    date = _text(row.get('release_date'))
    summary = _text(row.get('format_summary'))
    if row.get('format_summary') and not summary:
        raise ValueError
    formats = _formats(summary)
    code = _text(row.get('barcode'), 40)
    barcode = upc.canonical_retail_barcode(code)[1] if re.fullmatch(r'[0-9 -]+', code) else None
    return dict(title=title, authors=_text(row.get('artist_credit')), publisher=_text(row.get('label')),
                year=date[:4] if re.match(r'[1-9][0-9]{3}(?:-|$)', date) else '', date=date,
                country=_text(row.get('country')), catalog=_text(row.get('catalog_number')), sku=_text(row.get('sku')),
                barcode=barcode, summary=summary, unknown=not formats, compatible=not formats or formats == {media_type},
                link=link, tracks=[] if search else list(_tracks(row)))


def resolve(source, query, artist, media_type):
    """Resolve a title search or an exact link before accessing any credentials."""
    if media_type not in MUSIC_MEDIA_TYPES or not query:
        raise ValueError
    if source == 'link':
        if artist:
            raise ValueError
        return _link(query)
    if (source not in ('musicbrainz', 'discogs') or not _text(query, 200)
            or (artist and not _text(artist, 200))):
        raise ValueError
    return source, None


async def preview(source, release_id, query, artist, media_type, token):
    """Search by title, or read exactly the link the editor selected."""
    search = release_id is None
    medium = _FORMATS.get(media_type)
    if source == 'shop':
        label, rows = await shop_metadata.preview(release_id)
    else:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            if source == 'discogs':
                label = 'Discogs'
                rows = await _discogs(client, token, release_id, query, artist, medium)
            else:
                label = 'MusicBrainz'
                if search:
                    result = await musicbrainz.search_releases(query, client, artist=artist, medium_format=medium, preview=True,
                                                              max_bytes=music_match.MAX_RESPONSE)
                    rows = result.payload
                else:
                    result = await musicbrainz.lookup_release(release_id, client, max_bytes=music_match.MAX_RESPONSE, preview=True)
                    rows = [result.payload]
                if result.outcome == 'rate_limited':
                    raise PreviewError(i18n.gettext('MusicBrainz is rate-limiting requests. Try again shortly.'))
                if result.outcome == 'no_match' and not search:
                    raise PreviewError(i18n.gettext('MusicBrainz returned invalid release details.'))
                if not result.found or not isinstance(rows, list):
                    raise ValueError
                if not search and rows[0]['musicbrainz_release_id'].lower() != release_id:
                    raise ValueError
    proposals = [_proposal(row, source, media_type, search) for row in rows[:15]]
    if not proposals:
        raise PreviewError(i18n.gettext('No music details found. Try another search or enter the details by hand.'))
    return dict(proposals=proposals, provider=label, search=search)
