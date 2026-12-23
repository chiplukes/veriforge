"""AST .pyx code generation for the compiled Cython engine.

Walks the model AST and produces a complete .pyx source string containing
design-specific process functions, delta loop, and the CompiledSim class.

Phase 1: continuous assigns only.
Phase 2: always @(posedge/negedge) and always @(*) blocks,
         if/else, case, blocking/non-blocking assigns, NBA semantics.
Phase 3: LHS complexity (bit-select, range-select, concatenation) and
         memory arrays.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from veriforge._env import get_env

from veriforge.model.base import VerilogNode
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
from veriforge.model.functions import unranged_return_width
from veriforge.model.ports import PortDirection
from veriforge.model.statements import (
    BlockingAssign,
    CaseStatement,
    DelayControl,
    EventControl,
    ForLoop,
    ForeverLoop,
    IfStatement,
    NonblockingAssign,
    ParBlock,
    RepeatLoop,
    SensitivityEdge,
    SeqBlock,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
)
from veriforge.sim.evaluator import evaluate_constant
from veriforge.sim.sv_functions import is_two_state, reference_subprograms
from veriforge.sim.net_drivers import starts_floating
from veriforge.sim.compiled._codegen_utils import delta_engine_mode  # noqa: F401 -- re-exported for compiled_scheduler
from veriforge.sim.compiled._codegen_utils import (
    _WORD_BITS,
    _PROCESS_LOOP_LIMIT,
    _I32_MAX,
    _I32_MIN,
    _safe_const_name,
    _safe_ident,
    _cy_lit,
    _cy_hex,
    _cy_u64_hex,
    _const_int,
)
from veriforge.sim.compiled._expr_emitter import _ExprEmitterMixin
from veriforge.sim.compiled._gen_sections import _GenSectionsMixin
from veriforge.sim.compiled._process_compiler import _ProcessCompilerMixin
from veriforge.sim.compiled._stmt_emitters import _StmtEmittersMixin
from veriforge.sim.compiled._wide_emitter import _WideEmitterMixin
from veriforge.sim.compiled._helpers import finalize_sources, select_helpers
from veriforge.sim.value import Value
from veriforge.semantics import range_width as _range_width
from veriforge.semantics import signed_memory_names
from veriforge.semantics import var_width as _var_width

if TYPE_CHECKING:
    from veriforge.model.design import Module
    from veriforge.model.expressions import Range
    from veriforge.model.statements import Statement
    from veriforge.model.variables import Variable


def _scoped_env(signal_name: str, param_env: dict[str, int]) -> dict[str, int]:
    """Build a param env with unprefixed aliases for a hierarchically-prefixed signal."""
    dot = signal_name.rfind(".")
    if dot < 0:
        return param_env
    prefix = signal_name[: dot + 1]
    local = dict(param_env)
    for key, value in param_env.items():
        if key.startswith(prefix):
            unprefixed = key[len(prefix) :]
            if unprefixed not in local:
                local[unprefixed] = value
    return local


def _dim_depth(dim: Range, param_env=None) -> int:
    """Depth of one memory dimension."""
    if isinstance(dim.msb, Literal) and isinstance(dim.lsb, Literal):
        return abs(int(dim.msb.value) - int(dim.lsb.value)) + 1
    try:
        from ..elaborate import _eval_const_expr  # noqa: PLC0415

        env = param_env if param_env is not None else {}
        lo = _eval_const_expr(dim.lsb, env)
        hi = _eval_const_expr(dim.msb, env)
        return abs(hi - lo) + 1
    except (ValueError, TypeError):
        pass
    return 1


def _dim_layout(dim: Range, param_env=None) -> tuple[int, int, int]:
    """Return (start, step, depth) for one unpacked memory dimension."""
    start = _const_int(dim.msb, param_env)
    end = _const_int(dim.lsb, param_env)
    depth = _dim_depth(dim, param_env)
    if start is None and end is None:
        start = 0
        step = 1
    elif start is None:
        start = end - (depth - 1) if end is not None else 0
        step = 1
    elif end is None:
        step = 1
    else:
        step = -1 if start > end else 1
    return start, step, depth


def _dim_strides(dimensions: list[Range], param_env=None) -> list[tuple[int, int, int, int]]:
    """Return (start, step, depth, stride) for each unpacked memory dimension."""
    layout = [_dim_layout(dim, param_env) for dim in dimensions]
    strides: list[tuple[int, int, int, int]] = []
    stride = 1
    for start, step, depth in reversed(layout):
        strides.append((start, step, depth, stride))
        stride *= depth
    strides.reverse()
    return strides


def _memory_shape_layout(
    dimensions: list[Range], base_width: int, param_env=None, packed_dim_count: int = 0
) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    """Resolve a dimensioned declaration's true (elem_width, depth, mem_layout).

    A dimensioned net/var/port's `dimensions` list can hold BOTH extra
    PACKED dims (from the element's own multi-dim packed declaration,
    e.g. the outer `[3:0]` in `logic [3:0][7:0] mem [3:0]`) and genuinely
    UNPACKED array dimension(s) (the trailing `[3:0]` there) --
    `dimensions` alone can't distinguish the two (both are just `Range`
    entries). Treating every entry as its own genuinely-addressable
    unpacked level (needed for a real multi-dimensional array,
    `mem[i][j]`, which `_dim_strides` supports via one stride-tuple per
    dimension) is correct for that case but wrong for a "memory whose
    ELEMENT is itself a 2-D packed array" (the leading packed-extra dims
    aren't separately addressable at all, they only widen each element --
    confirmed wrong, silently dropping the true depth dim, for
    `logic [3:0][7:0] mem [3:0]`) -- and the OPPOSITE fix (always
    treating only the last dim as addressable) is just as wrong the other
    way for a genuine multi-dim array (confirmed wrong: `reg [7:0] mem
    [2][3]`'s total depth silently divided between depth and element
    width instead of multiplying together). `packed_dim_count`
    (`Net`/`Variable`/`Port`'s own field, set correctly by declaration
    parsing) resolves the ambiguity directly instead of guessing: every
    dimension from `packed_dim_count` onward is a genuine address level,
    kept as ITS OWN `_dim_strides` entry (preserving multi-level
    `mem[i][j]` indexing); everything before it multiplies into
    `elem_width`. A no-op for the common single-dimension case either
    way.
    """
    elem_width = base_width
    for extra_dim in dimensions[:packed_dim_count]:
        elem_width *= _dim_depth(extra_dim, param_env)
    mem_layout = _dim_strides(dimensions[packed_dim_count:], param_env)
    depth = 1
    for _start, _step, dim_depth, _stride in mem_layout:
        depth *= dim_depth
    return elem_width, depth, mem_layout


# Memory file tasks: the reference executor runs them and generated code
# never evaluates their arguments (see `_emit_system_task`).
_MEMORY_FILE_TASKS = frozenset({"$readmemh", "$readmemb", "$writememh", "$writememb"})
# Tasks that write a value read from outside (a file, a string, the command
# line) into an argument: it may be z.
_Z_SOURCE_TASKS = frozenset(
    {"$readmemh", "$readmemb", "$fscanf", "$sscanf", "$fread", "$value$plusargs", "$fgets", "$sreadmemh", "$sreadmemb"}
)


def _task_value_arguments(stmt: TaskEnable | SystemTaskCall) -> list[tuple[int, Expression]]:
    """A task call's ``(index, argument)`` pairs that generated code evaluates.

    None of ``$readmemh(file, mem)``'s: measured as a value, the memory
    counted as one ``depth * width``-bit vector (32768 bits for a 4096x8
    RAM), which sized every wide scratch array in the module to match.
    """
    if type(stmt) is SystemTaskCall and stmt.task_name.lower() in _MEMORY_FILE_TASKS:
        return []
    return list(enumerate(stmt.arguments))


class CythonCodegen(
    _GenSectionsMixin, _StmtEmittersMixin, _WideEmitterMixin, _ExprEmitterMixin, _ProcessCompilerMixin
):  # cm:b1c5e8
    """Generate a complete .pyx source from a module AST."""

    __slots__ = (
        "_body_tainted_sids",
        "_boot_only_conts",
        "_call_guards",
        "_combo_ext",
        "_combo_processes",
        "_combo_start",
        "_const_conts",
        "_delta_limit",
        "_dynamic_max_wide_words",
        "_emitting_function",
        "_et_count",
        "_et_node_masks",
        "_et_node_vals",
        "_et_pending",
        "_func_reach",
        "_function_map",
        "_guard_conds",
        "_guard_reductions",
        "_guard_snapping",
        "_impure_cont_words",
        "_initial_lines",
        "_local_vars",
        "_mem_floating",
        "_mem_info",
        "_mem_layouts",
        "_mem_map",
        "_mem_marker_sigs",
        "_mem_two_state",
        "_memory_bases",
        "_module",
        "_n_mems",
        "_n_sigs",
        "_needs_wide_helpers",
        "_param_env",
        "_param_init",
        "_processes",
        "_pure_conts",
        "_py_mask_cache",
        "_py_pending",
        "_py_val_cache",
        "_reference_functions",
        "_scratch_peak",
        "_scratch_slot_count",
        "_seq_processes",
        "_shared_initializers",
        "_signal_bases",
        "_signal_map",
        "_signal_names",
        "_signal_signed",
        "_signal_widths",
        "_signed_memories",
        "_snapshot_reads",
        "_stream_keepalive",
        "_strict_scopes",
        "_struct_signal_types",
        "_struct_type_map",
        "_task_map",
        "_temp_var_counter",
        "_timing_diagnostics",
        "_var_init",
        "_z_mems",
        "_z_params",
        "_z_sids",
    )

    def __init__(self) -> None:
        self._body_tainted_sids: set[int] | None = None
        self._z_sids: set[int] = set()  # signals that may hold z (`_scan_z_signals`)
        self._z_mems: set[int] = set()
        self._signal_map: dict[str, int] = {}
        self._signal_names: list[str] = []
        self._signal_widths: list[int] = []
        self._signal_signed: list[bool] = []
        self._n_sigs: int = 0
        self._processes: list[tuple[set[int], list[str]]] = []
        # Per guarded continuous-assign process: the words of its operand
        # record in the context (see _guard_impure_cont).
        self._impure_cont_words: list[int] = []
        # Indices into _processes whose rerun on unchanged inputs is a no-op
        # (see _cont_assign_is_rerun_pure).
        self._pure_conts: set[int] = set()
        # Indices into _processes that are idempotent constant drivers (empty
        # sensitivity, e.g. `assign x = 1'b0;`).
        self._const_conts: set[int] = set()
        # Indices into _processes of assigns that read no signal and call only
        # system functions (`assign #1 t = $realtime;`): they run at boot only.
        self._boot_only_conts: set[int] = set()
        self._combo_processes: list[tuple[set[int], object]] = []
        self._combo_start: list[bool] = []  # parallel: runs once at time 0
        # Per combinational process: the sids it reads and writes that another
        # process writes too (see `_compile_always_blocks`).
        self._combo_ext: list[frozenset[int]] = []
        self._stream_keepalive: list[object] = []  # (see _hoist_stream_reverse)
        self._seq_processes: list[tuple[dict[int, str], set[int], object]] = []
        self._shared_initializers: list[tuple[str, str, int]] = []
        self._module: Module | None = None
        self._initial_lines: list[str] = []
        self._mem_map: dict[str, int] = {}
        self._mem_info: list[tuple[int, int]] = []
        self._mem_layouts: list[list[tuple[int, int, int, int]]] = []
        self._mem_marker_sigs: list[int] = []
        self._n_mems: int = 0
        self._function_map: dict[str, object] = {}
        self._reference_functions: set[str] = set()
        # function -> every function its calls can reach (itself, when recursive)
        self._func_reach: dict[str, set[str]] = {}
        self._emitting_function: str | None = None  # (the function whose body is being emitted)
        self._task_map: dict[str, object] = {}
        self._param_init: dict[int, int] = {}
        self._param_env: dict[str, int] = {}
        self._mem_two_state: set[int] = set()
        self._mem_floating: set[int] = set()  # net arrays: start at z
        self._z_params: set[str] = set()  # parameters with z bits (`_scan_z_signals` seeds)
        self._var_init: dict[int, tuple[int, int]] = {}
        self._struct_signal_types: dict[str, object] = {}
        self._struct_type_map: dict[str, object] = {}
        self._memory_bases: dict[str, int] = {}
        self._signal_bases: dict[str, int] = {}
        self._local_vars: dict[str, str] = {}
        self._temp_var_counter: int = 0
        self._scratch_slot_count: int = 0
        self._scratch_peak: int = 0
        self._timing_diagnostics: list[str] = []
        self._delta_limit: int = 10_000
        self._et_pending: list[str] | None = None
        self._et_count: int = 0
        # Node-identity caches of the open temporaries scope (see `_emit_expr`).
        self._et_node_masks: dict[object, object] = {}
        self._et_node_vals: dict[object, object] = {}
        self._py_val_cache: dict[object, object] = {}
        self._py_mask_cache: dict[object, object] = {}
        # Python temporaries of the Python-integer expression being emitted
        # (see `_emit_py_expr`); None when none is.
        self._py_pending: list[str] | None = None
        # Composite expressions emitted outside a temporaries scope are an
        # error (see `_emit_unscoped`); the test suite sets this.
        self._strict_scopes: bool = get_env("CODEGEN_STRICT", "") == "1"
        self._needs_wide_helpers: bool = False
        self._dynamic_max_wide_words: int = 0
        # id(user function call) -> the conditions under which it's evaluated
        # (see `_scan_call_guards`).
        self._call_guards: dict[int, list[tuple[Expression, bool]]] = {}
        self._guard_reductions: dict[int, UnaryOp] = {}
        # ids of the guard conditions (see `_cond_snapshot`), and the ones
        # being snapshotted right now (no recursion into themselves).
        self._guard_conds: set[int] = set()
        self._guard_snapping: set[int] = set()

    # ── Wide scratch allocator ────────────────────────────────────────────
    # Used by _emit_wide_expr_to_scratch (Phase 1) to manage temporary
    # wide-value slots within a single process function.  Each slot is a pair
    # of stack arrays (_sc{n}_v[N_WIDE_WORDS] and _sc{n}_m[N_WIDE_WORDS]).
    # The allocator is reset at the start of each top-level statement emit.

    def _alloc_scratch(self) -> int:
        """Claim the next scratch slot and return its index."""
        slot = self._scratch_slot_count
        self._scratch_slot_count += 1
        if self._scratch_slot_count > self._scratch_peak:
            self._scratch_peak = self._scratch_slot_count
        return slot

    def _free_scratch(self, *slots: int) -> None:
        """Release scratch slots (LIFO — caller must release in reverse order)."""
        self._scratch_slot_count -= len(slots)
        if self._scratch_slot_count < 0:
            self._scratch_slot_count = 0

    def _reset_scratch(self) -> None:
        """Reset allocator between top-level statements."""
        self._scratch_slot_count = 0

    # ── Struct resolution ─────────────────────────────────────────────────

    def _resolve_struct_access(self, name: str) -> tuple[int, int, int] | None:
        """Resolve nested struct access to (base_sid, offset, width)."""
        from ..elaborate import resolve_struct_access  # noqa: PLC0415

        info = resolve_struct_access(name, self._struct_signal_types, self._signal_map)
        if info is None:
            return None
        base_name, offset, width = info
        base_sid = self._signal_map.get(base_name)
        if base_sid is None:
            return None
        return base_sid, offset, width

    def _resolve_struct_storage_access(self, name: str) -> tuple[str, int, int | str | None, int, int] | None:
        """Resolve nested struct access to either a signal base or a memory element."""
        from ..elaborate import resolve_struct_storage_access  # noqa: PLC0415

        info = resolve_struct_storage_access(name, self._struct_signal_types, self._signal_map, set(self._mem_map))
        if info is None:
            return None
        storage_name, storage_index, offset, width = info
        if storage_index is None:
            sid = self._signal_map.get(storage_name)
            if sid is None:
                return None
            return "signal", sid, None, offset, width
        mid = self._mem_map.get(storage_name)
        if mid is None:
            return None
        return "memory", mid, storage_index, offset, width

    def _resolve_struct_storage_mem_range(self, name: str) -> tuple[BitSelect, Literal, Literal] | None:
        """Resolve a struct field stored inside a memory element to a memory range-select target."""
        struct_storage_info = self._resolve_struct_storage_access(name)
        if struct_storage_info is None or struct_storage_info[0] != "memory":
            return None
        index_spec = struct_storage_info[2]
        if isinstance(index_spec, int):
            index_expr = Literal(index_spec)
        elif isinstance(index_spec, str):
            index_expr = Identifier(index_spec)
        else:
            return None
        mem_name = next(
            mem_signal_name for mem_signal_name, mem_id in self._mem_map.items() if mem_id == struct_storage_info[1]
        )
        mem_lhs = BitSelect(Identifier(mem_name), index_expr)
        msb = Literal(struct_storage_info[3] + struct_storage_info[4] - 1)
        lsb = Literal(struct_storage_info[3])
        return mem_lhs, msb, lsb

    def _emit_struct_storage_index_expr(self, index_spec: int | str | None) -> str | None:
        """Emit a Cython expression for a struct-storage memory index."""
        if index_spec is None:
            return None
        if isinstance(index_spec, int):
            return str(index_spec)
        sid = self._signal_map.get(index_spec)
        if sid is not None:
            return f"(c.val[{sid}] & wmask({self._signal_widths[sid]}))"
        local_var = self._local_vars.get(index_spec)
        if local_var is not None:
            return local_var
        return None

    def _collect_struct_storage_index_sensitivity(self, name: str, sigs: set[int]) -> None:
        """Add dynamic memory-index dependencies for flattened struct-storage accesses."""
        struct_info = self._resolve_struct_storage_access(name)
        if struct_info is None or struct_info[0] != "memory":
            return
        index_spec = struct_info[2]
        if isinstance(index_spec, str):
            sid = self._signal_map.get(index_spec)
            if sid is not None:
                sigs.add(sid)

    @staticmethod
    def _offset_expr(expr: Expression, offset: int) -> Expression:
        """Return expr + offset, folding literal offsets when possible."""
        if offset == 0:
            return expr
        if isinstance(expr, Literal):
            width = expr.width if expr.width else 32
            return Literal(int(expr.value) + offset, width=width)
        return BinaryOp("+", Literal(offset, width=32), expr)

    def _resolve_struct_storage_mem_select_range(
        self, target: Identifier, msb_expr: Expression, lsb_expr: Expression
    ) -> tuple[BitSelect, Expression, Expression] | None:
        """Resolve a struct-backed memory field select into an absolute memory element range."""
        struct_storage_range = self._resolve_struct_storage_mem_range(self._identifier_name(target))
        if struct_storage_range is None:
            return None
        mem_lhs, _field_msb, field_lsb = struct_storage_range
        if not isinstance(field_lsb, Literal):
            return None
        offset = int(field_lsb.value)
        return mem_lhs, self._offset_expr(msb_expr, offset), self._offset_expr(lsb_expr, offset)

    def _resolve_struct_signal_select_range(
        self, target: Identifier, msb_expr: Expression, lsb_expr: Expression
    ) -> tuple[int, Expression, Expression] | None:
        """Resolve a packed-struct signal field select into parent-signal bit bounds."""
        struct_info = self._resolve_struct_access(self._identifier_name(target))
        if struct_info is None:
            return None
        base_sid, offset, _field_width = struct_info
        return base_sid, self._offset_expr(msb_expr, offset), self._offset_expr(lsb_expr, offset)

    def _append_struct_signal_concat_part_op(
        self,
        part_ops: list[tuple[str, str, int, str | None, str | None]],
        target: Identifier,
        msb_expr: Expression,
        lsb_expr: Expression,
        extract: str,
        mask_extract: str,
    ) -> bool:
        """Append a concat-part write that targets a packed-struct signal field."""
        struct_signal_range = self._resolve_struct_signal_select_range(target, msb_expr, lsb_expr)
        if struct_signal_range is None:
            return False
        sid, abs_msb_expr, abs_lsb_expr = struct_signal_range
        sig_base = self._signal_bases.get(self._signal_names[sid], 0)
        if isinstance(abs_msb_expr, Literal):
            msb_str = str(int(abs_msb_expr.value) - sig_base)
        else:
            msb_str = self._emit_expr(abs_msb_expr, 32)
            if sig_base != 0:
                msb_str = f"(({msb_str}) - {sig_base})"
        if isinstance(abs_lsb_expr, Literal):
            lsb_str = str(int(abs_lsb_expr.value) - sig_base)
        else:
            lsb_str = self._emit_expr(abs_lsb_expr, 32)
            if sig_base != 0:
                lsb_str = f"(({lsb_str}) - {sig_base})"
        part_ops.append((extract, mask_extract, sid, msb_str, lsb_str))
        return True

    @staticmethod
    def _emit_concat_signal_rhs_source_lines(
        sid: int, lsb_expr: str, rhs_source: tuple[int, str], width_expr: str, indent: int, *, is_nba: bool
    ) -> list[str]:
        """Emit concat-part lines that copy a wide RHS signal slice into a signal slice."""
        pad = "    " * indent
        rhs_sid, rhs_lsb = rhs_source
        helper = "_whole_stage_insert_signal_slice" if is_nba else "_whole_assign_insert_signal_slice"
        return [f"{pad}{helper}(c, {sid}, <int>({lsb_expr}), {rhs_sid}, <int>({rhs_lsb}), {width_expr})"]

    def _emit_signal_mem_rhs_source_lines(
        self, sid: int, lsb_expr: str, rhs_source: tuple[int, str, str], width_expr: str, indent: int, *, is_nba: bool
    ) -> list[str]:
        """Emit lines that copy a wide RHS memory slice into a signal slice."""
        rhs_mid, rhs_idx, rhs_lsb = rhs_source
        temp_index = self._next_temp_index()
        idx_var = f"_memsrc_idx_{temp_index}"
        dst_lsb_var = f"_memdst_lsb_{temp_index}"
        src_lsb_var = f"_memsrc_lsb_{temp_index}"
        width_var = f"_memsrc_width_{temp_index}"
        bit_var = f"_memsrc_bit_{temp_index}"
        chunk_var = f"_memsrc_chunk_{temp_index}"
        word_val_var = f"_memsrc_word_v_{temp_index}"
        word_mask_var = f"_memsrc_word_m_{temp_index}"
        helper = "_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word"
        pad = "    " * indent
        return [
            f"{pad}cdef int {idx_var} = ({rhs_idx})",
            f"{pad}cdef int {dst_lsb_var} = <int>({lsb_expr})",
            f"{pad}cdef int {src_lsb_var} = <int>({rhs_lsb})",
            f"{pad}cdef int {width_var} = <int>({width_expr})",
            f"{pad}cdef int {bit_var} = 0",
            f"{pad}cdef int {chunk_var}",
            f"{pad}cdef unsigned long long {word_val_var}",
            f"{pad}cdef unsigned long long {word_mask_var}",
            f"{pad}while {bit_var} < {width_var}:",
            f"{pad}    {chunk_var} = {width_var} - {bit_var}",
            f"{pad}    if {chunk_var} > 64:",
            f"{pad}        {chunk_var} = 64",
            f"{pad}    {word_val_var} = _wmem{rhs_mid}_extract_val(c, {idx_var}, {src_lsb_var} + {bit_var}) & _word_mask64({chunk_var})",
            f"{pad}    {word_mask_var} = _wmem{rhs_mid}_extract_mask(c, {idx_var}, {src_lsb_var} + {bit_var}) & _word_mask64({chunk_var})",
            f"{pad}    {helper}(c, {sid}, {dst_lsb_var} + {bit_var}, {chunk_var}, {word_val_var}, {word_mask_var})",
            f"{pad}    {bit_var} += {chunk_var}",
        ]

    def _emit_concat_signal_part_lines(
        self,
        sid: int,
        lsb_expr: str | None,
        width: int | None,
        width_expr: str,
        extract: str,
        mask_extract: str,
        rhs_source: tuple[int, str] | None,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str] | None:
        """Emit wide-signal concat writes without routing through one-word accumulators."""
        if self._signal_widths[sid] <= _WORD_BITS:
            return None
        if lsb_expr is None:
            if rhs_source is None:
                return None
            return self._emit_concat_signal_rhs_source_lines(sid, "0", rhs_source, width_expr, indent, is_nba=is_nba)

        if rhs_source is not None:
            return self._emit_concat_signal_rhs_source_lines(
                sid, lsb_expr, rhs_source, width_expr, indent, is_nba=is_nba
            )

        if width is not None and width > _WORD_BITS:
            return None

        pad = "    " * indent
        helper = "_whole_stage_insert_word" if is_nba else "_whole_assign_insert_word"
        slice_mask = self._concat_slice_mask_expr(width, width_expr)
        return [
            f"{pad}{helper}(c, {sid}, <int>({lsb_expr}), <int>({width_expr}), "
            f"<unsigned long long>(({extract}) & {slice_mask}), <unsigned long long>(({mask_extract}) & {slice_mask}))"
        ]

    def _select_base(self, target: Expression) -> int:
        """Return the packed-range LSB base for scalar or memory-element selects."""
        if isinstance(target, Identifier):
            return self._signal_bases.get(self._identifier_name(target), 0)
        mem_access = self._resolve_memory_element_expr(target)
        if mem_access is not None:
            _mid, tname, _indices = mem_access
            return self._memory_bases.get(tname, 0)
        return 0

    def _resolve_memory_element_expr(self, expr: Expression) -> tuple[int, str, list[Expression]] | None:
        """Return metadata for a full unpacked-memory element access."""
        indices: list[Expression] = []
        target = expr
        while isinstance(target, BitSelect):
            indices.append(target.index)
            target = target.target
        if not isinstance(target, Identifier):
            return None
        name = self._identifier_name(target)
        mid = self._mem_map.get(name)
        if mid is None:
            return None
        ordered_indices = list(reversed(indices))
        if len(ordered_indices) != len(self._mem_layouts[mid]):
            return None
        return mid, name, ordered_indices

    def _emit_memory_flat_index(self, mid: int, indices: list[Expression], *, write: bool = False) -> str:
        """Emit the flattened storage index for a full unpacked-memory element access.

        An address out of range in any dimension, or with an x/z bit, maps to
        a spare slot past the end (the arrays have two): `depth` for a read --
        kept x, so the read is x -- and `depth + 1` for a write, which nothing
        reads, so the write has no effect (IEEE 1364 5.2.1). There used to be
        no check: `m[5]` of `m[0:3]` indexed past the C array into whatever
        state followed it."""
        terms: list[str] = []
        checks: list[str] = []
        for index_expr, (start, step, depth, stride) in zip(indices, self._mem_layouts[mid], strict=True):
            idx_w = max(1, self._expr_width(index_expr))
            if idx_w <= _WORD_BITS:
                # The full value: truncated to 32 bits, a wide index could
                # wrap back into range.
                raw_index = f"(({self._emit_expr(index_expr, idx_w)}) & wmask({idx_w}))"
                idx_mask = f"(({self._emit_mask_expr(index_expr, idx_w)}) & wmask({idx_w}))"
            else:
                raw_index = self._emit_index_expr(index_expr)
                idx_mask = f"({self._emit_mask_expr(index_expr, _WORD_BITS)})"
            # Normalize Verilog index → zero-based C-array position.
            # For descending [HIGH:LOW] the minimum valid index is LOW = start - (depth-1),
            # so the C position is (i - LOW).  Using (start - i) instead would reverse
            # the mapping (MEM[0] ↔ MEM[depth-1]), which is wrong for Verilog semantics.
            low = start - (depth - 1) if step < 0 else start
            pos = f"(({raw_index}) - {low})" if low != 0 else f"({raw_index})"
            checks.append(f"{idx_mask} == 0 and 0 <= {pos} < {depth}")
            if stride != 1:
                pos = f"(({pos}) * {stride})"
            terms.append(pos)
        flat_index = " + ".join(terms) if terms else "0"
        if not checks:
            return f"({flat_index})"
        spare = self._mem_info[mid][1] + (1 if write else 0)
        return f"(({flat_index}) if ({' and '.join(checks)}) else {spare})"

    def _resolve_memory_element_access(
        self, expr: Expression, *, write: bool = False
    ) -> tuple[int, str, str, list[Expression]] | None:
        """Return (mid, flat_index_expr, name, unpacked_indices) for a full
        memory element access; *write* for an assignment target (see
        `_emit_memory_flat_index`)."""
        access = self._resolve_memory_element_expr(expr)
        if access is None:
            return None
        mid, name, indices = access
        return mid, self._emit_memory_flat_index(mid, indices, write=write), name, indices

    def _memory_layout_matches(self, lhs_mid: int, rhs_mid: int) -> bool:
        """Return whether two memories have the same element layout."""
        return (
            self._mem_info[lhs_mid] == self._mem_info[rhs_mid]
            and self._mem_layouts[lhs_mid] == self._mem_layouts[rhs_mid]
        )

    @staticmethod
    def _identifier_name(expr: Identifier) -> str:
        """Return a fully qualified identifier name."""
        if expr.hierarchy:
            return ".".join(expr.hierarchy) + "." + expr.name
        return expr.name

    @staticmethod
    def _emit_signal_slice_expr(sid: int, lsb_expr: str, width_expr: str | int, *, mask: bool = False) -> str:
        helper = "_sig_extract_word_mask" if mask else "_sig_extract_word_val"
        width_str = str(width_expr)
        return f"<long long>({helper}(c, {sid}, <int>({lsb_expr})) & _word_mask64(<int>({width_str})))"

    def _concat_part_width_info(self, part: Expression) -> tuple[int | None, str]:
        """Return (static_width, width_expr) for a concat LHS part."""
        if isinstance(part, RangeSelect):
            if isinstance(part.msb, Literal) and isinstance(part.lsb, Literal):
                width = int(part.msb.value) - int(part.lsb.value) + 1
                return width, str(width)
            msb_val = _const_int(part.msb, self._param_env)
            lsb_val = _const_int(part.lsb, self._param_env)
            if msb_val is not None and lsb_val is not None:
                width = msb_val - lsb_val + 1
                return width, str(width)
            msb_expr = self._emit_expr(part.msb, 32)
            lsb_expr = self._emit_expr(part.lsb, 32)
            return None, f"(({msb_expr}) - ({lsb_expr}) + 1)"
        width = self._expr_width(part)
        return width, str(width)

    def _concat_part_max_width(self, part: Expression) -> int:
        """Return the maximum compile-time width a concat part can occupy."""
        static_width, _width_expr = self._concat_part_width_info(part)
        if static_width is not None:
            return static_width
        if isinstance(part, RangeSelect):
            return self._expr_width(part.target)
        return self._expr_width(part)

    def _concat_assign_rhs_width(self, lhs: Concatenation, rhs: Expression) -> int:
        """Width to evaluate *rhs* at for the narrow (<= 64-bit) ``{...} = rhs`` paths.

        An assignment's RHS is context-determined by the larger of its own
        width and the target's (IEEE 1800-2017 11.6.1). For a concatenation
        target that is the parts' total width: ``{c, s} = a + b`` (8-bit
        ``a``, ``b``, ``s``) keeps the carry, and a signed RHS sign-extends
        into the high part. Using the RHS's own width dropped both. Only an
        exact width will do (``(a + b) >> 1`` depends on it): with a part of
        non-constant width, or a context above 64 bits (the scratch paths'
        job), this is the RHS's own width.
        """
        rhs_width = self._expr_width(rhs)
        widths = [self._concat_part_width_info(p)[0] for p in lhs.parts]
        if any(w is None for w in widths):
            return rhs_width
        context = max(rhs_width, sum(w for w in widths if w is not None))
        return context if context <= _WORD_BITS else rhs_width

    @staticmethod
    def _concat_width_sum(width_infos: list[tuple[int | None, str]]) -> tuple[int | None, str]:
        if all(width is not None for width, _expr in width_infos):
            total = sum(width for width, _expr in width_infos if width is not None)
            return total, str(total)
        terms: list[str] = []
        const_total = 0
        for width, expr in width_infos:
            if width is not None:
                const_total += width
            else:
                terms.append(f"({expr})")
        if const_total:
            terms.append(str(const_total))
        return None, " + ".join(terms) if terms else "0"

    def _concat_part_wide_rhs_source(
        self, part: Expression, offset_expr: str, wide_signal_rhs_source: tuple[int, str] | None
    ) -> tuple[int, str] | None:
        if wide_signal_rhs_source is None or self._concat_part_max_width(part) <= _WORD_BITS:
            return None

        if self._resolve_memory_element_expr(part) is not None:
            rhs_sid, rhs_base_lsb = wide_signal_rhs_source
            return rhs_sid, offset_expr if rhs_base_lsb == "0" else f"({rhs_base_lsb}) + ({offset_expr})"

        target: Expression | None = None
        if isinstance(part, (RangeSelect, PartSelect, BitSelect)):
            target = part.target
        elif isinstance(part, Identifier):
            target = part

        if target is None:
            return None
        if self._resolve_memory_element_expr(target) is None:
            if not isinstance(target, Identifier):
                return None
            target_name = self._identifier_name(target)
            if (
                self._signal_map.get(target_name) is None
                and self._resolve_struct_access(target_name) is None
                and self._resolve_struct_storage_mem_range(target_name) is None
            ):
                return None

        rhs_sid, rhs_base_lsb = wide_signal_rhs_source
        return rhs_sid, offset_expr if rhs_base_lsb == "0" else f"({rhs_base_lsb}) + ({offset_expr})"

    def _concat_eval_widths(self, parts: list[Expression], total_width: int | None = None) -> list[int]:
        width_infos = [self._concat_part_width_info(part) for part in parts]
        widths = [width for width, _width_expr in width_infos]
        unknown_indices = [index for index, width in enumerate(widths) if width is None]
        if total_width is not None and len(unknown_indices) == 1:
            known_total = sum(width for width in widths if width is not None)
            inferred_width = total_width - known_total
            if inferred_width >= 0:
                widths[unknown_indices[0]] = inferred_width
        return [width if width is not None else self._expr_width(parts[index]) for index, width in enumerate(widths)]

    def _concat_parts_match_width(self, lhs_part: Expression, rhs_part: Expression) -> bool:
        lhs_width, _lhs_width_expr = self._concat_part_width_info(lhs_part)
        rhs_width, _rhs_width_expr = self._concat_part_width_info(rhs_part)
        if lhs_width is not None and rhs_width is not None:
            return lhs_width == rhs_width
        if isinstance(lhs_part, BitSelect) and isinstance(rhs_part, BitSelect):
            return True
        if isinstance(lhs_part, RangeSelect) and isinstance(rhs_part, RangeSelect):
            return repr(lhs_part.msb) == repr(rhs_part.msb) and repr(lhs_part.lsb) == repr(rhs_part.lsb)
        if isinstance(lhs_part, PartSelect) and isinstance(rhs_part, PartSelect):
            return repr(lhs_part.width) == repr(rhs_part.width)
        return False

    def _lhs_storage_signals(self, lhs: Expression) -> set[int]:  # noqa: PLR0911, PLR0912
        if isinstance(lhs, Concatenation):
            sigs: set[int] = set()
            for part in lhs.parts:
                sigs.update(self._lhs_storage_signals(part))
            return sigs

        if isinstance(lhs, Identifier):
            name = self._identifier_name(lhs)
            sid = self._signal_map.get(name)
            if sid is not None:
                return {sid}
            mid = self._mem_map.get(name)
            if mid is not None:
                return {self._mem_marker_sigs[mid]}
            struct_info = self._resolve_struct_access(name)
            if struct_info is not None:
                return {struct_info[0]}
            struct_storage_range = self._resolve_struct_storage_mem_range(name)
            if struct_storage_range is not None:
                access = self._resolve_memory_element_access(struct_storage_range[0])
                if access is not None:
                    return {self._mem_marker_sigs[access[0]]}
            return set()

        target: Expression | None = None
        if isinstance(lhs, BitSelect):
            mem_access = self._resolve_memory_element_access(lhs)
            if mem_access is not None:
                return {self._mem_marker_sigs[mem_access[0]]}
            target = lhs.target
        elif isinstance(lhs, (RangeSelect, PartSelect)):
            mem_access = self._resolve_memory_element_access(lhs.target)
            if mem_access is not None:
                return {self._mem_marker_sigs[mem_access[0]]}
            target = lhs.target

        if isinstance(target, Identifier):
            name = self._identifier_name(target)
            sid = self._signal_map.get(name)
            if sid is not None:
                return {sid}
            struct_info = self._resolve_struct_access(name)
            if struct_info is not None:
                return {struct_info[0]}
            struct_storage_range = self._resolve_struct_storage_mem_range(name)
            if struct_storage_range is not None:
                access = self._resolve_memory_element_access(struct_storage_range[0])
                if access is not None:
                    return {self._mem_marker_sigs[access[0]]}
        return set()

    def _emit_matching_concat_copy(
        self,
        lhs: Concatenation,
        rhs: Expression,
        indent: int,
        *,
        is_nba: bool,
    ) -> list[str] | None:
        if not isinstance(rhs, Concatenation) or len(lhs.parts) != len(rhs.parts):
            return None
        if not all(
            self._concat_parts_match_width(lhs_part, rhs_part)
            for lhs_part, rhs_part in zip(lhs.parts, rhs.parts, strict=True)
        ):
            return None

        rhs_signals: set[int] = set()
        self._walk_signals(rhs, rhs_signals)
        lhs_signals = self._lhs_storage_signals(lhs)
        if not lhs_signals or lhs_signals & rhs_signals:
            return None

        lines: list[str] = []
        for lhs_part, rhs_part in zip(lhs.parts, rhs.parts, strict=True):
            lines.extend(self._emit_lhs_write(lhs_part, rhs_part, indent, is_nba=is_nba))
        return lines

    def _build_whole_mem_concat_lhs(self, lhs: BitSelect, rhs: Concatenation, total_width: int) -> Concatenation | None:
        """Build a concat LHS that partitions a whole wide memory element to match an RHS concat."""
        widths = self._concat_eval_widths(rhs.parts, total_width=total_width)
        if any(width <= 0 for width in widths):
            return None
        if sum(widths) != total_width:
            return None

        parts: list[Expression] = []
        msb = total_width - 1
        for width in widths:
            lsb = msb - width + 1
            if width == 1:
                parts.append(BitSelect(lhs, Literal(lsb, width=32)))
            else:
                parts.append(RangeSelect(lhs, Literal(msb, width=32), Literal(lsb, width=32)))
            msb = lsb - 1
        return Concatenation(parts)

    @staticmethod
    def _concat_slice_mask_expr(width: int | None, width_expr: str) -> str:
        if width is not None:
            return _cy_hex((1 << width) - 1)
        return f"wmask({width_expr})"

    def _emit_concat_rhs_extract(
        self,
        rhs_expr: str,
        offset_expr: str,
        width: int | None,
        width_expr: str,
    ) -> str:
        mask_expr = self._concat_slice_mask_expr(width, width_expr)
        if offset_expr == "0":
            return f"({rhs_expr}) & {mask_expr}"
        return f"(({rhs_expr}) >> ({offset_expr})) & {mask_expr}"

    @staticmethod
    def _emit_mem_slice_expr(
        mid: int, idx_expr: str, offset: int, width: int, *, mask: bool = False, elem_width: int = 64
    ) -> str:
        array_name = "mask" if mask else "val"
        if elem_width > _WORD_BITS:
            helper = f"_wmem{mid}_extract_mask" if mask else f"_wmem{mid}_extract_val"
            wmask = _cy_lit((1 << width) - 1)
            return f"({helper}(c, ({idx_expr}), {offset}) & {wmask})"
        wmask = _cy_lit((1 << width) - 1)
        return f"((c.mem_{mid}_{array_name}[({idx_expr})] >> {offset}) & {wmask})"

    @staticmethod
    def _emit_wide_mem_dynamic_slice_expr(
        mid: int, idx_expr: str, lsb_expr: str, width_expr: int | str, *, mask: bool = False
    ) -> str:
        if isinstance(width_expr, int) and width_expr <= _WORD_BITS:
            helper = f"_wmem{mid}_extract_mask" if mask else f"_wmem{mid}_extract_val"
            wmask = _cy_lit((1 << width_expr) - 1)
            return f"({helper}(c, ({idx_expr}), {lsb_expr}) & {wmask})"
        helper = f"_wmem{mid}_py_extract_mask" if mask else f"_wmem{mid}_py_extract_val"
        return f"{helper}(c, ({idx_expr}), {lsb_expr}, {width_expr})"

    def _slice_covers(self, rhs: Expression, width: int) -> bool:
        """Whether *rhs* is at least *width* bits wide, so copying *width*
        bits from its signal-slice source is the assignment (a narrower one
        must be zero- or sign-extended: `w[80:10] = b` of a 1-bit `b` copied
        71 bits from `b`, past its end -- x and garbage)."""
        return self._expr_width(rhs) >= width

    def _resolve_signal_slice_source(self, expr: Expression) -> tuple[int, str] | None:
        if isinstance(expr, Identifier):
            name = self._identifier_name(expr)
            sid = self._signal_map.get(name)
            if sid is not None:
                return sid, "0"
            struct_info = self._resolve_struct_access(name)
            if struct_info is not None:
                base_sid, offset, field_width = struct_info
                if offset >= _WORD_BITS or offset + field_width > _WORD_BITS:
                    return base_sid, str(offset)
            return None

        if isinstance(expr, RangeSelect):
            source = self._resolve_signal_slice_source(expr.target)
            if source is None:
                return None
            sid, base_lsb = source
            lsb_expr = self._emit_expr(expr.lsb, 32)
            if base_lsb == "0":
                return sid, lsb_expr
            return sid, f"({base_lsb}) + ({lsb_expr})"

        if isinstance(expr, BitSelect):
            source = self._resolve_signal_slice_source(expr.target)
            if source is None:
                return None
            sid, base_lsb = source
            index_expr = self._emit_expr(expr.index, 32)
            if base_lsb == "0":
                return sid, index_expr
            return sid, f"({base_lsb}) + ({index_expr})"

        if isinstance(expr, PartSelect):
            source = self._resolve_signal_slice_source(expr.target)
            if source is None:
                return None
            sid, base_lsb = source
            base_expr = self._emit_select_base(expr.base)
            if expr.direction == "+:":
                lsb_expr = f"({base_expr})"
            else:
                if isinstance(expr.width, Literal):
                    part_width = int(expr.width.value)
                    lsb_expr = f"(({base_expr}) - {part_width - 1})"
                else:
                    width_expr = self._emit_expr(expr.width, 32)
                    lsb_expr = f"(({base_expr}) - ({width_expr}) + 1)"
            if base_lsb == "0":
                return sid, lsb_expr
            return sid, f"({base_lsb}) + ({lsb_expr})"

        if isinstance(expr, Concatenation):
            widths = self._concat_eval_widths(expr.parts)
            base_sid: int | None = None
            base_lsb: int | None = None
            for index, part in enumerate(expr.parts):
                span = self._resolve_static_signal_slice_span(part)
                if span is None:
                    return None
                sid, part_lsb, part_width = span
                if part_width != widths[index]:
                    return None
                offset = sum(widths[index + 1 :])
                part_base = part_lsb - offset
                if part_base < 0:
                    return None
                if base_sid is None:
                    base_sid = sid
                    base_lsb = part_base
                elif sid != base_sid or part_base != base_lsb:
                    return None
            if base_sid is not None and base_lsb is not None:
                return base_sid, str(base_lsb)

        return None

    def _resolve_memory_slice_source(self, expr: Expression) -> tuple[int, str, str] | None:
        access = self._resolve_memory_element_access(expr)
        if access is not None:
            mid, idx, _name, _indices = access
            return mid, idx, "0"

        if isinstance(expr, Identifier):
            name = self._identifier_name(expr)
            struct_storage_info = self._resolve_struct_storage_access(name)
            if struct_storage_info is None or struct_storage_info[0] != "memory":
                return None
            _storage_kind, mid, index_spec, offset, _field_width = struct_storage_info
            idx_expr = self._emit_struct_storage_index_expr(index_spec)
            if idx_expr is None:
                return None
            return mid, idx_expr, str(offset)

        if isinstance(expr, RangeSelect):
            mem_target = self._resolve_memory_element_access(expr.target)
            if mem_target is not None:
                mid, idx, name, _indices = mem_target
                lsb_expr = self._emit_expr(expr.lsb, 32)
                bit_base = self._memory_bases.get(name, 0)
                if bit_base != 0:
                    lsb_expr = f"(({lsb_expr}) - {bit_base})"
                return mid, idx, lsb_expr
            source = self._resolve_memory_slice_source(expr.target)
            if source is None:
                return None
            mid, idx, base_lsb = source
            lsb_expr = self._emit_expr(expr.lsb, 32)
            if base_lsb == "0":
                return mid, idx, lsb_expr
            return mid, idx, f"({base_lsb}) + ({lsb_expr})"

        if isinstance(expr, BitSelect):
            mem_target = self._resolve_memory_element_access(expr.target)
            if mem_target is not None:
                mid, idx, name, _indices = mem_target
                index_expr = self._emit_expr(expr.index, 32)
                bit_base = self._memory_bases.get(name, 0)
                if bit_base != 0:
                    index_expr = f"(({index_expr}) - {bit_base})"
                return mid, idx, index_expr
            source = self._resolve_memory_slice_source(expr.target)
            if source is None:
                return None
            mid, idx, base_lsb = source
            index_expr = self._emit_expr(expr.index, 32)
            if base_lsb == "0":
                return mid, idx, index_expr
            return mid, idx, f"({base_lsb}) + ({index_expr})"

        if isinstance(expr, PartSelect):
            mem_target = self._resolve_memory_element_access(expr.target)
            if mem_target is not None:
                mid, idx, name, _indices = mem_target
                base_expr = self._emit_select_base(expr.base)
                if expr.direction == "+:":
                    lsb_expr = base_expr
                else:
                    if isinstance(expr.width, Literal):
                        part_width = int(expr.width.value)
                        lsb_expr = f"(({base_expr}) - {part_width - 1})"
                    else:
                        width_expr = self._emit_expr(expr.width, 32)
                        lsb_expr = f"(({base_expr}) - ({width_expr}) + 1)"
                bit_base = self._memory_bases.get(name, 0)
                if bit_base != 0:
                    lsb_expr = f"(({lsb_expr}) - {bit_base})"
                return mid, idx, lsb_expr
            source = self._resolve_memory_slice_source(expr.target)
            if source is None:
                return None
            mid, idx, base_lsb = source
            base_expr = self._emit_select_base(expr.base)
            if expr.direction == "+:":
                lsb_expr = base_expr
            else:
                if isinstance(expr.width, Literal):
                    part_width = int(expr.width.value)
                    lsb_expr = f"(({base_expr}) - {part_width - 1})"
                else:
                    width_expr = self._emit_expr(expr.width, 32)
                    lsb_expr = f"(({base_expr}) - ({width_expr}) + 1)"
            if base_lsb == "0":
                return mid, idx, lsb_expr
            return mid, idx, f"({base_lsb}) + ({lsb_expr})"

        return None

    def _resolve_static_signal_slice_span(self, expr: Expression) -> tuple[int, int, int] | None:
        if isinstance(expr, Identifier):
            name = self._identifier_name(expr)
            sid = self._signal_map.get(name)
            if sid is not None:
                return sid, 0, self._signal_widths[sid]
            struct_info = self._resolve_struct_access(name)
            if struct_info is not None:
                base_sid, offset, field_width = struct_info
                return base_sid, offset, field_width
            return None

        if isinstance(expr, BitSelect):
            span = self._resolve_static_signal_slice_span(expr.target)
            if span is None:
                return None
            sid, base_lsb, _source_width = span
            index = _const_int(expr.index, self._param_env)
            if index is None:
                return None
            return sid, base_lsb + index, 1

        if isinstance(expr, RangeSelect):
            span = self._resolve_static_signal_slice_span(expr.target)
            if span is None:
                return None
            sid, base_lsb, _source_width = span
            msb = _const_int(expr.msb, self._param_env)
            lsb = _const_int(expr.lsb, self._param_env)
            if msb is None or lsb is None or msb < lsb:
                return None
            return sid, base_lsb + lsb, msb - lsb + 1

        if isinstance(expr, PartSelect):
            span = self._resolve_static_signal_slice_span(expr.target)
            if span is None:
                return None
            sid, base_lsb, _source_width = span
            base = _const_int(expr.base, self._param_env)
            width = _const_int(expr.width, self._param_env)
            if base is None or width is None or width <= 0:
                return None
            lsb = base if expr.direction == "+:" else base - width + 1
            if lsb < 0:
                return None
            return sid, base_lsb + lsb, width

        return None

    @staticmethod
    def _normalize_replication_value(expr: Expression) -> Expression:
        if isinstance(expr, Concatenation) and len(expr.parts) == 1:
            return expr.parts[0]
        return expr

    @staticmethod
    def _literal_low_word(expr: Literal) -> tuple[int, int] | None:
        if expr.original_text:
            try:
                value = Value.from_verilog(expr.original_text)
            except ValueError:
                return None
            if value.val >> _WORD_BITS or value.mask >> _WORD_BITS:
                return None
            return value.val & ((1 << _WORD_BITS) - 1), value.mask & ((1 << _WORD_BITS) - 1)
        if (hasattr(expr, "is_x") and expr.is_x) or (hasattr(expr, "is_z") and expr.is_z):
            literal_width = expr.width or 32
            if literal_width > _WORD_BITS:
                return None
            return 0, (1 << literal_width) - 1
        lit_val = 0
        if isinstance(expr.value, (int, float)):
            lit_val = int(expr.value)
        elif isinstance(expr.value, str) and expr.value.strip():
            try:
                lit_val = int(expr.value.strip(), 0)
            except (ValueError, TypeError):
                return None
        if lit_val >> _WORD_BITS:
            return None
        return lit_val & ((1 << _WORD_BITS) - 1), 0

    @property
    def signal_map(self) -> dict[str, int]:
        """Name to signal-ID mapping (available after generate())."""
        return self._signal_map

    @property
    def signal_widths(self) -> list[int]:
        """Signal widths indexed by signal ID (available after generate())."""
        return self._signal_widths

    @property
    def signal_signed(self) -> list[bool]:
        """Signal signedness indexed by signal ID (available after generate())."""
        return self._signal_signed

    @property
    def n_sigs(self) -> int:
        return self._n_sigs

    @property
    def mem_map(self) -> dict[str, int]:
        """Name ΓåÆ memory-ID mapping (available after generate())."""
        return self._mem_map

    @property
    def mem_info(self) -> list[tuple[int, int]]:
        """(elem_width, depth) per memory ID."""
        return self._mem_info

    @property
    def n_mems(self) -> int:
        return self._n_mems

    def _wide_layout(self) -> tuple[list[int], list[int], int]:
        offsets: list[int] = []
        words_per_sig: list[int] = []
        total_words = 0
        for width in self._signal_widths:
            if width > _WORD_BITS:
                words = (width + (_WORD_BITS - 1)) // _WORD_BITS
                offsets.append(total_words)
                words_per_sig.append(words)
                total_words += words
            else:
                offsets.append(0)
                words_per_sig.append(0)
        return offsets, words_per_sig, total_words

    def _mem_words(self, mid: int) -> int:
        elem_width, _depth = self._mem_info[mid]
        return (elem_width + (_WORD_BITS - 1)) // _WORD_BITS

    def _module_has_wide_state(self) -> bool:
        if self._needs_wide_helpers:
            return True
        return any(width > _WORD_BITS for width in self._signal_widths) or any(
            elem_width > _WORD_BITS for elem_width, _depth in self._mem_info
        )

    def _module_max_wide_words(self) -> int:
        """Return the maximum number of 64-bit words needed by any wide signal or memory."""
        max_w = self._dynamic_max_wide_words
        for width in self._signal_widths:
            if width > _WORD_BITS:
                max_w = max(max_w, (width + _WORD_BITS - 1) // _WORD_BITS)
        for elem_width, _depth in self._mem_info:
            if elem_width > _WORD_BITS:
                max_w = max(max_w, (elem_width + _WORD_BITS - 1) // _WORD_BITS)
        return max_w if max_w > 0 else 1

    def _expr_summary(self, expr: Expression) -> str:
        etype = type(expr)
        if etype is Identifier:
            return f"identifier '{self._identifier_name(expr)}'"
        if etype is Literal:
            return "literal"
        if etype is BinaryOp:
            return f"operator '{expr.op}'"
        if etype is UnaryOp:
            return f"operator '{expr.op}'"
        if etype is TernaryOp:
            return "ternary expression"
        if etype is Concatenation:
            return "concatenation"
        if etype is StreamingConcatenation:
            return "streaming concatenation"
        if etype is Replication:
            return "replication"
        if etype is RangeSelect:
            return "range select"
        if etype is PartSelect:
            return "part select"
        if etype is BitSelect:
            return "bit select"
        if etype is AssignmentPattern:
            return "assignment pattern"
        if etype is FunctionCall:
            return f"function call '{expr.name}'"
        return etype.__name__

    def _raise_wide_transport_error(self, context: str, detail: str, expr: Expression | None = None) -> None:
        loc = ""
        if expr is not None and getattr(expr, "loc", None) is not None and expr.loc.line:
            loc = f" at line {expr.loc.line}"
            if expr.loc.file:
                loc += f" in {expr.loc.file}"
        raise NotImplementedError(
            "Compiled engine wide transport-only support does not allow "
            f"{detail} in {context}{loc}. Use engine='vm' for wide non-transport behavior."
        )

    def _identifier_has_wide_transport(self, expr: Identifier) -> bool:
        name = self._identifier_name(expr)
        sid = self._signal_map.get(name)
        if sid is not None:
            return self._signal_widths[sid] > _WORD_BITS
        struct_info = self._resolve_struct_storage_access(name)
        if struct_info is not None:
            return struct_info[4] > _WORD_BITS
        mid = self._mem_map.get(name)
        if mid is not None:
            return self._mem_info[mid][0] > _WORD_BITS
        return False

    def _identifier_has_wide_struct_memory_transport(self, expr: Identifier) -> bool:
        struct_info = self._resolve_struct_storage_access(self._identifier_name(expr))
        return struct_info is not None and struct_info[0] == "memory" and struct_info[4] > _WORD_BITS

    def _validate_wide_transport_expr(self, expr: Expression, context: str) -> bool:  # noqa: PLR0911, PLR0912
        """Validate that *expr* does not use wide values in non-transport ways.

        Returns True when the expression result itself is wider than one machine
        word and is therefore a wide transport value that parents must handle
        carefully.
        """
        etype = type(expr)

        if etype is Identifier:
            return self._identifier_has_wide_transport(expr)

        if etype in {Literal, StringLiteral}:
            return self._expr_width(expr) > _WORD_BITS

        if etype is BitSelect:
            self._validate_wide_transport_expr(expr.target, f"{context} bit-select target")
            if self._validate_wide_transport_expr(expr.index, f"{context} bit-select index"):
                self._raise_wide_transport_error(context, "wide bit-select index", expr.index)
            return False

        if etype is RangeSelect:
            self._validate_wide_transport_expr(expr.target, f"{context} range-select target")
            if self._validate_wide_transport_expr(expr.msb, f"{context} range-select msb"):
                self._raise_wide_transport_error(context, "wide range-select msb", expr.msb)
            if self._validate_wide_transport_expr(expr.lsb, f"{context} range-select lsb"):
                self._raise_wide_transport_error(context, "wide range-select lsb", expr.lsb)
            return self._expr_width(expr) > _WORD_BITS

        if etype is PartSelect:
            self._validate_wide_transport_expr(expr.target, f"{context} part-select target")
            if self._validate_wide_transport_expr(expr.base, f"{context} part-select base"):
                self._raise_wide_transport_error(context, "wide part-select base", expr.base)
            if self._validate_wide_transport_expr(expr.width, f"{context} part-select width"):
                self._raise_wide_transport_error(context, "wide part-select width", expr.width)
            return self._expr_width(expr) > _WORD_BITS

        if etype is Concatenation:
            for index, part in enumerate(expr.parts):
                self._validate_wide_transport_expr(part, f"{context} concatenation part {index}")
            return self._expr_width(expr) > _WORD_BITS

        if etype is StreamingConcatenation:
            for index, part in enumerate(expr.parts):
                self._validate_wide_transport_expr(part, f"{context} streaming concatenation part {index}")
            return self._expr_width(expr) > _WORD_BITS

        if etype is Replication:
            if self._validate_wide_transport_expr(expr.count, f"{context} replication count"):
                self._raise_wide_transport_error(context, "wide replication count", expr.count)
            self._validate_wide_transport_expr(expr.value, f"{context} replication value")
            return self._expr_width(expr) > _WORD_BITS

        if etype is AssignmentPattern:
            for name, value_expr in expr.named_pairs:
                self._validate_wide_transport_expr(value_expr, f"{context} assignment-pattern field '{name}'")
            if expr.positional:
                for index, value_expr in enumerate(expr.positional):
                    self._validate_wide_transport_expr(value_expr, f"{context} assignment-pattern item {index}")
            if expr.default_value is not None:
                self._validate_wide_transport_expr(expr.default_value, f"{context} assignment-pattern default")
            return self._expr_width(expr) > _WORD_BITS

        if etype is FunctionCall:
            name = expr.name.lower()
            if name == "$bits":
                return False
            arg_has_wide = False
            for index, arg in enumerate(expr.arguments):
                arg_has_wide |= self._validate_wide_transport_expr(arg, f"{context} argument {index}")
            if arg_has_wide or self._expr_width(expr) > _WORD_BITS:
                self._raise_wide_transport_error(context, self._expr_summary(expr), expr)
            return False

        if etype is UnaryOp:
            operand_has_wide = self._validate_wide_transport_expr(expr.operand, f"{context} operand")
            if operand_has_wide or self._expr_width(expr) > _WORD_BITS:
                self._raise_wide_transport_error(context, self._expr_summary(expr), expr)
            return False

        if etype is BinaryOp:
            left_has_wide = self._validate_wide_transport_expr(expr.left, f"{context} left operand")
            right_has_wide = self._validate_wide_transport_expr(expr.right, f"{context} right operand")
            if left_has_wide or right_has_wide or self._expr_width(expr) > _WORD_BITS:
                self._raise_wide_transport_error(context, self._expr_summary(expr), expr)
            return False

        if etype is TernaryOp:
            cond_has_wide = self._validate_wide_transport_expr(expr.condition, f"{context} condition")
            true_has_wide = self._validate_wide_transport_expr(expr.true_expr, f"{context} true branch")
            false_has_wide = self._validate_wide_transport_expr(expr.false_expr, f"{context} false branch")
            if cond_has_wide:
                self._raise_wide_transport_error(context, "wide ternary condition", expr.condition)
            return true_has_wide or false_has_wide or self._expr_width(expr) > _WORD_BITS

        return self._expr_width(expr) > _WORD_BITS

    def _validate_wide_transport_lhs(self, lhs: Expression, context: str) -> bool:
        lhs_type = type(lhs)
        if lhs_type is Identifier:
            return self._identifier_has_wide_transport(lhs)

        if lhs_type is Concatenation:
            for index, part in enumerate(lhs.parts):
                self._validate_wide_transport_lhs(part, f"{context} concatenation part {index}")
            return self._expr_width(lhs) > _WORD_BITS

        if lhs_type is BitSelect:
            self._validate_wide_transport_lhs(lhs.target, f"{context} bit-select target")
            if self._validate_wide_transport_expr(lhs.index, f"{context} bit-select index"):
                self._raise_wide_transport_error(context, "wide bit-select index", lhs.index)
            return False

        if lhs_type is RangeSelect:
            self._validate_wide_transport_lhs(lhs.target, f"{context} range-select target")
            if self._validate_wide_transport_expr(lhs.msb, f"{context} range-select msb"):
                self._raise_wide_transport_error(context, "wide range-select msb", lhs.msb)
            if self._validate_wide_transport_expr(lhs.lsb, f"{context} range-select lsb"):
                self._raise_wide_transport_error(context, "wide range-select lsb", lhs.lsb)
            return self._expr_width(lhs) > _WORD_BITS

        if lhs_type is PartSelect:
            self._validate_wide_transport_lhs(lhs.target, f"{context} part-select target")
            if self._validate_wide_transport_expr(lhs.base, f"{context} part-select base"):
                self._raise_wide_transport_error(context, "wide part-select base", lhs.base)
            if self._validate_wide_transport_expr(lhs.width, f"{context} part-select width"):
                self._raise_wide_transport_error(context, "wide part-select width", lhs.width)
            return self._expr_width(lhs) > _WORD_BITS

        self._raise_wide_transport_error(context, f"unsupported assignment target '{lhs_type.__name__}'", lhs)
        return False

    def _validate_wide_transport_assignment(self, lhs: Expression, rhs: Expression, context: str) -> None:
        self._validate_wide_transport_lhs(lhs, f"{context} lhs")
        self._validate_wide_transport_expr(rhs, f"{context} rhs")

    def _validate_wide_transport_stmt(self, stmt: Statement | None, context: str) -> None:  # noqa: PLR0911, PLR0912
        if stmt is None:
            return

        stype = type(stmt)
        if stype in {BlockingAssign, NonblockingAssign}:
            self._validate_wide_transport_assignment(stmt.lhs, stmt.rhs, context)
            return

        if stype in {SeqBlock, ParBlock}:
            for index, child in enumerate(stmt.statements):
                self._validate_wide_transport_stmt(child, f"{context} statement {index}")
            return

        if stype is IfStatement:
            if self._validate_wide_transport_expr(stmt.condition, f"{context} if-condition"):
                self._raise_wide_transport_error(context, "wide if-condition", stmt.condition)
            self._validate_wide_transport_stmt(stmt.then_body, f"{context} then-branch")
            self._validate_wide_transport_stmt(stmt.else_body, f"{context} else-branch")
            return

        if stype is CaseStatement:
            if self._validate_wide_transport_expr(stmt.expression, f"{context} case expression"):
                self._raise_wide_transport_error(context, "wide case expression", stmt.expression)
            for item_index, item in enumerate(stmt.items):
                for value_index, value_expr in enumerate(item.values):
                    if self._validate_wide_transport_expr(
                        value_expr, f"{context} case item {item_index} value {value_index}"
                    ):
                        self._raise_wide_transport_error(context, "wide case item value", value_expr)
                self._validate_wide_transport_stmt(item.body, f"{context} case item {item_index}")
            return

        if stype is ForLoop:
            self._validate_wide_transport_stmt(stmt.init, f"{context} for-init")
            if self._validate_wide_transport_expr(stmt.condition, f"{context} for-condition"):
                self._raise_wide_transport_error(context, "wide for-condition", stmt.condition)
            self._validate_wide_transport_stmt(stmt.update, f"{context} for-update")
            self._validate_wide_transport_stmt(stmt.body, f"{context} for-body")
            return

        if stype is WhileLoop:
            if self._validate_wide_transport_expr(stmt.condition, f"{context} while-condition"):
                self._raise_wide_transport_error(context, "wide while-condition", stmt.condition)
            self._validate_wide_transport_stmt(stmt.body, f"{context} while-body")
            return

        if stype is RepeatLoop:
            if self._validate_wide_transport_expr(stmt.count, f"{context} repeat-count"):
                self._raise_wide_transport_error(context, "wide repeat-count", stmt.count)
            self._validate_wide_transport_stmt(stmt.body, f"{context} repeat-body")
            return

        if stype is ForeverLoop:
            self._validate_wide_transport_stmt(stmt.body, f"{context} forever-body")
            return

        if stype is WaitStatement:
            if self._validate_wide_transport_expr(stmt.condition, f"{context} wait-condition"):
                self._raise_wide_transport_error(context, "wide wait-condition", stmt.condition)
            self._validate_wide_transport_stmt(stmt.body, f"{context} wait-body")
            return

        if stype is DelayControl:
            if self._validate_wide_transport_expr(stmt.delay, f"{context} delay"):
                self._raise_wide_transport_error(context, "wide delay expression", stmt.delay)
            self._validate_wide_transport_stmt(stmt.body, f"{context} delayed-body")
            return

        if stype is EventControl:
            for event_index, event in enumerate(stmt.events):
                if self._validate_wide_transport_expr(event.signal, f"{context} event {event_index} signal"):
                    self._raise_wide_transport_error(context, "wide event-control signal", event.signal)
            self._validate_wide_transport_stmt(stmt.body, f"{context} event-body")
            return

        if stype in {TaskEnable, SystemTaskCall}:
            for index, arg in _task_value_arguments(stmt):
                self._validate_wide_transport_expr(arg, f"{context} argument {index}")
            return

    def _validate_wide_transport_only(self, module: Module) -> None:
        # Only enforce strict transport-only restrictions when explicitly requested.
        # The default path lets the recursive wide emitter handle any expression it
        # supports; only unsupported patterns will cause a runtime error during emit.
        if get_env("COMPILED_WIDE_TRANSPORT_ONLY", "") != "1":
            return
        if not self._module_has_wide_state():
            return

        for index, assign in enumerate(module.continuous_assigns):
            self._validate_wide_transport_assignment(assign.lhs, assign.rhs, f"continuous assign {index}")

        for index, block in enumerate(module.always_blocks):
            for edge_index, edge in enumerate(block.sensitivity_list):
                if isinstance(edge, SensitivityEdge) and self._validate_wide_transport_expr(
                    edge.signal, f"always block {index} sensitivity {edge_index}"
                ):
                    self._raise_wide_transport_error(
                        f"always block {index}", "wide edge/level sensitivity signal", edge.signal
                    )
            self._validate_wide_transport_stmt(block.body, f"always block {index}")

        for index, block in enumerate(module.initial_blocks):
            self._validate_wide_transport_stmt(block.body, f"initial block {index}")

        for func in module.functions:
            self._validate_wide_transport_stmt(func.body, f"function '{func.name}'")

        for task in module.tasks:
            self._validate_wide_transport_stmt(task.body, f"task '{task.name}'")

    def _note_wide_intermediate(self, expr: Expression | None) -> None:
        """Record wide-scratch requirements for *expr* ahead of Stage-2 emission.

        `_expr_max_internal_width` (in `_wide_emitter.py`) already recurses
        into every operand of an expression tree and returns the true peak
        internal width needed to evaluate it -- the same helper the Stage-2
        emitters (`_rhs_needs_wide_eval`/`_emit_wide_lhs_write_new`) trust for
        this. When that peak exceeds one machine word, this module needs the
        `wide_*` helper functions emitted and its wide scratch buffers sized
        accordingly -- but `_needs_wide_helpers`/`_dynamic_max_wide_words` are
        otherwise only ever set as a side effect of Stage-2 text emission,
        which runs *after* `_gen_wide_primitives`/`_gen_wide_adapters`/
        `_gen_constants` have already been emitted. This pre-scan makes both
        flags correct before any of those sections are generated, even for a
        module where every *declared* signal/memory is narrow and only a
        computed intermediate (e.g. a concatenation truncated on write) is
        wide.
        """
        if expr is None:
            return
        width = self._expr_max_internal_width(expr)
        if width > _WORD_BITS:
            self._needs_wide_helpers = True
            self._dynamic_max_wide_words = max(self._dynamic_max_wide_words, (width + _WORD_BITS - 1) // _WORD_BITS)

    def _scan_wide_intermediates_stmt(self, stmt: Statement | None) -> None:  # noqa: PLR0911, PLR0912
        """Mirror `_validate_wide_transport_stmt`'s dispatch, noting wide roots.

        Same statement-shape traversal as the transport-only validator, but
        every expression location it would validate is instead handed to
        `_note_wide_intermediate` -- unconditionally, regardless of the
        `COMPILED_WIDE_TRANSPORT_ONLY` gate that method uses.
        """
        if stmt is None:
            return

        stype = type(stmt)
        if stype in {BlockingAssign, NonblockingAssign}:
            self._note_wide_intermediate(stmt.lhs)
            self._note_wide_intermediate(stmt.rhs)
            return

        if stype in {SeqBlock, ParBlock}:
            for child in stmt.statements:
                self._scan_wide_intermediates_stmt(child)
            return

        if stype is IfStatement:
            self._note_wide_intermediate(stmt.condition)
            self._scan_wide_intermediates_stmt(stmt.then_body)
            self._scan_wide_intermediates_stmt(stmt.else_body)
            return

        if stype is CaseStatement:
            self._note_wide_intermediate(stmt.expression)
            for item in stmt.items:
                for value_expr in item.values:
                    self._note_wide_intermediate(value_expr)
                self._scan_wide_intermediates_stmt(item.body)
            return

        if stype is ForLoop:
            self._scan_wide_intermediates_stmt(stmt.init)
            self._note_wide_intermediate(stmt.condition)
            self._scan_wide_intermediates_stmt(stmt.update)
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype is WhileLoop:
            self._note_wide_intermediate(stmt.condition)
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype is RepeatLoop:
            self._note_wide_intermediate(stmt.count)
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype is ForeverLoop:
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype is WaitStatement:
            self._note_wide_intermediate(stmt.condition)
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype is DelayControl:
            self._note_wide_intermediate(stmt.delay)
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype is EventControl:
            for event in stmt.events:
                self._note_wide_intermediate(event.signal)
            self._scan_wide_intermediates_stmt(stmt.body)
            return

        if stype in {TaskEnable, SystemTaskCall}:
            for _index, arg in _task_value_arguments(stmt):
                self._note_wide_intermediate(arg)
            return

    def _scan_call_guards(self, module: Module) -> None:
        """Record, for each function call in a lazily evaluated operand -- a
        `?:` branch, the right side of `&&`/`||` -- the conditions under
        which it runs (IEEE 1800 11.4.7): ``(cond, True)`` for "*cond* isn't
        all known 0" (a true branch, a `&&` right side), ``(cond, False)``
        for "*cond* has no known 1" (a false branch, a `||` right side).
        `_hoist_user_func_call` evaluates the call only under them, so an
        impure function in an untaken branch has no side effects."""
        self._call_guards = {}
        self._guard_conds = set()
        self._record_call_guards(module)

    def _record_call_guards(self, root: object) -> None:
        """`_scan_call_guards` for the tree under *root* (also used on the
        copies of function bodies made for code generation)."""
        seen: set[int] = set()

        def visit(node: object, guards: list[tuple[Expression, bool]]) -> None:
            if isinstance(node, (list, tuple)):
                for item in node:
                    visit(item, guards)
                return
            if not isinstance(node, VerilogNode) or (not guards and id(node) in seen):
                return
            seen.add(id(node))
            if isinstance(node, TernaryOp):
                visit(node.condition, guards)
                visit(node.true_expr, [*guards, (node.condition, True)])
                visit(node.false_expr, [*guards, (node.condition, False)])
                return
            if isinstance(node, BinaryOp) and node.op in ("&&", "||"):
                visit(node.left, guards)
                visit(node.right, [*guards, (node.left, node.op == "&&")])
                return
            if isinstance(node, FunctionCall) and guards:
                self._call_guards[id(node)] = guards
                if node.name in self._function_map:
                    # (User functions: the ones hoisted under the guards.)
                    self._guard_conds.update(id(cond) for cond, _nonzero in guards)
            for cls in type(node).__mro__:
                for slot in getattr(cls, "__slots__", ()):
                    visit(getattr(node, slot, None), guards)

        visit(root, [])

    def _scan_wide_intermediates(self, module: Module) -> None:
        """Pre-scan *module* so wide-intermediate expressions are known early.

        Runs unconditionally (unlike `_validate_wide_transport_only`, which
        is opt-in and gated on `_module_has_wide_state()` already being
        true) -- this is what makes `_module_has_wide_state()` and
        `_dynamic_max_wide_words` correct in the first place, ahead of the
        Stage-2 sections (`_gen_wide_primitives`, `_gen_wide_adapters`,
        `_gen_constants`) that read them.
        """
        for assign in module.continuous_assigns:
            self._note_wide_intermediate(assign.lhs)
            self._note_wide_intermediate(assign.rhs)

        for block in module.always_blocks:
            for edge in block.sensitivity_list:
                if isinstance(edge, SensitivityEdge):
                    self._note_wide_intermediate(edge.signal)
            self._scan_wide_intermediates_stmt(block.body)

        for block in module.initial_blocks:
            self._scan_wide_intermediates_stmt(block.body)

        # On the bodies as they're emitted -- locals renamed to their
        # `__func_f.x`/`__task_t.x` signals: an intermediate built from
        # function locals (`f = {3{l1, a, l2}}`) otherwise looked narrow
        # (unknown widths), so the wide helpers it needs weren't emitted.
        for func in module.functions:
            if func.body is not None:
                body = copy.deepcopy(func.body)
                names = {port.name for port in func.ports} | {var.name for var in func.locals} | {func.name}
                self._remap_local_identifiers(body, names, f"__func_{func.name}")
                self._scan_wide_intermediates_stmt(body)

        for task in module.tasks:
            if task.body is not None:
                body = copy.deepcopy(task.body)
                self._remap_local_identifiers(body, {port.name for port in task.ports}, f"__task_{task.name}")
                self._scan_wide_intermediates_stmt(body)

    def _scan_z_signals(self, module: Module) -> None:
        """`_z_sids`/`_z_mems`: the signals and memories that may hold z
        (`sim.z_values.z_capable_signals`). Only stores into them keep raw
        bits (`_emit_z_store_lines`); everywhere else val is clean, or read
        clean, under the mask."""
        from veriforge.model.assignments import ContinuousAssign  # noqa: PLC0415
        from veriforge.model.statements import NonblockingAssign, ProceduralContinuousAssign  # noqa: PLC0415
        from veriforge.sim.z_values import z_capable_signals  # noqa: PLC0415

        def bases(lhs: Expression) -> list[str]:
            if isinstance(lhs, Identifier):
                return [".".join([*lhs.hierarchy, lhs.name]) if lhs.hierarchy else lhs.name]
            if isinstance(lhs, (BitSelect, RangeSelect, PartSelect)):
                return bases(lhs.target)
            if isinstance(lhs, Concatenation):
                return [name for part in lhs.parts for name in bases(part)]
            return []

        assignments: list[tuple[list[str], Expression]] = []
        # (Not the top's input ports: nearly every signal would follow, and
        # stores into z-capable signals skip the specialized store paths. A z
        # driven into one from Python reads as x here.)
        # (A parameter whose value has z bits: `localparam p = f(8'bz);` read x.)
        seeds: set[str] = set(self._z_params)
        functions = {f.name: f for f in module.functions}
        # A function's body, by its locals' signals (`__func_f.x`); a call's
        # arguments bind its ports. (Its return value carries no z.)
        roots: list = [module]
        for func in module.functions:
            if func.body is not None:
                body = copy.deepcopy(func.body)
                names = {port.name for port in func.ports} | {var.name for var in func.locals} | {func.name}
                self._remap_local_identifiers(body, names, f"__func_{func.name}")
                roots.append(body)
        # A task's body, by its ports' signals (`__task_t.b`); a call binds
        # its input ports and is bound by its outputs. (Not scanned before: a
        # z argument of a task called from a compiled process read x.)
        tasks = {t.name: t for t in module.tasks}
        for task in module.tasks:
            if task.body is not None:
                body = copy.deepcopy(task.body)
                self._remap_local_identifiers(body, {port.name for port in task.ports}, f"__task_{task.name}")
                roots.append(body)
        for node in (n for root in roots for n in root.walk()):
            if isinstance(node, (BlockingAssign, NonblockingAssign, ContinuousAssign, ProceduralContinuousAssign)):
                if node.rhs is not None:
                    assignments.append((bases(node.lhs), node.rhs))
            elif isinstance(node, FunctionCall) and node.name in functions:
                ports = functions[node.name].ports
                for port, arg in zip(ports, node.arguments, strict=False):
                    assignments.append(([f"__func_{node.name}.{port.name}"], arg))
            elif isinstance(node, TaskEnable) and node.task_name in tasks:
                for port, arg in zip(tasks[node.task_name].ports, node.arguments or [], strict=False):
                    local = f"__task_{node.task_name}.{port.name}"
                    if port.direction in (PortDirection.INPUT, PortDirection.INOUT):
                        assignments.append(([local], arg))
                    if port.direction in (PortDirection.OUTPUT, PortDirection.INOUT):
                        assignments.append((bases(arg), Identifier(local)))
            elif isinstance(node, SystemTaskCall) and node.task_name.lower() in _Z_SOURCE_TASKS:
                for arg in node.arguments:
                    seeds.update(bases(arg))
            elif isinstance(node, FunctionCall) and node.name.lower() in _Z_SOURCE_TASKS:
                for arg in node.arguments:
                    seeds.update(bases(arg))
        for decl in (*module.nets, *module.variables):
            if decl.initial_value is not None:
                assignments.append(([decl.name], decl.initial_value))
        for param in module.parameters:  # (`localparam [7:0] p = 8'b10zz0000;`)
            if param.default_value is not None:
                assignments.append(([param.name], param.default_value))
        names = z_capable_signals(assignments, seeds)
        self._z_sids = {sid for name, sid in self._signal_map.items() if name in names}
        self._z_mems = {mid for name, mid in self._mem_map.items() if name in names}

    def generate(self, module: Module, *, delta_limit: int = 10_000) -> str:
        """Generate a complete .pyx source string for *module*."""
        self._module = module
        self._signed_memories = signed_memory_names(module)
        self._delta_limit = delta_limit

        # Check for unsupported constructs before codegen
        if module.instances:
            raise NotImplementedError(
                "Compiled engine does not support module instantiation / hierarchy. Use engine='vm' instead."
            )

        if module.generate_blocks:
            raise NotImplementedError(
                "Generate constructs must be elaborated before compilation. "
                "Call flatten_module() or elaborate_generates() first."
            )

        self._register_signals(module)
        # Build function/task maps
        self._function_map = {f.name: f for f in module.functions}
        self._reference_functions = reference_subprograms(module)  # (not compiled: sv_functions)
        self._func_reach = _function_reach(module.functions)
        self._task_map = {t.name: t for t in module.tasks}
        self._register_func_task_signals(module)
        self._scan_z_signals(module)
        self._validate_wide_transport_only(module)
        self._scan_call_guards(module)
        self._compile_continuous_assigns(module)
        self._compile_always_blocks(module)
        self._compile_initial_blocks(module)
        self._scan_wide_intermediates(module)
        self._timing_diagnostics = self._collect_timing_diagnostics(module)

        sections = [
            self._gen_header(),
            self._gen_constants(),
            self._gen_struct(),
            self._gen_wmask(),
            self._gen_wide_primitives(),
            self._gen_wide_adapters(),
            self._gen_wide_mem_helpers(),
            self._gen_user_functions(),
            self._gen_process_functions(),
            self._gen_delta_loop(),
            self._gen_compiled_sim(),
        ]
        return select_helpers("\n\n".join(sections) + "\n")

    def generate_to_file(self, module: Module, path: str, *, delta_limit: int = 10_000) -> str:
        """Generate a complete .pyx source for *module* and write it to *path*.

        Unlike :meth:`generate`, this method never holds the entire ``.pyx``
        string in memory simultaneously.  Each section is written to *path*
        incrementally as it is generated, and the process-function section is
        streamed one function at a time so that peak memory is bounded by the
        largest single process function rather than the total output size.

        Returns the SHA-256 hex digest of the generated source bytes.  Pass
        this to :meth:`~.compiler.CythonCompiler.compile_pyx_file` as the
        ``source_sha256_hex`` argument.
        """
        self._module = module
        self._signed_memories = signed_memory_names(module)
        self._delta_limit = delta_limit

        if module.instances:
            raise NotImplementedError(
                "Compiled engine does not support module instantiation / hierarchy. Use engine='vm' instead."
            )
        if module.generate_blocks:
            raise NotImplementedError(
                "Generate constructs must be elaborated before compilation. "
                "Call flatten_module() or elaborate_generates() first."
            )

        self._register_signals(module)
        self._function_map = {f.name: f for f in module.functions}
        self._reference_functions = reference_subprograms(module)  # (not compiled: sv_functions)
        self._func_reach = _function_reach(module.functions)
        self._task_map = {t.name: t for t in module.tasks}
        self._register_func_task_signals(module)
        self._scan_z_signals(module)
        self._validate_wide_transport_only(module)
        self._scan_call_guards(module)
        self._compile_continuous_assigns(module)
        self._compile_always_blocks(module)
        self._compile_initial_blocks(module)
        self._scan_wide_intermediates(module)
        self._timing_diagnostics = self._collect_timing_diagnostics(module)

        with open(path, "wb") as fh:

            def _write(text: str) -> None:
                encoded = text.encode("utf-8")
                fh.write(encoded)

            small_sections = [
                self._gen_header,
                self._gen_constants,
                self._gen_struct,
                self._gen_wmask,
                self._gen_wide_primitives,
                self._gen_wide_adapters,
                self._gen_wide_mem_helpers,
                self._gen_user_functions,
            ]
            for gen_fn in small_sections:
                _write(gen_fn())
                _write("\n\n")

            # Process functions streamed one function at a time to cap peak memory.
            self._gen_process_functions_to(_write)

            for gen_fn in (self._gen_delta_loop, self._gen_compiled_sim):
                _write("\n\n")
                _write(gen_fn())

            _write("\n")

        return finalize_sources([path])

    # ΓöÇΓöÇ Signal registration ΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇΓöÇ

    def generate_to_files(self, module: Module, out_dir: str, *, delta_limit: int = 10_000) -> tuple[list[str], str]:
        """Generate a design's compiled-engine source, split across multiple
        ``.pyx`` files when the design is large enough for that to matter,
        for smaller Cython translation units and bounded parallel C compilation.

        Why this exists: a design with many `generate`-loop instances (a
        `generate for` of dozens/hundreds of structurally-identical
        submodules -- common in per-pixel/per-lane processing pipelines)
        fully inlines every instance separately (no instance-sharing --
        see the module docstring), producing one process function
        (`cont_N`/`combo_N`/`seq_N`) per instance's own continuous
        assigns/always blocks. For a real 128-lane image-processing design,
        this was measured at 682,435 lines of generated Cython (35 MB) for
        ONE module -- and both Cython's own ``.pyx``->``.c`` translation and
        the C compiler's compile of the resulting ~6.7M-line, 244MB ``.c``
        file scale *worse than linearly* with single-translation-unit size
        (measured: 3.8x more generated code took 18x longer to compile),
        making a large design's from-scratch compiled-engine build take
        several minutes to build (and, combined with the existing 600s
        build timeout in `compiler.py`, edging uncomfortably close to it).

        Splitting the bulk of that generated code (the process functions --
        everything else, `_gen_header` through `_gen_user_functions`, is
        comparatively small and duplicated verbatim into every file rather
        than shared via cross-file linkage, trading a little redundant
        boilerplate for much simpler/more robust codegen) across N
        ``.pyx`` "worker" files turns one giant serial compile into N
        smaller ones, compiled as one Extension's `sources` list
        (`compiler.py`'s `compile_pyx_files`) -- Cython and the C compiler
        both support this as ordinary multi-file same-extension
        compilation with NO Python-level import step at runtime, AS LONG
        AS the cross-file call boundary uses `cdef public` (defining side)
        + `cdef extern from "<worker>.h"` (calling side) rather than a
        plain `cimport` -- `cimport` of a `cdef` function assumes the
        target is a SEPARATELY IMPORTABLE module and inserts a runtime
        Python-level `import` of it, which fails for a worker file that
        was never built as its own standalone extension (confirmed via a
        minimal proof-of-concept before implementing this for real). The
        shared `SimCtx` struct has the same problem one level up: declared
        as a plain Cython `cdef struct` (even byte-for-byte identically)
        separately in two ``.pyx`` files, each file's copy gets its own
        distinct mangled C struct tag, incompatible with the other's --
        so it's instead declared `cdef extern from` a real, hand-generated
        plain-C header (`_gen_struct_extern`/`_gen_struct_extern_c`) that
        every file (including main) references identically.

        EXPERIMENTAL and opt-in only: this degenerates to exactly one file
        (still built via the same `compile_pyx_files` multi-file-capable
        path in `compiler.py`, just with a `sources` list of length 1 --
        identical to the pre-split-support build) unless BOTH
        `VERIFORGE_COMPILE_SPLIT=1` is set AND the design has at least
        `_min_funcs_to_split` process functions. Default is off: measured
        speedup on a real large design was real (~35-40% faster wall-clock
        compile) but so was a regression on a medium design (split was
        SLOWER than unsplit) and a traceback-free crash on a subsequent run
        of that same large design (most likely the uninitialized worker
        module state fixed in `_gen_worker_module_init`) -- not yet trusted
        enough to enable by default. See the call site in
        `compiled_scheduler.py`/the `split_enabled` local here for the
        exact gating.

        Returns ``(file_paths, source_sha256_hex)`` -- *file_paths[0]* is
        always the main file; the combined hash covers every file's
        content, in the same order, for cache-key purposes.
        """
        import os

        self._module = module
        self._signed_memories = signed_memory_names(module)
        self._delta_limit = delta_limit

        if module.instances:
            raise NotImplementedError(
                "Compiled engine does not support module instantiation / hierarchy. Use engine='vm' instead."
            )
        if module.generate_blocks:
            raise NotImplementedError(
                "Generate constructs must be elaborated before compilation. "
                "Call flatten_module() or elaborate_generates() first."
            )

        self._register_signals(module)
        self._function_map = {f.name: f for f in module.functions}
        self._reference_functions = reference_subprograms(module)  # (not compiled: sv_functions)
        self._func_reach = _function_reach(module.functions)
        self._task_map = {t.name: t for t in module.tasks}
        self._register_func_task_signals(module)
        self._scan_z_signals(module)
        self._validate_wide_transport_only(module)
        self._scan_call_guards(module)
        self._compile_continuous_assigns(module)
        self._compile_always_blocks(module)
        self._compile_initial_blocks(module)
        self._scan_wide_intermediates(module)
        self._timing_diagnostics = self._collect_timing_diagnostics(module)

        n_cont = len(self._processes)
        n_combo = len(self._combo_processes)
        n_seq = len(self._seq_processes)
        total_funcs = n_cont + n_combo + n_seq

        # EXPERIMENTAL, opt-in only (default OFF) -- set VERIFORGE_COMPILE_SPLIT=1
        # to enable. Measured on a real large design: ~35-40% faster wall-clock
        # compile (346.5s vs. a ~540-580s unsplit baseline) when it works, but
        # (a) it was SLOWER than unsplit for a medium design (128 generate-loop
        # instances alone: ~57s split vs. ~29s unsplit -- the split's fixed
        # per-file overhead and duplicated preamble aren't worth it below some
        # design size not yet well characterized), and (b) a run against the
        # large design that exercised it crashed with no Python traceback at
        # all. A segfault on load of the same kind (worker module state never
        # initialized, so worker code using Python integers dereferenced NULL)
        # was root-caused and fixed on 2026-11-07; see
        # `_gen_worker_module_init`. Needs more validation (smarter size threshold, safer
        # parallelism cap, smaller duplicated preamble) before this is trusted
        # enough to default on.
        split_enabled = get_env("COMPILE_SPLIT", "0") in ("1", "true", "True")
        _min_funcs_to_split = 200
        n_workers = min(max(1, total_funcs // 50), 8) if (split_enabled and total_funcs >= _min_funcs_to_split) else 0

        file_paths: list[str] = []

        def _open_writer(path: str):
            fh = open(path, "wb")  # noqa: SIM115 -- closed explicitly in the finally block below

            def _write(text: str) -> None:
                encoded = text.encode("utf-8")
                fh.write(encoded)

            return fh, _write

        main_path = os.path.join(out_dir, "main.pyx")
        file_paths.append(main_path)
        handles = []
        try:
            main_fh, main_write = _open_writer(main_path)
            handles.append(main_fh)

            if n_workers == 0:
                small_sections = [
                    self._gen_header,
                    self._gen_constants,
                    self._gen_struct,
                    self._gen_wmask,
                    self._gen_wide_primitives,
                    self._gen_wide_adapters,
                    self._gen_wide_mem_helpers,
                    self._gen_user_functions,
                ]
                for gen_fn in small_sections:
                    main_write(gen_fn())
                    main_write("\n\n")
                self._gen_process_functions_to(main_write)
                for gen_fn in (self._gen_delta_loop, self._gen_compiled_sim):
                    main_write("\n\n")
                    main_write(gen_fn())
                main_write("\n")
                for handle in handles:
                    handle.close()
                return file_paths, finalize_sources(file_paths)

            # Split path: shared header + N worker files.
            header_path = os.path.join(out_dir, "shared.h")
            with open(header_path, "wb") as hfh:
                hfh.write(self._gen_struct_extern_c().encode("utf-8"))
            # finalize_sources hashes the header along with the finalized workers.
            worker_paths = [os.path.join(out_dir, f"worker{w}.pyx") for w in range(n_workers)]
            file_paths.extend(worker_paths)
            file_paths.append(header_path)
            worker_writers = []
            for wp in worker_paths:
                wfh, wwrite = _open_writer(wp)
                handles.append(wfh)
                worker_writers.append(wwrite)

            # Main needs the FULL `_gen_constants()` (its O(n_sigs) part --
            # `_gen_constants_signal_names` -- feeds `_gen_compiled_sim`'s
            # `__init__`, main-file-only); workers only need the small,
            # O(1)-in-signal-count `_gen_constants_core` subset actually
            # referenced from a process function body or a shared helper
            # function -- see `_gen_constants_core`'s docstring for why
            # this split matters (duplicating the FULL constants block
            # into every worker made an early version of this feature
            # slower overall than not splitting at all).
            header_text = self._gen_header()
            struct_extern_text = self._gen_struct_extern("shared.h")
            wmask_text = self._gen_wmask()
            wide_primitives_text = self._gen_wide_primitives()
            wide_adapters_text = self._gen_wide_adapters()
            wide_mem_helpers_text = self._gen_wide_mem_helpers()
            user_functions_text = self._gen_user_functions()

            main_preamble = "\n\n".join(
                [
                    header_text,
                    self._gen_constants(),
                    struct_extern_text,
                    wmask_text,
                    wide_primitives_text,
                    wide_adapters_text,
                    wide_mem_helpers_text,
                    user_functions_text,
                ]
            )
            main_write(main_preamble + "\n\n")

            worker_preamble = "\n\n".join(
                [
                    header_text,
                    self._gen_constants_core(),
                    struct_extern_text,
                    wmask_text,
                    wide_primitives_text,
                    wide_adapters_text,
                    wide_mem_helpers_text,
                    user_functions_text,
                ]
            )
            for wwrite in worker_writers:
                wwrite(worker_preamble + "\n\n")

            # Precompute the routing table (function key -> worker index)
            # up front, in the exact same order `_gen_process_functions_to`
            # iterates, so main's extern declarations can be emitted BEFORE
            # that call (Cython requires declarations before use) while
            # `route_fn` (called DURING that same iteration) makes the
            # identical assignment by simply replaying the same counter.
            def _iter_keys():
                for i in range(n_cont):
                    yield ("cont", i, False)
                for i in range(n_combo):
                    yield ("combo", i, False)
                for i in range(n_seq):
                    yield ("seq", i, True)

            routing: dict[tuple[str, int], int] = {}
            protos_by_worker: list[list[str]] = [[] for _ in range(n_workers)]
            for idx, (prefix, i, use_sv) in enumerate(_iter_keys()):
                w = idx % n_workers
                routing[(prefix, i)] = w
                proto = (
                    f"void {prefix}_{i}(SimCtx *c, long long *sv, long long *sm) noexcept nogil"
                    if use_sv
                    else f"void {prefix}_{i}(SimCtx *c) noexcept nogil"
                )
                protos_by_worker[w].append(proto)

            for w in range(n_workers):
                if not protos_by_worker[w]:
                    continue
                main_write(f'cdef extern from "worker{w}.h":\n')
                for proto in protos_by_worker[w]:
                    main_write(f"    {proto}\n")
                main_write("\n")
            main_write(self._gen_worker_module_init(n_workers))

            def route_fn(prefix: str, i: int):
                w = routing[(prefix, i)]
                return worker_writers[w], True

            self._gen_process_functions_to(main_write, route_fn=route_fn)

            # Worker PyInit functions are not executed when their C objects are
            # linked into one extension. Initialize shared pointers explicitly
            # through public worker entry points called from the main module.
            for initializer, prefix, index in self._shared_initializers:
                worker = routing[(prefix, index)]
                main_write(f'\ncdef extern from "worker{worker}.h":\n    void {initializer}() noexcept nogil\n')

            for gen_fn in (self._gen_delta_loop, self._gen_compiled_sim):
                main_write("\n\n")
                main_write(gen_fn())
            main_write("\n")

            for wwrite in worker_writers:
                wwrite("\n")

        finally:
            for fh in handles:
                fh.close()
        return file_paths, finalize_sources(file_paths)

    @staticmethod
    def _gen_worker_module_init(n_workers: int) -> str:
        """Main-file code that initializes each split worker's Cython module state.

        A worker is linked into the main extension rather than imported, so
        its module initialization never ran, and its module state stayed
        NULL. That includes the cached Python constants (`0`, `1`, `64`) of
        any code that falls back to Python integers, such as a wide `?:` with
        a `'0` fill, and its first `Py_INCREF` of one segfaulted while the
        design loaded (`axis_pix_correction2` with VERIFORGE_COMPILE_SPLIT=1,
        2026-11-07). This creates and executes each worker's module from its
        `PyInit_` definition, once, when the main module is imported.
        """
        # (Parenthesized: a worker's own header wraps `PyInit_workerN()` in a
        # function-like macro, a deprecation warning against direct calls.)
        protos = "\n".join(f"PyMODINIT_FUNC (PyInit_worker{w})(void);" for w in range(n_workers))
        calls = "\n".join(
            f'    if (__vf_exec_worker(PyInit_worker{w}, "worker{w}") < 0) return -1;' for w in range(n_workers)
        )
        return f'''cdef extern from *:
    """
{protos}

static int __vf_exec_worker(PyObject *(*init)(void), const char *name) {{
    PyObject *def = init();
    PyObject *machinery, *spec, *module;
    int status;
    if (def == NULL) return -1;
    if (!PyObject_TypeCheck(def, &PyModuleDef_Type)) return 0;  /* (single-phase: init ran) */
    machinery = PyImport_ImportModule("importlib.machinery");
    if (machinery == NULL) return -1;
    spec = PyObject_CallMethod(machinery, "ModuleSpec", "sO", name, Py_None);
    Py_DECREF(machinery);
    if (spec == NULL) return -1;
    module = PyModule_FromDefAndSpec((PyModuleDef *)def, spec);
    Py_DECREF(spec);
    if (module == NULL) return -1;
    status = PyModule_ExecDef(module, (PyModuleDef *)def);
    /* (The module is kept for the life of the process: its state is.) */
    return status;
}}

static int __vf_workers_ready = 0;

static int __vf_init_workers(void) {{
    if (__vf_workers_ready) return 0;
{calls}
    __vf_workers_ready = 1;
    return 0;
}}
    """
    int __vf_init_workers() except -1

__vf_init_workers()

'''

    def _register_signal(self, name: str, width: int, signed: bool = False) -> int:
        if name in self._signal_map:
            return self._signal_map[name]
        sid = self._n_sigs
        self._n_sigs += 1
        self._signal_map[name] = sid
        self._signal_names.append(name)
        self._signal_widths.append(width)
        self._signal_signed.append(signed)
        return sid

    def _register_memory(
        self, name: str, elem_width: int, depth: int, dims: list[tuple[int, int, int, int]] | None = None
    ) -> int:
        """Register a memory array, returning its memory id."""
        mid = self._n_mems
        self._n_mems += 1
        self._mem_map[name] = mid
        self._mem_info.append((elem_width, depth))
        self._mem_layouts.append(dims or [(0, 1, depth, 1)])
        # Synthetic 1-bit marker signal for dirty tracking
        marker_sid = self._register_signal(f"__mem_{mid}_wr", 1)
        self._mem_marker_sigs.append(marker_sid)
        return mid

    def _eval_initial_value(self, expr, width: int) -> tuple[int, int] | None:
        """Statically evaluate an initial_value expression. Returns (val, mask) or None."""
        if expr is None:
            return None
        try:
            wmask = (1 << width) - 1
            if isinstance(expr, Literal):
                if expr.is_x or expr.is_z:
                    # Per-bit: `reg [11:0] r = 8'b1x;` is x only in bit 0.
                    try:
                        v = Value.from_verilog(expr.original_text or str(expr.value))
                        if Value.is_unsized_xz_literal(expr.original_text):
                            v = v.xz_fill_to(width)
                        return (v.val & wmask, v.mask & wmask)
                    except (ValueError, TypeError):
                        # (`'z`: every bit -- it had only 32.)
                        bits = width if Value.is_unsized_xz_literal(expr.original_text) else (expr.width or 32)
                        m = ((1 << bits) - 1) & wmask
                        return (m if expr.is_z else 0, m)
                if isinstance(expr.value, (int, float)):
                    return (int(expr.value) & wmask, 0)
                if isinstance(expr.value, str):
                    try:
                        text = expr.original_text or expr.value
                        v = Value.from_verilog(text)
                        return (v.val & wmask, v.mask & wmask)
                    except (ValueError, TypeError):
                        return (0, wmask)
            if isinstance(expr, UnaryOp):
                # Unary ~ and - have subtle width semantics: the operand is
                # self-determined to its own width (IEEE 1364-2005 §5.4.1).
                # For UNSIZED integer literals (width=None), Verilog treats
                # them as 32-bit, so -1 → 0xFFFFFFFF, then truncated to the
                # target width. We can evaluate that statically.
                # For SIZED literals (width != None), the self-determined width
                # differs from the context, so those go to the reference
                # evaluator below (deferring them to runtime used to leave
                # e.g. `reg signed [7:0] s = -8'sd5;` x).
                if (
                    width <= 32  # wider: sign-extends (an unsized literal is signed) -- reference evaluator below
                    and expr.op in ("-", "~")
                    and isinstance(expr.operand, Literal)
                    and not expr.operand.is_x
                    and not expr.operand.is_z
                    and expr.operand.width is None
                    and isinstance(expr.operand.value, (int, float))
                ):
                    inner = int(expr.operand.value) & 0xFFFFFFFF
                    if expr.op == "-":
                        result = (-inner) & 0xFFFFFFFF
                    else:
                        result = (~inner) & 0xFFFFFFFF
                    return (result & wmask, 0)
            if isinstance(expr, BinaryOp):
                left = self._eval_initial_value(expr.left, width)
                right = self._eval_initial_value(expr.right, width)
                if left is not None and left[1] == 0 and right is not None and right[1] == 0:
                    if expr.op == "+":
                        return ((left[0] + right[0]) & wmask, 0)
                    if expr.op == "-":
                        return ((left[0] - right[0]) & wmask, 0)
        except Exception:
            pass
        # Anything else (e.g. a concatenation): the reference evaluator.
        value = evaluate_constant(expr, width, self._param_env)
        return (value.val, value.mask) if value is not None else None

    def _register_signals(self, module: Module) -> None:
        """Register all signals from the module (same order as VM compiler)."""
        from ..elaborate import _build_param_env  # noqa: PLC0415

        param_env = _build_param_env(module)
        self._param_env = param_env  # initializers may use parameters

        for net in module.nets:
            senv = _scoped_env(net.name, param_env)
            w = _range_width(net.width, senv)
            lsb = 0
            if net.width is not None:
                lsb_val = _const_int(net.width.lsb, senv)
                if lsb_val is not None:
                    lsb = lsb_val
            if net.dimensions:
                if lsb != 0:
                    self._memory_bases[net.name] = lsb
                elem_width, depth, dims = _memory_shape_layout(net.dimensions, w, senv, net.packed_dim_count)
                mid = self._register_memory(net.name, elem_width, depth, dims)
                if starts_floating(net):
                    self._mem_floating.add(mid)  # starts at z, see _gen_sections
            else:
                if lsb != 0:
                    self._signal_bases[net.name] = lsb
                sid = self._register_signal(net.name, w, signed=net.signed)
                if hasattr(net, "initial_value") and net.initial_value is not None:
                    iv = self._eval_initial_value(net.initial_value, w)
                    if iv is not None:
                        self._var_init[sid] = iv

        for var in module.variables:
            senv = _scoped_env(var.name, param_env)
            w = _var_width(var, senv)
            lsb = 0
            if var.width is not None:
                lsb_val = _const_int(var.width.lsb, senv)
                if lsb_val is not None:
                    lsb = lsb_val
            if var.dimensions:
                if lsb != 0:
                    self._memory_bases[var.name] = lsb
                elem_width, depth, dims = _memory_shape_layout(var.dimensions, w, senv, var.packed_dim_count)
                mid = self._register_memory(var.name, elem_width, depth, dims)
                if starts_floating(var):
                    self._mem_floating.add(mid)  # starts at z, see _gen_sections
                if is_two_state(var):
                    self._mem_two_state.add(mid)  # starts at 0, see _gen_sections
            else:
                if lsb != 0:
                    self._signal_bases[var.name] = lsb
                # (`integer`s used to be stored unmasked at 64 bits, so
                # `i = 33'h1_0000_0005` kept bit 32 and `i + j` carried it.)
                sid = self._register_signal(var.name, w, signed=var.signed)
                if var.initial_value is not None:
                    iv = self._eval_initial_value(var.initial_value, w)
                    if iv is not None:
                        self._var_init[sid] = iv

        for port in module.ports:
            senv = _scoped_env(port.name, param_env)
            w = _range_width(port.width, senv)
            lsb = 0
            if port.width is not None:
                lsb_val = _const_int(port.width.lsb, senv)
                if lsb_val is not None:
                    lsb = lsb_val
            if port.name not in self._signal_map:
                if getattr(port, "dimensions", None):
                    if lsb != 0:
                        self._memory_bases[port.name] = lsb
                    elem_width, depth, dims = _memory_shape_layout(port.dimensions, w, senv, port.packed_dim_count)
                    self._register_memory(port.name, elem_width, depth, dims)
                else:
                    if lsb != 0:
                        self._signal_bases[port.name] = lsb
                    sid = self._register_signal(port.name, w, signed=port.signed)
                    # ANSI inline initializer (`output reg foo = 1;`) --
                    # applies to output/inout ports the same way an
                    # initial_value applies to a net/var above. Input
                    # ports carrying a default_value are the unrelated
                    # SV "unconnected instance port" fallback feature,
                    # which real hardware can't apply to an externally-
                    # driven signal -- deliberately excluded, matching
                    # `check_input_port_init`'s warning for that case.
                    if port.direction != PortDirection.INPUT and port.default_value is not None:
                        iv = self._eval_initial_value(port.default_value, w)
                        if iv is not None:
                            self._var_init[sid] = iv

        # Register parameters as constant-valued signals
        self._register_parameters(module)

        # Register enum member constants from typedefs
        self._register_enum_constants(module)

        # Register struct type information for field access
        self._register_struct_types(module)

    def _register_parameters(self, module: Module) -> None:
        """Register parameters as signals initialized to their constant values."""
        from veriforge.sim.elaborate import (  # noqa: PLC0415
            _build_param_env,
            parameter_signal_width,
            x_parameter_values,
        )

        param_env = _build_param_env(module)
        self._param_env = param_env
        for p in module.parameters:
            if p.name in param_env and p.name not in self._signal_map:
                val = param_env[p.name]
                if isinstance(val, str):
                    # Byte-pack string parameters (e.g. RESET_STRATEGY="MINI")
                    int_val = 0
                    for ch in val:
                        int_val = (int_val << 8) | ord(ch)
                    width = parameter_signal_width(p, param_env, val)
                    sid = self._register_signal(p.name, width, signed=p.signed)
                    self._param_init[sid] = int_val & ((1 << width) - 1)
                elif isinstance(val, int):
                    width = parameter_signal_width(p, param_env, val)
                    sid = self._register_signal(p.name, width, signed=p.signed)
                    self._param_init[sid] = val & ((1 << width) - 1)
        signed = {p.name for p in module.parameters if p.signed}
        for name, value in x_parameter_values(module, param_env).items():  # (x or z bits)
            if value.zbits:
                self._z_params.add(name)
            if name not in self._signal_map:
                sid = self._register_signal(name, value.width, signed=name in signed)
                self._var_init[sid] = (value.val, value.mask)  # (not `_param_init`: those are 2-state constants)

    def _register_enum_constants(self, module: Module) -> None:
        """Register enum member constants from typedefs as signals."""
        from veriforge.sim.elaborate import _build_enum_env, signed_enum_members  # noqa: PLC0415

        enum_env = _build_enum_env(module)
        signed_members = signed_enum_members(module)
        for name, (val, width) in enum_env.items():
            if name not in self._signal_map:
                sid = self._register_signal(name, width, signed=name in signed_members)
                mask = (1 << width) - 1
                self._param_init[sid] = val & mask

    def _register_struct_types(self, module: Module) -> None:
        """Register struct type information for field access resolution."""
        from veriforge.sim.elaborate import _build_struct_env  # noqa: PLC0415

        _type_map, struct_signal_map = _build_struct_env(module)
        self._struct_signal_types.update(struct_signal_map)
        self._struct_type_map.update(_type_map)

    def _register_func_task_signals(self, module: Module) -> None:
        """Register local signals for user-defined function/task ports."""
        from veriforge.model.functions import FunctionDecl, TaskDecl

        for func in module.functions:
            func: FunctionDecl
            prefix = f"__func_{func.name}"
            senv = _scoped_env(prefix, self._param_env)
            # Return width
            ret_width = unranged_return_width(func.return_kind) if func.return_range is None else 32
            if func.return_range is not None:
                rw = _range_width(func.return_range, senv)
                if rw > 0:
                    ret_width = rw
            # With signedness (signed ports/locals used to read as unsigned
            # inside the body, on every engine).
            self._register_signal(f"{prefix}.{func.name}", ret_width, bool(func.signed))
            for port in func.ports:
                local_name = f"{prefix}.{port.name}"
                self._register_signal(local_name, _range_width(port.width, senv), bool(port.signed))
                type_name = getattr(port, "data_type", None)
                if type_name:
                    bare = type_name.rsplit("::", 1)[-1] if "::" in type_name else type_name
                    layout = self._struct_type_map.get(bare)
                    if layout is not None:
                        self._struct_signal_types[local_name] = layout
            for local_var in func.locals:
                local_name = f"{prefix}.{local_var.name}"
                local_signed = bool(local_var.signed)  # defaults by kind (`integer` signed)
                self._register_signal(local_name, _var_width(local_var, senv), local_signed)
                type_name = getattr(local_var, "type_name", None)
                if type_name:
                    bare = type_name.rsplit("::", 1)[-1] if "::" in type_name else type_name
                    layout = self._struct_type_map.get(bare)
                    if layout is not None:
                        self._struct_signal_types[local_name] = layout

        for task in module.tasks:
            task: TaskDecl
            prefix = f"__task_{task.name}"
            senv = _scoped_env(prefix, self._param_env)
            for port in task.ports:
                self._register_signal(f"{prefix}.{port.name}", _range_width(port.width, senv), bool(port.signed))


def _function_reach(functions: list) -> dict[str, set[str]]:
    """function name -> the user functions its body can call, transitively
    (a recursive function reaches itself)."""
    names = {f.name for f in functions}
    direct = {
        f.name: {c.name for c in (f.body.find(FunctionCall) if f.body is not None else ()) if c.name in names}
        for f in functions
    }
    reach: dict[str, set[str]] = {}
    for name, callees in direct.items():
        seen: set[str] = set()
        todo = list(callees)
        while todo:
            callee = todo.pop()
            if callee not in seen:
                seen.add(callee)
                todo.extend(direct.get(callee, ()))
        reach[name] = seen
    return reach
