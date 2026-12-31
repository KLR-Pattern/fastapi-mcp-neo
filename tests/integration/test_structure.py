"""Explicit route selection and GraphQL layout (#23)."""

from typing import Annotated

import pytest
from fastapi import APIRouter, FastAPI, Form
from pydantic import BaseModel

from fastapi_mcp_neo import (
    GQLMCPConfigError,
    RoutePolicy,
    RouterGraphQLHandler,
    RouterScanner,
    StructureFolder,
    StructureLeaf,
)
from fastapi_mcp_neo.naming import DuplicateFieldError


def _homonyms():
    app = FastAPI()
    v1 = APIRouter(prefix="/v1")

    @v1.get("/spaces", tags=["spaces:read", "catalog"], include_in_schema=False)
    def list_items() -> str:
        return "spaces"

    @v1.get("/library", tags=["library"], openapi_extra={"x-visible": False})
    def list_items() -> str:  # noqa: F811 - intentionally the same route name
        return "library"

    app.include_router(v1)
    return app


def _veto(route):
    if route.openapi_extra.get("x-visible") is False:
        return RoutePolicy(expose=False)
    return None


async def test_exact_source_tag_and_multi_folder_execution(make_handler):
    spaces = StructureLeaf(field="list_items", tag="spaces:read")
    handler = make_handler(
        _homonyms(),
        structure=[
            StructureFolder("overview", leaves=[spaces]),
            StructureFolder("shared", children=[StructureFolder("items", leaves=[spaces])]),
        ],
        route_policy=_veto,
    )

    assert len(handler.routes) == 1
    assert handler.routes[0].tags == ("spaces:read", "catalog")
    assert handler.routes[0].domains == {("overview",), ("shared", "items")}
    result = await handler.execute("{ overview { list_items } shared { items { list_items } } }")
    assert result == {
        "data": {
            "overview": {"list_items": "spaces"},
            "shared": {"items": {"list_items": "spaces"}},
        }
    }
    assert handler.readiness().ready
    assert [record.path for record in handler.readiness().policy_excluded] == ["/v1/library"]


def test_ambiguity_is_not_resolved_by_policy():
    with pytest.raises(
        GQLMCPConfigError, match=r"ambiguous route:.*GET /v1/spaces.*GET /v1/library"
    ):
        RouterScanner(
            _homonyms(),
            structure=[StructureFolder("agent", leaves=["list_items"])],
            route_policy=_veto,
        ).scan()


def test_explicit_veto_fails_startup_and_names_folder_and_route():
    with pytest.raises(
        GQLMCPConfigError, match=r"agent.*list_items.*GET /v1/library.*route_policy"
    ):
        RouterGraphQLHandler(
            _homonyms(),
            structure=[
                StructureFolder("agent", leaves=[StructureLeaf("list_items", tag="library")]),
            ],
            route_policy=_veto,
        )


def test_openapi_filter_respects_root_only_marker():
    class CustomApp(FastAPI):
        def openapi(self):
            doc = super().openapi()
            doc["paths"]["/item/{item_id}"]["get"]["x-visible"] = False
            return doc

    app = CustomApp()

    @app.get("/item/{item_id:int}")
    def get_item(item_id: int) -> int:
        return item_id

    with pytest.raises(
        GQLMCPConfigError, match=r"agent.*GET /item/.*excluded by openapi_extra_filter"
    ):
        RouterGraphQLHandler(
            app,
            structure=[StructureFolder("agent", leaves=["get_item"])],
            openapi_extra_filter=lambda extra: extra.get("x-visible", True),
        )


@pytest.mark.parametrize("invalid_document", [False, True])
def test_broken_openapi_with_exposure_hook_fails_closed(invalid_document):
    class BrokenApp(FastAPI):
        def openapi(self):
            if invalid_document:
                return {}
            raise RuntimeError("could not generate")

    with pytest.raises(GQLMCPConfigError, match="structure exposure policy"):
        RouterScanner(
            BrokenApp(), structure=[StructureFolder("agent", leaves=["item"])], route_policy=_veto
        ).scan()


def test_unlisted_route_cannot_degrade_readiness_and_selected_deprecation_is_preserved():
    app = FastAPI()

    class Degrades(BaseModel):
        value: str | int

    @app.get("/unlisted")
    def unlisted() -> Degrades:
        return Degrades(value=1)

    @app.get("/selected", deprecated=True)
    def selected() -> int:
        return 2

    handler = RouterGraphQLHandler(
        app,
        exclude_deprecated=True,
        structure=[
            StructureFolder("agent", leaves=["selected"]),
        ],
    )
    assert handler.readiness().ready
    assert not handler.readiness().degraded_fields
    assert "@deprecated" in handler.get_sdl()
    assert "unlisted" not in handler.get_sdl()


def test_policy_exclusion_does_not_contribute_degraded_fields():
    app = FastAPI()

    class Degrades(BaseModel):
        value: str | int

    @app.get("/excluded", openapi_extra={"x-visible": False})
    def excluded() -> Degrades:
        return Degrades(value=1)

    @app.get("/visible")
    def visible() -> int:
        return 2

    report = RouterGraphQLHandler(app, route_policy=_veto).readiness()
    assert report.ready and not report.degraded_fields
    assert [s.path for s in report.policy_excluded] == ["/excluded"]


def test_selecting_one_of_two_identical_http_addresses_fails():
    app = FastAPI()

    @app.get("/items")
    def first() -> int:
        return 1

    @app.get("/items")
    def second() -> int:
        return 2

    with pytest.raises(GQLMCPConfigError, match=r"second.*GET /items.*duplicate HTTP"):
        RouterGraphQLHandler(app, structure=[StructureFolder("agent", leaves=["second"])])


def test_structure_does_not_override_bridge_limits():
    app = FastAPI()

    @app.post("/upload")
    def upload(text: Annotated[str, Form()]) -> str:
        return text

    with pytest.raises(GQLMCPConfigError, match=r"agent.*POST /upload.*form codec"):
        RouterGraphQLHandler(app, structure=[StructureFolder("agent", leaves=["upload"])])


def test_folder_names_cannot_take_the_query_root_type_name():
    handler = RouterGraphQLHandler(
        _homonyms(),
        structure=[
            StructureFolder(
                "_",
                leaves=[
                    StructureLeaf("list_items", tag="spaces:read"),
                ],
            )
        ],
    )
    assert handler.schema.query_type.fields["_"].type.of_type.name == "Query2"


def test_tag_disambiguation_does_not_rename_fields_within_a_folder():
    with pytest.raises(DuplicateFieldError, match="list_items"):
        RouterGraphQLHandler(
            _homonyms(),
            structure=[
                StructureFolder(
                    "agent",
                    leaves=[
                        StructureLeaf("list_items", tag="spaces:read"),
                        StructureLeaf("list_items", tag="library"),
                    ],
                )
            ],
        )


@pytest.mark.parametrize(
    ("structure", "message"),
    [
        ([], "at least one route"),
        ([StructureFolder("empty")], "no leaves or children"),
        ([StructureFolder("invalid-name", leaves=["list_items"])], "invalid GraphQL folder name"),
        ([StructureFolder("agent", leaves=["list_items"])] * 2, "duplicate structure folder"),
        ([StructureFolder("agent", leaves=["missing"])], "no matching FastAPI route"),
        (
            [StructureFolder("agent", leaves=[StructureLeaf("list_items", tag="spaces")])],
            "no matching FastAPI route",
        ),
        (
            [StructureFolder("agent", leaves=[StructureLeaf("list_items", tag="library")] * 2)],
            "listed twice",
        ),
    ],
)
def test_invalid_structure_fails_at_construction(structure, message):
    with pytest.raises(GQLMCPConfigError, match=message):
        RouterGraphQLHandler(_homonyms(), structure=structure)


@pytest.mark.parametrize("selector", ["include_tags", "exclude_tags"])
def test_structure_is_mutually_exclusive_with_tag_filters(selector):
    with pytest.raises(GQLMCPConfigError, match="cannot be combined"):
        RouterScanner(
            _homonyms(),
            structure=[StructureFolder("agent", leaves=["list_items"])],
            **{selector: []},
        )
