"""``$display``-family argument formatting (IEEE 1800 21.2.1), with Icarus's
conventions, shared by every engine:

- ``%h``/``%x``/``%o``/``%b`` print every digit of the value's width
  (``8'h5`` -> ``05``); ``%0h`` strips leading zeros. A digit whose bits are
  all x prints ``x``, one with only some x bits ``X`` (z shares x's encoding
  in this 4-state model, so it prints as x).
- ``%d`` is right-justified to the widest decimal of the value's width
  (one column more when signed: ``-128``); ``%0d`` doesn't pad. An all-x
  value prints ``x``, a partly-x one ``X``. Signed arguments print negative.
- An explicit field width only pads (spaces, or zeros with ``%0<w>``: a
  sign comes first, ``-0000123``); ``%-<w>`` pads on the right instead, and
  ``%-0<w>`` prints the fewest digits padded on the right. ``%+d`` puts a
  ``+`` before a non-negative decimal (the radix specifiers ignore it).
- ``%c`` pads like a number (``%04c``: ``000c``); ``%E``/``%G`` print an
  uppercase exponent; ``%u``/``%z`` the raw 32-bit words, least
  significant first, little-endian; ``%v`` each bit's strength: a net
  resolved with strengths (`net_drivers.StrengthTable`) prints its own
  (``Pu1``, ``StL``, ``65X``), its argument the strength bytes with
  ``SIGNED_FLAG`` on the ``%v``; any other value as a strong driver
  (``St0``/``St1``/``StX``/``HiZ``).
- An argument not consumed by a format string prints as ``%d``; every
  string-literal argument (and an untyped string parameter) is itself a
  format string. A specifier with no argument left, or an unknown one
  (``%y``, ``%l``), prints in angle brackets (``<%d>``) and consumes
  nothing; a ``%`` at the end prints itself.

``lower_display_args`` (run before any engine sees the module) rewrites
each display-family call to one format string with exactly one argument
per data-consuming specifier, and flags each signed ``%d`` argument with
``SIGNED_FLAG`` right after its ``%`` -- so the engines need neither
signedness analysis nor the leftover-argument rule. ``apply_format`` is
the reference executor's and the vm's formatter; compiled code emits its
own for the specifiers ``needs_reference_format`` doesn't flag.

Before this, every engine printed any value containing x as a lone ``x``,
never padded, printed signed values as unsigned and dropped leftover
arguments; compiled ignored x bits entirely and truncated wide values to
64 bits; vm-fast printed a wide ``%h`` as 0.
"""

from __future__ import annotations

import re

import math
import struct
from collections.abc import Iterator
from typing import TYPE_CHECKING, TypeGuard

from veriforge.model.expressions import EmptyArgument, Expression, FunctionCall, Identifier, StringLiteral
from veriforge.model.functions import FunctionDecl, TaskDecl
from veriforge.model.base import VerilogNode
from veriforge.model.statements import ParBlock, SeqBlock, SystemTaskCall
from veriforge.model.variables import Variable
from veriforge.semantics import expr_signed, signed_memory_names, typedef_signed

from .severity import SCOPE_ATTR as SEVERITY_SCOPE_ATTR
from .sv_functions import iter_nodes

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.nets import Net
    from veriforge.model.parameters import Parameter
    from veriforge.model.ports import Port

    from .net_drivers import StrengthTable
    from .value import Value

SIGNED_FLAG = "\x1d"
# On `%s`, the same flag: the argument is a string (sim/strings.py), printed
# without its leading NUL bytes instead of a space for each.
STRING_FLAG = SIGNED_FLAG
# The argument is a double's bit pattern (a lowered real, sim/reals.py):
# `%e`/`%f`/`%g` print it as that double; REAL_ALT_FLAG in C's alternate
# form (`%#g`, Icarus's format for an unformatted real: `3.25000`).
REAL_FLAG = "\x1e"
REAL_ALT_FLAG = "\x1f"
_REAL_MARKER = "$__vf_rdisp"  # (sim/reals.py: DISPLAY_MARKER)
# Specifiers that consume an argument (the engines' formatters agree).
CONSUMING = frozenset("dhxobcstefguzv")
_DISPLAY_TASKS = {"$display", "$write", "$monitor", "$strobe", "$info", "$warning", "$error", "$fatal"}
_FILE_TASKS = {"$fdisplay", "$fwrite", "$fstrobe"}
_RADIX_TASKS = {
    f"{base}{radix}"
    for base in ("$display", "$write", "$strobe", "$monitor", "$fdisplay", "$fwrite", "$fstrobe")
    for radix in "hbo"
}
_RADIX_BITS = {"h": 4, "x": 4, "o": 3, "b": 1}
_DIGITS = "0123456789abcdef"
_SCOPE_TASKS = {
    "$display", "$write", "$strobe", "$monitor", "$fdisplay", "$fwrite", "$fstrobe",
    "$info", "$warning", "$error", "$fatal",
}  # fmt: skip


def decimal_width(width: int, signed: bool) -> int:  # noqa: FBT001
    """Columns ``%d`` pads a *width*-bit value to."""
    if width <= 1:
        return 1  # a 1-bit signed value too (Icarus: `[0]`, not `[ 0]`)
    return len(str(-(1 << (width - 1)))) if signed else len(str((1 << width) - 1))


def format_value(  # noqa: PLR0913
    v: Value,
    spec: str,
    field_width: int,
    zero_pad: bool,  # noqa: FBT001
    signed: bool,  # noqa: FBT001
    plus: bool = False,  # noqa: FBT001, FBT002
) -> str:
    """Format one argument for ``%d``/``%h``/``%x``/``%o``/``%b``; *plus*:
    ``%+d`` (a ``+`` before a non-negative decimal, one column more by
    default; the radix specifiers ignore it, as Icarus does)."""
    width = max(v.width, 1)
    full = (1 << width) - 1
    mask, val = v.mask & full, v.val & full
    if spec == "d":
        sign = ""
        if mask:
            digits = _unknown_digit(mask, val, full)
        else:
            number = val - (1 << width) if signed and val >> (width - 1) else val
            digits = str(abs(number))
            sign = "-" if number < 0 else ""
        if plus and not sign:
            sign = "+"
        if field_width and zero_pad:  # (`%08d` of -123: `-0000123`, the sign first)
            return sign + digits.rjust(field_width - len(sign), "0")
        s = sign + digits
        if field_width:
            return s.rjust(field_width)
        return s if zero_pad else s.rjust(decimal_width(width, signed) + (1 if plus and not signed else 0))
    bits = _RADIX_BITS[spec]
    chars = []
    for d in range((width + bits - 1) // bits - 1, -1, -1):
        shift = d * bits
        group = (1 << min(bits, width - shift)) - 1
        m = (mask >> shift) & group
        if not m:
            chars.append(_DIGITS[(val >> shift) & group])
        else:
            chars.append(_unknown_digit(m, (val >> shift) & group, group))
    s = "".join(chars)
    if field_width:
        return s.rjust(field_width, "0" if zero_pad else " ")
    if zero_pad:
        s = s.lstrip("0") or "0"
    return s


def _unknown_digit(mask: int, val: int, full: int) -> str:
    """The digit Icarus prints for a group of bits with x/z ones (IEEE
    1364-2005 17.1.1.3): ``x``/``z`` when every bit is x/z, else ``X`` if
    any is x, ``Z`` if only z."""
    xbits = mask & ~val
    if mask == full:
        if not xbits:
            return "z"
        if xbits == full:
            return "x"
    return "X" if xbits else "Z"


def format_real(  # noqa: PLR0913
    v: Value,
    spec: str,
    field_width: int,
    precision: int | None,
    zero_pad: bool,
    signed: bool,  # noqa: FBT001
    real: int = 0,
    flags: str = "",
) -> str:
    """``%e``/``%f``/``%g`` (``%E``/``%G``) of an argument, as C/Icarus print
    it: an integer (x/z bits read as 0), or with *real* a double's bit
    pattern (2: C's alternate form, `%#g`). *flags*: C's ``-`` and ``+``."""
    if real:
        x = struct.unpack("<d", struct.pack("<Q", v.val & ~v.mask & 0xFFFFFFFFFFFFFFFF))[0]
        if real == 2:  # noqa: PLR2004
            flags += "#"
    else:
        width = max(v.width, 1)
        # x/z bits read as 0 (as in Icarus: `8'bx0000001` prints 1.0)
        val = v.val & ~v.mask & ((1 << width) - 1)
        if signed and val >> (width - 1):
            val -= 1 << width
        try:
            x = float(val)
        except OverflowError:  # beyond double range (> ~1024 bits): +/-inf
            x = -math.inf if val < 0 else math.inf
    pad = "0" if zero_pad and field_width and "-" not in flags else ""
    prec = 6 if precision is None else precision
    return _c_special(f"%{flags}{pad}{field_width or ''}.{prec}{spec}" % x, x)


def format_string(v: Value, field_width: int, sized: bool, *, string: bool = False) -> str:  # noqa: FBT001
    """``%s``: every byte of the value, MSB first, a zero (or x) byte as a
    space (Icarus: `"ab"` in a 5-byte reg prints `   ab`); with a field
    width (*sized*, `%0s` too) the leading zero and x bytes go and the rest
    is right-justified to it (a real leading space stays: `%0s` of
    `"   A"`). A *string* (`STRING_FLAG`) drops its leading NUL bytes
    instead of printing a space for each."""
    width = max(v.width, 1)
    chars = []
    lead = string or sized
    for k in range((width + 7) // 8 - 1, -1, -1):
        b = (v.val >> (8 * k)) & 0xFF
        m = (v.mask >> (8 * k)) & 0xFF
        if lead and ((b == 0 and not m) or (sized and m)):
            continue
        lead = False
        chars.append(" " if b == 0 or m else chr(b))
    return "".join(chars).rjust(field_width)


def format_char(v: Value, field_width: int, zero_pad: bool) -> str:  # noqa: FBT001
    """``%c``: the low byte as a character (``?`` if it has x bits), padded
    to a field width with spaces, or zeros with ``%0<w>c`` (Icarus)."""
    ch = chr(v.val & 0xFF) if not v.mask & 0xFF else "?"
    return ch.rjust(field_width, "0" if zero_pad else " ")


def format_binary(v: Value, spec: str) -> str:
    """``%u``/``%z``: the value as raw bytes, 32 bits at a time from the
    least significant, each word little-endian (IEEE 1800 21.2.1.7). ``%u``
    reads x/z bits as 0; ``%z`` gives each word's aval then bval (x: aval 1,
    bval 1; z: aval 0, bval 1)."""
    width = max(v.width, 1)
    full = (1 << width) - 1
    out: list[str] = []
    for k in range((width + 31) // 32):
        val = (v.val >> (32 * k)) & 0xFFFFFFFF & (full >> (32 * k))
        mask = (v.mask >> (32 * k)) & 0xFFFFFFFF & (full >> (32 * k))
        words = [val & ~mask] if spec == "u" else [val ^ mask, mask]
        out.extend(word.to_bytes(4, "little").decode("latin-1") for word in words)
    return "".join(out)


_STRENGTH_NAMES = {7: "Su", 6: "St", 5: "Pu", 4: "La", 3: "We", 2: "Me", 1: "Sm", 0: "Hi"}


def strength_text(byte: int) -> str:
    """One bit's ``%v`` text from its strength byte (`net_drivers.strength_byte`),
    as Icarus prints it: ``Pu1``, ``HiZ``, an x with a highz end ``StL``/``StH``,
    a range's two levels and value (``650``: St0 to Pu0, ``651``: St1 to
    Pu1, ``65X``: St0 to Pu1)."""
    if byte & 0x77 == 0:
        return "HiZ"
    lo, hi = byte & 7, byte >> 4 & 7
    if byte & 0x88 in (0, 0x88):
        value = str(byte >> 7)
        if lo == hi:
            return _STRENGTH_NAMES[lo] + value
        return f"{lo}{hi}0" if value == "0" else f"{hi}{lo}1"
    if lo == hi:
        return _STRENGTH_NAMES[lo] + "X"
    if hi == 0:
        return _STRENGTH_NAMES[lo] + "L"
    if lo == 0:
        return _STRENGTH_NAMES[hi] + "H"
    return f"{lo}{hi}X"


def format_strength(v: Value, *, strengths: bool = False) -> str:
    """``%v``: each bit's strength and value, MSB first, joined by ``_``.
    *strengths*: *v* is the bits' strength bytes (`strength_text`); else
    every bit is a strong driver (``St0``, ``St1``, ``StX``) or undriven
    (``HiZ``)."""
    if strengths:
        return "_".join(
            "StX" if v.mask >> 8 * k & 0xFF else strength_text(v.val >> 8 * k & 0xFF)
            for k in range(max(v.width // 8, 1) - 1, -1, -1)
        )
    width = max(v.width, 1)
    names = []
    for k in range(width - 1, -1, -1):
        if (v.mask >> k) & 1:
            names.append("HiZ" if (v.val >> k) & 1 else "StX")
        else:
            names.append(f"St{(v.val >> k) & 1}")
    return "_".join(names)


_SPEC = re.compile(r"%(\x1d?)([\x1e\x1f]?)([-+0]*)(\d*)(?:\.(\d*))?(.)", re.S)


# cm:4f8c2a
def apply_format(fmt: str, args: list[Value], sim_time: int) -> str:
    """A canonical format string (``lower_display_args``) applied to the
    evaluated *args*: the reference executor's and the vm's formatter
    (compiled code has its own, ``_emit_format_string``, for the
    specifiers ``needs_reference_format`` doesn't flag)."""
    result: list[str] = []
    arg_idx = 0
    i = 0
    while i < len(fmt):
        j = fmt.find("%", i)
        if j < 0:
            result.append(fmt[i:])
            break
        result.append(fmt[i:j])
        match = _SPEC.match(fmt, j)
        if match is None:
            break  # (a lone `%` at the end: lower_display_args made it `%%`)
        i = match.end()
        signed = bool(match.group(1))  # (on `%s`: STRING_FLAG)
        real = {REAL_FLAG: 1, REAL_ALT_FLAG: 2}.get(match.group(2), 0)
        flags = match.group(3)
        left, plus = "-" in flags, "+" in flags
        zero_pad = "0" in flags
        width = int(match.group(4) or 0)
        precision = None if match.group(5) is None else int(match.group(5) or 0)
        raw = match.group(6)
        spec = raw.lower()
        if spec == "%":
            result.append("%")
            continue
        if spec == "m":
            result.append("<module>")
            continue
        if spec not in CONSUMING:
            result.append(match.group(0))
            continue
        if arg_idx >= len(args):
            if spec == "t":  # (no argument: the current time)
                result.append(str(sim_time).rjust(width if (width or zero_pad) else 20))
            else:
                result.append("%" + spec)
            continue
        v = args[arg_idx]
        arg_idx += 1
        if spec in "efg":
            result.append(format_real(v, raw, width, precision, zero_pad, signed, real, flags.replace("0", "")))
            continue
        if left and width and (zero_pad or spec == "s"):
            # `%-08d`/`%-016b`: the fewest digits, padded on the right
            # (Icarus; the zero flag doesn't pad); `%-8s`: the text without
            # its leading zero bytes, its own leading spaces kept.
            result.append(_field(v, spec, 0, True, signed, plus).ljust(width))
            continue
        text = _field(v, spec, width, zero_pad, signed, plus)
        result.append(left_justify(text) if left else text)
    return "".join(result)


def _field(  # noqa: PLR0913
    v: Value,
    spec: str,
    width: int,
    zero_pad: bool,
    signed: bool,
    plus: bool,  # noqa: FBT001
) -> str:
    """One consuming field other than ``%e``/``%f``/``%g`` (see apply_format)."""
    if spec in "dhxob":
        return format_value(v, spec, width, zero_pad, signed, plus)
    if spec == "t":
        # %t: the argument (normally $time) as a time, right-justified in 20
        # columns unless a width is given (%0t: none), as in Icarus/the
        # default $timeformat.
        return (str(v.val) if v.mask == 0 else "x").rjust(width if (width or zero_pad) else 20)
    if spec == "c":
        return format_char(v, width, zero_pad)
    if spec == "s":
        return format_string(v, width, bool(width or zero_pad), string=signed)
    if spec in "uz":
        return format_binary(v, spec)
    return format_strength(v, strengths=signed).rjust(width)  # %v (SIGNED_FLAG: strength bytes)


def needs_reference_format(fmt: str) -> bool:
    """Whether a canonical format string uses something compiled code's own
    formatter (``_emit_format_string``) doesn't do: a ``+`` flag, ``%c``
    with a width, ``%-0<w>`` of an integer, ``%-<w>s``, a zero-padded signed ``%d``,
    ``%E``/``%G``, ``%u``/``%z``/``%v``. Its process then runs on the
    reference executor (``_has_reference_tasks``)."""
    for match in _SPEC.finditer(fmt):
        flags, width, raw = match.group(3), match.group(4), match.group(6)
        spec = raw.lower()
        if spec == "%":
            continue
        if "+" in flags or raw in "EG" or spec in "uzv":
            return True
        if spec == "c" and (flags or width):
            return True
        if spec in "dhxobs" and "-" in flags and width and ("0" in flags or spec == "s"):
            return True
        if spec == "d" and match.group(1) and "0" in flags and width:
            return True
    return False


def left_justify(text: str) -> str:
    """``%-...``: the same text with its leading padding moved to the end
    (Icarus: `%-5h` of 8'h5 is `05   `, `%-d` keeps the default width)."""
    content = text.lstrip(" ")
    return content.ljust(len(text))


def _c_special(text: str, x: float) -> str:
    """Python spells C's `inf`/`nan` the same, but zero-pads them
    (`%010f` of inf: `0000000inf`); C pads with spaces."""
    if math.isfinite(x):
        return text
    stripped = text.lstrip("0") or text
    return stripped.rjust(len(text)) if stripped != text else text


_SCOPE_ATTR = "__vf_scope"
MODULE_SCOPE_ATTR = "__vf_module_scope"  # (`%m` without enclosing blocks: `$printtimescale`, sim/timescale.py)
_LOCAL_SUBPROGRAM_NAME_ATTR = "__vf_local_subprogram_name"


def mark_instance_scope(node: object, prefix: str) -> None:
    """Flattening: record that the display tasks below *node* now live in
    instance *prefix* (relative to the enclosing module; an outer level
    prepends its own prefix when it inlines this one in turn)."""
    for task in _iter_scope_tasks(node, set()):
        inner = task.attributes.get(_SCOPE_ATTR)
        task.attributes[_SCOPE_ATTR] = f"{prefix}.{inner}" if inner else prefix


def substitute_scope_names(module: Module) -> None:
    """Replace ``%m`` in every display-family format string in the flattened
    *module*, in place, with the task's hierarchical scope name as Icarus
    prints it: the top module, the instance path recorded by
    ``mark_instance_scope``, then any enclosing named block or function/
    task (``top.u_sub.blk``). It used to print a ``<module>`` placeholder."""
    _substitute_scope(module, "", module.name, set())


_RADIX_SUFFIX = re.compile(r"^(\$f?(?:display|write|strobe|monitor))[hbo]$")


def _base_task_name(name: str) -> str:
    """``$display`` for ``$displayh``/``b``/``o`` (and likewise for write,
    strobe, monitor and their $f forms). (``rstrip("hbo")`` made ``$info``
    ``$inf``, so its ``%m`` was never replaced.)"""
    return _RADIX_SUFFIX.sub(r"\1", name.lower())


def _is_scope_call(node: object) -> TypeGuard[SystemTaskCall | FunctionCall]:
    """A display-family task, or ``$sformatf`` (``$swrite``/``$sformat``
    become one, sim/strings.py): the calls whose ``%m`` names their scope."""
    if isinstance(node, SystemTaskCall):
        return _base_task_name(node.task_name) in _SCOPE_TASKS
    return isinstance(node, FunctionCall) and node.name.lower() == "$sformatf"


def _iter_scope_tasks(node: object, seen: set[int]) -> Iterator[SystemTaskCall | FunctionCall]:
    for n in iter_nodes(node, seen):
        if _is_scope_call(n) or (isinstance(n, FunctionCall) and n.name in ("$sscanf", "$fscanf")):
            yield n


def _scan_scope(fmt: Expression, scope: str) -> None:
    """Each ``%m`` of a ``$sscanf``/``$fscanf`` format literal (or of each
    literal of a choice of them, sim/timescale.py) as `scanf.scope_spec`."""
    from veriforge.model.expressions import TernaryOp  # noqa: PLC0415

    from .scanf import scope_spec  # noqa: PLC0415

    if isinstance(fmt, TernaryOp):
        _scan_scope(fmt.true_expr, scope)
        _scan_scope(fmt.false_expr, scope)
    elif isinstance(fmt, StringLiteral) and "%" in fmt.value:
        fmt.value = re.sub(
            r"%(%|\*?[mM])",
            lambda m: "%%" if m.group(1) == "%" else "%" + m.group(1)[:-1] + scope_spec(scope)[1:],
            fmt.value,
        )


def _substitute_scope(node: object, named: str, top: str, seen: set[int]) -> None:
    if id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, (FunctionDecl, TaskDecl)):
        named = f"{named}.{node.attributes.get(_LOCAL_SUBPROGRAM_NAME_ATTR, node.name)}"
    elif isinstance(node, (SeqBlock, ParBlock)) and node.name:
        named = f"{named}.{node.name}"
    if isinstance(node, SystemTaskCall) and not _is_scope_call(node):
        return
    if isinstance(node, FunctionCall) and node.name in ("$sscanf", "$fscanf") and len(node.arguments) > 1:
        inst = node.attributes.get(_SCOPE_ATTR)
        _scan_scope(node.arguments[1], f"{top}{'.' + inst if inst else ''}{named}")
    if _is_scope_call(node):
        inst = node.attributes.get(_SCOPE_ATTR)
        scope = f"{top}{'.' + inst if inst else ''}{'' if MODULE_SCOPE_ATTR in node.attributes else named}"
        node.attributes[SEVERITY_SCOPE_ATTR] = scope  # (severity.severity_display's "Scope:")
        for arg in node.arguments:
            if isinstance(arg, StringLiteral) and "%" in arg.value:
                arg.value = _replace_scope_spec(arg.value, scope)
    for klass in type(node).__mro__:
        for slot in getattr(klass, "__slots__", ()):
            if slot in ("parent", "loc", "_parse_tree", "attributes", "comments", "drivers", "loads"):
                continue
            value = getattr(node, slot, None)
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, VerilogNode):
                    _substitute_scope(item, named, top, seen)


_SCOPE_SPEC = re.compile(r"%(-?)(\d*)[mM]")


def _replace_scope_spec(fmt: str, scope: str) -> str:
    """Each ``%m`` of *fmt* as *scope*, padded to a field width (``%10m``;
    ``%-10m`` on the right, as in Icarus)."""
    out: list[str] = []
    i = 0
    while i < len(fmt):
        if fmt[i] == "%" and i + 1 < len(fmt):
            match = _SCOPE_SPEC.match(fmt, i)
            if match:
                width = int(match.group(2) or 0)
                text = scope.ljust(width) if match.group(1) else scope.rjust(width)
                out.append(text.replace("%", "%%"))
                i = match.end()
                continue
            out.append(fmt[i : i + 2])  # incl. "%%"
            i += 2
            continue
        out.append(fmt[i])
        i += 1
    return "".join(out)


# cm:9d3a7e
def lower_display_args(module: Module, strengths: StrengthTable | None = None) -> Module:
    """Canonicalize every display-family call in *module*, in place (see
    the module docstring); *strengths*: the nets resolved with strengths
    (`net_drivers.resolve_net_drivers`), whose ``%v`` prints them."""
    from .strings import StringNames  # noqa: PLC0415

    substitute_scope_names(module)
    _substitute_string_parameters(module)
    strings = StringNames(module)
    strength_of = _strength_bytes(strengths or {})
    module_signed = _signed_names(module)
    func_signed = {f.name: bool(f.signed) for f in module.functions}
    memories = signed_memory_names(module)  # (`%d` of a signed memory's word is signed)
    done: set[int] = set()
    # Function/task bodies first, so their own ports and locals count too.
    subs: list[FunctionDecl | TaskDecl] = [*module.functions, *module.tasks]
    for sub in subs:
        local_signed = module_signed | _signed_names(sub)
        for node in iter_nodes(sub, set()):
            if isinstance(node, (SystemTaskCall, FunctionCall)) and id(node) not in done:
                done.add(id(node))
                _lower_task(node, local_signed, func_signed, memories, strings.is_string, strength_of)
    for node in iter_nodes(module, set()):
        if isinstance(node, (SystemTaskCall, FunctionCall)) and id(node) not in done:
            _lower_task(node, module_signed, func_signed, memories, strings.is_string, strength_of)
    return module


def _strength_bytes(table: StrengthTable):
    """``%v``'s argument for an expression naming a net of *table* (a whole
    one, or a constant bit of one): its strength bytes; else None."""
    from veriforge.model.expressions import BitSelect, Concatenation  # noqa: PLC0415
    from veriforge.semantics import const_int  # noqa: PLC0415

    from .net_drivers import _full_name, _select  # noqa: PLC0415

    def strength_of(expr: Expression) -> Expression | None:
        index = None
        if isinstance(expr, BitSelect):
            index = const_int(expr.index, {})
            if index is None:
                return None
            expr = expr.target
        name = _full_name(expr) if isinstance(expr, Identifier) else None
        bits = table.get(name) if name is not None else None
        if not bits:
            return None
        if index is not None:
            if not 0 <= index < len(bits):
                return None
            bits = [bits[index]]
        pieces = [_select(net, base + 7, base, width) for net, base, width in reversed(bits)]
        return pieces[0] if len(pieces) == 1 else Concatenation(pieces)

    return strength_of


def _substitute_string_parameters(module: Module) -> None:
    """A display task's argument naming an untyped parameter whose value is a
    string literal becomes that literal, so it is a format string as one
    written in place would be (Icarus: `parameter p = "PASSED";
    $display(p)` prints `PASSED`, not its value as a number)."""
    texts = {
        p.name: p.default_value.value
        for p in module.parameters
        if isinstance(p.default_value, StringLiteral) and p.param_type is None and p.width is None
    }
    if not texts:
        return
    for task in _iter_scope_tasks(module, set()):
        task.arguments = [
            StringLiteral(texts[a.name], loc=a.loc)
            if isinstance(a, Identifier) and not a.hierarchy and a.name in texts
            else a
            for a in task.arguments
        ]


def _lower_task(
    task: SystemTaskCall | FunctionCall,
    signed_names: set[str],
    func_signed: dict[str, bool],
    memories: frozenset[str] = frozenset(),
    is_string=None,
    strength_of=None,
) -> None:
    signed_of = (lambda n: n in signed_names, lambda f: func_signed.get(f, False), memories)
    if isinstance(task, FunctionCall):
        if task.name.lower() == "$sformatf" and task.arguments:
            from .strings import FORMAT_VALUE_ATTR, SFORMAT_ATTR  # noqa: PLC0415

            # (`$sformat`: the first argument is the format, a register's
            # text too, the rest only data -- an extra one is ignored, as
            # Icarus does. `$sformatf`'s and `$swrite`'s are a `$display`'s.)
            sformat = SFORMAT_ATTR in task.attributes
            if sformat and not isinstance(task.arguments[0], StringLiteral):
                task.attributes[FORMAT_VALUE_ATTR] = None
                return
            if not sformat and _mark_string_formats(task, list(task.arguments), signed_of, "d", is_string, strength_of):
                return
            fmt, data = _canonical(
                list(task.arguments),
                (lambda n: n in signed_names, lambda f: func_signed.get(f, False), memories),
                is_string=is_string,
                strength_of=strength_of,
                first_only=sformat,
            )
            task.arguments = [fmt, *data]
        return
    name = task.task_name.lower()
    default_spec = "d"
    if name in _RADIX_TASKS:
        # $displayh/$writeb/$fdisplayo/...: the plain task, with leftover
        # arguments in that radix (they used to be ignored entirely).
        name, default_spec = name[:-1], name[-1]
        task.task_name = name
    args = list(task.arguments)
    if name in _FILE_TASKS:
        keep = 1
    elif name == "$fatal" and args and not isinstance(args[0], StringLiteral):
        keep = 1  # finish_number
    elif name in _DISPLAY_TASKS:
        keep = 0
    else:
        return
    if len(args) <= keep:
        return
    runtime = FunctionCall("$sformatf", args[keep:])
    if _mark_string_formats(runtime, args[keep:], signed_of, default_spec, is_string, strength_of):
        # (Printed as the string it makes: `%s`, without padding.)
        task.arguments = [*args[:keep], StringLiteral(value=f"%{STRING_FLAG}s"), runtime]
        return
    fmt, data = _canonical(
        args[keep:],
        signed_of,
        default_spec,
        is_string=is_string,
        strength_of=strength_of,
    )
    task.arguments = [*args[:keep], fmt, *data]


def _mark_string_formats(  # noqa: PLR0913
    call: FunctionCall, args: list[Expression], signed_of, default_spec: str, is_string, strength_of
) -> bool:
    """Mark *call* (*args*: a display's formatted arguments) with
    `RUNTIME_FORMAT_ATTR` when one of them is of type ``string``; whether it was."""
    from .strings import RUNTIME_FORMAT_ATTR  # noqa: PLC0415

    if is_string is None:
        return False
    # (Not a `$sformatf`: lowering makes those, e.g. `$realtime` after an
    # empty argument, timescale's `%t`; their text is data, never a format.)
    indexes = [
        i
        for i, a in enumerate(args)
        if not isinstance(a, StringLiteral)
        and not (isinstance(a, FunctionCall) and a.name.lower() == "$sformatf")
        and is_string(a)
    ]
    # (Only one where a format would be: `$display("%s", s)` prints `s`.)
    i = 0
    while i < len(args) and (i not in indexes):
        i += 1 + (_consumed_count(args[i].value) if isinstance(args[i], StringLiteral) else 0)  # type: ignore[attr-defined]
    if i >= len(args):
        return False

    def canonical(values: list[Expression]) -> tuple[StringLiteral, list[Expression]]:
        return _canonical(values, signed_of, default_spec, is_string=is_string, strength_of=strength_of)

    call.attributes[RUNTIME_FORMAT_ATTR] = (indexes, canonical)  # type: ignore[assignment]  # (read back by the evaluator)
    return True


_SPEC_RE = re.compile(r"%[\x1d]?[0-9.+-]*([A-Za-z%])")


def _consumed_count(fmt: str) -> int:
    """How many arguments a format string's specifiers consume."""
    return sum(1 for m in _SPEC_RE.finditer(fmt) if m.group(1).lower() in CONSUMING)


def _signed_names(scope: Module | FunctionDecl | TaskDecl) -> set[str]:
    names: set[str] = set()
    if isinstance(scope, (FunctionDecl, TaskDecl)):
        # Ports, plus every variable declared anywhere inside (function
        # locals, and a task's block-level declarations).
        all_decls: list[Port | Net | Variable | Parameter] = list(scope.ports)
        all_decls += [n for n in iter_nodes(scope, set()) if isinstance(n, Variable)]
    else:
        all_decls = [*scope.ports, *scope.nets, *scope.variables, *scope.parameters]
    for decl in all_decls:
        # `Variable.signed` already defaults by kind (`integer` signed,
        # `int unsigned` not).
        if getattr(decl, "signed", False):
            names.add(decl.name)
    if not isinstance(scope, (FunctionDecl, TaskDecl)):
        from .elaborate import signed_enum_members  # noqa: PLC0415

        names |= signed_enum_members(scope)
    for td in getattr(scope, "typedefs", None) or ():
        # (a cast to the type takes its signedness: `semantics.expr_signed`)
        signed = typedef_signed(td)
        if signed is not None:
            names.add(f"$type_{'signed' if signed else 'unsigned'}:{td.name}")
    return names


def _canonical(
    args: list[Expression],
    signed_of,
    default_spec: str = "d",
    *,
    is_string=None,
    strength_of=None,
    first_only: bool = False,
) -> tuple[StringLiteral, list[Expression]]:
    """*is_string*: whether an argument is a string expression (sim/strings.py):
    a `%s` of one gets the `STRING_FLAG`, and one not consumed by a format
    prints as a `%s` (Icarus: `$display(s)` prints the string). *strength_of*:
    a ``%v`` argument's strength bytes, or None (`_strength_bytes`).
    *first_only*: only the first argument is a format, the rest data, and
    what it doesn't consume is dropped (``$sformatf``)."""
    string_of = is_string or (lambda _e: False)
    out: list[str] = []
    data: list[Expression] = []
    i = 0
    while i < len(args) and not (first_only and i):
        arg = args[i]
        i += 1
        if not isinstance(arg, StringLiteral):
            if _is_real_marker(arg):
                if default_spec == "d":
                    data.append(arg.arguments[0])  # type: ignore[attr-defined]
                    out.append(f"%{REAL_ALT_FLAG}g")
                else:  # ($displayh of a real: its rounded value, unpadded)
                    data.append(_rounded(arg))
                    out.append(f"%0{default_spec}")
                continue
            data.append(arg)
            if string_of(arg):
                out.append(f"%{STRING_FLAG}s")
                continue
            flag = SIGNED_FLAG if default_spec == "d" and _signed(arg, signed_of) else ""
            out.append(f"%{flag}{default_spec}")
            continue
        fmt = arg.value
        j = 0
        while j < len(fmt):
            ch = fmt[j]
            if ch != "%":
                out.append(ch)
                j += 1
                continue
            k = j + 1
            if k < len(fmt) and fmt[k] == SIGNED_FLAG:
                k += 1
            while k < len(fmt) and (fmt[k].isdigit() or fmt[k] in ".-+"):  # flags, width[.precision]
                k += 1
            if k >= len(fmt):
                # (Icarus: a `%` at the end prints itself)
                out.append(fmt[j:].replace("%", "%%"))
                break
            spec = fmt[k].lower()
            piece = fmt[j : k + 1]
            j = k + 1
            if (spec not in CONSUMING and spec not in "%m") or (spec in CONSUMING and i >= len(args)):
                # An unknown specifier (`%y`, `%l`), or one with no argument
                # left: Icarus prints it in angle brackets (`<%d>`) and
                # consumes nothing.
                out.append(f"<{piece.replace(SIGNED_FLAG, '').replace('%', '%%')}>")
                continue
            if spec in CONSUMING and i < len(args) and _is_real_marker(args[i]):
                consumed = args[i]
                i += 1
                body = piece[1:].replace(SIGNED_FLAG, "")
                if spec in "efg":
                    data.append(consumed.arguments[0])  # type: ignore[attr-defined]
                    piece = f"%{REAL_FLAG}{body}"
                else:
                    # An integer specifier prints the rounded value, unpadded
                    # unless a width is given (Icarus: `%d` of 3.25 is `3`).
                    flag = SIGNED_FLAG if spec == "d" else ""
                    sized = any(ch.isdigit() for ch in body[:-1]) or spec not in "dhxob"
                    piece = f"%{flag}{body}" if sized else f"%{flag}0{body}"
                    if spec == "d":  # (an infinity or NaN prints `inf`, `-inf`, `nan`, as in Icarus)
                        data.append(_decimal_text(consumed.arguments[0], piece, body[:-1] if sized else "0"))  # type: ignore[attr-defined]
                        piece = f"%{STRING_FLAG}s"
                    else:
                        data.append(_rounded(consumed))
            elif spec in CONSUMING and i < len(args):
                consumed = args[i]
                i += 1
                if spec in "uz":
                    consumed = _string_words(consumed)
                strengths = strength_of(consumed) if spec == "v" and strength_of is not None else None
                if strengths is not None:
                    consumed = strengths
                    piece = piece if SIGNED_FLAG in piece else f"%{SIGNED_FLAG}{piece[1:]}"
                data.append(consumed)
                if spec in "defg" and SIGNED_FLAG not in piece and _signed(consumed, signed_of):
                    piece = f"%{SIGNED_FLAG}{piece[1:]}"
                elif spec == "s" and STRING_FLAG not in piece and string_of(consumed):
                    piece = f"%{STRING_FLAG}{piece[1:]}"
            out.append(piece)
    return StringLiteral(value="".join(out)), data


def _string_words(expr: Expression) -> Expression:
    """A ``%u``/``%z`` argument: a string literal (or a concatenation of
    only string literals) as Icarus writes it, its characters in order (a
    vector's 32-bit words are each written little-endian): the literal with
    each word's bytes reversed."""
    from veriforge.model.expressions import Concatenation, Literal  # noqa: PLC0415

    if isinstance(expr, StringLiteral):
        text = expr.value
    elif isinstance(expr, Concatenation) and expr.parts and all(isinstance(p, StringLiteral) for p in expr.parts):
        text = "".join(p.value for p in expr.parts)  # type: ignore[attr-defined]
    else:
        return expr
    data = text.encode("latin-1", "replace")
    words = max((len(data) + 3) // 4, 1)
    data = data.ljust(4 * words, b"\0")
    value = sum(int.from_bytes(data[4 * k : 4 * k + 4], "little") << (32 * k) for k in range(words))
    return Literal(value, width=32 * words, original_text=f"{32 * words}'h{value:x}")


def _is_real_marker(expr: Expression) -> bool:
    return isinstance(expr, FunctionCall) and expr.name == _REAL_MARKER and len(expr.arguments) == 1


def _rounded(marker: Expression) -> Expression:
    """A marked real argument, rounded to a 64-bit signed integer."""
    from .reals import _as_signed_int  # noqa: PLC0415

    return _as_signed_int(marker.arguments[0])  # type: ignore[attr-defined]


def _decimal_text(real: Expression, piece: str, pad: str) -> Expression:
    """``%d`` of the double *real*: its rounded value in *piece*, or for an
    infinity or NaN its name, padded to *pad*; a negative value that rounds
    to zero prints ``-0`` (Icarus, br1029a: `%0d` of -0.4)."""
    import copy  # noqa: PLC0415

    from veriforge.model.expressions import BinaryOp, TernaryOp  # noqa: PLC0415

    from .reals import _EXPONENT, _lit64  # noqa: PLC0415

    def bits(mask: int) -> Expression:
        return BinaryOp("&", copy.deepcopy(real), _lit64(mask))

    finite = BinaryOp("!=", bits(_EXPONENT), _lit64(_EXPONENT))
    nan = BinaryOp("!=", bits((1 << 52) - 1), _lit64(0))
    negative = BinaryOp("!=", bits(1 << 63), _lit64(0))
    name = TernaryOp(nan, StringLiteral("nan"), TernaryOp(negative, StringLiteral("-inf"), StringLiteral("inf")))
    small = BinaryOp("<", bits((1 << 63) - 1), _lit64(0x3FE0000000000000))  # (|x| < 0.5)
    return TernaryOp(
        finite,
        TernaryOp(
            BinaryOp("&&", copy.deepcopy(negative), small),
            FunctionCall("$sformatf", [StringLiteral(f"%{pad}s"), StringLiteral("-0")]),
            FunctionCall("$sformatf", [StringLiteral(piece), _rounded(FunctionCall(_REAL_MARKER, [real]))]),
        ),
        FunctionCall("$sformatf", [StringLiteral(f"%{pad}s"), name]),
    )


def _signed(expr: Expression, signed_of) -> bool:
    """*signed_of*: (signal signedness, function return signedness, signed
    memory names)."""
    try:
        return expr_signed(expr, *signed_of)
    except Exception:  # noqa: BLE001 -- unusual expression: treat as unsigned
        return False


def lower_empty_arguments(module) -> None:
    """An empty argument of a display task (``$display(t,, "x")``) prints a
    single space (IEEE 1800-2017 21.2.1.1): it becomes ``" "``, in place.
    (The parser used to drop it, so the space was lost on every engine.)"""
    for node in iter_nodes(module, set()):
        if isinstance(node, SystemTaskCall) and any(isinstance(a, EmptyArgument) for a in node.arguments):
            node.arguments = [
                StringLiteral(" ", loc=a.loc) if isinstance(a, EmptyArgument) else a for a in node.arguments
            ]
