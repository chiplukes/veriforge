"""User-defined primitive (UDP) instances as ordinary logic (IEEE 1364-2005 8).

A UDP instance parses as an `Instance` of the primitive's name (a `Primitive`
of the design). :func:`lower_udp_instances` replaces each one, in the module
that holds it, before its instances are inlined. Every input gets a hidden
one-bit wire (``__vf_udpN_iK``, the terminal's LSB), then:

- a combinational UDP is ``assign out = row1 ? v1 : row2 ? v2 : ... : 1'bx``,
  each row's condition the inputs' ``=== 1'b0``/``=== 1'b1``/``=== 1'bx``
  (``x`` also ``=== 1'bz``; ``b``: ``=== 1'b0 || === 1'b1``; ``?``: any);
- a sequential one keeps its state in ``reg __vf_udpN_q`` (its ``initial``
  value, else x) and each input's last value in ``reg __vf_udpN_pK``, updated
  by ``always @(i0 or i1 ...)``: for each input that changed, in order, one
  at a time, as separate events, the first matching row of the level rows,
  then of the edge rows on that input, gives the next state (``-``: kept; none:
  x). The output is ``assign out = __vf_udpN_q``.

The instance's delay (``#(rise, fall)``) is the output assignment's, and its
x a driven x, as a gate's. Strengths aren't modeled. A z input reads as x
(IEEE 1364 8.1.4): a row's ``x`` matches x or z.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.behavioral import AlwaysBlock, InitialBlock, SensitivityType
from veriforge.model.expressions import BinaryOp, Expression, Identifier, Literal, TernaryOp
from veriforge.model.nets import Net
from veriforge.model.statements import (
    BlockingAssign,
    IfStatement,
    NonblockingAssign,
    SensitivityEdge,
    SeqBlock,
    Statement,
)
from veriforge.model.variables import Variable

from .gates import _elements, _Widths

if TYPE_CHECKING:
    from veriforge.model.design import Design, Module
    from veriforge.model.instances import Instance
    from veriforge.model.primitives import Primitive, UdpRow

_EDGES = {
    "r": [("0", "1")],
    "f": [("1", "0")],
    "p": [("0", "1"), ("0", "x"), ("x", "1")],
    "n": [("1", "0"), ("1", "x"), ("x", "0")],
    "*": [("?", "?")],
}


def _is_edge(symbol: str) -> bool:
    return len(symbol) != 1 or symbol in _EDGES


def _edge_pairs(symbol: str) -> list[tuple[str, str]]:
    """``r`` -> [("0", "1")], ``(?0)`` -> [("?", "0")]."""
    return _EDGES[symbol] if symbol in _EDGES else [(symbol[1], symbol[2])]


def _bit(digit: str) -> Literal:
    if digit == "x":
        return Literal("x", width=1, base="b", is_x=True, original_text="1'bx")
    if digit == "z":
        return Literal("z", width=1, base="b", is_z=True, original_text="1'bz")
    return Literal(int(digit), width=1, base="b", original_text=f"1'b{digit}")


def _and(left: Expression | None, right: Expression | None) -> Expression | None:
    if left is None or right is None:
        return right if left is None else left
    return BinaryOp("&&", left, right)


def _match(symbol: str, name: str) -> Expression | None:
    """*name* (a one-bit signal) matches level *symbol*; None: always."""
    if symbol == "?":
        return None
    if symbol == "b":
        return BinaryOp(
            "||", BinaryOp("===", Identifier(name), _bit("0")), BinaryOp("===", Identifier(name), _bit("1"))
        )
    if symbol == "x":  # (a z input reads as x)
        return BinaryOp(
            "||", BinaryOp("===", Identifier(name), _bit("x")), BinaryOp("===", Identifier(name), _bit("z"))
        )
    return BinaryOp("===", Identifier(name), _bit(symbol))


def _edge_match(symbol: str, before: str, after: str) -> Expression | None:
    """An input's change from *before* to *after* matches edge *symbol*."""
    alternatives = [_and(_match(v, before), _match(w, after)) for v, w in _edge_pairs(symbol)]
    if any(a is None for a in alternatives):
        return None
    out: Expression = alternatives[0]  # type: ignore[assignment]
    for alternative in alternatives[1:]:
        out = BinaryOp("||", out, alternative)  # type: ignore[arg-type]
    return out


# cm:5d0a83
def lower_udp_instances(module: Module, design: Design | None) -> Module:
    """*module* with its UDP instances as logic (see the module docstring);
    *module* itself when it has none."""
    primitives = {p.name: p for p in design.primitives} if design is not None else {}
    if primitives:
        primitives = {k: v for k, v in primitives.items() if design is None or design.get_module(k) is None}
    udps = [inst for inst in module.instances if inst.module_name in primitives]
    if not udps:
        return module
    out = copy.copy(module)
    out.instances = [inst for inst in module.instances if inst.module_name not in primitives]
    out.continuous_assigns = list(module.continuous_assigns)
    out.nets = list(module.nets)
    out.variables = list(module.variables)
    out.always_blocks = list(module.always_blocks)
    widths = _Widths(out)
    count = 0
    for inst in udps:
        prim = primitives[inst.module_name]
        name = f"{inst.module_name} {inst.instance_name}".rstrip()
        where = f" at {inst.loc}" if inst.loc else ""
        terminals = _terminals(inst, prim, name, where)
        if terminals[0] is None:
            continue  # (an unconnected output: nothing to drive)
        for element in _elements(inst, terminals, widths, name, where, what="primitive instance"):
            _lower_one(out, inst, prim, element, f"__vf_udp{count}")
            count += 1
    return out


def _terminals(inst: Instance, prim: Primitive, name: str, where: str) -> list[Expression | None]:
    """*inst*'s terminals in *prim*'s port order: by position or by name
    (SystemVerilog, as Icarus allows); an unconnected input reads z (pr707)."""
    connections = inst.port_connections
    if connections and all(conn.is_named for conn in connections):
        by_name = {conn.port_name: conn.expression for conn in connections}
        unknown = sorted(str(n) for n in by_name if n not in prim.ports)
        if unknown:
            raise ValueError(f"primitive instance `{name}`{where}: `{prim.name}` has no port `{unknown[0]}`")
        terminals = [by_name.get(port) for port in prim.ports]
    elif any(conn.is_named for conn in connections):
        raise ValueError(f"primitive instance `{name}`{where}: terminals connected both by name and by position")
    else:
        terminals = [conn.expression for conn in connections]
    if len(terminals) != len(prim.ports):
        raise ValueError(
            f"primitive instance `{name}`{where}: {len(terminals)} terminals, but `{prim.name}` has {len(prim.ports)}"
        )
    z = Literal("z", width=1, base="b", is_z=True, original_text="1'bz")
    return [terminals[0], *(copy.deepcopy(z) if t is None else t for t in terminals[1:])]


def _delay(inst: Instance) -> list[Expression] | None:
    if inst.delay:
        return copy.deepcopy(inst.delay)
    values = [b.value for b in inst.parameter_bindings if b.value is not None and b.name is None]
    return copy.deepcopy(values) or None  # (`bind_udp_delays` not run: as parsed)


def _lower_one(out: Module, inst: Instance, prim: Primitive, terminals: list[Expression], base: str) -> None:
    from .net_drivers import GATE_OUTPUT_ATTR  # noqa: PLC0415

    inputs = [f"{base}_i{k}" for k in range(len(prim.inputs))]
    for wire, expr in zip(inputs, terminals[1:], strict=True):
        out.nets.append(Net(wire, loc=inst.loc))
        out.continuous_assigns.append(ContinuousAssign(Identifier(wire), expr, loc=inst.loc))
    if prim.sequential:
        state = f"{base}_q"
        initial = _bit(prim.initial) if prim.initial is not None else None
        out.variables.append(Variable(state, initial_value=initial, loc=inst.loc))
        previous = [f"{base}_p{k}" for k in range(len(inputs))]
        out.variables.extend(Variable(p, loc=inst.loc) for p in previous)
        body: list[Statement] = []
        for k, (wire, before) in enumerate(zip(inputs, previous, strict=True)):
            update = SeqBlock([_next_state(prim, k, inputs, previous, state), _assign(before, Identifier(wire))])
            changed = BinaryOp("!==", Identifier(wire), Identifier(before))
            body.append(IfStatement(changed, update, loc=inst.loc))
        # The output copies the state (blocking: a chain of them ripples in
        # the active region, before the NBA region -- ivtest udp_sched; it was
        # a nonblocking copy, one NBA region per stage, until the event-wait
        # regions let a process woken by the same edge read the old output,
        # as in Icarus: udp_lfsr). And the initial value reaches it from a
        # process: from x at time 0, a change an `always @(q)` sees
        # (br_ml20190806a) -- the current state, whichever of the two
        # processes runs first at time 0.
        shown = f"{base}_o"
        out.variables.append(Variable(shown, loc=inst.loc))
        body.append(BlockingAssign(Identifier(shown), Identifier(state)))
        if initial is not None:
            start = BlockingAssign(Identifier(shown), Identifier(state))
            out.initial_blocks = [*out.initial_blocks, InitialBlock(start, loc=inst.loc)]
        rhs: Expression = Identifier(shown)
        sensitivity = [SensitivityEdge("level", Identifier(w)) for w in inputs]
        out.always_blocks.append(
            AlwaysBlock(
                SeqBlock(body),
                sensitivity_list=sensitivity,
                sensitivity_type=SensitivityType.COMBINATIONAL,
                loc=inst.loc,
            )
        )
    else:
        rhs = _bit("x")
        for row in reversed(prim.rows):
            condition = _row_condition(row, inputs, None, None)
            rhs = _bit(row.output) if condition is None else TernaryOp(condition, _bit(row.output), rhs)
    assign = ContinuousAssign(
        terminals[0], rhs, delay=_delay(inst), strength=list(inst.strength or []) or None, loc=inst.loc
    )  # (an instance's drive strength: `net_drivers`)
    assign.attributes[GATE_OUTPUT_ATTR] = None  # (its x is a driven x: `resolve_net_drivers`)
    out.continuous_assigns.append(assign)


def _assign(name: str, rhs: Expression) -> BlockingAssign:
    return BlockingAssign(Identifier(name), rhs)


def _row_condition(row: UdpRow, levels: list[str], changed: int | None, before: str | None) -> Expression | None:
    """*row* matches: each input's level symbol against *levels*; the edge
    (on input *changed*, from *before*) against ``before -> levels[changed]``."""
    condition: Expression | None = None
    for k, symbol in enumerate(row.inputs):
        if _is_edge(symbol):
            assert k == changed and before is not None
            condition = _and(condition, _edge_match(symbol, before, levels[k]))
        else:
            condition = _and(condition, _match(symbol, levels[k]))
    return condition


def _next_state(prim: Primitive, changed: int, inputs: list[str], previous: list[str], state: str) -> Statement:
    """The state after input *changed* changes: the other inputs at their
    last values (*previous*: the ones before *changed* updated already)."""
    levels = [inputs[k] if k == changed else previous[k] for k in range(len(inputs))]
    level_rows = [r for r in prim.rows if not any(_is_edge(s) for s in r.inputs)]
    edge_rows = [r for r in prim.rows if _is_edge(r.inputs[changed])]
    result: Statement = _assign(state, _bit("x"))  # (no row matches)
    for row in reversed([*level_rows, *edge_rows]):
        condition = _and(
            _row_condition(row, levels, changed, previous[changed]),
            _match(row.current or "?", state),
        )
        value = Identifier(state) if row.output == "-" else _bit(row.output)
        action = _assign(state, value)
        result = action if condition is None else IfStatement(condition, action, result)
    return result
