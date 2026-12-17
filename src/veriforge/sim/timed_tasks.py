"""Calls of tasks that wait (``#d``, ``@e``, ``wait``, or a call of such a
task), inlined into their callers before any engine sees the module
(`inline_timed_tasks`).

``t(a, b);`` of ``task t(input x, output y); ... endtask`` becomes

    begin __task_t__x = a; <t's body>; b = __task_t__y; end

with the task's ports and locals as module variables ``__task_<t>__<name>``
(static task storage, as `materialize_task_locals` does for locals). The
caller's process then holds the waits itself, so every engine runs it as
any process with timing controls.

Before this, none ran such a task: the reference executor ran the body
outside the process's coroutine, so the first wait ended the process
silently, and vm, vm-fast and compiled raised ``SuspendExecution``.

A task some ``disable`` names is inlined as a block named like it (``begin
... begin : t <t's body> end ... end``), so that ``disable t`` from another
process stops the process inside it.

An ``automatic`` task's ports and locals get storage of their own at each
call it is inlined into (``__task_<t>__<name>__call<k>``): two processes
inside it at once (``fork t(1); t(2); join``) no longer share them (ivtest
automatic_task, automatic_events, br_gh165). A static local of it (one with
an initializer, IEEE 1800-2017 6.21) stays shared. A call executed again
while an earlier run of it still waits (a ``fork ... join_none`` in a loop)
shares its call's storage.

A task that waits and calls itself (directly or not) cannot be inlined and
is rejected.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from veriforge.model.expressions import Identifier
from veriforge.model.ports import PortDirection
from veriforge.model.statements import (
    BlockingAssign,
    DelayControl,
    DisableStatement,
    EventControl,
    EventTrigger,
    ParBlock,
    SeqBlock,
    Statement,
    TaskEnable,
    WaitStatement,
)
from veriforge.model.variables import Variable, VariableKind

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.functions import TaskDecl
    from veriforge.model.ports import Port

_MAX_DEPTH = 64
_KINDS = {k.value: k for k in VariableKind}


def _storage(task: TaskDecl, name: str) -> str:
    return f"__task_{task.name}__{name}"


def _port_variable(task: TaskDecl, port: Port) -> Variable:
    kind = _KINDS.get(port.data_type or "", VariableKind.REG)
    type_name = port.data_type if port.data_type and port.data_type not in _KINDS else None
    return Variable(
        _storage(task, port.name),
        kind,
        width=port.width,
        signed=bool(port.signed),
        dimensions=list(port.dimensions or []),
        packed_dim_count=getattr(port, "packed_dim_count", 0),
        type_name=type_name,
        loc=port.loc,
    )


def _timed_tasks(module: Module) -> dict[str, TaskDecl]:
    from .sv_functions import iter_nodes  # noqa: PLC0415

    tasks = {t.name: t for t in module.tasks}
    timed: set[str] = set()
    calls: dict[str, set[str]] = {}
    for task in module.tasks:
        nodes = list(iter_nodes(task.body, set())) if task.body is not None else []
        if any(isinstance(n, (DelayControl, EventControl, WaitStatement)) for n in nodes):
            timed.add(task.name)
        calls[task.name] = {n.task_name for n in nodes if isinstance(n, TaskEnable) and n.task_name in tasks}
    changed = True
    while changed:  # (a task calling one that waits waits too)
        changed = False
        for name, callees in calls.items():
            if name not in timed and callees & timed:
                timed.add(name)
                changed = True
    return {name: tasks[name] for name in timed}


def _make_static(module: Module, task: TaskDecl) -> dict[str, Variable]:
    """Give *task*'s ports and locals module storage, renaming them in its
    body. For an automatic task, the ones each call gets its own copy of
    (`_inline_call`), by their storage name, instead of adding them."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    from .sv_functions import lower_dynamic_initializers, rename_local  # noqa: PLC0415

    renames: dict[str, str] = {}
    per_call: dict[str, Variable] = {}
    for port in task.ports:
        renames[port.name] = _storage(task, port.name)
        variable = _port_variable(task, port)
        if task.is_automatic:
            per_call[variable.name] = variable
        else:
            module.variables.append(variable)
    for var in task.locals:
        hoisted = copy.copy(var)
        hoisted.name = _storage(task, var.name)
        # (A per-call initializer is a body statement already, and its
        # local's initial_value None; a static local's is kept, set once.)
        renames[var.name] = hoisted.name
        if task.is_automatic and var.initial_value is None:
            per_call[hoisted.name] = hoisted
        else:
            module.variables.append(hoisted)
    statics = {renames[v.name] for v in task.locals if v.initial_value is not None}
    if statics:
        lower_dynamic_initializers(module, only=statics)
    task.locals = []
    if task.body is not None:
        for node in iter_nodes(task.body, set()):
            if task.is_automatic and isinstance(node, (SeqBlock, ParBlock)):
                # (Inlined into a process, a block's locals would default to
                # static there: their initializers would run once, not per call.)
                for local in node.local_vars:
                    local.lifetime = local.lifetime or "automatic"
            if isinstance(node, Identifier):
                rename_local(node, renames)
            elif isinstance(node, EventTrigger) and node.event in renames:
                node.event = renames[node.event]
    return per_call


def _rename_storage(body: Statement, renames: dict[str, str]) -> None:
    from .sv_functions import iter_nodes, rename_local  # noqa: PLC0415

    for node in iter_nodes(body, set()):
        if isinstance(node, Identifier):
            rename_local(node, renames)
        elif isinstance(node, EventTrigger) and node.event in renames:
            node.event = renames[node.event]


def _inline_call(
    module: Module, call: TaskEnable, task: TaskDecl, per_call: dict[str, Variable], *, named: bool
) -> Statement:
    """*per_call*: the storage (by name) this call gets its own copy of
    (an automatic task's, `_make_static`)."""
    renames: dict[str, str] = {}
    if per_call:
        taken = {v.name for v in module.variables}
        k = 0
        while any(f"{name}__call{k}" in taken for name in per_call):
            k += 1
        for name, template in per_call.items():
            variable = copy.deepcopy(template)
            variable.name = renames[name] = f"{name}__call{k}"
            module.variables.append(variable)
    before: list[Statement] = []
    after: list[Statement] = []
    for i, port in enumerate(task.ports):
        storage = Identifier(_storage(task, port.name))
        storage.name = renames.get(storage.name, storage.name)
        arg = call.arguments[i] if i < len(call.arguments) else port.default_value
        if arg is None:
            continue
        if port.direction in (PortDirection.INPUT, PortDirection.INOUT):
            before.append(BlockingAssign(storage, copy.deepcopy(arg), loc=call.loc))
        if port.direction in (PortDirection.OUTPUT, PortDirection.INOUT):
            after.append(BlockingAssign(copy.deepcopy(arg), Identifier(storage.name), loc=call.loc))
    body = [copy.deepcopy(task.body)] if task.body is not None else []
    if renames:
        for statement in body:
            _rename_storage(statement, renames)
    if named:
        # (A block named like the task, for `disable t` from another process
        # while this one is inside it.)
        body = [SeqBlock(statements=body, name=task.name, loc=call.loc)]
    return SeqBlock(statements=[*before, *body, *after], loc=call.loc)


# cm:9c47a2
def inline_timed_tasks(module: Module) -> Module:
    """Inline every call of a task that waits, in place (see the module
    docstring)."""
    from .sv_functions import _replace_statements, iter_nodes  # noqa: PLC0415

    timed = _timed_tasks(module)
    if not timed:
        return module
    per_call = {name: _make_static(module, task) for name, task in timed.items()}
    disabled = {node.target for node in module.walk() if isinstance(node, DisableStatement)}
    roots = [*module.initial_blocks, *module.always_blocks, *(t for t in module.tasks if t.name not in timed)]
    for _ in range(_MAX_DEPTH):
        replacements: dict[int, object] = {}
        for root in roots:
            for node in iter_nodes(root, set()):
                if isinstance(node, TaskEnable) and node.task_name in timed:
                    name = node.task_name
                    replacements[id(node)] = _inline_call(
                        module, node, timed[name], per_call[name], named=name in disabled
                    )
        if not replacements:
            return module
        for root in roots:
            body = getattr(root, "body", None)
            if body is not None and id(body) in replacements:
                root.body = replacements[id(body)]  # type: ignore[attr-defined]
            _replace_statements(root, replacements, set())
    raise NotImplementedError(
        f"A task with timing controls that calls itself is not supported (module {module.name!r}: "
        f"{', '.join(sorted(timed))})"
    )
