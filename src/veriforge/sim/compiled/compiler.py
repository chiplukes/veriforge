"""Runtime .pyx → .so/.pyd compilation with caching.

Compiles Cython source strings into importable extension modules at runtime.
Compiled binaries are cached by a hash of the source, Python version, Cython
version, and platform tag so that subsequent runs skip compilation.

Cache location
--------------
By default, compiled extensions are stored in ``.cycache/`` under the current
working directory.  Override with the ``VERIFORGE_COMPILE_CACHE``
environment variable::

    VERIFORGE_COMPILE_CACHE=/tmp/my_cache uv run pytest ...

Cache invalidation
------------------
The cache key is a SHA-256 hash of:

* The generated .pyx source (which embeds module structure and signal layout).
* The installed Cython version.
* The Python platform tag (version, OS, architecture).
* ``_CACHE_VERSION`` — bumped manually whenever codegen changes break existing .pyd files.
* Normalized codegen/build options and compiler/linker environment settings.

The compiled_scheduler also hashes the package's Python/grammar sources and
codegen templates into the elaboration cache key (``_codegen_infra_hash``), so
implementation changes invalidate elaboration entries on the next run.

Disabling caching
-----------------
Set ``VERIFORGE_NO_COMPILE_CACHE=1`` to bypass the cache entirely.
Every call to ``compile_pyx`` will recompile from scratch.  Useful for
debugging codegen changes without manually clearing the cache.

Clearing the cache
------------------
Call ``CythonCompiler().clear_cache()`` to remove all cached extensions::

    from veriforge.sim.compiled.compiler import CythonCompiler
    removed = CythonCompiler().clear_cache()
    print(f"Removed {removed} cache entries")

If a cached extension fails to load, the stale entry is automatically removed
and the module is recompiled.

Usage
-----
    compiler = CythonCompiler()
    mod = compiler.compile_pyx(pyx_source, "my_module")
    result = mod.my_function(42)
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from collections.abc import Iterable
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import time

from veriforge._env import get_env

try:
    from filelock import FileLock as _FileLock
except ImportError:  # pragma: no cover — filelock is a test/bench dep
    _FileLock = None  # type: ignore[assignment,misc]

log = logging.getLogger(__name__)

# Bump this whenever the codegen framework changes in a way that
# makes previously cached .pyd/.so files incompatible.
_CACHE_VERSION = "6"


def _progress_enabled() -> bool:
    """Whether to print elaborate/compile progress to stderr.

    On by default -- a cache-miss compiled-engine build can silently take
    anywhere from seconds to several minutes (large designs with many
    generate-loop instances or many separate modules combine into one
    monolithic .pyx/.c file, and neither Cython's translation pass nor the
    C compiler's own pass scale linearly with total generated code size),
    and a silent terminal for that whole span is easy to mistake for a
    hang. Set ``VERIFORGE_QUIET_BUILD=1`` to suppress.
    """
    return get_env("QUIET_BUILD") not in ("1", "true", "True")


def _report_progress(message: str) -> None:
    if _progress_enabled():
        print(f"[veriforge] {message}", file=sys.stderr, flush=True)


def _report_build_progress(elapsed: float, phase: str = "Cython/C compiler") -> None:
    _report_progress(f"  ... still compiling ({phase}), {elapsed:.0f}s elapsed")


# cm:3d7f4b
def _build_timeout() -> float:
    """Whole-build deadline in seconds; zero explicitly disables the deadline.

    Timeout policy does not affect generated code or binary cache identity.
    """
    raw = get_env("COMPILE_TIMEOUT", "3600")
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        raise ValueError(
            "VERIFORGE_COMPILE_TIMEOUT must be a finite nonnegative number of seconds (0 disables it)"
        ) from None
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("VERIFORGE_COMPILE_TIMEOUT must be a finite nonnegative number of seconds (0 disables it)")
    return timeout


_C_INT_LITERAL = re.compile(r"(?<![\w.])(0[xX][0-9a-fA-F]+|[0-9]+)[uUlL]*(?![\w.])")
_C_NON_CODE = re.compile(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.S)


def oversized_literals(c_source: str) -> list[str]:  # cm:3d7f4c
    """Lines of Cython-generated C holding an integer literal above 64 bits (comments and strings skipped).

    C has no such constant: MSVC rejects it (error C2177) and gcc truncates it. Cython builds a big literal in a
    Python-object expression from a string, so only one it puts in C shows up here: a literal cast to, assigned to
    or passed as a C integer (`<uint64_t>0x1FF...` in the .pyx), always an emitter treating a wider-than-64-bit
    value as one word (`{d[767:0]} = src` wrote a 768-bit mask).
    """
    code = _C_NON_CODE.sub(lambda m: "\n" * m.group().count("\n"), c_source)
    return [
        line.strip()[:200]
        for line in code.splitlines()
        if any(int(m.group(1), 0) >> 64 for m in _C_INT_LITERAL.finditer(line))
    ]


class _nullctx:
    """No-op context manager — used when filelock is not available."""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


def _default_cache_dir() -> str:
    """Return the default cache directory for compiled extensions.

    Resolution order:
    1. ``VERIFORGE_COMPILE_CACHE`` environment variable (legacy ``VERILOG_TOOLS_COMPILE_CACHE`` still
       works but emits a deprecation warning).
    2. ``.cycache/`` under the current working directory.
    """
    env = get_env("COMPILE_CACHE")
    if env:
        return env
    return os.path.join(os.getcwd(), ".cycache")


def _cython_version() -> str:
    """Return installed Cython version string, or '' if unavailable."""
    try:
        import Cython

        return Cython.__version__
    except ImportError:
        return ""


def _platform_tag() -> str:
    """Return a platform tag for cache keying."""
    return f"{sys.platform}-{platform.machine()}-py{sys.version_info.major}.{sys.version_info.minor}"


# cm:f25b91
def _build_configuration() -> bytes:
    """Fingerprint effective codegen/build options for both cache layers."""
    from ._codegen_utils import delta_engine_mode
    from ._families import family_min
    from ._helpers import helper_mode
    from ._sharing import sharing_enabled
    from ._snapshots import snapshot_mode

    def positive_option(name: str, default: int | None) -> int | None:
        raw = get_env(name)
        value = int(raw) if raw else default
        if value is not None and value < 1:
            raise ValueError(f"VERIFORGE_{name} must be positive")
        return value

    options = {
        "split": get_env("COMPILE_SPLIT", "0") in ("1", "true", "True"),
        "delta_engine": delta_engine_mode(),
        "helpers": helper_mode(),
        "snapshots": snapshot_mode(),
        "share_processes": sharing_enabled(),
        "family_min": family_min(),
        "compile_jobs": positive_option("COMPILE_JOBS", 4),
        "compile_memory_mb": positive_option("COMPILE_MEMORY_MB", None),
        "compile_worker_memory_mb": positive_option("COMPILE_WORKER_MEMORY_MB", 1024),
        "check_mem_snapshot": get_env("CHECK_MEM_SNAPSHOT", "0") == "1",
        "toolchain": {
            name: os.environ.get(name, "")
            for name in (
                "CC",
                "CXX",
                "CFLAGS",
                "CXXFLAGS",
                "CPPFLAGS",
                "LDFLAGS",
                "LDSHARED",
                "CL",
                "_CL_",
                "LINK",
                "LIB",
                "INCLUDE",
            )
        },
    }
    return json.dumps(options, sort_keys=True, separators=(",", ":")).encode("utf-8")


# A generated function with more C conditional expressions (`a if c else
# b` lines) than this is compiled at -O1.
_LIGHT_OPTIMIZATION_CONDITIONALS = 800


def _needs_light_optimization(paths: Iterable[str]) -> bool:
    """Whether a generated function has more than
    `_LIGHT_OPTIMIZATION_CONDITIONALS` conditional-expression lines. gcc's
    -O3 time and memory grow faster than linearly with them in one function:
    ivtest br_gh330's two 256-way `?:` functions (1024 such lines each) ran
    the C compiler out of memory (over 7 GB, more than 10 minutes); at -O1
    they build in about 9 s. (Of about 3900 cached designs, corpora and
    examples, the most in any other function was 536.)"""
    for path in paths:
        count = 0
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith(("cdef ", "cpdef ", "def ")):
                        count = 0
                    elif " if " in line and " else " in line:
                        count += 1
                        if count > _LIGHT_OPTIMIZATION_CONDITIONALS:
                            return True
        except OSError:
            continue
    return False


def _cache_key(source: str) -> str:
    """Compute a cache key from source + environment + framework version."""
    return _cache_key_from_source_hash(hashlib.sha256(source.encode("utf-8")).hexdigest())


def _cache_key_from_source_hash(source_sha256_hex: str) -> str:
    """Compute a cache key from a pre-computed source SHA-256 hex digest.

    This is the streaming-codegen equivalent of :func:`_cache_key`: it takes
    the raw SHA-256 of the ``.pyx`` source bytes (as returned by
    :meth:`~.codegen.CythonCodegen.generate_to_file`) and mixes in the same
    environment fingerprint so that recompilation is triggered whenever Cython,
    the platform, or the cache schema changes.
    """
    h = hashlib.sha256()
    h.update(bytes.fromhex(source_sha256_hex))
    h.update(_cython_version().encode("utf-8"))
    h.update(_platform_tag().encode("utf-8"))
    h.update(_CACHE_VERSION.encode("utf-8"))
    h.update(_build_configuration())
    return h.hexdigest()[:16]


def _fresh_build_key(key: str) -> str:
    # A loaded Windows DLL cannot be overwritten. Uncached builds need their
    # own binary path rather than trying to replace a warm cache's extension.
    return hashlib.sha256(key.encode("ascii") + os.urandom(16)).hexdigest()[:16]


def _module_name_key(module_name: str) -> str:
    """Return a compact stable token for *module_name*.

    The full module name can be very long for parametrized compiled tests,
    which pushes Windows linker artifact paths over the filesystem limit once
    setuptools adds nested build directories and ABI suffixes.
    """
    return hashlib.sha256(module_name.encode("utf-8")).hexdigest()[:8]


def _keyed_module_name(module_name: str, key: str) -> str:
    """Return the compact deterministic extension module name for a cache key."""
    return f"vtc_{_module_name_key(module_name)}_{key}"


def _find_extension(directory: str, module_name: str) -> str | None:
    """Find a compiled extension file (.pyd or .so) in directory."""
    if not os.path.isdir(directory):
        return None
    for fname in os.listdir(directory):
        # Match module_name.cpython-312-x86_64-linux-gnu.so or module_name.pyd
        if fname.startswith(module_name) and (fname.endswith(".pyd") or fname.endswith(".so")):
            return os.path.join(directory, fname)
    return None


class CythonCompiler:  # cm:3d7f4a
    """Compile .pyx source strings to importable Python extension modules.

    Builds have a one-hour wall-clock timeout by default. Set
    ``VERIFORGE_COMPILE_TIMEOUT`` to seconds, or ``0`` for no timeout.

    Args:
        cache_dir: Directory for compiled extension cache.
                   Defaults to ``.cycache/`` under the current working
                   directory.
                    Override via ``VERIFORGE_COMPILE_CACHE`` env var.
    """

    __slots__ = ("_cache_dir",)

    def __init__(self, cache_dir: str | None = None) -> None:
        self._cache_dir = cache_dir or _default_cache_dir()

    @property
    def cache_dir(self) -> str:
        return self._cache_dir

    def compile_pyx(self, source: str, module_name: str) -> object:
        """Compile a .pyx source string and return the imported module.

        If a cached build exists for this source + environment, it is
        loaded directly without recompilation.  If loading a cached
        extension fails, the stale entry is removed and recompiled.

        Set ``VERIFORGE_NO_COMPILE_CACHE=1`` to skip caching entirely.

        Args:
            source:      Complete .pyx file contents.
            module_name: Python module name for the extension.

        Returns:
            The imported extension module.

        Raises:
            RuntimeError: If Cython or a C compiler is not available,
                          or if compilation fails.
        """
        no_cache = get_env("NO_COMPILE_CACHE", "") == "1"

        key = _cache_key(source)
        if no_cache:
            key = _fresh_build_key(key)
        # Use key in the actual module name to allow multiple versions to coexist
        keyed_name = _keyed_module_name(module_name, key)
        build_dir = os.path.join(self._cache_dir, keyed_name)
        needs_compiled_sim = "CompiledSim" in source

        # Acquire a per-module file lock so that concurrent workers (e.g.
        # pytest-xdist) never compile the same module simultaneously.  A second
        # worker that arrives while the first is compiling will block here,
        # then find a warm cache entry after the lock is released.
        lock_path = build_dir + ".lock"
        os.makedirs(self._cache_dir, exist_ok=True)
        lock_ctx = _FileLock(lock_path) if _FileLock is not None else None

        with lock_ctx if lock_ctx is not None else _nullctx():
            # Check cache (unless caching is disabled)
            if not no_cache:
                cached = _find_extension(build_dir, keyed_name)
                if cached is not None:
                    try:
                        mod = self._import_extension(cached, keyed_name)
                        if needs_compiled_sim and not hasattr(mod, "CompiledSim"):
                            raise AttributeError(
                                f"Cached module {keyed_name} is missing CompiledSim "
                                f"— cache entry is corrupt, forcing recompile"
                            )
                        log.debug("Cache hit: %s", cached)
                        return mod
                    except Exception as e:
                        log.warning("Stale/corrupt cache entry %s — removing and recompiling: %s", keyed_name, e)
                        self._remove_build_dir(build_dir)

            # Cache miss (or no-cache mode) — compile
            log.info("Compiling %s (cache key %s)", module_name, key)
            self._remove_build_dir(build_dir)
            os.makedirs(build_dir, exist_ok=True)

            pyx_path = os.path.join(build_dir, f"{keyed_name}.pyx")
            with open(pyx_path, "w", encoding="utf-8") as f:
                f.write(source)

            # Delete any stale .c file so cythonize is forced to regenerate it.
            # Without this, cythonize may skip Cython if the .c has the same
            # modification timestamp as the just-written .pyx (Windows 1-second
            # timestamp granularity) and produce a .pyd without CompiledSim.
            c_path = os.path.join(build_dir, f"{keyed_name}.c")
            if os.path.exists(c_path):
                try:
                    os.remove(c_path)
                except OSError:
                    pass

            setup_source = self._generate_setup_py(keyed_name, build_dir=build_dir)
            setup_path = os.path.join(build_dir, "setup.py")
            with open(setup_path, "w", encoding="utf-8") as f:
                f.write(setup_source)

            self._run_build(build_dir)

            ext_path = _find_extension(build_dir, keyed_name)
            if ext_path is None:
                raise RuntimeError(
                    f"Compilation succeeded but no extension found in {build_dir}. "
                    f"Expected {keyed_name}.pyd or {keyed_name}*.so"
                )

            mod = self._import_extension(ext_path, keyed_name)
            if needs_compiled_sim and not hasattr(mod, "CompiledSim"):
                raise RuntimeError(
                    f"Compiled module {keyed_name} is missing CompiledSim. "
                    f"The Cython source may have been truncated during translation. "
                    f"Try deleting {build_dir!r} and rerunning."
                )
            return mod

    def compile_pyx_file(self, pyx_path: str, source_sha256_hex: str, module_name: str) -> object:
        """Compile a .pyx file already on disk; return the imported extension module.

        This is the streaming-codegen counterpart of :meth:`compile_pyx`.  The
        caller has already written the ``.pyx`` to *pyx_path* (e.g. via
        :meth:`~.codegen.CythonCodegen.generate_to_file`) and computed its
        SHA-256 digest.  The same cache logic as :meth:`compile_pyx` applies.

        On a cache miss the file at *pyx_path* is **copied** into the build
        directory (the caller retains the original and is responsible for any
        cleanup).

        Args:
            pyx_path:          Path to the ``.pyx`` file on disk.
            source_sha256_hex: Hex SHA-256 digest of the source, as returned
                               by :meth:`~.codegen.CythonCodegen.generate_to_file`.
            module_name:       Python module name for the extension.

        Returns:
            The imported extension module.

        Raises:
            RuntimeError: If Cython or a C compiler is not available, or if
                          compilation fails.
        """
        no_cache = get_env("NO_COMPILE_CACHE", "") == "1"

        key = _cache_key_from_source_hash(source_sha256_hex)
        if no_cache:
            key = _fresh_build_key(key)
        keyed_name = _keyed_module_name(module_name, key)
        build_dir = os.path.join(self._cache_dir, keyed_name)

        lock_path = build_dir + ".lock"
        os.makedirs(self._cache_dir, exist_ok=True)
        lock_ctx = _FileLock(lock_path) if _FileLock is not None else None

        with lock_ctx if lock_ctx is not None else _nullctx():
            if not no_cache:
                cached = _find_extension(build_dir, keyed_name)
                if cached is not None:
                    try:
                        mod = self._import_extension(cached, keyed_name)
                        if not hasattr(mod, "CompiledSim"):
                            raise AttributeError(
                                f"Cached module {keyed_name} is missing CompiledSim "
                                f"— cache entry is corrupt, forcing recompile"
                            )
                        log.debug("Cache hit: %s", cached)
                        return mod
                    except Exception as e:
                        log.warning("Stale/corrupt cache entry %s — removing and recompiling: %s", keyed_name, e)
                        self._remove_build_dir(build_dir)

            log.info("Compiling %s (cache key %s)", module_name, key)
            self._remove_build_dir(build_dir)
            os.makedirs(build_dir, exist_ok=True)

            dest_pyx = os.path.join(build_dir, f"{keyed_name}.pyx")
            shutil.copy2(pyx_path, dest_pyx)
            pyx_lines = sum(1 for _ in open(dest_pyx, encoding="utf-8"))  # noqa: SIM115 — small file, read-then-close is fine here
            _report_progress(
                f"compiling '{module_name}' ({pyx_lines} lines of generated Cython, cache miss) "
                "— invoking Cython + C compiler, this can take from seconds to several minutes "
                "for large designs..."
            )

            c_path = os.path.join(build_dir, f"{keyed_name}.c")
            if os.path.exists(c_path):
                try:
                    os.remove(c_path)
                except OSError:
                    pass

            setup_source = self._generate_setup_py(keyed_name, build_dir=build_dir)
            setup_path = os.path.join(build_dir, "setup.py")
            with open(setup_path, "w", encoding="utf-8") as f:
                f.write(setup_source)

            _build_t0 = time.monotonic()
            self._run_build(build_dir)
            _report_progress(f"done compiling '{module_name}' in {time.monotonic() - _build_t0:.1f}s")

            ext_path = _find_extension(build_dir, keyed_name)
            if ext_path is None:
                raise RuntimeError(
                    f"Compilation succeeded but no extension found in {build_dir}. "
                    f"Expected {keyed_name}.pyd or {keyed_name}*.so"
                )

            mod = self._import_extension(ext_path, keyed_name)
            if not hasattr(mod, "CompiledSim"):
                raise RuntimeError(
                    f"Compiled module {keyed_name} is missing CompiledSim. "
                    f"The Cython source may have been truncated during translation. "
                    f"Try deleting {build_dir!r} and rerunning."
                )
            return mod

    def compile_pyx_files(self, file_paths: list[str], source_sha256_hex: str, module_name: str) -> object:
        """Compile a design's ``.pyx``/``.h`` files already on disk (as
        written by :meth:`~.codegen.CythonCodegen.generate_to_files`) into
        ONE extension module; return the imported module.

        Generalizes :meth:`compile_pyx_file` (kept separate, with its own
        simpler single-file contract, rather than having this delegate to
        it) to N source files: ``file_paths[0]`` is always
        the "main" file (renamed to ``{keyed_name}.pyx`` so the built
        extension is importable as *module_name*'s cache-keyed name, same
        as :meth:`compile_pyx_file`'s only file); any further ``.pyx``
        entries are extra sources of the SAME extension (see
        ``generate_to_files``'s docstring for why this is both valid and
        the whole point); any ``.h`` entries are plain headers copied
        alongside for the ``#include``s in those ``.pyx``/generated ``.c``
        files to find.

        Args:
            file_paths:         Paths on disk, main file first.
            source_sha256_hex:  Combined hex SHA-256 digest of every file's
                                 content (as returned by
                                 ``generate_to_files``).
            module_name:        Python module name for the extension.

        Returns:
            The imported extension module.

        Raises:
            RuntimeError: If Cython or a C compiler is not available, or if
                          compilation fails.
        """
        no_cache = get_env("NO_COMPILE_CACHE", "") == "1"

        key = _cache_key_from_source_hash(source_sha256_hex)
        if no_cache:
            key = _fresh_build_key(key)
        keyed_name = _keyed_module_name(module_name, key)
        build_dir = os.path.join(self._cache_dir, keyed_name)

        lock_path = build_dir + ".lock"
        os.makedirs(self._cache_dir, exist_ok=True)
        lock_ctx = _FileLock(lock_path) if _FileLock is not None else None

        with lock_ctx if lock_ctx is not None else _nullctx():
            if not no_cache:
                cached = _find_extension(build_dir, keyed_name)
                if cached is not None:
                    try:
                        mod = self._import_extension(cached, keyed_name)
                        if not hasattr(mod, "CompiledSim"):
                            raise AttributeError(
                                f"Cached module {keyed_name} is missing CompiledSim "
                                f"— cache entry is corrupt, forcing recompile"
                            )
                        log.debug("Cache hit: %s", cached)
                        return mod
                    except Exception as e:
                        log.warning("Stale/corrupt cache entry %s — removing and recompiling: %s", keyed_name, e)
                        self._remove_build_dir(build_dir)

            log.info("Compiling %s (cache key %s, %d source files)", module_name, key, len(file_paths))
            self._remove_build_dir(build_dir)
            os.makedirs(build_dir, exist_ok=True)

            main_path, *extra_paths = file_paths
            dest_main = os.path.join(build_dir, f"{keyed_name}.pyx")
            shutil.copy2(main_path, dest_main)

            extra_pyx_names: list[str] = []
            total_lines = sum(1 for _ in open(dest_main, encoding="utf-8"))  # noqa: SIM115 — small file
            for p in extra_paths:
                dest = os.path.join(build_dir, os.path.basename(p))
                shutil.copy2(p, dest)
                if p.endswith(".pyx"):
                    extra_pyx_names.append(os.path.basename(p))
                    total_lines += sum(1 for _ in open(dest, encoding="utf-8"))  # noqa: SIM115 — small file

            c_path = os.path.join(build_dir, f"{keyed_name}.c")
            if os.path.exists(c_path):
                try:
                    os.remove(c_path)
                except OSError:
                    pass

            n_files_desc = f"{len(file_paths)} files" if len(file_paths) > 1 else "1 file"
            _report_progress(
                f"compiling '{module_name}' ({total_lines} lines of generated Cython across {n_files_desc}, "
                "cache miss) — invoking Cython + C compiler, this can take from seconds to several minutes "
                "for large designs..."
            )

            setup_source = self._generate_setup_py(keyed_name, extra_pyx_names, build_dir=build_dir)
            setup_path = os.path.join(build_dir, "setup.py")
            with open(setup_path, "w", encoding="utf-8") as f:
                f.write(setup_source)

            _build_t0 = time.monotonic()
            self._run_build(build_dir, n_sources=1 + len(extra_pyx_names))
            _report_progress(f"done compiling '{module_name}' in {time.monotonic() - _build_t0:.1f}s")

            ext_path = _find_extension(build_dir, keyed_name)
            if ext_path is None:
                raise RuntimeError(
                    f"Compilation succeeded but no extension found in {build_dir}. "
                    f"Expected {keyed_name}.pyd or {keyed_name}*.so"
                )

            mod = self._import_extension(ext_path, keyed_name)
            if not hasattr(mod, "CompiledSim"):
                raise RuntimeError(
                    f"Compiled module {keyed_name} is missing CompiledSim. "
                    f"The Cython source may have been truncated during translation. "
                    f"Try deleting {build_dir!r} and rerunning."
                )
            return mod

    def _generate_setup_py(
        self, module_name: str, extra_sources: list[str] | None = None, *, build_dir: str | None = None
    ) -> str:
        """Generate a minimal setup.py for building the extension.

        *extra_sources* (bare ``.pyx`` filenames, already sitting in the
        build directory alongside ``{module_name}.pyx``) are compiled as
        additional sources of the SAME extension -- see
        :meth:`compile_pyx_files`/``codegen.py``'s ``generate_to_files``
        for why (splitting a large design's generated code across
        multiple files for parallel Cython/C-compiler translation, while
        still producing exactly one importable extension module). Cython
        and setuptools both support a multi-``.pyx``-source extension
        natively; the only caveat (handled entirely on the codegen side,
        not here) is that cross-file `cdef` calls need `cdef public` +
        `cdef extern from` rather than `cimport`.
        """
        sources = [f"{module_name}.pyx", *(extra_sources or [])]
        sources_repr = ", ".join(f'"{s}"' for s in sources)
        # (-O1 for a function the optimizer can't cope with: see
        # `_needs_light_optimization`. The flag follows the source, so the
        # cache key needs nothing more.)
        light = build_dir is not None and _needs_light_optimization(
            os.path.join(build_dir, source) for source in sources
        )
        extra_args = ', "-O1"' if light else ""
        build_helpers = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_build.py")
        # The build runs as two processes (see _run_build): `setup.py
        # cythonize` writes the .c files, then `setup.py build_ext` compiles
        # them in a fresh process. A one-process build kept Cython's
        # memory (about 13 GB for a 1M-line design, never handed back to the
        # OS) alive alongside the C compiler.
        # No debug info (-g0, overriding Python's default -g): nobody steps
        # through generated simulator C in a debugger, and for a large design
        # it was ~30% of the C compile time (wide_bench 250 lanes: 14.0 s ->
        # 9.8 s). Optimized code is unchanged. MSVC doesn't take -g0.
        # Cython's parser recurses once per nesting level, so a long
        # associative chain (a 200-input XOR becomes 200 nested parentheses)
        # hit Python's recursion limit and the build failed. Run Cython on a
        # thread with a big stack and a high recursion limit. The stack size
        # steps down until the platform accepts one: 512 MiB raised
        # ValueError on one Windows machine (about 128 MiB was the most it
        # took), failing every compiled build. The recursion limit scales
        # with the stack actually granted, so a deep chain still stops with
        # RecursionError rather than overflowing the C stack.
        return f"""\
import sys
import threading

_NAME = "{module_name}"
_SOURCES = [{sources_repr}]
_BUILD_HELPERS = {build_helpers!r}


def _cythonize():
    from Cython.Build import cythonize
    from setuptools import Extension

    cythonize(
        [Extension(_NAME, _SOURCES)],
        force=True,
        compiler_directives={{
            "language_level": "3",
            "boundscheck": False,
            "wraparound": False,
            "cdivision": True,
            "initializedcheck": False,
            "nonecheck": False,
        }},
    )


def _compile():
    import importlib.util

    from setuptools import Extension, setup

    # (By path: importing it through the veriforge package would import all of veriforge.)
    spec = importlib.util.spec_from_file_location("_veriforge_build", _BUILD_HELPERS)
    helpers = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = helpers
    spec.loader.exec_module(helpers)
    ParallelBuildExt = helpers.ParallelBuildExt

    args = [] if sys.platform == "win32" else ["-g0"{extra_args}]
    c_sources = [source[: -len(".pyx")] + ".c" for source in _SOURCES]
    setup(
        cmdclass={{"build_ext": ParallelBuildExt}},
        ext_modules=[Extension(_NAME, c_sources, extra_compile_args=args)],
    )


_failure = []


def _run(limit):
    try:
        sys.setrecursionlimit(limit)
        _cythonize()
    except BaseException as exc:  # noqa: BLE001 -- re-raised in the main thread
        _failure.append(exc)


def _cythonize_on_big_stack():
    thread = None
    for mib in (512, 256, 128, 64, 32):
        # (~2.6 KiB of C stack per Python frame: 200000 frames at 512 MiB.)
        limit = max(10000, 200000 * mib // 512)
        try:
            threading.stack_size(mib * 1024 * 1024)
            candidate = threading.Thread(target=_run, args=(limit,))
            candidate.start()
        except (ValueError, RuntimeError, MemoryError):
            continue  # (this size isn't available here: try a smaller one)
        thread = candidate
        break
    if thread is None:
        # No large stack at all: run on this thread.
        _run(max(sys.getrecursionlimit(), 10000))
    else:
        thread.join()
    if _failure:
        raise _failure[0]


if sys.argv[1:] == ["cythonize"]:
    _cythonize_on_big_stack()
else:
    _compile()
"""

    def _run_build(self, build_dir: str, *, n_sources: int = 1) -> None:
        """Run the build command in the given directory.

        Source-object parallelism is handled by ParallelBuildExt. Setuptools'
        --parallel schedules Extensions rather than sources and would not
        parallelize our single multi-source Extension.
        """
        try:
            import Cython  # noqa: F401
        except ImportError:
            raise RuntimeError(
                "Cython is required for the compiled engine. Install it with: pip install cython"
            ) from None

        total_timeout = _build_timeout()
        started = time.monotonic()
        steps = (
            ("Cython", [sys.executable, "setup.py", "cythonize"]),
            (
                "C compiler",
                [sys.executable, "setup.py", "build_ext", "--inplace", "--build-temp", "t", "--build-lib", "l"],
            ),
        )
        for phase, cmd in steps:
            phase_started = time.monotonic()
            returncode, stdout, stderr = self._run_build_step(cmd, build_dir, phase, started, total_timeout)
            if returncode != 0:
                self._raise_build_failure(returncode, stdout, stderr, build_dir, phase)
            if phase == "Cython":
                if get_env("CODEGEN_STRICT", "") == "1":  # (the test suite sets it)
                    self._check_no_oversized_literals(build_dir)
                _report_progress(f"  ... Cython finished in {time.monotonic() - phase_started:.0f}s; compiling the C")

    @staticmethod
    def _check_no_oversized_literals(build_dir: str) -> None:
        """Raise when the Cython output holds a C integer literal above 64 bits (see `oversized_literals`)."""
        for name in sorted(os.listdir(build_dir)):
            if name.endswith(".c"):
                with open(os.path.join(build_dir, name), encoding="utf-8") as f:
                    bad = oversized_literals(f.read())
                if bad:
                    raise AssertionError(
                        f"compiled codegen: a C integer literal above 64 bits in {name} (MSVC rejects it, gcc "
                        f"truncates it; a value wider than a word emitted as one): {bad[0]}"
                    )

    @staticmethod
    def _run_build_step(
        cmd: list[str], build_dir: str, phase: str, started: float, total_timeout: float
    ) -> tuple[int, str, str]:
        """Run one build process against the whole build's deadline."""
        log.debug("Running: %s in %s", cmd, build_dir)
        # On Windows, MSVC (cl.exe) is a child of setup.py and inherits the
        # stdout/stderr pipes.  When subprocess.run's timeout fires it kills
        # setup.py but cl.exe may still hold the pipe handles, causing
        # communicate() to block indefinitely.  We use Popen directly and
        # kill the whole process tree (via taskkill /T on Windows) to ensure
        # all pipe handles are closed before we read the output.
        try:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                cwd=build_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError:
            raise RuntimeError("Failed to run build command. Ensure Python is accessible.") from None

        poll_interval = 5.0
        try:
            # Poll in short slices instead of one blocking communicate(...,
            # timeout=total_timeout) call, so a large design's build prints
            # visible "still compiling" progress instead of leaving the
            # terminal silent for however many minutes the C compiler takes
            # (see _report_progress -- gated by VERIFORGE_QUIET_BUILD, on by
            # default). communicate() is documented safe to call again after
            # a TimeoutExpired -- it just keeps waiting on the same pipes.
            while True:
                elapsed = time.monotonic() - started
                remaining = total_timeout - elapsed if total_timeout else poll_interval
                if total_timeout and remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, total_timeout)
                try:
                    stdout, stderr = proc.communicate(timeout=min(poll_interval, remaining))
                    break
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - started
                    if total_timeout and elapsed >= total_timeout:
                        raise
                    _report_build_progress(elapsed, phase)
        except subprocess.TimeoutExpired:
            # Kill the full process tree so all pipe handles are closed.
            if platform.system() == "Windows":
                subprocess.run(  # noqa: S603
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
            proc.kill()
            proc.wait()
            raise RuntimeError(
                f"Cython compilation timed out after {total_timeout:g} s ({phase} step) in {build_dir}. "
                "Increase VERIFORGE_COMPILE_TIMEOUT for large designs (0 disables the timeout), "
                "or use engine='vm-fast'."
            ) from None
        return proc.returncode, stdout or "", stderr or ""

    @staticmethod
    def _raise_build_failure(returncode: int, stdout: str, stderr: str, build_dir: str, phase: str) -> None:
        if returncode < 0 and not stderr.strip():
            # Killed by a signal with nothing on stderr: on Linux this is
            # usually the out-of-memory killer (exit -9).
            raise RuntimeError(
                f"The {phase} step of the compiled-engine build was killed by signal {-returncode} "
                f"in {build_dir}, most likely for running out of memory. Try VERIFORGE_COMPILE_SPLIT=1 "
                "(experimental: splits the generated code across smaller files), or engine='vm-fast'."
            )
        # Check for missing C compiler
        if "error: Microsoft Visual C++" in stderr or "Unable to find vcvarsall" in stderr:
            raise RuntimeError(
                "No C compiler found. On Windows, install Visual Studio Build Tools.\n"
                "Alternatively, use engine='vm' which does not require a C compiler."
            )
        if "gcc" in stderr and ("not found" in stderr or "No such file" in stderr):
            raise RuntimeError("No C compiler (gcc) found. Install gcc or use engine='vm'.")
        # (MSVC: "fatal error C1060: compiler is out of heap space".)
        lowered = stderr.lower()
        if "Killed signal terminated program" in stderr or "out of memory" in lowered or "out of heap" in lowered:
            raise RuntimeError(
                "The C compiler ran out of memory building the compiled engine for this design "
                f"(while compiling {build_dir}). Try VERIFORGE_COMPILE_SPLIT=1 (experimental: splits "
                "the generated code across smaller files), or engine='vm-fast'."
            )
        raise RuntimeError(
            f"Cython compilation failed in the {phase} step (exit code {returncode}).\n"
            f"stderr: {stderr[-2000:]}\nstdout: {stdout[-2000:]}"
        )

    def _import_extension(self, ext_path: str, module_name: str) -> object:
        """Import a compiled extension from a file path."""
        # module_name already includes the cache key, so it's unique per source.
        sys.modules.pop(module_name, None)
        spec = importlib.util.spec_from_file_location(module_name, ext_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load extension from {ext_path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def load_cached(self, keyed_name: str) -> object | None:
        """Load a previously compiled extension by its keyed name.

        Returns the imported module, or None if not found or load fails.
        """
        if get_env("NO_COMPILE_CACHE", "") == "1":
            return None
        build_dir = os.path.join(self._cache_dir, keyed_name)
        ext_path = _find_extension(build_dir, keyed_name)
        if ext_path is None:
            return None
        try:
            return self._import_extension(ext_path, keyed_name)
        except Exception:
            log.debug("Failed to load cached extension %s", keyed_name)
            return None

    @staticmethod
    def _remove_build_dir(build_dir: str) -> None:
        """Remove a build directory, ignoring errors (e.g. locked .pyd on Windows)."""
        if os.path.isdir(build_dir):
            try:
                shutil.rmtree(build_dir)
            except OSError:
                log.debug("Cannot remove %s (files may be in use)", build_dir)

    def clear_cache(self) -> int:
        """Remove all cached compiled extensions.

        On Windows, directories containing loaded .pyd files cannot be
        removed while the process holds them. Those entries are skipped.

        Returns:
            Number of cache entries removed.
        """
        if not os.path.isdir(self._cache_dir):
            return 0
        entries = os.listdir(self._cache_dir)
        removed = 0
        for entry in entries:
            path = os.path.join(self._cache_dir, entry)
            if os.path.isdir(path):
                try:
                    shutil.rmtree(path)
                    removed += 1
                except OSError:
                    log.debug("Cannot remove %s (files may be in use)", path)
        return removed
