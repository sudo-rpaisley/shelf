"""Read public product metadata for a draft. Never load scripts, images or players."""

import asyncio
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
import re
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from app.services import manual_cover, outbound

MAX_BYTES = 2 * 1024 * 1024
_SELECTORS = {'id', 'pid', 'product_id', 'variant', 'sku'}
_PRIVATE = re.compile(r'/(?:account|login|logout|signin|checkout|cart|oauth|api|download|orders?)(?:[;/]|$)', re.I)
_PROVIDERS = ('musicbrainz.org', 'discogs.com')


def product_url(value: str) -> str:
    """Allow product selectors, strip tracking and reject other query strings."""
    if not value or len(value) > 2048 or re.search(r'[\s\x00-\x1f\x7f\\]', value):
        raise ValueError
    url = urlsplit(value)
    host = url.hostname
    if (url.scheme != 'https' or not host or url.username is not None or url.port not in (None, 443)
            or not host.isascii() or not re.fullmatch(r'[a-z0-9.-]+', host) or host.endswith('.')
            or re.search(r'%(?![a-fA-F0-9]{2})', value)):
        raise ValueError
    path = unquote(url.path, errors='strict')
    if (_PRIVATE.search(path) or re.search(r'[\x00-\x1f\x7f\\?#%]', path)
            or any(part in ('.', '..') for part in path.split('/'))):
        raise ValueError
    selectors = {}
    for key, val in parse_qsl(url.query, keep_blank_values=True, max_num_fields=20):
        name = key.casefold()
        if name.startswith('utm_') or name in {'ref', 'fbclid', 'gclid'}:
            continue
        if (name not in _SELECTORS or name in selectors or not re.fullmatch(r'[\w.-]{1,128}', val)):
            raise ValueError
        selectors[name] = val
    if path in ('', '/') and not selectors:
        raise ValueError
    return urlunsplit(('https', host, url.path, urlencode(selectors), ''))


def provider_host(host):
    return any(host == base or host.endswith('.' + base) for base in _PROVIDERS)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.documents = []
        self.script = None

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == 'meta':
            prop = (data.get('property') or data.get('name') or '').casefold()
            if prop in ('og:title', 'og:type', 'music:musician') and data.get('content'):
                self.meta.setdefault(prop, data['content'])
        if tag == 'script' and (data.get('type') or '').split(';')[0].strip().casefold() == 'application/ld+json':
            self.script = []

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.script is not None:
            if len(self.documents) < 30:
                try:
                    self.documents.append(json.loads(''.join(self.script)))
                except (ValueError, RecursionError):
                    pass
            self.script = None


def _products(value, depth=0):
    if depth > 12:
        return
    if isinstance(value, list):
        for child in value[:100]:
            yield from _products(child, depth + 1)
    elif isinstance(value, dict):
        kinds = value.get('@type')
        for kind in kinds if isinstance(kinds, list) else [kinds]:
            if isinstance(kind, str) and kind.rsplit('/', 1)[-1] in ('Product', 'MusicAlbum', 'MusicRelease'):
                yield value
                break
        for key in ('@graph', 'mainEntity', 'hasVariant', 'hasVariants', 'itemListElement', 'item'):
            if key in value:
                yield from _products(value[key], depth + 1)


def _name(value):
    if isinstance(value, dict):
        value = value.get('name')
    return value.strip() if isinstance(value, str) else ''


def _names(value):
    if isinstance(value, list):
        return ', '.join(filter(None, map(_name, value[:20])))
    return _name(value)


def _formats(node):
    # Preserve every descriptor, including sizes such as 12" Vinyl. A
    # conflicting second format must not disappear from the comparison.
    for key in ('musicReleaseFormat', 'format'):
        value = node.get(key)
        for fmt in value if isinstance(value, list) else [value]:
            for name in ([_name(fmt), _name(fmt.get('@id'))] if isinstance(fmt, dict) else [_name(fmt)]):
                if name:
                    # Strip only known Schema.org enumeration prefixes. The
                    # proposal's plain-text check refuses other URLs as a whole.
                    yield re.sub(r'^https?://schema\.org/(?=[\w.-]+$)', '', name)


def _tracks(rows):
    if isinstance(rows, dict):
        rows = rows.get('itemListElement', [rows])
    for index, node in enumerate(rows[:200] if isinstance(rows, list) else [], 1):
        if not isinstance(node, dict):
            continue
        track = node.get('item', node)
        if not isinstance(track, dict) or not _name(track):
            continue
        duration = re.fullmatch(r'PT(?:(\d{1,3})H)?(?:(\d{1,3})M)?(?:(\d{1,3})S)?', _name(track.get('duration')))
        seconds = sum(int(n or 0) * factor for n, factor in zip(duration.groups(), (3600, 60, 1))) if duration else 0
        yield {'number': _name(node.get('position')) or str(index), 'title': _name(track), 'duration_ms': seconds * 1000}


def parse(text):
    page = _Page()
    try:
        page.feed(text)
        page.close()
    except AssertionError as error:  # HTMLParser raises on malformed declarations.
        raise ValueError from error
    results = []
    for node in _products(page.documents):
        if not _name(node):
            continue
        album = node.get('releaseOf') if isinstance(node.get('releaseOf'), dict) else {}
        date = _name(node.get('datePublished') or node.get('releaseDate') or album.get('datePublished'))
        if date and not re.match(r'[0-9]{4}(?:-|$)', date):
            try:
                date = parsedate_to_datetime(date).date().isoformat()
            except (ValueError, TypeError, OverflowError):
                date = ''
        results.append({
            'title': _name(node), 'artist_credit': _names(node.get('byArtist') or album.get('byArtist') or node.get('author')),
            'label': _names(node.get('recordLabel') or node.get('publisher') or node.get('brand')),
            'catalog_number': _name(node.get('catalogNumber') or node.get('catalogueNumber') or node.get('mpn')),
            'sku': _name(node.get('sku')), 'release_date': date, 'country': _name(node.get('countryOfOrigin')),
            'barcode': node.get('gtin13') or node.get('gtin12') or node.get('gtin'),
            'format_summary': ', '.join(_formats(node)),
            'tracks': list(_tracks(node.get('track') or album.get('track'))),
        })
        if len(results) == 10:
            break
    # A page-wide title must never be merged into one of several products.
    if not results and page.meta.get('og:title') and page.meta.get('og:type', '').lower() in (
            'product', 'og:product', 'music.album', 'music.song'):
        results.append({'title': page.meta['og:title'], 'artist_credit': page.meta.get('music:musician')})
    return results


async def preview(value):
    """Pin every hop independently, passing no cookies or credentials between shops."""
    async with asyncio.timeout(25):
        for _ in range(6):
            url = product_url(value)
            if provider_host(urlsplit(url).hostname):
                raise ValueError
            target = await manual_cover._public_target(url)
            if not target:
                raise ValueError
            host, address = target
            await outbound.acquire(host)
            async with httpx.AsyncClient(transport=manual_cover._PinnedIPTransport(address), trust_env=False,
                                         timeout=12, follow_redirects=False) as client:
                headers = {'Accept': 'text/html,application/xhtml+xml', 'Accept-Encoding': 'identity',
                           'User-Agent': 'Shelf/1.0 (catalogue metadata preview)'}
                async with client.stream('GET', url, headers=headers) as response:
                    if response.status_code in (301, 302, 303, 307, 308) and response.headers.get('location'):
                        value = urljoin(url, response.headers['location'])
                        continue
                    if (response.status_code != 200 or response.headers.get('content-type', '').split(';')[0].strip().lower()
                            not in ('text/html', 'application/xhtml+xml')
                            or response.headers.get('content-encoding', 'identity').lower() != 'identity'
                            or int(response.headers.get('content-length', '0')) > MAX_BYTES):
                        raise ValueError
                    data = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(data) + len(chunk) > MAX_BYTES:
                            raise ValueError
                        data.extend(chunk)
                    return host, await asyncio.to_thread(parse, data.decode('utf-8', errors='replace'))
    raise ValueError
