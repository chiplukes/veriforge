"""Top-level design, module, interface, and package builders."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from lark import Token, Tree

from ..model.assignments import ContinuousAssign
from ..model.base import VerilogNode
from ..model.behavioral import AlwaysBlock, InitialBlock
from ..model.design import Design, Module
from ..model.expressions import Expression, Identifier
from ..model.functions import FunctionDecl, TaskDecl
from ..model.generate import GenerateCase, GenerateFor, GenerateIf, GenvarDecl
from ..model.instances import DefParam, Instance
from ..model.interface import Interface, Modport, ModportPort
from ..model.nets import Net, NetKind
from ..model.statements import ElaborationTask
from ..model.package import ImportDecl, Package
from ..model.primitives import Primitive
from ..model.parameters import Parameter
from ..model.ports import Port, PortDirection
from ..model.assertions import AssertionItem
from ..model.specify import SpecifyBlock
from ..model.sv_types import ANONYMOUS_TYPE_PREFIX, TypedefDecl
from ..model.variables import Variable, VariableKind
from ._declarations import _net_kind_from_tree
from ._assertions import ASSERTION_ITEM_NODES, extract_assertion_item
from ._primitives import build_primitive
from ._tree_utils import _loc_from_tree

BuildAlwaysFn = Callable[[Tree, str | None], AlwaysBlock | None]
BuildInitialFn = Callable[[Tree, str | None], InitialBlock | None]
ExtractAssignsFn = Callable[[Tree, str | None], list[ContinuousAssign]]
ExtractFunctionFn = Callable[[Tree, str | None], FunctionDecl | None]
ExtractGateFn = Callable[[Tree, str | None], list[Instance]]
ExtractGenerateCaseFn = Callable[[Tree, str | None], GenerateCase | None]
ExtractGenerateForFn = Callable[[Tree, str | None], GenerateFor | None]
ExtractGenerateIfFn = Callable[[Tree, str | None], GenerateIf | None]
ExtractImportFn = Callable[[Tree, str | None], list[ImportDecl]]
ExtractInstanceFn = Callable[[Tree, str | None], list[Instance]]
ExtractNetDeclFn = Callable[[Tree, str | None], tuple[list[Net], list[ContinuousAssign]]]
ExtractParametersFn = Callable[[Tree, str | None, bool], list[Parameter]]
ExtractPortsFn = Callable[[Tree, str | None], list[Port]]
ExtractRegDeclFn = Callable[[Tree, str | None, VariableKind], list[Variable]]
ExtractSvTypeDeclFn = Callable[[Tree, str | None], list[Variable]]
ExtractTaskFn = Callable[[Tree, str | None], TaskDecl | None]
ExtractTypedefFn = Callable[[Tree, str | None], TypedefDecl | None]
ExtractTypedVariableFn = Callable[[Tree, str | None, VariableKind], list[Variable]]

_ROOT_CONTAINERS = frozenset({"verilog", "source_text", "description"})
_VAR_KINDS: dict[str, VariableKind] = {
    "real_declaration": VariableKind.REAL,
    "realtime_declaration": VariableKind.REALTIME,
    "time_declaration": VariableKind.TIME,
    "event_declaration": VariableKind.EVENT,
}
# Declarations that may carry `signed`/`unsigned` (`integer unsigned x;`).
_SV_REG_KINDS: dict[str, VariableKind] = {
    "integer_declaration": VariableKind.INTEGER,
    "byte_declaration": VariableKind.BYTE,
    "shortint_declaration": VariableKind.SHORTINT,
    "int_declaration": VariableKind.INT,
    "longint_declaration": VariableKind.LONGINT,
}
_GENERATE_BOUNDARIES = frozenset(
    {
        "loop_generate_construct",
        "if_generate_construct",
        "case_generate_construct",
        "generate_block",
        "specify_block",
    }
)
_MODULE_WRAPPER_NODES = frozenset(
    {
        "non_port_module_item",
        "module_item",
        "module_or_generate_item",
        "module_or_generate_item_declaration",
        "generate_region",
        "conditional_generate_construct",
    }
)
_MODULE_SKIP_NODES = frozenset({"attribute_instance", "port_declaration"})
_UNMODELED_MODULE_ITEMS = frozenset({"dpi_import_export"})
_DIRECTION_TOKENS = {
    "KW_INPUT": PortDirection.INPUT,
    "KW_OUTPUT": PortDirection.OUTPUT,
    "KW_INOUT": PortDirection.INOUT,
}


@dataclass(frozen=True)
class _DesignBuilderCallbacks:
    extract_parameters: ExtractParametersFn
    extract_package_import_declaration: ExtractImportFn
    extract_ports_from_declarations: ExtractPortsFn
    extract_port_names: ExtractPortsFn
    extract_port_list: Callable[[Tree, str | None], tuple[list[Port], dict[str, Expression | None]]]
    extract_net_declaration: ExtractNetDeclFn
    extract_reg_declaration: ExtractRegDeclFn
    extract_typed_variable: ExtractTypedVariableFn
    extract_module_instantiation: ExtractInstanceFn
    extract_udp_as_instance: ExtractInstanceFn
    extract_gate_instantiation: ExtractGateFn
    extract_continuous_assign: ExtractAssignsFn
    extract_defparams: Callable[[Tree, str | None], list[DefParam]]
    extract_always_construct: BuildAlwaysFn
    extract_always_comb_construct: BuildAlwaysFn
    extract_always_ff_construct: BuildAlwaysFn
    extract_always_latch_construct: BuildAlwaysFn
    extract_initial_construct: BuildInitialFn
    extract_function_declaration: ExtractFunctionFn
    extract_task_declaration: ExtractTaskFn
    extract_genvar_declaration: Callable[[Tree, str | None], GenvarDecl]
    extract_loop_generate: ExtractGenerateForFn
    extract_if_generate: ExtractGenerateIfFn
    extract_case_generate: ExtractGenerateCaseFn
    extract_typedef_declaration: ExtractTypedefFn
    extract_import_declaration: ExtractImportFn
    extract_sv_type_declaration: ExtractSvTypeDeclFn


class _ModuleItems:
    """Accumulator for module body items during extraction."""

    __slots__ = (
        "always_blocks",
        "assertions",
        "continuous_assigns",
        "defparams",
        "functions",
        "generate_blocks",
        "imports",
        "initial_blocks",
        "instances",
        "nets",
        "parameters",
        "ports",
        "specify_blocks",
        "tasks",
        "typedefs",
        "variables",
    )

    def __init__(  # noqa: PLR0913
        self,
        parameters: list[Parameter],
        nets: list[Net],
        variables: list[Variable],
        ports: list[Port],
        instances: list[Instance],
        continuous_assigns: list[ContinuousAssign],
        always_blocks: list[AlwaysBlock],
        initial_blocks: list[InitialBlock],
        functions: list[FunctionDecl],
        tasks: list[TaskDecl],
        generate_blocks: list,
        specify_blocks: list[SpecifyBlock],
        typedefs: list[TypedefDecl] | None = None,
        imports: list[ImportDecl] | None = None,
        defparams: list[DefParam] | None = None,
        assertions: list[AssertionItem] | None = None,
    ):
        self.parameters = parameters
        self.nets = nets
        self.variables = variables
        self.ports = ports
        self.instances = instances
        self.continuous_assigns = continuous_assigns
        self.always_blocks = always_blocks
        self.initial_blocks = initial_blocks
        self.functions = functions
        self.tasks = tasks
        self.generate_blocks = generate_blocks
        self.specify_blocks = specify_blocks
        self.typedefs: list[TypedefDecl] = typedefs if typedefs is not None else []
        self.imports: list[ImportDecl] = imports if imports is not None else []
        self.defparams: list[DefParam] = defparams if defparams is not None else []
        self.assertions: list[AssertionItem] = assertions if assertions is not None else []


@dataclass
class _ModuleContext:
    name: str = ""
    parameters: list[Parameter] = None  # type: ignore[assignment]
    ports: list[Port] = None  # type: ignore[assignment]
    nets: list[Net] = None  # type: ignore[assignment]
    variables: list[Variable] = None  # type: ignore[assignment]
    instances: list[Instance] = None  # type: ignore[assignment]
    continuous_assigns: list[ContinuousAssign] = None  # type: ignore[assignment]
    always_blocks: list[AlwaysBlock] = None  # type: ignore[assignment]
    initial_blocks: list[InitialBlock] = None  # type: ignore[assignment]
    functions: list[FunctionDecl] = None  # type: ignore[assignment]
    tasks: list[TaskDecl] = None  # type: ignore[assignment]
    generate_blocks: list = None  # type: ignore[assignment]
    specify_blocks: list[SpecifyBlock] = None  # type: ignore[assignment]
    typedefs: list[TypedefDecl] = None  # type: ignore[assignment]
    imports: list[ImportDecl] = None  # type: ignore[assignment]
    defparams: list[DefParam] = None  # type: ignore[assignment]
    assertions: list[AssertionItem] = None  # type: ignore[assignment]
    port_expressions: dict[str, Expression | None] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.port_expressions = {}
        self.parameters = []
        self.defparams = []
        self.assertions = []
        self.ports = []
        self.nets = []
        self.variables = []
        self.instances = []
        self.continuous_assigns = []
        self.always_blocks = []
        self.initial_blocks = []
        self.functions = []
        self.tasks = []
        self.generate_blocks = []
        self.specify_blocks = []
        self.typedefs = []
        self.imports = []


@dataclass
class _PackageContext:
    name: str = ""
    parameters: list[Parameter] = None  # type: ignore[assignment]
    typedefs: list[TypedefDecl] = None  # type: ignore[assignment]
    functions: list[FunctionDecl] = None  # type: ignore[assignment]
    tasks: list[TaskDecl] = None  # type: ignore[assignment]
    imports: list[ImportDecl] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.parameters = []
        self.typedefs = []
        self.functions = []
        self.tasks = []
        self.imports = []


# cm:14a41a
def _build_design(
    tree: Tree,
    source_file: str | None,
    source_text: str | None,
    callbacks: _DesignBuilderCallbacks,
) -> Design:
    """Build a Design from a top-level parse tree."""
    modules: list[Module] = []
    interfaces: list[Interface] = []
    packages: list[Package] = []
    primitives: list[Primitive] = []
    built: dict[int, Module] = {}

    for node in _iter_design_declarations(tree):
        if node.data == "module_declaration":
            modules.append(_build_module(node, source_file, source_text, callbacks))
            built[id(node)] = modules[-1]
        elif node.data == "interface_declaration":
            interfaces.append(_build_interface(node, source_file, source_text, callbacks))
            built[id(node)] = interfaces[-1]
        elif node.data == "package_declaration":
            packages.append(_build_package(node, source_file, callbacks))
        elif node.data == "udp_declaration":  # (were dropped)
            primitives.append(build_primitive(node, source_file))
    unit = _build_unit_package(tree, source_file, callbacks)
    if unit is not None:
        packages.insert(0, unit)

    source_files = [source_file] if source_file else []
    design = Design(
        modules=modules,
        source_files=source_files,
        interfaces=interfaces,
        packages=packages,
        primitives=primitives,
        loc=_loc_from_tree(tree, source_file),
    )
    design.timescale_end = _assign_timescales(tree, built)
    return design


_TIME_UNITS = {"s": 0, "ms": -3, "us": -6, "ns": -9, "ps": -12, "fs": -15}
_TIME_VALUE = re.compile(r"(1|10|100)\s*(s|ms|us|ns|ps|fs)$")


def parse_time_value(text: str) -> int:
    """``"10ns"`` -> -8: a time unit or precision as a power of ten of a
    second (IEEE 1800-2017 22.7: 1, 10 or 100 of s, ms, us, ns, ps, fs)."""
    match = _TIME_VALUE.match(text.strip())
    if match is None:
        raise ValueError(f"not a time unit: {text.strip()!r} (1, 10 or 100 of s, ms, us, ns, ps or fs)")
    return _TIME_UNITS[match.group(2)] + len(match.group(1)) - 1


def _timeunits(text: str, unit: int | None, precision: int | None) -> tuple[int | None, int | None]:
    """Apply ``timeunit 1ns / 1ps;`` or ``timeprecision 1ps;`` to *unit*, *precision*."""
    keyword, _, rest = text.rstrip(";").strip().partition(" ")
    values = [part.strip() for part in rest.split("/")]
    if keyword == "timeprecision":
        return unit, parse_time_value(values[0])
    unit = parse_time_value(values[0])
    if len(values) > 1:
        precision = parse_time_value(values[1])
    return unit, precision


def _assign_timescales(tree: Tree, built: dict[int, Module]) -> tuple[int, int] | None:
    """Give each module in *built* (by its tree's id) the `timescale in effect
    before it in source order, then its own ``timeunit``/``timeprecision``;
    returns the one in effect at the end (None if none was set)."""
    current: tuple[int, int] | None = None
    drive: int | None = None  # (`unconnected_drive pull0/pull1: `Module.unconnected_drive`)
    directive = False  # (a `timescale given: later compilation-unit timeunits are ignored, as in Icarus)
    pending: list[Tree | Token] = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, Token):
            if node.type == "TIMESCALE_DIRECTIVE":
                unit, _, precision = str(node)[len("`timescale") :].partition("/")
                current = (parse_time_value(unit), parse_time_value(precision))
                directive = True
                if current[1] > current[0]:
                    raise ValueError(f"`timescale {unit.strip()}/{precision.strip()}: the precision is coarser")
            elif node.type == "RESETALL_DIRECTIVE":
                current = (0, 0)
                directive = False
                drive = None
            elif node.type == "DRIVE_DIRECTIVE":
                text = str(node)
                drive = int(text[-1]) if text.startswith("`unconnected") else None
            elif node.type == "TIMEUNITS" and not directive:  # (outside a module: for what follows)
                base = current or (0, 0)
                unit_v, precision_v = _timeunits(str(node), base[0], base[1])
                current = (
                    unit_v if unit_v is not None else base[0],
                    precision_v if precision_v is not None else base[1],
                )
            continue
        module = built.get(id(node))
        if module is not None:
            module.unconnected_drive = drive
            own = [str(c) for c in node.children if isinstance(c, Token) and c.type == "TIMEUNITS"]
            if own:
                base = current or (0, 0)
                unit_o: int | None = base[0]
                precision_o: int | None = base[1]
                for text in own:
                    unit_o, precision_o = _timeunits(text, unit_o, precision_o)
                module.timescale = (
                    unit_o if unit_o is not None else base[0],
                    precision_o if precision_o is not None else base[1],
                )
            else:
                module.timescale = current
            # (A directive inside its body: for the modules after it.)
            pending.extend(reversed([c for c in node.children if isinstance(c, Token) and c.type != "TIMEUNITS"]))
            continue
        if node.data in ("module_declaration", "interface_declaration", "package_declaration"):
            continue
        pending.extend(reversed(node.children))  # (in source order)
    return current


def _build_unit_package(tree: Tree, source_file: str | None, callbacks: _DesignBuilderCallbacks) -> Package | None:
    """The compilation-unit declarations (outside every module, package and
    interface) as the implicit `UNIT_PACKAGE`, None when there are none."""
    from veriforge.model.package import UNIT_PACKAGE  # noqa: PLC0415

    ctx = _PackageContext()
    found = False
    for node in tree.iter_subtrees_topdown():
        if node.data != "description":
            continue
        for child in node.children:
            if isinstance(child, Tree) and child.data == "package_item":
                _extract_package_item(child, source_file, ctx, callbacks)
                found = True
    if not found:
        return None
    pkg = Package(
        name=UNIT_PACKAGE,
        parameters=ctx.parameters,
        typedefs=ctx.typedefs,
        functions=ctx.functions,
        tasks=ctx.tasks,
        imports=ctx.imports,
        loc=_loc_from_tree(tree, source_file),
    )
    _attach_package_children(pkg, ctx)
    add_inline_member_types(pkg.typedefs, pkg)
    return pkg


def _iter_design_declarations(tree: Tree) -> Iterable[Tree]:
    if tree.data in {"module_declaration", "interface_declaration", "package_declaration"}:
        yield tree
        return

    if tree.data in _ROOT_CONTAINERS:
        yield from _iter_matching_declarations(tree.iter_subtrees_topdown())
        return

    yield from _iter_matching_declarations(tree.iter_subtrees_topdown())


def _iter_matching_declarations(nodes: Iterable[Tree]) -> Iterable[Tree]:
    for node in nodes:
        if node.data in {"module_declaration", "interface_declaration", "package_declaration", "udp_declaration"}:
            yield node


def _build_module(
    tree: Tree,
    source_file: str | None,
    source_text: str | None,
    callbacks: _DesignBuilderCallbacks,
) -> Module:
    """Build a Module from a module_declaration tree node."""
    ctx = _ModuleContext()
    header_params: list[Parameter] = []

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "MODULE_IDENTIFIER":
                ctx.name = str(child)
        elif isinstance(child, Tree):
            _update_module_context(ctx, child, source_file, source_text, callbacks)
            if child.data == "module_parameter_port_list":
                header_params = list(ctx.parameters)

    _localize_body_parameters(ctx.parameters, header_params)
    module = Module(
        name=ctx.name,
        parameters=ctx.parameters,
        ports=ctx.ports,
        nets=ctx.nets,
        variables=ctx.variables,
        instances=ctx.instances,
        continuous_assigns=ctx.continuous_assigns,
        loc=_loc_from_tree(tree, source_file),
    )
    module.always_blocks = ctx.always_blocks
    module.initial_blocks = ctx.initial_blocks
    module.functions = ctx.functions
    module.tasks = ctx.tasks
    module.generate_blocks = ctx.generate_blocks
    module.specify_blocks = ctx.specify_blocks
    module.typedefs = ctx.typedefs
    module.imports = ctx.imports
    module.defparams = ctx.defparams
    module.port_expressions = ctx.port_expressions
    module.assertions = ctx.assertions
    module.lifetime = _header_lifetime(tree)
    _attach_module_children(module, ctx)
    hoist_local_anonymous_types(module)
    add_inline_member_types(module.typedefs, module)
    return module


def hoist_local_anonymous_types(module: Module) -> None:  # cm:3e81d7
    """Add the anonymous types of block and subprogram locals (`struct packed
    {...} s;` in a function; `Variable.anonymous_type`) to the module's
    typedefs, marked `local`, so type lookups find them as they do a
    module-level one. Two locals `s` in different scopes get distinct names."""
    names = {td.name for td in module.typedefs}
    seen: set[int] = set()
    for var in list(module.find(Variable)):
        typedef = var.anonymous_type
        if typedef is None:
            continue
        if id(typedef) not in seen:
            seen.add(id(typedef))
            base, n = typedef.name, 1
            while typedef.name in names:
                typedef.name = f"{base}_{n}"
                n += 1
            names.add(typedef.name)
            typedef.inline = True
            typedef.parent = module
            module.typedefs.append(typedef)
        var.type_name = typedef.name


def add_inline_member_types(typedefs: list[TypedefDecl], parent: VerilogNode) -> None:
    """Put the anonymous types of struct/union members (`struct packed {...}
    words;` inside a union; `StructField.anonymous_type`) into *typedefs*,
    each just before the type that uses it, marked `inline`, under a name
    unique among *typedefs*; the member's `data_type` names it, so it is
    laid out as a member of a named type is."""
    names = {td.name for td in typedefs}
    out: list[TypedefDecl] = []
    seen: set[int] = set()

    def visit(td: TypedefDecl) -> None:
        for st in (td.struct_type, td.union_type):
            for field in st.fields if st is not None else ():
                nested = field.anonymous_type
                if nested is None:
                    continue
                if id(nested) not in seen:
                    seen.add(id(nested))
                    visit(nested)
                    base, n = nested.name, 1
                    while nested.name in names:
                        nested.name = f"{base}_{n}"
                        n += 1
                    names.add(nested.name)
                    nested.inline = True
                    nested.parent = parent
                    out.append(nested)
                field.data_type = nested.name

    for td in typedefs:
        visit(td)
        out.append(td)
    typedefs[:] = out


def _header_lifetime(tree: Tree) -> str | None:
    """`module automatic m;`: the lifetime keyword of a module or interface header."""
    for child in tree.children:
        if isinstance(child, Token) and child.type in ("KW_STATIC", "KW_AUTOMATIC"):
            return str(child)
    return None


def _localize_body_parameters(parameters: list[Parameter], header_params: list[Parameter]) -> None:
    """A body ``parameter`` of a module or interface with a ``#(...)`` parameter
    list is a localparam (IEEE 1800 6.20.1): an instance can't override it, and
    the emitter keeps it out of the header."""
    if not any(not p.is_local for p in header_params):
        return
    header = {id(p) for p in header_params}
    for param in parameters:
        if id(param) not in header:
            param.is_local = True


def _wraps_port_declaration(module_item: Tree) -> bool:
    """True if a `module_item` node's only child is a `port_declaration`.

    Distinguishes a non-ANSI port's body-level `input`/`output`/`inout`
    re-declaration (a direct `module_item` -> `port_declaration` child,
    parsed as its own module item, separate from `non_port_module_item`)
    from every other kind of module item.
    """
    return (
        len(module_item.children) == 1
        and isinstance(module_item.children[0], Tree)
        and module_item.children[0].data == "port_declaration"
    )


def _merge_ports_by_name(ports: list[Port], new_ports: list[Port]) -> None:
    """Merge non-ANSI body-declared ports into an existing port list by name.

    The header's `list_of_ports` already contributed a directionless,
    widthless stub `Port` for each name (see `extract_port_names`) --
    `new_ports` (from this same name's body-level `port_declaration`)
    carries the REAL direction/width/signedness for the identical port,
    not a separate one, so it replaces the stub in place rather than
    appending a duplicate. A name the header lists twice (`module id(a, a);`,
    two ports of the one net) gets the declaration at both places (the first
    stayed a 1-bit input; ivtest inout).
    """
    by_name: dict[str, list[int]] = {}
    for i, p in enumerate(ports):
        by_name.setdefault(p.name, []).append(i)
    for new_port in new_ports:
        indexes = by_name.get(new_port.name)
        if indexes:
            for idx in indexes:
                ports[idx] = new_port
        else:
            by_name[new_port.name] = [len(ports)]
            ports.append(new_port)


def _update_module_context(
    ctx: _ModuleContext,
    child: Tree,
    source_file: str | None,
    source_text: str | None,
    callbacks: _DesignBuilderCallbacks,
) -> None:
    if child.data == "module_parameter_port_list":
        ctx.parameters.extend(callbacks.extract_parameters(child, source_file, False))
    elif child.data == "package_import_declaration":
        ctx.imports.extend(callbacks.extract_package_import_declaration(child, source_file))
    elif child.data == "list_of_port_declarations":
        ctx.ports.extend(callbacks.extract_ports_from_declarations(child, source_file))
    elif child.data == "list_of_ports":
        ports, ctx.port_expressions = callbacks.extract_port_list(child, source_file)
        ctx.ports.extend(ports)
    elif child.data == "module_item" and _wraps_port_declaration(child):
        # Non-ANSI (Verilog-1995 style) port: `module t(a); input [7:0] a; ...`
        # declares the bare name in the header's `list_of_ports` (handled by
        # `extract_port_names` above, which can only produce a directionless,
        # widthless INPUT stub -- the name is all that's available there) and
        # separately re-declares its direction/width/signedness in the module
        # body as its own `port_declaration` statement, structurally identical
        # to the `port_declaration` nodes ANSI-style ports carry inline in
        # their header (`extract_ports_from_declarations` above already knows
        # how to pull a `Port` out of one). This body-level declaration is the
        # ONLY place a non-ANSI port's real width/direction/signedness ever
        # appears -- `_MODULE_SKIP_NODES` (in `_extract_module_items`'s own
        # dispatch) intentionally skips `port_declaration` nodes to avoid
        # double-processing the ANSI case (already consumed via
        # `list_of_port_declarations` above), but that same skip silently
        # discarded non-ANSI declarations entirely, leaving every port name
        # from `list_of_ports` as a directionless 1-bit stub with no width --
        # `sim/vm/compiler.py` and friends then auto-register the signal at a
        # default width of 1 on first reference, silently truncating every
        # non-ANSI-declared signal. Confirmed cross-engine for `module t(a3,
        # ...); input [62:0] a3; ...`: `a3[28:10]` read a byte-vector that had
        # collapsed to 1 bit. Reuses the very same extraction the ANSI header
        # path already trusts, then merges each result into `ctx.ports` BY
        # NAME (replacing the header's placeholder stub) rather than
        # appending, since the header's `list_of_ports` entry and this
        # body declaration describe the SAME port, not two different ones.
        _merge_ports_by_name(ctx.ports, callbacks.extract_ports_from_declarations(child, source_file))
    elif child.data in ("non_port_module_item", "module_item"):
        items = _ModuleItems(
            ctx.parameters,
            ctx.nets,
            ctx.variables,
            ctx.ports,
            ctx.instances,
            ctx.continuous_assigns,
            ctx.always_blocks,
            ctx.initial_blocks,
            ctx.functions,
            ctx.tasks,
            ctx.generate_blocks,
            ctx.specify_blocks,
            ctx.typedefs,
            ctx.imports,
            ctx.defparams,
            ctx.assertions,
        )
        _extract_module_items(child, source_file, items, source_text, callbacks)


def _attach_module_children(module: Module, ctx: _ModuleContext) -> None:
    for child in (
        *ctx.parameters,
        *ctx.ports,
        *ctx.nets,
        *ctx.variables,
        *ctx.instances,
        *ctx.continuous_assigns,
        *ctx.always_blocks,
        *ctx.initial_blocks,
        *ctx.functions,
        *ctx.tasks,
        *ctx.generate_blocks,
        *ctx.specify_blocks,
        *ctx.typedefs,
        *ctx.imports,
        *ctx.defparams,
        *ctx.assertions,
    ):
        child.parent = module


def _build_interface(
    tree: Tree,
    source_file: str | None,
    source_text: str | None,
    callbacks: _DesignBuilderCallbacks,
) -> Interface:
    """Build an Interface from an interface_declaration tree node: a module's
    items (through the module builder) plus its modports."""
    ctx = _ModuleContext()
    header_params: list[Parameter] = []
    modports: list[Modport] = []

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "MODULE_IDENTIFIER":
                ctx.name = str(child)
        elif isinstance(child, Tree):
            if child.data == "interface_item":
                found = [n for n in child.children if isinstance(n, Tree) and n.data == "modport_declaration"]
                if found:
                    modport = _extract_modport_declaration(found[0], source_file)
                    if modport is not None:
                        modports.append(modport)
                    continue
                child = Tree("non_port_module_item", child.children, getattr(child, "_meta", None))  # noqa: PLW2901
            _update_module_context(ctx, child, source_file, source_text, callbacks)
            if child.data == "module_parameter_port_list":
                header_params = list(ctx.parameters)

    _localize_body_parameters(ctx.parameters, header_params)
    iface = Interface(
        name=ctx.name,
        parameters=ctx.parameters,
        ports=ctx.ports,
        nets=ctx.nets,
        variables=ctx.variables,
        instances=ctx.instances,
        continuous_assigns=ctx.continuous_assigns,
        modports=modports,
        typedefs=ctx.typedefs,
        imports=ctx.imports,
        loc=_loc_from_tree(tree, source_file),
    )
    iface.always_blocks = ctx.always_blocks
    iface.initial_blocks = ctx.initial_blocks
    iface.functions = ctx.functions
    iface.tasks = ctx.tasks
    iface.generate_blocks = ctx.generate_blocks
    iface.defparams = ctx.defparams
    iface.assertions = ctx.assertions
    iface.lifetime = _header_lifetime(tree)
    _attach_module_children(iface, ctx)
    hoist_local_anonymous_types(iface)
    add_inline_member_types(iface.typedefs, iface)
    for modport in modports:
        modport.parent = iface
    return iface


def _extract_modport_declaration(tree: Tree, source_file: str | None) -> Modport | None:
    """Extract a Modport from a modport_declaration tree node."""
    name = ""
    ports: list[ModportPort] = []
    previous = PortDirection.INPUT

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "MODULE_IDENTIFIER" and not name:
                name = str(child)
        elif isinstance(child, Tree) and child.data == "modport_port_declaration":
            direction, sig_name = _extract_modport_port(child, previous)
            previous = direction
            if sig_name:
                ports.append(
                    ModportPort(
                        name=sig_name,
                        direction=direction,
                        loc=_loc_from_tree(child, source_file),
                    )
                )

    if name:
        return Modport(name=name, ports=ports, loc=_loc_from_tree(tree, source_file))
    return None


def _extract_modport_port(tree: Tree, previous: PortDirection = PortDirection.INPUT) -> tuple[PortDirection, str]:
    """Extract direction and signal name from a modport_port_declaration node
    (without a direction: *previous*, the one before it in the list)."""
    direction = previous
    sig_name = ""
    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "MODULE_IDENTIFIER":
                sig_name = str(child)
            elif child.type in _DIRECTION_TOKENS:
                direction = _DIRECTION_TOKENS[child.type]
    return direction, sig_name


def _build_package(
    tree: Tree,
    source_file: str | None,
    callbacks: _DesignBuilderCallbacks,
) -> Package:
    """Build a Package from a package_declaration tree node."""
    ctx = _PackageContext()

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "MODULE_IDENTIFIER":
                ctx.name = str(child)
        elif isinstance(child, Tree) and child.data == "package_item":
            _extract_package_item(child, source_file, ctx, callbacks)

    pkg = Package(
        name=ctx.name,
        parameters=ctx.parameters,
        typedefs=ctx.typedefs,
        functions=ctx.functions,
        tasks=ctx.tasks,
        imports=ctx.imports,
        loc=_loc_from_tree(tree, source_file),
    )
    _attach_package_children(pkg, ctx)
    add_inline_member_types(pkg.typedefs, pkg)
    return pkg


def _attach_package_children(pkg: Package, ctx: _PackageContext) -> None:
    for child in (*ctx.parameters, *ctx.typedefs, *ctx.functions, *ctx.tasks, *ctx.imports):
        child.parent = pkg


def _extract_package_item(
    tree: Tree,
    source_file: str | None,
    ctx: _PackageContext,
    callbacks: _DesignBuilderCallbacks,
) -> None:
    """Extract declarations from a package_item node."""
    for child in tree.children:
        if not isinstance(child, Tree):
            continue
        if child.data == "parameter_declaration":
            ctx.parameters.extend(callbacks.extract_parameters(child, source_file, False))
        elif child.data == "local_parameter_declaration":
            ctx.parameters.extend(callbacks.extract_parameters(child, source_file, True))
        elif child.data == "typedef_declaration":
            typedef = callbacks.extract_typedef_declaration(child, source_file)
            if typedef:
                ctx.typedefs.append(typedef)
        elif child.data == "function_declaration":
            func = callbacks.extract_function_declaration(child, source_file)
            if func:
                ctx.functions.append(func)
        elif child.data == "task_declaration":
            task = callbacks.extract_task_declaration(child, source_file)
            if task:
                ctx.tasks.append(task)
        elif child.data == "import_declaration":
            ctx.imports.extend(callbacks.extract_import_declaration(child, source_file))
        else:
            loc = _loc_from_tree(child, source_file)
            raise ValueError(f"Unhandled package item node '{child.data}' at {loc}")


def _extract_module_items(  # noqa: PLR0912
    tree: Tree,
    source_file: str | None,
    items: _ModuleItems,
    source_text: str | None,
    callbacks: _DesignBuilderCallbacks,
) -> None:
    """Extract nets, variables, parameters, instances, and assigns from module item nodes."""
    for node in _iter_module_constructs(tree):
        if node.data == "net_declaration":
            decl_nets, decl_assigns = callbacks.extract_net_declaration(node, source_file)
            items.nets.extend(decl_nets)
            items.continuous_assigns.extend(decl_assigns)
        elif node.data == "reg_declaration":
            items.variables.extend(callbacks.extract_reg_declaration(node, source_file, VariableKind.REG))
        elif node.data == "logic_declaration":
            items.variables.extend(callbacks.extract_reg_declaration(node, source_file, VariableKind.LOGIC))
        elif node.data == "bit_declaration":
            items.variables.extend(callbacks.extract_reg_declaration(node, source_file, VariableKind.BIT))
        elif node.data in _VAR_KINDS:
            items.variables.extend(callbacks.extract_typed_variable(node, source_file, _VAR_KINDS[node.data]))
        elif node.data in _SV_REG_KINDS:
            items.variables.extend(callbacks.extract_reg_declaration(node, source_file, _SV_REG_KINDS[node.data]))
        elif node.data == "local_parameter_declaration":
            items.parameters.extend(callbacks.extract_parameters(node, source_file, True))
        elif node.data == "parameter_declaration":
            items.parameters.extend(callbacks.extract_parameters(node, source_file, False))
        elif node.data == "specparam_declaration":
            # (Local parameters; they were dropped, and read x. ivtest specparam1)
            items.parameters.extend(callbacks.extract_parameters(node, source_file, True))
        elif node.data == "module_instantiation":
            items.instances.extend(callbacks.extract_module_instantiation(node, source_file))
        elif node.data == "udp_instantiation":
            items.instances.extend(callbacks.extract_udp_as_instance(node, source_file))
        elif node.data == "gate_instantiation":
            items.instances.extend(callbacks.extract_gate_instantiation(node, source_file))
        elif node.data == "continuous_assign":
            items.continuous_assigns.extend(callbacks.extract_continuous_assign(node, source_file))
        elif node.data == "parameter_override":
            items.defparams.extend(callbacks.extract_defparams(node, source_file))
        elif node.data in _UNMODELED_MODULE_ITEMS:
            continue
        else:
            _extract_non_declaration_module_item(node, source_file, source_text, items, callbacks)


def _extract_non_declaration_module_item(  # noqa: PLR0912
    node: Tree,
    source_file: str | None,
    source_text: str | None,
    items: _ModuleItems,
    callbacks: _DesignBuilderCallbacks,
) -> None:
    if node.data == "always_construct":
        _append_optional(items.always_blocks, callbacks.extract_always_construct(node, source_file))
    elif node.data == "always_comb_construct":
        _append_optional(items.always_blocks, callbacks.extract_always_comb_construct(node, source_file))
    elif node.data == "deferred_immediate_assertion_item":
        # (`assert final (e);` as a module item: an always_comb running the assertion, IEEE 1800-2017 16.4.)
        assertion = Tree("immediate_assertion_statement", node.children, meta=node.meta)
        statement = Tree(
            "statement", [Tree("procedural_assertion_statement", [assertion], meta=node.meta)], meta=node.meta
        )
        comb = Tree("always_comb_construct", [Token("KW_ALWAYS_COMB", "always_comb"), statement], meta=node.meta)
        _append_optional(items.always_blocks, callbacks.extract_always_comb_construct(comb, source_file))
    elif node.data == "always_ff_construct":
        _append_optional(items.always_blocks, callbacks.extract_always_ff_construct(node, source_file))
    elif node.data == "always_latch_construct":
        _append_optional(items.always_blocks, callbacks.extract_always_latch_construct(node, source_file))
    elif node.data in ("initial_construct", "final_construct"):  # (a FinalBlock goes with them)
        _append_optional(items.initial_blocks, callbacks.extract_initial_construct(node, source_file))
    elif node.data == "function_declaration":
        _append_optional(items.functions, callbacks.extract_function_declaration(node, source_file))
    elif node.data == "task_declaration":
        _append_optional(items.tasks, callbacks.extract_task_declaration(node, source_file))
    elif node.data == "genvar_declaration":
        items.generate_blocks.append(callbacks.extract_genvar_declaration(node, source_file))
    elif node.data == "loop_generate_construct":
        _append_optional(items.generate_blocks, callbacks.extract_loop_generate(node, source_file))
    elif node.data == "if_generate_construct":
        _append_optional(items.generate_blocks, callbacks.extract_if_generate(node, source_file))
    elif node.data == "case_generate_construct":
        _append_optional(items.generate_blocks, callbacks.extract_case_generate(node, source_file))
    elif node.data == "specify_block":
        items.specify_blocks.append(_extract_specify_block(node, source_file, source_text))
        # Its specparams are the module's too (emitted with the block's text).
        for decl in (t for t in node.iter_subtrees_topdown() if t.data == "specparam_declaration"):
            for param in callbacks.extract_parameters(decl, source_file, True):
                param.in_specify = True
                items.parameters.append(param)
    elif node.data in ASSERTION_ITEM_NODES:
        items.assertions.append(extract_assertion_item(node, source_file))
    elif node.data == "typedef_declaration":
        _append_optional(items.typedefs, callbacks.extract_typedef_declaration(node, source_file))
    elif node.data == "import_declaration":
        items.imports.extend(callbacks.extract_import_declaration(node, source_file))
    elif node.data == "sv_type_declaration":
        items.variables.extend(callbacks.extract_sv_type_declaration(node, source_file))
    elif node.data == "anonymous_type_declaration":
        typedef, variables = _anonymous_type_declaration(node, source_file, callbacks)
        _append_optional(items.typedefs, typedef)
        items.variables.extend(variables)
    elif node.data == "typed_net_declaration":
        _typed_net_declaration(node, source_file, items, callbacks)
    elif node.data == "elaboration_system_task":
        # (With the generate constructs: elaboration runs it, per instance.)
        from .tree_to_model import _extract_system_task_enable  # noqa: PLC0415

        call = _extract_system_task_enable(node, source_file)
        items.generate_blocks.append(ElaborationTask(call.task_name, call.arguments, loc=call.loc))
    else:
        loc = _loc_from_tree(node, source_file)
        raise ValueError(f"Unhandled module item node '{node.data}' at {loc}")


def _typed_net_declaration(
    node: Tree, source_file: str | None, items: _ModuleItems, callbacks: _DesignBuilderCallbacks
) -> None:
    """`wire pair_t p = e;`, `wire struct packed {...} w;`: variables of the
    type, as the declaration without `wire` gives, whose declaration
    assignment is a continuous assign (a net's, IEEE 1800-2017 10.3.1) rather
    than an initial value. (A variable with continuous drivers only behaves
    as the net does: sim/net_drivers.py resolves several of them.)"""
    type_node, *rest = node.children[1:]
    ids = [
        Tree("sv_type_var_id", [Token("VARIABLE_IDENTIFIER", str(c.children[0])), *c.children[1:]], meta=c.meta)
        if isinstance(c, Tree) and c.data == "typed_net_id"
        else c
        for c in rest
    ]
    anonymous = isinstance(type_node, Tree) and type_node.data != "scoped_identifier"
    decl = Tree("anonymous_type_declaration" if anonymous else "sv_type_declaration", [type_node, *ids], meta=node.meta)
    if decl.data == "anonymous_type_declaration":
        typedef, variables = _anonymous_type_declaration(decl, source_file, callbacks)
        _append_optional(items.typedefs, typedef)
    else:
        variables = callbacks.extract_sv_type_declaration(decl, source_file)
    net_kind = _net_kind_from_tree(node.children[0]) if isinstance(node.children[0], Tree) else NetKind.WIRE
    for var in variables:
        var.net_kind = net_kind
        if var.initial_value is not None:
            items.continuous_assigns.append(
                ContinuousAssign(lhs=Identifier(var.name), rhs=var.initial_value, loc=var.loc)
            )
            var.initial_value = None
    items.variables.extend(variables)


def _anonymous_type_declaration(
    node: Tree, source_file: str | None, callbacks: _DesignBuilderCallbacks
) -> tuple[TypedefDecl | None, list[Variable]]:
    """`enum {A, B} c, d;`: a typedef marked anonymous, named after the first
    variable, and the variables of that type (through the ordinary typedef
    and typed-declaration extractors, on the equivalent trees)."""
    type_tree, *rest = node.children
    first = next(
        str(t)
        for c in rest
        if isinstance(c, Tree) and c.data == "sv_type_var_id"
        for t in c.children
        if isinstance(t, Token) and t.type == "VARIABLE_IDENTIFIER"
    )
    name = f"{ANONYMOUS_TYPE_PREFIX}{first}"
    typedef = callbacks.extract_typedef_declaration(
        Tree("typedef_declaration", [type_tree, Token("VARIABLE_IDENTIFIER", name)], meta=node.meta), source_file
    )
    if typedef is not None:
        typedef.anonymous = True
    decl = Tree("sv_type_declaration", [Token("SV_TYPE_NAME", name), *rest], meta=node.meta)
    return typedef, callbacks.extract_sv_type_declaration(decl, source_file)


def _append_optional(target: list, item) -> None:
    if item:
        target.append(item)


def _extract_specify_block(node: Tree, source_file: str | None, source_text: str | None) -> SpecifyBlock:
    specify_src: str | None = None
    if source_text and hasattr(node.meta, "line") and hasattr(node.meta, "end_line"):
        src_lines = source_text.splitlines(keepends=True)
        start_line = node.meta.line - 1
        end_line = node.meta.end_line
        if 0 <= start_line < len(src_lines) and end_line <= len(src_lines):
            specify_src = "".join(src_lines[start_line:end_line]).strip()
    return SpecifyBlock(
        raw_tree=node,
        source_text=specify_src,
        loc=_loc_from_tree(node, source_file),
    )


def _iter_module_constructs(root: Tree) -> Iterable[Tree]:
    """Yield construct-level nodes, descending wrappers and stopping at generate/specify boundaries."""
    for child in root.children:
        if isinstance(child, Tree):
            if child.data in _MODULE_SKIP_NODES:
                continue
            if child.data in _GENERATE_BOUNDARIES:
                yield child
            elif child.data in _MODULE_WRAPPER_NODES:
                yield from _iter_module_constructs(child)
            else:
                yield child
