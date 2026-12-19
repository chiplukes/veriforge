"""Process-block and continuous-assign compilation mixin for CythonCodegen.

Contains _compile_continuous_assigns and all its helpers, plus
_compile_initial_blocks and _compile_always_blocks.
CythonCodegen inherits from _ProcessCompilerMixin.
"""

from __future__ import annotations

from itertools import pairwise
from typing import TYPE_CHECKING

from veriforge._env import get_env
from veriforge.model.assignments import ContinuousAssign
from veriforge.model.base import VerilogNode
from veriforge.semantics import calls_user_function, comb_function_reads, for_loop_only_indices, has_impure_call
from veriforge.model.expressions import (
    AssignmentPattern,
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    PartSelect,
    RangeSelect,
    StringLiteral,
    TernaryOp,
)
from veriforge.model.statements import (
    CaseStatement,
    DelayControl,
    DisableStatement,
    EventControl,
    EventTrigger,
    ForeverLoop,
    ForLoop,
    IfStatement,
    RepeatLoop,
    SensitivityEdge,
    SeqBlock,
    SystemTaskCall,
    WaitStatement,
    WhileLoop,
)
from veriforge.sim.event_queue import add_edge
from veriforge.sim.z_values import isolate_operators
from veriforge.sim.compiled._codegen_utils import (
    _WORD_BITS,
    _cy_lit,
    _const_int,
)

if TYPE_CHECKING:
    from veriforge.model.design import Module


class _ProcessCompilerMixin:
    """Mixin providing continuous-assign and process-block compilation for CythonCodegen."""

    __slots__ = ()

    def _lhs_signal_names(self, lhs: Expression) -> list[str] | None:
        """Base signal names a continuous-assign LHS writes, or ``None`` if
        the LHS has any shape this doesn't recognize."""
        if isinstance(lhs, Identifier):
            name = lhs.name
            if lhs.hierarchy:
                name = ".".join(lhs.hierarchy) + "." + name
            return [name]
        if isinstance(lhs, (BitSelect, RangeSelect, PartSelect)):
            return self._lhs_signal_names(lhs.target)
        if isinstance(lhs, Concatenation):
            names: list[str] = []
            for part in lhs.parts:
                sub = self._lhs_signal_names(part)
                if sub is None:
                    return None
                names.extend(sub)
            return names
        return None

    def _cont_assign_is_idempotent(self, assign: ContinuousAssign) -> bool:
        """Whether running a process compiled from *assign* again on
        unchanged inputs is a no-op (writes nothing, marks nothing dirty).

        A conservative allowlist on the IR -- anything not positively
        recognized is treated as non-idempotent:
        - the LHS writes only plain signals (memory targets toggle their
          marker signal on every write, so a rerun isn't a no-op);
        - the RHS calls no user function (those write their own internal
          signals) and no stateful/time system function.
        Signal writes in continuous-assign bodies are change-guarded (they
        only write, and only mark dirty, when the value differs), so with
        these conditions a rerun recomputes the same values and does nothing.
        """
        names = self._lhs_signal_names(assign.lhs)
        if not names:
            return False
        for name in names:
            if name in self._mem_map or self._signal_map.get(name) is None:
                return False
        return not has_impure_call(assign.rhs)

    def _cont_assign_is_rerun_pure(self, assign: ContinuousAssign, sensitivity: set[int]) -> bool:
        """Whether processes compiled from *assign* may skip a rerun when none
        of their inputs changed since they last ran (the queue delta engine's
        redundant-rerun elimination -- see
        notes/plans/work_queue_delta_engine.md): idempotent, with a non-empty
        sensitivity set (an empty one means the process runs every iteration
        by design, so its schedule is kept exact)."""
        return bool(sensitivity) and self._cont_assign_is_idempotent(assign)

    def _compile_continuous_assigns(self, module: Module) -> None:
        import sys
        import time

        self._impure_cont_words = []  # (see _guard_impure_cont)

        _profile = get_env("CODEGEN_PROFILE")
        if _profile:
            try:
                import resource as _resource

                def _rss_mb() -> float:
                    # ru_maxrss is in KB on Linux, bytes on macOS
                    ru = _resource.getrusage(_resource.RUSAGE_SELF)
                    return ru.ru_maxrss / 1024  # → MB on Linux
            except ImportError:

                def _rss_mb() -> float:
                    try:
                        with open("/proc/self/status") as _f:
                            for _line in _f:
                                if _line.startswith("VmRSS:"):
                                    return int(_line.split()[1]) / 1024
                    except OSError:
                        pass
                    return 0.0

            _total = len(module.continuous_assigns)
            _t0 = time.monotonic()
            _interval = max(1, _total // 200)  # ~200 checkpoints
            print(
                f"[codegen-profile] _compile_continuous_assigns: {_total} assigns, "
                f"{self._n_sigs} signals, RSS={_rss_mb():.0f} MB",
                file=sys.stderr,
                flush=True,
            )

        # (first process index, rerun-pure) per assign; every process an
        # assign compiles to is appended within its own loop iteration below.
        # (first process index, rerun-pure, constant driver) per assign; every
        # process an assign compiles to is appended within its own loop
        # iteration below.
        purity_marks: list[tuple[int, bool, bool]] = []
        boot_only: list[tuple[int, bool]] = []
        for _ca_idx, assign in enumerate(module.continuous_assigns):
            sensitivity: set[int] = set()
            self._walk_signals(assign.rhs, sensitivity)
            idempotent = self._cont_assign_is_idempotent(assign)
            purity_marks.append(
                (len(self._processes), idempotent and bool(sensitivity), idempotent and not sensitivity)
            )
            boot_only.append((len(self._processes), not sensitivity and _reads_nothing(assign.rhs)))

            if _profile and _ca_idx % _interval == 0:
                _text_bytes = sum(sum(len(l) for l in lines) for _, lines in self._processes)
                print(
                    f"[codegen-profile]   assign {_ca_idx:5d}/{_total}"
                    f"  procs={len(self._processes)}"
                    f"  text={_text_bytes // 1024}KB"
                    f"  RSS={_rss_mb():.0f}MB"
                    f"  t={time.monotonic() - _t0:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )

            # One temporaries scope per assign, for every process it compiles to:
            # an index, select base or RHS emitted anywhere below has one. (An
            # attempt that gives up after emitting leaves its temporaries; they
            # are computed but unused, and the shared node cache hands a hoisted
            # call to the attempt that succeeds instead of calling it again.)
            first = len(self._processes)
            with self._fresh_expression_scope() as pending:
                self._compile_continuous_assign(assign, sensitivity)
            self._prepend_process_setup(first, pending)
            if calls_user_function(assign.rhs) and not any(
                isinstance(node, Identifier) and node.name in self._mem_map for node in assign.rhs.walk()
            ):
                self._guard_impure_cont(first, sensitivity)

        purity_marks.append((len(self._processes), False, False))  # end sentinel
        for (start, pure, const), (end, _p, _c) in pairwise(purity_marks):
            if pure:
                self._pure_conts.update(range(start, end))
            if const:
                self._const_conts.update(range(start, end))
        boot_only.append((len(self._processes), False))
        for (start, once), (end, _o) in pairwise(boot_only):
            if once:
                self._boot_only_conts.update(range(start, end))

        if _profile:
            _text_bytes = sum(sum(len(l) for l in lines) for _, lines in self._processes)
            print(
                f"[codegen-profile] _compile_continuous_assigns DONE:"
                f"  procs={len(self._processes)}"
                f"  text={_text_bytes // 1024}KB"
                f"  RSS={_rss_mb():.0f}MB"
                f"  t={time.monotonic() - _t0:.1f}s",
                file=sys.stderr,
                flush=True,
            )

    def _compile_continuous_assign(self, assign, sensitivity: set[int]) -> None:  # noqa: PLR0911, PLR0912, PLR0915
        """Compile one continuous assign into `self._processes` (inside its
        temporaries scope; see `_compile_continuous_assigns`)."""
        # Concatenation LHS: assign {hi, lo} = x ΓåÆ decompose into multiple simple assigns
        if isinstance(assign.lhs, Concatenation):
            self._compile_concat_cont_assign(assign, sensitivity)
            return

        # BitSelect LHS: assign out[idx] = rhs ΓåÆ read-modify-write one bit
        if isinstance(assign.lhs, BitSelect) and (
            isinstance(assign.lhs.target, Identifier)
            or (isinstance(assign.lhs.target, BitSelect) and isinstance(assign.lhs.target.target, Identifier))
        ):
            self._compile_bitselect_cont_assign(assign, sensitivity)
            return

        # RangeSelect LHS: assign out[msb:lsb] = rhs ΓåÆ read-modify-write bit range
        if isinstance(assign.lhs, RangeSelect) and (
            isinstance(assign.lhs.target, Identifier)
            or (isinstance(assign.lhs.target, BitSelect) and isinstance(assign.lhs.target.target, Identifier))
        ):
            self._compile_rangeselect_cont_assign(assign, sensitivity)
            return

        # PartSelect LHS: assign out[base +: width] = rhs → reuse range-write lowering
        if isinstance(assign.lhs, PartSelect) and (
            isinstance(assign.lhs.target, Identifier)
            or (isinstance(assign.lhs.target, BitSelect) and isinstance(assign.lhs.target.target, Identifier))
        ):
            self._compile_partselect_cont_assign(assign, sensitivity)
            return

        if self._compile_struct_field_cont_assign(assign, sensitivity):
            return

        # Whole-array LHS (2-D packed array assigned as a single flat
        # vector, e.g. `assign dout = din;`): `assign.lhs.name` isn't
        # in `_signal_map` at all (it's a memory), so the plain-
        # Identifier fallback below used to see `lhs_sid is None` and
        # silently skip the assignment entirely -- no process was
        # ever generated for it, leaving the destination stuck at its
        # default X forever. The depth is known at compile time, so
        # synthesize the equivalent `{dout[depth-1], ..., dout[0]} =
        # rhs` (highest Verilog index first, matching standard
        # packed-array bit layout) and reuse the existing
        # Concatenation-LHS compiler rather than duplicating it.
        if isinstance(assign.lhs, Identifier):
            mem_id = self._mem_map.get(assign.lhs.name)
            if mem_id is not None:
                _elem_w, depth = self._mem_info[mem_id]
                # Bare-Identifier-to-bare-Identifier memory copy of
                # matching shape (typically a hierarchy-flattened
                # whole-array PORT CONNECTION, e.g. `.imd_val_q_i
                # (imd_val_q_full)`): use a direct per-INDEX copy, not
                # the highest-Verilog-index-first Concatenation
                # synthesis just below. That reversal is only valid
                # SV semantics for a genuine 2-D PACKED array
                # reinterpreted as a flat bit vector -- for a plain
                # UNPACKED array (this case) it silently swaps element
                # order whenever the copy's own index numbering
                # doesn't happen to match that packed convention.
                # Confirmed wrong against the real `ibex_ex_block`/
                # `ibex_alu` RTL bridging an ascending-declared
                # `imd_val_q_i[2]` input port between hierarchy
                # levels: index 0 and index 1 arrived swapped.
                if isinstance(assign.rhs, Identifier):
                    rhs_mid = self._mem_map.get(assign.rhs.name)
                    if (
                        rhs_mid is not None
                        and self._mem_info[rhs_mid] == (_elem_w, depth)
                        and self._memory_layout_matches(mem_id, rhs_mid)
                    ):
                        marker_sid = self._mem_marker_sigs[mem_id]
                        lines = self._emit_whole_mem_copy_lines(
                            mem_id, rhs_mid, marker_sid=marker_sid, indent=1, is_nba=False
                        )
                        self._processes.append((sensitivity, lines))
                        return
                # `arr = cond ? mem_a : mem_b;` whole-memory LHS with a
                # TernaryOp RHS whose branches are themselves
                # matching-shape memories (e.g. a bypass mux, `assign
                # m_axis_tdata = bypass ? s_axis_tdata :
                # merged_tdata_wide;`): the generic Concatenation-of-
                # BitSelects fallback further below only produces
                # correct per-element extraction when the WHOLE RHS
                # resolves to a single signal slice via
                # `_resolve_signal_slice_source`, which a `TernaryOp`
                # never does -- it silently fell back to squeezing the
                # entire >64-bit ternary through the scalar-only
                # `_emit_expr`, producing garbage for nearly every
                # element. Confirmed wrong against the real
                # `axis_dg_merge.sv` RTL. See
                # `_emit_whole_mem_ternary_lines` (_wide_emitter.py)
                # for the fix.
                if isinstance(assign.rhs, TernaryOp):
                    true_mid = (
                        self._mem_map.get(assign.rhs.true_expr.name)
                        if isinstance(assign.rhs.true_expr, Identifier)
                        else None
                    )
                    false_mid = (
                        self._mem_map.get(assign.rhs.false_expr.name)
                        if isinstance(assign.rhs.false_expr, Identifier)
                        else None
                    )
                    if (
                        true_mid is not None
                        and false_mid is not None
                        and self._mem_info[true_mid] == (_elem_w, depth)
                        and self._mem_info[false_mid] == (_elem_w, depth)
                        and self._memory_layout_matches(mem_id, true_mid)
                        and self._memory_layout_matches(mem_id, false_mid)
                    ):
                        marker_sid = self._mem_marker_sigs[mem_id]
                        cond_expr = self._emit_expr(assign.rhs.condition, 1)
                        lines = self._emit_whole_mem_ternary_lines(
                            mem_id,
                            cond_expr,
                            true_mid,
                            false_mid,
                            marker_sid=marker_sid,
                            indent=1,
                            is_nba=False,
                        )
                        self._processes.append((sensitivity, lines))
                        return
                # `arr = '{a, b, ...};` (unkeyed positional assignment
                # pattern) whole-memory LHS: reuse `_emit_lhs_write`'s
                # own item-by-item AssignmentPattern branch instead of
                # the Concatenation-reversal synthesis below, for
                # exactly the reasons documented on that branch --
                # confirmed wrong for the real `ibex_ex_block` RTL,
                # `assign alu_imd_val_q = '{imd_val_q_i[0][31:0],
                # imd_val_q_i[1][31:0]};`.
                if (
                    isinstance(assign.rhs, AssignmentPattern)
                    and assign.rhs.positional
                    and not assign.rhs.named_pairs
                    and len(assign.rhs.positional) == depth
                ):
                    lines = self._emit_lhs_write(assign.lhs, assign.rhs, indent=1, is_nba=False)
                    self._processes.append((sensitivity, lines))
                    return
                lhs_parts = [
                    BitSelect(target=Identifier(assign.lhs.name), index=Literal(idx))
                    for idx in range(depth - 1, -1, -1)
                ]
                rhs = assign.rhs
                if isinstance(rhs, Identifier) and self._mem_map.get(rhs.name) is not None:
                    # RHS is *also* a bare whole-array reference
                    # (`assign dout = din;`): rewrite it the same way
                    # too, into a Concatenation of its own elements,
                    # rather than leaving a raw memory Identifier for
                    # the per-part slice extraction below to trip
                    # over (`_emit_expr`'s Identifier case has no
                    # memory-reference handling -- it silently
                    # returns "0"). Concatenation expressions are
                    # already well-supported throughout this file.
                    rhs = Concatenation(
                        parts=[
                            BitSelect(target=Identifier(rhs.name), index=Literal(idx))
                            for idx in range(depth - 1, -1, -1)
                        ]
                    )
                synthetic = ContinuousAssign(lhs=Concatenation(parts=lhs_parts), rhs=rhs)
                self._compile_concat_cont_assign(synthetic, sensitivity)
                return

        lhs_sid = self._signal_map.get(assign.lhs.name) if isinstance(assign.lhs, Identifier) else None
        if lhs_sid is None:
            return  # skip unsupported LHS
        lhs_w = self._signal_widths[lhs_sid]
        if lhs_sid in self._z_sids and self._resolve_struct_access(assign.lhs.name) is None:
            lines = self._emit_z_store_lines(lhs_sid, assign.rhs, 1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return

        if isinstance(assign.lhs, Identifier) and isinstance(assign.rhs, Identifier):
            rhs_name = assign.rhs.name
            if assign.rhs.hierarchy:
                rhs_name = ".".join(assign.rhs.hierarchy) + "." + rhs_name
            struct_info = self._resolve_struct_access(rhs_name)
            if struct_info is not None:
                base_sid, offset, field_width = struct_info
                lines = [f"    _whole_assign_slice_width_signal(c, {lhs_sid}, {base_sid}, {offset}, {field_width})"]
                self._processes.append((sensitivity, lines))
                return

        if isinstance(assign.lhs, Identifier) and isinstance(assign.rhs, BitSelect):
            target = assign.rhs.target
            if isinstance(target, Identifier):
                rhs_name = self._identifier_name(target)
                rhs_mid = self._mem_map.get(rhs_name)
                if rhs_mid is not None:
                    rhs_elem_w, _depth = self._mem_info[rhs_mid]
                    # (This copy zero-extends; a signed memory's word
                    # into a wider net takes the general sign-extending path.)
                    sign_extends = rhs_elem_w < lhs_w and rhs_name in self._signed_memories
                    if (
                        (lhs_w > _WORD_BITS or rhs_elem_w > _WORD_BITS)
                        and self._resolve_memory_element_expr(assign.rhs) is not None
                        and not sign_extends
                    ):
                        # (Bounds-checked: an out-of-range/x address reads
                        # the x spare slot; it read past the array.) The
                        # index is emitted only here, with ternaries hoisted:
                        # it used to be emitted for every memory read, inline,
                        # and a 16-way `select` in the index (3x per level)
                        # used 27 GB.
                        with self._fresh_expression_scope() as pending:
                            mem_access = self._resolve_memory_element_access(assign.rhs)
                        assert mem_access is not None
                        et_lines = [f"    {t}" for t in pending]
                        idx = mem_access[1]
                        lines = [*et_lines, f"    _whole_assign_mem_elem_{rhs_mid}(c, {lhs_sid}, ({idx}))"]
                        self._processes.append((sensitivity, lines))
                        return

        if isinstance(assign.lhs, Identifier):
            lines = self._emit_signed_literal_xor_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return
            lines = self._emit_signed_identifier_xor_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return
            lines = self._emit_signed_binop_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return
            lines = self._emit_signed_signal_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return
            lines = self._emit_wide_const_signal_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return

        if isinstance(assign.lhs, Identifier) and isinstance(assign.rhs, RangeSelect):
            target = assign.rhs.target
            if (
                isinstance(target, Identifier)
                and isinstance(assign.rhs.msb, Literal)
                and isinstance(assign.rhs.lsb, Literal)
            ):
                rhs_sid = self._signal_map.get(target.name)
                if rhs_sid is not None:
                    sig_base = self._signal_bases.get(target.name, 0)
                    rhs_msb = int(assign.rhs.msb.value) - sig_base
                    rhs_lsb = int(assign.rhs.lsb.value) - sig_base
                    if rhs_lsb >= 0 and (
                        lhs_w > _WORD_BITS or self._signal_widths[rhs_sid] > _WORD_BITS or rhs_msb >= _WORD_BITS
                    ):
                        sel_w = rhs_msb - rhs_lsb + 1
                        lines = [f"    _whole_assign_slice_const_signal(c, {lhs_sid}, {rhs_sid}, {rhs_lsb}, {sel_w})"]
                        self._processes.append((sensitivity, lines))
                        return
                target_name = target.name
                if target.hierarchy:
                    target_name = ".".join(target.hierarchy) + "." + target_name
                struct_info = self._resolve_struct_access(target_name)
                if struct_info is not None:
                    base_sid, offset, _field_width = struct_info
                    sig_base = self._signal_bases.get(target_name, 0)
                    rhs_msb = int(assign.rhs.msb.value) - sig_base
                    rhs_lsb = int(assign.rhs.lsb.value) - sig_base
                    if rhs_lsb >= 0:
                        sel_w = rhs_msb - rhs_lsb + 1
                        lines = [
                            f"    _whole_assign_slice_width_signal(c, {lhs_sid}, {base_sid}, {offset + rhs_lsb}, {sel_w})"
                        ]
                        self._processes.append((sensitivity, lines))
                        return

        if isinstance(assign.lhs, Identifier) and isinstance(assign.rhs, PartSelect):
            target = assign.rhs.target
            if isinstance(target, Identifier):
                rhs_sid = self._signal_map.get(target.name)
                part_w = _const_int(assign.rhs.width, self._param_env)
                if (
                    rhs_sid is not None
                    and part_w is not None
                    and (lhs_w > _WORD_BITS or self._signal_widths[rhs_sid] > _WORD_BITS or part_w > _WORD_BITS)
                ):
                    sig_base = self._signal_bases.get(target.name, 0)
                    base_expr = self._emit_select_base(assign.rhs.base)  # (x/z base: _X_INDEX, reads x)
                    if assign.rhs.direction == "+:":
                        lsb_expr = f"(({base_expr}) - {sig_base})"
                    elif assign.rhs.direction == "-:":
                        lsb_expr = f"(({base_expr}) - {part_w - 1} - {sig_base})"
                    else:
                        lsb_expr = None
                    if lsb_expr is not None:
                        lines = [f"    _whole_assign_slice_const_signal(c, {lhs_sid}, {rhs_sid}, {lsb_expr}, {part_w})"]
                        self._processes.append((sensitivity, lines))
                        return
                target_name = target.name
                if target.hierarchy:
                    target_name = ".".join(target.hierarchy) + "." + target_name
                struct_info = self._resolve_struct_access(target_name)
                if struct_info is not None:
                    base_sid, offset, _field_width = struct_info
                    part_w_expr = (
                        str(part_w)
                        if part_w is not None
                        else self._emit_expr(assign.rhs.width, self._expr_width(assign.rhs.width))
                    )
                    base_expr = self._emit_select_base(assign.rhs.base)  # (x/z base: _X_INDEX, reads x)
                    if assign.rhs.direction == "+:":
                        lsb_expr = f"{offset} + ({base_expr})"
                    elif part_w is not None:
                        lsb_expr = f"{offset} + ({base_expr}) - {part_w - 1}"
                    else:
                        lsb_expr = f"{offset} + ({base_expr}) - ({part_w_expr}) + 1"
                    lines = [
                        f"    _whole_assign_slice_width_signal(c, {lhs_sid}, {base_sid}, {lsb_expr}, {part_w_expr})"
                    ]
                    self._processes.append((sensitivity, lines))
                    return

        if isinstance(assign.lhs, Identifier) and isinstance(assign.rhs, Concatenation):
            # (In a scope of its own, kept only if used: its hoisted calls,
            # left in the assign's scope when not, ran besides the ones the
            # emitter used -- `{f(0), f(0)}` called `f` four times; concat4.)
            with self._fresh_expression_scope() as flat_pending:
                flat_parts = self._flatten_concat_identifier_parts(assign.rhs)
            if flat_parts is not None:
                total_width = sum(width for _, width, _, _ in flat_parts)
                if total_width > _WORD_BITS or lhs_w > _WORD_BITS:
                    if self._et_pending is not None:
                        self._et_pending.extend(flat_pending)
                    self._processes.append((sensitivity, self._emit_flat_concat_whole_assign(lhs_sid, flat_parts)))
                    return

        if (
            isinstance(assign.lhs, Identifier)
            and isinstance(assign.rhs, BinaryOp)
            and isinstance(assign.rhs.left, Concatenation)
            and isinstance(assign.rhs.right, Literal)
            and assign.rhs.op in {"<<", ">>"}
        ):
            lines = self._emit_wide_flat_concat_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return

        if (
            isinstance(assign.lhs, Identifier)
            and isinstance(assign.rhs, BinaryOp)
            and isinstance(assign.rhs.left, TernaryOp)
            and isinstance(assign.rhs.left.condition, Identifier)
            and isinstance(assign.rhs.left.true_expr, Identifier)
            and isinstance(assign.rhs.left.false_expr, Identifier)
            and isinstance(assign.rhs.right, Literal)
            and assign.rhs.op in {"<<", ">>"}
        ):
            lines = self._emit_wide_ternary_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return

        # Fast path: signal-to-signal copy (no scratch needed)
        if isinstance(assign.lhs, Identifier):
            lines = self._emit_wide_signal_copy_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return

        # Multiply-shift matchers must precede the recursive emitter (double-width semantics)
        if isinstance(assign.lhs, Identifier) and isinstance(assign.rhs, BinaryOp):
            lines = self._emit_wide_signal_binop_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return
            lines = self._emit_wide_mul_const_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return
            # ! (logical NOT) before shift — not handled by recursive emitter
            lines = self._emit_wide_lnot_shift_lines(lhs_sid, assign.rhs, indent=1, is_nba=False)
            if lines is not None:
                self._processes.append((sensitivity, lines))
                return

        lines = self._emit_wide_lhs_write_new(lhs_sid, assign.rhs, indent=1, is_nba=False)
        if lines is not None:
            self._processes.append((sensitivity, lines))
            return

        lines = self._emit_wide_py_bits_lines(lhs_sid, assign.rhs, eval_width=lhs_w, indent=1, is_nba=False)
        if lines is not None:
            self._processes.append((sensitivity, lines))
            return

        # Neither wide emitter (the recursive scratch emitter, nor the
        # Python-bignum fallback) could handle this RHS -- the code
        # below is a LAST-RESORT narrow-scalar path that only ever
        # writes `c.val[lhs_sid]`/`c.mask[lhs_sid]`, which is correct
        # ONLY when `lhs_w <= _WORD_BITS` (those ARE the signal's real
        # storage for a narrow destination). For a >64-bit destination,
        # the real storage is `c.wide_val`/`c.wide_offset`, which this
        # path never touches -- so the assignment would silently
        # compile to code that writes nowhere the signal is actually
        # read from, leaving it stuck at its reset value forever with
        # no error. Found via the `**` (power) operator, which has
        # never had wide-emitter support (confirmed by direct tracing:
        # both calls above return None for it) -- but this guard is
        # deliberately general, not `**`-specific, since the same
        # silent-no-op would hit ANY future RHS shape neither wide
        # emitter learns to handle. Fail loudly instead.
        if lhs_w > _WORD_BITS:
            lhs_name = assign.lhs.name if isinstance(assign.lhs, Identifier) else "<expr>"
            raise NotImplementedError(
                f"Compiled engine: continuous assignment to '{lhs_name}' ({lhs_w} bits) "
                f"has an RHS shape not yet supported for a destination wider than "
                f"{_WORD_BITS} bits. Use engine='vm' or engine='reference' for this design, "
                f"or simplify the expression."
            )

        with self._fresh_expression_scope() as pending:
            rhs_val = self._emit_expr(assign.rhs, lhs_w)
            # Build per-expression mask that tracks x/z through ternaries correctly
            mask_expr = self._emit_mask_expr(assign.rhs, lhs_w)
        et_lines = [f"    {t}" for t in pending]

        rhs_w = self._expr_width(assign.rhs)
        if isinstance(assign.rhs, Identifier) and self._expr_signed(assign.rhs) and lhs_w > rhs_w:
            v_line = f"    cdef long long v = _sign_ext({rhs_val}, {rhs_w}) & wmask({lhs_w})"
        else:
            v_line = f"    cdef long long v = ({rhs_val}) & wmask({lhs_w})"

        lines = [
            *et_lines,
            v_line,
            # (The mask used to be stored unmasked: `wire [0:0] w = r8`
            # kept r8's upper x bits, visible wherever w was extended.)
            f"    cdef long long m = ({mask_expr}) & wmask({lhs_w})",
            "    v = v & ~m",
            f"    if v != c.val[{lhs_sid}] or m != c.mask[{lhs_sid}]:",
            f"        c.val[{lhs_sid}] = v",
            f"        c.mask[{lhs_sid}] = m",
            f"        mark_dirty(c, {lhs_sid})",
        ]
        self._processes.append((sensitivity, lines))

    def _guard_impure_cont(self, first: int, sensitivity: set[int]) -> None:
        """Make each process appended from index *first* on -- of a continuous
        assign calling a user function -- return at once when its operands
        (*sensitivity*) hold the values of its last run, kept in the
        context's `imp{k}`/`imp{k}_seen` fields (`_impure_cont_words`). Such
        an assign runs once per change of an operand, as in Icarus and on
        reference/vm: the settling passes and the first boot ran it again,
        repeating the function's side effects (ivtest concat4, br948)."""
        slots: list[tuple[str, str]] = []
        for sid in sorted(sensitivity):
            width = self._signal_widths[sid]
            if width > _WORD_BITS:
                for i in range((width + _WORD_BITS - 1) // _WORD_BITS):
                    slots.append(
                        (f"c.wide_val[c.wide_offset[{sid}] + {i}]", f"c.wide_mask[c.wide_offset[{sid}] + {i}]")
                    )
            else:
                slots.append((f"<unsigned long long>c.val[{sid}]", f"<unsigned long long>c.mask[{sid}]"))
        for i in range(first, len(self._processes)):
            k = len(self._impure_cont_words)
            self._impure_cont_words.append(max(2 * len(slots), 1))
            same = " and ".join(
                f"c.imp{k}[{2 * j}] == {v} and c.imp{k}[{2 * j + 1}] == {m}" for j, (v, m) in enumerate(slots)
            )
            guard = [
                f"    if c.imp{k}_seen{' and ' + same if same else ''}:",
                "        return",
                f"    c.imp{k}_seen = 1",
                *(
                    line
                    for j, (v, m) in enumerate(slots)
                    for line in (f"    c.imp{k}[{2 * j}] = {v}", f"    c.imp{k}[{2 * j + 1}] = {m}")
                ),
            ]
            sens, lines = self._processes[i]
            self._processes[i] = (sens, [*guard, *lines])

    def _prepend_process_setup(self, first: int, pending: list[str]) -> None:
        """Put the temporaries' lines *pending* first in each process appended from index *first* on."""
        if not pending:
            return
        setup = [f"    {line}" for line in pending]
        for i in range(first, len(self._processes)):
            sensitivity, lines = self._processes[i]
            self._processes[i] = (sensitivity, [*setup, *lines])

    def _compile_struct_field_cont_assign(self, assign, sensitivity: set[int]) -> bool:
        """Compile continuous assign to a packed struct field.

        Handles flattened assigns such as ``arb.data = rhs`` by updating the
        packed base signal value and mask for only the targeted field.
        """
        lhs = assign.lhs
        if not isinstance(lhs, Identifier):
            return False

        name = lhs.name
        if lhs.hierarchy:
            name = ".".join(lhs.hierarchy) + "." + name

        if name in self._signal_map:
            return False
        struct_storage_range = self._resolve_struct_storage_mem_range(name)
        if struct_storage_range is not None:
            self._collect_struct_storage_index_sensitivity(name, sensitivity)
            mem_lhs, msb, lsb = struct_storage_range
            lines = self._emit_mem_range_write(mem_lhs, msb, lsb, assign.rhs, indent=1, is_nba=False)
            self._processes.append((sensitivity, lines))
            return True
        struct_info = self._resolve_struct_access(name)
        if struct_info is None:
            return False

        base_sid, offset, field_width = struct_info
        base_width = self._signal_widths[base_sid]
        rhs_sid = None
        if isinstance(assign.rhs, Identifier):
            rhs_name = assign.rhs.name
            if assign.rhs.hierarchy:
                rhs_name = ".".join(assign.rhs.hierarchy) + "." + rhs_name
            rhs_sid = self._signal_map.get(rhs_name)
        if base_width > _WORD_BITS and rhs_sid is not None and self._signal_widths[rhs_sid] == field_width:
            lines = [f"    _whole_assign_insert_signal(c, {base_sid}, {offset}, {rhs_sid}, {field_width})"]
            self._processes.append((sensitivity, lines))
            return True
        rhs_source = self._resolve_signal_slice_source(assign.rhs)
        if base_width > _WORD_BITS and field_width > _WORD_BITS and rhs_source is not None:
            rhs_source_sid, rhs_source_lsb = rhs_source
            lines = [
                f"    _whole_assign_insert_signal_slice(c, {base_sid}, {offset}, {rhs_source_sid},"
                f" <int>({rhs_source_lsb}), {field_width})"
            ]
            self._processes.append((sensitivity, lines))
            return True
        rhs_mem_source = self._resolve_memory_slice_source(assign.rhs)
        if base_width > _WORD_BITS and field_width > _WORD_BITS and rhs_mem_source is not None:
            rhs_mid, _rhs_idx, _rhs_lsb = rhs_mem_source
            if self._mem_info[rhs_mid][0] > _WORD_BITS:
                lines = self._emit_signal_mem_rhs_source_lines(
                    base_sid,
                    str(offset),
                    rhs_mem_source,
                    str(field_width),
                    1,
                    is_nba=False,
                )
                self._processes.append((sensitivity, lines))
                return True
        if field_width > _WORD_BITS:
            # A field wider than 64 bits from an expression: the one-part concat target `{field} = rhs` evaluates
            # the RHS in wide scratch (the scalar lines below kept one word and left the field x).
            self._compile_concat_cont_assign(
                ContinuousAssign(Concatenation([lhs]), assign.rhs, loc=assign.loc), sensitivity
            )
            return True
        if base_width > _WORD_BITS and field_width <= _WORD_BITS:
            setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(assign.rhs, field_width, "    ")
            lines = [
                *setup,
                f"    _whole_assign_insert_word(c, {base_sid}, {offset}, {field_width}, <unsigned long long>(({rhs_val}) & wmask({field_width})), <unsigned long long>(({rhs_mask}) & wmask({field_width})))",
            ]
            self._processes.append((sensitivity, lines))
            return True
        field_mask = _cy_lit((1 << field_width) - 1)
        clear_mask = _cy_lit(((1 << base_width) - 1) ^ (((1 << field_width) - 1) << offset))
        setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(assign.rhs, field_width, "    ")

        lines = [
            *setup,
            f"    cdef long long rval = ({rhs_val}) & {field_mask}",
            f"    cdef long long rmask = ({rhs_mask}) & {field_mask}",
            f"    cdef long long new_val = (c.val[{base_sid}] & {clear_mask}) | ((rval & ~rmask) << {offset})",
            f"    cdef long long new_mask = (c.mask[{base_sid}] & {clear_mask}) | (rmask << {offset})",
            f"    if new_val != c.val[{base_sid}] or new_mask != c.mask[{base_sid}]:",
            f"        c.val[{base_sid}] = new_val",
            f"        c.mask[{base_sid}] = new_mask",
            f"        mark_dirty(c, {base_sid})",
        ]
        self._processes.append((sensitivity, lines))
        return True

    def _compile_concat_cont_assign(self, assign, sensitivity: set[int]) -> None:
        """Compile continuous assign with concatenation LHS.

        assign {a, b, c} = rhs ΓåÆ generate one process per part,
        extracting the appropriate bit slice from the RHS.
        """
        parts = assign.lhs.parts
        part_width_infos = [self._concat_part_width_info(p) for p in parts]
        for part in parts:
            self._collect_lhs_read_signals(part, sensitivity)

        direct_copy_lines = self._emit_matching_concat_copy(assign.lhs, assign.rhs, 1, is_nba=False)
        if direct_copy_lines is not None:
            self._processes.append((sensitivity, direct_copy_lines))
            return

        # Build per-expression mask that tracks x/z through ternaries correctly
        wide_rhs_source = None
        wide_signal_rhs_source = None
        source = self._resolve_signal_slice_source(assign.rhs)
        if source is not None:
            sid, base_lsb = source
            if self._signal_widths[sid] > _WORD_BITS:
                wide_signal_rhs_source = (sid, base_lsb)
                if all(self._concat_part_max_width(p) <= _WORD_BITS for p in parts):
                    wide_rhs_source = (sid, base_lsb)

        if wide_signal_rhs_source is None or any(self._concat_part_max_width(p) > _WORD_BITS for p in parts):
            # A part wider than 64 bits goes here even from a wide signal: the per-part paths below write one
            # 64-bit word per part (`{d[767:0]} = src` gave 0, and its 768-bit mask literal broke MSVC).
            # Above 64 bits (of the RHS or of the target): evaluate the RHS
            # once into wide scratch at the target's total width, as the
            # procedural `_emit_concat_lhs` does. The per-part path below
            # computes one 64-bit value, so `{c, s} = a + b` with 70-bit
            # operands lost the carry, and a signed RHS into a 72-bit
            # target lost even its low bits.
            scratch_lines = self._emit_concat_lhs_scratch_rhs(assign.lhs, assign.rhs, 1, is_nba=False)
            if scratch_lines is not None:
                self._processes.append((sensitivity, scratch_lines))
                return

        # Every part's process reads the same RHS text, so each needs the
        # expression temporaries it names (added below, after the parts).
        rhs_setup: list[str] = []
        first_part_process = len(self._processes)
        if wide_rhs_source is None:
            rhs_width = self._concat_assign_rhs_width(assign.lhs, assign.rhs)
            rhs_setup, rhs_val, mask_expr = self._emit_scoped_value_mask(assign.rhs, rhs_width, "    ")
        else:
            rhs_val = None
            mask_expr = None

        # Process each part (MSB-first in parts list)
        for i, part in enumerate(parts):
            pw, width_expr = part_width_infos[i]
            slice_mask = self._concat_slice_mask_expr(pw, width_expr)
            _offset_width, offset_expr = self._concat_width_sum(part_width_infos[i + 1 :])
            part_rhs_source = self._concat_part_wide_rhs_source(part, offset_expr, wide_signal_rhs_source)

            if part_rhs_source is not None:
                extract = "0"
                mask_extract = "0"
            elif wide_signal_rhs_source is not None and self._concat_part_max_width(part) <= _WORD_BITS:
                rhs_sid, rhs_base_lsb = wide_signal_rhs_source
                lsb_expr = offset_expr if rhs_base_lsb == "0" else f"({rhs_base_lsb}) + ({offset_expr})"
                extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr)
                mask_extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr, mask=True)
            elif wide_rhs_source is None:
                extract = self._emit_concat_rhs_extract(rhs_val, offset_expr, pw, width_expr)
                mask_extract = self._emit_concat_rhs_extract(mask_expr, offset_expr, pw, width_expr)
            else:
                rhs_sid, rhs_base_lsb = wide_rhs_source
                lsb_expr = offset_expr if rhs_base_lsb == "0" else f"({rhs_base_lsb}) + ({offset_expr})"
                extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr)
                mask_extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr, mask=True)
            mem_access = self._resolve_memory_element_access(part, write=True)
            if mem_access is not None:
                mid, idx, _name, _indices = mem_access
                lines = self._emit_const_mem_range_write_lines(
                    mid,
                    idx,
                    0,
                    pw,
                    extract,
                    mask_extract,
                    rhs_source=part_rhs_source,
                    marker_sid=self._mem_marker_sigs[mid],
                    indent=1,
                    is_nba=False,
                )
                self._processes.append((sensitivity, lines))
                continue
            if isinstance(part, PartSelect):
                if part.direction == "+:":
                    if isinstance(part.base, Literal):
                        base_val = int(part.base.value)
                        lsb_src = Literal(base_val, width=part.base.width if part.base.width else 32)
                        msb_src = Literal(base_val + pw - 1, width=part.base.width if part.base.width else 32)
                    else:
                        lsb_src = part.base
                        msb_src = part.base if pw == 1 else BinaryOp("+", part.base, Literal(pw - 1, width=32))
                else:
                    if isinstance(part.base, Literal):
                        base_val = int(part.base.value)
                        msb_src = Literal(base_val, width=part.base.width if part.base.width else 32)
                        lsb_src = Literal(base_val - pw + 1, width=part.base.width if part.base.width else 32)
                    else:
                        msb_src = part.base
                        lsb_src = part.base if pw == 1 else BinaryOp("-", part.base, Literal(pw - 1, width=32))
                mem_target = self._resolve_memory_element_access(part.target, write=True)
                if mem_target is not None:
                    mid, addr, name, _indices = mem_target
                    bit_base = self._memory_bases.get(name, 0)
                    if isinstance(lsb_src, Literal):
                        lines = self._emit_const_mem_range_write_lines(
                            mid,
                            addr,
                            int(lsb_src.value) - bit_base,
                            pw,
                            extract,
                            mask_extract,
                            rhs_source=part_rhs_source,
                            marker_sid=self._mem_marker_sigs[mid],
                            indent=1,
                            is_nba=False,
                        )
                    else:
                        msb = self._emit_expr(msb_src, 32)
                        lsb = self._emit_expr(lsb_src, 32)
                        if bit_base != 0:
                            msb = f"(({msb}) - {bit_base})"
                            lsb = f"(({lsb}) - {bit_base})"
                        lines = self._emit_dynamic_mem_range_write_lines(
                            mid,
                            addr,
                            msb,
                            lsb,
                            extract,
                            mask_extract,
                            rhs_source=part_rhs_source,
                            marker_sid=self._mem_marker_sigs[mid],
                            indent=1,
                            is_nba=False,
                        )
                    self._processes.append((sensitivity, lines))
                    continue
                if isinstance(part.target, Identifier):
                    struct_storage_range = self._resolve_struct_storage_mem_select_range(part.target, msb_src, lsb_src)
                    if struct_storage_range is not None:
                        mem_lhs, msb, lsb = struct_storage_range
                        access = self._resolve_memory_element_access(mem_lhs, write=True)
                        if access is not None:
                            mid, idx, _name, _indices = access
                            if isinstance(msb, Literal) and isinstance(lsb, Literal):
                                lines = self._emit_const_mem_range_write_lines(
                                    mid,
                                    idx,
                                    int(lsb.value),
                                    pw,
                                    extract,
                                    mask_extract,
                                    rhs_source=part_rhs_source,
                                    marker_sid=self._mem_marker_sigs[mid],
                                    indent=1,
                                    is_nba=False,
                                )
                            else:
                                lines = self._emit_dynamic_mem_range_write_lines(
                                    mid,
                                    idx,
                                    self._emit_expr(msb, 32),
                                    self._emit_expr(lsb, 32),
                                    extract,
                                    mask_extract,
                                    rhs_source=part_rhs_source,
                                    marker_sid=self._mem_marker_sigs[mid],
                                    indent=1,
                                    is_nba=False,
                                )
                            self._processes.append((sensitivity, lines))
                            continue
                    struct_signal_range = self._resolve_struct_signal_select_range(part.target, msb_src, lsb_src)
                    if struct_signal_range is not None:
                        sid, _abs_msb_expr, abs_lsb_expr = struct_signal_range
                        sig_base = self._signal_bases.get(self._signal_names[sid], 0)
                        if isinstance(abs_lsb_expr, Literal):
                            lsb = str(int(abs_lsb_expr.value) - sig_base)
                        else:
                            lsb = self._emit_expr(abs_lsb_expr, 32)
                            if sig_base != 0:
                                lsb = f"(({lsb}) - {sig_base})"
                        if part_rhs_source is not None and self._signal_widths[sid] > _WORD_BITS:
                            lines = self._emit_concat_signal_rhs_source_lines(
                                sid, lsb, part_rhs_source, width_expr, 1, is_nba=False
                            )
                        elif self._signal_widths[sid] > _WORD_BITS:
                            lines = [
                                f"    _whole_assign_insert_word(c, {sid}, <int>({lsb}), <int>({width_expr}), <unsigned long long>(({extract}) & {slice_mask}), <unsigned long long>(({mask_extract}) & {slice_mask}))",
                            ]
                        else:
                            range_mask = f"({slice_mask}) << ({lsb})"
                            lines = [
                                f"    cdef long long new_val = (c.val[{sid}] & ~({range_mask}))"
                                f" | (((({extract}) & ~({mask_extract})) & {slice_mask}) << ({lsb}))",
                                f"    cdef long long new_mask = (c.mask[{sid}] & ~({range_mask}))"
                                f" | (((({mask_extract}) & {slice_mask})) << ({lsb}))",
                                f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
                                f"        c.val[{sid}] = new_val",
                                f"        c.mask[{sid}] = new_mask",
                                f"        mark_dirty(c, {sid})",
                            ]
                        self._processes.append((sensitivity, lines))
                        continue
                    sid = self._signal_map.get(self._identifier_name(part.target))
                    if sid is not None:
                        sig_base = self._signal_bases.get(self._identifier_name(part.target), 0)
                        if isinstance(lsb_src, Literal):
                            lsb = str(int(lsb_src.value) - sig_base)
                        else:
                            lsb = self._emit_expr(lsb_src, 32)
                            if sig_base != 0:
                                lsb = f"(({lsb}) - {sig_base})"
                        if self._signal_widths[sid] > _WORD_BITS:
                            lines = [
                                f"    _whole_assign_insert_word(c, {sid}, <int>({lsb}), <int>({width_expr}), <unsigned long long>(({extract}) & {slice_mask}), <unsigned long long>(({mask_extract}) & {slice_mask}))",
                            ]
                        else:
                            range_mask = f"({slice_mask}) << ({lsb})"
                            lines = [
                                f"    cdef long long new_val = (c.val[{sid}] & ~({range_mask}))"
                                f" | (((({extract}) & ~({mask_extract})) & {slice_mask}) << ({lsb}))",
                                f"    cdef long long new_mask = (c.mask[{sid}] & ~({range_mask}))"
                                f" | (((({mask_extract}) & {slice_mask})) << ({lsb}))",
                                f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
                                f"        c.val[{sid}] = new_val",
                                f"        c.mask[{sid}] = new_mask",
                                f"        mark_dirty(c, {sid})",
                            ]
                        self._processes.append((sensitivity, lines))
                        continue
            if isinstance(part, RangeSelect):
                mem_target = self._resolve_memory_element_access(part.target, write=True)
                if mem_target is not None:
                    mid, addr, name, _indices = mem_target
                    bit_base = self._memory_bases.get(name, 0)
                    if isinstance(part.msb, Literal) and isinstance(part.lsb, Literal):
                        lines = self._emit_const_mem_range_write_lines(
                            mid,
                            addr,
                            int(part.lsb.value) - bit_base,
                            pw,
                            extract,
                            mask_extract,
                            rhs_source=part_rhs_source,
                            marker_sid=self._mem_marker_sigs[mid],
                            indent=1,
                            is_nba=False,
                        )
                    else:
                        msb = self._emit_expr(part.msb, 32)
                        lsb = self._emit_expr(part.lsb, 32)
                        if bit_base != 0:
                            msb = f"(({msb}) - {bit_base})"
                            lsb = f"(({lsb}) - {bit_base})"
                        lines = self._emit_dynamic_mem_range_write_lines(
                            mid,
                            addr,
                            msb,
                            lsb,
                            extract,
                            mask_extract,
                            rhs_source=part_rhs_source,
                            marker_sid=self._mem_marker_sigs[mid],
                            indent=1,
                            is_nba=False,
                        )
                    self._processes.append((sensitivity, lines))
                    continue
                if isinstance(part.target, Identifier):
                    struct_storage_range = self._resolve_struct_storage_mem_select_range(
                        part.target, part.msb, part.lsb
                    )
                    if struct_storage_range is not None:
                        mem_lhs, msb, lsb = struct_storage_range
                        access = self._resolve_memory_element_access(mem_lhs, write=True)
                        if access is not None:
                            mid, idx, _name, _indices = access
                            if isinstance(msb, Literal) and isinstance(lsb, Literal):
                                lines = self._emit_const_mem_range_write_lines(
                                    mid,
                                    idx,
                                    int(lsb.value),
                                    pw,
                                    extract,
                                    mask_extract,
                                    rhs_source=part_rhs_source,
                                    marker_sid=self._mem_marker_sigs[mid],
                                    indent=1,
                                    is_nba=False,
                                )
                            else:
                                lines = self._emit_dynamic_mem_range_write_lines(
                                    mid,
                                    idx,
                                    self._emit_expr(msb, 32),
                                    self._emit_expr(lsb, 32),
                                    extract,
                                    mask_extract,
                                    rhs_source=part_rhs_source,
                                    marker_sid=self._mem_marker_sigs[mid],
                                    indent=1,
                                    is_nba=False,
                                )
                            self._processes.append((sensitivity, lines))
                            continue
                    struct_signal_range = self._resolve_struct_signal_select_range(part.target, part.msb, part.lsb)
                    if struct_signal_range is not None:
                        sid, _abs_msb_expr, abs_lsb_expr = struct_signal_range
                        sig_base = self._signal_bases.get(self._signal_names[sid], 0)
                        if isinstance(abs_lsb_expr, Literal):
                            lsb = str(int(abs_lsb_expr.value) - sig_base)
                        else:
                            lsb = self._emit_expr(abs_lsb_expr, 32)
                            if sig_base != 0:
                                lsb = f"(({lsb}) - {sig_base})"
                        if part_rhs_source is not None and self._signal_widths[sid] > _WORD_BITS:
                            lines = self._emit_concat_signal_rhs_source_lines(
                                sid, lsb, part_rhs_source, width_expr, 1, is_nba=False
                            )
                        elif self._signal_widths[sid] > _WORD_BITS:
                            lines = [
                                f"    _whole_assign_insert_word(c, {sid}, <int>({lsb}), <int>({width_expr}), <unsigned long long>(({extract}) & {slice_mask}), <unsigned long long>(({mask_extract}) & {slice_mask}))",
                            ]
                        else:
                            range_mask = f"({slice_mask}) << ({lsb})"
                            lines = [
                                f"    cdef long long new_val = (c.val[{sid}] & ~({range_mask}))"
                                f" | (((({extract}) & ~({mask_extract})) & {slice_mask}) << ({lsb}))",
                                f"    cdef long long new_mask = (c.mask[{sid}] & ~({range_mask}))"
                                f" | (((({mask_extract}) & {slice_mask})) << ({lsb}))",
                                f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
                                f"        c.val[{sid}] = new_val",
                                f"        c.mask[{sid}] = new_mask",
                                f"        mark_dirty(c, {sid})",
                            ]
                        self._processes.append((sensitivity, lines))
                        continue
                    sid = self._signal_map.get(self._identifier_name(part.target))
                    if sid is not None:
                        sig_base = self._signal_bases.get(self._identifier_name(part.target), 0)
                        if isinstance(part.lsb, Literal):
                            lsb = str(int(part.lsb.value) - sig_base)
                        else:
                            lsb = self._emit_expr(part.lsb, 32)
                            if sig_base != 0:
                                lsb = f"(({lsb}) - {sig_base})"
                        if self._signal_widths[sid] > _WORD_BITS:
                            lines = [
                                f"    _whole_assign_insert_word(c, {sid}, <int>({lsb}), <int>({width_expr}), <unsigned long long>(({extract}) & {slice_mask}), <unsigned long long>(({mask_extract}) & {slice_mask}))",
                            ]
                        else:
                            range_mask = f"({slice_mask}) << ({lsb})"
                            lines = [
                                f"    cdef long long new_val = (c.val[{sid}] & ~({range_mask}))"
                                f" | (((({extract}) & ~({mask_extract})) & {slice_mask}) << ({lsb}))",
                                f"    cdef long long new_mask = (c.mask[{sid}] & ~({range_mask}))"
                                f" | (((({mask_extract}) & {slice_mask})) << ({lsb}))",
                                f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
                                f"        c.val[{sid}] = new_val",
                                f"        c.mask[{sid}] = new_mask",
                                f"        mark_dirty(c, {sid})",
                            ]
                        self._processes.append((sensitivity, lines))
                        continue
            if isinstance(part, BitSelect):
                mem_target = self._resolve_memory_element_access(part.target, write=True)
                if mem_target is not None:
                    mid, addr, name, _indices = mem_target
                    bit = self._emit_index_expr(part.index)
                    bit_base = self._memory_bases.get(name, 0)
                    if bit_base != 0:
                        bit = f"(({bit}) - {bit_base})"
                    lines = self._emit_mem_bit_write_lines(
                        mid,
                        addr,
                        bit,
                        extract,
                        mask_extract,
                        marker_sid=self._mem_marker_sigs[mid],
                        indent=1,
                        is_nba=False,
                        track_change=False,
                    )
                    self._processes.append((sensitivity, lines))
                    continue
                if isinstance(part.target, Identifier):
                    struct_storage_range = self._resolve_struct_storage_mem_select_range(
                        part.target, part.index, part.index
                    )
                    if struct_storage_range is not None:
                        mem_lhs, msb, lsb = struct_storage_range
                        access = self._resolve_memory_element_access(mem_lhs, write=True)
                        if access is not None:
                            mid, idx, _name, _indices = access
                            if isinstance(msb, Literal) and isinstance(lsb, Literal):
                                lines = self._emit_const_mem_range_write_lines(
                                    mid,
                                    idx,
                                    int(lsb.value),
                                    pw,
                                    extract,
                                    mask_extract,
                                    rhs_source=part_rhs_source,
                                    marker_sid=self._mem_marker_sigs[mid],
                                    indent=1,
                                    is_nba=False,
                                )
                            else:
                                lines = self._emit_mem_bit_write_lines(
                                    mid,
                                    idx,
                                    self._emit_expr(lsb, 32),
                                    extract,
                                    mask_extract,
                                    marker_sid=self._mem_marker_sigs[mid],
                                    indent=1,
                                    is_nba=False,
                                    track_change=False,
                                )
                            self._processes.append((sensitivity, lines))
                            continue
                    struct_signal_range = self._resolve_struct_signal_select_range(part.target, part.index, part.index)
                    if struct_signal_range is not None:
                        sid, _abs_msb_expr, abs_lsb_expr = struct_signal_range
                        idx = self._emit_expr(abs_lsb_expr, 32)
                        sig_base = self._signal_bases.get(self._signal_names[sid], 0)
                        if sig_base != 0:
                            idx = f"(({idx}) - {sig_base})"
                        if self._signal_widths[sid] > _WORD_BITS:
                            lines = [
                                f"    _whole_assign_insert_word(c, {sid}, <int>({idx}), 1, <unsigned long long>(({extract}) & 1), <unsigned long long>(({mask_extract}) & 1))",
                            ]
                        else:
                            lines = [
                                f"    cdef long long idx = ({idx}) & 0x3f",
                                f"    cdef long long rval = ({extract}) & 1",
                                f"    cdef long long m = ({mask_extract}) & 1",
                                f"    cdef long long new_val = (c.val[{sid}] & ~(1LL << idx)) | (rval << idx)",
                                f"    cdef long long new_mask = c.mask[{sid}] & ~(1LL << idx)",
                                "    if m:",
                                f"        new_val = c.val[{sid}] & ~(1LL << idx)",  # (canonical x: value bit 0)
                                f"        new_mask = c.mask[{sid}] | (1LL << idx)",
                                f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
                                f"        c.val[{sid}] = new_val",
                                f"        c.mask[{sid}] = new_mask",
                                f"        mark_dirty(c, {sid})",
                            ]
                        self._processes.append((sensitivity, lines))
                        continue
                    sid = self._signal_map.get(self._identifier_name(part.target))
                    if sid is not None:
                        idx = self._emit_index_expr(part.index)
                        sig_base = self._signal_bases.get(self._identifier_name(part.target), 0)
                        if sig_base != 0:
                            idx = f"(({idx}) - {sig_base})"
                        if self._signal_widths[sid] > _WORD_BITS:
                            lines = [
                                f"    _whole_assign_insert_word(c, {sid}, <int>({idx}), 1, <unsigned long long>(({extract}) & 1), <unsigned long long>(({mask_extract}) & 1))",
                            ]
                        else:
                            lines = [
                                f"    cdef long long idx = ({idx}) & 0x3f",
                                f"    cdef long long rval = ({extract}) & 1",
                                f"    cdef long long m = ({mask_extract}) & 1",
                                f"    cdef long long new_val = (c.val[{sid}] & ~(1LL << idx)) | (rval << idx)",
                                f"    cdef long long new_mask = c.mask[{sid}] & ~(1LL << idx)",
                                "    if m:",
                                f"        new_val = c.val[{sid}] & ~(1LL << idx)",  # (canonical x: value bit 0)
                                f"        new_mask = c.mask[{sid}] | (1LL << idx)",
                                f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
                                f"        c.val[{sid}] = new_val",
                                f"        c.mask[{sid}] = new_mask",
                                f"        mark_dirty(c, {sid})",
                            ]
                        self._processes.append((sensitivity, lines))
                        continue
            if not isinstance(part, Identifier):
                continue
            part_name = self._identifier_name(part)
            sid = self._signal_map.get(part_name)
            if sid is None:
                mem_id = self._mem_map.get(part_name)
                if mem_id is not None and self._mem_info[mem_id][0] <= _WORD_BITS:
                    # Whole-array (memory-backed) concat-LHS member in a
                    # CONTINUOUS assign, e.g. a hierarchy-flattened port
                    # connection `.m_axis_tdata({tuser, tlast, arr})` with
                    # `arr` a 2-D packed array -- the sibling gap to the
                    # one already fixed in `_emit_concat_lhs`
                    # (sim/compiled/_stmt_emitters.py, for PROCEDURAL
                    # blocking/NBA concat-LHS assigns) and
                    # `_concat_nba_accumulate` (sim/executor.py, reference
                    # engine). This bare-Identifier fallback previously had
                    # no memory case at all, so `arr` fell through to
                    # `continue` with no write ever emitted -- confirmed
                    # wrong against the real `axis_pix_correction2`/
                    # `axis_row_correct` RTL: `.m_axis_tdata({inreg_tuser,
                    # inreg_tlast, inreg_tdata})` left `inreg_tdata` (and
                    # everything downstream of it) permanently X. Split
                    # into one per-element constant range write per memory
                    # index (all compile-time-constant); only valid when
                    # each element fits in one scalar shift
                    # (`elem_w <= _WORD_BITS`); a wide element deliberately
                    # falls through to the pre-existing struct/else path
                    # instead, matching `_emit_concat_lhs`'s identical
                    # guard for the same width limitation.
                    elem_w, depth = self._mem_info[mem_id]
                    lines = []
                    for k in range(depth):
                        k_lo = k * elem_w
                        if wide_signal_rhs_source is not None:
                            # The whole-part `extract`/`mask_extract` computed
                            # above (for this branch, always the "whole RHS
                            # squeezed through a single scalar `_emit_expr`"
                            # fallback -- this part's own total width is
                            # >_WORD_BITS, so neither of the two dedicated
                            # wide-part branches above applied) is NOT
                            # trustworthy here: `_emit_expr` has no general
                            # >64-bit support. Slice each element directly
                            # out of the wide RHS SIGNAL instead (this is
                            # exactly what the dedicated wide-part branches
                            # above do for a part that fits alone in 64 bits
                            # -- `_emit_signal_slice_expr` is already
                            # word-boundary-correct for a source signal of
                            # any width). Confirmed wrong without this:
                            # a memory member of a concat fed from a genuinely
                            # wide (>64-bit) submodule port (e.g. an
                            # `xpm_fifo_sync` mock's `dout`) read back
                            # corrupted (wrong, word-boundary-shifted values)
                            # for every element beyond the first ~64 bits.
                            rhs_sid, rhs_base_lsb = wide_signal_rhs_source
                            elem_lsb = f"({offset_expr}) + {k_lo}" if k_lo else offset_expr
                            if rhs_base_lsb != "0":
                                elem_lsb = f"({rhs_base_lsb}) + ({elem_lsb})"
                            elem_val = self._emit_signal_slice_expr(rhs_sid, elem_lsb, elem_w)
                            elem_mask = self._emit_signal_slice_expr(rhs_sid, elem_lsb, elem_w, mask=True)
                        else:
                            elem_val = f"(({extract}) >> {k_lo})" if k_lo else extract
                            elem_mask = f"(({mask_extract}) >> {k_lo})" if k_lo else mask_extract
                        lines.extend(
                            self._emit_const_mem_range_write_lines(
                                mem_id,
                                str(k),
                                0,
                                elem_w,
                                elem_val,
                                elem_mask,
                                marker_sid=self._mem_marker_sigs[mem_id],
                                indent=1,
                                is_nba=False,
                            )
                        )
                    self._processes.append((sensitivity, lines))
                    continue
                struct_storage_range = self._resolve_struct_storage_mem_range(part_name)
                if struct_storage_range is not None:
                    mem_lhs, msb, lsb = struct_storage_range
                    if not isinstance(msb, Literal) or not isinstance(lsb, Literal):
                        continue
                    access = self._resolve_memory_element_access(mem_lhs, write=True)
                    if access is None:
                        continue
                    mid, idx, _name, _indices = access
                    lines = self._emit_const_mem_range_write_lines(
                        mid,
                        idx,
                        int(lsb.value),
                        int(msb.value) - int(lsb.value) + 1,
                        extract,
                        mask_extract,
                        rhs_source=part_rhs_source,
                        marker_sid=self._mem_marker_sigs[mid],
                        indent=1,
                        is_nba=False,
                    )
                    self._processes.append((sensitivity, lines))
                    continue
                struct_info = self._resolve_struct_access(part_name)
                if struct_info is None:
                    continue
                base_sid, offset, _ = struct_info
                if part_rhs_source is not None and self._signal_widths[base_sid] > _WORD_BITS:
                    lines = self._emit_concat_signal_rhs_source_lines(
                        base_sid, str(offset), part_rhs_source, width_expr, 1, is_nba=False
                    )
                elif self._signal_widths[base_sid] > _WORD_BITS:
                    lines = [
                        f"    _whole_assign_insert_word(c, {base_sid}, {offset}, <int>({width_expr}), <unsigned long long>(({extract}) & {slice_mask}), <unsigned long long>(({mask_extract}) & {slice_mask}))",
                    ]
                else:
                    range_mask = f"({slice_mask}) << {offset}"
                    lines = [
                        f"    cdef long long new_val = (c.val[{base_sid}] & ~({range_mask}))"
                        f" | (((({extract}) & ~({mask_extract})) & {slice_mask}) << {offset})",
                        f"    cdef long long new_mask = (c.mask[{base_sid}] & ~({range_mask}))"
                        f" | (((({mask_extract}) & {slice_mask})) << {offset})",
                        f"    if new_val != c.val[{base_sid}] or new_mask != c.mask[{base_sid}]:",
                        f"        c.val[{base_sid}] = new_val",
                        f"        c.mask[{base_sid}] = new_mask",
                        f"        mark_dirty(c, {base_sid})",
                    ]
                self._processes.append((sensitivity, lines))
                continue
            # Plain (non-memory, non-struct) bare-Identifier concat-LHS
            # member in a CONTINUOUS assign, e.g. a hierarchy-flattened
            # port connection `.m_axis_tdata({m_axis_pixout_tuser,
            # m_axis_pixout_tlast, m_axis_pixout_tdata})` where the last
            # element is itself a genuinely wide (>64-bit) plain signal.
            # Every OTHER branch in this function checks
            # `self._signal_widths[...] > _WORD_BITS` before falling back
            # to a bare `c.val[sid] = v` scalar write; this one -- the
            # final catch-all -- didn't, so a wide whole-signal concat
            # member silently truncated to (and stayed X in, since
            # `extract`/`v` themselves are also computed by the
            # non-wide-aware `_emit_expr` path in this situation) a single
            # 64-bit word. Confirmed wrong against the real
            # `axis_pix_correction2` RTL: `m_axis_pixout_tdata` (1536
            # bits) never received a driver at all and read back entirely
            # X on every accepted output handshake. The procedural/NBA
            # sibling path (`_emit_concat_lhs` in `_stmt_emitters.py`)
            # already has this exact case covered via
            # `_emit_concat_signal_part_lines` -- reuse it here instead of
            # duplicating the wide-copy logic.
            if self._signal_widths[sid] > _WORD_BITS:
                wide_lines = self._emit_concat_signal_part_lines(
                    sid, None, pw, width_expr, extract, mask_extract, part_rhs_source, 1, is_nba=False
                )
                if wide_lines is not None:
                    self._processes.append((sensitivity, wide_lines))
                    continue
            lines = [
                f"    cdef long long v = ({extract}) & wmask({pw})",
                f"    cdef long long m = ({mask_extract}) & wmask({pw})",
                "    v = v & ~m",
                f"    if v != c.val[{sid}] or m != c.mask[{sid}]:",
                f"        c.val[{sid}] = v",
                f"        c.mask[{sid}] = m",
                f"        mark_dirty(c, {sid})",
            ]
            self._processes.append((sensitivity, lines))
        if rhs_setup:
            for index in range(first_part_process, len(self._processes)):
                part_sensitivity, part_lines = self._processes[index]
                self._processes[index] = (part_sensitivity, [*rhs_setup, *part_lines])

    def _compile_bitselect_cont_assign(self, assign, sensitivity: set[int]) -> None:
        """Compile continuous assign with BitSelect LHS: assign out[idx] = rhs."""
        lhs = assign.lhs

        mem_access = self._resolve_memory_element_access(lhs, write=True)
        if mem_access is not None:
            mid, idx, _name, indices = mem_access
            elem_w, _depth = self._mem_info[mid]
            marker_sid = self._mem_marker_sigs[mid]
            index_sensitivity: set[int] = set()
            for index_expr in indices:
                self._walk_signals(index_expr, index_sensitivity)
            sensitivity |= index_sensitivity
            if elem_w > _WORD_BITS:
                words = self._mem_words(mid)
                rhs_access = self._resolve_memory_element_access(assign.rhs)
                if rhs_access is not None:
                    rhs_mid, rhs_idx, _rhs_name, _rhs_indices = rhs_access
                    rhs_elem_w, _rhs_depth = self._mem_info[rhs_mid]
                    if rhs_elem_w == elem_w and self._memory_layout_matches(mid, rhs_mid):
                        lines = self._emit_wide_mem_copy_lines(
                            mid, idx, rhs_mid, rhs_idx, marker_sid=marker_sid, indent=1, is_nba=False, track_change=True
                        )
                        self._processes.append((sensitivity, lines))
                        return
                rhs_source = self._resolve_signal_slice_source(assign.rhs)
                # (Guards as in _stmt_emitters._emit_mem_write: a narrower slice,
                # a bare operator or a signed signal needs extending first.)
                if rhs_source is not None and self._slice_covers(assign.rhs, elem_w):
                    lines = self._emit_const_mem_range_write_lines(
                        mid,
                        idx,
                        0,
                        elem_w,
                        "0",
                        "0",
                        rhs_source=rhs_source,
                        marker_sid=marker_sid,
                        indent=1,
                        is_nba=False,
                    )
                    self._processes.append((sensitivity, lines))
                    return
                flat_parts = self._flatten_concat_identifier_parts(assign.rhs)
                if flat_parts is not None and (
                    isinstance(assign.rhs, Concatenation)
                    or (all(part[0] == "sig" for part in flat_parts) and not self._expr_signed(assign.rhs))
                ):
                    lines = self._emit_wide_mem_flat_concat_lines(
                        mid,
                        idx,
                        flat_parts,
                        elem_w,
                        marker_sid=marker_sid,
                        indent=1,
                        is_nba=False,
                        track_change=True,
                    )
                    self._processes.append((sensitivity, lines))
                    return
                if isinstance(assign.rhs, Concatenation):
                    concat_lhs = self._build_whole_mem_concat_lhs(lhs, assign.rhs, elem_w)
                    if concat_lhs is not None:
                        lines = self._emit_concat_lhs(concat_lhs, assign.rhs, 1, is_nba=False)
                        self._processes.append((sensitivity, lines))
                        return
                if (
                    isinstance(assign.rhs, Literal)
                    and not assign.rhs.is_x
                    and not assign.rhs.is_z
                    and int(assign.rhs.value) == 0
                ):
                    lines = self._emit_wide_mem_zero_lines(
                        mid, idx, marker_sid=marker_sid, indent=1, is_nba=False, track_change=True
                    )
                    self._processes.append((sensitivity, lines))
                    return
                # Any other RHS: computed wide (the narrow scalar write below
                # can't even compile for a >64-bit element).
                wide_lines = self._emit_wide_mem_whole_write_lines(
                    mid, idx, assign.rhs, elem_w, marker_sid=marker_sid, indent=1, is_nba=False
                )
                if wide_lines is None:
                    raise NotImplementedError(
                        f"Compiled engine cannot yet compute this RHS as a {elem_w}-bit memory element. "
                        "Use engine='vm' for this construct."
                    )
                self._processes.append((sensitivity, wide_lines))
                return

            mem_rhs = isolate_operators(assign.rhs) if mid in self._z_mems else assign.rhs
            setup, rhs_val, rhs_mask = self._emit_rhs_low_word(mem_rhs, elem_w, 1)
            lines = setup + self._emit_scalar_mem_write_lines(
                mid, idx, rhs_val, rhs_mask, elem_w, marker_sid=marker_sid, indent=1, is_nba=False, track_change=True
            )
            self._processes.append((sensitivity, lines))
            return

        # Memory element bit write: assign MEM[addr][bit] = rhs
        mem_target = self._resolve_memory_element_access(lhs.target, write=True)
        if mem_target is not None:
            mid, addr, name, indices = mem_target
            marker_sid = self._mem_marker_sigs[mid]
            range_sensitivity: set[int] = set()
            for index_expr in indices:
                self._walk_signals(index_expr, range_sensitivity)
            self._walk_signals(lhs.index, range_sensitivity)
            sensitivity |= range_sensitivity
            bit = self._emit_index_expr(lhs.index)
            bit_base = self._memory_bases.get(name, 0)
            if bit_base != 0:
                bit = f"(({bit}) - {bit_base})"
            setup, rhs_val, rhs_mask = self._emit_rhs_low_word(assign.rhs, 1, 1)
            lines = setup + self._emit_mem_bit_write_lines(
                mid, addr, bit, rhs_val, rhs_mask, marker_sid=marker_sid, indent=1, is_nba=False, track_change=True
            )
            self._processes.append((sensitivity, lines))
            return

        if isinstance(lhs.target, Identifier):
            struct_mem_range = self._resolve_struct_storage_mem_select_range(lhs.target, lhs.index, lhs.index)
            if struct_mem_range is not None:
                range_sensitivity: set[int] = set()
                self._collect_lhs_read_signals(lhs.target, range_sensitivity)
                self._walk_signals(lhs.index, range_sensitivity)
                sensitivity |= range_sensitivity
                mem_lhs, bit_expr_msb, bit_expr_lsb = struct_mem_range
                lines = self._emit_mem_range_write(mem_lhs, bit_expr_msb, bit_expr_lsb, assign.rhs, 1, is_nba=False)
                self._processes.append((sensitivity, lines))
                return
            if self._resolve_struct_access(self._identifier_name(lhs.target)) is not None:
                index_sensitivity: set[int] = set()
                self._collect_lhs_read_signals(lhs.target, index_sensitivity)
                self._walk_signals(lhs.index, index_sensitivity)
                sensitivity |= index_sensitivity
                lines = self._emit_range_write(lhs.target, lhs.index, lhs.index, assign.rhs, 1, is_nba=False)
                self._processes.append((sensitivity, lines))
                return

        # Packed vector case: assign VEC[idx] = rhs
        sid = self._signal_map.get(self._identifier_name(lhs.target))
        if sid is None:
            return
        # Also add sensitivity from the index expression
        index_sensitivity: set[int] = set()
        self._walk_signals(lhs.index, index_sensitivity)
        sensitivity |= index_sensitivity
        idx = self._emit_index_expr(lhs.index)
        # Adjust for non-zero base offset
        sig_base = self._signal_bases.get(self._identifier_name(lhs.target), 0)
        if sig_base != 0:
            idx = f"(({idx}) - {sig_base})"
        # (The mask tracks x/z through ternaries correctly.)
        raw = sid in self._z_sids  # (keep a z: see _emit_z_store_lines)
        rhs = isolate_operators(assign.rhs) if raw else assign.rhs
        setup, rhs_val, mask_expr = self._emit_scoped_value_mask(rhs, 1, "    ")

        if self._signal_widths[sid] > _WORD_BITS:
            helper = "_whole_assign_insert_word_raw" if raw else "_whole_assign_insert_word"
            lines = [
                *setup,
                f"    {helper}(c, {sid}, <int>({idx}), 1, <unsigned long long>(({rhs_val}) & 1), <unsigned long long>(({mask_expr}) & 1))",
            ]
            self._processes.append((sensitivity, lines))
            return

        sig_w = self._signal_widths[sid]
        lines = [
            *setup,
            # Out of range (or an x index): no write. It was `& 0x3f`, which
            # wrapped the index onto a real bit.
            f"    cdef long long idx = ({idx})",
            f"    if not (0 <= idx < {sig_w}):",
            "        return",
            f"    cdef long long rval = ({rhs_val}) & 1",
            f"    cdef long long m = ({mask_expr}) & 1",
            f"    cdef long long new_val = (c.val[{sid}] & ~(1LL << idx)) | (rval << idx)",
            f"    cdef long long new_mask = c.mask[{sid}] & ~(1LL << idx)",
            "    if m:",
            *([] if raw else [f"        new_val = c.val[{sid}] & ~(1LL << idx)"]),  # (canonical x: value bit 0)
            f"        new_mask = c.mask[{sid}] | (1LL << idx)",
            f"    if new_val != c.val[{sid}] or new_mask != c.mask[{sid}]:",
            f"        c.val[{sid}] = new_val",
            f"        c.mask[{sid}] = new_mask",
            f"        mark_dirty(c, {sid})",
        ]
        self._processes.append((sensitivity, lines))

    def _compile_rangeselect_cont_assign(self, assign, sensitivity: set[int]) -> None:
        """Compile continuous assign with RangeSelect LHS: assign out[msb:lsb] = rhs."""
        lhs = assign.lhs
        range_sensitivity: set[int] = set()
        self._collect_lhs_read_signals(lhs.target, range_sensitivity)
        self._walk_signals(lhs.msb, range_sensitivity)
        self._walk_signals(lhs.lsb, range_sensitivity)
        sensitivity |= range_sensitivity
        lines = self._emit_lhs_write(lhs, assign.rhs, 1, is_nba=False)
        self._processes.append((sensitivity, lines))

    def _compile_partselect_cont_assign(self, assign, sensitivity: set[int]) -> None:
        """Compile continuous assign with PartSelect LHS: assign out[base +: width] = rhs."""
        lhs = assign.lhs
        part_sensitivity: set[int] = set()
        self._collect_lhs_read_signals(lhs.target, part_sensitivity)
        self._walk_signals(lhs.base, part_sensitivity)
        self._walk_signals(lhs.width, part_sensitivity)
        sensitivity |= part_sensitivity
        lines = self._emit_lhs_write(lhs, assign.rhs, 1, is_nba=False)
        self._processes.append((sensitivity, lines))

    def _flatten_concat_identifier_parts(self, expr: Expression) -> list[tuple[str, int, str, str]] | None:
        parts: list[tuple[str, int, str, str]] = []

        def walk(node: Expression) -> bool:
            if isinstance(node, Identifier):
                name = node.name
                if node.hierarchy:
                    name = ".".join(node.hierarchy) + "." + name
                sid = self._signal_map.get(name)
                if sid is None:
                    return False
                parts.append(("sig", self._signal_widths[sid], str(sid), "0"))
                return True
            if isinstance(node, RangeSelect) and isinstance(node.target, Identifier):
                if not isinstance(node.msb, Literal) or not isinstance(node.lsb, Literal):
                    return False
                name = node.target.name
                if node.target.hierarchy:
                    name = ".".join(node.target.hierarchy) + "." + name
                sid = self._signal_map.get(name)
                if sid is None:
                    return False
                sig_base = self._signal_bases.get(name, 0)
                msb = int(node.msb.value) - sig_base
                lsb = int(node.lsb.value) - sig_base
                if msb < lsb or lsb < 0:
                    return False
                parts.append(("sig", msb - lsb + 1, str(sid), str(lsb)))
                return True
            if isinstance(node, PartSelect) and isinstance(node.target, Identifier):
                width_val = _const_int(node.width, self._param_env)
                if width_val is None or width_val <= 0:
                    return False
                name = node.target.name
                if node.target.hierarchy:
                    name = ".".join(node.target.hierarchy) + "." + name
                sid = self._signal_map.get(name)
                if sid is None:
                    return False
                sig_base = self._signal_bases.get(name, 0)
                base_expr = self._emit_select_base(node.base)  # (x/z base: _X_INDEX, reads x)
                if node.direction == "+:":
                    src_lsb = f"(({base_expr}) - {sig_base})"
                elif node.direction == "-:":
                    src_lsb = f"(({base_expr}) - {width_val - 1} - {sig_base})"
                else:
                    return False
                parts.append(("sig", width_val, str(sid), src_lsb))
                return True
            if isinstance(node, Concatenation):
                for child in node.parts:
                    if not walk(child):
                        return False
                return True
            if isinstance(node, (RangeSelect, PartSelect)):
                static_width, _width_expr = self._concat_part_width_info(node)
                if static_width is None:
                    return False
            node_width = self._expr_width(node)
            # This fallback computes `node` via the NARROW/SCALAR
            # `_emit_expr`/`_emit_mask_expr` (sound only for <=64-bit
            # values) purely because `node`'s OWN self-determined result
            # width (`node_width`) is small -- e.g. a reduction operator's
            # result is always 1 bit. But `node`'s INTERNAL computation can
            # still read a signal wider than 64 bits (e.g.
            # `$unsigned(~^(cond ? wide_signal : narrow))`), and the narrow
            # emitter's Identifier case always returns `c.val[sid]`, which
            # for a >64-bit signal only ever holds its low word --
            # silently corrupting the result instead of raising an error.
            # Bail out of this whole-concat-assign optimization in that
            # case so the caller falls through to `_emit_wide_lhs_write_new`
            # (the general recursive wide-scratch emitter, which correctly
            # loads a wide signal's full value). Confirmed against Icarus
            # for `{$unsigned((~^(a5[56] ? a5 : a7))), a2[10:7]}` where
            # `a5` is 65 bits.
            #
            # `_expr_uses_wide_signal` alone isn't enough: an intermediate
            # node's own INTERNAL self-determined width can exceed 64 bits
            # even when every signal it reads is <=64 bits wide -- e.g.
            # `~&{2{a4}}` with `a4` a plain 64-bit signal has a 128-bit
            # Replication as the reduction's operand. The narrow emitter
            # represents that operand as a single `long long` and computes
            # an all-ones comparison constant sized for the (wrong) 128-bit
            # width, which can never match a 64-bit-truncated value --
            # silently producing a wrong (but never x/erroring) constant
            # result. `_expr_max_internal_width` (already used elsewhere
            # for wide-scratch sizing) reports the true peak width needed
            # anywhere in the tree, not just the node's own result width,
            # so it also catches this case. Confirmed against Icarus for
            # `{{a2, $unsigned($unsigned(a1)), $unsigned($signed(a3))},
            # (a1[2:1] ? a3 : (~&{2{a4}})), a5}`.
            if (
                0 < node_width <= _WORD_BITS
                and not self._expr_uses_wide_signal(node)
                and self._expr_max_internal_width(node) <= _WORD_BITS
            ):
                parts.append(
                    ("expr", node_width, self._emit_expr(node, node_width), self._emit_mask_expr(node, node_width))
                )
                return True
            return False

        return parts if walk(expr) else None

    @staticmethod
    def _concat_word_expr(flat_parts: list[tuple[str, int, str, str]], base: int, *, mask: bool) -> str:
        terms: list[str] = []
        offsets: list[tuple[str, int, str, str, int]] = []
        running_lsb = 0
        for kind, width, expr_a, expr_b in reversed(flat_parts):
            offsets.append((kind, width, expr_a, expr_b, running_lsb))
            running_lsb += width

        helper = "_sig_extract_word_mask" if mask else "_sig_extract_word_val"
        for kind, width, expr_a, expr_b, part_lsb in offsets:
            overlap_lo = max(base, part_lsb)
            overlap_hi = min(base + (_WORD_BITS - 1), part_lsb + width - 1)
            if overlap_lo > overlap_hi:
                continue
            overlap_w = overlap_hi - overlap_lo + 1
            src_offset = overlap_lo - part_lsb
            dst_shift = overlap_lo - base
            if kind == "sig":
                src_lsb = f"(({expr_b}) + {src_offset})" if src_offset else f"({expr_b})"
                term = f"({helper}(c, {expr_a}, {src_lsb}) & _word_mask64({overlap_w}))"
            else:
                src_expr = expr_b if mask else expr_a
                shifted = (
                    f"((<unsigned long long>({src_expr})) >> {src_offset})"
                    if src_offset
                    else f"(<unsigned long long>({src_expr}))"
                )
                term = f"({shifted} & _word_mask64({overlap_w}))"
            if dst_shift > 0:
                term = f"({term} << {dst_shift})"
            terms.append(term)

        return " | ".join(terms) if terms else "0"

    def _masked_flat_concat_word_exprs(
        self, flat_parts: list[tuple[str, int, str, str]], base: int, total_width: int
    ) -> tuple[str, str]:
        tail_mask = f"_word_mask64({total_width - base})"
        word_v = f"(({self._concat_word_expr(flat_parts, base, mask=False)}) & {tail_mask})"
        word_m = f"(({self._concat_word_expr(flat_parts, base, mask=True)}) & {tail_mask})"
        return word_v, word_m

    # ΓöÇΓöÇ Timing detection ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    @staticmethod
    def _has_timing(stmt) -> bool:  # noqa: PLR0911
        """Check if a statement tree contains timing controls (#delay, @event, wait)."""
        if stmt is None:
            return False
        stype = type(stmt)
        if stype in (DelayControl, EventControl, WaitStatement):
            return True
        if stype is SeqBlock:
            return any(_ProcessCompilerMixin._has_timing(s) for s in stmt.statements)
        if stype is IfStatement:
            return _ProcessCompilerMixin._has_timing(stmt.then_body) or _ProcessCompilerMixin._has_timing(
                stmt.else_body
            )
        if stype is CaseStatement:
            return any(_ProcessCompilerMixin._has_timing(item.body) for item in stmt.items)
        if stype is ForLoop:
            return (
                _ProcessCompilerMixin._has_timing(stmt.body)
                or _ProcessCompilerMixin._has_timing(stmt.init)
                or _ProcessCompilerMixin._has_timing(stmt.update)
            )
        if stype in (WhileLoop, RepeatLoop, ForeverLoop):
            return _ProcessCompilerMixin._has_timing(stmt.body)
        return False

    # ΓöÇΓöÇ Initial block compilation ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    def _compile_initial_blocks(self, module: Module) -> None:
        """Compile initial blocks without timing or system tasks.

        Blocks containing timing controls or system tasks ($display, etc.)
        are left for the scheduler's reference executor fallback.
        """
        for block in module.initial_blocks:
            if self._has_timing(block.body):
                continue  # handled by reference executor fallback
            if self._has_system_tasks(block.body):
                continue  # needs reference executor for $display etc.
            lines = self._strip_redundant_with_gil_blocks(self._emit_stmt(block.body, indent=2, context="init"))
            self._initial_lines.extend(lines)

    @staticmethod
    def _has_system_tasks(stmt) -> bool:  # noqa: PLR0911
        """Check if a statement tree contains system task calls ($display etc.),
        or calls a system function only the reference executor has ($sscanf, ...)."""
        if stmt is None:
            return False
        if _ProcessCompilerMixin._has_reference_tasks(stmt):
            return True
        stype = type(stmt)
        if stype is SystemTaskCall:
            return True
        if stype is SeqBlock:
            return any(_ProcessCompilerMixin._has_system_tasks(s) for s in stmt.statements)
        if stype is IfStatement:
            return _ProcessCompilerMixin._has_system_tasks(stmt.then_body) or _ProcessCompilerMixin._has_system_tasks(
                stmt.else_body
            )
        if stype is CaseStatement:
            return any(_ProcessCompilerMixin._has_system_tasks(item.body) for item in stmt.items)
        if stype is ForLoop:
            return (
                _ProcessCompilerMixin._has_system_tasks(stmt.body)
                or _ProcessCompilerMixin._has_system_tasks(stmt.init)
                or _ProcessCompilerMixin._has_system_tasks(stmt.update)
            )
        if stype in (WhileLoop, RepeatLoop, ForeverLoop):
            return _ProcessCompilerMixin._has_system_tasks(stmt.body)
        return False

    # System tasks `_emit_system_task` has code for (any other is skipped there).
    _NATIVE_TASKS = frozenset(
        ("$display", "$write", "$fflush", "$finish", "$stop", "$exit", "$info", "$warning", "$error", "$fatal")
    )

    @staticmethod
    def _has_reference_tasks(stmt) -> bool:
        """True if *stmt* calls a system task compiled code has no code for
        ($strobe, $monitor, file output, ...), or a display format it has no
        code for (``needs_reference_format``: ``%+d``, ``%u``, ...): its always
        block then runs on the reference executor, as a timed one does (the task used to be
        silently skipped). An event trigger (``-> e``) too: compiled code has
        none, and the design was refused (ivtest br_gh508a); and a
        ``disable`` `lower_disable` left (of another process's block: the
        reference executor tracks the blocks each process is inside)."""
        if stmt is None:
            return False
        from veriforge.sim.executor import VALUE_SYSTEM_FUNCTIONS  # noqa: PLC0415

        from veriforge.sim.display_format import needs_reference_format  # noqa: PLC0415

        return any(
            (isinstance(node, SystemTaskCall) and node.task_name.lower() not in _ProcessCompilerMixin._NATIVE_TASKS)
            or (isinstance(node, FunctionCall) and node.name.lower() in VALUE_SYSTEM_FUNCTIONS)
            or isinstance(node, (EventTrigger, DisableStatement))
            or (
                isinstance(node, SystemTaskCall)
                and any(isinstance(a, StringLiteral) and needs_reference_format(a.value) for a in node.arguments[:2])
            )
            for node in stmt.walk()
        )

    @staticmethod
    def _runs_on_reference(block) -> bool:
        """An always block the scheduler runs as a reference coroutine."""
        return _ProcessCompilerMixin._has_timing(block.body) or _ProcessCompilerMixin._has_reference_tasks(block.body)

    @property
    def has_compiled_initials(self) -> bool:
        """True if any initial blocks were compiled natively."""
        return bool(self._initial_lines)

    @staticmethod
    def _strip_redundant_with_gil_blocks(lines: list[str]) -> list[str]:
        """Initial-block code already runs with the GIL held, so nested wrappers are redundant."""
        out: list[str] = []
        dedent_next = False
        for line in lines:
            if line.lstrip() == "with gil:":
                dedent_next = True
                continue
            if dedent_next:
                dedent_next = False
                out.append(line[4:] if line.startswith("    ") else line)
                continue
            out.append(line)
        return out

    @property
    def has_timing_initials(self) -> bool:
        """True if any initial blocks need the reference executor fallback."""
        if self._module is None:
            return False
        return any(
            _ProcessCompilerMixin._has_timing(block.body) or _ProcessCompilerMixin._has_system_tasks(block.body)
            for block in self._module.initial_blocks
        )

    # -- Timing diagnostics ---------------------------------------------------

    @staticmethod
    def _is_loop_stmt(stmt) -> bool:
        return type(stmt) in (ForeverLoop, WhileLoop, RepeatLoop)

    @staticmethod
    def _detect_clock_gen_pattern(body) -> bool:
        """True if body looks like: (forever|while) #N clk = ~clk."""
        if not _ProcessCompilerMixin._is_loop_stmt(body):
            return False
        inner = body.body
        stmts = inner.statements if type(inner) is SeqBlock else [inner]
        return any(type(s) is DelayControl for s in stmts)

    def _collect_timing_diagnostics(self, module) -> list:
        """Return one human-readable warning per falling-back process.

        Covers:
        - always blocks with timing controls (#delay / @event) → coroutine fallback
        - initial blocks with timing controls → coroutine fallback
        - initial blocks with system tasks ($display, $readmemh, …) → reference executor
        """
        diags = []
        _COST = "expect ~10-100x slower than native compiled for this process"

        for i, block in enumerate(module.always_blocks, start=1):
            if not self._has_timing(block.body):
                if self._has_reference_tasks(block.body):
                    diags.append(
                        f"always block {i}: system tasks ($strobe/$monitor/file output/…), a display format such as "
                        f"`%+d`, or `->` → reference executor fallback; {_COST}."
                    )
                continue
            tag = f"always block {i}"
            if self._detect_clock_gen_pattern(block.body):
                diags.append(
                    f"{tag}: #delay clock-generator loop → coroutine fallback; {_COST}. "
                    "Use Simulator.batch_run() with a Python-side clock instead."
                )
            else:
                diags.append(
                    f"{tag}: timing control (#delay or @event) → coroutine fallback; {_COST}. "
                    "Restructure as always @(posedge clk) or move clocking into batch_run()."
                )

        for i, block in enumerate(module.initial_blocks, start=1):
            has_timing = self._has_timing(block.body)
            has_sys = self._has_system_tasks(block.body)
            if not (has_timing or has_sys):
                continue
            tag = f"initial block {i}"
            reasons: list[str] = []
            if has_timing:
                inner = block.body
                has_loop = self._is_loop_stmt(inner) or (
                    type(inner) is SeqBlock and any(self._is_loop_stmt(s) for s in inner.statements)
                )
                reasons.append("#delay loop" if has_loop else "timing controls (#delay)")
            if has_sys:
                reasons.append("system tasks ($display/$readmemh/…)")
            reason_str = " + ".join(reasons)
            diags.append(
                f"{tag}: {reason_str} → reference executor fallback; {_COST}. "
                "Apply stimulus from Python before batch_run() calls."
            )

        return diags

    @property
    def timing_diagnostics(self) -> list:
        """Warnings for slow compiled simulation patterns detected during generate()."""
        return list(self._timing_diagnostics)

    # ΓöÇΓöÇ Always block compilation ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    def _compile_always_blocks(self, module: Module) -> None:
        """Compile always blocks into combo and sequential process lists.

        Blocks containing timing controls (#delay, @event) are skipped ΓÇö
        the scheduler will route them through the reference executor.
        """
        from veriforge.model.behavioral import SensitivityType  # noqa: PLC0415

        combo_self: list[set[int]] = []
        for block in module.always_blocks:
            if self._runs_on_reference(block):
                continue  # handled by reference executor fallback

            sensitivity: set[int] = set()
            edges: dict[int, str] = {}
            if block.sensitivity_type == SensitivityType.COMBINATIONAL:
                # (`@*`: what the body reads. An explicit level list,
                # `@(a or b)`, wakes on its own signals -- it used to be
                # taken for `@*`; see the reference `_always_sensitivity`.)
                if block.sensitivity_list:
                    for edge in block.sensitivity_list:
                        if isinstance(edge, SensitivityEdge) and isinstance(edge.signal, Identifier):
                            sid = self._signal_map.get(edge.signal.name)
                            if sid is not None:
                                sensitivity.add(sid)
                        elif isinstance(edge, SensitivityEdge) and edge.signal is not None:
                            self._walk_signals(edge.signal, sensitivity)
                else:
                    self._collect_stmt_signals(block.body, sensitivity)
                    # (Less a for loop's index read only in its loop: `for_loop_only_indices`.)
                    for name in for_loop_only_indices(block.body):
                        sensitivity.discard(self._signal_map.get(name, -1))
                    sensitivity.update(self._signal_map[n] for n in comb_function_reads(block) if n in self._signal_map)
                reads = set(sensitivity)
                self._collect_stmt_writes_targets(block.body, sensitivity, blocking_only=True)
                combo_self.append(reads - sensitivity)
            else:
                for edge in block.sensitivity_list:
                    if isinstance(edge, SensitivityEdge) and isinstance(edge.signal, Identifier):
                        sid = self._signal_map.get(edge.signal.name)
                        if sid is not None:
                            sensitivity.add(sid)
                            if edge.edge in ("posedge", "negedge"):
                                # (An edge is on bit 0 only (IEEE 1364-2005
                                # 9.7.2), which a wide signal's scalar slot
                                # mirrors. It used to raise for one wider than
                                # 64 bits.)
                                add_edge(edges, sid, edge.edge)
            # Defer body compilation to text-generation time so the IR for all
            # always blocks is never held in memory simultaneously.
            if block.sensitivity_type == SensitivityType.COMBINATIONAL:
                self._combo_processes.append((sensitivity, block.body))
                # (Runs once at time 0: always_comb/always_latch, not always @*.)
                self._combo_start.append(getattr(block, "keyword", "always") in ("always_comb", "always_latch"))
            else:
                # Sequential — @(posedge clk), @(negedge clk), etc.
                self._seq_processes.append((edges, sensitivity, block.body))
        self._combo_ext = self._combo_external_self_sids(module, combo_self)

    def _combo_external_self_sids(self, module: Module, combo_self: list[set[int]]) -> list[frozenset[int]]:
        """Per combinational process, the sids it reads and writes that some
        other process (always/initial block, task) writes too.

        A block's own writes are left out of its sensitivity (its own change
        must not re-trigger it, IEEE 1364-2005 9.7.5), but another process's
        change to one must: those get added back, and the delta loop tells
        the two apart by who marked the sid dirty (`c.downer`). Usually
        empty -- a temporary or loop variable has no other writer."""
        wanted = set().union(*combo_self) if combo_self else set()
        if not wanted:
            return [frozenset() for _ in combo_self]

        def written(stmt: object) -> set[int]:
            remaining = set(wanted)
            self._collect_stmt_writes_targets(stmt, remaining)
            return wanted - remaining

        writers: list[tuple[object, set[int]]] = []
        for block in module.always_blocks:
            writers.append((block.body, written(block.body)))
        for ib in module.initial_blocks:
            writers.append((ib.body, written(ib.body)))
        for task in module.tasks:
            if task.body is not None:
                writers.append((task.body, written(task.body)))
        result: list[frozenset[int]] = []
        for (sens, body), own in zip(self._combo_processes, combo_self, strict=True):
            others: set[int] = set()
            for wbody, wsids in writers:
                if wbody is not body:
                    others |= wsids
            ext = frozenset(own & others)
            sens |= ext
            result.append(ext)
        return result


def _reads_nothing(expr: Expression) -> bool:
    """Whether *expr* reads no identifier, calls no user function and calls
    some system function, so that only a time or random one (`$realtime`,
    `$random`) can change its value: a continuous assignment of it is
    evaluated once, at time 0, since no operand of it ever changes (IEEE 1364
    6.1.2; Icarus does so). (A constant driver, `assign mem[0] = 0;`, keeps
    running every iteration: it re-asserts its value over an outside write.)"""
    calls = False
    for node in expr.walk():
        if isinstance(node, Identifier):
            return False
        if isinstance(node, FunctionCall):
            if not node.name.startswith("$"):
                return False
            calls = True
    return calls
