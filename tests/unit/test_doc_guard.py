"""``routes_touched``: which routes may a GraphQL document execute?

This is the selective-auth gate for ``graphql`` / ``progressive`` modes: the
schema's leaf fields ARE the routes, so "is this call protected?" reduces to
"does the document select any protected route's leaf?" — a schema-aware walk
(``TypeInfo``), never string matching, so aliases and fragments cannot
disguise a field.
"""

from fastapi import Depends, FastAPI
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from fastapi_mcp_neo.handler import RouterGraphQLHandler
from fastapi_mcp_neo.mcp.doc_guard import leaf_index, routes_touched
from tests.support.apps import mixed_auth_app
from tests.support.models import NoteIn, NoteOut, UserOut

PUBLIC = "{ iam { list_users } }"
PROTECTED = "{ iam { whoami { user } } }"


def _guarded(app: FastAPI) -> tuple[RouterGraphQLHandler, dict]:
    handler = RouterGraphQLHandler(app)
    return handler, leaf_index(handler.schema, handler.routes)


def _names(routes) -> set[str]:
    return {r.field_name for r in routes}


class TestLeafIndex:
    def test_every_route_leaf_is_indexed_by_owner_type_and_name(self):
        handler, index = _guarded(mixed_auth_app())
        assert set(index) == {("IamQuery", "list_users"), ("IamQuery", "whoami")}
        assert {r.path for r in index.values()} == {"/users", "/whoami"}


class TestRoutesTouched:
    def test_public_only_document(self):
        handler, index = _guarded(mixed_auth_app())
        assert _names(routes_touched(handler.schema, index, PUBLIC)) == {"list_users"}

    def test_direct_field(self):
        handler, index = _guarded(mixed_auth_app())
        assert _names(routes_touched(handler.schema, index, PROTECTED)) == {"whoami"}

    def test_alias_cannot_disguise_a_field(self):
        handler, index = _guarded(mixed_auth_app())
        doc = "{ iam { me: whoami { user } } }"
        assert _names(routes_touched(handler.schema, index, doc)) == {"whoami"}

    def test_fragments_and_conditional_directives_are_followed(self):
        """Fragment spreads, inline fragments and ``@include``/``@skip`` with
        variables are all traversed — a runtime-conditional protected field
        counts as "may execute" (fail closed)."""
        handler, index = _guarded(mixed_auth_app())
        doc = """
          query ($x: Boolean = true) {
            iam { ... on IamQuery { ...Frag } list_users @include(if: $x) }
          }
          fragment Frag on IamQuery { whoami @skip(if: $x) { user } }
        """
        assert _names(routes_touched(handler.schema, index, doc)) == {"list_users", "whoami"}

    def test_introspection_touches_no_route(self):
        handler, index = _guarded(mixed_auth_app())
        assert routes_touched(handler.schema, index, "{ __schema { types { name } } }") == []

    def test_group_fields_alone_touch_nothing(self):
        handler, index = _guarded(mixed_auth_app())
        assert routes_touched(handler.schema, index, "{ iam }") == []

    def test_mutation_document(self):
        bearer = HTTPBearer()

        def user(creds: HTTPAuthorizationCredentials = Depends(bearer)) -> str:
            return creds.credentials

        app = FastAPI()

        @app.post("/notes", response_model=NoteOut, tags=["iam"])
        async def create_note(payload: NoteIn, author: str = Depends(user)) -> NoteOut:
            return NoteOut(author=author, text=payload.text)

        @app.get("/users", response_model=list[UserOut], tags=["iam"])
        async def list_users() -> list[UserOut]:
            return []

        handler, index = _guarded(app)
        doc = 'mutation { iam { create_note(payload: {text: "t"}) { text } } }'
        assert _names(routes_touched(handler.schema, index, doc)) == {"create_note"}

    def test_unparseable_document_touches_nothing(self):
        """A syntax error yields no hits: the tool reports the validation
        error itself, and nothing can have executed."""
        handler, index = _guarded(mixed_auth_app())
        assert routes_touched(handler.schema, index, "{ iam { whoami ") == []

    def test_unknown_field_touches_nothing(self):
        handler, index = _guarded(mixed_auth_app())
        assert routes_touched(handler.schema, index, "{ iam { nope } }") == []

    def test_empty_document(self):
        handler, index = _guarded(mixed_auth_app())
        assert routes_touched(handler.schema, index, "") == []
