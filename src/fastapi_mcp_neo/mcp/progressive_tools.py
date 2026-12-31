"""MCP progressive-disclosure tools for large apps.

Five layers over the tag-derived domain tree:

    list_domains -> list_queries(domain) / search_fields(domain, query)
                 -> get_query_schema(domain) -> graphql_query

Discovery is scoped per domain (a route's tags form its domain paths, the
``"a:b"`` separator adds depth); execution always runs against the FULL schema,
so agents may still combine fields across domains in one query.

``search_fields`` is the shortcut for wide domains: BM25 over field names
and descriptions lands on the right field in one call, skipping the
read-the-whole-fragment step when the agent already knows what it wants.

The schema itself mirrors the same hierarchy: fields live under their domain
groups (``{ shop { catalog { list_products } } }``), so the fragment an agent
reads matches the query it writes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from graphql import (
    GraphQLField,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    print_schema,
)

from fastapi_mcp_neo.domains import DomainRegistry
from fastapi_mcp_neo.mcp.errors import (
    GQLMCPErrors,
    create_error_response,
    create_success_response,
)
from fastapi_mcp_neo.mcp.tools import READ_ONLY, register_executor_tools
from fastapi_mcp_neo.recursive_expand import unwrap
from fastapi_mcp_neo.search import FieldDoc, FieldSearchIndex

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from fastapi_mcp_neo.handler import RouterGraphQLHandler


def _parse_domain(domain: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in domain.split(":") if part.strip())


def _field_brief(name: str, field: Any) -> dict[str, Any]:
    args = [
        {
            "name": arg_name,
            "type": str(arg.type),
            "description": arg.description,
        }
        for arg_name, arg in (field.args or {}).items()
    ]
    return {
        "name": name,
        "type": str(field.type),
        "description": field.description,
        **({"deprecated": True} if field.deprecation_reason is not None else {}),
        **({"args": args} if args else {}),
    }


def _domain_sdl(
    schema: GraphQLSchema, registry: DomainRegistry, path: tuple[str, ...]
) -> str | None:
    """SDL fragment for one domain subtree, addressed exactly as in queries.

    Re-wraps the main schema's group object for ``path`` up the ancestor
    chain, so the fragment shows the same route from the Query root
    (``Query { shop { catalog { ... } } }``) while graphql-core auto-collects
    only the reachable types.
    """
    queries, mutations = registry.subtree_fields(path)
    if not queries and not mutations:
        return None

    def wrap(root_type: GraphQLObjectType | None) -> GraphQLObjectType | None:
        if root_type is None:
            return None
        # Remember the real parent types and edge fields, then rebuild only
        # the ancestor chain. Keep descriptions and the actual type names
        # (group names may have been disambiguated in the full schema).
        ancestors: list[tuple[GraphQLObjectType, str, GraphQLField]] = []
        current = root_type
        for segment in path:
            field = current.fields.get(segment)
            if field is None:
                return None
            child = unwrap(field.type)
            if not isinstance(child, GraphQLObjectType):  # pragma: no cover - group invariant
                return None
            ancestors.append((current, segment, field))
            current = child
        for parent, segment, edge in reversed(ancestors):
            current = GraphQLObjectType(
                name=parent.name,
                fields={
                    segment: GraphQLField(GraphQLNonNull(current), description=edge.description)
                },
            )
        return current

    # A domain may have only writes even when the full schema has a Query
    # root. The SDL is a discovery fragment, not a standalone executable schema.
    return print_schema(
        GraphQLSchema(
            query=wrap(schema.query_type) if queries else None,
            mutation=wrap(schema.mutation_type) if mutations else None,
        )
    )


def register_progressive_tools(
    mcp: FastMCP,
    handler: RouterGraphQLHandler,
    registry: DomainRegistry,
    *,
    allow_mutation: bool,
    errors_as_tool_error: bool = False,
) -> None:
    """Register the 4-layer progressive disclosure toolset on a FastMCP."""

    schema = handler.schema

    def _resolve(domain: str) -> tuple[str, ...] | None:
        path = _parse_domain(domain)
        if registry.node(path) is None:
            return None
        return path

    @mcp.tool(annotations=READ_ONLY)
    def list_domains() -> dict[str, Any]:
        """List the API's top-level domains with operation counts.

        Domains may have nested groups. Use ``get_query_schema(domain)`` to
        see the fields and full GraphQL layout of a top-level domain.

        Returns:
            dict with success/data: list of
            {name, path, queries, mutations, subdomains?} plus a hint.
        """
        summary = registry.summary()
        return create_success_response(
            {"domains": summary},
            hint="Call list_queries(domain) with one of these domain paths.",
        )

    index = handler.query_fields
    mutation_index_all = handler.mutation_fields
    # The schema is immutable after build, so each domain's SDL fragment and
    # search index are computed once and reused — agents re-explore the same
    # domain often.
    sdl_cache: dict[tuple[str, ...], str] = {}
    search_index_cache: dict[tuple[str, ...], FieldSearchIndex] = {}

    def _domain_docs(path: tuple[str, ...]) -> list[FieldDoc]:
        """FieldDocs for a domain subtree: queries plus (if present) mutations."""
        queries, mutations = registry.subtree_fields(path)
        docs: list[FieldDoc] = []
        for owner, name in sorted(queries):
            f = index.get((owner, name))
            if f is not None:
                docs.append(FieldDoc(**_field_brief(name, f), operation="query"))
        for owner, name in sorted(mutations):
            f = mutation_index_all.get((owner, name))
            if f is not None:
                docs.append(FieldDoc(**_field_brief(name, f), operation="mutation"))
        return docs

    @mcp.tool(annotations=READ_ONLY)
    def search_fields(domain: str, query: str, top_k: int = 5) -> dict[str, Any]:
        """BM25-search the fields of one domain by name and description.

        Use this instead of reading get_query_schema when the domain is wide
        and you already know what you are looking for. Field names come from
        the API's endpoint function names, so developer vocabulary works
        well (e.g. "invoice late fee", "shipment tracking").

        Args:
            domain: Domain path from list_domains, e.g. ``"billing"``.
            query: Free-text query; matched against field name, description
                and argument names.
            top_k: Max results (1-20, default 5).

        Returns:
            dict with success/data: ranked {name, type, description, args?,
            score, operation} results plus a hint.
        """
        path = _resolve(domain)
        if path is None:
            return _unknown_domain(domain, registry)
        idx = search_index_cache.get(path)
        if idx is None:
            docs = _domain_docs(path)
            if not docs:
                return create_error_response(
                    f"Domain '{domain}' has no GraphQL operations.",
                    GQLMCPErrors.DOMAIN_NOT_FOUND,
                    hint="Pick a domain from list_domains that carries operations.",
                )
            idx = FieldSearchIndex(docs)
            search_index_cache[path] = idx
        results = idx.search(query, top_k=min(max(top_k, 1), 20))
        payload = {
            "domain": domain,
            "results": [
                {**{k: v for k, v in doc.__dict__.items()},
                 "score": round(score, 2)}
                for doc, score in results
            ],
            "total_fields": len(idx._docs),  # noqa: SLF001 — same module family
        }
        if not results:
            return create_success_response(
                payload,
                hint="No field matched. Try different terms, or call "
                "list_queries(domain) to browse all fields.",
            )
        return create_success_response(
            payload,
            hint="Call get_query_schema(domain) for full type context, or go "
            "straight to graphql_query (execution covers the full schema).",
        )

    @mcp.tool(annotations=READ_ONLY)
    def list_queries(domain: str) -> dict[str, Any]:
        """List the read (Query) operations of one domain.

        Args:
            domain: Domain path from list_domains, e.g. ``"billing:invoice"``.
                Covers the whole subtree (``"billing"`` includes its
                subdomains).

        Returns:
            dict with success/data: list of {name, type, args?, description?}
            for each Query field, plus a hint towards get_query_schema.
        """
        path = _resolve(domain)
        if path is None:
            return _unknown_domain(domain, registry)
        names, _ = registry.subtree_fields(path)
        fields = [
            _field_brief(name, index[(owner, name)])
            for owner, name in sorted(names)
            if (owner, name) in index
        ]
        return create_success_response(
            {"domain": domain, "queries": fields},
            hint="Call get_query_schema(domain) for the full SDL fragment of "
            "these operations, then graphql_query to execute.",
        )

    if allow_mutation:

        mutation_index = handler.mutation_fields

        @mcp.tool(annotations=READ_ONLY)
        def list_mutations(domain: str) -> dict[str, Any]:
            """List the write (Mutation) operations of one domain.

            Args:
                domain: Domain path from list_domains, e.g. ``"billing"``.

            Returns:
                dict with success/data: list of {name, type, args?,
                description?} for each Mutation field.
            """
            path = _resolve(domain)
            if path is None:
                return _unknown_domain(domain, registry)
            _, names = registry.subtree_fields(path)
            fields = [
                _field_brief(name, mutation_index[(owner, name)])
                for owner, name in sorted(names)
                if (owner, name) in mutation_index
            ]
            return create_success_response({"domain": domain, "mutations": fields})

    @mcp.tool(annotations=READ_ONLY)
    def get_query_schema(domain: str) -> dict[str, Any]:
        """Get the SDL fragment for one domain: its operations and reachable types.

        Args:
            domain: Domain path from list_domains, e.g. ``"billing:invoice"``.

        The fragment contains the domain's Query and/or Mutation fields
        and every type they reach — nothing else. Execution is
        NOT restricted to the domain: graphql_query runs against the full
        schema, so fields from different domains may be combined.

        Returns:
            dict with success/data: {"sdl": "<SDL fragment>"} and a hint.
        """
        path = _resolve(domain)
        if path is None:
            return _unknown_domain(domain, registry)
        sdl = sdl_cache.get(path)
        if sdl is None:
            sdl = _domain_sdl(schema, registry, path)
            if sdl is None:
                return create_error_response(
                    f"Domain '{domain}' has no GraphQL operations.",
                    GQLMCPErrors.DOMAIN_NOT_FOUND,
                    hint="Pick a domain from list_domains that carries operations.",
                )
            sdl_cache[path] = sdl
        return create_success_response(
            {"sdl": sdl},
            hint="Write a GraphQL query against this fragment and run it with "
            "graphql_query (other domains' fields may be combined too).",
        )

    register_executor_tools(
        mcp,
        handler,
        allow_mutation=allow_mutation,
        errors_as_tool_error=errors_as_tool_error,
    )


def _unknown_domain(domain: str, registry: DomainRegistry) -> dict[str, Any]:
    available = [
        ":".join(str(part) for part in cast("list[str]", s["path"]))
        for s in registry.summary()
    ]
    return create_error_response(
        f"Unknown domain '{domain}'.",
        GQLMCPErrors.DOMAIN_NOT_FOUND,
        hint=f"Available top-level domains: {', '.join(available)}. "
        f"Use list_domains to browse the full tree.",
    )
