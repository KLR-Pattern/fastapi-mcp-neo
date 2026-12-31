"""Route error mapping, error-body truncation, 3xx handling and response
size limits — the #17 contract at invoker altitude."""

import asyncio

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from graphql import GraphQLError

from fastapi_mcp_neo.invoker import (
    MappedError,
    RouteError,
    RouteInvoker,
)
from fastapi_mcp_neo.scanner import RouterScanner
from tests.support.models import ItemOut


def route_for(app, method, path):
    routes, _ = RouterScanner(app).scan()
    return next(r for r in routes if r.method == method and r.path == path)


class _StripContentLength:
    """Pure ASGI middleware: drops content-length so the response is
    streamed chunk-wise (exercises the incremental cap path)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped(message):
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        (k, v)
                        for k, v in message.get("headers", [])
                        if k.lower() != b"content-length"
                    ],
                }
            await send(message)

        await self.app(scope, receive, wrapped)


class TestErrorMapper:
    async def test_mapper_receives_context_and_replaces_error(self):
        app = FastAPI()

        @app.get("/missing/{item_id}", response_model=ItemOut)
        async def missing(item_id: int):
            raise HTTPException(status_code=404, detail="not found")

        seen: list[RouteError] = []

        def mapper(err: RouteError):
            seen.append(err)
            return MappedError(
                message=f"no item {err.route.path}",
                code="ITEM_NOT_FOUND",
                details={"status": err.status, "body": err.body},
            )

        r = route_for(app, "GET", "/missing/{item_id}")
        invoker = RouteInvoker(app, manage_lifespan=False, error_mapper=mapper)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {"item_id": 1})
        finally:
            await invoker.aclose()
        assert exc.value.message == "no item /missing/{item_id}"
        assert exc.value.extensions == {
            "code": "ITEM_NOT_FOUND",
            "http_status": 404,
            "status": 404,
            "body": {"detail": "not found"},
        }
        assert seen[0].route is r
        assert seen[0].code == "HTTP_404"
        assert seen[0].headers["content-type"].startswith("application/json")

    async def test_async_mapper_supported(self):
        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom():
            raise HTTPException(status_code=400, detail="bad")

        async def mapper(err: RouteError):
            return MappedError(message="async mapped", code="ASYNC_CODE")

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(app, manage_lifespan=False, error_mapper=mapper)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.message == "async mapped"
        assert exc.value.extensions["code"] == "ASYNC_CODE"

    async def test_mapper_returning_none_keeps_default(self):
        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom():
            raise HTTPException(status_code=422, detail="bad")

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(
            app, manage_lifespan=False, error_mapper=lambda err: None
        )
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.extensions["code"] == "HTTP_422"
        assert "422" in exc.value.message

    async def test_mapper_raising_becomes_mapper_error(self):
        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom():
            raise HTTPException(status_code=400, detail="bad")

        def mapper(err: RouteError):
            raise RuntimeError("mapper bug")

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(app, manage_lifespan=False, error_mapper=mapper)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.extensions == {"code": "ERROR_MAPPER_FAILED"}
        assert "mapper bug" in exc.value.message

    async def test_mapper_bad_return_type_becomes_mapper_error(self):
        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom():
            raise HTTPException(status_code=400, detail="bad")

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(
            app, manage_lifespan=False, error_mapper=lambda err: {"code": "x"}
        )
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.extensions == {"code": "ERROR_MAPPER_FAILED"}

    async def test_timeout_goes_through_mapper(self):
        app = FastAPI()

        @app.get("/slow", response_model=ItemOut)
        async def slow():
            await asyncio.sleep(1)
            return ItemOut(id=1, name="x")

        def mapper(err: RouteError):
            assert err.code == "TIMEOUT"
            assert err.status == 504
            return MappedError(message="too slow", code="SLOW_DOWN")

        r = route_for(app, "GET", "/slow")
        invoker = RouteInvoker(
            app, manage_lifespan=False, timeout=0.01, error_mapper=mapper
        )
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.message == "too slow"
        assert exc.value.extensions == {"code": "SLOW_DOWN", "http_status": 504}


class TestHttpStatusAndTruncation:
    async def test_3xx_is_a_field_error(self):
        app = FastAPI()

        @app.get("/moved", response_model=ItemOut)
        async def moved():
            return JSONResponse(
                {"detail": "moved"}, status_code=307, headers={"location": "/elsewhere"}
            )

        r = route_for(app, "GET", "/moved")
        invoker = RouteInvoker(app, manage_lifespan=False)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.extensions["code"] == "HTTP_307"
        assert exc.value.extensions["http_status"] == 307
        assert "307" in exc.value.message

    async def test_max_error_body_bytes_none_keeps_full_body(self):
        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom():
            raise HTTPException(status_code=400, detail="x" * 900)

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(
            app, manage_lifespan=False, max_error_body_bytes=None
        )
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert "x" * 900 in exc.value.message
        assert not exc.value.message.endswith("…")

    async def test_max_error_body_bytes_custom_limit(self):
        app = FastAPI()

        @app.get("/boom", response_model=ItemOut)
        async def boom():
            raise HTTPException(status_code=400, detail="y" * 900)

        r = route_for(app, "GET", "/boom")
        invoker = RouteInvoker(app, manage_lifespan=False, max_error_body_bytes=20)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.message.endswith("…")
        assert len(exc.value.message.encode()) < 100


class TestResponseSizeLimit:
    async def test_content_length_over_cap_fails(self):
        app = FastAPI()

        @app.get("/big", response_model=ItemOut)
        async def big():
            return ItemOut(id=1, name="x" * 100)

        r = route_for(app, "GET", "/big")
        invoker = RouteInvoker(app, manage_lifespan=False, max_response_bytes=10)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.extensions["code"] == "RESPONSE_TOO_LARGE"
        assert exc.value.extensions["limit"] == 10
        assert "max_response_bytes" in exc.value.message

    async def test_chunked_body_over_cap_fails(self):
        app = FastAPI()
        app.add_middleware(_StripContentLength)

        @app.get("/big", response_model=ItemOut)
        async def big():
            return ItemOut(id=1, name="z" * 100)

        r = route_for(app, "GET", "/big")
        invoker = RouteInvoker(app, manage_lifespan=False, max_response_bytes=10)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.extensions["code"] == "RESPONSE_TOO_LARGE"
        assert exc.value.extensions["limit"] == 10

    async def test_under_cap_returns_normally(self):
        app = FastAPI()

        @app.get("/small", response_model=ItemOut)
        async def small():
            return ItemOut(id=1, name="ok")

        r = route_for(app, "GET", "/small")
        invoker = RouteInvoker(app, manage_lifespan=False, max_response_bytes=1000)
        try:
            assert await invoker.invoke(r, {}) == {"id": 1, "name": "ok"}
        finally:
            await invoker.aclose()

    async def test_oversize_goes_through_mapper(self):
        app = FastAPI()

        @app.get("/big", response_model=ItemOut)
        async def big():
            return ItemOut(id=1, name="x" * 100)

        def mapper(err: RouteError):
            assert err.code == "RESPONSE_TOO_LARGE"
            assert err.details["limit"] == 10
            return MappedError(message="payload too large", code="TOO_BIG")

        r = route_for(app, "GET", "/big")
        invoker = RouteInvoker(
            app, manage_lifespan=False, max_response_bytes=10, error_mapper=mapper
        )
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.message == "payload too large"
        assert exc.value.extensions["code"] == "TOO_BIG"


class TestPreDispatchAndCodecMapping:
    async def test_path_param_error_goes_through_mapper(self):
        app = FastAPI()

        @app.get("/items/{item_id:int}", response_model=ItemOut)
        async def get_item(item_id: int):
            return ItemOut(id=item_id, name="x")

        def mapper(err: RouteError):
            assert err.code == "BAD_REQUEST"
            assert err.status is None
            return MappedError(message="bad path arg", code="BAD_ARG")

        r = route_for(app, "GET", "/items/{item_id:int}")
        invoker = RouteInvoker(app, manage_lifespan=False, error_mapper=mapper)
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {"item_id": -1})
        finally:
            await invoker.aclose()
        assert exc.value.extensions == {"code": "BAD_ARG"}
        assert exc.value.message == "bad path arg"

    async def test_response_codec_error_goes_through_mapper(self):
        from fastapi.responses import PlainTextResponse

        from fastapi_mcp_neo.invoker import RouteInvoker
        from fastapi_mcp_neo.response_codec import ResponseCodecError

        class Refuser:
            def output_type(self, route):
                return str

            def decode(self, route, response):
                raise ResponseCodecError("BAD_DOC", "unreadable", size=3)

        app = FastAPI()

        @app.get("/doc")
        async def doc() -> PlainTextResponse:
            return PlainTextResponse("abc")

        routes, _ = RouterScanner(app, response_codec=Refuser()).scan()
        r = routes[0]

        def mapper(err: RouteError):
            assert err.code == "BAD_DOC"
            assert err.status == 200
            assert err.details == {"size": 3}
            return MappedError(message="doc unreadable", code="DOC_ERROR")

        invoker = RouteInvoker(
            app,
            manage_lifespan=False,
            response_codec=Refuser(),
            error_mapper=mapper,
        )
        try:
            with pytest.raises(GraphQLError) as exc:
                await invoker.invoke(r, {})
        finally:
            await invoker.aclose()
        assert exc.value.message == "doc unreadable"
        assert exc.value.extensions["code"] == "DOC_ERROR"
        assert exc.value.extensions["http_status"] == 200
