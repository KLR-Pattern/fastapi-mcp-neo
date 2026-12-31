"""Bound the ASGI response before httpx buffers it."""

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass

from httpx import ASGITransport, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class ResponseTooLarge(Exception):
    def __init__(self, limit: int, status: int, headers: Mapping[str, str]) -> None:
        super().__init__(f"response exceeds {limit} bytes")
        self.limit = limit
        self.status = status
        self.headers = headers


@dataclass
class _Read:
    status: int = 0
    headers: tuple[tuple[bytes, bytes], ...] = ()
    size: int = 0
    over_limit: bool = False
    complete: bool = False


class BoundedASGITransport(ASGITransport):
    """Keep the same httpx dispatch, but refuse oversized ASGI body chunks."""

    def __init__(self, app: ASGIApp, limit: int) -> None:
        self._inner = app
        self._limit = limit
        self._read: ContextVar[_Read] = ContextVar("neo_asgi_read")
        super().__init__(app=self._bounded_app, raise_app_exceptions=False)

    async def _bounded_app(self, scope: Scope, receive: Receive, send: Send) -> None:
        read = self._read.get()

        async def bounded_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                read.status = message["status"]
                read.headers = tuple(message.get("headers", ()))
            elif message["type"] == "http.response.body":
                read.size += len(message.get("body", b""))
                if read.size > self._limit:
                    read.over_limit = True
                    # Stop the producer without forwarding the crossing chunk
                    # (and without misrepresenting the partial body as success).
                    raise ResponseTooLarge(self._limit, read.status, {})
                read.complete = not message.get("more_body", False)
            await send(message)

        await self._inner(scope, receive, bounded_send)

    async def handle_async_request(self, request: Request) -> Response:
        read = _Read()
        token = self._read.set(read)
        try:
            response = await super().handle_async_request(request)
        finally:
            self._read.reset(token)
        # httpx may swallow an exception from send (including task groups).
        if read.over_limit:
            await response.aclose()
            raise ResponseTooLarge(
                self._limit,
                read.status or response.status_code,
                {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in read.headers},
            )
        if read.status and not read.complete:
            response.extensions["neo_incomplete_body"] = True
        return response
