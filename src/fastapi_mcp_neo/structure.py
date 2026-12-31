"""Explicit MCP/GraphQL layout, independent of the app's tag hierarchy."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi_mcp_neo.config import GQLMCPConfigError

if TYPE_CHECKING:
    from fastapi_mcp_neo.scanner import RouteInfo

_GRAPHQL_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")


@dataclass(frozen=True)
class StructureLeaf:
    """A route field, optionally qualified by an exact original FastAPI tag."""

    field: str
    tag: str | None = None


@dataclass(frozen=True)
class StructureFolder:
    """A GraphQL grouping field with optional SDL description and child folders."""

    name: str
    description: str | None = None
    leaves: Sequence[str | StructureLeaf] = ()
    children: Sequence[StructureFolder] = ()


_Path = tuple[str, ...]


def _sequence(value: object, label: str) -> None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise GQLMCPConfigError(f"{label} must be a sequence")


class StructurePlan:
    """Validated folder definitions and exact route references, in declaration order."""

    def __init__(self, folders: Sequence[StructureFolder]) -> None:
        self.descriptions: dict[_Path, str | None] = {}
        self.references: list[tuple[_Path, StructureLeaf]] = []

        def visit(nodes: Sequence[StructureFolder], parent: _Path) -> None:
            _sequence(nodes, f"structure folders under {':'.join(parent) or '<root>'}")
            for node in nodes:
                if not isinstance(node, StructureFolder):
                    raise GQLMCPConfigError("structure folders must be StructureFolder instances")
                name = node.name
                if (
                    not isinstance(name, str)
                    or not _GRAPHQL_NAME.fullmatch(name)
                    or name.startswith("__")
                ):
                    raise GQLMCPConfigError(f"invalid GraphQL folder name in structure: {name!r}")
                path = (*parent, name)
                label = ":".join(path)
                if path in self.descriptions:
                    raise GQLMCPConfigError(f"duplicate structure folder {label!r}")
                if node.description is not None and not isinstance(node.description, str):
                    raise GQLMCPConfigError(
                        f"description for structure folder {label!r} must be a string"
                    )
                _sequence(node.leaves, f"leaves of structure folder {label!r}")
                _sequence(node.children, f"children of structure folder {label!r}")
                if not node.leaves and not node.children:
                    raise GQLMCPConfigError(f"structure folder {label!r} has no leaves or children")
                self.descriptions[path] = node.description
                for item in node.leaves:
                    leaf = StructureLeaf(item) if isinstance(item, str) else item
                    if (
                        not isinstance(leaf, StructureLeaf)
                        or not isinstance(leaf.field, str)
                        or not leaf.field
                        or (
                            leaf.tag is not None and (not isinstance(leaf.tag, str) or not leaf.tag)
                        )
                    ):
                        raise GQLMCPConfigError(
                            f"invalid leaf {item!r} in structure folder {label!r}"
                        )
                    self.references.append((path, leaf))
                visit(node.children, path)

        visit(folders, ())
        if not self.references:
            raise GQLMCPConfigError("structure must select at least one route")

    def resolve(self, candidates: Sequence[RouteInfo]) -> dict[int, set[_Path]]:
        by_name: dict[str, list[int]] = defaultdict(list)
        for i, route in enumerate(candidates):
            by_name[route.field_name].append(i)
        selected: dict[int, set[_Path]] = {}
        for path, leaf in self.references:
            matches = [
                i for i in by_name[leaf.field] if leaf.tag is None or leaf.tag in candidates[i].tags
            ]
            label = f"structure folder {':'.join(path)!r}, leaf {leaf.field!r}"
            if leaf.tag is not None:
                label += f" with tag {leaf.tag!r}"
            if not matches:
                raise GQLMCPConfigError(f"{label}: no matching FastAPI route")
            if len(matches) > 1:
                details = "; ".join(
                    f"{r.method} {r.path} (tags={r.tags!r})"
                    for r in (candidates[i] for i in matches)
                )
                raise GQLMCPConfigError(
                    f"{label}: ambiguous route: {details}. Specify a unique tag or rename a route."
                )
            folders = selected.setdefault(matches[0], set())
            if path in folders:
                raise GQLMCPConfigError(f"{label}: route is listed twice in the same folder")
            folders.add(path)
        return selected
