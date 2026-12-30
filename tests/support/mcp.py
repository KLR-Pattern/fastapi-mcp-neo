"""MCP/HTTP protocol helpers shared by the e2e suites."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from asgi_lifespan import LifespanManager
from fastapi import FastAPI


def tool_payload(result) -> dict:
    """Decode a fastmcp tool result's first text block as JSON."""
    return json.loads(result.content[0].text)


def jsonrpc_initialize(protocol_version: str = "2024-11-05") -> dict:
    """A minimal JSON-RPC initialize body for streamable-HTTP tests."""
    return {
        "jsonrpc": "2.0",
        "method": "initialize",
        "id": 1,
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }


def asgi_client_factory(app: FastAPI):
    """fastmcp httpx_client_factory hook routed through in-process ASGI."""

    def factory(**kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kwargs)

    return factory


@asynccontextmanager
async def http_client(
    app: FastAPI, base_url: str = "http://t"
) -> AsyncIterator[httpx.AsyncClient]:
    """Lifespan-managed httpx client against an in-process ASGI app."""
    async with LifespanManager(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=base_url
        ) as client:
            yield client


# --- streamable-HTTP (real ASGI) helpers: the only path where middleware runs

STREAMABLE_HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}


def jsonrpc(method: str, params: dict | None = None, *, request_id: int | None = 1) -> dict:
    """A JSON-RPC 2.0 request body (``request_id=None`` → notification)."""
    message: dict = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


def rpc_messages(response: httpx.Response) -> list[dict]:
    """JSON-RPC messages in a streamable-HTTP response: SSE ``data:`` lines
    for ``text/event-stream``, the body itself for ``application/json``."""
    if "text/event-stream" not in response.headers.get("content-type", ""):
        return [response.json()] if response.content else []
    return [
        json.loads(line[5:].strip())
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]


async def streamable_post(
    client: httpx.AsyncClient,
    path: str,
    body: dict,
    *,
    session_id: str | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    """POST one JSON-RPC message to a streamable-HTTP MCP endpoint."""
    merged = {**STREAMABLE_HEADERS, **(headers or {})}
    if session_id:
        merged["mcp-session-id"] = session_id
    return await client.post(path, headers=merged, json=body)


async def open_session(
    client: httpx.AsyncClient, path: str, *, headers: dict | None = None
) -> str:
    """``initialize`` + ``notifications/initialized``; returns the session id
    the endpoint hands out (streamable HTTP is stateful per session)."""
    init = await streamable_post(
        client,
        path,
        jsonrpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        ),
        headers=headers,
    )
    assert init.status_code == 200, (init.status_code, init.text)
    session_id = init.headers["mcp-session-id"]
    await streamable_post(
        client, path, jsonrpc("notifications/initialized", request_id=None), session_id=session_id
    )
    return session_id
