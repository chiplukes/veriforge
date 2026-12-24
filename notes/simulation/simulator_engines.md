# Simulator Engines

## Overview

The project has 4 simulation engines that all implement the same IEEE 1364-2005
scheduling semantics (Active → NBA → Delta-cycle convergence). They share the
same `Simulator` API and all consume the same model AST from elaboration.

```python
sim = Simulator(module, engine="reference")  # tree-walking, ground truth
sim = Simulator(module, engine="vm")         # bytecode VM, pure-Python interpreter
sim = Simulator(module, engine="vm-fast")    # bytecode VM, Cython interpreter (falls back to "vm" if unavailable)
sim = Simulator(module, engine="compiled")   # design-specific Cython codegen
```

See also: [simulator_python.md](simulator_python.md),
[simulator_bytecode_vm.md](simulator_bytecode_vm.md),
[simulator_compile_cython.md](simulator_compile_cython.md),
[endpoint_timing_model.md](endpoint_timing_model.md) — **critical reading
for anyone writing custom endpoint or testbench logic.**,
[cosim.md](cosim.md) — cross-simulator validation against Icarus Verilog.

Packed array indexing and its shared normalization are described in
[packed_arrays.md](packed_arrays.md).

## Engine Comparison

| | Reference | VM | VM-Fast | Compiled |
|---|-----------|------|---------|----------|
| **Strategy** | Tree-walking interpreter | Bytecode compiler + interpreter | Bytecode compiler + Cython interpreter | Design-specific Cython codegen |
| **Signal storage** | `dict[str, Value]` | `list[int]` (val/mask/width arrays) | `list[int]` (val/mask/width arrays) | C struct with `long long` arrays |
| **Delta loop** | Python iteration | Pure-Python loop | Cython C loop | Inlined C delta loop |
| **Performance** | ~16K cycles/s | ~3-5× faster than reference | ~5-10× faster than reference | ~50-100× faster than reference |
| **Timing controls** | Native coroutines | Fallback to reference executor | Fallback to reference executor | Fallback to reference executor |
| **Completeness** | Ground truth — most complete | All constructs via fallback | All constructs via fallback | All constructs via fallback |
| **Compilation step** | None | AST → bytecode (fast) | AST → bytecode (fast) | AST → .pyx → .pyd/.so (slow first time, cached) |

## The VM Engine Split: `"vm"` vs `"vm-fast"`

The bytecode VM has two interpreter backends controlled by `engine=`:

- **`"vm"`** — always uses the pure-Python `Interpreter`. No compiled extension
  required. Useful as a baseline and for testing the Python interpreter path in
  isolation.
- **`"vm-fast"`** — uses the Cython `_interp_fast` extension when available,
  silently falling back to pure-Python if the extension is not built. This is
  the right choice for production use where performance matters.

Internally, `VMScheduler` exposes `force_python=True/False` to control this.
The env var `VERIFORGE_DISABLE_CYTHON_VM=1` forces the pure-Python path
regardless of which engine name is used.

## File Layout

```
src/veriforge/sim/
├── scheduler.py            # Reference engine scheduler
├── evaluator.py            # Reference expression evaluator
├── executor.py             # Reference statement executor
├── value.py                # 4-state Value type (shared by all engines)
├── elaborate.py            # Hierarchy flattening (shared by all engines)
├── testbench.py            # Simulator API (shared entry point, engine selection)
├── event_queue.py          # Shared primitives: TimedEvent, EventQueueMixin, CoroutineMixin, SignalDictBase
├── vm/
│   ├── opcodes.py          # 85-opcode instruction set
│   ├── compiler.py         # AST → bytecode compiler
│   ├── interpreter.py      # Stack-based bytecode interpreter
│   ├── vm_scheduler.py     # VM event-driven scheduler
│   └── _interp_fast.pyx    # Cython fast interpreter + C delta loop
├── compiled/
│   ├── codegen.py           # AST → design-specific .pyx code generation
│   ├── compiler.py          # .pyx → .pyd/.so compilation + caching
│   ├── compiled_scheduler.py # Compiled engine scheduler
│   └── _*.py               # Internal: expr/stmt emitters, codegen helpers, wide-signal path
└── bench/
    ├── lowering.py          # All InterfaceLowering classes + compile_native()
    ├── plan.py              # BenchPlan: multi-domain testbench plan (clock domains, interfaces)
    ├── planner.py           # Auto-detect interfaces and build BenchPlan from DSL wrapper
    ├── runtime.py           # Testbench / LoweredDesign runtime wrappers
    └── interfaces.py        # Interface role/binding detection helpers
```

## Architecture

### Shared Infrastructure (event_queue.py)

All 3 engines share primitives from `event_queue.py`:
- **`TimedEvent`** — Priority queue entry `(time, seq, payload)`
- **`EventQueueMixin`** — `heapq`-based event scheduling (`_schedule_event`, `_pop_events_at`)
- **`CoroutineMixin`** — Coroutine lifecycle for timing-control fallback:
  `_run_initial_coro()`, `_resume_initial_coro()`, `_start_always_coro()`, `_resume_always_coro()`.
  Each engine implements 3 hooks: `_coro_sync_in()`, `_coro_sync_out()`, `_coro_post_resume()`.
- **`SignalDictBase`** — Dict-like wrapper over engine signal storage.
  Each engine implements 3 hooks: `_sig_map()`, `_read_sid()`, `_write_sid()`.
- **Public API** — `drive_signal()`, `read_signal()`, `signal_names()`, `schedule_at()`
- **Bootstrap sequence** — initial blocks → continuous assigns → combinational always → delta settle
- **Final blocks** — no engine schedules them: `Simulator` takes them out (`take_final_blocks`) and, once
  `simulation_ended()` (`$finish` ran or no event is left), calls `run_final_blocks()`, which runs their
  bodies on the reference executor (vm and compiled sync their state in and out, as for a fallback initial block)
- **Assertions** — no engine knows them: `lower_assertions` (sim/jumps.py) makes an immediate assertion a plain
  `if` (a bare `$error` as the default fail action, as Icarus reports it) and a concurrent assertion in procedural
  code an empty block; a module's concurrent assertions are left out (not checked; logged at info level)
- **Conditional events and mixed lists** — no engine knows `iff`: `lower_event_conditions` (sim/event_conditions.py)
  wraps a one-event always body in `if (c)`, makes a one-event wait `@(e); while (!c) @(e);`, and gives each
  conditional event in a longer list a hidden pulse register set by `always @(e) if (c)` (the list stays edge-only).
  An always block whose list mixes edges and levels runs as `always begin @(list) body end`
  (`lower_mixed_sensitivity`): the engines run a block with an edge as clocked, on its edges alone
- **`unique`/`priority`** — no engine knows them: `lower_unique_priority` (sim/jumps.py) gives a qualified case or
  if that has no `default`/final `else` one running `$warning` with Icarus' "value is unhandled for priority or unique
  case statement" (`unique0` none; overlapping items are not reported, as in Icarus)
- **Severity messages** — `$info`/`$warning`/`$error`/`$fatal` print Icarus' two lines, `ERROR: file:line: message`
  and `       Time: t  Scope: top.blk` (`severity.DisplayLog`; the scope is recorded where `%m` is substituted).
  The time is in ticks of the design's finest precision, as Icarus prints it (`sim/timescale.py`)
- **Time units** — no engine knows them: `lower_timescales` (sim/timescale.py) rewrites each module before
  flattening so the engines count ticks of the design's finest precision: delays scaled by the module's unit and
  rounded to its precision (`#1.0004` at 1ns/1ps is 1000 ticks), time literals (`#5ns`) in module units,
  `$time`/`$stime` rounded to whole units, `$realtime` in units, and `%t` arguments in ticks. The Simulator converts
  the Python API's times (top module's unit) with `TimeScale.api_scale`; `Simulator.time_ticks` is the engines' time
- **`$timeformat`/`$printtimescale`** — lowered by `lower_time_formats` (sim/timescale.py): a `$timeformat` call sets a
  hidden `__vf_timeformat` in the top module, and each `%t` field becomes `%s` of a choice by it among `$sformatf`
  texts (rounded half up in integers, padded as Icarus pads); `$printtimescale` becomes a `$display` of the text
- **Static locals** — no engine knows lifetimes: `materialize_process_locals` gives a static block local with an
  initializer a module variable's initializer (set once, at time 0), and moves a function's static locals
  (`static`, or initialized with no lifetime in a static function) to module variables `__vf_static_<f>__<name>`;
  task locals are module variables already (`materialize_task_locals`). Constant evaluation still treats a
  function's moved locals as its own (`FunctionDecl.static_storage`), initialized on each constant call

### Engine-Specific Hooks

Each engine implements:
- **`_run_delta_loop()`** — One delta cycle: continuous assigns + edge-triggered sequential logic
- **`_raw_read(sid)`** / **`_raw_write(sid, val, mask)`** — Signal storage access
- **`_run_continuous_assigns()`** — Evaluate all continuous assign processes

### Timing Control Fallback

VM and compiled engines cannot natively handle `#delay` or `@(edge)` controls.
When a process contains timing, the engine falls back to the reference
`StatementExecutor.execute_coroutine()`:

1. Sync internal signal state → reference `EvalContext`  — O(n_signals) copy
2. Resume the coroutine (runs under reference executor)
3. Sync reference `EvalContext` → internal signal state  — O(n_signals) copy
4. Schedule next resume based on timing control

**Performance cost:** each coroutine resume costs ~200 µs (two full O(n_signals)
signal syncs + Python overhead). For a clock generator (`always #5 clk = ~clk`)
this caps the compiled engine at ~reference-engine speed for that process and
adds O(n_signals) work per edge. **Rule of thumb: keep clock generation in the
testbench `Clock` helper / `batch_run()`, not in DUT `initial`/`always` blocks
— or expect ~10–100× slowdown for the affected processes.**

Initial blocks with system tasks (`$display`, `$readmemh`, etc.) also route
through the reference executor fallback, incurring the same sync cost on every
elaboration call.

The compiled engine emits a `UserWarning` during `Simulator` construction for
each process that will fall back, naming the process index, the fallback reason,
and a cost estimate.

`Simulator.engine_report()` surfaces the same information programmatically
(no need to capture warnings):

```python
sim = Simulator(module, engine="compiled")
sim.engine_report()
# {"engine": "compiled", "native_processes": 3, "fallback_processes": 1,
#  "fallback_reasons": ["always block 1: timing control (#delay or @event) "
#                       "→ coroutine fallback; expect ~10-100x slower..."]}
```

For `"reference"`/`"vm"`/`"vm-fast"`, every `initial`/`always` block runs
natively, so `fallback_processes` is always `0` and `fallback_reasons` is
always empty.

## Key Design Decisions

### Several Drivers of One Net

No engine resolves drivers itself: each writes a continuous assignment's
target bits when it runs. `sim/net_drivers.py` (`resolve_net_drivers`, run by
`Simulator` after `flatten_unpacked_arrays`) rewrites every bit with more
than one driver into ordinary assignments -- each driver's value and enable
as hidden `__vf_ndv*`/`__vf_nde*` nets, combined into `__vf_nres*` -- so the
four engines agree without engine code. Static conflicts (two always-on
drivers) are `Simulator.driver_conflicts` and logged as warnings.

### Net Reads in the Step Their Inputs Change

Every engine updates a continuously assigned net in the delta after its
inputs change, so a process that writes a variable (or forces a net) and
reads a net it drives before waiting would see the old value; Icarus
updates most nets at once. `sim/immediate_nets.py` (`propagate_net_reads`,
after `lower_display_args`) rewrites such a read without engine code: the
statement first computes the net's driver expression (through a chain of
nets) into a `__vf_now*` variable and reads that. After the step settles the
two agree, so a read the pass over-approximates changes nothing. Gates,
bitwise operators, `?:`, concatenations and shifts keep the delta (as Icarus
schedules them); a forced net's selection and the resolution logic are
marked `net_drivers.IMMEDIATE_ATTR`.

### Mask Propagation in Compiled Engine

The compiled engine's continuous assign code generation tracks per-expression
x/z masks via `_emit_mask_expr()`. For ternary expressions (`cond ? a : b`),
only the selected branch's mask propagates — preventing false X from unselected
branches with uninitialized signals.

### z: val 1 under the mask

Every engine stores z apart from x: a masked bit is x with val 0 and z with
val 1 (`Value.raw` keeps it; the plain `Value(val, mask=...)` constructor
clears val under the mask, giving x). Operators produce x; data movement
keeps the raw bits. reference, vm and vm-fast store and load raw bits
everywhere. The compiled engine's operator code leaves junk val bits under
the mask, so it keeps z only in the signals and memories that
`z_values.z_capable_signals` finds (`CythonCodegen._scan_z_signals`:
`_z_sids`, `_z_mems`). Stores into those keep raw bits with each operator
result inside cleaned (`$__z2x`), z-sensitive readers (display, `===`, case,
the `?:` merge) read raw only for expressions with a z-capable leaf, truth
readers (an `if`/`for` condition, `&&`, `||`; vm-fast's `&&`/`||` too)
clear val under the mask of such an expression, and
`CompiledScheduler` reads other signals with val cleared. A net starts at z
(`net_drivers.start_nets_floating` sets a `'z` initial value; a net array's
elements start at z through `starts_floating`: `_mem_floating` on compiled).
See [known issues](../developer/known_issues.md) for the limits.

### Bootstrap Guard

Initial blocks and always-with-timing scheduling run only once (guarded by
`_bootstrapped` flag). Continuous assign re-evaluation and combinational always
blocks run on every `run()` call to propagate external `drive()` changes.

At the first `run()` or `settle()`, `always_comb`/`always_latch` run once;
an `always @*` or level-sensitive block waits for a change, as in Icarus.
The changes it sees there, never as edges, are drives made before start-up
and the nets continuous assignments drive at time 0
(`scheduler.constant_driven_signals`: `wire w = 8'h5;`, `assign d = a <<< 2;`
of an unwritten `a`, and their continuous fan-out, when not all x or z),
which reach their value before any block waits; they count as changes made
after the time-0 initial blocks start. One reading a variable's declaration
initializer isn't one (Icarus -g2012).

An edge-triggered `always` that Icarus starts after an initial block (an
instance's processes first, then source order) misses that block's time-0
edges, as in Icarus (`start_order.guard_late_edge_blocks`).

### Compiled Delta-Loop Engines (`VERIFORGE_DELTA_ENGINE`)

The compiled engine's `delta_loop` (the per-edge settle loop) has two
implementations, chosen per design at codegen time. The default, `auto`, uses
`queue` for designs with more than 64 continuous-assign/combinational
processes and `scan` otherwise; set `VERIFORGE_DELTA_ENGINE=scan` or `=queue`
to force one.

- `scan`: every delta iteration scans all signals for dirty flags
  and checks every continuous-assign/combinational process's sensitivity.
  Per-iteration cost scales with total design size; cheapest per process
  actually executed.
- `queue`: sparse dirty lists plus a
  static reader index, so each iteration only touches processes whose inputs
  changed, and pure continuous assigns skip reruns on unchanged inputs.
  Per-iteration cost scales with real activity.

Results and delta-iteration counts are identical either way (enforced by
`tests/test_sim/compiled/test_delta_engine_equivalence.py`); only speed
differs. `queue` is roughly 1.5-5x faster on larger designs at low-to-moderate
activity, and slower (down to ~0.65x measured) when most of the design is
active every cycle, or when the design is tiny. On a real 3112-process
streaming pipeline that keeps most of its datapath busy, `queue` measured
~1.03x. See `notes/plans/work_queue_delta_engine.md` for measurements.

## Test Coverage

### Testing Strategy

Every engine is tested independently — the test suite does not rely on the
auto-selection logic to exercise both VM backends. Key principle: using the
package chooses the fastest available engine, but testing must verify that
each engine works correctly on its own.

The cross-validation file (`test_validation/test_vm_vs_reference.py`) always
runs `"vm"` and `"vm-fast"` separately and compares each against `"reference"`.
`"compiled"` is compared when the Cython toolchain is available.

### Parametrize Convention

Tests that are meaningful across multiple engines use:
```python
@pytest.mark.parametrize("engine", ["reference", "vm", "vm-fast"])
# or for compiled-engine tests:
ENGINES = ["reference", "vm", "vm-fast", "compiled"]
```

Tests that target VM internals specifically (e.g. `TestArithmeticOps`,
`TestXZPropagation`) are parametrized over `["vm", "vm-fast"]` only.

### Coverage by File

Cross-engine tests (parametrized across reference + vm + vm-fast, + compiled when available):
- `test_darkriscv_constructs.py` — DarkRISCV-style patterns
- `test_structural_patterns.py` — 21 structural pattern classes
- `test_vm_vs_reference.py` — VCD-level cross-validation, all engines

VM-specific unit tests (parametrized over vm + vm-fast):
- `test_vm.py` — bytecode compiler, interpreter, scheduler, arithmetic/logic/X-Z ops

Additional sim tests:
- `test_scheduler.py`, `test_evaluator.py`, `test_executor.py`, `test_testbench.py`
- `test_value.py`, `test_value_widths.py`, `test_vcd.py`
- `test_hierarchy.py`, `test_memory.py`, `test_generate.py`, `test_function_task.py`
- `test_sim_sv.py`, `test_precedence_and_fixes.py`, `test_param_width.py`
- `compiled/` — compiled engine unit tests, feature-organized package (4600+ parametrized, most `@pytest.mark.slow`)
- `test_compiled_batch_run_propagation.py`, `test_compiled_latent_risks.py`
- `test_wide_signal_catchall.py`, `test_multi_domain_runner.py`
- Endpoint tests: `test_axi_lite_master.py`, `test_axis_endpoints.py`, `test_axis_frame.py`,
  `test_membus_endpoints.py`, `test_stream_protocol.py`
- Bench native tests: `test_bench_native.py`, `test_bench_plan.py`, `test_bench_planner.py`,
  `test_bench_runtime.py`, `test_planner_naming_fallback.py`
- Cross-engine with real-world designs: `test_ibex_examples.py`, `test_pulp_axi_examples.py`,
  `test_pulp_common_cells_examples.py`, `test_pulp_ready_valid_examples.py`
- `test_coordinator_strict.py`, `test_combinational_coordinator.py`, `test_interface_detection.py`

Integration tests:
- `test_darkriscv.py` — preprocess, parse, simulation boot

## Testbench Performance Patterns

The compiled engine can execute in two modes, and the choice of testbench
structure determines which mode is used — leading to a **500x performance
difference**.

### The problem: `initial` blocks with timing

Any `initial` block containing `#delay`, `@(event)`, or `while(1)` with
timing runs as a **Python coroutine** in the VM and compiled engines.
Each coroutine resume requires:

1. Sync all (or targeted) signal values from C arrays → Python `EvalContext`
2. Resume the Python coroutine (one `next(coro)` call)
3. Sync changed values back from Python → C arrays
4. Re-insert into the Python event queue

A coroutine waiting at an `@(...)`/`wait` resumes before the NBA region of
the change that fires it: when one waits, the scheduler runs the time step in
regions (`_run_deltas_from_events`, `_step_deltas`). Each region settles
the continuous assigns (compiled `settle_dirty_conts`: a coroutine that
suspends then reads an `@(negedge r[1])` net, `assign __vf_ev0 = r[1];`,
settled), fires the native clocked processes the changes trigger (vm
`run_delta_loop(seq_only=True)`, compiled `set_seq_only`), resumes the
coroutines whose event fired, settling the native logic with NBAs held in
between (`hold_nba`, `set_nba_hold`), then applies the native NBAs
(`nba_only`, `set_nba_only`) and the coroutines' (held since the step's
events: `_coro_run_step_events(keep_nba=True)`); their changes start the
next region. Without a waiting coroutine a step is one plain delta loop.
Reference wakes them inside its delta loop (`Scheduler._run_deltas`), whose
NBA region waits for the active region to empty.

This costs ~200μs per resume. For a clock generator
(`initial while(1) #5 CLK = !CLK`), that's one resume per clock edge —
**100,000 Python round-trips for 500K time units**. The compiled engine's
C delta loop finishes in ~1μs per edge, but the Python wrapper overhead
dominates.

### Impact by pattern

| Testbench pattern | Engine mode | Per-edge cost | 500K time units |
|---|---|---|---|
| `initial while(1) #5 CLK = !CLK` | Step (coroutine) | ~200μs | ~163s |
| No timing, `batch_run()` from Python | Batch (pure C) | ~1μs | ~0.3s |

### Guidelines for fast simulation

1. **Never put clock generators in Verilog `initial` blocks** when using
   the compiled engine. Use `batch_run()` instead, which toggles the clock
   in a C loop with `nogil`.

2. **Move reset sequences to Python**. Instead of `initial #1000 RES = 0;`,
   pass `events=[(100, "RES", 0)]` to `batch_run()` which applies the
   event inside the C loop.

3. **Keep Verilog testbenches minimal** — just wire declarations and
   module instantiation. No `initial` blocks with timing, no `always`
   blocks in the testbench.

4. **Use `sim.run(max_time=0)`** to execute simple initial blocks like
   `$readmemh` and settle combinational logic before switching to
   `batch_run()`.

### Recommended testbench structure

**Verilog (minimal wrapper — no timing)**:
```verilog
module testbench;
    reg CLK = 0;
    reg RES = 1;
    // No initial blocks! Clock and reset driven by Python.
    my_dut dut(.clk(CLK), .rst(RES));
endmodule
```

**Python (drives everything)**:
```python
sim = Simulator(top, engine="compiled", design=design)
sim.run(max_time=0)  # $readmemh + settle

# Single batch_run call — entire sim in C
events = [(100, "RES", 0)]  # release reset at cycle 100
sim.batch_run(50000, "CLK", clock_period=10, events=events)

# Read results — display_output is populated by batch_run
print(sim.display_output)
print(sim.read("dut.PC"))
```

### `batch_run` API

```python
sim.batch_run(
    cycles=50000,           # number of full clock cycles
    clock_name="CLK",       # signal to toggle (posedge then negedge)
    clock_period=10,         # time units per cycle (for sim.time tracking)
    events=[                 # optional: scheduled signal changes
        (100, "RES", 0),     # at cycle 100, set RES = 0
        (200, "IRQ", 1),     # at cycle 200, set IRQ = 1
        (201, "IRQ", 0),     # at cycle 201, clear IRQ
    ],
)
```

Events are applied before the posedge of the specified cycle, inside the
C loop. They must be sorted by cycle number. This allows driving reset
sequences, interrupt pulses, and other one-shot stimulus without leaving C.

### `run_cycles`: when stimulus depends on a value read back mid-run

`batch_run`'s `events=` list must be fully known before the call — it can't
express "read a signal, decide what to drive next, repeat." That pattern
traditionally forces `fork(Clock(...))` + `run_step()`, paying a full Python
round trip per clock **edge**.

`sim.run_cycles(cycles, clock_name=None, clock_period=None, events=None)`
is a thin wrapper over `batch_run` for exactly this case: it runs a whole
block of full cycles in the same C loop, then returns once, so the round
trip is paid once per **block** instead of once per **edge**. Call it
repeatedly, interleaved with `drive()`/`read()`/`settle()`:

```python
sim = Simulator(top, engine="compiled", design=design)
sim.fork(Clock(sim.signal("CLK"), period=10))
sim.drive("RES", 1)
sim.run_cycles(4)          # reset for 4 cycles; also bootstraps + inits CLK
sim.drive("RES", 0)

while not done:
    sim.run_cycles(10)     # advance 10 cycles at C speed
    if sim.read("status") == NEEDS_MORE_DATA:
        sim.drive("data_in", next_word())
```

`clock_name`/`clock_period` are inferred from the sole forked `Clock` if
omitted. Measured on a representative DUT: `run_step()` ran ~209K cycles/s;
`run_cycles(1)` (a decision every cycle) was already ~2.6x faster at ~539K
(one round trip per full cycle instead of per edge); `run_cycles(10)`
reached ~2.4M (~11.6x); larger chunks approach `batch_run`'s own ceiling.
Pick the largest chunk size your decision logic tolerates.

No VCD tracing or per-edge callback fires during the `nogil` loop itself —
waveform capture only sees the chunk boundaries. Don't mix `run()`/
`run_step()` and `run_cycles()` against the same clock signal: `run()`
pre-schedules its own clock-toggle events, which would race with the
toggling `run_cycles()` does internally.

## Engine-Native Bench Lowering

`batch_run` works when clock and reset are the only testbench externals.
For AXI-Stream, AXI-Lite, and AXI4 stimulus that also needs to run at
compiled-engine speed, use `compile_native` from `veriforge.sim.bench`.

`compile_native` synthesises a DSL wrapper module containing the bench
FSMs alongside the DUT so that the *entire* testbench — bench stimulus
and DUT logic — runs as a single compiled module with no Python
coroutine overhead.

Supported lowerings:

| Lowering | DUT-side role | Bench role |
|---|---|---|
| `AXIStreamSourceLowering` | AXI-Stream slave | Fixed-beat source FSM (PRNG or fixed data) |
| `AXIStreamSinkLowering` | AXI-Stream master | Always-ready capture sink |
| `AXILiteMasterLowering` | AXI-Lite slave | Scripted write/read master FSM |
| `AXILiteSlaveLowering` | AXI-Lite master | Memory-backed single-beat slave responder |
| `AXI4SlaveLowering` | AXI4 master | Memory-backed INCR-burst responder |
| `AXI4MasterLowering` | AXI4 slave | Scripted single-beat write/read master FSM |
| `MemBusMasterLowering` | MemBus slave | Scripted synchronous-bus write/read master |
| `MemBusResponderLowering` | MemBus master | Memory-backed synchronous-bus slave responder |

```python
from veriforge.sim.bench import (
    Testbench, compile_native,
    AXILiteMasterLowering, AXILiteOp, AXI4SlaveLowering,
)

bench = Testbench(dut_module)
lowered = compile_native(
    bench,
    lowerings={"s_axil": AXILiteMasterLowering(operations=[
        AXILiteOp.write(0x00, 0xDEAD_BEEF),
        AXILiteOp.read(0x00),
    ])},
)
sim = Simulator(lowered.wrapper, design=lowered.design, engine="compiled")
# ... run as normal, read lowered.capture_signals after sim.run(...)
```

See [bench_native_lowering.md](bench_native_lowering.md) for full
API reference, all eight lowerings, complete examples, and performance guidance.
