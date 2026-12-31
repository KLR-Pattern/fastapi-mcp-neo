"""route_policy over MCP: tools-mode name override, annotations/meta and
description reach the advertised tool; knowledge-backend marker shape
baseline runs end to end."""

from fastapi import FastAPI
from fastmcp import Client

from fastapi_mcp_neo import FastAPIMCP, RouteInfo, RoutePolicy
from tests.integration.test_route_policy import (
    knowledge_like_app,
    knowledge_route_policy,
)
from tests.support.apps import users_app


class TestToolsPolicyMetadata:
    async def test_tool_name_override_annotations_meta_description(self):
        def policy(route: RouteInfo):
            if route.field_name == "get_user":
                return RoutePolicy(
                    tool_name="fetch_user_profile",
                    description="Fetches one user profile.",
                    annotations={"readOnlyHint": False, "destructiveHint": False},
                    meta={"confirmationRequired": False, "owner": "iam"},
                )
            return None

        mcp = FastAPIMCP(
            users_app(), name="users", mode="tools", route_policy=policy
        )
        async with Client(mcp.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
        assert "fetch_user_profile" in tools
        assert "get_user" not in tools
        tool = tools["fetch_user_profile"]
        assert tool.description.startswith("Fetches one user profile.")
        assert tool.annotations.read_only_hint is False
        assert tool.annotations.destructive_hint is False
        assert tool.meta["confirmationRequired"] is False
        assert tool.meta["owner"] == "iam"

    async def test_tool_name_collision_ladder_still_applies(self):
        app = FastAPI()

        @app.get("/a", tags=["alpha"])
        async def a() -> dict:
            return {"a": 1}

        @app.get("/b", tags=["beta"])
        async def b() -> dict:
            return {"b": 2}

        mcp = FastAPIMCP(
            app,
            name="collide",
            mode="tools",
            route_policy=lambda route: RoutePolicy(tool_name="same"),
        )
        async with Client(mcp.mcp) as client:
            names = {t.name for t in await client.list_tools()}
        assert names == {"alpha_same", "beta_same"}

    async def test_excluded_route_absent_from_tools_catalog(self):
        mcp = FastAPIMCP(
            users_app(),
            name="users",
            mode="tools",
            route_policy=lambda route: (
                RoutePolicy(expose=False)
                if route.field_name == "create_user"
                else None
            ),
        )
        async with Client(mcp.mcp) as client:
            names = {t.name for t in await client.list_tools()}
        assert sorted(names) == ["get_user", "list_users"]
        assert mcp.handler.readiness().skips[0].reason == "excluded by route_policy"


class TestKnowledgeBackendBaselineE2E:
    async def test_knowledge_like_markers_drive_mode_tools(self):
        mcp = FastAPIMCP(
            knowledge_like_app(),
            name="knowledge",
            mode="tools",
            route_policy=knowledge_route_policy,
        )
        async with Client(mcp.mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}
        assert sorted(tools) == [
            "create_knowledge_set_endpoint",
            "delete_thing_endpoint",
            "list_spaces_endpoint",
        ]
        spaces = tools["list_spaces_endpoint"]
        assert spaces.annotations.read_only_hint is True
        assert spaces.annotations.destructive_hint is False
        assert spaces.meta["assistantPolicy"] == "DIRECT_EXECUTE"
        assert spaces.meta["x-knowledge-authz-permission"] == "READ"
        create = tools["create_knowledge_set_endpoint"]
        assert create.annotations.destructive_hint is True
        assert create.meta["x-knowledge-authz-entity-type"] == "SPACE"
