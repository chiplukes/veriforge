"""Icarus Verilog's own system tasks and functions, lowered onto standard
Verilog before any engine sees the module (each was refused as unsupported):

- ``$sizeof(e)`` is ``$bits(e)``.
- ``$is_signed(e)``: 1 when the expression *e* is signed (IEEE 1364-2005
  5.5.1's rules), a 1-bit constant (`lower_icarus_functions`, after
  `resolve_parameter_signedness`).
- ``$ivlh_to_unsigned(v, w)`` (from Icarus's VHDL support): *v* resized to
  *w* bits, unsigned.
- ``$finish_and_return(code)`` is ``$finish`` (the process's exit code,
  *code*, isn't modeled).
- ``$deposit(target, value)`` on a variable is a blocking assignment
  (`lower_deposits`, after flattening: its target is often hierarchical,
  ``U1.r``). On a net, the deposited value lasts until its drivers' value
  next changes: a ``deposit`` `ProceduralContinuousAssign`, lowered with the
  forces (`sv_functions.lower_procedural_assign`; it raised
  ``NotImplementedError``, ivtest deposit_wire).

``$abstime`` is lowered with the time units (sim/timescale.py), and
``$abs``/``$min``/``$max`` with the reals (sim/reals.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from veriforge.model.expressions import Expression, FunctionCall, Identifier, Literal, WidthCast
from veriforge.model.statements import BlockingAssign, ProceduralContinuousAssign, SystemTaskCall
from veriforge.semantics import expr_signed

if TYPE_CHECKING:
    from veriforge.model.design import Module


# cm:3d7f1b
def lower_icarus_functions(module: Module) -> Module:
    """Lower ``$sizeof``, ``$is_signed``, ``$ivlh_to_unsigned`` and
    ``$finish_and_return`` in *module*, in place (see the module docstring)."""
    from .sv_functions import _rewrite, iter_nodes  # noqa: PLC0415

    for node in iter_nodes(module, set()):
        if isinstance(node, SystemTaskCall) and node.task_name == "$finish_and_return":
            node.task_name, node.arguments = "$finish", []
    names = ("$sizeof", "$is_signed", "$ivlh_to_unsigned")
    if not any(isinstance(n, FunctionCall) and n.name in names for n in module.walk()):
        return module
    decls: list[object] = [*module.ports, *module.nets, *module.variables, *module.parameters]
    signed = {getattr(d, "name", "") for d in decls if getattr(d, "signed", False)}
    functions = {f.name for f in module.functions if getattr(f, "signed", False)}

    def lower(expr: Expression) -> Expression | None:
        if not isinstance(expr, FunctionCall) or expr.name not in names:
            return None
        args = expr.arguments
        if expr.name == "$sizeof" and len(args) == 1:
            return FunctionCall("$bits", args, is_system=True, loc=expr.loc)
        if expr.name == "$is_signed" and len(args) == 1:
            value = int(expr_signed(args[0], lambda n: n in signed, lambda f: f in functions))
            return Literal(value, width=1, base="b", original_text=f"1'b{value}")
        if expr.name == "$ivlh_to_unsigned" and len(args) == 2:  # noqa: PLR2004
            return FunctionCall("$unsigned", [WidthCast(args[1], args[0])], is_system=True, loc=expr.loc)
        raise ValueError(f"{expr.name}: wrong number of arguments ({len(args)})")

    _rewrite(module, lower, set())
    return module


# cm:8e1f6b
def lower_deposits(module: Module) -> Module:
    """``$deposit(v, value)`` on a variable as ``v = value``, on a net as a
    ``deposit``, in place, in the flattened *module* (see the module
    docstring)."""
    from .sv_functions import _replace_statements, iter_nodes  # noqa: PLC0415

    nets = {n.name for n in module.nets} | {p.name for p in module.ports if not getattr(p, "data_type", None)}
    replacements: dict[int, object] = {}
    for node in iter_nodes(module, set()):
        if not (isinstance(node, SystemTaskCall) and node.task_name == "$deposit"):
            continue
        if len(node.arguments) != 2:  # noqa: PLR2004
            raise ValueError(f"$deposit takes 2 arguments, not {len(node.arguments)}")
        target, value = node.arguments
        root = target
        while not isinstance(root, Identifier) and hasattr(root, "target"):
            root = root.target  # type: ignore[attr-defined]
        name = ".".join([*root.hierarchy, root.name]) if isinstance(root, Identifier) and root.hierarchy else None
        name = name or (root.name if isinstance(root, Identifier) else None)
        if name is None:
            raise NotImplementedError(f"$deposit to {target} is not supported")
        if name in nets:
            replacements[id(node)] = ProceduralContinuousAssign("deposit", target, value, loc=node.loc)
        else:
            replacements[id(node)] = BlockingAssign(target, value, loc=node.loc)
    if replacements:
        _replace_statements(module, replacements, set())
    return module
