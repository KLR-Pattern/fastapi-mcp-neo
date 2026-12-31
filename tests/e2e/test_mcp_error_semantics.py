"""MCP-facing error/result semantics (#17): isError vs envelope in
graphql/progressive modes, configurable tools-mode success envelope,
error_mapper codes over MCP, and response limits."""

import pytest
from fastapi import FastAPI
from fastmcp import Client
from fastmcp.exceptions import ToolError

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError, MappedError
from tests.support.apps import users_app
from tests.support.mcp import tool_payload


class TestErrorsAsToolError:
    async def test_default_graphql_field_error_stays_in_envelope(self):
        mcp = FastAPIMCP(users_app(), name="users", mode="graphql")
        async with Client(mcp.mcp) as client:
            r = await client.call_tool(
                "graphql_query", {"query": "{ iam { get_user(user_id: 999) { id } } }"}
            )
        payload = tool_payload(r)
        assert payload["success"] is True
        assert payload["data"]["errors"]

    async def test_graphql_strict_field_error_rides_is_error(self):
        mcp = FastAPIMCP(
            users_app(), name="users", mode="graphql", errors_as_tool_error=True
        )
        async with Client(mcp.mcp) as client:
            with pytest.raises(ToolError, match=r"\[HTTP_404\]"):
                await client.call_tool(
                    "graphql_query",
                    {"query": "{ iam { get_user(user_id: 999) { id } } }"},
                )

    async def test_graphql_strict_validation_error_rides_is_error(self):
        mcp = FastAPIMCP(
            users_app(), name="users", mode="graphql", errors_as_tool_error=True
        )
        async with Client(mcp.mcp) as client:
            with pytest.raises(ToolError, match="Cannot query field"):
                await client.call_tool("graphql_query", {"query": "{ nope }"})

    async def test_progressive_strict_error_rides_is_error(self):
        mcp = FastAPIMCP(
            users_app(), name="users", mode="progressive", errors_as_tool_error=True
        )
        async with Client(mcp.mcp) as client:
            with pytest.raises(ToolError, match=r"\[HTTP_404\]"):
                await client.call_tool(
                    "graphql_query",
                    {"query": "{ iam { get_user(user_id: 999) { id } } }"},
                )


class TestResultEnvelope:
    async def test_default_data_envelope(self):
        mcp = FastAPIMCP(users_app(), name="users", mode="tools")
        async with Client(mcp.mcp) as client:
            r = await client.call_tool("get_user", {"user_id": 1})
        assert r.structured_content == {
            "data": {"id": 1, "name": "alice", "email": "a@x.io"}
        }

    async def test_direct_returns_rest_payload_shape(self):
        mcp = FastAPIMCP(
            users_app(), name="users", mode="tools", result_envelope="direct"
        )
        async with Client(mcp.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
            r = await client.call_tool("get_user", {"user_id": 1})
        assert r.structured_content == {
            "id": 1,
            "name": "alice",
            "email": "a@x.io",
        }
        schema = tools["get_user"].outputSchema
        assert schema["type"] == "object"
        assert "data" not in schema.get("properties", {})

    async def test_callable_envelope(self):
        seen = []

        def envelope(route, data):
            seen.append((route.path, data))
            return {"payload": data}

        mcp = FastAPIMCP(
            users_app(), name="users", mode="tools", result_envelope=envelope
        )
        async with Client(mcp.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
            r = await client.call_tool("get_user", {"user_id": 1})
        assert r.structured_content == {
            "payload": {"id": 1, "name": "alice", "email": "a@x.io"}
        }
        assert seen[0][0] == "/users/{user_id}"
        assert tools["get_user"].outputSchema is None

    async def test_direct_scalar_payload_has_no_output_schema(self):
        app = FastAPI()

        @app.get("/count")
        async def count() -> int:
            return 7

        mcp = FastAPIMCP(
            app, name="count", mode="tools", result_envelope="direct"
        )
        async with Client(mcp.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
            r = await client.call_tool("count", {})
        assert tools["count"].outputSchema is None
        assert r.structured_content == {"result": 7} or r.content[0].text == "7"

    def test_unknown_result_envelope_is_a_config_error(self):
        with pytest.raises(GQLMCPConfigError, match="result_envelope"):
            FastAPIMCP(users_app(), name="users", mode="tools", result_envelope="bogus")


class TestErrorMapperOverMcp:
    async def test_mapped_code_and_message_reach_tools_mode(self):
        def mapper(err):
            return MappedError(message="item vanished", code="ITEM_GONE")

        mcp = FastAPIMCP(
            users_app(), name="users", mode="tools", error_mapper=mapper
        )
        async with Client(mcp.mcp) as client:
            with pytest.raises(ToolError, match=r"\[ITEM_GONE\] item vanished"):
                await client.call_tool("get_user", {"user_id": 999})

    async def test_response_limit_surfaces_as_field_error(self):
        mcp = FastAPIMCP(
            users_app(), name="users", mode="graphql", max_response_bytes=5
        )
        async with Client(mcp.mcp) as client:
            r = await client.call_tool(
                "graphql_query", {"query": "{ iam { get_user(user_id: 1) { id } } }"}
            )
        payload = tool_payload(r)
        assert payload["data"]["errors"][0]["extensions"]["code"] == "RESPONSE_TOO_LARGE"
