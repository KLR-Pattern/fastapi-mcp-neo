"""Form/File routes through the codec, end to end at the handler and in
tools mode: the agent passes base64 JSON, the route receives a real
multipart request with its path/query/header arguments and the header
layers intact, the codec's verdicts stop the call before the route runs,
and the OAuth token endpoint stays out of the schema unless allowed."""

import base64

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from fastapi_mcp_neo import FastAPIMCP
from fastapi_mcp_neo.form_codecs import base64_uploads
from fastapi_mcp_neo.handler import RouterGraphQLHandler
from tests.support.apps import uploads_app

B64 = base64.b64encode(b"hello world").decode()
UPLOAD_DOC = f"""
mutation($t: [String!]!) {{
  files {{
    upload(
      bucket: "docs"
      doc: {{filename: "a.txt", media_type: "text/plain", data_base64: "{B64}"}}
      note: "n"
      tags: $t
      retry: 3
      limit: 25
      x_tenant: "acme"
    ) {{
      filename content_type size note tags names path_value query_value tenant authorization
    }}
  }}
}}
"""


class TestExecute:
    async def test_upload_round_trip_with_every_other_argument_kind(self, make_handler):
        handler = make_handler(uploads_app(), form_codec=base64_uploads(), passthrough_headers=[])
        result = await handler.execute(UPLOAD_DOC, variables={"t": ["a", "b"]})
        assert result["data"]["files"]["upload"] == {
            "filename": "a.txt",
            "content_type": "text/plain",
            "size": 11,
            "note": "n",
            "tags": ["a", "b"],
            "names": [],
            "path_value": "docs",
            "query_value": 25,
            "tenant": "acme",
            "authorization": None,
        }

    async def test_file_array(self, make_handler):
        handler = make_handler(uploads_app(), form_codec=base64_uploads())
        doc = (
            'mutation { files { many(docs: [{filename: "x.txt", data_base64: '
            f'"{B64}"}}, {{filename: "y.txt", data_base64: "{B64}"}}]) {{ names }} }} }}'
        )
        assert (await handler.execute(doc))["data"]["files"]["many"] == {
            "names": ["x.txt", "y.txt"]
        }

    async def test_optional_file_omitted(self, make_handler):
        handler = make_handler(uploads_app(), form_codec=base64_uploads())
        assert (await handler.execute("mutation { files { optional { filename } } }"))["data"][
            "files"
        ]["optional"]["filename"] is None

    async def test_verdict_stops_before_the_route(self, make_handler):
        app = uploads_app()
        handler = make_handler(
            app, form_codec=base64_uploads(max_file_bytes=4), passthrough_headers=[]
        )
        doc = UPLOAD_DOC  # 11 bytes > 4
        result = await handler.execute(doc, variables={"t": []})
        error = result["errors"][0]
        assert error["path"] == ["files", "upload"]
        assert error["extensions"] == {
            "code": "FILE_TOO_LARGE",
            "parameter": "doc",
            "size": 11,
            "max_file_bytes": 4,
        }
        assert result["data"]["files"]["upload"] is None

    async def test_passthrough_authorization_rides_the_multipart_request(self, make_handler):
        from fastapi import Request, UploadFile

        app = uploads_app()

        @app.post("/authed", tags=["files"])
        async def authed(doc: UploadFile, request: Request) -> dict:
            return {"authorization": request.headers.get("authorization"), "name": doc.filename}

        handler = make_handler(
            app, form_codec=base64_uploads(), passthrough_headers=["authorization"]
        )
        doc = f'mutation {{ files {{ authed(doc: {{filename: "a", data_base64: "{B64}"}}) }} }}'
        result = await handler.execute(doc, headers={"authorization": "Bearer jwt-alice"})
        assert result["data"]["files"]["authed"] == {
            "authorization": "Bearer jwt-alice",
            "name": "a",
        }


class TestToolsMode:
    async def test_tool_takes_the_file_part_object(self):
        mcp = FastAPIMCP(
            uploads_app(), mode="tools", form_codec=base64_uploads(), passthrough_headers=[]
        )
        async with Client(mcp.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
            upload = tools["upload"].inputSchema
            assert upload["properties"]["doc"] == {
                "type": "object",
                "properties": {
                    "filename": {"type": "string"},
                    "media_type": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "default": "application/octet-stream",
                    },
                    "data_base64": {"type": "string"},
                },
                "required": ["filename", "data_base64"],
            }
            assert "doc" in upload["required"]
            r = await client.call_tool(
                "upload",
                {
                    "bucket": "docs",
                    "doc": {"filename": "a.txt", "data_base64": B64},
                    "note": "n",
                    "x_tenant": "acme",
                },
            )
            data = r.structured_content["data"]
            assert (
                data["filename"],
                data["size"],
                data["note"],
                data["path_value"],
                data["tenant"],
            ) == (
                "a.txt",
                11,
                "n",
                "docs",
                "acme",
            )

    async def test_tool_error_carries_the_code(self):
        mcp = FastAPIMCP(
            uploads_app(), mode="tools", form_codec=base64_uploads(), passthrough_headers=[]
        )
        async with Client(mcp.mcp) as client:
            with pytest.raises(ToolError, match="INVALID_BASE64"):
                await client.call_tool(
                    "upload",
                    {
                        "bucket": "b",
                        "doc": {"filename": "a", "data_base64": "!!"},
                        "note": "n",
                        "x_tenant": "t",
                    },
                )


class TestOAuthTokenEndpoint:
    def test_excluded_by_default(self):
        handler = RouterGraphQLHandler(uploads_app(), form_codec=base64_uploads())
        assert "/token" not in {r.path for r in handler.routes}
        (skip,) = [s for s in handler.readiness().skips if s.path == "/token"]
        assert "declined parameter" in skip.reason and "POST /token" in skip.reason

    def test_allowed_explicitly(self):
        handler = RouterGraphQLHandler(
            uploads_app(), form_codec=base64_uploads(allow_oauth_token_route=True)
        )
        assert "/token" in {r.path for r in handler.routes}

    def test_without_a_codec_nothing_changes(self):
        handler = RouterGraphQLHandler(uploads_app())
        assert {r.path for r in handler.routes} == {"/ping"}
        reasons = {s.path: s.reason for s in handler.readiness().skips}
        assert "without a form codec" in reasons["/upload/{bucket}"]
        assert "without a form codec" in reasons["/token"]
