"""Read-only Add previews through the editor route, using local HTTP and DNS answers."""

import ipaddress
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import features
from app.database import get_db, set_setting
from app.services import libraries, manual_cover, music_match, shop_metadata
from tests.test_add_matches import snapshot
from tests.test_features_gate import off


ROUTE = '/api/music/preview'
RID = 'c0de0000-0000-4000-8000-000000000c01'
MB = 'https://musicbrainz.org/release/'
DC = 'https://www.discogs.com/release/1864-Blue'
SHOP = 'https://records.example.test/product/blue'
TOKEN = 'fixture-discogs-read-only'
EAN = '5050505050531'


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def html_page(*chunks, **headers):
    return httpx.Response(200, headers={'content-type': 'text/html; charset=utf-8', **headers}, stream=Stream(chunks))


def product(**data):
    # Encode for an HTML script element. The JSON decoder still yields the
    # literal field contents for projection and plain-text validation.
    payload = json.dumps(data).replace('<', r'\u003c')
    return ('<script type="application/ld+json">' + payload + '</script>').encode()


@pytest.fixture(autouse=True)
def local(monkeypatch):
    dns = AsyncMock(return_value=[ipaddress.ip_address('93.184.216.34')])
    replies, calls = [], []

    async def respond(self, request):
        calls.append(request)
        assert replies, 'Unexpected request'
        result = replies.pop(0)
        if callable(result):
            result = result()
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)

    monkeypatch.setattr(manual_cover, '_resolve_addresses', dns)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', respond)
    yield SimpleNamespace(dns=dns, calls=calls, replies=replies)
    assert not replies


@pytest.fixture
def tape():
    data = json.loads((Path(__file__).parent / 'fixtures' / f'musicbrainz_release_{RID}.json').read_bytes())
    data['media'][0]['format'] = 'Cassette'
    data['media'][0]['tracks'][0]['number'] = 'B2'
    data.pop('barcode')
    return data


@pytest.fixture
def configured(db):
    set_setting(db, 'discogs_token', TOKEN)
    db.commit()


def read(client, query, source='link', **data):
    response = client.post(ROUTE, data={'source': source, 'query': query, 'media_type': 'cassette', **data})
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert 'data-music-response' in response.text and TOKEN not in response.text
    assert '<img' not in response.text and '<script' not in response.text and '<form' not in response.text
    return response.text


def catalogue(db):
    music = ('music_releases', 'music_media', 'music_tracks', 'music_identifiers', 'library_items')
    return {**snapshot(db), **{key: [tuple(r) for r in db.execute('SELECT * FROM ' + key)] for key in music}}


def test_music_preview_needs_editor(viewer_client, local):
    assert viewer_client.post(ROUTE, data={'source': 'link', 'media_type': 'cassette', 'query': SHOP}).status_code == 403
    assert not local.calls and not local.dns.called


def test_music_preview_obeys_feature_gate(admin_client, local):
    assert 'id="add-music-preview"' in admin_client.get('/add').text
    off('music')
    assert 'id="add-music-preview"' not in admin_client.get('/add').text
    assert admin_client.post(ROUTE, data={'source': 'link', 'media_type': 'cassette', 'query': SHOP}).status_code == 403
    assert not local.calls and not local.dns.called


@pytest.mark.parametrize('change', ['editor', 'account', 'archived', 'feature', 'token'])
def test_music_preview_rechecks_after_lookup(change, editor_client, editor_user, db, local, configured):
    def revoke():
        with get_db() as conn:
            if change == 'editor':
                libraries.set_membership(conn, 1, editor_user['id'], 'viewer')
            elif change == 'account':
                conn.execute('UPDATE users SET token_version=token_version+1 WHERE id=?', (editor_user['id'],))
            elif change == 'archived':
                conn.execute('UPDATE libraries SET is_archived=1 WHERE id=1')
            elif change == 'feature':
                features.set_feature_enabled(conn, 'music', False)
            else:
                set_setting(conn, 'discogs_token', 'another-fixture')
        return {'id': 1864, 'title': 'Withheld'}

    before = catalogue(db)
    local.replies.append(revoke)
    response = editor_client.post(ROUTE, data={'source': 'link', 'media_type': 'cassette', 'query': DC})
    assert response.status_code == 403 and 'Withheld' not in response.text
    assert len(local.calls) == 1 and catalogue(db) == before


def test_music_preview_cassette_title_then_exact_lookup_is_read_only(editor_client, local, tape, db, configured):
    before = catalogue(db)
    local.replies.extend([{'releases': [tape, dict(tape, id=RID[:-1]+'2', country='GB')]}, tape])
    choices = read(editor_client, 'Orchard "Hours"', 'musicbrainz', artist='The Quiet Ferrymen')
    assert len(local.calls) == 1 and choices.count('data-check-release=') == 2
    assert 'US' in choices and 'GB' in choices and 'Lantern Song' not in choices and 'data-use-music' not in choices
    assert local.calls[0].url.params['query'] == 'release:"Orchard \\"Hours\\"" AND artist:"The Quiet Ferrymen" AND format:"Cassette"'
    assert 'barcode' not in str(local.calls[0].url)
    details = read(editor_client, MB + RID.upper() + '/?utm_source=test')
    assert local.calls[1].url.path == '/ws/2/release/' + RID
    assert all('authorization' not in r.headers and r.url.host == 'musicbrainz.org' for r in local.calls)
    assert 'B2 · Lantern Song · 3:21' in details and 'TMS 303' in details and '1999-03-08' in details
    assert f'href="{MB}{RID}"' in details and 'data-copy-field="isbn"' not in details
    assert details.count('data-copy-field=') == 4 and 'data-use-music' in details
    assert catalogue(db) == before and not local.dns.called


@pytest.mark.parametrize('fmt,media,accepted', [
    ('CD', 'cassette', False), ('Cassette', 'cd', False), ('Cassette', 'cassette', True),
    ('12" Vinyl', 'vinyl', True), ('Digital Media', 'cassette', False), ('CD', 'cd', True),
    ('Digital Media', 'digital_music', True), ('MiniDisc', 'music_other', True),
    ('Cassette, CD', 'cassette', False), ('Vinyl', 'music_other', False), (None, 'cassette', True),
])
def test_music_preview_format_evidence(editor_client, local, tape, fmt, media, accepted):
    tape['media'][0]['format'] = fmt
    local.replies.append(tape)
    body = read(editor_client, MB + RID, media_type=media)
    assert ('data-use-music' in body) == accepted
    assert ('does not match your selected format' in body) != accepted
    assert ('Format unconfirmed' in body) == (fmt is None)


@pytest.mark.parametrize('case', ['id', 'group', 'title', 'not_json', 'size', 'offline', 'rate_limit', 'unavailable'])
def test_music_preview_refuses_unverified_musicbrainz_answers(editor_client, local, tape, case):
    local.replies.append({
        'id': dict(tape, id=RID[:-1]+'2'), 'group': {**tape, 'release-group': {'id': RID}},
        'title': dict(tape, title=None), 'not_json': httpx.Response(200, content=b'{'),
        'size': httpx.Response(200, content=json.dumps(tape).encode() + b' ' * music_match.MAX_RESPONSE),
        'offline': httpx.ConnectError('offline'), 'rate_limit': httpx.Response(429), 'unavailable': httpx.Response(503),
    }[case])
    result = read(editor_client, MB + RID)
    assert len(local.calls) == 1 and 'data-use-music' not in result and 'role="alert"' in result
    assert 'public HTTPS' not in result and 'Lantern Song' not in result
    if case == 'rate_limit':
        assert 'rate-limiting' in result


@pytest.mark.parametrize('source', ['musicbrainz', 'discogs'])
@pytest.mark.parametrize('empty', [True, False])
def test_music_preview_empty_or_unreadable_search(editor_client, local, source, empty, configured):
    key = 'releases' if source == 'musicbrainz' else 'results'
    local.replies.append({key: [] if empty else 'malformed'})
    result = read(editor_client, 'Orchard', source)
    assert ('No music details found' if empty else 'Could not load results.') in result
    assert 'data-check-release' not in result and len(local.calls) == 1


@pytest.mark.parametrize('source,query', [('link', DC), ('discogs', 'No barcode')])
def test_music_preview_discogs_requires_configuration(editor_client, local, source, query):
    assert 'Configure a Discogs API token' in read(editor_client, query, source)
    assert not local.calls and not local.dns.called


def test_music_preview_discogs_separate_search_and_pressing_with_subtracks(editor_client, local, configured, db):
    before = catalogue(db)
    local.replies.extend([{'results': [
        {'id': 91, 'type': 'master', 'title': 'Wrong record'},
        {'id': 1864, 'type': 'release', 'title': 'Night Train', 'format': ['Cassette'], 'year': '1995'},
    ]}, {'id': 1864, 'title': 'Night Train', 'artists': [{'name': 'Jon (2)'}], 'formats': [{'name': 'Cassette'}],
         'labels': [{'name': 'Signal', 'catno': 'SG-93'}], 'identifiers': [{'type': 'Barcode', 'value': EAN}],
         'notes': 'Unselected text', 'images': [{'uri': 'https://image.invalid/test.jpg'}],
         'tracklist': [{'type_': 'heading', 'title': 'Heading'}, {'type_': 'index', 'sub_tracks': [
             {'title': 'Whistle', 'position': 'B1', 'duration': '2:34'}, {'title': 'Arrival', 'position': 'B2'}]}]}])
    choice = read(editor_client, 'Night Train', 'discogs', artist='Jon')
    assert choice.count('data-check-release=') == 1 and 'Wrong record' not in choice and 'data-use-music' not in choice
    search, = local.calls
    assert search.url.path == '/database/search' and search.url.params['format'] == 'Cassette'
    assert search.url.params['release_title'] == 'Night Train' and search.url.params['artist'] == 'Jon'
    review = read(editor_client, DC)
    assert len(local.calls) == 2 and local.calls[1].url.path == '/releases/1864'
    for call in local.calls:
        assert call.url.host == 'api.discogs.com' and call.headers['authorization'] == 'Discogs token=' + TOKEN
        assert TOKEN not in str(call.url)
    assert all(value in review for value in ['Night Train', 'Jon', 'SG-93', 'B1 · Whistle · 2:34', 'B2 · Arrival', EAN])
    assert not any(value in review for value in ['Heading', 'Unselected text', 'image.invalid', 'MusicBrainz'])
    assert catalogue(db) == before and not local.dns.called


@pytest.mark.parametrize('case', ['different', 'master', 'denied', 'redirect', 'busy', 'echo'])
def test_music_preview_discogs_refusal_stops_after_one_request(editor_client, local, configured, case):
    local.replies.append({
        'different': {'id': 1865, 'title': 'Wrong'}, 'master': {'id': 1864, 'type': 'master', 'title': 'Wrong'},
        'denied': httpx.Response(401), 'redirect': httpx.Response(302, headers={'Location': SHOP}),
        'busy': httpx.Response(429), 'echo': {'id': 1864, 'title': 'Echo: ' + TOKEN},
    }[case])
    result = read(editor_client, DC)
    assert 'role="alert"' in result and 'data-use-music' not in result and 'Wrong' not in result
    assert len(local.calls) == 1 and not local.dns.called
    if case == 'denied':
        assert 'rejected the configured token' in result


@pytest.mark.parametrize('case', ['source', 'format', 'artist', 'title', 'pasted', 'extra', 'duplicate'])
def test_music_preview_rejects_inconsistent_input(editor_client, local, case):
    if case in ('extra', 'duplicate'):
        suffix = 'token=untrusted' if case == 'extra' else 'query=second'
        response = editor_client.post(ROUTE, content='source=musicbrainz&media_type=cassette&query=first&' + suffix,
                                      headers={'Content-Type': 'application/x-www-form-urlencoded'})
        assert response.status_code == 400
    else:
        data = {'source': {'query': 'test', 'source': 'anything'}, 'format': {'query': SHOP, 'media_type': 'book'},
                'artist': {'query': SHOP, 'artist': 'test'}, 'title': {'query': 'x' * 201, 'source': 'discogs'},
                'pasted': {'query': SHOP + '?token=private', 'source': 'musicbrainz'}}[case]
        assert 'role="alert"' in read(editor_client, **data)
    assert not local.calls and not local.dns.called


@pytest.mark.parametrize('url', [
    'http://records.example.test/album', 'https://user:private@shop.test/album', 'https://shop.test:8443/album',
    SHOP + '?token=private', SHOP + '?sku=A&SKU=B', SHOP + '?X-Amz-Signature=private', SHOP + '/%61ccount',
    SHOP + '/login', SHOP + '/download/track', SHOP + '/%2E%2e/cart', SHOP + '/%xx', SHOP + '/%5Cprivate',
    'https://shop.test/', 'https://shop.test', 'https://shop.test/a\nb', 'https://shop.test/' + 'a'*2048,
    MB + 'wrong', MB + RID + '?id=2', 'https://musicbrainz.org/release-group/' + RID,
    'https://musicbrainz.org/artist/' + RID, 'https://discogs.com/master/123', 'https://discogs.com/release/0',
    'https://api.discogs.com/releases/123', 'https://discogs.com/release/9999999999999999999',
], ids=['http', 'credentials', 'port', 'token', 'duplicate', 'signed', 'account', 'login', 'download', 'cart',
        'bad_encoding', 'backslash', 'slash', 'host', 'newline', 'length', 'bad_mbid', 'mb_selector', 'group',
        'artist', 'master', 'zero', 'api', 'overflow'])
def test_music_preview_rejects_unsafe_or_incomplete_links_before_dns(editor_client, local, configured, url):
    result = read(editor_client, url)
    assert 'role="alert"' in result and 'private' not in result and 'data-use-music' not in result
    assert not local.dns.called and not local.calls


@pytest.mark.parametrize('addresses', [[], ['127.0.0.1'], ['::1'], ['169.254.169.254'], ['93.184.216.34', '10.0.0.1']])
def test_music_preview_private_or_mixed_dns_stops_before_connect(editor_client, local, addresses):
    local.dns.return_value = [ipaddress.ip_address(address) for address in addresses]
    assert 'role="alert"' in read(editor_client, SHOP)
    local.dns.assert_awaited_once_with('records.example.test', 443)
    assert not local.calls


def test_music_preview_shop_variants_are_separate_inert_and_unbound(editor_client, local, configured, db):
    before = catalogue(db)
    variants = {'@type': 'ProductGroup', 'hasVariant': [
        {'@type': 'Product', 'name': 'Tape & Reel', 'mpn': 'RED-1', 'sku': 'RED', 'gtin13': EAN,
         'brand': {'name': 'First'}, 'musicReleaseFormat': 'https://schema.org/CassetteFormat',
         'image': 'https://private.test/cover', 'description': 'Never copy notes',
         'byArtist': [{'name': 'A'}, {'name': 'B'}], 'datePublished': '29 Apr 2016 00:00:00 GMT',
         'track': {'itemListElement': [{'position': 'A1', 'item': {'name': 'First Song', 'duration': 'PT2M3S'}}]}},
        {'@type': 'MusicRelease', 'name': 'Tape & Reel', 'catalogNumber': 'BLUE-2', 'gtin12': 'BAD',
         'musicReleaseFormat': {'@id': 'https://schema.org/CDFormat'}, 'brand': 'Second',
         'releaseOf': {'byArtist': {'name': 'C'}, 'track': [{'name': 'Second Song'}]}},
    ]}
    page = product(**{'@graph': [variants]})
    extra = (b'<meta property="og:title" content="Ignore"><meta property="og:type" content="product">'
             b'<script>runRemote()</script><iframe src="/ignored"></iframe><script type="application/ld+json">{</script>')
    local.replies.append(html_page(extra, page))
    result = read(editor_client, SHOP + '?variant=red&utm_source=campaign#photo')
    first, second = result.split('<article')[1:]
    assert 'records.example.test' in result and result.count('Tape &amp; Reel') >= 2
    assert all(text in first for text in ('RED-1', 'A, B', '2016-04-29', EAN, 'A1 · First Song · 2:03', 'data-use-music'))
    assert 'Second' not in first and 'BLUE-2' not in first
    assert 'BLUE-2' in second and 'Second Song' in second and 'does not match' in second
    assert 'First' not in second and 'RED-1' not in second and EAN not in second and 'data-use-music' not in second
    assert not any(x in result for x in ('Ignore', 'Never copy notes', 'private.test', 'runRemote', 'iframe', 'href='))
    call, = local.calls
    assert call.url.host == '93.184.216.34' and call.url.query == b'variant=red'
    assert call.headers['host'] == call.extensions['sni_hostname'] == 'records.example.test'
    assert 'authorization' not in call.headers and 'cookie' not in call.headers and catalogue(db) == before


@pytest.mark.parametrize('field', ['https://art.test/front.jpg?token=private', '%68ttps%3A%2F%2Fart.test/private',
                                   '<script>private()</script>', 'javascript:private', '//art.test/private', '\ud800private'])
def test_music_preview_shop_drops_urls_markup_and_invalid_text(editor_client, local, field):
    local.replies.append(html_page(product(**{'@type': 'MusicAlbum', 'name': 'Album', 'byArtist': field,
                                           'brand': field, 'track': [{'name': field}], 'sku': field})))
    result = read(editor_client, SHOP)
    assert 'private' not in result and result.count('data-copy-field=') == 1 and 'Album' in result


def test_music_preview_literal_script_end_truncates_document(editor_client, local):
    field = '<script>private()</script>'
    data = {'@type': 'MusicAlbum', 'name': 'Album', 'byArtist': field,
            'brand': field, 'track': [{'name': field}], 'sku': field}
    local.replies.append(html_page(('<script type="application/ld+json">' + json.dumps(data) + '</script>').encode()))
    result = read(editor_client, SHOP)
    assert 'No music details found' in result and 'private' not in result and 'data-copy-field' not in result


@pytest.mark.parametrize('case', ['unsupported', 'incomplete', 'challenge', 'no_product'])
def test_music_preview_no_fabricated_product_from_unreadable_page(editor_client, local, case):
    page = {'unsupported': b'<meta property="og:title" content="Sign in"><meta property="og:type" content="website">',
            'incomplete': product(**{'@type': 'MusicRelease', 'gtin13': EAN}),
            'challenge': b'<script src="/challenge.js"></script>', 'no_product': b'<title>Catalogue</title>'}[case]
    local.replies.append(html_page(page))
    result = read(editor_client, SHOP)
    assert 'No music details found' in result and 'data-use-music' not in result and len(local.calls) == 1


@pytest.mark.parametrize('case', ['public', 'private', 'loop', 'provider', 'credentials'])
def test_music_preview_redirects_repin_without_forwarding_credentials(editor_client, local, case):
    target = {'public': 'https://shop.test/catalogue', 'private': 'https://shop.test/catalogue', 'loop': '/again',
              'provider': DC, 'credentials': '/catalogue?token=private'}[case]
    count = 6 if case == 'loop' else 1
    for _ in range(count):
        local.replies.append(httpx.Response(302, headers={'location': target, 'set-cookie': 'session=private; Path=/'}))
    if case in ('public', 'private'):
        second = '93.184.216.35' if case == 'public' else '192.168.0.1'
        local.dns.side_effect = [local.dns.return_value, [ipaddress.ip_address(second)]]
    if case == 'public':
        local.replies.append(html_page(b'<meta property="og:title" content="Night &amp; Day"><meta property="og:type" content="music.album">'))
    result = read(editor_client, SHOP)
    assert ('data-use-music' in result) == (case == 'public')
    assert len(local.calls) == count + int(case == 'public')
    assert local.dns.await_count == count + int(case in ('public', 'private'))
    if case == 'public':
        assert 'Night &amp; Day' in result and 'Format unconfirmed' in result and 'shop.test' in result
        assert 'MusicBrainz' not in result and 'Discogs' not in result
        assert local.calls[-1].url.host == second and local.calls[-1].extensions['sni_hostname'] == 'shop.test'
        assert not any('cookie' in r.headers or 'authorization' in r.headers for r in local.calls)


@pytest.mark.parametrize('case', ['boundary', 'streamed', 'declared', 'compressed', 'audio', 'offline'])
def test_music_preview_shop_stream_bounds(editor_client, local, case):
    data = product(**{'@type': 'Product', 'name': 'Boundary'})
    padding = b' ' * (shop_metadata.MAX_BYTES - len(data))
    headers = {'declared': {'content-length': str(shop_metadata.MAX_BYTES + 1)}, 'compressed': {'content-encoding': 'gzip'},
               'audio': {'content-type': 'audio/mpeg'}}.get(case, {})
    chunks = [data, padding] + ([b'X', b'must not read'] if case == 'streamed' else [])
    response = html_page(*chunks, **headers)
    stream = response.stream
    local.replies.append(httpx.ReadTimeout('timeout') if case == 'offline' else response)
    result = read(editor_client, SHOP)
    assert ('data-use-music' in result) == (case == 'boundary') and len(local.calls) == 1
    if case != 'offline':
        assert stream.closed and stream.read == {'boundary': 2, 'streamed': 3}.get(case, 0)


@pytest.mark.parametrize('case', ['vinyl', 'mixed', 'size', 'alias', 'descriptor', 'separate', 'schema'])
def test_music_preview_shop_conflicting_carrier(editor_client, local, case):
    evidence = {
        'vinyl': {'format': '12" Vinyl'},
        'mixed': {'musicReleaseFormat': ['Cassette', '12" Vinyl']},
        'size': {'format': '7″'},
        'alias': {'musicReleaseFormat': 'Cassette', 'format': '10" Vinyl'},
        'descriptor': {'format': 'Cassette / Vinyl (Limited Edition)'},
        'separate': {'format': {'name': 'Cassette', '@id': 'https://schema.org/VinylFormat'}},
        'schema': {'musicReleaseFormat': ['https://schema.org/CassetteFormat', 'https://schema.org/CDFormat']},
    }[case]
    local.replies.append(html_page(product(**{'@type': 'Product', 'name': 'Mixed', **evidence})))
    body = read(editor_client, SHOP)
    assert 'does not match your selected format' in body and 'data-use-music' not in body


@pytest.mark.parametrize('case', ['master', 'versions', 'group', 'releases'])
def test_music_preview_non_release_shape_even_when_id_matches(editor_client, local, configured, case):
    source, payload = {
        'master': (DC, {'id': 1864, 'main_release': 1865, 'versions_url': 'https://api.discogs.com/masters/1864/versions'}),
        'versions': (DC, {'id': 1864, 'versions_url': 'https://api.discogs.com/masters/1864/versions'}),
        'group': (MB + RID, {'id': RID, 'primary-type': 'Album', 'releases': [{'id': RID[:-1] + '5'}]}),
        'releases': (MB + RID, {'id': RID, 'releases': []}),
    }[case]
    local.replies.append(dict(payload, title='Not a pressing'))
    body = read(editor_client, source)
    assert 'role="alert"' in body and 'Not a pressing' not in body and 'data-use-music' not in body
    assert len(local.calls) == 1
