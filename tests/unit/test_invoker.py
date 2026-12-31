"""invoker: request planning + in-process ASGI execution (unit altitude).

No RouterGraphQLHandler here — plan building, invoker lifecycle, direct
invokes, and the header-passthrough filter. Runtime behavior that goes
through handler.execute lives in integration/test_handler_runtime.py.
"""

from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, Response
from graphql import GraphQLError

from fastapi_mcp_neo.form_codecs import FilePart, base64_uploads
from fastapi_mcp_neo.invoker import (
    GQLMCPRuntimeError,
    HeaderContext,
    RouteInvoker,
    _render_param,
    build_request,
    filter_passthrough_headers,
    resolve_extra_headers,
)
from fastapi_mcp_neo.scanner import OutputKind, RouteInfo, RouterScanner
from tests.support.models import ItemCreate, ItemOut


def build_app() -> tuple[FastAPI, list[str]]:
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        events.append("startup")
        yield
        events.append("shutdown")

    app = FastAPI(lifespan=lifespan)

    @app.get("/items/{item_id}", response_model=ItemOut)
    async def get_item(item_id: int):
        return ItemOut(id=item_id, name="x")

    @app.get("/search", response_model=list[ItemOut])
    async def search(q: str | None = None, limit: int = 5, active: bool = True):
        return [ItemOut(id=i, name=q or "-") for i in range(limit if active else 0)]

    @app.post("/items", response_model=ItemOut)
    async def create_item(payload: ItemCreate):
        return ItemOut(id=7, name=payload.name)

    @app.post("/bulk", response_model=list[ItemOut])
    async def create_bulk(a: ItemCreate, b: ItemCreate):
        return [ItemOut(id=1, name=a.name), ItemOut(id=2, name=b.name)]

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kapow")

    return app, events


def route_for(app, method, path, **scanner_kwargs):
    routes, _ = RouterScanner(app, allow_mutation=True, **scanner_kwargs).scan()
    return next(r for r in routes if r.method == method and r.path == path)


class Echo:
    """A response codec that returns a dict for a String field — plumbing
    only: the invoker must hand the value through untouched."""

    def output_type(self, route):
        return str

    def decode(self, route, response):
        return {"media_type": response.headers.get("content-type"), "text": response.text}


class TestBuildRequest:
    def test_path_fill_and_query(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/items/{item_id}")
        plan = build_request(r, {"item_id": 42, "unused": 1})
        assert plan.path == "/items/42"
        assert plan.params == ()
        assert plan.json_body is None

    def test_query_none_dropped_bool_rendered(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/search")
        plan = build_request(r, {"q": None, "limit": 3, "active": False})
        assert plan.params == (("limit", "3"), ("active", "false"))

    def test_query_default_used_when_absent(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/search")
        plan = build_request(r, {})
        assert dict(plan.params) == {"limit": "5", "active": "true"}

    def test_single_body_not_embedded(self):
        app, _ = build_app()
        r = route_for(app, "POST", "/items")
        plan = build_request(r, {"payload": {"name": "n", "price": 1.0}})
        assert plan.json_body == {"name": "n", "price": 1.0}

    def test_multiple_bodies_embedded(self):
        app, _ = build_app()
        r = route_for(app, "POST", "/bulk")
        plan = build_request(r, {"a": {"name": "a"}, "b": {"name": "b"}})
        assert plan.json_body == {"a": {"name": "a"}, "b": {"name": "b"}}

    def test_extra_headers_merged(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/items/{item_id}")
        plan = build_request(r, {"item_id": 1}, {"authorization": "Bearer t"})
        assert plan.headers["authorization"] == "Bearer t"
        assert plan.headers["accept"] == "application/json"

    def test_missing_path_param_raises_graphql_error(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/items/{item_id}")
        with pytest.raises(GraphQLError, match="path parameter 'item_id'"):
            build_request(r, {})


class TestBuildRequestHeaders:
    """Required Header()/Cookie() parameters become outbound headers (the
    wire name, lowercased) and one joined `cookie` header — below the
    passthrough/hook layer, so that layer still wins on a clash."""

    @staticmethod
    def _route(method: str, path: str) -> RouteInfo:
        from tests.support.apps import header_args_app

        routes, _ = RouterScanner(header_args_app(), allow_mutation=True).scan()
        return next(r for r in routes if r.method == method and r.path == path)

    def test_headers_rendered_with_lowercase_wire_names(self):
        r = self._route("POST", "/pay")
        plan = build_request(
            r,
            {"idempotency-key": "k-1", "retries": 3},  # keyed by WIRE name (the resolver renames)
            {"authorization": "Bearer jwt-alice"},  # the optional one rides passthrough
        )
        assert plan.headers["idempotency-key"] == "k-1"  # wire name, lowercase
        assert plan.headers["retries"] == "3"  # int -> str
        assert plan.headers["authorization"] == "Bearer jwt-alice"

    def test_enum_header_renders_its_value(self):
        r = self._route("GET", "/region")
        Region = next(p.annotation for p in r.header_params if p.name == "X-Region")
        plan = build_request(r, {"X-Region": Region.us, "raw_name": "kept"})
        assert plan.headers["x-region"] == "us"
        assert plan.headers["raw_name"] == "kept"  # convert_underscores=False respected

    def test_cookies_join_into_one_header_with_quoting(self):
        r = self._route("GET", "/prefs")
        plan = build_request(r, {"sid": "abc", "theme": "dark mode;vip"})
        # serialized by http.cookies; the server-side parser (Starlette uses
        # the same) decodes the escape back to the original value
        jar = SimpleCookie(plan.headers["cookie"])
        assert {k: m.value for k, m in jar.items()} == {"sid": "abc", "theme": "dark mode;vip"}
        assert plan.headers["cookie"].startswith("sid=abc; ")

    def test_hook_layer_wins_over_a_header_argument(self):
        r = self._route("POST", "/pay")
        plan = build_request(
            r, {"idempotency-key": "arg", "retries": 1}, {"idempotency-key": "server"}
        )
        assert plan.headers["idempotency-key"] == "server"

    def test_missing_required_header_is_a_field_error(self):
        r = self._route("POST", "/pay")
        with pytest.raises(
            GraphQLError, match="Missing required header parameter 'idempotency-key'"
        ):
            build_request(r, {"retries": 1})


class TestBuildRequestFormCodec:
    """A form route's body is the codec's: raw content + its content type,
    no JSON body, FormCodecError → a field error with the codec's code and
    details, everything else (path/query/header args, header layers) as for
    any other route."""

    @staticmethod
    def _route(path: str = "/upload/{bucket}") -> RouteInfo:
        from tests.support.apps import uploads_app

        routes, skips = RouterScanner(
            uploads_app(), allow_mutation=True, form_codec=base64_uploads(), passthrough_headers=[]
        ).scan()
        assert "/upload/{bucket}" not in {s_.path for s_ in skips}  # the token route is: by design
        return next(r for r in routes if r.path == path)

    def test_body_is_the_codec_s(self):
        r = self._route()
        doc = FilePart(filename="a.txt", data_base64="aGVsbG8=")
        plan = build_request(
            r,
            {"bucket": "b", "doc": doc, "note": "n", "x-tenant": "t"},
            {"authorization": "Bearer x"},
            form_codec=base64_uploads(),
        )
        assert plan.json_body is None
        assert plan.content_type.startswith("multipart/form-data; boundary=")
        assert plan.headers["content-type"] == plan.content_type
        assert plan.path == "/upload/b" and plan.params == (("limit", "10"),)
        assert plan.headers["x-tenant"] == "t"
        assert plan.headers["authorization"] == "Bearer x"

    def test_codec_error_is_a_field_error_with_code_and_details(self):
        r = self._route()
        with pytest.raises(GraphQLError) as info:
            build_request(
                r,
                {"bucket": "b", "doc": FilePart(filename="a", data_base64="!!"), "note": "n"},
                form_codec=base64_uploads(),
            )
        assert info.value.extensions == {"code": "INVALID_BASE64", "parameter": "doc"}

    def test_codec_breaking_the_protocol_is_bad_encoding(self):
        r = self._route()

        class Broken:
            def encode(self, route, kwargs):
                return "text", None

        with pytest.raises(GraphQLError) as info:
            build_request(r, {"bucket": "b", "note": "n"}, form_codec=Broken())
        assert info.value.extensions["code"] == "BAD_ENCODING"

    def test_without_a_codec_a_form_route_is_a_runtime_error(self):
        r = self._route()
        with pytest.raises(GQLMCPRuntimeError, match="no form codec"):
            build_request(r, {"bucket": "b", "note": "n"})


class TestLifecycle:
    async def test_lifespan_lazy_and_idempotent(self):
        app, events = build_app()
        invoker = RouteInvoker(app)
        assert events == []  # not started yet
        r = route_for(app, "GET", "/items/{item_id}")
        await invoker.invoke(r, {"item_id": 1})
        assert events == ["startup"]
        await invoker.invoke(r, {"item_id": 2})
        assert events == ["startup"]  # still exactly one startup
        await invoker.aclose()
        assert events == ["startup", "shutdown"]

    async def test_closed_invoker_rejects_use(self):
        app, _ = build_app()
        invoker = RouteInvoker(app)
        await invoker.aclose()
        with pytest.raises(GQLMCPRuntimeError):
            await invoker.start()

    async def test_no_managed_lifespan(self):
        app, events = build_app()
        invoker = RouteInvoker(app, manage_lifespan=False)
        r = route_for(app, "GET", "/items/{item_id}")
        result = await invoker.invoke(r, {"item_id": 1})
        assert result == {"id": 1, "name": "x"}
        assert events == []


class TestInvoke:
    async def test_invoke_returns_json(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/items/{item_id}")
        invoker = RouteInvoker(app, manage_lifespan=False)
        assert await invoker.invoke(r, {"item_id": 9}) == {"id": 9, "name": "x"}
        await invoker.aclose()

    async def test_invoke_body_route(self):
        app, _ = build_app()
        r = route_for(app, "POST", "/items")
        invoker = RouteInvoker(app, manage_lifespan=False)
        result = await invoker.invoke(r, {"payload": {"name": "n"}})
        assert result == {"id": 7, "name": "n"}
        await invoker.aclose()

    async def test_422_maps_to_http_error(self):
        app, _ = build_app()
        r = route_for(app, "GET", "/items/{item_id}")
        invoker = RouteInvoker(app, manage_lifespan=False)
        # int coercion happens at the GraphQL layer; str id -> FastAPI 422
        with pytest.raises(GraphQLError) as exc:
            await invoker.invoke(r, {"item_id": "not-an-int"})
        assert exc.value.extensions["code"] == "HTTP_422"
        await invoker.aclose()


class TestPathConvertorRoutes:
    """B1 regression: URLs must be rendered by Starlette (url_path_for), not
    by string surgery on route.path — convertor syntax {id:int} / {p:path}
    made hand-rolled replacement miss and 404 on the literal template."""

    @staticmethod
    def build_app() -> FastAPI:
        from pydantic import BaseModel

        class Got(BaseModel):
            got: str

        app = FastAPI()

        @app.get("/conv/{item_id:int}", response_model=Got)
        async def get_conv(item_id: int) -> Got:
            return Got(got=f"id={item_id}")

        @app.get("/files/{p:path}", response_model=Got)
        async def get_file(p: str) -> Got:
            return Got(got=f"p={p}")

        @app.get("/城市/{name}", response_model=Got)
        async def get_city(name: str) -> Got:
            return Got(got=f"city={name}")

        return app

    async def _invoke(self, path: str, kwargs: dict) -> dict:
        app = self.build_app()
        routes, _ = RouterScanner(app).scan()
        route = next(r for r in routes if r.path == path)
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            return await invoker.invoke(route, kwargs)
        finally:
            await invoker.aclose()

    async def test_int_convertor_b1_regression(self):
        assert await self._invoke("/conv/{item_id:int}", {"item_id": 5}) == {"got": "id=5"}

    async def test_path_convertor_with_spaces(self):
        assert await self._invoke("/files/{p:path}", {"p": "docs/read me.pdf"}) == {
            "got": "p=docs/read me.pdf"
        }

    async def test_unicode_path_segment(self):
        assert await self._invoke("/城市/{name}", {"name": "上海"}) == {"got": "city=上海"}

    async def test_negative_int_is_field_error_not_crash(self):
        # IntegerConvertor asserts on negatives; surfaced as BAD_REQUEST.
        with pytest.raises(GraphQLError) as exc:
            await self._invoke("/conv/{item_id:int}", {"item_id": -1})
        assert exc.value.extensions["code"] == "BAD_REQUEST"


class TestFilterPassthroughHeaders:
    """The untrusted-boundary filter (merged: R4 protocol protection +
    whitelist semantics). Content-type/accept are refused even when
    whitelisted — a forwarded value would retype the JSON body request
    into a 422."""

    def test_keeps_only_whitelisted(self):
        raw = {"Authorization": "Bearer u", "x-internal-token": "s", "accept": "*/*"}
        assert filter_passthrough_headers(raw, ("authorization",)) == {"authorization": "Bearer u"}

    def test_case_insensitive_both_sides(self):
        raw = {"AUTHORIZATION": "Bearer u"}
        assert filter_passthrough_headers(raw, ("Authorization",)) == {"authorization": "Bearer u"}

    def test_empty_allowed_drops_everything(self):
        assert filter_passthrough_headers({"authorization": "Bearer u"}, ()) == {}

    def test_protocol_headers_never_forwarded(self):
        filtered = filter_passthrough_headers(
            {"Content-Type": "text/plain", "Accept": "*/*", "Authorization": "Bearer x"},
            ["content-type", "accept", "authorization"],
        )
        assert filtered == {"authorization": "Bearer x"}

    def test_custom_headers_still_forwarded(self):
        assert filter_passthrough_headers({"X-Custom": "1"}, ["x-custom"]) == {"x-custom": "1"}


class TestRenderParamContract:
    """Internal contract pin (M1 wave): ``_render_param`` is private, but
    mixed lists drop None items instead of stringifying them into the
    literal query value "None"."""

    def test_mixed_list_drops_none_items(self):
        assert _render_param([1, None, 3]) == [1, 3]
        assert _render_param([None, None]) is None  # all-None → not sent
        assert _render_param(None) is None


class TestResponseBodyShapes:
    async def test_declared_string_answered_text_is_the_exact_text(self):
        """A ``String`` field whose route answers text/plain carries the body
        verbatim — the old ``{"_raw": …}`` wrapper was a value no String
        field could hold, so the route was unusable."""
        app = FastAPI()

        @app.get("/text", response_model=str)
        async def text() -> str:
            return PlainTextResponse('{"looks": "like json"}')

        r = route_for(app, "GET", "/text")
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            assert await invoker.invoke(r, {}) == '{"looks": "like json"}'
        finally:
            await invoker.aclose()

    async def test_declared_string_answered_json_is_parsed(self):
        app = FastAPI()

        @app.get("/quoted", response_model=str)
        async def quoted() -> str:
            return "hi"

        r = route_for(app, "GET", "/quoted")
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            assert await invoker.invoke(r, {}) == "hi"  # not '"hi"'
        finally:
            await invoker.aclose()

    @pytest.mark.parametrize(
        ("annotation", "response", "declared"),
        [
            ("Item", PlainTextResponse("# hi"), "Item"),
            (None, PlainTextResponse("plain"), "no response type"),
            (None, Response(b"PK\x03\x04", media_type="application/zip"), "no response type"),
            (None, Response(b"x"), "no response type"),  # no content type at all
        ],
    )
    async def test_declared_vs_answered_mismatch_is_a_coded_error(
        self, annotation, response, declared
    ):
        """A route that answers something its declaration cannot hold is the
        route's bug: the bridge names both sides instead of mangling — the
        old ``{"_raw": text}`` corrupted binary (U+FFFD, unrecoverable) and
        a model over text answered ``null`` with a misleading message."""
        from pydantic import BaseModel

        class Item(BaseModel):
            id: int

        app = FastAPI()
        declared_as = {"response_model": Item} if annotation == "Item" else {"response_model": None}

        @app.get("/x", **declared_as)
        async def x():
            return response

        r = route_for(app, "GET", "/x")
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            with pytest.raises(GraphQLError) as e:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        ext = e.value.extensions
        assert ext["code"] == "RESPONSE_MEDIA_TYPE_MISMATCH"
        assert ext["declared"] == declared
        assert ext["http_status"] == 200
        assert "response codec" in e.value.message

    async def test_json_suffix_media_types_are_parsed(self):
        app = FastAPI()

        @app.get("/problem")
        async def problem():
            return Response(b'{"type": "about:blank"}', media_type="application/problem+json")

        r = route_for(app, "GET", "/problem")
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            assert await invoker.invoke(r, {}) == {"type": "about:blank"}
        finally:
            await invoker.aclose()

    async def test_void_route_ignores_a_body(self):
        """``-> None`` is a Boolean success field: a body attached anyway is
        not looked at (it used to reach the JSON parser and blow up the
        Boolean serialization)."""
        app = FastAPI()

        @app.get("/fire")
        async def fire() -> None:
            return PlainTextResponse("done")

        r = route_for(app, "GET", "/fire")
        assert r.output.kind is OutputKind.VOID
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            assert await invoker.invoke(r, {}) is None
        finally:
            await invoker.aclose()

    async def test_response_codec_owns_the_field_value(self):
        app = FastAPI()

        @app.get("/doc")
        async def doc() -> PlainTextResponse:
            return PlainTextResponse("# title")

        r = route_for(app, "GET", "/doc", response_codec=Echo())
        assert r.output.codec and r.output.kind is OutputKind.STRUCTURED
        invoker = RouteInvoker(app, manage_lifespan=False, response_codec=Echo())
        try:
            assert await invoker.invoke(r, {}) == {
                "media_type": "text/plain; charset=utf-8",
                "text": "# title",
            }
        finally:
            await invoker.aclose()

    async def test_response_codec_error_is_a_field_error(self):
        from fastapi_mcp_neo.response_codec import ResponseCodecError

        class Refuser(Echo):
            def decode(self, route, response):
                raise ResponseCodecError("RESPONSE_TOO_LARGE", "too big", size=9)

        app = FastAPI()

        @app.get("/doc")
        async def doc() -> PlainTextResponse:
            return PlainTextResponse("# title")

        r = route_for(app, "GET", "/doc", response_codec=Refuser())
        invoker = RouteInvoker(app, manage_lifespan=False, response_codec=Refuser())
        try:
            with pytest.raises(GraphQLError) as e:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert e.value.extensions == {
            "code": "RESPONSE_TOO_LARGE",
            "http_status": 200,
            "size": 9,
        }
        assert e.value.message == "GET /doc: too big"

    async def test_long_error_body_truncated(self):
        from fastapi import HTTPException

        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom() -> ItemOut:
            raise HTTPException(status_code=400, detail="x" * 600)

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        message = exc.value.message
        assert message.endswith("…"), "the overflow must be visibly truncated"
        assert "x" * 600 not in message


class TestResolveExtraHeaders:
    """The server-side ``extra_headers`` hook: merged OVER the passthrough
    headers (hook wins), names lowercased, protocol headers refused, and
    fed a ``HeaderContext`` that sees every inbound header and the verified
    access token — ``{}`` / ``None`` without an HTTP request."""

    @staticmethod
    def _route() -> RouteInfo:
        app = FastAPI()

        @app.get("/x", response_model=ItemOut)
        async def x() -> ItemOut:
            return ItemOut(id=1, name="x")

        routes, _ = RouterScanner(app).scan()
        return routes[0]

    async def test_sync_hook_wins_over_passthrough(self):
        calls: list[HeaderContext] = []

        def hook(ctx: HeaderContext) -> dict[str, str]:
            calls.append(ctx)
            return {"X-Tenant": "server", "x-added": 42}

        merged = await resolve_extra_headers(hook, self._route(), {"x-tenant": "caller"})
        assert merged == {"x-tenant": "server", "x-added": "42"}
        (ctx,) = calls
        assert ctx.route.path == "/x"
        assert ctx.passthrough == {"x-tenant": "caller"}
        assert ctx.inbound == {} and ctx.access_token is None  # no HTTP request here

    async def test_async_hook_is_awaited(self):
        async def hook(ctx: HeaderContext) -> dict[str, str]:
            return {"x-a": "1"}

        assert await resolve_extra_headers(hook, self._route(), None) == {"x-a": "1"}

    async def test_protocol_headers_are_refused(self):
        hook = lambda ctx: {"content-type": "text/plain", "Accept": "x/y", "x-ok": "1"}  # noqa: E731
        assert await resolve_extra_headers(hook, self._route(), None) == {"x-ok": "1"}

    async def test_access_token_comes_from_fastmcp_context(self, monkeypatch):
        import fastmcp.server.dependencies as deps

        sentinel = object()
        monkeypatch.setattr(deps, "get_access_token", lambda: sentinel)
        seen: list[Any] = []
        hook = lambda ctx: seen.append(ctx.access_token) or {}  # noqa: E731
        await resolve_extra_headers(hook, self._route(), None)
        assert seen == [sentinel]

    async def test_raising_hook_names_the_route(self):
        def boom(ctx: HeaderContext) -> dict[str, str]:
            raise RuntimeError("token exchange down")

        with pytest.raises(
            GQLMCPRuntimeError, match=r"extra_headers hook failed for GET /x: token exchange"
        ):
            await resolve_extra_headers(boom, self._route(), None)

    async def test_non_mapping_result_is_rejected(self):
        with pytest.raises(GQLMCPRuntimeError, match="expected a mapping"):
            await resolve_extra_headers(lambda ctx: ["x"], self._route(), None)

    async def test_without_passthrough_the_hook_stands_alone(self):
        assert await resolve_extra_headers(lambda ctx: {"x-a": "1"}, self._route(), None) == {
            "x-a": "1"
        }
        assert await resolve_extra_headers(lambda ctx: {}, self._route(), None) == {}
