"""User-defined primitives (UDPs, IEEE 1364-2005 8).

``primitive name (out, in, ...); ... table ... endtable endprimitive``: a
one-bit output computed from one-bit inputs by a table. A combinational UDP's
rows are ``inputs : output``; a sequential one's (its output is a ``reg``)
``inputs : current state : next state``, where an input may be an edge.
`sim.udps.lower_udp_instances` simulates its instances.
"""

from __future__ import annotations

from typing import NamedTuple

from .base import SourceLocation, VerilogNode


class UdpRow(NamedTuple):
    """One table row, its symbols lowercased as written.

    *inputs*: per input a level symbol (``0 1 x ? b``), an edge symbol
    (``r f p n *``) or an edge ``(vw)`` of two level symbols. *current*: the
    state column's level symbol (None in a combinational UDP). *output*:
    ``0 1 x``, or ``-`` (no change) in a sequential UDP.
    """

    inputs: tuple[str, ...]
    current: str | None
    output: str


class Primitive(VerilogNode):  # cm:1e7b42
    """A user-defined primitive: *ports* is the output then the inputs."""

    __slots__ = ("initial", "name", "ports", "rows", "sequential")

    def __init__(
        self,
        name: str,
        ports: list[str],
        rows: list[UdpRow],
        *,
        sequential: bool = False,
        initial: str | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.ports = ports
        self.rows = rows
        self.sequential = sequential
        # The `initial q = 1'b1;` value of a sequential UDP (`0`, `1`, `x`),
        # None when it has none (its state starts at x).
        self.initial = initial

    @property
    def inputs(self) -> list[str]:
        return self.ports[1:]

    def __repr__(self) -> str:
        return f"Primitive({self.name!r})"

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["name"] = self.name
        d["ports"] = list(self.ports)
        d["sequential"] = self.sequential
        if self.initial is not None:
            d["initial"] = self.initial
        d["rows"] = [[list(r.inputs), r.current, r.output] for r in self.rows]
        return d
