"""MULTI_DRIVEN: bits of a signal that more than one source drives.

A net with two always-on drivers simulates as x (or, in a simulator without
resolution, as whichever driver ran last) and fails in synthesis; a variable
written by two processes is a synthesis error too. This finds them bit by
bit, before simulation, across the hierarchy: a child module's output port
drives the parent's connected signal only on the bits the child actually
drives (``ivltests/br_gh307.v``: a child driving ``o[1]`` and the parent
``assign w[0] = ...`` on the connected wire is not a conflict).

Drivers counted: each continuous assignment (minus its z bits -- the
tri-state idiom ``c ? e : 'z`` drives nothing for this check), each
``always`` block (a for loop's own variable aside), each instance's output
port (the bits the child drives), each logic gate's output. Not counted:
``initial`` blocks, tri-state gates (``bufif*``, ``notif*``), pulls, and
``inout`` ports (a bidirectional port is normally a tri-state driver).
Nets that resolve several drivers by design (``wand``/``wor``/``triand``/
``trior``, supplies) and unpacked arrays (a dual-port RAM's two write
processes) are skipped, and so is anything inside an unelaborated generate.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.expressions import (
    BitSelect,
    Concatenation,
    Expression,
    Identifier,
    PartSelect,
    RangeSelect,
)
from veriforge.model.ports import PortDirection
from veriforge.model.statements import BlockingAssign, ForLoop, NonblockingAssign
from veriforge.model.variables import INTEGER_ATOM_WIDTHS
from veriforge.semantics import const_int

if TYPE_CHECKING:
    from veriforge.model.base import SourceLocation
    from veriforge.model.design import Design, Module
    from veriforge.model.instances import Instance
    from veriforge.model.nets import Net
    from veriforge.model.ports import Port
    from veriforge.model.variables import Variable

_RESOLVING_NETS = frozenset({"wand", "wor", "triand", "trior", "supply0", "supply1", "trireg"})
_LOGIC_GATES = frozenset({"and", "nand", "or", "nor", "xor", "xnor"})
_BUFFER_GATES = frozenset({"buf", "not"})
_OTHER_PRIMITIVES = frozenset(
    {
        "bufif0",
        "bufif1",
        "notif0",
        "notif1",
        "pullup",
        "pulldown",
        "tran",
        "tranif0",
        "tranif1",
        "rtran",
        "rtranif0",
        "rtranif1",
        "nmos",
        "pmos",
        "rnmos",
        "rpmos",
        "cmos",
        "rcmos",
    }
)


@dataclass
class DriverSource:
    """One driver of a signal: what it is, and where."""

    text: str
    loc: SourceLocation | None = None


@dataclass
class MultiDriven:  # cm:5a9c3e
    """Bits of *signal* (declared indices) that several sources drive."""

    signal: str
    kind: str
    """``"Net"`` or ``"Variable"``."""
    bits: list[int]
    sources: list[DriverSource] = field(default_factory=list)
    scalar: bool = False
    """A signal without a range (its one bit isn't shown)."""

    def message(self) -> str:
        bits = "" if self.scalar else bits_text(self.bits)
        listed = "; ".join(
            s.text + (f" (line {s.loc.line})" if s.loc is not None and s.loc.line else "") for s in self.sources
        )
        return f"{self.kind} '{self.signal}'{bits} has {len(self.sources)} drivers: {listed}"

    @property
    def loc(self) -> SourceLocation | None:
        """The last driver's location (the one that makes it several)."""
        located = [s.loc for s in self.sources if s.loc is not None and s.loc.line]
        return max(located, key=lambda loc: loc.line or 0) if located else None


@dataclass
class _Signal:
    width: int
    lsb: int
    ascending: bool
    kind: str
    net_type: str | None
    skip: bool = False
    ranged: bool = True

    def index(self, offset: int) -> int:
        """The declared index of bit *offset* (0: the LSB)."""
        return self.lsb - offset if self.ascending else self.lsb + offset

    def offset(self, index: int) -> int | None:
        off = self.lsb - index if self.ascending else index - self.lsb
        return off if 0 <= off < self.width else None


Bits = dict[str, set[int]]
_Entry = tuple[set[int], set[int], DriverSource]


class _Analyzer:
    def __init__(self, design: Design | None) -> None:
        self.design = design
        self.summaries: dict[str, dict[str, set[int] | None]] = {}
        self.active: set[str] = set()

    # -- per module -------------------------------------------------------

    def drivers(self, module: Module) -> tuple[dict[str, _Signal], dict[str, list[_Entry]]]:
        """Each signal's drivers: (bits surely driven, bits maybe driven --
        a select with a variable index --, source)."""
        env = _param_env(module)
        signals = _signals(module, env)
        struct = _struct_access(module, signals, self.design)
        found: dict[str, list[_Entry]] = {}

        def add(bits: Bits, source: DriverSource, maybe: Bits | None = None) -> None:
            for name in {*bits, *(maybe or {})}:
                sure, unsure = bits.get(name, set()), (maybe or {}).get(name, set()) - bits.get(name, set())
                if sure or unsure:
                    found.setdefault(name, []).append((sure, unsure, source))

        for ca in module.continuous_assigns:
            source = DriverSource(f"assign {_text(ca.lhs)}", ca.loc)
            if _target_list(ca.lhs, signals, env, struct) is None:
                add({}, source, _target_bits(ca.lhs, signals, env, struct))
            else:
                add(self._assign_bits(ca, signals, env, struct), source)
        for block in module.always_blocks:
            sure: Bits = {}
            unsure: Bits = {}
            for target in _procedural_targets(block.body):
                into = sure if _target_list(target, signals, env, struct) is not None else unsure
                for name, offs in _target_bits(target, signals, env, struct).items():
                    into.setdefault(name, set()).update(offs)
            keyword = getattr(block, "keyword", None) or "always"
            add(sure, DriverSource(f"{keyword} block", block.loc), unsure)
        for inst in module.instances:
            for bits, source in self._instance_bits(inst, signals, env, struct):
                add(bits, source)
        return signals, found

    def _assign_bits(self, ca: ContinuousAssign, signals, env, struct) -> Bits:
        from veriforge.sim.net_drivers import _z_shape  # noqa: PLC0415

        bits = _target_list(ca.lhs, signals, env, struct)
        if bits is None:
            return _target_bits(ca.lhs, signals, env, struct)
        static, enable, _ = _z_shape(ca.rhs, len(bits), lambda _n: 1, env)
        if enable is not None:
            return {}
        out: Bits = {}
        for k, bit in enumerate(bits):
            if not static >> k & 1:
                out.setdefault(bit[0], set()).add(bit[1])
        return out

    def _instance_bits(self, inst: Instance, signals, env, struct) -> Iterator[tuple[Bits, DriverSource]]:
        name = inst.module_name
        label = f"'{inst.instance_name}'" if inst.instance_name else ""
        if name in _LOGIC_GATES or name in _BUFFER_GATES:
            conns = [c for c in inst.port_connections if c.expression is not None]
            outputs = conns[:1] if name in _LOGIC_GATES else conns[:-1]
            for conn in outputs:
                assert conn.expression is not None
                yield (
                    _target_bits(conn.expression, signals, env, struct),
                    DriverSource(f"{name} gate {label}".strip(), inst.loc),
                )
            return
        if name in _OTHER_PRIMITIVES:
            return
        child = self.design.get_module(name) if self.design is not None else None
        summary = self.summary(child) if child is not None else None
        ports = list(child.ports) if child is not None else []
        for i, conn in enumerate(inst.port_connections):
            if conn.expression is None:
                continue
            port = conn.resolved_port
            if port is None and child is not None:
                if conn.is_named:
                    port = next((p for p in ports if p.name == conn.port_name), None)
                elif i < len(ports):
                    port = ports[i]
            if port is None or port.direction != PortDirection.OUTPUT or port.interface_name:
                continue
            driven = summary.get(port.name) if summary is not None else None
            source = DriverSource(f"output '{port.name}' of instance {label}".strip(), conn.loc or inst.loc)
            bits = _target_list(conn.expression, signals, env, struct)
            if bits is None or driven is None:
                yield _target_bits(conn.expression, signals, env, struct), source
                continue
            out: Bits = {}
            for k, bit in enumerate(bits):
                if k in driven:
                    out.setdefault(bit[0], set()).add(bit[1])
            yield out, source

    def summary(self, module: Module) -> dict[str, set[int] | None]:
        """Each output port's driven bits (offsets), None where unknown."""
        if module.name in self.summaries:
            return self.summaries[module.name]
        if module.name in self.active or module.generate_blocks:
            return {}
        self.active.add(module.name)
        try:
            signals, found = self.drivers(module)
        finally:
            self.active.discard(module.name)
        out: dict[str, set[int] | None] = {}
        for port in module.ports:
            if port.direction == PortDirection.OUTPUT:
                sig = signals.get(port.name)
                if sig is None or sig.skip:
                    out[port.name] = None
                else:
                    out[port.name] = set().union(*(a | b for a, b, _ in found.get(port.name, [])))
        self.summaries[module.name] = out
        return out


def find_multi_driven(module: Module, design: Design | None = None) -> list[MultiDriven]:  # cm:8c1d4f
    """Bits of *module*'s signals with more than one driver (see the module
    docstring); *design* supplies instantiated modules (their outputs' driven
    bits), else every connected output counts as driving its whole signal."""
    analyzer = _Analyzer(design)
    signals, found = analyzer.drivers(module)
    out: list[MultiDriven] = []
    for name, entries in found.items():
        sig = signals.get(name)
        if sig is None or sig.skip or len(entries) < 2:  # noqa: PLR2004
            continue
        # (A bit two drivers only maybe drive -- `r[k] <=` in two loops -- isn't one.)
        groups: dict[tuple[int, ...], list[int]] = {}
        for off in sorted(set().union(*(a | b for a, b, _ in entries))):
            who = tuple(i for i, (a, b, _) in enumerate(entries) if off in a or off in b)
            if len(who) > 1 and any(off in entries[i][0] for i in who):
                groups.setdefault(who, []).append(off)
        for who, offs in groups.items():
            sources = sorted((entries[i][2] for i in who), key=lambda s: (s.loc.line or 0) if s.loc else 0)
            out.append(
                MultiDriven(
                    name,
                    sig.kind,
                    sorted(sig.index(o) for o in offs),
                    sources,
                    scalar=not sig.ranged and sig.width == 1,
                )
            )
    out.sort(key=lambda m: (m.signal, m.bits))
    return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _param_env(module: Module) -> dict[str, int]:
    env: dict[str, int] = {}
    for param in module.parameters:
        value = const_int(param.default_value, env)
        if value is not None:
            env[param.name] = value
    return env


def _signals(module: Module, env: dict[str, int]) -> dict[str, _Signal]:
    out: dict[str, _Signal] = {}
    decls: list[tuple[Port | Net | Variable, str]] = [
        *((p, "Net") for p in module.ports),
        *((n, "Net") for n in module.nets),
        *((v, "Variable") for v in module.variables),
    ]
    for decl, kind in decls:
        net_type = getattr(decl, "net_type", None)
        decl_kind = getattr(getattr(decl, "kind", None), "value", None)
        if kind == "Net" and decl_kind is not None:
            net_type = decl_kind
        if getattr(decl, "data_type", None) in ("reg", "logic", "integer", "bit") and not getattr(
            decl, "net_type", None
        ):
            kind = "Variable"
        prior = out.get(decl.name)
        if decl.width is not None:
            msb, lsb = const_int(decl.width.msb, env), const_int(decl.width.lsb, env)
            if msb is None or lsb is None:
                sig = _Signal(1, 0, False, kind, net_type, skip=True)
            else:
                sig = _Signal(abs(msb - lsb) + 1, lsb, msb < lsb, kind, net_type)
        else:
            atom = INTEGER_ATOM_WIDTHS.get(str(decl_kind or getattr(decl, "data_type", None) or ""), 1)
            sig = _Signal(atom, 0, False, kind, net_type, ranged=atom > 1)
        if decl.dimensions[decl.packed_dim_count :] if not decl.packed_only else []:
            sig.skip = True
        if net_type in _RESOLVING_NETS or decl_kind in ("real", "realtime", "event", "string"):
            sig.skip = True
        if prior is not None:
            # (`output o; reg o;`: the declaration after the port's.)
            sig.kind = kind if kind == "Variable" else prior.kind
            sig.skip = sig.skip or prior.skip
            if decl.width is None:
                sig.width, sig.lsb, sig.ascending, sig.ranged = prior.width, prior.lsb, prior.ascending, prior.ranged
        out[decl.name] = sig
    return out


def _struct_access(
    module: Module, signals: dict[str, _Signal], design: Design | None
) -> Callable[[str], tuple[str, int, int] | None]:
    """name -> (base, offset, width) of a packed struct member path (types
    from the module, then from packages: `$unit`'s and imported ones)."""
    typedefs = list(module.typedefs)
    own = {td.name for td in typedefs}
    for pkg in design.packages if design is not None else []:
        typedefs += [td for td in pkg.typedefs if td.name not in own]
    if not typedefs:
        return lambda _name: None
    from veriforge.sim.elaborate import _build_struct_env, resolve_struct_access  # noqa: PLC0415

    scope = copy.copy(module)
    scope.typedefs = typedefs
    try:
        _, layouts = _build_struct_env(scope)
    except Exception:  # noqa: BLE001  (lint must not fail on what the simulator can't size)
        return lambda _name: None
    for name, layout in layouts.items():
        sig = signals.get(name)
        if sig is not None and sig.width == 1 and layout.total_width > 1:
            sig.width = layout.total_width
    names = dict.fromkeys(signals)
    return lambda name: resolve_struct_access(name, layouts, names)


def _full_name(node: Identifier) -> str | None:
    if not node.hierarchy:
        return node.name
    if node.package_scoped:
        return None
    return ".".join([*node.hierarchy, node.name])


def _target_list(expr: Expression, signals, env, struct) -> list[tuple[str, int]] | None:
    """The bits *expr* names, LSB first, when all are constant; else None."""
    if isinstance(expr, Identifier):
        name = _full_name(expr)
        if name is None:
            return None
        sig = signals.get(name)
        if sig is not None:
            return None if sig.skip else [(name, i) for i in range(sig.width)]
        hit = struct(name)
        if hit is None:
            return None
        base, offset, width = hit
        return [(base, offset + i) for i in range(width)]
    if isinstance(expr, Concatenation):
        out: list[tuple[str, int]] = []
        for part in reversed(expr.parts):
            bits = _target_list(part, signals, env, struct)
            if bits is None:
                return None
            out.extend(bits)
        return out
    if isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        inner = _target_list(expr.target, signals, env, struct)
        if inner is None:
            return None
        sig = signals.get(_full_name(expr.target) or "") if isinstance(expr.target, Identifier) else None
        if isinstance(expr, BitSelect):
            hi = lo = const_int(expr.index, env)
        elif isinstance(expr, RangeSelect):
            hi, lo = const_int(expr.msb, env), const_int(expr.lsb, env)
        else:
            start, size = const_int(expr.base, env), const_int(expr.width, env)
            if start is None or size is None:
                return None
            hi, lo = (start + size - 1, start) if expr.direction == "+:" else (start, start - size + 1)
        if hi is None or lo is None:
            return None
        if sig is not None:
            a, b = sig.offset(hi), sig.offset(lo)
            if a is None or b is None:
                return None
            lo_off, hi_off = min(a, b), max(a, b)
        else:
            lo_off, hi_off = min(lo, hi), max(lo, hi)
        if hi_off >= len(inner):
            return None
        return inner[lo_off : hi_off + 1]
    return None


def _target_bits(expr: Expression, signals, env, struct) -> Bits:
    """The bits *expr* may write: exact when constant, else every bit of
    each signal it names."""
    exact = _target_list(expr, signals, env, struct)
    if exact is not None:
        out: Bits = {}
        for name, off in exact:
            out.setdefault(name, set()).add(off)
        return out
    if isinstance(expr, Concatenation):
        merged: Bits = {}
        for part in expr.parts:
            for name, offs in _target_bits(part, signals, env, struct).items():
                merged.setdefault(name, set()).update(offs)
        return merged
    node = expr
    while isinstance(node, (BitSelect, RangeSelect, PartSelect)):
        node = node.target
    if isinstance(node, Identifier):
        full = _full_name(node)
        hit = struct(full) if full is not None and full not in signals else None
        base = hit[0] if hit is not None else full
        sig = signals.get(base or "")
        if base is not None and sig is not None and not sig.skip:
            return {base: set(range(sig.width))}
    return {}


def _procedural_targets(stmt: object) -> Iterator[Expression]:
    """Every assignment target in a process (not a for loop's own variable)."""
    loop_vars: set[str] = set()
    stack: list[object] = [stmt]
    found: list[Expression] = []
    while stack:
        node = stack.pop()
        if node is None:
            continue
        if isinstance(node, ForLoop):
            for part in (node.init, node.update):
                lhs = getattr(part, "lhs", None)
                if isinstance(lhs, Identifier):
                    loop_vars.add(lhs.name)
            stack.append(node.body)
            continue
        if isinstance(node, (BlockingAssign, NonblockingAssign)):
            found.append(node.lhs)
            continue
        if isinstance(node, list):
            stack.extend(node)
            continue
        for klass in type(node).__mro__:
            for slot in getattr(klass, "__slots__", ()):
                if slot in ("loc", "parent"):
                    continue
                value = getattr(node, slot, None)
                if isinstance(value, list) or (hasattr(value, "__slots__") and not isinstance(value, Expression)):
                    stack.append(value)
    for target in found:
        if not (isinstance(target, Identifier) and target.name in loop_vars):
            yield target


def _text(expr: Expression) -> str:
    from veriforge.codegen.verilog_emitter import emit_expression  # noqa: PLC0415

    try:
        return emit_expression(expr)
    except Exception:  # noqa: BLE001
        return "..."


def bits_text(bits: list[int]) -> str:
    """``[3:0]``, ``[5]``, ``[7:6,1]``: runs of the bits, highest first."""
    runs: list[str] = []
    ordered = sorted(set(bits), reverse=True)
    i = 0
    while i < len(ordered):
        hi = lo = ordered[i]
        while i + 1 < len(ordered) and ordered[i + 1] == lo - 1:
            i += 1
            lo -= 1
        runs.append(f"{hi}" if hi == lo else f"{hi}:{lo}")
        i += 1
    return "[" + ",".join(runs) + "]"
