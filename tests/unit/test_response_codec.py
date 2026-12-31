"""The response seam's own contract: the ``ResponseCodec`` Protocol, the
declaration readers a codec gets, and the filename sanitizer both
directions share."""

from typing import Annotated, Any

import pytest
from fastapi import FastAPI
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from fastapi.routing import APIRoute

from fastapi_mcp_neo.response_codec import (
    ResponseCodec,
    ResponseCodecError,
    content_disposition_filename,
    declared_response_classes,
    is_json_media_type,
    is_media_response,
    is_text_annotation,
    response_media_type,
    safe_filename,
)

B64 = "aGVsbG8="


def _route(app: FastAPI, path: str) -> APIRoute:
    return next(r for r in app.routes if isinstance(r, APIRoute) and r.path == path)


class TestProtocol:
    def test_two_methods_make_a_codec(self):
        class Codec:
            def output_type(self, route: Any) -> Any | None:
                return str

            def decode(self, route: Any, response: Any) -> Any:
                return response.text

        assert isinstance(Codec(), ResponseCodec)

    def test_missing_decode_is_not_a_codec(self):
        class Half:
            def output_type(self, route: Any) -> Any | None:
                return str

        assert not isinstance(Half(), ResponseCodec)

    def test_error_carries_code_and_details(self):
        err = ResponseCodecError("RESPONSE_NOT_TEXT", "nope", content_type="image/png")
        assert (err.code, err.details, str(err)) == (
            "RESPONSE_NOT_TEXT",
            {"content_type": "image/png"},
            "nope",
        )
        assert isinstance(err, ValueError)


class TestDeclarationReaders:
    @staticmethod
    def _app() -> FastAPI:
        app = FastAPI()

        @app.get("/plain")
        def plain() -> PlainTextResponse:
            return PlainTextResponse("x")  # pragma: no cover

        @app.get("/bare")
        def bare() -> Response:
            return Response()  # pragma: no cover

        @app.get("/mixed", response_model=None)  # FastAPI refuses the union otherwise
        def mixed() -> Response | JSONResponse:
            return Response()  # pragma: no cover

        @app.get("/optional", response_model=None)
        def optional() -> FileResponse | None:
            return None  # pragma: no cover

        @app.get("/cls", response_class=HTMLResponse)
        def cls() -> str:
            return "<b>x</b>"  # pragma: no cover

        @app.get("/cls-model", response_class=PlainTextResponse)
        def cls_model() -> Any:
            return PlainTextResponse("x")  # pragma: no cover

        @app.get("/json")
        def json_() -> dict[str, int]:
            return {}  # pragma: no cover

        @app.get("/text-class", response_class=PlainTextResponse)
        def text_class() -> PlainTextResponse:
            return PlainTextResponse("x")  # pragma: no cover

        return app

    def test_declared_classes_bare_union_optional(self):
        app = self._app()
        assert declared_response_classes(
            _route(app, "/plain").endpoint.__annotations__["return"]
        ) == (PlainTextResponse,)
        r = _route(app, "/mixed").endpoint.__annotations__["return"]
        assert declared_response_classes(r) == (Response, JSONResponse)
        r = _route(app, "/optional").endpoint.__annotations__["return"]
        assert declared_response_classes(r) == (FileResponse,)
        assert declared_response_classes(Annotated[str, "x"]) == ()
        assert declared_response_classes(int) == ()

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/plain", "text/plain"),
            ("/bare", None),
            ("/mixed", None),  # Response.media_type wins (first member): nothing declared
            ("/cls", "text/html"),
            ("/cls-model", "text/plain"),
            ("/json", None),  # default JSONResponse says nothing
        ],
    )
    def test_response_media_type(self, path: str, expected: str | None):
        assert response_media_type(_route(self._app(), path)) == expected

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/plain", True),
            ("/bare", True),
            ("/mixed", True),
            ("/optional", True),
            ("/cls", False),  # `-> str` + text class: a String field, no codec needed
            ("/cls-model", True),  # non-JSON class contradicting an `Any` annotation
            ("/json", False),
            ("/text-class", True),
        ],
    )
    def test_is_media_response(self, path: str, expected: bool):
        route = _route(self._app(), path)
        ann = route.endpoint.__annotations__.get("return", Any)
        assert is_media_response(ann, route.response_class) is expected

    def test_is_json_media_type(self):
        assert is_json_media_type("application/json")
        assert is_json_media_type("application/problem+json; charset=utf-8")
        assert is_json_media_type("Application/JSON")
        assert not is_json_media_type("text/jsonl")
        assert not is_json_media_type(None)
        assert not is_json_media_type("")

    def test_is_text_annotation(self):
        assert is_text_annotation(str)
        assert is_text_annotation(str | None)
        assert is_text_annotation(list[str])
        assert is_text_annotation(Annotated[str | None, "doc"])
        assert not is_text_annotation(int)
        assert not is_text_annotation(bytes)
        assert not is_text_annotation(list[int])


class TestDownloadHelpers:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ('attachment; filename="report.pdf"', "report.pdf"),
            ("attachment; filename=report.pdf", "report.pdf"),
            ("attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A.pdf", "报告.pdf"),
            ("inline", None),
            ("", None),
        ],
    )
    def test_content_disposition_filename(self, header: str, expected: str | None):
        headers = {"content-disposition": header} if header else {}
        assert content_disposition_filename(headers) == expected

    def test_content_disposition_filename_reads_httpx_headers(self):
        import httpx

        headers = httpx.Headers({"Content-Disposition": 'attachment; filename="a.zip"'})
        assert content_disposition_filename(headers) == "a.zip"

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("a.txt", "a.txt"),
            ("my file.txt", "my file.txt"),
            ("报告.pdf", "报告.pdf"),
            ("dir/sub/a.txt", "a.txt"),
            ("C:\\dir\\a.txt", "a.txt"),
            ("a\x00b\r\n.txt", "ab.txt"),
            ("evil<script>.html", "evil_script_.html"),
            (".bashrc", ".bashrc"),
            ("", None),
            ("   ", None),
            (".", None),
            ("..", None),
            ("dir/", None),
            ("x" * 255, "x" * 255),
            ("x" * 256, None),
        ],
    )
    def test_safe_filename(self, name: str, expected: str | None):
        assert safe_filename(name) == expected

    def test_safe_filename_honours_max_length(self):
        assert safe_filename("abcdef.txt", max_length=6) is None
        assert safe_filename("abc.txt", max_length=7) == "abc.txt"
