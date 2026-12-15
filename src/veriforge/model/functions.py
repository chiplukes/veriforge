"""Function and Task declaration model classes.

Grammar reference (IEEE 1364-2005, A.2.6-A.2.7):
    function_declaration ::=
        function [automatic] [function_range_or_type] function_identifier ;
            function_item_declaration { function_item_declaration }
            function_statement
        endfunction
        | function [automatic] [function_range_or_type] function_identifier ( function_port_list ) ;
            { block_item_declaration }
            function_statement
        endfunction

    task_declaration ::=
        task [automatic] task_identifier ;
            { task_item_declaration }
            statement_or_null
        endtask
        | task [automatic] task_identifier ( [task_port_list] ) ;
            { block_item_declaration }
            statement_or_null
        endtask
"""

from __future__ import annotations

from .base import SourceLocation, VerilogNode
from .expressions import Range
from .parameters import Parameter
from .ports import Port
from .statements import Statement
from .variables import Variable


_KIND_RETURN_WIDTHS = {"time": 64, "realtime": 64, "real": 64, "shortreal": 32}


def unranged_return_width(return_kind: str | None) -> int:
    """A function's return width when it has no return range: 1 bit for a
    plain `function f;` (or `reg`/`logic`/`bit`, IEEE 1364 10.4.1), else the
    kind's own width. (Every engine used 32: `function f;` printed 32 bits.)
    The integer atom kinds always come with a range."""
    if return_kind is None or return_kind in ("reg", "logic", "bit"):
        return 1
    return _KIND_RETURN_WIDTHS.get(return_kind, 32)


class FunctionDecl(VerilogNode):
    """A Verilog function declaration."""

    __slots__ = (
        "body",
        "is_automatic",
        "is_static",
        "locals",
        "name",
        "params",
        "ports",
        "return_kind",
        "return_range",
        "return_type",
        "signed",
        "static_storage",
    )

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        *,
        return_range: Range | None = None,
        return_kind: str | None = None,
        return_type: str | None = None,
        signed: bool = False,
        is_automatic: bool = False,
        is_static: bool = False,
        ports: list[Port] | None = None,
        local_vars: list[Variable] | None = None,
        params: list[Parameter] | None = None,
        body: Statement | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.return_range = return_range
        self.return_kind = return_kind
        self.return_type = return_type  # a typedef name; its width is set into return_range at elaboration
        self.signed = signed
        self.is_automatic = is_automatic
        # `function static` / `task static` (IEEE 1800 6.21): written out.
        # Neither flag: the enclosing module's default (Module.lifetime).
        self.is_static = is_static
        self.ports = ports or []
        self.locals = local_vars or []
        # Its own `parameter`/`localparam` declarations (they used to be
        # dropped, so every use read x).
        self.params: list[Parameter] = params or []
        self.body: Statement | None = body
        # Simulation only: its static locals, moved to module variables
        # (renamed as in the body) by `materialize_process_locals`; constant
        # evaluation still treats them as locals, initialized on each call.
        self.static_storage: list[Variable] = []

    def __repr__(self) -> str:
        parts = [f"FunctionDecl({self.name!r}"]
        if self.is_automatic:
            parts.append("automatic")
        elif self.is_static:
            parts.append("static")
        if self.signed:
            parts.append("signed")
        if self.return_kind:
            parts.append(f"kind={self.return_kind!r}")
        if self.return_range:
            parts.append(f"range={self.return_range!r}")
        parts.append(f"ports={len(self.ports)}")
        return ", ".join(parts) + ")"

    def _child_nodes(self) -> list[VerilogNode]:
        nodes: list[VerilogNode] = [*self.params, *self.ports]
        if self.body:
            nodes.append(self.body)
        nodes.extend(self.locals)
        if self.return_range:
            if self.return_range.msb:
                nodes.append(self.return_range.msb)
            if self.return_range.lsb:
                nodes.append(self.return_range.lsb)
        return nodes

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["type"] = "FunctionDecl"
        d["name"] = self.name
        d["is_automatic"] = self.is_automatic
        if self.is_static:
            d["is_static"] = True
        if self.signed:
            d["signed"] = self.signed
        if self.return_kind:
            d["return_kind"] = self.return_kind
        if self.return_type:
            d["return_type"] = self.return_type
        if self.return_range:
            d["return_range"] = {
                "msb": self.return_range.msb.to_dict() if self.return_range.msb else None,
                "lsb": self.return_range.lsb.to_dict() if self.return_range.lsb else None,
            }
        if self.ports:
            d["ports"] = [p.to_dict() for p in self.ports]
        if self.params:
            d["params"] = [p.to_dict() for p in self.params]
        if self.locals:
            d["locals"] = [v.to_dict() for v in self.locals]
        if self.body:
            d["body"] = self.body.to_dict()
        return d


class TaskDecl(VerilogNode):
    """A Verilog task declaration."""

    __slots__ = ("body", "is_automatic", "is_static", "locals", "name", "params", "ports")

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        *,
        is_automatic: bool = False,
        is_static: bool = False,
        ports: list[Port] | None = None,
        local_vars: list[Variable] | None = None,
        params: list[Parameter] | None = None,
        body: Statement | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.name = name
        self.is_automatic = is_automatic
        # `function static` / `task static` (IEEE 1800 6.21): written out.
        # Neither flag: the enclosing module's default (Module.lifetime).
        self.is_static = is_static
        self.ports = ports or []
        # Task-level variable declarations (`reg signed [3:0] l;` between
        # the ports and the body) -- they used to be dropped by the parser.
        self.locals = local_vars or []
        self.params: list[Parameter] = params or []  # (as FunctionDecl.params)
        self.body: Statement | None = body

    def __repr__(self) -> str:
        parts = [f"TaskDecl({self.name!r}"]
        if self.is_automatic:
            parts.append("automatic")
        elif self.is_static:
            parts.append("static")
        parts.append(f"ports={len(self.ports)}")
        return ", ".join(parts) + ")"

    def _child_nodes(self) -> list[VerilogNode]:
        nodes: list[VerilogNode] = [*self.params, *self.ports]
        if self.body:
            nodes.append(self.body)
        nodes.extend(self.locals)
        return nodes

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["type"] = "TaskDecl"
        d["name"] = self.name
        d["is_automatic"] = self.is_automatic
        if self.is_static:
            d["is_static"] = True
        if self.ports:
            d["ports"] = [p.to_dict() for p in self.ports]
        if self.params:
            d["params"] = [p.to_dict() for p in self.params]
        if self.locals:
            d["locals"] = [v.to_dict() for v in self.locals]
        if self.body:
            d["body"] = self.body.to_dict()
        return d
