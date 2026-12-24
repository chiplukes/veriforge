"""Testbench API for the Verilog simulation engine.

Provides:
  - SignalHandle: read/write proxy to a simulation signal
  - Clock: built-in clock generator
  - Simulator: top-level entry point (elaborate, fork, run, settle)
"""

from __future__ import annotations

import copy

import functools
import logging
import re
from typing import TYPE_CHECKING

from veriforge._recursion import ensure_deep_recursion
from veriforge.model.behavioral import FinalBlock, InitialBlock
from veriforge.model.design import Design, Module
from veriforge.model.ports import PortDirection

from .elaborate import (
    FINAL_SCOPE_ATTR,
    hoist_scoped_parameters,
    instantiate_referenced_roots,
    reject_specparam_parameters,
    mark_comb_function_reads,
    resolve_builtin_type_parameters,
    expand_typedef_aliases,
    _resolve_top_references,
    _validate_hierarchical_calls,
    resolve_parameter_signedness,
    check_input_port_init,
    check_signed_declarations,
    expand_array_concat_operands,
    flatten_module,
    materialize_process_locals,
    resolve_subprogram_lifetimes,
    declare_implicit_nets,
    resolve_sv_imports,
    _resolve_parameterized_widths,
    _resolve_typedef_widths,
)
from .ascending import (
    clip_out_of_range_writes,
    flatten_unpacked_arrays,
    lower_ascending_ranges,
    lower_memory_bases,
    lower_case_item_widths,
    lower_signed_indices,
)
from .packed import lower_packed_dimensions
from .net_drivers import DriverConflict, StrengthTable, resolve_net_drivers, start_nets_floating
from .scheduler import Scheduler
from .display_format import lower_display_args, lower_empty_arguments
from .reals import from_bits, lower_reals, resolve_ams_functions, to_bits
from .icarus_functions import lower_deposits, lower_icarus_functions
from .immediate_nets import propagate_net_reads
from .port_expressions import lower_port_expressions
from .enum_methods import lower_enum_methods
from .struct_members import lower_struct_member_types
from ..model.expressions import time_value_text
from ..analysis.resolver import bind_udp_delays
from .timescale import TimeScale, design_time_format, design_timescale, lower_time_formats, lower_timescales
from .event_conditions import lower_event_conditions, lower_implicit_event_controls, lower_mixed_sensitivity
from .jumps import lower_assertions, lower_jumps, lower_unique_priority
from .timed_tasks import inline_timed_tasks
from .task_outputs import lower_task_output_conversions
from .readmem import mark_memory_scope
from .expr_assign import lower_expression_assignments
from .implication import lower_logical_implications
from .interfaces import lower_interfaces
from .loops import lower_loops
from .strings import lower_strings
from .system_calls import check_system_calls
from .start_order import guard_late_edge_blocks
from .severity import WRITE_MARK
from .sv_functions import (
    expand_pattern_replications,
    lower_wildcard_equality,
    lower_array_slices,
    lower_assign_delays,
    is_two_state,
    lower_event_expressions,
    lower_disable,
    lower_dynamic_initializers,
    lower_fork_join,
    lower_function_outputs,
    lower_intra_assignment_timing,
    lower_procedural_assign,
    lower_streaming_targets,
    lower_named_arguments,
    lower_parameter_arrays,
    lower_random,
    lower_urandom,
    lower_struct_array_fields,
    lower_struct_patterns,
    lower_struct_param_fields,
    lower_sv_functions,
    lower_two_state,
    size_fill_literals,
    lower_automatic_local_defaults,
    mark_reference_processes,
    lower_width_casts,
    materialize_task_locals,
)
from .value import Value

_log = logging.getLogger(__name__)

_ELEMENT_NAME = re.compile(r"^(.+?)((?:\[-?\d+\])+)$")
_INDEX = re.compile(r"\[(-?\d+)\]")

if TYPE_CHECKING:
    from collections.abc import Callable

    from .compiled.compiled_scheduler import CompiledScheduler
    from .vm.vm_scheduler import VMScheduler


# ── Signal Handle ────────────────────────────────────────────────────


class SignalHandle:  # cm:2e7d3b
    """Runtime handle to a signal in the simulation.

    Provides read/write access to the simulation signal state.
    """

    __slots__ = ("_name", "_sched", "_two_state", "_width")

    def __init__(
        self,
        name: str,
        sched: Scheduler | VMScheduler | CompiledScheduler,
        width: int = 1,
        *,
        two_state: bool = False,
    ) -> None:
        self._name = name
        self._sched = sched
        self._width = width
        self._two_state = two_state  # a 2-state input port: x/z bits drive as 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def value(self) -> Value:
        """Read current signal value."""
        return self._sched.read_signal(self._name)

    @value.setter
    def value(self, new_val: Value | int | str) -> None:
        """Drive signal from testbench."""
        if isinstance(new_val, int):
            new_val = Value(new_val, width=self._width)
        elif isinstance(new_val, str):
            new_val = Value.from_verilog(new_val)
        if self._two_state and new_val.mask:
            new_val = Value(new_val.known, width=new_val.width)
        self._sched.drive_signal(self._name, new_val)

    @property
    def width(self) -> int:
        return self._width

    def __repr__(self) -> str:
        return f"Signal({self._name} = {self.value})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SignalHandle):
            return self._name == other._name
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._name)


# ── Clock ────────────────────────────────────────────────────────────


def _reports_failures(method):
    """Tell capture sessions (``trace.attach_capture``) when this method
    raises, so they can write the window leading up to the failure."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            if getattr(self._sched, "_trace_hub", None) is not None:
                from .trace import notify_failure  # noqa: PLC0415

                notify_failure(self._sched, exc)
            raise

    return wrapper


class Clock:  # cm:4d1b6e
    """Built-in clock generator utility.

    Generates a periodic clock signal by scheduling drive events
    on the given signal.

    Args:
        signal:  SignalHandle for the clock.
        period:  Full clock period in time units.
        duty:    Duty cycle (fraction of period that clock is high).
    """

    __slots__ = ("high_time", "low_time", "signal")

    def __init__(self, signal: SignalHandle, *, period: int, duty: float = 0.5) -> None:
        self.signal = signal
        self.high_time = max(1, int(period * duty))
        self.low_time = max(1, period - self.high_time)

    def __repr__(self) -> str:
        return f"Clock({self.signal.name}, period={self.high_time + self.low_time})"


# ── Simulator ────────────────────────────────────────────────────────


_PATH_DECLARATIONS = frozenset(
    ("simple_path_declaration", "edge_sensitive_path_declaration", "state_dependent_path_declaration")
)


def _warn_path_delays(modules: list[Module]) -> None:
    """Warn about each module whose specify block has path delays: no
    engine models them (IEEE 1364-2005 14), so its outputs change at once."""
    for module in modules:
        for block in getattr(module, "specify_blocks", ()):
            tree = getattr(block, "raw_tree", None)
            if tree is not None and any(t.data in _PATH_DECLARATIONS for t in tree.iter_subtrees()):
                _log.warning(
                    "Module '%s': specify path delays are not modeled; its outputs change with no path delay",
                    module.name,
                )
                break


def _has_package_qualified_values(design: Design) -> bool:
    """Whether any module refers to a package value as ``pkg::name``."""
    from ..model.expressions import Identifier  # noqa: PLC0415
    from .sv_functions import iter_nodes  # noqa: PLC0415

    if not design.packages:
        return False
    return any(
        isinstance(node, Identifier) and getattr(node, "package_scoped", False)
        for m in design.modules
        for node in iter_nodes(m, set())
    )


class Simulator:  # cm:a5c8f4
    """Top-level simulation entry point.

    Wraps the scheduler and provides a testbench-friendly API:
      - signal(name) → SignalHandle
      - fork(Clock(...)) to start a clock
      - run(test_fn) to run a test function

    Args:
        module:  The elaborated Verilog module to simulate.
        engine:  Simulation engine to use.
                 ``"reference"`` (default) — tree-walking evaluator/executor.
                 ``"vm"`` — bytecode VM, pure-Python interpreter.
                 ``"vm-fast"`` — bytecode VM, Cython interpreter (falls back to pure-Python if unavailable).
    """

    __slots__ = (
        "_clock_next_edge",
        "_clocks",
        "_engine",
        "_final_blocks",
        "_finals_ran",
        "_memory_lows",
        "_memory_shapes",
        "_module",
        "_packed_reversals",
        "_pre_step_callbacks",
        "_reals",
        "_run_cycles_clock_ready",
        "_sched",
        "_signal_cache",
        "_timescale",
        "_two_state_inputs",
        "driver_conflicts",
    )

    def __init__(
        self,
        module: Module,
        *,
        engine: str = "reference",
        design: Design | None = None,
        delta_limit: int = 10_000,
    ) -> None:
        ensure_deep_recursion()
        self._engine = engine
        self._signal_cache: dict[str, SignalHandle] = {}
        self._clocks: list[Clock] = []
        # Per clock signal name: the time of the next rising edge not yet
        # scheduled -- see _schedule_clock_events. (Keyed by name, not by
        # the Clock object: callers pass temporaries, and a freed Clock's
        # id() can be reused by the next one.)
        self._clock_next_edge: dict[str, int] = {}
        self._pre_step_callbacks: list[Callable[[], None]] = []
        self._run_cycles_clock_ready = False

        # Every pass below works on a copy: they rewrite modules in place, so a
        # second Simulator on the same design (another engine, as `diverge`
        # runs them) saw the first one's lowering -- `lower_reals` had already
        # turned its `real` variables into vectors, so `read_real` raised.
        # (About 0.5 s for ibex, which takes a minute to parse.)
        if design is not None:
            design = copy.deepcopy(design)
            module = design.get_module(module.name) or copy.deepcopy(module)
        else:
            module = copy.deepcopy(module)
        _warn_path_delays(design.modules if design is not None else [module])
        # Interfaces as modules, interface ports as ordinary ports (first: the
        # passes below see only modules).
        if design is not None and design.interfaces:
            lower_interfaces(design)
            module = design.get_module(module.name) or module
        # Package-qualified values (`p::W`) in every module, before flattening
        # sizes the children's ports from them (resolving rewrites `p::W` to `W`).
        if design is not None and _has_package_qualified_values(design):
            for other in design.modules:
                resolve_sv_imports(other, design)
        # `m[k].f` with a variable index, as an element part-select in every
        # module before flattening renames the index (sv_functions).
        for pkg in design.packages if design is not None else []:
            lower_logical_implications(pkg)
            resolve_parameter_signedness(pkg)  # type: ignore[arg-type]  # (their parameters are imported as they are)
        if design is not None:
            bind_udp_delays(design)  # (a UDP instance's `#(...)`, before lower_timescales scales it)
        # Ticks of the finest time precision, and the API's unit in them.
        self._timescale = design_timescale(design.modules if design is not None else [module], module)
        design_time_format(design.modules if design is not None else [module], self._timescale)
        for each in design.modules if design is not None else [module]:
            lower_port_expressions(each)  # (`module m(d[7:0], , {a, b})`: ordinary ports, before anything reads them)
            reject_specparam_parameters(each)  # (IEEE 1800-2017 6.20.5; before hoisting renames any)
            hoist_scoped_parameters(each)  # (first: a task's `parameter W` is a module parameter for the rest)
            lower_logical_implications(each)  # (`->`, `<->`: `||`, `==` for every later pass)
            lower_assertions(each)  # (immediate ones as plain ifs, before any pass rebuilds an if)
            lower_unique_priority(each)  # (a violation's $warning, before scope names are substituted)
            lower_event_conditions(each)  # (`@(posedge clk iff en)`; before lower_loops sees its while loop)
            lower_mixed_sensitivity(each)  # (`always @(posedge clk or d)`: its levels were ignored)
            resolve_builtin_type_parameters(each)  # (`parameter type T = logic [3:0]`: a typedef T)
            expand_pattern_replications(each, final=False)  # (`'{3{x}}`; a parameter count after flattening)
            resolve_subprogram_lifetimes(each)  # (`module automatic`: before any pass copies a subprogram)
            resolve_sv_imports(each, design)  # (first: imported enum typedefs, for lower_enum_methods)
            resolve_ams_functions(each)  # (`abs`, `sqrt`, ...; after imports, which may declare such a function)
            lower_timescales(each, self._timescale)  # (after imports: a package task's delays are its own)
            lower_time_formats(each, self._timescale)  # ($timeformat; after lower_timescales: `%t` in ticks)
            expand_typedef_aliases(each)  # (after resolve_sv_imports: `typedef pkg::w_t [1:0] d_t;`)
            resolve_parameter_signedness(each)  # (after resolve_sv_imports: a value may name a package's)
            lower_icarus_functions(each)  # ($is_signed: after resolve_parameter_signedness)
            lower_enum_methods(each)  # (before lower_strings: `v.name()` is a string)
            lower_struct_member_types(each)  # (before lower_struct_array_fields: `a[i].n` still names n)
            lower_expression_assignments(
                each
            )  # (`i++`, `(a += b)` in expressions; before lower_loops copies conditions)
            lower_loops(each)  # (foreach, do-while)
            lower_jumps(each)  # (return, break, continue; after lower_loops)
            lower_empty_arguments(each)  # (`$display(a,, b)`; before lower_strings)
            lower_strings(each)  # (makes the string methods ordinary calls)
            lower_dynamic_initializers(each)
            declare_implicit_nets(each)  # (after resolve_sv_imports: package names are declared)
            lower_parameter_arrays(each)  # (before lower_struct_array_fields: `A[i].f` of a parameter)
            lower_struct_array_fields(each)
        instantiate_referenced_roots(module, design)  # (`other_top.task;`: before flattening)
        # Flatten hierarchy if instances, generate blocks or defparams are present
        # (`defparam c = 2'd2;` of its own parameter; ivtest param-width)
        if module.generate_blocks or module.instances or module.defparams:
            # Resolve SV package imports before flattening so that package
            # constants are available during generate elaboration.
            resolve_sv_imports(module, design)
            _resolve_typedef_widths(module)
            module = flatten_module(module, design=design)
        else:
            _resolve_parameterized_widths(module, only_calls=True)  # (`reg [f(3)-1:0] v` was 1 bit wide)
        _resolve_top_references(module)
        _validate_hierarchical_calls(module)
        lower_deposits(module)  # (after flattening: `$deposit(U1.r, 1)`)
        guard_late_edge_blocks(module)  # (first after flattening: later passes add processes of their own)
        self._module = module
        expand_pattern_replications(module, final=True)  # (`'{N{x}}`, with the instance's N)

        # Resolve SV package imports on the flattened module (picks up any
        # remaining imports from inlined submodules).
        resolve_sv_imports(module, design)
        expand_typedef_aliases(module)  # (a type parameter's value may be one)
        _resolve_typedef_widths(module)
        size_fill_literals(module)  # (`4'hf === '1`; before lower_wildcard_equality: `a ==? '1`)
        lower_wildcard_equality(module)  # (`==?`: widths known; before lower_width_casts, which sees its calls)
        lower_named_arguments(module)  # (first: every later pass sees positional calls)
        lower_automatic_local_defaults(module)  # (before lower_function_outputs and inline_timed_tasks copy bodies)
        lower_function_outputs(module)  # (before materialize_task_locals: makes tasks)
        inline_timed_tasks(module)  # (after lower_function_outputs: its tasks too; before the timing passes)
        lower_urandom(module)  # (onto $random and $dist_uniform; before lower_random)
        lower_random(module)  # (after lower_function_outputs: hoists into its tasks too)
        lower_assign_delays(module)  # (after flattening: an instance's delays are prefixed)
        lower_intra_assignment_timing(module)  # (first: its helpers are ordinary processes for the rest)
        lower_procedural_assign(module)
        lower_disable(module)  # (before lower_fork_join: a branch's disable stays inside its branch)
        materialize_process_locals(module)  # (before lower_fork_join: a branch moved out of its block keeps its locals)
        mark_comb_function_reads(module)  # (after materialize_process_locals: a function's static locals are known)
        lower_implicit_event_controls(module)  # (after materialize_process_locals: block locals are module signals)
        lower_fork_join(module)  # (after lower_random: its branches' calls are hoisted already)
        lower_array_slices(module)  # (before lower_memory_bases: declared indices)
        lower_struct_param_fields(module)
        lower_struct_array_fields(module)  # (before lower_packed_dimensions: makes element selects)
        lower_struct_patterns(module)  # (before lower_width_casts: makes casts)
        materialize_task_locals(module)
        expand_array_concat_operands(module)
        lower_task_output_conversions(module)  # (before lower_reals and lower_two_state: makes assignments)
        self._reals: set[str] = set()  # (real signals: `drive(name, 1.5)`, `read_real`)
        lower_reals(module, self._reals)  # (first: every later pass sees only integral types)
        lower_sv_functions(module)
        lower_streaming_targets(module)  # (before lower_width_casts: makes casts)
        lower_event_expressions(module)
        # Indices first: a wide one cut to its low 32 bits, a narrow signed one
        # sign-extended (flattening's per-dimension range check used to see the
        # untruncated value and drop a valid write).
        lower_signed_indices(module)
        lower_case_item_widths(module)  # (signed case items sign-extended; after lower_reals' real cases)
        self._packed_reversals: dict[str, int] = {}
        lower_packed_dimensions(module, self._packed_reversals)  # before range/array normalization
        # Every constant packed range becomes [w-1:0] (selects remapped): the
        # engines' own lsb-base handling misread negative indices (`m[i][-1]` of
        # `reg [61:-2] m []`, compiled).
        lower_ascending_ranges(module, offsets=True)  # after lower_sv_functions: $left/$right
        clip_out_of_range_writes(module)  # (after: needs the [w-1:0] positions)
        # (Recorded so `read("m[4]")` of `reg m [1:4]` still means address 4.)
        self._memory_lows: dict[str, list[int]] = {}
        self._memory_shapes: dict[str, list[int]] = {}
        lower_memory_bases(module, self._memory_lows)
        flatten_unpacked_arrays(module, self._memory_shapes)  # after lower_memory_bases: 0-based dims
        # Several continuous drivers of one net: resolved, the same on every
        # engine (they used to keep the last one to run); static conflicts logged.
        start_nets_floating(module)
        strengths: StrengthTable = {}  # (nets resolved with strengths: what `%v` prints)
        self.driver_conflicts: list[DriverConflict] = resolve_net_drivers(module, strengths)
        for conflict in self.driver_conflicts:
            _log.warning("Module '%s': %s", module.name, conflict.message())
        lower_display_args(module, strengths)  # before lower_width_casts: needs WidthCast signedness
        mark_memory_scope(module)  # (readmem messages name a memory from the top, as Icarus)
        propagate_net_reads(module)  # (after lower_display_args: `%v` reads strength nets; makes WidthCasts)
        lower_width_casts(module)
        lower_two_state(module)
        mark_reference_processes(module)  # (last: sees every call)
        # A 2-state input port (`input int a`) reads x/z driven into it as 0.
        self._two_state_inputs = frozenset(
            p.name for p in module.ports if p.direction != PortDirection.OUTPUT and is_two_state(p)
        )
        check_signed_declarations(module)
        check_input_port_init(module, design)
        check_system_calls(module)  # (an unknown one read x or did nothing)
        # (Lowered with the initial blocks, run by none of the engines: `run()`
        # and `run_step()` run them when the simulation ends.)
        self._final_blocks = take_final_blocks(module)
        self._finals_ran = False

        if engine in ("vm", "vm-fast"):
            from .vm.vm_scheduler import VMScheduler as _VMSched

            self._sched: Scheduler | VMScheduler | CompiledScheduler = _VMSched(
                force_python=(engine == "vm"),
                delta_limit=delta_limit,
            )
        elif engine == "compiled":
            from .compiled.compiled_scheduler import CompiledScheduler as _CSched

            self._sched = _CSched(delta_limit=delta_limit)
        elif engine == "reference":
            self._sched = Scheduler(delta_limit=delta_limit)
        else:
            raise ValueError(f"Unknown engine: {engine!r}. Use 'reference', 'vm', 'vm-fast', or 'compiled'.")

        self._sched.real_signals = frozenset(self._reals)  # (VCD: `$var real`)
        if self._timescale.modeled:  # (a VCD's times are ticks)
            self._sched.vcd_timescale = time_value_text(self._timescale.precision)
        # Traces label memory elements by declared address (see _slot_name).
        if self._memory_lows or self._memory_shapes:
            self._sched.memory_label = self._address_name

        # Elaborate
        if engine == "compiled" and design is not None:
            self._sched.elaborate(module, source_files=design.source_files)
        else:
            self._sched.elaborate(module)

    @property
    def input_names(self) -> list[str]:
        """The elaborated top module's input ports, in order. (Not always
        the parsed module's: a port expression, `module m(d[7:0])`, makes
        the port `__vf_port0` and `d` an internal net.)"""
        return [p.name for p in self._module.input_ports()]

    @property
    def plusargs(self) -> list[str]:
        """The ``+`` arguments ``$test$plusargs``/``$value$plusargs`` see,
        without their ``+`` (``["option=12"]`` for ``+option=12``); none by
        default. Set before running."""
        return list(self._plusargs_executors()[0].plusargs) if self._plusargs_executors() else []

    @plusargs.setter
    def plusargs(self, args: list[str]) -> None:
        for executor in self._plusargs_executors():  # (every engine runs them on a reference executor)
            executor.plusargs = list(args)

    def _plusargs_executors(self) -> list:
        found = [getattr(self._sched, "executor", None), getattr(self._sched, "_ref_executor", None)]
        return [e for e in found if e is not None]

    @property
    def time(self) -> int | float:
        """Current simulation time, in the top module's time unit (a float
        between two of its units; see `sim/timescale.py`)."""
        ticks = self._sched.time
        scale = self._timescale.api_scale
        return ticks // scale if ticks % scale == 0 else ticks / scale

    @property
    def time_ticks(self) -> int:
        """Current simulation time in ticks of the design's finest time
        precision (the engines' time; ``time`` when there is no timescale)."""
        return self._sched.time

    @property
    def timescale(self) -> TimeScale:
        """The design's tick (its finest precision) and the API's unit."""
        return self._timescale

    @property
    def display_output(self) -> list[str]:
        """Collected $display output."""
        sched = self._sched
        if self._engine == "compiled":
            sched._drain_compiled_output()
        # Flush any pending $write buffer from the executor
        executor = getattr(sched, "executor", None) or getattr(sched, "_ref_executor", None)
        # (A line in progress: WRITE_MARK keeps it open, so later text
        # continues it -- see scheduler._run_time_step.)
        if executor is not None and executor._write_buffer:
            sched.display_output.append(executor._write_buffer + WRITE_MARK)
            executor._write_buffer = ""
        # Flush compiled engine write buffer (CompiledScheduler)
        wb = getattr(sched, "_write_buffer", None)
        if wb:
            sched.display_output.append(wb + WRITE_MARK)
            sched._write_buffer = ""
        return sched.display_output

    @property
    def severity_events(self) -> list[tuple[int, str, str]]:
        """``(time, severity, message)`` for every ``$info``/``$warning``/
        ``$error``/``$fatal`` so far (see ``sim/severity.py``)."""
        log = self.display_output  # drains pending engine output first
        return list(getattr(log, "events", []))

    def engine_report(self) -> dict:
        """Report native vs. fallback process counts for the active engine.

        For ``"compiled"``, ``initial``/``always`` blocks with timing
        controls (``#delay``/``@(event)``) or system tasks
        (``$display``/``$readmemh``/...) run through the reference-executor
        or coroutine fallback path instead of native Cython — this surfaces
        which and why. ``"reference"``/``"vm"``/``"vm-fast"`` always run
        every process natively (fallback fields are zero/empty).
        """
        total = len(self._module.initial_blocks) + len(self._module.always_blocks)
        fallback_processes = 0
        fallback_reasons: list[str] = []
        if self._engine == "compiled":
            fallback_processes = len(self._sched._initial_blocks) + len(self._sched._always_timing_blocks)
            codegen = self._sched._codegen
            if codegen is not None:
                fallback_reasons = list(codegen.timing_diagnostics)
        return {
            "engine": self._engine,
            "native_processes": total - fallback_processes,
            "fallback_processes": fallback_processes,
            "fallback_reasons": fallback_reasons,
        }

    def signal(self, name: str) -> SignalHandle:
        """Get a handle to a signal by name.

        Raises:
            KeyError: If the signal name does not exist.
        """
        name = self._slot_name(name)
        if name in self._signal_cache:
            return self._signal_cache[name]
        all_names = self._all_signal_names()
        if name not in all_names and not self._can_resolve_struct_signal(name):
            import difflib

            close = difflib.get_close_matches(name, all_names, n=5, cutoff=0.5)
            msg = f"Signal '{name}' not found."
            if close:
                msg += f" Did you mean: {', '.join(close)}?"
            raise KeyError(msg)
        sig = self._sched.read_signal(name)
        handle = SignalHandle(name, self._sched, width=sig.width, two_state=name in self._two_state_inputs)
        self._signal_cache[name] = handle
        return handle

    def _runtime_contexts(self) -> list[object]:
        return [
            ctx
            for ctx in (getattr(self._sched, "ctx", None), getattr(self._sched, "_ref_ctx", None))
            if ctx is not None
        ]

    def _runtime_memory_names(self) -> set[str]:
        memory_names: set[str] = set()
        for ctx in self._runtime_contexts():
            ctx_memory_names = getattr(ctx, "_memory_names", None)
            if ctx_memory_names is not None:
                memory_names.update(ctx_memory_names)
            ctx_memories = getattr(ctx, "_memories", None)
            if ctx_memories is not None:
                memory_names.update(ctx_memories.keys())

        compiler = getattr(self._sched, "compiler", None)
        memory_names.update(getattr(compiler, "mem_map", {}).keys())
        memory_names.update(getattr(self._sched, "_mem_map", {}).keys())
        codegen = getattr(self._sched, "_codegen", None)
        if codegen is not None:
            memory_names.update(getattr(codegen, "mem_map", {}).keys())
        return memory_names

    def _runtime_memory_element_names(self) -> set[str]:
        element_names: set[str] = set()
        for ctx in self._runtime_contexts():
            ctx_memories = getattr(ctx, "_memories", None)
            if ctx_memories is None:
                continue
            for memory_name, (data, _elem_width) in ctx_memories.items():
                for index in range(len(data)):
                    element_names.add(f"{memory_name}[{index}]")

        compiler = getattr(self._sched, "compiler", None)
        compiler_mem_map = getattr(compiler, "mem_map", {})
        compiler_mem_info = getattr(compiler, "mem_info", [])
        for memory_name, memory_id in compiler_mem_map.items():
            if memory_id < len(compiler_mem_info):
                depth = compiler_mem_info[memory_id][1]
                for index in range(depth):
                    element_names.add(f"{memory_name}[{index}]")

        sched_mem_map = getattr(self._sched, "_mem_map", {})
        codegen = getattr(self._sched, "_codegen", None)
        codegen_mem_info = getattr(codegen, "mem_info", []) if codegen is not None else []
        for memory_name, memory_id in sched_mem_map.items():
            if memory_id < len(codegen_mem_info):
                depth = codegen_mem_info[memory_id][1]
                for index in range(depth):
                    element_names.add(f"{memory_name}[{index}]")

        return element_names

    def _struct_field_names(self, base_names: set[str]) -> set[str]:
        from .elaborate import normalize_struct_access_name

        field_names: set[str] = set()
        seen_layouts: set[tuple[str, str]] = set()

        def add_fields(visible_name: str, layout_name: str, struct_types: dict[str, object]) -> None:
            key = (visible_name, layout_name)
            if key in seen_layouts:
                return
            seen_layouts.add(key)
            layout = struct_types.get(layout_name)
            if layout is None:
                return
            for field_name in layout.fields:
                visible_field = f"{visible_name}.{field_name}"
                field_names.add(visible_field)
                nested_layout_name = f"{layout_name}.{field_name}"
                if nested_layout_name in struct_types:
                    add_fields(visible_field, nested_layout_name, struct_types)

        for ctx in self._runtime_contexts():
            struct_types = getattr(ctx, "_struct_types", None)
            if not struct_types:
                continue
            for base_name in base_names:
                layout_name = base_name if base_name in struct_types else normalize_struct_access_name(base_name)
                if layout_name in struct_types:
                    add_fields(base_name, layout_name, struct_types)

        return field_names

    def _all_signal_names(self) -> set[str]:
        names = set(self._sched.signal_names())
        names.update(self._runtime_memory_names())
        names.update(self._runtime_memory_element_names())
        names.update(self._struct_field_names(names))
        return names

    def _can_resolve_struct_signal(self, name: str) -> bool:
        from .elaborate import resolve_struct_storage_access

        memory_names = self._runtime_memory_names()
        for ctx in self._runtime_contexts():
            struct_types = getattr(ctx, "_struct_types", None)
            signals = getattr(ctx, "_signals", None)
            if struct_types is None or signals is None:
                continue
            if resolve_struct_storage_access(name, struct_types, signals, memory_names) is not None:
                return True
        return False

    def signals(self, pattern: str | None = None) -> list[str]:
        """Return a sorted list of all signal names in the simulation.

        Args:
            pattern: Optional prefix filter. Only signals whose name starts
                     with *pattern* are returned.
        """
        names = self._all_signal_names()
        if pattern is not None:
            names = {n for n in names if n.startswith(pattern)}
        return sorted(names)

    def hierarchy(self) -> dict[str, str]:
        """Return a mapping of instance paths to module names.

        Example::

            {"u1": "inverter", "u_mid": "middle", "u_mid.u_leaf": "leaf"}
        """
        return dict(self._module.hierarchy_map)

    def fork(self, clock: Clock) -> None:
        """Start a clock generator as a background process."""
        self._clocks.append(clock)

    def schedule_clock(self, clock: Clock, max_time: float) -> None:
        """Queue clock edges through *max_time* for a ``run_step()`` testbench.

        The first rising edge occurs at time zero. Call this once before
        stepping; ``fork()`` is for clocks driven by ``run()`` instead.
        """
        self._schedule_clock_events(clock, max_time)

    @_reports_failures
    def run(
        self,
        test_fn: Callable[[Simulator], None] | None = None,
        *,
        max_time: float = 1_000_000,
    ) -> None:
        """Run the simulation up to *max_time*.

        If *test_fn* is provided, it is called synchronously with the
        Simulator instance before the event loop runs, allowing
        imperative-style test setup (drive signals, assert results).
        """
        # Run clocks by scheduling their events
        for clock in self._clocks:
            self._schedule_clock_events(clock, max_time)

        # Run test setup
        if test_fn is not None:
            test_fn(self)

        # Run the event loop
        self._sched.run(max_time=round(max_time * self._timescale.api_scale))
        self._run_final_blocks()

    @_reports_failures
    def run_step(self, *, max_time: int = 1_000_000) -> bool:
        """Run one time step of the simulation.

        Returns True if simulation can continue (events remain),
        False if finished or stopped.
        """
        if self._pre_step_callbacks:
            # Endpoints that sample from time-step callbacks (the Python
            # responders) re-sample here: a drive made from Python after
            # the current time step's callbacks ran -- e.g. AXI4Master
            # raising AWVALID during the clock-low phase -- would otherwise
            # never be seen before the next edge, so the two sides
            # disagreed on whether a handshake happened (it took a DUT's own
            # activity at that time to trigger another callback).
            self._sched.settle()
            for callback in list(self._pre_step_callbacks):
                callback()
            # Settle the callbacks' own drives too (a responder starting an R
            # burst in the low phase): otherwise the edge this step takes
            # samples the old values while the endpoint counts the beat as
            # offered and retires it.
            self._sched.settle()
        if self._engine not in ("reference", "vm", "vm-fast", "compiled"):
            raise NotImplementedError(f"run_step() not supported for engine {self._engine!r}")
        more = self._sched.run_step()
        if not more:
            self._run_final_blocks()
        return more

    def _run_final_blocks(self) -> None:
        """Run the final blocks, once, if the simulation has ended: ``$finish``
        ran or no event is left (not when ``run()`` only reached its
        ``max_time``). Their writes wake nothing: nothing runs after them."""
        if self._final_blocks and not self._finals_ran and self._sched.simulation_ended():
            self._finals_ran = True
            self._sched.run_final_blocks(self._final_blocks)

    def add_pre_step_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call *callback* (after settling pending drives) before every
        ``run_step()`` advances time; returns a function that removes it."""
        self._pre_step_callbacks.append(callback)

        def remove() -> None:
            if callback in self._pre_step_callbacks:
                self._pre_step_callbacks.remove(callback)

        return remove

    def drive(self, name: str, value: Value | int | float) -> None:
        """Drive a signal by name (convenience method). A ``real`` signal
        takes a float (an int is its bit pattern, as for any 64-bit signal)."""
        if isinstance(value, float):
            if name.split("[", 1)[0] not in self._reals:
                raise TypeError(f"drive({name!r}, {value!r}): only a real signal takes a float")
            value = Value(to_bits(value), width=64)
        if name in self._two_state_inputs and isinstance(value, Value) and value.mask:
            value = Value(value.known, width=value.width)
        self._sched.drive_signal(self._slot_name(name), value)

    def read_real(self, name: str) -> float:
        """Read a ``real`` signal (or real memory element, ``m[2]``) as a float."""
        if name.split("[", 1)[0] not in self._reals:
            raise TypeError(f"read_real({name!r}): not a real signal")
        return from_bits(self.read(name).val)

    @_reports_failures
    def settle(self) -> None:
        """Propagate pending external drives through combinational logic.

        Runs continuous-assign and combinational-always fixpoint for all
        signals written by ``drive()`` since the last ``settle()`` or
        ``run()`` call, without advancing simulation time or consuming
        events.  Use this to observe combinational outputs immediately
        after driving inputs without needing a fake clock edge.
        """
        self._sched.settle()

    def read(self, name: str) -> Value:
        """Read a signal by name (convenience method)."""
        return self._sched.read_signal(self._slot_name(name))

    def _address_name(self, name: str) -> str:
        """The inverse of `_slot_name`: slot ``m[3]`` of ``m [1:4]`` is
        ``m[4]``; slot ``z[4]`` of ``z [0:1][0:2]`` is ``z[1][1]``."""
        match = _ELEMENT_NAME.match(name)
        if match is None:
            return name
        mem = match.group(1)
        lows = self._memory_lows.get(mem)
        shape = self._memory_shapes.get(mem)
        indices = [int(i) for i in _INDEX.findall(match.group(2))]
        reversal = self._packed_reversals.get(mem)
        if (lows is None and shape is None and reversal is None) or len(indices) != 1:
            return name
        if shape is not None:
            flat = indices[0]
            indices = []
            for n in reversed(shape):
                flat, i = divmod(flat, n)
                indices.insert(0, i)
        if lows is not None and len(lows) == len(indices):
            indices = [i + low for i, low in zip(indices, lows, strict=True)]
        if reversal is not None:
            indices[0] = reversal - indices[0]
        return mem + "".join(f"[{i}]" for i in indices)

    def _slot_name(self, name: str) -> str:
        """``m[i]`` / ``m[i][j]`` with declared addresses -> the engines' slot
        name, for memories `lower_memory_bases` rebased or
        `flatten_unpacked_arrays` flattened (``m [1:4]``: ``m[4]`` is slot 3)."""
        if not name.endswith("]") or not (self._memory_lows or self._memory_shapes or self._packed_reversals):
            return name
        match = _ELEMENT_NAME.match(name)
        if match is None:
            return name
        mem = match.group(1)
        lows = self._memory_lows.get(mem)
        shape = self._memory_shapes.get(mem)
        reversal = self._packed_reversals.get(mem)
        if lows is None and shape is None and reversal is None:
            return name
        indices = [int(i) for i in _INDEX.findall(match.group(2))]
        if reversal is not None:
            if len(indices) != 1:
                return name
            indices[0] = reversal - indices[0]
        if lows is not None:
            if len(indices) != len(lows):
                return name
            indices = [i - low for i, low in zip(indices, lows, strict=True)]
        if shape is not None:
            if len(indices) != len(shape):
                return name
            flat = 0
            for i, n in zip(indices, shape, strict=True):
                if not 0 <= i < n:
                    return f"{mem}[-1]"  # out of range: reads x
                flat = flat * n + i
            indices = [flat]
        return f"{mem}[{indices[0]}]"

    @property
    def memory_names(self) -> list[str]:
        """Names of all DSL memories in the compiled design (compiled engine only)."""
        if self._engine != "compiled":
            return []
        codegen = getattr(self._sched, "_codegen", None)
        return list(codegen.mem_map) if codegen else []

    def load_memory(self, name: str, data) -> None:
        """Bulk-load a named DSL memory from a sequence or numpy array (compiled engine only).

        Raises:
            NotImplementedError: If the engine is not ``"compiled"``.
            ValueError: If *name* is not a known memory in the compiled design.
        """
        if self._engine != "compiled":
            raise NotImplementedError(f"load_memory() requires engine='compiled', got {self._engine!r}")
        from .compiled.compiled_scheduler import CompiledScheduler as _CSched

        sched = self._sched
        assert isinstance(sched, _CSched)  # noqa: S101
        sched.load_memory(name, data)

    def dump_memory(self, name: str, count: int) -> list[int]:
        """Read *count* elements from a named DSL memory (compiled engine only).

        Raises:
            NotImplementedError: If the engine is not ``"compiled"``.
            ValueError: If *name* is not a known memory in the compiled design.
        """
        if self._engine != "compiled":
            raise NotImplementedError(f"dump_memory() requires engine='compiled', got {self._engine!r}")
        from .compiled.compiled_scheduler import CompiledScheduler as _CSched

        sched = self._sched
        assert isinstance(sched, _CSched)  # noqa: S101
        return sched.dump_memory(name, count)

    @_reports_failures
    def batch_run(
        self,
        cycles: int,
        clock_name: str,
        clock_period: int = 10,
        events: list[tuple[int, str, int]] | None = None,
    ) -> int:
        """Run *cycles* full clock cycles in batch mode (compiled or vm-fast).

        Args:
            cycles: Number of full clock cycles to execute.
            clock_name: Name of the clock signal to toggle.
            clock_period: Period of one full clock cycle in time units.
            events: Optional list of ``(cycle, signal_name, value)`` tuples.
                Applied before the posedge of the given cycle.  Must be
                sorted by cycle number.

        Returns:
            Number of cycles actually completed.

        Raises:
            NotImplementedError: If the engine has no native batch runner.

        The VM runner requires untimed HDL, no queued events or callbacks, and
        a 1-bit clock. VM events target scalar signals up to 64 bits. It executes
        initial blocks on first use; zero cycles is a no-op. A partial cycle
        interrupted by ``$finish`` is not counted, and time stays at that phase.
        """
        clock_period *= self._timescale.api_scale  # (ticks)
        if self._engine == "vm-fast":
            if len(self._clocks) > 1:
                raise ValueError("VM batch execution supports at most one forked clock")
            return self._sched.batch_run(cycles, clock_name, clock_period, events=events)
        if self._engine != "compiled":
            raise NotImplementedError(f"batch_run() requires engine='compiled' or 'vm-fast', got {self._engine!r}")
        from .compiled.compiled_scheduler import CompiledScheduler as _CSched

        sched = self._sched
        assert isinstance(sched, _CSched)  # noqa: S101
        return sched.batch_run(cycles, clock_name, clock_period, events=events)

    @_reports_failures
    def run_cycles(
        self,
        cycles: int,
        clock_name: str | None = None,
        clock_period: int | None = None,
        events: list[tuple[int, str, int]] | None = None,
    ) -> int:
        """Run *cycles* full clock cycles at C speed (compiled or vm-fast).

        A convenience wrapper over :meth:`batch_run` for interactive,
        decision-driven testbenches: unlike ``run()``/``run_step()``, which
        cross into Python once per clock edge (posedge and negedge each pay
        a full event-loop round trip), this runs the whole block of cycles
        inside one ``nogil`` C loop and returns once. Call it repeatedly,
        interleaved with :meth:`drive`/:meth:`read`/:meth:`settle` between
        calls, when a testbench needs to inspect state and choose the next
        stimulus every *N* cycles rather than every single edge -- trading
        per-cycle visibility for throughput (there is no VCD tracing and no
        per-edge callback during the run itself).

        If *clock_name*/*clock_period* are omitted, they are taken from the
        sole :meth:`fork`-ed :class:`Clock` -- this method drives the clock
        itself (like ``batch_run``), so it doesn't work with ``run()``'s own
        clock-toggle event scheduling. Do not call ``run()``/``run_step()``
        and ``run_cycles()`` against the same clock signal in the same
        simulation: ``run()`` pre-schedules its own toggle events, which
        would race with the toggling done here.

        On the very first call, this also runs any pending t=0 ``initial``
        blocks (matching what ``run()`` does on its own first call) and
        initializes the clock signal to a known 0 before its first posedge.

        Args:
            cycles: Number of full clock cycles to execute.
            clock_name: Name of the clock signal to toggle. Inferred from
                the sole forked clock if not given.
            clock_period: Period of one full clock cycle in time units.
                Inferred from the sole forked clock if not given.
            events: Optional list of ``(cycle, signal_name, value)`` tuples.
                Applied before the posedge of the given cycle. Must be
                sorted by cycle number.

        Returns:
            Number of cycles actually completed (less than *cycles* if
            ``$finish`` fired partway through, including during a still-
            pending t=0 ``initial`` block).

        Raises:
            NotImplementedError: If the engine has no native batch runner.
            ValueError: If *clock_name*/*clock_period* are omitted and zero
                or more than one clock has been forked.
        """
        if self._engine not in ("compiled", "vm-fast"):
            raise NotImplementedError(f"run_cycles() requires engine='compiled' or 'vm-fast', got {self._engine!r}")

        if clock_name is None or clock_period is None:
            if len(self._clocks) != 1:
                raise ValueError(
                    "run_cycles() needs clock_name/clock_period given explicitly when "
                    f"{len(self._clocks)} clocks are forked (needs exactly 1 to infer them from)"
                )
            clock = self._clocks[0]
            if clock_name is None:
                clock_name = clock.signal.name
            if clock_period is None:
                if self._engine == "vm-fast" and clock.high_time != (clock.high_time + clock.low_time) // 2:
                    raise ValueError(
                        "VM run_cycles() requires a 50% duty clock; provide an explicit period to override"
                    )
                clock_period = clock.high_time + clock.low_time

        if self._engine == "vm-fast":
            return self.batch_run(cycles, clock_name, clock_period, events=events)

        from .compiled.compiled_scheduler import CompiledScheduler as _CSched

        sched = self._sched
        assert isinstance(sched, _CSched)  # noqa: S101

        if not self._run_cycles_clock_ready:
            # Mirror `_schedule_clock_events()`'s own initialization of the
            # clock signal to a known 0 before its first toggle. batch_run's
            # "clock was left high" recovery handles a LATER call finding
            # clk driven high by something else -- not a never-driven (X)
            # clock signal on this, the very first call.
            sched.drive_signal(clock_name, Value(0, width=self.signal(clock_name).width))
            self._run_cycles_clock_ready = True

        if sched.ensure_bootstrapped():
            return 0
        return sched.batch_run(cycles, clock_name, clock_period * self._timescale.api_scale, events=events)

    def _schedule_clock_events(self, clock: Clock, max_time: float) -> None:
        """Schedule clock toggle events up to *max_time*, continuing from
        where the previous call for this clock stopped.

        Only the first call initializes the clock signal and starts at t=0.
        (Every ``run()`` used to reschedule from t=0 and re-drive the clock
        low: a second ``run()`` replayed the already-simulated edges with
        time going backwards, so the design saw extra clock edges.)
        """
        t = self._clock_next_edge.get(clock.signal.name)  # (ticks)
        first = t is None
        if t is None:
            t = 0
        sig_name = clock.signal.name
        w = clock.signal.width
        scale = self._timescale.api_scale  # (*max_time* and the clock's times are in the API's unit)
        max_time = round(max_time * scale)
        high_time, low_time = round(clock.high_time * scale), round(clock.low_time * scale)

        if self._engine in ("vm", "vm-fast", "compiled"):
            sched = self._sched
            if first:
                sched.drive_signal(sig_name, Value(0, width=w))
            while t <= max_time:
                sched.schedule_at(t, ("clock_toggle", sig_name, Value(1, width=w)))
                t += high_time
                sched.schedule_at(t, ("clock_toggle", sig_name, Value(0, width=w)))
                t += low_time
        else:
            # Reference engine: schedule via event_queue
            if first:
                self._sched.drive_signal(sig_name, Value(1, width=w))
                self._sched.ctx.write_signal(sig_name, Value(0, width=w))
            while t <= max_time:
                self._sched.event_queue.schedule(t, _ClockToggle(sig_name, Value(1, width=w)))
                t += high_time
                self._sched.event_queue.schedule(t, _ClockToggle(sig_name, Value(0, width=w)))
                t += low_time
            if first:
                # Reset initial drive
                self._sched.ctx.write_signal(sig_name, Value(0, width=w))
        self._clock_next_edge[clock.signal.name] = t


class _ClockToggle:
    """Lightweight process-like object for clock toggle events."""

    __slots__ = ("sig_name", "state", "value")

    def __init__(self, sig_name: str, value: Value) -> None:
        self.sig_name = sig_name
        self.value = value
        self.state = None  # duck-type Process

    @property
    def id(self) -> int:
        return -1  # special ID for clock processes


# cm:3b8f0c
def take_final_blocks(module: Module) -> list[InitialBlock]:
    """Remove the final blocks (``FinalBlock``, IEEE 1800 9.2.3) from
    *module*'s initial blocks and return them, in order.

    The parser keeps them with the initial blocks so that every lowering pass
    treats their bodies as it does an initial block's; no engine runs them,
    the ``Simulator`` does at the end of the simulation."""
    finals = [block for block in module.initial_blocks if isinstance(block, FinalBlock)]
    if not finals:
        return finals
    module.initial_blocks = [block for block in module.initial_blocks if not isinstance(block, FinalBlock)]
    # Icarus runs them children first: an instance's (its instances' before
    # its own) ahead of its parent's, instances in order, a scope's own in
    # declaration order. Flattening listed each scope's own first. So: each
    # instance path ranks by its first appearance, and a scope's own blocks
    # sort after everything below it.
    rank: dict[str, int] = {}
    paths = []
    for block in finals:
        path = block.attributes.get(FINAL_SCOPE_ATTR, "")
        parts = path.split(".") if path else []
        prefixes = [".".join(parts[: i + 1]) for i in range(len(parts))]
        for prefix in prefixes:
            rank.setdefault(prefix, len(rank))
        paths.append(prefixes)
    order = sorted(range(len(finals)), key=lambda i: ([rank[p] for p in paths[i]] + [len(rank)], i))
    return [finals[i] for i in order]
