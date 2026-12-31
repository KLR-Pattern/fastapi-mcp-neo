"""The Form/File codec seam: the bridge exposes the slot, the deployment
owns the format and the judgment.

MCP tool arguments are JSON; the protocol has no file channel (SEP-2631 is
still a draft). Routes with ``Form()`` / ``File()`` parameters are therefore
skipped by default — the invoker speaks JSON, and that skip has a side effect
worth keeping: FastAPI's OAuth2 password-grant token endpoint
(``OAuth2PasswordRequestForm`` = six Form fields) has never entered the
schema. ``FastAPIMCP(form_codec=...)`` opts a deployment in: the codec says
what each Form/File parameter looks like on the GraphQL side (scan time) and
turns the arguments into the request body (call time). The bridge never
decides a format, a limit, or which route may be exposed — that is the
codec's, i.e. the app's, knowledge.

A reference implementation lives in ``fastapi_mcp_neo.form_codecs``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from fastapi_mcp_neo.scanner import RouteInfo


class FormCodecError(ValueError):
    """A codec's verdict on the arguments, before anything is dispatched.

    The invoker surfaces it as a field error with ``extensions["code"]`` and
    the ``details`` merged in — graphql mode reads the extensions, tools mode
    gets it through the ToolError channel (``isError=true``).
    """

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details)


@runtime_checkable
class FormCodec(Protocol):
    """Two methods, one seam.

    ``argument_type`` runs at SCAN time for every ``Form()`` / ``File()``
    parameter: return the bare Python type the GraphQL argument should carry
    (a pydantic model becomes an input object, a scalar stays a scalar) or
    ``None`` to leave the route skipped, naming the parameter. ``route`` is
    the FastAPI ``APIRoute`` — the whole dependant tree is available;
    ``form_models`` lists its Form-model dependency classes so a codec can
    refuse, e.g., an OAuth token endpoint by fact rather than by guesswork.
    Nullability is NOT the codec's: the bridge derives it from FastAPI's
    ``required`` like for any other parameter.

    ``encode`` runs at CALL time with the kwargs keyed by WIRE names (after
    the GraphQL-name → wire-name rename, exactly what ``build_request`` sees
    elsewhere) and returns the raw body and its content type. Raise
    ``FormCodecError`` for anything that must not reach the route.
    """

    def argument_type(self, route: Any, param: Any) -> Any | None: ...

    def encode(self, route: RouteInfo, kwargs: Mapping[str, Any]) -> tuple[bytes, str]: ...


def form_models(route: Any) -> tuple[type, ...]:
    """Form-model dependency classes in a route's dependant tree.

    A "form model" is any sub-dependency (class or function) whose own body
    parameters are Form/File fields — ``OAuth2PasswordRequestForm`` (and its
    ``Strict`` variant) is the canonical one: FastAPI expands it into
    individual Form params, which is why a per-parameter view cannot
    recognise it. The bridge walks the tree once so codecs can check
    membership instead.
    """
    from fastapi.params import File, Form

    seen: set[int] = set()
    found: list[type] = []
    dependant = getattr(route, "dependant", None)
    stack = [dependant] if dependant is not None else []
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        stack.extend(getattr(current, "dependencies", ()) or ())
        if current is dependant:
            continue  # the endpoint itself is never a form model
        call = getattr(current, "call", None)
        body = getattr(current, "body_params", ()) or ()
        if call is not None and body and any(
            isinstance(getattr(p, "field_info", None), Form | File) for p in body
        ):
            found.append(call)
    return tuple(found)


def build_multipart(
    data: Mapping[str, Any] | None = None,
    files: Mapping[str, Any] | None = None,
) -> tuple[bytes, str]:
    """Serialize ``data`` / ``files`` the way httpx would send them, returning
    ``(content, content_type)``: ``multipart/form-data`` with the boundary
    when there are files, ``application/x-www-form-urlencoded`` when there
    are none (FastAPI's form parser reads both). The reference codec's
    encoder, exported so custom codecs do not re-implement boundary handling.

    ``files`` values are httpx file tuples ``(filename, content, media_type?)``
    or lists of them (repeated parts, one per item) — httpx takes repeated
    parts as a list of ``(name, tuple)`` pairs, which this normalizes to.
    """
    import httpx

    pairs: list[tuple[str, Any]] = []
    for name, value in (files or {}).items():
        if isinstance(value, list):
            pairs.extend((name, item) for item in value)
        else:
            pairs.append((name, value))
    if not data and not pairs:
        # Every form parameter optional and omitted: an empty form. FastAPI
        # parses it (all defaults); httpx would produce no content type.
        return b"", "application/x-www-form-urlencoded"
    request = httpx.Request(
        "POST",
        "http://form-codec.invalid/",
        data=dict(data or {}),
        files=pairs,
    )
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
        raise FormCodecError(  # pragma: no cover - httpx always builds one of the two
            "BAD_ENCODING", f"httpx produced an unexpected content type {content_type!r}"
        )
    # files=/data= make the body a stream; read() materializes it
    return request.read(), content_type


def is_form_annotation(annotation: Any) -> bool:
    """Whether ``argument_type`` may be consulted for a parameter: the
    parameter's ``field_info`` is ``Form`` / ``File`` (helper for codecs)."""
    from fastapi.params import File, Form

    return isinstance(annotation, Form | File)


__all__ = [
    "FormCodec",
    "FormCodecError",
    "build_multipart",
    "form_models",
    "is_form_annotation",
]
