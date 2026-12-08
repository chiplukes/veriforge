"""Assertion items (IEEE 1800-2017 16) from parse trees: the opaque ones.

Concurrent assertions, property and sequence declarations and ``default
disable iff`` become :class:`AssertionItem`/:class:`ProceduralAssertion`
holding their source text, which the parser attached to the node as an
``ASSERTION_SOURCE`` token (``verilog_parser.attach_assertion_source``).
Immediate assertions are statements (``_statements``).
"""

from __future__ import annotations

from lark import Token, Tree

from ..model.assertions import AssertionItem, ProceduralAssertion
from ._tree_utils import _loc_from_tree

# (The token type of verilog_parser.ASSERTION_SOURCE; transforms do not import the parser.)
ASSERTION_SOURCE = "ASSERTION_SOURCE"

ASSERTION_ITEM_NODES = frozenset({"concurrent_assertion_item", "assertion_item_declaration", "default_disable_iff"})


def _source(node: Tree) -> str:
    for child in reversed(node.children):
        if isinstance(child, Token) and child.type == ASSERTION_SOURCE:
            return str(child)
    return ""


def _label(node: Tree) -> str | None:
    return next(
        (str(c) for c in node.children if isinstance(c, Token) and c.type == "BLOCK_IDENTIFIER"),
        None,
    )


def _reads(node: Tree) -> frozenset[str]:
    """The identifiers *node* names (signals, and properties and sequences it uses)."""
    return frozenset(
        str(tok)
        for tok in node.scan_values(lambda v: isinstance(v, Token))
        if tok.type in ("IDENTIFIER", "FUNCTION_NAME_IDENTIFIER", "ESCAPED_IDENTIFIER")
    )


def _statement_kind(statement: Tree) -> str:
    """``assert property``, ``cover sequence``, ... of a concurrent_assertion_statement."""
    words = [str(c) for c in statement.children if isinstance(c, Token) and c.type.startswith("KW_")]
    return " ".join(words[:2])


def _child(node: Tree, data: str) -> Tree | None:
    return next((c for c in node.children if isinstance(c, Tree) and c.data == data), None)


def extract_assertion_item(node: Tree, source_file: str | None) -> AssertionItem:
    """An AssertionItem from a concurrent_assertion_item, assertion_item_declaration
    or default_disable_iff node."""
    loc = _loc_from_tree(node, source_file)
    if node.data == "concurrent_assertion_item":
        statement = _child(node, "concurrent_assertion_statement")
        kind = _statement_kind(statement) if statement is not None else "assert property"
        return AssertionItem(kind, _source(node), name=_label(node), reads=_reads(node), loc=loc)
    if node.data == "assertion_item_declaration":
        decl = next(c for c in node.children if isinstance(c, Tree))
        kind = "property" if decl.data == "property_declaration" else "sequence"
        name = next((str(c) for c in decl.children if isinstance(c, Token) and c.type == "IDENTIFIER"), None)
        return AssertionItem(kind, _source(node), name=name, reads=_reads(node) - {name or ""}, loc=loc)
    return AssertionItem("default disable iff", _source(node), reads=_reads(node), loc=loc)


def extract_procedural_assertion(node: Tree, source_file: str | None) -> ProceduralAssertion | None:
    """A ProceduralAssertion from a procedural_assertion_statement holding a
    concurrent assertion (None for an immediate one)."""
    statement = _child(node, "concurrent_assertion_statement")
    if statement is None:
        return None
    return ProceduralAssertion(
        _statement_kind(statement),
        _source(node),
        name=_label(node),
        reads=_reads(node),
        loc=_loc_from_tree(node, source_file),
    )
