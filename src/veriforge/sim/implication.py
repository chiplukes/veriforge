"""Lower SystemVerilog logical implication and equivalence for simulation.

``a -> b`` and ``a <-> b`` (IEEE 1800 11.4.7) stay ``BinaryOp``s in the
model, so they format back as written; the engines know neither operator.
"""

from __future__ import annotations

from typing import Any

from veriforge.model.expressions import BinaryOp, UnaryOp


# cm:8d2f5b
def lower_logical_implications(node: Any) -> None:
    """Rewrite, in place, every ``a -> b`` under *node* (a module or package)
    to ``!a || b`` and every ``a <-> b`` to ``!a == !b``.

    These are the standard's definitions, ``a <-> b`` being ``(a -> b) && (b
    -> a)``: one bit, ``x`` for an ``x`` or ``z`` operand unless the other
    settles it (``1'bx -> 1`` is 1). ``!a == !b`` evaluates each operand
    once; ``||`` keeps ``->`` short-circuiting, as its definition does.
    """
    for each in list(node.walk()):
        if isinstance(each, BinaryOp) and each.op in ("->", "<->"):
            each.left = UnaryOp("!", each.left, loc=each.loc)
            if each.op == "<->":
                each.right = UnaryOp("!", each.right, loc=each.loc)
            each.op = "||" if each.op == "->" else "=="
