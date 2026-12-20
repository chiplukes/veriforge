"""Gate primitives (IEEE 1364-2005 7) as continuous assignments.

A gate instance parses as an `Instance` whose module name is the gate type
(`and`, `bufif1`, `pullup`, ...); no module declares it, so flattening raised
"Cannot resolve module". :func:`lower_gate_primitives` replaces each one, in
the module that holds it, before its instances are inlined:

- ``and``/``nand``/``or``/``nor``/``xor``/``xnor`` ``(out, in, ...)``:
  ``assign out = in & ...`` (``~(...)`` for the n-forms);
- ``buf``/``not`` ``(out, ..., in)``: one ``assign`` per output;
- ``bufif0``/``bufif1``/``notif0``/``notif1`` ``(out, in, ctrl)``: the
  tri-state idiom ``ctrl ? in : 1'bz``, which `net_drivers` resolves against
  the net's other drivers (a control of x drives L or H: `net_drivers`).
  A gate drives a z input as x: ``buf``'s and ``bufif``'s input is
  ``in | 1'b0``;
- ``pullup``/``pulldown`` ``(net, ...)``: ``assign net = __vf_pull1;``
  (``__vf_pull0``), which `resolve_net_drivers` takes for the value of those
  bits (a whole net or a select) while every other driver is off.

A gate's delay (``#(rise, fall, turnoff)``) is the assignment's
(`lower_assign_delays`), its drive strength the assignment's
(`ContinuousAssign.strength`, resolved by `net_drivers`); a ``highz0`` or
``highz1`` one also drives z for that value. A terminal of a single gate
is one bit (a wider input gives its LSB, as in Icarus); a gate array's
(``and g[3:0] (...)``) is one bit, shared by every gate, or one per gate, the
leftmost to the leftmost index. Switch-level primitives (``nmos``, ``tran``,
...) raise `NotImplementedError`.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.expressions import BinaryOp, Expression, Identifier, Literal, TernaryOp, UnaryOp

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.instances import Instance

_N_INPUT = {"and": "&", "nand": "&", "or": "|", "nor": "|", "xor": "^", "xnor": "^"}
_INVERTING = frozenset({"nand", "nor", "xnor", "not", "notif0", "notif1"})
_N_OUTPUT = frozenset({"buf", "not"})
_ENABLE = frozenset({"bufif0", "bufif1", "notif0", "notif1"})
_PULL = {"pullup": 1, "pulldown": 0}
_SWITCHES = frozenset(
    {
        "cmos",
        "rcmos",
        "nmos",
        "pmos",
        "rnmos",
        "rpmos",
        "tran",
        "rtran",
        "tranif0",
        "tranif1",
        "rtranif0",
        "rtranif1",
    }
)
GATE_TYPES = frozenset({*_N_INPUT, *_N_OUTPUT, *_ENABLE, *_PULL, *_SWITCHES})
"""Every gate primitive keyword, as an instance's module name."""


def is_gate(inst: Instance) -> bool:
    """Whether *inst* is a gate primitive (no module of its name can exist:
    the names are keywords)."""
    return inst.module_name in GATE_TYPES


# cm:6a1f3e
def lower_gate_primitives(module: Module) -> Module:
    """*module* with its gate instances as continuous assignments (see the
    module docstring); *module* itself when it has none. Run after its
    generate blocks are elaborated (their gates are its instances then)."""
    gates = [inst for inst in module.instances if is_gate(inst)]
    if not gates:
        return module
    out = copy.copy(module)
    out.instances = [inst for inst in module.instances if not is_gate(inst)]
    out.continuous_assigns = list(module.continuous_assigns)
    widths = _Widths(out)
    for gate in gates:
        name = f"{gate.module_name} {gate.instance_name}".rstrip()
        where = f" at {gate.loc}" if gate.loc else ""
        if gate.module_name in _SWITCHES:
            raise NotImplementedError(f"switch-level primitive `{name}`{where} is not supported")
        terminals = [conn.expression for conn in gate.port_connections]
        if gate.module_name in _PULL:
            out.continuous_assigns.extend(_pull(gate, terminals, name, where))
            continue
        for element in _elements(gate, terminals, widths, name, where):
            out.continuous_assigns.extend(_assigns(gate, element))
    return out


class _Widths:
    """Terminal widths in *module* (its parameters and declarations)."""

    def __init__(self, module: Module):
        from .elaborate import _build_param_env, _build_type_width_map  # noqa: PLC0415

        self.env = _build_param_env(module)
        self.decls: dict[str, Any] = {}
        for decls in (module.ports, module.nets, module.variables):
            for decl in decls:
                self.decls.setdefault(decl.name, decl)
        self.type_widths = _build_type_width_map(module, self.env)

    def width_of(self, name: str) -> int:
        from .reals import _width_of_decl  # noqa: PLC0415

        decl = self.decls.get(name)
        if decl is None:
            raise ValueError(f"no declaration of {name!r}")
        type_name = getattr(decl, "type_name", None)
        if type_name and type_name in self.type_widths:
            return self.type_widths[type_name]
        return _width_of_decl(decl, self.env)  # type: ignore[arg-type]

    def of(self, expr: Expression) -> int:
        from veriforge.semantics import expr_width  # noqa: PLC0415

        return expr_width(expr, self.width_of, self.env)  # type: ignore[arg-type]

    def bits(self, expr: Expression, hi: int, lo: int) -> Expression:
        from .elaborate import _slice_bits  # noqa: PLC0415

        return _slice_bits(expr, hi, lo, self.width_of, self.decls, self.env)


def _elements(
    gate: Instance, terminals: list[Expression | None], widths: _Widths, name: str, where: str, what: str = "gate"
) -> list[list[Expression]]:
    """Each gate's terminals: one gate, or one per element of a gate array
    (*what*: the kind of instance, for errors)."""
    from .elaborate import _eval_const_expr  # noqa: PLC0415

    if any(t is None for t in terminals) or len(terminals) < 2:  # noqa: PLR2004
        raise ValueError(f"{what} `{name}`{where}: every terminal must be connected")
    exprs: list[Expression] = [t for t in terminals if t is not None]
    if gate.module_name in _ENABLE and len(exprs) != 3:  # noqa: PLR2004
        raise ValueError(f"gate `{name}`{where}: {gate.module_name} has three terminals, not {len(exprs)}")
    outputs = len(exprs) - 1 if gate.module_name in _N_OUTPUT else 1
    count = 1
    if gate.instance_array is not None:
        left = _eval_const_expr(gate.instance_array.msb, widths.env)
        right = _eval_const_expr(gate.instance_array.lsb, widths.env)
        if not isinstance(left, int) or not isinstance(right, int):
            raise ValueError(f"gate array `{name}`{where}: its range is not constant")
        count = abs(left - right) + 1
    out: list[list[Expression]] = [[] for _ in range(count)]
    for position, expr in enumerate(exprs):
        try:
            width = widths.of(expr)
        except (ValueError, KeyError, TypeError):
            width = 1  # (unknown: as written)
        is_output = position < outputs
        if count > 1 and width == count:  # (one bit per gate, the leftmost first)
            for k, element in enumerate(out):
                bit = count - 1 - k
                element.append(widths.bits(expr, bit, bit))
            continue
        if width != 1 and (count > 1 or is_output):
            whole = f"{what} array `{name}` of {count}" if count > 1 else f"{what} `{name}`"
            raise ValueError(
                f"{whole}{where}: terminal {position + 1} is {width} bits, not 1"
                + (f" or {count}" if count > 1 else "")
            )
        for element in out:
            element.append(copy.deepcopy(expr) if width == 1 else widths.bits(expr, 0, 0))
    return out


def _bit(digit: str) -> Literal:
    """``1'b0``, ``1'b1`` or ``1'bz``, as the parser builds them."""
    if digit == "z":
        return Literal("z", width=1, base="b", is_z=True, original_text="1'bz")
    return Literal(int(digit), width=1, base="b", original_text=f"1'b{digit}")


def _driven(source: Expression, gate: Instance) -> Expression:
    """*source* as a gate drives it: ``source | 1'b0``, a z input x (``buf``
    of z is x; a copy would pass the z on)."""
    return BinaryOp("|", copy.deepcopy(source), _bit("0"), loc=gate.loc)


def _assigns(gate: Instance, terminals: list[Expression]) -> list[ContinuousAssign]:
    from .net_drivers import GATE_OUTPUT_ATTR  # noqa: PLC0415

    kind = gate.module_name
    invert = kind in _INVERTING
    strength = gate.strength or []

    def highz(value: Expression) -> Expression:
        # (A highz0/highz1 strength drives z for that value -- inside a
        # bufif's enable, so an off gate stays z and an x control gives
        # `net_drivers` the data: L or H.)
        if "highz0" in strength:
            return TernaryOp(value, _bit("1"), _bit("z"), loc=gate.loc)
        if "highz1" in strength:
            return TernaryOp(value, _bit("z"), _bit("0"), loc=gate.loc)
        return value

    if kind in _N_INPUT:
        rhs = terminals[1]
        for operand in terminals[2:]:
            rhs = BinaryOp(_N_INPUT[kind], rhs, operand, loc=gate.loc)
        pairs = [(terminals[0], highz(UnaryOp("~", rhs, loc=gate.loc) if invert else rhs))]
    elif kind in _N_OUTPUT:
        source = terminals[-1]
        pairs = [
            (target, highz(UnaryOp("~", copy.deepcopy(source), loc=gate.loc) if invert else _driven(source, gate)))
            for target in terminals[:-1]
        ]
    else:  # (bufif0/1, notif0/1)
        target, data, control = terminals
        value: Expression = highz(UnaryOp("~", data, loc=gate.loc) if invert else _driven(data, gate))
        on, off = (value, _bit("z")) if kind.endswith("1") else (_bit("z"), value)
        pairs = [(target, TernaryOp(control, on, off, loc=gate.loc))]
    out = []
    for target, rhs in pairs:
        assign = ContinuousAssign(
            target, rhs, delay=copy.deepcopy(gate.delay), strength=list(strength) or None, loc=gate.loc
        )
        assign.attributes[GATE_OUTPUT_ATTR] = None  # (its x is a driven x: `resolve_net_drivers`)
        out.append(assign)
    return out


def _pull(gate: Instance, terminals: list[Expression | None], name: str, where: str) -> list[ContinuousAssign]:
    """A ``pullup``/``pulldown``: ``assign t = __vf_pull1;`` (``__vf_pull0``)
    per terminal, which `resolve_net_drivers` takes for the value of those
    bits while nothing else drives them."""
    from .net_drivers import PULL_SOURCES  # noqa: PLC0415

    source = next(n for n, v in PULL_SOURCES.items() if v == _PULL[gate.module_name])
    out = []
    for expr in terminals:
        if expr is None:
            raise ValueError(f"`{name}`{where}: every terminal must be connected")
        out.append(ContinuousAssign(copy.deepcopy(expr), Identifier(source, loc=gate.loc), loc=gate.loc))
    return out
