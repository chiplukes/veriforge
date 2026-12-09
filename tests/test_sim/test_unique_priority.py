"""``unique``/``unique0``/``priority`` case and if (IEEE 1800-2017 12.4.2,
12.5.3), on every engine.

A ``unique`` or ``priority`` statement that takes no branch reports a
violation: ``WARNING: file:line: value is unhandled for priority or unique
case statement`` and Icarus' time and scope line; ``unique0`` reports
nothing, and (as in Icarus) overlapping items are not reported. The case
output is Icarus 12's; Icarus does not parse ``unique if``, so its output
follows the standard with the same kind of message.

Before (2026-12-08): ``unique if`` did not parse, and the qualifier of a
case was dropped, so the emitters wrote a plain ``case``.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.codegen.verilog_formatter import format_module
from veriforge.model import CaseStatement, IfStatement
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_CASE = """\
module top;
  reg [1:0] a;
  integer i;
  initial begin
    for (i = 0; i < 3; i = i + 1) begin : blk
      a = i;
      priority case (a) 0: $display("p0"); endcase
      unique0 case (a) 1: $display("z1"); endcase
      unique casez (a) 0, 1: $display("u01"); 0: $display("dup"); endcase
      unique case (a) 2'bx1: $display("x"); default: $display("def"); endcase
    end
  end
endmodule
"""

_WARN_7 = [
    "WARNING: reduce.v:7: value is unhandled for priority or unique case statement",
    "         Time: 0  Scope: top.blk",
]
_WARN_9 = [
    "WARNING: reduce.v:9: value is unhandled for priority or unique case statement",
    "         Time: 0  Scope: top.blk",
]


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=1000)
    return "\n".join(sim.display_output).splitlines()


@pytest.mark.parametrize("engine", ENGINES)
def test_qualified_case(engine):
    assert _run(_CASE, engine) == [
        "p0", "u01", "def",
        *_WARN_7, "z1", "u01", "def",
        *_WARN_7, *_WARN_9, "def",
    ]  # fmt: skip


_IF = """\
module top;
  reg [69:0] w;
  integer i;
  initial begin
    for (i = 0; i < 3; i = i + 1) begin
      w = 70'h20_0000_0000_0000_0000 >> i;
      unique if (w[69]) $display("u69");
      else if (w[68]) $display("u68");
      priority if (w[68:67] != 0) $display("p %0d", i);
      unique0 if (w[67]) $display("z67");
      unique if (w == 0) $display("zero"); else $display("else %0d", i);
    end
  end
endmodule
"""

_IF_WARN = "WARNING: reduce.v:{}: no condition is true in priority or unique if statement"


@pytest.mark.parametrize("engine", ENGINES)
def test_qualified_if(engine):
    time_line = "         Time: 0  Scope: top"
    assert _run(_IF, engine) == [
        "u69", _IF_WARN.format(9), time_line, "else 0",
        "u68", "p 1", "else 1",
        _IF_WARN.format(7), time_line, "p 2", "z67", "else 2",
    ]  # fmt: skip


@pytest.mark.parametrize("write", [emit_module, format_module])
def test_qualifiers_are_kept(write):
    m = parse_text(_CASE + _IF.replace("module top", "module t2")).get_module("t2")
    ifs = [n for n in m.walk() if isinstance(n, IfStatement) and n.qualifier]
    assert [n.qualifier for n in ifs] == ["unique", "priority", "unique0", "unique"]
    cases = [n for n in parse_text(_CASE).get_module("top").walk() if isinstance(n, CaseStatement)]
    assert [(c.qualifier, c.case_type) for c in cases] == [
        ("priority", "case"),
        ("unique0", "case"),
        ("unique", "casez"),
        ("unique", "case"),
    ]
    for src, name in ((_CASE, "top"), (_IF, "top")):
        text = write(parse_text(src).get_module(name))
        assert write(parse_text(text).get_module(name)) == text
        assert "unique" in text and "priority" in text and "unique0" in text
