"""``_full_selection`` and ``_selection_budget``: the default ``fields``
selection's shape rules, on a hand-built schema (no FastAPI, no fastmcp).

Two invariants carry issue #18:
- a NON-recursive object cut by the depth cap makes the whole selection
  ``complete=False`` so the tool refuses the call instead of returning a
  partial payload;
- a recursive repeat is not a cut: it expands one level of scalar subfields
  (the route then returns the whole subtree — the shape repeats).
"""

from graphql import GraphQLField, GraphQLInt, GraphQLList, GraphQLObjectType, GraphQLString

from fastapi_mcp_neo.mcp.route_tools import _full_selection, _selection_budget


def _type(name: str, fields: dict) -> GraphQLObjectType:
    return GraphQLObjectType(name, lambda fs=fields: {k: GraphQLField(v) for k, v in fs.items()})


def _chain(levels: int) -> GraphQLObjectType:
    """LevelN { v: Int, next: Level(N-1) } … Level1 { v: Int }."""
    node = _type("Level1", {"v": GraphQLInt})
    for n in range(2, levels + 1):
        node = _type(f"Level{n}", {"v": GraphQLInt, "next": node})
    return node


class TestFullSelection:
    def test_scalars_only(self):
        leaf = _type("Leaf", {"v": GraphQLInt, "s": GraphQLString})
        assert _full_selection(leaf, max_depth=3) == ("{ v s }", True)

    def test_depth_cap_reports_incompleteness_up_the_chain(self):
        l3 = _chain(3)
        # budget 2: L3 (depth 0) and L2 (depth 1) expand; L1 (depth 2) is cut
        sel, complete = _full_selection(l3, max_depth=2)
        assert sel == "{ v next { v } }"  # L1 omitted from the shape…
        assert complete is False  # …but the caller learns it was a cut
        # budget 3: everything fits
        assert _full_selection(l3, max_depth=3) == ("{ v next { v next { v } } }", True)
        # budget 1: L2 is cut; L3 keeps its scalar — still incomplete
        assert _full_selection(l3, max_depth=1) == ("{ v }", False)
        # budget 0: nothing fits — empty AND incomplete (never a bare "{  }")
        assert _full_selection(l3, max_depth=0) == ("", False)

    def test_incompleteness_propagates_through_a_non_empty_child(self):
        """The cut level's parent still has a shape (`next { v }`): the flag
        must ride up alongside it, or the tool would return that partial
        shape believing it complete."""
        sel, complete = _full_selection(_chain(5), max_depth=3)
        assert sel == "{ v next { v next { v } } }"
        assert complete is False

    def test_list_wrappers_do_not_count_as_depth(self):
        item = _type("Item", {"v": GraphQLInt})
        # the item sits one level below the holder however many lists wrap it
        nested = _type("Holder", {"items": GraphQLList(GraphQLList(item))})
        assert _full_selection(nested, max_depth=2) == ("{ items { v } }", True)
        # …and is cut at the cap like any other level
        assert _full_selection(nested, max_depth=1) == ("", False)

    def test_recursive_repeat_expands_scalar_subfields_one_level(self):
        node = GraphQLObjectType(
            "Node",
            lambda: {
                "id": GraphQLInt,
                "name": GraphQLString,
                "children": GraphQLList(node),
            },
        )
        sel, complete = _full_selection(node, max_depth=5)
        # `children { id name }` is the whole-subtree shape; never a cut
        assert (sel, complete) == ("{ id name children { id name } }", True)
        # it terminates regardless of budget: a recursive type is not deep
        assert _full_selection(node, max_depth=1) == ("{ id name children { id name } }", True)

    def test_recursive_repeat_without_a_scalar_leaf_is_omitted(self):
        b = GraphQLObjectType("B", {})
        a = GraphQLObjectType("A", {"b": GraphQLField(b)})
        b.fields["a"] = GraphQLField(a)
        # a pure object cycle: nothing legal to select at any depth; omitted
        # (explicit `fields` could not select it either — not a cut)
        assert _full_selection(a, max_depth=5) == ("", True)

    def test_non_object_types_have_no_selection(self):
        assert _full_selection(GraphQLInt, max_depth=3) == ("", True)


class TestSelectionBudget:
    def test_explicit_value_wins(self):
        class H:
            max_depth = 10

        assert _selection_budget(H(), ("a", "b"), 4) == 4

    def test_derived_from_max_depth_and_domain_depth(self):
        class H:
            max_depth = 10

        # document { domain… { field { L1 { … } } } }: root = 1, then the
        # domain levels, then the field's own level
        assert _selection_budget(H(), (), None) == 9
        assert _selection_budget(H(), ("shop",), None) == 8
        assert _selection_budget(H(), ("shop", "catalog"), None) == 7

    def test_never_below_one(self):
        class H:
            max_depth = 2

        assert _selection_budget(H(), ("a", "b", "c"), None) == 1

    def test_fallback_without_a_depth_guard(self):
        class H:
            max_depth = None

        assert _selection_budget(H(), ("a",), None) == 10
