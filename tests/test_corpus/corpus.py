"""The test-suite corpora (`--corpus`): which suites, where they are, and the
baseline each file's outcomes are compared against.

A corpus is a third-party test suite checked out outside this repository,
under ``$VERIFORGE_CORPORA`` (default ``~/corpora``):

- ``sv-tests``: ``<root>/sv-tests/tests`` (CHIPS Alliance's SystemVerilog suite);
- ``ivtest``: ``<root>/ivtest`` (Icarus Verilog's regression suite).

Each file runs as in ``tools/corpus_check.py --per-file``: every module on
every engine, compared with the reference engine. Its outcomes are compared
with ``baselines/<suite>.json``: a file fails when it got worse (an outcome
that changed to anything but agree, a file that no longer parses), or, for
a file the baseline does not know, when the engines disagree) -- or, for an
ivtest test, when an engine that passed the suite's own check (its gold
file, or a ``PASSED`` line) no longer does. A known non-agree outcome or
gold failure is an expected failure. ``--update-corpus-baseline``
writes the outcomes of the files run back to the baseline.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

_REPO = Path(__file__).resolve().parents[2]
_TOOL = _REPO / "tools" / "corpus_check.py"
BASELINES = Path(__file__).resolve().parent / "baselines"

GOOD = frozenset({"agree", "skipped"})
"""Outcomes that are never a regression."""
ENGINE_BUGS = frozenset({"mismatch", "engine-error", "engine-resource"})
"""Outcomes that are a bug even in a file the baseline does not know."""


@dataclass(frozen=True)
class Suite:
    name: str
    checkout: str  # (the git checkout, relative to the corpora root)
    tests: str  # (the directory of test files, relative to the corpora root)


SUITES = {s.name: s for s in (Suite("sv-tests", "sv-tests", "sv-tests/tests"), Suite("ivtest", "ivtest", "ivtest"))}


def corpora_root() -> Path:
    return Path(os.environ.get("VERIFORGE_CORPORA") or Path.home() / "corpora").expanduser()


def selected_suites(values: list[str] | None) -> list[str]:
    """Suite names from the ``--corpus`` values (``all``, a name, or a
    comma-separated list); empty without the option."""
    out: list[str] = []
    for value in values or []:
        for name in value.split(","):
            name = name.strip()
            if name == "all":
                out.extend(SUITES)
            elif name in SUITES:
                out.append(name)
            elif name:
                raise ValueError(f"--corpus: unknown suite {name!r} (known: all, {', '.join(SUITES)})")
    return list(dict.fromkeys(out))


def suite_dir(name: str) -> Path:
    return corpora_root() / SUITES[name].tests


def checkout_commit(name: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(corpora_root() / SUITES[name].checkout), "rev-parse", "--short=12", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() or None if res.returncode == 0 else None


_tool: ModuleType | None = None


def tool() -> ModuleType:
    """``tools/corpus_check.py``, imported once."""
    global _tool  # noqa: PLW0603
    if _tool is None:
        sys.path.insert(0, str(_TOOL.parent))
        try:
            spec = importlib.util.spec_from_file_location("corpus_check", _TOOL)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules["corpus_check"] = mod  # (for its dataclasses)
            spec.loader.exec_module(mod)
        finally:
            sys.path.remove(str(_TOOL.parent))
        _tool = mod
    return _tool


def discover(name: str) -> dict[str, tuple[list[tuple[str, list[str]]], dict | None]]:
    """``{file: (entries, meta)}`` of a suite, keyed by the path in the suite
    without its suffix (``11.10.3--empty_string``, ``ivltests/br_gh11``);
    *meta* is ivtest's defines, top and oracle (``test_file_meta``)."""
    root = suite_dir(name)
    units = tool().discover_test_files(root)
    metas = tool().test_file_meta(root)
    return {unit.split("/", 1)[1]: (entries, metas.get(unit)) for unit, entries in units.items()}


# ── Baselines ────────────────────────────────────────────────────────


def load_baseline(name: str) -> dict:
    path = BASELINES / f"{name}.json"
    if not path.is_file():
        return {"commit": None, "files": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def record(plan_failures: dict[str, str], results: list[dict]) -> dict:
    """One file's entry in a baseline: its parse failure, each module's
    outcome (the worst of its checks), and -- for a test with an oracle
    (ivtest's gold file or ``PASSED`` line) -- whether each engine passes it."""
    order = ["agree", "skipped", "error", "timeout", "memory", "engine-resource", "engine-error", "mismatch"]
    modules: dict[str, str] = {}
    for r in results:
        prev = modules.get(r["module"])
        rank = order.index(r["outcome"]) if r["outcome"] in order else len(order)
        if prev is None or rank > (order.index(prev) if prev in order else len(order)):
            modules[r["module"]] = r["outcome"]
    parse = next(iter(plan_failures.values()), None)
    entry: dict = {"parse": parse, "modules": dict(sorted(modules.items()))}
    gold = next((r["gold"] for r in results if r.get("gold")), None)
    if gold is not None:
        entry["gold"] = dict(gold)
    return entry


# cm:9e4a7d
def compare(base: dict | None, now: dict) -> tuple[list[str], list[str], list[str]]:
    """(regressions, known failures, improvements) of a file's outcomes
    *now* against its baseline entry *base* (None for a new file)."""
    regressions: list[str] = []
    known: list[str] = []
    improved: list[str] = []
    if now["parse"] and base is not None and not base.get("parse"):
        regressions.append(f"no longer parses: {now['parse']}")
    elif now["parse"]:
        known.append(f"parse error: {now['parse']}")
    elif base is not None and base.get("parse"):
        improved.append("parses now")
    base_modules = (base or {}).get("modules", {})
    for module, outcome in now["modules"].items():
        was = base_modules.get(module)
        if outcome == was:
            if outcome not in GOOD:
                known.append(f"{module}: {outcome}")
        elif outcome in GOOD:
            if was is not None and was not in GOOD:
                improved.append(f"{module}: {was} -> {outcome}")
        elif was is None:
            if base is not None or outcome in ENGINE_BUGS:
                (regressions if outcome in ENGINE_BUGS else known).append(f"{module}: {outcome} (new)")
            else:
                known.append(f"{module}: {outcome}")
        else:
            regressions.append(f"{module}: {was} -> {outcome}")
    if not now["parse"]:
        for module, was in base_modules.items():
            if module not in now["modules"] and was in GOOD:
                regressions.append(f"{module}: {was} -> missing")
    gold_now, gold_was = now.get("gold"), (base or {}).get("gold") or {}
    if gold_now:
        failing = [e for e, ok in gold_now.items() if not ok]
        for e, ok in gold_now.items():
            if ok and gold_was.get(e) is False:
                improved.append(f"gold: {e} passes now")
            elif not ok and gold_was.get(e) is True:
                regressions.append(f"gold: {e} no longer passes")
        if failing:
            known.append(f"gold fails on {', '.join(failing)}")
    return regressions, known, improved


def update_baseline(name: str, records: dict[str, dict]) -> Path:
    """Write *records* (``{file: entry}``) into the suite's baseline, drop the
    files the suite no longer has, and set its commit."""
    data = load_baseline(name)
    files = data.get("files", {})
    files.update(records)
    present = set(tool().discover_test_files(suite_dir(name)))
    present = {unit.split("/", 1)[1] for unit in present}
    data = {
        "suite": name,
        "commit": checkout_commit(name),
        "files": {k: files[k] for k in sorted(files) if k in present},
    }
    BASELINES.mkdir(parents=True, exist_ok=True)
    path = BASELINES / f"{name}.json"
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return path
