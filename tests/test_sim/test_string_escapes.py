"""String literal escape sequences (IEEE 1800-2017 5.9.1), on every engine.

The parser decodes a literal's escapes once (``decode_string_escapes``), so
a string's value and width count the characters it stands for and every
engine prints a format string's characters as they are; the emitter writes
them back escaped. Expected output: Icarus 12.

Before (2026-12-08): ``"a\\"b"`` did not lex; ``"\\n"`` as a value was the two
characters backslash and n (23662); ``\\101``, ``\\"``, ``\\a`` and a
backslash-newline were printed as written, and only ``$display`` formats
decoded ``\\n``, ``\\t`` and ``\\\\`` (the compiled engine dropped the
backslash of any other escape, the others kept it).
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.model.expressions import decode_string_escapes, encode_string_escapes
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module tb;
  reg clk = 0;
  reg [8*4:1] s = "a\\tb";
  reg [79:0] w = "q\\"\\\\\\101\\x42\\n";
  integer n = 0;
  always #5 clk = ~clk;
  always @(posedge clk) begin
    n <= n + 1;
    $display("x\\ty\\\\z\\101|%s|%0d|%h|\\"q\\"", s, "\\n", w);
    if (n == 1) $finish;
  end
  initial begin
    $write("w\\n");
    $display("oct\\0613\\7\\q end");
    $display("cont\\
inued");
  end
endmodule
"""

_CLOCKED = 'x\ty\\zA| a\tb|10|0000000071225c41420a|"q"'


@pytest.mark.parametrize("engine", ENGINES)
def test_escapes_in_values_and_formats(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=100)
    assert "\n".join(sim.display_output).splitlines() == ["w", "oct13\x07q end", "continued", _CLOCKED, _CLOCKED]


def test_written_back_escaped():
    text = emit_module(parse_text(_SRC).get_module("tb"))
    assert '"q\\"\\\\AB\\n"' in text and '"oct13\\007q end"' in text
    assert emit_module(parse_text(text).get_module("tb")) == text


@pytest.mark.parametrize(
    ("source", "value"),
    [
        (r"a\tb", "a\tb"),
        (r"\"\\", '"\\'),
        (r"\101\x41\x4g", "AA\x04g"),
        (r"\0613", "13"),
        (r"\q\v\f\a", "q\v\f\a"),
        ("a\\\nb", "ab"),
        ("ends\\", "ends\\"),
    ],
)
def test_decode(source, value):
    assert decode_string_escapes(source) == value
    assert decode_string_escapes(encode_string_escapes(value)) == value
