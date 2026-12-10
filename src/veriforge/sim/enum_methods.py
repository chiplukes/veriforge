"""SystemVerilog enum methods (IEEE 1800-2017 6.19.5), lowered to plain
expressions before any engine sees the module (`lower_enum_methods`).

For a variable ``v`` of an enum type with members ``m0 .. mN-1``:

- ``v.first()`` / ``v.last()``: ``m0`` / ``mN-1``; ``v.num()``: ``N``.
- ``v.next(k)`` / ``v.prev(k)`` (*k* a constant, default 1): a chain
  ``v === m0 ? m(0+k mod N) : v === m1 ? ... : default``, wrapping around;
  a value that is not a member (or has x/z bits) gives the type's default
  initial value -- x for a 4-state base type, 0 for a 2-state one (IEEE;
  Icarus 14 does the same).
- ``v.name()``: the member's name as a string (``""`` for a non-member),
  through ``$__vf_str_pack`` so it is string-typed (``%s`` unpadded).

The parentheses may be omitted (``v.num``). Only a variable (or port) whose
declared type is an enum typedef of the module is recognized; a struct field
or array element of an enum type, or a method chain (``v.first.name``), is
not (it stays an unresolved hierarchical name, which raises).

Before this, every enum method raised ``Unresolved hierarchical function``.
"""

from __future__ import annotations

import copy

from typing import TYPE_CHECKING

from veriforge.model.expressions import (
    BinaryOp,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    StringLiteral,
    TernaryOp,
)
from veriforge.model.variables import Variable

from .strings import PACK

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.sv_types import EnumType

_METHODS = frozenset(("first", "last", "next", "prev", "num", "name"))
_TWO_STATE_BASES = frozenset(("int", "bit", "byte", "shortint", "longint"))


def _width(enum: EnumType) -> int | None:
    """The enum's width when it is a literal range (None: leave it to the
    elaborator)."""
    if enum.width is None:
        return 32 if (enum.base_type or "int") in ("int", "integer") else None
    msb, lsb = enum.width.msb, enum.width.lsb
    if isinstance(msb, Literal) and isinstance(lsb, Literal):
        try:
            return abs(int(msb.value) - int(lsb.value)) + 1
        except (TypeError, ValueError):
            return None
    return None


def _default(enum: EnumType) -> Literal:
    """The type's default initial value (IEEE Table 6-7)."""
    width = _width(enum)
    if (enum.base_type or "int") in _TWO_STATE_BASES:
        return Literal(0, width=width or 32)
    return Literal("x", width=width or 32, base="b", is_x=True)


def _chain(var: Expression, enum: EnumType, pick, default: Expression) -> Expression:
    """``var === m0 ? pick(0) : var === m1 ? pick(1) : ... : default``."""
    result = default
    for i in reversed(range(len(enum.members))):
        cond = BinaryOp("===", var, Identifier(enum.members[i].name))
        result = TernaryOp(cond, pick(i), result)
    return result


def _step(call_args: list[Expression], base: str, method: str) -> int:
    if not call_args:
        return 1
    arg = call_args[0]
    if isinstance(arg, Literal) and not (arg.is_x or arg.is_z):
        try:
            return int(arg.value)
        except (TypeError, ValueError):
            pass
    raise NotImplementedError(f"The enum method {method}() takes only a constant step here ({base}.{method})")


def _lower_call(base: str, method: str, args: list[Expression], enum: EnumType) -> Expression:
    members = enum.members
    var = Identifier(base)
    if method == "first":
        return Identifier(members[0].name)
    if method == "last":
        return Identifier(members[-1].name)
    if method == "num":
        return Literal(len(members), width=32, signed=True)
    if method == "name":
        names = _chain(var, enum, lambda i: StringLiteral(members[i].name), Literal(0, width=8))
        return FunctionCall(PACK, [names], is_system=True)
    k = _step(args, base, method)
    n = len(members)
    sign = 1 if method == "next" else -1
    return _chain(var, enum, lambda i: Identifier(members[(i + sign * k) % n].name), _default(enum))


def _inline_unknown_members(module: Module, enums: dict[str, EnumType]) -> None:
    """Each use of a member whose value has x/z bits (``XX = 'bx``,
    ``XZ = 32'h1x2z3xxz``) as that value, cast to the type's width: the
    engines know a member as an integer, so it read as one (1 and 3;
    ivtest enum_test1)."""
    from veriforge.model.expressions import Literal, WidthCast  # noqa: PLC0415
    from veriforge.model.variables import INTEGER_ATOM_WIDTHS  # noqa: PLC0415

    from .sv_functions import _rewrite, iter_nodes  # noqa: PLC0415

    values: dict[str, Expression] = {}
    for enum in enums.values():
        if enum.width is not None:
            width: Expression = BinaryOp("+", BinaryOp("-", enum.width.msb, enum.width.lsb), Literal(1, width=32))
        else:
            width = Literal(INTEGER_ATOM_WIDTHS.get(enum.base_type or "int", 32), width=32)
        for member in enum.members:
            if member.value is not None and any(
                isinstance(n, Literal) and (n.is_x or n.is_z) for n in iter_nodes(member.value, set())
            ):
                values[member.name] = WidthCast(copy.deepcopy(width), member.value)
    if not values:
        return

    def inline(expr: Expression) -> Expression | None:
        if isinstance(expr, Identifier) and not expr.hierarchy and expr.name in values:
            return copy.deepcopy(values[expr.name])
        return None

    _rewrite(module, inline, set())


# cm:5c81e2
def lower_enum_methods(module: Module) -> Module:
    """Lower *module*'s enum method calls, in place (see the module docstring)."""
    from .sv_functions import _rewrite, iter_nodes  # noqa: PLC0415

    enums = {
        td.name: td.enum_type
        for td in getattr(module, "typedefs", None) or []
        if getattr(td, "enum_type", None) is not None and td.enum_type.members
    }
    if not enums:
        return module
    _inline_unknown_members(module, enums)
    variables: dict[str, EnumType] = {}
    for node in iter_nodes(module, set()):
        type_name = node.type_name if isinstance(node, Variable) else getattr(node, "data_type", None)
        if isinstance(type_name, str) and type_name in enums and enums[type_name].signed and hasattr(node, "signed"):
            # (`enum bit signed [7:0] {rn = -1} v`: `v` printed 255 and
            # `v < 0` was false; only an atom base like `int` was signed.)
            node.signed = True  # type: ignore[attr-defined]
        if isinstance(type_name, str) and type_name in enums and not getattr(node, "dimensions", None):
            variables[node.name] = enums[type_name]  # type: ignore[attr-defined]
    if not variables:
        return module

    def lower(expr: Expression) -> Expression | None:
        if isinstance(expr, FunctionCall) and "." in expr.name and not expr.name.startswith("$"):
            base, method = expr.name.rsplit(".", 1)
            args = list(expr.arguments)
        elif isinstance(expr, Identifier) and expr.hierarchy and len(expr.hierarchy) == 1:
            base, method, args = expr.hierarchy[0], expr.name, []
        else:
            return None
        enum = variables.get(base)
        if enum is None or method not in _METHODS:
            return None
        return _lower_call(base, method, args, enum)

    _rewrite(module, lower, set())
    return module
