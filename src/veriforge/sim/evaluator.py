"""Expression evaluator for the Verilog simulation engine.

Walks the model's Expression tree and returns a simulated Value.
Uses flat if/elif dispatch with ``type(expr) is X`` for fast exact-type
matching (single pointer compare, no MRO walk).

The evaluator does NOT own signal state — it reads from an EvalContext
that the caller provides. This keeps the evaluator pure and testable.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING

from veriforge.model.expressions import (
    AssignmentPattern,
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    Mintypmax,
    PartSelect,
    RangeSelect,
    Replication,
    StreamingConcatenation,
    StringLiteral,
    TernaryOp,
    UnaryOp,
)

from veriforge.model.statements import SystemTaskCall

from .elaborate import match_assignment_pattern_layout
from veriforge.model.functions import unranged_return_width

from veriforge.semantics import DIST_FUNCTIONS as _DIST_FUNCTIONS

from .file_io import FILE_FUNCTIONS as _FILE_FUNCTIONS
from .strings import FORMAT_VALUE_ATTR, RUNTIME_FORMAT_ATTR
from .strings import STRING_FUNCTION_WIDTHS as _STRING_FUNCTION_WIDTHS
from .strings import STRING_FUNCTIONS as _STRING_FUNCTIONS
from .strings import STRING_WIDTH as _STRING_WIDTH
from .strings import eval_string_function as _eval_string_function
from .strings import string_value as _string_value
from veriforge.semantics import (
    INTEGER_SYSTEM_FUNCTIONS,
    MAX_CALL_DEPTH,
    const_div,
    const_mod,
    function_result_starts_unknown,
    literal_width,
)

from .value import Value, _verilog_pow, merge_xz, signed_literal_width

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

# Stands in for a short-circuited `&&`/`||` right operand (never evaluated).
_SHORT_CIRCUIT_RHS = Value(0, width=1)


class EvalContext:  # cm:1f4c6a
    """Interface for reading signal values during expression evaluation.

    Subclass or duck-type with:
        read_signal(name: str) -> Value
        read_signal_node(node) -> Value
    """

    __slots__ = (
        "_dirty",
        "_expr_signed_cache",
        "_functions",
        "_memories",
        "_memory_bases",
        "_memory_names",
        "_originals",
        "_signal_bases",
        "_signal_signed",
        "_signals",
        "_struct_type_map",
        "_struct_types",
        "time",
    )

    def __init__(self, signals: dict[str, Value] | None = None) -> None:
        self._signals = signals or {}
        # When not None, collects names of signals written during execution.
        # The scheduler sets this before running processes and reads it after.
        self._dirty: set[str] | None = None
        # Enabled after elaboration, when declaration signedness is complete.
        # Function calls use a separate EvalContext, so local names cannot
        # reuse module-scope answers.
        self._expr_signed_cache: dict[Expression, bool] | None = None
        # Snapshot of signal values at region start (before first write).
        # Used to compute the TRUE dirty set after all processes finish.
        self._originals: dict[str, Value | None] | None = None
        # Current simulation time (set by scheduler/executor for $time etc.)
        self.time: int = 0
        # Signedness: signal_name -> True if declared signed (e.g. reg signed)
        # Populated during elaboration.  Consulted by _expr_signed().
        self._signal_signed: dict[str, bool] = {}
        # Struct type registry: signal_name -> StructLayout
        # Populated during elaboration for struct-typed variables.
        self._struct_types: dict[str, object] = {}
        # Typedef registry: struct type name -> StructLayout
        self._struct_type_map: dict[str, object] = {}
        # Memory arrays: name -> (list[Value], elem_width)
        # For `reg [7:0] mem [0:255]`, stores 256 Value elements.
        self._memories: dict[str, tuple[list[Value], int]] = {}
        self._memory_names: set[str] = set()
        # Non-zero packed base offsets on memory elements: memory_name -> lsb_offset
        self._memory_bases: dict[str, int] = {}
        # Non-zero base offsets: signal_name -> lsb_offset
        # For signals declared with non-zero LSB (e.g. logic [31:1] foo),
        # stores the LSB so bit/range selects can adjust indices.
        self._signal_bases: dict[str, int] = {}
        # User-defined function registry: function_name -> FunctionDecl.
        # Populated during elaboration (mirrors the executor's own
        # `_function_map`, populated alongside it in `scheduler.py`) so
        # `_expr_self_width` can look up a user-defined function CALL's
        # own real return width instead of a hardcoded fallback -- see
        # that function's FunctionCall case for the concrete Icarus-
        # confirmed repro this fixes.
        self._functions: dict[str, object] = {}

    def read_signal(self, name: str) -> Value:
        """Read a signal by name.  Returns x(1) if unknown.

        Supports memory array element access via ``"MEM[idx]"`` syntax.
        """
        v = self._signals.get(name)
        if v is not None:
            return v
        # Try memory array element: "MEM[idx]"
        if "[" in name:
            bracket = name.index("[")
            mem_name = name[:bracket]
            mem = self._memories.get(mem_name)
            if mem is not None and name.endswith("]"):
                data, _ew = mem
                idx = int(name[bracket + 1 : -1])
                if 0 <= idx < len(data):
                    return data[idx]
        else:
            # Whole-array access (no index at all): a 2-D packed array
            # (`logic [3:0][17:0] foo`) read as a single flat vector, the
            # way `assign wide_wire = foo;` or a testbench's own
            # `sim.signal("foo").value` would. See `_read_whole_memory`.
            whole = _read_whole_memory(self, name)
            if whole is not None:
                return whole
        struct_val = _resolve_struct_field_value(name, self)
        if struct_val is not None:
            return struct_val
        return Value.x(1)

    def write_signal(self, name: str, value: Value) -> None:
        """Write a signal by name (for blocking assigns)."""
        if "[" in name and name.endswith("]"):
            bracket = name.index("[")
            mem_name = name[:bracket]
            mem = self._memories.get(mem_name)
            if mem is not None:
                data, elem_width = mem
                idx = int(name[bracket + 1 : -1])
                if 0 <= idx < len(data):
                    data[idx] = value.resize(elem_width) if value.width != elem_width else value
                    originals = self._originals
                    if originals is not None and mem_name not in originals:
                        originals[mem_name] = Value(0)
                    return
        elif name in self._memories and name not in self._signals:
            # Whole-array write (no index): split the flat value back into
            # per-element slices -- the mirror of the whole-array read
            # above. See `_write_whole_memory`. (A signal of the name -- a
            # task port shadowing the memory, ivtest task_omemw2 -- wins, as
            # in `read_signal`.)
            if _write_whole_memory(self, name, value):
                originals = self._originals
                if originals is not None and name not in originals:
                    originals[name] = Value(0)
                return
        old = self._signals.get(name)
        self._signals[name] = value
        # Record the original value (before ANY write in this region)
        # so the scheduler can compute the true dirty set by comparing
        # final values against these originals.  This correctly handles
        # combinational blocks that write A=0 then A=1 — the net effect
        # is compared against the pre-region value, not intermediate ones.
        originals = self._originals
        if originals is not None and name not in originals:
            originals[name] = old


def _read_whole_memory(ctx: EvalContext, name: str) -> Value | None:
    """Assemble a memory array's elements into one flat `Value`.

    A 2-D packed array (`logic [3:0][17:0] foo`, or any net/var/port
    declared with a `dimensions` array) is represented internally as a
    memory (a Python list of per-element `Value`s, index 0..depth-1
    matching the Verilog index directly) so that `foo[i]` indexing works.
    But it's also a single, ordinary `depth*elem_width`-bit vector from
    the outside -- `assign wide = foo;` or a testbench reading `foo` as a
    whole must see it that way. Per standard packed-array bit layout, the
    highest Verilog index (`depth-1`) is the flat vector's MSB-most
    slice and index 0 is its LSB-most slice.

    Returns None if *name* isn't a memory at all (not this function's
    concern -- the caller falls through to its other lookups).
    """
    mem = ctx._memories.get(name)
    if mem is None:
        return None
    data, _elem_width = mem
    if not data:
        return Value.x(0)
    result = data[-1]
    for k in range(len(data) - 2, -1, -1):
        result = result.concat(data[k])
    return result


def _write_whole_memory(ctx: EvalContext, name: str, value: Value) -> bool:
    """Split a flat `Value` back into a memory's per-element slices.

    The exact inverse of `_read_whole_memory`: index `depth-1` receives
    the incoming value's MSB-most `elem_width`-bit slice, index 0 the
    LSB-most. Returns False if *name* isn't a memory.
    """
    mem = ctx._memories.get(name)
    if mem is None:
        return False
    data, elem_width = mem
    depth = len(data)
    if depth == 0:
        return True
    full_width = depth * elem_width
    if value.width != full_width:
        value = value.resize(full_width)
    for k in range(depth):
        lsb = k * elem_width
        msb = lsb + elem_width - 1
        data[k] = value[msb:lsb]
    return True


def _resolve_memory_index(index_spec: int | str, ctx: EvalContext) -> int | None:
    """Resolve a memory index from a literal or simple signal name."""
    if isinstance(index_spec, int):
        return index_spec
    try:
        return int(index_spec, 0)
    except ValueError:
        pass
    idx_val = ctx.read_signal(index_spec)
    if idx_val.is_defined:
        return int(idx_val)
    return None


def _identifier_name(expr: Identifier) -> str:
    """Return the fully qualified identifier name."""
    if expr.hierarchy:
        return ".".join(expr.hierarchy) + "." + expr.name
    return expr.name


def _index_int(evaluator: ExpressionEvaluator, value: Value, expr: Expression, ctx: EvalContext) -> int:
    """A defined select index/bound as an int, negative when its expression
    is signed: `m[5:-2]` of `reg [61:-2] m` used to read `-2` as 4294967294,
    so the select was garbage. The sign is taken at the expression's full
    self-determined width (an unsized `3` can evaluate at 2 bits, `11`, which
    is not -1)."""
    if not _expr_signed(expr, ctx):
        return int(value)
    width = _expr_self_width(expr, ctx)
    if value.width < width:
        value = evaluator.eval(expr, ctx, width, True)
    return value.as_signed()


def _select_base(target: Expression, ctx: EvalContext) -> int:
    """Return the packed-range LSB base for scalar or memory-element selects."""
    if type(target) is Identifier:
        return ctx._signal_bases.get(_identifier_name(target), 0)
    if type(target) is BitSelect and type(target.target) is Identifier:
        tname = _identifier_name(target.target)
        if tname in ctx._memory_names:
            return ctx._memory_bases.get(tname, 0)
    return 0


def _resolve_struct_field_value(name: str, ctx: EvalContext) -> Value | None:
    """Resolve nested struct field access from a signal or memory-backed base."""
    from .elaborate import resolve_struct_storage_access  # noqa: PLC0415

    access = resolve_struct_storage_access(name, ctx._struct_types, ctx._signals, ctx._memory_names)
    if access is None:
        return None
    storage_name, storage_index_spec, offset, width = access
    if storage_index_spec is None:
        base_val = ctx._signals.get(storage_name)
    else:
        mem = ctx._memories.get(storage_name)
        if mem is None:
            return None
        mem_data, _elem_width = mem
        storage_index = _resolve_memory_index(storage_index_spec, ctx)
        if storage_index is None:
            return None
        if storage_index < 0 or storage_index >= len(mem_data):
            return None
        base_val = mem_data[storage_index]
    if base_val is None:
        return None
    return base_val[offset + width - 1 : offset]


def _resolve_struct_write_target(name: str, ctx: EvalContext) -> tuple[str, int | None, int, int, Value] | None:
    """Resolve nested struct field writes against a signal or memory-backed base."""
    from .elaborate import resolve_struct_storage_access  # noqa: PLC0415

    access = resolve_struct_storage_access(name, ctx._struct_types, ctx._signals, ctx._memory_names)
    if access is None:
        return None
    storage_name, storage_index_spec, offset, width = access
    if storage_index_spec is None:
        base_val = ctx._signals.get(storage_name)
        storage_index = None
    else:
        mem = ctx._memories.get(storage_name)
        if mem is None:
            return None
        mem_data, _elem_width = mem
        storage_index = _resolve_memory_index(storage_index_spec, ctx)
        if storage_index is None:
            return None
        if storage_index < 0 or storage_index >= len(mem_data):
            return None
        base_val = mem_data[storage_index]
    if base_val is not None:
        return storage_name, storage_index, offset + width - 1, offset, base_val
    return None


def _struct_layout_for_type(type_name: str | None, ctx: EvalContext):
    """Resolve a struct typedef name to its layout."""
    if not type_name:
        return None
    bare = type_name.rsplit("::", 1)[-1] if "::" in type_name else type_name
    return ctx._struct_type_map.get(bare)


def _concat_values(parts: list[Value]) -> Value:
    """Concatenate MSB-first values into a single packed Value."""
    if not parts:
        return Value(0, width=0)
    result = parts[0]
    for part in parts[1:]:
        result = result.concat(part)
    return result


class ExpressionEvaluator:  # cm:7e8b5d
    """Walk an Expression tree and compute a Value.

    Uses flat if/elif with ``type(expr) is X`` for exact-type dispatch.
    ``type()`` is a single C-level pointer deref; ``is`` is a pointer
    compare — together they avoid the MRO walk that ``isinstance()``
    performs.  The hot-path types (Identifier, Literal, BinaryOp) are
    tested first.
    """

    __slots__ = ("_call_depth", "_executor", "_literal_cache", "_range_literal_bounds")

    def __init__(self) -> None:
        # Cache: Literal object id -> Value.  Literals are constants; their
        # Value never changes, so we can compute it once and reuse it.
        self._literal_cache: dict[int, Value] = {}
        # Literal part-select bounds are independent of signals and context.
        self._range_literal_bounds: dict[RangeSelect, tuple[int, int]] = {}
        # Back-reference to StatementExecutor for user-defined function calls.
        # Set by StatementExecutor.__init__.
        self._executor: object | None = None
        self._call_depth: dict[str, int] = {}  # function -> its live activations (MAX_CALL_DEPTH)

    def eval(  # noqa: PLR0911, PLR0912, PLR0915
        self, expr: Expression, ctx: EvalContext, width: int = 0, signed_override: bool | None = None
    ) -> Value:
        """Evaluate an expression tree and return its Value.

        *width* is the context-determined bit-width (e.g. from an
        assignment target).  When non-zero it widens operands of
        context-determined operators (arithmetic, bitwise, shift-left-
        operand) before evaluation — matching IEEE 1364-2005 §5.4.1.

        *signed_override*, when not None, replaces `_expr_signed()` for
        every extension decision made while evaluating *expr* (and
        propagates unchanged through nested context-determined operators).
        This models the conditional (ternary) operator's IEEE 1364-2005
        §5.5.1 rule: both of ITS branches are extended using ONE combined
        signedness (signed only if BOTH branches are signed) — not each
        branch's own individual signedness — and this combined signedness
        governs every extension nested within either branch, not just the
        branch's own immediate value. A ternary establishes a *fresh*
        override for its own branches (see the TernaryOp case below),
        discarding whatever override may have been active from further out.
        """
        etype = type(expr)

        # -- Hot path: Identifier (most frequent) ------------------
        if etype is Identifier:
            # Inlined read_signal: skip method-call overhead.
            name = expr.name
            # Hierarchical identifier: reconstruct full dotted name
            if expr.hierarchy:
                name = ".".join(expr.hierarchy) + "." + name
            v = ctx._signals.get(name)
            if v is not None:
                if width and v.width < width:
                    eff_signed = signed_override if signed_override is not None else _expr_signed(expr, ctx)
                    if eff_signed:
                        return v.sign_extend(width)
                    return v.resize(width)
                return v
            # Whole-array reference (2-D packed array read as a single
            # flat vector, e.g. `assign wide = foo;`) -- see
            # `_read_whole_memory`. Falls through to the struct-field/X
            # fallback below when `name` isn't a memory at all.
            whole = _read_whole_memory(ctx, name)
            if whole is not None:
                if width and whole.width < width:
                    eff_signed = signed_override if signed_override is not None else _expr_signed(expr, ctx)
                    return whole.sign_extend(width) if eff_signed else whole.resize(width)
                return whole
            # Check for struct field access: "base.field"
            struct_val = _resolve_struct_field_value(name, ctx)
            if struct_val is not None:
                return struct_val
            return Value.x(1)

        # -- Hot path: Literal (cached) ----------------------------
        if etype is Literal:
            lit_id = id(expr)
            v = self._literal_cache.get(lit_id)
            if v is None:
                v = self._eval_literal(expr)
                self._literal_cache[lit_id] = v
            # A declared-signed literal (e.g. `4'sb1000` = -8) whose own
            # top bit is 1 needs sign-extension when nested inside a wider
            # context (a $signed()-wrapped/ternary-forced-signed operand)
            # -- same gap as BitSelect/RangeSelect/PartSelect above, and
            # the identical bug already fixed in the compiled engine's
            # wide emitter (`_wide_emitter.py`'s Literal case). The cache
            # only ever stores the self-determined value, never the
            # extended one, so different call sites requesting different
            # widths for the same literal AST node stay correct.
            if width and v.width < width:
                if Value.is_unsized_xz_literal(expr.original_text):
                    return v.xz_fill_to(width)
                eff_signed = signed_override if signed_override is not None else expr.signed
                return v.sign_extend(width) if eff_signed else v.resize(width)
            return v

        # -- Hot path: BinaryOp ------------------------------------
        if etype is BinaryOp:
            op = expr.op
            # `&&`/`||` produce a 1-bit result and their operands are each
            # independently self-determined -- truthiness doesn't need a
            # shared width between the two sides (unlike comparisons
            # below), so no extension/propagation is needed here.
            if op in ("&&", "||"):
                left = self.eval(expr.left, ctx)
                # Short-circuit (IEEE 1800 11.4.7): the right operand isn't
                # evaluated (no function side effects) once the left one
                # decides the result -- a known-0 left for `&&`, a left with
                # a known 1 for `||`.
                if (left.val & ~left.mask if op == "||" else left.val | left.mask) & ((1 << left.width) - 1):
                    right = self.eval(expr.right, ctx) if op == "&&" else _SHORT_CIRCUIT_RHS
                else:
                    right = _SHORT_CIRCUIT_RHS if op == "&&" else self.eval(expr.right, ctx)
            # Comparison/equality ops produce a 1-bit RESULT (self-
            # determined outward), but their TWO OPERANDS are mutually
            # context-determined between each other (IEEE 1364-2005 §5.5.2:
            # "The relational and equality operators have operands that
            # are neither fully self-determined nor fully context-
            # determined. The operands shall affect each other as if they
            # were context-determined operands with a result type and
            # size ... determined from them" -- i.e. via §5.5.1's normal
            # combining rule, "if any operand is unsigned, the result is
            # unsigned" -- NOT each operand's own individual signedness).
            # This is exactly `/ %`'s "combined signedness governs BOTH
            # operands uniformly" model, not `+ - *`'s "each operand uses
            # its own signedness" model: `both_signed` is computed once
            # and forced as `signed_override` into BOTH recursive `eval()`
            # calls, propagating into whatever nested operator either
            # operand is (so e.g. a nested unary `-` sees the comparison's
            # OWN combined decision, not its operand's individual type,
            # exactly like a ternary's combined signedness overrides its
            # branches) -- and each operand is evaluated directly AT the
            # shared target width (not its own self-width, resized
            # afterward) so that width propagates all the way down for
            # the SAME "unary `-` must negate at its final width, not
            # self-width-then-extend" reason established for the
            # arithmetic operand-extension redesign above. Confirmed
            # wrong (individual-signedness version) against Icarus for
            # `(a5[5:2] < a0)` (a5[5:2] an unsigned part-select, a0 a
            # signed 1-bit register): sign-extending `a0` by its OWN
            # signedness gave a different comparison outcome than zero-
            # extending it per the comparison's COMBINED (unsigned, since
            # not both signed) decision.
            elif op in ("==", "!=", "===", "!==", "<", "<=", ">", ">="):
                target = max(_expr_self_width(expr.left, ctx), _expr_self_width(expr.right, ctx))
                both_signed = _expr_signed(expr.left, ctx) and _expr_signed(expr.right, ctx)
                left = self.eval(expr.left, ctx, target, both_signed)
                right = self.eval(expr.right, ctx, target, both_signed)
                # `_expr_self_width` is a STATIC, AST-shape-based estimate
                # (e.g. it falls back to a bare `1` for a RangeSelect whose
                # msb/lsb aren't literal constants -- common for a
                # parameter-expression bit range like
                # `[MSB:GRANULARITY+LSB]` in generated/parameterized RTL)
                # -- it can UNDER-estimate an operand's true width relative
                # to what that operand's own `eval()` call actually
                # computes (which derives the real width dynamically from
                # the msb/lsb VALUES, always correct). Only ever WIDEN here
                # (mirrors the `if result.width < width` guard used by
                # every other "extend to width" tail in this file) --
                # never narrow a genuinely-wider-than-`target` operand back
                # down: `.resize()`/`.sign_extend()` to a width smaller
                # than the operand's own already-correct width would
                # actively mask away real bits, not just "relabel" it,
                # corrupting the comparison. Confirmed wrong (cross-
                # engine, against Icarus) for the ibex PMP TOR address
                # comparator (`pmp_req_addr_i[c][PMP_ADDR_MSB:
                # PMPGranularity+PMP_ADDR_LSB] > ...`), whose non-literal
                # LSB expression made `_expr_self_width` underestimate the
                # slice at 1 bit and then truncate the real ~30-bit
                # extracted value down to 1 bit before comparing.
                if left.width < target:
                    left = left.sign_extend(target) if both_signed else left.resize(target)
                if right.width < target:
                    right = right.sign_extend(target) if both_signed else right.resize(target)
            # Shift operators: only LEFT operand is context-determined.
            # `target` must be computed and passed into the recursive
            # `eval()` call BEFORE it runs, not after: if `expr.left` is
            # itself a context-determined operator (`+ - * / % & | ^` etc),
            # calling it with the raw (possibly too-small) outer `width`
            # makes IT truncate its own full-precision result down to
            # `width` before returning -- losing real high bits (carry/
            # borrow/product bits, or misplacing an X value's zero-fill)
            # that the shift needed to see. Passing `target` up front (the
            # same "only ever widen, defend against `_expr_self_width`
            # underestimating" pattern already used by the comparison and
            # bitwise branches above) avoids that premature truncation.
            # Confirmed wrong (cross-engine, vm/compiled agree and are
            # correct; reference was the outlier) for e.g. `(a - b) >> N`
            # with `a`/`b` 129-bit: the subtraction's borrow-out was lost
            # before the shift ever ran.
            elif op in ("<<", ">>", "<<<", ">>>"):
                target = max(width, _expr_self_width(expr.left, ctx)) if width else _expr_self_width(expr.left, ctx)
                eff_signed = signed_override if signed_override is not None else _expr_signed(expr.left, ctx)
                left = self.eval(expr.left, ctx, target, eff_signed)
                if left.width < target:
                    left = left.sign_extend(target) if eff_signed else left.resize(target)
                right = self.eval(expr.right, ctx)  # self-determined
            # Power operator: grouped with the SHIFT row in IEEE 1364-2005
            # Table 5-22 (`>> << ** >>> <<<` -> `L(i)`), not the generic
            # `max(L(i),L(j))` arithmetic row `+ - * / %` etc. share --
            # confirmed directly against the primary spec text ("In all
            # cases, the second operand of the power operator shall be
            # treated as self-determined"). The BASE (left operand) is
            # context-determined exactly like a shift's left operand; the
            # EXPONENT (right operand) is always self-determined at its
            # own natural width, never the outer context, and (unlike a
            # shift amount, which only needs its raw magnitude) evaluated
            # at `_expr_self_width` rather than bare width=0 so a nested
            # context-determined operator within it still resizes
            # correctly before `**` runs (the same leaf-width bug already
            # fixed for every other self-determined position this
            # session). Confirmed against Icarus.
            elif op == "**":
                target = max(width, _expr_self_width(expr.left, ctx)) if width else _expr_self_width(expr.left, ctx)
                eff_signed = signed_override if signed_override is not None else _expr_signed(expr.left, ctx)
                left = self.eval(expr.left, ctx, target, eff_signed)
                if left.width < target:
                    left = left.sign_extend(target) if eff_signed else left.resize(target)
                right = self.eval(expr.right, ctx, _expr_self_width(expr.right, ctx))
            # Bitwise ops: combine at the OPERATOR's own natural width
            # (max of the two operands' self-determined widths) first, each
            # operand extended using its OWN individual signedness only far
            # enough to align with the other -- NOT extended straight to
            # some wider outer `width` using its own signedness, which
            # would let one signed operand's sign-extension (e.g. of an X
            # value) smear across the whole outer width even when the
            # OPERATOR's own combined signedness (both operands signed) --
            # which is what should govern the outer extension -- is
            # unsigned. The result is then extended separately to `width`
            # using the whole BinaryOp's own combined signedness. Confirmed
            # against a from-scratch IEEE 1364-2005 SS5.5.2 derivation (see
            # notes/developer/known_issues.md); mirrors the identical fix already
            # applied to the compiled engine's wide emitter.
            elif op in ("&", "|", "^", "~^", "^~"):
                # Evaluate each operand AT op_width (not the outer `width`):
                # a nested context-determined operator (e.g. a shift) needs
                # to see this operator's own op_width as ITS context in
                # order to extend correctly BEFORE running (a shift's own
                # "extend left operand" step is gated on a nonzero width
                # being passed in -- self-determined (width=0) evaluation
                # would skip it entirely, e.g. `lo | (hi << 32)` would
                # shift `hi` out completely since 32 >= hi's own un-extended
                # width). op_width itself must still come from each
                # operand's OWN self-determined width (not the outer
                # `width`), per the docstring above.
                #
                # Each operand's OWN extension (both the recursive `eval()`
                # call and the subsequent "widen to op_width" step) must
                # NEVER consult the INCOMING `signed_override` -- a bitwise
                # op's own combined signedness is entirely SELF-CONTAINED
                # (determined solely by its own two operands' individual
                # types), unlike `>>`'s left operand or a ternary branch,
                # which genuinely need an outer decision to reach in. An
                # incoming override here is meant for a DIFFERENT purpose
                # -- e.g. `%`'s divisor-widening forcing `signed_override=
                # False` because the DIVIDEND happens to be unsigned -- and
                # must only govern how THIS bitwise op's already-computed
                # RESULT gets read/extended by that outer context (the
                # `if width and result.width != width` step below), not
                # leak into a NESTED, unrelated sub-expression's (e.g. a
                # `-` operand's) own independent signed/unsigned
                # computation. Confirmed against Icarus for `(|a3[45]) %
                # (($signed(a4[23]) - a0) | 1)`: the dividend's unsigned
                # reduction forces `%`'s combined decision unsigned,
                # correctly governing how the FINAL divisor value gets
                # read, but forcing that same `False` into the `-` node
                # (both of whose own operands are genuinely, individually
                # signed) wrongly zero-extended `a0` instead of sign-
                # extending it, corrupting the divisor's own computed
                # value from 1 to a huge wraparound magnitude.
                # `width` (the OUTER destination context, when known) is
                # folded in as a FLOOR on op_width, not a replacement for
                # the max-of-operands computation above it -- needed for a
                # `~`/unary-`-` operand specifically: those must extend
                # their OWN operand to the width they're evaluated AT
                # before complementing/negating (zero-extending a narrow
                # `~` RESULT afterward is wrong -- see the UnaryOp branch's
                # own extensive comment on this). When such an operand's
                # own self-width already happens to equal the OTHER
                # operand's self-width (so op_width alone doesn't widen it
                # at all), it would otherwise complement/negate at that
                # narrow width and only get zero-extended afterward at the
                # tail below -- computing the wrong padding bits. Widening
                # op_width to the outer context up front instead lets `~`
                # (or `-`) see and extend to the TRUE final width itself,
                # before it runs. Confirmed against Icarus for `o5 |
                # ~i3[6:3]` (o5 unsigned 3 bits, `i3[6:3]` an unsigned
                # 4-bit part-select, destination 8 bits): Icarus gives
                # `11111111` (i3[6:3] zero-extended to 8 bits, THEN
                # complemented); the old op_width=4 computed `~i3[6:3]`
                # at 4 bits first (`1111`), then zero-extended the already-
                # complemented result to `00001111`.
                #
                # CORRECTION (August 2026): folding `width` into `op_width`
                # UNCONDITIONALLY (for both operands, not just one that
                # actually needs it) went too far -- it also widens the
                # RECURSIVE `eval()` call for a plain operand (a signal, or
                # a NESTED bitwise op) that has no such need, letting THAT
                # operand's own individual signedness sign-extend it
                # straight to the outer destination width, bypassing the
                # OUTER operator's own combined signedness (the `eff_signed`
                # tail below), which is supposed to govern that final
                # extension instead. A nested bitwise op does NOT need this
                # widening -- its own recursive structure already extends
                # its RESULT to whatever width it's asked for using ITS OWN
                # combined signedness (this exact tail step, one level
                # down), so passing it a wider `width` only pollutes ITS
                # operands' evaluation too, cascading the bug arbitrarily
                # deep. Confirmed against Icarus for `(i5 ^ r8bit) & i4`
                # (`i5`/`i4` signed, `r8bit` an unsigned bit-select,
                # destination unsigned 106 bits): the combined expression
                # is unsigned overall (not both `i5^r8bit` and `i4` are
                # signed), so it must zero-extend, but folding the outer
                # 106-bit width into the INNER `i5^r8bit` XOR's own
                # `op_width` let `i5`'s own (individually signed) extension
                # sign-fill the whole result before the outer `&`'s
                # (correctly unsigned) combined decision ever got a chance
                # to matter. Only widen a specific operand's own evaluation
                # width when that operand is itself `~`/unary `-` (the only
                # shapes that don't commute with extension, per the 2166
                # fix's own reasoning above) -- every other operand shape
                # only needs this operator's OWN natural (un-widened)
                # combined width.
                # CORRECTION 2 (August 2026): the operand-alignment step
                # (extending the narrower operand up to `op_width` before
                # combining) also used to consult each operand's OWN
                # individual signedness -- but IEEE 1364-2005 SS5.5.2's
                # combining rule ("if any operand is unsigned, the result
                # is unsigned") means BOTH operands must align to the
                # OPERATOR's own COMBINED signedness here, not their own
                # individual types, exactly like the already-established
                # comparison-operator fix above (`both_signed`, forced as
                # `signed_override` into both operands' own recursive
                # evaluation too). Confirmed against Icarus for
                # `a_signed & b_unsigned` (`a_signed` narrower and
                # individually signed, `b_unsigned` wider and unsigned,
                # making the AND's own combined type unsigned): with
                # `a_signed = 8'h80` (MSB set), Icarus zero-extends it to
                # `16'h0080` before ANDing, not sign-extends to `16'hFF80`
                # -- `a_signed`'s own individual signedness never gets a
                # say once the operator's combined type is unsigned.
                # IEEE 1364-2005 5.4.1/5.5.2, as Icarus does it: a bitwise
                # operator is context-determined -- both operands are
                # evaluated AT max(context, their widths), with the
                # signedness propagated down from the context (the incoming
                # `signed_override`; otherwise this operator's own: signed
                # only if both operands are). The "natural width first,
                # extend afterward" design described above computed nested
                # operators too narrow (`(a8 + b8) ^ x16` lost the carry,
                # `(u8 << 60) | y` the shifted bits) and let a signed
                # operand sign-extend inside an unsigned expression
                # (`(sa ^ sb) & u16`: Icarus zero-extends sa).
                natural_op_width = max(_expr_self_width(expr.left, ctx), _expr_self_width(expr.right, ctx))
                op_width = max(natural_op_width, width or 0)
                both_signed = _expr_signed(expr.left, ctx) and _expr_signed(expr.right, ctx)
                eff_signed = signed_override if signed_override is not None else both_signed
                left = self.eval(expr.left, ctx, op_width, eff_signed)
                right = self.eval(expr.right, ctx, op_width, eff_signed)
                if left.width != op_width:
                    left = left.sign_extend(op_width) if eff_signed else left.resize(op_width)
                if right.width != op_width:
                    right = right.sign_extend(op_width) if eff_signed else right.resize(op_width)
                result = _eval_binary_op(op, left, right)
                if width and result.width != width:
                    result = result.sign_extend(width) if eff_signed else result.resize(width)
                return result
            else:
                # Context-determined arithmetic (+,-,*,/,%): each operand
                # is computed FIRST at its OWN self-determined width
                # (respecting whatever internal signedness/cast decisions
                # it has for THAT computation, without letting the outer
                # `width` reach down into it), then SEPARATELY extended to
                # a common target width using the OPERATOR's own COMBINED
                # signedness (IEEE 1364-2005 SS5.5.2: "any context-
                # determined operand shall be the SAME TYPE AND SIZE as
                # the RESULT of the operator") -- NOT the operand's own
                # individual signedness, which would let e.g. a
                # $signed(...)-cast operand's sign-extension leak into the
                # sum even when the OPERATOR's combined signedness
                # (governed by the OTHER, unsigned operand) says the whole
                # expression should be unsigned.
                #
                # Extending to the COMMON target width BEFORE combining
                # (rather than combining at a narrower natural width and
                # extending the RESULT afterward, which works fine for
                # bitwise ops -- see above) matters specifically for
                # +/-/*//: they have a carry/borrow chain that can't be
                # computed with partial unknowns, so `Value.__add__` etc.
                # already implement "any x bit ANYWHERE in either operand
                # makes the ENTIRE result x" -- that rule must see the
                # FULL target width's worth of operand bits to correctly
                # taint the whole result; combining narrower and widening
                # the (by-then-already-resolved) result afterward would
                # incorrectly leave the destination's extended bits
                # looking definite even when a genuine x exists elsewhere
                # in a wider-context operand.
                #
                # Confirmed against Icarus for `($signed($unsigned({a1,
                # a0, a1[5]})) + (~|((-a4) ^ a1)))`: with `a0` defined,
                # the unsigned reduction operand forces the whole
                # addition's combined signedness unsigned, so the sum
                # zero-extends into the 96-bit destination regardless of
                # the cast's own sign-extend decision; with `a0` x, the
                # ENTIRE 96-bit result must be x, not just the cast
                # operand's own narrow 10-bit self-width.
                # Each operand is evaluated directly AT the full target
                # width (not its own self-width, then resized after) so
                # that a nested context-determined operator (unary `-`, a
                # further `+`/`-`, a `$signed`/`$unsigned` cast) sees that
                # target width propagate all the way down through the
                # recursive `eval()` call and can apply its OWN
                # sign/zero-extension decision (e.g. negating an unsigned
                # operand AFTER zero-extending it to the target width, not
                # before) rather than being computed at a narrower
                # self-width and passively resized afterward -- those two
                # are only equivalent for width-commuting operators, and
                # unary `-` is not one of them. Confirmed wrong against
                # Icarus for `(-a5) - {(~&(~|a7)), a2, a6[63]}` (a5
                # unsigned, 65 bits): computing `-a5` at self-width 65 then
                # zero-extending the negation result to 96 gives a
                # different (wrong) 96-bit value than zero-extending `a5`
                # to 96 bits and negating at that width, because two's-
                # complement negation does not commute with zero-extension.
                #
                # `signed_override` is intentionally NOT forwarded to the
                # per-operand `eval()` calls: it describes how the WHOLE
                # binary expression's *result* should be interpreted by an
                # even-further-out cast (handled by the shared tail below),
                # not how each individual operand's own extension should be
                # decided -- each operand always uses its own natural
                # signedness for that (IEEE 1364-2005 §5.5.2), exactly like
                # `$signed`/`$unsigned` already override only themselves.
                target = max(width, _expr_self_width(expr.left, ctx), _expr_self_width(expr.right, ctx))
                # `+ - * / %` ALL need the OPERATOR's combined signedness
                # (signed only if BOTH operands are signed, IEEE 1364-2005
                # §5.5.1) to govern EVERY operand's own extension here --
                # not each operand's own individual declared type. This
                # file used to special-case `/`/`%` alone for this,
                # reasoning that `+`/`-`/`*` are "residue-safe" (their
                # modular arithmetic gives the same answer regardless of
                # HOW each operand was individually extended, as long as
                # each operand's bit pattern is "correct" at the target
                # width) -- but that reasoning is simply wrong: sign- vs
                # zero-extending a signed operand produces a DIFFERENT
                # integer value (e.g. a 1-bit signed `1` means -1 sign-
                # extended but +1 zero-extended), and `(a - b) mod N`
                # genuinely differs depending on WHICH of those two
                # different values `a` is taken to be -- "residue-safe"
                # only holds once each operand's value is ALREADY fixed,
                # it says nothing about which extension choice fixes it
                # correctly in the first place. Per §5.5.1, when a signed
                # operand is paired with an unsigned one in `+`/`-`/`*`,
                # the WHOLE operation reads as unsigned, and the signed
                # operand's bit pattern must be read as its RAW unsigned
                # magnitude (zero-extended), not resurrected as negative
                # via its own declared type. Confirmed against Icarus for
                # `(sa - ub)` with `sa` a signed 1-bit register holding `1`
                # (i.e. -1) and `ub` an unsigned 2-bit `0`: Icarus gives
                # `1` (zero-extending `sa` to +1 first, per the pair's
                # combined-unsigned type), not `-1`/`3` (sign-extending
                # `sa` on its own, what individual-signedness extension
                # computed here before this fix) -- the same bug shape
                # already fixed for `/`/`%` above, comparisons, and
                # bitwise ops, just missed for the other three arithmetic
                # operators specifically because of this flawed argument.
                # `signed_override=both_signed` is forced into both
                # recursive `eval()` calls so this combined decision --
                # not each operand's own type -- governs every extension
                # nested within either operand too (mirrors how a
                # ternary's combined signedness overrides its branches); a
                # `$signed`/`$unsigned` cast reached within either operand
                # still wins over this override, exactly like every other
                # signed_override use in this function.
                both_signed = _expr_signed(expr.left, ctx) and _expr_signed(expr.right, ctx)
                # Signedness propagated down from the context when there is
                # one (IEEE 5.5.2; `(|r) + ((sa - sb) | 1)` is unsigned
                # throughout in Icarus), else this operator's own.
                if signed_override is not None:
                    both_signed = signed_override
                left = self.eval(expr.left, ctx, target, both_signed)
                right = self.eval(expr.right, ctx, target, both_signed)
                # Only ever WIDEN here, never narrow -- `target` is a
                # floor computed partly from `_expr_self_width`, a
                # STATIC AST-shape-based estimate that can UNDER-
                # estimate an operand's true width (e.g. a RangeSelect
                # whose msb/lsb aren't literal constants falls back to
                # a bare `1`); the operand's own `eval()` call above
                # already computed its real, correct width dynamically
                # and may legitimately be wider than this floor.
                # `.resize()`/`.sign_extend()` to a narrower width
                # would actively mask away real bits, not just
                # relabel it. Mirrors the identical fix in the
                # comparison branch above; see its docstring for the
                # concrete Icarus-confirmed repro (ibex PMP TOR
                # address comparator).
                if left.width < target:
                    left = left.sign_extend(target) if both_signed else left.resize(target)
                if right.width < target:
                    right = right.sign_extend(target) if both_signed else right.resize(target)
            # Detect signed comparison: both operands must be signed
            if op in ("<", "<=", ">", ">=") and _expr_signed(expr.left, ctx) and _expr_signed(expr.right, ctx):
                result = _eval_signed_cmp(op, left, right)
            # Signed division / modulus: interpret operands as 2's-complement
            elif op in ("/", "%") and (
                signed_override
                if signed_override is not None
                else _expr_signed(expr.left, ctx) and _expr_signed(expr.right, ctx)
            ):
                # (an unsigned context makes it unsigned: `we ? -$signed(c) / 8'sd2 : 8'd1`
                # is 126, not -1, as an unsigned branch makes the ternary unsigned; br919)
                result = _eval_signed_divmod(op, left, right)
            # Signed power: IEEE 1364-2005 §5.5.1 ("if all operands are
            # signed, the result will be signed") plus Table 5-6's
            # negative-base/negative-exponent special values only apply
            # under a genuinely signed interpretation -- `Value.__pow__`
            # (used by the `else` branch below) always treats both
            # operands as unsigned raw bit patterns, which is correct
            # for the unsigned case (an unsigned exponent can never be
            # negative, so Table 5-6's special cells never trigger) but
            # wrong once either operand's two's-complement bit pattern is
            # meant to be read as negative.
            elif op == "**" and _expr_signed(expr.left, ctx) and _expr_signed(expr.right, ctx):
                result = _eval_signed_pow(left, right)
            elif op == ">>>" and not (signed_override if signed_override is not None else _expr_signed(expr.left, ctx)):
                # `>>>` of an unsigned operand is a logical shift (IEEE
                # 1364-2005 5.1.12); it used to sign-fill on every engine.
                result = _eval_binary_op(">>", left, right)
            else:
                result = _eval_binary_op(op, left, right)
            # The RESULT must end up at exactly the caller's requested
            # `width` (mirroring the already-correct bitwise-op branch
            # above), not just whatever width `_eval_binary_op` happened
            # to produce -- two distinct gaps, both silently corrupting
            # `.concat()`'s bit-packing whenever this BinaryOp lands as a
            # ternary branch or concat member (no wider top-level
            # assignment step around to paper over it):
            #  - Comparisons/&&/|| are self-determined-always-1-bit (IEEE
            #    1364-2005 Table 5-22) -- their 1-bit result was simply
            #    never extended to a wider requested `width` at all.
            #    Confirmed wrong against Icarus for `{8'hAA, (cond ? (a ==
            #    b) : c)}` with `c` 64 bits.
            #  - Per Table 5-22, `+ - * / % &   ^ ^~ ~^` (this includes
            #    `*`, despite this codebase's `Value.__mul__` deliberately
            #    computing at the SUM of operand widths as an internal-
            #    precision detail, verified directly against the IEEE
            #    1364-2005 primary text) share the SAME self-determined
            #    `max(L(i),L(j))` rule already correctly implemented by
            #    the bitwise-op branch above -- but this branch's operand-
            #    resize step only widens each operand up to `max(width,
            #    that operand's own self-width)` and never narrows the
            #    RESULT back down afterward, so `Value.__mul__`'s wider-
            #    than-requested sum-width result leaked straight through
            #    uncorrected. Confirmed wrong against Icarus for `(-
            #    {$signed({2{a7}}), ((a3 ? a1[0] : a6[64]) * (a1[6] <
            #    a1[2:0]))})` -- both operands are 1-bit self-determined,
            #    so `_expr_self_width` (already correctly max-based for
            #    `*`, matching Icarus/Verilator) requests width=1 for the
            #    whole multiplication, but `Value.__mul__` returns a
            #    2-bit-wide result (1+1) that was never narrowed back to
            #    the 1 bit the concat member actually needed, corrupting
            #    every subsequent bit position in the concat.
            # Shifts (whose own self-determined width is `L(i)`, i.e. the
            # already-resized left operand's width, which itself can
            # exceed `width` the identical way) and signed comparison/
            # divmod above share this same tail and need the identical
            # correction. Always unsigned in its own right unless
            # signed_override or the whole expression's own combined
            # signedness (§5.5.1) says otherwise.
            if width and result.width != width:
                eff_signed = signed_override if signed_override is not None else _expr_signed(expr, ctx)
                return result.sign_extend(width) if eff_signed else result.resize(width)
            return result

        # -- UnaryOp -----------------------------------------------
        if etype is UnaryOp:
            # ~/+/- are context-determined (IEEE 1364-2005 Table 5-22):
            # resize the operand to the surrounding context width BEFORE
            # applying the operator (see the BinaryOp arithmetic branch
            # above for why this can narrow, not just widen, the operand).
            # `~` used to be treated as self-determined here (evaluate at
            # the operand's own width, then let zero-extension happen at
            # the assignment site) -- that's wrong for unsigned operands,
            # since zero-extension doesn't commute with bitwise complement
            # (only sign-extension does), confirmed against Icarus/Verilator
            # (see notes/developer/known_issues.md).
            if expr.op in ("~", "+", "-"):
                # `~` used to be special-cased here: compute at the
                # operand's own FIXED self-determined width first (when
                # the operand is itself a comparison/reduction/&&/||/!
                # result), THEN extend the RESULT -- on the theory that
                # zero-extending a fixed-width value and THEN
                # complementing flips the newly-added padding bits too
                # (wrong), unlike unary `-`, which was left on the normal
                # "extend operand to context width FIRST, then apply"
                # path below since two's-complement negation of an
                # already-extended value gives the correct modular
                # wraparound regardless. A systematic truth-table sweep
                # (six fixed-self-determined operators x both `~` and
                # unary `-` x three destination positions -- bare
                # assignment, signed-uncast destination, ternary branch;
                # see notes/developer/known_issues.md's seed 2182 entry) found this
                # backwards for `~`: Icarus extends the operand to
                # context width FIRST (using the operand's own
                # signedness -- always unsigned for these operators, IEEE
                # 1364-2005 Table 5-22), THEN applies `~` to the WHOLE
                # extended value, exactly like unary `-` already does --
                # there is no special case for either operator. Confirmed
                # against Icarus for `~(a && b)` in a 16-bit unsigned
                # context with `a=b=1`: Icarus gives `16'hFFFE` (the `1`
                # zero-extended to 16 bits, THEN complemented), not the
                # `16'h0000` the old special case computed (complement
                # the 1-bit `1` to get `1'b0`, THEN zero-extend to
                # `16'h0000`). `~` now simply falls through to the same
                # context-determined path as `+`/`-` below.
                # (The operand at `max(context, its own width)` from the start,
                # as the BinaryOp branches do: evaluated at a narrower context
                # first, a nested shift truncated its operand before shifting --
                # `-(a <<< 7)` into a 1-bit target read 0 where every other
                # engine and Icarus read x, fuzz seed 5057.)
                target = max(width, _expr_self_width(expr.operand, ctx)) if width else 0
                operand = self.eval(expr.operand, ctx, target, signed_override)
                if width and operand.width != target:
                    eff_signed = signed_override if signed_override is not None else _expr_signed(expr.operand, ctx)
                    operand = operand.sign_extend(target) if eff_signed else operand.resize(target)
            else:
                # `!` and the reduction ops (&, |, ^, ~&, ~|, ~^, ^~) are
                # themselves self-determined (always 1 bit), but their
                # OPERAND is still self-determined too (IEEE 1364-2005
                # §5.4.1) -- its OWN natural width is the context that
                # resizes any nested context-determined operator (~,
                # arithmetic, a ternary) within it. Evaluating with
                # width=0 here (as opposed to the operand's self-width)
                # leaves such a nested operator entirely unresized -- the
                # SAME bug already fixed for Concatenation/Replication
                # members above, just one operator type over. Confirmed
                # wrong against Icarus for
                # `!(~(a2[2] ? a6[49] : a6[38:9]))`, where `~`'s operand
                # (the ternary, self-width 30) must be evaluated at that
                # full 30-bit width before `~` runs, not at whichever
                # branch's own (possibly narrower, e.g. 1-bit) width the
                # ternary happens to return when given no context.
                operand = self.eval(expr.operand, ctx, _expr_self_width(expr.operand, ctx))
                result = _eval_unary_op(expr.op, operand)
                # The OPERATOR's own 1-bit RESULT must still be extended
                # to the caller's requested `width` when this UnaryOp is
                # itself embedded in a wider context (a ternary branch
                # whose other branch is wider, a concat member wrapped in
                # a further context-determined operator, etc.) -- this was
                # simply never done here, unlike every sibling
                # self-determined-fixed-width case (`~`/unary `-` on such
                # an operand above, BinaryOp bitwise-op results) which all
                # resize their RESULT after computing it at its own fixed
                # width. Always unsigned in its own right (IEEE
                # 1364-2005 §5.5.1), except when signed_override forces
                # sign-extension (e.g. `$signed(~&a)` embedded wider).
                # Confirmed wrong against Icarus for `(a1[2:1] ? a3 :
                # (~&{2{a4}}))` used as a concat member alongside a wider
                # sibling -- the reduction's 1-bit result was silently
                # merged into the concat's bit-packing as if it were only
                # 1 bit wide instead of the ternary's own 63-bit width,
                # corrupting every bit position from there on.
                if width and result.width < width:
                    eff_signed = signed_override if signed_override is not None else _expr_signed(expr, ctx)
                    return result.sign_extend(width) if eff_signed else result.resize(width)
                return result
            return _eval_unary_op(expr.op, operand)

        # -- TernaryOp ---------------------------------------------
        if etype is TernaryOp:
            # IEEE 1364-2005 §5.5.1: the conditional operator's own combined
            # signedness (signed only if BOTH branches are signed) governs
            # every extension needed while evaluating whichever branch is
            # selected -- not that branch's own individual signedness. This
            # establishes a *fresh* override for both branches, replacing
            # whatever override (if any) was active from further out.
            # Signedness propagated from the context wins (IEEE 5.5.2): in
            # `-(c ? s : t) | u33` the unsigned `|` makes the branches
            # zero-extend; they used to sign-extend by their own type.
            own_signed = signed_override if signed_override is not None else _expr_signed(expr, ctx)
            # The condition is reduced to a boolean the same way `!`/`&&`/
            # `||`/reduction-OR are (Value.reduce_or): a known-1 bit ANYWHERE
            # makes the condition definitely true regardless of unrelated x/z
            # bits elsewhere (e.g. a wide concat condition with one x bit and
            # other known-1 bits) -- only "definitely all-zero" is definitely
            # false, and only "no known 1, but some x/z" is truly ambiguous
            # (triggering the branch-merge below). Using raw `cond.is_defined`
            # here treated ANY x/z bit as ambiguous even when a known-1 bit
            # elsewhere already determined the outcome -- confirmed wrong
            # against Icarus for a multi-bit condition like `(|a6) ? {a6[14],
            # a2[12:6], a6} : a6[15]` where `a2[12:6]` is x but `a6`'s own
            # bits already make the concatenation condition definitely
            # nonzero.
            # The condition is self-determined (IEEE 1364-2005 Table
            # 5-22): its OWN natural width is the context that resizes any
            # nested context-determined operator (~, arithmetic, another
            # ternary) within it -- evaluating with width=0 here (as
            # opposed to the condition's self-width) leaves such a nested
            # operator entirely unresized, the SAME bug already fixed for
            # Concatenation/Replication members and the `!`/reduction-op
            # operand above, just one more leaf position. Confirmed wrong
            # against Icarus for `(($unsigned(a1[5]) ? (a4 ^ a4[1]) :
            # (~a0)) ? a0 : (^{2{a0}}))`, where `~a0`'s operand must be
            # zero-extended to the INNER ternary's own 64-bit self-width
            # (from its other branch `a4 ^ a4[1]`) before `~` runs, not
            # left at a0's own 1-bit width -- a 1-bit `~a0` (=0) makes the
            # inner ternary look falsy when the correctly-64-bit-wide
            # `~a0` (=0xFFFF...FFFE) is actually nonzero.
            cond = self.eval(expr.condition, ctx, _expr_self_width(expr.condition, ctx)).reduce_or()
            # The selected branch must be evaluated at (at least) the
            # ternary's OWN combined self-determined width -- max of both
            # branches' self-widths, per IEEE 1364-2005 Table 5-22's
            # `L(i) = L(j)` context-determined-among-each-other rule for
            # `?:` -- not whatever `width` this TernaryOp node itself
            # happened to be called with. Blindly forwarding a caller's
            # `width=0` (self-determined request, e.g. from `&&`/`||`,
            # which never propagate a shared width into their operands)
            # straight into `self.eval(branch, ctx, width, ...)` left a
            # nested context-determined operator WITHIN the selected
            # branch (e.g. `~a0`) unresized at its own narrow width (1
            # bit) instead of the ternary's true combined width (63 bits,
            # from its other branch) -- silently flipping the branch's
            # truthiness. Confirmed wrong against Icarus for
            # `(((-a4[17:9]) ? (~a0) : a3) && a4)`: `~a0` computed at
            # 1 bit (=0, falsy) instead of the ternary's own 63-bit width
            # (=0xFFF...FFE, truthy) made the whole `&&` wrongly false.
            own_width = max(width, _expr_self_width(expr.true_expr, ctx), _expr_self_width(expr.false_expr, ctx))
            if cond.is_defined:
                if cond.val:
                    return self.eval(expr.true_expr, ctx, own_width, own_signed)
                else:
                    return self.eval(expr.false_expr, ctx, own_width, own_signed)
            t = self.eval(expr.true_expr, ctx, own_width, own_signed)
            f = self.eval(expr.false_expr, ctx, own_width, own_signed)
            return _merge_xz(t, f)

        # -- Concatenation -----------------------------------------
        if etype is Concatenation:
            if not expr.parts:
                return Value(0, width=0)
            # Each member is self-determined (IEEE 1364-2005 §5.4.1): its
            # OWN natural width is the "context" that resizes any
            # context-determined operator (~, arithmetic, a nested ternary)
            # within it. Evaluating with width=0 (the eval() default) would
            # leave those nested operators entirely unresized -- confirmed
            # wrong against Icarus for e.g. `{a, (~(cond ? ~x : y))}` where
            # `~x` needs to be sign-extended to match `y`'s width *before*
            # the outer `~` runs (see notes/developer/known_issues.md).
            parts = [self.eval(p, ctx, _expr_self_width(p, ctx)) for p in expr.parts]
            result = parts[0]
            for p in parts[1:]:
                result = result.concat(p)
            # A concatenation is always unsigned in its OWN right (IEEE
            # 1364-2005 §5.5.1), so its own aggregate result normally
            # needs no further extension -- but when the WHOLE
            # concatenation is wrapped in `$signed(...)` (signed_override
            # True, forced by an outer FunctionCall/ternary/bitwise-op)
            # and requested at a wider `width`, that aggregate needs
            # sign-extension, not zero-extension. Individual MEMBERS never
            # see signed_override (concat members are always
            # self-determined, per the self-width-only eval() calls
            # above) -- this only concerns the concat's own aggregate
            # value. Mirrors the identical fix in the compiled engine's
            # wide emitter; confirmed wrong against Icarus for
            # `{2{(a0 ? $signed({a1, a2}) : a3)}}`.
            if width and result.width < width:
                return result.sign_extend(width) if signed_override else result.resize(width)
            return result

        # -- StreamingConcatenation (`{<<[N]{...}}`, IEEE 1800-2017
        # SS11.4.14.1) -----------------------------------------------
        # Only ever built for the `<<` operator -- `>>` desugars straight
        # to Concatenation at AST-build time (see
        # `_build_streaming_concatenation`). Build the plain concatenation
        # of parts exactly as above, then reverse it in `slice_size`-bit
        # chunks (default 1, i.e. full bit reversal).
        if etype is StreamingConcatenation:
            if not expr.parts:
                return Value(0, width=0)
            parts = [self.eval(p, ctx, _expr_self_width(p, ctx)) for p in expr.parts]
            full = parts[0]
            for p in parts[1:]:
                full = full.concat(p)
            slice_size = int(self.eval(expr.slice_size, ctx)) if expr.slice_size is not None else 1
            result = full.stream_reverse(slice_size)
            # Same signed_override reasoning as Concatenation's own
            # aggregate result above.
            if width and result.width < width:
                return result.sign_extend(width) if signed_override else result.resize(width)
            return result

        # -- BitSelect ---------------------------------------------
        if etype is BitSelect:
            # Memory element access: mem[addr]
            target_name = _identifier_name(expr.target) if type(expr.target) is Identifier else None
            if target_name is not None and target_name in ctx._memory_names:
                index = self.eval(expr.index, ctx)
                if index.is_defined:
                    mem_data, elem_w = ctx._memories[target_name]
                    idx = _index_int(self, index, expr.index, ctx)
                    result = mem_data[idx] if 0 <= idx < len(mem_data) else Value.x(elem_w)
                else:
                    _mem_data, elem_w = ctx._memories[target_name]
                    result = Value.x(elem_w)
                if width and result.width < width:
                    # The element's own signedness (a signed memory's word is
                    # signed; it was always zero-extended).
                    elem_signed = (
                        signed_override if signed_override is not None else ctx._signal_signed.get(target_name, False)
                    )
                    return result.sign_extend(width) if elem_signed else result.resize(width)
                return result
            else:
                target = self.eval(expr.target, ctx)
                index = self.eval(expr.index, ctx)
                if index.is_defined:
                    idx = _index_int(self, index, expr.index, ctx)
                    idx -= _select_base(expr.target, ctx)
                    result = target[idx]
                else:
                    result = Value.x(1)
            # A bit-select is always unsigned in its own right (IEEE
            # 1364-2005 §5.5.1) -- but when nested inside a
            # $signed()-wrapped context (signed_override True, forced by an
            # outer FunctionCall/ternary/bitwise-op), a wider requested
            # `width` needs sign-, not zero-, extension. Without this, a
            # bit-select nested one level deeper than an assignment's own
            # top-level RHS (e.g. a ternary branch) never gets extended at
            # all -- confirmed wrong against Icarus.
            if width and result.width < width:
                return result.sign_extend(width) if signed_override else result.resize(width)
            return result

        # -- RangeSelect -------------------------------------------
        if etype is RangeSelect:
            target_name = expr.target.name if type(expr.target) is Identifier and not expr.target.hierarchy else None
            if target_name is not None:
                target = ctx._signals.get(target_name)
                if target is None:
                    target = self.eval(expr.target, ctx)
            else:
                target = self.eval(expr.target, ctx)
            if type(expr.msb) is Literal and type(expr.lsb) is Literal:
                bounds = self._range_literal_bounds.get(expr)
                if bounds is None:
                    msb = self.eval(expr.msb, ctx)
                    lsb = self.eval(expr.lsb, ctx)
                    if msb.is_defined and lsb.is_defined:
                        bounds = (_index_int(self, msb, expr.msb, ctx), _index_int(self, lsb, expr.lsb, ctx))
                        self._range_literal_bounds[expr] = bounds
            else:
                msb = self.eval(expr.msb, ctx)
                lsb = self.eval(expr.lsb, ctx)
                bounds = (
                    (_index_int(self, msb, expr.msb, ctx), _index_int(self, lsb, expr.lsb, ctx))
                    if msb.is_defined and lsb.is_defined
                    else None
                )
            if bounds is not None:
                m, l = bounds
                base = (
                    ctx._signal_bases.get(target_name, 0) if target_name is not None else _select_base(expr.target, ctx)
                )
                m -= base
                l -= base
                result = target[m:l]
            else:
                result = Value.x(1)
            # Same signed_override reasoning as BitSelect above.
            if width and result.width < width:
                return result.sign_extend(width) if signed_override else result.resize(width)
            return result

        # -- Replication -------------------------------------------
        if etype is Replication:
            count_val = self.eval(expr.count, ctx)
            # Self-determined, same reasoning as Concatenation above.
            inner = self.eval(expr.value, ctx, _expr_self_width(expr.value, ctx))
            if count_val.is_defined:
                result = inner.replicate(int(count_val))
            else:
                result = Value.x(inner.width)
            # Same signed_override reasoning as Concatenation's own
            # aggregate result above -- a replication is always unsigned
            # in its own right, but `$signed({N{...}})` still needs its
            # aggregate sign-extended when requested at a wider width.
            if width and result.width < width:
                return result.sign_extend(width) if signed_override else result.resize(width)
            return result

        # -- AssignmentPattern -------------------------------------
        if etype is AssignmentPattern:
            if expr.named_pairs:
                layout = match_assignment_pattern_layout(expr, ctx._struct_type_map)
                if layout is None:
                    raise ValueError(f"Cannot find matching struct layout for assignment pattern: {expr!r}")
                named_values = {name: value_expr for name, value_expr in expr.named_pairs}
                parts: list[Value] = []
                for field_name, (_offset, field_width) in sorted(
                    layout.fields.items(), key=lambda item: item[1][0], reverse=True
                ):
                    field_expr = named_values.get(field_name, expr.default_value)
                    if field_expr is None:
                        parts.append(Value(0, width=field_width))
                        continue
                    field_val = self.eval(field_expr, ctx, width=field_width)
                    if field_val.width != field_width:
                        field_val = field_val.resize(field_width)
                    parts.append(field_val)
                result = _concat_values(parts)
                # An assignment pattern has no inherent sign of its own (IEEE
                # 1364-2005 -- its bits are just packed together); `signed_
                # override`, when set, comes from an enclosing `$signed()`
                # cast or forced-signed context (a ternary/bitwise-op's
                # combined signedness) reinterpreting the pattern's OWN
                # packed bit pattern as signed before extending to `width`.
                # Confirmed against cross-engine agreement (vm/vm-fast/
                # compiled all correctly sign-extend `$signed('{flag})`;
                # only this branch's unconditional `.resize()` zero-extended
                # instead) for `$signed('{flag})` with flag=1: extending an
                # 8-bit destination should give -1 (all 1s), not 1.
                if width and result.width != width:
                    return result.sign_extend(width) if signed_override else result.resize(width)
                return result

            if expr.positional:
                # Self-determined, same reasoning as Concatenation above.
                parts = [self.eval(part, ctx, _expr_self_width(part, ctx)) for part in expr.positional]
                result = _concat_values(parts)
                # Same signed_override reasoning as the named_pairs branch above.
                if width and result.width != width:
                    return result.sign_extend(width) if signed_override else result.resize(width)
                return result

            if expr.default_value is not None:
                default_width = width or self.eval(expr.default_value, ctx).width
                default_val = self.eval(expr.default_value, ctx, width=default_width)
                # Same signed_override reasoning as the named_pairs branch above.
                if width and default_val.width != width:
                    return default_val.sign_extend(width) if signed_override else default_val.resize(width)
                return default_val

            return Value(0, width=width or 1)

        # -- PartSelect --------------------------------------------
        if etype is PartSelect:
            target = self.eval(expr.target, ctx)
            base = self.eval(expr.base, ctx)
            part_w = self.eval(expr.width, ctx)
            if base.is_defined and part_w.is_defined:
                w = int(part_w)
                b = int(base)
                if _expr_signed(expr.base, ctx) and b >> (base.width - 1):
                    b -= 1 << base.width  # a negative base (`d[neg +: 4]`; it read as huge)
                b -= _select_base(expr.target, ctx)
                result = target[b + w - 1 : b] if expr.direction == "+:" else target[b : b - w + 1]
            else:
                # w bits of x for an x base (it was 1 bit wide)
                result = Value.x(int(part_w) if part_w.is_defined and int(part_w) > 0 else 1)
            # Same signed_override reasoning as BitSelect above.
            if width and result.width < width:
                return result.sign_extend(width) if signed_override else result.resize(width)
            return result

        # -- FunctionCall ------------------------------------------
        if etype is FunctionCall:
            fname = expr.name.lower()
            if fname == "$__2state" and expr.arguments:
                # Assignment to a 2-state variable (sim/sv_functions.py:
                # lower_two_state): transparent, except that x/z bits read 0.
                v = self.eval(expr.arguments[0], ctx, width, signed_override)
                return Value(v.known, width=v.width) if v.mask else v
            if fname in ("$signed", "$unsigned") and expr.arguments:
                # $signed/$unsigned are transparent to VALUE -- they only
                # mark the expression's signedness for the ENCLOSING
                # context's extension decision. `_eval_function_call`
                # (below) evaluates the argument self-determined with no
                # width, which only happens to work when $signed(...) is
                # the assignment's own top-level RHS (a SEPARATE post-hoc
                # `_maybe_sign_extend` step at the statement-executor
                # level covers for it there). Nested one level deeper --
                # e.g. a ternary branch, `$signed(a4[4:2])` inside
                # `cond ? $signed(a4[4:2]) : a3` -- that top-level cover
                # doesn't reach, and the cast's own argument never gets
                # extended to the ternary's combined width at all.
                # CORRECTION (August 2026): the `{3{(a0 ? $signed(a4[4:2])
                # : a3)}}` citation below was re-verified directly against
                # Icarus and found to have been checked with `a3`
                # mistakenly declared `signed` (a degenerate case where the
                # ternary's own combined signedness and the cast's own
                # decision happen to agree, so it can't actually
                # distinguish the two rules). With `a3` correctly
                # `unsigned` (its real declaration, from
                # `test_differential.py`'s `FIXED_SIGNALS`), Icarus
                # zero-extends -- the ternary's own combined UNSIGNED
                # signedness wins, `$signed` does NOT force its own
                # decision. This matches `eval()`'s own documented
                # contract (see its docstring): `signed_override`, when
                # provided, replaces `_expr_signed()` for every extension
                # decision, with no stated exception for `$signed`/
                # `$unsigned`. Found while root-causing seed 2197 of the
                # `random-verilog-gen` fuzzer batch (`o8 <= {...} ?
                # $signed($unsigned(clk)) : r5[13:12];`, `r5` unsigned --
                # our engine sign-extended, Icarus zero-extended,
                # confirmed both directly against Icarus and via a minimal
                # isolated reference-engine repro before this fix). Only
                # fall back to the cast's own decision when NO override is
                # active (`signed_override is None`) -- e.g. `$signed(...)`
                # as an assignment's own top-level RHS, or as an operand of
                # a binary op that hasn't yet established its own override.
                #
                # Directly-nested casts (`$unsigned($signed(x))`) are still
                # unwrapped here so the OUTERMOST cast's OWN decision (not
                # the inner one) is what falls back to when no override is
                # active -- unchanged by this correction, still confirmed
                # via `test_differential_statements.py` phase 1's
                # `$unsigned($signed((a < b)))` case (no enclosing ternary
                # there, so `signed_override` was already `None` and this
                # distinction never mattered for that specific citation).
                inner = expr.arguments[0]
                while (
                    isinstance(inner, FunctionCall)
                    and inner.name.lower() in ("$signed", "$unsigned")
                    and inner.arguments
                ):
                    inner = inner.arguments[0]
                # $signed/$unsigned are themselves SELF-DETERMINED (IEEE
                # 1364-2005 Table 5-22): the argument must be evaluated at
                # its OWN self-determined width, not the width requested by
                # whatever outer context-determined operator is asking for
                # this cast's value -- the cast's job is only to decide
                # sign- vs zero-extension when the (already self-width-
                # computed) result is later widened to that outer `width`.
                # Passing the outer `width` straight into evaluating
                # `inner` used to force nested context-determined operators
                # inside the cast (e.g. `%`) to propagate that OUTER width
                # into THEIR OWN operands too, which is wrong: `%`'s
                # operands should extend to `%`'s own context (bounded by
                # its own self-width when nothing external propagates in,
                # exactly as the self-determined cast wrapping it dictates)
                # not fall through to an even wider width the cast was
                # asked to eventually produce. Confirmed wrong against
                # Icarus for `$signed((a3 % (a0 | 1))) + a1` (a3 unsigned
                # 63 bits, `a0 | 1` a signed expression evaluating to -1):
                # propagating the outer 96-bit context into the modulus's
                # own operands changed the divisor's value from what the
                # modulus should see at its own (self-determined, un-
                # propagated) width.
                result = self.eval(inner, ctx, _expr_self_width(inner, ctx))
                # Only ever widened to the context (it was also truncated:
                # `-$unsigned(33'bx...1)` into 7 bits dropped the x bits
                # before negating).
                if width and result.width < width:
                    eff_signed = signed_override if signed_override is not None else (fname == "$signed")
                    return result.sign_extend(width) if eff_signed else result.resize(width)
                return result
            result = self._eval_function_call(expr, ctx)
            # A user function's result is its declared width; extend it to a
            # wider context like any operand (it used to stay narrow, so a
            # call in a ternary branch inside a concatenation, e.g. a
            # lowered `2'(x)` vs a 31-bit other branch, had the wrong width).
            if width and result.width < width and not expr.name.startswith("$"):
                func = ctx._functions.get(expr.name)
                if func is not None:
                    eff_signed = signed_override if signed_override is not None else bool(func.signed)
                    result = result.sign_extend(width) if eff_signed else result.resize(width)
            return result

        # -- StringLiteral -----------------------------------------
        if etype is StringLiteral:
            val = 0
            for ch in expr.value:
                val = (val << 8) | ord(ch)
            return Value(val, width=len(expr.value) * 8)

        # -- Mintypmax ---------------------------------------------
        if etype is Mintypmax:
            return self.eval(expr.typ_val, ctx)

        raise TypeError(f"Cannot evaluate expression type: {type(expr).__name__}")

    def _eval_literal(self, lit: Literal) -> Value:
        """Convert a model Literal to a simulation Value."""
        width = literal_width(lit)

        # If original_text is available, it preserves per-bit x/z info
        # (e.g. 4'b1xxx -> val=8, mask=7). Check it first.
        if lit.original_text:
            try:
                return Value.from_verilog(lit.original_text)
            except ValueError:
                pass

        # All-x or all-z literal
        if lit.is_x or lit.is_z:
            return Value.z(width) if lit.is_z else Value.x(width)

        # Numeric value
        if isinstance(lit.value, (int, float)):
            n = int(lit.value)
            # (`literal_width`: an unsized signed decimal has a sign-guard
            # bit, an unsized based literal keeps every digit)
            return Value(n, width=width)

        # String value in Literal (rare — some parsed number strings)
        if isinstance(lit.value, str):
            text = lit.value.strip()
            if lit.original_text:
                try:
                    return Value.from_verilog(lit.original_text)
                except ValueError:
                    pass
            try:
                return Value(int(text, 0), width=width)
            except (ValueError, TypeError):
                return Value.x(width)

        return Value.x(width)

    def _eval_dist(self, call: FunctionCall, name: str, args: list[Value], ctx: EvalContext) -> Value:
        """``$dist_*(seed, ...)``: IEEE 1364-2005 17.9.3; the seed is written
        back, as for an inout argument."""
        from veriforge.semantics import ieee_dist  # noqa: PLC0415

        seed = args[0].val & ~args[0].mask
        value, next_seed = ieee_dist(name, seed, [a.val & ~a.mask for a in args[1:]])
        if self._executor is not None and _is_lvalue(call.arguments[0]):
            width = max(args[0].width, 1)
            self._executor._write_target(
                call.arguments[0], Value(next_seed & ((1 << width) - 1), width=width), ctx, immediate=True
            )
        return Value(value & 0xFFFFFFFF, width=32)

    def _write_scanned(self, targets: list[Expression], items: list, ctx: EvalContext, reals: int = 0) -> None:
        """Write `scanf.scan` items to their output arguments, in order;
        *reals*: a bit per target that is a real variable (`scan_targets`),
        which takes an integer as its value (x: 0.0), as a vector takes a
        real rounded (Icarus)."""
        from .reals import exact_int, to_bits  # noqa: PLC0415
        from .scanf import Item  # noqa: PLC0415

        if self._executor is None:
            return
        for k, (target, item) in enumerate(zip(targets, items, strict=False)):
            if not _is_lvalue(target):
                continue
            width = max(self.eval(target, ctx).width, 1)
            full = (1 << width) - 1
            if reals >> k & 1 and item.kind == "int":
                number = 0 if item.mask else item.val
                item = Item("real", float(number))  # noqa: PLW2901
            elif not reals >> k & 1 and item.kind == "real":
                x = float(item.val)
                item = Item("int", 0, 1, 1) if not math.isfinite(x) else Item("int", exact_int(x), 0, width)  # noqa: PLW2901
            if item.kind == "real":
                value = Value(to_bits(item.val) & full, width=width)
            elif item.kind == "str":
                data = item.val.encode("latin-1", "replace")[-((width + 7) // 8) :]
                value = Value(int.from_bytes(data, "big") & full if data else 0, width=width)
            else:
                mask = item.mask & full
                val = item.val & full
                if item.width < width and item.mask >> (item.width - 1) & 1:
                    # (an x/z-led value: its leading x or z fills the rest, as
                    # Icarus fills a `%h` of "zz" into a 70-bit register)
                    fill = full & ~((1 << (item.width - 1)) - 1)
                    mask |= fill
                    val = val | fill if item.val >> (item.width - 1) & 1 else val & ~fill
                value = Value.raw(val, width, mask)
            self._executor._write_target(target, value, ctx, immediate=True)

    def _eval_plusargs(self, call: FunctionCall, name: str, args: list[Value], ctx: EvalContext) -> Value:
        """``$test$plusargs`` / ``$value$plusargs`` (IEEE 1800-2017 21.6)
        against the executor's `plusargs` (none unless a caller sets them)."""
        from .reals import exact_int  # noqa: PLC0415
        from .scanf import Item, plusarg_item, scan  # noqa: PLC0415

        first = call.arguments[0]
        pattern = first.value if isinstance(first, StringLiteral) else _value_text(args[0])
        plusargs = self._executor.plusargs if self._executor is not None else ()
        if name == "$test$plusargs":
            return Value(int(any(p.startswith(pattern) for p in plusargs)), width=32)
        prefix, pct, conv = pattern.partition("%")
        real_target = len(call.arguments) > 2  # noqa: PLR2004 (`lower_reals`'s internal flag)
        for arg in plusargs:
            if arg.startswith(prefix):
                if pct and len(call.arguments) > 1:
                    text = arg[len(prefix) :]
                    letter = conv.lstrip("0123456789")[:1]
                    item = plusarg_item(text, letter) if letter else None
                    if item is None:
                        items = scan(text, pct + conv).items
                    elif real_target and item.kind == "int":  # (`%d` into a real)
                        items = [Item("real", 0.0 if item.mask else float(item.val))]
                    elif not real_target and item.kind == "real":  # (`%f` into a vector: rounded)
                        x = float(item.val)
                        items = [Item("int", 0, 1, 1) if not math.isfinite(x) else Item("int", exact_int(x), 0, 64)]
                    else:
                        items = [item]
                    self._write_scanned(call.arguments[1:2], items, ctx, int(real_target))
                return Value(1, width=32)
        return Value(0, width=32)

    def _eval_fread(self, call: FunctionCall, ctx: EvalContext) -> Value:
        """``$fread(v, fd)`` / ``$fread(mem, fd, start, count)`` (IEEE
        1364-2005 17.2.4.4): bytes into a variable or memory words, most
        significant first (each word takes its width in whole bytes, its
        excess high bits dropped); the number of bytes read. A word the
        file ends inside keeps its unread low bits (Icarus); a memory's *start*
        (a declared address; `lower_memory_bases` passes the base as an
        internal fifth argument) outside it reads nothing."""
        assert self._executor is not None
        files = self._executor.files
        args = call.arguments
        if len(args) < 2:  # noqa: PLR2004
            return Value(0, width=32)
        fd_value = self.eval(args[1], ctx)
        fd = 0 if fd_value.mask else fd_value.val & 0xFFFFFFFF

        def word(data: bytes, width: int, size: int, old: Value | None) -> Value:
            full = (1 << width) - 1
            kept = ((1 << 8 * (size - len(data))) - 1) & full
            val = int.from_bytes(data + bytes(size - len(data)), "big") & full & ~kept
            if old is None:
                return Value(val, width=width, mask=kept)
            return Value(val | (old.val & kept), width=width, mask=old.mask & kept)

        def number(i: int) -> int | None:
            if len(args) <= i:
                return None
            value = self.eval(args[i], ctx)
            return None if value.mask else (value.as_signed() if _expr_signed(args[i], ctx) else value.val)

        target = args[0]
        mem_name = None
        if isinstance(target, Identifier):
            mem_name = ".".join([*target.hierarchy, target.name]) if target.hierarchy else target.name
        if mem_name is not None and mem_name in ctx._memory_names:
            mem_data, width = ctx._memories[mem_name]
            size = (width + 7) // 8
            base = number(4) or 0
            start = number(2)
            slot = 0 if start is None else start - base
            count = number(3)
            end = len(mem_data) if count is None else min(len(mem_data), slot + max(count, 0))
            if not 0 <= slot < len(mem_data):
                return Value(0, width=32)
            total = 0
            for k in range(slot, end):
                data = files.read(fd, size)
                if not data:
                    break
                total += len(data)
                mem_data[k] = word(data, width, size, mem_data[k])
                if len(data) < size:
                    break
            if total and ctx._originals is not None and mem_name not in ctx._originals:
                ctx._originals[mem_name] = Value(0)  # (combinational readers re-run)
            return Value(total, width=32)
        if not _is_lvalue(target):
            return Value(0, width=32)
        old = self.eval(target, ctx)
        width = max(old.width, 1)
        size = (width + 7) // 8
        data = files.read(fd, size)
        if not data:
            return Value(0, width=32)
        self._executor._write_target(target, word(data, width, size, old), ctx, immediate=True)
        return Value(len(data), width=32)

    def _eval_file_function(  # noqa: PLR0911
        self, call: FunctionCall, name: str, args: list[Value], ctx: EvalContext
    ) -> Value:
        """``$fopen``, ``$fgetc``, ``$fscanf``, ... on the executor's
        `file_io.FileTable` (an x descriptor is none open)."""
        from .scanf import Item, scan, scan_targets  # noqa: PLC0415

        assert self._executor is not None
        files = self._executor.files

        def fd(i: int) -> int:
            v = args[i] if i < len(args) else Value(0, width=32)
            return 0 if v.mask else v.val & 0xFFFFFFFF

        def result(n: int) -> Value:
            return Value(n & 0xFFFFFFFF, width=32)

        if name == "$fopen":
            if not args:
                return result(0)
            mode = _string_arg(call.arguments[1], args[1]) if len(args) > 1 else None
            return result(files.open(_string_arg(call.arguments[0], args[0]), mode))
        if name == "$feof":
            return result(files.eof(fd(0)))
        if name == "$fgetc":
            return result(files.getc(fd(0)))
        if name == "$ungetc":
            c = args[0] if args else Value.x(8)
            return result(files.ungetc(-1 if c.mask else c.val & 0xFF, fd(1)))
        if name == "$ftell":
            return result(files.tell(fd(0)))
        if name in ("$fseek", "$rewind"):
            if name == "$rewind":
                return result(files.seek(fd(0), 0, 0))
            if len(args) < 3 or args[1].mask or args[2].mask:  # noqa: PLR2004
                return result(-1)
            offset = args[1].val & 0xFFFFFFFF  # (an `integer`)
            if offset >> 31:
                offset -= 1 << 32
            return result(files.seek(fd(0), offset, args[2].val))
        if name == "$fgets":
            if len(args) < 2:  # noqa: PLR2004
                return result(0)
            text = files.gets(fd(1), max(args[0].width, 1) // 8)
            if text is None:
                return result(0)
            self._write_scanned(call.arguments[:1], [Item("str", text)], ctx)
            return result(len(text))
        if name == "$fscanf":
            if len(args) < 2:  # noqa: PLR2004
                return result(-1)
            rest = files.read_rest(fd(0))
            if rest is None:
                return result(-1)
            text, pos = rest
            if args[1].mask and not isinstance(call.arguments[1], StringLiteral):
                return result(-1)  # (an undefined format, as in Icarus)
            fmt = _string_arg(call.arguments[1], args[1])
            targets, reals = scan_targets(call.arguments[2:])
            scanned = scan(text, fmt, [max(self.eval(t, ctx).width, 1) for t in targets])
            files.consumed(fd(0), pos, scanned.end, at_end=scanned.end >= len(text))
            self._write_scanned(targets, scanned.items, ctx, reals)
            _scan_warning(call, scanned.warning)
            return result(scanned.value)
        # $ferror: no error is recorded (0, and the message is left alone).
        return result(0)

    def _eval_function_call(self, call: FunctionCall, ctx: EvalContext) -> Value:
        """Evaluate built-in system function calls."""
        name = call.name.lower()
        if name == "$fread" and self._executor is not None:
            return self._eval_fread(call, ctx)
        # (A user function evaluates its arguments itself, at their ports'
        # widths: evaluated here too, `f(g(1))` called `g` twice; ivtest concat3.)
        args = [self.eval(a, ctx) for a in call.arguments] if name.startswith("$") else []

        if name == "$clog2":
            if args and args[0].is_defined:
                # (Of the unsigned value, as Icarus: `$clog2(-1)` of an
                # integer is 32; a signed argument read negative gave 0.)
                n = args[0].val
                return Value((n - 1).bit_length() if n > 1 else 0, width=32)
            return Value.x(32)

        if name == "$signed":
            if args:
                return args[0]  # type handling is at the operator level
            return Value.x(32)

        if name == "$unsigned":
            if args:
                return args[0]
            return Value.x(32)

        if name == "$bits":
            if args:
                # (A `?:` evaluates to its chosen branch's width; `$bits` is
                # the wider branch's: `$bits(c ? "Stop" : "Start")` gave 32,
                # not 40; ivtest tern3.)
                return Value(max(args[0].width, _expr_self_width(call.arguments[0], ctx)), width=32)
            return Value.x(32)

        if name in ("$time", "$realtime"):
            return Value(ctx.time, width=64)

        if name == "$stime":
            return Value(ctx.time & 0xFFFFFFFF, width=32)

        if name == "$random":
            import random

            return Value(random.getrandbits(32), width=32)

        if name in ("$__vf_random", "$__vf_random_seed") and args:  # (sv_functions.lower_random)
            from veriforge.semantics import ieee_random

            seed = args[0].val & ~args[0].mask  # (an x seed bit reads 0, as in Icarus)
            value, next_seed = ieee_random(seed)
            return Value((value if name == "$__vf_random" else next_seed) & 0xFFFFFFFF, width=32)

        if name == "$__vf_real" and len(args) == 3:  # (sim/reals.py)
            from .reals import real_op

            a, b = args[1], args[2]
            val, w = real_op(int(args[0].val), a.val, a.mask, a.width, b.val)
            return Value(val, width=w)

        if name in _DIST_FUNCTIONS and len(args) == 1 + _DIST_FUNCTIONS[name]:
            return self._eval_dist(call, name, args, ctx)

        if name == "$sscanf" and len(args) >= 2:  # noqa: PLR2004
            from .scanf import scan, scan_targets  # noqa: PLC0415

            if args[1].mask and not isinstance(call.arguments[1], StringLiteral):
                return Value(0xFFFFFFFF, width=32)  # (an undefined format: -1, as in Icarus)
            text = _value_text(args[0])
            fmt = call.arguments[1].value if isinstance(call.arguments[1], StringLiteral) else _value_text(args[1])
            targets, reals = scan_targets(call.arguments[2:])
            result = scan(text, fmt, [max(self.eval(t, ctx).width, 1) for t in targets])
            self._write_scanned(targets, result.items, ctx, reals)
            _scan_warning(call, result.warning)
            return Value(result.value & 0xFFFFFFFF, width=32)

        if name in ("$test$plusargs", "$value$plusargs") and args:
            return self._eval_plusargs(call, name, args, ctx)

        if name in _FILE_FUNCTIONS and self._executor is not None:
            return self._eval_file_function(call, name, args, ctx)

        if name in _STRING_FUNCTIONS:  # (sim/strings.py)
            if name == "$sformatf":
                if self._executor is None:
                    return Value.x(_STRING_WIDTH)
                # (A C string, as in Icarus: it ends at an embedded NUL, `%u`/`%z`'s or `%c`'s.)
                if RUNTIME_FORMAT_ATTR in call.attributes:  # (a string argument is a format: display_format.py)
                    indexes, canonical = call.attributes[RUNTIME_FORMAT_ATTR]
                    values = list(call.arguments)
                    for i in indexes:
                        values[i] = StringLiteral(value=_value_text(self.eval(values[i], ctx)))
                    fmt_lit, data_exprs = canonical(values)
                    text = self._executor._apply_format(fmt_lit.value, [self.eval(a, ctx) for a in data_exprs])
                elif FORMAT_VALUE_ATTR in call.attributes:  # (the format is a value's text: `$sformat(r, fmt, x)`)
                    fmt = _value_text(self.eval(call.arguments[0], ctx))
                    data = [self.eval(a, ctx) for a in call.arguments[1:]]
                    text = self._executor._apply_format(fmt, data)
                else:
                    text = self._executor._format_display(SystemTaskCall("$display", call.arguments), ctx)
                return _string_value(text.split("\0", 1)[0])
            first_signed = bool(call.arguments) and _expr_signed(call.arguments[0], ctx)
            return _eval_string_function(name, args, first_signed=first_signed)

        # User-defined function call
        if self._executor is not None:
            func = self._executor.lookup_function(call.name)
            if func is not None:
                return self._eval_user_function(func, call, ctx)

        # Unknown function — return x
        return Value.x(32)

    def _user_return_width(self, func, ctx: EvalContext) -> int:
        ret_width = unranged_return_width(func.return_kind)
        if func.return_range is not None:
            msb_v = self.eval(func.return_range.msb, ctx)
            lsb_v = self.eval(func.return_range.lsb, ctx)
            if msb_v.is_defined and lsb_v.is_defined:
                ret_width = abs(int(msb_v) - int(lsb_v)) + 1
        return ret_width

    def _eval_user_function(self, func, call: FunctionCall, ctx: EvalContext) -> Value:
        """Execute a user-defined function and return its result; x past
        `MAX_CALL_DEPTH` live activations of it (an x condition made
        `f = (n > 1) ? f(n - 1) * n : n` recurse until Python's limit)."""
        depth = self._call_depth.get(func.name, 0)
        if depth >= MAX_CALL_DEPTH:
            return Value.x(self._user_return_width(func, ctx))
        self._call_depth[func.name] = depth + 1
        try:
            return self._eval_user_function_body(func, call, ctx)
        finally:
            self._call_depth[func.name] = depth

    def _eval_user_function_body(self, func, call: FunctionCall, ctx: EvalContext) -> Value:
        """Execute a user-defined function and return its result."""
        from veriforge.model.functions import FunctionDecl

        func: FunctionDecl

        ret_width = self._user_return_width(func, ctx)

        # Create local context: copy parent signals, add port bindings + return var
        local_signals = dict(ctx._signals)
        for i, port in enumerate(func.ports):
            if i < len(call.arguments):
                # A call's argument-to-port binding is really an implicit
                # assignment (`port = arg_expr;`), and just like every
                # other assignment in this file, the RHS must be
                # evaluated DIRECTLY at the target's own width
                # (`self.eval(expr, ctx, width=port_width)`, mirroring
                # `executor.py`'s BlockingAssign/NonblockingAssign
                # handling, `self.evaluator.eval(stmt.rhs, ctx,
                # width=lhs_w)`) -- NOT at the argument's own self-
                # determined width with a resize applied afterward (the
                # first version of this fix). Those are NOT equivalent
                # whenever the argument is itself a NESTED context-
                # determined operator (unary `-`, a further `+`/`-`/`*`,
                # a `$signed`/`$unsigned` cast): two's-complement
                # negation, in particular, does not commute with
                # extension, the same "unary `-` must negate at its
                # final width, not self-width-then-extend" principle
                # already established for ordinary context-determined
                # arithmetic elsewhere in this file. Confirmed against
                # Icarus for `fn_neg(-(!a7))` with `fn_neg(input signed
                # [15:0] a)` and `a7` = 0: negating `!a7`=1 at its own
                # 1-bit self-determined width first (mod-2 arithmetic)
                # gives 1, zero-extended to 16 bits = `1` -- wrong;
                # Icarus negates directly at the port's 16-bit context,
                # correctly giving `-1` (0xFFFF).
                #
                # `self.eval(..., ctx, port_width)` still never NARROWS a
                # result on its own for expression types whose own
                # dispatch ignores the width hint for narrowing (a
                # `RangeSelect`/`BitSelect`'s own dispatch only ever
                # WIDENS when asked, matching the "never narrow, only
                # widen" convention this file uses everywhere else) -- an
                # explicit post-hoc resize/sign_extend is therefore still
                # needed for THAT case, same as before. Confirmed against
                # Icarus for `fn_sel1(a4[27:8], a1)` with `fn_sel1(input
                # a, input [62:0] b)`: passing the 20-bit range-select
                # `a4[27:8]` into the 1-bit port `a` unchanged left it
                # nonzero (hence "truthy") regardless of its own low bit,
                # always taking the ternary body's TRUE branch -- Icarus
                # (and every other engine, none of which had this bug)
                # truncates to just `a4`'s bit 8 first, as required.
                port_width = 1
                if port.width is not None:
                    msb_v = self.eval(port.width.msb, ctx)
                    lsb_v = self.eval(port.width.lsb, ctx)
                    if msb_v.is_defined and lsb_v.is_defined:
                        port_width = abs(int(msb_v) - int(lsb_v)) + 1
                arg_val = self.eval(call.arguments[i], ctx, port_width)
                if arg_val.width != port_width:
                    eff_signed = _expr_signed(call.arguments[i], ctx)
                    arg_val = arg_val.sign_extend(port_width) if eff_signed else arg_val.resize(port_width)
                local_signals[port.name] = arg_val
            else:
                local_signals[port.name] = Value.x(1)
        # Initialize the return variable (same name as the function)
        unknown = function_result_starts_unknown(func)
        local_signals[func.name] = Value.x(ret_width) if unknown else Value(0, width=ret_width)

        local_ctx = EvalContext(local_signals)
        local_ctx.time = ctx.time
        local_ctx._struct_type_map.update(ctx._struct_type_map)
        local_ctx._struct_types.update(ctx._struct_types)
        local_ctx._signal_bases.update(ctx._signal_bases)
        local_ctx._signal_signed.update(ctx._signal_signed)
        local_ctx._memory_bases.update(ctx._memory_bases)
        # (A port, a local or the return variable shadows a module memory of
        # its name.)
        shadowing = {func.name, *(p.name for p in func.ports), *(v.name for v in getattr(func, "locals", ()))}
        local_ctx._memory_names.update(ctx._memory_names - shadowing)
        local_ctx._memories.update(ctx._memories)
        local_ctx._functions.update(ctx._functions)
        for port in func.ports:
            layout = _struct_layout_for_type(getattr(port, "data_type", None), ctx)
            if layout is not None:
                local_ctx._struct_types[port.name] = layout
            # Function scope shadows the module's signedness (a signed port
            # used to be treated as unsigned inside the body).
            local_ctx._signal_signed[port.name] = bool(port.signed)
        local_ctx._signal_signed[func.name] = bool(func.signed)
        for local_var in func.locals:
            layout = _struct_layout_for_type(getattr(local_var, "type_name", None), ctx)
            if layout is not None:
                local_ctx._struct_types[local_var.name] = layout
            # Declared width and signedness (a local used to take the width
            # of whatever was first assigned to it, unsigned).
            kind = getattr(local_var.kind, "value", "")
            local_ctx._signal_signed[local_var.name] = bool(local_var.signed)  # defaults by kind
            # (Always a fresh one: a local shadows a same-named signal of the
            # caller -- in a nested call, the calling function's own local
            # `l2` used to be reused, with its width: fuzz seed 102448.)
            if not local_var.dimensions:
                local_width = _SIGNED_KIND_WIDTHS.get(kind, 64 if kind == "time" else 1)
                if local_var.width is not None:
                    msb_v = self.eval(local_var.width.msb, ctx)
                    lsb_v = self.eval(local_var.width.lsb, ctx)
                    if msb_v.is_defined and lsb_v.is_defined:
                        local_width = abs(int(msb_v) - int(lsb_v)) + 1
                local_ctx._signals[local_var.name] = Value.x(local_width)

        # Execute the function body
        local_ctx._originals = {}
        if func.body:
            self._executor.execute(func.body, local_ctx)

        # Writes to module-level variables are side effects the caller must
        # see (they used to be lost: the body runs on a copy of the signals).
        shadowed = {func.name, *(p.name for p in func.ports), *(v.name for v in func.locals)}
        for name in local_ctx._originals:
            if name not in shadowed and name in ctx._signals:
                ctx.write_signal(name, local_ctx._signals[name])

        # Read the return value
        return local_ctx.read_signal(func.name)


# ── Self-determined width (generic max-rule, incl. for '*') ───────────


_COUNT_OPS = {
    "+": lambda a, b: a + b,
    "-": lambda a, b: a - b,
    "*": lambda a, b: a * b,
    "/": lambda a, b: a // b if b else None,
}


def _replication_count(expr: Expression, ctx: EvalContext) -> int | None:
    """A replication count's value, when known without evaluation: a literal,
    a parameter (a constant signal in *ctx*), or `+ - * /` of those. A count
    is a constant expression (IEEE 1800-2017 11.4.12)."""
    etype = type(expr)
    if etype is Literal:
        if expr.is_x or expr.is_z:
            return None
        try:
            return int(expr.value)
        except (TypeError, ValueError):
            return None
    if etype is Identifier and not expr.hierarchy:
        v = ctx._signals.get(expr.name)
        return int(v) if v is not None and v.is_defined else None
    if etype is BinaryOp and expr.op in _COUNT_OPS:
        left = _replication_count(expr.left, ctx)
        right = _replication_count(expr.right, ctx)
        if left is None or right is None:
            return None
        return _COUNT_OPS[expr.op](left, right)
    return None


def _expr_self_width(expr: Expression, ctx: EvalContext) -> int:
    """Self-determined width of *expr*, using the max-of-operands rule for
    every binary arithmetic operator, INCLUDING multiplication -- not the
    IEEE 1364-2005 §5.4.1 sum-of-operand-widths rule '*'/'**' otherwise get.

    Used only as a floor when resizing an operand of an enclosing
    context-determined operator (see the BinaryOp/UnaryOp context-determined
    branches in `eval()`): multiplication's own "widen to the sum of operand
    widths" rule only matters when '*' is genuinely unconstrained; when it
    is itself an operand of a further context-determined operator (e.g. the
    left side of '>>'), the ENCLOSING context wins and the multiply's result
    must be narrowed to match -- mirrors `sim/vm/compiler.py`'s
    `_expr_width`, which has the same generic-max treatment for this reason,
    and which the compiled/vm-fast/reference/vm engines must all agree with.
    """
    etype = type(expr)
    if etype is Identifier:
        name = expr.name
        if expr.hierarchy:
            name = ".".join(expr.hierarchy) + "." + name
        v = ctx._signals.get(name)
        if v is not None:
            return v.width
        # Struct field access ("base.field") is not a flat `ctx._signals`
        # entry -- eval()'s own Identifier hot path already falls back to
        # `_resolve_struct_field_value` for this case (see the "Check for
        # struct field access" comment there). This helper needs the same
        # fallback: without it, a struct field's self-determined width
        # silently defaulted to 32 regardless of its true (often narrower)
        # width, which is normally harmless UNTIL that wrong width gets
        # used to force-extend an enclosing self-determined construct's
        # OWN aggregate result (e.g. a single-field-struct's Concatenation
        # wrapper, sized via this exact function, then zero-extended from
        # 16 to a bogus 32 bits before a further Replication multiplies
        # that already-corrupted value) -- confirmed wrong (regression)
        # against a `{N{struct.field}}` repro for
        # `mst_w_data_int_r = {UpsizeFactor{wr_w_q.data}}` in the PULP AXI
        # lite DW converter example.
        struct_val = _resolve_struct_field_value(name, ctx)
        if struct_val is not None:
            return struct_val.width
        # Whole-array reference (2-D packed array read as a single flat
        # vector) -- found via a follow-up audit for the same "missing
        # whole-memory fallback" gap fixed elsewhere in this function
        # (`eval()`'s own Identifier hot path) and in the compiled
        # engine's several narrow-path emitters. Without this, a bare
        # memory Identifier used as e.g. a Concatenation member (whose
        # width is looked up via THIS function, not `eval()` directly --
        # see the Concatenation case below) silently defaulted to 32 bits
        # regardless of its true `elem_width * depth`, corrupting any
        # such member whose true width isn't coincidentally 32 (the
        # earlier issue-#7a regression tests all happened to use exactly
        # 32-bit arrays, masking this). Confirmed wrong for a 24-bit
        # `logic [2:0][7:0] arr` used inside `{tuser, tlast, arr}`.
        mem = ctx._memories.get(name)
        if mem is not None:
            _mem_data, elem_width = mem
            return elem_width * len(_mem_data)
        return 32
    if etype is Literal:
        return literal_width(expr)  # (an unsized decimal >= 2**31: 33+ bits)
    if etype is BitSelect:
        # BitSelect also represents unpacked-array ELEMENT access (e.g.
        # `arr[4]` where `arr` is `logic [31:0] arr[5]`) -- that reads a
        # full element, not a single bit, so self-width must be the
        # element's own width, not 1 (mirrors `sim/vm/compiler.py`'s
        # `_expr_width`, which already distinguishes the two cases). This
        # was previously masked by every OTHER caller of
        # `_expr_self_width` using it only as a floor alongside an outer
        # context width that already dominated the wrong `1` -- exposed
        # once a caller (bitwise-op width propagation) relies on it alone.
        if type(expr.target) is Identifier:
            tname = _identifier_name(expr.target)
            if tname in ctx._memory_names:
                _mem_data, elem_w = ctx._memories[tname]
                return elem_w
        return 1
    if etype is RangeSelect:
        if isinstance(expr.msb, Literal) and isinstance(expr.lsb, Literal):
            return int(expr.msb.value) - int(expr.lsb.value) + 1
        return 1
    if etype is PartSelect:
        if isinstance(expr.width, Literal):
            return int(expr.width.value)
        return 1
    if etype is Concatenation:
        return sum(_expr_self_width(p, ctx) for p in expr.parts)
    if etype is StreamingConcatenation:
        # Chunk reversal never changes total bit width.
        return sum(_expr_self_width(p, ctx) for p in expr.parts)
    if etype is Replication:
        count = _replication_count(expr.count, ctx)
        if count is not None:
            # (Including 0: `{a, {B{1'b0}}}` with B = 0 is just `a`. A
            # parameter count used to fall through to the inner width, so
            # `{0{x}}` claimed one bit and the evaluator padded its empty
            # result to a bit of 0 -- serv_csr's `{mcause31, {B{1'b0}}}`.)
            return count * _expr_self_width(expr.value, ctx)
        return _expr_self_width(expr.value, ctx)
    if etype is BinaryOp:
        if expr.op in ("==", "!=", "===", "!==", "<", "<=", ">", ">=", "&&", "||"):
            return 1
        # Every shift (and `**`): the LEFT operand's width (IEEE 1364-2005
        # Table 5-22). `<<` by a literal used to count `left + amount` bits,
        # so the shifted-out bits survived where Icarus drops them
        # (`(a8 << 2) >> 6` in an 8-bit context gave 0c, not 00); a wider
        # context is the caller's job.
        if expr.op in ("<<", "<<<", ">>", ">>>", "**"):
            # A shift's self-determined width is its LEFT operand's width
            # only -- the shift amount never contributes bits to the
            # result (mirrors `sim/vm/compiler.py`'s `_expr_width`). `**`
            # (power) shares this SAME row in IEEE 1364-2005 Table 5-22
            # (`>> << ** >>> <<<` -> `L(i)`, with the exponent always
            # self-determined) -- verified directly against the primary
            # spec text; NOT the generic `max(L(i),L(j))` row the final
            # `return` below covers for `+ - * / % & | ^ ^~ ~^`.
            return _expr_self_width(expr.left, ctx)
        return max(_expr_self_width(expr.left, ctx), _expr_self_width(expr.right, ctx))
    if etype is UnaryOp:
        if expr.op in ("&", "|", "^", "~&", "~|", "~^", "^~", "!"):
            return 1
        return _expr_self_width(expr.operand, ctx)
    if etype is TernaryOp:
        return max(_expr_self_width(expr.true_expr, ctx), _expr_self_width(expr.false_expr, ctx))
    if etype is AssignmentPattern:
        # Previously unhandled: fell through to the generic `32` default,
        # silently wrong whenever an assignment pattern's true width isn't
        # 32 -- e.g. `$signed('{flag})` (a 1-bit pattern) evaluating `inner`
        # at a bogus self-width of 32 before the `$signed` cast's own
        # sign-extend-to-context-width step ever runs, corrupting the
        # result. Confirmed against cross-engine agreement (vm/vm-fast/
        # compiled all correctly give `-1` sign-extended to 8 bits for
        # `$signed('{flag})` with flag=1; only reference, via this gap,
        # gave `1` zero-extended instead).
        if expr.named_pairs:
            layout = match_assignment_pattern_layout(expr, ctx._struct_type_map)
            if layout is not None:
                return layout.total_width
        elif expr.positional:
            return sum(_expr_self_width(part, ctx) for part in expr.positional)
        elif expr.default_value is not None:
            return _expr_self_width(expr.default_value, ctx)
        return 32
    if etype is FunctionCall:
        name = expr.name.lower()
        if name in ("$signed", "$unsigned", "$__2state") and expr.arguments:
            return _expr_self_width(expr.arguments[0], ctx)
        if name == "$__vf_real" and expr.arguments:  # (sim/reals.py)
            from .reals import real_call_width

            return real_call_width(expr)
        if name in _STRING_FUNCTIONS:
            return _STRING_FUNCTION_WIDTHS[name]
        # A user-defined function call's self-determined width is its
        # OWN declared return width, not a hardcoded fallback -- the
        # fallback below is only for genuinely unresolvable calls (e.g.
        # an unknown/unregistered function name). Mirrors
        # `_eval_user_function`'s own return-width computation (msb/lsb
        # evaluated as literals; a non-literal or missing return range
        # falls back to 32, the same approximation used everywhere else
        # in this STATIC, AST-shape-based helper). Confirmed against
        # Icarus for `($unsigned(fn_sel1(a4[27:8], a1)) ^ (~^(-a4)))`
        # with `fn_sel1` declared `function [62:0] fn_sel1(...)`: the
        # old hardcoded `32` here silently truncated the XOR's own
        # `target` width computation, corrupting the zero-extension of
        # the call's real 63-bit return value into the 64-bit result.
        func = ctx._functions.get(expr.name)
        if func is not None and func.return_range is not None:
            msb, lsb = func.return_range.msb, func.return_range.lsb
            if isinstance(msb, Literal) and isinstance(lsb, Literal):
                return abs(int(msb.value) - int(lsb.value)) + 1
        elif func is not None:
            return unranged_return_width(func.return_kind)
        return 32
    if etype is StringLiteral:
        return len(expr.value) * 8
    return 32


# ── Signed comparison helpers ─────────────────────────────────────────


def _is_signed_call(expr) -> bool:
    """True when *expr* is ``$signed(...)``."""
    return isinstance(expr, FunctionCall) and expr.name.lower() == "$signed"


def _expr_signed(expr: Expression, ctx: EvalContext, cache: dict[Expression, bool] | None = None) -> bool:
    """Return True if *expr* is a fully signed expression per IEEE 1364-2005 §5.5.

    Elaborated contexts retain results for their static declaration metadata;
    unelaborated and function-local contexts compute results on demand.
    """
    if cache is None:
        cache = ctx._expr_signed_cache
    if cache is not None:
        cached = cache.get(expr)
        if cached is not None:
            return cached

    etype = type(expr)

    # -- Identifier: check declared signedness of the signal --------------
    if etype is Identifier:
        name = expr.name
        if expr.hierarchy:
            name = ".".join(expr.hierarchy) + "." + name
        result = ctx._signal_signed.get(name, False)
        if cache is not None:
            cache[expr] = result
        return result

    # -- Literal: signed if base is 's' (e.g. 8'shFF) --------------------
    if etype is Literal:
        result = expr.signed
        if cache is not None:
            cache[expr] = result
        return result

    # -- BitSelect / RangeSelect / PartSelect: always unsigned (§5.5.1) ---
    # -- except a memory word select, which is the element (its signedness)
    if etype is BitSelect and type(expr.target) is Identifier:
        name = _identifier_name(expr.target)
        if name in ctx._memory_names:
            result = ctx._signal_signed.get(name, False)
            if cache is not None:
                cache[expr] = result
            return result
    if etype in (BitSelect, RangeSelect, PartSelect):
        if cache is not None:
            cache[expr] = False
        return False

    # -- UnaryOp: signed if operand is signed, EXCEPT reduction ops --------
    # `!` and all reduction ops (&, |, ^, ~&, ~|, ~^, ^~) always produce an
    # unsigned 1-bit result regardless of the operand's own signedness
    # (IEEE 1364-2005 SS5.5.1) -- only the context-determined pass-through
    # ops (~, +, -) inherit the operand's signedness.
    if etype is UnaryOp:
        if expr.op in ("!", "&", "|", "^", "~&", "~|", "~^", "^~"):
            result = False
            if cache is not None:
                cache[expr] = result
            return result
        result = _expr_signed(expr.operand, ctx, cache)
        if cache is not None:
            cache[expr] = result
        return result

    # -- BinaryOp: for shift, only left operand counts; comparisons and
    # logical ops always produce an unsigned 1-bit result regardless of
    # operand signedness (IEEE 1364-2005 SS5.5.1, Table 5-22); otherwise
    # both operands must be signed ------------------------------------
    if etype is BinaryOp:
        if expr.op in ("<<", ">>", "<<<", ">>>", "**"):  # `**`: the base's signedness (as Icarus)
            result = _expr_signed(expr.left, ctx, cache)
        elif expr.op in ("==", "!=", "===", "!==", "<", "<=", ">", ">=", "&&", "||"):
            result = False
        else:
            result = _expr_signed(expr.left, ctx, cache) and _expr_signed(expr.right, ctx, cache)
        if cache is not None:
            cache[expr] = result
        return result

    # -- TernaryOp: both branches must be signed --------------------------
    if etype is TernaryOp:
        result = _expr_signed(expr.true_expr, ctx, cache) and _expr_signed(expr.false_expr, ctx, cache)
        if cache is not None:
            cache[expr] = result
        return result

    # -- Concatenation / Replication / StreamingConcatenation → always
    # unsigned (§5.5.1) --------------------------------------------------
    if etype in (Concatenation, Replication, StreamingConcatenation):
        if cache is not None:
            cache[expr] = False
        return False

    # -- FunctionCall: $signed → True, a user function → its own declared
    # return signedness, else False -------------------------------------
    if etype is FunctionCall:
        name = expr.name.lower()
        if name == "$signed":
            result = True
        elif name == "$unsigned":
            result = False
        elif name == "$__2state" and expr.arguments:
            result = _expr_signed(expr.arguments[0], ctx, cache)
        elif name in INTEGER_SYSTEM_FUNCTIONS:
            result = True
        else:
            func = ctx._functions.get(expr.name)
            # A user function call's own signedness is its declared return
            # type's signedness (e.g. `function signed [15:0] fn(...)`),
            # NOT unconditionally False -- confirmed against Icarus for
            # `(fn_sub16s(a2[11:10], a7) | $signed(a3))` with `fn_sub16s`
            # declared `function signed [15:0] fn_sub16s(...)`: treating
            # the call as unsigned corrupted the `|`'s own combined-
            # signedness decision (both operands are genuinely signed
            # here), in turn wrongly forcing `$signed(a3)` to zero- rather
            # than sign-extend an entirely-x `a3`.
            result = func is not None and func.signed
        if cache is not None:
            cache[expr] = result
        return result

    # -- All other expression types (Mintypmax, StringLiteral, etc.) → unsigned
    if cache is not None:
        cache[expr] = False
    return False


def _eval_signed_cmp(op: str, left: Value, right: Value) -> Value:
    """Signed relational comparison, interpreting values as two's-complement."""
    if left.mask or right.mask:
        return Value.x(1)
    a = left.as_signed()
    b = right.as_signed()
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


def _eval_signed_divmod(op: str, left: Value, right: Value) -> Value:
    """Signed division or modulus, interpreting values as two's-complement.

    Verilog (like C) truncates toward zero: `const_div`/`const_mod`, exact
    at any width (`int(a / b)` divided in floating point, so a quotient over
    2**53 lost its low bits).
    """
    if left.mask or right.mask:
        return Value.x(left.width)
    if right.val == 0:
        return Value.x(left.width)
    a = left.as_signed()
    b = right.as_signed()
    w = max(left.width, right.width)
    if op == "/":
        return Value(const_div(a, b) or 0, width=w)
    if op == "%":
        return Value(const_mod(a, b) or 0, width=w)
    raise ValueError(f"Unknown div/mod operator: {op!r}")


def _eval_signed_pow(left: Value, right: Value) -> Value:
    """Signed power, interpreting both operands as two's-complement.

    Result width is the BASE's own width (IEEE 1364-2005 Table 5-22's
    `L(i)` rule for `**`, mirroring the unsigned `Value.__pow__`) --
    `left` has already been resized by the caller to whatever width is
    actually needed before this runs. See `_verilog_pow` (`sim/value.py`)
    for the Table 5-6 negative-base/negative-exponent special-value
    rules this delegates to.
    """
    w = left.width
    if left.mask or right.mask:
        return Value.x(w)
    result = _verilog_pow(left.as_signed(), right.as_signed(), w)
    return Value.x(w) if result is None else Value(result, width=w)


# ── Binary operator dispatch ──────────────────────────────────────────


def _eval_binary_op(op: str, left: Value, right: Value) -> Value:
    """Evaluate a binary operator on two Values."""

    # Arithmetic
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        return left // right
    if op == "%":
        return left % right
    if op == "**":
        return left**right

    # Bitwise
    if op == "&":
        return left & right
    if op == "|":
        return left | right
    if op == "^":
        return left ^ right
    if op == "~^" or op == "^~":
        return ~(left ^ right)

    # Shift
    if op == "<<":
        return left << right
    if op == ">>":
        return left >> right
    if op == "<<<":
        return left << right  # arithmetic shift left = logical shift left
    if op == ">>>":
        # Arithmetic shift right (sign-extend). Only genuinely undetermined
        # bits become x (IEEE 1364/1800 semantics) -- not "any x in the
        # source -> entire result is x". Extending left to (width+shift)
        # bits sign-fills the top bits with correct x propagation from the
        # sign bit; a plain logical shift of that then reproduces
        # arithmetic-shift-right.
        if isinstance(right, Value):
            if right.mask:
                return Value.x(left.width)
            shift = right.val
        else:
            shift = right
        width = left.width
        if width == 0:
            return Value(0, width=0)
        if shift >= width:
            # Entire result is the sign bit (bit width-1) replicated -- avoid
            # constructing a `width + shift`-bit intermediate value, which
            # can raise OverflowError (CPython caps huge int shifts) when
            # `shift` comes from a wide self-determined operand.
            if (left.mask >> (width - 1)) & 1:
                return Value.z(width) if (left.val >> (width - 1)) & 1 else Value.x(width)  # (a z sign: z)
            if (left.val >> (width - 1)) & 1:
                return Value((1 << width) - 1, width=width)
            return Value(0, width=width)
        extended = left.sign_extend(width + shift)
        return (extended >> shift).resize(width)

    # Comparison — returns 1-bit Value
    if op == "==":
        return left.eq(right)
    if op == "!=":
        return left.ne(right)
    if op == "<":
        return left.lt(right)
    if op == "<=":
        return left.le(right)
    if op == ">":
        return left.gt(right)
    if op == ">=":
        return left.ge(right)

    # Case equality
    if op == "===":
        return left.case_eq(right)
    if op == "!==":
        return left.case_ne(right)

    # Logical
    if op == "&&":
        return left.logical_and(right)
    if op == "||":
        return left.logical_or(right)

    raise ValueError(f"Unknown binary operator: {op!r}")


# ── Unary operator dispatch ───────────────────────────────────────────


def _eval_unary_op(op: str, operand: Value) -> Value:
    """Evaluate a unary operator on a Value."""

    if op == "~":
        return ~operand
    if op == "!":
        return operand.logical_not()
    if op == "-":
        return -operand
    if op == "+":
        return operand

    # Reduction operators
    if op == "&":
        return operand.reduce_and()
    if op == "|":
        return operand.reduce_or()
    if op == "^":
        return operand.reduce_xor()
    if op == "~&":
        return operand.reduce_nand()
    if op == "~|":
        return operand.reduce_nor()
    if op == "~^" or op == "^~":
        return operand.reduce_xnor()

    raise ValueError(f"Unknown unary operator: {op!r}")


# ── Helpers ───────────────────────────────────────────────────────────


def _merge_xz(a: Value, b: Value) -> Value:
    """`merge_xz` (a ternary with an x/z condition)."""
    return merge_xz(a, b)


# Variable kinds that are signed by default, with their implicit widths.
_SIGNED_KIND_WIDTHS = {"integer": 32, "int": 32, "shortint": 16, "longint": 64, "byte": 8}


def evaluate_constant(
    expr: Expression,
    width: int,
    params: Mapping[str, object],
    signed: Collection[str] = (),
    functions: Iterable[object] = (),
    memories: Mapping[str, tuple[int, int, bool]] | None = None,
) -> Value | None:
    """Evaluate a declaration initializer (``reg [99:0] w = {4'ha, 96'h1};``)
    at *width*, with integer (or 4-state ``Value``) parameters in scope (the
    4-state ones in *signed* signed), the user *functions* callable and
    *memories* (``{name: (depth, width, signed)}``, all x) in scope; None if it can't be
    evaluated. The vm/compiled engines' own initializer folding only knows a
    few shapes (literals, unary/binary +/-) -- anything else, e.g. a
    concatenation, used to be silently dropped, leaving the signal x."""
    # (At least 32 bits, and wide enough for the value: at 32 a wide parameter
    # lost its upper bits, `reg [73:0] x = X;` on vm, vm-fast and compiled.)
    ctx = EvalContext(
        {
            n: v if isinstance(v, Value) else Value(v, width=max(32, abs(v).bit_length() + (v < 0)))
            for n, v in params.items()
            if isinstance(v, (int, Value))
        }
    )
    for name in signed:
        ctx._signal_signed[name] = True
    for name, (depth, mem_width, mem_signed) in (memories or {}).items():
        ctx._memories[name] = ([Value.x(mem_width) for _ in range(depth)], mem_width)
        ctx._memory_names.add(name)
        if mem_signed:
            ctx._signal_signed[name] = True
    evaluator = ExpressionEvaluator()
    if functions:
        # (A constant function of an x argument read x: `localparam p =
        # f(8'bx0z00111);` with no executor to run `f`; ivtest implicit_cast9.)
        from .executor import StatementExecutor  # noqa: PLC0415 (executor imports this module)

        executor = StatementExecutor(evaluator)
        for func in functions:
            executor._function_map[func.name] = func  # type: ignore[attr-defined]
            ctx._functions[func.name] = func  # (its return width and signedness)
    try:
        value = evaluator.eval(expr, ctx, width=width)
    except Exception:  # noqa: BLE001 -- not a constant expression
        return None
    return value if value.width == width else value.resize(width)


def _value_text(v: Value) -> str:
    """A string-valued argument as text: its bytes MSB first, without the
    leading zero bytes of a wider register."""
    width = max(v.width, 1)
    data = (v.val & ~v.mask).to_bytes((width + 7) // 8, "big")
    return data.lstrip(b"\0").decode("latin-1")


def _scan_warning(call: FunctionCall, warning: str) -> None:
    """Log Icarus's warning for a ``%u``/``%z`` the input ran out in."""
    if warning:
        loc = call.loc
        where = f"{loc.file}:{loc.line}: " if loc is not None and loc.file and loc.line else ""
        logging.getLogger(__name__).warning("%s%s() %s", where, call.name, warning)


def _string_arg(expr: Expression, value: Value) -> str:
    """A file name, mode or format argument: a literal's text, or a register's."""
    return expr.value if isinstance(expr, StringLiteral) else _value_text(value)


def _is_lvalue(expr: Expression) -> bool:
    return isinstance(expr, (Identifier, BitSelect, RangeSelect, PartSelect, Concatenation))
