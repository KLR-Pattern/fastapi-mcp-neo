"""Route tools: one MCP tool per GraphQL field — the from_openapi shape
with a typed soul.

Every tool is a projection of the SAME GraphQL contract the constant
catalog serves: the input schema derives from the field's GraphQL
argument types (InputObjectType fields included — the GraphQL schema is
the typing source, the codegen'd Python signature is only the execution
vessel), the output schema derives from the field's GraphQL type,
annotations derive from the HTTP method (GET -> readOnlyHint, writes ->
destructiveHint), and a ``fields`` argument gives per-tool projection
(``{ id title }`` instead of whole payloads).

Why this exists when the constant catalog already won the context war:
MCP's permission model is per-TOOL. Clients gate, approve and display
tools individually — a single ``graphql_query`` tool cannot be allowed
per route at the client layer. Curated subsets (include_tags) keep
the catalog small while restoring per-route client-side least privilege.
"""

from __future__ import annotations

import hashlib
import keyword
import logging
import re
import textwrap
from collections.abc import Callable, Mapping
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Literal

from graphql import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLType,
    Undefined,
    is_list_type,
    is_non_null_type,
)

from fastapi_mcp_neo.handler import GQLMCPConfigError, RouterGraphQLHandler
from fastapi_mcp_neo.mcp.errors import render_graphql_error as _render_error
from fastapi_mcp_neo.mcp.tools import DESTRUCTIVE, READ_ONLY, per_call_passthrough_headers
from fastapi_mcp_neo.tool_response import ToolResponseAdapter

if TYPE_CHECKING:
    from fastmcp.tools import ToolResult
    from httpx import Response

    from fastapi_mcp_neo.scanner import RouteInfo

logger = logging.getLogger(__name__)

# Signature default that means "the caller omitted this argument" —
# distinct from an explicit null, which reaches the route as None (the
# same distinction graphql mode makes between $x unset and $x: null).
_UNSET: Any = object()

# Selection/JSON-Schema walk cap when no depth budget can be derived (the
# handler's max_depth is None). With a max_depth, each tool's cap is
# derived from it — see plan_route_tools — so the default selection it
# generates always fits the document depth guard.
_FALLBACK_WALK_DEPTH = 10

# JSON-Schema fragment for an object the walk stopped at. Never bare: a bare
# {"type": "object"} reads as "any object" and hides that structure exists.
_CAPPED_OBJECT = "object deeper than the schema walk; select it explicitly via `fields`"
_RECURSIVE_OBJECT = "recursive type: the shape above repeats to the data's depth"

_PY_SCALARS = {"Int": "int", "Float": "float", "String": "str", "Boolean": "bool", "ID": "str"}
_JSON_SCALARS = {
    "Int": "integer",
    "Float": "number",
    "Boolean": "boolean",
    "String": "string",
    "ID": "string",
}


def _unwrap(t: GraphQLType) -> GraphQLType:
    while is_non_null_type(t) or is_list_type(t):
        t = t.of_type
    return t


def _py_annotation(t: GraphQLType, nullable: bool) -> str:
    """GraphQL type -> Python annotation string, for signature codegen."""
    if is_non_null_type(t):
        return _py_annotation(t.of_type, nullable=False)
    if is_list_type(t):
        ann = f"list[{_py_annotation(t.of_type, nullable=True)}]"
    else:
        base = _unwrap(t)
        if isinstance(base, GraphQLInputObjectType):
            ann = "dict[str, Any]"
        else:
            # custom scalars (Date/UUID/Decimal/JSON) and enums bridge as str
            ann = _PY_SCALARS.get(getattr(base, "name", ""), "str")
    return ann if not nullable else f"{ann} | None"


def _scalar_shape(t: GraphQLObjectType) -> str:
    """Selection of a type's non-object fields only — the one legal way to
    select a recursive type one level deep. Empty when the type has no
    scalar leaf (a pure object cycle: unselectable at any depth)."""
    leaves = [
        fname
        for fname, f in t.fields.items()
        if not isinstance(_unwrap(f.type), GraphQLObjectType)
    ]
    return "{ " + " ".join(leaves) + " }" if leaves else ""


def _full_selection(
    t: GraphQLType,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
    max_depth: int = _FALLBACK_WALK_DEPTH,
) -> tuple[str, bool]:
    """Default selection: every field, down to ``max_depth``.

    Returns ``(selection, complete)``. ``complete`` is False when a
    NON-recursive object was cut by the depth cap: the caller must then
    refuse the call rather than return a partial payload silently (the
    whole point of #18). A recursive repeat is not a cut — it expands one
    level of scalar subfields, which makes the route return the whole
    subtree (the selection shape repeats to the data's depth)."""
    base = _unwrap(t)
    if not isinstance(base, GraphQLObjectType):
        return "", True
    if base.name in seen:
        return _scalar_shape(base), True
    if depth >= max_depth:
        return "", False
    parts = []
    complete = True
    for fname, f in base.fields.items():
        sel, ok = _full_selection(f.type, depth + 1, seen | {base.name}, max_depth)
        complete = complete and ok  # a cut below makes this level partial too
        if sel:
            parts.append(f"{fname} {sel}")
        elif not isinstance(_unwrap(f.type), GraphQLObjectType):
            parts.append(fname)  # leaf: scalar/list/enum, no selection needed
        # else: object omitted (only the recursive-repeat-with-no-scalar case
        # reaches here with ok=True: unselectable at any depth)
    #
    # Empty parts => "" too: an all-capped level has no valid selection,
    # so the parent omits this object like any other capped one (a
    # truthy "{  }" here used to embed an invalid empty selection set).
    return ("{ " + " ".join(parts) + " }" if parts else ""), complete


def _selection_budget(
    handler: RouterGraphQLHandler,
    domain_path: tuple[str, ...],
    max_selection_depth: int | None,
) -> int:
    """Object levels the default selection may expand below the field.

    Explicit ``max_selection_depth`` is used as given. Otherwise the budget
    is what keeps the generated document inside the depth guard: the
    document is ``{ domain… { field { level 1 { … } } } }``, the guard counts
    the root selection set as depth 1, so N object levels fit iff
    ``N + 1 + len(domain_path) <= max_depth``. Without a ``max_depth`` the
    fallback constant applies."""
    if max_selection_depth is not None:
        return max_selection_depth
    if handler.max_depth is None:
        return _FALLBACK_WALK_DEPTH
    return max(handler.max_depth - 1 - len(domain_path), 1)


def _null_union(schema: dict[str, Any]) -> dict[str, Any]:
    """Nullable in GraphQL = value may be JSON null — the schema must say so."""
    return {"anyOf": [schema, {"type": "null"}]}


def _json_schema(
    t: GraphQLType,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
    max_depth: int = _FALLBACK_WALK_DEPTH,
) -> dict[str, Any]:
    """GraphQL output type -> JSON Schema (the tool's output_schema)."""
    if is_list_type(t):
        items = _json_schema(t.of_type, depth, seen, max_depth)
        if not is_non_null_type(t.of_type):
            items = _null_union(items)
        return {"type": "array", "items": items}
    if is_non_null_type(t):
        return _json_schema(t.of_type, depth, seen, max_depth)
    if isinstance(t, GraphQLEnumType):
        return {"type": "string", "enum": list(t.values.keys())}
    if isinstance(t, GraphQLScalarType):
        if t.name == "JSON":
            return {}  # any JSON
        return {"type": _JSON_SCALARS.get(t.name, "string")}
    if isinstance(t, GraphQLObjectType):
        if t.name in seen:
            return {"type": "object", "description": _RECURSIVE_OBJECT}
        if depth >= max_depth:
            return {"type": "object", "description": _CAPPED_OBJECT}
        props: dict[str, Any] = {}
        for fname, f in t.fields.items():
            schema = _json_schema(f.type, depth + 1, seen | {t.name}, max_depth)
            if not is_non_null_type(f.type):
                schema = _null_union(schema)
            props[fname] = schema
        # No "required" at any level: the fields projection returns subsets
        # of these shapes, and output_schema is static per tool — properties
        # describe what MAY come back, matching GraphQL selection semantics.
        return {"type": "object", "properties": props}
    return {}  # pragma: no cover - unions degrade to JSON before this point


def _input_json_schema(
    t: GraphQLType,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
    max_depth: int = _FALLBACK_WALK_DEPTH,
) -> dict[str, Any]:
    """GraphQL argument type -> JSON Schema for the tool's input.

    The mirror of _json_schema on the input side: GraphQLInputObjectType
    fields carry properties and requiredness, so body parameters stay
    typed (the signature's dict is only the execution vessel)."""
    if is_list_type(t):
        items = _input_json_schema(t.of_type, depth, seen, max_depth)
        if not is_non_null_type(t.of_type):
            items = _null_union(items)
        return {"type": "array", "items": items}
    if is_non_null_type(t):
        return _input_json_schema(t.of_type, depth, seen, max_depth)
    if isinstance(t, GraphQLEnumType):
        return {"type": "string", "enum": list(t.values.keys())}
    if isinstance(t, GraphQLScalarType):
        if t.name == "JSON":
            return {}
        return {"type": _JSON_SCALARS.get(t.name, "string")}
    if isinstance(t, GraphQLInputObjectType):
        if t.name in seen:
            return {"type": "object", "description": _RECURSIVE_OBJECT}
        if depth >= max_depth:
            return {"type": "object", "description": _CAPPED_OBJECT}
        props: dict[str, Any] = {}
        required: list[str] = []
        for fname, f in t.fields.items():
            schema = _input_json_schema(f.type, depth + 1, seen | {t.name}, max_depth)
            has_default = f.default_value is not Undefined
            if is_non_null_type(f.type) and not has_default:
                required.append(fname)
            else:
                schema = _null_union(schema)
                if has_default:
                    schema["default"] = f.default_value
            props[fname] = schema
        out: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out
    return {}  # pragma: no cover - unions degrade to JSON before this point


def _structured_tool_error(
    message: str, *, code: str, http_status: int | None = None
) -> ToolResult:
    from fastmcp.tools import ToolResult

    content: dict[str, Any] = {"code": code}
    if http_status is not None:
        content["http_status"] = http_status
    return ToolResult(content=message, structured_content=content, is_error=True)


def _register_field_tool(
    mcp: Any,
    handler: RouterGraphQLHandler,
    *,
    route: RouteInfo,
    domain_path: tuple[str, ...],
    field: Any,
    field_name: str,
    is_mutation: bool,
    max_depth: int,
    tool_name: str | None = None,
    result_envelope: ResultEnvelope = "data",
    response_adapter: ToolResponseAdapter | None = None,
    structured_errors: bool = False,
) -> None:
    from fastmcp.tools import FunctionTool, ToolResult

    arg_names = list(field.args)

    wrap = "".join(f"{seg} {{" for seg in domain_path)
    close = "}" * len(domain_path)
    # Immutable-schema-derived: compute once, close over it (review #9 —
    # this used to re-walk the type graph on every tool call).
    default_selection, complete = _full_selection(field.type, max_depth=max_depth)
    needs_selection = isinstance(_unwrap(field.type), GraphQLObjectType)
    # An object type whose every field chain hits the depth cap has no
    # valid default selection — such tools REQUIRE a `fields` argument
    # (marked required in the input schema) instead of failing at call
    # time with an opaque syntax error.
    requires_fields = needs_selection and not default_selection
    # A type deeper than the budget has a PARTIAL default selection. Returning
    # it would silently drop the deeper fields — refuse instead, with the
    # same `fields` remedy plus the knobs that raise the budget.
    incomplete_default = needs_selection and not complete
    fields_required = requires_fields or incomplete_default

    async def run(payload: dict[str, Any], *, fields: str | None = None) -> Any:
        from fastmcp.exceptions import ToolError

        # _UNSET = omitted (route default applies); an explicit null is a
        # VALUE and travels to the route, exactly like graphql mode.
        variables = {k: v for k, v in payload.items() if v is not _UNSET}
        missing = [
            a
            for a in arg_names
            if a not in variables
            and is_non_null_type(field.args[a].type)
            and field.args[a].default_value is Undefined
        ]
        if missing:
            message = f"missing required argument(s): {', '.join(missing)}"
            if structured_errors:
                return _structured_tool_error(message, code="INVALID_ARGUMENTS")
            raise ToolError(message)
        decls = ", ".join(f"${a}: {_sdl_type(field.args[a].type)}" for a in variables)
        args = ", ".join(f"{a}: ${a}" for a in variables)
        selection = (fields or "").strip()
        if not selection and requires_fields:
            raise ToolError(
                "this route's type has no fields within the selection "
                f"depth cap — pass `{proj_name}`, e.g. "
                "`{ <nested fields> }`"
            )
        if not selection and incomplete_default:
            raise ToolError(
                f"this route's type is deeper than the default selection "
                f"expands ({max_depth} object level(s)): omitting "
                f"`{proj_name}` would return a partial payload. Pass "
                f"`{proj_name}` with the nested fields you need, or raise "
                "max_selection_depth / max_depth on FastAPIMCP."
            )
        if not selection:
            selection = default_selection
        op = "mutation" if is_mutation else "query"
        header = f"{op}({decls})" if decls else op
        field_call = f"{field_name}({args})" if args else field_name
        document = f"{header}{{{wrap}{field_call} {selection}{close}}}"
        # Per-caller credentials, same as graphql mode's executor: the
        # caller's whitelisted headers ride this exact invocation (review
        # #2 — tools mode used to drop them, 401-ing every protected route).
        per_call = per_call_passthrough_headers(handler.passthrough_headers)
        responses: list[Response] = []
        result = await handler.execute(
            document, variables=variables or None, headers=per_call,
            _response_sink=responses.append if response_adapter is not None else None,
        )
        errors = result.get("errors")
        if errors:
            message = "; ".join(_render_error(e) for e in errors)
            if structured_errors:
                extensions = errors[0].get("extensions") or {}
                code = extensions.get("code")
                status = extensions.get("http_status")
                return _structured_tool_error(
                    message,
                    code=code if isinstance(code, str) and code else "TOOL_EXECUTION_ERROR",
                    http_status=status if type(status) is int else None,
                )
            raise ToolError(message)
        if response_adapter is not None:
            try:
                adapted = response_adapter.adapt(route, responses[0])
                if isawaitable(adapted):
                    adapted = await adapted
                if not isinstance(adapted, ToolResult):
                    raise TypeError("tool response adapter must return ToolResult")
            except Exception:
                logger.exception("Tool response adapter failed for %s %s", route.method, route.path)
                message = "Tool response adapter failed."
                if structured_errors:
                    return _structured_tool_error(message, code="TOOL_RESPONSE_ADAPTER_FAILED")
                raise ToolError(message) from None
            return adapted
        data: Any = result.get("data") or {}
        for seg in domain_path:
            data = (data or {}).get(seg, {})
        data = (data or {}).get(field_name)
        if result_envelope == "direct":
            return data
        if callable(result_envelope):
            out = result_envelope(route, data)
            if isawaitable(out):
                out = await out
            return out
        return {"data": data}

    # A real route param named `fields` (sparse-fieldsets convention)
    # would collide with the projection parameter — ours moves aside.
    # (fastmcp binds arguments by signature, so the signature must carry
    # the REAL names; non-identifier names are skipped at registration.)
    proj_name = "select" if "fields" in arg_names else "fields"

    lines = [f"async def {field_name}("]
    for arg_name in arg_names:
        ann = _py_annotation(field.args[arg_name].type, nullable=True)
        lines.append(f"    {arg_name}: {ann} = _UNSET,")
    if response_adapter is None:
        lines.append(f"    {proj_name}: str | None = None,")
    if response_adapter is None and not structured_errors:
        lines.append(") -> dict:")
    else:
        lines.append("):")
    body = "{" + ", ".join(f'"{a}": {a}' for a in arg_names) + "}"
    projection = f", fields={proj_name}" if response_adapter is None else ""
    lines.append(f"    return await run({body}{projection})")
    src = textwrap.dedent("\n".join(lines))
    ns: dict[str, Any] = {"Any": Any, "run": run, "_UNSET": _UNSET}
    exec(compile(src, f"<route-tools:{field_name}>", "exec"), ns)  # noqa: S102 - generated from the schema
    fn: Callable[..., Any] = ns[field_name]

    # Each tool presents itself as a standalone GraphQL entry: typed args
    # ARE the field's arguments, ``fields`` IS the selection set. The
    # one-line signature suffices — a full operation document was tried
    # and dropped: it repeated what output_schema and the typed args
    # already say (~27% of the catalog, zero information gain).
    sdl_args = ", ".join(f"{a}: {_sdl_type(field.args[a].type)}" for a in arg_names)
    signature = f"{field_name}({sdl_args}): {_sdl_type(field.type)}"
    source_description = route.description if response_adapter is not None else field.description
    description = (source_description or "").strip()
    parts = [description] if description else []
    if response_adapter is None:
        parts.append(f"GraphQL: `{signature}`")
        parts.append(
            f"`{proj_name}` (optional): pass `{ '{ id title }' }`-style "
            "selection to fetch only those fields — smaller responses. "
            "Omit for the full type."
        )
    description = "\n\n".join(parts)

    # MCP spec: output schemas must be object types — the default "data"
    # envelope wraps the field's type in {"data": ...}. "direct" advertises
    # the field's own schema only when it is an object (a scalar/list payload
    # cannot be described by an MCP output schema); a callable envelope's
    # shape is unknown, so no output schema is advertised.
    data_schema = _json_schema(field.type, max_depth=max_depth)
    output_schema: dict[str, Any] | None
    if response_adapter is not None:
        output_schema = response_adapter.output_schema
    elif result_envelope == "data":
        payload_schema = data_schema
        if not is_non_null_type(field.type):
            payload_schema = _null_union(payload_schema)
        output_schema = {
            "type": "object",
            "properties": {"data": payload_schema},
            "required": ["data"],
        }
    elif result_envelope == "direct":
        # MCP output schemas are object-typed; advertise the payload's shape
        # only when it is an object (a scalar/list payload gets no schema).
        output_schema = data_schema if data_schema.get("type") == "object" else None
    else:
        output_schema = None
    # The GraphQL-derived input schema (InputObjectType args keep their
    # field-level properties and requiredness; the projection arg rides
    # along) — passed to DIRECT FunctionTool construction, so there is no
    # signature derivation to discard afterwards.
    properties: dict[str, Any] = {
        proj_name: {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "default": None,
            "description": "Pass to fetch only these fields — e.g. "
            "`{ id title }` or nested `{ title author { name } }`; the "
            "response shrinks to the selection. Omit for the full type.",
        }
    }
    if response_adapter is not None:
        properties.clear()
    required_names: list[str] = []
    for arg_name in arg_names:
        arg = field.args[arg_name]
        schema = _input_json_schema(arg.type, max_depth=max_depth)
        has_default = arg.default_value is not Undefined
        if is_non_null_type(arg.type) and not has_default:
            required_names.append(arg_name)
        else:
            schema = _null_union(schema)
            if has_default:
                schema["default"] = arg.default_value
        properties[arg_name] = schema
    input_schema: dict[str, Any] = {"type": "object", "properties": properties}
    if fields_required:
        required_names.append(proj_name)
    if required_names:
        input_schema["required"] = required_names
    # Direct construction with the explicit schemas: no from_function,
    # no discarded per-route derivation, no private-field override.
    # (fastmcp's to_mcp_tool ALWAYS fills title via _default_title(name)
    # and meta via get_meta() on the wire — no None path; that ~9 tok/tool
    # is framework tax, not removable without fighting the converter.)
    base_annotations = DESTRUCTIVE if is_mutation else READ_ONLY
    if route.tool_annotations:
        from mcp.types import ToolAnnotations

        payload = base_annotations.model_dump()
        payload.update(route.tool_annotations)
        try:
            tool_annotations = ToolAnnotations(**payload)
        except Exception as exc:  # pragma: no cover - scanner validated the shape
            raise GQLMCPConfigError(
                f"invalid route_policy annotations for {route.method} {route.path}: {exc}"
            ) from exc
    else:
        tool_annotations = base_annotations
    tool = FunctionTool(
        fn=fn,
        name=tool_name or field_name,
        description=description,
        parameters=input_schema,
        annotations=tool_annotations,
        meta=dict(route.tool_meta) if route.tool_meta else None,
        output_schema=output_schema,
    )
    mcp.add_tool(tool)


def _sdl_type(t: GraphQLType) -> str:
    if is_non_null_type(t):
        return f"{_sdl_type(t.of_type)}!"
    if is_list_type(t):
        return f"[{_sdl_type(t.of_type)}]"
    return getattr(t, "name", "JSON")


# MCP hosts commonly cap tool names at 64 chars (n8n/openai rejected
# longer — tadata-org/fastapi_mcp#161); fastmcp itself accepts any length,
# so this is a compatibility bound, not a local rule.
_MAX_TOOL_NAME = 64


def _path_segments(path: str) -> list[str]:
    """'/users/{uid}' -> ['users', 'uid'] — sanitized, params unbraced."""
    segs = []
    for seg in path.split("/"):
        seg = re.sub(r"\W", "_", seg.strip("{}"))
        if seg:
            segs.append(seg)
    return segs


def _resolve_tool_names(
    entries: list[tuple[Any, Any, tuple[str, ...]]], base_of: ToolNameStrategy
) -> list[str]:
    """One tool name per entry, unique across the registry.

    Identity escalation ladder, per the route's own keys:
      1. base name (``base_of(route)``: function name, or operationId with
         ``name_from="operation_id"``) — the common case, zero pollution
      2. domain path + base name — resolves every schema-level collision
         (same-domain duplicates fail fast at scan, so real collisions are
         always cross-domain)
      3. base name + method + path — the canonical identity (method+path
         is the only globally unique key a route has)
      4. numeric suffix — pathological residue

    Names exceeding the host length bound are hash-truncated (deterministic,
    unique) with a warning — erroring would kill construction for a
    host-compatibility risk fastmcp itself does not enforce.
    """
    from collections import Counter

    bases = Counter(base_of(e[0]) for e in entries)
    used: set[str] = set()
    names: list[str] = []
    groups: dict[str, list[str]] = {}

    def _finalize(name: str, route: Any) -> str:
        if len(name) > _MAX_TOOL_NAME:
            digest = hashlib.sha1(name.encode()).hexdigest()[:6]
            name = f"{name[: _MAX_TOOL_NAME - 7]}_{digest}"
            logger.warning(
                "tools mode: name for %s %s exceeded the %d-char host "
                "bound; truncated to %r (unique via hash suffix)",
                route.method, route.path, _MAX_TOOL_NAME, name,
            )
        used.add(name)
        return name

    # Pass 1 — unambiguous function names take the bare name (and claim it
    # FIRST, so a ladder can never steal a unique name from its owner).
    resolved: dict[int, str] = {}
    for i, (route, _field, _dp) in enumerate(entries):
        if bases[base_of(route)] == 1:
            resolved[i] = _finalize(base_of(route), route)
    # Pass 2 — colliding groups skip level 1 symmetrically (no
    # first-comes-keeps-the-bare-name asymmetry) and escalate by identity.
    for i, (route, _field, domain_path) in enumerate(entries):
        base = base_of(route)
        if bases[base] == 1:
            continue
        groups.setdefault(base, [])
        candidates = []
        if domain_path:
            candidates.append("_".join(domain_path) + "_" + base)
        candidates.append(
            "_".join([base, route.method.lower(), *_path_segments(route.path)])
        )
        name = next((c for c in candidates if c not in used), None)
        n = 2
        while name is None:
            candidate = f"{candidates[-1]}_{n}"
            if candidate not in used:
                name = candidate
            n += 1
        resolved[i] = _finalize(name, route)
        groups[base].append(f"{route.method} {route.path} -> {name}")
    names = [resolved[i] for i in range(len(entries))]
    for base, members in groups.items():
        logger.warning(
            "tools mode: %d routes share the tool name base %r; tools "
            "disambiguated — %s", len(members), base, "; ".join(members),
        )
    return names


#: ``(RouteInfo) -> base tool name``: the first rung of the collision ladder.
ToolNameStrategy = Callable[["RouteInfo"], str]

#: tools-mode success envelope: ``"data"`` (default; ``{"data": payload}``),
#: ``"direct"`` (the route payload itself), or a callable
#: ``(RouteInfo, payload) -> output`` (sync or async).
ResultEnvelope = (
    Literal["data", "direct"]
    | Callable[["RouteInfo", Any], Any]
)

#: ``"function"`` (endpoint name, default) | ``"operation_id"`` (OpenAPI
#: operationId, function name when absent) | a callable over ``RouteInfo``.
NameFrom = Literal["function", "operation_id"] | ToolNameStrategy


def tool_name_strategy(name_from: NameFrom) -> ToolNameStrategy:
    """Resolve ``name_from`` to the strategy the ladder starts from.

    Raises ``GQLMCPConfigError`` for an unknown string — at construction,
    before any tool is planned."""
    if callable(name_from):
        return name_from
    if name_from == "function":
        return lambda route: route.field_name
    if name_from == "operation_id":
        # FastAPI stores operation_id only when the route declares one; the
        # function name is the documented fallback (no warning: absent is
        # the common case, not an error).
        return lambda route: route.operation_id or route.field_name
    raise GQLMCPConfigError(
        f"unknown name_from {name_from!r}: expected 'function', 'operation_id' "
        "or a callable (RouteInfo) -> str"
    )


#: One tools-mode tool before registration: (route, schema field, domain
#: path, resolved tool name). The single plan both ``register_route_tools``
#: and the selective-auth gate read, so the gate keys protected routes by
#: the FINAL tool name (collisions escalate names past the function name).
ToolPlan = list[tuple[Any, Any, tuple[str, ...], str]]


def plan_route_tools(
    handler: RouterGraphQLHandler, *, name_from: NameFrom = "function"
) -> ToolPlan:
    """Resolve every tool tools mode would register, without registering.

    ``name_from`` picks the base vocabulary (see ``tool_name_strategy``).
    Domain structure is INERT here (the agent never writes documents),
    so the plan iterates the ROUTE list and follows each route's domain
    path — already split on multi-segment tags at scan time ("iam:users"
    -> ("iam", "users")) — only to locate the field in the schema and wrap
    the internal document. The group tree's depth is irrelevant by
    construction."""
    schema: GraphQLSchema = handler.schema
    entries: list[tuple[Any, Any, tuple[str, ...]]] = []
    for route in handler.routes:
        root = schema.mutation_type if route.is_mutation else schema.query_type
        if root is None:  # pragma: no cover - the scanner gates mutations already
            continue
        # A multi-tag route lives under several domain paths in the schema;
        # tools mode is one-tool-per-route, so pick one (deterministic:
        # sorted first) purely to wrap the internal document.
        domain_path = sorted(route.domains)[0] if route.domains else ()
        node: Any = root
        for seg in domain_path:
            node = _unwrap(node.fields[seg].type)
        field = node.fields.get(route.field_name)
        if field is None:  # pragma: no cover - scanner and schema agree
            continue
        # fastmcp BINDS tool arguments by the signature (the overridden
        # parameters schema is advertisement only), so argument names must
        # be legal Python identifiers. Aliases only guarantee GraphQL-legal
        # names — Query(alias="from") is outside fastmcp's tool ABI. Skip
        # with a warning (degrade-and-notify); graphql mode still serves it.
        bad = [
            a
            for a in field.args
            if not a.isidentifier() or keyword.iskeyword(a)
        ]
        if bad:
            logger.warning(
                "tools mode skipped %s %s: argument name(s) %s are not "
                "valid Python identifiers (fastmcp binds arguments by "
                "signature); the route stays available in graphql/"
                "progressive mode",
                route.method,
                route.path,
                ", ".join(repr(a) for a in bad),
            )
            continue
        entries.append((route, field, domain_path))

    base_strategy = tool_name_strategy(name_from)
    names = _resolve_tool_names(
        entries,
        lambda route: route.tool_name_override or base_strategy(route),
    )
    return [
        (route, field, domain_path, name)
        for (route, field, domain_path), name in zip(entries, names, strict=False)
    ]


def register_route_tools(
    mcp: Any,
    handler: RouterGraphQLHandler,
    *,
    allow_mutation: bool = False,
    plan: ToolPlan | None = None,
    max_selection_depth: int | None = None,
    result_envelope: ResultEnvelope = "data",
    response_adapters: Mapping[tuple[str, str], ToolResponseAdapter] | None = None,
    structured_errors: bool = False,
) -> int:
    """Register one tool per route — the whole toolset of tools mode.

    ``plan`` (from ``plan_route_tools``) skips re-planning when the caller
    already resolved names (selective auth does). ``max_selection_depth``
    is each tool's default-selection budget; ``None`` derives it from the
    handler's ``max_depth`` and the tool's domain depth. Returns the number
    of tools registered."""
    if plan is None:
        plan = plan_route_tools(handler)
    adapters = response_adapters or {}
    for address in adapters:
        if sum((route.method, route.path) == address for route, *_ in plan) != 1:
            raise GQLMCPConfigError(
                f"tool response adapter must match exactly one exposed tool route: {address!r}"
            )
    for route, field, domain_path, tool_name in plan:
        _register_field_tool(
            mcp,
            handler,
            route=route,
            domain_path=domain_path,
            field=field,
            field_name=route.field_name,
            is_mutation=route.is_mutation,
            max_depth=_selection_budget(handler, domain_path, max_selection_depth),
            tool_name=tool_name,
            result_envelope=result_envelope,
            response_adapter=adapters.get((route.method, route.path)),
            structured_errors=structured_errors,
        )
    return len(plan)
