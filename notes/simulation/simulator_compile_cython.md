# Compiled Cython Simulation Engine

## Overview

The compiled Cython engine is the third simulation engine in the project,
alongside the reference (tree-walking) engine and the bytecode VM engine.
Instead of interpreting bytecode through a generic Cython switch loop, it
generates a **design-specific `.pyx` file** at elaboration time, compiles
it to a native extension module, and imports it — analogous to how Verilator
compiles Verilog to C++, but targeting Cython for seamless Python integration.

```
Model AST ──► Cython codegen ──► .pyx file ──► C compiler ──► .so/.pyd ──► import & run
              (our code)         (cache dir)    (gcc/msvc)    (cache dir)   (Python API)
```

The DUT is compiled; the testbench remains in Python and interacts with the
compiled module through the standard `Simulator` API (`signal()`, `drive()`,
`read()`, `run()`, `run_step()`). This is a drop-in replacement for
`engine="vm"` or `engine="reference"`.

For batch workloads (e.g. running thousands of cycles without per-cycle Python
callbacks), the `batch_run()` method on `CompiledScheduler` runs N clock cycles
entirely in C — yielding roughly 10–60× the throughput of step mode.

---

## Architecture

### File Layout

```
src/veriforge/sim/compiled/
├── __init__.py              # Public API: CythonCodegen, CythonCompiler, CompiledScheduler
├── codegen.py               # CythonCodegen — orchestrates full .pyx generation
├── compiler.py              # CythonCompiler — .pyx → .so/.pyd + caching
├── compiled_scheduler.py    # CompiledScheduler — Simulator-compatible adapter
├── _expr_emitter.py         # Expression → inline C emission mixin
├── _stmt_emitters.py        # Statement → Cython emission mixin
├── _process_compiler.py     # Process (always/initial/cont) compilation mixin
├── _gen_sections.py         # Delta-loop, SimCtx, and Python API generation
├── _gen_wide_section.py     # Wide (>64-bit) signal section generation
├── _gen_narrow_accessors.py # Narrow signal read/write accessor helpers
├── _gen_narrow_assign.py    # Narrow signal assignment codegen
├── _gen_narrow_stage.py     # Narrow signal staging helpers
├── _gen_narrow_tail.py      # Narrow signal tail codegen
├── _wide_emitter.py         # Wide expression emission helpers
└── _codegen_utils.py        # Shared codegen utility functions
```

### Where It Fits

```
┌────────────────────────────────────────────────────────────────┐
│  Simulator (testbench.py)                                      │
│  signal(), fork(), run() — same API for all step-mode engines  │
├────────────────────────────────────────────────────────────────┤
│  engine="compiled"   │  engine="vm"  │  engine="reference"     │
├──────────────────────┤               │                         │
│  CompiledScheduler   │  VMScheduler  │  Scheduler              │
│  Wraps the generated │  Bytecode     │  Tree-walking           │
│  extension module    │  interpreter  │  evaluator/executor     │
├──────────────────────┤               │                         │
│  Generated .pyx      │  CyContext    │                         │
│  (design-specific    │  (generic     │                         │
│   C code, nogil)     │   interpreter)│                         │
└──────────────────────┴───────────────┴─────────────────────────┘
```

### Scheduler Interface

`CompiledScheduler` implements the same interface as `Scheduler` and
`VMScheduler`, so `Simulator` can use it as a drop-in:

| Method | Description |
|--------|-------------|
| `elaborate(module, *, source_files=None)` | Generate .pyx, compile, import, initialize signals |
| `run(max_time=)` | Run event loop to completion |
| `run_step()` | Advance one time step, return True if events remain |
| `drive_signal(name, value)` | Drive a signal from the testbench |
| `read_signal(name)` | Read a signal value |
| `schedule_at(time, proc)` | Schedule a process at a given time |
| `load_memory(name, data)` | Bulk-write a DSL memory from a sequence or numpy array |
| `dump_memory(name, count)` | Read `count` elements from a DSL memory into a list |
| `time` (property) | Current simulation time |
| `display_output` (property) | Collected $display output |

The `elaborate()` method is where the compilation happens. It:

1. Walks the module AST to compute signal layout and process categorization
   (reusing analysis logic from the VM compiler)
2. Calls `CythonCodegen` to generate the `.pyx` source
3. Calls `CythonCompiler` to compile (or load from cache) the extension
4. Imports the compiled module and creates the internal `CompiledSimulator`
   object (a `cdef class` in the generated extension)
5. Initializes signal values and builds the name→ID mapping

After elaboration, `drive_signal` / `read_signal` translate signal names
to integer IDs and delegate to the compiled module's `cpdef` methods.
`run_step` calls the compiled `step()` method which runs the design-specific
delta loop entirely in C (`nogil`).

---

## Why Compile Instead of Interpret?

The bytecode VM eliminates Python dispatch but still pays for:

1. **Opcode decode** — the `switch(op)` in `_execute_core()` runs per
   instruction, even though the instruction sequence is fixed per design
2. **Stack machine overhead** — every expression pushes/pops `SVal` structs
   through a value stack, adding memory traffic
3. **Generic code** — the interpreter handles all 85 opcodes for all designs;
   the C compiler cannot specialize or inline across instruction boundaries

A compiled approach eliminates all three. The generated C code is a direct
translation of the design's logic with expressions inlined, signals accessed
by direct array index, and no decode loop. The C compiler applies constant
folding, register allocation, and instruction scheduling across the entire
design.

### Comparison with Verilator

| Aspect | Verilator | This Engine |
|--------|-----------|-------------|
| Input | Verilog → AST | Model AST (already parsed) |
| Output | C++ source | Cython `.pyx` source |
| Compilation | g++/clang++ | Cython → C → gcc/msvc |
| Testbench language | C++ (or cocotb via VPI) | Python (native) |
| Two-state optimization | Yes (default) | Possible (skip mask ops) |
| Design-specific code | Yes | Yes |
| Runtime integration | Standalone binary | Python extension module |
| GIL interaction | N/A | `nogil` blocks for hot path |

---

## Dynamic Cython Compilation

The engine uses programmatic `cythonize()` + `importlib` to compile and
import extensions at runtime. This is the same pattern used by Jupyter's
`%%cython` magic and SageMath.

```python
# Simplified flow (actual implementation in compiler.py)
def compile_and_import(pyx_source: str, module_name: str, cache_dir: str):
    write_file(os.path.join(cache_dir, f"{module_name}.pyx"), pyx_source)
    write_file(os.path.join(cache_dir, "setup.py"), generated_setup_script)

    # Step 1: .pyx -> .c. The script calls cythonize() with
    # language_level=3, boundscheck/wraparound/initializedcheck/nonecheck
    # off and cdivision on, on a thread with a large stack.
    subprocess.run([sys.executable, "setup.py", "cythonize"], cwd=cache_dir)
    # Step 2: .c -> .so/.pyd, through ParallelBuildExt in a fresh process.
    subprocess.run([sys.executable, "setup.py", "build_ext", "--inplace"], cwd=cache_dir)

    spec = importlib.util.spec_from_file_location(module_name, so_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
```

The two steps are separate processes so that Cython's memory is released
before the C compiler starts. Python keeps the memory of Cython's parse
tree after translation finishes, so a single-process build held it
(about 13 GB for the 1M-line `axis_pix_correction2` design) for the whole C
compile. For that design under gcc (2026-11-07), the Cython step peaks at
12.2 GB and `cc1` at 7.7 GB; run one after the other, the build peaks at
14.0 GB of system memory instead of about 20 GB. Wall time is unchanged
(19 minutes). Both steps share one deadline (`VERIFORGE_COMPILE_TIMEOUT`).
A step killed by a signal with no error output (the Linux out-of-memory
killer) is reported as a likely memory failure, naming the step.

### Compilation Time

| Stage | Estimated Time | Notes |
|-------|---------------|-------|
| Code generation (AST → .pyx) | < 100ms | String formatting |
| Cython translation (.pyx → .c) | ~1-2s | Depends on code size |
| C compilation (.c → .so/.pyd) | ~3-8s | gcc/msvc |
| **Total first-time compile** | **~5-10s** | One-time per design |
| Cached re-import | < 50ms | Skip compilation |

### Caching

Compiled binaries are cached by a hash of the generated `.pyx` source plus
the Python version, Cython version, and platform tag. Cache location:
`.cycache/` under CWD by default (override with `VERILOG_TOOLS_COMPILE_CACHE`
env var). On cache hit, the
extension is imported directly without recompilation.

---

## Generated Code Structure

Each design produces a self-contained `.pyx` module. The structure is
illustrated here for a counter design with `clk`, `rst`, `count` signals
and one continuous assign.

### Signal Constants and Context

```cython
# cython: language_level=3, boundscheck=False, wraparound=False
# cython: cdivision=True, initializedcheck=False, nonecheck=False

from libc.string cimport memcpy

DEF N_SIGS = 5
DEF SIG_CLK = 0
DEF SIG_RST = 1
DEF SIG_COUNT = 2
DEF SIG_SUM = 3
DEF SIG_A = 4

DEF W_CLK = 1
DEF W_RST = 1
DEF W_COUNT = 8
DEF W_SUM = 9
DEF W_A = 8

cdef struct SimCtx:
    long long val[N_SIGS]
    long long mask[N_SIGS]
    int       width[N_SIGS]
    long long nba_val[N_SIGS]
    long long nba_mask[N_SIGS]
    int       dirty[N_SIGS]
    int       nba_pending
    long long sim_time

cdef inline long long wmask(int w) noexcept nogil:
    if w >= 64:
        return -1
    return (1LL << w) - 1
```

### Process Functions

One `cdef inline` function per process, all `noexcept nogil`:

```cython
cdef inline void cont_0(SimCtx *c) noexcept nogil:
    """assign sum = a + count"""
    cdef long long v = (c.val[SIG_A] + c.val[SIG_COUNT]) & wmask(W_SUM)
    cdef long long m = c.mask[SIG_A] | c.mask[SIG_COUNT]
    if m:
        v = 0
        m = wmask(W_SUM)
    if v != c.val[SIG_SUM] or m != c.mask[SIG_SUM]:
        c.val[SIG_SUM] = v
        c.mask[SIG_SUM] = m
        c.dirty[SIG_SUM] = 1

cdef inline void seq_0(SimCtx *c) noexcept nogil:
    """always @(posedge clk) if (rst) count <= 0 else count <= count + 1"""
    if c.val[SIG_RST] & 1:
        c.nba_val[SIG_COUNT] = 0
        c.nba_mask[SIG_COUNT] = 0
    else:
        c.nba_val[SIG_COUNT] = (c.val[SIG_COUNT] + 1) & wmask(W_COUNT)
        c.nba_mask[SIG_COUNT] = c.mask[SIG_COUNT]
    c.nba_pending = 1
```

### Delta Loop

Design-specific — sensitivity checks are inlined, no CSR lookup:

```cython
cdef int delta_loop(SimCtx *c, long long *sv, long long *sm) noexcept nogil:
    cdef int it, i, changed
    cdef int fire_seq_0 = 0

    # Edge detection: posedge clk
    if (c.val[SIG_CLK] & 1) and not (sv[SIG_CLK] & 1):
        fire_seq_0 = 1

    for it in range(1000):
        changed = 0

        # Continuous assigns on dirty inputs
        if c.dirty[SIG_A] or c.dirty[SIG_COUNT]:
            cont_0(c)

        # Sequential processes (fire once per time step)
        if fire_seq_0:
            seq_0(c)
            fire_seq_0 = 0

        # Apply NBAs
        if c.nba_pending:
            for i in range(N_SIGS):
                if c.nba_val[i] != c.val[i] or c.nba_mask[i] != c.mask[i]:
                    c.val[i] = c.nba_val[i]
                    c.mask[i] = c.nba_mask[i]
                    c.dirty[i] = 1
                    changed = 1
            c.nba_pending = 0

        # Re-run dirty continuous assigns
        if c.dirty[SIG_A] or c.dirty[SIG_COUNT]:
            cont_0(c)

        # Clear dirty flags, check convergence
        for i in range(N_SIGS):
            if c.dirty[i]:
                changed = 1
            c.dirty[i] = 0

        if not changed:
            break

    return it
```

### Python API (Generated)

```cython
cdef class CompiledSim:
    cdef SimCtx ctx
    cdef long long _snap_v[N_SIGS]
    cdef long long _snap_m[N_SIGS]

    def __init__(self):
        cdef int i
        for i in range(N_SIGS):
            self.ctx.val[i] = 0
            self.ctx.mask[i] = wmask(self.ctx.width[i])
            self.ctx.dirty[i] = 0
            self.ctx.nba_val[i] = 0
            self.ctx.nba_mask[i] = 0
        self.ctx.nba_pending = 0
        self.ctx.sim_time = 0

    cpdef void drive(self, int sid, long long v, long long m):
        if v != self.ctx.val[sid] or m != self.ctx.mask[sid]:
            self.ctx.val[sid] = v
            self.ctx.mask[sid] = m
            self.ctx.dirty[sid] = 1

    cpdef tuple read(self, int sid):
        return (self.ctx.val[sid], self.ctx.mask[sid])

    cpdef int step(self):
        memcpy(self._snap_v, self.ctx.val, N_SIGS * sizeof(long long))
        memcpy(self._snap_m, self.ctx.mask, N_SIGS * sizeof(long long))
        cdef int deltas
        with nogil:
            deltas = delta_loop(&self.ctx, self._snap_v, self._snap_m)
        return deltas

    cpdef void set_time(self, long long t):
        self.ctx.sim_time = t

    cpdef int batch_run(self, int cycles, int clk_sid):
        """Run N clock cycles entirely in C. Returns final cycle count."""
        cdef int cy
        with nogil:
            for cy in range(cycles):
                memcpy(self._snap_v, self.ctx.val, N_SIGS * sizeof(long long))
                memcpy(self._snap_m, self.ctx.mask, N_SIGS * sizeof(long long))
                self.ctx.val[clk_sid] = 1
                self.ctx.dirty[clk_sid] = 1
                delta_loop(&self.ctx, self._snap_v, self._snap_m)

                memcpy(self._snap_v, self.ctx.val, N_SIGS * sizeof(long long))
                memcpy(self._snap_m, self.ctx.mask, N_SIGS * sizeof(long long))
                self.ctx.val[clk_sid] = 0
                self.ctx.dirty[clk_sid] = 1
                delta_loop(&self.ctx, self._snap_v, self._snap_m)

                self.ctx.sim_time += 1
        return cy
```

---

## Expression Codegen

Expressions compile to inline C expressions (no stack, no temporaries):

```
AST Expression                    Generated Cython
───────────────                   ─────────────────
BinaryOp("+", a, b)         →    (c.val[SIG_A] + c.val[SIG_B]) & wmask(W)
BinaryOp("&", a, b)         →    c.val[SIG_A] & c.val[SIG_B]
UnaryOp("~", a)             →    (~c.val[SIG_A]) & wmask(W)
TernaryOp(cond, t, f)       →    (t_expr if (cond_expr & 1) else f_expr)
BitSelect(a, 3)             →    (c.val[SIG_A] >> 3) & 1
RangeSelect(a, 7, 4)        →    (c.val[SIG_A] >> 4) & 0xF
Concat(a, b)                →    (c.val[SIG_A] << W_B) | c.val[SIG_B]
```

For complex sub-expressions, the codegen emits `cdef long long` temporaries
to keep generated lines readable and avoid repeated evaluation.

### X/Z Propagation

The codegen generates 4-state logic by default (`val`/`mask` pairs). When
static analysis determines that signals are always fully defined (e.g.,
testbench-driven inputs, registers with reset), 2-state code is generated
instead — mask operations are omitted entirely for those paths.

---

## Statement Codegen

```
AST Statement                     Generated Cython
───────────────                   ─────────────────
BlockingAssign(y, expr)      →    c.val[SIG_Y] = <expr>; c.dirty[SIG_Y] = 1
NonblockingAssign(q, expr)   →    c.nba_val[SIG_Q] = <expr>; c.nba_pending = 1
IfStatement(cond, t, f)      →    if <cond>: ... else: ...
CaseStatement(sel, items)    →    if sel == v0: ... elif sel == v1: ...
ForLoop(i, 0, N, body)       →    for i in range(N): ...
```

### LHS Targets

- **Identifier** → direct array write + dirty flag
- **BitSelect** → read-modify-write with bit mask
- **RangeSelect** → read-modify-write with range mask
- **Concatenation** → decompose by part widths, recursive writes
- **Memory element** → flat array write + synthetic dirty marker

---

## Timing Control Fallback

Initial blocks with `#delay` and `@(event)` cannot be compiled to static
C code (they require process suspension). These are handled identically to
the bytecode VM's approach:

1. The compiled scheduler detects `has_timing` on initial/always blocks
2. Those processes route to the reference executor's coroutine mechanism
3. Signal state is synced between compiled C arrays and the reference
   `EvalContext` before/after coroutine execution
4. Only signals the coroutine reads/writes are synced (same optimization
   as the VM's `_coro_sync_names`)

The compiled delta loop handles the "fast path" (continuous assigns +
combinational + sequential processes) — where 99% of simulation time is
spent.

---

## Batch Mode: `batch_run()`

The generated `batch_run()` method runs N clock cycles entirely in C, giving
most of the throughput benefit of full compiled simulation while keeping the
testbench in Python:

```python
sim = Simulator(module, engine="compiled")
sim.drive("rst", 1)
sim.batch_run(cycles=5)   # 5 clock cycles in C
sim.drive("rst", 0)
sim.batch_run(cycles=100) # 100 cycles in C
assert sim.read("count") == 100  # back in Python
```

`batch_run` also accepts scheduled events that are applied inside the C loop:

```python
sim = Simulator(top, engine="compiled", design=design)
sim.run(max_time=0)  # execute $readmemh, settle

# Single call — clock, reset, and sim all in C
sim.batch_run(
    cycles=50000,
    clock_name="CLK",
    clock_period=10,
    events=[
        (100, "RES", 0),   # release reset at cycle 100
    ],
)
```

Events are `(cycle, signal_name, value)` tuples applied before the posedge
of the given cycle. They must be sorted by cycle number. This eliminates
the need for multiple `batch_run`/`drive` round-trips.

### Testbench structure for maximum batch_run performance

The compiled engine's performance is determined by how much of the simulation
runs in C vs. Python. Any `initial` block with timing (`#delay`, `while(1)`,
`@(event)`) creates a Python coroutine that forces the event-loop path.

**Avoid** (forces step mode, ~170K cyc/s):
```verilog
initial while(1) #5 CLK = !CLK;  // Python coroutine per edge!
initial begin #1000 RES = 0; end  // Python coroutine for reset
```

**Recommended** (pure batch mode, ~10M cyc/s):
```verilog
module testbench;
    reg CLK = 0;
    reg RES = 1;
    // No initial blocks with timing.
    // Clock and reset driven by batch_run().
    my_dut dut(.clk(CLK), .rst(RES));
endmodule
```

See `examples/darkriscv/run_fast.py` for a complete working example that
achieves 512x speedup over the event-loop path on the DarkRISCV SoC.

---

## Bulk Memory I/O: `load_memory` / `dump_memory`

For testbenches that use DSL memories as stimulus ROMs or output capture
buffers (the typical `batch_run` pattern), two convenience methods let
Python pre-load and post-read memory contents without per-element
`drive("mem[i]", v)` calls.

### API

```python
sim.load_memory(name: str, data) -> None
```

Writes `data[0]..data[len(data)-1]` into the compiled memory named
`name` starting at address 0. `data` may be any sequence or numpy array
of integers; each element is truncated to the memory's element width.

```python
sim.dump_memory(name: str, count: int) -> list[int]
```

Reads addresses `0..count-1` from the compiled memory named `name` and
returns them as a Python `list[int]`.

```python
sim.memory_names -> list[str]
```

Returns the flat names of all DSL memories in the compiled design.
Returns `[]` for non-compiled engines.

All three raise `NotImplementedError` if called on a non-compiled engine,
and `ValueError` (with a list of available names) if the memory name is
not found.

### Typical pattern

```python
sim = Simulator(top, engine="compiled", design=design)

# Pre-load stimulus ROM
sim.load_memory("tb_src__rom", pixels)

# Run entirely in C — no Python per cycle
sim.batch_run(n_cycles, "clk")

# Read output buffer
n_words = int(sim.read("tb_sink__word_count"))
encoded = sim.dump_memory("tb_sink__buf", n_words)
```

### Implementation note

`load_memory` calls `mem_write` (or `mem_write_wide` for >64-bit elements)
once per element via the compiled `CompiledSim` Cython object. For most
realistic ROM sizes (< 10M elements) this loop is fast enough to be
negligible compared to `batch_run`. A true zero-overhead bulk-copy path
(passing a typed memoryview into Cython) is a future enhancement.

---

## Performance

### Expected Throughput

| Engine | Throughput | vs Reference | vs Icarus |
|--------|-----------|-------------|-----------|
| Reference (tree-walking) | 16,333 cyc/s | 1x | 19x slower |
| VM + Cython (bytecode) | 161,480 cyc/s | ~10x | 2x slower |
| **Compiled (step mode)** | ~500K-1M cyc/s (est.) | ~30-60x | ~2-3x faster |
| **Compiled (batch/TB)** | ~2-5M cyc/s (est.) | ~120-300x | ~6-16x faster |
| Verilator (C++) | 14.6M cyc/s | ~894x | 47x faster |

### Why Faster Than VM

- No opcode decode loop (~30% of VM time)
- No value stack push/pop (~20% of VM time)
- C compiler optimizes across entire expression trees
- Signal access is compile-time-constant array indexing

### Why Slower Than Verilator

- Verilator generates highly-optimized C++ with 2-state fast paths
- Verilator does statement-level scheduling (evaluate only what changed)
- Verilator supports multi-threaded simulation
- Verilator has 20+ years of optimization

---

## Codegen Scalability

### Streaming Codegen (`generate_to_file`)

For large designs the `generate()` method can require significant RAM because
it builds the entire `.pyx` string in memory before writing it to disk.
`CythonCodegen.generate_to_file(module, path)` is the streaming alternative:

- Writes each section to disk as it is generated.
- Streams the process-function section **one function at a time**, so peak
  memory is bounded by the largest single process function rather than the
  entire file.
- Returns a SHA-256 hex digest of the source bytes for use as a cache key.
- The compiled-scheduler `_elaborate_inner` path uses this method exclusively
  since the streaming path was adopted.

Callers that need the source as a string (e.g. tests, tooling) continue to use
`generate()` unchanged.

### Long Sensitivity Conditions

The delta loop emits one sensitivity check per cont/combo process.  For designs
with many-signal sensitivity sets the naive `trigger[0] or trigger[1] or …`
pattern creates very long single lines.  Lines above `_MAX_INLINE_SENS` (6)
signals are automatically split across multiple short continuation lines:

```cython
# 270-signal sensitivity set: 45 lines ≤ 113 chars each instead of one 3.2 KB line
if (trigger[0] or trigger[1] or trigger[2] or trigger[3] or trigger[4] or trigger[5]
        or trigger[6] or trigger[7] or trigger[8] or trigger[9] or trigger[10] or trigger[11]
        ...
        or trigger[264] or trigger[265] or trigger[266] or trigger[267] or trigger[268] or trigger[269]):
    cont_0(c)
```

### Expression Temporaries (O(k²) → O(k) fix)

For designs with deeply nested arithmetic or bitwise chains (`a + b + c + … + z`
or `a | b | c | … | z` with k terms), the expression emitters would previously
generate O(k²) inline strings.  Named C temporaries (`_et{n}_v`, `_et{n}_m`)
break each chain level into O(1) references.

**`+`/`-` chains** (`_emit_binary`):
- When `_emit_binary` sees `expr.op in {'+','-'}` and the left operand is itself
  a `+`/`-` chain, it hoists the left value+mask pair to named temps in
  `self._et_pending`.

**`|`/`&` chains** (`_emit_mask_expr`):
- For `|` and `&`, `_emit_mask_expr` must compute both `lm` (mask of left) and
  `lv` (value of left) to build the 4-state propagation formula.  Without
  hoisting, each level re-expands the left subtree, giving O(k²) mask strings.
- When in a temp context and `expr.left` is itself a `|`/`&` BinaryOp,
  `_emit_mask_expr` hoists both `lv` and `lm` of `expr.left` to `_et{n}_v` /
  `_et{n}_m`, records them in `_et_node_vals` / `_et_node_masks`, and uses
  short temp names in the formula.
- `_emit_expr` checks `_et_node_vals` first, returning the cached temp name
  immediately so the right side of the chain doesn't re-expand the left.

**TernaryOp chains** (`_emit_expr` / `_emit_mask_expr`):
- For a right-recursive k-deep ternary mux, `_emit_ternary_value_mask_exprs`
  calls both `_emit_expr(false_branch)` and `_emit_mask_expr(false_branch)`,
  and each recurses into the same sub-chain independently — giving 2^k calls.
- Fix: after computing a TernaryOp's value+mask, BOTH are immediately hoisted
  to `_et{n}_v`/`_et{n}_m` and cached in `_et_node_vals`/`_et_node_masks`.
  The other emitter finds its cache entry on first call and returns immediately.
  This converts O(2^k) recursion to O(k) — verified at k=24 in 0.001s.

**Python path TernaryOp** (`_emit_py_expr` / `_emit_py_mask_expr`):
- The `py=True` path in `_emit_ternary_value_mask_exprs` has the same 2^k structure.
- Fix: `_py_val_cache` / `_py_mask_cache` dicts (keyed by `id(expr)`, reset per
  wide-assign) memoize Python-path ternary results.  Whichever emitter runs first
  caches both val+mask so the second call returns O(1).

**Python path `|`/`&`** (`_emit_py_mask_expr`):
- `_emit_py_mask_expr` for `|`/`&` calls `_emit_py_mask_expr(left)` then
  `_emit_py_expr(left)` independently → O(k²) for a k-deep wide `|`/`&` chain.
- Fix: check `_py_val_cache` before calling `_emit_py_expr`; `_emit_py_expr` for
  BinaryOp now populates `_py_val_cache` for both operands via `setdefault`.

**Python path `+`/`-`** (`_emit_py_expr`):
- `_emit_py_expr` for `+`/`-` calls `_emit_py_expr(left)` then `_emit_py_mask_expr(left)`
  independently; if left is a TernaryOp chain this was 2^k × 2 = 2^(k+1).
- Fixed as side-effect: `setdefault` in BinaryOp + TernaryOp memoization handles it.

**`_emit_wide_py_bits_lines` guard** (`_wide_emitter.py`):
- Called before the Cython fallback for every continuous assign.
  `_rhs_max_accessed_signal_width(rhs)` can inflate `eval_width` above 64 for a
  narrow (32-bit) LHS when the mux data path accesses a wide signal, causing the
  wide Python emitters to run on a TernaryOp chain and OOM.
- B1 fix: return None immediately when `_signal_widths[dst_sid] <= _WORD_BITS`.
  Narrow LHS signals are always handled correctly by the Cython fallback.
- Cache reset: `_py_val_cache = {}; _py_mask_cache = {}` at entry of each wide
  assign so memoized strings from different assigns don't cross-contaminate via id reuse.

**Continuous assigns** (`_compile_continuous_assigns`):
- The fallthrough scalar path now opens a `_et_pending = []` context before
  calling `_emit_expr` and `_emit_mask_expr`, then prepends the drained `et_lines`
  to the process body.  This activates `+`/`-`, `|`/`&`, and TernaryOp hoisting
  for continuous assigns (previously only active for always-block assignments).

**Infrastructure**:
- `_et_node_masks: dict[int, str]` and `_et_node_vals: dict[int, str]` cache
  temp names by AST node identity.  Both are reset per always-block body
  (`_compile_always_body`) and per continuous-assign fallthrough.
- The `_et_node_masks` cache check was generalized from `+`/`-`-only to all
  BinaryOp so that `|`/`&` hoist targets are also short-circuited.
- `_hoist_inline_cdefs` moves `cdef long long _et{n}_v = …` lines to function
  level so they are never inside an `if`/`elif` block (unchanged).
- Result: max line length stays O(1) per level (measured at 199 chars for all k).
  Total generated code is O(k); number of named temps is O(k).

Tested in `TestExpressionTemporaries` (+/- chains), `TestOrChainTemporaries`
(|/& chains), and `TestTernaryChainTemporaries` (right-recursive mux, the
actual gfwx-fpga assign 255 pattern) in
`tests/test_sim/compiled/test_codegen_basic.py`.

**Scopes everywhere an expression is emitted** (2026-11-07):
- Temporaries only exist while `_et_pending` is a list (a "scope"). Whole-signal
  assignments, the continuous-assign fallthrough and `if` conditions opened
  one; every other target did not. The value and mask formulas of `&&`, `||`
  and comparisons repeat their operands' text, so without a scope a chain
  grew 4-5x per term: `hit[i] = a0 && ... && a9` in a loop generated 600 MB
  of Cython, and an `axis_pix_correction2` loop of this shape gave MSVC a
  334 MB C file it ran out of heap on.
- `_expression_temporaries(pad, setup)` (`_stmt_emitters.py`) opens a scope
  around expressions only, collecting the temporaries' lines into *setup* for
  the caller to place first. It is used for every `_emit_lhs_write`
  (bit/range/part-select/memory/concatenation targets and their index
  expressions), the narrow RHS sites of continuous assigns (a concatenation
  target's setup goes into each part's process), loop and `repeat`
  conditions, `case` selectors and items (item bodies stay outside), and
  `$display`/`$write` arguments. Inside an enclosing scope it adds to that one.
- A new scope starts a fresh node cache (an entry may name a temporary of
  another statement or process function). Nested scopes no longer reset
  `_et_count` to 0, so names are unique within a function and an inner scope
  cannot overwrite an outer temporary still in use.
- Mask-first emission: the mask path never hoisted `&&`/`||`/comparisons, so
  asking for a chain's mask before its value (a `case` selector) re-expanded
  every level. `_emit_mask_expr` now emits a comparison or logical operand's
  value first, which hoists and caches both.
- Tested in `tests/test_sim/compiled/test_logical_chain_codegen.py`: a size
  bound per context at 9 terms, and cross-engine values with x inputs.

### Linear expression codegen (2026-11-08)

The per-node hoists above covered the node types and contexts that had blown
up in a real design so far; a scan of 40 constructs in 39 contexts found 343
more super-linear pairs (`!x`, reductions, `m[x]`, `v[x]`, `v[x +: n]`,
`a >> x`, `>>>`, wide `'0` fills, and anything in a context without a scope).
Code size is now linear by construction:

- **Every node, once per scope.** `_emit_expr`/`_emit_mask_expr` are wrappers
  around `_emit_expr_node`/`_emit_mask_expr_node`. Inside a scope they cache
  each composite node's text by `(id, width, signed_override)` in
  `_et_node_vals`/`_et_node_masks` (tuple keys; the older per-node entries use
  `id()`), and text longer than `_HOIST_TEXT_CHARS` (160) becomes a
  `cdef long long _et{n}_v`/`_m` temporary. A parent then embeds only short
  text or names. Identifiers, literals and guard conditions (`_guard_conds`,
  which have their own snapshot) are not cached. Values are `long long` by
  the emitter's convention (unsigned operators cast explicitly), so a
  temporary never changes a parent's semantics.
- **Python-integer path.** `_emit_py_expr`/`_emit_py_mask_expr` do the same
  into `_pt{n}_v`/`_m` Python temporaries, which `_emit_wide_py_bits_lines`
  assigns at the start of its `with gil:` block (`_py_pending`).
- **Who opens a scope.** A line-producing emitter owns the scope for what it
  emits: `_emit_lhs_write` per assignment, `_emit_if`/loops/`case` for their
  conditions, `_compile_continuous_assign` per continuous assign (its
  temporaries go first in every process it appends, `_prepend_process_setup`),
  the outermost `_emit_wide_expr_to_scratch` call, and the emitters that may
  give up after emitting (`_fresh_expression_scope`: their temporaries go with
  their lines or nowhere). `_expression_temporaries` joins an open scope.
- **Analysis must not emit.** Code that only needs what an expression refers
  to uses `_resolve_memory_element_expr` (memory id and index expressions),
  not `_resolve_memory_element_access` (which also emits the flat index).
- **Enforcement.** `_emit_unscoped` handles emission with no scope. With
  `VERIFORGE_CODEGEN_STRICT=1`, which `tests/conftest.py` sets, a composite
  expression there raises, so a missing scope fails any test that reaches it.
  Otherwise, text past `_UNSCOPED_TEXT_LIMIT` (4 MB) stops codegen with an
  explanation instead of exhausting memory.
- Tested in `tests/test_sim/compiled/test_codegen_linearity.py`: every
  construct nested 3/5/7 deep in every context, comparing growth of code size
  and of emitter calls (the latter catches discarded emission). A subset
  runs by default and the full matrix with `--run-slow`.
- **No C literal above 64 bits.** C has no such constant (MSVC: error C2177;
  gcc truncates it silently). Cython builds a big literal in a Python-object
  expression from a string, which is fine; one cast to, assigned to or passed
  as a C integer (`<uint64_t>0x1FF...`) is emitted as a C token, and is always
  an emitter that handled a wider value as one word. Under
  `VERIFORGE_CODEGEN_STRICT=1`, `CythonCompiler._run_build` scans the
  Cython-generated `.c` files between the Cython and C-compiler steps and
  raises with the line (`oversized_literals`).
- **Concatenation targets.** A part wider than 64 bits (continuous or
  procedural) goes through `_emit_concat_lhs_scratch_rhs`, which evaluates the
  RHS into wide scratch and splits each part into <=64-bit pieces
  (`_split_concat_lhs_part`: ranges, `+:`/`-:` selects with a constant or
  run-time base, whole signals, memory words and struct fields). A run-time
  part-select base comes from `_emit_index_expr` (x/z is `_X_INDEX`) and is
  clipped to the signal (`_concat_range_op_lines`). Where parts overlap
  (`{d[k+:16], d[23:0]}` with a small k), the left one wins on every engine,
  as in Icarus (`tests/test_sim/test_concat_target_wide_parts.py`).

### Deferred Always-Block Compilation

The remaining scalability bottleneck after the streaming text fix was that
`_compile_always_blocks` called `_emit_stmt(block.body, indent=1)` for ALL
always blocks before opening the output file, accumulating the compiled IR
(lists of code lines) for every block simultaneously in Python heap.  For large
designs this grows to tens of GB despite the streaming write path.

The fix: `_compile_always_blocks` now stores each block's raw AST body
(`block.body`, a tiny pointer) rather than the compiled `list[str]`.  The
actual `_emit_stmt` call is deferred to `_gen_process_functions_to` via the
new `_compile_always_body(block_body)` helper, which compiles one block at a
time, emits it to disk immediately, and lets the IR be garbage-collected before
moving to the next block.

Result: peak Python heap during `generate_to_file` stays at ~1 MB regardless
of design size (measured at n=20, 40, 80 registers; previously grew linearly
with design complexity to 27.5 GB before OOM on a 270-signal design).

### Wide Scratch Arrays

The recursive wide emitter (`_emit_wide_expr_to_scratch`) evaluates into
`_sc{n}_v`/`_sc{n}_m` stack arrays. Each statement uses
`max(own width, module max)` words, where the module max is the widest
signal, memory element, or value measured by `_scan_wide_intermediates`.
An operand narrower than that is zero-extended word by word, so the module
max multiplies the size of every wide statement.

- The arguments of `$readmemh`/`$readmemb`/`$writememh`/`$writememb` are
  not measured (`_task_value_arguments`): the reference executor runs those
  tasks. A bare memory name there used to count as one `depth * width`-bit
  value. In the full `axis_pix_correction2` IP, 256 4096x8 LUT RAMs set the
  module max to 512 words, and per-word zeroing was 63% of a 2.9M-line
  `.pyx`.
- `_compact_scratch_zero_stores` turns runs of `_sc{n}_v[k] = 0` stores
  at one indent into one `memset` per contiguous range. Generated code for
  that IP dropped from 2.89M lines (112 MB) to 1.06M lines (76 MB).

---

## Memory Arrays

Memory arrays (`reg [7:0] mem [0:255]`) are handled with the same layout
as the VM engine:

```cython
DEF MEM_0_WIDTH = 8
DEF MEM_0_DEPTH = 256

# Flat arrays in SimCtx
long long mem_val[MEM_0_DEPTH]
long long mem_mask[MEM_0_DEPTH]
```

Each memory has a synthetic 1-bit dirty marker signal. Memory writes set
the marker dirty so that processes reading from that memory re-fire during
the delta loop.

---

## $display and System Tasks

The same approach as the bytecode VM: display output is buffered in a flat
C array during the `nogil` delta loop. After the delta loop returns, the
scheduler drains the buffer and formats each entry as a Python string using
the stored format string index and argument values.

```cython
# In the generated .pyx
DEF DISP_BUF_CAP = 4096

cdef struct SimCtx:
    # ... signals ...
    long long disp_buf[DISP_BUF_CAP]
    int disp_pos
```

---

## Build and scheduling controls

The compiler retains only referenced helper implementations and their dependency
closure by default. Selection includes address-taken callbacks and keeps
unrecognized definitions conservatively. Streaming generation finalizes just the
helper region without loading the complete generated design into memory. Split
workers retain their own required helpers.

Sequential scheduling uses clock/event-to-process subscriber tables and ordered
bitmaps. It inspects the smaller of changed signals and distinct edge signals,
retaining four-state edge detection, process order, and pre-edge snapshots.

Signal snapshots retain edge-detection scalar slots and the frozen scalar/wide
reads found in emitted sequential and combinational bodies. This includes source
operands passed through whole-signal and slice helpers. Analysis runs before
optional sharing and split routing. Unknown or dynamic snapshot uses retain full
copies. Sparse copies coalesce adjacent slots/words; sets at least half full use
full memcpy. Fragmented sets use compact tables rather than expanded code, with
a full-copy fallback when per-run overhead outweighs the skipped slots (a
twelve-slot overhead budget per table run).
The same helper serves explicit snapshots, data refresh, pre-event settling, and
both batch edges. Data refresh still preserves scalar edge history. Memory
snapshot journals and convergence snapshots retain their existing behavior.
This selects static dependencies; it does not journal signal writes or skip
required reads solely because their clocks are idle.

| Setting | Default | Purpose |
| --- | --- | --- |
| `VERIFORGE_COMPILE_HELPERS` | `needed` | `all` retains the full helper library for differential/debug builds |
| `VERIFORGE_COMPILE_SNAPSHOTS` | `needed` | `all` copies every scalar slot and wide signal word at each snapshot |
| `VERIFORGE_COMPILE_SPLIT` | `0` | `1` enables experimental multi-file generation for sufficiently large designs |
| `VERIFORGE_COMPILE_JOBS` | `4` | Maximum concurrent C object jobs, also bounded by sources, CPUs, and memory |
| `VERIFORGE_COMPILE_TIMEOUT` | `3600` | Whole-build timeout in seconds; `0` disables the deadline |
| `VERIFORGE_COMPILE_WORKER_MEMORY_MB` | `1024` | Estimated memory required per C object job |
| `VERIFORGE_COMPILE_MEMORY_MB` | Half available RAM | Optional total memory budget for one build; limited by available RAM |
| `VERIFORGE_COMPILE_SHARE_PROCESSES` | `0` | `1` shares compatible scalar process implementations |
| `VERIFORGE_COMPILE_FAMILY_MIN` | `64` | at least this many processes differing only in integer constants (a generate loop's iterations) share one generated body; `0` disables. Not with `COMPILE_SPLIT` or `COMPILE_SHARE_PROCESSES` |

The build deadline covers both build subprocesses: Cython translation,
then C compilation and linking. It uses elapsed monotonic wall
time and keeps reporting progress while waiting. The former fixed
600-second limit could stop a healthy cold full-IP build taking about
35 minutes. For a longer build, set the timeout in the calling shell or
project launch script; `uv sync` does not overwrite environment settings:

```powershell
$env:VERIFORGE_COMPILE_TIMEOUT = "7200"
uv run python your_simulation.py
```

On a timeout, the build process is killed; on Windows its compiler child
processes are terminated with it. Timeout changes do not change binary
cache keys, so increasing the allowance does not discard a successful
cached build. This setting changes how long a build may run, not its
compilation speed.

Parallel object scheduling currently supports the Unix compiler loop, including
GCC/Clang. Custom compile loops such as MSVC retain serial compilation.

On MSVC the build (`configure_msvc` in `_build.py`) adjusts setuptools'
defaults. It asks vcvarsall for the 64-bit-hosted toolset (`amd64`) on a
64-bit host: setuptools always picks the 32-bit-hosted cross compiler
(`x86_amd64`), whose `cl.exe` ran out of heap (C1060) on the full
`axis_pix_correction2` IP. If vcvarsall cannot set up `amd64` (a Build Tools
install without the x64-hosted tools), it falls back to setuptools' choice.
It adds `/bigobj`, since a large generated file exceeds the default object
format's section limit (C1128). And it removes the whole-program optimization
flags: `/GL` when compiling and `/LTCG` when linking. With `/GL`, `cl` only parses and
all optimization and code generation waits for the link, which holds the
intermediate code of the whole extension in memory. A generated extension
is one translation unit (or a few, with `VERIFORGE_COMPILE_SPLIT=1`), and
calls into the Python DLL cannot be inlined anyway, so link-time code
generation has almost nothing to optimize across. Cython
translation remains serial; the independent C object compilations overlap before
linking one extension. Missing memory information conservatively selects one job
unless an explicit memory budget is provided. Container memory limits are used
where available.

Process sharing is opt-in. Eligible bodies use per-process address descriptors;
resolved parameter values, widths, and signedness remain specialization inputs.
Each instance retains independent state and its position in event ordering.
Memories, wide bodies, user functions/tasks, output/system-task bodies, and other
unsupported patterns use the existing generator. Split worker initializers are
called explicitly from the main extension. Worker files are linked into the
main extension rather than imported, so their own Cython module
initialization never runs by itself; the main module creates and executes
each worker's module from its `PyInit_workerN` definition once at import
(`_gen_worker_module_init`). Before that, worker module state, including
the cached Python integer constants used by the Python-integer fallback for
wide expressions (such as a wide `?:` with a `'0` fill), stayed NULL, and
`axis_pix_correction2` segfaulted on load with `VERIFORGE_COMPILE_SPLIT=1`. Each translation unit's sharing cache holds at most 1,024
groups of at most 8 KiB per body.

Use `uv run python benchmarks/compiled_scaling.py --case instances --lanes 64`
to compare the sharing tradeoff on repeated instances. Other cases are `helpers`,
`idle`, `split`, and `snapshots`; the benchmark uses fresh caches and verifies final counter
values. See the [implementation plan](../plans/compiled_scaling_2026-10.md) for
validation and recorded measurements.

## Limitations

- **Raw codegen still expects elaborated input** — direct compiled codegen rejects
  unflattened module instantiation / hierarchy and unelaborated generate blocks
- **Flattened multi-dimensional unpacked memories only** — compiled now supports
  full element accesses like `mem[i][j]` by flattening unpacked dimensions into
  one storage depth, but subarray-value semantics remain limited
- **Wide-signal support remains partial** — external `>64`-bit signal round-trips now
  work, but internal compiled expression / assignment / NBA codegen still has
  remaining single-word assumptions
- **C compiler required** — runtime compilation needs gcc/MSVC installed
- **First-time compile latency** — ~5-10s per design (cached after)

---

## Engine Selection Guide

| Need | Engine |
|------|--------|
| Debug Verilog logic with Python breakpoints | `reference` |
| Good performance, no compile delay | `vm` |
| Maximum per-cycle performance, step-by-step TB | `compiled` (step mode) |
| Maximum throughput, minimal Python callbacks | `compiled` + `batch_run()` |
| Full Verilog 2005 language coverage | `reference` |
| VCD waveform recording | any (compiled syncs per time step) |
