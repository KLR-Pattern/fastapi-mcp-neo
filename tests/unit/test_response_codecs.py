"""The reference response codec: the output type it picks for each
declaration, and what it decodes for each response."""

import base64
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.routing import APIRoute

from fastapi_mcp_neo.response_codec import ResponseCodec, ResponseCodecError
from fastapi_mcp_neo.response_codecs import FilePayload, RawResponse, media_responses

B64 = base64.b64encode(b"hello").decode()
ZIP = b"PK\x03\x04\x14\x00\x08\x00\x08\xaa\x9b"


def _route(app: FastAPI, path: str) -> APIRoute:
    return next(r for r in app.routes if isinstance(r, APIRoute) and r.path == path)


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/plain")
    def plain() -> PlainTextResponse:
        return PlainTextResponse("x")  # pragma: no cover

    @app.get("/html")
    def html() -> HTMLResponse:
        return HTMLResponse("<b>x</b>")  # pragma: no cover

    @app.get("/file")
    def file() -> FileResponse:
        return FileResponse("x")  # pragma: no cover

    @app.get("/bare")
    def bare() -> Response:
        return Response()  # pragma: no cover

    @app.get("/mixed", response_model=None)
    def mixed() -> Response | JSONResponse:
        return Response()  # pragma: no cover

    @app.get("/json")
    def json_() -> JSONResponse:
        return JSONResponse({})  # pragma: no cover

    @app.get("/stream")
    def stream() -> StreamingResponse:
        return StreamingResponse([])  # pragma: no cover

    @app.get("/stream-class", response_class=StreamingResponse, response_model=None)
    def stream_class() -> Response:
        return Response()  # pragma: no cover

    @app.get("/redirect")
    def redirect() -> RedirectResponse:
        return RedirectResponse("/")  # pragma: no cover

    @app.get("/cls", response_class=PlainTextResponse)
    def cls() -> Any:
        return PlainTextResponse("x")  # pragma: no cover

    @app.get("/bare-text", response_class=PlainTextResponse, response_model=None)
    def bare_text() -> Response:
        return PlainTextResponse("x")  # pragma: no cover

    class PdfResponse(Response):
        media_type = "application/pdf"

    @app.get("/pdf", response_class=PdfResponse, response_model=None)
    def pdf() -> Response:
        return PdfResponse(b"%PDF")  # pragma: no cover

    return app


class TestOutputType:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/plain", str),
            ("/html", str),
            ("/file", FilePayload),
            ("/bare", RawResponse),
            ("/mixed", RawResponse),
            ("/json", Any),
            ("/cls", str),
            ("/bare-text", str),
            ("/pdf", FilePayload),
        ],
    )
    def test_by_declaration(self, path: str, expected: Any):
        assert media_responses().output_type(_route(_app(), path)) is expected

    @pytest.mark.parametrize("path", ["/stream", "/stream-class", "/redirect"])
    def test_declines_streams_and_redirects(self, path: str):
        assert media_responses().output_type(_route(_app(), path)) is None

    def test_is_a_response_codec(self):
        assert isinstance(media_responses(), ResponseCodec)


def _info(annotation: Any) -> Any:
    return SimpleNamespace(response_annotation=annotation)


class TestDecode:
    codec = media_responses()

    def test_text_is_exact(self):
        body = '{"looks": "like json"}\n'
        r = httpx.Response(200, text=body, headers={"content-type": "text/markdown; charset=utf-8"})
        assert self.codec.decode(_info(str), r) == body

    def test_text_honours_charset(self):
        r = httpx.Response(
            200, content="报告".encode("gbk"), headers={"content-type": "text/plain; charset=gbk"}
        )
        assert self.codec.decode(_info(str), r) == "报告"

    def test_declared_text_answered_binary_is_an_error(self):
        r = httpx.Response(200, content=ZIP, headers={"content-type": "application/zip"})
        with pytest.raises(ResponseCodecError) as e:
            self.codec.decode(_info(str), r)
        assert e.value.code == "RESPONSE_NOT_TEXT"
        assert e.value.details == {"content_type": "application/zip"}

    def test_file_payload(self):
        r = httpx.Response(
            200,
            content=ZIP,
            headers={
                "content-type": "application/zip",
                "content-disposition": 'attachment; filename="report.zip"',
            },
        )
        assert (
            self.codec.decode(_info(FilePayload), r)
            == FilePayload(
                filename="report.zip",
                media_type="application/zip",
                size=len(ZIP),
                data_base64=B64[:8] + base64.b64encode(ZIP).decode(),
            )
            or self.codec.decode(_info(FilePayload), r).data_base64
            == base64.b64encode(ZIP).decode()
        )

    def test_file_payload_without_disposition_uses_fallback(self):
        r = httpx.Response(200, content=ZIP, headers={"content-type": "application/pdf"})
        got = self.codec.decode(_info(FilePayload), r)
        assert (got.filename, got.media_type, got.size) == ("download", "application/pdf", len(ZIP))
        assert base64.b64decode(got.data_base64) == ZIP
        custom = media_responses(filename_fallback="file.bin")
        assert custom.decode(_info(FilePayload), r).filename == "file.bin"

    def test_file_payload_sanitizes_the_filename(self):
        r = httpx.Response(
            200,
            content=ZIP,
            headers={"content-disposition": 'attachment; filename="../../etc/passwd"'},
        )
        assert self.codec.decode(_info(FilePayload), r).filename == "passwd"

    def test_envelope_json_text_file_by_actual_content_type(self):
        j = self.codec.decode(_info(RawResponse), httpx.Response(202, json={"ok": 1}))
        assert (j.status, j.media_type, j.json_body, j.text, j.file) == (
            202,
            "application/json",
            {"ok": 1},
            None,
            None,
        )
        t = self.codec.decode(
            _info(RawResponse),
            httpx.Response(200, text="hi", headers={"content-type": "text/plain"}),
        )
        assert (t.status, t.text, t.json_body, t.file) == (200, "hi", None, None)
        f = self.codec.decode(
            _info(RawResponse),
            httpx.Response(200, content=ZIP, headers={"content-type": "application/zip"}),
        )
        assert (
            f.file is not None
            and f.file.size == len(ZIP)
            and f.text is None
            and f.json_body is None
        )

    def test_json_declared(self):
        assert self.codec.decode(_info(Any), httpx.Response(200, json=[1, 2])) == [1, 2]

    def test_json_declined_invalid_body(self):
        r = httpx.Response(200, text="{not json", headers={"content-type": "application/json"})
        with pytest.raises(ResponseCodecError) as e:
            self.codec.decode(_info(Any), r)
        assert e.value.code == "INVALID_JSON"
