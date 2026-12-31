"""Integration knobs of the bridge as a guest in an existing service (#19):
transport options (``json_response``), FastMCP construction
(``fastmcp_kwargs`` / ``fastmcp_factory``), lifespan ownership
(``compose_lifespan`` / ``mcp.lifespan()``) and the exact-route mount
(``route_mode="route"``) that leaves the host's 404 handling in charge.
"""

from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastmcp import FastMCP
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError
from fastapi_mcp_neo.mcp.server import _compose_lifespan
from tests.support.apps import mixed_auth_app, users_app
from tests.support.mcp import (
    http_client,
    jsonrpc,
    jsonrpc_initialize,
    rpc_messages,
    streamable_post,
)

BASE = "http://localhost:9"


class TestJsonResponse:
    """``json_response=True`` answers POSTs with plain JSON instead of SSE —
    through both mount flavours and ``run()``."""

    @pytest.mark.parametrize("flavour", ["mount", "auth_at_root", "route"])
    async def test_every_mount_flavour_answers_json(self, flavour: str):
        host = FastAPI()
        mcp = FastAPIMCP(users_app(), name="jr")
        options = {"json_response": True, "stateless_http": True}
        path = "/mcp/"
        if flavour == "auth_at_root":
            # a provider without selective auth would blanket-401 the probe;
            # selective keeps discovery anonymous and still exercises the
            # auth_at_root splice + the selective swap
            mcp = FastAPIMCP(
                mixed_auth_app(),
                mode="tools",
                name="jr",
                auth=InMemoryOAuthProvider(base_url=BASE),
                selective_auth=True,
            )
            mcp.mount_to(host, "/mcp", auth_at_root=True, **options)
            path = "/mcp"
        elif flavour == "route":
            mcp.mount_to(host, "/mcp", route_mode="route", **options)
            path = "/mcp"
        else:
            mcp.mount_to(host, "/mcp", **options)
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, path, jsonrpc_initialize())
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("application/json")
            assert rpc_messages(r)[0]["result"]["serverInfo"]["name"] == "jr"

    async def test_default_is_still_sse(self):
        host = FastAPI()
        FastAPIMCP(users_app(), name="sse").mount_to(host, "/mcp", stateless_http=True)
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp/", jsonrpc_initialize())
            assert "text/event-stream" in r.headers["content-type"]

    def test_run_forwards_it(self, monkeypatch):
        mcp = FastAPIMCP(users_app(), name="run")
        captured: dict[str, Any] = {}
        monkeypatch.setattr(mcp.mcp, "run", lambda **kw: captured.update(kw))
        mcp.run(host="0.0.0.0", port=9000, stateless_http=True, json_response=True)
        assert captured == {
            "transport": "http",
            "host": "0.0.0.0",
            "port": 9000,
            "stateless_http": True,
            "json_response": True,
            "max_request_body_bytes": None,
        }
        mcp.run(max_request_body_bytes=9 << 20)
        assert captured["max_request_body_bytes"] == 9 << 20

    def test_http_app_is_public_and_configurable(self):
        mcp = FastAPIMCP(users_app(), name="public-http-app")
        app = mcp.http_app(path="/x", json_response=True, stateless_http=True)
        paths = {getattr(r, "path", None) for r in app.routes}
        assert "/x" in paths


class TestFastMcpConstruction:
    def test_kwargs_reach_fastmcp(self):
        mcp = FastAPIMCP(users_app(), name="kw", fastmcp_kwargs={"version": "2.3.4"})
        assert mcp.mcp.version == "2.3.4"

    def test_dedicated_parameters_win_over_kwargs(self):
        mcp = FastAPIMCP(
            users_app(),
            name="real-name",
            instructions="real instructions",
            fastmcp_kwargs={"name": "ignored", "instructions": "ignored", "version": "9"},
        )
        assert mcp.mcp.name == "real-name"
        assert mcp.mcp.instructions == "real instructions"
        assert mcp.mcp.version == "9"

    def test_factory_builds_the_server_with_the_bridge_kwargs(self):
        made: list[FastMCP] = []

        def factory(**kwargs: Any) -> FastMCP:
            server = FastMCP(**kwargs)
            made.append(server)
            return server

        mcp = FastAPIMCP(
            users_app(),
            name="fab",
            instructions="i",
            fastmcp_kwargs={"version": "1.0"},
            fastmcp_factory=factory,
        )
        assert made == [mcp.mcp]
        assert mcp.mcp.name == "fab" and mcp.mcp.instructions == "i" and mcp.mcp.version == "1.0"

    async def test_factory_built_server_still_serves_the_toolset(self):
        class MyFastMCP(FastMCP):
            pass

        mcp = FastAPIMCP(
            users_app(), mode="tools", fastmcp_factory=lambda **kw: MyFastMCP(**kw)
        )
        from fastmcp import Client

        async with Client(mcp.mcp) as client:
            assert "list_users" in {t.name for t in await client.list_tools()}

    def test_factory_must_return_fastmcp(self):
        with pytest.raises(GQLMCPConfigError, match="must return a fastmcp.FastMCP"):
            FastAPIMCP(users_app(), fastmcp_factory=lambda **kw: object())

    def test_factory_must_be_callable(self):
        with pytest.raises(GQLMCPConfigError, match="fastmcp_factory must be callable"):
            FastAPIMCP(users_app(), fastmcp_factory="nope")  # type: ignore[arg-type]

    def test_factory_refuses_selective_auth(self):
        with pytest.raises(GQLMCPConfigError, match="cannot be combined with selective_auth"):
            FastAPIMCP(
                users_app(),
                auth=InMemoryOAuthProvider(base_url=BASE),
                selective_auth=True,
                fastmcp_factory=lambda **kw: FastMCP(**kw),
            )

    def test_kwargs_compose_with_selective_auth(self):
        mcp = FastAPIMCP(
            mixed_auth_app(),
            mode="tools",
            auth=InMemoryOAuthProvider(base_url=BASE),
            selective_auth=True,
            fastmcp_kwargs={"version": "7.7"},
        )
        assert mcp.mcp.version == "7.7"
        assert "SelectiveAuth" in {
            type(getattr(r, "endpoint", None)).__name__ for r in mcp.mcp.http_app(path="/").routes
        }


class TestLifespanOwnership:
    """Three lifespans are in play — the host's, the MCP sub-app's (needed by
    fastmcp's session manager) and the wrapped app's (the invoker's). The host
    and the sub-app start exactly once in every mount flavour; with
    ``compose_lifespan=False`` the host's lifespan is untouched and
    ``mcp.lifespan()`` is the explicit building block."""

    @staticmethod
    def _counting_app(name: str, counter: dict[str, int]) -> FastAPI:
        @asynccontextmanager
        async def lifespan(app: FastAPI):
            counter[f"{name}:up"] += 1
            yield
            counter[f"{name}:down"] += 1

        app = FastAPI(lifespan=lifespan)

        @app.get("/ping", tags=["t"])
        async def ping() -> dict[str, bool]:
            return {"ok": True}

        return app

    async def test_same_app_host_and_sub_app_start_once(self):
        counter: dict[str, int] = {"host:up": 0, "host:down": 0}
        app = self._counting_app("host", counter)
        mcp = FastAPIMCP(app, name="same")
        mcp.mount_to(app, "/mcp", stateless_http=True)
        async with http_client(app, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp/", jsonrpc_initialize())
            assert r.status_code == 200, "the sub-app's lifespan ran (session manager up)"
        assert counter == {"host:up": 1, "host:down": 1}

    async def test_different_app_each_starts_once(self):
        counter: dict[str, int] = {"host:up": 0, "host:down": 0, "wrapped:up": 0, "wrapped:down": 0}
        wrapped = self._counting_app("wrapped", counter)
        host = self._counting_app("host", counter)
        mcp = FastAPIMCP(wrapped, name="diff")
        mcp.mount_to(host, "/mcp", stateless_http=True)
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp/", jsonrpc_initialize())
            assert r.status_code == 200
            # a tool call reaches the wrapped app: the invoker's lazy lifespan
            # runs it — once
            await streamable_post(
                c,
                "/mcp/",
                jsonrpc(
                    "tools/call",
                    {"name": "graphql_query", "arguments": {"query": "{ t { ping } }"}},
                ),
            )
        assert counter["host:up"] == 1 and counter["host:down"] == 1
        assert counter["wrapped:up"] == 1
        await mcp.handler.aclose()  # the invoker's lazy manager closes on handler close
        assert counter["wrapped:down"] == 1

    async def test_compose_lifespan_false_leaves_the_host_untouched(self):
        host = FastAPI()
        original = host.router.lifespan_context
        mcp = FastAPIMCP(users_app(), name="manual")
        mounted = mcp.mount_to(host, "/mcp", stateless_http=True, compose_lifespan=False)
        assert mounted is not None
        assert host.router.lifespan_context is original, "not rewritten"
        async with http_client(host, base_url=BASE) as c:
            with pytest.raises(RuntimeError, match="lifespan"):
                # no sub-app lifespan: fastmcp's session manager is not up
                await streamable_post(c, "/mcp/", jsonrpc_initialize())
            async with mcp.lifespan():  # the mounted sub-app, not a fresh one
                r = await streamable_post(c, "/mcp/", jsonrpc_initialize())
                assert r.status_code == 200, "started by hand, exactly once"

    def test_compose_is_idempotent_per_sub_app(self):
        host = FastAPI()
        sub = FastAPIMCP(users_app(), name="idem").http_app(path="/")
        _compose_lifespan(host, sub)
        first = host.router.lifespan_context
        _compose_lifespan(host, sub)
        assert host.router.lifespan_context is first, "same sub-app twice: not nested again"
        other = FastAPIMCP(users_app(), name="other").http_app(path="/")
        _compose_lifespan(host, other)
        assert host.router.lifespan_context is not first, "a second sub-app still composes"


class TestRouteMode:
    """``route_mode="route"``: ONE exact route whose endpoint is the MCP
    sub-app — the sub-app's middleware stack still runs, host routes keep
    precedence, and the rest of the prefix falls through to the host."""

    @staticmethod
    def _host() -> FastAPI:
        host = FastAPI()

        @host.get("/mcp/{rest:path}")
        async def fallthrough(rest: str):
            return {"fell_through": rest}

        return host

    async def test_exact_route_serves_and_the_rest_falls_through(self):
        host = self._host()
        FastAPIMCP(users_app(), name="rt").mount_to(
            host, "/mcp", route_mode="route", stateless_http=True, json_response=True
        )
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp", jsonrpc_initialize())
            assert r.status_code == 200
            assert rpc_messages(r)[0]["result"]["serverInfo"]["name"] == "rt"
            r = await c.get("/mcp/nope", headers={"accept": "application/json"})
            assert r.status_code == 200 and r.json() == {"fell_through": "nope"}

    async def test_mount_mode_keeps_the_prefix_as_before(self):
        host = FastAPI()
        FastAPIMCP(users_app(), name="mt").mount_to(host, "/mcp", stateless_http=True)

        @host.get("/mcp/{rest:path}")
        async def shadowed(rest: str):
            return {"fell_through": rest}

        async with http_client(host, base_url=BASE) as c:
            r = await c.get("/mcp/nope", headers={"accept": "application/json"})
            assert r.status_code == 404, "the Mount shadows host routes under /mcp/"
            r = await streamable_post(c, "/mcp/", jsonrpc_initialize())
            assert r.status_code == 200

    async def test_sub_app_middleware_still_runs(self):
        """Auth lives in the sub-app's stack in route mode too: no copy onto
        the host, and still enforced."""
        host = self._host()
        FastAPIMCP(
            users_app(), name="auth-rt", auth=InMemoryOAuthProvider(base_url=BASE)
        ).mount_to(host, "/mcp", route_mode="route", stateless_http=True)
        assert not host.user_middleware, "nothing copied onto the host"
        async with http_client(host, base_url=BASE) as c:
            r = await streamable_post(c, "/mcp", jsonrpc_initialize())
            assert r.status_code == 401
            assert "www-authenticate" in r.headers

    async def test_selective_auth_works_in_route_mode(self):
        host = self._host()
        FastAPIMCP(
            mixed_auth_app(),
            mode="tools",
            name="sel-rt",
            auth=InMemoryOAuthProvider(base_url=BASE),
            selective_auth=True,
        ).mount_to(host, "/mcp", route_mode="route", stateless_http=True)
        async with http_client(host, base_url=BASE) as c:
            init = await streamable_post(c, "/mcp", jsonrpc_initialize())
            assert init.status_code == 200, "anonymous discovery"
            public = jsonrpc("tools/call", {"name": "list_users", "arguments": {}})
            assert (await streamable_post(c, "/mcp", public)).status_code == 200
            protected = jsonrpc("tools/call", {"name": "whoami", "arguments": {}})
            assert (await streamable_post(c, "/mcp", protected)).status_code == 401

    async def test_host_route_at_the_same_path_keeps_precedence(self):
        host = FastAPI()

        @host.post("/mcp")
        async def mine(request: Request):
            return {"mine": True}

        FastAPIMCP(users_app(), name="under").mount_to(
            host, "/mcp", route_mode="route", stateless_http=True
        )
        async with http_client(host, base_url=BASE) as c:
            r = await c.post("/mcp", json=jsonrpc_initialize())
            assert r.json() == {"mine": True}

    def test_unknown_mode_is_a_config_error(self):
        with pytest.raises(GQLMCPConfigError, match="route_mode"):
            FastAPIMCP(users_app()).mount_to(FastAPI(), route_mode="splice")  # type: ignore[arg-type]
