"""Internal seams of the selective-auth middleware: body peeking/replay,
JSON-RPC target inspection, and the route swap. The end-to-end behaviour
(live 401 vs anonymous pass-through) lives in e2e/test_mcp_auth.py."""

import json

from fastmcp.server.auth.middleware import RequireAuthMiddleware
from starlette.applications import Starlette
from starlette.routing import Route

from fastapi_mcp_neo.mcp.selective_auth import (
    SelectiveAuth,
    _peek_body,
    _touches_protected,
    swap_auth_middleware,
)


def _never(_params: dict) -> bool:
    return False


def _always(_params: dict) -> bool:
    return True


class TestTouchesProtected:
    def test_only_tools_call_is_inspected(self):
        body = json.dumps({"jsonrpc": "2.0", "method": "initialize", "params": {}}).encode()
        assert _touches_protected(body, _always) is False
        assert _touches_protected(body, _never) is False

    def test_gate_decides_for_tools_call(self):
        body = json.dumps(
            {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "whoami"}}
        ).encode()
        assert _touches_protected(body, _always) is True
        assert _touches_protected(body, lambda p: p["name"] == "whoami") is True
        assert _touches_protected(body, lambda p: p["name"] == "list_users") is False

    def test_batched_requests_any_protected_suffices(self):
        batch = [
            {"jsonrpc": "2.0", "method": "tools/list"},
            {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "whoami"}},
        ]
        assert _touches_protected(json.dumps(batch).encode(), _always) is True

    def test_missing_or_malformed_params_are_not_ours(self):
        for params in (None, "text", 3):
            body = json.dumps({"method": "tools/call", "params": params}).encode()
            assert _touches_protected(body, _always) is False

    def test_unparseable_or_empty_body_passes(self):
        assert _touches_protected(b"", _always) is False
        assert _touches_protected(b"not json", _always) is False
        assert _touches_protected(b"[1, 2", _always) is False
        assert _touches_protected(json.dumps("just a string").encode(), _always) is False


class TestPeekBody:
    async def test_replays_the_whole_body_once(self):
        messages = [
            {"type": "http.request", "body": b"ab", "more_body": True},
            {"type": "http.request", "body": b"cd", "more_body": False},
            {"type": "http.disconnect"},
        ]
        queue = list(messages)

        async def receive():
            return queue.pop(0)

        body, replay = await _peek_body(receive)
        assert body == b"abcd"
        assert await replay() == {"type": "http.request", "body": b"abcd", "more_body": False}
        # after the replay the original stream continues untouched
        assert await replay() == {"type": "http.disconnect"}

    async def test_disconnect_before_body_keeps_original_receive(self):
        async def receive():
            return {"type": "http.disconnect"}

        original = receive
        body, replay = await _peek_body(receive)
        assert body == b""
        assert replay is original


class TestSwap:
    @staticmethod
    def _app() -> Starlette:
        async def handler(_scope, _receive, _send): ...
        return Starlette(
            routes=[
                Route("/public", handler, methods=["GET", "POST"]),
                Route(
                    "/mcp",
                    RequireAuthMiddleware(handler, [], "http://t/.well-known/pr", None),
                    methods=["GET", "POST", "DELETE"],
                ),
            ]
        )

    def test_swaps_only_the_guarded_route_and_preserves_its_shape(self):
        app = self._app()
        assert swap_auth_middleware(app, _always) == 1
        public, guarded = app.routes
        assert type(getattr(public, "endpoint", None)).__name__ == "function"  # untouched
        assert isinstance(guarded.endpoint, SelectiveAuth)
        assert guarded.path == "/mcp"
        # HEAD is auto-added for GET (Starlette) and must survive the rebuild
        assert sorted(guarded.methods) == ["DELETE", "GET", "HEAD", "POST"]
        # same challenge parameters as the middleware it replaced
        assert guarded.endpoint.resource_metadata_url == "http://t/.well-known/pr"
        assert guarded.endpoint.challenge_scopes == []  # fastmcp normalizes None -> []
        assert guarded.endpoint.is_protected is _always

    def test_is_idempotent(self):
        app = self._app()
        assert swap_auth_middleware(app, _always) == 1
        assert swap_auth_middleware(app, _never) == 0, "already selective: not re-wrapped"

    def test_zero_when_fastmcp_surface_changed(self):
        async def handler(_scope, _receive, _send): ...
        assert swap_auth_middleware(Starlette(routes=[Route("/mcp", handler)]), _always) == 0

    async def test_non_post_requests_bypass_the_gate(self):
        """GET (the SSE stream) and non-HTTP scopes are never a tool call:
        straight through to the app, even for a gate that would protect
        everything — and without touching ``receive`` (no body to peek)."""
        calls: list[str | None] = []

        async def app(scope, receive, send):
            calls.append(scope["method"])

        async def receive():
            raise AssertionError("a non-POST request must not read the body")

        middleware = SelectiveAuth(app, [], None, None, is_protected=_always)
        await middleware({"type": "http", "method": "GET"}, receive, None)
        await middleware({"type": "websocket", "method": None}, receive, None)
        assert calls == ["GET", None]
