"""SystemVerilog loops the engines don't run directly (`lower_loops`),
rewritten as the loops they do, before any engine sees the module:

- ``foreach (a[i, j]) s`` (IEEE 1800-2017 12.7.3): one ``for (int i = ...)``
  per named index, outermost first, each running from ``$left(a, d)`` to
  ``$right(a, d)`` in either direction (*d* the dimension: unpacked ones
  first, then packed, as ``$left`` counts them). A skipped index
  (``a[, j]``) adds no loop.
- ``do s while (c);`` (12.7.5): ``begin bit first = 1; while (first || c)
  begin first = 0; s end end`` -- the body is not duplicated, so a named
  block inside it keeps one name.

The ``$left``/``$right`` calls and the loop locals go through the ordinary
later passes (`lower_sv_functions`, `materialize_process_locals`).

Before this, neither parsed.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from veriforge.model.expressions import BinaryOp, FunctionCall, Identifier, Literal, TernaryOp
from veriforge.model.statements import (
    BlockingAssign,
    DoWhileLoop,
    ForeachLoop,
    ForLoop,
    SeqBlock,
    Statement,
    WhileLoop,
)
from veriforge.model.variables import Variable, VariableKind

if TYPE_CHECKING:
    from veriforge.model.design import Module


def _foreach(loop: ForeachLoop) -> Statement:
    body: Statement = loop.body if loop.body is not None else SeqBlock(statements=[])
    for dim in reversed(range(len(loop.loop_vars))):
        var = loop.loop_vars[dim]
        if var is None:
            continue

        # (Fresh nodes everywhere: the in-place passes rewrite a shared node once.)
        def q(name: str, d: int = dim + 1) -> FunctionCall:
            return FunctionCall(name, [copy.deepcopy(loop.array), Literal(d, width=32)], is_system=True)

        def up() -> BinaryOp:
            return BinaryOp("<=", q("$left"), q("$right"))

        def step(op: str, v: str = var) -> BinaryOp:
            return BinaryOp(op, Identifier(v), Literal(1, width=32, signed=True))

        cond = TernaryOp(
            up(), BinaryOp("<=", Identifier(var), q("$right")), BinaryOp(">=", Identifier(var), q("$right"))
        )
        body = ForLoop(
            BlockingAssign(Identifier(var), q("$left"), loc=loop.loc),
            cond,
            BlockingAssign(Identifier(var), TernaryOp(up(), step("+"), step("-")), loc=loop.loc),
            body,
            declares_var=True,
            signed_var=True,
            loc=loop.loc,
        )
    return body


def _do_while(loop: DoWhileLoop, flag: str) -> Statement:
    body: list[Statement] = [BlockingAssign(Identifier(flag), Literal(0, width=1), loc=loop.loc)]
    if loop.body is not None:
        body.append(loop.body)
    first = Variable(flag, VariableKind.BIT, initial_value=Literal(1, width=1), loc=loop.loc)
    cond = BinaryOp("||", Identifier(flag), loop.condition)
    return SeqBlock(
        statements=[WhileLoop(cond, SeqBlock(statements=body, loc=loop.loc), loc=loop.loc)],
        local_vars=[first],
        loc=loop.loc,
    )


# cm:8a4f17
def lower_loops(module: Module) -> Module:
    """Rewrite *module*'s ``foreach`` and ``do ... while`` loops, in place
    (see the module docstring)."""
    from .sv_functions import _replace_statements, iter_nodes  # noqa: PLC0415

    count = 0
    while True:  # (outermost first; a nested loop is rewritten on a later round)
        replacements: dict[int, object] = {}
        seen: set[int] = set()
        for node in iter_nodes(module, set()):
            if id(node) in seen or not isinstance(node, (ForeachLoop, DoWhileLoop)):
                continue
            seen.update(id(n) for n in iter_nodes(node, set()))  # (not its nested loops this round)
            if isinstance(node, ForeachLoop):
                replacements[id(node)] = _foreach(node)
            else:
                count += 1
                replacements[id(node)] = _do_while(node, f"__vf_do_first{count}")
        if not replacements:
            return module
        _replace_statements(module, replacements, set())
