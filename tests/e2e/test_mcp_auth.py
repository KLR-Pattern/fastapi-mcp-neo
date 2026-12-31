"""MCP server auth wiring: fastmcp auth providers, OAuth discovery at the
host root (RFC 9728/8414), and the auth_at_root mount flavor.

Complementary to e2e/test_oauth_flow.py: that file drives the full caller
OAuth dance; this one pins how the server exposes the provider.
"""

import json

import pytest
from fastapi import FastAPI
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider

from fastapi_mcp_neo import FastAPIMCP, GQLMCPConfigError
from tests.support.apps import mixed_auth_app, users_app
from tests.support.mcp import (
    http_client,
    jsonrpc,
    jsonrpc_initialize,
    open_session,
    rpc_messages,
    streamable_post,
)


class TestAuthProviderPassthrough:
    def test_auth_provider_reaches_fastmcp(self):
        provider = InMemoryOAuthProvider(base_url="http://t")
        mcp = FastAPIMCP(users_app(), name="auth-api", auth=provider)
        assert mcp.mcp.auth is provider

    def test_no_auth_by_default(self):
        mcp = FastAPIMCP(users_app(), name="plain-api")
        assert mcp.mcp.auth is None

    async def test_mount_exposes_well_known_at_host_root(self):
        """The 401 challenge advertises PR metadata at a host-root URL; the
        mount must keep that promise (RFC 9728/8414)."""
        app = FastAPI()
        mcp = FastAPIMCP(
            users_app(), name="auth-api", auth=InMemoryOAuthProvider(base_url="http://localhost:9")
        )
        mcp.mount_to(app, "/mcp")

        well_known = [
            r.path
            for r in app.router.routes
            if getattr(r, "path", "").startswith("/.well-known/")
        ]
        assert well_known, "well-known routes must exist at the host root"

        async with http_client(app, base_url="http://localhost:9") as c:
            for path in well_known:
                r = await c.get(path)
                assert r.status_code == 200, (path, r.status_code)

    def test_auth_at_root_requires_auth(self):
        mcp = FastAPIMCP(users_app(), name="no-auth")
        with pytest.raises(Exception, match="auth_at_root requires"):
            mcp.mount_to(FastAPI(), "/mcp", auth_at_root=True)

    async def test_auth_at_root_serves_endpoint_and_oauth_at_root(self):
        """auth_at_root: MCP endpoint at `path`, OAuth/discovery at the host
        root, the sub-app's auth middleware intact, host routes keep
        precedence."""
        host = FastAPI()

        @host.get("/auth/callback")
        async def host_callback():
            return {"host": "route-wins"}

        mcp = FastAPIMCP(
            users_app(),
            name="auth-api",
            auth=InMemoryOAuthProvider(base_url="http://localhost:9"),
        )
        mcp.mount_to(host, "/mcp", auth_at_root=True)

        init = jsonrpc_initialize("2025-06-18")

        async with http_client(host, base_url="http://localhost:9") as c:
            base = {
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
            }
            r = await c.post("/mcp", headers=base, json=init)
            assert r.status_code == 401, "endpoint protected by the provider"
            assert "error=" not in r.headers["www-authenticate"]
            # present-but-invalid token: only a running auth backend can
            # tell the two 401s apart (RFC 6750 §3.1)
            r = await c.post(
                "/mcp", headers={**base, "authorization": "Bearer not-a-token"}, json=init
            )
            assert r.status_code == 401
            assert 'error="invalid_token"' in r.headers["www-authenticate"]
            r = await c.get("/authorize")
            assert r.status_code in (400, 302), "authorize reachable at root"
            r = await c.get("/.well-known/oauth-authorization-server")
            assert r.status_code == 200, "discovery metadata at host root"
            r = await c.get("/auth/callback")
            assert r.json() == {"host": "route-wins"}


class TestSelectiveAuth:
    """``selective_auth=True``: the provider's OAuth routes and discovery
    stay, but its 401 challenge is issued ONLY for calls that touch a route
    with a security dependency. Everything else — initialize, tools/list,
    discovery tools, public calls — is anonymous. The 401 itself is
    fastmcp's (same ``WWW-Authenticate`` shape as the blanket mode)."""

    BASE = "http://localhost:9"
    PATH = "/mcp/"

    @staticmethod
    def _provider() -> InMemoryOAuthProvider:
        return InMemoryOAuthProvider(base_url="http://localhost:9")

    def _mounted(self, mode: str, **mount_kw) -> FastAPI:
        host = FastAPI()
        FastAPIMCP(
            mixed_auth_app(),
            mode=mode,  # type: ignore[arg-type]
            name="selective-api",
            auth=self._provider(),
            selective_auth=True,
        ).mount_to(host, "/mcp", **mount_kw)
        return host

    # ------------------------------------------------------------- wiring

    def test_requires_an_auth_provider(self):
        with pytest.raises(GQLMCPConfigError, match="selective_auth requires auth="):
            FastAPIMCP(mixed_auth_app(), selective_auth=True)

    def test_streamable_route_carries_the_selective_middleware(self):
        """The swap lands on the one route fastmcp guards; with the flag off
        the blanket middleware stays (default behaviour untouched)."""
        selective = FastAPIMCP(
            mixed_auth_app(), auth=self._provider(), selective_auth=True
        )
        blanket = FastAPIMCP(mixed_auth_app(), auth=self._provider())

        def endpoints(mcp) -> list[str]:
            return [
                type(getattr(r, "endpoint", None)).__name__
                for r in mcp.mcp.http_app(path="/").routes
            ]

        assert "SelectiveAuth" in endpoints(selective)
        assert "RequireAuthMiddleware" in endpoints(blanket)
        assert "SelectiveAuth" not in endpoints(blanket)

    # --------------------------------------------------------- tools mode

    async def test_tools_mode_anonymous_discovery_and_public_call_pass(self):
        host = self._mounted("tools")
        async with http_client(host, base_url=self.BASE) as c:
            sid = await open_session(c, self.PATH)
            listing = await streamable_post(c, self.PATH, jsonrpc("tools/list"), session_id=sid)
            assert listing.status_code == 200
            names = [t["name"] for t in rpc_messages(listing)[0]["result"]["tools"]]
            assert {"list_users", "whoami"} <= set(names), names

            call = await streamable_post(
                c,
                self.PATH,
                jsonrpc("tools/call", {"name": "list_users", "arguments": {}}),
                session_id=sid,
            )
            assert call.status_code == 200
            assert _ok(call)

    async def test_tools_mode_protected_call_gets_the_challenge(self):
        host = self._mounted("tools")
        async with http_client(host, base_url=self.BASE) as c:
            sid = await open_session(c, self.PATH)
            call = await streamable_post(
                c,
                self.PATH,
                jsonrpc("tools/call", {"name": "whoami", "arguments": {}}),
                session_id=sid,
            )
            assert call.status_code == 401
            # fastmcp's own challenge: resource metadata pointer, no error attr (RFC 6750 §3.1)
            www = call.headers["www-authenticate"]
            assert www.startswith("Bearer ")
            assert f'resource_metadata="{self.BASE}/.well-known/oauth-protected-resource"' in www
            assert "error=" not in www

            bad = await streamable_post(
                c,
                self.PATH,
                jsonrpc("tools/call", {"name": "whoami", "arguments": {}}),
                session_id=sid,
                headers={"authorization": "Bearer not-a-token"},
            )
            assert bad.status_code == 401
            assert 'error="invalid_token"' in bad.headers["www-authenticate"]

    async def test_tools_mode_public_call_ignores_a_bad_token(self):
        """A public call is not ours to judge: an invalid token on it is
        never verified, so it passes — the challenge is per protected call."""
        host = self._mounted("tools")
        async with http_client(host, base_url=self.BASE) as c:
            sid = await open_session(c, self.PATH)
            call = await streamable_post(
                c,
                self.PATH,
                jsonrpc("tools/call", {"name": "list_users", "arguments": {}}),
                session_id=sid,
                headers={"authorization": "Bearer not-a-token"},
            )
            assert call.status_code == 200

    # ------------------------------------------------------ graphql modes

    @pytest.mark.parametrize("mode", ["graphql", "progressive"])
    async def test_document_level_gate(self, mode: str):
        """Public document → anonymous 200; a document touching the protected
        route — directly or mixed with public fields — → 401 for the WHOLE
        call; discovery tools stay public."""
        host = self._mounted(mode)
        async with http_client(host, base_url=self.BASE) as c:
            sid = await open_session(c, self.PATH)

            public_body = jsonrpc(
                "tools/call", {"name": "graphql_query", "arguments": {"query": PUBLIC_DOC}}
            )
            public = await streamable_post(c, self.PATH, public_body, session_id=sid)
            assert public.status_code == 200
            assert _ok(public)

            if mode == "progressive":
                domains = await streamable_post(
                    c,
                    self.PATH,
                    jsonrpc("tools/call", {"name": "list_domains", "arguments": {}}),
                    session_id=sid,
                )
                assert domains.status_code == 200

            for doc in (PROTECTED_DOC, MIXED_DOC, ALIASED_DOC):
                body = jsonrpc("tools/call", {"name": "graphql_query", "arguments": {"query": doc}})
                call = await streamable_post(c, self.PATH, body, session_id=sid)
                assert call.status_code == 401, doc
                assert 'resource_metadata="' in call.headers["www-authenticate"]

    # ------------------------------------------------------- mount flavours

    async def test_auth_at_root_splices_the_selective_route(self):
        host = FastAPI()
        FastAPIMCP(
            mixed_auth_app(),
            mode="tools",
            name="selective-api",
            auth=self._provider(),
            selective_auth=True,
        ).mount_to(host, "/mcp", auth_at_root=True)
        async with http_client(host, base_url=self.BASE) as c:
            init = await streamable_post(c, "/mcp", jsonrpc("initialize"))
            assert init.status_code == 200, "discovery is anonymous"
            sid = init.headers["mcp-session-id"]
            body = jsonrpc("tools/call", {"name": "whoami", "arguments": {}})
            protected = await streamable_post(c, "/mcp", body, session_id=sid)
            assert protected.status_code == 401
            assert 'resource_metadata="' in protected.headers["www-authenticate"]
            # the blanket mode is the contrast: with the flag off, initialize itself is challenged
            blanket_host = FastAPI()
            FastAPIMCP(mixed_auth_app(), auth=self._provider()).mount_to(
                blanket_host, "/mcp", auth_at_root=True
            )
        async with http_client(blanket_host, base_url=self.BASE) as c:
            init = await streamable_post(c, "/mcp", jsonrpc("initialize"))
            assert init.status_code == 401

    async def test_stateless_http_keeps_the_gate(self):
        """stateless_http hands out no session: every POST stands alone, and
        so does the gate (one decision per request)."""
        host = self._mounted("tools", stateless_http=True)
        async with http_client(host, base_url=self.BASE) as c:
            init = await streamable_post(c, self.PATH, jsonrpc("initialize"))
            assert init.status_code == 200
            public = jsonrpc("tools/call", {"name": "list_users", "arguments": {}})
            assert (await streamable_post(c, self.PATH, public)).status_code == 200
            protected = jsonrpc("tools/call", {"name": "whoami", "arguments": {}})
            assert (await streamable_post(c, self.PATH, protected)).status_code == 401


PUBLIC_DOC = "{ iam { list_users { id } } }"
PROTECTED_DOC = "{ iam { whoami { user } } }"
MIXED_DOC = "{ iam { list_users { id } whoami { user } } }"
ALIASED_DOC = "{ iam { me: whoami { user } } }"


def _ok(response) -> bool:
    """A tool call that ran: HTTP 200, no isError, and no failure envelope
    (tools mode answers ``{"data": ...}``, the executor tools
    ``{"success": true, "data": ...}`` — the latter reports failures in-band)."""
    result = rpc_messages(response)[0]["result"]
    if result.get("isError"):
        return False
    return json.loads(result["content"][0]["text"]).get("success", True) is True


class TestSelectiveAuthWithOperationIdNames:
    """The protected set is keyed by the names clients actually call: with
    ``name_from="operation_id"`` the challenge answers to the operationId
    name, and the function-name spelling is simply an unknown tool."""

    async def test_gate_follows_the_configured_names(self):
        host = FastAPI()
        FastAPIMCP(
            mixed_auth_app(),
            mode="tools",
            name="by-id",
            auth=InMemoryOAuthProvider(base_url="http://localhost:9"),
            selective_auth=True,
            name_from=lambda route: f"{route.field_name}_v2",
        ).mount_to(host, "/mcp")
        async with http_client(host, base_url="http://localhost:9") as c:
            sid = await open_session(c, "/mcp/")
            listing = await streamable_post(c, "/mcp/", jsonrpc("tools/list"), session_id=sid)
            names = {t["name"] for t in rpc_messages(listing)[0]["result"]["tools"]}
            assert names == {"list_users_v2", "whoami_v2"}

            whoami = jsonrpc("tools/call", {"name": "whoami_v2", "arguments": {}})
            assert (await streamable_post(c, "/mcp/", whoami, session_id=sid)).status_code == 401
            public = jsonrpc("tools/call", {"name": "list_users_v2", "arguments": {}})
            assert (await streamable_post(c, "/mcp/", public, session_id=sid)).status_code == 200
