"""Serve the same disposable Shelf at the origin and under a second ASGI mount."""

from functools import cache

from starlette.routing import Mount, Router


@cache
def _targets():
    # Import only in the uvicorn worker, once the isolated server has its data directory.
    from app.main import app as shelf

    return shelf, Router(routes=[Mount("/ingress/test", app=shelf), Mount("/", app=shelf)])


async def app(scope, receive, send):
    shelf, routes = _targets()
    target = shelf if scope["type"] == "lifespan" else routes
    await target(scope, receive, send)
