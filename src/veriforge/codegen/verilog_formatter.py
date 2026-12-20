"""Style-configurable Verilog formatter.

Provides :class:`VerilogFormatter` which converts model objects to Verilog
source text using the rules defined in a :class:`FormatStyle`.  Convenience
functions :func:`format_module` and :func:`format_design` are also exported.

Expression formatting is delegated to :func:`emit_expression` from the base
emitter — only structural / statement layout is style-dependent.
"""

from __future__ import annotations

from ..model.assignments import ContinuousAssign
from ..model.base import Comment, VerilogNode
from ..model.behavioral import AlwaysBlock, InitialBlock, SensitivityType
from ..model.design import Design, Module
from ..model.expressions import Range
from ..model.functions import FunctionDecl, TaskDecl
from ..model.generate import (
    GenerateBlock,
    GenerateCase,
    GenerateCaseItem,
    GenerateFor,
    GenerateIf,
    GenvarDecl,
)
from ..model.instances import DefParam, Instance, ParameterBinding, PortConnection
from ..model.nets import Net
from ..model.parameters import Parameter
from ..model.ports import Port, PortDirection
from ..model.assertions import ImmediateAssertion, ProceduralAssertion
from ..model.specify import SpecifyBlock
from ..model.statements import (
    WaitForkStatement,
    BlockingAssign,
    CaseItem,
    CaseStatement,
    DelayControl,
    DisableStatement,
    ProceduralContinuousAssign,
    EventControl,
    EventTrigger,
    ForeverLoop,
    ForLoop,
    IfStatement,
    NonblockingAssign,
    ParBlock,
    RepeatLoop,
    SeqBlock,
    SensitivityEdge,
    Statement,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
    DoWhileLoop,
    ForeachLoop,
)
from ..model.variables import Variable
from ..model.variables import INTEGER_ATOM_WIDTHS
from .format_style import FormatStyle
from .verilog_emitter import (
    qualifier_prefix,
    _emit_generate_block_item,
    _ends_with_open_if,
    _emit_import,
    _emit_localparam,
    _emit_net,
    _emit_parameter_port,
    _emit_port,
    _emit_statement,
    _emit_tf_locals,
    _emit_typedef,
    _emit_variable,
    _emit_local_variables,
    _inline_anonymous_types,
    _packages_in_dependency_order,
    ASSERTION_DECLARATIONS,
    delay_text,
    gate_strength_and_delay,
    emit_assertion_text,
    emit_expression,
    emit_interface,
    emit_intra_timing,
    emit_lhs,
    emit_name,
    emit_package,
    emit_primitive,
    foreach_header,
    function_header,
    generate_for_header,
    port_connection_texts,
    select_scope,
)


# ---------------------------------------------------------------------------
# Public convenience functions
# ---------------------------------------------------------------------------


# cm:35f82b
def format_design(
    design: Design, style: FormatStyle | None = None, *, emit_comments: bool = True, dialect: str | None = None
) -> str:
    """Format a full :class:`Design` as Verilog source text (*dialect*: "sv",
    the default, or "verilog2005" -- see `verilog_emitter.emit_module`)."""
    return VerilogFormatter(style).format_design(design, emit_comments=emit_comments, dialect=dialect)


def format_module(
    module: Module, style: FormatStyle | None = None, *, emit_comments: bool = True, dialect: str | None = None
) -> str:
    """Format a single :class:`Module` as Verilog source text (*dialect*: see
    `format_design`)."""
    return VerilogFormatter(style).format_module(module, emit_comments=emit_comments, dialect=dialect)


# ---------------------------------------------------------------------------
# Formatter class
# ---------------------------------------------------------------------------


class VerilogFormatter:
    """Emit Verilog source with configurable formatting style."""

    def __init__(self, style: FormatStyle | None = None) -> None:
        self.style = style or FormatStyle()
        self._ind = " " * self.style.indent_width
        self._comments = True  # toggled per format_* call

    # -- Top-level entry points ---------------------------------------------

    def format_design(self, design: Design, *, emit_comments: bool = True, dialect: str | None = None) -> str:
        self._comments = emit_comments
        # Packages and interfaces as `emit_design` writes them (they used to
        # be left out), packages first.
        packages = [(pkg.name, emit_package(pkg, indent=self._ind)) for pkg in design.packages]
        texts = [
            *_packages_in_dependency_order(packages),
            *(emit_primitive(prim, indent=self._ind) for prim in design.primitives),
            *(self.format_module(mod, emit_comments=emit_comments, dialect=dialect) for mod in design.modules),
            *(emit_interface(iface, indent=self._ind) for iface in design.interfaces),
        ]
        return "\n\n".join(texts) + "\n"

    def format_module(self, module: Module, *, emit_comments: bool = True, dialect: str | None = None) -> str:
        with select_scope(module, dialect):  # (selects of selects: verilog_emitter._legal_select)
            return self._format_module(module, emit_comments=emit_comments)

    def _format_module(self, module: Module, *, emit_comments: bool = True) -> str:  # noqa: PLR0912, PLR0915
        self._comments = emit_comments
        lines: list[str] = []
        ind = self._ind

        # Leading comments
        if self._comments:
            lines.extend(self._leading_comments(module))

        # Module header ---
        lifetime = f"{module.lifetime} " if module.lifetime else ""
        header = f"module {lifetime}{emit_name(module.name)}"

        # Parameter port list
        param_ports = [p for p in module.parameters if not p.is_local or p.in_port_list]
        if param_ports:
            header += " #("
            param_strs = [self._parameter_port(p) for p in param_ports]
            if len(param_strs) == 1:
                header += param_strs[0] + ")"
            else:
                header += "\n"
                for i, ps in enumerate(param_strs):
                    sep = "," if i < len(param_strs) - 1 else ""
                    header += f"{ind}{ps}{sep}\n"
                header += ")"

        # Port list
        if module.ports:
            header += " ("
            port_strs = self._format_port_strings(module.ports)
            has_extras = self._comments and any(p.comments for p in module.ports)
            has_attrs = any(p.attributes for p in module.ports)
            if self._ports_fit_one_line(port_strs) and not has_extras and not has_attrs:
                header += ", ".join(port_strs) + ");"
            else:
                header += "\n"
                for i, port in enumerate(module.ports):
                    if self._comments:
                        for lc in self._leading_comments(port, ind):
                            header += lc + "\n"
                    for attr_line in self._attributes(port, ind):
                        header += attr_line + "\n"
                    ps = port_strs[i]
                    sep = "," if i < len(module.ports) - 1 else ""
                    line = f"{ind}{ps}{sep}"
                    if self._comments:
                        trailing = self._trailing_comment(port)
                        if trailing:
                            line += f"  {trailing}"
                    header += line + "\n"
                header += ");"
        else:
            header += ";"

        lines.append(header)

        # Body declarations ---
        body: list[str] = []

        # Localparams
        for p in module.parameters:
            if p.is_local and not p.in_port_list:
                if self._comments:
                    body.extend(self._leading_comments(p, ind))
                item = self._localparam(p, ind)
                if self._comments:
                    t = self._trailing_comment(p)
                    if t:
                        item += f"  {t}"
                body.append(item)

        # Imports and typedefs (they used to be left out, and a typedef-typed
        # variable printed as `logic`)
        body.extend(_emit_import(imp, ind) for imp in module.imports)
        inline_types = _inline_anonymous_types(module, ind)
        body.extend(_emit_typedef(td, ind) for td in module.typedefs if td.name not in inline_types and not td.inline)

        # Nets
        for n in module.nets:
            if self._comments:
                body.extend(self._leading_comments(n, ind))
            body.extend(self._attributes(n, ind))
            item = self._net(n, ind)
            if self._comments:
                t = self._trailing_comment(n)
                if t:
                    item += f"  {t}"
            body.append(item)

        # Variables (skip output reg duplicates)
        port_reg_names = {p.name for p in module.ports if p.data_type == "reg" and p.direction == PortDirection.OUTPUT}
        for v in module.variables:
            if v.name in port_reg_names:
                continue
            if self._comments:
                body.extend(self._leading_comments(v, ind))
            body.extend(self._attributes(v, ind))
            item = _emit_variable(v, ind, type_text=inline_types.get(v.type_name or ""))
            if self._comments:
                t = self._trailing_comment(v)
                if t:
                    item += f"  {t}"
            body.append(item)

        # Property and sequence declarations, `default disable iff` (as written)
        body.extend(self._assertion_items(module, ind, declarations=True))

        # Continuous assigns
        for ca in module.continuous_assigns:
            if self._comments:
                body.extend(self._leading_comments(ca, ind))
            item = self._continuous_assign(ca, ind)
            if self._comments:
                t = self._trailing_comment(ca)
                if t:
                    item += f"  {t}"
            body.append(item)

        # Instances
        for inst in module.instances:
            if self._comments:
                body.extend(self._leading_comments(inst, ind))
            item = self._instance(inst, ind)
            if self._comments:
                t = self._trailing_comment(inst)
                if t:
                    item += f"  {t}"
            body.append(item)
        for dp in module.defparams:
            body.append(self._defparam(dp, ind))

        # Always blocks
        for ab in module.always_blocks:
            if self._comments:
                body.extend(self._leading_comments(ab, ind))
            body.append("")
            body.append(self._always_block(ab, ind))

        # Initial blocks
        for ib in module.initial_blocks:
            if self._comments:
                body.extend(self._leading_comments(ib, ind))
            body.append("")
            body.append(self._initial_block(ib, ind))

        # Functions
        for fn in module.functions:
            if self._comments:
                body.extend(self._leading_comments(fn, ind))
            body.append("")
            body.append(self._function_decl(fn, ind))

        # Tasks
        for tk in module.tasks:
            if self._comments:
                body.extend(self._leading_comments(tk, ind))
            body.append("")
            body.append(self._task_decl(tk, ind))

        # Generate
        for gb in module.generate_blocks:
            if self._comments:
                body.extend(self._leading_comments(gb, ind))
            body.append("")
            body.append(self._generate_construct(gb, ind))

        # Specify
        for sb in module.specify_blocks:
            if self._comments:
                body.extend(self._leading_comments(sb, ind))
            body.append("")
            body.append(self._specify_block(sb, ind))

        # Concurrent assertions (as written)
        body.extend(self._assertion_items(module, ind, declarations=False))

        if body:
            lines.append("")
            lines.extend(body)

        lines.append("")
        lines.append("endmodule")
        return "\n".join(lines)

    # -- Port formatting ----------------------------------------------------

    def _format_port_strings(self, ports: list[Port]) -> list[str]:
        """Return formatted port strings, optionally aligned."""
        if not self.style.align_ports:
            return [self._port_str(p) for p in ports]

        # Compute (prefix, name, default) tuples
        parts: list[tuple[str, str, str]] = []
        for p in ports:
            segs = [p.direction.value]
            if p.net_type:
                segs.append(p.net_type)
            if p.data_type:
                segs.append(p.data_type)
            if p.signed:
                segs.append("signed")
            if p.width:
                segs.append(self._range(p.width))
            prefix = " ".join(segs)
            default = f" = {emit_expression(p.default_value)}" if p.default_value else ""
            parts.append((prefix, p.name, default))

        max_pfx = max(len(pfx) for pfx, _, _ in parts)
        return [f"{pfx:<{max_pfx}} {name}{dflt}" for pfx, name, dflt in parts]

    _MAX_INLINE_PORTS = 3
    _MAX_PORT_STR_LEN = 30

    @staticmethod
    def _ports_fit_one_line(port_strs: list[str]) -> bool:
        return len(port_strs) <= VerilogFormatter._MAX_INLINE_PORTS and all(
            len(s) < VerilogFormatter._MAX_PORT_STR_LEN for s in port_strs
        )

    # -- begin/end core helper ----------------------------------------------

    def _controlled_body(self, control_line: str, body: Statement | None, ci: str) -> str:
        """Join *control_line* with its *body*, applying the begin/end style.

        For every style the statements inside a ``begin``/``end`` block are
        indented one level deeper than the control keyword.  Only the
        placement of ``begin`` and ``end`` differs:

        * **knr** — ``begin`` appended to *control_line*; ``end`` at *ci*.
        * **allman** — ``begin`` and ``end`` both at *ci + indent* (same column
          as the statements).
        * **gnu** — ``begin`` and ``end`` at *ci*; statements at *ci + indent*.
        """
        if body is None:
            return f"{control_line} ;"

        inner = ci + self._ind
        style = self.style.begin_end_style

        if isinstance(body, SeqBlock):
            name_sfx = f" : {body.name}" if body.name else ""
            stmts = self._block_lines(body, inner)

            if style == "knr":
                parts = [f"{control_line} begin{name_sfx}"]
                parts.extend(stmts)
                parts.append(f"{ci}end")
            elif style == "allman":
                parts = [control_line]
                parts.append(f"{inner}begin{name_sfx}")
                parts.extend(stmts)
                parts.append(f"{inner}end")
            else:  # gnu
                parts = [control_line]
                parts.append(f"{ci}begin{name_sfx}")
                parts.extend(stmts)
                parts.append(f"{ci}end")
            return "\n".join(parts)

        return f"{control_line}\n{self._stmt(body, inner)}"

    def _block_lines(self, block: SeqBlock, inner: str) -> list[str]:
        """A ``begin``/``end`` block's declarations and statements at *inner*
        (the declarations used to be left out)."""
        return [
            *_emit_local_variables(block.local_vars, inner),
            *(self._stmt(s, inner) for s in block.statements),
        ]

    def _end_indent(self, ci: str) -> str:
        """Return the indentation used for ``end`` at control indent *ci*."""
        if self.style.begin_end_style == "allman":
            return ci + self._ind
        return ci

    # -- Statement dispatch -------------------------------------------------

    def _stmt(self, stmt: Statement, ci: str) -> str:  # noqa: PLR0911, PLR0912
        """Format a statement at indentation *ci*."""
        if isinstance(stmt, (ImmediateAssertion, ProceduralAssertion)):
            return _emit_statement(stmt, self._ind, ci)
        if isinstance(stmt, SeqBlock):
            return self._seq_block(stmt, ci)
        if isinstance(stmt, ParBlock):
            return self._par_block(stmt, ci)
        if isinstance(stmt, BlockingAssign):
            return f"{ci}{emit_lhs(stmt.lhs)} = {emit_intra_timing(stmt)}{emit_expression(stmt.rhs)};"
        if isinstance(stmt, NonblockingAssign):
            return f"{ci}{emit_lhs(stmt.lhs)} <= {emit_intra_timing(stmt)}{emit_expression(stmt.rhs)};"
        if isinstance(stmt, IfStatement):
            return self._if_stmt(stmt, ci)
        if isinstance(stmt, CaseStatement):
            return self._case_stmt(stmt, ci)
        if isinstance(stmt, ForLoop):
            return self._for_loop(stmt, ci)
        if isinstance(stmt, WhileLoop):
            return self._while_loop(stmt, ci)
        if isinstance(stmt, ForeverLoop):
            return self._forever_loop(stmt, ci)
        if isinstance(stmt, DoWhileLoop):
            return self._do_while_loop(stmt, ci)
        if isinstance(stmt, ForeachLoop):
            return self._controlled_body(f"{ci}foreach ({foreach_header(stmt)})", stmt.body, ci)
        if isinstance(stmt, RepeatLoop):
            return self._repeat_loop(stmt, ci)
        if isinstance(stmt, SystemTaskCall):
            return self._system_task(stmt, ci)
        if isinstance(stmt, TaskEnable):
            return self._task_enable(stmt, ci)
        if isinstance(stmt, DelayControl):
            return self._delay_control(stmt, ci)
        if isinstance(stmt, EventControl):
            return self._event_control(stmt, ci)
        if isinstance(stmt, WaitStatement):
            return self._wait_stmt(stmt, ci)
        if isinstance(stmt, DisableStatement):
            return f"{ci}disable {stmt.target};"
        if isinstance(stmt, WaitForkStatement):
            return f"{ci}wait fork;"
        if isinstance(stmt, ProceduralContinuousAssign):
            rhs = "" if stmt.rhs is None else f" = {emit_expression(stmt.rhs)}"
            return f"{ci}{stmt.kind} {emit_expression(stmt.lhs)}{rhs};"
        if isinstance(stmt, EventTrigger):
            return f"{ci}-> {stmt.event};"
        # (Anything else as the emitter writes it: `return`, `break`, ... used
        # to be `/* unknown statement */`.)
        return _emit_statement(stmt, self._ind, ci)

    # -- Blocks -------------------------------------------------------------

    def _seq_block(self, block: SeqBlock, ci: str) -> str:
        """Format a standalone ``begin``/``end`` block."""
        inner = ci + self._ind
        name_sfx = f" : {block.name}" if block.name else ""
        lines = [f"{ci}begin{name_sfx}"]
        lines.extend(_emit_local_variables(block.local_vars, inner))  # (they used to be left out)
        for s in block.statements:
            lines.append(self._stmt(s, inner))
        lines.append(f"{ci}end")
        return "\n".join(lines)

    def _par_block(self, block: ParBlock, ci: str) -> str:
        inner = ci + self._ind
        name_sfx = f" : {block.name}" if block.name else ""
        lines = [f"{ci}fork{name_sfx}"]
        lines.extend(_emit_local_variables(block.local_vars, inner))
        for s in block.statements:
            lines.append(self._stmt(s, inner))
        lines.append(f"{ci}{block.join}")  # (`join_any`/`join_none` used to be `join`)
        return "\n".join(lines)

    # -- Control structures -------------------------------------------------

    def _if_stmt(self, stmt: IfStatement, ci: str) -> str:
        """Format ``if``/``else if``/``else`` with begin/end style."""
        style = self.style.begin_end_style
        inner = ci + self._ind
        lines: list[str] = []

        control = f"{ci}{qualifier_prefix(stmt)}if ({emit_expression(stmt.condition)})"

        # ---- Then branch ----
        then_body = stmt.then_body
        if stmt.else_body and _ends_with_open_if(then_body):
            # (`if (a) if (b) x; else y;` with the else the outer if's: in a
            # block, or the else would bind to the inner if, as the emitter does.)
            then_body = SeqBlock(statements=[then_body])  # type: ignore[list-item]
        then_is_block = isinstance(then_body, SeqBlock)

        if then_is_block:
            assert isinstance(then_body, SeqBlock)
            block = then_body
            name_sfx = f" : {block.name}" if block.name else ""
            stmts = self._block_lines(block, inner)

            if style == "knr":
                lines.append(f"{control} begin{name_sfx}")
            elif style == "allman":
                lines.append(control)
                lines.append(f"{inner}begin{name_sfx}")
            else:
                lines.append(control)
                lines.append(f"{ci}begin{name_sfx}")
            lines.extend(stmts)
            # end appended below (may merge with else)
        else:
            lines.append(control)
            # (A null then-branch, `if (c) ; else ...`, used to print nothing.)
            lines.append(self._stmt(then_body, inner) if then_body else f"{inner};")

        # ---- Else branch ----
        if stmt.else_body:
            end_ci = self._end_indent(ci)

            if then_is_block and style == "knr" and self.style.end_else_same_line:
                # "end else ..." on one line
                self._append_knr_end_else(lines, stmt.else_body, ci, inner, end_ci)
            else:
                if then_is_block:
                    lines.append(f"{end_ci}end")
                self._append_else(lines, stmt.else_body, ci, inner)
        elif then_is_block:
            lines.append(f"{self._end_indent(ci)}end")

        return "\n".join(lines)

    def _append_knr_end_else(
        self,
        lines: list[str],
        else_body: Statement,
        ci: str,
        inner: str,
        end_ci: str,
    ) -> None:
        """Append ``end else …`` on a single line (KNR only)."""
        if isinstance(else_body, IfStatement):
            nested = self._if_stmt(else_body, ci)
            first, *rest = nested.split("\n")
            lines.append(f"{end_ci}end else {first[len(ci) :]}")
            lines.extend(rest)
        elif isinstance(else_body, SeqBlock):
            name_sfx = f" : {else_body.name}" if else_body.name else ""
            lines.append(f"{end_ci}end else begin{name_sfx}")
            lines.extend(self._block_lines(else_body, inner))
            lines.append(f"{ci}end")
        else:
            lines.append(f"{end_ci}end else")
            lines.append(self._stmt(else_body, inner))

    def _append_else(self, lines: list[str], else_body: Statement, ci: str, inner: str) -> None:
        """Append ``else`` clause on separate line(s)."""
        if isinstance(else_body, IfStatement):
            nested = self._if_stmt(else_body, ci)
            first, *rest = nested.split("\n")
            lines.append(f"{ci}else {first[len(ci) :]}")
            lines.extend(rest)
        elif isinstance(else_body, SeqBlock):
            lines.append(self._controlled_body(f"{ci}else", else_body, ci))
        else:
            lines.append(f"{ci}else")
            lines.append(self._stmt(else_body, inner))

    def _case_stmt(self, stmt: CaseStatement, ci: str) -> str:
        inner = ci + self._ind
        lines = [f"{ci}{qualifier_prefix(stmt)}{stmt.case_type} ({emit_expression(stmt.expression)})"]
        for item in stmt.items:
            lines.append(self._case_item(item, inner))
        lines.append(f"{ci}endcase")
        return "\n".join(lines)

    def _case_item(self, item: CaseItem, ci: str) -> str:
        inner = ci + self._ind
        if item.is_default:
            label = f"{ci}default:"
        else:
            values = ", ".join(emit_expression(v) for v in item.values)
            label = f"{ci}{values}:"

        if not item.body:
            return f"{label} ;"

        if isinstance(item.body, SeqBlock):
            block = item.body
            name_sfx = f" : {block.name}" if block.name else ""
            style = self.style.begin_end_style
            stmts = self._block_lines(block, inner)

            if style == "knr":
                parts = [f"{label} begin{name_sfx}"]
                parts.extend(stmts)
                parts.append(f"{ci}end")
            elif style == "allman":
                parts = [label]
                parts.append(f"{inner}begin{name_sfx}")
                parts.extend(stmts)
                parts.append(f"{inner}end")
            else:
                parts = [label]
                parts.append(f"{ci}begin{name_sfx}")
                parts.extend(stmts)
                parts.append(f"{ci}end")
            return "\n".join(parts)

        # Single statement inline after label
        return f"{label} {self._stmt(item.body, '').lstrip()}"

    # -- Loops --------------------------------------------------------------

    def _for_loop(self, stmt: ForLoop, ci: str) -> str:
        init = f"{emit_lhs(stmt.init.lhs)} = {emit_expression(stmt.init.rhs)}"
        if stmt.declares_var:
            # `for (int i = ...)`: the loop's own variable. It used to be dropped,
            # so the loop used an outer `i` (or an undeclared one).
            init = f"{'int' if stmt.signed_var else 'int unsigned'} {init}"
        cond = emit_expression(stmt.condition)
        update = f"{emit_lhs(stmt.update.lhs)} = {emit_expression(stmt.update.rhs)}"
        return self._controlled_body(f"{ci}for ({init}; {cond}; {update})", stmt.body, ci)

    def _while_loop(self, stmt: WhileLoop, ci: str) -> str:
        return self._controlled_body(f"{ci}while ({emit_expression(stmt.condition)})", stmt.body, ci)

    def _do_while_loop(self, stmt: DoWhileLoop, ci: str) -> str:
        text = self._controlled_body(f"{ci}do", stmt.body, ci)
        cond = f"while ({emit_expression(stmt.condition)});"
        if text.endswith("end"):  # (`end while (c);`)
            return f"{text} {cond}"
        return f"{text}\n{ci}{cond}"

    def _forever_loop(self, stmt: ForeverLoop, ci: str) -> str:
        return self._controlled_body(f"{ci}forever", stmt.body, ci)

    def _repeat_loop(self, stmt: RepeatLoop, ci: str) -> str:
        return self._controlled_body(f"{ci}repeat ({emit_expression(stmt.count)})", stmt.body, ci)

    # -- Always / Initial ---------------------------------------------------

    def _always_block(self, ab: AlwaysBlock, ci: str) -> str:
        keyword = getattr(ab, "keyword", "always")
        control = f"{ci}{keyword}"
        if ab.sensitivity_list:
            control += f" @({self._sensitivity_list(ab.sensitivity_list)})"
        elif ab.sensitivity_type == SensitivityType.COMBINATIONAL and keyword == "always":
            control += " @(*)"
        return self._controlled_body(control, ab.body, ci)

    def _initial_block(self, ib: InitialBlock, ci: str) -> str:
        return self._controlled_body(f"{ci}initial", ib.body, ci)

    # -- Misc statements ----------------------------------------------------

    def _system_task(self, stmt: SystemTaskCall, ci: str) -> str:
        if stmt.arguments:
            args = ", ".join(emit_expression(a) for a in stmt.arguments)
            return f"{ci}{stmt.task_name}({args});"
        return f"{ci}{stmt.task_name};"

    def _task_enable(self, stmt: TaskEnable, ci: str) -> str:
        if stmt.arguments:
            args = ", ".join(emit_expression(a) for a in stmt.arguments)
            return f"{ci}{stmt.task_name}({args});"
        return f"{ci}{stmt.task_name};"

    def _delay_control(self, stmt: DelayControl, ci: str) -> str:
        result = f"{ci}#{delay_text(stmt.delay)} "
        if stmt.body:
            result += self._stmt(stmt.body, "").lstrip()
        else:
            result = result.rstrip() + ";"
        return result

    def _event_control(self, stmt: EventControl, ci: str) -> str:
        if stmt.events:
            result = f"{ci}@({self._sensitivity_list(stmt.events)}) "
        else:
            result = f"{ci}@(*) "
        if stmt.body:
            result += self._stmt(stmt.body, "").lstrip()
        else:
            result = result.rstrip() + ";"
        return result

    def _wait_stmt(self, stmt: WaitStatement, ci: str) -> str:
        result = f"{ci}wait ({emit_expression(stmt.condition)}) "
        if stmt.body:
            result += self._stmt(stmt.body, "").lstrip()
        else:
            result += ";"
        return result

    # -- Function / Task emission -------------------------------------------

    def _function_decl(self, fn: FunctionDecl, ci: str) -> str:
        inner = ci + self._ind
        # (The emitter's header: a `void`/typedef return type used to be dropped.)
        header = f"{ci}{function_header(fn)}"
        port_strs = [self._port_str(p) for p in fn.ports]
        lines = [f"{header} ({', '.join(port_strs)});"]
        lines.extend(_emit_tf_locals(fn.locals, inner))  # (they used to be left out)
        if fn.body:
            lines.append(self._stmt(fn.body, inner))
        lines.append(f"{ci}endfunction")
        return "\n".join(lines)

    def _task_decl(self, tk: TaskDecl, ci: str) -> str:
        inner = ci + self._ind
        parts = [f"{ci}task"]
        if tk.is_automatic:
            parts.append("automatic")
        elif tk.is_static:
            parts.append("static")
        parts.append(tk.name)

        lines: list[str] = []
        if tk.ports:
            port_strs = [self._port_str(p) for p in tk.ports]
            lines.append(f"{' '.join(parts)} ({', '.join(port_strs)});")
        else:
            lines.append(" ".join(parts) + ";")
        lines.extend(_emit_tf_locals(tk.locals, inner))

        if tk.body:
            lines.append(self._stmt(tk.body, inner))
        lines.append(f"{ci}endtask")
        return "\n".join(lines)

    # -- Generate constructs ------------------------------------------------

    def _generate_construct(self, gen: VerilogNode, ci: str) -> str:
        if isinstance(gen, GenvarDecl):
            return f"{ci}genvar {', '.join(gen.names)};"
        if isinstance(gen, GenerateFor):
            return self._generate_for(gen, ci)
        if isinstance(gen, GenerateIf):
            return self._generate_if(gen, ci)
        if isinstance(gen, GenerateCase):
            return self._generate_case(gen, ci)
        return f"{ci}/* unknown generate construct */;"

    def _generate_for(self, gen: GenerateFor, ci: str) -> str:
        # (The emitter's header: `i++` used to come out as `i`, `i += 2` as
        # `i = 2`, and `genvar` in the header was dropped.)
        control = f"{ci}for ({generate_for_header(gen)})"
        lines = [control]
        lines.append(self._generate_block(gen.body, ci))
        return "\n".join(lines)

    def _generate_if(self, gen: GenerateIf, ci: str) -> str:
        lines = [f"{ci}if ({emit_expression(gen.condition)})"]
        if gen.then_body:
            lines.append(self._generate_block(gen.then_body, ci))
        else:
            lines.append(f"{ci};")
        if gen.else_body:
            lines.append(f"{ci}else")
            lines.append(self._generate_block(gen.else_body, ci))
        return "\n".join(lines)

    def _generate_case(self, gen: GenerateCase, ci: str) -> str:
        inner = ci + self._ind
        lines = [f"{ci}case ({emit_expression(gen.expression)})"]
        for item in gen.items:
            lines.append(self._generate_case_item(item, inner))
        lines.append(f"{ci}endcase")
        return "\n".join(lines)

    def _generate_case_item(self, item: GenerateCaseItem, ci: str) -> str:
        if item.is_default:
            label = f"{ci}default:"
        else:
            values = ", ".join(emit_expression(v) for v in item.values)
            label = f"{ci}{values}:"
        if item.body:
            return f"{label} {self._generate_block(item.body, ci).lstrip()}"
        return f"{label} ;"

    def _generate_block(self, block: GenerateBlock, ci: str) -> str:
        inner = ci + self._ind
        if block.name or len(block.items) != 1:
            name_sfx = f" : {block.name}" if block.name else ""
            lines = [f"{ci}begin{name_sfx}"]
            for item in block.items:
                lines.append(self._generate_block_item(item, inner))
            lines.append(f"{ci}end")
            return "\n".join(lines)
        elif block.items:
            return self._generate_block_item(block.items[0], inner)
        return f"{ci};"

    def _generate_block_item(self, item: VerilogNode, ci: str) -> str:  # noqa: PLR0911
        if isinstance(item, Net):
            return self._net(item, ci)
        if isinstance(item, Variable):
            return self._variable(item, ci)
        if isinstance(item, ContinuousAssign):
            return self._continuous_assign(item, ci)
        if isinstance(item, Instance):
            return self._instance(item, ci)
        if isinstance(item, DefParam):
            return self._defparam(item, ci)
        if isinstance(item, Parameter):
            return self._localparam(item, ci)
        if isinstance(item, AlwaysBlock):
            return self._always_block(item, ci)
        if isinstance(item, InitialBlock):
            return self._initial_block(item, ci)
        if isinstance(item, (GenerateFor, GenerateIf, GenerateCase, GenvarDecl)):
            return self._generate_construct(item, ci)
        return _emit_generate_block_item(item, self._ind, ci)  # (functions, tasks, typedefs)

    # -- Specify block ------------------------------------------------------

    def _specify_block(self, sb: SpecifyBlock, ci: str) -> str:
        if sb.source_text:
            raw_lines = sb.source_text.splitlines()
            if not raw_lines:
                return f"{ci}specify\n{ci}endspecify"
            result_lines: list[str] = []
            for line in raw_lines:
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("specify") or stripped.startswith("endspecify"):
                    result_lines.append(f"{ci}{stripped}")
                else:
                    result_lines.append(f"{ci}  {stripped}")
            return "\n".join(result_lines)

        from lark import Token as LarkToken
        from lark import Tree as LarkTree

        def _gather_tokens(tree: LarkTree) -> list[str]:
            tokens: list[str] = []
            for child in tree.children:
                if isinstance(child, LarkToken):
                    tokens.append(str(child))
                elif isinstance(child, LarkTree):
                    tokens.extend(_gather_tokens(child))
            return tokens

        inner_parts: list[str] = []
        inner_indent = ci + "  "
        for child in sb.raw_tree.children:
            if isinstance(child, LarkToken):
                continue
            elif isinstance(child, LarkTree):
                tokens = _gather_tokens(child)
                if tokens:
                    inner_parts.append(f"{inner_indent}{' '.join(tokens)} ;")

        lines = [f"{ci}specify"]
        lines.extend(inner_parts)
        lines.append(f"{ci}endspecify")
        return "\n".join(lines)

    # -- Instance emission with column-limit wrapping -----------------------

    def _defparam(self, dp: DefParam, ci: str) -> str:
        return f"{ci}defparam {dp.path} = {self._expr(dp.value)};"

    def _instance(self, inst: Instance, ci: str) -> str:
        parts = [f"{ci}{emit_name(inst.module_name)}{gate_strength_and_delay(inst)}"]

        if inst.has_parameter_override:
            param_str = self._parameter_bindings(inst.parameter_bindings)
            parts.append(f" #({param_str})")

        if inst.instance_name:  # (a gate's may be left out)
            parts.append(f" {emit_name(inst.instance_name)}")
        if inst.instance_array:
            parts.append(f" {self._range(inst.instance_array)}")

        conn_str = self._port_connections(inst.port_connections)
        parts.append(f" ({conn_str});")

        one_line = "".join(parts)
        limit = self.style.column_limit

        if limit and len(one_line) > limit:
            return self._instance_wrapped(inst, ci)
        return one_line

    def _instance_wrapped(self, inst: Instance, ci: str) -> str:
        """Emit an instance with port connections on separate lines."""
        inner = ci + self._ind
        parts = [f"{ci}{emit_name(inst.module_name)}{gate_strength_and_delay(inst)}"]

        if inst.has_parameter_override:
            pb_strs = self._parameter_binding_list(inst.parameter_bindings)
            if len(pb_strs) > 1:
                parts.append(" #(\n")
                for i, pb in enumerate(pb_strs):
                    sep = "," if i < len(pb_strs) - 1 else ""
                    parts.append(f"{inner}{pb}{sep}\n")
                parts.append(")")
            elif len(pb_strs) == 1:
                parts.append(f" #({pb_strs[0]})")
            else:
                parts.append(" #()")

        if inst.instance_name:  # (a gate's may be left out)
            parts.append(f" {emit_name(inst.instance_name)}")
        if inst.instance_array:
            parts.append(f" {self._range(inst.instance_array)}")

        pc_strs = self._port_connection_list(inst.port_connections)
        parts.append(" (\n")
        for i, pc in enumerate(pc_strs):
            sep = "," if i < len(pc_strs) - 1 else ""
            parts.append(f"{inner}{pc}{sep}\n")
        parts.append(f"{ci});")

        return "".join(parts)

    # -- Simple declaration helpers (thin wrappers) -------------------------

    # (The declarations as the emitter writes them: the formatter's own
    # copies printed a typedef- or string-typed variable as `logic`, an `int
    # unsigned` as `int`, and dropped a parameter's unpacked dimensions.)

    @staticmethod
    def _port_str(port: Port) -> str:
        return _emit_port(port)

    @staticmethod
    def _range(r: Range) -> str:
        return f"[{emit_expression(r.msb)}:{emit_expression(r.lsb)}]"

    def _localparam(self, param: Parameter, ci: str) -> str:
        return _emit_localparam(param, ci)

    def _parameter_port(self, param: Parameter) -> str:
        return _emit_parameter_port(param)

    def _net(self, net: Net, ci: str) -> str:
        return _emit_net(net, ci)

    def _variable(self, var: Variable, ci: str) -> str:
        return _emit_variable(var, ci)

    def _continuous_assign(self, ca: ContinuousAssign, ci: str) -> str:
        strength = f"({', '.join(ca.strength)}) " if ca.strength else ""
        return f"{ci}assign {strength}{emit_lhs(ca.lhs)} = {emit_expression(ca.rhs)};"

    # -- Sensitivity / expression helpers -----------------------------------

    @staticmethod
    def _sensitivity_list(edges: list[SensitivityEdge]) -> str:
        parts: list[str] = []
        for edge in edges:
            if edge.edge == "level":
                parts.append(emit_expression(edge.signal))
            else:
                parts.append(f"{edge.edge} {emit_expression(edge.signal)}")
        return " or ".join(parts)

    @staticmethod
    def _expr(expr: object) -> str:
        """Shorthand for :func:`emit_expression`."""
        return emit_expression(expr)  # type: ignore[arg-type]

    # -- Comment / attribute helpers ----------------------------------------

    @staticmethod
    def _comment_text(c: Comment) -> str:
        if c.kind == "block":
            return f"/* {c.text} */"
        return f"// {c.text}"

    def _assertion_items(self, module: Module, ind: str, *, declarations: bool) -> list[str]:
        items = [a for a in module.assertions if (a.kind in ASSERTION_DECLARATIONS) == declarations]
        lines: list[str] = [""] if items else []
        for item in items:
            if self._comments:
                lines.extend(self._leading_comments(item, ind))
            lines.append(emit_assertion_text(item, ind))
        return lines

    def _leading_comments(self, node: VerilogNode, prefix: str = "") -> list[str]:
        result: list[str] = []
        for c in node.comments:
            if c.position == "leading":
                result.append(f"{prefix}{self._comment_text(c)}")
        return result

    def _trailing_comment(self, node: VerilogNode) -> str | None:
        for c in node.comments:
            if c.position == "trailing":
                return self._comment_text(c)
        return None

    @staticmethod
    def _attributes(node: VerilogNode, prefix: str = "") -> list[str]:
        if not node.attributes:
            return []
        parts: list[str] = []
        for k, v in node.attributes.items():
            if v is not None:
                parts.append(f'{k} = "{v}"')
            else:
                parts.append(k)
        return [f"{prefix}(* {', '.join(parts)} *)"]

    # -- Binding helpers ----------------------------------------------------

    @staticmethod
    def _parameter_bindings(bindings: list[ParameterBinding]) -> str:
        strs: list[str] = []
        for b in bindings:
            if b.name is not None:
                val = emit_expression(b.value) if b.value is not None else ""
                strs.append(f".{emit_name(b.name)}({val})")
            else:
                strs.append(emit_expression(b.value) if b.value is not None else "")
        return ", ".join(strs)

    @staticmethod
    def _parameter_binding_list(bindings: list[ParameterBinding]) -> list[str]:
        strs: list[str] = []
        for b in bindings:
            if b.name is not None:
                val = emit_expression(b.value) if b.value is not None else ""
                strs.append(f".{emit_name(b.name)}({val})")
            else:
                strs.append(emit_expression(b.value) if b.value is not None else "")
        return strs

    @staticmethod
    def _port_connections(connections: list[PortConnection]) -> str:
        return ", ".join(port_connection_texts(connections))

    @staticmethod
    def _port_connection_list(connections: list[PortConnection]) -> list[str]:
        return port_connection_texts(connections)
