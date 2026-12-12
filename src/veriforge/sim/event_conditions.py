"""Event lists the engines don't take as they are, lowered before any
engine sees the module.

Conditional events, ``@(posedge clk iff en)`` (IEEE 1800-2017 9.4.2.3),
count only when the condition is true as they happen
(`lower_event_conditions`):

- ``always @(e iff c) s`` (one event): ``always @(e) if (c) s``.
- ``@(e iff c) s`` as a statement (one event): ``@(e); while (!c) @(e); s``.
- A list with several events (``@(posedge clk iff en or negedge rst)``):
  each conditional event becomes a hidden 1-bit pulse ``__vf_iff_<n>``, set
  by ``always @(e) if (c) __vf_iff_<n> = 1;``; the list waits on its
  ``posedge`` instead, and the woken process clears it first. The list stays
  edge-only, so an ``always_ff`` stays a clocked block. The condition must
  name the module's signals: the list may not be in a generate block.

An always block whose list mixes edges and levels (``always @(posedge clk
or d)``) took only its edges on every engine: they run a block with an edge
as a clocked one. `lower_mixed_sensitivity` makes it ``always @(...) s`` as
a statement, ``always begin @(posedge clk or d) s; end``, which every
engine waits on as written.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from veriforge.model.behavioral import AlwaysBlock, SensitivityType
from veriforge.model.expressions import Expression, Identifier, Literal, UnaryOp
from veriforge.model.statements import (
    BlockingAssign,
    EventControl,
    IfStatement,
    SensitivityEdge,
    SeqBlock,
    Statement,
    WhileLoop,
)
from veriforge.model.variables import Variable, VariableKind

if TYPE_CHECKING:
    from veriforge.model.design import Module

_PREFIX = "__vf_iff_"
_EDGES = ("posedge", "negedge")


def _conditional(edges: list[SensitivityEdge]) -> bool:
    return any(edge.condition is not None for edge in edges)


def _bit(value: int) -> Literal:
    return Literal(value, width=1, original_text=f"1'b{value}")


# cm:3a9f6c
def lower_event_conditions(module: Module) -> Module:
    """Remove every ``iff`` from *module*'s event controls, in place (see the
    module docstring)."""
    from .sv_functions import _replace_statements, iter_local_nodes  # noqa: PLC0415

    nodes = list(iter_local_nodes(module))
    if not any(isinstance(n, SensitivityEdge) and n.condition is not None for n in nodes):
        return module
    in_generate = {id(n) for gen in module.generate_blocks for n in iter_local_nodes(gen)}
    counter = [sum(1 for v in module.variables if v.name.startswith(_PREFIX))]
    added: list[AlwaysBlock] = []

    def pulses(edges: list[SensitivityEdge], owner: object) -> tuple[list[SensitivityEdge], list[Statement]]:
        """*edges* with each conditional one a pulse's posedge, and the
        statements clearing the pulses."""
        if id(owner) in in_generate:
            raise NotImplementedError("an event list with several events and an `iff` in a generate block")
        out: list[SensitivityEdge] = []
        clears: list[Statement] = []
        for edge in edges:
            if edge.condition is None:
                out.append(edge)
                continue
            name = f"{_PREFIX}{counter[0]}"
            counter[0] += 1
            module.variables.append(Variable(name, VariableKind.REG, initial_value=_bit(0), loc=edge.loc))
            pulse = BlockingAssign(Identifier(name, loc=edge.loc), _bit(1), loc=edge.loc)
            plain = SensitivityEdge(edge.edge, edge.signal, loc=edge.loc)
            sequential = SensitivityType.SEQUENTIAL if edge.edge in _EDGES else SensitivityType.COMBINATIONAL
            added.append(
                AlwaysBlock(
                    IfStatement(edge.condition, pulse, loc=edge.loc),
                    sensitivity_list=[plain],
                    sensitivity_type=sequential,
                    loc=edge.loc,
                )
            )
            out.append(SensitivityEdge("posedge", Identifier(name, loc=edge.loc), loc=edge.loc))
            clears.append(BlockingAssign(Identifier(name, loc=edge.loc), _bit(0), loc=edge.loc))
        return out, clears

    replacements: dict[int, object] = {}
    for node in nodes:
        if isinstance(node, AlwaysBlock) and _conditional(node.sensitivity_list):
            if len(node.sensitivity_list) == 1:
                edge = node.sensitivity_list[0]
                condition, edge.condition = edge.condition, None
                assert condition is not None
                node.body = IfStatement(condition, node.body, loc=node.loc)
            else:
                node.sensitivity_list, clears = pulses(node.sensitivity_list, node)
                node.body = SeqBlock([*clears, node.body], loc=node.loc)
        elif isinstance(node, EventControl) and _conditional(node.events):
            if len(node.events) == 1:
                replacements[id(node)] = _wait_until(node)
            else:
                node.events, clears = pulses(node.events, node)
                body = [node.body] if node.body is not None else []
                replacements[id(node)] = SeqBlock(
                    [EventControl(node.events, None, loc=node.loc), *clears, *body], loc=node.loc
                )
    if replacements:
        _replace_statements(module, replacements, set())
    module.always_blocks.extend(added)
    return module


def _wait_until(control: EventControl) -> SeqBlock:
    """``@(e iff c) s`` -> ``begin @(e); while (!c) @(e); s end``."""
    edge = control.events[0]
    condition: Expression | None = edge.condition
    assert condition is not None
    plain = SensitivityEdge(edge.edge, edge.signal, loc=edge.loc)
    statements: list[Statement] = [
        EventControl([plain], None, loc=control.loc),
        WhileLoop(
            UnaryOp("!", condition, loc=control.loc),
            EventControl([copy.deepcopy(plain)], None, loc=control.loc),
            loc=control.loc,
        ),
    ]
    if control.body is not None:
        statements.append(control.body)
    return SeqBlock(statements, loc=control.loc)


# cm:4b8e2a
def lower_mixed_sensitivity(module: Module) -> Module:
    """``always @(posedge clk or d) s`` -> ``always begin @(posedge clk or d)
    s; end``, in place, for every always block (generate blocks too) whose
    list mixes edges and levels (see the module docstring)."""
    from .sv_functions import iter_local_nodes  # noqa: PLC0415

    for node in list(iter_local_nodes(module)):
        if not isinstance(node, AlwaysBlock):
            continue
        kinds = {edge.edge in _EDGES for edge in node.sensitivity_list}
        if kinds != {True, False}:
            continue
        node.body = EventControl(node.sensitivity_list, node.body, loc=node.loc)
        node.sensitivity_list = []
        node.sensitivity_type = SensitivityType.COMBINATIONAL  # (as `always begin @(...) ... end` parses)
        node.keyword = "always"
    return module
