"""SystemVerilog interface and modport model classes.

``Interface`` (in design.py: a ``Module`` with ``modports``) represents
``interface`` declarations; this module holds their ``modport`` definitions.

Example Verilog::

    interface axi_lite #(parameter ADDR_W = 32, DATA_W = 32) ();
        logic [ADDR_W-1:0] awaddr;
        logic               awvalid;
        logic               awready;

        modport master(output awaddr, output awvalid, input awready);
        modport slave(input awaddr, input awvalid, output awready);
    endinterface
"""

from __future__ import annotations

from .base import SourceLocation, VerilogNode
from .ports import PortDirection


class ModportPort(VerilogNode):
    """A single port entry within a modport declaration.

    Example: ``input awaddr`` or ``output awvalid``
    """

    __slots__ = ("direction", "name")

    def __init__(
        self,
        name: str,
        direction: PortDirection,
        *,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.direction = direction

    def __repr__(self) -> str:
        return f"ModportPort({self.direction.value} {self.name})"

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["name"] = self.name
        d["direction"] = self.direction.value
        return d


class Modport(VerilogNode):
    """A modport declaration within an interface.

    Example: ``modport master(output data, input ready);``
    """

    __slots__ = ("name", "ports")

    def __init__(
        self,
        name: str,
        ports: list[ModportPort] | None = None,
        *,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.ports: list[ModportPort] = ports or []

    def _child_nodes(self) -> list[VerilogNode]:
        return list(self.ports)

    def __repr__(self) -> str:
        return f"Modport({self.name!r}, ports={len(self.ports)})"

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["name"] = self.name
        d["ports"] = [p.to_dict() for p in self.ports]
        return d


def __getattr__(name: str):
    # (`Interface` is a `Module` now, defined beside it in design.py, which
    # imports this module: re-exported lazily to keep the import working.)
    if name == "Interface":
        from .design import Interface  # noqa: PLC0415

        return Interface
    raise AttributeError(name)
