# Conformance

How veriforge measures up against two public Verilog/SystemVerilog test
suites, run on every simulator engine. The numbers are from the full corpus
run of 2026-12-22. `uv run python tools/corpus_summary.py` regenerates the
headline numbers from the checked-in baselines.

| Suite | What it is | Result |
| --- | --- | --- |
| [ivtest](https://github.com/steveicarus/ivtest) | Icarus Verilog's regression suite: ~2,150 runnable tests of Verilog-1995/2001/2005 and synthesizable SystemVerilog, each with Icarus's expected output | **1,789 of 1,905** tests with an expected output (94%) match Icarus on all four engines; **97%** leaving out features outside the project's scope |
| [sv-tests](https://github.com/chipsalliance/sv-tests) | CHIPS Alliance's IEEE 1800-2017 feature tests, one or more per LRM section | **582 of 848** files parse (the rest use mostly the verification layer: classes, queues, randomization); **520** of their modules simulate with identical results on all four engines |

## How the suites are run

Each test file is parsed, elaborated and simulated on all four engines
(`reference`, `vm`, `vm-fast`, `compiled`). For ivtest, each engine's
`$display` output is checked the way ivtest checks Icarus's own: against the
test's gold file, or for a line that is just `PASSED`. A test counts as
passing only when **every** engine passes. The engines are also compared
with each other module by module, which catches bugs that all of them
share.

A test that Icarus is meant to reject, or that records an Icarus error as
its expected output, has no oracle and isn't counted. The baselines in
`tests/test_corpus/baselines/` record every file's outcome. CI fails when a
file gets worse. The harness is described in
[test_taxonomy.md](developer/test_taxonomy.md#test-suite-corpora---corpus).

## ivtest in detail

Of 2,149 runnable tests (`normal` and `CO` entries in ivtest's own run lists):

- **133 don't parse.** All of them use features outside the project's RTL
  scope: `program` blocks (52), dynamic arrays (27), classes (20), queues
  (15), package-level variables (5), Verilog-AMS (3), and a few other
  SystemVerilog verification or Icarus-specific constructs (11). All but 5
  are reported as a clear "... is not supported" error naming the feature.
- **111 parse but have no oracle** (Icarus's expected output is itself an
  error).
- **1,905 have an oracle; 1,789 pass on all four engines.**

The 116 that don't pass:

| Count | Reason | Status |
| ---: | --- | --- |
| 42 | Switch-level primitives (`tran`, `nmos`, `cmos`, `rtranif1`, ...) | Out of scope: a clear "not supported" error |
| 18 | SDF back-annotation (`$sdf_annotate`) | Out of scope |
| 8 | Icarus/PLI-specific system tasks (`$countdrivers`, `$q_*`, `$simparam`, `$fopenr`) | Out of scope |
| 3 | Designs the IEEE standard makes illegal but Icarus accepts (a parameter assigned a specparam, a `defparam` to a missing or local parameter) | Rejected with an error on purpose, following the LRM |
| 3 | Class objects (2), a timed task that calls itself (1) | Unsupported, with a clear error |
| 42 | Simulate, but the output differs from Icarus | Tracked individually in [known_issues.md](developer/known_issues.md) |

The 42 output differences are mostly:
- specify-block path delays, which are parsed but not applied;
- messages whose exact text or file path differs from Icarus's;
- `` `line ``/`__FILE__` locations;
- Icarus-specific extensions;
- a handful of real bugs.

Leaving out the 68 out-of-scope tests, 1,789 of 1,837 pass (97%).

## sv-tests in detail

Of 848 files (negative tests left out):

- **266 don't parse.** About 230 use features outside the project's scope:
  - classes (130);
  - dynamic arrays (32);
  - interface classes (20);
  - queues (18);
  - `randsequence` / `randcase` (14);
  - tagged unions (10);
  - clocking blocks (4);
  - mailboxes and semaphores (2).

  About 34 are genuine parse gaps: `let`, `case ... inside` sets, `` `undefineall ``, `nettype`, the `type()` operator, associative-array forms and some macro edge cases.
- **582 parse.** Their 551 modules run on all four engines: 520 agree, 30
  stop with a clear "not supported" error, and 1 is skipped. sv-tests
  files are mostly feature checks with no expected output, so the engines
  are compared with each other rather than with a gold file.

## Scope

veriforge targets RTL design and verification of synthesizable logic:
- Verilog-2005;
- the synthesizable SystemVerilog subset: `logic`, packed structs and unions, enums, interfaces, `always_ff`/`always_comb`, packages, functions and tasks, generate;
- testbench-level system tasks: `$display`, file I/O, `$readmem*`, VCD, `$random` and others.

The SystemVerilog verification layer is out of scope:
- classes, queues, dynamic arrays and randomization;
- SVA, covergroups, `program`, clocking blocks.

Switch-level modelling and SDF timing are also out of scope. Every
out-of-scope construct fails with an error naming it; none is silently
ignored. Specify blocks are parsed and kept in the model, but their path
delays are not applied in simulation.

The per-construct support status across parser, emitter, simulator, DSL and
LSP is in the [support matrix](support_matrix.md). Known differences are
listed in [known_issues.md](developer/known_issues.md).

## Reproducing

```bash
git clone https://github.com/steveicarus/ivtest ~/corpora/ivtest
git clone https://github.com/chipsalliance/sv-tests ~/corpora/sv-tests
uv run pytest tests/test_corpus --corpus -n 8      # compare with the baselines
uv run python tools/corpus_summary.py              # headline numbers from the baselines
```
