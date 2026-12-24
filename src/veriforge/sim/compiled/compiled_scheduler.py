"""Scheduler adapter for the compiled Cython engine.

Wraps a design-specific compiled extension module and provides the same
interface as Scheduler and VMScheduler for use with Simulator.

Phase 4 additions: initial block fallback via reference executor,
always-with-timing coroutine support, $display capture, VCD
recording integration, and ctx wrapper for testbench signal access.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import tempfile
import time
import warnings
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from veriforge._env import get_env
from veriforge.model.expressions import Expression, FunctionCall, Identifier
from veriforge.model.statements import EventTrigger
from veriforge.semantics import starts_with_event_control
from veriforge.sim.evaluator import EvalContext, ExpressionEvaluator
from veriforge.sim.severity import DisplayLog
from veriforge.sim.event_queue import (
    CoroutineMixin,
    EventQueueMixin,
    SignalDictBase,
    TimedEvent,
    reference_always_body,
    timed_always_body,
)
from veriforge.sim.executor import StatementExecutor, StopExecution
from veriforge.sim.scheduler import constant_driven_signals, init_declaration_info
from veriforge.sim.trace import flush_dump, start_dump
from veriforge.sim.value import Value
from veriforge.sim.sv_functions import event_net_expressions, iter_nodes

from .codegen import CythonCodegen
from .compiler import (
    CythonCompiler,
    _CACHE_VERSION,
    _build_configuration,
    _cache_key_from_source_hash,
    _cython_version,
    _keyed_module_name,
    _platform_tag,
    _report_progress,
)

# Change records the C side of batch_run buffers before returning to Python
# to drain them (see CompiledScheduler.batch_run).
_TRACE_RECORD_CAP = 1 << 16

if TYPE_CHECKING:
    from collections.abc import Callable

    from veriforge.model.behavioral import AlwaysBlock
    from veriforge.model.design import Module
    from veriforge.model.statements import Statement

log = logging.getLogger(__name__)

_I64_MAX = (1 << 63) - 1
_U64 = 1 << 64


def _identifier_from_name(name: str) -> Identifier:
    parts = name.split(".")
    if len(parts) == 1:
        return Identifier(name)
    return Identifier(name=parts[-1], hierarchy=parts[:-1])


def _to_i64(val: int) -> int:
    """Convert Python int to signed 64-bit range for C long long."""
    val &= _U64 - 1  # mask to 64 bits
    return val - _U64 if val > _I64_MAX else val


def _collect_identifiers(node: object) -> set[str]:
    """Recursively collect all Identifier names referenced in an AST node."""
    names: set[str] = set()
    _walk_for_idents(node, names)
    return names


def _collect_identifiers_with_calls(node: object, subprograms: dict[str, object]) -> set[str]:
    """`_collect_identifiers` of *node* and of the bodies of the functions
    and tasks it calls, directly or through another (*subprograms*: name ->
    body). A module variable written only inside a called function (`n =
    n + k` in `bump`, called from a reference-run `always`) was left out
    of the coroutine's sync, so its new value never reached the compiled
    signals."""
    names = _collect_identifiers(node)
    todo, seen = [node], set()
    while todo:
        for sub in iter_nodes(todo.pop(), set()):
            name = sub.name if isinstance(sub, FunctionCall) else getattr(sub, "task_name", None)
            if isinstance(name, str) and name in subprograms and name not in seen:
                seen.add(name)
                body = subprograms[name]
                names |= _collect_identifiers(body)
                todo.append(body)
    return names


def _walk_for_idents(node: object, out: set[str]) -> None:
    """Walk AST node tree collecting Identifier.name values."""
    if isinstance(node, EventTrigger):
        # (`-> e` names its event as a string: `e` used to be left out, so
        # the coroutine's toggle never reached the compiled `@(e)` blocks.)
        out.add(node.event)
        return
    if isinstance(node, Identifier):
        full_name = node.name
        if node.hierarchy:
            full_name = ".".join(node.hierarchy) + "." + node.name
        out.add(full_name)
        parts = full_name.split(".")
        for index in range(1, len(parts)):
            out.add(".".join(parts[:index]))
        stripped_parts = [part.split("[", 1)[0] if "[" in part else part for part in parts]
        stripped_name = ".".join(stripped_parts)
        out.add(stripped_name)
        for index in range(1, len(stripped_parts)):
            out.add(".".join(stripped_parts[:index]))
        for part in full_name.split("."):
            if "[" in part and part.endswith("]"):
                index_text = part[part.find("[") + 1 : -1].strip()
                if not index_text:
                    continue
                try:
                    int(index_text, 0)
                except ValueError:
                    out.add(index_text)
    # Walk all slot attributes dynamically to avoid missing any AST children
    for attr in getattr(node, "__slots__", ()):
        child = getattr(node, attr, None)
        if child is None or isinstance(child, (int, float, str, bool)):
            continue
        if isinstance(child, list):
            for item in child:
                if hasattr(item, "__slots__") and not isinstance(item, (int, float, str, bool)):
                    _walk_for_idents(item, out)
        elif hasattr(child, "__slots__"):
            _walk_for_idents(child, out)


# ── Codegen cache ────────────────────────────────────────────────

_codegen_infra_hash_cache: str | None = None


def _codegen_infra_hash() -> str:
    """SHA-256 over codegen infrastructure files + versions."""
    global _codegen_infra_hash_cache  # noqa: PLW0603
    if _codegen_infra_hash_cache is not None:
        return _codegen_infra_hash_cache
    h = hashlib.sha256()
    compiled_dir = Path(__file__).resolve().parent
    # Hash every codegen source file and template -- captures any codegen
    # logic change. Globbed rather than listed: a hardcoded list once
    # silently omitted _gen_wide_section.py, every _gen_narrow_*.py
    # generator, their templates/*.pxi, and compiler.py (build flags), so
    # editing any of those reused stale compiled modules from the cache.
    for p in sorted([*compiled_dir.glob("*.py"), *(compiled_dir / "templates").glob("*.pxi")]):
        h.update(p.name.encode("utf-8"))
        h.update(p.read_bytes())
    # Every other source file of the package: the parser, transforms and
    # lowering passes (`sim/sv_functions.py`, ...) shape the module compiled
    # here, and a design read from files is keyed by their content alone --
    # only elaborate.py used to be included, so a lowering change reused a
    # module compiled from the old lowering.
    package_dir = compiled_dir.parent.parent
    for p in sorted(package_dir.rglob("*.py")):
        if compiled_dir in p.parents:
            continue  # (hashed above)
        h.update(str(p.relative_to(package_dir)).encode("utf-8"))
        h.update(p.read_bytes())
    for p in sorted(package_dir.rglob("*.lark")):
        h.update(p.read_bytes())
    h.update(_CACHE_VERSION.encode("utf-8"))
    h.update(_cython_version().encode("utf-8"))
    h.update(_platform_tag().encode("utf-8"))
    _codegen_infra_hash_cache = h.hexdigest()
    return _codegen_infra_hash_cache


def _compute_elab_hash(module: Module, source_files: list[str], *, delta_limit: int = 10_000) -> str:
    """Compute a hash from source files + codegen infrastructure + module name.

    When a *source_files* entry is a real file on disk, its content is
    hashed directly -- cheap, and correctly invalidates the cache whenever
    that file's content changes. When a listed path does NOT exist on disk
    -- always true for in-memory-constructed Designs (the fuzzer, and any
    other programmatically-built Design not backed by a real file) --
    falling back to hashing the path STRING itself is unsound: every such
    Design shares the same placeholder path (e.g. the fuzzer's hardcoded
    "fuzz.v"), so the elaboration hash comes out IDENTICAL across
    completely different module bodies, and the elaboration cache silently
    returns another module's stale compiled binary for every subsequent
    module. Confirmed directly: this made every `engine="compiled"` fuzz
    run, after its first module, compare against the FIRST module's stale
    compiled .so regardless of what the current module actually contained
    -- a systemic false-positive-mismatch generator, not a real simulator
    bug. Falling back to a hash of the module's own emitted Verilog text
    instead keeps the cache correctly content-keyed regardless of whether
    it's backed by a real file.
    """
    h = hashlib.sha256()
    h.update(module.name.encode("utf-8"))
    h.update(_codegen_infra_hash().encode("utf-8"))
    # Codegen options that change the generated source without changing any
    # hashed file. Read per call (not folded into the memoized infra hash)
    # so a mode switch within one process -- e.g. an A/B test -- takes effect.
    h.update(_build_configuration())
    h.update(str(delta_limit).encode("ascii"))
    for sf in sorted(source_files):
        try:
            h.update(Path(sf).read_bytes())
        except OSError:
            from ...codegen.verilog_emitter import emit_module

            h.update(emit_module(module).encode("utf-8"))
    return h.hexdigest()[:16]


def _elab_cache_path(cache_dir: str, elab_hash: str) -> Path:
    return Path(cache_dir) / f"_elab_{elab_hash}.json"


def _load_elab_cache(cache_dir: str, elab_hash: str) -> dict | None:
    """Load cached elaboration metadata, or None on failure."""
    path = _elab_cache_path(cache_dir, elab_hash)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # Validate required keys
        for key in ("keyed_name", "signal_map", "sig_widths", "mem_map", "mem_info", "n_sigs", "n_mems"):
            if key not in data:
                return None
        # sig_signed is optional (added June 2026); default to all-unsigned
        if "sig_signed" not in data:
            data["sig_signed"] = [False] * data["n_sigs"]
        # Convert mem_info from lists back to tuples
        data["mem_info"] = [tuple(x) for x in data["mem_info"]]
        return data
    except Exception:
        log.debug("Elab cache load failed: %s", path, exc_info=True)
        return None


def _save_elab_cache(cache_dir: str, elab_hash: str, data: dict) -> None:
    """Save elaboration metadata to cache."""
    path = _elab_cache_path(cache_dir, elab_hash)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        log.debug("Elab cache save failed: %s", path, exc_info=True)


def _cleanup_elab_cache(cache_dir: str) -> None:
    """Remove stale elab cache entries whose .pyd no longer exists."""
    cache_path = Path(cache_dir)
    if not cache_path.is_dir():
        return
    try:
        for p in cache_path.glob("_elab_*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                keyed_name = data.get("keyed_name", "")
                pyd_dir = cache_path / keyed_name
                if not pyd_dir.is_dir():
                    p.unlink(missing_ok=True)
            except Exception:
                log.debug("Failed to check elab cache entry %s", p)
    except Exception:
        log.debug("Elab cache cleanup failed for %s", cache_dir)


class _CodegenMeta:
    """Lightweight holder for codegen metadata loaded from cache.

    Provides the same property interface as CythonCodegen for use by
    _CompEvalContext and the scheduler log messages.
    """

    __slots__ = (
        "_mem_info",
        "_mem_map",
        "_n_mems",
        "_n_sigs",
        "_sig_signed",
        "_sig_widths",
        "_signal_map",
        "_timing_diagnostics",
    )

    def __init__(self, signal_map, sig_widths, sig_signed, mem_map, mem_info, n_sigs, n_mems):  # noqa: PLR0913
        self._signal_map = signal_map
        self._sig_widths = sig_widths
        self._sig_signed = sig_signed
        self._mem_map = mem_map
        self._mem_info = mem_info
        self._n_sigs = n_sigs
        self._n_mems = n_mems
        self._timing_diagnostics: list[str] = []

    @property
    def signal_map(self):
        return self._signal_map

    @property
    def signal_widths(self):
        return self._sig_widths

    @property
    def signal_signed(self):
        return self._sig_signed

    @property
    def n_sigs(self):
        return self._n_sigs

    @property
    def mem_map(self):
        return self._mem_map

    @property
    def mem_info(self):
        return self._mem_info

    @property
    def n_mems(self):
        return self._n_mems

    @property
    def timing_diagnostics(self) -> list[str]:
        return self._timing_diagnostics


class CompiledScheduler(EventQueueMixin, CoroutineMixin):  # cm:f8e1c2
    """Scheduler for the compiled Cython engine.

    Implements the same interface as ``Scheduler`` and ``VMScheduler``
    so that ``Simulator`` can use it as a drop-in replacement.

    Phase 4: initial blocks run through the reference executor, always
    blocks with timing controls use coroutine fallback, and $display
    output is captured from the reference executor.
    """

    __slots__ = (
        "_always_timing_blocks",
        "_always_timing_coroutines",
        "_always_timing_sync_names",
        "_bootstrapped",
        "_codegen",
        "_combo_bootstrapped",
        "_compiler",
        "_constant_driven",
        "_coro_disabled",
        "_coro_waits",
        "_event_nets",
        "_event_queue",
        "_event_seq",
        "_finish_requested",
        "_has_drive_snapshot",
        "_initial_blocks",
        "_initial_coroutines",
        "_initial_sync_names",
        "_mem_map",
        "_on_time_step",
        "_ref_ctx",
        "_ref_evaluator",
        "_ref_executor",
        "_sig_signed",
        "_sig_widths",
        "_signal_map",
        "_sim",
        "_stopped",
        "_time",
        "_trace_hub",
        "_write_buffer",
        "_z_mems",
        "_z_sids",
        "ctx",
        "delta_limit",
        "display_output",
        "memory_label",
        "real_signals",
    )

    def __init__(self, *, compiler: CythonCompiler | None = None, delta_limit: int = 10_000) -> None:
        self._compiler = compiler or CythonCompiler()
        self._codegen: CythonCodegen | None = None
        self._sim: object = None  # CompiledSim instance from generated module
        self._signal_map: dict[str, int] = {}
        self._constant_driven: set[str] = set()  # (`constant_driven_signals`: woken at bootstrap)
        self._sig_widths: list[int] = []
        self._sig_signed: list[bool] = []
        self._mem_map: dict[str, int] = {}
        self._z_sids: set[int] = set()  # signals that may hold z (CythonCodegen._scan_z_signals)
        self._z_mems: set[int] = set()
        self._time: int = 0
        self._event_queue: list[TimedEvent] = []
        self._event_seq: int = 0
        self.delta_limit: int = delta_limit
        self.display_output: DisplayLog = DisplayLog()  # severity events: sim/severity.py
        self._write_buffer: str = ""

        # Initial block support (Phase 4)
        self._initial_blocks: list = []
        self._initial_coroutines: dict[int, object] = {}
        self._coro_waits: dict[tuple[str, int], tuple[dict, dict]] = {}
        self._event_nets: dict[str, Expression] = {}
        self._coro_disabled: dict[tuple[str, int], str] = {}
        self._initial_sync_names: dict[int, set[str] | None] = {}

        # Always-with-timing coroutine support
        self._always_timing_blocks: list = []
        self._always_timing_coroutines: dict[int, tuple[object, object]] = {}
        self._always_timing_sync_names: dict[int, set[str] | None] = {}

        # Reference executor for fallback
        self._ref_evaluator: ExpressionEvaluator | None = None
        self._ref_executor: StatementExecutor | None = None
        self._ref_ctx: EvalContext | None = None

        # Time-step callback (VCD recording)
        self._on_time_step: Callable[[CompiledScheduler], None] | None = None
        self._trace_hub = None  # trace.TraceHub, created by the first trace session
        # Simulator's slot -> declared-address name for memory elements, for traces.
        self.memory_label: Callable[[str], str] | None = None
        self.real_signals: frozenset[str] = frozenset()  # (traces: sim/reals.py)

        # Track whether a snapshot has been taken before external drives
        self._has_drive_snapshot: bool = False

        # True once settle() has run its one-time combinational-always
        # bootstrap (see settle()'s own comment for why this can't just
        # happen unconditionally in __init__).
        self._combo_bootstrapped: bool = False

        # Stop flag ($finish)
        self._stopped: bool = False
        # A `$finish` ran this time step: the step completes (its other events,
        # the delta loop), then the queue is cleared and the run stops -- as in
        # reference and Icarus (see CoroutineMixin).
        self._finish_requested: bool = False

        # Guard: prevent re-executing initial blocks on subsequent run() calls
        self._bootstrapped: bool = False

        # EvalContext-like wrapper for testbench signal access
        self.ctx: _CompEvalContext | None = None

    @property
    def time(self) -> int:
        return self._time

    def _sim_read_signal(self, sid: int) -> tuple[int, int]:
        if self._sig_widths[sid] > 64:
            return self._sim.read_wide(sid)
        return self._sim.read(sid)

    def _sim_drive_signal(self, sid: int, val: int, mask: int) -> None:
        if self._sig_widths[sid] > 64:
            self._sim.drive_wide(sid, val, mask)
        else:
            self._sim.drive(sid, _to_i64(val), _to_i64(mask))

    # ── Elaboration ──────────────────────────────────────────────

    def elaborate(self, module: Module, *, source_files: list[str] | None = None) -> None:
        """Generate .pyx, compile, import, and initialize.

        Args:
            module: The flattened module to compile.
            source_files: Source file paths for codegen caching.
                If provided, codegen results are cached and reused
                when source files haven't changed.
        """
        self._constant_driven = constant_driven_signals(module)
        # Try codegen cache: skip .pyx generation if sources unchanged
        elab_hash: str | None = None
        if source_files and get_env("NO_COMPILE_CACHE", "") != "1":
            elab_hash = _compute_elab_hash(module, source_files, delta_limit=self.delta_limit)
            cached = _load_elab_cache(self._compiler.cache_dir, elab_hash)
            if cached is not None and "z_sids" in cached:
                mod = self._compiler.load_cached(cached["keyed_name"])
                if mod is not None:
                    log.info("Codegen cache hit for %s (hash %s)", module.name, elab_hash)
                    self._sim = mod.CompiledSim()
                    self._sim.settle_conts_silently()  # (before time 0, as reference/vm)
                    self._signal_map = cached["signal_map"]
                    self._sig_widths = cached["sig_widths"]
                    self._sig_signed = cached["sig_signed"]
                    self._mem_map = cached["mem_map"]
                    self._z_sids = set(cached["z_sids"])
                    self._z_mems = set(cached["z_mems"])
                    # Create a lightweight codegen metadata holder for _CompEvalContext
                    self._codegen = _CodegenMeta(
                        cached["signal_map"],
                        cached["sig_widths"],
                        cached["sig_signed"],
                        cached["mem_map"],
                        cached["mem_info"],
                        cached["n_sigs"],
                        cached["n_mems"],
                    )
                    self._setup_fallback(module)
                    return

        # Cache miss — run full codegen + compile (streaming path to cap peak memory)
        _report_progress(f"generating Cython source for '{module.name}' (elaboration cache miss)...")
        _codegen_t0 = time.monotonic()
        self._codegen = CythonCodegen()
        with tempfile.TemporaryDirectory(prefix="veriforge_") as tmp_dir:
            file_paths, source_hash = self._codegen.generate_to_files(module, tmp_dir, delta_limit=self.delta_limit)
            _report_progress(f"generated Cython source for '{module.name}' in {time.monotonic() - _codegen_t0:.1f}s")
            try:
                mod = self._compiler.compile_pyx_files(file_paths, source_hash, f"compiled_{module.name}")
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to compile Cython extension for module '{module.name}'. Original error: {exc}"
                ) from exc

        self._sim = mod.CompiledSim()
        self._sim.settle_conts_silently()  # (before time 0, as reference/vm)
        self._signal_map = dict(self._codegen.signal_map)
        self._sig_widths = list(self._codegen.signal_widths)
        self._sig_signed = list(self._codegen.signal_signed)
        self._mem_map = dict(self._codegen.mem_map)
        self._z_sids = set(self._codegen._z_sids)
        self._z_mems = set(self._codegen._z_mems)

        # Save to codegen cache
        if elab_hash is not None:
            pyx_key = _cache_key_from_source_hash(source_hash)
            keyed_name = _keyed_module_name(f"compiled_{module.name}", pyx_key)
            _save_elab_cache(
                self._compiler.cache_dir,
                elab_hash,
                {
                    "keyed_name": keyed_name,
                    "signal_map": self._signal_map,
                    "sig_widths": self._sig_widths,
                    "sig_signed": self._sig_signed,
                    "mem_map": self._mem_map,
                    "mem_info": list(self._codegen.mem_info),
                    "n_sigs": self._codegen.n_sigs,
                    "n_mems": self._codegen.n_mems,
                    "z_sids": sorted(self._z_sids),
                    "z_mems": sorted(self._z_mems),
                },
            )

        self._setup_fallback(module)

    def _setup_fallback(self, module: Module) -> None:
        """Set up reference executor fallback and testbench context."""

        # Collect initial blocks that need fallback execution.
        # Blocks without timing or system tasks are compiled natively into CompiledSim.__init__().
        # Only blocks with timing controls or system tasks need the reference executor.
        self._initial_blocks = [
            block
            for block in module.initial_blocks
            if CythonCodegen._has_timing(block.body) or CythonCodegen._has_system_tasks(block.body)
        ]

        # Collect always blocks with timing controls (skipped by codegen)
        self._always_timing_blocks = [
            block for block in module.always_blocks if CythonCodegen._runs_on_reference(block)
        ]

        # Set up reference executor for fallback
        self._ref_evaluator = ExpressionEvaluator()
        self._ref_executor = StatementExecutor(self._ref_evaluator)
        self._ref_executor._function_map = {f.name: f for f in module.functions}
        self._ref_executor._task_map = {t.name: t for t in module.tasks}
        self._ref_ctx = EvalContext()
        self._event_nets = event_net_expressions(module)
        # (As the reference scheduler does: a call's signedness is its
        # function's declared return type. Without it every call read as
        # unsigned here -- `r = f(x)` of a `function signed [3:0]` (and a
        # signed `4'(x)`, a call too) zero-extended in an initial block.)
        self._ref_ctx._functions.update({f.name: f for f in module.functions})
        init_declaration_info(self._ref_ctx, module)
        from ..elaborate import _build_struct_env

        _type_map, struct_signal_map = _build_struct_env(module)
        self._ref_ctx._struct_type_map.update(_type_map)
        self._ref_ctx._struct_types.update(struct_signal_map)
        self._sync_ref_ctx()

        # Create EvalContext wrapper for testbench signal access
        self.ctx = _CompEvalContext(
            self._signal_map, self._sig_widths, self._sim, self._codegen, self._z_sids, self._z_mems
        )

        # Pre-compute per-coroutine sync name sets for targeted sync.
        # This avoids syncing all 273+ signals when a timing block only touches a few.
        subprograms: dict[str, object] = {sub.name: sub.body for sub in [*module.functions, *module.tasks]}
        self._always_timing_sync_names = {}
        for i, block in enumerate(self._always_timing_blocks):
            names = _collect_identifiers_with_calls(_coroutine_body(block), subprograms) & set(self._signal_map)
            self._always_timing_sync_names[i] = names if names else None

        # Pre-compute per-initial-block sync name sets for targeted sync.
        self._initial_sync_names = {}
        for i, block in enumerate(self._initial_blocks):
            names = _collect_identifiers_with_calls(block.body, subprograms) & set(self._signal_map)
            self._initial_sync_names[i] = names if names else None

        log.info(
            "Compiled engine elaborated: %d signals, %d memories, %d initial blocks, %d timing-fallback always blocks",
            self._codegen.n_sigs,
            self._codegen.n_mems,
            len(self._initial_blocks),
            len(self._always_timing_blocks),
        )
        for diag in self._codegen.timing_diagnostics:
            log.warning("Compiled simulation performance: %s", diag)
            warnings.warn(
                f"Compiled engine preflight (module '{module.name}'): {diag}",
                UserWarning,
                stacklevel=4,
            )

    # ── Signal sync ──────────────────────────────────────────────

    def _sync_ref_ctx(self, names: set[str] | None = None) -> None:
        """Copy signal values from compiled sim → reference EvalContext."""
        if self._ref_ctx is None:
            return
        # $time in reference-executed code (initial blocks, timing
        # coroutines) reads the context's time; it used to stay 0.
        self._ref_ctx.time = self._time
        if self._ref_executor is not None:
            self._ref_executor.time = self._time
        ref_sigs = self._ref_ctx._signals
        if names is not None:
            for name in names:
                sid = self._signal_map.get(name)
                if sid is not None:
                    ref_sigs[name] = self._signal_value(sid)
        else:
            for name, sid in self._signal_map.items():
                ref_sigs[name] = self._signal_value(sid)

    def _signal_value(self, sid: int) -> Value:
        """A signal's value: its raw bits when it may hold z (`_z_sids`),
        else with val cleared under the mask (the compiled operators' code
        leaves junk val bits there, which would read as z)."""
        v, m = self._sim_read_signal(sid)
        if sid in self._z_sids:
            return Value.raw(v, self._sig_widths[sid], m)
        return Value(v, width=self._sig_widths[sid], mask=m)

    def _sync_from_ref_ctx(self, names: set[str] | None = None) -> None:
        """Copy signal values from reference EvalContext → compiled sim.

        Only drives signals that actually changed, to maintain dirty tracking.
        """
        if self._ref_ctx is None:
            return
        ref_sigs = self._ref_ctx._signals
        if names is not None:
            for name in names:
                v = ref_sigs.get(name)
                if v is not None:
                    sid = self._signal_map.get(name)
                    if sid is not None:
                        old_v, old_m = self._sim_read_signal(sid)
                        if sid not in self._z_sids:
                            old_v &= ~old_m
                        if self._sig_widths[sid] > 64:
                            vv = v.val
                            vm = v.mask
                        else:
                            vv = _to_i64(v.val)
                            vm = _to_i64(v.mask)
                        if old_v != vv or old_m != vm:
                            self._sim_drive_signal(sid, vv, vm)
        else:
            for name, sid in self._signal_map.items():
                v = ref_sigs.get(name)
                if v is not None:
                    old_v, old_m = self._sim_read_signal(sid)
                    if sid not in self._z_sids:
                        old_v &= ~old_m
                    if self._sig_widths[sid] > 64:
                        vv = v.val
                        vm = v.mask
                    else:
                        vv = _to_i64(v.val)
                        vm = _to_i64(v.mask)
                    if old_v != vv or old_m != vm:
                        self._sim_drive_signal(sid, vv, vm)

    def _sync_mem_to_ref(self) -> None:
        """Copy memory arrays from compiled sim → reference EvalContext.

        Populates ``_ref_ctx._memories`` from the compiled sim so that
        the reference executor can read/write memory elements (e.g. for
        ``$readmemh``).
        """
        if self._ref_ctx is None or self._codegen is None:
            return
        for name, mid in self._mem_map.items():
            elem_w, depth = self._codegen.mem_info[mid]
            mem_data: list[Value] = []
            for addr in range(depth):
                v, m = self._sim.mem_read(mid, addr)
                mem_data.append(Value.raw(v, elem_w, m) if mid in self._z_mems else Value(v, width=elem_w, mask=m))
            self._ref_ctx._memories[name] = (mem_data, elem_w)
            self._ref_ctx._memory_names.add(name)

    def _sync_mem_from_ref(self) -> None:
        """Copy memory arrays from reference EvalContext → compiled sim.

        Called after the reference executor runs ``$readmemh`` or other
        memory-writing system tasks so the loaded data reaches the
        compiled C arrays. Only the words that differ: every write marks
        the memory changed, so an `always @*` reading `mem[i]` ran after
        each reference-run process (at t=0 for an `initial #5 ...`).
        """
        if self._ref_ctx is None:
            return
        for name, mid in self._mem_map.items():
            entry = self._ref_ctx._memories.get(name)
            if entry is None:
                continue
            mem_data, _elem_w = entry
            elem_w, _depth = self._codegen.mem_info[mid]
            word_mask = (1 << elem_w) - 1
            for addr, val in enumerate(mem_data):
                cur_v, cur_m = self._sim.mem_read(mid, addr)
                if (int(cur_v) & word_mask, int(cur_m) & word_mask) == (
                    int(val.val) & word_mask,
                    int(val.mask) & word_mask,
                ):
                    continue
                if elem_w > 64:
                    self._sim.mem_write_wide(mid, addr, int(val.val), int(val.mask))
                else:
                    v = int(val.val) & 0xFFFFFFFFFFFFFFFF
                    m = int(val.mask) & 0xFFFFFFFFFFFFFFFF
                    # Convert to signed long long range for Cython
                    if v >= 0x8000000000000000:
                        v -= 0x10000000000000000
                    if m >= 0x8000000000000000:
                        m -= 0x10000000000000000
                    self._sim.mem_write(mid, addr, v, m)

    def _drain_display(self) -> None:
        """Drain $display output from the reference executor."""
        if self._ref_executor is not None:
            self.display_output.extend(self._ref_executor.display_output)
            self._ref_executor.display_output.clear()

    def _step_deltas(self) -> bool:
        """Run a time step's delta loop after its events; True if a coroutine
        it resumed ran ``$finish``. With a coroutine waiting at an
        ``@(...)``/``wait``, the step runs in regions, as on vm
        (`VMScheduler._run_deltas_from_events`): the native clocked
        processes the changes trigger fire first (`set_seq_only`), then each
        coroutine whose event fired resumes (`_coro_take_fired`), with held
        calls (`set_nba_hold`) settling the native logic in between, all
        before the NBA region -- ``initial @(posedge clk) $display(q)``
        reads the ``q`` an ``always @(posedge clk) q <= d;`` had before the
        edge, and the sequential UDP outputs that edge changes. The NBA
        region (`set_nba_only`, then the coroutines' NBAs, held since the
        step's events: `_coro_run_step_events`) starts the next region."""
        sim = self._sim
        if not self._coro_waits:
            self._coro_commit_held_nba()
            # (A child's port copy of the clock first: its clocked processes
            # fire with the parent's, in declaration order, as on vm.)
            sim.settle_edge_conts()
            sim.step()
            return False
        finish = False
        sim.set_nba_hold(1)
        try:
            for _ in range(self.delta_limit):
                # (The continuous assigns the changes feed first, as vm's
                # `_run_seq_pass`: a coroutine that then suspends reads them
                # settled -- `@(negedge r[1])` waits on
                # `assign __vf_ev0 = r[1];`, `lower_event_expressions`.
                # ivtest automatic_events.)
                sim.settle_dirty_conts()
                sim.set_seq_only(1)
                try:
                    sim.step()
                finally:
                    sim.set_seq_only(0)
                for n in range(self.delta_limit):
                    events = self._coro_take_fired()
                    if events:
                        self._drain_compiled_output()  # (the native output so far first)
                        if self._coro_run_step_events(events, keep_nba=True):
                            finish = True
                    elif n:
                        break
                    sim.step()
                # The NBA region.
                sim.set_nba_hold(0)
                sim.set_nba_only(1)
                try:
                    sim.step()
                finally:
                    sim.set_nba_only(0)
                    sim.set_nba_hold(1)
                self._coro_commit_held_nba()
                if not sim.pending_changes():
                    break
                if not self._coro_waits:
                    sim.set_nba_hold(0)
                    sim.step()
                    break
            else:
                raise RuntimeError(f"Delta cycle limit ({self.delta_limit}) exceeded at t={self._time}")
        finally:
            sim.end_held_step()
            self._coro_commit_held_nba()
        return finish

    def _drain_compiled_output(self) -> None:
        """Drain $write/$display output from the compiled engine's buffer."""
        raw = self._sim.drain_output()
        if not raw:
            return
        text = raw.decode("ascii", errors="replace")
        # Split at the end of each `$display` (a record separator, `_out_newline`):
        # an entry as the reference engine's, `$write` text (with any "\n" of
        # its own) joining the next `$display`'s. (It used to split on "\n",
        # so `$write("a\n"); $display("b");` was two entries, not one.)
        parts = text.split("\x1d")
        for i, part in enumerate(parts):
            if i < len(parts) - 1:
                # There was a newline after this part
                self.display_output.append(self._write_buffer + part)
                self._write_buffer = ""
            else:
                # Last part — no trailing newline, accumulate in write buffer
                self._write_buffer += part

    # ── Signal access ────────────────────────────────────────────

    def drive_signal(self, name: str, value: Value | int) -> None:
        """Drive a signal from the testbench."""
        sid = self._signal_map.get(name)
        if sid is not None:
            if isinstance(value, int):
                value = Value(value, width=self._sig_widths[sid])
            # Snapshot BEFORE the first drive so edge detection works correctly
            if not self._has_drive_snapshot:
                self._sim.snapshot()
                self._has_drive_snapshot = True
            self._sim_drive_signal(sid, value.val, value.mask)
            return
        if "[" in name and self._codegen is not None and name.endswith("]"):
            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self._codegen.mem_map.get(mem_name)
            if mid is None:
                return
            ew, depth = self._codegen.mem_info[mid]
            idx = int(name[bracket + 1 : -1])
            if not 0 <= idx < depth:
                return
            if isinstance(value, int):
                value = Value(value, width=ew)
            if not self._has_drive_snapshot:
                self._sim.snapshot()
                self._has_drive_snapshot = True
            if ew > 64:
                self._sim.mem_write_wide(mid, idx, int(value.val), int(value.mask))
            else:
                self._sim.mem_write(mid, idx, _to_i64(value.val), _to_i64(value.mask))
            return
        if self._codegen is not None:
            mid = self._codegen.mem_map.get(name)
            if mid is not None:
                # Whole-array write (no index): a 2-D packed array driven
                # as a single flat vector -- split back into per-element
                # slices via the existing per-element mem_write(_wide),
                # the mirror of the whole-array read in `read_signal`
                # below.
                ew, depth = self._codegen.mem_info[mid]
                if depth == 0:
                    return
                full_width = depth * ew
                if isinstance(value, int):
                    value = Value(value, width=full_width)
                elif value.width != full_width:
                    value = value.resize(full_width)
                if not self._has_drive_snapshot:
                    self._sim.snapshot()
                    self._has_drive_snapshot = True
                for k in range(depth):
                    lsb = k * ew
                    elem = value[lsb + ew - 1 : lsb]
                    if ew > 64:
                        self._sim.mem_write_wide(mid, k, int(elem.val), int(elem.mask))
                    else:
                        self._sim.mem_write(mid, k, _to_i64(elem.val), _to_i64(elem.mask))

    def _mark_constant_driven(self) -> None:
        """Mark the signals continuous assignments of constants drive (not all
        x or z) changed, so the first pass wakes their combinational readers,
        not as edges (`scheduler.constant_driven_signals`)."""
        for name in self._constant_driven:
            sid = self._signal_map.get(name)
            if sid is not None:
                value = self._signal_value(sid)
                if value.mask != (1 << value.width) - 1:
                    self._sim.mark_signal(sid)

    def settle(self) -> None:
        """Propagate pending external drives through combinational logic at the current time."""
        # One-time bootstrap: force every signal's dirty flag on the FIRST
        # settle() call only (not in __init__ -- see the NOTE in
        # `_gen_sections.py`'s `_gen_compiled_sim` for why an earlier
        # attempt at construction time was reverted: it ran designs with a
        # genuinely infinite combinational loop before the caller had a
        # chance to construct successfully and trigger it later, and ran
        # designs reading not-yet-driven operands before the caller had a
        # chance to drive real stimulus first, which crashed native
        # division on garbage operands). `run()` never needed this fix: it
        # calls `self._sim.step()` unconditionally every call, and
        # delta_loop()'s own "nothing at all is dirty" fallback bootstraps
        # everything for free on that first call. `settle()` only runs
        # `step()` when something has actually been driven, so a
        # combinational block entirely downstream of a signal nothing ever
        # drives never got its dirty bit set and stayed stuck at its
        # default x value forever. Marking every signal dirty here (rather
        # than just the ones a caller happened to drive()) forces exactly
        # one full pass through every combinational/continuous process,
        # matching reference/vm's "run every combo proc once" bootstrap.
        first_settle = not self._combo_bootstrapped
        if first_settle:
            self._combo_bootstrapped = True
            self._sim.request_boot()
            # Force a FRESH, unconditional snapshot here, overriding whatever
            # `_has_drive_snapshot` currently says. Without this, the clock's
            # own `_snap_v`/`_snap_m` slot can still hold its stale
            # pre-initialization default (0) rather than its real starting
            # level: a clock generator's initial "start high" level is itself
            # applied through `drive_signal()`, whose own "snapshot before
            # the first drive" guard fires for THAT drive (capturing clk's
            # value from BEFORE it was ever set), and every later drive_signal()
            # call this cycle (tvalid, tdata, ...) sees `_has_drive_snapshot`
            # already True and skips re-snapshotting. `refresh_data_snapshot()`
            # below then deliberately preserves the clock's snapshot slot
            # untouched (see its own comment) so real posedge/negedge
            # detection keeps working -- but that means it also preserves
            # THIS stale one. The delta_loop() driven by `self._sim.step()`
            # a few lines down then sees c.val[clk]==1 (real) vs the stale
            # sv[clk]==0, reads that as a genuine 0->1 transition, and fires
            # every `posedge clk` process one full cycle before the actual
            # first clock edge -- confirmed via a minimal skid-buffer repro
            # where the first beat was captured (and later double-counted)
            # a cycle early only under the `compiled` engine. Since this is
            # the bootstrap pass (nothing has run yet), there is no
            # legitimate "previous state" worth preserving -- snapshotting
            # everything as-is here makes current==previous for every
            # signal, so this pass can run the one-time combinational
            # settle `mark_all_dirty()` exists for without spuriously
            # tripping any edge-triggered process. The drives' continuous
            # fan-out (port wiring) is settled into it first: a starting
            # value too, not an edge (`negedge rst_n` on a submodule's port
            # net used to fire here).
            self._mark_constant_driven()
            self._sim.settle_conts_keep_marks()
            self._sim.snapshot()
            self._has_drive_snapshot = True
        if not self._has_drive_snapshot and not first_settle:
            return
        # Refresh the data snapshot so non-clock signals driven before the clock
        # edge (e.g. rst=0, i_sum=160 driven before clk=1) are visible in sv[]
        # when seq process bodies evaluate their RHS — matching reference engine
        # behavior where ctx._signals holds post-drive values.  The clock signal's
        # pre-edge value is preserved by refresh_data_snapshot() for correct
        # posedge/negedge detection.
        if hasattr(self._sim, "refresh_data_snapshot"):
            self._sim.refresh_data_snapshot()
        self._sim.settle_edge_conts()  # (after the snapshot: the copies' edges stay visible)
        self._sim.step()
        self._drain_compiled_output()
        self._has_drive_snapshot = False

    def read_signal(self, name: str) -> Value:
        """Read a signal value.  Supports ``"MEM[idx]"`` syntax."""
        sid = self._signal_map.get(name)
        if sid is not None:
            return self._signal_value(sid)
        # Try memory array element: "MEM[idx]"
        if "[" in name and self._codegen is not None:
            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self._codegen.mem_map.get(mem_name)
            if mid is not None and name.endswith("]"):
                ew, depth = self._codegen.mem_info[mid]
                idx = int(name[bracket + 1 : -1])
                if 0 <= idx < depth:
                    v, m = self._sim.mem_read(mid, idx)
                    return Value.raw(v, ew, m) if mid in self._z_mems else Value(v, width=ew, mask=m)
        elif self._codegen is not None:
            # Whole-array reference (no index at all): a 2-D packed array
            # read as a single flat vector -- the mirror of the
            # whole-array write in `drive_signal` above.
            mid = self._codegen.mem_map.get(name)
            if mid is not None:
                ew, depth = self._codegen.mem_info[mid]
                if depth == 0:
                    return Value.x(0)
                elems = [self._sim.mem_read(mid, idx) for idx in range(depth)]
                if mid not in self._z_mems:
                    elems = [(v & ~m, m) for v, m in elems]
                result = Value.raw(elems[-1][0], ew, elems[-1][1])
                for v, m in reversed(elems[:-1]):
                    result = result.concat(Value.raw(v, ew, m))
                return result
        if "." in name and self._ref_ctx is not None and self._ref_evaluator is not None:
            self._sync_ref_ctx()
            if self._mem_map:
                self._sync_mem_to_ref()
            return self._ref_evaluator.eval(_identifier_from_name(name), self._ref_ctx)
        return Value.x(1)

    def signal_names(self) -> set[str]:
        """Return the set of all signal names in the simulation."""
        names = set(self._signal_map.keys())
        # Include memory array elements as individual signals
        if self._codegen is not None:
            for mem_name, mid in self._codegen.mem_map.items():
                _ew, depth = self._codegen.mem_info[mid]
                for idx in range(depth):
                    names.add(f"{mem_name}[{idx}]")
        return names

    # ── Event scheduling ─────────────────────────────────────────

    def schedule_at(self, time: int, proc: object) -> None:
        """Schedule a process/event at a specific simulation time."""
        self._schedule_event(time, proc)

    # ── Initial block execution ──────────────────────────────────

    def _execute_initial_blocks(self) -> bool:
        """Execute all initial blocks at t=0.

        Uses the reference executor for all initial blocks (both with
        and without timing). Timing blocks are started as coroutines
        and scheduled for later resumption.

        Returns True if $finish was encountered.
        """
        # (A `$finish` in one stops only that block: the others still run.)
        finished = False
        for i, block in enumerate(self._initial_blocks):
            if self._has_timing_block(block):
                finished |= self._execute_initial_with_timing(block, i)
            else:
                finished |= self._execute_initial_simple(block)

        # The NBA region after them: a timing-free block's nonblocking
        # assignment (`initial q <= 0;`) stayed in the reference executor's
        # queue and was never applied (a timed block's is, on each resume).
        if self._ref_executor.nba_queue:
            self._sync_ref_ctx()
            self._sync_mem_to_ref()
            self._ref_executor.apply_nba(self._ref_ctx)
            self._sync_from_ref_ctx()
            self._sync_mem_from_ref()

        # Wire VCD callback if $dumpvars was executed in an initial block
        self._wire_vcd_from_ref()

        return finished

    def _wire_vcd_from_ref(self) -> None:
        """Start the $dumpvars trace session, if an initial block requested
        one (see ``trace.start_dump``; change detection runs in the compiled
        module's ``trace_poll``)."""
        if self._ref_executor is not None:
            start_dump(self, self._ref_executor)

    def _has_timing_block(self, block) -> bool:
        """Check if an initial block body has timing controls."""
        return CythonCodegen._has_timing(block.body)

    def _execute_initial_simple(self, block) -> bool:
        """Execute an initial block without timing controls.

        Runs synchronously through the reference executor.
        Returns True if $finish was encountered.
        """
        self._sync_ref_ctx()
        self._sync_mem_to_ref()
        self._ref_executor.time = self._time
        try:
            self._ref_executor.execute(block.body, self._ref_ctx)
        except StopExecution:
            self._drain_display()
            self._sync_from_ref_ctx()
            self._sync_mem_from_ref()
            self._finish_requested = True
            return True
        self._drain_display()
        self._sync_from_ref_ctx()
        self._sync_mem_from_ref()
        return False

    def _execute_initial_with_timing(self, block, proc_id: int) -> bool:
        """Execute an initial block that contains timing controls.

        Delegates to ``CoroutineMixin._run_initial_coro``.
        Returns True if $finish was encountered.
        """
        return self._run_initial_coro(block.body, proc_id)

    # ── Always-with-timing fallback ──────────────────────────────

    def _schedule_always_with_timing(self, *, event_controlled: bool) -> None:
        """Start the always blocks with timing as coroutines: those with an
        event control (``always @(...)``), or those without (``always #5``)."""
        for i, block in enumerate(self._always_timing_blocks):
            if (bool(block.sensitivity_list) or starts_with_event_control(block.body)) == event_controlled:
                self._start_always_coro(_coroutine_body(block), i)

    # -- CoroutineMixin hooks --------------------------------------------------

    def _coro_get_sync_names(self, proc_id: int) -> set[str] | None:
        """Return signal names for targeted sync of always-with-timing blocks."""
        return self._always_timing_sync_names.get(proc_id)

    def _coro_get_initial_sync_names(self, proc_id: int) -> set[str] | None:
        """Return signal names for targeted sync of initial blocks."""
        return self._initial_sync_names.get(proc_id)

    def _coro_sync_in(self, names: set[str] | None = None) -> None:
        self._sync_ref_ctx(names)
        if self._mem_map:
            self._sync_mem_to_ref()
        self._ref_executor.time = self._time

    def _coro_sync_out(self, names: set[str] | None = None) -> None:
        self._drain_display()
        self._sync_from_ref_ctx(names)
        if self._mem_map:
            self._sync_mem_from_ref()

    def _coro_post_resume(self) -> None:
        self._wire_vcd_from_ref()
        # Refresh the data snapshot so sequential RHS reads see coro-driven values,
        # while preserving pre-timestep clock snapshot for correct edge detection.
        if hasattr(self._sim, "refresh_data_snapshot"):
            self._sim.refresh_data_snapshot()

    # ── Simulation control ───────────────────────────────────────

    def ensure_bootstrapped(self) -> bool:
        """Run t=0 ``initial`` blocks and schedule timing-control ``always``
        blocks as coroutines, exactly once per scheduler instance.

        Callers that drive the design and step it (``run()``) or that skip
        the event queue entirely in favor of ``batch_run()`` (see
        ``Simulator.run_cycles()``) both need this to happen before the
        first real activity -- factored out here so both paths share one
        implementation instead of duplicating the bootstrap sequence.

        Returns:
            ``True`` if ``$finish``/``$fatal`` fired during initial-block
            execution (the caller should stop immediately, matching
            ``run()``'s own early-return on this same condition).
        """
        if self._bootstrapped:
            return False
        # The t=0 snapshot: after any drive() before this (not an edge, as in
        # reference and vm -- a forked Clock's first fall from x included),
        # before the initial blocks (whose changes are: `initial clk = 0;` is
        # a negedge from x; they used to run at construction, before any
        # snapshot). Then what they wrote, for clocked blocks' right-hand
        # sides (`refresh_data_snapshot` keeps the edge signals' snapshot).
        # (A drive's continuous fan-out -- port wiring, `u.rst_n = rst_n` --
        # is a starting value too: settled first, or the first step took the
        # port net's x->0 for a `negedge rst_n`. Reference doesn't.)
        if not self._combo_bootstrapped:
            self._mark_constant_driven()
            self._sim.settle_conts_keep_marks()
        self._sim.snapshot()
        self._has_drive_snapshot = True
        # (Coroutine `always @(...)` blocks start first, waiting before
        # anything has changed, as on reference: started after the initial
        # blocks, `always @(negedge clk)` running as a coroutine -- for its
        # `$fscanf` -- missed an initial block's `clk = 0` (ivtest pr2029336),
        # and started after the refresh, which settles continuous assigns,
        # `always @(c) #5 d = c;` took `assign c = a;`'s t=0 update for its
        # starting value; time1/time3. An `always #10 ...` starts after the
        # initial blocks, as on reference and Icarus: its delay ends after an
        # initial block's `#10` (pr243).)
        self._schedule_always_with_timing(event_controlled=True)
        self._sim.run_initials()  # (the natively compiled ones, first)
        if self._execute_initial_blocks():
            self._finish_requested = True
        if hasattr(self._sim, "refresh_data_snapshot"):
            self._sim.refresh_data_snapshot()
        self._schedule_always_with_timing(event_controlled=False)
        self._bootstrapped = True
        return self._finish_requested

    def run(self, *, max_time: int = 1_000_000) -> None:
        """Run the full event loop to completion."""
        self._stopped = False
        if self._bootstrapped and self._finish_requested:
            return

        # (The t=0 snapshot: see ensure_bootstrapped. A `$finish` there still
        # completes the t=0 step below.)
        self.ensure_bootstrapped()

        # Bootstrap / re-bootstrap: run delta loop to settle continuous assigns.
        # This must run on every run() call so that external drive() changes
        # propagate through combinational logic.
        # If drive_signal() already took a snapshot, reuse it for correct
        # edge detection (stale values captured before the drive).
        if not self._has_drive_snapshot:
            self._sim.snapshot()
        self._has_drive_snapshot = False
        if not self._combo_bootstrapped:
            # Every continuous assign / combinational block runs once at
            # t=0 (as in reference/vm, and settle()'s own bootstrap): the
            # delta loop only triggers everything when NOTHING is dirty, so
            # with any initializer dirty, `wire [2:0] w4 = w2` stayed at its
            # initial all-x when w2 itself stayed x (no change to propagate).
            # Edges compare against the snapshot, so this fires none.
            self._combo_bootstrapped = True
            # (Only continuous assigns and always_comb/always_latch run
            # regardless; an `always @*` waits for its first change.)
            self._sim.request_boot()
        self._sim.step()
        self._drain_compiled_output()
        if self._sim.is_finished() or self._finish_requested:
            self._stopped = True

        # Fire time-step callback at t=0
        if self._on_time_step is not None:
            self._on_time_step(self)

        # (A coroutine's `@(...)`/`wait` the start-up changes fired.)
        if not self._stopped:
            self._coro_poll_waits(first=True)
        self._coro_postponed(final=self._stopped)

        while self._event_queue and not self._stopped:
            ev = self._event_queue[0]
            if ev.time > max_time:
                break
            self._time = ev.time
            self._sim.set_time(self._time)

            # Snapshot current signal values BEFORE applying events
            self._sim.snapshot()

            # Process all events at current time
            # (A `$finish` stops only its own process: the step's other events
            # and the delta loop below still run.)
            # (The step's NBAs after all of its events.)
            if self._coro_run_step_events(self._pop_events_at(self._time), keep_nba=True):
                self._stopped = True

            # The events' drive_signal() calls (e.g. the clock toggle) took
            # this step's pre-edge snapshot; the delta loop below consumes
            # it (as in run_step). Left set, a later drive() between run()
            # calls reused this now-stale snapshot (clock still low in it),
            # so the next run() re-detected the last posedge and fired
            # every posedge process a second time.
            self._has_drive_snapshot = False

            if self._stopped:
                # $finish: run final delta loop and VCD snapshot
                self._coro_commit_held_nba()
                self._sim.step()
                self._drain_compiled_output()
                if self._on_time_step is not None:
                    self._on_time_step(self)
                self._coro_postponed(final=True)
                break

            # Run delta loop after events
            if self._step_deltas():
                self._stopped = True
            self._drain_compiled_output()
            if self._sim.is_finished() or self._stopped:
                self._stopped = True
                if self._on_time_step is not None:
                    self._on_time_step(self)
                self._coro_postponed(final=True)
                break

            # Fire time-step callback
            if self._on_time_step is not None:
                self._on_time_step(self)

            # (Coroutines whose `@(...)`/`wait` fired: resumed at this time, next iteration.)
            self._coro_poll_waits()
            self._coro_postponed()

        if self._stopped:
            self._finish_requested = True
            self._event_queue.clear()
        if self._ref_executor is not None:
            flush_dump(self._ref_executor)

    def simulation_ended(self) -> bool:
        """Whether nothing is left to run: ``$finish`` ran or no event remains."""
        return not self._event_queue or self._sim.is_finished() or self._finish_requested

    def run_final_blocks(self, blocks: list) -> None:
        """Run the bodies of final blocks, in order, at the current time, on
        the reference executor (as a simple initial block): a ``$finish`` in
        one ends them all (IEEE 1800 9.2.3)."""
        for block in blocks:
            if self._execute_initial_simple(block):
                break

    def run_step(self) -> bool:
        """Advance one time step. Returns True if events remain."""
        if not self._event_queue or self._sim.is_finished() or self._finish_requested:
            # (After `$finish` the time stays, as on vm.)
            return False

        next_time = self._event_queue[0].time
        self._time = next_time
        self._sim.set_time(self._time)

        # Preserve any pre-drive snapshot from drive_signal(); only take a fresh
        # snapshot if no external drive has happened since the last step.
        if not self._has_drive_snapshot:
            self._sim.snapshot()

        # Process all events at this time
        # (A `$finish` stops only its own process: the step's other events
        # and the delta loop still run, then the simulation stops.)
        if self._coro_run_step_events(self._pop_events_at(self._time), keep_nba=True):
            self._finish_requested = True

        # Consume the snapshot: clear flag before the delta loop runs
        self._has_drive_snapshot = False

        # Refresh data-signal snapshot so that externally-driven signals
        # (a, b, sh, etc.) are visible to sequential RHS reads at their
        # post-drive values, while the pre-event clock value is preserved
        # for correct posedge/negedge detection.
        if hasattr(self._sim, "refresh_data_snapshot"):
            self._sim.refresh_data_snapshot()

        # Run delta loop
        if self._step_deltas():
            self._finish_requested = True
        self._drain_compiled_output()
        if self._sim.is_finished() or self._finish_requested:
            self._stopped = True
            self._finish_requested = True
            self._event_queue.clear()
            if self._on_time_step is not None:
                self._on_time_step(self)
            self._coro_postponed(final=True)
            return False

        # Fire time-step callback
        if self._on_time_step is not None:
            self._on_time_step(self)

        self._coro_poll_waits()  # (resumed at this time, next step)
        self._coro_postponed()
        return True

    def _execute_event(self, payload: object) -> bool:
        """Execute a single event. Returns True if simulation should stop."""
        if isinstance(payload, tuple):
            if len(payload) == 3 and payload[0] == "clock_toggle":  # noqa: PLR2004
                _, sig_name, value = payload
                self.drive_signal(sig_name, value)
                return False

            if len(payload) == 2 and payload[0] == "initial_coro":  # noqa: PLR2004
                return self._resume_initial_coro(payload[1])

            if len(payload) == 2 and payload[0] == "always_coro":  # noqa: PLR2004
                return self._resume_always_coro(payload[1])

        return False

    # ── Bulk memory I/O ──────────────────────────────────────────────

    def load_memory(self, name: str, data) -> None:
        """Bulk-load a named DSL memory from a sequence or numpy array."""
        if self._codegen is None:
            raise RuntimeError("CompiledScheduler not yet elaborated.")
        mid = self._codegen.mem_map.get(name)
        if mid is None:
            raise ValueError(f"Unknown memory {name!r}. Available: {list(self._codegen.mem_map)}")
        ew, _depth = self._codegen.mem_info[mid]
        value_mask = (1 << ew) - 1
        for i, v in enumerate(data):
            v = int(v) & value_mask
            if ew > 64:
                self._sim.mem_write_wide(mid, i, v, 0)
            else:
                self._sim.mem_write(mid, i, _to_i64(v), _to_i64(0))

    def dump_memory(self, name: str, count: int) -> list[int]:
        """Read *count* elements from a named DSL memory and return as a list."""
        if self._codegen is None:
            raise RuntimeError("CompiledScheduler not yet elaborated.")
        mid = self._codegen.mem_map.get(name)
        if mid is None:
            raise ValueError(f"Unknown memory {name!r}. Available: {list(self._codegen.mem_map)}")
        result = []
        for i in range(count):
            v, _ = self._sim.mem_read(mid, i)
            result.append(int(v))
        return result

    def batch_run(
        self,
        cycles: int,
        clock_name: str,
        clock_period: int = 10,
        events: list[tuple[int, str, int]] | None = None,
    ) -> int:
        """Run *cycles* full clock cycles entirely in C.

        Each cycle consists of a posedge (clk→1) + delta-loop then a
        negedge (clk→0) + delta-loop, all executed inside the compiled
        extension with ``nogil``.

        Args:
            cycles: Number of full clock cycles to execute.
            clock_name: Name of the clock signal to toggle.
            clock_period: Period of one full clock cycle in time units.
            events: Optional list of ``(cycle, signal_name, value)`` tuples.
                Applied before the posedge of the given cycle.  Must be
                sorted by cycle number.

        Returns:
            Number of cycles actually completed.
        """
        clk_sid = self._signal_map.get(clock_name)
        if clk_sid is None:
            raise ValueError(f"Unknown clock signal: {clock_name!r}")

        # If drive_signal() took a snapshot since the last step (i.e. there
        # are pending bench-side drives that haven't propagated through
        # continuous assigns yet), settle those drives first using the
        # captured snapshot. This ensures edge detection on the driven
        # signal works correctly (e.g. a posedge on a bench reset reaches
        # any always block sensitive to it) AND that downstream port wiring
        # (e.g. DUT rst port driven by bench rst reg via a cont_assign) is
        # current before the first posedge snapshot inside batch_run.
        # (The first activity: the initial blocks and the t=0 snapshot --
        # simple initial blocks used to run at construction -- then the
        # start-up boot, as in run().)
        if self.ensure_bootstrapped():
            return 0
        if not self._combo_bootstrapped:
            self._combo_bootstrapped = True
            self._sim.request_boot()
            self._has_drive_snapshot = True
        if self._has_drive_snapshot:
            self._sim.step()
            self._drain_compiled_output()
            self._has_drive_snapshot = False

        sig_events: list[tuple[int, int, int]] = []  # (cycle, sid, val)
        mem_events: list[tuple[int, int, int, int]] = []  # (cycle, mid, addr, val)
        if events:
            # Split into plain-signal events (the pre-existing case, a
            # direct `self._signal_map` hit) and memory-element events
            # (name has a "MEM[idx]" shape, e.g. a wide AXI-Stream `tdata`
            # bus modeled as a 2-D packed array and addressed element-wise
            # -- `read_signal`'s existing "MEM[idx]" fallback resolves the
            # same shape for reads; this is that same addressing scheme's
            # write-side, extended into `batch_run`'s C-level event loop
            # so a whole beat's worth of per-lane writes can be scheduled
            # without any per-event Python call). Only narrow (<=64-bit)
            # memory elements are supported here -- see
            # `_gen_compiled_sim`'s `batch_run` codegen for why.
            for cycle, name, val in events:
                sid = self._signal_map.get(name)
                if sid is not None:
                    sig_events.append((cycle, sid, val))
                    continue
                mid = addr = None
                if "[" in name and self._codegen is not None and name.endswith("]"):
                    bracket = name.index("[")
                    mid = self._codegen.mem_map.get(name[:bracket])
                    if mid is not None:
                        addr = int(name[bracket + 1 : -1])
                if mid is None:
                    raise ValueError(f"batch_run: unknown event target signal {name!r}")
                elem_w, depth = self._codegen.mem_info[mid]
                if not (0 <= addr < depth):
                    raise ValueError(f"batch_run: memory element index out of range: {name!r}")
                if elem_w > 64:
                    raise ValueError(f"batch_run: wide (>64-bit) memory element events aren't supported yet: {name!r}")
                mem_events.append((cycle, mid, addr, val))

        # Active trace sessions (sim/trace.py): record changes in C at each
        # edge, drained to the sessions after each call. The C loop stops
        # early (at a cycle boundary) when its buffer is full; resume from
        # there, with event cycle numbers rebased.
        hub = self._trace_hub
        recording = hub is not None and hub.compiled_sim is self._sim
        if recording:
            hub.dispatch(self._time, hub._poll())
            self._sim.trace_record_begin(_TRACE_RECORD_CAP)
        done = 0
        try:
            while True:
                kwargs = self._batch_event_kwargs(sig_events, mem_events, done)
                completed = self._sim.batch_run(cycles - done, clk_sid, **kwargs, t0=self._time, period=clock_period)
                done += completed
                if self._sim.is_finished():
                    # Stopped mid-cycle by $finish: time stays at that edge.
                    self._time = self._sim.get_time()
                    if recording:
                        self._drain_compiled_output()
                        hub.dispatch_recorded(self._sim.trace_drain())
                    break
                self._time += completed * clock_period
                if not recording:
                    break
                stopped_full = self._sim.trace_record_full()  # trace_drain() clears it
                # Display output first: a $error/$fatal in this chunk is then
                # pending in capture sessions when the records stream in, and
                # takes effect in time order (CaptureSession._on_severity).
                self._drain_compiled_output()
                hub.dispatch_recorded(self._sim.trace_drain())
                if done >= cycles or not stopped_full:
                    break
        finally:
            if recording:
                self._sim.trace_record_end()
        self._sim.set_time(self._time)
        return done

    @staticmethod
    def _batch_event_kwargs(
        sig_events: list[tuple[int, int, int]], mem_events: list[tuple[int, int, int, int]], offset: int
    ) -> dict[str, object]:
        """``CompiledSim.batch_run`` event arguments for the events at or
        after cycle *offset*, renumbered from 0."""
        import array

        kwargs: dict[str, object] = {}
        sig = [(c - offset, sid, v) for c, sid, v in sig_events if c >= offset]
        mem = [(c - offset, mid, a, v) for c, mid, a, v in mem_events if c >= offset]
        if sig:
            kwargs["n_events"] = len(sig)
            kwargs["ev_cycles"] = array.array("i", [e[0] for e in sig])
            kwargs["ev_sids"] = array.array("i", [e[1] for e in sig])
            kwargs["ev_vals"] = array.array("q", [e[2] for e in sig])
        if mem:
            kwargs["n_mem_events"] = len(mem)
            kwargs["ev_mem_cycles"] = array.array("i", [e[0] for e in mem])
            kwargs["ev_mem_mids"] = array.array("i", [e[1] for e in mem])
            kwargs["ev_mem_addrs"] = array.array("i", [e[2] for e in mem])
            kwargs["ev_mem_vals"] = array.array("q", [e[3] for e in mem])
        return kwargs


# ── EvalContext wrapper ──────────────────────────────────────────────


class _CompEvalContext:
    """EvalContext-like wrapper over compiled sim for testbench access.

    The testbench code and validation harnesses access ``sched.ctx._signals``
    as a dict. This wrapper translates dict operations to compiled sim calls.
    """

    __slots__ = ("_codegen", "_sig_widths", "_signal_map", "_signals", "_sim", "_z_mems", "_z_sids")

    def __init__(  # noqa: PLR0913
        self,
        signal_map: dict[str, int],
        sig_widths: list[int],
        sim,
        codegen=None,
        z_sids: set[int] | None = None,
        z_mems: set[int] | None = None,
    ) -> None:
        self._signal_map = signal_map
        self._sig_widths = sig_widths
        self._sim = sim
        self._codegen = codegen
        self._z_sids = z_sids or set()  # (see CompiledScheduler._signal_value)
        self._z_mems = z_mems or set()
        self._signals = _CompSignalDict(signal_map, sig_widths, sim, self._z_sids)

    def read_signal(self, name: str) -> Value:
        sid = self._signal_map.get(name)
        if sid is not None:
            if self._sig_widths[sid] > 64:
                v, m = self._sim.read_wide(sid)
            else:
                v, m = self._sim.read(sid)
            if sid not in self._z_sids:
                v &= ~m
            return Value.raw(v, self._sig_widths[sid], m)
        # Try memory array element: "MEM[idx]"
        if "[" in name and self._codegen is not None:
            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self._codegen.mem_map.get(mem_name)
            if mid is not None and name.endswith("]"):
                ew, depth = self._codegen.mem_info[mid]
                idx = int(name[bracket + 1 : -1])
                if 0 <= idx < depth:
                    v, m = self._sim.mem_read(mid, idx)
                    return Value.raw(v, ew, m) if mid in self._z_mems else Value(v, width=ew, mask=m)
        return Value.x(1)

    def write_signal(self, name: str, value: Value) -> None:
        sid = self._signal_map.get(name)
        if sid is not None:
            if self._sig_widths[sid] > 64:
                self._sim.drive_wide(sid, value.val, value.mask)
            else:
                self._sim.drive(sid, _to_i64(value.val), _to_i64(value.mask))
            return
        if "[" in name and self._codegen is not None and name.endswith("]"):
            bracket = name.index("[")
            mem_name = name[:bracket]
            mid = self._codegen.mem_map.get(mem_name)
            if mid is None:
                return
            ew, depth = self._codegen.mem_info[mid]
            idx = int(name[bracket + 1 : -1])
            if not 0 <= idx < depth:
                return
            if ew > 64:
                self._sim.mem_write_wide(mid, idx, int(value.val), int(value.mask))
            else:
                self._sim.mem_write(mid, idx, _to_i64(value.val), _to_i64(value.mask))


class _CompSignalDict(SignalDictBase):
    """Dict-like wrapper over compiled sim signal arrays.

    Provides the ``_signals`` interface expected by VCD recording and
    validation harnesses that access ``sched.ctx._signals``.
    """

    __slots__ = ("_sig_widths", "_signal_map", "_sim", "_z_sids")

    def __init__(self, signal_map: dict[str, int], sig_widths: list[int], sim, z_sids: set[int] | None = None) -> None:
        self._signal_map = signal_map
        self._sig_widths = sig_widths
        self._sim = sim
        self._z_sids = z_sids or set()  # (see CompiledScheduler._signal_value)

    def _sig_map(self) -> dict[str, int]:
        return self._signal_map

    def _read_sid(self, sid: int) -> tuple[int, int, int]:
        if self._sig_widths[sid] > 64:
            v, m = self._sim.read_wide(sid)
        else:
            v, m = self._sim.read(sid)
        if sid not in self._z_sids:
            v &= ~m
        return (v, m, self._sig_widths[sid])

    def _write_sid(self, sid: int, val: int, mask: int) -> None:
        if self._sig_widths[sid] > 64:
            self._sim.drive_wide(sid, val, mask)
        else:
            self._sim.drive(sid, _to_i64(val), _to_i64(mask))


def _coroutine_body(block: AlwaysBlock) -> Statement:
    """What a timing-fallback always block's coroutine runs: a timed block's
    own body, an untimed one's wrapped in its sensitivity."""
    return timed_always_body(block) if CythonCodegen._has_timing(block.body) else reference_always_body(block)
