"""Statement, LHS, and memory write emitters for CythonCodegen (extracted mixin).

All _emit_stmt*, _emit_lhs_write*, _emit_range_write*, _emit_concat_lhs*,
_emit_mem_write*, _emit_if, _emit_case, _emit_for*, _emit_repeat, _emit_while,
_emit_forever, _emit_system_task*, _emit_format_string, _emit_string_output,
and signal-collection helpers live here.
CythonCodegen inherits from _StmtEmittersMixin.
"""

from __future__ import annotations

from contextlib import contextmanager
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
    PartSelect,
    RangeSelect,
    Replication,
    StringLiteral,
    TernaryOp,
    UnaryOp,
)
from veriforge.model.statements import (
    BlockingAssign,
    CaseStatement,
    DelayControl,
    EventControl,
    ForLoop,
    ForeverLoop,
    IfStatement,
    NonblockingAssign,
    RepeatLoop,
    SeqBlock,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
)
from veriforge.sim.display_format import REAL_ALT_FLAG, REAL_FLAG, SIGNED_FLAG
from veriforge.sim.severity import severity_display
from veriforge.sim.sv_functions import output_start
from veriforge.sim.z_values import isolate_operators
from veriforge.sim.compiled._codegen_utils import (
    _WORD_BITS,
    _PROCESS_LOOP_LIMIT,
    _cy_lit,
    _cy_hex,
    _const_int,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from veriforge.model.statements import Statement


_MAX_INLINE_CASE_VALUES = 6


def _concat_range_op_lines(  # noqa: PLR0913
    pad: str, sig_w: int, extract: str, mask_extract: str, msb_str: str, lsb_str: str
) -> list[str]:
    """Lines merging one concat-LHS part, bits ``msb_str:lsb_str`` of a <=64-bit signal, into ``_cacc_val``/``_mask``.

    A run-time lsb writes only the bits inside the signal (IEEE 1364 5.2.1): none when the part lies outside it (an
    x/z index is ``_X_INDEX``, far above), and the value's top bits when it starts below bit 0. Shifting by it
    unchecked was undefined in C (the x index read as 0 and wrote bit 0 on).
    """

    def merge(p: str, value: str, mask: str, width: str, lsb: str) -> list[str]:
        return [
            f"{p}_slice_mask = wmask({width})",
            f"{p}_part_mask = ({mask}) & _slice_mask",
            f"{p}_cacc_val = (_cacc_val & ~(_slice_mask << {lsb})) | (((({value}) & ~_part_mask) & _slice_mask) << {lsb})",
            f"{p}_cacc_mask = (_cacc_mask & ~(_slice_mask << {lsb})) | ((_part_mask & _slice_mask) << {lsb})",
        ]

    if lsb_str.lstrip("-").isdigit():
        return merge(pad, extract, mask_extract, f"{msb_str} - {lsb_str} + 1", lsb_str)
    lsb = f"(<long long>({lsb_str}))"
    width = f"(<long long>({msb_str}) - {lsb} + 1)"
    return [
        f"{pad}if {lsb} >= 0 and {lsb} < {sig_w}:",
        *merge(pad + "    ", extract, mask_extract, width, lsb),
        f"{pad}elif {lsb} < 0 and {lsb} + {width} > 0:",
        *merge(
            pad + "    ",
            f"<unsigned long long>({extract}) >> (-{lsb})",
            f"<unsigned long long>({mask_extract}) >> (-{lsb})",
            f"{lsb} + {width}",
            "0",
        ),
    ]


class _StmtEmittersMixin:
    """Mixin providing statement, LHS, and memory write emitter methods."""

    __slots__ = ()

    def _whole_stage_call(self, base_name: str, *, is_nba: bool, src_sid: int, args: str) -> str:
        """Build a call to a `_whole_{stage,assign}_{base_name}` whole-
        signal-copy helper (e.g. ``insert_signal``, ``insert_signal_slice``),
        using the pre-edge-snapshot `_sv`-suffixed twin (passing `sv, sm`)
        whenever `is_nba` and `src_sid` is provably not blocking-written
        elsewhere in the same seq body (`self._body_tainted_sids`, `None`
        outside seq bodies). *args* is the helper's own arguments after
        `c` (and, for the `_sv` case, after `sv, sm`) -- see
        notes/developer/roadmap.md "Wide-signal pre-edge snapshot gap": these
        `_whole_stage_*` helpers are shared, call-site-blind functions that
        read their signal source via a runtime sid, exactly the class of
        bug fixed there for `_whole_stage_signal`/`_wmem{mid}_stage_insert_
        signal_slice`.
        """
        if is_nba:
            if self._body_tainted_sids is not None and src_sid not in self._body_tainted_sids:
                return f"_whole_stage_{base_name}_sv(c, sv, sm, {args})"
            return f"_whole_stage_{base_name}(c, {args})"
        return f"_whole_assign_{base_name}(c, {args})"

    # ΓöÇΓöÇ Statement codegen ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    def _emit_stmt(  # noqa: PLR0911, PLR0912
        self, stmt: Statement, indent: int = 1, *, context: str = "process"
    ) -> list[str]:
        """Emit Cython lines for a statement. Returns indented lines."""
        if stmt is None:
            return []

        pad = "    " * indent
        stype = type(stmt)

        if stype is BlockingAssign:
            return self._emit_lhs_write(stmt.lhs, stmt.rhs, indent, is_nba=False)

        if stype is NonblockingAssign:
            return self._emit_lhs_write(stmt.lhs, stmt.rhs, indent, is_nba=True)

        if stype is SeqBlock:
            lines: list[str] = []
            for s in stmt.statements:
                lines.extend(self._emit_stmt(s, indent, context=context))
            return lines

        if stype is IfStatement:
            return self._emit_if(stmt, indent, context=context)

        if stype is CaseStatement:
            return self._emit_case(stmt, indent, context=context)

        if stype is ForLoop:
            return self._emit_for(stmt, indent, context=context)

        if stype is SystemTaskCall:
            return self._emit_system_task(stmt, indent, context=context)

        if stype is WhileLoop:
            return self._emit_while(stmt, indent, context=context)

        if stype is RepeatLoop:
            return self._emit_repeat(stmt, indent, context=context)

        if stype is ForeverLoop:
            return self._emit_forever(stmt, indent, context=context)

        if stype is TaskEnable:
            return self._emit_task_enable(stmt, indent)

        raise NotImplementedError(
            f"Compiled engine does not support statement type {type(stmt).__name__!r}. "
            "Use engine='vm' or engine='reference' for this construct."
        )

    def _emit_scoped(self, stmt: Statement, indent: int, *, context: str = "process") -> list[str]:
        """Emit a statement that runs on some paths only: an if or case arm, a loop body.

        A temporary hoisted inside it (`_et{n}_v = ...`) is assigned only when that
        path runs, so its entries in the node-value caches (`_et_node_vals`,
        `_et_node_masks`, keyed by expression identity) are dropped afterwards.
        Otherwise a sibling arm, or a statement after the branch, that uses the same
        expression object reads a temporary that was never assigned on its path:
        `if (a) y <= eq; else if (b) y <= eq;` with one `eq = (x == 3)` node gave
        y = 0 in the else arm. Temporaries from before the branch stay visible.
        `_et_count` is not restored, so names stay unique."""
        node_vals, node_masks = dict(self._et_node_vals), dict(self._et_node_masks)
        try:
            return self._emit_stmt(stmt, indent, context=context)
        finally:
            self._et_node_vals, self._et_node_masks = node_vals, node_masks

    def _emit_task_enable(self, stmt: TaskEnable, indent: int) -> list[str]:
        """Emit a user-defined task call."""
        from veriforge.model.ports import PortDirection

        pad = "    " * indent
        task = self._task_map.get(stmt.task_name)
        if task is None:
            return [f"{pad}pass  # unknown task: {stmt.task_name}"]

        lines: list[str] = []
        prefix = f"__task_{task.name}"
        args = stmt.arguments or []

        # Store input/inout args to local signals
        output_bindings: list[tuple[str, Expression]] = []
        for i, port in enumerate(task.ports):
            local_name = f"{prefix}.{port.name}"
            sid = self._signal_map.get(local_name)
            if sid is None:
                continue
            w = self._signal_widths[sid]
            if port.direction in (PortDirection.INPUT, PortDirection.INOUT) and i < len(args):
                # Bound like an assignment to the port (x/z bits, width,
                # signedness and wide ports included) -- it used to write
                # only the narrow value with mask 0, so an x argument read 0.
                lines.extend(self._emit_lhs_write(Identifier(local_name), args[i], indent, is_nba=False))
                if port.direction == PortDirection.INOUT:
                    output_bindings.append((local_name, args[i]))
            elif port.direction in (PortDirection.INPUT, PortDirection.INOUT):
                lines.append(f"{pad}c.val[{sid}] = 0")  # no argument
                lines.append(f"{pad}c.mask[{sid}] = 0")
            elif port.direction == PortDirection.OUTPUT:
                # (x for a 4-state port, 0 for a 2-state one, as each call
                # starts; it was 0, and wrote the narrow storage of a wide port.)
                lines.extend(self._emit_lhs_write(Identifier(local_name), output_start(port, w), indent, is_nba=False))
                if i < len(args):
                    output_bindings.append((local_name, args[i]))

        # Emit the task body inline
        if task.body:
            import copy

            body_copy = copy.deepcopy(task.body)
            local_names = {port.name for port in task.ports}
            self._remap_local_identifiers(body_copy, local_names, prefix)
            # These copied nodes die when the expansion returns. Their id()
            # keys must not remain in caches and alias a later task's nodes.
            guards = (self._call_guards, self._guard_conds, self._guard_reductions, self._guard_snapping)
            py_cache = self._py_val_cache, self._py_mask_cache
            self._call_guards, self._guard_conds = {}, set()
            self._guard_reductions, self._guard_snapping = {}, set()
            self._py_val_cache, self._py_mask_cache = {}, {}
            try:
                self._record_call_guards(body_copy)
                lines.extend(self._emit_scoped(body_copy, indent))
            finally:
                self._call_guards, self._guard_conds, self._guard_reductions, self._guard_snapping = guards
                self._py_val_cache, self._py_mask_cache = py_cache

        # Copy outputs back
        for local_name, lhs_expr in output_bindings:
            sid = self._signal_map.get(local_name)
            if sid is None:
                continue
            w = self._signal_widths[sid]
            # Create a synthetic identifier for the local signal to read from
            local_id = Identifier(local_name)
            lines.extend(self._emit_lhs_write(lhs_expr, local_id, indent, is_nba=False))

        return lines

    def _emit_lhs_write(self, lhs: Expression, rhs: Expression, indent: int, *, is_nba: bool) -> list[str]:
        """Emit assignment lines for any LHS pattern.

        The whole assignment is one temporaries scope, so a target's index
        expressions (`hit[a && b && ...] = 1`) get temporaries as well as the
        RHS; see `_expression_temporaries`.
        """
        setup: list[str] = []
        with self._expression_temporaries("    " * indent, setup):
            lines = self._emit_lhs_write_lines(lhs, rhs, indent, is_nba=is_nba)
        return [*setup, *lines]

    def _emit_lhs_write_lines(  # noqa: PLR0911, PLR0912
        self,
        lhs: Expression,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """`_emit_lhs_write` inside its temporaries scope."""
        pad = "    " * indent
        lhs_type = type(lhs)

        # ΓöÇΓöÇ Simple identifier ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ
        if lhs_type is Identifier:
            name = lhs.name
            if lhs.hierarchy:
                name = ".".join(lhs.hierarchy) + "." + name
            sid = self._signal_map.get(name)
            if sid is None:
                lhs_mid = self._mem_map.get(name)
                if lhs_mid is not None and isinstance(rhs, Identifier):
                    rhs_name = rhs.name
                    if rhs.hierarchy:
                        rhs_name = ".".join(rhs.hierarchy) + "." + rhs_name
                    rhs_mid = self._mem_map.get(rhs_name)
                    if rhs_mid is not None:
                        lhs_elem_w, lhs_depth = self._mem_info[lhs_mid]
                        rhs_elem_w, rhs_depth = self._mem_info[rhs_mid]
                        if (
                            lhs_elem_w == rhs_elem_w
                            and lhs_depth == rhs_depth
                            and self._memory_layout_matches(lhs_mid, rhs_mid)
                        ):
                            marker_sid = self._mem_marker_sigs[lhs_mid]
                            return self._emit_whole_mem_copy_lines(
                                lhs_mid, rhs_mid, marker_sid=marker_sid, indent=indent, is_nba=is_nba
                            )
                if lhs_mid is not None and isinstance(rhs, TernaryOp):
                    # `arr <= cond ? mem_a : mem_b;` whole-memory LHS with
                    # a TernaryOp RHS whose branches are themselves
                    # matching-shape memories (e.g. a registered bypass
                    # mux, `m_axis_tdata <= bypass ? s_axis_tdata :
                    # merged_tdata_wide;`). The generic `RangeSelect`-
                    # wrapping fallback further below computes the WHOLE
                    # ternary via the scalar-only `_emit_expr` before
                    # slicing each element's bit range back out of it --
                    # `_emit_expr` has no memory-identifier support, so
                    # this silently produced garbage for nearly every
                    # element. Confirmed wrong against the real
                    # `axis_dg_merge.sv` RTL. See
                    # `_emit_whole_mem_ternary_lines` (_wide_emitter.py,
                    # shared with this file's continuous-assign sibling in
                    # `_process_compiler.py`) for the fix.
                    true_mid = self._mem_map.get(rhs.true_expr.name) if isinstance(rhs.true_expr, Identifier) else None
                    false_mid = (
                        self._mem_map.get(rhs.false_expr.name) if isinstance(rhs.false_expr, Identifier) else None
                    )
                    if (
                        true_mid is not None
                        and false_mid is not None
                        and self._mem_info[true_mid] == self._mem_info[lhs_mid]
                        and self._mem_info[false_mid] == self._mem_info[lhs_mid]
                        and self._memory_layout_matches(lhs_mid, true_mid)
                        and self._memory_layout_matches(lhs_mid, false_mid)
                    ):
                        marker_sid = self._mem_marker_sigs[lhs_mid]
                        cond_expr = self._emit_expr(rhs.condition, 1)
                        return self._emit_whole_mem_ternary_lines(
                            lhs_mid,
                            cond_expr,
                            true_mid,
                            false_mid,
                            marker_sid=marker_sid,
                            indent=indent,
                            is_nba=is_nba,
                        )
                if (
                    lhs_mid is not None
                    and isinstance(rhs, AssignmentPattern)
                    and rhs.positional
                    and not rhs.named_pairs
                    and len(rhs.positional) == self._mem_info[lhs_mid][1]
                ):
                    # `arr = '{a, b, ...};` — an unkeyed positional
                    # assignment pattern. Per IEEE 1800-2017 §10.9.1, item k
                    # assigns array index k in declaration order — the SAME
                    # index order plain `arr[k]` indexing already uses, for
                    # either an ascending- or descending-declared array.
                    # This must be compiled item-by-item, NOT via the
                    # generic `RangeSelect`-wrapping fallback just below
                    # (which flattens the whole pattern into one value and
                    # slices bits `[k*elem_w, (k+1)*elem_w)` per index —
                    # the packed-array MSB-first convention, correct only
                    # for a genuine 2-D packed array's own bit layout, but
                    # WRONG for a plain unpacked array, whose "index" has
                    # no bit-position meaning at all). Confirmed wrong
                    # against the real `ibex_alu` RTL: `imd_val_d_o =
                    # '{operand_a_i, 32'h0};` (a 2-element unpacked array)
                    # previously wrote operand_a_i to index 1 and 0 to
                    # index 0 — reversed from the LRM-correct
                    # index-0/index-1 assignment.
                    lines = []
                    for k, part in enumerate(rhs.positional):
                        elem_lhs = BitSelect(target=Identifier(name), index=Literal(k))
                        lines.extend(self._emit_mem_write(elem_lhs, part, indent, is_nba=is_nba))
                    return lines
                if (
                    lhs_mid is not None
                    and self._mem_info[lhs_mid][0] > _WORD_BITS
                    and not (isinstance(rhs, Literal) and not rhs.is_x and not rhs.is_z)
                ):
                    # Evaluate a computed whole-array RHS once at the full
                    # destination width, then split it into memory words.
                    # Per-word scalar slicing cannot carry values/masks
                    # above bit 63, or safely handle overlapping sources.
                    _elem_w, depth = self._mem_info[lhs_mid]
                    parts = [BitSelect(Identifier(name), Literal(k)) for k in reversed(range(depth))]
                    wide_lines = self._emit_concat_lhs_scratch_rhs(Concatenation(parts), rhs, indent, is_nba=is_nba)
                    if wide_lines is not None:
                        return wide_lines
                if lhs_mid is not None and (
                    (isinstance(rhs, Literal) and not rhs.is_x and not rhs.is_z)
                    or self._mem_info[lhs_mid][0] <= _WORD_BITS
                ):
                    # Whole-array (memory-backed) LHS with an RHS more
                    # complex than a bare matching-shape memory-to-memory
                    # copy (the fast path just above) -- e.g. a REGISTERED
                    # whole-array ternary, `m_axis_tdata <= bypass ?
                    # s_axis_tdata : merged_tdata_wide;`. Split into one
                    # per-element write per memory index (all
                    # compile-time-constant, since `depth` is known).
                    #
                    # A constant (non-x/z) `Literal` RHS is sliced entirely
                    # in PYTHON (`rhs.value` is already known at codegen
                    # time) so each element's RHS is STILL a plain
                    # `Literal` -- critically, `_emit_mem_write`'s OWN
                    # "is this element a zero literal" fast path (routing
                    # to the wide-aware `_emit_wide_mem_zero_lines`) then
                    # still recognizes it, unlike wrapping in a
                    # `RangeSelect` (below), which defeats EVERY one of
                    # `_emit_mem_write`'s shape-specific fast paths by
                    # construction (`RangeSelect` never matches any of
                    # them) and falls through to its final, width-64-only
                    # scalar fallback -- confirmed wrong for a REAL design:
                    # `mst_ports_req_o = '0;` (a 134-bit-per-element,
                    # 2-deep array) crashed the Cython compiler
                    # ("Converting to Python object not allowed without
                    # gil") because that scalar fallback doesn't handle
                    # widths > 64 at all.
                    #
                    # For any OTHER (non-constant) RHS, the same
                    # `RangeSelect`-wrapping trick as before is still used
                    # (its target already supports an arbitrary
                    # non-Identifier expression generically, per
                    # `_emit_expr`'s own RangeSelect fallback) -- but ONLY
                    # when each element fits in that scalar fallback
                    # (`elem_w <= _WORD_BITS`); a wide element with a
                    # genuinely dynamic RHS falls through to the
                    # `NotImplementedError` raised below instead of
                    # emitting the same invalid oversized-shift Cython,
                    # matching this file's `_emit_concat_lhs` sibling fix
                    # for the identical width limitation.
                    lhs_elem_w, lhs_depth = self._mem_info[lhs_mid]
                    lines: list[str] = []
                    elem_mask_val = (1 << lhs_elem_w) - 1
                    for k in range(lhs_depth):
                        lo = k * lhs_elem_w
                        hi = lo + lhs_elem_w - 1
                        elem_lhs = BitSelect(target=Identifier(name), index=Literal(k))
                        if isinstance(rhs, Literal) and not rhs.is_x and not rhs.is_z:
                            elem_rhs: Expression = Literal((int(rhs.value) >> lo) & elem_mask_val)
                        else:
                            elem_rhs = RangeSelect(target=rhs, msb=Literal(hi), lsb=Literal(lo))
                        lines.extend(self._emit_mem_write(elem_lhs, elem_rhs, indent, is_nba=is_nba))
                    return lines
                struct_storage_range = self._resolve_struct_storage_mem_range(name)
                if struct_storage_range is not None:
                    mem_lhs, msb, lsb = struct_storage_range
                    return self._emit_mem_range_write(mem_lhs, msb, lsb, rhs, indent, is_nba=is_nba)
                struct_info = self._resolve_struct_access(name)
                if struct_info is not None:
                    base_sid, offset, field_width = struct_info
                    base_w = self._signal_widths[base_sid]
                    rhs_sid = None
                    if isinstance(rhs, Identifier):
                        rhs_name = rhs.name
                        if rhs.hierarchy:
                            rhs_name = ".".join(rhs.hierarchy) + "." + rhs_name
                        rhs_sid = self._signal_map.get(rhs_name)
                    if rhs_sid is not None and self._signal_widths[rhs_sid] == field_width:
                        call = self._whole_stage_call(
                            "insert_signal",
                            is_nba=is_nba,
                            src_sid=rhs_sid,
                            args=f"{base_sid}, {offset}, {rhs_sid}, {field_width}",
                        )
                        return [f"{pad}{call}"]
                    rhs_source = self._resolve_signal_slice_source(rhs)
                    if field_width > _WORD_BITS and rhs_source is not None and self._slice_covers(rhs, field_width):
                        rhs_source_sid, rhs_source_lsb = rhs_source
                        call = self._whole_stage_call(
                            "insert_signal_slice",
                            is_nba=is_nba,
                            src_sid=rhs_source_sid,
                            args=f"{base_sid}, {offset}, {rhs_source_sid}, <int>({rhs_source_lsb}), {field_width}",
                        )
                        return [f"{pad}{call}"]
                    rhs_mem_source = self._resolve_memory_slice_source(rhs)
                    if field_width > _WORD_BITS and rhs_mem_source is not None:
                        rhs_mid, _rhs_idx, _rhs_lsb = rhs_mem_source
                        if self._mem_info[rhs_mid][0] > _WORD_BITS:
                            return self._emit_signal_mem_rhs_source_lines(
                                base_sid,
                                str(offset),
                                rhs_mem_source,
                                str(field_width),
                                indent,
                                is_nba=is_nba,
                            )
                    setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(rhs, field_width, pad)
                    if field_width <= _WORD_BITS:
                        helper = "_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word"
                        return [
                            *setup,
                            f"{pad}{helper}(c, {base_sid}, {offset}, {field_width}, <unsigned long long>(({rhs_val}) & wmask({field_width})), <unsigned long long>(({rhs_mask}) & wmask({field_width})))",
                        ]
                    fmask = _cy_lit((1 << field_width) - 1)
                    clear_mask = _cy_lit((1 << base_w) - 1 ^ ((1 << field_width) - 1) << offset)
                    if is_nba:
                        return [
                            *setup,
                            f"{pad}_sfv = ({rhs_val}) & {fmask}",
                            f"{pad}c.nba_val[{base_sid}] = (c.val[{base_sid}] & {clear_mask}) | (_sfv << {offset})",
                            f"{pad}c.nba_mask[{base_sid}] = 0",
                            f"{pad}mark_nba(c, {base_sid})",
                            f"{pad}c.nba_pending = 1",
                        ]
                    return [
                        *setup,
                        f"{pad}_sfv = ({rhs_val}) & {fmask}",
                        f"{pad}_cdv = (c.val[{base_sid}] & {clear_mask}) | (_sfv << {offset})",
                        f"{pad}if _cdv != c.val[{base_sid}] or c.mask[{base_sid}]:",
                        f"{pad}    c.val[{base_sid}] = _cdv",
                        f"{pad}    c.mask[{base_sid}] = 0",
                        f"{pad}    mark_dirty(c, {base_sid})",
                    ]
                # Local loop variable assignment ΓÇö use width 64 so
                # wmask(64) == -1 and masking is effectively a no-op,
                # preserving signed semantics for downward-counting loops.
                lv = self._local_vars.get(name)
                if lv is not None:
                    rhs_val = self._emit_expr(rhs, 64)
                    return [f"{pad}{lv} = ({rhs_val})"]
                if lhs.hierarchy:
                    # An upward reference with nothing above it, as when a
                    # module that writes `top.pass` is simulated as the top:
                    # nothing can read the write back, so drop it, as the
                    # other engines do (they keep it in a 1-bit signal that
                    # nothing else reads).
                    return [f"{pad}pass"]
                raise NotImplementedError(
                    f"Compiled engine cannot resolve LHS identifier {name!r}: "
                    "not a module signal or local loop variable."
                )
            lhs_w = self._signal_widths[sid]
            if sid in self._z_sids and self._resolve_struct_access(name) is None:
                lines = self._emit_z_store_lines(sid, rhs, indent, is_nba=is_nba)
                if lines is not None:
                    return lines
            if isinstance(rhs, Identifier):
                lines = self._emit_wide_signal_copy_lines(sid, rhs, indent=indent, is_nba=is_nba)
                if lines is not None:
                    return lines
                rhs_name = rhs.name
                if rhs.hierarchy:
                    rhs_name = ".".join(rhs.hierarchy) + "." + rhs_name
                struct_info = self._resolve_struct_access(rhs_name)
                if struct_info is not None:
                    base_sid, offset, field_width = struct_info
                    helper = "_whole_stage_slice_width_signal" if is_nba else "_whole_assign_slice_width_signal"
                    return [f"{pad}{helper}(c, {sid}, {base_sid}, {offset}, {field_width})"]
            if isinstance(rhs, RangeSelect) and isinstance(rhs.target, Identifier):
                target_name = rhs.target.name
                if rhs.target.hierarchy:
                    target_name = ".".join(rhs.target.hierarchy) + "." + target_name
                struct_info = self._resolve_struct_access(target_name)
                if struct_info is not None:
                    base_sid, offset, _field_width = struct_info
                    helper = "_whole_stage_slice_width_signal" if is_nba else "_whole_assign_slice_width_signal"
                    if isinstance(rhs.msb, Literal) and isinstance(rhs.lsb, Literal):
                        sel_lsb = int(rhs.lsb.value)
                        sel_w = int(rhs.msb.value) - sel_lsb + 1
                        return [f"{pad}{helper}(c, {sid}, {base_sid}, {offset + sel_lsb}, {sel_w})"]
                    lsb_expr = self._emit_expr(rhs.lsb, 32)
                    msb_expr = self._emit_expr(rhs.msb, 32)
                    return [
                        f"{pad}{helper}(c, {sid}, {base_sid}, {offset} + ({lsb_expr}), (({msb_expr}) - ({lsb_expr}) + 1))"
                    ]
            if isinstance(rhs, PartSelect) and isinstance(rhs.target, Identifier):
                target_name = rhs.target.name
                if rhs.target.hierarchy:
                    target_name = ".".join(rhs.target.hierarchy) + "." + target_name
                rhs_sid = self._signal_map.get(target_name)
                part_w = _const_int(rhs.width, self._param_env)
                if rhs_sid is not None and (
                    lhs_w > _WORD_BITS
                    or self._signal_widths[rhs_sid] > _WORD_BITS
                    or part_w is None
                    or part_w > _WORD_BITS
                ):
                    helper = "_whole_stage_slice_width_signal" if is_nba else "_whole_assign_slice_width_signal"
                    width_expr = (
                        str(part_w) if part_w is not None else self._emit_expr(rhs.width, self._expr_width(rhs.width))
                    )
                    base_expr = self._emit_select_base(rhs.base)
                    sig_base = self._signal_bases.get(target_name, 0)
                    if rhs.direction == "+:":
                        lsb_expr = f"(({base_expr}) - {sig_base})"
                    else:
                        lsb_expr = f"(({base_expr}) - ({width_expr}) + 1 - {sig_base})"
                    return [f"{pad}{helper}(c, {sid}, {rhs_sid}, {lsb_expr}, {width_expr})"]
                struct_info = self._resolve_struct_access(target_name)
                if struct_info is not None:
                    base_sid, offset, _field_width = struct_info
                    helper = "_whole_stage_slice_width_signal" if is_nba else "_whole_assign_slice_width_signal"
                    base_expr = self._emit_select_base(rhs.base)
                    if isinstance(rhs.width, Literal):
                        width_expr = str(int(rhs.width.value))
                    else:
                        width_expr = self._emit_expr(rhs.width, 32)
                    if rhs.direction == "+:":
                        lsb_expr = f"{offset} + ({base_expr})"
                    else:
                        lsb_expr = f"{offset} + ({base_expr}) - ({width_expr}) + 1"
                    return [f"{pad}{helper}(c, {sid}, {base_sid}, {lsb_expr}, {width_expr})"]
            lines = self._emit_signed_literal_xor_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            lines = self._emit_signed_identifier_xor_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            lines = self._emit_signed_binop_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            lines = self._emit_signed_signal_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            # Legacy shift-after-multiply matchers come before the recursive emitter so the
            # double-width primitives (_whole_assign_mul_signal_shr, _whole_assign_mul_const_shr)
            # are used for (a*b)>>N and (a*K)>>N, matching the reference engine's double-width
            # x-propagation semantics for multiplication.
            lines = self._emit_wide_signal_binop_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            lines = self._emit_wide_mul_const_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            # ── New recursive wide emitter (Phase 1) ──────────────────────
            lines = self._emit_wide_lhs_write_new(sid, rhs, indent, is_nba=is_nba)
            if lines is not None:
                return lines
            # ! (logical NOT) before shift — not handled by recursive emitter
            lines = self._emit_wide_lnot_shift_lines(sid, rhs, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines
            assign_width = self._signal_widths[sid]
            lines = self._emit_wide_py_bits_lines(sid, rhs, eval_width=assign_width, indent=indent, is_nba=is_nba)
            if lines is not None:
                return lines

            # Neither wide emitter could handle this RHS -- the code below
            # is a LAST-RESORT narrow-scalar path that only ever writes
            # `c.val`/`c.nba_val` (+ mask), correct ONLY when the
            # destination's real width is <= _WORD_BITS (those ARE its
            # storage in that case). For a genuinely wide destination, the
            # real storage is `c.wide_val`/`c.wide_offset`, which this path
            # never touches -- so the assignment would silently compile to
            # code that writes nowhere the signal is actually read from,
            # leaving it stuck at its prior value forever with no error.
            # Mirrors the identical guard in `_process_compiler.py`'s
            # continuous-assign fallback; deliberately general, not tied to
            # any specific unsupported RHS shape.
            if self._signal_widths[sid] > _WORD_BITS:
                raise NotImplementedError(
                    f"Compiled engine: {'nonblocking' if is_nba else 'blocking'} assignment to "
                    f"'{name}' ({self._signal_widths[sid]} bits) has an RHS shape not yet "
                    f"supported for a destination wider than {_WORD_BITS} bits. Use engine='vm' "
                    f"or engine='reference' for this design, or simplify the expression."
                )

            with self._fresh_expression_scope() as pending:
                rhs_val = self._emit_expr(rhs, assign_width)
                rhs_mask = self._emit_mask_expr(rhs, assign_width)
            et_lines = [f"{pad}{t}" for t in pending]
            assign_rhs = f"({rhs_val}) & wmask({self._signal_widths[sid]})"
            assign_mask = f"({rhs_mask}) & wmask({self._signal_widths[sid]})"
            if is_nba:
                return [
                    *et_lines,
                    f"{pad}c.nba_val[{sid}] = {assign_rhs}",
                    f"{pad}c.nba_mask[{sid}] = {assign_mask}",
                    f"{pad}mark_nba(c, {sid})",
                    f"{pad}c.nba_pending = 1",
                ]
            return [
                *et_lines,
                f"{pad}_cdv = {assign_rhs}",
                f"{pad}_cdm = {assign_mask}",
                f"{pad}if _cdv != c.val[{sid}] or _cdm != c.mask[{sid}]:",
                f"{pad}    c.val[{sid}] = _cdv",
                f"{pad}    c.mask[{sid}] = _cdm",
                f"{pad}    mark_dirty(c, {sid})",
            ]

        # ΓöÇΓöÇ BitSelect ΓÇö memory or scalar bit ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ
        if lhs_type is BitSelect:
            if self._resolve_memory_element_expr(lhs) is not None:
                return self._emit_mem_write(lhs, rhs, indent, is_nba=is_nba)
            if isinstance(lhs.target, Identifier):
                struct_mem_range = self._resolve_struct_storage_mem_select_range(lhs.target, lhs.index, lhs.index)
                if struct_mem_range is not None:
                    mem_lhs, bit_expr_msb, bit_expr_lsb = struct_mem_range
                    return self._emit_mem_range_write(mem_lhs, bit_expr_msb, bit_expr_lsb, rhs, indent, is_nba=is_nba)
                if self._resolve_struct_access(self._identifier_name(lhs.target)) is not None:
                    return self._emit_range_write(lhs.target, lhs.index, lhs.index, rhs, indent, is_nba=is_nba)
            mem_target = self._resolve_memory_element_access(lhs.target, write=True)
            if mem_target is not None:
                mid, idx, name, _indices = mem_target
                marker_sid = self._mem_marker_sigs[mid]
                bit = self._emit_index_expr(lhs.index)
                bit_base = self._memory_bases.get(name, 0)
                if bit_base != 0:
                    bit = f"(({bit}) - {bit_base})"
                setup, rhs_val, rhs_mask = self._emit_rhs_low_word(rhs, 1, indent)
                return setup + self._emit_mem_bit_write_lines(
                    mid,
                    idx,
                    bit,
                    rhs_val,
                    rhs_mask,
                    marker_sid=marker_sid,
                    indent=indent,
                    is_nba=is_nba,
                    track_change=False,
                )
            # Scalar bit-select: read-modify-write
            if isinstance(lhs.target, Identifier):
                sid = self._signal_map.get(self._identifier_name(lhs.target))
                if sid is None:
                    raise NotImplementedError(
                        f"Compiled engine cannot resolve bit-select target "
                        f"{self._identifier_name(lhs.target)!r}: signal not found."
                    )
                lhs_w = self._signal_widths[sid]
                idx = self._emit_index_expr(lhs.index)
                # Adjust for non-zero base offset
                sig_base = self._signal_bases.get(self._identifier_name(lhs.target), 0)
                if sig_base != 0:
                    idx = f"(({idx}) - {sig_base})"
                raw = sid in self._z_sids  # (keep a z: see _emit_z_store_lines)
                if raw:
                    rhs = isolate_operators(rhs)
                setup, rhs_val, rhs_mask = self._emit_rhs_low_word(rhs, 1, indent)
                if lhs_w > _WORD_BITS:
                    helper = "_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word"
                    return [
                        *setup,
                        f"{pad}{helper}(c, {sid}, <int>({idx}), 1, <unsigned long long>(({rhs_val}) & 1),"
                        f" <unsigned long long>(({rhs_mask}) & 1))",
                    ]
                # A bit outside the signal (or an x index, _X_INDEX) writes
                # nothing: `1 << 64` is undefined in C and wrapped on x86
                # (r[64] of a 64-bit reg wrote bit 0).
                return [
                    *setup,
                    f"{pad}_rmw_msb = ({idx})",
                    f"{pad}if 0 <= _rmw_msb < {lhs_w}:",
                    *self._narrow_partial_write_lines(
                        sid,
                        "(<long long>1 << _rmw_msb)",
                        f"((({rhs_mask}) & 1) << _rmw_msb)",
                        rhs_val,
                        "1",
                        "_rmw_msb",
                        pad + "    ",
                        is_nba,
                        raw=raw,
                    ),
                ]
            raise NotImplementedError(
                f"Compiled engine does not support bit-select write on "
                f"{type(lhs.target).__name__!r} target. "
                "Use engine='vm' for this construct."
            )

        # ΓöÇΓöÇ RangeSelect ΓÇö a[msb:lsb] = val ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ
        if lhs_type is RangeSelect:
            if self._resolve_memory_element_expr(lhs.target) is not None:
                return self._emit_mem_range_write(lhs.target, lhs.msb, lhs.lsb, rhs, indent, is_nba=is_nba)
            return self._emit_range_write(lhs.target, lhs.msb, lhs.lsb, rhs, indent, is_nba=is_nba)

        # ΓöÇΓöÇ PartSelect ΓÇö a[base +: width] = val ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ
        if lhs_type is PartSelect:
            if self._resolve_memory_element_expr(lhs.target) is not None:
                if isinstance(lhs.width, Literal):
                    pw = int(lhs.width.value)
                else:
                    pw = _const_int(lhs.width, self._param_env)
                    if pw is None:
                        pw = 1
                if isinstance(lhs.base, Literal):
                    if lhs.direction == "+:":
                        lsb_expr = lhs.base
                        msb_expr = lhs.base if pw == 1 else BinaryOp("+", lhs.base, Literal(pw - 1, width=32))
                    else:
                        msb_expr = lhs.base
                        lsb_expr = lhs.base if pw == 1 else BinaryOp("-", lhs.base, Literal(pw - 1, width=32))
                    return self._emit_mem_range_write(lhs.target, msb_expr, lsb_expr, rhs, indent, is_nba=is_nba)
                # A dynamic base: signed and x-aware (see `_emit_select_base`).
                base = self._emit_select_base(lhs.base)
                part_lsb = base if lhs.direction == "+:" else f"(({base}) - {pw - 1})"
                return self._emit_mem_range_write(
                    lhs.target, lhs.base, lhs.base, rhs, indent, is_nba=is_nba, part_lsb=part_lsb, part_w=pw
                )
            struct_storage_target = False
            if isinstance(lhs.target, Identifier):
                struct_storage_target = (
                    self._resolve_struct_storage_mem_range(self._identifier_name(lhs.target)) is not None
                )
            # Determine base offset for non-zero base signals
            ps_sig_base = 0
            if isinstance(lhs.target, Identifier):
                ps_sig_base = self._signal_bases.get(lhs.target.name, 0)
            if isinstance(lhs.width, Literal):
                pw = int(lhs.width.value)
                if lhs.direction == "+:" and not struct_storage_target:
                    # msb = base + width - 1, lsb = base
                    if isinstance(lhs.base, Literal):
                        base_v = int(lhs.base.value) - ps_sig_base
                        return self._emit_range_write_const(
                            lhs.target,
                            base_v + pw - 1,
                            base_v,
                            rhs,
                            indent,
                            is_nba=is_nba,
                        )
                elif lhs.direction == "-:" and not struct_storage_target:
                    # "-:" direction: msb = base, lsb = base - width + 1
                    if isinstance(lhs.base, Literal):
                        base_v = int(lhs.base.value) - ps_sig_base
                        return self._emit_range_write_const(
                            lhs.target,
                            base_v,
                            base_v - pw + 1,
                            rhs,
                            indent,
                            is_nba=is_nba,
                        )
            # Dynamic part-select: use expression-based range write
            return self._emit_range_write_dynamic_part(lhs, rhs, indent, is_nba=is_nba)

        # ΓöÇΓöÇ Concatenation ΓÇö {a, b, c} = val ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ
        if lhs_type is Concatenation:
            return self._emit_concat_lhs(lhs, rhs, indent, is_nba=is_nba)

        raise NotImplementedError(
            f"Compiled engine does not support LHS type {lhs_type.__name__!r}. Use engine='vm' for this construct."
        )

    def _emit_z_store_lines(self, sid: int, rhs: Expression, indent: int, *, is_nba: bool) -> list[str] | None:
        """A whole-signal store into a signal that may hold z (`_z_sids`):
        the raw bits of data movement, with val cleared under the mask for
        each operator result in it (`isolate_operators`), so a z survives as
        it does on the other engines. None: not handled (the caller's own
        paths store x for z)."""
        pad = "    " * indent
        rhs = isolate_operators(rhs)
        w = self._signal_widths[sid]
        if w > _WORD_BITS or self._rhs_needs_wide_eval(rhs):
            return self._emit_wide_lhs_write_new(sid, rhs, indent, is_nba=is_nba, raw=True)
        with self._fresh_expression_scope() as pending:
            val = self._emit_expr(rhs, w)
            mask = self._emit_mask_expr(rhs, w)
        lines = [f"{pad}{t}" for t in pending]
        if is_nba:
            return [
                *lines,
                f"{pad}c.nba_val[{sid}] = ({val}) & wmask({w})",
                f"{pad}c.nba_mask[{sid}] = ({mask}) & wmask({w})",
                f"{pad}mark_nba(c, {sid})",
                f"{pad}c.nba_pending = 1",
            ]
        n = self._next_temp_index()
        return [
            *lines,
            f"{pad}cdef long long _zv{n} = ({val}) & wmask({w})",
            f"{pad}cdef long long _zm{n} = ({mask}) & wmask({w})",
            f"{pad}if _zv{n} != c.val[{sid}] or _zm{n} != c.mask[{sid}]:",
            f"{pad}    c.val[{sid}] = _zv{n}",
            f"{pad}    c.mask[{sid}] = _zm{n}",
            f"{pad}    mark_dirty(c, {sid})",
        ]

    def _emit_range_write(  # noqa: PLR0913
        self,
        target: Expression,
        msb_expr: Expression,
        lsb_expr: Expression,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """Emit range-select LHS write: target[msb:lsb] = rhs."""
        if isinstance(target, Identifier):
            struct_signal_range = self._resolve_struct_signal_select_range(target, msb_expr, lsb_expr)
            if struct_signal_range is not None:
                sid, abs_msb_expr, abs_lsb_expr = struct_signal_range
                return self._emit_range_write_sid(sid, abs_msb_expr, abs_lsb_expr, rhs, indent, is_nba=is_nba)
            struct_mem_range = self._resolve_struct_storage_mem_select_range(target, msb_expr, lsb_expr)
            if struct_mem_range is not None:
                mem_lhs, abs_msb_expr, abs_lsb_expr = struct_mem_range
                return self._emit_mem_range_write(mem_lhs, abs_msb_expr, abs_lsb_expr, rhs, indent, is_nba=is_nba)
            sid = self._signal_map.get(self._identifier_name(target))
            if sid is not None:
                return self._emit_range_write_sid(sid, msb_expr, lsb_expr, rhs, indent, is_nba=is_nba)
            raise NotImplementedError(
                f"Compiled engine cannot resolve range-select target "
                f"{self._identifier_name(target)!r}: signal not found."
            )
        raise NotImplementedError(
            f"Compiled engine does not support range-select write on "
            f"{type(target).__name__!r} target. "
            "Use engine='vm' for this construct."
        )

    def _emit_range_write_sid(  # noqa: PLR0913
        self,
        sid: int,
        msb_expr: Expression,
        lsb_expr: Expression,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
        part_lsb: str | None = None,
        part_w: int = 1,
    ) -> list[str]:
        """Emit range-select LHS write targeting a resolved signal ID."""
        sig_base = self._signal_bases.get(self._signal_names[sid], 0)
        if part_lsb is not None:
            # A `+:`/`-:` part select (see `_emit_range_write_dynamic_part`):
            # msb/lsb computed here, signed.
            return self._emit_range_write_general(
                sid, f"(({part_lsb}) + {part_w - 1})", part_lsb, rhs, indent, is_nba=is_nba
            )
        rhs_source = self._resolve_signal_slice_source(rhs) if self._signal_widths[sid] > _WORD_BITS else None
        rhs_mem_source = self._resolve_memory_slice_source(rhs) if self._signal_widths[sid] > _WORD_BITS else None
        if (
            isinstance(msb_expr, Literal)
            and isinstance(lsb_expr, Literal)
            and not self._slice_covers(rhs, abs(int(msb_expr.value) - int(lsb_expr.value)) + 1)
        ):
            rhs_source = rhs_mem_source = None  # (see _slice_covers)
        if rhs_source is not None or rhs_mem_source is not None:
            if isinstance(msb_expr, Literal) and isinstance(lsb_expr, Literal):
                lsb_str = str(int(lsb_expr.value) - sig_base)
                width_expr = str(int(msb_expr.value) - int(lsb_expr.value) + 1)
            else:
                msb = self._emit_expr(msb_expr, 32)
                lsb = self._emit_expr(lsb_expr, 32)
                if sig_base != 0:
                    msb = f"(({msb}) - {sig_base})"
                    lsb = f"(({lsb}) - {sig_base})"
                lsb_str = lsb
                width_expr = f"(({msb}) - ({lsb}) + 1)"
            if rhs_source is not None:
                rhs_source_sid, rhs_source_lsb = rhs_source
                pad = "    " * indent
                call = self._whole_stage_call(
                    "insert_signal_slice",
                    is_nba=is_nba,
                    src_sid=rhs_source_sid,
                    args=f"{sid}, <int>({lsb_str}), {rhs_source_sid}, <int>({rhs_source_lsb}), {width_expr}",
                )
                return [f"{pad}{call}"]
            if rhs_mem_source is not None:
                rhs_mid, rhs_idx, rhs_lsb = rhs_mem_source
                if self._mem_info[rhs_mid][0] > _WORD_BITS:
                    return self._emit_signal_mem_rhs_source_lines(
                        sid,
                        lsb_str,
                        rhs_mem_source,
                        width_expr,
                        indent,
                        is_nba=is_nba,
                    )
                # Narrow-element memory source, dynamic msb/lsb -- same
                # reasoning as the constant-bounds path in
                # `_emit_range_write_const_sid`: a single direct
                # `_whole_assign_insert_word` from the element's own raw
                # (narrow) storage, masked/shifted at runtime since the
                # width here isn't a compile-time constant.
                helper = "_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word"
                pad = "    " * indent
                val_expr = (
                    f"((<unsigned long long>c.mem_{rhs_mid}_val[({rhs_idx})]) >> ({rhs_lsb})) & wmask({width_expr})"
                )
                mask_expr = (
                    f"((<unsigned long long>c.mem_{rhs_mid}_mask[({rhs_idx})]) >> ({rhs_lsb})) & wmask({width_expr})"
                )
                return [f"{pad}{helper}(c, {sid}, <int>({lsb_str}), <int>({width_expr}), {val_expr}, {mask_expr})"]
        if isinstance(msb_expr, Literal) and isinstance(lsb_expr, Literal):
            return self._emit_range_write_const_sid(
                sid,
                int(msb_expr.value) - sig_base,
                int(lsb_expr.value) - sig_base,
                rhs,
                indent,
                is_nba=is_nba,
            )
        msb = self._emit_expr(msb_expr, 32)
        lsb = self._emit_expr(lsb_expr, 32)
        if sig_base != 0:
            msb = f"(({msb}) - {sig_base})"
            lsb = f"(({lsb}) - {sig_base})"
        return self._emit_range_write_general(sid, msb, lsb, rhs, indent, is_nba=is_nba)

    def _emit_range_write_general(  # noqa: PLR0913
        self, sid: int, msb: str, lsb: str, rhs: Expression, indent: int, *, is_nba: bool
    ) -> list[str]:
        """`_emit_range_write_sid`'s general (runtime msb/lsb) case."""
        pad = "    " * indent
        lhs_w = self._signal_widths[sid]
        if lhs_w > _WORD_BITS:
            return [
                f"{pad}_rmw_msb = ({msb})",
                f"{pad}_rmw_lsb = ({lsb})",
                *self._emit_wide_range_insert_lines(
                    sid, "_rmw_lsb", "(_rmw_msb - _rmw_lsb + 1)", lhs_w, rhs, indent, is_nba=is_nba
                ),
            ]
        raw = sid in self._z_sids  # (keep a z: see _emit_z_store_lines)
        if raw:
            rhs = isolate_operators(rhs)
        setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(rhs, lhs_w, pad)
        # Only the bits within the signal are written (IEEE 1364 5.2.1): a
        # range starting below bit 0 drops the value's low bits, and one
        # entirely outside writes nothing. (A negative lsb used to shift by
        # a negative amount -- undefined -- and write nothing.)
        rhs_val = f"<long long>(<unsigned long long>({rhs_val}) >> _rmw_drop)"
        rhs_mask = f"<long long>(<unsigned long long>({rhs_mask}) >> _rmw_drop)"
        return [
            *setup,
            f"{pad}_rmw_msb = ({msb})",
            f"{pad}_rmw_lsb = ({lsb})",
            f"{pad}_rmw_drop = 0",
            f"{pad}if _rmw_lsb < 0:",
            f"{pad}    _rmw_drop = -_rmw_lsb",
            f"{pad}    _rmw_lsb = 0",
            f"{pad}if _rmw_msb >= {lhs_w}:",
            f"{pad}    _rmw_msb = {lhs_w - 1}",
            f"{pad}if _rmw_msb >= _rmw_lsb and _rmw_drop < 64:",
            f"{pad}    _rmw_mask = wmask(_rmw_msb - _rmw_lsb + 1) << _rmw_lsb",
            *self._narrow_partial_write_lines(
                sid,
                "_rmw_mask",
                f"(({rhs_mask}) << _rmw_lsb) & _rmw_mask",
                rhs_val,
                "wmask(_rmw_msb - _rmw_lsb + 1)",
                "_rmw_lsb",
                pad + "    ",
                is_nba,
                raw=raw,
            ),
        ]

    def _emit_range_write_const(  # noqa: PLR0913
        self,
        target: Expression,
        msb_val: int,
        lsb_val: int,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """Emit range-select LHS write with constant msb/lsb."""
        pad = "    " * indent
        if not isinstance(target, Identifier):
            raise NotImplementedError(
                f"Compiled engine does not support constant range-select write on "
                f"{type(target).__name__!r} target. "
                "Use engine='vm' for this construct."
            )
        struct_signal_range = self._resolve_struct_signal_select_range(
            target, Literal(msb_val, width=32), Literal(lsb_val, width=32)
        )
        if struct_signal_range is not None:
            sid, abs_msb_expr, abs_lsb_expr = struct_signal_range
            assert isinstance(abs_msb_expr, Literal)
            assert isinstance(abs_lsb_expr, Literal)
            return self._emit_range_write_const_sid(
                sid,
                int(abs_msb_expr.value),
                int(abs_lsb_expr.value),
                rhs,
                indent,
                is_nba=is_nba,
            )
        sid = self._signal_map.get(self._identifier_name(target))
        if sid is None:
            raise NotImplementedError(
                f"Compiled engine cannot resolve range-select target "
                f"{self._identifier_name(target)!r}: signal not found."
            )
        sig_base = self._signal_bases.get(self._signal_names[sid], 0)
        return self._emit_range_write_const_sid(sid, msb_val - sig_base, lsb_val - sig_base, rhs, indent, is_nba=is_nba)

    def _emit_range_write_const_sid(  # noqa: PLR0913
        self,
        sid: int,
        msb_val: int,
        lsb_val: int,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """Emit range-select LHS write with constant msb/lsb targeting a resolved signal ID."""
        pad = "    " * indent
        sel_w = msb_val - lsb_val + 1
        if self._signal_widths[sid] > _WORD_BITS:
            rhs_source = self._resolve_signal_slice_source(rhs)
            if rhs_source is not None and self._slice_covers(rhs, sel_w):
                rhs_source_sid, rhs_source_lsb = rhs_source
                call = self._whole_stage_call(
                    "insert_signal_slice",
                    is_nba=is_nba,
                    src_sid=rhs_source_sid,
                    args=f"{sid}, {lsb_val}, {rhs_source_sid}, <int>({rhs_source_lsb}), {sel_w}",
                )
                return [f"{pad}{call}"]
            rhs_mem_source = self._resolve_memory_slice_source(rhs)
            if rhs_mem_source is not None:
                rhs_mid, rhs_idx, rhs_lsb = rhs_mem_source
                if self._mem_info[rhs_mid][0] > _WORD_BITS:
                    return self._emit_signal_mem_rhs_source_lines(
                        sid,
                        str(lsb_val),
                        rhs_mem_source,
                        str(sel_w),
                        indent,
                        is_nba=is_nba,
                    )
                # Narrow-element memory (fits in one native word) feeding
                # a wide (>64-bit) destination signal: falling through to
                # the plain `_emit_expr`/`c.val[sid]` path below would be
                # wrong -- `c.val`/`c.mask` are the *narrow* (<=64-bit)
                # signal storage, not the real storage for a signal this
                # wide. `_wmem{mid}_extract_val/_extract_mask` (used by
                # `_emit_signal_mem_rhs_source_lines` above) aren't even
                # generated for a narrow-element memory, so a single
                # direct `_whole_assign_insert_word` call from the
                # element's own raw storage is both correct and simpler
                # than that chunked path (a narrow element always fits in
                # one word, no chunking loop needed).
                helper = "_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word"
                pad = "    " * indent
                sel_mask = _cy_hex((1 << sel_w) - 1)
                val_expr = f"((<unsigned long long>c.mem_{rhs_mid}_val[({rhs_idx})]) >> ({rhs_lsb})) & {sel_mask}"
                mask_expr = f"((<unsigned long long>c.mem_{rhs_mid}_mask[({rhs_idx})]) >> ({rhs_lsb})) & {sel_mask}"
                return [f"{pad}{helper}(c, {sid}, {lsb_val}, {sel_w}, {val_expr}, {mask_expr})"]
            return self._emit_wide_range_insert_lines(sid, str(lsb_val), str(sel_w), sel_w, rhs, indent, is_nba=is_nba)
        raw = sid in self._z_sids  # (keep a z: see _emit_z_store_lines)
        if raw:
            rhs = isolate_operators(rhs)
        setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(rhs, sel_w, pad)
        range_mask = _cy_hex(((1 << sel_w) - 1) << lsb_val)
        sel_mask = _cy_hex((1 << sel_w) - 1)
        return setup + self._narrow_partial_write_lines(
            sid,
            range_mask,
            f"(({rhs_mask}) & {sel_mask}) << {lsb_val}",
            rhs_val,
            sel_mask,
            str(lsb_val),
            pad,
            is_nba,
            raw=raw,
        )

    @staticmethod
    def _narrow_partial_write_lines(  # noqa: PLR0913
        sid: int,
        range_mask: str,
        part_mask: str,
        rhs_val: str,
        sel_mask: str,
        lsb: str,
        pad: str,
        is_nba: bool,  # noqa: FBT001
        *,
        raw: bool = False,
    ) -> list[str]:
        """Bit/range write into a narrow signal: replace the *range_mask*
        bits of both value and X/Z mask, keeping every other bit (and its
        X/Z state) as it was. *part_mask* is the RHS's X/Z mask already
        positioned at the range. Value bits under X/Z are cleared (x), the
        same convention as ``Value`` and the concat-LHS path, unless *raw*
        (a signal that may hold z: they are its z bits).

        These writes used to set the whole signal's mask to 0: an X written
        into the range became 0, and so did every X bit outside it (e.g.
        ``r[0] <= 1;`` on an all-X ``r`` gave ``8'b00000001``).
        """
        if is_nba:
            base_v = f"(c.nba_val[{sid}] if c.nba_bit[{sid}] else c.val[{sid}])"
            base_m = f"(c.nba_mask[{sid}] if c.nba_bit[{sid}] else c.mask[{sid}])"
        else:
            base_v = f"c.val[{sid}]"
            base_m = f"c.mask[{sid}]"
        new_m = f"({base_m} & ~{range_mask}) | _clhs"
        new_v = f"(({base_v} & ~{range_mask}) | ((({rhs_val}) & {sel_mask}) << {lsb}))"
        if not raw:
            new_v = f"({new_v}) & ~_clhs"
        lines = [f"{pad}_clhs = {part_mask}"]
        if is_nba:
            return [
                *lines,
                f"{pad}_cdm = {new_m}",
                f"{pad}c.nba_val[{sid}] = {new_v}",
                f"{pad}c.nba_mask[{sid}] = _cdm",
                f"{pad}mark_nba(c, {sid})",
                f"{pad}c.nba_pending = 1",
            ]
        return [
            *lines,
            f"{pad}_cdm = {new_m}",
            f"{pad}_cdv = {new_v}",
            f"{pad}if _cdv != c.val[{sid}] or _cdm != c.mask[{sid}]:",
            f"{pad}    c.val[{sid}] = _cdv",
            f"{pad}    c.mask[{sid}] = _cdm",
            f"{pad}    mark_dirty(c, {sid})",
        ]

    @contextmanager
    def _expression_temporaries(self, pad: str, setup: list[str]) -> Iterator[None]:
        """Enable expression temporaries for the expressions emitted inside.

        The value and mask formulas of `&&`, `||`, comparisons and `?:`
        repeat their operands' value and mask text, so without temporaries
        (`_et_pending` set) a chain of them doubles or worse per term: an
        8-term `&&` written to `hit[i]` generated 30 MB of Cython, a 10-term
        one 600 MB. Whole-signal assignments and `if` conditions always had
        a scope; bit, range, part-select, memory and concatenation targets,
        loop and `case` expressions and `$display` arguments did not.

        The temporaries' lines are appended to *setup* (indented by *pad*),
        which the caller places before the code using the expressions. Only
        open this around expressions, never around nested statements:
        their temporaries would be hoisted above them. Inside an enclosing
        scope the temporaries go to it instead. A new scope gets a fresh
        node cache (an entry may name a temporary of another statement or
        process function) but keeps the running count, so names stay
        unique in the function.
        """
        if self._et_pending is not None:
            yield
            return
        with self._fresh_expression_scope() as pending:
            yield
            setup.extend(f"{pad}{line}" for line in pending)

    @contextmanager
    def _fresh_expression_scope(self) -> Iterator[list[str]]:
        """A new temporaries scope, also inside another one; yields the list
        its temporaries' lines (unindented) are appended to.

        For an emitter that produces its own lines and may give up (return
        None) after emitting: its temporaries go with its lines, or nowhere.
        The node caches start empty and are restored afterwards (an entry
        names a temporary, or text that uses one, of this scope only); the
        running `_et_count` is kept, so names stay unique in the function.
        """
        saved = (self._et_pending, self._et_node_vals, self._et_node_masks)
        pending: list[str] = []
        self._et_pending, self._et_node_vals, self._et_node_masks = pending, {}, {}
        try:
            yield pending
        finally:
            self._et_pending, self._et_node_vals, self._et_node_masks = saved

    def _emit_scoped_value_mask(self, rhs: Expression, width: int, pad: str) -> tuple[list[str], str, str]:
        """(setup lines, value, mask) of a narrow *rhs*; see `_expression_temporaries`."""
        setup: list[str] = []
        with self._expression_temporaries(pad, setup):
            value = self._emit_expr(rhs, width)
            mask = self._emit_mask_expr(rhs, width)
        return setup, value, mask

    def _emit_rhs_low_word(self, rhs: Expression, width: int, indent: int) -> tuple[list[str], str, str]:
        """(setup lines, value, mask) of *rhs* at *width* (<= 64) bits. An RHS
        computed above 64 bits inside (`|{<<8{128'd..., {2{c}}}}`) is
        evaluated into scratch first: the narrow emitter can't, and a bit
        write of one stored 0."""
        if not self._rhs_needs_wide_eval(rhs):
            return self._emit_scoped_value_mask(rhs, width, "    " * indent)
        pad = "    " * indent
        n_words = max(
            (self._expr_max_internal_width(rhs) + _WORD_BITS - 1) // _WORD_BITS, self._module_max_wide_words(), 1
        )
        self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, n_words)
        self._reset_scratch()
        slot = self._alloc_scratch()
        with self._fresh_expression_scope() as et_pending:
            scratch_lines = self._emit_wide_expr_to_scratch(rhs, slot, n_words, width, indent)
        self._reset_scratch()
        if scratch_lines is None:
            return self._emit_scoped_value_mask(rhs, width, pad)
        self._needs_wide_helpers = True
        lines = [f"{pad}{t}" for t in et_pending] + scratch_lines
        return lines, f"<long long>_sc{slot}_v[0]", f"<long long>_sc{slot}_m[0]"

    def _emit_wide_mem_range_insert_lines(  # noqa: PLR0913
        self,
        mid: int,
        idx: str,
        lsb_code: str,
        width_code: str,
        max_width: int,
        rhs: Expression,
        indent: int,
        *,
        marker_sid: int,
        is_nba: bool,
    ) -> list[str]:
        """`_emit_wide_range_insert_lines` for a >64-bit memory element:
        ``mem[idx][lsb +: width] = rhs`` for an arbitrary RHS, evaluated into
        scratch at the range's width (extended by its signedness) and
        inserted in <=64-bit chunks. (A RHS that wasn't a plain signal or
        memory slice went through the narrow emitter at the range width, so
        anything above bit 63 was garbage: `m[1][99:0] <= sb`.)"""
        pad = "    " * indent
        n_words = max(
            (max_width + _WORD_BITS - 1) // _WORD_BITS,
            (self._expr_max_internal_width(rhs) + _WORD_BITS - 1) // _WORD_BITS,
            self._module_max_wide_words(),
        )
        self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, n_words)
        self._reset_scratch()
        slot = self._alloc_scratch()
        with self._fresh_expression_scope() as et_pending:
            scratch_lines = self._emit_wide_expr_to_scratch(rhs, slot, n_words, max_width, indent)
        self._reset_scratch()
        if scratch_lines is None:
            raise NotImplementedError(
                f"Compiled engine: range-select assignment into a {self._mem_info[mid][0]}-bit memory element "
                f"has an RHS shape not yet supported above {_WORD_BITS} bits. Use engine='vm' or "
                f"engine='reference' for this design, or simplify the expression."
            )
        self._needs_wide_helpers = True
        lines = [f"{pad}{t}" for t in et_pending] + scratch_lines
        if not is_nba:
            lines.append(f"{pad}_mchg = 0")
        static_width = int(width_code) if width_code.isdigit() else None
        for k in range((max_width + _WORD_BITS - 1) // _WORD_BITS):
            lo = k * _WORD_BITS
            call_lsb = f"({lsb_code}) + {lo}" if lo else f"({lsb_code})"
            if static_width is not None:
                chunk = str(min(_WORD_BITS, static_width - lo))
            else:
                rem = f"(({width_code}) - {lo})"
                chunk = f"({rem} if {rem} < {_WORD_BITS} else {_WORD_BITS})"
            args = f"c, ({idx}), <int>({call_lsb}), <int>{chunk}, _sc{slot}_v[{k}], _sc{slot}_m[{k}]"
            if is_nba:
                lines.append(f"{pad}_wmem{mid}_stage_insert_word({args})")
            else:
                lines.append(f"{pad}if _wmem{mid}_assign_insert_word({args}):")
                lines.append(f"{pad}    _mchg = 1")
        if not is_nba:
            lines.extend(
                [f"{pad}if _mchg:", f"{pad}    c.val[{marker_sid}] ^= 1", f"{pad}    mark_dirty(c, {marker_sid})"]
            )
        return lines

    def _emit_wide_range_insert_lines(  # noqa: PLR0913
        self,
        sid: int,
        lsb_code: str,
        width_code: str,
        max_width: int,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """Range write ``sig[lsb +: width] = rhs`` into a wide (>64-bit)
        signal for an arbitrary RHS: evaluate the RHS into scratch, then
        insert it in <=64-bit chunks with ``_whole_*_insert_word``.

        *width_code* may be a runtime expression (dynamic bounds), bounded
        by *max_width*. Before this, any RHS other than a plain signal or
        memory slice fell through to the narrow scalar path, which writes
        ``c.val``/``c.nba_val`` -- storage a wide signal never reads -- so
        the write was silently lost.
        """
        pad = "    " * indent
        raw = sid in self._z_sids  # (keep a z: see _emit_z_store_lines)
        if raw:
            rhs = isolate_operators(rhs)
        n_words = max(
            (max_width + _WORD_BITS - 1) // _WORD_BITS,
            (self._expr_max_internal_width(rhs) + _WORD_BITS - 1) // _WORD_BITS,
            self._module_max_wide_words(),
        )
        self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, n_words)
        self._reset_scratch()
        slot = self._alloc_scratch()
        # Fresh `_et_pending` scope: see `_emit_wide_lhs_write_new`.
        with self._fresh_expression_scope() as et_pending:
            scratch_lines = self._emit_wide_expr_to_scratch(rhs, slot, n_words, max_width, indent)
        self._reset_scratch()
        if scratch_lines is None:
            raise NotImplementedError(
                f"Compiled engine: range-select {'nonblocking' if is_nba else 'blocking'} assignment to "
                f"'{self._signal_names[sid]}' ({self._signal_widths[sid]} bits) has an RHS shape not yet "
                f"supported for a destination wider than {_WORD_BITS} bits. Use engine='vm' "
                f"or engine='reference' for this design, or simplify the expression."
            )
        self._needs_wide_helpers = True
        helper = ("_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word") + ("_raw" if raw else "")
        lines = [f"{pad}{t}" for t in et_pending] + scratch_lines
        static_width = int(width_code) if width_code.isdigit() else None
        for k in range((max_width + _WORD_BITS - 1) // _WORD_BITS):
            lo = k * _WORD_BITS
            call_lsb = f"{lsb_code} + {lo}" if lo else lsb_code
            if static_width is not None:
                chunk_w = str(min(_WORD_BITS, static_width - lo))
                lines.append(
                    f"{pad}{helper}(c, {sid}, <int>({call_lsb}), {chunk_w}, _sc{slot}_v[{k}], _sc{slot}_m[{k}])"
                )
                continue
            rem = f"({width_code}) - {lo}" if lo else f"({width_code})"
            lines.append(f"{pad}if {rem} > 0:")
            lines.append(
                f"{pad}    {helper}(c, {sid}, <int>({call_lsb}), <int>({rem} if {rem} < {_WORD_BITS} else {_WORD_BITS}),"
                f" _sc{slot}_v[{k}], _sc{slot}_m[{k}])"
            )
        return lines

    def _emit_range_write_dynamic_part(
        self,
        lhs: PartSelect,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """Emit part-select LHS write with dynamic base."""
        if isinstance(lhs.width, Literal):
            pw = int(lhs.width.value)
        else:
            pw = _const_int(lhs.width, self._param_env)
            if pw is None:
                pw = 1
        if isinstance(lhs.target, Identifier) and pw >= 1:
            name = self._identifier_name(lhs.target)
            sid = self._signal_map.get(name)
            if (
                sid is not None
                and self._resolve_struct_signal_select_range(lhs.target, lhs.base, lhs.base) is None
                and self._resolve_struct_storage_mem_select_range(lhs.target, lhs.base, lhs.base) is None
            ):
                # The base signed and x-aware (`_emit_select_base`): a
                # negative base writes its in-range bits, an x base nothing.
                base = self._emit_select_base(lhs.base)
                sig_base = self._signal_bases.get(name, 0)
                if sig_base:
                    base = f"(({base}) - {sig_base})"
                lsb = base if lhs.direction == "+:" else f"(({base}) - {pw - 1})"
                return self._emit_range_write_sid(
                    sid, lhs.base, lhs.base, rhs, indent, is_nba=is_nba, part_lsb=lsb, part_w=pw
                )
        if lhs.direction == "+:":
            lsb_expr = lhs.base
            msb_expr = lhs.base if pw == 1 else BinaryOp("+", lhs.base, Literal(pw - 1, width=32))
        else:
            msb_expr = lhs.base
            lsb_expr = lhs.base if pw == 1 else BinaryOp("-", lhs.base, Literal(pw - 1, width=32))
        return self._emit_range_write(lhs.target, msb_expr, lsb_expr, rhs, indent, is_nba=is_nba)

    def _emit_concat_lhs(
        self,
        lhs: Concatenation,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
        part_extracts: list[tuple[str, str]] | None = None,
        prelude: list[str] | None = None,
    ) -> list[str]:
        """Emit concatenation LHS: {a, b, c} = rhs ΓåÆ extract slices to each part.

        *part_extracts* (one ``(val, mask)`` expression per LHS part, in
        ``lhs.parts`` order) and *prelude* (lines computing them) are only
        passed by ``_emit_concat_lhs_scratch_rhs``, which has already
        evaluated a wide RHS into scratch.
        """
        pad = "    " * indent
        wide_rhs_source = None
        wide_signal_rhs_source = None
        if part_extracts is None:
            direct_copy_lines = self._emit_matching_concat_copy(lhs, rhs, indent, is_nba=is_nba)
            if direct_copy_lines is not None:
                return direct_copy_lines
            source = self._resolve_signal_slice_source(rhs)
            if source is not None:
                sid, base_lsb = source
                if self._signal_widths[sid] > _WORD_BITS:
                    wide_signal_rhs_source = (sid, base_lsb)
                if self._signal_widths[sid] > _WORD_BITS and all(
                    self._concat_part_max_width(p) <= _WORD_BITS for p in lhs.parts
                ):
                    wide_rhs_source = (sid, base_lsb)
            if wide_signal_rhs_source is None:
                # The narrow path below evaluates the RHS as one 64-bit
                # value, so anything at or above bit 64 -- of the RHS or of
                # the LHS -- would be lost or shifted out of range.
                scratch_lines = self._emit_concat_lhs_scratch_rhs(lhs, rhs, indent, is_nba=is_nba)
                if scratch_lines is not None:
                    return scratch_lines
        part_width_infos = [self._concat_part_width_info(p) for p in lhs.parts]

        if part_extracts is not None:
            lines = [
                f"{pad}cdef unsigned long long _cacc_val",
                f"{pad}cdef unsigned long long _cacc_mask",
                f"{pad}cdef unsigned long long _part_mask",
                f"{pad}cdef unsigned long long _slice_mask",
                *(prelude or []),
            ]
            concat_rhs_val = None
            concat_rhs_mask = None
        elif wide_rhs_source is None:
            rhs_width = self._concat_assign_rhs_width(lhs, rhs)
            setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(rhs, rhs_width, pad)
            if rhs_width <= _WORD_BITS:
                lines = [
                    *setup,
                    f"{pad}cdef unsigned long long _concat_rhs_val = ({rhs_val}) & wmask({rhs_width})",
                    f"{pad}cdef unsigned long long _concat_rhs_mask = ({rhs_mask}) & wmask({rhs_width})",
                    f"{pad}cdef unsigned long long _cacc_val",
                    f"{pad}cdef unsigned long long _cacc_mask",
                    f"{pad}cdef unsigned long long _part_mask",
                    f"{pad}cdef unsigned long long _slice_mask",
                ]
                concat_rhs_val = "_concat_rhs_val"
                concat_rhs_mask = "_concat_rhs_mask"
            else:
                lines = [
                    *setup,
                    f"{pad}cdef unsigned long long _cacc_val",
                    f"{pad}cdef unsigned long long _cacc_mask",
                    f"{pad}cdef unsigned long long _part_mask",
                    f"{pad}cdef unsigned long long _slice_mask",
                ]
                concat_rhs_val = rhs_val
                concat_rhs_mask = rhs_mask
        else:
            lines = [
                f"{pad}cdef unsigned long long _cacc_val",
                f"{pad}cdef unsigned long long _cacc_mask",
                f"{pad}cdef unsigned long long _part_mask",
                f"{pad}cdef unsigned long long _slice_mask",
            ]
            concat_rhs_val = None
            concat_rhs_mask = None

        # Collect (extract_expr, target_sid, msb, lsb) for each part
        # where msb/lsb refer to bits within the target signal
        part_ops: list[
            tuple[str, str, int, str | None, str | None]
        ] = []  # (extract, mask_extract, sid, msb_str, lsb_str)
        mem_part_lines: list[str] = []
        signal_part_lines: list[str] = []
        offset_infos: list[tuple[int | None, str]] = []
        running_offset: tuple[int | None, str] = (0, "0")
        for width_info in reversed(part_width_infos):
            offset_infos.append(running_offset)
            running_offset = self._concat_width_sum([running_offset, width_info])
        offset_infos.reverse()
        extract_overrides = part_extracts if part_extracts is not None else [None] * len(lhs.parts)
        for part, (pw, width_expr), (_offset_width, offset_expr), extract_override in zip(
            reversed(lhs.parts),
            reversed(part_width_infos),
            reversed(offset_infos),
            reversed(extract_overrides),
            strict=True,
        ):
            part_rhs_source = self._concat_part_wide_rhs_source(part, offset_expr, wide_signal_rhs_source)

            if extract_override is not None:
                extract, mask_extract = extract_override
            elif part_rhs_source is not None:
                extract = "0"
                mask_extract = "0"
            elif wide_signal_rhs_source is not None and self._concat_part_max_width(part) <= _WORD_BITS:
                rhs_sid, rhs_base_lsb = wide_signal_rhs_source
                lsb_expr = offset_expr if rhs_base_lsb == "0" else f"({rhs_base_lsb}) + ({offset_expr})"
                extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr)
                mask_extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr, mask=True)
            elif wide_rhs_source is None:
                extract = self._emit_concat_rhs_extract(concat_rhs_val, offset_expr, pw, width_expr)
                mask_extract = self._emit_concat_rhs_extract(concat_rhs_mask, offset_expr, pw, width_expr)
            else:
                rhs_sid, rhs_base_lsb = wide_rhs_source
                lsb_expr = offset_expr if rhs_base_lsb == "0" else f"({rhs_base_lsb}) + ({offset_expr})"
                extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr)
                mask_extract = self._emit_signal_slice_expr(rhs_sid, lsb_expr, width_expr, mask=True)
            mem_access = self._resolve_memory_element_access(part, write=True)
            if mem_access is not None:
                mid, idx, _name, _indices = mem_access
                mem_part_lines.extend(
                    self._emit_const_mem_range_write_lines(
                        mid,
                        idx,
                        0,
                        pw,
                        extract,
                        mask_extract,
                        rhs_source=part_rhs_source,
                        marker_sid=self._mem_marker_sigs[mid],
                        indent=indent,
                        is_nba=is_nba,
                    )
                )
                continue

            if isinstance(part, RangeSelect):
                mem_target = self._resolve_memory_element_access(part.target, write=True)
                if mem_target is not None:
                    mid, addr, name, _indices = mem_target
                    bit_base = self._memory_bases.get(name, 0)
                    if isinstance(part.msb, Literal) and isinstance(part.lsb, Literal):
                        mem_part_lines.extend(
                            self._emit_const_mem_range_write_lines(
                                mid,
                                addr,
                                int(part.lsb.value) - bit_base,
                                pw,
                                extract,
                                mask_extract,
                                rhs_source=part_rhs_source,
                                marker_sid=self._mem_marker_sigs[mid],
                                indent=indent,
                                is_nba=is_nba,
                            )
                        )
                    else:
                        msb = self._emit_expr(part.msb, 32)
                        lsb = self._emit_expr(part.lsb, 32)
                        if bit_base != 0:
                            msb = f"(({msb}) - {bit_base})"
                            lsb = f"(({lsb}) - {bit_base})"
                        mem_part_lines.extend(
                            self._emit_dynamic_mem_range_write_lines(
                                mid,
                                addr,
                                msb,
                                lsb,
                                extract,
                                mask_extract,
                                rhs_source=part_rhs_source,
                                marker_sid=self._mem_marker_sigs[mid],
                                indent=indent,
                                is_nba=is_nba,
                            )
                        )
                elif isinstance(part.target, Identifier):
                    sid = self._signal_map.get(part.target.name)
                    if sid is not None:
                        if isinstance(part.msb, Literal) and isinstance(part.lsb, Literal):
                            msb_str = str(int(part.msb.value))
                            lsb_str = str(int(part.lsb.value))
                        else:
                            msb_str = self._emit_expr(part.msb, 32)
                            lsb_str = self._emit_expr(part.lsb, 32)
                        signal_lines = self._emit_concat_signal_part_lines(
                            sid,
                            lsb_str,
                            pw,
                            width_expr,
                            extract,
                            mask_extract,
                            part_rhs_source,
                            indent,
                            is_nba=is_nba,
                        )
                        if signal_lines is not None:
                            signal_part_lines.extend(signal_lines)
                        else:
                            part_ops.append((extract, mask_extract, sid, msb_str, lsb_str))
                    else:
                        struct_storage_range = self._resolve_struct_storage_mem_select_range(
                            part.target, part.msb, part.lsb
                        )
                        if struct_storage_range is not None:
                            mem_lhs, msb, lsb = struct_storage_range
                            access = self._resolve_memory_element_access(mem_lhs, write=True)
                            if access is not None:
                                mid, idx, _name, _indices = access
                                if isinstance(msb, Literal) and isinstance(lsb, Literal):
                                    mem_part_lines.extend(
                                        self._emit_const_mem_range_write_lines(
                                            mid,
                                            idx,
                                            int(lsb.value),
                                            pw,
                                            extract,
                                            mask_extract,
                                            rhs_source=part_rhs_source,
                                            marker_sid=self._mem_marker_sigs[mid],
                                            indent=indent,
                                            is_nba=is_nba,
                                        )
                                    )
                                else:
                                    mem_part_lines.extend(
                                        self._emit_dynamic_mem_range_write_lines(
                                            mid,
                                            idx,
                                            self._emit_expr(msb, 32),
                                            self._emit_expr(lsb, 32),
                                            extract,
                                            mask_extract,
                                            rhs_source=part_rhs_source,
                                            marker_sid=self._mem_marker_sigs[mid],
                                            indent=indent,
                                            is_nba=is_nba,
                                        )
                                    )
                        else:
                            struct_signal_range = self._resolve_struct_signal_select_range(
                                part.target, part.msb, part.lsb
                            )
                            if struct_signal_range is not None:
                                sid, _abs_msb_expr, abs_lsb_expr = struct_signal_range
                                sig_base = self._signal_bases.get(self._signal_names[sid], 0)
                                if isinstance(abs_lsb_expr, Literal):
                                    lsb_str = str(int(abs_lsb_expr.value) - sig_base)
                                else:
                                    lsb_str = self._emit_expr(abs_lsb_expr, 32)
                                    if sig_base != 0:
                                        lsb_str = f"(({lsb_str}) - {sig_base})"
                                signal_lines = self._emit_concat_signal_part_lines(
                                    sid,
                                    lsb_str,
                                    pw,
                                    width_expr,
                                    extract,
                                    mask_extract,
                                    part_rhs_source,
                                    indent,
                                    is_nba=is_nba,
                                )
                                if signal_lines is not None:
                                    signal_part_lines.extend(signal_lines)
                                else:
                                    self._append_struct_signal_concat_part_op(
                                        part_ops, part.target, part.msb, part.lsb, extract, mask_extract
                                    )
            elif isinstance(part, PartSelect):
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
                # A run-time base: an x/z one is `_X_INDEX` (writes nowhere), as in `_emit_range_write_general`;
                # `_emit_expr` read it as 0, so the part landed on bit 0 on.
                dyn_bounds: tuple[str, str] | None = None
                if not isinstance(part.base, Literal) and pw is not None:
                    idx = f"<int>({self._emit_index_expr(part.base)})"  # (an int, as `_rmw_lsb`: a signed base reads back negative)
                    dyn_bounds = (
                        (f"({idx} + {pw - 1})", idx) if part.direction == "+:" else (idx, f"({idx} - {pw - 1})")
                    )
                mem_target = self._resolve_memory_element_access(part.target, write=True)
                if mem_target is not None:
                    mid, addr, name, _indices = mem_target
                    bit_base = self._memory_bases.get(name, 0)
                    if isinstance(lsb_src, Literal):
                        mem_part_lines.extend(
                            self._emit_const_mem_range_write_lines(
                                mid,
                                addr,
                                int(lsb_src.value) - bit_base,
                                pw,
                                extract,
                                mask_extract,
                                rhs_source=part_rhs_source,
                                marker_sid=self._mem_marker_sigs[mid],
                                indent=indent,
                                is_nba=is_nba,
                            )
                        )
                    else:
                        msb, lsb = dyn_bounds or (self._emit_expr(msb_src, 32), self._emit_expr(lsb_src, 32))
                        if bit_base != 0:
                            msb = f"(({msb}) - {bit_base})"
                            lsb = f"(({lsb}) - {bit_base})"
                        mem_part_lines.extend(
                            self._emit_dynamic_mem_range_write_lines(
                                mid,
                                addr,
                                msb,
                                lsb,
                                extract,
                                mask_extract,
                                rhs_source=part_rhs_source,
                                marker_sid=self._mem_marker_sigs[mid],
                                indent=indent,
                                is_nba=is_nba,
                            )
                        )
                elif isinstance(part.target, Identifier):
                    struct_storage_range = self._resolve_struct_storage_mem_select_range(part.target, msb_src, lsb_src)
                    if struct_storage_range is not None:
                        mem_lhs, msb, lsb = struct_storage_range
                        access = self._resolve_memory_element_access(mem_lhs, write=True)
                        if access is not None:
                            mid, idx, _name, _indices = access
                            if isinstance(msb, Literal) and isinstance(lsb, Literal):
                                mem_part_lines.extend(
                                    self._emit_const_mem_range_write_lines(
                                        mid,
                                        idx,
                                        int(lsb.value),
                                        pw,
                                        extract,
                                        mask_extract,
                                        rhs_source=part_rhs_source,
                                        marker_sid=self._mem_marker_sigs[mid],
                                        indent=indent,
                                        is_nba=is_nba,
                                    )
                                )
                            else:
                                mem_part_lines.extend(
                                    self._emit_dynamic_mem_range_write_lines(
                                        mid,
                                        idx,
                                        self._emit_expr(msb, 32),
                                        self._emit_expr(lsb, 32),
                                        extract,
                                        mask_extract,
                                        rhs_source=part_rhs_source,
                                        marker_sid=self._mem_marker_sigs[mid],
                                        indent=indent,
                                        is_nba=is_nba,
                                    )
                                )
                    else:
                        sid = self._signal_map.get(part.target.name)
                        if sid is not None:
                            sig_base = self._signal_bases.get(part.target.name, 0)
                            if isinstance(msb_src, Literal):
                                msb_str = str(int(msb_src.value) - sig_base)
                            else:
                                msb_str = dyn_bounds[0] if dyn_bounds else self._emit_expr(msb_src, 32)
                                if sig_base != 0:
                                    msb_str = f"(({msb_str}) - {sig_base})"
                            if isinstance(lsb_src, Literal):
                                lsb_str = str(int(lsb_src.value) - sig_base)
                            else:
                                lsb_str = dyn_bounds[1] if dyn_bounds else self._emit_expr(lsb_src, 32)
                                if sig_base != 0:
                                    lsb_str = f"(({lsb_str}) - {sig_base})"
                            signal_lines = self._emit_concat_signal_part_lines(
                                sid,
                                lsb_str,
                                pw,
                                width_expr,
                                extract,
                                mask_extract,
                                part_rhs_source,
                                indent,
                                is_nba=is_nba,
                            )
                            if signal_lines is not None:
                                signal_part_lines.extend(signal_lines)
                            else:
                                part_ops.append((extract, mask_extract, sid, msb_str, lsb_str))
                        else:
                            struct_signal_range = self._resolve_struct_signal_select_range(
                                part.target, msb_src, lsb_src
                            )
                            if struct_signal_range is not None:
                                sid, _abs_msb_expr, abs_lsb_expr = struct_signal_range
                                sig_base = self._signal_bases.get(self._signal_names[sid], 0)
                                if isinstance(abs_lsb_expr, Literal):
                                    lsb_str = str(int(abs_lsb_expr.value) - sig_base)
                                else:
                                    lsb_str = self._emit_expr(abs_lsb_expr, 32)
                                    if sig_base != 0:
                                        lsb_str = f"(({lsb_str}) - {sig_base})"
                                signal_lines = self._emit_concat_signal_part_lines(
                                    sid,
                                    lsb_str,
                                    pw,
                                    width_expr,
                                    extract,
                                    mask_extract,
                                    part_rhs_source,
                                    indent,
                                    is_nba=is_nba,
                                )
                                if signal_lines is not None:
                                    signal_part_lines.extend(signal_lines)
                                else:
                                    self._append_struct_signal_concat_part_op(
                                        part_ops, part.target, msb_src, lsb_src, extract, mask_extract
                                    )
                            else:
                                self._append_struct_signal_concat_part_op(
                                    part_ops, part.target, msb_src, lsb_src, extract, mask_extract
                                )
            elif isinstance(part, BitSelect):
                mem_target = self._resolve_memory_element_access(part.target, write=True)
                if mem_target is not None:
                    mid, addr, name, _indices = mem_target
                    bit_expr = self._emit_index_expr(part.index)
                    bit_base = self._memory_bases.get(name, 0)
                    if bit_base != 0:
                        bit_expr = f"(({bit_expr}) - {bit_base})"
                    mem_part_lines.extend(
                        self._emit_mem_bit_write_lines(
                            mid,
                            addr,
                            bit_expr,
                            extract,
                            mask_extract,
                            marker_sid=self._mem_marker_sigs[mid],
                            indent=indent,
                            is_nba=is_nba,
                            track_change=False,
                        )
                    )
                elif isinstance(part.target, Identifier):
                    sid = self._signal_map.get(part.target.name)
                    if sid is not None:
                        if isinstance(part.index, Literal):
                            idx_str = str(int(part.index.value))
                        else:
                            idx_str = self._emit_index_expr(part.index)
                        signal_lines = self._emit_concat_signal_part_lines(
                            sid,
                            idx_str,
                            pw,
                            width_expr,
                            extract,
                            mask_extract,
                            part_rhs_source,
                            indent,
                            is_nba=is_nba,
                        )
                        if signal_lines is not None:
                            signal_part_lines.extend(signal_lines)
                        else:
                            part_ops.append((extract, mask_extract, sid, idx_str, idx_str))
                    else:
                        struct_storage_range = self._resolve_struct_storage_mem_select_range(
                            part.target, part.index, part.index
                        )
                        if struct_storage_range is not None:
                            mem_lhs, msb, lsb = struct_storage_range
                            access = self._resolve_memory_element_access(mem_lhs, write=True)
                            if access is not None:
                                mid, idx, _name, _indices = access
                                if isinstance(msb, Literal) and isinstance(lsb, Literal):
                                    mem_part_lines.extend(
                                        self._emit_const_mem_range_write_lines(
                                            mid,
                                            idx,
                                            int(lsb.value),
                                            pw,
                                            extract,
                                            mask_extract,
                                            rhs_source=part_rhs_source,
                                            marker_sid=self._mem_marker_sigs[mid],
                                            indent=indent,
                                            is_nba=is_nba,
                                        )
                                    )
                                else:
                                    mem_part_lines.extend(
                                        self._emit_mem_bit_write_lines(
                                            mid,
                                            idx,
                                            self._emit_expr(lsb, 32),
                                            extract,
                                            mask_extract,
                                            marker_sid=self._mem_marker_sigs[mid],
                                            indent=indent,
                                            is_nba=is_nba,
                                            track_change=False,
                                        )
                                    )
                        else:
                            struct_signal_range = self._resolve_struct_signal_select_range(
                                part.target, part.index, part.index
                            )
                            if struct_signal_range is not None:
                                sid, _abs_msb_expr, abs_lsb_expr = struct_signal_range
                                sig_base = self._signal_bases.get(self._signal_names[sid], 0)
                                if isinstance(abs_lsb_expr, Literal):
                                    lsb_str = str(int(abs_lsb_expr.value) - sig_base)
                                else:
                                    lsb_str = self._emit_expr(abs_lsb_expr, 32)
                                    if sig_base != 0:
                                        lsb_str = f"(({lsb_str}) - {sig_base})"
                                signal_lines = self._emit_concat_signal_part_lines(
                                    sid,
                                    lsb_str,
                                    pw,
                                    width_expr,
                                    extract,
                                    mask_extract,
                                    part_rhs_source,
                                    indent,
                                    is_nba=is_nba,
                                )
                                if signal_lines is not None:
                                    signal_part_lines.extend(signal_lines)
                                else:
                                    self._append_struct_signal_concat_part_op(
                                        part_ops, part.target, part.index, part.index, extract, mask_extract
                                    )
                            else:
                                self._append_struct_signal_concat_part_op(
                                    part_ops, part.target, part.index, part.index, extract, mask_extract
                                )
            else:
                # Fallback: simple identifier ΓÇö full signal write
                if isinstance(part, Identifier):
                    part_name = self._identifier_name(part)
                    sid = self._signal_map.get(part_name)
                    if sid is not None:
                        signal_lines = self._emit_concat_signal_part_lines(
                            sid,
                            None,
                            pw,
                            width_expr,
                            extract,
                            mask_extract,
                            part_rhs_source,
                            indent,
                            is_nba=is_nba,
                        )
                        if signal_lines is not None:
                            signal_part_lines.extend(signal_lines)
                        else:
                            part_ops.append((extract, mask_extract, sid, None, None))
                    elif (mem_id := self._mem_map.get(part_name)) is not None and self._mem_info[mem_id][
                        0
                    ] <= _WORD_BITS:
                        # Whole-array (memory-backed) concat member, e.g.
                        # `{tuser, tlast, arr} <= wide_in;` with `arr` a
                        # 2-D packed array -- found via a follow-up audit
                        # for the same "concat-LHS write silently dropped
                        # for a memory-backed part" gap already fixed for
                        # `sim/executor.py`'s reference-engine equivalent
                        # (`_concat_nba_accumulate`). This bare-Identifier
                        # fallback previously had no memory case at all,
                        # so `arr` here fell through every branch below
                        # with no write emitted whatsoever -- confirmed
                        # wrong: `arr` (and every `arr[i]`) stayed X
                        # forever. Split into one per-element constant
                        # range write per memory index (all
                        # compile-time-constant), each element's value/mask
                        # a shift+mask of the already-computed whole-part
                        # `extract`/`mask_extract` expressions -- only
                        # valid when each element fits in one scalar
                        # `long long` shift (`elem_w <= _WORD_BITS`); a
                        # WIDE (>64-bit) element needs `extract` itself
                        # sliced via the wide-scratch machinery, not a
                        # plain C-level `>>`, so this deliberately falls
                        # through to the (pre-existing, still-unfixed)
                        # struct/else path below instead of emitting
                        # invalid oversized-shift Cython -- confirmed a
                        # real design (`elem_w=134`) crashed the Cython
                        # compiler ("Converting to Python object not
                        # allowed without gil") before this guard.
                        elem_w, depth = self._mem_info[mem_id]
                        for k in range(depth):
                            k_lo = k * elem_w
                            elem_val = f"(({extract}) >> {k_lo})" if k_lo else extract
                            elem_mask = f"(({mask_extract}) >> {k_lo})" if k_lo else mask_extract
                            mem_part_lines.extend(
                                self._emit_const_mem_range_write_lines(
                                    mem_id,
                                    str(k),
                                    0,
                                    elem_w,
                                    elem_val,
                                    elem_mask,
                                    marker_sid=self._mem_marker_sigs[mem_id],
                                    indent=indent,
                                    is_nba=is_nba,
                                )
                            )
                    else:
                        struct_storage_range = self._resolve_struct_storage_mem_range(part_name)
                        if (
                            struct_storage_range is not None
                            and isinstance(struct_storage_range[1], Literal)
                            and isinstance(struct_storage_range[2], Literal)
                        ):
                            mem_lhs, msb, lsb = struct_storage_range
                            access = self._resolve_memory_element_access(mem_lhs, write=True)
                            if access is not None:
                                mid, idx, _name, _indices = access
                                mem_part_lines.extend(
                                    self._emit_const_mem_range_write_lines(
                                        mid,
                                        idx,
                                        int(lsb.value),
                                        int(msb.value) - int(lsb.value) + 1,
                                        extract,
                                        mask_extract,
                                        rhs_source=part_rhs_source,
                                        marker_sid=self._mem_marker_sigs[mid],
                                        indent=indent,
                                        is_nba=is_nba,
                                    )
                                )
                        else:
                            struct_info = self._resolve_struct_access(part_name)
                            if struct_info is not None:
                                base_sid, offset, field_width = struct_info
                                signal_lines = self._emit_concat_signal_part_lines(
                                    base_sid,
                                    str(offset),
                                    field_width,
                                    width_expr,
                                    extract,
                                    mask_extract,
                                    part_rhs_source,
                                    indent,
                                    is_nba=is_nba,
                                )
                                if signal_lines is not None:
                                    signal_part_lines.extend(signal_lines)
                                else:
                                    self._append_struct_signal_concat_part_op(
                                        part_ops,
                                        part,
                                        Literal(field_width - 1, width=32),
                                        Literal(0, width=32),
                                        extract,
                                        mask_extract,
                                    )
        # Group operations by signal ID to accumulate modifications
        from collections import OrderedDict  # noqa: PLC0415

        sig_ops: OrderedDict[int, list[tuple[str, str, str | None, str | None]]] = OrderedDict()
        for extract, mask_extract, sid, msb_str, lsb_str in part_ops:
            sig_ops.setdefault(sid, []).append((extract, mask_extract, msb_str, lsb_str))

        for sid, ops in sig_ops.items():
            sig_w = self._signal_widths[sid]
            wmask_val = f"wmask({sig_w})"
            if is_nba:
                # Read current: use nba_val if already dirty, else val
                lines.append(f"{pad}_cacc_val = c.nba_val[{sid}] if c.nba_bit[{sid}] else c.val[{sid}]")
                lines.append(f"{pad}_cacc_mask = c.nba_mask[{sid}] if c.nba_bit[{sid}] else c.mask[{sid}]")
                for extract, mask_extract, msb_str, lsb_str in ops:
                    if msb_str is None:
                        # Full signal write
                        lines.append(f"{pad}_part_mask = ({mask_extract}) & {wmask_val}")
                        lines.append(f"{pad}_cacc_val = (({extract}) & {wmask_val}) & ~_part_mask")
                        lines.append(f"{pad}_cacc_mask = _part_mask")
                    else:
                        # Range/bit write: clear target bits, set new bits
                        lines.extend(_concat_range_op_lines(pad, sig_w, extract, mask_extract, msb_str, lsb_str))
                lines.append(f"{pad}c.nba_val[{sid}] = _cacc_val & {wmask_val}")
                lines.append(f"{pad}c.nba_mask[{sid}] = _cacc_mask & {wmask_val}")
                lines.append(f"{pad}mark_nba(c, {sid})")
                lines.append(f"{pad}c.nba_pending = 1")
            else:
                # Blocking: accumulate into val directly
                lines.append(f"{pad}_cacc_val = c.val[{sid}]")
                lines.append(f"{pad}_cacc_mask = c.mask[{sid}]")
                for extract, mask_extract, msb_str, lsb_str in ops:
                    if msb_str is None:
                        lines.append(f"{pad}_part_mask = ({mask_extract}) & {wmask_val}")
                        lines.append(f"{pad}_cacc_val = (({extract}) & {wmask_val}) & ~_part_mask")
                        lines.append(f"{pad}_cacc_mask = _part_mask")
                    else:
                        lines.extend(_concat_range_op_lines(pad, sig_w, extract, mask_extract, msb_str, lsb_str))
                lines.append(f"{pad}_cacc_val = _cacc_val & {wmask_val}")
                lines.append(f"{pad}_cacc_mask = _cacc_mask & {wmask_val}")
                lines.append(f"{pad}if _cacc_val != c.val[{sid}] or _cacc_mask != c.mask[{sid}]:")
                lines.append(f"{pad}    c.val[{sid}] = _cacc_val")
                lines.append(f"{pad}    c.mask[{sid}] = _cacc_mask")
                lines.append(f"{pad}    mark_dirty(c, {sid})")

        lines.extend(signal_part_lines)
        lines.extend(mem_part_lines)
        return lines

    def _split_concat_lhs_part(self, part: Expression, width: int) -> list[Expression] | None:
        """Split a constant-width concat LHS part into <=64-bit pieces, MSB
        first, each an equivalent constant ``RangeSelect`` that
        ``_emit_concat_lhs`` already handles. None if the part's shape has
        no such form here (e.g. a dynamic part-select)."""
        if width <= _WORD_BITS:
            return [part]
        if isinstance(part, RangeSelect):
            if not (isinstance(part.msb, Literal) and isinstance(part.lsb, Literal)):
                return None
            target, base = part.target, int(part.lsb.value)
        elif (access := self._resolve_memory_element_access(part, write=True)) is not None:
            # Whole wide memory element: the RangeSelect path subtracts the
            # memory's declared bit base, so add it here.
            target, base = part, self._memory_bases.get(access[2], 0)
        elif isinstance(part, Identifier) and self._signal_map.get(self._identifier_name(part)) is not None:
            # The RangeSelect-of-signal path uses its bounds as raw storage
            # bit positions.
            target, base = part, 0
        elif isinstance(part, Identifier) and self._resolve_struct_access(self._identifier_name(part)) is not None:
            # Whole packed struct field: a RangeSelect of the field takes field-relative bounds.
            target, base = part, 0
        elif isinstance(part, PartSelect):
            # `x[b +: w]` / `x[b -: w]`: constant base -> constant RangeSelects; a variable base -> `+:` pieces
            # of the same target (the emitters take a dynamic `+:` with a constant width).
            if isinstance(part.base, Literal):
                lo = int(part.base.value) - (width - 1 if part.direction == "-:" else 0)
                return self._split_concat_lhs_part(
                    RangeSelect(part.target, Literal(lo + width - 1, width=32), Literal(lo, width=32)), width
                )
            low: Expression = part.base
            if part.direction == "-:":
                low = BinaryOp("-", part.base, Literal(width - 1, width=32))
            dynamic: list[Expression] = []
            for lo in reversed(range(0, width, _WORD_BITS)):
                piece_base = low if lo == 0 else BinaryOp("+", low, Literal(lo, width=32))
                piece_width = Literal(min(width, lo + _WORD_BITS) - lo, width=32)
                dynamic.append(PartSelect(part.target, piece_base, piece_width, "+:"))
            return dynamic
        else:
            return None
        pieces: list[Expression] = []
        for lo in reversed(range(0, width, _WORD_BITS)):
            hi = min(width, lo + _WORD_BITS) - 1
            pieces.append(RangeSelect(target, Literal(base + hi, width=32), Literal(base + lo, width=32)))
        return pieces

    def _emit_concat_lhs_scratch_rhs(
        self,
        lhs: Concatenation,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str] | None:
        """Concat LHS whose RHS or total width exceeds 64 bits: evaluate the
        RHS once into a wide scratch slot, split every LHS part into
        <=64-bit pieces, and hand each piece its slice of the scratch value.

        ``_emit_concat_lhs``'s own path computes the RHS as a single 64-bit
        expression and shifts it per part, which silently dropped every bit
        from 64 up (e.g. ``{hi, lo} = a + b`` with 128-bit operands, or the
        whole-element concat write ``w[i] <= {w[i][119:0], d}``).

        Returns None (caller keeps its existing path) when nothing exceeds
        64 bits, a part has a dynamic width, or the RHS shape isn't
        supported by the scratch emitter.
        """
        widths = [self._concat_part_width_info(p)[0] for p in lhs.parts]
        if any(w is None for w in widths):
            return None
        total = sum(w for w in widths if w is not None)
        if total <= _WORD_BITS and self._expr_width(rhs) <= _WORD_BITS and not self._rhs_needs_wide_eval(rhs):
            return None
        pieces: list[Expression] = []
        for part, width in zip(lhs.parts, widths, strict=True):
            split = self._split_concat_lhs_part(part, width or 0)
            if split is None:
                return None
            pieces.extend(split)
        piece_widths = [self._concat_part_width_info(p)[0] or 0 for p in pieces]

        n_words = max(
            (total + _WORD_BITS - 1) // _WORD_BITS,
            (self._expr_max_internal_width(rhs) + _WORD_BITS - 1) // _WORD_BITS,
            self._module_max_wide_words(),
        )
        self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, n_words)
        self._reset_scratch()
        slot = self._alloc_scratch()
        # Fresh `_et_pending` scope: see `_emit_wide_lhs_write_new`.
        with self._fresh_expression_scope() as et_pending:
            scratch_lines = self._emit_wide_expr_to_scratch(rhs, slot, n_words, total, indent)
        if scratch_lines is None:
            self._reset_scratch()
            return None
        self._needs_wide_helpers = True
        pad = "    " * indent

        def word_slice(arr: str, offset: int, width: int) -> str:
            word, shift = divmod(offset, _WORD_BITS)
            if shift == 0:
                raw = f"{arr}[{word}]"
            elif shift + width <= _WORD_BITS:
                raw = f"({arr}[{word}] >> {shift})"
            else:
                raw = f"(({arr}[{word}] >> {shift}) | ({arr}[{word + 1}] << {_WORD_BITS - shift}))"
            return f"({raw} & _word_mask64({width}))"

        extracts: list[tuple[str, str]] = []
        offset = total
        for width in piece_widths:
            offset -= width
            extracts.append((word_slice(f"_sc{slot}_v", offset, width), word_slice(f"_sc{slot}_m", offset, width)))
        lines = self._emit_concat_lhs(
            Concatenation(pieces),
            rhs,
            indent,
            is_nba=is_nba,
            part_extracts=extracts,
            prelude=[f"{pad}{t}" for t in et_pending] + scratch_lines,
        )
        self._reset_scratch()
        return lines

    def _emit_mem_write(
        self,
        lhs: BitSelect,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str]:
        """Emit memory write: mem[addr] = rhs or mem[addr] <= rhs."""
        pad = "    " * indent
        access = self._resolve_memory_element_access(lhs, write=True)
        if access is None:
            raise NotImplementedError(
                "Compiled engine cannot resolve memory element write target: "
                "the LHS bit-select does not map to a known memory array. "
                "Use engine='vm' for this construct."
            )
        mid, idx, _name, _indices = access
        elem_w, _depth = self._mem_info[mid]
        marker_sid = self._mem_marker_sigs[mid]
        if elem_w > _WORD_BITS:
            words = self._mem_words(mid)
            rhs_access = self._resolve_memory_element_access(rhs)
            if rhs_access is not None:
                rhs_mid, rhs_idx, _rhs_name, _rhs_indices = rhs_access
                if self._mem_info[rhs_mid][0] == elem_w and self._memory_layout_matches(mid, rhs_mid):
                    return self._emit_wide_mem_copy_lines(
                        mid,
                        idx,
                        rhs_mid,
                        rhs_idx,
                        marker_sid=marker_sid,
                        indent=indent,
                        is_nba=is_nba,
                        track_change=False,
                    )
            rhs_source = self._resolve_signal_slice_source(rhs)
            # (Only a source at least as wide as the element: a narrower one
            # -- `mem[i] <= b` of a 1-bit `b` into a 65-bit element -- had
            # elem_w bits copied from it, past its end: x and garbage above
            # its width instead of zero extension.)
            if rhs_source is not None and self._slice_covers(rhs, elem_w):
                return self._emit_const_mem_range_write_lines(
                    mid,
                    idx,
                    0,
                    elem_w,
                    "0",
                    "0",
                    rhs_source=rhs_source,
                    marker_sid=marker_sid,
                    indent=indent,
                    is_nba=is_nba,
                )
            flat_parts = self._flatten_concat_identifier_parts(rhs)
            # Only a real concatenation, or a plain unsigned signal/slice:
            # concat parts are self-determined and zero-extended, but a bare
            # `~a`/`-a` takes the element's width (it was computed at a's
            # 8 bits: `m[i] <= ~a` of a 100-bit element gave 'hca), and a
            # signed `sb` sign-extends.
            if flat_parts is not None and (
                isinstance(rhs, Concatenation)
                or (all(part[0] == "sig" for part in flat_parts) and not self._expr_signed(rhs))
            ):
                return self._emit_wide_mem_flat_concat_lines(
                    mid,
                    idx,
                    flat_parts,
                    elem_w,
                    marker_sid=marker_sid,
                    indent=indent,
                    is_nba=is_nba,
                    track_change=False,
                )
            if isinstance(rhs, Concatenation):
                concat_lhs = self._build_whole_mem_concat_lhs(lhs, rhs, elem_w)
                if concat_lhs is not None:
                    return self._emit_concat_lhs(concat_lhs, rhs, indent, is_nba=is_nba)
            if isinstance(rhs, Literal) and not rhs.is_x and not rhs.is_z and int(rhs.value) == 0:
                return self._emit_wide_mem_zero_lines(
                    mid, idx, marker_sid=marker_sid, indent=indent, is_nba=is_nba, track_change=False
                )
        if elem_w > _WORD_BITS:
            # None of the shape-specific fast paths above matched (RHS is
            # some arbitrary computed expression, not a bare memory copy,
            # signal-slice, concat, or literal zero) -- e.g. `mem[i] = (a
            # << b) ^ c;`. This needs genuine multi-word arithmetic
            # (shifts/XOR/add propagating correctly across word
            # boundaries), which the narrow scalar emitter (`_emit_expr`/
            # `_emit_mask_expr`, used by `_emit_scalar_mem_write_lines`)
            # cannot do at all above 64 bits -- confirmed directly, it
            # silently discards everything from bit 64 up
            # (`narrow_accessors.pxi`'s `wmask()` caps at -1 for any width
            # >= 64), and even just reaching that narrow path here produced
            # a hard Cython compile error ("Cannot convert 'SimCtx *' to
            # Python object") for a 65-bit memory, since `c.mem_{mid}_val`
            # is a plain scalar `long long[]` that can't hold the element
            # at all. Route through the same recursive scratch-space
            # emitter a wide plain-signal assignment already uses
            # (`_emit_wide_mem_whole_write_lines`), which correctly
            # computes multi-word results.
            wide_lines = self._emit_wide_mem_whole_write_lines(
                mid, idx, rhs, elem_w, marker_sid=marker_sid, indent=indent, is_nba=is_nba
            )
            if wide_lines is not None:
                return wide_lines
            raise NotImplementedError(
                f"Compiled engine cannot yet compute this RHS expression shape as a >64-bit "
                f"whole-memory-element write (memory element width {elem_w}). Use engine='vm' "
                f"for this construct."
            )
        if mid in self._z_mems:
            rhs = isolate_operators(rhs)  # (keep a z: see _emit_z_store_lines)
        setup, rhs_val, rhs_mask = self._emit_rhs_low_word(rhs, elem_w, indent)
        return setup + self._emit_scalar_mem_write_lines(
            mid, idx, rhs_val, rhs_mask, elem_w, marker_sid=marker_sid, indent=indent, is_nba=is_nba, track_change=False
        )

    def _emit_const_mem_range_write_lines(  # noqa: PLR0913
        self,
        mid: int,
        idx: str,
        lsb_v: int,
        sel_w: int,
        rhs_val: str,
        rhs_mask: str,
        *,
        rhs_source: tuple[int, str] | None = None,
        marker_sid: int,
        indent: int,
        is_nba: bool,
    ) -> list[str]:
        """Emit a memory range write for a constant in-element bit range."""
        pad = "    " * indent
        elem_w, _depth = self._mem_info[mid]
        msb_v = lsb_v + sel_w - 1
        if elem_w > _WORD_BITS:
            if rhs_source is not None:
                rhs_sid, rhs_lsb = rhs_source
                if is_nba:
                    # Prefer the pre-edge-snapshot-reading twin whenever we
                    # know (from a same-body blocking-write pre-scan --
                    # `self._body_tainted_sids`, `None` outside seq bodies)
                    # that rhs_sid isn't a local blocking-written temp here.
                    # See _wmem{mid}_stage_insert_signal_slice_sv's own
                    # comment (_gen_wide_section.py) for why this matters.
                    if self._body_tainted_sids is not None and rhs_sid not in self._body_tainted_sids:
                        return [
                            f"{pad}_wmem{mid}_stage_insert_signal_slice_sv(c, sv, sm, ({idx}), {lsb_v},"
                            f" {rhs_sid}, <int>({rhs_lsb}), {sel_w})"
                        ]
                    return [
                        f"{pad}_wmem{mid}_stage_insert_signal_slice(c, ({idx}), {lsb_v}, {rhs_sid}, <int>({rhs_lsb}), {sel_w})"
                    ]
                return [
                    f"{pad}_wmem{mid}_assign_insert_signal_slice(c, ({idx}), {lsb_v}, {rhs_sid},"
                    f" <int>({rhs_lsb}), {sel_w}, {marker_sid})"
                ]
            words = self._mem_words(mid)
            lines = [] if is_nba else [f"{pad}_mchg = 0"]
            start_word = lsb_v // _WORD_BITS
            end_word = msb_v // _WORD_BITS
            for word_index in range(start_word, end_word + 1):
                chunk_lsb = max(lsb_v, word_index * _WORD_BITS)
                chunk_msb = min(msb_v, (word_index + 1) * _WORD_BITS - 1)
                chunk_w = chunk_msb - chunk_lsb + 1
                src_shift = chunk_lsb - lsb_v
                word_lsb = chunk_lsb - (word_index * _WORD_BITS)
                chunk_mask = f"_word_mask64({chunk_w})"
                word_mask = f"({chunk_mask} << {word_lsb})"
                chunk_val = (
                    f"((<unsigned long long>((({rhs_val}) >> {src_shift}))) & {chunk_mask})"
                    if src_shift
                    else f"((<unsigned long long>({rhs_val})) & {chunk_mask})"
                )
                chunk_rmask = (
                    f"((<unsigned long long>((({rhs_mask}) >> {src_shift}))) & {chunk_mask})"
                    if src_shift
                    else f"((<unsigned long long>({rhs_mask})) & {chunk_mask})"
                )
                if is_nba:
                    lines.extend(
                        [
                            f"{pad}c.nba_mem_range_mid[c.nba_mem_range_count] = {mid}",
                            f"{pad}c.nba_mem_range_addr[c.nba_mem_range_count] = (({idx}) * {words}) + {word_index}",
                            f"{pad}c.nba_mem_range_msb[c.nba_mem_range_count] = {word_lsb + chunk_w - 1}",
                            f"{pad}c.nba_mem_range_lsb[c.nba_mem_range_count] = {word_lsb}",
                            f"{pad}c.nba_mem_range_val[c.nba_mem_range_count] = <long long>({chunk_val})",
                            f"{pad}c.nba_mem_range_mask[c.nba_mem_range_count] = <long long>({chunk_rmask})",
                            f"{pad}_nba_mem_push(c)",
                        ]
                    )
                else:
                    word_addr = f"((({idx}) * {words}) + {word_index})"
                    new_val = (
                        f"((c.wide_mem_{mid}_val[{word_addr}] & ~{word_mask})"
                        f" | ((({chunk_val}) & ~({chunk_rmask})) << {word_lsb}))"
                    )
                    new_mask = (
                        f"((c.wide_mem_{mid}_mask[{word_addr}] & ~{word_mask})"
                        f" | ((({chunk_rmask}) & {chunk_mask}) << {word_lsb}))"
                    )
                    lines.extend(
                        [
                            f"{pad}_mwvu = {new_val}",
                            f"{pad}_mwmu = {new_mask}",
                            f"{pad}if c.wide_mem_{mid}_val[{word_addr}] != _mwvu or c.wide_mem_{mid}_mask[{word_addr}] != _mwmu:",
                            f"{pad}    c.wide_mem_{mid}_val[{word_addr}] = _mwvu",
                            f"{pad}    c.wide_mem_{mid}_mask[{word_addr}] = _mwmu",
                            f"{pad}    _mchg = 1",
                        ]
                    )
            if is_nba:
                lines.append(f"{pad}c.nba_pending = 1")
            else:
                lines.extend(
                    [
                        f"{pad}if _mchg:",
                        f"{pad}    c.val[{marker_sid}] ^= 1",
                        f"{pad}    mark_dirty(c, {marker_sid})",
                    ]
                )
            return lines
        range_mask_int = ((1 << sel_w) - 1) << lsb_v
        range_mask = (
            f"(<unsigned long long>0x{range_mask_int:x})" if 0 <= msb_v < _WORD_BITS else _cy_hex(range_mask_int)
        )
        sel_mask = _cy_hex((1 << sel_w) - 1)
        if is_nba:
            return [
                f"{pad}c.nba_mem_range_mid[c.nba_mem_range_count] = {mid}",
                f"{pad}c.nba_mem_range_addr[c.nba_mem_range_count] = ({idx})",
                f"{pad}c.nba_mem_range_msb[c.nba_mem_range_count] = {msb_v}",
                f"{pad}c.nba_mem_range_lsb[c.nba_mem_range_count] = {lsb_v}",
                f"{pad}c.nba_mem_range_val[c.nba_mem_range_count] = ({rhs_val}) & ~({rhs_mask}) & {sel_mask}",
                f"{pad}c.nba_mem_range_mask[c.nba_mem_range_count] = ({rhs_mask}) & {sel_mask}",
                f"{pad}_nba_mem_push(c)",
                f"{pad}c.nba_pending = 1",
            ]
        return [
            f"{pad}_mwi = ({idx})",
            f"{pad}_mwv = (c.mem_{mid}_val[_mwi] & ~{range_mask})"
            f" | ((((<unsigned long long>(({rhs_val}) & ~({rhs_mask}))) << {lsb_v}) & {range_mask}))",
            f"{pad}_mwm = (c.mem_{mid}_mask[_mwi] & ~{range_mask})"
            f" | ((((<unsigned long long>({rhs_mask})) << {lsb_v}) & {range_mask}))",
            f"{pad}if c.mem_{mid}_val[_mwi] != _mwv or c.mem_{mid}_mask[_mwi] != _mwm:",
            f"{pad}    c.mem_{mid}_val[_mwi] = _mwv",
            f"{pad}    c.mem_{mid}_mask[_mwi] = _mwm",
            f"{pad}    c.val[{marker_sid}] ^= 1",
            f"{pad}    mark_dirty(c, {marker_sid})",
        ]

    def _emit_dynamic_mem_range_write_lines(  # noqa: PLR0913
        self,
        mid: int,
        idx: str,
        msb_expr: str,
        lsb_expr: str,
        rhs_val: str,
        rhs_mask: str,
        *,
        rhs_source: tuple[int, str] | None = None,
        marker_sid: int,
        indent: int,
        is_nba: bool,
    ) -> list[str]:
        """Emit a memory range write for dynamic in-element bounds using raw rhs value/mask expressions."""
        pad = "    " * indent
        elem_w, _depth = self._mem_info[mid]
        if elem_w > _WORD_BITS:
            if rhs_source is not None:
                rhs_sid, rhs_lsb = rhs_source
                sel_w_expr = f"(({msb_expr}) - ({lsb_expr}) + 1)"
                helper = f"_wmem{mid}_stage_insert_signal_slice" if is_nba else f"_wmem{mid}_assign_insert_signal_slice"
                if is_nba:
                    return [f"{pad}{helper}(c, ({idx}), ({lsb_expr}), {rhs_sid}, <int>({rhs_lsb}), {sel_w_expr})"]
                return [
                    f"{pad}{helper}(c, ({idx}), ({lsb_expr}), {rhs_sid}, <int>({rhs_lsb}), {sel_w_expr}, {marker_sid})"
                ]
            return self._emit_wide_mem_dynamic_range_lines(
                mid,
                idx,
                msb_expr,
                lsb_expr,
                rhs_val,
                rhs_mask,
                marker_sid=marker_sid,
                indent=indent,
                is_nba=is_nba,
            )
        # Only the bits within the element (IEEE 1364 5.2.1): a range below
        # bit 0 drops the value's low bits, one entirely outside writes
        # nothing (a negative lsb used to shift by a negative amount).
        clip = [
            f"{pad}_rmw_msb = ({msb_expr})",
            f"{pad}_rmw_lsb = ({lsb_expr})",
            f"{pad}_rmw_drop = 0",
            f"{pad}if _rmw_lsb < 0:",
            f"{pad}    _rmw_drop = -_rmw_lsb",
            f"{pad}    _rmw_lsb = 0",
            f"{pad}if _rmw_msb >= {elem_w}:",
            f"{pad}    _rmw_msb = {elem_w - 1}",
            f"{pad}if _rmw_msb >= _rmw_lsb and _rmw_drop < 64:",
        ]
        msb_expr, lsb_expr = "_rmw_msb", "_rmw_lsb"
        rhs_val = f"<long long>(<unsigned long long>({rhs_val}) >> _rmw_drop)"
        rhs_mask = f"<long long>(<unsigned long long>({rhs_mask}) >> _rmw_drop)"
        pad = pad + "    "
        if is_nba:
            return [
                *clip,
                f"{pad}c.nba_mem_range_mid[c.nba_mem_range_count] = {mid}",
                f"{pad}c.nba_mem_range_addr[c.nba_mem_range_count] = ({idx})",
                f"{pad}c.nba_mem_range_msb[c.nba_mem_range_count] = ({msb_expr})",
                f"{pad}c.nba_mem_range_lsb[c.nba_mem_range_count] = ({lsb_expr})",
                f"{pad}c.nba_mem_range_val[c.nba_mem_range_count] = ({rhs_val}) & ~({rhs_mask})",
                f"{pad}c.nba_mem_range_mask[c.nba_mem_range_count] = ({rhs_mask})",
                f"{pad}_nba_mem_push(c)",
                f"{pad}c.nba_pending = 1",
            ]
        return [
            *clip,
            f"{pad}_mwi = ({idx})",
            f"{pad}_mwv = (c.mem_{mid}_val[_mwi]"
            f" & ~(wmask(({msb_expr}) - ({lsb_expr}) + 1) << ({lsb_expr})))"
            f" | (((({rhs_val}) & ~({rhs_mask})) << ({lsb_expr})) & (wmask(({msb_expr}) - ({lsb_expr}) + 1) << ({lsb_expr})))",
            f"{pad}_mwm = (c.mem_{mid}_mask[_mwi] & ~(wmask(({msb_expr}) - ({lsb_expr}) + 1) << ({lsb_expr})))"
            f" | ((({rhs_mask}) << ({lsb_expr})) & (wmask(({msb_expr}) - ({lsb_expr}) + 1) << ({lsb_expr})))",
            f"{pad}if c.mem_{mid}_val[_mwi] != _mwv or c.mem_{mid}_mask[_mwi] != _mwm:",
            f"{pad}    c.mem_{mid}_val[_mwi] = _mwv",
            f"{pad}    c.mem_{mid}_mask[_mwi] = _mwm",
            f"{pad}    c.val[{marker_sid}] ^= 1",
            f"{pad}    mark_dirty(c, {marker_sid})",
        ]

    def _emit_mem_range_write(  # noqa: PLR0913
        self,
        mem_lhs: BitSelect,
        msb_expr: Expression,
        lsb_expr: Expression,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
        part_lsb: str | None = None,
        part_w: int = 1,
        bounds_known: bool = False,
    ) -> list[str]:
        """Emit memory partial-range write: memory[addr][msb:lsb] = rhs."""
        pad = "    " * indent
        access = self._resolve_memory_element_access(mem_lhs, write=True)
        if access is None:
            raise NotImplementedError(
                "Compiled engine cannot resolve memory range-select write target: "
                "the LHS does not map to a known memory array. "
                "Use engine='vm' for this construct."
            )
        mid, idx, name, _indices = access
        elem_w, _depth = self._mem_info[mid]
        marker_sid = self._mem_marker_sigs[mid]
        sig_base = self._memory_bases.get(name, 0)
        if part_lsb is None and isinstance(msb_expr, Literal) and isinstance(lsb_expr, Literal):
            msb_v = int(msb_expr.value) - sig_base
            lsb_v = int(lsb_expr.value) - sig_base
            sel_w = msb_v - lsb_v + 1
            rhs_source = None
            rhs_mem_source = None
            if elem_w > _WORD_BITS and sel_w > _WORD_BITS and self._slice_covers(rhs, sel_w):
                rhs_source = self._resolve_signal_slice_source(rhs)
                rhs_mem_source = self._resolve_memory_slice_source(rhs)
                if (
                    rhs_mem_source is not None
                    and rhs_mem_source[0] != mid
                    and self._mem_info[rhs_mem_source[0]][0] > _WORD_BITS
                ):
                    rhs_mid, rhs_idx, rhs_lsb = rhs_mem_source
                    return self._emit_wide_mem_insert_mem_slice_lines(
                        mid,
                        idx,
                        str(lsb_v),
                        rhs_mid,
                        rhs_idx,
                        rhs_lsb,
                        str(sel_w),
                        marker_sid=marker_sid,
                        indent=indent,
                        is_nba=is_nba,
                    )
            if elem_w > _WORD_BITS and sel_w > _WORD_BITS and rhs_source is None:
                return self._emit_wide_mem_range_insert_lines(
                    mid, idx, str(lsb_v), str(sel_w), sel_w, rhs, indent, marker_sid=marker_sid, is_nba=is_nba
                )
            setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(rhs, sel_w, "    " * indent)
            return setup + self._emit_const_mem_range_write_lines(
                mid,
                idx,
                lsb_v,
                sel_w,
                rhs_val,
                rhs_mask,
                rhs_source=rhs_source,
                marker_sid=marker_sid,
                indent=indent,
                is_nba=is_nba,
            )
        # Dynamic msb/lsb (rare). An x/z bound writes nothing (IEEE 1364
        # 5.2.1): its val bits used to pick the range, so an `assign` settled
        # while the bounds were still x wrote bit 0. (A `+:`/`-:` base is
        # x-aware already: `_emit_select_base`.)
        if part_lsb is None and not bounds_known:
            masks = [self._emit_mask_expr(e, 32) for e in (msb_expr, lsb_expr)]
            masks = [m for m in masks if m != "0"]
            if masks:
                inner = self._emit_mem_range_write(
                    mem_lhs, msb_expr, lsb_expr, rhs, indent + 1, is_nba=is_nba, bounds_known=True
                )
                return [f"{pad}if not ({' | '.join(f'({m})' for m in masks)}):", *inner]
        if part_lsb is not None:
            lsb = part_lsb
            msb = f"(({part_lsb}) + {part_w - 1})"
        else:
            msb = self._emit_expr(msb_expr, 32)
            lsb = self._emit_expr(lsb_expr, 32)
        if sig_base != 0:
            msb = f"(({msb}) - {sig_base})"
            lsb = f"(({lsb}) - {sig_base})"
        if elem_w > _WORD_BITS:
            # (A part select's width is static; see _slice_covers.)
            covered = part_lsb is None or self._slice_covers(rhs, part_w)
            rhs_source = self._resolve_signal_slice_source(rhs) if covered else None
            if rhs_source is not None:
                rhs_sid, rhs_lsb = rhs_source
                sel_w_expr = f"(({msb}) - ({lsb}) + 1)"
                helper = f"_wmem{mid}_stage_insert_signal_slice" if is_nba else f"_wmem{mid}_assign_insert_signal_slice"
                if is_nba:
                    return [f"{pad}{helper}(c, ({idx}), ({lsb}), {rhs_sid}, <int>({rhs_lsb}), {sel_w_expr})"]
                return [f"{pad}{helper}(c, ({idx}), ({lsb}), {rhs_sid}, <int>({rhs_lsb}), {sel_w_expr}, {marker_sid})"]
            rhs_mem_source = self._resolve_memory_slice_source(rhs) if covered else None
            if (
                rhs_mem_source is not None
                and rhs_mem_source[0] != mid
                and self._mem_info[rhs_mem_source[0]][0] > _WORD_BITS
            ):
                rhs_mid, rhs_idx, rhs_lsb = rhs_mem_source
                return self._emit_wide_mem_insert_mem_slice_lines(
                    mid,
                    idx,
                    lsb,
                    rhs_mid,
                    rhs_idx,
                    rhs_lsb,
                    f"(({msb}) - ({lsb}) + 1)",
                    marker_sid=marker_sid,
                    indent=indent,
                    is_nba=is_nba,
                )
            if part_lsb is not None:
                return self._emit_wide_mem_range_insert_lines(
                    mid, idx, lsb, str(part_w), part_w, rhs, indent, marker_sid=marker_sid, is_nba=is_nba
                )
        setup, rhs_val, rhs_mask = self._emit_scoped_value_mask(rhs, elem_w, "    " * indent)
        return setup + self._emit_dynamic_mem_range_write_lines(
            mid,
            idx,
            msb,
            lsb,
            rhs_val,
            rhs_mask,
            marker_sid=marker_sid,
            indent=indent,
            is_nba=is_nba,
        )

    def _emit_condition_lines_and_expr(self, condition: Expression, indent: int) -> tuple[list[str], str, str]:
        """Return (setup_lines, value_expr, mask_expr) for a statement condition's truthiness check.

        `mask_expr` is only meaningful for callers (`_emit_while`) that
        explicitly combine it with `value_expr` via `value & ~mask` for
        the "known-1-bit-anywhere-forces-true" precision rule on the
        NARROW path -- for the WIDE path, `wide_logical_truth` already
        bakes that exact precision rule into `value_expr` alone, so
        `mask_expr` is just the literal `"0"` there (`value & ~0 ==
        value`, a no-op AND). Callers that only need the value
        (`_emit_if`/`_emit_for`, which already rely on the "value reads 0
        wherever the true result is ambiguous" convention) can ignore it.

        The condition's own self-determined width, NOT a hardcoded 1 --
        harmless when the condition is already self-determined-1-bit (a
        comparison, reduction, `!`), but wrong when it's itself a further
        TernaryOp/Concatenation/Replication, whose OWN internal
        merge/shift computation is sized by the incoming width (the same
        bug already fixed for `_emit_ternary_value_mask_exprs`'s own
        condition -- these call sites were never audited for it since
        the differential fuzzer never generated real `if`/`for`/`while`
        statements before `test_differential_statements.py`, phase 1).
        Confirmed against Icarus for `if ((^a3) ? a2 : {2{a7}})` --
        forcing the ternary's x-merge to compute at width 1 instead of
        its own 16-bit self-width corrupted every bit beyond bit 0.

        When the condition's own self-determined width exceeds 64 bits,
        or it touches a signal wider than 64 bits anywhere in its tree
        (either can happen independently -- a wide `Concatenation`
        member built entirely from narrow signals still has a wide
        RESULT width, and a narrow-result reduction can still read a
        wide signal internally), the narrow scalar `_emit_expr` cannot
        represent it at all: it only ever returns a single `long long`.
        Route those through the wide scratch emitter + `wide_logical_truth`
        instead (the same pattern already used for a wide `TernaryOp`
        condition in `_wide_emitter.py`, reused here since a statement
        condition needs the identical "reduce to one known-truth
        scalar" operation) -- correctly reading/computing every word,
        not just the low one. Falls back to the narrow path if the wide
        emitter can't handle this particular condition shape either
        (preserves whatever the narrow path already did for such cases,
        rather than turning an existing compile into a hard failure).
        Confirmed against Icarus for `if ((cond) ? $signed($signed({a6,
        a5, a1[1:0]})) : $unsigned((~^a4[4])))` where the ternary's own
        combined width is 147 bits.
        """
        pad = "    " * indent
        w = self._expr_width(condition)
        wide = (
            w > _WORD_BITS
            or self._expr_uses_wide_signal(condition)
            or self._expr_max_internal_width(condition) > _WORD_BITS
        )
        if wide:
            # Scratch arrays are declared ONCE per combinational/process
            # function at a FIXED size (`_dynamic_max_wide_words`,
            # tracked as a running peak across every wide-scratch use in
            # the module) -- normally only updated inside
            # `_emit_wide_lhs_write_new` (a wide ASSIGNMENT's own word
            # count). A wide CONDITION reached only through this helper
            # (no assignment involved) never went through that path, so
            # its own word requirement was never counted -- silently
            # UNDER-sizing the `_sc{n}_v[N]`/`_sc{n}_m[N]` C arrays this
            # code then indexes past the end of (a real, confirmed stack
            # buffer overflow, not just a wrong-answer bug). Mirrors the
            # identical `n_words` computation `_emit_wide_lhs_write_new`
            # already does. Confirmed via direct .pyx inspection for `if
            # ((cond) ? $signed($signed({a6, a5, a1[1:0]})) : ...)`,
            # whose 147-bit ternary needs 3 words but the arrays were
            # only declared `[2]` (sized for the 96-bit `y_stmt_N`
            # destination alone) before this fix.
            cond_n = max(1, (w + 63) // 64)
            cond_n = max(cond_n, (self._expr_max_internal_width(condition) + 63) // 64)
            cond_n = max(cond_n, self._module_max_wide_words())
            self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, cond_n)
            cond_slot = self._alloc_scratch()
            cond_lines = self._emit_wide_expr_to_scratch(condition, cond_slot, cond_n, w, indent)
            if cond_lines is not None:
                truth_slot = self._alloc_scratch()
                cond_lines.append(
                    f"{pad}wide_logical_truth(_sc{truth_slot}_v, _sc{truth_slot}_m,"
                    f" _sc{cond_slot}_v, _sc{cond_slot}_m, {cond_n})"
                )
                self._free_scratch(cond_slot, truth_slot)
                return cond_lines, f"_sc{truth_slot}_v[0]", "0"
            self._free_scratch(cond_slot)
        setup, value, mask = self._emit_scoped_value_mask(condition, w, pad)
        if self._z_visible(condition):
            # (A z bit's val is 1: `if (n)` of an undriven net was true.)
            value = f"(({value}) & ~({mask}))"
        return setup, value, mask

    def _emit_if(self, stmt: IfStatement, indent: int, *, context: str = "process") -> list[str]:
        """Emit if/else as Cython if/else."""
        pad = "    " * indent
        with self._fresh_expression_scope() as pending:
            cond_setup, cond, _cond_mask = self._emit_condition_lines_and_expr(stmt.condition, indent)
        et_lines = [f"{pad}{t}" for t in pending]
        # `et_lines` (the hoisted `_et{n}_v = ...` declarations for any
        # narrow-enough-to-delegate TernaryOp sub-node the wide condition
        # emitter reached, e.g. `(a3 ? a2 : a6[16])` inside a larger
        # wide-signal-touching condition) MUST come before `cond_setup`,
        # not after -- `cond_setup` is exactly the code that USES those
        # hoisted `_et{n}_v` placeholders (e.g. a `wide_mux(...)` call
        # taking `_et0_v`/`_et0_m` as its condition operand), so emitting
        # it first referenced an as-yet-uninitialized `cdef long long
        # _et0_v` in the generated Cython -- a real use-before-define bug,
        # not just a wrong-answer one (confirmed via direct .pyx
        # inspection: `_et0_v` was declared bare at the top of the
        # function, USED by a `wide_mux` call, and only THEN assigned a
        # few lines later). Every other `_et_pending` consumer in this
        # codebase (`_process_compiler.py`'s continuous-assign path, the
        # narrow-scalar LHS-write fallback above) already puts `et_lines`
        # first for exactly this reason. Confirmed wrong against Icarus
        # for `if (a7 & ((a3 ? a2 : a6[16]) ? (a7 ? a2[1] : a6[9]) :
        # (!a2))) ...`.
        lines = [*et_lines, *cond_setup, f"{pad}if ({cond}):"]

        if stmt.then_body:
            body = self._emit_scoped(stmt.then_body, indent + 1, context=context)
            lines.extend(body if body else [f"{'    ' * (indent + 1)}pass"])
        else:
            lines.append(f"{'    ' * (indent + 1)}pass")

        if stmt.else_body:
            lines.append(f"{pad}else:")
            body = self._emit_scoped(stmt.else_body, indent + 1, context=context)
            lines.extend(body if body else [f"{'    ' * (indent + 1)}pass"])

        return lines

    def _emit_case(self, stmt: CaseStatement, indent: int, *, context: str = "process") -> list[str]:
        """Emit case/casex/casez as if/elif chain."""
        sel_w = self._expr_width(stmt.expression)
        is_casex = hasattr(stmt, "case_type") and stmt.case_type in ("casex", "casez")

        # A case-item literal may declare a width WIDER than the case
        # expression's own self-determined width (this fuzzer deliberately
        # generates that mismatch) -- Verilog widens the NARROWER operand
        # to match at comparison time, it never truncates the WIDER one.
        # Using only the expression's own width here silently discarded
        # an over-width item's own high bits before comparing, which can
        # turn a definite-bit requirement in those discarded positions
        # into "no requirement at all", causing a spurious match. Confirmed
        # against Icarus (cross-engine) for `casez (a4)` whose first item
        # is a 66-bit literal but `a4` itself is only 64 bits wide, with
        # `a4` fully x: widening `a4` (sign-extended, so also x in the new
        # top bits) correctly keeps every engine falling through to
        # `default`, but truncating the 66-bit literal to 64 bits (the
        # previous behavior) discarded its definite top two bits ('1','0')
        # and let it spuriously match.
        for item in stmt.items:
            if item.is_default:
                continue
            for val_expr in item.values:
                iw = self._expr_width(val_expr)
                if iw > sel_w:
                    sel_w = iw

        if sel_w > _WORD_BITS:
            wide_result = self._emit_case_wide(stmt, indent, sel_w, is_casex, context=context)
            if wide_result is not None:
                return wide_result
            # Wide emission couldn't handle this particular expression
            # shape -- fall back to the previous (narrow, over-width-item
            # truncating) behavior rather than failing to compile outright,
            # matching the established fallback pattern used elsewhere in
            # this file for expressions the wide emitter doesn't support.
            sel_w = self._expr_width(stmt.expression)

        return self._emit_case_narrow(stmt, indent, sel_w, is_casex, context=context)

    def _emit_case_narrow(
        self, stmt: CaseStatement, indent: int, sel_w: int, is_casex: bool, *, context: str = "process"
    ) -> list[str]:
        """Emit case/casex/casez as if/elif chain using the narrow (<=64-bit) expr emitter."""
        pad = "    " * indent
        # `signed_override=False`: widening the case expression (or an
        # item literal) up to the shared `sel_w` must ZERO-extend, never
        # sign-extend -- regardless of the case expression's own declared
        # signedness. Without this, `_emit_expr`'s default (natural
        # signedness) sign-extends whenever the value's sign bit is
        # DEFINITELY known-1 (only an AMBIGUOUS sign bit degenerates to a
        # zero-extend, via the unrelated "value reads 0 wherever ambiguous"
        # convention -- masking this bug for fully-x selectors but not
        # known ones). Confirmed against Icarus (cross-engine) for
        # `casex (a0)` with a signed 1-bit `a0 == 1` (i.e. -1) against a
        # 3-bit item `3'b0zz`: sign-extending a0 gives `111`, mismatching
        # the pattern's definite leading `0`, but Icarus zero-extends it
        # to `001`, correctly matching. Mirrors the identical fix in
        # `_emit_case_wide`.
        # (Every item test repeats the selector text, and item bodies are
        # emitted between the tests: only the expressions are scoped.)
        expr_setup: list[str] = []
        lines: list[str] = []
        default_lines: list[str] = []
        first = True

        # For casex/casez, we need mask expressions for don't-care matching.
        # Plain `case` also needs one: its match rule is exact 4-state
        # (===) equality, not just value equality -- an x/z-bearing
        # selector must NOT match a same-valued-but-fully-known item
        # (matching Verilog's === semantics for `case`, distinct from
        # casex/casez's wildcard matching below). `_emit_mask_expr`
        # (width-aware, unlike `_emit_expr_mask`'s own-natural-width-only
        # mask below) keeps the mask consistently extended/truncated to
        # the same `sel_w` the value comparison already uses -- item
        # literals can have a different declared width than the selector
        # (this fuzzer's differential harness deliberately generates that
        # mismatch). Confirmed against Icarus (cross-engine) for
        # `case (a2[14]) 1'b0: ... default: ...` with `a2` fully x: the
        # previous value-only `==` compared x's conventional "stored as
        # 0" value against the known literal 0 and wrongly matched,
        # instead of falling through to `default` like every other engine.
        with self._expression_temporaries(pad, expr_setup):
            # (Raw where the selector may carry z, else val cleared under
            # the mask: an x bit and a z bit differ.)
            sel_expr, sel_clean = self._z_read_expr(stmt.expression)
            sel = self._emit_expr(sel_expr, sel_w, signed_override=False)
            # (casex/casez too: `_emit_expr_mask` has no concatenation case,
            # so `{r[3:2], 2'b11}` with r x had no don't-care bits; ivtest
            # pr2202846a.)
            sel_mask = self._emit_mask_expr(sel_expr, sel_w, signed_override=False)
            if sel_clean:
                sel = f"(({sel}) & ~({sel_mask}))"

        if any(len(item.values) > _MAX_INLINE_CASE_VALUES for item in stmt.items if not item.is_default):
            return expr_setup + self._emit_case_narrow_many_values(
                stmt, indent, sel_w, is_casex, sel, sel_mask, context=context
            )

        for item in stmt.items:
            if item.is_default:
                default_lines = self._emit_scoped(item.body, indent + 1, context=context) if item.body else []
                continue

            # Build comparison conditions
            conds = []
            with self._expression_temporaries(pad, expr_setup):
                for val_expr in item.values:
                    conds.append(self._case_item_cond(stmt, sel, sel_mask, val_expr, sel_w))
            cond = " or ".join(conds) if conds else "0"

            keyword = "if" if first else "elif"
            lines.append(f"{pad}{keyword} {cond}:")
            first = False

            if item.body:
                body = self._emit_scoped(item.body, indent + 1, context=context)
                lines.extend(body if body else [f"{'    ' * (indent + 1)}pass"])
            else:
                lines.append(f"{'    ' * (indent + 1)}pass")

        if default_lines:
            if first:
                # Only a default item ΓÇö unconditional
                lines.extend(default_lines)
            else:
                lines.append(f"{pad}else:")
                lines.extend(default_lines if default_lines else [f"{'    ' * (indent + 1)}pass"])
        elif not first:
            # No default ΓÇö no else needed
            pass

        # If case had no items at all, emit pass
        if not lines:
            lines.append(f"{pad}pass  # empty case")

        return [*expr_setup, *lines]

    def _case_item_cond(self, stmt: CaseStatement, sel: str, sel_mask: str, val_expr: Expression, sel_w: int) -> str:
        """A narrow case item's match against the selector (*sel*/*sel_mask*,
        val already cleaned unless it may carry z). ``case``: every bit
        equal, x and z included; ``casez``: z bits of either side don't
        care; ``casex``: x and z bits of either side don't care."""
        item, clean = self._z_read_expr(val_expr)
        val = self._emit_expr(item, sel_w, signed_override=False)
        val_mask = self._emit_mask_expr(item, sel_w, signed_override=False)
        if clean:
            val = f"(({val}) & ~({val_mask}))"
        kind = getattr(stmt, "case_type", "case")
        if kind == "casex":
            # (match when (sel_val ^ item_val) & ~(sel_mask | item_mask) == 0)
            return f"(({sel}) ^ ({val})) & ~(({sel_mask}) | ({val_mask})) == 0"
        if kind == "casez":
            dc = f"((({sel}) & ({sel_mask})) | (({val}) & ({val_mask})))"
            return f"(((({sel}) ^ ({val})) | (({sel_mask}) ^ ({val_mask}))) & ~{dc} & wmask({sel_w})) == 0"
        return f"((({sel}) == ({val})) and (({sel_mask}) == ({val_mask})))"

    def _emit_case_narrow_many_values(  # noqa: PLR0913
        self,
        stmt: CaseStatement,
        indent: int,
        sel_w: int,
        is_casex: bool,
        sel: str,
        sel_mask: str,
        *,
        context: str,
    ) -> list[str]:
        """Emit large case items as shallow checks, evaluated in item order."""
        pad = "    " * indent
        n = self._et_count
        self._et_count += 1
        done = f"_case_done{n}"
        hit = f"_case_hit{n}"
        expr_setup: list[str] = []
        lines = [f"{pad}cdef int {done} = 0", f"{pad}cdef int {hit} = 0"]
        default_item = None

        for item in stmt.items:
            if item.is_default:
                default_item = item
                continue

            conds = []
            with self._expression_temporaries(pad, expr_setup):
                for val_expr in item.values:
                    conds.append(self._case_item_cond(stmt, sel, sel_mask, val_expr, sel_w))

            if len(conds) <= _MAX_INLINE_CASE_VALUES:
                cond = " or ".join(conds) if conds else "0"
                lines.append(f"{pad}if not {done} and ({cond}):")
                body_indent = indent + 1
            else:
                lines.append(f"{pad}if not {done}:")
                lines.append(f"{pad}    {hit} = 0")
                for i in range(0, len(conds), _MAX_INLINE_CASE_VALUES):
                    cond = " or ".join(conds[i : i + _MAX_INLINE_CASE_VALUES])
                    lines.append(f"{pad}    if not {hit} and ({cond}):")
                    lines.append(f"{pad}        {hit} = 1")
                lines.append(f"{pad}    if {hit}:")
                body_indent = indent + 2

            body_pad = "    " * body_indent
            lines.append(f"{body_pad}{done} = 1")
            if item.body:
                lines.extend(self._emit_scoped(item.body, body_indent, context=context))

        if default_item is not None:
            lines.append(f"{pad}if not {done}:")
            default_lines = (
                self._emit_scoped(default_item.body, indent + 1, context=context) if default_item.body else []
            )
            lines.extend(default_lines if default_lines else [f"{pad}    pass"])

        return [*expr_setup, *lines]

    def _emit_case_wide(
        self, stmt: CaseStatement, indent: int, sel_w: int, is_casex: bool, *, context: str = "process"
    ) -> list[str] | None:
        """Emit case/casex/casez when the comparison width exceeds 64 bits.

        Returns None if any operand's wide emission isn't supported for
        this expression shape, letting the caller fall back to the narrow
        (over-width-item-truncating) path rather than failing to compile.

        All item match checks are computed in a FIRST PASS and retained
        in integer `_casematch{n}` locals before any item body is emitted
        in the second pass. Each value is compared immediately, letting
        subsequent values reuse its scratch arrays. This is not just an
        optimization -- computing a
        match check as a raw scratch-array comparison (`_sc{slot}_v[wi]
        == ...`) and only consuming it later, inside a subsequent
        `elif`, is unsound: an item's own body can itself contain a wide
        assignment, and `_emit_wide_lhs_write_new` unconditionally calls
        `_reset_scratch()` at its start -- reusing scratch-slot INDICES
        (and therefore overwriting the `_sc{slot}_v`/`_m` arrays) for its
        own unrelated computation before a LATER `elif` in this same
        chain gets to read what it thought was still the selector's or
        an earlier item's data. `cdef bint` locals are plain stack
        variables, entirely outside the `_sc{n}` scratch pool, so they
        survive untouched across any number of nested scratch resets.
        Confirmed against Icarus (cross-engine) for a `casex` whose
        first matching item's own body contained an if/else with two
        wide (96-bit) blocking assigns: the SECOND item's match check
        (word_conds. built from raw scratch slots) got corrupted by the
        first item's own body execution, even though the first item
        never actually matched.
        """
        pad = "    " * indent
        n_words = (sel_w + _WORD_BITS - 1) // _WORD_BITS
        n_words = max(n_words, self._module_max_wide_words())
        self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, n_words)

        setup: list[str] = []
        sel_slot = self._alloc_scratch()
        # Widening the case expression (or an item literal) up to the
        # comparison's shared `sel_w` must ZERO-extend, never sign-extend
        # -- regardless of the case expression's own declared signedness.
        # Confirmed against Icarus (cross-engine) for a signed selector
        # narrower than a casez item pattern, both fully x: sign-extending
        # the selector would x-fill (and therefore wildcard, matching the
        # narrow path's OR-of-masks formula) the extension bits, but
        # Icarus requires those extension bits to be definite 0, correctly
        # mismatching a pattern with a definite 1 there. The narrow path
        # (`_emit_case_narrow`) already behaves this way for its VALUE
        # half incidentally -- `_sign_ext` operates on `c.val[sid]`, whose
        # x/z-masked bits are already forced to 0 by the "value reads 0
        # wherever ambiguous" convention, so sign-extending an ambiguous
        # sign bit degenerates to a zero-extend -- but its MASK half
        # (`_emit_expr_mask`, called with no width argument) never
        # extends the mask into those bits at all, leaving them
        # definite-0 unconditionally. `signed_override=False` here
        # reproduces that same net effect directly and unambiguously
        # for both value and mask, rather than relying on the
        # narrow path's incidental interaction between two separately
        # under-specified pieces.
        sel_expr, sel_clean = self._z_read_expr(stmt.expression)  # (see _emit_case_narrow)
        sel_lines = self._emit_wide_expr_to_scratch(sel_expr, sel_slot, n_words, sel_w, indent, signed_override=False)
        if sel_lines is None:
            self._free_scratch(sel_slot)
            return None
        setup.extend(sel_lines)
        if sel_clean:
            setup.extend(f"{pad}_sc{sel_slot}_v[{i}] &= ~_sc{sel_slot}_m[{i}]" for i in range(n_words))
        # (wide_case_match: 0 case, 1 casex, 2 casez)
        wildcards = {"casex": 1, "casez": 2}.get(getattr(stmt, "case_type", "case"), 0)

        match_flags: list[str | None] = []
        for item in stmt.items:
            if item.is_default:
                match_flags.append(None)
                continue

            n = self._et_count
            self._et_count += 1
            flag = f"_casematch{n}"
            setup.append(f"{pad}cdef int {flag} = 0")
            for val_expr in item.values:
                val_slot = self._alloc_scratch()
                item_expr, item_clean = self._z_read_expr(val_expr)
                val_lines = self._emit_wide_expr_to_scratch(
                    item_expr, val_slot, n_words, sel_w, indent, signed_override=False
                )
                if val_lines is None:
                    self._free_scratch(val_slot, sel_slot)
                    return None
                setup.extend(val_lines)
                if item_clean:
                    setup.extend(f"{pad}_sc{val_slot}_v[{i}] &= ~_sc{val_slot}_m[{i}]" for i in range(n_words))
                # Compare before reusing this scratch slot for the next value.
                # The selector stays live; every item match flag is frozen
                # before any case body can overwrite scratch arrays.
                setup.append(
                    f"{pad}if not {flag} and wide_case_match("
                    f"_sc{sel_slot}_v, _sc{sel_slot}_m, _sc{val_slot}_v, _sc{val_slot}_m,"
                    f" {n_words}, {wildcards}):"
                )
                setup.append(f"{pad}    {flag} = 1")
                self._free_scratch(val_slot)
            # `cdef int`, not `cdef bint` -- `_gen_sections.py`'s
            # `_hoist_inline_cdefs` (which every process-function
            # generator already runs specifically because Cython forbids
            # `cdef` inside conditional blocks, exactly the position this
            # match check needs to live in for a case statement nested
            # inside another's `default` arm) only recognizes
            # `int`/`long long`/`unsigned long long` via its regex, not
            # `bint` -- an unrecognized type passes through unhoisted and
            # fails to compile with "cdef statement not allowed here".
            # 0/1 semantics are identical for this purpose.
            match_flags.append(flag)

        self._free_scratch(sel_slot)

        lines: list[str] = []
        default_lines: list[str] = []
        first = True

        for item, flag in zip(stmt.items, match_flags, strict=True):
            if item.is_default:
                default_lines = self._emit_scoped(item.body, indent + 1, context=context) if item.body else []
                continue

            keyword = "if" if first else "elif"
            lines.append(f"{pad}{keyword} {flag}:")
            first = False

            if item.body:
                body = self._emit_scoped(item.body, indent + 1, context=context)
                lines.extend(body if body else [f"{'    ' * (indent + 1)}pass"])
            else:
                lines.append(f"{'    ' * (indent + 1)}pass")

        if default_lines:
            if first:
                lines.extend(default_lines)
            else:
                lines.append(f"{pad}else:")
                lines.extend(default_lines if default_lines else [f"{'    ' * (indent + 1)}pass"])

        if not lines:
            lines.append(f"{pad}pass  # empty case")

        return setup + lines

    def _emit_for(self, stmt: ForLoop, indent: int, *, context: str = "process") -> list[str]:
        """Emit for loop as Cython while loop.

        If the loop variable is a local integer (not a signal), it is tracked
        as a Cython local variable so that the init, condition, and update all
        work correctly.
        """
        # Detect local loop variable: init assigns to an Identifier not in signal_map
        loop_var_name: str | None = None
        if isinstance(stmt.init, BlockingAssign) and isinstance(stmt.init.lhs, Identifier):
            if self._signal_map.get(stmt.init.lhs.name) is None:
                lv_name = stmt.init.lhs.name
                # Don't shadow an existing local
                if lv_name not in self._local_vars:
                    cy_name = f"_lv_{lv_name}"
                    self._local_vars[lv_name] = cy_name
                    loop_var_name = lv_name

        lines: list[str] = []
        # init
        lines.extend(self._emit_stmt(stmt.init, indent, context=context))
        pad = "    " * indent
        lines.append(f"{pad}while True:")
        inner_pad = "    " * (indent + 1)
        # The loop's condition, body and update run on some paths only (zero or more
        # times): their node-cache entries are dropped after the loop (`_emit_scoped`).
        loop_node_vals, loop_node_masks = dict(self._et_node_vals), dict(self._et_node_masks)
        if stmt.signed_var and isinstance(stmt.init, BlockingAssign) and isinstance(stmt.init.lhs, Identifier):
            loop_width = self._expr_width(stmt.init.lhs)
            if loop_var_name is not None:
                lines.append(f"{inner_pad}if {self._local_vars[loop_var_name]} < 0:")
                lines.append(f"{inner_pad}    break")
            elif loop_width > 1:
                loop_expr = self._emit_expr(stmt.init.lhs, loop_width)
                lines.append(f"{inner_pad}if ((({loop_expr}) >> {loop_width - 1}) & 1) != 0:")
                lines.append(f"{inner_pad}    break")
        # Self-determined width (+ wide-condition routing) -- see
        # `_emit_condition_lines_and_expr`'s docstring.
        cond_setup, cond, _cond_mask = self._emit_condition_lines_and_expr(stmt.condition, indent + 1)
        lines.extend(cond_setup)
        lines.append(f"{inner_pad}if not ({cond}):")
        lines.append(f"{inner_pad}    break")
        # body
        if stmt.body:
            lines.extend(self._emit_stmt(stmt.body, indent + 1, context=context))
        # update
        lines.extend(self._emit_stmt(stmt.update, indent + 1, context=context))
        self._et_node_vals, self._et_node_masks = loop_node_vals, loop_node_masks

        # Remove local var after loop scope
        if loop_var_name is not None:
            del self._local_vars[loop_var_name]

        return lines

    def _emit_repeat(self, stmt: RepeatLoop, indent: int, *, context: str = "process") -> list[str]:
        """Emit repeat loop as a finite Cython for loop.

        The repeat count is evaluated once before the loop body. If the count
        expression contains any X/Z bits, the compiled path matches the
        reference executor by running zero iterations.
        """
        pad = "    " * indent
        inner_pad = "    " * (indent + 1)
        temp_index = self._next_temp_index()
        count_name = f"_lv_repeat_count_{temp_index}"
        iter_name = f"_lv_repeat_i_{temp_index}"
        count_width = max(self._expr_width(stmt.count), 1)
        count_setup, count_expr, count_mask = self._emit_scoped_value_mask(stmt.count, count_width, pad)

        lines = [
            *count_setup,
            f"{pad}{count_name} = 0",
            f"{pad}if ({count_mask}) == 0:",
            f"{inner_pad}{count_name} = ({count_expr})",
            f"{pad}for {iter_name} in range({count_name}):",
        ]

        if stmt.body:
            body = self._emit_scoped(stmt.body, indent + 1, context=context)
            lines.extend(body if body else [f"{inner_pad}pass"])
        else:
            lines.append(f"{inner_pad}pass")
        if context == "process":
            lines.append(f"{inner_pad}if c.finished:")
            lines.append(f"{inner_pad}    return")

        return lines

    def _emit_while(self, stmt: WhileLoop, indent: int, *, context: str = "process") -> list[str]:
        """Emit while loop with the same bounded-iteration guard as the interpreter."""
        pad = "    " * indent
        inner_pad = "    " * (indent + 1)
        temp_index = self._next_temp_index()
        iter_name = f"_lv_while_iters_{temp_index}"
        # Self-determined width (+ wide-condition routing) -- see
        # `_emit_condition_lines_and_expr`'s docstring.
        cond_setup, cond, cond_mask = self._emit_condition_lines_and_expr(stmt.condition, indent + 1)

        lines = [
            f"{pad}{iter_name} = 0",
            f"{pad}while True:",
            *cond_setup,
            # A known-1 bit anywhere makes the condition definitely true
            # regardless of unrelated x/z bits elsewhere (mirrors
            # Value.reduce_or / TernaryOp in sim/evaluator.py) -- checking
            # `cond_mask != 0` alone here broke the loop on ANY x/z bit even
            # when a known-1 bit elsewhere already determined the loop
            # should continue. `_emit_if`/`_emit_for` get this right for
            # free by not consulting the mask at all (an x/z bit's value
            # bit is conventionally stored as 0, so a plain truthiness
            # check on `cond` already implements "known-1 forces true,
            # else false") -- this loop's explicit mask check needs the
            # same three-way logic instead. `cond_mask` is the literal
            # "0" (a no-op) when `_emit_condition_lines_and_expr` already
            # routed through the wide-aware path, since
            # `wide_logical_truth` bakes this same precision rule into
            # `cond` alone there.
            f"{inner_pad}if not (({cond}) & ~({cond_mask})):",
            f"{inner_pad}    break",
        ]

        if stmt.body:
            body = self._emit_scoped(stmt.body, indent + 1, context=context)
            lines.extend(body if body else [f"{inner_pad}pass"])
        else:
            lines.append(f"{inner_pad}pass")
        if context == "process":
            lines.append(f"{inner_pad}if c.finished:")
            lines.append(f"{inner_pad}    return")

        lines.append(f"{inner_pad}{iter_name} += 1")
        lines.append(f"{inner_pad}if {iter_name} > PROCESS_LOOP_LIMIT:")
        if context == "init":
            lines.append(f"{inner_pad}    raise RuntimeError('While loop exceeded {_PROCESS_LOOP_LIMIT} iterations')")
        else:
            lines.append(f"{inner_pad}    c.error_code = ERR_WHILE_LOOP_LIMIT")
            # (A user function returns `long long`: a bare `return` didn't
            # compile, so no compiled design could have a while loop in one.)
            lines.append(f"{inner_pad}    return{' 0' if context == 'function' else ''}")
        return lines

    def _emit_forever(self, stmt: ForeverLoop, indent: int, *, context: str = "process") -> list[str]:
        """Emit forever loop with shared bounded-iteration guard."""
        pad = "    " * indent
        inner_pad = "    " * (indent + 1)
        temp_index = self._next_temp_index()
        iter_name = f"_lv_forever_iters_{temp_index}"

        lines = [
            f"{pad}{iter_name} = 0",
            f"{pad}while True:",
        ]

        if stmt.body:
            body = self._emit_scoped(stmt.body, indent + 1, context=context)
            lines.extend(body if body else [f"{inner_pad}pass"])
        else:
            lines.append(f"{inner_pad}pass")
        if context == "process":
            lines.append(f"{inner_pad}if c.finished:")
            lines.append(f"{inner_pad}    return")

        lines.append(f"{inner_pad}{iter_name} += 1")
        lines.append(f"{inner_pad}if {iter_name} > PROCESS_LOOP_LIMIT:")
        if context == "init":
            lines.append(f"{inner_pad}    raise RuntimeError('Forever loop exceeded {_PROCESS_LOOP_LIMIT} iterations')")
        else:
            lines.append(f"{inner_pad}    c.error_code = ERR_FOREVER_LOOP_LIMIT")
            # (A user function returns `long long`: a bare `return` didn't
            # compile, so no compiled design could have a while loop in one.)
            lines.append(f"{inner_pad}    return{' 0' if context == 'function' else ''}")
        return lines

    def _next_temp_index(self) -> int:
        """Allocate a unique suffix for generated local temporaries."""
        index = self._temp_var_counter
        self._temp_var_counter += 1
        return index

    # ΓöÇΓöÇ System task codegen ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    def _emit_system_task(self, stmt: SystemTaskCall, indent: int, *, context: str = "process") -> list[str]:
        """Emit code for $write, $display, $fflush, $finish, $stop, and the
        severity tasks ($info/$warning/$error/$fatal, see sim/severity.py)."""
        pad = "    " * indent
        severity = severity_display(stmt)
        if severity is not None:
            display, fatal = severity
            lines = self._emit_system_task(display, indent, context=context)
            if fatal:
                lines.extend(self._emit_finish_lines(pad, "$fatal", context))
            return lines
        name = stmt.task_name.lower()

        if name == "$fflush":
            return [f"{pad}pass  # $fflush (no-op in compiled)"]

        if name in ("$finish", "$stop", "$exit"):
            return self._emit_finish_lines(pad, name, context)

        if name in ("$display", "$write"):
            # (Argument temporaries all go ahead of the output calls.)
            arg_setup: list[str] = []
            with self._expression_temporaries(pad, arg_setup):
                lines = self._emit_display_output(stmt, indent)
            lines = [*arg_setup, *lines]
            if name == "$display":
                lines.append(f"{pad}_out_newline(c)")
            return lines

        # Unknown system tasks ΓÇö skip silently
        return [f"{pad}pass  # {stmt.task_name} skipped"]

    def _emit_display_output(self, stmt: SystemTaskCall, indent: int) -> list[str]:
        """The output calls of a `$display`/`$write` (without the newline)."""
        pad = "    " * indent
        if not stmt.arguments:
            return []
        first = stmt.arguments[0]
        if isinstance(first, StringLiteral):
            return self._emit_format_string(first.value, stmt.arguments[1:], indent)
        lines: list[str] = []
        for i, arg in enumerate(stmt.arguments):
            if i > 0:
                lines.append(f"{pad}_out_char(c, 32)  # space")
            if isinstance(arg, StringLiteral) or (
                isinstance(arg, TernaryOp)
                and (isinstance(arg.true_expr, StringLiteral) or isinstance(arg.false_expr, StringLiteral))
            ):
                lines.extend(self._emit_string_output(arg, indent))
            else:
                # (Not reached for a lowered call: see sim/display_format.py.)
                lines.extend(self._emit_format_arg(arg, "d", 0, False, False, indent))
        return lines

    @staticmethod
    def _emit_finish_lines(pad: str, name: str, context: str) -> list[str]:
        """``$finish``/``$stop``/``$fatal``: flag the end of the simulation and
        stop the calling process here (the rest of the time step still runs,
        see ``delta_loop``). Statements after it in the process used to run."""
        lines = [f"{pad}c.finished = 1  # {name}"]
        if context == "process":
            lines.append(f"{pad}return")
        return lines

    def _emit_format_string(self, fmt: str, args: list, indent: int) -> list[str]:
        """Parse a Verilog format string and emit _out_* calls."""
        pad = "    " * indent
        lines: list[str] = []
        arg_idx = 0
        i = 0

        while i < len(fmt):
            ch = fmt[i]
            if ch == "%" and i + 1 < len(fmt):
                i += 1
                signed = fmt[i] == SIGNED_FLAG  # see sim/display_format.py
                if signed:
                    i += 1
                real = {REAL_FLAG: 2, REAL_ALT_FLAG: 3}.get(fmt[i], 0) if i < len(fmt) else 0
                if real:
                    i += 1
                left = i < len(fmt) and fmt[i] == "-"  # (`%-...`: pad on the right)
                if left:
                    i += 1
                # Parse optional '0' (zero-pad flag) and width
                zero_pad = False
                if i < len(fmt) and fmt[i] == "0":
                    zero_pad = True
                    i += 1
                width = 0
                while i < len(fmt) and fmt[i].isdigit():
                    width = width * 10 + int(fmt[i])
                    i += 1
                if left:
                    zero_pad = zero_pad and not width  # (`%-05d` pads with spaces)
                    lines.append(f"{pad}c.lj_start = c.out_count")
                    lj_at = len(lines)
                precision = -1  # %<w>.<p>f
                if i < len(fmt) and fmt[i] == ".":
                    i += 1
                    precision = 0
                    while i < len(fmt) and fmt[i].isdigit():
                        precision = precision * 10 + int(fmt[i])
                        i += 1
                if i >= len(fmt):
                    break
                spec = fmt[i].lower()
                i += 1
                if spec == "%":
                    lines.append(f"{pad}_out_char(c, 37)  # '%'")
                elif spec == "c" and arg_idx < len(args):
                    w = self._expr_width(args[arg_idx])
                    expr_code = self._emit_expr(args[arg_idx], w)
                    lines.append(f"{pad}_out_char(c, <char>({expr_code} & 0xff))")
                    arg_idx += 1
                elif spec in "dhxob" and arg_idx < len(args):
                    lines.extend(self._emit_format_arg(args[arg_idx], spec, width, zero_pad, signed, indent))
                    arg_idx += 1
                elif spec in "efg" and arg_idx < len(args):
                    # (`_out_real`'s sgn: 2/3 for a lowered real's bits)
                    sgn = real or signed
                    lines.extend(self._emit_format_arg(args[arg_idx], spec, width, zero_pad, sgn, indent, precision))
                    arg_idx += 1
                elif spec == "s" and arg_idx < len(args):
                    lines.extend(
                        self._emit_string_output(args[arg_idx], indent, width, bool(width or zero_pad), string=signed)
                    )
                    arg_idx += 1
                elif spec == "t":
                    # %t: the next argument (normally $time) as a time, 20
                    # columns unless a width is given (see the reference
                    # executor's _format_display).
                    if arg_idx < len(args):
                        w = self._expr_width(args[arg_idx])
                        time_code = self._emit_expr(args[arg_idx], w)
                        arg_idx += 1
                    else:
                        time_code = "c.sim_time"
                    t_width = width if (width or zero_pad) else 20
                    if t_width:
                        lines.append(f"{pad}_out_int_dec_w(c, {time_code}, {t_width}, 0)")
                    else:
                        lines.append(f"{pad}_out_int_dec(c, {time_code})")
                else:
                    # Unknown spec ΓÇö output the '%' and the spec char
                    lines.append(f"{pad}_out_char(c, 37)  # '%'")
                    lines.append(f"{pad}_out_char(c, {ord(fmt[i - 1])})")
                if left and len(lines) > lj_at:
                    lines.append(f"{pad}_out_left_justify(c, c.lj_start)")
            else:
                lines.append(f"{pad}_out_char(c, {ord(ch)})  # {ch!r}")
                i += 1

        return lines

    def _emit_format_arg(  # noqa: PLR0913
        self,
        arg: Expression,
        spec: str,
        width: int,
        zero_pad: bool,
        signed: bool,
        indent: int,  # noqa: FBT001
        precision: int = -1,
    ) -> list[str]:
        """``%d``/``%h``/``%x``/``%o``/``%b`` of one argument via ``_out_fmt``
        (value and x mask; a wide argument through scratch), or ``%e``/``%f``/
        ``%g`` via ``_out_real``. Before this the mask was ignored and a wide
        argument printed its low 64 bits."""
        pad = "    " * indent
        w = max(self._expr_width(arg), 1)
        if spec in "efg":
            fn = "_out_real"
            tail = f"{w}, {ord(spec)}, {width}, {precision}, {1 if zero_pad else 0}, {int(signed)})"
        elif spec == "s":
            fn = "_out_str"
            tail = f"{w}, {width}, {int(signed)})"  # (`signed`: sized, from _emit_string_output)
        else:
            fn = "_out_fmt"
            tail = f"{w}, {ord(spec if spec != 'x' else 'h')}, {width}, {1 if zero_pad else 0}, {1 if signed else 0})"
        arg, clean = self._z_read_expr(arg)
        internal_w = self._expr_max_internal_width(arg)
        if w <= _WORD_BITS and internal_w <= _WORD_BITS:
            val = self._emit_expr(arg, w)
            mask = self._emit_mask_expr(arg, w)
            if clean:
                val = f"({val}) & ~({mask})"
            return [f"{pad}{fn}1(c, <unsigned long long>({val}), <unsigned long long>({mask}), {tail}"]
        # (Also a narrow result computed through a wide intermediate, e.g.
        # `^(c ? 1'b1 : 128'h3)`: the narrow emitter computed it in one word.)
        n_words = max((max(w, internal_w) + _WORD_BITS - 1) // _WORD_BITS, self._module_max_wide_words())
        self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, n_words)
        self._reset_scratch()
        slot = self._alloc_scratch()
        # Fresh `_et_pending` scope: see `_emit_wide_lhs_write_new`.
        with self._fresh_expression_scope() as et_pending:
            scratch_lines = self._emit_wide_expr_to_scratch(arg, slot, n_words, w, indent)
        self._reset_scratch()
        if scratch_lines is None and w <= _WORD_BITS:
            val = self._emit_expr(arg, w)
            mask = self._emit_mask_expr(arg, w)
            if clean:
                val = f"({val}) & ~({mask})"
            return [f"{pad}{fn}1(c, <unsigned long long>({val}), <unsigned long long>({mask}), {tail}"]
        if clean:
            scratch_lines = [*scratch_lines, *(f"{pad}_sc{slot}_v[{i}] &= ~_sc{slot}_m[{i}]" for i in range(n_words))]
        if scratch_lines is None:
            raise NotImplementedError(
                f"Compiled engine: a {w}-bit $display argument has an expression shape not yet supported "
                f"wider than {_WORD_BITS} bits. Use engine='vm' or engine='reference' for this design."
            )
        self._needs_wide_helpers = True
        return [
            *(f"{pad}{t}" for t in et_pending),
            *scratch_lines,
            f"{pad}{fn}(c, <const unsigned long long *>_sc{slot}_v, <const unsigned long long *>_sc{slot}_m, {tail}",
        ]

    def _emit_string_output(  # noqa: PLR0913
        self,
        arg: Expression,
        indent: int,
        width: int = 0,
        sized: bool = False,  # noqa: FBT001, FBT002
        *,
        string: bool = False,
    ) -> list[str]:
        """Emit code to output an expression as a string (%s, *width*:
        its field width; *string*: a string expression, the STRING_FLAG;
        see sim/display_format.py's format_string).

        Handles StringLiteral directly (char-by-char) and TernaryOp
        with StringLiteral branches via if/else; any other expression
        through ``_out_str`` (it used to print as a decimal integer).
        """
        pad = "    " * indent
        lines: list[str] = []

        if isinstance(arg, StringLiteral):
            from veriforge.sim.display_format import format_string  # noqa: PLC0415
            from veriforge.sim.value import Value  # noqa: PLC0415

            raw = arg.value.encode("latin-1", "replace")
            text = format_string(
                Value(int.from_bytes(raw, "big"), width=max(8 * len(raw), 8)), width, sized, string=string
            )
            if not raw:
                text = " ".rjust(width) if sized else ""
            for ch in text:
                lines.append(f"{pad}_out_char(c, {ord(ch)})")
            return lines

        if isinstance(arg, TernaryOp) and (
            isinstance(arg.true_expr, StringLiteral) or isinstance(arg.false_expr, StringLiteral)
        ):
            cond_w = self._expr_width(arg.condition)
            cond_code = self._emit_expr(arg.condition, cond_w)
            lines.append(f"{pad}if {cond_code}:")
            true_lines = self._emit_string_output(arg.true_expr, indent + 1, width, sized, string=string)
            lines.extend(true_lines or [f"{'    ' * (indent + 1)}pass"])
            lines.append(f"{pad}else:")
            false_lines = self._emit_string_output(arg.false_expr, indent + 1, width, sized, string=string)
            lines.extend(false_lines or [f"{'    ' * (indent + 1)}pass"])
            return lines

        return self._emit_format_arg(arg, "s", width, False, int(sized) | (2 if string else 0), indent)

    # ΓöÇΓöÇ Sensitivity collection from statements ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    def _collect_stmt_signals(self, stmt: Statement, sigs: set[int]) -> None:  # noqa: PLR0911
        """Collect all signal IDs read in a statement's expressions."""
        if stmt is None:
            return

        stype = type(stmt)

        if stype is BlockingAssign or stype is NonblockingAssign:
            self._collect_lhs_read_signals(stmt.lhs, sigs)
            self._walk_signals(stmt.rhs, sigs)
            return

        if stype is IfStatement:
            self._walk_signals(stmt.condition, sigs)
            self._collect_stmt_signals(stmt.then_body, sigs)
            self._collect_stmt_signals(stmt.else_body, sigs)
            return

        if stype is CaseStatement:
            self._walk_signals(stmt.expression, sigs)
            for item in stmt.items:
                for val in item.values:
                    self._walk_signals(val, sigs)
                self._collect_stmt_signals(item.body, sigs)
            return

        if stype is SeqBlock:
            for s in stmt.statements:
                self._collect_stmt_signals(s, sigs)
            return

        if stype is ForLoop:
            self._collect_stmt_signals(stmt.init, sigs)
            self._walk_signals(stmt.condition, sigs)
            self._collect_stmt_signals(stmt.update, sigs)
            self._collect_stmt_signals(stmt.body, sigs)
            return

        # `WhileLoop`/`RepeatLoop`/`ForeverLoop` were previously entirely
        # unhandled here (silently falling through the end of this
        # function with nothing collected), so a signal read ONLY inside a
        # loop's own condition/count/body -- never elsewhere in the same
        # combinational block -- never made it into the process's
        # sensitivity set. `_gen_sections.py`'s caller only gates a
        # process behind an "if trigger[...]" check when `sensitivity` is
        # non-empty; with an empty set the process instead runs
        # UNCONDITIONALLY every delta iteration (masking this exact gap
        # whenever nothing else in the block reads a real signal). But
        # once ANY other statement in the same block reads a signal (e.g.
        # a plain assignment before the loop), the process becomes GATED
        # on just that signal's own dirty flag -- completely missing
        # re-triggers from a signal the loop's OWN condition depends on.
        # Confirmed against Icarus (cross-engine, vm/vm-fast/reference vs
        # compiled) for `y = {3{a7}}; while ((i < N) && (a0)) begin ... i =
        # i + 1; end` inside `always @(*)`: after settling once with
        # a0 == 0 (loop correctly skipped) and then driving a0 == 1, the
        # process's own sensitivity set only contained `a7` (from the
        # preceding plain assignment), so it never re-ran and `y` stayed
        # stuck at its stale a0==0 value instead of correctly running the
        # loop body.
        if stype is WhileLoop:
            self._walk_signals(stmt.condition, sigs)
            self._collect_stmt_signals(stmt.body, sigs)
            return

        if stype is RepeatLoop:
            self._walk_signals(stmt.count, sigs)
            self._collect_stmt_signals(stmt.body, sigs)
            return

        if stype is ForeverLoop:
            self._collect_stmt_signals(stmt.body, sigs)
            return

        if stype is SystemTaskCall:
            for arg in stmt.arguments:
                self._walk_signals(arg, sigs)
            return

        if stype is TaskEnable:
            # (Its arguments -- `always @* tk(a, r, q);` had no sensitivity.)
            for arg in stmt.arguments:
                self._walk_signals(arg, sigs)
            return

    def _collect_lhs_read_signals(self, lhs: Expression, sigs: set[int]) -> None:
        """Collect signal IDs read while evaluating an LHS selector expression."""
        etype = type(lhs)

        if etype is Identifier:
            name = lhs.name
            if lhs.hierarchy:
                name = ".".join(lhs.hierarchy) + "." + name
            self._collect_struct_storage_index_sensitivity(name, sigs)
            return

        if etype is BitSelect:
            self._collect_lhs_read_signals(lhs.target, sigs)
            self._walk_signals(lhs.index, sigs)
            return

        if etype is RangeSelect:
            self._collect_lhs_read_signals(lhs.target, sigs)
            self._walk_signals(lhs.msb, sigs)
            self._walk_signals(lhs.lsb, sigs)
            return

        if etype is PartSelect:
            self._collect_lhs_read_signals(lhs.target, sigs)
            self._walk_signals(lhs.base, sigs)
            self._walk_signals(lhs.width, sigs)
            return

        if etype is Concatenation:
            for part in lhs.parts:
                self._collect_lhs_read_signals(part, sigs)

    def _collect_stmt_writes_targets(  # noqa: PLR0911, PLR0912
        self, stmt: Statement, sigs: set[int], blocking_only: bool = False
    ) -> None:
        """Remove written LHS targets from inferred combinational sensitivity.

        ``blocking_only``: leave nonblocking targets in. A block's own
        blocking write lands while it runs, so it must not wake it; an NBA
        lands after the block suspended and does (`always @* begin y1 <= a;
        y2 <= y1; end`, ivtest pr1792108). The old compiled delta loop fired
        a block a second time per change, which hid this."""
        if stmt is None:
            return

        stype = type(stmt)

        if stype is BlockingAssign:
            self._remove_lhs_targets(stmt.lhs, sigs)
            return

        if stype is NonblockingAssign:
            if not blocking_only:
                self._remove_lhs_targets(stmt.lhs, sigs)
            return

        if stype is TaskEnable:
            # (An output/inout argument is written -- see _collect_stmt_signals.
            # An input one only read: every lvalue-shaped argument used to be
            # taken for written, so `always_comb tk(d, y);` lost `d` and, with
            # nothing left, ran only at time 0.)
            from veriforge.model.ports import PortDirection  # noqa: PLC0415

            task = self._task_map.get(stmt.task_name)
            ports = task.ports if task is not None else []
            for i, arg in enumerate(stmt.arguments):
                if i < len(ports) and ports[i].direction == PortDirection.INPUT:
                    continue
                if isinstance(arg, (Identifier, BitSelect, RangeSelect, Concatenation)):
                    self._remove_lhs_targets(arg, sigs)
            return

        if stype is IfStatement:
            self._collect_stmt_writes_targets(stmt.then_body, sigs, blocking_only)
            self._collect_stmt_writes_targets(stmt.else_body, sigs, blocking_only)
            return

        if stype is CaseStatement:
            for item in stmt.items:
                self._collect_stmt_writes_targets(item.body, sigs, blocking_only)
            return

        if stype is SeqBlock:
            for s in stmt.statements:
                self._collect_stmt_writes_targets(s, sigs, blocking_only)
            return

        if stype is ForLoop:
            self._collect_stmt_writes_targets(stmt.init, sigs, blocking_only)
            self._collect_stmt_writes_targets(stmt.update, sigs, blocking_only)
            self._collect_stmt_writes_targets(stmt.body, sigs, blocking_only)
            return

        if stype is WhileLoop or stype is ForeverLoop or stype is RepeatLoop:
            self._collect_stmt_writes_targets(stmt.body, sigs, blocking_only)
            return

        if stype is DelayControl or stype is EventControl or stype is WaitStatement:
            self._collect_stmt_writes_targets(stmt.body, sigs, blocking_only)
            return

    def _remove_lhs_targets(self, lhs: Expression, sigs: set[int]) -> None:
        """Remove base LHS targets from an inferred sensitivity set."""
        etype = type(lhs)
        if etype is Identifier:
            name = lhs.name
            if lhs.hierarchy:
                name = ".".join(lhs.hierarchy) + "." + name
            sid = self._signal_map.get(name)
            if sid is not None:
                sigs.discard(sid)
            struct_info = self._resolve_struct_storage_access(name)
            if struct_info is not None:
                if struct_info[0] == "signal":
                    sigs.discard(struct_info[1])
                else:
                    sigs.discard(self._mem_marker_sigs[struct_info[1]])
            return
        if etype is BitSelect or etype is RangeSelect or etype is PartSelect:
            self._remove_lhs_targets(lhs.target, sigs)
            return
        if etype is Concatenation:
            for part in lhs.parts:
                self._remove_lhs_targets(part, sigs)
