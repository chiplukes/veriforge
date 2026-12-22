# veriforge
[![CI](https://github.com/chiplukes/veriforge/actions/workflows/ci.yml/badge.svg)](https://github.com/chiplukes/veriforge/actions/workflows/ci.yml)
[![Changelog](https://img.shields.io/github/v/release/chiplukes/veriforge?include_prereleases&label=changelog)](https://github.com/chiplukes/veriforge/releases)
[![License](https://img.shields.io/badge/license-MIT-blue)](https://github.com/chiplukes/veriforge/blob/main/LICENSE)

A Python library for parsing, analyzing, generating, and simulating Verilog/SystemVerilog designs, built on the [Lark](https://github.com/lark-parser/lark) parser.

## Features

- **Simulate** — event-driven 4-state simulator (0, 1, x and z, with drive strengths) with three engines (reference, bytecode VM, compiled Cython), checked against Icarus Verilog's regression suite (see [Conformance](#conformance))
- **Python DSL** — build hardware with operator-overloaded Python, emit to Verilog or simulate directly
- **Language Server** — `veriforge-lsp` provides editor diagnostics, symbols, navigation, hover, and custom hierarchy/trace commands (install [Verible](https://github.com/chipsalliance/verible) for fast between-save diagnostics; the server falls back to the built-in Lark parser when Verible is absent)
- **Parse** Verilog 2005 (with SystemVerilog extensions) into a semantic model
- **Preprocess** source files (`` `define ``, `` `ifdef ``, `` `include ``, `` `timescale ``, etc.)
- **Multi-file project** support — parse directories, link cross-module instances
- **Analyze** designs — width inference, constant folding, clock/reset extraction, lint checks
- **Emit** formatted Verilog from the model (round-trip, configurable style)
- **Component library** — FIFO, CDC, codec, AXI-Stream, AXI4-Lite, DSP, RAM, Xilinx inference
- **Auto-generate testbenches** from any module
- **Convert** parsed Verilog to DSL code (Verilog → Python translation)
- **Fuzz** — grammar-driven cross-engine + Icarus differential fuzzing tool ([docs](notes/developer/fuzzer.md))
- **VCD output** — IEEE 1364-2001 waveform dumps, cross-simulator validation
- **Inspect** semantic models through lookup helpers and JSON serialization

## Conformance

Every simulator engine is run against two public test suites:

| Suite | Result |
| --- | --- |
| [ivtest](https://github.com/steveicarus/ivtest) (Icarus Verilog's regression suite) | **1,772 of 1,905** tests with expected output match Icarus on all four engines (93%); **96%** leaving out out-of-scope features (switch-level primitives, SDF, Icarus-only system tasks) |
| [sv-tests](https://github.com/chipsalliance/sv-tests) (IEEE 1800-2017 feature tests) | **582 of 848** files parse; most of the rest use the SystemVerilog verification layer (classes, queues, randomization), which is out of scope |

Out-of-scope constructs stop with an error naming the construct; none is silently ignored. Where Icarus and the IEEE standard disagree, veriforge follows the standard. The breakdown, scope and how to reproduce it are in [notes/conformance.md](notes/conformance.md).

## Documentation

- [Getting Started](notes/getting_started.md) — installation and quick workflows, Simulation and DSL first
- [Simulation Overview](notes/simulation_overview.md) — engine selection and performance
- [DSL Reference](notes/dsl/dsl_guide.md) — Python DSL syntax reference
- [User Guide](notes/user_guide.md) — detailed guide with API examples
- [Developer Guide](notes/developer_guide.md) — setup, testing, contributing
- [Architecture](notes/developer/architecture.md) — layer overview and links to sub-topics
- [Public API Guide](notes/developer/public_api.md) — recommended imports for user code
- [Support Matrix](notes/support_matrix.md) — practical support status across project surfaces
- [Conformance](notes/conformance.md) — ivtest and sv-tests results on every engine, by failure category
- [LSP Server](notes/veriforge_lsp.md) — Verilog/SystemVerilog Language Server Protocol support
- [Roadmap](notes/developer/roadmap.md) — known future work items
- [Grammar Support Status](docs/grammar_support.md) — parser-rule metadata table
- [Grammar Dependencies (JSON)](docs/grammar_deps.json) — machine-readable rule dependency map
- [Fuzzer](notes/developer/fuzzer.md) — grammar-driven cross-engine + Icarus differential fuzzing

## Quick Start

### Build hardware with the Python DSL

Ports and registers are class attributes — a signal's name is never typed
twice (see [dsl_guide.md](notes/dsl/dsl_guide.md) for the imperative
builder alternative, used when the signal count isn't fixed at write-time):

```python
from veriforge.dsl import ModuleSpec, In, OutReg, posedge
from veriforge.codegen import emit_module

class Counter(ModuleSpec):
    clk = In()
    rst = In()
    count = OutReg(8)

    def body(self, m):
        with m.always(posedge(self.clk)):
            with m.if_(self.rst):
                self.count <<= 0
            with m.else_():
                self.count <<= self.count + 1

print(emit_module(Counter().build()))
```

### Simulate directly from Python

```python
from veriforge.sim import Simulator, Clock

sim = Simulator(Counter().build())
sim.fork(Clock(sim.signal("clk"), period=10))

def test(s):
    s.drive("rst", 1)

sim.run(test, max_time=200)
print(sim.read("count"))
```

### Parse a Verilog file

```python
from veriforge.project import parse_file
from veriforge.codegen import emit_module

design = parse_file("rtl/counter.v", preprocess=True)
for mod in design.modules:
    print(emit_module(mod))
```

### Analyze a project

```python
from veriforge.project import parse_directory
from veriforge.analysis import analyze_design, lint_design

design = parse_directory("rtl/", preprocess=True)
analyze_design(design)
for w in lint_design(design):
    print(f"[{w.code.name}] {w.message}")
```

## Installation

### Prerequisites
- Python (CPython 3.10+ or PyPy 3.10+)
    - See [python.org](https://www.python.org) for standalone install
    - For uv-based install see [docs.astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/)

### Dependencies
- Lark
- Rich
- treelib
- pygls (LSP server)
- intervaltree (LSP server)

### PyPy Support (Optional — ~4x Simulation Speedup)

The full test suite passes under PyPy. Running the simulator under PyPy gives
approximately **4x faster simulation** compared to CPython thanks to JIT
compilation, with zero code changes required. One exception: the DSL's
name inference (`clk = m.input()`) is CPython-only, so DSL code that runs
on PyPy passes names explicitly (`clk = m.input("clk")`).

1. Install PyPy 3.10+ from https://www.pypy.org/download.html
2. Install dependencies: `pypy3 -m pip install lark rich treelib pygls intervaltree`
3. Run: `pypy3 -m veriforge ...`

### Install with uv (recommended)

```bash
git clone https://github.com/chiplukes/veriforge
cd veriforge
uv sync --extra test
```

### Install with pip

```bash
git clone https://github.com/chiplukes/veriforge
cd veriforge
python -m venv .venv
# Activate:
#   Linux/macOS:       source .venv/bin/activate
#   Windows PowerShell: .venv\Scripts\activate
pip install -e .[test]
```

## CLI Usage

The CLI is subcommand-based (legacy `-f/-t/-r` flags remain supported):

```bash
# Parse a file and print the syntax tree
uv run veriforge tree -f path/to/file.v

# Reconstruct Verilog text from the parsed tree
uv run veriforge reconstruct -f path/to/file.v

# Parse summaries (support --json for automation)
uv run veriforge parse-file -f rtl/top.v
uv run veriforge parse-directory rtl/

# Generate a Python testbench skeleton
uv run veriforge generate-python-testbench --file rtl/top.v

# Export a parsed project to Python DSL files
uv run veriforge export-dsl rtl/ out_dsl/

# Inspect hierarchy / wrapper candidates (--format text|dot|mermaid)
uv run veriforge hierarchy graph rtl/

# Grammar tree visualization
uv run python -m veriforge.lark_file.gen_tree --all --depth 5
```

See `veriforge <command> --help` for full flag listings and
[notes/developer/cli_json_schema.md](notes/developer/cli_json_schema.md) for the `--json` output contract.

## Running Tests

```bash
# Same representative fast slice used by push/PR CI
uv run --extra test pytest tests/test_verilog_parser/test_all.py tests/test_model/test_module.py tests/test_model/test_instances.py tests/test_model/test_roundtrip.py tests/test_model/test_tree_to_model_characterization.py tests/test_analysis/test_width_inference.py tests/test_analysis/test_const_fold.py tests/test_preprocessor/test_preprocessor.py tests/test_formatter/test_formatter.py --tb=no -q

# Full local suite
uv run --extra test pytest tests/ --tb=no -q
```

For long-running grammar-driven fuzz testing across all engines (including
Icarus cross-check), see the standalone fuzzer at [notes/developer/fuzzer.md](notes/developer/fuzzer.md):

```bash
uv run -m veriforge.fuzz --max 100 --no-icarus
```

## Examples

Runnable examples are in the `examples/` directory. See
[`examples/README.md`](examples/README.md) for prerequisites and category
guidance.

- `examples/basics/` — counter, shift register, FSM, ALU, testbench
- `examples/library/` — FIFO, CDC, codec, DSP, Xilinx components
- `examples/axi/` — AXI-Stream and AXI4-Lite usage
- `examples/composability/` — pipeline generators, design exploration, register banks
- `examples/darkriscv/` — real-world RISC-V SoC integration target
- `examples/femtorv/` — compact RISC-V processor integration target
- `examples/picorv32/` — PicoRV32 processor integration target
- `examples/serv/` — SERV bit-serial RISC-V processor integration target
- `examples/ibex/` — Ibex-related validation assets
- `examples/pulp/` — imported validation targets based on `pulp-platform` designs

## Current Limitations

veriforge targets RTL-level behavioral simulation and analysis. Before using it, it is worth knowing where the current boundaries are:

**Simulation scope**
- This is a behavioral RTL simulator, not a replacement for Icarus Verilog, Verilator, or commercial tools for full-chip verification. It is well-suited for unit-level testbenches, design exploration, and cross-validating specific behaviors.
- X/Z propagation is modeled but corner cases in complex expressions may not match the IEEE spec in all situations. For designs where X-propagation correctness is critical, cross-validate with `IcarusCosim`.
- Gate primitives and UDPs are simulated (with delays and drive strengths). Switch-level primitives (`tran`, `nmos`, ...) and SDF back-annotation are not supported, and specify-block path delays are parsed and emitted but not applied.
- The compiled Cython engine falls back to reference coroutines for `#delay` / `@(posedge)` inside `initial`/`always` blocks; a `warnings.warn` is emitted when this happens. The workaround is to move timing control into the Python testbench layer.

**SystemVerilog subset**
- The SystemVerilog verification layer is out of scope: classes, SVA assertions, covergroups, `randomize`/constraints, dynamic arrays, queues, `bind`, and `program` blocks are not simulated.
- Packed structs, interfaces, and parameterized interfaces work for common RTL patterns but may require flat wrapper modules for complex cases. The [support matrix](notes/support_matrix.md) has the per-construct breakdown.
- Functions and tasks, including automatic and recursive ones, are supported (recursive calls run on the slower reference path on some engines and stop at 256 nested calls); a task with timing controls that calls itself is not.

**Verilog-to-DSL conversion**
- The converter (`export-dsl`) is intentionally conservative. Control-flow-heavy constructs, complex always blocks, and module-level generate blocks often require manual rewriting. See [notes/dsl/dsl_conversion_coverage.md](notes/dsl/dsl_conversion_coverage.md) for the detailed gap list.

**Hierarchy refactor tooling**
- Structural, behavioral, parameterized, and generate-containing wrappers are detected and classified but collapse is intentionally blocked pending safer transforms. Extract and boundary-move operations cover common direct-wiring cases; complex connectivity patterns fail closed with a diagnostic. See [notes/developer/roadmap.md](notes/developer/roadmap.md) for the backlog.

**Performance**
- Even with the compiled Cython engine, throughput is lower than C-based simulators. For simple sequential testbenches on medium-sized designs, performance is practical. For very large designs or workloads requiring millions of cycles, prefer a dedicated simulator and use veriforge for the analysis and testbench-generation layers.

## License

[MIT](https://choosealicense.com/licenses/mit/)
