"""Unified width/signedness/const-eval semantics (work plan item 4.2).

Single source of truth for the constant-expression evaluation and
width/signedness computation that used to be duplicated across
``sim/scheduler.py``, ``sim/vm/compiler.py``, ``sim/compiled/_codegen_utils.py``,
``sim/compiled/codegen.py``, and ``analysis/width_inference.py`` /
``analysis/const_fold.py`` (see ``tests/test_analysis/test_semantics_parity.py``
for the characterization that produced this module's resolved behavior).

Deliberately stdlib + ``veriforge.model`` imports only — no engine data
structures (symbol tables, codegen state, ``EvalContext``, ...) leak in here.
Engine-specific lookups are passed in as callbacks (``env`` for constant
identifiers, ``width_of``/``signed_of`` for signal declarations).

Assignment-index traversal is also shared here: reference and VM sensitivity
analysis must see every nested selector without counting the written target
itself as a read.

IEEE 1364-2005 references: §5.4.1 (self-determined widths, Table 5-22),
§5.5 (signedness rules), §5.5.1 (bit-select/part-select/range-select are
always unsigned regardless of the sliced signal's own declared signedness).
"""

from __future__ import annotations

import math

from collections.abc import Callable, Collection, Iterator, Mapping

from .model.base import VerilogNode
from .model.expressions import (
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
    StringLiteral,
    TernaryOp,
    UnaryOp,
    WidthCast,
)
from .model.nets import Net
from .model.parameters import Parameter
from .model.variables import INTEGER_ATOM_WIDTHS, Variable, VariableKind

__all__ = [
    "const_int",
    "expr_signed",
    "expr_width",
    "iter_lhs_indices",
    "net_width",
    "range_width",
    "var_width",
]


# cm:9f27ba
def iter_lhs_indices(lhs: Expression) -> Iterator[Expression]:
    """Yield all expressions read to select an assignment destination.

    Traverse nested memory/packed selects and concatenations without treating
    the written base signal itself as a read. Consumers retain their own
    expression-to-signal lookup, while sharing complete target traversal.
    """
    if isinstance(lhs, (BitSelect, RangeSelect, PartSelect)):
        yield from iter_lhs_indices(lhs.target)
        if isinstance(lhs, BitSelect):
            yield lhs.index
        elif isinstance(lhs, RangeSelect):
            yield lhs.msb
            yield lhs.lsb
        else:
            yield lhs.base
            yield lhs.width
    elif isinstance(lhs, Concatenation):
        for part in lhs.parts:
            yield from iter_lhs_indices(part)


# ── Constant expression evaluation ──────────────────────────────────────────

_UNARY_CONST_OPS: dict[str, Callable[[int], int | None]] = {
    "+": lambda v: v,
    "-": lambda v: -v,
    "~": lambda v: ~v,
    "!": lambda v: 1 if v == 0 else 0,
    "|": lambda v: 1 if v != 0 else 0,
    "~|": lambda v: 1 if v == 0 else 0,
    "^": lambda v: bin(v).count("1") % 2 if v >= 0 else None,
    # Reduction AND/NAND/XNOR on a bare constant with no known width are
    # genuinely ambiguous (there's no declared bit count to reduce over) --
    # unlike the other reduction ops above, these cannot be approximated.
    "&": lambda _v: None,
    "~&": lambda _v: None,
    "~^": lambda _v: None,
    "^~": lambda _v: None,
}

# Constant folding works on unbounded Python ints before the final width is
# known. Only the low bits ever survive, so astronomically large results are
# reduced mod 2**_FOLD_BITS -- exact for any width up to that. (`3 ** 2**33`
# or `1 << 2**33` in a parameter used to hang building the full number.)
_FOLD_BITS = 1 << 16


# How deeply a user function may call itself (directly or through others) at
# run time; a deeper call returns x on every engine. An x condition makes
# `f = (n > 1) ? f(n - 1) * n : n` recurse without end (both branches are
# evaluated); compiled crashed on the C stack and reference hit Python's limit.
# (Compiled's frames live on the C stack: 1 MB on Windows' main thread.)
MAX_CALL_DEPTH = 256


def const_pow(a: int, b: int) -> int | None:
    """``a ** b`` per IEEE 1364-2005 Table 5-6; None for the undefined
    ``0 ** negative`` cell. (A negative exponent used to give 0 for every
    base here, and a Python float in elaboration's folder.)"""
    if b < 0:
        if a == 0:
            return None
        if a == 1:
            return 1
        if a == -1:
            return -1 if b % 2 else 1
        return 0
    if abs(a) > 1 and b * a.bit_length() > _FOLD_BITS:
        return pow(a, b, 1 << _FOLD_BITS)
    return a**b


def const_div(a: int, b: int) -> int | None:
    """``a / b`` truncating toward zero, as Verilog does (Python's ``//``
    floors: ``-7 / 2`` folded to -4, not -3). None for division by zero."""
    if b == 0:
        return None
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def const_mod(a: int, b: int) -> int | None:
    """``a % b`` with the sign of ``a`` (``-7 % 2`` is -1, not Python's 1)."""
    q = const_div(a, b)
    return None if q is None else a - b * q


def const_shl(a: int, b: int) -> int | None:
    """``a << b``; None for a negative shift count."""
    if b < 0:
        return None
    if b >= _FOLD_BITS:
        return 0  # every bit within _FOLD_BITS shifted out
    return a << b


_BINARY_CONST_OPS: dict[str, Callable[[int, int], int | None]] = {
    "+": lambda a, b: a + b,
    "-": lambda a, b: a - b,
    "*": lambda a, b: a * b,
    "/": const_div,
    "%": const_mod,
    "**": const_pow,
    "&": lambda a, b: a & b,
    "|": lambda a, b: a | b,
    "^": lambda a, b: a ^ b,
    "~^": lambda a, b: ~(a ^ b),
    "^~": lambda a, b: ~(a ^ b),
    "<<": const_shl,
    ">>": lambda a, b: a >> b if b >= 0 else None,
    "<<<": const_shl,
    ">>>": lambda a, b: a >> b if b >= 0 else None,
    "==": lambda a, b: 1 if a == b else 0,
    "!=": lambda a, b: 1 if a != b else 0,
    "<": lambda a, b: 1 if a < b else 0,
    "<=": lambda a, b: 1 if a <= b else 0,
    ">": lambda a, b: 1 if a > b else 0,
    ">=": lambda a, b: 1 if a >= b else 0,
    "===": lambda a, b: 1 if a == b else 0,
    "!==": lambda a, b: 1 if a != b else 0,
    "==?": lambda a, b: 1 if a == b else 0,  # (known operands: no wildcard bits)
    "!=?": lambda a, b: 1 if a != b else 0,
    "&&": lambda a, b: 1 if (a != 0 and b != 0) else 0,
    "||": lambda a, b: 1 if (a != 0 or b != 0) else 0,
    "->": lambda a, b: 1 if (a == 0 or b != 0) else 0,
    "<->": lambda a, b: 1 if (a != 0) == (b != 0) else 0,
}


def _eval_const(expr: Expression, env: Mapping[str, int]) -> int:
    """Evaluate a constant expression given parameter/genvar values in *env*.

    Raises ``ValueError``/``TypeError`` for anything it cannot evaluate
    (unknown identifier, non-constant construct, missing width info). This
    is the internal primitive — ``const_int`` is the public, non-raising
    wrapper around it.
    """
    if isinstance(expr, StringLiteral):
        raise ValueError("string literal is not a numeric constant")
    if isinstance(expr, Literal):
        if isinstance(expr.value, str):
            return int(expr.value)
        if isinstance(expr.value, float):
            return int(expr.value)
        value = int(expr.value)
        if expr.signed and expr.width and 0 <= value and value >> (expr.width - 1):
            # A signed sized literal's own value (`Literal(0xffffffff, width=32,
            # signed=True)` is -1: a negative genvar substituted as its pattern).
            value -= 1 << expr.width
        return value
    if isinstance(expr, Identifier):
        name = expr.name
        if expr.hierarchy:
            name = ".".join(expr.hierarchy) + "." + name
        if name in env:
            return env[name]
        if expr.name in env:
            return env[expr.name]
        return _eval_const_via_resolved(expr, env)
    if isinstance(expr, UnaryOp):
        val = _eval_const(expr.operand, env)
        unary_fn = _UNARY_CONST_OPS.get(expr.op)
        if unary_fn is None:
            raise ValueError(f"Unsupported unary operator {expr.op!r} in constant expression")
        unary_result = unary_fn(val)
        if unary_result is None:
            raise ValueError(f"Cannot evaluate unary {expr.op!r} on a bare constant without width info")
        return unary_result
    if isinstance(expr, BinaryOp):
        left = _eval_const(expr.left, env)
        right = _eval_const(expr.right, env)
        binary_fn = _BINARY_CONST_OPS.get(expr.op)
        if binary_fn is None:
            raise ValueError(f"Unsupported binary operator {expr.op!r} in constant expression")
        binary_result = binary_fn(left, right)
        if binary_result is None:
            raise ValueError(f"Cannot evaluate binary {expr.op!r} in constant expression")
        return binary_result
    if isinstance(expr, TernaryOp):
        cond = _eval_const(expr.condition, env)
        return _eval_const(expr.true_expr if cond else expr.false_expr, env)
    if isinstance(expr, Concatenation):
        if len(expr.parts) == 1:
            return _eval_const(expr.parts[0], env)
        result = 0
        for part in expr.parts:
            part_val = _eval_const(part, env)
            part_width = _const_part_width(part, env)
            if part_width is None:
                raise ValueError("Cannot evaluate multi-element Concatenation without width info")
            result = (result << part_width) | (part_val & ((1 << part_width) - 1))
        return result
    if isinstance(expr, Replication):
        count = _eval_const(expr.count, env)
        value = _eval_const(expr.value, env)
        value_width = _const_part_width(expr.value, env)
        if value_width is None:
            raise ValueError("Cannot evaluate Replication without value width info")
        mask = (1 << value_width) - 1
        result = 0
        for _ in range(count):
            result = (result << value_width) | (value & mask)
        return result
    if isinstance(expr, RangeSelect):
        base = _eval_const(expr.target, env)
        msb = _eval_const(expr.msb, env)
        lsb = _eval_const(expr.lsb, env)
        width = abs(msb - lsb) + 1
        return (base >> min(msb, lsb)) & ((1 << width) - 1)
    if isinstance(expr, PartSelect):
        target_val = _eval_const(expr.target, env)
        base_val = _eval_const(expr.base, env)
        width_val = _eval_const(expr.width, env)
        if expr.direction == "+:":
            return (target_val >> base_val) & ((1 << width_val) - 1)
        lsb_val = base_val - width_val + 1
        return (target_val >> lsb_val) & ((1 << width_val) - 1)
    if isinstance(expr, Mintypmax):
        return _eval_const(expr.typ_val, env)
    if isinstance(expr, WidthCast):
        return _eval_const(expr.operand, env) & ((1 << _eval_const(expr.width, env)) - 1)
    if isinstance(expr, FunctionCall):
        return _eval_const_func(expr, env)
    raise ValueError(f"Cannot evaluate {type(expr).__name__} as constant expression")


# Guard against infinite recursion from circular parameter references, when
# resolving an Identifier via `.resolved` (see `_eval_const_via_resolved`).
_RESOLVING_PARAMS: set[int] = set()


def _eval_const_via_resolved(expr: Identifier, env: Mapping[str, int]) -> int:
    """Fall back to following `Identifier.resolved` to a `Parameter`'s own
    default-value expression, when *expr*'s name isn't in *env*.

    This is a secondary resolution path -- the `env` dict (built once per
    module/instance, e.g. via `sim/elaborate.py:_build_param_env`) is
    `const_int`'s primary mechanism (see its docstring). `.resolved` is
    populated by the name-resolution analysis pass instead, for identifiers
    used in module *body* statements/expressions -- the mechanism
    `analysis/const_fold.py`'s `const_int` historically relied on
    exclusively. Supporting both here makes `semantics.const_int` a strict
    superset of both callers' prior behavior, rather than a regression for
    callers that never pass an `env`.
    """
    resolved = expr.resolved
    if not isinstance(resolved, Parameter) or resolved.default_value is None:
        raise ValueError(f"Unknown identifier {expr.name!r} in constant expression")
    pid = id(resolved)
    if pid in _RESOLVING_PARAMS:
        raise ValueError(f"Circular parameter reference resolving {expr.name!r}")
    _RESOLVING_PARAMS.add(pid)
    try:
        return _eval_const(resolved.default_value, env)
    finally:
        _RESOLVING_PARAMS.discard(pid)


def _const_part_width(part: Expression, env: Mapping[str, int]) -> int | None:
    """Best-effort bit width of a Concatenation/Replication element, for
    constant-folding purposes only (does not consult a symbol table)."""
    width = getattr(part, "inferred_width", None)
    if width is not None:
        return width
    if isinstance(part, Literal):
        return part.width
    if isinstance(part, Concatenation):
        widths = [_const_part_width(p, env) for p in part.parts]
        if any(w is None for w in widths):
            return None
        return sum(w for w in widths if w is not None)
    return None


def _eval_const_func(expr: FunctionCall, env: Mapping[str, int]) -> int:
    name = expr.name
    if name == "$clog2" and len(expr.arguments) == 1:
        val = _eval_const(expr.arguments[0], env)
        return (val - 1).bit_length() if val > 0 else 0
    if name == "$bits" and len(expr.arguments) == 1:
        arg = expr.arguments[0]
        bits_val = getattr(arg, "inferred_width", None)
        if bits_val is not None:
            return bits_val
        if isinstance(arg, Identifier):
            bits_key = f"$bits:{arg.name}"
            if bits_key in env:
                return env[bits_key]
        raise ValueError(f"Cannot resolve $bits({arg}) — unknown type")
    if name in ("$signed", "$unsigned") and len(expr.arguments) == 1:
        return _eval_const(expr.arguments[0], env)
    if name == "$pow" and len(expr.arguments) == 2:
        base = _eval_const(expr.arguments[0], env)
        exp = _eval_const(expr.arguments[1], env)
        if exp < 0:
            raise ValueError("$pow with negative exponent is not a constant integer")
        return base**exp
    raise ValueError(f"Unsupported system function {name!r} in constant expression")


# cm:45b2cc
def const_int(expr: Expression | None, env: Mapping[str, int] | None = None) -> int | None:
    """Evaluate *expr* to a constant integer, or ``None`` if it cannot be.

    ``env`` maps parameter/genvar names (plain or hierarchically-prefixed,
    e.g. ``"uut.WIDTH"``) to their resolved integer values — built once per
    module/instance (see ``sim/elaborate.py:_build_param_env``). This is the
    module's *primary* identifier-resolution mechanism, not the
    ``.resolved`` attribute the analysis-pass implementations use, since an
    identifier inside another parameter's own default-value expression is
    never populated by that pass (see the parity characterization test for
    the concrete case).

    Never raises — catches everything the internal evaluator can throw and
    returns ``None``, matching every existing wrapper's convention.
    """
    if expr is None:
        return None
    try:
        return _eval_const(expr, env or {})
    except (ValueError, TypeError, ZeroDivisionError, OverflowError, RecursionError):
        return None


# ── Range / declaration widths ──────────────────────────────────────────────


def range_width(rng: Range | None, env: Mapping[str, int] | None = None) -> int:
    """Bit width of a ``[msb:lsb]`` range, or ``1`` for a scalar (``None``).

    Always ``abs(msb - lsb) + 1`` — Verilog permits an *ascending* range
    (``[0:7]``, bit 0 is the MSB), which must still give a positive width.
    """
    if rng is None:
        return 1
    msb = const_int(rng.msb, env)
    lsb = const_int(rng.lsb, env)
    if msb is not None and lsb is not None:
        return abs(msb - lsb) + 1
    return 1


_VARIABLE_KIND_WIDTHS: dict[VariableKind, int] = {
    VariableKind.INTEGER: 32,
    VariableKind.REAL: 64,
    VariableKind.REALTIME: 64,
    VariableKind.TIME: 64,
    VariableKind.BYTE: 8,
    VariableKind.SHORTINT: 16,
    VariableKind.INT: 32,
    VariableKind.LONGINT: 64,
}


def var_width(var: Variable, env: Mapping[str, int] | None = None) -> int:
    """Bit width of a ``Variable`` declaration, honoring fixed-width kinds
    (``integer``/``real``/``time``/``byte``/``shortint``/``int``/``longint``)
    before falling back to its declared ``[msb:lsb]`` range."""
    fixed = _VARIABLE_KIND_WIDTHS.get(var.kind)
    if fixed is not None:
        return fixed
    return range_width(var.width, env)


def net_width(net: Net, env: Mapping[str, int] | None = None) -> int:
    """Bit width of a ``Net`` declaration (a real net's: 64)."""
    if net.data_type in ("real", "realtime"):
        return 64
    return range_width(net.width, env)


# ── Self-determined width (IEEE 1364-2005 §5.4.1, Table 5-22) ──────────────

_ONE_BIT_BINARY = frozenset({"==", "!=", "===", "!==", "==?", "!=?", "<", "<=", ">", ">=", "&&", "||", "->", "<->"})
_ONE_BIT_UNARY = frozenset({"!", "&", "|", "^", "~&", "~|", "~^", "^~"})
_LEFT_WIDTH_BINARY = frozenset({"<<", ">>", "<<<", ">>>"})


# cm:e7ddf7
# cm:b7e41d
def unsized_based_width(base: str, digits: str) -> int:
    """Width of an unsized based literal (``'h1_00000000``, ``'d17179869184``)
    with digits *digits*, as Icarus sizes it: every digit's bits for
    ``'b``/``'o``/``'h`` (``'h0_00000000`` is 36 bits), the value's bit length
    for ``'d``, never under 32. A fixed 32 cut the value (``'d17179869184``
    was 0)."""
    digits = digits.replace("_", "").strip()
    per_digit = {"b": 1, "o": 3, "h": 4}.get(base.lower())
    if per_digit is not None:
        return max(32, len(digits) * per_digit)
    return max(32, int(digits).bit_length()) if digits.isdigit() else 32


def literal_width(lit: Literal) -> int:
    """Self-determined width of *lit* (IEEE 1364-2005 3.5.1, sized as Icarus
    sizes an unsized literal). An unsized, unbased decimal is signed and gets
    a sign-guard bit (``4294967295`` is 33 bits, so it doesn't read as -1);
    an unsized based literal keeps every digit (`unsized_based_width`)."""
    if lit.width is not None:
        return lit.width
    if lit.base is None or lit.base.lower() not in "bodh":
        if lit.signed and isinstance(lit.value, int) and not isinstance(lit.value, bool):
            n = lit.value
            return max(32, (n if n >= 0 else -n - 1).bit_length() + 1) if n else 32
        return 32
    text = lit.original_text or ""
    quote = text.find("'")
    if quote < 0:
        return max(32, lit.value.bit_length()) if isinstance(lit.value, int) else 32
    rest = text[quote + 1 :].lstrip("sS")
    return unsized_based_width(lit.base, rest[1:])


def expr_width(
    expr: Expression,
    width_of: Callable[[str], int],
    env: Mapping[str, int] | None = None,
    *,
    function_width_of: Callable[[str], int | None] | None = None,
) -> int:
    """Self-determined bit width of *expr* per IEEE 1364-2005 §5.4.1 / Table 5-22.

    ``width_of(name)`` resolves a (possibly hierarchically-prefixed) signal
    name to its declared width — each engine keeps its own symbol table and
    passes the lookup in rather than exposing it to this module.

    ``function_width_of`` optionally resolves declared user-function return
    widths. Multiplication uses the maximum operand width (Table 5-22).
    """

    def operand_width(operand: Expression) -> int:
        return expr_width(operand, width_of, env, function_width_of=function_width_of)

    if isinstance(expr, Literal):
        return literal_width(expr)
    if isinstance(expr, StringLiteral):
        return 8 * len(expr.value)
    if isinstance(expr, Identifier):
        name = expr.name
        if expr.hierarchy:
            name = ".".join(expr.hierarchy) + "." + name
        return width_of(name)
    if isinstance(expr, UnaryOp):
        if expr.op in _ONE_BIT_UNARY:
            return 1
        return operand_width(expr.operand)
    if isinstance(expr, BinaryOp):
        if expr.op in _ONE_BIT_BINARY:
            return 1
        if expr.op in _LEFT_WIDTH_BINARY:
            return operand_width(expr.left)
        left_w = operand_width(expr.left)
        if expr.op == "**":
            return left_w  # Table 5-22: L(i)
        # `*` too is max(L(i), L(j)) -- it used to be the sum, so `a * b` of
        # two 8-bit regs printed 16 bits and `(a * b) >> 4` kept the carry
        # (2026-10-10, Icarus-checked).
        return max(left_w, operand_width(expr.right))
    if isinstance(expr, TernaryOp):
        return max(operand_width(expr.true_expr), operand_width(expr.false_expr))
    if isinstance(expr, Concatenation):
        return sum(operand_width(p) for p in expr.parts)
    if isinstance(expr, Replication):
        count = const_int(expr.count, env)
        value_w = operand_width(expr.value)
        return (count if count is not None else 1) * value_w
    if isinstance(expr, BitSelect):
        return 1
    if isinstance(expr, RangeSelect):
        msb = const_int(expr.msb, env)
        lsb = const_int(expr.lsb, env)
        if msb is not None and lsb is not None:
            return abs(msb - lsb) + 1
        return 1
    if isinstance(expr, PartSelect):
        width_val = const_int(expr.width, env)
        return width_val if width_val is not None else 1
    if isinstance(expr, FunctionCall):
        name = expr.name.lower()
        if name in ("$signed", "$unsigned", "$__2state") and expr.arguments:
            return operand_width(expr.arguments[0])
        if name == "$__vf_real" and expr.arguments:  # (sim/reals.py)
            op = expr.arguments[0]
            return 1 if isinstance(op, Literal) and op.value in (7, 8, 9) else 64
        if name == "$sformatf" or name.startswith("$__vf_str_"):  # (sim/strings.py)
            from .sim.strings import STRING_FUNCTION_WIDTHS  # noqa: PLC0415

            return STRING_FUNCTION_WIDTHS.get(name, 32)
        if function_width_of is not None and not expr.name.startswith("$"):
            declared = function_width_of(expr.name)
            if declared is not None:
                return declared
        return 32
    if isinstance(expr, Mintypmax):
        return operand_width(expr.typ_val)
    if isinstance(expr, WidthCast):
        cast_w = const_int(expr.width, env)
        return cast_w if cast_w is not None else operand_width(expr.operand)
    return 32


# ── Signedness (IEEE 1364-2005 §5.5) ────────────────────────────────────────


def typedef_signed(td: object) -> bool | None:
    """The signedness of a type-alias typedef (``typedef logic signed [3:0]
    t;``, ``typedef int t;``), None for an enum, struct or union or one with
    no base type text."""
    type_ref = getattr(td, "type_ref", None)
    if not type_ref or any(getattr(td, k, None) is not None for k in ("enum_type", "struct_type", "union_type")):
        return None
    words = type_ref.replace("[", " [").split()
    if "unsigned" in words:
        return False
    return "signed" in words or (words[0] in INTEGER_ATOM_WIDTHS and words[0] != "time")  # (time is unsigned)


def expr_signed(
    expr: Expression,
    signed_of: Callable[[str], bool],
    function_signed: Callable[[str], bool] | None = None,
    signed_memories: Collection[str] = frozenset(),
) -> bool:
    """Whether *expr* is a fully signed expression per IEEE 1364-2005 §5.5.

    ``signed_of(name)`` resolves a (possibly hierarchically-prefixed) signal
    name to its declared signedness; ``function_signed(name)``, when given,
    a user function's return signedness (else user calls are unsigned).

    Per §5.5.1, a bit-select/part-select/range-select result is *always*
    unsigned regardless of the sliced signal's own declared signedness;
    concatenation/replication results are always unsigned; a shift's result
    signedness depends only on the *left* operand; all other binary
    operators are signed only when *both* operands are signed.
    """
    if isinstance(expr, Identifier):
        name = expr.name
        if expr.hierarchy:
            name = ".".join(expr.hierarchy) + "." + name
        return signed_of(name)
    if isinstance(expr, Literal):
        return expr.signed
    if isinstance(expr, BitSelect) and isinstance(expr.target, Identifier) and signed_memories:
        target = ".".join([*expr.target.hierarchy, expr.target.name]) if expr.target.hierarchy else expr.target.name
        if target in signed_memories:
            return True  # an element of a signed memory (`signed_memory_names`)
    if isinstance(expr, (BitSelect, RangeSelect, PartSelect)):
        return False
    if isinstance(expr, UnaryOp):
        if expr.op == "!":
            return False
        if expr.op in _ONE_BIT_UNARY:
            return False
        return expr_signed(expr.operand, signed_of, function_signed, signed_memories)
    if isinstance(expr, BinaryOp):
        if expr.op in _LEFT_WIDTH_BINARY or expr.op == "**":
            # `**` too: its result takes the base's signedness, as Icarus
            # and every engine's own evaluation do (`3'(s ** 2'd1)` of a
            # signed `s` sign-extends).
            return expr_signed(expr.left, signed_of, function_signed, signed_memories)
        if expr.op in _ONE_BIT_BINARY:
            return False
        return expr_signed(expr.left, signed_of, function_signed, signed_memories) and expr_signed(
            expr.right, signed_of, function_signed
        )
    if isinstance(expr, TernaryOp):
        return expr_signed(expr.true_expr, signed_of, function_signed, signed_memories) and expr_signed(
            expr.false_expr, signed_of, function_signed
        )
    if isinstance(expr, (Concatenation, Replication)):
        return False
    if isinstance(expr, FunctionCall):
        name = expr.name.lower()
        if name == "$__2state" and expr.arguments:
            return expr_signed(expr.arguments[0], signed_of, function_signed, signed_memories)
        if name.startswith("$"):
            return name == "$signed" or name in INTEGER_SYSTEM_FUNCTIONS
        return function_signed(expr.name) if function_signed is not None else False
    if isinstance(expr, WidthCast):
        # A type's cast has the type's signedness (`byte'(e)` is signed,
        # `time'(e)` not; a typedef's via `signed_of("$type_signed:t")` /
        # `"$type_unsigned:t"`); a size cast, its operand's.
        width = expr.width
        if isinstance(width, Identifier) and not width.hierarchy:
            if width.name in INTEGER_ATOM_WIDTHS or signed_of(f"$type_signed:{width.name}"):
                return True
            if width.name == "time" or signed_of(f"$type_unsigned:{width.name}"):
                return False
        return expr_signed(expr.operand, signed_of, function_signed, signed_memories)
    return False


# System functions with no side effects and no hidden state: a continuous
# assign calling only these computes a pure function of its inputs.
# ($random/$urandom carry state; $time/$realtime/$stime read time; anything
# not listed -- including every user-defined function, which writes its own
# internal port/local/return signals -- is treated as impure.)
_PURE_SYSTEM_FUNCTIONS = frozenset(
    {
        "$signed",
        "$unsigned",
        "$__2state",
        "$clog2",
        "$bits",
        "$size",
        "$countones",
        "$countbits",
        "$onehot",
        "$onehot0",
        "$isunknown",
        "$high",
        "$low",
        "$left",
        "$right",
    }
)


# cm:5c81d2
INTEGER_SYSTEM_FUNCTIONS = frozenset(
    {
        "$clog2",
        "$bits",
        "$size",
        "$left",
        "$right",
        "$low",
        "$high",
        "$increment",
        "$dimensions",
        "$unpacked_dimensions",
        "$countones",
        "$countbits",
        "$random",
        "$__vf_random",
        "$__vf_random_seed",
        "$sscanf",
        "$test$plusargs",
        "$value$plusargs",
        "$dist_uniform",
        "$dist_normal",
        "$dist_exponential",
        "$dist_poisson",
        "$dist_chi_square",
        "$dist_t",
        "$dist_erlang",
        "$fopen",
        "$feof",
        "$fgetc",
        "$ungetc",
        "$fgets",
        "$fread",
        "$fscanf",
        "$ftell",
        "$fseek",
        "$rewind",
        "$ferror",
        # (sim/strings.py: the `int`-returning string methods)
        "$__vf_str_len",
        "$__vf_str_compare",
        "$__vf_str_icompare",
        "$__vf_str_atoi",
        "$__vf_str_atohex",
        "$__vf_str_atooct",
        "$__vf_str_atobin",
    }
)
"""System functions that return `integer` or `int`, a signed 32-bit type (IEEE 1800
20.6-20.9): `$clog2(0) - 1 < 0` is true. Every engine read them as unsigned, so
`i_raddr[$clog2(depth)-1:5-$clog2(width)]` of a `serv_rf_ram` with `width = 0`
selected about 2**32 bits on reference and vm."""


def signed_memory_names(module: object) -> frozenset[str]:
    """Names of *module*'s signed memories (`reg signed [7:0] m [0:3]`,
    `byte m [0:3]`): an element of one is signed -- unlike a bit or part
    select, which is always unsigned. Every engine read `m[i]` as unsigned."""
    decls = [*getattr(module, "ports", ()), *getattr(module, "nets", ()), *getattr(module, "variables", ())]
    return frozenset(
        d.name for d in decls if d.signed and len(getattr(d, "dimensions", ())) > getattr(d, "packed_dim_count", 0)
    )


def has_impure_call(node: object) -> bool:
    """True if *node*'s expression tree contains any call outside
    ``_PURE_SYSTEM_FUNCTIONS``. Walks every ``__slots__`` field generically,
    so a new expression type can't silently hide a call from this check.
    Used where evaluation order matters: compiled hoisting, and the
    short-circuit `&&`/`||`/`?:` paths that skip an operand."""
    if isinstance(node, FunctionCall) and node.name not in _PURE_SYSTEM_FUNCTIONS:
        return True
    if isinstance(node, VerilogNode):
        for cls in type(node).__mro__:
            for slot in getattr(cls, "__slots__", ()):
                child = getattr(node, slot, None)
                if isinstance(child, (VerilogNode, list, tuple)) and has_impure_call(child):
                    return True
    elif isinstance(node, (list, tuple)):
        return any(has_impure_call(item) for item in node)
    return False


def calls_user_function(expr: VerilogNode) -> bool:
    """True if *expr* calls a user function (which may have side effects).
    A continuous assign that does runs only when an operand changes, on
    every engine as in Icarus (`Scheduler._operands_unchanged`); system
    functions are left out (`assign t = $time;` has no operand)."""
    return any(isinstance(node, FunctionCall) and not node.name.startswith("$") for node in expr.walk())


COMB_FUNCTION_READS_ATTR = "__vf_comb_function_reads"

_ZERO_RESULT_KINDS = frozenset(("int", "bit", "byte", "shortint", "longint", "real", "realtime", "shortreal", "string"))


def function_result_starts_unknown(func: VerilogNode) -> bool:
    """Whether a call of *func* starts its result variable at x (a 4-state
    return type, `reg`/`logic`/`integer`/`time`) rather than 0 (a 2-state or
    real one; a typedef'd return type keeps 0). Every engine started it at 0,
    so a function that never assigned its result returned 0 (Icarus: x;
    ivtest br_gh337)."""
    return getattr(func, "return_type", None) is None and getattr(func, "return_kind", None) not in _ZERO_RESULT_KINDS


def starts_with_event_control(stmt: VerilogNode | None) -> bool:
    """True if *stmt* first waits on an event control (``begin @(a) ...``):
    an ``always`` with such a body starts at time 0 before the initial
    blocks, as an ``always @(a)`` does, and so sees their writes. (Started
    after them, as ``always #10`` is, it missed an initial block's ``a = 1``
    on every engine; Icarus wakes.)"""
    from .model.statements import EventControl, SeqBlock  # noqa: PLC0415

    while isinstance(stmt, SeqBlock) and stmt.statements:
        stmt = stmt.statements[0]
    return isinstance(stmt, EventControl)


# cm:c4a9e7
def comb_function_reads(block: VerilogNode) -> set[str]:
    """The module signals that the functions an ``always_comb`` or
    ``always_latch`` block calls read, directly or through other functions:
    part of its implicit sensitivity (IEEE 1800-2017 9.2.2.2), unlike an
    ``always @*``'s. Recorded by elaboration (``mark_comb_function_reads``).
    (The block used to miss their changes: ivtest br_gh277b's ``d = y(a)``
    with ``y`` reading ``b`` and ``c`` stayed x.)"""
    return set(block.attributes.get(COMB_FUNCTION_READS_ATTR) or ())


# cm:5e81d4
def for_loop_only_indices(stmt: VerilogNode | None) -> set[str]:
    """The variables *stmt* reads only as the index of a ``for`` loop that
    sets them, inside that loop: left out of an ``always @*``'s implicit
    sensitivity, as Icarus does. Two ``@*`` blocks sharing an index woke
    each other on its writes (ivtest br1000: vm ran to the delta limit,
    reference and compiled ran a block twice). A read before or after the
    loop still counts, as in Icarus."""
    from .model.statements import BlockingAssign, ForLoop, NonblockingAssign  # noqa: PLC0415

    indices: set[str] = set()
    read: set[str] = set()

    def visit(node: VerilogNode, hidden: frozenset[str]) -> None:
        if isinstance(node, Identifier):
            if not node.hierarchy and node.name not in hidden:
                read.add(node.name)
            return
        if isinstance(node, (BlockingAssign, NonblockingAssign)) and isinstance(node.lhs, Identifier):
            visit(node.rhs, hidden)  # (a whole-variable target is no read)
            return
        if (
            isinstance(node, ForLoop)
            and isinstance(node.init, BlockingAssign)
            and isinstance(node.init.lhs, Identifier)
            and not node.init.lhs.hierarchy
        ):
            name = node.init.lhs.name
            indices.add(name)
            visit(node.init.rhs, hidden)
            inner = hidden | {name}
            for part in (node.condition, node.update, node.body):
                if part is not None:
                    visit(part, inner)
            return
        for child in node._child_nodes():  # noqa: SLF001
            visit(child, hidden)

    if stmt is not None:
        visit(stmt, frozenset())
    return indices - read


def _s32(x: int) -> int:
    x &= 0xFFFFFFFF
    return x - (1 << 32) if x >> 31 else x


_LONG_MAX, _LONG_MIN = 2147483647, -2147483648


class _IeeeSeed:
    """The seed of IEEE 1364-2005 17.9.3's C reference (``long *seed``, a
    32-bit ``long``), threaded through its distribution functions."""

    __slots__ = ("seed",)

    def __init__(self, seed: int) -> None:
        self.seed = _s32(seed)

    def uniform(self, start: int, end: int) -> float:
        import struct  # noqa: PLC0415

        if self.seed == 0:
            self.seed = 259341593
        a, b = (0.0, 2147483647.0) if start >= end else (float(start), float(end))
        self.seed = _s32(69069 * self.seed + 1)
        c = struct.unpack("<f", struct.pack("<I", ((self.seed & 0xFFFFFFFF) >> 9) | 0x3F800000))[0]
        c = c + c * 0.00000011920928955078125
        return (b - a) * (c - 1.0) + a

    def normal(self, mean: int, deviation: int) -> float:
        v1 = s = 1.0
        while s >= 1.0 or s == 0.0:
            v1, v2 = self.uniform(-1, 1), self.uniform(-1, 1)
            s = v1 * v1 + v2 * v2
        return v1 * math.sqrt(-2.0 * math.log(s) / s) * float(deviation) + float(mean)

    def exponential(self, mean: int) -> float:
        n = self.uniform(0, 1)
        return -math.log(n) * mean if n != 0 else n

    def poisson(self, mean: int) -> int:
        n, p, q = 0, math.exp(-float(mean)), self.uniform(0, 1)
        while p < q:
            n += 1
            q = self.uniform(0, 1) * q
        return n

    def chi_square(self, deg_of_free: int) -> float:
        x = self.normal(0, 1) ** 2 if deg_of_free % 2 else 0.0
        for _ in range(2, deg_of_free + 1, 2):
            x = x + 2 * self.exponential(1)
        return x

    def t(self, deg_of_free: int) -> float:
        root = math.sqrt(self.chi_square(deg_of_free) / float(deg_of_free))
        return self.normal(0, 1) / root

    def erlang(self, k: int, mean: int) -> float:
        x = 1.0
        for _ in range(k):
            x = x * self.uniform(0, 1)
        return -float(mean) * math.log(x) / float(k)

    def dist_uniform(self, start: int, end: int) -> int:
        if start >= end:
            return start
        if end != _LONG_MAX:
            end += 1
            r = self.uniform(start, end)
            i = int(r) if r >= 0 else int(r - 1)
            return min(max(i, start), end - 1)
        if start != _LONG_MIN:
            start -= 1
            r = self.uniform(start, end) + 1.0
            i = int(r) if r >= 0 else int(r - 1)
            return min(max(i, start + 1), end)
        r = (self.uniform(start, end) + 2147483648.0) / 4294967295.0
        r = r * 4294967296.0 - 2147483648.0
        return int(r) if r >= 0 else int(r - 1)


def _round_half_away(r: float) -> int:
    return int(r + 0.5) if r >= 0 else int(r - 0.5)


# cm:8b3e57
def ieee_random(seed: int) -> tuple[int, int]:
    """``(value, next seed)`` of ``$random(seed)``: IEEE 1364-2005 17.9.2's
    ``rtl_dist_uniform(seed, LONG_MIN, LONG_MAX)`` with 32-bit ``long``, which
    gives Icarus' sequence (``$random`` from seed 0: 303379748, -1064739199,
    ...). Both are signed 32-bit; *seed* is read modulo 2**32.

    Every engine read ``$random`` from Python's (or C's) own generator, so each
    gave a different sequence, a new one on every run.
    """
    state = _IeeeSeed(seed)
    value = state.dist_uniform(_LONG_MIN, _LONG_MAX)
    return _s32(value), state.seed


# Each `$dist_*` function's argument count after the seed.
DIST_FUNCTIONS = {
    "$dist_uniform": 2,
    "$dist_normal": 2,
    "$dist_exponential": 1,
    "$dist_poisson": 1,
    "$dist_chi_square": 1,
    "$dist_t": 1,
    "$dist_erlang": 2,
}


# cm:7d4a19
def ieee_dist(name: str, seed: int, args: list[int]) -> tuple[int, int]:
    """``(value, next seed)`` of ``$dist_*(seed, args...)`` (IEEE 1364-2005
    17.9.3's C reference, 32-bit ``long``: Icarus' sequences). A non-positive
    mean, degree of freedom or k gives 0 (the reference prints an error)."""
    state = _IeeeSeed(seed)
    a = [_s32(v) for v in args]
    if name == "$dist_uniform":
        value = state.dist_uniform(a[0], a[1])
    elif name == "$dist_normal":
        value = _round_half_away(state.normal(a[0], a[1]))
    elif name == "$dist_exponential":
        value = _round_half_away(state.exponential(a[0])) if a[0] > 0 else 0
    elif name == "$dist_poisson":
        value = state.poisson(a[0]) if a[0] > 0 else 0
    elif name == "$dist_chi_square":
        value = _round_half_away(state.chi_square(a[0])) if a[0] > 0 else 0
    elif name == "$dist_t":
        value = _round_half_away(state.t(a[0])) if a[0] > 0 else 0
    elif name == "$dist_erlang":
        value = _round_half_away(state.erlang(a[0], a[1])) if a[0] > 0 else 0
    else:
        raise ValueError(f"not a $dist_ function: {name}")
    return _s32(value), state.seed
