"""Function and task helpers for model transforms."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field

from lark import Token, Tree

from ..model.expressions import Expression, Identifier, Literal, Range
from ..model.functions import FunctionDecl, TaskDecl
from ..model.ports import Port, PortDirection
from ..model.parameters import Parameter
from ..model.statements import BlockingAssign, SeqBlock, Statement
from ..model.sv_types import TypedefDecl
from ..model.variables import INTEGER_ATOM_WIDTHS, Variable, VariableKind
from ._tree_utils import _loc_from_tree

BuildExpressionFn = Callable[[Tree, str | None], Expression]
BuildRangeFn = Callable[[Tree, str | None], Range | None]
ExtractIdentifiersFn = Callable[[Tree], list[str]]
ExtractStatementFn = Callable[[Tree, str | None], Statement | None]
UnwrapStatementFn = Callable[[Tree], Tree | None]

_DIRECTION_MAP = {
    "tf_input_declaration": PortDirection.INPUT,
    "tf_output_declaration": PortDirection.OUTPUT,
    "tf_inout_declaration": PortDirection.INOUT,
}

_BLOCK_KIND_TOKENS = {
    "KW_REG": VariableKind.REG,
    "KW_LOGIC": VariableKind.LOGIC,
    "KW_BIT": VariableKind.BIT,
    "KW_REG_LOGIC": VariableKind.LOGIC,  # (Icarus: `reg logic`, `reg bool`)
    "KW_REG_BOOL": VariableKind.BIT,
    "KW_INTEGER": VariableKind.INTEGER,
    "KW_TIME": VariableKind.TIME,
    "KW_REAL": VariableKind.REAL,
    "KW_REALTIME": VariableKind.REALTIME,
    "KW_EVENT": VariableKind.EVENT,
    "KW_INT": VariableKind.INT,
    "KW_BYTE": VariableKind.BYTE,
    "KW_SHORTINT": VariableKind.SHORTINT,
    "KW_LONGINT": VariableKind.LONGINT,
}

# Integer atom types: width, signed by default (IEEE 1800 6.11).
_ATOM_TYPE_TOKENS = {
    "KW_BYTE": "byte",
    "KW_SHORTINT": "shortint",
    "KW_INT": "int",
    "KW_LONGINT": "longint",
    "KW_INTEGER": "integer",
}

_TASK_PORT_TYPE_TOKENS = {
    "KW_INTEGER": "integer",
    "KW_REAL": "real",
    "KW_REALTIME": "realtime",
    "KW_TIME": "time",
}


_LIFETIMES = ("KW_STATIC", "KW_AUTOMATIC")


@dataclass(frozen=True)
class _FunctionTaskCallbacks:
    build_range: BuildRangeFn
    build_dimension: BuildRangeFn
    build_expression: BuildExpressionFn
    build_scoped_identifier: Callable[[Tree, str | None], Identifier]
    extract_identifiers: ExtractIdentifiersFn
    extract_statement: ExtractStatementFn
    unwrap_statement: UnwrapStatementFn
    # `enum {A, B} e;` as a local: (its type, its variables)
    extract_anonymous_type: Callable[[Tree, str | None], tuple[TypedefDecl | None, list[Variable]]]
    extract_block_item_parameters: Callable[[Tree, str | None], list[Parameter]]


@dataclass
class _FunctionContext:
    name: str = ""
    is_automatic: bool = False
    is_static: bool = False
    return_range: Range | None = None
    return_kind: str | None = None
    return_type: str | None = None  # a typedef name (`function automatic b_t f(...)`)
    signed: bool = False
    ports: list[Port] = field(default_factory=list)
    local_vars: list[Variable] = field(default_factory=list)
    params: list[Parameter] = field(default_factory=list)
    body_statements: list[Statement] = field(default_factory=list)


@dataclass
class _BlockVarContext:
    decl_kind: VariableKind = VariableKind.REG
    width: Range | None = None
    signed: bool | None = None  # None: the kind's default (see Variable)
    type_name: str | None = None
    decl_list: Tree | None = None
    lifetime: str | None = None


@dataclass
class _TfPortSpec:
    direction: PortDirection
    width: Range | None = None
    signed: bool | None = None  # None: the type's default
    data_type: str | None = None
    names: list[str] = field(default_factory=list)
    defaults: dict[str, Expression] = field(default_factory=dict)  # (`int j = a + b`: IEEE 1800 13.5.3)


def _extract_function_declaration(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> FunctionDecl | None:
    """Extract a FunctionDecl from a function_declaration parse tree."""
    ctx = _FunctionContext()
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "FUNCTION_IDENTIFIER":
                ctx.name = str(child)
            elif child.type == "KW_AUTOMATIC":
                ctx.is_automatic = True
            elif child.type == "KW_STATIC":
                ctx.is_static = True
        elif isinstance(child, Tree):
            _update_function_context(ctx, child, source_file, callbacks)

    if not ctx.name:
        return None

    ctx.local_vars = _merge_redeclared_ports(ctx.ports, ctx.local_vars)
    scope = {ctx.name, *(p.name for p in ctx.ports), *(v.name for v in ctx.local_vars)}
    inits = local_initializer_statements(ctx.local_vars, scope, automatic=ctx.is_automatic)
    body = _combine_function_body([*inits, *ctx.body_statements], loc)
    func = FunctionDecl(
        name=ctx.name,
        return_range=ctx.return_range,
        return_kind=ctx.return_kind,
        return_type=ctx.return_type,
        signed=ctx.signed,
        is_automatic=ctx.is_automatic,
        is_static=ctx.is_static,
        ports=ctx.ports,
        local_vars=ctx.local_vars,
        params=ctx.params,
        body=body,
        loc=loc,
    )
    _attach_function_children(func, ctx.ports, ctx.local_vars, body)
    return func


def _merge_redeclared_ports(ports: list[Port], local_vars: list[Variable]) -> list[Variable]:
    """*local_vars* without those redeclaring a port, whose type goes to the
    port: `input l; reg [4:0] l;` (old style, as a module's ports) is one
    5-bit input. The local used to shadow the port, so the body read x
    (reference, compiled) or a 1-bit value (vm)."""
    by_name = {p.name: p for p in ports}
    kept: list[Variable] = []
    for var in local_vars:
        port = by_name.get(var.name)
        if port is None or var.dimensions:
            kept.append(var)
            continue
        kind = var.kind.value if isinstance(var.kind, VariableKind) else str(var.kind)
        if var.width is not None:
            port.width = copy.deepcopy(var.width)
        elif kind in INTEGER_ATOM_WIDTHS and port.width is None:
            port.width = Range(Literal(INTEGER_ATOM_WIDTHS[kind] - 1, width=32), Literal(0, width=32))
        if kind not in ("reg", "logic"):
            port.data_type = kind
        port.signed = port.signed or bool(var.signed)
    return kept


def _update_function_context(
    ctx: _FunctionContext,
    child: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> None:
    if child.data == "function_range_or_type":
        ctx.return_range, ctx.return_kind, ctx.signed = _extract_function_range_or_type(child, source_file, callbacks)
        ctx.return_type = _function_return_type_name(child)
    elif child.data == "function_port_list":
        ctx.ports.extend(_extract_tf_ports(child, source_file, callbacks))
    elif child.data == "function_item_declaration":
        ctx.ports.extend(_extract_tf_ports(child, source_file, callbacks))
        # (An old-style function's locals sit one level down, inside the
        # function_item_declaration: `reg [3:0] l1;` after `input a;` used to
        # be dropped, leaving the body writing an undeclared name.)
        for item in child.children:
            if isinstance(item, Tree) and item.data == "block_item_declaration":
                _extend_block_items(ctx, item, source_file, callbacks)
    elif child.data == "block_item_declaration":
        _extend_block_items(ctx, child, source_file, callbacks)
    elif child.data == "function_statement":
        stmt = _extract_function_body(child, source_file, ctx.name, callbacks)
        if stmt is not None:
            ctx.body_statements.append(stmt)


def _extend_block_items(
    ctx: _FunctionContext,
    child: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> None:
    # (Their initializers become statements at the end, once the lifetime is known.)
    ctx.local_vars.extend(_extract_block_item_variables(child, source_file, callbacks))
    ctx.params.extend(callbacks.extract_block_item_parameters(child, source_file))


# cm:5c71e2
def local_initializer_statements(
    variables: list[Variable], scope: set[str], *, automatic: bool
) -> list[BlockingAssign]:
    """Per-call initializers of subprogram locals, as statements for the top
    of its body, in declaration order; each such local's `initial_value` is
    cleared.

    A local is automatic when declared so, or with no lifetime of its own in
    an automatic subprogram (IEEE 1800 6.21). A static local keeps its
    `initial_value`: it is set once, at time 0, and keeps its value between
    calls (`static int n = 0; n++;` counts calls; Icarus, as for an
    initializer with no written lifetime in a static subprogram). An
    initializer reading a name of *scope* (the ports, the other locals) is
    per call even so, as it can't be evaluated before the call.
    """
    statements: list[BlockingAssign] = []
    for var in variables:
        if var.initial_value is None:
            continue
        lifetime = var.lifetime or ("automatic" if automatic else "static")
        if lifetime == "static" and not _reads_any(var.initial_value, scope):
            continue
        statements.append(BlockingAssign(lhs=Identifier(var.name, loc=var.loc), rhs=var.initial_value, loc=var.loc))
        var.initial_value = None
    return statements


def _reads_any(expr: Expression, names: set[str]) -> bool:
    return any(isinstance(n, Identifier) and not n.hierarchy and n.name in names for n in expr.walk())


def _combine_function_body(body_statements: list[Statement], loc) -> Statement | None:
    if len(body_statements) == 1:
        return body_statements[0]
    # (An empty body is an empty block: engines walk a task's body.)
    return SeqBlock(statements=body_statements, loc=loc)


def _attach_function_children(
    func: FunctionDecl,
    ports: list[Port],
    local_vars: list[Variable],
    body: Statement | None,
) -> None:
    for port in ports:
        port.parent = func
    for variable in local_vars:
        variable.parent = func
    if body:
        body.parent = func


def _function_return_type_name(tree: Tree) -> str | None:
    """A typedef return type's name (`b_t`, `pkg::b_t`), or None. It was
    dropped, so the function returned 1 bit on every engine."""
    for child in tree.children:
        if isinstance(child, Token) and child.type == "IDENTIFIER":
            return str(child)
        if isinstance(child, Tree) and child.data == "scoped_identifier":
            return "::".join(str(t) for t in child.children if isinstance(t, Token))
    return None


def _extract_function_range_or_type(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> tuple[Range | None, str | None, bool]:
    """Extract return range, kind, and signedness from function_range_or_type.

    Grammar: ``function_range_or_type: KW_SIGNED? range?`` -- the optional
    leading `KW_SIGNED` token was previously parsed but discarded, so a
    function's own declared `signed` return type (e.g. ``function signed
    [15:0] fn_sub16s(...)``) was never captured anywhere in the model,
    silently defaulting every user function call to unsigned for any
    caller consulting its return type's signedness (only its return
    *width* was ever tracked). Harmless in isolation, but became a real
    bug once `_expr_signed`'s FunctionCall handling started being
    consulted to build a bitwise op's own combined signedness decision
    from BOTH its operands -- confirmed against Icarus for
    `(fn_sub16s(a2[11:10], a7) | $signed(a3))` with `a3` entirely x.
    """
    return_range: Range | None = None
    return_kind: str | None = None
    signed: bool | None = None

    for child in tree.children:
        if isinstance(child, Token):
            if child.type in _TASK_PORT_TYPE_TOKENS:
                return_kind = _TASK_PORT_TYPE_TOKENS[child.type]
            elif child.type in _ATOM_TYPE_TOKENS:
                return_kind = _ATOM_TYPE_TOKENS[child.type]
            elif child.type == "KW_BIT":
                # (2-state: dropped, `function bit [3:0] f` returned x bits; ivtest implicit_cast9.)
                return_kind = "bit"
            elif child.type == "KW_SIGNED":
                signed = True
            elif child.type == "KW_UNSIGNED":
                signed = False
        elif isinstance(child, Tree) and child.data == "range":
            return_range = callbacks.build_range(child, source_file)

    atom_width = INTEGER_ATOM_WIDTHS.get(return_kind or "")
    if signed is None:
        # `function integer f` returns a signed value (it used to be read
        # as unsigned, like every `integer`).
        signed = atom_width is not None
    if atom_width is not None and return_range is None:
        # Engines size a return from its range (32 bits without one), so a
        # `byte`/`shortint`/`longint` return used to be 32 bits wide.
        return_range = Range(Literal(atom_width - 1, width=32), Literal(0, width=32))
    return return_range, return_kind, signed


def _extract_block_item_variables(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> list[Variable]:
    """Extract variable declarations from a block_item_declaration-like node."""
    loc = _loc_from_tree(tree, source_file)
    events = next((c for c in tree.children if isinstance(c, Tree) and c.data == "event_declaration"), None)
    if events is not None:
        # (Dropped: `event e;` in a block, task or function declared nothing,
        # so its `-> e` / `@e` named an undeclared signal on every engine.)
        return _extract_block_events(events, loc, source_file, callbacks)
    anonymous = next((c for c in tree.children if isinstance(c, Tree) and c.data == "anonymous_type_declaration"), None)
    if anonymous is not None:
        # (`struct packed {...} s;` in a block or subprogram didn't parse.)
        typedef, typed = callbacks.extract_anonymous_type(anonymous, source_file)
        lifetime = next((str(c) for c in tree.children if isinstance(c, Token) and c.type in _LIFETIMES), None)
        for var in typed:
            var.anonymous_type = typedef
            var.lifetime = lifetime
        return typed
    ctx = _collect_block_var_context(tree, source_file, callbacks)
    if ctx.decl_list is None:
        return []

    variables: list[Variable] = []
    for item in ctx.decl_list.children:
        if isinstance(item, Tree) and item.data in {"block_variable_type", "block_real_type"}:
            variable = _extract_block_variable(item, loc, source_file, ctx, callbacks)
            if variable is not None:
                variables.append(variable)
    return variables


def _extract_block_events(
    tree: Tree, loc, source_file: str | None, callbacks: _FunctionTaskCallbacks
) -> list[Variable]:
    """``event a, b [3:0];``: the names (tokens) of list_of_event_identifiers, each followed by its dimensions."""
    variables: list[Variable] = []
    for child in tree.children:
        if not (isinstance(child, Tree) and child.data == "list_of_event_identifiers"):
            continue
        for part in child.children:
            if isinstance(part, Token):
                variables.append(Variable(name=str(part), kind=VariableKind.EVENT, loc=loc))
            elif isinstance(part, Tree) and part.data == "dimension" and variables:
                dim = callbacks.build_dimension(part, source_file)
                if dim is not None:
                    variables[-1].dimensions.append(dim)
    return variables


def _collect_block_var_context(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> _BlockVarContext:
    ctx = _BlockVarContext()
    for child in tree.children:
        if isinstance(child, Token):
            _update_block_var_token(ctx, child)
        elif isinstance(child, Tree):
            if child.data == "range":
                ctx.width = callbacks.build_range(child, source_file)
            elif child.data == "scoped_identifier":
                ident = callbacks.build_scoped_identifier(child, source_file)
                ctx.type_name = "::".join([*ident.hierarchy, ident.name]) if ident.hierarchy else ident.name
            elif child.data in {"list_of_block_variable_identifiers", "list_of_block_real_identifiers"}:
                ctx.decl_list = child
    return ctx


def _update_block_var_token(ctx: _BlockVarContext, token: Token) -> None:
    if token.type in _BLOCK_KIND_TOKENS:
        ctx.decl_kind = _BLOCK_KIND_TOKENS[token.type]
    elif token.type in _LIFETIMES:
        ctx.lifetime = str(token)
    elif token.type == "KW_SIGNED":
        ctx.signed = True
    elif token.type == "KW_UNSIGNED":
        ctx.signed = False
    elif token.type in ("IDENTIFIER", "TYPE_IDENTIFIER") and ctx.type_name is None:
        ctx.type_name = str(token)


def _extract_block_variable(
    item: Tree,
    loc,
    source_file: str | None,
    ctx: _BlockVarContext,
    callbacks: _FunctionTaskCallbacks,
) -> Variable | None:
    var_name = None
    init_expr = None
    dims: list[Range] = []

    for entry in item.children:
        if isinstance(entry, Token) and entry.type in {"VARIABLE_IDENTIFIER", "REAL_IDENTIFIER"}:
            var_name = str(entry)
        elif isinstance(entry, Tree) and entry.data == "dimension":
            dim = callbacks.build_dimension(entry, source_file)
            if dim is not None:
                dims.append(dim)
        elif isinstance(entry, Tree) and entry.data == "expression":
            init_expr = callbacks.build_expression(entry, source_file)

    if var_name is None:
        return None

    return Variable(
        name=var_name,
        kind=VariableKind.LOGIC if ctx.type_name is not None else ctx.decl_kind,
        width=ctx.width,
        signed=ctx.signed,
        dimensions=dims,
        initial_value=init_expr,
        type_name=ctx.type_name,
        lifetime=ctx.lifetime,
        loc=loc,
    )


def _extract_function_block_items(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> tuple[list[Variable], list[BlockingAssign]]:
    """Extract function-local variables plus any initializer statements."""
    variables = _extract_block_item_variables(tree, source_file, callbacks)
    init_statements: list[BlockingAssign] = []

    for variable in variables:
        if variable.initial_value is not None:
            init_statements.append(
                BlockingAssign(
                    lhs=Identifier(variable.name, loc=variable.loc),
                    rhs=copy.deepcopy(variable.initial_value),
                    loc=variable.loc,
                )
            )

    return variables, init_statements


def _extract_function_body(
    tree: Tree,
    source_file: str | None,
    function_name: str,
    callbacks: _FunctionTaskCallbacks,
) -> Statement | None:
    """Extract the body statement from function_statement."""
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "statement":
            return _extract_function_statement(child, source_file, function_name, callbacks)
    return None


def _extract_function_statement(
    tree: Tree,
    source_file: str | None,
    function_name: str,
    callbacks: _FunctionTaskCallbacks,
) -> Statement | None:
    inner = callbacks.unwrap_statement(tree)
    if inner is None:
        return None
    return callbacks.extract_statement(inner, source_file)


def _extract_tf_ports(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> list[Port]:
    """Extract ports from task/function declaration nodes."""
    ports: list[Port] = []
    direction = PortDirection.INPUT
    for node in tree.iter_subtrees_topdown():
        if node.data in _DIRECTION_MAP:
            direction = _DIRECTION_MAP[node.data]
            ports.extend(_extract_tf_direction_ports(node, source_file, callbacks))
        elif node.data == "sv_function_port":
            # (No direction: the previous port's, IEEE 1800 13.3 -- it was
            # always input, so `f(output int a, int b)` read `b` as an input.)
            ports.extend(_extract_sv_function_ports(node, source_file, callbacks, direction))
    return ports


def _extract_tf_direction_ports(
    node: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> list[Port]:
    spec = _TfPortSpec(direction=_DIRECTION_MAP[node.data])
    loc = _loc_from_tree(node, source_file)

    for child in node.children:
        if isinstance(child, Token):
            if child.type == "KW_SIGNED":
                spec.signed = True
            elif child.type == "KW_UNSIGNED":
                spec.signed = False
            elif child.type in _ATOM_TYPE_TOKENS:
                spec.data_type = _ATOM_TYPE_TOKENS[child.type]
            elif child.type in {"KW_LOGIC", "KW_BIT"}:
                # (Dropped: an `output bit` port read x, not 0, until written.)
                spec.data_type = str(child).lower().replace("kw_", "")
            elif child.type == "IDENTIFIER" and spec.data_type is None:
                # A typedef'd port (`input idx_t x;`): the type used to be
                # dropped, leaving a 1-bit port.
                spec.data_type = str(child)
        elif isinstance(child, Tree):
            if child.data == "range":
                spec.width = callbacks.build_range(child, source_file)
            elif child.data == "scoped_identifier":  # (`input p::t x`: dropped too)
                ident = callbacks.build_scoped_identifier(child, source_file)
                spec.data_type = "::".join([*ident.hierarchy, ident.name]) if ident.hierarchy else ident.name
            elif child.data == "list_of_port_identifiers":
                spec.names.extend(callbacks.extract_identifiers(child))
                spec.defaults.update(_port_defaults(child, source_file, callbacks))
            elif child.data == "task_port_type":
                spec.data_type = _extract_task_port_type(child)

    return _ports_from_spec(spec, loc)


def _extract_sv_function_ports(
    node: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
    direction: PortDirection = PortDirection.INPUT,
) -> list[Port]:
    spec = _TfPortSpec(direction=direction)
    loc = _loc_from_tree(node, source_file)

    for child in node.children:
        if isinstance(child, Token):
            if child.type == "KW_SIGNED":
                spec.signed = True
            elif child.type == "KW_UNSIGNED":
                spec.signed = False
            elif child.type in _ATOM_TYPE_TOKENS:
                spec.data_type = _ATOM_TYPE_TOKENS[child.type]
            elif child.type in {"KW_LOGIC", "KW_BIT"}:
                spec.data_type = str(child).lower().replace("kw_", "")
            elif child.type == "IDENTIFIER" and spec.data_type is None:
                spec.data_type = str(child)  # (a typedef'd port, `f(idx_t i)`: its type was dropped)
        elif isinstance(child, Tree):
            if child.data == "range":
                spec.width = callbacks.build_range(child, source_file)
            elif child.data == "scoped_identifier":
                ident = callbacks.build_scoped_identifier(child, source_file)
                spec.data_type = "::".join([*ident.hierarchy, ident.name]) if ident.hierarchy else ident.name
            elif child.data == "list_of_port_identifiers":
                spec.names.extend(callbacks.extract_identifiers(child))
                spec.defaults.update(_port_defaults(child, source_file, callbacks))
            elif child.data == "task_port_type":
                spec.data_type = _extract_task_port_type(child)

    return _ports_from_spec(spec, loc)


def _ports_from_spec(spec: _TfPortSpec, loc) -> list[Port]:
    width = spec.width
    atom_width = INTEGER_ATOM_WIDTHS.get(spec.data_type or "")
    if atom_width is not None and width is None:
        # `input byte x`, `input integer x`: engines size ports from their
        # range, so these used to be 1-bit unsigned ports.
        width = Range(Literal(atom_width - 1, width=32), Literal(0, width=32))
    signed = spec.signed if spec.signed is not None else atom_width is not None
    return [
        Port(
            name=name,
            direction=spec.direction,
            data_type=spec.data_type,
            width=width,
            signed=signed,
            default_value=spec.defaults.get(name),
            loc=loc,
        )
        for name in spec.names
    ]


def _port_defaults(tree: Tree, source_file: str | None, callbacks: _FunctionTaskCallbacks) -> dict[str, Expression]:
    """The default arguments in a ``list_of_port_identifiers`` (``j = a +
    b``): they were dropped, so a call leaving the argument out read x on
    every engine, and compiled's call had too few arguments (ivtest
    sv_port_default12)."""
    out: dict[str, Expression] = {}
    for item in tree.children:
        if not isinstance(item, Tree) or item.data != "port_id_with_dimensions":
            continue
        name = next((str(t) for t in item.children if isinstance(t, Token) and t.type == "PORT_IDENTIFIER"), None)
        expr = next((c for c in item.children if isinstance(c, Tree) and c.data == "expression"), None)
        if name is not None and expr is not None:
            out[name] = callbacks.build_expression(expr, source_file)
    return out


def _extract_task_port_type(tree: Tree) -> str | None:
    """Extract type from task_port_type."""
    for child in tree.children:
        if isinstance(child, Token) and child.type in _TASK_PORT_TYPE_TOKENS:
            return _TASK_PORT_TYPE_TOKENS[child.type]
    return None


def _extract_task_declaration(
    tree: Tree,
    source_file: str | None,
    callbacks: _FunctionTaskCallbacks,
) -> TaskDecl | None:
    """Extract a TaskDecl from a task_declaration parse tree."""
    name = ""
    is_automatic = False
    is_static = False
    ports: list[Port] = []
    local_vars: list[Variable] = []
    params: list[Parameter] = []
    statements: list[Statement] = []
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "TASK_IDENTIFIER":
                name = str(child)
            elif child.type == "KW_AUTOMATIC":
                is_automatic = True
            elif child.type == "KW_STATIC":
                is_static = True
        elif isinstance(child, Tree):
            if child.data == "task_port_list":
                ports.extend(_extract_tf_ports(child, source_file, callbacks))
            elif child.data in ("task_item_declaration", "block_item_declaration"):
                ports.extend(_extract_tf_ports(child, source_file, callbacks))
                # Task-level variable declarations (used to be dropped, so
                # every engine mis-handled them), as for functions.
                # (Old-style: the block_item_declaration is one level down.)
                blocks = (
                    [child]
                    if child.data == "block_item_declaration"
                    else [
                        item
                        for item in child.children
                        if isinstance(item, Tree) and item.data == "block_item_declaration"
                    ]
                )
                for block in blocks:
                    local_vars.extend(_extract_block_item_variables(block, source_file, callbacks))
                    params.extend(callbacks.extract_block_item_parameters(block, source_file))
            elif child.data == "statement_or_null":
                stmt = callbacks.extract_statement(child, source_file)
                if stmt is not None:
                    statements.append(stmt)

    if not name:
        return None

    local_vars = _merge_redeclared_ports(ports, local_vars)
    scope = {name, *(p.name for p in ports), *(v.name for v in local_vars)}
    init_statements = local_initializer_statements(local_vars, scope, automatic=is_automatic)
    body = _combine_function_body([*init_statements, *statements], loc)
    task = TaskDecl(
        name=name,
        is_automatic=is_automatic,
        is_static=is_static,
        ports=ports,
        local_vars=local_vars,
        params=params,
        body=body,
        loc=loc,
    )
    for port in ports:
        port.parent = task
    for variable in local_vars:
        variable.parent = task
    if body:
        body.parent = task
    return task
