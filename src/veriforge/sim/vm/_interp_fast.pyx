# cython: boundscheck=False, wraparound=False, cdivision=True, language_level=3
# cython: initializedcheck=False, nonecheck=False
"""Fast Cython bytecode interpreter for the VM simulation engine.

Operates on flat C arrays — no Python objects in the hot loop.
All 4-state logic is done inline with (val, mask, width) triples.
"""

# cm:8a1602
from libc.stdlib cimport calloc, malloc, free, realloc, qsort
from libc.stdlib cimport rand as c_rand
from libc.string cimport memcpy, memset

# ── Opcode constants (must match opcodes.py Op enum values) ──────────
# We duplicate them as C #defines so the switch compiles to a jump table.

DEF OP_LOAD_SIG       = 1
DEF OP_LOAD_CONST     = 2
DEF OP_STORE_SIG      = 3
DEF OP_NBA_SIG        = 4
DEF OP_STORE_BIT      = 5
DEF OP_NBA_BIT        = 6
DEF OP_STORE_RANGE    = 7
DEF OP_NBA_RANGE      = 8
DEF OP_RESIZE         = 9

DEF OP_ADD            = 10
DEF OP_SUB            = 11
DEF OP_MUL            = 12
DEF OP_DIV            = 13
DEF OP_MOD            = 14
DEF OP_POW            = 15

DEF OP_BIT_AND        = 16
DEF OP_BIT_OR         = 17
DEF OP_BIT_XOR        = 18
DEF OP_BIT_XNOR       = 19
DEF OP_BIT_NOT        = 20
DEF OP_SHL            = 21
DEF OP_SHR            = 22
DEF OP_ASHL           = 23
DEF OP_ASHR           = 24

DEF OP_CMP_EQ         = 25
DEF OP_CMP_NE         = 26
DEF OP_CMP_LT         = 27
DEF OP_CMP_LE         = 28
DEF OP_CMP_GT         = 29
DEF OP_CMP_GE         = 30
DEF OP_CMP_CASE_EQ    = 31
DEF OP_CMP_CASE_NE    = 32

DEF OP_LOG_AND        = 33
DEF OP_LOG_OR         = 34
DEF OP_LOG_NOT        = 35

DEF OP_NEG            = 36
DEF OP_UPLUS          = 37

DEF OP_RED_AND        = 38
DEF OP_RED_OR         = 39
DEF OP_RED_XOR        = 40
DEF OP_RED_NAND       = 41
DEF OP_RED_NOR        = 42
DEF OP_RED_XNOR       = 43

DEF OP_BIT_SELECT     = 44
DEF OP_RANGE_SELECT   = 45
DEF OP_PART_SEL_UP    = 46
DEF OP_PART_SEL_DOWN  = 47
DEF OP_CONCAT         = 48
DEF OP_REPLICATE      = 49

DEF OP_JUMP           = 50
DEF OP_JUMP_IF_ZERO   = 51
DEF OP_JUMP_IF_NONZERO = 52
DEF OP_DUP            = 53
DEF OP_POP            = 54
DEF OP_NOP            = 55

DEF OP_SYS_DISPLAY    = 56
DEF OP_SYS_FINISH     = 57
DEF OP_SYS_TIME       = 58

DEF OP_PROC_END       = 59

DEF OP_FUNC_CLOG2     = 60
DEF OP_CMP_CASEX      = 61
DEF OP_CMP_CASEZ      = 62

DEF OP_CMP_SLT        = 63
DEF OP_CMP_SLE        = 64
DEF OP_CMP_SGT        = 65
DEF OP_CMP_SGE        = 66

DEF OP_LOAD_MEM       = 67
DEF OP_STORE_MEM      = 68
DEF OP_NBA_MEM        = 69

DEF OP_STORE_MEM_RANGE = 70
DEF OP_NBA_MEM_RANGE   = 71

DEF OP_FUNC_RANDOM    = 72

DEF OP_SIGN_EXT       = 73

DEF OP_SYS_READMEM    = 74

DEF OP_TERNARY        = 75
DEF OP_SYS_MONITOR    = 76

DEF OP_SDIV           = 82
DEF OP_SMOD           = 83
DEF OP_SPOW           = 84

DEF OP_STREAM_REVERSE = 85
DEF OP_CLEAR_MASK     = 86
DEF OP_FUNC_REAL1     = 87
DEF OP_FUNC_REAL2     = 88
DEF OP_FUNC_IEEE_RANDOM = 89

include "../compiled/templates/real_ops.pxi"

DEF STACK_MAX         = 256
DEF NBA_MAX           = 1024
DEF NBA_MEM_MAX       = 64
DEF DISP_BUF_CAP      = 4096    # flat long long slots for display output

DEF WIDE_WORDS        = 8       # max 64-bit words per wide value (512-bit max)
# Raised from 6 (384 bits) to 8 (512 bits): the grammar-driven fuzzer found
# real streaming-concat expressions (three-ish ~128-bit operands summed
# together, e.g. `{<<{a, b, {c, c, d}}}`) whose combined pre-reversal width
# lands just over the old 384-bit cap (397/385 bits in the two fuzzer-found
# cases) despite every individual operand and the final destination both
# being comfortably narrow -- see notes/developer/roadmap.md and
# `sim/vm/compiler.py`'s `_VM_FAST_WIDE_WORDS` (must stay in sync with this
# value, and with `_WIDE_WORDS` in `sim/vm/vm_scheduler.py`) for the full
# story, including why this was raised a modest amount rather than a large
# one (a fixed per-wide-value allocation applied to every wide signal,
# constant, and stack slot in every vm-fast design, not just ones using
# streaming concatenation) and why exceeding even the new cap raises a
# clear NotImplementedError instead of silently corrupting.
DEF WIDE_NBA_MAX      = 64      # max wide NBA entries per delta cycle
DEF WIDE_PART_NBA_MAX = 64      # max wide partial (bit/range) NBA entries per delta cycle

# ── Wide signal support ──────────────────────────────────────────────
#
# Signals/constants with width > 64 are stored as a flat array of
# unsigned long long words (little-endian: word 0 = bits [63:0]).
# WideCtx bundles the pool pointers passed into _execute_core.

cdef struct WideCtx:
    # Signal wide-word pool (one entry per wide-signal word)
    unsigned long long *sig_val      # flat: sig_offset[sid] .. sig_offset[sid]+words-1
    unsigned long long *sig_mask
    int               *sig_offset    # [sig_count]: byte offset into pool; -1 = narrow

    # Constant wide-word pool
    unsigned long long *const_val
    unsigned long long *const_mask
    int               *const_offset  # [const_count]: byte offset into pool; -1 = narrow

    # Wide NBA output buffer (full-signal replace: OP_NBA_SIG on wide signals)
    int               *nba_sids      # [WIDE_NBA_MAX]
    unsigned long long *nba_val      # [WIDE_NBA_MAX * WIDE_WORDS]
    unsigned long long *nba_mask     # [WIDE_NBA_MAX * WIDE_WORDS]
    int               *nba_count     # pointer: current count
    int                nba_cap

    # Wide partial NBA buffer (read-modify-write at apply: OP_NBA_BIT/RANGE on wide signals)
    int               *nba_part_sids  # [WIDE_PART_NBA_MAX]
    int               *nba_part_lsb   # [WIDE_PART_NBA_MAX] starting bit position
    int               *nba_part_n     # [WIDE_PART_NBA_MAX] bit count
    unsigned long long *nba_part_val  # [WIDE_PART_NBA_MAX * WIDE_WORDS] value at aligned position
    unsigned long long *nba_part_mask # [WIDE_PART_NBA_MAX * WIDE_WORDS]
    int               *nba_part_count # pointer: current count
    int                nba_part_cap

# ── Wide helper: extract up to 64 bits from a multi-word value ──────

cdef inline long long _wide_extract(
    const unsigned long long *pool,
    int words,
    int lsb,
    int result_w,
) noexcept nogil:
    """Extract result_w bits starting at lsb from a WIDE_WORDS-word value."""
    cdef int word_lo = lsb >> 6
    cdef int bit_lo  = lsb & 63
    cdef unsigned long long lo, hi
    if word_lo >= words:
        return 0
    lo = pool[word_lo] >> bit_lo
    if bit_lo > 0 and word_lo + 1 < words:
        hi = pool[word_lo + 1] << (64 - bit_lo)
        lo |= hi
    if result_w < 64:
        lo &= (1ULL << result_w) - 1
    return <long long>lo

cdef inline unsigned long long _sel_window(const unsigned long long *src, int src_w, long long start, int nb) noexcept nogil:
    """*nb* (<= 64) bits of a *src_w*-bit value (WIDE_WORDS words) from bit
    *start*, which may be negative or past the end (those bits read 0)."""
    cdef unsigned long long v
    if nb <= 0 or start >= src_w or start <= -64:
        return 0
    if start < 0:
        if nb + start <= 0:
            return 0
        v = (<unsigned long long>_wide_extract(src, WIDE_WORDS, 0, <int>(nb + start))) << (-start)
    else:
        v = <unsigned long long>_wide_extract(src, WIDE_WORDS, <int>start, nb)
    if nb < 64:
        v &= (1ULL << nb) - 1
    return v


cdef inline unsigned long long _sel_oor(int src_w, long long start, int nb) noexcept nogil:
    """Bits of the *nb*-bit window at *start* outside a *src_w*-bit value."""
    cdef unsigned long long full = <unsigned long long>-1 if nb >= 64 else (1ULL << nb) - 1
    cdef unsigned long long m = 0
    if start >= src_w or start + nb <= 0:
        return full
    if start + nb > src_w:
        m |= full & ~((1ULL << (src_w - start)) - 1)
    if start < 0:
        m |= (1ULL << (-start)) - 1
    return m & full


cdef inline void _clip_mem_range(SVal *stack, int sp, SVal *msb, SVal *lsb, int w) noexcept nogil:
    """Clip a narrow memory-element range write [msb:lsb] to the element's
    *w* bits (out-of-range bits aren't written; a negative lsb drops the
    value's low bits). An empty range becomes [-1:0]-style no-op masks."""
    if lsb.val < 0:
        if lsb.val <= -64:
            stack[sp].val = 0
            stack[sp].mask = 0
        else:
            stack[sp].val = <long long>((<unsigned long long>stack[sp].val) >> (-lsb.val))
            stack[sp].mask = <long long>((<unsigned long long>stack[sp].mask) >> (-lsb.val))
        lsb.val = 0
    if msb.val >= w:
        msb.val = w - 1
    if msb.val < lsb.val or lsb.val >= w:
        # nothing in range: an empty bit mask
        msb.val = -1
        lsb.val = 0


cdef void _shr_slot(SVal *stack, int sp, unsigned long long *wv, unsigned long long *wm, int *wflag, int k) noexcept nogil:
    """Shift stack slot *sp* right by *k* bits (a range write starting below
    bit 0 drops the value's low bits)."""
    cdef int wi, ws, bs
    if k <= 0:
        return
    if wflag[sp]:
        ws = k >> 6
        bs = k & 63
        for wi in range(WIDE_WORDS):
            if wi + ws < WIDE_WORDS:
                wv[sp * WIDE_WORDS + wi] = wv[sp * WIDE_WORDS + wi + ws] >> bs
                wm[sp * WIDE_WORDS + wi] = wm[sp * WIDE_WORDS + wi + ws] >> bs
                if bs and wi + ws + 1 < WIDE_WORDS:
                    wv[sp * WIDE_WORDS + wi] |= wv[sp * WIDE_WORDS + wi + ws + 1] << (64 - bs)
                    wm[sp * WIDE_WORDS + wi] |= wm[sp * WIDE_WORDS + wi + ws + 1] << (64 - bs)
            else:
                wv[sp * WIDE_WORDS + wi] = 0
                wm[sp * WIDE_WORDS + wi] = 0
        stack[sp].val = <long long>wv[sp * WIDE_WORDS]
        stack[sp].mask = <long long>wm[sp * WIDE_WORDS]
    elif k >= 64:
        stack[sp].val = 0
        stack[sp].mask = 0
    else:
        stack[sp].val = <long long>((<unsigned long long>stack[sp].val) >> k)
        stack[sp].mask = <long long>((<unsigned long long>stack[sp].mask) >> k)


cdef void _select_into(
    SVal *stack, int sp, unsigned long long *wv, unsigned long long *wm, int *wflag,
    long long lsb, int w,
) noexcept nogil:
    """Replace stack slot *sp* (the target) with its *w*-bit select from bit
    *lsb*: bits outside the target read x (IEEE 1364 5.2.1). They used to
    read 0, a shift by 64 or more was undefined, and a negative *lsb* (a
    signed base) wasn't handled."""
    cdef unsigned long long sv[WIDE_WORDS]
    cdef unsigned long long sm[WIDE_WORDS]
    cdef unsigned long long rv, rm, oor
    cdef int wi, src_w = stack[sp].width, nwords
    if w > WIDE_WORDS * 64:
        w = WIDE_WORDS * 64
    if wflag[sp]:
        for wi in range(WIDE_WORDS):
            sv[wi] = wv[sp * WIDE_WORDS + wi]
            sm[wi] = wm[sp * WIDE_WORDS + wi]
    else:
        sv[0] = <unsigned long long>stack[sp].val & <unsigned long long>mask_for_width(src_w)
        sm[0] = <unsigned long long>stack[sp].mask & <unsigned long long>mask_for_width(src_w)
        for wi in range(1, WIDE_WORDS):
            sv[wi] = 0
            sm[wi] = 0
    if w > 64:
        nwords = (w + 63) >> 6
        for wi in range(WIDE_WORDS):
            if wi < nwords:
                oor = _sel_oor(src_w, lsb + wi * 64, 64 if w - wi * 64 >= 64 else w - wi * 64)
                wv[sp * WIDE_WORDS + wi] = _sel_window(sv, src_w, lsb + wi * 64, 64 if w - wi * 64 >= 64 else w - wi * 64) & ~oor
                wm[sp * WIDE_WORDS + wi] = _sel_window(sm, src_w, lsb + wi * 64, 64 if w - wi * 64 >= 64 else w - wi * 64) | oor
            else:
                wv[sp * WIDE_WORDS + wi] = 0
                wm[sp * WIDE_WORDS + wi] = 0
        wflag[sp] = 1
        stack[sp].val = <long long>wv[sp * WIDE_WORDS]
        stack[sp].mask = <long long>wm[sp * WIDE_WORDS]
    else:
        oor = _sel_oor(src_w, lsb, w)
        rv = _sel_window(sv, src_w, lsb, w) & ~oor
        rm = _sel_window(sm, src_w, lsb, w) | oor
        stack[sp].val = <long long>rv
        stack[sp].mask = <long long>rm
        wflag[sp] = 0
    stack[sp].width = w


cdef inline void _select_x(SVal *stack, int sp, unsigned long long *wv, unsigned long long *wm, int *wflag, int w) noexcept nogil:
    """Slot *sp* := *w* bits of x (a select with an x/z index)."""
    cdef int wi
    if w < 1:
        w = 1
    if w > 64:
        if w > WIDE_WORDS * 64:
            w = WIDE_WORDS * 64
        for wi in range(WIDE_WORDS):
            wv[sp * WIDE_WORDS + wi] = 0
            wm[sp * WIDE_WORDS + wi] = 0
        for wi in range((w + 63) >> 6):
            wm[sp * WIDE_WORDS + wi] = <unsigned long long>-1 if w - wi * 64 >= 64 else (1ULL << (w - wi * 64)) - 1
        wflag[sp] = 1
        stack[sp].val = 0
        stack[sp].mask = <long long>wm[sp * WIDE_WORDS]
    else:
        stack[sp].val = 0
        stack[sp].mask = mask_for_width(w)
        wflag[sp] = 0
    stack[sp].width = w


# ── Wide helper: insert up to 64 bits at a given bit offset ─────────

cdef inline long long _clog2_words(unsigned long long *v, int nwords) noexcept nogil:
    """$clog2 of the unsigned value in words *v* (least significant first):
    the bit length of v - 1, 0 for 0 and 1."""
    cdef int wi, b
    cdef long long top = -1
    cdef int lower = 0
    for wi in range(nwords - 1, -1, -1):
        if v[wi] == 0:
            continue
        if top < 0:
            b = 63
            while not ((v[wi] >> b) & 1):
                b -= 1
            top = wi * 64 + b
            if b > 0 and v[wi] & ((1ULL << b) - 1):
                lower = 1
                break
        else:
            lower = 1
            break
    if top <= 0:
        return 0
    return top + lower


cdef inline long long _clog2_word(unsigned long long v) noexcept nogil:
    return _clog2_words(&v, 1)


cdef inline void _wide_insert(
    unsigned long long *dst_v,
    unsigned long long *dst_m,
    int words,
    int bit_offset,
    unsigned long long val,
    unsigned long long mask,
    int val_w,
) noexcept nogil:
    """OR *val*/*mask* (val_w bits, val_w <= 64) into a `words`-word
    destination starting at *bit_offset*. Mirrors OP_CONCAT's inline
    narrow-part insert logic -- factored out here since OP_STREAM_REVERSE
    needs the identical operation applied once per re-chunked slice."""
    cdef int wrd_off = bit_offset >> 6
    cdef int bit_off = bit_offset & 63
    if val_w < 64:
        val &= (1ULL << val_w) - 1
        mask &= (1ULL << val_w) - 1
    if wrd_off >= words:
        return
    if bit_off == 0:
        dst_v[wrd_off] |= val
        dst_m[wrd_off] |= mask
    else:
        dst_v[wrd_off] |= val << bit_off
        dst_m[wrd_off] |= mask << bit_off
        if wrd_off + 1 < words:
            dst_v[wrd_off + 1] |= val >> (64 - bit_off)
            dst_m[wrd_off + 1] |= mask >> (64 - bit_off)

# ── Wide helper: copy words from pool-at-offset to local wide slot ───

cdef inline void _wide_load(
    unsigned long long *dst_v,
    unsigned long long *dst_m,
    const unsigned long long *pv,
    const unsigned long long *pm,
    int off, int words,
) noexcept nogil:
    cdef int j
    for j in range(words):
        dst_v[j] = pv[off + j]
        dst_m[j] = pm[off + j]
    for j in range(words, WIDE_WORDS):
        dst_v[j] = 0
        dst_m[j] = 0

# ── Wide helper: compare two WIDE_WORDS-word values ─────────────────

cdef inline bint _wide_eq(
    const unsigned long long *av,
    const unsigned long long *am,
    const unsigned long long *bv,
    const unsigned long long *bm,
    int words,
) noexcept nogil:
    cdef int j
    for j in range(words):
        if av[j] != bv[j] or am[j] != bm[j]:
            return 0
    return 1

# ── Inline helpers ───────────────────────────────────────────────────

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

cdef inline long long _ieee_random(long long seed, int next_seed) noexcept nogil:
    """`semantics.ieee_random` (IEEE 1364-2005 17.9.2 rtl_dist_uniform with
    32-bit longs): the value, or with *next_seed* the next seed, as 32 bits."""
    cdef unsigned long long low32 = <unsigned long long>4294967295
    cdef unsigned int us = <unsigned int>(<unsigned long long>seed & low32)
    cdef unsigned int mult = 69069
    cdef unsigned int one = 1
    cdef unsigned int exp_bits = 1065353216  # 0x3F800000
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


cdef inline long long mask_for_width(int w) noexcept nogil:
    if w >= 64:
        return <long long>(-1)   # all bits set
    return (1LL << w) - 1

cdef inline int popcount64(unsigned long long x) noexcept nogil:
    """Count set bits using Kernighan's method — O(popcount) iterations."""
    cdef int c = 0
    while x:
        x &= x - 1  # Clear lowest set bit
        c += 1
    return c

# ── Stack entry: val / mask / width ──────────────────────────────────

cdef struct SVal:
    long long val
    long long mask
    int       width

# ── NBA queue entry ──────────────────────────────────────────────────

cdef struct NBAEntry:
    int       sig_id
    long long val
    long long mask
    long long range_mask  # 0 = full-signal replace; non-zero = bit-range mask

cdef struct NBAMemEntry:
    int       mem_id
    int       addr
    long long val
    long long mask
    long long wbits   # element bits this NBA writes (all of them for a whole-element NBA)

# ── Result struct returned to Python ─────────────────────────────────

cdef struct ExecResult:
    int       status         # 0 = ok, 1 = finish, 2 = error
    int       nba_count
    int       dirty_count


# ── Delta-loop context struct ────────────────────────────────────────

cdef struct DeltaCtx:
    # Signal storage
    long long *sig_val
    long long *sig_mask
    int       *sig_width
    int        sig_count
    # Constant pool
    long long *const_val
    long long *const_mask
    int       *const_width
    int        const_count
    # Programs (flattened)
    int       *all_ops
    int       *all_a1
    int       *prog_offset
    int       *prog_length
    # Sensitivity CSR: sig → proc indices
    int       *sens_offset
    int       *sens_procs
    # Process type flags
    char      *proc_is_combo
    char      *proc_starts    # [n_procs] a combinational proc run at time 0 (always_comb/always_latch)
    char      *proc_is_seq
    # Continuous assigns
    int       *cont_indices
    int        cont_count
    int       *cont_sens_offset
    int       *cont_sens_sigs
    int       *cont_rev_offset   # signal → continuous-assignment indices
    int       *cont_rev_indices
    char      *cont_ready        # deduplicate current-pass candidates
    int       *cont_work         # candidate indices, sorted before execution
    int       *cont_topo_rank    # declaration index → dependency rank
    int       *cont_topo_procs   # dependency rank → process ID
    int        cont_topo_depth   # zero disables dependency scheduling
    unsigned long long *cont_topo_words
    unsigned long long *cont_topo_groups
    int        cont_topo_group_count
    # Edge info CSR: proc → (sig_id, edge_type)
    int       *edge_offset
    int       *edge_sigs
    int       *edge_types
    # Snapshot for edge detection
    long long *snap_val
    long long *snap_mask
    # Per-timestep state
    char      *seq_fired
    # Working buffers
    char      *is_changed
    int       *own_pid        # [sig_count] the combinational proc whose own write alone changed it this delta, else -1
    int        proc_count
    int        all_combos_first  # trigger every combinational proc in the first delta (a bootstrap)
    char      *is_work        # current-pass CA input sigs (zeroed between passes)
    int       *changed_buf
    int        changed_cap     # current allocated capacity of changed_buf (grows via realloc)
    char      *trig_flag
    int       *triggered_buf
    NBAEntry  *nba_buf
    int        nba_cap
    int       *dirty_buf
    int        dirty_cap
    unsigned char *dirty_mark  # [sig_count]: sid already in dirty_buf (all 0 between calls)
    int        delta_limit
    long long  sim_time
    # Memory NBA buffer
    NBAMemEntry *nba_mem_buf
    int        nba_mem_cap
    # Display output buffer (flat long long array, grown on demand: a
    # process may print any number of lines within one delta)
    long long **disp_buf
    int       *disp_pos       # pointer to current write position
    int       *disp_cap
    # Memory arrays (flat storage)
    long long *mem_val
    long long *mem_mask
    int       *mem_elem_width  # element width for each mem_id
    int       *mem_depth       # depth for each mem_id
    int       *mem_base        # base offset into mem_val/mem_mask for each mem_id
    int        mem_count        # number of memories
    WideCtx    wctx             # wide signal pool pointers (zero-init = no wide signals)
    # NBA hold (`run_delta_loop(hold_nba=True)`): the loop settles without
    # applying NBAs, which stay queued for the next call; held_nba_count /
    # held_nba_mem_count carry the narrow and memory queue lengths in and out.
    int        nba_hold
    int        held_nba_count
    int        held_nba_mem_count
    # seq_only (with nba_hold): fire only the clocked processes the changed
    # set triggers, then return, the changed set kept (p_changed_count) with
    # their writes for the next call -- see run_delta_loop.
    int        seq_only
    # nba_only: apply the queued (held) NBAs, propagate them through the
    # continuous assigns, and return, the changed set kept as for seq_only.
    int        nba_only


# ── Wide arithmetic helpers (require GIL; called via `with gil:`) ────

cdef void _wide_mul_py(
    unsigned long long *dst_v, unsigned long long *dst_m,
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
    int dst_width,
) noexcept:
    cdef object a_py, b_py, result_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
    else:
        a_py = (<object>(<unsigned long long>a_narrow)) & (((<object>1) << a_width) - 1)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
    else:
        b_py = (<object>(<unsigned long long>b_narrow)) & (((<object>1) << b_width) - 1)
    result_py = (a_py * b_py) & (((<object>1) << dst_width) - 1)
    for wi in range(WIDE_WORDS):
        dst_v[wi] = <unsigned long long>((result_py >> (wi * 64)) & <object>0xFFFFFFFFFFFFFFFF)
        dst_m[wi] = 0


cdef void _wide_div_py(
    unsigned long long *dst_v, unsigned long long *dst_m,
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
) noexcept:
    cdef object a_py, b_py, result_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
    else:
        a_py = (<object>(<unsigned long long>a_narrow)) & (((<object>1) << a_width) - 1)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
    else:
        b_py = (<object>(<unsigned long long>b_narrow)) & (((<object>1) << b_width) - 1)
    result_py = a_py // b_py
    for wi in range(WIDE_WORDS):
        dst_v[wi] = <unsigned long long>((result_py >> (wi * 64)) & <object>0xFFFFFFFFFFFFFFFF)
        dst_m[wi] = 0


cdef void _wide_mod_py(
    unsigned long long *dst_v, unsigned long long *dst_m,
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
) noexcept:
    cdef object a_py, b_py, result_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
    else:
        a_py = (<object>(<unsigned long long>a_narrow)) & (((<object>1) << a_width) - 1)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
    else:
        b_py = (<object>(<unsigned long long>b_narrow)) & (((<object>1) << b_width) - 1)
    result_py = a_py % b_py
    for wi in range(WIDE_WORDS):
        dst_v[wi] = <unsigned long long>((result_py >> (wi * 64)) & <object>0xFFFFFFFFFFFFFFFF)
        dst_m[wi] = 0


cdef void _wide_sdivmod_py(
    unsigned long long *dst_v, unsigned long long *dst_m,
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
    int width, int is_div,
) noexcept:
    # Signed `/` and `%` wider than 64 bits (truncating toward zero; the
    # remainder takes the dividend's sign). OP_SDIV used to divide the empty
    # narrow fields of wide operands: a SIGFPE, or a wrong value.
    cdef object a_py, b_py, q_py, result_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
    else:
        a_py = <object>(<unsigned long long>a_narrow)
    a_py = a_py & (((<object>1) << a_width) - 1)
    if (a_py >> (a_width - 1)) & 1:
        a_py = a_py - ((<object>1) << a_width)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
    else:
        b_py = <object>(<unsigned long long>b_narrow)
    b_py = b_py & (((<object>1) << b_width) - 1)
    if (b_py >> (b_width - 1)) & 1:
        b_py = b_py - ((<object>1) << b_width)
    q_py = abs(a_py) // abs(b_py)
    if (a_py < 0) != (b_py < 0):
        q_py = -q_py
    result_py = q_py if is_div else a_py - q_py * b_py
    result_py = result_py & (((<object>1) << width) - 1)
    for wi in range(WIDE_WORDS):
        dst_v[wi] = <unsigned long long>((result_py >> (wi * 64)) & <object>0xFFFFFFFFFFFFFFFF)
        dst_m[wi] = 0


cdef int _wide_signed_cmp_py(
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
    int op_code,
) noexcept:
    cdef object a_py, b_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
        if a_py >> (a_width - 1):
            a_py = a_py - ((<object>1) << a_width)
    else:
        a_py = <object>a_narrow
        if a_width > 0 and a_width < 64 and (a_narrow >> (a_width - 1)) & 1:
            a_py = a_narrow - (<long long>1 << a_width)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
        if b_py >> (b_width - 1):
            b_py = b_py - ((<object>1) << b_width)
    else:
        b_py = <object>b_narrow
        if b_width > 0 and b_width < 64 and (b_narrow >> (b_width - 1)) & 1:
            b_py = b_narrow - (<long long>1 << b_width)
    if op_code == 63:
        return 1 if a_py < b_py else 0
    elif op_code == 64:
        return 1 if a_py <= b_py else 0
    elif op_code == 65:
        return 1 if a_py > b_py else 0
    else:
        return 1 if a_py >= b_py else 0


cdef int _wide_unsigned_cmp_py(
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
    int op_code,
) noexcept:
    cdef object a_py, b_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
    else:
        a_py = (<object>(<unsigned long long>a_narrow)) & (((<object>1) << a_width) - 1)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
    else:
        b_py = (<object>(<unsigned long long>b_narrow)) & (((<object>1) << b_width) - 1)
    if op_code == 27:
        return 1 if a_py < b_py else 0
    elif op_code == 28:
        return 1 if a_py <= b_py else 0
    elif op_code == 29:
        return 1 if a_py > b_py else 0
    else:
        return 1 if a_py >= b_py else 0


cdef void _wide_pow_py(
    unsigned long long *dst_v, unsigned long long *dst_m,
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
) noexcept:
    """Unsigned wide `**`: dst = a_py ** b_py, truncated to WIDE_WORDS words.

    Mirrors `_wide_mul_py`'s exact structure/aliasing discipline (`dst_v`
    may alias `a_v` -- every read happens before any write). Uses
    Python's three-argument `pow` (O(log n) repeated squaring, like the
    narrow path's `_upow64`). `dst_m` is always 0: an unsigned
    power of two fully-defined operands is always fully defined (unlike
    the signed case's `0 ** negative` special value -- see
    `_wide_spow_py`).
    """
    cdef object a_py, b_py, result_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
    else:
        a_py = (<object>(<unsigned long long>a_narrow)) & (((<object>1) << a_width) - 1)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
    else:
        b_py = (<object>(<unsigned long long>b_narrow)) & (((<object>1) << b_width) - 1)
    # The base's width (IEEE 1364 Table 5-22): it wasn't truncated, so the
    # bits above it leaked into a wider context (and `a ** b` in full could
    # be huge).
    result_py = pow(a_py, b_py, (<object>1) << a_width)
    for wi in range(WIDE_WORDS):
        dst_v[wi] = <unsigned long long>((result_py >> (wi * 64)) & <object>0xFFFFFFFFFFFFFFFF)
        dst_m[wi] = 0


cdef void _wide_spow_py(
    unsigned long long *dst_v, unsigned long long *dst_m,
    unsigned long long *a_v, int a_width, int a_is_wide, long long a_narrow,
    unsigned long long *b_v, int b_width, int b_is_wide, long long b_narrow,
) noexcept:
    """Signed wide `**`: IEEE 1364-2005 Table 5-6 special values,
    wide-operand-aware. Mirrors OP_SPOW's narrow-path logic (see its own
    comment in `_execute_core`) exactly, just with arbitrary-precision
    Python ints standing in for the narrow path's `long long` sa/sb, and
    the caller applying the final `a_width`-bit mask (via
    `_wm_mask_to_width`, mirroring the narrow path's `& wmask`) instead
    of doing it here.

    `a_py == 0 and b_py < 0` is the table's one genuinely-undefined
    (`'bx`) cell -- signaled by writing all-1s into `dst_m` directly
    (the caller still trims it to `a_width` via `_wm_mask_to_width`,
    exactly like the all-x branch already does for x-contaminated
    operands) rather than a return value, since every other `_wide_*_py`
    helper in this file is `void` and this keeps the calling convention
    uniform.
    """
    cdef object a_py, b_py, result_py
    cdef int wi
    if a_is_wide:
        a_py = <object>0
        for wi in range(WIDE_WORDS):
            a_py = a_py | ((<object>a_v[wi]) << (wi * 64))
        a_py = a_py & (((<object>1) << a_width) - 1)
        if a_py >> (a_width - 1):
            a_py = a_py - ((<object>1) << a_width)
    else:
        a_py = <object>a_narrow
        if a_width > 0 and a_width < 64 and (a_narrow >> (a_width - 1)) & 1:
            a_py = a_narrow - (<long long>1 << a_width)
    if b_is_wide:
        b_py = <object>0
        for wi in range(WIDE_WORDS):
            b_py = b_py | ((<object>b_v[wi]) << (wi * 64))
        b_py = b_py & (((<object>1) << b_width) - 1)
        if b_py >> (b_width - 1):
            b_py = b_py - ((<object>1) << b_width)
    else:
        b_py = <object>b_narrow
        if b_width > 0 and b_width < 64 and (b_narrow >> (b_width - 1)) & 1:
            b_py = b_narrow - (<long long>1 << b_width)
    if b_py == 0:
        result_py = <object>1
    elif b_py > 0:
        result_py = pow(a_py, b_py, (<object>1) << a_width)
    elif a_py == 0:
        # 0 ** negative -- the table's one genuinely-undefined cell.
        for wi in range(WIDE_WORDS):
            dst_m[wi] = <unsigned long long>(-1)
        return
    elif a_py == 1:
        result_py = <object>1
    elif a_py == -1:
        result_py = <object>(-1) if (b_py & 1) else <object>1
    else:
        # |base| > 1, negative exponent -- true rational result has
        # magnitude < 1, truncated toward zero (mirrors the narrow
        # path's already-documented `2 ** -1 == 0` example).
        result_py = <object>0
    result_py = result_py & (((<object>1) << a_width) - 1)  # (a negative result filled every word)
    for wi in range(WIDE_WORDS):
        dst_v[wi] = <unsigned long long>((result_py >> (wi * 64)) & <object>0xFFFFFFFFFFFFFFFF)
        dst_m[wi] = 0


cdef void _wm_mask_to_width(unsigned long long *wm_base, int w) noexcept nogil:
    """Clear bits in wm_base[] that lie above bit position w-1."""
    cdef int wsp = w >> 6
    cdef int bit_in_word = w & 63
    cdef int wi
    if bit_in_word > 0 and wsp < WIDE_WORDS:
        wm_base[wsp] = (<unsigned long long>1 << bit_in_word) - 1
        for wi in range(wsp + 1, WIDE_WORDS):
            wm_base[wi] = 0
    else:
        for wi in range(wsp, WIDE_WORDS):
            wm_base[wi] = 0


# ── The core execution function ──────────────────────────────────────

cdef inline int _disp_push(
    long long **bufp, int idx, int *capp, int fmt_id, int n, int is_monitor,
    SVal *stack, int base, int *wflag, unsigned long long *wv, unsigned long long *wm,
) noexcept nogil:
    """Append one display event for the *n* stack slots from *base*:
    (fmt_id, n, is_monitor), then (val, mask, width) per argument -- or, for
    a wide one, (0, 0, -width) followed by its WIDE_WORDS value words and
    WIDE_WORDS mask words (wide arguments used to print their narrow
    slot, 0). The buffer grows as needed. Returns the new index, or -1
    when out of memory."""
    cdef int need = 3
    cdef int i, j, s, k, cap
    cdef long long *buf
    for i in range(n):
        need += 3 + (2 * WIDE_WORDS if wflag[base + i] else 0)
    if idx + need > capp[0]:
        cap = capp[0] * 2 if capp[0] > 0 else DISP_BUF_CAP
        if cap < idx + need:
            cap = idx + need
        buf = <long long *>realloc(bufp[0], <size_t>cap * sizeof(long long))
        if buf == NULL:
            return -1
        bufp[0] = buf
        capp[0] = cap
    buf = bufp[0]
    buf[idx] = fmt_id
    buf[idx + 1] = n
    buf[idx + 2] = is_monitor
    k = idx + 3
    for i in range(n):
        s = base + i
        if wflag[s]:
            buf[k] = 0
            buf[k + 1] = 0
            buf[k + 2] = -stack[s].width
            k += 3
            for j in range(WIDE_WORDS):
                buf[k + j] = <long long>wv[s * WIDE_WORDS + j]
                buf[k + WIDE_WORDS + j] = <long long>wm[s * WIDE_WORDS + j]
            k += 2 * WIDE_WORDS
        else:
            buf[k] = stack[s].val
            buf[k + 1] = stack[s].mask
            buf[k + 2] = stack[s].width
            k += 3
    return k


cdef int _execute_core(
    # Program
    const int *prog_ops,       # opcode array
    const int *prog_a1,        # arg1 array
    int        prog_len,
    # Signal storage (in/out)
    long long *sig_val,
    long long *sig_mask,
    const int *sig_width,
    int        sig_count,
    # Constant pool
    const long long *const_val,
    const long long *const_mask,
    const int       *const_width,
    int        const_count,
    # NBA output buffer
    NBAEntry  *nba_buf,
    int       *nba_count,      # in: max, out: actual
    # Dirty set output (signal IDs changed by blocking assigns), each listed
    # once: *dirty_mark* (one byte per signal, all 0 on entry) flags the ones
    # already listed; the caller clears those flags. A loop rewriting a few
    # signals used to fill the list (one entry per write) and drop the rest,
    # so a later write's dependents (a port connection, say) never ran.
    int       *dirty_buf,
    int       *dirty_count,
    unsigned char *dirty_mark,
    # Simulation time
    long long  sim_time,
    # Memory arrays (optional, NULL if no memories)
    long long *mem_val,
    long long *mem_mask,
    const int *mem_elem_width,
    const int *mem_depth,
    const int *mem_base,
    int        mem_count,
    # Memory NBA buffer (optional, NULL to apply immediately)
    NBAMemEntry *nba_mem_buf,
    int       *nba_mem_count,     # in: max, out: actual (NULL if nba_mem_buf is NULL)
    # Display output buffer (optional, NULL to discard)
    # Layout per event: [fmt_id, n_args, is_monitor, v0, m0, w0, v1, m1, w1, ...]
    long long **disp_buf,         # in/out: display buffer (may be grown)
    int       *disp_pos,          # in/out: current write position
    int       *disp_cap,          # in/out: capacity of *disp_buf
    # Wide signal context (NULL-safe: pass NULL if design has no wide signals)
    WideCtx   *wctx,
) noexcept nogil:
    """Execute bytecode. Returns 0=ok, 1=finish, 2=error. The program
    must not need more than STACK_MAX stack slots (the VM scheduler
    checks, see compiler.max_stack_depth)."""

    cdef SVal stack[STACK_MAX]
    cdef int sp = 0                     # stack pointer (next free slot)

    # Wide stack: parallel arrays indexed by stack slot (0..STACK_MAX-1).
    # wflag[i]=1 means stack[i] holds a wide value; the words are in
    # wv[i*WIDE_WORDS .. (i+1)*WIDE_WORDS-1] (and wm for mask).
    cdef unsigned long long wv[STACK_MAX * WIDE_WORDS]
    cdef unsigned long long wm[STACK_MAX * WIDE_WORDS]
    cdef int wflag[STACK_MAX]
    cdef int wi     # loop index for wide word loops
    cdef unsigned long long wtmp
    cdef unsigned long long ashr_sign_m  # OP_ASHR: sign bit's mask (1 = sign unknown)
    cdef unsigned long long ashr_shifted_v, ashr_shifted_m, ashr_fill_bits, ashr_fill_v  # OP_ASHR narrow path
    cdef unsigned long long sx_sign_v, sx_sign_m, sx_fill_v, sx_fill_m, sx_fill_mask, sx_tail_mask  # OP_SIGN_EXT wide path
    cdef int sx_fill_start_word, sx_fill_bit_in_word, sx_tail_word, sx_tail_bit
    cdef int sr_pos, sr_lo, sr_cw, sr_out_pos  # OP_STREAM_REVERSE
    cdef unsigned long long sr_chunk_v, sr_chunk_m  # OP_STREAM_REVERSE

    cdef int pc = 0
    cdef int op, arg1
    cdef long long wmask

    # Temporaries
    cdef SVal a, b, t
    cdef long long new_val, new_mask
    cdef long long sa, sb
    cdef int w, i, n
    cdef long long result_val, result_mask
    cdef int result_width
    cdef int mid, marker_sid
    cdef int nba_idx = 0
    cdef int dirty_idx = 0
    cdef int nba_max = nba_count[0]
    cdef int dirty_max = dirty_count[0]
    cdef int nba_mem_idx = 0
    cdef int nba_mem_max = 0
    if nba_mem_count != NULL:
        nba_mem_max = nba_mem_count[0]
    cdef int disp_idx = 0
    cdef int arg2
    if disp_pos != NULL:
        disp_idx = disp_pos[0]

    # Scratch buffers for wide concat accumulation (fixed allocation, not stack-relative)
    cdef unsigned long long concat_rv[WIDE_WORDS]
    cdef unsigned long long concat_rm[WIDE_WORDS]
    cdef int concat_rw    # accumulated bit width
    cdef int n_bits, bit_off, wrd_off, bit_in_word, bits_here  # local temps for shift math


    # Wide stack: all slots start as narrow
    cdef int wsp   # reusable wide-slot index
    for wsp in range(STACK_MAX):
        wflag[wsp] = 0

    cdef int wide_nba_idx = 0
    cdef int wide_nba_max = 0
    cdef int wide_part_nba_idx = 0
    cdef int wide_part_nba_max = 0
    cdef int a_wide, b_wide, a_any_x, b_any_x, b_is_zero
    cdef int has_x, red_parity, all_ones, any_one
    cdef int t_wide, cond_known1, cond_defined_zero, a_nonzero
    cdef int b_has_x, b_shift_n, b_huge
    cdef int any_x, mismatch
    cdef unsigned long long known_diff, dc
    cdef unsigned long long av_w, am_w, bv_w, bm_w, agree_word
    if wctx != NULL:
        wide_nba_max = wctx.nba_cap
        wide_nba_idx = wctx.nba_count[0]
        wide_part_nba_max = wctx.nba_part_cap
        if wctx.nba_part_count != NULL:
            wide_part_nba_idx = wctx.nba_part_count[0]

    # Dirty tracking with a small bitset (supports up to sig_count signals)
    # We use dirty_buf as a flat list and just track count.

    while pc < prog_len:
        op = prog_ops[pc]
        arg1 = prog_a1[pc]
        pc += 1

        # ── Data movement ────────────────────────────────────────

        if op == OP_LOAD_SIG:
            stack[sp].width = sig_width[arg1]
            if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                # Wide signal: copy words to wide stack slot
                wflag[sp] = 1
                _wide_load(
                    &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                    wctx.sig_val, wctx.sig_mask,
                    wctx.sig_offset[arg1], WIDE_WORDS,
                )
                stack[sp].val  = 0
                stack[sp].mask = 0
            else:
                wflag[sp] = 0
                stack[sp].val  = sig_val[arg1]
                stack[sp].mask = sig_mask[arg1]
            sp += 1
            continue

        if op == OP_LOAD_CONST:
            stack[sp].width = const_width[arg1]
            if wctx != NULL and wctx.const_offset[arg1] >= 0:
                wflag[sp] = 1
                _wide_load(
                    &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                    wctx.const_val, wctx.const_mask,
                    wctx.const_offset[arg1], WIDE_WORDS,
                )
                stack[sp].val  = 0
                stack[sp].mask = 0
            else:
                wflag[sp] = 0
                stack[sp].val  = const_val[arg1]
                stack[sp].mask = const_mask[arg1]
            sp += 1
            continue

        if op == OP_STORE_SIG:
            sp -= 1
            if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                # Wide signal store
                wsp = wctx.sig_offset[arg1]
                if wflag[sp]:
                    # Wide value on stack — only mark dirty if value actually changed
                    bit_off = 0
                    for wi in range(WIDE_WORDS):
                        wtmp  = wv[sp * WIDE_WORDS + wi]
                        if wctx.sig_val[wsp + wi] != wtmp or wctx.sig_mask[wsp + wi] != wm[sp * WIDE_WORDS + wi]:
                            bit_off = 1
                        wctx.sig_val[wsp + wi]  = wtmp
                        wctx.sig_mask[wsp + wi] = wm[sp * WIDE_WORDS + wi]
                    if bit_off:
                        if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                            dirty_mark[arg1] = 1
                            dirty_buf[dirty_idx] = arg1
                            dirty_idx += 1
                else:
                    # Narrow value promoted to wide pool (zero upper words)
                    wmask = mask_for_width(sig_width[arg1])
                    wtmp  = <unsigned long long>(stack[sp].val & wmask)
                    new_mask = stack[sp].mask & wmask
                    bit_off = (wctx.sig_val[wsp] != wtmp or wctx.sig_mask[wsp] != <unsigned long long>new_mask)
                    wctx.sig_val[wsp]  = wtmp
                    wctx.sig_mask[wsp] = <unsigned long long>new_mask
                    for wi in range(1, WIDE_WORDS):
                        if wctx.sig_val[wsp + wi] != 0 or wctx.sig_mask[wsp + wi] != 0:
                            bit_off = 1
                        wctx.sig_val[wsp + wi]  = 0
                        wctx.sig_mask[wsp + wi] = 0
                    if bit_off:
                        if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                            dirty_mark[arg1] = 1
                            dirty_buf[dirty_idx] = arg1
                            dirty_idx += 1
            else:
                a = stack[sp]
                if wflag[sp]:
                    # A wide expression assigned to a narrow signal keeps
                    # only its low word; STORE_SIG applies the target mask.
                    a.val = <long long>wv[sp * WIDE_WORDS]
                    a.mask = <long long>wm[sp * WIDE_WORDS]
                w = sig_width[arg1]
                wmask = mask_for_width(w)
                new_val = a.val & wmask
                new_mask = a.mask & wmask
                if sig_val[arg1] != new_val or sig_mask[arg1] != new_mask:
                    sig_val[arg1] = new_val
                    sig_mask[arg1] = new_mask
                    if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                        dirty_mark[arg1] = 1
                        dirty_buf[dirty_idx] = arg1
                        dirty_idx += 1
            continue

        if op == OP_NBA_SIG:
            sp -= 1
            if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                # Wide signal NBA
                if wide_nba_idx < wide_nba_max:
                    wctx.nba_sids[wide_nba_idx] = arg1
                    if wflag[sp]:
                        for wi in range(WIDE_WORDS):
                            wctx.nba_val[wide_nba_idx * WIDE_WORDS + wi]  = wv[sp * WIDE_WORDS + wi]
                            wctx.nba_mask[wide_nba_idx * WIDE_WORDS + wi] = wm[sp * WIDE_WORDS + wi]
                    else:
                        wmask = mask_for_width(sig_width[arg1])
                        wctx.nba_val[wide_nba_idx * WIDE_WORDS]  = stack[sp].val & wmask
                        wctx.nba_mask[wide_nba_idx * WIDE_WORDS] = stack[sp].mask & wmask
                        for wi in range(1, WIDE_WORDS):
                            wctx.nba_val[wide_nba_idx * WIDE_WORDS + wi]  = 0
                            wctx.nba_mask[wide_nba_idx * WIDE_WORDS + wi] = 0
                    wide_nba_idx += 1
                    wctx.nba_count[0] = wide_nba_idx
                else:
                    nba_count[0] = nba_idx
                    dirty_count[0] = dirty_idx
                    if nba_mem_count != NULL:
                        nba_mem_count[0] = nba_mem_idx
                    if disp_pos != NULL:
                        disp_pos[0] = disp_idx
                    return 2  # wide NBA buffer overflow (used to be dropped silently)
            else:
                a = stack[sp]
                if wflag[sp]:
                    a.val = <long long>wv[sp * WIDE_WORDS]
                    a.mask = <long long>wm[sp * WIDE_WORDS]
                w = sig_width[arg1]
                wmask = mask_for_width(w)
                if nba_idx < nba_max:
                    nba_buf[nba_idx].sig_id     = arg1
                    nba_buf[nba_idx].val        = a.val & wmask
                    nba_buf[nba_idx].mask       = a.mask & wmask
                    nba_buf[nba_idx].range_mask = 0
                    nba_idx += 1
                else:
                    # NBA buffer overflow — signal data loss
                    nba_count[0] = nba_idx
                    dirty_count[0] = dirty_idx
                    if nba_mem_count != NULL:
                        nba_mem_count[0] = nba_mem_idx
                    if disp_pos != NULL:
                        disp_pos[0] = disp_idx
                    return 2
            continue

        if op == OP_RESIZE:
            # arg1 = new width
            if arg1 > 64:
                # Result is wide: promote narrow to wide or re-mask wide
                if wflag[sp - 1]:
                    # Already wide: mask to new width (clear bits above arg1)
                    wsp = (arg1 - 1) >> 6  # index of top word
                    if wsp < WIDE_WORDS:
                        wtmp = mask_for_width(arg1 & 63) if (arg1 & 63) != 0 else <unsigned long long>(-1)
                        wv[(sp - 1) * WIDE_WORDS + wsp] &= wtmp
                        wm[(sp - 1) * WIDE_WORDS + wsp] &= wtmp
                        for wi in range(wsp + 1, WIDE_WORDS):
                            wv[(sp - 1) * WIDE_WORDS + wi] = 0
                            wm[(sp - 1) * WIDE_WORDS + wi] = 0
                else:
                    # Narrow to wide: zero-extend
                    a = stack[sp - 1]
                    wflag[sp - 1] = 1
                    wv[(sp - 1) * WIDE_WORDS]      = <unsigned long long>(a.val)
                    wm[(sp - 1) * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS):
                        wv[(sp - 1) * WIDE_WORDS + wi] = 0
                        wm[(sp - 1) * WIDE_WORDS + wi] = 0
                stack[sp - 1].width = arg1
            else:
                # Result is narrow
                if wflag[sp - 1]:
                    # Wide to narrow: extract low arg1 bits
                    wmask = mask_for_width(arg1)
                    stack[sp - 1].val  = <long long>(_wide_extract(&wv[(sp - 1) * WIDE_WORDS], WIDE_WORDS, 0, arg1))
                    stack[sp - 1].mask = <long long>(_wide_extract(&wm[(sp - 1) * WIDE_WORDS], WIDE_WORDS, 0, arg1))
                    stack[sp - 1].val  &= wmask
                    stack[sp - 1].mask &= wmask
                    wflag[sp - 1] = 0
                else:
                    a = stack[sp - 1]
                    wmask = mask_for_width(arg1)
                    stack[sp - 1].val   = a.val & wmask
                    stack[sp - 1].mask  = a.mask & wmask
                stack[sp - 1].width = arg1
            continue

        if op == OP_SIGN_EXT:
            # Sign-extend TOS from a.width to arg1 bits. Only the *sign bit*
            # (bit w-1) determines the fill for the new bits -- not "any bit
            # of a is x" (that was the bug: it treated an unrelated unknown
            # low bit as if the sign were unknown too, X-contaminating the
            # extension). Matches sim/value.py's Value.sign_extend().
            a = stack[sp - 1]
            w = a.width
            if arg1 <= 64 and not wflag[sp - 1]:
                # Fully narrow (both source and result fit in the scalar
                # stack fields): operate directly on val/mask.
                if arg1 <= w:
                    wmask = mask_for_width(arg1)
                    stack[sp - 1].val   = a.val & wmask
                    stack[sp - 1].mask  = a.mask & wmask
                    stack[sp - 1].width = arg1
                else:
                    wmask = mask_for_width(arg1) ^ mask_for_width(w)
                    if w > 0 and ((a.mask >> (w - 1)) & 1):
                        # Sign bit itself unknown: extension bits become
                        # that x or z; low bits are preserved as-is.
                        stack[sp - 1].val  = (a.val | wmask) if (a.val >> (w - 1)) & 1 else a.val
                        stack[sp - 1].mask = a.mask | wmask
                    elif w > 0 and ((a.val >> (w - 1)) & 1):
                        # Sign bit known-1: fill extension bits with 1.
                        stack[sp - 1].val  = a.val | wmask
                        stack[sp - 1].mask = a.mask
                    else:
                        # Sign bit known-0 (or w==0): fill extension bits with 0.
                        stack[sp - 1].val  = a.val
                        stack[sp - 1].mask = a.mask
                    stack[sp - 1].width = arg1
            else:
                # Result is wide (arg1 > 64), or the operand is already wide:
                # work in the word-array (wv/wm) representation. If the
                # operand was still narrow, promote it first (word 0 = its
                # value/mask, rest zero -- the sign fill below corrects the
                # upper words using the *original* width w to find the sign
                # bit within word 0).
                if not wflag[sp - 1]:
                    wv[(sp - 1) * WIDE_WORDS] = <unsigned long long>a.val
                    wm[(sp - 1) * WIDE_WORDS] = <unsigned long long>a.mask
                    for wi in range(1, WIDE_WORDS):
                        wv[(sp - 1) * WIDE_WORDS + wi] = 0
                        wm[(sp - 1) * WIDE_WORDS + wi] = 0
                if w > 0:
                    wsp = (w - 1) >> 6
                    bit_in_word = (w - 1) & 63
                    sx_sign_v = (wv[(sp - 1) * WIDE_WORDS + wsp] >> bit_in_word) & 1ULL
                    sx_sign_m = (wm[(sp - 1) * WIDE_WORDS + wsp] >> bit_in_word) & 1ULL
                else:
                    sx_sign_v = 0
                    sx_sign_m = 0
                sx_fill_v = 0 if sx_sign_v == 0 else <unsigned long long>-1
                sx_fill_m = 0 if sx_sign_m == 0 else <unsigned long long>-1
                sx_fill_start_word = w >> 6
                sx_fill_bit_in_word = w & 63
                for wi in range(sx_fill_start_word, WIDE_WORDS):
                    sx_fill_mask = <unsigned long long>-1
                    if wi == sx_fill_start_word and sx_fill_bit_in_word > 0:
                        sx_fill_mask = sx_fill_mask & ~((1ULL << sx_fill_bit_in_word) - 1)
                    wv[(sp - 1) * WIDE_WORDS + wi] = (wv[(sp - 1) * WIDE_WORDS + wi] & ~sx_fill_mask) | (sx_fill_v & sx_fill_mask)
                    wm[(sp - 1) * WIDE_WORDS + wi] = (wm[(sp - 1) * WIDE_WORDS + wi] & ~sx_fill_mask) | (sx_fill_m & sx_fill_mask)
                # Clear anything beyond arg1 bits (defensive -- callers should
                # already size WIDE_WORDS to cover arg1).
                sx_tail_word = (arg1 - 1) >> 6 if arg1 > 0 else 0
                sx_tail_bit = arg1 & 63
                if sx_tail_word < WIDE_WORDS:
                    if sx_tail_bit > 0:
                        sx_tail_mask = (1ULL << sx_tail_bit) - 1
                        wv[(sp - 1) * WIDE_WORDS + sx_tail_word] &= sx_tail_mask
                        wm[(sp - 1) * WIDE_WORDS + sx_tail_word] &= sx_tail_mask
                    for wi in range(sx_tail_word + 1, WIDE_WORDS):
                        wv[(sp - 1) * WIDE_WORDS + wi] = 0
                        wm[(sp - 1) * WIDE_WORDS + wi] = 0
                if arg1 <= 64:
                    # The SOURCE was wide (that's why this branch ran at
                    # all), but the REQUESTED result width fits in the
                    # scalar stack slot -- demote back to narrow
                    # (wflag=0) instead of leaving the result stranded in
                    # the wide array with a stale `stack[sp-1].val=0`
                    # placeholder. Mirrors `OP_RESIZE`'s own "Wide to
                    # narrow" branch a few dozen lines up, which already
                    # gets this right -- `OP_SIGN_EXT` never had the
                    # equivalent step. Without this, a later narrow-
                    # destination consumer reading `stack[sp-1].val`
                    # directly (e.g. `OP_STORE_SIG`'s narrow-signal branch,
                    # which never checks `wflag`) silently reads 0 instead
                    # of the correctly-computed value. Confirmed against
                    # Icarus (cross-engine, `vm`/`reference`/`compiled` all
                    # agreed already) for `fn_xor64s(a5, a6)` with
                    # `fn_xor64s(input signed [63:0] a, input [7:0] b)`:
                    # narrowing the 80-bit signed `a6` down to the 8-bit
                    # port `b` (arg1=8, a wide source) left `b`'s value as
                    # a near-zero placeholder on `vm-fast` only, corrupting
                    # the XOR body's result.
                    wmask = mask_for_width(arg1)
                    stack[sp - 1].val  = <long long>(wv[(sp - 1) * WIDE_WORDS] & wmask)
                    stack[sp - 1].mask = <long long>(wm[(sp - 1) * WIDE_WORDS] & wmask)
                    wflag[sp - 1] = 0
                else:
                    wflag[sp - 1] = 1
                    stack[sp - 1].val   = 0
                    stack[sp - 1].mask  = 0
                stack[sp - 1].width = arg1
            continue

        if op == OP_FUNC_REAL1 or op == OP_FUNC_REAL2:
            # `$__vf_real(op, a, b)` (sim/reals.py; real_ops.pxi). Reals and
            # their integer operands are at most 64 bits (narrow).
            if op == OP_FUNC_REAL2:
                sp -= 1
                wtmp = <unsigned long long>stack[sp].val
            else:
                wtmp = <unsigned long long>(arg1 >> 8)
            a = stack[sp - 1]
            stack[sp - 1].val = <long long>_vf_real_op(
                arg1 & 0xFF, <unsigned long long>a.val, <unsigned long long>a.mask, a.width, wtmp
            )
            stack[sp - 1].mask = 0
            stack[sp - 1].width = 1 if 7 <= (arg1 & 0xFF) <= 9 else 64
            wflag[sp - 1] = 0
            continue

        if op == OP_CLEAR_MASK:
            # 2-state conversion: x/z bits read 0 (val is kept 0 under mask
            # by every producer, but clear it too to be safe).
            if wflag[sp - 1]:
                for wi in range(WIDE_WORDS):
                    wv[(sp - 1) * WIDE_WORDS + wi] &= ~wm[(sp - 1) * WIDE_WORDS + wi]
                    wm[(sp - 1) * WIDE_WORDS + wi] = 0
            else:
                stack[sp - 1].val &= ~stack[sp - 1].mask
                stack[sp - 1].mask = 0
            continue

        if op == OP_STREAM_REVERSE:
            # `{<<slice_size{...}}` -- IEEE 1800-2017 SS11.4.14.1 chunk
            # reversal. Mirrors sim/value.py's Value.stream_reverse(): walk
            # TOS's bits from the MSB end in arg1 (slice_size)-bit chunks
            # (the last, LSB-most chunk may be narrower), then reassemble
            # those chunks in reverse order. Total width never changes.
            # The compiler (sim/vm/compiler.py) only ever emits this with
            # arg1 <= 64 -- a larger slice_size is rejected there, so
            # `sr_cw` (<= arg1) always fits the single-word extract/insert
            # helpers used below.
            w = stack[sp - 1].width
            if not wflag[sp - 1]:
                # Fully narrow: operate directly on val/mask.
                a = stack[sp - 1]
                result_val = 0
                result_mask = 0
                sr_out_pos = 0
                sr_pos = w
                while sr_pos > 0:
                    sr_lo = sr_pos - arg1
                    if sr_lo < 0:
                        sr_lo = 0
                    sr_cw = sr_pos - sr_lo
                    wmask = mask_for_width(sr_cw)
                    sr_chunk_v = <unsigned long long>((a.val >> sr_lo) & wmask)
                    sr_chunk_m = <unsigned long long>((a.mask >> sr_lo) & wmask)
                    result_val  |= <long long>(sr_chunk_v << sr_out_pos)
                    result_mask |= <long long>(sr_chunk_m << sr_out_pos)
                    sr_out_pos += sr_cw
                    sr_pos = sr_lo
                stack[sp - 1].val = result_val
                stack[sp - 1].mask = result_mask
                # width unchanged
            else:
                # Wide: re-chunk via the word-array representation,
                # assembled in the same concat_rv/concat_rm scratch buffers
                # OP_CONCAT uses (only one opcode executes at a time, so
                # reusing them here is safe).
                for wi in range(WIDE_WORDS):
                    concat_rv[wi] = 0
                    concat_rm[wi] = 0
                sr_out_pos = 0
                sr_pos = w
                while sr_pos > 0:
                    sr_lo = sr_pos - arg1
                    if sr_lo < 0:
                        sr_lo = 0
                    sr_cw = sr_pos - sr_lo
                    sr_chunk_v = <unsigned long long>_wide_extract(&wv[(sp - 1) * WIDE_WORDS], WIDE_WORDS, sr_lo, sr_cw)
                    sr_chunk_m = <unsigned long long>_wide_extract(&wm[(sp - 1) * WIDE_WORDS], WIDE_WORDS, sr_lo, sr_cw)
                    _wide_insert(concat_rv, concat_rm, WIDE_WORDS, sr_out_pos, sr_chunk_v, sr_chunk_m, sr_cw)
                    sr_out_pos += sr_cw
                    sr_pos = sr_lo
                for wi in range(WIDE_WORDS):
                    wv[(sp - 1) * WIDE_WORDS + wi] = concat_rv[wi]
                    wm[(sp - 1) * WIDE_WORDS + wi] = concat_rm[wi]
                # width unchanged
            continue

        if op == OP_STORE_BIT:
            sp -= 1
            b = stack[sp]      # index
            sp -= 1
            a = stack[sp]      # value (1-bit)
            if wflag[sp]:
                # (A wide value's narrow slot can be stale; see OP_STORE_MEM.)
                a.val = <long long>wv[sp * WIDE_WORDS]
                a.mask = <long long>wm[sp * WIDE_WORDS]
            if b.mask == 0:
                i = <int>b.val
                w = sig_width[arg1]
                if 0 <= i < w:
                    if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                        # Wide signal: update the appropriate word
                        wsp = wctx.sig_offset[arg1]
                        wi = i >> 6          # word index
                        n_bits = i & 63      # bit within word
                        if wi < WIDE_WORDS:
                            wtmp = wctx.sig_val[wsp + wi]           # save old val
                            result_mask = wctx.sig_mask[wsp + wi]   # save old mask
                            # (The bit's own x/z is stored too: `w[i] = 1'bx` used to store 0.)
                            wctx.sig_val[wsp + wi]  = (wtmp & ~(1ULL << n_bits)) | ((<unsigned long long>(a.val & 1)) << n_bits)
                            wctx.sig_mask[wsp + wi] = (<unsigned long long>result_mask & ~(1ULL << n_bits)) | ((<unsigned long long>(a.mask & 1)) << n_bits)
                            if wctx.sig_val[wsp + wi] != wtmp or wctx.sig_mask[wsp + wi] != <unsigned long long>result_mask:
                                if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                                    dirty_mark[arg1] = 1
                                    dirty_buf[dirty_idx] = arg1
                                    dirty_idx += 1
                    else:
                        new_val = sig_val[arg1]
                        new_mask = sig_mask[arg1]
                        # This bit's x/z from the value (it used to be cleared:
                        # `r[i] = 1'bx` stored 0)
                        new_mask = (new_mask & ~(1LL << i)) | ((a.mask & 1) << i)
                        if a.val & 1:
                            new_val = new_val | (1LL << i)
                        else:
                            new_val = new_val & ~(1LL << i)
                        if sig_val[arg1] != new_val or sig_mask[arg1] != new_mask:
                            sig_val[arg1] = new_val
                            sig_mask[arg1] = new_mask
                            if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                                dirty_mark[arg1] = 1
                                dirty_buf[dirty_idx] = arg1
                                dirty_idx += 1
            continue

        if op == OP_NBA_BIT:
            sp -= 1
            b = stack[sp]      # index
            sp -= 1
            a = stack[sp]      # value
            if wflag[sp]:
                # (A wide value's narrow slot can be stale; see OP_STORE_MEM.)
                a.val = <long long>wv[sp * WIDE_WORDS]
                a.mask = <long long>wm[sp * WIDE_WORDS]
            if b.mask == 0:
                i = <int>b.val
                w = sig_width[arg1]
                if 0 <= i < w:
                    if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                        # Wide signal: queue partial NBA for read-modify-write at apply time
                        if wide_part_nba_idx < wide_part_nba_max and wctx.nba_part_count != NULL:
                            wsp = wide_part_nba_idx
                            wctx.nba_part_sids[wsp] = arg1
                            wctx.nba_part_lsb[wsp] = i
                            wctx.nba_part_n[wsp] = 1
                            wi = i >> 6
                            n_bits = i & 63
                            for bit_off in range(WIDE_WORDS):
                                wctx.nba_part_val[wsp * WIDE_WORDS + bit_off]  = 0
                                wctx.nba_part_mask[wsp * WIDE_WORDS + bit_off] = 0
                            wctx.nba_part_val[wsp * WIDE_WORDS + wi]  = (<unsigned long long>(a.val  & 1)) << n_bits
                            wctx.nba_part_mask[wsp * WIDE_WORDS + wi] = (<unsigned long long>(a.mask & 1)) << n_bits
                            wide_part_nba_idx += 1
                            wctx.nba_part_count[0] = wide_part_nba_idx
                        elif wctx.nba_part_count != NULL:
                            nba_count[0] = nba_idx
                            dirty_count[0] = dirty_idx
                            if nba_mem_count != NULL:
                                nba_mem_count[0] = nba_mem_idx
                            if disp_pos != NULL:
                                disp_pos[0] = disp_idx
                            return 2  # wide NBA buffer overflow (used to be dropped silently)
                    else:
                        new_val  = (a.val & 1) << i     # partial: bit i only
                        new_mask = (a.mask & 1) << i
                        if nba_idx < nba_max:
                            nba_buf[nba_idx].sig_id     = arg1
                            nba_buf[nba_idx].val        = new_val
                            nba_buf[nba_idx].mask       = new_mask
                            nba_buf[nba_idx].range_mask = 1LL << i
                            nba_idx += 1
                        else:
                            nba_count[0] = nba_idx
                            dirty_count[0] = dirty_idx
                            if nba_mem_count != NULL:
                                nba_mem_count[0] = nba_mem_idx
                            if disp_pos != NULL:
                                disp_pos[0] = disp_idx
                            return 2
            continue

        if op == OP_STORE_RANGE:
            sp -= 1
            b = stack[sp]      # lsb
            sp -= 1
            t = stack[sp]      # msb
            sp -= 1
            a = stack[sp]      # value
            a_wide = wflag[sp]
            if t.mask == 0 and b.mask == 0:
                w = sig_width[arg1]
                i = <int>b.val  # lsb
                n = <int>(t.val - b.val + 1)  # width of range
                if i < 0 and n > 0:
                    # Partly below bit 0 (a negative signed base): only the in-range
                    # bits are written (nothing was).
                    _shr_slot(stack, sp, wv, wm, wflag, -i)
                    a = stack[sp]
                    n += i
                    i = 0
                # Nor above the top bit: r[64 +: 3] of a 64-bit reg shifted
                # by 64 (undefined; it wrapped to bit 0) and r[6 +: 3] of an
                # 8-bit one wrote past bit 7.
                if i >= w:
                    n = 0
                elif i + n > w:
                    n = w - i
                if n > 0:
                    if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                        # Wide signal: update word-by-word
                        wsp = wctx.sig_offset[arg1]
                        bit_off = 0  # tracks whether any word changed
                        for wi in range(WIDE_WORDS):
                            wrd_off = wi * 64
                            if i + n <= wrd_off:
                                break
                            if i >= wrd_off + 64:
                                continue
                            # n_bits: signed offset of range start from word start
                            # positive → range starts inside this word at bit n_bits
                            # negative → range started in an earlier word; src_skip = -n_bits
                            n_bits = i - wrd_off
                            bit_in_word = n_bits if n_bits >= 0 else 0
                            n_bits = 0 if n_bits >= 0 else -n_bits   # reused as src_skip
                            bits_here = min(n - n_bits, 64 - bit_in_word)
                            if bits_here <= 0:
                                continue
                            wmask = mask_for_width(bits_here)
                            if a_wide:
                                new_val  = <long long>_wide_extract(&wv[sp * WIDE_WORDS], WIDE_WORDS, n_bits, bits_here)
                                new_mask = <long long>_wide_extract(&wm[sp * WIDE_WORDS], WIDE_WORDS, n_bits, bits_here)
                            else:
                                new_val  = (a.val  >> n_bits) & wmask
                                new_mask = (a.mask >> n_bits) & wmask
                            wtmp = wctx.sig_val[wsp + wi]
                            wctx.sig_val[wsp + wi] = (
                                (wtmp & ~(<unsigned long long>wmask << bit_in_word))
                                | ((<unsigned long long>new_val & <unsigned long long>wmask) << bit_in_word)
                            )
                            if wctx.sig_val[wsp + wi] != wtmp:
                                bit_off = 1
                            wtmp = wctx.sig_mask[wsp + wi]
                            wctx.sig_mask[wsp + wi] = (
                                (wtmp & ~(<unsigned long long>wmask << bit_in_word))
                                | ((<unsigned long long>new_mask & <unsigned long long>wmask) << bit_in_word)
                            )
                            if wctx.sig_mask[wsp + wi] != wtmp:
                                bit_off = 1
                        if bit_off != 0:
                            if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                                dirty_mark[arg1] = 1
                                dirty_buf[dirty_idx] = arg1
                                dirty_idx += 1
                    else:
                        wmask = mask_for_width(n)
                        if a_wide:
                            new_val  = <long long>wv[sp * WIDE_WORDS]
                            new_mask = <long long>wm[sp * WIDE_WORDS]
                        else:
                            new_val  = a.val
                            new_mask = a.mask
                        new_val  = (sig_val[arg1]  & ~(wmask << i)) | ((new_val  & wmask) << i)
                        new_mask = (sig_mask[arg1] & ~(wmask << i)) | ((new_mask & wmask) << i)
                        if sig_val[arg1] != new_val or sig_mask[arg1] != new_mask:
                            sig_val[arg1]  = new_val
                            sig_mask[arg1] = new_mask
                            if dirty_mark[arg1] == 0 and dirty_idx < dirty_max:
                                dirty_mark[arg1] = 1
                                dirty_buf[dirty_idx] = arg1
                                dirty_idx += 1
            continue

        if op == OP_NBA_RANGE:
            sp -= 1
            b = stack[sp]      # lsb
            sp -= 1
            t = stack[sp]      # msb
            sp -= 1
            a = stack[sp]      # value
            a_wide = wflag[sp]
            if t.mask == 0 and b.mask == 0:
                w = sig_width[arg1]
                i = <int>b.val         # lsb
                n = <int>(t.val - b.val + 1)  # width of range
                if i < 0 and n > 0:
                    # Partly below bit 0 (a negative signed base): only the in-range
                    # bits are written (nothing was).
                    _shr_slot(stack, sp, wv, wm, wflag, -i)
                    a = stack[sp]
                    n += i
                    i = 0
                # Nor above the top bit (see OP_STORE_RANGE).
                if i >= w:
                    n = 0
                elif i + n > w:
                    n = w - i
                if n > 0:
                    if wctx != NULL and wctx.sig_offset[arg1] >= 0:
                        # Wide signal: queue partial NBA for read-modify-write at apply time
                        if wide_part_nba_idx < wide_part_nba_max and wctx.nba_part_count != NULL:
                            wsp = wide_part_nba_idx
                            wctx.nba_part_sids[wsp] = arg1
                            wctx.nba_part_lsb[wsp] = i
                            wctx.nba_part_n[wsp] = n
                            for wi in range(WIDE_WORDS):
                                wctx.nba_part_val[wsp * WIDE_WORDS + wi]  = 0
                                wctx.nba_part_mask[wsp * WIDE_WORDS + wi] = 0
                            for wi in range(WIDE_WORDS):
                                wrd_off = wi * 64
                                if i + n <= wrd_off:
                                    break
                                if i >= wrd_off + 64:
                                    continue
                                n_bits = i - wrd_off
                                bit_in_word = n_bits if n_bits >= 0 else 0
                                n_bits = 0 if n_bits >= 0 else -n_bits
                                bits_here = min(n - n_bits, 64 - bit_in_word)
                                if bits_here <= 0:
                                    continue
                                wmask = mask_for_width(bits_here)
                                if a_wide:
                                    new_val  = <long long>_wide_extract(&wv[sp * WIDE_WORDS], WIDE_WORDS, n_bits, bits_here)
                                    new_mask = <long long>_wide_extract(&wm[sp * WIDE_WORDS], WIDE_WORDS, n_bits, bits_here)
                                else:
                                    new_val  = (a.val  >> n_bits) & wmask
                                    new_mask = (a.mask >> n_bits) & wmask
                                wctx.nba_part_val[wsp * WIDE_WORDS + wi]  = (<unsigned long long>new_val & <unsigned long long>wmask) << bit_in_word
                                wctx.nba_part_mask[wsp * WIDE_WORDS + wi] = (<unsigned long long>new_mask & <unsigned long long>wmask) << bit_in_word
                            wide_part_nba_idx += 1
                            wctx.nba_part_count[0] = wide_part_nba_idx
                        elif wctx.nba_part_count != NULL:
                            nba_count[0] = nba_idx
                            dirty_count[0] = dirty_idx
                            if nba_mem_count != NULL:
                                nba_mem_count[0] = nba_mem_idx
                            if disp_pos != NULL:
                                disp_pos[0] = disp_idx
                            return 2  # wide NBA buffer overflow (used to be dropped silently)
                    else:
                        wmask = mask_for_width(n)
                        if a_wide:
                            new_val  = <long long>wv[sp * WIDE_WORDS]
                            new_mask = <long long>wm[sp * WIDE_WORDS]
                        else:
                            new_val  = a.val
                            new_mask = a.mask
                        new_val  = (new_val  & wmask) << i    # partial: range bits only
                        new_mask = (new_mask & wmask) << i
                        if nba_idx < nba_max:
                            nba_buf[nba_idx].sig_id     = arg1
                            nba_buf[nba_idx].val        = new_val
                            nba_buf[nba_idx].mask       = new_mask
                            nba_buf[nba_idx].range_mask = wmask << i
                            nba_idx += 1
                        else:
                            nba_count[0] = nba_idx
                            dirty_count[0] = dirty_idx
                            if nba_mem_count != NULL:
                                nba_mem_count[0] = nba_mem_idx
                            if disp_pos != NULL:
                                disp_pos[0] = disp_idx
                            return 2
            continue

        # ── Arithmetic ───────────────────────────────────────────

        if op == OP_ADD:
            sp -= 1
            b = stack[sp]
            sp -= 1
            a = stack[sp]
            w = a.width if a.width > b.width else b.width
            wmask = mask_for_width(w)
            if w > 64 or wflag[sp] or wflag[sp + 1]:
                # Check for X bits: narrow mask fields OR wide mask words
                wsp = 0  # reuse as has_x flag
                if a.mask or b.mask:
                    wsp = 1
                else:
                    if wflag[sp]:
                        for wi in range(WIDE_WORDS):
                            if wm[sp * WIDE_WORDS + wi]:
                                wsp = 1; break
                    if wsp == 0 and wflag[sp + 1]:
                        for wi in range(WIDE_WORDS):
                            if wm[(sp + 1) * WIDE_WORDS + wi]:
                                wsp = 1; break
                if wsp:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1; stack[sp].val = 0; stack[sp].mask = 0
                else:
                    if not wflag[sp]:
                        wv[sp * WIDE_WORDS] = <unsigned long long>a.val
                        for wi in range(1, WIDE_WORDS):
                            wv[sp * WIDE_WORDS + wi] = 0
                    if not wflag[sp + 1]:
                        wv[(sp + 1) * WIDE_WORDS] = <unsigned long long>b.val
                        for wi in range(1, WIDE_WORDS):
                            wv[(sp + 1) * WIDE_WORDS + wi] = 0
                    for wi in range(WIDE_WORDS):
                        concat_rv[wi] = wv[sp * WIDE_WORDS + wi]
                    wtmp = 0
                    for wi in range(WIDE_WORDS):
                        concat_rm[wi] = concat_rv[wi] + wv[(sp + 1) * WIDE_WORDS + wi]
                        wv[sp * WIDE_WORDS + wi] = concat_rm[wi] + wtmp
                        wtmp = (<unsigned long long>(concat_rm[wi] < concat_rv[wi]) |
                                <unsigned long long>(wv[sp * WIDE_WORDS + wi] < concat_rm[wi]))
                    # Mask result to w bits
                    wsp = w >> 6; bit_in_word = w & 63
                    if bit_in_word > 0 and wsp < WIDE_WORDS:
                        wv[sp * WIDE_WORDS + wsp] &= (<unsigned long long>1 << bit_in_word) - 1
                        for wi in range(wsp + 1, WIDE_WORDS):
                            wv[sp * WIDE_WORDS + wi] = 0
                    else:
                        for wi in range(wsp, WIDE_WORDS):
                            wv[sp * WIDE_WORDS + wi] = 0
                    for wi in range(WIDE_WORDS):
                        wm[sp * WIDE_WORDS + wi] = 0
                    wflag[sp] = 1; stack[sp].val = <long long>wv[sp * WIDE_WORDS]; stack[sp].mask = 0
                stack[sp].width = w
            else:
                if a.mask or b.mask:
                    stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
                else:
                    stack[sp].val = (a.val + b.val) & wmask
                    stack[sp].mask = 0
                    stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_SUB:
            sp -= 1
            b = stack[sp]
            sp -= 1
            a = stack[sp]
            w = a.width if a.width > b.width else b.width
            wmask = mask_for_width(w)
            if w > 64 or wflag[sp] or wflag[sp + 1]:
                # Check for X bits: narrow mask fields OR wide mask words
                wsp = 0  # reuse as has_x flag
                if a.mask or b.mask:
                    wsp = 1
                else:
                    if wflag[sp]:
                        for wi in range(WIDE_WORDS):
                            if wm[sp * WIDE_WORDS + wi]:
                                wsp = 1; break
                    if wsp == 0 and wflag[sp + 1]:
                        for wi in range(WIDE_WORDS):
                            if wm[(sp + 1) * WIDE_WORDS + wi]:
                                wsp = 1; break
                if wsp:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1; stack[sp].val = 0; stack[sp].mask = 0
                else:
                    if not wflag[sp]:
                        wv[sp * WIDE_WORDS] = <unsigned long long>a.val
                        for wi in range(1, WIDE_WORDS):
                            wv[sp * WIDE_WORDS + wi] = 0
                    if not wflag[sp + 1]:
                        wv[(sp + 1) * WIDE_WORDS] = <unsigned long long>b.val
                        for wi in range(1, WIDE_WORDS):
                            wv[(sp + 1) * WIDE_WORDS + wi] = 0
                    for wi in range(WIDE_WORDS):
                        concat_rv[wi] = wv[sp * WIDE_WORDS + wi]
                    wtmp = 0  # borrow
                    for wi in range(WIDE_WORDS):
                        concat_rm[wi] = concat_rv[wi] - wv[(sp + 1) * WIDE_WORDS + wi]
                        wv[sp * WIDE_WORDS + wi] = concat_rm[wi] - wtmp
                        wtmp = (<unsigned long long>(concat_rv[wi] < wv[(sp + 1) * WIDE_WORDS + wi]) |
                                <unsigned long long>(concat_rm[wi] < wtmp))
                    # Mask result to w bits
                    wsp = w >> 6; bit_in_word = w & 63
                    if bit_in_word > 0 and wsp < WIDE_WORDS:
                        wv[sp * WIDE_WORDS + wsp] &= (<unsigned long long>1 << bit_in_word) - 1
                        for wi in range(wsp + 1, WIDE_WORDS):
                            wv[sp * WIDE_WORDS + wi] = 0
                    else:
                        for wi in range(wsp, WIDE_WORDS):
                            wv[sp * WIDE_WORDS + wi] = 0
                    for wi in range(WIDE_WORDS):
                        wm[sp * WIDE_WORDS + wi] = 0
                    wflag[sp] = 1; stack[sp].val = <long long>wv[sp * WIDE_WORDS]; stack[sp].mask = 0
                stack[sp].width = w
            else:
                if a.mask or b.mask:
                    stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
                else:
                    stack[sp].val = (a.val - b.val) & wmask
                    stack[sp].mask = 0
                    stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_MUL:
            sp -= 1
            b = stack[sp]
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]
            a_wide = wflag[sp]
            # IEEE 1364 Table 5-22: max(L(i), L(j)) -- it used to be the sum
            w = a.width if a.width > b.width else b.width
            wmask = mask_for_width(w)
            a_any_x = 1 if a.mask else 0
            b_any_x = 1 if b.mask else 0
            if not a_any_x and a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1; break
            if not b_any_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1; break
            if a_any_x or b_any_x:
                if w > 64:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = <unsigned long long>(-1)
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
            elif a_wide or b_wide or w > 64:
                with gil:
                    _wide_mul_py(
                        &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp+1) * WIDE_WORDS], b.width, b_wide, b.val, w,
                    )
                if w > 64:
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = 0; stack[sp].width = w
            else:
                stack[sp].val = (a.val * b.val) & wmask
                stack[sp].mask = 0
                stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_DIV:
            sp -= 1
            b = stack[sp]
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]
            a_wide = wflag[sp]
            w = a.width if a.width > b.width else b.width
            wmask = mask_for_width(w)
            a_any_x = 1 if a.mask else 0
            b_any_x = 1 if b.mask else 0
            if not a_any_x and a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1; break
            if not b_any_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1; break
            b_is_zero = 0
            if b_wide:
                b_is_zero = 1
                for wi in range(WIDE_WORDS):
                    if wv[(sp+1) * WIDE_WORDS + wi]:
                        b_is_zero = 0; break
            elif b.val == 0:
                b_is_zero = 1
            if a_any_x or b_any_x or b_is_zero:
                if w > 64:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = <unsigned long long>(-1)
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
            elif a_wide or b_wide or w > 64:
                with gil:
                    _wide_div_py(
                        &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp+1) * WIDE_WORDS], b.width, b_wide, b.val,
                    )
                if w > 64:
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = 0; stack[sp].width = w
            else:
                # Unsigned division: a.val/b.val are signed `long long`, so a
                # value with its MSB set would otherwise divide as negative
                # (signed division is handled separately by OP_SDIV, which
                # sign-extends first).
                stack[sp].val = <long long>((<unsigned long long>a.val // <unsigned long long>b.val) & <unsigned long long>wmask)
                stack[sp].mask = 0
                stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_MOD:
            sp -= 1
            b = stack[sp]
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]
            a_wide = wflag[sp]
            w = a.width if a.width > b.width else b.width
            wmask = mask_for_width(w)
            a_any_x = 1 if a.mask else 0
            b_any_x = 1 if b.mask else 0
            if not a_any_x and a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1; break
            if not b_any_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1; break
            b_is_zero = 0
            if b_wide:
                b_is_zero = 1
                for wi in range(WIDE_WORDS):
                    if wv[(sp+1) * WIDE_WORDS + wi]:
                        b_is_zero = 0; break
            elif b.val == 0:
                b_is_zero = 1
            if a_any_x or b_any_x or b_is_zero:
                if w > 64:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = <unsigned long long>(-1)
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
            elif a_wide or b_wide or w > 64:
                with gil:
                    _wide_mod_py(
                        &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp+1) * WIDE_WORDS], b.width, b_wide, b.val,
                    )
                if w > 64:
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = 0; stack[sp].width = w
            else:
                # Unsigned modulo: see OP_DIV comment above for why the
                # signed `long long` values must be cast to unsigned first.
                stack[sp].val = <long long>((<unsigned long long>a.val % <unsigned long long>b.val) & <unsigned long long>wmask)
                stack[sp].mask = 0
                stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_SDIV or op == OP_SMOD:
            sp -= 1
            b = stack[sp]
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]
            a_wide = wflag[sp]
            w = a.width if a.width > b.width else b.width
            wmask = mask_for_width(w)
            a_any_x = 1 if a.mask else 0
            b_any_x = 1 if b.mask else 0
            if not a_any_x and a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1; break
            if not b_any_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1; break
            b_is_zero = 0
            if b_wide:
                b_is_zero = 1
                for wi in range(WIDE_WORDS):
                    if wv[(sp+1) * WIDE_WORDS + wi]:
                        b_is_zero = 0; break
            elif b.val == 0:
                b_is_zero = 1
            if a_any_x or b_any_x or b_is_zero:
                if w > 64:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = <unsigned long long>(-1)
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
            elif a_wide or b_wide or w > 64:
                with gil:
                    _wide_sdivmod_py(
                        &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp+1) * WIDE_WORDS], b.width, b_wide, b.val,
                        w, 1 if op == OP_SDIV else 0,
                    )
                wflag[sp] = 1 if w > 64 else 0
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = 0; stack[sp].width = w
            else:
                # Convert to signed values (2's-complement)
                new_val = a.val
                if a.width > 0 and a.width < 64 and (a.val >> (a.width - 1)) & 1:
                    new_val = a.val - (<long long>1 << a.width)
                new_mask = b.val
                if b.width > 0 and b.width < 64 and (b.val >> (b.width - 1)) & 1:
                    new_mask = b.val - (<long long>1 << b.width)
                if new_mask == -1:
                    # Without the C overflow trap: LLONG_MIN / -1 raised
                    # SIGFPE, killing the process.
                    if op == OP_SDIV:
                        stack[sp].val = <long long>(-<unsigned long long>new_val) & wmask
                    else:
                        stack[sp].val = 0
                elif op == OP_SDIV:
                    stack[sp].val = <long long>(new_val / new_mask) & wmask
                else:
                    stack[sp].val = (new_val - (<long long>(new_val / new_mask)) * new_mask) & wmask
                stack[sp].mask = 0
                stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_POW:
            sp -= 1
            b = stack[sp]
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]
            a_wide = wflag[sp]
            # IEEE 1364-2005 Table 5-22: `**`'s result width is `L(i)`
            # (the BASE's own width) -- grouped with the shift-operator
            # row, not max(L(i),L(j)) -- verified directly against the
            # primary spec text. `a` (the base) has already been resized
            # by the compiler to whatever width is actually needed before
            # this opcode runs, so `a.width` alone is correct; `b`'s
            # (exponent's) width never contributes. Mirrors the identical
            # fix in `sim/value.py`'s `Value.__pow__`.
            w = a.width
            wmask = mask_for_width(w)
            # Wide-operand dispatch mirrors OP_MUL/OP_DIV/OP_MOD exactly
            # (check-for-x, then wide-vs-narrow branch) -- this was
            # previously MISSING entirely for `**`: neither this opcode
            # nor OP_SPOW ever consulted `wflag`/`wv`/`wm`, so a >64-bit
            # base/exponent/destination silently computed a plausible-
            # looking but WRONG answer with no warning (confirmed via
            # valgrind... no, via direct comparison against Icarus/
            # reference -- see notes/developer/known_issues.md's vm-fast `**` entry
            # and tests/test_sim/test_power_operator.py's formerly-xfail
            # `wide_operand_not_yet_supported_on_c_engines` case, now
            # passing).
            a_any_x = 1 if a.mask else 0
            b_any_x = 1 if b.mask else 0
            if not a_any_x and a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1; break
            if not b_any_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1; break
            if a_any_x or b_any_x:
                if w > 64:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = <unsigned long long>(-1)
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
            elif a_wide or b_wide or w > 64:
                with gil:
                    _wide_pow_py(
                        &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp+1) * WIDE_WORDS], b.width, b_wide, b.val,
                    )
                if w > 64:
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = 0
                stack[sp].width = w
            else:
                # Simple integer power, truncated to width. Correct even
                # though `result_val` is a wrapping 64-bit `long long`:
                # for w <= 64, (a**n) mod 2**w == ((a mod 2**64)**n mod
                # 2**64) mod 2**w since 2**w divides 2**64, so computing
                # in the C-native wrapping domain and masking down to `w`
                # at the end gives the exact same answer as full-precision
                # math would.
                result_val = <long long>_upow64(
                    <unsigned long long>a.val,
                    <unsigned long long>b.val & <unsigned long long>mask_for_width(b.width),
                )
                stack[sp].val = result_val & wmask
                stack[sp].mask = 0
                stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        if op == OP_SPOW:
            sp -= 1
            b = stack[sp]
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]
            a_wide = wflag[sp]
            # Signed power: IEEE 1364-2005 SS5.5.1 ("if all operands are
            # signed, the result will be signed") plus Table 5-6's
            # negative-base/negative-exponent special values only apply
            # under a genuinely signed interpretation. Mirrors the
            # identical fix in `sim/vm/interpreter.py`'s Op.SPOW /
            # `sim/evaluator.py`'s `_eval_signed_pow`.
            w = a.width
            wmask = mask_for_width(w)
            # Wide-operand dispatch mirrors OP_POW's own (see its comment
            # for the "this was previously missing entirely" backstory).
            a_any_x = 1 if a.mask else 0
            b_any_x = 1 if b.mask else 0
            if not a_any_x and a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1; break
            if not b_any_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1; break
            if a_any_x or b_any_x:
                if w > 64:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = <unsigned long long>(-1)
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
                sp += 1
                continue
            if a_wide or b_wide or w > 64:
                with gil:
                    _wide_spow_py(
                        &wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS],
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp+1) * WIDE_WORDS], b.width, b_wide, b.val,
                    )
                # `_wide_spow_py` signals Table 5-6's one undefined
                # (`0 ** negative`) cell by writing all-1s into EVERY
                # `wm` word, else all-0s (the normal, fully-defined
                # case) -- checking word 0 is enough to tell which,
                # since it's always uniform. `_wm_mask_to_width` must
                # ONLY run in the undefined branch: it's built to trim
                # an ALREADY-fully-ambiguous mask down to exactly width
                # `w` (every other call site sets every word to -1
                # first, exactly like the x-operand branch above) --
                # calling it on the all-0s normal-case data would
                # incorrectly SET (not clear) the width-boundary word's
                # low bits back to 1, corrupting an already-correct
                # defined result. Confirmed via a direct repro
                # (`(-1)**(-3)` with an 80-bit wide base into an
                # 80-bit-exact destination -- no downstream extension
                # involved at all): calling it unconditionally left the
                # boundary word's bits spuriously marked x instead of
                # the correct all-1s (-1).
                if wm[sp * WIDE_WORDS]:
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                    stack[sp].val = 0; stack[sp].mask = wmask
                else:
                    stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                    stack[sp].mask = 0
                if w > 64:
                    wflag[sp] = 1
                else:
                    wflag[sp] = 0
                stack[sp].width = w
                sp += 1
                continue
            # a.mask/b.mask are both guaranteed 0 here: the `a_any_x or
            # b_any_x` branch above already covers (and returns for) the
            # x-operand case for both narrow and wide operands alike, so
            # there's no separate narrow-only x-check left to do.
            sa = a.val
            if a.width > 0 and a.width < 64 and (a.val >> (a.width - 1)) & 1:
                sa = a.val - (<long long>1 << a.width)
            sb = b.val
            if b.width > 0 and b.width < 64 and (b.val >> (b.width - 1)) & 1:
                sb = b.val - (<long long>1 << b.width)
            if sb == 0:
                result_val = 1
            elif sb > 0:
                result_val = <long long>_upow64(<unsigned long long>sa, <unsigned long long>sb)
            elif sa == 0:
                # 0 ** (negative) is the table's one genuinely-undefined
                # ('bx) cell.
                stack[sp].val = 0; stack[sp].mask = wmask; stack[sp].width = w
                wflag[sp] = 0
                sp += 1
                continue
            elif sa == 1:
                result_val = 1
            elif sa == -1:
                result_val = -1 if (sb & 1) else 1
            else:
                # |base| > 1, negative exponent: true rational result has
                # magnitude < 1, truncated toward zero (mirrors the
                # already-documented `2 ** -1 == 0` example).
                result_val = 0
            stack[sp].val = result_val & wmask
            stack[sp].mask = 0
            stack[sp].width = w
            wflag[sp] = 0
            sp += 1
            continue

        # ── Bitwise ──────────────────────────────────────────────

        if op == OP_BIT_AND:
            sp -= 2
            a = stack[sp]
            b = stack[sp + 1]
            w = a.width if a.width > b.width else b.width
            if w > 64 or wflag[sp] or wflag[sp + 1]:
                # Wide path: promote narrow operands then do word-by-word
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS):
                        wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                for wi in range(WIDE_WORDS):
                    wtmp = wv[sp * WIDE_WORDS + wi]
                    wv[sp * WIDE_WORDS + wi] = wtmp & wv[(sp + 1) * WIDE_WORDS + wi] & ~(
                        (wm[sp * WIDE_WORDS + wi] | wm[(sp + 1) * WIDE_WORDS + wi])
                        & ~(~wtmp & ~wm[sp * WIDE_WORDS + wi])
                        & ~(~wv[(sp + 1) * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi])
                    )
                    wm[sp * WIDE_WORDS + wi] = (
                        (wm[sp * WIDE_WORDS + wi] | wm[(sp + 1) * WIDE_WORDS + wi])
                        & ~(~wtmp & ~wm[sp * WIDE_WORDS + wi])
                        & ~(~wv[(sp + 1) * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi])
                    )
                wflag[sp] = 1
                stack[sp].val = 0; stack[sp].mask = 0
            else:
                wmask = mask_for_width(w)
                if a.mask == 0 and b.mask == 0:
                    stack[sp].val = a.val & b.val
                    stack[sp].mask = 0
                else:
                    new_mask = (a.mask | b.mask) & ~(~a.val & ~a.mask) & ~(~b.val & ~b.mask) & wmask
                    stack[sp].val = a.val & b.val & ~new_mask
                    stack[sp].mask = new_mask
                wflag[sp] = 0
            stack[sp].width = w
            sp += 1
            continue

        if op == OP_BIT_OR:
            sp -= 2
            a = stack[sp]
            b = stack[sp + 1]
            w = a.width if a.width > b.width else b.width
            if w > 64 or wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                for wi in range(WIDE_WORDS):
                    # x | 1 = 1: known-1 bits kill the mask
                    new_val = (wv[sp * WIDE_WORDS + wi] & ~wm[sp * WIDE_WORDS + wi]) | (wv[(sp + 1) * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi])
                    wm[sp * WIDE_WORDS + wi] = (wm[sp * WIDE_WORDS + wi] | wm[(sp + 1) * WIDE_WORDS + wi]) & ~new_val
                    wv[sp * WIDE_WORDS + wi] = (wv[sp * WIDE_WORDS + wi] | wv[(sp + 1) * WIDE_WORDS + wi] | new_val) & ~wm[sp * WIDE_WORDS + wi]
                wflag[sp] = 1
                stack[sp].val = 0; stack[sp].mask = 0
            else:
                wmask = mask_for_width(w)
                if a.mask == 0 and b.mask == 0:
                    stack[sp].val = a.val | b.val
                    stack[sp].mask = 0
                else:
                    new_val = (a.val & ~a.mask) | (b.val & ~b.mask)
                    new_mask = (a.mask | b.mask) & ~new_val & wmask
                    stack[sp].val = (a.val | b.val | new_val) & ~new_mask
                    stack[sp].mask = new_mask
                wflag[sp] = 0
            stack[sp].width = w
            sp += 1
            continue

        if op == OP_BIT_XOR:
            sp -= 2
            a = stack[sp]
            b = stack[sp + 1]
            w = a.width if a.width > b.width else b.width
            if w > 64 or wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                for wi in range(WIDE_WORDS):
                    wm[sp * WIDE_WORDS + wi] = wm[sp * WIDE_WORDS + wi] | wm[(sp + 1) * WIDE_WORDS + wi]
                    wv[sp * WIDE_WORDS + wi] = (wv[sp * WIDE_WORDS + wi] ^ wv[(sp + 1) * WIDE_WORDS + wi]) & ~wm[sp * WIDE_WORDS + wi]
                wflag[sp] = 1
                stack[sp].val = 0; stack[sp].mask = 0
            else:
                wmask = mask_for_width(w)
                if a.mask == 0 and b.mask == 0:
                    stack[sp].val = a.val ^ b.val
                    stack[sp].mask = 0
                else:
                    new_mask = (a.mask | b.mask) & wmask
                    stack[sp].val = (a.val ^ b.val) & ~new_mask
                    stack[sp].mask = new_mask
                wflag[sp] = 0
            stack[sp].width = w
            sp += 1
            continue

        if op == OP_BIT_XNOR:
            sp -= 2
            a = stack[sp]
            b = stack[sp + 1]
            w = a.width if a.width > b.width else b.width
            if w > 64 or wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                for wi in range(WIDE_WORDS):
                    wm[sp * WIDE_WORDS + wi] = wm[sp * WIDE_WORDS + wi] | wm[(sp + 1) * WIDE_WORDS + wi]
                    wv[sp * WIDE_WORDS + wi] = ~(wv[sp * WIDE_WORDS + wi] ^ wv[(sp + 1) * WIDE_WORDS + wi]) & ~wm[sp * WIDE_WORDS + wi]
                # Mask top word, and zero every word above it -- see the
                # identical OP_BIT_NOT fix for the full rationale: `~(...)`
                # over a previously all-zero unused high word turns it
                # all-ones, and masking only the top word (not zeroing
                # everything above it too) leaves that garbage in place for
                # any consumer that scans the full WIDE_WORDS buffer
                # without its own width bound.
                wsp = (w - 1) >> 6
                if wsp < WIDE_WORDS:
                    n = w & 63
                    if n > 0:
                        wtmp = (1ULL << n) - 1
                        wv[sp * WIDE_WORDS + wsp] &= wtmp
                        wm[sp * WIDE_WORDS + wsp] &= wtmp
                    for wi in range(wsp + 1, WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0
                wflag[sp] = 1
                stack[sp].val = 0; stack[sp].mask = 0
            else:
                wmask = mask_for_width(w)
                if a.mask == 0 and b.mask == 0:
                    stack[sp].val = ~(a.val ^ b.val) & wmask
                    stack[sp].mask = 0
                else:
                    new_mask = (a.mask | b.mask) & wmask
                    stack[sp].val = ~(a.val ^ b.val) & wmask & ~new_mask
                    stack[sp].mask = new_mask
                wflag[sp] = 0
            stack[sp].width = w
            sp += 1
            continue

        if op == OP_BIT_NOT:
            w = stack[sp - 1].width
            if w > 64 or wflag[sp - 1]:
                if not wflag[sp - 1]:
                    a = stack[sp - 1]
                    wv[(sp - 1) * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[(sp - 1) * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp - 1) * WIDE_WORDS + wi] = 0; wm[(sp - 1) * WIDE_WORDS + wi] = 0
                    wflag[sp - 1] = 1
                for wi in range(WIDE_WORDS):
                    wv[(sp - 1) * WIDE_WORDS + wi] = ~wv[(sp - 1) * WIDE_WORDS + wi] & ~wm[(sp - 1) * WIDE_WORDS + wi]
                # Mask top word, and -- unlike the top word alone -- also
                # zero every word ABOVE it. Inverting a previously all-zero
                # high word (the common case: producers zero-fill unused
                # words past their own result width) turns it into
                # all-ones, and a truthiness consumer that scans the full
                # fixed WIDE_WORDS buffer without its own width bound
                # (OP_JUMP_IF_ZERO/NONZERO, OP_TERNARY's wide-condition
                # check) would then see that stale all-ones word and treat
                # a genuinely-zero value as nonzero. Mirrors OP_NEG's
                # identical "mask top word, zero everything above" pattern
                # a few cases above. Confirmed against Icarus (cross-engine,
                # vm-fast only) for `if ((cond ? a2 : (~(-(a4 / (a5 |
                # 1))))))` where the `~` operand's true value is 0 (a5 is
                # 65 bits, so WIDE_WORDS words 2-5 are unused/zero-filled
                # before the `~`, then flipped to all-ones by it) -- a
                # plain assignment of the same expression happened to
                # "launder" this through a subsequent RESIZE (which DOES
                # zero every word above its own top word) before storing,
                # masking the bug there but not when the value is consumed
                # directly as a jump condition.
                wsp = (w - 1) >> 6
                if wsp < WIDE_WORDS:
                    n = w & 63
                    if n > 0:
                        wtmp = (1ULL << n) - 1
                        wv[(sp - 1) * WIDE_WORDS + wsp] &= wtmp
                        wm[(sp - 1) * WIDE_WORDS + wsp] &= wtmp
                    for wi in range(wsp + 1, WIDE_WORDS):
                        wv[(sp - 1) * WIDE_WORDS + wi] = 0
                        wm[(sp - 1) * WIDE_WORDS + wi] = 0
                stack[sp - 1].val = 0; stack[sp - 1].mask = 0
            else:
                a = stack[sp - 1]
                wmask = mask_for_width(a.width)
                if a.mask:
                    stack[sp - 1].val = ~a.val & ~a.mask & wmask
                    stack[sp - 1].mask = a.mask
                else:
                    stack[sp - 1].val = ~a.val & wmask
                    stack[sp - 1].mask = 0
            continue

        if op == OP_SHL:
            sp -= 1
            b = stack[sp]
            sp -= 1
            a = stack[sp]
            w = a.width
            # The shift amount `b` may itself be wide (>64 bits, e.g. a wide
            # concat used as a shift count): its narrow .val/.mask slot is
            # not meaningful in that case (wide results always zero it out,
            # see OP_CONCAT) -- the real data lives in wv[]/wm[] at
            # (sp+1)*WIDE_WORDS.  Determine has-x and the effective (small)
            # shift count from the wide words when that's where the data is.
            b_wide = wflag[sp + 1]
            if b_wide:
                b_has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_has_x = 1; break
                # A raw `<int>` truncation of word0 can wrap to a small or
                # negative value when the true (possibly huge) shift amount
                # doesn't fit in 32 bits, corrupting the word-index math
                # below (out-of-bounds wv[]/wm[] access). Any word beyond
                # word0 being nonzero, or word0 alone exceeding INT32_MAX,
                # means the shift amount is certainly >= any width we
                # support -- saturate to a safely-huge sentinel instead.
                b_huge = 0
                for wi in range(1, WIDE_WORDS):
                    if wv[(sp + 1) * WIDE_WORDS + wi]: b_huge = 1; break
                if not b_huge and wv[(sp + 1) * WIDE_WORDS] > <unsigned long long>0x7FFFFFFF:
                    b_huge = 1
                b_shift_n = 0x7FFFFFFF if b_huge else <int>wv[(sp + 1) * WIDE_WORDS]
            else:
                b_has_x = 1 if b.mask else 0
                # b.val is a `long long` and can legitimately hold up to ~64
                # bits of magnitude (e.g. a declared-63-bit shift-amount
                # signal) -- a raw `<int>` truncation to 32 bits silently
                # wraps a huge-but-defined value to a small/wrong one,
                # corrupting the word-index math for wide `a` operands.
                # Saturate instead (any shift amount this large is >= any
                # width we support, so the exact saturated value never
                # matters downstream).
                b_shift_n = 0x7FFFFFFF if <unsigned long long>b.val > <unsigned long long>0x7FFFFFFF else <int>b.val
            if w > 64 or wflag[sp]:
                if b_has_x:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                else:
                    if not wflag[sp]:
                        wv[sp * WIDE_WORDS] = <unsigned long long>a.val
                        for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS] = <unsigned long long>a.mask
                        for wi in range(1, WIDE_WORDS): wm[sp * WIDE_WORDS + wi] = 0
                    n = b_shift_n
                    wrd_off = n >> 6; bit_off = n & 63
                    for wi in range(WIDE_WORDS - 1, -1, -1):
                        if wi - wrd_off < 0:
                            concat_rv[wi] = 0; concat_rm[wi] = 0
                        elif bit_off == 0:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi - wrd_off]
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi - wrd_off]
                        else:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi - wrd_off] << bit_off
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi - wrd_off] << bit_off
                            if wi - wrd_off - 1 >= 0:
                                concat_rv[wi] |= wv[sp * WIDE_WORDS + wi - wrd_off - 1] >> (64 - bit_off)
                                concat_rm[wi] |= wm[sp * WIDE_WORDS + wi - wrd_off - 1] >> (64 - bit_off)
                    # Mask top word, and zero every word above it: bits
                    # shifted past the width landed there (`{34'd0, k << 64}`
                    # of a 120-bit k carried them into the concatenation).
                    wsp = (w - 1) >> 6
                    if wsp < WIDE_WORDS:
                        bit_in_word = w & 63
                        if bit_in_word > 0:
                            wtmp = (1ULL << bit_in_word) - 1
                            concat_rv[wsp] &= wtmp; concat_rm[wsp] &= wtmp
                        for wi in range(wsp + 1, WIDE_WORDS):
                            concat_rv[wi] = 0; concat_rm[wi] = 0
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = concat_rv[wi]
                        wm[sp * WIDE_WORDS + wi] = concat_rm[wi]
                wflag[sp] = 1; stack[sp].val = 0; stack[sp].mask = 0; stack[sp].width = w
            else:
                wmask = mask_for_width(w)
                # A shift amount >= 64 must yield 0 (Verilog semantics), but
                # a native C shift instruction only consults the low 6 bits
                # of the count, so `x << 64` silently behaves like `x << 0`
                # on a 64-bit word -- guard it explicitly.
                if b_has_x:
                    stack[sp].val = 0; stack[sp].mask = wmask
                elif b_shift_n >= 64:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif a.mask:
                    stack[sp].val = (a.val << b_shift_n) & wmask
                    stack[sp].mask = (a.mask << b_shift_n) & wmask
                else:
                    stack[sp].val = (a.val << b_shift_n) & wmask
                    stack[sp].mask = 0
                stack[sp].width = w; wflag[sp] = 0
            sp += 1
            continue

        if op == OP_SHR:
            sp -= 1
            b = stack[sp]
            sp -= 1
            a = stack[sp]
            w = a.width
            # See OP_SHL for why the shift amount's wide-ness must be
            # checked explicitly rather than trusting b.val/b.mask.
            b_wide = wflag[sp + 1]
            if b_wide:
                b_has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_has_x = 1; break
                # A raw `<int>` truncation of word0 can wrap to a small or
                # negative value when the true (possibly huge) shift amount
                # doesn't fit in 32 bits, corrupting the word-index math
                # below (out-of-bounds wv[]/wm[] access). Any word beyond
                # word0 being nonzero, or word0 alone exceeding INT32_MAX,
                # means the shift amount is certainly >= any width we
                # support -- saturate to a safely-huge sentinel instead.
                b_huge = 0
                for wi in range(1, WIDE_WORDS):
                    if wv[(sp + 1) * WIDE_WORDS + wi]: b_huge = 1; break
                if not b_huge and wv[(sp + 1) * WIDE_WORDS] > <unsigned long long>0x7FFFFFFF:
                    b_huge = 1
                b_shift_n = 0x7FFFFFFF if b_huge else <int>wv[(sp + 1) * WIDE_WORDS]
            else:
                b_has_x = 1 if b.mask else 0
                # b.val is a `long long` and can legitimately hold up to ~64
                # bits of magnitude (e.g. a declared-63-bit shift-amount
                # signal) -- a raw `<int>` truncation to 32 bits silently
                # wraps a huge-but-defined value to a small/wrong one,
                # corrupting the word-index math for wide `a` operands.
                # Saturate instead (any shift amount this large is >= any
                # width we support, so the exact saturated value never
                # matters downstream).
                b_shift_n = 0x7FFFFFFF if <unsigned long long>b.val > <unsigned long long>0x7FFFFFFF else <int>b.val
            if w > 64 or wflag[sp]:
                if b_has_x:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                else:
                    if not wflag[sp]:
                        wv[sp * WIDE_WORDS] = <unsigned long long>a.val
                        for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS] = <unsigned long long>a.mask
                        for wi in range(1, WIDE_WORDS): wm[sp * WIDE_WORDS + wi] = 0
                    n = b_shift_n
                    wrd_off = n >> 6; bit_off = n & 63
                    for wi in range(WIDE_WORDS):
                        if wi + wrd_off >= WIDE_WORDS:
                            concat_rv[wi] = 0; concat_rm[wi] = 0
                        elif bit_off == 0:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi + wrd_off]
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi + wrd_off]
                        else:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi + wrd_off] >> bit_off
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi + wrd_off] >> bit_off
                            if wi + wrd_off + 1 < WIDE_WORDS:
                                concat_rv[wi] |= wv[sp * WIDE_WORDS + wi + wrd_off + 1] << (64 - bit_off)
                                concat_rm[wi] |= wm[sp * WIDE_WORDS + wi + wrd_off + 1] << (64 - bit_off)
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = concat_rv[wi]
                        wm[sp * WIDE_WORDS + wi] = concat_rm[wi]
                wflag[sp] = 1; stack[sp].val = 0; stack[sp].mask = 0; stack[sp].width = w
            else:
                # Verilog >> is logical (zero-fill), but a.val is a signed
                # long long, so a plain `>>` would arithmetic-shift (sign-fill)
                # whenever the MSB is set -- cast to unsigned first. Also
                # guard shift amount >= 64 (see OP_SHL for why).
                if b_has_x:
                    wmask = mask_for_width(w)
                    stack[sp].val = 0; stack[sp].mask = wmask
                elif b_shift_n >= 64:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif a.mask:
                    stack[sp].val = <long long>(<unsigned long long>a.val >> b_shift_n)
                    stack[sp].mask = <long long>(<unsigned long long>a.mask >> b_shift_n)
                else:
                    stack[sp].val = <long long>(<unsigned long long>a.val >> b_shift_n)
                    stack[sp].mask = 0
                stack[sp].width = w; wflag[sp] = 0
            sp += 1
            continue

        if op == OP_ASHL:
            # Same as logical shift left
            sp -= 1
            b = stack[sp]
            sp -= 1
            a = stack[sp]
            w = a.width
            # See OP_SHL for why the shift amount's wide-ness must be
            # checked explicitly rather than trusting b.val/b.mask.
            b_wide = wflag[sp + 1]
            if b_wide:
                b_has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_has_x = 1; break
                # A raw `<int>` truncation of word0 can wrap to a small or
                # negative value when the true (possibly huge) shift amount
                # doesn't fit in 32 bits, corrupting the word-index math
                # below (out-of-bounds wv[]/wm[] access). Any word beyond
                # word0 being nonzero, or word0 alone exceeding INT32_MAX,
                # means the shift amount is certainly >= any width we
                # support -- saturate to a safely-huge sentinel instead.
                b_huge = 0
                for wi in range(1, WIDE_WORDS):
                    if wv[(sp + 1) * WIDE_WORDS + wi]: b_huge = 1; break
                if not b_huge and wv[(sp + 1) * WIDE_WORDS] > <unsigned long long>0x7FFFFFFF:
                    b_huge = 1
                b_shift_n = 0x7FFFFFFF if b_huge else <int>wv[(sp + 1) * WIDE_WORDS]
            else:
                b_has_x = 1 if b.mask else 0
                # b.val is a `long long` and can legitimately hold up to ~64
                # bits of magnitude (e.g. a declared-63-bit shift-amount
                # signal) -- a raw `<int>` truncation to 32 bits silently
                # wraps a huge-but-defined value to a small/wrong one,
                # corrupting the word-index math for wide `a` operands.
                # Saturate instead (any shift amount this large is >= any
                # width we support, so the exact saturated value never
                # matters downstream).
                b_shift_n = 0x7FFFFFFF if <unsigned long long>b.val > <unsigned long long>0x7FFFFFFF else <int>b.val
            if w > 64 or wflag[sp]:
                if b_has_x:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                else:
                    if not wflag[sp]:
                        wv[sp * WIDE_WORDS] = <unsigned long long>a.val
                        for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS] = <unsigned long long>a.mask
                        for wi in range(1, WIDE_WORDS): wm[sp * WIDE_WORDS + wi] = 0
                    n = b_shift_n
                    wrd_off = n >> 6; bit_off = n & 63
                    for wi in range(WIDE_WORDS - 1, -1, -1):
                        if wi - wrd_off < 0:
                            concat_rv[wi] = 0; concat_rm[wi] = 0
                        elif bit_off == 0:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi - wrd_off]
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi - wrd_off]
                        else:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi - wrd_off] << bit_off
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi - wrd_off] << bit_off
                            if wi - wrd_off - 1 >= 0:
                                concat_rv[wi] |= wv[sp * WIDE_WORDS + wi - wrd_off - 1] >> (64 - bit_off)
                                concat_rm[wi] |= wm[sp * WIDE_WORDS + wi - wrd_off - 1] >> (64 - bit_off)
                    # Mask top word, and zero every word above it: bits
                    # shifted past the width landed there (`{34'd0, k << 64}`
                    # of a 120-bit k carried them into the concatenation).
                    wsp = (w - 1) >> 6
                    if wsp < WIDE_WORDS:
                        bit_in_word = w & 63
                        if bit_in_word > 0:
                            wtmp = (1ULL << bit_in_word) - 1
                            concat_rv[wsp] &= wtmp; concat_rm[wsp] &= wtmp
                        for wi in range(wsp + 1, WIDE_WORDS):
                            concat_rv[wi] = 0; concat_rm[wi] = 0
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = concat_rv[wi]
                        wm[sp * WIDE_WORDS + wi] = concat_rm[wi]
                wflag[sp] = 1; stack[sp].val = 0; stack[sp].mask = 0; stack[sp].width = w
            else:
                wmask = mask_for_width(w)
                # A shift amount >= 64 must yield 0 (Verilog semantics), but
                # a native C shift instruction is undefined behavior for a
                # count >= the operand's bit width -- guard it explicitly
                # (see OP_SHL for the same guard).
                if b_has_x:
                    stack[sp].val = 0; stack[sp].mask = wmask
                elif b_shift_n >= 64:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif a.mask:
                    stack[sp].val = (a.val << b_shift_n) & wmask
                    stack[sp].mask = (a.mask << b_shift_n) & wmask
                else:
                    stack[sp].val = (a.val << b_shift_n) & wmask
                    stack[sp].mask = 0
                stack[sp].width = w; wflag[sp] = 0
            sp += 1
            continue

        if op == OP_ASHR:
            sp -= 1
            b = stack[sp]
            sp -= 1
            a = stack[sp]
            w = a.width
            # See OP_SHL for why the shift amount's wide-ness must be
            # checked explicitly rather than trusting b.val/b.mask.
            b_wide = wflag[sp + 1]
            if b_wide:
                b_has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_has_x = 1; break
                # A raw `<int>` truncation of word0 can wrap to a small or
                # negative value when the true (possibly huge) shift amount
                # doesn't fit in 32 bits, corrupting the word-index math
                # below (out-of-bounds wv[]/wm[] access). Any word beyond
                # word0 being nonzero, or word0 alone exceeding INT32_MAX,
                # means the shift amount is certainly >= any width we
                # support -- saturate to a safely-huge sentinel instead.
                b_huge = 0
                for wi in range(1, WIDE_WORDS):
                    if wv[(sp + 1) * WIDE_WORDS + wi]: b_huge = 1; break
                if not b_huge and wv[(sp + 1) * WIDE_WORDS] > <unsigned long long>0x7FFFFFFF:
                    b_huge = 1
                b_shift_n = 0x7FFFFFFF if b_huge else <int>wv[(sp + 1) * WIDE_WORDS]
            else:
                b_has_x = 1 if b.mask else 0
                # b.val is a `long long` and can legitimately hold up to ~64
                # bits of magnitude (e.g. a declared-63-bit shift-amount
                # signal) -- a raw `<int>` truncation to 32 bits silently
                # wraps a huge-but-defined value to a small/wrong one,
                # corrupting the word-index math for wide `a` operands.
                # Saturate instead (any shift amount this large is >= any
                # width we support, so the exact saturated value never
                # matters downstream).
                b_shift_n = 0x7FFFFFFF if <unsigned long long>b.val > <unsigned long long>0x7FFFFFFF else <int>b.val
            if w > 64 or wflag[sp]:
                if b_has_x:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    _wm_mask_to_width(&wm[sp * WIDE_WORDS], w)
                else:
                    if not wflag[sp]:
                        wv[sp * WIDE_WORDS] = <unsigned long long>a.val
                        for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS] = <unsigned long long>a.mask
                        for wi in range(1, WIDE_WORDS): wm[sp * WIDE_WORDS + wi] = 0
                    n = b_shift_n
                    # Find sign bit: bit (w-1), which is bit (w-1)&63 of word (w-1)>>6
                    wsp = (w - 1) >> 6
                    bit_in_word = (w - 1) & 63
                    if wsp < WIDE_WORDS:
                        wtmp = (wv[sp * WIDE_WORDS + wsp] >> bit_in_word) & 1ULL  # sign bit value
                        ashr_sign_m = (wm[sp * WIDE_WORDS + wsp] >> bit_in_word) & 1ULL  # sign bit mask (1 = x)
                    else:
                        wtmp = 0
                        ashr_sign_m = 0
                    # Logical right-shift first (word-by-word) -- precise per-bit X
                    # propagation for the shifted-in-range bits falls out of shifting
                    # wm alongside wv here; only the *vacated* top bits (filled below)
                    # need special handling, and only their fill depends on the sign
                    # bit specifically (whether it's known and what its value is).
                    wrd_off = n >> 6; bit_off = n & 63
                    for wi in range(WIDE_WORDS):
                        if wi + wrd_off >= WIDE_WORDS:
                            concat_rv[wi] = 0; concat_rm[wi] = 0
                        elif bit_off == 0:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi + wrd_off]
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi + wrd_off]
                        else:
                            concat_rv[wi] = wv[sp * WIDE_WORDS + wi + wrd_off] >> bit_off
                            concat_rm[wi] = wm[sp * WIDE_WORDS + wi + wrd_off] >> bit_off
                            if wi + wrd_off + 1 < WIDE_WORDS:
                                concat_rv[wi] |= wv[sp * WIDE_WORDS + wi + wrd_off + 1] << (64 - bit_off)
                                concat_rm[wi] |= wm[sp * WIDE_WORDS + wi + wrd_off + 1] << (64 - bit_off)
                    if wtmp or ashr_sign_m:
                        # Fill vacated high bits with the sign bit: value-1s if the
                        # sign bit is known-1, mask-1s (x) if the sign bit is unknown.
                        # Fill bits [w-n .. w-1] with 1s (n bits at the top of the w-bit field)
                        if n >= w:
                            # Shift >= width: entire result is the sign bit replicated.
                            for wi in range(WIDE_WORDS):
                                if ashr_sign_m:
                                    concat_rm[wi] = 0xFFFFFFFFFFFFFFFF
                                if wtmp:  # (a z sign bit, val 1: z fill)
                                    concat_rv[wi] = 0xFFFFFFFFFFFFFFFF
                        else:
                            # Fill top n bits of the w-bit field
                            # The fill starts at bit position (w - n) within the w-bit result
                            n_bits = (w - n) >> 6   # fill_start_word
                            bits_here = (w - n) & 63  # fill_start_bit
                            for wi in range(WIDE_WORDS):
                                if wi > n_bits:
                                    if wi * 64 < w:
                                        if ashr_sign_m:
                                            concat_rm[wi] = 0xFFFFFFFFFFFFFFFF
                                        if wtmp:  # (a z sign bit, val 1: z fill)
                                            concat_rv[wi] = 0xFFFFFFFFFFFFFFFF
                                elif wi == n_bits:
                                    # Fill bits [bits_here .. 63] with 1s
                                    if ashr_sign_m:
                                        concat_rm[wi] |= ~((1ULL << bits_here) - 1)
                                    if wtmp:  # (a z sign bit, val 1: z fill)
                                        concat_rv[wi] |= ~((1ULL << bits_here) - 1)
                        # Mask the top word to w bits
                        wsp = (w - 1) >> 6
                        if wsp < WIDE_WORDS:
                            bit_in_word = w & 63
                            if bit_in_word > 0:
                                wtmp = (1ULL << bit_in_word) - 1
                                concat_rv[wsp] &= wtmp; concat_rm[wsp] &= wtmp
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = concat_rv[wi]
                        wm[sp * WIDE_WORDS + wi] = concat_rm[wi]
                wflag[sp] = 1; stack[sp].val = 0; stack[sp].mask = 0; stack[sp].width = w
            else:
                wmask = mask_for_width(w)
                if b_has_x:
                    # Shift amount unknown -> entire result is genuinely undetermined.
                    stack[sp].val = 0; stack[sp].mask = wmask
                else:
                    # Precise per-bit X propagation (IEEE 1364/1800 semantics):
                    # only the sign bit's own (un)knownness determines whether the
                    # vacated top bits become x, not "any x in a -> all x".
                    n = b_shift_n
                    if w > 0:
                        wtmp = (<unsigned long long>a.val >> (w - 1)) & 1ULL       # sign bit value
                        ashr_sign_m = (<unsigned long long>a.mask >> (w - 1)) & 1ULL  # sign bit mask
                    else:
                        wtmp = 0
                        ashr_sign_m = 0
                    if n <= 0:
                        stack[sp].val = a.val & wmask
                        stack[sp].mask = a.mask & wmask
                    elif n >= w:
                        # Shift >= width: entire result is the sign bit replicated.
                        # (a z sign bit -- mask 1, val 1 -- fills with z)
                        stack[sp].val = (wmask if wtmp else 0)
                        stack[sp].mask = (wmask if ashr_sign_m else 0)
                    else:
                        ashr_shifted_v = (<unsigned long long>a.val & <unsigned long long>wmask) >> n
                        ashr_shifted_m = (<unsigned long long>a.mask & <unsigned long long>wmask) >> n
                        ashr_fill_bits = ((1ULL << n) - 1) << (w - n)
                        ashr_fill_v = ashr_fill_bits if wtmp else 0  # (z sign: val 1 too)
                        stack[sp].val = <long long>((ashr_shifted_v | ashr_fill_v) & <unsigned long long>wmask)
                        if ashr_sign_m:
                            ashr_shifted_m |= ashr_fill_bits
                        stack[sp].mask = <long long>(ashr_shifted_m & <unsigned long long>wmask)
                stack[sp].width = w; wflag[sp] = 0
            sp += 1
            continue

        # ── Comparison ───────────────────────────────────────────

        if op == OP_CMP_EQ:
            sp -= 2
            a = stack[sp]; b = stack[sp + 1]
            if wflag[sp] or wflag[sp + 1]:
                # Wide comparison: promote narrow first, then word-by-word
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                # A KNOWN bit that differs resolves the comparison (to
                # "not equal") regardless of x/z bits elsewhere -- checking
                # only "any x anywhere -> x" (without first checking for a
                # resolving known difference) is imprecise per IEEE
                # 1364/1800: e.g. comparing a wide value with some x bits
                # against one whose KNOWN bits already differ is definitely
                # unequal, not x.
                known_diff = 0; any_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi] or wm[(sp + 1) * WIDE_WORDS + wi]: any_x = 1
                    if (wv[sp * WIDE_WORDS + wi] ^ wv[(sp + 1) * WIDE_WORDS + wi]) & ~wm[sp * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi]:
                        known_diff = 1; break
                if known_diff:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif any_x:
                    stack[sp].val = 0; stack[sp].mask = 1
                else:
                    stack[sp].val = 1; stack[sp].mask = 0
                wflag[sp] = 0
            else:
                known_diff = (<unsigned long long>a.val ^ <unsigned long long>b.val) & ~(<unsigned long long>a.mask) & ~(<unsigned long long>b.mask)
                if known_diff:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif a.mask or b.mask:
                    stack[sp].val = 0; stack[sp].mask = 1
                else:
                    stack[sp].val = 1 if a.val == b.val else 0
                    stack[sp].mask = 0
            stack[sp].width = 1
            sp += 1; continue

        if op == OP_CMP_NE:
            sp -= 2
            a = stack[sp]; b = stack[sp + 1]
            if wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                # See OP_CMP_EQ for why a known-differing bit resolves the
                # comparison ("not equal" -> 1 here) regardless of x/z
                # elsewhere.
                known_diff = 0; any_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi] or wm[(sp + 1) * WIDE_WORDS + wi]: any_x = 1
                    if (wv[sp * WIDE_WORDS + wi] ^ wv[(sp + 1) * WIDE_WORDS + wi]) & ~wm[sp * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi]:
                        known_diff = 1; break
                if known_diff:
                    stack[sp].val = 1; stack[sp].mask = 0
                elif any_x:
                    stack[sp].val = 0; stack[sp].mask = 1
                else:
                    stack[sp].val = 0; stack[sp].mask = 0
                wflag[sp] = 0
            else:
                known_diff = (<unsigned long long>a.val ^ <unsigned long long>b.val) & ~(<unsigned long long>a.mask) & ~(<unsigned long long>b.mask)
                if known_diff:
                    stack[sp].val = 1; stack[sp].mask = 0
                elif a.mask or b.mask:
                    stack[sp].val = 0; stack[sp].mask = 1
                else:
                    stack[sp].val = 1 if a.val != b.val else 0
                    stack[sp].mask = 0
            stack[sp].width = 1
            sp += 1; continue

        if op == OP_CMP_LT or op == OP_CMP_LE or op == OP_CMP_GT or op == OP_CMP_GE:
            sp -= 1; b = stack[sp]
            b_wide = wflag[sp]; wflag[sp] = 0
            sp -= 1; a = stack[sp]
            a_wide = wflag[sp]; wflag[sp] = 0
            has_x = 0
            if a.mask or b.mask:
                has_x = 1
            elif a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: has_x = 1; break
            if not has_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: has_x = 1; break
            if has_x:
                stack[sp].val = 0; stack[sp].mask = 1; stack[sp].width = 1
            elif a_wide or b_wide:
                # Wide (>64-bit) unsigned magnitude comparison -- narrow-only
                # comparison below cannot see the real data for a wide
                # operand (it lives in wv[]/wm[], not stack[].val/mask).
                with gil:
                    result_val = _wide_unsigned_cmp_py(
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp + 1) * WIDE_WORDS], b.width, b_wide, b.val,
                        op,
                    )
                stack[sp].val = result_val; stack[sp].mask = 0; stack[sp].width = 1
            else:
                # Unsigned comparison: a.val/b.val are signed `long long`, so
                # a value with its MSB set (e.g. a 64-bit value >= 2**63) is
                # stored as a negative container -- compare the unsigned
                # reinterpretation, not the signed one (signed comparisons
                # go through OP_CMP_SLT and already sign-extend correctly).
                if op == OP_CMP_LT:
                    result_val = 1 if <unsigned long long>a.val < <unsigned long long>b.val else 0
                elif op == OP_CMP_LE:
                    result_val = 1 if <unsigned long long>a.val <= <unsigned long long>b.val else 0
                elif op == OP_CMP_GT:
                    result_val = 1 if <unsigned long long>a.val > <unsigned long long>b.val else 0
                else:
                    result_val = 1 if <unsigned long long>a.val >= <unsigned long long>b.val else 0
                stack[sp].val = result_val; stack[sp].mask = 0; stack[sp].width = 1
            sp += 1; continue

        if op == OP_CMP_CASE_EQ:
            sp -= 2
            a = stack[sp]; b = stack[sp + 1]
            if wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val); wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val); wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                stack[sp].val = 1 if _wide_eq(&wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS], &wv[(sp + 1) * WIDE_WORDS], &wm[(sp + 1) * WIDE_WORDS], WIDE_WORDS) else 0
                wflag[sp] = 0
            else:
                stack[sp].val = 1 if (a.val == b.val and a.mask == b.mask) else 0
            stack[sp].mask = 0; stack[sp].width = 1
            sp += 1; continue

        if op == OP_CMP_CASE_NE:
            sp -= 2
            a = stack[sp]; b = stack[sp + 1]
            if wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val); wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val); wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                stack[sp].val = 0 if _wide_eq(&wv[sp * WIDE_WORDS], &wm[sp * WIDE_WORDS], &wv[(sp + 1) * WIDE_WORDS], &wm[(sp + 1) * WIDE_WORDS], WIDE_WORDS) else 1
                wflag[sp] = 0
            else:
                stack[sp].val = 1 if (a.val != b.val or a.mask != b.mask) else 0
            stack[sp].mask = 0; stack[sp].width = 1
            sp += 1; continue

        # ── Logical ──────────────────────────────────────────────

        if op == OP_LOG_AND:
            sp -= 1; b = stack[sp]
            b_wide = wflag[sp]; wflag[sp] = 0
            sp -= 1; a = stack[sp]
            a_wide = wflag[sp]; wflag[sp] = 0
            if b_wide:
                b_any_x = 0; any_one = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1
                    if wv[(sp + 1) * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi]: any_one = 1
                if any_one:
                    b.val = 1; b.mask = 0
                elif b_any_x:
                    b.val = 0; b.mask = 1
                else:
                    b.val = 0; b.mask = 0
            if a_wide:
                a_any_x = 0; any_one = 0
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1
                    if wv[sp * WIDE_WORDS + wi] & ~wm[sp * WIDE_WORDS + wi]: any_one = 1
                if any_one:
                    a.val = 1; a.mask = 0
                elif a_any_x:
                    a.val = 0; a.mask = 1
                else:
                    a.val = 0; a.mask = 0
            # (A z bit's val is 1: cleared, or a z operand read as true.)
            a.val &= ~a.mask; b.val &= ~b.mask
            if a.mask or b.mask:
                # a.val/b.val now have their masked (x/z) bit positions
                # cleared, so a nonzero .val
                # means a genuinely KNOWN 1 bit exists elsewhere -- an
                # operand can be definitely true despite having *some*
                # unrelated unknown bits; only "definitely zero" requires
                # full certainty (mask == 0).
                if a.mask == 0 and a.val == 0:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif b.mask == 0 and b.val == 0:
                    stack[sp].val = 0; stack[sp].mask = 0
                elif a.val != 0 and b.val != 0:
                    stack[sp].val = 1; stack[sp].mask = 0
                else:
                    stack[sp].val = 0; stack[sp].mask = 1
            else:
                stack[sp].val = 1 if (a.val != 0 and b.val != 0) else 0
                stack[sp].mask = 0
            stack[sp].width = 1
            sp += 1; continue

        if op == OP_LOG_OR:
            sp -= 1; b = stack[sp]
            b_wide = wflag[sp]; wflag[sp] = 0
            sp -= 1; a = stack[sp]
            a_wide = wflag[sp]; wflag[sp] = 0
            if b_wide:
                b_any_x = 0; any_one = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: b_any_x = 1
                    if wv[(sp + 1) * WIDE_WORDS + wi] & ~wm[(sp + 1) * WIDE_WORDS + wi]: any_one = 1
                if any_one:
                    b.val = 1; b.mask = 0
                elif b_any_x:
                    b.val = 0; b.mask = 1
                else:
                    b.val = 0; b.mask = 0
            if a_wide:
                a_any_x = 0; any_one = 0
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: a_any_x = 1
                    if wv[sp * WIDE_WORDS + wi] & ~wm[sp * WIDE_WORDS + wi]: any_one = 1
                if any_one:
                    a.val = 1; a.mask = 0
                elif a_any_x:
                    a.val = 0; a.mask = 1
                else:
                    a.val = 0; a.mask = 0
            a.val &= ~a.mask; b.val &= ~b.mask  # (see OP_LOG_AND)
            if a.mask or b.mask:
                # See OP_LOG_AND: a nonzero .val is already known-true
                # regardless of unrelated unknown bits elsewhere.
                if a.val != 0:
                    stack[sp].val = 1; stack[sp].mask = 0
                elif b.val != 0:
                    stack[sp].val = 1; stack[sp].mask = 0
                elif a.mask == 0 and b.mask == 0:
                    stack[sp].val = 0; stack[sp].mask = 0
                else:
                    stack[sp].val = 0; stack[sp].mask = 1
            else:
                stack[sp].val = 1 if (a.val != 0 or b.val != 0) else 0
                stack[sp].mask = 0
            stack[sp].width = 1
            sp += 1; continue

        if op == OP_LOG_NOT:
            # A known-1 bit anywhere forces the operand definitely nonzero,
            # so `!` is definitely 0 regardless of unrelated unknown bits
            # elsewhere (mirrors OP_LOG_AND/OP_LOG_OR's precision note) --
            # only "definitely zero" (giving `!` = 1) requires full
            # certainty. The previous "any x/z bit -> x" check here ran
            # before checking for a known-1 bit, so it missed that case.
            a = stack[sp - 1]
            if wflag[sp - 1]:
                has_x = 0
                any_one = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1
                    if wv[(sp - 1) * WIDE_WORDS + wi] & ~wm[(sp - 1) * WIDE_WORDS + wi]: any_one = 1
                if any_one:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                elif has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.val & ~a.mask:
                stack[sp - 1].val = 0; stack[sp - 1].mask = 0
            elif a.mask:
                stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = 1 if a.val == 0 else 0
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        # ── Unary ────────────────────────────────────────────────

        if op == OP_NEG:
            a = stack[sp - 1]
            w = a.width
            wmask = mask_for_width(w)
            if wflag[sp - 1]:
                has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1; break
                if has_x:
                    for wi in range(WIDE_WORDS):
                        wv[(sp - 1) * WIDE_WORDS + wi] = 0
                        wm[(sp - 1) * WIDE_WORDS + wi] = 0xFFFFFFFFFFFFFFFF
                    # Mask wm to w bits so upper words don't leak X into downstream ops
                    wsp = w >> 6; bit_in_word = w & 63
                    if bit_in_word > 0 and wsp < WIDE_WORDS:
                        wm[(sp - 1) * WIDE_WORDS + wsp] = (<unsigned long long>1 << bit_in_word) - 1
                        for wi in range(wsp + 1, WIDE_WORDS):
                            wm[(sp - 1) * WIDE_WORDS + wi] = 0
                    else:
                        for wi in range(wsp, WIDE_WORDS):
                            wm[(sp - 1) * WIDE_WORDS + wi] = 0
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                else:
                    # Two's complement: ~v + 1 word-by-word
                    wtmp = 1
                    for wi in range(WIDE_WORDS):
                        concat_rv[wi] = ~wv[(sp - 1) * WIDE_WORDS + wi]
                        wv[(sp - 1) * WIDE_WORDS + wi] = concat_rv[wi] + wtmp
                        wtmp = <unsigned long long>(wv[(sp - 1) * WIDE_WORDS + wi] < concat_rv[wi])
                    # Mask to w bits
                    wsp = w >> 6; bit_in_word = w & 63
                    if bit_in_word > 0 and wsp < WIDE_WORDS:
                        wv[(sp - 1) * WIDE_WORDS + wsp] &= (<unsigned long long>1 << bit_in_word) - 1
                        for wi in range(wsp + 1, WIDE_WORDS):
                            wv[(sp - 1) * WIDE_WORDS + wi] = 0
                    else:
                        for wi in range(wsp, WIDE_WORDS):
                            wv[(sp - 1) * WIDE_WORDS + wi] = 0
                    for wi in range(WIDE_WORDS):
                        wm[(sp - 1) * WIDE_WORDS + wi] = 0
                    stack[sp - 1].val = <long long>wv[(sp - 1) * WIDE_WORDS]
                    stack[sp - 1].mask = 0
                if w <= 64:
                    wflag[sp - 1] = 0
            elif a.mask:
                stack[sp - 1].val = 0; stack[sp - 1].mask = wmask
                wflag[sp - 1] = 0
            else:
                stack[sp - 1].val = (-a.val) & wmask
                stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            continue

        if op == OP_UPLUS:
            continue

        # ── Reduction ────────────────────────────────────────────

        if op == OP_RED_AND:
            # A known-0 bit forces the result to definite 0 even when other
            # bits are x/z (mirrors sim/value.py's Value.reduce_and()) --
            # &v is only x when there is no known-0 bit but at least one
            # x/z bit. The previous "any x/z bit -> x" shortcut here missed
            # that case.
            a = stack[sp - 1]
            wmask = mask_for_width(a.width)
            if wflag[sp - 1]:
                has_x = 0
                any_zero = 0
                wsp = a.width >> 6; bit_in_word = a.width & 63
                for wi in range(wsp):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1
                    if (~wv[(sp - 1) * WIDE_WORDS + wi]) & (~wm[(sp - 1) * WIDE_WORDS + wi]):
                        any_zero = 1
                if bit_in_word > 0 and wsp < WIDE_WORDS:
                    tail_mask = (<unsigned long long>1 << bit_in_word) - 1
                    if wm[(sp - 1) * WIDE_WORDS + wsp] & tail_mask: has_x = 1
                    if (~wv[(sp - 1) * WIDE_WORDS + wsp]) & (~wm[(sp - 1) * WIDE_WORDS + wsp]) & tail_mask:
                        any_zero = 1
                if any_zero:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                elif has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.mask:
                known_mask = wmask & ~a.mask
                if (a.val & known_mask) != known_mask:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                else:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = 1 if (a.val & wmask) == wmask else 0
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        if op == OP_RED_OR:
            a = stack[sp - 1]
            if wflag[sp - 1]:
                any_one = 0
                for wi in range(WIDE_WORDS):
                    if wv[(sp - 1) * WIDE_WORDS + wi] & ~wm[(sp - 1) * WIDE_WORDS + wi]:
                        any_one = 1; break
                has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1; break
                if any_one:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                elif has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.mask:
                if a.val & ~a.mask:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                else:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = 1 if a.val != 0 else 0
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        if op == OP_RED_XOR:
            a = stack[sp - 1]
            wmask = mask_for_width(a.width)
            if wflag[sp - 1]:
                has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1; break
                if has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    red_parity = 0
                    for wi in range(WIDE_WORDS):
                        red_parity ^= popcount64(wv[(sp - 1) * WIDE_WORDS + wi]) & 1
                    stack[sp - 1].val = red_parity & 1; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.mask:
                stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = popcount64(<unsigned long long>(a.val & wmask)) & 1
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        if op == OP_RED_NAND:
            # A known-0 bit forces the result to definite 1 (NAND is
            # definite when the underlying AND is definitely 0) even when
            # other bits are x/z -- mirrors OP_RED_AND above and
            # sim/value.py's Value.reduce_nand(). The previous "any x/z
            # bit -> x" shortcut here missed that case (OP_RED_AND already
            # has this precision; OP_RED_NAND had its own, separately
            # naive implementation instead of reusing it).
            a = stack[sp - 1]
            wmask = mask_for_width(a.width)
            if wflag[sp - 1]:
                has_x = 0
                any_zero = 0
                wsp = a.width >> 6; bit_in_word = a.width & 63
                for wi in range(wsp):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1
                    if (~wv[(sp - 1) * WIDE_WORDS + wi]) & (~wm[(sp - 1) * WIDE_WORDS + wi]):
                        any_zero = 1
                if bit_in_word > 0 and wsp < WIDE_WORDS:
                    tail_mask = (<unsigned long long>1 << bit_in_word) - 1
                    if wm[(sp - 1) * WIDE_WORDS + wsp] & tail_mask: has_x = 1
                    if (~wv[(sp - 1) * WIDE_WORDS + wsp]) & (~wm[(sp - 1) * WIDE_WORDS + wsp]) & tail_mask:
                        any_zero = 1
                if any_zero:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                elif has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.mask:
                known_mask = wmask & ~a.mask
                if (a.val & known_mask) != known_mask:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                else:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = 0 if (a.val & wmask) == wmask else 1
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        if op == OP_RED_NOR:
            a = stack[sp - 1]
            if wflag[sp - 1]:
                any_one = 0
                for wi in range(WIDE_WORDS):
                    if wv[(sp - 1) * WIDE_WORDS + wi] & ~wm[(sp - 1) * WIDE_WORDS + wi]:
                        any_one = 1; break
                has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1; break
                if any_one:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                elif has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    stack[sp - 1].val = 1; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.mask:
                if a.val & ~a.mask:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 0
                else:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = 0 if a.val != 0 else 1
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        if op == OP_RED_XNOR:
            a = stack[sp - 1]
            wmask = mask_for_width(a.width)
            if wflag[sp - 1]:
                has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1; break
                if has_x:
                    stack[sp - 1].val = 0; stack[sp - 1].mask = 1
                else:
                    red_parity = 0
                    for wi in range(WIDE_WORDS):
                        red_parity ^= popcount64(wv[(sp - 1) * WIDE_WORDS + wi]) & 1
                    stack[sp - 1].val = 1 if (red_parity & 1) == 0 else 0; stack[sp - 1].mask = 0
                wflag[sp - 1] = 0
            elif a.mask:
                stack[sp - 1].val = 0; stack[sp - 1].mask = 1
            else:
                stack[sp - 1].val = 1 if (popcount64(<unsigned long long>(a.val & wmask)) & 1) == 0 else 0
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 1
            continue

        # ── Special expression ops ───────────────────────────────

        if op == OP_BIT_SELECT:
            sp -= 2
            b = stack[sp + 1]   # index (top, always narrow)
            a = stack[sp]       # target
            if b.mask == 0:
                i = <int>b.val
                if 0 <= i < a.width:
                    if wflag[sp]:
                        stack[sp].val = <long long>(_wide_extract(&wv[sp * WIDE_WORDS], WIDE_WORDS, i, 1))
                        stack[sp].mask = <long long>(_wide_extract(&wm[sp * WIDE_WORDS], WIDE_WORDS, i, 1))
                    else:
                        stack[sp].val = (a.val >> i) & 1
                        stack[sp].mask = (a.mask >> i) & 1
                else:
                    stack[sp].val = 0; stack[sp].mask = 1
            else:
                stack[sp].val = 0; stack[sp].mask = 1
            stack[sp].width = 1
            wflag[sp] = 0
            sp += 1
            continue

        if op == OP_RANGE_SELECT:
            sp -= 3
            b = stack[sp + 2]   # lsb (top)
            t = stack[sp + 1]   # msb
            if t.mask == 0 and b.mask == 0 and t.val - b.val + 1 > 0:
                _select_into(stack, sp, wv, wm, wflag, b.val, <int>(t.val - b.val + 1))
            else:
                _select_x(stack, sp, wv, wm, wflag, 1)
            sp += 1
            continue

        if op == OP_PART_SEL_UP or op == OP_PART_SEL_DOWN:
            # The base is a signed 64-bit value (see the compiler's PartSelect).
            sp -= 3
            t = stack[sp + 2]   # width (top)
            b = stack[sp + 1]   # base
            if t.mask == 0 and t.val > 0:
                if b.mask == 0:
                    _select_into(stack, sp, wv, wm, wflag,
                                 b.val if op == OP_PART_SEL_UP else b.val - t.val + 1, <int>t.val)
                else:
                    _select_x(stack, sp, wv, wm, wflag, <int>t.val)  # (was 1 bit wide)
            else:
                _select_x(stack, sp, wv, wm, wflag, 1)
            sp += 1
            continue

        if op == OP_CONCAT:
            n = arg1    # number of parts; TOS = LSB part, bottom = MSB part
            concat_rw = 0
            for wi in range(WIDE_WORDS):
                concat_rv[wi] = 0; concat_rm[wi] = 0
            i = 0
            while i < n:
                sp -= 1
                a = stack[sp]
                w = a.width
                # Insert part into concat_rv/rm at bit offset concat_rw
                wrd_off = concat_rw >> 6
                bit_off = concat_rw & 63
                if wflag[sp]:
                    # Wide part: insert word by word
                    for wi in range(WIDE_WORDS):
                        if wrd_off + wi < WIDE_WORDS:
                            if bit_off == 0:
                                concat_rv[wrd_off + wi] |= wv[sp * WIDE_WORDS + wi]
                                concat_rm[wrd_off + wi] |= wm[sp * WIDE_WORDS + wi]
                            else:
                                concat_rv[wrd_off + wi]     |= wv[sp * WIDE_WORDS + wi] << bit_off
                                concat_rm[wrd_off + wi]     |= wm[sp * WIDE_WORDS + wi] << bit_off
                                if wrd_off + wi + 1 < WIDE_WORDS:
                                    concat_rv[wrd_off + wi + 1] |= wv[sp * WIDE_WORDS + wi] >> (64 - bit_off)
                                    concat_rm[wrd_off + wi + 1] |= wm[sp * WIDE_WORDS + wi] >> (64 - bit_off)
                else:
                    if wrd_off < WIDE_WORDS:
                        if bit_off == 0:
                            concat_rv[wrd_off] |= <unsigned long long>(a.val)
                            concat_rm[wrd_off] |= <unsigned long long>(a.mask)
                        else:
                            concat_rv[wrd_off] |= (<unsigned long long>(a.val)) << bit_off
                            concat_rm[wrd_off] |= (<unsigned long long>(a.mask)) << bit_off
                            if wrd_off + 1 < WIDE_WORDS:
                                concat_rv[wrd_off + 1] |= (<unsigned long long>(a.val)) >> (64 - bit_off)
                                concat_rm[wrd_off + 1] |= (<unsigned long long>(a.mask)) >> (64 - bit_off)
                concat_rw += w
                i += 1
            # sp now = original_sp - n; write result here
            if concat_rw > 64:
                for wi in range(WIDE_WORDS):
                    wv[sp * WIDE_WORDS + wi] = concat_rv[wi]
                    wm[sp * WIDE_WORDS + wi] = concat_rm[wi]
                wflag[sp] = 1
                stack[sp].val = 0; stack[sp].mask = 0
            else:
                wflag[sp] = 0
                wmask = mask_for_width(concat_rw)
                stack[sp].val  = <long long>(concat_rv[0]) & wmask
                stack[sp].mask = <long long>(concat_rm[0]) & wmask
            stack[sp].width = concat_rw
            sp += 1
            continue

        if op == OP_REPLICATE:
            sp -= 1
            a = stack[sp]     # value to replicate; sp+1 after next decrement
            sp -= 1
            b = stack[sp]     # count
            if b.mask == 0:
                n = <int>b.val
                result_width = a.width * n
                if result_width > 64:
                    # Wide result: assemble in concat scratch buffers, then copy to wv/wm.
                    # Mirrors OP_CONCAT insert logic for both narrow and wide source values.
                    for wi in range(WIDE_WORDS):
                        concat_rv[wi] = 0; concat_rm[wi] = 0
                    for i in range(n):
                        wrd_off = (i * a.width) >> 6
                        bit_off = (i * a.width) & 63
                        if wflag[sp + 1]:
                            # Wide source (a.width > 64): insert word-by-word from wv
                            for wi in range(WIDE_WORDS):
                                if wrd_off + wi < WIDE_WORDS:
                                    if bit_off == 0:
                                        concat_rv[wrd_off + wi] |= wv[(sp + 1) * WIDE_WORDS + wi]
                                        concat_rm[wrd_off + wi] |= wm[(sp + 1) * WIDE_WORDS + wi]
                                    else:
                                        concat_rv[wrd_off + wi]     |= wv[(sp + 1) * WIDE_WORDS + wi] << bit_off
                                        concat_rm[wrd_off + wi]     |= wm[(sp + 1) * WIDE_WORDS + wi] << bit_off
                                        if wrd_off + wi + 1 < WIDE_WORDS:
                                            concat_rv[wrd_off + wi + 1] |= wv[(sp + 1) * WIDE_WORDS + wi] >> (64 - bit_off)
                                            concat_rm[wrd_off + wi + 1] |= wm[(sp + 1) * WIDE_WORDS + wi] >> (64 - bit_off)
                        else:
                            # Narrow source: insert from a.val/a.mask
                            if wrd_off < WIDE_WORDS:
                                if bit_off == 0:
                                    concat_rv[wrd_off] |= <unsigned long long>(a.val)
                                    concat_rm[wrd_off] |= <unsigned long long>(a.mask)
                                else:
                                    concat_rv[wrd_off] |= (<unsigned long long>(a.val)) << bit_off
                                    concat_rm[wrd_off] |= (<unsigned long long>(a.mask)) << bit_off
                                    if wrd_off + 1 < WIDE_WORDS:
                                        concat_rv[wrd_off + 1] |= (<unsigned long long>(a.val)) >> (64 - bit_off)
                                        concat_rm[wrd_off + 1] |= (<unsigned long long>(a.mask)) >> (64 - bit_off)
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = concat_rv[wi]
                        wm[sp * WIDE_WORDS + wi] = concat_rm[wi]
                    wflag[sp] = 1
                    stack[sp].val = 0; stack[sp].mask = 0
                else:
                    result_val = 0
                    result_mask = 0
                    for i in range(n):
                        result_val = (result_val << a.width) | a.val
                        result_mask = (result_mask << a.width) | a.mask
                    wmask = mask_for_width(result_width)
                    stack[sp].val = result_val & wmask
                    stack[sp].mask = result_mask & wmask
                    wflag[sp] = 0
            else:
                result_width = a.width
                stack[sp].val = 0
                stack[sp].mask = mask_for_width(a.width)
                wflag[sp] = 0
            stack[sp].width = result_width
            sp += 1
            continue

        # ── Control flow ─────────────────────────────────────────

        if op == OP_JUMP:
            pc = arg1
            continue

        if op == OP_JUMP_IF_ZERO:
            # A known-1 bit anywhere makes the condition definitely true
            # regardless of unrelated x/z bits elsewhere (mirrors
            # Value.reduce_or / TernaryOp in sim/evaluator.py). The
            # compiler pushes an if/while/for condition's raw value with no
            # forced 1-bit reduction (sim/vm/compiler.py's IfStatement/
            # WhileLoop/ForLoop cases just `_compile_expr(stmt.condition,
            # program)`), so the condition can be >64 bits wide -- the
            # narrow a.val/a.mask slot does not hold the real data in that
            # case (it lives in wv[]/wm[]), so wflag must be checked here,
            # same as OP_TERNARY above.
            sp -= 1
            if wflag[sp]:
                # Bound the scan by the value's OWN width, not the fixed
                # WIDE_WORDS buffer size -- a producer that only zeroes
                # words up to its own result width (the norm; several
                # producers, e.g. OP_BIT_NOT/OP_BIT_XNOR before their own
                # fix, left stale garbage in UNUSED higher words) would
                # otherwise be misread as "some bit set" by a consumer
                # that keeps scanning past the value's real extent. Mirrors
                # OP_RESIZE's identical top-word masking. Confirmed against
                # Icarus (cross-engine, vm-fast only) for `if ((cond ? a2 :
                # (~(-(a4 / (a5 | 1))))))`.
                a_nonzero = 0
                w = stack[sp].width
                if w > 0:
                    wsp = (w - 1) >> 6
                    for wi in range(WIDE_WORDS):
                        if wi > wsp:
                            break
                        if wi == wsp and (w & 63) != 0:
                            wtmp = mask_for_width(w & 63)
                        else:
                            wtmp = <unsigned long long>(-1)
                        if (wv[sp * WIDE_WORDS + wi] & wtmp) & ~(wm[sp * WIDE_WORDS + wi] & wtmp):
                            a_nonzero = 1
                            break
                if not a_nonzero:
                    pc = arg1
            else:
                a = stack[sp]
                if not (a.val & ~a.mask):
                    pc = arg1
            continue

        if op == OP_JUMP_IF_NONZERO:
            sp -= 1
            if wflag[sp]:
                # See OP_JUMP_IF_ZERO above for the width-bounding rationale.
                a_nonzero = 0
                w = stack[sp].width
                if w > 0:
                    wsp = (w - 1) >> 6
                    for wi in range(WIDE_WORDS):
                        if wi > wsp:
                            break
                        if wi == wsp and (w & 63) != 0:
                            wtmp = mask_for_width(w & 63)
                        else:
                            wtmp = <unsigned long long>(-1)
                        if (wv[sp * WIDE_WORDS + wi] & wtmp) & ~(wm[sp * WIDE_WORDS + wi] & wtmp):
                            a_nonzero = 1
                            break
                if a_nonzero:
                    pc = arg1
            else:
                a = stack[sp]
                if a.val & ~a.mask:
                    pc = arg1
            continue

        if op == OP_DUP:
            stack[sp] = stack[sp - 1]
            wflag[sp] = wflag[sp - 1]
            if wflag[sp - 1]:
                for wi in range(WIDE_WORDS):
                    wv[sp * WIDE_WORDS + wi] = wv[(sp - 1) * WIDE_WORDS + wi]
                    wm[sp * WIDE_WORDS + wi] = wm[(sp - 1) * WIDE_WORDS + wi]
            sp += 1
            continue

        if op == OP_POP:
            if sp > 0:
                sp -= 1
            continue

        if op == OP_NOP:
            continue

        # ── System tasks (need Python callback) ──────────────────

        if op == OP_SYS_DISPLAY:
            # arg1 packs: n_args in low 16 bits, fmt_id in high 16 bits
            n = arg1 & 0xFFFF
            arg2 = arg1 >> 16
            if disp_buf != NULL:
                i = _disp_push(disp_buf, disp_idx, disp_cap, arg2, n, 0, stack, sp - n, wflag, wv, wm)
                if i < 0:
                    # Out of memory growing the display buffer
                    nba_count[0] = nba_idx
                    dirty_count[0] = dirty_idx
                    if nba_mem_count != NULL:
                        nba_mem_count[0] = nba_mem_idx
                    if disp_pos != NULL:
                        disp_pos[0] = disp_idx
                    return 2
                disp_idx = i
            sp -= n
            continue

        if op == OP_SYS_FINISH:
            nba_count[0] = nba_idx
            dirty_count[0] = dirty_idx
            if nba_mem_count != NULL:
                nba_mem_count[0] = nba_mem_idx
            if disp_pos != NULL:
                disp_pos[0] = disp_idx
            return 1  # finish

        if op == OP_SYS_TIME:
            stack[sp].val = sim_time
            stack[sp].mask = 0
            stack[sp].width = 64
            sp += 1
            continue

        if op == OP_PROC_END:
            nba_count[0] = nba_idx
            dirty_count[0] = dirty_idx
            if nba_mem_count != NULL:
                nba_mem_count[0] = nba_mem_idx
            if disp_pos != NULL:
                disp_pos[0] = disp_idx
            return 0

        if op == OP_FUNC_CLOG2:
            # (Of the unsigned argument, every word of a wide one: it was a C
            # `int`, so 32'h8237ca94 read negative and gave 0, and a wide
            # argument its low word's.)
            a = stack[sp - 1]
            if wflag[sp - 1]:
                has_x = 0
                for wi in range(WIDE_WORDS):
                    if wm[(sp - 1) * WIDE_WORDS + wi]: has_x = 1; break
                wflag[sp - 1] = 0
                if has_x:
                    stack[sp - 1].val = 0
                    stack[sp - 1].mask = mask_for_width(32)
                else:
                    stack[sp - 1].val = _clog2_words(&wv[(sp - 1) * WIDE_WORDS], WIDE_WORDS)
                    stack[sp - 1].mask = 0
            elif a.mask:
                stack[sp - 1].val = 0
                stack[sp - 1].mask = mask_for_width(32)
            else:
                stack[sp - 1].val = _clog2_word(<unsigned long long>a.val & <unsigned long long>mask_for_width(a.width))
                stack[sp - 1].mask = 0
            stack[sp - 1].width = 32
            continue

        if op == OP_FUNC_IEEE_RANDOM:
            # (an x seed bit reads 0, as in Icarus; the seed is 32 bits: RESIZE before)
            stack[sp - 1].val = _ieee_random(stack[sp - 1].val & ~stack[sp - 1].mask, arg1)
            stack[sp - 1].mask = 0
            stack[sp - 1].width = 32
            continue

        if op == OP_CMP_CASEX:
            sp -= 2
            a = stack[sp]; b = stack[sp + 1]
            if wflag[sp] or wflag[sp + 1]:
                # Wide casex: promote narrow first (mirrors OP_CMP_EQ),
                # then compare word-by-word -- the narrow-only version
                # below silently compared just the LOW word of a >64-bit
                # selector/item pair, ignoring everything past bit 63.
                # Confirmed wrong (cross-engine, against the reference
                # oracle) for a casex whose selector and item literal were
                # both >64 bits.
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val & ~a.mask)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val & ~b.mask)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                # x/z bits in either operand are don't-care -- unlike
                # OP_CMP_EQ/NE, a casex/casez match is ALWAYS a definite
                # 0/1, never x (the x/z bits are the wildcard spec, not
                # genuine ambiguity).
                mismatch = 0
                for wi in range(WIDE_WORDS):
                    dc = wm[sp * WIDE_WORDS + wi] | wm[(sp + 1) * WIDE_WORDS + wi]
                    if (wv[sp * WIDE_WORDS + wi] ^ wv[(sp + 1) * WIDE_WORDS + wi]) & ~dc:
                        mismatch = 1; break
                stack[sp].val = 0 if mismatch else 1
                stack[sp].mask = 0
                wflag[sp] = 0
            else:
                new_mask = a.mask | b.mask
                stack[sp].val = 1 if ((a.val ^ b.val) & ~new_mask) == 0 else 0
                stack[sp].mask = 0
            stack[sp].width = 1
            sp += 1; continue

        if op == OP_CMP_CASEZ:
            # z bits (in either operand) are don't-care; the other bits
            # match as `===` (x matches only x).
            sp -= 2
            a = stack[sp]; b = stack[sp + 1]
            if wflag[sp] or wflag[sp + 1]:
                if not wflag[sp]:
                    wv[sp * WIDE_WORDS]      = <unsigned long long>(a.val)
                    wm[sp * WIDE_WORDS]      = <unsigned long long>(a.mask)
                    for wi in range(1, WIDE_WORDS): wv[sp * WIDE_WORDS + wi] = 0; wm[sp * WIDE_WORDS + wi] = 0
                if not wflag[sp + 1]:
                    wv[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.val)
                    wm[(sp + 1) * WIDE_WORDS]  = <unsigned long long>(b.mask)
                    for wi in range(1, WIDE_WORDS): wv[(sp + 1) * WIDE_WORDS + wi] = 0; wm[(sp + 1) * WIDE_WORDS + wi] = 0
                mismatch = 0
                for wi in range(WIDE_WORDS):
                    dc = (wv[sp * WIDE_WORDS + wi] & wm[sp * WIDE_WORDS + wi]) | (wv[(sp + 1) * WIDE_WORDS + wi] & wm[(sp + 1) * WIDE_WORDS + wi])
                    if ((wv[sp * WIDE_WORDS + wi] ^ wv[(sp + 1) * WIDE_WORDS + wi]) | (wm[sp * WIDE_WORDS + wi] ^ wm[(sp + 1) * WIDE_WORDS + wi])) & ~dc:
                        mismatch = 1; break
                stack[sp].val = 0 if mismatch else 1
                stack[sp].mask = 0
                wflag[sp] = 0
            else:
                new_mask = (a.val & a.mask) | (b.val & b.mask)
                stack[sp].val = 1 if (((a.val ^ b.val) | (a.mask ^ b.mask)) & ~new_mask) == 0 else 0
                stack[sp].mask = 0
            stack[sp].width = 1
            sp += 1; continue

        # ── Signed comparisons ────────────────────────────────────

        if op == OP_CMP_SLT or op == OP_CMP_SLE or op == OP_CMP_SGT or op == OP_CMP_SGE:
            sp -= 1; b = stack[sp]
            b_wide = wflag[sp]; wflag[sp] = 0
            sp -= 1; a = stack[sp]
            a_wide = wflag[sp]; wflag[sp] = 0
            has_x = 0
            if a.mask or b.mask:
                has_x = 1
            elif a_wide:
                for wi in range(WIDE_WORDS):
                    if wm[sp * WIDE_WORDS + wi]: has_x = 1; break
            if not has_x and b_wide:
                for wi in range(WIDE_WORDS):
                    if wm[(sp + 1) * WIDE_WORDS + wi]: has_x = 1; break
            if has_x:
                stack[sp].val = 0; stack[sp].mask = 1; stack[sp].width = 1
            elif a_wide or b_wide:
                with gil:
                    result_val = _wide_signed_cmp_py(
                        &wv[sp * WIDE_WORDS], a.width, a_wide, a.val,
                        &wv[(sp + 1) * WIDE_WORDS], b.width, b_wide, b.val,
                        op,
                    )
                stack[sp].val = result_val; stack[sp].mask = 0; stack[sp].width = 1
            else:
                # Sign-extend to 64-bit signed long long for comparison.
                # new_val = signed(a), new_mask = signed(b)  (reusing scratch vars)
                new_val = a.val
                if a.width > 0 and a.width < 64 and (a.val >> (a.width - 1)) & 1:
                    new_val = a.val - (<long long>1 << a.width)
                new_mask = b.val
                if b.width > 0 and b.width < 64 and (b.val >> (b.width - 1)) & 1:
                    new_mask = b.val - (<long long>1 << b.width)
                if op == OP_CMP_SLT:
                    result_val = 1 if new_val < new_mask else 0
                elif op == OP_CMP_SLE:
                    result_val = 1 if new_val <= new_mask else 0
                elif op == OP_CMP_SGT:
                    result_val = 1 if new_val > new_mask else 0
                else:
                    result_val = 1 if new_val >= new_mask else 0
                stack[sp].val = result_val; stack[sp].mask = 0; stack[sp].width = 1
            sp += 1; continue

        if op == OP_FUNC_RANDOM:
            # Push a pseudo-random 32-bit value (no Python interaction)
            stack[sp].val = <long long>(c_rand() & 0x7FFFFFFF) | (<long long>(c_rand() & 0x1) << 31)
            stack[sp].mask = 0
            stack[sp].width = 32
            sp += 1
            continue

        if op == OP_SYS_READMEM:
            # File I/O handled by Python interpreter path; skip in C fast path
            continue

        # ── Ternary merge ────────────────────────────────────────

        if op == OP_TERNARY:
            # Stack: [cond, true_val, false_val] → [result]
            sp -= 1
            b = stack[sp]       # false_val
            b_wide = wflag[sp]
            sp -= 1
            a = stack[sp]       # true_val
            a_wide = wflag[sp]
            sp -= 1
            t = stack[sp]       # cond
            t_wide = wflag[sp]
            if t_wide:
                # Condition itself may be >64 bits (e.g. a wide concat) --
                # the narrow t.val/t.mask slot does not hold the real data
                # in that case (it lives in wv[]/wm[]), so it must not be
                # consulted directly. Bound the scan by the condition's OWN
                # width -- see the identical OP_JUMP_IF_ZERO fix for the
                # full rationale (a producer's stale garbage in unused
                # higher words would otherwise be misread as x or a known-1
                # bit here).
                cond_known1 = 0
                has_x = 0
                w = t.width
                if w > 0:
                    wsp = (w - 1) >> 6
                    for wi in range(WIDE_WORDS):
                        if wi > wsp:
                            break
                        if wi == wsp and (w & 63) != 0:
                            wtmp = mask_for_width(w & 63)
                        else:
                            wtmp = <unsigned long long>(-1)
                        if wm[sp * WIDE_WORDS + wi] & wtmp: has_x = 1
                        if (wv[sp * WIDE_WORDS + wi] & wtmp) & ~(wm[sp * WIDE_WORDS + wi] & wtmp): cond_known1 = 1
                cond_defined_zero = (cond_known1 == 0) and (has_x == 0)
            else:
                cond_known1 = 1 if (t.val & ~t.mask) else 0
                cond_defined_zero = 1 if (t.mask == 0 and t.val == 0) else 0
            # A known-1 bit anywhere makes the condition definitely true
            # regardless of unrelated x/z bits elsewhere (mirrors
            # Value.reduce_or / TernaryOp in sim/evaluator.py) -- checking
            # raw full-definedness here treated ANY x/z bit as ambiguous
            # (triggering the merge branch below) even when a known-1 bit
            # elsewhere already determined the outcome.
            if cond_known1:
                stack[sp] = a
                wflag[sp] = a_wide
                if a_wide:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = wv[(sp + 1) * WIDE_WORDS + wi]
                        wm[sp * WIDE_WORDS + wi] = wm[(sp + 1) * WIDE_WORDS + wi]
            elif cond_defined_zero:
                stack[sp] = b
                wflag[sp] = b_wide
                if b_wide:
                    for wi in range(WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = wv[(sp + 2) * WIDE_WORDS + wi]
                        wm[sp * WIDE_WORDS + wi] = wm[(sp + 2) * WIDE_WORDS + wi]
            elif a_wide or b_wide:
                # Condition has x/z with wide operands: merge bit by bit.
                # A bit only agrees when it is KNOWN in both branches and
                # has the same value -- two x/z bits do NOT agree just
                # because their (val, mask) representation happens to
                # match (see sim/evaluator.py's _merge_xz for the full
                # rationale; confirmed against Icarus).
                w = a.width if a.width > b.width else b.width
                wflag[sp] = 1
                for wi in range(WIDE_WORDS):
                    av_w = wv[(sp + 1) * WIDE_WORDS + wi] if a_wide else (<unsigned long long>a.val if wi == 0 else 0)
                    am_w = wm[(sp + 1) * WIDE_WORDS + wi] if a_wide else (<unsigned long long>a.mask if wi == 0 else 0)
                    bv_w = wv[(sp + 2) * WIDE_WORDS + wi] if b_wide else (<unsigned long long>b.val if wi == 0 else 0)
                    bm_w = wm[(sp + 2) * WIDE_WORDS + wi] if b_wide else (<unsigned long long>b.mask if wi == 0 else 0)
                    agree_word = (~am_w) & (~bm_w) & (~(av_w ^ bv_w))
                    wm[sp * WIDE_WORDS + wi] = ~agree_word
                    # (a bit z in both branches stays z)
                    wv[sp * WIDE_WORDS + wi] = (av_w & bv_w & agree_word) | (av_w & am_w & bv_w & bm_w)
                # Mask result to w bits
                wsp = w >> 6; bit_in_word = w & 63
                if bit_in_word > 0 and wsp < WIDE_WORDS:
                    wm[sp * WIDE_WORDS + wsp] &= (<unsigned long long>1 << bit_in_word) - 1
                    wv[sp * WIDE_WORDS + wsp] &= (<unsigned long long>1 << bit_in_word) - 1
                    for wi in range(wsp + 1, WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0
                else:
                    for wi in range(wsp, WIDE_WORDS):
                        wv[sp * WIDE_WORDS + wi] = 0
                        wm[sp * WIDE_WORDS + wi] = 0
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = <long long>wm[sp * WIDE_WORDS]
                stack[sp].width = w
            else:
                # Condition has x/z with narrow operands: merge bit by
                # bit, same agreement rule as the wide branch above.
                w = a.width if a.width > b.width else b.width
                wmask = mask_for_width(w)
                agree = (~a.mask) & (~b.mask) & (~(a.val ^ b.val)) & wmask
                new_mask = ~agree & wmask
                stack[sp].val = ((a.val & b.val & ~new_mask) | (a.val & a.mask & b.val & b.mask)) & wmask
                stack[sp].mask = new_mask
                stack[sp].width = w
                wflag[sp] = 0
            sp += 1
            continue

        # ── Monitor (buffer output like display) ─────────────────

        if op == OP_SYS_MONITOR:
            n = arg1 & 0xFFFF
            arg2 = arg1 >> 16
            if disp_buf != NULL:
                i = _disp_push(disp_buf, disp_idx, disp_cap, arg2, n, 1, stack, sp - n, wflag, wv, wm)
                if i < 0:
                    # Out of memory growing the display buffer
                    nba_count[0] = nba_idx
                    dirty_count[0] = dirty_idx
                    if nba_mem_count != NULL:
                        nba_mem_count[0] = nba_mem_idx
                    if disp_pos != NULL:
                        disp_pos[0] = disp_idx
                    return 2
                disp_idx = i
            sp -= n
            continue

        # ── Memory array operations ──────────────────────────────

        if op == OP_LOAD_MEM:
            # arg1 = mem_id, TOS = index → push mem[index]
            sp -= 1
            b = stack[sp]     # index
            if mem_val != NULL and b.mask == 0 and arg1 < mem_count:
                i = <int>b.val
                if 0 <= i < mem_depth[arg1]:
                    n = mem_base[arg1] + i
                    stack[sp].val = mem_val[n]
                    stack[sp].mask = mem_mask[n]
                    stack[sp].width = mem_elem_width[arg1]
                else:
                    w = mem_elem_width[arg1]
                    stack[sp].val = 0; stack[sp].mask = mask_for_width(w); stack[sp].width = w
            else:
                w = mem_elem_width[arg1] if (mem_val != NULL and arg1 < mem_count) else 1
                stack[sp].val = 0; stack[sp].mask = mask_for_width(w); stack[sp].width = w
            wflag[sp] = 0  # memory elements are always narrow
            sp += 1
            continue

        if op == OP_STORE_MEM:
            # arg1 = mem_id (low 16) | (marker_sid << 16)
            sp -= 1
            b = stack[sp]     # index
            sp -= 1
            a = stack[sp]     # value
            if wflag[sp]:
                # A wide (>64-bit) value: the narrow slot can be stale (after
                # a wide RESIZE/TERNARY); its low word is in wv/wm. (A wide
                # ternary into a narrow memory element stored 0.)
                a.val = <long long>wv[sp * WIDE_WORDS]
                a.mask = <long long>wm[sp * WIDE_WORDS]
            mid = arg1 & 0xFFFF
            marker_sid = arg1 >> 16
            if mem_val != NULL and b.mask == 0 and mid < mem_count:
                i = <int>b.val
                if 0 <= i < mem_depth[mid]:
                    n = mem_base[mid] + i
                    w = mem_elem_width[mid]
                    wmask = mask_for_width(w)
                    new_val = a.val & wmask
                    new_mask = a.mask & wmask
                    if mem_val[n] != new_val or mem_mask[n] != new_mask:
                        mem_val[n] = new_val
                        mem_mask[n] = new_mask
                        # Mark memory marker signal dirty for combo re-eval
                        if dirty_mark[marker_sid] == 0 and dirty_idx < dirty_max:
                            dirty_mark[marker_sid] = 1
                            dirty_buf[dirty_idx] = marker_sid
                            dirty_idx += 1
            continue

        if op == OP_NBA_MEM:
            # arg1 = mem_id (low 16) | (marker_sid << 16)
            sp -= 1
            b = stack[sp]     # index
            sp -= 1
            a = stack[sp]     # value
            if wflag[sp]:
                # A wide (>64-bit) value: the narrow slot can be stale (after
                # a wide RESIZE/TERNARY); its low word is in wv/wm. (A wide
                # ternary into a narrow memory element stored 0.)
                a.val = <long long>wv[sp * WIDE_WORDS]
                a.mask = <long long>wm[sp * WIDE_WORDS]
            mid = arg1 & 0xFFFF
            if mem_val != NULL and b.mask == 0 and mid < mem_count:
                i = <int>b.val
                if 0 <= i < mem_depth[mid]:
                    w = mem_elem_width[mid]
                    wmask = mask_for_width(w)
                    if nba_mem_buf != NULL and nba_mem_idx < nba_mem_max:
                        # Queue the memory NBA for later application
                        nba_mem_buf[nba_mem_idx].mem_id = arg1  # encode marker_sid in upper bits
                        nba_mem_buf[nba_mem_idx].addr = i
                        nba_mem_buf[nba_mem_idx].val = a.val & wmask
                        nba_mem_buf[nba_mem_idx].mask = a.mask & wmask
                        nba_mem_buf[nba_mem_idx].wbits = wmask
                        nba_mem_idx += 1
                    elif nba_mem_buf != NULL:
                        # NBA memory buffer overflow — signal data loss
                        nba_count[0] = nba_idx
                        dirty_count[0] = dirty_idx
                        if nba_mem_count != NULL:
                            nba_mem_count[0] = nba_mem_idx
                        if disp_pos != NULL:
                            disp_pos[0] = disp_idx
                        return 2
                    else:
                        # No NBA buffer: apply immediately (standalone wrapper path)
                        n = mem_base[mid] + i
                        mem_val[n] = a.val & wmask
                        mem_mask[n] = a.mask & wmask
            continue

        if op == OP_STORE_MEM_RANGE:
            # Blocking partial memory write.
            # arg1 = mem_id (low 16) | (marker_sid << 16)
            # stack: [val, idx, msb, lsb] — lsb on top
            sp -= 1; t = stack[sp]   # lsb
            sp -= 1; b = stack[sp]   # msb
            sp -= 1; a = stack[sp]   # idx (array index)
            sp -= 1                   # val is now at stack[sp]
            if wflag[sp]:
                # (A wide value's narrow slot can be stale; see OP_STORE_MEM.)
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = <long long>wm[sp * WIDE_WORDS]
            mid = arg1 & 0xFFFF
            marker_sid = arg1 >> 16
            if mem_val != NULL and t.mask == 0 and b.mask == 0 and a.mask == 0 and mid < mem_count:
                i = <int>a.val
                if 0 <= i < mem_depth[mid]:
                    n = mem_base[mid] + i
                    w = mem_elem_width[mid]
                    wmask = mask_for_width(w)
                    _clip_mem_range(stack, sp, &b, &t, w)
                    # Bit-range mask for bits [msb:lsb]
                    new_val = mask_for_width(<int>b.val + 1) ^ mask_for_width(<int>t.val)
                    new_val = new_val & wmask
                    # Shifted val/mask into range position
                    result_val = (stack[sp].val << <int>t.val) & new_val
                    result_mask = (stack[sp].mask << <int>t.val) & new_val
                    # Merge: keep bits outside range from current element
                    result_val = (mem_val[n] & ~new_val) | result_val
                    result_mask = (mem_mask[n] & ~new_val) | result_mask
                    if mem_val[n] != result_val or mem_mask[n] != result_mask:
                        mem_val[n] = result_val
                        mem_mask[n] = result_mask
                        if dirty_mark[marker_sid] == 0 and dirty_idx < dirty_max:
                            dirty_mark[marker_sid] = 1
                            dirty_buf[dirty_idx] = marker_sid
                            dirty_idx += 1
            continue

        if op == OP_NBA_MEM_RANGE:
            # Non-blocking partial memory write.
            # arg1 = mem_id (low 16) | (marker_sid << 16)
            # stack: [val, idx, msb, lsb] — lsb on top
            # Queued into the same buffer as whole-element memory NBAs (with
            # `wbits` = the range), so both apply at the NBA phase in program
            # order. (This used to apply immediately, like a blocking write:
            # `m[i][3:0] <= x; q <= m[i];` gave q the new bits, and other
            # processes in the same delta saw them too.)
            sp -= 1; t = stack[sp]   # lsb
            sp -= 1; b = stack[sp]   # msb
            sp -= 1; a = stack[sp]   # idx
            sp -= 1                   # val at stack[sp]
            if wflag[sp]:
                # (A wide value's narrow slot can be stale; see OP_STORE_MEM.)
                stack[sp].val = <long long>wv[sp * WIDE_WORDS]
                stack[sp].mask = <long long>wm[sp * WIDE_WORDS]
            mid = arg1 & 0xFFFF
            marker_sid = arg1 >> 16
            if mem_val != NULL and t.mask == 0 and b.mask == 0 and a.mask == 0 and mid < mem_count:
                i = <int>a.val
                if 0 <= i < mem_depth[mid]:
                    n = mem_base[mid] + i
                    w = mem_elem_width[mid]
                    wmask = mask_for_width(w)
                    _clip_mem_range(stack, sp, &b, &t, w)
                    new_val = mask_for_width(<int>b.val + 1) ^ mask_for_width(<int>t.val)
                    new_val = new_val & wmask
                    result_val = (stack[sp].val << <int>t.val) & new_val
                    result_mask = (stack[sp].mask << <int>t.val) & new_val
                    if nba_mem_buf != NULL and nba_mem_idx < nba_mem_max:
                        nba_mem_buf[nba_mem_idx].mem_id = arg1  # encode marker_sid in upper bits
                        nba_mem_buf[nba_mem_idx].addr = i
                        nba_mem_buf[nba_mem_idx].val = result_val
                        nba_mem_buf[nba_mem_idx].mask = result_mask
                        nba_mem_buf[nba_mem_idx].wbits = new_val
                        nba_mem_idx += 1
                    elif nba_mem_buf != NULL:
                        # NBA memory buffer overflow — signal data loss
                        nba_count[0] = nba_idx
                        dirty_count[0] = dirty_idx
                        if nba_mem_count != NULL:
                            nba_mem_count[0] = nba_mem_idx
                        if disp_pos != NULL:
                            disp_pos[0] = disp_idx
                        return 2
                    else:
                        # No NBA buffer: apply immediately (standalone wrapper path)
                        result_val = (mem_val[n] & ~new_val) | result_val
                        result_mask = (mem_mask[n] & ~new_val) | result_mask
                        if mem_val[n] != result_val or mem_mask[n] != result_mask:
                            mem_val[n] = result_val
                            mem_mask[n] = result_mask
                            if dirty_mark[marker_sid] == 0 and dirty_idx < dirty_max:
                                dirty_mark[marker_sid] = 1
                                dirty_buf[dirty_idx] = marker_sid
                                dirty_idx += 1
            continue

    # Fell off end of program
    nba_count[0] = nba_idx
    dirty_count[0] = dirty_idx
    if nba_mem_count != NULL:
        nba_mem_count[0] = nba_mem_idx
    if disp_pos != NULL:
        disp_pos[0] = disp_idx
    return 0


# ── Continuous-assign multi-pass propagation ─────────────────────────

cdef inline int _changed_buf_push(DeltaCtx *dc, int sid, int *p_changed_count) noexcept nogil:
    """Push *sid* onto dc.changed_buf, growing it via realloc if full.

    changed_buf's initial allocation is dc.sig_count entries (the common
    case: each signal changes at most once per delta cycle), but that is
    NOT a safe upper bound on how many times it can be written across a
    single run_delta_loop() call: _propagate_cont_assigns's own
    diamond-propagation re-queueing (see its docstring -- a signal's
    is_changed flag is deliberately cleared at the start of a pass so it
    can be re-pushed if a later continuous assign in the SAME pass dirties
    it again) means the same signal ID can appear in changed_buf many
    times over. This was a genuine heap-buffer-overflow crash (confirmed
    via valgrind, see notes/developer/known_issues.md's vm-fast heap-corruption
    entry) before this fix: every push site wrote `changed_buf[changed_
    count]` with no bounds check at all, silently corrupting adjacent
    heap memory once a design's continuous-assign dependency shape caused
    enough re-queueing (a minimal repro needs only 6 signals / 3
    processes / a 2-level cross-process dependency chain). There's no
    tight, always-safe sig_count-based cap to fall back to instead (worst
    case scales with sig_count * delta_limit, the latter defaulting to
    10,000) -- growing on demand is the only approach that's both correct
    and doesn't waste memory on designs that never need it.

    Returns 0 on success, 3 if realloc fails (out of memory) -- a
    DISTINCT status from this file's existing status==2 ("NBA/display
    capacity exceeded", a fixed compile-time cap meant to be bumped and
    rebuilt) convention, since this is genuine memory exhaustion during
    on-demand growth, not a capacity constant to increase. Lets the
    Python layer raise a clear, accurately-worded error instead of
    corrupting memory or aborting.
    """
    cdef int new_cap
    cdef int *new_buf
    if p_changed_count[0] >= dc.changed_cap:
        new_cap = dc.changed_cap * 2 if dc.changed_cap > 0 else 16
        new_buf = <int *>realloc(dc.changed_buf, new_cap * sizeof(int))
        if new_buf == NULL:
            return 3
        dc.changed_buf = new_buf
        dc.changed_cap = new_cap
    dc.changed_buf[p_changed_count[0]] = sid
    p_changed_count[0] += 1
    return 0


cdef int _compare_ca_indices(const void *a, const void *b) noexcept nogil:
    """Keep each propagation pass in the original continuous-assign order."""
    cdef int left = (<int *>a)[0]
    cdef int right = (<int *>b)[0]
    return (left > right) - (left < right)


cdef inline int _first_set_bit64(unsigned long long value) noexcept nogil:
    """Index of the least significant set bit; caller supplies a nonzero word."""
    cdef int bit = 0
    if (value & <unsigned long long>0xffffffff) == 0:
        bit += 32
        value >>= 32
    if (value & 0xffff) == 0:
        bit += 16
        value >>= 16
    if (value & 0xff) == 0:
        bit += 8
        value >>= 8
    if (value & 0xf) == 0:
        bit += 4
        value >>= 4
    if (value & 0x3) == 0:
        bit += 2
        value >>= 2
    if (value & 0x1) == 0:
        bit += 1
    return bit


cdef inline void _enqueue_cont_topo(DeltaCtx *dc, int sid, int *first, int *last) noexcept nogil:
    """Mark dependency ranks in a two-level bitset; OR deduplicates candidates."""
    cdef int j, rank, word, group
    for j in range(dc.cont_rev_offset[sid], dc.cont_rev_offset[sid + 1]):
        rank = dc.cont_topo_rank[dc.cont_rev_indices[j]]
        word = rank >> 6
        group = word >> 6
        dc.cont_topo_words[word] |= (<unsigned long long>1) << (rank & 63)
        dc.cont_topo_groups[group] |= (<unsigned long long>1) << (word & 63)
        if group < first[0]:
            first[0] = group
        if group > last[0]:
            last[0] = group


cdef int _propagate_cont_topo(DeltaCtx *dc, int *p_changed_count) noexcept nogil:
    """Evaluate each affected assignment once, after all affected predecessors.

    Only enabled for proven-pure DAGs with no procedural observers of their
    destinations. The same bytecode executor retains width and X/Z semantics.
    """
    cdef int changed_count = p_changed_count[0]
    cdef int group = dc.cont_topo_group_count, last = -1
    cdef int rank, word, bit, pid, off, sid, j
    cdef int dirty_room, nba_room, status = 0
    for j in range(changed_count):
        _enqueue_cont_topo(dc, dc.changed_buf[j], &group, &last)
    while group <= last:
        if dc.cont_topo_groups[group] == 0:
            group += 1
            continue
        bit = _first_set_bit64(dc.cont_topo_groups[group])
        word = (group << 6) + bit
        rank = (word << 6) + _first_set_bit64(dc.cont_topo_words[word])
        dc.cont_topo_words[word] &= dc.cont_topo_words[word] - 1
        if dc.cont_topo_words[word] == 0:
            dc.cont_topo_groups[group] &= ~((<unsigned long long>1) << bit)
        pid = dc.cont_topo_procs[rank]
        off = dc.prog_offset[pid]
        dirty_room = dc.dirty_cap
        nba_room = 0
        status = _execute_core(
            &dc.all_ops[off], &dc.all_a1[off], dc.prog_length[pid],
            dc.sig_val, dc.sig_mask, dc.sig_width, dc.sig_count,
            dc.const_val, dc.const_mask, dc.const_width, dc.const_count,
            dc.nba_buf, &nba_room, dc.dirty_buf, &dirty_room, dc.dirty_mark, dc.sim_time,
            dc.mem_val, dc.mem_mask, dc.mem_elem_width,
            dc.mem_depth, dc.mem_base, dc.mem_count, NULL, NULL,
            dc.disp_buf, dc.disp_pos, dc.disp_cap,
            &dc.wctx if dc.wctx.sig_offset != NULL else NULL,
        )
        for j in range(dirty_room):
            dc.dirty_mark[dc.dirty_buf[j]] = 0
        if status != 0:
            break
        for j in range(dirty_room):
            sid = dc.dirty_buf[j]
            if not dc.is_changed[sid]:
                dc.is_changed[sid] = 1
                status = _changed_buf_push(dc, sid, &changed_count)
                if status != 0:
                    break
            _enqueue_cont_topo(dc, sid, &group, &last)
        if status != 0:
            break
    # Successful execution consumes all bits. Clear pending work on errors too.
    if status != 0:
        memset(dc.cont_topo_words, 0, ((dc.cont_count + 63) // 64) * sizeof(unsigned long long))
        memset(dc.cont_topo_groups, 0, dc.cont_topo_group_count * sizeof(unsigned long long))
    p_changed_count[0] = changed_count if status == 0 else 0
    return status


cdef int _propagate_cont_assigns(DeltaCtx *dc, int *p_changed_count) noexcept nogil:
    """Propagate continuous assigns to convergence using a worklist.

    The reverse sensitivity index selects only assignments that read a signal
    changed in the current pass. Candidates execute in their original order;
    newly changed signals form the next pass, preserving diamond reactivation.

    Returns 0 = converged, 1 = $finish, 2 = buffer overflow.
    *p_changed_count is updated with the final changed count.
    """
    cdef int changed_count = p_changed_count[0]
    cdef int ca_new_start, ca_iter
    cdef int j, c, pid, sid, off, plen, status, candidate_count
    cdef int dirty_room, nba_room
    cdef int work_lo = 0, work_hi = changed_count

    if dc.cont_topo_depth > 0:
        return _propagate_cont_topo(dc, p_changed_count)

    for ca_iter in range(dc.delta_limit):
        ca_new_start = changed_count
        candidate_count = 0

        # The per-signal lists are already sorted. If a pass has several
        # changed signals, sort the merged candidates to preserve the old
        # declaration-order execution and last-assignment behavior.
        for j in range(work_lo, work_hi):
            sid = dc.changed_buf[j]
            for c in range(dc.cont_rev_offset[sid], dc.cont_rev_offset[sid + 1]):
                pid = dc.cont_rev_indices[c]
                if not dc.cont_ready[pid]:
                    dc.cont_ready[pid] = 1
                    dc.cont_work[candidate_count] = pid
                    candidate_count += 1
        if work_hi - work_lo > 1 and candidate_count > 1:
            qsort(dc.cont_work, candidate_count, sizeof(int), _compare_ca_indices)
        for j in range(candidate_count):
            dc.cont_ready[dc.cont_work[j]] = 0

        # Clear is_changed for the current work batch BEFORE firing CAs so that
        # a signal already in this pass can be re-queued if a later CA
        # updates it again in the same pass (multi-path / diamond propagation).
        for j in range(work_lo, work_hi):
            dc.is_changed[dc.changed_buf[j]] = 0

        for c in range(candidate_count):
            pid = dc.cont_indices[dc.cont_work[c]]
            off = dc.prog_offset[pid]
            plen = dc.prog_length[pid]
            dirty_room = dc.dirty_cap
            nba_room = 0
            status = _execute_core(
                &dc.all_ops[off], &dc.all_a1[off], plen,
                dc.sig_val, dc.sig_mask, dc.sig_width, dc.sig_count,
                dc.const_val, dc.const_mask, dc.const_width, dc.const_count,
                dc.nba_buf, &nba_room,
                dc.dirty_buf, &dirty_room, dc.dirty_mark,
                dc.sim_time,
                dc.mem_val, dc.mem_mask, dc.mem_elem_width,
                dc.mem_depth, dc.mem_base, dc.mem_count,
                NULL, NULL,
                dc.disp_buf, dc.disp_pos, dc.disp_cap,
                &dc.wctx if dc.wctx.sig_offset != NULL else NULL,
            )
            for j in range(dirty_room):
                dc.dirty_mark[dc.dirty_buf[j]] = 0
            if status != 0:
                p_changed_count[0] = 0
                return status
            for j in range(dirty_room):
                sid = dc.dirty_buf[j]
                if not dc.is_changed[sid]:
                    dc.is_changed[sid] = 1
                    status = _changed_buf_push(dc, sid, &changed_count)
                    if status != 0:
                        break
            if status != 0:
                p_changed_count[0] = 0
                return status

        if changed_count == ca_new_start:
            break  # converged — no new signals dirtied this pass

        # Advance the work range to signals changed by this pass.
        work_lo = ca_new_start
        work_hi = changed_count

    p_changed_count[0] = changed_count
    return 0


# ── Full delta-cycle loop in C ───────────────────────────────────────

cdef int _run_delta_loop_core(DeltaCtx *dc, int *p_changed_count) noexcept nogil:
    """Run the complete delta cycle loop without touching Python.

    Phase 0 — run dirty continuous assigns on the initial changed set
              (propagates event-driven signal changes through assign nets).
    Phase 1 — iterate: collect triggered → execute → apply NBAs →
              run dirty continuous assigns → repeat until convergence.

    Returns  0 = converged,  1 = $finish,  -1 = delta limit exceeded.
    A $finish stops only the process that ran it: the time step still
    completes (other triggered processes, NBAs, settling), then 1 is
    returned -- as in Icarus. (It used to return at once, dropping the rest
    of the step.)
    The caller supplies (and owns) all buffers through *dc*.
    """
    cdef int delta = 0, finished = 0
    cdef int changed_count = p_changed_count[0]
    cdef int triggered_count, total_nba_count, total_nba_mem_count
    cdef int i, j, c, sid, esid, pid, off, plen, status
    cdef int nba_room, dirty_room, nba_mem_room
    cdef int hit, etype, seq_lo, seq_hi
    cdef long long v, m, rm, new_v, new_m
    cdef int old_bit, old_x, new_bit, new_x
    cdef int n_flat
    cdef int mid, marker_sid
    cdef int p_lsb, p_n, p_wrd_off, p_bit_in_word, p_bits_here
    cdef unsigned long long p_wmask, p_old_v, p_old_m, p_new_v, p_new_m

    # ── Phase 0: propagate event changes through continuous assigns ──
    # Multi-pass worklist: propagates CA chains regardless of cont_indices order.
    # Matches vm_scheduler._propagate_continuous semantics.
    if changed_count > 0 and dc.cont_count > 0:
        status = _propagate_cont_assigns(dc, &changed_count)
        if status != 0:
            p_changed_count[0] = 0
            return status

    # (NBAs a held call left queued: applied by this one's first delta.)
    total_nba_count = dc.held_nba_count
    total_nba_mem_count = dc.held_nba_mem_count

    # ── Phase 1: delta cycle iterations ──────────────────────────
    while True:
        delta += 1
        if delta > dc.delta_limit:
            p_changed_count[0] = changed_count
            return -1

        # ── Collect triggered procs ──
        triggered_count = 0
        seq_lo = dc.proc_count
        seq_hi = -1
        if delta == 1 and dc.all_combos_first:
            # (The ones that run at time 0: always_comb/always_latch.)
            for pid in range(dc.proc_count):
                if dc.proc_starts[pid] and not dc.trig_flag[pid]:
                    dc.trig_flag[pid] = 1
                    dc.triggered_buf[triggered_count] = pid
                    triggered_count += 1
        for c in range(changed_count):
            sid = dc.changed_buf[c]
            for j in range(dc.sens_offset[sid], dc.sens_offset[sid + 1]):
                pid = dc.sens_procs[j]
                # (Not a combinational proc's own change: IEEE 1364-2005
                # 9.7.5 -- it isn't waiting at @* while it runs.)
                if dc.proc_is_combo[pid] and not dc.seq_only and not dc.trig_flag[pid] and dc.own_pid[sid] != pid:
                    dc.trig_flag[pid] = 1
                    dc.triggered_buf[triggered_count] = pid
                    triggered_count += 1
                elif dc.proc_is_seq[pid] and not dc.seq_fired[pid] and not dc.trig_flag[pid]:
                    # Check edge conditions for this sequential proc
                    hit = 0
                    for i in range(dc.edge_offset[pid], dc.edge_offset[pid + 1]):
                        etype = dc.edge_types[i]
                        esid = dc.edge_sigs[i]
                        old_bit = <int>(dc.snap_val[esid] & 1)
                        old_x = 1 if (dc.snap_mask[esid] & 1) else 0
                        if dc.wctx.sig_offset != NULL and dc.wctx.sig_offset[esid] >= 0:
                            # (A wide signal: its word 0 -- see take_snapshot.)
                            new_bit = <int>(dc.wctx.sig_val[dc.wctx.sig_offset[esid]] & 1)
                            new_x = 1 if (dc.wctx.sig_mask[dc.wctx.sig_offset[esid]] & 1) else 0
                        else:
                            new_bit = <int>(dc.sig_val[esid] & 1)
                            new_x = 1 if (dc.sig_mask[esid] & 1) else 0
                        # 0->x / 1->x count too (IEEE 1364 9.7.2).
                        if etype == 0:   # posedge
                            if (not new_x and new_bit == 1 and (old_x or old_bit == 0)) or (new_x and not old_x and old_bit == 0):
                                hit = 1
                                break
                        else:            # negedge
                            if (not new_x and new_bit == 0 and (old_x or old_bit == 1)) or (new_x and not old_x and old_bit == 1):
                                hit = 1
                                break
                    if hit:
                        # (Queued after the loop, in process order.)
                        dc.seq_fired[pid] = 1
                        dc.trig_flag[pid] = 2
                        if pid < seq_lo:
                            seq_lo = pid
                        if pid > seq_hi:
                            seq_hi = pid
        # The clocked processes the changes fired, after the combinational
        # ones and in process order (as vm's `_collect_triggered`): not in
        # the order their signals changed -- a child's `@(posedge clk)` on
        # its port's copy of clk ran after its parent's (ivtest pr587).
        for pid in range(seq_lo, seq_hi + 1):
            if dc.trig_flag[pid] == 2:
                dc.trig_flag[pid] = 1
                dc.triggered_buf[triggered_count] = pid
                triggered_count += 1

        if triggered_count == 0 and dc.seq_only:
            break
        if triggered_count == 0 and (
            dc.nba_hold
            or (
                total_nba_count == 0
                and total_nba_mem_count == 0
                and (dc.wctx.nba_count == NULL or dc.wctx.nba_count[0] == 0)
                and (dc.wctx.nba_part_count == NULL or dc.wctx.nba_part_count[0] == 0)
            )
        ):
            break

        # Clear triggered flags (reusable next delta)
        for i in range(triggered_count):
            dc.trig_flag[dc.triggered_buf[i]] = 0

        # Clear old changed set (seq_only: kept, for the next call)
        if not dc.seq_only:
            for i in range(changed_count):
                dc.is_changed[dc.changed_buf[i]] = 0
                dc.own_pid[dc.changed_buf[i]] = -1
            changed_count = 0

        # ── Execute all triggered procs ──
        # (NBAs accumulate in nba_buf/nba_mem_buf until applied below.)
        for i in range(triggered_count):
            pid = dc.triggered_buf[i]
            off = dc.prog_offset[pid]
            plen = dc.prog_length[pid]

            # dirty_buf is reused per-proc; nba_buf accumulates
            nba_room = dc.nba_cap - total_nba_count
            if nba_room < 0:
                nba_room = 0
            dirty_room = dc.dirty_cap
            nba_mem_room = dc.nba_mem_cap - total_nba_mem_count
            if nba_mem_room < 0:
                nba_mem_room = 0

            status = _execute_core(
                &dc.all_ops[off], &dc.all_a1[off], plen,
                dc.sig_val, dc.sig_mask, dc.sig_width, dc.sig_count,
                dc.const_val, dc.const_mask, dc.const_width, dc.const_count,
                &dc.nba_buf[total_nba_count], &nba_room,
                dc.dirty_buf, &dirty_room, dc.dirty_mark,
                dc.sim_time,
                dc.mem_val, dc.mem_mask, dc.mem_elem_width,
                dc.mem_depth, dc.mem_base, dc.mem_count,
                &dc.nba_mem_buf[total_nba_mem_count] if dc.nba_mem_buf != NULL else NULL,
                &nba_mem_room if dc.nba_mem_buf != NULL else NULL,
                dc.disp_buf, dc.disp_pos, dc.disp_cap,
                &dc.wctx if dc.wctx.sig_offset != NULL else NULL,
            )
            for j in range(dirty_room):
                dc.dirty_mark[dc.dirty_buf[j]] = 0
            total_nba_count += nba_room
            if dc.nba_mem_buf != NULL:
                total_nba_mem_count += nba_mem_room

            # Keep execution status separate from dirty-buffer growth status:
            # a successful push must not erase $finish or an execution error.
            if status == 1:
                finished = 1
            elif status != 0:
                p_changed_count[0] = 0
                return status

            # Merge blocking-assign dirty into changed (attributed to this
            # proc unless another one changed the signal this delta too)
            for j in range(dirty_room):
                sid = dc.dirty_buf[j]
                if not dc.is_changed[sid]:
                    dc.is_changed[sid] = 1
                    dc.own_pid[sid] = pid
                    status = _changed_buf_push(dc, sid, &changed_count)
                    if status != 0:
                        p_changed_count[0] = 0
                        return status
                elif dc.own_pid[sid] != pid:
                    dc.own_pid[sid] = -1

        if dc.seq_only:
            break
        if dc.nba_hold:
            # (Held: only the blocking changes settle -- see DeltaCtx.nba_hold.)
            if changed_count > 0 and dc.cont_count > 0:
                status = _propagate_cont_assigns(dc, &changed_count)
                if status != 0:
                    p_changed_count[0] = 0
                    return status
            continue

        # ── Apply NBAs ──
        for i in range(total_nba_count):
            sid = dc.nba_buf[i].sig_id
            v   = dc.nba_buf[i].val
            m   = dc.nba_buf[i].mask
            rm  = dc.nba_buf[i].range_mask
            if rm == 0:
                new_v = v
                new_m = m
            else:
                new_v = (dc.sig_val[sid] & ~rm) | (v & rm)
                new_m = (dc.sig_mask[sid] & ~rm) | (m & rm)
            if dc.sig_val[sid] != new_v or dc.sig_mask[sid] != new_m:
                dc.sig_val[sid] = new_v
                dc.sig_mask[sid] = new_m
                dc.own_pid[sid] = -1
                if not dc.is_changed[sid]:
                    dc.is_changed[sid] = 1
                    status = _changed_buf_push(dc, sid, &changed_count)
                    if status != 0:
                        p_changed_count[0] = 0
                        return status

        # ── Apply wide signal NBAs (full-signal replace) ──
        if dc.wctx.sig_offset != NULL and dc.wctx.nba_count != NULL:
            for i in range(dc.wctx.nba_count[0]):
                sid = dc.wctx.nba_sids[i]
                off = dc.wctx.sig_offset[sid]
                for j in range(WIDE_WORDS):
                    new_v = <long long>dc.wctx.nba_val[i * WIDE_WORDS + j]
                    new_m = <long long>dc.wctx.nba_mask[i * WIDE_WORDS + j]
                    if <long long>dc.wctx.sig_val[off + j] != new_v or <long long>dc.wctx.sig_mask[off + j] != new_m:
                        dc.wctx.sig_val[off + j]  = <unsigned long long>new_v
                        dc.wctx.sig_mask[off + j] = <unsigned long long>new_m
                        dc.own_pid[sid] = -1
                        if not dc.is_changed[sid]:
                            dc.is_changed[sid] = 1
                            status = _changed_buf_push(dc, sid, &changed_count)
                            if status != 0:
                                p_changed_count[0] = 0
                                return status
            dc.wctx.nba_count[0] = 0

        # ── Apply wide partial NBAs (read-modify-write: NBA_BIT/NBA_RANGE on wide signals) ──
        if dc.wctx.sig_offset != NULL and dc.wctx.nba_part_count != NULL:
            for i in range(dc.wctx.nba_part_count[0]):
                sid = dc.wctx.nba_part_sids[i]
                off = dc.wctx.sig_offset[sid]
                p_lsb = dc.wctx.nba_part_lsb[i]
                p_n   = dc.wctx.nba_part_n[i]
                for j in range(WIDE_WORDS):
                    p_wrd_off = j * 64
                    if p_lsb + p_n <= p_wrd_off:
                        break
                    if p_lsb >= p_wrd_off + 64:
                        continue
                    p_bit_in_word = p_lsb - p_wrd_off
                    if p_bit_in_word < 0:
                        p_bit_in_word = 0
                    p_bits_here = p_lsb + p_n - p_wrd_off - p_bit_in_word
                    if p_bits_here > 64 - p_bit_in_word:
                        p_bits_here = 64 - p_bit_in_word
                    if p_bits_here <= 0:
                        continue
                    p_wmask = <unsigned long long>mask_for_width(p_bits_here)
                    p_wmask = p_wmask << p_bit_in_word
                    p_old_v = dc.wctx.sig_val[off + j]
                    p_old_m = dc.wctx.sig_mask[off + j]
                    p_new_v = (p_old_v & ~p_wmask) | (dc.wctx.nba_part_val[i * WIDE_WORDS + j]  & p_wmask)
                    p_new_m = (p_old_m & ~p_wmask) | (dc.wctx.nba_part_mask[i * WIDE_WORDS + j] & p_wmask)
                    if p_old_v != p_new_v or p_old_m != p_new_m:
                        dc.wctx.sig_val[off + j]  = p_new_v
                        dc.wctx.sig_mask[off + j] = p_new_m
                        dc.own_pid[sid] = -1
                        if not dc.is_changed[sid]:
                            dc.is_changed[sid] = 1
                            status = _changed_buf_push(dc, sid, &changed_count)
                            if status != 0:
                                p_changed_count[0] = 0
                                return status
            dc.wctx.nba_part_count[0] = 0

        # ── Apply memory NBAs ──
        if dc.nba_mem_buf != NULL:
            for i in range(total_nba_mem_count):
                # mem_id field encodes marker_sid in upper 16 bits
                mid = dc.nba_mem_buf[i].mem_id & 0xFFFF
                marker_sid = dc.nba_mem_buf[i].mem_id >> 16
                n_flat = dc.mem_base[mid] + dc.nba_mem_buf[i].addr
                dc.mem_val[n_flat] = (dc.mem_val[n_flat] & ~dc.nba_mem_buf[i].wbits) | dc.nba_mem_buf[i].val
                dc.mem_mask[n_flat] = (dc.mem_mask[n_flat] & ~dc.nba_mem_buf[i].wbits) | dc.nba_mem_buf[i].mask
                # Mark memory marker signal as changed for combo re-eval
                if marker_sid < dc.sig_count:
                    dc.own_pid[marker_sid] = -1
                if marker_sid < dc.sig_count and not dc.is_changed[marker_sid]:
                    dc.is_changed[marker_sid] = 1
                    status = _changed_buf_push(dc, marker_sid, &changed_count)
                    if status != 0:
                        p_changed_count[0] = 0
                        return status
        total_nba_count = 0
        total_nba_mem_count = 0

        # ── Run dirty continuous assigns (multi-pass worklist) ──
        if changed_count > 0 and dc.cont_count > 0:
            status = _propagate_cont_assigns(dc, &changed_count)
            if status != 0:
                p_changed_count[0] = 0
                return status
        if dc.nba_only:
            break

    dc.held_nba_count = total_nba_count
    dc.held_nba_mem_count = total_nba_mem_count
    if dc.seq_only or dc.nba_only:
        # (The caller takes the changed set: run_delta_loop.)
        p_changed_count[0] = changed_count
        return finished
    # Clean up flags
    for i in range(changed_count):
        dc.is_changed[dc.changed_buf[i]] = 0
        dc.own_pid[dc.changed_buf[i]] = -1
    p_changed_count[0] = 0
    return finished


# ── Python-visible wrapper ───────────────────────────────────────────

class CyStopSimulation(Exception):
    """Raised when $finish is executed in the fast interpreter."""
    pass


def cy_execute(
    list program,
    list sig_val_list,
    list sig_mask_list,
    list sig_width_list,
    list const_val_list,
    list const_mask_list,
    list const_width_list,
    long long sim_time,
):
    """Execute bytecode using the fast C interpreter.

    Args:
        program: list of (op, arg1, arg2) tuples.
        sig_val_list: mutable list of signal values (int).
        sig_mask_list: mutable list of signal masks (int).
        sig_width_list: list of signal widths (int).
        const_val_list: list of constant values (int).
        const_mask_list: list of constant masks (int).
        const_width_list: list of constant widths (int).
        sim_time: current simulation time.

    Returns:
        (status, nba_list, dirty_set) where:
            status: 0=ok, 1=finish
            nba_list: list of (sig_id, val, mask) tuples
            dirty_set: set of signal IDs changed by blocking assigns

    Raises:
        CyStopSimulation: if $finish is encountered.
    """
    cdef int prog_len = len(program)
    cdef int sig_count = len(sig_val_list)
    cdef int const_count = len(const_val_list)

    # Allocate C arrays
    cdef int *prog_ops = <int *>malloc(prog_len * sizeof(int))
    cdef int *prog_a1  = <int *>malloc(prog_len * sizeof(int))
    cdef long long *sig_val  = <long long *>malloc(sig_count * sizeof(long long))
    cdef long long *sig_mask = <long long *>malloc(sig_count * sizeof(long long))
    cdef int       *sig_w    = <int *>malloc(sig_count * sizeof(int))
    cdef long long *c_val    = <long long *>malloc(const_count * sizeof(long long))
    cdef long long *c_mask   = <long long *>malloc(const_count * sizeof(long long))
    cdef int       *c_w      = <int *>malloc(const_count * sizeof(int))
    cdef NBAEntry  *nba_buf  = <NBAEntry *>malloc(NBA_MAX * sizeof(NBAEntry))
    cdef int       *dirty_buf = <int *>malloc(sig_count * sizeof(int))
    cdef unsigned char *dirty_mark = <unsigned char *>calloc(sig_count + 1, 1)
    cdef int        nba_count = NBA_MAX
    cdef int        dirty_count = sig_count
    cdef int        status
    cdef int        i

    if (prog_ops == NULL or prog_a1 == NULL or sig_val == NULL or
        sig_mask == NULL or sig_w == NULL or c_val == NULL or
        c_mask == NULL or c_w == NULL or nba_buf == NULL or dirty_buf == NULL or dirty_mark == NULL):
        # Free whatever we allocated
        free(prog_ops); free(prog_a1); free(sig_val); free(sig_mask)
        free(sig_w); free(c_val); free(c_mask); free(c_w)
        free(nba_buf); free(dirty_buf); free(dirty_mark)
        raise MemoryError("Failed to allocate interpreter buffers")

    try:
        # Copy program
        for i in range(prog_len):
            t = program[i]
            prog_ops[i] = <int>t[0]
            prog_a1[i]  = <int>t[1]

        # Copy signal state
        for i in range(sig_count):
            sig_val[i]  = <long long>sig_val_list[i]
            sig_mask[i] = <long long>sig_mask_list[i]
            sig_w[i]    = <int>sig_width_list[i]

        # Copy constants
        for i in range(const_count):
            c_val[i]  = <long long>const_val_list[i]
            c_mask[i] = <long long>const_mask_list[i]
            c_w[i]    = <int>const_width_list[i]

        # Execute
        status = _execute_core(
            prog_ops, prog_a1, prog_len,
            sig_val, sig_mask, sig_w, sig_count,
            c_val, c_mask, c_w, const_count,
            nba_buf, &nba_count,
            dirty_buf, &dirty_count, dirty_mark,
            sim_time,
            NULL, NULL, NULL, NULL, NULL, 0,
            NULL, NULL,
            NULL, NULL, NULL,
            NULL,
        )

        # Copy signal state back
        for i in range(sig_count):
            sig_val_list[i]  = sig_val[i]
            sig_mask_list[i] = sig_mask[i]

        # Build NBA list — merge partial-range entries in order
        nba_merged = {}
        for i in range(nba_count):
            sid_ = nba_buf[i].sig_id
            v_   = nba_buf[i].val
            m_   = nba_buf[i].mask
            rm_  = nba_buf[i].range_mask
            if rm_ == 0:
                nba_merged[sid_] = (v_, m_)
            else:
                cur_v, cur_m = nba_merged.get(sid_, (sig_val[sid_], sig_mask[sid_]))
                nba_merged[sid_] = ((cur_v & ~rm_) | (v_ & rm_), (cur_m & ~rm_) | (m_ & rm_))
        nba_list = [(sid_, v_, m_) for sid_, (v_, m_) in nba_merged.items()]

        # Build dirty set
        dirty_set = set()
        for i in range(dirty_count):
            dirty_set.add(dirty_buf[i])

        if status == 1:
            raise CyStopSimulation()
        if status == 2:
            raise RuntimeError(
                "VM Cython interpreter: buffer overflow (NBA/display capacity exceeded). "
                "Increase NBA_MAX/DISP_BUF_CAP and rebuild."
            )

        return (status, nba_list, dirty_set)

    finally:
        free(prog_ops)
        free(prog_a1)
        free(sig_val)
        free(sig_mask)
        free(sig_w)
        free(c_val)
        free(c_mask)
        free(c_w)
        free(nba_buf)
        free(dirty_buf)
        free(dirty_mark)


def cy_execute_batch(
    list programs,
    list sig_val_list,
    list sig_mask_list,
    list sig_width_list,
    list const_val_list,
    list const_mask_list,
    list const_width_list,
    long long sim_time,
):
    """Execute multiple programs in sequence, collecting all NBAs and dirty signals.

    This avoids the overhead of Python→C→Python round-trips per process.
    All programs share the same signal state (mutations are visible to later programs).

    Returns:
        (nba_list, dirty_set) accumulated from all programs.

    Raises:
        CyStopSimulation: if any program executes $finish.
    """
    cdef int sig_count = len(sig_val_list)
    cdef int const_count = len(const_val_list)
    cdef int n_progs = len(programs)
    cdef int finished = 0

    # Allocate signal and const arrays once
    cdef long long *sig_val  = <long long *>malloc(sig_count * sizeof(long long))
    cdef long long *sig_mask = <long long *>malloc(sig_count * sizeof(long long))
    cdef int       *sig_w    = <int *>malloc(sig_count * sizeof(int))
    cdef long long *c_val    = <long long *>malloc(const_count * sizeof(long long))
    cdef long long *c_mask   = <long long *>malloc(const_count * sizeof(long long))
    cdef int       *c_w      = <int *>malloc(const_count * sizeof(int))
    cdef NBAEntry  *nba_buf  = <NBAEntry *>malloc(NBA_MAX * sizeof(NBAEntry))
    cdef int       *dirty_buf = <int *>malloc(sig_count * sizeof(int))
    cdef unsigned char *dirty_mark = <unsigned char *>calloc(sig_count + 1, 1)
    cdef int       *prog_ops = NULL
    cdef int       *prog_a1  = NULL
    cdef int        nba_count, dirty_count, status
    cdef int        prog_len, prog_alloc = 0
    cdef int        i, j

    if (sig_val == NULL or sig_mask == NULL or sig_w == NULL or
        c_val == NULL or c_mask == NULL or c_w == NULL or
        nba_buf == NULL or dirty_buf == NULL or dirty_mark == NULL):
        free(sig_val); free(sig_mask); free(sig_w)
        free(c_val); free(c_mask); free(c_w)
        free(nba_buf); free(dirty_buf); free(dirty_mark)
        raise MemoryError("Failed to allocate interpreter buffers")

    all_nba = []
    all_dirty = set()

    try:
        # Copy signal state in
        for i in range(sig_count):
            sig_val[i]  = <long long>sig_val_list[i]
            sig_mask[i] = <long long>sig_mask_list[i]
            sig_w[i]    = <int>sig_width_list[i]

        # Copy constants
        for i in range(const_count):
            c_val[i]  = <long long>const_val_list[i]
            c_mask[i] = <long long>const_mask_list[i]
            c_w[i]    = <int>const_width_list[i]

        # Execute each program
        for j in range(n_progs):
            prog = programs[j]
            prog_len = len(prog)

            # (Re)allocate program arrays if needed
            if prog_len > prog_alloc:
                free(prog_ops)
                free(prog_a1)
                prog_ops = <int *>malloc(prog_len * sizeof(int))
                prog_a1  = <int *>malloc(prog_len * sizeof(int))
                prog_alloc = prog_len
                if prog_ops == NULL or prog_a1 == NULL:
                    raise MemoryError("Failed to allocate program buffers")

            # Copy program
            for i in range(prog_len):
                t = prog[i]
                prog_ops[i] = <int>t[0]
                prog_a1[i]  = <int>t[1]

            nba_count = NBA_MAX
            dirty_count = sig_count

            status = _execute_core(
                prog_ops, prog_a1, prog_len,
                sig_val, sig_mask, sig_w, sig_count,
                c_val, c_mask, c_w, const_count,
                nba_buf, &nba_count,
                dirty_buf, &dirty_count, dirty_mark,
                sim_time,
                NULL, NULL, NULL, NULL, NULL, 0,
                NULL, NULL,
                NULL, NULL, NULL,
                NULL,
            )

            # Accumulate NBAs — merge partial-range entries in order
            for i in range(nba_count):
                sid_ = nba_buf[i].sig_id
                v_   = nba_buf[i].val
                m_   = nba_buf[i].mask
                rm_  = nba_buf[i].range_mask
                if rm_ == 0:
                    all_nba.append((sid_, v_, m_))
                else:
                    # Search backward for existing entry for same signal and merge
                    merged = False
                    for k in range(len(all_nba) - 1, -1, -1):
                        if all_nba[k][0] == sid_:
                            cur_v, cur_m = all_nba[k][1], all_nba[k][2]
                            all_nba[k] = (sid_,
                                          (cur_v & ~rm_) | (v_ & rm_),
                                          (cur_m & ~rm_) | (m_ & rm_))
                            merged = True
                            break
                    if not merged:
                        # No prior entry: merge with current sig_val
                        cur_v = sig_val[sid_]
                        cur_m = sig_mask[sid_]
                        all_nba.append((sid_,
                                        (cur_v & ~rm_) | (v_ & rm_),
                                        (cur_m & ~rm_) | (m_ & rm_)))

            # Accumulate dirty
            for i in range(dirty_count):
                all_dirty.add(dirty_buf[i])
                dirty_mark[dirty_buf[i]] = 0

            if status == 1:
                # $finish stops this program; the rest still run (the time
                # step completes) and the caller is told via `finished`.
                finished = 1
            if status == 2:
                for i in range(sig_count):
                    sig_val_list[i]  = sig_val[i]
                    sig_mask_list[i] = sig_mask[i]
                raise RuntimeError(
                    "VM Cython interpreter: buffer overflow (NBA/display capacity exceeded). "
                    "Increase NBA_MAX/DISP_BUF_CAP and rebuild."
                )

        # Copy signal state back
        for i in range(sig_count):
            sig_val_list[i]  = sig_val[i]
            sig_mask_list[i] = sig_mask[i]

        return (all_nba, all_dirty, finished)

    finally:
        free(prog_ops)
        free(prog_a1)
        free(sig_val)
        free(sig_mask)
        free(sig_w)
        free(c_val)
        free(c_mask)
        free(c_w)
        free(nba_buf)
        free(dirty_buf)
        free(dirty_mark)


# ══════════════════════════════════════════════════════════════════════
# Persistent context — zero-allocation hot loop
# ══════════════════════════════════════════════════════════════════════

DEF MAX_PROCS       = 128     # max compiled processes
DEF MAX_PROG_INSTRS = 16384   # total across all programs

cdef class CyContext:
    """Persistent C-native simulation context.

    Owns all signal/const/program data in C arrays allocated once at
    setup.  The ``execute_procs`` method runs programs *in-place* — no
    Python-list copies, no malloc/free per call.
    """

    # ── C-level fields ───────────────────────────────────────────
    cdef long long *sig_val
    cdef long long *sig_mask
    cdef int       *sig_width
    cdef int        sig_count

    cdef long long *const_val
    cdef long long *const_mask
    cdef int       *const_width
    cdef int        const_count

    # Flattened programs: all instructions concatenated
    cdef int       *all_ops       # opcode array
    cdef int       *all_a1        # arg1 array
    # Per-program offset/length into all_ops / all_a1
    cdef int       *prog_offset   # [proc_idx] → start index in all_ops
    cdef int       *prog_length   # [proc_idx] → instruction count
    cdef int        n_procs

    # NBA output buffer
    cdef NBAEntry  *nba_buf
    cdef int        nba_cap
    cdef int        nba_count

    # Memory NBA output buffer
    cdef NBAMemEntry *nba_mem_buf
    cdef int        nba_mem_cap

    # Display output buffer (flat long long array)
    cdef long long *disp_buf
    cdef int        disp_pos       # current write position
    cdef int        disp_cap

    # Dirty output buffer (signal IDs changed by blocking assigns)
    cdef int       *dirty_buf
    cdef int        dirty_cap
    cdef unsigned char *dirty_mark
    cdef int        dirty_count

    # Simulation time
    cdef long long  sim_time

    # ── Delta-loop data (populated by setup_processes) ───────
    cdef char      *proc_is_combo
    cdef char      *proc_starts
    cdef char      *proc_is_seq
    cdef int       *sens_offset       # [sig_count + 1] CSR offsets
    cdef int       *sens_procs        # [total_entries] proc indices
    cdef int       *cont_indices      # [cont_count]
    cdef int        cont_count
    cdef int       *cont_sens_offset  # [cont_count + 1]
    cdef int       *cont_sens_sigs    # [total_entries]
    cdef int       *cont_rev_offset
    cdef int       *cont_rev_indices
    cdef char      *cont_ready
    cdef int       *cont_work
    cdef int       *cont_topo_rank
    cdef int       *cont_topo_procs
    cdef readonly int cont_topo_depth
    cdef unsigned long long *cont_topo_words
    cdef unsigned long long *cont_topo_groups
    cdef int        cont_topo_group_count
    cdef int       *edge_offset       # [n_procs + 1]
    cdef int       *edge_sigs         # [total_entries]
    cdef int       *edge_types        # [total_entries]
    cdef int       *batch_edge_sids   # unique edge-sensitive signal IDs
    cdef int        batch_edge_sig_count
    cdef int       *batch_edge_procs  # processes with explicit edge controls
    cdef int        batch_edge_proc_count
    cdef long long *snap_val          # [sig_count]
    cdef long long *snap_mask         # [sig_count]
    cdef char      *seq_fired         # [n_procs]
    cdef char      *is_changed        # [sig_count]
    cdef int       *own_pid           # [sig_count], -1 between calls
    cdef char      *is_work           # [sig_count] current-pass CA input sigs
    cdef int       *changed_buf       # [changed_cap] -- grows via realloc past sig_count;
                                       # see _changed_buf_push's docstring for why sig_count
                                       # alone is not a safe upper bound.
    cdef int        changed_cap       # current allocated capacity of changed_buf
    cdef char      *trig_flag         # [n_procs]
    cdef int       *triggered_buf     # [n_procs]
    cdef public bint _procs_setup

    # VCD/trace change detection (trace_set / trace_poll; sim/trace.py)
    cdef int       *tr_sids
    cdef long long *tr_last_v
    cdef long long *tr_last_m
    cdef int        tr_n

    # Memory arrays
    cdef long long *mem_val
    cdef long long *mem_mask
    cdef int       *mem_elem_width
    cdef int       *mem_depth
    cdef int       *mem_base
    cdef int        mem_count
    cdef int        mem_total_cells   # total flat cells
    cdef bint       _mem_allocated

    # Wide signal support (optional; NULL = no wide signals)
    cdef unsigned long long *wide_sig_val     # flat pool: sig_words words per wide signal
    cdef unsigned long long *wide_sig_mask
    cdef int               *wide_sig_offset   # [sig_count]: pool word offset; -1 = narrow
    cdef unsigned long long *wide_const_val
    cdef unsigned long long *wide_const_mask
    cdef int               *wide_const_offset # [const_count]: pool word offset; -1 = narrow
    cdef unsigned long long *wide_nba_val     # [wide_nba_cap * WIDE_WORDS]
    cdef unsigned long long *wide_nba_mask
    cdef int               *wide_nba_sids     # [wide_nba_cap]
    cdef int                wide_nba_count
    cdef int                wide_nba_cap
    cdef int                held_nba_count      # NBAs a held delta loop left queued (see DeltaCtx.nba_hold)
    cdef int                held_nba_mem_count
    cdef bint               nba_held            # the last delta loop was held (wide NBA queues kept too)
    # Wide partial NBA buffer (NBA_BIT / NBA_RANGE on wide signals)
    cdef int               *wide_part_nba_sids  # [WIDE_PART_NBA_MAX]
    cdef int               *wide_part_nba_lsb   # [WIDE_PART_NBA_MAX]
    cdef int               *wide_part_nba_n     # [WIDE_PART_NBA_MAX]
    cdef unsigned long long *wide_part_nba_val  # [WIDE_PART_NBA_MAX * WIDE_WORDS]
    cdef unsigned long long *wide_part_nba_mask
    cdef int                wide_part_nba_count
    cdef WideCtx            wctx_c            # always valid; NULL-pool fields = no wide signals
    cdef bint               _wide_allocated

    # Whether memory is owned (for dealloc)
    cdef bint       _allocated

    def __cinit__(self):
        self.tr_sids = NULL
        self.tr_last_v = NULL
        self.tr_last_m = NULL
        self.tr_n = 0
        self.sig_val = NULL
        self.sig_mask = NULL
        self.sig_width = NULL
        self.const_val = NULL
        self.const_mask = NULL
        self.const_width = NULL
        self.all_ops = NULL
        self.all_a1 = NULL
        self.prog_offset = NULL
        self.prog_length = NULL
        self.nba_buf = NULL
        self.nba_mem_buf = NULL
        self.disp_buf = NULL
        self.disp_pos = 0
        self.dirty_buf = NULL
        self.dirty_mark = NULL
        self.proc_is_combo = NULL
        self.proc_starts = NULL
        self.proc_is_seq = NULL
        self.sens_offset = NULL
        self.sens_procs = NULL
        self.cont_indices = NULL
        self.cont_count = 0
        self.cont_sens_offset = NULL
        self.cont_sens_sigs = NULL
        self.cont_rev_offset = NULL
        self.cont_rev_indices = NULL
        self.cont_ready = NULL
        self.cont_work = NULL
        self.cont_topo_rank = NULL
        self.cont_topo_procs = NULL
        self.cont_topo_depth = 0
        self.cont_topo_words = NULL
        self.cont_topo_groups = NULL
        self.cont_topo_group_count = 0
        self.edge_offset = NULL
        self.edge_sigs = NULL
        self.edge_types = NULL
        self.batch_edge_sids = NULL
        self.batch_edge_sig_count = 0
        self.batch_edge_procs = NULL
        self.batch_edge_proc_count = 0
        self.snap_val = NULL
        self.snap_mask = NULL
        self.seq_fired = NULL
        self.is_changed = NULL
        self.own_pid = NULL
        self.is_work = NULL
        self.changed_buf = NULL
        self.changed_cap = 0
        self.trig_flag = NULL
        self.triggered_buf = NULL
        self._procs_setup = False
        self._allocated = False
        self.mem_val = NULL
        self.mem_mask = NULL
        self.mem_elem_width = NULL
        self.mem_depth = NULL
        self.mem_base = NULL
        self.mem_count = 0
        self.mem_total_cells = 0
        self._mem_allocated = False
        self.wide_sig_val = NULL
        self.wide_sig_mask = NULL
        self.wide_sig_offset = NULL
        self.wide_const_val = NULL
        self.wide_const_mask = NULL
        self.wide_const_offset = NULL
        self.wide_nba_val = NULL
        self.wide_nba_mask = NULL
        self.wide_nba_sids = NULL
        self.wide_nba_count = 0
        self.wide_nba_cap = 0
        self.held_nba_count = 0
        self.held_nba_mem_count = 0
        self.nba_held = False
        self.wide_part_nba_sids = NULL
        self.wide_part_nba_lsb = NULL
        self.wide_part_nba_n = NULL
        self.wide_part_nba_val = NULL
        self.wide_part_nba_mask = NULL
        self.wide_part_nba_count = 0
        self.wctx_c.sig_val = NULL
        self.wctx_c.sig_mask = NULL
        self.wctx_c.sig_offset = NULL
        self.wctx_c.const_val = NULL
        self.wctx_c.const_mask = NULL
        self.wctx_c.const_offset = NULL
        self.wctx_c.nba_sids = NULL
        self.wctx_c.nba_val = NULL
        self.wctx_c.nba_mask = NULL
        self.wctx_c.nba_count = NULL
        self.wctx_c.nba_cap = 0
        self.wctx_c.nba_part_sids = NULL
        self.wctx_c.nba_part_lsb = NULL
        self.wctx_c.nba_part_n = NULL
        self.wctx_c.nba_part_val = NULL
        self.wctx_c.nba_part_mask = NULL
        self.wctx_c.nba_part_count = NULL
        self.wctx_c.nba_part_cap = 0
        self._wide_allocated = False

    def __dealloc__(self):
        free(self.tr_sids)
        free(self.tr_last_v)
        free(self.tr_last_m)
        if self._allocated:
            free(self.sig_val)
            free(self.sig_mask)
            free(self.sig_width)
            free(self.const_val)
            free(self.const_mask)
            free(self.const_width)
            free(self.all_ops)
            free(self.all_a1)
            free(self.prog_offset)
            free(self.prog_length)
            free(self.nba_buf)
            free(self.nba_mem_buf)
            free(self.disp_buf)
            free(self.dirty_buf)
            free(self.dirty_mark)
        # The pointers are NULL until allocated, so this also releases a
        # partially constructed process table if setup raises.
        free(self.proc_is_combo)
        free(self.proc_starts)
        free(self.proc_is_seq)
        free(self.sens_offset)
        free(self.sens_procs)
        free(self.cont_indices)
        free(self.cont_sens_offset)
        free(self.cont_sens_sigs)
        free(self.cont_rev_offset)
        free(self.cont_rev_indices)
        free(self.cont_ready)
        free(self.cont_work)
        free(self.cont_topo_rank)
        free(self.cont_topo_procs)
        free(self.cont_topo_words)
        free(self.cont_topo_groups)
        free(self.edge_offset)
        free(self.edge_sigs)
        free(self.edge_types)
        free(self.batch_edge_sids)
        free(self.batch_edge_procs)
        free(self.snap_val)
        free(self.snap_mask)
        free(self.seq_fired)
        free(self.is_changed)
        free(self.own_pid)
        self.own_pid = NULL
        free(self.is_work)
        free(self.changed_buf)
        free(self.trig_flag)
        free(self.triggered_buf)
        if self._mem_allocated:
            free(self.mem_val)
            free(self.mem_mask)
            free(self.mem_elem_width)
            free(self.mem_depth)
            free(self.mem_base)
        if self._wide_allocated:
            free(self.wide_sig_val)
            free(self.wide_sig_mask)
            free(self.wide_sig_offset)
            free(self.wide_const_val)
            free(self.wide_const_mask)
            free(self.wide_const_offset)
            free(self.wide_nba_val)
            free(self.wide_nba_mask)
            free(self.wide_nba_sids)
            free(self.wide_part_nba_sids)
            free(self.wide_part_nba_lsb)
            free(self.wide_part_nba_n)
            free(self.wide_part_nba_val)
            free(self.wide_part_nba_mask)

    def setup(
        self,
        list sig_val_list,
        list sig_mask_list,
        list sig_width_list,
        list const_val_list,
        list const_mask_list,
        list const_width_list,
        list programs,                 # list of list[(op, arg1, arg2)]
    ):
        """Allocate C arrays and copy initial data.  Called once."""
        cdef int i, j, offset
        cdef int total_instrs

        self.sig_count = len(sig_val_list)
        self.const_count = len(const_val_list)
        self.n_procs = len(programs)
        self.sim_time = 0

        # ── Signal arrays ──
        self.sig_val   = <long long *>malloc(self.sig_count * sizeof(long long))
        self.sig_mask  = <long long *>malloc(self.sig_count * sizeof(long long))
        self.sig_width = <int *>malloc(self.sig_count * sizeof(int))
        for i in range(self.sig_count):
            self.sig_val[i]   = <long long>sig_val_list[i]
            self.sig_mask[i]  = <long long>sig_mask_list[i]
            self.sig_width[i] = <int>sig_width_list[i]

        # ── Constant pools ──
        self.const_val   = <long long *>malloc(self.const_count * sizeof(long long))
        self.const_mask  = <long long *>malloc(self.const_count * sizeof(long long))
        self.const_width = <int *>malloc(self.const_count * sizeof(int))
        for i in range(self.const_count):
            self.const_val[i]   = <long long>const_val_list[i]
            self.const_mask[i]  = <long long>const_mask_list[i]
            self.const_width[i] = <int>const_width_list[i]

        # ── Flatten all programs into one contiguous block ──
        total_instrs = 0
        for prog in programs:
            total_instrs += len(prog)

        self.all_ops    = <int *>malloc(total_instrs * sizeof(int))
        self.all_a1     = <int *>malloc(total_instrs * sizeof(int))
        self.prog_offset = <int *>malloc(self.n_procs * sizeof(int))
        self.prog_length = <int *>malloc(self.n_procs * sizeof(int))

        offset = 0
        for j in range(self.n_procs):
            prog = programs[j]
            plen = len(prog)
            self.prog_offset[j] = offset
            self.prog_length[j] = plen
            for i in range(plen):
                t = prog[i]
                self.all_ops[offset + i] = <int>t[0]
                self.all_a1[offset + i]  = <int>t[1]
            offset += plen

        # ── Output buffers ──
        # `NBA_MAX` (1024) is a reasonable default, but a design with many
        # parallel-instantiated submodules (e.g. a `generate`-loop of 64
        # copies, each with its own internal pipeline registers) can
        # legitimately queue more non-blocking writes than that in a
        # single delta-loop iteration -- confirmed via real-world feedback
        # on `axis_dg_merge.sv` (64 `axis_dg_one_merge` instances):
        # `NBA_MAX`'s fixed 1024-entry cap was exceeded, correctly
        # detected and raised (this queue's overflow check is sound,
        # unlike the sibling `nba_mem_cap` bug this queue almost shares a
        # name with -- see `setup_memory`'s own capacity comment) rather
        # than silently corrupting anything, but a legitimate design
        # should not need to hit that error at all. Size generously off
        # `sig_count` (known by this point) instead of only the fixed
        # default.
        self.nba_cap = max(NBA_MAX, self.sig_count * 8)
        self.nba_buf = <NBAEntry *>malloc(self.nba_cap * sizeof(NBAEntry))
        self.nba_count = 0

        self.nba_mem_cap = NBA_MEM_MAX
        self.nba_mem_buf = <NBAMemEntry *>malloc(self.nba_mem_cap * sizeof(NBAMemEntry))

        self.disp_cap = DISP_BUF_CAP
        self.disp_buf = <long long *>malloc(self.disp_cap * sizeof(long long))
        self.disp_pos = 0

        self.dirty_cap = self.sig_count
        self.dirty_buf = <int *>malloc(self.dirty_cap * sizeof(int))
        free(self.dirty_mark)
        self.dirty_mark = <unsigned char *>calloc(self.sig_count + 1, 1)
        self.dirty_count = 0

        self._allocated = True

    # ── Memory array setup ───────────────────────────────────────

    def setup_memory(self, list mem_val_list, list mem_mask_list, list mem_info_list):
        """Set up memory arrays (called once after setup).

        Args:
            mem_val_list:  flat list[int] of all memory element values.
            mem_mask_list: flat list[int] of all memory element masks.
            mem_info_list: list of (elem_width, depth, base_addr) per memory.
        """
        cdef int i, total_cells, n_mems

        total_cells = len(mem_val_list)
        n_mems = len(mem_info_list)

        if n_mems == 0:
            return

        self.mem_count = n_mems
        self.mem_total_cells = total_cells

        self.mem_val = <long long *>malloc(total_cells * sizeof(long long))
        self.mem_mask = <long long *>malloc(total_cells * sizeof(long long))
        self.mem_elem_width = <int *>malloc(n_mems * sizeof(int))
        self.mem_depth = <int *>malloc(n_mems * sizeof(int))
        self.mem_base = <int *>malloc(n_mems * sizeof(int))

        # (Masked to 64 bits first: the lists can hold signed words --
        # see sync_mem_from_lists.)
        for i in range(total_cells):
            self.mem_val[i]  = <long long><unsigned long long>(mem_val_list[i] & 0xFFFFFFFFFFFFFFFF)
            self.mem_mask[i] = <long long><unsigned long long>(mem_mask_list[i] & 0xFFFFFFFFFFFFFFFF)

        for i in range(n_mems):
            info = mem_info_list[i]
            self.mem_elem_width[i] = <int>info[0]
            self.mem_depth[i] = <int>info[1]
            self.mem_base[i] = <int>info[2]

        self._mem_allocated = True

        # `nba_mem_buf` was allocated in `setup()` at the fixed
        # NBA_MEM_MAX capacity (this engine's own hardcoded-64 sibling of
        # the compiled engine's identical bug -- see the call site in
        # sim/compiled/_gen_sections.py's `_nba_mem_queue_bound` for the
        # full story, discovered via the same real-world
        # `axis_pix_correction2` feedback: a 128-lane AXI-Stream memory's
        # whole-array NBA copy pushes one queue entry per element, one
        # per delta-loop iteration). Unlike the compiled engine (which
        # regenerates per-design code and can size this at codegen time),
        # this interpreter is a single shared extension reused across
        # every design, so instead the queue is grown here -- now that
        # memory shapes are finally known -- via the same
        # realloc-on-demand pattern `_run_delta_loop` already uses for
        # `changed_buf`. This engine fails loudly (a clean
        # `RuntimeError`, see `_run_delta_loop`'s status==2 case) rather
        # than silently corrupting adjacent state when this queue
        # overflows, but a legitimate design deeper than 64 elements
        # should not need to hit that error at all.
        total_mem_elements = 0
        for i in range(n_mems):
            total_mem_elements += self.mem_depth[i]
        # x8: whole-element and partial (range) memory NBAs share this queue.
        needed_cap = total_mem_elements * 8
        if needed_cap > self.nba_mem_cap:
            new_nba_mem_buf = <NBAMemEntry *>realloc(self.nba_mem_buf, needed_cap * sizeof(NBAMemEntry))
            if new_nba_mem_buf == NULL:
                raise MemoryError("VM Cython interpreter: out of memory growing nba_mem_buf")
            self.nba_mem_buf = new_nba_mem_buf
            self.nba_mem_cap = needed_cap

    def read_mem(self, int mem_id, int addr):
        """Read a memory element from Python. Returns (val, mask)."""
        if self._mem_allocated and mem_id < self.mem_count:
            if 0 <= addr < self.mem_depth[mem_id]:
                flat = self.mem_base[mem_id] + addr
                return (self.mem_val[flat], self.mem_mask[flat])
        return (0, 0)

    def write_mem(self, int mem_id, int addr, object val, object mask):
        """Write a memory element from Python.

        *val*/*mask* are Python ints, unsigned (a 64-bit element with its top
        bit set) or signed: masked to 64 bits, as `sync_mem_from_lists` does.
        Typed `long long`, an unsigned word >= 2**63 raised OverflowError --
        driving a 2-D packed input port with 64-bit elements (ibex_if_stage).
        """
        if self._mem_allocated and mem_id < self.mem_count:
            if 0 <= addr < self.mem_depth[mem_id]:
                flat = self.mem_base[mem_id] + addr
                self.mem_val[flat] = <long long>(<unsigned long long>(val & 0xFFFFFFFFFFFFFFFF))
                self.mem_mask[flat] = <long long>(<unsigned long long>(mask & 0xFFFFFFFFFFFFFFFF))

    def sync_mem_to_lists(self, list val_list, list mask_list):
        """Copy C memory arrays out to Python lists."""
        cdef int i
        for i in range(self.mem_total_cells):
            val_list[i] = <object>(<unsigned long long>self.mem_val[i])  # (unsigned: see snapshot_signals)
            mask_list[i] = <object>(<unsigned long long>self.mem_mask[i])

    def sync_mem_from_lists(self, list val_list, list mask_list):
        """Copy Python lists into C memory arrays.

        A word can be negative: `sync_mem_to_lists` stores the C words as
        signed `long long`, so a 64-bit element with every bit x comes back
        as mask -1. The unsigned cast of that raised OverflowError -- every
        design with a 64-bit memory (`real rm [0:3]`, `reg [63:0] m [..]`)
        and an `initial` block crashed at start-up. Mask to 64 bits first.
        """
        cdef int i
        for i in range(self.mem_total_cells):
            self.mem_val[i] = <long long>(<unsigned long long>(val_list[i] & 0xFFFFFFFFFFFFFFFF))
            self.mem_mask[i] = <long long>(<unsigned long long>(mask_list[i] & 0xFFFFFFFFFFFFFFFF))

    # ── Wide signal setup ────────────────────────────────────────

    def setup_wide(
        self,
        list sig_offsets,    # [sig_count] int: pool word offset; -1 = narrow
        list sig_val_words,  # flat list[int] of unsigned 64-bit words (sig pool)
        list sig_mask_words,
        list const_offsets,  # [const_count] int: pool word offset; -1 = narrow
        list const_val_words,
        list const_mask_words,
    ):
        """Set up wide signal pool.  Called once after setup(), before any execution."""
        cdef int i
        cdef int n_sig_words = len(sig_val_words)
        cdef int n_const_words = len(const_val_words)

        # Allocate per-signal offsets
        self.wide_sig_offset = <int *>malloc(self.sig_count * sizeof(int))
        self.wide_const_offset = <int *>malloc(self.const_count * sizeof(int))
        for i in range(self.sig_count):
            self.wide_sig_offset[i] = <int>sig_offsets[i]
        for i in range(self.const_count):
            self.wide_const_offset[i] = <int>const_offsets[i]

        # Allocate and populate signal word pool
        if n_sig_words > 0:
            self.wide_sig_val  = <unsigned long long *>malloc(n_sig_words * sizeof(unsigned long long))
            self.wide_sig_mask = <unsigned long long *>malloc(n_sig_words * sizeof(unsigned long long))
            for i in range(n_sig_words):
                self.wide_sig_val[i]  = <unsigned long long>sig_val_words[i]
                self.wide_sig_mask[i] = <unsigned long long>sig_mask_words[i]

        # Allocate and populate constant word pool
        if n_const_words > 0:
            self.wide_const_val  = <unsigned long long *>malloc(n_const_words * sizeof(unsigned long long))
            self.wide_const_mask = <unsigned long long *>malloc(n_const_words * sizeof(unsigned long long))
            for i in range(n_const_words):
                self.wide_const_val[i]  = <unsigned long long>const_val_words[i]
                self.wide_const_mask[i] = <unsigned long long>const_mask_words[i]

        # Wide NBA buffers, sized from the design's wide-signal count (a fixed
        # 64 entries silently dropped the rest when more wide signals were
        # NBA-written in one delta -- e.g. 100 wide regs on one clock).
        cdef int n_wide_sigs = 0
        for i in range(self.sig_count):
            if self.wide_sig_offset[i] >= 0:
                n_wide_sigs += 1
        cdef int part_cap = max(WIDE_PART_NBA_MAX, n_wide_sigs * 8)
        self.wide_nba_cap = max(WIDE_NBA_MAX, n_wide_sigs * 8)
        self.wide_nba_sids = <int *>malloc(self.wide_nba_cap * sizeof(int))
        self.wide_nba_val  = <unsigned long long *>malloc(self.wide_nba_cap * WIDE_WORDS * sizeof(unsigned long long))
        self.wide_nba_mask = <unsigned long long *>malloc(self.wide_nba_cap * WIDE_WORDS * sizeof(unsigned long long))
        self.wide_nba_count = 0

        # Wide partial NBA buffer (read-modify-write for NBA_BIT / NBA_RANGE)
        self.wide_part_nba_sids = <int *>malloc(part_cap * sizeof(int))
        self.wide_part_nba_lsb  = <int *>malloc(part_cap * sizeof(int))
        self.wide_part_nba_n    = <int *>malloc(part_cap * sizeof(int))
        self.wide_part_nba_val  = <unsigned long long *>malloc(part_cap * WIDE_WORDS * sizeof(unsigned long long))
        self.wide_part_nba_mask = <unsigned long long *>malloc(part_cap * WIDE_WORDS * sizeof(unsigned long long))
        self.wide_part_nba_count = 0

        # Build the WideCtx struct
        self.wctx_c.sig_val    = self.wide_sig_val
        self.wctx_c.sig_mask   = self.wide_sig_mask
        self.wctx_c.sig_offset = self.wide_sig_offset
        self.wctx_c.const_val    = self.wide_const_val
        self.wctx_c.const_mask   = self.wide_const_mask
        self.wctx_c.const_offset = self.wide_const_offset
        self.wctx_c.nba_sids  = self.wide_nba_sids
        self.wctx_c.nba_val   = self.wide_nba_val
        self.wctx_c.nba_mask  = self.wide_nba_mask
        self.wctx_c.nba_count = &self.wide_nba_count
        self.wctx_c.nba_cap   = self.wide_nba_cap
        self.wctx_c.nba_part_sids  = self.wide_part_nba_sids
        self.wctx_c.nba_part_lsb   = self.wide_part_nba_lsb
        self.wctx_c.nba_part_n     = self.wide_part_nba_n
        self.wctx_c.nba_part_val   = self.wide_part_nba_val
        self.wctx_c.nba_part_mask  = self.wide_part_nba_mask
        self.wctx_c.nba_part_count = &self.wide_part_nba_count
        self.wctx_c.nba_part_cap   = part_cap

        self._wide_allocated = True

    def get_wide_signal(self, int sid):
        """Read a wide signal back to Python as (list_of_words_val, list_of_words_mask)."""
        cdef int off, wi
        if not self._wide_allocated or self.wide_sig_offset[sid] < 0:
            v = <object>(<unsigned long long>self.sig_val[sid]); m = <object>(<unsigned long long>self.sig_mask[sid])
            return ([v], [m])
        off = self.wide_sig_offset[sid]
        vl = []; ml = []
        for wi in range(WIDE_WORDS):
            vl.append(self.wide_sig_val[off + wi])
            ml.append(self.wide_sig_mask[off + wi])
        return (vl, ml)

    def write_wide_signal(self, int sid, list val_words, list mask_words):
        """Write a wide signal from Python."""
        cdef int off, wi
        if not self._wide_allocated or self.wide_sig_offset[sid] < 0:
            self.sig_val[sid]  = <long long>val_words[0]
            self.sig_mask[sid] = <long long>mask_words[0]
            return
        off = self.wide_sig_offset[sid]
        for wi in range(WIDE_WORDS):
            self.wide_sig_val[off + wi]  = <unsigned long long>val_words[wi]
            self.wide_sig_mask[off + wi] = <unsigned long long>mask_words[wi]

    def apply_wide_nbas(self):
        """Apply queued wide NBAs to wide signal pool. Returns set of dirty signal IDs."""
        cdef int i, sid, off, wi
        cdef set changed = set()
        if not self._wide_allocated:
            return changed
        for i in range(self.wide_nba_count):
            sid = self.wide_nba_sids[i]
            off = self.wide_sig_offset[sid]
            for wi in range(WIDE_WORDS):
                new_v = self.wide_nba_val[i * WIDE_WORDS + wi]
                new_m = self.wide_nba_mask[i * WIDE_WORDS + wi]
                if self.wide_sig_val[off + wi] != new_v or self.wide_sig_mask[off + wi] != new_m:
                    self.wide_sig_val[off + wi]  = new_v
                    self.wide_sig_mask[off + wi] = new_m
                    changed.add(sid)
        self.wide_nba_count = 0
        return changed

    # ── Core execute: run a list of proc indices ─────────────────

    def execute_procs(self, list proc_indices):
        """Execute programs identified by index.  Accumulates NBAs/dirty.

        Returns (nba_list, dirty_set, finished). A $finish stops only the
        program that ran it; the remaining programs still run (the time step
        completes), and *finished* reports it.
        """
        cdef int j, idx, status, finished = 0
        cdef int off, plen
        cdef int nba_room, dirty_room

        self.nba_count = 0
        self.dirty_count = 0

        for j in range(len(proc_indices)):
            idx = <int>proc_indices[j]

            off  = self.prog_offset[idx]
            plen = self.prog_length[idx]

            nba_room = self.nba_cap - self.nba_count
            dirty_room = self.dirty_cap - self.dirty_count
            if nba_room < 1:
                nba_room = 0
            if dirty_room < 1:
                dirty_room = 0

            # (Wide NBAs accumulate across the batch, as narrow ones do, until
            # `apply_nbas`: the count used to be reset before each program, and
            # nothing on this path applied them, so a wide `q <= ...` run from
            # Python -- the start-up passes -- was lost.)
            status = _execute_core(
                &self.all_ops[off], &self.all_a1[off], plen,
                self.sig_val, self.sig_mask, self.sig_width, self.sig_count,
                self.const_val, self.const_mask, self.const_width, self.const_count,
                &self.nba_buf[self.nba_count], &nba_room,
                &self.dirty_buf[self.dirty_count], &dirty_room, self.dirty_mark,
                self.sim_time,
                self.mem_val, self.mem_mask, self.mem_elem_width,
                self.mem_depth, self.mem_base, self.mem_count,
                NULL, NULL,
                &self.disp_buf, &self.disp_pos, &self.disp_cap,
                &self.wctx_c if self._wide_allocated else NULL,
            )
            for j in range(dirty_room):
                self.dirty_mark[self.dirty_buf[self.dirty_count + j]] = 0

            self.nba_count += nba_room
            self.dirty_count += dirty_room

            if status == 1:
                finished = 1
            if status == 2:
                self._sync_out()
                raise RuntimeError(
                    "VM Cython interpreter: buffer overflow (NBA/display capacity exceeded). "
                    "Increase NBA_MAX/DISP_BUF_CAP and rebuild."
                )

        self._sync_out()
        nba_list, dirty_set = self._collect_results()
        return (nba_list, dirty_set, finished)

    cdef void _sync_out(self):
        """Write C signal arrays back to nothing — signals stay in C."""
        pass   # no-op: signals live in our C arrays permanently

    def _collect_results(self):
        """Build Python nba_list / dirty_set from C buffers."""
        cdef int i
        cdef long long rm_
        nba_merged = {}
        for i in range(self.nba_count):
            sid_ = self.nba_buf[i].sig_id
            v_   = self.nba_buf[i].val
            m_   = self.nba_buf[i].mask
            rm_  = self.nba_buf[i].range_mask
            if rm_ == 0:
                nba_merged[sid_] = (v_, m_)
            else:
                cur_v, cur_m = nba_merged.get(sid_, (self.sig_val[sid_], self.sig_mask[sid_]))
                nba_merged[sid_] = ((cur_v & ~rm_) | (v_ & rm_), (cur_m & ~rm_) | (m_ & rm_))
        nba_list = [(sid_, v_, m_) for sid_, (v_, m_) in nba_merged.items()]
        dirty_set = set()
        for i in range(self.dirty_count):
            dirty_set.add(self.dirty_buf[i])
        return (nba_list, dirty_set)

    # ── apply_nbas:  NBA → signal storage (in C) ────────────────

    def apply_nbas(self):
        """Apply queued NBAs to signal storage.  Returns dirty set."""
        cdef int i, sid
        cdef long long v, m, rm, new_v, new_m
        cdef set changed = set()

        for i in range(self.nba_count):
            sid = self.nba_buf[i].sig_id
            v   = self.nba_buf[i].val
            m   = self.nba_buf[i].mask
            rm  = self.nba_buf[i].range_mask
            if rm == 0:
                new_v = v
                new_m = m
            else:
                new_v = (self.sig_val[sid] & ~rm) | (v & rm)
                new_m = (self.sig_mask[sid] & ~rm) | (m & rm)
            if self.sig_val[sid] != new_v or self.sig_mask[sid] != new_m:
                self.sig_val[sid] = new_v
                self.sig_mask[sid] = new_m
                changed.add(sid)

        self.nba_count = 0
        changed |= self.apply_wide_nbas()
        changed |= self._apply_wide_part_nbas()
        return changed

    def _apply_wide_part_nbas(self):
        """Apply queued wide part-select NBAs (as the delta loop does).
        Returns the set of dirty signal IDs."""
        cdef int i, j, sid, off, p_lsb, p_n, p_wrd_off, p_bit_in_word, p_bits_here
        cdef unsigned long long p_wmask, p_old_v, p_old_m, p_new_v, p_new_m
        cdef set changed = set()
        if not self._wide_allocated:
            return changed
        for i in range(self.wide_part_nba_count):
            sid = self.wide_part_nba_sids[i]
            off = self.wide_sig_offset[sid]
            p_lsb = self.wide_part_nba_lsb[i]
            p_n = self.wide_part_nba_n[i]
            for j in range(WIDE_WORDS):
                p_wrd_off = j * 64
                if p_lsb + p_n <= p_wrd_off:
                    break
                if p_lsb >= p_wrd_off + 64:
                    continue
                p_bit_in_word = p_lsb - p_wrd_off
                if p_bit_in_word < 0:
                    p_bit_in_word = 0
                p_bits_here = p_lsb + p_n - p_wrd_off - p_bit_in_word
                if p_bits_here > 64 - p_bit_in_word:
                    p_bits_here = 64 - p_bit_in_word
                if p_bits_here <= 0:
                    continue
                p_wmask = (<unsigned long long>mask_for_width(p_bits_here)) << p_bit_in_word
                p_old_v = self.wide_sig_val[off + j]
                p_old_m = self.wide_sig_mask[off + j]
                p_new_v = (p_old_v & ~p_wmask) | (self.wide_part_nba_val[i * WIDE_WORDS + j] & p_wmask)
                p_new_m = (p_old_m & ~p_wmask) | (self.wide_part_nba_mask[i * WIDE_WORDS + j] & p_wmask)
                if p_old_v != p_new_v or p_old_m != p_new_m:
                    self.wide_sig_val[off + j] = p_new_v
                    self.wide_sig_mask[off + j] = p_new_m
                    changed.add(sid)
        self.wide_part_nba_count = 0
        return changed

    # ── Signal access for Python (events / testbench) ────────────

    def write_signal(self, int sid, object val, object mask):
        """Write a signal from Python (drive_signal / testbench events)."""
        cdef int off, wi
        if not (0 <= sid < self.sig_count):
            return
        if self._wide_allocated and self.wide_sig_offset[sid] >= 0:
            off = self.wide_sig_offset[sid]
            for wi in range(WIDE_WORDS):
                self.wide_sig_val[off + wi]  = <unsigned long long>((int(val)  >> (64 * wi)) & 0xFFFFFFFFFFFFFFFF)
                self.wide_sig_mask[off + wi] = <unsigned long long>((int(mask) >> (64 * wi)) & 0xFFFFFFFFFFFFFFFF)
        else:
            self.sig_val[sid]  = <long long>(<unsigned long long>(val  & 0xFFFFFFFFFFFFFFFF))
            self.sig_mask[sid] = <long long>(<unsigned long long>(mask & 0xFFFFFFFFFFFFFFFF))

    def read_signal(self, int sid):
        """Read (val, mask) for a signal."""
        cdef int off, wi
        cdef object acc_v, acc_m
        if not (0 <= sid < self.sig_count):
            return (0, 0)
        if self._wide_allocated and self.wide_sig_offset[sid] >= 0:
            off = self.wide_sig_offset[sid]
            acc_v = 0; acc_m = 0
            for wi in range(WIDE_WORDS):
                acc_v |= (<object>self.wide_sig_val[off + wi]) << (64 * wi)
                acc_m |= (<object>self.wide_sig_mask[off + wi]) << (64 * wi)
            return (acc_v, acc_m)
        return (<object>(<unsigned long long>self.sig_val[sid]), <object>(<unsigned long long>self.sig_mask[sid]))

    def set_time(self, long long t):
        self.sim_time = t

    # ── Trace change detection (sim/trace.py TraceHub) ─────────────

    def trace_set(self, list sids):
        """Trace these signals: `trace_poll` reports which changed since the
        last poll (the current values are the baseline). Like the compiled
        engine's CompiledSim.trace_poll; it replaces reading every traced
        signal from Python each time step. Returns the positions in *sids*
        of the signals it can't trace (kept in the wide word pool), which
        trace_poll's indices then skip: its `k` indexes the accepted ones."""
        cdef int k, j, n
        cdef list accepted = []
        cdef list rejected = []
        for j in range(len(sids)):
            if self._wide_allocated and self.wide_sig_offset[<int>sids[j]] >= 0:
                rejected.append(j)
            else:
                accepted.append(sids[j])
        sids = accepted
        n = len(sids)
        free(self.tr_sids)
        free(self.tr_last_v)
        free(self.tr_last_m)
        self.tr_sids = NULL
        self.tr_last_v = NULL
        self.tr_last_m = NULL
        self.tr_n = 0
        if n == 0:
            return rejected
        self.tr_sids = <int *>malloc(n * sizeof(int))
        self.tr_last_v = <long long *>malloc(n * sizeof(long long))
        self.tr_last_m = <long long *>malloc(n * sizeof(long long))
        if self.tr_sids == NULL or self.tr_last_v == NULL or self.tr_last_m == NULL:
            raise MemoryError()
        for k in range(n):
            self.tr_sids[k] = sids[k]
            self.tr_last_v[k] = self.sig_val[self.tr_sids[k]]
            self.tr_last_m[k] = self.sig_mask[self.tr_sids[k]]
        self.tr_n = n
        return rejected

    def trace_poll(self):
        """``[(k, val, mask), ...]`` for each traced signal (index into the
        `trace_set` list) that changed since the last poll, masked to the
        signal's width (as `read_signal` + `Value` would give)."""
        cdef int k, sid, w
        cdef long long v, m
        cdef unsigned long long wm
        cdef list out = []
        for k in range(self.tr_n):
            sid = self.tr_sids[k]
            v = self.sig_val[sid]
            m = self.sig_mask[sid]
            if v != self.tr_last_v[k] or m != self.tr_last_m[k]:
                self.tr_last_v[k] = v
                self.tr_last_m[k] = m
                w = self.sig_width[sid]
                wm = 0xFFFFFFFFFFFFFFFFULL if w >= 64 else ((1ULL << w) - 1 if w > 0 else 1ULL)
                # (as Value(): val bits under the mask read 0)
                out.append((k, <unsigned long long>v & wm, <unsigned long long>m & wm))
        return out

    # ── Snapshot / edge detection helpers ─────────────────────────

    def snapshot_signals(self):
        """Return (list_val, list_mask) snapshot for edge detection."""
        cdef int i, off, wi
        cdef object acc_v, acc_m
        cdef list v = []
        cdef list m = []
        for i in range(self.sig_count):
            if self._wide_allocated and self.wide_sig_offset[i] >= 0:
                off = self.wide_sig_offset[i]
                acc_v = 0; acc_m = 0
                for wi in range(WIDE_WORDS):
                    acc_v |= (<object>self.wide_sig_val[off + wi]) << (64 * wi)
                    acc_m |= (<object>self.wide_sig_mask[off + wi]) << (64 * wi)
                v.append(acc_v)
                m.append(acc_m)
            else:
                # (Unsigned, as the Python VM and the reference context hold
                # them: a 64-bit value with its top bit set came back
                # negative, and `_sync_from_ref_ctx` took it for a change --
                # waking an `always @*` at t=0 on vm-fast only; ivtest pr2986528.)
                v.append(<object>(<unsigned long long>self.sig_val[i]))
                m.append(<object>(<unsigned long long>self.sig_mask[i]))
        return (v, m)

    # ── Sync helpers (for Python-side scheduler compat) ──────────

    def sync_signals_from_lists(self, list val_list, list mask_list):
        """Copy Python lists back into C arrays (used after initial blocks)."""
        cdef int i, off, wi
        cdef object pv, pm
        for i in range(self.sig_count):
            pv = val_list[i]
            pm = mask_list[i]
            if self._wide_allocated and self.wide_sig_offset[i] >= 0:
                off = self.wide_sig_offset[i]
                for wi in range(WIDE_WORDS):
                    self.wide_sig_val[off + wi]  = <unsigned long long>((int(pv) >> (64 * wi)) & 0xFFFFFFFFFFFFFFFF)
                    self.wide_sig_mask[off + wi] = <unsigned long long>((int(pm) >> (64 * wi)) & 0xFFFFFFFFFFFFFFFF)
            else:
                # Values may arrive as large unsigned ints (0 to 2^64-1) from
                # the reference executor.  Mask to 64 bits then reinterpret as
                # signed so the C long long array doesn't overflow.
                self.sig_val[i]  = <long long>(<unsigned long long>(pv & 0xFFFFFFFFFFFFFFFF))
                self.sig_mask[i] = <long long>(<unsigned long long>(pm & 0xFFFFFFFFFFFFFFFF))

    def sync_signals_to_lists(self, list val_list, list mask_list):
        """Copy C arrays out to Python lists (used for ref_ctx sync)."""
        cdef int i, off, wi
        cdef object acc_v, acc_m
        for i in range(self.sig_count):
            if self._wide_allocated and self.wide_sig_offset[i] >= 0:
                off = self.wide_sig_offset[i]
                acc_v = 0; acc_m = 0
                for wi in range(WIDE_WORDS):
                    acc_v |= (<object>self.wide_sig_val[off + wi]) << (64 * wi)
                    acc_m |= (<object>self.wide_sig_mask[off + wi]) << (64 * wi)
                val_list[i]  = acc_v
                mask_list[i] = acc_m
            else:
                val_list[i]  = <object>(<unsigned long long>self.sig_val[i])  # (unsigned: see snapshot_signals)
                mask_list[i] = <object>(<unsigned long long>self.sig_mask[i])

    # ── Delta-loop setup & execution ─────────────────────────────

    def setup_processes(
        self,
        list proc_types,         # [n_procs] int: 0=cont, 1=combo, 2=seq
        list sig_sens_lists,     # [sig_count] list[int] — proc indices sensitive to each sig
        list cont_indices_list,  # list[int] — global proc indices for continuous assigns
        list cont_sens_lists,    # [len(cont_indices)] list[int] — sig IDs each cont proc is sensitive to
        list proc_edge_lists,    # [n_procs] list[(sig_id, edge_type_int)] — 0=posedge, 1=negedge
    ):
        """Build C-level sensitivity / edge / process-type arrays.  Called once."""
        cdef int i, j, n, offset, total

        # ── Process type flags ──
        self.proc_is_combo = <char *>malloc(self.n_procs * sizeof(char))
        self.proc_is_seq   = <char *>malloc(self.n_procs * sizeof(char))
        self.proc_starts   = <char *>malloc(self.n_procs * sizeof(char))
        for i in range(self.n_procs):
            pt = <int>proc_types[i]
            # (4: a combinational proc that also runs once at time 0.)
            self.proc_is_combo[i] = 1 if pt == 1 or pt == 4 else 0
            self.proc_is_seq[i]   = 1 if pt == 2 else 0
            self.proc_starts[i]   = 1 if pt == 4 else 0

        # ── Sensitivity CSR: sig → proc indices ──
        total = 0
        for i in range(self.sig_count):
            total += len(sig_sens_lists[i])
        self.sens_offset = <int *>malloc((self.sig_count + 1) * sizeof(int))
        self.sens_procs  = <int *>malloc(max(total, 1) * sizeof(int))
        offset = 0
        for i in range(self.sig_count):
            self.sens_offset[i] = offset
            lst = sig_sens_lists[i]
            for j in range(len(lst)):
                self.sens_procs[offset] = <int>lst[j]
                offset += 1
        self.sens_offset[self.sig_count] = offset

        # ── Continuous assign indices + sensitivity ──
        self.cont_count = len(cont_indices_list)
        self.cont_indices = <int *>malloc(max(self.cont_count, 1) * sizeof(int))
        for i in range(self.cont_count):
            self.cont_indices[i] = <int>cont_indices_list[i]

        total = 0
        for i in range(self.cont_count):
            total += len(cont_sens_lists[i])
        self.cont_sens_offset = <int *>malloc((self.cont_count + 1) * sizeof(int))
        self.cont_sens_sigs   = <int *>malloc(max(total, 1) * sizeof(int))
        offset = 0
        for i in range(self.cont_count):
            self.cont_sens_offset[i] = offset
            lst = cont_sens_lists[i]
            for j in range(len(lst)):
                self.cont_sens_sigs[offset] = <int>lst[j]
                offset += 1
        self.cont_sens_offset[self.cont_count] = offset

        # Reverse index: signal → continuous-assignment indices in the
        # original order. This avoids scanning unrelated assignments on
        # every clock edge or NBA propagation pass.
        cont_rev_lists = [[] for _ in range(self.sig_count)]
        for i in range(self.cont_count):
            for sid in cont_sens_lists[i]:
                cont_rev_lists[sid].append(i)
        self.cont_rev_offset = <int *>malloc((self.sig_count + 1) * sizeof(int))
        self.cont_rev_indices = <int *>malloc(max(total, 1) * sizeof(int))
        self.cont_ready = <char *>malloc(max(self.cont_count, 1) * sizeof(char))
        self.cont_work = <int *>malloc(max(self.cont_count, 1) * sizeof(int))
        if (self.cont_rev_offset == NULL or self.cont_rev_indices == NULL or
                self.cont_ready == NULL or self.cont_work == NULL):
            raise MemoryError("VM Cython interpreter: out of memory building continuous-assign index")
        offset = 0
        for i in range(self.sig_count):
            self.cont_rev_offset[i] = offset
            lst = cont_rev_lists[i]
            for j in range(len(lst)):
                self.cont_rev_indices[offset] = <int>lst[j]
                offset += 1
        self.cont_rev_offset[self.sig_count] = offset
        for i in range(self.cont_count):
            self.cont_ready[i] = 0

        # ── Edge info CSR: proc → (sig_id, edge_type) ──
        total = 0
        for i in range(self.n_procs):
            total += len(proc_edge_lists[i])
        self.edge_offset = <int *>malloc((self.n_procs + 1) * sizeof(int))
        self.edge_sigs   = <int *>malloc(max(total, 1) * sizeof(int))
        self.edge_types  = <int *>malloc(max(total, 1) * sizeof(int))
        offset = 0
        for i in range(self.n_procs):
            self.edge_offset[i] = offset
            lst = proc_edge_lists[i]
            for j in range(len(lst)):
                pair = lst[j]
                self.edge_sigs[offset]  = <int>pair[0]
                self.edge_types[offset] = <int>pair[1]
                offset += 1
        self.edge_offset[self.n_procs] = offset

        # Native batching needs pre-phase values only for edge-sensitive
        # signals, and resets fired flags only for processes that can fire.
        # Keep the full snapshot/flag arrays for the event-driven VM path.
        edge_sids = sorted({pair[0] for edges in proc_edge_lists for pair in edges})
        edge_procs = [i for i in range(self.n_procs) if proc_edge_lists[i]]
        self.batch_edge_sig_count = len(edge_sids)
        self.batch_edge_proc_count = len(edge_procs)
        self.batch_edge_sids = <int *>malloc(max(self.batch_edge_sig_count, 1) * sizeof(int))
        self.batch_edge_procs = <int *>malloc(max(self.batch_edge_proc_count, 1) * sizeof(int))
        if self.batch_edge_sids == NULL or self.batch_edge_procs == NULL:
            raise MemoryError("VM Cython interpreter: out of memory building batch edge index")
        for i in range(self.batch_edge_sig_count):
            self.batch_edge_sids[i] = <int>edge_sids[i]
        for i in range(self.batch_edge_proc_count):
            self.batch_edge_procs[i] = <int>edge_procs[i]

        # ── Snapshot arrays ──
        self.snap_val  = <long long *>malloc(self.sig_count * sizeof(long long))
        self.snap_mask = <long long *>malloc(self.sig_count * sizeof(long long))
        for i in range(self.sig_count):
            self.snap_val[i]  = self.sig_val[i]
            self.snap_mask[i] = self.sig_mask[i]
            # (A wide signal: its word 0 -- see take_snapshot.)
            if self.wctx_c.sig_offset != NULL and self.wctx_c.sig_offset[i] >= 0:
                self.snap_val[i]  = <long long>self.wctx_c.sig_val[self.wctx_c.sig_offset[i]]
                self.snap_mask[i] = <long long>self.wctx_c.sig_mask[self.wctx_c.sig_offset[i]]

        # ── Working buffers ──
        self.seq_fired    = <char *>malloc(self.n_procs * sizeof(char))
        self.trig_flag    = <char *>malloc(self.n_procs * sizeof(char))
        self.triggered_buf = <int *>malloc(self.n_procs * sizeof(int))
        self.is_changed   = <char *>malloc(self.sig_count * sizeof(char))
        free(self.own_pid)
        self.own_pid      = <int *>malloc(self.sig_count * sizeof(int))
        self.is_work      = <char *>malloc(self.sig_count * sizeof(char))
        # changed_buf starts at sig_count entries (the common case: each
        # signal changes at most once per delta cycle) but is NOT actually
        # bounded by sig_count -- _propagate_cont_assigns's diamond-
        # propagation re-queueing can push the same signal multiple times
        # across passes, so it grows via realloc (see _changed_buf_push)
        # whenever it fills up, rather than assuming this initial size is
        # a hard cap.
        self.changed_cap  = self.sig_count
        self.changed_buf  = <int *>malloc(self.changed_cap * sizeof(int))
        for i in range(self.n_procs):
            self.seq_fired[i] = 0
            self.trig_flag[i] = 0
        for i in range(self.sig_count):
            self.is_changed[i] = 0
            self.own_pid[i] = -1
            self.is_work[i] = 0

        self._procs_setup = True

    def setup_continuous_order(self, list order, int depth):
        """Install the scheduler's verified batch-only dependency order."""
        cdef int rank, index, word_count
        if (not self._procs_setup or self.cont_topo_rank != NULL or depth <= 0 or
                sorted(order) != list(range(self.cont_count))):
            raise ValueError("Invalid continuous-assignment dependency plan")
        self.cont_topo_rank = <int *>malloc(max(self.cont_count, 1) * sizeof(int))
        self.cont_topo_procs = <int *>malloc(max(self.cont_count, 1) * sizeof(int))
        word_count = max((self.cont_count + 63) // 64, 1)
        self.cont_topo_group_count = (word_count + 63) // 64
        self.cont_topo_words = <unsigned long long *>malloc(word_count * sizeof(unsigned long long))
        self.cont_topo_groups = <unsigned long long *>malloc(self.cont_topo_group_count * sizeof(unsigned long long))
        if (self.cont_topo_rank == NULL or self.cont_topo_procs == NULL or
                self.cont_topo_words == NULL or self.cont_topo_groups == NULL):
            raise MemoryError("VM Cython interpreter: out of memory building dependency order")
        memset(self.cont_topo_words, 0, word_count * sizeof(unsigned long long))
        memset(self.cont_topo_groups, 0, self.cont_topo_group_count * sizeof(unsigned long long))
        for rank in range(self.cont_count):
            index = order[rank]
            self.cont_topo_rank[index] = rank
            self.cont_topo_procs[rank] = self.cont_indices[index]
        self.cont_topo_depth = depth

    def take_snapshot(self):
        """Copy current signal values to snapshot arrays for edge detection."""
        cdef int i, off
        for i in range(self.sig_count):
            self.snap_val[i]  = self.sig_val[i]
            self.snap_mask[i] = self.sig_mask[i]
            # (A wide signal's word 0, where its edge bit lives -- its narrow
            # slot isn't kept, so a posedge of one never fired.)
            if self.wctx_c.sig_offset != NULL:
                off = self.wctx_c.sig_offset[i]
                if off >= 0:
                    self.snap_val[i]  = <long long>self.wctx_c.sig_val[off]
                    self.snap_mask[i] = <long long>self.wctx_c.sig_mask[off]

    def reset_seq_fired(self):
        """Reset per-timestep sequential-process fired flags."""
        cdef int i
        for i in range(self.n_procs):
            self.seq_fired[i] = 0

    cdef void _fill_delta_ctx(self, DeltaCtx *dc, int delta_limit) noexcept:
        dc.sig_val = self.sig_val
        dc.sig_mask = self.sig_mask
        dc.sig_width = self.sig_width
        dc.sig_count = self.sig_count
        dc.const_val = self.const_val
        dc.const_mask = self.const_mask
        dc.const_width = self.const_width
        dc.const_count = self.const_count
        dc.all_ops = self.all_ops
        dc.all_a1 = self.all_a1
        dc.prog_offset = self.prog_offset
        dc.prog_length = self.prog_length
        dc.sens_offset = self.sens_offset
        dc.sens_procs = self.sens_procs
        dc.proc_is_combo = self.proc_is_combo
        dc.proc_starts = self.proc_starts
        dc.proc_is_seq = self.proc_is_seq
        dc.cont_indices = self.cont_indices
        dc.cont_count = self.cont_count
        dc.cont_sens_offset = self.cont_sens_offset
        dc.cont_sens_sigs = self.cont_sens_sigs
        dc.cont_rev_offset = self.cont_rev_offset
        dc.cont_rev_indices = self.cont_rev_indices
        dc.cont_ready = self.cont_ready
        dc.cont_work = self.cont_work
        dc.cont_topo_rank = self.cont_topo_rank
        dc.cont_topo_procs = self.cont_topo_procs
        dc.cont_topo_depth = 0  # The ordinary event loop retains multi-pass order.
        dc.cont_topo_words = self.cont_topo_words
        dc.cont_topo_groups = self.cont_topo_groups
        dc.cont_topo_group_count = self.cont_topo_group_count
        dc.edge_offset = self.edge_offset
        dc.edge_sigs = self.edge_sigs
        dc.edge_types = self.edge_types
        dc.snap_val = self.snap_val
        dc.snap_mask = self.snap_mask
        dc.seq_fired = self.seq_fired
        dc.is_changed = self.is_changed
        dc.own_pid = self.own_pid
        dc.proc_count = self.n_procs
        dc.all_combos_first = 0
        dc.is_work = self.is_work
        dc.changed_buf = self.changed_buf
        dc.changed_cap = self.changed_cap
        dc.trig_flag = self.trig_flag
        dc.triggered_buf = self.triggered_buf
        dc.nba_buf = self.nba_buf
        dc.nba_cap = self.nba_cap
        dc.dirty_buf = self.dirty_buf
        dc.dirty_cap = self.dirty_cap
        dc.dirty_mark = self.dirty_mark
        dc.nba_mem_buf = self.nba_mem_buf
        dc.nba_mem_cap = self.nba_mem_cap
        dc.disp_buf = &self.disp_buf
        dc.disp_pos = &self.disp_pos
        dc.disp_cap = &self.disp_cap
        dc.delta_limit = delta_limit
        dc.sim_time = self.sim_time
        dc.mem_val = self.mem_val
        dc.mem_mask = self.mem_mask
        dc.mem_elem_width = self.mem_elem_width
        dc.mem_depth = self.mem_depth
        dc.mem_base = self.mem_base
        dc.mem_count = self.mem_count
        dc.nba_hold = 0
        dc.seq_only = 0
        dc.nba_only = 0
        dc.held_nba_count = 0
        dc.held_nba_mem_count = 0
        if not self.nba_held:
            # (Unless a held delta loop left them queued: see run_delta_loop.)
            self.wide_nba_count = 0           # reset before delta loop
            self.wide_part_nba_count = 0      # reset before delta loop
        dc.wctx = self.wctx_c   # copied by value; nba_count/nba_part_count ptrs stay valid


    def run_delta_loop(
        self, list changed_sids, int delta_limit, bint all_combos_first=False, bint hold_nba=False,
        bint seq_only=False, bint nba_only=False,
    ):
        """Run the full delta cycle loop in C.

        Args:
            changed_sids: list of signal IDs changed by events.
            delta_limit:  max delta iterations before raising.
            hold_nba:     settle without applying NBAs, leaving them queued
                          for the next call (which applies them first): the
                          scheduler resumes coroutines whose event fired
                          between the two, before the NBA region.
            seq_only:     (with hold_nba) only fire the clocked processes
                          *changed_sids* trigger, and return the changed
                          sids -- those and their writes -- for the next
                          call: a coroutine woken by a clock edge resumes in
                          between, after the edge's native clocked processes
                          but before the logic they feed (as reference).
            nba_only:     apply the NBAs a held call left (the NBA region),
                          propagate them through the continuous assigns,
                          and return the changed sids, for a seq_only call.

        Returns:
            The changed sids (a list) when *seq_only* or *nba_only*, else None.

        Raises:
            CyStopSimulation: on $finish.
            RuntimeError: on delta limit exceeded.
        """
        cdef DeltaCtx dc
        cdef int changed_count = len(changed_sids)
        cdef int i, status, sid
        cdef int new_cap
        cdef int *new_buf
        cdef list pending = None

        self._fill_delta_ctx(&dc, delta_limit)
        dc.all_combos_first = all_combos_first
        dc.nba_hold = hold_nba or seq_only
        dc.seq_only = seq_only
        dc.nba_only = nba_only
        dc.held_nba_count = self.held_nba_count
        dc.held_nba_mem_count = self.held_nba_mem_count

        # Populate the initial changed set. Grow changed_buf up front if the
        # caller handed us more entries than it currently holds -- mirrors
        # _changed_buf_push's growth (see its docstring) rather than
        # assuming len(changed_sids) <= dc.changed_cap.
        if changed_count > dc.changed_cap:
            new_cap = changed_count
            new_buf = <int *>realloc(dc.changed_buf, new_cap * sizeof(int))
            if new_buf == NULL:
                raise MemoryError("VM Cython interpreter: out of memory growing changed_buf")
            dc.changed_buf = new_buf
            dc.changed_cap = new_cap
            self.changed_buf = dc.changed_buf
            self.changed_cap = dc.changed_cap
        for i in range(changed_count):
            sid = <int>changed_sids[i]
            dc.changed_buf[i] = sid
            self.is_changed[sid] = 1

        # Run entirely in C (no GIL needed)
        with nogil:
            status = _run_delta_loop_core(&dc, &changed_count)

        # Sync back regardless of status: _changed_buf_push may have grown
        # (and therefore moved) dc.changed_buf via realloc inside the nogil
        # call -- if we don't propagate the new pointer/capacity back to
        # self here, self.changed_buf is left dangling (realloc may have
        # freed the old block when it moved), and the next call -- or
        # __dealloc__ -- would read/free through a stale pointer.
        self.changed_buf = dc.changed_buf
        self.changed_cap = dc.changed_cap
        self.held_nba_count = dc.held_nba_count if status >= 0 else 0
        self.held_nba_mem_count = dc.held_nba_mem_count if status >= 0 else 0
        self.nba_held = (hold_nba or seq_only) and status >= 0

        if seq_only or nba_only:
            pending = []
            for i in range(changed_count):
                sid = dc.changed_buf[i]
                pending.append(sid)
                self.is_changed[sid] = 0
                self.own_pid[sid] = -1
        self._check_delta_status(status, delta_limit)
        return pending

    cdef void _check_delta_status(self, int status, int delta_limit) except *:
        if status == 1:
            raise CyStopSimulation()
        if status == 2:
            raise RuntimeError(
                "VM Cython interpreter: buffer overflow (NBA/display capacity exceeded). "
                "Increase NBA_MAX/DISP_BUF_CAP and rebuild."
            )
        if status == 3:
            raise MemoryError("VM Cython interpreter: out of memory growing changed_buf")
        if status == -1:
            raise RuntimeError(f"Delta cycle limit ({delta_limit}) exceeded")

    def prepare_batch_clock(self, int sid):
        """Establish the initial low clock without manufacturing a startup edge."""
        if not self._procs_setup or sid < 0 or sid >= self.sig_count:
            raise ValueError("Invalid batch clock")
        self.sig_val[sid] = self.snap_val[sid] = 0
        self.sig_mask[sid] = self.snap_mask[sid] = 0

    def get_time(self):
        return self.sim_time

    def batch_run(self, long long cycles, int clk_sid, long long clock_period,
                  const long long[::1] ev_cycles, const int[::1] ev_sids,
                  const unsigned long long[::1] ev_vals, int delta_limit,
                  bint quiet_clock_fall=False):
        """Clock a prepared design in C; return completed cycles, stop flag, output.

        Events settle before the posedge. Posedges occur at start + i*period,
        negedges at start + i*period + period//2. A stopped partial cycle is not
        counted. Display output and existing opcode fallbacks may acquire the GIL.
        """
        cdef DeltaCtx dc
        cdef long long cycle, high_time = clock_period // 2
        cdef long long completed = 0
        cdef Py_ssize_t ev = 0, n_events = ev_cycles.shape[0]
        cdef int phase, sid, k, status = 0, changed_count = 0
        cdef long long value
        cdef list output = []
        if not self._procs_setup or clk_sid < 0 or clk_sid >= self.sig_count:
            raise ValueError("Invalid batch clock")
        if cycles < 0 or clock_period < 2 or self.sig_width[clk_sid] != 1:
            raise ValueError("Invalid batch cycles, period, or clock width")
        if cycles > (0x7fffffffffffffff - self.sim_time) // clock_period:
            raise OverflowError("Batch simulation time exceeds signed 64-bit range")
        if ev_sids.shape[0] != n_events or ev_vals.shape[0] != n_events:
            raise ValueError("Batch event arrays must have equal lengths")
        for ev in range(n_events):
            sid = ev_sids[ev]
            if sid < 0 or sid >= self.sig_count or sid == clk_sid or self.sig_width[sid] > 64:
                raise ValueError("Invalid batch event signal")
            if ev_cycles[ev] < 0 or ev_cycles[ev] >= cycles:
                raise ValueError("Batch event cycle out of range")
            if ev > 0 and ev_cycles[ev] < ev_cycles[ev - 1]:
                raise ValueError("Batch events must be sorted")
        ev = 0
        self._fill_delta_ctx(&dc, delta_limit)
        if self.cont_topo_depth <= delta_limit:
            dc.cont_topo_depth = self.cont_topo_depth
        try:
            with nogil:
                for cycle in range(cycles):
                    # Separate stimulus, rising-edge and falling-edge phases.
                    for phase in range(3):
                        if phase == 0 and (ev == n_events or ev_cycles[ev] != cycle):
                            continue
                        if phase == 2:
                            dc.sim_time += high_time
                            if quiet_clock_fall:
                                # No process or assign can observe clk falling.
                                # Keep the externally readable clock state and
                                # time correct without a snapshot/delta pass.
                                dc.sig_val[clk_sid] = 0
                                dc.sig_mask[clk_sid] = 0
                                continue
                        if self.batch_edge_sig_count * 4 >= dc.sig_count:
                            memcpy(dc.snap_val, dc.sig_val, dc.sig_count * sizeof(long long))
                            memcpy(dc.snap_mask, dc.sig_mask, dc.sig_count * sizeof(long long))
                        else:
                            for k in range(self.batch_edge_sig_count):
                                sid = self.batch_edge_sids[k]
                                dc.snap_val[sid] = dc.sig_val[sid]
                                dc.snap_mask[sid] = dc.sig_mask[sid]
                        if dc.wctx.sig_offset != NULL:
                            # (A wide edge signal: its word 0 -- see take_snapshot.)
                            for k in range(self.batch_edge_sig_count):
                                sid = self.batch_edge_sids[k]
                                if dc.wctx.sig_offset[sid] >= 0:
                                    dc.snap_val[sid] = <long long>dc.wctx.sig_val[dc.wctx.sig_offset[sid]]
                                    dc.snap_mask[sid] = <long long>dc.wctx.sig_mask[dc.wctx.sig_offset[sid]]
                        if self.batch_edge_proc_count * 4 >= self.n_procs:
                            memset(dc.seq_fired, 0, self.n_procs * sizeof(char))
                        else:
                            for k in range(self.batch_edge_proc_count):
                                dc.seq_fired[self.batch_edge_procs[k]] = 0
                        changed_count = 0
                        if phase == 0:
                            while ev < n_events and ev_cycles[ev] == cycle:
                                sid = ev_sids[ev]
                                value = <long long>ev_vals[ev] & mask_for_width(dc.sig_width[sid])
                                if dc.sig_val[sid] != value or dc.sig_mask[sid] != 0:
                                    dc.sig_val[sid] = value
                                    dc.sig_mask[sid] = 0
                                    if not dc.is_changed[sid]:
                                        dc.is_changed[sid] = 1
                                        status = _changed_buf_push(&dc, sid, &changed_count)
                                        if status != 0:
                                            break
                                ev += 1
                        else:
                            dc.sig_val[clk_sid] = 1 if phase == 1 else 0
                            dc.sig_mask[clk_sid] = 0
                            dc.is_changed[clk_sid] = 1
                            status = _changed_buf_push(&dc, clk_sid, &changed_count)
                        if status == 0 and changed_count:
                            status = _run_delta_loop_core(&dc, &changed_count)
                        if self.disp_pos:
                            with gil:
                                output.append((dc.sim_time, self.drain_display_buffer()))
                        if status != 0:
                            break
                    if status != 0:
                        break
                    completed += 1
                    dc.sim_time += clock_period - high_time
        finally:
            # Propagation can realloc changed_buf, including on an error path.
            self.changed_buf = dc.changed_buf
            self.changed_cap = dc.changed_cap
            self.sim_time = dc.sim_time
        if status != 1:
            self._check_delta_status(status, delta_limit)
        return completed, status == 1, output

    def drain_display_buffer(self):
        """Read display events from the C buffer and return as list of tuples.

        Each tuple is (fmt_id, is_monitor, [(val, mask, width), ...]).
        The caller (scheduler) is responsible for formatting using _format_display.
        Resets the buffer position to 0 after draining.
        """
        cdef int pos = 0
        cdef int fmt_id, n_args, is_monitor, width
        cdef int k, j
        events = []
        while pos < self.disp_pos:
            fmt_id = <int>self.disp_buf[pos]
            n_args = <int>self.disp_buf[pos + 1]
            is_monitor = <int>self.disp_buf[pos + 2]
            pos += 3
            args = []
            for k in range(n_args):
                width = <int>self.disp_buf[pos + 2]
                if width >= 0:
                    args.append((self.disp_buf[pos], self.disp_buf[pos + 1], width))
                    pos += 3
                    continue
                # A wide argument: its words follow (see _disp_push).
                pos += 3
                val = 0
                mask = 0
                for j in range(WIDE_WORDS):
                    val |= (<object>(<unsigned long long>self.disp_buf[pos + j])) << (64 * j)
                    mask |= (<object>(<unsigned long long>self.disp_buf[pos + WIDE_WORDS + j])) << (64 * j)
                pos += 2 * WIDE_WORDS
                args.append((val, mask, -width))
            events.append((fmt_id, is_monitor, args))
        self.disp_pos = 0
        return events
