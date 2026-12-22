"""Emit Verilog source code from semantic model objects.

This module provides `emit_design()` and `emit_module()` which convert
model objects back into syntactically valid Verilog source text.

Phase 1: structural elements (module, ports, parameters, nets, variables, comments).
Phase 2: instances, continuous assigns.
Phase 3: behavioral (always/initial blocks, statements).
Phase 5: functions, tasks, generate constructs, specify blocks.
"""

from __future__ import annotations

import copy
import itertools
import random
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ..model.assignments import ContinuousAssign
from ..model.base import Comment, VerilogNode
from ..model.behavioral import AlwaysBlock, FinalBlock, InitialBlock, SensitivityType
from ..model.design import Design, Module
from ..model.expressions import (
    time_value_text,
    AssignExpr,
    AssignmentPattern,
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    Mintypmax,
    PartSelect,
    Range,
    RangeSelect,
    Replication,
    WidthCast,
    StreamingConcatenation,
    StringLiteral,
    encode_string_escapes,
    EmptyArgument,
    TernaryOp,
    UnaryOp,
)
from ..model.functions import FunctionDecl, TaskDecl
from ..model.generate import (
    GenerateBlock,
    GenerateCase,
    GenerateCaseItem,
    GenerateFor,
    GenerateIf,
    GenvarDecl,
)
from ..model.instances import WILDCARD_PORT, DefParam, Instance, ParameterBinding, PortConnection
from ..model.assertions import AssertionItem, ImmediateAssertion, ProceduralAssertion
from ..model.specify import SpecifyBlock
from ..model.sv_types import EnumType, StructType, TypedefDecl, UnionType
from ..model.interface import Interface, Modport
from ..model.package import UNIT_PACKAGE, ImportDecl, Package
from ..model.primitives import Primitive
from ..model.nets import Net
from ..model.parameters import Parameter
from ..model.ports import Port, PortDirection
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
    ElaborationTask,
    TaskEnable,
    WaitStatement,
    WhileLoop,
    DoWhileLoop,
    ForeachLoop,
    ReturnStatement,
    BreakStatement,
    ContinueStatement,
)
from ..model.variables import INTEGER_ATOM_WIDTHS, SIGNED_KINDS, Variable, VariableKind


@dataclass
class EmitStyle:
    """Alternative spellings of the same model, for fuzzing the parser
    (`veriforge.fuzz`: emit both ways, the parsed results must agree). The
    canonical emitter only ever prints one spelling of each construct, so a
    form like a function's old-style scalar `input j;` -- which the parser
    took for a local variable -- was never exercised."""

    old_style_ports: bool = False  # module/function/task ports declared in the body
    star_paren: bool = True  # `@(*)` (else `@*`)
    sensitivity_comma: bool = False  # `@(a, b)` (else `@(a or b)`)
    extra_parens: bool = False  # parenthesize every binary/ternary operand
    literal_rng: random.Random | None = None  # re-spell literals (base, `_`, case)
    positional_connections: bool = False  # instance ports/parameters by position (needs linked instances)
    else_begin_if: bool = False  # `else begin if ... end` (else `else if`)
    named_blocks: bool = False  # label every unnamed `begin` (`begin : vfbN`)
    generate_region: bool = False  # wrap a module's generate constructs in `generate`/`endgenerate`
    net_decl_assign: bool = False  # `wire w = e;` for a net's only `assign w = e;`
    for_var_outside: bool = False  # `begin int i; for (i = 0; ...) ... end` (else `for (int i = 0; ...)`)
    case_rng: random.Random | None = None  # merge equal-bodied case items, add unreachable values
    split_case_items: bool = False  # `a: s; b: s;` for `a, b: s;` (before any case_rng merging)
    genvar_outside: bool = False  # `genvar g; for (g = 0; ...)` (else `for (genvar g = 0; ...)`)
    _block_ids: Iterator[int] = field(default_factory=itertools.count, repr=False)


_STYLE: ContextVar[EmitStyle | None] = ContextVar("verilog_emit_style", default=None)
_CANONICAL = EmitStyle()


def _style() -> EmitStyle:
    return _STYLE.get() or _CANONICAL


@contextmanager
def emit_style(style: EmitStyle) -> Iterator[None]:
    """Emit with *style* inside the ``with`` block."""
    token = _STYLE.set(style)
    try:
        yield
    finally:
        _STYLE.reset(token)


DIALECTS = ("sv", "verilog2005")


@dataclass(frozen=True)
class _Scope:
    """What the emitter knows about the module being emitted: its array
    names (a select of a select is legal on those -- `m[i][j]`), and every
    declaration by name (operand widths for Verilog-2005 casts)."""

    arrays: frozenset[str]
    decls: dict[str, object]


_SCOPE: ContextVar[_Scope | None] = ContextVar("verilog_emit_scope", default=None)
_DIALECT: ContextVar[str] = ContextVar("verilog_emit_dialect", default="sv")
# Emitting an assignment target: selects are written as they are. The
# "select of an expression as a shift" rewrite (`_legal_select`) is a value,
# not an lvalue -- `m[2*i+1][1] = x` of an array declared in a generate block
# became `1'(m[2*i+1] >> 1) = x`, which doesn't parse (ibex_alu).
_LHS: ContextVar[bool] = ContextVar("verilog_emit_lhs", default=False)


def emit_lhs(expr: Expression) -> str:
    """`emit_expression` for an assignment target (see `_LHS`)."""
    token = _LHS.set(True)
    try:
        return emit_expression(expr)
    finally:
        _LHS.reset(token)


@contextmanager
def select_scope(module: Module, dialect: str | None = None) -> Iterator[None]:
    """Emit expressions inside *module* knowing its declarations (and, with
    *dialect*, for that language: "sv" or "verilog2005")."""
    if dialect is not None and dialect not in DIALECTS:
        raise ValueError(f"unknown dialect {dialect!r}: use one of {DIALECTS}")
    decls: list = [*module.ports, *module.nets, *module.variables]
    subs: list = [*module.functions, *module.tasks]
    for sub in subs:
        decls.extend([*sub.ports, *getattr(sub, "locals", ()), *getattr(sub, "local_vars", ())])
    arrays = frozenset(
        d.name
        for d in decls
        if getattr(d, "dimensions", None) or getattr(d, "type_name", None)  # (a typedef may be packed multi-dim)
    )
    token = _SCOPE.set(_Scope(arrays, {d.name: d for d in decls}))
    dialect_token = _DIALECT.set(dialect) if dialect is not None else None
    try:
        yield
    finally:
        _SCOPE.reset(token)
        if dialect_token is not None:
            _DIALECT.reset(dialect_token)


def emit_design(design: Design, *, indent: str = "    ", emit_comments: bool = True, dialect: str | None = None) -> str:
    """Emit a full Design as Verilog source text.

    Args:
        design: The Design model to emit.
        indent: Indentation string (default 4 spaces).
        emit_comments: Whether to include comments in output.
        dialect: "sv" (the default) or "verilog2005" (see `emit_module`).

    Returns:
        Complete Verilog source text.
    """
    # Packages first, each after the packages it uses: a package must be
    # declared before a module, interface or package refers to it (Icarus
    # rejected emitted ibex, whose package came after the modules).
    texts = _packages_in_dependency_order([(pkg.name, emit_package(pkg, indent=indent)) for pkg in design.packages])
    texts.extend(emit_primitive(prim, indent=indent) for prim in design.primitives)  # (were dropped)
    last: tuple[int, int] | None = None
    for each in [*design.modules, *design.interfaces]:
        if isinstance(each, Interface):
            text = emit_interface(each, indent=indent)
        else:
            text = emit_module(each, indent=indent, emit_comments=emit_comments, dialect=dialect)
        if each.timescale is not None and each.timescale != last:
            # (Each module's time unit; `timescale used to be dropped.)
            text = f"`timescale {time_value_text(each.timescale[0])} / {time_value_text(each.timescale[1])}\n{text}"
            last = each.timescale
        texts.append(text)
    return "\n\n".join(texts) + "\n"


def emit_primitive(prim: Primitive, *, indent: str = "    ") -> str:
    """A user-defined primitive's declaration, its table columns aligned."""
    output, inputs = prim.ports[0], prim.inputs
    lines = [f"primitive {prim.name} ({', '.join(prim.ports)});", f"{indent}output {output};"]
    if prim.sequential:
        lines.append(f"{indent}reg {output};")
    lines.append(f"{indent}input {', '.join(inputs)};")
    if prim.initial is not None:
        lines.append(f"{indent}initial {output} = 1'b{prim.initial};")
    lines.append(f"{indent}table")
    widths = [max([len(r.inputs[k]) for r in prim.rows if len(r.inputs) > k] or [1]) for k in range(len(inputs))]
    for row in prim.rows:
        columns = [" ".join(s.ljust(w) for s, w in zip(row.inputs, widths, strict=False)), row.output]
        if row.current is not None:
            columns.insert(1, row.current)
        lines.append(f"{indent * 2}{' : '.join(columns)};")
    lines.extend([f"{indent}endtable", "endprimitive"])
    return "\n".join(lines)


def _packages_in_dependency_order(packages: list[tuple[str, str]]) -> list[str]:
    """Emitted package texts, each after the packages its text names
    (``import q::*;``, ``q::T``); otherwise in the design's order."""
    names = {name for name, _ in packages}
    deps = {
        name: {m for m in re.findall(r"\b([A-Za-z_]\w*)\s*::", text) if m in names and m != name}
        for name, text in packages
    }
    out: list[str] = []
    done: set[str] = set()
    visiting: set[str] = set()
    by_name = dict(packages)

    def visit(name: str) -> None:
        if name in done or name in visiting:
            return  # (a cycle: left in the design's order)
        visiting.add(name)
        for dep in sorted(deps[name], key=list(by_name).index):
            visit(dep)
        visiting.discard(name)
        done.add(name)
        out.append(by_name[name])

    for name, _ in packages:
        visit(name)
    return out


def emit_module(
    module: Module, *, indent: str = "    ", emit_comments: bool = True, dialect: str | None = None
) -> str:  # cm:b7a6d5
    """Emit a Module as Verilog source text.

    Args:
        module: The Module model to emit.
        indent: Indentation string (default 4 spaces).
        emit_comments: Whether to include comments in output.
        dialect: "sv" (the default) or "verilog2005". In Verilog-2005 the
            constructs the emitter writes itself -- a select of an
            expression, and a size cast `N'(x)` (the DSL's `cast()`) --
            take Verilog-2005 forms; SystemVerilog constructs that are in
            the model itself (`logic`, `always_comb`, ...) are emitted as
            they are.

    Returns:
        Verilog module declaration text.
    """
    with select_scope(module, dialect):
        return _emit_module(module, indent=indent, emit_comments=emit_comments)


def _emit_module(module: Module, *, indent: str, emit_comments: bool) -> str:  # noqa: PLR0912, PLR0915
    lines: list[str] = []

    # Leading comments on the module itself
    if emit_comments:
        lines.extend(_emit_leading_comments(module))

    # Module header
    keyword = "interface" if isinstance(module, Interface) else "module"
    lifetime = f"{module.lifetime} " if getattr(module, "lifetime", None) else ""
    header = f"{keyword} {lifetime}{emit_name(module.name)}"

    # Parameter port list
    param_ports = [p for p in module.parameters if not p.is_local or p.in_port_list]
    if param_ports:
        header += " #("
        param_strs = [_emit_parameter_port(p) for p in param_ports]
        if len(param_strs) == 1:
            header += param_strs[0] + ")"
        else:
            header += "\n"
            for i, ps in enumerate(param_strs):
                sep = "," if i < len(param_strs) - 1 else ""
                header += f"{indent}{ps}{sep}\n"
            header += ")"

    # Port list
    old_style = _style().old_style_ports and module.ports and not any(p.default_value for p in module.ports)
    # (`module id(a, a);`: a name listed twice only has a non-ANSI form.)
    unique_ports = list({p.name: p for p in module.ports}.values())
    old_style = old_style or len(unique_ports) < len(module.ports)
    slots = module.port_expressions
    if slots:
        # (Port expressions, `m(d[7:0], , .B(A[2:1]))`: the header as written,
        # every real port declared in the body.)
        texts = []
        for name, expr in slots.items():
            if expr is None:
                texts.append("")
            elif isinstance(expr, Identifier) and expr.name == name:
                texts.append(name)
            else:
                texts.append(
                    emit_expression(expr) if name.startswith("__vf_port") else f".{name}({emit_expression(expr)})"
                )
        header += " (" + ", ".join(texts) + ");"
    elif old_style:
        header += " (" + ", ".join(p.name for p in module.ports) + ");"
    elif module.ports:
        header += " ("
        port_strs = [_emit_port(p) for p in module.ports]
        has_port_extras = emit_comments and any(p.comments for p in module.ports)
        has_port_attrs = any(p.attributes for p in module.ports)
        if _ports_fit_one_line(port_strs) and not has_port_extras and not has_port_attrs:
            header += ", ".join(port_strs) + ");"
        else:
            header += "\n"
            for i, port in enumerate(module.ports):
                if emit_comments:
                    for lc in _emit_leading_comments(port, indent):
                        header += lc + "\n"
                for attr_line in _emit_attributes(port, indent):
                    header += attr_line + "\n"
                ps = _emit_port(port)
                sep = "," if i < len(module.ports) - 1 else ""
                line = f"{indent}{ps}{sep}"
                if emit_comments:
                    trailing = _get_trailing_comment_text(port)
                    if trailing:
                        line += f"  {trailing}"
                header += line + "\n"
            header += ");"
    else:
        header += ";"

    lines.append(header)

    # Body declarations
    body_items: list[str] = []
    if slots:
        stubs = {n for n, e in slots.items() if not (isinstance(e, Identifier) and e.name == n)}
        body_items.extend(f"{indent}{_emit_port(p)};" for p in module.ports if p.name not in stubs)
    elif old_style:
        body_items.extend(f"{indent}{_emit_port(p)};" for p in unique_ports)

    # Localparams (from parameter list with is_local=True)
    for p in module.parameters:
        if p.is_local and not p.in_port_list and not p.in_specify:  # (a specify block's: with its text)
            if emit_comments:
                body_items.extend(_emit_leading_comments(p, indent))
            item = _emit_localparam(p, indent)
            if emit_comments:
                trailing = _get_trailing_comment_text(p)
                if trailing:
                    item += f"  {trailing}"
            body_items.append(item)

    # Imports
    for imp in module.imports:
        body_items.append(_emit_import(imp, indent))

    # Typedefs
    inline_types = _inline_anonymous_types(module, indent)
    for td in module.typedefs:
        if td.name not in inline_types and not td.inline:  # (a local's: printed at its declaration)
            body_items.append(_emit_typedef(td, indent))

    # Nets
    folded = _net_decl_assigns(module) if _style().net_decl_assign else {}
    for n in module.nets:
        if n.name in folded:
            continue  # (declared where its assign was)
        if emit_comments:
            body_items.extend(_emit_leading_comments(n, indent))
        body_items.extend(_emit_attributes(n, indent))
        item = _emit_net(n, indent)
        if emit_comments:
            trailing = _get_trailing_comment_text(n)
            if trailing:
                item += f"  {trailing}"
        body_items.append(item)

    # Variables — skip those already declared as ``output reg`` ports
    _port_reg_names = {p.name for p in module.ports if p.data_type == "reg" and p.direction == PortDirection.OUTPUT}
    for v in module.variables:
        if v.name in _port_reg_names:
            continue
        if emit_comments:
            body_items.extend(_emit_leading_comments(v, indent))
        body_items.extend(_emit_attributes(v, indent))
        item = _emit_variable(v, indent, type_text=inline_types.get(v.type_name or ""))
        if emit_comments:
            trailing = _get_trailing_comment_text(v)
            if trailing:
                item += f"  {trailing}"
        body_items.append(item)

    # Property and sequence declarations, `default disable iff` (as written)
    body_items.extend(_emit_assertion_items(module, indent, emit_comments, declarations=True))

    # Continuous assigns
    folded_ids = {id(ca): net for net, ca in folded.values()}
    for ca in module.continuous_assigns:
        if id(ca) in folded_ids:
            body_items.append(_emit_net(folded_ids[id(ca)], indent, ca.rhs))
            continue
        if emit_comments:
            body_items.extend(_emit_leading_comments(ca, indent))
        item = _emit_continuous_assign(ca, indent)
        if emit_comments:
            trailing = _get_trailing_comment_text(ca)
            if trailing:
                item += f"  {trailing}"
        body_items.append(item)

    # Instances
    for inst in module.instances:
        if emit_comments:
            body_items.extend(_emit_leading_comments(inst, indent))
        item = _emit_instance(inst, indent)
        if emit_comments:
            trailing = _get_trailing_comment_text(inst)
            if trailing:
                item += f"  {trailing}"
        body_items.append(item)
    for dp in module.defparams:
        body_items.append(_emit_defparam(dp, indent))

    # Always blocks
    for ab in module.always_blocks:
        if emit_comments:
            body_items.extend(_emit_leading_comments(ab, indent))
        body_items.append("")  # blank line before always
        body_items.append(_emit_always_block(ab, indent, indent))

    # Initial blocks
    for ib in module.initial_blocks:
        if emit_comments:
            body_items.extend(_emit_leading_comments(ib, indent))
        body_items.append("")  # blank line before initial
        body_items.append(_emit_initial_block(ib, indent, indent))

    # Functions
    for fn in module.functions:
        if emit_comments:
            body_items.extend(_emit_leading_comments(fn, indent))
        body_items.append("")  # blank line before function
        body_items.append(_emit_function_decl(fn, indent, indent))

    # Tasks
    for tk in module.tasks:
        if emit_comments:
            body_items.extend(_emit_leading_comments(tk, indent))
        body_items.append("")  # blank line before task
        body_items.append(_emit_task_decl(tk, indent, indent))

    # Generate constructs
    region = _style().generate_region and module.generate_blocks
    if region:
        body_items.append("")
        body_items.append(f"{indent}generate")
    module_names = {p.name for p in module.ports} | {p.name for p in module.parameters}
    module_names |= {n.name for n in module.nets} | {v.name for v in module.variables}
    genvars = _GenvarScope(module.generate_blocks, module_names)
    for gb in module.generate_blocks:
        if emit_comments:
            body_items.extend(_emit_leading_comments(gb, indent))
        body_items.append("")  # blank line before generate
        body_items.extend(genvars.declare(gb, indent))
        body_items.append(_emit_generate_construct(gb, indent, indent, hoisted=genvars.hoisted))
    if region:
        body_items.append(f"{indent}endgenerate")

    # Specify blocks
    for sb in module.specify_blocks:
        if emit_comments:
            body_items.extend(_emit_leading_comments(sb, indent))
        body_items.append("")  # blank line before specify
        body_items.append(_emit_specify_block(sb, indent))

    # Concurrent assertions (as written)
    body_items.extend(_emit_assertion_items(module, indent, emit_comments, declarations=False))

    if isinstance(module, Interface):
        if module.modports:
            body_items.append("")
        body_items.extend(_emit_modport(mp, indent) for mp in module.modports)

    if body_items:
        lines.append("")
        lines.extend(body_items)

    # Endmodule
    lines.append("")
    lines.append(f"end{keyword}")

    return "\n".join(lines)


_MAX_INLINE_PORTS = 3
_MAX_PORT_STR_LEN = 30


def _ports_fit_one_line(port_strs: list[str]) -> bool:
    """Check if ports can be emitted on a single line."""
    return len(port_strs) <= _MAX_INLINE_PORTS and all(len(s) < _MAX_PORT_STR_LEN for s in port_strs)


# ---- Comment helpers ----


def _emit_comment(comment: Comment) -> str:
    """Emit a single comment as Verilog text."""
    if comment.kind == "block":
        return f"/* {comment.text} */"
    return f"// {comment.text}"


def _emit_leading_comments(node: VerilogNode, prefix: str = "") -> list[str]:
    """Emit leading comments for a node as separate lines."""
    result: list[str] = []
    for c in node.comments:
        if c.position == "leading":
            result.append(f"{prefix}{_emit_comment(c)}")
    return result


def _get_trailing_comment_text(node: VerilogNode) -> str | None:
    """Get the first trailing comment text for a node, or None."""
    for c in node.comments:
        if c.position == "trailing":
            return _emit_comment(c)
    return None


def _emit_attributes(node: VerilogNode, prefix: str = "") -> list[str]:
    """Emit Verilog attributes ``(* key = "val" *)`` for a node."""
    if not node.attributes:
        return []
    parts: list[str] = []
    for k, v in node.attributes.items():
        if v is not None:
            parts.append(f'{k} = "{v}"')
        else:
            parts.append(k)
    return [f"{prefix}(* {', '.join(parts)} *)"]


def emit_interface(iface: Interface, *, indent: str = "    ", emit_comments: bool = True) -> str:
    """Emit an Interface as Verilog source text: a module's items (it is
    one) under ``interface``/``endinterface``, then its modports."""
    with select_scope(iface, "sv"):
        return _emit_module(iface, indent=indent, emit_comments=emit_comments)


def _emit_modport(mp: Modport, indent: str) -> str:
    """Emit a modport declaration."""
    port_strs = [f"{p.direction.value} {p.name}" for p in mp.ports]
    return f"{indent}modport {mp.name}({', '.join(port_strs)});"


def emit_package(pkg: Package, *, indent: str = "    ") -> str:
    """Emit a Package as Verilog source text (the compilation-unit
    `UNIT_PACKAGE`: its items alone, at the top level)."""
    unit = pkg.name == UNIT_PACKAGE
    item_indent = "" if unit else indent
    lines: list[str] = []
    lines.append(f"package {pkg.name};")

    # Items in source order where the parser recorded it (a typedef may use
    # a parameter and a parameter a typedef: ibex_pkg's `pmp_cfg_t` uses
    # PMP_MAX_REGIONS and `PmpCfgRst` is a `pmp_cfg_t`); items without a
    # source line (built in Python) keep the order imports, parameters,
    # localparams, typedefs, functions, tasks.
    items: list[tuple[int, int, list[str]]] = []
    for imp in pkg.imports:
        items.append((_source_line(imp), len(items), [_emit_import(imp, item_indent)]))
    for prm in (*(q for q in pkg.parameters if not q.is_local), *(q for q in pkg.parameters if q.is_local)):
        text = _emit_localparam(prm, item_indent) if prm.is_local else _emit_parameter_body(prm, item_indent)
        items.append((_source_line(prm), len(items), [text]))
    for td in pkg.typedefs:
        if not td.inline:  # (printed where it is declared)
            items.append((_source_line(td), len(items), [_emit_typedef(td, item_indent)]))
    for fn in pkg.functions:
        items.append((_source_line(fn), len(items), ["", _emit_function_decl(fn, indent, item_indent)]))
    for tk in pkg.tasks:
        items.append((_source_line(tk), len(items), ["", _emit_task_decl(tk, indent, item_indent)]))
    if all(line for line, _, _ in items):
        items.sort()
    body = [text for _, _, texts in items for text in texts]
    if unit:
        return "\n".join(body).strip("\n")

    if body:
        lines.append("")
        lines.extend(body)

    lines.append("")
    lines.append("endpackage")
    return "\n".join(lines)


def _source_line(node) -> int:
    """*node*'s source line, 0 when it has none."""
    loc = getattr(node, "loc", None)
    return getattr(loc, "line", 0) or 0


def _emit_import(imp: ImportDecl, indent: str) -> str:
    """Emit an import declaration."""
    return f"{indent}import {imp.package_name}::{imp.item_name};"


def _parameter_type_parts(param: Parameter) -> list[str]:
    """``int unsigned``, ``logic signed [7:0]``, ...: a parameter's type (an
    integer atom type is signed unless ``unsigned``, as for ports)."""
    parts = [param.param_type] if param.param_type else []
    if param.param_type in INTEGER_ATOM_WIDTHS:
        if not param.signed:
            parts.append("unsigned")
    elif param.signed:
        parts.append("signed")
    if param.width and param.param_type not in INTEGER_ATOM_WIDTHS:
        parts.append(_emit_range(param.width))
    return parts


def _emit_parameter_body(param: Parameter, indent: str) -> str:
    """Emit a parameter declaration in a body (not port list)."""
    parts = [f"{indent}parameter"]
    parts.extend(_parameter_type_parts(param))
    parts.append(emit_name(param.name) + _emit_unpacked_dims(param.dimensions))
    if param.default_value:
        parts.append("=")
        parts.append(emit_expression(param.default_value))
    return " ".join(parts) + ";"


def _emit_parameter_port(param: Parameter) -> str:
    """Emit a parameter in a parameter port list."""
    parts = ["localparam" if param.is_local else "parameter"]
    parts.extend(_parameter_type_parts(param))
    parts.append(emit_name(param.name) + _emit_unpacked_dims(param.dimensions))
    if param.default_value:
        parts.append("=")
        parts.append(emit_expression(param.default_value))
    return " ".join(parts)


def _emit_localparam(param: Parameter, indent: str) -> str:
    """Emit a localparam (or specparam) declaration as a body statement."""
    parts = [f"{indent}{'specparam' if param.is_specparam else 'localparam'}"]
    parts.extend(_parameter_type_parts(param))
    parts.append(emit_name(param.name) + _emit_unpacked_dims(param.dimensions))
    if param.default_value:
        parts.append("=")
        parts.append(emit_expression(param.default_value))
    return " ".join(parts) + ";"


def _emit_typedef(td: TypedefDecl, indent: str) -> str:
    """Emit a typedef declaration."""
    if td.enum_type is not None:
        return f"{indent}typedef {_emit_enum_type(td.enum_type)} {td.name};"
    if td.struct_type is not None:
        return f"{indent}typedef {_emit_struct_or_union_type(td.struct_type, 'struct', indent)} {td.name};"
    if td.union_type is not None:
        return f"{indent}typedef {_emit_struct_or_union_type(td.union_type, 'union', indent)} {td.name};"
    if td.type_ref is not None:
        # (`dimensions` follow a type's name; a vector's are in its type_ref)
        packed = "".join(_emit_range(r) for r in td.dimensions) if td.width is None else ""
        unpacked = "".join(f" {_emit_range(r)}" for r in td.unpacked_dimensions)
        return f"{indent}typedef {td.type_ref}{' ' + packed if packed else ''} {td.name}{unpacked};"
    return f"{indent}typedef {td.name};"


def _emit_struct_or_union_type(st: StructType | UnionType, keyword: str, indent: str) -> str:
    """Emit a struct or union type specifier."""
    parts = [keyword]
    if st.packed:
        parts.append("packed")
    if st.signed:
        parts.append("signed")

    inner_indent = indent + "    "
    field_lines: list[str] = []
    for i, f in enumerate(st.fields):
        if f.anonymous_type is not None:
            # (an anonymous member type, printed once for the members sharing it)
            if i and st.fields[i - 1].anonymous_type is f.anonymous_type:
                field_lines[-1] = f"{field_lines[-1][:-1]}, {f.name};"
            else:
                field_lines.append(f"{inner_indent}{_anonymous_type_text(f.anonymous_type, inner_indent)} {f.name};")
            continue
        field_parts = [f.data_type]
        if f.data_type in INTEGER_ATOM_WIDTHS:
            if not f.signed:
                field_parts.append("unsigned")  # (`int` alone is signed)
        else:
            if f.signed:
                field_parts.append("signed")
            ranges = [*getattr(f, "dimensions", []), *([f.width] if f.width else [])]
            if ranges:
                field_parts.append("".join(_emit_range(r) for r in ranges))
        field_parts.append(f.name)
        field_lines.append(f"{inner_indent}{' '.join(field_parts)};")

    header = " ".join(parts) + " {"
    return header + "\n" + "\n".join(field_lines) + "\n" + indent + "}"


def _emit_enum_type(et: EnumType) -> str:
    """Emit an enum type specifier."""
    parts = ["enum"]

    # Base type and optional width
    if et.base_type:
        bt = et.base_type
        if et.base_type in INTEGER_ATOM_WIDTHS:
            if not et.signed:
                bt += " unsigned"  # (`int` alone is signed)
        else:
            if et.signed:
                bt += " signed"
            if et.width:
                bt += " " + _emit_range(et.width)
        parts.append(bt)
    elif et.signed:
        parts.append("signed")

    # Members
    member_strs: list[str] = []
    for m in et.members:
        if m.value is not None:
            member_strs.append(f"{m.name} = {emit_expression(m.value)}")
        else:
            member_strs.append(m.name)
    parts.append("{" + ", ".join(member_strs) + "}")

    return " ".join(parts)


def _emit_port(port: Port) -> str:
    """Emit a port declaration."""
    if port.interface_name:  # (`handshake.src inf`)
        header = port.interface_name + (f".{port.modport_name}" if port.modport_name else "")
        return " ".join([header, emit_name(port.name), *(_emit_range(d) for d in port.dimensions)])
    parts = [port.direction.value]
    if port.net_type:
        parts.append(port.net_type)
    if port.data_type:
        parts.append(port.data_type)
    if port.data_type in INTEGER_ATOM_WIDTHS:
        # `byte`/`int`/...: fixed width, signed unless `unsigned`.
        if not port.signed:
            parts.append("unsigned")
    elif port.data_type == "time":
        if port.signed:
            parts.append("signed")  # (`time`: 64 bits, unsigned by default; no range)
    else:
        if port.signed:
            parts.append("signed")
        if port.width:
            parts.append("".join(_emit_range(d) for d in [*split_dimensions(port)[0], port.width]))
        elif split_dimensions(port)[0]:  # (`input w [1:0] p`)
            parts.append("".join(_emit_range(d) for d in split_dimensions(port)[0]))
    parts.append(emit_name(port.name))
    for dim in split_dimensions(port)[1]:  # (port dimensions used to be dropped)
        parts.append(_emit_range(dim))
    if port.default_value:
        parts.append("=")
        parts.append(emit_expression(port.default_value))
    return " ".join(parts)


def _net_decl_assigns(module: Module) -> dict[str, tuple[Net, ContinuousAssign]]:
    """The nets declared with a declaration assignment instead of their
    `assign w = e;` (`EmitStyle.net_decl_assign`): the net's only continuous
    assign, whose RHS reads only names declared before it -- the declaration
    goes where the assign was, after the other declarations (Icarus rejects
    a declaration assignment reading a later-declared reg)."""
    nets = {n.name: n for n in module.nets if not n.dimensions and n.initial_value is None}
    counts = Counter(ca.lhs.name for ca in module.continuous_assigns if isinstance(ca.lhs, Identifier))
    candidates = {
        ca.lhs.name
        for ca in module.continuous_assigns
        if isinstance(ca.lhs, Identifier)
        and not ca.lhs.hierarchy
        and ca.lhs.name in nets
        and counts[ca.lhs.name] == 1
        and not ca.delay  # (kept as `assign #d w = e;`)
        and not ca.strength  # (kept as `assign (s0, s1) w = e;`)
    }
    declared = {p.name for p in module.ports} | {p.name for p in module.parameters}
    declared |= {v.name for v in module.variables} | {n.name for n in module.nets if n.name not in candidates}
    folded: dict[str, tuple[Net, ContinuousAssign]] = {}
    for ca in module.continuous_assigns:
        if not isinstance(ca.lhs, Identifier) or ca.lhs.name not in candidates:
            continue
        ids = [node for node in ca.rhs.walk() if isinstance(node, Identifier)]
        if all(not i.hierarchy and i.name in declared for i in ids):
            folded[ca.lhs.name] = (nets[ca.lhs.name], ca)
            declared.add(ca.lhs.name)
    return folded


def _emit_net(net: Net, indent: str, assign_rhs: Expression | None = None) -> str:
    """Emit a net declaration (with *assign_rhs* as a declaration assignment)."""
    parts = [f"{indent}{net.kind.value}"]
    if net.data_type:  # (`wire real r`, `wire int n`: the type gives the width)
        parts.append(net.data_type)
    elif net.signed:
        parts.append("signed")
    packed, unpacked = split_dimensions(net)
    if net.width and not net.data_type:
        parts.append("".join(_emit_range(d) for d in [*packed, net.width]))
    parts.append(emit_name(net.name))
    for dim in unpacked:
        parts.append(_emit_range(dim))
    if assign_rhs is not None:
        parts.append("=")
        parts.append(emit_expression(assign_rhs))
    elif net.initial_value and (not split_dimensions(net)[1] or isinstance(net.initial_value, AssignmentPattern)):
        # Array/memory nets can't take an inline initializer in Verilog --
        # only scalar/vector nets can. Any runtime default for an array is
        # established elsewhere (e.g. synchronous reset logic); silently
        # drop it here rather than emit illegal `wire ... [0:N-1] = 0;`.
        parts.append("=")
        parts.append(emit_expression(net.initial_value))
    return " ".join(parts) + ";"


def _inline_anonymous_types(module: Module, indent: str) -> dict[str, str]:
    """Anonymous typedefs (`enum {A, B} v;`) used by exactly one module
    variable: name -> the type's text, printed at that variable instead of
    the typedef. (One shared by several variables is printed as a typedef:
    repeating it would declare its members twice.)"""
    uses: dict[str, int] = {}
    for v in module.variables:
        if v.type_name:
            uses[v.type_name] = uses.get(v.type_name, 0) + 1
    out: dict[str, str] = {}
    for td in module.typedefs:
        if td.inline or not getattr(td, "anonymous", False) or uses.get(td.name) != 1:
            continue
        if (text := _anonymous_type_text(td, indent)) is not None:
            out[td.name] = text
    return out


def _anonymous_type_text(td: TypedefDecl, indent: str) -> str | None:
    if td.enum_type is not None:
        return _emit_enum_type(td.enum_type)
    if td.struct_type is not None:
        return _emit_struct_or_union_type(td.struct_type, "struct", indent)
    if td.union_type is not None:
        return _emit_struct_or_union_type(td.union_type, "union", indent)
    return None


def _emit_local_variables(variables: list[Variable], indent: str) -> list[str]:
    """A block's or subprogram's local declarations. Locals sharing one
    anonymous type (`enum {A, B} x, y;`) are printed as one declaration:
    repeating the type would declare its members twice."""
    lines: list[str] = []
    i = 0
    while i < len(variables):
        var = variables[i]
        group = [var]
        while (
            var.anonymous_type is not None
            and i + len(group) < len(variables)
            and variables[i + len(group)].anonymous_type is var.anonymous_type
        ):
            group.append(variables[i + len(group)])
        line = _emit_variable(var, indent)
        for other in group[1:]:
            # (its declaration with the type left out: `x;` of `<type> x;`)
            rest = _emit_variable(other, "", type_text="\0").partition("\0 ")[2]
            line = f"{line[:-1]}, {rest}"
        lines.append(line)
        i += len(group)
    return lines


def _emit_variable(var: Variable, indent: str, *, type_text: str | None = None) -> str:
    """Emit a variable declaration (*type_text*: an anonymous type, printed
    in place of its invented name; a local's own, `Variable.anonymous_type`,
    by default)."""
    if type_text is None and var.anonymous_type is not None:
        type_text = _anonymous_type_text(var.anonymous_type, indent)
    lifetime = f"{var.lifetime} " if getattr(var, "lifetime", None) else ""
    if var.type_name:
        parts = [f"{indent}{lifetime}{type_text or var.type_name}"]
        if split_dimensions(var)[0]:  # (`w [1:0] v`)
            parts.append("".join(_emit_range(d) for d in split_dimensions(var)[0]))
    else:
        parts = [f"{indent}{lifetime}{var.kind.value}"]
        # Only where it differs from the kind's default (`integer` is signed).
        if var.signed and var.kind not in SIGNED_KINDS:
            parts.append("signed")
        elif not var.signed and var.kind in SIGNED_KINDS:
            parts.append("unsigned")
        if var.width:
            parts.append("".join(_emit_range(d) for d in [*split_dimensions(var)[0], var.width]))
    parts.append(emit_name(var.name))
    for dim in split_dimensions(var)[1]:
        parts.append(_emit_range(dim))
    if var.initial_value and (not split_dimensions(var)[1] or isinstance(var.initial_value, AssignmentPattern)):
        # An unpacked array takes an assignment pattern (`= '{1, 2}`, SV), not
        # a plain value: a scalar default for an array is established
        # elsewhere (e.g. synchronous reset logic) and dropped here rather than
        # emit illegal `reg ... [0:N-1] = 0;`. (Its pattern used to be dropped
        # too.)
        parts.append("=")
        parts.append(emit_expression(var.initial_value))
    return " ".join(parts) + ";"


def split_dimensions(decl: object) -> tuple[list[Range], list[Range]]:
    """A declaration's (packed, unpacked) dimensions, outermost first. The
    model keeps extra packed ranges in `dimensions` too (`logic [3:0][7:0]
    q [0:1]`: `[3:0]`, then `[0:1]`; see `Net.packed_dim_count` and
    `packed_only`) -- they used to be printed after the name, as unpacked."""
    dims = list(getattr(decl, "dimensions", None) or [])
    if getattr(decl, "packed_only", False):
        return dims, []
    count = getattr(decl, "packed_dim_count", 0)
    return dims[:count], dims[count:]


def _emit_range(r: Range) -> str:
    """Emit a range expression [msb:lsb]."""
    return f"[{emit_expression(r.msb)}:{emit_expression(r.lsb)}]"


def _emit_unpacked_dims(dims) -> str:
    """A parameter's unpacked dimensions, `` [0:3]`` (none: empty)."""
    return "".join(" " + _emit_range(d) for d in dims or ())


def _emit_continuous_assign(ca: ContinuousAssign, indent: str) -> str:
    """Emit a continuous assignment: assign lhs = rhs; (assign (s0, s1) #(r, f, t) lhs = rhs;)"""
    delay = f"#({', '.join(emit_expression(d) for d in ca.delay)}) " if ca.delay else ""
    strength = f"({', '.join(ca.strength)}) " if ca.strength else ""
    return f"{indent}assign {strength}{delay}{emit_lhs(ca.lhs)} = {emit_expression(ca.rhs)};"


def _emit_defparam(dp: DefParam, indent: str) -> str:
    return f"{indent}defparam {dp.path} = {emit_expression(dp.value)};"


def gate_strength_and_delay(inst: Instance) -> str:
    """A gate primitive's drive strength and delay, as written after its type
    (`` (strong0, weak1) #(1, 2)``); empty for a module instance."""
    text = ""
    if inst.strength:
        text += f" ({', '.join(inst.strength)})"
    if inst.delay:
        text += f" #({', '.join(emit_expression(d) for d in inst.delay)})"
    return text


def _emit_instance(inst: Instance, indent: str) -> str:
    """Emit a module instantiation statement.

    Examples:
        counter u1 (.clk(clk), .rst(rst));
        counter #(.WIDTH(8)) u1 (.clk(clk));
        counter #(8) u1 (clk, rst);
    """
    parts = [f"{indent}{emit_name(inst.module_name)}{gate_strength_and_delay(inst)}"]

    positional = _style().positional_connections and _positional_order(inst) is not None
    child = inst.resolved_module
    # Parameter overrides: #(...)
    if inst.has_parameter_override:
        parts.append(" #(")
        param_order = [p.name for p in child.parameters if not p.is_local] if positional and child is not None else None
        bindings = {b.name: b for b in inst.parameter_bindings}
        if param_order is not None and all(b.name in param_order for b in inst.parameter_bindings):
            # Positional: every parameter up to the last overridden one, in
            # declaration order (a gap can't be skipped).
            last = max(param_order.index(b.name) for b in inst.parameter_bindings if b.name is not None)
            values = []
            for name in param_order[: last + 1]:
                binding = bindings.get(name)
                if binding is not None and binding.value is not None:
                    values.append(emit_expression(binding.value))
                    continue
                assert child is not None  # (param_order came from it)
                default = next(p for p in child.parameters if p.name == name).default_value
                values.append(emit_expression(default) if default is not None else "")
            parts.append(", ".join(values))
        else:
            parts.append(_emit_parameter_bindings(inst.parameter_bindings))
        parts.append(")")

    # Instance name and optional array range (a gate's may be left out)
    if inst.instance_name:
        parts.append(f" {emit_name(inst.instance_name)}")
    if inst.instance_array:
        parts.append(f" {_emit_range(inst.instance_array)}")

    # Port connections: (...)
    parts.append(" (")
    order = _positional_order(inst) if positional and not any(c.from_wildcard for c in inst.port_connections) else None
    if order is not None:
        by_name = {c.port_name: c.expression for c in inst.port_connections}
        parts.append(", ".join("" if (e := by_name.get(name)) is None else emit_expression(e) for name in order))
    else:
        parts.append(_emit_port_connections(inst.port_connections))
    parts.append(");")

    return "".join(parts)


def _positional_order(inst: Instance) -> list[str] | None:
    """The child's port order, when every connection is named and resolvable."""
    child = inst.resolved_module
    if child is None or not inst.port_connections or not all(c.is_named for c in inst.port_connections):
        return None
    order = [p.name for p in child.ports]
    if not all(c.port_name in order for c in inst.port_connections):
        return None
    return order


def _emit_parameter_bindings(bindings: list[ParameterBinding]) -> str:
    """Emit parameter binding list contents."""
    strs: list[str] = []
    for b in bindings:
        if b.name is not None:
            val = emit_expression(b.value) if b.value is not None else ""
            strs.append(f".{emit_name(b.name)}({val})")
        else:
            strs.append(emit_expression(b.value) if b.value is not None else "")
    return ", ".join(strs)


def port_connection_texts(connections: list[PortConnection]) -> list[str]:
    """Each connection's text; the ones `.*` made (and its placeholder) as
    one ``.*``, where the first of them stood."""
    strs: list[str] = []
    for c in connections:
        if c.from_wildcard or c.port_name == WILDCARD_PORT:
            if ".*" not in strs:
                strs.append(".*")
        elif c.is_named:
            expr = emit_expression(c.expression) if c.expression is not None else ""
            strs.append(f".{emit_name(c.port_name or '')}({expr})")
        else:
            strs.append(emit_expression(c.expression) if c.expression is not None else "")
    return strs


def _emit_port_connections(connections: list[PortConnection]) -> str:
    """Emit port connection list contents."""
    return ", ".join(port_connection_texts(connections))


# Verilog operator precedence (IEEE 1800-2012 §11.3.2). Higher value = tighter binding.
# Unary operators have the highest precedence (not listed; they never need parens as parents).
_BINARY_PREC: dict[str, int] = {
    "**": 12,
    "*": 10,
    "/": 10,
    "%": 10,
    "+": 9,
    "-": 9,
    "<<": 8,
    ">>": 8,
    "<<<": 8,
    ">>>": 8,
    "<": 7,
    "<=": 7,
    ">": 7,
    ">=": 7,
    "==": 6,
    "!=": 6,
    "===": 6,
    "!==": 6,
    "==?": 6,
    "!=?": 6,
    "&": 5,
    "^": 4,
    "~^": 4,
    "^~": 4,
    "|": 3,
    "&&": 2,
    "||": 1,
    "->": 0,
    "<->": 0,
}


def _is_implication(expr: object) -> bool:
    """*expr* is ``a -> b`` or ``a <-> b``: the loosest binary operators,
    below ``?:`` (IEEE 1800 table 11-2), grouping right."""
    return isinstance(expr, BinaryOp) and expr.op in _IMPLICATION_OPS


_IMPLICATION_OPS = frozenset({"->", "<->"})


def _prec(op: str) -> int:
    """Return Verilog precedence for a binary operator (higher = tighter)."""
    return _BINARY_PREC.get(op, 0)


def _select_root(expr: Expression) -> Identifier | None:
    while isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        expr = expr.target
    return expr if isinstance(expr, Identifier) else None


def _int(expr: Expression | None) -> int | None:
    from veriforge.semantics import const_int  # noqa: PLC0415

    return const_int(expr) if expr is not None else None


def _legal_select(expr: BitSelect | RangeSelect | PartSelect) -> Expression | None:  # noqa: PLR0911
    """A select of something Verilog can't select from -- a slice of a
    vector (`a[3:2][1]`, which the DSL builds and the simulators read as bit
    1 of the slice: `a[3]`) or an expression (`(a + b)[7]`, emitted as `a +
    b[7]` before) -- as an equivalent legal one, or None when *expr* is
    already legal. A select of a memory word or of a packed
    multi-dimensional array (`m[i][j]`, `p[3:2][1]`) is legal and kept, so
    only a module whose declarations are known (`select_scope`) rewrites a
    select of a select. A constant select of a slice folds to one select
    (`a[3]`); anything else selects the target's value bits by a shift:
    `$unsigned(1'((a + b) >> 7))`."""
    target = expr.target
    if isinstance(target, Identifier) or _LHS.get():
        return None
    if isinstance(target, (BitSelect, RangeSelect, PartSelect)):
        scope = _SCOPE.get()
        root = _select_root(target)
        if scope is None or root is None or root.name in scope.arrays:
            return None  # (maybe a memory word or a packed array element)
        folded = _fold_select(expr, target)
        if folded is not None:
            return folded
    elif not isinstance(target, Expression):
        return None
    return _shift_select(expr, target)


def _fold_select(expr: BitSelect | RangeSelect | PartSelect, inner: Expression) -> Expression | None:
    """`a[3:2][1]` -> `a[3]`, `a[7:4][2:1]` -> `a[6:5]`, `a[3][0]` -> `a[3]`
    (constant indices within the inner select only)."""
    if isinstance(inner, RangeSelect):
        m, l = _int(inner.msb), _int(inner.lsb)
        if m is None or l is None:
            return None
        width = abs(m - l) + 1

        def at(k: int) -> Literal:
            return Literal(l + k if m >= l else l - k, width=32, original_text=str(l + k if m >= l else l - k))

        if isinstance(expr, BitSelect):
            k = _int(expr.index)
            if k is None or not 0 <= k < width:
                return None
            return BitSelect(inner.target, at(k))
        if isinstance(expr, RangeSelect):
            hi, lo = _int(expr.msb), _int(expr.lsb)
            if hi is None or lo is None or not (0 <= lo <= hi < width):
                return None
            return RangeSelect(inner.target, at(hi), at(lo)) if m >= l else RangeSelect(inner.target, at(lo), at(hi))
        return None
    if isinstance(inner, BitSelect) and isinstance(expr, BitSelect) and _int(expr.index) == 0:
        return inner  # (bit 0 of one bit)
    return None


def _bit(value: Expression, index: Expression) -> Expression:
    """Bit *index* of *value* in Verilog-2005: `|((value >> index) & 1'b1)`
    (one bit wide; an x bit stays x)."""
    one = Literal(1, width=1, base="b", original_text="1'b1")
    return UnaryOp("|", BinaryOp("&", BinaryOp(">>", value, index), one))


def _plus(base: Expression, k: int) -> Expression:
    if k == 0:
        return base
    if isinstance(base, Literal) and isinstance(base.value, int) and base.width == 32:  # noqa: PLR2004
        return Literal(base.value + k, width=32, original_text=str(base.value + k))
    return BinaryOp("+", base, Literal(k, width=32, original_text=str(k)))


def _bits_2005(value: Expression, lsb: Expression, width: int) -> Expression:
    """Bits `lsb + width - 1 .. lsb` of *value*, Verilog-2005 (no size cast)."""
    if width == 1:
        return _bit(value, lsb)
    return Concatenation([_bit(value, _plus(lsb, k)) for k in range(width - 1, -1, -1)])


def _shift_select(expr: BitSelect | RangeSelect | PartSelect, value: Expression) -> Expression | None:
    """*expr*'s bits of *value*, as `$unsigned(W'((value) >> lsb))` (in
    Verilog-2005, `_bits_2005`)."""
    if isinstance(expr, BitSelect):
        width, lsb = 1, expr.index
    elif isinstance(expr, RangeSelect):
        m, l = _int(expr.msb), _int(expr.lsb)
        if m is None or l is None:
            return None
        width, lsb = abs(m - l) + 1, Literal(min(m, l), width=32, original_text=str(min(m, l)))
    else:
        w = _int(expr.width)
        if w is None:
            return None
        width = w
        lsb = (
            expr.base
            if expr.direction == "+:"
            else BinaryOp("-", expr.base, Literal(w - 1, width=32, original_text=str(w - 1)))
        )
    if _DIALECT.get() == "verilog2005":
        return _bits_2005(value, lsb, width)
    shifted = BinaryOp(">>", value, lsb)
    return FunctionCall("$unsigned", [WidthCast(Literal(width, width=32, original_text=str(width)), shifted)])


def _decl_width(decl: object) -> int | None:
    """A declaration's whole width (packed dimensions included)."""
    from veriforge.model.variables import INTEGER_ATOM_WIDTHS as atoms  # noqa: PLC0415

    width = getattr(decl, "width", None)
    if width is None:
        kind = getattr(getattr(decl, "kind", None), "value", None) or getattr(decl, "data_type", None)
        if kind in atoms:
            return atoms[kind]
        if kind == "integer":
            return 32
        return None if getattr(decl, "type_name", None) else 1
    w = _int(width.msb), _int(width.lsb)
    if w[0] is None or w[1] is None:
        return None
    total = abs(w[0] - w[1]) + 1
    for dim in split_dimensions(decl)[0]:
        d = _int(dim.msb), _int(dim.lsb)
        if d[0] is None or d[1] is None:
            return None
        total *= abs(d[0] - d[1]) + 1
    return total


def _operand_width(expr: Expression) -> int | None:
    """*expr*'s self-determined width, or None if the emitter can't tell."""
    from veriforge.semantics import expr_width  # noqa: PLC0415

    scope = _SCOPE.get()
    if scope is None:
        return None
    unknown: list[str] = []

    def width_of(name: str) -> int:
        decl = scope.decls.get(name)
        w = _decl_width(decl) if decl is not None else None
        if w is None:
            unknown.append(name)
            return 1
        return w

    for node in expr.walk():
        # (A word of a memory: expr_width reads every BitSelect as 1 bit.)
        if isinstance(node, BitSelect) and (root := _select_root(node)) is not None and root.name in scope.arrays:
            return None
    width = expr_width(expr, width_of)
    return None if unknown else width


def _cast_2005(cast: WidthCast) -> Expression:
    """`N'(x)` in Verilog-2005: *x* evaluated at max(N, its width) -- as an
    assignment to N bits -- then cut to N bits, signed if *x* is."""
    from veriforge.semantics import expr_signed  # noqa: PLC0415

    n = _int(cast.width)
    w = _operand_width(cast.operand)
    if n is None or w is None:
        raise ValueError(
            f"can't write {emit_expression(cast.width)}'({emit_expression(cast.operand)}) in Verilog-2005: "
            "the operand's width isn't known here "
            "(use dialect='sv')"
        )
    scope = _SCOPE.get()
    signed = False
    if scope is not None:
        try:
            signed = expr_signed(cast.operand, lambda name: bool(getattr(scope.decls.get(name), "signed", False)))
        except Exception:  # noqa: BLE001 -- an unusual operand: unsigned
            signed = False
    if n >= w:
        # `x + {N{1'b0}}`: the zero makes the addition (and x) N bits wide;
        # the braces stop it there (a concatenation is self-determined).
        zero: Expression = Replication(
            Literal(n, width=32, original_text=str(n)), Literal(0, width=1, base="b", original_text="1'b0")
        )
        if signed:
            zero = FunctionCall("$signed", [zero])
        result: Expression = Concatenation([BinaryOp("+", cast.operand, zero)])
    else:
        result = _low_bits_of_vector(cast.operand, n) or _bits_2005(
            cast.operand, Literal(0, width=32, original_text="0"), n
        )
    return FunctionCall("$signed", [result]) if signed else result


def _low_bits_of_vector(expr: Expression, n: int) -> Expression | None:
    """The low *n* bits of a plain vector as a part select (`a[3:0]`; of
    `reg [0:7] a`, `a[4:7]`), or None for anything else."""
    scope = _SCOPE.get()
    if scope is None or not isinstance(expr, Identifier) or expr.hierarchy or expr.name in scope.arrays:
        return None
    width = getattr(scope.decls.get(expr.name), "width", None)
    left, right = (_int(width.msb), _int(width.lsb)) if width is not None else (None, None)
    if left is None or right is None:
        return None

    def lit(v: int) -> Literal:
        return Literal(v, width=32, original_text=str(v))

    if left >= right:
        return RangeSelect(expr, lit(right + n - 1), lit(right))
    return RangeSelect(expr, lit(right - n + 1), lit(right))


def emit_name(name: str) -> str:
    """*name* as written in source: an escaped identifier (``\\a+b``) with the
    white space that ends it (``reg \\-clock;`` read ``-clock;`` as the name)."""
    return f"{name} " if name.startswith("\\") else name


def _emit_blocking_assign(stmt: BlockingAssign) -> str:
    """``lhs = rhs`` without the semicolon; ``x[i++] += 2`` as written (its
    ``op``: the expanded form would evaluate the side effect twice)."""
    if stmt.op in ("++", "--"):
        return f"{emit_lhs(stmt.lhs)}{stmt.op}"
    if stmt.op is not None and isinstance(stmt.rhs, BinaryOp):
        return f"{emit_lhs(stmt.lhs)} {stmt.op} {emit_intra_timing(stmt)}{emit_expression(stmt.rhs.right)}"
    return f"{emit_lhs(stmt.lhs)} = {emit_intra_timing(stmt)}{emit_expression(stmt.rhs)}"


def emit_expression(expr: Expression) -> str:  # noqa: PLR0911, PLR0912
    """Emit an Expression as Verilog text."""
    if isinstance(expr, Literal):
        return _emit_literal(expr)
    if isinstance(expr, Identifier):
        if expr.hierarchy:
            # (`pkg::name` was written back as `pkg.name`: the formatter and
            # the reducer produced text that doesn't parse -- ibex_pkg.)
            sep = "::" if getattr(expr, "package_scoped", False) else "."
            return sep.join(emit_name(part) for part in expr.hierarchy) + sep + emit_name(expr.name)
        return emit_name(expr.name)
    if isinstance(expr, UnaryOp):
        operand_str = emit_expression(expr.operand)
        # BinaryOp/TernaryOp operands need parens: ~(a & b) not ~a & b.
        # Nested UnaryOp operands need parens because Verilog grammar
        # requires unary_operator → primary; a UnaryOp expression tree
        # like ~~x is not a primary, so we emit ~(~x). Concatenation/
        # Replication/FunctionCall/etc. operands are already valid
        # primaries regardless of which unary operator precedes them, so
        # they never need extra parens (confirmed against both this
        # project's grammar and Icarus Verilog: `~&{a,b}`, `~|{2{a}}`,
        # and `^foo(a)` all parse fine unparenthesized).
        # A negative literal (the DSL's `lnot(-255)`) is no primary either:
        # `!-255` didn't parse.
        if isinstance(expr.operand, (BinaryOp, TernaryOp, UnaryOp, AssignExpr)) or operand_str.startswith("-"):
            operand_str = f"({operand_str})"
        return f"{expr.op}{operand_str}"
    if isinstance(expr, BinaryOp):
        this_prec = _prec(expr.op)
        left_str = emit_expression(expr.left)
        right_str = emit_expression(expr.right)
        # Left operand: parenthesize only if it has strictly lower precedence.
        # Equal-precedence on the left is fine for left-associative operators.
        extra = _style().extra_parens
        # (`->`/`<->` group right: `(a -> b) -> c` keeps its parentheses.)
        if isinstance(expr.left, TernaryOp) or (
            isinstance(expr.left, BinaryOp)
            and (extra or _prec(expr.left.op) < this_prec or (_is_implication(expr.left) and _is_implication(expr)))
        ):
            left_str = f"({left_str})"
        # Right operand: parenthesize if equal or lower precedence to handle
        # non-associativity (a - (b - c) differs from a - b - c).
        if isinstance(expr.right, TernaryOp) or (
            isinstance(expr.right, BinaryOp) and (extra or _prec(expr.right.op) <= this_prec)
        ):
            right_str = f"({right_str})"
        return f"{left_str} {expr.op} {right_str}"
    if isinstance(expr, AssignExpr):
        target = emit_expression(expr.target)
        if expr.value is None:  # (`i++`, `--i`)
            return f"{expr.op}{target}" if expr.prefix else f"{target}{expr.op}"
        return f"({target} {expr.op} {emit_expression(expr.value)})"
    if isinstance(expr, TernaryOp):
        cond_str = emit_expression(expr.condition)
        # Nested ternary as condition is ambiguous (right-associative in Verilog).
        if (
            isinstance(expr.condition, TernaryOp)
            or _is_implication(expr.condition)
            or (_style().extra_parens and isinstance(expr.condition, BinaryOp))
        ):
            cond_str = f"({cond_str})"
        true_str, false_str = emit_expression(expr.true_expr), emit_expression(expr.false_expr)
        if _style().extra_parens:
            true_str, false_str = f"({true_str})", f"({false_str})"
        elif _is_implication(expr.false_expr):  # (`?:` binds tighter: `a ? b : c -> d` is `(a ? b : c) -> d`)
            false_str = f"({false_str})"
        return f"{cond_str} ? {true_str} : {false_str}"
    if isinstance(expr, Concatenation):
        parts = ", ".join(emit_expression(p) for p in expr.parts)
        if expr.from_streaming:
            # (`{>>{a, b}}` as written: as an assignment target it isn't
            # `{a, b}`, which aligns a wider source differently.)
            return "{>>{" + parts + "}}"
        return "{" + parts + "}"
    if isinstance(expr, WidthCast):
        if _DIALECT.get() == "verilog2005":
            return emit_expression(_cast_2005(expr))
        size = emit_expression(expr.width)
        if not isinstance(expr.width, (Literal, Identifier)):
            size = f"({size})"  # (`(W+1)'(e)`)
        return f"{size}'({emit_expression(expr.operand)})"
    if isinstance(expr, Replication):
        # When the value is a Concatenation, emit its parts directly inside the
        # replication braces to avoid double-wrapping: {4{a, b}} not {4{{a, b}}}
        if isinstance(expr.value, Concatenation):
            inner = ", ".join(emit_expression(p) for p in expr.value.parts)
        else:
            inner = emit_expression(expr.value)
        return "{" + emit_expression(expr.count) + "{" + inner + "}}"
    if isinstance(expr, StreamingConcatenation):
        # This node only ever represents `<<` (left-stream) -- the `>>`
        # form is desugared to plain `Concatenation` at AST-build time (see
        # the node's own docstring in model/expressions.py), so `<<` is the
        # only direction this emitter ever needs to produce.
        slice_str = emit_expression(expr.slice_size) if expr.slice_size is not None else ""
        parts = ", ".join(emit_expression(p) for p in expr.parts)
        return "{<<" + slice_str + "{" + parts + "}}"
    if isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        legal = _legal_select(expr)
        if legal is not None:
            return emit_expression(legal)
    if isinstance(expr, BitSelect):
        return f"{emit_expression(expr.target)}[{emit_expression(expr.index)}]"
    if isinstance(expr, RangeSelect):
        return f"{emit_expression(expr.target)}[{emit_expression(expr.msb)}:{emit_expression(expr.lsb)}]"
    if isinstance(expr, PartSelect):
        base = emit_expression(expr.base)
        width = emit_expression(expr.width)
        return f"{emit_expression(expr.target)}[{base} {expr.direction} {width}]"
    if isinstance(expr, FunctionCall):
        if not expr.arguments and expr.name.startswith("$"):
            return expr.name  # (`$time`, not `$time()`, which doesn't parse)
        if expr.arg_names and len(expr.arg_names) == len(expr.arguments):
            args = ", ".join(f".{n}({emit_expression(a)})" for n, a in zip(expr.arg_names, expr.arguments, strict=True))
        else:
            args = ", ".join(emit_expression(a) for a in expr.arguments)
        return f"{expr.name}({args})"
    if isinstance(expr, StringLiteral):
        return f'"{encode_string_escapes(expr.value)}"'
    if isinstance(expr, EmptyArgument):
        return ""  # (`$display(a, , b)`)
    if isinstance(expr, Mintypmax):
        return f"{emit_expression(expr.min_val)}:{emit_expression(expr.typ_val)}:{emit_expression(expr.max_val)}"

    if isinstance(expr, AssignmentPattern):
        # `'{a: x, default: 0}` / `'{x, y}` (they used to be written as
        # `/* unknown expression */`, which doesn't parse -- ibex_alu).
        if expr.positional:
            items = [emit_expression(e) for e in expr.positional]
        else:
            items = [f"{name}: {emit_expression(value)}" for name, value in expr.named_pairs]
            if expr.default_value is not None:
                items.append(f"default: {emit_expression(expr.default_value)}")
        if expr.replication is not None:
            return f"'{{{emit_expression(expr.replication)}{{{', '.join(items)}}}}}"
        return "'{" + ", ".join(items) + "}"
    return "/* unknown expression */"


_SIZED_LITERAL = re.compile(r"^(\d+)'([sS]?)([bBoOdDhH])([0-9a-fA-FxXzZ?_]+)$")
_BASE_DIGITS = {"b": 2, "o": 8, "d": 10, "h": 16}


def _respell_literal(text: str, rng: random.Random) -> str:
    """The same literal value, spelled differently: another base for a
    known sized value, `_` separators, upper/lower case."""
    match = _SIZED_LITERAL.match(text)
    if match is None:
        return text  # (an unsized decimal may be a cast's width: `12'(x)`)
    size, sign, base, digits = match.groups()
    clean = digits.replace("_", "")
    if not any(c in "xXzZ?" for c in clean) and rng.random() < 0.6:
        value = int(clean, _BASE_DIGITS[base.lower()])
        if value < 1 << int(size):
            base = rng.choice("bodh")
            clean = {"b": f"{value:b}", "o": f"{value:o}", "d": f"{value}", "h": f"{value:x}"}[base]
    if rng.random() < 0.5:
        base = base.upper()
        clean = clean.upper()
    if len(clean) > 2 and rng.random() < 0.5:
        cut = rng.randrange(1, len(clean))
        clean = f"{clean[:cut]}_{clean[cut:]}"
    return f"{size}'{sign}{base}{clean}"


def _emit_literal(lit: Literal) -> str:  # noqa: PLR0911
    """Emit a Literal as Verilog text."""
    # Prefer original text if available (preserves formatting)
    if lit.original_text:
        rng = _style().literal_rng
        return _respell_literal(lit.original_text, rng) if rng is not None else lit.original_text

    # Reconstruct from components
    if lit.width is not None and lit.base:
        prefix = f"{lit.width}'"
        if lit.signed:
            prefix += "s"
        prefix += lit.base
        if isinstance(lit.value, int):
            if lit.base == "h":
                return f"{prefix}{lit.value:x}"
            elif lit.base == "b":
                return f"{prefix}{lit.value:b}"
            elif lit.base == "o":
                return f"{prefix}{lit.value:o}"
            else:
                return f"{prefix}{lit.value}"
        return f"{prefix}{lit.value}"

    return str(lit.value)


# ---- Behavioral emission (Phase 3) ----


def _emit_always_block(ab: AlwaysBlock, indent: str, current_indent: str) -> str:
    """Emit an always block with sensitivity list."""
    keyword = getattr(ab, "keyword", "always")
    result = f"{current_indent}{keyword} "

    # Sensitivity list
    if ab.sensitivity_list:
        result += "@(" + _emit_sensitivity_list(ab.sensitivity_list) + ") "
    elif ab.sensitivity_type == SensitivityType.COMBINATIONAL and keyword == "always":
        result += "@(*) " if _style().star_paren else "@* "
    # else: no sensitivity (`always_comb`/`always_latch`, or a bare
    # `always begin ... end`). (An `always_latch` used to come out as a bare
    # `always`, which never waits.)

    # Body
    result += _emit_statement_inline(ab.body, indent, current_indent)
    return result


def _emit_initial_block(ib: InitialBlock, indent: str, current_indent: str) -> str:
    """Emit an initial block, or a final block."""
    keyword = "final" if isinstance(ib, FinalBlock) else "initial"
    result = f"{current_indent}{keyword} "
    result += _emit_statement_inline(ib.body, indent, current_indent)
    return result


def _emit_sensitivity_list(edges: list[SensitivityEdge]) -> str:
    """Emit a sensitivity list: posedge clk or negedge rst or a or b"""
    parts: list[str] = []
    for edge in edges:
        part = emit_expression(edge.signal) if edge.edge == "level" else f"{edge.edge} {emit_expression(edge.signal)}"
        if edge.condition is not None:
            condition = emit_expression(edge.condition)
            part += f" iff {condition}" if isinstance(edge.condition, Identifier) else f" iff ({condition})"
        parts.append(part)
    return (", " if _style().sensitivity_comma else " or ").join(parts)


def _emit_statement_inline(stmt: Statement, indent: str, current_indent: str) -> str:
    """Emit a statement inline (without leading indentation)."""
    return _emit_statement(stmt, indent, current_indent, inline=True)


def _emit_statement(  # noqa: PLR0911, PLR0912
    stmt: Statement,
    indent: str,
    current_indent: str,
    *,
    inline: bool = False,
) -> str:
    """Emit a statement with proper indentation.

    Args:
        stmt: The statement to emit.
        indent: The base indent string (e.g., "    ").
        current_indent: The current indentation level.
        inline: If True, don't prepend current_indent.
    """
    prefix = "" if inline else current_indent

    if isinstance(stmt, ProceduralAssertion):
        return emit_assertion_text(stmt, current_indent, prefix)
    elif isinstance(stmt, SeqBlock):
        return _emit_seq_block(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, ParBlock):
        return _emit_par_block(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, BlockingAssign):
        return f"{prefix}{_emit_blocking_assign(stmt)};"
    elif isinstance(stmt, NonblockingAssign):
        return f"{prefix}{emit_lhs(stmt.lhs)} <= {emit_intra_timing(stmt)}{emit_expression(stmt.rhs)};"
    elif isinstance(stmt, ImmediateAssertion):
        return _emit_immediate_assertion(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, IfStatement):
        return _emit_if_statement(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, CaseStatement):
        return _emit_case_statement(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, ForLoop):
        return _emit_for_loop(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, WhileLoop):
        return _emit_while_loop(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, ForeverLoop):
        return _emit_forever_loop(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, DoWhileLoop):
        return _emit_do_while_loop(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, ForeachLoop):
        lines = [f"{prefix}foreach ({foreach_header(stmt)})"]
        if stmt.body:
            body_indent = current_indent if isinstance(stmt.body, SeqBlock) else current_indent + indent
            lines.append(_emit_statement(stmt.body, indent, body_indent))
        else:
            lines[0] += " ;"
        return "\n".join(lines)
    elif isinstance(stmt, RepeatLoop):
        return _emit_repeat_loop(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, SystemTaskCall):
        return _emit_system_task_call(stmt, prefix)
    elif isinstance(stmt, TaskEnable):
        return _emit_task_enable(stmt, prefix)
    elif isinstance(stmt, DelayControl):
        return _emit_delay_control(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, EventControl):
        return _emit_event_control(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, WaitStatement):
        return _emit_wait_statement(stmt, indent, current_indent, prefix)
    elif isinstance(stmt, DisableStatement):
        return f"{prefix}disable {stmt.target};"
    elif isinstance(stmt, WaitForkStatement):
        return f"{prefix}wait fork;"
    elif isinstance(stmt, ProceduralContinuousAssign):
        rhs = "" if stmt.rhs is None else f" = {emit_expression(stmt.rhs)}"
        return f"{prefix}{stmt.kind} {emit_expression(stmt.lhs)}{rhs};"
    elif isinstance(stmt, EventTrigger):
        return f"{prefix}-> {stmt.event};"
    elif isinstance(stmt, (ReturnStatement, BreakStatement, ContinueStatement)):
        return f"{prefix}{jump_text(stmt)}"

    return f"{prefix}/* unknown statement */;"


def jump_text(stmt: ReturnStatement | BreakStatement | ContinueStatement) -> str:
    """``return e;`` / ``return;`` / ``break;`` / ``continue;``."""
    if isinstance(stmt, ReturnStatement):
        return "return;" if stmt.value is None else f"return {emit_expression(stmt.value)};"
    return "break;" if isinstance(stmt, BreakStatement) else "continue;"


def _emit_seq_block(stmt: SeqBlock, indent: str, current_indent: str, prefix: str) -> str:
    """Emit begin...end block."""
    inner_indent = current_indent + indent
    lines: list[str] = []

    header = f"{prefix}begin"
    name = stmt.name or (f"vfb{next(_style()._block_ids)}" if _style().named_blocks else None)
    if name:
        header += f" : {name}"
    lines.append(header)

    lines.extend(_emit_local_variables(stmt.local_vars, inner_indent))
    for s in stmt.statements:
        lines.append(_emit_statement(s, indent, inner_indent))

    lines.append(f"{current_indent}end")
    return "\n".join(lines)


def _emit_par_block(stmt: ParBlock, indent: str, current_indent: str, prefix: str) -> str:
    """Emit fork...join block."""
    inner_indent = current_indent + indent
    lines: list[str] = []

    header = f"{prefix}fork"
    if stmt.name:
        header += f" : {stmt.name}"
    lines.append(header)

    lines.extend(_emit_local_variables(stmt.local_vars, inner_indent))
    for s in stmt.statements:
        lines.append(_emit_statement(s, indent, inner_indent))

    lines.append(f"{current_indent}{getattr(stmt, 'join', 'join')}")
    return "\n".join(lines)


def _ends_with_open_if(stmt: Statement | None) -> bool:
    """True if `stmt`, emitted without begin/end, ends in an `if` that has no `else`.

    Such a statement must not be the bare then-body of an if/else: Verilog binds
    an `else` to the nearest unmatched `if`, so the outer `else` would attach to
    the inner `if` (the classic dangling else).
    """
    if isinstance(stmt, IfStatement):
        return stmt.else_body is None or _ends_with_open_if(stmt.else_body)
    if isinstance(stmt, (ForLoop, WhileLoop, RepeatLoop, ForeverLoop, ForeachLoop)):
        return _ends_with_open_if(stmt.body)
    return False


def _emit_immediate_assertion(stmt: ImmediateAssertion, indent: str, current_indent: str, prefix: str) -> str:
    """``[label:] assert [#0|final] (e) [pass] [else fail]`` (IEEE 1800-2017 16.3)."""
    label = f"{stmt.label}: " if stmt.label else ""
    deferral = f" {stmt.deferral}" if stmt.deferral else ""
    head = f"{prefix}{label}{stmt.kind}{deferral} ({emit_expression(stmt.condition)})"
    if stmt.then_body is None and stmt.else_body is None:
        return f"{head};"
    inner_indent = current_indent + indent
    lines = [head]
    if stmt.then_body is not None:
        if isinstance(stmt.then_body, SeqBlock):
            lines.append(_emit_statement(stmt.then_body, indent, current_indent))
        elif stmt.else_body and _ends_with_open_if(stmt.then_body):
            lines.append(f"{current_indent}begin")
            lines.append(_emit_statement(stmt.then_body, indent, inner_indent))
            lines.append(f"{current_indent}end")
        else:
            lines.append(_emit_statement(stmt.then_body, indent, inner_indent))
    if stmt.else_body is not None:
        body_indent = current_indent if isinstance(stmt.else_body, SeqBlock) else inner_indent
        lines.append(f"{current_indent}else")
        lines.append(_emit_statement(stmt.else_body, indent, body_indent))
    return "\n".join(lines)


ASSERTION_DECLARATIONS = frozenset({"property", "sequence", "default disable iff"})


def _emit_assertion_items(module: Module, indent: str, emit_comments: bool, *, declarations: bool) -> list[str]:
    """The module's assertion declarations (property, sequence, ``default
    disable iff``), to precede their uses, or its concurrent assertions."""
    items = [a for a in module.assertions if (a.kind in ASSERTION_DECLARATIONS) == declarations]
    lines: list[str] = [""] if items else []
    for item in items:
        if emit_comments:
            lines.extend(_emit_leading_comments(item, indent))
        lines.append(emit_assertion_text(item, indent))
    return lines


def emit_assertion_text(
    item: AssertionItem | ProceduralAssertion, current_indent: str, prefix: str | None = None
) -> str:
    """An opaque assertion as written, its first line at *prefix* (default
    *current_indent*) and its other lines moved with it: each loses the
    indentation of the item's first line in the source and gains
    *current_indent*."""
    first, *rest = item.source_text.strip().splitlines() or [f"/* {item.kind} */"]
    lines = [f"{current_indent if prefix is None else prefix}{first}"]
    column = item.loc.column - 1 if item.loc is not None and item.loc.column > 0 else 0
    for line in rest:
        lead = len(line) - len(line.lstrip())
        lines.append(f"{current_indent}{line[min(column, lead) :]}".rstrip())
    return "\n".join(lines)


def qualifier_prefix(stmt: IfStatement | CaseStatement) -> str:
    """``"unique "``, ``"priority "``, ... or "" (IEEE 1800-2017 12.4.2, 12.5.3)."""
    return f"{stmt.qualifier} " if stmt.qualifier else ""


def _emit_if_statement(stmt: IfStatement, indent: str, current_indent: str, prefix: str) -> str:
    """Emit if/else statement."""
    lines: list[str] = []
    inner_indent = current_indent + indent

    lines.append(f"{prefix}{qualifier_prefix(stmt)}if ({emit_expression(stmt.condition)})")
    if stmt.then_body is None:
        lines.append(f"{inner_indent};")  # (`if (c) ; else ...`: the `;` used to be dropped)
    if stmt.then_body:
        if isinstance(stmt.then_body, SeqBlock):
            lines.append(_emit_statement(stmt.then_body, indent, current_indent))
        elif stmt.else_body and _ends_with_open_if(stmt.then_body):
            # Wrap so the else below binds to this if, not to an if inside the body.
            lines.append(f"{current_indent}begin")
            lines.append(_emit_statement(stmt.then_body, indent, inner_indent))
            lines.append(f"{current_indent}end")
        else:
            lines.append(_emit_statement(stmt.then_body, indent, inner_indent))

    if stmt.else_body:
        if isinstance(stmt.else_body, IfStatement) and _style().else_begin_if:
            lines.append(f"{current_indent}else")
            lines.append(_emit_statement(SeqBlock([stmt.else_body]), indent, current_indent))
        elif isinstance(stmt.else_body, IfStatement):
            # else if chain
            lines.append(f"{current_indent}else " + _emit_statement_inline(stmt.else_body, indent, current_indent))
        elif isinstance(stmt.else_body, SeqBlock):
            lines.append(f"{current_indent}else")
            lines.append(_emit_statement(stmt.else_body, indent, current_indent))
        else:
            lines.append(f"{current_indent}else")
            lines.append(_emit_statement(stmt.else_body, indent, inner_indent))

    return "\n".join(lines)


def _emit_case_statement(stmt: CaseStatement, indent: str, current_indent: str, prefix: str) -> str:
    """Emit case/casex/casez statement."""
    lines: list[str] = []
    inner_indent = current_indent + indent

    lines.append(f"{prefix}{qualifier_prefix(stmt)}{stmt.case_type} ({emit_expression(stmt.expression)})")
    case_rng = _style().case_rng
    items = stmt.items
    if _style().split_case_items:
        # (Order kept: an earlier value still matches first, and `default`
        # stays where it was.)
        items = [
            split
            for item in items
            for split in ([item] if item.is_default else [CaseItem([value], item.body) for value in item.values])
        ]
    if case_rng is not None:
        items = _respell_case_items(items, case_rng)
    for item in items:
        lines.append(_emit_case_item(item, indent, inner_indent))
    lines.append(f"{current_indent}endcase")

    return "\n".join(lines)


def _respell_case_items(items: list[CaseItem], rng: random.Random) -> list[CaseItem]:
    """Equivalent case items (`EmitStyle.case_rng`): merge adjacent items
    with the same body, and add an earlier item's value to a later item
    (where it can never match: the earlier item matches first)."""
    out: list[CaseItem] = []
    earlier: list[Expression] = []
    with emit_style(EmitStyle()):
        bodies = [_emit_statement(item.body, "  ", "") if item.body else "" for item in items]
    prev_body = None
    for item, body in zip(items, bodies):
        if item.is_default:
            out.append(item)
            prev_body = None
            continue
        values = list(item.values)
        if earlier and rng.random() < 0.4:
            values.insert(rng.randint(0, len(values)), rng.choice(earlier))
        if prev_body == body and rng.random() < 0.8:
            out[-1] = CaseItem(out[-1].values + values, item.body)
        else:
            out.append(CaseItem(values, item.body))
        prev_body = body
        earlier.extend(item.values)
    return out


def _emit_case_item(item: CaseItem, indent: str, current_indent: str) -> str:
    """Emit a single case item."""
    inner_indent = current_indent + indent

    if item.is_default:
        label = f"{current_indent}default:"
    else:
        values = ", ".join(emit_expression(v) for v in item.values)
        label = f"{current_indent}{values}:"

    if item.body:
        if isinstance(item.body, SeqBlock):
            return label + " " + _emit_statement_inline(item.body, indent, current_indent)
        return label + " " + _emit_statement_inline(item.body, indent, inner_indent)

    return label + " ;"


def _emit_for_loop(stmt: ForLoop, indent: str, current_indent: str, prefix: str) -> str:
    """Emit for loop."""
    if stmt.declares_var and _style().for_var_outside and isinstance(stmt.init.lhs, Identifier):
        # (A block-local variable, not the enclosing scope's: the loop's
        # own variable may shadow one there.)
        loop = copy.copy(stmt)
        loop.declares_var = False
        var = Variable(stmt.init.lhs.name, VariableKind.INT, signed=stmt.signed_var)
        return _emit_seq_block(SeqBlock([loop], local_vars=[var]), indent, current_indent, prefix)
    init = f"{emit_lhs(stmt.init.lhs)} = {emit_expression(stmt.init.rhs)}"
    if stmt.declares_var:
        # `for (int i = ...)`: the loop's own variable. It used to be dropped,
        # so the loop used an outer `i` (or an undeclared one).
        init = f"{'int' if stmt.signed_var else 'int unsigned'} {init}"
    cond = emit_expression(stmt.condition)
    update = _emit_blocking_assign(stmt.update)
    inner_indent = current_indent + indent

    lines = [f"{prefix}for ({init}; {cond}; {update})"]
    if stmt.body:
        if isinstance(stmt.body, SeqBlock):
            lines.append(_emit_statement(stmt.body, indent, current_indent))
        else:
            lines.append(_emit_statement(stmt.body, indent, inner_indent))
    return "\n".join(lines)


def _emit_while_loop(stmt: WhileLoop, indent: str, current_indent: str, prefix: str) -> str:
    """Emit while loop."""
    inner_indent = current_indent + indent
    lines = [f"{prefix}while ({emit_expression(stmt.condition)})"]
    if stmt.body:
        if isinstance(stmt.body, SeqBlock):
            lines.append(_emit_statement(stmt.body, indent, current_indent))
        else:
            lines.append(_emit_statement(stmt.body, indent, inner_indent))
    return "\n".join(lines)


def foreach_header(stmt: ForeachLoop) -> str:
    """``a[i, j]``: a foreach loop's array and index variables."""
    return f"{emit_expression(stmt.array)}[{', '.join(v or '' for v in stmt.loop_vars)}]"


def _emit_do_while_loop(stmt: DoWhileLoop, indent: str, current_indent: str, prefix: str) -> str:
    """Emit do ... while (condition);"""
    lines = [f"{prefix}do"]
    if stmt.body:
        body_indent = current_indent if isinstance(stmt.body, SeqBlock) else current_indent + indent
        lines.append(_emit_statement(stmt.body, indent, body_indent))
    else:
        lines.append(f"{current_indent}{indent};")
    lines.append(f"{current_indent}while ({emit_expression(stmt.condition)});")
    return "\n".join(lines)


def _emit_forever_loop(stmt: ForeverLoop, indent: str, current_indent: str, prefix: str) -> str:
    """Emit forever loop."""
    inner_indent = current_indent + indent
    lines = [f"{prefix}forever"]
    if stmt.body:
        if isinstance(stmt.body, SeqBlock):
            lines.append(_emit_statement(stmt.body, indent, current_indent))
        else:
            lines.append(_emit_statement(stmt.body, indent, inner_indent))
    return "\n".join(lines)


def _emit_repeat_loop(stmt: RepeatLoop, indent: str, current_indent: str, prefix: str) -> str:
    """Emit repeat loop."""
    inner_indent = current_indent + indent
    lines = [f"{prefix}repeat ({emit_expression(stmt.count)})"]
    if stmt.body:
        if isinstance(stmt.body, SeqBlock):
            lines.append(_emit_statement(stmt.body, indent, current_indent))
        else:
            lines.append(_emit_statement(stmt.body, indent, inner_indent))
    return "\n".join(lines)


def _emit_system_task_call(stmt: SystemTaskCall, prefix: str) -> str:
    """Emit system task call: $display("hello");"""
    if stmt.arguments:
        args = ", ".join(emit_expression(a) for a in stmt.arguments)
        return f"{prefix}{stmt.task_name}({args});"
    return f"{prefix}{stmt.task_name};"


def _emit_task_enable(stmt: TaskEnable, prefix: str) -> str:
    """Emit task enable: my_task(arg1, arg2);"""
    if stmt.arguments:
        args = ", ".join(emit_expression(a) for a in stmt.arguments)
        return f"{prefix}{stmt.task_name}({args});"
    return f"{prefix}{stmt.task_name};"


def delay_text(delay: Expression) -> str:
    """A delay value after ``#``: parenthesized unless a number or a name
    (``#(i + 1)`` was emitted as ``#i + 1``)."""
    text = emit_expression(delay)
    # (A sized or based number is no delay value either: `#32'hf0000000`.)
    plain = isinstance(delay, Identifier) or (isinstance(delay, Literal) and "'" not in text)
    return text if plain else f"({text})"


def emit_intra_timing(stmt: Statement) -> str:
    """An assignment's intra-assignment timing control, with a trailing space
    (``#5 ``, ``@(posedge clk) ``, ``repeat (3) @(posedge clk) ``), or ""."""
    intra = getattr(stmt, "intra", None)
    if intra is None:
        return ""
    if isinstance(intra, DelayControl):
        return f"#{delay_text(intra.delay)} "
    event = intra.body if isinstance(intra, RepeatLoop) else intra
    if not isinstance(event, EventControl):
        return ""
    text = f"@({_emit_sensitivity_list(event.events)}) " if event.events else "@* "
    return f"repeat ({emit_expression(intra.count)}) {text}" if isinstance(intra, RepeatLoop) else text


def _emit_delay_control(stmt: DelayControl, indent: str, current_indent: str, prefix: str) -> str:
    """Emit delay control: #5 statement;"""
    result = f"{prefix}#{delay_text(stmt.delay)} "
    if stmt.body:
        result += _emit_statement_inline(stmt.body, indent, current_indent)
    else:
        result = result.rstrip() + ";"  # (`#5;`: without it the next statement read as its body)
    return result


def _emit_event_control(stmt: EventControl, indent: str, current_indent: str, prefix: str) -> str:
    """Emit event control: @(posedge clk) statement;"""
    if stmt.events:
        result = f"{prefix}@({_emit_sensitivity_list(stmt.events)}) "
    else:
        result = f"{prefix}@(*) " if _style().star_paren else f"{prefix}@* "

    if stmt.body:
        result += _emit_statement_inline(stmt.body, indent, current_indent)
    else:
        result = result.rstrip() + ";"  # (`@(e);`)
    return result


def _emit_wait_statement(stmt: WaitStatement, indent: str, current_indent: str, prefix: str) -> str:
    """Emit wait statement: wait (condition) statement;"""
    result = f"{prefix}wait ({emit_expression(stmt.condition)}) "
    if stmt.body:
        result += _emit_statement_inline(stmt.body, indent, current_indent)
    else:
        result += ";"
    return result


# ---- Function / Task emission ----


def _emit_function_decl(fn: FunctionDecl, indent: str, current_indent: str) -> str:
    """Emit a function declaration.

    Example:
        function [7:0] add;
            input [7:0] a;
            input [7:0] b;
            begin
                add = a + b;
            end
        endfunction
    """
    inner_indent = current_indent + indent
    parts = [f"{current_indent}{function_header(fn)}"]
    lines: list[str] = []

    if fn.ports and _style().old_style_ports:
        # Old-style: function name; then one `input ...;` per port
        lines.append(" ".join(parts) + ";")
        lines.extend(f"{inner_indent}{_emit_port(p)};" for p in fn.ports)
    elif fn.ports:
        # ANSI-style: function name(port_list);
        port_strs = [_emit_port(p) for p in fn.ports]
        header = " ".join(parts)
        lines.append(f"{header} ({', '.join(port_strs)});")
    else:
        # No ports: `name();` (SystemVerilog). The old-style `name;` with no
        # input declarations isn't Verilog-2001 and didn't re-parse (ibex's
        # `cm_zero_a0()`).
        lines.append(" ".join(parts) + "();")

    lines.extend(_emit_tf_locals(fn.locals, inner_indent))
    if fn.body:
        lines.append(_emit_statement(fn.body, indent, inner_indent))
    lines.append(f"{current_indent}endfunction")
    return "\n".join(lines)


def function_header(fn: FunctionDecl) -> str:
    """``function automatic logic [7:0] f``: a function declaration up to its
    port list."""
    parts = ["function"]
    if fn.is_automatic:
        parts.append("automatic")
    elif fn.is_static:
        parts.append("static")
    if fn.return_type:
        parts.append(fn.return_type)  # (its resolved width is not emitted as well)
    elif fn.return_kind:
        parts.append(fn.return_kind)
        if fn.return_kind in INTEGER_ATOM_WIDTHS and not fn.signed:
            parts.append("unsigned")
        elif fn.return_kind == "bit" and fn.signed:
            parts.append("signed")
    elif fn.signed:
        parts.append("signed")  # used to be dropped: a signed function round-tripped unsigned
    if fn.return_range and not fn.return_type and fn.return_kind in (None, "bit"):
        parts.append(_emit_range(fn.return_range))
    parts.append(fn.name)
    return " ".join(parts)


def _emit_task_decl(tk: TaskDecl, indent: str, current_indent: str) -> str:
    """Emit a task declaration.

    Example:
        task my_task;
            input [7:0] data;
            begin
                ...
            end
        endtask
    """
    inner_indent = current_indent + indent
    parts = [f"{current_indent}task"]
    if tk.is_automatic:
        parts.append("automatic")
    elif tk.is_static:
        parts.append("static")
    parts.append(tk.name)
    lines: list[str] = []

    if tk.ports and _style().old_style_ports:
        # Old-style: task name; then one `input ...;` per port
        lines.append(" ".join(parts) + ";")
        lines.extend(f"{inner_indent}{_emit_port(p)};" for p in tk.ports)
    elif tk.ports:
        # ANSI-style: task name(port_list);
        port_strs = [_emit_port(p) for p in tk.ports]
        header = " ".join(parts)
        lines.append(f"{header} ({', '.join(port_strs)});")
    else:
        # Old-style: task name;
        lines.append(" ".join(parts) + ";")

    lines.extend(_emit_tf_locals(tk.locals, inner_indent))
    if tk.body:
        lines.append(_emit_statement(tk.body, indent, inner_indent))
    lines.append(f"{current_indent}endtask")
    return "\n".join(lines)


def _emit_tf_locals(local_vars: list[Variable], indent: str) -> list[str]:
    """Function/task-local declarations (they used to be left out, so the
    emitted Verilog referenced undeclared names). An automatic local's
    initializer is already a statement at the top of the body (see the
    parser); a static one's is kept, set once (`local_initializer_statements`)."""
    return _emit_local_variables(local_vars, indent)


# ---- Generate construct emission ----


class _GenvarScope:
    """`EmitStyle.genvar_outside` for one scope's generate items: which
    loops' `genvar` is declared before the loop (once per name per scope;
    not where the name is already a signal of the scope)."""

    def __init__(self, items: list, names: set[str]) -> None:
        self.hoisted: set[int] = set()
        self._declared = {name for item in items if isinstance(item, GenvarDecl) for name in item.names}
        self._taken = names
        self._on = _style().genvar_outside

    def declare(self, item: object, current_indent: str) -> list[str]:
        if not (self._on and isinstance(item, GenerateFor) and item.genvar_local):
            return []
        if item.genvar in self._taken:
            return []
        self.hoisted.add(id(item))
        if item.genvar in self._declared:
            return []
        self._declared.add(item.genvar)
        return [f"{current_indent}genvar {item.genvar};"]


def _emit_generate_construct(
    gen: GenerateFor | GenerateIf | GenerateCase | GenvarDecl | ElaborationTask,
    indent: str,
    current_indent: str,
    hoisted: set[int] | None = None,
) -> str:
    """Dispatch to specific generate emitter (*hoisted*: ids of loops whose
    genvar was declared before them, `EmitStyle.genvar_outside`)."""
    if isinstance(gen, GenvarDecl):
        return _emit_genvar_decl(gen, current_indent)
    elif isinstance(gen, GenerateFor):
        return _emit_generate_for(
            gen, indent, current_indent, local=gen.genvar_local and id(gen) not in (hoisted or ())
        )
    elif isinstance(gen, GenerateIf):
        return _emit_generate_if(gen, indent, current_indent)
    elif isinstance(gen, GenerateCase):
        return _emit_generate_case(gen, indent, current_indent)
    elif isinstance(gen, ElaborationTask):
        return _emit_system_task_call(gen, current_indent)
    return f"{current_indent}/* unknown generate construct */;"


def _emit_genvar_decl(gv: GenvarDecl, current_indent: str) -> str:
    """Emit genvar declaration: genvar i, j;"""
    return f"{current_indent}genvar {', '.join(gv.names)};"


def _emit_generate_for(gen: GenerateFor, indent: str, current_indent: str, *, local: bool | None = None) -> str:
    """Emit a generate-for loop (*local*: declare the genvar in the loop
    header; default `gen.genvar_local`).

    Examples:
        for (i = 0; i < N; i = i + 1) begin : gen_block
        for (genvar i = 0; i < N; i++) begin : gen_block
    """
    lines = [f"{current_indent}for ({generate_for_header(gen, local=local)})"]
    lines.append(_emit_generate_block(gen.body, indent, current_indent))
    return "\n".join(lines)


def generate_for_header(gen: GenerateFor, *, local: bool | None = None) -> str:
    """``genvar i = 0; i < N; i++``: a generate-for loop's header (*local*:
    declare the genvar there; default `gen.genvar_local`)."""
    genvar_prefix = "genvar " if (gen.genvar_local if local is None else local) else ""
    init = f"{genvar_prefix}{gen.genvar} = {emit_expression(gen.init_value)}"
    cond = emit_expression(gen.condition)

    # Format iteration based on update_op
    op = gen.update_op
    if op in ("post++", "post--"):
        update = f"{gen.genvar}{op[4:]}"
    elif op in ("pre++", "pre--"):
        update = f"{op[3:]}{gen.genvar}"
    elif op == "=" and gen.update is not None:
        update = f"{gen.genvar} = {emit_expression(gen.update)}"
    elif op in ("+=", "-=", "*=", "/=", "%=") and gen.update is not None:
        update = f"{gen.genvar} {op} {emit_expression(gen.update)}"
    else:
        update = f"{gen.genvar} = {gen.genvar} + 1"  # safety fallback
    return f"{init}; {cond}; {update}"


def _emit_generate_if(gen: GenerateIf, indent: str, current_indent: str) -> str:
    """Emit a generate-if construct.

    Example:
        if (PARAM == 1) begin : gen_true
            ...
        end else begin : gen_false
            ...
        end
    """
    lines = [f"{current_indent}if ({emit_expression(gen.condition)})"]
    if gen.then_body:
        lines.append(_emit_generate_block(gen.then_body, indent, current_indent))
    else:
        lines.append(f"{current_indent};")

    if gen.else_body:
        lines.append(f"{current_indent}else")
        lines.append(_emit_generate_block(gen.else_body, indent, current_indent))

    return "\n".join(lines)


def _emit_generate_case(gen: GenerateCase, indent: str, current_indent: str) -> str:
    """Emit a generate-case construct.

    Example:
        [unique|unique0|priority] case (MODE)
            0: begin : gen_mode0
                ...
            end
            default: begin : gen_default
                ...
            end
        endcase
    """
    inner_indent = current_indent + indent
    qual = f"{gen.qualifier} " if gen.qualifier else ""
    lines = [f"{current_indent}{qual}case ({emit_expression(gen.expression)})"]
    for item in gen.items:
        lines.append(_emit_generate_case_item(item, indent, inner_indent))
    lines.append(f"{current_indent}endcase")
    return "\n".join(lines)


def _emit_generate_case_item(item: GenerateCaseItem, indent: str, current_indent: str) -> str:
    """Emit a single generate case item."""
    if item.is_default:
        label = f"{current_indent}default:"
    else:
        values = ", ".join(emit_expression(v) for v in item.values)
        label = f"{current_indent}{values}:"

    if item.body:
        return label + " " + _emit_generate_block(item.body, indent, current_indent).lstrip()
    return label + " ;"


def _emit_generate_block(block: GenerateBlock, indent: str, current_indent: str) -> str:
    """Emit a generate block (begin/end or single item).

    For named blocks: begin : name ... end
    For unnamed with multiple items: begin ... end
    For single item unnamed: just the item
    """
    inner_indent = current_indent + indent

    if block.name or len(block.items) != 1:
        # Use begin/end form
        header = f"{current_indent}begin"
        if block.name:
            header += f" : {block.name}"
        lines = [header]
        names = {item.name for item in block.items if isinstance(item, (Net, Variable, Parameter))}
        genvars = _GenvarScope(block.items, names)
        folded = _block_net_decl_assigns(block) if _style().net_decl_assign else {}
        folded_assigns = {id(ca) for ca in folded.values()}
        for item in block.items:
            if id(item) in folded_assigns:
                continue  # (declared with the net)
            if id(item) in folded:
                lines.append(_emit_net(item, inner_indent, folded[id(item)].rhs))  # type: ignore[arg-type]
                continue
            lines.extend(genvars.declare(item, inner_indent))
            if isinstance(item, GenerateFor):
                lines.append(_emit_generate_construct(item, indent, inner_indent, hoisted=genvars.hoisted))
            else:
                lines.append(_emit_generate_block_item(item, indent, inner_indent))
        lines.append(f"{current_indent}end")
        return "\n".join(lines)
    elif block.items:
        # Single item, no begin/end needed
        return _emit_generate_block_item(block.items[0], indent, inner_indent)
    else:
        return f"{current_indent};"


def _block_net_decl_assigns(block: GenerateBlock) -> dict[int, ContinuousAssign]:
    """`EmitStyle.net_decl_assign` inside a generate block: id of a net ->
    its only continuous assign (none in nested constructs either), folded
    into the net's declaration where the assign reads no block-local name
    declared after the net."""
    items = block.items
    writes: Counter[str] = Counter()
    for node in block.walk():
        if isinstance(node, ContinuousAssign):
            for ident in node.lhs.walk():
                if isinstance(ident, Identifier):
                    writes[ident.name] += 1
    local = {item.name for item in items if isinstance(item, (Net, Variable, Parameter))}
    assigns = {
        ca.lhs.name: ca
        for ca in items
        if isinstance(ca, ContinuousAssign)
        and isinstance(ca.lhs, Identifier)
        and not ca.lhs.hierarchy
        and not ca.delay
        and not ca.strength
    }
    folded: dict[int, ContinuousAssign] = {}
    declared: set[str] = set()
    for item in items:
        if not isinstance(item, (Net, Variable, Parameter)):
            continue
        ca = assigns.get(item.name)
        if (
            isinstance(item, Net)
            and ca is not None
            and not item.dimensions
            and item.initial_value is None
            and writes[item.name] == 1
        ):
            reads = {node.name for node in ca.rhs.walk() if isinstance(node, Identifier)}
            if all(name in declared or name not in local for name in reads):
                folded[id(item)] = ca
        declared.add(item.name)
    return folded


def _emit_generate_block_item(item: VerilogNode, indent: str, current_indent: str) -> str:  # noqa: PLR0911
    """Emit a single item inside a generate block.

    Items can be nets, variables, instances, assigns, always/initial blocks,
    or nested generate constructs.
    """
    if isinstance(item, Net):
        return _emit_net(item, current_indent)
    elif isinstance(item, Variable):
        return _emit_variable(item, current_indent)
    elif isinstance(item, ContinuousAssign):
        return _emit_continuous_assign(item, current_indent)
    elif isinstance(item, Instance):
        return _emit_instance(item, current_indent)
    elif isinstance(item, DefParam):
        return _emit_defparam(item, current_indent)
    elif isinstance(item, Parameter):
        return _emit_localparam(item, current_indent)
    elif isinstance(item, AlwaysBlock):
        return _emit_always_block(item, indent, current_indent)
    elif isinstance(item, InitialBlock):
        return _emit_initial_block(item, indent, current_indent)
    elif isinstance(item, (GenerateFor, GenerateIf, GenerateCase, GenvarDecl, ElaborationTask)):
        return _emit_generate_construct(item, indent, current_indent)
    # (Functions, tasks and typedefs declared in a generate block used to be
    # written as `/* unknown generate item */;` -- ibex_core, ibex_multdiv_fast.)
    elif isinstance(item, FunctionDecl):
        return _emit_function_decl(item, indent, current_indent)
    elif isinstance(item, TaskDecl):
        return _emit_task_decl(item, indent, current_indent)
    elif isinstance(item, TypedefDecl):
        return _emit_typedef(item, current_indent)
    elif isinstance(item, AssertionItem):
        return emit_assertion_text(item, current_indent)
    return f"{current_indent}/* unknown generate item */;"


# ---- Specify block emission ----


def _emit_specify_block(sb: SpecifyBlock, indent: str) -> str:
    """Emit a specify block.

    When ``source_text`` was captured from the original source (via tree
    position metadata), it is re-indented and emitted verbatim for
    faithful round-tripping.  Otherwise a best-effort reconstruction
    from the raw Lark tree tokens is produced.
    """
    if sb.source_text:
        # Re-indent the captured source text
        raw_lines = sb.source_text.splitlines()
        if not raw_lines:
            return f"{indent}specify\n{indent}endspecify"
        # First line is "specify", last is "endspecify"
        result_lines: list[str] = []
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("specify") or stripped.startswith("endspecify"):
                result_lines.append(f"{indent}{stripped}")
            else:
                result_lines.append(f"{indent}  {stripped}")
        return "\n".join(result_lines)

    # Fallback: reconstruct from tree tokens (loses structural punctuation
    # like parentheses and operators, but preserves keywords & identifiers)
    from lark import Token as LarkToken
    from lark import Tree as LarkTree

    def _gather_tokens(tree: LarkTree) -> list[str]:
        """Collect all leaf tokens from a Lark tree."""
        tokens: list[str] = []
        for child in tree.children:
            if isinstance(child, LarkToken):
                tokens.append(str(child))
            elif isinstance(child, LarkTree):
                tokens.extend(_gather_tokens(child))
        return tokens

    inner_parts: list[str] = []
    inner_indent = indent + "  "

    for child in sb.raw_tree.children:
        if isinstance(child, LarkToken):
            continue  # skip KW_SPECIFY / KW_ENDSPECIFY
        elif isinstance(child, LarkTree):
            tokens = _gather_tokens(child)
            if tokens:
                inner_parts.append(f"{inner_indent}{' '.join(tokens)} ;")

    lines = [f"{indent}specify"]
    lines.extend(inner_parts)
    lines.append(f"{indent}endspecify")
    return "\n".join(lines)
