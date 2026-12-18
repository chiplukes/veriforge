"""Verilog-95 port expressions (IEEE 1364-2005 12.3.2), lowered onto
ordinary ports before flattening (`lower_port_expressions`).

A non-ANSI header port may be a select (``module m(d[7:0])``), a
concatenation (``m({a, b})``), an explicit name over either
(``m(.B(A[2:1]))``) or empty (``m(a, , b)``); `Module.port_expressions`
holds them. Each becomes a port of its own, named by its explicit name or
``__vf_port<index>``, as wide as its expression and in the direction of the
signals it names, joined to them by a continuous assignment (``assign
d[7:0] = __vf_port0;`` for an input, the other way for an output); those
signals become plain nets (or stay variables). An empty slot is an
unconnected 1-bit input. Positional connections then count every slot.

Not supported (``NotImplementedError``): an ``inout`` port expression (a
continuous assignment has one direction), and one naming signals of mixed
directions.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    Identifier,
    Literal,
    PartSelect,
    Range,
    RangeSelect,
    TernaryOp,
)
from veriforge.model.nets import Net, NetKind
from veriforge.model.ports import Port, PortDirection
from veriforge.model.variables import Variable, VariableKind

if TYPE_CHECKING:
    from veriforge.model.design import Module


def _lit(value: int) -> Literal:
    return Literal(value, width=32, original_text=str(value))


def _span(msb: Expression, lsb: Expression) -> Expression:
    """``|msb - lsb| + 1``."""
    m, n = copy.deepcopy(msb), copy.deepcopy(lsb)
    down = BinaryOp("+", BinaryOp("-", m, n), _lit(1))
    up = BinaryOp("+", BinaryOp("-", copy.deepcopy(n), copy.deepcopy(m)), _lit(1))
    return TernaryOp(BinaryOp(">=", copy.deepcopy(m), copy.deepcopy(n)), down, up)


def _width(expr: Expression, ranges: dict[str, Range | None]) -> Expression:
    if isinstance(expr, Identifier):
        rng = ranges.get(expr.name)
        return _span(rng.msb, rng.lsb) if rng is not None else _lit(1)
    if isinstance(expr, BitSelect):
        return _lit(1)
    if isinstance(expr, RangeSelect):
        return _span(expr.msb, expr.lsb)
    if isinstance(expr, PartSelect):
        return copy.deepcopy(expr.width)
    if isinstance(expr, Concatenation):
        total: Expression = _width(expr.parts[0], ranges)
        for part in expr.parts[1:]:
            total = BinaryOp("+", total, _width(part, ranges))
        return total
    raise ValueError(f"unsupported port expression {expr}")


def _root(expr: Expression) -> str:
    while not isinstance(expr, Identifier):
        expr = expr.target  # type: ignore[attr-defined]
    return expr.name


# cm:2b8d4f
def lower_port_expressions(module: Module) -> Module:
    """Make *module*'s port expressions ordinary ports, in place (see the
    module docstring)."""
    if not module.port_expressions:
        return module
    declared: dict[str, Port] = {}
    for port in module.ports:
        declared.setdefault(port.name, port)
    decls: list[Net | Variable] = [*module.nets, *module.variables]
    signals = {d.name: d for d in decls}
    ranges: dict[str, Range | None] = {
        name: getattr(signals.get(name), "width", None) or port.width for name, port in declared.items()
    }
    plain = {
        name for name, expr in module.port_expressions.items() if isinstance(expr, Identifier) and expr.name == name
    }
    ports: list[Port] = []
    internal: set[str] = set()
    for name, expr in module.port_expressions.items():
        if name in plain:
            ports.append(declared[name])
            continue
        if expr is None:  # (an empty slot: connected to nothing inside)
            ports.append(Port(name, PortDirection.INPUT))
            continue
        parts = expr.parts if isinstance(expr, Concatenation) else [expr]
        roots = [_root(p) for p in parts]
        missing = [r for r in roots if r not in declared]
        if missing:
            raise ValueError(
                f"port {name!r} of module {module.name!r} names {missing[0]!r}, which isn't one of its ports"
            )
        directions = {declared[r].direction for r in roots}
        if len(directions) > 1:
            raise NotImplementedError(f"port {name!r} of module {module.name!r} joins ports of different directions")
        direction = directions.pop()
        if direction == PortDirection.INOUT:
            raise NotImplementedError(f"an inout port expression ({name!r} of module {module.name!r})")
        width = BinaryOp("-", _width(expr, ranges), _lit(1))
        ports.append(Port(name, direction, width=Range(width, _lit(0)), loc=expr.loc))
        inner, outer = copy.deepcopy(expr), Identifier(name)
        lhs, rhs = (inner, outer) if direction == PortDirection.INPUT else (outer, inner)
        module.continuous_assigns.append(ContinuousAssign(lhs, rhs, loc=expr.loc))
        internal.update(roots)
    for name in sorted(internal - plain):
        port = declared[name]
        if name in signals:
            continue
        if port.data_type == "reg":  # (`output reg [7:0] q;`)
            module.variables.append(
                Variable(name, VariableKind.REG, width=port.width, signed=port.signed, loc=port.loc)
            )
        else:
            module.nets.append(Net(name, NetKind.WIRE, width=port.width, signed=port.signed, loc=port.loc))
    module.ports = ports
    module.port_expressions = {}
    return module
