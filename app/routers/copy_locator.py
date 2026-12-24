"""Show the recorded location of one visible physical copy."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app import nav
from app.config import MEDIA_TYPES
from app.database import get_db
from app.services import catalogue_security, copy_locator
from app.services.catalogue_security import require_catalogue_role

router = APIRouter()


@router.get("/item/{item_id}/copies/{copy_id}/locate")
async def locate_physical_copy(
    request: Request,
    item_id: int,
    copy_id: int,
    at: int | None = Query(None, ge=0, le=copy_locator.MAX_LOCATION_ID),
    from_: str = Query("", alias="from"),
    user=Depends(require_catalogue_role("viewer")),
):
    # Both live views depend on the request actor. Never run this HTTP read
    # with the unscoped views reserved for internal service work.
    if catalogue_security.current_actor() is None:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as db:
        # Check the session and read the target, ancestry and visible neighbours
        # in one deferred snapshot. No write lock, repairs or missing-mark changes.
        db.execute("BEGIN")
        catalogue_security.recheck_writer(db, user)
        context = copy_locator.locate_copy(db, item_id, copy_id, at=at)
    if context is None:
        raise HTTPException(status_code=404, detail="Copy not found")
    return request.app.state.templates.TemplateResponse(
        request, "copy_locator.html",
        {**context, "back": nav.back_target(from_), "media_types": MEDIA_TYPES},
        headers={"Cache-Control": "no-store"},
    )
