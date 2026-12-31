"""MCP GraphQL and progressive tools over a curated multi-level structure."""

import pytest
from fastapi import APIRouter, FastAPI
from fastmcp import Client

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError, StructureFolder, StructureLeaf
from tests.support.mcp import tool_payload


def _mcp(mode, *, writes=True):
    # Use the real path/name/tag shapes of a small subset of the adopter's
    # routers, without depending on the app or any of its upstream services.
    app = FastAPI()
    v1 = APIRouter(prefix="/v1")

    @v1.get("/v1-unused", tags=["internal"])
    def unrelated() -> str:
        return "not exposed"

    @v1.get("/space", tags=["space"])
    def list_space_endpoint() -> int:
        return 7

    @v1.post("/working-drafts/{draft_id}/save", tags=["working-drafts"])
    def save_working_draft_endpoint(draft_id: int) -> int:
        return draft_id

    app.include_router(v1)
    folders = [
        StructureFolder(
            "spaces",
            description="Browse spaces.",
            leaves=[
                StructureLeaf(field="list_space_endpoint", tag="space"),
            ],
        )
    ]
    if writes:
        folders.append(
            StructureFolder(
                "documents",
                description="Document authoring.",
                children=[
                    StructureFolder(
                        "drafts",
                        description="Working drafts.",
                        children=[
                            StructureFolder(
                                "publishing",
                                description="Save drafts here.",
                                leaves=[
                                    StructureLeaf(
                                        field="save_working_draft_endpoint", tag="working-drafts"
                                    ),
                                ],
                            ),
                        ],
                    ),
                ],
            )
        )
    return FastAPIMCP(app, mode=mode, structure=folders, allow_mutation=not writes)


@pytest.mark.parametrize("mode", ["graphql", "progressive"])
async def test_structure_registers_and_executes_selected_writes(mode):
    mcp = _mcp(mode)
    async with Client(mcp.mcp) as client:
        tools = {t.name for t in await client.list_tools()}
        assert "graphql_mutation" in tools
        if mode == "progressive":
            assert "list_mutations" in tools
            domains = tool_payload(await client.call_tool("list_domains", {}))["data"]["domains"]
            assert [(d["name"], d["queries"], d["mutations"]) for d in domains] == [
                ("documents", 0, 1),
                ("spaces", 1, 0),
            ]
            assert domains[0]["subdomains"] == ["drafts"]
            for path in ("documents", "documents:drafts:publishing"):
                sdl = tool_payload(await client.call_tool("get_query_schema", {"domain": path}))[
                    "data"
                ]["sdl"]
                assert "type Mutation" in sdl
                assert "list_space_endpoint" not in sdl
                assert "save_working_draft_endpoint" in sdl
                for description in ("Document authoring.", "Working drafts.", "Save drafts here."):
                    assert description in sdl
        else:
            sdl = tool_payload(await client.call_tool("get_schema", {}))["data"]["sdl"]
            assert "Browse spaces." in sdl
            assert "Document authoring." in sdl
            assert "not exposed" not in sdl
            assert "unrelated" not in sdl
        payload = tool_payload(
            await client.call_tool(
                "graphql_mutation",
                {
                    "mutation": "mutation { documents { drafts { publishing { "
                    "save_working_draft_endpoint(draft_id: 42) } } } }",
                },
            )
        )
        assert payload["data"]["data"]["documents"]["drafts"]["publishing"] == {
            "save_working_draft_endpoint": 42,
        }
    await mcp.handler.aclose()


async def test_no_mutation_tools_if_structure_selects_only_reads():
    mcp = _mcp("progressive", writes=False)
    async with Client(mcp.mcp) as client:
        names = {t.name for t in await client.list_tools()}
    assert {"graphql_mutation", "list_mutations"}.isdisjoint(names)
    assert "graphql_query" in names


def test_tools_mode_rejects_structure_before_scanning():
    with pytest.raises(GQLMCPConfigError, match="structure is only supported"):
        FastAPIMCP(FastAPI(), mode="tools", structure=[StructureFolder("spaces", leaves=["x"])])
