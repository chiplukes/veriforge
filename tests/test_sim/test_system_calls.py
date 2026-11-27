"""The list of system tasks and functions the simulator accepts
(`system_calls.SUPPORTED`): every name on it must have code somewhere in
the simulator, so a name cannot be added to make a design pass the check
without being implemented."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from veriforge.sim import system_calls

_SIM = Path(system_calls.__file__).parent


def _quoted_names() -> set[str]:
    names: set[str] = set()
    for path in _SIM.rglob("*.py"):
        if path.name == "system_calls.py":
            continue
        names.update(re.findall(r"""["'](\$[A-Za-z_][\w$]*)""", path.read_text(encoding="utf-8")))
    return names


def test_every_supported_name_has_code():
    missing = sorted(n for n in system_calls.SUPPORTED if n not in _quoted_names())
    assert missing == []


@pytest.mark.parametrize("name", ["$display", "$DISPLAY", "$__vf_str_len", "$urandom_range"])
def test_supported(name):
    assert system_calls.is_supported(name)


@pytest.mark.parametrize("name", ["$abs", "$timeformat", "$printtimescale", "$simtime", "$nosuchtask"])
def test_not_supported(name):
    assert not system_calls.is_supported(name)
