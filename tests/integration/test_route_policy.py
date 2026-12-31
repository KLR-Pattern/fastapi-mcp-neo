"""Generic per-route policy port: exposure + metadata decisions applied from
a deployment-side callback. Includes a baseline fixture mirroring the
knowledge-backend OpenAPI extra marker vocabulary (the framework itself
never knows those keys — the test side supplies the adapter)."""

import pytest
from fastapi import FastAPI

from fastapi_mcp_neo import (
    FastAPIMCP,
    GQLMCPConfigError,
    RouteInfo,
    RoutePolicy,
    RouterGraphQLHandler,
    RouterScanner,
)
from tests.support.models import ItemCreate, ItemOut


def knowledge_like_app() -> FastAPI:
    """Fixture mirroring knowledge-backend's current openapi_extra shape:
    exposure EXCLUDED, assistant policy enum, confirmation-required bool,
    approval summary and authz metadata."""

    class KnowledgeLikeAPI(FastAPI):
        def openapi(self):
            doc = super().openapi()
            # Root-document post-processing: one route is hidden at the
            # OpenAPI layer rather than on its decorator.
            doc["paths"]["/v1/post-hidden"]["get"]["x-knowledge-mcp-exposure"] = (
                "EXCLUDED"
            )
            return doc

    app = KnowledgeLikeAPI()

    @app.get(
        "/v1/example/hello",
        response_model=ItemOut,
        openapi_extra={
            "x-knowledge-mcp-exposure": "EXCLUDED",
            "x-knowledge-assistant-policy": "EXCLUDED",
        },
    )
    async def hello_endpoint() -> ItemOut:
        return ItemOut(id=1, name="hello")

    @app.get(
        "/v1/principal/current",
        response_model=ItemOut,
        openapi_extra={"x-knowledge-assistant-policy": "EXCLUDED"},
    )
    async def current_principal_endpoint() -> ItemOut:
        return ItemOut(id=2, name="me")

    @app.post(
        "/v1/knowledge-sets",
        response_model=ItemOut,
        openapi_extra={
            "x-knowledge-assistant-policy": "CONFIRM_REQUIRED",
            "x-knowledge-mcp-confirmation-required": True,
            "x-knowledge-authz-entity-type": "SPACE",
            "x-knowledge-authz-permission": "CREATE_KNOWLEDGE_SET",
        },
    )
    async def create_knowledge_set_endpoint(payload: ItemCreate) -> ItemOut:
        return ItemOut(id=3, name=payload.name)

    @app.get(
        "/v1/spaces",
        response_model=list[ItemOut],
        openapi_extra={
            "x-knowledge-assistant-policy": "DIRECT_EXECUTE",
            "x-knowledge-mcp-confirmation-required": False,
            "x-knowledge-authz-entity-type": "SPACE",
            "x-knowledge-authz-permission": "READ",
        },
    )
    async def list_spaces_endpoint() -> list[ItemOut]:
        return []

    @app.delete("/v1/things/{thing_id}", response_model=ItemOut)
    async def delete_thing_endpoint(thing_id: int) -> ItemOut:
        return ItemOut(id=thing_id, name="deleted")

    @app.get("/v1/post-hidden", response_model=ItemOut)
    async def post_hidden_endpoint() -> ItemOut:
        return ItemOut(id=9, name="hidden")

    return app


EXPOSURE = "x-knowledge-mcp-exposure"
CONFIRM = "x-knowledge-mcp-confirmation-required"
ASSISTANT = "x-knowledge-assistant-policy"
APPROVAL = "x-knowledge-assistant-approval-summary"
AUTHZ_KEYS = ("x-knowledge-authz-entity-type", "x-knowledge-authz-permission")
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def knowledge_route_policy(route: RouteInfo) -> RoutePolicy | None:
    extra = route.openapi_extra or {}
    assistant = extra.get(ASSISTANT)
    if extra.get(EXPOSURE) == "EXCLUDED" or assistant == "EXCLUDED":
        return RoutePolicy(expose=False)

    confirm = extra.get(CONFIRM)
    if confirm is None:
        confirm = route.method in _WRITE_METHODS
    if assistant == "CONFIRM_REQUIRED":
        confirm = True
    elif assistant == "DIRECT_EXECUTE" and CONFIRM not in extra:
        confirm = False

    meta: dict[str, object] = {}
    if assistant:
        meta["assistantPolicy"] = assistant
    if extra.get(APPROVAL):
        meta["approvalSummary"] = extra[APPROVAL]
    for key in AUTHZ_KEYS:
        if key in extra:
            meta[key] = extra[key]
    return RoutePolicy(
        annotations={
            "readOnlyHint": route.method not in _WRITE_METHODS,
            "destructiveHint": bool(confirm),
        },
        meta=meta or None,
    )


class TestKnowledgeBackendBaseline:
    def test_excluded_routes_are_dropped_and_recorded(self):
        handler = RouterGraphQLHandler(
            knowledge_like_app(), route_policy=knowledge_route_policy
        )
        names = {r.field_name for r in handler.routes}
        assert "hello_endpoint" not in names
        assert "current_principal_endpoint" not in names
        assert "post_hidden_endpoint" not in names
        assert "create_knowledge_set_endpoint" in names
        assert "list_spaces_endpoint" in names
        assert "delete_thing_endpoint" in names
        reasons = {
            (s.method, s.path): s.reason for s in handler.readiness().skips
        }
        assert reasons[("GET", "/v1/example/hello")] == "excluded by route_policy"
        assert reasons[("GET", "/v1/post-hidden")] == "excluded by route_policy"

    def test_root_openapi_post_processing_reaches_the_policy(self):
        seen: list[RouteInfo] = []

        def policy(route: RouteInfo):
            seen.append(route)
            return knowledge_route_policy(route)

        handler = RouterGraphQLHandler(knowledge_like_app(), route_policy=policy)
        hidden = next(r for r in seen if r.path == "/v1/post-hidden")
        assert hidden.openapi_extra["x-knowledge-mcp-exposure"] == "EXCLUDED"
        assert "/v1/post-hidden" not in {r.path for r in handler.routes}

    def test_confirmation_and_authz_metadata_are_attached(self):
        handler = RouterGraphQLHandler(
            knowledge_like_app(), route_policy=knowledge_route_policy
        )
        by_name = {r.field_name: r for r in handler.routes}
        create = by_name["create_knowledge_set_endpoint"]
        assert create.tool_annotations == {
            "readOnlyHint": False,
            "destructiveHint": True,
        }
        assert create.tool_meta == {
            "assistantPolicy": "CONFIRM_REQUIRED",
            "x-knowledge-authz-entity-type": "SPACE",
            "x-knowledge-authz-permission": "CREATE_KNOWLEDGE_SET",
        }
        spaces = by_name["list_spaces_endpoint"]
        assert spaces.tool_annotations == {
            "readOnlyHint": True,
            "destructiveHint": False,
        }
        assert spaces.tool_meta["assistantPolicy"] == "DIRECT_EXECUTE"
        delete = by_name["delete_thing_endpoint"]
        assert delete.tool_annotations == {
            "readOnlyHint": False,
            "destructiveHint": True,
        }

    def test_scanner_readiness_with_same_policy_matches_handler(self):
        app = knowledge_like_app()
        report = RouterScanner(app, route_policy=knowledge_route_policy).readiness()
        excluded = {
            (s.method, s.path)
            for s in report.skips
            if s.reason == "excluded by route_policy"
        }
        assert excluded == {
            ("GET", "/v1/example/hello"),
            ("GET", "/v1/principal/current"),
            ("GET", "/v1/post-hidden"),
        }
        assert report.ready is True
        assert report.policy_excluded == report.skips


class TestPolicyMetadata:
    def test_description_override_reaches_the_schema(self):
        app = FastAPI()

        @app.get("/items", response_model=list[ItemOut])
        async def list_items() -> list[ItemOut]:
            return []

        handler = RouterGraphQLHandler(
            app,
            route_policy=lambda route: RoutePolicy(
                description="Custom policy description"
            ),
        )
        assert "Custom policy description" in handler.get_sdl()

    def test_expose_true_and_none_keep_the_route(self):
        app = FastAPI()

        @app.get("/a", response_model=ItemOut)
        async def a() -> ItemOut:
            return ItemOut(id=1, name="a")

        @app.get("/b", response_model=ItemOut)
        async def b() -> ItemOut:
            return ItemOut(id=2, name="b")

        policies = {"a": True, "b": None}

        def policy(route: RouteInfo):
            value = policies[route.field_name]
            return None if value is None else RoutePolicy(expose=True)

        handler = RouterGraphQLHandler(app, route_policy=policy)
        assert {r.field_name for r in handler.routes} == {"a", "b"}

    def test_policy_cannot_overcome_hard_gates(self):
        app = FastAPI()

        @app.post("/write", response_model=ItemOut)
        async def write() -> ItemOut:
            return ItemOut(id=1, name="w")

        called: list[str] = []

        def policy(route: RouteInfo):
            called.append(route.field_name)
            return RoutePolicy(expose=True)

        routes, skips = RouterScanner(
            app, allow_mutation=False, route_policy=policy
        ).scan()
        assert routes == []
        assert called == []
        assert skips[0].reason.startswith("mutation endpoints are disabled")

    def test_route_policy_property_exposed_on_handler(self):
        app = FastAPI()

        @app.get("/a", response_model=ItemOut)
        async def a() -> ItemOut:
            return ItemOut(id=1, name="a")

        policy = lambda route: None  # noqa: E731
        handler = RouterGraphQLHandler(app, route_policy=policy)
        assert handler.route_policy is policy
        assert RouterGraphQLHandler(app).route_policy is None


class TestPolicyValidation:
    def _app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/a", response_model=ItemOut)
        async def a() -> ItemOut:
            return ItemOut(id=1, name="a")

        return app

    def test_policy_exception_fails_construction_naming_route(self):
        def policy(route: RouteInfo):
            raise RuntimeError("adapter bug")

        with pytest.raises(ValueError, match="route_policy failed for GET /a"):
            RouterGraphQLHandler(self._app(), route_policy=policy)

    def test_invalid_return_type_fails(self):
        with pytest.raises(ValueError, match="expected RoutePolicy or None"):
            RouterGraphQLHandler(self._app(), route_policy=lambda route: {"expose": False})

    @pytest.mark.parametrize(
        "policy, match",
        [
            (RoutePolicy(tool_name="  "), "tool_name must be a non-empty string"),
            (RoutePolicy(description=123), "description must be a string"),
            (RoutePolicy(annotations=["readOnlyHint"]), "annotations must be a mapping"),
            (
                RoutePolicy(annotations={"unknownHint": True}),
                "unknown annotation field",
            ),
            (
                RoutePolicy(annotations={"readOnlyHint": "yes"}),
                "invalid value",
            ),
            (RoutePolicy(meta=["x"]), "meta must be a mapping"),
        ],
    )
    def test_invalid_policy_fields_fail(self, policy, match):
        with pytest.raises(ValueError, match=match):
            RouterGraphQLHandler(self._app(), route_policy=lambda route: policy)

    def test_non_callable_policy_is_rejected(self):
        with pytest.raises(TypeError, match="route_policy"):
            RouterScanner(self._app(), route_policy="nope")
        with pytest.raises(TypeError, match="route_policy"):
            RouterGraphQLHandler(self._app(), route_policy="nope")

    def test_route_policy_and_openapi_extra_filter_are_mutually_exclusive(self):
        policy = lambda route: None  # noqa: E731
        filter_fn = lambda extra: True  # noqa: E731
        with pytest.raises(ValueError, match="cannot be combined"):
            RouterScanner(
                self._app(),
                route_policy=policy,
                openapi_extra_filter=filter_fn,
            )
        with pytest.raises(GQLMCPConfigError, match="cannot be combined"):
            RouterGraphQLHandler(
                self._app(),
                route_policy=policy,
                openapi_extra_filter=filter_fn,
            )
        with pytest.raises(GQLMCPConfigError, match="cannot be combined"):
            FastAPIMCP(
                self._app(),
                route_policy=policy,
                openapi_extra_filter=filter_fn,
            )
