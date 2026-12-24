"""VM-aware event-driven simulation scheduler.

Mirrors the reference ``Scheduler`` but uses compiled bytecode processes
and the ``Interpreter`` for execution instead of tree-walking
``ExpressionEvaluator`` / ``StatementExecutor``.

Implements the same IEEE 1364-2005 scheduling regions:
  1. Active region  — execute compiled processes
  2. NBA region     — apply scheduled non-blocking updates
  3. Delta check    — if any signal changed → repeat Active region
  4. Advance time   — move to next queued event
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from veriforge.model.base import VerilogNode
from veriforge.model.behavioral import SensitivityType
from veriforge.model.expressions import Expression, FunctionCall, Identifier, Literal, StringLiteral
from veriforge.model.statements import Statement, SystemTaskCall, TaskEnable

from ..evaluator import EvalContext, ExpressionEvaluator
from ..severity import DisplayLog
from ..event_queue import (
    CoroutineMixin,
    EventQueueMixin,
    SignalDictBase,
    TimedEvent,
    edge_matches,
    reference_always_body,
    timed_always_body,
)
from ..executor import StatementExecutor, StopExecution
from ..scheduler import constant_driven_signals, init_declaration_info
from ...semantics import calls_user_function, starts_with_event_control
from ..trace import flush_dump, start_dump
from ..value import Value
from ..sv_functions import event_net_expressions
from .compiler import Compiler, CompiledProcess, ProcessType
from .interpreter import Interpreter, StopSimulation, _format_display
from .opcodes import max_stack_depth
from .propagation import plan_continuous_order

# Try to import the Cython fast interpreter
try:
    from ._interp_fast import cy_execute_batch, CyStopSimulation as _CyStop, CyContext as _CyContext

    # Guard against stale .pyd compiled before setup_wide / other required
    # methods were added.  When the Cython extension is out-of-date the scheduler
    # falls back to pure Python rather than crashing mid-simulation.
    _required_cy_methods = ("setup_wide", "setup_memory")
    _missing = [m for m in _required_cy_methods if not hasattr(_CyContext, m)]
    if _missing:
        import warnings as _warnings

        _warnings.warn(
            f"veriforge.sim.vm._interp_fast is stale (missing: "
            f"{', '.join(_missing)}).  Rebuild with: "
            f"uv sync --reinstall-package veriforge",
            RuntimeWarning,
            stacklevel=2,
        )
        raise ImportError("stale _interp_fast — missing required CyContext methods")

    _HAS_CYTHON = True
except ImportError:
    _HAS_CYTHON = False
    _CyStop = None

# Opt-out: the Cython VM currently has known divergences from the pure-Python
# interpreter (see notes/simulator_engines.md).  Setting this env var forces
# the pure-Python path even when the extension is built.
from veriforge._env import get_env

if get_env("DISABLE_CYTHON_VM") == "1":
    _HAS_CYTHON = False

# vm-fast's evaluation stack (DEF STACK_MAX = 256 in _interp_fast.pyx), less
# a few slots of headroom.
_VM_FAST_STACK_SLOTS = 252

if TYPE_CHECKING:
    from collections.abc import Callable

    from veriforge.model.design import Module


def _identifier_from_name(name: str) -> Identifier:
    parts = name.split(".")
    if len(parts) == 1:
        return Identifier(name)
    return Identifier(name=parts[-1], hierarchy=parts[:-1])


class _CoroutineSignalNames(set[str]):
    """Targeted signal set carrying a conservative memory-sync decision."""

    __slots__ = ("skip_memory_sync",)

    def __init__(self, names: set[str], *, skip_memory_sync: bool) -> None:
        super().__init__(names)
        self.skip_memory_sync = skip_memory_sync


class VMScheduler(EventQueueMixin, CoroutineMixin):  # cm:6d8a2f
    """Event-driven scheduler using the bytecode VM.

    Provides the same interface as the reference ``Scheduler`` so it can
    be used as a drop-in replacement in ``Simulator``.

    Attributes:
        time:           Current simulation time.
        compiler:       The bytecode compiler (holds signal layout + compiled processes).
        interpreter:    The bytecode interpreter.
        display_output: Collected $display output.
        delta_limit:    Maximum delta cycles per time step.
    """

    __slots__ = (
        "_always_timing_coroutines",
        "_batch_started",
        "_batch_stopped",
        "_bootstrapped",
        "_combo_boot_changed",
        "_combo_bootstrapped",
        "_combo_procs",
        "_const_c_mask",
        "_const_c_val",
        "_const_c_width",
        "_constant_driven",
        "_continuous_procs",
        "_coro_disabled",
        "_coro_sync_names",
        "_coro_waits",
        "_cy_ctx",
        "_event_nets",
        "_event_queue",
        "_event_seq",
        "_event_started",
        "_finish_requested",
        "_initial_coroutines",
        "_initial_dirty",
        "_initial_procs",
        "_monitor_active",
        "_monitor_prev_vals",
        "_on_time_step",
        "_own_changes",
        "_pending_drives",
        "_pre_initial",
        "_prev_sig_mask",
        "_prev_sig_val",
        "_proc_idx",
        "_ref_ctx",
        "_ref_evaluator",
        "_ref_executor",
        "_reverse_sig_map",
        "_seq_procs",
        "_sig_to_combo",
        "_sig_to_cont",
        "_sig_to_procs",
        "_trace_hub",
        "_triggered_seq",
        "_use_cython",
        "compiler",
        "ctx",
        "delta_limit",
        "display_output",
        "interpreter",
        "memory_label",
        "real_signals",
        "time",
    )

    def __init__(self, *, delta_limit: int = 10_000, force_python: bool = False) -> None:
        self.time: int = 0
        self.compiler = Compiler()
        self.interpreter: Interpreter | None = None
        self.delta_limit = delta_limit
        self.display_output: DisplayLog = DisplayLog()  # severity events: sim/severity.py

        # Process categories (populated during elaborate)
        self._continuous_procs: list[CompiledProcess] = []
        # (Continuous assigns calling a user function: their operand sids,
        # and the operands' values at their last run -- see
        # `_impure_assign_unchanged`.)
        self._impure_assign_inputs: dict[int, tuple[int, ...]] = {}
        self._impure_assign_last: dict[int, tuple] = {}
        self._combo_procs: list[CompiledProcess] = []
        self._seq_procs: list[CompiledProcess] = []
        self._initial_procs: list[CompiledProcess] = []

        # Signal → processes sensitive to it (all types)
        self._sig_to_procs: dict[int, list[CompiledProcess]] = {}
        # Inverted indices for fast dirty lookup (populated during elaborate)
        self._sig_to_cont: dict[int, list[CompiledProcess]] = {}
        self._sig_to_combo: dict[int, list[CompiledProcess]] = {}

        # Event queue
        self._event_queue: list[TimedEvent] = []
        self._event_seq: int = 0

        # Edge detection state
        self._prev_sig_val: list[int] = []
        self._prev_sig_mask: list[int] = []
        self._triggered_seq: set[int] = set()
        self._pending_drives: set[int] = set()
        self._constant_driven: list[int] = []  # (`constant_driven_signals`: woken at bootstrap)
        self._pre_initial: tuple[list[int], list[int]] | None = None  # see _fire_initial_edges
        self._initial_dirty: set[int] = set()
        self._combo_boot_changed: set[int] = set()  # (see `_fire_initial_edges`)

        # Optional callback fired after each time step completes
        self._on_time_step: Callable[[VMScheduler], None] | None = None
        self._trace_hub = None  # trace.TraceHub, created by the first trace session
        # Simulator's slot -> declared-address name for memory elements, for traces.
        self.memory_label: Callable[[str], str] | None = None
        self.real_signals: frozenset[str] = frozenset()  # (traces: sim/reals.py)
        # A process ran $finish this time step (see _run_process_list).
        self._finish_requested = False

        # $monitor state: (program, sensitivity_sigs) or None
        # The program is a mini-bytecoded program that produces one display line.
        # _monitor_prev_vals stores {sig_id: (val, mask)} for change detection.
        self._monitor_active: tuple[list, set[int]] | None = None
        self._monitor_prev_vals: dict[int, tuple[int, int]] = {}

        # EvalContext wrapper for external signal access (testbench API)
        self.ctx: _VMEvalContext | None = None

        # Cython fast path
        self._use_cython: bool = _HAS_CYTHON and not force_python
        self._const_c_val: list[int] = []
        self._const_c_mask: list[int] = []
        self._const_c_width: list[int] = []
        self._cy_ctx = None
        self._proc_idx: dict[int, int] = {}

        # Fallback for initial blocks with timing controls
        self._ref_evaluator: ExpressionEvaluator | None = None
        self._ref_executor: StatementExecutor | None = None
        self._ref_ctx: EvalContext | None = None
        self._event_nets: dict[str, Expression] = {}
        self._initial_coroutines: dict[int, object] = {}
        self._coro_waits: dict[tuple[str, int], tuple[dict, dict]] = {}
        self._coro_disabled: dict[tuple[str, int], str] = {}
        self._always_timing_coroutines: dict[int, object] = {}
        # Coroutine sync optimization: proc_id → signal names, or None for full sync
        self._coro_sync_names: dict[int, set[str] | None] = {}
        # Reverse signal map: sid → name (built during elaborate)
        self._reverse_sig_map: dict[int, str] = {}

        # Guard: prevent re-executing initial blocks on subsequent run() calls
        self._bootstrapped: bool = False
        self._batch_started = False
        self._batch_stopped = False
        self._event_started = False
        # Guard: run settle()'s one-time combinational-always bootstrap
        # (see settle()'s own comment) only once.
        self._combo_bootstrapped: bool = False
        self._own_changes: dict[int, int] = {}  # see _run_process_list

    # ── Elaboration ──────────────────────────────────────────────

    def elaborate(self, module: Module) -> None:
        """Compile the module and set up the scheduler."""
        # Compile all processes
        self.compiler.compile_module(module)
        signal_map = self.compiler.signal_map
        self._constant_driven = [signal_map[n] for n in constant_driven_signals(module) if n in signal_map]

        # Create interpreter with signal storage from compiler
        self.interpreter = Interpreter(
            self.compiler.sig_val,
            self.compiler.sig_mask,
            self.compiler.sig_width,
            self.compiler.const_pool,
        )

        # Wire memory arrays into interpreter
        if self.compiler.mem_count > 0:
            self.interpreter.mem_val = self.compiler.mem_val
            self.interpreter.mem_mask = self.compiler.mem_mask
            self.interpreter.mem_info = self.compiler.mem_info

        # Wire $readmemh/$readmemb task table
        if self.compiler.readmem_tasks:
            self.interpreter.readmem_tasks = self.compiler.readmem_tasks

        # Wire $fopen task table
        if self.compiler.fopen_tasks:
            self.interpreter.fopen_tasks = self.compiler.fopen_tasks

        # Wire $display/$monitor format string table
        if self.compiler.display_formats:
            self.interpreter.display_formats = self.compiler.display_formats

        # Categorize processes
        for proc in self.compiler.processes:
            if proc.process_type == ProcessType.CONTINUOUS:
                self._continuous_procs.append(proc)
                rhs = getattr(proc.source_block, "rhs", None)
                if rhs is not None and calls_user_function(rhs):
                    self._impure_assign_inputs[id(proc)] = tuple(sorted(proc.sensitivity))
            elif proc.process_type == ProcessType.COMBINATIONAL:
                if proc.has_timing:
                    pass  # Can't have timing in combo — skip (shouldn't happen)
                else:
                    self._combo_procs.append(proc)
            elif proc.process_type == ProcessType.SEQUENTIAL:
                if proc.has_timing:
                    pass  # Will be handled by reference executor at t=0
                else:
                    self._seq_procs.append(proc)
            elif proc.process_type == ProcessType.INITIAL:
                self._initial_procs.append(proc)

            # Build sensitivity index
            for sid in proc.sensitivity:
                if sid not in self._sig_to_procs:
                    self._sig_to_procs[sid] = []
                self._sig_to_procs[sid].append(proc)

        # Build inverted indices for continuous and combo processes
        for proc in self._continuous_procs:
            for sid in proc.sensitivity:
                if sid not in self._sig_to_cont:
                    self._sig_to_cont[sid] = []
                self._sig_to_cont[sid].append(proc)
        for proc in self._combo_procs:
            for sid in proc.sensitivity:
                if sid not in self._sig_to_combo:
                    self._sig_to_combo[sid] = []
                self._sig_to_combo[sid].append(proc)

        # Memory elements >64 bits wide need a wide-memory pool (not yet implemented);
        # fall back to the pure-Python interpreter for such designs.
        if self._use_cython and self.compiler.exceeds_fast_width:
            # A value wider than vm-fast's fixed wide slots (512 bits): the
            # Cython path computed it wrong; the Python interpreter doesn't.
            self._use_cython = False
        if self._use_cython and self.compiler.mem_count > 0:
            if any(info[0] > 64 for info in self.compiler.mem_info):  # noqa: PLR2004
                self._use_cython = False
        if self._use_cython:
            # A program deeper than vm-fast's fixed evaluation stack (e.g. a
            # 300-part concatenation) overran it: wrong values or a crash.
            programs = [p.program for p in self.compiler.processes]
            programs += [prog for prog, _sigs in self.compiler.monitor_programs]
            if any(max_stack_depth(prog) > _VM_FAST_STACK_SLOTS for prog in programs):
                self._use_cython = False

        # Pre-extract constant pool for Cython fast path
        if self._use_cython:
            self._const_c_val = [c.val for c in self.compiler.const_pool]
            self._const_c_mask = [c.mask for c in self.compiler.const_pool]
            self._const_c_width = [c.width for c in self.compiler.const_pool]

            # Compute narrow/wide split: signals/constants >64 bits get a separate
            # unsigned-word pool to avoid <long long> overflow in CyContext.setup().
            _WIDE_WORDS = 8  # must match DEF WIDE_WORDS in _interp_fast.pyx
            _MASK64 = 0xFFFF_FFFF_FFFF_FFFF
            _SIGN64 = 1 << 63

            def _to_ll(x: int) -> int:
                """Convert Python int to signed-64-bit range (two's complement)."""
                x &= _MASK64
                return x - (1 << 64) if x >= _SIGN64 else x

            narrow_sig_val: list[int] = []
            narrow_sig_mask: list[int] = []
            wide_sig_off: list[int] = []
            wide_sig_vw: list[int] = []
            wide_sig_mw: list[int] = []
            _next_sig_word = 0
            for _i, _w in enumerate(self.compiler.sig_width):
                if _w > 64:
                    wide_sig_off.append(_next_sig_word)
                    _v, _m = self.compiler.sig_val[_i], self.compiler.sig_mask[_i]
                    for _wrd in range(_WIDE_WORDS):
                        wide_sig_vw.append(int(_v >> (64 * _wrd)) & _MASK64)
                        wide_sig_mw.append(int(_m >> (64 * _wrd)) & _MASK64)
                    _next_sig_word += _WIDE_WORDS
                    narrow_sig_val.append(0)
                    narrow_sig_mask.append(0)
                else:
                    wide_sig_off.append(-1)
                    narrow_sig_val.append(_to_ll(self.compiler.sig_val[_i]))
                    narrow_sig_mask.append(_to_ll(self.compiler.sig_mask[_i]))

            narrow_const_val: list[int] = []
            narrow_const_mask: list[int] = []
            wide_const_off: list[int] = []
            wide_const_vw: list[int] = []
            wide_const_mw: list[int] = []
            _next_const_word = 0
            for _c in self.compiler.const_pool:
                if _c.width > 64:
                    wide_const_off.append(_next_const_word)
                    _v, _m = _c.val, _c.mask
                    for _wrd in range(_WIDE_WORDS):
                        wide_const_vw.append(int(_v >> (64 * _wrd)) & _MASK64)
                        wide_const_mw.append(int(_m >> (64 * _wrd)) & _MASK64)
                    _next_const_word += _WIDE_WORDS
                    narrow_const_val.append(0)
                    narrow_const_mask.append(0)
                else:
                    wide_const_off.append(-1)
                    narrow_const_val.append(_to_ll(_c.val))
                    narrow_const_mask.append(_to_ll(_c.mask))

            # Build persistent CyContext (zero-allocation hot loop)
            programs = [p.program for p in self.compiler.processes]
            cy_ctx = _CyContext()
            cy_ctx.setup(
                narrow_sig_val,
                narrow_sig_mask,
                self.compiler.sig_width,
                narrow_const_val,
                narrow_const_mask,
                self._const_c_width,
                programs,
            )

            # Set up wide signal pool if any signals/constants exceed 64 bits
            if _next_sig_word > 0 or _next_const_word > 0:
                cy_ctx.setup_wide(
                    wide_sig_off,
                    wide_sig_vw,
                    wide_sig_mw,
                    wide_const_off,
                    wide_const_vw,
                    wide_const_mw,
                )

            # Set up memory arrays in CyContext (if any)
            if self.compiler.mem_count > 0:
                cy_ctx.setup_memory(
                    self.compiler.mem_val,
                    self.compiler.mem_mask,
                    self.compiler.mem_info,
                )

            self._cy_ctx = cy_ctx
            self._proc_idx = {id(p): i for i, p in enumerate(self.compiler.processes)}

            # Build delta-loop process tables in CyContext
            proc_types: list[int] = []
            for p in self.compiler.processes:
                if p.process_type == ProcessType.CONTINUOUS:
                    proc_types.append(0)
                elif p.process_type == ProcessType.COMBINATIONAL:
                    proc_types.append(4 if _runs_at_start(p) else 1)
                elif p.process_type == ProcessType.SEQUENTIAL:
                    proc_types.append(2)
                else:
                    proc_types.append(3)  # initial

            # Sensitivity CSR: sig → combo/seq proc indices (not continuous)
            sig_sens_lists: list[list[int]] = [[] for _ in range(len(self.compiler.sig_val))]
            for proc in self._combo_procs + self._seq_procs:
                pidx = self._proc_idx[id(proc)]
                for sid in proc.sensitivity:
                    sig_sens_lists[sid].append(pidx)

            # Continuous assign indices + per-proc sensitivity
            cont_idx_list = [self._proc_idx[id(p)] for p in self._continuous_procs]
            cont_sens_lists = [sorted(p.sensitivity) for p in self._continuous_procs]

            # Edge info: per-proc list of (sig_id, edge_type_int)
            proc_edge_lists: list[list[tuple[int, int]]] = [[] for _ in range(len(self.compiler.processes))]
            for proc in self._seq_procs:
                pidx = self._proc_idx[id(proc)]
                for sid, etype in proc.edge_signals.items():
                    # (`"edge"`, either: both -- see `event_queue.add_edge`.)
                    if etype in ("posedge", "edge"):
                        proc_edge_lists[pidx].append((sid, 0))
                    if etype in ("negedge", "edge"):
                        proc_edge_lists[pidx].append((sid, 1))

            cy_ctx.setup_processes(
                proc_types,
                sig_sens_lists,
                cont_idx_list,
                cont_sens_lists,
                proc_edge_lists,
            )
            if hasattr(cy_ctx, "setup_continuous_order"):
                cont_plan = plan_continuous_order(self.compiler.processes)
                if cont_plan is not None:
                    cy_ctx.setup_continuous_order(*cont_plan)

        # Create EvalContext wrapper for testbench signal access
        self.ctx = _VMEvalContext(self.compiler, self._cy_ctx)

        # Build reverse signal map for sync optimization
        self._reverse_sig_map = {sid: name for name, sid in self.compiler.signal_map.items()}

        # Set up reference executor for initial blocks with timing
        self._ref_evaluator = ExpressionEvaluator()
        self._ref_executor = StatementExecutor(self._ref_evaluator)
        self._ref_executor._function_map = {f.name: f for f in module.functions}
        self._ref_executor._task_map = {t.name: t for t in module.tasks}
        self._ref_ctx = EvalContext()
        self._event_nets = event_net_expressions(module)
        # (As the reference scheduler does: a call's signedness is its
        # function's declared return type. Without it every call read as
        # unsigned here -- `r = f(x)` of a `function signed [3:0]` (and a
        # signed `4'(x)`, a call too) zero-extended in a timed initial block.)
        self._ref_ctx._functions.update({f.name: f for f in module.functions})
        init_declaration_info(self._ref_ctx, module)
        from ..elaborate import _build_struct_env

        _type_map, struct_signal_map = _build_struct_env(module)
        self._ref_ctx._struct_type_map.update(_type_map)
        self._ref_ctx._struct_types.update(struct_signal_map)
        self._sync_ref_ctx()

        # Bootstrap: evaluate all continuous assigns until stable so that
        # zero-sensitivity assigns (e.g. constant literals in instance port
        # connections) are initialised before any settle() call.
        # settle() propagates only dirty signals and cannot trigger assigns
        # with empty sensitivity sets; without this they stay X forever in
        # step-based sims that never call run().
        self._settle_continuous_assigns()

        # NOTE: a matching "bootstrap combinational always blocks once at
        # elaborate() time" fix was attempted here and REVERTED -- see the
        # detailed note in `sim/scheduler.py`'s `elaborate()` (same fix,
        # same revert reason: it broke `test_forever_loop_cross`, a module
        # with a genuinely infinite combinational forever loop meant to be
        # triggered only later via explicit stimulus, by running it
        # unconditionally at elaborate() time instead). The gap that note
        # describes remains open here too.

        self._sync_ref_ctx()

    def _sync_ref_ctx(self, names: set[str] | None = None, *, sync_memory: bool = True) -> None:  # noqa: PLR0912
        """Sync reference EvalContext from VM signal storage.

        Args:
            names: If provided, only sync these signal names (optimization for
                   coroutines that touch few signals). If None, sync all.
        """
        if self._ref_ctx is None:
            return
        # $time in reference-executed code (initial blocks, timing
        # coroutines) reads the context's time; it used to stay 0.
        self._ref_ctx.time = self.time
        if self._ref_executor is not None:
            self._ref_executor.time = self.time
        sig_map = self.compiler.signal_map
        sig_width = self.compiler.sig_width
        ref_sigs = self._ref_ctx._signals
        if self._cy_ctx is not None:
            # Read from C arrays (authoritative when Cython delta loop is active)
            if names is not None:
                for name in names:
                    sid = sig_map.get(name)
                    if sid is not None:
                        v, m = self._cy_ctx.read_signal(sid)
                        ref_sigs[name] = Value.raw(v, sig_width[sid], m)
            else:
                for name, sid in sig_map.items():
                    v, m = self._cy_ctx.read_signal(sid)
                    ref_sigs[name] = Value.raw(v, sig_width[sid], m)
        else:
            sig_val = self.compiler.sig_val
            sig_mask = self.compiler.sig_mask
            if names is not None:
                for name in names:
                    sid = sig_map.get(name)
                    if sid is not None:
                        ref_sigs[name] = Value.raw(sig_val[sid], sig_width[sid], sig_mask[sid])
            else:
                for name, sid in sig_map.items():
                    ref_sigs[name] = Value.raw(sig_val[sid], sig_width[sid], sig_mask[sid])
        if sync_memory:
            self._sync_mem_to_ref()

    def _sync_from_ref_ctx(self, names: set[str] | None = None, *, sync_memory: bool = True) -> None:
        """Sync VM signal storage from reference EvalContext.

        Also marks signals that actually changed as dirty in the interpreter
        so that continuous assigns and edge detection work correctly.

        Args:
            names: If provided, only sync these signal names. If None, sync all.
        """
        if self._ref_ctx is None:
            return
        sig_map = self.compiler.signal_map
        sig_val = self.compiler.sig_val
        sig_mask = self.compiler.sig_mask
        ref_sigs = self._ref_ctx._signals
        dirty = self.interpreter.dirty if self.interpreter else None
        if names is not None:
            for name in names:
                v = ref_sigs.get(name)
                if v is not None:
                    sid = sig_map.get(name)
                    if sid is not None:
                        if sig_val[sid] != v.val or sig_mask[sid] != v.mask:
                            sig_val[sid] = v.val
                            sig_mask[sid] = v.mask
                            if dirty is not None:
                                dirty.add(sid)
        else:
            for name, sid in sig_map.items():
                v = ref_sigs.get(name)
                if v is not None:
                    if sig_val[sid] != v.val or sig_mask[sid] != v.mask:
                        sig_val[sid] = v.val
                        sig_mask[sid] = v.mask
                        if dirty is not None:
                            dirty.add(sid)
        if sync_memory:
            self._sync_mem_from_ref()

    def _sync_mem_to_ref(self) -> None:
        """Copy memory arrays from VM storage into the fallback EvalContext."""
        if self._ref_ctx is None or self.interpreter is None:
            return
        for name, mid in self.compiler.mem_map.items():
            elem_w, depth, base = self.compiler.mem_info[mid]
            mem_data: list[Value] = []
            if self._cy_ctx is not None:
                # Read from CyContext C arrays (authoritative, matches _sync_ref_ctx
                # which also reads from CyContext for signals). Without this, stale
                # Python mem lists cause _sync_mem_from_ref to revert CyContext
                # memories back to X after every coroutine sync.
                for addr in range(depth):
                    v, m = self._cy_ctx.read_mem(mid, addr)
                    mem_data.append(Value.raw(v, elem_w, m))
            else:
                for addr in range(depth):
                    flat = base + addr
                    mem_data.append(Value.raw(self.interpreter.mem_val[flat], elem_w, self.interpreter.mem_mask[flat]))
            self._ref_ctx._memories[name] = (mem_data, elem_w)
            self._ref_ctx._memory_names.add(name)

    def _sync_mem_from_ref(self) -> None:
        """Copy memory arrays from the fallback EvalContext back into VM storage."""
        if self._ref_ctx is None or self.interpreter is None:
            return
        dirty = self.interpreter.dirty
        for name, mid in self.compiler.mem_map.items():
            entry = self._ref_ctx._memories.get(name)
            if entry is None:
                continue
            mem_data, _elem_w = entry
            elem_w, depth, base = self.compiler.mem_info[mid]
            for addr, val in enumerate(mem_data[:depth]):
                flat = base + addr
                new_val = val.val & ((1 << elem_w) - 1)
                new_mask = val.mask & ((1 << elem_w) - 1)
                if self.interpreter.mem_val[flat] != new_val or self.interpreter.mem_mask[flat] != new_mask:
                    self.interpreter.mem_val[flat] = new_val
                    self.interpreter.mem_mask[flat] = new_mask
                    dirty.add(self.compiler.mem_marker_sigs[mid])

    # ── Main simulation loop ─────────────────────────────────────

    def ensure_bootstrapped(self) -> bool:
        """Execute initial blocks and register timed processes once; report a stop."""
        if not self._bootstrapped:
            # Drives before start-up are starting values, and so is their
            # continuous fan-out (port wiring: `u.rst_n = rst_n`): settled
            # before the baseline below, or `_fire_initial_edges` took the
            # port net's x->0 for an initial block's edge and fired every
            # submodule's `negedge rst_n` (reference doesn't).
            self._settle_starting_values()
            # (The state before them, for the edges they make -- see
            # `_fire_initial_edges`.)
            if self._cy_ctx is not None:
                self._pre_initial = self._cy_ctx.snapshot_signals()
            else:
                self._pre_initial = (list(self.compiler.sig_val), list(self.compiler.sig_mask))
            # Schedule always blocks with timing controls as reference coroutines.
            # These cannot be compiled to bytecode (e.g. "always #5 clk=~clk;").
            # An `always @(...)` before the initial blocks, so a block waiting
            # on `@(negedge clk)` sees an initial block's `clk = 0` (x->0) as it
            # does on reference (it started waiting after it, and missed it;
            # ivtest pr2029336); an `always #10 ...` after them, as on
            # reference and Icarus: its delay ends after an initial block's
            # `#10` (pr243).
            self._schedule_timed_always_blocks(event_controlled=True)

            # Execute initial blocks at t=0 BEFORE combo/continuous evaluation
            # so that memory arrays and signals are properly initialized.
            # (A `$finish` in one stops only that block: the others still run
            # and the t=0 step completes -- see `run()`.)
            for proc in self._initial_procs:
                if proc.has_timing:
                    # Route to reference executor for suspend/resume support
                    stopped = self._execute_initial_with_timing(proc)
                else:
                    stopped = self._execute_initial_direct(proc)
                if stopped:
                    self._finish_requested = True
                    self._batch_stopped = True

            # (What they changed that a snapshot doesn't show: memory writes,
            # as their marker signals -- see `_fire_initial_edges`.)
            if self._pre_initial is not None and self.interpreter is not None:
                self._initial_dirty = set(self.interpreter.dirty)
            # A nonblocking assignment of a timing-free initial block
            # (`initial q <= 0;`) waits for the event loop's NBA region, which
            # only runs for an event: it was never applied in a design with
            # no later event. An empty event at t=0 runs that region.
            if self.interpreter is not None and (self.interpreter.nba_queue or self.interpreter.nba_mem_queue):
                self._schedule_event(0, ("nba_flush",))
            self._schedule_timed_always_blocks(event_controlled=False)

            # Wire VCD callback if $dumpvars was executed in an initial block
            self._wire_vcd_from_ref()

            self._bootstrapped = True

        return self._batch_stopped

    def run(self, *, max_time: int = 1_000_000) -> None:
        """Run the simulation until completion or max_time."""
        interp = self.interpreter
        if interp is None:
            raise RuntimeError("Must call elaborate() before run()")

        if self._batch_started:
            raise ValueError("Cannot mix VM batch execution with run()/run_step(); use a new Simulator")
        self._event_started = True
        if self._bootstrapped and self._batch_stopped:
            return
        self.ensure_bootstrapped()

        # Drives since the last run(): through the ordinary trigger/delta loop
        # (they used to reach combinational blocks only because every run()
        # re-ran all of them). Before the first one, the bootstrap below sees
        # them -- as in reference, not as edges.
        if self._combo_bootstrapped and self._pending_drives:
            self.settle()

        # Before the first run(), the drives' continuous fan-out counts as
        # driven too. It goes first: after the full pass below a memory
        # element written by `assign src[1] = {hi, lo};` is already settled,
        # so `always @* dst[0] = src[1];` never woke (as in reference).
        boot_drives: set[int] = set()
        if not self._combo_bootstrapped and self._pending_drives:
            boot_drives = set(self._pending_drives)
            self._pending_drives.clear()
            self._propagate_continuous(boot_drives)

        # Bootstrap / re-bootstrap: execute all continuous assigns until stable.
        # This must run on every run() call so that external drive() changes
        # propagate through combinational logic.
        self._settle_continuous_assigns()

        # Combinational always blocks: once, on the first run()/settle() (they
        # used to re-run, with every continuous assign, to a fixpoint on every
        # run() call -- a block reading its own output re-ran on its own
        # change).
        if not self._combo_bootstrapped:
            self._combo_bootstrapped = True
            # (Drives before this first run() wake the combinational blocks
            # reading them -- not as edges, as before.)
            # Continuous-assign values wake their readers with the initial
            # blocks' changes, in `_fire_initial_edges` (as on reference): a
            # separate wake here ran `always @* $display(out, in);` twice at
            # t=0 for `assign out = in;` (ivtest stask_sens_null_arg).
            constant = self._constant_drives()
            if self._pre_initial is not None:
                self._initial_dirty |= constant
                constant = set()
            drives = boot_drives | self._pending_drives | constant
            self._pending_drives.clear()
            self._bootstrap_combos(drives)

        if self._pre_initial is not None:
            self._fire_initial_edges()

        # Activate any $monitor registered in initial blocks (snapshot after bootstrap)
        self._check_monitor_activation()

        # Clear bootstrap dirty set so the event loop sees only real event-driven
        # changes. Bootstrap assigns accumulate dirty signals during convergence
        # iterations; without this clear, the first time step's changed set would
        # include all wire signals resolved during bootstrap, inflating
        # run_delta_loop's initial changed set and breaking propagation chains.
        if self.interpreter:
            self.interpreter.dirty.clear()

        # Fire time-step callback at t=0 (after initial blocks + bootstrap)
        # so VCD recording captures the t=0 state.
        self._fire_time_step_callback()

        # (A coroutine's `@(...)`/`wait` the start-up changes fired.)
        self._coro_poll_waits(first=True)
        self._coro_postponed()

        # Run event loop. (After a `$finish` at t=0: only the rest of t=0.)
        self._run_event_loop(min(max_time, self.time) if self._finish_requested else max_time)
        if self._finish_requested:
            self._event_queue.clear()
            self._coro_postponed(final=True)

        if self._ref_executor is not None:
            flush_dump(self._ref_executor)

    def batch_run(
        self,
        cycles: int,
        clock_name: str,
        clock_period: int = 10,
        events: list[tuple[int, str, int]] | None = None,
    ) -> int:
        """Run complete clock cycles in the native VM, with no Python edge loop.

        Supports untimed HDL and one externally controlled 1-bit clock. Events
        are known integer scalar drives (at most 64 bits), relative to this call.
        A zero-cycle call is a no-op, including initialization. The clock ends
        low, and time advances by completed cycles * period unless HDL stops
        during a partial cycle, in which case time identifies that phase.
        """
        from array import array
        from operator import index

        cycles = index(cycles)
        clock_period = index(clock_period)
        if cycles < 0 or clock_period < 2:
            raise ValueError("batch_run requires cycles >= 0 and clock_period >= 2")
        if cycles > ((1 << 63) - 1 - self.time) // clock_period:
            raise OverflowError("Batch simulation time exceeds signed 64-bit range")
        cy = self._cy_ctx
        if cy is None or not hasattr(cy, "batch_run"):
            raise NotImplementedError(
                "VM batch execution requires the current native extension and a supported design; "
                "rebuild with: python setup_cython.py build_ext --inplace"
            )
        clk_sid = self.compiler.signal_map.get(clock_name)
        if clk_sid is None:
            raise ValueError(f"Unknown clock signal: {clock_name!r}")
        if self.compiler.sig_width[clk_sid] != 1:
            raise ValueError("VM batch execution requires a 1-bit clock")
        if self._on_time_step is not None:
            raise ValueError("VM batch execution does not support VCD or time-step callbacks; use run()")
        if self._event_queue or self._event_started:
            raise ValueError(
                "Cannot mix VM batch execution with queued events or run()/run_step(); use a new Simulator"
            )
        if any(proc.reference_only for proc in self.compiler.processes):
            raise ValueError(
                "VM batch execution does not support processes calling a system task the VM has no opcode for "
                "($monitor, $strobe, $sscanf, ...); use run()"
            )
        if any(proc.has_timing for proc in self.compiler.processes):
            raise ValueError("VM batch execution does not support timed HDL processes; use run()")

        ev_cycles, ev_sids, ev_vals = array("q"), array("i"), array("Q")
        previous = -1
        for cycle, name, value in events or ():
            cycle = index(cycle)
            if cycle < 0 or cycle >= cycles:
                raise ValueError(f"Batch event cycle {cycle} is outside [0, {cycles})")
            if cycle < previous:
                raise ValueError("Batch events must be sorted by cycle")
            previous = cycle
            sid = self.compiler.signal_map.get(name)
            if sid is None:
                raise ValueError(f"Unknown batch event signal {name!r}; memory-element events are not supported")
            if sid == clk_sid:
                raise ValueError("Batch events cannot drive the batch clock")
            width = self.compiler.sig_width[sid]
            if width > 64:
                raise ValueError("VM batch events support scalar signals up to 64 bits")
            ev_cycles.append(cycle)
            ev_sids.append(sid)
            ev_vals.append(index(value) & ((1 << width) - 1))

        if cycles == 0 or self._batch_stopped:
            return 0
        if not self._batch_started:
            self._snapshot_before_first_drive()
            cy.prepare_batch_clock(clk_sid)
            self._batch_started = True
            if self.ensure_bootstrapped():
                return 0
            # Initial writes (including memories) and pre-existing drives must
            # propagate before the first edge. Seed all signals only once.
            self._pending_drives.update(range(len(self.compiler.sig_val)))
        try:
            self.settle()
            if self._batch_stopped:
                return 0
            # Recover a clock driven high between batches with a real negedge.
            if cy.read_signal(clk_sid) != (0, 0):
                self.drive_signal(clock_name, 0)
                self.settle()
            if self._batch_stopped:
                return 0
            quiet_clock_fall = all(
                proc.process_type == ProcessType.SEQUENTIAL and proc.edge_signals.get(clk_sid) == "posedge"
                for proc in self.compiler.processes
                if clk_sid in proc.sensitivity or clk_sid in proc.edge_signals
            )
            completed, stopped, output = cy.batch_run(
                cycles, clk_sid, clock_period, ev_cycles, ev_sids, ev_vals, self.delta_limit, quiet_clock_fall
            )
            self._batch_stopped = stopped
            for time, display_events in output:
                self._record_cy_display(display_events, time)
            return completed
        except StopSimulation:
            self._batch_stopped = True
            return 0
        finally:
            self.time = cy.get_time()
            self.interpreter.time = self.time
            self.interpreter.dirty.clear()

    def _wire_vcd_from_ref(self) -> None:
        """Start the $dumpvars trace session, if an initial block requested
        one (see ``trace.start_dump``)."""
        if self._ref_executor is not None:
            start_dump(self, self._ref_executor)

    def _run_event_loop(self, max_time: int) -> None:  # noqa: PLR0912
        """Process the event queue until empty or max_time exceeded."""
        while self._event_queue:
            next_time = self._event_queue[0].time
            if next_time > max_time:
                break

            self.time = next_time
            self.interpreter.time = self.time
            if self._cy_ctx is not None:
                self._cy_ctx.set_time(self.time)

            # Snapshot signals for edge detection
            if self._cy_ctx is not None and self._cy_ctx._procs_setup:
                self._cy_ctx.take_snapshot()
                self._cy_ctx.reset_seq_fired()
            elif self._cy_ctx is not None:
                self._prev_sig_val, self._prev_sig_mask = self._cy_ctx.snapshot_signals()
            else:
                self._prev_sig_val = list(self.compiler.sig_val)
                self._prev_sig_mask = list(self.compiler.sig_mask)
            self._triggered_seq = set()

            # Pop all events at this time
            events = self._pop_events_at(next_time)

            # Execute events. (A `$finish` stops only its own process: the
            # step's other events, delta cycles and NBAs still run, and the
            # loop then stops -- see `_finish_requested`.)
            if self._coro_run_step_events(events, keep_nba=True):
                self._finish_requested = True
            stopped = self._run_deltas_from_events()

            # Re-fire $monitor if any monitored signal changed
            self._fire_monitors()

            # Fire time-step callback (also fires on the stop iteration so VCD
            # captures the final blocking-assignment state before $finish).
            self._fire_time_step_callback()

            if self._finish_requested:
                self._event_queue.clear()
                stopped = True
            if stopped:
                self._coro_postponed(final=True)
                break
            # (Coroutines whose `@(...)`/`wait` fired: resumed at this time, next iteration.)
            self._coro_poll_waits()
            self._coro_postponed()

        # Collect any remaining display output
        if self.interpreter:
            self.display_output.extend(self.interpreter.display_output)
            self.interpreter.display_output.clear()

    def simulation_ended(self) -> bool:
        """Whether nothing is left to run: ``$finish`` ran or no event remains."""
        return not self._event_queue or self._finish_requested

    def run_final_blocks(self, blocks: list) -> None:
        """Run the bodies of final blocks, in order, at the current time, on
        the reference executor (as a timed initial block): a ``$finish`` in
        one ends them all (IEEE 1800 9.2.3)."""
        if self._ref_executor is None or self._ref_ctx is None:
            return
        self._coro_sync_in(None)
        self._ref_executor.time = self.time
        self._ref_ctx.time = self.time
        try:
            for block in blocks:
                try:
                    self._ref_executor.execute(block.body, self._ref_ctx)
                except StopExecution:
                    self._finish_requested = True
                    break
        finally:
            self._coro_sync_out(None)
            self._coro_post_resume()

    def run_step(self) -> bool:  # noqa: PLR0912, PLR0915
        """Advance simulation by one time step.

        Pops all events at the next scheduled time, executes them, and runs
        the delta cycle loop to convergence.  Returns True if simulation
        should continue, False if finished or stopped ($finish / empty queue).
        """
        if self._batch_started:
            raise ValueError("Cannot mix VM batch execution with run()/run_step(); use a new Simulator")
        if not self._event_queue or self._finish_requested:
            # (After `$finish` the time stays: a `$finish` at t=0 from `run()`
            # left the queue, and this step moved `time` to the next event.)
            return False

        self._event_started = True
        next_time = self._event_queue[0].time
        self.time = next_time
        self.interpreter.time = self.time
        if self._cy_ctx is not None:
            self._cy_ctx.set_time(self.time)

        # Snapshot signals for edge detection
        if self._cy_ctx is not None and self._cy_ctx._procs_setup:
            self._cy_ctx.take_snapshot()
            self._cy_ctx.reset_seq_fired()
        elif self._cy_ctx is not None:
            self._prev_sig_val, self._prev_sig_mask = self._cy_ctx.snapshot_signals()
        else:
            self._prev_sig_val = list(self.compiler.sig_val)
            self._prev_sig_mask = list(self.compiler.sig_mask)
        self._triggered_seq = set()

        # Pop all events at this time
        events = self._pop_events_at(next_time)

        # Execute events (see `_run_event_loop`: a `$finish` completes the step).
        if self._coro_run_step_events(events, keep_nba=True):
            self._finish_requested = True
        stopped = self._run_deltas_from_events()

        # Re-fire $monitor if any monitored signal changed
        self._fire_monitors()

        # Fire time-step callback (also fires on the stop iteration so VCD
        # captures the final blocking-assignment state before $finish).
        self._fire_time_step_callback()

        if self._finish_requested:
            self._event_queue.clear()
            stopped = True
        elif not stopped:
            self._coro_poll_waits()  # (resumed at this time, next step)
        self._coro_postponed(final=stopped)
        return not stopped

    def _run_deltas_from_events(self) -> bool:
        """Run a time step's delta cycles after its events: the C delta loop,
        or the Python one, from the signals the events changed
        (`interpreter.dirty`, the interpreter's queued NBAs). True if
        ``$finish`` stopped them.

        With a coroutine waiting at an ``@(...)``/``wait``, the step runs in
        regions, as reference and Icarus do: the native clocked processes
        the changes trigger fire first (`_run_seq_pass`), then each
        coroutine whose event fired resumes (`_coro_take_fired`), with
        held passes settling the native logic in between, all before the
        NBA region -- ``initial @(posedge clk) $display(q)`` reads the ``q``
        an ``always @(posedge clk) q <= d;`` had before the edge, and the
        sequential UDP outputs that edge changes (ivtest udp_lfsr). The NBA
        region then applies the coroutines' NBAs (held since the step's
        events, `_coro_run_step_events`) and the native ones together, and
        its changes start the next region -- so a coroutine an NBA wakes
        resumes within the step too (`#5 cp <= ~cp;` clocking udp_lfsr).
        (It used to resume after the step, reading the edge's NBA results;
        and a coroutine's `dclk <= 1` was applied before the native processes
        its events woke ran: udp_sched.)"""
        if not self._coro_waits:
            self._coro_commit_held_nba()
            stopped = self._run_delta_pass(self._take_event_changes())
            self._record_impure_assign_inputs()
            return stopped
        stopped = False
        changed = self._take_event_changes(nba=False)
        try:
            for _ in range(self.delta_limit):
                finish, changed = self._run_seq_pass(changed)
                stopped |= finish
                for n in range(self.delta_limit):
                    events = self._coro_take_fired()
                    if events:
                        if self._coro_run_step_events(events, keep_nba=True):
                            self._finish_requested = True
                        changed |= self._take_event_changes(nba=False)
                    elif n:
                        break
                    stopped |= self._run_delta_pass(changed, hold=True)
                    changed = set()
                # The NBA region.
                self._coro_commit_held_nba()
                changed = self._take_event_changes() | self._apply_held_nbas()
                if not changed:
                    break
                if not self._coro_waits:
                    stopped |= self._run_delta_pass(changed)
                    break
            else:
                raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded at t={self.time}")
        finally:
            self._coro_commit_held_nba()
        self._record_impure_assign_inputs()
        return stopped

    def _apply_held_nbas(self) -> set[int]:
        """Apply the NBAs held passes (`_run_delta_pass` *hold*) left queued;
        the sids they changed, with their continuous fan-out."""
        cy = self._cy_ctx
        if cy is not None and cy._procs_setup:
            return set(cy.run_delta_loop([], self.delta_limit, nba_only=True))
        changed = self._apply_nbas()
        if changed:
            self._propagate_continuous(changed)
            changed |= self.interpreter.dirty
            self.interpreter.dirty.clear()
        return changed

    def _take_event_changes(self, *, nba: bool = True) -> set[int]:
        """The sids changed since the last delta pass: the interpreter's
        dirty set, with (*nba*) the NBAs an `initial` block/timing coroutine
        queued via the pure-Python interpreter applied -- the fast path never
        calls `_apply_nbas()` (see `_drain_interpreter_nba_queues`)."""
        changed = set(self.interpreter.dirty)
        self.interpreter.dirty.clear()
        if nba:
            changed |= self._drain_interpreter_nba_queues()
        return changed

    def _run_seq_pass(self, changed: set[int]) -> tuple[bool, set[int]]:
        """Fire the clocked processes *changed* triggers, NBAs held; whether
        ``$finish`` stopped them, and the changes still to settle (*changed*,
        their continuous fan-out and the processes' writes)."""
        cy = self._cy_ctx
        if cy is not None and cy._procs_setup:
            if not changed:
                return False, changed
            try:
                pending = cy.run_delta_loop(list(changed), self.delta_limit, seq_only=True)
            except _CyStop:
                self._drain_cy_display()
                self._event_queue.clear()
                return True, set()
            self._drain_cy_display()
            return False, set(pending)
        if not changed:
            return False, changed
        self._propagate_continuous(changed)
        changed.update(self.interpreter.dirty)
        self.interpreter.dirty.clear()
        self._run_process_list(self._collect_triggered(changed, changed, seq_only=True))
        return False, changed | self._take_event_changes(nba=False)

    def _run_delta_pass(self, changed: set[int], *, hold: bool = False, held: bool = False) -> bool:
        """The delta loop from *changed*; True if ``$finish`` stopped it.
        *hold*: settle without applying NBAs (they stay queued); *held*: a
        held pass ran before, its NBAs are applied first."""
        stopped = False
        cy = self._cy_ctx
        # ── Fast path: C delta loop ──
        if cy is not None and cy._procs_setup:
            if changed or held:
                try:
                    cy.run_delta_loop(list(changed), self.delta_limit, hold_nba=hold)
                except _CyStop:
                    self._drain_cy_display()
                    self._event_queue.clear()
                    stopped = True
                self._drain_cy_display()
            return stopped
        if held:
            changed = changed | self._apply_nbas()
        if not changed:
            return stopped
        # ── Fallback: Python delta loop ──
        self._propagate_continuous(changed)
        changed.update(self.interpreter.dirty)

        nba_dirty: set[int] = set(changed)  # (event/drive changes: not a process's own)
        delta = 0
        while True:
            delta += 1
            if delta > self.delta_limit:
                raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded at t={self.time}")

            triggered = self._collect_triggered(changed, nba_dirty)
            if not triggered:
                break

            self._run_process_list(triggered)
            nba_dirty = set() if hold else self._apply_nbas()
            changed = set(self.interpreter.dirty)
            changed.update(nba_dirty)

            if changed:
                self.interpreter.dirty.clear()
                self._propagate_continuous(changed)
                changed.update(self.interpreter.dirty)
        return stopped

    def _fire_time_step_callback(self) -> None:
        if self._on_time_step is None:
            return
        self._on_time_step(self)
        # Python responders may drive DUT inputs after the event's delta loop.
        # Propagate those drives now so an arbiter does not sample stale
        # continuous assignments at the next clock edge.
        if self._pending_drives:
            self.settle()

    def _drain_cy_display(self) -> None:
        """Drain display events from the Cython buffer and format them."""
        if self._cy_ctx is None:
            return
        events = self._cy_ctx.drain_display_buffer()
        self._record_cy_display(events, self.time)

    def _record_cy_display(self, events: list, time: int) -> None:
        """Format native output using its original simulation timestamp."""
        if not events:
            return
        fmts = self.compiler.display_formats if self.compiler else []
        for fmt_id, _is_monitor, raw_args in events:
            args = [Value.raw(v, w, m) for v, m, w in raw_args]
            self.display_output.append(_format_display(args, fmt_id, fmts, time))

    def _check_monitor_activation(self) -> None:
        """Check if interpreter activated a new $monitor and register it."""
        mid = self.interpreter.active_monitor_id
        if mid < 0:
            return
        if mid < len(self.compiler.monitor_programs):
            prog, sigs = self.compiler.monitor_programs[mid]
            self._monitor_active = (prog, sigs)
            # Snapshot current values of monitored signals
            self._monitor_prev_vals = {sid: self._read_sig(sid) for sid in sigs}
        self.interpreter.active_monitor_id = -1

    def _read_sig(self, sid: int) -> tuple[int, int]:
        """Read a signal's (val, mask) from CyContext if available, else Python lists."""
        if self._cy_ctx is not None:
            return self._cy_ctx.read_signal(sid)
        return (self.compiler.sig_val[sid], self.compiler.sig_mask[sid])

    def _fire_monitors(self) -> None:
        """Re-fire the active $monitor if any monitored signal changed.

        Called at the end of each time step (after delta convergence).
        Per IEEE 1364: $monitor fires once per time step when any argument
        changes.  Only one $monitor can be active at a time.
        """
        # First, check if any process activated a new monitor
        self._check_monitor_activation()

        if self._monitor_active is None:
            return

        prog, sigs = self._monitor_active
        # Check if any monitored signal changed
        changed = False
        for sid in sigs:
            cur = self._read_sig(sid)
            prev = self._monitor_prev_vals.get(sid)
            if prev is None or prev[0] != cur[0] or prev[1] != cur[1]:
                changed = True
                break

        if not changed:
            return

        # Update prev vals
        self._monitor_prev_vals = {sid: self._read_sig(sid) for sid in sigs}

        # Sync CyContext → Python lists so interpreter sees current values
        if self._cy_ctx is not None:
            self._cy_ctx.sync_signals_to_lists(self.compiler.sig_val, self.compiler.sig_mask)

        # Execute the monitor mini-program
        interp = self.interpreter
        old_dirty = interp.dirty.copy()
        interp.dirty.clear()
        try:
            interp.execute(prog)
        except StopSimulation:
            pass
        self.display_output.extend(interp.display_output)
        interp.display_output.clear()
        interp.dirty = old_dirty  # Monitors don't affect dirty tracking

    def _execute_event(self, event: object) -> bool:
        """Execute a single event. Returns True if simulation should stop."""
        if isinstance(event, tuple) and event[0] == "initial":
            return self._execute_initial(event[1])

        if isinstance(event, tuple) and event[0] == "initial_coro":
            return self._resume_initial_coro(event[1])

        if isinstance(event, tuple) and event[0] == "always_coro":
            return self._resume_always_coro(event[1])

        if isinstance(event, tuple) and event[0] == "clock_toggle":
            sig_name, val = event[1], event[2]
            sid = self.compiler.signal_map.get(sig_name)
            if sid is not None:
                if self._cy_ctx is not None:
                    self._cy_ctx.write_signal(sid, val.val, val.mask)
                else:
                    self.compiler.sig_val[sid] = val.val
                    self.compiler.sig_mask[sid] = val.mask
                self.interpreter.dirty.add(sid)
            return False

        return False

    def _execute_initial(self, proc_idx: int) -> bool:
        """Execute an initial block process.

        Initial blocks may contain timing controls (#delay, @event) that
        require suspend/resume. We use the reference executor's coroutine
        mechanism for these, syncing signal state before and after.
        """
        proc = self._initial_procs[proc_idx]
        return self._execute_initial_direct(proc)

    def _execute_initial_direct(self, proc: CompiledProcess) -> bool:
        """Execute an initial block process directly.

        Returns True if simulation should stop.
        """

        # Sync CyContext → Python lists so interpreter sees current values
        if self._cy_ctx is not None:
            self._cy_ctx.sync_signals_to_lists(self.compiler.sig_val, self.compiler.sig_mask)
            if self.compiler.mem_count > 0:
                self._cy_ctx.sync_mem_to_lists(self.compiler.mem_val, self.compiler.mem_mask)

        # Try VM execution first (works for initial blocks without timing)
        try:
            self.interpreter.dirty.clear()
            self.interpreter.execute(proc.program)
            # Collect display output
            self.display_output.extend(self.interpreter.display_output)
            self.interpreter.display_output.clear()
            # Sync Python lists → CyContext after initial block execution
            if self._cy_ctx is not None:
                self._cy_ctx.sync_signals_from_lists(self.compiler.sig_val, self.compiler.sig_mask)
                if self.compiler.mem_count > 0:
                    self._cy_ctx.sync_mem_from_lists(self.compiler.mem_val, self.compiler.mem_mask)
            return False
        except StopSimulation:
            self.display_output.extend(self.interpreter.display_output)
            self.interpreter.display_output.clear()
            if self._cy_ctx is not None:
                self._cy_ctx.sync_signals_from_lists(self.compiler.sig_val, self.compiler.sig_mask)
                if self.compiler.mem_count:
                    self._cy_ctx.sync_mem_from_lists(self.compiler.mem_val, self.compiler.mem_mask)
            # (The caller completes the time step, then stops.)
            self._finish_requested = True
            return True

    def _execute_initial_with_timing(self, proc: CompiledProcess) -> bool:
        """Execute an initial block that contains timing controls.

        Delegates to ``CoroutineMixin._run_initial_coro``.
        Returns True if simulation should stop.
        """
        block = proc.source_block
        if block is None:
            return False
        stopped = self._run_initial_coro(block.body, id(proc))
        # (What it displayed before its first suspension, ahead of the next
        # initial block's: a suspension doesn't run `_coro_post_resume`.)
        if self._ref_executor is not None and self._ref_executor.display_output:
            self.display_output.extend(self._ref_executor.display_output)
            self._ref_executor.display_output.clear()
        return stopped

    def _schedule_timed_always_blocks(self, *, event_controlled: bool) -> None:
        """Start the always blocks with timing controls as coroutines: those
        with an event control (``always @(...)``), or those without."""
        for proc in self.compiler.processes:
            if not proc.has_timing or proc.process_type not in (ProcessType.COMBINATIONAL, ProcessType.SEQUENTIAL):
                continue
            block = proc.source_block
            if block is None:
                continue
            # (A reference-run `always @*`/`always_comb` -- `NeedsReference`
            # -- waits on its reads: before the initial blocks too, or it
            # missed their t=0 writes.)
            waits = (
                bool(block.sensitivity_list)
                or starts_with_event_control(block.body)
                or (proc.reference_only and block.sensitivity_type is SensitivityType.COMBINATIONAL)
            )
            if waits == event_controlled:
                self._schedule_always_with_timing(proc)

    def _schedule_always_with_timing(self, proc: CompiledProcess) -> None:
        """Start an always block with timing controls as a coroutine.

        Computes a conservative sync plan, then delegates to the coroutine.
        """
        block = proc.source_block
        if block is None:
            return

        proc_id = id(proc)
        body = reference_always_body(block) if proc.reference_only else timed_always_body(block)

        self._coro_sync_names[proc_id] = self._coroutine_sync_plan(body)

        self._start_always_coro(body, proc_id)

    def _coroutine_sync_plan(self, body: Statement) -> _CoroutineSignalNames | None:
        """Return targeted names only when the body can be inspected fully."""
        signal_ids: set[int] = set()
        self.compiler._collect_stmt_signals(body, signal_ids)
        touches_memory = False
        for node in body.walk():
            # Calls can touch signals or memory through another body. Unknown
            # leaves cannot be proven free of hidden accesses either.
            if isinstance(node, (FunctionCall, TaskEnable, SystemTaskCall)):
                return None
            if type(node)._child_nodes is VerilogNode._child_nodes and not isinstance(
                node, (Identifier, Literal, StringLiteral)
            ):
                return None
            if isinstance(node, Identifier):
                name = self.compiler._resolve_id_name(node)
                sid = self.compiler.signal_map.get(name)
                if sid is not None:
                    signal_ids.add(sid)  # Include write-only assignment targets.
                if self.compiler.mem_count:
                    if name in self.compiler.mem_map:
                        touches_memory = True
                    storage = self.compiler._resolve_struct_storage_access(name)
                    if storage is not None and storage[0] == "memory":
                        touches_memory = True
        names = {self._reverse_sig_map[sid] for sid in signal_ids if sid in self._reverse_sig_map}
        return _CoroutineSignalNames(names, skip_memory_sync=not touches_memory)

    def _coro_needs_memory_sync(self, names: set[str] | None) -> bool:
        return not isinstance(names, _CoroutineSignalNames) or not names.skip_memory_sync

    # -- CoroutineMixin hooks --------------------------------------------------

    def _coro_sync_in(self, names: set[str] | None = None) -> None:
        self._sync_ref_ctx(names, sync_memory=self._coro_needs_memory_sync(names))

    def _coro_sync_out(self, names: set[str] | None = None) -> None:
        if self._cy_ctx is not None and names is None:
            # Freshen Python lists from CyContext so _sync_from_ref_ctx compares
            # against current signal values, not stale X-initialized Python lists.
            # Without this, X→0 wire transitions flagged as dirty inflate the
            # initial changed set and break _propagate_cont_assigns dedup.
            self._cy_ctx.sync_signals_to_lists(self.compiler.sig_val, self.compiler.sig_mask)
            if self.compiler.mem_count > 0:
                self._cy_ctx.sync_mem_to_lists(self.compiler.mem_val, self.compiler.mem_mask)
        sync_memory = self._coro_needs_memory_sync(names)
        self._sync_from_ref_ctx(names, sync_memory=sync_memory)
        self._sync_cy_from_vm(names, sync_memory=sync_memory)

    def _coro_post_resume(self) -> None:
        self._wire_vcd_from_ref()
        if self._ref_executor is not None:
            self.display_output.extend(self._ref_executor.display_output)
            self._ref_executor.display_output.clear()

    def _coro_get_sync_names(self, proc_id: int) -> set[str] | None:
        return self._coro_sync_names.get(proc_id)

    def _sync_cy_from_vm(self, names: set[str] | None = None, *, sync_memory: bool = True) -> None:
        """Sync CyContext from VM Python lists (after reference executor writes).

        If ``names`` is provided, only those signals are written back to the
        CyContext C arrays — this avoids overwriting signals that were updated
        by the C delta loop but not reflected in the (now-stale) Python lists.
        """
        if self._cy_ctx is not None:
            if names is None:
                self._cy_ctx.sync_signals_from_lists(self.compiler.sig_val, self.compiler.sig_mask)
            else:
                sig_map = self.compiler.signal_map
                sig_val = self.compiler.sig_val
                sig_mask = self.compiler.sig_mask
                for name in names:
                    sid = sig_map.get(name)
                    if sid is not None:
                        self._cy_ctx.write_signal(sid, sig_val[sid], sig_mask[sid])
            if sync_memory and self.compiler.mem_count > 0:
                self._cy_ctx.sync_mem_from_lists(self.compiler.mem_val, self.compiler.mem_mask)

    def _settle_continuous_assigns(self) -> None:
        """Run every continuous assign until stable: no signal changed and no
        memory was written (its marker is dirty). Any dirty signal used to
        count, and a function called from an assign dirties its return
        variable on every call (reset before the body writes it again): the
        loop ran to the delta limit, repeating the function's `$display`
        10000 times (ivtest br948)."""
        markers = set(self.compiler.mem_marker_sigs) if self.compiler.mem_count > 0 else set()
        for _ in range(self.delta_limit):
            if self._cy_ctx is not None:
                snap = self._cy_ctx.snapshot_signals()
            else:
                snap = (list(self.compiler.sig_val), list(self.compiler.sig_mask))
            if self.interpreter:
                self.interpreter.dirty.clear()
            procs = [p for p in self._continuous_procs if not self._impure_assign_unchanged(p, markers)]
            if not procs:
                break
            self._run_continuous_assigns(procs)
            if self._cy_ctx is not None:
                cur = self._cy_ctx.snapshot_signals()
            else:
                cur = (list(self.compiler.sig_val), list(self.compiler.sig_mask))
            if cur == snap and not (self.interpreter and markers & self.interpreter.dirty):
                break

    def _impure_assign_unchanged(self, proc: CompiledProcess, markers: set[int]) -> bool:
        """Whether *proc*, a continuous assign calling a user function, would
        run with the operand values of its last run; if not, record the new
        ones. Such an assign runs once per change of an operand, as in
        Icarus and on reference (`Scheduler._operands_unchanged`): every
        settling pass ran it again, to the delta limit when the function
        changes a module variable on each call (ivtest concat4)."""
        sids = self._impure_assign_inputs.get(id(proc))
        if sids is None or markers.intersection(sids):
            return False  # (pure, or reads a memory: always run)
        if self._cy_ctx is not None:
            current = tuple(self._cy_ctx.read_signal(sid) for sid in sids)
        else:
            current = tuple((self.compiler.sig_val[sid], self.compiler.sig_mask[sid]) for sid in sids)
        if self._impure_assign_last.get(id(proc)) == current:
            return True
        self._impure_assign_last[id(proc)] = current
        return False

    def _record_impure_assign_inputs(self) -> None:
        """Record the operand values of every continuous assign calling a
        user function as current: the delta loop just ran those whose
        operands changed (it doesn't record them itself), and the next
        settle (`run()`'s) ran them again for the same change (br948)."""
        if not self._impure_assign_inputs:
            return
        markers = set(self.compiler.mem_marker_sigs) if self.compiler.mem_count > 0 else set()
        for proc in self._continuous_procs:
            if id(proc) in self._impure_assign_inputs:
                self._impure_assign_unchanged(proc, markers)

    def _run_continuous_assigns(self, procs: list[CompiledProcess] | None = None) -> None:
        """Execute the continuous assigns *procs* (default: all), in order."""
        if procs is None:
            procs = self._continuous_procs
        if not procs:
            return

        if self._cy_ctx is not None:
            indices = [self._proc_idx[id(p)] for p in procs]
            try:
                _nba, dirty_set, _fin = self._cy_ctx.execute_procs(indices)
            except _CyStop:
                self._drain_cy_display()
                return
            self._drain_cy_display()
            self.interpreter.dirty.update(dirty_set)
        elif self._use_cython:
            programs = [p.program for p in procs]
            try:
                nba_list, dirty_set, _fin = cy_execute_batch(
                    programs,
                    self.compiler.sig_val,
                    self.compiler.sig_mask,
                    self.compiler.sig_width,
                    self._const_c_val,
                    self._const_c_mask,
                    self._const_c_width,
                    self.time,
                )
            except _CyStop:
                return
            self.interpreter.dirty.update(dirty_set)
            for sid, val, mask in nba_list:
                self.interpreter.nba_queue.append((sid, Value.raw(val, self.compiler.sig_width[sid], mask)))
        else:
            for proc in procs:
                try:
                    self.interpreter.execute(proc.program)
                except StopSimulation:
                    pass
            self._drain_interp_display()

    def _drain_interp_display(self) -> None:
        """Move the interpreter's `$display` lines (of a function called from
        a continuous assign) to the output now, in order: they were only
        collected at the end of `run()`, after everything else."""
        interp = self.interpreter
        if interp is not None and interp.display_output:
            self.display_output.extend(interp.display_output)
            interp.display_output.clear()

    def _propagate_continuous(self, dirty: set[int]) -> None:
        """Run continuous assigns iteratively until no signal value changes.

        ``dirty`` is mutated in-place to accumulate every sid whose value
        changed during propagation (callers rely on this for downstream
        bookkeeping such as event scheduling).
        """
        work = set(dirty)
        for _ in range(self.delta_limit):
            if not work:
                break
            self.interpreter.dirty.clear()
            self._run_dirty_continuous_assigns(work)
            work = set(self.interpreter.dirty)
            # Only the actually-changed sids should propagate further. The
            # `dirty` accumulator preserves the union for callers, but the
            # worklist must be replaced (not unioned) so we don't re-fire
            # sensitive procs whose triggers haven't changed this iteration.
            dirty.update(work)

    def _run_dirty_continuous_assigns(self, dirty: set[int]) -> None:
        """Re-run continuous assigns whose inputs overlap the dirty set."""
        # Use inverted index: for each dirty signal, collect sensitive continuous procs
        seen: set[int] = set()
        procs_to_run: list[CompiledProcess] = []
        sig_to_cont = self._sig_to_cont
        for sid in dirty:
            procs = sig_to_cont.get(sid)
            if procs is not None:
                for p in procs:
                    pid = id(p)
                    if pid not in seen:
                        seen.add(pid)
                        procs_to_run.append(p)
        if self._impure_assign_inputs:
            markers = set(self.compiler.mem_marker_sigs) if self.compiler.mem_count > 0 else set()
            procs_to_run = [p for p in procs_to_run if not self._impure_assign_unchanged(p, markers)]
        if not procs_to_run:
            return

        if self._cy_ctx is not None:
            indices = [self._proc_idx[id(p)] for p in procs_to_run]
            try:
                _nba, new_dirty, _fin = self._cy_ctx.execute_procs(indices)
            except _CyStop:
                self._drain_cy_display()
                return
            self._drain_cy_display()
            self.interpreter.dirty.update(new_dirty)
        elif self._use_cython:
            programs = [p.program for p in procs_to_run]
            try:
                nba_list, new_dirty, _fin = cy_execute_batch(
                    programs,
                    self.compiler.sig_val,
                    self.compiler.sig_mask,
                    self.compiler.sig_width,
                    self._const_c_val,
                    self._const_c_mask,
                    self._const_c_width,
                    self.time,
                )
            except _CyStop:
                return
            # Merge results into interpreter state so caller can read dirty
            self.interpreter.dirty.update(new_dirty)
            for sid, val, mask in nba_list:
                self.interpreter.nba_queue.append((sid, Value.raw(val, self.compiler.sig_width[sid], mask)))
        else:
            for proc in procs_to_run:
                try:
                    self.interpreter.execute(proc.program)
                except StopSimulation:
                    pass
            self._drain_interp_display()

    def _fire_initial_edges(self) -> None:
        """Run what the initial blocks' t=0 changes trigger -- the
        edge-triggered blocks whose edge they made (`initial clk = 0;` is a
        negedge from x) and the combinational ones reading what they changed
        -- then settle the result. The initial blocks run before the first
        time step's snapshot, so these used to be missed (reference and Icarus
        run them)."""
        prev = self._pre_initial
        self._pre_initial = None
        if prev is None:
            return
        interp = self.interpreter
        if self._cy_ctx is not None:
            cur_v, cur_m = self._cy_ctx.snapshot_signals()
        else:
            cur_v, cur_m = self.compiler.sig_val, self.compiler.sig_mask
        changed = {sid for sid in range(len(prev[0])) if prev[0][sid] != cur_v[sid] or prev[1][sid] != cur_m[sid]}
        changed |= self._initial_dirty
        self._initial_dirty = set()
        if not changed:
            return
        self._prev_sig_val, self._prev_sig_mask = list(prev[0]), list(prev[1])
        self._triggered_seq = set()
        nba_dirty: set[int] = set(changed)  # (not a process's own changes)
        boot_seen, self._combo_boot_changed = self._combo_boot_changed, set()
        for _ in range(self.delta_limit):
            interp.dirty.clear()
            self._propagate_continuous(changed)
            changed |= interp.dirty
            triggered = self._collect_triggered(changed, nba_dirty)
            if boot_seen:
                # (A combinational block `_bootstrap_combos` already ran on
                # these changes -- an `always_comb` block's own writes: it
                # used to run twice, so `always_comb -> e;` woke `@(e)`
                # twice at t=0. ivtest br_gh508a.)
                triggered = [
                    p
                    for p in triggered
                    if p.process_type != ProcessType.COMBINATIONAL or not (p.sensitivity & changed) <= boot_seen
                ]
                boot_seen = set()
            if not triggered:
                break
            self._run_process_list(triggered)
            nba_dirty = self._apply_nbas()
            changed = set(interp.dirty) | nba_dirty
            if not changed:
                break
        else:
            raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded at t={self.time}")
        interp.dirty.clear()

    def _constant_drives(self) -> set[int]:
        """The signals continuous assignments of constants drive whose value
        isn't all x or z: the bootstrap wakes their combinational readers
        (`scheduler.constant_driven_signals`)."""
        names, widths = self.compiler.sig_names, self.compiler.sig_width
        return {sid for sid in self._constant_driven if self.read_signal(names[sid]).mask != (1 << widths[sid]) - 1}

    def _bootstrap_combos(self, drives: Collection[int] = ()) -> None:
        """Run every `always_comb`/`always_latch` block once (IEEE 1800-2017
        9.2.2.2.2; an `always @*` waits for its first change -- it used to
        run too), then settle the result: an inter-combo dependency (B reads
        A's output, B ran first) re-runs B. Combinational processes only --
        no edge checks yet. *drives*: signals driven before this, whose
        readers run too."""
        start = [p for p in self._combo_procs if _runs_at_start(p)]
        interp = self.interpreter
        changed: set[int] = set()
        if start:
            self._run_process_list(start)
            changed = set(interp.dirty)
            changed |= self._apply_nbas()
        driven = set(drives)
        changed |= driven
        first = True
        for _ in range(self.delta_limit):
            if not changed:
                break
            interp.dirty.clear()
            self._propagate_continuous(changed)
            changed |= interp.dirty
            if first:
                driven |= interp.dirty  # (the drives' continuous fan-out)
            self._combo_boot_changed |= changed  # (their combinational readers run here)
            triggered = self._collect_triggered(changed, driven if first else (), combo_only=True)
            if first and start:
                # (A start block just ran on the drives' values.)
                started = set(map(id, start))
                triggered = [p for p in triggered if id(p) not in started or not (p.sensitivity & changed) <= driven]
            first = False
            if not triggered:
                break
            self._run_process_list(triggered)
            changed = set(interp.dirty)
            nba_dirty = self._apply_nbas()
            if nba_dirty:
                self._own_changes = {sid: pid for sid, pid in self._own_changes.items() if sid not in nba_dirty}
            changed |= nba_dirty
        else:
            raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded during combinational bootstrap")
        interp.dirty.clear()

    def _run_process_list(self, procs: list[CompiledProcess]) -> None:
        """Execute a list of compiled processes. A ``$finish`` in one of them
        sets ``_finish_requested``: the rest still run, the time step
        completes, and the simulation then stops -- as in Icarus.

        Records in ``_own_changes`` each signal only one combinational
        process changed among those it reads (IEEE 1364-2005 9.7.5: that
        change doesn't re-trigger it; see `_collect_triggered`). Such a
        process runs on its own, the rest in order-preserving batches."""
        interp = self.interpreter
        interp.dirty.clear()
        self._own_changes = {}
        if not any(p.self_sens for p in procs):
            self._run_process_batch(procs)
            return
        own: dict[int, int] = {}
        changed: set[int] = set()
        batch: list[CompiledProcess] = []
        for proc in [*procs, None]:
            if proc is not None and not proc.self_sens:
                batch.append(proc)
                continue
            if batch:
                self._run_process_batch(batch)
                for sid in interp.dirty:
                    own.pop(sid, None)
                changed |= interp.dirty
                batch = []
            if proc is None:
                break
            self._run_process_batch([proc])
            for sid in interp.dirty:
                if sid in proc.self_sens and sid not in changed:
                    own[sid] = id(proc)
                else:
                    own.pop(sid, None)
            changed |= interp.dirty
        interp.dirty.clear()
        interp.dirty.update(changed)
        self._own_changes = own

    def _run_process_batch(self, procs: list[CompiledProcess]) -> None:
        """Execute *procs*; ``interpreter.dirty`` is the signals they changed."""
        interp = self.interpreter
        interp.dirty.clear()

        if self._cy_ctx is not None:
            indices = [self._proc_idx[id(p)] for p in procs]
            _nba, dirty_set, finished = self._cy_ctx.execute_procs(indices)
            self._drain_cy_display()
            interp.dirty.update(dirty_set)
            if finished:
                self._finish_requested = True
        elif self._use_cython:
            programs = [p.program for p in procs]
            nba_list, dirty_set, finished = cy_execute_batch(
                programs,
                self.compiler.sig_val,
                self.compiler.sig_mask,
                self.compiler.sig_width,
                self._const_c_val,
                self._const_c_mask,
                self._const_c_width,
                self.time,
            )
            interp.dirty.update(dirty_set)
            if finished:
                self._finish_requested = True
            for sid, val, mask in nba_list:
                interp.nba_queue.append((sid, Value.raw(val, self.compiler.sig_width[sid], mask)))
        else:
            for proc in procs:
                try:
                    interp.execute(proc.program)
                except StopSimulation:
                    # $finish stops this process only; the time step completes
                    # and the event loop then stops (see _finish_requested).
                    self._finish_requested = True

            # Collect display output
            self.display_output.extend(interp.display_output)
            interp.display_output.clear()

    def _apply_nbas(self) -> set[int]:
        """Apply non-blocking assignment updates. Returns set of changed signal IDs.

        Drains BOTH possible sources, not just one: `_cy_ctx`'s own internal
        NBA state (populated by whichever process this delta-loop iteration
        ran through `cy_ctx.execute_procs()`) AND the pure-Python
        interpreter's separate queues (populated only by
        `self.interpreter.execute()` — `initial` blocks via
        `_execute_initial_direct`, and timing coroutines via
        `_run_initial_coro`/`_start_always_coro` — neither of which ever
        runs through `_cy_ctx`, regardless of whether one exists). This
        used to `return` as soon as `_cy_ctx is not None`, silently
        DROPPING any interpreter-queued NBA whenever a Cython context
        exists, since nothing else ever looked at the interpreter's queues
        again — see `_drain_interpreter_nba_queues`'s own docstring for the
        confirmed real-world symptom this caused.
        """
        changed = self._drain_interpreter_nba_queues()
        if self._cy_ctx is not None:
            changed |= self._cy_ctx.apply_nbas()
        return changed

    def _drain_interpreter_nba_queues(self) -> set[int]:
        """Apply NBAs queued by the pure-Python interpreter directly into
        canonical storage, syncing the result into `_cy_ctx` if one exists.

        Must run BEFORE deciding whether to take the Cython "fast path" for
        an upcoming delta-loop pass, not just from inside `_apply_nbas()`'s
        own (Python-path-only) callers — the fast path
        (`_cy_ctx.run_delta_loop(...)`) never calls `_apply_nbas()` at all,
        so any interpreter-queued NBA still pending at that point would
        otherwise sit in `interp.nba_queue`/`nba_mem_queue`
        forever, invisible to `_cy_ctx`'s own delta
        loop and never reapplied. Confirmed exactly: a DSL-built ROM's
        `initial`-block memory writes (`mem[i] <<= ...`, a non-blocking
        assign, queued into `nba_mem_queue` by `Op.NBA_MEM`) followed
        immediately by a real driven event (e.g. the first clock edge) that
        qualifies for the fast path -- the memory read back fully X
        forever after, only on `vm-fast` (`_cy_ctx` set); plain `vm`
        (`_cy_ctx is None`) always takes the Python delta loop, which
        already called `_apply_nbas()` on every iteration, so the bug was
        invisible there.
        """
        interp = self.interpreter
        if not (interp.nba_queue or interp.nba_mem_queue):
            return set()

        # Freshen the Python lists from `_cy_ctx` FIRST -- `compiler.sig_val`/
        # `mem_val` are only a mirror kept in sync at the boundaries of an
        # interpreter-executed process; any OTHER signal `_cy_ctx` itself
        # updated directly since the last sync (e.g. `_execute_event`'s
        # `clock_toggle` handler calls `_cy_ctx.write_signal()` straight
        # through, never touching these Python lists at all) would
        # otherwise still hold a stale value here. Applying NBAs on top of
        # a stale snapshot, then syncing the WHOLE snapshot back down at
        # the end of this method, would silently revert that other
        # signal's fresh value back to its own stale one -- confirmed
        # exactly: a driven clock edge processed in the same event-loop
        # iteration as a pending memory NBA came back reading `x` instead
        # of its just-written value, because this method's own sync-back
        # clobbered it. Mirrors `_coro_sync_out`'s identical "freshen
        # Python lists from CyContext" comment for the same reason.
        if self._cy_ctx is not None:
            self._cy_ctx.sync_signals_to_lists(self.compiler.sig_val, self.compiler.sig_mask)
            if self.compiler.mem_count > 0:
                self._cy_ctx.sync_mem_to_lists(self.compiler.mem_val, self.compiler.mem_mask)

        changed: set[int] = set()
        sig_val = self.compiler.sig_val
        sig_mask = self.compiler.sig_mask

        for item in interp.nba_queue:
            if isinstance(item, tuple) and len(item) == 4:
                # Struct field NBA: (sig_id, msb, lsb, field_val) — apply lazily
                sig_id, msb, lsb, field_val = item
                sig_w = self.compiler.sig_width[sig_id]
                current = Value.raw(sig_val[sig_id], sig_w, sig_mask[sig_id])
                updated = current.set_range(msb, lsb, field_val)
                if sig_val[sig_id] != updated.val or sig_mask[sig_id] != updated.mask:
                    sig_val[sig_id] = updated.val
                    sig_mask[sig_id] = updated.mask
                    changed.add(sig_id)
            elif isinstance(item, tuple) and len(item) == 2:
                sig_id, val = item
                v_val, v_mask = val.val, val.mask
                if sig_val[sig_id] != v_val or sig_mask[sig_id] != v_mask:
                    sig_val[sig_id] = v_val
                    sig_mask[sig_id] = v_mask
                    changed.add(sig_id)

        interp.nba_queue.clear()

        # Apply memory NBAs
        from ..value import _mask_for_width

        mem_val = self.compiler.mem_val if self.compiler.mem_count > 0 else []
        mem_mask = self.compiler.mem_mask if self.compiler.mem_count > 0 else []
        mem_info = self.compiler.mem_info if self.compiler.mem_count > 0 else []
        mem_marker_sigs = self.compiler.mem_marker_sigs if self.compiler.mem_count > 0 else []
        # One queue, program order (see Interpreter.nba_mem_queue).
        for mem_id, addr, msb, lsb, val in interp.nba_mem_queue:
            if mem_id < len(mem_info):
                ew, depth, base = mem_info[mem_id]
                if 0 <= addr < depth:
                    flat = base + addr
                    wmask = _mask_for_width(ew)
                    current = Value.raw(mem_val[flat] & wmask, ew, mem_mask[flat] & wmask)
                    updated = current.set_range(msb, lsb, val)
                    mem_val[flat] = updated.val & wmask
                    mem_mask[flat] = updated.mask & wmask
                    # Mark memory marker signal as changed so combo processes re-fire
                    if mem_id < len(mem_marker_sigs):
                        changed.add(mem_marker_sigs[mem_id])
        interp.nba_mem_queue.clear()

        # `_cy_ctx`'s own delta loop (if this iteration takes the fast
        # path) reads/writes exclusively through its own C-level state --
        # it never sees `self.compiler.sig_val`/`mem_val` again once
        # constructed. Push what the interpreter just applied there too,
        # or the fast path would still see the pre-NBA values.
        if self._cy_ctx is not None:
            self._cy_ctx.sync_signals_from_lists(sig_val, sig_mask)
            if self.compiler.mem_count > 0:
                self._cy_ctx.sync_mem_from_lists(mem_val, mem_mask)

        return changed

    def _collect_triggered(
        self, changed: set[int], others: Collection[int] = (), *, combo_only: bool = False, seq_only: bool = False
    ) -> list[CompiledProcess]:
        """Collect processes that should re-execute due to signal changes.

        Only includes combinational processes whose sensitivity set
        intersects the actually-changed signals, and sequential processes
        whose edge conditions fired. A combinational process's own change
        (`_run_process_list`) doesn't wake it unless something else
        (*others*: NBA updates, drives) changed the signal too.
        """
        triggered: list[CompiledProcess] = []
        own = self._own_changes
        self._own_changes = {}
        if own and others:
            own = {sid: pid for sid, pid in own.items() if sid not in others}

        # Combinational: use inverted index for O(|changed|) lookup
        seen: set[int] = set()
        sig_to_combo = {} if seq_only else self._sig_to_combo
        for sid in changed:
            procs = sig_to_combo.get(sid)
            if procs is not None:
                owner = own.get(sid)
                for p in procs:
                    pid = id(p)
                    if pid not in seen and pid != owner:
                        seen.add(pid)
                        triggered.append(p)

        if combo_only:
            return triggered

        # Check sequential processes for edge triggers
        for proc in self._seq_procs:
            pid = id(proc)
            if pid not in self._triggered_seq and self._edge_fired(proc):
                self._triggered_seq.add(pid)
                triggered.append(proc)

        return triggered

    def _edge_fired(self, proc: CompiledProcess) -> bool:
        """Check if any edge condition in a sequential process fired."""
        for sig_id, edge_type in proc.edge_signals.items():
            old_val = self._prev_sig_val[sig_id]
            old_mask = self._prev_sig_mask[sig_id]

            if self._cy_ctx is not None:
                new_val, new_mask = self._cy_ctx.read_signal(sig_id)
            else:
                new_val = self.compiler.sig_val[sig_id]
                new_mask = self.compiler.sig_mask[sig_id]

            old_bit = old_val & 1
            old_x = (old_mask & 1) != 0
            new_bit = new_val & 1
            new_x = (new_mask & 1) != 0

            # 0->x/1->x count too (IEEE 1364 9.7.2; they used to be ignored).
            if edge_matches(edge_type, old_bit, old_x, new_bit, new_x):
                return True

        return False

    # ── Signal access (Scheduler-compatible API) ─────────────────

    def _settle_starting_values(self) -> None:
        """Before anything has started: propagate the drives made so far
        through the continuous assigns, so their fan-out is part of the
        starting state rather than an edge. The fanned-out signals join the
        drives, so their readers still wake (not as edges)."""
        if self._combo_bootstrapped or not self._pending_drives or self.interpreter is None:
            return
        fanout = set(self._pending_drives)
        self._propagate_continuous(fanout)
        self._pending_drives |= fanout

    def _pending_drives_snapshot_now(self) -> None:
        """Re-take `_snapshot_before_first_drive`'s edge baseline from the
        current (post-drive) state."""
        if self._cy_ctx is not None and self._cy_ctx._procs_setup:
            self._cy_ctx.take_snapshot()
            self._cy_ctx.reset_seq_fired()
        else:
            self._prev_sig_val = list(self.compiler.sig_val)
            self._prev_sig_mask = list(self.compiler.sig_mask)

    def _snapshot_before_first_drive(self) -> None:
        """Snapshot pre-drive state for edge detection in settle(), exactly
        once per drive batch (i.e. once per `_pending_drives` refill).

        Must run before the FIRST drive of a batch regardless of whether
        that drive is a plain signal or a memory-array element -- both
        `drive_signal` branches call this before adding anything to
        `_pending_drives`. Originally only the plain-signal branch had
        this logic; a batch whose first drive happened to be a memory
        element (e.g. `mem_in[0]`, `sim.signal("mem_in[0]").value = ...`)
        never took this snapshot, since the memory branches didn't mark
        `_pending_drives` at all -- by the time a LATER plain-signal drive
        in the same batch ran, `_pending_drives` had already been non-empty
        since the first memory write (once that branch started seeding it
        for the whole-array-read-propagation fix), so the check silently
        skipped ever refreshing `_prev_sig_val`/`_prev_sig_mask`, and a
        later `settle()` call's edge detection indexed into a stale
        (potentially too-short) snapshot -- confirmed via
        `test_whole_array_nba_copy_over_64_elements[vm]`
        (`IndexError: list index out of range` in `_edge_fired`).
        """
        if self._pending_drives:
            return
        if self._cy_ctx is not None and self._cy_ctx._procs_setup:
            self._cy_ctx.take_snapshot()
            self._cy_ctx.reset_seq_fired()
        else:
            self._prev_sig_val = list(self.compiler.sig_val)
            self._prev_sig_mask = list(self.compiler.sig_mask)
        self._triggered_seq = set()

    def drive_signal(self, name: str, value: Value | int) -> None:
        """Drive a signal from outside (testbench use)."""
        sid = self.compiler.signal_map.get(name)
        if sid is not None:
            if isinstance(value, int):
                value = Value(value, width=self.compiler.sig_width[sid])
            self._snapshot_before_first_drive()
            if self._cy_ctx is not None:
                self._cy_ctx.write_signal(sid, value.val, value.mask)
            else:
                self.compiler.sig_val[sid] = value.val
                self.compiler.sig_mask[sid] = value.mask
            self._pending_drives.add(sid)
            if self.interpreter is not None:
                self.interpreter.dirty.add(sid)
            return
        if "[" in name and name.endswith("]"):
            from ..value import _mask_for_width

            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self.compiler.mem_map.get(mem_name)
            if mid is None:
                return
            ew, depth, base = self.compiler.mem_info[mid]
            idx = int(name[bracket + 1 : -1])
            if not 0 <= idx < depth:
                return
            self._snapshot_before_first_drive()
            if isinstance(value, int):
                value = Value(value, width=ew)
            flat = base + idx
            wmask = _mask_for_width(ew)
            new_val = value.val & wmask
            new_mask = value.mask & wmask
            self.compiler.mem_val[flat] = new_val
            self.compiler.mem_mask[flat] = new_mask
            if mid < len(self.compiler.mem_marker_sigs):
                marker_sid = self.compiler.mem_marker_sigs[mid]
                # Mirrors the plain-signal branch above: settle() seeds its
                # delta loop from `_pending_drives`, not `interpreter.dirty`
                # (that set only matters mid-delta-loop) -- omitting this
                # left settle() returning immediately with `_pending_drives`
                # still empty, so a drive into a memory-backed signal (an
                # indexed element here) was applied to storage correctly
                # but never actually propagated through any continuous
                # assign/combinational logic reading it. Confirmed via a
                # minimal repro: `assign leaf.d = mem[i];` fed from a
                # driven memory-array input read back permanently X on
                # `vm`/`vm-fast` (shared bytecode/scheduler) while
                # `reference`/`compiled` were unaffected -- see
                # notes/developer/known_issues.md.
                self._pending_drives.add(marker_sid)
                if self.interpreter is not None:
                    self.interpreter.dirty.add(marker_sid)
            if self._cy_ctx is not None:
                # Targeted single-element write, NOT `sync_mem_from_lists`
                # (which copies ALL memories' cells from `self.compiler.
                # mem_val`/`mem_mask` -- those Python-side lists are only
                # ever updated here, at drive time, and never kept in sync
                # with whatever `_cy_ctx` has since computed at runtime for
                # OTHER memories via its own delta-cycle execution. Using
                # the blanket sync clobbered every other memory's
                # `_cy_ctx`-side value back to its stale elaboration-time
                # snapshot on every single drive -- confirmed directly:
                # driving one memory-backed input reset an unrelated,
                # already-correctly-computed memory-backed signal back to
                # X. `write_mem` mirrors `write_signal`'s existing
                # single-signal pattern just above.
                self._cy_ctx.write_mem(mid, idx, new_val, new_mask)
            return
        mid = self.compiler.mem_map.get(name)
        if mid is not None:
            # Whole-array write (no index, e.g. a 2-D packed array driven
            # as a single flat vector): split the value back into
            # per-element slices -- the mirror of the whole-array read in
            # `read_signal` below.
            from ..value import _mask_for_width

            ew, depth, base = self.compiler.mem_info[mid]
            if depth == 0:
                return
            self._snapshot_before_first_drive()
            if isinstance(value, int):
                value = Value(value, width=depth * ew)
            elif value.width != depth * ew:
                value = value.resize(depth * ew)
            wmask = _mask_for_width(ew)
            new_elems: list[tuple[int, int]] = []
            for k in range(depth):
                lsb = k * ew
                elem = value[lsb + ew - 1 : lsb]
                flat = base + k
                new_v = elem.val & wmask
                new_m = elem.mask & wmask
                self.compiler.mem_val[flat] = new_v
                self.compiler.mem_mask[flat] = new_m
                new_elems.append((new_v, new_m))
            if mid < len(self.compiler.mem_marker_sigs):
                marker_sid = self.compiler.mem_marker_sigs[mid]
                # See the identical fix/comment on the indexed-element
                # branch above -- same missing `_pending_drives` seed, same
                # symptom (settle() silently no-op'd for a whole-array
                # external drive).
                self._pending_drives.add(marker_sid)
                if self.interpreter is not None:
                    self.interpreter.dirty.add(marker_sid)
            if self._cy_ctx is not None:
                # Targeted per-element writes -- see the identical
                # `sync_mem_from_lists` clobbering fix/comment on the
                # indexed-element branch above.
                for k, (new_v, new_m) in enumerate(new_elems):
                    self._cy_ctx.write_mem(mid, k, new_v, new_m)

    def settle(self) -> None:
        """Propagate pending external drives through combinational logic at the current time."""
        # One-time bootstrap: directly execute every combinational always
        # block once, on the FIRST settle() call only -- not in elaborate()
        # (an earlier attempt at construction time was reverted: it ran
        # designs with a genuinely infinite combinational loop before the
        # caller had a chance to construct successfully and trigger it
        # later, and ran designs reading not-yet-driven operands before the
        # caller had a chance to drive real stimulus first). `run()`
        # already does the equivalent unconditionally on every call (see
        # its own `_run_process_list(self._combo_procs)` call above); a
        # caller that only ever calls settle() (never run()) never reached
        # it: settle()'s own trigger logic only wakes a combinational block
        # whose sensitivity overlaps what's actually been driven, so a
        # block entirely "downstream" of signals that are never externally
        # driven (e.g. depending only on another always-block's output reg
        # that nothing else ever drives) never ran even once, leaving it
        # stuck at its default x initial value forever -- while a real
        # event-driven simulator (confirmed against Icarus) always
        # evaluates every combinational process at least once at
        # simulation start. This must call `_run_process_list` directly
        # rather than merely seeding `_pending_drives` with each proc's own
        # sensitivity: a combinational block that itself has EMPTY
        # sensitivity (e.g. `always @(*) o9 = 1'b1;`, a pure-constant
        # assign with no reads) or that only reads other never-externally-
        # driven signals can never be woken by the ordinary dirty-signal
        # trigger machinery no matter what gets marked dirty -- it has to
        # be run unconditionally, exactly like `run()`'s own bootstrap.
        # Deferring to the first settle() call (rather than construction)
        # means any real stimulus the caller already drove via
        # drive_signal() beforehand is already reflected in signal storage
        # -- exactly the normal `drive(...); drive(...); settle()` usage
        # pattern -- so a combinational block that genuinely depends on
        # real inputs sees their real values here, not undriven x. Mirrors
        # the identical fix in `sim/scheduler.py`'s `settle()`.
        #
        # A single flat pass over `self._combo_procs` is not enough: it
        # runs each block exactly once with no re-trigger, so an
        # inter-combo dependency (B reads A's output, but B is executed
        # before A produces it) leaves B computed from A's stale/x value.
        # `run()` gets away with a single pass here because its own event
        # loop keeps going afterward and later re-triggers B for real; a
        # settle()-only caller has no such follow-up. This reuses `run()`'s
        # own bootstrap pattern verbatim (repeatedly re-run continuous
        # assigns + all combo procs until a signal-snapshot fixed point,
        # bounded by delta_limit) rather than routing through
        # `_collect_triggered`/`_edge_fired`: those rely on `_prev_sig_val`/
        # the cy_ctx snapshot, which are normally seeded lazily on the
        # first `drive_signal()` call or the first real event-loop step,
        # and are sized/valid only once `_cy_ctx._procs_setup` has settled
        # -- calling them straight from settle() before that ever happened
        # hit a stale/undersized `_prev_sig_val` and raised IndexError
        # (found via `test_axi_lite_regs_typed_cross_engine[vm-fast]`,
        # which also needed the inter-combo convergence above).
        starting = not self._combo_bootstrapped  # (nothing has run or settled yet)
        bootstrap = starting and bool(self._combo_procs)
        if starting:
            self._settle_starting_values()  # (before the flag below: it checks it)
        self._combo_bootstrapped = True
        if bootstrap and not self._pending_drives:
            self._bootstrap_combos(self._constant_drives())
            return

        if not self._pending_drives:
            return
        if starting:
            # Before anything has started a drive sets a starting value, not
            # an edge (as before the first run(), and on compiled): the
            # edge baseline is the post-drive state, its continuous fan-out
            # included (`_settle_starting_values`, above). `drive("clk", 1);
            # settle()` used to fire `@(posedge clk)` here only.
            self._pending_drives_snapshot_now()
        changed = set(self._pending_drives) | (self._constant_drives() if bootstrap else set())
        self._pending_drives.clear()

        # See the identical drain in `_run_event_loop` -- same reasoning.
        changed |= self._drain_interpreter_nba_queues()

        # (With the bootstrap: every combinational block runs once, in the
        # drives' first delta -- not once for the bootstrap and again for a
        # drive it reads.)
        if self._cy_ctx is not None and self._cy_ctx._procs_setup:
            try:
                self._cy_ctx.run_delta_loop(list(changed), self.delta_limit, all_combos_first=bootstrap)
            except _CyStop:
                self._batch_stopped = True
                self._drain_cy_display()
                return
            self._drain_cy_display()
        elif changed:
            if self.interpreter:
                self.interpreter.dirty.clear()
            self._propagate_continuous(changed)
            if self.interpreter:
                changed.update(self.interpreter.dirty)

            nba_dirty: set[int] = set(changed)  # (event/drive changes: not a process's own)
            delta = 0
            while True:
                delta += 1
                if delta > self.delta_limit:
                    raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded during settle()")
                triggered = self._collect_triggered(changed, nba_dirty)
                if bootstrap:
                    bootstrap = False
                    start = [p for p in self._combo_procs if _runs_at_start(p)]
                    triggered = [*start, *(p for p in triggered if p not in start)]
                if not triggered:
                    break
                self._run_process_list(triggered)
                nba_dirty = self._apply_nbas()
                changed = set(self.interpreter.dirty) if self.interpreter else set()
                changed.update(nba_dirty)
                if changed:
                    if self.interpreter:
                        self.interpreter.dirty.clear()
                    self._propagate_continuous(changed)
                    if self.interpreter:
                        changed.update(self.interpreter.dirty)

    def read_signal(self, name: str) -> Value:
        """Read a signal value.  Supports ``"MEM[idx]"`` syntax."""
        sid = self.compiler.signal_map.get(name)
        if sid is not None:
            if self._cy_ctx is not None:
                v, m = self._cy_ctx.read_signal(sid)
                return Value.raw(v, self.compiler.sig_width[sid], m)
            return Value.raw(self.compiler.sig_val[sid], self.compiler.sig_width[sid], self.compiler.sig_mask[sid])
        # Try memory array element: "MEM[idx]"
        if "[" in name:
            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self.compiler.mem_map.get(mem_name)
            if mid is not None and name.endswith("]"):
                ew, depth, base = self.compiler.mem_info[mid]
                idx = int(name[bracket + 1 : -1])
                if 0 <= idx < depth:
                    if self._cy_ctx is not None and self.compiler.mem_count > 0:
                        v, m = self._cy_ctx.read_mem(mid, idx)
                        return Value.raw(v, ew, m)
                    return Value.raw(self.compiler.mem_val[base + idx], ew, self.compiler.mem_mask[base + idx])
        else:
            # Whole-array reference (no index at all): a 2-D packed array
            # read as a single flat vector -- the mirror of the
            # whole-array write in `drive_signal` above.
            mid = self.compiler.mem_map.get(name)
            if mid is not None:
                ew, depth, base = self.compiler.mem_info[mid]
                if depth == 0:
                    return Value.x(0)
                if self._cy_ctx is not None and self.compiler.mem_count > 0:
                    elems = []
                    for idx in range(depth):
                        v, m = self._cy_ctx.read_mem(mid, idx)
                        elems.append(Value.raw(v, ew, m))
                else:
                    elems = [
                        Value.raw(self.compiler.mem_val[base + idx], ew, self.compiler.mem_mask[base + idx])
                        for idx in range(depth)
                    ]
                result = elems[-1]
                for elem in reversed(elems[:-1]):
                    result = result.concat(elem)
                return result
        if "." in name and self._ref_ctx is not None and self._ref_evaluator is not None:
            self._sync_ref_ctx()
            return self._ref_evaluator.eval(_identifier_from_name(name), self._ref_ctx)
        return Value.x(1)

    def signal_names(self) -> set[str]:
        """Return the set of all signal names in the simulation."""
        names = set(self.compiler.signal_map.keys())
        # Include memory array elements as individual signals
        for mem_name, mid in self.compiler.mem_map.items():
            _ew, depth, _base = self.compiler.mem_info[mid]
            for idx in range(depth):
                names.add(f"{mem_name}[{idx}]")
        return names

    def schedule_at(self, time: int, proc: object) -> None:
        """Schedule a process to run at a specific time (clock events)."""
        self._schedule_event(time, proc)


# ── EvalContext wrapper ──────────────────────────────────────────────


class _VMEvalContext:
    """Wraps VM signal storage to present an EvalContext-like interface.

    This is needed because the testbench code (SignalHandle, Clock, etc.)
    accesses signals through the scheduler's ctx attribute.
    """

    __slots__ = ("_compiler", "_cy_ctx", "_signals")

    def __init__(self, compiler: Compiler, cy_ctx=None) -> None:
        self._compiler = compiler
        self._cy_ctx = cy_ctx
        # Provide a dict-like _signals for compatibility with testbench code
        self._signals = _VMSignalDict(compiler, cy_ctx)

    def read_signal(self, name: str) -> Value:
        """Read a signal by name.  Supports ``"MEM[idx]"`` syntax."""
        sid = self._compiler.signal_map.get(name)
        if sid is not None:
            if self._cy_ctx is not None:
                v, m = self._cy_ctx.read_signal(sid)
                return Value.raw(v, self._compiler.sig_width[sid], m)
            return Value.raw(self._compiler.sig_val[sid], self._compiler.sig_width[sid], self._compiler.sig_mask[sid])
        # Try memory array element: "MEM[idx]"
        if "[" in name:
            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self._compiler.mem_map.get(mem_name)
            if mid is not None and name.endswith("]"):
                ew, depth, base = self._compiler.mem_info[mid]
                idx = int(name[bracket + 1 : -1])
                if 0 <= idx < depth:
                    if self._cy_ctx is not None and self._compiler.mem_count > 0:
                        v, m = self._cy_ctx.read_mem(mid, idx)
                        return Value.raw(v, ew, m)
                    return Value.raw(self._compiler.mem_val[base + idx], ew, self._compiler.mem_mask[base + idx])
        return Value.x(1)

    def write_signal(self, name: str, value: Value) -> None:
        """Write a signal by name."""
        sid = self._compiler.signal_map.get(name)
        if sid is not None:
            if self._cy_ctx is not None:
                self._cy_ctx.write_signal(sid, value.val, value.mask)
            else:
                self._compiler.sig_val[sid] = value.val
                self._compiler.sig_mask[sid] = value.mask
            return
        if "[" in name and name.endswith("]"):
            from ..value import _mask_for_width

            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self._compiler.mem_map.get(mem_name)
            if mid is None:
                return
            ew, depth, base = self._compiler.mem_info[mid]
            idx = int(name[bracket + 1 : -1])
            if not 0 <= idx < depth:
                return
            flat = base + idx
            wmask = _mask_for_width(ew)
            self._compiler.mem_val[flat] = value.val & wmask
            self._compiler.mem_mask[flat] = value.mask & wmask
            if self._cy_ctx is not None and self._compiler.mem_count > 0:
                self._cy_ctx.sync_mem_from_lists(self._compiler.mem_val, self._compiler.mem_mask)


class _VMSignalDict(SignalDictBase):
    """Dict-like wrapper over VM signal arrays for testbench compatibility.

    The testbench code accesses ``ctx._signals`` as a dict. This wrapper
    translates dict operations to VM array operations.
    """

    __slots__ = ("_compiler", "_cy_ctx")

    def __init__(self, compiler: Compiler, cy_ctx=None) -> None:
        self._compiler = compiler
        self._cy_ctx = cy_ctx

    def _sig_map(self) -> dict[str, int]:
        return self._compiler.signal_map

    def _read_sid(self, sid: int) -> tuple[int, int, int]:
        if self._cy_ctx is not None:
            v, m = self._cy_ctx.read_signal(sid)
            return (v, m, self._compiler.sig_width[sid])
        return (self._compiler.sig_val[sid], self._compiler.sig_mask[sid], self._compiler.sig_width[sid])

    def _write_sid(self, sid: int, val: int, mask: int) -> None:
        if self._cy_ctx is not None:
            self._cy_ctx.write_signal(sid, val, mask)
        else:
            self._compiler.sig_val[sid] = val
            self._compiler.sig_mask[sid] = mask


def _runs_at_start(proc: CompiledProcess) -> bool:
    """A combinational block that runs once at time 0: `always_comb` or
    `always_latch` (an `always @*` waits for its first change)."""
    return getattr(proc.source_block, "keyword", "always") in ("always_comb", "always_latch")
