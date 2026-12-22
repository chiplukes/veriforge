"""``$readmemh``/``$readmemb``/``$writememh`` argument and file errors, and
Icarus's ``$readmempath``, on every engine (2026-12-21); expected output is
Icarus's (its file name is ours, ``reduce.v``).

A file name held in a register was skipped (reference; vm skipped the whole
call); an invalid character in the file raised a Python ValueError; a start
or finish address outside the memory loaded or wrote the part inside, where
Icarus reports an error and does nothing; a signed ``-1`` writemem bound
read 4294967295; ``$readmempath`` was refused (ivtest readmem-error,
writemem-error, pr2509349a). The words before an invalid character stay
loaded.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


@pytest.fixture
def files(tmp_path, monkeypatch):
    (tmp_path / "sub").mkdir()
    (tmp_path / "data.txt").write_text("2a0000000000000001 2 3 4\n")
    (tmp_path / "bad.txt").write_text("5 6 u7 8\n")
    (tmp_path / "sub" / "deep.txt").write_text("9 a b c\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(source: str, engine: str) -> list[str]:
    design = parse_text(source)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=10)
    return sim.display_output


_LOADED = "2a0000000000000001 000000000000000002 000000000000000003 000000000000000004"
_PARTIAL = "000000000000000005 000000000000000006 000000000000000003 000000000000000004"

# A register's file name and `$readmempath`: on vm, run by the reference executor.
_DIAGNOSTICS = """module t;
  reg [69:0] m [0:3];
  reg [8*16-1:0] name;
  initial begin
    name = "data.txt";
    $readmemh(name, m);
    $display("%h %h %h %h", m[0], m[1], m[2], m[3]);
    $readmemh("bad.txt", m);
    $display("%h %h %h %h", m[0], m[1], m[2], m[3]);
    $readmemh("data.txt", m, 0, 4);
    $display("%h %h %h %h", m[0], m[1], m[2], m[3]);
    $readmempath("nodir:sub");
    $readmemh("deep.txt", m);
    $display("%h %h %h %h", m[0], m[1], m[2], m[3]);
    $writememh("out.txt", m, -1, 2);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_readmem_diagnostics_and_search_path(engine, files):
    assert _run(_DIAGNOSTICS, engine) == [
        _LOADED,
        "ERROR: reduce.v:8: $readmemh(bad.txt): Invalid input character: u",
        _PARTIAL,
        "ERROR: reduce.v:10: $readmemh: Finish address 4 is out of bounds for memory 't.m[0:3]'!",
        _PARTIAL,
        'WARNING: reduce.v:12: $readmempath could not find directory "nodir"!',
        "000000000000000009 00000000000000000a 00000000000000000b 00000000000000000c",
        "ERROR: reduce.v:15: $writememh: Start address -1 is out of bounds for memory 't.m[0:3]'!",
    ]
    assert not (files / "out.txt").exists()


# Literal file names only: vm's own readmem.
_LITERAL = """module t;
  reg [69:0] m [0:3];
  initial begin
    $readmemh("data.txt", m);
    $readmemh("bad.txt", m);
    $display("%h %h %h %h", m[0], m[1], m[2], m[3]);
    $readmemh("data.txt", m, 4);
    $readmemb("data.txt", m, 0, 3);
    $display("%h %h %h %h", m[0], m[1], m[2], m[3]);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_readmem_errors_with_literal_file_names(engine, files):
    assert _run(_LITERAL, engine) == [
        "ERROR: reduce.v:5: $readmemh(bad.txt): Invalid input character: u",
        _PARTIAL,
        "ERROR: reduce.v:7: $readmemh: Start address 4 is out of bounds for memory 't.m[0:3]'!",
        "ERROR: reduce.v:8: $readmemb(data.txt): Invalid input character: 2",
        _PARTIAL,
    ]


_BAD_NAMES = """module t;
  reg [69:0] m [0:3];
  reg [8*16-1:0] name;
  integer i;
  initial begin
    $readmemh(name, m);
    $writememh(i, m);
    name = "data.txt";
    name[7:0] = 2;
    $readmemh(name, m);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unusable_file_names_warn(engine, files):
    prefix = "WARNING: reduce.v:10: "
    assert _run(_BAD_NAMES, engine) == [
        "WARNING: reduce.v:6: $readmemh's file name argument (vpiReg) is not a valid string.",
        "WARNING: reduce.v:7: $writememh's file name argument (vpiIntegerVar) is not a valid string.",
        f"{prefix}$readmemh's file name argument contains non-printable characters.",
        " " * len(prefix) + '"data.tx\\002"',
    ]
