"""MusicBrainz and Cover Art Archive integration for Shelf music releases.

MusicBrainz is the canonical identity source for music in Shelf.  A Shelf
``items`` row is the owned copy; ``music_releases`` stores the exact
MusicBrainz Release and its Release Group.  That distinction is intentional:
several owned formats/pressings can point at the same release group while
retaining their own barcode, label, catalogue number, media and track list.

All public requests use ``app.services.outbound``.  MusicBrainz requires a
meaningful User-Agent and no more than one request per second for ordinary
clients; the identifying header lives here and the host interval lives in
``app.config.HOST_RATE_LIMITS``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any
from urllib.parse import quote

import httpx

from app.services import outbound, provider_result

logger = logging.getLogger(__name__)

# Like the barcode lookup, the isolated browser server uses a local fixture.
MUSICBRAINZ_BASE = os.environ.get("SHELF_MUSICBRAINZ_URL") or "https://musicbrainz.org/ws/2"
COVER_ART_BASE = "https://coverartarchive.org"
_ARCHIVE_INDEX_LIMIT = 2 * 1024 * 1024
USER_AGENT = "Shelf/1.0 (https://github.com/sudo-rpaisley/shelf)"

# A release lookup with recordings returns the hierarchy Shelf persists:
# release -> media -> tracks.  release-groups supplies the work-level identity
# used to link alternate formats; labels supplies label/catalogue data.
_RELEASE_INCLUDES = "artist-credits+labels+recordings+release-groups"


def _headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


def _artist_credit(value: Any) -> str | None:
    """Flatten MusicBrainz artist-credit while preserving join phrases."""
    if not isinstance(value, list):
        return None
    parts: list[str] = []
    for credit in value:
        if not isinstance(credit, dict):
            continue
        name = credit.get("name")
        if not name and isinstance(credit.get("artist"), dict):
            name = credit["artist"].get("name")
        if name:
            parts.append(str(name))
        join = credit.get("joinphrase")
        if join:
            parts.append(str(join))
    text = "".join(parts).strip()
    return text or None


def _first_label(release: dict) -> tuple[str | None, str | None]:
    label_info = release.get("label-info") or []
    for entry in label_info:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label") or {}
        name = label.get("name") if isinstance(label, dict) else None
        catno = entry.get("catalog-number")
        if name or catno:
            return (str(name) if name else None, str(catno) if catno else None)
    return None, None


def _release_group(release: dict) -> tuple[str | None, str | None, str | None]:
    group = release.get("release-group") or {}
    if not isinstance(group, dict):
        return None, None, None
    secondary = group.get("secondary-types") or []
    release_type = group.get("primary-type")
    if secondary:
        suffix = ", ".join(str(v) for v in secondary if v)
        if suffix:
            release_type = f"{release_type} · {suffix}" if release_type else suffix
    return group.get("id"), release_type, group.get("first-release-date")


def _normalise_medium(medium: dict, fallback_position: int) -> dict:
    tracks: list[dict] = []
    for index, track in enumerate(medium.get("tracks") or [], start=1):
        if not isinstance(track, dict):
            continue
        recording = track.get("recording") or {}
        tracks.append({
            "position": index,
            # Number is deliberately text: vinyl uses A1/B2 and multi-disc
            # releases can use provider-specific strings rather than integers.
            "number": str(track.get("number") or index),
            "title": track.get("title") or recording.get("title") or "Untitled",
            "artist_credit": _artist_credit(track.get("artist-credit"))
                or _artist_credit(recording.get("artist-credit")),
            "duration_ms": track.get("length") or recording.get("length"),
            "musicbrainz_recording_id": recording.get("id"),
        })
    return {
        "position": medium.get("position") or fallback_position,
        "format": medium.get("format"),
        "title": medium.get("title"),
        "track_count": medium.get("track-count") or len(tracks),
        "tracks": tracks,
    }


def normalise_release(release: dict) -> dict:
    """Convert a MusicBrainz release payload into Shelf's music shape."""
    label, catalog_number = _first_label(release)
    group_id, release_type, first_release_date = _release_group(release)
    media = [
        _normalise_medium(medium, index)
        for index, medium in enumerate(release.get("media") or [], start=1)
        if isinstance(medium, dict)
    ]
    format_names = [m.get("format") for m in media if m.get("format")]
    return {
        "title": release.get("title") or "Untitled",
        "artist_credit": _artist_credit(release.get("artist-credit")),
        "musicbrainz_release_id": release.get("id"),
        "musicbrainz_release_group_id": group_id,
        "release_type": release_type,
        "release_status": release.get("status"),
        "release_date": release.get("date"),
        "first_release_date": first_release_date,
        "country": release.get("country"),
        "label": label,
        "catalog_number": catalog_number,
        "barcode": release.get("barcode"),
        "packaging": release.get("packaging"),
        "media_count": len(media),
        "format_summary": ", ".join(dict.fromkeys(format_names)) if format_names else None,
        "media": media,
        "source": "musicbrainz",
    }


def _search_summary(release: dict) -> dict:
    """Compact release data for the human release picker."""
    normalised = normalise_release(release)
    return {
        key: normalised.get(key)
        for key in (
            "title", "artist_credit", "musicbrainz_release_id",
            "musicbrainz_release_group_id", "release_type", "release_status",
            "release_date", "country", "label", "catalog_number", "barcode",
            "packaging", "media_count", "format_summary",
        )
    }


async def _request_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    provider: str = "musicbrainz",
    max_bytes: int | None = None,
    preview: bool = False,
) -> provider_result.ProviderResult:
    options = dict(params=params, headers=_headers(), timeout=15)
    if preview or max_bytes is not None:
        options['retries'] = 0  # Interactive reviews retry only on explicit submission.
    try:
        if max_bytes is None:
            resp = await outbound.fetch(client, "GET", url, **options)
        else:
            resp, body = await outbound.fetch_capped(client, url, max_bytes=max_bytes, **options)
            if body is None:
                return provider_result.transport_failed(provider)
    except (httpx.ConnectError, httpx.TimeoutException):
        return provider_result.transport_failed(provider)
    except Exception:
        logger.debug("%s request failed", provider, exc_info=True)
        return provider_result.transport_failed(provider)

    classified = provider_result.classify_response(provider, resp)
    if classified is not None:
        # MusicBrainz uses 503 for service-wide/IP throttling rather than 429.
        # provider_result deliberately treats 503 as transport/service failure,
        # not quota; preserve that vocabulary here.
        if resp.status_code == 503:
            return provider_result.transport_failed(provider)
        return classified
    try:
        payload = resp.json() if max_bytes is None else json.loads(body)
        return provider_result.found(provider, payload, status=resp.status_code)
    except (ValueError, RecursionError):
        return provider_result.transport_failed(provider)


async def search_releases(
    query: str,
    client: httpx.AsyncClient,
    *,
    artist: str | None = None,
    barcode: str | None = None,
    catalog_number: str | None = None,
    limit: int = 15,
    max_bytes: int | None = None,
    medium_format: str | None = None,
    preview: bool = False,
) -> provider_result.ProviderResult:
    """Search exact MusicBrainz *releases*, not release groups.

    ``query`` is a human album/release title.  Barcode and catalogue-number
    searches use MusicBrainz's dedicated indexed fields, which is important
    for distinguishing pressings whose visible titles are identical.
    """
    if preview:
        query = query.replace('\\', '\\\\').replace('"', '\\"')
        artist = (artist or '').replace('\\', '\\\\').replace('"', '\\"')
    clauses: list[str] = []
    if barcode:
        clauses.append(f'barcode:"{barcode.strip()}"')
    if catalog_number:
        clauses.append(f'catno:"{catalog_number.strip()}"')
    if query and query.strip():
        clauses.append(f'release:"{query.strip()}"')
    if artist and artist.strip():
        clauses.append(f'artist:"{artist.strip()}"')
    if not clauses:
        return provider_result.no_match("musicbrainz")
    if medium_format:
        clauses.append(f'format:"{medium_format}"')

    result = await _request_json(
        client,
        f"{MUSICBRAINZ_BASE}/release/",
        max_bytes=max_bytes,
        preview=preview,
        params={
            "query": " AND ".join(clauses),
            "fmt": "json",
            "limit": str(max(1, min(limit, 100))),
        },
    )
    if not result.found:
        return result
    if not isinstance(result.payload, dict):
        return provider_result.transport_failed("musicbrainz")
    releases = result.payload.get("releases")
    if preview and (not isinstance(releases, list) or any(
            not isinstance(r, dict) or not r.get('title') for r in releases)):
        return provider_result.transport_failed("musicbrainz")
    return result.with_payload([
        _search_summary(r) for r in releases or [] if isinstance(r, dict)
    ])


async def search_by_barcode(
    barcode: str, client: httpx.AsyncClient, *, limit: int = 15
) -> provider_result.ProviderResult:
    return await search_releases("", client, barcode=barcode, limit=limit)


async def search_by_catalog_number(
    catalog_number: str,
    client: httpx.AsyncClient,
    *,
    artist: str | None = None,
    limit: int = 15,
) -> provider_result.ProviderResult:
    return await search_releases(
        "", client, artist=artist, catalog_number=catalog_number, limit=limit
    )


def _require_track_listing(release: dict) -> None:
    """A match replaces the whole tree. Check it before normalisation can
    discard malformed entries or turn an incomplete lookup into an empty list.
    Search summaries need not include tracks.
    """
    media = release.get("media")
    if not isinstance(media, list) or not media:
        raise ValueError("Missing release media")
    total = 0
    for medium in media:
        if not isinstance(medium, dict):
            raise ValueError("Invalid medium")
        tracks = medium.get("tracks")
        if not isinstance(tracks, list) or not tracks:
            raise ValueError("Missing medium tracks")
        count = medium.get("track-count", len(tracks))
        if type(count) is not int or count != len(tracks):
            raise ValueError("Incomplete track listing")
        total += len(tracks)
        for track in tracks:
            if not isinstance(track, dict):
                raise ValueError("Invalid track")
            recording = track.get("recording", {})
            if not isinstance(recording, dict) or not (track.get("title") or recording.get("title")):
                raise ValueError("Invalid recording")
    # A missing disc can leave every individual medium looking complete.
    for key, actual in (("track-count", total), ("media-count", len(media))):
        supplied = release.get(key, actual)
        if type(supplied) is not int or supplied != actual:
            raise ValueError("Incomplete release")


async def lookup_release(
    release_id: str, client: httpx.AsyncClient, *, max_bytes: int | None = 1024 * 1024,
    require_track_listing: bool = False, preview: bool = False,
) -> provider_result.ProviderResult:
    """Fetch one exact release including media and track recordings."""
    release_id = (release_id or "").strip()
    if not release_id:
        return provider_result.no_match("musicbrainz")
    result = await _request_json(
        client,
        f"{MUSICBRAINZ_BASE}/release/{quote(release_id, safe='')}",
        max_bytes=max_bytes,
        preview=preview,
        params={"inc": _RELEASE_INCLUDES, "fmt": "json"},
    )
    if not result.found:
        return result
    if not isinstance(result.payload, dict) or not result.payload.get("id"):
        return provider_result.no_match("musicbrainz")
    if str(result.payload["id"]).casefold() != release_id.casefold():
        return provider_result.no_match("musicbrainz")
    # Release-group evidence belongs *inside* release-group on a pressing.
    # An ID in a group-shaped answer does not establish release identity.
    if (not isinstance(result.payload.get('title'), str) or not result.payload['title'].strip()
            or {'primary-type', 'primary-type-id', 'secondary-types', 'releases', 'release-count'} & result.payload.keys()):
        return provider_result.no_match('musicbrainz')
    if require_track_listing:
        _require_track_listing(result.payload)
    return result.with_payload(normalise_release(result.payload))


def cover_art_base() -> str:
    return (os.environ.get("SHELF_COVERART_URL") or COVER_ART_BASE).rstrip("/")


def _https(url):
    # The archive can return http:// URLs for images served over HTTPS.
    return "https://" + url[7:] if isinstance(url, str) and url.startswith("http://") else url


def archive_file(url: httpx.URL, release_id: str, *, index=False) -> bool:
    """CAA redirects through the Internet Archive download and storage hosts."""
    if url.scheme != "https" or url.port or url.userinfo:
        return False
    if url.host == "archive.org":
        prefix = "/download/"
    elif url.host.endswith((".ca.archive.org", ".us.archive.org")):
        prefix = r"/(?:[0-9]+/)?items/"
    else:
        return False
    filename = r"index\.json" if index else r"[\w-]+\.(?:jpg|jpeg|png|webp|gif)"
    return bool(re.fullmatch(rf"{prefix}mbid-{re.escape(release_id)}/{filename}", url.path))


async def _archive_index(client, release_id):
    url = f"{cover_art_base()}/release/{quote(release_id, safe='')}"
    provider = "coverartarchive"
    try:
        for _ in range(5):
            response, body = await outbound.fetch_capped(
                client, url, max_bytes=_ARCHIVE_INDEX_LIMIT, headers=_headers(), timeout=15, follow_redirects=False,
            )
            if response.is_redirect and response.next_request:
                if not archive_file(response.next_request.url, release_id, index=True):
                    break
                url = str(response.next_request.url)
                continue
            classified = provider_result.classify_response(provider, response)
            if classified is not None:
                # Only a 404 means an empty index. This fork's generic
                # classifier also returns no_match for service failures.
                if classified.outcome == "no_match" and response.status_code != 404:
                    return provider_result.transport_failed(provider)
                return classified
            if body:
                return provider_result.found(provider, json.loads(body), status=response.status_code)
            break
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        logger.debug("Archive index unavailable", exc_info=True)
    return provider_result.transport_failed(provider)


async def cover_art(
    release_id: str, client: httpx.AsyncClient
) -> provider_result.ProviderResult:
    """Return Cover Art Archive candidates for one exact MusicBrainz release."""
    release_id = (release_id or "").strip()
    if not release_id:
        return provider_result.no_match("coverartarchive")
    result = await _archive_index(client, release_id)
    if not result.found:
        # CAA uses 404 to mean the release has no submitted artwork.
        if result.status == 404:
            return provider_result.found("coverartarchive", [], status=404)
        return result

    if not isinstance(result.payload, dict) or not isinstance(result.payload.get("images"), list):
        return provider_result.transport_failed("coverartarchive")
    if "release" in result.payload and _https(result.payload["release"]) != f"https://musicbrainz.org/release/{release_id}":
        return provider_result.transport_failed("coverartarchive")
    images = result.payload["images"]
    candidates: list[dict] = []
    for image in images:
        if not isinstance(image, dict) or not isinstance(image.get("image"), str):
            continue
        thumbnails = image.get("thumbnails") or {}
        if not isinstance(thumbnails, dict) or not isinstance(image.get("types", []), list):
            continue
        thumbnails = {k: v for k, v in thumbnails.items() if isinstance(v, str)}
        full = _https(image["image"])
        thumb = _https(thumbnails.get("500") or thumbnails.get("250") or full)
        if not full:
            continue
        candidates.append({
            "url": full,
            "thumbnail": thumb,
            "cover_url": _https(thumbnails.get("1200") or thumbnails.get("500")
                                or thumbnails.get("large") or full),
            "front": image.get("front") is True,
            "back": image.get("back") is True,
            "types": [v for v in image.get("types", []) if isinstance(v, str)],
            "comment": image["comment"] if isinstance(image.get("comment"), str) else "",
            "source": "Cover Art Archive",
        })
    # Front artwork first, without discarding back/booklet/media scans.
    candidates.sort(key=lambda c: (not c["front"], c["back"]))
    return result.with_payload(candidates)
