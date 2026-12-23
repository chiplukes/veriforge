"""Where a z value survives: data movement (IEEE 1364-2005 5.1, Icarus).

An operator with an x/z operand gives x, so z reaches a variable only
through *data movement*: a copy, a select, a concatenation or replication,
a shift, a ``?:`` with a known condition (with an x/z one, every bit the
branches don't agree on as 0 or 1 is x, a z in both included: IEEE
1800-2017 Table 11-20, where Icarus keeps z),
``$signed``/``$unsigned`` and a width cast. Every engine stores z as
``mask=1, val=1`` (`sim.value.Value`).

The reference and vm engines get this for free (`Value`'s operators clear
val under the mask). The compiled engine's operator code leaves junk val
bits under the mask, so it keeps raw bits only for the signals
`z_capable_signals` finds (and reads every other value with val cleared
under its mask), wrapping each operator result inside a data-movement
expression in `Z_TO_X_CALL` (`isolate_operators`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    PartSelect,
    RangeSelect,
    Replication,
    TernaryOp,
    WidthCast,
)

Z_TO_X_CALL = "$__z2x"
"""An internal call: its argument with every z bit (and any junk val bit
under the mask) x."""

_SHIFTS = frozenset(("<<", ">>", "<<<", ">>>"))
_TRANSPARENT_CALLS = frozenset(("$signed", "$unsigned"))


def data_operands(expr: Expression) -> list[Expression] | None:
    """The operands whose bits *expr* moves into its result, or None when it
    isn't data movement (an operator: its result is x where an operand is
    x/z). A leaf (identifier, literal) has none."""
    if isinstance(expr, (Identifier, Literal)):
        return []
    if isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        return [expr.target]
    if isinstance(expr, Concatenation):
        return list(expr.parts)
    if isinstance(expr, Replication):
        return [expr.value]
    if isinstance(expr, TernaryOp):
        return [expr.true_expr, expr.false_expr]
    if isinstance(expr, WidthCast):
        return [expr.operand]
    if isinstance(expr, BinaryOp) and expr.op in _SHIFTS:
        return [expr.left]
    if isinstance(expr, FunctionCall) and expr.name in _TRANSPARENT_CALLS and len(expr.arguments) == 1:
        return [expr.arguments[0]]
    return None


def keeps_z(expr: Expression) -> bool:
    """Whether every bit of *expr* comes through data movement alone."""
    operands = data_operands(expr)
    return operands is not None and all(keeps_z(each) for each in operands)


def data_leaves(expr: Expression) -> Iterator[Expression]:
    """The identifiers and literals whose bits reach *expr*'s value through
    data movement (not through an operator)."""
    operands = data_operands(expr)
    if operands is None:
        return
    if not operands:
        yield expr
    for each in operands:
        yield from data_leaves(each)


def literal_has_z(lit: Literal) -> bool:
    """Whether a literal has a z (or ``?``) digit."""
    if lit.is_z:
        return True
    text = (lit.original_text or "").lower()
    return "'" in text and any(ch in text.split("'", 1)[1] for ch in "z?")


def isolate_operators(expr: Expression) -> Expression:
    """*expr* with each operator (non-data-movement) operand of a
    data-movement node, and *expr* itself if it is an operator, wrapped in
    `Z_TO_X_CALL`: the parts of a value z can't reach, in a form whose val is
    clean under the mask. (A new tree; *expr* is not changed.)"""
    operands = data_operands(expr)
    if operands is None:
        return FunctionCall(Z_TO_X_CALL, [expr], is_system=True)
    if not operands:
        return expr
    if isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        clone = _shallow(expr)
        clone.target = isolate_operators(expr.target)
        return clone
    if isinstance(expr, Concatenation):
        clone = _shallow(expr)
        clone.parts = [isolate_operators(p) for p in expr.parts]
        return clone
    if isinstance(expr, Replication):
        clone = _shallow(expr)
        clone.value = isolate_operators(expr.value)
        return clone
    if isinstance(expr, TernaryOp):
        clone = _shallow(expr)
        clone.true_expr = isolate_operators(expr.true_expr)
        clone.false_expr = isolate_operators(expr.false_expr)
        return clone
    if isinstance(expr, WidthCast):
        clone = _shallow(expr)
        clone.operand = isolate_operators(expr.operand)
        return clone
    if isinstance(expr, BinaryOp):
        clone = _shallow(expr)
        clone.left = isolate_operators(expr.left)
        return clone
    assert isinstance(expr, FunctionCall)
    clone = _shallow(expr)
    clone.arguments = [isolate_operators(expr.arguments[0])]
    return clone


def strip_z_to_x(expr: Expression) -> Expression:
    """*expr* without its `Z_TO_X_CALL` wrappers: for checks of an
    operand's shape (the wrapper is transparent to width and sign)."""
    while isinstance(expr, FunctionCall) and expr.name == Z_TO_X_CALL and len(expr.arguments) == 1:
        expr = expr.arguments[0]
    return expr


def _shallow(node):  # noqa: ANN001, ANN202
    """A copy of *node* sharing its children (and its width annotations)."""
    import copy  # noqa: PLC0415

    return copy.copy(node)


def z_capable_signals(  # cm:4f9a1c
    assignments: Iterable[tuple[list[str], Expression]],
    seeds: Iterable[str] = (),
) -> set[str]:
    """The names that may hold z: each *assignments* target (a list of base
    names, for a concatenation target several) whose right-hand side moves a
    z literal or a z-capable name's bits into it, closed transitively, with
    *seeds* (inputs, scanf/readmem targets, ...) z-capable from the start.
    An identifier leaf counts by its own name and, for a select of a memory
    word (``mem[i]``), by the memory's name."""
    rules: list[tuple[list[str], list[str], bool]] = []
    for targets, rhs in assignments:
        names: list[str] = []
        has_z = False
        for leaf in data_leaves(rhs):
            if isinstance(leaf, Identifier):
                names.append(leaf.name)
            elif isinstance(leaf, Literal) and literal_has_z(leaf):
                has_z = True
        if has_z or names:
            rules.append((targets, names, has_z))
    result = set(seeds)
    changed = True
    while changed:
        changed = False
        for targets, names, has_z in rules:
            if (has_z or any(n in result for n in names)) and not all(t in result for t in targets):
                result.update(targets)
                changed = True
    return result
