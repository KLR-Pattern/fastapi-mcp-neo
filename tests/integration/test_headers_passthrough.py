"""Per-call header passthrough at the handler altitude: config
normalization, invoker extra_headers, the execute() context chain, and
the adversarial cache/caller-isolation scenarios.

The security model under test: untrusted caller headers are filtered ONCE
at the untrusted boundary, after which ``execute(headers=...)`` carries
the caller's credentials — the SINGLE identity source (no server-side
provider). Default whitelist is ("authorization",); an explicitly empty
sequence disables forwarding.
"""

import asyncio

import pytest
from fastapi import FastAPI, Header, HTTPException, Request
from graphql import GraphQLError
from pydantic import BaseModel

from fastapi_mcp_neo.handler import RouterGraphQLHandler
from fastapi_mcp_neo.invoker import HeaderContext
from tests.support.apps import WHOAMI_QUERY, auth_app
from tests.support.models import NoteOut, WhoOut


class TestHandlerConfig:
    def test_normalizes_config_lowercase(self):
        handler = RouterGraphQLHandler(auth_app(), passthrough_headers=["Authorization"])
        assert handler.passthrough_headers == ("authorization",)

    def test_default_is_authorization_only(self):
        assert RouterGraphQLHandler(auth_app()).passthrough_headers == ("authorization",)

    def test_empty_sequence_disables(self):
        assert RouterGraphQLHandler(auth_app(), passthrough_headers=[]).passthrough_headers == ()

    def test_blank_entries_dropped(self):
        handler = RouterGraphQLHandler(
            auth_app(), passthrough_headers=["", "  ", "Authorization"]
        )
        assert handler.passthrough_headers == ("authorization",)


class TestInvokeExtraHeaders:
    async def test_extra_headers_reach_route(self, make_handler):
        handler = make_handler(auth_app())
        route = next(r for r in handler.routes if r.path == "/whoami")
        result = await handler.invoker.invoke(
            route, {}, extra_headers={"authorization": "Bearer jwt-alice"}
        )
        assert result == {"user": "alice"}

    async def test_extra_headers_none_is_noop(self, make_handler):
        handler = make_handler(auth_app())
        route = next(r for r in handler.routes if r.path == "/whoami")
        # No headers, no identity: no server-side credential to fall back on.
        with pytest.raises(GraphQLError) as exc:
            await handler.invoker.invoke(route, {}, extra_headers=None)
        assert exc.value.extensions["code"] == "HTTP_401"


class TestExecuteChain:
    async def test_headers_reach_route(self, make_handler):
        handler = make_handler(auth_app())
        result = await handler.execute(
            WHOAMI_QUERY, headers={"authorization": "Bearer jwt-alice"}
        )
        assert result["data"]["iam"]["whoami"] == {"user": "alice"}

    async def test_without_headers_unchanged(self, make_handler):
        handler = make_handler(auth_app())
        result = await handler.execute(WHOAMI_QUERY)
        assert result["data"]["iam"]["whoami"] is None
        assert result["errors"][0]["extensions"]["code"] == "HTTP_401"

    async def test_concurrent_executions_do_not_cross(self, make_handler):
        handler = make_handler(auth_app())

        async def as_user(token: str) -> str:
            r = await handler.execute(
                WHOAMI_QUERY, headers={"authorization": f"Bearer {token}"}
            )
            return r["data"]["iam"]["whoami"]["user"]

        alice, bob = await asyncio.gather(as_user("jwt-alice"), as_user("jwt-bob"))
        assert (alice, bob) == ("alice", "bob")


class TestAuthPassthroughAdversarial:
    """Reddit feedback (r/mcp): pin the auth-passthrough claim adversarially.

    1. Warm the document cache with one caller, then let a SECOND caller's
       token expire: on the shared cache-hit path the expired caller must
       fail authentication while the other still gets only their own data —
       the compile cache must never carry credentials.
    2. One document mixing an allowed endpoint with a forbidden one: assert
       BOTH the surviving data and the field-level error."""

    @staticmethod
    def _app(state: dict) -> FastAPI:
        app = FastAPI()

        @app.get("/whoami", response_model=WhoOut, tags=["iam"])
        async def whoami(
            authorization: str | None = Header(default=None),
        ) -> WhoOut:
            token = authorization.removeprefix("Bearer ").strip() if authorization else ""
            if token not in state["valid"]:
                raise HTTPException(status_code=401, detail="expired or invalid token")
            return WhoOut(user=state["users"][token])

        @app.get("/secrets", response_model=NoteOut, tags=["iam"])
        async def secrets(
            authorization: str | None = Header(default=None),
        ) -> NoteOut:
            token = authorization.removeprefix("Bearer ").strip() if authorization else ""
            if token not in state["valid"]:
                raise HTTPException(status_code=401, detail="expired or invalid token")
            if state["users"][token] != "admin":
                raise HTTPException(status_code=403, detail="admin only")
            return NoteOut(author="admin", text="42")

        return app

    @staticmethod
    def _state() -> dict:
        return {
            "valid": {"tok-alice", "tok-admin"},
            "users": {"tok-alice": "alice", "tok-admin": "admin"},
        }

    async def test_cache_hit_with_expired_token_isolates_callers(self, make_handler):
        state = self._state()
        handler = make_handler(self._app(state))
        query = "{ iam { whoami { user } } }"

        # Warm the compile cache as alice (token still valid)...
        warm = await handler.execute(query, headers={"authorization": "Bearer tok-alice"})
        assert warm["data"]["iam"]["whoami"] == {"user": "alice"}

        # ...then alice's token expires AFTER the cache was warmed.
        state["valid"].discard("tok-alice")

        # Same DOCUMENT (compile cache HIT for both), different credentials,
        # launched concurrently.
        async def as_token(token: str):
            return await handler.execute(
                query, headers={"authorization": f"Bearer {token}"}
            )

        alice, admin = await asyncio.gather(as_token("tok-alice"), as_token("tok-admin"))
        assert alice["data"]["iam"]["whoami"] is None
        assert alice["errors"][0]["extensions"]["code"] == "HTTP_401"
        assert admin["data"]["iam"]["whoami"] == {"user": "admin"}
        assert "errors" not in admin

    async def test_mixed_allowed_and_forbidden_in_one_document(self, make_handler):
        state = self._state()
        handler = make_handler(self._app(state))
        result = await handler.execute(
            "{ iam { whoami { user } secrets { text } } }",
            headers={"authorization": "Bearer tok-alice"},  # member, not admin
        )
        # The allowed sibling survives; only the forbidden field nulls itself.
        assert result["data"]["iam"]["whoami"] == {"user": "alice"}
        assert result["data"]["iam"]["secrets"] is None
        assert result["errors"][0]["extensions"]["code"] == "HTTP_403"
        assert len(result["errors"]) == 1


class TestExtraHeadersHook:
    """The server-side ``extra_headers`` hook through ``execute()``: run once
    per route call inside the resolver, merged over the passthrough set,
    isolated per concurrent caller. This is the trusted side of the header
    boundary — its output is not filtered through the passthrough whitelist."""

    @staticmethod
    def _echo_app() -> FastAPI:
        class EchoOut(BaseModel):
            tenant: str | None
            trusted: str | None
            who: str | None

        app = FastAPI()

        @app.get("/a", response_model=EchoOut, tags=["t"])
        async def a(request: Request) -> EchoOut:
            h = request.headers
            return EchoOut(tenant=h.get("x-tenant"), trusted=h.get("x-trusted"), who=h.get("x-who"))

        @app.get("/b", response_model=EchoOut, tags=["t"])
        async def b(request: Request) -> EchoOut:
            h = request.headers
            return EchoOut(tenant=h.get("x-tenant"), trusted=h.get("x-trusted"), who=h.get("x-who"))

        return app

    ECHO = "{ tenant trusted who }"
    DOC = "{ t { a { tenant trusted who } b { tenant trusted who } } }"

    async def test_hook_output_reaches_the_route_and_wins_over_passthrough(self, make_handler):
        seen: list[HeaderContext] = []

        def hook(ctx: HeaderContext) -> dict[str, str]:
            seen.append(ctx)
            return {"x-trusted": "server", "x-tenant": "server-side"}

        handler = make_handler(
            self._echo_app(), passthrough_headers=["x-tenant"], extra_headers=hook
        )
        r = await handler.execute(self.DOC, headers={"x-tenant": "caller"})
        for field in ("a", "b"):
            assert r["data"]["t"][field] == {
                "tenant": "server-side",  # hook wins over the forwarded value
                "trusted": "server",  # not in the whitelist: only the hook can set it
                "who": None,
            }
        assert [c.route.path for c in seen] == ["/a", "/b"], "once per route field, with its route"
        assert all(c.passthrough == {"x-tenant": "caller"} for c in seen)

    async def test_concurrent_callers_are_isolated(self, make_handler):
        """The hook derives a header from the per-call passthrough set: two
        concurrent executes must each see their own caller's value."""

        def hook(ctx: HeaderContext) -> dict[str, str]:
            return {"x-who": ctx.passthrough.get("x-tenant", "?")}

        handler = make_handler(
            self._echo_app(), passthrough_headers=["x-tenant"], extra_headers=hook
        )
        ra, rb = await asyncio.gather(
            handler.execute(self.DOC, headers={"x-tenant": "alice"}),
            handler.execute(self.DOC, headers={"x-tenant": "bob"}),
        )
        assert ra["data"]["t"]["a"]["who"] == "alice" and rb["data"]["t"]["a"]["who"] == "bob"
        assert ra["data"]["t"]["b"]["who"] == "alice" and rb["data"]["t"]["b"]["who"] == "bob"

    async def test_raising_hook_fails_that_field_only(self, make_handler):
        def boom(ctx: HeaderContext) -> dict[str, str]:
            if ctx.route.path == "/a":
                raise RuntimeError("exchange down")
            return {}

        handler = make_handler(self._echo_app(), extra_headers=boom)
        r = await handler.execute(self.DOC)
        assert r["data"]["t"]["a"] is None
        assert "exchange down" in r["errors"][0]["message"]
        assert r["data"]["t"]["b"]["trusted"] is None  # sibling survived

    def test_rejects_non_callable(self):
        with pytest.raises(TypeError, match="extra_headers must be a callable"):
            RouterGraphQLHandler(self._echo_app(), extra_headers={"x": "y"})  # type: ignore[arg-type]

    def test_property(self):
        hook = lambda ctx: {}  # noqa: E731
        assert RouterGraphQLHandler(self._echo_app()).extra_headers is None
        assert RouterGraphQLHandler(self._echo_app(), extra_headers=hook).extra_headers is hook
