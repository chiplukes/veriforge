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
  exact quotient; ``$abstime`` (Icarus) is ``$realtime`` in seconds.
- A ``%t`` argument is multiplied up to ticks: ``%t`` prints in the finest
  precision, as Icarus's default ``$timeformat`` does.

``$timeformat(units, precision, suffix, min_width)`` (IEEE 1364-2005
17.3.2) is lowered too (`lower_time_formats`): each call sets a hidden
``reg [7:0] __vf_timeformat`` in the top module to its format's number (the
design's calls must have constant arguments; 0 is Icarus's default,
the finest precision in 20 columns), and each ``%t`` field becomes ``%s``
of a choice, by that register, of ``$sformatf`` texts of the value in each
format's units, rounded half up in integers as Icarus does, with its
padding (``%0t`` none, ``%Nt``/``%-Nt``/``%0Nt`` as given).
``$printtimescale`` becomes a ``$display`` of the module's timescale (or,
with a module name or instance path, that module's).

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
from veriforge.model.instances import Instance
from veriforge.model.expressions import (
    BinaryOp,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    StringLiteral,
    TernaryOp,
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

    __slots__ = ("api_scale", "modeled", "modules", "precision", "time_formats", "top")

    def __init__(self, precision: int = 0, api_scale: int = 1, *, modeled: bool = False) -> None:
        self.precision = precision
        self.api_scale = api_scale
        self.modeled = modeled  # (some module sets a time unit)
        # The formats the design's `$timeformat` calls ask for, (units,
        # precision, suffix, min_width), numbered from 1 (`design_time_format`);
        # the design's modules by name (`$printtimescale` of another one) and
        # the top module's name (it holds `__vf_timeformat`).
        self.time_formats: list[tuple[int, int, str, int]] = []
        self.modules: dict[str, Module] = {}
        self.top = ""


# cm:5f2a8d
def design_timescale(modules: list[Module], top: Module) -> TimeScale:
    """The tick and API unit for simulating *top* among *modules*."""
    given = [m for m in modules if m.timescale is not None]
    if not given:
        scale = TimeScale()
        scale.top = top.name
        return scale
    missing = [m.name for m in modules if m.timescale is None]
    if missing:
        log.warning(
            "some modules have a `timescale and these none (the default 1s / 1s): %s", ", ".join(sorted(missing))
        )
    precision = min((m.timescale or DEFAULT)[1] for m in modules)
    api_unit = (top.timescale or given[0].timescale or DEFAULT)[0]
    scale = TimeScale(precision, 10 ** (api_unit - precision), modeled=True)
    scale.top = top.name
    return scale


# cm:1c7e4a
def lower_timescales(module: Module, scale: TimeScale) -> Module:
    """Scale *module*'s delays, time literals, ``$time``-family calls and
    ``%t`` arguments to ticks of *scale* (see the module docstring), in
    place. ``$simtime`` (Icarus) becomes ``$time`` in ticks, the design's
    finest precision."""
    from .sv_functions import iter_local_nodes  # noqa: PLC0415

    _print_bare_times(module)
    _lower_abstime(module)
    simtimes = [
        n for n in iter_local_nodes(module) if isinstance(n, FunctionCall) and n.name == "$simtime" and not n.arguments
    ]
    _scale_module(module, scale)
    for call in simtimes:  # (after `$time` is scaled: these read ticks)
        call.name = "$time"
    return module


def _lower_abstime(module: Module) -> None:
    """``$abstime`` (Icarus, Verilog-AMS): the simulation time in seconds,
    a real: ``$realtime`` times the module's unit."""
    from .sv_functions import _replace_statements, iter_local_nodes  # noqa: PLC0415

    unit = (module.timescale or DEFAULT)[0]
    replacements: dict[int, object] = {
        id(node): BinaryOp(
            "*", FunctionCall("$realtime", [], loc=node.loc), Literal(10.0**unit, original_text=repr(10.0**unit))
        )
        for node in iter_local_nodes(module)
        if isinstance(node, FunctionCall) and node.name == "$abstime" and not node.arguments
    }
    if replacements:
        _replace_statements(module, replacements, set())


def _scale_module(module: Module, scale: TimeScale) -> Module:
    from .sv_functions import _replace_statements, iter_local_nodes  # noqa: PLC0415

    unit, precision = module.timescale or DEFAULT
    _print_bare_realtimes(module, unit - precision)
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
        elif isinstance(node, (ContinuousAssign, Instance)) and node.delay:  # (Instance: a gate's)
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


def _print_bare_realtimes(module: Module, decimals: int) -> None:
    """A ``$realtime`` display argument with no format prints with the
    module's precision digits (Icarus: ``3.4`` at 1ms / 100us; any other
    real, ``$realtime`` in an expression too, as ``%g``-like ``3.40000``)."""
    from .sv_functions import iter_local_nodes  # noqa: PLC0415

    for node in iter_local_nodes(module):
        if not isinstance(node, (SystemTaskCall, FunctionCall)):
            continue
        name = (node.task_name if isinstance(node, SystemTaskCall) else node.name).lower()
        first = _first_format(node, name)
        if first is None:
            continue
        args = node.arguments
        i = first
        while i < len(args):
            arg = args[i]
            i += 1
            if isinstance(arg, StringLiteral):
                i += sum(1 for spec in _SPEC.finditer(arg.value) if spec.group(1).lower() not in _NO_ARGUMENT)
            elif isinstance(arg, FunctionCall) and arg.name == "$realtime" and not arg.arguments:
                args[i - 1] = FunctionCall("$sformatf", [StringLiteral(f"%.{decimals}f"), arg], loc=arg.loc)


_TIME_CALLS = frozenset(("$time", "$stime", "$simtime", "$realtime"))


def _print_bare_times(module: Module) -> None:
    """A bare ``$time``-family display argument prints as Icarus prints a
    time value: under ``%h``/``%x``/``%o``, in as few digits as it needs
    (``%0h``; ``%5h`` pads those with spaces); with no format, in decimal also in ``$displayh``
    and the like."""
    from .sv_functions import iter_local_nodes  # noqa: PLC0415

    for node in iter_local_nodes(module):
        if not isinstance(node, (SystemTaskCall, FunctionCall)):
            continue
        name = (node.task_name if isinstance(node, SystemTaskCall) else node.name).lower()
        first = _first_format(node, name)
        if first is None:
            continue
        radix = name[-1] in "hob" and _DISPLAYS.match(name) is not None
        args = node.arguments
        i = first
        while i < len(args):
            arg = args[i]
            i += 1
            if isinstance(arg, StringLiteral):
                text = arg.value
                for spec in reversed([s for s in _SPEC.finditer(text) if s.group(1).lower() not in _NO_ARGUMENT]):
                    k = i + sum(
                        1 for s in _SPEC.finditer(text, 0, spec.start()) if s.group(1).lower() not in _NO_ARGUMENT
                    )
                    if spec.group(1) not in "hHxXoO" or k >= len(args) or not _is_time_call(args[k]):
                        continue
                    flags = spec.group(0)[1:-1]
                    if flags and re.fullmatch(r"-?[1-9][0-9]*", flags):  # (padded with spaces)
                        args[k] = FunctionCall("$sformatf", [StringLiteral(f"%0{spec.group(1)}"), args[k]])
                        text = f"{text[: spec.start()]}%{flags}s{text[spec.end() :]}"
                    elif not flags:
                        text = f"{text[: spec.start()]}%0{spec.group(1)}{text[spec.end() :]}"
                arg.value = text
                i += sum(1 for spec in _SPEC.finditer(arg.value) if spec.group(1).lower() not in _NO_ARGUMENT)
            elif radix and _is_time_call(arg):
                args.insert(i - 1, StringLiteral("%d", loc=arg.loc))
                i += 1


def _is_time_call(expr: object) -> bool:
    return isinstance(expr, FunctionCall) and expr.name in _TIME_CALLS and not expr.arguments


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
    first = _first_format(call, name)
    if first is None:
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


# ── $timeformat and $printtimescale ──────────────────────────────────


# cm:8d3e5b
def design_time_format(modules: list[Module], scale: TimeScale) -> None:
    """Record in *scale* the formats the design's ``$timeformat`` calls ask
    for (see the module docstring), and the modules by name."""
    scale.modules = {m.name: m for m in modules}
    formats: list[tuple[int, int, str, int]] = []
    for module in modules:
        for call in _timeformat_calls(module):
            fmt = _timeformat_of(call, module, scale)
            if fmt not in formats:
                formats.append(fmt)
    scale.time_formats = formats


def _timeformat_calls(module: Module) -> list[SystemTaskCall]:
    from .sv_functions import iter_local_nodes  # noqa: PLC0415

    return [n for n in iter_local_nodes(module) if isinstance(n, SystemTaskCall) and n.task_name == "$timeformat"]


def _timeformat_of(call: SystemTaskCall, module: Module, scale: TimeScale) -> tuple[int, int, str, int]:
    from .elaborate import _build_param_env, _eval_const_expr  # noqa: PLC0415

    values: list[int | str] = [scale.precision, 0, "", 20]  # (no arguments: the defaults)
    env = _build_param_env(module) if call.arguments else {}
    for i, arg in enumerate(call.arguments[:4]):
        value = arg.value if isinstance(arg, StringLiteral) else _eval_const_expr(arg, env)
        if not isinstance(value, (int, str)) or isinstance(value, str) != (i == 2):  # noqa: PLR2004
            raise NotImplementedError(f"$timeformat with a non-constant argument (module {module.name!r})")
        values[i] = value
    units, digits, suffix, width = values
    assert isinstance(units, int) and isinstance(digits, int) and isinstance(width, int)
    assert isinstance(suffix, str)
    if not -15 <= units <= 2 or digits < 0:  # noqa: PLR2004
        raise ValueError(f"$timeformat({units}, {digits}, ...): no such units or precision")
    return units, digits, suffix, width


TIMEFORMAT_REG = "__vf_timeformat"


# cm:2a7f9c
def lower_time_formats(module: Module, scale: TimeScale) -> Module:
    """``$timeformat`` and ``$printtimescale`` in *module* (see the module
    docstring; after `lower_timescales`: ``%t`` arguments are ticks), in place."""
    from veriforge.model.statements import BlockingAssign  # noqa: PLC0415

    from .sv_functions import _replace_statements, iter_local_nodes  # noqa: PLC0415

    replacements: dict[int, object] = {}
    formats = scale.time_formats
    reals = _real_names(module) if formats else set()
    for node in iter_local_nodes(module):
        if isinstance(node, SystemTaskCall) and node.task_name == "$timeformat":
            number = formats.index(_timeformat_of(node, module, scale)) + 1
            replacements[id(node)] = BlockingAssign(_flag(module, scale), _lit8(number), loc=node.loc)
        elif isinstance(node, SystemTaskCall) and node.task_name == "$printtimescale":
            replacements[id(node)] = _print_timescale(node, module, scale)
        elif isinstance(node, FunctionCall) and node.name in ("$sscanf", "$fscanf"):
            _scan_time_fields(node, module, scale)
        elif formats and isinstance(node, (SystemTaskCall, FunctionCall)):
            _format_time_fields(node, module, scale, reals)
    if replacements:
        _replace_statements(module, replacements, set())
    if formats and module.name == scale.top and all(v.name != TIMEFORMAT_REG for v in module.variables):
        from veriforge.model.expressions import Range  # noqa: PLC0415

        module.variables.append(
            Variable(TIMEFORMAT_REG, VariableKind.REG, width=Range(_lit8(7), _lit8(0)), initial_value=_lit8(0))
        )
    return module


def _flag(module: Module, scale: TimeScale) -> Identifier:
    """``__vf_timeformat``, from *module* (``top.__vf_timeformat`` from another)."""
    if module.name == scale.top:
        return Identifier(TIMEFORMAT_REG)
    return Identifier(TIMEFORMAT_REG, hierarchy=[scale.top])


def _lit8(value: int) -> Literal:
    return Literal(value, width=8, original_text=f"8'd{value}")


def _print_timescale(call: SystemTaskCall, module: Module, scale: TimeScale) -> SystemTaskCall:
    """``$printtimescale[(path)]`` as Icarus prints it:
    ``Time scale of (top.u) is 1ns / 1ps``. A path to an instance prints its
    module's timescale; one to anything else (a signal, a block, a task) the
    timescale of the module holding it."""
    from veriforge.codegen.verilog_emitter import emit_expression  # noqa: PLC0415
    from veriforge.model.expressions import BitSelect, time_value_text  # noqa: PLC0415
    from veriforge.model.instances import Instance  # noqa: PLC0415

    from .display_format import MODULE_SCOPE_ATTR  # noqa: PLC0415

    target, name = module, "%m"
    if call.arguments:
        arg = call.arguments[0]
        base = arg.target if isinstance(arg, BitSelect) else arg
        path = emit_expression(base).replace(" ", "")
        parts = path.split(".")
        found: Module | None = scale.modules.get(parts[0])
        relative = found is None
        if relative:  # (in this module: printed from its scope, `top.u`)
            found, parts = module, [module.name, *parts]
        assert found is not None
        for part in parts[1:]:
            inst = next((i for i in found.find(Instance) if i.instance_name == part.split("[")[0]), None)
            child = scale.modules.get(inst.module_name) if inst is not None else None
            if child is None:
                break
            found = child
        if isinstance(arg, BitSelect):  # (Icarus: `v[0:0]` of a vector, `m[0]` of an array word)
            index = emit_expression(arg.index)
            decl = next((d for d in [*found.variables, *found.nets] if getattr(d, "name", None) == parts[-1]), None)
            unpacked = decl is not None and len(getattr(decl, "dimensions", []) or []) > getattr(
                decl, "packed_dim_count", 0
            )
            path += f"[{index}]" if unpacked else f"[{index}:{index}]"
        target, name = found, ("%m." if relative else "") + path.replace("%", "%%")
    unit, precision = target.timescale or DEFAULT
    text = f"Time scale of ({name}) is {time_value_text(unit)} / {time_value_text(precision)}"
    display = SystemTaskCall("$display", [StringLiteral(text)], loc=call.loc)
    display.attributes[MODULE_SCOPE_ATTR] = None  # (Icarus: the module's scope, not a named block's)
    return display


def _scan_time_fields(call: FunctionCall, module: Module, scale: TimeScale) -> None:
    """Each ``%t`` of a ``$sscanf``/``$fscanf`` format literal with the
    precision and scale of the format ``__vf_timeformat`` names
    (`scanf.time_spec`): a choice of format literals when the design has
    ``$timeformat`` calls."""
    from .scanf import time_spec  # noqa: PLC0415

    if len(call.arguments) < 2 or not isinstance(call.arguments[1], StringLiteral):  # noqa: PLR2004
        return
    text = call.arguments[1].value
    unit = (module.timescale or DEFAULT)[0]

    def encoded(fmt: tuple[int, int, str, int]) -> str | None:
        out: list[str] = []
        found = False
        i = 0
        while i < len(text):
            if text[i] != "%":
                out.append(text[i])
                i += 1
                continue
            j = i + 1
            while j < len(text) and (text[j].isdigit() or text[j] == "*"):
                j += 1
            if j < len(text) and text[j] in "tT":
                out.append(time_spec(text[i + 1 : j], fmt[1], fmt[0] - unit))
                found = True
            else:
                out.append(text[i : j + 1])
            i = j + 1
        return "".join(out) if found else None

    default = encoded((scale.precision, 0, "", 20))
    if default is None:
        return
    choice: Expression = StringLiteral(default)
    for number, fmt in enumerate(scale.time_formats, 1):
        choice = TernaryOp(
            BinaryOp("==", _flag(module, scale), _lit8(number)), StringLiteral(encoded(fmt) or default), choice
        )
    call.arguments[1] = choice


def _format_time_fields(call: SystemTaskCall | FunctionCall, module: Module, scale: TimeScale, reals: set[str]) -> None:
    """Each ``%t`` field of a display-family *call* as ``%s`` of its text in
    the format ``__vf_timeformat`` names."""
    import copy  # noqa: PLC0415

    name = (call.task_name if isinstance(call, SystemTaskCall) else call.name).lower()
    first = _first_format(call, name)
    if first is None:
        return
    default = (scale.precision, 0, "", 20)
    args = call.arguments
    i = first
    while i < len(args):
        arg = args[i]
        i += 1
        if not isinstance(arg, StringLiteral):
            continue
        pieces: list[str] = []
        last = 0
        for spec in _SPEC.finditer(arg.value):
            kind = spec.group(1).lower()
            if kind in _NO_ARGUMENT:
                continue
            if i >= len(args):
                break
            if kind == "t":
                flags, _, decimals = spec.group(0)[1:-1].partition(".")
                left = flags.startswith("-")
                digits_text = flags.lstrip("-+")
                zero = digits_text.startswith("0") and len(digits_text) > 1 and not left
                width = int(digits_text) if digits_text else None
                pieces += [arg.value[last : spec.start()], "%s"]
                last = spec.end()
                value = args[i]

                # (`%15.1t`: the precision replaces the format's decimals, as in Icarus)
                places = int(decimals or 0) if "." in spec.group(0) else None

                def digits(fmt: tuple[int, int, str, int], places: int | None = places) -> tuple[int, int, str, int]:
                    return fmt if places is None else (fmt[0], places, fmt[2], fmt[3])

                text = _time_text(value, digits(default), width, left, zero, scale.precision, reals)
                for number, fmt in enumerate(scale.time_formats, 1):
                    text = TernaryOp(
                        BinaryOp("==", _flag(module, scale), _lit8(number)),
                        _time_text(copy.deepcopy(value), digits(fmt), width, left, zero, scale.precision, reals),
                        text,
                    )
                args[i] = text
            i += 1
        if pieces:
            arg.value = "".join(pieces) + arg.value[last:]


def _first_format(call: SystemTaskCall | FunctionCall, name: str) -> int | None:
    """The index of a display-family call's first argument that may be a format."""
    if _DISPLAYS.match(name):
        return 1 if name.startswith("$f") else 0
    if name in _FIRST_FORMAT:
        if name == "$fatal" and call.arguments and isinstance(call.arguments[0], StringLiteral):
            return 0
        return _FIRST_FORMAT[name]
    return None


def _time_text(  # noqa: PLR0913
    ticks: Expression,
    fmt: tuple[int, int, str, int],
    width: int | None,
    left: bool,
    zero: bool,
    tick: int,
    reals: set[str],
) -> Expression:
    """The text of *ticks* in the format *fmt* = (units, precision, suffix,
    min_width): ``$sformatf`` of its ``10**-precision`` steps of the units,
    rounded half up, padded to *width* (None: min_width; 0: none), on the
    left (*left*) or with zeros (*zero*)."""
    import copy  # noqa: PLC0415

    units, digits, suffix, min_width = fmt
    exponent = tick - units + digits
    if _may_be_real(ticks, reals):
        scaled = (
            BinaryOp("*", ticks, _real_lit(10**exponent))
            if exponent >= 0
            else BinaryOp("/", ticks, _real_lit(10**-exponent))
        )
        steps: Expression = WidthCast(Literal(64, original_text="64"), scaled)  # (a real rounds half away from 0)
    elif exponent >= 0:
        steps = BinaryOp("*", ticks, _lit64(10**exponent))
    else:
        divisor = 10**-exponent
        steps = BinaryOp("/", BinaryOp("+", ticks, _lit64(divisor // 2)), _lit64(divisor))
    field = min_width if width is None else width
    tail = suffix.replace("%", "%%")
    whole = field - len(suffix) - (digits + 1 if digits else 0) if zero else 0
    number = f"%0{whole}d" if whole > 0 else "%0d"
    if digits == 0:
        text: Expression = FunctionCall("$sformatf", [StringLiteral(f"{number}{tail}"), steps])
    else:
        step = _lit64(10**digits)
        text = FunctionCall(
            "$sformatf",
            [
                StringLiteral(f"{number}.%0{digits}d{tail}"),
                BinaryOp("/", steps, step),
                BinaryOp("%", copy.deepcopy(steps), copy.deepcopy(step)),
            ],
        )
    if field and not zero:
        text = FunctionCall("$sformatf", [StringLiteral(f"%{'-' if left else ''}{field}s"), text])
    return text


def _real_lit(value: int) -> Literal:
    return Literal(float(value), original_text=f"{value}.0")
