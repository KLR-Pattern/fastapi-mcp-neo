"""The bridge's ``FastMCP`` subclass: one ``http_app()`` hook for everything
the bridge has to do to the transport app after fastmcp builds it.

``http_app()`` is the single point every serving path goes through —
``run()`` builds it internally, ``mount_to()`` (all flavours) and
``lifespan()`` call it — so one override covers them all. Two things hang
off it, both opt-in:

- **Selective auth** (#14): the streamable route's ``RequireAuthMiddleware``
  is swapped for :class:`SelectiveAuth` with the deployment's gate
  (``fastapi_mcp_neo.mcp.selective_auth``).
- **Body cap** (#26): the MCP SDK caps the whole request body at 4 MiB by
  default (``DEFAULT_MAX_REQUEST_BODY_SIZE``) and fastmcp exposes no knob
  for it (it builds ``TransportSecuritySettings`` itself). The session
  manager is created inside the sub-app's lifespan, so the cap is raised by
  wrapping that lifespan and re-wrapping ``session_manager.asgi_app`` with a
  ``RequestBodyLimitMiddleware`` of the requested size once it exists.

fastmcp private surface this relies on — VERIFY EACH on any fastmcp major
bump (pyproject pins <5 for exactly this):

  1. the streamable HTTP route's ``endpoint`` is a ``RequireAuthMiddleware``
     whose ``.app`` is the inner handler (``selective_auth.swap_auth_middleware``);
  2. during the transport app's lifespan fastmcp attaches the session manager
     (an ``mcp.server.streamable_http.StreamableHTTPSessionManager``) to the
     streamable endpoint wrapper — the route's ``endpoint``, or the ``.app``
     of the auth middleware wrapping it — and its ``asgi_app`` is a
     ``RequestBodyLimitMiddleware`` around its private ``_handle_request``.

Both fail loudly (``GQLMCPConfigError`` naming the surface) rather than
silently dropping the gate or the cap.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from fastapi_mcp_neo.handler import GQLMCPConfigError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi_mcp_neo.mcp.selective_auth import Protected


def find_session_manager(app: Any) -> Any:
    """fastmcp's session manager, from the transport app's routes.

    It is created inside the sub-app's lifespan and attached to the
    streamable endpoint wrapper (``StreamableHTTPASGIApp``) — which is the
    streamable route's ``endpoint``, or the ``.app`` of the auth middleware
    that wraps it (blanket ``RequireAuthMiddleware`` or our ``SelectiveAuth``).
    """
    for route in getattr(app, "routes", ()):
        endpoint = getattr(route, "endpoint", None)
        for candidate in (endpoint, getattr(endpoint, "app", None)):
            if hasattr(candidate, "session_manager"):
                return getattr(candidate, "session_manager", None)
    return None


def raise_body_limit(app: Any, limit: int) -> None:
    """Re-wrap the session manager's body limit with ``limit`` bytes.

    Must run after the sub-app's lifespan has started (that is where fastmcp
    creates the session manager), hence the lifespan wrapper: enter the
    original lifespan, then swap the middleware on the live manager."""
    from mcp.server.transport_security import RequestBodyLimitMiddleware

    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Any) -> AsyncIterator[None]:
        # ``a`` is whatever the caller passes — a composing host hands over
        # ITS OWN app (fastmcp's lifespan ignores the argument and uses its
        # closure, so that never mattered). The manager lives on THIS
        # transport app's routes: look there, not on ``a``.
        async with original(a):
            manager = find_session_manager(app)
            inner = getattr(manager, "_handle_request", None)
            if manager is None or inner is None or not hasattr(manager, "asgi_app"):
                raise GQLMCPConfigError(
                    "max_request_body_bytes: fastmcp's session manager no longer "
                    "exposes asgi_app/_handle_request on the streamable endpoint — "
                    "its private surface changed. Verify transport.py against the "
                    "installed fastmcp."
                )
            manager.asgi_app = RequestBodyLimitMiddleware(inner, limit)
            yield

    app.router.lifespan_context = lifespan


class BridgeFastMCP(FastMCP):
    """``FastMCP`` whose ``http_app()`` applies the bridge's transport
    options. ``gate`` is the selective-auth decision (``None``: blanket
    auth or none); ``max_request_body_bytes`` is a per-call transport
    option like ``stateless_http``."""

    def __init__(self, *args: Any, gate: Protected | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.gate = gate

    def http_app(self, *args: Any, max_request_body_bytes: int | None = None, **kwargs: Any) -> Any:
        app = super().http_app(*args, **kwargs)
        if max_request_body_bytes is not None:
            if max_request_body_bytes <= 0:
                raise GQLMCPConfigError("max_request_body_bytes must be a positive number of bytes")
            raise_body_limit(app, max_request_body_bytes)
        if self.gate is not None:
            from fastapi_mcp_neo.mcp.selective_auth import swap_auth_middleware

            if swap_auth_middleware(app, self.gate) == 0:
                raise GQLMCPConfigError(
                    "selective_auth: fastmcp's streamable-HTTP route no longer "
                    "carries RequireAuthMiddleware — fastmcp's private surface "
                    "changed. Verify selective_auth.py against the installed fastmcp."
                )
        return app
