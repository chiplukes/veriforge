
# ``$__vf_real(op, a, b)`` (sim/reals.py, which has the reference version,
# real_op): IEEE 754 double operations on 64-bit bit patterns. Shared by the
# compiled engine (pasted into every generated module) and vm-fast
# (`include`d by sim/vm/_interp_fast.pyx). The op numbers are reals.py's.
from libc.math cimport pow as _vf_pow, trunc as _vf_trunc, fabs as _vf_fabs, fmod as _vf_fmod
from libc.math cimport log as _vf_log, log10 as _vf_log10, exp as _vf_exp, sqrt as _vf_sqrt
from libc.math cimport floor as _vf_floor, ceil as _vf_ceil, sin as _vf_sin, cos as _vf_cos, tan as _vf_tan
from libc.math cimport asin as _vf_asin, acos as _vf_acos, atan as _vf_atan, atan2 as _vf_atan2
from libc.math cimport sinh as _vf_sinh, cosh as _vf_cosh, tanh as _vf_tanh, hypot as _vf_hypot
from libc.math cimport asinh as _vf_asinh, acosh as _vf_acosh, atanh as _vf_atanh
from libc.math cimport frexp as _vf_frexp, ldexp as _vf_ldexp
from libc.string cimport memcpy as _vf_memcpy
cimport cython as _vf_cython

cdef inline double _vf_bits_to_d(unsigned long long b) noexcept nogil:
    cdef double x
    _vf_memcpy(&x, &b, 8)
    return x

cdef inline unsigned long long _vf_d_to_bits(double x) noexcept nogil:
    cdef unsigned long long b
    if x != x:
        return 0x7FF8000000000000ULL  # (reals.py CANONICAL_NAN)
    _vf_memcpy(&b, &x, 8)
    return b

cdef inline unsigned long long _vf_real_to_int(double x, int truncate) noexcept nogil:
    # Round half away from zero (or truncate); the exact value mod 2**64
    # when it doesn't fit; NaN and infinities give 0 (reals.py real_to_int).
    cdef double n, r
    if x != x or x - x != 0.0:
        return 0
    n = _vf_trunc(x)
    if not truncate and _vf_fabs(x - n) >= 0.5:
        n = n + 1.0 if x > 0 else n - 1.0
    if _vf_fabs(n) < 9.2e18:
        return <unsigned long long>(<long long>n)
    r = _vf_fmod(n, 18446744073709551616.0)  # (exact: n is an integer)
    if r < 0:
        r = r + 18446744073709551616.0
    if r >= 9223372036854775808.0:
        return <unsigned long long>(<long long>(r - 18446744073709551616.0))
    return <unsigned long long>(<long long>r)

cdef inline int _vf_clog2_d(double n) noexcept nogil:
    # The clog2 of a positive integral double.
    cdef int e
    cdef double m
    if n <= 1.0:
        return 0
    m = _vf_frexp(n, &e)  # (n = m * 2**e, 0.5 <= m < 1)
    return e - 1 if m == 0.5 else e

cdef inline unsigned long long _vf_real_clog2(double x) noexcept nogil:
    # reals.py real_clog2: of x rounded; a negative value at its signed
    # width, at least 32 bits, then unsigned. An infinity or NaN gives 0 (x).
    cdef double n
    cdef int w
    if x != x or x - x != 0.0:
        return 0
    n = _vf_trunc(x)
    if _vf_fabs(x - n) >= 0.5:
        n = n + 1.0 if x > 0 else n - 1.0
    if n >= 0:
        return <unsigned long long>_vf_clog2_d(n)
    w = _vf_clog2_d(-n) + 1
    if w < 32:
        w = 32
    return <unsigned long long>(w - 1 if -n == _vf_ldexp(1.0, w - 1) else w)

@_vf_cython.cdivision(True)
cdef inline unsigned long long _vf_real_op(int op, unsigned long long a, unsigned long long am, int aw,
                                           unsigned long long b) noexcept nogil:
    cdef double x, y, r
    cdef unsigned long long v
    cdef int w
    if op == 0 or op == 1:  # ITOR_S / ITOR_U: a is a b-bit integer
        w = <int>b if b else aw
        if w <= 0:
            w = 1
        v = a & ~am
        if w < 64:
            v &= (1ULL << w) - 1
            if op == 0 and (v >> (w - 1)) & 1:
                return _vf_d_to_bits(<double>(<long long>(v | ~((1ULL << w) - 1))))
            return _vf_d_to_bits(<double>v)
        if op == 0:
            return _vf_d_to_bits(<double>(<long long>v))
        return _vf_d_to_bits(<double>v)
    x = _vf_bits_to_d(a)
    if op == 10:  # RTOI
        return _vf_real_to_int(x, 0)
    if op == 11:  # TRUNC
        return _vf_real_to_int(x, 1)
    if op == 33:  # CLOG2
        return _vf_real_clog2(x)
    y = _vf_bits_to_d(b)
    if op == 7:  # LT
        return 1 if x < y else 0
    if op == 8:  # LE
        return 1 if x <= y else 0
    if op == 9:  # EQ
        return 1 if x == y else 0
    if op == 2:
        r = x + y
    elif op == 3:
        r = x - y
    elif op == 4:
        r = x * y
    elif op == 5:
        r = x / y
    elif op == 6:
        r = _vf_pow(x, y)
    elif op < 18:  # (the math functions, reals.py LN..HYPOT)
        if op == 12:
            r = _vf_log(x)
        elif op == 13:
            r = _vf_log10(x)
        elif op == 14:
            r = _vf_exp(x)
        elif op == 15:
            r = _vf_sqrt(x)
        elif op == 16:
            r = _vf_floor(x)
        else:
            r = _vf_ceil(x)
    elif op < 24:
        if op == 18:
            r = _vf_sin(x)
        elif op == 19:
            r = _vf_cos(x)
        elif op == 20:
            r = _vf_tan(x)
        elif op == 21:
            r = _vf_asin(x)
        elif op == 22:
            r = _vf_acos(x)
        else:
            r = _vf_atan(x)
    elif op == 24:
        r = _vf_sinh(x)
    elif op == 25:
        r = _vf_cosh(x)
    elif op == 26:
        r = _vf_tanh(x)
    elif op == 27:
        r = _vf_asinh(x)
    elif op == 28:
        r = _vf_acosh(x)
    elif op == 29:
        r = _vf_atanh(x)
    elif op == 30:
        r = _vf_atan2(x, y)
    elif op == 31:
        r = _vf_hypot(x, y)
    else:  # FMOD
        r = _vf_fmod(x, y)
    return _vf_d_to_bits(r)
