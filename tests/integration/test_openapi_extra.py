"""Root OpenAPI document metadata + generic exposure predicate (#openapi_extra).

The bridge carries the route's own ``openapi_extra`` overlaid with the
non-standard keys of the operation in ``app.openapi()`` (root document wins),
never interprets a key, and lets the deployment supply the exposure
predicate through ``openapi_extra_filter``."""

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from fastapi_mcp_neo import FastAPIMCP, RouterGraphQLHandler, RouterScanner
from tests.support.models import ItemOut


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/items", response_model=list[ItemOut], tags=["shop"])
    async def list_items():
        return [ItemOut(id=1, name="a")]

    @app.get("/hidden", response_model=ItemOut, tags=["shop"])
    async def hidden_item():
        return ItemOut(id=2, name="b")

    @app.post(
        "/items",
        response_model=ItemOut,
        tags=["shop"],
        openapi_extra={
            "x-my-exposure": "EXCLUDED",
            "x-my-confirmation": True,
            "custom-extra": {"k": 1},
        },
    )
    async def create_item(payload: dict):
        return ItemOut(id=3, name="c")

    # Mark /hidden via the route's own openapi_extra too
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == "/hidden":
            route.openapi_extra = {"x-my-exposure": "EXCLUDED"}
    return app


class TestOpenAPIExtraCapture:
    def test_route_openapi_extra_is_carried_verbatim(self):
        routes, _ = RouterScanner(_app()).scan()
        by_path = {(r.method, r.path): r for r in routes}
        create = by_path[("POST", "/items")]
        assert create.openapi_extra == {
            "x-my-exposure": "EXCLUDED",
            "x-my-confirmation": True,
            "custom-extra": {"k": 1},
        }
        assert by_path[("GET", "/items")].openapi_extra == {}

    def test_root_openapi_post_processing_is_respected(self):
        class CustomOpenAPI(FastAPI):
            def openapi(self):
                doc = super().openapi()
                operation = doc["paths"]["/items"]["get"]
                operation["x-root-marker"] = "from-root"
                operation["summary"] = "changed by post-processing"
                return doc

        app = CustomOpenAPI()

        @app.get("/items", response_model=list[ItemOut], tags=["shop"])
        async def list_items():
            return []

        routes, _ = RouterScanner(app).scan()
        route = routes[0]
        assert route.openapi_extra["x-root-marker"] == "from-root"
        # standard fields stay out of openapi_extra
        assert "summary" not in route.openapi_extra
        assert "operationId" not in route.openapi_extra

    def test_root_document_extensions_override_route_extras(self):
        class CustomOpenAPI(FastAPI):
            def openapi(self):
                doc = super().openapi()
                doc["paths"]["/x"]["get"]["x-marker"] = "root"
                return doc

        app = CustomOpenAPI()

        @app.get("/x", response_model=ItemOut, openapi_extra={"x-marker": "route"})
        async def x():
            return ItemOut(id=1, name="x")

        routes, _ = RouterScanner(app).scan()
        assert routes[0].openapi_extra["x-marker"] == "root"


class TestOpenAPIExtraFilter:
    def test_filter_excludes_declared_routes_with_recorded_skip(self):
        def filter_fn(extra):
            return extra.get("x-my-exposure") != "EXCLUDED"

        app = _app()
        handler = RouterGraphQLHandler(app, openapi_extra_filter=filter_fn)
        assert sorted((r.method, r.path) for r in handler.routes) == [
            ("GET", "/items")
        ]
        skips = {(s.method, s.path): s for s in handler.readiness().skips}
        assert skips[("GET", "/hidden")].reason == "excluded by openapi_extra_filter"
        assert skips[("POST", "/items")].reason == "excluded by openapi_extra_filter"

    def test_scanner_readiness_with_same_filter_matches_handler(self):
        filter_fn = lambda extra: extra.get("x-my-exposure") != "EXCLUDED"  # noqa: E731
        app = _app()
        report = RouterScanner(app, openapi_extra_filter=filter_fn).readiness()
        excluded = {
            (s.method, s.path)
            for s in report.skips
            if s.reason == "excluded by openapi_extra_filter"
        }
        assert excluded == {("GET", "/hidden"), ("POST", "/items")}

    def test_predicate_receives_extra_and_can_allow_all(self):
        seen = []

        def filter_fn(extra):
            seen.append(dict(extra))
            return True

        app = _app()
        handler = RouterGraphQLHandler(app, openapi_extra_filter=filter_fn)
        assert len(handler.routes) == 3
        assert any("x-my-confirmation" in extra for extra in seen)

    def test_predicate_exception_fails_construction_naming_route(self):
        def filter_fn(extra):
            raise RuntimeError("bad marker")

        with pytest.raises(ValueError, match="openapi_extra_filter failed for GET /items"):
            RouterGraphQLHandler(_app(), openapi_extra_filter=filter_fn)

    def test_non_callable_filter_is_rejected(self):
        with pytest.raises(TypeError, match="openapi_extra_filter"):
            RouterScanner(_app(), openapi_extra_filter="nope")
        with pytest.raises(TypeError, match="openapi_extra_filter"):
            RouterGraphQLHandler(_app(), openapi_extra_filter="nope")

    def test_fastapimcp_filter_narrows_tools_mode(self):
        mcp = FastAPIMCP(
            _app(),
            name="shop",
            mode="tools",
            openapi_extra_filter=lambda extra: extra.get("x-my-exposure")
            != "EXCLUDED",
        )
        assert [r.path for r in mcp.handler.routes] == ["/items"]
        # domain registry follows the filtered routes
        assert mcp.domains.summary()[0]["queries"] == 1
