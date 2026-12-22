"""
corpus_summary.py — headline conformance numbers from the corpus baselines.

Usage:
    uv run python tools/corpus_summary.py [BASELINE.json ...]

With no arguments, reads tests/test_corpus/baselines/*.json (written by
``pytest tests/test_corpus --corpus --update-corpus-baseline``). For each
suite it prints how many files parse, why the others don't (the "... not
supported" feature named in the parse error), how the modules fared across
the four engines, and, for a suite with an oracle (ivtest's gold files),
how many files every engine passes. notes/conformance.md quotes these.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
from pathlib import Path

_UNSUPPORTED = re.compile(r"col \d+: (.*?)(?: are| is)? not supported")


def summarize(path: Path) -> str:
    data = json.loads(path.read_text())
    files = data["files"]
    lines = [f"{data.get('suite', path.stem)} (checkout {data.get('commit', '?')}): {len(files)} files"]

    parse_failures = [v["parse"] for v in files.values() if v["parse"] is not None]
    lines.append(f"  parse: {len(files) - len(parse_failures)} parse, {len(parse_failures)} don't")
    reasons = collections.Counter()
    for message in parse_failures:
        match = _UNSUPPORTED.search(message)
        reasons[match.group(1) if match else "other parse errors"] += 1
    lines.extend(f"    {count:5d}  {reason}" for reason, count in reasons.most_common())

    outcomes = collections.Counter(o for v in files.values() for o in v.get("modules", {}).values())
    lines.append("  modules: " + ", ".join(f"{n} {o}" for o, n in outcomes.most_common()))

    oracle = [v["gold"] for v in files.values() if "gold" in v]
    if oracle:
        passing = sum(all(g.values()) for g in oracle)
        lines.append(
            f"  oracle: {len(oracle)} files have one; every engine passes {passing} ({100 * passing / len(oracle):.1f}%)"
        )
        engines = sorted({e for g in oracle for e in g})
        lines.append("    per engine: " + ", ".join(f"{e} {sum(g.get(e, False) for g in oracle)}" for e in engines))
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("baselines", nargs="*", type=Path)
    args = parser.parse_args()
    paths = args.baselines or sorted((Path(__file__).parent.parent / "tests/test_corpus/baselines").glob("*.json"))
    print("\n\n".join(summarize(p) for p in paths))


if __name__ == "__main__":
    main()
