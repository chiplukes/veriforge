# Known Issues

> This file holds only currently **open** defects and a couple of
> non-defect reference notes worth keeping discoverable. The full
> historical record — every resolved bug, its root cause, the Icarus
> repro that confirmed it, and the fix methodology — has moved to
> [`known_issues_archive.md`](known_issues_archive.md) (August 2026
> cleanup, per `architecture_review_2026-07.md` item 9's "known_issues.md
> holds only defects" plan). If you're investigating something that
> smells like it might have been hit before, search the archive first —
> it's a much bigger and much more detailed document than this one.

## Open defects

### Process control: what the lowerings don't cover

**Status**: Narrow remaining limits (2026-11-22). `fork`/`join`, `disable`,
procedural `assign`/`deassign`/`force`/`release` and intra-assignment timing
(`b = #5 a`, `q <= #1 d`) are lowered in `sim/sv_functions.py` before
simulation, so all four engines run them the same way (Icarus-checked,
`test_process_control.py`, `test_intra_assignment_timing.py`). Not covered:

- `wait fork` is not supported. (`disable` of a block another process is
  inside and `disable fork` run on every engine since 2026-12-13: the
  reference executor tracks the blocks each coroutine is inside, and vm and
  compiled run the processes involved on it; `test_disable_processes.py`.)
- `disable fork` follows IEEE 1800 9.6.3 where Icarus differs: it stops
  every descendant (Icarus leaves grandchildren running), and in a task
  inlined into its caller (one that waits) it stops the caller's other
  branches too (Icarus runs the task as a thread of its own).
- A `disable` of a block or task named in several instances, or a task
  running in two processes at once, stops every process inside a block of
  that name in the flattened module.
- A fork started again while its branches still run (`join_none` in a loop
  at one time) runs each branch once. Forks inside tasks and functions run
  their branches in order.
- `q <= #d v` keeps up to 32 updates in flight per statement; with an event
  (`q <= @(posedge c) v`) the queued updates wait for successive events.
- `force`/`assign` of a variable-index select or a concatenation still
  assign once. A `force` of a net nothing drives follows its expression
  since 2026-12-23 (pr245, pr1735836).
- A process waiting at an `@(...)`/`wait` inside its body resumes before the
  NBA region of the change that fires it on every engine (since 2026-12-15,
  `test_event_wait_timing.py`; it used to resume after the step's delta loop
  and NBAs, reading `q <= ...` results of the same edge, ivtest udp_lfsr,
  pr2994193). Reference runs it with the processes the change triggers
  (`Scheduler._run_deltas`); vm and compiled, when a coroutine waits, run
  the step in regions: the continuous assigns (compiled
  `settle_dirty_conts`, ivtest automatic_events), the native clocked
  processes the changes trigger
  (`run_delta_loop(seq_only=True)`, `set_seq_only`), then the coroutines
  whose event fired (`_coro_take_fired`), with held passes settling the
  native logic in between (`hold_nba`, `set_nba_hold`), then the NBA region
  (`nba_only`, `set_nba_only`, and the coroutines' own NBAs, which used to
  be applied before the native processes their step's events woke: ivtest
  udp_sched), whose changes start the next region -- a coroutine an NBA
  wakes resumes in the step too (udp_lfsr's `#5 cp <= ~cp;`).
  So among the processes an edge wakes, the edge-triggered `always` blocks
  run before the waiting processes, and the waiting ones before the logic
  the first feed (a sequential UDP's output) settles (Icarus wakes them in
  its own order: a testbench's `@(posedge clk) d = 1;` racing a flop that
  reads `d` can differ). On vm and compiled a coroutine woken by a change a
  held pass makes resumes after that pass settles (reference: in the next
  delta), and a change that returns within the step's last plain pass
  (no coroutine waiting at its start) is still missed.
- **vm and compiled apply a native process's NBAs while a blocking chain of
  the same step still runs**: their delta loops apply the NBAs each delta
  (compiled: after the clocked processes, before the combinational ones),
  not once the active region is empty (IEEE 1364-2005 11.4), so an `always
  @(dclk)` woken by `dclk <= 1` can read a UDP/`always @*` chain that
  hasn't finished (reference waits since 2026-12-16, `Scheduler._run_deltas`;
  a coroutine waiting at `@(dclk)` waits on every engine).

### SystemVerilog `string` variables, associative arrays and `type()`

**Status**: Partly fixed (2026-11-23).

- A `string` is a 2-state vector of `STRING_BYTES` (1024) characters,
  right-aligned without NUL bytes (`sim/strings.py`, every engine). A longer
  string keeps its last 1024 characters, silently. The methods, string
  concatenation and replication, text comparison (`<`...), `s[i]`,
  `$sformatf`/`$sformat`/`$swrite` are internal functions only the reference
  executor implements, so a vm process or compiled always block using one
  runs there (slower). `realtoa` raises NotImplementedError (`atoreal`
  is supported since 2026-12-18, as C's `strtod`);
  `byte`-typed `getc` reads unsigned. A `string`-typed continuous
  assignment through a string function raises on compiled.
- String literals used as values don't decode escapes (`s = "a\0b"` holds 4
  characters, a backslash among them; Icarus: `ab`). Only format strings are
  decoded, at format time. This applies to every packed register too.
- Associative arrays (`int a [string];`, `string w [int];`, a typedef key)
  now fail at elaboration on every engine (`strings.reject_associative_arrays`);
  they used to elaborate as a fixed array over an invented range. `[*]` keys
  don't parse.
- A task or function port's unpacked dimensions are dropped by the parser
  (`task t(input int b [4])` declares a scalar `b`).
- The `type()` operator and type parameters (`parameter type T`): a call to
  `type(...)` fails at elaboration on every engine
  (`elaborate._validate_hierarchical_calls`); it used to read x on reference.

### Enum methods

**Status**: Fixed with limits (2026-11-25). `first`/`last`/`num`/`next`/`prev`/`name`
on an enum-typed variable or port are lowered to plain expressions
(`sim/enum_methods.py`, every engine). Limits:

- Only a variable whose declared type is an enum typedef: a struct field or
  array element of an enum type, a method chain (`v.first.name`), or an
  anonymous `enum {...} v;` (doesn't parse) still raises.
- `next(k)`/`prev(k)` need a constant *k* (NotImplementedError otherwise).
- `name()` returns a string, so a process using it runs on the reference
  executor (as every string function).
- A port of a 2-state enum type is not made 2-state (a variable is).
- An unbased unsized fill literal (`'1`) is sized to 1 bit, or to the other
  operand's width, only in a comparison, a concatenation or replication, a
  select index, a display argument and an untyped parameter
  (`size_fill_literals`, 2026-12-19; ivtest sv-constants); elsewhere it
  reads as a sign-extended 32-bit -1, which fills a wider context but
  counts 32 bits in a self-determined one (`$bits('1)`, a reduction).
- A 2-state function or task input port clears x and z bits at the top of
  the body (`lower_two_state`, 2026-12-19; they were kept): a `bit [3:0]`
  return reads its x as 0. A typedef'd 2-state type (`typedef bit [3:0]
  nib;`) is 4-state everywhere: a `nib` variable, parameter, port or
  return keeps x and z (Icarus: 0).

### Struct members: what remains; package anonymous types, hierarchical force

**Status**: Open (2026-11-25).

- A range or part select of the outer dimensions of a struct member with
  several packed ranges (`v.p[1:0]` of `logic [3:0][7:0] p`) is rejected;
  an index (`v.p[i]`, `v.p[i][j]`) works (`sim/struct_members.py`).
- A task output port starts each call at x (0 for a 2-state type), as an
  `automatic` task's does: a static task that leaves it unwritten doesn't
  keep the previous call's value.
- An explicitly `signed` parameter without a range (`parameter signed P =
  1`) overridden with an unsigned value reads unsigned.
- An anonymous `enum`/`struct`/`union` type is supported for a module
  variable, a block or subprogram local, and a struct/union member, but not
  for a package variable or a member with unpacked dimensions (`int a,
  b[4];` in an unpacked struct); `.*` only in a module instance
  (`TypedefDecl.anonymous`/`inline`, `expand_wildcard_connections`).
- `force` of a hierarchical variable (`force u_flop.q = 0;`, the flop's
  clocked `q <= d` in the child) doesn't stop the clocked write on any
  engine, and compiled differs from reference with random inputs (sv-tests
  10.6.2, which parses since `.*` does).

### Functions and tasks: remaining limits

**Status**: Open (2026-11-25). `return`/`break`/`continue` (`sim/jumps.py`),
tasks that wait (`sim/timed_tasks.py`), void functions as statements, and
functions in generate blocks or imported from packages work on every engine
(`test_jumps_and_subprograms.py`). What remains:

- A process (or continuous assign) calling a recursive function
  (`fact(n - 1)`) runs on the reference executor on vm and vm-fast, which
  inline functions (`NeedsReference`; it raised `RecursionError` before
  2026-12-13; ivtest recursive_func); compiled saves each activation's
  arguments and locals around a re-entrant call. Every engine stops at
  `semantics.MAX_CALL_DEPTH` (256) nested activations of one function: the
  call past it returns x, where Icarus recurses until the stack runs out.
- A recursion through call statements (`func1();` calling `func2();`
  calling `func1();`, or a task calling itself) runs its processes on the
  reference executor on vm and compiled (`reference_subprograms`; ivtest
  br_gh418), which inline such calls.
- The integer constant evaluator (`elaborate._eval_const_expr`: ranges,
  genvars, and parameters that call no function) has no x and no widths.
  A parameter calling a user function runs it on the 4-state reference
  evaluator instead (`_function_parameter`, since 2026-12-19: x and z
  arguments and locals, widths and signedness, `bit` ports and returns,
  array and static locals; ivtest br_gh531, constfunc8/12/15, size_cast5,
  implicit_cast9). A declaration's range bound is evaluated at its own
  width only when it has sized-literal arithmetic (`_range_bound`: ivtest
  pr3149494); other constant contexts still compute without overflow.
- A function's unpacked array local is a module memory (since 2026-12-19;
  every engine read 0 or x before): an automatic function's activations
  share it, and it keeps its words between calls.
- Icarus evaluates a compound assignment with a real operand into an
  integral variable in integer arithmetic (`x /= 2.0` of `x = 5` is 2,
  `x *= 0.5` keeps 5); every engine follows IEEE 1800 11.4.1 (`x = x /
  2.0`, 3), so ivtest cfunc_assign_op_mixed fails.
- A package-qualified call, `pk::f(x)`, doesn't parse (`import pk::*;`
  then `f(x)` works).
- A task that waits is inlined into each caller with module storage
  (`__task_<t>__<name>`): two processes inside one static such task at the
  same time share its ports and locals. An `automatic` one gets storage
  per call site (`__task_<t>__<name>__call<k>`, since 2026-12-16: ivtest
  automatic_task*, automatic_events*, br_gh165, real_events,
  string_events, pr2169870), but a call site run again while its earlier
  run still waits (a `fork ... join_none` in a loop) shares it. One that
  calls itself is rejected.
- An automatic subprogram's locals reset to their default on every call
  (`lower_automatic_local_defaults`, since 2026-12-16), except an unpacked
  array's words and a block-local variable inside it.
- `return`/`break`/`continue` inside a `fork` is rejected.

### System tasks and functions: what is still missing

**Status**: Open (2026-11-23). A process calling a system task or function
that vm/vm-fast have no opcode for runs on the reference executor
(`vm.compiler.NeedsReference`; compiled: `_has_reference_tasks`), so the
engines agree, but these are still wrong on reference itself:

- A system task or function not in `system_calls.SUPPORTED` raises
  `NotImplementedError` when the Simulator is built (since 2026-11-26; it
  read x or did nothing before): `$cast`,
  `$typename`, `$bitstoshortreal`/`$shortrealtobits`, `$fmonitor`,
  `$dumpports` (sv-tests 6.24, 20.5, 20.6, 21.7), and Icarus' own
  `$countdrivers` (countdrivers1-5), the
  stochastic queue tasks `$q_initialize`/`$q_add`/... (queue, queue_stat).
  (`$readmempath` is supported since 2026-12-21, pr2509349a; pr2509349b's
  gold indents a warning's second line under Icarus's `./ivltests/` path.
  `$simtime` and `$swriteb`/`o`/`h` are supported since 2026-12-16;
  `$fread`, Icarus' `$abs`/`$min`/`$max`/`$abstime`/`$sizeof`/`$is_signed`/
  `$ivlh_to_unsigned`/`$deposit` and Verilog-AMS `abs`/`sqrt`/... since
  2026-12-18, `test_icarus_system_functions.py`.) `$deposit` to a net (its
  value lasting until a driver changes) works since 2026-12-20 (deposit_wire;
  Icarus cuts a deposited value to 32 bits, which isn't followed).
  `$ferror` always reports no error (0) and leaves its message argument
  alone (pr2800985a checks the errors).
- File I/O (sim/file_io.py) runs only on the reference executor: a vm
  process calling a file task or function, or a compiled always block, runs
  there (slower, as any reference coroutine). `$ungetc` steps back over the
  last byte read rather than pushing back the character it's given. A `%h`
  scan of `z` digits reads x (z is x in this 4-state model).
- Plusargs are set with `Simulator.plusargs` (`record_testbench_trace(...,
  plusargs=)`; the corpus check passes ivtest's `+` arguments). A
  `$value$plusargs` value is read whole, as Icarus does (fixed 2026-12-18,
  `tests/test_sim/test_elaboration_ivtest_findings.py`), but Icarus's
  warnings for bad or trailing text aren't printed. `$finish_and_return`'s
  exit code isn't modeled (it is `$finish`).
- When a `$monitor` and a `$strobe` print in the same step, the monitor
  goes first. Icarus orders them by when the monitored value first changed
  relative to the `$strobe` call; IEEE leaves the order open.
- An argument evaluated after a side-effecting call in the same `$display`
  (`$display(seed, $dist_t(seed, 4))`) reads the old value; Icarus evaluates
  the call first. IEEE leaves the order open.
- The VM's own `$monitor` machinery (`SYS_MONITOR`, `monitor_programs`,
  `_fire_monitors`) and file opcodes (`SYS_FOPEN`, `SYS_FCLOSE`,
  `SYS_FDISPLAY`, `SYS_FWRITE`, `SYS_FEOF`, `fopen_tasks`, `file_handles`)
  are no longer reached and can be removed (vm-fast's DEF numbering follows
  the opcode enum, so removing an opcode renumbers the later ones).
- A NaN result is always the canonical `7ff8...` (`reals.CANONICAL_NAN`);
  Icarus keeps the hardware's sign (`$sqrt(-1.0)` is `fff8...`).
- Readmem/writemem errors (fixed 2026-12-21, `sim/readmem.py`,
  `tests/test_sim/test_readmem_diagnostics.py`): a file name held in a
  register is read (it was skipped); an invalid file character, a start or
  finish address outside the memory and an unusable file name print
  Icarus's `ERROR:`/`WARNING:` lines and stop (a Python ValueError, a
  partial load, or nothing before). Still missing: Icarus's warnings for a
  real address argument and for too many or too few words in the file.
  readmem-error/writemem-error still differ from their gold files only in
  the `./ivltests/` path Icarus prints. A missing file prints Icarus's
  `Unable to open ... for reading.` warning and loads nothing (it raised
  FileNotFoundError).

### A constant division by zero is 0, not x

**Status**: Open (2026-11-21). IEEE 1364 5.1.5 makes `a / 0` x, but every
engine's parameter evaluation gives 0: `serv_rf_ram`'s default
`depth = 32*(32+csr_regs)/width` with `width = 0` is 0. An x parameter
in a width or bound is itself an error, so this probably wants an elaboration
error naming the parameter rather than an x.

### Compiled engine: a wide (>64-bit) function argument outside a statement

**Status**: Narrow remaining limit (2026-10-15). Function ports and returns
wider than 64 bits (and so `N'(e)` casts to more than 64 bits, which every
engine lowers to an N-bit function) work on compiled since 2026-10-15: a
wide argument is stored into the port's own storage just before the call
(hoisted, `_bind_wide_func_arg`), a wide return read from the return
signal's (`_hoist_user_func_call`). A call in a context with no statement to
hoist into raises `NotImplementedError` ("no statement to evaluate the
argument in") instead -- none known; `test_function_wide_port_and_return`.

### `real` / `realtime`: supported, with a few limits

**Status**: Supported since 2026-10-16 (`sim/reals.py`,
`tests/test_sim/test_reals.py`, all four engines checked against Icarus and
Verilator). A real is lowered to its IEEE 754 bit pattern in a `[63:0]`
variable, and each operation to an internal `$__vf_real` call that every
engine implements natively. This covers real variables, memories, ports
(also across hierarchy), parameters, function returns, ports and locals,
task ports, `$realtime`, `$itor`, `$rtoi`, `$realtobits`, `$bitstoreal`,
`%e`/`%f`/`%g`, unformatted reals (`%#g`, as Icarus prints them), VCD (`$var
real`), and `Simulator.drive(name, 1.5)` / `read_real(name)`. Before this,
`real r = 3.25;` stored 325: the parser also dropped a real literal's `.`.

Limits (each raises rather than running wrong):
- an integral operand wider than 64 bits with a function call in it,
  converted to real (`NotImplementedError`: `_wide_itor` repeats the
  operand; one without converts, correctly rounded, since 2026-12-21, and a
  real into a target wider than 64 bits too, `_wide_rtoi`: pr2913404,
  `tests/test_sim/test_wide_real_conversions.py`); its x/z bits aren't read
  as 0 as a narrower operand's are;
- `casez`/`casex` on a real expression (`NotImplementedError`; `case` on one
  compares every item as a real since 2026-12-17);
- a real parameter whose value isn't constant (a constant function call, an
  integer, an x-bit parameter and real operators on other parameters are,
  since 2026-12-17: `_constant_bits` runs it on lowered copies of the
  module's functions);
- a task output port whose argument differs in real-ness.

An infinity or NaN converts to x in an integral context and `%d` prints it as
`inf`/`-inf`/`nan` (Icarus; both were 0 before 2026-12-17). `%h`/`%b`/`%o` of
one print x (Icarus prints C's conversion, `8000000000000000`, with a VPI
error). A real parameter rounds exactly into a wider integral one (`[71:0] P
= 1e20`); a run-time conversion keeps the low 64 bits.

Bit and part selects, bitwise and shift operators, reductions and
concatenations of a real are errors, as in the LRM (`TypeError`). `wire real
w;` doesn't parse. A real memory's elements start as x bits, not 0.0; any
real operation and `%f` read them as 0.0, though. The DSL converter still
writes `unsupported("real variable ...")`.

Icarus differences, not replicated:
- Icarus prints an unformatted `$realtime` argument as an integer (`3`);
  veriforge prints it as the real it is (`3.00000`).
- Icarus assigns a negative real that rounds to 0 (`-0.4`) to a vector
  wider than 64 bits as garbage (`84'hfffff0000000000000000`). Verilator and
  veriforge give 0. The fuzzer rounds reals only into outputs of at most 64
  bits.
- Icarus converts a partly-x signed value to real by its own rule (see "Icarus:
  real formats of signed expressions" below).
- Icarus evaluates an integer's compound assignment with a real operand
  (`x /= 2.0`, x = 5) in integer arithmetic: 2 (ivtest
  cfunc_assign_op_mixed, a constant function). IEEE 1800-2017 11.4.1 makes
  it `x = x / 2.0`, a real division rounded on assignment: 3 (2.5 rounds
  away from 0), as in veriforge.
- Icarus prints `%d` of a negative real that rounds to 0 (`-0.125`) as `-0`;
  the LRM converts it to the integer 0 first, as veriforge does.
- Icarus negates a real as `0.0 - x`: `-x` of +0.0 is +0.0 there (so the
  literal `-0.0` is +0.0 too, `$realtobits(-0.0)` 0). IEEE 754 negation gives
  -0.0, as in veriforge (`%e`: `-0.000000e+00`); a computed -0.0 (`0 * -0.75`)
  prints the same in both. Only a displayed real shows the difference (fuzz
  seed 101040).

### Multi-dimensional array sub-array access: only assignments supported

**Status**: Partly supported (2026-10-16). An assignment between sub-arrays
(`m[0] = m[1]` on `reg m [0:1][0:2]`, an SV array slice), or between one and
a whole one-dimensional array of the same shape, is expanded element by
element (`sim/ascending.py:_expand_sub_array_assigns`). This covers blocking,
nonblocking and continuous assignments, and elements pair left to right,
as in Verilator. Any other use of a sub-array (`m[0] == m[1]`, a port
connection, a function argument) still raises `NotImplementedError` from
`flatten_unpacked_arrays`. Icarus doesn't support array slices ("sorry: ...
not yet supported"). Elements (`m[i][j]`), `$readmem` into rebased memories,
hierarchical references and the Python API (`sim.read("m[4]")`, VCD labels)
all use declared addresses (fixed 2026-10-12).

### Instances and module items: remaining gaps

**Status**: Open (2026-10-22). Found while fixing instance checks
(`tests/test_sim/test_instance_checks.py`: positional ports were all
dropped, `.a` was unconnected, unknown/local parameter overrides and
`defparam` were silently ignored). Still open, none of them silent in
simulation unless noted:

- **Hierarchical names into another root** (`other_top.task;`) work since
  2026-12-21: the simulated top gets an instance of each root it (or such
  a root, transitively) names, whose processes then run too
  (`instantiate_referenced_roots`; mhead_task, pr2076425). A reference to a
  root from inside an instance's module isn't followed, nor any when the
  simulated module is itself instantiated (a root contains it). A root
  that uses something unsupported now stops the run (real_delay's roots
  call `$sdf_annotate`).
- **The formatter and emitter drop DPI imports** (silent):
  `transforms/_design_builder.py`'s `_UNMODELED_MODULE_ITEMS` skips them,
  so `veriforge format --write` deletes `import "DPI-C" function ...;` from
  the file. Needs a model node (or verbatim source text, as `SpecifyBlock`
  keeps) and emission. (Module-level `specparam`s were dropped too; since
  2026-12-21 they are `Parameter`s with `is_specparam`, emitted as such.)
- **A specify block emitted without its source text** (`parse_text`, or a
  tree built without `source_text`) is rebuilt from its tokens, losing
  punctuation (`specparam 1 0 sp5 sp2 + 1 ;`): `_emit_specify_block`'s
  documented fallback.
- **Interfaces: what `lower_interfaces` leaves out** (raises
  NotImplementedError): multi-dimensional arrays of interfaces, an array of
  an interface with header ports or its own logic, an array of interface
  instances inside a generate block, an array port whose interface has an
  array signal, and calling an interface's task or function through a port.
  The taxi interface sources simulate (2026-12-10, Verilator-checked:
  taxi_axis_register, taxi_axis_broadcast, taxi_axis_async_fifo; axil_ram
  elaborates) except taxi_axis_arb_mux, whose `taxi_arbiter` is not vendored.
- **`%m` in an elaboration task** (`$fatal(0, "... %m")` as a generate item)
  gives the module's name (and generate scope), not the instance path:
  elaboration of a module is shared by its instances.
- **Module instance arrays** (expanded since 2026-12-11) leave out `.*`
  connections, a connection with several packed dimensions that must be
  split (both raise). `defparam u[0].W` and `defparam u[0].blk.W` work
  since 2026-12-18.
- **Time units** (modeled since 2026-12-11, `sim/timescale.py`): the
  engines count ticks of the design's finest precision, and the Python API
  (`run(max_time=...)`, `Clock` periods, `batch_run` periods,
  `Simulator.time`, VCD and capture windows) stays in the top module's unit.
  A design with no `` `timescale `` runs as before, in raw delay units. A
  module without one among modules that have one gets 1s / 1s (Icarus'
  default) with a warning, so a testbench file with no `` `timescale ``
  compiled before its DUT runs in seconds, as in Icarus. A VCD's
  `$timescale` is the tick. `$timeformat` (constant arguments only; the
  format may change while running) and `$printtimescale` are lowered
  (`lower_time_formats`). Not modeled: `$scale`, and a time unit from a
  package or from `timeunit` in the compilation-unit scope for the tasks
  declared there (they take the unit of the module using them: ivtest
  br1003b/c/d). A corpus testbench stops after 100 000 of its top module's
  units, so ivtest test_tliteral (a 1 s wait at 1 ns) is cut short; it
  passes with a longer run.
- **`defparam` paths** must go down from the module holding them (or start
  with its own name); through an instance-array element (`u[0].W`) and into
  a named block's or task's parameter (`u.blk.W`) work since 2026-12-18.
  A module's defparam of its own parameter (`defparam c = 2'd2;`) is
  applied since 2026-12-19 (ivtest param-width; it was ignored, or
  rejected when the module had instances). Paths upward beyond the module, or from another module, raise a
  `ValueError`; Icarus supports them, and only warns about a path to a
  missing instance (we raise). A simple name the module has no parameter
  of (`defparam foo = 3;`, ivtest pr498) is an error by IEEE 1800-2017
  23.8, where Icarus warns; its message says so since 2026-12-22 (it read
  as an unsupported path).
- **A port name listed twice** (`module id(a, a); inout a;`: two ports of
  the one net, which joins the two connections) works since 2026-12-22
  (ivtest inout): the body declaration applies to both, and the emitter
  keeps the non-ANSI header for such a module. (The first `a` stayed a
  1-bit input and the second connection was "connects port 'a' twice".)
- **Verilog-95 port expressions** (`module m({a, b}, d[7:0], , .B(A[2:1]))`,
  since 2026-12-18: sim/port_expressions.py) leave out an `inout` one and one
  joining ports of different directions (both raise).

### Parsing: what is still refused (each with a readable error)

**Status**: Open (2026-12-18). The ivtest parse failures that remain are
constructs outside veriforge's scope or not supported yet; each is reported
by name (`syntax_errors.py`: `UNSUPPORTED_CONSTRUCTS`, `_misplaced`), not as
"unexpected token":

- **Variables in a package** (`package p; word_t w; endpackage`: ivtest
  sv_package4, sv_wildcard_import1-3/6) and **at compilation-unit scope**
  (sv_unit3b, sv_wildcard_import7). A package's parameters, types,
  functions and tasks work; a shared variable needs storage every importer
  sees.
- **Nested module declarations** (sv_timeunit_prec3b/4b).
- **Verilog-AMS** scale factors (`1.0a`) and parameter value ranges
  (`from [..] exclude [..]`), as other Verilog-AMS.
- **A bare `begin ... end` in a generate region** (br988, pr2257003/b): an
  error in Icarus too.
- **A macro never defined** is an error (Icarus warns and expands it to
  nothing); one used after its `` `undef `` expands to nothing with a warning
  (IEEE 1364-2005 19.3.2).
- **Specify path delays** parse but aren't modeled: the Simulator warns
  ("specify path delays are not modeled") for each module that has them.
- ivtest macro_with_args' gold file predates Icarus 14: an empty macro
  stringified (```` ``E ````) is `""`, and `%s` of it a space, in Icarus 14
  as here.

### Open families from ivtest's gold files

**Status**: Open (2026-11-26). Comparing every engine with ivtest's gold
output (`--corpus=ivtest`, `gold` in `tests/test_corpus/baselines/ivtest.json`)
found these; each needs its own fix:

- **Drive strengths** (fixed 2026-12-19, every engine; `sim/net_drivers.py`
  `_generate_strengths`, `tests/test_sim/test_drive_strengths.py`): an
  `assign (s0, s1)`, a net declaration's (`wire (weak0, weak1) w = e`), a
  gate's and a UDP instance's strength were ignored, so a pull-strength
  driver conflicted with a strong one (x) instead of losing to it; supply nets
  read x and a driver of one overrode it; two opposite pulls, a `tri0`/`tri1`
  pull against a driver, a weak gate behind an output port and a
  pull-strength keeper didn't resolve; a tri-state gate's x control drove x,
  not L/H; `%v` printed every driven bit as strong; and an unconnected input
  after `` `unconnected_drive pull0/pull1 `` floated (`Module.unconnected_drive`).
  Such a net resolves with Icarus's strength rule on its byte encoding
  (checked against Icarus on every pair of bufif1 drivers of every strength,
  data and control, on assignments and buf/not gates, and on random nets of
  up to four mixed drivers), its drivers in source order (the rule isn't
  associative), and `%v` prints its strengths: drive_strength,
  drive_strength1, drive_strength3, pr2725700a/b/c, pr509b, pr544,
  multi_bit_strength, pullupdown, pullupdown3, supply1, supply2, tri3,
  uncon_drive, swrite, sformatf (with `$sformat` taking a register's text as
  its format and ignoring extra arguments, as Icarus does). Not modeled:
  charge strengths (`trireg`), strengths of nets over 256 bits, and the
  strength of a net's bit read with a variable index by `%v` (printed as a
  strong driver). Icarus drops the strength of a driver of one bit of a
  vector net (`assign (pull0, pull1) w[0] = a` drives `St`); it is kept here.
  Icarus also drives `StX` from a `notif0`/`notif1` of strong0/strong1 drive
  with an x or z control (any other drive gives L/H, as IEEE 1364-2005 Table
  7-7 does for every one); here it is L/H (random comparisons: the only
  difference left).
- **Delays not modeled:** a net delay without a declaration assignment
  (`wire #4 w; assign w = a;` changes `w` at once; `wire #4 w = a;` and
  `assign #4 w = a;` are delayed, `lower_assign_delays`).
- **Gate primitives** (since 2026-12-15, `sim/gates.py`): `and`...`xnor`,
  `buf`/`not`, `bufif0/1`/`notif0/1`, `pullup`/`pulldown`, with delays and
  gate arrays, lower onto continuous assignments, with their drive
  strengths (since 2026-12-19, above). Not modeled: specify path delays
  (br_gh316a-c, br_gh356b, specify2/3, pr1587669) and switch-level
  primitives (`nmos`, `tran`, ...: a clear error; pr1787394b). A forced
  pulled net resolves since 2026-12-20 (pr1598445). A pull terminal may be wider
  than one bit (Icarus rejects it).
- **User-defined primitives** (since 2026-12-15, `sim/udps.py`):
  combinational and sequential tables lower onto an assignment or an
  `always` block; 22 of the 24 ivtest UDP files with a gold check pass (the
  others need `$deposit` and specify path delays). A sequential UDP's output
  follows its state through a continuous assignment, so a process woken by
  the same edge reads the old output, as in Icarus (the event-wait regions
  above), and a chain of them ripples before the NBA region (udp_sched; it
  was a nonblocking copy until 2026-12-16, one NBA region per stage).
  Inputs that change at once are taken
  one at a time in port order (Icarus: in its own event order). An
  instance's drive strength is its output's (since 2026-12-19; Icarus
  rejects one).
- contrib/pic runs since 2026-11-26 and diverges (pictest, piccpu): not yet
  investigated.
- **compiled: `itrig * $time` in a continuous assignment** fails the Cython
  build (ca_time).
- **t=0 process start order**: Icarus starts t=0 processes in source order,
  except an `always` whose event control lists only levels (`@(a)`,
  `@(a or b)`, an edge of a select too), which waits from the start. IEEE
  leaves the order open. Since 2026-12-23 an edge-triggered `always` after
  an initial block in that order misses the initial blocks' t=0 edges, as
  in Icarus (`start_order.guard_late_edge_blocks`; every engine caught
  them: pr3064375, pr1662508). Only where every block writing its edge
  variables starts before it, as an initial block or an `always` with no
  event control, and none writes one nonblocking; a net (a child's output
  `reg` is its parent's net), a write from a task or a later block, and a
  list mixing edges and levels still catch the edge. An `always` with no
  event control still starts after every initial block, wherever it is
  (br991a: Icarus runs one placed first before them; pr243 needs one placed
  after to start after). Processes woken by the same edge wake in the
  order they began waiting; Icarus wakes the last first (pr2001162: two
  tasks' `@(posedge CLK)`). Across the hierarchy we follow Icarus since 2026-12-20
  (`flatten_module`, `tests/test_sim/test_process_order.py`): an instance's
  processes, its own instances' first, start ahead of its parent's (they
  started after: pr985, pr812). A generate block's scope isn't one of those
  levels: its processes start with its parent's own, after every instance
  (Icarus starts each generate scope, its instances first, in its place). The VM printed a timed initial block's output from
  before its first delay after the blocks started after it (fixed then too).
  Processes one edge wakes run in that same process order on every engine
  (since 2026-12-21), a child's `@(posedge clk)` on its port's copy of clk
  included: vm-fast's kernel fired them in the order their signals changed,
  and compiled ran the continuous assigns after the edge check, so the
  parent's fired a delta first (pr587; `settle_edge_conts`). Icarus's own
  order there changes from edge to edge.
- **`%m`** prints our flattened scope names, not Icarus' (pr2091455,
  pr1898983, pr985).
- **Reals**: `$itor` of a wide value, `-0`, `inf`, `%G` (several gold diffs).
- **Range-expression widths**: a declaration's range bound with sized
  arithmetic is evaluated at its own width since 2026-12-19 (pr3149494);
  other integer-folded constants still compute without overflow.
- **compiled only**: `->` and hierarchical targets in some compiled-only
  contexts.
- **reference**: a variable an `always @*` reads, changed by another process
  and back within its run (`i` of a second loop: 70 -> 0 ... -> 70), wakes
  it on vm, vm-fast, compiled and Icarus, not on reference, which compares
  a signal's value before and after a region's processes
  (`Scheduler._run_active_region`).
- **reference and compiled**: tri2, inout4, pr1444055. (task3.14D/E,
  task_omemw2, tern3, time1, time3, concat3 and concat4 were fixed
  2026-12-12; `tests/test_sim/test_ivtest_engine_disagreements.py`.)
- **Ports declared backwards** (`module copy(input out, output in); assign
  out = in;`, br_gh127c/f): Icarus coerces both to `inout`; we don't, so
  `o1` reads x where Icarus reads the connected value (every engine). The
  corpus's own run of `copy` drives its input `out`, which the module also
  drives: reference and vm keep the drive, compiled the assign's x.
- **Files that fail on every engine alike** (triaged 2026-11-29: 193 files
  fail their gold check on every engine with the engines agreeing; 121
  print a failure). Fixed then: constant functions, ranged parameters,
  named-size casts, constant `>>>`, signed calls on the reference executor
  (reliability plan). Still open, by family:
  - net kinds and strengths: `wreal` (wreal) is open; `tri0`/`tri1`/
    `triand`/`trior` (tri0, tri1, triand, trior, con_tri) pass, and supply
    nets, drive strengths and `` `unconnected_drive `` are fixed 2026-12-19
    (supply1, supply2, tri3, drive_strength, uncon_drive: "Drive strengths"
    above);
  - fixed 2026-12-20, every engine (`sim/immediate_nets.py`,
    `lower_procedural_assign`'s `force_chain`, `tests/test_sim/test_force_nets.py`):
    a net read in the step its inputs change (a write, `force`, `release`,
    with no wait between) saw its old value until the process waited;
    Icarus updates most nets at once (force1, force2, real_wire_force_rel,
    pr1832097a). Such a read now computes the net's driver expression first,
    through the nets Icarus updates at once: copies, selects, arithmetic,
    comparisons, reductions, resolved and forced nets, `assign #0`; not a
    gate's output, a bitwise or logical binary operator, `~`, `?:`, a
    concatenation, a shift, `/` or `%` (Icarus's own rule also delays a bit
    select and a division, but not a replication; not followed). Only reads
    in the writing process's own statements count (not inside a function or
    a task it calls after the write). A forced net is now forced after
    resolution (its drivers and pulls drive `__vf_unforced_n`): forcing a
    pulled net with tri-state drivers lost the pull (pr1598445), forced
    selects of one net combine and `release` of the net ends them
    (pr1832097a), and `$deposit` to a net holds until its drivers' value
    changes (deposit_wire). A copy of a floating net drives nothing (`tri0
    foo = bar;` read x: pr1032). `force`/`assign` of a constant select works
    since 2026-11-29, and of a constant element of a net array with its own
    driver since 2026-12-12; a select with a variable index, and one of an
    undriven net, still run once (an undriven net forced whole follows its
    expression since 2026-12-23). A `release` of part of a whole-signal force
    (`force sb = e; release sb[1:0];`) ends nothing: the whole force stays
    (IEEE releases those bits);
  - fixed 2026-12-20, every engine (`scheduler.constant_driven_signals`,
    `tests/test_sim/test_constant_net_wakeup.py`): a net a continuous
    assignment of a constant drives (`wire w = 8'h5;`, `assign p = P;`), and
    its continuous fan-out, never woke an `always @*` or `always @(w)`
    reading it: the net was settled before the block waited, so the block
    left its target x (pr2986528). Icarus wakes them on the net's first
    value; now every engine's bootstrap (run() and settle()) wakes the
    combinational readers of those whose value isn't all x or z, not as
    edges. A variable's initializer still wakes nothing: Icarus wakes on one
    under -g2005, not -g2012;
  - fixed 2026-12-20, every engine (`tests/test_sim/test_constant_arithmetic.py`):
    `$clog2` of a signed negative constant (`-(2**31)`, `8'sh80`, a signed
    parameter) is at least 32, as Icarus folds it (it was the clog2 of the
    unsigned bits: clog2); a parameter using `===`/`!==` read x
    (signed_equality); `$countbits` with a control bit that isn't a
    constant was refused (sf_countbits);
  - fixed 2026-12-20, every engine (`sim/task_outputs.py`,
    `tests/test_sim/test_task_output_conversions.py`): a task output whose
    argument needs an assignment's conversion -- a real port and an
    integral argument or the reverse (raised `NotImplementedError`), a
    signed port narrower than its argument (zero-extended), a 4-state port
    into a 2-state argument (x/z kept) -- now writes a temporary of the
    port's type that an ordinary assignment copies (implicit_cast11);
  - fixed 2026-12-20, every engine (`clip_out_of_range_writes`,
    `tests/test_sim/test_unknown_select_bounds.py`): a range select with an
    x/z bound (`a[7:'dx]`) reads x in every bit and a write through it does
    nothing (it read `000x`; vm and compiled failed at setup). The corpus
    doesn't see it: pr2434688, pr2434688b and sel_rval_part_ob test it only
    with `__ICARUS__` defined (below);
  - corpus harness, 2026-12-20 (`tools/corpus_check.py`): an ivtest test
    runs to its end, as in Icarus (it stopped at time 100000: abstime,
    stime, test_tliteral, sint_test and uint_test pass now), and the
    messages left out of a gold file (`WARNING: file:line: ...`) are left
    out of an engine's output too (case_priority, case_unique). Not changed:
    `__ICARUS__` stays undefined -- it turns on Icarus extensions the LRM
    doesn't have (`wire bit` and `wire real` ports: implicit_cast13, and
    array_lval_select4a's forced `wire real` element);
  - fixed 2026-12-19, every engine (`sim/scanf.py`,
    `tests/test_sim/test_scanf_formats.py`): `$fscanf`/`$sscanf` `%u`/`%z`
    read raw binary words, as `$fwrite("%u")` writes them (they read decimal
    text), and one the input runs out in returns -1 (or the count so far),
    with Icarus's warning in the log, not the output; `%f`/`%e`/`%g` read
    Icarus's grammar (no `inf`/`nan`; an exponent without digits fails the
    conversion); `%t` reads a real in `$timeformat` units, rounded to its
    precision and scaled to the module's unit (it read `%d`); `%m` reads the
    scope name; an x format returns -1; a real target takes an integer
    conversion's value (x: 0.0) and a vector a real's, rounded (each took
    the other's bits): fscanf_u, fscanf_u_warn, fscanf_z, fscanf_z_warn,
    sscanf_u, sscanf_z, scanf2, scanf4. `$value$plusargs` is fixed
    (2026-12-18: pr2202706, pr2202706b, pr2202706c, plus_arg_string;
    cmdline_parm1 needs `-P` overrides);
  - the constant evaluator held plain integers (fixed 2026-12-19 for a
    parameter calling a function, see above: constfunc15, size_cast5);
  - a real converted to a vector is 0 for an infinity or NaN; Icarus gives
    x (cast_int);
  - fixed 2026-12-03: an unsized based literal over 32 bits (big_int),
    signed `/`/`%` in an unsigned context and over 64 bits (br919), local
    arrays in a constant function (constfunc15's first case), keyword casts
    (sv_cast_integer), delayed nonblocking assignments to reals and real
    array words (nb_delay);
  - fixed 2026-12-11 (time units, `sim/timescale.py`): timescale1,
    sv_timeunit_prec1/2, real_array_nb, array_lval_select6, test_tliteral;
    then `$timeformat`/`$printtimescale` and `$sformatf` of a real:
    pr1698658, pr3477107, pr530a/b/c, time6b, timeform2, pr1701855b,
    sv_timeunit_prec3a/3c/3d/4a and more;
  - specparams (specparam1, pr3309391, pr3306516: fixed 2026-12-21, local
    `Parameter`s with `is_specparam`, `tests/test_sim/test_specparams.py`;
    specparam2 assigns one to a localparam, an error per IEEE 1800-2017
    6.20.5 that Icarus accepts); path delays stay unmodeled (specify5,
    specify_01); nested modules (sv_timeunit_prec3b/4b);
    package/compilation-unit time units (br1003b/c/d);
  - retriaged 2026-12-14 (full40 baseline: 389 files fail their gold check
    on every engine; reference run and diffed against the gold file or
    Icarus). Families not listed above, by file count: gate primitives
    (73 files; supported since 2026-12-15, see above: 39 of the 125 files
    using any primitive pass, the rest need strengths (since 2026-12-19), specify or switches),
    switch-level primitives (51, out of scope),
    UDPs (18; supported since 2026-12-15, see above); reals in constant expressions (`real parameter ... with a
    non-constant value`, `case on a real expression`) plus `inf`/`-0`/`%G`/
    `$itor`/`$bits(real)` (36; fixed 2026-12-17: real constant functions and
    parameters, `case` on a real, a `time` parameter's 64 bits, NaN/inf
    conversions and `%d`, a real in a declaration range, and with them
    signed mixed-width `case` items on every engine and in constant
    functions, constant-function `case`/`casez`/`casex` and signed
    arguments: cfunc_assign_op_real, constfunc4/6/7/13, implicit_cast7's
    reals, localparam_type, parameter_type, mixed_width_case, pr810,
    pr1703120, cast_int, v2005_math; `test_reals.py`; and `-0`, `%E`/`%G`
    with the display formats below: br1029a, pr1699519; fixed 2026-12-18,
    `test_icarus_system_functions.py`: `$itor` of a real, `%` of reals,
    `$abs`/`$min`/`$max`/`$abstime` and the Verilog-AMS math functions,
    `atoreal` and a `parameter string`'s methods, a function's real
    argument in a call from a function lowered after it (br_mw20171108),
    a parameter concatenating sized parameters and a string parameter in an
    expression (concat2, fread); with `$sizeof`, `$is_signed`,
    `$ivlh_to_unsigned`, `$deposit`, `$fread`: itor_rtoi, pr1528093,
    real_mod_in_ca, va_math, non-polymorphic-abs, br_gh99c, vams_abs1,
    cast_int_ams, constfunc4_ams, constfunc6_ams, br_gh175, br_gh414,
    concat1, concat2, pr1494799, pr2428890c, br978, br_ml20150424, sysargs,
    fread). Still open: `$bits(real)` is 64 (IEEE; Icarus says 1:
    pr1771903, not copied), abstime (passes since the corpus runs an ivtest
    test to its end, 2026-12-20), pr2913404 (a 65-bit integer converted to real: fixed
    2026-12-21, above); clog2's `-(2**31)` is fixed 2026-12-20 (the next
    section); constfunc12's and implicit_cast7/9/10's x and z
    arguments, 2-state parameters and ports are fixed 2026-12-19,
    `test_constant_values.py`; implicit_cast13 needs `wire bit`/`wire real`
    ports, which don't parse, and `__ICARUS__`); x and z sharing one representation (20:
    z prints x, casez with x, `pr1701921`'s two drivers; fixed 2026-12-18,
    the next section); `$simtime` (14,
    fixed 2026-12-16 with Icarus' printing of a bare `$time`-family argument
    and `$swriteb`/`o`/`h`: `test_timescale.py`);
    display formatting details (14; fixed 2026-12-17, one shared formatter
    for reference and vm, `display_format.apply_format`, and compiled
    handing what its own lacks to the reference executor: `%+d`, `%-0Nb`,
    a zero-padded negative `%0Nd`, `%0Nc`, `%E`/`%G`, `%0s`/`%-Ns` keeping a
    real leading space, `%u`/`%z`, `%v` (as a strong driver; its strengths since 2026-12-19), `%Nm`, a
    missing argument or unknown specifier as `<%d>`, a `%` at the end, a
    string parameter as a format, `%m`/an empty argument in `$swrite`,
    `%15.1t`'s precision, signed enum constants (also `rn < 0` on every
    engine): pr2476430, test_width, param_string, pr1699519, pr923,
    pr3366217f, br1029a, br1029b, pr2971207, format, eofmt_percent;
    `test_display_format.py`. Fixed 2026-12-19 (`test_scanf_formats.py`):
    `%u`/`%z` of a string literal, or a concatenation of only string literals,
    write its bytes in source order, as Icarus does; a `$sformatf`/`$swrite`/
    `$sformat` result ends at an embedded NUL (a C string, as in Icarus); `%m`
    in a `$sformatf` of an instance in a design with reals gave the scope
    without the instance (`lower_reals` dropped the call's scope). swrite and
    sformatf pass since 2026-12-19 (`%v`'s strengths, and `$sformat`'s
    register format and extra arguments: "Drive strengths" above); the
    constant evaluator (10, above); automatic
    tasks run concurrently shared their locals and arguments (9, fixed
    2026-12-16: `tests/test_sim/test_automatic_subprograms.py`); specify/specparam/path delays (7); port
    expressions (pr377, fixed 2026-12-18); the time-0 start order (br991a, pr2001162: see "t=0 process start
    order"; pr3064375 and pr1662508 fixed 2026-12-23); and pr2986528, an `always @*` reading only
    constant-driven wires, which Icarus wakes at time 0 (fixed 2026-12-20,
    above). The pr2470181b difference left is x/z. Fixed
    2026-12-14 (`tests/test_sim/test_ivtest_wrong_values.py`): unnamed
    generate block names, block/task/function parameters, package names
    bound in the importing module, input port defaults, `always_comb` reads
    inside called functions, a nested `@*` and a timed `always @*`, a
    4-state function result starting at x, `localparam_query`,
    `array_packed` (a packed struct's `time` member), lh_memcat3,
    pr1988310, string12 and `$writememh`/`$writememb`. Icarus-only
    behavior (param-width, pr1742910: `__ICARUS_UNSIZED__` parameter widths;
    sqrt32: Icarus widens an unsized `1 << ss` past 32 bits, so `%d` pads
    it a column more than the LRM's 32-bit signed value) is not a defect.
    The corpus time cap (pr511, pr913, test_tliteral, stime ran past it) is
    gone since 2026-12-20, and its step cap since 2026-12-22 (sint_test,
    uint_test, sqrt32, sqrt32synth and mcl1 stopped at 100000 time steps,
    printing nothing past them): an ivtest test runs to its end, and only
    the harness's `--timeout` stops one that never ends. pr2815398a and
    pr2815398a_std, like pr2172606b, fail their own check without
    `__ICARUS__` (their generate loop then leaves `res[7]` unwritten); with
    it, every engine passes. Fixed 2026-12-22 on the way (br991a): on vm and
    vm-fast, what a reference-run `always` block printed before its first
    wait came out only when an iteration ended -- never, if its event didn't
    come again.

## Reference notes (not defects)

These are deliberate design decisions or investigated-and-closed
non-bugs, kept here because they're the kind of thing a future
investigation could easily mistake for a live defect and waste time
re-deriving.

### DSL name inference: plain-variable stores only, CPython only

`x = m.wire(width=8)` names the wire by reading the caller's bytecode
(`src/veriforge/dsl/_varname.py`, the technique Amaranth uses). By design
it infers a name only when the declaration's result is stored straight into
one plain variable (directly, or through a conditional expression's forward
jump) and raises a `ValueError` naming the line for anything else — tuple
unpacking (`a, b = m.wire(), m.wire()`), chained targets, attributes,
subscripts, walrus, a call used as an argument or returned, a chained
`.comment()`/`.attr()` (use `comment=`/`attrs=`), and any opcode a future
Python adds. Amaranth instead falls back to a default name, and on 3.13+
silently misnames `t` in `s = Signal(); t = Signal(); return s, t` (it
doesn't know the `STORE_FAST_LOAD_FAST` superinstruction); don't copy that
fallback. The per-version opcode details (3.11/3.12 `f_lasti` sitting on
the call's last inline CACHE slot; 3.13+ fused stores) are covered by
`tests/test_dsl/test_name_inference.py` on every CI Python, plain and under
`sys.settrace`/`sys.monitoring`; a new Python release should be checked
there first. On PyPy, `SUPPORTED` is False and every declaration needs an
explicit name, which is why `dsl/lib` and `dsl/ram.py` keep explicit names.

Loops: a call inside a loop body is refused even on the first pass
(`_varname._loops`). A loop is a backward jump reached by *normal* control
flow from the function entry; exception handlers (reached only through the
exception table, out of line on 3.11+) also jump backward, to the code after
a `with`/`try`/`await`/`yield from`, and treating those as loops flags
every declaration after the first `with m.always(...)` block on 3.12 (the
other versions happen not to emit such jumps). `Module()` records
its creation site so a loop that creates a fresh module each pass is allowed.

### Self-referential combinational reads (resolved 2026-10-14)

`always @(*) begin o5 = o6; ... o6 = ~something; end` (reading a signal
before the block's own write to it) used to give different answers on
reference, vm/vm-fast and compiled. All four now follow IEEE 1364-2005
9.7.5 as Icarus does: the block's own change doesn't re-trigger it, another
process's does (`notes/simulation/simulation_model.md`, "Sensitivity
Inference"). Verilator still differs here (it settles combinational logic
to a fixed point) -- not a veriforge bug. (The vm-fast "loop-bearing
combinational block behind a child instance doesn't re-fire on a second
settle()" defect, open since August, no longer reproduces after the same
rework: `test_loop_block_behind_child_instance_refires`.)


### Streaming concatenation as an assignment target: Verilator and a wider source

**Status**: Supported since 2026-10-15 (`{<<8{a, b}} = s;`, `{>>{a, b}} <=
s;`, `assign {<<4{x, y}} = s;`; `sim/sv_functions.py:lower_streaming_targets`,
`tests/test_sim/test_streaming_concatenation_unpack.py`). It used to be a
parse error. One oracle difference: a source wider than the targets is
consumed from its left end (IEEE 1800-2017 11.4.14.3 -- the LRM's `{>>{a, b,
c}} = 100'b11111` gives `c = 1`), so `{<<8{a, b}} = 24'hABCDEF` gives a = cd,
b = ab; Verilator streams the whole source first and keeps its left end (ef,
cd). Same widths agree, ragged slices included. A narrower source is an
error (`ValueError`), as in the LRM. Not a veriforge bug -- do not
replicate Verilator here.

Also, in one fuzz design (seed 26133), Verilator unpacked `{<<65{r5, r6}}
<= 57'(...)` (54 + 3 bits) differently from `{<<57{...}}`, `{<<64{...}}`,
`{<<100{...}}` and the plain `{r5, r6} <=` -- all the identity for a 57-bit
stream, which veriforge and Verilator agree on for the others. A Verilator
bug with a 65-bit slice; the fuzzer's streaming targets don't use 65.

### x and z: distinct values (since 2026-12-18), with a few limits

**Status**: Partly open. Every engine keeps z apart from x: `Value` encodes
z as mask 1 with val 1 (x: mask 1, val 0; `Value.raw`, `Value.zbits`). As
in Icarus, every operator turns z into x, and data movement keeps it: copy,
select, concatenation, replication, shifts, resizing, sign extension (a z
sign bit fills with z), `$signed`/`$unsigned`, and a `?:` with a known
condition. With an unknown one (`merge_xz`) a bit is kept only when both
branches have the same 0 or 1: a bit z in both is x, as IEEE 1800-2017
Table 11-20 says, where Icarus keeps z (since 2026-12-22; ivtest
pr2172606b, whose check without `__ICARUS__` fails either way). The
compiled engine's z-capable analysis covers task ports since then too (a
z passed to a task from a compiled process read x). `===`,
`case` and the display formats see it (`%d`/`%h`/`%o`: `z`/`Z` digits,
`%v`: `HiZ`, `%z`: aval = val ^ mask); `casez` treats z bits as don't-care.

A net bit nothing drives reads z (`net_drivers.start_nets_floating` gives
every net a `'z` initial value): a partly driven or unconnected net, a net
array's elements, a packed net, a typed net (`wire s_t w;`,
`Variable.net_kind`), and a variable or `logic` only continuous
assignments write (a struct connected to output ports: Icarus makes it a
net). The model keeps every `logic` as a net of kind `logic`: one a
procedural statement writes starts x. A flattened submodule's `output
reg`/`output logic` (a net here) starts x too (`flatten_module` gives it an
x initial value). Not the test bench's inputs (driven from Python, they
start x), a `trireg` (starts x), a supply or a real net (`lower_reals`
gives an undriven one 0.0). A gate drives a z input as x (`buf`, `bufif`:
`in | 1'b0`). `$sscanf`/`$fscanf`/`$value$plusargs` read a `z` digit as z
(`?` as x, as Icarus does). Forcing part of a driven net merges the forced
bits into the driver by concatenation, so the driver's z bits stay z.

The compiled engine's operator code leaves junk val bits under the mask, so
it keeps z only where static analysis says it can reach
(`sim/z_values.py`: `z_capable_signals`, seeded by z literals, z initial
values, z-valued parameters, function ports a z argument binds, and the
file/plusarg readers). It stores raw only into those signals, with each
operator result inside the stored expression cleaned (`$__z2x`), and
z-sensitive readers read raw only for expressions with a z-capable leaf.
Limits, on the compiled engine only:

- A z returned by a user function reads as x (the call is not followed; a
  z argument reaches the function's body).
- A memory with elements wider than 64 bits stores z as x, and so does a
  part- or bit-select write into any memory.
- A z driven from Python (`drive_signal`) reads as x unless the signal is
  z-capable: the top's input ports don't seed the analysis, since nearly
  every signal would follow and z-capable stores skip the specialized store
  paths.

Nets with several drivers are resolved (`sim/net_drivers.py`, 2026-12-10):
a driver's z is taken from the source -- z digits of a literal, the
tri-state idiom `c ? e : 'z`, a bit read from a net nothing drives -- so a
tri-state bus, a partly driven port and `wire w; assign w = 'z; assign w =
a;` resolve as in Icarus. A resolved bit no driver drives is z, picked bit
by bit with a `?:` (on a net wider than 256 bits it is still x). A driver
that reads variables only (`assign bus = drv;`) drives nothing on its z
bits; its x bits are a driven x. Not seen: a z computed at run time through
an operator-free expression that isn't a plain variable read, and nets
with a procedural writer or a variable-index target (those keep the last
writer); strengths are resolved since 2026-12-19 ("Drive strengths" in the
open families above). A `tri0`/`tri1` net or a `pullup`/`pulldown`ed bit reads
0/1 while undriven, with any number of drivers (it read x with one driver or
none until 2026-12-15); an output port connection whose child side can be z
makes one net of both sides, so a pull on the parent's net shows through
it. A gate's x output is a driven x.

ivtest pr2172606b expects x for `sel ? z : z` with an unknown `sel` unless
`__ICARUS__` is defined (then z, Icarus's answer, which every engine gives);
the corpus harness doesn't define `__ICARUS__`, so it fails there.

### Icarus: `**` with a negative exponent and 64-bit-or-wider operands

Icarus returns 0 for any negative signed exponent once the operands are 64
bits or wider (`1 ** -3`, `(-1) ** -3`, `0 ** -3` all 0), while for 32-bit
operands it follows IEEE 1364-2005 Table 5-6 (1, -1, x). Every veriforge
engine follows Table 5-6 at all widths; the fuzzer only generates small
unsigned exponents. Not a veriforge bug -- do not replicate.

### Icarus: out-of-range memory accesses (multi-dimensional arrays, constant words)

Found by the fuzzer's MEMORY strategy (2026-10-12); veriforge follows IEEE
1800 7.4.6 and Verilator here, and the generator avoids these shapes:

- **Multi-dimensional arrays, variable index**: Icarus range-checks only the
  flattened address, so `m[0][3]` of `reg m [0:1][0:2]` reads and writes
  `m[1][0]` (with constant indices it returns x, as IEEE says).
- **Multi-dimensional arrays, negative bounds**: an unsigned 32-bit index
  like `i + -3` is address -3 to Icarus's 1-D arrays and to Verilator, but
  not on a multi-dimensional array.
- **Constant out-of-range word with a select**: `mem[2][9:1]` of
  `reg [12:0] mem [6:3]` reads the whole element (13 bits) as x instead of 9.

- **Wide index in a continuous assign**: an index wider than 32 bits is
  truncated to its low 32 bits procedurally (Icarus, Verilator, veriforge), but
  Icarus doesn't truncate one in a continuous assign (`assign o = m[{h, 31'd0,
  b} + 4]` reads x when `h` is non-zero).
- **Negative narrow signed index**: `m[$signed(i[2:0])]` with `i = 3'b100`
  (-4) is out of range per IEEE, in veriforge, and in Icarus inside an
  initial block; Icarus in a continuous assign or `always` block, and
  Verilator everywhere, read it as unsigned (`m[4]`).
- **Narrow unsigned index, negative bounds**: `m[i]` of `reg m [-1:0]` with
  `i = 3'd7` is out of range (IEEE, veriforge: x), but Icarus reads the
  index as signed in its own width -- -1 -- and returns `m[-1]` (found
  2026-10-14, fuzz seed 19099). A 32-bit index (`m[i + 0]`) is fine.
- **Negative genvar in an unsigned context**: `(a || b) ^ g` with g = -2 into
  a 70-bit word -- a genvar is a signed 32-bit value, zero-extended in an
  unsigned expression (IEEE, Verilator, veriforge); Icarus sign-extends it.

Indices are 32-bit two's-complement integers in both Icarus and Verilator:
`m[i + -3]` (unsigned 0xfffffffd) is address -3, and an index wider than 32
bits counts only its low 32 bits.

### Icarus: input port expressions are self-determined

Icarus evaluates an input port connection expression at its own width and
pads it to the port (`c u(.i9(-{a, 4'd0}))` with a 9-bit port gives
`001110000`, with a "Padding 2 high bits" warning). IEEE 1364 12.3.9 treats
the connection as a continuous assignment, evaluated at the port's width:
Verilator and veriforge give `111110000`. The fuzzer wraps hierarchical
input-port expressions in a size cast to the port's width, which means the
same in every simulator. Not a veriforge bug -- do not replicate.

### Icarus: `$signed`/`$unsigned` of a bare parameter is ignored

`parameter signed [69:0] p3 = 70'sd952465042086495645460;` -- Icarus prints
`$unsigned(p3)` as negative (the cast is dropped). The same cast of a reg,
or of `{p3}`, works. Verilator and veriforge print it unsigned. The fuzzer
casts `{p}` instead of `p`. Not a veriforge bug -- do not replicate.

### Icarus: `always @*` sensitivity drops identifiers in constant-folded branches

`always @(*) begin ... if (p1[38]) w8 = 1; else if (i3 ** 2'd3) w8 = 2; ...`
with `p1[38]` a constant 1: Icarus drops `i3` from the implicit sensitivity
list. If nothing else external is read, the block never runs, so its
outputs stay x. IEEE puts every identifier read in the statement into `@*`.
Not a veriforge bug -- do not replicate.

### Start-up: which combinational blocks run at t=0 (aligned with Icarus 2026-10-16)

Since 2026-10-16 every engine follows IEEE: an `always_comb`/`always_latch`
block runs once at time 0 (IEEE 1800-2017 9.2.2.2.2); an `always @*` (or
`always @(a or b)`) waits for its first change, as on Icarus -- it used to
run at start-up too. What counts as a change: a drive, an initial block's
write, any process's write. Not one: a declaration initializer (`reg a =
1;`) or a continuous assign's value before time 0 (all engines settle those
silently first). `always @* y = a;` with `reg a = 1;` therefore leaves y at
x, as Icarus does. (`always_latch` also never ran before, on any engine: it
had no inferred sensitivity.)

A drive made from Python before anything has started (before the first
`run()` or `settle()`) wakes the blocks that read it, but is not an edge:
`drive("clk", 1); settle()` doesn't fire `@(posedge clk)`. It sets a starting
value, as a declaration initializer does. Until 2026-10-16 reference, vm and
vm-fast fired it on the first `settle()`, though not on the first `run()`;
compiled never did (its 2026-09-01 fix for a clock that starts high
double-capturing a skid buffer's first beat). After that, every drive is an
event as usual.

The drive's continuous fan-out is part of the same starting state: a
submodule's port net (`u.rst_n = rst_n` after flattening) or a `wire r2 =
rst_n` is settled before the t=0 edge baseline, so `drive("rst_n", 0)`
before start-up doesn't fire a submodule's `always @(posedge clk or negedge
rst_n)`. The reset then applies at the first posedge. Until 2026-11-17 the
port net's x->0 was a negedge on vm, vm-fast and compiled after
`run(max_time=0)`, and on vm and vm-fast after `settle()`, but not on
reference (69 of 87 mismatches in the first `tools/corpus_check.py` run;
`tests/test_sim/test_startup_reset_through_port.py`). An `initial` block's
`rst_n = 0` is a t=0 event and does fire it, through ports too, as in Icarus.
A declaration initializer (`reg rst_n = 0;`) doesn't, also as in Icarus.

A *constant*-driven wire (`wire c = 1'b1;`, and its continuous fan-out)
wakes an `always @*` reading it at t=0, as in Icarus, since 2026-12-20
(`scheduler.constant_driven_signals`; it was left x, ivtest pr2986528), and
since 2026-12-23 so does any continuous assignment's first value that
isn't all x or z (`assign d = a <<< 2;` of an unwritten `a` is `x..x00`:
pr1002a). Reference wakes them after the t=0 initial blocks start, as vm
and compiled do; when an initial block changes an operand at t=0 the
reader runs once, where Icarus runs it for the first value and again for
the change. The
LRM doesn't order a t=0 net update against a block starting to wait, so
either is conforming; this used to be recorded as "do not replicate". A
wire driven from a declaration-initialized register (`wire b = a;`) still
doesn't wake one (Icarus -g2012 doesn't either). Icarus also leaves a wire's continuous assign unevaluated while all its
operands are x, so `assign w = {59'b0, ~r ~^ i};` (r never written) only
changes there when the vector-0 drive of `i` arrives, waking a reader;
veriforge already settled w to `{59'b0, x}` before t=0 and the drive
doesn't change it. The fuzzer makes every generated `always @*` read an
input (`rhs | (i & 1'b0)`) so neither race shows up (fuzz 40030/41083/41295).

### Icarus: `signed_port | 1'b1` treated as signed

With `input logic signed [1:0] i5`, Icarus divides by `(i5 | 1'b1)` as if
it were signed (sign-extended: `x / 3` gives 0 in a 127-bit context). The
`1'b1` operand makes the expression unsigned, and the same expression on a
reg is right in Icarus. Verilator and veriforge zero-extend. Not a
veriforge bug -- do not replicate.

### compiled: operand order around impure function calls

compiled evaluates every user-function call in a statement before the
statement itself. Each call is guarded, so a call is skipped where `?:`,
`&&` or `||` wouldn't evaluate it (see known_issues_archive.md, "Short-
circuit evaluation"). A plain read of a signal the function writes, in
another operand of the same expression, therefore sees the value after the
call: `x ? !r8 : f()`, where `f` changes `r8` and `x` is x. Icarus and the
other engines evaluate left to right. IEEE 1364 5.1.2 leaves the order
unspecified, so both are legal. The fuzzer doesn't read the impure
function's counter in the statements that call it. The calls themselves run
left to right, as on the other engines (a concatenation above 64 bits ran
its parts' calls LSB first until 2026-12-12, ivtest concat3).

A continuous assign calling a user function (`semantics.calls_user_function`)
runs once per change of one of its operands, on every engine as in Icarus
(since 2026-12-12: `Scheduler._operands_unchanged`, vm
`_impure_assign_unchanged`, compiled `_guard_impure_cont`). Before, the
settling passes ran it again while anything changed: twice per change, and
to the delta limit when the function changes a module variable on each call
(ivtest br948, concat4). An assign reading a memory still runs in every pass.
Our engines also evaluate such an assign at elaboration, before the initial
blocks (Icarus: after them, so br948 prints one `given x` line fewer).

### Icarus: a 2-state part of a concatenation target makes the whole RHS 2-state

`assign {s16, l32} = e;` with `shortint s16` and `logic [31:0] l32`: Icarus
clears the x bits of `l32` too (`~(~^x)` with an x bit in `x` gives `...10`,
not `...1x`). With every part 4-state it keeps x. Per IEEE, each part keeps
its own type and veriforge keeps x in `l32`. The fuzzer leaves such targets
out of the Icarus comparison (`_mixed_state_concat_outputs`; fuzz seed 1085
of the feedforward strategy) and compares them across engines only.

### Icarus: an untyped parameter's width is not its value's

`localparam T = 8'd3 - 8'd5;` prints 510 in Icarus 14 (`$bits(T)` 9); IEEE
1364-2005 12.2 and Verilator give 254 (8 bits), as every veriforge engine
does.

### Icarus: `integer unsigned` prints as signed

Icarus prints `integer unsigned iu = 32'hffff_ffff;` with `%0d` as `-1`
yet evaluates `iu > 0` as 1, so it does treat the variable as unsigned
everywhere except in display formatting. Verilator prints 4294967295, as
IEEE 1800 requires; veriforge does the same (2026-10-10,
`tests/test_sim/test_integer_atom_types.py`). Not a veriforge bug -- do
not replicate.

### Icarus: bit/part selects of a signed memory word are signed

For `reg signed [7:0] m [0:1]`, Icarus prints `m[0][7:4]` (and `m[0][7]`)
of `-2` with `%0d` as `-1`, though the same select of a signed *vector*
prints 15. IEEE 1800 5.5.1 makes every bit/part select unsigned; Verilator
prints 15, and so does veriforge (2026-10-13,
`tests/test_sim/test_signed_memories_and_atom_ports.py`). The memory word
itself (`m[0]`) is signed on all three. Not a veriforge bug -- do not
replicate.

### Icarus: a negation divided at more than 64 bits is 0

`wire [126:0] e = -{i1, i3} / one;` (any negated operand, `one` = 1) is 0
on Icarus; at 64 bits (`wire [63:0]`) it's right. Verilator and veriforge
give the 127-bit two's complement. Found 2026-10-14 replaying an old fuzz
mismatch. Not a veriforge bug -- do not replicate.

### Icarus: a wide division as a continuous-assign `?:` condition

`wire [63:0] o4 = i2 / (|i2[45:36] | 1'b1) ? 1 : 3'(i3);` with an 81-bit
`i2 = 81'h179d52130af22f97212d1` (divisor 1, so the condition is `i2`,
nonzero) takes the false branch in Icarus. The same expression in a
procedural `$display`, or with `i2 = 81'hafb0...`, is right. Verilator and
veriforge take the true branch. Found 2026-10-17 (fuzz seed 104810). Not a
veriforge bug -- do not replicate.

### Icarus: a reduction of an oversized unsized literal

Icarus sizes the unsized literal `4294967295` to 33 bits (so `~&` of it is
1, as veriforge has it), but then folds `$signed(~&4294967295)` to `1`
instead of a 1-bit -1: assigned to 16 bits it gives `0001`, where
`$signed(~&33'h0ffffffff)` gives `ffff` (veriforge: `ffff` for both).
Verilator sizes the literal to 32 bits (`fuzzer.md`). Found 2026-10-14
(fuzz seed 8071). Not a veriforge bug -- do not replicate.

### Icarus: unsized constant shifts keep their carried-out bits

Icarus evaluates a constant expression of unsized operands without losing
bits: `~(1966122574 <<< 16)` is 48 bits there (`8acf59b1ffff`), so
`^(~(1966122574 <<< 16))` is 1. An unsized literal is 32 bits (IEEE
1800-2017 5.7.1), giving `2bb1ffff` and 0, as veriforge and Verilator have
it; assigned to a 32-bit wire first, Icarus agrees. Found 2026-10-16 (fuzz
seed 83121). Not a veriforge bug -- do not replicate.

### Icarus: `$signed`/`$unsigned` pass the assignment's width into their argument

`r5 = $unsigned(i3 * 2147483647);` with a 63-bit `i3` and a 128-bit `r5`:
Icarus multiplies at 128 bits (`...3fffffff7ffffff88000000f`), as it does
for the plain `r5 = i3 * 2147483647;`. The argument of a cast function is
self-determined, so the product wraps at 63 bits (`...7ffffff88000000f`);
Verilator and veriforge agree on that. Found 2026-10-16 (fuzz seed 82656).
Not a veriforge bug -- do not replicate.

### Icarus: a `?:` with a constant condition takes the chosen branch's width

`$display("%o", p1 ? p1 : r[53:47])` with a 1-bit parameter `p1 = 1`
prints `1` in Icarus: it folds the condition and sizes the result as `p1`
alone. A conditional's width is that of its wider branch (IEEE 1800-2017
11.6.1): 7 bits, `001`, as veriforge prints. Found 2026-10-16 (fuzz seed
101064). Not a veriforge bug -- do not replicate.

### Icarus: real formats of signed expressions, leading x/X

Two Icarus `$display` quirks the fuzzer works around (veriforge follows
IEEE): `%e`/`%f`/`%g` format a signed *signal* as signed but a signed
*expression* (`~s`, `-s`, `s - k`) as unsigned (`%d` is signed for both);
a value wider than 53 bits converts to a double one ulp off
(apparently truncated rather than rounded); and an x-condition ternary
(`c ? r : r`, all x) -- and any x from a logical/relational operator
(`a || b`) -- prints `X`
instead of `x` under `%o`/`%h`; and a partly-x *signed* value under
`%e`/`%f`/`%g` keeps the bits below the lowest x and fills above with the
sign bit if known-1 (`8'sb1000_00x1` -> -1.00; veriforge reads x bits as
0, -127.00). Icarus converts such a value to a `real` the same way (`r =
s;`), and `8'sb1111_110x` gives -0.0; the fuzzer guards a signed input
feeding a real with `$isunknown(i) ? 0 : i`. Not veriforge bugs -- do not
replicate.

### Icarus: a vector continuous assignment's rise/fall delay

`assign #(10, 20, 30) w = v;` with a 4-bit `w`: Icarus takes the largest
delay the changing bits select one by one, so `xxxx -> 0011` waits 20 (the
fall delay of bits 3:2) and `0x01 -> 0zz0` waits 30. IEEE 1364-2005 6.1.3
gives a vector the fall delay for a change to 0, the turn-off delay for a
change to z, and the rise delay otherwise (10 for both), as veriforge does
(`lower_assign_delays`). They agree when every changing bit goes the same
way. Found 2026-11-28 (ivtest pr2728032 triage). Not a veriforge bug -- do
not replicate.

### Icarus first-activation x-extension artifact (investigated, not a bug — do not replicate)

**Status**: Investigated and closed — not a simulator bug.
**Found**: triaging two fuzzer-generated mismatches deferred during the
`settle()`-bootstrap work on the `random-verilog-gen` branch
(`mismatch_01066`, `mismatch_01045`).

Icarus has a first-activation-specific quirk: a combinational `always`
block's very first evaluation, if its RHS is an ambiguous
self-determined-1-bit value (e.g. `o10 = r7 != $signed(o9[0]);` with
`r7`/`o9` both entirely undriven/all-x), writes the WHOLE destination as x
instead of correctly zero-extending. Every subsequent (re-)evaluation of
the identical block, and every continuous-assign equivalent
(`assign y = (a != b);`), is deterministic and correctly zero-extends
(e.g. `0000000x`, not `xxxxxxxx`) — matching `!=`'s IEEE-unsigned-result
rule and this codebase's own established, differential-fuzzer-verified
extension logic. Minimal, isolated reproduction directly against
`iverilog -g2012` (bypassing this codebase entirely) confirms the pattern:
only a combinational always block's literal first-ever activation is
affected; nothing else — not declared signedness, not procedural-vs-
continuous, not "leave prior bits untouched when ambiguous" — explains it.

This is not a documented IEEE requirement (extension rules are
expression-level, independent of assignment kind or activation count),
Verilator cannot be used to cross-check it (it does not model x as a true
third state), and reproducing it would require tracking "has this specific
always block's specific destination ever been driven by a fully-defined
value before" as extra hidden per-signal state purely to match a one-off
Icarus artifact — actively wrong, not a fix. **Do not attempt to make this
match Icarus.** This codebase's current zero-extension behavior (shared,
engine-independent, and already validated by the differential fuzzer
across thousands of cases) is treated as correct. The fuzzer harness's own
`_is_icarus_first_activation_artifact` filter (`src/veriforge/fuzz/
_runner.py`) auto-detects and filters this pattern so it doesn't keep
resurfacing as a fresh-looking mismatch in future fuzzer surveys.

**Broader family, confirmed again (August 2026 fresh survey, seeds
3000-3400, `reference`/`vm`/`vm-fast` + Icarus, 400 modules, 5
mismatches — zero of them a genuine bug in this codebase)**: the same
underlying weakness — Icarus mishandling x-propagation on a
combinational block's first activation — also shows up in a
**cross-signal** form the original filter doesn't need to catch (the
filter's own heuristic is specifically about a signal reading its own
prior value; these don't). Rigorously derived from first principles for
`mismatch_03212` (kept as the clearest repro; see
`notes/developer/known_issues_archive.md` if this needs revisiting): `o4 = {i1[1],
o5, i2};` reads `o5` — a sibling signal in the SAME always block that
hasn't been assigned yet this activation (still X, first-ever
evaluation) — and our engines correctly propagate that into a
partially-ambiguous `o4` (mask exactly matching `o5`'s own bit
positions in the concat); Icarus instead resolves the whole thing to a
clean, fully-defined `0`. The other four mismatches from the same
survey (`mismatch_03056`, `_03251`, `_03379`, `_03392`) all share the
same general shape (self-referential or cross-signal procedural reads
feeding an x-sensitive expression, discrepancy appears on specific
vectors/first-activation only, our three engines always agree with each
other) and were pattern-matched against this confirmed case rather than
each independently re-derived from scratch — reasonable given the
survey's overall signal (zero mismatches pointed at anything other than
this family) but worth a fully independent derivation for any of the
other four if picked up again specifically. **Possible future
improvement, not attempted**: `_is_icarus_first_activation_artifact`
could likely be extended to also catch this cross-signal variant
(any signal read before its own first assignment within the same
activation of the same process, not just the destination's own prior
value), which would reduce noise in future surveys — scope this as its
own small work item if the false-positive rate becomes annoying rather
than doing it speculatively now.


### Verilator ragged streaming-concat chunking gap (investigated, not a bug -- do not replicate)

**Status**: Investigated and closed -- not a simulator bug.
**Found**: smoke-testing the fuzzer's new `--verilator` cross-check
(added alongside `logic`-declared signal generation, see `notes/developer/fuzzer.md`),
seeds 0-40.

Verilator's `{<<n{...}}` streaming concatenation agrees with veriforge
exactly whenever the combined operand width is an exact multiple of the
slice size `n`, but computes a genuinely different result whenever it
isn't (a "ragged"/incomplete-final-chunk operand). Confirmed directly and
independently of both simulators by hand-deriving IEEE 1800-2017
SS11.4.14.1's algorithm (split the operand's bit stream into `n`-bit chunks
starting from the MSB end -- the last, LSB-most chunk is shorter if the
width isn't a multiple of `n` -- then reassemble the chunks in reverse
order, each chunk's own bit order preserved): for `{<<3{8'b11010010}}`,
this gives `10100110`, matching veriforge (`reference`/`vm`/`vm-fast` all
agree, and this matches `Value.stream_reverse`'s own docstring citation of
the same LRM section) exactly. Verilator instead gives `01001011` -- the
result of chunking from the LSB end instead, landing the incomplete chunk
at the MSB end pre-reversal. The evenly-divisible case (`{<<4{...}}` on the
identical 8-bit operand) gives `00101101` in both -- isolating the gap
specifically to the ragged case, not streaming concatenation in general.
(2026-10-13: Verilator also gets `{<<100{n}}` of an 8-bit `n` wrong -- one
chunk, so the identity -- and an `always @*` assigning `{<<66{a[197:0]}}`,
an evenly-divided wide stream; both hand-checked against the same rule.)

Since fuzzed slice sizes rarely divide the fuzzed operand width evenly, the
fuzzer's `--verilator` cross-check skips the whole module whenever any
streaming concatenation exists anywhere in the design -- the same coarse
`has_streaming_concat` skip already used for Icarus (which rejects the
construct outright, a different reason for the same treatment). **Do not
attempt to make veriforge match Verilator here** -- veriforge's existing
behavior is the one that matches the independently-hand-derived LRM
algorithm.
