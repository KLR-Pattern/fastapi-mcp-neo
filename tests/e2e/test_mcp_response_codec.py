"""Responses that are not JSON over the real transport (tools mode): the
tool's outputSchema follows the field type the codec chose, and a download
reaches the agent as a base64 payload — never as a mangled string."""

import base64

from fastapi import FastAPI

from fastapi_mcp_neo import FastAPIMCP
from fastapi_mcp_neo.response_codecs import media_responses
from tests.support.apps import downloads_app
from tests.support.mcp import http_client, jsonrpc, rpc_messages, streamable_post

BASE = "http://t"
ZIP = b"PK\x03\x04\x14\x00\x08\x00\x08\xaa\x9b"


async def _tools(client, path):
    r = await streamable_post(client, path, jsonrpc("tools/list", {}))
    return {t["name"]: t for t in rpc_messages(r)[0]["result"]["tools"]}


class TestToolsMode:
    async def test_download_tool_schema_and_result(self, tmp_path):
        (tmp_path / "1.bin").write_bytes(ZIP)
        host = FastAPI()
        mcp = FastAPIMCP(downloads_app(tmp_path), mode="tools", response_codec=media_responses())
        mcp.mount_to(host, "/mcp", stateless_http=True)
        async with http_client(host, base_url=BASE) as c:
            tools = await _tools(c, "/mcp/")
            (download,) = [t for n, t in tools.items() if n.startswith("download")]
            # The tool's outputSchema IS the field type the codec chose —
            # tools mode is built on graphql mode, nothing to keep in sync.
            data_schema = download["outputSchema"]["properties"]["data"]["anyOf"]
            assert {"type": "null"} in data_schema  # route fields null only themselves
            payload = next(s for s in data_schema if s != {"type": "null"})
            assert set(payload["properties"]) == {"filename", "media_type", "size", "data_base64"}
            assert payload["properties"]["size"] == {"type": "integer"}
            assert not [n for n in tools if n.startswith("events")]  # declined at scan time

            r = await streamable_post(
                c,
                "/mcp/",
                jsonrpc("tools/call", {"name": download["name"], "arguments": {"file_id": 1}}),
            )
            result = rpc_messages(r)[0]["result"]
            assert not result.get("isError")
            data = result["structuredContent"]["data"]
            assert (data["filename"], data["media_type"], data["size"]) == (
                "report.zip",
                "application/zip",
                len(ZIP),
            )
            assert base64.b64decode(data["data_base64"]) == ZIP

    async def test_text_tool_carries_exact_text(self):
        host = FastAPI()
        mcp = FastAPIMCP(downloads_app(), mode="tools", response_codec=media_responses())
        mcp.mount_to(host, "/mcp", stateless_http=True)
        async with http_client(host, base_url=BASE) as c:
            tools = await _tools(c, "/mcp/")
            (note,) = [t for n, t in tools.items() if n.startswith("note")]
            assert note["outputSchema"]["properties"]["data"]["anyOf"][0] == {"type": "string"}
            r = await streamable_post(
                c,
                "/mcp/",
                jsonrpc("tools/call", {"name": note["name"], "arguments": {"name": "a"}}),
            )
            result = rpc_messages(r)[0]["result"]
            assert not result.get("isError")
            assert result["structuredContent"]["data"] == '# a\n\n{"looks": "like json"}'
