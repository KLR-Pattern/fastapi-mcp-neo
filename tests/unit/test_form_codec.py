"""The Form/File codec seam and the reference ``base64_uploads`` codec:
``form_models`` sees what a per-parameter view cannot, ``build_multipart``
normalizes repeated parts the way httpx wants them, and the codec's verdicts
are structured errors with codes — all before anything is dispatched."""

import base64
from enum import Enum
from typing import Annotated, Any, get_args, get_origin

import pytest
from fastapi import Depends, FastAPI, File, Form
from fastapi.security.oauth2 import OAuth2PasswordRequestForm
from pydantic import BaseModel

from fastapi_mcp_neo.form_codec import (
    FormCodec,
    FormCodecError,
    build_multipart,
    form_models,
    is_form_annotation,
)
from fastapi_mcp_neo.form_codecs import FilePart, base64_uploads
from fastapi_mcp_neo.handler import RouterGraphQLHandler
from fastapi_mcp_neo.scanner import RouterScanner
from tests.support.apps import uploads_app

B64 = base64.b64encode(b"hello world").decode()


def _route(app: FastAPI, path: str):
    return next(r for r in app.routes if getattr(r, "path", None) == path)


class TestFormModels:
    def test_oauth_password_form_is_visible_as_a_model(self):
        models = form_models(_route(uploads_app(), "/token"))
        assert OAuth2PasswordRequestForm in models

    def test_plain_upload_route_has_no_form_model(self):
        assert form_models(_route(uploads_app(), "/upload/{bucket}")) == ()

    def test_nested_dependency_form_is_found(self):
        class TenantForm(BaseModel):
            pass

        def tenant(x_code: Annotated[str, Form()]) -> str:
            return x_code

        app = FastAPI()

        @app.post("/x")
        async def x(t: Annotated[str, Depends(tenant)]) -> dict:
            return {}

        assert form_models(_route(app, "/x")) == (tenant,)

    def test_route_without_a_dependant(self):
        assert form_models(object()) == ()


class TestBuildMultipart:
    def test_tuple_or_list_values_both_normalize(self):
        content, ctype = build_multipart(
            {"note": "n", "tags": ["a", "b"]},
            {
                "doc": [("a.txt", b"A", "text/plain"), ("b.txt", b"B", "text/plain")],
                "one": ("o", b"1"),
            },
        )
        assert ctype.startswith("multipart/form-data; boundary=")
        body = content.decode()
        assert 'name="tags"' in body and body.count('name="tags"') == 2
        assert body.count('name="doc"') == 2 and 'name="one"' in body
        assert 'filename="b.txt"' in body and "Content-Type: text/plain" in body

    def test_multipart_helper_is_a_form_codec_shape(self):
        assert isinstance(base64_uploads(), FormCodec)


class TestArgumentType:
    @staticmethod
    def _types(app: FastAPI, path: str, **options: Any) -> dict[str, Any]:
        codec = base64_uploads(**options)
        routes, _ = RouterScanner(
            app, allow_mutation=True, form_codec=codec, passthrough_headers=[]
        ).scan()
        route = next(r for r in routes if r.path == path)
        return {p.name: p.annotation for p in route.form_params}

    def test_files_become_file_part(self):
        types = self._types(uploads_app(), "/upload/{bucket}")
        assert types["doc"] is FilePart
        assert types["note"] is str and types["tags"] == list[str] and types["retry"] is int
        assert "limit" not in types and "x_tenant" not in types and "bucket" not in types

    def test_file_array_becomes_list_of_file_part(self):
        (docs,) = self._types(uploads_app(), "/many").values()
        assert get_origin(docs) is list and get_args(docs) == (FilePart,)

    def test_oauth_token_route_is_declined_by_default(self):
        routes, skips = RouterScanner(
            uploads_app(), allow_mutation=True, form_codec=base64_uploads()
        ).scan()
        assert "/token" not in {r.path for r in routes}
        (reason,) = [s.reason for s in skips if s.path == "/token"]
        assert "form codec declined parameter" in reason and "POST /token" in reason

    def test_oauth_token_route_can_be_allowed(self):
        routes, _ = RouterScanner(
            uploads_app(),
            allow_mutation=True,
            form_codec=base64_uploads(allow_oauth_token_route=True),
        ).scan()
        token = next(r for r in routes if r.path == "/token")
        assert {p.name for p in token.form_params} >= {"username", "password"}

    def test_complex_form_field_is_declined(self):
        class Inner(BaseModel):
            x: int

        app = FastAPI()

        @app.post("/c")
        async def c(payload: Annotated[Inner, Form()]) -> dict:
            return {}

        routes, skips = RouterScanner(app, form_codec=base64_uploads()).scan()
        assert routes == [] and "declined parameter 'payload'" in skips[0].reason

    def test_is_form_annotation(self):
        assert is_form_annotation(Form()) and is_form_annotation(File())
        assert not is_form_annotation("x")


class TestEncode:
    @staticmethod
    def _form_params(app: FastAPI, path: str) -> dict[str, Any]:
        routes, skips = RouterScanner(app, allow_mutation=True, form_codec=base64_uploads()).scan()
        assert not [s for s in skips if s.path == path]
        return {p.name: p for p in next(r for r in routes if r.path == path).form_params}

    @staticmethod
    def _parse(content: bytes, ctype: str) -> dict[str, list[Any]]:
        """Decode with Starlette's parser — the one FastAPI uses."""
        import asyncio

        from starlette.datastructures import UploadFile
        from starlette.requests import Request

        async def run() -> dict[str, list[Any]]:
            delivered = False

            async def receive():
                nonlocal delivered
                if delivered:
                    return {"type": "http.disconnect"}
                delivered = True
                return {"type": "http.request", "body": content, "more_body": False}

            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/",
                    "query_string": b"",
                    "headers": [(b"content-type", ctype.encode())],
                },
                receive,
            )
            form = await request.form()
            out: dict[str, list[Any]] = {}
            for key in form.keys():
                out[key] = []
                for item in form.getlist(key):
                    if isinstance(item, UploadFile):
                        out[key].append((item.filename, await item.read(), item.content_type))
                    else:
                        out[key].append((None, str(item).encode(), None))
            return out

        return asyncio.run(run())

    def test_multipart_carries_files_and_scalars(self):
        params = self._form_params(uploads_app(), "/upload/{bucket}")

        class R:
            form_params = tuple(params.values())

        content, ctype = base64_uploads().encode(
            R(),
            {
                "doc": FilePart(filename="a.txt", media_type="text/plain", data_base64=B64),
                "note": "n",
                "tags": ["a", "b"],
                "retry": 3,
            },
        )
        parsed = self._parse(content, ctype)
        assert parsed["doc"] == [("a.txt", b"hello world", "text/plain")]
        assert parsed["note"] == [(None, b"n", None)] and parsed["tags"] == [
            (None, b"a", None),
            (None, b"b", None),
        ]
        assert parsed["retry"] == [(None, b"3", None)]

    def test_bool_and_enum_render_as_text(self):
        class Flag(str, Enum):
            on = "on"

        params = self._form_params(_scalar_app(Flag), "/s")

        class R:
            form_params = tuple(params.values())

        content, ctype = base64_uploads().encode(R(), {"flag": Flag.on, "yes": True, "no": False})
        parsed = self._parse(content, ctype)
        assert parsed["flag"] == [(None, b"on", None)]
        assert parsed["yes"] == [(None, b"true", None)] and parsed["no"] == [(None, b"false", None)]

    @pytest.mark.parametrize(
        "value,code",
        [
            (FilePart(filename="a", data_base64="!!!"), "INVALID_BASE64"),
            (FilePart(filename="", data_base64=B64), "UNSAFE_FILENAME"),
            (FilePart(filename="..", data_base64=B64), "UNSAFE_FILENAME"),
            (FilePart(filename="x" * 300, data_base64=B64), "UNSAFE_FILENAME"),
            ("not a part", "INVALID_FILE"),
        ],
    )
    def test_verdicts_are_coded_errors(self, value: Any, code: str):
        params = self._form_params(uploads_app(), "/upload/{bucket}")

        class R:
            form_params = tuple(params.values())

        with pytest.raises(FormCodecError) as info:
            base64_uploads().encode(R(), {"doc": value, "note": "n"})
        assert info.value.code == code and info.value.details["parameter"] == "doc"

    def test_path_separators_are_stripped_to_a_bare_name(self):
        params = self._form_params(uploads_app(), "/upload/{bucket}")

        class R:
            form_params = tuple(params.values())

        content, ctype = base64_uploads().encode(
            R(), {"doc": FilePart(filename="../../etc/passwd", data_base64=B64), "note": "n"}
        )
        assert self._parse(content, ctype)["doc"] == [
            ("passwd", b"hello world", "application/octet-stream")
        ]

    def test_size_and_media_type_limits(self):
        params = self._form_params(uploads_app(), "/upload/{bucket}")

        class R:
            form_params = tuple(params.values())

        codec = base64_uploads(max_file_bytes=5, media_type_allowlist={"application/pdf"})
        with pytest.raises(FormCodecError) as too_big:
            codec.encode(
                R(),
                {
                    "doc": FilePart(filename="a", media_type="application/pdf", data_base64=B64),
                    "note": "n",
                },
            )
        assert too_big.value.code == "FILE_TOO_LARGE" and too_big.value.details == {
            "parameter": "doc",
            "size": 11,
            "max_file_bytes": 5,
        }
        with pytest.raises(FormCodecError) as media:
            codec.encode(
                R(),
                {
                    "doc": FilePart(
                        filename="a",
                        media_type="text/plain",
                        data_base64=base64.b64encode(b"x").decode(),
                    ),
                    "note": "n",
                },
            )
        assert media.value.code == "UNSUPPORTED_MEDIA_TYPE"

    def test_missing_required_part(self):
        params = self._form_params(uploads_app(), "/upload/{bucket}")

        class R:
            form_params = tuple(params.values())

        with pytest.raises(FormCodecError) as info:
            base64_uploads().encode(R(), {"note": "n"})
        assert info.value.code == "MISSING_FILE"


def _scalar_app(flag: type) -> FastAPI:
    app = FastAPI()

    @app.post("/s")
    async def s(
        flag: Annotated[flag, Form()],  # type: ignore[valid-type]
        yes: Annotated[bool, Form()],
        no: Annotated[bool, Form()],
    ) -> dict:
        return {}

    return app


class TestScannerContract:
    def test_without_a_codec_the_route_skips_with_the_hint(self):
        _, skips = RouterScanner(uploads_app(), allow_mutation=True).scan()
        (reason,) = [s.reason for s in skips if s.path == "/upload/{bucket}"]
        assert "without a form codec" in reason and "form_codec=" in reason

    def test_mixed_json_body_and_form_skips(self):
        class Payload(BaseModel):
            x: int

        app = FastAPI()

        @app.post("/mix")
        async def mix(payload: Payload, note: Annotated[str, Form()]) -> dict:
            return {}

        routes, skips = RouterScanner(app, form_codec=base64_uploads()).scan()
        assert routes == [] and "JSON body and form/file parameter 'note'" in skips[0].reason

    def test_optional_file_is_not_required(self):
        routes, _ = RouterScanner(
            uploads_app(), allow_mutation=True, form_codec=base64_uploads()
        ).scan()
        (p,) = next(r for r in routes if r.path == "/optional").form_params
        assert p.required is False and p.annotation is FilePart

    def test_description_rides_along(self):
        routes, _ = RouterScanner(
            uploads_app(), allow_mutation=True, form_codec=base64_uploads()
        ).scan()
        (doc,) = [
            p
            for p in next(r for r in routes if r.path == "/upload/{bucket}").form_params
            if p.name == "doc"
        ]
        assert doc.description == "the document"

    def test_form_field_colliding_with_a_query_name_skips(self):
        app = FastAPI()

        @app.post("/c")
        async def c(q: int, q_: Annotated[str, Form(alias="q")]) -> dict:  # type: ignore[valid-type]
            return {}

        routes, skips = RouterScanner(app, form_codec=base64_uploads()).scan()
        assert routes == [] and "two parameters map to GraphQL argument 'q'" in skips[0].reason

    def test_handler_plumbs_the_codec_and_sdl_shows_file_part(self):
        from graphql import print_schema

        handler = RouterGraphQLHandler(uploads_app(), form_codec=base64_uploads())
        assert handler.form_codec is not None
        sdl = print_schema(handler.schema)
        assert "input FilePartInput {" in sdl and "doc: FilePartInput!" in sdl
        assert "docs: [FilePartInput!]" in sdl
        assert handler.readiness().skips == () or all(
            s.path != "/upload/{bucket}" for s in handler.readiness().skips
        )
