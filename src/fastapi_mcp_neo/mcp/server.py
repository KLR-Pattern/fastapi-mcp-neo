"""FastAPIMCP: the one-line MCP server over a FastAPI app."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from fastapi import FastAPI
from graphql import GraphQLScalarType

from fastapi_mcp_neo.domains import DomainRegistry
from fastapi_mcp_neo.form_codec import FormCodec
from fastapi_mcp_neo.handler import GQLMCPConfigError, RouterGraphQLHandler
from fastapi_mcp_neo.mcp.tools import register_graphql_tools
from fastapi_mcp_neo.mcp.transport import BridgeFastMCP
from fastapi_mcp_neo.response_codec import ResponseCodec
from fastapi_mcp_neo.tool_response import ToolResponseAdapter

logger = logging.getLogger(__name__)

# Route counts above which graphql/tools modes get startup warnings
# advising progressive disclosure — advisory only, never a silent mode
# switch: behavior must stay deterministic across environments. tools
# starts later on the curve: ~250 tok/route measured puts 50 routes at
# the catalog size where the constant-catalog modes take over.
PROGRESSIVE_THRESHOLD = 25
TOOLS_THRESHOLD = 50

if TYPE_CHECKING:
    from fastapi_mcp_neo.invoker import ErrorMapper, ExtraHeaders
    from fastapi_mcp_neo.mcp.route_tools import NameFrom, ResultEnvelope
    from fastapi_mcp_neo.policy import RoutePolicyFn
    from fastapi_mcp_neo.structure import StructureFolder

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
    Idempotent per sub-app object: composing the same sub-app twice into one
    host (a repeated ``mount_to`` of one built ``http_app``) would nest two
    lifespan runs — the "startup fires twice" class of bug.
    """
    from collections.abc import AsyncIterator
    from contextlib import AsyncExitStack, asynccontextmanager

    composed: set[int] = getattr(host.router.lifespan_context, "_fastapi_mcp_neo_composed", set())
    if id(sub_http_app) in composed:
        return
    host_lifespan = host.router.lifespan_context
    sub_lifespan = getattr(sub_http_app, "lifespan", None) or sub_http_app.router.lifespan_context

    @asynccontextmanager
    async def combined(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(host_lifespan(app))
            await stack.enter_async_context(sub_lifespan(app))
            yield

    combined._fastapi_mcp_neo_composed = composed | {id(sub_http_app)}  # type: ignore[attr-defined]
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
        custom_scalars: Application-registered GraphQL scalars,
            ``{python type or annotation: GraphQLScalarType}``, consulted
            before the built-in map — so a type the bridge would degrade to
            the JSON scalar (or skip) keeps its typing without forking
            ``type_builder``. Exact annotation first, then by subclass
            (register a base class once for a whole hierarchy). Structure
            (``Optional`` / collections / unions) is still decided by the
            bridge: a custom scalar never changes a field's shape. A scalar's
            ``parse_value`` object goes back to the wire through its
            ``serialize`` on the way to the route. pydantic's URL and email
            wrappers and constrained datetime classes are built in.
        fastmcp_kwargs: Extra constructor keyword arguments forwarded to the
            underlying ``fastmcp.FastMCP`` (``mask_error_details``, ``version``,
            ``website_url``, …). ``name`` / ``auth`` / ``instructions`` are the
            dedicated parameters above and win. Middleware can be added after
            construction with ``mcp.mcp.add_middleware(...)`` — before
            ``mount_to`` / ``run`` builds the transport, it is included.
        fastmcp_factory: ``(**kwargs) -> FastMCP`` building the underlying
            server yourself (a preconfigured subclass, say); it receives the
            kwargs the bridge would have passed. Must return a ``FastMCP``
            instance. Not combinable with ``selective_auth`` (that gate is
            installed on the bridge's own subclass).
        form_codec: Opt in to bridging routes with ``Form()`` / ``File()``
            parameters (skipped otherwise — which also keeps the wrapped
            app's OAuth token endpoint, ``OAuth2PasswordRequestForm``, out of
            the schema). A ``FormCodec`` decides, per parameter, what the
            GraphQL argument looks like (``argument_type(route, param)``, or
            ``None`` to decline the route) and, per call, turns the arguments
            into the request body (``encode(route, kwargs) -> (bytes,
            content_type)``); its ``FormCodecError`` becomes a structured
            field error before anything is dispatched. The bridge never
            decides a format, a limit, or which route may be exposed — the
            reference ``fastapi_mcp_neo.form_codecs.base64_uploads`` is an
            opt-in convention. Remember the transport caps the whole request
            body at 4 MiB by default (``mount_to(max_request_body_bytes=…)``
            raises it).
        response_codec: Opt in to bridging routes that answer something other
            than JSON — ``-> PlainTextResponse`` / ``FileResponse`` / a bare
            ``Response`` (skipped otherwise). A ``ResponseCodec`` says what
            the GraphQL field looks like (``output_type(route)``, or ``None``
            to decline the route) and turns each 2xx response into the
            field's value (``decode(route, response)``); its
            ``ResponseCodecError`` becomes a structured field error. The
            reference ``fastapi_mcp_neo.response_codecs.media_responses`` is
            an opt-in convention (text as ``String``, files as base64, a bare
            ``Response`` as a status/media envelope). Independently of the
            codec, a route whose answer does not match its declaration is an
            error naming both — never a mangled value.
        error_mapper: Application error policy for failed route calls,
            ``(RouteError) -> MappedError | None`` (sync or async). The
            default turns a non-2xx (now including 3xx) response into a
            GraphQL field error ``METHOD /path -> status: body`` with
            ``code=HTTP_<status>`` and ``http_status``; timeouts become
            ``TIMEOUT`` (504) and transport failures ``TRANSPORT_ERROR``.
            Returning ``None`` keeps that default; returning ``MappedError``
            replaces the message/code and extends the structured extensions
            (e.g. map a REST payload into domain error codes). ``RouteError``
            carries the route, code, status, decoded body, headers and any
            details the bridge already attached — including form/response
            codec errors.
        max_error_body_bytes: Visible truncation of a REST error body in the
            default error message, in UTF-8 bytes (default 500; ``None``
            keeps the full body; 0 leaves only the ellipsis). The default
            500-char behavior is unchanged for ASCII bodies. Server 500
            text/plain tracebacks are sanitized to the generic line before
            truncation and never reach the agent.
        max_response_bytes: Cap on raw ASGI response bytes (before the
            in-process transport buffers them) and on the decoded body
            (default ``None``). Exceeding it fails with
            ``RESPONSE_TOO_LARGE``; no partial content is returned. It does
            not limit what the app itself allocates or the final MCP envelope.
        errors_as_tool_error: ``graphql`` / ``progressive`` modes — when
            True, any GraphQL error (validation or field-level) is raised as
            fastmcp's ``ToolError`` so the MCP call returns
            ``isError=true`` instead of a successful tool result carrying an
            ``errors`` list. Default False preserves the JSON error/success
            envelope. In ``tools`` mode errors always ride isError.
        result_envelope: ``tools`` mode — what each route tool returns on
            success: ``"data"`` (default, ``{"data": payload}``),
            ``"direct"`` (the route payload itself, so consumers see the
            REST-shaped object without unwrapping), or a callable
            ``(RouteInfo, payload) -> output`` (sync or async). ``"direct"``
            advertises the field's own JSON schema as ``outputSchema`` when
            it is an object type (otherwise no output schema); a callable
            envelope advertises none. Ignored in ``graphql`` /
            ``progressive`` modes.
        openapi_extra_filter: A generic exposure predicate over each route's
            ``openapi_extra`` mapping, ``(extra) -> bool``. The mapping is the
            route's own ``openapi_extra`` overlaid with the non-standard
            (``x-*`` / extra) keys of the operation in the app's ROOT OpenAPI
            document (so ``app.openapi()`` post-processing is respected). The
            bridge never interprets a key: the deployment supplies the
            predicate with its own marker semantics (e.g. exclude when
            ``extra.get("x-my-marker") == "EXCLUDED"``). A route whose
            predicate returns False is excluded as a recorded skip
            (``excluded by openapi_extra_filter``), visible in readiness();
            the predicate raising fails construction with the route named.
            Metadata is also available on ``RouteInfo.openapi_extra``.
        route_policy: The unified per-route policy port,
            ``(RouteInfo) -> RoutePolicy | None`` (sync; called once per
            candidate route at construction). The callback lives on the
            deployment side and is the only place that knows application
            ``openapi_extra`` marker names/values — the bridge applies only
            the generic decisions: ``expose=False`` excludes the route
            (recorded in ``readiness()`` as ``excluded by route_policy``),
            ``tool_name`` overrides the tools-mode base name before the
            collision ladder, ``description`` replaces the GraphQL/tool
            description, ``annotations`` overlays MCP ``ToolAnnotations``
            fields on the method-derived defaults, and ``meta`` is passed
            through to the MCP tool's ``meta``. ``None`` keeps every
            default. Cannot be combined with ``openapi_extra_filter``
            (the narrow exposure-only predicate) — passing both raises
            ``GQLMCPConfigError``.
        structure: Explicit folders and route whitelist for ``graphql`` and
            ``progressive``. Replaces tag selection/layout and overrides
            ``allow_mutation``, ``include_hidden`` and ``exclude_deprecated``
            for listed routes. Cannot override exposure hooks or bridge
            capability checks. Folder descriptions appear in the SDL.
            Cannot be combined with ``include_tags`` or ``exclude_tags``.
        tool_response_adapters: Tools-only mapping of ``(METHOD, route.path)``
            to ``ToolResponseAdapter``. Holds one fully read 2xx response for
            an application callback before GraphQL output decoding. Requires
            ``max_response_bytes``; configured routes do not offer ``fields``.
        structured_tool_errors: Tools-only opt-in for returning route errors
            with MCP ``isError`` and ``structuredContent.code`` (and
            ``http_status`` when available), after ``error_mapper``.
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
        fastmcp_kwargs: Mapping[str, Any] | None = None,
        fastmcp_factory: Callable[..., Any] | None = None,
        form_codec: FormCodec | None = None,
        response_codec: ResponseCodec | None = None,
        error_mapper: ErrorMapper | None = None,
        max_error_body_bytes: int | None = 500,
        max_response_bytes: int | None = None,
        errors_as_tool_error: bool = False,
        result_envelope: ResultEnvelope = "data",
        openapi_extra_filter: Callable[[Mapping[str, Any]], bool] | None = None,
        route_policy: RoutePolicyFn | None = None,
        structure: Sequence[StructureFolder] | None = None,
        tool_response_adapters: Mapping[tuple[str, str], ToolResponseAdapter] | None = None,
        structured_tool_errors: bool = False,
    ) -> None:
        self._resolved_mode = self._resolve_mode(mode)
        self._tool_response_adapters = dict(tool_response_adapters or {})
        self._structured_tool_errors = structured_tool_errors
        if self._resolved_mode != "tools" and (
            self._tool_response_adapters or structured_tool_errors
        ):
            raise GQLMCPConfigError(
                "tool_response_adapters and structured_tool_errors require mode='tools'"
            )
        if self._tool_response_adapters and max_response_bytes is None:
            raise GQLMCPConfigError("tool_response_adapters require max_response_bytes")
        for address, adapter in self._tool_response_adapters.items():
            if not isinstance(adapter, ToolResponseAdapter) or not callable(adapter.adapt):
                raise GQLMCPConfigError(f"tool response adapter for {address!r} must be callable")
            schema = adapter.output_schema
            if schema is not None and (
                not isinstance(schema, dict) or schema.get("type") != "object"
            ):
                raise GQLMCPConfigError(
                    f"tool response output_schema for {address!r} must be an object schema"
                )
        if structure is not None and self._resolved_mode == "tools":
            raise GQLMCPConfigError("structure is only supported in graphql and progressive modes")
        if max_selection_depth is not None and max_selection_depth < 1:
            raise GQLMCPConfigError(
                f"max_selection_depth must be >= 1, got {max_selection_depth}"
            )
        if result_envelope not in ("data", "direct") and not callable(result_envelope):
            raise GQLMCPConfigError(
                f"unknown result_envelope {result_envelope!r}: expected 'data', "
                "'direct' or a callable (RouteInfo, payload) -> output"
            )
        self._errors_as_tool_error = errors_as_tool_error
        self._result_envelope = result_envelope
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
        if fastmcp_factory is not None and not callable(fastmcp_factory):
            raise GQLMCPConfigError("fastmcp_factory must be callable: (**kwargs) -> FastMCP")
        if fastmcp_factory is not None and selective_auth:
            raise GQLMCPConfigError(
                "fastmcp_factory cannot be combined with selective_auth=True: the "
                "selective gate is installed by overriding http_app() on the FastMCP "
                "subclass the bridge builds, which a custom factory would bypass. Use "
                "fastmcp_kwargs for constructor flags, or build the selective server "
                "yourself with fastapi_mcp_neo.mcp.selective_auth."
            )
        self._fastmcp_kwargs = dict(fastmcp_kwargs or {})
        self._fastmcp_factory = fastmcp_factory
        self._mounted: Any = None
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
            form_codec=form_codec,
            response_codec=response_codec,
            error_mapper=error_mapper,
            max_error_body_bytes=max_error_body_bytes,
            max_response_bytes=max_response_bytes,
            openapi_extra_filter=openapi_extra_filter,
            route_policy=route_policy,
            structure=structure,
            _native_tool_routes=frozenset(self._tool_response_adapters),
        )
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
        effective_mutation = (
            self._handler.schema.mutation_type is not None
            if structure is not None
            else allow_mutation
        )
        self._mcp = self._build_mcp(name, effective_mutation, auth, instructions)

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
            instructions = (
                "Each tool wraps one app route. Where the tool advertises a `fields` argument, "
                "pass a GraphQL selection set to receive only the fields you need. "
                "Other tools return native MCP results."
                if self._tool_response_adapters else _TOOLS_DEFAULT_INSTRUCTIONS
            )
        # Ours win over fastmcp_kwargs for the three dedicated parameters.
        kwargs: dict[str, Any] = {
            **self._fastmcp_kwargs,
            "name": name,
            "auth": auth,
            "instructions": instructions,
        }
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
            mcp = build_selective_mcp(is_protected=gate, **kwargs)
        elif self._fastmcp_factory is not None:
            mcp = self._fastmcp_factory(**kwargs)
            if not isinstance(mcp, FastMCP):
                raise GQLMCPConfigError(
                    "fastmcp_factory must return a fastmcp.FastMCP instance, got "
                    f"{type(mcp).__name__}"
                )
        else:
            mcp = BridgeFastMCP(**kwargs)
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
                result_envelope=self._result_envelope,
                response_adapters=self._tool_response_adapters,
                structured_errors=self._structured_tool_errors,
            )
        elif self._resolved_mode == "progressive":
            from fastapi_mcp_neo.mcp.progressive_tools import register_progressive_tools

            register_progressive_tools(
                mcp,
                self._handler,
                self._domains,
                allow_mutation=allow_mutation,
                errors_as_tool_error=self._errors_as_tool_error,
            )
        else:
            register_graphql_tools(
                mcp,
                self._handler,
                allow_mutation=allow_mutation,
                errors_as_tool_error=self._errors_as_tool_error,
            )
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
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8000,
        stateless_http: bool = False,
        json_response: bool = False,
        max_request_body_bytes: int | None = None,
    ) -> None:
        """Run the MCP server over streamable HTTP.

        HTTP is the only transport: the wrapped app is a service whose routes
        speak HTTP, and per-caller credential passthrough needs the HTTP
        request context that stdio has no notion of. Use ``mount_to`` to
        serve MCP on the app's own port instead of opening a second one.

        ``stateless_http=True`` runs one transport per request (no session
        affinity): safe behind multi-worker deployments and non-sticky load
        balancers, at the cost of per-request session setup.
        ``json_response=True`` answers POSTs with plain ``application/json``
        instead of SSE (GET streams and DELETE are unaffected).
        ``max_request_body_bytes`` raises the MCP SDK's whole-request body
        cap (4 MiB by default; see ``mount_to``).
        """
        self._mcp.run(
            transport="http",
            host=host,
            port=port,
            stateless_http=stateless_http,
            json_response=json_response,
            max_request_body_bytes=self._check_body_cap(max_request_body_bytes),
        )

    def _check_body_cap(self, limit: int | None) -> int | None:
        if limit is not None and self._fastmcp_factory is not None:
            raise GQLMCPConfigError(
                "max_request_body_bytes cannot be combined with fastmcp_factory: "
                "the cap is raised inside the bridge's own http_app() hook, which "
                "a custom factory bypasses. Raise it in your factory's http_app(), "
                "or use fastmcp_kwargs instead."
            )
        return limit

    def http_app(
        self,
        *,
        path: str = "/mcp",
        stateless_http: bool = False,
        json_response: bool = False,
        max_request_body_bytes: int | None = None,
    ) -> Any:
        """The configured streamable-HTTP ASGI app (what ``mount_to`` mounts
        and ``run`` serves), for integrating it yourself. Its lifespan must
        run for the session manager to work — ``lifespan()`` is that
        building block. ``path`` is the path the app expects to be served
        at (the internal route's path)."""
        return self._mcp.http_app(
            path=path,
            stateless_http=stateless_http,
            json_response=json_response,
            max_request_body_bytes=self._check_body_cap(max_request_body_bytes),
        )

    def lifespan(self, http_app: Any = None) -> Any:
        """``async with mcp.lifespan(): …`` — run ONLY the MCP sub-app's
        lifespan (startup, then shutdown on exit): the one ``mount_to`` most
        recently mounted by default, or the ``http_app`` it returned. For
        ``mount_to(…, compose_lifespan=False)``: the host's lifespan is left
        untouched, so an application with its own lifespan runner starts the
        mounted sub-app itself, exactly once. (A fresh ``http_app()`` would
        NOT do — it is a different sub-app from the mounted one.)"""
        from asgi_lifespan import LifespanManager

        app = http_app if http_app is not None else self._mounted
        if app is None:
            raise GQLMCPConfigError(
                "lifespan() needs the mounted sub-app: call mount_to(...) first, or "
                "pass the app it returned"
            )
        return LifespanManager(app)

    def mount_to(
        self,
        app: FastAPI,
        path: str = "/mcp",
        *,
        auth_at_root: bool = False,
        stateless_http: bool = False,
        json_response: bool = False,
        route_mode: Literal["mount", "route"] = "mount",
        compose_lifespan: bool = True,
        max_request_body_bytes: int | None = None,
    ) -> Any:
        """Mount the MCP server into a FastAPI app (streamable HTTP).

        Returns the streamable-HTTP sub-app that was mounted — the object
        whose lifespan ``compose_lifespan`` chains (or that you run yourself
        through ``lifespan(app)``).

        The endpoint is served at ``{path}/`` — e.g. ``/mcp/`` by default —
        except in ``route_mode="route"``, where it is served at ``{path}``
        exactly. Mounting into the SAME app that fastapi-mcp-neo wraps
        disables the invoker's lifespan management (the app's own uvicorn
        lifespan drives it once). Mounting into a different app leaves it
        managed, but that app will not run the wrapped app's startup hooks —
        prefer mounting into the same app.

        ``auth_at_root`` (requires ``auth=``): serve the MCP endpoint at
        ``path`` and host the auth provider's routes — OAuth endpoints,
        consent page, ``/.well-known/*`` discovery — at the host app's ROOT
        instead of under the mount. The endpoint is spliced as exact routes
        (see ``route_mode``). Use this when the upstream IdP's registered
        callback lives at the root domain (e.g. reusing an OAuth app whose
        callback is ``/auth/callback`` via a ``redirect_path`` subdirectory).

        ``stateless_http=True`` runs one transport per request (no session
        affinity): the right mode when several workers / pods serve the
        mount behind a non-sticky load balancer — stateful streamable HTTP
        sessions otherwise 404 when a request lands on a worker that did
        not create them. ``json_response=True`` answers POSTs with plain
        ``application/json`` instead of SSE.

        ``route_mode``: ``"mount"`` (default) is a Starlette ``Mount`` — a
        prefix, so everything under ``{path}/`` goes to the MCP sub-app and
        its 404/405s are the sub-app's, not your app's exception handlers.
        ``"route"`` registers ONE exact route at ``{path}``
        (GET/POST/DELETE) whose endpoint is the sub-app: the sub-app's own
        middleware stack (CORS, body limit, auth, the selective gate) still
        wraps every request, host routes keep precedence, and anything
        else under the prefix falls through to the host's handlers — the
        fit for services that already own their 404 shape or an exact
        ``/mcp`` route of their own.

        ``max_request_body_bytes`` raises the MCP SDK's cap on the WHOLE request
        body — 4 MiB by default (``DEFAULT_MAX_REQUEST_BODY_SIZE``), which
        bounds a base64 upload to roughly 3 MiB raw. fastmcp exposes no knob
        for it; the bridge re-wraps the session manager's limit middleware
        once the sub-app's lifespan has started. Not combinable with
        ``fastmcp_factory``.

        ``compose_lifespan=False`` leaves the host's lifespan untouched.
        Starlette never runs a mounted app's lifespan and fastmcp's session
        manager needs one, so by default the sub-app's lifespan is chained
        into the host's (idempotently). Turn it off when the host has its
        own lifespan management and run ``async with mcp.lifespan(): …``
        yourself — exactly once, on the returned sub-app.
        """
        if route_mode not in ("mount", "route"):
            raise GQLMCPConfigError(
                f"unknown route_mode {route_mode!r}: expected 'mount' or 'route'"
            )
        if auth_at_root and getattr(self._mcp, "auth", None) is None:
            raise GQLMCPConfigError(
                "auth_at_root requires FastAPIMCP(..., auth=...) — no auth provider set"
            )
        self._prepare_host(app)
        transport = {
            "stateless_http": stateless_http,
            "json_response": json_response,
            "max_request_body_bytes": self._check_body_cap(max_request_body_bytes),
        }
        if auth_at_root:
            http_app = self._mcp.http_app(path=path, **transport)
            if compose_lifespan:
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
            self._mounted = http_app
            return http_app
        if route_mode == "route":
            # The sub-app keeps its own path: a Route does not strip a
            # prefix (a Mount does), so build it at `path` and hand the whole
            # ASGI app over as the endpoint — Starlette dispatches ASGI-app
            # endpoints with the raw scope, running the sub-app's ENTIRE
            # middleware stack per request (fastmcp mounts its own
            # streamable endpoint exactly this way).
            from starlette.routing import Route

            http_app = self._mcp.http_app(path=path, **transport)
            if compose_lifespan:
                _compose_lifespan(app, http_app)
            app.router.routes.append(
                Route(
                    path,
                    endpoint=http_app,
                    methods=["GET", "POST", "DELETE"],
                    name="fastapi_mcp_neo",
                )
            )
            self._expose_well_known(app)
            self._mounted = http_app
            return http_app
        # http_app's internal route defaults to "/mcp"; re-root it to "/" so the
        # mount path itself is the endpoint (a Mount strips its prefix).
        http_app = self._mcp.http_app(path="/", **transport)
        # Starlette does NOT run lifespans of mounted sub-apps; fastmcp's
        # streamable HTTP session manager needs one, so compose it into the
        # host app's lifespan.
        if compose_lifespan:
            _compose_lifespan(app, http_app)
        app.mount(path, http_app)
        self._expose_well_known(app)
        self._mounted = http_app
        return http_app

    def _prepare_host(self, app: FastAPI) -> None:
        """Invoker lifespan policy for the host we are mounting into."""
        if app is self._handler.invoker.app:
            # Same app: its server lifespan already (will) run; a second
            # LifespanManager would drive startup twice.
            self._handler.invoker.disable_lifespan_management()
        else:
            logger.warning(
                "Mounting fastapi-mcp-neo into a different app than the one it wraps: "
                "the wrapped app's lifespan events will not fire unless "
                "something else runs them."
            )

    def _expose_well_known(self, app: FastAPI) -> None:
        """OAuth discovery (RFC 9728): the 401 challenge advertises the
        protected-resource metadata at a HOST-ROOT well-known URL, but the
        mount shifts the auth routes under `path` — re-expose the well-known
        ones at the root where clients expect them (never duplicated)."""
        auth = getattr(self._mcp, "auth", None)
        if auth is None:
            return
        existing = {getattr(r, "path", None) for r in app.router.routes}
        for route in auth.get_well_known_routes():
            if route.path not in existing:
                app.router.routes.append(route)
