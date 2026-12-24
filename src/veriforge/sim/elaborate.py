"""Hierarchy elaboration: flatten module instances into a single module.

Given a top-level module with submodule instances, this pass produces a
single flat module where:
  - All submodule signals are renamed with a hierarchical prefix
    (e.g., ``u1.clk``, ``u1.count``)
  - Port connections become continuous assigns bridging parent ↔ child signals
  - Submodule always/initial blocks and continuous assigns are deep-copied,
    with identifiers renamed to use the hierarchical prefix
  - Recursion handles arbitrary depth of hierarchy

The flat module can then be simulated by any engine (reference, VM, compiled)
without engine-level hierarchy awareness.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from typing import TypeVar
from functools import lru_cache
from collections.abc import Callable, Collection, Iterable, Mapping

from lark.exceptions import UnexpectedInput

from ..model.assignments import ContinuousAssign
from ..model.base import VerilogNode
from ..model.behavioral import AlwaysBlock, FinalBlock, InitialBlock
from ..model.design import Design, Module
from ..model.package import UNIT_PACKAGE, ImportDecl
from ..model.functions import FunctionDecl, TaskDecl
from ..model.expressions import (
    AssignmentPattern,
    BitSelect,
    BinaryOp,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    PartSelect,
    Replication,
    Range,
    RangeSelect,
    StreamingConcatenation,
    StringLiteral,
    TernaryOp,
    UnaryOp,
    WidthCast,
)
from ..model.generate import GenerateBlock, GenerateCase, GenerateFor, GenerateIf, GenvarDecl
from ..model.instances import WILDCARD_PORT, DefParam, Instance, PortConnection, expand_wildcard_connections
from ..model.nets import Net, NetKind
from .gates import lower_gate_primitives
from .udps import lower_udp_instances
from .net_drivers import PORT_INPUT_ATTR, PORT_OUTPUT_ATTR
from .value import Value
from ..model.parameters import Parameter
from ..model.ports import Port, PortDirection
from ..model.statements import (
    BlockingAssign,
    BreakStatement,
    CaseStatement,
    ContinueStatement,
    ElaborationTask,
    EventTrigger,
    ForLoop,
    IfStatement,
    ParBlock,
    RepeatLoop,
    ReturnStatement,
    SeqBlock,
    SystemTaskCall,
    TaskEnable,
    WhileLoop,
)
from ..model.sv_types import TypedefDecl
from ..model.variables import INTEGER_ATOM_WIDTHS, SIGNED_KINDS, Variable, VariableKind
from ..semantics import COMB_FUNCTION_READS_ATTR, const_div, const_mod, const_pow, const_shl

SYNTH_LOCAL_LOOP_PREFIX = "__vt_local_for_"
SYNTH_LOCAL_BLOCK_PREFIX = "__vt_local_blk_"
# `vm`/`vm-fast`/`compiler.py`'s and `compiled`/`codegen.py`'s own
# per-memory dirty-tracking helper signal (`f"__mem_{mid}_wr"`) -- an
# internal implementation detail, never something a real design declared,
# but registered as an ordinary signal so it participates in the same
# sensitivity/dirty machinery as everything else. Excluded here for the
# same reason as the two prefixes above: VCD tracing
# (`trace.py::VcdTraceSession`) calls `is_synthesized_local_name` on every
# name `signal_names()` returns, and this one leaking through named a
# meaningless internal signal right alongside the design's own.
SYNTH_MEM_MARKER_PREFIX = "__mem_"

# A FinalBlock's instance path in the flattened module (`m1.l1`; absent in
# the top), recorded by _inline_logic for testbench.take_final_blocks.
FINAL_SCOPE_ATTR = "__vf_final_scope"
# A process's place in time 0's start order, which flattening reorders
# children first: `start_key`.
START_KEY_ATTR = "__vf_start_key"
_OWN_SCOPE = 1 << 30
_T = TypeVar("_T")


def start_key(block: VerilogNode) -> tuple[int, ...]:
    """Where *block* (an always or initial block of a flattened module)
    starts at time 0, as Icarus starts them: a smaller key first. An
    instance's processes (its own instances' first, instances in
    declaration order) go ahead of its parent's own, which go in source
    order (`flatten_module`)."""
    key: tuple[int, ...] | None = block.attributes.get(START_KEY_ATTR)  # type: ignore[assignment]
    if key is None:
        return (_OWN_SCOPE, block.loc.line if block.loc else 0)
    return key


def check_signed_declarations(module: Module) -> None:
    """Log declared-signed nets, variables, ports, and parameters at debug level.

    Signedness propagation is implemented (item 10 step 2); this function now
    serves as a diagnostic aid rather than a warning.
    """
    import logging

    _log = logging.getLogger(__name__)
    signed_signals: list[str] = []

    for net in module.nets:
        if net.signed:
            signed_signals.append(f"net '{net.name}'")

    for var in module.variables:
        if var.signed:
            signed_signals.append(f"variable '{var.name}'")

    for port in module.ports:
        if port.signed:
            signed_signals.append(f"port '{port.name}'")

    for param in module.parameters:
        if param.signed:
            signed_signals.append(f"parameter '{param.name}'")

    if not signed_signals:
        return

    signal_list = ", ".join(signed_signals)
    _log.debug(
        "Module '%s' has declared-signed signals: %s.",
        module.name,
        signal_list,
    )


def check_input_port_init(module: Module, design: Design | None = None) -> None:
    """Warn about input ports that carry default values.

    The default is the value an instance that leaves the port unconnected
    drives it with (IEEE 1800-2017 23.2.2.4; ``_wire_port_connections``), not
    an initial value: the top module's input is the testbench's to drive.
    Warn at WARNING level so users see it during simulation without having to
    run ``veriforge lint``.
    """
    import logging

    _log = logging.getLogger(__name__)
    modules_to_check = list(design.modules) if design is not None else [module]
    seen: set[str] = set()
    for mod in modules_to_check:
        if mod.name in seen:
            continue
        seen.add(mod.name)
        for port in mod.ports:
            if port.direction == PortDirection.INPUT and port.default_value is not None:
                _log.warning(
                    "Module '%s': input port '%s' has a default value — used only where an instance leaves it unconnected",
                    mod.name,
                    port.name,
                )


def is_synthesized_local_name(name: str) -> bool:
    """Return True for internal, synthesized signals that shouldn't be
    user-visible in a trace: process-local loop/block variables, or a
    per-memory dirty-tracking marker signal."""
    return name.startswith((SYNTH_LOCAL_LOOP_PREFIX, SYNTH_LOCAL_BLOCK_PREFIX, SYNTH_MEM_MARKER_PREFIX))


def expand_array_concat_operands(module: Module) -> None:
    """Expand any bare unpacked-array identifier used as a `Concatenation`
    part into that array's individual elements, ascending index order.

    Plain `{}` concatenation syntactically forbids unpacked-array operands
    in real SystemVerilog; the only way to concatenate one is the
    streaming concatenation operator (`{>>{a, b}}`, IEEE 1800-2017
    SS11.4.14.1), which streams each unpacked-array operand out
    element-by-element before concatenating. Since `{>>{...}}` with no
    slice size is otherwise identical to plain concatenation, it's parsed
    straight into an ordinary `Concatenation` node (see
    `_build_streaming_concatenation` in transforms/_expressions.py) --
    this pass performs the one piece of semantic work that couldn't
    happen at parse time (each operand's *type* -- whether it's even an
    array -- isn't known until the signal table exists).

    Runs unconditionally (mirrors `materialize_process_locals`'s call
    site in `Simulator.__init__`), engine-agnostic: by the time any
    engine registers signals, every `Concatenation.parts` list is already
    fully scalar, so no engine needs its own array-operand handling.
    """
    array_bounds: dict[str, tuple[int, int]] = {}  # name -> (lo, hi), lo <= hi
    param_env = _build_param_env(module)
    for collection in (module.nets, module.variables, module.ports):
        for sig in collection:
            dims = getattr(sig, "dimensions", None)
            if not dims:
                continue
            dim = dims[0]
            try:
                a = _eval_const_expr(dim.msb, param_env)
                b = _eval_const_expr(dim.lsb, param_env)
            except (ValueError, TypeError):
                continue
            if isinstance(a, int) and isinstance(b, int):
                array_bounds[sig.name] = (min(a, b), max(a, b))

    if not array_bounds:
        return

    def _expand_parts(parts: list[Expression]) -> list[Expression] | None:
        """Return an expanded parts list, or None if nothing changed."""
        new_parts: list[Expression] = []
        changed = False
        for part in parts:
            bounds = array_bounds.get(part.name) if isinstance(part, Identifier) and part.hierarchy is None else None
            if bounds is not None:
                lo, hi = bounds
                new_parts.extend(
                    BitSelect(target=Identifier(part.name), index=Literal(idx)) for idx in range(lo, hi + 1)
                )
                changed = True
            else:
                new_parts.append(part)
        return new_parts if changed else None

    for concat in module.find(Concatenation):
        # Only a `{>>{...}}` node desugared straight to `Concatenation`
        # (see `_build_streaming_concatenation`, transforms/_expressions.py)
        # is a genuine streaming context -- the only place a real SV
        # UNPACKED array operand is legal, and the only place IEEE
        # 1800-2017 SS11.4.14.1's "stream element-by-element" rule applies.
        # An ordinary, directly-written `{a, b, arr}` (from_streaming
        # False) may legally contain a PACKED (e.g. 2-D packed) array
        # operand -- that must be read as its own ordinary whole-array
        # bit-vector value, NOT re-expanded element-by-element (ascending
        # index first/MSB-most is backwards from a packed array's own
        # index-(N-1)-is-MSB convention, corrupting it -- confirmed
        # against a real design where `{tuser, tlast, arr}`, `arr` a
        # plain 2-D packed array operand, silently reversed `arr`'s lane
        # order).
        if not concat.from_streaming:
            continue
        expanded = _expand_parts(concat.parts)
        if expanded is not None:
            concat.parts = expanded

    # `{<<{...}}` (StreamingConcatenation) accepts unpacked-array operands
    # the same way `{>>{...}}`/plain Concatenation does -- same expansion,
    # applied to its parts list too (see `_build_streaming_concatenation`
    # in transforms/_expressions.py for why this node type exists at all).
    # Every `StreamingConcatenation` node is, by construction, a genuine
    # streaming context (it only ever represents `<<`) -- no from_streaming
    # check needed here.
    for stream_concat in module.find(StreamingConcatenation):
        expanded = _expand_parts(stream_concat.parts)
        if expanded is not None:
            stream_concat.parts = expanded


# cm:b5f0d2
def mark_comb_function_reads(module: Module) -> None:
    """Record on each ``always_comb``/``always_latch`` block the module
    signals the functions it calls read (``semantics.comb_function_reads``):
    every name a called function, or one it calls in turn, reads that is a
    module net or variable and not its own port, local or result."""
    functions = {f.name: f for f in module.functions}
    signals = {n.name for n in module.nets} | {v.name for v in module.variables}
    cache: dict[str, set[str]] = {}

    def reads_of(name: str, active: frozenset[str]) -> set[str]:
        function = functions.get(name)
        if function is None or name in active:
            return set()
        if name not in cache:
            own = {function.name, *(p.name for p in function.ports), *(v.name for v in function.locals)}
            own |= {v.name for v in function.static_storage}
            found: set[str] = set()
            for node in function.walk():
                if isinstance(node, Identifier):
                    path = ".".join([*node.hierarchy, node.name]) if node.hierarchy else node.name
                    if path in signals and path not in own:
                        found.add(path)
                elif isinstance(node, FunctionCall) and not node.is_system:
                    found |= reads_of(node.name, active | {name})
            cache[name] = found
        return cache[name]

    for block in module.always_blocks:
        if getattr(block, "keyword", "always") not in ("always_comb", "always_latch") or block.body is None:
            continue
        found = set()
        for node in block.body.walk():
            if isinstance(node, FunctionCall) and not node.is_system:
                found |= reads_of(node.name, frozenset())
        if found:
            block.attributes[COMB_FUNCTION_READS_ATTR] = sorted(found)


# cm:3b8f52
def reject_specparam_parameters(module: Module) -> None:
    """Raise ValueError for a parameter assigned a specparam -- in its
    declaration, an instance's override or a ``defparam``: IEEE 1800-2017
    6.20.5 (Table 6-10; 1364-2005 Table 4-8) leaves only specparams able to
    take them. Icarus accepts it (ivtest specparam2). Specparams themselves
    are local parameters (`Parameter.is_specparam`), usable anywhere else."""
    specparams = {p.name for p in module.parameters if p.is_specparam}
    if not specparams:
        return

    def named(expr: Expression | None) -> str | None:
        if expr is None:
            return None
        return next(
            (n.name for n in expr.walk() if isinstance(n, Identifier) and not n.hierarchy and n.name in specparams),
            None,
        )

    uses = [(f"parameter {p.name}", named(p.default_value)) for p in module.parameters if not p.is_specparam]
    uses += [
        (f"instance {inst.instance_name}'s parameter {b.name or '(positional)'}", named(b.value))
        for inst in module.instances
        for b in inst.parameter_bindings
    ]
    uses += [(f"defparam {d.path}", named(d.value)) for d in module.defparams]
    for what, sp in uses:
        if sp is not None:
            raise ValueError(
                f"{what} is assigned specparam {sp!r} in module {module.name!r}: a parameter can't be "
                "assigned a specparam (IEEE 1800-2017 6.20.5)"
            )


# cm:7d3e61
def hoist_scoped_parameters(module: Module) -> None:
    """Move the parameters a task, function or ``begin``/``fork`` block
    declares to module parameters named ``<scope>.<name>`` (``tk.depth``,
    ``blk.inner.Q``: what a hierarchical reference names), and rename their
    uses in that scope; an unnamed block's scope is ``$unnamed<n>``.

    (The parser used to drop them, so every use read x and a ``reg [W-1:0]``
    sized by one was 1 bit wide -- silently, on every engine. ivtest pr2132552.)
    """
    counter = [0]
    items: list[VerilogNode] = [*module.functions, *module.tasks, *module.always_blocks, *module.initial_blocks]
    _hoist_scope_items(items, module.parameters, counter)
    for gen in module.generate_blocks:
        _hoist_generate_params(gen, counter)
    for process in [*module.always_blocks, *module.initial_blocks]:
        _hoist_named_block_locals(module, process.body, "", {})


def _hoist_named_block_locals(module: Module, node: object, path: str, rename: dict[str, str]) -> None:
    """A process's named blocks' static variables and events as module
    variables ``<block>.<name>`` (``blk.inner.e``), their uses renamed: what
    a hierarchical reference names, from this module or, once flattened,
    from above (``-> sub.blk.e``). (`materialize_process_locals` gave them
    internal names, so such a reference named nothing: x, or an event that
    woke no one, on every engine; ivtest scoped_events.) An initializer
    other than a literal leaves the variable to that pass."""
    if isinstance(node, Identifier):
        if not node.hierarchy and node.name in rename:
            node.name = rename[node.name]
        return
    if isinstance(node, EventTrigger):
        if node.event in rename:
            node.event = rename[node.event]
        return
    if isinstance(node, (SeqBlock, ParBlock)):
        inner = dict(rename)
        if node.name:
            scope = f"{path}{node.name}"
            kept = []
            for var in node.local_vars:
                hoistable = isinstance(var, Variable) and (var.lifetime or "static") == "static"
                if hoistable and (var.initial_value is None or isinstance(var.initial_value, Literal)):
                    hoisted = copy.copy(var)
                    hoisted.name = f"{scope}.{var.name}"
                    module.variables.append(hoisted)
                    inner[var.name] = hoisted.name
                else:
                    inner.pop(getattr(var, "name", ""), None)
                    kept.append(var)
            node.local_vars = kept
            path = f"{scope}."
        else:
            for var in node.local_vars:  # (an unnamed block's locals shadow the outer names)
                inner.pop(getattr(var, "name", ""), None)
            path = ""  # (nothing inside an unnamed block has a hierarchical name)
        for child in node.statements:
            _hoist_named_block_locals(module, child, path, inner)
        return
    if isinstance(node, VerilogNode):
        for child in node._child_nodes():
            _hoist_named_block_locals(module, child, path, rename)


def _hoist_scope_items(items: list, dest: list, counter: list[int]) -> None:
    """Hoist the parameters of the subprograms and processes among *items* into *dest*."""
    for item in items:
        root = item.body if isinstance(item, (AlwaysBlock, InitialBlock)) else item
        if root is not None and any(isinstance(n, _PARAM_SCOPES) and n.params for n in root.walk()):
            _hoist_params(dest, root, "", {}, counter)


def _hoist_generate_params(gen: VerilogNode, counter: list[int]) -> None:
    """In a generate construct's blocks, into the block's own items: its
    elaboration names them per scope (``g[0].blk.Q``) and substitutes them."""
    for block in gen.walk():
        if isinstance(block, GenerateBlock):
            subprograms = [i for i in block.items if isinstance(i, (FunctionDecl, TaskDecl, AlwaysBlock, InitialBlock))]
            _hoist_scope_items(subprograms, block.items, counter)


_PARAM_SCOPES = (FunctionDecl, TaskDecl, SeqBlock, ParBlock)


def _hoist_params(dest: list, node: VerilogNode, scope: str, rename: dict[str, str], counter: list[int]) -> None:
    if isinstance(node, Identifier):
        if not node.hierarchy and node.name in rename:
            node.name = rename[node.name]
        return
    if isinstance(node, _PARAM_SCOPES):
        name = node.name
        if name is None and node.params:
            counter[0] += 1
            name = f"$unnamed{counter[0]}"
        if name is not None:
            scope = f"{scope}.{name}" if scope else name
        if isinstance(node, (FunctionDecl, TaskDecl)):
            declared = {v.name for v in node.locals} | {p.name for p in node.ports}
        else:
            declared = {v.name for v in node.local_vars}
        if node.params:
            rename = dict(rename)
            for param in node.params:  # (before the locals shadow anything: a value names no variable)
                for child in param._child_nodes():
                    _hoist_params(dest, child, scope, rename, counter)
                hoisted = f"{scope}.{param.name}"
                rename[param.name] = hoisted
                param.name = hoisted
                dest.append(param)
            node.params = []
        if declared & rename.keys():  # (shadowed by a local)
            rename = {k: v for k, v in rename.items() if k not in declared}
    for child in node._child_nodes():
        _hoist_params(dest, child, scope, rename, counter)


# cm:6b2a90
def materialize_process_locals(module: Module) -> Module:
    """Create scoped declarations for process and subprogram local variables.

    SystemVerilog loop headers can declare a process-local iterator
    (for example ``for (int i = 0; ...)``). Locals need unique declarations
    before engine selection to retain their type and avoid scope collisions.
    Process locals become module declarations; function/task locals remain
    in the corresponding subprogram's local declaration list.
    """
    existing_names = _submodule_signal_names(module)
    counter = 0
    before_static = {v.name for v in module.variables if v.initial_value is not None}

    for idx, block in enumerate(module.always_blocks):
        counter = _materialize_stmt_process_locals(module, block.body, f"ab{idx}", existing_names, counter)

    for idx, block in enumerate(module.initial_blocks):
        counter = _materialize_stmt_process_locals(module, block.body, f"ib{idx}", existing_names, counter)
    static_inits: set[str] = {v.name for v in module.variables if v.initial_value is not None} - before_static

    # Keep subprogram locals in their own declarations, not module state.
    # Besides preserving lexical shadowing, this gives every engine the
    # iterator's 32-bit width and signedness. An undeclared Cython local
    # otherwise fell through to a one-bit width when used in n[i].
    for idx, subprogram in enumerate([*module.functions, *module.tasks]):
        local_scope = Module(module.name)
        names = existing_names | {
            subprogram.name,
            *(p.name for p in subprogram.ports),
            *(v.name for v in subprogram.locals),
        }
        counter = _materialize_stmt_process_locals(
            local_scope,
            subprogram.body,
            f"tf{idx}",
            names,
            counter,
            automatic=subprogram.is_automatic,
            outer=frozenset(names - existing_names),
        )
        subprogram.locals.extend(local_scope.variables)

    for function in module.functions:
        static_inits |= _hoist_static_function_locals(module, function, existing_names)
    if static_inits:
        from .sv_functions import lower_dynamic_initializers  # noqa: PLC0415  (import cycle)

        lower_dynamic_initializers(module, only=static_inits)
    return module


def _hoist_static_function_locals(module: Module, function: FunctionDecl, existing_names: set[str]) -> set[str]:
    """A function's static locals (declared `static`, or with an initializer
    kept by `local_initializer_statements`) as module variables
    ``__vf_static_<function>__<name>``: they keep their value between calls,
    and an initializer is set once, at time 0, as a module variable's is.
    An unpacked array local too, as a module memory (an automatic
    function's activations share it): no engine kept one in a function
    (`reg [3:0] tmp [0:1]; tmp[0] = v[3:0];` read 0/x, 2 on vm; ivtest
    constfunc15).
    (Tasks' locals are all module variables already: materialize_task_locals.)
    Returns the names of those with an initializer."""
    statics = [v for v in function.locals if v.lifetime == "static" or v.initial_value is not None or v.dimensions]
    if not statics:
        return set()
    renames: dict[str, str] = {}
    for var in statics:
        name = f"__vf_static_{function.name}__{var.name}"
        while name in existing_names:
            name += "_"
        renames[var.name] = name
        existing_names.add(name)
        hoisted = copy.copy(var)
        hoisted.name = name
        module.variables.append(hoisted)
        function.static_storage.append(hoisted)
    function.locals = [v for v in function.locals if v.name not in renames]
    from .sv_functions import rename_local  # noqa: PLC0415  (import cycle)

    if function.body is not None:
        for node in function.body.walk():
            if isinstance(node, Identifier):
                rename_local(node, renames)
            elif isinstance(node, EventTrigger) and node.event in renames:
                node.event = renames[node.event]
    return {renames[v.name] for v in statics if v.initial_value is not None}


# cm:8f4c27
def resolve_subprogram_lifetimes(module: Module) -> Module:
    """In place: the tasks and functions of a `module automatic` (IEEE 1800
    6.21) that declare no lifetime of their own are automatic; their locals
    with no lifetime of their own get their initializers back as statements
    at the top of the body, run on every call (the parser kept them as
    static ones', not knowing the module's lifetime). Before flattening:
    the module's lifetime is not carried into the flat module."""
    if module.lifetime != "automatic":
        return module
    from ..transforms._functions_tasks import local_initializer_statements  # noqa: PLC0415

    for subprogram in [*module.functions, *module.tasks]:
        if subprogram.is_automatic or subprogram.is_static:
            continue
        subprogram.is_automatic = True
        scope = {subprogram.name, *(p.name for p in subprogram.ports), *(v.name for v in subprogram.locals)}
        inits = local_initializer_statements(subprogram.locals, scope, automatic=True)
        if inits:
            body = subprogram.body
            rest = body.statements if isinstance(body, SeqBlock) and not body.name and not body.local_vars else []
            if body is not None and not rest and not (isinstance(body, SeqBlock) and not body.statements):
                rest = [body]
            subprogram.body = SeqBlock(statements=[*inits, *rest], loc=subprogram.loc)
    return module


def _materialize_stmt_process_locals(
    module: Module,
    node: VerilogNode | None,
    scope_tag: str,
    existing_names: set[str],
    counter: int,
    scope_stack: tuple[dict[str, str], ...] = (),
    *,
    automatic: bool = False,
    outer: frozenset[str] = frozenset(),
) -> int:
    """*automatic*: in an automatic subprogram (a block local with no
    lifetime of its own is automatic); *outer*: the subprogram's ports and
    locals, which a static local's initializer can't read (its value is set
    before any call)."""
    if node is None:
        return counter
    lt = {"automatic": automatic, "outer": outer}

    if isinstance(node, Identifier):
        if node.hierarchy is None:
            renamed = _lookup_local_name(scope_stack, node.name)
            if renamed is not None:
                node.name = renamed
        else:
            # (A struct local's member, `s.hi`/`a[1].f`: it read the module's
            # `s`, undeclared -- x on every engine.)
            first = node.hierarchy[0]
            base = first.split("[", 1)[0]
            renamed = _lookup_local_name(scope_stack, base)
            if renamed is not None:
                node.hierarchy = [renamed + first[len(base) :], *node.hierarchy[1:]]
        return counter

    if isinstance(node, EventTrigger):  # (its target is a string, not an Identifier)
        renamed = _lookup_local_name(scope_stack, node.event)
        if renamed is not None:
            node.event = renamed
        return counter

    if isinstance(node, ForLoop):
        child_scope = scope_stack
        if node.declares_var and isinstance(node.init.lhs, Identifier):
            original_name = node.init.lhs.name
            unique_name, counter = _allocate_local_loop_name(scope_tag, original_name, existing_names, counter)
            module.variables.append(Variable(unique_name, VariableKind.INT, signed=node.signed_var))
            existing_names.add(unique_name)
            child_scope = (*scope_stack, {original_name: unique_name})
            node.declares_var = False

        for child in (node.init, node.condition, node.update, node.body):
            counter = _materialize_stmt_process_locals(
                module, child, scope_tag, existing_names, counter, child_scope, **lt
            )
        return counter

    if isinstance(node, (SeqBlock, ParBlock)):
        block_scope: dict[str, str] = {}
        init_statements: list[BlockingAssign] = []

        for local_var in node.local_vars:
            unique_name, counter = _allocate_local_block_name(scope_tag, local_var.name, existing_names, counter)
            block_scope[local_var.name] = unique_name
            materialized_var = copy.deepcopy(local_var)
            materialized_var.name = unique_name
            materialized_var.initial_value = None
            module.variables.append(materialized_var)
            existing_names.add(unique_name)

            lifetime = local_var.lifetime or ("automatic" if automatic else "static")
            locals_in_scope = outer.union(*(set(scope) for scope in scope_stack), block_scope)
            if (
                lifetime == "static"
                and local_var.initial_value is not None
                and not _reads_names(local_var.initial_value, locals_in_scope)
            ):
                # Set once, at time 0, as a module variable's initializer
                # (it was a statement at the block's top: sv_var_init2's
                # `static integer i = 1;` triggered an `always @(sub.i)`).
                materialized_var.initial_value = copy.deepcopy(local_var.initial_value)
            elif local_var.initial_value is not None:
                init_stmt = BlockingAssign(
                    lhs=Identifier(unique_name, loc=local_var.loc),
                    rhs=copy.deepcopy(local_var.initial_value),
                    loc=local_var.loc,
                )
                counter = _materialize_stmt_process_locals(
                    module,
                    init_stmt.rhs,
                    scope_tag,
                    existing_names,
                    counter,
                    (*scope_stack, block_scope),
                    **lt,
                )
                init_statements.append(init_stmt)

        node.local_vars = []
        if init_statements:
            node.statements = [*init_statements, *node.statements]

        child_scope = (*scope_stack, block_scope) if block_scope else scope_stack
        for child in node.statements:
            counter = _materialize_stmt_process_locals(
                module, child, scope_tag, existing_names, counter, child_scope, **lt
            )
        return counter

    if isinstance(node, VerilogNode):
        for child in node._child_nodes():
            counter = _materialize_stmt_process_locals(
                module, child, scope_tag, existing_names, counter, scope_stack, **lt
            )

    return counter


def _allocate_local_loop_name(
    scope_tag: str,
    original_name: str,
    existing_names: set[str],
    counter: int,
) -> tuple[str, int]:
    next_counter = counter
    while True:
        candidate = f"{SYNTH_LOCAL_LOOP_PREFIX}{scope_tag}_{next_counter}_{original_name}"
        next_counter += 1
        if candidate not in existing_names:
            return candidate, next_counter


def _allocate_local_block_name(
    scope_tag: str,
    original_name: str,
    existing_names: set[str],
    counter: int,
) -> tuple[str, int]:
    next_counter = counter
    while True:
        candidate = f"{SYNTH_LOCAL_BLOCK_PREFIX}{scope_tag}_{next_counter}_{original_name}"
        next_counter += 1
        if candidate not in existing_names:
            return candidate, next_counter


def _reads_names(expr: Expression, names: set[str] | frozenset[str]) -> bool:
    return any(isinstance(n, Identifier) and not n.hierarchy and n.name in names for n in expr.walk())


def _lookup_local_name(scope_stack: tuple[dict[str, str], ...], name: str) -> str | None:
    for scope in reversed(scope_stack):
        renamed = scope.get(name)
        if renamed is not None:
            return renamed
    return None


@dataclass(frozen=True)
class StructLayout:
    """Layout information for a packed struct type.

    Attributes:
        name: Typedef name (e.g. ``"bus_t"``).
        total_width: Total bit-width of the struct.
        fields: Mapping of field_name -> (bit_offset, bit_width).
    """

    name: str
    total_width: int
    fields: dict[str, tuple[int, int]] = field(default_factory=dict)


def match_assignment_pattern_layout(
    pattern: AssignmentPattern,
    struct_type_map: dict[str, StructLayout],
) -> StructLayout | None:
    """Find the packed struct layout that matches an assignment pattern's named fields."""
    if not pattern.named_pairs:
        return None
    field_names = {name for name, _ in pattern.named_pairs}
    exact_match = None
    superset_match = None
    for layout in struct_type_map.values():
        layout_fields = set(layout.fields)
        if layout_fields == field_names:
            exact_match = layout
            break
        if field_names <= layout_fields:
            if superset_match is None or len(layout_fields) < len(superset_match.fields):
                superset_match = layout
    return exact_match or superset_match


def resolve_struct_access(
    name: str,
    struct_signal_types: dict[str, StructLayout],
    signal_map: dict[str, object],
) -> tuple[str, int, int] | None:
    """Resolve nested struct access to a real base signal plus cumulative bit slice."""
    parts = name.split(".")
    for index in range(len(parts) - 1, 0, -1):
        base_name = ".".join(parts[:index])
        if base_name not in signal_map:
            continue
        current_name = base_name
        total_offset = 0
        field_width = 0
        for field_name in parts[index:]:
            layout = struct_signal_types.get(current_name)
            if layout is None:
                break
            field_info = layout.fields.get(field_name)
            if field_info is None:
                break
            offset, field_width = field_info
            total_offset += offset
            current_name = f"{current_name}.{field_name}"
        else:
            return base_name, total_offset, field_width
    return None


def _split_memory_element_name(name: str) -> tuple[str, str] | None:
    """Split ``mem[idx]`` into ``(mem, idx_text)``."""
    if not name.endswith("]"):
        return None
    bracket = name.rfind("[")
    if bracket < 0:
        return None
    index_text = name[bracket + 1 : -1]
    if not index_text:
        return None
    return name[:bracket], index_text.strip()


def normalize_struct_access_name(name: str) -> str:
    """Strip an unpacked-array index from only the storage segment of a dotted name."""
    parts = name.split(".")
    if not parts:
        return name
    bracket = parts[-1].find("[")
    if bracket >= 0:
        parts[-1] = parts[-1][:bracket]
    return ".".join(parts)


def resolve_struct_storage_access(
    name: str,
    struct_signal_types: dict[str, StructLayout],
    signal_map: dict[str, object],
    memory_names: set[str],
) -> tuple[str, int | str | None, int, int] | None:
    """Resolve nested struct access to a signal base or memory element plus slice."""
    parts = name.split(".")
    for index in range(len(parts) - 1, 0, -1):
        base_name = ".".join(parts[:index])
        storage_name: str | None = None
        storage_index: int | str | None = None
        if base_name in signal_map:
            storage_name = base_name
        else:
            mem_info = _split_memory_element_name(base_name)
            if mem_info is not None and mem_info[0] in memory_names:
                storage_name, storage_index_text = mem_info
                try:
                    storage_index = int(storage_index_text, 0)
                except ValueError:
                    storage_index = storage_index_text
        if storage_name is None:
            continue
        current_name = normalize_struct_access_name(base_name)
        total_offset = 0
        field_width = 0
        for field_name in parts[index:]:
            layout = struct_signal_types.get(current_name)
            if layout is None:
                break
            field_info = layout.fields.get(field_name)
            if field_info is None:
                break
            offset, field_width = field_info
            total_offset += offset
            current_name = f"{current_name}.{field_name}"
        else:
            return storage_name, storage_index, total_offset, field_width
    return None


def flatten_module(top: Module, design: Design | None = None) -> Module:  # cm:9f4b2d
    """Flatten a module hierarchy into a single module with no instances.

    Args:
        top: The top-level module (may contain instances).
        design: Optional design context for resolving module names.
            If *None*, instances must have ``resolved_module`` already set
            (e.g. via :func:`~veriforge.analysis.resolver.link_instances`).

    Returns:
        A new :class:`Module` with all hierarchy inlined.  If *top* has no
        instances the original module is returned unchanged.

    Raises:
        ValueError: If a referenced module cannot be resolved.
    """
    # Resolve SV package imports so that package-level parameters and
    # typedefs are available during generate elaboration.
    if design is not None:
        resolve_sv_imports(top, design)
    top = _apply_own_defparams(top)

    # Elaborate generate constructs first
    if top.generate_blocks:
        top = elaborate_generates(top)
        _resolve_typedef_widths(top)
        _resolve_parameterized_widths(top)
    else:
        top = _resolve_module_hierarchy_indices(top, _build_param_env(top))
        # (as for an instance: a range calling a function, `reg [f(3)-1:0] v`,
        # was 1 bit wide in the top module on every engine)
        _resolve_parameterized_widths(top, only_calls=True)
    top = lower_gate_primitives(top)  # (its generate blocks' gates are its instances now)
    top = lower_udp_instances(top, design)

    has_interfaces = bool(getattr(top, "interface_instances", None))
    defparams = _route_defparams(top, top.instances, top.defparams, design)

    if not top.instances and not has_interfaces:
        return top

    module_map: dict[str, Module] = {}
    if design is not None:
        module_map = {m.name: m for m in design.modules}
    _collect_resolved(top, module_map)

    flat = Module(top.name, ports=list(top.ports))
    flat.nets = list(top.nets)
    flat.variables = list(top.variables)
    flat.parameters = list(top.parameters)
    flat.continuous_assigns = list(top.continuous_assigns)
    flat.always_blocks = list(top.always_blocks)
    flat.initial_blocks = list(top.initial_blocks)
    flat.functions = list(top.functions)
    flat.tasks = list(top.tasks)
    flat.typedefs = list(top.typedefs)
    flat.imports = list(top.imports)

    # Resolve package imports on the flat module so that _build_param_env
    # can see imported typedefs (needed for $bits(struct_type) in param
    # override expressions when inlining child instances).
    if design is not None:
        resolve_sv_imports(flat, design)

    hierarchy_map: dict[str, str] = {}
    if top.instances:
        _inline_instances(flat, top.instances, "", module_map, hierarchy_map, design, defparams)

    # Flatten interface instances — create prefixed signals and continuous assigns
    if has_interfaces:
        _flatten_interface_instances(flat, top.interface_instances)

    # Children first: the processes inlined from instances (each already in
    # this order, flattened recursively) run ahead of this scope's own, as in
    # Icarus -- the LRM leaves the order open (ivtest pr985, pr812).
    for attr in ("always_blocks", "initial_blocks"):
        blocks = getattr(flat, attr)
        own = len(getattr(top, attr))
        setattr(flat, attr, [*blocks[own:], *blocks[:own]])

    flat.hierarchy_map = hierarchy_map

    return flat


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _collect_resolved(module: Module, module_map: dict[str, Module]) -> None:
    """Walk instances and collect resolved_module references into *module_map*."""
    for inst in module.instances:
        if inst.resolved_module is not None and inst.module_name not in module_map:
            module_map[inst.module_name] = inst.resolved_module
            _collect_resolved(inst.resolved_module, module_map)


def _inline_instances(
    flat: Module,
    instances: list[Instance],
    parent_prefix: str,
    module_map: dict[str, Module],
    hierarchy_map: dict[str, str],
    design: Design | None = None,
    defparams: dict[str, tuple[dict[str, Expression], list[DefParam]]] | None = None,
) -> None:
    """Recursively inline instances into *flat*.

    *defparams* is :func:`_route_defparams`'s result for *flat*'s defparams.
    """
    for inst in instances:
        own_defparams, deeper_defparams = (defparams or {}).get(inst.instance_name, ({}, []))
        sub = inst.resolved_module or module_map.get(inst.module_name)
        if sub is None:
            raise ValueError(
                f"Cannot resolve module '{inst.module_name}' for instance "
                f"'{inst.instance_name}'. Call link_instances() first or "
                f"pass a Design to flatten_module()."
            )
        if not inst.instance_name:  # (only a gate or UDP instance may be unnamed)
            where = f" at {inst.loc}" if inst.loc else ""
            raise ValueError(f"an instance of module '{inst.module_name}'{where} has no name")
        if inst.instance_array is not None:
            # (`m u[1:0] (...)` flattened as one instance `u`; IEEE 1364 12.1.2.)
            elements = expand_instance_array(flat, inst, sub, own_defparams)
            element_defparams = {}
            for e in elements:  # (the array's defparams, then those of each element: `defparam U[2].W = 5;`)
                e_own, e_deeper = (defparams or {}).get(e.instance_name, ({}, []))
                element_defparams[e.instance_name] = ({**own_defparams, **e_own}, [*deeper_defparams, *e_deeper])
            _inline_instances(flat, elements, parent_prefix, module_map, hierarchy_map, design, element_defparams)
            continue
        expand_wildcard_connections(inst, sub)  # (`.*`; link_instances does it too, for a linked design)

        # Build hierarchical prefix (e.g. "u1" or "u1.u2")
        prefix = f"{parent_prefix}{inst.instance_name}" if parent_prefix else inst.instance_name

        # Record instance path → module name mapping
        hierarchy_map[prefix] = inst.module_name

        # Resolve SV package imports before elaborating generates
        if design is not None:
            resolve_sv_imports(sub, design)

        # Apply parameter overrides to submodule BEFORE recursive flatten/generates
        # so that downstream modules see the correct parameter values.
        if inst.parameter_bindings or own_defparams:
            sub = _pre_apply_param_overrides(flat, inst, sub, own_defparams)
        elif sub.parameters:
            # (Its own copy: the width resolution below writes the ranges as
            # literals, and on the shared module every later instance got the
            # first one's -- `m u0 (...); m #(.W(5)) u1 (...);` gave u1 1-bit
            # ports.)
            sub = copy.deepcopy(sub)

        # Resolve typedef-based port/signal widths only after instance parameter
        # overrides have been applied; pre-resolving raw default-zero parameterized
        # modules can poison typedef-backed signal widths (e.g. [-1:0]).
        _resolve_typedef_widths(sub)

        # Resolve parameterized widths/dimensions to concrete Literal values
        # now that parameter defaults are set.  This must happen BEFORE
        # _create_prefixed_signals copies widths into the flat module.
        _resolve_parameterized_widths(sub)

        # Elaborate generates in submodule
        if sub.generate_blocks:
            sub = elaborate_generates(sub)
            _resolve_typedef_widths(sub)
            # Resolve widths on newly promoted variables/nets from generate blocks
            _resolve_parameterized_widths(sub)
        else:
            sub = _resolve_module_hierarchy_indices(sub, _build_param_env(sub))

        if deeper_defparams:
            # `defparam u1.u2.W = ...;`: u1's flatten applies `u2.W` (a shallow copy,
            # so the shared module keeps its own defparams).
            sub = copy.copy(sub)
            sub.defparams = [*sub.defparams, *deeper_defparams]

        # Recursively flatten the submodule first if it has its own instances
        if sub.instances or sub.defparams:
            sub = flatten_module(sub, design=design)
            # Re-populate module_map with the resolved references already collected
            _collect_resolved(sub, module_map)
            # Merge sub-hierarchy entries under the current prefix
            for sub_path, sub_mod in sub.hierarchy_map.items():
                hierarchy_map[f"{prefix}.{sub_path}"] = sub_mod

        defaults = _unconnected_input_defaults(inst, sub)
        if defaults:
            sub = copy.copy(sub)  # (the module may be shared)
            sub.continuous_assigns = [*sub.continuous_assigns, *defaults]

        # Gather the set of signal names declared in the submodule
        sub_signals = _submodule_signal_names(sub)

        # --- Create prefixed signals for the submodule ---
        _create_prefixed_signals(flat, sub, prefix)

        # --- Apply parameter overrides from instance bindings ---
        _apply_param_overrides(flat, inst, sub, prefix, own_defparams)

        # --- Wire port connections as continuous assigns ---
        _wire_port_connections(flat, inst, sub, prefix)

        # --- Inline submodule logic with renamed identifiers ---
        n_always, n_initial = len(flat.always_blocks), len(flat.initial_blocks)
        _inline_logic(flat, sub, prefix, sub_signals)
        seq = len(hierarchy_map)  # (grows with every instance inlined, in order)
        for block in [*flat.always_blocks[n_always:], *flat.initial_blocks[n_initial:]]:
            block.attributes[START_KEY_ATTR] = (seq, *start_key(block))  # type: ignore[assignment]

        # --- Merge typedefs (needed for enum constants during simulation) ---
        _merge_typedefs(flat, sub)

        # Recurse into sub's instances (already flattened above, so this is a no-op
        # for the normal path, but handles the case where _flatten_module returned
        # the same object because there were no instances)


# cm:5c8e2f
def expand_instance_array(
    flat: Module, inst: Instance, sub: Module, defparams: dict[str, Expression] | None = None
) -> list[Instance]:
    """The instances ``u[i]`` of the instance array *inst* (``m u[L:R] (...)``,
    IEEE 1364-2005 12.1.2), in *flat*: a connection as wide as its port goes
    to every element; one N times as wide is split, its leftmost bits to the
    leftmost index; an unpacked array of N elements goes element by element.
    A real port or a real connection goes to every element (ivtest pr2976242)."""
    from ..semantics import expr_width  # noqa: PLC0415
    from .reals import _is_real_kind, _is_real_port, _width_of_decl  # noqa: PLC0415

    env = _build_param_env(flat)
    array = inst.instance_array
    assert array is not None
    left, right = _eval_const_expr(array.msb, env), _eval_const_expr(array.lsb, env)
    if not isinstance(left, int) or not isinstance(right, int):
        raise ValueError(f"instance array {inst.instance_name!r}: its range is not constant")
    step = -1 if left > right else 1
    indices = list(range(left, right + step, step))  # (leftmost first)
    count = len(indices)

    one = copy.copy(inst)
    one.instance_array = None
    child = _pre_apply_param_overrides(flat, one, sub, defparams)
    child = child if child is not sub else copy.deepcopy(sub)
    _resolve_typedef_widths(child)
    _resolve_parameterized_widths(child)
    child_env = _build_param_env(child)
    port_widths = {p.name: _width_of_decl(p, child_env) for p in child.ports}  # type: ignore[arg-type]
    real_ports = {p.name for p in child.ports if _is_real_port(p) or _is_real_kind(p)}

    decls: dict[str, Any] = {}
    for decl in [*flat.ports, *flat.nets, *flat.variables]:
        decls.setdefault(decl.name, decl)
    type_widths = _build_type_width_map(flat, env)

    def width_of(name: str) -> int:
        decl = decls.get(name)
        if decl is None:
            raise ValueError(f"instance array {inst.instance_name!r}: no declaration of {name!r}")
        type_name = getattr(decl, "type_name", None)
        if type_name and type_name in type_widths:
            return type_widths[type_name]
        if getattr(decl, "packed_dim_count", 0):
            raise NotImplementedError(f"instance array {inst.instance_name!r}: {name!r} has several packed dimensions")
        return _width_of_decl(decl, env)  # type: ignore[arg-type]

    ports = list(sub.ports)
    conns: list[tuple[str, Expression | None]] = []
    for index, conn in enumerate(inst.port_connections):
        if conn.port_name == WILDCARD_PORT:
            raise NotImplementedError(f"instance array {inst.instance_name!r}: `.*` is not supported")
        name = conn.port_name if conn.is_named else (ports[index].name if index < len(ports) else None)
        if name is not None:
            conns.append((name, conn.expression))

    per_element: list[list[PortConnection]] = [[] for _ in indices]
    for name, expr in conns:
        if expr is None:
            for element in per_element:
                element.append(PortConnection(port_name=name, expression=None, loc=inst.loc))
            continue
        port_width = port_widths.get(name)
        if port_width is None:
            raise ValueError(f"instance array {inst.instance_name!r}: {inst.module_name!r} has no port {name!r}")
        decl = decls.get(expr.name) if isinstance(expr, Identifier) and not expr.hierarchy else None
        if (
            name in real_ports
            or (decl is not None and _is_real_kind(decl))
            or (isinstance(expr, Literal) and isinstance(expr.value, float))
        ):
            for element in per_element:
                element.append(PortConnection(port_name=name, expression=copy.deepcopy(expr), loc=inst.loc))
            continue
        unpacked = [d for d in getattr(decl, "dimensions", [])[getattr(decl, "packed_dim_count", 0) :]]
        if unpacked and _dimension_indices(_try_resolve_range(unpacked[0], env)) is not None:
            elements = _dimension_indices(_try_resolve_range(unpacked[0], env)) or []
            if len(elements) != count:
                raise ValueError(
                    f"instance array {inst.instance_name!r}: {expr.name!r} has {len(elements)} elements, not {count}"
                )
            for k, element in enumerate(per_element):
                select = BitSelect(copy.deepcopy(expr), Literal(elements[k]), loc=expr.loc)
                element.append(PortConnection(port_name=name, expression=select, loc=inst.loc))
            continue
        width = expr_width(expr, width_of, env)  # type: ignore[arg-type]
        if width != port_width * count or count == 1:
            if width != port_width and not (isinstance(expr, Literal) and expr.width is None):
                raise ValueError(
                    f"instance array {inst.instance_name!r}: port {name!r} is {port_width} bits and its"
                    f" connection {width}, neither the port's width nor {count} times it"
                )
            for element in per_element:
                element.append(PortConnection(port_name=name, expression=copy.deepcopy(expr), loc=inst.loc))
            continue
        for k, element in enumerate(per_element):
            lo = (count - 1 - k) * port_width
            part = _slice_bits(expr, lo + port_width - 1, lo, width_of, decls, env)
            element.append(PortConnection(port_name=name, expression=part, loc=inst.loc))

    out = []
    for index, connections in zip(indices, per_element, strict=True):
        element = copy.copy(inst)
        element.instance_name = f"{inst.instance_name}[{index}]"
        element.instance_array = None
        element.port_connections = connections
        element.parameter_bindings = copy.deepcopy(inst.parameter_bindings)
        out.append(element)
    return out


def _slice_bits(
    expr: Expression, hi: int, lo: int, width_of: Any, decls: dict[str, Any], env: dict[str, int | str]
) -> Expression:
    """Bits *hi*..*lo* (0: the LSB) of *expr*: a select of a signal, a
    concatenation of its parts' slices, or ``W'(expr >> lo)`` of a value."""
    from ..semantics import expr_width  # noqa: PLC0415

    if isinstance(expr, Concatenation):
        parts: list[Expression] = []
        top = sum(expr_width(p, width_of, env) for p in expr.parts)  # type: ignore[arg-type]
        for part in expr.parts:
            width = expr_width(part, width_of, env)  # type: ignore[arg-type]
            part_lo = top - width
            top = part_lo
            a, b = min(hi, part_lo + width - 1), max(lo, part_lo)
            if a >= b:
                parts.append(_slice_bits(part, a - part_lo, b - part_lo, width_of, decls, env))
        return parts[0] if len(parts) == 1 else Concatenation(parts, loc=expr.loc)
    if isinstance(expr, Identifier) and expr.hierarchy is None:
        width = width_of(expr.name)
        if lo == 0 and hi == width - 1:
            return copy.deepcopy(expr)
        decl_range = getattr(decls.get(expr.name), "width", None)
        msb, lsb = (width - 1, 0)
        if decl_range is not None:
            msb_v, lsb_v = _eval_const_expr(decl_range.msb, env), _eval_const_expr(decl_range.lsb, env)
            if isinstance(msb_v, int) and isinstance(lsb_v, int):
                msb, lsb = msb_v, lsb_v

        def at(offset: int) -> int:
            return lsb + offset if msb >= lsb else lsb - offset

        if hi == lo:
            return BitSelect(copy.deepcopy(expr), Literal(at(lo)), loc=expr.loc)
        return RangeSelect(copy.deepcopy(expr), Literal(at(hi)), Literal(at(lo)), loc=expr.loc)
    shifted = BinaryOp(">>", copy.deepcopy(expr), Literal(lo), loc=expr.loc) if lo else copy.deepcopy(expr)
    return WidthCast(Literal(hi - lo + 1), shifted, loc=expr.loc)


def _sized_arithmetic(expr: Expression) -> bool:
    """An operator that can overflow over a sized literal (``4'b1111 + 4'b0001``)."""
    return (
        not isinstance(expr, Literal)
        and any(isinstance(n, BinaryOp) and n.op in ("+", "-", "*", "**", "<<", "<<<") for n in expr.walk())
        and any(isinstance(n, Literal) and n.width for n in expr.walk())
    )


def _range_bound(expr: Expression, env: dict[str, int | str]) -> int | str:
    """A range bound's value, at the bound expression's own width: `[4'b1111
    + 4'b0001 >> 1 : 0]` is `[0:0]`, the sum overflowing 4 bits. (The integer
    folder has no widths: it was `[8:0]` on every engine; ivtest pr3149494.)"""
    value = _eval_const_expr(expr, env)
    if isinstance(value, int) and _sized_arithmetic(expr):
        from .evaluator import evaluate_constant  # noqa: PLC0415

        width = _constant_expression_width(expr, env)
        if width:
            scope = {k: v for k, v in env.items() if isinstance(v, int) and not isinstance(v, bool)}
            four_state = evaluate_constant(expr, width, scope)
            if four_state is not None and not four_state.mask:
                return four_state.val
    return value


def _try_resolve_range(r: Range, env: dict[str, int | str]) -> Range:
    """Try to resolve a Range to concrete Literal bounds.  Returns *r* unchanged on failure."""
    try:
        msb_val = _range_bound(r.msb, env)
        lsb_val = _range_bound(r.lsb, env)
        if isinstance(msb_val, int) and isinstance(lsb_val, int):
            return Range(Literal(msb_val), Literal(lsb_val))
    except (ValueError, TypeError, KeyError):
        pass
    return r


def _resolve_parameterized_widths(sub: Module, *, only_calls: bool = False) -> None:
    """Resolve symbolic width/dimension expressions in *sub* to concrete Literals.

    After ``_pre_apply_param_overrides`` updates parameter default values,
    this function evaluates all Range expressions on ports, nets, and variables
    so they become ``Range(Literal, Literal)``.  This ensures downstream code
    (signal registration, codegen, VCD) never needs to interpret symbolic
    width expressions.

    *only_calls* resolves only ranges that call a function (`reg [f(3)-1:0]
    v`), which the engines can't evaluate themselves; the top module's other
    ranges are left to them (this evaluator reads a real parameter as an
    integer: `W = GAIN * 4` with `GAIN = 1.5`).
    """
    env = _build_param_env(sub)

    def resolve(r: Range, env: dict[str, int | str]) -> Range:
        if (
            only_calls
            and not any(isinstance(n, FunctionCall) for n in (*r.msb.walk(), *r.lsb.walk()))
            and not (_sized_arithmetic(r.msb) or _sized_arithmetic(r.lsb))
        ):
            return r
        return _try_resolve_range(r, env)

    for port in sub.ports:
        if port.width is not None and not (isinstance(port.width.msb, Literal) and isinstance(port.width.lsb, Literal)):
            port.width = resolve(port.width, env)
        if getattr(port, "dimensions", None):
            port.dimensions = [resolve(d, env) for d in port.dimensions]

    for net in sub.nets:
        if net.width is not None and not (isinstance(net.width.msb, Literal) and isinstance(net.width.lsb, Literal)):
            net.width = resolve(net.width, env)
        if net.dimensions:
            net.dimensions = [resolve(d, env) for d in net.dimensions]

    for var in sub.variables:
        if var.width is not None and not (isinstance(var.width.msb, Literal) and isinstance(var.width.lsb, Literal)):
            var.width = resolve(var.width, env)
        if var.dimensions:
            var.dimensions = [resolve(d, env) for d in var.dimensions]

    for func in getattr(sub, "functions", []):
        if func.return_range is not None and not (
            isinstance(func.return_range.msb, Literal) and isinstance(func.return_range.lsb, Literal)
        ):
            func.return_range = resolve(func.return_range, env)
        for port in func.ports:
            if port.width is not None and not (
                isinstance(port.width.msb, Literal) and isinstance(port.width.lsb, Literal)
            ):
                port.width = resolve(port.width, env)
        for local_var in func.locals:
            if local_var.width is not None and not (
                isinstance(local_var.width.msb, Literal) and isinstance(local_var.width.lsb, Literal)
            ):
                local_var.width = resolve(local_var.width, env)

    for task in getattr(sub, "tasks", []):
        for port in task.ports:
            if port.width is not None and not (
                isinstance(port.width.msb, Literal) and isinstance(port.width.lsb, Literal)
            ):
                port.width = resolve(port.width, env)


def _submodule_signal_names(sub: Module) -> set[str]:
    """Return the set of all signal names declared in *sub*."""
    names: set[str] = set()
    for p in sub.ports:
        names.add(p.name)
    for n in sub.nets:
        names.add(n.name)
    for v in sub.variables:
        names.add(v.name)
    for param in sub.parameters:
        names.add(param.name)
    return names


def _create_prefixed_signals(flat: Module, sub: Module, prefix: str) -> None:
    """Add prefixed copies of the submodule's signals to *flat*."""
    seen: set[str] = set()
    names = _submodule_signal_names(sub)
    struct_types = {td.name for td in sub.typedefs if td.struct_type is not None or td.union_type is not None}

    def initializer(value: Expression | None) -> Expression | None:
        # (Renamed as the instance's logic is: `reg [7:0] a = A;` read an
        # unprefixed `A`, so every instance's initializer naming a parameter
        # or signal started at x; ivtest pr3409749.)
        if value is None:
            return None
        value = copy.deepcopy(value)
        _prefix_identifiers(value, prefix, names)
        return value

    for net in sub.nets:
        flat.nets.append(
            Net(
                f"{prefix}.{net.name}",
                net.kind,
                width=net.width,
                signed=net.signed,
                dimensions=net.dimensions,
                packed_dim_count=net.packed_dim_count,
                packed_only=net.packed_only,
                initial_value=initializer(net.initial_value),
                # (`wire real r;`, `wire bit b;`: dropped, an instance's real
                # net was 1 bit wide; ivtest pr1861212c)
                data_type=net.data_type,
            )
        )
        seen.add(net.name)

    for var in sub.variables:
        flat.variables.append(
            Variable(
                f"{prefix}.{var.name}",
                var.kind,
                width=var.width,
                signed=var.signed,
                dimensions=var.dimensions,
                packed_dim_count=var.packed_dim_count,
                packed_only=var.packed_only,
                initial_value=initializer(var.initial_value),
                type_name=var.type_name,
            )
        )
        seen.add(var.name)

    # Ports that don't have a matching net/var declaration need a signal too
    for port in sub.ports:
        if port.name not in seen:
            # ANSI inline initializer (`output reg foo = 1;`) -- applies
            # the same as a net/var's own `initial_value` above, but only
            # for output/inout ports: an input port's default_value is the
            # unrelated "unconnected instance port" fallback feature, which
            # real hardware can't apply to an externally-driven signal (see
            # `check_input_port_init`'s warning for that case) and isn't a
            # one-time reset value at all. Previously dropped entirely here
            # -- confirmed wrong against the real `axis_regslice.v` RTL:
            # `output reg s_axis_tready =1;` (no separate net/var
            # declaration backs it, so THIS branch is the only place that
            # constructs its flattened signal) silently lost its declared
            # power-on value for every submodule INSTANCE of that module,
            # leaving it X forever in the compiled engine (reference/vm
            # happened to recover via a different X-convergence path
            # through the surrounding feedback logic, masking the gap).
            port_initial_value = initializer(port.default_value) if port.direction != PortDirection.INPUT else None
            if (
                port_initial_value is None
                and port.direction != PortDirection.INPUT
                and (port.data_type in ("reg", "integer", "time") or getattr(port, "net_type", None) == "logic")
            ):
                # (`output reg q`: a variable, so it starts x -- as a plain
                # net here, `net_drivers.start_nets_floating` started it z.)
                port_initial_value = Literal(0, original_text="'x", is_x=True)
            if port.data_type in _TWO_STATE_PORT_TYPES or port.data_type in ("real", "realtime", "string"):
                # (`input byte a`: a 2-state variable -- as a plain net it
                # kept the x/z driven into it and started at x. `input real
                # x` too: a 1-bit net, sim/reals.py needs the type; and a
                # `string`, sim/strings.py.)
                is_string = port.data_type == "string"
                flat.variables.append(
                    Variable(
                        f"{prefix}.{port.name}",
                        VariableKind.BIT if is_string else VariableKind(port.data_type),
                        type_name="string" if is_string else None,
                        width=port.width,
                        signed=port.signed,
                        dimensions=port.dimensions,
                        packed_dim_count=port.packed_dim_count,
                        packed_only=port.packed_only,
                        initial_value=port_initial_value,
                    )
                )
                continue
            flat.nets.append(
                Net(
                    f"{prefix}.{port.name}",
                    NetKind.WIRE,
                    width=port.width,
                    signed=port.signed,
                    dimensions=port.dimensions,
                    packed_dim_count=port.packed_dim_count,
                    packed_only=port.packed_only,
                    initial_value=port_initial_value,
                    # (`output pair_t o`: its struct layout. It came only
                    # through the connecting assignment, from the parent's
                    # signal -- none when that was a plain `wire [1:0]`,
                    # and the child's `assign o.f = ...` was lost.)
                    data_type=port.data_type if _bare_type(port.data_type) in struct_types else None,
                )
            )


_TWO_STATE_PORT_TYPES = frozenset({"bit", "byte", "shortint", "int", "longint"})


def _param_override_map(
    inst: Instance, sub: Module, defparams: dict[str, Expression], *, warn: bool = True
) -> dict[str, Expression]:
    """{parameter name: override value} from *inst*'s ``#(...)`` bindings and
    the *defparams* aimed at it, which take precedence (as in Icarus).

    Positional values go to *sub*'s overridable parameters in order (never a
    localparam, nor a body ``parameter`` of a module with a ``#(...)`` list,
    which IEEE 1800 6.20.1 makes local). Like Icarus, an unknown or local name
    is an error and extra positional values are ignored with a warning.
    """
    overridable = [p for p in sub.parameters if not p.is_local]
    by_name = {p.name: p for p in sub.parameters}
    override_map: dict[str, Expression] = {}
    for i, binding in enumerate(inst.parameter_bindings):
        name = binding.name
        if name:
            param = by_name.get(name)
            if param is None:
                names = ", ".join(p.name for p in overridable) or "none"
                raise ValueError(
                    f"Instance '{inst.instance_name}' overrides parameter '{name}', which module "
                    f"'{sub.name}' doesn't have (its parameters: {names})"
                )
            if param.is_local:
                raise ValueError(
                    f"Instance '{inst.instance_name}' overrides '{name}', which is local to module "
                    f"'{sub.name}' (a localparam, or a body parameter of a module with a #(...) "
                    f"parameter list) and can't be overridden"
                )
        elif i < len(overridable):
            name = overridable[i].name
        else:
            if not warn:
                break
            logging.getLogger(__name__).warning(
                "Instance '%s': ignoring %d extra parameter value(s); module '%s' has %d overridable parameter(s)",
                inst.instance_name,
                len(inst.parameter_bindings) - len(overridable),
                sub.name,
                len(overridable),
            )
            break
        if name in override_map:
            raise ValueError(f"Instance '{inst.instance_name}' overrides parameter '{name}' twice")
        if binding.value is not None:
            override_map[name] = binding.value
    for name, value in defparams.items():
        param = by_name.get(name)
        if param is None:
            names = ", ".join(p.name for p in overridable) or "none"
            raise ValueError(
                f"defparam {inst.instance_name}.{name}: module '{sub.name}' has no parameter "
                f"'{name}' (its parameters: {names})"
            )
        if param.is_local:
            raise ValueError(
                f"defparam {inst.instance_name}.{name}: '{name}' is local to module '{sub.name}' "
                f"(a localparam, or a body parameter of a module with a #(...) parameter list) "
                f"and can't be overridden"
            )
        override_map[name] = value
    return override_map


def _apply_own_defparams(module: Module) -> Module:
    """*module* with its defparams of its own parameters (``defparam c =
    2'd2;``, ``defparam top.c = ...``) applied: a copy, those parameters'
    values replaced (after an instance's overrides: a defparam wins). They
    were ignored, or rejected as reaching no instance (ivtest param-width)."""
    own = {p.name for p in module.parameters}
    values: dict[str, Expression] = {}
    rest: list[DefParam] = []
    for dp in module.defparams:
        path = dp.path
        if path not in own and path.startswith(module.name + "."):
            path = path[len(module.name) + 1 :]
        if path in own:
            values[path] = dp.value
        else:
            rest.append(dp)
    if not values:
        return module
    module = copy.copy(module)  # (the module may be shared)
    module.defparams = rest
    module.parameters = [copy.copy(p) for p in module.parameters]
    for param in module.parameters:
        if param.name in values:
            param.default_value = copy.deepcopy(values[param.name])
    return module


def _route_defparams(
    module: Module, instances: list[Instance], defparams: list[DefParam], design: Design | None = None
) -> dict[str, tuple[dict[str, Expression], list[DefParam]]]:
    """Split *module*'s defparams by the instance they reach into:
    {instance name: ({parameter: value} on that instance, defparams for instances below it)}.

    A path is matched against the instance names (``g[0].u1`` after generate
    elaboration) by its longest prefix; ``top.u1.W`` inside ``top`` is an
    upward reference to ``u1.W``. A value bound for a deeper instance is
    evaluated here, in the scope that holds the defparam. Paths that reach no
    instance are an error (Icarus: "parameter `W` not found").
    """
    routed: dict[str, tuple[dict[str, Expression], list[DefParam]]] = {}
    if not defparams:
        return routed
    names = sorted((i.instance_name for i in instances), key=len, reverse=True)
    arrays = {i.instance_name for i in instances if i.instance_array is not None}
    by_name = {
        i.instance_name: sub
        for i in instances
        if (sub := i.resolved_module or (design.get_module(i.module_name) if design is not None else None))
    }

    def reached(path: str) -> tuple[str, str] | None:
        """(the instance *path* starts with, the rest of *path*), or None."""
        for n in names:
            if path.startswith(n + "."):
                return n, path[len(n) + 1 :]
            if n in arrays and (m := re.match(re.escape(n) + r"\[\s*(-?\d+)\s*\]\.", path)):
                # (`defparam U[2].W = ...` of an instance array `m U [3:0] (...)`: its element `U[2]`)
                return f"{n}[{m.group(1)}]", path[m.end() :]
        return None

    env: dict | None = None
    for dp in defparams:
        path = dp.path
        found = reached(path)
        if found is None and path.startswith(module.name + "."):
            found = reached(path[len(module.name) + 1 :])
        inst_name, rest = found if found is not None else (None, "")
        if inst_name is None and "." not in path and not any(p.name == path for p in module.parameters):
            # (`defparam foo = 3;` in a module with no parameter `foo`: a name
            # that resolves to nothing, an error (IEEE 1800-2017 23.8); Icarus
            # only warns. ivtest pr498.)
            raise ValueError(
                f"defparam {path} in module '{module.name}' names no parameter: '{module.name}' has no "
                f"parameter '{path}' (an instance's is named through it, as `inst.{path}`)"
            )
        if inst_name is None:
            listed = ", ".join(sorted(names)) or "none"
            raise ValueError(
                f"defparam {dp.path} in module '{module.name}' doesn't reach a parameter of an "
                f"instance in it (its instances: {listed}); only paths down from the module are supported"
            )
        own, deeper = routed.setdefault(inst_name, ({}, []))
        sub = by_name.get(inst_name.split("[")[0])
        if "." not in rest or (sub is not None and any(p.name == rest for p in sub.parameters)):
            # (`defparam sub.blk.p = 4;`: a named block's or task's parameter,
            # a module parameter `blk.p` (hoist_scoped_parameters); ivtest scoped_events)
            own[rest] = dp.value
            continue
        if env is None:
            env = _build_param_env(module)
        value = dp.value
        try:
            val = _eval_const_expr(value, env)
            if isinstance(val, int):
                value = Literal(int(val))
            elif isinstance(val, str):
                value = StringLiteral(val)
        except (ValueError, TypeError):
            value = copy.deepcopy(value)
        *hierarchy, name = rest.split(".")
        deeper.append(DefParam(target=Identifier(name, hierarchy=hierarchy), value=value, loc=dp.loc))
    return routed


def _pre_apply_param_overrides(  # noqa: PLR0912
    flat: Module, inst: Instance, sub: Module, defparams: dict[str, Expression] | None = None
) -> Module:
    """Apply parameter overrides to *sub* before recursive flatten/generates.

    Returns a copy of *sub* with parameter default_values updated to reflect
    the overrides from *inst*.  This ensures that downstream recursive flattening
    and generate elaboration see the correct parameter values rather than the
    module-level defaults.
    """
    override_map = _param_override_map(inst, sub, defparams or {}, warn=False)  # _apply_param_overrides warns
    if not override_map and not any(p.param_type == "type" for p in sub.parameters):
        return sub

    # Resolve override expressions using the parent (flat) module's param env
    resolve_env = _build_param_env(flat)
    if flat.functions:
        resolve_env["__functions__"] = {f.name: f for f in flat.functions}

    sub = copy.deepcopy(sub)
    override_typedefs: set[str] = set()
    type_aliases: dict[str, str] = {}
    for param in sub.parameters:
        if param.name in override_map:
            value = override_map[param.name]
            if param.param_type == "type":  # (the default's typedef, `resolve_builtin_type_parameters`, is not T here)
                sub.typedefs = [td for td in sub.typedefs if td.name != param.name]
            if param.param_type == "type" and _alias_builtin_type(sub, param, value, resolve_env, type_aliases):
                continue  # (`.T(logic [69:0])`)
            if value is not None and not isinstance(value, Literal):
                try:
                    val = _eval_const_expr(value, resolve_env)
                    if isinstance(val, int):
                        literal_width = (
                            _resolved_param_literal_width(param, _build_param_env(sub))
                            if param.width is not None
                            else _constant_expression_width(value, resolve_env)
                        )
                        value = Literal(int(val), width=literal_width)
                    elif isinstance(val, str):
                        value = StringLiteral(val)
                except (ValueError, TypeError):
                    # Could not evaluate as a constant: treat as a type/typedef alias
                    if isinstance(value, Identifier):
                        alias_name = _identifier_type_name(value)
                        override_typedefs.add(alias_name.rsplit("::", 1)[-1])
                        type_aliases[param.name] = alias_name
                    value = copy.deepcopy(value)
            param.default_value = value

    existing_typedefs = {td.name for td in sub.typedefs}
    parent_typedefs = {td.name: td for td in flat.typedefs}
    for type_name in override_typedefs:
        parent_td = parent_typedefs.get(type_name)
        if parent_td is not None and type_name not in existing_typedefs:
            sub.typedefs.append(copy.deepcopy(parent_td))
            existing_typedefs.add(type_name)

    sub_env = _build_param_env(sub)
    for param in sub.parameters:  # (a built-in default, `parameter type T = logic [3:0]`)
        if param.param_type == "type" and param.name not in override_map:
            _alias_builtin_type(sub, param, param.default_value, sub_env, type_aliases)

    if type_aliases:
        _apply_type_aliases(sub, type_aliases)

    return sub


def _alias_builtin_type(
    sub: Module, param: Parameter, value: Expression | None, env: dict, type_aliases: dict[str, str]
) -> bool:
    """When type parameter *param* of *sub* has a built-in type *value*
    (evaluated in *env*), alias it to a typedef named after that type and add
    the typedef to *sub*: the flattened module holds every instance's types
    in one scope, so a typedef named after the parameter would be every
    instance's ``T``. True when aliased."""
    typedef = builtin_type_typedef(None, value, {k: v for k, v in env.items() if isinstance(v, int)})
    if typedef is None:
        return False
    sub.typedefs = [td for td in sub.typedefs if td.name not in (param.name, typedef.name)] + [typedef]
    type_aliases[param.name] = typedef.name
    param.default_value = Identifier(typedef.name)
    return True


def _resolved_param_literal_width(param: Parameter, env: dict[str, int | str]) -> int | None:
    """Resolve the width to preserve when materializing a constant parameter value."""
    if param.width is not None:
        # In the parameter's own (flattened instance) scope: an inner
        # `logic [N*8-1:0] P` refers to its instance's `N` (it fell back to
        # the override literal's width -- 47 bits for 48'h6050...).
        prefix = param.name.rpartition(".")[0]
        if prefix:
            prefix += "."
        scoped = {**env, **{k[len(prefix) :]: v for k, v in env.items() if prefix and k.startswith(prefix)}}
        try:
            msb_val = _eval_const_expr(param.width.msb, scoped)
            lsb_val = _eval_const_expr(param.width.lsb, scoped)
        except (ValueError, TypeError):
            return None
        if isinstance(msb_val, int) and isinstance(lsb_val, int):
            return abs(msb_val - lsb_val) + 1
        return None
    if param.param_type in INTEGER_ATOM_WIDTHS:
        return INTEGER_ATOM_WIDTHS[param.param_type]  # (`localparam byte B = -1` was 32 bits)
    if param.param_type == "time" and param.width is None:
        return 64  # (`localparam time T = -1` was 32 bits)
    if isinstance(param.param_type, str):
        # A typedef'd parameter (`parameter p::cfg_t Cfg = '0`) is its type's
        # width, not its value's (`$bits(Cfg)` was 32, the `'0`'s).
        type_width = env.get(f"$bits:{param.param_type.rsplit('::', 1)[-1]}")
        if isinstance(type_width, int):
            return type_width
    if param.default_value is None:
        return None
    return _constant_expression_width(param.default_value, env, param.name.rpartition(".")[0])


def is_untyped_parameter(param: Parameter) -> bool:
    """A parameter with no type, range or ``signed``: it takes its value's
    type, signedness included (IEEE 1364-2005 12.2)."""
    return param.param_type is None and param.width is None and not param.signed


def value_signed(
    expr: Expression | None,
    signed_names: Callable[[str], bool],
    function_signed: Callable[[str], bool] | None = None,
) -> bool:
    """Whether a parameter value expression is signed (`semantics.expr_signed`;
    *signed_names*: the signedness of the parameters it names;
    *function_signed*: a user function's return signedness)."""
    from ..semantics import expr_signed  # noqa: PLC0415

    return expr is not None and expr_signed(expr, signed_names, function_signed)


# cm:4b8e20
def resolve_parameter_signedness(module: Module) -> Module:
    """Mark each untyped parameter whose value is signed (`-A + 1`, `-4`,
    `-8'sd3`) signed, in place, in declaration order. It was unsigned on every
    engine: `localparam W = -A + 1; W < 0` was false and `%0d` printed
    4294967294."""
    signed = {p.name: p.signed for p in module.parameters}
    # (`localparam v = f(2);` of an `integer` function is signed: it was
    # unsigned, so `%d` padded it to 10 characters, not 11; ivtest func_init_var1.)
    functions = {f.name: f.signed for f in module.functions}
    for param in module.parameters:
        if is_untyped_parameter(param) and value_signed(
            param.default_value, lambda n: signed.get(n, False), lambda n: functions.get(n, False)
        ):
            param.signed = True
        signed[param.name] = param.signed
    return module


# cm:3e8a91
def _constant_expression_width(expr: Expression, env: dict[str, int | str], scope: str = "") -> int | None:
    """Preserve a constant's expression type, including leading zero bits.

    Parameter widths are recorded separately from their integer values so
    aliases and folded instance bindings retain the original type width.
    """
    from ..semantics import const_int, expr_width  # noqa: PLC0415

    prefix = f"{scope}." if scope else ""
    if prefix and not isinstance(expr, Literal):
        env = {**env, **{k[len(prefix) :]: v for k, v in env.items() if k.startswith(prefix)}}

    def width_of(name: str) -> int:
        for candidate in (prefix + name, name) if prefix else (name,):
            width = env.get(f"$bits:{candidate}")
            if isinstance(width, int):
                return width
        width = env.get(f"$width:{name}")  # (a constant function's port or local)
        if isinstance(width, int):
            return width
        raise ValueError(f"Unresolved constant width: {name}")

    def function_width(name: str) -> int | None:
        for candidate in (prefix + name, name) if prefix else (name,):
            width = _user_func_return_width(candidate, env)
            if width is not None:
                return width
        raise ValueError(f"Unresolved constant function width: {name}")

    try:
        # The general width helper permits approximate sizes for unresolved
        # bounds. A folded constant must wait for its exact type instead,
        # including bounds in an unselected ternary branch.
        for node in expr.walk():
            bounds = []
            if isinstance(node, Replication):
                bounds = [node.count]
            elif isinstance(node, RangeSelect):
                bounds = [node.msb, node.lsb]
            elif isinstance(node, PartSelect):
                bounds = [node.width]
            if any(const_int(bound, env) is None for bound in bounds):
                return None
        width = expr_width(expr, width_of, env, function_width_of=function_width)
        if isinstance(expr, Literal) and expr.width is None and isinstance(expr.value, int):
            width = max(width, expr.value.bit_length())
        return width
    except (ValueError, TypeError):
        return None


def parameter_signal_width(param: Parameter, env: dict[str, int | str], value: int | str | None = None) -> int:
    """Return the runtime signal width to use for a parameter value."""
    if isinstance(value, str):
        return max(len(value) * 8, 1)
    literal_width = _resolved_param_literal_width(param, env)
    if literal_width is not None:
        return literal_width
    if isinstance(value, int):
        return max(32, value.bit_length(), 1)
    return 32


# cm:4f7b2e
def x_parameter_values(module: Module, env: dict[str, int | str]) -> dict[str, Value]:
    """The parameters of *module* whose value has x or z bits (``16'b01xx``,
    ``1'b0 == 1'bx``, or one using such a parameter), as 4-state values at
    their widths.

    The integer constant evaluator has no value for them, so they are
    missing from *env* (`_build_param_env`); every engine registers these
    instead. (An x literal's digits were taken for a string: `parameter P =
    1'bx` read 8'h78, its ASCII.)
    """
    out: dict[str, Value] = {}
    signed = {p.name for p in module.parameters if p.signed}
    changed = True
    while changed:
        changed = False
        for param in module.parameters:
            expr = param.default_value
            if param.name in env or param.name in out or expr is None or param.dimensions:
                continue
            prefix = param.name.rpartition(".")[0]
            names = {n.name for n in expr.walk() if isinstance(n, Identifier) and not n.hierarchy}
            uses_x = any(f"{prefix}.{n}" in out if prefix else n in out for n in names)
            if (
                not uses_x
                and not _has_x_literal(expr)
                and not _may_fold_to_x(expr)
                and not _calls_user_function(expr, module.functions)
            ):
                continue
            value = _four_state_parameter(param, env, out, signed, module.functions)
            if value is not None:
                out[param.name] = value
                changed = True
    return out


def _const_variable_width(var: Variable, env: dict[str, int | str]) -> int:
    """A variable's declared width, for a constant evaluation (32 if its range isn't constant)."""
    if var.width is not None:
        try:
            msb, lsb = _eval_const_expr(var.width.msb, env), _eval_const_expr(var.width.lsb, env)
        except (ValueError, TypeError):
            return 32
        return abs(msb - lsb) + 1 if isinstance(msb, int) and isinstance(lsb, int) else 32
    kind = getattr(var.kind, "value", "")
    return INTEGER_ATOM_WIDTHS.get(kind, 64 if kind in ("time", "real", "realtime") else 1)


def _calls_user_function(expr: Expression, functions: Iterable[FunctionDecl]) -> bool:
    names = {f.name for f in functions}
    return bool(names) and any(isinstance(n, FunctionCall) and n.name in names for n in expr.walk())


def _function_parameter(
    param: Parameter, env: dict[str, int | str], functions: list[FunctionDecl], signed: Collection[str]
) -> int | None:
    """The value of a parameter that calls a constant function, from the
    4-state evaluator running the function as the reference engine does
    (`_four_state_parameter`); None to leave it to the integer folder: no
    call, an operand not known yet, or not evaluable. Raises ValueError if
    the value has x or z bits (`x_parameter_values` registers it).

    The integer folder has no x or z and approximates the operators: an
    uninitialized local, a `casez` on an x argument, or `4'(v) + 'd0` of a
    signed `v` (sign-extended in an unsigned context) folded wrong on every
    engine (ivtest constfunc8, constfunc12, constfunc15, size_cast5).
    """
    expr = param.default_value
    if expr is None or not _calls_user_function(expr, functions):
        return None
    names = {f.name for f in functions}
    for node in expr.walk():
        if isinstance(node, Identifier) and not node.hierarchy and node.name not in env and node.name not in names:
            return None
    value = _four_state_parameter(param, env, None, signed, functions)
    if value is None:
        return None
    if value.mask:
        raise ValueError(f"{param.name} has x or z bits")
    if param.signed and value.val >> (value.width - 1) & 1:
        return value.val - (1 << value.width)
    return value.val


def _has_x_literal(expr: Expression) -> bool:
    return any(isinstance(n, Literal) and (n.is_x or n.is_z) for n in expr.walk())


def _has_negative_signed_operand(expr: Expression) -> bool:
    """An operator over a signed sized literal with its sign bit set
    (``8'shF9 % 3'sd3``): the integer folder holds such a literal unsigned
    (249), so ``/`` and ``%`` (and widening) folded it as unsigned on every
    engine (ivtest pr2986528); `_signed_literal_parameter` re-evaluates it."""
    if isinstance(expr, Literal):
        return False
    return any(
        isinstance(n, Literal) and n.signed and n.width and isinstance(n.value, int) and n.value >> (n.width - 1) & 1
        for n in expr.walk()
    )


def _reads_negative(expr: Expression, env: dict[str, int | str]) -> bool:
    """An operator over a parameter held negative (a signed one): the integer
    folder ignores signedness, so ``8'h80 / D`` of a signed ``D = -1``
    divided signed; with an unsigned operand the operation is unsigned
    (IEEE 1800-2017 11.8.1). `_signed_literal_parameter` re-evaluates it."""
    if isinstance(expr, Identifier):
        return False
    return any(
        isinstance(n, Identifier) and isinstance(env.get(n.name), int) and env[n.name] < 0  # type: ignore[operator]
        for n in expr.walk()
    )


def _signed_literal_parameter(param: Parameter, module: Module, env: dict[str, int | str], folded: int) -> int:
    """*param*'s value from the 4-state evaluator, which sizes and signs each
    operand, as an integer (*folded*, the integer folder's, if it has x bits)."""
    four_state = _four_state_parameter(param, env, signed=[q.name for q in module.parameters if q.signed])
    if four_state is None or four_state.mask:
        return folded
    signed = {q.name: q.signed for q in module.parameters}
    if not param.signed and not (
        is_untyped_parameter(param) and value_signed(param.default_value, lambda n: signed.get(n, False))
    ):
        return four_state.val
    return four_state.val - (1 << four_state.width) if four_state.val >> (four_state.width - 1) else four_state.val


def _may_fold_to_x(expr: Expression) -> bool:
    """An operator the integer folder has no value for (``0 ** -1``, a negative shift count): x at the
    parameter's width. (Missing from both tables, `parameter P = 0**-1` read as an undeclared name, a 1-bit x;
    ivtest pow-const.)"""
    return any(isinstance(n, BinaryOp) and n.op in ("**", "<<", "<<<") for n in expr.walk())


def _four_state_parameter(
    param: Parameter,
    env: dict[str, int | str],
    known: Mapping[str, Value] | None = None,
    signed: Collection[str] = (),
    functions: Iterable[FunctionDecl] = (),
) -> Value | None:
    """*param*'s value evaluated 4-state at its width, with the integer
    parameters of *env* and the 4-state ones of *known* (the *signed* ones
    signed) in scope and the constant *functions* callable; None if it isn't a constant. A 2-state parameter
    (``bit``, ``int``, ...) reads its value's x and z bits as 0."""
    from .evaluator import evaluate_constant  # noqa: PLC0415
    from .sv_functions import _TWO_STATE_KINDS  # noqa: PLC0415

    assert param.default_value is not None
    # (At their declared widths: a function's `~P` of `localparam [3:0] P` is 4 bits.)
    scope: dict[str, int | Value] = {}
    for k, v in env.items():
        w = env.get(f"$bits:{k}")
        if isinstance(v, str):  # (a string parameter's bytes: `CHAR[8*i +: 8]` of `CHAR = "10"`; ivtest function9)
            bits = int.from_bytes(v.encode("latin-1"), "big")
            scope[k] = Value(bits, width=w if isinstance(w, int) and w > 0 else max(len(v) * 8, 1))
        elif isinstance(v, int) and not isinstance(v, bool):
            scope[k] = Value(v & ((1 << w) - 1), width=w) if isinstance(w, int) and w > 0 else v
    scope.update(known or {})
    signed_names = set(signed)
    prefix = param.name.rpartition(".")[0]
    if prefix:
        scope |= {k[len(prefix) + 1 :]: v for k, v in scope.items() if k.startswith(prefix + ".")}
        signed_names |= {k[len(prefix) + 1 :] for k in signed if k.startswith(prefix + ".")}
    memories: dict[str, tuple[int, int, bool]] = {}
    for func in functions:
        # A static local starts at its initializer, afresh for each parameter as in Icarus
        # (`localparam a = f(2), b = f(3);` don't share it; ivtest func_init_var1).
        for var in func.static_storage:
            if var.dimensions:  # (an array local: `_hoist_static_function_locals`)
                depth = 1
                for dim in var.dimensions:
                    try:
                        msb, lsb = _eval_const_expr(dim.msb, env), _eval_const_expr(dim.lsb, env)
                    except (ValueError, TypeError):
                        break
                    if not isinstance(msb, int) or not isinstance(lsb, int):
                        break
                    depth *= abs(msb - lsb) + 1
                else:
                    memories[var.name] = (depth, _const_variable_width(var, env), bool(var.signed))
            elif var.initial_value is not None:
                init = evaluate_constant(var.initial_value, _const_variable_width(var, env), scope)
                if init is not None:
                    scope[var.name] = init
    # (A signed x parameter was zero-extended: `logic signed [11:0] w = sx;`
    # of `sx = 8'bx0z00111` gave 0000x0z00111, not xxxxx0z00111; ivtest
    # implicit_cast7.)
    value = evaluate_constant(
        param.default_value, parameter_signal_width(param, env), scope, signed_names, list(functions), memories
    )
    if value is not None and value.mask and param.param_type in _TWO_STATE_KINDS:
        # (`bit [11:0] b = ux;` kept ux's x and z bits; ivtest implicit_cast7.)
        value = Value(value.val & ~value.mask, width=value.width)
    return value


_BUILTIN_TYPE_PREFIX = "__vf_"
_BUILTIN_VECTOR_TYPES = frozenset({"logic", "bit", "reg"})
_BUILTIN_TYPES = _BUILTIN_VECTOR_TYPES | frozenset({"int", "integer", "byte", "shortint", "longint", "time"})


def builtin_type_typedef(
    name: str | None, value: Expression | None, env: dict[str, int] | None = None
) -> TypedefDecl | None:  # cm:9e5a2c
    """For a type parameter whose value is a built-in type -- ``logic``,
    ``int``, ``logic [W-1:0]`` (parsed as an expression: a ``RangeSelect`` of
    ``logic``) -- the typedef ``typedef <value> name;``; None for anything
    else (a typedef name is an alias, `_apply_type_aliases`). With *env* the
    range is evaluated, and when *name* is None the typedef is named after
    the type (``__vf_logic_69_0``), so equal types share it. Before
    (2026-12-08) such a parameter left every port and signal of its type
    unresolved: one bit wide, and 0."""
    from ..codegen.verilog_emitter import emit_expression  # noqa: PLC0415
    from ..semantics import const_int  # noqa: PLC0415

    if isinstance(value, Identifier) and not value.hierarchy and value.name in _BUILTIN_TYPES:
        return TypedefDecl(name or f"{_BUILTIN_TYPE_PREFIX}{value.name}", type_ref=value.name)
    if not (
        isinstance(value, RangeSelect)
        and isinstance(value.target, Identifier)
        and not value.target.hierarchy
        and value.target.name in _BUILTIN_VECTOR_TYPES
    ):
        return None
    msb, lsb = copy.deepcopy(value.msb), copy.deepcopy(value.lsb)
    if env is not None:
        msb_val, lsb_val = const_int(msb, env), const_int(lsb, env)
        if msb_val is None or lsb_val is None:
            return None
        msb, lsb = Literal(msb_val, width=32), Literal(lsb_val, width=32)
    base = value.target.name
    if name is None:
        name = f"{_BUILTIN_TYPE_PREFIX}{base}_{emit_expression(msb)}_{emit_expression(lsb)}".replace("-", "m")
    type_ref = f"{base} [{emit_expression(msb)}:{emit_expression(lsb)}]"
    return TypedefDecl(name, type_ref=type_ref, width=Range(msb, lsb))


def resolve_builtin_type_parameters(module: Module) -> Module:
    """Each type parameter of *module* whose default is a built-in type as a
    typedef of that name (`builtin_type_typedef`), in place, so its ports and
    signals have the type; an instance's override replaces it when the
    module is flattened."""
    names = {td.name for td in module.typedefs}
    for param in module.parameters:
        if param.param_type == "type" and param.name not in names:
            typedef = builtin_type_typedef(param.name, param.default_value)
            if typedef is not None:
                module.typedefs.append(typedef)
    return module


def _set_dimensions(decl, packed: list[Range], unpacked: list[Range]) -> None:
    """*decl*'s packed ranges (those outside its `width`) and unpacked ranges,
    counted as the parser counts a vector's (`Net.packed_dim_count`)."""
    decl.dimensions = [*packed, *unpacked]
    decl.packed_dim_count = len(packed) if unpacked else max(0, len(packed) - 1)
    decl.packed_only = bool(packed) and not unpacked


# cm:5d8a3f
def expand_typedef_aliases(module: Module) -> Module:
    """Every use of a typedef with dimensions, or of another typedef's name,
    as the type it stands for, in place (variables and locals, ports,
    subprogram ports, struct and union members):

    - ``typedef word_t [1:0] dword_t; dword_t [2:0] v [4];`` declares
      ``word_t [2:0][1:0] v [4]`` (the use's own packed ranges outside the
      typedef's, its unpacked ranges outside the typedef's);
    - ``typedef logic [1:0][3:0] t; t v;`` declares ``logic [1:0][3:0] v``;
    - ``typedef state_t s2_t;`` is ``state_t`` (an enum keeps its methods).

    The typedefs stay, for ``$bits`` and casts (`typedef_bits`). Run after
    ``resolve_sv_imports`` (a package's typedefs) and again after flattening
    (a type parameter's value). Before (2026-12-09) neither typedef form
    parsed, and a multi-range typedef kept only its first range (2 bits).
    """
    from .sv_functions import iter_nodes  # noqa: PLC0415

    typedefs = {td.name: td for td in getattr(module, "typedefs", None) or ()}

    def expandable(td: TypedefDecl) -> bool:
        if td.enum_type is not None or td.struct_type is not None or td.union_type is not None:
            return False
        named = td.width is None and _bare_type(td.type_ref) in typedefs
        return named or bool(td.dimensions or td.unpacked_dimensions)

    def resolve(name: str | None, seen: frozenset = frozenset()):
        """(the typedef it ends at, packed, unpacked) for an expandable type name, else None."""
        td = typedefs.get(_bare_type(name) or "")
        if td is None or not expandable(td) or td.name in seen:
            return None
        packed, unpacked = list(td.dimensions), list(td.unpacked_dimensions)
        if td.width is None and _bare_type(td.type_ref) in typedefs:
            inner = resolve(td.type_ref, seen | {td.name})
            if inner is not None:
                base, inner_packed, inner_unpacked = inner
                return base, [*packed, *inner_packed], [*unpacked, *inner_unpacked]
            return typedefs[_bare_type(td.type_ref) or ""], packed, unpacked
        return td, packed, unpacked

    def builtin(td: TypedefDecl) -> tuple[str, bool]:
        """(kind keyword, signed) of a built-in typedef's type_ref."""
        words = (td.type_ref or "logic").split()
        kind = words[0]
        return kind, "signed" in words or (kind in INTEGER_ATOM_WIDTHS and "unsigned" not in words)

    from veriforge.codegen.verilog_emitter import split_dimensions  # noqa: PLC0415

    for node in list(iter_nodes(module, set())):
        if isinstance(node, Variable):
            hit = resolve(node.type_name)
            if hit is None:
                continue
            base, packed, unpacked = copy.deepcopy(hit)
            own_packed, own_unpacked = split_dimensions(node)
            if base.width is None and base.type_ref not in INTEGER_ATOM_WIDTHS and base.type_ref != "time":
                node.type_name = base.name
            else:
                kind, signed = builtin(base)
                node.type_name = None
                node.kind = VariableKind(kind)
                node.width = copy.deepcopy(base.width)
                node.signed = signed
            _set_dimensions(node, [*own_packed, *packed], [*own_unpacked, *unpacked])
        elif isinstance(node, Port):
            hit = resolve(node.data_type)
            if hit is None:
                continue
            base, packed, unpacked = copy.deepcopy(hit)
            own_packed, own_unpacked = split_dimensions(node)
            if base.width is None and base.type_ref not in INTEGER_ATOM_WIDTHS and base.type_ref != "time":
                node.data_type = base.name
            else:
                kind, signed = builtin(base)
                node.data_type = kind
                node.width = copy.deepcopy(base.width)
                node.signed = signed
            _set_dimensions(node, [*own_packed, *packed], [*own_unpacked, *unpacked])
    for td in typedefs.values():
        for fld in getattr(td.struct_type or td.union_type, "fields", None) or ():
            hit = resolve(fld.data_type)
            if hit is None:
                continue
            base, packed, unpacked = copy.deepcopy(hit)
            if unpacked:
                raise NotImplementedError(
                    f"struct member {fld.name!r} has an unpacked type ({fld.data_type}), module {module.name!r}"
                )
            if base.width is None and base.type_ref not in INTEGER_ATOM_WIDTHS and base.type_ref != "time":
                fld.data_type = base.name
            else:
                fld.data_type, fld.signed = builtin(base)
                fld.width = copy.deepcopy(base.width)
            fld.dimensions = [*fld.dimensions, *packed]
    for td in typedefs.values():
        # An enum whose base is a typedef's name (`enum num_t {...}`, IEEE 1800 6.19) as that type.
        et = td.enum_type
        base = typedefs.get(_bare_type(et.base_type) or "") if et is not None and et.width is None else None
        seen: set[str] = set()
        while base is not None and base.width is None and _bare_type(base.type_ref) in typedefs:
            if base.name in seen:
                break
            seen.add(base.name)
            base = typedefs[_bare_type(base.type_ref) or ""]
        if et is None or base is None:
            continue
        kind, signed = builtin(base)
        if (base.enum_type or base.struct_type or base.union_type or base.dimensions or base.unpacked_dimensions) or (
            base.width is None and kind not in INTEGER_ATOM_WIDTHS
        ):
            raise NotImplementedError(f"enum {td.name!r}: base type {et.base_type!r} is not a simple vector type")
        et.base_type, et.signed = kind, signed
        et.width = copy.deepcopy(base.width) if base.width is not None else None
    return module


def _bare_type(name: str | None) -> str | None:
    return name.rsplit("::", 1)[-1] if name else None


def typedef_bits(td: TypedefDecl, known: Mapping[str, int | str], env: Mapping[str, int | str]) -> int | None:
    """The width of typedef *td* -- its `width`, or the width *known* for the
    type it names, times its other packed and unpacked ranges -- or None."""
    if td.width is not None:
        ranges = [*td.dimensions, td.width, *td.unpacked_dimensions]
        bits = 1
    else:
        base = known.get(_bare_type(td.type_ref) or "")
        if not isinstance(base, int):
            return None
        ranges, bits = [*td.dimensions, *td.unpacked_dimensions], base
    for r in ranges:
        try:
            msb, lsb = _eval_const_expr(r.msb, dict(env)), _eval_const_expr(r.lsb, dict(env))
        except (ValueError, TypeError):
            return None
        if not (isinstance(msb, int) and isinstance(lsb, int)):
            return None
        bits *= abs(msb - lsb) + 1
    return bits


def _resolve_type_alias(type_name: str, alias_map: dict[str, str]) -> str:
    """Resolve chained type-parameter aliases to a final type name."""
    seen: set[str] = set()
    current = type_name
    while current in alias_map and current not in seen:
        seen.add(current)
        current = alias_map[current]
    return current


def _identifier_type_name(expr: Identifier) -> str:
    """Convert an identifier used as a type reference into ``pkg::name`` form."""
    if expr.hierarchy:
        return "::".join([*expr.hierarchy, expr.name])
    return expr.name


def _apply_type_aliases(module: Module, alias_map: dict[str, str]) -> None:
    """Rewrite type-parameter aliases in ports, signals, typedef fields, and instance bindings."""

    def _rewrite_type_ref(type_name: str | None) -> str | None:
        if type_name is None:
            return None
        return _resolve_type_alias(type_name, alias_map)

    def _rewrite_instance(inst: Instance) -> None:
        for binding in inst.parameter_bindings:
            value = binding.value
            if isinstance(value, Identifier):
                resolved = _resolve_type_alias(_identifier_type_name(value), alias_map)
                if "::" in resolved:
                    *hierarchy, name = resolved.split("::")
                    value.hierarchy = hierarchy
                    value.name = name
                else:
                    value.hierarchy = None
                    value.name = resolved

    def _rewrite_generate_block(block: object) -> None:
        for item in getattr(block, "items", []):
            if isinstance(item, Net):
                if hasattr(item, "type_name"):
                    item.type_name = _rewrite_type_ref(getattr(item, "type_name", None))
            elif isinstance(item, Variable):
                if hasattr(item, "type_name"):
                    item.type_name = _rewrite_type_ref(getattr(item, "type_name", None))
            elif isinstance(item, Instance):
                _rewrite_instance(item)
            elif isinstance(item, GenerateFor):
                _rewrite_generate_block(item.body)
            elif isinstance(item, GenerateIf):
                if item.then_body is not None:
                    _rewrite_generate_block(item.then_body)
                if item.else_body is not None:
                    _rewrite_generate_block(item.else_body)
            elif isinstance(item, GenerateCase):
                for case_item in item.items:
                    if case_item.body is not None:
                        _rewrite_generate_block(case_item.body)

    for port in module.ports:
        port.data_type = _rewrite_type_ref(port.data_type)
    for net in module.nets:
        if hasattr(net, "type_name"):
            net.type_name = _rewrite_type_ref(getattr(net, "type_name", None))
    for var in module.variables:
        if hasattr(var, "type_name"):
            var.type_name = _rewrite_type_ref(getattr(var, "type_name", None))
    for td in getattr(module, "typedefs", []):
        struct_type = getattr(td, "struct_type", None)
        if struct_type is not None:
            for field in struct_type.fields:
                field.data_type = _rewrite_type_ref(getattr(field, "data_type", None))
        union_type = getattr(td, "union_type", None)
        if union_type is not None:
            for field in union_type.fields:
                field.data_type = _rewrite_type_ref(getattr(field, "data_type", None))
        td.type_ref = _rewrite_type_ref(getattr(td, "type_ref", None))
    for inst_item in module.instances:
        _rewrite_instance(inst_item)
    for gen in module.generate_blocks:
        if isinstance(gen, GenerateFor):
            _rewrite_generate_block(gen.body)
        elif isinstance(gen, GenerateIf):
            if gen.then_body is not None:
                _rewrite_generate_block(gen.then_body)
            if gen.else_body is not None:
                _rewrite_generate_block(gen.else_body)
        elif isinstance(gen, GenerateCase):
            for case_item in gen.items:
                if case_item.body is not None:
                    _rewrite_generate_block(case_item.body)


def _apply_param_overrides(
    flat: Module, inst: Instance, sub: Module, prefix: str, defparams: dict[str, Expression] | None = None
) -> None:
    """Create prefixed parameters in *flat*, applying instance parameter overrides."""
    override_map = _param_override_map(inst, sub, defparams or {})

    # Build a param env from the current flat module so we can resolve
    # override expressions that reference parent-scope parameters
    # (e.g. .NUM_REQS(NUM_REQS) where NUM_REQS is a localparam in the parent).
    resolve_env = _build_param_env(flat)
    if flat.functions:
        resolve_env["__functions__"] = {f.name: f for f in flat.functions}

    # Build a param env from the sub-module itself so that non-overridden
    # dependent parameters (e.g. l2w = $clog2(width)) are evaluated using
    # the sub-module's own parameter values (with overrides already applied
    # by _pre_apply_param_overrides) rather than the parent's env, which
    # may have identically-named parameters with different values.
    sub_env = _build_param_env(sub)

    flat_signed = {p.name: p.signed for p in flat.parameters}
    for param in sub.parameters:
        value = override_map.get(param.name, param.default_value)
        signed = param.signed
        if param.name in override_map and param.param_type is None and param.width is None:
            # (An untyped parameter takes the overriding value's signedness:
            # `#(.P(-1))` -- the override becomes an unsigned literal below.
            # Not `is_untyped_parameter`: `resolve_parameter_signedness` may
            # have marked it signed from its default. An explicitly `signed`
            # one without a range overridden unsigned would read unsigned.)
            signed = value_signed(value, lambda n: flat_signed.get(n, False))
        # Try to resolve expression to a concrete Literal so that it
        # survives further hierarchical prefixing without losing context.
        if value is not None and not isinstance(value, Literal):
            # For overridden params, resolve against the parent (flat) env
            # since the override expression references parent-scope names.
            # For non-overridden params, prefer the sub-module's own env
            # since the expression references sub-module-scope names.
            env = resolve_env if param.name in override_map else sub_env
            try:
                val = _eval_const_expr(value, env)
                if isinstance(val, int):
                    literal_width = (
                        _resolved_param_literal_width(param, sub_env)
                        if param.width is not None or param.name not in override_map
                        else _constant_expression_width(value, resolve_env)
                    )
                    value = Literal(int(val), width=literal_width)
                elif isinstance(val, str):
                    value = StringLiteral(val)
            except (ValueError, TypeError):
                pass
        p = Parameter(
            f"{prefix}.{param.name}",
            param_type=param.param_type,
            width=copy.deepcopy(param.width) if param.width is not None else None,
            signed=signed,
            default_value=copy.deepcopy(value) if value else None,
            is_local=param.is_local,
            is_specparam=param.is_specparam,
        )
        flat.parameters.append(p)


def _unconnected_input_defaults(inst: Instance, sub: Module) -> list[ContinuousAssign]:
    """``assign port = default;`` in the child, for each input *inst* leaves
    unconnected (omitted, or ``()``) that has a default: an expression in the
    child's scope (IEEE 1800-2017 23.2.2.4). (It was ignored, and the port
    floated at z. ivtest sv_default_port_value1/2.) One without a default, in
    a module after `` `unconnected_drive pull0/pull1 ``, is pulled: a pull
    marker (`net_drivers.PULL_SOURCES`)."""
    drive = getattr(sub, "unconnected_drive", None)
    if drive is None and not any(p.direction == PortDirection.INPUT and p.default_value is not None for p in sub.ports):
        return []
    driven = set()
    for i, conn in enumerate(inst.port_connections):
        port = _resolve_port_for_conn(conn, sub, i)
        if port is not None and conn.expression is not None:
            driven.add(port.name)
    out = []
    for port in sub.ports:
        if port.direction != PortDirection.INPUT or port.name in driven:
            continue
        if port.default_value is not None:
            out.append(ContinuousAssign(Identifier(port.name), copy.deepcopy(port.default_value), loc=port.loc))
        elif drive is not None:
            out.append(ContinuousAssign(Identifier(port.name), Identifier(f"__vf_pull{drive}"), loc=port.loc))
    return out


def _wire_port_connections(flat: Module, inst: Instance, sub: Module, prefix: str) -> None:
    """Create continuous assigns that wire parent signals to child signals."""
    conns = inst.port_connections
    # `u1 ()` parses as one empty positional connection, even for a module without ports.
    positional = [c for c in conns if not c.is_named]
    if len(positional) > len(sub.ports) and not (len(conns) == 1 and conns[0].expression is None):
        # Icarus: "Wrong number of ports. Expecting at most 2, got 3."
        raise ValueError(
            f"Instance '{inst.instance_name}' has {len(positional)} positional port connections, but "
            f"module '{sub.name}' has {len(sub.ports)} port(s)"
        )
    connected: set[str] = set()
    for i, conn in enumerate(conns):
        port = _resolve_port_for_conn(conn, sub, i)
        if port is None and conn.is_named and conn.port_name:
            # Icarus: "port ``x'' is not a port of u1" (an elaboration error). Skipping
            # it silently left the parent's signal undriven.
            ports = ", ".join(p.name for p in sub.ports) or "none"
            raise ValueError(
                f"Instance '{inst.instance_name}' connects port '{conn.port_name}', which module "
                f"'{sub.name}' doesn't have (its ports: {ports})"
            )
        if port is None:
            continue
        if port.name in connected and (conn.is_named or [q.name for q in sub.ports].count(port.name) < 2):  # noqa: PLR2004
            raise ValueError(f"Instance '{inst.instance_name}' connects port '{port.name}' twice")
        connected.add(port.name)
        if conn.expression is None:
            continue

        child_id = Identifier(f"{prefix}.{port.name}")
        # Deep-copy the parent expression so we don't share AST nodes
        parent_expr = copy.deepcopy(conn.expression)
        # Packed ports connect as a single vector, even when the parent
        # expression is a slice or uses a different packed shape. Only
        # genuine unpacked address dimensions connect element by element.
        unpacked = [] if port.packed_only else port.dimensions[port.packed_dim_count :]
        pairs = _expand_port_connection_pairs(child_id, parent_expr, unpacked)

        if port.direction in (PortDirection.INPUT, PortDirection.INOUT):
            # Parent drives child: assign child = parent_expr
            for child_expr, source_expr in pairs:
                in_assign = ContinuousAssign(child_expr, source_expr)
                if port.direction == PortDirection.INPUT:
                    in_assign.attributes[PORT_INPUT_ATTR] = None  # (see `resolve_net_drivers`)
                flat.continuous_assigns.append(in_assign)
        if port.direction in (PortDirection.OUTPUT, PortDirection.INOUT):
            # Child drives parent: assign parent_expr = child
            for child_expr, source_expr in pairs:
                out_assign = ContinuousAssign(copy.deepcopy(source_expr), copy.deepcopy(child_expr))
                out_assign.attributes[PORT_OUTPUT_ATTR] = None  # (see `resolve_net_drivers`)
                flat.continuous_assigns.append(out_assign)


def _expand_port_connection_pairs(
    child_expr: Expression,
    parent_expr: Expression,
    dimensions: list[Range],
) -> list[tuple[Expression, Expression]]:
    """Expand unpacked-array port connections into element-wise expression pairs."""
    if not dimensions:
        return [(child_expr, parent_expr)]

    first, *rest = dimensions
    indices = _dimension_indices(first)
    if indices is None:
        return [(child_expr, parent_expr)]

    pairs: list[tuple[Expression, Expression]] = []
    for index in indices:
        idx_expr = Literal(index)
        child_sel = BitSelect(target=copy.deepcopy(child_expr), index=idx_expr)
        parent_sel = BitSelect(target=copy.deepcopy(parent_expr), index=copy.deepcopy(idx_expr))
        pairs.extend(_expand_port_connection_pairs(child_sel, parent_sel, rest))
    return pairs


def _dimension_indices(dim: Range) -> list[int] | None:
    """Return the concrete indices covered by a resolved unpacked-array dimension."""
    try:
        msb = _eval_const_expr(dim.msb, {})
        lsb = _eval_const_expr(dim.lsb, {})
    except (ValueError, TypeError, KeyError):
        return None

    if not isinstance(msb, int) or not isinstance(lsb, int):
        return None

    step = -1 if msb > lsb else 1
    return list(range(msb, lsb + step, step))


def _resolve_port_for_conn(conn, sub: Module, index: int) -> Port | None:
    """The port of *sub* that the *index*-th connection binds, by name or position.

    Looked up on *sub* itself (not ``conn.resolved_port``, which only
    ``resolve_port_connections()`` sets, and only on the unspecialised module):
    ``parse_file()`` doesn't run that pass, so positional connections were
    all dropped, leaving every port of a positional instance undriven.
    """
    if conn.is_named:
        return sub.get_port(conn.port_name) if conn.port_name else None
    return sub.ports[index] if index < len(sub.ports) else None


def _inline_logic(flat: Module, sub: Module, prefix: str, sub_signals: set[str]) -> None:
    """Deep-copy and rename submodule logic into *flat*."""
    n_cont = len(flat.continuous_assigns)
    n_always, n_initial = len(flat.always_blocks), len(flat.initial_blocks)
    n_functions, n_tasks = len(flat.functions), len(flat.tasks)
    functions = {func.name for func in sub.functions}
    tasks = {task.name for task in sub.tasks}
    for ca in sub.continuous_assigns:
        # A continuous assign whose LHS is a bare dimensioned identifier
        # (`assign arr = ...;`) used to always be expanded here into N
        # per-element assigns (`arr[N-1] = ...`, ..., `arr[0] = ...`) via
        # `_expand_unpacked_array_elements`/`_expand_unpacked_array_rhs` --
        # unconditionally, for BOTH a genuinely unpacked array AND a 2-D
        # PACKED array (same conflation as `expand_array_concat_operands`'s
        # `from_streaming` fix a few hundred lines up; this codebase has
        # no way, at this stage, to structurally tell the two apart). That
        # expansion is now fully redundant for a packed array -- the
        # "memory" whole-array read/write machinery (`_read_whole_memory`/
        # `_write_whole_memory` in evaluator.py, and each engine's own
        # equivalent) already reads/writes ANY dimensioned identifier as
        # its own ordinary flat bit-vector value correctly, with no
        # per-element decomposition needed at all -- and it was actively
        # WRONG whenever the RHS wasn't itself an array of the SAME shape
        # (`_expand_unpacked_array_rhs`'s fallback,
        # `return [copy.deepcopy(rhs) for _ in lhs_parts]`, broadcasts the
        # UNSLICED whole RHS to every single LHS element instead of
        # bit-slicing it). Confirmed against a real design: `assign
        # arr_out = flat_in;` inside a child module (`arr_out` a 2-D
        # packed array, `flat_in` a plain flat scalar) read back as every
        # lane broadcasting flat_in's own low byte, but only once `child`
        # was instantiated inside a parent (this function only runs for
        # an INSTANTIATED submodule's own logic, which is why a `child`
        # simulated standalone never exposed it). Simply deep-copying and
        # renaming the assign unchanged, below, lets the already-correct
        # whole-array machinery handle it.
        ca_copy = copy.deepcopy(ca)
        _prefix_identifiers(ca_copy, prefix, sub_signals)
        flat.continuous_assigns.append(ca_copy)

    for ab in sub.always_blocks:
        # Used to run every always-block body through
        # `_expand_unpacked_array_stmt` here too, same as continuous
        # assigns above -- removed for the identical reason (see the
        # comment on the continuous-assign loop above): it conflated
        # packed and unpacked dimensions, and its RHS fallback broadcast
        # an unsliced RHS to every LHS element instead of bit-slicing it.
        # Confirmed wrong against a real design for a whole-array
        # REGISTERED ternary, `m_axis_tdata <= bypass ? s_axis_tdata :
        # merged_tdata_wide;`: expanded into N per-element assigns each
        # keeping the FULL (unindexed) ternary as its RHS, so each 8-bit
        # element assign evaluated the whole 32-bit ternary result at its
        # own narrow width and kept only its low byte -- every lane ended
        # up holding the SAME (lowest-byte-truncated) value. The
        # already-fixed whole-array read/write machinery (this executor's
        # `_write_target`, now NBA-whole-memory-aware too) handles the
        # un-expanded assign correctly with no per-element decomposition
        # needed.
        ab_copy = copy.deepcopy(ab)
        _prefix_identifiers(ab_copy, prefix, sub_signals)
        flat.always_blocks.append(ab_copy)

    for ib in sub.initial_blocks:
        ib_copy = copy.deepcopy(ib)
        _prefix_identifiers(ib_copy, prefix, sub_signals)
        if isinstance(ib_copy, FinalBlock):
            # (Its instance path, outer levels prepending theirs: the final
            # blocks run children first, as in Icarus -- take_final_blocks.)
            inner = ib_copy.attributes.get(FINAL_SCOPE_ATTR)
            ib_copy.attributes[FINAL_SCOPE_ATTR] = f"{prefix}.{inner}" if inner else prefix
        flat.initial_blocks.append(ib_copy)

    # %m: record this instance's path on the copied display tasks (outer
    # levels prepend theirs; display_format.lower_display_args substitutes).
    from .display_format import _LOCAL_SUBPROGRAM_NAME_ATTR, mark_instance_scope  # noqa: PLC0415

    for block in [*flat.always_blocks[n_always:], *flat.initial_blocks[n_initial:]]:
        mark_instance_scope(block, prefix)

    for func in sub.functions:
        func_copy = copy.deepcopy(func)
        func_copy.attributes.setdefault(_LOCAL_SUBPROGRAM_NAME_ATTR, func.name)
        # Function-local names that must NOT be prefix-rewritten: the
        # function's own name (used as the return-value identifier in IEEE
        # 1364), its argument ports, and any locally declared variables.
        local_names: set[str] = {func_copy.name}
        for p in func_copy.ports:
            local_names.add(p.name)
        for lv in func_copy.locals:
            local_names.add(lv.name)
        # Names visible inside the function body that come from the
        # enclosing module (parameters, nets, vars, ports) — these must be
        # rewritten so they continue to resolve after flattening.
        outer_names = sub_signals - local_names
        if func_copy.body is not None and outer_names:
            _prefix_identifiers(func_copy.body, prefix, outer_names)
        # The return variable has the function's name. Rename it together
        # with the declaration while preserving its ports and other locals.
        func_copy.name = f"{prefix}.{func.name}"
        if func_copy.body is not None:
            _rename_identifiers(func_copy.body, {func.name: func_copy.name})
        mark_instance_scope(func_copy, prefix)
        flat.functions.append(func_copy)

    for task in sub.tasks:
        task_copy = copy.deepcopy(task)
        task_copy.attributes.setdefault(_LOCAL_SUBPROGRAM_NAME_ATTR, task.name)
        local_names = {task_copy.name}
        for p in task_copy.ports:
            local_names.add(p.name)
        for lv in task_copy.locals:
            local_names.add(lv.name)
        outer_names = sub_signals - local_names
        if task_copy.body is not None and outer_names:
            _prefix_identifiers(task_copy.body, prefix, outer_names)
        task_copy.name = f"{prefix}.{task.name}"
        mark_instance_scope(task_copy, prefix)
        flat.tasks.append(task_copy)

    for roots in (
        flat.continuous_assigns[n_cont:],
        flat.always_blocks[n_always:],
        flat.initial_blocks[n_initial:],
        flat.functions[n_functions:],
        flat.tasks[n_tasks:],
    ):
        for root in roots:
            _qualify_subprogram_calls(root, prefix, functions, tasks)


# cm:d42f83
def _qualify_subprogram_calls(root: VerilogNode, prefix: str, functions: set[str], tasks: set[str]) -> None:
    """Bind local and already-flattened child calls to this instance."""
    for node in _hierarchy_references(root):
        if isinstance(node, FunctionCall) and node.name in functions:
            node.name = f"{prefix}.{node.name}"
        elif isinstance(node, TaskEnable) and node.task_name in tasks:
            node.task_name = f"{prefix}.{node.task_name}"


def _resolve_top_references(module: Module) -> None:
    """Rewrite an absolute path through the top module (``top.e``, ``top.sub.x``) to its flat name.

    (Only reference resolved such an upward reference; vm, vm-fast and compiled
    never woke an ``@top.e`` in an instance. ivtest pr572.) A downward one
    left hierarchical (``inf.req``, an output port connected to an instance's
    signal) becomes its flat name too: compiled never drove it (x).
    """
    lead = module.name + "."
    signals = _submodule_signal_names(module)

    def strip(ident: Identifier) -> None:
        path = ".".join([*(ident.hierarchy or []), ident.name])
        if path.startswith(lead) and path[len(lead) :] in signals:
            ident.name, ident.hierarchy = path[len(lead) :], None
        elif ident.hierarchy and not getattr(ident, "package_scoped", False) and path in signals:
            ident.name, ident.hierarchy = path, None

    for node in module.walk():
        if isinstance(node, EventTrigger):
            _rename_event_trigger(node, strip)
        elif isinstance(node, Identifier):
            strip(node)


# cm:6a1d97
def instantiate_referenced_roots(module: Module, design: Design | None) -> None:
    """Add to *module* (the simulation's top) an instance named after each
    other top-level module of *design* (one nothing instantiates) that a
    hierarchical name in it starts with -- `other_main.passed;`, `z.delay;`
    -- and in those, transitively: a hierarchical name may start at any root
    (IEEE 1800-2017 23.3.1), and the root's own processes run too, as in
    Icarus, which elaborates every root. A local name of the same spelling
    comes first. (Such a call was an unresolved-task error; ivtest
    mhead_task, pr2076425.) Only references in the roots themselves count,
    not in their instances' modules. Nothing when *module* is itself
    instantiated somewhere: a root then contains it, and instantiating the
    root inside it would recurse."""
    if design is None:
        return
    instantiated = {n.module_name for m in design.modules for n in m.walk() if isinstance(n, Instance)}
    if module.name in instantiated:
        return
    roots = {m.name: m for m in design.modules if m.name not in instantiated and m.name != module.name}
    local = {i.instance_name for i in module.instances} | {
        d.name for d in [*module.ports, *module.nets, *module.variables, *module.tasks, *module.functions]
    }
    added: set[str] = set()
    pending = [module]
    while pending:
        scope = pending.pop()
        for node in _hierarchy_references(scope):
            if isinstance(node, Identifier):
                first = node.hierarchy[0] if node.hierarchy else None
            else:
                name = node.task_name if isinstance(node, TaskEnable) else node.name
                first = name.split(".", 1)[0] if "." in name else None
            first = first.split("[", 1)[0] if first else None
            if first in roots and first not in added and first not in local:
                added.add(first)
                module.instances.append(Instance(first, first, loc=getattr(node, "loc", None)))
                pending.append(roots[first])


def _validate_hierarchical_calls(module: Module) -> None:
    functions = {func.name for func in module.functions}
    tasks = {task.name for task in module.tasks}
    for node in _hierarchy_references(module):
        if isinstance(node, FunctionCall):
            if node.is_system or node.name.startswith("$"):
                continue
            if node.name == "type" and "type" not in functions:
                # (Parsed as a call; reference read it as x, so a `case
                # (type(T))` took its default and `type(T) == type(...)` was
                # never true -- silently. sv-tests 6.23.)
                raise NotImplementedError(
                    f"The type() operator (IEEE 1800-2017 6.23) is not supported (module {module.name!r})"
                )
            name, declared, kind = node.name, functions, "function"
        elif isinstance(node, TaskEnable):
            name, declared, kind = node.task_name, tasks, "task"
        else:
            continue
        if name not in declared and name.startswith(module.name + "."):
            relative = name[len(module.name) + 1 :]
            if relative in declared:
                if isinstance(node, FunctionCall):
                    node.name = relative
                else:
                    node.task_name = relative
                continue
        if name not in declared and ("." in name or "[" in name):
            raise ValueError(f"Unresolved hierarchical {kind} {name!r} in module {module.name!r}")
        if name not in declared and name not in (functions if isinstance(node, TaskEnable) else tasks):
            # (Every engine used to skip such a task call, and read such a
            # function call as x -- silently.)
            raise ValueError(f"Call of undeclared {kind} {name!r} in module {module.name!r}")


def _merge_typedefs(flat: Module, sub: Module) -> None:
    """Copy unique typedefs from *sub* into *flat* (no duplicates by name)."""
    sub_tds = getattr(sub, "typedefs", None)
    if not sub_tds:
        return
    existing = {td.name for td in getattr(flat, "typedefs", [])}
    if not hasattr(flat, "typedefs"):
        flat.typedefs = []
    for td in sub_tds:
        if td.name not in existing:
            flat.typedefs.append(td)
            existing.add(td.name)


def _prefix_identifiers(root: Expression, prefix: str, signal_names: set[str]) -> None:
    """Walk *root* and rename all :class:`Identifier` nodes whose name is in *signal_names*.

    Also handles hierarchical identifiers (struct field access like ``a.b``)
    where ``a`` is in *signal_names* — these are flattened to dotted names
    (e.g. ``Identifier(name='b', hierarchy=['a'])`` → ``Identifier(name='prefix.a.b')``).

    Additionally handles already-flattened dotted names (e.g. ``inst.sig.field``)
    where ``inst.sig`` is in *signal_names* — the full name is prefixed.
    """
    for node in root.walk():
        if isinstance(node, EventTrigger):
            _rename_event_trigger(node, lambda ident: _prefix_identifiers(ident, prefix, signal_names))
        elif isinstance(node, Identifier):
            if not node.hierarchy and node.name in signal_names:
                node.name = f"{prefix}.{node.name}"
            elif node.hierarchy:
                full_name = ".".join([*node.hierarchy, node.name])
                parts = [*node.hierarchy, node.name]
                for i in range(len(parts), 0, -1):
                    candidate = ".".join(parts[:i])
                    if candidate in signal_names or normalize_struct_access_name(candidate) in signal_names:
                        node.name = f"{prefix}.{full_name}"
                        node.hierarchy = None
                        break
            elif "." in node.name:
                # Already-flattened dotted name (e.g. "inst.struct_var.field")
                # Check if any prefix of the dotted name is a known signal
                parts = node.name.split(".")
                for i in range(len(parts) - 1, 0, -1):
                    candidate = ".".join(parts[:i])
                    if candidate in signal_names or normalize_struct_access_name(candidate) in signal_names:
                        node.name = f"{prefix}.{node.name}"
                        break


def _rename_event_trigger(node: EventTrigger, rename: Callable[[Identifier], None]) -> None:
    """Rename a ``->`` target (a plain string) the way *rename* renames an Identifier.

    (Flattening used to leave it alone, so `-> e` inside an instance triggered
    a nonexistent top-level `e` and no `@e` ever woke.)
    """
    *hierarchy, name = node.event.split(".")
    ident = Identifier(name, hierarchy=hierarchy or None)
    rename(ident)
    node.event = ".".join([*(ident.hierarchy or []), ident.name])


def _rename_identifiers(root: Expression, rename_map: dict[str, str]) -> None:
    """Walk *root* and rename Identifier nodes whose name is a key in *rename_map*.

    Each key maps to the fully-scoped replacement name.
    Used to propagate ancestor generate scope renames into nested blocks.
    """
    for node in root.walk():
        if isinstance(node, EventTrigger):
            _rename_event_trigger(node, lambda ident: _rename_identifiers(ident, rename_map))
        elif isinstance(node, Identifier):
            if not node.hierarchy and node.name in rename_map:
                node.name = rename_map[node.name]
            elif node.hierarchy:
                first_part = node.hierarchy[0]
                if first_part in rename_map:
                    new_base = rename_map[first_part]
                    parts = [new_base, *list(node.hierarchy[1:]), node.name]
                    node.name = ".".join(parts)
                    node.hierarchy = None
                    continue
                base_part = first_part.split("[", 1)[0] if "[" in first_part else first_part
                if base_part in rename_map:
                    suffix = first_part[len(base_part) :]
                    new_base = f"{rename_map[base_part]}{suffix}"
                    parts = [new_base, *list(node.hierarchy[1:]), node.name]
                    node.name = ".".join(parts)
                    node.hierarchy = None


# ── Interface flattening ─────────────────────────────────────────────


def _flatten_interface_instances(flat: Module, intf_instances: list[tuple[str, object]]) -> None:
    """Create prefixed signals for interface instances and wire continuous assigns."""
    from ..model.interface import Interface as InterfaceModel  # noqa: PLC0415

    for inst_name, intf in intf_instances:
        if not isinstance(intf, InterfaceModel):
            continue
        for net in intf.nets:
            flat.nets.append(
                Net(
                    f"{inst_name}.{net.name}",
                    net.kind,
                    width=net.width,
                    signed=net.signed,
                    dimensions=net.dimensions,
                    packed_dim_count=net.packed_dim_count,
                    packed_only=net.packed_only,
                )
            )
        for var in intf.variables:
            flat.variables.append(
                Variable(
                    f"{inst_name}.{var.name}",
                    var.kind,
                    width=var.width,
                    signed=var.signed,
                    dimensions=var.dimensions,
                    packed_dim_count=var.packed_dim_count,
                    packed_only=var.packed_only,
                )
            )
        # Copy continuous assigns with prefixed identifiers
        intf_signals = _submodule_signal_names_from_intf(intf)
        for ca in intf.continuous_assigns:
            ca_copy = copy.deepcopy(ca)
            _prefix_identifiers(ca_copy, inst_name, intf_signals)
            flat.continuous_assigns.append(ca_copy)
        # Copy typedefs from interface
        for td in intf.typedefs:
            if not hasattr(flat, "typedefs"):
                flat.typedefs = []
            flat.typedefs.append(td)


def _submodule_signal_names_from_intf(intf: object) -> set[str]:
    """Return signal names from an interface."""
    names: set[str] = set()
    for n in intf.nets:
        names.add(n.name)
    for v in intf.variables:
        names.add(v.name)
    return names


# ── Generate elaboration ─────────────────────────────────────────────


@lru_cache(maxsize=1)
def _scope_index_parser():
    from ..verilog_parser import VerilogParser  # noqa: PLC0415

    return VerilogParser(start="constant_expression")


@lru_cache(maxsize=512)
def _parse_scope_index(text: str) -> Expression:
    from ..transforms.tree_to_model import _build_constant_expression  # noqa: PLC0415

    return _build_constant_expression(_scope_index_parser().build_tree(text), None)


def _fold_scope_indices(text: str, env: dict[str, int | str]) -> str:
    if "[" not in text or "\\" in text:
        return text
    parts, cursor = [], 0
    while (start := text.find("[", cursor)) >= 0:
        depth, end = 1, start + 1
        while end < len(text) and depth:
            depth += (text[end] == "[") - (text[end] == "]")
            end += 1
        if depth:
            return text
        index = text[start + 1 : end - 1]
        try:
            value = int(index, 10)
        except ValueError:
            try:
                value = _eval_const_expr(_parse_scope_index(index), env)
            except (ValueError, TypeError, ZeroDivisionError, UnexpectedInput):
                value = None
        parts.extend((text[cursor : start + 1], str(value) if isinstance(value, int) else index, "]"))
        cursor = end
    return "".join(parts) + text[cursor:]


def _hierarchy_references(root: VerilogNode) -> Iterable[Identifier | FunctionCall | TaskEnable]:
    pending = [root]
    while pending:
        node = pending.pop()
        if isinstance(node, (Identifier, FunctionCall, TaskEnable)):
            yield node
        # Some type declarations expose resolved range descriptors among
        # their children; those are layout data, not expression AST nodes.
        pending.extend(child for child in node._child_nodes() if isinstance(child, VerilogNode))


# cm:ba74d2
def _resolve_hierarchy_indices(root: VerilogNode, env: dict[str, int | str]) -> VerilogNode:
    """Resolve constant index text without changing the input model.

    Dynamic memory-field indices stay intact. Only roots whose reference paths
    change are copied; immutable parsed index ASTs are cached, never values
    that could leak between parameter overrides or generate iterations.
    """
    updates = {}
    for node in _hierarchy_references(root):
        original = node.task_name if isinstance(node, TaskEnable) else node.name
        path = node.hierarchy if isinstance(node, Identifier) else None
        name = _fold_scope_indices(original, env)
        hierarchy = [_fold_scope_indices(part, env) for part in path] if path else path
        if name != original or hierarchy != path:
            updates[(type(node), original, tuple(path or ()))] = (name, hierarchy)
    if not updates:
        return root
    result = copy.deepcopy(root)
    for node in _hierarchy_references(result):
        original = node.task_name if isinstance(node, TaskEnable) else node.name
        path = node.hierarchy if isinstance(node, Identifier) else None
        if update := updates.get((type(node), original, tuple(path or ()))):
            name, hierarchy = update
            if isinstance(node, TaskEnable):
                node.task_name = name
            else:
                node.name = name
            if isinstance(node, Identifier):
                node.hierarchy = list(hierarchy) if hierarchy is not None else None
    return result


def _resolve_module_hierarchy_indices(module: Module, env: dict[str, int | str]) -> Module:
    result = module
    for attr in Module.__slots__:
        if attr == "generate_blocks":
            continue  # Resolve generated bodies in their own genvar environment.
        items = getattr(module, attr, None)
        if not isinstance(items, list):
            continue
        replacements = None
        for index, item in enumerate(items):
            if not isinstance(item, VerilogNode):
                continue
            resolved = _resolve_hierarchy_indices(item, env)
            if resolved is not item:
                if replacements is None:
                    replacements = list(items)
                replacements[index] = resolved
        if replacements is not None:
            if result is module:
                result = copy.copy(module)
            setattr(result, attr, replacements)
    return result


# cm:f97081
def elaborate_generates(module: Module, param_values: dict[str, int] | None = None) -> Module:
    """Evaluate generate constructs and promote items into the module.

    Returns a **new** :class:`Module` with generate blocks resolved into
    concrete nets, variables, assigns, always/initial blocks, and instances.
    The original *module* is not mutated.
    """
    if not module.generate_blocks:
        return module

    result = Module(module.name, ports=list(module.ports))
    result.nets = list(module.nets)
    result.variables = list(module.variables)
    result.parameters = list(module.parameters)
    result.continuous_assigns = list(module.continuous_assigns)
    result.always_blocks = list(module.always_blocks)
    result.initial_blocks = list(module.initial_blocks)
    result.instances = list(module.instances)
    result.functions = list(module.functions)
    result.tasks = list(module.tasks)
    result.typedefs = list(module.typedefs)
    result.imports = list(module.imports)
    result.defparams = list(module.defparams)
    result.interface_instances = list(module.interface_instances)

    env = _build_param_env(result, param_values)
    unnamed_ct = _GenScope(
        _scope_declared_names(
            [
                *module.nets,
                *module.variables,
                *module.parameters,
                *module.instances,
                *module.functions,
                *module.tasks,
                *module.always_blocks,
                *module.initial_blocks,
                *module.generate_blocks,
            ]
        )
    )
    for gen in module.generate_blocks:
        _elaborate_one(result, gen, env, unnamed_ct)
    # generate_blocks intentionally left empty on result
    return _resolve_module_hierarchy_indices(result, _build_param_env(module, param_values))


# ── Constant expression evaluation ──────────────────────────────────

_UNARY_OPS: dict[str, object] = {
    "~": lambda v: ~v & 0xFFFFFFFF,
    "!": lambda v: int(not v),
    "-": lambda v: -v,
    "+": lambda v: v,
    # Verilog reduction operators (unary |, &, ^, etc.)
    "|": lambda v: int(v != 0),
    "&": lambda v: int(v == ((1 << v.bit_length()) - 1)) if v >= 0 else 1,
    "^": lambda v: bin(v & 0xFFFFFFFF).count("1") % 2,
    "~|": lambda v: int(v == 0),
    "~&": lambda v: int(v != ((1 << v.bit_length()) - 1)) if v >= 0 else 0,
    "~^": lambda v: int(bin(v & 0xFFFFFFFF).count("1") % 2 == 0),
    "^~": lambda v: int(bin(v & 0xFFFFFFFF).count("1") % 2 == 0),
}


def _defined(value: int | None, what: str) -> int:
    if value is None:
        raise ValueError(f"{what} in constant expression")
    return value


def _const_pow(a: int, b: int) -> int:
    return _defined(const_pow(a, b), "0 ** negative (x)")


_BINARY_OPS: dict[str, object] = {
    "+": lambda a, b: a + b,
    "-": lambda a, b: a - b,
    "*": lambda a, b: a * b,
    "/": lambda a, b: const_div(a, b) if b else 0,
    "%": lambda a, b: const_mod(a, b) if b else 0,
    "==": lambda a, b: int(a == b),
    "!=": lambda a, b: int(a != b),
    # (Of known values (an x or z operand isn't an integer): as `==`; they
    # were unsupported, leaving `parameter P = 6'sb111000 === 4'sb1000` x;
    # ivtest signed_equality.)
    "===": lambda a, b: int(a == b),
    "!==": lambda a, b: int(a != b),
    "<": lambda a, b: int(a < b),
    ">": lambda a, b: int(a > b),
    "<=": lambda a, b: int(a <= b),
    ">=": lambda a, b: int(a >= b),
    "&&": lambda a, b: int(bool(a) and bool(b)),
    "||": lambda a, b: int(bool(a) or bool(b)),
    "->": lambda a, b: int(not a or bool(b)),
    "<->": lambda a, b: int(bool(a) == bool(b)),
    "<<": lambda a, b: _defined(const_shl(a, b), "negative shift count"),
    ">>": lambda a, b: a >> b,
    # (`>>>` of a signed value is arithmetic, and a signed constant is held
    # negative; `p = 8'b10101010 >>> 3'b101` was x: ivtest pr2722330a/b.)
    ">>>": lambda a, b: a >> b,
    "<<<": lambda a, b: _defined(const_shl(a, b), "negative shift count"),
    "&": lambda a, b: a & b,
    "|": lambda a, b: a | b,
    "^": lambda a, b: a ^ b,
    "~^": lambda a, b: ~(a ^ b) & 0xFFFFFFFF,
    "^~": lambda a, b: ~(a ^ b) & 0xFFFFFFFF,
    "**": _const_pow,
}


# cm:a94064
def _const_concat_part_width(part: Expression, env: dict[str, int | str]) -> int | None:
    """Width of a part of a constant concatenation, None when unknown: a
    sized literal, a size cast, a nested concatenation of such parts (a
    parameter array of structs, `lower_parameter_arrays`), a function call,
    a replication of such a part."""
    width = getattr(part, "inferred_width", None)
    if width is None and isinstance(part, Literal):
        width = part.width
    if width is None and isinstance(part, WidthCast):
        cast = _eval_const_expr(part.width, env)
        width = cast if isinstance(cast, int) and cast > 0 else None
    if width is None and isinstance(part, Concatenation):
        widths = [_const_concat_part_width(sub, env) for sub in part.parts]
        width = None if None in widths else sum(widths)  # type: ignore[arg-type]
    if width is None and isinstance(part, Identifier):
        # (A constant function's port or local, `_const_function_widths`; or a
        # parameter: `x = {S1, CLR}` of sized ones read x; ivtest concat2.)
        known = env.get(f"$width:{part.name}", env.get(f"$bits:{part.name}"))
        width = known if isinstance(known, int) else None
    if width is None and isinstance(part, BitSelect) and isinstance(part.target, Identifier):
        if env.get(f"$array:{part.target.name}"):
            known = env.get(f"$width:{part.target.name}")
            return known if isinstance(known, int) else None
    if width is None and isinstance(part, BitSelect):
        width = 1
    if width is None and isinstance(part, RangeSelect):
        msb, lsb = _eval_const_expr(part.msb, env), _eval_const_expr(part.lsb, env)
        width = abs(msb - lsb) + 1 if isinstance(msb, int) and isinstance(lsb, int) else None
    if width is None and isinstance(part, PartSelect):
        sel = _eval_const_expr(part.width, env)
        width = sel if isinstance(sel, int) and sel > 0 else None
    if width is None and isinstance(part, FunctionCall):
        width = _user_func_return_width(part.name, env)
    if width is None and isinstance(part, Replication):
        # (`{4'b1000, {wid{1'b0}}}` used to be x: ivtest pr3409749.)
        count = _eval_const_expr(part.count, env)
        value_width = _const_concat_part_width(part.value, env)
        if isinstance(count, int) and count >= 0 and value_width is not None:
            width = count * value_width
    return width


def _eval_const_expr(expr: Expression, env: dict[str, int | str]) -> int | str:
    """Evaluate a constant expression given genvar/parameter values in *env*."""
    if isinstance(expr, StringLiteral):
        return expr.value
    if isinstance(expr, Literal):
        if expr.is_x or expr.is_z:
            # (No integer value: the caller's x. `1'bx`'s digit text was taken
            # for a string, `parameter P = 1'bx` reading 8'h78, its ASCII.)
            raise ValueError(f"{expr.original_text or expr.value!r} has x or z bits")
        if isinstance(expr.value, str):
            try:
                return int(expr.value)
            except (ValueError, TypeError):
                return expr.value
        return int(expr.value)
    if isinstance(expr, Identifier):
        if expr.name in env:
            return env[expr.name]
        raise ValueError(f"Unknown identifier '{expr.name}' in constant expression")
    if isinstance(expr, UnaryOp):
        val = _eval_const_expr(expr.operand, env)
        fn = _UNARY_OPS.get(expr.op)
        if fn is None:
            raise ValueError(f"Unsupported unary operator '{expr.op}' in constant expression")
        return fn(val)
    if isinstance(expr, BinaryOp):
        left = _eval_const_expr(expr.left, env)
        right = _eval_const_expr(expr.right, env)
        fn = _BINARY_OPS.get(expr.op)
        if fn is None:
            raise ValueError(f"Unsupported binary operator '{expr.op}' in constant expression")
        if isinstance(left, str) != isinstance(right, str) or (isinstance(left, str) and expr.op not in ("==", "!=")):
            # (A string's bits: `"ab" & 9'h1ff` raised, leaving the parameter x; ivtest fread.)
            left, right = _const_string_bits(left), _const_string_bits(right)
        lit = expr.left
        if expr.op == ">>>" and isinstance(lit, Literal) and lit.signed and lit.width and isinstance(left, int):
            # (a signed literal's value is held unsigned: `8'sb1010_1010 >>> 6`)
            if left >> (lit.width - 1) & 1:
                left -= 1 << lit.width
        return fn(left, right)
    if isinstance(expr, TernaryOp):
        cond = _eval_const_expr(expr.condition, env)
        return _eval_const_expr(expr.true_expr if cond else expr.false_expr, env)
    if isinstance(expr, WidthCast):
        # `N'(e)`: e at N bits (it raised "unsupported", leaving a parameter
        # such as ibex's `32'(!RV32E) << 8` unresolved on every engine).
        if isinstance(expr.width, Identifier) and expr.width.name not in env:
            # (a type name: its width, or the operand alone without one)
            width = env.get(f"$bits:{expr.width.name}")
            if not isinstance(width, int):
                return _eval_const_expr(expr.operand, env)
        else:
            width = _eval_const_expr(expr.width, env)
        val = _eval_const_expr(expr.operand, env)
        if not isinstance(width, int) or not isinstance(val, int) or width <= 0:
            raise ValueError("Cannot evaluate WidthCast as constant expression")
        size = _constant_expression_width(expr.operand, env)
        if size and _const_signed(expr.operand, env):
            # (a signed operand sign-extends: `4'(3'sb100)` is 4'b1100)
            val &= (1 << size) - 1
            val -= (val >> (size - 1)) << size
        return val & ((1 << width) - 1)
    if isinstance(expr, Concatenation):
        # Single-element concatenation {X} is just X.
        # Multi-element: evaluate each part and combine.
        if len(expr.parts) == 1:
            return _eval_const_expr(expr.parts[0], env)
        result = 0
        for part in expr.parts:
            part_val = _eval_const_expr(part, env)
            if not isinstance(part_val, int):
                raise ValueError("Cannot evaluate non-integer Concatenation part")
            part_width = _const_concat_part_width(part, env)
            if part_width is None:
                raise ValueError("Cannot evaluate multi-element Concatenation without width info")
            result = (result << part_width) | (part_val & ((1 << part_width) - 1))
        return result
    if isinstance(expr, Replication):
        count = _eval_const_expr(expr.count, env)
        value = _eval_const_expr(expr.value, env)
        if not isinstance(count, int) or not isinstance(value, int):
            raise ValueError("Cannot evaluate non-integer Replication")
        value_width = _const_concat_part_width(expr.value, env)
        if value_width is None:
            raise ValueError("Cannot evaluate Replication without value width info")
        mask = (1 << value_width) - 1
        result = 0
        for _ in range(count):
            result = (result << value_width) | (value & mask)
        return result
    if isinstance(expr, BitSelect) and _const_array_word(expr, env) is not None:
        key = _const_array_word(expr, env)
        if key not in env:  # (never written, or out of range: x, which has no integer value)
            raise ValueError(f"Cannot read {key} as a constant")
        return env[key]
    if isinstance(expr, BitSelect):
        target_val = _const_string_bits(_eval_const_expr(expr.target, env))
        index_val = _const_position(expr.target, _const_index(expr.index, env), env)
        if isinstance(target_val, int) and isinstance(index_val, int) and index_val >= 0:
            return (target_val >> index_val) & 1
        raise ValueError("Cannot evaluate BitSelect as constant expression")
    if isinstance(expr, RangeSelect):
        base = _const_string_bits(_eval_const_expr(expr.target, env))
        if isinstance(base, int):
            msb = _const_position(expr.target, _const_index(expr.msb, env), env)
            lsb = _const_position(expr.target, _const_index(expr.lsb, env), env)
            if isinstance(msb, int) and isinstance(lsb, int) and lsb >= 0:
                width = msb - lsb + 1
                return (base >> lsb) & ((1 << width) - 1)
        raise ValueError("Cannot evaluate RangeSelect as constant expression")
    if isinstance(expr, PartSelect):
        target_val = _const_string_bits(_eval_const_expr(expr.target, env))
        if isinstance(target_val, int):
            base_val = _const_index(expr.base, env)
            width_val = _eval_const_expr(expr.width, env)
            if isinstance(base_val, int) and isinstance(width_val, int):
                pos = _const_position(expr.target, base_val, env)
                if pos != base_val and _const_ascending(expr.target, env):
                    # (ascending: `p[b +: w]` has b leftmost, the highest position)
                    return (target_val >> (pos - width_val + 1 if expr.direction == "+:" else pos)) & (
                        (1 << width_val) - 1
                    )
                base_val = pos
                if expr.direction == "+:":
                    return (target_val >> base_val) & ((1 << width_val) - 1)
                # "-:" direction: bits[base : base - width + 1]
                lsb_val = base_val - width_val + 1
                return (target_val >> lsb_val) & ((1 << width_val) - 1)
        raise ValueError("Cannot evaluate PartSelect as constant expression")
    if isinstance(expr, FunctionCall) and (expr.is_system or expr.name.startswith("$")):
        if expr.name == "$__2state" and len(expr.arguments) == 1:
            # (`$__2state`: an assignment to an `int` local, `lower_two_state`;
            # a constant function with one read as x.)
            return _eval_const_expr(expr.arguments[0], env)
        if expr.name in ("$signed", "$unsigned") and len(expr.arguments) == 1:
            # (Every parameter holding one was x on every engine.)
            val = _eval_const_expr(expr.arguments[0], env)
            width = _constant_expression_width(expr.arguments[0], env)
            if not isinstance(val, int) or not width:
                raise ValueError(f"Cannot evaluate {expr.name} as a constant")
            val &= (1 << width) - 1
            return val - (1 << width) if expr.name == "$signed" and val >> (width - 1) else val
        if expr.name == "$__vf_real" and len(expr.arguments) == 3:  # noqa: PLR2004
            # (sim/reals.py's lowering of a constant function's real arithmetic:
            # `x += 2.0` in one left its localparam unresolved, read differently
            # on each engine; ivtest cfunc_assign_op_mixed.)
            from .reals import ITOR_S, ITOR_U, real_op  # noqa: PLC0415

            op, a, b = (_eval_const_expr(arg, env) for arg in expr.arguments)
            if not (isinstance(op, int) and isinstance(a, int) and isinstance(b, int)):
                raise ValueError("Cannot evaluate $__vf_real as a constant")
            width = 64
            if op in (ITOR_S, ITOR_U):
                width = b or _constant_expression_width(expr.arguments[1], env) or 32
                a &= (1 << width) - 1
            return real_op(op, a, 0, width, b)[0]
        if expr.name == "$clog2" and len(expr.arguments) == 1:
            val = _eval_const_expr(expr.arguments[0], env)
            if isinstance(val, int) and val < 0:
                # (Of the unsigned value at the argument's width, as Icarus:
                # `$clog2(-1)` is 32. It was 0.)
                width = _constant_expression_width(expr.arguments[0], env)
                val &= (1 << (width or max(32, val.bit_length() + 1))) - 1
            if isinstance(val, int) and val > 0:
                return (val - 1).bit_length()
            return 0
        if expr.name == "$bits" and len(expr.arguments) == 1:
            arg = expr.arguments[0]
            if isinstance(arg, Identifier):
                bits_key = f"$bits:{arg.name}"
                if bits_key in env:
                    return env[bits_key]
                if not arg.hierarchy and arg.name in INTEGER_ATOM_WIDTHS:  # (`$bits(int)`)
                    return INTEGER_ATOM_WIDTHS[arg.name]
            # Fall back: try evaluating the argument and returning 32 (integer)
            raise ValueError(f"Cannot resolve $bits({arg}) — unknown type")
        raise ValueError(f"Unsupported system function '{expr.name}' in constant expression")
    if isinstance(expr, FunctionCall):
        user_funcs = env.get("__functions__")
        if isinstance(user_funcs, dict) and expr.name in user_funcs:
            func = user_funcs[expr.name]
            arg_vals = [_const_argument(a, env) for a in expr.arguments]
            for port in func.ports[len(arg_vals) :]:
                if port.default_value is None:
                    break
                arg_vals.append(_eval_const_expr(port.default_value, env))  # (`g(2)` of `integer b = W * 2`)
            # Merge outer env so module-level parameters are accessible inside the function body.
            # Function arguments and the return variable take precedence over the outer scope.
            local_env: dict[str, int | str] = {**env, "__functions__": user_funcs}
            local_env[func.name] = 0  # initialise return variable
            widths = _const_function_widths(func, env)
            local_env.update({f"$width:{name}": w for name, w in widths.items()})
            local_env.update(_const_function_ranges(func, env))
            func_locals = [*func.locals, *func.static_storage]
            signed = [p.name for p in func.ports if p.signed] + [v.name for v in func_locals if v.signed]
            local_env.update({f"$signed:{name}": 1 for name in signed + ([func.name] if func.signed else [])})
            for v in func_locals:
                if getattr(v, "dimensions", None):
                    local_env.update(_const_array_bounds(v, env))
            for v in func_locals:
                if v.initial_value is not None:
                    # (A static local's initializer, kept as the declaration's,
                    # not a statement: evaluated afresh on each constant call,
                    # as Icarus -- `localparam a = f(2), b = f(3);` don't share.)
                    try:
                        local_env[v.name] = _eval_const_expr(v.initial_value, env)
                    except (ValueError, TypeError):
                        local_env.pop(v.name, None)
            for port, val in zip(func.ports, arg_vals):
                w = widths.get(port.name)
                if isinstance(val, str) and port.data_type != "string":
                    val = _const_string_bits(val)  # (`"FOO"` into `input [23:0]`; ~ of it crashed: ivtest br_gh345)
                if isinstance(val, int) and w is not None:
                    val &= (1 << w) - 1  # (an argument is assigned to its input port)
                    if port.signed and val >> (w - 1):
                        val -= 1 << w  # (`-9` into `input signed [3:0]` is 7; ivtest constfunc7)
                local_env[port.name] = val
            if func.body is not None:
                return _eval_user_function_body(func.name, func.body, local_env)
        raise ValueError(f"Cannot evaluate user function '{expr.name}' as constant expression")
    raise ValueError(f"Cannot evaluate {type(expr).__name__} as constant expression")


def _const_function_widths(func: FunctionDecl, env: dict[str, int | str]) -> dict[str, int]:
    """The widths of a constant function's ports, locals and return variable
    that are known (``{a, b}`` of them read x: a concatenation needs its
    parts' widths; ivtest constfunc5, constfunc14, constfunc15)."""

    def width(rng, kind: str | None) -> int | None:
        if rng is not None:
            try:
                msb, lsb = _eval_const_expr(rng.msb, env), _eval_const_expr(rng.lsb, env)
            except (ValueError, TypeError):
                return None
            return abs(msb - lsb) + 1 if isinstance(msb, int) and isinstance(lsb, int) else None
        if kind in INTEGER_ATOM_WIDTHS:
            return INTEGER_ATOM_WIDTHS[kind]
        return 1 if kind in (None, "reg", "logic", "bit", "wire") else None

    out: dict[str, int] = {}
    for port in func.ports:
        if (w := width(port.width, port.data_type)) is not None:
            out[port.name] = w
    for var in [*func.locals, *func.static_storage]:
        kind = var.kind.value if isinstance(var.kind, VariableKind) else None
        if len(getattr(var, "dimensions", None) or []) <= 1 and (w := width(var.width, kind)) is not None:
            out[var.name] = w  # (an array's: its word width)
    if (w := _user_func_return_width(func.name, env)) is not None:
        out[func.name] = w
    return out


def _const_function_ranges(func: FunctionDecl, env: dict[str, int | str]) -> dict[str, int | str]:
    """``$left:``/``$right:`` of a constant function's ranged ports, locals
    and return variable, so a select maps through its declared range
    (`_const_position`, as for a ranged parameter): ``f[1]`` of ``function
    [2:1] f`` was bit 1 of the value, not bit 0 (ivtest br_gh531). A name
    with no range of its own hides an outer parameter's."""
    out: dict[str, int | str] = {}
    decls = [*func.ports, *func.locals, *func.static_storage]
    named = [(d.name, d.width) for d in decls if len(getattr(d, "dimensions", None) or []) == 0]
    for name, rng in [*named, (func.name, func.return_range)]:
        left = right = None
        if rng is not None:
            try:
                left, right = _eval_const_expr(rng.msb, env), _eval_const_expr(rng.lsb, env)
            except (ValueError, TypeError):
                left = right = None
        if isinstance(left, int) and isinstance(right, int):
            out[f"$left:{name}"], out[f"$right:{name}"] = left, right
        elif f"$left:{name}" in env:
            out[f"$left:{name}"], out[f"$right:{name}"] = 0, 0  # (`index - 0`: as unranged)
    return out


def _user_func_return_width(func_name: str, env: dict[str, int | str]) -> int | None:
    """Return the return width of a user-defined function looked up via env['__functions__']."""
    user_funcs = env.get("__functions__")
    if not isinstance(user_funcs, dict):
        return None
    func = user_funcs.get(func_name)
    if func is None:
        return None
    if func.return_range is None:
        from ..model.functions import unranged_return_width  # noqa: PLC0415

        return unranged_return_width(func.return_kind)
    prefix = func.name.rpartition(".")[0]
    if prefix:
        prefix += "."
        env = {**env, **{k[len(prefix) :]: v for k, v in env.items() if k.startswith(prefix)}}
    try:
        msb = _eval_const_expr(func.return_range.msb, env)
        lsb = _eval_const_expr(func.return_range.lsb, env)
        if isinstance(msb, int) and isinstance(lsb, int):
            return abs(msb - lsb) + 1
    except (ValueError, TypeError):
        pass
    return None


class _ConstJump(Exception):  # noqa: N818
    """A ``return``/``break``/``continue`` in a constant function body."""

    def __init__(self, stmt: object) -> None:
        super().__init__(type(stmt).__name__)
        self.stmt = stmt


def _exec_const_stmt(stmt: object, env: dict[str, int | str], func_name: str) -> None:  # noqa: PLR0912
    """Execute a statement in a constant expression context (function body evaluation).

    Supports: ``SeqBlock``, ``BlockingAssign`` (simple or part-select LHS),
    ``IfStatement``, ``case``/``casez``/``casex``, the loops and ``return``/``break``/``continue``
    (raised as `_ConstJump`).  Updates *env* in-place.
    """
    if isinstance(stmt, ReturnStatement):
        if stmt.value is not None:
            env[func_name] = _eval_const_expr(stmt.value, env)
        raise _ConstJump(stmt)
    if isinstance(stmt, (BreakStatement, ContinueStatement)):
        raise _ConstJump(stmt)
    if isinstance(stmt, SeqBlock):
        for s in stmt.statements:
            _exec_const_stmt(s, env, func_name)
        return

    if isinstance(stmt, BlockingAssign):
        _const_store(stmt.lhs, _eval_const_expr(stmt.rhs, env), env, func_name)
        return

    if isinstance(stmt, IfStatement):
        cond_val = _eval_const_expr(stmt.condition, env)
        if cond_val:
            if stmt.then_body is not None:
                _exec_const_stmt(stmt.then_body, env, func_name)
        else:
            if stmt.else_body is not None:
                _exec_const_stmt(stmt.else_body, env, func_name)
        return

    if isinstance(stmt, (ForLoop, WhileLoop, RepeatLoop)):
        if isinstance(stmt, ForLoop):
            _exec_const_stmt(stmt.init, env, func_name)
        count = _eval_const_expr(stmt.count, env) if isinstance(stmt, RepeatLoop) else None
        for i in range(100_000):  # safety limit against infinite loops
            if isinstance(stmt, RepeatLoop):
                if not isinstance(count, int) or i >= count:
                    break
            elif not _eval_const_expr(stmt.condition, env):
                break
            if stmt.body is not None:
                try:
                    _exec_const_stmt(stmt.body, env, func_name)
                except _ConstJump as jump:
                    if isinstance(jump.stmt, BreakStatement):
                        break
                    if not isinstance(jump.stmt, ContinueStatement):
                        raise
            if isinstance(stmt, ForLoop):
                _exec_const_stmt(stmt.update, env, func_name)
        return

    if isinstance(stmt, SystemTaskCall) and re.match(r"\$(display|write|strobe|monitor)[bho]?$", stmt.task_name):
        return  # (ignored in a constant function, IEEE 1364-2005 10.4.5; ivtest constfunc13)

    if isinstance(stmt, CaseStatement):
        match = _const_case_matcher(stmt, env)
        default = None
        for item in stmt.items:
            if item.is_default:
                default = item
                continue
            if any(match(value) for value in item.values):
                if item.body is not None:
                    _exec_const_stmt(item.body, env, func_name)
                return
        if default is not None and default.body is not None:
            _exec_const_stmt(default.body, env, func_name)
        return

    raise ValueError(f"Cannot evaluate {type(stmt).__name__} in constant function body '{func_name}'")


def _negative_unsized(e: Expression) -> bool:
    return (
        isinstance(e, UnaryOp)
        and e.op == "-"
        and isinstance(e.operand, Literal)
        and e.operand.width is None
        and isinstance(e.operand.value, int)
    )


def _const_argument(arg: Expression, env: dict[str, int | str]) -> int | str:
    """A constant function call's argument: a signed one sign-extended from
    its own width (``f(3'sb100)`` into a 4-bit signed port is -4, not 4)."""
    value = _eval_const_expr(arg, env)
    if isinstance(value, int) and value >= 0 and _const_signed(arg, env):
        size = _constant_expression_width(arg, env)
        if size and value >> (size - 1) and value < 1 << size:
            value -= 1 << size
    return value


def _const_signed(expr: Expression, env: dict[str, int | str]) -> bool:
    """Whether *expr* is signed in a constant function's *env* (its
    ``$signed:`` names and ``__functions__``)."""
    from ..semantics import expr_signed  # noqa: PLC0415

    functions = env.get("__functions__")
    funcs = functions if isinstance(functions, dict) else {}
    return expr_signed(
        expr, lambda n: bool(env.get(f"$signed:{n}")), lambda f: bool(getattr(funcs.get(f), "signed", False))
    )


def _const_case_matcher(stmt: CaseStatement, env: dict[str, int | str]) -> Callable[[Expression], bool]:
    """Whether a constant function's case item matches: at the widest
    expression's width, each sign-extended from its own width when all of
    them are signed (IEEE 1800-2017 12.5; `lower_case_item_widths` at run
    time), an item's ``z``/``?`` digits (``casez``) or ``x`` ones too
    (``casex``) don't-care. (A case statement made the function
    unevaluable, so it read x; ivtest constfunc12/13.)"""
    exprs = [stmt.expression, *(v for item in stmt.items for v in item.values)]
    sizes = {id(e): _constant_expression_width(e, env) for e in exprs}
    all_signed = all(_const_signed(e, env) for e in exprs)
    width = max((w for w in sizes.values() if w), default=64)
    mask = (1 << width) - 1
    wild = {"casez": "zZ?", "casex": "xXzZ?"}.get(stmt.case_type, "")

    def extended(e: Expression, value: int | str) -> int:
        if not isinstance(value, int):
            raise ValueError("Cannot evaluate a case on a string constant")
        size = sizes.get(id(e))
        if size:
            value &= (1 << size) - 1
            if all_signed or _negative_unsized(e):  # (sign-extended; zero-extended otherwise)
                value -= (value >> (size - 1)) << size
        return value & mask

    selector = extended(stmt.expression, _eval_const_expr(stmt.expression, env))

    def match(item: Expression) -> bool:
        if isinstance(item, Literal) and isinstance(item.value, str) and item.base in ("b", "o", "h") and wild:
            bits = {"b": 1, "o": 3, "h": 4}[item.base]
            value = care = 0
            for digit in item.value.replace("_", ""):
                value, care = value << bits, care << bits
                if digit not in wild:
                    value |= int(digit, 16)
                    care |= (1 << bits) - 1
            return (selector & care) == value & care
        return selector == extended(item, _eval_const_expr(item, env))

    return match


def _const_array_bounds(var: object, env: dict[str, int | str]) -> dict[str, int | str]:
    """Env entries for a constant function's local array: `$array:` and, for
    one dimension, its index bounds (`$alo:`/`$ahi:`); each word is stored
    under ``name[index]`` (`_const_array_word`). (A local array made any
    write raise, so the function read x; ivtest constfunc15.)"""
    name = var.name  # type: ignore[attr-defined]
    out: dict[str, int | str] = {f"$array:{name}": 1}
    dims = var.dimensions  # type: ignore[attr-defined]
    if len(dims) == 1:
        try:
            a, b = _eval_const_expr(dims[0].msb, env), _eval_const_expr(dims[0].lsb, env)
        except (ValueError, TypeError):
            return out
        if isinstance(a, int) and isinstance(b, int):
            out[f"$alo:{name}"], out[f"$ahi:{name}"] = min(a, b), max(a, b)
    return out


def _const_array_word(expr: BitSelect, env: dict[str, int | str]) -> str | None:
    """The env key of the word of a one-dimension local array that *expr*
    selects, ``""`` for an index out of range or x, None when *expr* isn't a
    word of such an array."""
    if not isinstance(expr.target, Identifier) or not env.get(f"$array:{expr.target.name}"):
        return None
    name = expr.target.name
    lo, hi = env.get(f"$alo:{name}"), env.get(f"$ahi:{name}")
    if not isinstance(lo, int) or not isinstance(hi, int):
        return None
    try:
        index = _eval_const_expr(expr.index, env)
    except (ValueError, TypeError):
        return ""
    return f"{name}[{index}]" if isinstance(index, int) and lo <= index <= hi else ""


def _const_index(expr: Expression, env: dict[str, int | str]) -> int | str:
    """A select index's value: a signed sized literal is its own signed
    value, as `semantics.const_int` (a rebased index below 0 is
    `Literal(0xffffffff, width=32, signed=True)`, `sim/ascending.py`; it was
    read as bit 4294967295 of a constant function's argument, so 0, not x).
    (Not for every literal: a shift count, `>>> 3'sb110`, is unsigned.)"""
    value = _eval_const_expr(expr, env)
    if isinstance(expr, Literal) and expr.signed and expr.width and isinstance(value, int):
        if 0 <= value and value >> (expr.width - 1):
            value -= 1 << expr.width
    return value


def _const_position(target: Expression, index: int | str, env: dict[str, int | str]) -> int | str:
    """Where bit *index* of a ranged parameter (`$left:`/`$right:`, recorded
    when it is not ``[w-1:0]``) sits in its value (``parameter [4:1] p``:
    ``p[4]`` read bit 4, past the value; ivtest pr3054101a)."""
    if not isinstance(target, Identifier) or not isinstance(index, int):
        return index
    left, right = env.get(f"$left:{target.name}"), env.get(f"$right:{target.name}")
    if not isinstance(left, int) or not isinstance(right, int):
        return index
    return right - index if left < right else index - right


def _const_ascending(target: Expression, env: dict[str, int | str]) -> bool:
    if not isinstance(target, Identifier):
        return False
    left, right = env.get(f"$left:{target.name}"), env.get(f"$right:{target.name}")
    return isinstance(left, int) and isinstance(right, int) and left < right


def _const_string_bits(val: int | str) -> int | str:
    """A string constant's bits (8 per character, the first one highest) for
    a select of it or a store into a vector (ivtest function8, function9)."""
    return int.from_bytes(val.encode("latin-1", "replace"), "big") if isinstance(val, str) else val


def _const_store(lhs: Expression, val: int | str, env: dict[str, int | str], func_name: str) -> None:
    """Assign *val* to *lhs* in a constant function: the value is cut to the
    target's width (`$width:`; a signed one is sign-extended back), and a
    bit, range, part or concatenation target writes its bits. (Only a whole
    variable and a ``+:`` part were written: ``f[0] = ...``, ``f[7:4] = ...``
    and ``{a, b} = ...`` were skipped, and ``f = l + r`` kept its carry;
    ivtest constfunc3, constfunc14.)"""
    width = env.get(f"$width:{lhs.name}") if isinstance(lhs, Identifier) else None
    if isinstance(val, str) and (width is not None or not isinstance(lhs, Identifier)):
        val = _const_string_bits(val)  # (a string literal into a vector: function8)
    if isinstance(lhs, Identifier):
        if isinstance(val, int) and isinstance(width, int):
            val &= (1 << width) - 1
            if env.get(f"$signed:{lhs.name}") and val >> (width - 1):
                val -= 1 << width
        env[lhs.name] = val
        return
    if isinstance(lhs, Concatenation):
        if not isinstance(val, int):
            raise ValueError(f"Cannot assign a non-integer to a concatenation in function '{func_name}'")
        widths = [_const_concat_part_width(part, env) for part in lhs.parts]
        if None in widths:
            raise ValueError(f"Cannot assign to a concatenation of unknown widths in function '{func_name}'")
        shift = 0
        for part, width in zip(reversed(lhs.parts), reversed(widths)):
            _const_store(part, (val >> shift) & ((1 << width) - 1), env, func_name)  # type: ignore[operator]
            shift += width  # type: ignore[operator]
        return
    target = getattr(lhs, "target", None)
    if isinstance(lhs, BitSelect) and isinstance(target, Identifier) and env.get(f"$array:{target.name}"):
        key = _const_array_word(lhs, env)
        if key is None or not isinstance(val, int):
            raise ValueError(f"Cannot write a word of '{target.name}' in constant function '{func_name}'")
        if key:  # (a write out of range does nothing: IEEE 1364-2005 5.2.1)
            word = env.get(f"$width:{target.name}")
            if isinstance(word, int):
                val &= (1 << word) - 1
                if env.get(f"$signed:{target.name}") and val >> (word - 1):
                    val -= 1 << word
            env[key] = val
        return
    if not isinstance(target, Identifier) or not isinstance(val, int):
        raise ValueError(f"Cannot assign to {type(lhs).__name__} in constant function '{func_name}'")
    if isinstance(lhs, BitSelect):
        index = _const_index(lhs.index, env)
        if not isinstance(index, int):
            raise ValueError(f"Cannot evaluate a bit-select target in function '{func_name}'")
        lsb = msb = _const_position(target, index, env)
    elif isinstance(lhs, RangeSelect):
        left, right = _const_index(lhs.msb, env), _const_index(lhs.lsb, env)
        if not isinstance(left, int) or not isinstance(right, int):
            raise ValueError(f"Cannot evaluate a range-select target in function '{func_name}'")
        left, right = _const_position(target, left, env), _const_position(target, right, env)
        lsb, msb = min(left, right), max(left, right)  # type: ignore[type-var]
    elif isinstance(lhs, PartSelect):
        base, width = _const_index(lhs.base, env), _eval_const_expr(lhs.width, env)
        if not isinstance(base, int) or not isinstance(width, int):
            raise ValueError(f"Cannot evaluate a part-select target in function '{func_name}'")
        first = base if lhs.direction == "+:" else base - width + 1
        ends = _const_position(target, first, env), _const_position(target, first + width - 1, env)
        lsb, msb = min(ends), max(ends)  # type: ignore[type-var]
    else:
        raise ValueError(f"Cannot assign to {type(lhs).__name__} in constant function '{func_name}'")
    current = env.get(target.name, 0)
    if env.get(f"$array:{target.name}") or not isinstance(current, int) or not isinstance(lsb, int):
        raise ValueError(f"Cannot write a select of '{target.name}' in constant function '{func_name}'")
    # (Only the bits inside the target are written: IEEE 1800-2017 11.5.1;
    # positions through its declared range, `_const_function_ranges`.)
    val >>= max(0, -lsb)
    lsb = max(lsb, 0)
    full = env.get(f"$width:{target.name}")
    if isinstance(full, int):
        msb = min(msb, full - 1)  # type: ignore[type-var]
    width = msb - lsb + 1  # type: ignore[operator]
    if width <= 0:
        return
    mask = ((1 << width) - 1) << lsb
    _const_store(target, (current & ~mask) | ((val << lsb) & mask), env, func_name)


def _eval_user_function_body(
    func_name: str,
    stmt: object,
    local_env: dict[str, int | str],
) -> int | str:
    """Evaluate a user-defined function body at elaboration time.

    Supports sequential blocks with local variable assignments, ``for`` loops,
    ``if`` conditionals, and part-select LHS writes to the function return variable.
    The caller must have pre-initialised ``local_env[func_name] = 0``.
    """
    try:
        _exec_const_stmt(stmt, local_env, func_name)
    except _ConstJump as jump:
        if not isinstance(jump.stmt, ReturnStatement):
            raise ValueError(f"break/continue outside a loop in function '{func_name}'") from None
    result = local_env.get(func_name)
    if result is None:
        raise ValueError(f"Cannot evaluate function '{func_name}': no return assignment found in body")
    return result


# ── Generate helpers ─────────────────────────────────────────────────


def _collect_enum_values(module: Module) -> dict[str, int]:
    """Collect enum member name → integer value from typedefs (no dependency on _build_param_env)."""
    result: dict[str, int] = {}
    typedefs = getattr(module, "typedefs", None)
    if not typedefs:
        return result
    for td in typedefs:
        enum = getattr(td, "enum_type", None)
        if enum is None:
            continue
        next_val = 0
        for member in enum.members:
            if member.value is not None:
                try:
                    next_val = _eval_const_expr(member.value, result)
                except (ValueError, TypeError):
                    pass
            result[member.name] = next_val
            next_val += 1
    return result


def _seed_bits_entries(env: dict[str, int | str], module: Module) -> None:
    """Add ``$bits:typename`` entries to *env* for typedef width lookups.

    Enables ``$bits(typename)`` in constant expressions during elaboration.
    Uses two passes: first aliases/enums (no dependencies), then structs
    (may reference alias/enum types in their fields).
    """
    typedefs = getattr(module, "typedefs", None)
    if not typedefs:
        return

    struct_tds: list = []

    # Pass 1: aliases and enums (no cross-typedef dependencies)
    for td in typedefs:
        w = getattr(td, "width", None)
        if w is not None:
            bits = typedef_bits(td, env, env)  # (`typedef logic [1:0][3:0] t`: 8, it was 2)
            if bits is not None:
                env[f"$bits:{td.name}"] = bits
            continue
        et = getattr(td, "enum_type", None)
        if et is not None and getattr(et, "width", None) is not None:
            try:
                msb = _eval_const_expr(et.width.msb, env)
                lsb = _eval_const_expr(et.width.lsb, env)
                env[f"$bits:{td.name}"] = int(msb) - int(lsb) + 1
            except (ValueError, TypeError):
                pass
            continue
        if et is not None:  # (`enum {A, B}`: an int; `enum byte {...}`)
            env[f"$bits:{td.name}"] = INTEGER_ATOM_WIDTHS.get(et.base_type or "int", 1)
            continue
        st = getattr(td, "struct_type", None)
        atom = (td.type_ref or "").split(" ")[0]
        if st is None and getattr(td, "union_type", None) is None and atom in INTEGER_ATOM_WIDTHS:
            env[f"$bits:{td.name}"] = INTEGER_ATOM_WIDTHS[atom]  # (`typedef int t;`: was missing, $bits(t) 1)
            continue
        if (st is not None and getattr(st, "packed", False)) or getattr(td, "union_type", None) is not None:
            struct_tds.append(td)
        elif st is None and td.type_ref:  # (another type's name: `typedef word_t [1:0] dword_t;`)
            struct_tds.append(td)

    # Pass 2: packed structs and unions, and typedefs of another type's name,
    # in order (fields may reference the alias/enum types above, or a
    # struct/union before them -- an anonymous member's type is placed just
    # before its parent).
    for td in struct_tds:
        if td.struct_type is None and td.union_type is None:
            known = {k[len("$bits:") :]: v for k, v in env.items() if k.startswith("$bits:")}
            bits = typedef_bits(td, known, env)
            if bits is not None:
                env[f"$bits:{td.name}"] = bits
            continue
        widths = [_field_bits(fld, env) for fld in (td.struct_type or td.union_type).fields]
        if widths and None not in widths:
            env[f"$bits:{td.name}"] = sum(widths) if td.struct_type is not None else max(widths)  # type: ignore[type-var,arg-type]


# (`time t;` as a member was 1 bit wide: ivtest array_packed.)
_ATOM_FIELD_WIDTHS = {**INTEGER_ATOM_WIDTHS, "time": 64}


def _field_bits(fld, env: dict[str, int | str]) -> int | None:
    """A packed struct/union member's width for `$bits` (with its outer
    packed ranges; an `int` member is 32 -- both were missed, as were unions:
    `$bits` of one was 1; ivtest sv_union4b)."""
    if fld.width is not None:
        width = 1
        for r in [*fld.dimensions, fld.width]:
            try:
                msb, lsb = _eval_const_expr(r.msb, env), _eval_const_expr(r.lsb, env)
            except (ValueError, TypeError):
                return None
            if not (isinstance(msb, int) and isinstance(lsb, int)):
                return None
            width *= abs(msb - lsb) + 1
        return width
    dt = fld.data_type
    bits = env.get(f"$bits:{dt}")
    if not isinstance(bits, int):
        bits = _ATOM_FIELD_WIDTHS.get(dt, 1)
    for r in fld.dimensions:  # (`word_t [1:0] f`)
        try:
            msb, lsb = _eval_const_expr(r.msb, env), _eval_const_expr(r.lsb, env)
        except (ValueError, TypeError):
            return None
        if not (isinstance(msb, int) and isinstance(lsb, int)):
            return None
        bits *= abs(msb - lsb) + 1
    return bits


def _build_type_width_map(module: Module, env: dict[str, int | str] | None = None) -> dict[str, int]:
    """Build a map of typedef name -> bit width for resolving struct field types."""
    type_widths: dict[str, int] = {}
    typedefs = getattr(module, "typedefs", None)
    if not typedefs:
        return type_widths
    if env is None:
        env = _build_param_env(module)

    # Pass 1: collect alias and enum widths independent of declaration order.
    for td in typedefs:
        w = getattr(td, "width", None)
        if w is not None:
            bits = typedef_bits(td, env, env)
            if bits is not None:
                type_widths[td.name] = bits
            continue
        if td.enum_type is not None:
            w = td.enum_type.width
            if w is not None and isinstance(w.msb, Literal) and isinstance(w.lsb, Literal):
                try:
                    type_widths[td.name] = int(w.msb.value) - int(w.lsb.value) + 1
                except (TypeError, ValueError):
                    type_widths[td.name] = 32
            else:
                try:
                    msb = _eval_const_expr(w.msb, env)
                    lsb = _eval_const_expr(w.lsb, env)
                    type_widths[td.name] = int(msb) - int(lsb) + 1
                except (TypeError, ValueError, AttributeError):
                    type_widths[td.name] = 32

    # Pass 2: resolve packed struct widths using the alias/enum widths collected above.
    for td in typedefs:
        if td.width is None and td.enum_type is None and td.struct_type is None and td.union_type is None:
            bits = typedef_bits(td, type_widths, env)  # (`typedef word_t [1:0] dword_t;`)
            if bits is not None:
                type_widths[td.name] = bits
        elif td.struct_type is not None:
            type_widths[td.name] = _struct_total_width(td.struct_type, type_widths)
        elif getattr(td, "union_type", None) is not None:
            type_widths[td.name] = max((_resolved_field_width(f, type_widths) for f in td.union_type.fields), default=1)
    return type_widths


def _struct_total_width(st, type_widths: dict[str, int]) -> int:
    """Compute total width of a packed struct using resolved field type widths."""
    total = 0
    for f in st.fields:
        total += _resolved_field_width(f, type_widths)
    return total


def _resolved_field_width(field, type_widths: dict[str, int]) -> int:
    """Compute the width of a struct field, resolving typedef'd types (with
    its outer packed ranges, `logic [1:0][3:0] n`: 8 bits -- it was 4)."""
    if field.width is not None:
        try:
            ranges = [*getattr(field, "dimensions", []), field.width]
            if all(isinstance(r.msb, Literal) and isinstance(r.lsb, Literal) for r in ranges):
                width = 1
                for r in ranges:  # (`abs`: an ascending `[0:3]` was -2 bits)
                    width *= abs(int(r.msb.value) - int(r.lsb.value)) + 1
                return width
        except (TypeError, ValueError):
            pass
    data_type = getattr(field, "data_type", None)
    count = 1
    for r in getattr(field, "dimensions", None) or ():  # (`word_t [1:0] f`)
        if isinstance(r.msb, Literal) and isinstance(r.lsb, Literal):
            count *= abs(int(r.msb.value) - int(r.lsb.value)) + 1
    if data_type in type_widths:
        return type_widths[data_type] * count
    if isinstance(data_type, str) and "::" in data_type:
        bare = data_type.rsplit("::", 1)[-1]
        if bare in type_widths:
            return type_widths[bare] * count
    if data_type in _ATOM_FIELD_WIDTHS:  # (`int n;` was 1 bit wide)
        return _ATOM_FIELD_WIDTHS[data_type] * count
    return count


def _eval_assignment_pattern(
    pattern: AssignmentPattern,
    env: dict[str, int | str],
    module: Module,
) -> int:
    """Evaluate a struct assignment pattern to an integer value.

    Matches the pattern's named fields against struct typedefs to find
    the struct type, then packs field values at their bit positions.
    """
    # Default-only pattern ('{default: '0}) → all zeros or all ones
    if not pattern.named_pairs and pattern.default_value is not None and not pattern.positional:
        dv = _eval_const_expr(pattern.default_value, env)
        if isinstance(dv, int) and dv == 0:
            return 0
        if isinstance(dv, int) and dv == -1:
            return (1 << 32) - 1  # all ones for 32-bit
        return int(dv) if isinstance(dv, int) else 0

    # Named pattern: find matching struct typedef
    if not pattern.named_pairs:
        return 0

    field_names = {name for name, _ in pattern.named_pairs}
    type_widths = _build_type_width_map(module, env)
    # Supplement type_widths with $bits: entries from env
    for key, val in env.items():
        if isinstance(key, str) and key.startswith("$bits:") and isinstance(val, int):
            tname = key[6:]
            if tname not in type_widths:
                type_widths[tname] = val

    typedefs = getattr(module, "typedefs", None) or []
    matching_struct = None
    best_extra = float("inf")
    for td in typedefs:
        st = getattr(td, "struct_type", None)
        if st is None or not st.packed:
            continue
        struct_fields = {f.name for f in st.fields}
        if field_names <= struct_fields:
            extra = len(struct_fields) - len(field_names)
            if extra < best_extra:
                matching_struct = st
                best_extra = extra
                if extra == 0:
                    break  # exact match

    if matching_struct is None:
        raise ValueError(f"Cannot find matching struct type for fields: {field_names}")

    # Compute layout with resolved field widths (MSB-first packing)
    layout: dict[str, tuple[int, int]] = {}
    offset = 0
    for struct_field in reversed(matching_struct.fields):
        w = _resolved_field_width(struct_field, type_widths)
        layout[struct_field.name] = (offset, w)
        offset += w

    # Evaluate default value
    default_int = 0
    if pattern.default_value is not None:
        try:
            dv = _eval_const_expr(pattern.default_value, env)
            if isinstance(dv, int):
                default_int = dv
        except (ValueError, TypeError):
            pass

    # Start with default for all fields
    result = 0
    if default_int == -1:
        # All ones
        result = (1 << offset) - 1
    elif default_int != 0:
        # Apply default to each field
        for _, (foff, fwid) in layout.items():
            mask = (1 << fwid) - 1
            result |= (default_int & mask) << foff

    # Apply named fields
    for name, expr in pattern.named_pairs:
        if name not in layout:
            continue
        foff, fwid = layout[name]
        try:
            val = _eval_const_expr(expr, env)
            if isinstance(val, int):
                mask = (1 << fwid) - 1
                # Clear the field bits first, then set
                result &= ~(mask << foff)
                result |= (val & mask) << foff
        except (ValueError, TypeError):
            pass

    return result


def _record_param_range(param: Parameter, scope: dict[str, int | str], env: dict[str, int | str]) -> None:
    """``$left:``/``$right:`` of a parameter whose range is not ``[w-1:0]``,
    for a select of it in a constant expression (`_const_position`)."""
    if param.width is None or param.dimensions or param.param_type is not None:
        return
    try:
        left, right = _eval_const_expr(param.width.msb, scope), _eval_const_expr(param.width.lsb, scope)
    except (ValueError, TypeError):
        return
    if isinstance(left, int) and isinstance(right, int) and (left < right or right != 0):
        env[f"$left:{param.name}"], env[f"$right:{param.name}"] = left, right
        if scope is not env:
            short = param.name.rsplit(".", 1)[-1]
            scope[f"$left:{short}"], scope[f"$right:{short}"] = left, right


def _build_param_env(module: Module, overrides: dict[str, int] | None = None) -> dict[str, int | str]:
    """Build an environment mapping parameter names to integer (or string) values."""
    env: dict[str, int | str] = {}

    # Seed with enum member values from typedefs (needed for enum-typed parameters)
    enum_env = _collect_enum_values(module)
    env.update(enum_env)

    # Seed with $bits:typename entries for typedef width lookups
    _seed_bits_entries(env, module)

    # Inject the module's own functions so parameter expressions (e.g. derived
    # parameters computed via a helper function) can be evaluated.
    module_funcs = getattr(module, "functions", None)
    if module_funcs:
        env["__functions__"] = {f.name: f for f in module_funcs}

    # Iterate values and widths to a fixed point: parameters may forward-reference
    # later-declared params (e.g. M_ID_WIDTH = S_ID_WIDTH + $clog2(S_COUNT)
    # where S_COUNT is declared after M_ID_WIDTH).  Keep retrying any params
    # that failed to evaluate until no more progress is made.
    remaining = [p for p in module.parameters if p.default_value is not None]
    signed_params = {p.name for p in module.parameters if p.signed}
    while remaining:
        progress = False
        still_pending: list = []
        for p in remaining:
            # For hierarchically-prefixed params (e.g. "uut.BITS"), the default
            # expression still references unprefixed identifiers ("ENABLE_WIDE").
            # Build a local env that includes unprefixed aliases for the same prefix.
            prefix = ""
            dot = p.name.rfind(".")
            if dot >= 0:
                prefix = p.name[: dot + 1]  # e.g. "uut."
            if prefix:
                local_env = dict(env)
                for k, v in env.items():
                    if k.startswith(prefix):
                        local_env[k[len(prefix) :]] = v
                    else:
                        for tag in ("$bits:", "$left:", "$right:"):
                            if k.startswith(f"{tag}{prefix}"):
                                local_env[f"{tag}{k[len(tag) + len(prefix) :]}"] = v
            else:
                local_env = env
            width = _resolved_param_literal_width(p, env)
            _record_param_range(p, local_env, env)
            if width is not None and env.get(f"$bits:{p.name}") != width:
                env[f"$bits:{p.name}"] = width
                local_env[f"$bits:{p.name.rsplit('.', 1)[-1]}"] = width
                progress = True
            try:
                value = _function_parameter(p, local_env, module_funcs or [], signed_params)
                if value is None:
                    value = _eval_const_expr(p.default_value, local_env)
                if isinstance(value, int) and (
                    _has_negative_signed_operand(p.default_value) or _reads_negative(p.default_value, local_env)
                ):
                    value = _signed_literal_parameter(p, module, local_env, value)
                if isinstance(value, str) and p.width is not None and width is not None:
                    # (A vector parameter of a string keeps its low *width* bits:
                    # `localparam [64:0] E = "0123456789"` kept all ten
                    # characters; ivtest br937.)
                    value = int.from_bytes(value.encode("latin-1"), "big") & ((1 << width) - 1)
                if (
                    isinstance(value, int)
                    and p.signed
                    and width is not None
                    and (p.width is not None or p.param_type is not None)
                    and 0 <= value < 1 << width
                    and value >> (width - 1)
                ):
                    # (A signed parameter is held negative: `localparam signed
                    # [31:0] D = 32'hFFFF_FFFF` was 4294967295, so `N / D` and
                    # `D < 0` folded unsigned; ivtest br_gh199b.)
                    value -= 1 << width
                if p.name not in env or env[p.name] != value:
                    env[p.name] = value
                    progress = True
                if width is None:
                    still_pending.append(p)
            except (ValueError, TypeError):
                # An x or z literal has no integer value, but the whole may
                # (`1 || 1'bx`): then it is an ordinary integer parameter.
                if _has_x_literal(p.default_value):
                    four_state = _four_state_parameter(p, local_env)
                    if four_state is not None and not four_state.mask:
                        val = four_state.val
                        if p.signed and val >> (four_state.width - 1):
                            val -= 1 << four_state.width
                        env[p.name] = val
                        progress = True
                        continue
                # Try evaluating as a struct assignment pattern
                if isinstance(p.default_value, AssignmentPattern):
                    try:
                        env[p.name] = _eval_assignment_pattern(p.default_value, local_env, module)
                        progress = True
                        continue
                    except (ValueError, TypeError):
                        pass
                still_pending.append(p)
        if not progress:
            break
        remaining = still_pending
    if overrides:
        env.update(overrides)

    # Re-seed $bits entries now that parameters are resolved – typedefs whose
    # widths reference parameters (e.g. typedef logic [Param-1:0] ...) can now
    # be evaluated.  Typedef width expressions use unprefixed identifiers, so
    # create a supplementary env with unprefixed aliases for all dotted params.
    seed_env = dict(env)
    for k, v in env.items():
        dot = k.rfind(".")
        if dot >= 0:
            short = k[dot + 1 :]
            if short not in seed_env:
                seed_env[short] = v
    _seed_bits_entries(seed_env, module)
    # Copy only the new $bits: entries back into env
    for k, v in seed_env.items():
        if k.startswith("$bits:") and k not in env:
            env[k] = v

    return env


def _build_enum_env(module: Module) -> dict[str, tuple[int, int]]:
    """Build an environment mapping enum member names to (value, width) pairs.

    Scans ``module.typedefs`` for ``EnumType`` declarations and returns a dict
    mapping each member name to its constant value and width.  Members without
    explicit values are auto-numbered sequentially from the last assigned value.
    """
    result: dict[str, tuple[int, int]] = {}
    typedefs = getattr(module, "typedefs", None)
    if not typedefs:
        return result

    param_env = _build_param_env(module)

    for td in typedefs:
        enum = getattr(td, "enum_type", None)
        if enum is None:
            continue
        # Determine the width of the enum type
        width = 32  # default
        if enum.width is not None:
            if isinstance(enum.width.msb, Literal) and isinstance(enum.width.lsb, Literal):
                try:
                    width = int(enum.width.msb.value) - int(enum.width.lsb.value) + 1
                except (TypeError, ValueError):
                    pass

        # Assign values to members
        next_val = 0
        for member in enum.members:
            if member.value is not None:
                try:
                    next_val = _eval_const_expr(member.value, param_env)
                except (ValueError, TypeError):
                    pass  # keep next_val
            if member.name not in result:
                result[member.name] = (next_val, width)
            next_val += 1
    return result


def signed_enum_members(module: Module) -> set[str]:
    """The enum member constants of *module*'s typedefs that are signed: a
    signed base type (``int`` and the other integer atoms are, unless
    ``unsigned``), or none (``int``). ``$display(A)`` and ``A < 0`` of
    ``enum logic signed [3:0] {A = -3}`` treat ``A`` as -3 (it was 13)."""
    names: set[str] = set()
    for td in getattr(module, "typedefs", None) or ():
        enum = getattr(td, "enum_type", None)
        if enum is not None and (enum.signed or enum.base_type is None):
            names.update(member.name for member in enum.members)
    return names


def _build_struct_env(module: Module) -> tuple[dict[str, StructLayout], dict[str, StructLayout]]:
    """Build struct type registry from module typedefs.

    Returns:
        (type_map, signal_map) where:
        - type_map maps typedef name -> StructLayout
        - signal_map maps variable name -> StructLayout (for struct-typed variables)
    """
    type_map: dict[str, StructLayout] = {}
    signal_map: dict[str, StructLayout] = {}
    struct_defs: dict[str, object] = {}

    typedefs = getattr(module, "typedefs", None)
    type_widths = _build_type_width_map(module)
    if typedefs:
        for td in typedefs:
            st = getattr(td, "struct_type", None)
            union = getattr(td, "union_type", None)
            # (Unpacked too: a member is always an integral type in the
            # model, so a packed layout reads and writes it the same. An
            # unpacked struct had no layout: `p.f` was an undeclared
            # hierarchical name, which vm/vm-fast and compiled dropped.)
            if st is None and union is not None:
                # A union: every member at bit 0 (IEEE 1800-2017 7.3.1). It
                # had no layout -- a member write was lost, and the variable
                # was 1 bit wide.
                struct_defs[td.name] = union
                members = {f.name: (0, _resolved_field_width(f, type_widths)) for f in union.fields}
                total = max((w for _, w in members.values()), default=1)
                type_map[td.name] = StructLayout(name=td.name, total_width=total, fields=members)
                continue
            if st is None:
                continue
            struct_defs[td.name] = st
            layout_fields: dict[str, tuple[int, int]] = {}
            offset = 0
            for field in reversed(st.fields):
                width = _resolved_field_width(field, type_widths)
                layout_fields[field.name] = (offset, width)
                offset += width
            layout = StructLayout(
                name=td.name,
                total_width=offset,
                fields=layout_fields,
            )
            type_map[td.name] = layout

    unpacked_array_names: set[str] = set()
    for net in module.nets:
        if getattr(net, "dimensions", None):
            unpacked_array_names.add(net.name)
    for var in module.variables:
        if getattr(var, "dimensions", None):
            unpacked_array_names.add(var.name)
    for port in module.ports:
        if getattr(port, "dimensions", None):
            unpacked_array_names.add(port.name)

    def _struct_assign_base(expr: Expression) -> str | None:
        if isinstance(expr, Identifier) and expr.hierarchy is None:
            return expr.name
        if isinstance(expr, BitSelect) and isinstance(expr.target, Identifier) and expr.target.hierarchy is None:
            base_name = expr.target.name
            if base_name in unpacked_array_names:
                return base_name
        return None

    # Scan variables and ports for struct-typed ones
    if type_map:
        for var in module.variables:
            tn = getattr(var, "type_name", None)
            if tn:
                bare = tn.rsplit("::", 1)[-1] if "::" in tn else tn
                if bare in type_map:
                    signal_map[var.name] = type_map[bare]
        for decl in (*module.ports, *module.nets):
            dt = getattr(decl, "data_type", None)
            if dt:
                bare = dt.rsplit("::", 1)[-1] if "::" in dt else dt
                if bare in type_map:
                    signal_map.setdefault(decl.name, type_map[bare])

        changed = True
        while changed:
            changed = False
            for assign in getattr(module, "continuous_assigns", []):
                if not isinstance(assign, ContinuousAssign):
                    continue
                lhs_name = _struct_assign_base(assign.lhs)
                rhs_name = _struct_assign_base(assign.rhs)
                if lhs_name is None or rhs_name is None:
                    continue
                lhs_layout = signal_map.get(lhs_name)
                rhs_layout = signal_map.get(rhs_name)
                if lhs_layout is not None and rhs_layout is None:
                    signal_map[rhs_name] = lhs_layout
                    changed = True
                elif rhs_layout is not None and lhs_layout is None:
                    signal_map[lhs_name] = rhs_layout
                    changed = True

        nested_added = True
        while nested_added:
            nested_added = False
            for signal_name, layout in list(signal_map.items()):
                struct_type = struct_defs.get(layout.name)
                if struct_type is None:
                    continue
                for field in struct_type.fields:
                    data_type = getattr(field, "data_type", None)
                    bare = (
                        data_type.rsplit("::", 1)[-1] if isinstance(data_type, str) and "::" in data_type else data_type
                    )
                    nested_layout = type_map.get(bare)
                    if nested_layout is None:
                        continue
                    nested_name = f"{signal_name}.{field.name}"
                    if nested_name not in signal_map:
                        signal_map[nested_name] = nested_layout
                        nested_added = True

    return type_map, signal_map


# cm:488174
# cm:2e9d4b
def declare_implicit_nets(module: Module) -> None:
    """Declare each undeclared name a port connection or a continuous
    assignment's target uses as a 1-bit wire (IEEE 1364-2005 4.5, an implicit
    net), in place. Run after ``resolve_sv_imports`` (package names count as
    declared). Compiled had no signal for one and read x; reference kept the
    port's full width (an implicit net is a scalar whatever it connects to).
    Names inside generate blocks are left alone.
    """
    declared = {
        *(p.name for p in module.ports),
        *(n.name for n in module.nets),
        *(v.name for v in module.variables),
        *(p.name for p in module.parameters),
        *(f.name for f in module.functions),
        *(t.name for t in module.tasks),
        *(i.instance_name for i in module.instances),
        *(name for name, _iface in module.interface_instances),
    }
    for td in module.typedefs or ():
        enum = getattr(td, "enum_type", None)
        declared.update(m.name for m in getattr(enum, "members", None) or ())

    def bare_names(expr: object) -> list[str]:
        # (A dotted name -- `bus.data`, a struct field or hierarchical reference -- is never an implicit net.)
        if isinstance(expr, Identifier) and not expr.hierarchy and not any(c in expr.name for c in ".[("):
            return [expr.name]
        if isinstance(expr, Concatenation):
            return [n for part in expr.parts for n in bare_names(part)]
        return []

    used: list[str] = []
    for inst in module.instances:
        for conn in inst.port_connections:
            used.extend(bare_names(conn.expression))
    for assign in module.continuous_assigns:
        used.extend(bare_names(assign.lhs))
    for name in dict.fromkeys(used):
        if name not in declared:
            module.nets.append(Net(name, kind=NetKind.WIRE))
            declared.add(name)


def resolve_sv_imports(module: Module, design: Design | None) -> None:  # noqa: PLR0912
    """Copy package symbols into module scope based on import declarations.

    Scans ``module.imports`` and for each referenced package found in *design*,
    copies its parameters and typedefs into the module so that elaboration
    and simulation can resolve them.  Duplicate names are skipped.
    """
    imports = getattr(module, "imports", None) or []
    if design is None:
        return
    packages = getattr(design, "packages", None)
    if not packages:
        return
    pkg_map = {p.name: p for p in packages}
    if UNIT_PACKAGE in pkg_map and not any(imp.package_name == UNIT_PACKAGE for imp in imports):
        # (declarations outside every module: each module sees them)
        imports = [ImportDecl(UNIT_PACKAGE, "*"), *imports]
    existing_params = {p.name for p in module.parameters}
    existing_typedefs = {td.name for td in getattr(module, "typedefs", [])}
    existing_subprograms = {sub.name for sub in [*module.functions, *module.tasks]}
    own = _own_names(module, packages)

    for imp in imports:
        pkg = pkg_map.get(imp.package_name)
        if pkg is None:
            continue
        # Its functions and tasks, as copies (the module's passes rewrite
        # them in place). They used to stay in the package: a call of one
        # read x, silently.
        for sub in [*getattr(pkg, "functions", []), *getattr(pkg, "tasks", [])]:
            if (imp.is_wildcard or sub.name == imp.item_name) and sub.name not in existing_subprograms:
                sub = copy.deepcopy(sub)
                local = {sub.name, *(d.name for d in [*sub.ports, *sub.locals])}
                _bind_package_names(module, pkg, sub, own, existing_params, local)
                (module.functions if isinstance(sub, FunctionDecl) else module.tasks).append(sub)
                existing_subprograms.add(sub.name)
        for p in pkg.parameters:
            if (imp.is_wildcard or p.name == imp.item_name) and p.name not in existing_params:
                module.parameters.append(_bind_package_names(module, pkg, p, own, existing_params))
                existing_params.add(p.name)
        for td in pkg.typedefs:
            if (imp.is_wildcard or td.name == imp.item_name) and td.name not in existing_typedefs:
                module.typedefs.append(_bind_package_names(module, pkg, td, own, existing_params))
                existing_typedefs.add(td.name)

    def _iter_qualified_type_refs() -> Iterable[tuple[str, str]]:
        def _yield_ref(type_name: str | None) -> Iterable[tuple[str, str]]:
            if not isinstance(type_name, str) or "::" not in type_name:
                return
            pkg_name, item_name = type_name.rsplit("::", 1)
            if pkg_name and item_name:
                yield pkg_name, item_name

        for port in module.ports:
            yield from _yield_ref(getattr(port, "data_type", None))
        for param in module.parameters:
            # (`parameter p::cfg_t Cfg = '0`: its fields' layout; pulp's axi_lite_xbar)
            yield from _yield_ref(getattr(param, "param_type", None))
        for net in module.nets:
            yield from _yield_ref(getattr(net, "type_name", None))
            yield from _yield_ref(getattr(net, "data_type", None))
        for var in module.variables:
            yield from _yield_ref(getattr(var, "type_name", None))
            yield from _yield_ref(getattr(var, "data_type", None))
        for tf in [*getattr(module, "functions", []), *getattr(module, "tasks", [])]:
            # (`function automatic p::wide_t f(...)`: its return was 1 bit)
            yield from _yield_ref(getattr(tf, "return_type", None))
            for port in tf.ports:
                yield from _yield_ref(getattr(port, "data_type", None))
            for local in tf.locals:
                yield from _yield_ref(getattr(local, "type_name", None))
                yield from _yield_ref(getattr(local, "data_type", None))
        for td in getattr(module, "typedefs", []) or []:
            st = getattr(td, "struct_type", None)
            if st is not None:
                for field in getattr(st, "fields", []) or []:
                    yield from _yield_ref(getattr(field, "data_type", None))
            et = getattr(td, "enum_type", None)
            if et is not None:
                yield from _yield_ref(getattr(et, "base_type", None))

    pending = list(_iter_qualified_type_refs())
    while pending:
        pkg_name, item_name = pending.pop()
        pkg = pkg_map.get(pkg_name)
        if pkg is None:
            continue
        for p in pkg.parameters:
            if p.name == item_name and p.name not in existing_params:
                module.parameters.append(p)
                existing_params.add(p.name)
        for td in pkg.typedefs:
            if td.name == item_name and td.name not in existing_typedefs:
                module.typedefs.append(td)
                existing_typedefs.add(td.name)
                # The package's own types this one uses unqualified (a struct
                # field `xbar_latency_e LatencyMode`, an enum's base type).
                st, et = getattr(td, "struct_type", None), getattr(td, "enum_type", None)
                used = [getattr(f, "data_type", None) for f in getattr(st, "fields", None) or ()]
                used.append(getattr(et, "base_type", None))
                pending.extend((pkg_name, u) for u in used if isinstance(u, str) and "::" not in u)

    _resolve_qualified_values(module, pkg_map, existing_params, existing_typedefs, own)


_PACKAGE_ATTR = "__vf_package"  # (a package parameter's copy bound by `_bind_package_names`)


def _own_names(module: Module, packages: Iterable[object]) -> set[str]:
    """The names *module* declares itself (not those imported from a package)."""
    package_params = {id(p) for pkg in packages for p in pkg.parameters}  # type: ignore[attr-defined]
    own = {p.name for p in module.parameters if id(p) not in package_params and _PACKAGE_ATTR not in p.attributes}
    return own | {s.name for s in module.all_signals()} | {p.name for p in module.ports}


def _resolve_qualified_values(
    module: Module, pkg_map: dict, existing_params: set[str], existing_typedefs: set[str], own_names: set[str]
) -> None:
    """Package-qualified *values* in expressions (``p::W``, ``p::B`` of a
    package enum), with no ``import``: copy the parameter (or the enum
    typedef holding the member) in and refer to it by its plain name, which
    every engine resolves. They used to stay unresolved: `input [p::W-1:0] a`
    was 1 bit wide and `M == p::C` read x on every engine. A name the module
    declares itself (a clash) is left qualified."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    own = {s.name for s in module.all_signals()} | {p.name for p in module.ports}
    _resolve_qualified_subprograms(module, pkg_map, existing_params, existing_typedefs)
    refs: list[Identifier] = []
    for node in iter_nodes(module, set()):
        if (
            isinstance(node, Identifier)
            and node.hierarchy
            and len(node.hierarchy) == 1
            and node.hierarchy[0] in pkg_map
            and (getattr(node, "package_scoped", False) or node.hierarchy[0] not in own)
        ):
            refs.append(node)
    for ident in refs:
        pkg = pkg_map[ident.hierarchy[0]]
        name = ident.name
        param = next((p for p in pkg.parameters if p.name == name), None)
        enum_td = next(
            (
                td
                for td in pkg.typedefs
                if getattr(td, "enum_type", None) is not None
                and any(getattr(m, "name", None) == name for m in td.enum_type.members)
            ),
            None,
        )
        if param is not None:
            if name in own_names:
                # (The module's own `name`: `p::name`, as the package's
                # items naming it, reads `p.name`; it read x.)
                bound = Identifier(name)
                _bind_package_names(module, pkg, bound, own_names, existing_params)
                ident.name, ident.hierarchy, ident.package_scoped = bound.name, None, False
                continue
            if name not in existing_params:
                module.parameters.append(_bind_package_names(module, pkg, param, own_names, existing_params))
                existing_params.add(name)
        elif enum_td is not None:
            if enum_td.name not in existing_typedefs:
                module.typedefs.append(enum_td)
                existing_typedefs.add(enum_td.name)
        elif any(td.name == name for td in pkg.typedefs):
            # (a package type in a cast, `pk::t'(e)`: did not parse)
            if name not in existing_typedefs:
                _copy_package_typedef(module, pkg, name, existing_params, existing_typedefs)
            elif not any(td.name == name and td in pkg.typedefs for td in module.typedefs):
                continue  # (the module's own `name`)
        else:
            continue
        if name in own:
            continue
        ident.hierarchy = None
        ident.package_scoped = False


def _bind_package_names(
    module: Module,
    pkg: object,
    item: _T,
    own: set[str],
    existing_params: set[str],
    local: frozenset[str] | set[str] = frozenset(),
) -> _T:
    """*item* (a package's parameter, typedef or subprogram copy) with the
    package parameters it names bound to the package's: each copied into
    *module* by its plain name, or, where *module* declares that name itself
    (in *own*), as ``<package>.<name>`` (what ``p::name`` reads), *item* then
    a copy naming that. (They bound to the module's own: br_gh289b's enum
    ``{A = a}`` took the module's ``a``.) Copying in a parameter a subprogram
    uses also gives an explicit import of the subprogram what it needs
    (sv_package5: `import p1::foo;` and its `step`)."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    params = {p.name: p for p in pkg.parameters}  # type: ignore[attr-defined]

    def free_names(root: object) -> list[Identifier]:
        roots = [root, getattr(root, "width", None)]  # (a typedef's `_child_nodes` leaves the width out)
        found: dict[int, Identifier] = {}
        for each in roots:
            for node in iter_nodes(each, set()) if each is not None else ():
                if isinstance(node, Identifier) and not node.hierarchy and node.name in params:
                    if node.name not in local:
                        found[id(node)] = node
        return list(found.values())

    names = free_names(item)
    if any(n.name in own for n in names) and not isinstance(item, (FunctionDecl, TaskDecl, Identifier)):
        item = copy.deepcopy(item)  # (a subprogram is a copy already)
        if isinstance(item, Parameter):
            item.attributes[_PACKAGE_ATTR] = pkg.name  # type: ignore[attr-defined]
        names = free_names(item)
    for node in names:
        name = node.name
        if name not in own:
            if name not in existing_params:  # (in the package's order: before *item*, which uses it)
                existing_params.add(name)
                module.parameters.append(_bind_package_names(module, pkg, params[name], own, existing_params))
            continue
        qualified = f"{pkg.name}.{name}"  # type: ignore[attr-defined]
        if qualified not in existing_params:
            existing_params.add(qualified)
            param = _bind_package_names(module, pkg, copy.deepcopy(params[name]), own, existing_params)
            param.name = qualified
            param.attributes[_PACKAGE_ATTR] = pkg.name  # type: ignore[attr-defined]
            module.parameters.append(param)
        node.name = qualified
    return item


def _copy_package_typedef(
    module: Module, pkg: object, name: str, existing_params: set[str], existing_typedefs: set[str]
) -> None:
    """Copy package typedef *name* into *module*, with the package parameters
    its declaration names (`typedef logic [W-1:0] word_t;`)."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    td = next(t for t in pkg.typedefs if t.name == name)  # type: ignore[attr-defined]
    module.typedefs.append(td)
    existing_typedefs.add(name)
    for root in (td, td.width):  # (`_child_nodes` leaves the width out)
        for node in iter_nodes(root, set()) if root is not None else ():
            if isinstance(node, Identifier) and not node.hierarchy:
                _copy_package_parameter(module, pkg, node.name, existing_params)


def _copy_package_parameter(module: Module, pkg: object, name: str, existing_params: set[str]) -> None:
    param = next((p for p in pkg.parameters if p.name == name), None)  # type: ignore[attr-defined]
    if param is not None and name not in existing_params:
        module.parameters.append(param)
        existing_params.add(name)


def _resolve_qualified_subprograms(
    module: Module, pkg_map: dict, existing_params: set[str], existing_typedefs: set[str]
) -> None:
    """Package-qualified calls (``pk::f(x)``, ``pk::t(x);``) with no
    ``import``: copy the function or task in, with the package parameters,
    types and subprograms it uses unqualified, and call it by its plain name.
    (They did not parse.) A name the module declares itself is left
    qualified, and its call then fails as an undeclared one."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    copied: dict[str, str] = {}  # subprogram -> the package it was copied from
    declared = {sub.name for sub in [*module.functions, *module.tasks]}

    def copy_in(pkg: object, name: str) -> bool:
        if name in copied:
            return copied[name] == pkg.name  # type: ignore[attr-defined]
        if name in declared:
            return False
        subs = [*pkg.functions, *pkg.tasks]  # type: ignore[attr-defined]
        sub = next((s for s in subs if s.name == name), None)
        if sub is None:
            return False
        sub = copy.deepcopy(sub)
        (module.functions if isinstance(sub, FunctionDecl) else module.tasks).append(sub)
        copied[name] = pkg.name  # type: ignore[attr-defined]
        declared.add(name)
        scope = {d.name for d in [*sub.ports, *getattr(sub, "locals", ())]} | {name}
        pkg_subs = {s.name for s in subs}
        type_names = [getattr(sub, "return_type", None)]
        for decl in [*sub.ports, *getattr(sub, "locals", ())]:
            type_names += [getattr(decl, "data_type", None), getattr(decl, "type_name", None)]
        for type_name in type_names:
            if isinstance(type_name, str) and type_name not in existing_typedefs:
                if any(td.name == type_name for td in pkg.typedefs):  # type: ignore[attr-defined]
                    _copy_package_typedef(module, pkg, type_name, existing_params, existing_typedefs)
        for node in iter_nodes(sub, set()):
            if isinstance(node, Identifier) and not node.hierarchy and node.name not in scope:
                _copy_package_parameter(module, pkg, node.name, existing_params)
            elif isinstance(node, (FunctionCall, TaskEnable)):
                called = node.task_name if isinstance(node, TaskEnable) else node.name
                if called in pkg_subs:
                    copy_in(pkg, called)
        return True

    calls = [n for n in iter_nodes(module, set()) if isinstance(n, (FunctionCall, TaskEnable))]
    for call in calls:
        name = call.task_name if isinstance(call, TaskEnable) else call.name
        pkg_name, sep, item = name.partition("::")
        pkg = pkg_map.get(pkg_name)
        if not sep or pkg is None or not copy_in(pkg, item):
            continue
        if isinstance(call, TaskEnable):
            call.task_name = item
        else:
            call.name = item


_ENUM_BASE_KINDS = {
    "int": VariableKind.INT,
    "integer": VariableKind.INTEGER,
    "byte": VariableKind.BYTE,
    "shortint": VariableKind.SHORTINT,
    "longint": VariableKind.LONGINT,
    "bit": VariableKind.BIT,
}


def _resolve_typedef_widths(module: Module) -> None:
    """Resolve widths for ports/nets/variables whose type is a typedef with a known Range.

    After ``resolve_sv_imports`` has copied package typedefs into the module,
    this function evaluates typedef Range expressions (e.g. ``[IbexMuBiWidth-1:0]``)
    using the module's parameter environment and sets ``width`` on any
    port/net/variable that references the typedef but has no explicit width.

    Handles simple type alias typedefs (``typedef logic [3:0] foo_t;``),
    enum typedefs (``typedef enum logic [3:0] { ... } bar_t;``), and
    packed struct typedefs (``typedef struct packed { ... } baz_t;``).
    """
    typedefs = getattr(module, "typedefs", None)
    if not typedefs:
        return

    # Build typedef map: name -> Range (resolved or raw)
    td_width_map: dict[str, Range] = {}
    enum_kinds: dict[str, VariableKind] = {}  # (enum typedef -> its base type's kind, when not logic/reg)
    enum_signed: dict[str, bool] = {}
    struct_typedefs: list = []
    for td in typedefs:
        # Simple type alias: typedef logic [N:M] name_t;
        w = getattr(td, "width", None)
        if w is not None:
            td_width_map[td.name] = w
            continue
        atom = (td.type_ref or "").split(" ")[0] if not (td.enum_type or td.struct_type or td.union_type) else ""
        if atom in INTEGER_ATOM_WIDTHS:  # (`typedef int t;`: t was 1 bit wide)
            td_width_map[td.name] = Range(Literal(INTEGER_ATOM_WIDTHS[atom] - 1), Literal(0))
            continue
        # Enum typedef: typedef enum logic [N:M] { ... } name_t;
        et = getattr(td, "enum_type", None)
        if et is not None:
            base = et.base_type or "int"  # (IEEE 6.19: the default base type is int)
            if base in _ENUM_BASE_KINDS:
                enum_kinds[td.name] = _ENUM_BASE_KINDS[base]
                # (`enum byte unsigned {..}`: unsigned -- it took the atom's sign, and 200 read -56)
                enum_signed[td.name] = bool(et.signed) if et.base_type else True
            if getattr(et, "width", None) is not None:
                td_width_map[td.name] = et.width
            elif base in INTEGER_ATOM_WIDTHS:  # (`enum {A, B, C}` was 1 bit wide: `C` read 0)
                td_width_map[td.name] = Range(Literal(INTEGER_ATOM_WIDTHS[base] - 1), Literal(0))
            continue
        # Packed struct typedef: typedef struct packed { ... } name_t;
        st = getattr(td, "struct_type", None) or getattr(td, "union_type", None)
        if st is not None:  # (packed or not: see _build_struct_env)
            struct_typedefs.append(td)

    # Build parameter environment for evaluating Range expressions
    env = _build_param_env(module)
    from .sv_functions import iter_nodes  # noqa: PLC0415

    module_vars = {id(v) for v in module.variables}
    local_variables = [
        n for n in iter_nodes(module, set()) if isinstance(n, Variable) and id(n) not in module_vars and n.type_name
    ]

    # Resolve alias/enum type widths to concrete Ranges first (needed for struct fields)
    resolved_widths: dict[str, int] = {}
    for td_name, raw_range in td_width_map.items():
        try:
            msb_val = _eval_const_expr(raw_range.msb, env)
            lsb_val = _eval_const_expr(raw_range.lsb, env)
            resolved_widths[td_name] = int(msb_val) - int(lsb_val) + 1
        except (ValueError, TypeError):
            pass

    # Now resolve struct typedefs — struct fields may reference other typedefs
    for td in struct_typedefs:
        st = td.struct_type or td.union_type
        is_union = td.struct_type is None
        total = 0
        ok = True
        for fld in st.fields:
            if fld.width is not None:
                try:
                    # (Every packed range, evaluated and written back as
                    # literals for the layouts: `logic [W-1:0] f` was 1 bit
                    # there, and `[1:0][3:0]` / an ascending `[0:3]` wrong.)
                    ranges = [
                        Range(Literal(int(_eval_const_expr(r.msb, env))), Literal(int(_eval_const_expr(r.lsb, env))))
                        for r in [*getattr(fld, "dimensions", []), fld.width]
                    ]
                    fw = 1
                    for r in ranges:
                        fw *= abs(int(r.msb.value) - int(r.lsb.value)) + 1
                    *fld.dimensions, fld.width = ranges
                    total = max(total, fw) if is_union else total + fw
                    continue
                except (ValueError, TypeError):
                    pass
            # Field has no explicit width — check if its type is a known typedef
            dt = getattr(fld, "data_type", None)
            fw = 0
            if dt and dt in resolved_widths:
                fw = resolved_widths[dt]
            elif dt and f"$bits:{dt}" in env:
                fw = env[f"$bits:{dt}"]
            elif dt in _ATOM_FIELD_WIDTHS:  # (`int n;` was 1 bit wide)
                fw = _ATOM_FIELD_WIDTHS[dt]
            else:
                fw = 1  # (logic/bit/reg)
            count = 1
            if fld.dimensions:  # (`word_t [1:0] f`: the element is the width, the ranges outside it)
                try:
                    fld.dimensions = [
                        Range(Literal(int(_eval_const_expr(r.msb, env))), Literal(int(_eval_const_expr(r.lsb, env))))
                        for r in fld.dimensions
                    ]
                except (ValueError, TypeError):
                    ok = False
                    break
                for r in fld.dimensions:
                    count *= abs(int(r.msb.value) - int(r.lsb.value)) + 1
            # Set the resolved width on the field so _field_width/compute_layout work
            if (fw > 1 or fld.dimensions) and fld.width is None:
                fld.width = Range(Literal(fw - 1), Literal(0))
            total = max(total, fw * count) if is_union else total + fw * count
        if ok and total > 0:
            td_width_map[td.name] = Range(Literal(total - 1), Literal(0))
            resolved_widths[td.name] = total

    for td_name, raw_range in td_width_map.items():
        try:
            msb_val = _eval_const_expr(raw_range.msb, env)
            lsb_val = _eval_const_expr(raw_range.lsb, env)
            resolved_range = Range(Literal(int(msb_val)), Literal(int(lsb_val)))
        except (ValueError, TypeError):
            continue

        # Resolve port widths (handle scoped names like "ibex_pkg::pc_sel_e")
        for port in module.ports:
            if port.data_type is not None:
                dt = port.data_type
                bare = dt.rsplit("::", 1)[-1] if "::" in dt else dt
                if bare == td_name:
                    port.width = resolved_range

        # Resolve function/task port widths
        for func in getattr(module, "functions", []):
            ret = getattr(func, "return_type", None)
            if ret is not None and ret.rsplit("::", 1)[-1] == td_name and func.return_range is None:
                func.return_range = resolved_range  # (a typedef return type: it returned 1 bit)
            for port in func.ports:
                if port.data_type is None:
                    continue
                dt = port.data_type
                bare = dt.rsplit("::", 1)[-1] if "::" in dt else dt
                if bare == td_name:
                    port.width = resolved_range
        for task in getattr(module, "tasks", []):
            for port in task.ports:
                if port.data_type is None:
                    continue
                dt = port.data_type
                bare = dt.rsplit("::", 1)[-1] if "::" in dt else dt
                if bare == td_name:
                    port.width = resolved_range

        # Resolve net widths
        for net in module.nets:
            tn = getattr(net, "type_name", None)
            if tn is not None:
                bare = tn.rsplit("::", 1)[-1] if "::" in tn else tn
                if bare == td_name:
                    net.width = resolved_range

        # Resolve variable widths (module variables; and block, function and
        # task locals, which kept 1 bit: `initial begin e v = B; ...`)
        for var in module.variables:
            tn = getattr(var, "type_name", None)
            if tn is not None:
                bare = tn.rsplit("::", 1)[-1] if "::" in tn else tn
                if bare == td_name:
                    var.width = resolved_range
        for var in local_variables:
            tn = var.type_name
            if tn is not None and tn.rsplit("::", 1)[-1] == td_name and var.width is None:
                var.width = resolved_range

    # An enum's base type: `enum {..}` and `enum bit [1:0] {..}` are 2-state
    # (they started as x), `enum {..}` / `enum byte {..}` signed.
    for var in [*module.variables, *local_variables]:
        tn = getattr(var, "type_name", None)
        kind = enum_kinds.get(tn.rsplit("::", 1)[-1]) if tn else None
        if kind is not None and var.kind in (VariableKind.LOGIC, VariableKind.REG):
            var.kind = kind
            if kind in SIGNED_KINDS and enum_signed.get(tn.rsplit("::", 1)[-1], True):  # type: ignore[union-attr]
                var.signed = True


class _GenScope:
    """The generate constructs of one scope (a module or a generate block),
    numbered from 1 in source order, and the names declared there: an unnamed
    generate block is ``genblk<n>`` after its construct's number, with leading
    zeros added while that clashes with a declared name (IEEE 1800-2017 27.6).

    (Unnamed if/case blocks used to be flattened into the enclosing scope, and
    only unnamed for loops were counted, so ``genblk1.u.q`` named nothing and
    read x -- an ``@`` on it never woke, silently. ivtest unnamed_generate_block.)
    """

    __slots__ = ("count", "taken")

    def __init__(self, taken: set[str]) -> None:
        self.count = 0
        self.taken = taken

    def next_name(self) -> str:
        """Number the next construct; return its unnamed blocks' name."""
        self.count += 1
        zeros = ""
        while f"genblk{zeros}{self.count}" in self.taken:
            zeros += "0"
        return f"genblk{zeros}{self.count}"


def _scope_declared_names(items: Iterable[object]) -> set[str]:
    """The names *items* declare in their scope (signals, parameters,
    instances, subprograms, named blocks, named generate blocks)."""
    names: set[str] = set()
    for item in items:
        if isinstance(item, (Net, Variable, Parameter, FunctionDecl, TaskDecl)):
            names.add(item.name)
        elif isinstance(item, Instance):
            names.add(item.instance_name)
        elif isinstance(item, (AlwaysBlock, InitialBlock)):
            names.update(n.name for n in item.walk() if isinstance(n, (SeqBlock, ParBlock)) and n.name)
        elif isinstance(item, GenerateFor):
            names.update([item.body.name] if item.body.name else [])
        elif isinstance(item, GenerateIf):
            names.update(b.name for b in (item.then_body, item.else_body) if b is not None and b.name)
        elif isinstance(item, GenerateCase):
            names.update(i.body.name for i in item.items if i.body is not None and i.body.name)
    return names


def _directly_nested(body: object) -> GenerateIf | GenerateCase | None:
    """The if/case construct that is a bare unnamed block's only item (``else
    if``): it shares the enclosing construct's number and adds no scope."""
    items = getattr(body, "items", None)
    if getattr(body, "bare", False) and not body.name and items and len(items) == 1:  # type: ignore[attr-defined]
        if isinstance(items[0], (GenerateIf, GenerateCase)):
            return items[0]
    return None


def _elaborate_one(
    module: Module,
    gen: GenerateFor | GenerateIf | GenerateCase | GenvarDecl,
    env: dict[str, int],
    unnamed_ct: _GenScope,
    parent_scope: str = "",
    ancestor_locals: dict[str, str] | None = None,
) -> None:
    """Dispatch elaboration for a single generate construct."""
    if isinstance(gen, GenvarDecl):
        return  # declarations only — no items to produce
    if isinstance(gen, ElaborationTask):
        run_elaboration_task(gen, env, f"{module.name}.{parent_scope}" if parent_scope else module.name)
        return
    if isinstance(gen, GenerateFor):
        _elaborate_generate_for(module, gen, env, unnamed_ct.next_name(), parent_scope, ancestor_locals)
    elif isinstance(gen, (GenerateIf, GenerateCase)):
        _elaborate_generate_cond(module, gen, env, unnamed_ct.next_name(), parent_scope, ancestor_locals)


_FORMAT_SPEC = re.compile(r"%(0?\d*)([dDhHxXbBoOsStTmM%])")


# cm:9b3c5e
def run_elaboration_task(task: ElaborationTask, env: dict[str, int], scope: str) -> None:
    """Run ``$fatal``/``$error`` (raise ``ElaborationError``) or ``$warning``/
    ``$info`` (log) as elaboration reaches it, with its message formatted
    from constant arguments (``%m``: *scope*)."""
    args = list(task.arguments)
    if task.task_name == "$fatal" and args:
        args = args[1:]  # (the finish number)
    message = ""
    if args and isinstance(args[0], StringLiteral):
        fmt, rest = args[0].value, args[1:]

        def spec(match: re.Match[str]) -> str:
            kind = match.group(2).lower()
            if kind == "%":
                return "%"
            if kind == "m":
                return scope
            if not rest:
                return match.group(0)
            try:
                value = _eval_const_expr(rest.pop(0), env)
            except (ValueError, TypeError):
                return "?"
            if isinstance(value, str) or kind == "s":
                return str(value)
            digits = {"h": "x", "x": "x", "b": "b", "o": "o"}.get(kind, "d")
            return format(value, digits) if value >= 0 or digits == "d" else str(value)

        message = _FORMAT_SPEC.sub(spec, fmt)
    where = f" ({task.loc.file}:{task.loc.line})" if task.loc and task.loc.line else ""
    if task.task_name in ("$fatal", "$error"):
        raise ElaborationError(f"{task.task_name}{where}: {message or 'elaboration failed'}")
    logging.getLogger(__name__).warning("%s%s: %s", task.task_name, where, message)


class ElaborationError(ValueError):
    """A ``$fatal`` or ``$error`` elaboration task was reached."""


def _elaborate_generate_for(
    module: Module,
    gen: GenerateFor,
    env: dict[str, int],
    genblk: str,
    parent_scope: str = "",
    ancestor_locals: dict[str, str] | None = None,
) -> None:
    """Unroll a generate-for loop and promote each iteration's items."""
    block_name = gen.body.name or genblk
    env[gen.genvar] = _eval_const_expr(gen.init_value, env)

    for _ in range(65536):  # safety limit
        if not _eval_const_expr(gen.condition, env):
            break
        current_val = env[gen.genvar]
        scope_part = f"{block_name}[{current_val}]"
        scope = f"{parent_scope}.{scope_part}" if parent_scope else scope_part
        _promote_block_items(
            module,
            gen.body,
            scope,
            env,
            genvar_name=gen.genvar,
            genvar_val=current_val,
            ancestor_locals=ancestor_locals,
        )
        env[gen.genvar] = _compute_genvar_update(gen, env)

    env.pop(gen.genvar, None)


def _elaborate_generate_cond(
    module: Module,
    gen: GenerateIf | GenerateCase,
    env: dict[str, int],
    genblk: str,
    parent_scope: str = "",
    ancestor_locals: dict[str, str] | None = None,
) -> None:
    """Select and promote the matching branch of a generate-if or the matching
    item of a generate-case; an unnamed one is the scope *genblk*."""
    body = _select_generate_branch(gen, env)
    if not body:
        return
    nested = _directly_nested(body)
    if nested is not None:
        _elaborate_generate_cond(module, nested, env, genblk, parent_scope, ancestor_locals)
        return
    scope_part = body.name or genblk
    scope = f"{parent_scope}.{scope_part}" if parent_scope else scope_part
    _promote_block_items(module, body, scope, env, ancestor_locals=ancestor_locals)


def _select_generate_branch(gen: GenerateIf | GenerateCase, env: dict[str, int]) -> object | None:
    if isinstance(gen, GenerateIf):
        return gen.then_body if _eval_const_expr(gen.condition, env) else gen.else_body
    expr_val = _eval_const_expr(gen.expression, env)
    default_item = None
    for item in gen.items:
        if item.is_default:
            default_item = item
            continue
        if any(_eval_const_expr(val_expr, env) == expr_val for val_expr in item.values):
            return item.body
    return default_item.body if default_item else None


def _compute_genvar_update(gen: GenerateFor, env: dict[str, int]) -> int:  # noqa: PLR0911
    """Compute the next genvar value after one iteration."""
    current = env[gen.genvar]
    if gen.update_op in ("post++", "pre++"):
        return current + 1
    if gen.update_op in ("post--", "pre--"):
        return current - 1
    if gen.update is None:
        raise ValueError(f"GenerateFor update requires expression for op '{gen.update_op}'")
    update_val = _eval_const_expr(gen.update, env)
    if gen.update_op == "=":
        return update_val
    if gen.update_op == "+=":
        return current + update_val
    if gen.update_op == "-=":
        return current - update_val
    if gen.update_op == "*=":
        return current * update_val
    if gen.update_op == "/=":
        return current // update_val if update_val else 0
    if gen.update_op == "%=":
        return current % update_val if update_val else 0
    raise ValueError(f"Unknown genvar update op: {gen.update_op!r}")


def _promote_block_items(  # noqa: PLR0912, PLR0913
    module: Module,
    block: object,
    scope: str,
    env: dict[str, int],
    *,
    genvar_name: str | None = None,
    genvar_val: int | None = None,
    ancestor_locals: dict[str, str] | None = None,
) -> None:
    """Deep-copy items from a GenerateBlock and add them to *module*."""
    items = copy.deepcopy(block.items)
    unnamed_ct = _GenScope(_scope_declared_names(items))

    # Substitute genvar references with literal values
    if genvar_name is not None:
        for item in items:
            _substitute_genvar(item, genvar_name, genvar_val)

    # A generate block's own (local)parameters: this iteration's value, into
    # this iteration's items. They were promoted as plain `Cnt` once per
    # iteration into one shared env, so an instance override using one
    # (`.ProvideValUpd(Cnt == 10)` in a `for` -- ibex's mhpmcounters)
    # saw the last iteration's value in every iteration. Scoped names keep the
    # iterations' copies apart.
    if scope:
        for item in items:
            if not isinstance(item, Parameter) or item.default_value is None:
                continue
            try:
                value = _eval_const_expr(item.default_value, env)
            except (ValueError, TypeError):
                continue
            if not isinstance(value, int):
                continue
            env[item.name] = value
            width = parameter_signal_width(item, env, value)
            signed = item.signed or (is_untyped_parameter(item) and value_signed(item.default_value, lambda n: False))
            masked = value & ((1 << width) - 1)
            # (Sized: an unsized `original_text` was re-read as 32 bits, so a
            # `localparam [7:0] Q` displayed 8 digits and `$bits(Q)` was 32.)
            lit = Literal(
                masked, width=width, signed=signed, original_text=f"{width}'{'s' if signed else ''}h{masked:x}"
            )
            for other in items:
                if other is not item:
                    _substitute_genvar(other, item.name, value, lit)
            item.name = f"{scope}.{item.name}"

    # Collect local signal names declared in the block (need scope prefix)
    local_signals: set[str] = set()
    local_instances: set[str] = set()
    if scope:
        for item in items:
            if isinstance(item, (Net, Variable)):
                local_signals.add(item.name)
            elif isinstance(item, Instance):
                local_instances.add(item.instance_name)
        from .display_format import _LOCAL_SUBPROGRAM_NAME_ATTR, mark_instance_scope  # noqa: PLC0415

        for item in items:
            if isinstance(item, (FunctionDecl, TaskDecl)):
                item.attributes.setdefault(_LOCAL_SUBPROGRAM_NAME_ATTR, item.name)
            if isinstance(item, (FunctionDecl, TaskDecl, AlwaysBlock, InitialBlock)):
                # (`%m` in the block printed the module's scope, without `g[0]`.)
                mark_instance_scope(item, scope)
        _scope_block_subprograms(items, scope)

    for item in items:
        if not isinstance(item, (GenerateFor, GenerateIf, GenerateCase, GenvarDecl, ElaborationTask)):
            item = _resolve_hierarchy_indices(item, env)
        if isinstance(item, Net):
            if scope and item.name in local_signals:
                item.name = f"{scope}.{item.name}"
            module.nets.append(item)
        elif isinstance(item, Variable):
            if scope and item.name in local_signals:
                item.name = f"{scope}.{item.name}"
            module.variables.append(item)
        elif isinstance(item, Parameter):
            if item.default_value is not None:
                try:
                    env[item.name] = _eval_const_expr(item.default_value, env)
                except (ValueError, TypeError):
                    pass
            module.parameters.append(item)
        elif isinstance(item, TypedefDecl):
            if not any(td.name == item.name for td in getattr(module, "typedefs", [])):
                module.typedefs.append(item)
        elif isinstance(item, (FunctionDecl, TaskDecl)):
            # (They used to be dropped, so a call of one read x -- silently.)
            if ancestor_locals and item.body is not None:
                _rename_identifiers(item.body, ancestor_locals)
            if scope and local_signals and item.body is not None:
                shadow = {p.name for p in item.ports} | {v.name for v in item.locals}
                _prefix_identifiers(item.body, scope, local_signals - shadow)
            (module.functions if isinstance(item, FunctionDecl) else module.tasks).append(item)
        elif isinstance(item, ContinuousAssign):
            if ancestor_locals:
                _rename_identifiers(item, ancestor_locals)
            if scope and local_signals:
                _prefix_identifiers(item, scope, local_signals)
            module.continuous_assigns.append(item)
        elif isinstance(item, AlwaysBlock):
            if ancestor_locals:
                _rename_identifiers(item, ancestor_locals)
            if scope and local_signals:
                _prefix_identifiers(item, scope, local_signals)
            module.always_blocks.append(item)
        elif isinstance(item, InitialBlock):
            if ancestor_locals:
                _rename_identifiers(item, ancestor_locals)
            if scope and local_signals:
                _prefix_identifiers(item, scope, local_signals)
            module.initial_blocks.append(item)
        elif isinstance(item, Instance):
            if ancestor_locals:
                _rename_identifiers(item, ancestor_locals)
            if scope and local_signals:
                _prefix_identifiers(item, scope, local_signals)
            if scope:
                item.instance_name = f"{scope}.{item.instance_name}"
            module.instances.append(item)
        elif isinstance(item, DefParam):
            # `defparam u1.W = ...;` beside `u1` in the block: u1 is now `g[0].u1`.
            hierarchy = item.target.hierarchy
            if scope and hierarchy and hierarchy[0] in local_instances:
                hierarchy[0] = f"{scope}.{hierarchy[0]}"
            module.defparams.append(item)
        elif isinstance(item, (GenerateFor, GenerateIf, GenerateCase, GenvarDecl, ElaborationTask)):
            # Build accumulated ancestor locals for nested generates
            nested_ancestors = dict(ancestor_locals) if ancestor_locals else {}
            if scope:
                for sig in local_signals:
                    nested_ancestors[sig] = f"{scope}.{sig}"
            _elaborate_one(
                module,
                item,
                env,
                unnamed_ct,
                parent_scope=scope,
                ancestor_locals=nested_ancestors if nested_ancestors else None,
            )


def _scope_block_subprograms(items: list, scope: str) -> None:
    """Name the functions and tasks a generate block declares ``<scope>.<name>``
    (as a call from outside the block names them), renaming the calls of
    them in the block's items and a function's result variable."""
    names = {item.name for item in items if isinstance(item, (FunctionDecl, TaskDecl))}
    if not names:
        return
    for item in items:
        for node in item.walk():
            if isinstance(node, FunctionCall) and not node.is_system and node.name in names:
                node.name = f"{scope}.{node.name}"
            elif isinstance(node, TaskEnable) and node.task_name in names:
                node.task_name = f"{scope}.{node.task_name}"
            elif (
                isinstance(item, FunctionDecl)
                and isinstance(node, Identifier)
                and not node.hierarchy
                and node.name == item.name
            ):
                node.name = f"{scope}.{node.name}"
    for item in items:
        if isinstance(item, (FunctionDecl, TaskDecl)):
            item.name = f"{scope}.{item.name}"


def _genvar_literal(value: int) -> Literal:
    # A genvar is a signed integer: `i2 & g` of a signed 4-bit `i2` and g = -1
    # sign-extends (it was zero-extended: an unsigned literal made the whole
    # expression unsigned).
    # (As its 32-bit pattern: a negative Python value read as all ones at any
    # width, so `(a || b) ^ g` of g = -2 in a 70-bit unsigned context was
    # sign-extended instead of zero-extended -- Verilator agrees.)
    return Literal(value & 0xFFFFFFFF, width=32, signed=True, original_text=str(value) if value >= 0 else "")


def _substitute_genvar(root: VerilogNode, genvar_name: str, value: int, literal: Literal | None = None) -> None:
    """Replace ``Identifier(genvar_name)`` with ``Literal(value)`` throughout the subtree
    (*literal*, copied at each use, instead of the genvar's 32-bit signed one: a
    generate block's localparam -- `_promote_block_items`)."""

    def make() -> Literal:
        return copy.copy(literal) if literal is not None else _genvar_literal(value)

    index_pattern = re.compile(rf"\[\s*{re.escape(genvar_name)}\s*\]")

    def _replace_embedded_index(text: str) -> str:
        return index_pattern.sub(f"[{value}]", text)

    for slot in getattr(root, "__slots__", ()):
        attr = getattr(root, slot, None)
        if attr is None:
            continue
        if isinstance(attr, Identifier) and attr.name == genvar_name:
            setattr(root, slot, make())
        elif isinstance(attr, Identifier):
            attr.name = _replace_embedded_index(attr.name)
            if attr.hierarchy:
                attr.hierarchy = [_replace_embedded_index(part) for part in attr.hierarchy]
        elif isinstance(attr, (VerilogNode, Range)):
            # (A Range too: `typedef logic [SelWidth-1:0] sel_t;` in the block --
            # its width kept naming the localparam after it was renamed.)
            _substitute_genvar(attr, genvar_name, value, literal)
        elif isinstance(attr, list):
            for i, item in enumerate(attr):
                if isinstance(item, Identifier) and item.name == genvar_name:
                    attr[i] = make()
                elif isinstance(item, Identifier):
                    item.name = _replace_embedded_index(item.name)
                    if item.hierarchy:
                        item.hierarchy = [_replace_embedded_index(part) for part in item.hierarchy]
                elif isinstance(item, (VerilogNode, Range)):
                    _substitute_genvar(item, genvar_name, value, literal)
