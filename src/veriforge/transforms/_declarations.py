"""Declaration-oriented helpers for model transforms."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass

from lark import Token, Tree

from ..model.assignments import ContinuousAssign
from ..model.base import SourceLocation
from ..model.expressions import BinaryOp, Concatenation, Expression, Identifier, Literal, Range
from ..model.nets import Net, NetKind
from ..model.package import ImportDecl
from ..model.parameters import Parameter
from ..model.ports import Port, PortDirection
from ..model.sv_types import (
    ANONYMOUS_TYPE_PREFIX,
    EnumMember,
    EnumType,
    StructField,
    StructType,
    TypedefDecl,
    UnionType,
)
from ..model.variables import INTEGER_ATOM_WIDTHS, Variable, VariableKind
from ._assignments import _extract_delay3, drive_strength_keywords
from ._tree_utils import _collect_text, _loc_from_tree

_DIMENSION_RANGE_EXPR_COUNT = 2
_MIN_NAMED_IMPORT_IDENTIFIERS = 2
_PARAMETER_TYPE_TOKEN_KINDS = frozenset(
    (
        "KW_BIT",
        "KW_BYTE",
        "KW_INT",
        "KW_INTEGER",
        "KW_LOGIC",
        "KW_LONGINT",
        "KW_REAL",
        "KW_REALTIME",
        "KW_REG",
        "KW_SHORTINT",
        "KW_TIME",
    )
)

BuildConstantExpressionFn = Callable[[Tree, str | None], Expression]
BuildExpressionFn = Callable[[Tree, str | None], Expression]


@dataclass(frozen=True)
class _RegVariableContext:
    source_file: str | None
    kind: VariableKind
    width: Range | None
    signed: bool | None
    loc: SourceLocation | None
    build_constant_expression: BuildConstantExpressionFn
    # Packed ranges before the element's own (`reg [3:0][7:0] v;`: `[3:0]`).
    extra_dims: tuple[Range, ...] = ()


@dataclass(frozen=True)
class _SvTypeContext:
    source_file: str | None
    type_name: str
    declared_dims: list[Range]
    loc: SourceLocation | None
    build_constant_expression: BuildConstantExpressionFn


def _direction_from_rule(rule_name: str) -> PortDirection:
    """Map rule name to PortDirection."""
    if "input" in rule_name:
        return PortDirection.INPUT
    elif "output" in rule_name:
        return PortDirection.OUTPUT
    elif "inout" in rule_name:
        return PortDirection.INOUT
    return PortDirection.INPUT


def _net_kind_from_tree(tree: Tree) -> NetKind:
    """Extract NetKind from a net_type tree."""
    text = _collect_text(tree).strip().lower()
    try:
        return NetKind(text)
    except ValueError:
        return NetKind.WIRE


def _extract_identifiers(tree: Tree) -> list[str]:
    """Extract identifier names from a declaration tree."""
    names: list[str] = []
    for child in tree.children:
        if isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            names.append(str(child))
        elif isinstance(child, Tree) and child.data in (
            "variable_type",
            "real_type",
            "net_decl_assignment",
            "port_id_with_dimensions",
        ):
            name = _first_identifier(child)
            if name:
                names.append(name)
    return names


def _first_identifier(tree: Tree) -> str | None:
    """Find the first identifier-like token in a tree."""
    for child in tree.children:
        if isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            return str(child)
        elif isinstance(child, Token) and child.type not in (
            "KW_REG",
            "KW_INTEGER",
            "KW_REAL",
            "KW_TIME",
            "KW_EVENT",
            "KW_REALTIME",
        ):
            text = str(child)
            if text and text[0].isalpha():
                return text

    for child in tree.children:
        if isinstance(child, Tree):
            result = _first_identifier(child)
            if result:
                return result
    return None


def _build_range(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> Range | None:
    """Build a Range from a range tree node containing msb/lsb expressions."""
    msb: Expression | None = None
    lsb: Expression | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "msb_constant_expression":
                msb = build_constant_expression(child, source_file)
            elif child.data == "lsb_constant_expression":
                lsb = build_constant_expression(child, source_file)

    if msb is not None and lsb is not None:
        loc = _loc_from_tree(tree, source_file)
        return Range(msb=msb, lsb=lsb, loc=loc)
    return None


def _build_dimension(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> Range | None:
    """Build a Range from a dimension tree node."""
    exprs: list[Expression] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "dimension_constant_expression":
            exprs.append(build_constant_expression(child, source_file))
    loc = _loc_from_tree(tree, source_file)
    if len(exprs) == _DIMENSION_RANGE_EXPR_COUNT:
        return Range(msb=exprs[0], lsb=exprs[1], loc=loc)
    if len(exprs) == 1:
        upper = BinaryOp(
            op="-",
            left=exprs[0],
            right=Literal(value="1", loc=loc),
            loc=loc,
        )
        return Range(msb=Literal(value="0", loc=loc), lsb=upper, loc=loc)
    return None


def _extract_dimension_range(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> Range | None:
    """Extract a Range from a dimension-like tree node."""
    if tree.data == "dimension":
        return _build_dimension(tree, source_file, build_constant_expression)

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "range":
            return _build_range(child, source_file, build_constant_expression)
        elif isinstance(child, Tree) and child.data == "constant_expression":
            expr = build_constant_expression(child, source_file)
            if expr:
                return Range(msb=expr, lsb=Literal(value=0, loc=_loc_from_tree(child, source_file)))
    return None


def _extract_dimensions(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Range]:
    """Extract array dimensions from a variable_type node."""
    dims: list[Range] = []
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "range":
                range_ = _build_range(child, source_file, build_constant_expression)
                if range_:
                    dims.append(range_)
            elif child.data == "dimension":
                range_ = _build_dimension(child, source_file, build_constant_expression)
                if range_:
                    dims.append(range_)
    return dims


def _extract_port_identifiers_with_dimensions(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[tuple[str, list[Range], Expression | None]]:
    """Extract port identifiers, unpacked dimensions, and optional default values.

    Handles two distinct grammar shapes that both route through here:
    ``list_of_port_identifiers`` (each identifier wrapped in its own
    ``port_id_with_dimensions`` subtree, used for plain ``wire``-style
    ports) and ``list_of_variable_port_identifiers`` (a flat
    ``PORT_IDENTIFIER ("=" constant_expression)?`` sequence, used for
    ``output reg foo = 1;`` ANSI-style variable ports -- the ``=
    constant_expression`` here is *not* nested under a
    ``port_id_with_dimensions`` node, so a bare-token match previously
    always recorded ``None`` for the default value regardless of whether
    one followed).
    """
    items: list[tuple[str, list[Range], Expression | None]] = []

    children = tree.children
    i = 0
    while i < len(children):
        child = children[i]
        if isinstance(child, Token) and child.type in ("PORT_IDENTIFIER", "NET_IDENTIFIER"):
            name = str(child)
            default_value: Expression | None = None
            if i + 1 < len(children):
                nxt = children[i + 1]
                if isinstance(nxt, Tree) and nxt.data in ("constant_expression", "expression"):
                    default_value = build_constant_expression(nxt, source_file)
                    i += 1
            items.append((name, [], default_value))
        elif isinstance(child, Tree) and child.data == "port_id_with_dimensions":
            name = ""
            dims: list[Range] = []
            default_value = None
            for item in child.children:
                if isinstance(item, Token) and item.type == "PORT_IDENTIFIER":
                    name = str(item)
                elif isinstance(item, Tree) and item.data == "dimension":
                    dim = _extract_dimension_range(item, source_file, build_constant_expression)
                    if dim is not None:
                        dims.append(dim)
                elif isinstance(item, Tree) and item.data == "expression":
                    default_value = build_constant_expression(item, source_file)
            if name:
                items.append((name, dims, default_value))
        i += 1

    return items


def _extract_port_names(tree: Tree, source_file: str | None) -> list[Port]:
    """Extract port names from a list_of_ports (old-style, non-ANSI).

    Each `port` node wraps its identifier several levels deep (`port ->
    port_expression -> port_reference -> PORT_IDENTIFIER`), not as a
    direct child -- a direct-children-only scan never found any name at
    all, silently producing zero header stubs for every non-ANSI module.
    That in turn meant `_merge_ports_by_name` (in `_design_builder.py`,
    which reconciles these header stubs with the module body's own
    `input`/`output` re-declarations) had nothing to merge INTO, so
    ports ended up ordered by BODY re-declaration order instead of the
    header's own `list_of_ports` order -- broken for any old-style
    module whose body declarations aren't in the same order as its own
    header (legal, common Verilog-1995 style). Descend into each `port`
    subtree fully (`scan_values`) rather than only its direct children.
    """
    ports: list[Port] = []
    for child in tree.iter_subtrees():
        if child.data == "port":
            for tok in child.scan_values(lambda v: isinstance(v, Token) and v.type == "PORT_IDENTIFIER"):
                name = str(tok)
                loc = _loc_from_tree(child, source_file)
                ports.append(Port(name=name, direction=PortDirection.INPUT, loc=loc))
                break
    return ports


def _extract_port_list(
    tree: Tree,
    source_file: str | None,
    build_range_select: Callable[[Expression, Tree, str | None], Expression],
) -> tuple[list[Port], dict[str, Expression | None]]:
    """A non-ANSI header's ports, in order, and the expressions of those that
    aren't a plain name (IEEE 1364-2005 12.3.2): an empty slot (``m(a, ,
    b)``), a select (``m(d[7:0])``), a concatenation (``m({a, b})``) or an
    explicit name (``m(.B(A[2:1]))``). Such a port is named by its explicit
    name, else ``__vf_port<index>``. With any such port, every port maps
    to its expression, in header order (a plain one to its name; None: no
    internal connection); `sim.port_expressions.lower_port_expressions`
    makes them ports. (Every one of them used to be dropped or read as its first name,
    so a positional connection went to the wrong port.)"""
    ports: list[Port] = []
    expressions: dict[str, Expression | None] = {}
    special = False
    slots = [c for c in tree.children if isinstance(c, Tree) and c.data == "port"]
    if len(slots) == 1 and not slots[0].children:  # (`module m();`: no ports)
        return ports, expressions
    for i, slot in enumerate(slots):
        loc = _loc_from_tree(slot, source_file)
        explicit = next((str(t) for t in slot.children if isinstance(t, Token) and t.type == "PORT_IDENTIFIER"), None)
        expr_tree = next((t for t in slot.children if isinstance(t, Tree) and t.data == "port_expression"), None)
        refs: list[Expression] = []
        for ref in expr_tree.children if expr_tree is not None else ():
            if not (isinstance(ref, Tree) and ref.data == "port_reference"):
                continue
            ident: Expression = Identifier(str(ref.children[0]), loc=loc)
            ranges = [t for t in ref.children if isinstance(t, Tree) and t.data == "constant_range_expression"]
            refs.append(build_range_select(ident, ranges[0], source_file) if ranges else ident)
        plain = len(refs) == 1 and isinstance(refs[0], Identifier) and explicit in (None, refs[0].name)
        if plain:
            name = refs[0].name  # type: ignore[attr-defined]
            expressions[name] = refs[0]
        else:
            name = explicit or f"__vf_port{i}"
            expressions[name] = None if not refs else refs[0] if len(refs) == 1 else Concatenation(refs, loc=loc)
            special = True
        ports.append(Port(name=name, direction=PortDirection.INPUT, loc=loc))
    return ports, expressions if special else {}


def _extract_net_ids_with_dims(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[tuple[str, list[Range]]]:
    """Extract (name, dimensions) pairs from a list_of_net_identifiers node."""
    result: list[tuple[str, list[Range]]] = []
    current_name: str | None = None
    current_dims: list[Range] = []
    for child in tree.children:
        if isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            if current_name is not None:
                result.append((current_name, current_dims))
            current_name = str(child)
            current_dims = []
        elif isinstance(child, Tree) and child.data == "dimension":
            range_ = _build_dimension(child, source_file, build_constant_expression)
            if range_:
                current_dims.append(range_)
    if current_name is not None:
        result.append((current_name, current_dims))
    return result


def _extract_parameters(
    tree: Tree,
    source_file: str | None,
    is_local: bool,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Parameter]:
    """Extract parameters from a parameter port list or declaration."""
    if tree.data == "module_parameter_port_list":
        params: list[Parameter] = []
        previous_local = False
        for child in tree.children:
            if isinstance(child, Tree) and child.data in (
                "local_parameter_declaration",
                "parameter_declaration",
                "parameter_port_declaration",
            ):
                # A keywordless entry (`#(localparam A = 1, int B = 2)`) inherits the previous entry's kind.
                keywordless = child.data == "parameter_port_declaration"
                local = previous_local if keywordless else child.data == "local_parameter_declaration"
                previous_local = local
                params.extend(
                    _extract_parameters(
                        child,
                        source_file,
                        is_local=local,
                        build_constant_expression=build_constant_expression,
                    )
                )
        for param in params:
            param.in_port_list = True
        return params
    if tree.data == "specparam_declaration":
        return _extract_specparams(tree, source_file, build_constant_expression)

    params = []
    param_type: str | None = None
    width: Range | None = None
    signed = False

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "parameter_type":
            param_type, width, signed = _extract_parameter_type(child, source_file, build_constant_expression)
            break
        # `parameter_declaration: KW_PARAMETER KW_SIGNED? range? ...` puts
        # KW_SIGNED/range directly as this node's own children -- no
        # `parameter_type` wrapper at all for this (very common) plain
        # `parameter signed [msb:lsb] name = value;` form (that wrapper is
        # a SEPARATE grammar rule, `parameter_type: KW_INTEGER | KW_REAL |
        # ...`, only for typed parameters). Missing this meant every plain
        # `signed`/ranged parameter silently got `Parameter.signed=False`,
        # `Parameter.width=None` regardless of its own declaration --
        # confirmed via the fuzzing round's own parameter generation
        # finding a real sign-extension bug that traced back to exactly
        # this (see notes/developer/roadmap.md).
        if isinstance(child, Token) and child.type == "KW_SIGNED":
            signed = True
        elif isinstance(child, Tree) and child.data == "range":
            width = _build_range(child, source_file, build_constant_expression)

    for node in tree.iter_subtrees():
        if node.data == "param_assignment":
            name = ""
            default_value: Expression | None = None
            dimensions: list[Range] = []
            for child in node.children:
                if isinstance(child, Token) and child.type == "PARAMETER_IDENTIFIER":
                    name = str(child)
                elif isinstance(child, Tree) and child.data == "dimension":
                    # (Unpacked: `parameter t_t A [4] = '{...}`; it was dropped.)
                    dim = _build_dimension(child, source_file, build_constant_expression)
                    if dim is not None:
                        dimensions.append(dim)
                elif isinstance(child, Tree) and child.data == "constant_mintypmax_expression":
                    default_value = build_constant_expression(child, source_file)

            if name:
                loc = _loc_from_tree(node, source_file)
                params.append(
                    Parameter(
                        name=name,
                        param_type=param_type,
                        width=width,
                        signed=signed,
                        default_value=default_value,
                        is_local=is_local,
                        dimensions=dimensions,
                        loc=loc,
                    )
                )

    return params


def _extract_specparams(
    tree: Tree, source_file: str | None, build_constant_expression: BuildConstantExpressionFn
) -> list[Parameter]:
    """``specparam [range] a = e, ...;``: local parameters marked specparams
    (a ``PATHPULSE$`` one, a pulse limit for path delays, is left out)."""
    width: Range | None = None
    params: list[Parameter] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "range":
            width = _build_range(child, source_file, build_constant_expression)
    for node in tree.iter_subtrees_topdown():
        if node.data != "specparam_assignment":
            continue
        name = next((str(c) for c in node.children if isinstance(c, Token) and c.type == "SPECPARAM_IDENTIFIER"), "")
        value = next(
            (c for c in node.children if isinstance(c, Tree) and c.data == "constant_mintypmax_expression"), None
        )
        if name and value is not None:
            params.append(
                Parameter(
                    name=name,
                    width=width,
                    default_value=build_constant_expression(value, source_file),
                    is_local=True,
                    is_specparam=True,
                    loc=_loc_from_tree(node, source_file),
                )
            )
    return params


def _extract_ports_from_declarations(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Port]:
    """Extract ports from list_of_port_declarations (ANSI-style)."""
    ports: list[Port] = []

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "port_declaration":
            ports.extend(_extract_port_declaration(child, source_file, build_constant_expression))
        elif isinstance(child, Tree) and child.data == "interface_port_declaration":
            ports.append(_extract_interface_port(child, source_file, build_constant_expression))

    return ports


def _extract_net_declaration(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
    build_expression: BuildExpressionFn,
) -> tuple[list[Net], list[ContinuousAssign]]:
    """Extract nets and implicit continuous assigns from a net_declaration subtree."""
    nets: list[Net] = []
    implicit_assigns: list[ContinuousAssign] = []
    kind = NetKind.WIRE
    packed_ranges: list[Range] = []
    signed = False
    net_entries: list[tuple[str, list[Range]]] = []
    loc = _loc_from_tree(tree, source_file)
    delay3: Tree | None = None

    data_type: str | None = None
    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "KW_SIGNED":
                signed = True
            elif child.type in ("KW_REAL", "KW_REALTIME", "KW_BIT") or child.type in _PORT_ATOM_TOKENS:
                data_type = str(child)  # (`wire real r;`, `wire int n;`, `wire bit b;`)
            elif child.type == "NET_IDENTIFIER":
                net_entries.append((str(child), []))
        elif isinstance(child, Tree):
            if child.data in ("net_type", "net_type_true"):
                kind = _net_kind_from_tree(child)
            elif child.data == "range":
                range_ = _build_range(child, source_file, build_constant_expression)
                if range_ is not None:
                    packed_ranges.append(range_)
            elif child.data == "list_of_net_identifiers":
                net_entries.extend(_extract_net_ids_with_dims(child, source_file, build_constant_expression))
            elif child.data == "list_of_net_decl_assignments":
                entries, assigns = _extract_net_decl_assignments(child, source_file, loc, build_expression)
                net_entries.extend(entries)
                implicit_assigns.extend(assigns)
            elif child.data == "delay3":
                delay3 = child

    if delay3 is not None and implicit_assigns:
        # (`wire #4 w = a;`: the declaration assignment's delay. A net delay
        # with no declaration assignment, `wire #4 w;`, is not modeled.)
        for ca in implicit_assigns:
            ca.delay = _extract_delay3(delay3, source_file, build_expression)
    strength = drive_strength_keywords(tree)  # (`wire (weak0, weak1) w = e;`)
    for ca in implicit_assigns:
        ca.strength = strength

    width = packed_ranges[-1] if packed_ranges else None
    extra_dims = packed_ranges[:-1] if len(packed_ranges) > 1 else []
    atom_width = _PORT_ATOM_WIDTHS.get(data_type or "")
    if atom_width is not None:  # (`wire int n;`: 32 bits, signed but `time`)
        width = Range(Literal(atom_width - 1, width=32), Literal(0, width=32))
        signed = data_type != "time"

    for name, dims in net_entries:
        all_dims = extra_dims + dims
        # At least one dimension must be left over to serve as the
        # "memory" convenience representation's own address/index level
        # (what `foo[i]` selects) -- when this identifier has no
        # genuinely unpacked trailing dim at all (`dims` empty, e.g. a
        # PLAIN 2-D packed array `logic [3:0][7:0] arr;` with no `[3:0]`
        # after the name), the packed range closest to the element width
        # must be borrowed as that address level, same as it always was
        # before `packed_dim_count` existed -- only any EARLIER packed
        # ranges (beyond that one) are genuinely non-addressable and fold
        # into the element width. Confirmed wrong without this borrow:
        # `arr[i]` (i.e. `arr`'s OWN packed lanes) stopped being treated
        # as indexable at all, since `packed_dim_count=len(extra_dims)`
        # alone would consume every available dimension into the width
        # with none left over to address.
        packed_dim_count = len(extra_dims) if dims else max(0, len(extra_dims) - 1)
        nets.append(
            Net(
                name=name,
                kind=kind,
                width=width,
                signed=signed,
                dimensions=all_dims or None,
                packed_dim_count=packed_dim_count,
                packed_only=bool(extra_dims) and not dims,
                data_type=data_type,
                loc=loc,
            )
        )

    return nets, implicit_assigns


def _extract_reg_declaration(
    tree: Tree,
    source_file: str | None,
    kind: VariableKind,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Variable]:
    """Extract variables from a reg_declaration or logic/bit declaration subtree."""
    variables: list[Variable] = []
    packed: list[Range] = []
    signed: bool | None = None  # None: the kind's default (`int` signed, `reg` not)
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "KW_SIGNED":
                signed = True
            elif child.type == "KW_UNSIGNED":
                signed = False
        elif isinstance(child, Tree):
            if child.data == "range":
                range_ = _build_range(child, source_file, build_constant_expression)
                if range_ is not None:
                    packed.append(range_)
            elif child.data == "list_of_variable_identifiers":
                # (`reg [3:0][7:0] v;` used to parse as a variable of a user
                # type named `reg`, losing its width.)
                ctx = _RegVariableContext(
                    source_file=source_file,
                    kind=kind,
                    width=packed[-1] if packed else None,
                    signed=signed,
                    loc=loc,
                    build_constant_expression=build_constant_expression,
                    extra_dims=tuple(packed[:-1]),
                )
                variables.extend(_extract_reg_variable_items(child, ctx))

    return variables


def _extract_reg_variable_items(
    tree: Tree,
    ctx: _RegVariableContext,
) -> list[Variable]:
    variables: list[Variable] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "variable_type":
            variable = _extract_reg_variable_item(child, ctx)
            if variable is not None:
                variables.append(variable)
        elif isinstance(child, Token):
            variables.append(_reg_variable(str(child), ctx, [], None))
    return variables


def _reg_variable(name: str, ctx: _RegVariableContext, dims: list[Range], initial_value) -> Variable:
    """A variable with its packed (`ctx.extra_dims`) and unpacked (*dims*)
    dimensions, as `_extract_net_declaration` builds a net."""
    extra = list(ctx.extra_dims)
    return Variable(
        name=name,
        kind=ctx.kind,
        width=ctx.width,
        signed=ctx.signed,
        dimensions=[*extra, *dims],
        # (See `_extract_net_declaration`: without an unpacked dimension the
        # innermost extra packed one is borrowed as the address level.)
        packed_dim_count=len(extra) if dims else max(0, len(extra) - 1),
        packed_only=bool(extra) and not dims,
        initial_value=initial_value,
        loc=ctx.loc,
    )


def _extract_reg_variable_item(
    tree: Tree,
    ctx: _RegVariableContext,
) -> Variable | None:
    name = _first_identifier(tree)
    if not name:
        return None
    dims = _extract_dimensions(tree, ctx.source_file, ctx.build_constant_expression)
    initial_value = _extract_variable_initial_value(tree, ctx.source_file, ctx.build_constant_expression)
    return _reg_variable(name, ctx, dims, initial_value)


def _extract_typed_variable(
    tree: Tree,
    source_file: str | None,
    kind: VariableKind,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Variable]:
    """Extract variables from integer/real/realtime/time/event declarations."""
    variables: list[Variable] = []
    loc = _loc_from_tree(tree, source_file)

    for child in tree.iter_subtrees():
        if child.data in ("variable_type", "real_type"):
            name = _first_identifier(child)
            if name:
                dims = _extract_dimensions(child, source_file, build_constant_expression)
                initial_value = _extract_variable_initial_value(child, source_file, build_constant_expression)
                variables.append(Variable(name=name, kind=kind, dimensions=dims, initial_value=initial_value, loc=loc))
        elif child.data == "event_identifier":
            name = _first_identifier(child)
            if name:
                variables.append(Variable(name=name, kind=kind, loc=loc))
        elif child.data == "list_of_event_identifiers":
            # (`event e, f [3:0];`: the names are tokens of the list, each
            # followed by its dimensions. Every event declaration used to be
            # dropped from the model.)
            for part in child.children:
                if isinstance(part, Token):
                    variables.append(Variable(name=str(part), kind=kind, loc=loc))
                elif isinstance(part, Tree) and part.data == "dimension" and variables:
                    range_ = _build_dimension(part, source_file, build_constant_expression)
                    if range_:
                        variables[-1].dimensions.append(range_)

    if not variables:
        names = _extract_identifiers(tree)
        for name in names:
            variables.append(Variable(name=name, kind=kind, loc=loc))

    return variables


def _extract_sv_type_declaration(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Variable]:
    """Extract variables from sv_type_declaration nodes."""
    variables: list[Variable] = []
    type_name = ""
    loc = _loc_from_tree(tree, source_file)
    declared_dims: list[Range] = []

    for child in tree.children:
        if isinstance(child, Token) and child.type in ("IDENTIFIER", "SV_TYPE_NAME") and not type_name:
            type_name = str(child)
        elif isinstance(child, Tree):
            if child.data == "scoped_identifier":
                parts = [str(token) for token in child.children if isinstance(token, Token)]
                type_name = "::".join(parts)
            elif child.data == "dimension":
                range_ = _extract_dimension_range(child, source_file, build_constant_expression)
                if range_:
                    declared_dims.append(range_)
            elif child.data == "sv_type_var_id":
                ctx = _SvTypeContext(
                    source_file=source_file,
                    type_name=type_name,
                    declared_dims=declared_dims,
                    loc=loc,
                    build_constant_expression=build_constant_expression,
                )
                variable = _extract_sv_type_variable(child, ctx)
                if variable is not None:
                    variables.append(variable)

    return variables


def _extract_sv_type_variable(
    tree: Tree,
    ctx: _SvTypeContext,
) -> Variable | None:
    name = ""
    dims: list[Range] = []
    for child in tree.children:
        if isinstance(child, Token) and child.type == "VARIABLE_IDENTIFIER":
            name = str(child)
        elif isinstance(child, Tree) and child.data == "dimension":
            range_ = _extract_dimension_range(child, ctx.source_file, ctx.build_constant_expression)
            if range_:
                dims.append(range_)
    if not name:
        return None
    return Variable(
        name=name,
        kind=VariableKind.LOGIC,
        dimensions=[*ctx.declared_dims, *dims],
        # (`w [1:0] v`: packed, counted as a vector's are. They were counted
        # unpacked, and written back `w v [1:0]`.)
        packed_dim_count=len(ctx.declared_dims) if dims else max(0, len(ctx.declared_dims) - 1),
        packed_only=bool(ctx.declared_dims) and not dims,
        initial_value=_extract_variable_initial_value(tree, ctx.source_file, ctx.build_constant_expression),
        loc=ctx.loc,
        type_name=ctx.type_name,
    )


def _extract_typedef_declaration(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> TypedefDecl | None:
    """Extract a TypedefDecl from a typedef_declaration tree node."""
    name = ""
    enum_type: EnumType | None = None
    struct_type: StructType | None = None
    union_type: UnionType | None = None
    type_ref: str | None = None
    typedef_width: Range | None = None
    packed: list[Range] = []
    unpacked: list[Range] = []

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "VARIABLE_IDENTIFIER":
                name = str(child)
            elif child.type == "KW_TIME":
                type_ref = "time"
            elif child.type == "SV_TYPE_NAME":  # (`typedef word_t [1:0] dword_t;`)
                type_ref = str(child)
        elif isinstance(child, Tree):
            if child.data == "enum_declaration":
                enum_type = _extract_enum_type(child, source_file, build_constant_expression)
            elif child.data == "struct_declaration":
                struct_type = _extract_struct_type(child, source_file, build_constant_expression)
            elif child.data == "union_declaration":
                union_type = _extract_union_type(child, source_file, build_constant_expression)
            elif child.data == "enum_base_type":
                type_ref = _extract_base_type_string(child, source_file, build_constant_expression)
                _base, typedef_width, _signed, packed = _parse_enum_base_type(
                    child, source_file, build_constant_expression
                )
            elif child.data == "scoped_identifier":
                type_ref = "::".join(str(t) for t in child.children if isinstance(t, Token))
            elif child.data == "dimension":
                dim = _extract_dimension_range(child, source_file, build_constant_expression)
                if dim is not None:
                    (unpacked if name else packed).append(dim)

    if enum_type is None and struct_type is None and union_type is None and type_ref is None:
        return None  # a forward typedef (`typedef struct s_t;`): the full one comes later
    if name:
        loc = _loc_from_tree(tree, source_file)
        return TypedefDecl(
            name=name,
            enum_type=enum_type,
            struct_type=struct_type,
            union_type=union_type,
            type_ref=type_ref,
            width=typedef_width,
            dimensions=packed,
            unpacked_dimensions=unpacked,
            loc=loc,
        )
    return None


def _extract_struct_type(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> StructType:
    """Extract a StructType from a struct_declaration tree node."""
    fields: list[StructField] = []
    packed = False
    signed = False

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "KW_PACKED":
                packed = True
            elif child.type == "KW_SIGNED":
                signed = True
        elif isinstance(child, Tree) and child.data == "struct_member":
            fields.extend(_extract_struct_fields(child, source_file, build_constant_expression))

    struct_type = StructType(fields=fields, packed=packed, signed=signed)
    for field in struct_type.fields:
        field.parent = struct_type
    return struct_type


def _extract_union_type(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> UnionType:
    """Extract a UnionType from a union_declaration tree node."""
    fields: list[StructField] = []
    packed = False
    signed = False

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "KW_PACKED":
                packed = True
            elif child.type == "KW_SIGNED":
                signed = True
        elif isinstance(child, Tree) and child.data == "struct_member":
            fields.extend(_extract_struct_fields(child, source_file, build_constant_expression))

    union_type = UnionType(fields=fields, packed=packed, signed=signed)
    for field in union_type.fields:
        field.parent = union_type
    return union_type


def _extract_struct_fields(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[StructField]:
    """The StructFields of a struct_member tree node: one per name (`logic
    [3:0] hi, lo;` didn't parse)."""
    names: list[str] = []
    data_type: str | None = None
    width: Range | None = None
    signed = False
    dims: list[Range] = []
    nested: TypedefDecl | None = None

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "VARIABLE_IDENTIFIER":
                names.append(str(child))
            elif child.type == "IDENTIFIER" and data_type is None:
                data_type = str(child)
        elif isinstance(child, Tree) and child.data == "enum_base_type":
            data_type, width, signed, dims = _parse_enum_base_type(child, source_file, build_constant_expression)
        elif isinstance(child, Tree) and child.data == "scoped_identifier" and data_type is None:
            data_type = "::".join(str(t) for t in child.children if isinstance(t, Token))
        elif isinstance(child, Tree) and child.data == "dimension":  # (`word_t [1:0] pair;`: packed)
            dim = _extract_dimension_range(child, source_file, build_constant_expression)
            if dim is not None:
                dims.append(dim)
        elif isinstance(child, Tree) and child.data in ("struct_declaration", "union_declaration", "enum_declaration"):
            # (An anonymous member type, `struct packed {...} words;` in a
            # union, didn't parse; its name is settled by add_inline_member_types.)
            nested = TypedefDecl(name="", anonymous=True, loc=_loc_from_tree(child, source_file))
            if child.data == "struct_declaration":
                nested.struct_type = _extract_struct_type(child, source_file, build_constant_expression)
            elif child.data == "union_declaration":
                nested.union_type = _extract_union_type(child, source_file, build_constant_expression)
            else:
                nested.enum_type = _extract_enum_type(child, source_file, build_constant_expression)

    if nested is not None and names:
        data_type = nested.name = f"{ANONYMOUS_TYPE_PREFIX}{names[0]}"
    if not data_type:
        return []
    fields = [
        StructField(
            name=name, data_type=data_type, width=copy.deepcopy(width), signed=signed, dimensions=copy.deepcopy(dims)
        )
        for name in names
    ]
    for field in fields:
        field.anonymous_type = nested
    return fields


def _extract_enum_type(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> EnumType:
    """Extract an EnumType from an enum_declaration tree node."""
    members: list[EnumMember] = []
    base_type: str | None = None
    width: Range | None = None
    signed = False

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "enum_name_declaration":
                members.extend(_extract_enum_members(child, source_file, build_constant_expression))
            elif child.data == "enum_base_type":
                base_type, width, signed, _dims = _parse_enum_base_type(child, source_file, build_constant_expression)
            elif child.data == "enum_named_base_type":  # (`enum num_t {...}`: the simulator resolves the name)
                base_type = "::".join(str(t) for t in child.scan_values(lambda v: isinstance(v, Token)))

    return EnumType(members=members, base_type=base_type, width=width, signed=signed)


def _extract_enum_members(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[EnumMember]:
    """The EnumMembers of an enum_name_declaration tree node: one, or a
    range's (`S[3]`: S0, S1, S2; `S[3:1] = 5`: S3 = 5, S2, S1 -- IEEE
    1800-2017 6.19.2; it did not parse)."""
    from ..semantics import const_int  # noqa: PLC0415
    from ..syntax_errors import VerilogSyntaxError  # noqa: PLC0415

    name = ""
    value: Expression | None = None
    bounds: list[int] = []

    for child in tree.children:
        if isinstance(child, Token) and child.type == "VARIABLE_IDENTIFIER":
            name = str(child)
        elif isinstance(child, Tree) and child.data == "constant_expression":
            value = build_constant_expression(child, source_file)
        elif isinstance(child, Tree) and child.data == "enum_name_range":
            for part in child.children:
                if isinstance(part, Tree):
                    n = const_int(build_constant_expression(part, source_file), {})
                    if n is None or n < 0:
                        loc = _loc_from_tree(child, source_file)
                        raise VerilogSyntaxError(
                            f"the range of enum name {name!r} must be a non-negative number",
                            source_file=source_file,
                            line=loc.line if loc else 0,
                            column=loc.column if loc else 0,
                        )
                    bounds.append(n)

    if not name:
        return []
    if not bounds:
        return [EnumMember(name=name, value=value)]
    if len(bounds) == 1:
        if bounds[0] == 0:
            loc = _loc_from_tree(tree, source_file)
            raise VerilogSyntaxError(
                f"the range of enum name {name!r} must not be empty",
                source_file=source_file,
                line=loc.line if loc else 0,
                column=loc.column if loc else 0,
            )
        numbers = list(range(bounds[0]))
    else:
        first, last = bounds
        numbers = list(range(first, last + 1)) if first <= last else list(range(first, last - 1, -1))
    return [EnumMember(name=f"{name}{n}", value=value if k == 0 else None) for k, n in enumerate(numbers)]


def _extract_variable_initial_value(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> Expression | None:
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "constant_expression":
            return build_constant_expression(child, source_file)
        if isinstance(child, Tree) and child.data == "expression":
            # (A variable's initializer is any expression, IEEE 1800-2017
            # A.2.4: `int n = s.len();` didn't parse.)
            from .tree_to_model import _build_expression  # noqa: PLC0415 -- (no import cycle at call time)

            return _build_expression(child, source_file)
    return None


def _extract_net_decl_assignments(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation | None,
    build_expression: BuildExpressionFn,
) -> tuple[list[tuple[str, list[Range]]], list[ContinuousAssign]]:
    entries: list[tuple[str, list[Range]]] = []
    assigns: list[ContinuousAssign] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "net_decl_assignment":
            name, expr = _extract_net_decl_assignment(child, source_file, build_expression)
            if name is not None:
                entries.append((name, []))
                if expr is not None:
                    assigns.append(ContinuousAssign(lhs=Identifier(name), rhs=expr, loc=loc))
    return entries, assigns


def _extract_net_decl_assignment(
    tree: Tree,
    source_file: str | None,
    build_expression: BuildExpressionFn,
) -> tuple[str | None, Expression | None]:
    name = None
    expr = None
    for child in tree.children:
        if isinstance(child, Token) and child.type == "NET_IDENTIFIER":
            name = str(child)
        elif isinstance(child, Tree) and child.data == "expression":
            expr = build_expression(child, source_file)
    return name, expr


_PORT_ATOM_TOKENS = frozenset({"KW_BYTE", "KW_SHORTINT", "KW_INT", "KW_LONGINT", "KW_INTEGER", "KW_TIME"})
_PORT_ATOM_WIDTHS = {**INTEGER_ATOM_WIDTHS, "time": 64}


def _extract_interface_port(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> Port:
    """`handshake.src inf` / `interface bus [2]`: an INOUT Port naming its
    interface and modport."""
    names = [
        str(t)
        for t in tree.children
        if isinstance(t, Token) and t.type in ("SV_TYPE_NAME", "MODULE_IDENTIFIER", "KW_INTERFACE")
    ]
    port_name = next(str(t) for t in tree.children if isinstance(t, Token) and t.type == "PORT_IDENTIFIER")
    dims = [
        r
        for c in tree.children
        if isinstance(c, Tree) and c.data == "dimension"
        for r in [_build_dimension(c, source_file, build_constant_expression)]
        if r is not None
    ]
    return Port(
        port_name,
        PortDirection.INOUT,
        dimensions=dims,
        interface_name=names[0],
        modport_name=names[1] if len(names) > 1 else None,
        loc=_loc_from_tree(tree, source_file),
    )


def _extract_port_declaration(  # noqa: PLR0912
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> list[Port]:
    """Extract one or more ports from a port_declaration subtree."""
    ports: list[Port] = []

    for child in tree.children:
        if not isinstance(child, Tree):
            continue

        if child.data in ("input_declaration", "output_declaration", "inout_declaration"):
            direction = _direction_from_rule(child.data)
            # A port can carry more than one packed dimension before the
            # identifier (`input logic [3:0][17:0] foo` -- 4 lanes of 18
            # bits each), same as net_declaration's `range+` alternative:
            # collect every `range` child and split it the same way
            # _extract_net_declaration does below (last range = element
            # width, everything before it = extra packed dims), rather
            # than letting each new `range` silently overwrite the last.
            packed_ranges: list[Range] = []
            signed = False
            data_type: str | None = None
            net_type: str | None = None
            declared_dims: list[Range] = []
            port_items: list[tuple[str, list[Range], Expression | None]] = []
            loc = _loc_from_tree(child, source_file)

            explicit_unsigned = False
            for item in child.children:
                if isinstance(item, Token):
                    if item.type == "KW_REG":
                        data_type = "reg"
                    elif item.type == "KW_SIGNED":
                        signed = True
                    elif item.type == "KW_UNSIGNED":
                        explicit_unsigned = True
                    elif item.type in _PORT_ATOM_TOKENS or item.type in ("KW_REAL", "KW_REALTIME"):
                        data_type = str(item)  # (`input wire real r`: as `input real r`)
                    elif item.type in ("PORT_IDENTIFIER", "NET_IDENTIFIER"):
                        port_items.append((str(item), [], None))
                    elif item.type in ("IDENTIFIER", "PORT_TYPE_IDENTIFIER"):
                        data_type = str(item)
                elif isinstance(item, Tree):
                    if item.data in ("net_type", "net_type_true"):  # (`net_type_true`: `input wire logic a`)
                        # `input`/`output`/`inout` may carry an explicit
                        # net_type (`wire`, `logic`, `tri`, ...) -- without
                        # this branch it was silently dropped, so a port
                        # declared `input logic clk` re-emitted (and
                        # re-elaborated) as a bare, typeless `input clk`.
                        net_type = _net_kind_from_tree(item).value
                    elif item.data == "range":
                        range_ = _build_range(item, source_file, build_constant_expression)
                        if range_ is not None:
                            packed_ranges.append(range_)
                    elif item.data == "dimension":
                        dim = _extract_dimension_range(item, source_file, build_constant_expression)
                        if dim is not None:
                            declared_dims.append(dim)
                    elif item.data == "scoped_identifier":
                        tokens = [str(c) for c in item.children if isinstance(c, Token)]
                        data_type = "::".join(tokens)
                    elif item.data in ("list_of_port_identifiers", "list_of_variable_port_identifiers"):
                        port_items.extend(
                            _extract_port_identifiers_with_dimensions(item, source_file, build_constant_expression)
                        )

            if data_type == "reg" and not packed_ranges and declared_dims:
                # (`output reg [7:0] Q [0:3]` parses through the user-type
                # alternative, `reg` a type name and `[7:0]` a dimension: it
                # was a 2-D array of 1-bit words; ivtest sv_unpacked_port2.)
                packed_ranges, declared_dims = declared_dims, []
            width = packed_ranges[-1] if packed_ranges else None
            extra_packed_dims = packed_ranges[:-1] if len(packed_ranges) > 1 else []
            atom_width = _PORT_ATOM_WIDTHS.get(data_type or "")
            if atom_width is not None:
                # `input byte a`: 8 bits, signed unless `unsigned` (`time`:
                # unsigned). It had no width -- every engine read 1 bit,
                # mostly 0 -- and `output integer y` lost its type entirely.
                if width is None:
                    width = Range(Literal(atom_width - 1, width=32), Literal(0, width=32))
                signed = signed or (data_type != "time" and not explicit_unsigned)

            if data_type not in (None, "reg", "real", "realtime", *_PORT_ATOM_WIDTHS) and not packed_ranges:
                # (`input w [1:0] p`: a typedef's packed dimensions, which were
                # counted unpacked and written back `input w p [1:0]`.)
                extra_packed_dims, declared_dims = declared_dims, []
            for name, dims, default_value in port_items:
                # See the identical borrow-one-dim-for-addressing comment
                # in `_extract_net_declaration` for why this isn't simply
                # `len(extra_packed_dims)`.
                packed_dim_count = (
                    len(extra_packed_dims) if (declared_dims or dims) else max(0, len(extra_packed_dims) - 1)
                )
                ports.append(
                    Port(
                        name=name,
                        direction=direction,
                        net_type=net_type,
                        data_type=data_type,
                        width=width,
                        dimensions=[*extra_packed_dims, *declared_dims, *dims],
                        packed_dim_count=packed_dim_count,
                        packed_only=bool(extra_packed_dims) and not (declared_dims or dims),
                        signed=signed,
                        default_value=default_value,
                        loc=loc,
                    )
                )

    return ports


def _extract_parameter_type(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> tuple[str | None, Range | None, bool]:
    """Extract shared type metadata from a parameter_type node."""
    param_type: str | None = None
    width: Range | None = None
    signed = False
    unsigned = False

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "KW_SIGNED":
                signed = True
            elif child.type == "KW_UNSIGNED":
                unsigned = True
            elif child.type in _PARAMETER_TYPE_TOKEN_KINDS or child.type == "IDENTIFIER":
                # (IDENTIFIER: a typedef name, `parameter m_t On = ...`)
                param_type = str(child)
        elif isinstance(child, Tree):
            if child.data == "range":
                width = _build_range(child, source_file, build_constant_expression)
            elif child.data == "scoped_identifier":
                parts = [str(token) for token in child.children if isinstance(token, Token)]
                param_type = "::".join(parts)

    if param_type in INTEGER_ATOM_WIDTHS and not unsigned:
        # (`int`, `integer`, `byte`, ... are signed unless `unsigned`: a
        # negative `localparam int I = -5` compared and printed unsigned.)
        signed = True
    return param_type, width, signed


def _parse_enum_base_type(
    tree: Tree,
    source_file: str | None,
    build_constant_expression: BuildConstantExpressionFn,
) -> tuple[str | None, Range | None, bool, list[Range]]:
    """Parse an enum_base_type node: (base_type, width, signed, the packed
    ranges before width). An integer atom type (`int`, `byte`, ...) is signed
    unless `unsigned`: `int unsigned` used to be base type "unsigned"."""
    base_type: str | None = None
    ranges: list[Range] = []
    signed = False
    unsigned = False

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "KW_SIGNED":
                signed = True
            elif child.type == "KW_UNSIGNED":
                unsigned = True
            elif child.type.startswith("KW_"):
                base_type = str(child)
        elif isinstance(child, Tree) and child.data == "range":
            rng = _build_range(child, source_file, build_constant_expression)
            if rng is not None:
                ranges.append(rng)

    if base_type in INTEGER_ATOM_WIDTHS and not unsigned:
        signed = True
    return base_type, (ranges[-1] if ranges else None), signed, ranges[:-1]


def _extract_base_type_string(tree: Tree, source_file: str | None = None, build_constant_expression=None) -> str:
    """Build a type string from an enum_base_type node for type alias typedefs."""
    from ..codegen.verilog_emitter import emit_expression  # noqa: PLC0415 -- (no import cycle at call time)

    parts: list[str] = []
    for child in tree.children:
        if isinstance(child, Token):
            parts.append(str(child))
        elif isinstance(child, Tree) and child.data == "range":
            # Each range rebuilt as expressions and printed: joining the
            # tokens lost what the tree doesn't keep -- `[W-1:0]` read back
            # as `[W:-:1:0]`, `$clog2(W)` as `$clog2W` (ibex_pkg typedefs).
            rng = _build_range(child, source_file, build_constant_expression) if build_constant_expression else None
            if rng is not None:
                parts.append(f"[{emit_expression(rng.msb)}:{emit_expression(rng.lsb)}]")
            else:
                tokens = [str(token) for token in child.scan_values(lambda token: True)]
                parts.append("[" + ":".join(tokens) + "]")
    return " ".join(parts)


def _extract_import_declaration(tree: Tree, source_file: str | None) -> list[ImportDecl]:
    """Extract ImportDecl items from an import_declaration tree node."""
    result: list[ImportDecl] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "import_item":
            import_decl = _extract_import_item(child, source_file)
            if import_decl:
                result.append(import_decl)
    return result


def _extract_package_import_declaration(tree: Tree, source_file: str | None) -> list[ImportDecl]:
    """Extract ImportDecl items from a package_import_declaration tree node."""
    result: list[ImportDecl] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "package_import_item":
            identifiers = [
                str(token) for token in child.children if isinstance(token, Token) and token.type == "IDENTIFIER"
            ]
            loc = _loc_from_tree(child, source_file)
            if len(identifiers) >= _MIN_NAMED_IMPORT_IDENTIFIERS:
                result.append(ImportDecl(package_name=identifiers[0], item_name=identifiers[1], loc=loc))
            elif len(identifiers) == 1:
                result.append(ImportDecl(package_name=identifiers[0], item_name="*", loc=loc))
    return result


def _extract_import_item(tree: Tree, source_file: str | None) -> ImportDecl | None:
    """Extract a single ImportDecl from an import_item tree node."""
    identifiers: list[str] = []
    is_wildcard = False
    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "MODULE_IDENTIFIER":
                identifiers.append(str(child))
            elif child.type == "IMPORT_WILDCARD":
                is_wildcard = True
    if len(identifiers) >= _MIN_NAMED_IMPORT_IDENTIFIERS:
        return ImportDecl(
            package_name=identifiers[0],
            item_name=identifiers[1],
            loc=_loc_from_tree(tree, source_file),
        )
    elif len(identifiers) == 1 and is_wildcard:
        return ImportDecl(
            package_name=identifiers[0],
            item_name="*",
            loc=_loc_from_tree(tree, source_file),
        )
    return None
