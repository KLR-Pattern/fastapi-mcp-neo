"""Form/File routes over the real transport (tools mode): the agent's base64
JSON travels as a JSON-RPC argument, the invoker turns it into multipart,
the route sees a real upload — and the MCP SDK's whole-request body cap
(4 MiB by default) is the ceiling ``max_request_body_bytes`` raises."""

import base64

import pytest
from fastapi import FastAPI

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError
from fastapi_mcp_neo.form_codecs import base64_uploads
from tests.support.apps import uploads_app
from tests.support.mcp import http_client, jsonrpc, rpc_messages, streamable_post

BASE = "http://t"


class TestUploadOverHttp:
    async def test_tool_call_uploads_through_multipart(self):
        app = uploads_app()
        mcp = FastAPIMCP(
            app, mode="tools", form_codec=base64_uploads(), passthrough_headers=["authorization"]
        )
        mcp.mount_to(app, "/mcp", stateless_http=True)
        payload = base64.b64encode(b"x" * 2048).decode()
        async with http_client(app, base_url=BASE) as c:
            r = await streamable_post(
                c,
                "/mcp/",
                jsonrpc(
                    "tools/call",
                    {
                        "name": "upload",
                        "arguments": {
                            "bucket": "docs",
                            "doc": {
                                "filename": "a.bin",
                                "media_type": "application/x-thing",
                                "data_base64": payload,
                            },
                            "note": "n",
                            "x_tenant": "acme",
                        },
                    },
                ),
                headers={"authorization": "Bearer jwt-alice"},
            )
            assert r.status_code == 200
            result = rpc_messages(r)[0]["result"]
            assert not result.get("isError")
            data = result["structuredContent"]["data"]
            assert (
                data["filename"],
                data["content_type"],
                data["size"],
                data["authorization"],
            ) == (
                "a.bin",
                "application/x-thing",
                2048,
                "Bearer jwt-alice",
            )


class TestBodyCap:
    @staticmethod
    def _mount(host: FastAPI, **kw) -> FastAPIMCP:
        mcp = FastAPIMCP(
            uploads_app(), mode="tools", form_codec=base64_uploads(), passthrough_headers=[]
        )
        mcp.mount_to(host, "/mcp", stateless_http=True, **kw)
        return mcp

    @staticmethod
    def _upload_call(size: int) -> dict:
        payload = base64.b64encode(b"x" * size).decode()
        return jsonrpc(
            "tools/call",
            {
                "name": "upload",
                "arguments": {
                    "bucket": "b",
                    "doc": {"filename": "big.bin", "data_base64": payload},
                    "note": "n",
                    "x_tenant": "t",
                },
            },
        )

    async def test_default_cap_rejects_a_five_mib_request(self):
        host = FastAPI()
        self._mount(host)
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp/", self._upload_call(4 << 20))  # ~5.6 MiB base64
            assert r.status_code == 413, "the SDK's 4 MiB cap stands"

    async def test_raised_cap_lets_it_through(self):
        host = FastAPI()
        self._mount(host, max_request_body_bytes=8 << 20)
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp/", self._upload_call(4 << 20))
            assert r.status_code == 200
            data = rpc_messages(r)[0]["result"]["structuredContent"]["data"]
            assert data["size"] == 4 << 20

    def test_not_combinable_with_a_factory(self):
        from fastmcp import FastMCP

        mcp = FastAPIMCP(uploads_app(), mode="tools", fastmcp_factory=lambda **kw: FastMCP(**kw))
        with pytest.raises(GQLMCPConfigError, match="max_request_body_bytes cannot be combined"):
            mcp.mount_to(FastAPI(), max_request_body_bytes=1 << 20)

    def test_must_be_positive(self):
        mcp = FastAPIMCP(uploads_app(), mode="tools")
        with pytest.raises(GQLMCPConfigError, match="positive"):
            mcp.http_app(max_request_body_bytes=0)
