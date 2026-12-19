"""4-state (0, 1, x, z) bit-vector value type for Verilog simulation.

Each bit is encoded as a pair of bits across two integers (val, mask):
    bit state    val bit    mask bit
    ─────────    ───────    ────────
        0           0          0
        1           1          0
        x           0          1
        z           1          1

When mask == 0 (the common case — pure 0/1 signals), val is just a plain
Python int and arithmetic maps directly to integer operations.

z survives only data movement (IEEE 1364-2005 5.1: an operator's x/z operand
gives x): ``Value(val, mask=m)`` clears val under the mask, so every
operator's result is x there, while `Value.raw` and the selects,
concatenation, replication, shifts, resize/sign-extension and bit/range
writes keep z bits. Code that wants the x/z-as-0 view reads `known`, not
`val`. (Until 2026-12-18 z was stored as x.)

Uses __slots__ throughout for Cython compatibility and memory efficiency.
"""

from __future__ import annotations

import re

from veriforge.semantics import unsized_based_width

# Width mask helper — produces an int with `width` 1-bits.
_WIDTH_CACHE: dict[int, int] = {}

# Cached Value.x() singletons for common widths (up to 64 bits).
# Since Values are never mutated in-place this is safe.
_X_CACHE: dict[int, "Value"] = {}


def _mask_for_width(width: int) -> int:
    """Return (1 << width) - 1, cached."""
    m = _WIDTH_CACHE.get(width)
    if m is None:
        m = (1 << width) - 1
        _WIDTH_CACHE[width] = m
    return m


def signed_literal_width(n: int) -> int:
    """Minimum bit width (>= 32) that keeps `n`'s own sign bit correct.

    An unsized decimal literal is SIGNED per IEEE 1800-2017 SS5.7.1 --
    callers widen it into a wider context via `Value.sign_extend()`,
    trusting bit `width-1` to be a genuine sign bit. `n.bit_length()`
    alone doesn't guarantee that: for a non-negative `n` whose
    `bit_length()` already fills its own natural width (any `n` in
    `[2**31, 2**32)`, or more generally whenever `n`'s own top bit occupies
    the last bit of that width), using exactly that many bits leaves NO
    zero guard bit above it, so a later `sign_extend()` reads that "this
    magnitude needs every bit" 1 as a sign bit and fills the extension
    with 1s instead of 0s -- silently corrupting an otherwise-correct
    positive value into a huge negative-looking one. Confirmed exactly via
    a real ROM-initializer report: `n=3000000021` (bit_length 32) sign-
    extended to 38 bits with the old `max(32, n.bit_length())` formula
    gave `273582939669`, not `3000000021`.

    This is the standard "signed bit-length" formula: `n.bit_length() + 1`
    for `n > 0` (e.g. 3000000021 needs 33, not 32, to keep bit 32 at 0),
    `(-n - 1).bit_length() + 1` for `n < 0` (e.g. -8 needs 4: `0b1000`), or
    1 for `n == 0` -- `max(32, ...)` keeps the usual >=32-bit default for
    anything smaller.
    """
    if n > 0:
        return max(32, n.bit_length() + 1)
    if n < 0:
        return max(32, (-n - 1).bit_length() + 1)
    return 32


def _verilog_pow(base: int, exp: int, width: int | None = None) -> int | None:
    """IEEE 1364-2005 Table 5-6 -- integer power-operator special-value rules.

    *base*/*exp* are plain Python ints, already sign-interpreted by the
    caller when a signed computation is wanted (so either may be negative);
    for an unsigned computation both are always >= 0, in which case only
    the `exp == 0`/`exp > 0` branches below are ever reachable (Python's
    native `**` already handles that case correctly, including 0**0 == 1).

    Returns ``None`` for the table's single genuinely-undefined cell
    (`base == 0` and `exp < 0`, IEEE: "the result value is 'bx"); the
    caller maps that to an all-x `Value`. Otherwise returns the exact
    mathematical result (which the caller then masks down to the target
    width via `Value`'s constructor -- arbitrary-precision here, no risk
    of a lost carry/sign bit before that final truncation).

    Table 5-6 (as verified directly against the IEEE 1364-2005 primary
    text and cross-checked against Icarus -- the markdown conversion of
    the source PDF had transposed the table's row/column axis labels,
    so this was NOT taken at face value from that conversion alone):
    rows = exponent sign (positive / zero / negative), columns = base
    magnitude (<-1 / -1 / 0 / 1 / >1). Only the `exp < 0` row has
    non-obvious cells (a positive exponent, or exponent == 0, is always
    just direct computation or the anything**0==1 rule respectively,
    which Python's native `**` already gets right for any base):
      - base == 0: 'bx (None)
      - base == 1: 1
      - base == -1: -1 if exp is odd, else 1 (exp's own parity, despite
        exp itself being negative -- Python's `%` already returns the
        mathematically-correct parity for a negative left operand)
      - |base| > 1: 0 (the true rational result's magnitude is < 1;
        Verilog's integer power operator truncates toward zero, mirroring
        the already-documented `2 ** -1 == 0` example from Table 5-8)
    """
    if exp == 0:
        return 1
    if exp > 0:
        if width is not None:
            # Only the low *width* bits survive, so reduce as we go: a huge
            # exponent (`a ** 35'sd8589934592`) used to build a gigantic int
            # and hang. (Python's three-argument pow is non-negative mod
            # 2**width, i.e. the same two's-complement bits.)
            return pow(base, exp, 1 << width)
        return base**exp
    if base == 0:
        return None
    if base == 1:
        return 1
    if base == -1:
        return -1 if exp % 2 else 1
    return 0


MAX_SELECT_BITS = 1 << 28
"""The widest range select a Value allows (256M bits)."""


class Value:  # cm:c8a1e6
    """4-state bit-vector value for Verilog simulation.

    Attributes:
        val:   Integer holding the 0/1 bit values (1 under the mask: z).
        mask:  Integer where set bits indicate x or z.
        width: Bit width of the value.
    """

    __slots__ = ("mask", "type_info", "val", "width")

    def __init__(self, val: int = 0, *, width: int = 1, mask: int = 0, type_info: object | None = None) -> None:
        # Inline _mask_for_width to avoid function-call overhead on the
        # hottest path in the entire simulator (~500K calls per 10K cycles).
        wc = _WIDTH_CACHE
        wmask = wc.get(width)
        if wmask is None:
            wmask = (1 << width) - 1
            wc[width] = wmask
        self.val = val & wmask & ~mask
        self.mask = mask & wmask
        self.width = width
        self.type_info = type_info

    # ── Construction helpers ───────────────────────────────────────────

    @classmethod
    def raw(cls, val: int, width: int, mask: int, type_info: object | None = None) -> Value:
        """A value whose val bits under *mask* are kept: those bits are z
        (the constructor clears them, making them x)."""
        v = cls.__new__(cls)
        wmask = _mask_for_width(width)
        v.mask = mask & wmask
        v.val = val & wmask
        v.width = width
        v.type_info = type_info
        return v

    @classmethod
    def from_int(cls, n: int, width: int = 32) -> Value:
        """Create a fully-defined value from a Python int."""
        return cls(n, width=width)

    @classmethod
    def x(cls, width: int = 1) -> Value:
        """Create an all-x value of given width (cached for common widths)."""
        cached = _X_CACHE.get(width)
        if cached is not None:
            return cached
        v = cls(0, width=width, mask=_mask_for_width(width))
        if width <= 64:
            _X_CACHE[width] = v
        return v

    @classmethod
    def z(cls, width: int = 1) -> Value:
        """Create an all-z value of given width."""
        m = _mask_for_width(width)
        return cls.raw(m, width, m)

    @classmethod
    def from_verilog(cls, text: str) -> Value:
        """Parse a Verilog literal string like "8'hFF", "4'b10xz", "32'd100".

        Supports:
            <width>'<base><digits>
            Plain decimal integers
        """
        text = text.strip().replace("_", "")

        # Plain integer
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            n = int(text)
            # See `signed_literal_width`'s own docstring: found via a real
            # ROM-initializer report (`mem[i] <= <plain decimal>` inside an
            # `initial` block's `for` loop, memory element width > 32) that
            # matched Icarus at every address up to where the stored value
            # first crossed 2**31, then diverged for every subsequent
            # address whose value also had bit 31 set.
            return cls(n, width=signed_literal_width(n))

        # Verilog-style: <width>'[s]<base><digits>
        m = re.match(r"(\d+)?'([sS])?([bBoOdDhH])([0-9a-fA-FxXzZ?_]+)$", text)
        if not m:
            raise ValueError(f"Cannot parse Verilog literal: {text!r}")

        width_str, _, base_ch, digits = m.groups()
        # (an unsized one keeps every digit, as Icarus: `'d17179869184` was cut to 0)
        width = int(width_str) if width_str else unsized_based_width(base_ch, digits)
        base_ch = base_ch.lower()

        if base_ch == "b":
            return cls._xz_extend(cls._parse_binary(digits, width), digits, 1)
        elif base_ch == "o":
            return cls._xz_extend(cls._parse_octal(digits, width), digits, 3)
        elif base_ch == "h":
            return cls._xz_extend(cls._parse_hex(digits, width), digits, 4)
        elif base_ch == "d":
            # (a decimal x/z digit is the whole value: `'dz`, `8'dx`)
            if any(c in digits.lower() for c in "z?"):
                return cls.z(width)
            if "x" in digits.lower():
                return cls.x(width)
            return cls(int(digits), width=width)
        else:
            raise ValueError(f"Unknown base: {base_ch!r}")

    @staticmethod
    def is_unsized_xz_literal(text: str | None) -> bool:
        """True for an unsized based literal whose leftmost digit is x/z/?
        (``'bx``, ``'hz0``). IEEE 1364-2005 3.5.1: such a literal x/z-extends
        to the full width of its expression context, past its nominal 32
        bits -- e.g. ``out64 = 'bx;`` is 64 x bits, not 32 zeros then 32 x.
        Callers that know the context width apply that extension. Also SV's
        ``'x``/``'z`` (IEEE 1800-2017 5.7.1: every bit; a 70-bit ``reg r =
        'z;`` had only its low 32 bits x)."""
        if not text:
            return False
        m = re.match(r"\s*'(?:[sS]?[bBoOdDhH]\s*)?([xXzZ?])", text)
        return m is not None

    def xz_fill_to(self, width: int) -> Value:
        """This value widened to *width* with every new high bit a copy of
        its top bit's x or z."""
        if width <= self.width:
            return self
        fill = ((1 << width) - 1) ^ ((1 << self.width) - 1)
        zfill = fill if (self.val >> (self.width - 1)) & 1 else 0
        return Value.raw(self.val | zfill, width, self.mask | fill)

    @classmethod
    def _xz_extend(cls, value: Value, digits: str, bits_per_digit: int) -> Value:
        """IEEE 1364-2005 3.5.1: when the leftmost digit is x/z/?, the value
        is x/z-extended (not zero-extended) up to the literal's width, so
        ``8'bx`` is all x and ``8'bx1`` is ``xxxxxxx1``. Without this only
        the digit's own bits were x (``8'bx`` read as ``0000000x``)."""
        n_bits = len(digits) * bits_per_digit
        if digits[:1].lower() not in ("x", "z", "?") or value.width <= n_bits:
            return value
        fill = ((1 << value.width) - 1) ^ ((1 << n_bits) - 1)
        zfill = fill if digits[:1] in "zZ?" else 0
        return cls.raw(value.val | zfill, value.width, value.mask | fill)

    @classmethod
    def _parse_binary(cls, digits: str, width: int) -> Value:
        val = 0
        mask = 0
        for ch in digits.lower():
            val <<= 1
            mask <<= 1
            if ch == "1":
                val |= 1
            elif ch == "x":
                mask |= 1
            elif ch in ("z", "?"):
                mask |= 1
                val |= 1
            # '0' is default
        return cls.raw(val, width, mask)

    @classmethod
    def _parse_hex(cls, digits: str, width: int) -> Value:
        val = 0
        mask = 0
        for ch in digits.lower():
            val <<= 4
            mask <<= 4
            if ch == "x":
                mask |= 0xF
            elif ch in ("z", "?"):
                mask |= 0xF
                val |= 0xF
            else:
                val |= int(ch, 16)
        return cls.raw(val, width, mask)

    @classmethod
    def _parse_octal(cls, digits: str, width: int) -> Value:
        val = 0
        mask = 0
        for ch in digits.lower():
            val <<= 3
            mask <<= 3
            if ch == "x":
                mask |= 0x7
            elif ch in ("z", "?"):
                mask |= 0x7
                val |= 0x7
            else:
                val |= int(ch, 8)
        return cls.raw(val, width, mask)

    # ── Properties ─────────────────────────────────────────────────────

    @property
    def is_defined(self) -> bool:
        """True if no bits are x or z."""
        return self.mask == 0

    @property
    def is_x(self) -> bool:
        """True if any bits are x/z."""
        return self.mask != 0

    @property
    def known(self) -> int:
        """The 0/1 bits, x and z read as 0."""
        return self.val & ~self.mask

    @property
    def zbits(self) -> int:
        """The bits that are z."""
        return self.val & self.mask

    @property
    def xbits(self) -> int:
        """The bits that are x."""
        return self.mask & ~self.val

    def z_to_x(self) -> Value:
        """This value with every z bit x (what an operator reads)."""
        return (
            Value(self.val, width=self.width, mask=self.mask, type_info=self.type_info)
            if self.val & self.mask
            else self
        )

    # ── Conversion ─────────────────────────────────────────────────────

    def __int__(self) -> int:
        """Convert to Python int. Raises if any bits are x/z."""
        if self.mask:
            raise ValueError(f"Cannot convert value with x/z bits to int (mask=0x{self.mask:x})")
        return self.val

    def __bool__(self) -> bool:
        """True if any bit is 1 (and no x/z bits)."""
        if self.mask:
            raise ValueError("Cannot convert value with x/z bits to bool")
        return self.val != 0

    def __repr__(self) -> str:
        if self.mask == 0:
            return f"Value({self.val}, width={self.width})"
        return f"Value(val=0x{self.val:x}, mask=0x{self.mask:x}, width={self.width})"

    def __str__(self) -> str:
        """Display as Verilog-style binary with x/z."""
        chars = []
        for i in range(self.width - 1, -1, -1):
            if (self.mask >> i) & 1:
                chars.append("z" if (self.val >> i) & 1 else "x")
            elif (self.val >> i) & 1:
                chars.append("1")
            else:
                chars.append("0")
        return f"{self.width}'b{''.join(chars)}"

    def to_hex(self) -> str:
        """Display as Verilog-style hex."""
        if self.mask == 0:
            nib = (self.width + 3) // 4
            return f"{self.width}'h{self.val:0{nib}x}"
        # Fall back to binary for mixed x/z
        return str(self)

    # ── Comparison ─────────────────────────────────────────────────────

    def __eq__(self, other: object) -> bool:
        if isinstance(other, int):
            return self.mask == 0 and self.val == other
        if isinstance(other, Value):
            return self.val == other.val and self.mask == other.mask and self.width == other.width
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return NotImplemented
        return not result

    def __hash__(self) -> int:
        return hash((self.val, self.mask, self.width))

    # ── Bit and range access ───────────────────────────────────────────

    def __getitem__(self, index: int | slice) -> Value:
        """Bit select or range select.

        - value[3]    → single-bit Value
        - value[7:4]  → range select (Verilog order: msb:lsb)
        """
        if isinstance(index, int):
            if index < 0 or index >= self.width:
                return Value.x(1)
            bit_v = (self.val >> index) & 1
            bit_m = (self.mask >> index) & 1
            return Value.raw(bit_v, 1, bit_m)
        if isinstance(index, slice):
            # slice.start = MSB, slice.stop = LSB (Verilog order)
            msb = index.start if index.start is not None else self.width - 1
            lsb = index.stop if index.stop is not None else 0
            if msb < lsb:
                msb, lsb = lsb, msb
            w = msb - lsb + 1
            if w > MAX_SELECT_BITS:
                # (Garbage bounds, from an invalid parameter value, used to
                # allocate until the OOM killer took the machine down.)
                raise ValueError(f"select [{msb}:{lsb}] is {w} bits wide (more than {MAX_SELECT_BITS})")
            full = (1 << w) - 1
            if lsb >= 0:
                v, m = self.val >> lsb, self.mask >> lsb
            else:
                v, m = self.val << -lsb, self.mask << -lsb
            # Bits outside the value read x (IEEE 1364 5.2.1); they read 0,
            # and a negative lsb (`d[neg +: 4]`) raised.
            oor = 0
            if lsb + w > self.width:
                oor |= full & ~((1 << max(0, self.width - lsb)) - 1)
            if lsb < 0:
                oor |= (1 << min(w, -lsb)) - 1
            return Value.raw(v & ~oor & full, w, (m | oor) & full)
        raise TypeError(f"Invalid index type: {type(index)}")

    def set_bit(self, index: int, bit_val: int, bit_mask: int = 0) -> Value:
        """Return a new Value with bit at index set to 0, 1, or (with
        *bit_mask*) x, or z when *bit_val* is 1 too. (Writes passed no
        mask, so `r[i] = 1'bx` stored 0.)"""
        if index < 0 or index >= self.width:
            raise IndexError(f"Bit index {index} out of range for width {self.width}")
        new_mask = (self.mask & ~(1 << index)) | ((bit_mask & 1) << index)
        if bit_val & 1:
            new_val = self.val | (1 << index)
        else:
            new_val = self.val & ~(1 << index)
        return Value.raw(new_val, self.width, new_mask)

    def set_range(self, msb: int, lsb: int, part: Value) -> Value:
        """Return a new Value with bits [msb:lsb] replaced by part (only the
        bits within the value: a part-select partly out of range)."""
        if lsb < 0:
            part = Value.raw(part.val >> -lsb, max(part.width + lsb, 1), part.mask >> -lsb)
            lsb = 0
        if msb < lsb:
            return self
        w = msb - lsb + 1
        range_mask = _mask_for_width(w) << lsb
        new_val = (self.val & ~range_mask) | ((part.val & _mask_for_width(w)) << lsb)
        new_mask = (self.mask & ~range_mask) | ((part.mask & _mask_for_width(w)) << lsb)
        return Value.raw(new_val, self.width, new_mask)

    # ── Arithmetic operators ───────────────────────────────────────────

    def __add__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if self.mask or other.mask:
            return Value.x(w)
        return Value((self.val + other.val), width=w)

    def __radd__(self, other: int) -> Value:
        return self.__add__(other)

    def __sub__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if self.mask or other.mask:
            return Value.x(w)
        return Value((self.val - other.val), width=w)

    def __rsub__(self, other: int) -> Value:
        return _coerce(other, self.width).__sub__(self)

    def __mul__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        # IEEE 1364-2005 Table 5-22: max(L(i), L(j)), like `+` -- it used to
        # be the sum, so a self-determined `a * b` of two 8-bit regs printed
        # 16 bits and `(a * b) >> 4` kept the carry (2026-10-10).
        w = max(self.width, other.width)
        if self.mask or other.mask:
            return Value.x(w)
        return Value((self.val * other.val) & ((1 << w) - 1), width=w)

    def __rmul__(self, other: int) -> Value:
        return self.__mul__(other)

    def __mod__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if self.mask or other.mask:
            return Value.x(w)
        if other.val == 0:
            return Value.x(w)
        return Value(self.val % other.val, width=w)

    def __floordiv__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if self.mask or other.mask:
            return Value.x(w)
        if other.val == 0:
            return Value.x(w)
        return Value(self.val // other.val, width=w)

    def __neg__(self) -> Value:
        if self.mask:
            return Value.x(self.width)
        return Value((-self.val), width=self.width)

    # ── Bitwise operators ──────────────────────────────────────────────

    def __and__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if not self.mask and not other.mask:
            return Value(self.val & other.val, width=w)
        # x & 0 = 0, x & 1 = x, x & x = x
        definite_zero = (~self.val & ~self.mask) | (~other.val & ~other.mask)
        new_mask = (self.mask | other.mask) & ~definite_zero & _mask_for_width(w)
        new_val = self.val & other.val & ~new_mask
        return Value(new_val, width=w, mask=new_mask)

    def __rand__(self, other: int) -> Value:
        return self.__and__(other)

    def __or__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if not self.mask and not other.mask:
            return Value(self.val | other.val, width=w)
        # x | 1 = 1, x | 0 = x, x | x = x
        definite_one = (self.val & ~self.mask) | (other.val & ~other.mask)
        new_mask = (self.mask | other.mask) & ~definite_one & _mask_for_width(w)
        new_val = (self.val | other.val | definite_one) & ~new_mask
        return Value(new_val, width=w, mask=new_mask)

    def __ror__(self, other: int) -> Value:
        return self.__or__(other)

    def __xor__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        w = max(self.width, other.width)
        if self.mask or other.mask:
            new_mask = (self.mask | other.mask) & _mask_for_width(w)
            new_val = (self.val ^ other.val) & ~new_mask
            return Value(new_val, width=w, mask=new_mask)
        return Value(self.val ^ other.val, width=w)

    def __rxor__(self, other: int) -> Value:
        return self.__xor__(other)

    def __invert__(self) -> Value:
        if self.mask:
            return Value(~self.val & ~self.mask & _mask_for_width(self.width), width=self.width, mask=self.mask)
        return Value(~self.val, width=self.width)

    # ── Shift operators ────────────────────────────────────────────────

    def __lshift__(self, other: Value | int) -> Value:
        if isinstance(other, Value):
            if other.mask:
                return Value.x(self.width)
            other = other.val
        # A shift amount >= width shifts every bit out; every subsequent bit
        # of `self.val << other` gets masked away in Value.__init__ anyway,
        # but computing it for an astronomically large `other` (e.g. a wide
        # operand used self-determined as a shift count) can itself raise
        # OverflowError (CPython caps huge int shifts) -- short-circuit.
        if other >= self.width:
            return Value(0, width=self.width)
        if self.mask:
            return Value.raw(self.val << other, self.width, self.mask << other)
        return Value(self.val << other, width=self.width)

    def __rshift__(self, other: Value | int) -> Value:
        if isinstance(other, Value):
            if other.mask:
                return Value.x(self.width)
            other = other.val
        if other >= self.width:
            return Value(0, width=self.width)
        if self.mask:
            return Value.raw(self.val >> other, self.width, self.mask >> other)
        return Value(self.val >> other, width=self.width)

    # ── Comparison operators (return 1-bit Value) ──────────────────────

    def _cmp(self, other: Value | int, op: str) -> Value:
        """Verilog comparison: returns 1-bit Value; x if either operand is x/z."""
        other = _coerce(other, self.width)
        if op in ("==", "!="):
            # Precise: a KNOWN bit that differs between the two operands
            # resolves the comparison regardless of x/z bits elsewhere (this
            # is a simple bitwise check, unlike ordering comparisons below,
            # which need full certainty). Only fall back to x when no known
            # bit disagrees and at least one operand still has uncertainty.
            known_diff = (self.val ^ other.val) & ~self.mask & ~other.mask
            if known_diff:
                return Value(1 if op == "!=" else 0, width=1)
            if self.mask or other.mask:
                return Value.x(1)
            result = (self.val == other.val) if op == "==" else (self.val != other.val)
            return Value(1 if result else 0, width=1)
        if self.mask or other.mask:
            return Value.x(1)
        a, b = self.val, other.val
        if op == "<":
            result = a < b
        elif op == "<=":
            result = a <= b
        elif op == ">":
            result = a > b
        elif op == ">=":
            result = a >= b
        else:
            raise ValueError(f"Unknown comparison operator: {op!r}")
        return Value(1 if result else 0, width=1)

    def eq(self, other: Value | int) -> Value:
        """Verilog == (x if either is x/z)."""
        return self._cmp(other, "==")

    def ne(self, other: Value | int) -> Value:
        """Verilog != (x if either is x/z)."""
        return self._cmp(other, "!=")

    def lt(self, other: Value | int) -> Value:
        """Verilog < (x if either is x/z)."""
        return self._cmp(other, "<")

    def le(self, other: Value | int) -> Value:
        """Verilog <= (x if either is x/z)."""
        return self._cmp(other, "<=")

    def gt(self, other: Value | int) -> Value:
        """Verilog > (x if either is x/z)."""
        return self._cmp(other, ">")

    def ge(self, other: Value | int) -> Value:
        """Verilog >= (x if either is x/z)."""
        return self._cmp(other, ">=")

    def case_eq(self, other: Value | int) -> Value:
        """Verilog === (case equality, compares x/z bits too)."""
        other = _coerce(other, self.width)
        result = self.val == other.val and self.mask == other.mask
        return Value(1 if result else 0, width=1)

    def case_ne(self, other: Value | int) -> Value:
        """Verilog !== (case inequality)."""
        other = _coerce(other, self.width)
        result = self.val != other.val or self.mask != other.mask
        return Value(1 if result else 0, width=1)

    # ── Reduction operators ────────────────────────────────────────────

    def reduce_and(self) -> Value:
        """Unary &v — 1 if all bits are 1.

        A known-0 bit forces the result to definite 0 even if other bits
        are x/z (mirrors `reduce_or`'s symmetric known-1-forces-1 rule) --
        &v is only x when there is no known-0 bit but at least one x/z bit.
        """
        wmask = _mask_for_width(self.width)
        if self.mask:
            known_mask = wmask & ~self.mask
            if (self.val & known_mask) != known_mask:
                return Value(0, width=1)
            return Value.x(1)
        return Value(1 if (self.val & wmask) == wmask else 0, width=1)

    def reduce_or(self) -> Value:
        """Unary |v — 1 if any bit is 1."""
        if self.mask:
            # If any non-masked bit is 1, result is 1
            if self.val & ~self.mask:
                return Value(1, width=1)
            return Value.x(1)
        return Value(1 if self.val else 0, width=1)

    def reduce_xor(self) -> Value:
        """Unary ^v — XOR of all bits."""
        if self.mask:
            return Value.x(1)
        bits = bin(self.val & _mask_for_width(self.width)).count("1")
        return Value(bits & 1, width=1)

    def reduce_nand(self) -> Value:
        """Unary ~& — NAND reduction."""
        r = self.reduce_and()
        return ~r

    def reduce_nor(self) -> Value:
        """Unary ~| — NOR reduction."""
        r = self.reduce_or()
        return ~r

    def reduce_xnor(self) -> Value:
        """Unary ~^ — XNOR reduction."""
        r = self.reduce_xor()
        return ~r

    # ── Logical operators (return 1-bit Value) ─────────────────────────

    def logical_and(self, other: Value | int) -> Value:
        """Verilog && — logical AND.

        Precise per IEEE 1364/1800: an operand with some x/z bits is still
        DEFINITELY nonzero/true if any of its *known* bits is 1 (e.g. a wide
        concat with one unknown bit and other known-1 bits) -- x only
        applies when the operand's truthiness genuinely cannot be
        determined, not whenever it has any unknown bit at all.
        """
        other = _coerce(other, self.width)
        if (self.mask == 0 and self.val == 0) or (other.mask == 0 and other.val == 0):
            return Value(0, width=1)
        if (self.val & ~self.mask) and (other.val & ~other.mask):
            return Value(1, width=1)
        return Value.x(1)

    def logical_or(self, other: Value | int) -> Value:
        """Verilog || — logical OR. See `logical_and` for the precision note."""
        other = _coerce(other, self.width)
        if (self.val & ~self.mask) or (other.val & ~other.mask):
            return Value(1, width=1)
        if self.mask == 0 and other.mask == 0:
            return Value(0, width=1)
        return Value.x(1)

    def logical_not(self) -> Value:
        """Verilog ! — logical NOT.

        A known-1 bit anywhere forces the operand definitely nonzero, so
        `!` is definitely 0 regardless of unrelated unknown bits elsewhere
        (mirrors `logical_and`/`logical_or`'s precision note) -- only
        "definitely zero" (giving `!` = 1) requires full certainty.
        """
        if self.val & ~self.mask:
            return Value(0, width=1)
        if self.mask:
            return Value.x(1)
        return Value(1, width=1)

    # ── Concatenation / Replication ────────────────────────────────────

    def concat(self, *others: Value) -> Value:
        """Verilog {self, others...} — concatenation, self is MSB."""
        result_val = self.val
        result_mask = self.mask
        total_width = self.width
        for other in others:
            result_val = (result_val << other.width) | other.val
            result_mask = (result_mask << other.width) | other.mask
            total_width += other.width
        return Value.raw(result_val, total_width, result_mask)

    def replicate(self, count: int) -> Value:
        """Verilog {count{self}} — replication."""
        result_val = 0
        result_mask = 0
        total_width = self.width * count
        for _ in range(count):
            result_val = (result_val << self.width) | self.val
            result_mask = (result_mask << self.width) | self.mask
        return Value.raw(result_val, total_width, result_mask)

    def stream_reverse(self, slice_size: int) -> Value:
        """IEEE 1800-2017 SS11.4.14.1 `{<<slice_size{...}}` chunk reversal.

        Split self's bits into consecutive `slice_size`-bit chunks starting
        from the MSB end (the last, LSB-most chunk may be narrower if
        `self.width` isn't a multiple of `slice_size`), then reassemble
        those chunks in reverse order -- each chunk's own bit order is
        preserved, only the chunk *order* flips. `slice_size == 1` is full
        bit reversal; this is the only case `{<<{...}}` (no slice size,
        which defaults to 1) needs.
        """
        if slice_size <= 0:
            raise ValueError(f"stream_reverse: slice_size must be positive, got {slice_size}")
        chunks: list[Value] = []
        pos = self.width
        while pos > 0:
            lo = max(0, pos - slice_size)
            chunks.append(self[pos - 1 : lo])
            pos = lo
        if len(chunks) == 1:
            return chunks[0]
        return chunks[-1].concat(*chunks[-2::-1])

    # ── Width/sign manipulation ────────────────────────────────────────

    def resize(self, new_width: int) -> Value:
        """Zero-extend or truncate to new width."""
        return Value.raw(self.val, new_width, self.mask)

    def sign_extend(self, new_width: int) -> Value:
        """Sign-extend to new width (MSB is sign bit)."""
        if new_width <= self.width:
            return Value.raw(self.val, new_width, self.mask)
        if self.mask:
            ext = _mask_for_width(new_width) & ~_mask_for_width(self.width)
            # If sign bit is x/z, all extended bits are that x/z
            if (self.mask >> (self.width - 1)) & 1:
                zext = ext if (self.val >> (self.width - 1)) & 1 else 0
                return Value.raw(self.val | zext, new_width, self.mask | ext)
            # Sign bit is defined
            if (self.val >> (self.width - 1)) & 1:
                return Value.raw(self.val | ext, new_width, self.mask)
            return Value.raw(self.val, new_width, self.mask)
        # No x/z
        if (self.val >> (self.width - 1)) & 1:
            ext = _mask_for_width(new_width) & ~_mask_for_width(self.width)
            return Value(self.val | ext, width=new_width)
        return Value(self.val, width=new_width)

    def as_signed(self) -> int:
        """Interpret val as a signed integer of self.width bits."""
        if self.mask:
            raise ValueError("Cannot interpret x/z value as signed int")
        if (self.val >> (self.width - 1)) & 1:
            return self.val - (1 << self.width)
        return self.val

    # ── Power operator ─────────────────────────────────────────────────

    def __pow__(self, other: Value | int) -> Value:
        other = _coerce(other, self.width)
        # IEEE 1364-2005 Table 5-22: `**`'s self-determined bit length is
        # `L(i)` (the BASE's own width) -- grouped with the shift-operator
        # row (`>> << ** >>> <<<`), NOT the `max(L(i),L(j))` row `+ - * /
        # % & | ^ ^~ ~^` share. The exponent never contributes to the
        # result width (verified directly against the primary spec text:
        # "In all cases, the second operand of the power operator shall be
        # treated as self-determined"). By the time this runs, `self`
        # (the base) has already been resized by the caller to whatever
        # width is actually needed (its own self-determined width, or a
        # wider context-determined target) -- so `self.width` alone is the
        # correct result width, unlike `max(self.width, other.width)`
        # which incorrectly let a wide, unrelated exponent inflate the
        # result. Confirmed via Icarus.
        w = self.width
        if self.mask or other.mask:
            return Value.x(w)
        result = _verilog_pow(self.val, other.val, w)
        return Value.x(w) if result is None else Value(result, width=w)


def merge_xz(a: Value, b: Value) -> Value:  # cm:7d2e4a
    """Merge two Values — bits that agree are kept, others become x.

    Used when a ternary condition is x/z: take the bitwise agreement
    of both branches (IEEE 1364-2005 Table 5-4). A bit only "agrees" when
    it is KNOWN (not x/z) in BOTH operands and has the same value -- two
    x/z bits do NOT agree just because their (val, mask) representation
    happens to match (mask=1 pairs with a placeholder val=0 in this
    codebase's Value encoding); confirmed against Icarus: merging two x/z
    branches must stay x, not collapse to a defined 0. A bit that is z in
    both stays z (Icarus: ``c ? 4'bz : 'bz`` with an x ``c`` is z).
    """
    w = max(a.width, b.width)
    wmask = (1 << w) - 1
    both_known = ~a.mask & ~b.mask & wmask
    same_value = ~(a.val ^ b.val) & wmask
    agree = both_known & same_value
    new_mask = ~agree & wmask
    both_z = a.val & a.mask & b.val & b.mask & wmask
    new_val = (a.val & b.val & ~new_mask) | both_z
    return Value.raw(new_val, w, new_mask)


def _coerce(v: Value | int, width: int) -> Value:
    """Coerce int to Value, pass Value through."""
    if isinstance(v, int):
        return Value(v, width=width)
    return v
