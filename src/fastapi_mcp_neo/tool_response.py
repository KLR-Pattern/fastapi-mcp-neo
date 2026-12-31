"""Opt-in responses for individual MCP route tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastmcp.tools import ToolResult
    from httpx import Response

    from fastapi_mcp_neo.scanner import RouteInfo


@dataclass(frozen=True)
class ToolResponseAdapter:
    """Convert one successful HTTP response into a native MCP ToolResult.

    ``adapt`` can be sync or async. The response is fully read and bounded
    before the callback runs. Supply an object ``output_schema`` only if
    every success has structured content of that shape. Content-only and
    mixed structured/content-only responses should omit it.
    """

    adapt: Callable[[RouteInfo, Response], ToolResult | Awaitable[ToolResult]]
    output_schema: dict[str, Any] | None = None
