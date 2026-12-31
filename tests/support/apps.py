"""Shared FastAPI app factories — one canonical app per scenario.

Factories are FUNCTIONS called per test. Several build mutable state
(users_app's dict, multi_domain_app's users) that tests may mutate, so a
module-level app instance would leak state between tests. Never bind one.
"""

from enum import Enum
from typing import Annotated, Any

from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from tests.support.models import (
    ItemCreate,
    ItemOut,
    NoteIn,
    NoteOut,
    ProbeOut,
    ThingOut,
    UserCreate,
    UserOut,
    WhoOut,
)

TOKENS = {"jwt-alice": "alice", "jwt-bob": "bob", "jwt-service": "service"}

security = HTTPBearer(auto_error=True)


def bearer_user(creds: HTTPAuthorizationCredentials = Depends(security)) -> str:
    if creds.credentials not in TOKENS:
        raise ValueError(f"unknown token {creds.credentials!r}")
    return TOKENS[creds.credentials]


def items_app() -> FastAPI:
    """Shop items CRUD: the canonical scan/build/execute fixture app."""
    app = FastAPI()

    @app.get("/items", response_model=list[ItemOut], tags=["shop"])
    async def list_items(limit: int = 2):
        return [ItemOut(id=i, name=f"i{i}") for i in range(limit)]

    @app.get("/items/{item_id}", response_model=ItemOut, tags=["shop"])
    async def get_item(item_id: int):
        return ItemOut(id=item_id, name="single")

    @app.post("/items", response_model=ItemOut, tags=["items"])
    async def create_item(payload: ItemCreate):
        return ItemOut(id=99, name=payload.name)

    return app


def users_app() -> FastAPI:
    """Auth-free iam app: query/composition behavior, no credentials.

    Credential behavior (passthrough, 401s) lives in auth_app instead.
    """
    app = FastAPI()
    users = {1: UserOut(id=1, name="alice", email="a@x.io"), 2: UserOut(id=2, name="bob")}
    next_id = 3

    @app.get("/users", response_model=list[UserOut], tags=["iam"])
    async def list_users(active: bool = True):
        return list(users.values()) if active else []

    @app.get("/users/{user_id}", response_model=UserOut, tags=["iam"])
    async def get_user(user_id: int):
        if user_id not in users:
            raise HTTPException(status_code=404, detail="no such user")
        return users[user_id]

    @app.post("/users", response_model=UserOut, tags=["iam"])
    async def create_user(payload: UserCreate):
        nonlocal next_id
        created = UserOut(id=next_id, name=payload.name, email=payload.email)
        users[next_id] = created
        next_id += 1
        return created

    return app


def multi_domain_app() -> FastAPI:
    """iam + billing + untagged routes: one app, several MCP scopes."""
    app = FastAPI()
    users = {1: UserOut(id=1, name="alice", email="a@x.io")}

    @app.get("/users", response_model=list[UserOut], tags=["iam:users"])
    async def list_users():
        return list(users.values())

    @app.post("/users", response_model=UserOut, tags=["iam:users"])
    async def create_user(payload: UserCreate):
        return UserOut(id=2, name=payload.name, email=payload.email)

    @app.get("/invoices", response_model=UserOut, tags=["billing:invoices"])
    async def list_invoices():
        return UserOut(id=1, name="inv-1")

    @app.get("/ping")
    async def ping():
        return {"pong": True}

    return app


def auth_app() -> FastAPI:
    """Bearer-token iam app for credential-passthrough scenarios."""
    app = FastAPI()

    @app.get("/whoami", response_model=WhoOut, tags=["iam"])
    async def whoami(user: str = Depends(bearer_user)) -> WhoOut:
        """Echo the caller's identity as resolved from its Bearer token."""
        return WhoOut(user=user)

    @app.get("/probe", response_model=ProbeOut, tags=["iam"])
    async def probe(request: Request, user: str = Depends(bearer_user)) -> ProbeOut:
        """Report whether a smuggled internal header reached the route."""
        return ProbeOut(user=user, x_internal_token_seen="x-internal-token" in request.headers)

    @app.post("/notes", response_model=NoteOut, tags=["iam"])
    async def create_note(payload: NoteIn, user: str = Depends(bearer_user)) -> NoteOut:
        return NoteOut(author=user, text=payload.text)

    return app


WHOAMI_QUERY = "{ iam { whoami { user } } }"


def mixed_auth_app() -> FastAPI:
    """One public and one protected route in the SAME domain — the fixture
    for selective MCP auth: a document touching only ``list_users`` must
    pass anonymously, one touching ``whoami`` must be challenged."""
    app = FastAPI()

    @app.get("/users", response_model=list[UserOut], tags=["iam"])
    async def list_users() -> list[UserOut]:
        return [UserOut(id=1, name="alice", email="a@x.io")]

    @app.get("/whoami", response_model=WhoOut, tags=["iam"])
    async def whoami(user: str = Depends(bearer_user)) -> WhoOut:
        return WhoOut(user=user)

    return app


def big_app(n: int = 30) -> FastAPI:
    """App with ``n`` distinct GET routes, for progressive-threshold tests.

    Endpoint function names are distinct (``thing_0`` …) because duplicate
    names now fail fast at scan time.
    """
    app = FastAPI()

    for i in range(n):

        def make_handler(k: int):
            async def handler() -> ThingOut:
                return ThingOut(id=k)

            handler.__name__ = f"thing_{k}"
            return handler

        app.get(f"/thing{i}", response_model=ThingOut)(make_handler(i))

    return app


def scanner_app() -> FastAPI:
    """Route-exposure matrix app: one route per scanner outcome (clean,
    dependency-merged, raw Response, hidden, required-header, multi-verb)."""
    app = FastAPI()

    def dep_filter(active: bool = Query(True)):
        return active

    @app.get("/items", response_model=list[ItemOut], tags=["shop:catalog"])
    async def list_items(active: bool = Depends(dep_filter), limit: int = Query(10)):
        return [ItemOut(id=1, name="a")] * limit

    @app.get("/items/{item_id}", response_model=ItemOut, tags=["shop:catalog"])
    async def get_item(item_id: int):
        return ItemOut(id=item_id, name="a")

    @app.get("/ping")
    async def ping():
        return {"pong": True}

    @app.get("/health", response_model=ItemOut)
    async def health():
        return ItemOut(id=0, name="ok")

    @app.post("/items", response_model=ItemOut)
    async def create_item(payload: ItemCreate):
        return ItemOut(id=2, name=payload.name)

    @app.post("/bulk", response_model=list[ItemOut])
    async def create_bulk(a: ItemCreate, b: ItemCreate):
        return []

    @app.get("/raw")
    async def raw() -> PlainTextResponse:
        return PlainTextResponse("x")

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(iter(["x"]))

    @app.get("/hidden", include_in_schema=False, response_model=ItemOut)
    async def hidden():
        return ItemOut(id=0, name="h")

    @app.get("/needs-header")
    async def needs_header(x_token: Annotated[str, Header()]):
        return {"ok": True}

    @app.get("/optional-header")
    async def optional_header(x_opt: Annotated[str | None, Header()] = None):
        return {"ok": True}

    @app.patch("/items/{item_id}", response_model=ItemOut)
    async def patch_item(item_id: int, payload: ItemCreate):
        return ItemOut(id=item_id, name=payload.name)

    return app


def add_ping(app: FastAPI) -> None:
    """Attach the minimal tagged ping route shared by contract suites."""

    @app.get("/ping", response_model=str, tags=["t"])
    async def ping() -> str:
        return "pong"


class HeadersSeen(BaseModel):
    """What a header_args_app route observed on its request."""

    idempotency_key: str | None = None
    region: str | None = None
    raw_name: str | None = None
    retries: int | None = None
    sid: str | None = None
    theme: str | None = None
    authorization: str | None = None


def header_args_app() -> FastAPI:
    """REQUIRED Header()/Cookie() parameters in every shape the bridge
    accepts: kebab-case wire name, alias, convert_underscores=False, a
    non-str scalar, two cookies on one route — plus a collision with the
    passthrough default (skipped unless the whitelist drops it)."""

    class Region(str, Enum):
        eu = "eu"
        us = "us"

    app = FastAPI()

    @app.post("/pay", response_model=HeadersSeen, tags=["hdr"])
    async def pay(
        idempotency_key: str = Header(),
        retries: int = Header(),
        authorization: str | None = Header(default=None),
    ) -> HeadersSeen:
        return HeadersSeen(
            idempotency_key=idempotency_key, retries=retries, authorization=authorization
        )

    @app.get("/region", response_model=HeadersSeen, tags=["hdr"])
    async def region(
        region: Region = Header(alias="X-Region"),
        raw_name: str = Header(convert_underscores=False),
    ) -> HeadersSeen:
        return HeadersSeen(region=region.value, raw_name=raw_name)

    @app.get("/prefs", response_model=HeadersSeen, tags=["hdr"])
    async def prefs(sid: str = Cookie(), theme: str = Cookie(alias="theme")) -> HeadersSeen:
        return HeadersSeen(sid=sid, theme=theme)

    @app.get("/locked", response_model=HeadersSeen, tags=["hdr"])
    async def locked(authorization: str = Header()) -> HeadersSeen:
        return HeadersSeen(authorization=authorization)

    return app


class UploadResult(BaseModel):
    filename: str | None = None
    content_type: str | None = None
    size: int = 0
    note: str | None = None
    tags: list[str] = []
    names: list[str] = []
    path_value: str | None = None
    query_value: int | None = None
    tenant: str | None = None
    authorization: str | None = None


def uploads_app() -> FastAPI:
    """Form()/File() routes in the shapes the codec must tell apart:
    single file + form scalars + list field + path/query/header args,
    a file array, an optional file, and an OAuth2 password token endpoint
    (which must stay out of the schema by default)."""
    from fastapi.security import OAuth2PasswordRequestForm

    app = FastAPI()

    @app.get("/ping", tags=["files"])
    async def ping() -> dict:
        return {"ok": True}

    @app.post("/upload/{bucket}", response_model=UploadResult, tags=["files"])
    async def upload(
        bucket: str,
        doc: Annotated[UploadFile, File(description="the document")],
        note: Annotated[str, Form()],
        tags: Annotated[list[str], Form()] = [],  # noqa: B006 - FastAPI idiom
        retry: Annotated[int, Form()] = 0,
        limit: int = 10,
        x_tenant: str = Header(),
        request: Request = None,  # type: ignore[assignment]
    ) -> UploadResult:
        return UploadResult(
            filename=doc.filename,
            content_type=doc.content_type,
            size=len(await doc.read()),
            note=note,
            tags=tags,
            path_value=bucket,
            query_value=limit,
            tenant=x_tenant,
            authorization=request.headers.get("authorization") if request else None,
        )

    @app.post("/many", response_model=UploadResult, tags=["files"])
    async def many(docs: list[UploadFile]) -> UploadResult:
        return UploadResult(names=[d.filename for d in docs])

    @app.post("/optional", response_model=UploadResult, tags=["files"])
    async def optional(doc: UploadFile | None = None) -> UploadResult:
        return UploadResult(filename=doc.filename if doc else None)

    @app.post("/token")
    async def token(form: Annotated[OAuth2PasswordRequestForm, Depends()]) -> dict:
        return {"access_token": "t"}

    return app


def downloads_app(store_dir: Any = None) -> FastAPI:
    """Routes answering something other than JSON, in the shapes the
    response codec must tell apart: text, a file with Content-Disposition,
    a bare Response whose shape depends on a query flag, raw JSONResponse,
    a String field via response_class, a 202 with no body, and a stream
    (which must be declined). With ``store_dir``, ``POST /files`` stores an
    upload and ``GET /files/{file_id}`` serves it back — the round trip
    with the form codec."""
    from pathlib import Path

    from fastapi.responses import (
        FileResponse,
        HTMLResponse,
        JSONResponse,
        PlainTextResponse,
        Response,
        StreamingResponse,
    )

    app = FastAPI()
    state: dict[str, Any] = {"store": Path(store_dir) if store_dir else None, "next": 0}

    @app.get("/notes/{name}", tags=["docs"])
    def note(name: str) -> PlainTextResponse:
        body = f'# {name}\n\n{{"looks": "like json"}}'
        return PlainTextResponse(body, media_type="text/markdown")

    @app.get("/files/{file_id}", response_model=None, tags=["docs"])
    def download(file_id: int) -> FileResponse:
        path = state["store"] / f"{file_id}.bin"
        return FileResponse(path, media_type="application/zip", filename="report.zip")

    @app.post("/files", response_model=None, tags=["docs"])
    async def upload(payload: Annotated[bytes, File()]) -> Response:
        state["next"] += 1
        (state["store"] / f"{state['next']}.bin").write_bytes(payload)
        return JSONResponse({"id": state["next"]}, status_code=201)

    @app.get("/doc", response_model=None, tags=["docs"])
    def doc(format: str = "json") -> Response:
        if format == "text":
            return PlainTextResponse("plain")
        return JSONResponse({"kind": "json"})

    @app.get("/report", response_model=None, tags=["docs"])
    def report() -> JSONResponse:
        return JSONResponse({"rows": [1, 2]})

    @app.get("/page", response_class=HTMLResponse, tags=["docs"])
    def page() -> str:
        return "<b>hi</b>"

    @app.post("/accepted", status_code=202, tags=["docs"])
    def accepted() -> None:
        return None

    @app.get("/events", response_model=None, tags=["docs"])
    def events() -> StreamingResponse:
        return StreamingResponse(  # pragma: no cover - declined at scan time
            iter([b"data: x\n\n"]), media_type="text/event-stream"
        )

    @app.get("/items", tags=["docs"])
    def items() -> list[dict[str, int]]:
        return [{"id": 1}]

    return app
