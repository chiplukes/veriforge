"""SystemVerilog ``string`` variables (IEEE 1800-2017 6.16), as fixed-width
packed vectors, lowered before any engine sees the module (`lower_strings`).

A ``string`` is a 2-state vector of ``STRING_WIDTH`` bits (``STRING_BYTES``
characters) holding its characters right-aligned, with no NUL bytes: the
first character is the most significant non-zero byte, and ``""`` is 0. So
assignment, ``==``/``!=``, passing to ports and storing in arrays work in
every engine as they do for any vector. What a vector can't do is lowered
here, to internal system functions only the reference executor implements
(`eval_string_function`; vm/vm-fast and compiled run a process that calls
one there, as they do for file I/O):

- ``{s, "x"}`` / ``{3{s}}`` with a string operand: ``$__vf_str_pack`` drops
  the NUL bytes between the operands (IEEE: assigning ``"\\0"`` to a string
  is ignored).
- ``<``/``<=``/``>``/``>=`` with string operands compare as text
  (``"b" < "abc"`` is false), through ``$__vf_str_compare``.
- ``s[i]`` reads character *i* from the left (0 past the end); ``s[i] = c``
  replaces it (``$__vf_str_putc``).
- The methods ``len getc putc toupper tolower compare icompare substr atoi
  atohex atooct atobin atoreal itoa hextoa octtoa bintoa``; ``realtoa``
  raises NotImplementedError. ``atoreal`` (``$__vf_str_atoreal``) returns a
  double's bits, which `reals.lower_reals` takes as a real.
- ``$sformatf`` returns a string; ``$sformat(s, ...)`` and ``$swrite(s, ...)``
  become ``s = $sformatf(...)`` (``$swriteb``/``o``/``h``: an argument no
  format takes gets ``%b``/``%o``/``%h``).

``%s`` of a string expression prints its characters without padding
(display_format: the ``STRING_FLAG``). A string longer than STRING_BYTES
keeps its last STRING_BYTES characters.

Before this, a ``string`` variable had no width and stored one bit on every
engine: ``s = "abc"; $display("%s", s)`` printed a blank.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from veriforge.model.expressions import (
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    Range,
    Replication,
    StringLiteral,
    TernaryOp,
)
from veriforge.model.statements import BlockingAssign, NonblockingAssign, SystemTaskCall, TaskEnable
from veriforge.model.variables import Variable, VariableKind

from .value import Value

if TYPE_CHECKING:
    from veriforge.model.design import Module

STRING_BYTES = 1024
STRING_WIDTH = 8 * STRING_BYTES
STRING_TYPE = "string"

_S = "$__vf_str_"
PACK, COMPARE, GETC, PUTC = f"{_S}pack", f"{_S}compare", f"{_S}getc", f"{_S}putc"

# Methods that return a value: method -> internal function (the string is
# its first argument).
_VALUE_METHODS = {
    m: f"{_S}{m}"
    for m in (
        "len",
        "getc",
        "toupper",
        "tolower",
        "compare",
        "icompare",
        "substr",
        "atoi",
        "atohex",
        "atooct",
        "atobin",
        "atoreal",
    )
}
ATOREAL = f"{_S}atoreal"
# Methods that set the string from their argument (`s.itoa(5)`: `s = f(5)`).
_SET_METHODS = {m: f"{_S}{m}" for m in ("itoa", "hextoa", "octtoa", "bintoa")}
_UNSUPPORTED_METHODS = frozenset(("realtoa",))

# The internal functions (and $sformatf), by result width.
STRING_FUNCTION_WIDTHS: dict[str, int] = {
    "$sformatf": STRING_WIDTH,
    PACK: STRING_WIDTH,
    PUTC: STRING_WIDTH,
    GETC: 8,
    **{f: (32 if m in ("len", "compare", "icompare") or m.startswith("ato") else STRING_WIDTH)
       for m, f in _VALUE_METHODS.items() if m not in ("getc", "atoreal")},
    ATOREAL: 64,
    **{f: STRING_WIDTH for f in _SET_METHODS.values()},
}  # fmt: skip
STRING_FUNCTIONS = frozenset(STRING_FUNCTION_WIDTHS)
# Those returning a string (a `%s` of one prints unpadded).
SFORMAT_ATTR = "__vf_sformat"
"""On a ``$sformatf`` made from a ``$sformat``: its first argument is the
format, a register's text too (`FORMAT_VALUE_ATTR`), the rest only data, and
one the format doesn't consume is ignored, as in Icarus. A ``$sformatf``'s
and ``$swrite``'s arguments are a ``$display``'s
(`display_format.lower_display_args`)."""
FORMAT_VALUE_ATTR = "__vf_format_value"
"""On a ``$sformatf`` whose format is a value (``$sformat(r, fmt, x)`` of a
register ``fmt``): the format is that value's text, applied when the call is
evaluated."""
RUNTIME_FORMAT_ATTR = "__vf_runtime_format"
"""On a ``$sformatf`` with a ``string``-typed argument that is a format, as
a string literal is (Icarus: ``$display(fmt, x)`` with ``string fmt =
"%0d"``, ivtest sv_string3; a register's text is a number): its value
``(indexes, canonical)``, the string arguments' indexes and a function from
the arguments -- each of those a literal of its text now -- to `display_format._canonical`'s
format and data, applied when the call is evaluated."""
STRING_RESULT_FUNCTIONS = frozenset(f for f, w in STRING_FUNCTION_WIDTHS.items() if w == STRING_WIDTH)
# Those returning a signed int.
SIGNED_STRING_FUNCTIONS = frozenset(f for f, w in STRING_FUNCTION_WIDTHS.items() if w == 32)  # noqa: PLR2004

_RELATIONAL = frozenset(("<", "<=", ">", ">="))


def _string_range() -> Range:
    return Range(Literal(STRING_WIDTH - 1, width=32), Literal(0, width=32))


def _call(name: str, *args: Expression) -> FunctionCall:
    return FunctionCall(name, list(args), is_system=True)


# ── Values ──────────────────────────────────────────────────────────────


def string_bytes(v: Value) -> bytes:
    """A value's characters: its bytes MSB first without the NUL ones (an x
    bit reads 0)."""
    width = max(v.width, 1)
    return (v.val & ~v.mask).to_bytes((width + 7) // 8, "big").replace(b"\0", b"")


def string_value(data: bytes | str) -> Value:
    """A string value from its characters (Latin-1)."""
    if isinstance(data, str):
        data = data.encode("latin-1", "replace")
    data = data.replace(b"\0", b"")[-STRING_BYTES:]
    return Value(int.from_bytes(data, "big"), width=STRING_WIDTH)


def _int(v: Value) -> int | None:
    return None if v.mask else v.val


def _to_number(text: bytes, base: int) -> int:
    """Icarus's ato*: the leading digits (and underscores) only -- no sign,
    no leading whitespace."""
    n = 0
    for ch in text.decode("latin-1"):
        if ch == "_":
            continue
        try:
            d = int(ch, base)
        except ValueError:
            break
        n = n * base + d
    return n & 0xFFFFFFFF


_STRTOD = re.compile(rb"\s*([+-]?(?:inf(?:inity)?|nan|(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?))", re.I)


def _to_real_bits(text: bytes) -> int:
    """``atoreal``: the leading number as C's ``strtod`` reads it (as
    Icarus: leading whitespace, a sign, ``inf``; an underscore ends it),
    0.0 without one; a double's bits."""
    from .reals import CANONICAL_NAN, to_bits  # noqa: PLC0415

    m = _STRTOD.match(text)
    x = float(m.group(1)) if m else 0.0
    return CANONICAL_NAN if x != x else to_bits(x)  # noqa: PLR0124 -- (NaN)


def _compare(a: bytes, b: bytes) -> int:
    return (a > b) - (a < b)


def eval_string_function(name: str, args: list[Value], *, first_signed: bool = False) -> Value:  # noqa: PLR0911
    """One of the internal string functions (not ``$sformatf``), on evaluated
    arguments. *first_signed*: the first argument is a signed expression
    (``itoa``)."""
    if name in _SET_METHODS.values():
        v = args[0]
        if v.mask:
            return string_value("x")
        n = v.val
        if first_signed and v.width and n >> (v.width - 1) & 1:
            n -= 1 << v.width
        fmt = {f"{_S}itoa": "d", f"{_S}hextoa": "x", f"{_S}octtoa": "o", f"{_S}bintoa": "b"}[name]
        return string_value(format(n, fmt))
    s = string_bytes(args[0])
    if name == PACK:
        return string_value(s)
    if name == f"{_S}len":
        return Value(len(s), width=32)
    if name in (GETC, PUTC):
        i = _int(args[1])
        inside = i is not None and 0 <= i < len(s)
        if name == GETC:
            return Value(s[i] if inside else 0, width=8)  # type: ignore[index]
        c = _int(args[2])
        if not inside or not c or c & 0xFF == 0:  # (IEEE: an index out of range, or 0, changes nothing)
            return string_value(s)
        return string_value(s[:i] + bytes((c & 0xFF,)) + s[i + 1 :])  # type: ignore[operator]
    if name == f"{_S}toupper":
        return string_value(s.upper())
    if name == f"{_S}tolower":
        return string_value(s.lower())
    if name in (COMPARE, f"{_S}icompare"):
        t = string_bytes(args[1])
        if name != COMPARE:
            s, t = s.lower(), t.lower()
        return Value(_compare(s, t) & 0xFFFFFFFF, width=32)
    if name == f"{_S}substr":
        i, j = _int(args[1]), _int(args[2])
        if i is None or j is None or i < 0 or j < i or j >= len(s):
            return string_value(b"")
        return string_value(s[i : j + 1])
    if name == ATOREAL:
        return Value(_to_real_bits(s), width=64)
    base = {f"{_S}atoi": 10, f"{_S}atohex": 16, f"{_S}atooct": 8, f"{_S}atobin": 2}.get(name)
    if base is not None:
        return Value(_to_number(s, base), width=32)
    raise ValueError(f"unknown string function {name}")


# ── Declarations and expressions ───────────────────────────────────────


class StringNames:
    """Which names in a module are strings: variables (``scalars``, and
    ``arrays`` of strings), and ``functions`` returning one. One set for the
    whole module, function locals included (a local shadowing a module
    signal of the same name is not told apart)."""

    __slots__ = ("arrays", "functions", "scalars")

    def __init__(self, module: Module) -> None:
        from .sv_functions import iter_nodes  # noqa: PLC0415

        self.scalars: set[str] = set()
        self.arrays: set[str] = set()
        self.functions = {f.name for f in module.functions if getattr(f, "return_type", None) == STRING_TYPE}
        # (A `parameter string`: `foo.len()` of one was an unresolved call; ivtest br_gh175.)
        self.scalars.update(p.name for p in module.parameters if p.param_type == STRING_TYPE)
        for node in iter_nodes(module, set()):
            if isinstance(node, Variable) and node.type_name == STRING_TYPE:
                (self.arrays if node.dimensions else self.scalars).add(node.name)
            elif getattr(node, "data_type", None) == STRING_TYPE and hasattr(node, "direction"):
                self.scalars.add(node.name)  # type: ignore[attr-defined]  # (a port)

    def __bool__(self) -> bool:
        return bool(self.scalars or self.arrays or self.functions)

    def is_string(self, expr: Expression) -> bool:
        """Whether *expr* is a string-typed expression."""
        if isinstance(expr, Identifier):
            name = ".".join([*expr.hierarchy, expr.name]) if expr.hierarchy else expr.name
            return name in self.scalars
        if isinstance(expr, BitSelect):
            target = expr.target
            while isinstance(target, BitSelect):
                target = target.target
            return isinstance(target, Identifier) and target.name in self.arrays
        if isinstance(expr, FunctionCall):
            name = expr.name.lower()
            return name in STRING_RESULT_FUNCTIONS or expr.name in self.functions
        if isinstance(expr, TernaryOp):
            return self.is_string(expr.true_expr) or self.is_string(expr.false_expr)
        return False


def _declare(module: Module) -> bool:
    """Give every string declaration its width; whether there was one."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    found = False
    for node in iter_nodes(module, set()):
        if isinstance(node, Variable) and node.type_name == STRING_TYPE and node.width is None:
            node.width = _string_range()
            node.kind = VariableKind.BIT  # (2-state: starts as "")
            node.signed = False
            found = True
        elif getattr(node, "data_type", None) == STRING_TYPE and hasattr(node, "direction") and node.width is None:  # type: ignore[attr-defined]
            node.width = _string_range()  # type: ignore[attr-defined]
            found = True
    for func in [*module.functions]:
        if getattr(func, "return_type", None) == STRING_TYPE and func.return_range is None:
            func.return_range = _string_range()
            found = True
    return found


_KEY_TYPES = frozenset(
    ("int", "integer", "string", "byte", "shortint", "longint", "bit", "logic", "reg", "time", "shortreal", "real")
)


def reject_associative_arrays(module: Module) -> None:
    """Raise NotImplementedError for an associative array (``int a [string];``,
    IEEE 1800-2017 7.8), declared anywhere in *module*: the parser reads its
    ``[key_type]`` as a size, ``[0:key_type-1]``, so it simulated as a fixed
    array over an invented range -- silently."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    key_types = _KEY_TYPES | {td.name for td in getattr(module, "typedefs", [])}
    for node in iter_nodes(module, set()):
        for dim in getattr(node, "dimensions", None) or []:
            size = dim.lsb if isinstance(dim, Range) else None
            if (
                isinstance(size, BinaryOp)
                and size.op == "-"
                and isinstance(size.left, Identifier)
                and not size.left.hierarchy
                and size.left.name in key_types
            ):
                raise NotImplementedError(
                    f"Associative arrays (IEEE 1800-2017 7.8) are not supported: "
                    f"{getattr(node, 'name', '?')} [{size.left.name}] (module {module.name!r})"
                )


_SPEC = re.compile(r"%[-+0-9.]*([a-zA-Z%])")


def _with_radix(args: list[Expression], radix: str) -> list[Expression]:
    """*args* of ``$swrite<radix>`` with ``%<radix>`` before each one that
    no format string takes."""
    out: list[Expression] = []
    pending = 0  # (arguments the format strings so far still take)
    for arg in args:
        if isinstance(arg, StringLiteral):
            pending += sum(1 for m in _SPEC.finditer(arg.value) if m.group(1).lower() not in "%ml")
        elif pending:
            pending -= 1
        else:
            out.append(StringLiteral(f"%{radix}", loc=arg.loc))
        out.append(arg)
    return out


# cm:7d3e05
def lower_strings(module: Module) -> Module:
    """Lower *module*'s string variables, methods and ``$sformat``/``$swrite``,
    in place (see the module docstring); reject associative arrays."""
    from .sv_functions import _replace_statements, _rewrite, iter_nodes  # noqa: PLC0415

    reject_associative_arrays(module)

    replacements: dict[int, object] = {}
    for node in iter_nodes(module, set()):
        if not isinstance(node, SystemTaskCall):
            continue
        name = node.task_name.lower()
        if name in ("$sformat", "$swrite", "$swriteb", "$swriteo", "$swriteh") and node.arguments:
            target, *rest = node.arguments
            if name[-1] in "boh":
                rest = _with_radix(rest, name[-1])
            call = _call("$sformatf", *rest)
            if name == "$sformat":
                call.attributes[SFORMAT_ATTR] = None
            replacements[id(node)] = BlockingAssign(target, call, loc=node.loc)
    if replacements:
        _replace_statements(module, replacements, set())
    if (
        not _declare(module)
        and not any(p.param_type == STRING_TYPE for p in module.parameters)
        and not any(
            isinstance(n, FunctionCall) and n.name in STRING_RESULT_FUNCTIONS for n in iter_nodes(module, set())
        )
    ):  # (no strings: a string-result call, `v.name()` (enum_methods) or `$sformatf`, still makes `{...}` one)
        return module
    names = StringNames(module)

    # Statements: `s.putc(i, c)`, `s.itoa(v)`, `s[i] = c`.
    replacements = {}
    for node in iter_nodes(module, set()):
        if isinstance(node, TaskEnable) and "." in node.task_name:
            base, method = node.task_name.rsplit(".", 1)
            if base not in names.scalars:
                continue
            if method in _UNSUPPORTED_METHODS:
                raise NotImplementedError(f"The string method {method}() is not supported ({base}.{method})")
            if method == "putc":
                rhs: Expression = _call(PUTC, Identifier(base), *node.arguments)
            elif method in _SET_METHODS:
                rhs = _call(_SET_METHODS[method], *node.arguments)
            else:
                continue
            replacements[id(node)] = BlockingAssign(Identifier(base), rhs, loc=node.loc)
        elif (
            isinstance(node, (BlockingAssign, NonblockingAssign))
            and isinstance(node.lhs, BitSelect)
            and isinstance(node.lhs.target, Identifier)
            and node.lhs.target.name in names.scalars
        ):
            base_id = node.lhs.target
            node.rhs = _call(PUTC, Identifier(base_id.name), node.lhs.index, node.rhs)
            node.lhs = base_id
    if replacements:
        _replace_statements(module, replacements, set())

    def lower(expr: Expression) -> Expression | None:
        if isinstance(expr, FunctionCall) and "." in expr.name and not expr.name.startswith("$"):
            base, method = expr.name.rsplit(".", 1)
            if base not in names.scalars:
                return None
            if method in _UNSUPPORTED_METHODS:
                raise NotImplementedError(f"The string method {method}() is not supported ({base}.{method})")
            if method in _VALUE_METHODS:
                return _call(_VALUE_METHODS[method], Identifier(base), *expr.arguments)
            return None
        if isinstance(expr, BitSelect) and isinstance(expr.target, Identifier) and expr.target.name in names.scalars:
            return _call(GETC, expr.target, expr.index)
        if isinstance(expr, Concatenation) and any(names.is_string(p) for p in expr.parts):
            return _call(PACK, expr)
        if isinstance(expr, Replication) and names.is_string(expr.value):
            return _call(PACK, expr)
        if isinstance(expr, BinaryOp) and expr.op in _RELATIONAL:
            left, right = expr.left, expr.right
            strings = [names.is_string(left), names.is_string(right)]
            if any(strings) and all(s or isinstance(e, StringLiteral) for s, e in zip(strings, (left, right))):
                return BinaryOp(expr.op, _call(COMPARE, left, right), Literal(0, width=32, signed=True))
        return None

    _rewrite(module, lower, set())
    return module
