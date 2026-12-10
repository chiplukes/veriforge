"""Struct and union members' own types, lowered before any engine sees the
module (`lower_struct_member_types`). The engines read a member as the bits
`StructLayout` gives it (offset and width), unsigned and one-dimensional;
here:

- a read of a signed member (`int n;`, `byte b;`, `logic signed [3:0] s;`,
  a member of a `struct packed signed` type) is ``$signed(v.n)``: it read
  unsigned (`v.n = -3` printed 4294967293, `v.n < 0` was false). Targets
  of assignments, selects, task arguments and event controls stay as they
  are.
- a select of a member with several packed ranges (`logic [1:0][3:0] p;`)
  is a select of its bits: ``v.p[1]`` is ``v.p[4 +: 4]``, ``v.p[1][2]`` is
  ``v.p[6]`` (any range direction; the index may be a variable). The member
  used to keep only its last range, so it was 4 bits wide and ``v.p[1]``
  was bit 1. (Its width: `elaborate._resolved_field_width`.) A range or
  part select of such a member's outer dimensions is rejected.
- a variable or port of a `struct packed signed` type is signed.

A member is found through the struct path of a dotted name (``v.n``,
``v.inner.n``, ``arr[k].n``); a struct field of an instance (``u1.v.n``)
is not, as the child module's own pass handles it before flattening.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    PartSelect,
    RangeSelect,
)
from veriforge.model.instances import Instance
from veriforge.model.ports import PortDirection
from veriforge.model.statements import (
    BlockingAssign,
    EventControl,
    NonblockingAssign,
    ProceduralContinuousAssign,
    SensitivityEdge,
    TaskEnable,
)
from veriforge.model.variables import Variable

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.sv_types import StructField

_SELECTS = (BitSelect, RangeSelect, PartSelect)


def _bare(type_name: object) -> str | None:
    return type_name.rsplit("::", 1)[-1] if isinstance(type_name, str) else None


class _Types:
    def __init__(self, module: Module) -> None:
        from .sv_functions import iter_nodes  # noqa: PLC0415

        self.structs: dict[str, Any] = {}
        for td in getattr(module, "typedefs", None) or []:
            st = getattr(td, "struct_type", None) or getattr(td, "union_type", None)
            if st is not None:
                self.structs[td.name] = st
        self.var_types: dict[str, str] = {}
        if not self.structs:
            return
        for node in iter_nodes(module, set()):
            type_name = node.type_name if isinstance(node, Variable) else getattr(node, "data_type", None)
            bare = _bare(type_name)
            name = getattr(node, "name", None)
            if bare in self.structs and isinstance(name, str):
                self.var_types[name] = bare

    def member(self, ident: Identifier) -> StructField | None:
        """The member *ident* names (``v.n``, ``v.inner.n``, ``arr[k].n``)."""
        if not ident.hierarchy:
            return None
        parts = [*ident.hierarchy, ident.name]
        type_name = self.var_types.get(re.sub(r"\[.*\]$", "", parts[0]))
        field = None
        for part in parts[1:]:
            st = self.structs.get(_bare(type_name) or "")
            if st is None:
                return None
            field = next((f for f in st.fields if f.name == part), None)
            if field is None:
                return None
            type_name = field.data_type
        return field

    def signed(self, field: StructField) -> bool:
        st = self.structs.get(_bare(field.data_type) or "")
        if st is not None:
            return bool(getattr(st, "packed", False) and getattr(st, "signed", False))
        return bool(field.signed)


def _chain(select: BitSelect) -> tuple[Expression, list[Expression]]:
    """``a[i][j]``: (a, [i, j])."""
    indices: list[Expression] = []
    node: Expression = select
    while isinstance(node, BitSelect):
        indices.insert(0, node.index)
        node = node.target
    return node, indices


def _lit(value: int) -> Literal:
    return Literal(value, width=32, signed=True)


def _flatten_select(select: BitSelect, field: StructField, env: dict, unit: int = 1) -> Expression | None:
    """*select* of member *field* with several ranges as a select of its
    bits; *unit*: the width of its element type when that is a typedef
    (``word_t [1:0] f``: ``f[1]`` is a word, not a bit)."""
    from .elaborate import _eval_const_expr  # noqa: PLC0415

    target, indices = _chain(select)
    ranges = [*field.dimensions, *([field.width] if field.width is not None and unit == 1 else [])]
    if len(indices) > len(ranges):
        return None
    bounds: list[tuple[int, int]] = []
    for r in ranges:
        try:
            msb, lsb = int(_eval_const_expr(r.msb, env)), int(_eval_const_expr(r.lsb, env))
        except (ValueError, TypeError) as exc:
            raise NotImplementedError(f"A struct member's packed range is not constant ({field.name})") from exc
        bounds.append((msb, lsb))
    widths = [abs(msb - lsb) + 1 for msb, lsb in bounds]
    offset: Expression | None = None
    for k, index in enumerate(indices):
        msb, lsb = bounds[k]
        position = BinaryOp("-", index, _lit(lsb)) if msb >= lsb else BinaryOp("-", _lit(lsb), index)
        stride = unit
        for w in widths[k + 1 :]:
            stride *= w
        term: Expression = BinaryOp("*", position, _lit(stride)) if stride != 1 else position
        offset = term if offset is None else BinaryOp("+", offset, term)
    assert offset is not None
    if len(indices) == len(ranges) and unit == 1:
        return BitSelect(target, offset, loc=select.loc)
    width = unit
    for w in widths[len(indices) :]:
        width *= w
    return PartSelect(target, offset, _lit(width), "+:", loc=select.loc)


def _index_expression(text: str) -> Expression | None:
    from veriforge.transforms.tree_to_model import _build_expression  # noqa: PLC0415
    from veriforge.verilog_parser import verilog_parser  # noqa: PLC0415

    try:
        return _build_expression(verilog_parser(start="expression").build_tree(text), None)
    except Exception:  # noqa: BLE001  (not an expression)
        return None


def _member_path_select(ident: Identifier, types: _Types, type_widths: dict[str, int], env: dict) -> Expression | None:
    """``v.f[i].g`` -- a member path through a select of a member whose type
    is an array of structs (``word_t [1:0] f``) -- as a select of *v*'s
    bits, ``v[off +: w]``; None for any other name. The engines resolve a
    member path only without such a select, so a write to it was lost
    (ivtest gh161a)."""
    from veriforge.model.sv_types import UnionType  # noqa: PLC0415

    from .elaborate import _eval_const_expr  # noqa: PLC0415
    from .sv_functions import _split_path, bracket_texts  # noqa: PLC0415

    parts = _split_path(".".join([*(ident.hierarchy or ()), ident.name]))
    if len(parts) < 3 or "[" in parts[0] or not any("[" in part for part in parts[1:-1]):
        return None
    type_name = types.var_types.get(parts[0])
    offset: Expression = _lit(0)
    width = 0
    for k, part in enumerate(parts[1:], 1):
        st = types.structs.get(_bare(type_name) or "")
        if st is None:
            return None
        name, bracket, rest = part.partition("[")
        names = [f.name for f in st.fields]
        if name not in names:
            return None
        sizes = [_member_bits(f, types, type_widths, env) for f in st.fields]
        if None in sizes:
            return None
        at = names.index(name)
        field = st.fields[at]
        if not isinstance(st, UnionType):  # (the first member is the most significant)
            offset = BinaryOp("+", offset, _lit(sum(sizes[at + 1 :])))  # type: ignore[arg-type]
        width = sizes[at]  # type: ignore[assignment]
        texts = bracket_texts(bracket + rest)
        if len(texts) > len(field.dimensions) or (k < len(parts) - 1 and len(texts) != len(field.dimensions)):
            return None
        for j, text in enumerate(texts):
            index = _index_expression(text)
            if index is None:
                return None
            try:
                msb, lsb = (
                    int(_eval_const_expr(field.dimensions[j].msb, env)),
                    int(_eval_const_expr(field.dimensions[j].lsb, env)),
                )
            except (ValueError, TypeError):
                return None
            width //= abs(msb - lsb) + 1
            position = BinaryOp("-", index, _lit(lsb)) if msb >= lsb else BinaryOp("-", _lit(lsb), index)
            offset = BinaryOp("+", offset, BinaryOp("*", position, _lit(width)))
        type_name = field.data_type
    return PartSelect(Identifier(parts[0], loc=ident.loc), offset, _lit(width), "+:", loc=ident.loc)


def _member_bits(field: StructField, types: _Types, type_widths: dict[str, int], env: dict) -> int | None:
    """*field*'s width, with its packed ranges (a struct-typed member's
    element width from *type_widths*)."""
    from .elaborate import _eval_const_expr  # noqa: PLC0415

    if field.width is not None and _bare(field.data_type) not in types.structs:
        bits, ranges = 1, [*field.dimensions, field.width]
    else:
        bits, ranges = type_widths.get(_bare(field.data_type) or "", 1), list(field.dimensions)
    try:
        for r in ranges:
            bits *= abs(int(_eval_const_expr(r.msb, env)) - int(_eval_const_expr(r.lsb, env))) + 1
    except (ValueError, TypeError):
        return None
    return bits


def _lvalue_roots(expr: object, out: set[int]) -> None:
    out.add(id(expr))
    if isinstance(expr, _SELECTS):
        _lvalue_roots(expr.target, out)
    elif isinstance(expr, Concatenation):
        for part in expr.parts:
            _lvalue_roots(part, out)


# cm:7a1c5e
def lower_struct_member_types(module: Module) -> Module:
    """Lower signed struct members and members with several packed ranges, in
    place (see the module docstring)."""
    from .elaborate import _build_param_env, _build_type_width_map  # noqa: PLC0415
    from .sv_functions import _replace_statements, _rewrite, iter_nodes  # noqa: PLC0415

    types = _Types(module)
    if not types.var_types:
        return module
    decls: list[Any] = [*module.variables, *module.ports]
    for decl in decls:
        type_name = decl.type_name if isinstance(decl, Variable) else decl.data_type
        st = types.structs.get(_bare(type_name) or "")
        if st is not None and getattr(st, "packed", False) and getattr(st, "signed", False):
            decl.signed = True  # (`struct packed signed`: `w < 0` was false)

    env = _build_param_env(module)
    type_widths = _build_type_width_map(module, env)
    if any(
        isinstance(n, Identifier) and n.hierarchy and "[" in "".join(n.hierarchy[1:]) for n in iter_nodes(module, set())
    ):
        _rewrite(
            module,
            lambda e: _member_path_select(e, types, type_widths, env) if isinstance(e, Identifier) else None,
            set(),
        )
    nodes = list(iter_nodes(module, set()))
    select_targets = {id(n.target) for n in nodes if isinstance(n, BitSelect)}
    replacements: dict[int, object] = {}
    for node in nodes:
        if isinstance(node, BitSelect) and id(node) not in select_targets:
            target, _ = _chain(node)
            field = types.member(target) if isinstance(target, Identifier) else None
            if field is not None and field.dimensions:
                typed = field.width is None or _bare(field.data_type) in types.structs
                unit = type_widths.get(_bare(field.data_type) or "", 1) if typed else 1
                new = _flatten_select(node, field, env, unit)
                if new is not None:
                    replacements[id(node)] = new
        elif isinstance(node, (RangeSelect, PartSelect)) and isinstance(node.target, Identifier):
            field = types.member(node.target)
            if field is not None and field.dimensions:
                raise NotImplementedError(
                    f"A range select of a struct member with several packed dimensions is not supported "
                    f"({'.'.join([*(node.target.hierarchy or []), node.target.name])}, module {module.name!r})"
                )
    if replacements:
        _replace_statements(module, replacements, set())
        nodes = list(iter_nodes(module, set()))

    # Signed members: every read, not a target.
    keep: set[int] = set()
    functions_with_outputs = {
        f.name
        for f in module.functions
        if any(p.direction in (PortDirection.OUTPUT, PortDirection.INOUT) for p in f.ports)
    }
    for node in nodes:
        if isinstance(node, (BlockingAssign, NonblockingAssign, ContinuousAssign, ProceduralContinuousAssign)):
            _lvalue_roots(node.lhs, keep)
        elif isinstance(node, _SELECTS):
            keep.add(id(node.target))
        elif isinstance(node, TaskEnable) or (isinstance(node, FunctionCall) and node.name in functions_with_outputs):
            keep.update(id(a) for a in node.arguments)
        elif isinstance(node, EventControl):
            keep.update(id(e.signal) for e in node.events)
        elif isinstance(node, SensitivityEdge):
            keep.add(id(node.signal))
        elif isinstance(node, Instance):
            keep.update(id(c.expression) for c in node.port_connections if c.expression is not None)

    def signed_read(expr: Expression) -> Expression | None:
        if not isinstance(expr, Identifier) or id(expr) in keep:
            return None
        field = types.member(expr)
        if field is None or not types.signed(field):
            return None
        return FunctionCall("$signed", [expr], is_system=True, loc=expr.loc)

    _rewrite(module, signed_read, set())
    return module
