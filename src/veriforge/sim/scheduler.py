"""Event-driven simulation scheduler.

Implements the IEEE 1364-2005 scheduling regions:
  1. Active region  — evaluate continuous assigns, execute blocking
     assigns, evaluate RHS of NBAs, wake testbench coroutines
  2. NBA region     — apply scheduled non-blocking updates
  3. Delta check    — if any signal changed → repeat Active region
  4. Advance time   — move to next queued event

Uses flat iteration (no recursion) for Cython compatibility.
"""

from __future__ import annotations

import heapq
from enum import Enum, auto
from collections.abc import Collection, Generator, Iterable
from typing import TYPE_CHECKING

from veriforge.model.assignments import ContinuousAssign
from veriforge.model.behavioral import AlwaysBlock, InitialBlock, SensitivityType
from veriforge.model.ports import PortDirection
from veriforge.sim.net_drivers import starts_floating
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
    Range,
    RangeSelect,
    Replication,
    StreamingConcatenation,
    TernaryOp,
    UnaryOp,
)
from veriforge.model.statements import SensitivityEdge

from ..semantics import const_int as _const_int
from ..semantics import (
    calls_user_function,
    comb_function_reads,
    for_loop_only_indices,
    has_impure_call,
    iter_lhs_indices,
    starts_with_event_control,
)
from ..semantics import range_width as _range_width
from ..semantics import var_width as _var_width
from .evaluator import EvalContext, ExpressionEvaluator, _expr_signed
from .sv_functions import event_net_expressions, is_two_state
from .severity import WRITE_MARK, DisplayLog
from .executor import DisableBlock, StatementExecutor, StopExecution, SuspendExecution
from .event_queue import add_edge, edge_matches, timed_always_body
from .trace import flush_dump, start_dump
from .value import Value

if TYPE_CHECKING:
    from collections.abc import Callable

    from veriforge.model.design import Module
    from veriforge.model.variables import Variable


# ── Process types ────────────────────────────────────────────────────


class ProcessState(Enum):
    IDLE = auto()
    ACTIVE = auto()
    SUSPENDED = auto()
    DONE = auto()


class Process:  # cm:b3e5d8
    """Base class for all simulation processes."""

    __slots__ = ("_id", "state")
    _next_id: int = 0

    def __init__(self) -> None:
        Process._next_id += 1
        self._id = Process._next_id
        self.state = ProcessState.IDLE

    @property
    def id(self) -> int:
        return self._id


class ContinuousProcess(Process):
    """Process wrapping a continuous assign: assign lhs = rhs;

    Re-evaluates whenever any RHS signal changes.
    """

    __slots__ = ("assign", "impure_inputs", "last_inputs", "sensitivity")

    def __init__(self, assign: ContinuousAssign, sensitivity: set[str]) -> None:
        super().__init__()
        self.assign = assign
        self.sensitivity = sensitivity
        # (An assign calling a user function: its operands, in order, and
        # their values at its last evaluation -- see `_operands_unchanged`.)
        self.impure_inputs: tuple[str, ...] | None = (
            tuple(sorted(sensitivity)) if calls_user_function(assign.rhs) else None
        )
        self.last_inputs: tuple | None = None


class AlwaysProcess(Process):
    """Process wrapping an always block.

    For COMBINATIONAL: re-executes on any input change.
    For SEQUENTIAL: re-executes on clock edge.
    """

    __slots__ = ("_coroutine", "block", "edge_signals", "has_timing", "self_sens", "sensitivity", "suspend_info")

    def __init__(
        self,
        block: AlwaysBlock,
        sensitivity: set[str],
        edge_signals: dict[str, str] | None = None,
        *,
        has_timing: bool = False,
    ) -> None:
        super().__init__()
        self.block = block
        self.sensitivity = sensitivity
        self.edge_signals = edge_signals or {}  # name → "posedge"/"negedge"
        self.suspend_info: SuspendExecution | None = None
        self.has_timing = has_timing
        self._coroutine = None  # Lazily created generator for suspend/resume
        # An `always @*` block's sensitivity signals it also writes: its own
        # change to one doesn't re-trigger it (see `_run_active_region`).
        self.self_sens: frozenset[str] = frozenset()


class InitialProcess(Process):
    """Process wrapping an initial block (runs once at t=0)."""

    __slots__ = ("_coroutine", "block")

    def __init__(self, block: InitialBlock) -> None:
        super().__init__()
        self.block = block
        self._coroutine = None  # Lazily created generator for suspend/resume


# ── Event queue ──────────────────────────────────────────────────────


class _TimedEvent:
    """An event scheduled for a specific simulation time."""

    __slots__ = ("process", "seq", "time")

    def __init__(self, time: int, process: Process, seq: int) -> None:
        self.time = time
        self.process = process
        self.seq = seq  # insertion order for stable sort

    def __lt__(self, other: _TimedEvent) -> bool:
        if self.time != other.time:
            return self.time < other.time
        return self.seq < other.seq


class EventQueue:
    """Time-ordered priority queue of simulation events."""

    __slots__ = ("_queue", "_seq")

    def __init__(self) -> None:
        self._queue: list[_TimedEvent] = []
        self._seq: int = 0

    def schedule(self, time: int, process: Process) -> None:
        """Schedule a process to resume at the given time."""
        self._seq += 1
        heapq.heappush(self._queue, _TimedEvent(time, process, self._seq))

    def peek_time(self) -> int | None:
        """Return the time of the next event, or None if empty."""
        if self._queue:
            return self._queue[0].time
        return None

    def pop_at(self, time: int) -> list[Process]:
        """Pop all processes scheduled at exactly the given time."""
        result: list[Process] = []
        while self._queue and self._queue[0].time == time:
            result.append(heapq.heappop(self._queue).process)
        return result

    def is_empty(self) -> bool:
        return len(self._queue) == 0

    def __len__(self) -> int:
        return len(self._queue)


# ── Scheduler ────────────────────────────────────────────────────────


class Scheduler:  # cm:9a7f2c
    """Event-driven simulation scheduler.

    Manages signal state, process scheduling, sensitivity tracking,
    and the Active → NBA → Delta-cycle loop.

    Attributes:
        time:          Current simulation time.
        ctx:           Signal state (EvalContext).
        evaluator:     Expression evaluator.
        executor:      Statement executor (handles blocking/NBA).
        event_queue:   Time-ordered future event queue.
        delta_limit:   Max delta cycles per time step (prevents livelock).
        display_output: Collected $display output from all processes.
    """

    __slots__ = (
        "_always_procs",
        "_combo_bootstrapped",
        "_combo_proc_set",
        "_combo_procs",
        "_constant_driven",
        "_continuous_procs",
        "_deferred_boot",
        "_disabled",
        "_edge_changed",
        "_edge_to_seq_procs",
        "_event_nets",
        "_event_timing_procs",
        "_event_waiting",
        "_finish_requested",
        "_initial_procs",
        "_last_run_signals",
        "_on_time_step",
        "_own_changes",
        "_pending_drives",
        "_prev_signals",
        "_seq_edge_names",
        "_seq_procs",
        "_settle_snapshot",
        "_sig_to_continuous",
        "_sig_to_procs",
        "_timing_procs",
        "_trace_hub",
        "_triggered_seq_procs",
        "ctx",
        "delta_limit",
        "display_output",
        "evaluator",
        "event_queue",
        "executor",
        "memory_label",
        "real_signals",
        "time",
        "vcd_timescale",  # (`$timescale` of a VCD: the tick, `sim/timescale.py`)
    )

    def __init__(self, *, delta_limit: int = 10_000) -> None:
        self.time: int = 0
        self.ctx = EvalContext()
        self.evaluator = ExpressionEvaluator()
        self.executor = StatementExecutor(self.evaluator, loop_limit=100_000)
        self.event_queue = EventQueue()
        self.delta_limit = delta_limit
        self.display_output: DisplayLog = DisplayLog()  # severity events: sim/severity.py

        # Process tracking
        self._continuous_procs: list[ContinuousProcess] = []
        self._always_procs: list[AlwaysProcess] = []
        self._combo_procs: list[AlwaysProcess] = []  # combinational subset
        self._combo_proc_set: set[AlwaysProcess] = set()
        self._seq_procs: list[AlwaysProcess] = []  # sequential subset
        self._edge_to_seq_procs: dict[tuple[str, str], list[AlwaysProcess]] = {}
        self._seq_edge_names: set[str] = set()
        self._timing_procs: list[AlwaysProcess] = []  # always blocks with #delay/@event
        # (Those of them with an event control, `always @(...) begin #2 ...`:
        # started before the initial blocks, see `run`.)
        self._event_timing_procs: list[AlwaysProcess] = []
        self._initial_procs: list[InitialProcess] = []

        # Signal → set of processes sensitive to it
        self._sig_to_procs: dict[str, list[Process]] = {}
        self._sig_to_continuous: dict[str, list[int]] = {}

        # Edge detection state (per time step)
        self._prev_signals: dict[str, Value] = {}
        self._edge_changed: set[str] = set()
        self._triggered_seq_procs: set[int] = set()

        # Processes waiting for event controls (@(posedge clk), etc.)
        # Each entry: (process, edge_dict, values) where edge_dict maps signal →
        # edge_type and values holds each signal's value when the process suspended.
        self._event_waiting: list[tuple[Process, dict[str, str], dict[str, object]]] = []
        self._event_nets: dict[str, Expression] = {}  # (`event_net_expressions`)
        # Processes another one disabled a block of, to resume by throwing
        # `DisableBlock(block)` into them (`_apply_disables`).
        self._disabled: dict[Process, str] = {}

        # Snapshot of all signals at the end of the previous run() call.
        # Used to detect external drive_signal() changes between run() calls
        # so that edge-triggered always blocks fire correctly.
        self._last_run_signals: dict[str, Value] = {}

        # Pending external drives: names of signals written by drive_signal()
        # since the last settle() or run() call.
        self._pending_drives: set[str] = set()
        self._constant_driven: set[str] = set()  # (`constant_driven_signals`: woken at bootstrap)
        self._deferred_boot: set[str] = set()  # (drives at bootstrap: t=0 changes after its initial blocks)
        # Signal state captured just before the first pending drive — used by
        # settle() as the "previous" snapshot for edge detection.
        self._settle_snapshot: dict[str, Value] = {}

        # True once settle() has run its one-time combinational-always
        # bootstrap (see settle()'s own comment for why this can't just
        # happen unconditionally in elaborate()/__init__).
        self._combo_bootstrapped = False
        self._own_changes: dict[str, int] = {}  # see _run_active_region

        # Optional callback fired after each time step completes
        # (all delta cycles resolved).  Signature: callback(scheduler)
        self._on_time_step: Callable[[Scheduler], None] | None = None
        self._trace_hub = None  # trace.TraceHub, created by the first trace session
        # Simulator's slot -> declared-address name for memory elements, for traces.
        self.memory_label: Callable[[str], str] | None = None
        self.real_signals: frozenset[str] = frozenset()  # (traces: sim/reals.py)
        self.vcd_timescale: str | None = None
        # $finish/$fatal ran this time step: complete the step, then stop
        # (see _run_active_region).
        self._finish_requested = False

    # ── Elaboration ──────────────────────────────────────────────

    def elaborate(self, module: Module) -> None:
        """Elaborate a module: create signal state and processes.

        Initializes all nets/variables to x, creates processes for
        continuous assigns, always blocks, and initial blocks.
        """
        # Build parameter environment for evaluating parametric dimensions/widths
        from .elaborate import _build_param_env, parameter_signal_width, x_parameter_values  # noqa: PLC0415

        param_env = _build_param_env(module)
        self._event_nets = event_net_expressions(module)

        # Register parameters as constant-valued signals -- first, since
        # declaration initializers may use them (they used to read x).
        for param in module.parameters:
            if param.name not in self.ctx._signals and param.default_value is not None:
                for p in module.parameters:
                    val = param_env.get(p.name)
                    if val is not None and p.name not in self.ctx._signals:
                        if isinstance(val, str):
                            # Byte-pack string parameters
                            int_val = 0
                            for ch in val:
                                int_val = (int_val << 8) | ord(ch)
                            width = parameter_signal_width(p, param_env, val)
                            self.ctx.write_signal(p.name, Value(int_val, width=width))
                        elif isinstance(val, int):
                            width = parameter_signal_width(p, param_env, val)
                            mask = (1 << width) - 1
                            self.ctx.write_signal(p.name, Value(val & mask, width=width))
                        if p.signed:
                            self.ctx._signal_signed[p.name] = True
                break
        for name, value in x_parameter_values(module, param_env).items():  # (x or z bits)
            if name not in self.ctx._signals:
                self.ctx.write_signal(name, value)

        # Enum member constants from typedefs -- first, so a variable's
        # initializer can name one (`st_t s = RUN;` read x). A signal of the
        # same name, written below, replaces it; so does a parameter, written
        # above (`localparam C = 4;` beside an imported enum's `C`: reference
        # read the member, -2; ivtest br_gh224).
        from .elaborate import _build_enum_env, signed_enum_members  # noqa: PLC0415

        enum_env = _build_enum_env(module)
        signed_members = signed_enum_members(module)
        params = {p.name for p in module.parameters}
        for name, (val, width) in enum_env.items():
            if name in params:
                continue
            mask = (1 << width) - 1
            self.ctx.write_signal(name, Value(val & mask, width=width))
            if name in signed_members:
                self.ctx._signal_signed[name] = True

        # Initialize signal state
        for net in module.nets:
            senv = _scoped_env(net.name, param_env)
            width = _range_width(net.width, senv)
            # Track non-zero base offset for correct bit/range indexing
            lsb = 0
            if net.width is not None:
                lsb_val = _const_int(net.width.lsb, senv)
                if lsb_val is not None:
                    lsb = lsb_val
            if net.dimensions:
                # Net array: wire [W-1:0] name [lo:hi]
                shape = _memory_shape(net.dimensions, width, senv, net.packed_dim_count)
                if shape is not None:
                    depth, elem_width = shape
                    if lsb != 0:
                        self.ctx._memory_bases[net.name] = lsb
                    init = Value.z(elem_width) if starts_floating(net) else Value.x(elem_width)
                    mem_data = [init for _ in range(depth)]
                    self.ctx._memories[net.name] = (mem_data, elem_width)
                    self.ctx._memory_names.add(net.name)
                    if net.signed:
                        self.ctx._signal_signed[net.name] = True  # (its elements are signed)
                    continue
            if lsb != 0:
                self.ctx._signal_bases[net.name] = lsb
            init = self._eval_initial_value(net.initial_value, width)
            self.ctx.write_signal(net.name, init)
            if net.signed:
                self.ctx._signal_signed[net.name] = True

        for var in module.variables:
            senv = _scoped_env(var.name, param_env)
            width = _var_width(var, senv)
            # Track non-zero base offset for correct bit/range indexing
            lsb = 0
            if var.width is not None:
                lsb_val = _const_int(var.width.lsb, senv)
                if lsb_val is not None:
                    lsb = lsb_val
            if var.dimensions:
                # Memory array: reg [W-1:0] mem [lo:hi]
                shape = _memory_shape(var.dimensions, width, senv, var.packed_dim_count)
                if shape is not None:
                    depth, elem_width = shape
                    if lsb != 0:
                        self.ctx._memory_bases[var.name] = lsb
                    # A 2-state memory (`byte m [0:3]`) starts at 0.
                    init = Value(0, width=elem_width) if is_two_state(var) else Value.x(elem_width)
                    if starts_floating(var):
                        init = Value.z(elem_width)
                    mem_data = [init for _ in range(depth)]
                    self.ctx._memories[var.name] = (mem_data, elem_width)
                    self.ctx._memory_names.add(var.name)
                    if var.signed:
                        self.ctx._signal_signed[var.name] = True  # (its elements are signed)
                    continue
            if lsb != 0:
                self.ctx._signal_bases[var.name] = lsb
            init = self._eval_initial_value(var.initial_value, width)
            self.ctx.write_signal(var.name, init)
            if var.signed:
                self.ctx._signal_signed[var.name] = True

        for port in module.ports:
            senv = _scoped_env(port.name, param_env)
            width = _range_width(port.width, senv)
            # Track non-zero base offset for correct bit/range indexing
            lsb = 0
            if port.width is not None:
                lsb_val = _const_int(port.width.lsb, senv)
                if lsb_val is not None:
                    lsb = lsb_val
            already_registered = port.name in self.ctx._signals or port.name in self.ctx._memories
            if getattr(port, "dimensions", None) and not already_registered:
                # 2-D packed-array port (`input logic [3:0][17:0] foo`):
                # register as a memory the same way a same-shaped net/var
                # already does above, rather than falling through to
                # write_signal() below and silently registering it as a
                # plain `width`-bit (i.e. only the innermost dimension)
                # scalar -- which made `foo[i]` a *bit* select into that
                # truncated scalar instead of an element select.
                shape = _memory_shape(port.dimensions, width, senv, port.packed_dim_count)
                if shape is not None:
                    depth, elem_width = shape
                    if lsb != 0:
                        self.ctx._memory_bases[port.name] = lsb
                    mem_data = [Value.x(elem_width) for _ in range(depth)]
                    self.ctx._memories[port.name] = (mem_data, elem_width)
                    self.ctx._memory_names.add(port.name)
                    if port.signed:
                        self.ctx._signal_signed[port.name] = True  # (its elements are signed)
                    continue
            if getattr(port, "dimensions", None):
                if lsb != 0:
                    self.ctx._memory_bases[port.name] = lsb
            elif lsb != 0:
                self.ctx._signal_bases[port.name] = lsb
            # Only create if not already created by net/var
            if port.name not in self.ctx._signals:
                # An ANSI-style inline initializer (`output reg foo = 1;`) is
                # a legitimate Verilog-2001+ initial value for an output/inout
                # port, equivalent to `initial foo = 1;` -- apply it here, the
                # same way net/var initial values are applied above. Input
                # ports carrying a default_value are a *different*, SV-only
                # feature (the value an unconnected instance port falls back
                # to) that real hardware can't apply to an externally-driven
                # signal; `check_input_port_init` already warns about that
                # case, so it's deliberately excluded here.
                if port.direction != PortDirection.INPUT and port.default_value is not None:
                    init = self._eval_initial_value(port.default_value, width)
                else:
                    init = Value.x(width)
                self.ctx.write_signal(port.name, init)
            if port.signed:
                self.ctx._signal_signed[port.name] = True

        # Register struct type information for field access
        from .elaborate import _build_struct_env  # noqa: PLC0415

        _type_map, struct_signal_map = _build_struct_env(module)
        self.ctx._struct_type_map.update(_type_map)
        self.ctx._struct_types.update(struct_signal_map)

        # Create continuous assign processes
        self._constant_driven = constant_driven_signals(module)
        for assign in module.continuous_assigns:
            sens = _collect_reads(assign.rhs)
            proc = ContinuousProcess(assign, sens)
            position = len(self._continuous_procs)
            self._continuous_procs.append(proc)
            self._register_sensitivity(proc, sens)
            for name in sens:
                self._sig_to_continuous.setdefault(name, []).append(position)

        # Create always block processes
        for block in module.always_blocks:
            timing = _has_timing(block.body)
            event_controlled = timing and bool(block.sensitivity_list)
            starts_waiting = event_controlled or (timing and starts_with_event_control(block.body))
            if event_controlled:
                # (`always @(posedge clk) begin #1; ... end`: a coroutine
                # waiting on its own event control -- see timed_always_body.)
                block = AlwaysBlock(timed_always_body(block), keyword=block.keyword, loc=block.loc)
            sens, edges = _always_sensitivity(block)
            proc = AlwaysProcess(block, sens, edges, has_timing=timing)
            self._always_procs.append(proc)
            if timing and not block.sensitivity_list:
                # always #5 clk = ~clk — timing-controlled, no sensitivity
                (self._event_timing_procs if starts_waiting else self._timing_procs).append(proc)
            elif block.sensitivity_type == SensitivityType.COMBINATIONAL:
                # A flattened child's instance prefix (`u8` of `u8.w6`) isn't
                # a signal; every write in that instance dirties it, which
                # would wake the block without any of its inputs changing.
                sens -= {
                    name
                    for name in sens
                    if name not in self.ctx._signals
                    and name not in self.ctx._memories
                    and any(other.startswith(name + ".") for other in sens)
                }
                proc.sensitivity = sens
                self._combo_procs.append(proc)
                self._combo_proc_set.add(proc)
                not_written = set(sens)
                _collect_stmt_writes(block.body, not_written)  # (removes the written names)
                proc.self_sens = frozenset(sens - not_written)
            else:
                self._seq_procs.append(proc)
                self._seq_edge_names.update(edges)
                for name, edge in edges.items():
                    for direction in ("posedge", "negedge") if edge == "edge" else (edge,):
                        self._edge_to_seq_procs.setdefault((name, direction), []).append(proc)
            self._register_sensitivity(proc, sens)

        # Create initial block processes
        for block in module.initial_blocks:
            proc = InitialProcess(block)
            self._initial_procs.append(proc)

        # Populate function/task lookup maps on the executor
        for func in module.functions:
            self.executor._function_map[func.name] = func
            self.ctx._functions[func.name] = func
        for task in module.tasks:
            self.executor._task_map[task.name] = task

        # Declarations and function signatures are complete; their expression
        # signedness is now stable for this module's evaluation context.
        self.ctx._expr_signed_cache = {}

        # Bootstrap: evaluate all continuous assigns until stable so that
        # zero-sensitivity assigns (e.g. constant literals in instance port
        # connections) are initialised before any settle() call.
        # settle() uses _run_dirty_continuous_assigns which skips assigns
        # with empty sensitivity sets; without this they stay X forever in
        # step-based sims that never call run().
        for _ in range(self.delta_limit):
            if not self._run_continuous_assigns():
                break

        # NOTE: a matching "bootstrap combinational always blocks once at
        # elaborate() time" fix (mirroring the continuous-assign bootstrap
        # just above, for the same reason: `run()` already does this
        # unconditionally on every call, but a caller that only ever calls
        # settle() -- never run() -- never reaches it, so a combinational
        # block entirely "downstream" of signals nothing ever externally
        # drives stays stuck at its default x value forever under
        # settle()-only usage, while Icarus/`run()`-based usage correctly
        # evaluate it once at simulation start) was attempted here and
        # REVERTED: unconditionally running every combinational block at
        # elaborate() time, before any real stimulus is ever applied,
        # broke `test_forever_loop_cross` (a module with a genuinely
        # infinite combinational forever loop, meant to be triggered only
        # later via explicit stimulus/settle() calls -- this fix made it
        # fire during elaborate() instead) and an analogous compiled-
        # engine attempt caused native crashes in division-heavy designs
        # (dividing against genuinely undriven/uninitialized operands at
        # construction time). This needs a more careful, narrower fix than
        # "run everything unconditionally" -- e.g. only bootstrapping
        # combinational processes that are provably unreachable from any
        # input port, or deferring the bootstrap to the first settle()
        # call instead of elaborate() -- not attempted here. The gap this
        # note describes therefore remains open in all four engines.

    def _eval_initial_value(self, init_expr: object, width: int) -> Value:
        """Evaluate an initial_value expression, returning Value.x if absent."""
        if init_expr is None:
            return Value.x(width)
        try:
            # In the declaration's width context, like an assignment (it used
            # to be self-determined: `reg [7:0] r = -3'b001;` gave 07, not ff).
            v = self.evaluator.eval(init_expr, self.ctx, width=width)
            if v.width < width and _expr_signed(init_expr, self.ctx):
                v = v.sign_extend(width)
            return v.resize(width) if v.width != width else v
        except Exception:
            return Value.x(width)

    def _register_sensitivity(self, proc: Process, signals: set[str]) -> None:
        """Register a process as sensitive to a set of signals."""
        for name in signals:
            if name not in self._sig_to_procs:
                self._sig_to_procs[name] = []
            self._sig_to_procs[name].append(proc)

    # ── Main simulation loop ─────────────────────────────────────

    def run(self, *, max_time: int = 1_000_000) -> None:
        """Run the simulation until completion or max_time.

        Steps:
        1. Schedule initial processes at t=0
        2. Process external drive_signal() changes (edge detection)
        3. Evaluate all continuous assigns at t=0
        4. Run the event loop: Active → NBA → Delta → Advance
        """
        # Schedule initial blocks at t=0 (only on first call), after the timed
        # `always @(...)` blocks: those wait on their event control before an
        # initial block's `reset = 1` (as Icarus; it was missed, ivtest
        # disable3.6A). An `always` with no event control starts after them
        # (`always #10`, ivtest pr243).
        for proc in self._event_timing_procs:
            if proc.state == ProcessState.IDLE:
                self.event_queue.schedule(0, proc)
        for proc in self._initial_procs:
            if proc.state == ProcessState.IDLE:
                self.event_queue.schedule(0, proc)

        # Schedule always blocks with timing at t=0 (e.g. always #5 clk = ~clk)
        for proc in self._timing_procs:
            if proc.state == ProcessState.IDLE:
                self.event_queue.schedule(0, proc)

        # Process external drive_signal() changes: detect edges and
        # trigger posedge/negedge-sensitive always blocks.
        self._process_external_drives()

        # (Drives before the first run() wake the combinational blocks reading
        # them, or reading what they drive through continuous assigns -- not
        # as edges. The fan-out goes first: after the full pass below, `s` of
        # `assign s = i;` is already settled, so `always @* o = s;` never woke.)
        bootstrapping = not self._combo_bootstrapped
        drives: set[str] = set()
        if bootstrapping:
            drives = set(self._pending_drives) | self._constant_drives()
            self._pending_drives.clear()
            if drives:
                for _ in range(self.delta_limit):
                    if not self._run_dirty_continuous_assigns(drives):
                        break

        # Bootstrap: evaluate all continuous assigns until stable
        for _ in range(self.delta_limit):
            if not self._run_continuous_assigns():
                break

        # Bootstrap: evaluate combinational always blocks once at t=0 (on the
        # first run()/settle() only -- they used to run again on every run()
        # call, an extra activation each time, and their changes weren't
        # propagated).
        if bootstrapping:
            self._combo_bootstrapped = True
            self._bootstrap_combos(drives=drives, defer=self.event_queue.peek_time() == 0)

        # Start the $dumpvars trace session, if an initial block requested one.
        start_dump(self, self.executor)

        # Run the event loop
        self._run_time_step(max_time)

        # Save signal snapshot for external drive detection on next run()
        self._last_run_signals = self._snapshot_signals()

    def simulation_ended(self) -> bool:
        """Whether nothing is left to run: ``$finish`` ran (which empties the
        queue) or no event remains."""
        return self.event_queue.is_empty()

    def run_final_blocks(self, blocks: list[InitialBlock]) -> None:
        """Run the bodies of final blocks, in order, at the current time: a
        ``$finish`` in one ends them all (IEEE 1800 9.2.3)."""
        self.executor.time = self.time
        self.ctx.time = self.time
        for block in blocks:
            try:
                self.executor.execute(block.body, self.ctx)
            except StopExecution:
                self._finish_requested = True
                break
        self.display_output.extend(self.executor.display_output)
        self.executor.display_output.clear()

    def run_step(self) -> bool:
        """Advance simulation by one time step.

        Pops all events at the next scheduled time, executes them, and runs
        the delta cycle loop to convergence.  Returns True if simulation
        should continue, False if finished (empty queue).
        """
        if self.event_queue.is_empty():
            return False
        next_time = self.event_queue.peek_time()
        if next_time is None:
            return False
        result = self._run_single_step(next_time)
        # (This step's output now: it was collected at the start of the next
        # step, so the last step's -- a final `$monitor` line -- never was.)
        self.display_output.extend(self.executor.display_output)
        self.executor.display_output.clear()
        # Refresh the "last run" snapshot so that subsequent run() calls
        # (e.g. _settle_current_time) do not misidentify simulation-internal
        # signal changes (clock edges, NBA results) as externally-driven
        # changes and re-trigger sequential always blocks.
        self._last_run_signals = self._snapshot_signals()
        return result

    def _process_external_drives(self) -> None:  # noqa: PLR0912
        """Process signal changes from external drive_signal() calls.

        Compares current signal state against the snapshot saved at the
        end of the previous run() call. Any differences are treated as
        externally-driven changes: continuous assigns are propagated,
        edge-sensitive always blocks (posedge/negedge) are triggered,
        and event-waiting processes are checked.
        """
        if not self._last_run_signals:
            return

        # Find signals that changed since last run() completed
        old_signals = self._last_run_signals
        drive_dirty: set[str] = set()
        for name, old_val in old_signals.items():
            new_val = self.ctx._signals.get(name)
            if new_val is not None and (old_val.val != new_val.val or old_val.mask != new_val.mask):
                drive_dirty.add(name)
        # Memories aren't in the snapshot: take the driven ones from
        # drive_signal() (consumed here, so settle() doesn't wake them again).
        driven_memories = {name for name in self._pending_drives if name in self.ctx._memories}
        self._pending_drives -= driven_memories
        drive_dirty |= driven_memories

        if not drive_dirty:
            return

        # Propagate driven signal changes through continuous assigns
        for _ in range(self.delta_limit):
            if not self._run_dirty_continuous_assigns(drive_dirty):
                break

        # Recompute full dirty set after CA propagation
        all_dirty: set[str] = set(driven_memories)
        for name, old_val in old_signals.items():
            new_val = self.ctx._signals.get(name)
            if new_val is not None and (old_val.val != new_val.val or old_val.mask != new_val.mask):
                all_dirty.add(name)

        if not all_dirty:
            return

        # Use pre-drive snapshot as "previous" for edge detection
        self._prev_signals = old_signals
        self._edge_changed.clear()
        self._triggered_seq_procs = set()

        # Collect triggered processes (combo + sequential with edge detection)
        triggered = self._collect_triggered(all_dirty, all_dirty)

        if triggered:
            # Run triggered processes and full delta cycle loop
            self._run_deltas(self._run_active_region(triggered), "during drive processing")

        # Wake up event-waiting processes (coroutine @(posedge clk))
        if self._event_waiting:
            self._check_event_waiting()

    def _run_time_step(self, max_time: int) -> None:
        """Process the event queue until empty or max_time exceeded."""
        while not self.event_queue.is_empty():
            next_time = self.event_queue.peek_time()
            if next_time is None:
                break
            if next_time > max_time:
                break
            if not self._run_single_step(next_time):
                break

        # Collect display output. (A pending `$write` is a line in progress:
        # WRITE_MARK keeps it open in the DisplayLog, so the next text
        # continues it, as on vm -- it used to end the entry there, and a
        # `$write` after this run() began a new one: ivtest mem1.)
        if self.executor._write_buffer:
            self.executor.display_output.append(self.executor._write_buffer + WRITE_MARK)
            self.executor._write_buffer = ""
        self.display_output.extend(self.executor.display_output)
        self.executor.display_output.clear()

        flush_dump(self.executor)

    def _run_single_step(self, next_time: int) -> bool:
        """Process one time step at *next_time*. Returns True to continue."""
        self.time = next_time
        self.executor.time = self.time
        self.ctx.time = self.time

        # Snapshot signals at start of time step for edge detection
        self._prev_signals = self._snapshot_signals()
        self._edge_changed.clear()
        self._triggered_seq_procs = set()

        # Pop and execute all processes at this time
        procs = self.event_queue.pop_at(self.time)
        if self.time == 0 and len(procs) > 1:
            # A forked Clock's first rise goes after the initial blocks, as
            # `#0 clk = 1` would in Icarus and as vm/compiled run them (their
            # initials run at bootstrap, before the queue). fork() queues it
            # first, so `initial clk = 0;` used to undo it within the step:
            # no posedge at t=0, and every clocked block lagged one edge. It
            # runs after this batch's own `#0`s too (`start_order`'s guard is
            # set by one): queued again, behind them.
            clocks = [p for p in procs if hasattr(p, "sig_name") and hasattr(p, "value")]
            if clocks and len(clocks) < len(procs):
                procs = [p for p in procs if not (hasattr(p, "sig_name") and hasattr(p, "value"))]
                for clock in clocks:
                    self.event_queue.schedule(0, clock)
        active_dirty = self._run_active_region(procs)
        if self._deferred_boot:
            active_dirty |= self._deferred_boot
            self._deferred_boot = set()

        self._run_deltas(active_dirty, f"at t={self.time}")

        # Wake up event-waiting processes (@(posedge clk), etc.)
        if self._event_waiting:
            self._check_event_waiting()

        # A $dumpvars/$dumpoff/... executed during this step (e.g. after a delay).
        if self.executor._dump_request is not None or self.executor._dump_ctl:
            start_dump(self, self.executor)

        # $monitor/$strobe, after the step's last event (see executor.postponed).
        if self.executor.has_postponed and (self._finish_requested or self.event_queue.peek_time() != self.time):
            self.executor.postponed()

        # Fire time-step callback (all delta cycles resolved).
        # If the callback drives signals (e.g. an AXI responder), propagate
        # those changes through continuous assigns immediately.  Without this,
        # struct-packed TBs like ``assign dst_resp = {..., dst_b_valid, ...}``
        # would not update until the next sim.run() call, because run_step()
        # takes its snapshot *after* this callback and _process_external_drives
        # would therefore see no change.
        if self._on_time_step is not None:
            _pre_cb = self._snapshot_signals()
            self._on_time_step(self)
            _cb_dirty: set[str] = {
                name
                for name, pre_val in _pre_cb.items()
                if (cur := self.ctx._signals.get(name)) is not None
                and (cur.val != pre_val.val or cur.mask != pre_val.mask)
            }
            if _cb_dirty:
                for _ in range(self.delta_limit):
                    if not self._run_dirty_continuous_assigns(_cb_dirty):
                        break

        # If the on_time_step callback left pending external drives, the
        # _settle_snapshot may predate this time step (e.g. captured at a
        # prior negedge).  Refresh it to the current post-step state so
        # that a subsequent settle() call doesn't see a spurious clock edge
        # and re-trigger always_ff blocks that already ran this step.
        if self._pending_drives:
            self._settle_snapshot = self._snapshot_signals()

        if self._finish_requested:
            self.event_queue._queue.clear()
            return False
        return True

    def _run_active_region(self, procs: list[Process]) -> set[str]:
        """Execute a list of processes. Returns set of dirty signal names."""
        # Track which signals are written and their original values.
        # After all processes run, we compare finals against originals
        # to build the TRUE dirty set (handles A=0; A=1 correctly).
        originals: dict[str, Value | None] = {}
        self.ctx._originals = originals
        signals = self.ctx._signals
        # IEEE 1364-2005 9.7.5: an `always @*` block isn't waiting at its event
        # control while it runs, so its own change to a signal it reads
        # doesn't re-trigger it. `own[name] = (proc id, value)`: a change
        # only that process made this region (nothing else wrote the signal
        # before it; a later writer leaves a different value object, checked
        # below -- not detectable for a memory, two processes writing one
        # memory being unusual). It used to re-run until its own writes
        # settled (Icarus and compiled ran it once).
        own: dict[str, tuple[int, Value | None]] = {}

        for proc in procs:
            self_sens = proc.self_sens if type(proc) is AlwaysProcess else ()
            if self_sens:
                unwritten = [name for name in self_sens if name not in originals]
            try:
                self._execute_process(proc)
                if self.executor._disables:
                    self._apply_disables()
            except StopExecution:
                # $finish/$fatal stops this process at once, but the time
                # step completes -- other processes triggered at this time
                # still run, NBAs are applied, combinational logic settles --
                # and the simulation then ends (_run_single_step), as in
                # Icarus. (This used to clear the queue and return here,
                # skipping every later process of the step.)
                self._finish_requested = True
            except SuspendExecution as e:
                if isinstance(proc, AlwaysProcess):
                    proc.suspend_info = e
                if e.delay is not None and e.delay > 0:
                    self.event_queue.schedule(self.time + e.delay, proc)
            if self_sens:
                # The first writer this region (memories included: a memory
                # write records a placeholder original, its value lives
                # elsewhere -- `None` here).
                for name in unwritten:
                    if name in originals:
                        own[name] = (proc.id, signals.get(name))

        self.ctx._originals = None
        self._own_changes = {name: pid for name, (pid, val) in own.items() if signals.get(name) is val}

        # Build dirty set: signals whose FINAL value differs from original.
        dirty: set[str] = set()
        for name, orig in originals.items():
            final = signals.get(name)
            if orig is None or final is None:
                dirty.add(name)
            elif orig.val != final.val or orig.mask != final.mask:
                dirty.add(name)

        # Run only the continuous assigns whose inputs changed
        if dirty:
            for _ in range(self.delta_limit):
                if not self._run_dirty_continuous_assigns(dirty):
                    break

        # Collect display output
        self.display_output.extend(self.executor.display_output)
        self.executor.display_output.clear()

        return dirty

    def _execute_process(self, proc: Process) -> None:
        """Execute a single process."""
        ptype = type(proc)

        if ptype is AlwaysProcess:
            if proc.has_timing:
                # Coroutine-style execution for always blocks with timing
                proc.state = ProcessState.ACTIVE
                if proc._coroutine is None:
                    proc._coroutine = self.executor.process_coroutine(proc.block.body, self.ctx, proc)
                try:
                    suspend = self._resume(proc, proc._coroutine)
                    self._schedule_suspend(proc, suspend)
                except StopIteration:
                    # Always blocks restart: create new coroutine and reschedule
                    proc._coroutine = None
                    self.event_queue.schedule(self.time, proc)
                return
            proc.state = ProcessState.ACTIVE
            self.executor.execute(proc.block.body, self.ctx)
            proc.state = ProcessState.IDLE
            return

        if ptype is ContinuousProcess:
            lhs_w = self.executor._lhs_width(proc.assign.lhs, self.ctx)
            rhs_val = self.evaluator.eval(proc.assign.rhs, self.ctx, width=lhs_w)
            # Use the width already computed for evaluation.
            if rhs_val.width < lhs_w and _expr_signed(proc.assign.rhs, self.ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self.executor._write_target(proc.assign.lhs, rhs_val, self.ctx, immediate=True)
            return

        if ptype is InitialProcess:
            proc.state = ProcessState.ACTIVE
            if proc._coroutine is None:
                proc._coroutine = self.executor.process_coroutine(proc.block.body, self.ctx, proc)
            try:
                suspend = self._resume(proc, proc._coroutine)
                self._schedule_suspend(proc, suspend)
            except StopIteration:
                proc.state = ProcessState.DONE
            return

        # Handle clock toggle (duck-typed, not a real Process)
        if hasattr(proc, "sig_name") and hasattr(proc, "value"):
            self.ctx.write_signal(proc.sig_name, proc.value)
            return

    def _resume(self, proc: Process, coro: Generator[SuspendExecution, None, None]) -> SuspendExecution:
        """Run *proc*'s coroutine to its next suspension: on, or out of the
        block another process disabled (`_apply_disables`)."""
        if not self._disabled or proc not in self._disabled:
            return next(coro)
        target = self._disabled.pop(proc)
        self._cancel_wakes(proc)  # (its wake from `_apply_disables`, if this run came first)
        return coro.throw(DisableBlock(target))

    def _apply_disables(self) -> None:
        """Resume each process a ``disable`` statement left inside a block it
        names (`StatementExecutor.take_disables`), at this time, out of that
        block: its delay or event wait is cancelled. (Every engine rejected a
        ``disable`` of another process's block: a testbench stopping a
        watchdog, ivtest sdw_dsbl, pr540.)"""
        for proc, target in self.executor.take_disables():
            if not isinstance(proc, Process) or proc in self._disabled:
                continue
            self._cancel_wakes(proc)
            self._disabled[proc] = target
            self.event_queue.schedule(self.time, proc)

    def _cancel_wakes(self, proc: Process) -> None:
        queue = self.event_queue._queue
        if any(event.process is proc for event in queue):
            queue[:] = [event for event in queue if event.process is not proc]
            heapq.heapify(queue)
        if any(entry[0] is proc for entry in self._event_waiting):
            self._event_waiting = [entry for entry in self._event_waiting if entry[0] is not proc]

    def _schedule_suspend(self, proc: Process, suspend: SuspendExecution) -> None:
        """Schedule a process based on its suspension reason (delay or event)."""
        if suspend.delay is not None:
            if suspend.delay > 0:
                self.event_queue.schedule(self.time + suspend.delay, proc)
            else:
                self.event_queue.schedule(self.time, proc)
        elif suspend.events:
            # @(posedge clk), @(negedge clk), @(a or b), etc.
            edge_dict: dict[str, str] = {}
            for edge in suspend.events:
                if isinstance(edge, SensitivityEdge) and isinstance(edge.signal, Identifier):
                    add_edge(edge_dict, edge.signal.name, edge.edge if edge.edge in ("posedge", "negedge") else "level")
            if edge_dict:
                # (Compared with the values now, not the step's start: a change
                # made before this process armed `@r` in the same step used to
                # wake it -- `r = 0; go = 1;` then `wait (go); @r`.)
                values = self._wait_values(edge_dict)
                for name in edge_dict.keys() & self._event_nets.keys():
                    # (The net's expression now: `event_net_expressions`.)
                    net = self.ctx._signals.get(name)
                    if net is not None:
                        value = self.evaluator.eval(self._event_nets[name], self.ctx, width=net.width)
                        values[name] = value.resize(net.width) if value.width != net.width else value
                self._event_waiting.append((proc, edge_dict, values))
            else:
                # Empty event list — reschedule next delta
                self.event_queue.schedule(self.time, proc)

    def _operands_unchanged(self, proc: ContinuousProcess) -> bool:
        """Whether *proc*, an assign calling a user function, would run with
        the operand values of its last run; if not, record the new ones. Such
        an assign runs once per change of an operand, as in Icarus: the
        settling passes ran it again while anything changed (to the delta
        limit for `{0{f(0)}}, f(0)}` with `f` counting its calls in a module
        variable: ivtest concat4; twice per change, br948)."""
        names = proc.impure_inputs
        if names is None:
            return False
        signals = self.ctx._signals
        values = []
        for name in names:
            value = signals.get(name)
            if value is None:
                return False  # (a memory, a hierarchical name: always run)
            values.append((value.val, value.mask, value.width))
        current = tuple(values)
        if current == proc.last_inputs:
            return True
        proc.last_inputs = current
        return False

    def _run_continuous_assigns(self) -> bool:
        """Re-evaluate all continuous assigns. Returns True if any changed."""
        changed = False
        for proc in self._continuous_procs:
            if self._operands_unchanged(proc):
                continue
            old = self._read_lhs(proc.assign.lhs)
            if self.executor._copy_whole_memory(proc.assign.lhs, proc.assign.rhs, self.ctx, immediate=True):
                new = self._read_lhs(proc.assign.lhs)
                if old is not None and new is not None and (old.val != new.val or old.mask != new.mask):
                    changed = True
                continue
            if self.executor._assign_pattern_to_memory(proc.assign.lhs, proc.assign.rhs, self.ctx, immediate=True):
                new = self._read_lhs(proc.assign.lhs)
                if old is not None and new is not None and (old.val != new.val or old.mask != new.mask):
                    changed = True
                continue
            lhs_w = self.executor._lhs_width(proc.assign.lhs, self.ctx)
            rhs_val = self.evaluator.eval(proc.assign.rhs, self.ctx, width=lhs_w)
            if rhs_val.width < lhs_w and _expr_signed(proc.assign.rhs, self.ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self.executor._write_target(proc.assign.lhs, rhs_val, self.ctx, immediate=True)
            new = self._read_lhs(proc.assign.lhs)
            if old is not None and new is not None:
                if old.val != new.val or old.mask != new.mask:
                    changed = True
        return changed

    def _run_dirty_continuous_assigns(self, dirty: set[str]) -> bool:
        """Re-evaluate only continuous assigns whose inputs overlap *dirty*.

        This is a targeted version of ``_run_continuous_assigns`` that skips
        assigns whose read-set is disjoint from the set of signals that
        changed.  For designs with many continuous assigns this is a large
        win because most assigns are unaffected by any given state change.
        """
        changed = False
        candidates: set[int] = set()
        # For a tiny network, scanning in declaration order costs less than
        # building a candidate heap and still checks each process sensitivity.
        dense = len(self._continuous_procs) <= 8
        threshold = max(1, (len(self._continuous_procs) + 3) // 4)
        if not dense:
            for name in dirty:
                affected = self._sig_to_continuous.get(name, ())
                if len(affected) >= threshold:
                    dense = True
                    break
                candidates.update(affected)
                if len(candidates) >= threshold:
                    dense = True
                    break
        pending = [] if dense else list(candidates)
        if pending:
            heapq.heapify(pending)

        def indexed_positions():
            while pending:
                yield heapq.heappop(pending)

        def mark_outputs(lhs: Expression, current_position: int) -> None:
            # A newly changed output can activate a later assignment during
            # this same declaration-order pass. Earlier assignments still
            # wait for the caller's next convergence pass, as before.
            for name in _lhs_base_names(lhs):
                if name in dirty:
                    continue
                dirty.add(name)
                for position in self._sig_to_continuous.get(name, ()):
                    if position > current_position and position not in candidates:
                        candidates.add(position)
                        heapq.heappush(pending, position)

        positions = range(len(self._continuous_procs)) if dense else indexed_positions()
        for current_position in positions:
            proc = self._continuous_procs[current_position]
            if not proc.sensitivity.intersection(dirty) or self._operands_unchanged(proc):
                continue
            lhs = proc.assign.lhs
            if type(lhs) is Identifier and not lhs.hierarchy and lhs.name not in self.ctx._memory_names:
                old_signal = self.ctx._signals.get(lhs.name)
                if old_signal is not None:
                    # Ordinary scalar/wire targets already have their width
                    # and old value in signal storage. Keep _write_target so
                    # region bookkeeping and value resizing stay identical.
                    lhs_w = old_signal.width
                    rhs = proc.assign.rhs
                    rhs_val = self.evaluator.eval(rhs, self.ctx, width=lhs_w)
                    if rhs_val.width < lhs_w and _expr_signed(rhs, self.ctx):
                        rhs_val = rhs_val.sign_extend(lhs_w)
                    self.executor._write_target(lhs, rhs_val, self.ctx, immediate=True)
                    new_signal = self.ctx._signals[lhs.name]
                    if old_signal.val != new_signal.val or old_signal.mask != new_signal.mask:
                        changed = True
                        if dense:
                            dirty.add(lhs.name)
                        else:
                            mark_outputs(lhs, current_position)
                    continue
            old = self._read_lhs(proc.assign.lhs)
            # A bare memory-to-memory Identifier continuous assign (e.g. a
            # whole-array port connection, `assign u.imd_val_q_i =
            # imd_val_q_full;`) is handled via a direct per-INDEX copy
            # here -- NOT by evaluating the RHS as a flat value
            # (`_read_whole_memory`) and re-splitting it into the LHS
            # (`_write_whole_memory`) below. Those two helpers each
            # independently assume the memory's highest Python-list index
            # is its MSB-most slice -- correct for a descending-declared
            # array (`foo [3:0]`) but WRONG for an ascending-declared one
            # (`foo [4]`/`foo [0:3]`, per IEEE 1800's `[size]` shorthand
            # SS7.4.2, index 0 is logically "first"/outer) -- round-
            # tripping through flatten-then-unflatten SWAPS a connected
            # pair's lanes whenever the two sides declare OPPOSITE
            # directions (confirmed wrong for a real design connecting an
            # ascending-declared `[2]`-shorthand wrapper array to a
            # descending-declared DUT port of the same depth/width).
            # `_copy_whole_memory`'s direct per-index copy sidesteps the
            # whole question -- it never repacks through a shared flat
            # bit-vector at all, so it's correct regardless of either
            # side's declared direction.
            if self.executor._copy_whole_memory(proc.assign.lhs, proc.assign.rhs, self.ctx, immediate=True):
                new = self._read_lhs(proc.assign.lhs)
                if old is not None and new is not None and (old.val != new.val or old.mask != new.mask):
                    changed = True
                    if dense:
                        dirty.update(_lhs_base_names(proc.assign.lhs))
                    else:
                        mark_outputs(proc.assign.lhs, current_position)
                continue
            # `arr = '{a, b, ...};` (unkeyed positional assignment pattern)
            # whole-memory LHS -- same reasoning as `_copy_whole_memory`
            # just above, but for a pattern RHS rather than a bare
            # Identifier RHS. See `_assign_pattern_to_memory`'s own
            # docstring; confirmed wrong for the real `ibex_ex_block` RTL,
            # `assign alu_imd_val_q = '{imd_val_q_i[0][31:0],
            # imd_val_q_i[1][31:0]};`.
            if self.executor._assign_pattern_to_memory(proc.assign.lhs, proc.assign.rhs, self.ctx, immediate=True):
                new = self._read_lhs(proc.assign.lhs)
                if old is not None and new is not None and (old.val != new.val or old.mask != new.mask):
                    changed = True
                    if dense:
                        dirty.update(_lhs_base_names(proc.assign.lhs))
                    else:
                        mark_outputs(proc.assign.lhs, current_position)
                continue
            lhs_w = self.executor._lhs_width(proc.assign.lhs, self.ctx)
            rhs_val = self.evaluator.eval(proc.assign.rhs, self.ctx, width=lhs_w)
            if rhs_val.width < lhs_w and _expr_signed(proc.assign.rhs, self.ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self.executor._write_target(proc.assign.lhs, rhs_val, self.ctx, immediate=True)
            new = self._read_lhs(proc.assign.lhs)
            if old is not None and new is not None:
                if old.val != new.val or old.mask != new.mask:
                    changed = True
                    # Track the output as dirty too so downstream CAs are re-evaluated
                    if dense:
                        dirty.update(_lhs_base_names(proc.assign.lhs))
                    else:
                        mark_outputs(proc.assign.lhs, current_position)
        return changed

    def _read_lhs(self, lhs: Expression) -> Value | None:
        """Read the current value of an LHS target."""
        if isinstance(lhs, Identifier):
            if lhs.hierarchy:
                # Sub-field of a packed struct (e.g. axi_req.ar_valid,
                # axi_req.ar.addr).  The signal in ctx is the ancestor struct,
                # not the sub-field path.  Walk up the hierarchy to find the
                # nearest ancestor that exists in ctx so change detection sees
                # the whole-struct delta.
                full_name = ".".join(lhs.hierarchy) + "." + lhs.name
                v = self.ctx._signals.get(full_name)
                if v is not None:
                    return v
                parts = list(lhs.hierarchy)
                while parts:
                    candidate = ".".join(parts)
                    v = self.ctx._signals.get(candidate)
                    if v is not None:
                        return v
                    parts.pop()
            return self.ctx.read_signal(lhs.name)
        if isinstance(lhs, (BitSelect, RangeSelect, PartSelect)):
            # Use the evaluator's recursive select handling for scalar and
            # memory targets alike, including masks, bases, and bounds.
            # A target supported by the writer must also participate in
            # change detection so its downstream readers get scheduled.
            return self.evaluator.eval(lhs, self.ctx)
        if isinstance(lhs, Concatenation):
            # A concat-target LHS (`{a, b} = ...`, e.g. an instance output
            # port connected to `{tuser, tlast}`) previously fell through
            # to the final `return None` below -- with both `old` and
            # `new` None, every caller's `if old is not None and new is
            # not None:` guard (`_run_continuous_assigns`,
            # `_run_dirty_continuous_assigns`) silently skipped change
            # detection for it entirely. That meant a concat-LHS write was
            # NEVER recognized as a change, so `_run_dirty_continuous_assigns`
            # never added the concat's member signals (`tuser`/`tlast`) to
            # the dirty set (see `_lhs_base_names`, which already handles
            # `Concatenation` correctly and was the one piece already
            # right) -- any other continuous assign/always_comb reading
            # `tuser` downstream was never re-triggered, leaving it stuck
            # at its initial value (X) forever. Recurse per-part (reusing
            # every other case above, including nested BitSelect/RangeSelect
            # concat members) and concatenate the results, MSB-first,
            # matching `Concatenation`'s own value semantics.
            part_vals = [self._read_lhs(part) for part in lhs.parts]
            if any(v is None for v in part_vals):
                return None
            result = part_vals[0]
            for v in part_vals[1:]:
                result = result.concat(v)
            return result
        return None

    def _collect_triggered(self, dirty: set[str], others: Collection[str] = ()) -> list[Process]:
        """Collect processes that should run due to signal changes.

        - COMBINATIONAL always blocks are re-evaluated only when a signal
          in their inferred sensitivity set (RHS reads) has changed.
          This matches IEEE 1364-2005 ``always @*`` semantics.
        - SEQUENTIAL always blocks are triggered when their edge conditions
          (posedge/negedge) are met relative to the start of the time step.
          Each sequential process fires at most once per time step.
        """
        triggered: list[Process] = []
        # A combinational block's own change (last active region) doesn't
        # wake it -- unless something else (*others*: NBA updates) changed
        # the signal too.
        own = self._own_changes
        self._own_changes = {}
        if own and others:
            own = {name: pid for name, pid in own.items() if name not in others}
        # Bucket lengths give a cheap upper bound on candidate count. For
        # dense activity, skip set construction and use the original scan.
        if 4 * sum(len(self._sig_to_procs.get(name, ())) for name in dirty) >= len(self._combo_procs):
            combo_procs = self._combo_procs
        else:
            combo_candidates: set[AlwaysProcess] = set()
            for name in dirty:
                combo_candidates.update(
                    proc for proc in self._sig_to_procs.get(name, ()) if proc in self._combo_proc_set
                )
            combo_procs = sorted(combo_candidates, key=lambda proc: proc.id)
        for proc in combo_procs:
            hits = proc.sensitivity & dirty
            if hits and (not own or any(own.get(name) != proc.id for name in hits)):
                triggered.append(proc)

        # An edge from an earlier delta cycle can still fire a sequential block
        # relative to the snapshot taken at the start of this time step.
        self._edge_changed.update(dirty & self._seq_edge_names)
        fired_edges = {
            name: direction for name in self._edge_changed if (direction := self._edge_direction(name)) is not None
        }
        if not fired_edges:
            return triggered
        if len(fired_edges) == 1:
            name, direction = next(iter(fired_edges.items()))
            seq_procs = self._edge_to_seq_procs.get((name, direction), ())
        else:
            seq_candidates: set[AlwaysProcess] = set()
            for name, direction in fired_edges.items():
                seq_candidates.update(self._edge_to_seq_procs.get((name, direction), ()))
            seq_procs = sorted(seq_candidates, key=lambda proc: proc.id)
        triggered_seq = self._triggered_seq_procs
        for proc in seq_procs:
            if proc.state != ProcessState.DONE and id(proc) not in triggered_seq:
                triggered_seq.add(id(proc))
                triggered.append(proc)
        return triggered

    def _edge_direction(self, sig_name: str) -> str | None:
        """Return the signal's edge relative to this time step's snapshot."""
        old = self._prev_signals.get(sig_name)
        if old is None:
            return None
        new = self.ctx.read_signal(sig_name)
        old_bit = old.val & 1
        old_x = old.mask & 1
        if new.mask & 1:
            # 0->x is a posedge and 1->x a negedge (IEEE 1364 9.7.2); they
            # used to be ignored. Between x and z isn't.
            if old_x:
                return None
            return "negedge" if old_bit else "posedge"
        new_bit = new.val & 1
        if new_bit and (old_x or not old_bit):
            return "posedge"
        if not new_bit and (old_x or old_bit):
            return "negedge"
        return None

    def _snapshot_signals(self) -> dict[str, Value]:
        """Snapshot current signal values for change detection."""
        return dict(self.ctx._signals)

    def _check_event_waiting(self) -> None:
        """Schedule (at this time, the next step) the event-waiting processes
        whose edges fired after the step's delta loop (a time-step callback's
        drives)."""
        for proc in self._wake_event_waiting():
            self.event_queue.schedule(self.time, proc)

    def _run_deltas(self, active_dirty: set[str], where: str, *, wake: bool = True) -> None:
        """Settle a time step after its active region changed *active_dirty*.

        The NBA region runs only once the active region is empty (IEEE
        1364-2005 11.4): while blocking changes still trigger processes -- a
        UDP or `always` chain, a `-> ev`, an event-waiting process woken
        (*wake*: _wake_event_waiting) -- the NBAs stay queued. They used to be
        applied every delta, so a chain's later stages, and a process woken
        by an NBA, ran after them (ivtest udp_sched)."""
        delta = 0
        while active_dirty or self.executor.nba_queue:
            delta += 1
            if delta > self.delta_limit:
                raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded {where}")
            triggered = self._collect_triggered(active_dirty) if active_dirty else []
            if wake and self._event_waiting:
                triggered += self._wake_event_waiting()
            if not triggered:
                nba_dirty = self.executor.apply_nba(self.ctx)
                if not nba_dirty:
                    break
                for _ in range(self.delta_limit):
                    if not self._run_dirty_continuous_assigns(nba_dirty):
                        break
                triggered = self._collect_triggered(nba_dirty, nba_dirty)
                if wake and self._event_waiting:
                    triggered += self._wake_event_waiting()
            active_dirty = self._run_active_region(triggered) if triggered else set()

    def _wake_event_waiting(self) -> list[Process]:
        """The event-waiting processes whose edges fired, no longer waiting.
        The delta loop runs them with the processes the same changes trigger,
        before the NBA region: `initial @(posedge clk) $display(q)` reads the
        `q` an `always @(posedge clk) q <= d;` had before the edge, as in
        Icarus. (They used to run in a new step after the delta loop, reading
        the edge's NBA results.)"""
        woken: list[Process] = []
        still_waiting: list[tuple[Process, dict[str, str], dict[str, object]]] = []
        for proc, edge_dict, values in self._event_waiting:
            if self._event_edge_fired(edge_dict, values):
                woken.append(proc)
            else:
                # (The rest compare against now from here on: `clk` 1 -> 0 -> 1
                # over two deltas is a posedge in the second.)
                values.update(self._wait_values(values))
                still_waiting.append((proc, edge_dict, values))
        self._event_waiting = still_waiting
        return woken

    def _wait_values(self, names: Iterable[str]) -> dict[str, object]:
        """The values an event wait on *names* compares against: a signal's
        `Value`, a whole memory's words (as `(val, mask)` pairs: `@(mem)`,
        which a nested `@*` reading `mem[i]` lowers to, never woke)."""
        signals, memories = self.ctx._signals, self.ctx._memories
        out: dict[str, object] = {}
        for name in names:
            if name in signals:
                out[name] = signals[name]
            elif name in memories:
                out[name] = tuple((w.val, w.mask) for w in memories[name][0])
        return out

    def _event_edge_fired(self, edge_dict: dict[str, str], values: dict[str, object]) -> bool:
        """Check if any edge in an event edge dict fired since *values* were read."""
        memories = self.ctx._memories
        for sig_name, edge_type in edge_dict.items():
            old = values.get(sig_name)
            if old is None:
                continue
            if isinstance(old, tuple):  # (a whole memory: any word's change)
                if old != tuple((w.val, w.mask) for w in memories[sig_name][0]):
                    return True
                continue
            assert isinstance(old, Value)
            new = self.ctx.read_signal(sig_name)
            old_bit = old.val & 1
            old_x = (old.mask & 1) != 0
            new_bit = new.val & 1
            new_x = (new.mask & 1) != 0
            if edge_type != "level":
                if edge_matches(edge_type, old_bit, old_x, new_bit, new_x):
                    return True
            else:
                # Any change triggers level-sensitive events
                if old.val != new.val or old.mask != new.mask:
                    return True
        return False

    # ── Helpers ──────────────────────────────────────────────────

    def drive_signal(self, name: str, value: Value | int) -> None:
        """Drive a signal from outside (testbench use)."""
        if isinstance(value, int):
            old = self.ctx.read_signal(name)
            value = Value(value, width=old.width)
        if not self._pending_drives:
            # First drive since last settle/run — snapshot pre-drive state for
            # edge detection in settle().
            self._settle_snapshot = self._snapshot_signals()
        self.ctx.write_signal(name, value)
        self._pending_drives.add(name)
        # A memory element drive (`m[0]`) is a change to `m`, the name
        # sensitivity lists and internal writes use; without it an `always @*`
        # reading the memory never woke.
        bracket = name.find("[")
        if bracket > 0 and name.endswith("]") and name[:bracket] in self.ctx._memories:
            self._pending_drives.add(name[:bracket])

    def settle(self) -> None:
        """Propagate pending external drives through combinational logic.

        Runs continuous-assign and combinational-always fixpoint for any signals
        written by ``drive_signal()`` since the last ``settle()`` or ``run()``
        call, without advancing simulation time or consuming events.

        Use this instead of ``run(max_time=sim.time)`` or ``step_eval_now``
        when you want to observe combinational outputs immediately after driving
        inputs.
        """
        # One-time bootstrap: run every combinational always block once, on
        # the FIRST settle() call only (not in elaborate()/__init__ -- see
        # `notes` in git history for why an earlier attempt at construction
        # time was reverted: it ran designs with a genuinely infinite
        # combinational loop before the caller had a chance to construct
        # successfully and trigger it later, and ran designs reading
        # not-yet-driven operands before the caller had a chance to drive
        # real stimulus first). `run()` already does the equivalent
        # unconditionally on every call; a caller that only ever calls
        # settle() (never run()) never reached it: settle()'s own trigger
        # logic (`_collect_triggered`) only wakes a combinational block
        # whose sensitivity overlaps what's actually been driven, so a
        # block entirely "downstream" of signals that are never externally
        # driven (e.g. depending only on another always-block's output reg
        # that nothing else ever drives) never ran even once, leaving it
        # stuck at its default x initial value forever -- while a real
        # event-driven simulator (confirmed against Icarus) always
        # evaluates every combinational process at least once at
        # simulation start. Deferring to the first settle() call (rather
        # than construction) means any real stimulus the caller already
        # drove via drive_signal() beforehand is already reflected in
        # ctx -- exactly the normal `drive(...); drive(...); settle()`
        # usage pattern -- so a combinational block that genuinely depends
        # on real inputs sees their real values here, not undriven x.
        #
        # A single flat pass over `self._combo_procs` is not enough: it
        # runs each block exactly once in list order with no re-trigger,
        # so an inter-combo dependency (B reads A's output, but B appears
        # before A in the list) leaves B computed from A's stale/x value.
        # `run()` gets away with a single pass here because its own event
        # loop keeps going afterward and later re-triggers B for real; a
        # settle()-only caller has no such follow-up. So drive the
        # bootstrap's own output through the same trigger/re-run
        # convergence loop used below for real drives (confirmed necessary
        # by `test_axi_lite_regs_typed_cross_engine[reference]`, which has
        # exactly this kind of inter-combo dependency and hung/timed out
        # under a single-pass bootstrap).
        bootstrapped_now = False
        boot_dirty: set[str] = set()
        starting = not self._combo_bootstrapped  # (nothing has run or settled yet)
        if not self._combo_bootstrapped:
            self._combo_bootstrapped = True
            if self._combo_procs:
                bootstrapped_now = True
                # The drives' continuous-assign fan-out first, so the one
                # bootstrap pass sees it; the drive pass below then wakes no
                # combinational block (each just ran on current values -- it
                # used to run again, a second activation for one change).
                if self._pending_drives:
                    pre_dirty = set(self._pending_drives)
                    for _ in range(self.delta_limit):
                        if not self._run_dirty_continuous_assigns(pre_dirty):
                            break
                    boot_dirty = pre_dirty  # (for the drive pass: already propagated)
                self._bootstrap_combos("settle() bootstrap", drives=self._constant_drives())

        if not self._pending_drives:
            return

        drive_dirty: set[str] = set(self._pending_drives) | boot_dirty
        self._pending_drives.clear()

        # Use the pre-drive snapshot for edge detection so sequential blocks
        # fire correctly when a driven signal is a clock-like edge signal --
        # except before anything has started: a drive then sets a starting
        # value, not an edge (as before the first run(), and on compiled:
        # `drive("clk", 1); settle()` used to fire `@(posedge clk)` here only).
        if starting:
            # The drives' continuous fan-out (port wiring: `u.rst_n = rst_n`)
            # is a starting value too, settled before the baseline: a reset
            # driven low before start-up used to be a negedge on every
            # submodule's port net here, though not at the first run()
            # (vm, vm-fast and compiled fired it on both).
            for _ in range(self.delta_limit):
                if not self._run_dirty_continuous_assigns(drive_dirty):
                    break
            self._prev_signals = self._snapshot_signals()
            self._settle_snapshot = {}
        elif self._settle_snapshot:
            self._prev_signals = self._settle_snapshot
            self._settle_snapshot = {}
        self._edge_changed.clear()
        self._triggered_seq_procs = set()

        # Propagate driven signals through continuous assigns.
        # _run_dirty_continuous_assigns mutates drive_dirty to include outputs.
        for _ in range(self.delta_limit):
            if not self._run_dirty_continuous_assigns(drive_dirty):
                break

        # Collect and run triggered processes (combo + any edge-triggered seq)
        triggered = self._collect_triggered(drive_dirty, drive_dirty)
        if bootstrapped_now:
            started = set(self._start_procs())
            triggered = [proc for proc in triggered if proc not in started]
        if triggered:
            # (_run_active_region propagates blocking-assign outputs, e.g. an
            # always_comb writing a packed struct, through the CAs.)
            self._run_deltas(self._run_active_region(triggered), "during settle()", wake=False)

        # Update snapshot so the next run()/edge detection starts from settled state.
        self._last_run_signals = self._snapshot_signals()

    def _constant_drives(self) -> set[str]:
        """The signals continuous assignments of constants drive whose value
        isn't all x or z: the bootstrap wakes their combinational readers
        (`constant_driven_signals`)."""
        out: set[str] = set()
        for name in self._constant_driven:
            value = self.ctx._signals.get(name)
            if value is not None and value.mask != (1 << value.width) - 1:
                out.add(name)
        return out

    def _bootstrap_combos(self, where: str = "bootstrap", drives: Collection[str] = (), *, defer: bool = False) -> None:
        """Run every `always_comb`/`always_latch` block once (IEEE 1800-2017
        9.2.2.2.2), then settle the result through the ordinary
        trigger/NBA/delta loop (an inter-combo dependency -- B reads A's
        output, B ran first -- re-runs B). An `always @*` waits for its first
        change (IEEE 1364-2005 9.7.5, as in Icarus); it used to run too.
        *drives*: signals driven before this, whose readers run too (no edge
        detection: the drives were made before time 0's snapshot). *defer*:
        the drives are instead changes of time 0's active region, after the
        processes queued then (the initial blocks) start, as on vm and
        compiled, whose initial blocks run before their bootstrap: a reader
        the initial blocks wake too runs once (Icarus runs it for each)."""
        start = self._start_procs()
        active_dirty = self._run_active_region(start) if start else set()
        if drives and defer:
            self._deferred_boot = set(drives)
        elif drives:
            self._prev_signals = self._snapshot_signals()
            started = set(start)
            woken = [
                p
                for p in self._collect_triggered(set(drives), drives)
                if p in self._combo_proc_set and p not in started
            ]
            if woken:
                active_dirty |= self._run_active_region(woken)
        self._run_deltas(active_dirty, f"during {where}", wake=False)

    def _start_procs(self) -> list[AlwaysProcess]:
        """The combinational blocks that run once at time 0: `always_comb`
        and `always_latch` (see `_bootstrap_combos`)."""
        return [p for p in self._combo_procs if p.block.keyword in ("always_comb", "always_latch")]

    def read_signal(self, name: str) -> Value:
        """Read a signal value."""
        return self.ctx.read_signal(name)

    def signal_names(self) -> set[str]:
        """Return the set of all signal names in the simulation.

        Any dimensioned net/var/port (`reg [7:0] mem [3:0];`, or a purely
        packed multi-dim signal like `logic [3:0][7:0] name;` -- both
        register into `ctx._memories`, never `ctx._signals`, see
        `_memory_shape`'s own docstring for why the two can't be told
        apart downstream) was entirely MISSING here -- confirmed via a
        real report: a packed-multi-dim port never showed up in a VCD
        dump at all, since VCD tracing (`trace.py::VcdTraceSession`)
        enumerates exactly this method's return value. Included now as
        per-element `name[i]` entries, matching the naming convention
        `vm`/`vm-fast`/`compiled`'s own `signal_names()` already use for
        the exact same `_memories` collection -- picking a NEW convention
        here instead would make the four engines disagree on what a
        traced design's signal list even looks like.
        """
        names = set(self.ctx._signals.keys())
        for mem_name, (mem_data, _elem_width) in self.ctx._memories.items():
            names.update(f"{mem_name}[{idx}]" for idx in range(len(mem_data)))
        return names

    def schedule_at(self, time: int, proc: Process) -> None:
        """Schedule a process to run at a specific time."""
        self.event_queue.schedule(time, proc)


# ── Free functions ───────────────────────────────────────────────────


def _has_timing(stmt) -> bool:  # noqa: PLR0911
    """Check if a statement tree contains timing controls (#delay, @event)."""
    if stmt is None:
        return False
    from veriforge.model.statements import (  # noqa: PLC0415
        CaseStatement,
        DelayControl,
        EventControl,
        ForeverLoop,
        ForLoop,
        IfStatement,
        ParBlock,
        RepeatLoop,
        SeqBlock,
        WaitStatement,
        WhileLoop,
    )

    stype = type(stmt)
    if stype in (DelayControl, EventControl, WaitStatement):  # (`wait` suspends too, as vm and compiled count it)
        return True
    if stype is SeqBlock or stype is ParBlock:
        return any(_has_timing(s) for s in stmt.statements)
    if stype is IfStatement:
        return _has_timing(stmt.then_body) or _has_timing(stmt.else_body)
    if stype is CaseStatement:
        return any(_has_timing(item.body) for item in stmt.items)
    if stype is ForLoop:
        return _has_timing(stmt.body) or _has_timing(stmt.init) or _has_timing(stmt.update)
    if stype in (WhileLoop, RepeatLoop, ForeverLoop):
        return _has_timing(stmt.body)
    return False


# cm:b4e7a2
def constant_driven_signals(module: Module) -> set[str]:
    """The signals continuous assignments drive at time 0 -- of a constant
    (``wire w = 8'h5;``, ``assign p = P;``) or of variables not yet written
    (``assign d = a <<< 2;``: ``x..x00``) -- and those that read them
    through other continuous assignments (``assign b = w + 1;``). Every
    engine's bootstrap wakes the combinational blocks reading those whose
    value isn't all x or z, as the drives before the first run do: Icarus
    evaluates each continuous assignment at time 0 and wakes an ``always
    @*`` or ``always @(w)`` on the net's first value, x to 5 (not an edge
    one). They were already settled before the blocks waited, so ``always
    @* o = w % 3;`` left o x on every engine (ivtest pr2986528), and
    ``always @(d)`` missed d's first value (pr1002a). One reading a
    variable's initializer is left alone: Icarus wakes on it under -g2005,
    not -g2012."""
    initialized = {v.name for v in module.variables if v.initial_value is not None}
    readers: dict[str, list[ContinuousAssign]] = {}
    out: set[str] = set()
    for assign in module.continuous_assigns:
        reads = _collect_reads(assign.rhs)
        if reads & initialized:
            continue  # (nor through its fan-out: `u8.w6 = u8.aa` reads the instance prefix `u8` too)
        if not has_impure_call(assign.rhs):
            out |= _lhs_base_names(assign.lhs)
        for name in reads:
            readers.setdefault(name, []).append(assign)
    frontier = list(out)
    while frontier:
        for assign in readers.get(frontier.pop(), ()):
            for name in _lhs_base_names(assign.lhs) - out:
                out.add(name)
                frontier.append(name)
    return out


def init_declaration_info(ctx: EvalContext, module: Module) -> None:
    """Record *module*'s declared signedness and non-zero bit bases in *ctx*
    (as `Scheduler.elaborate` does), for the reference executor that vm,
    vm-fast and compiled run timing-control blocks with. Its context used
    to have neither: an `integer` read as unsigned there (`k = -2; if (k <
    0)` was false, so `for (k = -2; ...)` never ran) and a bit select of
    `reg [15:8] a` was off by 8."""
    from .elaborate import _build_param_env, signed_enum_members  # noqa: PLC0415

    param_env = _build_param_env(module)
    for name in signed_enum_members(module) - {p.name for p in module.parameters}:
        ctx._signal_signed[name] = True  # (a parameter of the same name hides the member: br_gh224)
    for param in module.parameters:
        if param.signed:
            ctx._signal_signed[param.name] = True
    for decl in [*module.nets, *module.variables, *module.ports]:
        if decl.signed:
            ctx._signal_signed[decl.name] = True
        if decl.width is None:
            continue
        lsb = _const_int(decl.width.lsb, _scoped_env(decl.name, param_env))
        if not lsb:
            continue
        if decl.dimensions:
            ctx._memory_bases[decl.name] = lsb
        else:
            ctx._signal_bases[decl.name] = lsb


def _scoped_env(signal_name: str, param_env: dict[str, int]) -> dict[str, int]:
    """Build a param env with unprefixed aliases for a hierarchically-prefixed signal.

    For signal ``"uut.addr"`` with ``param_env = {"uut.IDX_BITS": 5}``,
    returns an env that also contains ``"IDX_BITS": 5`` so that range
    expressions like ``[IDX_BITS-1:0]`` (which use unprefixed identifiers)
    can be evaluated.
    """
    dot = signal_name.rfind(".")
    if dot < 0:
        return param_env
    prefix = signal_name[: dot + 1]  # e.g. "uut."
    local = dict(param_env)
    for k, v in param_env.items():
        if k.startswith(prefix):
            unprefixed = k[len(prefix) :]
            if unprefixed not in local:
                local[unprefixed] = v
    return local


def _memory_shape(
    dimensions: list[Range], base_width: int, senv: dict[str, int], packed_dim_count: int = 0
) -> tuple[int, int] | None:
    """Resolve a dimensioned declaration's true (depth, elem_width).

    A dimensioned net/var/port's ``dimensions`` list can hold BOTH extra
    PACKED dims (from the element's own multi-dim packed declaration, e.g.
    the outer ``[3:0]`` in ``logic [3:0][7:0] mem [3:0]``) and genuinely
    UNPACKED array dimension(s) (the trailing ``[3:0]`` there) --
    declaration parsing (transforms/_declarations.py) always orders them
    packed-dims-first, unpacked-dims-last (``dimensions=[*extra_packed_dims,
    *declared_dims, *dims]``) and records how many LEADING entries are
    packed via ``packed_dim_count`` (`Net`/`Variable`/`Port`'s own field of
    the same name) -- `dimensions` alone can't tell the two apart (both
    are just `Range` entries), which previously caused two OPPOSITE
    mistakes depending on which heuristic was guessed: treating every
    dimension as packed-or-address uniformly is wrong for a "memory whose
    ELEMENT is itself a 2-D packed array" (`logic [3:0][7:0] mem [3:0]`,
    1 packed + 1 address dim -- confirmed wrong: read back only its
    lowest byte) in one direction, and wrong for a genuine
    multi-dimensional unpacked array (`reg [7:0] mem [2][3]`, 2 address
    dims, 0 packed -- confirmed wrong: total depth silently divided
    between depth and element width instead of multiplying together) in
    the other. `packed_dim_count` resolves the ambiguity directly instead
    of guessing. Every dimension from `packed_dim_count` onward is a
    genuine address dimension; depth is their product (this engine only
    ever addresses memories with a single flat index, so multiple genuine
    dims collapse to one flat depth here -- unlike the compiled engine's
    `_mem_layouts`, which preserves each dimension as its own address
    level for `mem[i][j]`-style multi-level indexing).

    Returns None if any dimension's bounds aren't compile-time constants.
    """
    elem_width = base_width
    for extra_dim in dimensions[:packed_dim_count]:
        elo = _const_int(extra_dim.msb, senv)
        ehi = _const_int(extra_dim.lsb, senv)
        if elo is None or ehi is None:
            return None
        elem_width *= abs(ehi - elo) + 1
    depth = 1
    for addr_dim in dimensions[packed_dim_count:]:
        lo = _const_int(addr_dim.msb, senv)
        hi = _const_int(addr_dim.lsb, senv)
        if lo is None or hi is None:
            return None
        depth *= abs(hi - lo) + 1
    return depth, elem_width


def _collect_reads(expr: Expression) -> set[str]:
    """Walk an expression tree and collect all Identifier names read."""
    reads: set[str] = set()
    _walk_expr_reads(expr, reads)
    return reads


def _walk_expr_reads(expr: Expression, reads: set[str]) -> None:  # noqa: PLR0911
    """Recursive helper — collect identifiers from an expression."""
    if isinstance(expr, Identifier):
        from .elaborate import normalize_struct_access_name  # noqa: PLC0415

        name = expr.name
        if expr.hierarchy:
            name = ".".join(expr.hierarchy) + "." + name
        if name.startswith("__vt_local_for_"):
            return
        reads.add(name)
        reads.add(normalize_struct_access_name(name))
        # Also add all base signals for nested struct field references.
        parts = name.split(".")
        for part in parts:
            if "[" in part and part.endswith("]"):
                index_text = part[part.find("[") + 1 : -1].strip()
                if index_text:
                    try:
                        int(index_text, 0)
                    except ValueError:
                        reads.add(index_text)
        for index in range(1, len(parts)):
            prefix = ".".join(parts[:index])
            reads.add(prefix)
            reads.add(normalize_struct_access_name(prefix))
        stripped_parts = [part.split("[", 1)[0] if "[" in part else part for part in parts]
        stripped_name = ".".join(stripped_parts)
        reads.add(stripped_name)
        reads.add(normalize_struct_access_name(stripped_name))
        for index in range(1, len(stripped_parts)):
            prefix = ".".join(stripped_parts[:index])
            reads.add(prefix)
            reads.add(normalize_struct_access_name(prefix))
        return

    if isinstance(expr, (Literal,)):
        return

    if isinstance(expr, BinaryOp):
        _walk_expr_reads(expr.left, reads)
        _walk_expr_reads(expr.right, reads)
        return

    if isinstance(expr, UnaryOp):
        _walk_expr_reads(expr.operand, reads)
        return

    if isinstance(expr, TernaryOp):
        _walk_expr_reads(expr.condition, reads)
        _walk_expr_reads(expr.true_expr, reads)
        _walk_expr_reads(expr.false_expr, reads)
        return

    if isinstance(expr, Concatenation):
        for part in expr.parts:
            _walk_expr_reads(part, reads)
        return

    if isinstance(expr, Replication):
        _walk_expr_reads(expr.count, reads)
        _walk_expr_reads(expr.value, reads)
        return

    if isinstance(expr, StreamingConcatenation):
        # Previously unhandled -- same gap class as AssignmentPattern above
        # (fell through to a silent no-op): any signal referenced ONLY
        # inside a `{<<{...}}`/`{<<N{...}}` streaming concatenation was
        # invisible to sensitivity analysis, so a continuous assign or
        # always @(*) block driven solely by such a signal was registered
        # with an EMPTY (or unrelated) read-set and never got scheduled to
        # (re-)run after elaboration -- leaving its output permanently x
        # regardless of what the streaming concatenation's own operands
        # were driven to. Confirmed directly: `StreamingConcatenation`
        # evaluates correctly on its own (`Value.stream_reverse` gives the
        # right answer), the assign process itself simply never re-ran.
        # vm/vm-fast share this same gap (`sim/vm/compiler.py`'s analogous
        # `_walk_expr_signals`); only compiled (generic reflective
        # `__slots__` walk, not a hand-maintained per-node-type dispatch)
        # was unaffected -- this was the root cause of the fuzzing round's
        # dominant "streaming-concat X-propagation divergence" finding
        # (notes/developer/roadmap.md), not a `compiled`-engine bug as first assumed.
        for part in expr.parts:
            _walk_expr_reads(part, reads)
        if expr.slice_size is not None:
            _walk_expr_reads(expr.slice_size, reads)
        return

    if isinstance(expr, BitSelect):
        _walk_expr_reads(expr.target, reads)
        _walk_expr_reads(expr.index, reads)
        return

    if isinstance(expr, RangeSelect):
        _walk_expr_reads(expr.target, reads)
        _walk_expr_reads(expr.msb, reads)
        _walk_expr_reads(expr.lsb, reads)
        return

    if isinstance(expr, PartSelect):
        _walk_expr_reads(expr.target, reads)
        _walk_expr_reads(expr.base, reads)
        _walk_expr_reads(expr.width, reads)
        return

    if isinstance(expr, FunctionCall):
        for arg in expr.arguments:
            _walk_expr_reads(arg, reads)
        return

    if isinstance(expr, AssignmentPattern):
        # Previously unhandled: fell through to a silent no-op, so any
        # signal referenced ONLY inside an assignment pattern's field
        # values was invisible to sensitivity analysis -- a continuous
        # assign or always @(*) block driven solely by such a signal
        # would never be scheduled to (re-)run, leaving its output
        # permanently x. Confirmed against Icarus (cross-engine): vm/
        # vm-fast share this same gap (`sim/vm/compiler.py`'s analogous
        # `_walk_expr_signals`); only compiled (which collects signal
        # references via a generic reflective `__slots__` walk, not a
        # hand-maintained per-node-type dispatch) was unaffected.
        for _name, value_expr in expr.named_pairs:
            _walk_expr_reads(value_expr, reads)
        if expr.positional:
            for value_expr in expr.positional:
                _walk_expr_reads(value_expr, reads)
        if expr.default_value is not None:
            _walk_expr_reads(expr.default_value, reads)
        return


def _always_sensitivity(block: AlwaysBlock) -> tuple[set[str], dict[str, str]]:
    """Determine sensitivity set and edge types for an always block.

    Returns:
        (signal_names, edge_dict) where edge_dict maps name → "posedge"/"negedge"
    """
    signals: set[str] = set()
    edges: dict[str, str] = {}

    if block.sensitivity_type == SensitivityType.COMBINATIONAL and not block.sensitivity_list:
        # @(*) -- every signal read in the body (IEEE 1364-2005 9.7.5),
        # including one it also writes: another process changing that wakes
        # it, its own change doesn't (see `_run_active_region`). Written
        # signals used to be dropped from the set entirely. Less a for
        # loop's index read only in its loop (`for_loop_only_indices`).
        _collect_stmt_reads(block.body, signals)
        signals -= for_loop_only_indices(block.body)
        signals |= comb_function_reads(block)  # (always_comb: what its functions read)
        return signals, edges

    # Explicit sensitivity list. (A level-only one, `@(a or b)`, is
    # COMBINATIONAL too; it used to be taken for `@*`, so the block woke on
    # what its body read: `always @(w) k = 7;` never ran, `@(sel) y = a;`
    # woke on `a`.) A select or expression item wakes on what it reads.
    for edge in block.sensitivity_list:
        if isinstance(edge, SensitivityEdge):
            if isinstance(edge.signal, Identifier):
                name = edge.signal.name
                signals.add(name)
                if edge.edge in ("posedge", "negedge"):
                    add_edge(edges, name, edge.edge)
            elif edge.signal is not None and edge.edge not in ("posedge", "negedge"):
                signals |= _collect_reads(edge.signal)

    return signals, edges


def _collect_stmt_reads(stmt, reads: set[str]) -> None:  # noqa: PLR0911, PLR0912
    """Walk a statement tree and collect all signal names read in expressions."""
    if stmt is None:
        return

    from veriforge.model.statements import (  # noqa: PLC0415
        BlockingAssign,
        CaseStatement,
        DelayControl,
        EventControl,
        ForeverLoop,
        ForLoop,
        IfStatement,
        NonblockingAssign,
        RepeatLoop,
        SeqBlock,
        SystemTaskCall,
        WhileLoop,
    )

    if isinstance(stmt, (BlockingAssign, NonblockingAssign)):
        _walk_expr_reads(stmt.rhs, reads)
        # Also collect reads from LHS indexing (bit/range select)
        _collect_lhs_index_reads(stmt.lhs, reads)
        return

    if isinstance(stmt, IfStatement):
        _walk_expr_reads(stmt.condition, reads)
        _collect_stmt_reads(stmt.then_body, reads)
        _collect_stmt_reads(stmt.else_body, reads)
        return

    if isinstance(stmt, CaseStatement):
        _walk_expr_reads(stmt.expression, reads)
        for item in stmt.items:
            for val in item.values:
                _walk_expr_reads(val, reads)
            _collect_stmt_reads(item.body, reads)
        return

    if isinstance(stmt, SeqBlock):
        for s in stmt.statements:
            _collect_stmt_reads(s, reads)
        return

    if isinstance(stmt, ForLoop):
        _collect_stmt_reads(stmt.init, reads)
        _walk_expr_reads(stmt.condition, reads)
        _collect_stmt_reads(stmt.update, reads)
        _collect_stmt_reads(stmt.body, reads)
        return

    if isinstance(stmt, WhileLoop):
        _walk_expr_reads(stmt.condition, reads)
        _collect_stmt_reads(stmt.body, reads)
        return

    if isinstance(stmt, (ForeverLoop, RepeatLoop)):
        if hasattr(stmt, "count"):
            _walk_expr_reads(stmt.count, reads)
        _collect_stmt_reads(stmt.body, reads)
        return

    if isinstance(stmt, DelayControl):
        _walk_expr_reads(stmt.delay, reads)
        _collect_stmt_reads(stmt.body, reads)
        return

    if isinstance(stmt, EventControl):
        _collect_stmt_reads(stmt.body, reads)
        return

    if isinstance(stmt, SystemTaskCall):
        for arg in stmt.arguments:
            _walk_expr_reads(arg, reads)
        return

    from veriforge.model.statements import TaskEnable  # noqa: PLC0415

    if isinstance(stmt, TaskEnable):
        # (The arguments -- `always @* tk(a, r, q);` used to have no
        # sensitivity at all, and never re-ran.)
        for arg in stmt.arguments:
            _walk_expr_reads(arg, reads)
        return


def _collect_lhs_index_reads(lhs: Expression, reads: set[str]) -> None:
    """Collect signal reads from LHS index expressions (not the target itself)."""
    for index in iter_lhs_indices(lhs):
        _walk_expr_reads(index, reads)


def _collect_stmt_writes(stmt, reads: set[str]) -> None:  # noqa: PLR0911
    """Remove signals written by the statement tree from inferred reads."""
    if stmt is None:
        return

    from veriforge.model.statements import (  # noqa: PLC0415
        BlockingAssign,
        CaseStatement,
        DelayControl,
        EventControl,
        ForeverLoop,
        ForLoop,
        IfStatement,
        NonblockingAssign,
        RepeatLoop,
        SeqBlock,
        WhileLoop,
    )

    from veriforge.model.statements import TaskEnable  # noqa: PLC0415

    if isinstance(stmt, TaskEnable):
        # An argument that can be an output (an lvalue): an input one the
        # task never writes, so treating it as written changes nothing.
        for arg in stmt.arguments:
            if isinstance(arg, (Identifier, BitSelect, RangeSelect, Concatenation)):
                reads.difference_update(_lhs_base_names(arg))
        return

    if isinstance(stmt, (BlockingAssign, NonblockingAssign)):
        reads.difference_update(_lhs_base_names(stmt.lhs))
        return

    if isinstance(stmt, IfStatement):
        _collect_stmt_writes(stmt.then_body, reads)
        _collect_stmt_writes(stmt.else_body, reads)
        return

    if isinstance(stmt, CaseStatement):
        for item in stmt.items:
            _collect_stmt_writes(item.body, reads)
        return

    if isinstance(stmt, SeqBlock):
        for s in stmt.statements:
            _collect_stmt_writes(s, reads)
        return

    if isinstance(stmt, ForLoop):
        _collect_stmt_writes(stmt.init, reads)
        _collect_stmt_writes(stmt.update, reads)
        _collect_stmt_writes(stmt.body, reads)
        return

    if isinstance(stmt, WhileLoop):
        _collect_stmt_writes(stmt.body, reads)
        return

    if isinstance(stmt, (ForeverLoop, RepeatLoop, DelayControl, EventControl)):
        _collect_stmt_writes(stmt.body, reads)
        return


def _lhs_base_names(lhs: Expression) -> set[str]:
    """Extract the set of base signal names from an LHS expression."""
    if isinstance(lhs, Identifier):
        name = lhs.name
        if lhs.hierarchy:
            name = ".".join(lhs.hierarchy) + "." + name
        names = {name}
        parts = name.split(".")
        for index in range(1, len(parts)):
            names.add(".".join(parts[:index]))
        # A struct field of a memory element (`src[1].data`) writes the
        # memory `src`, the name its write dirties; without it an `always @*`
        # that writes and reads the memory re-triggered itself forever.
        if "[" in name:
            names.add(name.split("[", 1)[0])
        return names
    if isinstance(lhs, (BitSelect, RangeSelect, PartSelect)):
        return _lhs_base_names(lhs.target)
    if isinstance(lhs, Concatenation):
        names: set[str] = set()
        for part in lhs.parts:
            names.update(_lhs_base_names(part))
        return names
    return set()
