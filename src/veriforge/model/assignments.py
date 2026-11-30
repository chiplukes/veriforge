"""Continuous assignment model class for the Verilog semantic model.

Continuous assigns:
    assign y = a & b;
    assign {c, d} = {e, f};
    assign #(rise, fall, turnoff) y = a;
"""

from __future__ import annotations

from .base import SourceLocation, VerilogNode
from .expressions import Expression


class ContinuousAssign(VerilogNode):
    """A continuous assignment statement: assign lhs = rhs;

    ``delay``: the ``#(rise, fall, turnoff)`` values (one to three; ``None``
    for no delay), from ``assign #...`` or a net declaration assignment
    ``wire #d w = e;``. The simulator lowers it (``sim/assign_delays.py``).
    """

    __slots__ = ("delay", "lhs", "rhs")

    def __init__(
        self,
        lhs: Expression,
        rhs: Expression,
        *,
        delay: list[Expression] | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.lhs = lhs
        self.rhs = rhs
        self.delay = delay or None

    def __repr__(self) -> str:
        delay = f"#({', '.join(repr(d) for d in self.delay)}) " if self.delay else ""
        return f"ContinuousAssign({delay}{self.lhs!r} = {self.rhs!r})"

    def _child_nodes(self) -> list[VerilogNode]:
        return [self.lhs, self.rhs, *(self.delay or [])]

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["lhs"] = self.lhs.to_dict()
        d["rhs"] = self.rhs.to_dict()
        if self.delay:
            d["delay"] = [e.to_dict() for e in self.delay]
        return d
