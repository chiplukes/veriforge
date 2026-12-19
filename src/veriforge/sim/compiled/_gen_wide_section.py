"""Wide-signal Cython section generators for CythonCodegen."""

from __future__ import annotations

from veriforge.sim.compiled._codegen_utils import _WORD_BITS


class _GenWideSectionsMixin:
    """Mixin providing wide-signal Cython section builders for CythonCodegen."""

    __slots__ = ()

    def _gen_wide_primitives(self) -> str:
        """Emit pure word-loop primitive functions into the generated preamble.

        These functions have no SimCtx dependency — they operate on raw
        (unsigned long long *) val/mask pointer pairs.  They are emitted only
        when the module has wide (>64-bit) state.
        """
        if not self._module_has_wide_state():
            return ""

        L: list[str] = [
            "# ── Wide-value primitives ──────────────────────────────────────────────────",
            "# Pure word-loop computation on (val, mask) array pairs.",
            "# No SimCtx pointer — callers manage scratch pointers.",
            "",
            "cdef inline int wide_any_nonzero(unsigned long long *words, int n) noexcept nogil:",
            "    cdef int i",
            "    for i in range(n):",
            "        if words[i] != 0:",
            "            return 1",
            "    return 0",
            "",
            "cdef inline int wide_case_match(",
            "    unsigned long long *sv, unsigned long long *sm,",
            "    unsigned long long *vv, unsigned long long *vm,",
            "    int n, int wildcards) noexcept nogil:",
            "    cdef int i",
            "    for i in range(n):",
            # (wildcards: 1 casex -- x/z bits don't care; 2 casez -- z bits,
            # mask 1 with val 1, don't care)
            "        if wildcards == 2:",
            "            if (((sv[i] ^ vv[i]) | (sm[i] ^ vm[i])) & ~((sv[i] & sm[i]) | (vv[i] & vm[i]))) != 0:",
            "                return 0",
            "        elif wildcards:",
            "            if ((sv[i] ^ vv[i]) & ~(sm[i] | vm[i])) != 0:",
            "                return 0",
            "        elif sv[i] != vv[i] or sm[i] != vm[i]:",
            "            return 0",
            "    return 1",
            "",
        ]

        # ── wide_copy ──────────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_copy(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, remaining_w",
            "    cdef unsigned long long tail_mask",
            "    for i in range(n):",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = (av[i] & ~am[i]) & tail_mask",
            "        dm[i] = am[i] & tail_mask",
            "",
        ]

        # ── wide_and ───────────────────────────────────────────────────────────
        # 4-state: x & 0 = 0, x & 1 = x, x & x = x
        L += [
            "cdef inline void wide_and(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, remaining_w",
            "    cdef unsigned long long tail_mask, lv, lm, rv, rm, def0, out_m, out_v",
            "    for i in range(n):",
            "        lv = av[i]; lm = am[i]; rv = bv[i]; rm = bm[i]",
            "        def0 = (~lv & ~lm) | (~rv & ~rm)",
            "        out_m = (lm | rm) & ~def0",
            "        out_v = lv & rv & ~out_m",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = out_v & tail_mask",
            "        dm[i] = out_m & tail_mask",
            "",
        ]

        # ── wide_or ────────────────────────────────────────────────────────────
        # 4-state: x | 1 = 1, x | 0 = x, x | x = x
        L += [
            "cdef inline void wide_or(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, remaining_w",
            "    cdef unsigned long long tail_mask, lv, lm, rv, rm, def1, out_m, out_v",
            "    for i in range(n):",
            "        lv = av[i]; lm = am[i]; rv = bv[i]; rm = bm[i]",
            "        def1 = (lv & ~lm) | (rv & ~rm)",
            "        out_m = (lm | rm) & ~def1",
            "        out_v = (lv | rv) & ~out_m",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = out_v & tail_mask",
            "        dm[i] = out_m & tail_mask",
            "",
        ]

        # ── wide_place: OR in a concatenation part (disjoint bits, so each
        # bit's val and mask copy over as they are: a z stays z) ──────────
        L += [
            "cdef inline void wide_place(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i",
            "    cdef unsigned long long tail_mask",
            "    for i in range(n):",
            "        tail_mask = _word_mask64(dst_width - i * 64)",
            "        dv[i] = (av[i] | bv[i]) & tail_mask",
            "        dm[i] = (am[i] | bm[i]) & tail_mask",
            "",
        ]

        # ── wide_xor ───────────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_xor(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, remaining_w",
            "    cdef unsigned long long tail_mask, lv, lm, rv, rm, out_m, out_v",
            "    for i in range(n):",
            "        lv = av[i]; lm = am[i]; rv = bv[i]; rm = bm[i]",
            "        out_m = lm | rm",
            "        out_v = (lv ^ rv) & ~out_m",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = out_v & tail_mask",
            "        dm[i] = out_m & tail_mask",
            "",
        ]

        # ── wide_not ───────────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_not(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, remaining_w",
            "    cdef unsigned long long tail_mask",
            "    for i in range(n):",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = (~av[i] & ~am[i]) & tail_mask",
            "        dm[i] = am[i] & tail_mask",
            "",
        ]

        # ── wide_neg (two's complement) ────────────────────────────────────────
        # Any x/z in source → result is all-x.
        L += [
            "cdef inline void wide_neg(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, has_x, remaining_w",
            "    cdef unsigned long long tail_mask, nw, carry, s",
            "    has_x = 0",
            "    for i in range(n):",
            "        if am[i] != 0:",
            "            has_x = 1",
            "            break",
            "    if has_x:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dv[i] = 0",
            "            dm[i] = tail_mask",
            "        return",
            "    carry = 1",
            "    for i in range(n):",
            "        nw = ~av[i]",
            "        s = nw + carry",
            "        carry = 1 if s < nw else 0",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = s & tail_mask",
            "        dm[i] = 0",
            "",
        ]

        # ── wide_sign_extend (in-place, fills bits [src_width:n*64) with the
        #    sign bit at src_width-1) ─────────────────────────────────────────
        # Mirrors the fill logic in wide_ashr below. No-op if src_width already
        # covers the whole n-word buffer.
        L += [
            "cdef inline void wide_sign_extend(",
            "    unsigned long long *v, unsigned long long *m,",
            "    int n, int src_width) noexcept nogil:",
            "    cdef int sign_word, sign_pos, fill_start_word, fill_bit_in_word, i",
            "    cdef unsigned long long sign_v, sign_m, fill_v, fill_m, fill_mask",
            "    sign_word = (src_width - 1) >> 6",
            "    sign_pos = (src_width - 1) & 63",
            "    if sign_word >= n:",
            "        return",
            "    sign_v = (v[sign_word] >> sign_pos) & 1",
            "    sign_m = (m[sign_word] >> sign_pos) & 1",
            "    fill_v = 0 if sign_v == 0 else <unsigned long long>-1",
            "    fill_m = 0 if sign_m == 0 else <unsigned long long>-1",
            "    fill_start_word = src_width >> 6",
            "    fill_bit_in_word = src_width & 63",
            "    for i in range(fill_start_word, n):",
            "        fill_mask = <unsigned long long>-1",
            "        if i == fill_start_word and fill_bit_in_word > 0:",
            "            fill_mask = fill_mask & ~_word_mask64(fill_bit_in_word)",
            "        v[i] = (v[i] & ~fill_mask) | (fill_v & fill_mask)",
            "        m[i] = (m[i] & ~fill_mask) | (fill_m & fill_mask)",
            "",
        ]

        # ── wide_add (multi-word addition) ─────────────────────────────────────
        # Any x/z in either operand → result is all-x.
        L += [
            "cdef inline void wide_add(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, has_x, remaining_w",
            "    cdef unsigned long long tail_mask, lv, rv, s1, s2, carry",
            "    has_x = 0",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "            break",
            "    if has_x:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            dv[i] = 0",
            "            dm[i] = _word_mask64(remaining_w)",
            "        return",
            "    carry = 0",
            "    for i in range(n):",
            "        lv = av[i]; rv = bv[i]",
            "        s1 = lv + rv",
            "        s2 = s1 + carry",
            "        carry = 1 if (s1 < lv or s2 < s1) else 0",
            "        remaining_w = dst_width - i * 64",
            "        dv[i] = s2 & _word_mask64(remaining_w)",
            "        dm[i] = 0",
            "",
        ]

        # ── wide_sub (multi-word subtraction: av - bv) ─────────────────────────
        L += [
            "cdef inline void wide_sub(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, has_x, remaining_w",
            "    cdef unsigned long long tail_mask, lv, rv, tmp, borrow",
            "    has_x = 0",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "            break",
            "    if has_x:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            dv[i] = 0",
            "            dm[i] = _word_mask64(remaining_w)",
            "        return",
            "    borrow = 0",
            "    for i in range(n):",
            "        lv = av[i]; rv = bv[i]",
            "        tmp = rv + borrow",
            "        borrow = 1 if (tmp < rv or lv < tmp) else 0",
            "        remaining_w = dst_width - i * 64",
            "        dv[i] = (lv - tmp) & _word_mask64(remaining_w)",
            "        dm[i] = 0",
            "",
        ]

        # ── wide_shl (logical left shift by constant) ──────────────────────────
        # x/z bits follow the shift pattern; no additional x-propagation.
        L += [
            "cdef inline void wide_shl(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int amount, int n, int dst_width) noexcept nogil:",
            "    cdef int i, src_hi, src_lo, remaining_w",
            "    cdef int wshift = amount >> 6",
            "    cdef int bshift = amount & 63",
            "    cdef unsigned long long hi_v, lo_v, hi_m, lo_m",
            "    for i in range(n):",
            "        src_hi = i - wshift",
            "        src_lo = src_hi - 1",
            "        hi_v = (av[src_hi] << bshift) if 0 <= src_hi < n else 0",
            "        hi_m = (am[src_hi] << bshift) if 0 <= src_hi < n else 0",
            "        if bshift > 0 and 0 <= src_lo < n:",
            "            lo_v = av[src_lo] >> (64 - bshift)",
            "            lo_m = am[src_lo] >> (64 - bshift)",
            "        else:",
            "            lo_v = 0",
            "            lo_m = 0",
            "        remaining_w = dst_width - i * 64",
            "        dv[i] = (hi_v | lo_v) & _word_mask64(remaining_w)",
            "        dm[i] = (hi_m | lo_m) & _word_mask64(remaining_w)",
            "",
        ]

        # ── wide_shr (logical right shift by constant) ─────────────────────────
        L += [
            "cdef inline void wide_shr(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int amount, int n, int dst_width) noexcept nogil:",
            "    cdef int i, src_lo, src_hi, remaining_w",
            "    cdef int wshift = amount >> 6",
            "    cdef int bshift = amount & 63",
            "    cdef unsigned long long lo_v, hi_v, lo_m, hi_m",
            "    for i in range(n):",
            "        src_lo = i + wshift",
            "        src_hi = src_lo + 1",
            "        lo_v = (av[src_lo] >> bshift) if 0 <= src_lo < n else 0",
            "        lo_m = (am[src_lo] >> bshift) if 0 <= src_lo < n else 0",
            "        if bshift > 0 and 0 <= src_hi < n:",
            "            hi_v = av[src_hi] << (64 - bshift)",
            "            hi_m = am[src_hi] << (64 - bshift)",
            "        else:",
            "            hi_v = 0",
            "            hi_m = 0",
            "        remaining_w = dst_width - i * 64",
            "        dv[i] = (lo_v | hi_v) & _word_mask64(remaining_w)",
            "        dm[i] = (lo_m | hi_m) & _word_mask64(remaining_w)",
            "",
        ]

        # ── wide_ashr (arithmetic right shift by constant) ─────────────────────
        # Fills vacated high bits with the sign bit of the source. Precise
        # per-bit X propagation (IEEE 1364/1800 semantics): only the sign
        # bit's own (un)knownness determines whether the vacated top bits
        # become x, not "any x in the source -> entire result is x" (see
        # notes/developer/known_issues.md / notes/plans/work_plan_2026-07.md item 2.4 --
        # this used to have a conservative any-x-bails-to-all-x early return
        # to match a since-fixed VM bug; reverted once the VM was made precise).
        L += [
            "cdef inline void wide_ashr(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int amount, int n, int src_width, int dst_width) noexcept nogil:",
            "    cdef int i, src_lo, src_hi, sign_word, sign_pos, valid_bits",
            "    cdef int fill_start_word, fill_bit_in_word, remaining_w",
            "    cdef int wshift = amount >> 6",
            "    cdef int bshift = amount & 63",
            "    cdef unsigned long long lo_v, hi_v, lo_m, hi_m",
            "    cdef unsigned long long sign_v, sign_m, fill_v, fill_m, fill_mask",
            "    sign_word = (src_width - 1) >> 6",
            "    sign_pos  = (src_width - 1) & 63",
            "    if sign_word < n:",
            "        sign_v = (av[sign_word] >> sign_pos) & 1",
            "        sign_m = (am[sign_word] >> sign_pos) & 1",
            "    else:",
            "        sign_v = 0; sign_m = 0",
            "    fill_v = 0 if sign_v == 0 else <unsigned long long>-1",
            "    fill_m = 0 if sign_m == 0 else <unsigned long long>-1",
            "    valid_bits = src_width - amount",
            "    if valid_bits < 0:",
            "        valid_bits = 0",
            "    # Shift (same as wide_shr)",
            "    for i in range(n):",
            "        src_lo = i + wshift",
            "        src_hi = src_lo + 1",
            "        lo_v = (av[src_lo] >> bshift) if 0 <= src_lo < n else fill_v",
            "        lo_m = (am[src_lo] >> bshift) if 0 <= src_lo < n else fill_m",
            "        if bshift > 0:",
            "            if 0 <= src_hi < n:",
            "                hi_v = av[src_hi] << (64 - bshift)",
            "                hi_m = am[src_hi] << (64 - bshift)",
            "            else:",
            "                hi_v = fill_v << (64 - bshift)",
            "                hi_m = fill_m << (64 - bshift)",
            "        else:",
            "            hi_v = 0; hi_m = 0",
            "        remaining_w = dst_width - i * 64",
            "        dv[i] = (lo_v | hi_v) & _word_mask64(remaining_w)",
            "        dm[i] = (lo_m | hi_m) & _word_mask64(remaining_w)",
            "    # Fill the vacated high bits with sign",
            "    fill_start_word = valid_bits >> 6",
            "    fill_bit_in_word = valid_bits & 63",
            "    for i in range(fill_start_word, n):",
            "        remaining_w = dst_width - i * 64",
            "        if remaining_w <= 0:",
            "            break",
            "        fill_mask = _word_mask64(remaining_w)",
            "        if i == fill_start_word and fill_bit_in_word > 0:",
            "            fill_mask = fill_mask & ~_word_mask64(fill_bit_in_word)",
            "        dv[i] = (dv[i] & ~fill_mask) | (fill_v & fill_mask)",
            "        dm[i] = (dm[i] & ~fill_mask) | (fill_m & fill_mask)",
            "",
        ]

        # ── wide_slice_extract: dst = src[lsb +: width] ───────────────────────
        L += [
            "cdef inline void wide_slice_extract(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int lsb, int width, int n_src, int n_dst) noexcept nogil:",
            "    cdef int i, sw, remaining_w",
            "    cdef int src_word = lsb >> 6",
            "    cdef int src_shift = lsb & 63",
            "    cdef unsigned long long lo_v, hi_v, lo_m, hi_m",
            "    for i in range(n_dst):",
            "        sw = src_word + i",
            "        lo_v = av[sw] if 0 <= sw < n_src else 0",
            "        lo_m = am[sw] if 0 <= sw < n_src else 0",
            "        if src_shift > 0 and sw + 1 < n_src:",
            "            hi_v = av[sw + 1] << (64 - src_shift)",
            "            hi_m = am[sw + 1] << (64 - src_shift)",
            "        else:",
            "            hi_v = 0; hi_m = 0",
            "        remaining_w = width - i * 64",
            "        dv[i] = ((lo_v >> src_shift) | hi_v) & _word_mask64(remaining_w)",
            "        dm[i] = ((lo_m >> src_shift) | hi_m) & _word_mask64(remaining_w)",
            "",
            # A select's bits outside its *src_w*-bit source read x (IEEE
            # 1364 5.2.1); `wide_slice_extract` reads them 0.
            "cdef inline void wide_slice_xfill(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    int lsb, int width, int src_w, int n_dst) noexcept nogil:",
            "    cdef int i",
            "    cdef unsigned long long oor",
            "    for i in range(n_dst):",
            "        if width - i * 64 <= 0:",
            "            break",
            "        oor = _oor_bits(src_w, lsb + i * 64) & _word_mask64(width - i * 64)",
            "        dv[i] &= ~oor",
            "        dm[i] |= oor",
            "",
        ]

        # ── wide_cmp_eq: 1-bit result written to dv[0]/dm[0] ──────────────────
        # A KNOWN bit that differs between the two operands resolves the
        # comparison to a definite result regardless of x/z bits elsewhere
        # (mirrors Value._cmp's "==" / "!=" handling in sim/value.py) --
        # only fall back to x when no known bit disagrees and at least one
        # operand still has uncertainty. The mismatch check must be
        # bit-level (not "skip the whole word if either word has ANY x/z
        # bit"): a word can have some x/z bits and some known-mismatching
        # bits at the same time.
        L += [
            "cdef inline void wide_cmp_eq(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n) noexcept nogil:",
            "    cdef int i, has_x = 0, equal = 1",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "        if (av[i] ^ bv[i]) & ~am[i] & ~bm[i]:",
            "            equal = 0",
            "    dv[0] = 1 if (equal and not has_x) else 0",
            "    dm[0] = 0 if not equal else (1 if has_x else 0)",
            "",
        ]

        # ── wide_case_eq / wide_case_ne (=== / !==) ────────────────────────────
        # Case equality: x/z bits compare exactly; the result is never x.
        L += [
            "cdef inline void wide_case_eq(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n) noexcept nogil:",
            "    cdef int i, equal = 1",
            "    for i in range(n):",
            # (val in full: an x bit is val 0, a z bit val 1; the emitter
            # cleans a side that can't carry z)
            "        if am[i] != bm[i] or av[i] != bv[i]:",
            "            equal = 0",
            "            break",
            "    dv[0] = equal",
            "    dm[0] = 0",
            "",
            "cdef inline void wide_case_ne(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n) noexcept nogil:",
            "    wide_case_eq(dv, dm, av, am, bv, bm, n)",
            "    dv[0] = 1 - dv[0]",
            "",
        ]

        # ── wide_cmp_ne ────────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_cmp_ne(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n) noexcept nogil:",
            "    cdef int i, has_x = 0, equal = 1",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "        if (av[i] ^ bv[i]) & ~am[i] & ~bm[i]:",
            "            equal = 0",
            "    dv[0] = 1 if not equal else 0",
            "    dm[0] = 0 if not equal else (1 if has_x else 0)",
            "",
        ]

        # ── wide_cmp_lt: unsigned a < b ────────────────────────────────────────
        L += [
            "cdef inline void wide_cmp_lt(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n) noexcept nogil:",
            "    cdef int i, has_x = 0, j",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "    if has_x:",
            "        dv[0] = 0; dm[0] = 1",
            "        return",
            "    dv[0] = 0; dm[0] = 0",
            "    j = n - 1",
            "    while j >= 0:",
            "        if av[j] < bv[j]:",
            "            dv[0] = 1",
            "            return",
            "        if av[j] > bv[j]:",
            "            return",
            "        j -= 1",
            "",
        ]

        # ── wide_cmp_le: unsigned a <= b ───────────────────────────────────────
        L += [
            "cdef inline void wide_cmp_le(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n) noexcept nogil:",
            "    cdef int i, has_x = 0, j",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "    if has_x:",
            "        dv[0] = 0; dm[0] = 1",
            "        return",
            "    dv[0] = 1; dm[0] = 0",  # assume equal (≤ is True for equal)
            "    j = n - 1",
            "    while j >= 0:",
            "        if av[j] < bv[j]:",
            "            return",  # a < b → a <= b is True
            "        if av[j] > bv[j]:",
            "            dv[0] = 0",  # a > b → a <= b is False
            "            return",
            "        j -= 1",
            "",
        ]

        # ── wide_reduce_or ─────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_reduce_or(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n) noexcept nogil:",
            "    cdef int i, has_x = 0, any_one = 0",
            "    for i in range(n):",
            "        if av[i] & ~am[i]:",
            "            any_one = 1",
            "        if am[i] != 0:",
            "            has_x = 1",
            "    dv[0] = 1 if any_one else 0",
            "    dm[0] = 1 if (has_x and not any_one) else 0",
            "",
        ]

        # ── wide_reduce_and ────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_reduce_and(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n, int src_width) noexcept nogil:",
            "    cdef int i, has_x = 0, any_zero = 0, remaining_w",
            "    cdef unsigned long long tail_mask",
            "    for i in range(n):",
            "        remaining_w = src_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        if (~av[i] & ~am[i]) & tail_mask:",
            "            any_zero = 1",
            "        if am[i] & tail_mask:",
            "            has_x = 1",
            "    dv[0] = 0 if any_zero else (1 if not has_x else 0)",
            "    dm[0] = 1 if (has_x and not any_zero) else 0",
            "",
        ]

        # ── wide_reduce_xor ────────────────────────────────────────────────────
        L += [
            "cdef inline void wide_reduce_xor(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n, int src_width) noexcept nogil:",
            "    cdef int i, bit_count = 0, has_x = 0, remaining_w",
            "    cdef unsigned long long word, tail_mask",
            "    for i in range(n):",
            "        remaining_w = src_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        if am[i] & tail_mask:",
            "            has_x = 1",
            "            break",
            "        word = av[i] & tail_mask",
            "        while word:",
            "            word &= word - 1",
            "            bit_count += 1",
            "    dv[0] = 0 if has_x else (bit_count & 1)",
            "    dm[0] = 1 if has_x else 0",
            "",
        ]

        # ── wide_mux ───────────────────────────────────────────────────────────
        # cond_v/cond_m are scalar 1-bit condition (val and mask plane).
        # When cond is X, result[i] = X where a[i]!=b[i] or either is X,
        # and the agreed definite value where a[i]==b[i] and both are known.
        L += [
            "cdef inline void wide_mux(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long cond_v, unsigned long long cond_m,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef int i, remaining_w",
            "    cdef unsigned long long tail_mask, agree_known",
            # A known-1 bit anywhere in cond_v (i.e. outside cond_m) makes
            # the condition definitely true regardless of unrelated x/z bits
            # elsewhere (mirrors Value.reduce_or / TernaryOp in
            # sim/evaluator.py) -- checking `cond_m != 0` alone treated ANY
            # x/z bit as fully ambiguous (triggering the per-word merge
            # below) even when a known-1 bit elsewhere already determined
            # the outcome. Only `cond_m == 0` (fully defined, and since the
            # known-1 check above already failed, definitely zero) selects
            # `b` outright.
            # (The chosen branch's raw bits: a `?:` moves data, so a z
            # stays z. `wide_copy` clears val under the mask.)
            "    if (cond_v & ~cond_m) != 0:",
            "        for i in range(n):",
            "            tail_mask = _word_mask64(dst_width - i * 64)",
            "            dv[i] = av[i] & tail_mask",
            "            dm[i] = am[i] & tail_mask",
            "    elif cond_m == 0:",
            "        for i in range(n):",
            "            tail_mask = _word_mask64(dst_width - i * 64)",
            "            dv[i] = bv[i] & tail_mask",
            "            dm[i] = bm[i] & tail_mask",
            "    else:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            agree_known = ~am[i] & ~bm[i] & ~(av[i] ^ bv[i]) & tail_mask",
            # (a bit z in both branches stays z: sim.value.merge_xz; a junk
            # val bit under the mask, from operator code, is read as x
            # wherever z isn't expected)
            "            dv[i] = (av[i] & agree_known) | (av[i] & am[i] & bv[i] & bm[i] & tail_mask)",
            "            dm[i] = tail_mask & ~agree_known",
            "",
        ]

        # ── wide_logical_truth: 1-bit bool result for if-condition evaluation ──
        L += [
            "cdef inline void wide_logical_truth(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int n) noexcept nogil:",
            "    cdef int i, any_one = 0, has_x = 0",
            "    for i in range(n):",
            "        if av[i] & ~am[i]:",
            "            any_one = 1",
            "        if am[i] != 0:",
            "            has_x = 1",
            "    dv[0] = 1 if any_one else 0",
            "    dm[0] = 0 if (any_one or not has_x) else 1",
            "",
        ]

        # ── wide_replicate ─────────────────────────────────────────────────────
        # Tiles element (elem_width bits from av/am) count times into dv/dm.
        # Non-overlapping tile OR: uses simple |= since tiles don't overlap.
        L += [
            "cdef inline void wide_replicate(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    int count, int elem_width, int n, int dst_width) noexcept nogil:",
            "    cdef int k, bit_off, wshift, bshift, wi, src_wi, remaining_w",
            "    cdef unsigned long long tail_mask, sv, sm, sv_prev, sm_prev",
            "    for wi in range(n):",
            "        dv[wi] = 0",
            "        dm[wi] = 0",
            "    for k in range(count):",
            "        bit_off = k * elem_width",
            "        wshift = bit_off >> 6",
            "        bshift = bit_off & 63",
            "        sv_prev = 0; sm_prev = 0",
            "        for wi in range(n):",
            "            src_wi = wi - wshift",
            "            if src_wi < 0:",
            "                sv = 0; sm = 0",
            "            else:",
            "                sv = av[src_wi]; sm = am[src_wi]",
            "            if bshift == 0:",
            "                dv[wi] |= sv",
            "                dm[wi] |= sm",
            "            else:",
            "                dv[wi] |= (sv << bshift) | (sv_prev >> (64 - bshift))",
            "                dm[wi] |= (sm << bshift) | (sm_prev >> (64 - bshift))",
            "            sv_prev = sv; sm_prev = sm",
            "    for wi in range(n):",
            "        remaining_w = dst_width - wi * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[wi] &= tail_mask",
            "        dm[wi] &= tail_mask",
            "",
        ]

        # ── Phase 3: multiply, divide, signed comparisons ──────────────────────

        # ── _mulhi64: upper 64 bits of 64×64 unsigned multiply ────────────────
        # Works without __int128; uses 32-bit limb decomposition.
        L += [
            "cdef inline unsigned long long _mulhi64(",
            "        unsigned long long a, unsigned long long b) noexcept nogil:",
            "    cdef unsigned long long MASK32 = <unsigned long long>0xFFFFFFFF",
            "    cdef unsigned long long a0 = a & MASK32, a1 = a >> 32",
            "    cdef unsigned long long b0 = b & MASK32, b1 = b >> 32",
            "    cdef unsigned long long p0 = a0 * b0, p1 = a1 * b0",
            "    cdef unsigned long long p2 = a0 * b1, p3 = a1 * b1",
            "    cdef unsigned long long m = (p0 >> 32) + (p1 & MASK32) + (p2 & MASK32)",
            "    return p3 + (p1 >> 32) + (p2 >> 32) + (m >> 32)",
            "",
        ]

        # ── wide_mul: grade-school n-word × n-word multiply ───────────────────
        # Accumulates partial products into a 16-word temp (max 1024-bit inputs).
        # Carry is propagated word-by-word; result is truncated to dst_width.
        # x/z: any mask bit in either operand → all-x result.
        L += [
            "cdef inline void wide_mul(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef unsigned long long tmp[MAX_VALUE_WORDS + 2]",
            "    cdef int i, j, k, k2, remaining_w, has_x = 0, eff_n",
            "    cdef unsigned long long lo, hi, old, tail_mask",
            "    for i in range(n):",
            "        dv[i] = 0",
            "        dm[i] = 0",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "    if has_x:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dm[i] = tail_mask",
            "        return",
            # `n` is the CALLER's shared scratch-buffer word count --
            # `_dynamic_max_wide_words`, a per-MODULE running peak across
            # every wide-scratch use anywhere in the module -- not the
            # number of words this particular multiplication actually
            # needs. An unrelated sibling statement's own extreme width
            # (confirmed case: a triple-nested 3x replication of an
            # 80-bit ternary, `{3{{3{{3{(a0 ? a3 : a6)}}}}}}}`, whose own
            # true width is 2160 bits, needing 34 words) inflates `n` for
            # every OTHER wide primitive call in the same module too,
            # including a completely unrelated multiplication elsewhere
            # whose own `dst_width` only needs 1-2 words. Bailing out to
            # all-x whenever the INFLATED `n` exceeds `tmp`'s fixed
            # 16-word capacity (the previous fix's `n > 16` guard) is
            # correct for safety but silently wrong for correctness in
            # this common case -- the multiplication's OWN required word
            # count, derived from `dst_width` (product truncation is
            # residue-safe, so only the low `dst_width` bits of each
            # operand can affect the low `dst_width` bits of the result;
            # `op_width`/`prim_width` upstream already ensure operands
            # are correctly sized/extended before this point), is what
            # must be checked against 16, not the shared buffer size.
            # Confirmed against Icarus (cross-engine) for `(2 * a0)`
            # sharing a module with the 2160-bit sibling above: `n=34`
            # from the sibling's own scratch requirement previously
            # forced this trivial 96-bit multiply to bail out as all-x.
            "    eff_n = (dst_width + 63) // 64",
            "    if eff_n > n:",
            "        eff_n = n",
            "    if eff_n > MAX_VALUE_WORDS:",  # (sized for the design's widest value; was 16 words, so >1024-bit * / % read x)
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dm[i] = tail_mask",
            "        return",
            "    for i in range(eff_n):",
            "        tmp[i] = 0",
            "    for i in range(eff_n):",
            "        for j in range(eff_n):",
            "            k = i + j",
            "            if k >= eff_n:",
            "                break",
            "            lo = av[i] * bv[j]",
            "            hi = _mulhi64(av[i], bv[j])",
            "            old = tmp[k]",
            "            tmp[k] = old + lo",
            "            if tmp[k] < old:",
            "                k2 = k + 1",
            "                while k2 < eff_n:",
            "                    tmp[k2] += 1",
            "                    if tmp[k2] != 0:",
            "                        break",
            "                    k2 += 1",
            "            if k + 1 < eff_n and hi != 0:",
            "                old = tmp[k + 1]",
            "                tmp[k + 1] = old + hi",
            "                if tmp[k + 1] < old:",
            "                    k2 = k + 2",
            "                    while k2 < eff_n:",
            "                        tmp[k2] += 1",
            "                        if tmp[k2] != 0:",
            "                            break",
            "                        k2 += 1",
            "    for i in range(n):",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = (tmp[i] & tail_mask) if i < eff_n else 0",
            "",
        ]

        # ── wide_pow: IEEE 1364-2005 Table 5-6 power over wide words ──────────
        # Square-and-multiply via wide_mul, result truncated to dst_width
        # (mirrors sim/value.py's _verilog_pow; `**` wider than 64 bits used
        # to be unsupported). wide_pow_w takes the exponent as `e_n` words
        # (masked to its width; any width, so `x ** x[3:0]` and a >64-bit
        # exponent work), `e_neg` whether it is negative (signed operation,
        # sign bit set), `e_x` its x flag. wide_pow is the one-word form, `ev`
        # sign-extended when the operation (`sgn`) is signed.
        L += [
            "cdef inline void wide_pow_w(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *ev, int e_n, int e_neg, int e_x, int n, int dst_width) noexcept nogil:",
            "    cdef unsigned long long r[MAX_VALUE_WORDS + 2]",
            "    cdef unsigned long long b[MAX_VALUE_WORDS + 2]",
            "    cdef unsigned long long t[MAX_VALUE_WORDS + 2]",
            "    cdef unsigned long long z[MAX_VALUE_WORDS + 2]",
            "    cdef unsigned long long e, top",
            "    cdef int i, k, wi, hi, nw, has_x = e_x, is_zero = 1, is_one = 1, is_m1 = 1",
            "    nw = (dst_width + 63) // 64",
            "    if nw > n:",
            "        nw = n",
            "    for i in range(n):",
            "        dv[i] = 0",
            "        dm[i] = 0",
            "    for i in range(nw):",
            "        if am[i] & _word_mask64(dst_width - i * 64):",
            "            has_x = 1",
            "    if has_x or nw > MAX_VALUE_WORDS:",
            "        for i in range(nw):",
            "            dm[i] = _word_mask64(dst_width - i * 64)",
            "        return",
            "    for i in range(nw):",
            "        top = av[i] & _word_mask64(dst_width - i * 64)",
            "        if top != 0:",
            "            is_zero = 0",
            "        if top != (1 if i == 0 else 0):",
            "            is_one = 0",
            "        if top != _word_mask64(dst_width - i * 64):",
            "            is_m1 = 0",
            "    if e_neg:",
            "        if is_zero:",
            "            for i in range(nw):",
            "                dm[i] = _word_mask64(dst_width - i * 64)",
            "        elif is_one:",
            "            dv[0] = 1",
            "        elif is_m1:",
            "            if ev[0] & 1:",
            "                for i in range(nw):",
            "                    dv[i] = _word_mask64(dst_width - i * 64)",
            "            else:",
            "                dv[0] = 1",
            "        return",
            "    for i in range(nw):",
            "        r[i] = 0",
            "        z[i] = 0",
            "        b[i] = av[i] & _word_mask64(dst_width - i * 64)",
            "    r[0] = 1",
            "    hi = e_n - 1",
            "    while hi >= 0 and ev[hi] == 0:",
            "        hi -= 1",
            "    for wi in range(hi + 1):",
            "        e = ev[wi]",
            "        for k in range(64):",
            "            if wi == hi and e == 0:",
            "                break",
            "            if e & 1:",
            "                wide_mul(t, z, r, z, b, z, nw, dst_width)",
            "                for i in range(nw):",
            "                    r[i] = t[i]",
            "                    z[i] = 0",
            "            e >>= 1",
            "            if wi < hi or e:",
            "                wide_mul(t, z, b, z, b, z, nw, dst_width)",
            "                for i in range(nw):",
            "                    b[i] = t[i]",
            "                    z[i] = 0",
            "    for i in range(nw):",
            "        dv[i] = r[i]",
            "",
            "cdef inline void wide_pow(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    long long ev, int e_x, int sgn, int n, int dst_width) noexcept nogil:",
            "    cdef unsigned long long e1[1]",
            "    e1[0] = <unsigned long long>ev",
            "    wide_pow_w(dv, dm, av, am, e1, 1, 1 if (sgn and ev < 0) else 0, e_x, n, dst_width)",
            "",
        ]

        # ── wide_div: restoring bit-by-bit unsigned division ──────────────────
        # Computes floor(A / B); division by zero yields x.
        # x/z in either operand also yields x.
        L += [
            "cdef inline void wide_div(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef unsigned long long Rv[MAX_VALUE_WORDS + 2]",
            "    cdef int i, bit, wi, bs, ge, remaining_w, has_x = 0, b_zero = 1, eff_n",
            "    cdef unsigned long long borrow, old, tail_mask",
            "    for i in range(n):",
            "        dv[i] = 0",
            "        dm[i] = 0",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "        if bv[i] != 0:",
            "            b_zero = 0",
            "    if has_x or b_zero:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dm[i] = tail_mask",
            "        return",
            # `n` is the CALLER's shared per-module scratch-buffer word
            # count, not the number of words THIS division actually
            # needs -- see the identical `wide_mul`/`eff_n` fix and its
            # full rationale above (an unrelated sibling statement's own
            # extreme width inflates `n` for every wide primitive call in
            # the module, including a division whose own `dst_width` --
            # already widened to the full dividend width by the caller
            # for `/`/`%`'s non-residue-safe semantics -- only needs 1-2
            # words). `Rv` is a fixed 16-word buffer: both the "does this
            # fit" check AND every loop that shifts/compares/subtracts
            # across the remainder register must use `eff_n`, not `n` --
            # using `n` for those loops (as the previous `n > 16`-guarded
            # version did) still indexes `Rv[16..n-1]` out of bounds
            # whenever `eff_n <= 16 < n`.
            "    eff_n = (dst_width + 63) // 64",
            "    if eff_n > n:",
            "        eff_n = n",
            "    if eff_n > MAX_VALUE_WORDS:",  # (sized for the design's widest value; was 16 words, so >1024-bit * / % read x)
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dm[i] = tail_mask",
            "        return",
            "    for i in range(eff_n):",
            "        Rv[i] = 0",
            "    for bit in range(dst_width - 1, -1, -1):",
            "        wi = bit >> 6",
            "        bs = bit & 63",
            "        for i in range(eff_n - 1, 0, -1):",
            "            Rv[i] = (Rv[i] << 1) | (Rv[i - 1] >> 63)",
            "        Rv[0] = (Rv[0] << 1) | ((av[wi] >> bs) & 1)",
            "        ge = 1",
            "        for i in range(eff_n - 1, -1, -1):",
            "            if Rv[i] > bv[i]:",
            "                break",
            "            if Rv[i] < bv[i]:",
            "                ge = 0",
            "                break",
            "        if ge:",
            "            dv[wi] = dv[wi] | (<unsigned long long>1 << bs)",
            "            borrow = 0",
            "            for i in range(eff_n):",
            "                old = Rv[i]",
            "                Rv[i] = old - bv[i] - borrow",
            "                if borrow:",
            "                    borrow = 1 if old <= bv[i] else 0",
            "                else:",
            "                    borrow = 1 if old < bv[i] else 0",
            "    for i in range(n):",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] &= tail_mask",
            "",
        ]

        # ── wide_mod: restoring bit-by-bit unsigned modulo ────────────────────
        # Computes A mod B; modulo by zero yields x.
        L += [
            "cdef inline void wide_mod(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width) noexcept nogil:",
            "    cdef unsigned long long Rv[MAX_VALUE_WORDS + 2]",
            "    cdef int i, bit, wi, bs, ge, remaining_w, has_x = 0, b_zero = 1, eff_n",
            "    cdef unsigned long long borrow, old, tail_mask",
            "    for i in range(n):",
            "        dv[i] = 0",
            "        dm[i] = 0",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "        if bv[i] != 0:",
            "            b_zero = 0",
            "    if has_x or b_zero:",
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dm[i] = tail_mask",
            "        return",
            # See the identical `wide_div`/`eff_n` fix above.
            "    eff_n = (dst_width + 63) // 64",
            "    if eff_n > n:",
            "        eff_n = n",
            "    if eff_n > MAX_VALUE_WORDS:",  # (sized for the design's widest value; was 16 words, so >1024-bit * / % read x)
            "        for i in range(n):",
            "            remaining_w = dst_width - i * 64",
            "            tail_mask = _word_mask64(remaining_w)",
            "            dm[i] = tail_mask",
            "        return",
            "    for i in range(eff_n):",
            "        Rv[i] = 0",
            "    for bit in range(dst_width - 1, -1, -1):",
            "        wi = bit >> 6",
            "        bs = bit & 63",
            "        for i in range(eff_n - 1, 0, -1):",
            "            Rv[i] = (Rv[i] << 1) | (Rv[i - 1] >> 63)",
            "        Rv[0] = (Rv[0] << 1) | ((av[wi] >> bs) & 1)",
            "        ge = 1",
            "        for i in range(eff_n - 1, -1, -1):",
            "            if Rv[i] > bv[i]:",
            "                break",
            "            if Rv[i] < bv[i]:",
            "                ge = 0",
            "                break",
            "        if ge:",
            "            borrow = 0",
            "            for i in range(eff_n):",
            "                old = Rv[i]",
            "                Rv[i] = old - bv[i] - borrow",
            "                if borrow:",
            "                    borrow = 1 if old <= bv[i] else 0",
            "                else:",
            "                    borrow = 1 if old < bv[i] else 0",
            "    for i in range(n):",
            "        remaining_w = dst_width - i * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        dv[i] = (Rv[i] & tail_mask) if i < eff_n else 0",
            "",
        ]

        # ── wide_sdivmod: signed / and % (truncating toward zero) ─────────────
        # Divides the magnitudes with wide_div/wide_mod and negates the result
        # (the quotient when the signs differ, the remainder when the dividend
        # is negative). Signed wide / and % used to divide unsigned.
        L += [
            "cdef inline void wide_sdivmod(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int dst_width, int is_div) noexcept nogil:",
            "    cdef unsigned long long Av[MAX_VALUE_WORDS + 2]",
            "    cdef unsigned long long Bv[MAX_VALUE_WORDS + 2]",
            "    cdef unsigned long long Zm[MAX_VALUE_WORDS + 2]",
            "    cdef int i, a_neg, b_neg, eff_n, top",
            "    eff_n = (dst_width + 63) // 64",
            "    if eff_n > n:",
            "        eff_n = n",
            "    if eff_n > MAX_VALUE_WORDS:",
            "        for i in range(n):",
            "            dv[i] = 0",
            "            dm[i] = _word_mask64(dst_width - i * 64)",
            "        return",
            "    top = dst_width - 1",
            "    a_neg = <int>((av[top >> 6] >> (top & 63)) & 1)",
            "    b_neg = <int>((bv[top >> 6] >> (top & 63)) & 1)",
            "    for i in range(eff_n):",
            "        Av[i] = av[i] & _word_mask64(dst_width - i * 64)",
            "        Bv[i] = bv[i] & _word_mask64(dst_width - i * 64)",
            "        Zm[i] = 0",
            "    if a_neg:",
            "        wide_neg(Av, Zm, Av, Zm, eff_n, dst_width)",
            "    if b_neg:",
            "        wide_neg(Bv, Zm, Bv, Zm, eff_n, dst_width)",
            "    if is_div:",
            "        wide_div(dv, dm, Av, am, Bv, bm, eff_n, dst_width)",
            "    else:",
            "        wide_mod(dv, dm, Av, am, Bv, bm, eff_n, dst_width)",
            "    for i in range(eff_n, n):",
            "        dv[i] = 0",
            "        dm[i] = 0",
            "    for i in range(eff_n):",
            "        if dm[i] != 0:",
            "            return",
            "    if (is_div and a_neg != b_neg) or (not is_div and a_neg):",
            "        wide_neg(dv, dm, dv, dm, eff_n, dst_width)",
            "",
        ]

        # ── wide_cmp_lt_signed: signed a < b ──────────────────────────────────
        # Sign bit at position src_width-1. Same-sign case reduces to unsigned cmp.
        # Words are masked to src_width before comparing: callers (e.g. a
        # sign-extending loader filling scratch words out to the full buffer
        # size rather than just src_width) may leave bits above src_width set
        # in a way that isn't consistent between operands, which would corrupt
        # a raw word-magnitude comparison even though those bits are outside
        # the value both operands actually represent.
        L += [
            "cdef inline void wide_cmp_lt_signed(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int src_width) noexcept nogil:",
            "    cdef int i, has_x = 0, sign_word, sign_bit_idx, j, remaining_w",
            "    cdef unsigned long long a_sign, b_sign, tail_mask, aw, bw",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "    if has_x:",
            "        dv[0] = 0; dm[0] = 1",
            "        return",
            "    sign_word = (src_width - 1) >> 6",
            "    sign_bit_idx = (src_width - 1) & 63",
            "    a_sign = (av[sign_word] >> sign_bit_idx) & 1",
            "    b_sign = (bv[sign_word] >> sign_bit_idx) & 1",
            "    dv[0] = 0; dm[0] = 0",
            "    if a_sign != b_sign:",
            "        dv[0] = a_sign",
            "        return",
            "    j = n - 1",
            "    while j >= 0:",
            "        remaining_w = src_width - j * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        aw = av[j] & tail_mask",
            "        bw = bv[j] & tail_mask",
            "        if aw < bw:",
            "            dv[0] = 1",
            "            return",
            "        if aw > bw:",
            "            return",
            "        j -= 1",
            "",
        ]

        # ── wide_cmp_le_signed: signed a <= b ─────────────────────────────────
        # See wide_cmp_lt_signed above for why words are masked to src_width.
        L += [
            "cdef inline void wide_cmp_le_signed(",
            "    unsigned long long *dv, unsigned long long *dm,",
            "    unsigned long long *av, unsigned long long *am,",
            "    unsigned long long *bv, unsigned long long *bm,",
            "    int n, int src_width) noexcept nogil:",
            "    cdef int i, has_x = 0, sign_word, sign_bit_idx, j, remaining_w",
            "    cdef unsigned long long a_sign, b_sign, tail_mask, aw, bw",
            "    for i in range(n):",
            "        if am[i] != 0 or bm[i] != 0:",
            "            has_x = 1",
            "    if has_x:",
            "        dv[0] = 0; dm[0] = 1",
            "        return",
            "    sign_word = (src_width - 1) >> 6",
            "    sign_bit_idx = (src_width - 1) & 63",
            "    a_sign = (av[sign_word] >> sign_bit_idx) & 1",
            "    b_sign = (bv[sign_word] >> sign_bit_idx) & 1",
            "    dv[0] = 1; dm[0] = 0",
            "    if a_sign != b_sign:",
            "        dv[0] = a_sign",
            "        return",
            "    j = n - 1",
            "    while j >= 0:",
            "        remaining_w = src_width - j * 64",
            "        tail_mask = _word_mask64(remaining_w)",
            "        aw = av[j] & tail_mask",
            "        bw = bv[j] & tail_mask",
            "        if aw < bw:",
            "            return",
            "        if aw > bw:",
            "            dv[0] = 0",
            "            return",
            "        j -= 1",
            "",
        ]

        return "\n".join(L)

    def _gen_wide_adapters(self) -> str:
        """Emit load/store adapter functions that bridge SimCtx ↔ scratch arrays.

        These functions ARE SimCtx-aware.  They use the existing wide_val/
        wide_mask/wide_nba_val/wide_nba_mask arrays and preserve all dirty-flag
        and NBA-staging semantics.  Emitted only when the module has wide state.
        """
        if not self._module_has_wide_state():
            return ""

        L: list[str] = [
            "# ── Wide load/store adapters ────────────────────────────────────────────────",
            "# Bridge between SimCtx signal storage and scratch word-array pairs.",
            "",
        ]

        # ── wide_load_signal ───────────────────────────────────────────────────
        L += [
            "cdef inline void wide_load_signal(",
            "    SimCtx *c, int sid,",
            "    unsigned long long *dv, unsigned long long *dm, int n) noexcept nogil:",
            "    cdef int i, words = c.wide_words[sid]",
            "    cdef int off = c.wide_offset[sid]",
            "    if words > 0:",
            "        for i in range(n):",
            "            if i < words:",
            "                dv[i] = c.wide_val[off + i]",
            "                dm[i] = c.wide_mask[off + i]",
            "            else:",
            "                dv[i] = 0",
            "                dm[i] = 0",
            "    else:",
            # A narrow scalar signal's `c.val[sid]`/`c.mask[sid]` may hold
            # bits set beyond the signal's own declared width in internal
            # storage (e.g. a signed narrow value kept sign-extended
            # across the full `long long` word) -- this "zero-extend"
            # load must mask down to the signal's true width before
            # zero-filling the rest, or those stale high bits leak
            # through as if they'd been sign-extended despite the caller
            # explicitly asking for zero-extension. Confirmed against
            # Icarus (cross-engine) for `(a5[8] % (a0 | 1))` used as an
            # `if` condition: `div_mod_override` correctly requested a
            # zero-extending load of the signed 1-bit `a0`, but without
            # this mask its `c.val[sid]` still carried its 1-bit value
            # (1 == -1 in two's complement) sign-extended across the
            # whole word, silently reintroducing the very sign-extension
            # the override was meant to suppress.
            "        dv[0] = <unsigned long long>c.val[sid] & wmask(c.width[sid])",
            "        dm[0] = <unsigned long long>c.mask[sid] & wmask(c.width[sid])",
            "        for i in range(1, n):",
            "            dv[i] = 0",
            "            dm[i] = 0",
            "",
        ]

        # ── wide_load_signal_s ──────────────────────────────────────────────────
        # Sign-extending counterpart of wide_load_signal, for loading a
        # (possibly narrower) signed signal into a wider scratch buffer.
        # Mirrors _whole_assign_signal_s (templates/narrow_stage.pxi): the
        # source's own last (partial) word must be sign-extended in place,
        # not just words strictly beyond the source's own word count --
        # otherwise a source/dest pair that happens to span the same word
        # count despite different bit widths (e.g. 65 -> 80) silently
        # zero-fills instead of sign-extending.
        L += [
            "cdef inline void wide_load_signal_s(",
            "    SimCtx *c, int sid,",
            "    unsigned long long *dv, unsigned long long *dm, int n) noexcept nogil:",
            "    cdef int i, words = c.wide_words[sid]",
            "    cdef int off = c.wide_offset[sid]",
            "    cdef int sign_bit_local",
            "    cdef unsigned long long sign_word_v, sign_word_m, sign_fill, sign_fill_mask, src_tail_mask",
            "    if words > 0:",
            "        sign_bit_local = (c.width[sid] - 1) - ((words - 1) * 64)",
            "        sign_word_v = c.wide_val[off + words - 1]",
            "        sign_word_m = c.wide_mask[off + words - 1]",
            "    else:",
            "        sign_bit_local = c.width[sid] - 1",
            "        sign_word_v = <unsigned long long>c.val[sid]",
            "        sign_word_m = <unsigned long long>c.mask[sid]",
            "    if sign_word_m & (<unsigned long long>1 << sign_bit_local):",
            "        # Sign bit itself is x/z: every fill word/bit beyond the",
            "        # source's own width is indeterminate too, not defined 0",
            "        # (mirrors _whole_assign_signal_s / wide_sign_extend).",
            "        sign_fill = 0",
            "        sign_fill_mask = <unsigned long long>-1",
            "    elif sign_word_v & (<unsigned long long>1 << sign_bit_local):",
            "        sign_fill = <unsigned long long>-1",
            "        sign_fill_mask = 0",
            "    else:",
            "        sign_fill = 0",
            "        sign_fill_mask = 0",
            "    if words > 0:",
            "        for i in range(n):",
            "            if i < words - 1:",
            "                dv[i] = c.wide_val[off + i]",
            "                dm[i] = c.wide_mask[off + i]",
            "            elif i == words - 1:",
            "                src_tail_mask = _word_mask64(sign_bit_local + 1)",
            "                dv[i] = (c.wide_val[off + i] & src_tail_mask) | (sign_fill & ~src_tail_mask)",
            "                dm[i] = (c.wide_mask[off + i] & src_tail_mask) | (sign_fill_mask & ~src_tail_mask)",
            "            else:",
            "                dv[i] = sign_fill",
            "                dm[i] = sign_fill_mask",
            "    else:",
            "        # word 0 itself has bits beyond the source's own width",
            "        # (e.g. bits 16..63 for a 16-bit source) -- _sign_ext",
            "        # already fills those with the sign VALUE across the",
            "        # whole register, but the mask needs the same tail-mask",
            "        # treatment as the wide-source branch above so an x/z",
            "        # sign bit propagates there too, not just into words 1+.",
            "        src_tail_mask = _word_mask64(sign_bit_local + 1)",
            "        dv[0] = <unsigned long long>_sign_ext(c.val[sid], c.width[sid])",
            "        dm[0] = (<unsigned long long>c.mask[sid] & src_tail_mask) | (sign_fill_mask & ~src_tail_mask)",
            "        for i in range(1, n):",
            "            dv[i] = sign_fill",
            "            dm[i] = sign_fill_mask",
            "",
        ]

        # ── wide_store_signal ──────────────────────────────────────────────────
        # Blocking assign: write scratch → SimCtx, update dirty flag.
        # Mirrors val[sid]/mask[sid] from the low word of the wide array.
        L += [
            "cdef inline void wide_store_signal(",
            "    SimCtx *c, int sid,",
            "    unsigned long long *sv, unsigned long long *sm, int n) noexcept nogil:",
            "    cdef int i, words = c.wide_words[sid]",
            "    cdef int off = c.wide_offset[sid]",
            "    cdef int w = c.width[sid]",
            "    cdef unsigned long long tail_mask, sv_w, sm_w",
            "    cdef long long new_v, new_m",
            "    cdef int changed = 0",
            "    if words > 0:",
            "        for i in range(words):",
            "            tail_mask = _word_mask64(w - i * 64)",
            "            sv_w = sv[i] & tail_mask & ~sm[i]",
            "            sm_w = sm[i] & tail_mask",
            "            if sv_w != c.wide_val[off + i] or sm_w != c.wide_mask[off + i]:",
            "                c.wide_val[off + i] = sv_w",
            "                c.wide_mask[off + i] = sm_w",
            "                changed = 1",
            "        new_v = <long long>c.wide_val[off]",
            "        new_m = <long long>c.wide_mask[off]",
            "    else:",
            "        new_v = <long long>(sv[0] & <unsigned long long>wmask(w) & ~sm[0])",
            "        new_m = <long long>(sm[0] & <unsigned long long>wmask(w))",
            "    if new_v != c.val[sid] or new_m != c.mask[sid]:",
            "        c.val[sid] = new_v",
            "        c.mask[sid] = new_m",
            "        changed = 1",
            "    if changed:",
            "        mark_dirty(c, sid)",
            "",
        ]

        # ── wide_stage_signal ──────────────────────────────────────────────────
        # Non-blocking assign: write scratch → NBA staging buffers.
        L += [
            "cdef inline void wide_stage_signal(",
            "    SimCtx *c, int sid,",
            "    unsigned long long *sv, unsigned long long *sm, int n) noexcept nogil:",
            "    cdef int i, words = c.wide_words[sid]",
            "    cdef int off = c.wide_offset[sid]",
            "    cdef int w = c.width[sid]",
            "    cdef unsigned long long tail_mask",
            "    if words > 0:",
            "        for i in range(words):",
            "            tail_mask = _word_mask64(w - i * 64)",
            "            c.wide_nba_val[off + i]  = sv[i] & tail_mask & ~sm[i]",
            "            c.wide_nba_mask[off + i] = sm[i] & tail_mask",
            "        c.nba_val[sid]  = <long long>c.wide_nba_val[off]",
            "        c.nba_mask[sid] = <long long>c.wide_nba_mask[off]",
            "    else:",
            "        c.nba_val[sid]  = <long long>(sv[0] & <unsigned long long>wmask(w) & ~sm[0])",
            "        c.nba_mask[sid] = <long long>(sm[0] & <unsigned long long>wmask(w))",
            "    mark_nba(c, sid)",
            "    c.nba_pending   = 1",
            "",
        ]

        # ── wide_store_signal_raw / wide_stage_signal_raw (val kept under the mask: z) ──────────────────────────────────────────────────
        # Blocking assign: write scratch → SimCtx, update dirty flag.
        # Mirrors val[sid]/mask[sid] from the low word of the wide array.
        L += [
            "cdef inline void wide_store_signal_raw(",
            "    SimCtx *c, int sid,",
            "    unsigned long long *sv, unsigned long long *sm, int n) noexcept nogil:",
            "    cdef int i, words = c.wide_words[sid]",
            "    cdef int off = c.wide_offset[sid]",
            "    cdef int w = c.width[sid]",
            "    cdef unsigned long long tail_mask, sv_w, sm_w",
            "    cdef long long new_v, new_m",
            "    cdef int changed = 0",
            "    if words > 0:",
            "        for i in range(words):",
            "            tail_mask = _word_mask64(w - i * 64)",
            "            sv_w = sv[i] & tail_mask",
            "            sm_w = sm[i] & tail_mask",
            "            if sv_w != c.wide_val[off + i] or sm_w != c.wide_mask[off + i]:",
            "                c.wide_val[off + i] = sv_w",
            "                c.wide_mask[off + i] = sm_w",
            "                changed = 1",
            "        new_v = <long long>c.wide_val[off]",
            "        new_m = <long long>c.wide_mask[off]",
            "    else:",
            "        new_v = <long long>(sv[0] & <unsigned long long>wmask(w))",
            "        new_m = <long long>(sm[0] & <unsigned long long>wmask(w))",
            "    if new_v != c.val[sid] or new_m != c.mask[sid]:",
            "        c.val[sid] = new_v",
            "        c.mask[sid] = new_m",
            "        changed = 1",
            "    if changed:",
            "        mark_dirty(c, sid)",
            "",
        ]

        # ── wide_stage_signal ──────────────────────────────────────────────────
        # Non-blocking assign: write scratch → NBA staging buffers.
        L += [
            "cdef inline void wide_stage_signal_raw(",
            "    SimCtx *c, int sid,",
            "    unsigned long long *sv, unsigned long long *sm, int n) noexcept nogil:",
            "    cdef int i, words = c.wide_words[sid]",
            "    cdef int off = c.wide_offset[sid]",
            "    cdef int w = c.width[sid]",
            "    cdef unsigned long long tail_mask",
            "    if words > 0:",
            "        for i in range(words):",
            "            tail_mask = _word_mask64(w - i * 64)",
            "            c.wide_nba_val[off + i]  = sv[i] & tail_mask",
            "            c.wide_nba_mask[off + i] = sm[i] & tail_mask",
            "        c.nba_val[sid]  = <long long>c.wide_nba_val[off]",
            "        c.nba_mask[sid] = <long long>c.wide_nba_mask[off]",
            "    else:",
            "        c.nba_val[sid]  = <long long>(sv[0] & <unsigned long long>wmask(w))",
            "        c.nba_mask[sid] = <long long>(sm[0] & <unsigned long long>wmask(w))",
            "    mark_nba(c, sid)",
            "    c.nba_pending   = 1",
            "",
        ]

        return "\n".join(L)

    def _gen_wide_mem_helpers(self) -> str:
        lines: list[str] = []
        for mid in range(self._n_mems):
            elem_width, _depth = self._mem_info[mid]
            if elem_width <= _WORD_BITS:
                continue
            words = self._mem_words(mid)
            lines.extend(
                [
                    f"cdef inline unsigned long long _wmem{mid}_word_val(SimCtx *c, int addr, int word_index) noexcept nogil:",
                    f"    if 0 <= word_index < {words}:",
                    f"        return c.wide_mem_{mid}_val[addr * {words} + word_index]",
                    "    return 0",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_word_mask(SimCtx *c, int addr, int word_index) noexcept nogil:",
                    f"    if 0 <= word_index < {words}:",
                    f"        return c.wide_mem_{mid}_mask[addr * {words} + word_index]",
                    "    return 0",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_val_raw(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    "    cdef int src_word = lsb >> 6",
                    "    cdef int src_shift = lsb & 63",
                    f"    cdef unsigned long long lo_v = _wmem{mid}_word_val(c, addr, src_word)",
                    "    cdef unsigned long long hi_v",
                    "    if src_shift == 0:",
                    "        return lo_v",
                    f"    hi_v = _wmem{mid}_word_val(c, addr, src_word + 1)",
                    "    return (lo_v >> src_shift) | (hi_v << (64 - src_shift))",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_mask_raw(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    "    cdef int src_word = lsb >> 6",
                    "    cdef int src_shift = lsb & 63",
                    f"    cdef unsigned long long lo_m = _wmem{mid}_word_mask(c, addr, src_word)",
                    "    cdef unsigned long long hi_m",
                    "    if src_shift == 0:",
                    "        return lo_m",
                    f"    hi_m = _wmem{mid}_word_mask(c, addr, src_word + 1)",
                    "    return (lo_m >> src_shift) | (hi_m << (64 - src_shift))",
                    "",
                    # Pre-edge-snapshot variants -- mirror the plain accessors
                    # above but read wide_mem_{mid}_snap_val/snap_mask instead
                    # of the live wide_mem_{mid}_val/mask. Redirected into by
                    # _seq_body_to_sv_reads for reads of this memory from a
                    # sequential process that never blocking-writes it itself
                    # (see notes/developer/roadmap.md "Wide-signal pre-edge snapshot gap"
                    # -- a wide 2-D packed array port/wire is modeled as a
                    # memory, not a wide signal, and previously had no
                    # pre-edge snapshot at all, live-reading a value that a
                    # continuous assign (e.g. port propagation) could still be
                    # actively re-deriving within the same clock edge).
                    f"cdef inline unsigned long long _wmem{mid}_word_val_snap(SimCtx *c, int addr, int word_index) noexcept nogil:",
                    f"    if 0 <= word_index < {words}:",
                    f"        return c.wide_mem_{mid}_snap_val[addr * {words} + word_index]",
                    "    return 0",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_word_mask_snap(SimCtx *c, int addr, int word_index) noexcept nogil:",
                    f"    if 0 <= word_index < {words}:",
                    f"        return c.wide_mem_{mid}_snap_mask[addr * {words} + word_index]",
                    "    return 0",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_val_snap_raw(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    "    cdef int src_word = lsb >> 6",
                    "    cdef int src_shift = lsb & 63",
                    f"    cdef unsigned long long lo_v = _wmem{mid}_word_val_snap(c, addr, src_word)",
                    "    cdef unsigned long long hi_v",
                    "    if src_shift == 0:",
                    "        return lo_v",
                    f"    hi_v = _wmem{mid}_word_val_snap(c, addr, src_word + 1)",
                    "    return (lo_v >> src_shift) | (hi_v << (64 - src_shift))",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_mask_snap_raw(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    "    cdef int src_word = lsb >> 6",
                    "    cdef int src_shift = lsb & 63",
                    f"    cdef unsigned long long lo_m = _wmem{mid}_word_mask_snap(c, addr, src_word)",
                    "    cdef unsigned long long hi_m",
                    "    if src_shift == 0:",
                    "        return lo_m",
                    f"    hi_m = _wmem{mid}_word_mask_snap(c, addr, src_word + 1)",
                    "    return (lo_m >> src_shift) | (hi_m << (64 - src_shift))",
                    "",
                    # Bits outside the element read x (IEEE 1364 5.2.1); a
                    # negative or past-the-end position read 0 (or wrapped).
                    f"cdef inline unsigned long long _wmem{mid}_extract_val(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    f"    cdef unsigned long long oor = _oor_bits(MEM_{mid}_WIDTH, lsb)",
                    "    if oor == <unsigned long long>-1:",
                    "        return 0",
                    f"    return _wmem{mid}_extract_val_raw(c, addr, lsb) & ~oor",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_mask(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    f"    cdef unsigned long long oor = _oor_bits(MEM_{mid}_WIDTH, lsb)",
                    "    if oor == <unsigned long long>-1:",
                    "        return oor",
                    f"    return _wmem{mid}_extract_mask_raw(c, addr, lsb) | oor",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_val_snap(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    f"    cdef unsigned long long oor = _oor_bits(MEM_{mid}_WIDTH, lsb)",
                    "    if oor == <unsigned long long>-1:",
                    "        return 0",
                    f"    return _wmem{mid}_extract_val_snap_raw(c, addr, lsb) & ~oor",
                    "",
                    f"cdef inline unsigned long long _wmem{mid}_extract_mask_snap(SimCtx *c, int addr, int lsb) noexcept nogil:",
                    f"    cdef unsigned long long oor = _oor_bits(MEM_{mid}_WIDTH, lsb)",
                    "    if oor == <unsigned long long>-1:",
                    "        return oor",
                    f"    return _wmem{mid}_extract_mask_snap_raw(c, addr, lsb) | oor",
                    "",
                    f"cdef inline object _wmem{mid}_py_extract_val(SimCtx *c, int addr, int lsb, int width):",
                    "    cdef int i, chunk_lsb, chunk_w",
                    "    cdef object value = 0",
                    "    cdef unsigned long long word_val",
                    "    for i in range(((width + 63) >> 6) - 1, -1, -1):",
                    "        chunk_lsb = lsb + (i * 64)",
                    "        chunk_w = width - (i * 64)",
                    "        if chunk_w > 64:",
                    "            chunk_w = 64",
                    f"        word_val = _wmem{mid}_extract_val(c, addr, chunk_lsb) & _word_mask64(chunk_w)",
                    "        value = (value << chunk_w) | word_val",
                    "    return value & ((((<object>1) << width) - 1))",
                    "",
                    f"cdef inline object _wmem{mid}_py_extract_mask(SimCtx *c, int addr, int lsb, int width):",
                    "    cdef int i, chunk_lsb, chunk_w",
                    "    cdef object value = 0",
                    "    cdef unsigned long long word_mask",
                    "    for i in range(((width + 63) >> 6) - 1, -1, -1):",
                    "        chunk_lsb = lsb + (i * 64)",
                    "        chunk_w = width - (i * 64)",
                    "        if chunk_w > 64:",
                    "            chunk_w = 64",
                    f"        word_mask = _wmem{mid}_extract_mask(c, addr, chunk_lsb) & _word_mask64(chunk_w)",
                    "        value = (value << chunk_w) | word_mask",
                    "    return value & ((((<object>1) << width) - 1))",
                    "",
                    f"cdef inline void _wmem{mid}_stage_insert_signal_slice(SimCtx *c, int addr, int dst_lsb, int src_sid, int src_lsb, int src_width) noexcept nogil:",
                    "    cdef int start_word, end_word, word_index",
                    "    cdef int chunk_lsb, chunk_msb, chunk_w, src_shift, word_lsb",
                    "    cdef unsigned long long chunk_mask, chunk_val, chunk_rmask",
                    "    if src_width <= 0:",
                    "        return",
                    # Only the bits inside the element (an x base, _X_INDEX,
                    # writes none); this indexed past the memory arrays.
                    "    if dst_lsb < 0:",
                    "        if -dst_lsb >= src_width:",
                    "            return",
                    "        src_lsb -= dst_lsb",
                    "        src_width += dst_lsb",
                    "        dst_lsb = 0",
                    f"    if dst_lsb >= {elem_width}:",
                    "        return",
                    f"    if src_width > {elem_width} - dst_lsb:",
                    f"        src_width = {elem_width} - dst_lsb",
                    "    start_word = dst_lsb >> 6",
                    "    end_word = (dst_lsb + src_width - 1) >> 6",
                    "    for word_index in range(start_word, end_word + 1):",
                    "        chunk_lsb = dst_lsb if dst_lsb > word_index * 64 else word_index * 64",
                    "        chunk_msb = dst_lsb + src_width - 1",
                    "        if chunk_msb > ((word_index + 1) * 64) - 1:",
                    "            chunk_msb = ((word_index + 1) * 64) - 1",
                    "        chunk_w = chunk_msb - chunk_lsb + 1",
                    "        src_shift = chunk_lsb - dst_lsb",
                    "        word_lsb = chunk_lsb - (word_index * 64)",
                    "        chunk_mask = _word_mask64(chunk_w)",
                    "        chunk_val = _sig_extract_word_val(c, src_sid, src_lsb + src_shift) & chunk_mask",
                    "        chunk_rmask = _sig_extract_word_mask(c, src_sid, src_lsb + src_shift) & chunk_mask",
                    f"        c.nba_mem_range_mid[c.nba_mem_range_count] = {mid}",
                    f"        c.nba_mem_range_addr[c.nba_mem_range_count] = (addr * {words}) + word_index",
                    "        c.nba_mem_range_msb[c.nba_mem_range_count] = word_lsb + chunk_w - 1",
                    "        c.nba_mem_range_lsb[c.nba_mem_range_count] = word_lsb",
                    "        c.nba_mem_range_val[c.nba_mem_range_count] = <long long>chunk_val",
                    "        c.nba_mem_range_mask[c.nba_mem_range_count] = <long long>chunk_rmask",
                    "        _nba_mem_push(c)",
                    "    c.nba_pending = 1",
                    "",
                    # Pre-edge-snapshot twin of the helper above -- identical
                    # except for reading the NBA-staged slice's *signal*
                    # source via _sig_extract_word_val_sv/_mask_sv (sv[]/sm[]
                    # for narrow, wide_snap_val/mask for wide) instead of the
                    # live value. Selected at emission time
                    # (_emit_const_mem_range_write_lines) only when src_sid
                    # is known not to be blocking-written elsewhere in the
                    # same seq body (self._body_tainted_sids) -- see
                    # notes/developer/roadmap.md "Wide-signal pre-edge snapshot gap":
                    # confirmed real-world trigger is a mocked
                    # `xpm_fifo_sync`'s `mem[wr_addr] <= din;`, where `din`
                    # is a plain input port fed by a continuous assign from
                    # a memory-backed skid-buffer output (never tainted).
                    f"cdef inline void _wmem{mid}_stage_insert_signal_slice_sv(SimCtx *c, long long *sv, long long *sm, int addr, int dst_lsb, int src_sid, int src_lsb, int src_width) noexcept nogil:",
                    "    cdef int start_word, end_word, word_index",
                    "    cdef int chunk_lsb, chunk_msb, chunk_w, src_shift, word_lsb",
                    "    cdef unsigned long long chunk_mask, chunk_val, chunk_rmask",
                    "    if src_width <= 0:",
                    "        return",
                    # Only the bits inside the element (an x base, _X_INDEX,
                    # writes none); this indexed past the memory arrays.
                    "    if dst_lsb < 0:",
                    "        if -dst_lsb >= src_width:",
                    "            return",
                    "        src_lsb -= dst_lsb",
                    "        src_width += dst_lsb",
                    "        dst_lsb = 0",
                    f"    if dst_lsb >= {elem_width}:",
                    "        return",
                    f"    if src_width > {elem_width} - dst_lsb:",
                    f"        src_width = {elem_width} - dst_lsb",
                    "    start_word = dst_lsb >> 6",
                    "    end_word = (dst_lsb + src_width - 1) >> 6",
                    "    for word_index in range(start_word, end_word + 1):",
                    "        chunk_lsb = dst_lsb if dst_lsb > word_index * 64 else word_index * 64",
                    "        chunk_msb = dst_lsb + src_width - 1",
                    "        if chunk_msb > ((word_index + 1) * 64) - 1:",
                    "            chunk_msb = ((word_index + 1) * 64) - 1",
                    "        chunk_w = chunk_msb - chunk_lsb + 1",
                    "        src_shift = chunk_lsb - dst_lsb",
                    "        word_lsb = chunk_lsb - (word_index * 64)",
                    "        chunk_mask = _word_mask64(chunk_w)",
                    "        chunk_val = _sig_extract_word_val_sv(sv, sm, c, src_sid, src_lsb + src_shift) & chunk_mask",
                    "        chunk_rmask = _sig_extract_word_mask_sv(sm, c, src_sid, src_lsb + src_shift) & chunk_mask",
                    f"        c.nba_mem_range_mid[c.nba_mem_range_count] = {mid}",
                    f"        c.nba_mem_range_addr[c.nba_mem_range_count] = (addr * {words}) + word_index",
                    "        c.nba_mem_range_msb[c.nba_mem_range_count] = word_lsb + chunk_w - 1",
                    "        c.nba_mem_range_lsb[c.nba_mem_range_count] = word_lsb",
                    "        c.nba_mem_range_val[c.nba_mem_range_count] = <long long>chunk_val",
                    "        c.nba_mem_range_mask[c.nba_mem_range_count] = <long long>chunk_rmask",
                    "        _nba_mem_push(c)",
                    "    c.nba_pending = 1",
                    "",
                    f"cdef inline void _wmem{mid}_assign_insert_signal_slice(SimCtx *c, int addr, int dst_lsb, int src_sid, int src_lsb, int src_width, int marker_sid) noexcept nogil:",
                    "    cdef int start_word, end_word, word_index",
                    "    cdef int chunk_lsb, chunk_msb, chunk_w, src_shift, word_lsb",
                    "    cdef int word_addr",
                    "    cdef int changed = 0",
                    "    cdef unsigned long long chunk_mask, word_mask, chunk_val, chunk_rmask, new_val, new_mask",
                    "    if src_width <= 0:",
                    "        return",
                    # Only the bits inside the element (an x base, _X_INDEX,
                    # writes none); this indexed past the memory arrays.
                    "    if dst_lsb < 0:",
                    "        if -dst_lsb >= src_width:",
                    "            return",
                    "        src_lsb -= dst_lsb",
                    "        src_width += dst_lsb",
                    "        dst_lsb = 0",
                    f"    if dst_lsb >= {elem_width}:",
                    "        return",
                    f"    if src_width > {elem_width} - dst_lsb:",
                    f"        src_width = {elem_width} - dst_lsb",
                    "    start_word = dst_lsb >> 6",
                    "    end_word = (dst_lsb + src_width - 1) >> 6",
                    "    for word_index in range(start_word, end_word + 1):",
                    "        chunk_lsb = dst_lsb if dst_lsb > word_index * 64 else word_index * 64",
                    "        chunk_msb = dst_lsb + src_width - 1",
                    "        if chunk_msb > ((word_index + 1) * 64) - 1:",
                    "            chunk_msb = ((word_index + 1) * 64) - 1",
                    "        chunk_w = chunk_msb - chunk_lsb + 1",
                    "        src_shift = chunk_lsb - dst_lsb",
                    "        word_lsb = chunk_lsb - (word_index * 64)",
                    f"        word_addr = (addr * {words}) + word_index",
                    "        chunk_mask = _word_mask64(chunk_w)",
                    "        word_mask = chunk_mask << word_lsb",
                    "        chunk_val = _sig_extract_word_val(c, src_sid, src_lsb + src_shift) & chunk_mask",
                    "        chunk_rmask = _sig_extract_word_mask(c, src_sid, src_lsb + src_shift) & chunk_mask",
                    f"        new_val = ((c.wide_mem_{mid}_val[word_addr] & ~word_mask) | (((chunk_val & ~chunk_rmask) & chunk_mask) << word_lsb))",
                    f"        new_mask = ((c.wide_mem_{mid}_mask[word_addr] & ~word_mask) | ((chunk_rmask & chunk_mask) << word_lsb))",
                    f"        if c.wide_mem_{mid}_val[word_addr] != new_val or c.wide_mem_{mid}_mask[word_addr] != new_mask:",
                    f"            c.wide_mem_{mid}_val[word_addr] = new_val",
                    f"            c.wide_mem_{mid}_mask[word_addr] = new_mask",
                    "            changed = 1",
                    "    if changed:",
                    "        c.val[marker_sid] ^= 1",
                    "        mark_dirty(c, marker_sid)",
                    "",
                    # Insert up to 64 bits (word_v/word_m, bit 0 first) at
                    # element bit dst_lsb: the chunks of an arbitrary wide RHS
                    # computed into scratch (see _emit_wide_mem_range_insert_lines;
                    # a narrow or signed RHS of a >64-bit memory range write used
                    # to go through the narrow emitter -- garbage above bit 63).
                    f"cdef inline void _wmem{mid}_stage_insert_word(SimCtx *c, int addr, int dst_lsb, int width, unsigned long long word_v, unsigned long long word_m) noexcept nogil:",
                    "    cdef int bit, remaining, src_shift = 0, word_index, word_lsb, chunk",
                    "    cdef unsigned long long chunk_mask, cv, cm",
                    "    if dst_lsb < 0:",
                    "        if -dst_lsb >= width:",
                    "            return",
                    "        word_v >>= -dst_lsb",
                    "        word_m >>= -dst_lsb",
                    "        width += dst_lsb",
                    "        dst_lsb = 0",
                    f"    if width <= 0 or dst_lsb >= {elem_width}:",
                    "        return",
                    f"    if width > {elem_width} - dst_lsb:",
                    f"        width = {elem_width} - dst_lsb",
                    "    bit = dst_lsb",
                    "    remaining = width",
                    "    while remaining > 0:",
                    "        word_index = bit >> 6",
                    "        word_lsb = bit & 63",
                    "        chunk = remaining if remaining < 64 - word_lsb else 64 - word_lsb",
                    "        chunk_mask = _word_mask64(chunk)",
                    "        cv = (word_v >> src_shift) & chunk_mask",
                    "        cm = (word_m >> src_shift) & chunk_mask",
                    f"        c.nba_mem_range_mid[c.nba_mem_range_count] = {mid}",
                    f"        c.nba_mem_range_addr[c.nba_mem_range_count] = (addr * {words}) + word_index",
                    "        c.nba_mem_range_msb[c.nba_mem_range_count] = word_lsb + chunk - 1",
                    "        c.nba_mem_range_lsb[c.nba_mem_range_count] = word_lsb",
                    "        c.nba_mem_range_val[c.nba_mem_range_count] = <long long>(cv & ~cm)",
                    "        c.nba_mem_range_mask[c.nba_mem_range_count] = <long long>cm",
                    "        _nba_mem_push(c)",
                    "        bit += chunk",
                    "        src_shift += chunk",
                    "        remaining -= chunk",
                    "    c.nba_pending = 1",
                    "",
                    f"cdef inline int _wmem{mid}_assign_insert_word(SimCtx *c, int addr, int dst_lsb, int width, unsigned long long word_v, unsigned long long word_m) noexcept nogil:",
                    "    cdef int bit, remaining, src_shift = 0, word_index, word_lsb, chunk, word_addr, changed = 0",
                    "    cdef unsigned long long chunk_mask, word_mask, cv, cm, new_val, new_mask",
                    "    if dst_lsb < 0:",
                    "        if -dst_lsb >= width:",
                    "            return 0",
                    "        word_v >>= -dst_lsb",
                    "        word_m >>= -dst_lsb",
                    "        width += dst_lsb",
                    "        dst_lsb = 0",
                    f"    if width <= 0 or dst_lsb >= {elem_width}:",
                    "        return 0",
                    f"    if width > {elem_width} - dst_lsb:",
                    f"        width = {elem_width} - dst_lsb",
                    "    bit = dst_lsb",
                    "    remaining = width",
                    "    while remaining > 0:",
                    "        word_index = bit >> 6",
                    "        word_lsb = bit & 63",
                    "        chunk = remaining if remaining < 64 - word_lsb else 64 - word_lsb",
                    "        chunk_mask = _word_mask64(chunk)",
                    "        word_mask = chunk_mask << word_lsb",
                    "        cv = (word_v >> src_shift) & chunk_mask",
                    "        cm = (word_m >> src_shift) & chunk_mask",
                    f"        word_addr = (addr * {words}) + word_index",
                    f"        new_val = (c.wide_mem_{mid}_val[word_addr] & ~word_mask) | (((cv & ~cm) & chunk_mask) << word_lsb)",
                    f"        new_mask = (c.wide_mem_{mid}_mask[word_addr] & ~word_mask) | (cm << word_lsb)",
                    f"        if c.wide_mem_{mid}_val[word_addr] != new_val or c.wide_mem_{mid}_mask[word_addr] != new_mask:",
                    f"            c.wide_mem_{mid}_val[word_addr] = new_val",
                    f"            c.wide_mem_{mid}_mask[word_addr] = new_mask",
                    "            changed = 1",
                    "        bit += chunk",
                    "        src_shift += chunk",
                    "        remaining -= chunk",
                    "    return changed",
                    "",
                    f"cdef inline void wide_load_wmem{mid}(",
                    "    SimCtx *c, int addr,",
                    "    unsigned long long *dv, unsigned long long *dm, int n) noexcept nogil:",
                    "    cdef int i",
                    "    for i in range(n):",
                    f"        if i < {words}:",
                    f"            dv[i] = c.wide_mem_{mid}_val[addr * {words} + i]",
                    f"            dm[i] = c.wide_mem_{mid}_mask[addr * {words} + i]",
                    "        else:",
                    "            dv[i] = 0",
                    "            dm[i] = 0",
                    "",
                ]
            )
        return "\n".join(lines)
