"""Parameter model classes for the Verilog semantic model."""

from __future__ import annotations

from .base import SourceLocation, VerilogNode
from .expressions import Expression, Range


class Parameter(VerilogNode):
    """A parameter, localparam or specparam declaration.

    A specparam (``is_specparam``) is a local parameter, as IEEE 1800-2017
    6.20.5 makes it for a design's own use (SDF annotation, which may change
    one, is out of scope); ``in_specify``: declared in a specify block, whose
    opaque source text emits it.
    """

    __slots__ = (
        "default_value",
        "dimensions",
        "in_port_list",
        "in_specify",
        "is_local",
        "is_specparam",
        "name",
        "param_type",
        "signed",
        "width",
    )

    def __init__(
        self,
        name: str,
        *,
        param_type: str | None = None,
        width: Range | None = None,
        signed: bool = False,
        default_value: Expression | None = None,
        is_local: bool = False,
        dimensions: list[Range] | None = None,
        in_port_list: bool = False,
        is_specparam: bool = False,
        in_specify: bool = False,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.param_type = param_type  # "integer", "real", etc.
        self.width = width
        self.signed = signed
        self.default_value = default_value
        self.is_local = is_local
        self.dimensions = dimensions or []  # unpacked: `parameter t_t A [4] = '{...}`
        # Declared in the `#(...)` list: a `localparam` there stays in the header.
        self.in_port_list = in_port_list
        self.is_specparam = is_specparam
        self.in_specify = in_specify

    def __repr__(self) -> str:
        kw = "specparam" if self.is_specparam else "localparam" if self.is_local else "parameter"
        return f"Parameter({kw} {self.name})"

    def _child_nodes(self) -> list[VerilogNode]:
        nodes: list[VerilogNode] = []
        if self.width:
            nodes.append(self.width.msb)
            nodes.append(self.width.lsb)
        for dim in self.dimensions:
            nodes.extend((dim.msb, dim.lsb))
        if self.default_value:
            nodes.append(self.default_value)
        return nodes

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["name"] = self.name
        if self.is_local:
            d["is_local"] = True
        if self.in_port_list:
            d["in_port_list"] = True
        if self.is_specparam:
            d["is_specparam"] = True
        if self.in_specify:
            d["in_specify"] = True
        if self.param_type:
            d["param_type"] = self.param_type
        if self.width:
            d["width"] = self.width.to_dict()
        if self.signed:
            d["signed"] = True
        if self.dimensions:
            d["dimensions"] = [dim.to_dict() for dim in self.dimensions]
        if self.default_value:
            d["default_value"] = self.default_value.to_dict()
        return d
