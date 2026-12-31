"""fastapi-mcp-neo: turn any FastAPI router into a GraphQL query layer + MCP server."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

from fastapi_mcp_neo.form_codec import (
    FormCodec,
    FormCodecError,
    build_multipart,
    form_models,
)
from fastapi_mcp_neo.handler import GQLMCPConfigError, RouterGraphQLHandler
from fastapi_mcp_neo.invoker import (
    ErrorMapper,
    ExtraHeaders,
    HeaderContext,
    MappedError,
    RouteError,
    RouteInvoker,
    filter_passthrough_headers,
)
from fastapi_mcp_neo.markers import mcp_mutation, mcp_query
from fastapi_mcp_neo.mcp.errors import GQLMCPErrors
from fastapi_mcp_neo.mcp.server import FastAPIMCP
from fastapi_mcp_neo.policy import RoutePolicy, RoutePolicyFn
from fastapi_mcp_neo.response_codec import (
    ResponseCodec,
    ResponseCodecError,
    content_disposition_filename,
    safe_filename,
)
from fastapi_mcp_neo.scanner import (
    DegradedRecord,
    ReadinessReport,
    RouteInfo,
    RouterScanner,
    SkipRecord,
)
from fastapi_mcp_neo.structure import StructureFolder, StructureLeaf
from fastapi_mcp_neo.tool_response import ToolResponseAdapter

# Derived from installed metadata (pyproject is the single source of truth).
# A hardcoded copy here already drifted once (0.4.0 while shipping 0.5.0);
# deriving removes the release-step class of bug entirely.
try:
    __version__ = _pkg_version("fastapi-mcp-neo")
except PackageNotFoundError:  # pragma: no cover - source tree without install
    __version__ = "0.0.0.dev0"

__all__ = [
    "FastAPIMCP",
    "mcp_query",
    "mcp_mutation",
    "DegradedRecord",
    "ReadinessReport",
    "RouteInfo",
    "RouteInvoker",
    "RouterGraphQLHandler",
    "GQLMCPConfigError",
    "GQLMCPErrors",
    "RouterScanner",
    "SkipRecord",
    "filter_passthrough_headers",
    "HeaderContext",
    "ExtraHeaders",
    "RouteError",
    "MappedError",
    "ErrorMapper",
    "RoutePolicy",
    "RoutePolicyFn",
    "StructureFolder",
    "StructureLeaf",
    "ToolResponseAdapter",
    "FormCodec",
    "FormCodecError",
    "form_models",
    "build_multipart",
    "ResponseCodec",
    "ResponseCodecError",
    "content_disposition_filename",
    "safe_filename",
    "__version__",
]
