"""A net a process reads right after writing what drives it, updated at once
(as Icarus does), the same on every engine.

Every engine updates a continuously assigned net in the delta after its
inputs change, so a process that writes a variable (or forces or releases a
net) and then reads the net in the same step, with no wait between, read
its old value (ivtest force1/force2: ``force val = 4'bzzzz;`` then
``if (val !== 4'bzzzz)``; real_wire_force_rel, pr1832097a). IEEE 1364-2005
leaves it open; Icarus propagates most net updates at once.

`propagate_net_reads` finds each such read and reads the net's driver
expression in its place, through a chain of such nets, cast to the net's
width and signedness. After the step settles the expression has the net's
value, so reading it where the net already updated changes nothing.

Which nets update at once follows Icarus's net functors, in broad terms: a
copy, a select, arithmetic (``+ - * **``, unary ``-``), a comparison, a
reduction, ``$signed``/``$unsigned``, a resolved net with several drivers
and a forced net (`net_drivers.IMMEDIATE_ATTR`) do; a gate's output, a
bitwise or logical binary operator, ``~``, ``?:``, a concatenation, a shift,
``/`` and ``%`` don't (Icarus schedules those functors: its own rule also
delays a bit select and a division and not a replication, which isn't
followed here). A delayed assignment's net never does.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from veriforge.model.expressions import (
    BinaryOp,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    Range,
    TernaryOp,
    UnaryOp,
    WidthCast,
)
from veriforge.model.statements import (
    BlockingAssign,
    CaseStatement,
    DelayControl,
    DoWhileLoop,
    EventControl,
    ForeachLoop,
    ForeverLoop,
    ForLoop,
    IfStatement,
    NonblockingAssign,
    ParBlock,
    RepeatLoop,
    ReturnStatement,
    SeqBlock,
    Statement,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
)
from veriforge.model.variables import INTEGER_ATOM_WIDTHS, Variable, VariableKind
from veriforge.semantics import const_int

from .net_drivers import GATE_OUTPUT_ATTR, IMMEDIATE_ATTR

if TYPE_CHECKING:
    from veriforge.model.assignments import ContinuousAssign
    from veriforge.model.design import Module

_LATE_BINARY = frozenset({"&", "|", "^", "~^", "^~", "<<", ">>", "<<<", ">>>", "&&", "||", "/", "%"})
_LATE_UNARY = frozenset({"~"})
# (Tasks whose arguments are only read and printed at once: `$monitor` and
# `$strobe` print settled values anyway.)
_PRINTING_TASKS = frozenset(
    {
        "$display",
        "$displayb",
        "$displayh",
        "$displayo",
        "$write",
        "$writeb",
        "$writeh",
        "$writeo",
        "$fdisplay",
        "$fdisplayb",
        "$fdisplayh",
        "$fdisplayo",
        "$fwrite",
        "$fwriteb",
        "$fwriteh",
        "$fwriteo",
        "$info",
        "$warning",
        "$error",
        "$fatal",
    }
)
_MAX_NODES = 400  # (a larger expansion keeps reading the net)


def _updates_at_once(ca: ContinuousAssign) -> bool:
    """*ca*'s net changes as soon as its inputs do (module docstring)."""
    if GATE_OUTPUT_ATTR in ca.attributes:
        return False
    if ca.delay and any(const_int(d, {}) != 0 for d in ca.delay):
        return False
    if IMMEDIATE_ATTR in ca.attributes:
        return True
    rhs = ca.rhs
    if isinstance(rhs, (TernaryOp, Concatenation)):
        return False
    if isinstance(rhs, BinaryOp) and rhs.op in _LATE_BINARY:
        return False
    return not (isinstance(rhs, UnaryOp) and rhs.op in _LATE_UNARY)


def _children(node: object) -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    seen: set[str] = set()
    for klass in type(node).__mro__:
        for slot in getattr(klass, "__slots__", ()):
            if slot not in seen and slot not in ("loc", "parent", "_parse_tree", "comments", "attributes"):
                seen.add(slot)
                out.append((slot, getattr(node, slot, None)))
    return out


def _identifiers(expr: object) -> list[str]:
    """Names *expr* reads (plain identifiers)."""
    out: list[str] = []
    stack = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, Identifier):
            if not node.hierarchy:
                out.append(node.name)
            continue
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, Expression):
            stack.extend(child for _, child in _children(node))
    return out


def _size(expr: object) -> int:
    count, stack = 0, [expr]
    while stack and count <= _MAX_NODES:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, Expression):
            count += 1
            stack.extend(child for _, child in _children(node))
    return count


def _written(lhs: object) -> list[str]:
    """The signals an assignment's target writes."""
    if isinstance(lhs, Concatenation):
        return [name for part in lhs.parts for name in _written(part)]
    node = lhs
    while not isinstance(node, Identifier) and hasattr(node, "target"):
        node = node.target
    return [node.name] if isinstance(node, Identifier) and not node.hierarchy else []


def _all_writes(stmt: object, tasks: Mapping[str, object], seen: set[str] | None = None) -> set[str]:
    """Every signal *stmt* (and the tasks it calls) may write."""
    seen = set() if seen is None else seen
    out: set[str] = set()
    stack = [stmt]
    while stack:
        node = stack.pop()
        if node is None:
            continue
        if isinstance(node, list):
            stack.extend(node)
            continue
        if isinstance(node, (BlockingAssign, NonblockingAssign)):
            out.update(_written(node.lhs))
        elif isinstance(node, SystemTaskCall) and node.task_name not in _PRINTING_TASKS:
            out.update(name for arg in node.arguments for name in _identifiers(arg))
        elif isinstance(node, TaskEnable):
            out.update(name for arg in node.arguments for name in _identifiers(arg))
            task = tasks.get(node.task_name)
            if task is not None and node.task_name not in seen:
                seen.add(node.task_name)
                out |= _all_writes(getattr(task, "body", None), tasks, seen)
        if hasattr(node, "__slots__") and not isinstance(node, Expression):
            stack.extend(child for _, child in _children(node))
    return out


# cm:6d2e8b
def propagate_net_reads(module: Module) -> Module:
    """Read a net a process reads in the step it wrote the net's inputs as its
    driver expression, in place (see the module docstring). Runs after
    `net_drivers.resolve_net_drivers` and `display_format.lower_display_args`
    (a ``%v`` argument is its strength nets by then), before
    `lower_width_casts`."""
    decls: dict[str, object] = {n.name: n for n in module.nets}
    decls.update({v.name: v for v in module.variables})
    targets: dict[str, list[ContinuousAssign]] = {}
    for ca in module.continuous_assigns:
        for name in set(_written(ca.lhs)):
            targets.setdefault(name, []).append(ca)
    tasks = {t.name: t for t in module.tasks}
    procedural: set[str] = set()
    for root in [*module.initial_blocks, *module.always_blocks, *module.tasks, *module.functions]:
        procedural |= _all_writes(root.body if hasattr(root, "body") else root, tasks)
    defs: dict[str, tuple[Expression, int, bool]] = {}  # net -> (driver expression, width, signed)
    for name, assigns in targets.items():
        if len(assigns) != 1 or name in procedural or name not in decls:
            continue
        ca = assigns[0]
        if not (isinstance(ca.lhs, Identifier) and not ca.lhs.hierarchy) or not _updates_at_once(ca):
            continue
        decl = decls[name]
        if getattr(decl, "dimensions", None) or getattr(decl, "type_name", None):
            continue
        kind = getattr(getattr(decl, "kind", None), "value", None)
        if kind in ("real", "realtime", "event") or getattr(decl, "data_type", None) in ("real", "realtime"):
            continue
        rng = getattr(decl, "width", None)
        if rng is None:  # (a `byte`, `int`... has its width from its kind)
            width = INTEGER_ATOM_WIDTHS.get(kind, 64) if kind in (*INTEGER_ATOM_WIDTHS, "time") else 1
        else:
            msb, lsb = const_int(rng.msb, {}), const_int(rng.lsb, {})
            if msb is None or lsb is None:
                continue
            width = abs(msb - lsb) + 1
        defs[name] = (ca.rhs, width, bool(getattr(decl, "signed", False)))
    if not defs:
        return module

    deps_memo: dict[str, frozenset[str]] = {}

    def deps(name: str, active: frozenset[str] = frozenset()) -> frozenset[str]:
        """The signals *name*'s value comes from at once (through nets of `defs`)."""
        if name in deps_memo:
            return deps_memo[name]
        if name not in defs or name in active:
            return frozenset({name})
        out: set[str] = set()
        for read in _identifiers(defs[name][0]):
            out |= deps(read, active | {name}) if read in defs else {read}
        deps_memo[name] = frozenset(out)
        return deps_memo[name]

    def expand(name: str, dirty: set[str], active: frozenset[str]) -> Expression | None:
        rhs, width, signed = defs[name]  # (the net's width and signedness, as a read of it has)
        value = inline(copy.deepcopy(rhs), dirty, active | {name})
        if _size(value) > _MAX_NODES:
            return None
        cast = WidthCast(Literal(width, width=32), value)
        return FunctionCall("$signed" if signed else "$unsigned", [cast], is_system=True)

    def inline(expr: Expression, dirty: set[str], active: frozenset[str] = frozenset()) -> Expression:
        """*expr* with each stale net read (in *dirty*) replaced by its driver
        expression: for a condition evaluated again (a loop's, a ``wait``'s)."""
        if not dirty:
            return expr
        if isinstance(expr, Identifier):
            if not expr.hierarchy and expr.name in defs and expr.name not in active and deps(expr.name) & dirty:
                found = expand(expr.name, dirty, active)
                if found is not None:
                    return found
            return expr
        if not isinstance(expr, Expression):
            return expr
        for slot, child in _children(expr):
            if isinstance(child, Expression):
                setattr(expr, slot, inline(child, dirty, active))
            elif isinstance(child, list):
                child[:] = [inline(c, dirty, active) if isinstance(c, Expression) else c for c in child]
        return expr

    temps: dict[str, str] = {}  # net -> the variable a statement computes it into

    def temp(name: str) -> str:
        if name not in temps:
            temps[name] = f"__vf_now{len(temps)}_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"
            _, width, signed = defs[name]
            rng = Range(Literal(width - 1, width=32), Literal(0, width=32))
            module.variables.append(Variable(temps[name], kind=VariableKind.REG, width=rng, signed=signed))
        return temps[name]

    def collect(expr: object, dirty: set[str], order: list[str], seen: set[str]) -> None:
        """The stale nets *expr* reads, each after the ones it reads."""
        for read in _identifiers(expr):
            if read in defs and read not in seen and deps(read) & dirty:
                seen.add(read)
                collect(defs[read][0], dirty, order, seen)
                order.append(read)

    def rename(expr: Expression, names: set[str]) -> Expression:
        if isinstance(expr, Identifier):
            return Identifier(temp(expr.name), loc=expr.loc) if not expr.hierarchy and expr.name in names else expr
        for slot, child in _children(expr):
            if isinstance(child, Expression):
                setattr(expr, slot, rename(child, names))
            elif isinstance(child, list):
                child[:] = [rename(c, names) if isinstance(c, Expression) else c for c in child]
        return expr

    def fresh_reads(stmt: Statement, slots: list[str], dirty: set[str]) -> Statement:
        """*stmt*, its stale net reads (in *slots*) read from variables the
        statements before it compute (each net once, in order)."""
        if not dirty:
            return stmt
        order: list[str] = []
        seen: set[str] = set()
        for slot in slots:
            collect(getattr(stmt, slot), dirty, order, seen)
        if not order:
            return stmt
        names = set(order)
        for slot in slots:
            value = getattr(stmt, slot)
            if isinstance(value, Expression):
                setattr(stmt, slot, rename(value, names))
            elif isinstance(value, list):
                value[:] = [rename(v, names) if isinstance(v, Expression) else v for v in value]
        prelude: list[Statement] = [
            BlockingAssign(Identifier(temp(name)), rename(copy.deepcopy(defs[name][0]), names), loc=stmt.loc)
            for name in order
        ]
        return SeqBlock([*prelude, stmt], loc=stmt.loc)

    def visit(stmt: Statement | None, dirty: set[str]) -> tuple[Statement | None, set[str]]:  # noqa: PLR0911, PLR0912
        """*stmt* with its stale reads rewritten; the signals written since
        the last wait after it."""
        if stmt is None:
            return None, dirty
        if isinstance(stmt, SeqBlock):
            items: list[Statement] = []
            for item in stmt.statements:
                new, dirty = visit(item, dirty)
                if new is not None:
                    items.append(new)
            stmt.statements = items
            return stmt, dirty
        if isinstance(stmt, ParBlock):
            out = set(dirty)
            branches: list[Statement] = []
            for item in stmt.statements:
                new, written = visit(item, set(dirty))
                out |= written
                if new is not None:
                    branches.append(new)
            stmt.statements = branches
            return stmt, out
        if isinstance(stmt, BlockingAssign):
            return fresh_reads(stmt, ["rhs"], dirty), dirty | set(_written(stmt.lhs))
        if isinstance(stmt, NonblockingAssign):
            return fresh_reads(stmt, ["rhs"], dirty), dirty
        if isinstance(stmt, IfStatement):
            stmt.then_body, after_then = visit(stmt.then_body, set(dirty))
            stmt.else_body, after_else = visit(stmt.else_body, set(dirty))
            return fresh_reads(stmt, ["condition"], dirty), after_then | after_else
        if isinstance(stmt, CaseStatement):
            out = set(dirty)
            for case_item in stmt.items:
                case_item.body, written = visit(case_item.body, set(dirty))
                out |= written
            order: list[str] = []
            seen: set[str] = set()
            for case_item in stmt.items:
                for value in case_item.values:
                    collect(value, dirty, order, seen)
            if order:  # (an item's value: read where the case is)
                for case_item in stmt.items:
                    case_item.values = [inline(v, dirty) for v in case_item.values]
            return fresh_reads(stmt, ["expression"], dirty), out
        if isinstance(stmt, (DelayControl, EventControl)):
            stmt.body, after = visit(stmt.body, set())
            if isinstance(stmt, DelayControl):
                return fresh_reads(stmt, ["delay"], dirty), after
            return stmt, after
        if isinstance(stmt, WaitStatement):
            stmt.condition = inline(stmt.condition, dirty)
            stmt.body, after = visit(stmt.body, dirty)
            return stmt, after
        if isinstance(stmt, (ForLoop, WhileLoop, DoWhileLoop, ForeverLoop, RepeatLoop, ForeachLoop)):
            # (Each iteration may start after another's writes.)
            if isinstance(stmt, ForLoop) and stmt.init is not None:
                dirty = dirty | set(_written(stmt.init.lhs))
            entry = dirty | _all_writes(stmt, tasks)
            for slot in ("condition", "count"):
                checked = getattr(stmt, slot, None)
                if isinstance(checked, Expression):
                    setattr(stmt, slot, inline(checked, entry))
            stmt.body, out = visit(stmt.body, set(entry))
            if isinstance(stmt, ForLoop) and stmt.update is not None:
                out = out | set(_written(stmt.update.lhs))
            return stmt, entry | out
        if isinstance(stmt, SystemTaskCall):
            if stmt.task_name in _PRINTING_TASKS:
                return fresh_reads(stmt, ["arguments"], dirty), dirty
            return stmt, dirty | _all_writes(stmt, tasks)
        if isinstance(stmt, TaskEnable):
            return stmt, dirty | _all_writes(stmt, tasks)
        if isinstance(stmt, ReturnStatement) and isinstance(stmt.value, Expression):
            return fresh_reads(stmt, ["value"], dirty), dirty
        return stmt, dirty

    procs: list[Any] = [*module.initial_blocks, *module.always_blocks, *module.tasks]
    for proc in procs:
        proc.body, _ = visit(proc.body, set())
    return module
