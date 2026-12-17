"""Serve the same disposable Shelf at the origin and under a second ASGI mount."""

from starlette.routing import Mount, Router

from app.main import app as shelf


routes = Router(routes=[Mount("/ingress/test", app=shelf), Mount("/", app=shelf)])


async def app(scope, receive, send):
    target = shelf if scope["type"] == "lifespan" else routes
    await target(scope, receive, send)
