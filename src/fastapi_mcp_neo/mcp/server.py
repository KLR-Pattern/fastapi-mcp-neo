"""FastAPIMCP: the one-line MCP server over a FastAPI app."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from fastapi import FastAPI
from graphql import GraphQLScalarType

from fastapi_mcp_neo.domains import DomainRegistry
from fastapi_mcp_neo.handler import GQLMCPConfigError, RouterGraphQLHandler
from fastapi_mcp_neo.mcp.tools import register_graphql_tools

logger = logging.getLogger(__name__)

# Route counts above which graphql/tools modes get startup warnings
# advising progressive disclosure — advisory only, never a silent mode
# switch: behavior must stay deterministic across environments. tools
# starts later on the curve: ~250 tok/route measured puts 50 routes at
# the catalog size where the constant-catalog modes take over.
PROGRESSIVE_THRESHOLD = 25
TOOLS_THRESHOLD = 50

if TYPE_CHECKING:
    from fastapi_mcp_neo.invoker import ExtraHeaders
    from fastapi_mcp_neo.mcp.route_tools import NameFrom

# Default initialize-time guidance for tools mode (user-supplied
# instructions win): measured agent behavior is to omit optional
# parameters whose benefit is not stated, so projection gets a nudge at
# the one moment every agent reads.
_TOOLS_DEFAULT_INSTRUCTIONS = (
    "Each tool wraps one route of the app and returns JSON. Every tool "
    "also takes an optional `fields` argument: a GraphQL selection set "
    "such as `{ id title }`, nested like `{ title author { name } }`. "
    "Pass it to receive only the fields you need — responses (and your "
    "context usage) shrink accordingly. Omit it for the full payload."
)


def _compose_lifespan(host: FastAPI, sub_http_app: Any) -> None:
    """Chain a mounted sub-app's lifespan into the host app's lifespan.

    Starlette never runs lifespans of mounted apps, but fastmcp's streamable
    HTTP session manager requires one ("Task group is not initialized").
    """
    from collections.abc import AsyncIterator
    from contextlib import AsyncExitStack, asynccontextmanager

    host_lifespan = host.router.lifespan_context
    sub_lifespan = getattr(sub_http_app, "lifespan", None) or sub_http_app.router.lifespan_context

    @asynccontextmanager
    async def combined(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(host_lifespan(app))
            await stack.enter_async_context(sub_lifespan(app))
            yield

    host.router.lifespan_context = combined


class FastAPIMCP:
    """Expose a FastAPI app as an MCP server backed by a GraphQL schema.

    Args:
        app: The FastAPI application whose routes become the schema.
        name: MCP server name shown to clients.
        instructions: Usage guide agents receive with the ``initialize``
            handshake (MCP protocol field) — a short map of the domains and
            how to query. ``None`` (default) sends nothing.
        include_tags/exclude_tags: fnmatch globs over route tags
            (exclude_tags wins). A route matches when ANY of its string
            tags matches ANY pattern — "iam:*" matches tags=["iam:users"].
            Enum tags are ignored. include_tags is a strict whitelist:
            untagged routes are dropped; with only exclude_tags set,
            untagged routes stay. Tag filters AND with path filters (a
            route must pass both); dropping is silent, like path filters.
        allow_mutation: Expose POST/PUT/PATCH/DELETE routes as GraphQL
            mutations. Default True — the bridge mirrors the app (a route
            that works over HTTP stays callable here), and the app's own
            auth gates writes per caller; the mutation tool carries
            destructiveHint so clients confirm writes. Pass False for a
            read-only view.
        passthrough_headers: Whitelist of inbound header names (case
            insensitive) MCP/GraphQL callers may forward into route calls.
            ``None`` (default) forwards ``authorization`` — each client acts
            as its own JWT user, the FastAPI security schemes doing the
            verifying. Session cookies ride the ``Cookie:`` request header,
            so cookie-authenticated apps add the literal name:
            ``passthrough_headers=["authorization", "cookie"]`` (wired
            example: examples/notes_oauth). Pass ``[]`` to disable
            forwarding entirely. With no HTTP request context (in-memory
            client) nothing is forwarded: protected routes answer 401.
            Protocol headers (``content-type`` / ``accept``) are refused
            even if whitelisted — the invoker owns them, and a forwarded
            value would retype the JSON request.
        request_timeout: Per-route-call timeout in seconds (default 30,
            ``None`` disables). Enforced with asyncio.wait_for — httpx's
            own timeout is inert on the in-process ASGI transport.
        max_concurrency: Bound on in-flight route calls across all queries
            (default 16, ``None`` disables). Sibling GraphQL fields resolve
            concurrently, so one wide query fans out; this protects the
            wrapped app's upstream from being hammered by its own bridge.
            Queueing for a slot counts against ``request_timeout``.
        max_depth: Maximum GraphQL selection-set nesting accepted per
            document (default 10, ``None`` disables). Recursive models make
            depth unbounded, and an MCP caller is an LLM that can emit
            runaway nesting — overly deep documents are rejected before
            execution with a validation-style error.
        document_cache_size: LRU capacity for the parse+validate front half
            of execution, keyed by the query string (default 128, 0
            disables). Agents repeat documents constantly; a hit skips
            straight to execution. Execution results are never cached —
            per-call credentials run for real every time.
        auth: Optional ``fastmcp`` auth provider (e.g.
            ``fastmcp.server.auth.providers.github.GitHubProvider``). Passed
            through to ``FastMCP`` untouched: the MCP endpoint then answers
            401 with OAuth discovery metadata, and clients' Bearer tokens
            reach the routes via ``passthrough_headers`` like any other
            caller's. The bridge itself verifies nothing. A bare
            ``fastmcp.server.auth.auth.TokenVerifier`` subclass (override
            ``verify_token``) gates the endpoint the same way, without the
            OAuth machinery.
        mode: ``graphql`` registers get_schema + graphql_query — one-shot
            SDL discovery, the agent writes GraphQL documents;
            ``progressive`` registers the 4-layer tag-based disclosure
            (list_domains -> list_queries -> get_query_schema ->
            graphql_query) for larger schemas; ``tools`` registers one
            standalone-GraphQL-entry tool per route (typed args, ``fields``
            projection, method-derived annotations — per-tool client
            permissions; warns above 50 routes, where the linear catalog
            overtakes the constant-catalog modes).
        include_hidden: Also scan routes with ``include_in_schema=False``.
        exclude_deprecated: Drop routes declared ``deprecated=True`` — a
            config-level silent drop, like the path/tag filters. Routes
            that stay keep their GraphQL-native deprecation mark.
        selective_auth: Requires ``auth=``. Keep the provider's OAuth routes
            and discovery metadata, but issue its 401 challenge ONLY for
            calls that touch a protected route — one whose dependency tree
            carries a ``SecurityBase`` (``Security(...)`` or ``Depends``
            reaching one; the signal OpenAPI's ``security:`` uses).``
            ``initialize``, ``tools/list``, the progressive discovery tools
            and public tool calls pass anonymously. In ``tools`` mode the
            called tool's name decides; in ``graphql``/``progressive`` the
            document is walked schema-aware (aliases and fragments do not
            disguise a field) and touching one protected route challenges
            the WHOLE call — no partial execution; ``@include``/``@skip``
            with variables count as "may execute". A hand-rolled
            ``raise HTTPException(401)`` inside a plain ``Depends`` is
            invisible here as it is to OpenAPI — use a ``SecurityBase``.
            FastAPI's dependency stays the authorization authority; the
            provider verifies only to decide the challenge. HTTP transport
            only (in-memory clients bypass ASGI). Default False: with an
            ``auth=`` provider and no ``selective_auth``, the whole endpoint
            needs a token as before.
        name_from: ``tools`` mode only — the vocabulary tool names start
            from: ``"function"`` (default; the endpoint function name,
            i.e. the GraphQL field name), ``"operation_id"`` (the OpenAPI
            operationId when the route declares one, function name
            otherwise), or a callable ``(RouteInfo) -> str``. It feeds the
            first rung of the collision ladder; collisions still escalate
            by domain prefix, then method + path. fastapi_mcp migration:
            ``"operation_id"`` reproduces its ``list_notes_notes_get``-style
            names. Ignored in ``graphql``/``progressive`` (no tool per
            route). An unknown value fails at construction.
        max_selection_depth: ``tools`` mode only — how many nested object
            levels the default ``fields`` selection expands below the
            field. ``None`` (default) derives it per tool from ``max_depth``
            and the tool's domain depth so the generated document always
            fits the depth guard. A type deeper than the budget is never
            returned partially: the call is refused with a message naming
            ``fields``, ``max_selection_depth`` and ``max_depth`` (and the
            tool's ``fields`` argument is advertised as required). A
            recursive type is not a cut — its default selection expands
            one level of scalar subfields, and the route returns the whole
            subtree (the shape repeats to the data's depth). The
            output/input schema walks use the same budget and describe a
            capped object as such instead of as an unconstrained object.
        extra_headers: Server-side header hook, ``(HeaderContext) -> headers``
            (sync or async), run once PER ROUTE CALL inside the resolver —
            concurrent sibling fields never share a result. Its output is
            merged OVER the passthrough headers (the hook wins) and is NOT
            filtered through ``passthrough_headers``: by design, it is the
            trusted side of the boundary — the place for server-owned
            headers (provenance, tenant) and credentials the server
            resolves (token exchange, e.g. an upstream token for the
            verified ``ctx.access_token``). ``HeaderContext`` carries the
            route, EVERY inbound header (lowercase names), the passthrough
            subset and fastmcp's verified access token (``None`` without an
            auth provider or HTTP request). Protocol headers
            (``content-type`` / ``accept``) are refused as on the passthrough
            side. A raising hook fails that field only. Applies to every
            mode (tools mode runs the same resolvers).
    """

    def __init__(
        self,
        app: FastAPI,
        *,
        name: str = "fastapi-mcp-neo API",
        instructions: str | None = None,
        include_tags: Sequence[str] | None = None,
        exclude_tags: Sequence[str] | None = None,
        allow_mutation: bool = True,
        mode: Literal["graphql", "progressive", "tools"] = "graphql",
        include_hidden: bool = False,
        exclude_deprecated: bool = False,
        progressive_threshold: int = PROGRESSIVE_THRESHOLD,
        passthrough_headers: Sequence[str] | None = None,
        auth: Any | None = None,
        request_timeout: float | None = 30.0,
        max_concurrency: int | None = 16,
        max_depth: int | None = 10,
        document_cache_size: int = 128,
        selective_auth: bool = False,
        name_from: NameFrom = "function",
        max_selection_depth: int | None = None,
        extra_headers: ExtraHeaders | None = None,
        custom_scalars: Mapping[Any, GraphQLScalarType] | None = None,
    ) -> None:
        if max_selection_depth is not None and max_selection_depth < 1:
            raise GQLMCPConfigError(
                f"max_selection_depth must be >= 1, got {max_selection_depth}"
            )
        if selective_auth and auth is None:
            raise GQLMCPConfigError(
                "selective_auth requires auth=... — there is no provider to issue "
                "the 401 challenge. Pass auth=<AuthProvider> or drop selective_auth."
            )
        self._selective_auth = selective_auth
        # Validated here, at construction, whatever the mode: an unknown
        # strategy is a typo, and a typo should fail before anything is built.
        from fastapi_mcp_neo.mcp.route_tools import tool_name_strategy

        self._name_from = name_from
        tool_name_strategy(name_from)  # raises on an unknown value
        self._max_selection_depth = max_selection_depth
        self._mode = mode
        self._instructions = instructions
        self._progressive_threshold = progressive_threshold
        self._handler = RouterGraphQLHandler(
            app,
            include_tags=include_tags,
            exclude_tags=exclude_tags,
            allow_mutation=allow_mutation,
            include_hidden=include_hidden,
            exclude_deprecated=exclude_deprecated,
            passthrough_headers=passthrough_headers,
            request_timeout=request_timeout,
            max_concurrency=max_concurrency,
            max_depth=max_depth,
            document_cache_size=document_cache_size,
            extra_headers=extra_headers,
            custom_scalars=custom_scalars,
        )
        self._resolved_mode = self._resolve_mode(mode)
        route_count = len(self._handler.routes)
        if (
            self._resolved_mode == "graphql"
            and route_count > self._progressive_threshold
        ):
            logger.warning(
                "Schema carries %d routes (> %d): graphql mode hands the whole "
                "SDL to the agent in one shot. Consider mode='progressive' "
                "(layered discovery, constant per-session cost) or mode='tools' "
                "with an include filter (per-tool permissions).",
                route_count,
                self._progressive_threshold,
            )
        if self._resolved_mode == "tools" and route_count > TOOLS_THRESHOLD:
            logger.warning(
                "Schema carries %d routes (> %d): tools mode registers one "
                "tool per route, so the catalog grows linearly (~250 tokens "
                "per route measured). Consider mode='progressive' (constant "
                "per-session cost) or narrowing with include_tags to a "
                "curated subset — per-tool permissions work best on small, "
                "deliberate selections.",
                route_count,
                TOOLS_THRESHOLD,
            )
        self._domains = DomainRegistry(self._handler.routes)
        if selective_auth:
            protected = sum(1 for r in self._handler.routes if r.requires_auth)
            if protected == 0:
                logger.warning(
                    "selective_auth=True but no route carries a security dependency: "
                    "nothing will be challenged. Protected routes need a SecurityBase "
                    "dependency (Security(...) or Depends(HTTPBearer()...)), the same "
                    "signal OpenAPI's security: field uses."
                )
        self._mcp = self._build_mcp(name, allow_mutation, auth, instructions)

    def _resolve_mode(
        self,
        mode: Literal["graphql", "progressive", "tools"],
    ) -> Literal["graphql", "progressive", "tools"]:
        if mode not in ("graphql", "progressive", "tools"):
            raise GQLMCPConfigError(
                f"unknown mode {mode!r}: expected 'graphql', 'progressive', "
                "'tools'"
            )
        return mode

    @property
    def resolved_mode(self) -> Literal["graphql", "progressive", "tools"]:
        """The mode actually in effect (always one of the three)."""
        return self._resolved_mode

    def _build_mcp(
        self,
        name: str,
        allow_mutation: bool,
        auth: Any | None = None,
        instructions: str | None = None,
    ) -> Any:
        # fastmcp is an optional extra; import lazily like nexusx does.
        from fastmcp import FastMCP

        if self._resolved_mode == "tools" and instructions is None:
            instructions = _TOOLS_DEFAULT_INSTRUCTIONS
        if self._selective_auth:
            from fastapi_mcp_neo.mcp.selective_auth import (
                build_selective_mcp,
                document_gate,
                tools_mode_gate,
            )

            gate = (
                tools_mode_gate(self._handler, self._name_from)
                if self._resolved_mode == "tools"
                else document_gate(self._handler)
            )
            mcp = build_selective_mcp(
                name=name, auth=auth, instructions=instructions, is_protected=gate
            )
        else:
            mcp = FastMCP(name, auth=auth, instructions=instructions)
        if self._resolved_mode == "tools":
            from fastapi_mcp_neo.mcp.route_tools import plan_route_tools, register_route_tools

            # One plan for the gate's protected-name set and registration.
            plan = plan_route_tools(self._handler, name_from=self._name_from)
            register_route_tools(
                mcp,
                self._handler,
                allow_mutation=allow_mutation,
                plan=plan,
                max_selection_depth=self._max_selection_depth,
            )
        elif self._resolved_mode == "progressive":
            from fastapi_mcp_neo.mcp.progressive_tools import register_progressive_tools

            register_progressive_tools(
                mcp, self._handler, self._domains, allow_mutation=allow_mutation
            )
        else:
            register_graphql_tools(mcp, self._handler, allow_mutation=allow_mutation)
        return mcp

    @property
    def handler(self) -> RouterGraphQLHandler:
        return self._handler

    @property
    def domains(self) -> DomainRegistry:
        return self._domains

    @property
    def mcp(self) -> Any:
        return self._mcp

    def run(
        self, *, host: str = "127.0.0.1", port: int = 8000, stateless_http: bool = False
    ) -> None:
        """Run the MCP server over streamable HTTP.

        HTTP is the only transport: the wrapped app is a service whose routes
        speak HTTP, and per-caller credential passthrough needs the HTTP
        request context that stdio has no notion of. Use ``mount_to`` to
        serve MCP on the app's own port instead of opening a second one.

        ``stateless_http=True`` runs one transport per request (no session
        affinity): safe behind multi-worker deployments and non-sticky load
        balancers, at the cost of per-request session setup.
        """
        self._mcp.run(
            transport="http", host=host, port=port, stateless_http=stateless_http
        )

    def mount_to(
        self,
        app: FastAPI,
        path: str = "/mcp",
        *,
        auth_at_root: bool = False,
        stateless_http: bool = False,
    ) -> None:
        """Mount the MCP server into a FastAPI app (streamable HTTP).

        The endpoint is served at ``{path}/`` — e.g. ``/mcp/`` by default.
        Mounting into the SAME app that fastapi-mcp-neo wraps disables the invoker's
        lifespan management (the app's own uvicorn lifespan drives it once).
        Mounting into a different app leaves it managed, but that app will not
        run the wrapped app's startup hooks — prefer mounting into the same app.

        ``auth_at_root`` (requires ``auth=``): serve the MCP endpoint at
        ``path`` but host the auth provider's routes — OAuth endpoints,
        consent page, ``/.well-known/*`` discovery — at the host app's ROOT
        instead of under the mount. Use this when the upstream IdP's
        registered callback lives at the root domain (e.g. reusing an OAuth
        app whose callback is ``/auth/callback`` via a ``redirect_path``
        subdirectory).

        ``stateless_http=True`` runs one transport per request (no session
        affinity): the right mode when several workers / pods serve the
        mount behind a non-sticky load balancer — stateful streamable HTTP
        sessions otherwise 404 when a request lands on a worker that did
        not create them.
        """
        if auth_at_root and getattr(self._mcp, "auth", None) is None:
            raise GQLMCPConfigError(
                "auth_at_root requires FastAPIMCP(..., auth=...) — no auth provider set"
            )
        if auth_at_root:
            http_app = self._mcp.http_app(path=path, stateless_http=stateless_http)
            if app is self._handler.invoker.app:
                self._handler.invoker.disable_lifespan_management()
            else:
                logger.warning(
                    "Mounting fastapi-mcp-neo into a different app than the one it wraps: "
                    "the wrapped app's lifespan events will not fire unless "
                    "something else runs them."
                )
            _compose_lifespan(app, http_app)
            # No Mount("") here: it is a catch-all, so any host route added
            # AFTER this call would silently 404 behind it. Instead, splice
            # the routes (appended last — host routes keep precedence) and
            # copy the sub-app's whole middleware stack.
            #
            # fastmcp private surface this relies on — VERIFY EACH on any
            # fastmcp major bump (pyproject pins <5 for exactly this):
            #   1. http_app.routes carrying a per-route RequireAuthMiddleware
            #      guard on the MCP endpoint;
            #   2. app-level AuthenticationMiddleware (verify_token setting
            #      scope["user"]) on the sub-app's user_middleware stack;
            #   3. RequestContextMiddleware (captures inbound headers so
            #      tool calls can forward them), also from user_middleware;
            #   4. auth.get_well_known_routes() returning re-exposable
            #      /.well-known/* routes.
            # Dropping any of these fails soft-but-visible: 401s, or
            # per-caller headers silently stop reaching the routes.
            for route in http_app.routes:
                app.router.routes.append(route)
            for middleware in getattr(http_app, "user_middleware", []):
                app.add_middleware(middleware.cls, **(middleware.kwargs or {}))
            return
        if app is self._handler.invoker.app:
            # Same app: its server lifespan already (or will) run; a second
            # LifespanManager would drive startup twice.
            self._handler.invoker.disable_lifespan_management()
        else:
            logger.warning(
                "Mounting fastapi-mcp-neo into a different app than the one it wraps: "
                "the wrapped app's lifespan events will not fire unless "
                "something else runs them."
            )
        # http_app's internal route defaults to "/mcp"; re-root it to "/" so the
        # mount path itself is the endpoint.
        http_app = self._mcp.http_app(path="/", stateless_http=stateless_http)
        # Starlette does NOT run lifespans of mounted sub-apps; fastmcp's
        # streamable HTTP session manager needs one, so compose it into the
        # host app's lifespan.
        _compose_lifespan(app, http_app)
        app.mount(path, http_app)
        # OAuth discovery (RFC 9728): the 401 challenge advertises the
        # protected-resource metadata at a HOST-ROOT well-known URL, but the
        # mount above shifts the auth routes under `path` — re-expose the
        # well-known ones at the root where clients expect them.
        auth = getattr(self._mcp, "auth", None)
        if auth is not None:
            existing = {getattr(r, "path", None) for r in app.router.routes}
            for route in auth.get_well_known_routes():
                if route.path not in existing:
                    app.router.routes.append(route)

