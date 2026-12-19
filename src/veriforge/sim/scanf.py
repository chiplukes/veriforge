"""``$sscanf`` / ``$fscanf`` input conversion (IEEE 1800-2017 21.3.4.3), and
``$value$plusargs`` values (`plusarg_item`).

`scan(text, fmt)` reads *text* the way C's ``sscanf`` does, with Verilog's
conversions: ``%d`` (optional sign), ``%h``/``%x``, ``%o`` and ``%b`` (whose
digits may be ``x``/``z``/``?``, giving unknown bits), ``%c`` (one character,
no whitespace skipped), ``%s`` (a run of non-whitespace), ``%e``/``%f``/``%g``
(a real) and ``%t`` (as ``%d``). ``%*`` suppresses an assignment, a field
width limits a conversion, whitespace in the format matches any amount
(including none), and any other character must match itself. ``%%`` is a
literal ``%``.

Engines without code for these functions run the calling process on the
reference executor (vm: `compiler.NeedsReference`; compiled:
`_ProcessCompilerMixin._has_reference_tasks`).
"""

from __future__ import annotations

from typing import NamedTuple

_RADIX_DIGITS = {"h": "0123456789abcdef", "x": "0123456789abcdef", "o": "01234567", "b": "01"}
_RADIX_BITS = {"h": 4, "x": 4, "o": 3, "b": 1}
_UNKNOWN = "xz?"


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


def _real_prefix(text: str, i: int, limit: int) -> int:
    """The end of the longest float literal at *text[i:]* (at most *limit* chars)."""
    end = min(len(text), i + limit)
    best = i
    for j in range(i + 1, end + 1):
        try:
            float(text[i:j])
        except ValueError:
            continue
        best = j
    return best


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
        j = _real_prefix(text, 0, len(text))
        return Item("real", float(text[:j]) if j else 0.0)
    if conv == "s":
        return Item("str", text)
    return None


# cm:6b2d94
def scan(text: str, fmt: str) -> ScanResult:  # noqa: PLR0912, PLR0915
    """Scan *text* by *fmt* (see the module docstring)."""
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
        if k >= len(fmt):
            break
        conv = fmt[k].lower()
        k += 1
        limit = int(digits) if digits else len(text) + 1
        if conv != "c":
            while i < n and text[i].isspace():
                i += 1
        if i >= n:
            return ScanResult(items, count if count or n else -1, i)
        item: Item | None = None
        if conv == "c":
            item = Item("int", ord(text[i]) & 0xFF, 0, 8)
            i += 1
        elif conv == "s":
            j = i
            while j < n and j - i < limit and not text[j].isspace():
                j += 1
            item = Item("str", text[i:j])
            i = j
        elif conv in ("d", "t", "u"):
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
        elif conv in ("e", "f", "g"):
            j = _real_prefix(text, i, limit)
            if j == i:
                break
            item = Item("real", float(text[i:j]))
            i = j
        else:
            break  # (an unsupported conversion ends the scan)
        if not suppress:
            items.append(item)
            count += 1
    return ScanResult(items, count, i)
