"""One short-lived Cover Art Archive choice for an existing music item."""

import asyncio
import hashlib
import hmac
import json
import re
import time
from uuid import UUID

import httpx

from app import auth, config, i18n
from app.services import covers, musicbrainz, outbound, provider_result


def release_id(value) -> str | None:
    if isinstance(value, str) and len(value) == 36:
        try:
            rid = UUID(value)
        except ValueError:
            return None
        if rid.int and str(rid) == value.lower():
            return str(rid)
    return None


def _file_version(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def fingerprint(actor, item, release) -> str:
    # A new cover can have exactly the same path and second-resolution
    # updated_at as the old one. Include the file version in the signed state.
    names = {f"{item['id']}{suffix}" for suffix in covers.CoverStage.SUFFIXES}
    path = item["cover_path"] or ""
    if re.fullmatch(r"covers/[\w.-]+\.(?:jpg|jpeg|gif|png|webp)", path):
        names.add(path.removeprefix("covers/"))
    versions = {name: _file_version(covers.COVERS_DIR / name) for name in names}
    state = [actor, dict(item), dict(release) if release else None, versions]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _signature(state, url, expires, *, preview=False):
    data = json.dumps(["music-cover-v1", state, url, expires, preview]).encode()
    return hmac.digest(auth.get_secret_key().encode(), data, "sha256").hex()


def valid_choice(state, url, choice, *, preview=False):
    if not choice or len(choice) > 80 or len(url) > 2048:
        return False
    expires, _, signature = choice.partition(".")
    return (expires.isascii() and expires.isdecimal() and int(expires) > time.time()
            and signature.isascii() and hmac.compare_digest(signature, _signature(state, url, expires, preview=preview)))


def _image(url, rid):
    if not isinstance(url, str) or len(url) > 2048 or not covers.is_allowed_cover_url(url):
        return False
    # Validate both the displayed thumbnail and the actual download. The
    # archive normally returns its own URLs, sometimes direct IA derivatives.
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    if musicbrainz.archive_file(parsed, rid):
        return True
    return bool(re.fullmatch(rf"https://coverartarchive\.org/release/{rid}/[\w-]+\.(?:jpg|jpeg|png|webp|gif)", url))


def _label(image):
    types = image["types"]
    if image["front"] or "Front" in types:
        label = i18n.gettext("Front")
    elif image["back"] or "Back" in types:
        label = i18n.gettext("Back")
    elif "Medium" in types or "Disc" in types:
        label = i18n.gettext("Disc")
    else:
        label = next((v for v in types if v), i18n.gettext("Artwork"))[:48]
    comment = image["comment"].strip()[:80]
    return f"{label} · {comment}" if comment else label


async def choices(rid: str, state: str):
    try:
        async with asyncio.timeout(20), httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            result = await musicbrainz.cover_art(rid, client)
    except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        return provider_result.transport_failed("coverartarchive")
    if not result.found:
        return result
    expires = str(int(time.time()) + 600)
    candidates = {}
    for image in result.payload:
        url, thumb = image["cover_url"], image["thumbnail"]
        if url in candidates or not all(_image(v, rid) for v in (image["url"], url, thumb)):
            continue
        candidates[url] = dict(url=url, thumbnail=thumb, label=_label(image),
                               preview=f"{expires}.{_signature(state, thumb, expires, preview=True)}",
                               choice=f"{expires}.{_signature(state, url, expires)}")
    return result.with_payload(list(candidates.values()))


async def download(url: str, rid: str, *, preview=False) -> bytes | None:
    """Keep the bounded response in memory until the writer rechecks the item."""
    if not _image(url, rid):
        return None
    # The same configured root serves the archive index and image paths.
    if url.startswith(musicbrainz.COVER_ART_BASE + "/"):
        url = musicbrainz.cover_art_base() + url[len(musicbrainz.COVER_ART_BASE):]
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            for _ in range(5):
                response, content = await outbound.fetch_capped(
                    client, url, max_bytes=covers.MAX_COVER_SIZE, follow_redirects=False,
                )
                if response.is_redirect and response.next_request:
                    url = str(response.next_request.url)
                    if not _image(url, rid):
                        return None
                    continue
                if (response.status_code == 200 and content and (preview or len(content) >= covers._DOWNLOAD_MIN_SIZE)
                        and covers.validate_uploaded_cover(content)):
                    return content
                break
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL):
        return None
    return None
