"""``$sscanf`` / ``$fscanf`` input conversion (IEEE 1800-2017 21.3.4.3), and
``$value$plusargs`` values (`plusarg_item`).

`scan(text, fmt)` reads *text* the way C's ``sscanf`` does, with Verilog's
conversions: ``%d`` (optional sign), ``%h``/``%x``, ``%o`` and ``%b`` (whose
digits may be ``x``/``z``/``?``, giving unknown bits), ``%c`` (one character,
no whitespace skipped), ``%s`` (a run of non-whitespace), ``%e``/``%f``/``%g``
(a real: ``[sign] digits [. digits] [e [sign] digits]``, as Icarus reads
it -- no ``inf``/``nan``, and an exponent without digits fails the
conversion), ``%t`` (a real in ``$timeformat`` units, rounded to its
precision and scaled to the module's time unit: `time_spec`), ``%u``/``%z``
(raw binary, as ``%u``/``%z`` write it: 32-bit little-endian words from the
least significant, ``%z`` each word's aval then bval; the field width, else
the target's width, else 32, in bits) and ``%m`` (the scope name,
`scope_spec`; it reads nothing). ``%*`` suppresses an assignment, a field
width limits a conversion, whitespace in the format matches any amount
(including none), and any other character must match itself. ``%%`` is a
literal ``%``.

``%t`` and ``%m`` need what only elaboration knows; it writes them as
``%<w>\x1c<arg>\x1c<conv>`` (`time_spec`, `scope_spec`). A bare ``%t`` is
rounded to an integer and not scaled (no timescale).

Engines without code for these functions run the calling process on the
reference executor (vm: `compiler.NeedsReference`; compiled:
`_ProcessCompilerMixin._has_reference_tasks`).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Sequence

    from veriforge.model.expressions import Expression

_RADIX_DIGITS = {"h": "0123456789abcdef", "x": "0123456789abcdef", "o": "01234567", "b": "01"}
_RADIX_BITS = {"h": 4, "x": 4, "o": 3, "b": 1}
_UNKNOWN = "xz?"
ARG = "\x1c"  # (brackets a conversion's elaboration-time argument: `time_spec`, `scope_spec`)


def time_spec(width: str, precision: int, shift: int) -> str:
    """``%<width>t`` of a module whose ``$timeformat`` has *precision* digits
    and whose units are ``10**shift`` of the module's time unit."""
    return f"%{width}{ARG}{precision},{shift}{ARG}t"


def scope_spec(scope: str) -> str:
    """``%m`` in *scope* (a hierarchical name)."""
    return f"%{ARG}{scope}{ARG}m"


def _round_half_away(x: float) -> float:
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


def scaled_time(value: float, arg: str) -> float:
    """A ``%t`` value as Icarus scales it: rounded to the format's precision
    (half away from zero), then into the module's time unit."""
    precision, shift = (int(p) for p in arg.split(",")) if arg else (0, 0)
    scale = 10.0**precision
    return _round_half_away(value * scale) / scale * 10.0**shift


REAL_TARGETS = "__vf_real_targets"
"""The ``original_text`` of the `Literal` `lower_reals` appends to a
``$sscanf``/``$fscanf`` with a real target: its bit *k* marks target *k*."""


def scan_targets(args: Sequence[Expression]) -> tuple[list[Expression], int]:
    """A scan call's target arguments without `REAL_TARGETS`, and its bits."""
    from veriforge.model.expressions import Literal  # noqa: PLC0415

    if args and isinstance(args[-1], Literal) and args[-1].original_text == REAL_TARGETS:
        return list(args[:-1]), int(args[-1].value)
    return list(args), 0


class Item(NamedTuple):
    """One assigned conversion: *kind* is ``"int"`` (val, mask, width), ``"str"``
    (val is the text) or ``"real"`` (val is the float)."""

    kind: str
    val: int | str | float
    mask: int = 0
    width: int = 0


class ScanResult(NamedTuple):
    items: list[Item]
    value: int  # (conversions assigned; -1 for empty input, as in Icarus: not for whitespace before the end)
    end: int = 0  # (where in the text the scan stopped, for `$fscanf`)
    warning: str = ""  # (Icarus's: a `%u`/`%z` the input ran out in)


def _real_prefix(text: str, i: int, limit: int) -> int | None:
    """The end of the real at *text[i:]* (at most *limit* chars), as Icarus
    reads one: ``[sign] digits [. digits] [e [sign] digits]`` with a digit
    in the mantissa; *i* when there is none, None when its exponent has no
    digits (the conversion fails)."""
    end = min(len(text), i + limit)
    j = i
    if j < end and text[j] in "+-":
        j += 1
    digits = j
    while j < end and text[j].isdigit():
        j += 1
    seen = j > digits
    if j < end and text[j] == ".":
        j += 1
        fraction = j
        while j < end and text[j].isdigit():
            j += 1
        seen = seen or j > fraction
    if not seen:
        return i
    if j < end and text[j] in "eE":
        j += 1
        if j < end and text[j] in "+-":
            j += 1
        exponent = j
        while j < end and text[j].isdigit():
            j += 1
        if j == exponent:
            return None
    return j


def _strtod_prefix(text: str) -> int:
    """The end of the longest float literal at the start of *text* (C's
    ``strtod``: ``$value$plusargs``)."""
    best = 0
    for j in range(1, len(text) + 1):
        try:
            float(text[:j])
        except ValueError:
            continue
        best = j
    return best


def _binary(text: str, i: int, bits: int, four_state: bool) -> tuple[int, int, int]:  # noqa: FBT001
    """A ``%u``/``%z`` value of *bits* bits at *text[i:]*: (val, mask, bytes
    needed)."""
    words = (bits + 31) // 32
    need = words * (8 if four_state else 4)
    data = text[i : i + need].encode("latin-1", "replace")
    if len(data) < need:
        return 0, 0, need
    val = mask = 0
    step = 8 if four_state else 4
    for k in range(words):
        aval = int.from_bytes(data[k * step : k * step + 4], "little")
        bval = int.from_bytes(data[k * step + 4 : k * step + 8], "little") if four_state else 0
        val |= (aval ^ bval) << (32 * k)  # (x: aval 1, bval 1 -> val 0; z: aval 0, bval 1 -> val 1)
        mask |= bval << (32 * k)
    full = (1 << bits) - 1
    return val & full, mask & full, need


def plusarg_item(text: str, conv: str) -> Item | None:
    """A ``$value$plusargs`` value *text* (after its prefix) by the conversion
    letter *conv*, as Icarus reads it: the whole text, ``_`` separators
    skipped. ``%b``/``%o``/``%h``/``%x``: digits (``x``/``?`` x, ``z`` z),
    a leading ``-`` negating them; ``%d``: a signed decimal, or ``x``/``z``
    alone (every bit unknown); anything else in either is every bit x.
    ``%e``/``%f``/``%g``: the longest real at its start, 0.0 if none.
    ``%s``: the text. None for another conversion."""
    conv = conv.lower()
    unknown = Item("int", 0, 1, 1)  # (a lone x bit leads: it fills the target)
    body = text[1:] if text[:1] in "+-" else text
    negative = text[:1] == "-"
    if conv in _RADIX_DIGITS:
        alphabet, bits = _RADIX_DIGITS[conv], _RADIX_BITS[conv]
        val = mask = 0
        digits = body.replace("_", "").lower()
        if not digits or any(c not in alphabet and c not in _UNKNOWN for c in digits):
            return unknown
        for c in digits:
            if c in alphabet:
                val, mask = (val << bits) | alphabet.index(c), mask << bits
            else:  # (z: val 1 under the mask; ? is x, as in Icarus)
                full = (1 << bits) - 1
                val, mask = (val << bits) | (full if c == "z" else 0), (mask << bits) | full
        if negative:
            return unknown if mask else Item("int", -val, 0, len(digits) * bits + 1)
        return Item("int", val, mask, max(1, len(digits) * bits))
    if conv in ("d", "t", "u"):
        digits = body.replace("_", "").lower()
        if digits in ("x", "z", "?"):
            return Item("int", 1, 1, 1) if digits == "z" else unknown
        if not digits.isdigit():
            return unknown
        return Item("int", -int(digits) if negative else int(digits), 0, 32)
    if conv in ("e", "f", "g"):
        j = _strtod_prefix(text)
        return Item("real", float(text[:j]) if j else 0.0)
    if conv == "s":
        return Item("str", text)
    return None


# cm:6b2d94
def scan(text: str, fmt: str, widths: Sequence[int] = ()) -> ScanResult:  # noqa: C901, PLR0911, PLR0912, PLR0915
    """Scan *text* by *fmt* (see the module docstring); *widths*: the
    widths of the assigned targets, in order (``%u``/``%z`` read a
    target's width)."""
    items: list[Item] = []
    count = 0
    i = 0
    k = 0
    n = len(text)
    while k < len(fmt):
        f = fmt[k]
        if f.isspace():
            while i < n and text[i].isspace():
                i += 1
            k += 1
            continue
        if f != "%":
            if i >= n:
                return ScanResult(items, count if count or n else -1, i)
            if text[i] != f:
                break
            i += 1
            k += 1
            continue
        k += 1
        if k < len(fmt) and fmt[k] == "%":
            while i < n and text[i].isspace():
                i += 1
            if i >= n or text[i] != "%":
                break
            i += 1
            k += 1
            continue
        suppress = k < len(fmt) and fmt[k] == "*"
        if suppress:
            k += 1
        digits = ""
        while k < len(fmt) and fmt[k].isdigit():
            digits += fmt[k]
            k += 1
        arg = ""
        if k < len(fmt) and fmt[k] == ARG:
            close = fmt.find(ARG, k + 1)
            if close < 0:
                break
            arg, k = fmt[k + 1 : close], close + 1
        if k >= len(fmt):
            break
        conv = fmt[k].lower()
        k += 1
        limit = int(digits) if digits else len(text) + 1
        item: Item | None = None
        if conv == "m":  # (reads nothing)
            if not suppress:
                items.append(Item("str", arg))
                count += 1
            continue
        if conv in "uz":
            target = widths[count] if not suppress and count < len(widths) else 32
            bits = int(digits) if digits else target
            if bits <= 0:
                break
            if i >= n:
                return ScanResult(items, count if count or n else -1, i)
            val, mask, need = _binary(text, i, bits, conv == "z")
            if n - i < need:
                warning = f"only found {n - i} of {need} bytes needed by %{conv} format code."
                return ScanResult(items, count or -1, n, warning)
            i += need
            if not suppress:
                items.append(Item("int", val, mask, max(bits, target)))
                count += 1
            continue
        if conv != "c":
            while i < n and text[i].isspace():
                i += 1
        if i >= n:
            return ScanResult(items, count if count or n else -1, i)
        if conv == "c":
            item = Item("int", ord(text[i]) & 0xFF, 0, 8)
            i += 1
        elif conv == "s":
            j = i
            while j < n and j - i < limit and not text[j].isspace():
                j += 1
            item = Item("str", text[i:j])
            i = j
        elif conv == "d":
            j = i
            if j < n and text[j] in "+-" and limit > 1:
                j += 1
            start = j
            if j < n and text[j].lower() in _UNKNOWN:
                full = (1 << 32) - 1
                item = Item("int", full if text[j].lower() == "z" else 0, full, 32)
                j += 1
            else:
                while j < n and j - i < limit and (text[j].isdigit() or (text[j] == "_" and j > start)):
                    j += 1
                if j == start:
                    break
                value = int(text[start:j].replace("_", ""))
                if text[i] == "-":
                    value = -value
                item = Item("int", value, 0, 32)
            i = j
        elif conv in _RADIX_DIGITS:
            alphabet, bits = _RADIX_DIGITS[conv], _RADIX_BITS[conv]
            j = i
            val = mask = 0
            while j < n and j - i < limit:
                c = text[j].lower()
                if c in alphabet:
                    val, mask = (val << bits) | alphabet.index(c), mask << bits
                elif c in _UNKNOWN:  # (z: val 1 under the mask; ? is x, as in Icarus)
                    full = (1 << bits) - 1
                    val, mask = (val << bits) | (full if c == "z" else 0), (mask << bits) | full
                elif c != "_" or j == i:
                    break
                j += 1
            if j == i:
                break
            width = max(1, (j - i - text[i:j].count("_")) * bits)
            item = Item("int", val, mask, width)
            i = j
        elif conv in ("e", "f", "g", "t"):
            end = _real_prefix(text, i, limit)
            if end is None or end == i:
                break
            real = float(text[i:end])
            item = Item("real", scaled_time(real, arg) if conv == "t" else real)
            i = end
        else:
            break  # (an unsupported conversion ends the scan)
        if not suppress:
            items.append(item)
            count += 1
    return ScanResult(items, count, i)
