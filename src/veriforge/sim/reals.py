"""``real`` / ``realtime`` (IEEE 1800-2017 6.12), lowered onto 64-bit vectors.

A real is held as its IEEE 754 double bit pattern in a ``[63:0]`` variable
(2-state: it starts at 0.0), and every real operation becomes a call of the
internal system function ``$__vf_real(op, a, b)``, which each engine
implements natively (`real_op` here for reference and vm; C doubles in
vm-fast and compiled). Negation (flip the sign bit) and truthiness (any bit
but the sign set) are plain Verilog. Operations on literals are folded here.

Typing follows the LRM: an operator with a real operand is real (``+ - * /
**``, unary ``-``/``+``, ``?:`` with a real branch; also ``%``, C's
``fmod``, which the LRM forbids and Icarus allows); a comparison of reals
is a 1-bit integer; ``!``, ``&&``, ``||`` and conditions test ``!= 0.0``.
An integral operand of a real operator is converted at its own
(self-determined) width and signedness, x/z bits read as 0 -- ``(a + b) *
1.0`` of two 8-bit regs wraps at 8 bits, as in Icarus and Verilator. A real
in an integral context (an integral assignment target, an index, a width
cast, ``%d``) rounds to the nearest integer, ties away from zero, as a
64-bit signed value; an infinity or NaN converts to x (Icarus). Bitwise,
shift, reduction, concatenation and select operations on a real are errors,
as in the LRM.

``$display``-family arguments that are real are wrapped in the marker
``$__vf_rdisp``, which `display_format.lower_display_args` (run later)
turns into the ``REAL_FLAG`` / ``REAL_ALT_FLAG`` format flags (an
unformatted real prints as C's ``%#g``, Icarus's default) or, under an
integer specifier, into the rounded integer printed unpadded (Icarus).

Icarus's ``$abs``/``$min``/``$max`` are real whatever their arguments;
Verilog-AMS's ``abs``/``min``/``max`` (`resolve_ams_functions`) are real
only with a real argument. ``$itor`` of a real rounds it to an integer
first (Icarus). ``atoreal`` (sim/strings.py) returns a double's bits.

A ``case`` on a real expression or item becomes ``case (1'b1)`` with real
``==`` items (``casez``/``casex`` of a real is an error, as in the LRM).

An integral operand wider than 64 bits converts through a 64-bit window
of it (`_wide_itor`), correctly rounded.
"""

from __future__ import annotations

import copy
import math
import struct
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.base import VerilogNode
from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    Mintypmax,
    PartSelect,
    Range,
    RangeSelect,
    Replication,
    StreamingConcatenation,
    StringLiteral,
    TernaryOp,
    UnaryOp,
    WidthCast,
)
from veriforge.model.statements import (
    BlockingAssign,
    CaseStatement,
    EventControl,
    NonblockingAssign,
    SensitivityEdge,
    SystemTaskCall,
    TaskEnable,
)
from veriforge.model.variables import Variable, VariableKind
from veriforge.semantics import expr_signed, expr_width

from .strings import ATOREAL

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.functions import FunctionDecl, TaskDecl

REAL_FUNC = "$__vf_real"
DISPLAY_MARKER = "$__vf_rdisp"

# `$__vf_real(op, a, b)` operations. a and b are double bit patterns, except
# ITOR_S/ITOR_U's a (an integer of b bits, b > 0) and the unary ops' b (0).
ITOR_S, ITOR_U, ADD, SUB, MUL, DIV, POW, LT, LE, EQ, RTOI, TRUNC = range(12)
# The real math functions (IEEE 1800-2017 20.8.2), as C's libm computes them
# (`$ln(0)` is -inf, a domain error NaN); ATAN2 and HYPOT take b, the rest
# ignore it.
(
    LN,
    LOG10,
    EXP,
    SQRT,
    FLOOR,
    CEIL,
    SIN,
    COS,
    TAN,
    ASIN,
    ACOS,
    ATAN,
    SINH,
    COSH,
    TANH,
    ASINH,
    ACOSH,
    ATANH,
    ATAN2,
    HYPOT,
) = range(12, 32)
FMOD = 32  # (`%` of reals: C's fmod, as Icarus)
CLOG2 = 33  # (`$clog2` of a real: `real_clog2`)
COMPARE_OPS = frozenset((LT, LE, EQ))  # (1-bit results; the others are 64 bits)
MATH_FUNCTIONS = {
    "$ln": LN,
    "$log10": LOG10,
    "$exp": EXP,
    "$sqrt": SQRT,
    "$floor": FLOOR,
    "$ceil": CEIL,
    "$sin": SIN,
    "$cos": COS,
    "$tan": TAN,
    "$asin": ASIN,
    "$acos": ACOS,
    "$atan": ATAN,
    "$sinh": SINH,
    "$cosh": COSH,
    "$tanh": TANH,
    "$asinh": ASINH,
    "$acosh": ACOSH,
    "$atanh": ATANH,
    "$atan2": ATAN2,
    "$hypot": HYPOT,
    "$pow": POW,
}
_MATH_BINARY = frozenset((ATAN2, HYPOT, POW))
# Verilog-AMS's math functions (Icarus's `-gverilog-ams`), as
# `resolve_ams_functions` renames them: `abs`/`min`/`max` keep an integer
# integral, the others are the real math functions (`log` is `$log10`).
_AMS_FUNCTIONS = {
    "abs": "$__vf_ams_abs",
    "min": "$__vf_ams_min",
    "max": "$__vf_ams_max",
    "ln": "$ln",
    "log": "$log10",
    **{f: f"${f}" for f in ("exp", "sqrt", "pow", "floor", "ceil", "hypot", "atan2")},
    **{f"{a}{f}{h}": f"${a}{f}{h}" for f in ("sin", "cos", "tan") for a in ("", "a") for h in ("", "h")},
}
_ABS_MIN_MAX = frozenset(("$abs", "$min", "$max", "$__vf_ams_abs", "$__vf_ams_min", "$__vf_ams_max"))
_OUTPUT_ARG_FUNCTIONS = frozenset(("$sscanf", "$value$plusargs", "$fscanf"))
_BINARY = {"+": ADD, "-": SUB, "*": MUL, "/": DIV, "**": POW, "%": FMOD}
_SIGN = 1 << 63
# Every NaN a real operation makes (C and Python alike would otherwise keep
# the hardware's sign: x86's 0.0/0.0 is -nan).
CANONICAL_NAN = 0x7FF8000000000000
_MASK64 = (1 << 64) - 1
_DISPLAY_TASKS = {"$display", "$write", "$monitor", "$strobe", "$info", "$warning", "$error", "$fatal"}
_FILE_TASKS = {"$fdisplay", "$fwrite"}
_RADIX_TASKS = {
    f"{base}{radix}"
    for base in ("$display", "$write", "$strobe", "$monitor", "$fdisplay", "$fwrite")
    for radix in "hbo"
}
_SKIP_SLOTS = {"_parse_tree", "attributes", "comments", "loc", "parent", "drivers", "loads"}


# ── The operations (reference and vm; vm-fast and compiled mirror them in C) ──


def to_bits(x: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", x))[0]


def from_bits(bits: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", bits & _MASK64))[0]


def real_to_int(x: float, *, truncate: bool = False) -> int:
    """*x* as a 64-bit two's complement integer: rounded half away from zero
    (an assignment's conversion) or truncated (`$rtoi`); the exact value
    modulo 2**64 when it doesn't fit, as `i = 1e10;` keeps its low 32 bits
    in Icarus. NaN and infinities give 0."""
    if math.isnan(x) or math.isinf(x):
        return 0
    return exact_int(x, truncate=truncate) & _MASK64


def exact_int(x: float, *, truncate: bool = False) -> int:
    """The finite *x* rounded half away from zero (or truncated), exactly."""
    n = math.trunc(x)  # (exact: a double's fraction is exact)
    if not truncate and abs(x - n) >= 0.5:  # noqa: PLR2004
        n += 1 if x > 0 else -1
    return n


def int_to_real(val: int, mask: int, width: int, *, signed: bool) -> float:
    """An integer operand as a double: x/z bits read as 0."""
    width = max(width, 1)
    v = val & ~mask & ((1 << width) - 1)
    if signed and v >> (width - 1):
        v -= 1 << width
    try:
        return float(v)
    except OverflowError:
        return -math.inf if v < 0 else math.inf


def _divide(a: float, b: float) -> float:
    if b != 0.0:
        return a / b
    if a == 0.0 or math.isnan(a):
        return math.nan
    return math.copysign(math.inf, a) * math.copysign(1.0, b)


def _power(a: float, b: float) -> float:
    try:
        return math.pow(a, b)
    except OverflowError:
        return math.inf if a > 0 or (float(b).is_integer() and int(b) % 2 == 0) else -math.inf
    except ValueError:  # (a negative base to a fractional power; 0 ** negative)
        return math.inf if a == 0.0 else math.nan


def _log(f: Callable[[float], float]) -> Callable[[float], float]:
    def g(x: float) -> float:
        if x == 0.0:
            return -math.inf
        if not x > 0.0:  # (negative or NaN)
            return math.nan
        return f(x)

    return g


def _rounding(f: Callable[[float], int]) -> Callable[[float], float]:
    return lambda x: x if math.isinf(x) or math.isnan(x) else float(f(x))


def _atanh(x: float) -> float:
    if abs(x) == 1.0:
        return math.copysign(math.inf, x)
    return math.atanh(x)


_MATH_UNARY: dict[int, Callable[[float], float]] = {
    LN: _log(math.log),
    LOG10: _log(math.log10),
    EXP: math.exp,
    SQRT: math.sqrt,
    FLOOR: _rounding(math.floor),
    CEIL: _rounding(math.ceil),
    SIN: math.sin,
    COS: math.cos,
    TAN: math.tan,
    ASIN: math.asin,
    ACOS: math.acos,
    ATAN: math.atan,
    SINH: math.sinh,
    COSH: math.cosh,
    TANH: math.tanh,
    ASINH: math.asinh,
    ACOSH: math.acosh,
    ATANH: _atanh,
}


def _math(op: int, x: float, y: float) -> float:
    """A math function as C's libm gives it: Python raises where C returns
    NaN (a domain error) or an infinity (overflow)."""
    try:
        if op == ATAN2:
            return math.atan2(x, y)
        if op == HYPOT:
            return math.hypot(x, y)
        return _MATH_UNARY[op](x)
    except ValueError:
        return math.nan
    except OverflowError:
        return math.copysign(math.inf, x) if op == SINH else math.inf


def real_clog2(x: float) -> int:
    """``$clog2`` of a finite real, as Icarus: of *x* rounded half away from
    zero; a negative value at its signed width, at least 32 bits, then
    unsigned (`$clog2(-1.0)` is 32, `$clog2(-1e15)` 51, `$clog2(1e20)` 67).
    It was the clog2 of the double's bit pattern (64; ivtest clog2)."""
    n = math.trunc(x)
    if abs(x - n) >= 0.5:  # noqa: PLR2004
        n += 1 if x > 0 else -1
    if n < 0:
        width = max(32, (-n - 1).bit_length() + 1)
        n &= (1 << width) - 1
    return (n - 1).bit_length() if n > 0 else 0


def real_op(op: int, a: int, a_mask: int, a_width: int, b: int) -> tuple[int, int]:
    """``$__vf_real(op, a, b)``: (value, width). *a_mask* matters only to
    ITOR_S/ITOR_U (a real's bits are never x)."""
    if op in (ITOR_S, ITOR_U):
        return to_bits(int_to_real(a, a_mask, b or a_width, signed=op == ITOR_S)), 64
    x = from_bits(a)
    if op == RTOI:
        return real_to_int(x), 64
    if op == TRUNC:
        return real_to_int(x, truncate=True), 64
    if op == CLOG2:
        return (real_clog2(x) if math.isfinite(x) else 0), 64
    y = from_bits(b)
    if op == LT:
        return int(x < y), 1
    if op == LE:
        return int(x <= y), 1
    if op == EQ:
        return int(x == y), 1
    if op == ADD:
        r = x + y
    elif op == SUB:
        r = x - y
    elif op == MUL:
        r = x * y
    elif op == DIV:
        r = _divide(x, y)
    elif op == POW:
        r = _power(x, y)
    elif LN <= op <= HYPOT:
        r = _math(op, x, y)
    elif op == FMOD:
        r = math.nan if y == 0.0 or math.isinf(x) or math.isnan(x) or math.isnan(y) else math.fmod(x, y)
    else:
        raise ValueError(f"$__vf_real: unknown operation {op}")
    return (CANONICAL_NAN if math.isnan(r) else to_bits(r)), 64


def real_call_width(call: FunctionCall) -> int:
    """The width of a ``$__vf_real`` call's result."""
    op = call.arguments[0]
    return 1 if isinstance(op, Literal) and op.value in COMPARE_OPS else 64


# ── The lowering ─────────────────────────────────────────────────────────


_RADIX = {"b": 2, "o": 8, "d": 10, "h": 16}


def _lit64(bits: int) -> Literal:
    return Literal(bits & _MASK64, width=64, base="h", original_text=f"64'h{bits & _MASK64:016x}")


def _lit32(value: int) -> Literal:
    return Literal(value, width=32, original_text=f"32'd{value}")


def _call(op: int, a: Expression, b: Expression | None = None) -> Expression:
    """``$__vf_real(op, a, b)``, folded when *a* and *b* are literals."""
    b = b if b is not None else _lit64(0)
    if op not in (ITOR_S, ITOR_U) and _is_lit(a) and _is_lit(b):
        value, width = real_op(op, _lit_int(a), 0, 64, _lit_int(b))
        return Literal(value, width=width, original_text=f"{width}'h{value:x}")
    return FunctionCall(REAL_FUNC, [_lit32(op), a, b])


def _lit_int(e: Expression) -> int:
    """A literal's integer value (callers check `_is_lit` first)."""
    return int(e.value)  # type: ignore[attr-defined]


def _is_lit(e: Expression) -> bool:
    return isinstance(e, Literal) and isinstance(e.value, int) and not e.is_x and not e.is_z


def _neg(a: Expression) -> Expression:
    if _is_lit(a):
        return _lit64(_lit_int(a) ^ _SIGN)
    return BinaryOp("^", a, _lit64(_SIGN))


def _truth(a: Expression) -> Expression:
    """1 when the double *a* isn't +/-0.0 (NaN is true)."""
    return BinaryOp("!=", BinaryOp("&", a, _lit64(_SIGN - 1)), _lit64(0))


_EXPONENT = 0x7FF0000000000000


def _as_signed_int(real: Expression, op: int = RTOI, width: int = 64) -> Expression:
    """The double *real* as a signed integer of *width* bits (`RTOI`:
    rounded; `TRUNC`: truncated), x for an infinity or NaN, as in Icarus (it
    was 0)."""

    def converted(value: Expression) -> Expression:
        call = _call(op, value)
        return FunctionCall("$signed", [call if width == 64 else WidthCast(_lit32(width), call)])  # noqa: PLR2004

    unknown = Literal("x", width=width, base="b", signed=True, is_x=True, original_text=f"{width}'sbx")
    if _is_lit(real):
        return unknown if _lit_int(real) & _EXPONENT == _EXPONENT else converted(real)
    finite = BinaryOp("!=", BinaryOp("&", real, _lit64(_EXPONENT)), _lit64(_EXPONENT))
    return TernaryOp(finite, converted(copy.deepcopy(real)), unknown)


def _wide_itor(x: Expression, width: int, *, signed: bool) -> Expression:
    """The integral *x* of *width* > 64 bits as a double, correctly rounded,
    in Verilog the engines' 64-bit `ITOR_U` runs: a 64-bit window of it whose
    top 9 bits hold its leading one (so at least 55 significant bits, the
    round bit among them), every bit below the window ORed into the window's
    bit 0 (a sticky bit), converted, then scaled by the window's exact power
    of two. A signed negative *x* converts its magnitude, negated. (It raised
    NotImplementedError; ivtest pr2913404.) *x* is repeated, so a function
    call in it is refused; its x/z bits aren't read as 0 as a narrower
    operand's are."""
    if any(isinstance(n, FunctionCall) and not n.is_system for n in x.walk()):
        raise NotImplementedError(f"converting a {width}-bit integer expression with a function call to real")

    def lit(value: int) -> Literal:
        return Literal(value, width=width, original_text=f"{width}'h{value:x}")

    def unsigned(v: Expression) -> Expression:
        out: Expression = FunctionCall(REAL_FUNC, [_lit32(ITOR_U), WidthCast(_lit32(64), copy.deepcopy(v)), _lit32(64)])
        for shift in range(width % 8 or 8, width - 63, 8):
            window = BinaryOp(
                "|",
                WidthCast(_lit32(64), BinaryOp(">>", copy.deepcopy(v), _lit32(shift))),
                UnaryOp("|", BinaryOp("&", copy.deepcopy(v), lit((1 << shift) - 1))),
            )
            converted = FunctionCall(REAL_FUNC, [_lit32(ITOR_U), window, _lit32(64)])
            scaled = _call(MUL, converted, _lit64(to_bits(2.0**shift)))
            top = BinaryOp("!=", BinaryOp(">>", copy.deepcopy(v), _lit32(shift + 55)), lit(0))
            out = TernaryOp(top, scaled, out)
        return out

    if not signed:
        return unsigned(x)
    negative = BinaryOp("!=", BinaryOp(">>", copy.deepcopy(x), _lit32(width - 1)), lit(0))
    magnitude = WidthCast(_lit32(width), UnaryOp("-", copy.deepcopy(x)))
    return TernaryOp(negative, _neg(unsigned(magnitude)), unsigned(x))


def _wide_rtoi(real: Expression, width: int) -> Expression:
    """The double *real* as a signed integer of *width* > 64 bits: one of
    magnitude 2**63 or more is an integer, scaled down exactly by a power of
    two into `RTOI`'s 64-bit range, converted and shifted back (`<<<`); a
    smaller one rounds as before. x for an infinity or NaN. (It was rounded
    as a 64-bit value, so `r = 2.0**64; u65 = r;` gave 0; ivtest pr2913404.)"""

    def extended(value: Expression) -> Expression:
        # Sign-extended by a concatenation, so the result is *width* bits
        # whatever the context (a `WidthCast` becomes a >64-bit function
        # argument the compiled engine can't bind).
        zero = Literal(0, width=64, base="d", signed=True, original_text="64'sd0")
        negative = BinaryOp("<", _as_signed_int(copy.deepcopy(value)), zero)
        return Concatenation([Replication(_lit32(width - 64), negative), _as_signed_int(value)])

    magnitude = BinaryOp("&", copy.deepcopy(real), _lit64(_SIGN - 1))
    out = extended(copy.deepcopy(real))
    for shift in range(8, width - 54, 8):
        big = _call(LE, _lit64(to_bits(2.0 ** (shift + 55))), copy.deepcopy(magnitude))
        scaled = _call(MUL, copy.deepcopy(real), _lit64(to_bits(2.0**-shift)))
        out = TernaryOp(big, BinaryOp("<<<", extended(scaled), _lit32(shift)), out)
    # An infinity or NaN (exponent all ones) converts to x in every bit, not
    # to a 64-bit x shifted left.
    non_finite = BinaryOp(">=", copy.deepcopy(magnitude), _lit64(_EXPONENT))
    unknown = Literal("x", width=width, base="b", is_x=True, original_text=f"{width}'bx")
    return TernaryOp(non_finite, unknown, out)


class _Scope:
    """Which names are real (and the values of real parameters) in a module
    or a function/task body, plus the width/signedness lookups `itor` needs."""

    def __init__(  # noqa: PLR0913
        self,
        reals: set[str],
        params: dict[str, int],
        real_memories: dict[str, int],
        functions: dict[str, FunctionDecl],
        tasks: dict[str, TaskDecl],
        widths: dict[str, int],
        signed: set[str],
        env: dict[str, int],
    ) -> None:
        self.reals = reals
        self.params = params  # name -> bits
        self.real_memories = real_memories  # name -> number of unpacked dimensions
        self.functions = functions
        self.tasks = tasks
        self.widths = widths
        self.signed = signed
        self.env = env
        # Parameters whose value is a literal with x/z bits (the constant
        # evaluator holds none): converted to real, those bits read as 0.
        self.xz_params: dict[str, Literal] = {}
        # Which ports of each function and task are real, and which functions
        # return one: taken before any is lowered (lowering one makes its real
        # ports and result 64-bit vectors, so a call in a function lowered
        # after it rounded its real argument: br_mw20171108).
        subs: list[FunctionDecl | TaskDecl] = [*functions.values(), *tasks.values()]
        self.real_ports = {sub.name: [_is_real_port(p) for p in sub.ports] for sub in subs}
        self.real_results = {f.name for f in functions.values() if f.return_kind in ("real", "realtime")}

    def child(self, reals: set[str], not_real: set[str], widths: dict[str, int], signed: set[str]) -> _Scope:
        out = copy.copy(self)
        out.reals = (self.reals - not_real) | reals
        out.params = {k: v for k, v in self.params.items() if k not in not_real | reals}
        out.real_memories = {k: v for k, v in self.real_memories.items() if k not in not_real | reals}
        out.widths = {**self.widths, **widths}
        out.signed = (self.signed - not_real) | signed
        return out


class _Lowerer:
    def __init__(self, scope: _Scope) -> None:
        self.scope = scope

    # Expressions: lower(e) -> (lowered, is_real)

    def real(self, e: Expression) -> Expression:
        """*e* as a double bit pattern."""
        out, is_real = self.lower(e)
        if is_real:
            return out
        width = expr_width(e, lambda n: self.scope.widths.get(n, 32), self.scope.env)
        signed = self._signed(e)
        if isinstance(out, Identifier) and not out.hierarchy and out.name in self.scope.xz_params:
            out = self.scope.xz_params[out.name]
        if isinstance(out, Literal) and (out.is_x or out.is_z) and isinstance(out.value, str) and out.base in _RADIX:
            digits = "".join("0" if c in "xXzZ?" else c for c in out.value.replace("_", ""))
            out = Literal(int(digits, _RADIX[out.base]), width=out.width, original_text=digits)
        if _is_lit(out):
            value = to_bits(int_to_real(_lit_int(out), 0, width, signed=signed))
            return _lit64(value)
        if width > 64:  # noqa: PLR2004
            return _wide_itor(out, width, signed=signed)
        return FunctionCall(REAL_FUNC, [_lit32(ITOR_S if signed else ITOR_U), out, _lit32(width)])

    def integral(self, e: Expression, width: int = 64) -> Expression:
        """*e* in an integral context (a real rounds; for a target of *width*
        bits, wider than 64: `_wide_rtoi`)."""
        out, is_real = self.lower(e)
        if not is_real:
            return out
        return _wide_rtoi(out, width) if width > 64 else _as_signed_int(out)  # noqa: PLR2004

    def condition(self, e: Expression) -> Expression:
        out, is_real = self.lower(e)
        return _truth(out) if is_real else out

    def _width(self, e: Expression) -> int:
        try:
            return expr_width(e, lambda n: self.scope.widths.get(n, 32), self.scope.env)
        except Exception:  # noqa: BLE001 -- unusual target: as 64 bits
            return 64

    def _signed(self, e: Expression) -> bool:
        try:
            return expr_signed(
                e,
                lambda n: n in self.scope.signed,
                lambda f: bool(getattr(self.scope.functions.get(f), "signed", False)),
            )
        except Exception:  # noqa: BLE001 -- unusual expression: unsigned
            return False

    def lower(self, e: Expression) -> tuple[Expression, bool]:  # noqa: PLR0911, PLR0912
        scope = self.scope
        if isinstance(e, Literal):
            if isinstance(e.value, float):
                return _lit64(to_bits(e.value)), True
            return e, False
        if isinstance(e, Identifier):
            name = ".".join([*e.hierarchy, e.name]) if e.hierarchy else e.name
            if name in scope.params:
                return _lit64(scope.params[name]), True
            if name in scope.reals:
                return e, True
            return e, False
        if isinstance(e, BitSelect):
            node: Expression = e
            depth = 0
            while isinstance(node, BitSelect):
                node = node.target
                depth += 1
            root = _name(node)
            if root is not None and (root in scope.reals or root in scope.params):
                raise TypeError(f"bit-select of real {root!r}")
            target, _ = self.lower(e.target) if isinstance(e.target, BitSelect) else (e.target, False)
            new = BitSelect(target, self.integral(e.index), loc=e.loc)
            is_real = root is not None and scope.real_memories.get(root) == depth
            return new, is_real
        if isinstance(e, (RangeSelect, PartSelect)):
            root = _name(e.target)
            if root is not None and (root in scope.reals or root in scope.params or root in scope.real_memories):
                raise TypeError(f"part-select of real {root!r}")
            return self._generic(e), False
        if isinstance(e, UnaryOp):
            operand, is_real = self.lower(e.operand)
            if not is_real:
                return UnaryOp(e.op, operand, loc=e.loc), False
            if e.op == "-":
                return _neg(operand), True
            if e.op == "+":
                return operand, True
            if e.op == "!":
                return UnaryOp("!", _truth(operand), loc=e.loc), False
            raise TypeError(f"operator {e.op!r} on a real operand")
        if isinstance(e, BinaryOp):
            return self._binary(e)
        if isinstance(e, TernaryOp):
            cond = self.condition(e.condition)
            t, t_real = self.lower(e.true_expr)
            f, f_real = self.lower(e.false_expr)
            if t_real or f_real:
                return TernaryOp(cond, self.real(e.true_expr), self.real(e.false_expr), loc=e.loc), True
            return TernaryOp(cond, t, f, loc=e.loc), False
        if isinstance(e, FunctionCall):
            return self._function(e)
        if isinstance(e, WidthCast):
            return WidthCast(e.width, self.integral(e.operand), loc=e.loc), False
        if isinstance(e, Mintypmax):
            return self.lower(e.typ_val)
        if isinstance(e, (Concatenation, Replication, StreamingConcatenation)):
            for part in e.walk():
                if part is not e and isinstance(part, Expression) and self._is_real_leaf(part):
                    raise TypeError("a real operand in a concatenation")
            return self._generic(e), False
        if isinstance(e, StringLiteral):
            return e, False
        return self._generic(e), False

    def _is_real_leaf(self, e: Expression) -> bool:
        return (isinstance(e, Literal) and isinstance(e.value, float)) or (
            isinstance(e, Identifier) and (e.name in self.scope.reals or e.name in self.scope.params)
        )

    def _generic(self, e: Expression) -> Expression:
        """Lower every sub-expression of *e* in an integral context."""
        out = copy.copy(e)
        _map_children(out, self.integral)
        return out

    def _binary(self, e: BinaryOp) -> tuple[Expression, bool]:
        op = e.op
        if op in ("&&", "||"):
            return BinaryOp(op, self.condition(e.left), self.condition(e.right), loc=e.loc), False
        left, l_real = self.lower(e.left)
        right, r_real = self.lower(e.right)
        if not (l_real or r_real):
            return BinaryOp(op, left, right, loc=e.loc), False
        if op in _BINARY:
            return _call(_BINARY[op], self.real(e.left), self.real(e.right)), True
        a, b = self.real(e.left), self.real(e.right)
        if op == "<":
            return _call(LT, a, b), False
        if op == "<=":
            return _call(LE, a, b), False
        if op == ">":
            return _call(LT, b, a), False
        if op == ">=":
            return _call(LE, b, a), False
        if op in ("==", "==="):
            return _call(EQ, a, b), False
        if op in ("!=", "!=="):
            return UnaryOp("!", _call(EQ, a, b)), False
        raise TypeError(f"operator {op!r} on a real operand")

    def _function(self, e: FunctionCall) -> tuple[Expression, bool]:  # noqa: PLR0911
        name = e.name.lower()
        args = e.arguments
        if e.name in (REAL_FUNC, DISPLAY_MARKER):
            return e, e.name == REAL_FUNC and real_call_width(e) == 64  # noqa: PLR2004 -- (already lowered)
        if name == "$realtime":
            return FunctionCall(REAL_FUNC, [_lit32(ITOR_U), FunctionCall("$time", []), _lit32(64)]), True
        if name == "$itor" and args:
            inner, is_real = self.lower(args[0])
            if is_real:  # (Icarus rounds a real argument to an integer first; NaN and infinities give 0)
                return FunctionCall(REAL_FUNC, [_lit32(ITOR_S), _call(RTOI, inner), _lit32(64)]), True
            return self.real(args[0]), True
        if name in _ABS_MIN_MAX:
            return self._abs_min_max(e)
        if name == ATOREAL:
            return FunctionCall(e.name, [self.integral(a) for a in args], loc=e.loc), True
        if name == "$clog2" and args:
            inner, is_real = self.lower(args[0])
            if is_real:  # (x for an infinity or NaN, as Icarus)
                return _as_signed_int(inner, CLOG2, 32), False
            return FunctionCall(e.name, [inner], loc=e.loc), False
        if name == "$rtoi" and args:
            return _as_signed_int(self.real(args[0]), TRUNC, 32), False
        if name == "$realtobits" and args:
            return self.real(args[0]), False
        if name == "$bitstoreal" and args:
            return WidthCast(_lit32(64), self.integral(args[0])), True
        math_op = MATH_FUNCTIONS.get(name)
        if math_op is not None and len(args) == (2 if math_op in _MATH_BINARY else 1):
            second = self.real(args[1]) if math_op in _MATH_BINARY else None
            return _call(math_op, self.real(args[0]), second), True
        if name in ("$signed", "$unsigned") and args:
            inner, is_real = self.lower(args[0])
            if is_real:
                raise TypeError(f"{e.name} of a real")
            return FunctionCall(e.name, [inner], loc=e.loc), False
        if name == "$sformatf":  # (its real arguments marked, as a display task's: `_system_task`)
            out: list[Expression] = []
            for arg in args:
                if isinstance(arg, StringLiteral):
                    out.append(arg)
                    continue
                lowered, is_real = self.lower(arg)
                out.append(FunctionCall(DISPLAY_MARKER, [lowered]) if is_real else lowered)
            call = FunctionCall(e.name, out, loc=e.loc)
            call.attributes = dict(e.attributes)  # (its instance scope, for `%m`: display_format)
            return call, False
        if name in _OUTPUT_ARG_FUNCTIONS:
            # (An output argument stays a name: a real one gets the double's bits.)
            out = [a if self.is_real_target(a) else self.integral(a) for a in args]
            if name == "$value$plusargs" and len(args) == 2 and self.is_real_target(args[1]):  # noqa: PLR2004
                # (An internal third argument: the target is a real, which
                # takes a `%d` as a real and gives a `%f` to a vector rounded.)
                out.append(Literal(1, width=1, original_text="1'b1"))
            elif name in ("$sscanf", "$fscanf"):
                # (A trailing marker of the real targets: scanf.scan_targets.)
                from .scanf import REAL_TARGETS  # noqa: PLC0415

                reals = sum(1 << k for k, a in enumerate(args[2:]) if self.is_real_target(a))
                if reals and not (isinstance(args[-1], Literal) and args[-1].original_text == REAL_TARGETS):
                    out.append(Literal(reals, width=max(len(args) - 2, 1), original_text=REAL_TARGETS))
            call = FunctionCall(e.name, out, loc=e.loc)
            call.attributes = dict(e.attributes)  # (its instance scope, for `%m`: display_format)
            return call, False
        func = self.scope.functions.get(e.name)
        if func is not None:
            real_ports = self.scope.real_ports.get(e.name, [])
            new_args = [
                self.real(a) if i < len(real_ports) and real_ports[i] else self.integral(a) for i, a in enumerate(args)
            ]
            return FunctionCall(e.name, new_args, loc=e.loc), e.name in self.scope.real_results
        return FunctionCall(e.name, [self.integral(a) for a in args], loc=e.loc), False

    def _abs_min_max(self, e: FunctionCall) -> tuple[Expression, bool]:
        """``$abs``/``$min``/``$max`` (Icarus's, real whatever their
        arguments: ``$abs(-3)`` is 3.0, an x argument reads 0.0) and
        Verilog-AMS ``abs``/``min``/``max`` (`resolve_ams_functions`: of
        integers an integer, ``abs(8'sbx)`` x)."""
        name = e.name.lower()
        count = 1 if name.endswith("abs") else 2
        if len(e.arguments) != count:
            raise ValueError(f"{e.name} takes {count} argument{'s' if count > 1 else ''}")
        lowered = [self.lower(a) for a in e.arguments]
        if not name.startswith("$__vf_ams_") or any(is_real for _, is_real in lowered):
            a = self.real(e.arguments[0])
            if count == 1:  # (fabs: the sign bit cleared)
                return (_lit64(_lit_int(a) & ~_SIGN) if _is_lit(a) else BinaryOp("&", a, _lit64(_SIGN - 1))), True
            b = self.real(e.arguments[1])
            less = _call(LT, a, b) if name.endswith("min") else _call(LT, b, a)
            if _is_lit(less):
                return (a if _lit_int(less) else b), True
            return TernaryOp(less, copy.deepcopy(a), copy.deepcopy(b)), True
        (a, _), *rest = lowered
        if count == 1:
            negative = BinaryOp("<", a, Literal(0, width=32, signed=True, original_text="0"))
            return TernaryOp(negative, UnaryOp("-", copy.deepcopy(a)), copy.deepcopy(a), loc=e.loc), False
        b = rest[0][0]
        less = BinaryOp("<", a, b) if name.endswith("min") else BinaryOp("<", b, a)
        return TernaryOp(less, copy.deepcopy(a), copy.deepcopy(b), loc=e.loc), False

    def is_real_target(self, lhs: Expression) -> bool:
        if isinstance(lhs, Identifier):
            full = ".".join([*lhs.hierarchy, lhs.name]) if lhs.hierarchy else lhs.name
            return full in self.scope.reals
        if isinstance(lhs, BitSelect):
            node: Expression = lhs
            depth = 0
            while isinstance(node, BitSelect):
                node = node.target
                depth += 1
            root = _name(node)
            return root is not None and self.scope.real_memories.get(root) == depth
        return False

    def target(self, lhs: Expression) -> Expression:
        """An assignment target with its indices lowered."""
        if isinstance(lhs, BitSelect):
            inner = self.target(lhs.target) if isinstance(lhs.target, BitSelect) else lhs.target
            return BitSelect(inner, self.integral(lhs.index), loc=lhs.loc)
        if isinstance(lhs, Identifier):
            return lhs
        return self._generic(lhs)

    # Statements

    def statement(self, obj: object) -> None:  # noqa: PLR0912
        if isinstance(obj, (BlockingAssign, NonblockingAssign, ContinuousAssign)):
            real_target = self.is_real_target(obj.lhs)
            obj.rhs = self.real(obj.rhs) if real_target else self.integral(obj.rhs, self._width(obj.lhs))
            obj.lhs = self.target(obj.lhs)
            return
        if isinstance(obj, SystemTaskCall):
            self._system_task(obj)
            return
        if isinstance(obj, TaskEnable):
            task = self.scope.tasks.get(obj.task_name)
            real_ports = self.scope.real_ports.get(obj.task_name, [])
            args: list[Expression] = []
            for i, a in enumerate(obj.arguments):
                port = task.ports[i] if task is not None and i < len(task.ports) else None
                real_port = i < len(real_ports) and real_ports[i]
                if port is not None and getattr(port.direction, "value", "input") != "input":
                    if real_port != self.is_real_target(a):
                        raise NotImplementedError("a task output port and its argument differ in real-ness")
                    args.append(self.target(a))
                elif port is not None and real_port:
                    args.append(self.real(a))
                else:
                    args.append(self.integral(a))
            obj.arguments = args
            return
        if isinstance(obj, CaseStatement):
            exprs = [obj.expression, *(v for item in obj.items for v in item.values)]
            if any(self.lower(x)[1] for x in exprs):
                # (`case (r) 1.5: ...`: `case (1'b1) r == 1.5: ...`; every pair compared as
                # reals, `3'sb110` too; the case expression is evaluated per item)
                if obj.case_type != "case":
                    raise NotImplementedError(f"{obj.case_type} on a real expression")
                subject = obj.expression
                for item in obj.items:
                    item.values = [_call(EQ, self.real(copy.deepcopy(subject)), self.real(v)) for v in item.values]
                obj.expression = Literal(1, width=1, base="b", original_text="1'b1")
        if isinstance(obj, (SensitivityEdge, EventControl)):
            if isinstance(obj, EventControl):
                self.statement(obj.body) if obj.body is not None else None
            return
        if isinstance(obj, Variable):
            return  # (declarations: see _declarations)
        for slot in _slots(obj):
            value = getattr(obj, slot, None)
            if isinstance(value, Expression):
                setattr(obj, slot, self.condition(value) if slot == "condition" else self.integral(value))
            elif isinstance(value, VerilogNode):
                self.statement(value)
            elif isinstance(value, list):
                for i, item in enumerate(value):
                    if isinstance(item, Expression):
                        value[i] = self.integral(item)
                    elif isinstance(item, VerilogNode):
                        self.statement(item)

    def _system_task(self, task: SystemTaskCall) -> None:
        name = task.task_name.lower()
        keep = 1 if name in _FILE_TASKS or (name[:-1] in _FILE_TASKS and name in _RADIX_TASKS) else 0
        if name not in _DISPLAY_TASKS | _FILE_TASKS | _RADIX_TASKS:
            task.arguments = [self.integral(a) for a in task.arguments]
            return
        out: list[Expression] = []
        for i, arg in enumerate(task.arguments):
            if i < keep or isinstance(arg, StringLiteral):
                out.append(self.integral(arg) if not isinstance(arg, StringLiteral) else arg)
                continue
            lowered, is_real = self.lower(arg)
            out.append(FunctionCall(DISPLAY_MARKER, [lowered]) if is_real else lowered)
        task.arguments = out


def _slots(obj: object) -> list[str]:
    out: list[str] = []
    for klass in type(obj).__mro__:
        out.extend(s for s in getattr(klass, "__slots__", ()) if s not in _SKIP_SLOTS)
    return out


def _map_children(obj: object, fn: Callable[[Expression], Expression]) -> None:
    for slot in _slots(obj):
        value = getattr(obj, slot, None)
        if isinstance(value, Expression):
            setattr(obj, slot, fn(value))
        elif isinstance(value, list):
            setattr(obj, slot, [fn(v) if isinstance(v, Expression) else v for v in value])


def _name(e: Expression) -> str | None:
    if isinstance(e, Identifier):
        return ".".join([*e.hierarchy, e.name]) if e.hierarchy else e.name
    return None


def _is_real_kind(decl: object) -> bool:
    kind = getattr(decl, "kind", None)
    if kind in (VariableKind.REAL, VariableKind.REALTIME):
        return True
    return getattr(decl, "data_type", None) in ("real", "realtime")


def _is_real_port(port: object) -> bool:
    return getattr(port, "data_type", None) in ("real", "realtime")


def _mentions_real(module: Module) -> bool:
    from .sv_functions import iter_nodes  # noqa: PLC0415

    for node in iter_nodes(module, set()):
        if isinstance(node, Literal) and isinstance(node.value, float):
            return True
        if isinstance(node, (Variable,)) and _is_real_kind(node):
            return True
        if getattr(node, "data_type", None) in ("real", "realtime"):
            return True
        if getattr(node, "param_type", None) in ("real", "realtime"):
            return True
        if getattr(node, "return_kind", None) in ("real", "realtime"):
            return True
        if isinstance(node, FunctionCall) and (
            node.name.lower() in ("$realtime", "$itor", "$rtoi", "$realtobits", "$bitstoreal", ATOREAL)
            or node.name.lower() in MATH_FUNCTIONS
            or node.name.lower() in _ABS_MIN_MAX
        ):
            return True
    return False


# cm:7b2e4d
def resolve_ams_functions(module: Module) -> Module:
    """Verilog-AMS's math functions (``abs``, ``min``, ``max``, ``sqrt``,
    ``ln``, ``log``, ``pow``, ...; Icarus with ``-gverilog-ams``) as the
    system functions `lower_reals` lowers, in place: a call of one of those
    names the module doesn't declare a function of (each was an undeclared
    function before). ``abs``/``min``/``max`` of integers stay integral
    (``abs(8'sb1111_1011)`` is 5, ``abs`` of an x value x), unlike Icarus's
    ``$abs``/``$min``/``$max``, which are real."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    declared = {f.name for f in module.functions}
    for node in iter_nodes(module, set()):
        if (
            isinstance(node, FunctionCall)
            and not node.is_system
            and node.name in _AMS_FUNCTIONS
            and node.name not in declared
        ):
            node.name = _AMS_FUNCTIONS[node.name]
            node.is_system = True
    return module


def _width_of_decl(decl: object, env: dict[str, int]) -> int:
    from veriforge.semantics import range_width  # noqa: PLC0415
    from veriforge.model.variables import INTEGER_ATOM_WIDTHS  # noqa: PLC0415

    if _is_real_kind(decl):
        return 64
    width = getattr(decl, "width", None)
    if width is not None:
        return range_width(width, env)
    kind = getattr(decl, "kind", None)
    if isinstance(kind, VariableKind) and kind.value in INTEGER_ATOM_WIDTHS:
        return INTEGER_ATOM_WIDTHS[kind.value]
    if kind is VariableKind.INTEGER:
        return 32
    return 1


_RANGE64 = (63, 0)


def _range64() -> Range:
    return Range(_lit32(_RANGE64[0]), _lit32(_RANGE64[1]))


# cm:e2da99
def lower_reals(module: Module, record: set[str] | None = None) -> Module:
    """Lower every real in *module*, in place (see the module docstring).
    *record* gets the names of the module-level real variables and ports
    (and real memories), for the Python API (`Simulator.read_real`)."""
    from .elaborate import _build_param_env, _resolved_param_literal_width  # noqa: PLC0415

    if not _mentions_real(module):
        return module
    env = {k: v for k, v in _build_param_env(module).items() if isinstance(v, int)}
    decls: list[Any] = [*module.ports, *module.nets, *module.variables]
    widths = {d.name: _width_of_decl(d, env) for d in decls}
    signed = {d.name for d in decls if getattr(d, "signed", False) and not _is_real_kind(d)}
    for param in module.parameters:  # (`real r = P;` converts P at its own width and signedness)
        if param.param_type in ("real", "realtime", "shortreal") or param.name in widths:
            continue
        width = _resolved_param_literal_width(param, env)  # type: ignore[arg-type]
        if width is not None:
            widths[param.name] = width
        if param.signed:
            signed.add(param.name)
    reals = {d.name for d in decls if _is_real_kind(d) and not getattr(d, "dimensions", None)}
    real_memories = {
        d.name: len(d.dimensions) - getattr(d, "packed_dim_count", 0)
        for d in decls
        if _is_real_kind(d) and getattr(d, "dimensions", None)
    }
    scope = _Scope(
        reals,
        {},
        real_memories,
        {f.name: f for f in module.functions},
        {t.name: t for t in module.tasks},
        widths,
        signed,
        env,
    )
    scope.xz_params = {
        p.name: p.default_value
        for p in module.parameters
        if isinstance(p.default_value, Literal) and (p.default_value.is_x or p.default_value.is_z)
    }
    lowerer = _Lowerer(scope)
    if record is not None:
        record.update(reals, real_memories)

    # Parameters, in order: a real one is folded and substituted.
    for param in module.parameters:
        value = param.default_value
        if value is None:
            continue
        typed_real = param.param_type in ("real", "realtime")
        typed_integral = (param.param_type is not None and not typed_real) or param.width is not None
        lowered, is_real = lowerer.lower(value)
        if typed_real and not is_real:
            lowered, is_real = lowerer.real(value), True
        if is_real and not _is_lit(lowered):
            # (`localparam real R = f(15.0);`, `= -7`, a `?:` of real parameters)
            bits = _constant_bits(lowered, module, scope, env)
            if bits is not None:
                lowered = _lit64(bits)
        if is_real and typed_integral:
            # (`localparam integer W = 1.5 * 4;`: an integer, rounded)
            if not _is_lit(lowered):
                raise NotImplementedError(f"parameter {param.name!r} with a non-constant real value")
            param.default_value = _rounded_literal(_lit_int(lowered))
            continue
        if is_real:
            if not _is_lit(lowered):
                raise NotImplementedError(f"real parameter {param.name!r} with a non-constant value")
            scope.params[param.name] = _lit_int(lowered)
            # (An integral use -- a width -- sees the rounded value.)
            param.default_value = _rounded_literal(_lit_int(lowered))
            param.param_type = None
        elif param.param_type is None or not typed_real:
            param.default_value = lowered

    # Module-level processes.
    for container in (module.continuous_assigns, module.always_blocks, module.initial_blocks):
        for item in container:
            lowerer.statement(item)
    for decl in module.variables:
        _lower_decl(decl, lowerer)

    # Functions and tasks: their own ports and locals.
    subs: list[Any] = [*module.functions, *module.tasks]
    for sub in subs:
        _lower_subprogram(sub, scope, env)

    for port in module.ports:
        _lower_range(port.width, lowerer)
        if _is_real_port(port):
            # (`output wire real o` stays a net; `output real o` is a variable)
            output = getattr(port.direction, "value", "") == "output" and not port.net_type
            port.data_type = "reg" if output else None
            port.width = _range64()
    for net in module.nets:
        _lower_range(net.width, lowerer)
        if _is_real_kind(net):  # (`wire real r;`: a net of a real's 64 bits)
            if net.initial_value is not None:
                net.initial_value = lowerer.real(net.initial_value)
            else:
                # An undriven real net reads 0.0 (Icarus), not z: no
                # `net_drivers.start_nets_floating` after this.
                net.initial_value = Literal(0, width=64, base="d", original_text="64'd0")
            net.data_type = None
            net.width = _range64()
            net.signed = False
    return module


def _lower_subprogram(sub: Any, scope: _Scope, env: dict[str, int]) -> None:
    """Lower a function's or task's body, ports and locals, in place."""
    locals_: list[Any] = [*sub.ports, *getattr(sub, "locals", ()), *getattr(sub, "local_vars", ())]
    sub_reals = {d.name for d in locals_ if _is_real_kind(d) and not getattr(d, "dimensions", None)}
    if getattr(sub, "return_kind", None) in ("real", "realtime"):
        sub_reals.add(sub.name)
    names = {d.name for d in locals_} | {sub.name}
    sub_widths = {d.name: _width_of_decl(d, env) for d in locals_}
    sub_signed = {d.name for d in locals_ if getattr(d, "signed", False) and not _is_real_kind(d)}
    sub_lowerer = _Lowerer(scope.child(sub_reals, names - sub_reals, sub_widths, sub_signed))
    sub_lowerer.statement(sub.body)
    for decl in locals_:
        if isinstance(decl, Variable):
            _lower_decl(decl, sub_lowerer)
        elif _is_real_port(decl):
            decl.data_type = None
            decl.width = _range64()
    if getattr(sub, "return_kind", None) in ("real", "realtime"):
        sub.return_kind = None
        sub.return_range = _range64()


def _constant_bits(expr: Expression, module: Module, scope: _Scope, env: dict[str, int]) -> int | None:
    """The value of the lowered constant *expr* (a double's bits when it is
    real): constant function calls run on lowered copies of *module*'s
    functions, with the real parameters known so far. None: not constant."""
    from .elaborate import _eval_const_expr  # noqa: PLC0415

    functions = copy.deepcopy(module.functions)
    for func in functions:
        _lower_subprogram(func, scope, env)
    const_env: dict[str, int | str] = {**env, "__functions__": {f.name: f for f in functions}}  # type: ignore[dict-item]
    try:
        value = _eval_const_expr(expr, const_env)
    except (ValueError, TypeError, ArithmeticError, NotImplementedError, KeyError, RecursionError):
        return None
    return value & _MASK64 if isinstance(value, int) else None


def _lower_range(rng: Range | None, lowerer: _Lowerer) -> None:
    """A declaration range's real bounds, rounded (``reg [$sqrt(16)-1:0]``,
    folded: ivtest v2005_math)."""
    if rng is None:
        return
    for end in ("msb", "lsb"):
        bound = getattr(rng, end, None)
        if isinstance(bound, Expression) and lowerer.lower(bound)[1]:
            setattr(rng, end, lowerer.integral(bound))


def _rounded_literal(bits: int) -> Expression:
    """The double *bits*, rounded, as a (signed) integer constant: exactly
    (``localparam [71:0] P = 1e20`` keeps every bit, as in Icarus; it was
    cut to 64), x for an infinity or NaN."""
    x = from_bits(bits)
    if math.isnan(x) or math.isinf(x):
        return Literal("x", width=64, base="b", signed=True, is_x=True, original_text="64'sbx")
    n = exact_int(x)
    lit = Literal(abs(n), signed=True, original_text=str(abs(n)))
    return UnaryOp("-", lit) if n < 0 else lit


def _lower_decl(decl: Variable, lowerer: _Lowerer) -> None:
    real = _is_real_kind(decl)
    _lower_range(decl.width, lowerer)
    if decl.initial_value is not None:
        decl.initial_value = (
            lowerer.real(decl.initial_value)
            if real
            else lowerer.integral(decl.initial_value, _width_of_decl(decl, lowerer.scope.env))
        )
    if real:
        decl.kind = VariableKind.REG
        decl.width = _range64()
        decl.signed = False
        if decl.initial_value is None and not decl.dimensions:
            decl.initial_value = _lit64(0)  # (2-state: a real starts at 0.0)
