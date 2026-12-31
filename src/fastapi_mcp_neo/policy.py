"""Generic per-route policy surface (the deployment's adapter port).

The framework carries every route's metadata (including ``openapi_extra``
from the root OpenAPI document) into ``RouteInfo`` and calls
``route_policy(route) -> RoutePolicy | None`` once per candidate route at
construction time. The callback lives on the deployment side: the bridge
never knows any application marker name or value, it only applies the
generic decisions returned here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi_mcp_neo.scanner import RouteInfo

#: MCP ToolAnnotations field names accepted in ``RoutePolicy.annotations``
#: (camelCase per the MCP spec). Unspecified fields keep the bridge's
#: method-derived defaults (GET -> readOnlyHint, writes -> destructiveHint).
TOOL_ANNOTATION_KEYS = frozenset(
    {"title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
)


@dataclass(frozen=True)
class RoutePolicy:
    """What a ``route_policy`` callback may decide for one route.

    ``None`` from the callback means "no change". All fields default to None
    (keep the bridge's default):
    - ``expose``: False excludes the route (recorded as a skip in readiness);
      True/None keep it exposed (the hard capability gates already ran).
    - ``tool_name``: tools-mode base name override, before the collision
      ladder (final names may still escalate on collisions).
    - ``description``: replaces the GraphQL field / tool description.
    - ``annotations``: MCP ToolAnnotations fields to overlay on the
      method-derived defaults (tools mode).
    - ``meta``: passed through verbatim as the MCP tool's ``meta`` (tools
      mode) — the neutral channel for deployment-specific metadata.
    """

    expose: bool | None = None
    tool_name: str | None = None
    description: str | None = None
    annotations: Mapping[str, Any] | None = None
    meta: Mapping[str, Any] | None = None


#: ``(RouteInfo) -> RoutePolicy | None`` — called once per candidate route at
#: construction/scan time (sync; raising fails construction naming the route).
RoutePolicyFn = Callable[["RouteInfo"], RoutePolicy | None]


__all__ = ["RoutePolicy", "RoutePolicyFn", "TOOL_ANNOTATION_KEYS"]
