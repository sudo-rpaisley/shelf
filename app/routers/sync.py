import asyncio
import json
import logging
from contextvars import Context

import httpx
from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.responses import StreamingResponse

from app.auth import require_role
from app.features import require_feature
from app.config import HTTP_TIMEOUT
from app.database import get_db, get_setting
from app.services import audiobookshelf, holdings, item_write, sync_jobs
from app.services.catalogue_security import require_item_role
from app.services.source_identity import path_id

logger = logging.getLogger(__name__)


# The validator lives with the ABS service: the settings router validates the
# browser-facing URL against the same shape.
_validate_abs_url = audiobookshelf.validate_url

router = APIRouter(prefix="/api/sync", dependencies=[Depends(require_role("admin"))])


@router.post("/audiobookshelf/test")
async def test_audiobookshelf(request: Request):
    """Test whether ABS URL and token are valid. Accepts values from POST body or falls back to DB."""
    # Try to read from request body first (user may not have saved yet).
    # Empty or absent values deliberately fall back to the stored setting, but
    # a supplied value must still have the request shape the UI/API promises.
    try:
        body = await request.json()
    except Exception:
        body = {}
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return {"ok": False, "message": "Invalid request body"}

    raw_url = body.get("url")
    raw_token = body.get("token")
    if ((raw_url is not None and not isinstance(raw_url, str)) or
            (raw_token is not None and not isinstance(raw_token, str))):
        return {"ok": False, "message": "Invalid request body"}

    url = (raw_url or "").strip().rstrip("/")
    token = (raw_token or "").strip()

    # Fall back to database (with env var override) if not provided in body
    if not url or not token:
        with get_db() as db:
            url = url or get_setting(db, "abs_url")
            token = token or get_setting(db, "abs_token")

    if not url or not token:
        return {"ok": False, "message": "URL and token are required"}

    url_err = _validate_abs_url(url)
    if url_err:
        return {"ok": False, "message": url_err}

    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            resp = await client.get(
                f"{url}/api/libraries",
                headers={"Authorization": f"Bearer {token}"},
            )
        if resp.status_code == 200:
            libs = resp.json().get("libraries", [])
            return {"ok": True, "message": f"Connected — {len(libs)} library(ies) found"}
        elif resp.status_code == 401 or resp.status_code == 403:
            return {"ok": False, "message": "Invalid or expired API token"}
        else:
            return {"ok": False, "message": f"Unexpected response: HTTP {resp.status_code}"}
    except httpx.ConnectError:
        return {"ok": False, "message": f"Cannot connect to {url}"}
    except Exception:
        return {"ok": False, "message": "Connection failed — check URL and network"}


@router.post("/audiobookshelf/public-url")
async def save_abs_public_url(abs_public_url: str = Form("")):
    """Save the browser-facing ABS root used for item deep links.

    Sync and API traffic deliberately continue to use ``abs_url``. This
    separate value is for deployments where Shelf reaches Audiobookshelf via
    an internal Docker/LAN address while users reach it through a public or
    reverse-proxy hostname.
    """
    public_url = abs_public_url.strip().rstrip("/")
    if public_url and _validate_abs_url(public_url):
        return RedirectResponse(
            url="/settings?abs_public_url_error=invalid", status_code=303
        )

    with get_db() as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES ('abs_public_url', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = ?",
            (public_url, public_url),
        )
    return RedirectResponse(url="/settings", status_code=303)


@router.get("/audiobookshelf/libraries")
async def list_abs_libraries():
    """List ABS libraries with their current include/exclude state."""
    with get_db() as db:
        url = get_setting(db, "abs_url")
        token = get_setting(db, "abs_token")
    if not url or not token:
        return {"ok": False, "message": "Audiobookshelf is not configured"}

    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            resp = await client.get(
                f"{url}/api/libraries", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        return {"ok": False, "message": f"Cannot connect to {url}"}
    if resp.status_code != 200:
        return {"ok": False, "message": f"ABS returned HTTP {resp.status_code}"}

    excluded = audiobookshelf.get_excluded_libraries()
    libraries = [
        {"id": library_id, "name": lib.get("name"),
         "media_type": lib.get("mediaType"), "included": library_id not in excluded}
        for lib in resp.json().get("libraries", [])
        if isinstance(lib, dict) and (library_id := path_id(lib.get("id")))
    ]
    return {"ok": True, "libraries": libraries}


@router.post("/audiobookshelf/libraries")
async def save_abs_libraries(request: Request):
    """Save which ABS libraries to sync. Body: {excluded: [library_id, ...]}."""
    try:
        body = await request.json()
        raw_excluded = body.get("excluded", [])
    except Exception:
        return {"ok": False, "message": "Invalid request body"}
    if not isinstance(raw_excluded, list) or not all(
        isinstance(value, str) and path_id(value) for value in raw_excluded
    ):
        return {"ok": False, "message": "Invalid request body"}
    excluded = raw_excluded

    with get_db() as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES ('abs_excluded_libraries', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(excluded),),
        )
    return {"ok": True, "excluded": excluded}


@router.post("/audiobookshelf/libraries/cleanup",
            dependencies=[Depends(require_feature("abs_sync"))])
async def cleanup_excluded_libraries():
    """Move to Trash the Shelf items that came from ABS libraries now excluded.

    Matches items two ways: by stamped abs_library_id (items synced after
    the column existed) and by live ABS listing of each excluded library
    (covers items synced before stamping). ABS itself is never touched.
    """
    if sync_jobs.is_running("audiobookshelf") or not audiobookshelf._sync_lock.acquire(blocking=False):
        return JSONResponse({"ok": False, "message": "Audiobookshelf sync is running"}, status_code=409)
    try:
        excluded = audiobookshelf.get_excluded_libraries()
        if not excluded:
            return {"ok": True, "deleted": 0, "detached": 0, "message": "No libraries are excluded"}
        with get_db() as db:
            url, token = get_setting(db, "abs_url"), get_setting(db, "abs_token")
        if not url or not token or _validate_abs_url(url):
            return {"ok": False, "message": "Audiobookshelf is not configured"}
        provider_ids = {}
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                for library_id in excluded:
                    rows = await audiobookshelf.fetch_library_items(client, url, token, library_id)
                    for row in rows:
                        provider_ids.setdefault(str(row["id"]), set()).add(library_id)
        except (httpx.HTTPError, ValueError, TypeError):
            return {"ok": False, "message": "Could not completely read excluded Audiobookshelf libraries; nothing changed"}
        deleted = detached = 0
        with get_db() as db, item_write._write_scope(db):
            records = db.execute(
                "SELECT dh.external_id, dh.library_id, i.id, i.source FROM digital_holdings dh "
                "JOIN items_live i ON i.id = dh.item_id WHERE dh.provider = 'audiobookshelf' "
                "UNION SELECT abs_id, abs_library_id, id, source FROM items_live WHERE abs_id IS NOT NULL"
            ).fetchall()
            targets, kept = holdings.cleanup_selection(records, excluded, listed=provider_ids)
            for item_id, identity in targets:
                # Validate all exact identity representations, not a title or
                # library-name guess, before modifying an attachment.
                item = audiobookshelf._attachment(db, identity)
                if item is None or item["deleted_at"] is not None:
                    continue
                require_item_role(db, item["id"], "editor")
                retained = item_id in kept or db.execute(
                    "SELECT 1 FROM digital_holdings WHERE item_id = ? AND provider != 'audiobookshelf' "
                    "UNION SELECT 1 FROM romm_records WHERE item_id = ? "
                    "UNION SELECT 1 FROM komga_records WHERE item_id = ? "
                    "UNION SELECT 1 FROM copies_live WHERE item_id = ? LIMIT 1",
                    (item_id, item_id, item_id, item_id),
                ).fetchone() is not None or bool(item["komga_id"] or item["romm_id"])
                if item["source"] == "audiobookshelf" and not retained:
                    deleted += int(item_write.trash_item(db, item["id"]))
                else:
                    if item["abs_id"] == identity:
                        item_write.update_item_fields(db, item["id"], {"abs_id": None, "abs_library_id": None})
                    db.execute("DELETE FROM digital_holdings WHERE item_id = ? AND provider = 'audiobookshelf' AND external_id = ?",
                               (item["id"], identity))
                    holdings.sync_item(db, item["id"])
                    detached += 1
        return {"ok": True, "deleted": deleted, "detached": detached}
    except ValueError:
        return {"ok": False, "message": "Could not confirm Audiobookshelf library attachments; nothing changed"}
    finally:
        audiobookshelf._sync_lock.release()


@router.get("/audiobookshelf/job", dependencies=[Depends(require_feature("abs_sync"))])
async def audiobookshelf_job_status():
    """Return the current/most recent detached Audiobookshelf sync job."""
    return sync_jobs.get_status("audiobookshelf")


@router.post("/audiobookshelf/job", dependencies=[Depends(require_feature("abs_sync"))])
async def start_audiobookshelf_job():
    """Start ABS sync on the server and return without holding the browser open."""
    with get_db() as db:
        abs_url_val = get_setting(db, "abs_url")
        abs_token_val = get_setting(db, "abs_token")

    if not abs_url_val or not abs_token_val:
        return {"state": "error", "error": "Audiobookshelf URL and API token must be configured in Settings"}
    url_err = _validate_abs_url(abs_url_val)
    if url_err:
        return {"state": "error", "error": url_err}

    async def runner(on_progress):
        return await audiobookshelf.sync(
            abs_url_val, abs_token_val, on_progress=on_progress
        )

    return sync_jobs.start("audiobookshelf", runner, source="manual")


@router.post("/audiobookshelf", dependencies=[Depends(require_feature("abs_sync"))])
async def sync_audiobookshelf(request: Request):
    with get_db() as db:
        abs_url_val = get_setting(db, "abs_url")
        abs_token_val = get_setting(db, "abs_token")

    if not abs_url_val or not abs_token_val:
        return {"error": "Audiobookshelf URL and API token must be configured in Settings"}

    url_err = _validate_abs_url(abs_url_val)
    if url_err:
        return {"error": url_err}

    started = await start_audiobookshelf_job()
    if started.get("state") == "error":
        return {"error": started["error"]}
    final = await sync_jobs.wait("audiobookshelf")
    return {"error": final["error"]} if final.get("error") else final.get("stats", {})


@router.get("/audiobookshelf/stream", dependencies=[Depends(require_feature("abs_sync"))])
async def sync_audiobookshelf_stream(request: Request):
    """SSE endpoint for sync with progress updates."""
    with get_db() as db:
        abs_url_val = get_setting(db, "abs_url")
        abs_token_val = get_setting(db, "abs_token")

    if not abs_url_val or not abs_token_val:
        async def error_stream():
            yield f"data: {json.dumps({'type': 'error', 'message': 'URL and token required'})}\n\n"
        return StreamingResponse(error_stream(), media_type="text/event-stream")

    url_err = _validate_abs_url(abs_url_val)
    if url_err:
        async def url_error_stream():
            yield f"data: {json.dumps({'type': 'error', 'message': url_err})}\n\n"
        return StreamingResponse(url_error_stream(), media_type="text/event-stream")

    queue: asyncio.Queue = asyncio.Queue()

    async def on_progress(current, total, title, status):
        await queue.put({
            "type": "progress",
            "current": current,
            "total": total,
            "title": title,
            "status": status,
        })

    async def run_sync():
        try:
            stats = await audiobookshelf.sync(abs_url_val, abs_token_val, on_progress=on_progress)
            await queue.put({"type": "error", "message": stats["error"]} if stats.get("error") else {"type": "done", **stats})
        except Exception:
            logger.exception("Audiobookshelf sync failed")
            await queue.put({"type": "error", "message": "Sync failed — check server logs"})

    async def event_stream():
        task = asyncio.create_task(run_sync(), context=Context())
        try:
            while True:
                msg = await queue.get()
                yield f"data: {json.dumps(msg)}\n\n"
                if msg["type"] in ("done", "error"):
                    break
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/audiobookshelf/schedule")
async def set_sync_schedule(interval: str = Form("off")):
    """Set the Audiobookshelf sync schedule. Values: off, daily, weekly."""
    if interval not in ("off", "daily", "weekly"):
        return JSONResponse(
            {"ok": False, "message": "Invalid sync interval"}, status_code=400
        )
    with get_db() as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES ('abs_sync_interval', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = ?",
            (interval, interval),
        )
    return RedirectResponse(url="/settings", status_code=303)
