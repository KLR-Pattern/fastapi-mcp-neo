"""The response seam: the bridge exposes the slot, the deployment owns the
shape of what an agent receives when a route answers something other than
JSON.

``-> Response`` and friends (``FileResponse``, ``PlainTextResponse``,
``StreamingResponse``…) carry no typed body to expose, so the scanner skips
them — and keeps skipping them until a codec is installed:
``FastAPIMCP(response_codec=...)``. The codec then says at SCAN time what the
route's GraphQL field looks like (``output_type``: a ``str``, a pydantic
model, ``Any`` for raw JSON — or ``None`` to leave the route skipped, naming
the reason) and at CALL time turns the HTTP response into the field's value
(``decode``). The bridge never picks a format: text vs base64 envelope vs
"see for yourself" is the codec's, i.e. the app's, knowledge. This mirrors
the Form/File seam (``fastapi_mcp_neo.form_codec``) on the way out.

What the bridge DOES own, codec or not: a declared response type that does
not match what actually arrived is an error naming both, never a guess —
``{"_raw": text}`` over a binary body is unrecoverable corruption, a model
type over a text body answers ``null`` with a misleading message.

Helpers here are for codecs: the declared response classes of an annotation,
the media type a route declares, ``Content-Disposition`` filenames, and the
one filename sanitizer both directions share. A reference implementation
lives in ``fastapi_mcp_neo.response_codecs``.
"""

from __future__ import annotations

import re
import types
import typing
from email.message import Message
from typing import TYPE_CHECKING, Any, Protocol, get_args, get_origin, runtime_checkable

if TYPE_CHECKING:
    from fastapi_mcp_neo.scanner import RouteInfo

JSON_MEDIA_TYPES = ("application/json", "+json")


class ResponseCodecError(ValueError):
    """A codec's verdict on a response, surfaced as a field error with
    ``extensions["code"]`` plus ``details`` (same contract as
    ``FormCodecError`` on the way in)."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details)


@runtime_checkable
class ResponseCodec(Protocol):
    """Two methods, one seam — the mirror of ``FormCodec``.

    ``output_type`` runs at SCAN time for every route whose declaration is a
    ``Response`` subclass (or a union with one) or whose ``response_class``
    declares a non-JSON media type: return the bare Python type the GraphQL
    field should carry (``str``, a pydantic model, ``Any`` for raw JSON) or
    ``None`` to leave the route skipped. ``route`` is the FastAPI
    ``APIRoute``; ``declared_response_classes`` / ``response_media_type``
    read its declaration. Nullability is NOT the codec's — a 2xx field is
    non-null like any route field.

    ``decode`` runs at CALL time with the 2xx ``httpx.Response`` (headers and
    body buffered) and returns the field's value. Raise
    ``ResponseCodecError`` for anything that must not reach the agent.
    """

    def output_type(self, route: Any) -> Any | None: ...

    def decode(self, route: RouteInfo, response: Any) -> Any: ...


# ----------------------------------------------------------- declarations


def bare_annotation(annotation: Any) -> Any:
    """Strip ``Optional[…]`` (either spelling) and ``Annotated[…]``. A union
    with several non-None members stays a union — it is not an Optional."""
    while True:
        origin = get_origin(annotation)
        if origin is typing.Union or origin is types.UnionType:
            args = [a for a in get_args(annotation) if a is not type(None)]
            if len(args) != 1:
                return annotation
            annotation = args[0]
        elif origin is typing.Annotated:
            annotation = get_args(annotation)[0]
        else:
            return annotation


def union_members(annotation: Any) -> tuple[Any, ...]:
    """Top-level members of ``X | Y`` (either spelling), ``None`` dropped."""
    bare = bare_annotation(annotation)
    origin = get_origin(bare)
    if origin is typing.Union or origin is types.UnionType:
        return tuple(a for a in get_args(bare) if a is not type(None))
    return (bare,)


def declared_response_classes(annotation: Any) -> tuple[type, ...]:
    """The ``Response`` subclasses an annotation declares, bare or inside a
    union (``Response | JSONResponse`` → both), in declaration order."""
    from fastapi.responses import Response

    return tuple(
        m for m in union_members(annotation) if isinstance(m, type) and issubclass(m, Response)
    )


def is_json_media_type(media_type: str | None) -> bool:
    """``application/json`` and every ``+json`` (``application/problem+json``…)."""
    if not media_type:
        return False
    base = media_type.split(";", 1)[0].strip().lower()
    return base == "application/json" or base.endswith("+json")


def is_text_annotation(annotation: Any) -> bool:
    """``str`` (optionally Optional / a list) — a field that can carry text."""
    bare = bare_annotation(annotation)
    if get_origin(bare) in (list, tuple, set, frozenset):
        args = get_args(bare)
        return bool(args) and all(bare_annotation(a) is str for a in args)
    return bare is str


def response_media_type(route: Any) -> str | None:
    """The media type a route DECLARES. The annotated response class wins
    when it pins one (``PlainTextResponse`` → ``text/plain``); an annotation
    that says nothing (``Response``, ``FileResponse`` — their media type is
    decided per call) falls back to an explicitly set ``response_class``
    (never FastAPI's default ``JSONResponse``, which every route carries);
    members that disagree declare nothing."""
    from fastapi.responses import JSONResponse

    response_class = explicit_response_class(route)
    classes = declared_response_classes(declared_annotation(route))
    medias = {getattr(cls, "media_type", None) for cls in classes}
    if classes and len(medias) == 1 and None not in medias:
        return medias.pop()
    if response_class is not None and response_class is not JSONResponse:
        return getattr(response_class, "media_type", None)
    return medias.pop() if len(medias) == 1 else None


def is_media_response(annotation: Any, response_class: Any) -> bool:
    """Whether ``output_type`` may be consulted: the annotation declares a
    ``Response`` subclass (bare or in a union), or ``response_class``
    declares a non-JSON media type while the annotation is not already
    text-carrying (``-> str`` with ``response_class=PlainTextResponse`` is
    simply a String field — the invoker's business, no codec needed)."""
    if declared_response_classes(annotation):
        return True
    media = getattr(response_class, "media_type", None)
    if media is None or is_json_media_type(media):
        return False
    return not is_text_annotation(annotation)


def declared_annotation(route: Any) -> Any:
    """The route's declared response annotation — the ONE reader both the
    scanner and codecs use: ``response_model`` when the route set it (an
    explicit ``None`` means "no body", as for Response-returning routes),
    else the typed return annotation; ``type(None)`` for ``-> None`` and
    ``Any`` for no annotation at all."""
    import inspect

    from fastapi.datastructures import DefaultPlaceholder
    from fastapi.dependencies.utils import get_typed_return_annotation

    response_model = getattr(route, "response_model", None)
    if isinstance(response_model, DefaultPlaceholder):
        response_model = None
    elif response_model is not None:
        return response_model
    raw = inspect.signature(route.endpoint).return_annotation
    if raw is None or raw == "None":
        return type(None)
    typed = get_typed_return_annotation(route.endpoint)
    return Any if typed is None else typed


def explicit_response_class(route: Any) -> Any:
    """``response_class`` when the route set it; ``None`` for FastAPI's
    default (an unset ``response_class`` is a ``DefaultPlaceholder``)."""
    from fastapi.datastructures import DefaultPlaceholder

    response_class = getattr(route, "response_class", None)
    if isinstance(response_class, DefaultPlaceholder):
        return None
    return response_class


# ------------------------------------------------------------ downloads


def content_disposition_filename(headers: Any) -> str | None:
    """``filename`` (or RFC 5987 ``filename*``) from ``Content-Disposition``;
    ``None`` when absent. ``headers`` is any mapping (httpx ``Headers``)."""
    raw = headers.get("content-disposition") if hasattr(headers, "get") else None
    if not raw:
        return None
    message = Message()
    message["content-disposition"] = str(raw)
    return message.get_filename()


_UNSAFE_CHARS = re.compile(r"[^\w.\- ]", re.UNICODE)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def safe_filename(name: str, *, max_length: int = 255) -> str | None:
    """A bare filename fit to show an agent or hand a route: path separators
    dropped (both spellings), control characters removed, everything outside
    letters, digits, space, ``_``, ``.``, ``-`` replaced by ``_``. ``None``
    when nothing usable remains (empty, ``.``, ``..``, over ``max_length``)
    — callers decide whether that is an error (uploads) or a fallback
    (downloads)."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = _UNSAFE_CHARS.sub("_", _CONTROL_CHARS.sub("", base)).strip()
    if not base or base in {".", ".."} or len(base) > max_length:
        return None
    return base


__all__ = [
    "JSON_MEDIA_TYPES",
    "ResponseCodec",
    "ResponseCodecError",
    "bare_annotation",
    "content_disposition_filename",
    "declared_annotation",
    "declared_response_classes",
    "explicit_response_class",
    "is_json_media_type",
    "is_media_response",
    "is_text_annotation",
    "response_media_type",
    "safe_filename",
    "union_members",
]
