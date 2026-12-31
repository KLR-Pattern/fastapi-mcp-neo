"""Native tools-mode results on the MCP wire, independent of GraphQL output."""

import base64
from typing import Annotated

import pytest
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastmcp import Client
from fastmcp.tools import ToolResult
from mcp.types import BlobResourceContents, EmbeddedResource, TextContent
from pydantic import BaseModel
from starlette.middleware.gzip import GZipMiddleware

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError, MappedError, ToolResponseAdapter
from fastapi_mcp_neo.form_codecs import base64_uploads


def _status_result(route, response):
    assert response.content.strip() in (b"", b"null")
    states = {202: "accepted_for_processing", 204: "completed_no_content"}
    return ToolResult(
        structured_content={
            "http_status": response.status_code,
            "state": states[response.status_code],
        }
    )


def _text_result(route, response):
    return ToolResult(content=[TextContent(type="text", text=response.text)])


async def _binary_result(route, response):
    return ToolResult(
        content=[
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri="https://files.example.test/report",
                    mimeType=response.headers["content-type"],
                    blob=base64.b64encode(response.content).decode("ascii"),
                ),
            )
        ]
    )


async def test_native_results_and_ordinary_json_schema():
    app = FastAPI()
    written = []

    @app.get("/ordinary")
    async def ordinary() -> int:
        return 42

    @app.post("/accepted", status_code=202)
    async def accepted() -> None:
        written.append("accepted")

    @app.delete("/completed", status_code=204)
    async def completed() -> None:
        written.append("completed")

    @app.get("/markdown", response_model=None)
    async def markdown() -> Response | JSONResponse:
        return Response("# exact\n\n**text**\n", media_type="text/markdown")

    @app.get("/binary", response_class=StreamingResponse)
    async def binary():
        async def chunks():
            yield b"\x00\xff"
            yield b"PDF"

        return StreamingResponse(chunks(), media_type="application/pdf")

    status = ToolResponseAdapter(
        _status_result,
        output_schema={
            "type": "object",
            "properties": {"http_status": {"type": "integer"}, "state": {"type": "string"}},
            "required": ["http_status", "state"],
        },
    )
    mcp = FastAPIMCP(
        app,
        mode="tools",
        max_response_bytes=1024,
        tool_response_adapters={
            ("POST", "/accepted"): status,
            ("DELETE", "/completed"): status,
            ("GET", "/markdown"): ToolResponseAdapter(_text_result),
            ("GET", "/binary"): ToolResponseAdapter(_binary_result),
        },
    )
    try:
        async with Client(mcp.mcp) as client:
            catalog = {tool.name: tool for tool in await client.list_tools()}
            assert catalog["ordinary"].output_schema["required"] == ["data"]
            assert catalog["markdown"].output_schema is None
            assert "fields" not in catalog["markdown"].input_schema["properties"]
            assert catalog["accepted"].output_schema == status.output_schema
            assert (await client.call_tool("ordinary")).structured_content == {"data": 42}
            for name, code, state in (
                ("accepted", 202, "accepted_for_processing"),
                ("completed", 204, "completed_no_content"),
            ):
                assert (await client.call_tool(name)).structured_content == {
                    "http_status": code,
                    "state": state,
                }
            result = await client.call_tool("markdown")
            assert (
                result.structured_content is None
                and result.content[0].text == "# exact\n\n**text**\n"
            )
            result = await client.call_tool("binary")
            assert result.structured_content is None
            assert base64.b64decode(result.content[0].resource.blob) == b"\x00\xffPDF"
        assert written == ["accepted", "completed"]
    finally:
        await mcp.handler.aclose()


async def test_structured_mapped_errors_and_prebuffer_size_limit():
    app = FastAPI()
    steps = []

    @app.get("/binary", response_class=StreamingResponse)
    async def binary():
        async def chunks():
            for index in range(10):
                steps.append(index)
                yield b"x" * 100

        return StreamingResponse(chunks(), media_type="application/octet-stream")

    @app.post("/upload")
    async def upload(file: Annotated[UploadFile, File()]) -> bool:
        raise AssertionError("the invalid file must fail before dispatch")

    @app.get("/missing")
    async def missing() -> int:
        raise HTTPException(404, "not here")

    def mapper(error):
        return (
            MappedError(error.message, "UPLOAD_INVALID") if error.code == "INVALID_BASE64" else None
        )

    mcp = FastAPIMCP(
        app,
        mode="tools",
        structured_tool_errors=True,
        max_response_bytes=150,
        form_codec=base64_uploads(),
        error_mapper=mapper,
        tool_response_adapters={
            ("GET", "/binary"): ToolResponseAdapter(_binary_result),
        },
    )
    try:
        async with Client(mcp.mcp) as client:
            for name, args, expected in (
                ("binary", {}, {"code": "RESPONSE_TOO_LARGE", "http_status": 200}),
                (
                    "upload",
                    {"file": {"filename": "x.pdf", "data_base64": "!!!"}},
                    {"code": "UPLOAD_INVALID"},
                ),
                ("missing", {}, {"code": "HTTP_404", "http_status": 404}),
            ):
                result = await client.call_tool(name, args, raise_on_error=False)
                assert result.is_error and result.structured_content == expected
                assert result.content[0].type == "text"
        assert steps == [0, 1]
    finally:
        await mcp.handler.aclose()


async def test_raw_tools_reject_an_incomplete_response():
    app = FastAPI()

    @app.get("/incomplete", response_class=StreamingResponse)
    async def incomplete():
        async def chunks():
            yield b"partial"
            raise RuntimeError("could not read the file")

        return StreamingResponse(chunks(), media_type="text/plain")

    mcp = FastAPIMCP(
        app,
        mode="tools",
        structured_tool_errors=True,
        max_response_bytes=1024,
        tool_response_adapters={
            ("GET", "/incomplete"): ToolResponseAdapter(_text_result),
        },
    )
    try:
        async with Client(mcp.mcp) as client:
            result = await client.call_tool("incomplete", raise_on_error=False)
            assert result.is_error
            assert result.structured_content == {"code": "INCOMPLETE_RESPONSE", "http_status": 502}
            assert "could not read the file" not in result.content[0].text
    finally:
        await mcp.handler.aclose()


@pytest.mark.parametrize("limit", [75, 150])
async def test_cap_checks_gzip_body_after_decoding(limit):
    app = FastAPI()
    app.add_middleware(GZipMiddleware, minimum_size=1)

    class Item(BaseModel):
        message: str

    @app.get("/item")
    async def item() -> Item:
        return Item(message="x" * 100)

    mcp = FastAPIMCP(app, mode="tools", max_response_bytes=limit, structured_tool_errors=True)
    try:
        async with Client(mcp.mcp) as client:
            result = await client.call_tool("item", raise_on_error=False)
            if limit == 75:
                assert result.is_error
                assert result.structured_content == {
                    "code": "RESPONSE_TOO_LARGE",
                    "http_status": 200,
                }
            else:
                assert result.structured_content == {"data": {"message": "x" * 100}}
    finally:
        await mcp.handler.aclose()


def test_options_are_tools_only_and_adapter_requires_a_limit():
    adapters = {("GET", "/markdown"): ToolResponseAdapter(_text_result)}
    with pytest.raises(GQLMCPConfigError, match="require mode='tools'"):
        FastAPIMCP(FastAPI(), mode="progressive", structured_tool_errors=True)
    with pytest.raises(GQLMCPConfigError, match="require max_response_bytes"):
        FastAPIMCP(FastAPI(), mode="tools", tool_response_adapters=adapters)


def test_adapter_must_match_an_exposed_route():
    app = FastAPI()

    @app.get("/ordinary")
    def ordinary() -> int:
        return 42

    with pytest.raises(GQLMCPConfigError, match="exactly one exposed tool route"):
        FastAPIMCP(
            app,
            mode="tools",
            max_response_bytes=1024,
            tool_response_adapters={
                ("GET", "/missing"): ToolResponseAdapter(_text_result),
            },
        )
