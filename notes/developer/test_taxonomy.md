# Test Taxonomy

Quick reference for the test suite layout, pytest markers, and CI policy.

## Directory layout

| Directory | Role |
| --- | --- |
| `tests\test_verilog_parser` | Grammar, parser, and per-rule examples. |
| `tests\test_model` | Semantic model construction, round trips, comments, corpus tests, and model-level analysis. |
| `tests\test_analysis` | Analysis passes such as width inference, constant folding, lint, clock/reset extraction, and SystemVerilog type analysis. |
| `tests\test_dsl` | DSL builder, DSL libraries, Verilog-to-DSL conversion, and DSL round trips. |
| `tests\test_formatter` | Formatter and style behavior. |
| `tests\test_preprocessor` | Preprocessor behavior. |
| `tests\test_project` | Multi-file project parsing and project-level examples. |
| `tests\test_sim` | Simulator engines, scheduler/evaluator/executor behavior, hierarchy, memory, real-world constructs, and compiled-engine regressions. |
| `tests\test_refactor` | Hierarchy refactor tool: collapse, extract, pull-up, push-down previews and apply. |
| `tests\test_validation` | External simulator and cross-simulator validation. |
| `tests\test_lsp` | LSP index, trace, and server behavior. |
| `tests\test_corpus` | Third-party test-suite corpora (sv-tests, ivtest) on every engine against a baseline; skipped without `--corpus`. |

## Markers

Registered in `tests\conftest.py`:

| Marker | Purpose |
| --- | --- |
| `slow` | Marks slow tests (skipped by default; use `--run-slow` to include). |
| `grammar` | Grammar-rule tests. |
| `section_a1` | Section A.1 source text tests. |
| `section_a2` | Section A.2 declaration tests. |
| `section_a6` | Section A.6 behavioral tests. |
| `section_a8` | Section A.8 expression tests. |
| `synthesizable` | Synthesizable construct tests. |
| `corpus` | One file of a test-suite corpus (`--corpus`). |

## Custom pytest options

| Option | Purpose |
| --- | --- |
| `--run-slow` | Include tests marked `slow` (skipped by default). |
| `--clear-cython-cache` | Delete cached Cython compiled extensions before the run. |
| `--vcd-dir DIR` | Write simulator VCD outputs for tests that support tracing. |
| `--corpus[=SUITE]` | Run the test-suite corpora (`all` by default, or `sv-tests`, `ivtest`, comma-separated) in `tests/test_corpus` (skipped without it). |
| `--update-corpus-baseline` | With `--corpus`: write the outcomes of the files run to `tests/test_corpus/baselines/<suite>.json`. |
| `--corpus-timeout S` | With `--corpus`: seconds per engine run of a corpus file (default 120). |

## Test-suite corpora (`--corpus`)

sv-tests and ivtest are third-party suites checked out outside the repo,
under `$VERIFORGE_CORPORA` (default `~/corpora`): `<root>/sv-tests/tests`
and `<root>/ivtest`. A suite that is not checked out is skipped with the path
it was looked for at.

```bash
git clone https://github.com/chipsalliance/sv-tests ~/corpora/sv-tests
git clone https://github.com/steveicarus/ivtest ~/corpora/ivtest
uv run pytest tests/test_corpus --corpus -n 8              # every suite found
uv run pytest tests/ --run-slow --corpus -n 8              # with the full regression
```

Each file runs as in `tools/corpus_check.py --per-file`: every module on
every engine, a port-less top as a testbench, compared with the reference
engine (the suite's expected failures are left out). Its outcomes are
compared with the suite's baseline (`tests/test_corpus/baselines/<suite>.json`):

- **fail**: the file got worse -- a module's outcome changed to anything but
  `agree` (`error` -> `timeout`, `agree` -> `mismatch`), or it no longer parses;
  in a file the baseline does not know, a `mismatch` or `engine-error`;
- **fail**, for an ivtest test: an engine that passed the suite's own check
  no longer does (see below);
- **xfail**: a known non-agree outcome (reference `error`, a parse error, a
  known mismatch) or a known gold failure, with the outcome as the reason;
- **pass**: agree, or better than the baseline -- improvements are listed in
  the terminal summary.

ivtest is read the way its own `vvp_reg.pl` reads it: the lists
`regress-v12.list`, `ivl2`, `ivl1`, `vlg`, `vams`, `sv`, `synth` in that
order, the first definition of a test winning (a `v12:` line replaces it);
only `normal` and `CO` tests run, with `-D__ICARUS_UNSIZED__`, the test's
`-D`/`-I` arguments and its top module (not `__ICARUS__`: it turns on Icarus
extensions), run to its end as in Icarus (no time limit in practice). Each
engine's `$display` output is also checked the way ivtest checks Icarus's
(`perl-lib/Diff.pm`): against the test's gold file (`gold=`/`unordered=`,
Icarus's own `file:line:` messages, `WARNING:` lines and `VCD info` lines
left out, of the engine's output too), or, without one, for a line that is
just `PASSED`. A test whose gold file records an Icarus error or "sorry" has
no oracle. The result is the baseline's `gold` entry, `{engine: passes}`:
this is what tells which engine is right when they disagree, and it catches
a bug every engine shares.

A difference only in a testbench's last time step is not a mismatch
(`#2000 $finish` and a clock edge at t=2000: which runs first is a race the
standard leaves open), but an engine that stops at a different time is.

`--update-corpus-baseline` writes the outcomes of the files run back (and
drops files the suite no longer has); the header warns when the checkout is
at a different commit than the baseline was made at.

`tools/corpus_summary.py` prints the headline numbers of the baselines
(files that parse and why the others don't, module outcomes, gold passes
per engine); [conformance.md](../conformance.md) quotes them, so refresh it
after a baseline update that moves them.

## Compiled-engine suite specifics

`tests/test_sim/compiled/` is the compiled-engine regression suite —
split (July 2026) from a single 62k-line `test_compiled.py` into a
feature-organized package (`tests/test_sim/compiled/*.py`), same tests,
same collected count.

The bulk of the tests live in `TestWideSignalExternalIO` (~3843
parametrized tests across wide-signal ops and values). They're tagged
`slow` and skipped by default; use `--run-slow` to include them:

```
uv run pytest tests/test_sim/compiled/ --run-slow
```

Full count with slow tests enabled: **4516 tests** (down from 6304 after
a May 2026 redundancy-reduction pass). Each slow test compiles a unique
Cython module (~5s first-run, <1s on cache hit).

`.cycache/` content-hashes compiled `.pyd`/`.so` files per module, keyed
so `-n auto` parallel workers never collide. Use `--clear-cython-cache`
to wipe and rebuild from scratch.

**Known xfail**: `TestWideSignalExternalIO::test_wide_posedge_signal_probe_cross_engine`
— posedge on >64-bit signals is not supported in the compiled engine
(`NotImplementedError`, by design — see `known_issues.md`). Marked strict
xfail.

## Test fixtures (conftest.py)

Available fixtures for the parser/grammar test suite:

| Fixture | Description |
|---------|-------------|
| `parser` | Full parser starting at 'verilog' rule |
| `module_parser` | Parser starting at 'module_declaration' |
| `expression_parser` | Parser starting at 'expression' |
| `statement_parser` | Parser starting at 'statement' |
| `grammar_metadata` | Parsed metadata from verilog.lark |
| `grammar_deps` | Dependency map from JSON |
| `high_priority_rules` | Rules with PRIORITY: HIGH |
| `synthesizable_rules` | Rules with SYNTHESIZABLE: YES |
| `rules_with_examples` | Rules that have EXAMPLE tags |
| `parse_helper` | Factory for ParseHelper instances |

## CI policy

`.github\workflows\ci.yml` runs on every `push`/`pull_request` to `main`,
with four jobs:

**`lint`** — `ruff check .`, `ruff format --check .`,
`mypy src/veriforge/ veriforge_lsp/`, `python tools/check_files.py`.

**`test`** (needs `lint`) — the fast parser/model/analysis/preprocessor/
formatter slice plus `tests/test_dsl/test_name_inference.py` (bytecode
details differ per version), on a Python 3.10/3.11/3.12/3.13/3.14 matrix:

```
uv run pytest
  tests/test_verilog_parser/test_all.py
  tests/test_model/test_module.py
  tests/test_model/test_instances.py
  tests/test_model/test_roundtrip.py
  tests/test_model/test_tree_to_model_characterization.py
  tests/test_analysis/test_width_inference.py
  tests/test_analysis/test_const_fold.py
  tests/test_preprocessor/test_preprocessor.py
  tests/test_formatter/test_formatter.py
  --tb=short -q
```

**`sim-smoke`** (needs `lint`) — `tests/test_sim/` minus `compiled/` and a
handful of large cross-engine hardware-example suites (`test_ibex_examples.py`,
`test_darkriscv_constructs.py`, `test_structural_patterns.py`,
`test_differential.py`, `test_pulp_*_examples.py`) that each run every test
across multiple engines including a fresh per-test Cython "compiled" build —
those, plus `tests/test_dsl/`, pushed the job well past a smoke test's
~10-minute budget. Not covered by any other CI job — run them locally, or
add a dedicated job if they need CI coverage.

**`vm-equivalence`** (needs `lint`) — builds the `_interp_fast` Cython
extension, then runs `tests/test_sim/test_vm.py` +
`tests/test_sim/test_bench_native.py` twice: once with the extension built,
once with `VERIFORGE_DISABLE_CYTHON_VM=1`. Both must pass — this is the
drift gate for the hand-maintained `_interp_fast.pyx` sync policy (see
`developer_guide.md` §5).

`.github\workflows\weekly.yml` runs on a Monday 06:00 UTC schedule plus
`workflow_dispatch`, with two jobs not exercised by `ci.yml`:

**`compiled`** — the full `tests/test_sim/compiled/` suite
(`--run-slow`, ~4600 tests), with `.cycache/` cached on a hash of
`src/veriforge/sim/compiled/**`.

**`icarus`** — `tests/test_validation/`, cross-checking the VM/reference
engines against Icarus Verilog as an external oracle.

`.github\workflows\publish.yml` builds and publishes to PyPI on `v*` tags
or `workflow_dispatch`, via OIDC trusted publishing.
