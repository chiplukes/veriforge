"""Task output arguments that need an assignment's conversion
(`lower_task_output_conversions`).

Each engine copies a task's ``output`` port back into its argument as a raw
copy: zero-extended, x/z bits kept, a real's bits as they are. An output
argument is assigned the port as a blocking assignment would (IEEE 1800-2017
13.3), so where that differs the call writes the port into a new temporary
of the port's own type, and an ordinary assignment then gives it to the
argument -- after which every later pass (`lower_reals`, `lower_two_state`,
the engines' assignment widths) treats it like any other assignment:

- a real port and an integral argument, or the reverse (rounded, or
  converted, as any assignment);
- a signed port narrower than its argument (sign-extended);
- a 4-state port and a 2-state argument (x/z bits become 0).

ivtest implicit_cast11. Before this, the first raised ``NotImplementedError``
and the other two were copied raw on every engine.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from veriforge.model.expressions import Identifier, Literal, Range
from veriforge.model.ports import PortDirection
from veriforge.model.statements import BlockingAssign, SeqBlock, TaskEnable
from veriforge.model.variables import Variable, VariableKind
from veriforge.semantics import expr_width

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.functions import FunctionDecl, TaskDecl


def _lit32(value: int) -> Literal:
    return Literal(value, width=32, signed=True, original_text=str(value))


# cm:5c8e31
def lower_task_output_conversions(module: Module) -> Module:
    """Rewrite each task call whose output argument needs an assignment's
    conversion into ``begin call(.., tmp, ..); arg = tmp; end``, in place
    (see the module docstring)."""
    from .elaborate import _build_param_env  # noqa: PLC0415
    from .reals import _is_real_kind, _is_real_port, _width_of_decl  # noqa: PLC0415
    from .sv_functions import _lhs_base_name, _replace_statements, is_two_state, iter_nodes  # noqa: PLC0415

    tasks = {t.name: t for t in module.tasks}
    if not tasks:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decl_list: list[Any] = [*module.ports, *module.nets, *module.variables]
    module_decls: dict[str, Any] = {d.name: d for d in decl_list}
    temps: list[Variable] = []
    replacements: dict[int, object] = {}

    def convert(call: TaskEnable, decls: dict[str, Any]) -> None:
        task = tasks.get(call.task_name)
        if task is None:
            return
        backs: list[BlockingAssign] = []
        for i, port in enumerate(task.ports[: len(call.arguments)]):
            arg = call.arguments[i]
            if port.direction != PortDirection.OUTPUT or arg is None:
                continue
            base = decls.get(_lhs_base_name(arg) or "")
            if base is None:
                continue
            real_port = _is_real_port(port)
            real_arg = _is_real_kind(base) and not getattr(base, "dimensions", None) and isinstance(arg, Identifier)
            port_width = _width_of_decl(port, env)
            needed = real_port != real_arg
            if not needed and not real_port:
                try:
                    wider = expr_width(arg, lambda n: _width_of_decl(decls[n], env) if n in decls else 0, env)
                except Exception:  # noqa: BLE001 -- an unknown width: leave the copy as it was
                    wider = 0
                needed = (bool(port.signed) and wider > port_width) or (is_two_state(base) and not is_two_state(port))
            if not needed:
                continue
            name = f"__vf_task_out{len(temps)}"
            if real_port:
                temp = Variable(name, VariableKind.REAL, loc=call.loc)
            else:
                temp = Variable(
                    name, width=Range(_lit32(port_width - 1), _lit32(0)), signed=bool(port.signed), loc=call.loc
                )
            temps.append(temp)
            call.arguments[i] = Identifier(name)
            backs.append(BlockingAssign(arg, Identifier(name), loc=call.loc))
        if backs:
            replacements[id(call)] = SeqBlock(statements=[call, *backs], loc=call.loc)

    def walk(root: object, decls: dict[str, Any]) -> None:
        for node in iter_nodes(root, set()):
            if isinstance(node, TaskEnable):
                convert(node, decls)

    for block in [*module.always_blocks, *module.initial_blocks]:
        walk(block, module_decls)
    subs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for sub in subs:
        if sub.body is not None:
            local = {d.name: d for d in [*sub.ports, *getattr(sub, "locals", ())]}
            walk(sub.body, {**module_decls, **local})
    if replacements:
        module.variables.extend(temps)
        _replace_statements(module, replacements, set())
    return module
