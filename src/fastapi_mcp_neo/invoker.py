"""Execute GraphQL field resolvers by calling FastAPI routes in-process.

Requests travel through the real ASGI app (httpx ``ASGITransport``), so
``Depends``/middleware/authentication behave exactly as they would over the
network. The app's lifespan is managed with ``asgi-lifespan`` — started lazily
on first use and held open until ``aclose()``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from enum import Enum
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import quote
from uuid import UUID

from asgi_lifespan import LifespanManager
from graphql import GraphQLError, GraphQLScalarType
from httpx import ASGITransport, AsyncClient, HTTPError, Response
from opentelemetry import trace

from fastapi_mcp_neo.asgi_response import BoundedASGITransport, ResponseTooLarge
from fastapi_mcp_neo.form_codec import FormCodec, FormCodecError
from fastapi_mcp_neo.response_codec import (
    ResponseCodec,
    ResponseCodecError,
    is_json_media_type,
    is_text_annotation,
)
from fastapi_mcp_neo.scanner import OutputKind, RouteInfo

logger = logging.getLogger(__name__)

_BASE_HEADERS: dict[str, str] = {"accept": "application/json"}


def _inject_trace_context(headers: dict[str, str]) -> None:
    """W3C trace context (traceparent/tracestate/baggage) into the request.

    Bridge-GENERATED, not caller-forwarded: it applies regardless of the
    passthrough_headers whitelist, and is a no-op without an SDK
    (opentelemetry-api defaults to a non-recording tracer). FastAPI >=
    0.142's native route spans extract it, so each route call nests under
    the calling span instead of landing as an orphan trace.
    """
    from opentelemetry.propagate import inject

    inject(headers)
_MAX_ERROR_BODY = 500
# Headers the invoker owns: the bridge always speaks JSON, and a forwarded
# value here would retype the request (content-type: text/plain + JSON body
# -> FastAPI 422). Refused even when whitelisted.
_PROTECTED_HEADERS = frozenset({"content-type", "accept"})


class GQLMCPRuntimeError(RuntimeError):
    """Raised when the invoker is used outside its lifecycle."""


@dataclass(frozen=True)
class RouteError:
    """One failed route call, handed to the ``error_mapper`` hook.

    ``status`` is the HTTP response status when a response exists (a 504 is
    reported for a timeout, ``None`` for transport failures and pre-dispatch
    errors such as a form-codec rejection). ``body`` is the decoded JSON body
    (or the text) when there was a response; it is already sanitized/truncated
    the same way the default message is. ``details`` carries the structured
    extras the bridge already attached (e.g. a codec error's fields);
    ``code``/``status`` are kept separate so the mapper sees them explicitly.
    """

    route: RouteInfo
    code: str
    message: str
    status: int | None = None
    body: Any = None
    headers: Mapping[str, str] = field(default_factory=dict)
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MappedError:
    """What an ``error_mapper`` returns: the GraphQL field error's message,
    code and extra extensions. ``None`` from the mapper keeps the bridge's
    default mapping."""

    message: str
    code: str
    details: Mapping[str, Any] = field(default_factory=dict)


#: ``(RouteError) -> MappedError | None`` (sync or async): the application's
#: error policy. ``None`` keeps the bridge's default mapping; returning a
#: ``MappedError`` replaces the message/code and extends the extensions.
ErrorMapper = Callable[
    [RouteError], MappedError | None | Awaitable[MappedError | None]
]


def _truncate_text(text: str, limit: int | None) -> str:
    """Visible truncation at ``limit`` UTF-8 bytes (``None``: unlimited)."""
    if limit is None:
        return text
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore") + "…"


@dataclass(frozen=True)
class RequestPlan:
    """A materialized HTTP request, pure data for easy testing."""

    method: str
    path: str
    params: tuple[tuple[str, str], ...]
    json_body: Any
    headers: dict[str, str]
    # A form codec's body (multipart, …): raw bytes with their own content
    # type; the invoker sends them verbatim and sets no content-type of its own.
    content: bytes | None = None
    content_type: str | None = None


@dataclass(frozen=True)
class InvocationContext:
    """Per-execution context threaded through graphql-core's ``context_value``.

    graphql() has no native per-call header concept; context_value is the
    standard side channel. Carrying headers here keeps the once-built schema
    reusable across concurrent executions with different callers (instance
    state would race, a module ContextVar would be implicit and untestable).
    """

    headers: Mapping[str, str] | None = None
    response_sink: Callable[[Response], None] | None = None


def filter_passthrough_headers(
    headers: Mapping[str, str], allowed: Collection[str]
) -> dict[str, str]:
    """Keep only whitelisted header names, normalized to lowercase.

    This is the security boundary between untrusted caller headers and the
    wrapped app: a name not in ``allowed`` never reaches a route, so an MCP
    client cannot smuggle internal headers (x-internal-token and friends).
    Matching is case-insensitive on both sides — HTTP/2 lowercases all field
    names, and user config may not. Protocol headers (``content-type`` /
    ``accept``) are always refused, whitelist or not: the invoker owns them,
    and a forwarded value would retype the JSON body request.
    """
    allowed_lower = {h.strip().lower() for h in allowed} - _PROTECTED_HEADERS
    return {k.lower(): v for k, v in headers.items() if k.lower() in allowed_lower}


@dataclass(frozen=True)
class HeaderContext:
    """What the ``extra_headers`` hook sees for one route call.

    ``inbound`` is EVERY inbound HTTP header (lowercase names) — not the
    whitelisted subset: the hook is the trusted side of the boundary and may
    read what it wants. ``passthrough`` is the subset that passed
    ``passthrough_headers`` (what the caller may forward). ``access_token``
    is the token fastmcp's auth provider verified for this request, when a
    provider is configured and the request carried a valid one. Without an
    HTTP request (in-memory clients, direct ``graphql()`` on the schema)
    ``inbound`` and ``passthrough`` are empty and ``access_token`` is None.
    """

    route: RouteInfo
    inbound: Mapping[str, str]
    passthrough: Mapping[str, str]
    access_token: Any = None


#: ``(HeaderContext) -> headers`` (sync or async). The result is merged OVER
#: the passthrough headers with names lowercased — the hook always wins.
ExtraHeaders = Callable[[HeaderContext], Mapping[str, str] | Awaitable[Mapping[str, str]]]


def _request_context() -> tuple[dict[str, str], Any]:
    """(all inbound headers, verified access token) from fastmcp's request
    context; ``({}, None)`` without fastmcp or without an HTTP request."""
    try:
        from fastmcp.server.dependencies import get_access_token, get_http_headers
    except ImportError:  # pragma: no cover - fastmcp is an optional extra
        return {}, None
    return get_http_headers(include_all=True), get_access_token()


async def resolve_extra_headers(
    hook: ExtraHeaders, route: RouteInfo, passthrough: Mapping[str, str] | None
) -> dict[str, str]:
    """Run the ``extra_headers`` hook for one route call and merge.

    Order: passthrough first, hook over it (``base < passthrough < hook`` is
    finished in ``build_request``). The hook's output is NOT filtered through
    the passthrough whitelist — by design: ``filter_passthrough_headers`` is
    the untrusted side of the boundary, this is the trusted side, the
    place for server-owned headers (provenance, tenant) and credentials the
    server resolves (token exchange) — protocol headers (``content-type`` /
    ``accept``) excepted, refused as on the passthrough side. A raising hook
    fails THAT field only (a GraphQL field error with the route named),
    never the whole document.
    """
    inbound, access_token = _request_context()
    ctx = HeaderContext(
        route=route,
        inbound=inbound,
        passthrough=dict(passthrough or {}),
        access_token=access_token,
    )
    try:
        result = hook(ctx)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:  # the hook is application code: name the route
        raise GQLMCPRuntimeError(
            f"extra_headers hook failed for {route.method} {route.path}: {exc}"
        ) from exc
    if not isinstance(result, Mapping):
        raise GQLMCPRuntimeError(
            f"extra_headers hook for {route.method} {route.path} returned "
            f"{type(result).__name__}, expected a mapping of header names to values"
        )
    merged = {k.lower(): v for k, v in (passthrough or {}).items()}
    # Protocol headers are refused here exactly as on the passthrough side:
    # the invoker owns them, and a hook value would retype the JSON request.
    merged.update(
        {
            str(k).lower(): str(v)
            for k, v in result.items()
            if str(k).lower() not in _PROTECTED_HEADERS
        }
    )
    return merged


def build_request(
    route: RouteInfo,
    kwargs: Mapping[str, Any],
    extra_headers: Mapping[str, str] | None = None,
    custom_scalars: Mapping[Any, GraphQLScalarType] | None = None,
    form_codec: FormCodec | None = None,
) -> RequestPlan:
    """Translate GraphQL resolver kwargs into an HTTP request plan."""
    path_values: dict[str, Any] = {}
    for param in route.path_params:
        value = kwargs.get(param.name, param.default)
        rendered = _render_param(value, custom_scalars)
        if rendered is None:
            raise GraphQLError(
                f"Missing required path parameter '{param.name}' "
                f"for {route.method} {route.path}",
                extensions={"code": "BAD_REQUEST"},
            )
        # The path template holds the raw function-arg name, not any alias.
        # Starlette's convertor to_string() returns values RAW (no percent-
        # encoding), and httpx re-parses the assembled path as a URL — a
        # literal '?'/'#' in a value would start the query/fragment and
        # silently truncate it. Encode here so metacharacters stay inside
        # the segment; httpx decodes into scope["path"] and the route
        # receives the original value (tests/integration/
        # test_path_param_metachars.py).
        path_values[param.raw_name] = quote(str(rendered), safe="")

    # Let Starlette render the URL from its own route definition: it owns the
    # template syntax (path convertors like {id:int} / {p:path}) and the
    # per-convertor value encoding, so no string surgery on route.path here.
    try:
        url = route.route.url_path_for(route.field_name, **path_values)
    except AssertionError as exc:  # convertor rejects the value (e.g. int < 0)
        raise GraphQLError(
            f"Invalid path parameter for {route.method} {route.path}: {exc}",
            extensions={"code": "BAD_REQUEST"},
        ) from exc
    if url is None:  # pragma: no cover - param names come from the same route
        raise GraphQLError(
            f"Route {route.method} {route.path} rejected its path parameters",
            extensions={"code": "BAD_REQUEST"},
        )
    path = str(url)

    params: list[tuple[str, str]] = []

    for param in route.query_params:
        value = kwargs.get(param.name, param.default)
        rendered = _render_param(value, custom_scalars)
        if rendered is None:
            continue  # optional params are simply not sent
        if isinstance(rendered, list):
            params.extend((param.name, str(item)) for item in rendered)
        else:
            params.append((param.name, str(rendered)))

    json_body: Any = None
    if route.body_params:
        if any(p.embed for p in route.body_params):
            json_body = {p.name: kwargs.get(p.name) for p in route.body_params}
        else:
            json_body = kwargs.get(route.body_params[0].name)
        # The custom scalars' parse_value produces typed Python objects
        # (Decimal/UUID/datetime...) inside resolver kwargs; json.dumps cannot
        # encode them. Query/path params are already stringified by
        # _render_param — the body (and anything under it, e.g. variables)
        # gets the same wire conversion here.
        json_body = _json_safe(json_body, custom_scalars)

    content: bytes | None = None
    content_type: str | None = None
    if route.form_params:
        # Form/File route: the codec owns the body AND the content type
        # (multipart boundary, or whatever format it chose). Path, query,
        # header parameters and the header layers below are still the
        # bridge's. A FormCodecError never reaches the route.
        if form_codec is None:  # pragma: no cover - scanner gates this at scan time
            raise GQLMCPRuntimeError(
                f"{route.method} {route.path} has form parameters but no form codec"
            )
        try:
            content, content_type = form_codec.encode(route, kwargs)
        except FormCodecError as exc:
            raise GraphQLError(str(exc), extensions={"code": exc.code, **exc.details}) from exc
        if not isinstance(content, bytes) or not isinstance(content_type, str) or not content_type:
            # the codec broke the Protocol, not the caller's data
            raise GraphQLError(
                f"form codec for {route.method} {route.path} returned "
                f"{type(content).__name__} with content type {content_type!r}; "
                "expected (bytes, str)",
                extensions={"code": "BAD_ENCODING"},
            )
    headers = dict(_BASE_HEADERS)
    if content is not None:
        headers["content-type"] = str(content_type)  # validated non-empty above
    elif json_body is not None:
        headers["content-type"] = "application/json"
    # Required Header()/Cookie() parameters — the caller's arguments become
    # outbound headers (lowercase names: HTTP field names are case-insensitive
    # and FastAPI reads them so) and cookies (one `cookie` header, serialized
    # by http.cookies so values needing quotes get them). They sit BELOW the
    # passthrough/hook layer in build order: a colliding passthrough name is
    # a scan-time skip, and the extra_headers hook overriding one is the
    # server's intent.
    cookie_jar: dict[str, str] = {}
    for param in route.header_params:
        value = kwargs.get(param.name, param.default)
        rendered = _render_param(value, custom_scalars)
        if rendered is None:
            if param.required:
                raise GraphQLError(
                    f"Missing required {'cookie' if param.cookie else 'header'} "
                    f"parameter '{param.name}' for {route.method} {route.path}",
                    extensions={"code": "BAD_REQUEST"},
                )
            continue
        if param.cookie:
            cookie_jar[param.name] = str(rendered)
        else:
            headers[param.name.lower()] = str(rendered)
    if cookie_jar:
        headers["cookie"] = SimpleCookie(cookie_jar).output(header="", sep="; ").strip()
    if extra_headers:
        headers.update(dict(extra_headers))

    return RequestPlan(
        method=route.method,
        path=path,
        params=tuple(params),
        json_body=json_body if content is None else None,
        headers=headers,
        content=content,
        content_type=content_type,
    )


#: Sentinel: no custom scalar is registered for this value's type.
_NOT_WIRE = object()


def _custom_wire(value: Any, scalars: Mapping[Any, GraphQLScalarType] | None) -> Any:
    """The wire form of a custom-scalar value — what graphql-core's
    ``parse_value`` produced on the way IN — via that scalar's ``serialize``
    (exact type, then subclass). ``_NOT_WIRE`` when nothing is registered:
    the value is left to the built-in conversions (or json.dumps)."""
    if not scalars or value is None or isinstance(value, (str, int, float, bool)):
        return _NOT_WIRE
    scalar = scalars.get(type(value))
    if scalar is None:
        for base, candidate in scalars.items():
            if isinstance(base, type) and isinstance(value, base):
                scalar = candidate
                break
    return _NOT_WIRE if scalar is None else scalar.serialize(value)


def _json_safe(value: Any, scalars: Mapping[Any, GraphQLScalarType] | None = None) -> Any:
    """Convert typed scalar objects to their JSON wire forms, recursively.

    FastAPI/pydantic re-parses these strings on the receiving side, so the
    round trip is lossless for the app. Application scalars registered via
    ``custom_scalars`` take the same trip through their ``serialize``."""
    if isinstance(value, dict):
        return {k: _json_safe(v, scalars) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v, scalars) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime | date | dt_time):
        return value.isoformat()
    wire = _custom_wire(value, scalars)
    return value if wire is _NOT_WIRE else _json_safe(wire, scalars)


def _render_param(value: Any, scalars: Mapping[Any, GraphQLScalarType] | None = None) -> Any:
    if value is None:
        return None
    if isinstance(value, Enum):
        # str(Color.red) is "Color.red" — routes expect the VALUE; this is
        # the default-value path (scanner keeps the Python default object,
        # GraphQL arg defaults were normalized but the invoker reads RouteInfo)
        return value.value
    if isinstance(value, list):
        # Mixed lists drop their None items rather than stringifying them
        # ("None" as a query value is never what the caller meant); an
        # all-None list means "not provided" and is not sent at all.
        rendered = [r for r in (_render_param(v, scalars) for v in value) if r is not None]
        return rendered or None
    if isinstance(value, bool):
        return "true" if value else "false"
    wire = _custom_wire(value, scalars)
    return value if wire is _NOT_WIRE else wire


class RouteInvoker:
    """Calls routes through the ASGI app, managing its lifespan."""

    def __init__(
        self,
        app: Any,
        *,
        timeout: float | None = 30.0,
        manage_lifespan: bool = True,
        max_concurrency: int | None = 16,
        custom_scalars: Mapping[Any, GraphQLScalarType] | None = None,
        form_codec: FormCodec | None = None,
        response_codec: ResponseCodec | None = None,
        error_mapper: ErrorMapper | None = None,
        max_error_body_bytes: int | None = _MAX_ERROR_BODY,
        max_response_bytes: int | None = None,
    ) -> None:
        self._app = app
        self._timeout = timeout
        self._manage_lifespan = manage_lifespan
        # Application scalars (the same registry the TypeBuilder got): their
        # parse_value objects go back to the wire through serialize.
        self._custom_scalars = dict(custom_scalars or {})
        self._form_codec = form_codec
        self._response_codec = response_codec
        if error_mapper is not None and not callable(error_mapper):
            raise TypeError("error_mapper must be callable (RouteError) -> MappedError | None")
        self._error_mapper = error_mapper
        if max_error_body_bytes is not None and max_error_body_bytes < 0:
            raise ValueError("max_error_body_bytes must be >= 0, or None to disable truncation")
        self._max_error_body_bytes = max_error_body_bytes
        if max_response_bytes is not None and max_response_bytes < 1:
            raise ValueError("max_response_bytes must be >= 1, or None to disable the cap")
        self._max_response_bytes = max_response_bytes
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1, or None to disable")
        self._max_concurrency = max_concurrency
        # One slot per in-flight route call across ALL queries — the wrapped
        # app's upstream (DB, external APIs) is what needs protecting, so the
        # bound is invoker-global, not per-document.
        self._semaphore: asyncio.Semaphore | None = (
            asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None
        )
        self._client: AsyncClient | None = None
        self._lifespan: LifespanManager | None = None
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def app(self) -> Any:
        return self._app

    @property
    def manage_lifespan(self) -> bool:
        return self._manage_lifespan

    @property
    def timeout(self) -> float | None:
        return self._timeout

    @property
    def max_concurrency(self) -> int | None:
        return self._max_concurrency

    @property
    def error_mapper(self) -> ErrorMapper | None:
        return self._error_mapper

    @property
    def max_error_body_bytes(self) -> int | None:
        return self._max_error_body_bytes

    @property
    def max_response_bytes(self) -> int | None:
        return self._max_response_bytes

    def disable_lifespan_management(self) -> None:
        """Stop managing the app lifespan (when the host server runs it)."""
        self._manage_lifespan = False

    async def start(self) -> None:
        """Idempotently start the lifespan (when managed) and the HTTP client."""
        if self._closed:
            raise GQLMCPRuntimeError("RouteInvoker has been closed")
        if self._client is not None:
            return
        async with self._lock:
            if self._client is not None:
                return
            if self._manage_lifespan:
                # LifespanManager only drives startup/shutdown; requests always
                # go to the original app (it is not an ASGI wrapper).
                manager = LifespanManager(self._app)
                await manager.__aenter__()
                self._lifespan = manager
            self._client = AsyncClient(
                # Network parity for unhandled exceptions: a real server's
                # error middleware answers 500 "Internal Server Error" and
                # NEVER leaks the raw exception text; the default (True)
                # would propagate it straight into the GraphQL error
                # message. Pinned by TestUnhandledExceptions.
                transport=ASGITransport(
                    app=self._app,
                    # Network parity for unhandled exceptions: the app's
                    # error middleware answers 500 like a real server.
                    # NOTE debug=True servers embed the traceback in that
                    # 500 body (parity holds); the error MESSAGE is still
                    # sanitized below so the trace never reaches agents.
                    raise_app_exceptions=False,
                ) if self._max_response_bytes is None else BoundedASGITransport(
                    self._app, self._max_response_bytes
                ),
                base_url="http://fastapi-mcp-neo.local",
                timeout=self._timeout,
            )

    async def aclose(self) -> None:
        """Shut the client and lifespan down; the invoker is terminal afterwards."""
        self._closed = True
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._lifespan is not None:
            await self._lifespan.__aexit__(None, None, None)
            self._lifespan = None

    async def invoke(
        self,
        route: RouteInfo,
        kwargs: Mapping[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
        response_sink: Callable[[Response], None] | None = None,
    ) -> Any:
        """Execute a route and decode its response, or pass 2xx to a tool sink."""
        await self.start()
        client = self._client
        if client is None:  # pragma: no cover - start() guarantees a client
            raise GQLMCPRuntimeError("RouteInvoker failed to start")

        # Credentials ride exclusively in per-call headers (single identity
        # source: the caller). There is no server-side provider to merge.
        try:
            plan = build_request(
                route,
                kwargs,
                {str(k): str(v) for k, v in extra_headers.items()} if extra_headers else None,
                custom_scalars=self._custom_scalars,
                form_codec=self._form_codec,
            )
        except GraphQLError as exc:
            raise await self._map_graphql_error(route, exc) from exc
        _inject_trace_context(plan.headers)
        # Sibling GraphQL fields resolve concurrently, so one wide query is a
        # fan-out of route calls. The semaphore bounds that fan-out; it is
        # acquired INSIDE the timeout so queueing time counts against it (a
        # call stuck waiting for a slot must not outlive its own deadline).
        _t_queue = time.monotonic()

        async def call() -> Response:
            if self._semaphore is None:
                return await self._send(client, plan)
            async with self._semaphore:
                waited_ms = (time.monotonic() - _t_queue) * 1000
                if waited_ms >= 1.0:  # only when it actually queued
                    trace.get_current_span().add_event(
                        "route.queue", {"wait_ms": round(waited_ms, 2)}
                    )
                return await self._send(client, plan)

        # ASGITransport does NOT enforce httpx timeouts (in-process calls
        # bypass httpcore) — asyncio.wait_for is the actual enforcement.
        try:
            response = await asyncio.wait_for(call(), timeout=self._timeout)
        except asyncio.TimeoutError as exc:
            trace.get_current_span().add_event(
                "route.timeout", {"path": route.path, "timeout_s": self._timeout}
            )
            raise await self._bridge_error(
                RouteError(
                    route=route,
                    code="TIMEOUT",
                    message=f"{route.method} {route.path} timed out after {self._timeout}s",
                    status=504,
                )
            ) from exc
        except ResponseTooLarge as exc:
            raise await self._bridge_error(
                RouteError(
                    route=route,
                    code="RESPONSE_TOO_LARGE",
                    message=(
                        f"{route.method} {route.path} -> response exceeds "
                        f"max_response_bytes ({exc.limit} bytes)"
                    ),
                    status=exc.status,
                    headers=exc.headers,
                    details={"limit": exc.limit},
                )
            ) from exc
        except HTTPError as exc:
            raise await self._bridge_error(
                RouteError(
                    route=route,
                    code="TRANSPORT_ERROR",
                    message=f"{route.method} {route.path} -> transport error: {exc}",
                )
            ) from exc
        if response.status_code >= 500:
            # The exception behind this 500 was swallowed by the in-process
            # transport (network parity); without this line the server has
            # NO trace of it — worse diagnosability than running uvicorn.
            logger.error(
                "%s %s -> %s (unhandled route exception; the agent sees the "
                "sanitized message only)",
                route.method,
                route.path,
                response.status_code,
            )
        if response.status_code >= 300:
            raise await self._bridge_error(
                self._http_error_context(route, response)
            )
        if response_sink is not None:
            if response.extensions.get("neo_incomplete_body"):
                raise await self._bridge_error(RouteError(
                    route=route, code="INCOMPLETE_RESPONSE", status=502,
                    message=f"{route.method} {route.path} -> incomplete response body",
                ))
            response_sink(response)
            return None
        if route.output.kind is OutputKind.VOID:
            # "No response body" is the DECLARED contract (-> None / 204): the
            # field is a Boolean success flag and whatever body a route
            # attaches anyway is not looked at — never a serialization error.
            return None
        if route.output.codec:
            # The deployment's codec owns this field's value end to end.
            if self._response_codec is None:  # pragma: no cover - scanner gates this
                raise GQLMCPRuntimeError("response codec vanished after scan")
            try:
                return self._response_codec.decode(route, response)
            except ResponseCodecError as exc:
                raise await self._bridge_error(
                    RouteError(
                        route=route,
                        code=exc.code,
                        message=f"{route.method} {route.path}: {exc}",
                        status=response.status_code,
                        headers={str(k).lower(): v for k, v in response.headers.items()},
                        details=exc.details,
                    )
                ) from exc
        try:
            return _decode_body(route, response)
        except GraphQLError as exc:
            raise await self._map_graphql_error(route, exc) from exc

    async def _send(self, client: AsyncClient, plan: RequestPlan) -> Response:
        """Bound decoded bytes as well as the raw ASGI bytes."""
        limit = self._max_response_bytes
        async with client.stream(
            plan.method,
            plan.path,
            params=list(plan.params),
            json=plan.json_body,
            content=plan.content,
            headers=plan.headers,
        ) as response:
            headers = {str(k).lower(): v for k, v in response.headers.items()}
            if limit is None:
                await response.aread()
                return response
            declared = headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > limit:
                raise ResponseTooLarge(limit, response.status_code, headers)
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                if len(chunks) + len(chunk) > limit:
                    raise ResponseTooLarge(limit, response.status_code, headers)
                chunks.extend(chunk)
            # aiter_bytes already decoded the body; don't decode it again
            # when constructing the read response. Keep the original headers.
            buffered = Response(
                response.status_code, content=bytes(chunks),
                request=response.request, extensions=response.extensions,
            )
            buffered.headers = response.headers
            return buffered

    def _http_error_context(self, route: RouteInfo, response: Response) -> RouteError:
        """The default non-2xx error context: JSON body when the route sent
        JSON (safely sanitized 500s), text otherwise, visibly truncated at
        ``max_error_body_bytes``."""
        content_type = response.headers.get("content-type", "")
        body: Any = response.text
        if "application/json" in content_type:
            try:
                body = response.json()
            except ValueError:
                body = response.text
        rendered = str(body)
        if response.status_code >= 500 and "text/plain" in content_type:
            # debug=True servers answer 500 with an HTML/text traceback page
            # (network-parity); the trace must never reach the agent though —
            # reduce it to the generic line the non-debug server sends.
            rendered = "Internal Server Error"
            body = rendered
        rendered = _truncate_text(rendered, self._max_error_body_bytes)
        return RouteError(
            route=route,
            code=f"HTTP_{response.status_code}",
            message=f"{route.method} {route.path} -> {response.status_code}: {rendered}",
            status=response.status_code,
            body=body,
            headers={str(k).lower(): v for k, v in response.headers.items()},
        )

    async def _map_graphql_error(self, route: RouteInfo, exc: GraphQLError) -> GraphQLError:
        """Re-map a bridge-raised GraphQLError through ``error_mapper``."""
        extensions = dict(exc.extensions or {})
        code = str(extensions.pop("code", "INTERNAL_ERROR"))
        status = extensions.pop("http_status", None)
        return await self._bridge_error(
            RouteError(
                route=route,
                code=code,
                message=exc.message,
                status=status if isinstance(status, int) else None,
                details=extensions,
            )
        )

    async def _bridge_error(self, err: RouteError) -> GraphQLError:
        """Apply the deployment's ``error_mapper`` (if any) to one route
        failure and produce the GraphQL error graphql-core will surface."""
        mapped: MappedError | None = None
        if self._error_mapper is not None:
            try:
                result = self._error_mapper(err)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:
                return GraphQLError(
                    f"error_mapper failed for {err.route.method} {err.route.path}: {exc}",
                    extensions={"code": "ERROR_MAPPER_FAILED"},
                )
            if result is not None:
                if not isinstance(result, MappedError):
                    return GraphQLError(
                        f"error_mapper for {err.route.method} {err.route.path} returned "
                        f"{type(result).__name__}, expected MappedError or None",
                        extensions={"code": "ERROR_MAPPER_FAILED"},
                    )
                mapped = result
        message = mapped.message if mapped is not None else err.message
        code = mapped.code if mapped is not None else err.code
        details = dict(err.details)
        if mapped is not None:
            details.update(mapped.details)
        extensions: dict[str, Any] = {"code": code}
        if err.status is not None:
            extensions["http_status"] = err.status
        extensions.update(details)
        return GraphQLError(message, extensions=extensions)


def _declared_name(route: RouteInfo) -> str:
    annotation = route.response_annotation
    if annotation is Any:
        return "no response type"
    return getattr(annotation, "__name__", None) or str(annotation)


def _decode_body(route: RouteInfo, response: Response) -> Any:
    """The 2xx body of a bridge-typed field: JSON when the route answers
    JSON, the exact text when the field is a String and the route answers
    text — and otherwise an error naming both. Never a guess: the old
    ``{"_raw": text}`` wrapper corrupted binary bodies (UTF-8 decoding with
    replacement is unrecoverable) and produced a value no declared type
    could hold — a ``null`` object with a "non-nullable field" message, or a
    String field that rejected every call. A declared-vs-actual mismatch is
    the route's bug; the bridge makes it visible instead of papering over it.
    """
    if response.status_code == 204 or not response.content:
        return None  # bodyless: nothing to parse
    content_type = response.headers.get("content-type", "")
    if is_json_media_type(content_type):
        try:
            return response.json()
        except ValueError as exc:
            # A streaming response that raised mid-body answers 200
            # with a truncated payload (raise_app_exceptions=False
            # only covers pre-response failures) — surface it as a
            # route-contextual error, never a bare JSONDecodeError.
            raise GraphQLError(
                f"{route.method} {route.path} -> truncated response "
                f"body (stream failed mid-body): {exc}",
                extensions={"code": "INTERNAL_ERROR", "http_status": 502},
            ) from exc
    base = content_type.split(";", 1)[0].strip().lower()
    if base.startswith("text/") and is_text_annotation(route.response_annotation):
        return response.text
    raise GraphQLError(
        f"{route.method} {route.path} -> {response.status_code}: declared "
        f"{_declared_name(route)}, answered {base or 'no content type'} — return what "
        "the declaration says, or annotate the real response class "
        "(PlainTextResponse / FileResponse / Response) and install a response codec",
        extensions={
            "code": "RESPONSE_MEDIA_TYPE_MISMATCH",
            "http_status": response.status_code,
            "declared": _declared_name(route),
            "content_type": base or None,
        },
    )
