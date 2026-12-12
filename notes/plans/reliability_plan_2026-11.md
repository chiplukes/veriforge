# Simulator reliability plan (2026-11)

**Status**: in progress. Steps 1a/1b (divergence locator, reducer), 2c
(corpus harness) and 5a (memory measurement) done, and step 2a (construct
census) started, on 2026-11-17.

## Why

The random differential fuzzer (`src/veriforge/fuzz/`, `notes/developer/fuzzer.md`)
has covered expression and statement semantics well: widths, signedness, x
handling, shifts, casts, functions, tasks, memories, `$display`. The
October coverage round (`fuzzer_coverage_2026-10.md`) closed with nothing open.

Bugs still show up in larger simulations, but they are a different kind.
The fixes made through November 2026 were almost all structural:

- hierarchical function/task binding, generated-register hierarchical refs;
- multidimensional packed-array indexing across engines;
- parameter expression widths during elaboration; genvar bit-selects in
  generate-if;
- reference fanout after indexed continuous assigns; nested assignment
  target propagation;
- compiled codegen that grew exponentially or ran out of memory on big designs.

The fuzzer builds small single modules (or a parent with one child). It
rarely generates deep hierarchies, generate blocks, parameter overrides,
packed types across ports, or designs large enough to hit codegen and
scheduler limits. When a large design fails, reducing it to a test case is
still done by hand: "fuzzer discovers pattern → human reduces → human
writes deterministic test".

A second cost: `known_issues.md` lists about 20 Icarus quirks. Each one is a
false mismatch that had to be investigated and then filtered out.

## Strategy

1. Make a failure in a large design cheap to reduce. This speeds up every
   later step.
2. Test against real code (a corpus) instead of only generated code, and
   measure which constructs real code uses that we do not test.
3. Add metamorphic checks: transforms that must not change behaviour,
   needing no external oracle.
4. Extend the fuzzer toward structure and scale, ranked by the census
   from step 2.
5. Treat memory and scale as their own target: measure every engine's time
   and memory on real designs, test growth against size (not only
   expression depth), and turn runaways into errors.

Oracles: Verilator is the main oracle for SystemVerilog and structural
work. Icarus is kept for 4-state (x/z) checks only. All four veriforge
modes are always compared with each other.

## Step 1: Triage tooling

### 1a. First-divergence locator

Input: the same design and stimulus run on two engines (or one engine and
Verilator), each producing a VCD.

- Align the signal hierarchies and find the earliest time and delta at
  which any signal differs (`sim/vcd_compare.py` already does part of
  this).
- Walk the fan-in cone of that signal back to the earliest diverging
  driver, using the elaborated design's driver/reader analysis. Report the
  instance, process or continuous assign, and source location.
- Generalize the design-specific pieces in
  `examples/darkriscv/diag_compare.py` and `examples/ibex/vcd_compare_verilator.py`.
- CLI: `uv run -m veriforge.sim.diverge A.vcd B.vcd --design ...`.

### 1b. Automatic design reducer

A delta-debugging tool, in the style of C-Reduce, that works on the parsed
model (not text). It takes a design plus a predicate ("engines X and Y
mismatch", "compiled build crashes", "parse fails") and repeatedly:

- deletes module items, statements, ports and instances;
- flattens or inlines one instance;
- replaces an expression or operand with a constant or a single signal;
- narrows widths and lowers parameter values;
- re-emits through `codegen/verilog_emitter.py`, keeping each change only
  if the predicate still holds.

Output: a minimal `.v` file and a pytest skeleton that drops into
`tests/test_sim/test_fuzz_findings.py` style tests.

## Step 2: Real-design corpus

### 2a. Construct census (started)

Parse every source in the corpus and count grammar-rule usage per file and
per project. Do the same for a large batch of fuzzer-generated designs
(emitted, then re-parsed, so both sides are counted the same way). Report:

- rules real code uses that the fuzzer never generates, ranked by how
  often real code uses them;
- parse failures per project (unsupported syntax in real code);
- rules the fuzzer generates often but real code rarely uses (wasted fuzzer
  effort).

Tool: `tools/construct_census.py`.

### 2b. Corpus sources

- Already in the repo: `examples/` (ibex, picorv32, serv, femtorv,
  darkriscv, taxi, pulp common_cells/axi, axi, axis).
- Feature-organised suites: sv-tests (CHIPS Alliance), ivtest (Icarus
  regression suite), Verilator `test_regress`.
- More IP: OpenTitan `prim`, cv32e40p, ZipCPU / wb2axip, BaseJump STL.

Keep external corpora out of the repo (a fetch script plus a pinned commit
list), with an opt-in pytest marker.

### 2c. Per-module differential harness

For every module in every corpus project (not just top levels):

- elaborate with the default parameter values and a few random overrides;
- auto-generate stimulus: clock detection (`analysis/` clock/reset
  analysis), a reset sequence, random inputs for N cycles;
- run reference, vm, vm-fast and compiled, plus Verilator; compare outputs
  cycle by cycle;
- record unsupported constructs, elaboration errors, crashes and
  mismatches separately, and send mismatches to the reducer (1b).

## Step 3: Metamorphic testing

For any design (generated or corpus), transforms that should leave
behaviour unchanged, with all engines required to match before and after:

- flatten the hierarchy; unroll generate blocks; substitute parameter values;
- split expressions into temporary wires; inline functions;
- reorder module items and port connections; rename every identifier;
- `assign` ↔ `always_comb`; named ↔ positional port connections;
- emit → re-parse → simulate.

Reuse `transforms/` and `refactor/` where they exist. Flattening and
unrolling exercise elaboration paths, where many recent bugs were.

## Step 4: Structural fuzzer strategies

Choose and order these using the census (2a):

- generate for/if/case, nested, with genvar-derived widths and selects;
- parameter overrides (`#(...)` and `defparam`) with widths derived from
  parameters, `localparam` chains;
- hierarchies 3–5 levels deep with parameters passed down; hierarchical
  references up and down;
- packed multi-dimensional arrays and packed structs across ports;
- multiple clocks, negedge, clock enables;
- scale mode: stitch many generated modules into designs with thousands
  of processes, to hit compiled codegen and scheduler limits.

Code coverage: run `coverage.py` over `src/veriforge/sim/` during fuzz and
corpus runs. Report code neither reaches, and keep seeds that reach new lines.

## Step 5: Memory and scale (added 2026-11-17)

**Why.** Memory and blow-up problems are the most commonly fixed
simulation failures, mostly in the compiled engine:
- generated code growing faster than the design: exponential chain codegen
  (`65dc2cf`); codegen made linear for every node type (`a4f5e9a`; an
  8-term `&&` gave 334 MB of C, a 16-way select as a memory index used 27
  GB); nested streaming concatenations (`311351a`);
- the C compiler running out of memory (`4526a61`, table-driven dispatch);
- runtime and build memory: snapshot footprint (`642e8d5`, `69ae120`),
  scratch arrays sized by `$readmem` arguments (`bbed248`), the build
  thread's stack (`3872b71`).

On 2026-11-17 one runaway reference-engine check (`serv_rf_ram` with
invalid default parameters) grew to 29 GB, and the OOM killer took the WSL
VM down with it.

**Already covered.** Expression nesting: `test_codegen_linearity.py` checks
40 constructs × 39 contexts for linear growth, and `VERIFORGE_CODEGEN_STRICT`
plus the 4 MB unscoped-text stop guard emission. Nothing measures sizes
other than nesting depth, real designs, the C build, or runtime memory.

### 5a. Measure on real designs (done)

`tools/corpus_check.py` runs each engine in its own subprocess under an
address-space cap (`--mem-limit-gb`, inherited by the C compiler). Per run it
records peak resident memory of the engine and of its build children,
setup time (elaboration and build) and run time, and compiled's generated
code size. A run over time or memory where reference was fine is the
`engine-resource` outcome. The report ranks the heaviest runs per engine,
with each as a multiple of reference, and the largest generated code.
`--compile-cache` with a fresh directory measures every build.

First numbers (serv, 2026-11-17):
- Every compiled build generates about 2 MB of Cython/C, even for a
  trivial module, and takes about 4.5 s and 215 MB. A whole core (servile)
  takes 6.7 MB, 10 s and 330 MB. The floor looks like fixed runtime-helper
  code repeated in every build.
- `serv_rf_ram` (invalid defaults): reference and vm use 3.3 GB and 122 s,
  vm-fast and compiled 120 MB and 0.1 s.

### 5b. Scaling matrix beyond expression depth

Apply `test_codegen_linearity.py`'s method (measure at N, 2N, 4N; linear
growth gives a ratio of 2) to sizes rather than nesting depth:
- statements: if/else-if chains, `case` items, nested `begin`/loops,
  `for` loop bounds;
- structure: processes per module, continuous-assign chains, instances
  and generate iterations (each with a process or instance inside),
  ports, fan-out of one signal to N readers;
- data: memory depth and word width (64·k bits), number of memories,
  `$readmem` sizes.

Measure generated code size (codegen only, fast), and for a subset the
build's peak memory and the runtime memory. Fail on super-linear growth
where linear is expected.

### 5c. Runtime memory over long runs

Run designs for 1k and 10k cycles on each engine, and check that resident
memory is flat (snapshot journals, NBA queues, VCD buffers, trace hubs):
a leak shows as growth with cycles.

### 5d. Guard rails

- Compiled build: an address-space cap on the Cython and C-compiler child
  processes (configurable, e.g. `VERIFORGE_BUILD_MEMORY_GB`), so a runaway
  compile fails with an explanation instead of OOM-killing the machine.
  Estimate the generated C size before invoking the compiler and stop
  above a budget with the largest processes named.
- Reference/vm: refuse a select or value of absurd width (the
  `serv_rf_ram` case) with an error instead of allocating.

### 5e. Build floor

Find what makes up compiled's ~2 MB per build. If it is mostly fixed
helpers, move them into a shared, precompiled runtime extension, so each
design's build only compiles its own code. That would cut build time and
build memory for every design.

## Census results (2026-11-17, `examples/` only)

Run: `uv run python tools/construct_census.py` (30 s with 8 jobs). Corpus:
281 unique sources in 12 projects (pulp makes up 176 of them), 274 parsed.
Fuzzer: 40 designs × 10 strategies, all emitted and re-parsed.

**Never generated by the fuzzer, used across many projects.** These match
the recent structural bug classes closely:

| construct | corpus files | projects |
|---|---:|---:|
| parameter override on an instance (`#(.P(..))`) | 120 | 9 |
| `wire x = expr;` (net declaration assignment) | 34 | 9 |
| `initial` blocks | 56 | 8 |
| `localparam` | 49 | 7 |
| processes inside generate blocks | 45 | 7 |
| indexed part-select `a[b +: w]` | 20 | 7 |
| generate-if (and `else`) | 51 | 6 |
| nested generate (depth 2–4) | 28 | 6 |
| instances inside generate blocks | 15 | 6 |
| `@(a or b)`, `negedge` event controls | 76 / 75 | 5 / 4 |
| constant system functions (`$clog2`...) | 39 | 5 |
| dotted names (struct fields, hierarchical refs) | 29 | 5 |
| `{N{...}}` in constant expressions | 15 | 3 |
| typed parameters (`parameter int unsigned`, `logic`, `bit`) | 105 | 4 |
| SV: `'0`/`'1` fill literals, `always_comb`/`always_ff`, typedef, packed struct, enum, package/import, `unique case`, `++`, multiple packed ranges | 7–71 | 2 |

`delay_value` (35 files, 6 projects) is mostly testbench `#N` delays.

**Generated far less often than real code uses them.** `if`/`else`
statements are in 55% of corpus files but only 6% of fuzzer designs (only
the NESTED_BLOCKS and HIERARCHICAL strategies generate them). The same holds
for module instances (58% vs 10%), generate blocks (23% vs 4%), and `==`, `!=`,
`&&`, `||`, binary `-`.

**Generated often, rarely in real code.** `signed` ports, parameters and
regs (≈0% corpus vs 40–80% fuzz), streaming concatenation (0% vs 36%),
reduction XOR/NOR/XNOR/NAND, tasks, automatic functions, `int` variables.
That is the expression-semantics work from October. It is still worth
keeping, but the default strategy weights could shift toward structure.

**Parser gap found.** `input wire logic clk` (port with net type plus data
type) is a parse error. It accounts for all 7 failures, all in taxi
`vendor/` (recorded in `known_issues.md`).

**Next for 2a.** Add sv-tests and ivtest as corpora (external checkouts via
`--corpus`). Separate testbench files from RTL so testbench-only constructs
(`#delay`, `initial`) are ranked separately. Use the results to order the
step 4 strategies. First candidates: parameter overrides with `localparam`
chains, generate-if and nested generate with processes and instances,
`if`/`else` in every clocked strategy, and `+:` selects.

## Done

- (2026-11-17) Plan written.
- (2026-11-17) Step 2a: `tools/construct_census.py` (tests:
  `tests/test_fuzz/test_construct_census.py`); first results above.
- (2026-11-17) Step 1a: `veriforge.sim.diverge` (tests:
  `tests/test_sim/test_diverge.py`; usage in `notes/simulation/debug.md`).
  It runs two engines on the same stimulus, or loads two VCDs, and walks
  back through the drivers of the flattened design. On its first real
  run (servile SoC, reference vs compiled) it found that compiled drops
  the carry of `{c, s} = a + b`. vm and vm-fast agree
  with reference on servile, `axis_skid_buf` and `fifo_v3`.
- (2026-11-17) Step 1b: `veriforge.reduce` (tests:
  `tests/test_sim/test_reduce.py`). Passes: delete, statements,
  expressions. Predicates: engine mismatch, error regex, external
  command. Validity guard: Icarus. Checks run in a worker process with a
  timeout. Writes a pytest skeleton. On the full servile SoC, focused on
  the locator's root signal (`--signal cpu.ctrl.pc_plus_4_cy`), it went
  from 81,535 to 343 characters in 680 checks (29 min, almost all compiled
  builds), leaving just the carry assign inside the original hierarchy.
- (2026-11-17) Fixed the compiled concatenation-target bug: the RHS
  of `{...} = rhs` is now evaluated at the target's total width
  (`_concat_assign_rhs_width`, procedural and continuous). Wide continuous
  targets take the scratch path. The fix covers the carry, sign extension
  of a signed RHS, and x (`tests/test_sim/test_concat_target_context.py`,
  all engines, >64 bits).

- (2026-11-17) Fuzzer: the harness now starts `initial` blocks with one
  `run(max_time=0)`, but only for designs that have any, so the Icarus
  start-up alignment is unchanged. The feedforward and clocked strategies
  now write `{a, b} = e` targets and give registers `initial` values. The
  first campaign found a vm-fast start-up crash: any 64-bit memory plus an
  `initial` block (`sync_mem_from_lists`, signed words; fixed,
  `tests/test_sim/test_memory64_initial.py`). It also found an Icarus quirk
  with 2-state concatenation parts, now filtered (`known_issues.md`).
- (2026-11-17) Step 2c: `tools/corpus_check.py`. Its smoke run found a
  reference bug: a replication with a parameter count, including 0, was
  sized as its inner width (`{a, {B{1'b0}}}`, serv_csr). Fixed,
  `tests/test_sim/test_replication_count.py`.

- (2026-11-17) First full corpus run (247 checks, four engines). 69 of
  87 mismatches were one start-up inconsistency: a reset driven before
  start-up and passed through a port fired a submodule's `negedge rst_n`
  on vm/vm-fast/compiled after `run()` (and on vm/vm-fast after `settle()`),
  but not on reference. Fixed on every engine: a pre-start drive's
  continuous fan-out is a starting value too
  (`tests/test_sim/test_startup_reset_through_port.py`; full `tests/test_sim/`
  8086 passed).

- (2026-11-17) Triage of the second corpus run's 20 mismatches and 13 engine errors:
  - compiled: an indexed part-select with an x/z base read data (base taken as 0), and the whole-signal slice helpers read out-of-range bits as a defined 0 (`test_partselect_x_base.py`, verilog-axi crossbar);
  - compiled: a signed `+ - * / %` re-sign-extended a nested context-determined operand from its static self-width (`x * y + c`, `(x + y) + c`; ibex `mac_res_signed`; `test_signed_nested_arith.py`);
  - compiled: a continuous assign reading a field of an unpacked array of packed structs lost the x mask (`test_struct_array_field_mask.py`, pulp mailbox wrapper);
  - reference: `$bits(typedef)` returned 1 (folded to a constant in `lower_sv_functions` for every engine; `test_bits_of_typedef.py`, ibex `cs_registers`);
  - harness false positives: modules invalid with their default parameters (struct fields on `parameter type t = logic`, zero-width `[N-1:0]` ports) are skipped and listed; clocks are detected by name token (`wb_clk_i`, `src_clk_i`, `aclk`), so they are no longer driven as random data racing other inputs.

- (2026-11-17) Third corpus run: 211 agree, 2 mismatches (from 20), 10 engine errors. Fixed after it:
  - every engine (elaboration): a generate block's localparam was one shared, unscoped parameter, so an instance override using it (`.ProvideValUpd(Cnt == 10)`, ibex mhpmcounters) saw the last iteration's value; now substituted per iteration, including into typedef widths (`test_generate_loop_scoping.py`; a typedef case found by the pulp axi_lite_dw DSL bench during the change);
  - every engine (parser): named function arguments (`f(.rs(a), .b(1))`) were dropped; now kept as `FunctionCall.arg_names` and lowered to positional (`test_named_function_args.py`, ibex compressed decoder);
  - reference: range/part-select writes to a generate-loop signal (`gen[0].c.q[63:40]`) were dropped by a guard meant for unresolved struct-memory names;
  - reference: a unary `- ~ +` evaluated its operand at the narrower context, truncating a nested shift (`-(a <<< 7)` into 1 bit; fuzz hierarchical seed 5057; `test_unary_context_width.py`);
  - compiled: `'0`/`'1`/`'x` into a range of a >64-bit signal failed to build (`test_wide_range_fill_literal.py`);
  - vm-fast: `write_mem` raised OverflowError for a 64-bit element with its top bit set (2-D packed input ports, ibex_if_stage);
  - harness: type parameters passed down to a struct-using child also mark the parent invalid with its defaults (`axi_to_axi_lite`).
- (2026-11-17) Re-emitting ibex for the reducer (which re-parses every candidate) found:
  - every engine: package-qualified values without an `import` (`input [p::W-1:0] a`, `M == p::C`) were never resolved -- 1-bit ports and x values; now resolved on a copy of the design (`test_package_qualified_values.py`);
  - every engine: a size cast in a parameter value (`32'(!RV32E) << 8`) -- the parser built `!R` as `Identifier("!")` and the constant evaluator had no WidthCast case (`test_const_width_cast.py`);
  - emitter: `pkg::name` written as `pkg.name`, assignment patterns, select targets of generate-block arrays, port-less functions, `$time()`, generate-block functions/typedefs, and typedef ranges (`[W:-:1:0]`, `$clog2W`) all produced text that doesn't parse (`tests/test_formatter/test_emit_sv_roundtrip.py`); `EnumType`/typedef-alias `_child_nodes` returned a Range, which broke `walk()`.
- Compiled gaps found on the way (they refuse to build, not silent): a size cast wider than 64 bits (`128'(x[100:0] + 1)`), `$countones` of a >64-bit value, `**` with a variable exponent on a >64-bit base. (2026-11-19: the cast and `$countones` already worked in every shape tried; `**` and the picorv32 string are fixed, below.)
- (2026-11-18) The ibex reducer run crashed WSL: a candidate's generate loop fell back to 2**16 iterations, the compiled build was 1.3M lines of Cython (2.7M for an earlier candidate), and a timed-out check's build kept running beside the next. Fixed both ways: reducer checks run capped (`--mem-limit-gb`) in their own process group, killed whole on timeout, with the best design checkpointed to `-o`; processes differing only in constants share one generated body (`_families.py`, `VERIFORGE_COMPILE_FAMILY_MIN`), so a generate loop costs a wrapper per iteration instead of a body (about 8x smaller for a flip-flop loop).
- (2026-11-19) Wide gaps (`tests/test_sim/test_wide_pow_string_countbits.py`, all engines):
  - compiled: `**` whose exponent reads a wide value (`x ** x[3:0]`) or is wider than 64 bits stopped the build; the exponent is now evaluated into scratch words and passed to `wide_pow_w`;
  - compiled: a string literal into a >64-bit destination stopped the build (picorv32's `dbg_ascii_state = "ld_rs1"`); picorv32 now agrees with reference on all 8 modules;
  - every engine: `$countbits` was unimplemented (reference x, compiled 0, vm/vm-fast raised); now lowered per bit with `$countones`. x and z share one representation, so a `'x` or `'z` control counts both. Icarus 14 aborts on `$countbits`.
- (2026-11-19) Struct array fields (`tests/test_sim/test_struct_array_field_index.py`): the parser keeps `m[idx].f` with its index as text, and every engine read that text as a signal name. An expression index (`m[k ^ 1].f`, `m[k[0]].f`) was silently not read or written on reference, raised on vm/vm-fast, and raised or used the wrong element on compiled; in a submodule even a plain name failed (flattening prefixed `u.m` but not the index), and compiled could not resolve a numeric one (`i_tb.addr_map[0].idx`, the 4 pulp xbar test benches). `lower_struct_array_fields` now rewrites every such access as an element part-select, `m[idx][hi:lo]`, on each module before flattening.
- (2026-11-19) Struct-typed parameters written as a value, not a pattern (`parameter axi_pkg::xbar_cfg_t Cfg = '0`, pulp's axi_lite_xbar), found once those benches built on compiled: fields read x on reference/vm/vm-fast and 0 on compiled (even for `'1`), and `$bits(Cfg)` was the `'0`'s 32. `resolve_sv_imports` now brings in a package-qualified parameter type (and the package's own types its fields use unqualified), `lower_struct_param_fields` takes the layout from the declared type, and a typedef'd parameter's width is its type's (`test_struct_param_fields.py`). Both axi_lite_xbar benches now agree on all four engines when run with their own `axi_pkg`.
- (2026-11-20) The ibex reducer run (22 h, 349857 -> 904 chars) drifted: Icarus rejects the emitted ibex, so candidates were not validity-checked, and the result's divergence is an undeclared name (`err_q[i] <= err_d` with `err_d` deleted), which reads x on reference/vm/vm-fast and 0 on compiled. The original divergence is internal, `fifo_i.err_q`/`rdata_q[0]` at the second posedge: compiled wrote the FIFO entry that reference kept x. Reduced from `ibex_fetch_fifo` alone with a pinned `--cmd` check that also rejected undeclared names (a first pinned run drifted the same way). Cause, compiled: a continuous assign to a bit select (`assign entry_en[i] = ...`) that went x kept the bit's old value and only set its mask, and a condition reads the value alone, so `if (entry_en[i])` was taken (`tests/test_sim/test_x_bit_write_condition.py`; part, indexed, wide, procedural and NBA writes were already right). ibex now shows no divergent signal over 32 cycles.
- Reducer follow-up: without Icarus a reduction can drift into an undeclared name. Compiled now reads one as a 1-bit x like the others (`tests/test_sim/test_undeclared_name_reads_x.py`; its mask fallbacks were 0, and a wide continuous assign with one raised), so such a drift no longer makes a divergence of its own; rejecting a candidate that reads a name the input declares nowhere would still keep repros clean.
- (2026-11-20) Found on the way (`tests/test_sim/test_struct_pattern_target.py`, all engines):
  - parser: `'{b: 1, default: 0}` kept `default` as a field name after a named field (it lexes as an IDENTIFIER there), so no struct matched and every engine raised (parameters stayed unresolved);
  - parser: a parameter typed by a bare typedef name (`parameter m_t On`, ibex's `ibex_mubi_t`/`pmp_cfg_t`) lost its type, so `$bits(On)` was 32 and the emitter dropped the type;
  - every engine: a pattern's struct was picked by its field names alone (two typedefs with the same names packed with the wrong layout), compiled packed only the `default:` of a mixed pattern, positional items kept their own widths, and a cast or `$bits` inside a pattern was never lowered (`_rewrite`/`iter_nodes` skipped the `(field, value)` pairs). `lower_struct_patterns` now rewrites a pattern assigned to a struct target as per-field casts in the target's layout.
  - regression from 26a1eba (the slow external-I/O matrix, `--run-slow`): lowering a numeric-index field (`dst[0].data`) turned a dynamic range or part select of it into a select of a select, which compiled could not write and reference/vm read wrong. `lower_struct_array_fields` now folds a constant part select too, and keeps a dynamic select's access as parsed when the index is a number or a plain name (an expression index still lowers to a select of a select; a dynamic select of such a field in a submodule was never supported).
  - A struct-typed declaration with an initializer (`n_t s = '{...};`) did not parse: fixed 2026-11-21, below.
- (2026-11-20) Parameter arrays (`tests/test_sim/test_parameter_arrays.py`, all engines): the parser dropped a parameter's unpacked dimension (`parameter pmp_cfg_t PmpCfgRst[PMP_MAX_REGIONS] = '{...}`), so every engine read every element as 0 (no divergence: all agreed) and the emitter wrote it without the dimension. `Parameter.dimensions` now holds it; `lower_parameter_arrays` (before flattening, every module) packs the array (element i at `(i - low) * W`, struct items in the element type's layout) and rewrites `A[i]`, `A[i][3:0]`, `A[i].f` as selects; overrides pass the packed value. Constant evaluation now sizes a nested concatenation or a cast inside one. Not done: more than one unpacked dimension, a variable-index select of an element's bits (stays a select of a select).
- (2026-11-20) Emitter order: packages first, each after the packages it names, and a package's items in source order (a typedef using a parameter, a parameter of a typedef: ibex_pkg); built-in-Python packages keep imports, parameters, typedefs, functions, tasks.
- Icarus 14 rejects named struct patterns (`localparam s_t X = '{a: 1'b1, b: 2'd2};`, ibex_pkg's own source), so `--valid iverilog` cannot guard an ibex reduction whatever the emitter does.
- Parser gaps found on the way: an element of a package parameter array (`p::A[1]`) and an index-keyed pattern (`'{1: 8'd7, default: 8'd9}`) did not parse: fixed 2026-11-21, below.
- (2026-11-21) Parser gaps (`tests/test_sim/test_parser_gap_forms.py`, all engines and the emitter): `p::A[i]` (also `p::A[2][3:0]`, in constant expressions too), index-keyed patterns (`PATTERN_INDEX_KEY`), a user-typed declaration with an initializer, and a `localparam` in a parameter port list (`Parameter.in_port_list`: the emitter keeps it in the header, where a port width can use it; an override of it is an error, and positional overrides skip it). Allowing the initializer made `assign y = q;` also parse as a declaration of `y` with type `assign` (keywords are not excluded from IDENTIFIER, and Earley took that tree), so the type name is now `SV_TYPE_NAME`, which excludes the keywords.
- (2026-11-21) `serv_rf_ram`'s unbounded memory (`tests/test_sim/test_integer_system_functions_signed.py`): `$clog2`, `$bits`, `$size`, `$left`/`$right`/`$low`/`$high`, `$countones` and `$countbits` return a signed 32-bit type, and every engine read them as unsigned (`$clog2(0) - 1 < 0` was false). With `width = 0`, `i_raddr[$clog2(depth)-1:5-$clog2(width)]` then had a bound of about 2**32 on reference, and vm also compiled a range select's bounds unsigned. Now `semantics.INTEGER_SYSTEM_FUNCTIONS` is signed in each engine's `_expr_signed`, folded values are signed 32-bit literals, vm sign-extends range bounds to 64-bit positions (as for `+:`), and reference and vm write the in-range bits of a partly out-of-range range write (they dropped it). A select wider than `MAX_SELECT_BITS` (2**28) raises instead of allocating. Found on the way: a constant division by zero is 0 rather than x (known_issues.md), and `$dimensions`/`$unpacked_dimensions`/`$increment` were unsupported (vm raised, the others read x or 0); since 2026-11-22 they fold to constants like `$size`, matching Icarus.
- Corpus harness: `examples/pulp` holds six different `axi_pkg.sv` copies and the harness merges a project's files into one design, so the first copy wins and the xbar benches get one without `xbar_rule_64_t` (they still show as compiled engine errors in a corpus run). Fixed 2026-11-22: `discover_units` splits a project that defines a name two different ways into units (a directory with an `rtl*` subdirectory; pulp: 71, each self-contained, with no unresolved instances), each with its own design, and dedups files per unit instead of across the corpus. `--project pulp` still selects them all. Both xbar units agree on all four engines (`tests/test_fuzz/test_corpus_check.py`). Common_cells had conflicting copies too (`rr_arb_tree` x3, `cdc_2phase` x3, `spill_register`, `stream_xbar`, ...), so other pulp units were also checked against the wrong version before.
- From the corpus: `axi_lite_mailbox` was over 6 GB on compiled. No longer reproduces (2026-11-22): with per-unit designs its benches peak at 314 MB on compiled (5 MB of generated code, 10 s setup). The whole pulp check now gives 188 agree, 77 skipped, and no mismatches or engine errors (516 s).
- (2026-11-22) sv-tests and ivtest as corpora (shallow clones in `~/corpora/`, no submodules; the standalone ivtest repository is archived, its suite now lives in the iverilog tree). Census (`--corpus ~/corpora/sv-tests/tests --corpus ~/corpora/ivtest`): 4067 files, of which 3186 should pass (sv-tests without `:should_fail_because:` or `uvm` tags, ivtest entries typed `normal`/`CO`); 948 of those failed to parse. Most are verification-only SystemVerilog (classes 108+, `program` 49, dynamic arrays and queues, clocking blocks, assertions, `randcase`, tagged unions, `let`).
  - Corpus check: `--per-file DIR` makes each test file its own unit and leaves out the suite's expected failures (`discover_test_files`); a port-less top runs as a closed testbench through time (`diverge.record_testbench_trace`, `--testbench-time`) and its `$display` output is compared too. sv-tests (848 files): 269 agree, 8 mismatch, 45 engine-error, 36 error.
  - Fixed: `begin_keywords/`end_keywords (62 files) and `__FILE__/`__LINE__ in the preprocessor; end labels (`end : blk`, `endmodule : t`, ...); `timeunit`/`timeprecision`; `unsigned` on `bit`/`reg`/`logic`/net declarations and ports; `input wire logic` ports (`_port_net_type`; taxi's other 5 failures are interface ports with a modport); task ports with no direction or an `integer`/`real`/`time` type (`task t(integer a, b)`); a port with no direction takes the previous port's (it was always input); empty task and function bodies; `t();`. A block declaration's type name now excludes keywords (`return x;` parsed as a declaration of type `return` once a function body could be empty). `tests/test_sim/test_suite_corpus_gaps.py`.
  - Fixed, every engine, silent (found writing the tests): a function with a typedef return type returned 1 bit (`FunctionDecl.return_type`, sized by `_resolve_typedef_widths`; package types now found through functions and tasks too), and a function's `output` arguments were never written back (`lower_function_outputs` runs it as a task).
  - Fixed (`tests/test_sim/test_nba_outside_clocked.py`): a timing-free `initial` block's NBA (`initial q <= 0;`) was never applied on vm/vm-fast/compiled in a design with no later event (vm's NBA region only ran for an event: an empty t=0 event now runs it; compiled's reference-executed blocks kept the queue), and compiled never committed an NBA in a design without a clocked process (the apply block is now always generated) and committed a combinational block's NBA one settle late (the delta loop's exits now wait for a pending NBA).
  - Fixed (`tests/test_sim/test_implicit_nets.py`): an implicit net (an undeclared name in a port connection or an `assign` target) read x on compiled and kept the port's full width on reference; `declare_implicit_nets` declares it as a 1-bit wire (Icarus agrees).
  - Fixed (`tests/test_sim/test_random_ieee.py`): `$random` read each engine's own generator (a different value per engine and per run) and `$random(seed)` never updated `seed`; `lower_random` hoists each call into `$__vf_random`/`$__vf_random_seed` (`semantics.ieee_random`, IEEE 1364-2005 17.9.2), and every engine now gives Icarus' sequence (vm opcode `FUNC_IEEE_RANDOM`; `_interp_fast` needs a rebuild). Still open: `$random` in a continuous assignment (not hoisted); `$urandom` was fixed 2026-11-26, below.
  - Fixed (`tests/test_sim/test_array_slices_patterns.py`), every engine and mostly silent: an unpacked-array slice copy read as a bit range (reference/compiled copied one element, vm none); a positional pattern filled a descending array (`[2:0]`) from the wrong end; only element 0 of a 1-bit array (`bit b [3] = '{1, 1, 1}`) and (reference, compiled) of a `'{default: v}` pattern was set; an array declaration's initializer did not parse. `lower_array_slices` expands each into element assignments (left index first, as Icarus); an initializer becomes an `initial` block that runs first (so a settle-only flow, which runs no initial blocks, does not see it).
  - Fixed: a real literal with `_` before its exponent (`236.123_763_e-12`) read x (Python's `float` rejects it); and a Simulator rewrote the caller's design in place unless it had package-qualified values, so a second Simulator on the same design saw the first's lowering (`read_real` raised on every engine after the first). It now always works on a deep copy (0.5 s for ibex). `tests/test_sim/test_simulator_copies_design.py`.
  - Fixed 2026-11-22 (second batch): `wait (c);` parsed as a task call and never waited, and an `@(...)` in an `initial` block never resumed on vm/vm-fast/compiled (`CoroutineMixin._coro_poll_waits`); `fork`/`join`/`join_any`/`join_none` ran sequentially everywhere (`lower_fork_join`); `disable` only ran on reference (`lower_disable`); procedural `assign`/`deassign`/`force`/`release` ran once and `deassign`/`release` wrote x (`lower_procedural_assign`); intra-assignment timing was dropped (`lower_intra_assignment_timing`) and `#10 1'b0` parsed as delay 101 (`DELAY_NUMBER`). Remaining limits: known_issues.md "Process control".
  - (2026-11-23) Rerun after the process-control batch: 288 agree (from 269), 3 mismatches, 41 engine errors, 37 errors. Every remaining engine error was vm/vm-fast refusing a system task or function, and comparing with Icarus showed most were wrong on reference too, so the engines "agreed" on nothing printed. Fixed (`tests/test_sim/test_system_tasks_reference.py`): a process calling one runs on the reference executor (`vm.compiler.NeedsReference`; compiled always blocks too, which skipped the task); `$strobe` and `$monitor`/`$monitoron`/`$monitoroff` run in a postponed region (`StatementExecutor.postponed`, every scheduler; `$strobe` never printed and `$monitor` printed once); the real math functions are `$__vf_real` ops on every engine (they returned 0); `$sscanf` (`sim/scanf.py`), `$dist_*` (`semantics.ieee_dist`, Icarus' sequences), `$test$plusargs`/`$value$plusargs` and `$exit`. Also fixed: an indexed slice of an unpacked array (`b[4 +: c] = a[1 +: c]`, vm/vm-fast copied nothing), a fork in a function (compiled raised), `disable fork` parsing with an empty name, and an `assign` of a `logic` target (declared as a net, so the lowering fell back to a one-time write) or losing to a clocked write in the same step (sv-tests 10.6.1). After these, the corpus gives 328 agree, 2 mismatches (associative arrays, unsupported), 2 engine errors (`$feof` of a write-only file on vm, the `type()` operator), 37 errors. Still open: known_issues.md "System tasks and functions".
  - (2026-11-23) Follow-ups. The reference engine ran a forked `Clock`'s t=0 rise before `initial clk = 0`, which undid it within the step (no posedge at t=0; clocked logic lagged one edge behind vm and compiled): it now runs after the step's other processes at t=0 (`tests/test_sim/test_multiple_runs.py`). `$feof` of a write-only file (vm raised) led to file I/O as a whole: only vm had any ($fopen, $fclose, $fdisplay, $fwrite, $feof, with descriptors from 1 and `$feof` true for a fresh empty file), and the reference executor -- so compiled, and every vm process that falls back -- returned x from every file function and wrote nothing. Now `sim/file_io.py` (`FileTable`: Icarus' descriptors, C stdio's EOF flag) on the reference executor has `$fopen` (and multichannel descriptors), `$fclose`, `$fdisplay`/`$fwrite`/`$fstrobe` (and radix variants), `$fflush`, `$fgetc`, `$ungetc`, `$fgets`, `$fscanf`, `$ftell`, `$fseek`, `$rewind`, `$feof`, `$ferror`; vm and compiled run file I/O there (`tests/test_sim/test_file_io.py`, matching Icarus). Also: `$sscanf`/`$fscanf` return 0, not -1, for whitespace before the end of input, and an x-led `%h` scan fills a wider target with x (as Icarus).
  - (2026-11-23) Strings and initializers. A `string` variable had no width (one bit) on every engine, so strings printed blank: it is now an 8192-bit 2-state vector (1024 characters, right-aligned, `""` is 0; `sim/strings.py`, `lower_strings`) with concatenation, replication, comparison, indexing, `$sformat`/`$swrite`/`$sformatf` and every method except `atoreal`/`realtoa` (`tests/test_sim/test_strings.py`). The string helpers run on the reference executor; a process that calls a function or task using them is marked to run there too (`sv_functions.mark_reference_processes`), and compiled no longer compiles such a function. `%s` of a string drops leading NUL bytes on every engine (`display_format.STRING_FLAG`). Associative arrays (`[int]`, `[string]`, a typedef key) parsed as a size and ran as fixed arrays over an invented range; they now raise `NotImplementedError` (`strings.reject_associative_arrays`). A variable initializer that reads a signal or calls a function (`integer j = i + 1;`, `int b = a.len();`) didn't parse (method calls) or read x on vm/vm-fast/compiled: it now becomes an assignment at the start of the first initial block (`sv_functions.lower_dynamic_initializers`; the grammar takes an `expression` there). Reference read x for an enum-constant initializer (`st_t s = RUN;`): the enum members are now registered first (`tests/test_sim/test_variable_initializers.py`). Corpus: 340 agree (from 335), 0 mismatches, 40 errors; the 9 new errors are associative-array tests that used to run on the invented range. Still open: known_issues.md "SystemVerilog `string` variables, associative arrays and `type()`".
  - (2026-11-25) Enum methods and parse gaps. `first`/`last`/`num`/`next`/`prev`/`name` on an enum variable raised `Unresolved hierarchical function` everywhere; they are now plain expressions (`sim/enum_methods.py`; sv-tests 6.19.x: 10 of 10 agree). Found with them, on every engine: an `enum {...}` (base `int`) variable was 1 bit wide (`DONE` stored 0), as was any typedef-typed block or function local; a 2-state enum started at x; unions and unpacked structs had no layout (a union was 1 bit wide and lost member writes; an unpacked struct's members were undeclared names, dropped by vm/vm-fast/compiled); an `int`/`byte`/... struct member was 1 bit wide. New syntax, on every engine: `foreach` and `do ... while` (`DoWhileLoop`/`ForeachLoop`, lowered by `sim/loops.py`), module-level anonymous `enum`/`struct`/`union` variables (`TypedefDecl.anonymous`), `.*` port connections (`expand_wildcard_connections`); the emitter prints all of them back. Also: a `while`/`forever` loop in a function didn't build on compiled. Tests: `test_enum_methods.py`, `test_loops.py`, `test_anonymous_types_and_wildcard_ports.py`. Still open: known_issues.md "Struct members with several packed dimensions; anonymous types, signed members, hierarchical force".
  - (2026-11-25) Jump statements, tasks that wait, and the formatter. A `return` anywhere but a function's top level was dropped (`if (c) return 1;` lost the return; the next statement became the if's body), so such functions computed wrong values on every engine; `break`/`continue` didn't parse. Now `ReturnStatement`/`BreakStatement`/`ContinueStatement`, lowered to flags by `sim/jumps.py` and handled by constant-function evaluation. Found with them, all silent before: a task with a delay or event control ended its process (reference) or raised `SuspendExecution` (vm, vm-fast, compiled) -- such calls are now inlined (`sim/timed_tasks.py`); a void function called as a statement was skipped; functions in generate blocks and imported package functions/tasks were dropped and their calls read x (a call of an undeclared function or task now raises; `assert (e);`, which parses as a task call and was skipped, now reports `$error` when e is not true); a constant function with an `int` local was x; `input bit [3:0]` in a task/function port list didn't parse and `output bit`/`input p::t` lost their types. `format_design` lost typedefs, imports, packages, interfaces, locals, typed variables, `join_any`, return types and jump statements (113 of 408 parsed sv-tests files changed): it now writes declarations as the emitter does. A round trip of the formatter over sv-tests, ivtest and `examples/` found parser and emitter bugs too: a chain of `?:` in a constant expression grouped wrongly (`A <= 2 ? 1 : A <= 4 ? 2 : 4` read as `A <= (2 ? 1 : A) <= (...)`: wrong parameter values, silently; taxi `axis_async_fifo`); an attribute on an operator or operand (`- (* a *) x`, `a + (* a *) b`) dropped the operand; the emitter wrote an escaped identifier without its terminating space, a null then-branch (`if (c) ; else`) without its `;`, and a sized delay (`#32'hf0000000`) without parentheses. Tests: `test_jumps_and_subprograms.py`, `test_format_preserves_model.py`, `test_expression_parse_fixes.py`. Still open: known_issues.md "Functions and tasks: remaining limits".
  - (2026-11-25) Signedness and member types, all silent before, on every engine: an untyped parameter with a signed value (`localparam W = -A + 1`, `parameter Q = -4`, an override `#(.P(-2))`) was unsigned, so `W < 0` was false; `int`/`integer`/`byte` parameters were unsigned and `int unsigned` indistinguishable (`resolve_parameter_signedness`, parser); a `byte` parameter was 32 bits. Struct members: signed ones read unsigned, `int unsigned u` had type "unsigned" (1 bit), `struct packed signed` variables were unsigned, a member with several packed ranges kept only its last (4 bits for `[1:0][3:0]`, `v.p[1]` bit 1), an ascending member range had a negative width, and a parameterized member range was 1 bit in the layouts (`sim/struct_members.py`, `_resolve_typedef_widths`). An unwritten task output port read 0, not x (a wide one's write went to the narrow storage on compiled). Test: `test_signedness_and_member_types.py`.
  - (2026-11-26) `--corpus` and ivtest gold. `uv run pytest tests/test_corpus --corpus` runs every sv-tests and ivtest file on every engine against checked-in baselines (`tests/test_corpus/baselines/`); ivtest tests are read as `vvp_reg.pl` reads its lists (v12, first definition wins) and, where a gold file exists, each engine's output is compared with it (Icarus' own messages left out), otherwise a `PASSED` line is required. ivtest jobs run in a scratch directory with `ivltests` linked in and a `work/` directory, so `$fopen("work/...")` works. Of 2149 ivtest files, 1728 have a gold result. Fixed, on every engine unless noted (`tests/test_sim/test_ivtest_gold_findings.py`, Icarus-checked): an empty `$display` argument (`$display(10, , "x")`, `EmptyArgument`; prints a space) did not parse; `$urandom`/`$urandom_range` read x (`lower_urandom`, Icarus' sequences); an unknown system task or function read x or did nothing (now rejected, `system_calls.check_system_calls`); a positional override (`m #(3) u (...)`, `#(3, 0)`) was dropped, as Earley parsed it as a UDP instance; instances of one module with different overrides shared the first one's port widths (`_inline_instances` copies the child); a `signed` enum variable was unsigned; the reference engine lost the last step's output under `run_step()` (a final `$monitor` line); vm and compiled moved `time` to the next event after `$finish` under `run_step()` (`test_process_control.py`). The trace comparison now ignores the `$finish` time-step race (events at or after the earlier end time). Open: known_issues.md "Open families from ivtest's gold files".
  - (2026-11-27) Found by the ivtest gold run, all silent, Icarus-checked (`test_process_control.py::test_finish_completes_its_time_step`, `test_ivtest_gold_findings.py`). vm, vm-fast and compiled ended the time step at `$finish`: the step's other events never ran (a process waking then, its `$monitor` line; a `$finish` at t=0 also skipped the other `initial` blocks). Now a `$finish` stops only its own process, the step completes (events, delta cycles, NBAs, `$monitor`) and the queue is cleared after it (`_finish_requested`, `CoroutineMixin`), as reference and Icarus do (ivtest pr243). An `always @(posedge clk)` block with a delay in its body repeated after the delay instead of waiting for the next edge, on every engine (vm and compiled from time 0): every engine's coroutine now runs `@(list) body` (`event_queue.timed_always_body`; ivtest mem1). An explicit level list (`@(a or b)`, classed `COMBINATIONAL`) was taken for `@*` on every engine, so the block woke on what its body read (`always @(w) k = 7;` never ran, `@(sel) y = a;` woke on `a`). And reference ended a `$write` line in progress at the end of each `run()` and whenever `display_output` was read, so the next `$write` began a new entry (a blank line in the joined output): the line now stays open (`WRITE_MARK`), as on vm. Open: a timed `@*` body (known_issues.md).
  - (2026-11-27, the corpus run after the fixes above) What the level-list fix exposed, Icarus-checked on all four engines (`test_ivtest_gold_findings.py`): every `event` declaration was dropped from the model (the list's names are tokens, not `event_identifier` trees), and `@ e` without parentheses was read as `@*`; vm's first `-> e` toggled x to x (now `!(e === 1)`, as reference); compiled never synced a coroutine's `-> e` back (`_walk_for_idents` skipped the string target) and refused `->` in a compiled block (now a reference coroutine); vm woke `@(e)` twice for an `always_comb`'s t=0 trigger (`_fire_initial_edges` re-ran what `_bootstrap_combos` had run; ivtest br_gh508a, event_list, sv-tests 9.4.2). A plain `case` never matched an x/z item and reference took a `default` placed before the matching item (always3.1.6D). `@(posedge a or negedge a)` woke on the negedges only on every engine (`event_queue.add_edge` merges them into `"edge"`). vm-fast lost a wide NBA run from Python (the start-up passes: `execute_procs` reset the wide count per program, `apply_nbas` skipped the wide buffers; `_interp_fast` needs a rebuild). Open: compiled runs a combinational block twice per change (known_issues.md), pr540c's sibling-branch `disable`.
  - (2026-11-27, the next corpus run) Events outside the top module's own scope, Icarus-checked on all four engines (`test_ivtest_gold_findings.py`). `event e;` in a block, task or function was dropped by the parser (`_extract_block_events`). The renaming passes left a `->` target (a string, not an Identifier) alone: flattening (`_rename_event_trigger`, so `-> e` in an instance triggered a nonexistent top-level `e`), task and block local hoisting. `-> u.e` lost its path at parse time. An absolute `top.x` from an instance resolved only on reference (`_resolve_top_references`; also `top.w = ...` on compiled; ivtest pr572/pr572b). A named block's locals were hoisted after `lower_fork_join` had moved its branches out, so a branch's `@r` of a block-local `r` never woke on any engine (`materialize_process_locals` now runs first). Reference compared a waiting `@r` with the time step's start, not with `r` when it armed, so `r = 0; go = 1;` then `wait (go); @r` woke at once (now as `CoroutineMixin` does). ivtest automatic_task now agrees on every engine with the static-storage output (known_issues.md).
  - (2026-11-27, the full run after that) Resolving `top.x` let an instance's `top.pass = 0` land, which exposed three silent bugs. An instance's declaration initializer was copied unprefixed (`reg [7:0] a = A;` read an undeclared `A`: x on every engine; `_create_prefixed_signals`). A constant concatenation with a replication part (`{4'b1000, {wid{1'b0}}}`) was x (`_const_concat_part_width`). vm, vm-fast and compiled read a parameter in an initializer at 32 bits (`evaluate_constant`; ivtest pr3409749). Still open (known_issues.md): continuous-assignment delays (pr2728032), `` `unconnected_drive `` (uncon_drive).
  - (2026-11-28) compiled ran a combinational always block twice per change when an input was marked earlier in the same delta iteration (by the seq/NBA phase or a lower rank): both delta engines fire on `trigger[s] or dbit[s]`, and the mark fired it again as the next iteration's trigger. Harmless for pure logic, a second `$display` or `n = n + 1` otherwise (ivtest pr2951657, pr2355304b, pr2580730, time7). Every mark now gets a `mark_seq` stamp (`dseq[sid]`), and each block runs through `combo_gate_N`, which runs it only if an input was marked after it last finished (`combo_ran[N]`; a boot sets it to -1). Its own writes don't wake it, as a process isn't waiting while its body runs. The double run had hidden three wake-up gaps, which the full run after the fix exposed (ivtest pr1792108; `test_ivtest_gold_findings.py`, 70-bit values, scan and queue). An `@*` block's own NBA targets were left out of its sensitivity along with its blocking ones, though an NBA lands after the block suspends (`_collect_stmt_writes_targets(blocking_only=True)`). A task call's input arguments were taken for written (`always_comb tk(d, y);` lost `d`). The queue engine's end-of-iteration exit ignored `nba_pending`, so a block whose only write was an NBA never committed it.
  - (2026-11-28) A continuous-assignment delay was dropped by the parser, so `assign #(200) y = a;` and `wire #4 w = a;` changed at once on every engine (ivtest pr2728032). `ContinuousAssign.delay` keeps the one to three values, and `lower_assign_delays` (after flattening, so an instance's delay names are prefixed) turns each delayed assign into `assign y = out`, a copy of the RHS, a scheduler that takes the delay the new value selects and replaces the pending update (inertial: a shorter pulse is filtered out), and a waiter that applies it at its time, sleeping at most the smallest positive delay at once so it never wakes late. Scalars select as gates do (7.14); vectors by 6.1.3, where Icarus differs (known_issues.md). `min:typ:max` took the minimum everywhere (procedural delays, parameters); it is the typical value now (`_mintypmax_typical`). Open: a net delay with no declaration assignment, gate primitives (not simulated at all), a scalar change to x takes the turn-off delay (x/z encoding).
  - (2026-11-29) Triage of the ivtest files failing their gold check on every engine alike (193; known_issues.md lists the families). Fixed, Icarus-checked on all four engines (`test_ivtest_gold_findings.py::test_constant_functions_ranged_parameters_and_casts`): a concatenation in a constant function read x, since its ports' and locals' widths were unknown (`_const_function_widths`, `$width:`); a bit, range or concatenation target in one was skipped and `f = l + r` kept its carry (`_const_store`); a string literal stored into a vector, or a select of a string parameter, read x (`_const_string_bits`). A parameter whose range is not `[w-1:0]` (`[4:1]`, `[0:3]`) was selected as if it were: at run time (`lower_ascending_ranges` now covers ranged parameters and parameter values) and in constant expressions (`$left:`/`$right:`, `_const_position`). `size'(e)`/`t'(e)` with a parameter or type name was parsed as `e` (now a WidthCast; a type name takes its `$bits`, an unknown one keeps the old reading). `>>>`/`<<<` were missing from the constant operators. vm, vm-fast and compiled read every user function call as unsigned in a block run on the reference executor (a timed `initial`): its context had no functions, so a signed function's or signed cast's result zero-extended. ivtest now passing: constfunc3, constfunc5, constfunc14, function8, function9, pr3054101a/b/d/e, pr2835632a/b, size_cast3, size_cast4, sv_cast_integer2, pr2722330a/b, and also pr487 and pr564 (18 files).
  - (2026-11-29) `assign`/`force` of a bit, range or part select (`assign bus[0] = 1;`, `force q[3:2] = e;`) ran once as a blocking assignment on every engine, so the next write of the variable overwrote the bits, and `force n[0] = e;` of a driven net did nothing (ivtest assign_deassign_pv, force_release_reg_pv, pr1832097b, pr529). `lower_procedural_assign` now makes each constant select of a variable a target of its own: other writes still happen and are followed by re-applying the active selects (a nonblocking write wakes a re-applying `always @*`); a forced select of a driven net merges the holder's bits into the driver (`_select_span`: offset and ascending ranges). Icarus-checked on all four engines with a 70-bit variable (`test_ivtest_gold_findings.py::test_assign_and_force_of_a_select`). Open: force2 (a net read in the same step as its change, known_issues.md), a select with a variable index.
  - (2026-12-03) A batch from the every-engine triage list, Icarus-checked on all four engines (`test_ivtest_gold_findings.py`). An unsized based literal was cut to 32 bits (`'d17179869184` read 0; big_int): `semantics.literal_width` sizes it as Icarus does (digit bits for `'h`/`'o`/`'b`, bit length for `'d`, a sign-guard bit for a plain decimal) for every engine and `Value.from_verilog`. A signed `/`/`%` ignored an unsigned context on reference and vm (`we ? -$signed(c) / 8'sd2 : 8'd1` was -1, not 126; br919), which led to signed division over 64 bits being wrong everywhere: reference and vm divided in floating point, vm-fast's `OP_SDIV` read the empty narrow fields of wide operands (SIGFPE; `_wide_sdivmod_py`, `_interp_fast` needs a rebuild) and compiled divided unsigned (`wide_sdivmod`). Keyword casts (`byte'(e)`, `int'(e)`, ..., `time'(e)`) were dropped (sv_cast_integer). A constant function's local array made it read x (constfunc15, `_const_array_bounds`); with it, a declaration range calling a function (`reg [f(3)-1:0] v`) was 1 bit wide in a module that isn't flattened (the top module's ranges that call a function are now resolved at elaboration, `_resolve_parameterized_widths(only_calls=True)`; its other ranges stay with the engines, as the elaboration evaluator reads a real parameter as an integer). A delayed nonblocking assignment to a real waited out its delay like a blocking one, a real array word took integer bits, and an x `repeat` count never assigned (nb_delay, real_array_nb). The full run after it found that vm, vm-fast and compiled applied a coroutine's NBAs as soon as it suspended, so a process waking later in the same step saw them (`#2 b <= 9;` beside another block's `#2 $display(b)` printed 9; array_lval_select6 went from agree to mismatch): `CoroutineMixin` now holds them while the step's events run (`_coro_hold_nba`/`_coro_commit_held_nba`). Open: the constant evaluator's missing x and signedness (constfunc15's x cases, size_cast5), an infinite or NaN real converted to a vector (cast_int), fractional delays (real_array_nb, array_lval_select6).
  - (2026-12-04) Package-qualified calls and casts, and the compilation-unit scope, none of which parsed (`test_ivtest_gold_findings.py`, Icarus-checked on all four engines but the task call, which Icarus rejects). `pk::f(x)` and `pk::t(x);` (`scoped_function_identifier`/`scoped_task_identifier`) copy the package's subprogram in, with the package parameters, typedefs and subprograms it uses unqualified, and call it by its plain name (`_resolve_qualified_subprograms`); `pk::t'(e)` copies the typedef in (`_copy_package_typedef`, its width's parameters too). A cast to a typedef takes the typedef's signedness (`semantics.typedef_signed`: `nib_t'(4'hc)` of a `logic signed [3:0]` type is -4; it took the operand's, also for `%d` before the cast is lowered, through `expr_signed`). Parameters, typedefs, functions, tasks and imports outside every module are the implicit package `$unit` (`model.package.UNIT_PACKAGE`), which every module imports and the emitter writes back at the top level; `Design.merge` joins each file's.
  - (2026-12-05) `i++`/`--i` and parenthesized assignments (`b = (a += 1)`, IEEE 1800 11.3.6) as expressions, which did not parse (`test_ivtest_gold_findings.py`; the increments Icarus-checked on all four engines, the assignments by hand: Icarus 14 rejects them). They are `AssignExpr` nodes; `sim.expr_assign.lower_expression_assignments` splits `lhs = t++` and `lhs = (t op= v)` into statements (any scope), evaluates a side effect in a target's index once (`x[i++] += 2`; `BlockingAssign.op` keeps it unexpanded for the emitter), and makes every other one a call of a generated function that makes the assignment, so `&&`/`?:` short-circuit as before. Icarus's order: the right-hand side before the target's index (`m[p++] = p` writes the old `p`; `x[i] <= i++` indexes with the new `i`). Open: one reading a task/function/block local outside a statement's right-hand side or index (`while (n-- > 0)` with a local `n`) raises ValueError.
  - (2026-12-05) Interfaces in simulation, and interface ports, none of which worked (`test_ivtest_gold_findings.py`; Icarus-checked on all four engines for what Icarus 14 accepts, and ivtest `sv_interface`, which isn't in its regression lists, passes). An interface kept only declarations and continuous assigns (an `always` block in one raised; its header ports were dropped): `Interface` is now a `Module` subclass with `modports`, built and emitted as a module. An interface port (`bus.src b`, `interface b`; `interface_port_declaration`, ANSI headers only) is a `Port` with `interface_name`/`modport_name`. `sim.interfaces.lower_interfaces` adds each interface as a module, so its instances flatten (`inf.req`), and makes each interface port a port per signal it reaches (direction from the modport, or output when the module or an instance it passes the port to assigns it), connected per signal to the interface instance (`.b(x)`, `.b(x.modport)`, positional, `.*`) or the parent's own interface port; the interface's parameters come along as `<port>__<p>` so widths follow overrides. Found on the way: an output port connected to another instance's signal (`.o(inf.req)`) stayed hierarchical after flattening and compiled never drove it (`_resolve_top_references` now makes it the flat name). Open: arrays of interfaces, and calling an interface's task or function through a port (both raise).
  - (2026-12-05) Logical implication and equivalence (`a -> b`, `a <-> b`, IEEE 1800 11.4.7), which did not parse (ivtest l_equiv, l_equiv_ca, l_equiv_const; `test_ivtest_gold_findings.py`, Icarus-checked on all four engines with 70-bit operands). `implication_expression`/`constant_implication_expression` sit below `?:` and group right; `?:`'s false branch is no implication (`conditional_else`), so `a ? b : c -> d` is `(a ? b : c) -> d`. They stay `BinaryOp`s (the emitter parenthesizes by that grouping; `to_dsl` writes `lor(lnot(a), b)` and `lnot(a) == lnot(b)`); `sim.implication.lower_logical_implications` rewrites them to `!a || b` and `!a == !b` first in the per-module passes. Found on the way, in the elaboration constant evaluator: an x or z literal was taken for a string, so `parameter P = 1'bx` read 8'h78, its ASCII, and `16'b01xx...` the ASCII of its digits (ivtest pr2801134 agreed only because every engine read the same garbage). Such a parameter now has no integer value; `elaborate.x_parameter_values` evaluates it 4-state at its width and every engine registers it (compiled as an initialized variable, since `_param_init` holds 2-state constants). And `$signed`/`$unsigned` were missing, so every parameter holding one was x. One whose 4-state value is defined (`1 || 1'bx`) is an ordinary integer parameter, and one using an x-valued parameter is evaluated the same way. Still open: a parameter `'x` is 32 bits (Icarus: 1), a partly-x constant function result (constfunc15's `8'h5x`) and a size cast's signedness in a constant function (size_cast5).
  - (2026-12-06) Real nets and nets of an integer atom type (`wire real r;`, `wire real a [1:0];`, `input wire real i`, `wire int n;`; IEEE 1800 6.7.1), which did not parse (about 30 ivtest files; `test_ivtest_gold_findings.py`, Icarus-checked on all four engines). `Net.data_type` holds the type, the emitter writes it back, and `lower_reals` makes a real net a 64-bit net like a real variable (`output wire real o` stays a net). Found on the way, on every engine or one: a delayed continuous assignment to a real (`assign #2 r = a * b;`) made 1-bit copies, so it read 0 or 1 (`lower_assign_delays` now makes them real; real_pulse_clean, pr1880003); compiled had no form for a real converted into a destination over 64 bits (`wire [69:0] w = r;`, the wide Python path now takes `$__vf_real`) and never built a `$stime` in a `$display` of an always block (an unsuffixed 32-bit mask Cython read as a Python int); `$clog2` was of the signed or truncated argument: vm-fast read 32'h8237ca94 as a negative C int, compiled cut every argument to 32 bits, reference and the constant evaluator gave 0 for a negative one (now the unsigned value at its width, every word of a wide one: `_clog2_words`; `_interp_fast` needs a rebuild); compiled reran a continuous assignment that reads nothing but a time or random system function on every delta loop, so `assign #1 rtm = $realtime;` scheduled the next step forever (now at the first boot only, as reference/vm and Icarus: `_boot_only_conts`; delayed_sfunc), and refused to build a write to an upward reference with nothing above it (`top.pass = 0` in a module simulated as the top), which the other engines ignore (now dropped; pr2976242, pr2728032, pr2688910 modules). ivtest newly passing on every engine: br_gh456, br_gh556, ca_time_real, cast_real_signed/unsigned, pr1864110a/b/c, pr1864115, pr1873372, pr1880003, pr1898293, pr2123158, pr2453002b, pr2456943, pr2806474, pr2976242, real_array, real_pulse_clean, real_pwr_in_ca, real_wire_array, tern8 (22). Open: `reg real` (pr1861212c, not standard), fractional delays and a real delay value (pr2976242b, ca_var_delay), `$sscanf` `%d` into a realtime (pr2715748), a net-declaration assignment read in the step its source changes (real_wire_force_rel, as for vector nets), a real `%` (real_mod_in_ca), `$clog2` of a real or infinite argument and of `-(2**31)` (clog2), the specify path delay and `$realtime`'s `%t`-like display of delayed_sfunc, and `assign w = $random;`, which differs on every engine.
  - (2026-12-06) `final` blocks (IEEE 1800 9.2.3), which did not parse except as `final a = 1;`, a declaration of `a` of a type `final` (ivtest final, final2, br_gh443; sv-tests 9.2.3 and eleven 21.3 file-I/O tests that close their file in one, of which fmonitor and fread now stop at unsupported `$fmonitor*` and `$fread`; `test_ivtest_gold_findings.py`, Icarus-checked on all four engines). `FinalBlock` subclasses `InitialBlock` and stays in `Module.initial_blocks`, so every lowering pass treats its body; the simulator removes them before the engines (`take_final_blocks`, in Icarus's order: an instance's before its parent's) and runs them when `run()`/`run_step()` ends on `$finish` or an empty queue, through each scheduler's `run_final_blocks` (the reference executor; vm and compiled sync in and out). A `$finish` in one skips the rest; `to_dsl` reports them unsupported. Found on the way: `%m` in a void function (or one with output ports) named its internal task (`top.fnc__vf_out`; now `top.fnc`, as Icarus).
  - (2026-12-06) Lifetimes (IEEE 1800 6.21): `module automatic`/`static`, `function static`, `task static`, and `static`/`automatic` on a block or subprogram local, none of which parsed (ivtest func_init_var1-3, task_init_var1-3, sv_var_init2; sv-tests 13.3.1, 13.4.2; `test_ivtest_gold_findings.py`, Icarus-checked on all four engines). Every subprogram local's initializer was a statement at the top of the body, so a static local was reset on every call (`task static t; int a = 0; a++;` always counted 1). Now an initialized local that is static (written so, or with no lifetime in a static subprogram, as Icarus) keeps its initializer, set once at time 0 (`local_initializer_statements`); `resolve_subprogram_lifetimes` makes a `module automatic`'s subprograms automatic; `materialize_process_locals` gives a static block local's initializer to its module variable (it ran on entering the block, so sv_var_init2's `always @(sub.i)` fired) and moves a function's static locals to module variables, which constant evaluation still initializes afresh per call (`localparam a = f(2), b = f(3);` don't share). Found on the way: a localparam set from an integer function's call was unsigned (`resolve_parameter_signedness` didn't know function signedness; `%d` padded it to 10). That made compiled read a localparam it couldn't resolve differently from the other engines (ivtest cfunc_assign_op_mixed): a constant function doing real arithmetic (`x += 2.0`) reached constant evaluation as sim/reals.py's `$__vf_real` calls, which it rejected; `_eval_const_expr` now folds them. Open: a `real` localparam set by a function call still stops `lower_reals` ("real parameter ... with a non-constant value": ivtest constfunc4/6/7, cfunc_assign_op_real, implicit_cast9; constfunc12/13 are `case` on a real); `x /= 2.0` on an integer rounds 2.5 to 3, Icarus gives 2 (it casts a compound assignment's right side to the left's type). An uninitialized local of a static function keeps its value between calls on vm/vm-fast (as Icarus) but reads x again on reference and compiled.
  - (2026-12-07) Anonymous types as locals and members: `struct packed {...} s;`/`enum {...} e;` as a block, task or function local, an anonymous struct/union/enum as a struct or union member (ivtest sv_union1, sv_union1b, sv_union4b, br_gh527), and a member list `logic [3:0] hi, lo;` (sv-tests typedef_test_7) didn't parse. A local's type stays on it (`Variable.anonymous_type`) and a member's on it (`StructField.anonymous_type`); both are added to their module's/interface's/package's typedefs, marked `inline`, under unique invented names (`hoist_local_anonymous_types`, `add_inline_member_types`), so the existing layout code handles them; the emitter and formatter print them where declared (`test_anonymous_types_and_wildcard_ports.py`, Icarus-checked on all four engines and after a round trip). Found on the way, on every engine: a struct-typed local's member select (`s.hi`) in an `initial`/`always` block, a task or a static function read x, named typedef or not -- the local was renamed when it became a module variable, its member selects weren't (`rename_local`); `$bits` of a union type was 1, of an enum typedef without a range unset, and of a struct counted an `int` member as 1 bit and a `logic [1:0][3:0]` member as 4 (`_field_bits`). Still open: an anonymous type as a package variable, an unpacked-dimension member (`int a, b[4];`), and the replication pattern `'{3{1}}` (sv-tests 5.10-structure-replication now stops there).
  - (2026-12-07) Scope and readable errors. Most remaining corpus parse failures are verification code (classes 148, dynamic arrays 59, program blocks 52, queues 33, interface classes 20, randsequence 12...) that none of the real IP in `examples/` uses, so they are out of scope (as `notes/support_matrix.md` already said) and now get a readable error instead of support: `VerilogSyntaxError` (`syntax_errors.py`) replaces Lark's message and terminal names with `file:line:col: error:`, the source line with a caret and notes. A failure in an unsupported construct (`UNSUPPORTED_CONSTRUCTS`) is named and located at the construct ("classes are not supported (IEEE 1800-2017 8)"); any other failure says what was found and, when short, what was expected in source terms, with hints for a missing `;` and an undefined macro. Of the 578 corpus parse failures, 366 now name their construct. The CLI prints it without a traceback (exit 1; `--json` adds file/line/column), the language server shows it as a diagnostic and no longer fails the whole workspace on one bad file (`parse_files(source_errors=)`), and corpus baselines record the path-free `summary`. Found with it, all silent: `preprocess` keeps a `LineMap` (an `include, a multi-line macro or a backslash-continued `define shifted every later line), now used for error locations and every model location (the known issue "source locations of preprocessed files"; `ibex_csr.sv`'s `always_ff` on line 28 was reported at 34); a continued `define dropped lines; and macro arguments were substituted with `str.replace`, so `` `define DECL(n) int n[]; `` gave `idt d[];`, `` `define F(a, ab) a+ab `` gave `1+1b`, and arguments were replaced inside string literals. Substitution is now one pass over whole identifiers that skips strings, with ``` `` ``` token pasting, `` `" `` stringification and default arguments (IEEE 1800-2017 22.5.1); as in Icarus, an argument's macros expand before it is substituted and ``` `` ``` ends a macro name (`` `PREFIX``_```SUFFIX ``). Corpus: ivtest macsub, pr2224845, sv_macro, sv_macro3a/3b, br977, br979, br_gh366, br_gh374, br_gh72a/b, pr2745281 and sv-tests 22.5.1 define-expansion_1-5 and _26 now agree with Icarus on all four engines. Still open and worth doing for RTL (from the remaining generic failures): concurrent assertions (parse and ignore; done 2026-12-08), escaped quotes in strings (`"\""` fails to lex: about 15 ivtest files), `unique if`/`priority if`, `wire logic [3:0] x`/`wire struct packed {...}`/typed nets, `'{3{1}}`, `parameter type` (all done 2026-12-08, second entry).
  - (2026-12-08) Assertions, parsed and kept. Real RTL carries assertions next to the logic (lowRISC's `prim_assert` macros in ibex: `assert property (@(posedge clk) disable iff (rst) a |-> b) else $error(...)`); veriforge only parsed ibex because `examples/ibex/rtl/prim_assert.sv` is an empty stub. Immediate assertions are modeled and simulated: `[label:] assert|assume|cover [#0|final] (e) [pass] [else fail]` is an `ImmediateAssertion` (an `IfStatement`, so every pass handles it), lowered to a plain if with a bare `$error` as the default fail action (Icarus' report); a deferred one written as a module item runs as an `always_comb`. Concurrent assertions, `property`/`sequence` declarations and `default disable iff` are parsed by a permissive grammar (operands joined by `|->`, `|=>`, `##[a:b]`, `[*n]`/`[->n]`/`[=n]`, `and`/`or`/`not`/`until`/`throughout`/`s_eventually`..., no precedence) and kept as their source text (`AssertionItem`, `ProceduralAssertion`), written back as is and not checked in simulation (logged at info level); lint counts what they name as read. Before, `assert (e);` only parsed as a call of a task named `assert` (at module level, `initial assert (e);` parsed as a module instance named `assert` of a module named `initial`), and an assertion with an `else` did not parse. Found with it: the preprocessor did not run a directive that a macro's expansion put at the start of a line (`` `ifdef UVM `` inside lowRISC's `` `ASSERT_ERROR ``); it now preprocesses such an expansion again (IEEE 1800-2017 22.5.1), and a directive left in the text is reported as one ("compiler directive `ifdef was not processed", not "undefined macro"). With lowRISC's real `prim_assert` (vendored in a scratch copy) and no `SYNTHESIS` define, all 20 ibex RTL files parse (66 module-level assertion items) and the ibex simulation tests give the same results on all four engines (the one difference: ibex's own `ifndef SYNTHESIS` "Illegal instruction" `$display`, which then prints, as it should). Corpus: ivtest sv_immediate_assert/assume and sv-tests 16.2 (assert/assume/cover, `#0`, `final`), 16.7, 16.9 (repetition), 16.12, 16.14, 16.15, 9.4.2.4, and (from the directive fix) ivtest br_gh105b, br1027d/f, pr1682887 and sv-tests 6.13 void now agree with Icarus on all four engines; full run: ivtest 1987 agree, sv-tests 468 agree, no regressions. A label in front of anything but an assertion (`name: begin`, a statement label) now fails with "expected 'assert', ..." and a note that statement labels are not supported. Out of scope and still rejected: properties with local variables (`int x;`, `(a, x = in)`), `checker`, clocking blocks, evaluating any concurrent assertion.
  - (2026-12-08) Small RTL gaps, and what they exposed. String escapes: the lexer's string was `/"[^"]*"/`, so `"a\"b"` ended at the escaped quote (pr3098439*, string7/9, sv_macro2, test_width, swrite, simparam, def_nettype...); escapes are now decoded once at parse (`decode_string_escapes`, IEEE 1800-2017 5.9.1: `\n \t \\ \" \v \f \a`, octal, `\x`, backslash-newline, any other escaped character is itself, as in Icarus) and `StringLiteral.value` holds the characters: before, `"\n"` as a value was backslash and n (23662), `\101`/`\"`/`\a` printed as written, and only `$display` formats decoded `\n`/`\t`/`\\` -- separately in each engine, the compiled one dropping the backslash of any other escape. Statement labels: `name: begin`/`name: fork` name the block (9.3.5; sv-tests 9.3.5 agree); a label on another statement is a readable error with a note. `unique`/`unique0`/`priority` on case and if are kept (`qualifier`; the case's used to be dropped, so the emitters wrote a plain `case`) and simulated as Icarus does: a `unique`/`priority` statement that takes no branch prints `WARNING: file:line: value is unhandled for priority or unique case statement` (`lower_unique_priority`; `unique0` and overlaps report nothing, as in Icarus; Icarus does not parse `unique if`, which follows the same rule here). Severity tasks now print Icarus' second line, `       Time: t  Scope: top.blk` (fatal_et_al, sv_immediate_assert/assume golds); found with it: the display-task name check used `rstrip("hbo")` for `$displayh`, which made `$info` `$inf`, so `%m` in `$info` was never replaced. Typed nets: `wire logic [3:0] x` is a net, `wire s_t w = e`/`wire struct packed {...} w` a variable of the type plus a continuous assign. `'{n{a, b}}` keeps n (`AssignmentPattern.replication`) and is expanded after flattening with the instance's parameters (taxi's `'{S_COUNT{'0}}`); found with it: the emitter dropped every unpacked array's initializer pattern (`logic [7:0] a [2] = '{1, 2};` lost its value). `parameter type T = logic [3:0]` and overrides `.T(logic [69:0])`/`.T(int)`: a built-in type value left T unresolved (ports one bit wide, reading 0); each instance's T is now an alias of a typedef named after the evaluated type (`__vf_logic_69_0`), as a typedef-name override already was; found with it: `typedef int t;` was 1 bit wide in simulation (`$bits(t)` 1), `$bits(int)` was 1, `typedef time t;` did not parse and a `time` typedef counted as signed. Not changed, already documented as an Icarus difference (known_issues "Start-up"): Icarus wakes an `always @*` reading a constant-driven wire at t=0. The full run (full26) found one regression of the type-parameter change, fixed: the default's typedef stayed when the parameter was overridden with a typedef of its own name (PULP's `.payload_t(payload_t)`: the struct was 1 bit wide; 111 PULP AXI/stream tests; `test_same_named_typedef_passed_on`). Corpus against the last commit: ivtest 1987 -> 2024 agree (parse errors 237 -> 207), sv-tests 468 -> 477 (310 -> 301), none worse. Open: br_gh307 now parses and its engines disagree: a variable (or typed net) driven whole by a port and in part by an `assign` reads the merged value on vm/vm-fast (Icarus' 10) and the port's on reference/compiled (1x; the standard's, since `output two_bits b` is a variable); the same split was there for `two_bits dst;`. And, with `wire [1:0] dst` instead, compiled gives xx where the others give x0.
  - (2026-12-09) More small RTL gaps. Typedefs: an alias of another typedef with packed and unpacked ranges (`typedef word_t [1:0] dword_t;`, `typedef logic [7:0] mem_t [4];`) did not parse, and a multi-range typedef (`typedef logic [1:0][3:0] t;`) was 2 bits wide; `TypedefDecl` now keeps `dimensions`/`unpacked_dimensions` and `expand_typedef_aliases` rewrites every use as the underlying type before simulation (variables, ports, subprogram ports, struct members), so `$bits`, selects and ports agree; struct members of a packed typedef array type (`e_t [2:0] list;`) and member paths with an index in the middle (`r.list[i].hi`) are lowered to part-selects. Found with it: the emitter wrote a typedef-typed variable's or port's packed ranges as unpacked. `==?`/`!=?` did not parse; they are a generated bitwise function (`lower_wildcard_equality`), folded for two literals; found with it: `inside` compared a value with x/z by `==` (now `==?`, IEEE 11.4.13). Enums: name ranges (`S[3]`, `T[5:4] = v`), a member with an x/z value (references lost the x: now inlined as the literal), `enum byte unsigned` (was signed) and an enum whose base is a typedef's name (`enum num_t {...}`; did not parse). Keywordless parameter ports (`#(W = 8, int D = 4, type T = logic)`; one after a `localparam` is a localparam), forward typedefs (`typedef struct s_t;`), stray `;` (`end;`, `endmodule;`, a null statement in a function, an attributed one), `macromodule`, `$` in identifiers (`_$Finv5`, `y$D_IN`: `SIMPLE_IDENTIFIER` was `CNAME`), `@(edge e)` (as `posedge e or negedge e`), an untyped first task/function port (`task t(a, b)`; only first, as `input [7:0] a, b` keeps b in a's declaration), `input wire t_var x`. Found with them, in every engine: an old-style task/function port redeclared as a reg (`input l; reg [4:0] l;`) was shadowed by a local of that name, so reference/compiled read x and vm/vm-fast one bit (pr1841300, pr1960619; a task's output read `0X`); the local now gives the port its type. And in the compiled engine's native code (a task called from `initial`, pr1650842), `$write("PASSED\n")` was split at its own newline into separate output entries, unlike the other engines (one entry per `$display`, `$write` text joining it); `$display` now ends its entry with a separator byte. Full run (full27) against the last commit: ivtest 2024 -> 2054 agree (parse errors 207 -> 180), sv-tests 477 -> 499 (301 -> 279), none worse. Corpus: ivtest br_gh411, extra_semicolon, enum_ports, pr1650842, pr1698499, pr1841300, pr1960619, br1027a, pr3534333, edge, struct_packed_array, gh161a, wild_cmp_*, br_gh478, enum_* now agree with Icarus on all four engines. Not done (Icarus extensions, not IEEE): binary `~&`/`~|`, `wire bit` (a net must be 4-state), `reg real`, `bar #345 u()`. Still open from the same list: time literals (`#5ns`), `@(posedge clk iff en)`, interface parameters (`s_axis.DATA_W`, taxi).
  - (2026-12-10) Nets with several drivers. No engine resolved drivers: each continuous assignment wrote its target bits when it ran, so the last one won, by source and event order, and the engines disagreed (br_gh307: a child's partly driven output port plus the parent's `assign` of the same wire, 1x on reference/compiled, 10 on vm). `sim/net_drivers.py` (`resolve_net_drivers`, after `flatten_unpacked_arrays`) rewrites every multiply driven bit into ordinary assignments on all four engines: one driver: its value; several: the agreed value or x (`wand`/`wor`: AND/OR); none: x (`tri0`/`tri1`: 0/1). `Value` has no z of its own, so a driver's z comes from the source: literal z digits, `c ? e : 'z`, a bit read from a net nothing drives (transitively), and an unknown bit of a driver that reads variables only (a test bench's `reg drv = 'z; assign bus = drv;`). An `inout` connection is an alias, also of different widths (br_gh127b: the extra bits unconnected). Static conflicts (two always-on drivers) are `Simulator.driver_conflicts`, logged as warnings. The lint's MULTI_DRIVEN (counted drivers per signal, so `assign w[0]=a; assign w[1]=b;` was flagged and a child port never seen) is now bit by bit and through child output ports (`analysis/multi_driver.py`), shown by the LSP at the conflicting driver. Found with it: a child's struct-typed output port connected to a plain `wire [1:0]` lost its member writes (its layout came only from the parent's signal), and SV `'z`/`'x` filled only 32 bits of a wider target (compiled initializers too). Full run (full29) against the last commit: ivtest 2054 -> 2074 agree, none worse; sv-tests unchanged. Corpus: br_gh127c/e/f, br_gh307, delay, drive_strength2, inout4, pr1444055, pr1645277, pr1657307, pr1661640, pr2219441(b), pr3571573, pullupdown, sdw_instmod1, sv-constants, tri2, vector, vvp_scalar_value now agree with Icarus on all four engines.
  - (2026-12-10) Interface parameters and arrays, for the taxi interface sources (5 of 25 failed). An interface's parameter through its port (`localparam W = s_axis.DATA_W;`, `s_axis[0].KEEP_EN`) did not parse in a constant expression (`constant_hierarchical_identifier`) and is now the `<port>__<p>` parameter `lower_interfaces` already made. `$fatal`/`$error`/`$warning`/`$info` as a module or generate item (IEEE 1800-2017 20.11, taxi's parameter checks) did not parse: an `ElaborationTask`, run by `elaborate_generates` when reached (`$fatal`/`$error` raise `ElaborationError` with the formatted message). An array of interface ports (`taxi_axis_if.snk s_axis[S_COUNT]`) raised: each signal's port takes the array's unpacked dimension and `s[i].d` selects from it; an array of interface instances (`bus a[3] ()`, an interface of signals alone) becomes an unpacked array per signal, connected whole or by element (`.o(a[2])`). Also did not parse: a cast sized by an expression (`(CL_DEPTH+1)'(x)`, `cast_size`; the emitter now parenthesizes it), a modport list carrying its direction (`modport src(output d, v)`), and an instance array by size (`u[N]`). `test_ivtest_gold_findings.py` (Verilator-checked on all four engines with 70-bit data; Icarus 14 rejects modport ports), and taxi_axis_register, taxi_axis_broadcast and taxi_axis_async_fifo match Verilator 5.050 on all four engines in scratch testbenches. Found, not fixed (known_issues.md): module instance arrays are not expanded in simulation, and `%t` ignores the time precision.
  - (2026-12-11) Module instance arrays (IEEE 1364-2005 12.1.2), which flattened as one instance on every engine, so `inv u[1:0] (.a(a), .y(y))` gave the wrong `y` silently (found while checking the taxi interface arrays). `expand_instance_array` makes the instances `u[i]` while flattening: a connection as wide as its port goes to every element, one N times as wide is split (leftmost bits to the leftmost index: a select of a signal, slices of a concatenation's parts, or `W'(e >> lo)` of a value), an unpacked array of N elements goes element by element, and any other width raises. `test_ivtest_gold_findings.py::test_module_instance_arrays`, Verilator-checked on all four engines with 70-bit ports (Icarus 14 agrees except that it leaves unpacked-array connections undriven).
  - (2026-12-11) Conditional events, `@(posedge clk iff en)` (IEEE 1800-2017 9.4.2.3), which did not parse: `SensitivityEdge.condition`, emitted as `iff`, and `lower_event_conditions` before any engine (one event: `if (c)` around an always body, `@(e); while (!c) @(e);` as a statement; several: a hidden pulse register per conditional event, set by `always @(e) if (c)` and cleared by the woken process, so `always_ff @(posedge clk iff en or negedge rst)` stays a clocked block). Found on the way, on every engine: an always block whose list mixed an edge with a level or named event (`always @(posedge clk or d)`, `always @(e or negedge rst)`) ignored the levels, the schedulers running a block with an edge as clocked (`lower_mixed_sensitivity`: `always begin @(list) body end`). `test_ivtest_gold_findings.py::test_event_conditions` (Verilator-checked with 70-bit values; Verilator 5.050 ignores `iff` on a level event, so that column is checked against the standard) and `test_mixed_edge_and_level_sensitivity` (Icarus-checked).
  - (2026-12-11) Time units (IEEE 1364-2005 19.8, IEEE 1800-2017 3.14), which no engine modeled: the preprocessor dropped `` `timescale ``, every engine ran in raw delay units (`#12.5` rounded to 13), `#5ns` did not parse, and `%t` printed raw units where Icarus prints the finest precision (found in the taxi async FIFO check). Each module now records its `` `timescale ``/`timeunit` (carried across files in compile order, `` `resetall `` back to 1s / 1s), the emitter writes them back, time literals parse (`TimeLiteral`), and `lower_timescales` rewrites each module in ticks of the design's finest precision before flattening (delays rounded to the module's precision, `$time` rounded to whole units, `$realtime` in units, `%t` in ticks). The Python API stays in the top module's unit (`TimeScale.api_scale`); VCDs are labeled with the tick. `tests/test_sim/test_timescale.py`, Icarus-checked on all four engines with three timescales in one design and 70-bit values.

## Follow-ups found along the way

- Open: source locations of preprocessed files count preprocessed lines,
  so an `` `include `` shifts them (known_issues.md).
- Done 2026-11-21: reference and vm grew without bound on `serv_rf_ram`'s
  selects, and `localparam` in a parameter port list did not parse (both above).
- Reducer ideas not done yet: inline one instance (flatten), narrow
  widths and parameter values, test candidates in parallel.
- Locator ideas: walking through memories by address (it walks by array
  name), and through function and task bodies called from a process
  (their reads of module variables are not followed).
