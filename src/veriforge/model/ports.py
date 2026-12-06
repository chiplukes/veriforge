"""Port model classes for the Verilog semantic model."""

from __future__ import annotations

from enum import Enum

from .base import SourceLocation, VerilogNode
from .expressions import Expression, Range


class PortDirection(Enum):  # cm:4e2c6f
    """Port direction."""

    INPUT = "input"
    OUTPUT = "output"
    INOUT = "inout"


class Port(VerilogNode):  # cm:9f1b3d
    """A module port declaration."""

    __slots__ = (
        "data_type",
        "default_value",
        "dimensions",
        "direction",
        "drivers",
        "interface_name",
        "loads",
        "modport_name",
        "name",
        "net_type",
        "packed_dim_count",
        "packed_only",
        "signed",
        "width",
    )

    def __init__(
        self,
        name: str,
        direction: PortDirection,
        *,
        net_type: str | None = None,
        data_type: str | None = None,
        width: Range | None = None,
        dimensions: list[Range] | None = None,
        packed_dim_count: int = 0,
        packed_only: bool = False,
        signed: bool = False,
        default_value: Expression | None = None,
        interface_name: str | None = None,
        modport_name: str | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.direction = direction
        self.net_type = net_type  # "wire", "tri", etc.
        self.data_type = data_type  # "reg", "integer", etc.
        self.width = width
        self.dimensions = list(dimensions) if dimensions else []
        # See `Net.packed_dim_count`'s identical docstring (model/nets.py)
        # for what this counts and why it's needed.
        self.packed_dim_count = packed_dim_count
        # All of `dimensions` are PACKED ranges (`logic [3:0][7:0] p;`: no
        # unpacked dimension -- the address level `p[i]` is borrowed from the
        # packed ranges). `packed_dim_count` alone can't tell this from
        # `logic [7:0] p [3:0];`, so the emitter needs it to print the
        # declaration back as written.
        self.packed_only = packed_only
        self.signed = signed
        self.default_value = default_value
        # An interface port (`handshake.src inf`): the interface's name
        # (``"interface"`` for a generic `interface inf`) and the modport's;
        # its direction is INOUT.
        self.interface_name = interface_name
        self.modport_name = modport_name
        # Connectivity — populated by Layer 3 analysis (same as Net/Variable)
        self.drivers: list = []
        self.loads: list = []

    def __repr__(self) -> str:
        parts = [self.direction.value]
        if self.data_type:
            parts.append(self.data_type)
        if self.width:
            parts.append(f"[{self.width}]")
        parts.append(self.name)
        for dim in self.dimensions:
            parts.append(f"[{dim}]")
        return f"Port({' '.join(parts)})"

    def _child_nodes(self) -> list[VerilogNode]:
        nodes: list[VerilogNode] = []
        if self.width:
            nodes.append(self.width.msb)
            nodes.append(self.width.lsb)
        for dim in self.dimensions:
            nodes.append(dim.msb)
            nodes.append(dim.lsb)
        if self.default_value:
            nodes.append(self.default_value)
        return nodes

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["name"] = self.name
        d["direction"] = self.direction.value
        if self.interface_name:
            d["interface_name"] = self.interface_name
        if self.modport_name:
            d["modport_name"] = self.modport_name
        if self.net_type:
            d["net_type"] = self.net_type
        if self.data_type:
            d["data_type"] = self.data_type
        if self.width:
            d["width"] = self.width.to_dict()
        if self.dimensions:
            d["dimensions"] = [dim.to_dict() for dim in self.dimensions]
        if self.packed_dim_count:
            d["packed_dim_count"] = self.packed_dim_count
        if self.packed_only:
            d["packed_only"] = True
        if self.signed:
            d["signed"] = True
        if self.default_value:
            d["default_value"] = self.default_value.to_dict()
        return d
