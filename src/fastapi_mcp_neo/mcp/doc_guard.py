"""Which routes may a GraphQL document execute?

The selective-auth gate for ``graphql`` / ``progressive`` modes. The schema's
leaf fields ARE the routes (``schema_builder`` puts one field per route under
its domain groups), so "is this call protected?" reduces to "does the document
select any protected route's leaf?". The walk is schema-aware — graphql-core's
``TypeInfo`` resolves every field against its enclosing type — so aliases and
fragments cannot disguise a field, and string matching is never involved.

Granularity is the DOCUMENT, not the field: a document that touches one
protected route challenges as a whole (no partial execution), which keeps the
rule simple and leaves no alias/fragment bypass surface.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from graphql import FieldNode, GraphQLObjectType, GraphQLSyntaxError, TypeInfo, parse, visit
from graphql.language.visitor import Visitor

from fastapi_mcp_neo.recursive_expand import unwrap

if TYPE_CHECKING:
    from graphql import GraphQLSchema

    from fastapi_mcp_neo.scanner import RouteInfo

#: ``(object type name, field name) -> route`` for every route's leaf field.
LeafIndex = dict[tuple[str, str], "RouteInfo"]


def leaf_index(schema: GraphQLSchema, routes: Sequence[RouteInfo]) -> LeafIndex:
    """Index each route by the ``(type, field)`` its leaf occupies in ``schema``.

    A multi-domain route is indexed at every leaf it occupies (the schema
    puts one there per domain); the gate only ever asks membership."""
    index: LeafIndex = {}
    for route in routes:
        root = schema.mutation_type if route.is_mutation else schema.query_type
        if root is None:  # pragma: no cover - scanner gates mutations
            continue
        for domain in route.domains:
            node: Any = root
            for seg in domain:
                field = node.fields.get(seg) if isinstance(node, GraphQLObjectType) else None
                if field is None:  # pragma: no cover - scanner and schema agree
                    break
                node = unwrap(field.type)
            if isinstance(node, GraphQLObjectType) and route.field_name in node.fields:
                index[(node.name, route.field_name)] = route
    return index


def routes_touched(
    schema: GraphQLSchema, index: LeafIndex, document: str
) -> list[RouteInfo]:
    """Routes whose leaf fields ``document`` may select (unique by identity —
    ``RouteInfo`` wraps an ``APIRoute``, which is not hashable) — empty on a
    syntax error (the tool reports that itself; nothing can have executed).
    Fields the schema does not know resolve to no route, like introspection."""
    try:
        ast = parse(document)
    except GraphQLSyntaxError:
        return []
    info = TypeInfo(schema)
    hits: set[tuple[str, str]] = set()

    class _Leaves(Visitor):
        def enter(self, node: Any, *_: Any) -> None:
            if isinstance(node, FieldNode):
                # BEFORE entering: TypeInfo pushes the field's own type on
                # enter, so the enclosing type must be read first.
                owner = info.get_parent_type()
                info.enter(node)
                # get_field_def resolves the definition (alias ignored);
                # node.name is the real field name.
                if owner is not None and info.get_field_def() is not None:
                    hits.add((owner.name, node.name.value))
                return
            info.enter(node)

        def leave(self, node: Any, *_: Any) -> None:
            info.leave(node)

    visit(ast, _Leaves())
    seen: set[int] = set()
    touched: list[RouteInfo] = []
    for key in hits:
        route = index.get(key)
        if route is not None and id(route) not in seen:
            seen.add(id(route))
            touched.append(route)
    return touched
