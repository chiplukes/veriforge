cdef inline void _whole_assign_slice_const_signal(SimCtx *c, int dst_sid, int src_sid, int lsb, int src_width) noexcept nogil:
    # `src_width` is the RangeSelect/PartSelect's OWN width, which may be
    # narrower than the destination (e.g. a[68:26] -> 96-bit y): a
    # select is always unsigned (IEEE 1364-2005 SS5.5.1), so any
    # destination bits beyond src_width must be zero, not leftover bits
    # shifted in from further up the source signal -- masking only
    # against the destination's width (as this used to do) let those
    # stray high bits leak through when src_width < dst width.
    cdef int dst_words = c.wide_words[dst_sid]
    cdef int i, src_word, src_shift, remaining_w, src_remaining_w, changed = 0
    cdef unsigned long long lo_v, hi_v, lo_m, hi_m, out_v, out_m, tail_mask, src_mask
    cdef long long new_v, new_m
    if dst_words > 0:
        for i in range(dst_words):
            src_remaining_w = src_width - (i * 64)
            if src_remaining_w <= 0:
                out_v = 0
                out_m = 0
            else:
                # (Bits outside the source read x: a base with an x/z bit is
                # _X_INDEX, and a select partly out of range has x bits. They
                # used to read as a defined 0 -- `big[sel*W +: W]` with sel x gave data.)
                out_v = _sig_extract_word_val(c, src_sid, lsb + (i * 64))
                out_m = _sig_extract_word_mask(c, src_sid, lsb + (i * 64))
                src_mask = _word_mask64(src_remaining_w)
                out_v &= src_mask
                out_m &= src_mask
            remaining_w = c.width[dst_sid] - (i * 64)
            tail_mask = _word_mask64(remaining_w)
            out_v &= tail_mask
            out_m &= tail_mask
            if out_v != c.wide_val[c.wide_offset[dst_sid] + i] or out_m != c.wide_mask[c.wide_offset[dst_sid] + i]:
                c.wide_val[c.wide_offset[dst_sid] + i] = out_v
                c.wide_mask[c.wide_offset[dst_sid] + i] = out_m
                changed = 1
        new_v = <long long>c.wide_val[c.wide_offset[dst_sid]]
        new_m = <long long>c.wide_mask[c.wide_offset[dst_sid]]
    else:
        if src_width <= 0:
            out_v = 0
            out_m = 0
        else:
            out_v = _sig_extract_word_val(c, src_sid, lsb)  # (out of range: x, as above)
            out_m = _sig_extract_word_mask(c, src_sid, lsb)
            src_mask = _word_mask64(src_width)
            out_v &= src_mask
            out_m &= src_mask
        tail_mask = _word_mask64(c.width[dst_sid])
        new_v = <long long>(out_v & tail_mask)
        new_m = <long long>(out_m & tail_mask)
    if new_v != c.val[dst_sid] or new_m != c.mask[dst_sid]:
        c.val[dst_sid] = new_v
        c.mask[dst_sid] = new_m
        changed = 1
    if changed:
        mark_dirty(c, dst_sid)

cdef inline long long _sign_ext(long long v, int w) noexcept nogil:
    if w >= 64:
        return v
    if v & (1LL << (w - 1)):
        return v | (~((1LL << w) - 1))
    return v

cdef inline unsigned long long _upow64(unsigned long long base, unsigned long long exp) noexcept nogil:
    # base ** exp mod 2**64 by square-and-multiply. (The old loop ran `exp`
    # times on an `<int>` cast: a 35-bit exponent like 2**33 became 0 --
    # `a ** 35'sd8589934592` was 1 -- and a large 32-bit one spun for
    # seconds. Unsigned, so the wrapping multiply is defined C.)
    cdef unsigned long long result = 1
    while exp:
        if exp & 1:
            result = result * base
        base = base * base
        exp >>= 1
    return result

# IEEE 1364-2005 Table 5-6 -- integer power-operator special-value rules,
# pure-integer (never `pow()`/`double`, which is imprecise for large
# integers and undefined behavior in C when casting an infinite/negative
# double back to an unsigned integer type -- both real risks with the
# previous `<unsigned long long>pow(<double>(...), <double>(...))`
# implementation this replaces). `base`/`exp` must already be correctly
# sign- or zero-extended to the full 64-bit `long long` by the caller
# (via `_sign_ext` for a genuinely signed operand, or passed raw
# otherwise) -- mirrors `sim/value.py`'s `_verilog_pow` (same rules,
# verified against the IEEE 1364-2005 primary text and Icarus). The
# `base == 0 and exp < 0` cell (the table's one genuinely-undefined
# 'bx case) returns 0 here -- callers must separately detect that exact
# condition in their own mask expression (a trivial `(base) == 0 and
# (exp) < 0` check, cheap enough not to need its own helper) and treat
# this function's return value as unspecified/irrelevant when it holds,
# the same convention `sim/vm/_interp_fast.pyx`'s OP_SPOW and
# `sim/vm/interpreter.py`'s Op.SPOW use.
cdef inline long long _verilog_ipow(long long base, long long exp) noexcept nogil:
    if exp == 0:
        return 1
    if exp > 0:
        return <long long>_upow64(<unsigned long long>base, <unsigned long long>exp)
    if base == 0:
        return 0
    if base == 1:
        return 1
    if base == -1:
        return -1 if (exp & 1) else 1
    return 0

cdef inline int _xor_reduce(long long v, int w) noexcept nogil:
    cdef int i, result = 0
    for i in range(w):
        result ^= <int>((v >> i) & 1)
    return result

cdef inline long long _vf_ieee_random(long long seed, int next_seed) noexcept nogil:
    # `semantics.ieee_random` (IEEE 1364-2005 17.9.2 rtl_dist_uniform with
    # 32-bit longs): the value, or with next_seed the next seed, as 32 bits.
    cdef unsigned long long low32 = <unsigned long long>4294967295
    cdef unsigned int us = <unsigned int>(<unsigned long long>seed & low32)
    cdef unsigned int mult = 69069
    cdef unsigned int one = 1
    cdef unsigned int exp_bits = 1065353216
    cdef float f
    cdef double c, r
    cdef long long i
    if us == 0:
        us = 259341593
    us = us * mult + one
    if next_seed:
        return <long long>us
    us = (us >> 9) | exp_bits
    memcpy(&f, &us, 4)
    c = <double>f
    c = c + c * 0.00000011920928955078125
    r = (2147483647.0 - (-2147483648.0)) * (c - 1.0) + (-2147483648.0)
    r = (r + 2147483648.0) / 4294967295.0
    r = r * 4294967296.0 - 2147483648.0
    if r >= 0:
        i = <long long>r
    else:
        i = <long long>(r - 1)
    return <long long>(<unsigned long long>i & low32)

cdef inline int _clog2(unsigned long long v) noexcept nogil:
    # (Unsigned, as Icarus: `$clog2(-1)` of an integer is 32.)
    cdef int r = 0
    if v <= 1:
        return 0
    v -= 1
    while v > 0:
        v >>= 1
        r += 1
    return r

cdef inline long long _clog2_words(unsigned long long *v, int nwords) noexcept nogil:
    # ($clog2 of a wide value, words least significant first.)
    cdef int wi, b
    cdef long long top = -1
    for wi in range(nwords - 1, -1, -1):
        if v[wi] == 0:
            continue
        if top >= 0:
            return top + 1
        b = 63
        while not ((v[wi] >> b) & 1):
            b -= 1
        top = wi * 64 + b
        if b > 0 and v[wi] & ((1ULL << b) - 1):
            return top + 1
    return top if top > 0 else 0

cdef int _out_grow(SimCtx *c) noexcept nogil:
    cdef int cap = c.out_cap * 2 if c.out_cap else OUT_BUF_MAX
    cdef char *p
    if c.out_cap >= (1 << 30):  # 1 GB in one burst: give up (output dropped)
        return 0
    p = <char *>realloc(c.out_buf, cap)
    if p == NULL:
        return 0
    c.out_buf = p
    c.out_cap = cap
    return 1

cdef inline void _out_char(SimCtx *c, char ch) noexcept nogil:
    if c.out_count < c.out_cap - 1 or _out_grow(c):
        c.out_buf[c.out_count] = ch
        c.out_count += 1

cdef inline void _out_left_justify(SimCtx *c, int start) noexcept nogil:
    # `%-...` (sim/display_format.py left_justify): move the field's leading
    # padding, written since *start*, to its end.
    cdef int n = c.out_count - start
    cdef int k = 0
    cdef int i
    while k < n and c.out_buf[start + k] == 32:
        k += 1
    if k == 0 or k == n:
        return
    for i in range(n - k):
        c.out_buf[start + i] = c.out_buf[start + k + i]
    for i in range(n - k, n):
        c.out_buf[start + i] = 32

cdef inline void _out_newline(SimCtx *c) noexcept nogil:
    # The end of a `$display` entry: a record separator, not a newline, so a
    # `$write`'s own "\n" stays inside its entry (drained by CompiledScheduler).
    _out_char(c, 29)  # (0x1d: 0x1c, 0x1e and 0x1f are severity.py marks)

cdef inline void _out_int_dec(SimCtx *c, long long v) noexcept nogil:
    cdef char buf[24]
    cdef int n, i
    n = snprintf(buf, 24, "%lld", v)
    for i in range(n):
        _out_char(c, buf[i])

cdef inline void _out_int_hex(SimCtx *c, long long v) noexcept nogil:
    cdef char buf[24]
    cdef int n, i
    n = snprintf(buf, 24, "%llx", v)
    for i in range(n):
        _out_char(c, buf[i])

cdef inline void _out_int_oct(SimCtx *c, long long v) noexcept nogil:
    cdef char buf[24]
    cdef int n, i
    n = snprintf(buf, 24, "%llo", v)
    for i in range(n):
        _out_char(c, buf[i])

cdef inline void _out_int_bin(SimCtx *c, long long v, int w) noexcept nogil:
    cdef int i
    for i in range(w - 1, -1, -1):
        if (v >> i) & 1:
            _out_char(c, 49)  # '1'
        else:
            _out_char(c, 48)  # '0'

# ``%d``/``%h``/``%x``/``%o``/``%b`` of a (val, mask) word array, with
# Icarus's conventions -- the same rules as sim/display_format.py's
# format_value (full-width digits, x/X digits, %d padded to the widest
# decimal of the width, signed when *sgn*). Values up to _FMT_MAX_WORDS
# words use stack scratch; wider ones use heap scratch.
DEF _FMT_MAX_WORDS = 64

cdef inline unsigned long long _fmt_bits(const unsigned long long *a, int shift, int n) noexcept nogil:
    cdef int word = shift >> 6
    cdef int off = shift & 63
    cdef unsigned long long x = a[word] >> off
    if off and off + n > 64:
        x |= a[word + 1] << (64 - off)
    if n < 64:
        x &= (<unsigned long long>1 << n) - 1
    return x

cdef void _out_fmt(SimCtx *c, const unsigned long long *v, const unsigned long long *m,
                   int w, int spec, int fw, int zp, int sgn) noexcept nogil:
    cdef char sbuf[4100]
    cdef unsigned long long st[_FMT_MAX_WORDS]
    cdef char *buf = sbuf
    cdef unsigned long long *t = st
    cdef void *heap = NULL
    if w <= 0:
        w = 1
    if w > 64 * _FMT_MAX_WORDS:
        heap = malloc(<size_t>((w + 63) >> 6) * 8 + <size_t>w + 16)
        if heap == NULL:
            return
        t = <unsigned long long *>heap
        buf = <char *>heap + ((w + 63) >> 6) * 8
    _out_fmt_body(c, v, m, w, spec, fw, zp, sgn, buf, t)
    if heap != NULL:
        free(heap)

cdef void _out_fmt_body(SimCtx *c, const unsigned long long *v, const unsigned long long *m,
                        int w, int spec, int fw, int zp, int sgn,
                        char *buf, unsigned long long *t) noexcept nogil:
    cdef unsigned long long rem, cur, gm, gv, carry, full
    cdef int n = 0, i, d, nw, bits, ndig, gw, natural, neg = 0, any_m = 0, all_m = 1, any_x = 0, all_x = 1
    nw = (w + 63) >> 6
    for i in range(nw):
        gw = w - i * 64
        gm = m[i] if gw >= 64 else m[i] & ((<unsigned long long>1 << gw) - 1)
        full = (<unsigned long long>0xFFFFFFFFFFFFFFFF) if gw >= 64 else ((<unsigned long long>1 << gw) - 1)
        if gm:
            any_m = 1
        if gm != full:
            all_m = 0
        if gm & ~v[i]:  # (an x bit: mask 1, val 0; z: mask 1, val 1)
            any_x = 1
        if (gm & ~v[i]) != full:
            all_x = 0
    if spec == 100:  # 'd'
        if any_m:
            # 'x'/'z' when every bit is x/z, else 'X' with an x bit, 'Z'
            buf[0] = (120 if all_x else (122 if not any_x else 88)) if all_m else (88 if any_x else 90)
            n = 1
        else:
            for i in range(nw):
                t[i] = v[i]
            if w & 63:
                t[nw - 1] &= (<unsigned long long>1 << (w & 63)) - 1
            if sgn and (t[(w - 1) >> 6] >> ((w - 1) & 63)) & 1:
                neg = 1
                carry = 1
                for i in range(nw):
                    cur = ~t[i]
                    t[i] = cur + carry
                    carry = 1 if (carry and t[i] == 0) else 0
                if w & 63:
                    t[nw - 1] &= (<unsigned long long>1 << (w & 63)) - 1
            # Repeated division by 10, 32 bits at a time (digits come out reversed).
            while True:
                rem = 0
                d = 0
                for i in range(nw - 1, -1, -1):
                    cur = (rem << 32) | (t[i] >> 32)
                    gv = cur // 10
                    rem = cur - gv * 10
                    cur = (rem << 32) | (t[i] & <unsigned long long>0xFFFFFFFF)
                    t[i] = (gv << 32) | (cur // 10)
                    rem = cur - (cur // 10) * 10
                    if t[i]:
                        d = 1
                buf[n] = <char>(48 + rem)
                n += 1
                if not d:
                    break
            if neg:
                buf[n] = 45  # '-'
                n += 1
            # reverse in place
            for i in range(n // 2):
                buf[i], buf[n - 1 - i] = buf[n - 1 - i], buf[i]
        if fw:
            natural = fw
        elif zp:
            natural = 0
        elif sgn and w > 1:  # (a 1-bit signed value pads to 1, as in Icarus)
            natural = <int>((w - 1) * 0.30102999566398120) + 2
        else:
            natural = <int>(w * 0.30102999566398120) + 1
        for i in range(natural - n):
            _out_char(c, 48 if (zp and fw) else 32)
        for i in range(n):
            _out_char(c, buf[i])
        return
    bits = 1 if spec == 98 else (3 if spec == 111 else 4)  # 'b' / 'o' / hex
    ndig = (w + bits - 1) // bits
    for d in range(ndig - 1, -1, -1):
        gw = w - d * bits
        if gw > bits:
            gw = bits
        gm = _fmt_bits(m, d * bits, gw)
        if gm:
            gv = gm & ~_fmt_bits(v, d * bits, gw)  # (the x bits)
            if gm == (<unsigned long long>1 << gw) - 1 and (gv == 0 or gv == gm):
                buf[n] = 122 if gv == 0 else 120  # 'z' / 'x'
            else:
                buf[n] = 88 if gv else 90  # 'X' / 'Z'

        else:
            gv = _fmt_bits(v, d * bits, gw)
            buf[n] = <char>(48 + gv if gv < 10 else 87 + gv)
        n += 1
    i = 0
    if zp and not fw:
        while i < n - 1 and buf[i] == 48:
            i += 1
    for d in range(fw - (n - i)):
        _out_char(c, 48 if zp else 32)
    for d in range(i, n):
        _out_char(c, buf[d])

# ``%e``/``%f``/``%g`` of a (val, mask) word array (sim/display_format.py's
# format_real): x/z bits read as 0, signed values print negative.
cdef void _out_real(SimCtx *c, const unsigned long long *v, const unsigned long long *m,
                    int w, int spec, int fw, int prec, int zp, int sgn) noexcept nogil:
    cdef unsigned long long st[_FMT_MAX_WORDS]
    cdef unsigned long long *t = st
    cdef unsigned long long cur, carry
    cdef int i, n, nw, neg = 0
    cdef double x = 0.0
    cdef char buf[400]
    cdef unsigned long long bits
    if sgn >= 2:
        # A lowered real's bit pattern (sim/display_format.py REAL_FLAG;
        # 3: REAL_ALT_FLAG, C's alternate form `%#g`).
        bits = v[0] & ~m[0]
        memcpy(&x, &bits, 8)
        if prec < 0:
            prec = 6
        if sgn == 3:
            n = snprintf(buf, 400, "%0#*.*g" if zp and fw else "%#*.*g", fw, prec, x)
        elif spec == 101:  # 'e'
            n = snprintf(buf, 400, "%0*.*e" if zp and fw else "%*.*e", fw, prec, x)
        elif spec == 103:  # 'g'
            n = snprintf(buf, 400, "%0*.*g" if zp and fw else "%*.*g", fw, prec, x)
        else:
            n = snprintf(buf, 400, "%0*.*f" if zp and fw else "%*.*f", fw, prec, x)
        if n > 399:
            n = 399
        for i in range(n):
            _out_char(c, buf[i])
        return
    if w <= 0:
        w = 1
    nw = (w + 63) >> 6
    if nw > _FMT_MAX_WORDS:
        t = <unsigned long long *>malloc(<size_t>nw * 8)
        if t == NULL:
            return
    for i in range(nw):
        t[i] = v[i] & ~m[i]  # x/z bits read as 0 (as in Icarus)
    if nw:
        if w & 63:
            t[nw - 1] &= (<unsigned long long>1 << (w & 63)) - 1
        if sgn and (t[(w - 1) >> 6] >> ((w - 1) & 63)) & 1:
            neg = 1
            carry = 1
            for i in range(nw):
                cur = ~t[i]
                t[i] = cur + carry
                carry = 1 if (carry and t[i] == 0) else 0
            if w & 63:
                t[nw - 1] &= (<unsigned long long>1 << (w & 63)) - 1
        for i in range(nw - 1, -1, -1):
            x = x * 18446744073709551616.0 + <double>t[i]
        if neg:
            x = -x
    if t != st:
        free(t)
    if prec < 0:
        prec = 6
    if spec == 101:  # 'e'
        n = snprintf(buf, 400, "%0*.*e" if zp and fw else "%*.*e", fw, prec, x)
    elif spec == 103:  # 'g'
        n = snprintf(buf, 400, "%0*.*g" if zp and fw else "%*.*g", fw, prec, x)
    else:
        n = snprintf(buf, 400, "%0*.*f" if zp and fw else "%*.*f", fw, prec, x)
    if n > 399:
        n = 399
    for i in range(n):
        _out_char(c, buf[i])

# ``%s`` of a (val, mask) word array (sim/display_format.py's format_string):
# every byte MSB first, a zero or x byte as a space; with a field width
# (*sized*) the leading zero and x bytes go (a real space stays) and the
# rest is right-justified.
cdef void _out_str(SimCtx *c, const unsigned long long *v, const unsigned long long *m,
                   int w, int fw, int sized) noexcept nogil:
    # (sized: bit 0 a field width or `%0s`; bit 1 a string expression, the
    # STRING_FLAG -- its leading NUL bytes are dropped, not printed as spaces)
    cdef int nb, k, b, mb, start, n
    cdef int lead = sized & 3
    if w <= 0:
        w = 1
    nb = (w + 7) >> 3
    start = c.out_count
    for k in range(nb - 1, -1, -1):
        b = <int>((v[k >> 3] >> ((k & 7) * 8)) & 0xFF)
        mb = <int>((m[k >> 3] >> ((k & 7) * 8)) & 0xFF)
        if lead:
            if (b == 0 and mb == 0) or ((sized & 1) and mb):
                continue
            lead = 0
        _out_char(c, 32 if (b == 0 or mb) else <char>b)
    if not (sized & 1):
        return
    n = c.out_count - start  # (the content's length)
    if fw <= n:
        return
    for b in range(fw - n):  # (grow the buffer first: _out_char may move it)
        _out_char(c, 32)
    if c.out_count != start + fw:
        return  # (out of memory)
    for b in range(n - 1, -1, -1):
        c.out_buf[start + fw - n + b] = c.out_buf[start + b]
    for b in range(fw - n):
        c.out_buf[start + b] = 32

cdef inline void _out_str1(SimCtx *c, unsigned long long v, unsigned long long m,
                           int w, int fw, int sized) noexcept nogil:
    _out_str(c, &v, &m, w, fw, sized)

cdef inline void _out_real1(SimCtx *c, unsigned long long v, unsigned long long m,
                            int w, int spec, int fw, int prec, int zp, int sgn) noexcept nogil:
    _out_real(c, &v, &m, w, spec, fw, prec, zp, sgn)

cdef inline void _out_fmt1(SimCtx *c, unsigned long long v, unsigned long long m,
                           int w, int spec, int fw, int zp, int sgn) noexcept nogil:
    _out_fmt(c, &v, &m, w, spec, fw, zp, sgn)

cdef inline void _out_int_dec_w(SimCtx *c, long long v, int w, int zp) noexcept nogil:
    cdef char buf[24]
    cdef int n, i, pad_len
    n = snprintf(buf, 24, "%lld", v)
    pad_len = w - n if w > n else 0
    cdef char fill = 48 if zp else 32  # '0' or ' '
    for i in range(pad_len):
        _out_char(c, fill)
    for i in range(n):
        _out_char(c, buf[i])

cdef inline void _out_int_hex_w(SimCtx *c, long long v, int w, int zp) noexcept nogil:
    cdef char buf[24]
    cdef int n, i, pad_len
    n = snprintf(buf, 24, "%llx", v)
    pad_len = w - n if w > n else 0
    cdef char fill = 48 if zp else 32  # '0' or ' '
    for i in range(pad_len):
        _out_char(c, fill)
    for i in range(n):
        _out_char(c, buf[i])

cdef inline void _out_int_oct_w(SimCtx *c, long long v, int w, int zp) noexcept nogil:
    cdef char buf[24]
    cdef int n, i, pad_len
    n = snprintf(buf, 24, "%llo", v)
    pad_len = w - n if w > n else 0
    cdef char fill = 48 if zp else 32  # '0' or ' '
    for i in range(pad_len):
        _out_char(c, fill)
    for i in range(n):
        _out_char(c, buf[i])
