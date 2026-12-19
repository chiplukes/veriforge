"""Variable model classes for the Verilog semantic model."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from .base import SourceLocation, VerilogNode
from .expressions import Expression, Range

if TYPE_CHECKING:
    from .nets import NetKind
    from .sv_types import TypedefDecl


class VariableKind(Enum):
    """Verilog variable types."""

    REG = "reg"
    INTEGER = "integer"
    REAL = "real"
    REALTIME = "realtime"
    TIME = "time"
    EVENT = "event"
    # SystemVerilog types
    LOGIC = "logic"
    BIT = "bit"
    BYTE = "byte"
    SHORTINT = "shortint"
    INT = "int"
    LONGINT = "longint"


SIGNED_KINDS = frozenset(
    {VariableKind.INTEGER, VariableKind.INT, VariableKind.SHORTINT, VariableKind.LONGINT, VariableKind.BYTE}
)


# Integer atom types by name (also used as port/function data types): their
# fixed widths. All are signed unless declared `unsigned`.
INTEGER_ATOM_WIDTHS = {"byte": 8, "shortint": 16, "int": 32, "longint": 64, "integer": 32}


class Variable(VerilogNode):
    """A variable declaration (reg, integer, real, time, event)."""

    __slots__ = (
        "anonymous_type",
        "dimensions",
        "drivers",
        "initial_value",
        "kind",
        "lifetime",
        "loads",
        "name",
        "net_kind",
        "packed_dim_count",
        "packed_only",
        "signed",
        "type_name",
        "width",
    )

    def __init__(
        self,
        name: str,
        kind: VariableKind = VariableKind.REG,
        *,
        width: Range | None = None,
        signed: bool | None = None,
        dimensions: list[Range] | None = None,
        packed_dim_count: int = 0,
        packed_only: bool = False,
        initial_value: Expression | None = None,
        type_name: str | None = None,
        lifetime: str | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.kind = kind
        self.width = width
        # `None`: the kind's default -- `integer`/`int`/`shortint`/`longint`/
        # `byte` are signed (IEEE 1800 6.11). The parser never set this, so
        # every engine treated `integer i = -5; i < 0` as false.
        self.signed = signed if signed is not None else kind in SIGNED_KINDS
        self.dimensions = dimensions or []
        # See `Net.packed_dim_count`'s identical docstring (model/nets.py)
        # for what this counts and why it's needed.
        self.packed_dim_count = packed_dim_count
        # All of `dimensions` are PACKED ranges (`logic [3:0][7:0] p;`: no
        # unpacked dimension -- the address level `p[i]` is borrowed from the
        # packed ranges). `packed_dim_count` alone can't tell this from
        # `logic [7:0] p [3:0];`, so the emitter needs it to print the
        # declaration back as written.
        self.packed_only = packed_only
        self.initial_value = initial_value
        self.type_name = type_name
        # A block/subprogram local's written lifetime (IEEE 1800 6.21):
        # "static", "automatic", or None (the enclosing scope's default).
        # A local that is static keeps `initial_value` (set once, at time 0);
        # an automatic one's initializer is a statement at its scope's top.
        self.lifetime = lifetime
        # A block/subprogram local of an anonymous enum/struct/union type
        # (`struct packed {...} s;` in a function): the type, printed at this
        # declaration. The builder also adds it to the module's typedefs
        # (`TypedefDecl.inline`) under the invented `type_name`.
        self.anonymous_type: TypedefDecl | None = None
        # A typed net's net type (`wire pair_t p;`, IEEE 1800-2017 6.7.1: a
        # net of a data type, kept as a variable of the type), else None.
        self.net_kind: NetKind | None = None
        # Connectivity — populated by Layer 3 analysis
        self.drivers: list = []
        self.loads: list = []

    def __repr__(self) -> str:
        parts = [self.kind.value]
        if self.width:
            parts.append(f"[{self.width}]")
        parts.append(self.name)
        return f"Variable({' '.join(parts)})"

    def _child_nodes(self) -> list[VerilogNode]:
        nodes: list[VerilogNode] = []
        if self.width:
            nodes.append(self.width.msb)
            nodes.append(self.width.lsb)
        for dim in self.dimensions:
            nodes.append(dim.msb)
            nodes.append(dim.lsb)
        if self.initial_value:
            nodes.append(self.initial_value)
        return nodes

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["name"] = self.name
        d["kind"] = self.kind.value
        if self.width:
            d["width"] = self.width.to_dict()
        if self.signed:
            d["signed"] = True
        if self.dimensions:
            d["dimensions"] = [dim.to_dict() for dim in self.dimensions]
        if self.packed_dim_count:
            d["packed_dim_count"] = self.packed_dim_count
        if self.packed_only:
            d["packed_only"] = True
        if self.initial_value:
            d["initial_value"] = self.initial_value.to_dict()
        if self.lifetime:
            d["lifetime"] = self.lifetime
        if self.net_kind is not None:
            d["net_kind"] = self.net_kind.value
        return d
