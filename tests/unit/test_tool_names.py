"""Tools-mode tool naming: the ``name_from`` strategy feeds the first rung of
the collision ladder; everything above it (domain prefix, method + path,
numeric suffix) is unchanged, whichever vocabulary the base name comes from.
"""

from typing import Any

import pytest
from fastapi import APIRouter, FastAPI

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError
from fastapi_mcp_neo.handler import RouterGraphQLHandler
from fastapi_mcp_neo.mcp.route_tools import plan_route_tools, tool_name_strategy
from tests.support.models import ItemOut


def _app() -> FastAPI:
    """Two domains; inside ``shop`` two routes share the operation id
    ``items_get`` while their function names differ (``items``/``items_one``)."""

    shop = APIRouter(tags=["shop"])
    other = APIRouter(tags=["other"])

    @shop.get("/items", response_model=list[ItemOut], operation_id="items_get")
    async def items() -> list[ItemOut]:
        return []

    @shop.get("/items/{item_id}", response_model=ItemOut, operation_id="items_get")
    async def items_one(item_id: int) -> ItemOut:
        return ItemOut(id=item_id, name="x")

    @shop.get("/search", response_model=list[ItemOut], operation_id="items")
    async def items_search() -> list[ItemOut]:
        return []

    @other.get("/ping", response_model=ItemOut)
    async def ping() -> ItemOut:
        return ItemOut(id=1, name="x")

    app = FastAPI()
    app.include_router(shop)
    app.include_router(other)
    return app


def _names(handler: RouterGraphQLHandler, name_from) -> dict[str, str]:
    """``"METHOD /path" -> tool name`` for one plan."""
    plan = plan_route_tools(handler, name_from=name_from)
    return {f"{r.method} {r.path}": name for r, _f, _d, name in plan}


class TestDefault:
    def test_function_names_by_default(self):
        names = _names(RouterGraphQLHandler(_app()), "function")
        assert names == {
            "GET /items": "items",
            "GET /items/{item_id}": "items_one",
            "GET /search": "items_search",
            "GET /ping": "ping",
        }


class TestOperationId:
    def test_operation_ids_name_the_tools(self):
        names = _names(RouterGraphQLHandler(_app()), "operation_id")
        assert names["GET /ping"] == "ping", "no operation_id: falls back to the function name"
        # two routes share the operation id `items_get`: the ladder escalates
        # by domain prefix first, then method + path
        assert names["GET /items"] == "shop_items_get"
        assert names["GET /items/{item_id}"] == "items_get_get_items_item_id"
        # an operation_id equal to another route's FUNCTION name must not
        # collide with it: the base vocabulary is whatever the strategy yields
        assert names["GET /search"] == "items"

    def test_collision_ladder_starts_from_the_base_vocabulary(self):
        """A single route whose operation_id collides with nothing takes the
        bare operation_id; the function name is irrelevant."""
        app = FastAPI()

        @app.get("/x", response_model=ItemOut, operation_id="x_read")
        async def some_long_function_name() -> ItemOut:
            return ItemOut(id=1, name="x")

        assert _names(RouterGraphQLHandler(app), "operation_id") == {"GET /x": "x_read"}


class TestCallable:
    def test_callable_receives_the_route(self):
        app = _app()
        handler = RouterGraphQLHandler(app)
        def by_method_and_id(route: Any) -> str:
            return f"{route.method.lower()}_{route.operation_id or route.field_name}"

        names = _names(handler, by_method_and_id)
        assert names["GET /ping"] == "get_ping"
        # both /items routes yield `get_items_get`: the ladder adds the domain
        assert names["GET /items"] == "shop_get_items_get"


class TestValidation:
    def test_unknown_strategy_is_a_config_error(self):
        with pytest.raises(GQLMCPConfigError, match="name_from"):
            tool_name_strategy("operationId")

    def test_rejected_at_construction_not_at_registration(self):
        bad: Any = "nope"
        with pytest.raises(GQLMCPConfigError, match="name_from"):
            FastAPIMCP(_app(), mode="tools", name_from=bad)

    def test_strategy_objects(self):
        assert tool_name_strategy("function") is not tool_name_strategy("operation_id")
        fn = lambda route: route.field_name  # noqa: E731
        assert tool_name_strategy(fn) is fn
