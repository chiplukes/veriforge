"""Time units (`` `timescale ``, ``timeunit``/``timeprecision``, IEEE
1800-2017 3.14, 22.7), lowered before flattening (`lower_timescales`).

Every engine counts time in integer ticks; here a tick is the design's
finest time precision (`TimeScale.precision`, a power of ten of a second).
Each module's ``Module.timescale`` (unit, precision) scales its own code:

- A delay of *d* of its units is ``round(d * 10**(unit - precision))`` of
  its precision steps, each ``10**(precision - tick)`` ticks: a constant
  becomes that number of ticks; an expression is multiplied (an integral
  one exactly; a real one rounded to the module's precision with
  ``$rtoi(x + 0.5)``).
- A time literal (``5ns``, `TimeLiteral`) becomes its value in the module's
  units, rounded to its precision (an integer, or a real when it has a
  fraction).
- ``$time``/``$stime`` read the module's units, rounded; ``$realtime`` the
  exact quotient.
- A ``%t`` argument is multiplied up to ticks: ``%t`` prints in the finest
  precision, as Icarus's default ``$timeformat`` does.

A module with no timescale (none before it in its file or an earlier one)
gets the default, 1s / 1s, as in Icarus, with a warning when others have
one. A design that sets none anywhere keeps unit ticks (no change).

The Python API (`Simulator.run(max_time=...)`, clock periods, `time`)
works in the top module's unit (`TimeScale.api_scale` ticks), or, for a top
module with none, the first module's that has one.
"""

from __future__ import annotations

import logging
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.expressions import (
    BinaryOp,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    StringLiteral,
    TimeLiteral,
    WidthCast,
)
from veriforge.model.parameters import Parameter
from veriforge.model.ports import Port
from veriforge.model.statements import DelayControl, SystemTaskCall
from veriforge.model.variables import Variable, VariableKind

from .reals import MATH_FUNCTIONS

if TYPE_CHECKING:
    from veriforge.model.design import Module

log = logging.getLogger(__name__)

DEFAULT = (0, 0)  # (1s / 1s)


class TimeScale:
    """The design's tick (*precision*) and the API's time unit in ticks."""

    __slots__ = ("api_scale", "modeled", "precision")

    def __init__(self, precision: int = 0, api_scale: int = 1, *, modeled: bool = False) -> None:
        self.precision = precision
        self.api_scale = api_scale
        self.modeled = modeled  # (some module sets a time unit)


# cm:5f2a8d
def design_timescale(modules: list[Module], top: Module) -> TimeScale:
    """The tick and API unit for simulating *top* among *modules*."""
    given = [m for m in modules if m.timescale is not None]
    if not given:
        return TimeScale()
    missing = [m.name for m in modules if m.timescale is None]
    if missing:
        log.warning(
            "some modules have a `timescale and these none (the default 1s / 1s): %s", ", ".join(sorted(missing))
        )
    precision = min((m.timescale or DEFAULT)[1] for m in modules)
    api_unit = (top.timescale or given[0].timescale or DEFAULT)[0]
    return TimeScale(precision, 10 ** (api_unit - precision), modeled=True)


# cm:1c7e4a
def lower_timescales(module: Module, scale: TimeScale) -> Module:
    """Scale *module*'s delays, time literals, ``$time``-family calls and
    ``%t`` arguments to ticks of *scale* (see the module docstring), in
    place."""
    from .sv_functions import _replace_statements, iter_local_nodes  # noqa: PLC0415

    unit, precision = module.timescale or DEFAULT
    tick = scale.precision if scale.modeled else min(precision, 0)
    if not scale.modeled and not any(isinstance(n, TimeLiteral) for n in iter_local_nodes(module)):
        return module
    steps = 10 ** (unit - precision)  # (precision steps per unit)
    step_ticks = 10 ** (precision - tick)  # (ticks per precision step)
    unit_ticks = steps * step_ticks

    replacements: dict[int, object] = {}
    nodes = list(iter_local_nodes(module))
    # Time literals first: in module units, so a delay or `$time` comparison
    # reads them as any other value of this module.
    for node in nodes:
        if isinstance(node, TimeLiteral):
            replacements[id(node)] = _in_units(node, unit, precision)
    if replacements:
        _replace_statements(module, replacements, set())
        nodes = list(iter_local_nodes(module))
        replacements = {}
    if unit_ticks == 1:
        return module

    reals = _real_names(module)

    def ticks(delay: Expression) -> Expression:
        return _delay_ticks(delay, steps, step_ticks, reals)

    for node in nodes:
        if isinstance(node, DelayControl):
            node.delay = ticks(node.delay)
        elif isinstance(node, ContinuousAssign) and node.delay:
            node.delay = [ticks(d) for d in node.delay]
        elif isinstance(node, (SystemTaskCall, FunctionCall)):
            _scale_time_arguments(node, unit_ticks, replacements)  # (before `$time` itself is replaced)
    if replacements:
        _replace_statements(module, replacements, set())
    replacements = {}
    for node in iter_local_nodes(module):
        if isinstance(node, FunctionCall) and node.name in ("$time", "$stime", "$realtime") and not node.arguments:
            replacements[id(node)] = _time_call(node, unit_ticks)
    if replacements:
        _replace_statements(module, replacements, set())
    return module


def _real_names(module: Module) -> set[str]:
    """Names of *module*'s real parameters, variables and ports."""
    from .sv_functions import iter_local_nodes  # noqa: PLC0415

    names: set[str] = set()
    for node in iter_local_nodes(module):
        if isinstance(node, Parameter):
            default = node.default_value
            if node.param_type in ("real", "realtime", "shortreal") or (
                isinstance(default, Literal) and isinstance(default.value, float)
            ):
                names.add(node.name)
        elif isinstance(node, Variable) and node.kind in (VariableKind.REAL, VariableKind.REALTIME):
            names.add(node.name)
        elif isinstance(node, Port) and node.data_type in ("real", "realtime"):
            names.add(node.name)
    return names


def _lit64(value: int) -> Literal:
    return Literal(value, width=64, base="d", original_text=f"64'd{value}")


def _in_units(lit: TimeLiteral, unit: int, precision: int) -> Literal:
    """*lit* in units of 10**unit s, rounded to 10**precision s."""
    value = Decimal(str(lit.value)) * Decimal(10) ** (lit.unit - unit)
    quantum = Decimal(10) ** (precision - unit)
    value = (value / quantum).to_integral_value(ROUND_HALF_UP) * quantum
    if value == value.to_integral_value():
        return Literal(int(value), original_text=str(int(value)), loc=lit.loc)
    return Literal(float(value), original_text=str(float(value)), loc=lit.loc)


def _delay_ticks(delay: Expression, steps: int, step_ticks: int, reals: set[str]) -> Expression:
    if isinstance(delay, Literal) and isinstance(delay.value, (int, float)) and not (delay.is_x or delay.is_z):
        value = (Decimal(str(delay.value)) * steps).to_integral_value(ROUND_HALF_UP) * step_ticks
        return Literal(int(value), original_text=str(int(value)), loc=delay.loc)
    if not _may_be_real(delay, reals):
        return BinaryOp("*", delay, _lit64(steps * step_ticks), loc=delay.loc)
    scaled: Expression = BinaryOp("*", delay, Literal(float(steps), original_text=f"{steps}.0"), loc=delay.loc)
    if step_ticks == 1:
        return scaled  # (the engines round a real delay to an integer)
    rounded = FunctionCall("$rtoi", [BinaryOp("+", scaled, Literal(0.5, original_text="0.5"))], loc=delay.loc)
    return BinaryOp("*", rounded, _lit64(step_ticks), loc=delay.loc)


def _may_be_real(expr: Expression, reals: set[str]) -> bool:
    """Whether *expr* may have a real value: a real literal, ``$realtime``,
    a real conversion or math function, or one of the module's real names
    (scaling an integer as a real rounds it to itself)."""
    for node in expr.walk():
        if isinstance(node, Literal) and isinstance(node.value, float):
            return True
        if isinstance(node, FunctionCall) and (
            node.name in ("$realtime", "$itor", "$bitstoreal") or node.name.lower() in MATH_FUNCTIONS
        ):
            return True
        if isinstance(node, FunctionCall) and node.name in reals:
            return True
        if isinstance(node, Identifier) and node.name in reals:
            return True
    return False


def _time_call(call: FunctionCall, unit_ticks: int) -> Expression:
    """``$time`` in units of *unit_ticks* ticks: rounded (``$stime``: then
    32 bits); ``$realtime``: the real quotient."""
    raw = FunctionCall(call.name if call.name != "$stime" else "$time", [], loc=call.loc)
    if call.name == "$realtime":
        return BinaryOp("/", raw, Literal(float(unit_ticks), original_text=f"{unit_ticks}.0"), loc=call.loc)
    rounded = BinaryOp("/", BinaryOp("+", raw, _lit64(unit_ticks // 2)), _lit64(unit_ticks), loc=call.loc)
    if call.name == "$stime":
        return WidthCast(Literal(32, original_text="32"), rounded, loc=call.loc)
    return rounded


_SPEC = re.compile(r"%[-+0-9.]*([a-zA-Z%])")
_NO_ARGUMENT = frozenset("%ml")
_DISPLAYS = re.compile(r"^\$f?(display|write|strobe|monitor)[bho]?$")
_FIRST_FORMAT = {"$sformat": 1, "$swrite": 1, "$sformatf": 0, "$error": 0, "$warning": 0, "$info": 0, "$fatal": 1}


def _scale_time_arguments(
    call: SystemTaskCall | FunctionCall, unit_ticks: int, replacements: dict[int, object]
) -> None:
    """Multiply each ``%t`` argument of a display-family *call* by *unit_ticks*."""
    name = (call.task_name if isinstance(call, SystemTaskCall) else call.name).lower()
    if _DISPLAYS.match(name):
        first = 1 if name.startswith("$f") else 0
    elif name in _FIRST_FORMAT:
        first = _FIRST_FORMAT[name]
        if name == "$fatal" and call.arguments and isinstance(call.arguments[0], StringLiteral):
            first = 0
    else:
        return
    args = call.arguments
    i = first
    while i < len(args):
        arg = args[i]
        i += 1
        if not isinstance(arg, StringLiteral):
            continue  # (an argument with no format: printed by default)
        for spec in _SPEC.finditer(arg.value):
            kind = spec.group(1).lower()
            if kind in _NO_ARGUMENT:
                continue
            if i >= len(args):
                break
            if kind == "t":
                target = args[i]
                replacements[id(target)] = BinaryOp("*", target, _lit64(unit_ticks), loc=target.loc)
            i += 1
