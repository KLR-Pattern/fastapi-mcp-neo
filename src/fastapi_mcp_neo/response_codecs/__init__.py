"""Reference ``ResponseCodec``: text as ``String``, files as base64, a bare
``Response`` as an honest envelope.

Opt-in convention, not a requirement —
``FastAPIMCP(response_codec=media_responses())``. The bridge owns none of
this: a deployment with its own shapes writes its own codec
(``fastapi_mcp_neo.ResponseCodec``) and this module is never involved.

What the agent sees, by what the route DECLARES:

- ``text/*`` (``PlainTextResponse``, ``HTMLResponse``, ``response_class=…``):
  ``String`` — the exact body text; JSON-looking text stays verbatim,
  nothing is parsed or re-encoded.
- ``FileResponse`` or any other binary media: ``FilePayload {filename
  media_type size data_base64}`` — #26's ``FilePart`` mirrored on the way out.
- bare ``Response``, or a union whose members disagree (``Response |
  JSONResponse``): ``RawResponse {status media_type text json_body file}`` —
  exactly one of the three set, by what actually arrived. GraphQL scalars
  cannot be unioned, so this envelope is the honest contract.
- ``JSONResponse``: raw JSON (the ``JSON`` scalar).
- streaming (``StreamingResponse`` incl. ``EventSourceResponse``) and
  redirects: **declined** — the route stays skipped, with that reason.

The filename comes from ``Content-Disposition`` (``filename`` or RFC 5987
``filename*``), sanitized to a bare name by the same helper the upload codec
uses; ``filename_fallback`` (``download``) when the header is missing or
unusable. Declared-text routes that answer non-text are a
``ResponseCodecError`` (``RESPONSE_NOT_TEXT``) rather than a corrupted
string; a declared-JSON route that answers invalid JSON is ``INVALID_JSON``.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from fastapi_mcp_neo.response_codec import (
    ResponseCodecError,
    content_disposition_filename,
    declared_annotation,
    declared_response_classes,
    explicit_response_class,
    is_json_media_type,
    response_media_type,
    safe_filename,
)

if TYPE_CHECKING:
    import httpx

    from fastapi_mcp_neo.scanner import RouteInfo


class FilePayload(BaseModel):
    """One downloaded file as the agent receives it (base64)."""

    filename: str
    media_type: str
    size: int
    data_base64: str


class RawResponse(BaseModel):
    """A response whose shape the route did not pin down: the status and
    media type, plus exactly one of ``text`` / ``json_body`` / ``file``."""

    status: int
    media_type: str
    text: str | None = None
    json_body: Any | None = None  # nullable by annotation: the type builder reads
    # nullability from the annotation, never from the default
    file: FilePayload | None = None


def _base_media_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


class MediaResponses:
    """The reference codec. See the module docstring."""

    def __init__(
        self, *, max_filename_length: int = 255, filename_fallback: str = "download"
    ) -> None:
        self.max_filename_length = max_filename_length
        self.filename_fallback = filename_fallback

    # ---------------------------------------------------------------- scan

    def output_type(self, route: Any) -> Any | None:
        response_class = explicit_response_class(route)
        classes = declared_response_classes(declared_annotation(route))
        involved = (*classes, response_class)
        if any(c is not None and issubclass(c, StreamingResponse) for c in involved):
            return None  # a stream cannot fit one request/response call
        if any(c is not None and issubclass(c, RedirectResponse) for c in involved):
            return None  # a redirect is not a result
        if any(c is not None and issubclass(c, FileResponse) for c in classes):
            return FilePayload  # a file, whatever its media type per call
        media = response_media_type(route)
        if media is None:
            return RawResponse  # bare `Response`, or members that disagree
        if is_json_media_type(media):
            return Any
        if media.lower().startswith("text/"):
            return str
        return FilePayload

    # ---------------------------------------------------------------- call

    def decode(self, route: RouteInfo, response: httpx.Response) -> Any:
        annotation = route.response_annotation
        if annotation is Any:
            return self._json(response)
        if annotation is str:
            return self._text(response)
        if annotation is FilePayload:
            return self._file(response)
        if annotation is RawResponse:
            return self._envelope(response)
        raise ResponseCodecError(  # pragma: no cover - only another codec's route lands here
            "BAD_OUTPUT_TYPE",
            f"{type(self).__name__} does not know the output type {annotation!r} it is "
            "asked to decode",
            annotation=str(annotation),
        )

    def _json(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise ResponseCodecError(
                "INVALID_JSON",
                f"declared JSON, but the body is not valid JSON: {exc}",
                content_type=response.headers.get("content-type"),
            ) from exc

    def _text(self, response: httpx.Response) -> str:
        content_type = _base_media_type(response.headers.get("content-type"))
        if not content_type.startswith("text/") and not is_json_media_type(content_type):
            raise ResponseCodecError(
                "RESPONSE_NOT_TEXT",
                f"declared text, answered {content_type or 'no content type'}",
                content_type=content_type or None,
            )
        return response.text

    def _file(self, response: httpx.Response) -> FilePayload:
        content = response.content
        return FilePayload(
            filename=self._filename(response),
            media_type=_base_media_type(response.headers.get("content-type"))
            or "application/octet-stream",
            size=len(content),
            data_base64=base64.b64encode(content).decode("ascii"),
        )

    def _envelope(self, response: httpx.Response) -> RawResponse:
        content_type = _base_media_type(response.headers.get("content-type"))
        envelope = RawResponse(status=response.status_code, media_type=content_type)
        if is_json_media_type(content_type):
            envelope.json_body = self._json(response)
        elif content_type.startswith("text/"):
            envelope.text = response.text
        else:
            envelope.file = self._file(response)
        return envelope

    def _filename(self, response: httpx.Response) -> str:
        raw = content_disposition_filename(response.headers)
        if raw is not None:
            name = safe_filename(raw, max_length=self.max_filename_length)
            if name is not None:
                return name
        return self.filename_fallback


def media_responses(**options: Any) -> MediaResponses:
    """``FastAPIMCP(app, response_codec=media_responses(filename_fallback="file"))``."""
    return MediaResponses(**options)


__all__ = ["FilePayload", "MediaResponses", "RawResponse", "media_responses"]
