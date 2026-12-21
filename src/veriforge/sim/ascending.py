"""Ascending packed ranges (``reg [0:7] a``) lowered to descending ones.

In ``[L:R]`` with ``L < R`` the leftmost bit -- the MSB -- is bit ``L``, so a
select of bit ``i`` reads physical position ``R - i``. Every engine mapped
indices as ``i - min(L, R)``, which is right only for descending ranges:
``a[0]`` of ``reg [0:7] a`` read x and writes landed in the wrong bits.

This pass rewrites each such declaration as ``[R-L:0]`` and every select on
it -- bit, range and part selects, on the right- and left-hand side, on
vectors and on memory elements -- to the equivalent descending select, so
the engines only ever see descending ranges. Whole-vector values are
unchanged (the leftmost bit is the MSB either way), so concatenations,
assignments and port connections need nothing. Runs after
``lower_sv_functions``, which folds ``$left``/``$right`` from the declared
ranges.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Expression,
    Identifier,
    FunctionCall,
    Literal,
    PartSelect,
    Range,
    RangeSelect,
    TernaryOp,
    UnaryOp,
    WidthCast,
)
from veriforge.model.statements import BlockingAssign, CaseStatement, Statement
from veriforge.model.variables import Variable, VariableKind
from veriforge.semantics import const_int

from .sv_functions import _rewrite, iter_nodes

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.functions import FunctionDecl, TaskDecl
    from veriforge.model.nets import Net
    from veriforge.model.parameters import Parameter
    from veriforge.model.ports import Port


def _name(expr: Expression) -> str | None:
    if isinstance(expr, Identifier):
        return ".".join([*expr.hierarchy, expr.name]) if expr.hierarchy else expr.name
    return None


def _index_literal(value: int) -> Literal:
    # (Decimal text so the DSL converter writes `a[3]`, not `a[lit("32'h3")]`.)
    # Signed, like the plain decimal it stands for: a signed index stays
    # signed (`$signed(i) + 2` of `f [-2:1]` must not zero-extend `i`).
    return Literal(value & 0xFFFFFFFF, width=32, signed=True, original_text=str(value) if value >= 0 else "")


def _const_index(index: Expression) -> int | None:
    if isinstance(index, Literal) and (index.is_x or getattr(index, "is_z", False)):
        return None
    return const_int(index, {})


def _flip(right: int, index: Expression) -> Expression:
    """``right - index``, folded when constant."""
    value = _const_index(index)
    if value is not None:
        return _index_literal(right - value)
    return BinaryOp("-", _index_literal(right), index)


def _offset(lsb: int, index: Expression) -> Expression:
    """``index - lsb``, folded when constant."""
    value = _const_index(index)
    if value is not None:
        return _index_literal(value - lsb)
    if lsb < 0:
        return BinaryOp("+", index, _index_literal(-lsb))
    return BinaryOp("-", index, _index_literal(lsb))


def _position(info: tuple[int, int], index: Expression) -> Expression:
    """Where bit *index* of a ``[left:right]`` vector sits in ``[w-1:0]``."""
    left, right = info
    return _flip(right, index) if left < right else _offset(right, index)


def _ascending_decls(decls: list, env: dict[str, int], offsets: bool = False) -> dict[str, tuple[int, int, int]]:
    """name -> (left, right, unpacked dims) for ascending single-packed-dim
    declarations (and, with *offsets*, descending ones not ending at 0)."""
    out: dict[str, tuple[int, int, int]] = {}
    for decl in decls:
        width = getattr(decl, "width", None)
        if width is None or getattr(decl, "packed_dim_count", 0) > 1:
            continue
        left, right = const_int(width.msb, env), const_int(width.lsb, env)
        if left is None or right is None or (left >= right and not (offsets and right != 0)):
            continue
        unpacked = len(decl.dimensions) - getattr(decl, "packed_dim_count", 0)
        out[decl.name] = (left, right, unpacked)
    return out


def _make_lower(asc: dict[str, tuple[int, int, int]]):
    def target_info(target: Expression) -> tuple[int, int] | None:
        depth = 0
        node = target
        while isinstance(node, BitSelect):
            node = node.target
            depth += 1
        name = _name(node)
        if name is None or name not in asc:
            return None
        left, right, unpacked = asc[name]
        if depth != unpacked:
            return None  # a memory word select, not a bit of an element
        return left, right

    def lower(expr: Expression) -> Expression | None:
        if isinstance(expr, BitSelect):
            info = target_info(expr.target)
            if info is None:
                return None
            return BitSelect(expr.target, _position(info, expr.index), loc=expr.loc)
        if isinstance(expr, RangeSelect):
            info = target_info(expr.target)
            if info is None:
                return None
            return RangeSelect(expr.target, _position(info, expr.msb), _position(info, expr.lsb), loc=expr.loc)
        if isinstance(expr, PartSelect):
            info = target_info(expr.target)
            if info is None:
                return None
            # Ascending `a[b +: w]` is bits b..b+w-1 with b leftmost (the
            # highest physical position): `[(R-b) -: w]`; `-:` likewise.
            # An offset descending range keeps the direction.
            direction = expr.direction
            if info[0] < info[1]:
                direction = "-:" if expr.direction == "+:" else "+:"
            base = _position(info, expr.base)
            if not isinstance(base, Literal):
                # (Rebased modulo 2**32, a base below the declared lsb is a
                # huge unsigned number: `a[u +: 2]` of `[4:1]` with u = 0 read
                # `xx`, not `0x`, and its write was dropped (ivtest
                # pr3054101c/f). Read as signed 32 bits it is the bit before 0.)
                base = FunctionCall("$signed", [base])
            return PartSelect(expr.target, base, expr.width, direction, loc=expr.loc)
        return None

    return lower


class _ReturnVariable:
    """A function's return variable, as a declaration for
    `_ascending_decls`/`_redeclare`."""

    def __init__(self, name: str, width: Range) -> None:
        self.name, self.width = name, width
        self.dimensions: list[Range] = []


def _redeclare(decls: list, asc: dict[str, tuple[int, int, int]]) -> None:
    for decl in decls:
        info = asc.get(decl.name)
        if info is not None and decl.width is not None:
            left, right, _unpacked = info
            decl.width = Range(_index_literal(abs(right - left)), _index_literal(0))


# cm:c5fb11
def lower_ascending_ranges(module: Module, *, offsets: bool = False) -> Module:
    """Rewrite *module*'s ascending packed ranges, in place (see the module
    docstring). With *offsets*, descending ranges not ending at 0
    (``[15:8]``) become ``[w-1:0]`` too, for the DSL converter, whose
    signals are always ``[w-1:0]``."""
    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    # (A ranged parameter too: `parameter [4:1] p` read `p[4]` as x, `p[4:3]`
    # from the wrong bits, on every engine; ivtest pr3054101a.)
    params = [p for p in module.parameters if p.width is not None and not p.dimensions and p.param_type is None]
    module_decls: list[Port | Net | Variable | Parameter] = [*module.ports, *module.nets, *module.variables, *params]
    asc = _ascending_decls(module_decls, env, offsets)
    scopes = []
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        local = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        local_names = {d.name for d in local}
        scope_asc = {k: v for k, v in asc.items() if k not in local_names}
        scope_asc.update(_ascending_decls(local, env, offsets))
        ret = getattr(tf, "return_range", None)
        if ret is not None:
            # (a function's return variable has the function's name; its
            # selects were left alone, and every engine read `f[1]` of
            # `function [2:1] f` as bit 1 of [1:0]: ivtest br_gh531)
            scope_asc.pop(tf.name, None)
            if not getattr(tf, "return_type", None):
                scope_asc.update(_ascending_decls([_ReturnVariable(tf.name, ret)], env, offsets))
        scopes.append((tf, local, scope_asc))
    if not asc and not any(scope_asc for _tf, _local, scope_asc in scopes):
        return module
    seen: set[int] = set()
    lower = _make_lower(asc)
    for container in (module.always_blocks, module.initial_blocks, module.continuous_assigns):
        for node in container:
            _rewrite(node, lower, seen)
    for decl in module_decls:
        init = getattr(decl, "initial_value", None)
        if init is not None:
            _rewrite(decl, lower, seen)
            new = lower(init)
            if new is not None:
                setattr(decl, "initial_value", new)  # noqa: B010 (not every declaration kind has one)
    for param in module.parameters:
        # (`localparam b = p[4];`: the engines read a parameter's value from
        # its expression, after this pass.)
        if param.default_value is not None:
            _rewrite(param, lower, seen)  # (replaces the value itself too)
    for tf, local, scope_asc in scopes:
        _rewrite(tf, _make_lower(scope_asc), seen)
        _redeclare(local, scope_asc)
        ret = getattr(tf, "return_range", None)
        if tf.name in scope_asc and ret is not None:
            ret_var = _ReturnVariable(tf.name, ret)
            _redeclare([ret_var], scope_asc)
            tf.return_range = ret_var.width  # type: ignore[union-attr]
    _redeclare(module_decls, asc)
    return module


def _memory_bases(decls: list, env: dict[str, int]) -> dict[str, list[int]]:
    """name -> per-unpacked-dimension low bound, for memories with any
    dimension not starting at 0 (``reg [7:0] m [1:4]``)."""
    out: dict[str, list[int]] = {}
    for decl in decls:
        unpacked = list(decl.dimensions)[getattr(decl, "packed_dim_count", 0) :]
        if not unpacked:
            continue
        bases: list[int] = []
        for dim in unpacked:
            left, right = const_int(dim.msb, env), const_int(dim.lsb, env)
            if left is None or right is None:
                bases = []
                break
            bases.append(min(left, right))
        if any(bases):
            out[decl.name] = bases
    return out


def _make_word_lower(bases: dict[str, list[int]]):
    def lower(expr: Expression) -> Expression | None:
        if not isinstance(expr, BitSelect):
            return None
        level = 0
        node = expr.target
        while isinstance(node, BitSelect):
            node = node.target
            level += 1
        name = _name(node)
        if name is None or name not in bases or level >= len(bases[name]) or not bases[name][level]:
            return None
        # (32-bit wrapping arithmetic is right: simulators take an index as
        # a 32-bit two's-complement integer -- `m[i + -3]`, unsigned
        # 0xfffffffd, is address -3 in Icarus and Verilator alike.)
        return BitSelect(expr.target, _offset(bases[name][level], expr.index), loc=expr.loc)

    return lower


def lower_memory_bases(module: Module, record: dict[str, list[int]] | None = None) -> Module:
    """Rewrite memories whose unpacked dimensions don't start at 0 to start
    at 0, subtracting the base from every word index, in place.

    Every engine used a memory word index as the slot number and ignored
    the declared low bound: in ``reg [7:0] m [1:4]`` the word ``m[4]`` was
    out of range (x) on reference/vm/vm-fast, and compiled's natively
    compiled code and its reference-executor fallback disagreed, reading
    every word one off. Declared direction is kept (``[4:1]`` -> ``[3:0]``).
    ``$readmem`` calls get the base as an internal argument (sim/readmem.py).
    """
    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    module_decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    bases = _memory_bases(module_decls, env)
    scopes = []
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        local = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        local_names = {d.name for d in local}
        scope_bases = {k: v for k, v in bases.items() if k not in local_names}
        scope_bases.update(_memory_bases(local, env))
        scopes.append((tf, local, scope_bases))
    if record is not None:
        record.update(bases)  # (module-level memories: name -> per-dimension low bound)
    if not bases and not any(sb for _tf, _local, sb in scopes):
        return module
    _pass_readmem_bases(module, module_decls, bases, env)
    seen: set[int] = set()
    lower = _make_word_lower(bases)
    for container in (module.always_blocks, module.initial_blocks, module.continuous_assigns):
        for node in container:
            _rewrite(node, lower, seen)
    for tf, local, scope_bases in scopes:
        _rewrite(tf, _make_word_lower(scope_bases), seen)
        _rebase_env(local, scope_bases, env)
    _rebase_env(module_decls, bases, env)
    return module


_MEMORY_FILE_TASKS = ("$readmemh", "$readmemb", "$writememh", "$writememb")


def _pass_readmem_bases(module: Module, decls: list, bases: dict[str, list[int]], env: dict[str, int]) -> None:
    """Give each ``$readmemh/b`` and ``$writememh/b`` (and ``$fread``) of a rebased 1-D memory explicit start/end
    addresses (the defaults, when absent) and the memory's address base as
    the internal fifth argument (see sim/readmem.py): ``@address`` lines and
    start/end are declared addresses, which the loader maps to slots."""
    from veriforge.model.statements import SystemTaskCall  # noqa: PLC0415

    depths: dict[str, int] = {}
    for decl in decls:
        lows = bases.get(decl.name)
        unpacked = list(decl.dimensions)[getattr(decl, "packed_dim_count", 0) :]
        if lows is None or len(unpacked) != 1:
            continue
        left, right = const_int(unpacked[0].msb, env), const_int(unpacked[0].lsb, env)
        if left is not None and right is not None:
            depths[decl.name] = abs(left - right) + 1
    if not depths:
        return
    containers = (module.always_blocks, module.initial_blocks, module.functions, module.tasks)
    for container in containers:
        for item in container:
            for node in item.walk():
                if isinstance(node, FunctionCall) and node.name == "$fread":
                    # (`$fread(mem, fd, start, count)`: start a declared address too)
                    args = node.arguments
                    name = _name(args[0]) if len(args) > 1 else None
                    if name in depths and len(args) <= 4:  # noqa: PLR2004
                        low = bases[name][0]
                        if len(args) < 3:  # noqa: PLR2004
                            args.append(_index_literal(low))
                        if len(args) < 4:  # noqa: PLR2004
                            args.append(_index_literal(depths[name]))
                        args.append(_index_literal(low))
                    continue
                if not isinstance(node, SystemTaskCall) or node.task_name not in _MEMORY_FILE_TASKS:
                    continue
                args = node.arguments
                name = _name(args[1]) if len(args) > 1 else None
                if name not in depths or len(args) > 4:  # noqa: PLR2004
                    continue
                low = bases[name][0]
                if len(args) < 3:  # noqa: PLR2004
                    args.append(_index_literal(low))
                if len(args) < 4:  # noqa: PLR2004
                    args.append(_index_literal(low + depths[name] - 1))
                args.append(_index_literal(low))


def _chain(expr: BitSelect) -> tuple[str | None, list[Expression]]:
    """``m[i][j][k]`` -> ("m", [i, j, k])."""
    indices: list[Expression] = []
    node: Expression = expr
    while isinstance(node, BitSelect):
        indices.append(node.index)
        node = node.target
    return _name(node), indices[::-1]


def _flat_index(indices: list[Expression], sizes: list[int]) -> Expression:
    """Row-major ``((i0 * n1) + i1) * n2 + i2``, guarded per dimension: an
    out-of-range index must read x (and write nothing), not alias another
    row, so it maps to ``total`` -- one past the end."""
    total = 1
    for n in sizes:
        total *= n
    consts = [_const_index(i) for i in indices]
    if all(c is not None for c in consts):
        flat = 0
        for c, n in zip(consts, sizes, strict=True):
            if not 0 <= c < n:  # type: ignore[operator]
                return _index_literal(total)
            flat = flat * n + c  # type: ignore[operator]
        return _index_literal(flat)
    flat_expr: Expression = indices[0]
    guard: Expression | None = None
    for k, (index, n) in enumerate(zip(indices, sizes, strict=True)):
        if k:
            flat_expr = BinaryOp("+", BinaryOp("*", flat_expr, _index_literal(n)), index)
        in_range = BinaryOp("&&", BinaryOp(">=", index, _index_literal(0)), BinaryOp("<", index, _index_literal(n)))
        guard = in_range if guard is None else BinaryOp("&&", guard, in_range)
    assert guard is not None
    return TernaryOp(guard, flat_expr, _index_literal(total))


def _array_dims(decls: list, env: dict[str, int]) -> dict[str, list[tuple[int, int]]]:
    """name -> (left, right) of every unpacked dimension, for arrays whose
    dimensions are all constant."""
    out: dict[str, list[tuple[int, int]]] = {}
    for decl in decls:
        unpacked = list(decl.dimensions)[getattr(decl, "packed_dim_count", 0) :]
        dims: list[tuple[int, int]] = []
        for dim in unpacked:
            left, right = const_int(dim.msb, env), const_int(dim.lsb, env)
            if left is None or right is None:
                dims = []
                break
            dims.append((left, right))
        if dims:
            out[decl.name] = dims
    return out


def _array_operand(expr: Expression, dims: dict[str, list[tuple[int, int]]]) -> tuple[str, int] | None:
    """(name, number of indices) when *expr* denotes a whole array or a
    sub-array (``m``, ``m[i]`` of ``m [0:1][0:2]``), else None."""
    if isinstance(expr, Identifier):
        name, count = _name(expr), 0
    elif isinstance(expr, BitSelect):
        name, indices = _chain(expr)
        count = len(indices)
    else:
        return None
    if name is None or name not in dims or count >= len(dims[name]):
        return None
    return name, count


def _expand_sub_array_assigns(module: Module, decls: list, shapes: dict[str, list[int]], env: dict[str, int]) -> None:
    """Rewrite each assignment between sub-arrays (``m[0] = m[1];`` on ``reg
    m [0:1][0:2]``, an SV array slice; also with a whole one-dimensional
    array of the same shape on either side) as one assignment per element,
    in place: a procedural one becomes a ``begin ... end`` of them, a
    continuous one several continuous assigns. Elements pair up left to
    right, as IEEE 1800 7.6 has it (``[0:2]`` to ``[2:0]`` copies element 0
    into element 2). Other sub-array uses still raise in the caller."""
    import copy  # noqa: PLC0415

    from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
    from veriforge.model.statements import BlockingAssign, NonblockingAssign, SeqBlock  # noqa: PLC0415

    from .sv_functions import _replace_statements  # noqa: PLC0415

    dims = _array_dims(decls, env)

    def element_pairs(lhs: Expression, rhs: Expression) -> list[tuple[Expression, Expression]] | None:
        left, right = _array_operand(lhs, dims), _array_operand(rhs, dims)
        if left is None or right is None:
            return None
        # Only a sub-array of a multi-dimensional array needs this; whole
        # array to whole array is already supported.
        if not any(count and name in shapes for name, count in (left, right)):
            return None
        ldims, rdims = dims[left[0]][left[1] :], dims[right[0]][right[1] :]
        sizes = [abs(a - b) + 1 for a, b in ldims]
        if sizes != [abs(a - b) + 1 for a, b in rdims]:
            raise ValueError(f"array assignment between differently shaped arrays: {lhs!r} = {rhs!r}")
        pairs: list[tuple[Expression, Expression]] = []
        positions: list[list[int]] = [[]]
        for n in sizes:
            positions = [[*p, k] for p in positions for k in range(n)]
        for position in positions:
            sides: list[Expression] = []
            for base, side_dims in ((lhs, ldims), (rhs, rdims)):
                node = copy.deepcopy(base)
                for k, (first, last) in zip(position, side_dims, strict=True):
                    node = BitSelect(node, _index_literal(first + k if first <= last else first - k), loc=base.loc)
                sides.append(node)
            pairs.append((sides[0], sides[1]))
        return pairs

    replacements: dict[int, object] = {}
    roots: list[object] = [*module.always_blocks, *module.initial_blocks, *module.functions, *module.tasks]
    seen: set[int] = set()
    for root in roots:
        for node in iter_nodes(root, seen):
            if isinstance(node, (BlockingAssign, NonblockingAssign)):
                pairs = element_pairs(node.lhs, node.rhs)
                if pairs is not None:
                    replacements[id(node)] = SeqBlock(
                        [type(node)(lhs, rhs, loc=node.loc) for lhs, rhs in pairs], loc=node.loc
                    )
    if replacements:
        seen = set()
        for root in roots:
            _replace_statements(root, replacements, seen)
    assigns: list[ContinuousAssign] = []
    for assign in module.continuous_assigns:
        pairs = element_pairs(assign.lhs, assign.rhs)
        if pairs is None:
            assigns.append(assign)
            continue
        for lhs, rhs in pairs:
            each = copy.copy(assign)
            each.lhs, each.rhs = lhs, rhs
            assigns.append(each)
    module.continuous_assigns[:] = assigns


def flatten_unpacked_arrays(module: Module, record: dict[str, list[int]] | None = None) -> Module:
    """Rewrite multi-dimensional unpacked arrays (``reg [7:0] m [0:1][0:2]``)
    as one-dimensional ones (``m [0:5]``, row-major), in place, every
    ``m[i][j]`` becoming ``m[i * 3 + j]``. Runs after `lower_memory_bases`
    (every dimension then starts at 0).

    Every engine sized such a memory as the product of its dimensions but
    indexed only the first: ``m[i][j]`` read bit ``j`` of word ``i``.
    A sub-array access (``m[i]`` alone) raises NotImplementedError.
    """
    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    shapes: dict[str, list[int]] = {}
    decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        decls.extend([*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())])
    for decl in decls:
        unpacked = list(decl.dimensions)[getattr(decl, "packed_dim_count", 0) :]
        if len(unpacked) < 2:  # noqa: PLR2004
            continue
        sizes: list[int] = []
        for dim in unpacked:
            left, right = const_int(dim.msb, env), const_int(dim.lsb, env)
            if left is None or right is None or min(left, right) != 0:
                sizes = []
                break
            sizes.append(abs(left - right) + 1)
        if sizes:
            shapes[decl.name] = sizes
    if not shapes:
        return module
    _expand_sub_array_assigns(module, decls, shapes, env)

    # Count chain nodes per level: a sub-array access leaves a level-0 node
    # without a matching full-depth one.
    levels: dict[str, list[int]] = {name: [0] * len(sizes) for name, sizes in shapes.items()}

    def count(expr: Expression) -> None:  # (returns None: nothing replaced)
        if isinstance(expr, BitSelect):
            name, indices = _chain(expr)
            if name in levels and len(indices) <= len(levels[name]):
                levels[name][len(indices) - 1] += 1

    def visit(fn) -> None:
        seen: set[int] = set()
        for container in (
            module.always_blocks,
            module.initial_blocks,
            module.continuous_assigns,
            module.functions,
            module.tasks,
        ):
            for item in container:
                _rewrite(item, fn, seen)
        for decl in decls:
            if getattr(decl, "initial_value", None) is not None:
                _rewrite(decl, fn, seen)

    visit(count)
    partial = sorted(name for name in shapes if len(set(levels[name])) > 1)
    if partial:
        # (It used to be left unflattened, where every `m[i][j]` read bit j
        # of word i. Icarus doesn't support array slices either.)
        raise NotImplementedError(
            f"multi-dimensional array {partial[0]!r} is accessed as a sub-array "
            f"({partial[0]}[i] without every index); index every dimension"
        )
    flat = shapes

    made: set[int] = set()

    def lower(expr: Expression) -> Expression | None:
        if not isinstance(expr, BitSelect):
            return None
        # Post-order: in `z[1][2][3]` the inner `z[1][2]` is already `z[5]`;
        # without this the outer `z[5][3]` read as a 2-D access again.
        node: Expression = expr.target
        while isinstance(node, BitSelect):
            if id(node) in made:
                return None
            node = node.target
        name, indices = _chain(expr)
        sizes = flat.get(name) if name is not None else None
        if sizes is None or len(indices) != len(sizes):
            return None
        root: Expression = expr
        for _ in indices:
            root = root.target  # type: ignore[attr-defined]
        new = BitSelect(root, _flat_index(indices, sizes), loc=expr.loc)
        made.add(id(new))
        return new

    visit(lower)
    if record is not None:
        record.update(flat)  # name -> dimension sizes
    for decl in decls:
        shape = flat.get(decl.name)
        if shape is None:
            continue
        first = getattr(decl, "packed_dim_count", 0)
        total = 1
        for n in shape:
            total *= n
        decl.dimensions[first:] = [Range(_index_literal(0), _index_literal(total - 1))]
    return module


def _rebase_env(decls: list, bases: dict[str, list[int]], env: dict[str, int]) -> None:
    for decl in decls:
        lows = bases.get(decl.name)
        if lows is None:
            continue
        first = getattr(decl, "packed_dim_count", 0)
        for k, low in enumerate(lows):
            dim = decl.dimensions[first + k]
            left, right = const_int(dim.msb, env), const_int(dim.lsb, env)
            if left is None or right is None:
                continue
            decl.dimensions[first + k] = Range(_index_literal(left - low), _index_literal(right - low))


def lower_signed_indices(module: Module) -> Module:
    """Sign-extend every signed select index narrower than 32 bits to 32
    bits (``e`` -> ``e + 0``, with a signed 32-bit ``0``), in place.

    A negative index selects nothing: ``m[$signed(i[1:0])]`` with ``i = 3``
    (-1) reads x and writes nowhere (Icarus agrees). The engines took the
    index's bits at its own width -- 3 -- and read/wrote ``m[3]``. Sign
    extended to 32 bits it is far out of range, which every engine already
    handles. Runs first of the index passes (rebasing works modulo 2**32,
    and flattening's range checks need the truncated value).
    """
    from veriforge.semantics import expr_signed, expr_width  # noqa: PLC0415
    from veriforge.sim.sv_functions import _declarations  # noqa: PLC0415

    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls = _declarations(module, env)
    all_decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    signed_names = {d.name for d in all_decls if d.signed}
    signed_names |= {p.name for p in module.parameters if getattr(p, "signed", False)}
    func_signed = {f.name: bool(f.signed) for f in module.functions}

    def width_of(name: str) -> int:
        d = decls.get(name)
        return d[2] if d is not None else 32

    def widen(index: Expression, scope_signed: set[str]) -> Expression | None:
        try:
            width = expr_width(index, width_of, env)
        except (TypeError, ValueError):
            width = None
        if width is not None and width > 32:  # noqa: PLR2004
            # Only the low 32 bits count (Icarus and Verilator alike:
            # `m[40'h1_0000_0001]` is `m[1]`); every engine read a wider
            # index as out of range.
            value = _const_index(index)
            if value is not None:
                return _index_literal(value & 0xFFFFFFFF)
            return WidthCast(Literal(32, width=32), index)
        if isinstance(index, Literal):
            return None
        if not expr_signed(index, lambda n: n in scope_signed, lambda f: func_signed.get(f, False)):
            return None
        if width is not None and width >= 32:  # noqa: PLR2004
            return None
        return BinaryOp("+", index, Literal(0, signed=True, original_text="0"))

    def make_lower(scope_signed: set[str]):
        def lower(expr: Expression) -> Expression | None:
            if isinstance(expr, BitSelect):
                new = widen(expr.index, scope_signed)
                return None if new is None else BitSelect(expr.target, new, loc=expr.loc)
            if isinstance(expr, PartSelect):
                new = widen(expr.base, scope_signed)
                return None if new is None else PartSelect(expr.target, new, expr.width, expr.direction, loc=expr.loc)
            return None

        return lower

    seen: set[int] = set()
    lower = make_lower(signed_names)
    for container in (module.always_blocks, module.initial_blocks, module.continuous_assigns):
        for node in container:
            _rewrite(node, lower, seen)
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        local_decls = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        local_names = {d.name for d in local_decls}
        scope = (signed_names - local_names) | {d.name for d in local_decls if d.signed}
        _rewrite(tf, make_lower(scope), seen)
    return module


# cm:6b1e4f
def lower_case_item_widths(module: Module) -> Module:
    """Sign-extend a ``case`` statement's narrower expressions to the widest
    one's width (``W'(e)``), in place, where IEEE 1800-2017 12.5 makes them
    signed: when the case expression and every item are signed. A negative
    unsized constant item (``-2``) is sign-extended in any case, as ``===``
    extends it (Icarus alike). Every engine zero-extended them: ``case (v)
    3'sb100`` of a 3-bit ``v`` never matched a ``4'sb1100`` item."""
    from veriforge.semantics import expr_signed, expr_width, range_width  # noqa: PLC0415
    from veriforge.sim.sv_functions import _declarations  # noqa: PLC0415

    from .elaborate import _build_param_env, _negative_unsized, _resolved_param_literal_width  # noqa: PLC0415

    cases = [n for n in iter_nodes(module, set()) if isinstance(n, CaseStatement)]
    if not cases:
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    module_decls: list[Port | Net | Variable] = [*module.ports, *module.nets, *module.variables]
    widths = {name: d[2] for name, d in _declarations(module, env).items()}
    for param in module.parameters:
        width = _resolved_param_literal_width(param, env)  # type: ignore[arg-type]
        if width is not None and param.name not in widths:
            widths[param.name] = width
    signed_names = {d.name for d in module_decls if d.signed} | {p.name for p in module.parameters if p.signed}
    func_signed = {f.name: bool(f.signed) for f in module.functions}

    def lower(case: CaseStatement, scope_widths: dict[str, int], scope_signed: set[str]) -> None:
        exprs = [case.expression, *(v for item in case.items for v in item.values)]
        try:
            sizes = [expr_width(e, lambda n: scope_widths.get(n, 32), env) for e in exprs]
            signs = [expr_signed(e, lambda n: n in scope_signed, lambda f: func_signed.get(f, False)) for e in exprs]
        except (TypeError, ValueError, KeyError):
            return
        width = max(sizes)
        all_signed = all(signs)

        def widen(e: Expression, size: int, signed: bool) -> Expression:  # noqa: FBT001
            if size >= width or not signed or not (all_signed or _negative_unsized(e)):
                return e
            return WidthCast(_index_literal(width), e, loc=e.loc)

        case.expression = widen(case.expression, sizes[0], signs[0])
        k = 1
        for item in case.items:
            for i, value in enumerate(item.values):
                item.values[i] = widen(value, sizes[k], signs[k])
                k += 1

    seen: set[int] = set()
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        local_decls = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        local_names = {d.name for d in local_decls}
        scope_widths = {**widths, **{n: d[2] for n, d in _declarations(module, env, local_decls).items()}}
        scope_signed = (signed_names - local_names) | {d.name for d in local_decls if d.signed}
        if getattr(tf, "return_range", None) is not None:  # (a function's return variable)
            scope_widths[tf.name] = range_width(tf.return_range, env)  # type: ignore[union-attr]
            scope_signed = scope_signed | {tf.name} if getattr(tf, "signed", False) else scope_signed - {tf.name}
        for node in iter_nodes(tf, seen):
            if isinstance(node, CaseStatement):
                lower(node, scope_widths, scope_signed)
    for node in iter_nodes(module, seen):
        if isinstance(node, CaseStatement):
            lower(node, widths, signed_names)
    return module


_DISCARD = "__vf_discard"


def _select_bounds(lhs: Expression, widths: dict[str, int]) -> tuple[str, int, int] | None:
    """``(name, msb, lsb)`` of a constant range or part select of a plain
    vector in *widths*, in its ``[w-1:0]`` positions; None otherwise."""
    if not isinstance(lhs, (RangeSelect, PartSelect)):
        return None
    name = _name(lhs.target)
    if name is None or name not in widths:
        return None
    if isinstance(lhs, RangeSelect):
        msb, lsb = _const_index(lhs.msb), _const_index(lhs.lsb)
        return None if msb is None or lsb is None else (name, msb, lsb)
    base, width = _const_index(lhs.base), _const_index(lhs.width)
    if base is None or width is None or width < 1:
        return None
    return (name, base + width - 1, base) if lhs.direction == "+:" else (name, base, base - width + 1)


def _unknown_range(expr: object) -> bool:
    """Whether *expr* is a range select with an x/z bound (``a[7:'dx]``; a
    constant bound with an x/z literal in it, as `lower_ascending_ranges`
    rebases ``p[1'bx:1]`` of ``parameter [4:1] p`` to ``p[1'bx - 1:0]``)."""
    return isinstance(expr, RangeSelect) and any(
        isinstance(n, Literal) and (n.is_x or n.is_z) for b in (expr.msb, expr.lsb) for n in (b, *iter_nodes(b, set()))
    )


def _clip_write(stmt: object, widths: dict[str, int]) -> bool | None:
    """Clip *stmt*'s target in place when it is a constant select past its
    vector's ends: True if no bit is left (the statement does nothing; also
    for an x/z bound), False if clipped, None if not such a write."""
    lhs = getattr(stmt, "lhs", None)
    if _unknown_range(lhs) and getattr(stmt, "op", None) is None:
        return True
    bounds = _select_bounds(lhs, widths) if isinstance(lhs, (RangeSelect, PartSelect)) else None
    if bounds is None or lhs is None or getattr(stmt, "op", None) is not None:
        return None
    name, msb, lsb = bounds
    width = widths[name]
    if lsb >= 0 and msb < width:
        return None
    lo, hi = max(lsb, 0), min(msb, width - 1)
    if lo > hi:
        return True
    rhs: Expression = WidthCast(_index_literal(msb - lsb + 1), stmt.rhs)  # type: ignore[attr-defined]
    if lo > lsb:
        rhs = BinaryOp(">>", rhs, _index_literal(lo - lsb))
    stmt.lhs = RangeSelect(lhs.target, _index_literal(hi), _index_literal(lo), loc=lhs.loc)  # type: ignore[attr-defined]
    stmt.rhs = rhs  # type: ignore[attr-defined]
    return False


def _vector_widths(decls: list, env: dict[str, int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for decl in decls:
        width = getattr(decl, "width", None)
        if width is None or getattr(decl, "packed_dim_count", 0) > 1 or getattr(decl, "dimensions", None):
            continue
        msb, lsb = const_int(width.msb, env), const_int(width.lsb, env)
        if msb is not None and lsb == 0 and msb >= 0:
            out[decl.name] = msb + 1
    return out


# cm:7c2e90
def clip_out_of_range_writes(module: Module) -> Module:
    """Write only the bits inside the vector for a constant range or part
    select reaching past either end of it (IEEE 1800-2017 11.5.1: such
    bits are not written), in place: ``w[3:0] = e`` of ``reg [2:1] w``
    (``w[2:-1]`` of ``[1:0]`` after `lower_ascending_ranges`) becomes
    ``w[1:0] = 4'(e) >> 1``, the RHS still evaluated at the whole select's
    width; a select entirely outside writes nothing, its RHS still
    evaluated into a hidden 1-bit `__vf_discard` (an `always @*` stays
    sensitive to it; a continuous assign is dropped). Runs after `lower_ascending_ranges`,
    whose rebasing gives such selects negative bounds: every engine read
    them as huge unsigned numbers (vm, vm-fast: a negative-width resize or
    an overflow at setup; compiled: a negative shift count, or a mask
    literal of thousands of digits; ivtest br_gh531).

    A range select with an x/z bound (``a[7:'dx]``, IEEE 1364-2005 5.2.1)
    writes nothing, as above, and reads as x -- an unsized ``'bx``, x in
    every bit of its context (Icarus; the engines read ``000x``, and vm and
    compiled failed at setup on the bound; ivtest pr2434688)."""
    from .elaborate import _build_param_env  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    module_decls = [*module.ports, *module.nets, *module.variables]
    widths = _vector_widths(module_decls, env)

    def clip_in(root: object, scope: dict[str, int]) -> bool:
        """Clip the writes below *root*; whether one was entirely outside
        (now a write of `_DISCARD`)."""
        discarded = False

        def clip(stmt: object) -> object:
            nonlocal discarded
            if not isinstance(stmt, Statement) or not _clip_write(stmt, scope):
                return stmt
            discarded = True
            return BlockingAssign(Identifier(_DISCARD), stmt.rhs, loc=stmt.loc)  # type: ignore[attr-defined]

        if not scope:
            return False
        for node in list(iter_nodes(root, set())):
            for klass in type(node).__mro__:
                for slot in getattr(klass, "__slots__", ()):
                    value = getattr(node, slot, None)
                    if isinstance(value, Statement):
                        setattr(node, slot, clip(value))
                    elif isinstance(value, list):
                        value[:] = [clip(s) for s in value]
        return discarded

    def discard_variable() -> Variable:
        return Variable(_DISCARD, kind=VariableKind.REG)

    clipped = [clip_in(block, widths) for block in (*module.always_blocks, *module.initial_blocks)]
    if any(clipped) and all(v.name != _DISCARD for v in module.variables):
        module.variables.append(discard_variable())
    module.continuous_assigns[:] = [a for a in module.continuous_assigns if not _clip_write(a, widths)]
    tfs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for tf in tfs:
        local = [*tf.ports, *getattr(tf, "locals", ()), *getattr(tf, "local_vars", ())]
        scope = {k: v for k, v in widths.items() if k not in {d.name for d in local} and k != tf.name}
        scope.update(_vector_widths(local, env))
        ret = getattr(tf, "return_range", None)
        if ret is not None:
            scope.update(_vector_widths([_ReturnVariable(tf.name, ret)], env))
        if clip_in(tf, scope) and all(v.name != _DISCARD for v in tf.locals):
            tf.locals.append(discard_variable())

    def unknown_read(expr: Expression) -> Expression | None:
        if not _unknown_range(expr):
            return None
        return Literal("x", width=None, base="b", is_x=True, original_text="'bx", loc=expr.loc)

    _rewrite(module, unknown_read, set())
    return module
