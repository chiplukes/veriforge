"""Every file of the selected test-suite corpora (``--corpus``) on every
engine, against the baseline (see ``corpus.py``).

    uv run pytest tests/test_corpus --corpus -n 8             # every suite found
    uv run pytest tests/test_corpus --corpus=sv-tests -n 8    # one suite
    uv run pytest tests/test_corpus --corpus=ivtest --update-corpus-baseline -n 8

Without ``--corpus`` the test is skipped.
"""

from __future__ import annotations

import json
import os

import pytest

from ..test_sim.engines import ENGINES
from . import corpus


def pytest_generate_tests(metafunc):
    if "corpus_file" not in metafunc.fixturenames:
        return
    names = corpus.selected_suites(metafunc.config.getoption("--corpus"))
    params = []
    if not names:
        params.append(pytest.param(None, id="not-selected", marks=pytest.mark.skip(reason="pass --corpus to run")))
    for name in names:
        root = corpus.suite_dir(name)
        if not root.is_dir():
            reason = f"{name} is not checked out at {root} (set VERIFORGE_CORPORA)"
            params.append(pytest.param(None, id=f"{name}-missing", marks=pytest.mark.skip(reason=reason)))
            continue
        for key, (entries, meta) in corpus.discover(name).items():
            params.append(pytest.param((name, key, entries, meta), id=f"{name}:{key}"))
    metafunc.parametrize("corpus_file", params)


@pytest.mark.corpus
def test_corpus_file(corpus_file, request, tmp_path):
    name, key, entries, meta = corpus_file
    cc = corpus.tool()
    config = request.config
    plan = cc.plan_unit(key, entries, tmp_path, meta=meta)
    workers = 1 if os.environ.get("PYTEST_XDIST_WORKER") else len(ENGINES)
    results = plan.skipped + cc.run_checks(
        plan.jobs,
        ENGINES,
        tmp_path,
        timeout=config.getoption("--corpus-timeout"),
        mem_limit_gb=6.0,
        workers=workers,
        verbose=False,
    )
    now = corpus.record(plan.failures, results)
    base = corpus.load_baseline(name)["files"].get(key)
    regressions, known, improved = corpus.compare(base, now)
    request.node.user_properties.append(
        ("corpus", json.dumps({"suite": name, "file": key, "record": now, "improved": improved}))
    )
    if regressions:
        details = []
        for r in results:
            if r["outcome"] in corpus.GOOD:
                continue
            details.append(f"  {r['module']}: {r['outcome']} {r.get('error') or ''}".rstrip())
            details.extend(f"    {e}: {str(msg)[:300]}" for e, msg in r.get("engine_errors", {}).items())
            details.extend(f"    {e}: {m['report'][:600]}" for e, m in r.get("mismatches", {}).items())
            if r.get("gold") and not all(r["gold"].values()):
                details.append(f"    gold: {r['gold']}")
        pytest.fail(f"{name}:{key} got worse: {'; '.join(regressions)}\n" + "\n".join(details), pytrace=False)
    if known:
        pytest.xfail("; ".join(known)[:300])
