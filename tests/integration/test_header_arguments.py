"""Required ``Header()`` / ``Cookie()`` parameters as GraphQL arguments
(issue #15): the caller supplies them, the invoker turns them into outbound
headers and cookies following FastAPI's own wire-name rules, optional ones
stay with the passthrough, and the SDL advertises them typed and required."""

from fastapi_mcp_neo.handler import RouterGraphQLHandler
from tests.support.apps import header_args_app

PAY_DOC = (
    "mutation { hdr { pay(idempotency_key: \"k-1\", retries: 3) "
    "{ idempotency_key retries authorization } } }"
)
REGION_DOC = (
    "query($r: Region!) { hdr { region(X_Region: $r, raw_name: \"kept\") "
    "{ region raw_name } } }"
)
PREFS_DOC = "query { hdr { prefs(sid: \"abc\", theme: \"dark mode;vip\") { sid theme } } }"


class TestExecute:
    async def test_headers_reach_the_route_typed(self, make_handler):
        handler = make_handler(header_args_app())
        result = await handler.execute(PAY_DOC, headers={"authorization": "Bearer t"})
        assert result["data"]["hdr"]["pay"] == {
            "idempotency_key": "k-1",
            "retries": 3,
            "authorization": "Bearer t",  # the OPTIONAL header still rides passthrough
        }

    async def test_alias_enum_and_underscore_preserving_headers(self, make_handler):
        handler = make_handler(header_args_app())
        region = next(
            p.annotation for r in handler.routes for p in r.header_params if p.name == "X-Region"
        )
        result = await handler.execute(REGION_DOC, variables={"r": region.us})
        assert result["data"]["hdr"]["region"] == {"region": "us", "raw_name": "kept"}

    async def test_cookies_reach_the_route(self, make_handler):
        handler = make_handler(header_args_app())
        result = await handler.execute(PREFS_DOC)
        assert result["data"]["hdr"]["prefs"] == {"sid": "abc", "theme": "dark mode;vip"}

    async def test_missing_required_argument_is_rejected_before_execution(self, make_handler):
        handler = make_handler(header_args_app())
        result = await handler.execute("mutation { hdr { pay(retries: 1) { retries } } }")
        assert "data" not in result
        assert "HdrMutation.pay(idempotency_key:)" in result["errors"][0]["message"]

    def test_sdl_advertises_the_arguments_typed_and_required(self):
        from graphql import print_schema

        sdl = print_schema(RouterGraphQLHandler(header_args_app()).schema)
        pay = next(line for line in sdl.splitlines() if "pay(" in line)
        assert "idempotency_key: String!" in pay and "retries: Int!" in pay
        region = next(line for line in sdl.splitlines() if "region(" in line)
        assert "X_Region: Region!" in region and "raw_name: String!" in region
        assert "enum Region" in sdl

    def test_default_passthrough_skips_the_colliding_route_only(self):
        handler = RouterGraphQLHandler(header_args_app())
        assert {r.path for r in handler.routes} == {"/pay", "/region", "/prefs"}
        assert [s.path for s in handler.readiness().skips] == ["/locked"]
        assert "remove it from passthrough_headers" in handler.readiness().skips[0].reason

    def test_whitelist_dropped_the_colliding_route_bridges(self):
        handler = RouterGraphQLHandler(header_args_app(), passthrough_headers=[])
        assert "/locked" in {r.path for r in handler.routes}
        assert handler.readiness().skips == ()


async def test_arguments_live_on_the_field_for_every_mode(make_handler):
    """The argument is the field's: tools mode derives its signature from
    the same GraphQL args (its own e2e drives the call), graphql from the
    document — one source either way."""
    handler = make_handler(header_args_app())
    from fastapi_mcp_neo.recursive_expand import unwrap

    field = unwrap(handler.schema.mutation_type.fields["hdr"].type).fields["pay"]
    assert set(field.args) == {"idempotency_key", "retries"}
    assert str(field.args["retries"].type) == "Int!"
