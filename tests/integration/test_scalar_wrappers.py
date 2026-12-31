"""Issue #21 over the wire: pydantic's URL / constrained-datetime wrappers
ride JSON as String / DateTime both ways with FastAPI still validating, and
an application scalar registered through ``custom_scalars`` makes the whole
round trip — ``parse_value`` on the way in, back to the wire through the
scalar's ``serialize``, FastAPI validating the string, ``serialize`` on the
way out."""

from typing import Any

import pytest
from fastapi import FastAPI
from graphql import GraphQLScalarType
from pydantic import AwareDatetime, BaseModel, ConfigDict, HttpUrl
from pydantic_core import core_schema

from fastapi_mcp_neo.handler import RouterGraphQLHandler


class Link(BaseModel):
    site: HttpUrl
    seen_at: AwareDatetime


def wrappers_app() -> FastAPI:
    app = FastAPI()

    @app.get("/link", response_model=Link, tags=["w"])
    async def get_link() -> Link:
        return Link(site="https://example.com/x", seen_at="2026-01-02T03:04:05+00:00")

    @app.post("/links", response_model=Link, tags=["w"])
    async def make_link(link: Link) -> Link:
        return link

    return app


class TestPydanticWrappers:
    def test_sdl_types(self):
        from graphql import print_schema

        sdl = print_schema(RouterGraphQLHandler(wrappers_app()).schema)
        assert "site: String!" in sdl and "seen_at: DateTime!" in sdl

    async def test_output_is_strings(self, make_handler):
        handler = make_handler(wrappers_app())
        result = await handler.execute("{ w { get_link { site seen_at } } }")
        assert result["data"]["w"]["get_link"] == {
            "site": "https://example.com/x",
            "seen_at": "2026-01-02T03:04:05Z",  # FastAPI's own JSON form (pydantic: UTC -> Z)
        }

    async def test_fastapi_still_validates_the_input(self, make_handler):
        handler = make_handler(wrappers_app())
        good = await handler.execute(
            'mutation { w { make_link(link: {site: "https://ok.example", '
            'seen_at: "2026-01-02T03:04:05Z"}) { site } } }'
        )
        assert good["data"]["w"]["make_link"]["site"] == "https://ok.example/"
        bad = await handler.execute(
            "mutation { w { make_link(link: {site: \"not a url\", "
            'seen_at: "2026-01-02T03:04:05Z"}) { site } } }'
        )
        assert bad["data"]["w"]["make_link"] is None
        assert "-> 422" in bad["errors"][0]["message"] and "site" in bad["errors"][0]["message"]


# --- application scalar ----------------------------------------------------------------

class Money:
    def __init__(self, amount: str, currency: str) -> None:
        self.amount, self.currency = amount, currency

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Money) and (self.amount, self.currency) == (
            other.amount,
            other.currency,
        )

    @classmethod
    def __get_pydantic_core_schema__(cls, _src: Any, _handler: Any) -> Any:
        # pydantic must accept the type: "AMOUNT CUR" on the wire, Money inside
        return core_schema.no_info_plain_validator_function(
            cls._parse,
            serialization=core_schema.to_string_ser_schema(),
        )

    @staticmethod
    def _parse(value: Any) -> "Money":
        amount, currency = str(value).split(" ")
        return Money(amount, currency)

    def __str__(self) -> str:
        return f"{self.amount} {self.currency}"


MONEY = GraphQLScalarType(
    name="Money",
    description="Amount and currency as '<amount> <CUR>'",
    serialize=str,
    parse_value=lambda v: Money._parse(v),
)


class Receipt(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    total: Money


def money_app() -> FastAPI:
    app = FastAPI()
    seen: list[Money] = []

    @app.post("/pay", response_model=Receipt, tags=["m"])
    async def pay(total: Money, note: str = "") -> Receipt:
        seen.append(total)
        return Receipt(total=total)

    @app.get("/price", response_model=Receipt, tags=["m"])
    async def price(amount: Money) -> Receipt:
        return Receipt(total=amount)

    app.state.seen = seen
    return app


class TestCustomScalar:
    def test_sdl_declares_the_scalar(self):
        from graphql import print_schema

        handler = RouterGraphQLHandler(money_app(), custom_scalars={Money: MONEY})
        sdl = print_schema(handler.schema)
        assert "scalar Money" in sdl
        assert "total: Money!" in sdl

    def test_without_registration_the_field_degrades(self):
        from fastapi_mcp_neo import RouterScanner

        report = RouterScanner(money_app()).readiness()
        assert [d for d in report.degraded_fields if d[0] == "Receipt.total"]

    async def test_body_round_trip(self, make_handler):
        app = money_app()
        handler = make_handler(app, custom_scalars={Money: MONEY})
        result = await handler.execute(
            'mutation { m { pay(total: "100 USD", note: "n") { total } } }'
        )
        assert result["data"]["m"]["pay"]["total"] == "100 USD"
        assert app.state.seen == [Money("100", "USD")], "the route received a Money"

    async def test_query_param_round_trip(self, make_handler):
        """A custom scalar as a path/query argument takes the _render_param
        path: the parse_value object is rendered back to its wire string."""
        handler = make_handler(money_app(), custom_scalars={Money: MONEY})
        result = await handler.execute('{ m { price(amount: "7 EUR") { total } } }')
        assert result["data"]["m"]["price"]["total"] == "7 EUR"

    async def test_bad_input_fails_at_the_scalar_before_the_route(self, make_handler):
        """The scalar's parse_value is the first gate: a malformed value is a
        GraphQL coercion error naming the scalar, and the route never runs."""
        app = money_app()
        handler = make_handler(app, custom_scalars={Money: MONEY})
        result = await handler.execute('mutation { m { pay(total: "100") { total } } }')
        assert "data" not in result
        assert "Money" in result["errors"][0]["message"]
        assert app.state.seen == []


@pytest.mark.parametrize("factory", [wrappers_app, money_app])
def test_apps_build_clean(factory):
    handler = RouterGraphQLHandler(factory(), custom_scalars={Money: MONEY})
    assert handler.routes
