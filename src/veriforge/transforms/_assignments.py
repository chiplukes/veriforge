"""Assignment and lvalue helpers for model transforms."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from lark import Token, Tree

from ..model.assignments import ContinuousAssign
from ..model.expressions import (
    BitSelect,
    Concatenation,
    Expression,
    Identifier,
    Literal,
    Range,
    RangeSelect,
    TimeLiteral,
)
from ._tree_utils import _loc_from_tree

BuildConstantExpressionFn = Callable[[Tree, str | None], Expression]
BuildExpressionFn = Callable[[Tree, str | None], Expression]
BuildHierarchicalIdentifierFn = Callable[[Tree, str | None], Identifier]
BuildRangeFn = Callable[[Tree, str | None], Range | None]
BuildRangeSelectFn = Callable[[Expression, Tree, str | None], Expression]
TokenToExpressionFn = Callable[[Token, str | None], Expression]


@dataclass(frozen=True)
class _LvalueCallbacks:
    build_constant_expression: BuildConstantExpressionFn
    build_expression: BuildExpressionFn
    build_hierarchical_identifier: BuildHierarchicalIdentifierFn
    build_range: BuildRangeFn
    build_range_select: BuildRangeSelectFn
    token_to_expression: TokenToExpressionFn


def _extract_continuous_assign(
    tree: Tree,
    source_file: str | None,
    callbacks: _LvalueCallbacks,
) -> list[ContinuousAssign]:
    """Extract ContinuousAssign objects from a continuous_assign subtree."""
    assigns: list[ContinuousAssign] = []
    delay3 = next((c for c in tree.children if isinstance(c, Tree) and c.data == "delay3"), None)
    strength = drive_strength_keywords(tree)

    for child in tree.iter_subtrees():
        if child.data == "net_assignment":
            ca = _extract_net_assignment(child, source_file, callbacks)
            if ca:
                if delay3 is not None:
                    # (It was dropped: `assign #(200) y = a;` changed y at once.)
                    ca.delay = _extract_delay3(delay3, source_file, callbacks.build_expression)
                ca.strength = strength
                assigns.append(ca)

    return assigns


def drive_strength_keywords(tree: Tree) -> list[str] | None:
    """The lowercase keywords of *tree*'s ``drive_strength`` child
    (``(pull0, pull1)``), or None."""
    child = next((c for c in tree.children if isinstance(c, Tree) and c.data == "drive_strength"), None)
    if child is None:
        return None
    return [str(t).lower() for t in child.scan_values(lambda v: isinstance(v, Token))] or None


def _extract_delay3(tree: Tree, source_file: str | None, build_expression: BuildExpressionFn) -> list[Expression]:
    """The one to three values of a ``delay3`` (``#5``, ``#d``, ``#(r, f, t)``;
    a ``min:typ:max`` value is its typical one, `_mintypmax_typical`)."""
    out: list[Expression] = []
    for child in tree.children:
        if not isinstance(child, Tree):
            continue
        if child.data == "mintypmax_expression":
            out.append(build_expression(child, source_file))
        elif child.data == "delay_value":
            token = next((c for c in child.children if isinstance(c, Token)), None)
            if token is None:
                continue
            text = str(token)
            loc = _loc_from_tree(child, source_file)
            digits = text.replace("_", "")
            if token.type == "TIME_LITERAL":
                out.append(TimeLiteral(text, loc=loc))
            elif token.type == "DELAY_NUMBER":
                value: int | float = int(digits) if digits.isdigit() else float(digits)
                out.append(Literal(value=value, original_text=text, loc=loc))
            else:
                out.append(Identifier(text, loc=loc))
    return out


def _extract_net_assignment(
    tree: Tree,
    source_file: str | None,
    callbacks: _LvalueCallbacks,
) -> ContinuousAssign | None:
    """Extract a single ContinuousAssign from net_assignment."""
    lhs: Expression | None = None
    rhs: Expression | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "net_lvalue":
                lhs = _build_net_lvalue(child, source_file, callbacks)
            elif child.data == "expression":
                rhs = callbacks.build_expression(child, source_file)

    if lhs is not None and rhs is not None:
        loc = _loc_from_tree(tree, source_file)
        return ContinuousAssign(lhs=lhs, rhs=rhs, loc=loc)
    return None


def _build_net_lvalue(tree: Tree, source_file: str | None, callbacks: _LvalueCallbacks) -> Expression:
    """Build an Expression from a net_lvalue subtree."""
    stream = [child for child in tree.children if isinstance(child, Tree) and child.data == "streaming_concatenation"]
    if stream:
        # A streaming-concatenation target (`{<<8{a, b}} = s`; `{>>{a, b}}`
        # is a `Concatenation` with `from_streaming`), lowered by
        # `sim/sv_functions.py:lower_streaming_targets`.
        return callbacks.build_expression(stream[0], source_file)
    net_lvalue_children = [child for child in tree.children if isinstance(child, Tree) and child.data == "net_lvalue"]
    if net_lvalue_children:
        parts = [_build_net_lvalue(child, source_file, callbacks) for child in net_lvalue_children]
        loc = _loc_from_tree(tree, source_file)
        return Concatenation(parts=parts, loc=loc)

    ident: Expression | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "hierarchical_net_identifier":
                ident = callbacks.build_hierarchical_identifier(child, source_file)
            elif child.data == "constant_expression":
                if ident is None:
                    ident = Identifier("?")
                idx = callbacks.build_constant_expression(child, source_file)
                loc = _loc_from_tree(child, source_file)
                ident = BitSelect(target=ident, index=idx, loc=loc)
            elif child.data == "constant_range_expression":
                if ident is None:
                    ident = Identifier("?")
                return callbacks.build_range_select(ident, child, source_file)
            elif ident is None:
                return callbacks.build_expression(child, source_file)
        elif isinstance(child, Token) and "IDENTIFIER" in str(child.type) and ident is None:
            ident = callbacks.token_to_expression(child, source_file)

    if ident is None:
        return Identifier("?")

    return ident


def _build_variable_lvalue(tree: Tree, source_file: str | None, callbacks: _LvalueCallbacks) -> Expression:
    """Build an Expression from a variable_lvalue subtree."""
    stream = [child for child in tree.children if isinstance(child, Tree) and child.data == "streaming_concatenation"]
    if stream:
        # A streaming-concatenation target (`{<<8{a, b}} = s`; `{>>{a, b}}`
        # is a `Concatenation` with `from_streaming`), lowered by
        # `sim/sv_functions.py:lower_streaming_targets`.
        return callbacks.build_expression(stream[0], source_file)
    lvalue_children = [child for child in tree.children if isinstance(child, Tree) and child.data == "variable_lvalue"]
    if lvalue_children:
        parts = [_build_variable_lvalue(child, source_file, callbacks) for child in lvalue_children]
        loc = _loc_from_tree(tree, source_file)
        return Concatenation(parts=parts, loc=loc)

    base_expr: Expression | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "hierarchical_variable_identifier":
                base_expr = _build_hierarchical_variable_identifier(child, source_file, callbacks)
            elif child.data == "expression":
                if base_expr is None:
                    base_expr = Identifier("?")
                idx = callbacks.build_expression(child, source_file)
                loc = _loc_from_tree(child, source_file)
                base_expr = BitSelect(target=base_expr, index=idx, loc=loc)
            elif child.data == "range_expression":
                if base_expr is None:
                    base_expr = Identifier("?")
                return _apply_range_or_select(base_expr, child, source_file, callbacks)

    if base_expr is None:
        base_expr = Identifier("?")

    return base_expr


def _build_hierarchical_variable_identifier(
    tree: Tree,
    source_file: str | None,
    callbacks: _LvalueCallbacks,
) -> Identifier:
    """Build Identifier from hierarchical_variable_identifier."""
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "hierarchical_identifier":
            return callbacks.build_hierarchical_identifier(child, source_file)
        if isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            loc = _loc_from_tree(tree, source_file)
            return Identifier(name=str(child), loc=loc)
    return Identifier("?")


def _apply_range_or_select(
    base: Expression,
    range_tree: Tree,
    source_file: str | None,
    callbacks: _LvalueCallbacks,
) -> Expression:
    """Apply a range_expression or expression to a base to create BitSelect or RangeSelect."""
    loc = _loc_from_tree(range_tree, source_file)

    if range_tree.data == "range_expression":
        for child in range_tree.children:
            if isinstance(child, Tree):
                if child.data == "expression":
                    index = callbacks.build_expression(child, source_file)
                    return BitSelect(target=base, index=index, loc=loc)
                if child.data == "range":
                    range_value = callbacks.build_range(child, source_file)
                    if range_value:
                        return RangeSelect(target=base, msb=range_value.msb, lsb=range_value.lsb, loc=loc)
                return callbacks.build_range_select(base, range_tree, source_file)
    elif range_tree.data == "expression":
        index = callbacks.build_expression(range_tree, source_file)
        return BitSelect(target=base, index=index, loc=loc)

    return base
