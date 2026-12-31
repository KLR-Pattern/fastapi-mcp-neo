"""Selective MCP authentication: the provider's 401 challenge, only for the
calls that touch a protected route.

Why this exists
---------------
``FastMCP(auth=provider)`` mounts fastmcp's ``RequireAuthMiddleware`` on the
whole endpoint: with a provider attached, ``initialize`` and ``tools/list``
need a token too, so anonymous discovery is impossible. Without one, a
protected route's 401 surfaces as a tool error inside HTTP 200 — correct, but
invisible to the MCP client's OAuth machinery, which only starts the login
flow on a transport-level ``401`` + ``WWW-Authenticate`` (RFC 6750 / RFC 9728).

fastmcp offers no middle ground: per-tool ``AuthCheck`` sees no arguments and
*hides* a forbidden tool (``NotFoundError``) instead of challenging, and no
optional-auth mode exists. So the gate is re-implemented here the narrowest
way possible: **inherit fastmcp's middleware and override only the decision**
— the 401 bytes themselves stay fastmcp's.

The decision
------------
``is_protected(params)`` answers whether a ``tools/call`` touches a route
with ``RouteInfo.requires_auth``:

- ``tools`` mode — the called tool's name is in the protected set (final,
  collision-resolved names from ``plan_route_tools``).
- ``graphql`` / ``progressive`` — ``graphql_query`` / ``graphql_mutation``
  documents are walked by ``doc_guard.routes_touched``; any protected leaf
  means the whole call is challenged (document-level, no partial execution,
  ``@include``/``@skip`` with variables count as "may execute").

Everything else — ``initialize``, ``tools/list``, the progressive discovery
tools, GET streams, public tool calls — passes anonymously. FastAPI's own
security dependency remains the authorization authority (passthrough still
forwards ``Authorization``); the provider's verification exists to decide
whether to challenge.

fastmcp private surface (VERIFY on any fastmcp major bump, alongside the list
in ``mcp/server.py``): the streamable-HTTP route's ``endpoint`` is a
``RequireAuthMiddleware`` whose ``.app`` is the inner handler, with
``required_scopes`` / ``resource_metadata_url`` / ``challenge_scopes``.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import TYPE_CHECKING, Any

from fastmcp.server.auth.middleware import RequireAuthMiddleware
from starlette.routing import Route

from fastapi_mcp_neo.handler import GQLMCPConfigError
from fastapi_mcp_neo.mcp.doc_guard import leaf_index, routes_touched

if TYPE_CHECKING:
    from fastapi_mcp_neo.handler import RouterGraphQLHandler
    from fastapi_mcp_neo.mcp.route_tools import NameFrom

#: ``(tools/call params) -> bool``: does this call touch a protected route?
Protected = Callable[[dict[str, Any]], bool]

#: The executor tools whose arguments carry a GraphQL document.
_EXECUTOR_DOCUMENT_ARG = {"graphql_query": "query", "graphql_mutation": "mutation"}


class SelectiveAuth(RequireAuthMiddleware):
    """fastmcp's ``RequireAuthMiddleware`` with a per-call gate.

    Non-POST requests and calls that touch no protected route pass straight
    through (no token needed). A protected call gets exactly the parent's
    behaviour: missing token → the RFC 6750 challenge, present-but-invalid →
    ``invalid_token`` after the provider verifies it."""

    def __init__(  # noqa: PLR0913 - mirrors the parent's signature
        self,
        app: Any,
        required_scopes: list[str],  # the parent's own annotation (it defaults to None)
        resource_metadata_url: Any,
        challenge_scopes: list[str] | None,
        *,
        is_protected: Protected,
    ) -> None:
        super().__init__(app, required_scopes, resource_metadata_url, challenge_scopes)
        self.is_protected = is_protected

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        body, receive = await _peek_body(receive)
        if not _touches_protected(body, self.is_protected):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def tools_mode_gate(handler: RouterGraphQLHandler, name_from: NameFrom = "function") -> Protected:
    """Gate for ``tools`` mode: the called tool's final name is protected.
    ``name_from`` must match the registration's — the protected set is keyed
    by the names clients actually call."""
    from fastapi_mcp_neo.mcp.route_tools import plan_route_tools

    plan = plan_route_tools(handler, name_from=name_from)
    protected = {name for route, _f, _d, name in plan if route.requires_auth}
    return lambda params: params.get("name") in protected


def document_gate(handler: RouterGraphQLHandler) -> Protected:
    """Gate for ``graphql`` / ``progressive``: the document may select a
    protected route's leaf. Discovery tools are public by construction."""
    schema = handler.schema
    index = leaf_index(schema, handler.routes)

    def is_protected(params: dict[str, Any]) -> bool:
        name = params.get("name")
        arg = _EXECUTOR_DOCUMENT_ARG.get(name) if isinstance(name, str) else None
        if arg is None:
            return False
        arguments = params.get("arguments")  # JSON-RPC tools/call nests them
        document = arguments.get(arg) if isinstance(arguments, dict) else None
        return isinstance(document, str) and any(
            r.requires_auth for r in routes_touched(schema, index, document)
        )

    return is_protected


def build_selective_mcp(*, is_protected: Protected, **fastmcp_kwargs: Any) -> Any:
    """A ``FastMCP`` whose ``http_app()`` swaps in the selective middleware.

    ``http_app()`` is the single hook every serving path goes through —
    ``run()`` builds it internally and both ``mount_to()`` flavours call it —
    so one override covers them all. ``fastmcp_kwargs`` are the ``FastMCP``
    constructor arguments (``name``, ``auth``, ``instructions``, and any
    ``fastmcp_kwargs=`` the user passed)."""
    from fastmcp import FastMCP

    class _SelectiveFastMCP(FastMCP):
        def http_app(self, *args: Any, **kwargs: Any) -> Any:
            app = super().http_app(*args, **kwargs)
            if swap_auth_middleware(app, is_protected) == 0:
                raise GQLMCPConfigError(
                    "selective_auth: fastmcp's streamable-HTTP route no longer "
                    "carries RequireAuthMiddleware — fastmcp's private surface "
                    "changed. Verify the swap in mcp/selective_auth.py against "
                    "the installed fastmcp."
                )
            return app

    return _SelectiveFastMCP(**fastmcp_kwargs)


def swap_auth_middleware(app: Any, is_protected: Protected) -> int:
    """Replace every ``RequireAuthMiddleware`` route endpoint with
    ``SelectiveAuth`` (same constructor arguments plus the gate). Returns the
    number of routes swapped. The route object is rebuilt — Starlette binds
    its dispatch ``app`` at construction, so mutating ``endpoint`` alone
    would be a no-op."""
    swapped = 0
    for i, route in enumerate(app.routes):
        endpoint = getattr(route, "endpoint", None)
        if not isinstance(endpoint, RequireAuthMiddleware) or isinstance(endpoint, SelectiveAuth):
            continue
        app.routes[i] = Route(
            route.path,
            endpoint=SelectiveAuth(
                endpoint.app,
                endpoint.required_scopes,
                endpoint.resource_metadata_url,
                endpoint.challenge_scopes,
                is_protected=is_protected,
            ),
            methods=list(route.methods or []),
            name=route.name,
            include_in_schema=getattr(route, "include_in_schema", True),
        )
        swapped += 1
    return swapped


async def _peek_body(receive: Callable[[], Awaitable[dict[str, Any]]]) -> tuple[bytes, Any]:
    """Read the whole request body once and hand back a ``receive`` that
    replays it, so the downstream app reads it as if untouched."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return b"", receive  # disconnect before any body: nothing to inspect
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    body = b"".join(chunks)
    replayed = False

    async def replay() -> dict[str, Any]:
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return body, replay


def _touches_protected(body: bytes, is_protected: Protected) -> bool:
    """True when any JSON-RPC ``tools/call`` in the (possibly batched) body
    touches a protected route. Unparseable bodies are not ours to judge —
    the server answers them itself."""
    try:
        message = json.loads(body) if body else None
    except ValueError:
        return False
    requests = message if isinstance(message, list) else [message]
    for request in requests:
        if not isinstance(request, dict) or request.get("method") != "tools/call":
            continue
        params = request.get("params")
        if isinstance(params, dict) and is_protected(params):
            return True
    return False
