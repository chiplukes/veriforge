"""Nets with several continuous drivers, resolved for every engine.

Each engine used to write a continuous assignment's target bits whenever the
assignment ran, so of two drivers of one bit the last one to run won -- an
answer that depended on source and event order, and that differed between
engines (``ivltests/br_gh307.v``: a child's partly driven output port plus a
parent's own ``assign`` of the same wire). A net's value is the resolution of
all of its drivers (IEEE 1364-2005 7.10, IEEE 1800-2017 6.6.1).

:func:`resolve_net_drivers` rewrites the flattened module before the engines
see it, so all four agree. A driver's z is found in the source (operators
would turn a run-time z into x on the way):

- a z digit of a literal (``4'b10zz``, ``'z``), also inside a concatenation;
- the tri-state idiom ``c ? e : 'z`` (or ``c ? 'z : e``): the driver is on
  while the condition holds;
- a bit taken from a net that nothing drives (a child's output port bit the
  child never assigns, a parent wire bit no one drives), found transitively.

A bit with drivers on more than one assignment (z-only ones included) is
resolved: bits driven by one driver take its value, bits driven by several
the agreed value or x (``wand``/``triand``: AND, ``wor``/``trior``: OR),
undriven bits z (``tri0``: 0, ``tri1``: 1), picked bit by bit with a ``?:``
so the z survives (above 256 bits, x). :func:`start_nets_floating` starts
every net at z, so a bit nothing drives reads z. An ``inout`` port connection --
the pair ``assign child = parent; assign parent = child`` flattening makes --
is an alias: both sides are one net, with the drivers of each.

Each statically conflicting bit (two drivers that are both always on, of a
net that doesn't resolve by AND/OR) is returned as a :class:`DriverConflict`;
the simulator logs them as warnings, since such a net fails in synthesis.

Not modeled: a z computed at run time from no source-level z (``a & 'z``
read through a variable), strengths, and nets with a procedural writer
(``force``), a select with a variable index, or a target the pass can't
place bit by bit; those keep the old last-writer behavior.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    Identifier,
    Literal,
    PartSelect,
    Range,
    RangeSelect,
    Replication,
    TernaryOp,
    UnaryOp,
)
from veriforge.model.nets import Net, NetKind
from veriforge.model.statements import ProceduralContinuousAssign
from veriforge.model.variables import Variable, VariableKind
from veriforge.semantics import const_int, expr_width

if TYPE_CHECKING:
    from veriforge.model.design import Module

Bit = tuple[str, int]

_AND_KINDS = frozenset({NetKind.WAND, NetKind.TRIAND})
_OR_KINDS = frozenset({NetKind.WOR, NetKind.TRIOR})
_PULL_KINDS = {NetKind.TRI0: 0, NetKind.TRI1: 1}
_SKIP_KINDS = frozenset({NetKind.SUPPLY0, NetKind.SUPPLY1, NetKind.TRIREG})
_BITS_PER_DIGIT = {"b": 1, "o": 3, "h": 4}
_UNSIZED_WIDTH = 32
_MAX_KNOWN_MASK = 256
_LITERAL = re.compile(r"(\d*)'s?([bodh])([0-9a-fxz?]+)")
PORT_OUTPUT_ATTR = "__vf_port_output"
"""Marks flattening's ``assign parent = child.port;`` for an output port: a
port connection makes one net of both sides (when the child's side can be
z, `resolve_net_drivers` aliases them)."""
GATE_OUTPUT_ATTR = "__vf_gate_output"
"""Marks a gate primitive's ``assign`` (`lower_gate_primitives`): its unknown
bits are a driven x even when it reads a variable -- a gate never passes a
z through (``buf`` of z is x)."""
PULL_SOURCES = {"__vf_pull0": 0, "__vf_pull1": 1}
"""The right-hand sides of a ``pulldown``/``pullup`` (`lower_gate_primitives`'s
``assign net = __vf_pull1;``): not drivers, the value of the net's bits while
every driver is off."""


@dataclass
class DriverConflict:  # cm:7d2e91
    """Bits of *signal* that more than one always-on driver drives."""

    signal: str
    bits: list[int]
    drivers: list[str] = field(default_factory=list)
    """Each driver, as its source text (``assign w = u1.o;``)."""

    def message(self) -> str:
        from veriforge.analysis.multi_driver import bits_text  # noqa: PLC0415

        bits = bits_text(self.bits)
        return f"'{self.signal}'{bits} has {len(self.drivers)} conflicting drivers: " + "; ".join(self.drivers)


@dataclass
class _Driver:
    """One continuous assignment, bit by bit (index 0: its LSB)."""

    index: int
    assign: ContinuousAssign
    targets: list[Bit] | None
    sources: list[Bit | None]
    static_z: list[bool]
    enable: Expression | None = None
    """The tri-state idiom's condition (``c`` of ``c ? e : 'z``), or None."""
    alias: bool = False
    from_variable: bool = False
    """Its value is a variable's bits (``assign bus = drv;``): it drives
    only its bits that aren't z."""


def resolve_net_drivers(module: Module) -> list[DriverConflict]:  # cm:3b6f0d
    """Resolve every bit with several continuous drivers in *module* (flat,
    ranges ``[w-1:0]``), in place; return the static conflicts. See the
    module docstring."""
    pulls = [ca for ca in module.continuous_assigns if pull_value(ca) is not None]
    if pulls:
        module.continuous_assigns[:] = [ca for ca in module.continuous_assigns if pull_value(ca) is None]
    # (A tri0/tri1 or pulled net resolves with one driver or none: undriven,
    # it reads 0/1 -- it read x.)
    if (
        len(module.continuous_assigns) < 2  # noqa: PLR2004
        and not pulls
        and not any(n.kind in _PULL_KINDS for n in module.nets)
    ):
        return []
    from .elaborate import _build_param_env, _build_struct_env, resolve_struct_access  # noqa: PLC0415
    from .sv_functions import _declarations, iter_nodes  # noqa: PLC0415

    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls = _declarations(module, env)
    kinds: dict[str, NetKind | None] = {v.name: None for v in module.variables}
    kinds.update({n.name: n.kind for n in module.nets})
    widths: dict[str, int] = {}
    declared: list[Net | Variable] = [*module.nets, *module.variables]
    for decl in declared:
        info = decls.get(decl.name)
        kind = kinds.get(decl.name)
        if (
            info is not None
            and info[1] == 0
            and len(info[0]) == 1
            and getattr(decl, "data_type", None) != "real"
            and str(getattr(decl.kind, "value", "")) not in ("real", "realtime", "event", "string")
            and (kind is None or kind not in _SKIP_KINDS)
        ):
            widths[decl.name] = info[2]
    # (Driven from outside, by the test bench.)
    for port in module.ports:
        if port.direction.name != "OUTPUT":
            widths.pop(port.name, None)
    names = {*kinds, *(p.name for p in module.ports)}
    for name in list(widths):
        if f"__vf_forceval_{name}" in names:
            widths.pop(name)
    _, struct_signals = _build_struct_env(module)
    procedural = _procedural_targets(module, iter_nodes, lambda n: _base_name(n, names, struct_signals))
    for name in procedural:
        widths.pop(name, None)

    def width_of(name: str) -> int:
        info = decls.get(name)
        if info is not None:
            return info[2]
        hit = resolve_struct_access(name, struct_signals, dict.fromkeys(names))
        return hit[2] if hit is not None else 1

    def bits_of(expr: Expression) -> list[Bit] | None:
        return _expr_bits(expr, widths, env, lambda n: resolve_struct_access(n, struct_signals, dict.fromkeys(names)))

    # A signal some assignment writes in a way the pass can't place bit by
    # bit (a variable index) keeps its old behavior; so does what that
    # leaves unplaceable in turn.
    changed = True
    while changed:
        changed = False
        for ca in module.continuous_assigns:
            if bits_of(ca.lhs) is not None:
                continue
            for node in ca.lhs.walk():
                target_name = _base_name(node, names, struct_signals) if isinstance(node, Identifier) else None
                if target_name is not None and target_name in widths:
                    del widths[target_name]
                    changed = True

    drivers = [_driver(i, ca, bits_of, width_of, env) for i, ca in enumerate(module.continuous_assigns)]
    variables = {v.name for v in module.variables}
    for drv in drivers:
        drv.from_variable = GATE_OUTPUT_ATTR not in drv.assign.attributes and _reads_variables(
            drv.assign.rhs, variables, env
        )
    _mark_aliases(drivers)
    pulled_bits = {bit for ca in pulls for bit in bits_of(ca.lhs) or [] if bit is not None}
    _collapse_output_ports(drivers, kinds, pulled_bits)

    # Union-find over bits: an alias makes its two sides one net.
    parent: dict[Bit, Bit] = {}

    def find(bit: Bit) -> Bit:
        parent.setdefault(bit, bit)
        while parent[bit] != bit:
            parent[bit] = parent[parent[bit]]
            bit = parent[bit]
        return bit

    for drv in drivers:
        if drv.alias and drv.targets is not None:
            for a, b in zip(drv.targets, drv.sources, strict=True):
                if b is not None:
                    parent[find(a)] = find(b)

    # Drivers of each net (class root).
    class_drivers: dict[Bit, list[tuple[int, int]]] = {}
    for drv in drivers:
        if drv.alias or drv.targets is None:
            continue
        for k, bit in enumerate(drv.targets):
            class_drivers.setdefault(find(bit), []).append((drv.index, k))

    members: dict[Bit, list[Bit]] = {}
    for bit in list(parent):
        members.setdefault(find(bit), []).append(bit)
    for root in class_drivers:
        members.setdefault(root, [root])

    # Each pulled bit's net (class root): its value while undriven.
    pulled: dict[Bit, str] = {}
    for ca in pulls:
        for bit in bits_of(ca.lhs) or []:
            if bit is not None and bit[0] in widths:
                root, value = find(bit), str(pull_value(ca))
                pulled[root] = value if pulled.get(root, value) == value else "x"  # (pulled both ways)
    for root in pulled:
        members.setdefault(root, [root])

    _, src_floating = _floating_classes(drivers, class_drivers, members, kinds, find, widths, pulled)

    def driver_is_z(index: int, k: int) -> bool:
        drv = drivers[index]
        return drv.static_z[k] or src_floating(drv.sources[k])

    # Nets to resolve, then every net sharing an assignment with one of them.
    # (A tri0/tri1 bit reads 0/1 when nothing drives it.)
    seeds = [root for root, ds in class_drivers.items() if len(ds) > 1]
    # (An inout connection: the pair of assignments is a loop that keeps a
    # stale value once either side has a driver of its own; and of
    # different widths, the extra bits are undriven.)
    seeds += [find(bit) for drv in drivers if drv.alias for bit in drv.targets or []]
    seeds += [find((name, i)) for name, w in widths.items() if kinds.get(name) in _PULL_KINDS for i in range(w)]
    seeds += list(pulled)
    for root in seeds:
        members.setdefault(root, [root])
    conflicts: list[DriverConflict] = []
    resolved: set[int] = set()
    out_assigns: list[ContinuousAssign] = []
    new_nets: list[Net | Variable] = []
    done: set[Bit] = set()
    counter = [0]
    used_names = set(names)

    def fresh(stem: str) -> str:
        while True:
            name = f"__vf_{stem}{counter[0]}"
            counter[0] += 1
            if name not in used_names:
                used_names.add(name)
                return name

    for seed in seeds:
        if seed in done:
            continue
        component, assigns = _component(seed, drivers, class_drivers, find)
        done |= component
        resolved |= assigns
        _generate(
            component,
            sorted(assigns),
            drivers,
            class_drivers,
            members,
            kinds,
            widths,
            driver_is_z,
            fresh,
            out_assigns,
            new_nets,
            lambda e: _layout_name(e, struct_signals),
            pulled,
        )
        conflicts.extend(_conflicts(component, drivers, class_drivers, members, kinds, driver_is_z))

    if resolved or out_assigns:  # (a tri0/tri1 net with no driver replaces no assignment)
        module.continuous_assigns[:] = [
            ca for i, ca in enumerate(module.continuous_assigns) if i not in resolved
        ] + out_assigns
        module.nets.extend(n for n in new_nets if isinstance(n, Net))
        module.variables.extend(v for v in new_nets if isinstance(v, Variable))
    return conflicts


# ---------------------------------------------------------------------------
# Bits of an expression
# ---------------------------------------------------------------------------


def _expr_bits(
    expr: Expression,
    widths: dict[str, int],
    env: dict[str, int],
    struct_access: Callable[[str], tuple[str, int, int] | None],
) -> list[Bit] | None:
    """The bits *expr* names, LSB first, when every one is a constant bit of
    a resolvable signal; else None."""
    if isinstance(expr, Identifier):
        name = _full_name(expr)
        if name is None:
            return None
        if name in widths:
            return [(name, i) for i in range(widths[name])]
        hit = struct_access(name)
        if hit is None or hit[0] not in widths:
            return None
        base, offset, width = hit
        return [(base, offset + i) for i in range(width)]
    if isinstance(expr, Concatenation):
        out: list[Bit] = []
        for part in reversed(expr.parts):
            bits = _expr_bits(part, widths, env, struct_access)
            if bits is None:
                return None
            out.extend(bits)
        return out
    if isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        inner = _expr_bits(expr.target, widths, env, struct_access)
        if inner is None:
            return None
        if isinstance(expr, BitSelect):
            lo = hi = const_int(expr.index, env)
        elif isinstance(expr, RangeSelect):
            hi, lo = const_int(expr.msb, env), const_int(expr.lsb, env)
        else:
            start, size = const_int(expr.base, env), const_int(expr.width, env)
            if start is None or size is None:
                return None
            lo, hi = (start, start + size - 1) if expr.direction == "+:" else (start - size + 1, start)
        if lo is None or hi is None or not 0 <= lo <= hi < len(inner):
            return None
        return inner[lo : hi + 1]
    return None


def _layout_name(expr: Expression, struct_signals) -> str | None:
    """The struct type of a whole-signal target, if it has one."""
    name = _full_name(expr) if isinstance(expr, Identifier) else None
    layout = struct_signals.get(name) if name is not None else None
    return layout.name if layout is not None else None


def _full_name(node: Identifier) -> str | None:
    """``a.b.c`` for a struct member path (kept as a hierarchy), None for ``p::x``."""
    if not node.hierarchy:
        return node.name
    if node.package_scoped:
        return None
    return ".".join([*node.hierarchy, node.name])


def _base_name(node: Expression, names: set[str], struct_signals) -> str | None:
    """The signal an assignment target writes (a struct member's base)."""
    from .elaborate import resolve_struct_access  # noqa: PLC0415

    while isinstance(node, (BitSelect, RangeSelect, PartSelect)):
        node = node.target
    if not isinstance(node, Identifier):
        return None
    name = _full_name(node)
    if name is None or name in names:
        return name
    hit = resolve_struct_access(name, struct_signals, dict.fromkeys(names))
    return hit[0] if hit is not None else name


def _procedural_targets(module: Module, iter_nodes, base_name) -> set[str]:
    """Signals some statement writes. A ``force`` or ``release`` doesn't
    count: it applies to nets."""
    out: set[str] = set()
    roots = [*module.always_blocks, *module.initial_blocks, *module.functions, *module.tasks]
    seen: set[int] = set()
    for root in roots:
        for node in iter_nodes(root, seen):
            if isinstance(node, ProceduralContinuousAssign) and node.kind in ("force", "release"):
                continue
            lhs = getattr(node, "lhs", None)
            if isinstance(lhs, Expression):
                for target in lhs.parts if isinstance(lhs, Concatenation) else [lhs]:
                    name = base_name(target)
                    if name is not None:
                        out.add(name)
    return out


# ---------------------------------------------------------------------------
# Drivers
# ---------------------------------------------------------------------------


def _reads_variables(expr: Expression, variables: set[str], env) -> bool:
    """*expr* is bits of variables only: names, constant selects, concatenations."""
    if isinstance(expr, Identifier):
        name = _full_name(expr)
        return name is not None and (name in variables or name.split(".", 1)[0] in variables)
    if isinstance(expr, Concatenation):
        return all(_reads_variables(part, variables, env) for part in expr.parts)
    if isinstance(expr, BitSelect):
        return const_int(expr.index, env) is not None and _reads_variables(expr.target, variables, env)
    if isinstance(expr, RangeSelect):
        return (
            const_int(expr.msb, env) is not None
            and const_int(expr.lsb, env) is not None
            and _reads_variables(expr.target, variables, env)
        )
    return False


def _driver(index: int, ca: ContinuousAssign, bits_of, width_of, env) -> _Driver:
    targets = bits_of(ca.lhs)
    width = len(targets) if targets is not None else 0
    rhs = ca.rhs
    enable: Expression | None = None
    static = 0
    if width:
        static, enable = _z_shape(rhs, width, width_of, env)
    sources: list[Bit | None] = [None] * width
    src_bits = bits_of(rhs) if width else None
    if src_bits is not None:
        for k in range(min(width, len(src_bits))):
            sources[k] = src_bits[k]
    return _Driver(
        index=index,
        assign=ca,
        targets=targets,
        sources=sources,
        static_z=[bool(static >> k & 1) for k in range(width)],
        enable=enable,
    )


def _z_shape(rhs: Expression, width: int, width_of, env) -> tuple[int, Expression | None]:
    """(*rhs*'s always-z bits, the tri-state enable or None). Nested, the
    enables of each level combine: ``n ? 'z : d ? 'z : b`` is enabled by
    ``!n && !d`` (it took the inner ternary for a driven x, ivtest
    br_gh315's 74245)."""
    full = (1 << width) - 1
    if isinstance(rhs, TernaryOp):
        on_true = _z_mask(rhs.true_expr, width, width_of, env)
        on_false = _z_mask(rhs.false_expr, width, width_of, env)
        if on_false == full and on_true != full:
            return _and_enable(copy.deepcopy(rhs.condition), rhs.true_expr, width, width_of, env)
        if on_true == full and on_false != full:
            return _and_enable(UnaryOp("!", copy.deepcopy(rhs.condition)), rhs.false_expr, width, width_of, env)
        return on_true & on_false, None
    return _z_mask(rhs, width, width_of, env), None


def _and_enable(cond: Expression, data: Expression, width: int, width_of, env) -> tuple[int, Expression]:
    """*data*'s z shape, enabled by *cond* as well (`_z_shape`)."""
    static, inner = _z_shape(data, width, width_of, env)
    return static, cond if inner is None else BinaryOp("&&", cond, inner)


def _z_mask(expr: Expression, width: int, width_of, env) -> int:
    """Bits of *expr* (at *width*, LSB first) that are always z."""
    full = (1 << width) - 1
    if isinstance(expr, Literal):
        return _literal_z(expr, width) & full
    if isinstance(expr, Concatenation):
        mask, shift = 0, 0
        for part in reversed(expr.parts):
            part_width = expr_width(part, width_of, env)
            mask |= _z_mask(part, part_width, width_of, env) << shift
            shift += part_width
        return mask & full
    if isinstance(expr, Replication):
        count = const_int(expr.count, env)
        part_width = expr_width(expr.value, width_of, env)
        if count is None or count <= 0:
            return 0
        one = _z_mask(expr.value, part_width, width_of, env)
        return sum(one << (i * part_width) for i in range(count)) & full
    if isinstance(expr, TernaryOp):
        return _z_mask(expr.true_expr, width, width_of, env) & _z_mask(expr.false_expr, width, width_of, env)
    return 0


def _literal_z(lit: Literal, width: int) -> int:
    """The z bits of a literal, extended to *width* (its leading z extends
    within the literal's size; beyond it, an unsized one's fills)."""
    text = lit.original_text.replace("_", "").replace(" ", "").lower()
    if text in ("'z", "'?"):
        return (1 << width) - 1
    match = _LITERAL.fullmatch(text)
    if match is None:
        return ((1 << (lit.width or width)) - 1) if lit.is_z else 0
    size_text, radix, digits = match.groups()
    size = int(size_text) if size_text else _UNSIZED_WIDTH
    if radix == "d":
        return (1 << size) - 1 if digits in ("z", "?") else 0
    per = _BITS_PER_DIGIT[radix]
    mask = 0
    for digit in digits:
        mask = mask << per | ((1 << per) - 1 if digit in "z?" else 0)
    count = len(digits) * per
    if digits[0] in "z?" and size > count:
        mask |= ((1 << size) - 1) ^ ((1 << count) - 1)
    mask &= (1 << size) - 1
    if not size_text and digits[0] in "z?" and width > size:
        mask |= ((1 << width) - 1) ^ ((1 << size) - 1)
    return mask


def _mark_aliases(drivers: list[_Driver]) -> None:
    """``assign a = b;`` with ``assign b = a;`` (an inout connection): alias.
    Of different widths (``.io(narrow)``), the bits both cover are one net;
    the wider side's other bits are left unconnected (undriven: z), as a
    port is, rather than driven with the other side's zero extension."""

    def covered(drv: _Driver) -> int:
        n = 0
        while n < len(drv.sources) and drv.sources[n] is not None:
            n += 1
        return n if all(src is None for src in drv.sources[n:]) else 0

    by_first: dict[tuple[Bit, Bit], list[_Driver]] = {}
    for drv in drivers:
        if not drv.targets or not covered(drv):
            continue
        first_src = drv.sources[0]
        assert first_src is not None
        targets = drv.targets
        for mirror in by_first.get((first_src, targets[0]), []):
            n = min(covered(drv), covered(mirror))
            back = mirror.targets or []
            if mirror.alias or any(targets[k] != mirror.sources[k] or drv.sources[k] != back[k] for k in range(n)):
                continue
            mirror.alias = drv.alias = True
            break
        else:
            by_first.setdefault((drv.targets[0], first_src), []).append(drv)


def _collapse_output_ports(drivers: list[_Driver], kinds, pulled_bits: set[Bit]) -> None:
    """An output port connection (`PORT_OUTPUT_ATTR`) whose child side can be
    z -- a tri-state or z driver, a pull, or another such port -- aliases the
    two nets, as a port collapses them: as a copy it drove the parent's net
    with x while the child's driver was off, so a ``pulldown`` on the parent
    net never showed (ivtest br_gh316a). Other connections stay copies."""
    can_be_z: set[Bit] = set(pulled_bits)
    pull_names = {name for name, kind in kinds.items() if kind in _PULL_KINDS}
    for drv in drivers:
        if drv.targets and (drv.enable is not None or any(drv.static_z)):
            can_be_z.update(drv.targets)
    candidates = [
        drv
        for drv in drivers
        if not drv.alias
        and PORT_OUTPUT_ATTR in drv.assign.attributes
        and drv.targets
        and len(drv.sources) == len(drv.targets)
        and all(src is not None and kinds.get(src[0]) is not None for src in drv.sources)
        and all(kinds.get(bit[0]) is not None for bit in drv.targets)
    ]
    changed = True
    while changed:
        changed = False
        for drv in candidates:
            if drv.alias:
                continue
            sources = [src for src in drv.sources if src is not None]
            if any(src in can_be_z or src[0] in pull_names for src in sources) or any(
                bit in can_be_z or bit[0] in pull_names for bit in drv.targets or []
            ):
                drv.alias = True
                can_be_z.update(drv.targets or [])
                can_be_z.update(sources)
                changed = True


def _floating_classes(  # noqa: PLR0913
    drivers, class_drivers, members, kinds, find, widths, pulled
) -> tuple[set[Bit], Callable]:
    """Nets (class roots) every driver of which is z, found to a fixed point:
    a bit read from a floating net is z too. A variable's undriven bit is x;
    a pulled one's (``tri0``/``tri1``, ``pullup``) its pull."""
    floating: set[Bit] = set()

    def all_net(root: Bit) -> bool:
        if root in pulled:
            return False
        return all(
            kinds.get(name) is not None and kinds.get(name) not in _PULL_KINDS for name, _ in members.get(root, [root])
        )

    for root in members:
        if not class_drivers.get(root) and all_net(root):
            floating.add(root)

    def src_floating(src: Bit | None) -> bool:
        if src is None or src[0] not in widths:
            return False
        root = find(src)
        return root in floating or (not class_drivers.get(root) and all_net(root))

    changed = True
    while changed:
        changed = False
        for root, ds in class_drivers.items():
            if root in floating or not all_net(root):
                continue
            if all(drivers[i].static_z[k] or src_floating(drivers[i].sources[k]) for i, k in ds):
                floating.add(root)
                changed = True
    return floating, src_floating


def _component(seed, drivers, class_drivers, find) -> tuple[set[Bit], set[int]]:
    """The nets and assignments reachable from *seed* through shared
    assignments (an assignment rewritten is rewritten whole)."""
    classes: set[Bit] = set()
    assigns: set[int] = set()
    stack = [seed]
    alias_by_class: dict[Bit, list[int]] = {}
    for drv in drivers:
        if drv.alias and drv.targets is not None:
            for bit in drv.targets:
                alias_by_class.setdefault(find(bit), []).append(drv.index)
    while stack:
        root = stack.pop()
        if root in classes:
            continue
        classes.add(root)
        for index in [i for i, _ in class_drivers.get(root, [])] + alias_by_class.get(root, []):
            if index in assigns:
                continue
            assigns.add(index)
            drv = drivers[index]
            for bit in drv.targets or []:
                stack.append(find(bit))
            if drv.alias:
                for src in drv.sources:
                    if src is not None:
                        stack.append(find(src))
    return classes, assigns


# ---------------------------------------------------------------------------
# Rewriting
# ---------------------------------------------------------------------------


def _ident(name: str) -> Identifier:
    return Identifier(name)


def _literal(bits: str) -> Literal:
    """A sized binary literal from MSB-first digits."""
    return Literal(bits, width=len(bits), base="b", original_text=f"{len(bits)}'b{bits}")


def _select(name: str, hi: int, lo: int, width: int) -> Expression:
    if lo == 0 and hi == width - 1:
        return _ident(name)
    if hi == lo:
        return BitSelect(_ident(name), Literal(lo, width=32))
    return RangeSelect(_ident(name), Literal(hi, width=32), Literal(lo, width=32))


def _concat(pieces: list[Expression]) -> Expression:
    return pieces[0] if len(pieces) == 1 else Concatenation(pieces)


def _place(width: int, bit_map: dict[int, tuple[str, int, int] | str]) -> Expression:
    """An expression of *width* bits: bit b is ``name[k]`` for bit_map[b] =
    (name, k, name's width), a literal digit for a str, else 0 (runs of
    consecutive bits are merged)."""
    pieces: list[Expression] = []
    b = width - 1
    while b >= 0:
        item = bit_map.get(b, "0")
        if isinstance(item, str):
            digits = ""
            while b >= 0 and isinstance(bit_map.get(b, "0"), str):
                digits += str(bit_map.get(b, "0"))
                b -= 1
            pieces.append(_literal(digits))
            continue
        name, k, name_width = item
        hi = lo = k
        b -= 1
        while b >= 0:
            nxt = bit_map.get(b)
            if not (isinstance(nxt, tuple) and nxt[0] == name and nxt[1] == lo - 1):
                break
            lo -= 1
            b -= 1
        pieces.append(_select(name, hi, lo, name_width))
    return _concat(pieces)


def _assign_runs(out: list[ContinuousAssign], target: str, target_width: int, bit_map: dict[int, tuple[str, int, int]]):
    """``assign target[hi:lo] = source[...]`` for each run of consecutive bits."""
    bits = sorted(bit_map, reverse=True)
    i = 0
    while i < len(bits):
        hi = bits[i]
        name, k, name_width = bit_map[hi]
        lo, k_lo = hi, k
        while i + 1 < len(bits) and bits[i + 1] == lo - 1 and bit_map[bits[i + 1]][:2] == (name, k_lo - 1):
            i += 1
            lo -= 1
            k_lo -= 1
        i += 1
        out.append(ContinuousAssign(_select(target, hi, lo, target_width), _select(name, k, k_lo, name_width)))


def _rep(bits: list[Bit]) -> Bit:
    """The bit standing for an aliased net: the outermost (fewest
    hierarchy levels), then by name."""
    return min(bits, key=lambda b: (b[0].count("."), b[0].startswith("__vf_"), b[0], b[1]))


def _generate(  # noqa: PLR0913
    component: set[Bit],
    assigns: list[int],
    drivers: list[_Driver],
    class_drivers,
    members,
    kinds,
    widths,
    driver_is_z,
    fresh,
    out: list[ContinuousAssign],
    new_nets: list[Net | Variable],
    layout_name: Callable[[Expression], str | None],
    pulled: dict[Bit, str],
) -> None:
    """Assignments computing each net of *component* from all its drivers
    (an undriven bit: its pull, *pulled* or the net kind's, else x)."""

    def net(name: str, width: int, type_name: str | None = None) -> Identifier:
        rng = Range(Literal(width - 1, width=32), Literal(0, width=32))
        if type_name is None:
            new_nets.append(Net(name, NetKind.WIRE, width=rng))
        else:
            # (Of the target's struct type: the engines give a child's port
            # net its layout through the assignments connecting it.)
            new_nets.append(Variable(name, VariableKind.LOGIC, width=rng, type_name=type_name))
        return _ident(name)

    # Each driver's value (and, for the tri-state idiom, its enable) as a net.
    value_of: dict[int, str] = {}
    enable_of: dict[int, str] = {}
    for index in assigns:
        drv = drivers[index]
        if drv.alias or drv.targets is None:
            continue
        width = len(drv.targets)
        value_of[index] = fresh("ndv")
        holder = net(value_of[index], width, layout_name(drv.assign.lhs))
        out.append(ContinuousAssign(holder, drv.assign.rhs, loc=drv.assign.loc))
        mask = "".join("0" if driver_is_z(index, k) else "1" for k in reversed(range(width)))
        if drv.enable is not None:
            enable_of[index] = fresh("nde")
            out.append(
                ContinuousAssign(
                    net(enable_of[index], width),
                    TernaryOp(drv.enable, _literal(mask), _literal("0" * width)),
                )
            )
        elif drv.from_variable and width <= _MAX_KNOWN_MASK:
            # (A test bench's `reg [7:0] drv = 'z; assign bus = drv;`: on
            # where its bit isn't z; an x bit is a driven x.)
            enable_of[index] = fresh("nde")
            known = Concatenation(
                [
                    BinaryOp("!==", BitSelect(_ident(value_of[index]), Literal(k, width=32)), _literal("z"))
                    for k in reversed(range(width))
                ]
            )
            out.append(ContinuousAssign(net(enable_of[index], width), BinaryOp("&", known, _literal(mask))))

    reps = {root: _rep(members.get(root, [root])) for root in component}
    by_signal: dict[str, list[Bit]] = {}
    for root, rep in reps.items():
        by_signal.setdefault(rep[0], []).append(root)

    for signal in sorted(by_signal):
        width = widths[signal]
        roots = by_signal[signal]
        values: dict[int, dict[int, tuple[str, int, int] | str]] = {}
        enables: dict[int, dict[int, tuple[str, int, int] | str]] = {}
        for root in roots:
            b = reps[root][1]
            for index, k in class_drivers.get(root, []):
                drv_width = len(drivers[index].targets or [])
                values.setdefault(index, {}).setdefault(b, (value_of[index], k, drv_width))
                if driver_is_z(index, k):
                    enables.setdefault(index, {})[b] = "0"
                elif index in enable_of:
                    enables.setdefault(index, {}).setdefault(b, (enable_of[index], k, drv_width))
                else:
                    enables.setdefault(index, {})[b] = "1"
        kind = kinds.get(signal)
        fill = [_undriven_digit(kind)] * width  # (LSB first)
        for root in roots:
            if root in pulled:
                fill[reps[root][1]] = pulled[root]
        fill_digits = "".join(reversed(fill))
        acc: tuple[Expression, Expression] | None = None
        for index in sorted(values):
            v, e = _place(width, values[index]), _place(width, enables.get(index, {}))
            if acc is None:
                acc = v, e
                continue
            va, ea = acc
            name_v, name_e = fresh("nrv"), fresh("nre")
            out.append(ContinuousAssign(net(name_v, width), _combine(va, ea, v, e, width, kind)))
            out.append(ContinuousAssign(net(name_e, width), BinaryOp("|", copy.deepcopy(ea), copy.deepcopy(e))))
            acc = _ident(name_v), _ident(name_e)
        resolved = fresh("nres")
        if acc is None:
            final: Expression = _literal(fill_digits)
        elif width <= _MAX_KNOWN_MASK and set(fill_digits) != {"0"}:
            # (Bit by bit, a ?: -- data movement keeps an undriven bit's z.)
            names = []
            for part, stem in ((acc[0], "nrv"), (acc[1], "nre")):
                if not isinstance(part, Identifier):
                    name = fresh(stem)
                    out.append(ContinuousAssign(net(name, width), part))
                    part = _ident(name)
                names.append(part.name)
            final = _select_fill(names[0], names[1], fill_digits)
        else:
            final = _finish(acc[0], acc[1], fill_digits)
        out.append(ContinuousAssign(net(resolved, width), final))
        _assign_runs(out, signal, width, {reps[root][1]: (resolved, reps[root][1], width) for root in roots})

    # Every other side of an alias reads the net it stands for.
    reads: dict[str, dict[int, tuple[str, int, int]]] = {}
    for root in component:
        rep = reps[root]
        for bit in members.get(root, [root]):
            if bit != rep:
                reads.setdefault(bit[0], {})[bit[1]] = (rep[0], rep[1], widths[rep[0]])
    for name in sorted(reads):
        _assign_runs(out, name, widths[name], reads[name])


def _undriven_digit(kind: NetKind | None) -> str:
    return str(_PULL_KINDS[kind]) if kind in _PULL_KINDS else "z"


def _combine(va, ea, vb, eb, width: int, kind: NetKind | None) -> Expression:
    """The value of two drivers (value, enable) of one net, bit by bit."""

    def c(e: Expression) -> Expression:
        return copy.deepcopy(e)

    def both() -> Expression:
        if kind in _AND_KINDS:
            return BinaryOp("&", c(va), c(vb))
        if kind in _OR_KINDS:
            return BinaryOp("|", c(va), c(vb))
        # Agreed bits keep their value; any other is x.
        return BinaryOp(
            "|", BinaryOp("&", c(va), c(vb)), BinaryOp("&", _literal("x" * width), BinaryOp("^", c(va), c(vb)))
        )

    only_a = BinaryOp("&", BinaryOp("&", c(va), c(ea)), UnaryOp("~", c(eb)))
    only_b = BinaryOp("&", BinaryOp("&", c(vb), c(eb)), UnaryOp("~", c(ea)))
    shared = BinaryOp("&", BinaryOp("&", c(ea), c(eb)), both())
    return BinaryOp("|", BinaryOp("|", only_a, only_b), shared)


def _finish(v: Expression, e: Expression, fill_digits: str) -> Expression:
    """The net's value: undriven bits *fill_digits*' (MSB first: ``x``, or a
    ``tri0``/``tri1`` net's or pulled bit's ``0``/``1``)."""
    driven = BinaryOp("&", copy.deepcopy(v), copy.deepcopy(e))
    if set(fill_digits) == {"0"}:
        return driven
    return BinaryOp("|", driven, BinaryOp("&", _literal(fill_digits), UnaryOp("~", copy.deepcopy(e))))


def _select_fill(value: str, enable: str, fill_digits: str) -> Expression:
    """``{enable[k] ? value[k] : fill[k], ...}`` (MSB first), a value bit where
    its enable is on and the fill digit (``z``, or a pull's ``0``/``1``) where
    it's off; an x enable merges the two (x unless both are z)."""
    width = len(fill_digits)
    bits: list[Expression] = []
    for k in reversed(range(width)):
        sel = Literal(k, width=32)
        bits.append(
            TernaryOp(
                BitSelect(_ident(enable), sel),
                BitSelect(_ident(value), copy.deepcopy(sel)),
                _literal(fill_digits[width - 1 - k]),
            )
        )
    return _concat(bits)


def start_nets_floating(module: Module) -> None:  # cm:5e8b2d
    """Give every plain net of *module* (flat) without an initial value a
    ``'z`` one: a net bit nothing drives reads z (IEEE 1364-2005 4.6.1), on
    every engine -- also a net the driver pass can't place bit by bit, a
    typed net (`Variable.net_kind`), and a variable or ``logic`` only
    continuous assignments write; a net array's elements too
    (`starts_floating`). Not the test bench's inputs
    (driven from Python), a ``trireg`` (it starts x), a supply or a real net."""
    outside = {p.name for p in module.ports if p.direction.name != "OUTPUT"}
    from .elaborate import _build_struct_env  # noqa: PLC0415
    from .sv_functions import is_two_state, iter_nodes  # noqa: PLC0415

    names = {*(n.name for n in module.nets), *(v.name for v in module.variables), *(p.name for p in module.ports)}
    _, struct_signals = _build_struct_env(module)

    def base_name(node: Expression) -> str | None:
        return _base_name(node, names, struct_signals)

    continuous = {
        base_name(part)
        for ca in module.continuous_assigns
        for part in (ca.lhs.parts if isinstance(ca.lhs, Concatenation) else [ca.lhs])
    }
    procedural = _procedural_targets(module, iter_nodes, base_name)

    def assign_only(name: str) -> bool:
        return name in continuous and name not in procedural

    for net in module.nets:
        if (
            net.initial_value is None
            and net.name not in outside
            and net.kind not in _SKIP_KINDS
            # `logic` is a variable (the model keeps it as a net): Icarus
            # makes it a net only when continuous assignments alone write it.
            and (net.kind != NetKind.LOGIC or assign_only(net.name))
            and getattr(net, "data_type", None) != "real"
        ):
            net.initial_value = Literal(0, original_text="'z", is_z=True)
    # A typed net (`wire pair_t p;`), and a variable only continuous
    # assignments write (`foo_s v;` connected to output ports: Icarus makes
    # it a net).
    for var in module.variables:
        kind = getattr(var, "net_kind", None)
        net_like = kind is not None or assign_only(var.name)
        if (
            net_like
            and var.initial_value is None
            and var.name not in outside
            and kind not in _SKIP_KINDS
            and var.kind in (VariableKind.LOGIC, VariableKind.REG)
            and not is_two_state(var)
        ):
            var.initial_value = Literal(0, original_text="'z", is_z=True)


def starts_floating(decl: Net | Variable) -> bool:
    """Whether *decl*'s elements (a net array, or a variable array only
    continuous assignments write) start at z: see `start_nets_floating`."""
    iv = decl.initial_value
    return isinstance(iv, Literal) and iv.is_z and iv.width is None


def pull_value(ca: ContinuousAssign) -> int | None:  # cm:8c3d51
    """0/1 for a pull's assignment (see `PULL_SOURCES`), else None. Every pass
    before `resolve_net_drivers` must leave these alone: they aren't drivers."""
    rhs = ca.rhs
    return PULL_SOURCES.get(rhs.name) if isinstance(rhs, Identifier) and not rhs.hierarchy else None


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------


def _conflicts(component, drivers, class_drivers, members, kinds, driver_is_z) -> list[DriverConflict]:
    from veriforge.codegen.verilog_emitter import emit_expression  # noqa: PLC0415

    found: dict[tuple[str, tuple[int, ...]], list[int]] = {}
    for root in component:
        rep = _rep(members.get(root, [root]))
        if kinds.get(rep[0]) in _AND_KINDS | _OR_KINDS:
            continue
        always_on = sorted(
            {i for i, k in class_drivers.get(root, []) if drivers[i].enable is None and not driver_is_z(i, k)}
        )
        if len(always_on) > 1:
            found.setdefault((rep[0], tuple(always_on)), []).append(rep[1])
    out = []
    for (signal, indices), bits in sorted(found.items()):
        texts = [
            f"assign {emit_expression(drivers[i].assign.lhs)} = {emit_expression(drivers[i].assign.rhs)};"
            + (f" (line {drivers[i].assign.loc.line})" if drivers[i].assign.loc and drivers[i].assign.loc.line else "")
            for i in indices
        ]
        out.append(DriverConflict(signal, sorted(bits), texts))
    return out
