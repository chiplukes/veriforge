"""SystemVerilog query / bit-vector system functions, lowered before any
engine sees the module (``Simulator.__init__``), so every engine supports
them the same way:

- ``$size``/``$high``/``$low``/``$left``/``$right`` (IEEE 1800 20.7) fold to
  integer literals from the declarations (optional dimension argument; the
  unpacked dimensions come first, then the packed ones).
- ``$countones``/``$onehot``/``$onehot0``/``$isunknown``/``$countbits``
  (20.9) become ordinary expressions with Icarus's x semantics: x/z bits are
  not counted as ones (``x === 1'b1`` per bit), and ``$isunknown`` is
  ``(^e) === 1'bx``. ``$countbits(e, c, ...)`` counts the bits equal (``===``)
  to any of its constant control bits (a ``'z`` control counts z bits only).

Before this, no engine implemented them: reference returned x and compiled
silently 0.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, TypeGuard

from veriforge.model.base import VerilogNode
from veriforge.model.expressions import (
    AssignmentPattern,
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    Range,
    PartSelect,
    Replication,
    RangeSelect,
    StreamingConcatenation,
    TernaryOp,
    UnaryOp,
    WidthCast,
)
from veriforge.model.functions import FunctionDecl, TaskDecl
from veriforge.model.parameters import Parameter
from veriforge.model.ports import Port, PortDirection
from veriforge.model.statements import BlockingAssign, EventTrigger, SystemTaskCall
from veriforge.model.variables import INTEGER_ATOM_WIDTHS
from veriforge.semantics import const_int, expr_signed, expr_width, typedef_signed

if TYPE_CHECKING:
    from veriforge.model.assignments import ContinuousAssign
    from veriforge.model.behavioral import AlwaysBlock, InitialBlock
    from veriforge.model.design import Module
    from veriforge.model.nets import Net
    from veriforge.model.variables import Variable
    from veriforge.model.statements import Statement

_RANGE_QUERIES = {"$size", "$high", "$low", "$left", "$right", "$increment", "$dimensions", "$unpacked_dimensions"}
_BIT_FUNCS = {"$countones", "$onehot", "$onehot0", "$isunknown", "$countbits"}
_SKIP_SLOTS = {"_parse_tree", "attributes", "comments", "loc", "parent", "drivers", "loads"}


def _processes(module: Module) -> list[InitialBlock | AlwaysBlock]:
    """The module's initial and always blocks, in that order."""
    return [*module.initial_blocks, *module.always_blocks]


def expand_pattern_replications(module: Module, *, final: bool) -> Module:  # cm:4c7e19
    """``'{n{a, b}}`` (IEEE 1800-2017 10.9.1) as ``'{a, b, a, b, ...}``, in
    place. Before flattening (*final* False) only a literal n is expanded: a
    parameter may still be overridden by the instance. After (*final*) n is
    evaluated with the module's parameters, and one that is not constant is
    an error."""
    from .elaborate import _build_param_env  # noqa: PLC0415

    patterns = [n for n in iter_nodes(module, set()) if isinstance(n, AssignmentPattern) and n.replication is not None]
    if not patterns:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)} if final else {}
    for pattern in patterns:
        assert pattern.replication is not None
        count = const_int(pattern.replication, env)
        if count is None or count < 0:
            if not final:
                continue
            where = f" at {pattern.loc}" if pattern.loc else ""
            raise NotImplementedError(f"assignment pattern replication count{where} is not a constant")
        items = pattern.positional or []
        pattern.positional = [copy.deepcopy(item) for _ in range(count) for item in items] or None
        pattern.replication = None
    return module


# cm:201aad
def lower_sv_functions(module: Module) -> Module:
    """Rewrite the functions above everywhere in *module*, in place."""
    from .elaborate import _build_param_env  # noqa: PLC0415

    if not _mentions(module):
        return module
    full_env = _build_param_env(module)
    env = {k: v for k, v in full_env.items() if isinstance(v, int)}
    decls = {**_parameter_declarations(module, full_env), **_declarations(module, env)}
    atoms = {*INTEGER_ATOM_WIDTHS, "time"}
    all_decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    scalars = {
        d.name
        for d in all_decls
        if d.width is None
        and not d.dimensions
        and (getattr(getattr(d, "kind", None), "value", None) or getattr(d, "data_type", None)) not in atoms
    }

    def width_of(name: str) -> int:
        d = decls.get(name)
        return d[2] if d is not None else 1

    def lower(expr: Expression) -> Expression | None:
        if not isinstance(expr, FunctionCall):
            return None
        name = expr.name.lower()
        if name == "$dimensions" and expr.arguments and _arg_name(expr.arguments[0]) in scalars:
            return _integer_literal(0)  # (a 1-bit scalar has no dimension, as in Icarus)
        if name in _RANGE_QUERIES:
            return _fold_range_query(name, expr, decls, env)
        if name == "$bits" and len(expr.arguments) == 1:
            # `$bits(type_t)` of a typedef: its width, as a constant on every
            # engine. Reference evaluated the type name as an (unknown)
            # signal and returned 1, so ibex's
            # `cpu_ctrl_sts_part_t'(csr_wdata_int[$bits(cpu_ctrl_sts_part_t)-1:0])`
            # sliced one bit (vm/compiled read the elaboration env).
            arg = expr.arguments[0]
            if isinstance(arg, Identifier) and not arg.hierarchy and arg.name not in decls:
                bits = env.get(f"$bits:{arg.name}", INTEGER_ATOM_WIDTHS.get(arg.name))  # (or `$bits(int)`)
                if isinstance(bits, int):
                    return _integer_literal(bits)
            return None
        if name == "$countbits" and len(expr.arguments) >= 2:
            # (A control that isn't a constant, `$countbits(e, b)`, is compared
            # as it is, its least significant bit: it raised; ivtest sf_countbits.)
            fixed = sorted({c for c in (_control_bit(a, env) for a in expr.arguments[1:]) if c is not None})
            dynamic = [
                a if expr_width(a, width_of, env) == 1 else WidthCast(Literal(1, width=32), a)
                for a in expr.arguments[1:]
                if _control_bit(a, env) is None
            ]
            return _as_int(_count_bits(expr.arguments[0], decls, env, width_of, [*fixed, *dynamic]))
        if name in _BIT_FUNCS and len(expr.arguments) == 1:
            arg = expr.arguments[0]
            if name == "$isunknown":
                return BinaryOp("===", UnaryOp("^", arg), Literal(0, width=1, is_x=True, original_text="1'bx"))
            count = _count_bits(arg, decls, env, width_of, ["1"])
            if name == "$countones":
                return _as_int(count)
            op = "==" if name == "$onehot" else "<="
            return BinaryOp(op, count, Literal(1, width=32, original_text="32'd1"))
        return None

    _rewrite(module, lower, set())
    return module


def lower_struct_param_fields(module: Module) -> Module:
    """Fold every field read of a struct-valued parameter (``Nm.lower_cause``
    of ``localparam c_t Nm = '{irq_int: 1'b1, lower_cause: 5'd31}``) to a
    constant, in place, for every engine.

    The parameter itself evaluates to its packed value, but a parameter is not
    a struct-typed signal, so a field select read x (reference, vm, vm-fast) or
    0 (compiled): ibex's `irq_vec = ExcCauseIrqNm.lower_cause`, found by
    tools/corpus_check.py. The layout comes from the assignment pattern's field
    names, as for the value, or else from the parameter's declared struct type:
    a `parameter cfg_t Cfg = '0` (pulp's axi_lite_xbar) also read its fields as
    x on reference/vm/vm-fast.
    """
    from .elaborate import _build_param_env, _build_struct_env, match_assignment_pattern_layout  # noqa: PLC0415

    def declared_type(param) -> str | None:
        name = param.param_type if isinstance(param.param_type, str) else None
        return name.rsplit("::", 1)[-1] if name else None

    patterned = [
        p for p in module.parameters if isinstance(p.default_value, AssignmentPattern) and p.default_value.named_pairs
    ]
    if not patterned and not any(declared_type(p) for p in module.parameters):
        return module
    type_map, _signal_map = _build_struct_env(module)
    typed = [p for p in module.parameters if p not in patterned and declared_type(p) in type_map]
    if not patterned and not typed:
        return module
    env = _build_param_env(module)
    layouts = {}
    for param in patterned:
        value = env.get(param.name)
        pattern = param.default_value
        assert isinstance(pattern, AssignmentPattern)  # (filtered above)
        layout = match_assignment_pattern_layout(pattern, type_map)
        if isinstance(value, int) and layout is not None:
            layouts[param.name] = (layout, value)
    for param in typed:
        layout = type_map[declared_type(param)]  # type: ignore[index]
        value = env.get(param.name)
        fill = getattr(param.default_value, "original_text", None) if isinstance(param.default_value, Literal) else None
        if fill in ("'0", "'1"):
            value = 0 if fill == "'0" else (1 << layout.total_width) - 1
        if isinstance(value, int):
            layouts[param.name] = (layout, value & ((1 << layout.total_width) - 1))
    if not layouts:
        return module

    def lower(expr: Expression) -> Expression | None:
        if not isinstance(expr, Identifier):
            return None
        parts = [*(expr.hierarchy or ()), expr.name]
        if len(parts) == 1:
            parts = expr.name.split(".")
        for k in range(1, len(parts)):
            hit = layouts.get(".".join(parts[:k]))
            if hit is None:
                continue
            layout, value = hit
            spec = layout.fields.get(".".join(parts[k:]))
            if spec is None:
                return None
            offset, width = spec
            field = (value >> offset) & ((1 << width) - 1)
            return Literal(field, width=width, original_text=f"{width}'d{field}")
        return None

    _rewrite(module, lower, set())
    return module


# cm:a83c5f
def lower_struct_patterns(module: Module) -> Module:
    """Rewrite an assignment pattern assigned to a packed-struct target
    (``s = '{b: 1, default: '1}``, ``m[k] = '{a, b}``, ``n_t s = '{...}``) as a
    concatenation of its fields, each cast to the field's width, in place, for
    every engine; a nested pattern takes the field's own type.

    Each engine picked the struct by the pattern's field names alone, so two
    typedefs sharing field names packed with the wrong layout, and compiled
    packed only the ``default:`` of a mixed pattern (``'{b: 1, default: 0}``,
    which the parser used to keep as a field named "default", so every engine
    raised). A cast inside a pattern (``'{a: 4'(k)}``) also reached the
    engines unlowered. Patterns elsewhere (operands, arguments) keep the
    engines' field-name match.
    """
    from .elaborate import _build_param_env, _build_struct_env  # noqa: PLC0415

    targets = [
        node
        for node in iter_nodes(module, set())
        if isinstance(getattr(node, "rhs", None), AssignmentPattern)
        or isinstance(getattr(node, "initial_value", None), AssignmentPattern)
    ]
    if not targets:
        return module
    _type_map, signal_map = _build_struct_env(module)
    if not signal_map:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls = _declarations(module, env)

    def width_of(name: str) -> int:
        d = decls.get(name)
        return d[2] if d is not None else 1

    def target_type(lhs: Expression) -> str | None:
        if isinstance(lhs, Identifier):
            name = ".".join([*lhs.hierarchy, lhs.name]) if lhs.hierarchy else lhs.name
            d = decls.get(name)
            layout = signal_map.get(name)
            # (A packed array of structs, `n_t [1:0] m`, is not one struct.)
            if layout is not None and d is not None and (d[1] or d[2] != layout.total_width):
                return None
            return name
        if isinstance(lhs, BitSelect) and isinstance(lhs.target, Identifier) and not lhs.target.hierarchy:
            # One element of an array of structs (`m[k] = '{...}`).
            d = decls.get(lhs.target.name)
            layout = signal_map.get(lhs.target.name)
            if layout is not None and d is not None and d[1] + (d[2] != layout.total_width) == 1:
                return lhs.target.name
        return None

    def build(pattern: AssignmentPattern, path: str) -> Expression | None:
        return _pack_struct_pattern(pattern, path, signal_map.get, lambda v, w: _fit_width(v, w, width_of, env))

    for node in targets:
        slot = "rhs" if isinstance(getattr(node, "rhs", None), AssignmentPattern) else "initial_value"
        if slot == "rhs":
            path = target_type(node.lhs)  # type: ignore[attr-defined]
        else:
            path = node.name if not getattr(node, "dimensions", None) else None  # type: ignore[attr-defined]
        if path is None:
            continue
        new = build(getattr(node, slot), path)
        if new is not None:
            setattr(node, slot, new)
    return module


def _fit_width(value: Expression, width: int, width_of, env) -> Expression:
    """*value* at *width* bits: a fill literal (``'0``, ``'1``, ``'x``) sized,
    a value of another width cast, else *value* itself."""
    text = getattr(value, "original_text", None) if isinstance(value, Literal) else None
    if text in ("'0", "'1", "'x", "'X", "'z", "'Z"):
        bit = text[1].lower()
        if bit in "01":
            fill = 0 if bit == "0" else (1 << width) - 1
            return Literal(fill, width=width, original_text=f"{width}'h{fill:x}")
        return Literal(0, width=width, is_x=bit == "x", is_z=bit == "z", original_text=f"{width}'b{bit}")
    try:
        if expr_width(value, width_of, env) == width:
            return value
    except (ValueError, TypeError, KeyError):
        pass
    return WidthCast(Literal(width, width=32, original_text=f"32'd{width}"), value)


def _pack_struct_pattern(pattern: AssignmentPattern, path: str, layout_of, fit) -> Expression | None:
    """*pattern* as a concatenation of the fields of the struct
    ``layout_of(path)``, MSB first, each ``fit(value, width)``; a nested
    pattern or a ``default:`` reaching a nested struct takes
    ``layout_of(f"{path}.{field}")``. None when the pattern does not fit."""
    layout = layout_of(path)
    if layout is None:
        return None
    fields = sorted(layout.fields.items(), key=lambda item: item[1][0], reverse=True)
    if pattern.positional:
        if pattern.named_pairs or len(pattern.positional) != len(fields):
            return None
        values = dict(zip((name for name, _ in fields), pattern.positional, strict=True))
    else:
        values = dict(pattern.named_pairs)
        if not set(values) <= set(layout.fields):
            return None
    parts: list[Expression] = []
    for name, (_offset, width) in fields:
        value = values.get(name, pattern.default_value)
        sub = f"{path}.{name}"
        if value is None:
            parts.append(Literal(0, width=width, original_text=f"{width}'d0"))
        elif isinstance(value, AssignmentPattern):
            nested = _pack_struct_pattern(value, sub, layout_of, fit)
            parts.append(nested if nested is not None else fit(value, width))
        elif name not in values and layout_of(sub) is not None:
            # (`default:` reaches each member of a nested struct.)
            nested = _pack_struct_pattern(AssignmentPattern(default_value=value), sub, layout_of, fit)
            parts.append(nested if nested is not None else fit(value, width))
        else:
            parts.append(fit(value, width))
    return Concatenation(parts=parts)


# cm:9e4b17
def lower_parameter_arrays(module: Module) -> Module:
    """Rewrite each parameter with an unpacked dimension (``parameter t_t
    A [N] = '{e0, e1, ...}``) as a packed parameter of N elements, element
    ``i`` at bits ``(i - low) * W``, and each read of an element (``A[i]``,
    ``A[i][3:0]``, ``A[i].f``) as a select of it, in place, for every engine.

    The parser dropped the dimension, so every engine took the pattern as one
    value and read every element as 0 (ibex_pkg's ``PmpCfgRst`` and
    ``PmpAddrRst``, passed down as ``ibex_cs_registers``' ``PMPRstCfg[i]``).
    The Simulator runs this on every module before flattening, so a whole
    array passed as a parameter override is the packed value and an index
    that is a genvar is renamed like any other. A package's parameter is
    lowered as the module's own copy (the package keeps its dimension).
    """
    from .elaborate import _build_param_env, _build_struct_env  # noqa: PLC0415

    arrays = [prm for prm in module.parameters if len(getattr(prm, "dimensions", None) or ()) == 1]
    if not arrays:
        return module
    raw_env = _build_param_env(module)
    env = {k: v for k, v in raw_env.items() if isinstance(v, int)}
    type_map, _signal_map = _build_struct_env(module)
    field_types = {
        (td.name, fld.name): (fld.data_type or "").rsplit("::", 1)[-1]
        for td in getattr(module, "typedefs", None) or ()
        if getattr(td, "struct_type", None) is not None
        for fld in td.struct_type.fields
    }

    def element_type(prm) -> str | None:
        name = prm.param_type.rsplit("::", 1)[-1] if isinstance(prm.param_type, str) else None
        return name if name in type_map else None

    def element_width(prm) -> int | None:
        if prm.width is not None:
            msb, lsb = const_int(prm.width.msb, env), const_int(prm.width.lsb, env)
            return abs(msb - lsb) + 1 if msb is not None and lsb is not None else None
        kind = prm.param_type.rsplit("::", 1)[-1] if isinstance(prm.param_type, str) else None
        if kind is None or kind in ("bit", "logic", "reg"):
            return 1 if kind else None
        if kind in INTEGER_ATOM_WIDTHS:
            return INTEGER_ATOM_WIDTHS[kind]
        if kind in type_map:
            return type_map[kind].total_width
        width = raw_env.get(f"$bits:{kind}")
        return width if isinstance(width, int) else None

    def layout_path(type_name: str):
        def layout_of(path: str):
            current = type_name
            for part in path.split(".")[1:]:
                current = field_types.get((current, part), "")
            return type_map.get(current)

        return layout_of

    def element_value(item: Expression, prm, width: int) -> Expression:
        type_name = element_type(prm)
        if isinstance(item, AssignmentPattern) and type_name is not None:
            fit = lambda v, w: _fit_width(v, w, lambda _n: 1, env)  # noqa: E731
            packed = _pack_struct_pattern(item, type_name, layout_path(type_name), fit)
            if packed is not None:
                return packed
        return _fit_width(item, width, lambda _n: 1, env)

    # name -> (low index, count, element width, element type, element's declared lsb)
    shapes: dict[str, tuple[int, int, int, str | None, int | None]] = {}
    replaced: dict[int, Parameter] = {}
    for prm in arrays:
        dim = prm.dimensions[0]
        left, right = const_int(dim.msb, env), const_int(dim.lsb, env)
        width = element_width(prm)
        if left is None or right is None or width is None:
            continue
        low, count = min(left, right), abs(left - right) + 1
        step = 1 if left <= right else -1
        value = prm.default_value
        if isinstance(value, AssignmentPattern):
            by_index: dict[int, Expression] = {}
            if value.positional:
                if len(value.positional) != count:
                    continue
                by_index = {left + k * step: item for k, item in enumerate(value.positional)}
            for key, item in value.named_pairs:
                index = int(key) if str(key).lstrip("-").isdigit() else None
                if index is None:
                    break
                by_index[index] = item
            else:
                for index in range(low, low + count):
                    if index not in by_index:
                        if value.default_value is None:
                            break
                        by_index[index] = value.default_value
                else:
                    parts = [element_value(by_index[i], prm, width) for i in range(low + count - 1, low - 1, -1)]
                    value = Concatenation(parts=parts)
            if isinstance(value, AssignmentPattern):
                continue  # (a pattern this does not read: left as it was)
        new = copy.copy(prm)
        new.dimensions = []
        new.width = Range(Literal(count * width - 1, width=32), Literal(0, width=32))
        new.param_type = None
        new.signed = False
        new.default_value = value
        replaced[id(prm)] = new
        elem_lsb: int | None = 0
        if prm.width is not None:
            msb, lsb = const_int(prm.width.msb, env), const_int(prm.width.lsb, env)
            elem_lsb = lsb if msb is not None and lsb is not None and msb >= lsb else None
        shapes[prm.name] = (low, count, width, element_type(prm), elem_lsb)
    if not shapes:
        return module
    module.parameters = [replaced.get(id(prm), prm) for prm in module.parameters]

    def element_select(name: str, index: Expression, offset: int, width: int) -> Expression:
        low, _count, elem_width, _type, _lsb = shapes[name]
        position = const_int(index, env)
        if position is not None:
            lsb = (position - low) * elem_width + offset
            return RangeSelect(Identifier(name), Literal(lsb + width - 1, width=32), Literal(lsb, width=32))
        base: Expression = BinaryOp("*", BinaryOp("-", index, Literal(low, width=32)), Literal(elem_width, width=32))
        if offset:
            base = BinaryOp("+", base, Literal(offset, width=32))
        return PartSelect(Identifier(name), base, Literal(width, width=32), "+:")

    field_layouts = {name: type_map[shape[3]] for name, shape in shapes.items() if shape[3] is not None}
    for name, (_lo, _n, _w, t, _l) in shapes.items():
        if t is not None:
            stack = [(name, t)]
            while stack:
                path, tname = stack.pop()
                for (owner, fld), ftype in field_types.items():
                    if owner == tname and ftype in type_map:
                        field_layouts[f"{path}.{fld}"] = type_map[ftype]
                        stack.append((f"{path}.{fld}", ftype))
    field_lsbs = _struct_field_lsbs(module, env)
    lowered: dict[int, tuple[int, int, int | None]] = {}  # id(select) -> (element offset, width, lsb)

    def lower(expr: Expression) -> Expression | None:
        if (
            isinstance(expr, BitSelect)
            and isinstance(expr.target, Identifier)
            and not expr.target.hierarchy
            and expr.target.name in shapes
        ):
            width, elem_lsb = shapes[expr.target.name][2], shapes[expr.target.name][4]
            new = element_select(expr.target.name, expr.index, 0, width)
            lowered[id(new)] = (0, width, elem_lsb)
            return new
        if isinstance(expr, Identifier) and field_layouts:
            hit = _struct_array_field(expr, field_layouts, field_lsbs)
            if hit is None:
                return None
            element, offset, width, lsb = hit
            if not (isinstance(element, BitSelect) and isinstance(element.target, Identifier)):
                return None
            if element.target.name not in shapes:
                return None
            new = element_select(element.target.name, element.index, offset, width)
            lowered[id(new)] = (offset, width, lsb)
            return new
        if isinstance(expr, (BitSelect, RangeSelect, PartSelect)) and id(expr.target) in lowered:
            target = expr.target
            offset, width, lsb = lowered[id(target)]
            if not isinstance(target, RangeSelect):
                return None  # (a variable index: the select stays a select of a select)
            start = const_int(target.lsb, env)
            if start is None or not isinstance(target.target, Identifier):
                return None
            return _fold_field_select(expr, Identifier(target.target.name), start, width, lsb, env)
        return None

    _rewrite(module, lower, set())
    return module


# cm:6d2e91
def lower_struct_array_fields(module: Module) -> Module:
    """Rewrite a field of an indexed struct array element whose index is an
    expression (``m[k ^ 1].f``, ``m[j].f.g[3:0]``) as a part-select of the
    element, ``m[k ^ 1][hi:lo]``, in place, for every engine.

    The parser keeps such an access as an Identifier whose hierarchy holds
    the index as text (``hierarchy=["m[k[0]]"]``); each engine re-read that
    text as a signal name, which only worked for a plain name in the top
    module: reference read and wrote nothing (silently),
    vm/vm-fast raised, and compiled raised or used the wrong element. In a
    submodule even a plain name failed -- flattening prefixed the array
    (``u.m[j]``) but not the text's ``j``. The Simulator runs this on every
    module before flattening, so the index is an expression that flattening
    and generate elaboration rename like any other. A numeric index goes
    the same way (compiled could not resolve one in a submodule:
    ``i_tb.addr_map[0].idx``, the corpus's pulp xbar test benches). A
    constant select of the field is folded into the part-select.
    """
    from .elaborate import _build_param_env, _build_struct_env  # noqa: PLC0415

    if not any(
        isinstance(n, Identifier) and "[" in n.name + "".join(n.hierarchy or ()) for n in iter_nodes(module, set())
    ):
        return module
    _type_map, layouts = _build_struct_env(module)
    if not layouts:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    field_lsbs = _struct_field_lsbs(module, env)
    # id(select) -> (element, offset, width, lsb, the access as parsed)
    lowered: dict[int, tuple[Expression, int, int, int | None, Identifier]] = {}

    def lower(expr: Expression) -> Expression | None:
        if isinstance(expr, Identifier):
            hit = _struct_array_field(expr, layouts, field_lsbs)
            if hit is None:
                return None
            element, offset, width, lsb = hit
            new = RangeSelect(element, Literal(offset + width - 1, width=32), Literal(offset, width=32))
            lowered[id(new)] = (element, offset, width, lsb, expr)
            return new
        if isinstance(expr, (BitSelect, RangeSelect, PartSelect)) and id(expr.target) in lowered:
            element, offset, width, lsb, original = lowered[id(expr.target)]
            folded = _fold_field_select(expr, element, offset, width, lsb, env)
            if folded is None and isinstance(element, BitSelect) and isinstance(element.index, (Literal, Identifier)):
                # (A dynamic select of a field indexed by a number or a plain
                # name: keep the access as parsed, which the engines resolve
                # in the top module. Lowered, it was a select of a select,
                # which compiled could not write and reference/vm read wrong.)
                expr.target = original
            return folded
        return None

    _rewrite(module, lower, set())
    return module


def _fold_field_select(expr, element, offset: int, width: int, lsb: int | None, env) -> Expression | None:
    """*expr*, a constant bit, range or part select of a lowered struct
    field, as a range select of the array element; else None."""
    if lsb is None:
        return None
    msb_bit: int | None
    lsb_bit: int | None
    if isinstance(expr, PartSelect):
        base, span = const_int(expr.base, env), const_int(expr.width, env)
        if base is None or span is None or span <= 0:
            return None
        msb_bit, lsb_bit = (base + span - 1, base) if expr.direction == "+:" else (base, base - span + 1)
    elif isinstance(expr, BitSelect):
        msb_bit = lsb_bit = const_int(expr.index, env)
    else:
        msb_bit, lsb_bit = const_int(expr.msb, env), const_int(expr.lsb, env)
    if msb_bit is None or lsb_bit is None:
        return None
    hi, lo = msb_bit - lsb, lsb_bit - lsb
    if not 0 <= lo <= hi < width:
        return None  # (out of range or descending: the engines' select rules)
    return RangeSelect(element, Literal(offset + hi, width=32), Literal(offset + lo, width=32))


def _split_path(path: str) -> list[str]:
    """*path* split at the dots outside brackets."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(path):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "." and depth == 0:
            parts.append(path[start:i])
            start = i + 1
    parts.append(path[start:])
    return parts


def _struct_array_field(expr: Identifier, layouts, field_lsbs) -> tuple[Expression, int, int, int | None] | None:
    """(element select, field offset, width, field's declared lsb) of a
    ``base[index].field...`` access with an expression index, else None."""
    from veriforge.transforms.tree_to_model import _build_expression  # noqa: PLC0415
    from veriforge.verilog_parser import expression_parser  # noqa: PLC0415

    parts = _split_path(".".join([*(expr.hierarchy or ()), expr.name]))
    for k, part in enumerate(parts[:-1]):
        bracket = part.find("[")
        if bracket <= 0 or not part.endswith("]"):
            continue
        index_text = part[bracket + 1 : -1].strip()
        base = ".".join([*parts[:k], part[:bracket]])
        current = base
        offset, width, lsb = 0, 0, None
        for field_name in parts[k + 1 :]:
            layout = layouts.get(current)
            info = layout.fields.get(field_name) if layout is not None else None
            if info is None:
                return None
            field_offset, width = info
            offset += field_offset
            lsb = field_lsbs.get((layout.name, field_name))
            current = f"{current}.{field_name}"
        element: Expression = Identifier(base)
        for text in bracket_texts("[" + index_text + "]"):  # (`m[i][j].f`: each index)
            try:
                index = _build_expression(expression_parser().build_tree(text), None)
            except Exception:  # noqa: BLE001  (not an expression: leave the access as it was)
                return None
            element = BitSelect(element, index)
        return element, offset, width, lsb
    return None


def bracket_texts(text: str) -> list[str]:
    """The contents of each top-level ``[...]`` in *text* (``[i][a[j]]``:
    ``i``, ``a[j]``)."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "[":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                out.append(text[start:i].strip())
    return out


def _struct_field_lsbs(module: Module, env) -> dict[tuple[str, str], int]:
    """(struct typedef, field) -> the field's declared constant lsb, for
    fields declared descending (``logic [7:4] f`` -> 4); the others are left
    out (a select of them is not folded)."""
    out: dict[tuple[str, str], int] = {}
    for td in getattr(module, "typedefs", None) or ():
        st = getattr(td, "struct_type", None)
        if st is None:
            continue
        for fld in st.fields:
            rng = getattr(fld, "width", None)
            if rng is None:
                out[(td.name, fld.name)] = 0
                continue
            msb, lsb = const_int(rng.msb, env), const_int(rng.lsb, env)
            if msb is not None and lsb is not None and msb >= lsb:
                out[(td.name, fld.name)] = lsb
    return out


def lower_named_arguments(module: Module) -> Module:
    """Rewrite every named-argument user-function call (``f(.rs(a), .b(1))``)
    in *module* to positional order, from the function's declared ports, and
    give every function or task call leaving out a port with a default
    (``integer j = a + b``, IEEE 1800-2017 13.5.3) a copy of that default,
    in place -- so no engine sees argument names or missing arguments. (The
    defaults were dropped: such a call read x on every engine, and compiled
    generated a call with too few arguments; ivtest sv_port_default12.) A
    call naming an unknown port, or leaving out one without a default, is
    an error."""
    from veriforge.model.statements import TaskEnable  # noqa: PLC0415

    subprograms: dict[str, FunctionDecl | TaskDecl] = {t.name: t for t in module.tasks}
    subprograms.update({f.name: f for f in module.functions})

    def fill(name: str, ports: list, given: dict[str, Expression]) -> list[Expression]:
        missing = [p.name for p in ports if p.name not in given and p.default_value is None]
        if missing:
            raise ValueError(f"call of {name!r}: no argument for {', '.join(missing)}")
        return [given[p.name] if p.name in given else copy.deepcopy(p.default_value) for p in ports]

    def with_defaults(sub: FunctionDecl | TaskDecl | None, arguments: list[Expression]) -> list[Expression]:
        rest = sub.ports[len(arguments) :] if sub is not None else []
        if not rest or any(p.default_value is None for p in rest):
            return arguments
        return [*arguments, *(copy.deepcopy(p.default_value) for p in rest if p.default_value is not None)]

    # (This module's calls alone: a child's same-named function is its own.)
    for node in list(iter_local_nodes(module)):
        if isinstance(node, TaskEnable):
            node.arguments = with_defaults(subprograms.get(node.task_name), node.arguments)
        if not isinstance(node, FunctionCall) or node.is_system:
            continue
        func = subprograms.get(node.name)
        if not node.arg_names:
            node.arguments = with_defaults(func, node.arguments)
            continue
        if func is None:
            raise ValueError(f"named arguments in a call of unknown function {node.name!r}")
        by_name = dict(zip(node.arg_names, node.arguments, strict=True))
        unknown = sorted(set(by_name) - {p.name for p in func.ports})
        if unknown:
            raise ValueError(f"call of {node.name!r}: no port {', '.join(unknown)}")
        node.arguments = fill(node.name, func.ports, by_name)
        node.arg_names = None
    return module


def lower_event_expressions(module: Module) -> Module:
    """Give each event-control entry on an expression other than a plain
    signal (`@(posedge w[0])`, `@(negedge (a & b))`, `@(m[2] or b)`) a
    generated net, in place: `assign __vf_ev{k} = expr;`, the entry then
    naming the net. 1 bit for an edge (IEEE 1364-2005 9.7.2: an edge is on
    the expression's LSB), the expression's width for a level entry. Every
    engine used to ignore such an entry -- the block never ran.
    """
    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.nets import Net, NetKind  # noqa: PLC0415
    from veriforge.model.statements import SensitivityEdge  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415

    entries = [
        node
        for node in iter_nodes(module, set())
        if isinstance(node, SensitivityEdge)
        and isinstance(node.signal, Expression)
        and not isinstance(node.signal, Identifier)
    ]
    if not entries:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls = _declarations(module, env)

    def width_of(name: str) -> int:
        d = decls.get(name)
        return d[2] if d is not None else 1

    def operand_width(expr: Expression) -> int:
        # (A memory element `m[i]` is a word, not a bit select.)
        base, depth = expr, 0
        while isinstance(base, BitSelect):
            base, depth = base.target, depth + 1
        if isinstance(base, Identifier):
            d = decls.get(base.name)
            if d is not None and d[1] and depth == d[1]:
                return d[2]
        return expr_width(expr, width_of, env)

    for k, entry in enumerate(entries):
        name = f"__vf_ev{k}"
        width = 1 if entry.edge in ("posedge", "negedge") else max(1, operand_width(entry.signal))
        rng = Range(Literal(width - 1, width=32), Literal(0, width=32)) if width > 1 else None
        module.nets.append(Net(name, NetKind.WIRE, width=rng))
        module.continuous_assigns.append(ContinuousAssign(Identifier(name), entry.signal))
        entry.signal = Identifier(name)
    return module


def event_net_expressions(module: Module) -> dict[str, Expression]:
    """The expression of each net `lower_event_expressions` made, by name.
    A wait arming on one compares against the expression's value then, not
    the net's: a process that changes an operand and then waits
    (`j = j + 1; @(m[j])`) ran before the net's assign did, so the net's
    update fired the wait (ivtest automatic_task3)."""
    out: dict[str, Expression] = {}
    for assign in module.continuous_assigns:
        lhs = assign.lhs
        if isinstance(lhs, Identifier) and lhs.name.startswith("__vf_ev"):
            out[lhs.name] = assign.rhs
    return out


def lower_streaming_targets(module: Module) -> Module:
    """Rewrite each assignment to a streaming concatenation (unpacking,
    IEEE 1800-2017 11.4.14.3), in place, as an assignment to the plain
    concatenation of its targets:

    - ``{>>{a, b}} = s``: ``{a, b} = s``.
    - ``{<<n{a, b}} = s``: ``begin tmp = s; {a, b} = {tmp[n-1:0],
      tmp[2n-1:n], ...}; end`` -- *s* cut into n-bit slices from its LSB
      end, in reverse order: the inverse of ``{<<n{...}}`` as an expression,
      which slices from the MSB end. (Nesting that expression instead made
      compiled's generated C exponentially large.) A continuous assign gets
      a temporary net and two assigns.

    A source wider than the targets is consumed from its left (most
    significant) end, ``s >> (W - T)`` (the LRM's ``{>>{a, b, c}} =
    100'b11111`` gives ``c = 1``); a narrower one is an error. (Verilator
    instead streams all of a wider source for ``<<`` and keeps its left end
    -- known_issues.md.) This used to be a parse error.
    """
    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.nets import Net, NetKind  # noqa: PLC0415
    from veriforge.model.statements import NonblockingAssign, SeqBlock, Statement  # noqa: PLC0415
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415

    def is_target(node: object) -> bool:
        return isinstance(node, (BlockingAssign, NonblockingAssign, ContinuousAssign)) and (
            isinstance(node.lhs, StreamingConcatenation)
            or (isinstance(node.lhs, Concatenation) and node.lhs.from_streaming)
        )

    all_targets = [
        node
        for node in iter_nodes(module, set())
        if isinstance(node, (BlockingAssign, NonblockingAssign, ContinuousAssign)) and is_target(node)
    ]
    if not all_targets:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    module_decls = _declarations(module, env)
    # (A task/function body: its own ports, locals and return variable.)
    scoped: dict[int, dict] = {}
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        tf_decls = [*tf.ports, *tf.locals]
        decls = {**module_decls, **_declarations(module, env, tf_decls)}
        if isinstance(tf, FunctionDecl):
            ret = tf.return_range
            msb = const_int(ret.msb, env) if ret is not None else 0
            lsb = const_int(ret.lsb, env) if ret is not None else 0
            decls[tf.name] = ([], 0, abs(msb - lsb) + 1 if msb is not None and lsb is not None else 1)
        for node in iter_nodes(tf.body, set()):
            if is_target(node):
                scoped[id(node)] = decls

    def lit(value: int) -> Literal:
        return Literal(value, width=32, original_text=f"32'd{value}")

    replacements: dict[int, object] = {}
    extra_assigns: list[ContinuousAssign] = []
    for k, node in enumerate(all_targets):
        decls = scoped.get(id(node), module_decls)

        def width_of(name: str, decls: dict = decls) -> int:
            d = decls.get(name)
            return d[2] if d is not None else 1

        def operand_width(expr: Expression, decls: dict = decls, width_of=width_of) -> int:
            # (A memory element `m[i]` is a word, not a bit select.)
            base, depth = expr, 0
            while isinstance(base, BitSelect):
                base, depth = base.target, depth + 1
            if isinstance(base, Identifier):
                d = decls.get(base.name)
                if d is not None and d[1] and depth == d[1]:
                    return d[2]
            return expr_width(expr, width_of, env)

        lhs = node.lhs
        assert isinstance(lhs, (StreamingConcatenation, Concatenation))  # (is_target)  # noqa: S101
        parts = list(lhs.parts)
        t = sum(operand_width(part) for part in parts)
        w = operand_width(node.rhs)
        if w < t:
            raise ValueError(
                f"Streaming concatenation target needs {t} bits but the source has only {w} (IEEE 1800-2017 11.4.14.3)"
            )
        src: Expression = node.rhs if w == t else BinaryOp(">>", node.rhs, lit(w - t))
        target = Concatenation(parts=parts, loc=lhs.loc)
        if not isinstance(lhs, StreamingConcatenation):
            node.lhs, node.rhs = target, src  # (`>>`)
            continue
        n = const_int(lhs.slice_size, env) if lhs.slice_size is not None else 1
        if n is None or n <= 0:
            raise ValueError(f"Streaming concatenation slice size must be a positive constant: {lhs.slice_size!r}")
        if isinstance(src, Identifier) and w == t and not src.hierarchy:
            tmp = src.name
        else:
            tmp = f"__vf_stream{k}"
        slices: list[Expression] = []
        lo = 0
        while lo < t:
            hi = min(lo + n, t) - 1
            slices.append(RangeSelect(Identifier(tmp), lit(hi), lit(lo)))
            lo = hi + 1
        unpacked = Concatenation(parts=slices)
        if tmp == getattr(src, "name", None):
            node.lhs, node.rhs = target, unpacked
            continue
        tmp_range = Range(lit(t - 1), lit(0))
        if isinstance(node, ContinuousAssign):
            module.nets.append(Net(tmp, NetKind.WIRE, width=tmp_range))
            node.lhs, node.rhs = Identifier(tmp), src
            extra_assigns.append(ContinuousAssign(target, unpacked, loc=node.loc))
        else:
            module.variables.append(Variable(tmp, VariableKind.REG, width=tmp_range))
            second: Statement = (
                NonblockingAssign(target, unpacked)
                if isinstance(node, NonblockingAssign)
                else BlockingAssign(target, unpacked)
            )
            replacements[id(node)] = SeqBlock(statements=[BlockingAssign(Identifier(tmp), src), second])
    module.continuous_assigns.extend(extra_assigns)
    if replacements:
        _replace_statements(module, replacements, set())
    return module


def _replace_statements(obj: object, replacements: dict[int, object], seen: set[int]) -> None:
    """In place: replace every node below *obj* whose id is a key of
    *replacements* with its value."""
    if id(obj) in seen:
        return
    seen.add(id(obj))
    slots: list[str] = []
    for klass in type(obj).__mro__:
        slots.extend(s for s in getattr(klass, "__slots__", ()) if s not in _SKIP_SLOTS)
    for slot in slots:
        value = getattr(obj, slot, None)
        if isinstance(value, VerilogNode):
            if id(value) in replacements:
                setattr(obj, slot, replacements[id(value)])
            else:
                _replace_statements(value, replacements, seen)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, VerilogNode):
                    if id(item) in replacements:
                        value[i] = replacements[id(item)]
                    else:
                        _replace_statements(item, replacements, seen)


def _mentions(module: Module) -> bool:
    return any(
        isinstance(call, FunctionCall) and call.name.lower() in _RANGE_QUERIES | _BIT_FUNCS | {"$bits"}
        for call in iter_nodes(module, set())
    )


def iter_nodes(obj: object, seen: set[int], skip: frozenset[str] | set[str] = _SKIP_SLOTS) -> Iterator[object]:
    """Every node below *obj* (``__slots__`` walk, like ``_rewrite``).
    Unlike ``VerilogNode.find`` it skips non-node list items (a hand-built
    model may hold plain strings there). It follows a linked instance to its
    module (``resolved_module``): `iter_local_nodes` does not."""
    if id(obj) in seen:
        return
    seen.add(id(obj))
    yield obj
    for klass in type(obj).__mro__:
        for slot in getattr(klass, "__slots__", ()):
            if slot in skip:
                continue
            value = getattr(obj, slot, None)
            items = value if isinstance(value, list) else [value]
            for item in items:
                if isinstance(item, (VerilogNode, Range)):
                    yield from iter_nodes(item, seen, skip)
                elif isinstance(item, tuple):  # (an assignment pattern's `(field, value)` pairs)
                    for part in item:
                        if isinstance(part, (VerilogNode, Range)):
                            yield from iter_nodes(part, seen, skip)


_LOCAL_SKIP = frozenset({*_SKIP_SLOTS, "resolved_module", "resolved"})


def iter_local_nodes(module: object) -> Iterator[object]:
    """`iter_nodes` within *module* alone: not into the modules its
    instances link to, nor declarations a name resolves to elsewhere (a
    pass rewriting a module by its own time unit or adding to it must not
    reach a child's code)."""
    return iter_nodes(module, set(), _LOCAL_SKIP)


def _rewrite(obj: object, fn, seen: set[int]) -> None:
    """Post-order, in place: replace every expression *e* below *obj* for
    which ``fn(e)`` returns a node."""
    if id(obj) in seen:
        return
    seen.add(id(obj))
    slots: list[str] = []
    for klass in type(obj).__mro__:
        slots.extend(s for s in getattr(klass, "__slots__", ()) if s not in _SKIP_SLOTS)
    for slot in slots:
        value = getattr(obj, slot, None)
        if isinstance(value, (VerilogNode, Range)):
            _rewrite(value, fn, seen)
            if isinstance(value, Expression):
                new = fn(value)
                if new is not None:
                    setattr(obj, slot, new)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, (VerilogNode, Range)):
                    _rewrite(item, fn, seen)
                    if isinstance(item, Expression):
                        new = fn(item)
                        if new is not None:
                            value[i] = new
                elif isinstance(item, tuple) and any(isinstance(x, Expression) for x in item):
                    # (An assignment pattern's `(field, value)` pairs: a cast
                    # or $bits in `'{a: 4'(k)}` was left for the engines,
                    # which raised.)
                    parts = list(item)
                    for j, part in enumerate(parts):
                        if isinstance(part, Expression):
                            _rewrite(part, fn, seen)
                            new = fn(part)
                            if new is not None:
                                parts[j] = new
                    value[i] = tuple(parts)


def _dims(width: Range | None, dimensions: list[Range], packed_count: int) -> list[Range]:
    """Dimensions in SystemVerilog query order: unpacked, then packed."""
    element = width if width is not None else Range(Literal(0, width=32), Literal(0, width=32))
    return [*dimensions[packed_count:], *dimensions[:packed_count], element]


def _declarations(
    module: Module, env: dict[str, int], decls: list | None = None
) -> dict[str, tuple[list[tuple[int, int]], int, int]]:
    """name -> (dims as (left, right) pairs, number of unpacked dims,
    packed width), for *module*'s declarations or *decls*."""
    out: dict[str, tuple[list[tuple[int, int]], int, int]] = {}
    all_decls: list[Port | Net | Variable] = (
        [*module.ports, *module.nets, *module.variables] if decls is None else decls
    )
    for decl in all_decls:
        width = decl.width
        if width is None:
            # (`byte b;`: the atom type's own width -- it read as 1 bit.)
            kind = getattr(getattr(decl, "kind", None), "value", None) or getattr(decl, "data_type", None)
            atom = {**INTEGER_ATOM_WIDTHS, "time": 64}.get(kind or "")
            if atom is not None:
                width = Range(Literal(atom - 1, width=32), Literal(0, width=32))
        packed_count = len(decl.dimensions) if decl.packed_only else decl.packed_dim_count
        dims = _dims(width, list(decl.dimensions), packed_count)
        pairs = []
        for rng in dims:
            left, right = const_int(rng.msb, env), const_int(rng.lsb, env)
            if left is None or right is None:
                break
            pairs.append((left, right))
        else:
            n_unpacked = len(decl.dimensions) - packed_count
            packed = 1
            for left, right in pairs[n_unpacked:]:
                packed *= abs(left - right) + 1
            out.setdefault(decl.name, (pairs, n_unpacked, packed))
    return out


def _parameter_declarations(module: Module, env: dict) -> dict[str, tuple[list[tuple[int, int]], int, int]]:
    """As `_declarations`, for *module*'s (unarrayed) parameters: the declared
    range, or else the value's (an untyped ``localparam p = 16'b...`` is
    ``[15:0]``). (`$left(p)` and the other queries read x on every engine.
    ivtest localparam_query.)"""
    from .elaborate import parameter_signal_width  # noqa: PLC0415

    out: dict[str, tuple[list[tuple[int, int]], int, int]] = {}
    for param in module.parameters:
        if param.dimensions or param.name not in env:
            continue
        left = right = None
        if param.width is not None:
            left, right = const_int(param.width.msb, env), const_int(param.width.lsb, env)
        if left is None or right is None:
            left, right = parameter_signal_width(param, env, env[param.name]) - 1, 0
        out[param.name] = ([(left, right)], 0, abs(left - right) + 1)
    return out


def _arg_name(arg: Expression) -> str | None:
    if isinstance(arg, Identifier):
        return ".".join([*arg.hierarchy, arg.name]) if arg.hierarchy else arg.name
    return None


def _fold_range_query(name: str, call: FunctionCall, decls, env) -> Expression | None:
    if not call.arguments:
        return None
    decl = decls.get(_arg_name(call.arguments[0]) or "")
    if decl is None:
        return None
    pairs = decl[0]
    if name == "$dimensions":  # (packed and unpacked)
        return _integer_literal(len(pairs))
    if name == "$unpacked_dimensions":
        return _integer_literal(decl[1])
    dim = 1
    if len(call.arguments) > 1:
        d = const_int(call.arguments[1], env)
        if d is None:
            return None
        dim = d
    if not 1 <= dim <= len(pairs):
        return None
    left, right = pairs[dim - 1]
    value = {
        "$left": left,
        "$right": right,
        "$high": max(left, right),
        "$low": min(left, right),
        "$size": abs(left - right) + 1,
        "$increment": 1 if left >= right else -1,
    }[name]
    return _integer_literal(value)


def _integer_literal(value: int) -> Literal:
    """A folded `$bits`/`$size`/`$left`/... value: these return `integer`, a
    signed 32-bit type (IEEE 1800 20.6, 20.7), so `$size(m) - 5 < 0` is true for
    a 4-element `m` (it was unsigned on every engine)."""
    return Literal(value, width=32, signed=True, original_text=str(value))


def _as_int(count: Expression) -> Expression:
    """`$countones`/`$countbits` return `int`, signed 32-bit (IEEE 1800 20.9)."""
    return FunctionCall("$signed", [count])


_CONTROL_LITERALS = {
    "0": lambda: Literal(0, width=1, original_text="1'b0"),
    "1": lambda: Literal(1, width=1, original_text="1'b1"),
    "x": lambda: Literal(0, width=1, is_x=True, original_text="1'bx"),
    "z": lambda: Literal(0, width=1, is_z=True, original_text="1'bz"),
}


def _control_bit(arg: Expression, env) -> str | None:
    """A ``$countbits`` control argument's bit: "0", "1", "x" or "z", or
    None if it isn't a constant. Its least significant bit counts (IEEE 1800
    20.9)."""
    if isinstance(arg, Literal):
        text = (arg.original_text or "").strip().lower().replace("_", "").replace("?", "z")
        if text in ("'0", "'1", "'x", "'z"):
            return text[1]
        if text:
            from veriforge.sim.value import Value  # noqa: PLC0415

            try:
                lit = Value.from_verilog(text)
            except ValueError:
                lit = None
            if lit is not None:
                return ("z" if lit.val & 1 else "x") if lit.mask & 1 else str(lit.val & 1)
        if arg.is_x or arg.is_z:
            return "z" if arg.is_z else "x"
    value = const_int(arg, env)
    return None if value is None else str(value & 1)


def _count_bits(arg: Expression, decls, env, width_of, controls: list[str | Expression]) -> Expression:
    """``32'd0 + (bit === c0 || bit === c1 ...) + ...`` over every bit of
    *arg*; each control a constant bit ("0", "1", "x", "z") or a 1-bit
    expression."""
    bits: list[Expression] = []
    name = _arg_name(arg)
    decl = decls.get(name or "")
    if name is not None and decl is not None and decl[1] == 0 and len(decl[0]) == 1:
        # A plain vector: select each bit in its own declared coordinates.
        left, right = decl[0][0]
        bits = [BitSelect(arg, Literal(i, width=32)) for i in range(min(left, right), max(left, right) + 1)]
    elif (
        isinstance(arg, BitSelect)
        and (target := decls.get(_arg_name(arg.target) or "")) is not None
        and target[1] == 1
        and len(target[0]) == 2
    ):
        # One element of a 1-D memory with a plain packed element.
        left, right = target[0][1]
        bits = [BitSelect(arg, Literal(i, width=32)) for i in range(min(left, right), max(left, right) + 1)]
    else:
        # Any other expression: bit i is (arg >> i) & 1 (so a z bit there
        # reads x: `&` makes it x).
        w = expr_width(arg, width_of, env)
        bits = [BinaryOp("&", BinaryOp(">>", arg, Literal(i, width=32)), Literal(1, width=1)) for i in range(w)]
    total: Expression = Literal(0, width=32, original_text="32'd0")
    for bit in bits:
        match: Expression | None = None
        for control in controls:
            value = _CONTROL_LITERALS[control]() if isinstance(control, str) else copy.deepcopy(control)
            test = BinaryOp("===", bit, value)
            match = test if match is None else BinaryOp("||", match, test)
        assert match is not None  # (at least one control)
        total = BinaryOp("+", total, match)
    return total


def lower_width_casts(module: Module) -> Module:
    """Rewrite every ``N'(e)`` (WidthCast) in *module*'s behavioral code,
    continuous assigns and declaration initializers, in place, as a call
    to a generated function::

        function automatic [signed] [N-1:0] __vf_cast_N_s(input [signed] [N-1:0] v);
            __vf_cast_N_s = v;
        endfunction

    Binding *e* to the N-bit input is an assignment, which is exactly the
    cast's rule (IEEE 1800 6.24.1): *e* evaluated at max(N, its own width),
    then truncated or extended to N with its signedness; and a call is
    self-determined --
    so every engine gets cast semantics from its existing user-function
    support. (Parameter and range expressions keep the WidthCast node,
    which semantics' constant folding understands.)

    Before, the parser dropped the cast and kept only *e*, so its operators
    took the enclosing context: ``y32 = 16'(a16 + b16)`` kept the carry
    and ``y8 = 4'(x)`` didn't truncate.
    """
    from .elaborate import _build_param_env  # noqa: PLC0415

    nodes = list(iter_nodes(module, set()))
    if not any(isinstance(node, WidthCast) or _cast_call_shape(node) for node in nodes):
        return module
    full_env = _build_param_env(module)
    env = {k: v for k, v in full_env.items() if isinstance(v, int)}
    type_bits = {k: v for k, v in full_env.items() if k.startswith("$bits:")}
    all_decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    signed_names = {d.name for d in all_decls if d.signed}
    # Parameters too: `12'(p)` of a signed parameter is signed (it used to
    # be zero-extended into a wider context).
    signed_names |= {p.name for p in module.parameters if getattr(p, "signed", False)}
    made: dict[str, FunctionDecl] = {}
    func_signed = {f.name: bool(f.signed) for f in module.functions}
    typedef_signs = {td.name: typedef_signed(td) for td in getattr(module, "typedefs", ())}

    def make_lower(scope_signed: set[str]) -> Callable[[Expression], Expression | None]:
        def lower(expr: Expression) -> Expression | None:
            if not isinstance(expr, WidthCast):
                return None
            n = const_int(expr.width, env)
            atom = expr.width.name if isinstance(expr.width, Identifier) else ""
            if n is None and atom in {**INTEGER_ATOM_WIDTHS, "time": 64} and f"$bits:{atom}" not in type_bits:
                # `byte'(e)`, `int'(e)`, ...: e at the type's width, then of
                # its signedness (all signed but `time`). The cast was
                # dropped: `byte'(16'h0f0f)` kept 16 bits and `byte'(4'shf)`
                # wasn't sign-extended (ivtest sv_cast_integer).
                n = {**INTEGER_ATOM_WIDTHS, "time": 64}[atom]
                name = f"__vf_cast_{n}_{'u' if atom == 'time' else 's'}"
                if name not in made:
                    made[name] = _cast_function(name, n, atom != "time")
                return FunctionCall(name=name, arguments=[expr.operand], loc=expr.loc)
            if n is None and isinstance(expr.width, Identifier):
                # A type name (`t'(e)`): its width, or e alone (as before
                # `size'(e)` was a cast) when it has none.
                bits = type_bits.get(f"$bits:{expr.width.name}")
                if not isinstance(bits, int) or bits <= 0:
                    return expr.operand
                n = bits
                type_signed = typedef_signs.get(expr.width.name)
                if type_signed is not None:
                    # (a typedef's own signedness: `nib_t'(4'hf)` of a
                    # `logic signed [3:0]` type is -1; it took the operand's)
                    name = f"__vf_cast_{n}_{'s' if type_signed else 'u'}"
                    if name not in made:
                        made[name] = _cast_function(name, n, type_signed)
                    return FunctionCall(name=name, arguments=[expr.operand], loc=expr.loc)
            if n is None or n <= 0:
                return None
            # (A nested cast was already lowered to one of the generated
            # functions -- they count too: `1'(12'(s))` of a signed `s` is
            # signed.)
            signed = expr_signed(
                expr.operand,
                lambda name: name in scope_signed,
                lambda f: bool(made[f].signed) if f in made else func_signed.get(f, False),
            )
            name = f"__vf_cast_{n}_{'s' if signed else 'u'}"
            if name not in made:
                made[name] = _cast_function(name, n, signed)
            return FunctionCall(name=name, arguments=[expr.operand], loc=expr.loc)

        return lower

    lower = make_lower(signed_names)
    seen: set[int] = set()
    for container in (module.always_blocks, module.initial_blocks, module.continuous_assigns):
        for node in container:
            _rewrite(node, lower, seen)
    # Inside a function or task, its own ports and locals are in scope (a
    # signed port `a` made `7'(a)` signed; it used to read as unsigned).
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        local_decls = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        local_names = {d.name for d in local_decls}
        scope = (signed_names - local_names) | {d.name for d in local_decls if d.signed}
        _rewrite(tf, make_lower(scope), seen)
    inits: list[Net | Variable] = [*module.nets, *module.variables]
    for decl in inits:
        init = decl.initial_value
        if init is not None:
            _rewrite(init, lower, seen)
            new = lower(init)
            if new is not None:
                decl.initial_value = new
    # Calls already lowered by an earlier Simulator: the pass rewrites
    # expression nodes in place, and a design's submodule nodes are shared
    # by every flattening of it, so a second Simulator on the same design
    # sees the calls but needs its own declarations.
    for call in nodes:
        shape = _cast_call_shape(call)
        if shape is not None and isinstance(call, FunctionCall) and call.name not in made:
            made[call.name] = _cast_function(call.name, *shape)
    existing = {f.name for f in module.functions}
    module.functions.extend(f for name, f in made.items() if name not in existing)
    return module


# cm:6c1f8e
_FILL_TEXTS = frozenset(("'0", "'1", "'x", "'X", "'z", "'Z"))
_COMPARISONS = frozenset(("==", "!=", "===", "!==", "<", "<=", ">", ">=", "==?", "!=?"))
_DISPLAY_FILL_TASKS = frozenset(("$display", "$write", "$strobe", "$monitor", "$sformatf", "$fdisplay", "$fwrite"))


def _sized_fill(fill: Literal, width: int) -> Literal:
    bit = (fill.original_text or "'0")[1].lower()
    if bit in "01":
        value = 0 if bit == "0" else (1 << width) - 1
        return Literal(value, width=width, base="h", original_text=f"{width}'h{value:x}", loc=fill.loc)
    return Literal(
        0, width=width, base="b", is_x=bit == "x", is_z=bit == "z", original_text=f"{width}'b{bit}", loc=fill.loc
    )


def size_fill_literals(module: Module) -> Module:  # cm:8e4c1b
    """In place: an unbased unsized fill literal (``'0``, ``'1``, ``'x``,
    ``'z``) sized where its 32-bit reading shows (IEEE 1800-2017 5.7.1: it is
    1 bit wide self-determined and fills its context): a comparison operand
    takes the other operand's width, a concatenation part or replicated
    value is 1 bit. `4'hf !== '1` was true and `{4'h0, '1}` 36 bits on every
    engine (ivtest sv-constants). Elsewhere `'1` already fills, read as a
    sign-extended -1."""
    from .elaborate import _build_param_env  # noqa: PLC0415

    def is_fill(e: object) -> TypeGuard[Literal]:
        return isinstance(e, Literal) and e.original_text in _FILL_TEXTS

    nodes = list(iter_nodes(module, set()))
    if not any(is_fill(n) for n in nodes):
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}

    def make_lower(decls: dict) -> Callable[[Expression], Expression | None]:
        def width_of(name: str) -> int:
            d = decls.get(name)
            return d[2] if d is not None else 1

        def lower(expr: Expression) -> Expression | None:
            if isinstance(expr, BinaryOp) and expr.op in _COMPARISONS and is_fill(expr.left) != is_fill(expr.right):
                fill, other = (expr.left, expr.right) if is_fill(expr.left) else (expr.right, expr.left)
                try:
                    width = expr_width(other, width_of, env)
                except (ValueError, TypeError, KeyError):
                    return None
                sized = _sized_fill(fill, max(width, 1))  # type: ignore[arg-type]
                if fill is expr.left:
                    expr.left = sized
                else:
                    expr.right = sized
            elif isinstance(expr, Concatenation):
                expr.parts = [_sized_fill(p, 1) if is_fill(p) else p for p in expr.parts]
            elif isinstance(expr, Replication) and is_fill(expr.value):
                expr.value = _sized_fill(expr.value, 1)
            elif isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
                # (An index is self-determined: `v['1]` is `v[1]`, not out of range.)
                for slot in ("index", "msb", "lsb", "base", "width"):
                    if is_fill(getattr(expr, slot, None)):
                        setattr(expr, slot, _sized_fill(getattr(expr, slot), 1))
            elif isinstance(expr, FunctionCall) and expr.is_system and expr.name.lower() in _DISPLAY_FILL_TASKS:
                expr.arguments = [_sized_fill(a, 1) if is_fill(a) else a for a in expr.arguments]
            return None

        return lower

    module_decls = _declarations(module, env)
    seen: set[int] = set()
    subprograms: list[Any] = [*module.functions, *module.tasks]
    for tf in subprograms:
        local = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        _rewrite(tf, make_lower({**module_decls, **_declarations(module, env, local)}), seen)
    lower = make_lower(module_decls)
    _rewrite(module, lower, seen)
    for holder in [*module.parameters, *module.nets, *module.variables]:  # (a declaration's own expression)
        for slot in ("default_value", "initial_value"):
            value = getattr(holder, slot, None)
            if isinstance(value, Expression):
                for node in value.walk():
                    if isinstance(node, Expression):
                        lower(node)
    for param in module.parameters:  # (`parameter P = '1;` is 1'b1: it has no type to fill)
        if param.param_type is None and param.width is None and is_fill(param.default_value):
            param.default_value = _sized_fill(param.default_value, 1)
            param.signed = False  # (`resolve_parameter_signedness` took `'1`'s internal sign)
    for task in iter_nodes(module, set()):  # (a display task's argument is self-determined: `$display('1)` is 1)
        if isinstance(task, SystemTaskCall) and task.task_name.lower() in _DISPLAY_FILL_TASKS:
            task.arguments = [_sized_fill(a, 1) if is_fill(a) else a for a in task.arguments]
    return module


def lower_wildcard_equality(module: Module) -> Module:
    """Rewrite every ``a ==? b`` / ``a !=? b`` (IEEE 1800-2017 11.4.6: an x
    or z bit of *b* matches anything; otherwise 0 on any mismatch, x on an
    unknown bit of *a*, else 1) in place, for every engine: of two literals,
    as its value; else as a call to a generated function comparing bit by
    bit, at the operands' common width (sign-extended when both are
    signed); ``!=?`` is its ``~``. Before (2026-12-09) neither parsed, and
    ``inside`` compared with ``==`` (``a inside {4'b1??0}`` never matched).
    """
    from veriforge.model.expressions import UnaryOp  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415
    from .value import Value  # noqa: PLC0415

    nodes = list(iter_nodes(module, set()))
    if not any(isinstance(n, BinaryOp) and n.op in ("==?", "!=?") for n in nodes):
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    made: dict[str, FunctionDecl] = {}
    func_signed = {f.name: bool(f.signed) for f in module.functions}

    def literal_bits(expr: Expression) -> Value | None:
        if isinstance(expr, Literal) and expr.original_text and not isinstance(expr.value, float):
            try:
                return Value.from_verilog(expr.original_text)
            except Exception:  # noqa: BLE001  (not a plain literal)
                return None
        return None

    def make_lower(decls: dict) -> Callable[[Expression], Expression | None]:
        def width_of(name: str) -> int:
            d = decls.get(name)
            return d[2] if d is not None else 1

        def signed_of(name: str) -> bool:
            return name in signed_names

        def lower(expr: Expression) -> Expression | None:
            if not isinstance(expr, BinaryOp) or expr.op not in ("==?", "!=?"):
                return None
            a, b = literal_bits(expr.left), literal_bits(expr.right)
            if (
                a is not None
                and b is not None
                and not (getattr(expr.left, "signed", False) and getattr(expr.right, "signed", False))
            ):
                n = max(a.width, b.width)
                care = ~b.mask & ((1 << n) - 1)
                if (a.val ^ b.val) & care & ~a.mask:
                    result = "0"
                elif a.mask & care:
                    result = "x"
                else:
                    result = "1"
                if expr.op == "!=?" and result != "x":
                    result = "1" if result == "0" else "0"
                return Literal(
                    int(result) if result != "x" else "x",
                    width=1,
                    base="b",
                    is_x=result == "x",
                    original_text=f"1'b{result}",
                    loc=expr.loc,
                )
            fn_signed = lambda f: bool(made[f].signed) if f in made else func_signed.get(f, False)  # noqa: E731
            both = expr_signed(expr.left, signed_of, fn_signed) and expr_signed(expr.right, signed_of, fn_signed)
            n = max(1, expr_width(expr.left, width_of, env), expr_width(expr.right, width_of, env))
            name = f"__vf_wildeq_{n}_{'s' if both else 'u'}"
            if name not in made:
                made[name] = _wildcard_function(name, n, both)
            args = [expr.left, expr.right]
            if not both:  # (bound to an unsigned port, a signed operand is zero-extended)
                args = [
                    FunctionCall("$unsigned", [x], is_system=True) if expr_signed(x, signed_of, fn_signed) else x
                    for x in args
                ]
            call = FunctionCall(name=name, arguments=args, loc=expr.loc)
            return call if expr.op == "==?" else UnaryOp("~", call, loc=expr.loc)

        return lower

    all_decls: list[Any] = [*module.ports, *module.nets, *module.variables]
    signed_names = {d.name for d in all_decls if d.signed} | {p.name for p in module.parameters if p.signed}
    module_decls = _declarations(module, env)
    seen: set[int] = set()
    subprograms: list[Any] = [*module.functions, *module.tasks]
    for tf in subprograms:
        local = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        _rewrite(tf, make_lower({**module_decls, **_declarations(module, env, local)}), seen)
    lower = make_lower(module_decls)
    _rewrite(module, lower, seen)
    for holder in [*module.parameters, *module.nets, *module.variables]:  # (a declaration's own expression)
        for slot in ("default_value", "initial_value"):
            value = getattr(holder, slot, None)
            if isinstance(value, Expression) and (new := lower(value)) is not None:
                setattr(holder, slot, new)
    existing = {f.name for f in module.functions}
    module.functions.extend(f for name, f in made.items() if name not in existing)
    return module


def _wildcard_function(name: str, n: int, signed: bool) -> FunctionDecl:  # noqa: FBT001
    """``function automatic logic name(input [signed] [n-1:0] a, b)``: a ==? b, bit by bit."""
    from veriforge.reduce import parse_text  # noqa: PLC0415

    sign = "signed " if signed else ""
    text = f"""module __vf_m;
  function automatic logic {name}(input logic {sign}[{n - 1}:0] a, input logic {sign}[{n - 1}:0] b);
    integer i;
    {name} = 1'b1;
    for (i = 0; i < {n}; i = i + 1)
      if (b[i] !== 1'bx && b[i] !== 1'bz && a[i] !== b[i])
        {name} = (a[i] !== 1'bx && a[i] !== 1'bz) ? 1'b0 : ({name} & 1'bx);
  endfunction
endmodule
"""
    module = parse_text(text).get_module("__vf_m")
    assert module is not None
    return module.functions[0]


_CAST_CALL = re.compile(r"__vf_cast_(\d+)_([su])")


def _cast_call_shape(node: object) -> tuple[int, bool] | None:
    if isinstance(node, FunctionCall) and (m := _CAST_CALL.fullmatch(node.name)):
        return int(m.group(1)), m.group(2) == "s"
    return None


def _cast_function(name: str, n: int, signed: bool) -> FunctionDecl:  # noqa: FBT001
    def rng() -> Range:
        return Range(Literal(n - 1, width=32), Literal(0, width=32))

    return FunctionDecl(
        name,
        return_range=rng(),
        signed=signed,
        is_automatic=True,
        ports=[Port("v", PortDirection.INPUT, width=rng(), signed=signed)],
        body=BlockingAssign(Identifier(name), Identifier("v")),
    )


# (Folded by every engine's own initializer evaluation, or harmless to move.)
_CONSTANT_CALLS = frozenset(("$signed", "$unsigned", "$clog2", "$bits", "$__2state"))


# cm:93f1d6
def rename_local(node: Identifier, renames: dict[str, str]) -> None:
    """Rename *node* if it names one of *renames*' locals, also as the
    head of a member select (`s.h`, `a[1].f`: a struct local's member read
    the undeclared `s`, x on every engine)."""
    if not node.hierarchy:
        if node.name in renames:
            node.name = renames[node.name]
        return
    first = node.hierarchy[0]
    base = first.split("[", 1)[0]
    if base in renames:
        node.hierarchy = [renames[base] + first[len(base) :], *node.hierarchy[1:]]


def lower_dynamic_initializers(module: Module, *, only: set[str] | None = None) -> Module:
    """In place: a module variable whose initializer reads a signal or calls
    a function (``integer j = i + 1;``, ``int n = s.len();``) gets it as an
    assignment in a new first initial block instead, in declaration order.

    The reference scheduler evaluated initializers in order against the
    signals; vm/vm-fast and compiled only fold constants, so `j` read x there
    (Icarus: 6). (A memory's initializer is left alone.) *only*: just these
    variables' (a static local made a module variable after flattening)."""
    from veriforge.model.behavioral import InitialBlock  # noqa: PLC0415
    from veriforge.model.statements import SeqBlock, Statement  # noqa: PLC0415

    decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    signals = {d.name for d in decls}

    def dynamic(expr: Expression) -> bool:
        for node in iter_nodes(expr, set()):
            if isinstance(node, Identifier) and not node.hierarchy and node.name in signals:
                return True
            if isinstance(node, FunctionCall) and node.name.lower() not in _CONSTANT_CALLS:
                return True
        return False

    moved: list[Statement] = []
    for var in module.variables:
        if only is not None and var.name not in only:
            continue
        if var.initial_value is not None and not var.dimensions and dynamic(var.initial_value):
            moved.append(BlockingAssign(Identifier(var.name), var.initial_value, loc=var.loc))
            var.initial_value = None
    if moved:
        module.initial_blocks.insert(0, InitialBlock(SeqBlock(statements=moved)))
    return module


REFERENCE_MARKER = "$__vf_reference"


def reference_subprograms(module: Module) -> set[str]:
    """The user functions and tasks of *module* that call, directly or
    through another, a system function only the reference executor has
    (`executor.VALUE_SYSTEM_FUNCTIONS`: `$sscanf`, file I/O, the string
    functions, ...), or a recursion through a call statement: vm and
    compiled inline a task or a void function called as a statement, so
    `func1` calling `func2` calling `func1` never finished compiling
    (RecursionError; ivtest br_gh418). (Recursion through calls in
    expressions only is compiled's native re-entrant call.)"""
    from veriforge.model.statements import TaskEnable  # noqa: PLC0415

    from .executor import VALUE_SYSTEM_FUNCTIONS  # noqa: PLC0415

    calls: dict[str, set[str]] = {}
    statement_calls: dict[str, set[str]] = {}
    marked: set[str] = set()
    subs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for sub in subs:
        callees: set[str] = set()
        enabled: set[str] = set()
        for node in iter_nodes(sub.body, set()) if sub.body is not None else ():
            if isinstance(node, FunctionCall):
                if node.name.lower() in VALUE_SYSTEM_FUNCTIONS:
                    marked.add(sub.name)
                callees.add(node.name)
            elif isinstance(node, TaskEnable):
                callees.add(node.task_name)
                enabled.add(node.task_name)
        calls[sub.name] = callees
        statement_calls[sub.name] = enabled
    reach = _reachable(calls)
    for caller, enabled in statement_calls.items():
        # (a call statement inside a cycle: its callee leads back to the caller)
        if any(callee == caller or caller in reach.get(callee, ()) for callee in enabled):
            marked.add(caller)
    changed = True
    while changed:
        changed = False
        for name, callees in calls.items():
            if name not in marked and callees & marked:
                marked.add(name)
                changed = True
    return marked


def _reachable(calls: dict[str, set[str]]) -> dict[str, set[str]]:
    """For each subprogram in *calls*, every one it reaches through calls."""
    out: dict[str, set[str]] = {}
    for name, callees in calls.items():
        seen: set[str] = set()
        todo = list(callees)
        while todo:
            callee = todo.pop()
            if callee not in seen and callee in calls:
                seen.add(callee)
                todo.extend(calls[callee])
        out[name] = seen
    return out


# cm:4b0e9c
def mark_reference_processes(module: Module) -> Module:
    """In place: start each process that calls a `reference_subprograms`
    function or task with the no-op system task ``$__vf_reference``, so
    vm/vm-fast and compiled run it on the reference executor (they do for
    any system task they have no code for). Without it they compiled the
    subprogram natively: compiled read the reference-only call as 0, or
    raised for a wide one (a `string` function, sim/strings.py)."""
    from veriforge.model.statements import SeqBlock, TaskEnable  # noqa: PLC0415

    marked = reference_subprograms(module)
    if not marked:
        return module
    for block in _processes(module):
        if block.body is None:
            continue
        if any(
            (isinstance(n, FunctionCall) and n.name in marked) or (isinstance(n, TaskEnable) and n.task_name in marked)
            for n in iter_nodes(block.body, set())
        ):
            block.body = SeqBlock(statements=[SystemTaskCall(REFERENCE_MARKER, []), block.body])
    return module


def materialize_task_locals(module: Module) -> Module:
    """Hoist every task's local variables to module variables named
    ``__task_<task>__<var>``, renaming the references in its body, in place.

    That is a Verilog-2001 static task variable, and lets every engine use
    a task's locals without knowing about them (none did: the parser used
    to drop them). An ``automatic`` task re-entered concurrently from two
    processes would share them -- not supported.
    """
    for task in module.tasks:
        if not task.locals:
            continue
        renames = {var.name: f"__task_{task.name}__{var.name}" for var in task.locals}
        for var in task.locals:
            hoisted = copy.copy(var)
            hoisted.name = renames[var.name]
            # (A per-call initializer is a body statement already, and its
            # local's initial_value None; a static local's is kept, set once.)
            module.variables.append(hoisted)
        statics = {renames[v.name] for v in task.locals if v.initial_value is not None}
        if statics:
            lower_dynamic_initializers(module, only=statics)
        task.locals = []
        if task.body is not None:
            for node in iter_nodes(task.body, set()):
                if isinstance(node, Identifier):
                    rename_local(node, renames)
                elif isinstance(node, EventTrigger) and node.event in renames:
                    # (`-> e` of a task's own event used to trigger nothing.)
                    node.event = renames[node.event]
    _resolve_task_storage_references(module)
    return module


def _resolve_task_storage_references(module: Module) -> None:
    """A hierarchical name of a task's variable or port from outside it
    (``tk.x``, ``gen.foo_task.x``), as its module storage ``__task_<t>__<x>``
    (here or `timed_tasks.inline_timed_tasks`). (It named nothing and read x
    on every engine. ivtest pr1988310.)"""
    storage = {v.name for v in module.variables if v.name.startswith("__task_")}
    if not storage:
        return
    for node in iter_nodes(module, set()):
        if isinstance(node, EventTrigger):  # (`-> tk.e`: its target is a string)
            scope, dot, name = node.event.rpartition(".")
            if dot and f"__task_{scope}__{name}" in storage:
                node.event = f"__task_{scope}__{name}"
            continue
        if not isinstance(node, Identifier):
            continue
        path = ".".join([*node.hierarchy, node.name]) if node.hierarchy else node.name
        scope, dot, name = path.rpartition(".")
        if dot and f"__task_{scope}__{name}" in storage:
            node.name, node.hierarchy = f"__task_{scope}__{name}", None


# SystemVerilog 2-state types (IEEE 1800 6.11): start at 0, and x/z bits
# become 0 when assigned.
_TWO_STATE_KINDS = frozenset({"bit", "byte", "shortint", "int", "longint", "string"})  # (sim/strings.py)
TWO_STATE_CALL = "$__2state"


def output_start(port: Port, width: int) -> Literal:
    """A task output port's value as a call starts: x, or 0 for a 2-state type."""
    if is_two_state(port):
        return Literal(0, width=width)
    return Literal("x", width=width, base="b", is_x=True)


def is_two_state(decl: object) -> bool:
    """Whether a variable/port declaration has a 2-state type."""
    kind = getattr(getattr(decl, "kind", None), "value", None)
    return kind in _TWO_STATE_KINDS or getattr(decl, "data_type", None) in _TWO_STATE_KINDS


# cm:3e9b5d
def lower_automatic_local_defaults(module: Module) -> Module:
    """In place: each automatic task or function sets its automatic locals
    that have no initializer to their default at the top of its body -- x,
    0 for a 2-state one, 0.0 for a real -- as IEEE 1800-2017 6.21 starts
    them on every call. They kept the last call's values (every engine for
    a task; vm, vm-fast and compiled for a function: Icarus prints `k=x`
    again in `repeat (2) t();`). (Not an unpacked array's words or an
    event.)"""
    from veriforge.model.statements import SeqBlock, Statement  # noqa: PLC0415
    from veriforge.model.variables import VariableKind  # noqa: PLC0415

    reals = (VariableKind.REAL, VariableKind.REALTIME)
    subprograms: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for sub in subprograms:
        if not sub.is_automatic or sub.body is None:
            continue
        resets: list[Statement] = []
        for var in sub.locals:
            if var.initial_value is not None or var.dimensions or var.kind == VariableKind.EVENT:
                continue
            if (var.lifetime or "automatic") != "automatic":
                continue
            if var.kind in reals:
                value = Literal(0.0, original_text="0.0")
            elif is_two_state(var):
                value = Literal(0, base="d", original_text="0")
            else:
                value = Literal("x", base="b", is_x=True, original_text="'bx")
            resets.append(BlockingAssign(Identifier(var.name, loc=var.loc), value, loc=var.loc))
        if resets:
            sub.body = SeqBlock(statements=[*resets, sub.body], loc=sub.loc)
    return module


def lower_two_state(module: Module) -> Module:
    """2-state variables, in place: give each one without an initializer a
    0 initializer, and wrap the RHS of every assignment to one in the
    internal ``$__2state(e)`` -- context/width/sign-transparent, it only
    clears x/z bits (every engine implements it next to ``$signed``).

    Before 2026-10-09 no engine modeled 2-state types: `int i;` read x and
    `i = 'x` stored x (Icarus: 0). A 2-state memory's elements start at 0 in
    each engine's own memory setup (`is_two_state`).
    """
    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.statements import NonblockingAssign  # noqa: PLC0415

    two_state_decls: list[Port | Variable | Net] = [*module.ports, *module.variables, *module.nets]
    module_two_state = {d.name for d in two_state_decls if is_two_state(d)}
    subprograms: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    if (
        not module_two_state
        and not any(is_two_state(v) for sub in subprograms for v in [*getattr(sub, "locals", []), *sub.ports])
        and not any(f.return_kind in _TWO_STATE_KINDS for f in module.functions)
    ):
        return module

    for var in module.variables:
        if var.name not in module_two_state or var.dimensions:
            continue
        if var.initial_value is None:
            var.initial_value = Literal(0, base="d", signed=False, original_text="0")
        elif not _is_two_state_call(var.initial_value):
            var.initial_value = FunctionCall(name=TWO_STATE_CALL, arguments=[var.initial_value], is_system=True)

    # (A 2-state output port too: `output int y` read x until written.)
    for port in module.ports:
        if port.name in module_two_state and port.direction != PortDirection.INPUT and port.default_value is None:
            port.default_value = Literal(0, base="d", signed=False, original_text="0")

    def rewrite(root: object, names: set[str]) -> None:
        for node in iter_nodes(root, set()):
            if isinstance(node, (BlockingAssign, NonblockingAssign, ContinuousAssign)):
                base = _lhs_base_name(node.lhs)
                if base in names and not _is_two_state_call(node.rhs):
                    node.rhs = FunctionCall(name=TWO_STATE_CALL, arguments=[node.rhs], is_system=True)

    for block in [*module.always_blocks, *module.initial_blocks, *module.continuous_assigns]:
        rewrite(block, module_two_state)
    from veriforge.model.statements import SeqBlock  # noqa: PLC0415

    for sub in subprograms:
        if sub.body is None:
            continue
        is_function = isinstance(sub, FunctionDecl)
        shadow = {*(p.name for p in sub.ports), *(v.name for v in sub.locals), *([sub.name] if is_function else [])}
        decls: list[Port | Variable] = [*sub.ports, *sub.locals]
        local_two_state = {v.name for v in decls if is_two_state(v)}
        if (
            isinstance(sub, FunctionDecl) and sub.return_kind in _TWO_STATE_KINDS
        ):  # (`function bit [3:0] f`: `f = 'x` returns 0)
            local_two_state.add(sub.name)
        rewrite(sub.body, (module_two_state - shadow) | local_two_state)
        # A 2-state input port reads an argument's x/z bits as 0 (`f(8'bx0z00111)` of `input bit [11:0] v`
        # kept them; ivtest implicit_cast9/10).
        inits: list[Statement] = [
            BlockingAssign(
                Identifier(p.name), FunctionCall(name=TWO_STATE_CALL, arguments=[Identifier(p.name)], is_system=True)
            )
            for p in sub.ports
            if is_two_state(p) and p.direction != PortDirection.OUTPUT and not getattr(p, "dimensions", None)
        ]
        # An automatic function's locals start at their default each call.
        if is_function:
            inits += [
                BlockingAssign(Identifier(v.name), Literal(0, base="d", signed=False, original_text="0"))
                for v in sub.locals
                if v.name in local_two_state and v.initial_value is None and not v.dimensions
            ]
        if inits:
            sub.body = SeqBlock(statements=[*inits, sub.body])
    return module


def _lhs_base_name(lhs: Expression) -> str | None:
    while isinstance(lhs, (BitSelect,)) or type(lhs).__name__ in ("RangeSelect", "PartSelect"):
        lhs = lhs.target  # type: ignore[attr-defined]
    return _arg_name(lhs)


def _is_two_state_call(expr: Expression) -> bool:
    return isinstance(expr, FunctionCall) and expr.name == TWO_STATE_CALL


class _Holder:
    """One expression slot, so ``_rewrite`` can replace an expression root."""

    __slots__ = ("value",)

    def __init__(self, value: Expression) -> None:
        self.value = value


# cm:4d7a19
def lower_function_outputs(module: Module) -> Module:
    """Run every user function with an ``output``/``inout`` port as a task, in
    place, so its outputs are written back on every engine: they were
    dropped (``two(p, q)`` of ``function void two(output int a, b)`` left
    ``p`` and ``q`` unchanged).

    The function's copy as a task, ``<f>__vf_out``, has its ports plus an
    output for the return value (``<f>__vf_ret``, which the body's
    assignments to ``<f>`` now write). A call statement (``f(a, b);``) calls
    it, its return value going to ``<f>__vf_discard``; a call in an
    assignment's right-hand side, an ``if`` condition, a ``case``
    expression or a call's argument runs as a task call just before the
    statement, its value read from a ``<f>__vf_r<k>`` variable. A call in a
    loop condition is left as it was (hoisting would evaluate it once).
    """
    from veriforge.model.functions import unranged_return_width  # noqa: PLC0415
    from veriforge.model.statements import Statement, TaskEnable  # noqa: PLC0415
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    task_names = {t.name for t in module.tasks}
    # (Also a function called as a statement, such as any void function:
    # the engines run only tasks there, and skipped the call silently.)
    called = {n.task_name for n in iter_nodes(module, set()) if isinstance(n, TaskEnable)}
    outs = {
        f.name: f
        for f in module.functions
        if f.name not in task_names
        and (f.name in called or any(p.direction in (PortDirection.OUTPUT, PortDirection.INOUT) for p in f.ports))
    }
    if not outs:
        return module

    def ret_range(func: FunctionDecl) -> Range:
        if func.return_range is not None:
            return func.return_range
        width = unranged_return_width(func.return_kind)
        return Range(Literal(width - 1, width=32), Literal(0, width=32))

    def is_void(func: FunctionDecl) -> bool:
        return (func.return_type or func.return_kind) == "void"

    tasks: dict[str, str] = {}
    counter = [0]
    for func in outs.values():
        tname = f"{func.name}__vf_out"
        ret = f"{func.name}__vf_ret"
        body = copy.deepcopy(func.body)
        if body is not None:
            for node in body.walk():
                if isinstance(node, Identifier) and node.name == func.name and not node.hierarchy:
                    node.name = ret
        ports = [copy.copy(p) for p in func.ports]
        if not is_void(func):
            ports.append(Port(ret, direction=PortDirection.OUTPUT, width=ret_range(func), signed=func.signed))
        module.tasks.append(
            TaskDecl(
                tname,
                is_automatic=func.is_automatic,
                ports=ports,
                local_vars=copy.deepcopy(func.locals),
                body=body,
                loc=func.loc,
            )
        )
        # (`%m` in it names the function, not its task: `top.fnc`, as Icarus.)
        from .display_format import _LOCAL_SUBPROGRAM_NAME_ATTR  # noqa: PLC0415

        module.tasks[-1].attributes[_LOCAL_SUBPROGRAM_NAME_ATTR] = func.attributes.get(
            _LOCAL_SUBPROGRAM_NAME_ATTR, func.name
        )
        tasks[func.name] = tname
        if not is_void(func):
            module.variables.append(
                Variable(f"{func.name}__vf_discard", kind=VariableKind.LOGIC, width=ret_range(func), signed=func.signed)
            )

    def hoist(expr: Expression, before: list[Statement]) -> Expression:
        """*expr* with each call of an output function replaced by a fresh
        variable, its task call appended to *before*."""

        def lower(node: Expression) -> Expression | None:
            if not isinstance(node, FunctionCall) or node.name not in outs:
                return None
            func = outs[node.name]
            if is_void(func):
                raise ValueError(f"void function {func.name!r} called in an expression")
            counter[0] += 1
            tmp = f"{func.name}__vf_r{counter[0]}"
            module.variables.append(Variable(tmp, kind=VariableKind.LOGIC, width=ret_range(func), signed=func.signed))
            before.append(TaskEnable(tasks[func.name], [*node.arguments, Identifier(tmp)], loc=node.loc))
            return Identifier(tmp, loc=node.loc)

        holder = _Holder(expr)
        _rewrite(holder, lower, set())
        return holder.value

    def rewrite_call(stmt: Statement, before: list[Statement]) -> bool:
        if not (isinstance(stmt, TaskEnable) and stmt.task_name in tasks):
            return False
        func = outs[stmt.task_name]
        stmt.arguments = [hoist(a, before) for a in stmt.arguments]
        stmt.task_name = tasks[func.name]
        if not is_void(func):
            stmt.arguments.append(Identifier(f"{func.name}__vf_discard"))
        return True

    _hoist_in_statements(module, hoist, rewrite_call)
    return module


def _hoist_in_statements(
    module: Module,
    hoist: Callable[[Expression, list], Expression],
    rewrite: Callable[[Any, list], bool] | None = None,
) -> None:
    """Run *hoist* on the expressions of every statement in *module*'s
    processes, tasks and functions -- an assignment's right-hand side, an
    ``if`` condition, a ``case`` expression, a task or system task call's
    arguments -- in place; the statements it appends to its *before* list run
    just before that statement (the two become a ``begin``/``end``). Loop
    conditions are left alone (hoisting would evaluate them once). *rewrite*,
    when given, handles a statement itself first (returning True)."""
    from veriforge.model.statements import (  # noqa: PLC0415
        CaseStatement,
        IfStatement,
        NonblockingAssign,
        SeqBlock,
        Statement,
        SystemTaskCall,
        TaskEnable,
    )

    def fix(stmt: Statement | None) -> Statement | None:
        if stmt is None:
            return None
        # Nested statements first.
        for slot in ("body", "then_body", "else_body"):
            if hasattr(stmt, slot) and isinstance(getattr(stmt, slot), Statement):
                setattr(stmt, slot, fix(getattr(stmt, slot)))
        if isinstance(stmt, SeqBlock) or type(stmt).__name__ == "ParBlock":
            stmt.statements = [fix(s) for s in stmt.statements]  # type: ignore[attr-defined]
        if isinstance(stmt, CaseStatement):
            for item in stmt.items:
                item.body = fix(item.body)
        before: list[Statement] = []
        if rewrite is not None and rewrite(stmt, before):
            pass
        elif isinstance(stmt, (BlockingAssign, NonblockingAssign)):
            stmt.rhs = hoist(stmt.rhs, before)
        elif isinstance(stmt, IfStatement):
            stmt.condition = hoist(stmt.condition, before)
        elif isinstance(stmt, CaseStatement):
            stmt.expression = hoist(stmt.expression, before)
        elif isinstance(stmt, (TaskEnable, SystemTaskCall)):
            stmt.arguments = [hoist(a, before) for a in stmt.arguments]
        if not before:
            return stmt
        return SeqBlock(statements=[*before, stmt], loc=stmt.loc)

    for always in module.always_blocks:
        always.body = fix(always.body)  # type: ignore[assignment]
    for initial in module.initial_blocks:
        initial.body = fix(initial.body)  # type: ignore[assignment]
    for task in module.tasks:
        task.body = fix(task.body)
    for function in module.functions:
        function.body = fix(function.body)


# cm:2b6e91
def lower_urandom(module: Module) -> Module:
    """Rewrite ``$urandom`` and ``$urandom_range`` as Icarus computes them, in
    place, onto calls `lower_random` and the reference executor already
    have: ``$urandom`` / ``$urandom(seed)`` is ``$random`` of the same seed
    with bit 31 flipped, and ``$urandom_range(max, min = 0)`` is
    ``$dist_uniform(seed, lo, hi)`` (IEEE 1364-2005 17.9.2), unsigned. Without
    a seed both share ``__vf_urandom_seed``, starting at 0 and apart from
    ``$random``'s. (They read x on every engine, with no error.)
    """
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    names = {"$urandom", "$urandom_range"}
    if not any(isinstance(n, FunctionCall) and n.name.lower() in names for n in module.walk()):
        return module
    seed_name = "__vf_urandom_seed"
    if not any(v.name == seed_name for v in module.variables):
        int32 = Range(Literal(31, width=32), Literal(0, width=32))
        module.variables.append(
            Variable(seed_name, kind=VariableKind.INTEGER, width=int32, signed=True, initial_value=Literal(0, width=32))
        )

    def lower(node: Expression) -> Expression | None:
        if not isinstance(node, FunctionCall) or node.name.lower() not in names:
            return None
        if node.name.lower() == "$urandom":
            seed = node.arguments[0] if node.arguments else Identifier(seed_name)
            flipped = BinaryOp("^", FunctionCall("$random", [seed]), Literal(0x80000000, width=32))
            return FunctionCall("$unsigned", [flipped], is_system=True, loc=node.loc)
        hi = node.arguments[0]
        lo = node.arguments[1] if len(node.arguments) > 1 else Literal(0, width=32)
        a, b = const_int(hi), const_int(lo)
        if a is not None and b is not None:
            if a < b:
                hi, lo = lo, hi
            call: Expression = FunctionCall("$dist_uniform", [Identifier(seed_name), lo, hi], is_system=True)
        else:
            call = TernaryOp(
                BinaryOp("<", copy.deepcopy(hi), copy.deepcopy(lo)),
                FunctionCall(
                    "$dist_uniform", [Identifier(seed_name), copy.deepcopy(hi), copy.deepcopy(lo)], is_system=True
                ),
                FunctionCall("$dist_uniform", [Identifier(seed_name), lo, hi], is_system=True),
            )
        return FunctionCall("$unsigned", [call], is_system=True, loc=node.loc)

    _rewrite(module, lower, set())
    return module


# cm:7f2c64
def lower_random(module: Module) -> Module:
    """Rewrite every ``$random``/``$random(seed)`` in a procedural statement as
    two pure calls the engines share (``semantics.ieee_random``), in place:
    before the statement, ``__vf_random<k> = $__vf_random(seed);`` and, for a
    seed variable, ``seed = $__vf_random_seed(seed);``; the call reads
    ``__vf_random<k>``. Without an argument the seed is ``__vf_random_seed``
    (one per design, starting at 0, as in Icarus), so ``$random(s)`` now
    updates ``s`` and every engine gives Icarus' sequence. An x seed bit
    reads 0 (as in Icarus). Calls are hoisted left to right, the order Icarus
    evaluates a ``$display``'s arguments in.
    """
    from veriforge.model.statements import Statement  # noqa: PLC0415
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    if not any(isinstance(n, FunctionCall) and n.name.lower() == "$random" for n in module.walk()):
        return module
    int32 = Range(Literal(31, width=32), Literal(0, width=32))
    global_seed = "__vf_random_seed"
    if not any(v.name == global_seed for v in module.variables):
        module.variables.append(
            Variable(
                global_seed,
                kind=VariableKind.INTEGER,
                width=int32,
                signed=True,
                initial_value=Literal(0, width=32),
            )
        )
    counter = [sum(1 for v in module.variables if v.name.startswith("__vf_random") and v.name != global_seed)]

    def hoist(expr: Expression, before: list[Statement]) -> Expression:
        def lower(node: Expression) -> Expression | None:
            if not isinstance(node, FunctionCall) or node.name.lower() != "$random":
                return None
            seed = node.arguments[0] if node.arguments else Identifier(global_seed)
            counter[0] += 1
            tmp = f"__vf_random{counter[0]}"
            module.variables.append(Variable(tmp, kind=VariableKind.INTEGER, width=int32, signed=True))
            before.append(
                BlockingAssign(Identifier(tmp), FunctionCall("$__vf_random", [copy.deepcopy(seed)]), loc=node.loc)
            )
            if isinstance(seed, (Identifier, BitSelect, RangeSelect, PartSelect)):
                before.append(
                    BlockingAssign(
                        copy.deepcopy(seed), FunctionCall("$__vf_random_seed", [copy.deepcopy(seed)]), loc=node.loc
                    )
                )
            return Identifier(tmp, loc=node.loc)

        holder = _Holder(expr)
        _rewrite(holder, lower, set())
        return holder.value

    _hoist_in_statements(module, hoist)
    return module


_INTRA_FIFO_DEPTH = 32


# cm:4f8a2d
def lower_intra_assignment_timing(module: Module) -> Module:  # noqa: PLR0915
    """Lower intra-assignment timing controls (IEEE 1364 9.7.7), in place, on
    every engine; the parser used to drop them (the assignment took effect at
    once).

    ``a = #d b;`` becomes ``tmp = b; #d a = tmp;`` (``@(...)`` and ``repeat
    (n) @(...)`` likewise; a count of 0 or less assigns at once). ``a <= #d
    b;`` doesn't block: it puts ``b`` (and any non-constant index of ``a``)
    with its due time into a FIFO of ``_INTRA_FIFO_DEPTH`` entries, and a
    helper process (``initial forever``) takes each out at its time and
    assigns ``a <= value``. An event (``a <= @(posedge clk) b``) is waited for
    by that helper, one entry at a time.
    """
    from veriforge.model.behavioral import InitialBlock  # noqa: PLC0415
    from veriforge.model.expressions import TernaryOp  # noqa: PLC0415
    from veriforge.model.statements import (  # noqa: PLC0415
        DelayControl,
        EventControl,
        ForeverLoop,
        IfStatement,
        NonblockingAssign,
        RepeatLoop,
        SeqBlock,
        WaitStatement,
    )
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415

    if not any(isinstance(n, (BlockingAssign, NonblockingAssign)) and n.intra is not None for n in module.walk()):
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls = _declarations(module, env)
    kinds = {v.name: v.kind for v in module.variables}
    reals = {VariableKind.REAL, VariableKind.REALTIME, getattr(VariableKind, "SHORTREAL", VariableKind.REAL)}

    def width_of(name: str) -> int:
        d = decls.get(name)
        return d[2] if d is not None else 1

    def lhs_width(lhs: Expression) -> int:
        base, depth = lhs, 0
        while isinstance(base, BitSelect):
            base, depth = base.target, depth + 1
        if isinstance(base, Identifier):
            d = decls.get(base.name)
            if d is not None and d[1] and depth == d[1]:
                return d[2]
        return max(1, expr_width(lhs, width_of, env))

    def is_real(lhs: Expression) -> bool:
        """A real variable, or a word of a real array (`rarr[1]`: its value
        was held as integer bits; ivtest real_array_nb)."""
        base, depth = lhs, 0
        while isinstance(base, BitSelect):
            base, depth = base.target, depth + 1
        if not isinstance(base, Identifier) or kinds.get(base.name) not in reals:
            return False
        d = decls.get(base.name)
        return depth == (d[1] if d is not None else 0)

    def lit(value: int) -> Literal:
        return Literal(value, width=32, signed=True)  # (`-3 > 0` must compare signed)

    def rng(width: int) -> Range:
        return Range(lit(width - 1), lit(0))

    def declare(name: str, width: int, *, real: bool = False, depth: int = 0, init: bool = False) -> Identifier:
        module.variables.append(
            Variable(
                name,
                kind=VariableKind.REAL if real else (VariableKind.INTEGER if init else VariableKind.REG),
                width=None if real else rng(width),
                signed=init,
                dimensions=[Range(lit(0), lit(depth - 1))] if depth else None,
                initial_value=lit(0) if init else None,
            )
        )
        return Identifier(name)

    def positive(count: Expression) -> Expression:
        # (`repeat (-3) @(...)`, or an x count, assigns at once; an x count
        # made the condition x: ivtest real_array_nb)
        more = BinaryOp("===", BinaryOp(">", count, lit(0)), Literal(1, width=1))
        return TernaryOp(more, copy.deepcopy(count), lit(0))

    counter = [sum(1 for v in module.variables if v.name.startswith("__vf_intra") and v.name.endswith("_wr"))]
    new_blocks: list[InitialBlock] = []

    def rewrite(stmt: Any) -> Any:  # noqa: PLR0912
        if not isinstance(stmt, (BlockingAssign, NonblockingAssign)) or stmt.intra is None:
            return stmt
        intra, stmt.intra = stmt.intra, None
        counter[0] += 1
        k = counter[0]
        width, real = lhs_width(stmt.lhs), is_real(stmt.lhs)
        event = intra.body if isinstance(intra, RepeatLoop) else intra
        events = event.events if isinstance(event, EventControl) else []
        if isinstance(stmt, BlockingAssign):
            tmp = declare(f"__vf_intra{k}", width, real=real)
            hold = BlockingAssign(copy.deepcopy(tmp), stmt.rhs, loc=stmt.loc)
            cls = BlockingAssign if isinstance(stmt, BlockingAssign) else NonblockingAssign
            write = cls(stmt.lhs, copy.deepcopy(tmp), loc=stmt.loc)
            if isinstance(intra, DelayControl):
                return SeqBlock([hold, DelayControl(intra.delay, write, loc=intra.loc)], loc=stmt.loc)
            if isinstance(intra, RepeatLoop):
                wait = RepeatLoop(positive(intra.count), EventControl(events, None), loc=intra.loc)
                return SeqBlock([hold, wait, write], loc=stmt.loc)
            return SeqBlock([hold, EventControl(events, write, loc=intra.loc)], loc=stmt.loc)

        # Nonblocking: a FIFO and a helper process.
        n = _INTRA_FIFO_DEPTH
        wr = declare(f"__vf_intra{k}_wr", 32, init=True)
        rd = declare(f"__vf_intra{k}_rd", 32, init=True)
        # (A real target's values are reals: `rout <= #1 1.0;` used to wait
        # out the delay as a blocking `#1 rout <= tmp`; ivtest nb_delay.)
        val = declare(f"__vf_intra{k}_val", width, real=real, depth=n)

        def slot(ptr: Identifier) -> Expression:
            return BinaryOp("%", copy.deepcopy(ptr), lit(n))

        def at(mem: Identifier, ptr: Identifier) -> Expression:
            return BitSelect(copy.deepcopy(mem), slot(ptr))

        push: list[Any] = [BlockingAssign(at(val, wr), stmt.rhs, loc=stmt.loc)]
        # (A non-constant index of the target is taken now, as IEEE says.)
        target = copy.deepcopy(stmt.lhs)
        selects = [n_ for n_ in target.walk() if isinstance(n_, (BitSelect, PartSelect))]
        for j, node in enumerate(selects):
            index = node.index if isinstance(node, BitSelect) else node.base
            if const_int(index, env) is not None:
                continue
            idx = declare(f"__vf_intra{k}_i{j}", 32, depth=n)
            push.append(BlockingAssign(at(idx, wr), index))
            if isinstance(node, BitSelect):
                node.index = at(idx, rd)
            else:
                node.base = at(idx, rd)
        pop: list[Any] = [WaitStatement(BinaryOp("!=", copy.deepcopy(rd), copy.deepcopy(wr)), None)]
        if isinstance(intra, DelayControl):
            due = declare(f"__vf_intra{k}_due", 64, depth=n)
            now = FunctionCall("$time", [])
            push.append(BlockingAssign(at(due, wr), BinaryOp("+", now, intra.delay)))
            left = BinaryOp("-", at(due, rd), FunctionCall("$time", []))
            pop.append(IfStatement(BinaryOp(">", at(due, rd), FunctionCall("$time", [])), DelayControl(left, None)))
        elif isinstance(intra, RepeatLoop):
            cnt = declare(f"__vf_intra{k}_n", 32, depth=n)
            push.append(BlockingAssign(at(cnt, wr), positive(intra.count)))
            pop.append(RepeatLoop(at(cnt, rd), EventControl(events, None)))
        else:
            pop.append(EventControl(events, None))
        push.append(BlockingAssign(copy.deepcopy(wr), BinaryOp("+", copy.deepcopy(wr), lit(1))))
        pop.append(NonblockingAssign(target, at(val, rd), loc=stmt.loc))
        pop.append(BlockingAssign(copy.deepcopy(rd), BinaryOp("+", copy.deepcopy(rd), lit(1))))
        new_blocks.append(InitialBlock(ForeverLoop(SeqBlock(pop)), loc=stmt.loc))
        return SeqBlock(push, loc=stmt.loc)

    for proc in _processes(module):
        proc.body = _map_statements(proc.body, rewrite)
    for task in module.tasks:
        task.body = _map_statements(task.body, rewrite)
    module.initial_blocks.extend(new_blocks)
    return module


# cm:7c3d9a
def _real_target(module: Module, lhs: Expression) -> bool:
    """*lhs* is a whole real net, variable or port (`wire real r`)."""
    if not isinstance(lhs, Identifier) or lhs.hierarchy:
        return False
    decls: list[Any] = [*module.nets, *module.variables, *module.ports]
    for decl in decls:
        if decl.name == lhs.name:
            kind = getattr(getattr(decl, "kind", None), "value", None)
            return kind in ("real", "realtime") or getattr(decl, "data_type", None) in ("real", "realtime")
    return False


def lower_assign_delays(module: Module) -> Module:  # noqa: PLR0915
    """Give each delayed continuous assignment (``assign #(r, f, t) y = e;``,
    ``wire #d y = e;``) its inertial delay on every engine (IEEE 1364-2005
    6.1.3), in place; it used to change ``y`` at once.

    ``y = e`` becomes ``assign y = out`` with a copy ``assign rhs = e``, and
    two processes. A scheduler runs once at time 0 and on every change of
    ``rhs``: it takes the value and the delay its transition selects, and
    replaces the pending update, if any (``due``, ``pend``) -- so a pulse
    shorter than the delay never reaches ``y``. A zero delay assigns at
    once. A waiter applies the pending value at ``due``, sleeping at most
    the smallest positive delay at a time: a later change can't fall due
    sooner than that, so it never wakes late, whichever delay a change
    selects.

    The delay: one value for every transition. With more, for a scalar
    (as a gate, 7.14) to 0 is the fall delay, to 1 the rise, to z the
    turn-off (the smaller of rise and fall when two are given) and to x
    the smallest. For a vector: to all-0 is the fall delay, to all-z the
    turn-off, otherwise the rise (6.1.3; Icarus takes the largest per-bit
    delay instead, known_issues.md).
    """
    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.behavioral import InitialBlock  # noqa: PLC0415
    from veriforge.model.expressions import TernaryOp  # noqa: PLC0415
    from veriforge.model.nets import Net, NetKind  # noqa: PLC0415
    from veriforge.model.statements import (  # noqa: PLC0415
        DelayControl,
        EventControl,
        ForeverLoop,
        IfStatement,
        SensitivityEdge,
        SeqBlock,
        WaitStatement,
    )
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415

    delayed = [ca for ca in module.continuous_assigns if ca.delay]
    if not delayed:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    # (A constant zero delay is no delay: `assign #0 y = e;` changes `y` at
    # once, as in Icarus -- not a delta later through the scheduler.)
    for ca in delayed:
        if all(const_int(d, env) == 0 for d in ca.delay or []):
            ca.delay = None
    delayed = [ca for ca in delayed if ca.delay]
    if not delayed:
        return module
    decls = _declarations(module, env)

    def width_of(name: str) -> int:
        d = decls.get(name)
        return d[2] if d is not None else 1

    def lit(value: int, width: int = 32) -> Literal:
        return Literal(value, width=width)

    def rng(width: int) -> Range:
        return Range(lit(width - 1), lit(0))

    def ident(name: str) -> Identifier:
        return Identifier(name)

    def reg(name: str, width: int, init: int | None = None) -> Identifier:
        module.variables.append(
            Variable(name, kind=VariableKind.REG, width=rng(width), initial_value=None if init is None else lit(init))
        )
        return ident(name)

    def smaller(a: Expression, b: Expression) -> Expression:
        return TernaryOp(BinaryOp("<", copy.deepcopy(a), copy.deepcopy(b)), copy.deepcopy(a), copy.deepcopy(b))

    def smallest(values: list[Expression]) -> Expression:
        out = values[0]
        for v in values[1:]:
            out = smaller(out, v)
        return out

    def same(a: Expression, b: Expression) -> Expression:
        return BinaryOp("===", copy.deepcopy(a), b)

    def select(delay: list[Expression], new: Identifier, width: int) -> Expression:
        if len(delay) == 1:
            return copy.deepcopy(delay[0])
        rise, fall = delay[0], delay[1]
        turnoff = delay[2] if len(delay) == 3 else smaller(rise, fall)
        z = Literal("z", width=width, is_z=True, original_text=f"{width}'bz")
        if width > 1:
            return TernaryOp(
                same(new, lit(0, width)),
                copy.deepcopy(fall),
                TernaryOp(same(new, z), copy.deepcopy(turnoff), copy.deepcopy(rise)),
            )
        return TernaryOp(
            same(new, lit(0, 1)),
            copy.deepcopy(fall),
            TernaryOp(
                same(new, lit(1, 1)),
                copy.deepcopy(rise),
                TernaryOp(same(new, z), copy.deepcopy(turnoff), smallest(delay)),
            ),
        )

    used = {v.name for v in module.variables} | {n.name for n in module.nets}
    k = 0
    for ca in delayed:
        while f"__vf_cad{k}_out" in used:
            k += 1
        base = f"__vf_cad{k}"
        k += 1
        width = max(1, expr_width(ca.lhs, width_of, env))
        rhs = Identifier(f"{base}_rhs")
        if _real_target(module, ca.lhs):
            # (`assign #2 r = a * b;` of a real net: real copies, for
            # lower_reals. They were 1 bit, the width of a width-less net.)
            module.nets.append(Net(rhs.name, NetKind.WIRE, data_type="real"))
            module.variables.append(Variable(f"{base}_out", kind=VariableKind.REAL))
            module.variables.append(Variable(f"{base}_new", kind=VariableKind.REAL))
            out, new = ident(f"{base}_out"), ident(f"{base}_new")
        else:
            module.nets.append(Net(rhs.name, NetKind.WIRE, width=rng(width)))
            out = reg(f"{base}_out", width)
            new = reg(f"{base}_new", width)
        due = reg(f"{base}_due", 64)
        step = reg(f"{base}_step", 64)
        dly = reg(f"{base}_d", 64)
        pend = reg(f"{base}_pend", 1, init=0)
        delay = ca.delay or []
        module.continuous_assigns.append(ContinuousAssign(copy.deepcopy(rhs), ca.rhs, loc=ca.loc))
        ca.rhs, ca.delay = copy.deepcopy(out), None
        now = FunctionCall("$time", [])

        def assign(target: Identifier, value: Expression, loc: Any = ca.loc) -> BlockingAssign:
            return BlockingAssign(copy.deepcopy(target), value, loc=loc)

        schedule = SeqBlock(
            [
                assign(new, copy.deepcopy(rhs)),
                assign(dly, select(delay, new, width)),
                IfStatement(
                    BinaryOp(">", copy.deepcopy(dly), lit(0)),
                    SeqBlock([assign(due, BinaryOp("+", now, copy.deepcopy(dly))), assign(pend, lit(1, 1))]),
                    SeqBlock([assign(out, copy.deepcopy(new)), assign(pend, lit(0, 1))]),
                ),
                EventControl([SensitivityEdge("level", copy.deepcopy(rhs))], None),
            ]
        )
        clamps = [
            IfStatement(
                BinaryOp(
                    "&&",
                    BinaryOp(">", copy.deepcopy(d), lit(0)),
                    BinaryOp("<", copy.deepcopy(d), copy.deepcopy(step)),
                ),
                assign(step, copy.deepcopy(d)),
            )
            for d in delay
        ]
        wait = SeqBlock(
            [
                WaitStatement(copy.deepcopy(pend), None),
                IfStatement(
                    BinaryOp("<=", copy.deepcopy(due), FunctionCall("$time", [])),
                    SeqBlock([assign(out, copy.deepcopy(new)), assign(pend, lit(0, 1))]),
                    SeqBlock(
                        [
                            assign(step, BinaryOp("-", copy.deepcopy(due), FunctionCall("$time", []))),
                            *clamps,
                            DelayControl(copy.deepcopy(step), None),
                        ]
                    ),
                ),
            ]
        )
        module.initial_blocks.append(InitialBlock(ForeverLoop(schedule), loc=ca.loc))
        module.initial_blocks.append(InitialBlock(ForeverLoop(wait), loc=ca.loc))
    return module


def _map_statements(stmt: Any, fn: Callable[[Any], Any]) -> Any:
    """Rebuild a statement tree bottom-up: each statement is replaced by
    ``fn(statement)`` after its children are."""
    if stmt is None:
        return None
    name = type(stmt).__name__
    if name in ("SeqBlock", "ParBlock"):
        stmt.statements = [_map_statements(s, fn) for s in stmt.statements]
    elif name == "IfStatement":
        stmt.then_body = _map_statements(stmt.then_body, fn)
        stmt.else_body = _map_statements(stmt.else_body, fn)
    elif name == "CaseStatement":
        for item in stmt.items:
            item.body = _map_statements(item.body, fn)
    elif name in ("ForLoop", "WhileLoop", "ForeverLoop", "RepeatLoop", "WaitStatement", "DelayControl", "EventControl"):
        stmt.body = _map_statements(stmt.body, fn)
    return fn(stmt)


# cm:1e7b4f
def lower_procedural_assign(module: Module) -> Module:  # noqa: PLR0915
    """Give procedural ``assign``/``deassign`` and ``force``/``release``
    their continuous meaning on every engine (IEEE 1364 9.3), in place.

    They used to run once as a blocking assignment, and ``deassign``/
    ``release`` wrote ``lhs = ?`` (x). For a variable ``q``: the statements
    set ``__vf_force_q``/``__vf_assign_q`` to the active statement's number
    (0: none); a generated ``always @*`` re-applies its expression (force
    over assign) whenever an input or ``q`` itself changes; and every other
    procedural write of ``q`` is skipped while either is active. ``deassign``/``release`` keep
    the value until the next write. A net ``n`` that a ``force``/``release``
    (or ``$deposit``: kind ``deposit``) names is forced after its drivers
    resolve (``force_chain``): its drivers and pulls move to
    ``__vf_unforced_n`` (so a pull and tri-state drivers still resolve), then
    ``__vf_forcebase_n`` and one ``__vf_forcelayer_n_i`` per forced select
    (the selects of one net combine), then ``__vf_deposited_n`` (a deposit
    holds until the drivers' value changes), and ``n`` is the whole-net force
    over that. Each is a continuous assignment a read sees at once
    (`IMMEDIATE_ATTR`, as Icarus), and a ``release`` of the whole net also
    ends its forced selects. A deposit to any other target is a one-time
    assignment. For a variable a continuous assignment drives, ``force``
    overrides it through ``__vf_forceval_q`` and ``release`` restores the
    driver; so for an element of a net array with its own
    ``assign a[1] = e;`` (the holder is written before the selector, so the
    driver never reads a stale holder). A constant bit, range or part select
    of a variable (``assign q[0] = 1;``, ``force q[3:2] = e;``) is a target
    of its own: other writes of ``q`` still happen, and each is followed by
    re-applying its active selects, so the selected bits keep the assigned
    value at once (they used to take the one-time assignment, which the
    next write of ``q`` overwrote); a ``deassign``/``release`` of ``q`` or
    of a select also ends each select it overlaps. A net nothing drives (no
    continuous assignment, no instance connection) is forced like a driven
    one, its unforced value z. Other targets (a concatenation, a select of a
    net other than a driven array element) keep the old one-time assignment.
    """
    from veriforge.model.behavioral import AlwaysBlock, SensitivityType  # noqa: PLC0415
    from veriforge.model.expressions import TernaryOp  # noqa: PLC0415
    from veriforge.model.statements import (  # noqa: PLC0415
        CaseItem,
        CaseStatement,
        EventControl,
        IfStatement,
        SensitivityEdge,
        NonblockingAssign,
        ProceduralContinuousAssign,
        SeqBlock,
        Statement,
    )
    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.nets import Net, NetKind  # noqa: PLC0415
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    from .net_drivers import IMMEDIATE_ATTR, pull_value  # noqa: PLC0415

    statements = [n for n in module.walk() if isinstance(n, ProceduralContinuousAssign)]
    if not statements:
        return module
    # (A `pullup`'s `assign n = __vf_pull1;` isn't a driver: rewritten for a
    # force, it reached the engines as an undeclared name; ivtest pr1598445.)
    drivers = [a for a in module.continuous_assigns if pull_value(a) is None]
    driven = {a.lhs.name for a in drivers if isinstance(a.lhs, Identifier) and not a.lhs.hierarchy}
    # (A net driven through constant selects -- `assign v[3:2] = a;`, a gate
    # array's `v[0] = b[0]` -- is driven too: `force v` then `release v`
    # left the forced value; ivtest force1.)
    unpacked = {n.name for n in module.nets if len(n.dimensions) > n.packed_dim_count}
    select_drivers: dict[str, list[ContinuousAssign]] = {}
    select_env = _build_param_env_ints(module) if drivers else {}
    for assign in drivers:
        base = getattr(assign.lhs, "target", None)
        if (
            isinstance(assign.lhs, (BitSelect, RangeSelect, PartSelect))
            and isinstance(base, Identifier)
            and not base.hierarchy
            and base.name not in unpacked
            and all(const_int(i, select_env) is not None for i in _select_indices(assign.lhs))
        ):
            select_drivers.setdefault(base.name, []).append(assign)
    driven |= select_drivers.keys()
    variables: dict[str, object] = {v.name: v for v in module.variables}
    # (`logic q;` with no continuous driver is a variable, even as an output
    # port's type: sv-tests 10.6.1 fell back to the one-time assignment.)
    variables.update({n.name: n for n in module.nets if n.kind is NetKind.LOGIC and n.name not in driven})
    nets: dict[str, Any] = {n.name: n for n in module.nets if n.name not in variables}
    # (A variable with a continuous driver -- `byte b; assign b = a;` -- is
    # forced like a net: its driver selects the forced value, so `release`
    # gives the driver's value back at once and the driver never shows
    # through a force. As a variable, it kept the forced value until the
    # driver's inputs changed, and compiled showed the driver's value between
    # the driver's write and the re-applying block's.)
    for driven_variable in driven & variables.keys():
        nets[driven_variable] = variables.pop(driven_variable)
    # A forced net (not an array, not a variable a continuous assignment
    # drives): its drivers and pulls drive `__vf_unforced_n` instead, which
    # resolves as the net did, and `n` takes it or the forced value
    # (`force_chain` below). Forcing each driver instead lost a pull and a
    # tri-state driver's z (ivtest pr1598445), and forced selects didn't
    # combine (pr1832097a).
    lhs_names = {
        node.name
        for a in module.continuous_assigns
        for node in a.lhs.walk()
        if isinstance(node, Identifier) and not node.hierarchy
    }
    # (A net nothing drives -- no continuous assignment, no gate or instance
    # connection -- is forced the same way: its unforced value is z, and a
    # force follows its expression; it was a one-time assignment: ivtest
    # pr245's `force iodata = i;` then `i = i + 1`.)
    connected = {
        node.name
        for inst in module.instances
        for node in inst.walk()
        if isinstance(node, Identifier) and not node.hierarchy
    }
    retargetable = {
        name
        for name, net in nets.items()
        if isinstance(net, Net) and not net.dimensions and (name in lhs_names or name not in connected)
    }
    forced_nets: dict[str, list[str]] = {}  # net -> its keys (whole, selects, a deposit)
    forced_selects: dict[str, tuple[int, int, int]] = {}  # select key -> (net width, low position, width)
    int32 = Range(Literal(31, width=32), Literal(0, width=32))

    from veriforge.codegen.verilog_emitter import emit_expression  # noqa: PLC0415

    params = {prm.name for prm in module.parameters}
    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    net_selects: dict[str, tuple[str, int, int, int]] = {}  # key -> (net, net width, low position, width)
    # (A constant element of a net array with a driver of its own, `assign
    # a[1] = 0;`: forced like a net, through that driver. It took the
    # one-time assignment -- kept after `release` on reference and vm, never
    # seen on compiled; ivtest array_lval_select4a.)
    element_drivers: dict[str, list[ContinuousAssign]] = {}
    for assign in drivers:
        lhs = assign.lhs
        if isinstance(lhs, BitSelect) and isinstance(lhs.target, Identifier) and not lhs.target.hierarchy:
            array = next((n for n in module.nets if n.name == lhs.target.name and n.dimensions), None)
            if array is not None and const_int(lhs.index, env) is not None:
                element_drivers.setdefault(f"{array.name}#{emit_expression(lhs)}", []).append(assign)
    net_elements: dict[str, Any] = {}  # key -> its array net
    parts: dict[str, list[str]] = {}  # variable -> its select targets' keys
    templates: dict[str, Expression] = {}  # select key -> its target
    owners: dict[str, str] = {}  # select key -> its variable

    def constant_select(lhs: Expression) -> str | None:
        """The selected name when *lhs* is a constant select of a plain identifier."""
        indices = {
            BitSelect: lambda e: [e.index],
            RangeSelect: lambda e: [e.msb, e.lsb],
            PartSelect: lambda e: [e.base, e.width],
        }.get(type(lhs))
        selected = getattr(lhs, "target", None)
        if indices is None or not isinstance(selected, Identifier) or selected.hierarchy:
            return None
        if all(not isinstance(n, Identifier) or n.name in params for i in indices(lhs) for n in iter_nodes(i, set())):
            return selected.name
        return None

    def target(stmt: ProceduralContinuousAssign) -> str | None:
        lhs = stmt.lhs
        selected = constant_select(lhs)
        whole = lhs.name if isinstance(lhs, Identifier) and not lhs.hierarchy else None
        if stmt.kind in ("force", "release", "deposit") and (selected or whole) in retargetable:
            base = selected or whole
            assert base is not None
            if stmt.kind == "deposit":
                if whole is None:
                    return None
                key = f"{base}#deposit"
            elif whole is not None:
                key = base
            else:
                key = f"{base}#{emit_expression(lhs)}"
                if key not in forced_selects:
                    found = _select_span(lhs, _declared_range(nets[base]), env)
                    if found is None:
                        return None
                    forced_selects[key] = found
            keys = forced_nets.setdefault(base, [])
            if key not in keys:
                keys.append(key)
            return key
        if stmt.kind == "deposit":
            return None
        if selected is not None and selected in variables:
            key = f"{selected}#{emit_expression(lhs)}"
            if key not in templates:
                templates[key] = copy.deepcopy(lhs)
                owners[key] = selected
                parts.setdefault(selected, []).append(key)
            return key
        if selected is not None and stmt.kind in ("force", "release") and isinstance(lhs, BitSelect):
            key = f"{selected}#{emit_expression(lhs)}"
            if key in element_drivers:
                net_elements[key] = nets[selected]
                return key
        if selected is not None and selected in nets and selected in driven and stmt.kind in ("force", "release"):
            key = f"{selected}#{emit_expression(lhs)}"
            if key not in net_selects:
                span = _select_span(lhs, _declared_range(nets[selected]), env)
                if span is None:
                    return None
                net_selects[key] = (selected, *span)
            return key
        if not isinstance(lhs, Identifier) or lhs.hierarchy:
            return None
        if lhs.name in variables or (lhs.name in nets and lhs.name in driven and stmt.kind in ("force", "release")):
            return lhs.name
        return None

    # Per target: the numbered expressions of its assign and force statements.
    exprs: dict[str, dict[str, list[Expression]]] = {}
    for stmt in statements:
        name = target(stmt)
        if name is not None and stmt.rhs is not None:
            kind = "force" if stmt.kind == "deposit" else stmt.kind  # (a deposit: a force a driver ends)
            exprs.setdefault(name, {"assign": [], "force": []})[kind].append(stmt.rhs)
        elif name is not None:
            exprs.setdefault(name, {"assign": [], "force": []})

    def safe(name: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "_", name)

    sel: dict[tuple[str, str], str] = {}
    for name, kinds in exprs.items():
        for kind in ("force", "assign"):
            if kinds[kind] or kind == "force":
                sel[name, kind] = f"__vf_{kind}_{safe(name)}"
                module.variables.append(
                    Variable(
                        sel[name, kind],
                        kind=VariableKind.INTEGER,
                        width=int32,
                        signed=True,
                        initial_value=Literal(0, width=32),
                    )
                )

    def eq(name: str, value: int, op: str = "==") -> Expression:
        return BinaryOp(op, Identifier(name), Literal(value, width=32))

    def free(name: str) -> Expression:
        cond = eq(sel[name, "force"], 0)
        if (name, "assign") in sel:
            cond = BinaryOp("&&", cond, eq(sel[name, "assign"], 0))
        return cond

    def reapply(var: str) -> list[Any]:
        """Write each active select of *var* again (force over assign)."""
        out: list[Any] = []
        for key in parts[var]:
            kinds = exprs[key]

            def cases(kind: str, key: str = key, kinds: dict = kinds) -> Any:
                items = [
                    CaseItem([Literal(k, width=32)], BlockingAssign(copy.deepcopy(templates[key]), copy.deepcopy(e)))
                    for k, e in enumerate(kinds[kind], 1)
                ]
                return CaseStatement("case", Identifier(sel[key, kind]), items)

            body: Any = cases("assign") if kinds["assign"] else None
            if kinds["force"]:
                body = IfStatement(eq(sel[key, "force"], 0, "!="), cases("force"), body)
            if body is not None:
                out.append(body)
        return out

    def span(key: str) -> tuple[int, int] | None:
        found = _select_span(templates[key], getattr(variables[owners[key]], "width", None), env)
        return None if found is None else (found[1], found[2])

    def overlapping(name: str) -> list[str]:
        """The other select targets of *name*'s variable whose bits overlap it."""
        var = owners.get(name, name)
        if var not in parts:
            return []
        if name not in templates:
            return list(parts[var])  # (the whole variable)
        mine = span(name)
        out = []
        for key in parts[var]:
            other = span(key) if key != name else None
            if key != name and (
                mine is None or other is None or (mine[0] < other[0] + other[1] and other[0] < mine[0] + mine[1])
            ):
                out.append(key)
        return out

    numbered: dict[int, int] = {}
    for kinds in exprs.values():
        for kind in ("assign", "force"):
            for k, expr in enumerate(kinds[kind], 1):
                numbered[id(expr)] = k

    def rewrite(stmt: Any) -> Any:
        if isinstance(stmt, ProceduralContinuousAssign):
            name = target(stmt)
            if name is None:  # (as before: a one-time assignment)
                if stmt.rhs is None:
                    return SeqBlock([], loc=stmt.loc)
                return BlockingAssign(stmt.lhs, stmt.rhs, loc=stmt.loc)
            kind = "assign" if stmt.kind in ("assign", "deassign") else "force"
            if stmt.rhs is None:
                # (also ends each overlapping select of the same variable:
                # `force q[1] = 1; release q[2:0];`, or `release q;` -- of a
                # forced net too: `release bus;` ends `force bus[0] = 1;`)
                ended = overlapping(name)
                if name in forced_nets:
                    ended += [key for key in forced_nets[name] if key in forced_selects]
                clears: list[Statement] = [
                    BlockingAssign(Identifier(sel[key, kind]), Literal(0, width=32))
                    for key in [name, *ended]
                    if (key, kind) in sel
                ]
                return SeqBlock(clears, loc=stmt.loc) if len(clears) > 1 else clears[0]
            out: list[Any] = [BlockingAssign(Identifier(sel[name, kind]), Literal(numbered[id(stmt.rhs)], width=32))]
            if name not in variables and name not in templates:
                # (a net: its holder first, so the driver never selects the
                # holder's old value -- a forced `wire` read x, a `byte` 0)
                out.insert(0, BlockingAssign(Identifier(f"__vf_forceval_{safe(name)}"), copy.deepcopy(stmt.rhs)))
            elif name in variables or name in templates:
                write = BlockingAssign(copy.deepcopy(templates.get(name, Identifier(name))), copy.deepcopy(stmt.rhs))
                out.append(write if kind == "force" else IfStatement(eq(sel[name, "force"], 0), write))
            return SeqBlock(out, loc=stmt.loc)
        if isinstance(stmt, (BlockingAssign, NonblockingAssign)):
            written = _written_name(stmt.lhs)
            if written in exprs and written in variables:
                stmt = IfStatement(free(written), stmt)
            if written in parts and _blocking(stmt):
                # (the selected bits keep their assigned value at once; a
                # nonblocking write wakes the re-applying block instead)
                return SeqBlock([stmt, *reapply(written)], loc=stmt.loc)
        return stmt

    for proc in _processes(module):
        proc.body = _map_statements(proc.body, rewrite)
    for task in module.tasks:
        task.body = _map_statements(task.body, rewrite)

    extra: list[ContinuousAssign] = []  # (the forced nets' driver values: `__vf_forcedrv_*`)
    for name, kinds in exprs.items():
        if name in templates:
            continue  # (re-applied with its variable's other selects, below)
        holder = name
        owner = name.split("#", 1)[0]
        if owner in forced_nets and name in forced_nets[owner]:  # (`force_chain` reads the holder)
            holder = f"__vf_forceval_{safe(name)}"
            forced = nets[owner]
            if name in forced_selects:
                module.variables.append(Variable(holder, kind=VariableKind.REG, width=_range(forced_selects[name][2])))
            elif forced.data_type in ("real", "realtime"):
                module.variables.append(Variable(holder, kind=VariableKind.REAL))
            else:
                module.variables.append(
                    Variable(holder, kind=VariableKind.REG, width=copy.deepcopy(forced.width), signed=forced.signed)
                )
        elif name in net_selects:
            # (a forced select of a net: its driver takes these bits from the
            # holder -- `force bus[0] = 0;` of `wire [1:0] bus = b;`)
            net_name, full, low, width = net_selects[name]
            holder = f"__vf_forceval_{safe(name)}"
            module.variables.append(Variable(holder, kind=VariableKind.REG, width=_range(width)))
            for assign in drivers:
                if isinstance(assign.lhs, Identifier) and assign.lhs.name == net_name and not assign.lhs.hierarchy:
                    # (The driver's value through a net of its own, the holder
                    # in place of its forced bits: a concatenation keeps a z,
                    # as `(rhs & keep) | holder << low` didn't.)
                    drv_net = f"__vf_forcedrv_{safe(name)}_{len(extra)}"
                    module.nets.append(Net(drv_net, NetKind.WIRE, width=_range(full)))
                    extra.append(ContinuousAssign(Identifier(drv_net), assign.rhs, loc=assign.loc))
                    pieces: list[Expression] = []
                    if low + width < full:
                        pieces.append(RangeSelect(Identifier(drv_net), Literal(full - 1), Literal(low + width)))
                    pieces.append(Identifier(holder))
                    if low > 0:
                        pieces.append(RangeSelect(Identifier(drv_net), Literal(low - 1), Literal(0)))
                    merged = Concatenation(pieces)
                    assign.rhs = TernaryOp(eq(sel[name, "force"], 0, "!="), merged, Identifier(drv_net))
        elif name in net_elements:  # (a forced net array element: its own driver selects this value)
            holder = f"__vf_forceval_{safe(name)}"
            array = net_elements[name]
            module.variables.append(
                Variable(holder, kind=VariableKind.REG, width=copy.deepcopy(array.width), signed=array.signed)
            )
            for assign in element_drivers[name]:
                assign.rhs = TernaryOp(eq(sel[name, "force"], 0, "!="), Identifier(holder), assign.rhs)
        elif name not in variables:  # (a forced net: its driver selects this value)
            holder = f"__vf_forceval_{safe(name)}"
            net = nets[name]
            if isinstance(net, Variable):  # (its own kind: a forced `byte` holds 2-state, an `int` is signed)
                held = copy.deepcopy(net)
                held.name, held.initial_value = holder, None
                module.variables.append(held)
            else:
                module.variables.append(
                    Variable(holder, kind=VariableKind.REG, width=copy.deepcopy(net.width), signed=net.signed)
                )
            for assign in drivers:
                if isinstance(assign.lhs, Identifier) and assign.lhs.name == name and not assign.lhs.hierarchy:
                    assign.rhs = TernaryOp(eq(sel[name, "force"], 0, "!="), Identifier(holder), assign.rhs)
            for assign in select_drivers.get(name, []):  # (`v[3:2] = a`: the holder's same bits)
                held_bits = copy.deepcopy(assign.lhs)
                held_bits.target = Identifier(holder)  # type: ignore[attr-defined]
                assign.rhs = TernaryOp(eq(sel[name, "force"], 0, "!="), held_bits, assign.rhs)

        def cases(kind: str, holder: str = holder, kinds: dict = kinds, name: str = name) -> Any:
            items = [
                CaseItem([Literal(k, width=32)], BlockingAssign(Identifier(holder), copy.deepcopy(e)))
                for k, e in enumerate(kinds[kind], 1)
            ]
            return CaseStatement("case", Identifier(sel[name, kind]), items)

        body: Any = None
        if kinds["assign"]:
            body = cases("assign")
        if kinds["force"]:
            body = IfStatement(eq(sel[name, "force"], 0, "!="), cases("force"), body)
        if body is not None and holder == name:
            # (Reads `q`, so another process's write wakes it: a clocked `q <= d`
            # that passed its guard before the `assign` took effect in the same
            # step is overwritten again. Its own write doesn't wake it.)
            body = IfStatement(BinaryOp("===", Identifier(name), Identifier(name)), body)
        if body is not None:
            module.always_blocks.append(
                AlwaysBlock(body, sensitivity_list=[], sensitivity_type=SensitivityType.COMBINATIONAL)
            )
    module.continuous_assigns.extend(extra)

    def force_chain(base: str, keys: list[str]) -> None:
        """*base*'s drivers drive ``__vf_unforced_<base>``; *base* takes it,
        its forced selects (each a layer of its own), a deposit (until the
        drivers' value next changes) and a whole force, innermost first."""
        net = nets[base]
        unforced = copy.deepcopy(net)
        unforced.name = f"__vf_unforced_{safe(base)}"
        module.nets.append(unforced)
        if net.kind not in (NetKind.WIRE, NetKind.LOGIC):
            net.kind = NetKind.WIRE  # (its kind -- `tri0`, `wand`, a supply -- resolves the unforced net)
        for assign in module.continuous_assigns:
            for node in assign.lhs.walk():
                if isinstance(node, Identifier) and node.name == base and not node.hierarchy:
                    node.name = unforced.name
        current = unforced.name

        def chain(name: str, rhs: Expression, width: Range | None) -> str:
            if width is None:
                layer = copy.deepcopy(net)
                layer.name, layer.kind, layer.initial_value = name, NetKind.WIRE, None
            else:
                layer = Net(name, NetKind.WIRE, width=width)
            module.nets.append(layer)
            assign = ContinuousAssign(Identifier(name), rhs, loc=net.loc)
            assign.attributes[IMMEDIATE_ATTR] = None
            module.continuous_assigns.append(assign)
            return name

        def forced(key: str) -> Expression:
            return eq(sel[key, "force"], 0, "!=")

        selects = [key for key in keys if key in forced_selects]
        if selects:
            full = forced_selects[selects[0]][0]
            current = chain(f"__vf_forcebase_{safe(base)}", Identifier(current), _range(full))
            for n, key in enumerate(selects):
                _, low, width = forced_selects[key]
                pieces: list[Expression] = []
                if low + width < full:
                    pieces.append(RangeSelect(Identifier(current), Literal(full - 1), Literal(low + width)))
                pieces.append(Identifier(f"__vf_forceval_{safe(key)}"))
                if low > 0:
                    pieces.append(RangeSelect(Identifier(current), Literal(low - 1), Literal(0)))
                merged = TernaryOp(forced(key), Concatenation(pieces), Identifier(current))
                current = chain(f"__vf_forcelayer_{safe(base)}_{n}", merged, _range(full))
        deposit = f"{base}#deposit"
        if deposit in keys:
            # (Ended by the next change of the drivers' value: `always @(u) sel = 0;`.)
            kept = TernaryOp(forced(deposit), Identifier(f"__vf_forceval_{safe(deposit)}"), Identifier(current))
            current = chain(f"__vf_deposited_{safe(base)}", kept, None)
            ends = EventControl(
                [SensitivityEdge("level", Identifier(unforced.name))],
                BlockingAssign(Identifier(sel[deposit, "force"]), Literal(0, width=32)),
            )
            module.always_blocks.append(AlwaysBlock(SeqBlock([ends]), loc=net.loc))
        value: Expression = Identifier(current)
        if base in keys:
            value = TernaryOp(forced(base), Identifier(f"__vf_forceval_{safe(base)}"), value)
        assign = ContinuousAssign(Identifier(base), value, loc=net.loc)
        assign.attributes[IMMEDIATE_ATTR] = None
        module.continuous_assigns.append(assign)

    for base, keys in forced_nets.items():
        force_chain(base, keys)
    for var in parts:
        # (Reads the variable, so another process's write wakes it.)
        guard = BinaryOp("===", Identifier(var), Identifier(var))
        module.always_blocks.append(
            AlwaysBlock(
                IfStatement(guard, SeqBlock(reapply(var))),
                sensitivity_list=[],
                sensitivity_type=SensitivityType.COMBINATIONAL,
            )
        )
    return module


def _range(width: int) -> Range:
    return Range(Literal(width - 1, width=32), Literal(0, width=32))


def _select_indices(lhs: Expression) -> list[Expression]:
    """A bit, range or part select's index expressions."""
    if isinstance(lhs, BitSelect):
        return [lhs.index]
    if isinstance(lhs, RangeSelect):
        return [lhs.msb, lhs.lsb]
    if isinstance(lhs, PartSelect):
        return [lhs.base, lhs.width]
    return []


def _build_param_env_ints(module: Module) -> dict[str, int]:
    from .elaborate import _build_param_env  # noqa: PLC0415

    return {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}


def _declared_range(decl: Any) -> Range | None:
    """A net's or variable's declared range, ``[N-1:0]`` for a fixed-width kind (``byte``, ``int``, ...)."""
    from veriforge.model.variables import Variable  # noqa: PLC0415
    from veriforge.semantics import _VARIABLE_KIND_WIDTHS  # noqa: PLC0415

    if isinstance(decl, Variable) and decl.width is None and decl.kind in _VARIABLE_KIND_WIDTHS:
        return _range(_VARIABLE_KIND_WIDTHS[decl.kind])
    return decl.width


def _select_span(lhs: Expression, declared: Range | None, env: dict[str, int]) -> tuple[int, int, int] | None:
    """(vector width, low bit position, width) of a constant select of a
    vector declared *declared* (``[7:0]``, ``[1:8]``), None if not constant."""
    left, right = (0, 0) if declared is None else (const_int(declared.msb, env), const_int(declared.lsb, env))
    if left is None or right is None:
        return None
    if isinstance(lhs, BitSelect):
        hi = lo = const_int(lhs.index, env)
    elif isinstance(lhs, RangeSelect):
        a, b = const_int(lhs.msb, env), const_int(lhs.lsb, env)
        if a is None or b is None:
            return None
        hi, lo = max(a, b), min(a, b)
    elif isinstance(lhs, PartSelect):
        base, width = const_int(lhs.base, env), const_int(lhs.width, env)
        if base is None or width is None or width <= 0:
            return None
        lo, hi = (base, base + width - 1) if lhs.direction == "+:" else (base - width + 1, base)
    else:
        return None
    if hi is None or lo is None or min(lo, hi) < min(left, right) or max(lo, hi) > max(left, right):
        return None
    full = abs(left - right) + 1
    low = lo - right if left >= right else right - hi
    return full, low, hi - lo + 1


def _blocking(stmt: Any) -> bool:
    """A blocking assignment, or an ``if`` guarding one."""
    while type(stmt).__name__ == "IfStatement" and stmt.else_body is None:
        stmt = stmt.then_body
    return isinstance(stmt, BlockingAssign)


def _written_name(lhs: Expression) -> str | None:
    """The variable an assignment target writes (``q``, ``q[3]``, ``q[7:4]``)."""
    while isinstance(lhs, (BitSelect, RangeSelect, PartSelect)):
        lhs = lhs.target
    if not isinstance(lhs, Identifier):
        return None
    return None if lhs.hierarchy else lhs.name


# cm:9d1c6a
def lower_disable(module: Module) -> Module:  # noqa: PLR0915
    """Lower each ``disable <name>`` of a block (or task) that encloses it in
    the same process to a flag and guards, in place, on every engine (IEEE
    1800 9.6.2): ``disable b`` sets ``__vf_disable<k>``; ``b`` clears it on
    entry, and inside ``b`` every statement after one that may set it is
    guarded by ``if (!flag)`` and every loop also stops on it (a ``for`` loop
    becomes a ``while`` so its step doesn't run once more). Only reference
    supported ``disable`` (vm and compiled raised); this is SV's break and
    continue (``begin : brk for (...) ... disable brk; end``).

    A ``disable`` of a block another process runs (a fork branch's, another
    ``initial``'s) is left alone, as is one of a block with a fork that may
    wait (disabling the block stops its branches too): the reference executor
    runs them (`StatementExecutor._request_disable`).
    """
    from veriforge.model.statements import (  # noqa: PLC0415
        CaseStatement,
        DelayControl,
        DisableStatement,
        EventControl,
        ForeverLoop,
        ForLoop,
        IfStatement,
        ParBlock,
        RepeatLoop,
        SeqBlock,
        Statement,
        WaitStatement,
        WhileLoop,
    )
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    if not any(isinstance(n, DisableStatement) for n in module.walk()):
        return module
    counter = [sum(1 for v in module.variables if v.name.startswith("__vf_disable"))]
    flags: dict[int, str] = {}  # id(block) -> flag

    def flag_for(block: object) -> str:
        if id(block) not in flags:
            counter[0] += 1
            name = f"__vf_disable{counter[0]}"
            module.variables.append(Variable(name, kind=VariableKind.REG, initial_value=Literal(0, width=1)))
            flags[id(block)] = name
        return flags[id(block)]

    def none_set(fired: set[str]) -> Expression:
        names = sorted(fired)
        expr: Expression = Identifier(names[0])
        for name in names[1:]:
            expr = BinaryOp("|", expr, Identifier(name))
        return UnaryOp("!", expr)

    def seq(stmts: list[Statement], scope: list[tuple[str, object]]) -> tuple[list[Statement], set[str]]:
        out: list[Statement] = []
        for index, stmt in enumerate(stmts):
            new, fired = walk(stmt, scope)
            if new is not None:
                out.append(new)
            if fired:
                rest, rest_fired = seq(stmts[index + 1 :], scope)
                if rest:
                    out.append(IfStatement(none_set(fired), SeqBlock(rest)))
                return out, fired | rest_fired
        return out, set()

    def block(stmt: Statement | None, scope: list[tuple[str, object]]) -> tuple[Statement | None, set[str]]:
        return walk(stmt, scope) if stmt is not None else (None, set())

    def forks(owner: object) -> bool:
        """Whether a fork that may wait runs inside block *owner*."""
        return isinstance(owner, SeqBlock) and any(
            isinstance(n, ParBlock) and any(_fork_branch_waits(b) for b in n.statements) for n in owner.walk()
        )

    def walk(  # noqa: PLR0911, PLR0912
        stmt: Statement, scope: list[tuple[str, object]]
    ) -> tuple[Statement | None, set[str]]:
        if isinstance(stmt, DisableStatement):
            for name, owner in reversed(scope):
                if name == stmt.target:
                    if forks(owner):
                        return stmt, set()
                    flag = flag_for(owner)
                    return BlockingAssign(Identifier(flag), Literal(1, width=1), loc=stmt.loc), {flag}
            return stmt, set()
        if isinstance(stmt, ParBlock):
            # (Its branches become processes of their own: a disable inside one
            # only reaches blocks inside that branch.)
            stmt.statements = [walk(s, [])[0] or s for s in stmt.statements]
            return stmt, set()
        if isinstance(stmt, SeqBlock):
            inner = [*scope, (stmt.name, stmt)] if stmt.name else scope
            stmt.statements, fired = seq(stmt.statements, inner)
            own = flags.get(id(stmt))
            if own is not None:
                stmt.statements.insert(0, BlockingAssign(Identifier(own), Literal(0, width=1)))
                fired = fired - {own}
            return stmt, fired
        if isinstance(stmt, IfStatement):
            stmt.then_body, a = block(stmt.then_body, scope)
            stmt.else_body, b = block(stmt.else_body, scope)
            return stmt, a | b
        if isinstance(stmt, CaseStatement):
            hit: set[str] = set()
            for item in stmt.items:
                item.body, f = block(item.body, scope)
                hit |= f
            return stmt, hit
        if isinstance(stmt, (WaitStatement, DelayControl, EventControl)):
            stmt.body, fired = block(stmt.body, scope)
            return stmt, fired
        if isinstance(stmt, ForLoop):
            stmt.body, fired = block(stmt.body, scope)
            if not fired:
                return stmt, fired
            body = [stmt.body] if stmt.body is not None else []
            loop = WhileLoop(
                BinaryOp("&&", none_set(fired), stmt.condition),
                SeqBlock([*body, IfStatement(none_set(fired), stmt.update)]),
                loc=stmt.loc,
            )
            return SeqBlock([stmt.init, loop]), fired
        if isinstance(stmt, WhileLoop):
            stmt.body, fired = block(stmt.body, scope)
            if fired:
                stmt.condition = BinaryOp("&&", none_set(fired), stmt.condition)
            return stmt, fired
        if isinstance(stmt, ForeverLoop):
            stmt.body, fired = block(stmt.body, scope)
            if fired:
                return WhileLoop(none_set(fired), stmt.body, loc=stmt.loc), fired
            return stmt, fired
        if isinstance(stmt, RepeatLoop):
            stmt.body, fired = block(stmt.body, scope)
            if fired and stmt.body is not None:
                stmt.body = IfStatement(none_set(fired), stmt.body)
            return stmt, fired
        return stmt, set()

    for proc in _processes(module):
        proc.body = block(proc.body, [])[0] or proc.body
    subprograms: list[TaskDecl | FunctionDecl] = [*module.tasks, *module.functions]
    for task in subprograms:
        if task.body is not None:
            # (`disable t` inside task `t` returns from it; a function's
            # disables were left to compiled, which rejected them: ivtest
            # disblock2, constfunc10.)
            body = SeqBlock([task.body])
            body.statements, _ = seq(body.statements, [(task.name, task)])
            own = flags.get(id(task))
            if own is not None:
                body.statements.insert(0, BlockingAssign(Identifier(own), Literal(0, width=1)))
            task.body = body
    return module


_FORK_TIMING = ("DelayControl", "EventControl", "WaitStatement", "TaskEnable", "ParBlock", "WaitForkStatement")


def _fork_branch_waits(stmt: VerilogNode) -> bool:
    """Whether a fork branch may suspend (a task call counts: its body may)."""
    return any(type(node).__name__ in _FORK_TIMING for node in stmt.walk())


# cm:5b9e1d
def lower_fork_join(module: Module) -> Module:
    """Run each ``fork ... join``/``join_any``/``join_none`` branch as a
    process of its own, in place, on every engine (IEEE 1800 9.3.2).

    Every engine ran the branches one after another (vm warned, compiled
    raised): `fork #20 a = 1; #10 b = 1; join` took 30, not 20. Branch ``i``
    of fork ``k`` becomes ``initial forever begin wait (go != seen_i); seen_i
    = go; <branch>; done_i = seen_i; end`` and the fork itself ``go = go + 1;
    wait (<every|any> done_i == go);`` (no wait for ``join_none``), with
    module integers ``__vf_fork<k>_go``/``_seen<i>``/``_done<i>``. A
    ``join`` whose branches cannot suspend stays sequential (one valid
    order). Limits: a fork started again while its branches still run (a
    ``join_none`` in a loop) runs each branch once; a fork inside a task or
    function runs its branches in order (they would read its locals).

    ``wait fork`` becomes a ``wait`` for every branch of the forks its
    process (or branch) started before it to be done (none: nothing).

    ``disable``: a branch is wrapped in a block named like each named block
    around its fork that some ``disable`` names (the fork's own name
    included), so that disabling the block also stops the branches it
    started (IEEE 1364 11; the reference executor tracks the blocks each
    process is inside, `StatementExecutor.process_coroutine`); and ``disable
    fork`` becomes a disable of a block ``__vf_forks<k>`` wrapping every
    branch started (at any depth) by the process or branch it is in.
    """
    from veriforge.model.behavioral import InitialBlock  # noqa: PLC0415
    from veriforge.model.expressions import BinaryOp  # noqa: PLC0415
    from veriforge.model.statements import (  # noqa: PLC0415
        CaseStatement,
        DelayControl,
        DisableStatement,
        EventControl,
        ForeverLoop,
        ForLoop,
        IfStatement,
        ParBlock,
        RepeatLoop,
        SeqBlock,
        Statement,
        WaitForkStatement,
        WaitStatement,
        WhileLoop,
    )
    from veriforge.model.variables import Variable, VariableKind  # noqa: PLC0415

    if not any(isinstance(n, (ParBlock, WaitForkStatement)) for n in module.walk()):
        return module
    # The done checks of each fork started by the process (or branch) being
    # lowered, innermost last, for its `wait fork`.
    started: list[list[Expression]] = [[]]
    disabled = {n.target for n in module.walk() if isinstance(n, DisableStatement)}
    forks_blocks = [sum(1 for v in module.variables if v.name.startswith("__vf_forks"))]
    int32 = Range(Literal(31, width=32), Literal(0, width=32))
    counter = [sum(1 for v in module.variables if v.name.startswith("__vf_fork") and v.name.endswith("_go"))]
    new_blocks: list[InitialBlock] = []

    def integer(name: str) -> Identifier:
        module.variables.append(
            Variable(name, kind=VariableKind.INTEGER, width=int32, signed=True, initial_value=Literal(0, width=32))
        )
        return Identifier(name)

    def wrap(branch: Statement, names: tuple[str, ...]) -> Statement:
        for name in reversed(names):
            branch = SeqBlock([branch], name=name, loc=branch.loc)
        return branch

    def lower_fork(stmt: ParBlock, processes: bool, around: tuple[str, ...]) -> Statement:
        branches = list(stmt.statements)
        if not processes or (stmt.join == "join" and not any(_fork_branch_waits(b) for b in branches)):
            return SeqBlock(branches, local_vars=stmt.local_vars, name=stmt.name, loc=stmt.loc)
        branches = [wrap(b, around) for b in branches]
        counter[0] += 1
        k = counter[0]
        go = integer(f"__vf_fork{k}_go")
        done_checks: list[Expression] = []
        for i, branch in enumerate(branches):
            seen = integer(f"__vf_fork{k}_seen{i}")
            done = integer(f"__vf_fork{k}_done{i}")
            body = SeqBlock(
                [
                    WaitStatement(BinaryOp("!=", Identifier(go.name), Identifier(seen.name)), None),
                    BlockingAssign(Identifier(seen.name), Identifier(go.name)),
                    branch,
                    BlockingAssign(Identifier(done.name), Identifier(seen.name)),
                ]
            )
            new_blocks.append(InitialBlock(ForeverLoop(body), loc=branch.loc))
            done_checks.append(BinaryOp("==", Identifier(done.name), Identifier(go.name)))
        parent: list[Statement] = [
            BlockingAssign(Identifier(go.name), BinaryOp("+", Identifier(go.name), Literal(1, width=32)), loc=stmt.loc)
        ]
        started[-1].extend(done_checks)
        if stmt.join != "join_none" and done_checks:
            cond = done_checks[0]
            for check in done_checks[1:]:
                cond = BinaryOp("&&" if stmt.join == "join" else "||", cond, check)
            parent.append(WaitStatement(cond, None, loc=stmt.loc))
        return SeqBlock(parent, local_vars=stmt.local_vars, name=stmt.name, loc=stmt.loc)

    def disables_fork(stmt: Statement | None) -> bool:
        """Whether *stmt* has a ``disable fork`` outside the forks in it."""
        if stmt is None or isinstance(stmt, ParBlock):
            return False
        if isinstance(stmt, DisableStatement):
            return stmt.target == "fork"
        return any(disables_fork(child) for child in stmt._child_nodes() if isinstance(child, Statement))

    def scope_of(stmt: Statement | None) -> str | None:
        """The block wrapping every branch the process or branch *stmt*
        starts, if it has a ``disable fork``."""
        if not disables_fork(stmt):
            return None
        forks_blocks[0] += 1
        name = f"__vf_forks{forks_blocks[0]}"
        # (A marker, so that another run of the pass numbers on.)
        module.variables.append(Variable(name, kind=VariableKind.REG, initial_value=Literal(0, width=1)))
        return name

    def lower(  # noqa: PLR0912
        stmt: Statement | None, processes: bool, around: tuple[str, ...], scopes: tuple[str | None, ...]
    ) -> Statement | None:
        """*around*: the names some ``disable`` names of the blocks around
        *stmt* (in its process and the processes that started it); *scopes*:
        the children blocks of the process and the branches *stmt* is in."""
        if stmt is None:
            return None
        if isinstance(stmt, DisableStatement) and stmt.target == "fork" and processes and scopes[-1] is not None:
            return DisableStatement(scopes[-1], loc=stmt.loc)
        if isinstance(stmt, WaitForkStatement):
            checks = list(started[-1]) if processes else []
            if not checks:
                return SeqBlock([], loc=stmt.loc)
            cond = checks[0]
            for check in checks[1:]:
                cond = BinaryOp("&&", cond, check)
            return WaitStatement(copy.deepcopy(cond), None, loc=stmt.loc)
        if isinstance(stmt, ParBlock):
            inner = (*around, stmt.name) if stmt.name and stmt.name in disabled else around
            for i, s in enumerate(stmt.statements):
                started.append([])  # (a branch is a process of its own)
                stmt.statements[i] = lower(s, processes, inner, (*scopes, scope_of(s) if processes else None)) or s
                started.pop()
            ancestors = tuple(name for name in scopes if name is not None)
            return lower_fork(stmt, processes, inner + ancestors)
        if isinstance(stmt, SeqBlock):
            inner = (*around, stmt.name) if stmt.name and stmt.name in disabled else around
            stmt.statements = [lower(s, processes, inner, scopes) or s for s in stmt.statements]
            return stmt
        if isinstance(stmt, IfStatement):
            stmt.then_body = lower(stmt.then_body, processes, around, scopes)
            stmt.else_body = lower(stmt.else_body, processes, around, scopes)
        elif isinstance(stmt, CaseStatement):
            for item in stmt.items:
                item.body = lower(item.body, processes, around, scopes)
        elif isinstance(stmt, (ForLoop, WhileLoop, ForeverLoop, RepeatLoop, WaitStatement, DelayControl, EventControl)):
            stmt.body = lower(stmt.body, processes, around, scopes)
        return stmt

    for block in _processes(module):
        started[:] = [[]]
        block.body = lower(block.body, True, (), (scope_of(block.body),)) or block.body
    for task in module.tasks:
        task.body = lower(task.body, False, (), (None,))
    for function in module.functions:  # (a function can't suspend: its forks run in order)
        function.body = lower(function.body, False, (), (None,))
    module.initial_blocks.extend(new_blocks)
    return module


# cm:3c8a1f
def lower_array_slices(module: Module) -> Module:
    """Expand an assignment between slices of unpacked arrays (``b[5:3] =
    a[2:0];``, ``b[5:3] = a;`` of a 3-element ``a``), or of an assignment
    pattern to an unpacked array or slice (``m = '{8'h11, 8'h22, 8'h33};``,
    ``'{1: x, default: y}``), into one assignment per element, left index to
    left index (IEEE 1800 7.6, 10.9.1), in place -- procedural and continuous.
    Bounds (and an indexed slice's base and width: ``b[4 +: c] = a[1 +: c]``)
    must be constant, and only an array's first unpacked dimension is
    expanded (an element that is itself an unpacked array is left alone).

    Every engine read a slice as a bit range of the array (reference and
    compiled copied one element, vm none; sv-tests 7.4.3), filled a
    descending array (`[2:0]`) from the wrong end, set only element 0 of a
    1-bit array, and (reference, compiled) of a `default:` pattern.
    """
    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.statements import NonblockingAssign, SeqBlock, Statement  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls = _declarations(module, env)
    arrays = {name: decl[0][0] for name, decl in decls.items() if decl[1] >= 1}
    if not arrays:
        return module

    def indices(expr: Expression) -> tuple[str, list[int]] | None:
        """(array, element indices left to right) of a slice or whole array."""
        if isinstance(expr, Identifier) and not expr.hierarchy and expr.name in arrays:
            left, right = arrays[expr.name]
        elif (
            isinstance(expr, RangeSelect)
            and isinstance(expr.target, Identifier)
            and not expr.target.hierarchy
            and expr.target.name in arrays
        ):
            left_v, right_v = const_int(expr.msb, env), const_int(expr.lsb, env)
            if left_v is None or right_v is None:
                return None
            left, right = left_v, right_v
        elif (
            isinstance(expr, PartSelect)
            and isinstance(expr.target, Identifier)
            and not expr.target.hierarchy
            and expr.target.name in arrays
        ):
            # (`a[b +: w]`/`a[b -: w]`: elements b..b+w-1 / b-w+1..b, left to
            # right in the array's declared direction; IEEE 1800 7.4.6.)
            base, width = const_int(expr.base, env), const_int(expr.width, env)
            if base is None or width is None or width < 1:
                return None
            lo, hi = (base, base + width - 1) if expr.direction == "+:" else (base - width + 1, base)
            decl_left, decl_right = arrays[expr.target.name]
            left, right = (hi, lo) if decl_left >= decl_right else (lo, hi)
        else:
            return None
        name = expr.name if isinstance(expr, Identifier) else expr.target.name  # type: ignore[attr-defined]
        step = 1 if right >= left else -1
        return name, list(range(left, right + step, step))

    def element(name: str, index: int) -> Expression:
        return BitSelect(Identifier(name), Literal(index, width=32))

    def pattern_items(pattern: AssignmentPattern, idx: list[int]) -> list[Expression] | None:
        if pattern.positional:
            if pattern.named_pairs or pattern.default_value is not None or len(pattern.positional) != len(idx):
                return None
            return list(pattern.positional)
        keyed: dict[int, Expression] = {}
        for key, value in pattern.named_pairs or ():
            if not key.isdigit():
                return None  # (a struct member name)
            keyed[int(key)] = value
        if any(i not in keyed for i in idx) and pattern.default_value is None:
            return None
        return [keyed.get(i, pattern.default_value) for i in idx]  # type: ignore[misc]

    def expand(lhs: Expression, rhs: Expression) -> list[tuple[Expression, Expression]] | None:
        if isinstance(rhs, AssignmentPattern):
            dst = indices(lhs)
            if dst is None or decls[dst[0]][1] != 1:
                return None
            items = pattern_items(rhs, dst[1])
            if items is None:
                return None
            return [(element(dst[0], d), copy.deepcopy(v)) for d, v in zip(dst[1], items, strict=True)]
        if not isinstance(lhs, (RangeSelect, PartSelect)) and not isinstance(rhs, (RangeSelect, PartSelect)):
            return None  # (a whole-array copy: already handled by the engines)
        dst, src = indices(lhs), indices(rhs)
        if dst is None or src is None or len(dst[1]) != len(src[1]):
            return None
        return [(element(dst[0], d), element(src[0], s)) for d, s in zip(dst[1], src[1], strict=True)]

    def fix(stmt: Statement | None) -> Statement | None:
        if stmt is None:
            return None
        for slot in ("body", "then_body", "else_body"):
            if hasattr(stmt, slot) and isinstance(getattr(stmt, slot), Statement):
                setattr(stmt, slot, fix(getattr(stmt, slot)))
        if isinstance(stmt, SeqBlock) or type(stmt).__name__ == "ParBlock":
            stmt.statements = [fix(s) for s in stmt.statements]  # type: ignore[attr-defined]
        for item in getattr(stmt, "items", None) or ():
            item.body = fix(item.body)
        if isinstance(stmt, (BlockingAssign, NonblockingAssign)):
            pairs = expand(stmt.lhs, stmt.rhs)
            if pairs is not None:
                kind = type(stmt)
                return SeqBlock(statements=[kind(lhs=d, rhs=s, loc=stmt.loc) for d, s in pairs], loc=stmt.loc)
        return stmt

    for always in module.always_blocks:
        always.body = fix(always.body)  # type: ignore[assignment]
    for initial in module.initial_blocks:
        initial.body = fix(initial.body)  # type: ignore[assignment]
    for task in module.tasks:
        task.body = fix(task.body)
    for function in module.functions:
        function.body = fix(function.body)
    # A declaration's initializer (`logic [7:0] m [3] = '{...};`, which did not
    # parse): its element assignments, in an initial block that runs first.
    inits: list[Statement] = []
    for var in module.variables:
        if isinstance(var.initial_value, AssignmentPattern) and var.name in arrays:
            pairs = expand(Identifier(var.name), var.initial_value)
            if pairs is not None:
                inits.extend(BlockingAssign(lhs=d, rhs=v, loc=var.loc) for d, v in pairs)
                var.initial_value = None
    if inits:
        from veriforge.model.behavioral import InitialBlock  # noqa: PLC0415

        module.initial_blocks.insert(0, InitialBlock(SeqBlock(statements=inits)))
    assigns: list[ContinuousAssign] = []
    for assign in module.continuous_assigns:
        pairs = expand(assign.lhs, assign.rhs)
        if pairs is None:
            assigns.append(assign)
            continue
        for d, s in pairs:
            each = copy.copy(assign)
            each.lhs, each.rhs = d, s
            assigns.append(each)
    module.continuous_assigns = assigns
    return module
