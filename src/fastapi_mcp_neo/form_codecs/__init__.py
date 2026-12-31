"""Reference ``FormCodec``: files as base64 in JSON, multipart on the wire.

Opt-in convention, not a requirement — ``FastAPIMCP(form_codec=base64_uploads())``.
The bridge owns none of this: a deployment with its own format writes its own
codec (``fastapi_mcp_neo.FormCodec``) and this module is never involved.

What the agent sees: a ``FilePart`` input object per ``UploadFile`` /
``bytes``-``File()`` parameter (``{filename, media_type, data_base64}``,
``[FilePart!]`` for lists), and Form scalars as ordinary typed arguments.
What the route sees: a real ``multipart/form-data`` request — file parts
decoded from base64, Form fields as values — with path/query/header
arguments and the header layers untouched.

Judgments the codec makes before anything is dispatched (each a
``FormCodecError`` → structured field error): invalid base64
(``INVALID_BASE64``), a file over ``max_file_bytes`` (``FILE_TOO_LARGE``),
an unsafe or over-long filename (``UNSAFE_FILENAME``), a media type outside
``media_type_allowlist`` (``UNSUPPORTED_MEDIA_TYPE``), a missing required
part (``MISSING_FILE``). And by default it declines every parameter of a
route whose dependant tree carries ``OAuth2PasswordRequestForm`` — the
wrapped app's token endpoint is not a business operation
(``allow_oauth_token_route=True`` opts out).
"""

from __future__ import annotations

import base64
import binascii
import typing
from collections.abc import Collection, Mapping
from enum import Enum
from typing import TYPE_CHECKING, Any, get_args, get_origin

from fastapi.params import File, Form
from fastapi.security.oauth2 import OAuth2PasswordRequestForm, OAuth2PasswordRequestFormStrict
from pydantic import BaseModel

from fastapi_mcp_neo.form_codec import FormCodecError, build_multipart, form_models
from fastapi_mcp_neo.response_codec import safe_filename

if TYPE_CHECKING:
    from fastapi_mcp_neo.scanner import RouteInfo


class FilePart(BaseModel):
    """One uploaded file as the agent supplies it (JSON → base64)."""

    filename: str
    media_type: str = "application/octet-stream"
    data_base64: str


_OAUTH_FORMS = (OAuth2PasswordRequestForm, OAuth2PasswordRequestFormStrict)
_SCALAR_TYPES = (str, int, float, bool, bytes)


def _is_list(annotation: Any) -> bool:
    return get_origin(annotation) in (list, set, frozenset, tuple)


def _bare(annotation: Any) -> Any:
    """Strip Optional[…] (either spelling: ``Optional[X]`` or ``X | None``)
    and Annotated[…] down to the declared type."""
    import types

    while True:
        origin = get_origin(annotation)
        if origin is typing.Union or origin is types.UnionType:
            args = [a for a in get_args(annotation) if a is not type(None)]
            annotation = args[0] if args else annotation
        elif origin is typing.Annotated:
            annotation = get_args(annotation)[0]
        else:
            return annotation


def _is_form_scalar(annotation: Any) -> bool:
    """Form fields the codec forwards as plain values: scalars, enums, and
    lists / Optional of those — anything a form field can carry as text."""
    bare = _bare(annotation)
    if _is_list(bare):
        item = get_args(bare)[0] if get_args(bare) else str
        return _is_form_scalar(item)
    if isinstance(bare, type):
        return issubclass(bare, (str, int, float, bool, Enum))
    return False


def _is_file_param(param: Any) -> bool:
    annotation = param.annotation
    if annotation is FilePart:
        return True
    return _is_list(annotation) and get_args(annotation)[:1] == (FilePart,)


def _refuses_oauth(route: Any) -> bool:
    return any(model in _OAUTH_FORMS for model in form_models(route))


def _render(value: Any) -> Any:
    """Form field value → what httpx puts on the wire (text)."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return [_render(v) for v in value]
    if value is None:
        return ""
    return str(value)


class Base64Uploads:
    """The reference codec. See the module docstring; every knob is opt-in."""

    def __init__(
        self,
        *,
        max_file_bytes: int | None = None,
        max_filename_length: int = 255,
        media_type_allowlist: Collection[str] | None = None,
        allow_oauth_token_route: bool = False,
    ) -> None:
        self.max_file_bytes = max_file_bytes
        self.max_filename_length = max_filename_length
        self.media_type_allowlist = frozenset(media_type_allowlist or ())
        self.allow_oauth_token_route = allow_oauth_token_route

    # ---------------------------------------------------------------- scan

    def argument_type(self, route: Any, param: Any) -> Any | None:
        if not self.allow_oauth_token_route and _refuses_oauth(route):
            return None  # the token endpoint is not a business operation
        info = param.field_info
        if isinstance(info, File):
            return list[FilePart] if _is_list(_bare(info.annotation)) else FilePart
        if isinstance(info, Form):
            return info.annotation if _is_form_scalar(info.annotation) else None
        return None

    # ---------------------------------------------------------------- call

    def encode(self, route: RouteInfo, kwargs: Mapping[str, Any]) -> tuple[bytes, str]:
        data: dict[str, Any] = {}
        files: dict[str, list[tuple[str, bytes, str]]] = {}
        for param in route.form_params:
            value = kwargs.get(param.name, param.default)
            if value is None:
                if param.required:
                    raise FormCodecError(
                        "MISSING_FILE" if _is_file_param(param) else "MISSING_FORM_FIELD",
                        f"required form parameter '{param.name}' was not provided",
                        parameter=param.name,
                    )
                continue
            if _is_file_param(param):
                parts = value if isinstance(value, list) else [value]
                files[param.name] = [self._file_part(param.name, p) for p in parts]
            else:
                data[param.name] = _render(value)
        return build_multipart(data, files)

    def _file_part(self, parameter: str, part: Any) -> tuple[str, bytes, str]:
        if isinstance(part, FilePart):
            filename, media_type, payload = part.filename, part.media_type, part.data_base64
        elif isinstance(part, Mapping):
            filename = str(part.get("filename", ""))
            media_type = str(part.get("media_type") or "application/octet-stream")
            payload = part.get("data_base64", "")
        else:
            raise FormCodecError(
                "INVALID_FILE",
                f"file parameter '{parameter}' must be a FilePart object, "
                f"got {type(part).__name__}",
                parameter=parameter,
            )
        # filename: a bare name fit to hand a route — the same sanitizer
        # the download side uses (response_codec.safe_filename); unusable
        # input is an error here rather than a fallback
        name = safe_filename(filename, max_length=self.max_filename_length)
        if name is None:
            raise FormCodecError(
                "UNSAFE_FILENAME",
                f"file parameter '{parameter}' has an unsafe filename {filename!r}",
                parameter=parameter,
                max_filename_length=self.max_filename_length,
            )
        if self.media_type_allowlist and media_type not in self.media_type_allowlist:
            raise FormCodecError(
                "UNSUPPORTED_MEDIA_TYPE",
                f"file parameter '{parameter}' has media type {media_type!r}; allowed: "
                f"{sorted(self.media_type_allowlist)}",
                parameter=parameter,
                media_type=media_type,
            )
        try:
            raw = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise FormCodecError(
                "INVALID_BASE64",
                f"file parameter '{parameter}' is not valid base64: {exc}",
                parameter=parameter,
            ) from exc
        if self.max_file_bytes is not None and len(raw) > self.max_file_bytes:
            raise FormCodecError(
                "FILE_TOO_LARGE",
                f"file parameter '{parameter}' is {len(raw)} bytes; the limit is "
                f"{self.max_file_bytes}",
                parameter=parameter,
                size=len(raw),
                max_file_bytes=self.max_file_bytes,
            )
        return name, raw, media_type


def base64_uploads(**options: Any) -> Base64Uploads:
    """``FastAPIMCP(app, form_codec=base64_uploads(max_file_bytes=1 << 20))``."""
    return Base64Uploads(**options)


__all__ = ["Base64Uploads", "FilePart", "base64_uploads"]
