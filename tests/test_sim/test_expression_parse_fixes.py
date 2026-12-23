"""Parser and emitter bugs found with a formatter round trip over sv-tests,
ivtest and examples/ (2026-11-25); expected values: Icarus 14.

- A chain of `?:` in a constant expression grouped wrongly: `A <= 2 ? 1 :
  A <= 4 ? 2 : 4` read as `A <= (2 ? 1 : A) <= (4 ? 2 : 4)` (any binary
  operator), and `A && 2 ? 5 : 6` as `(A & &2) ? 5 : 6` -- wrong parameter
  values on every engine, silently (taxi axis_async_fifo's ADDR_WIDTH).
- An attribute on an operator or operand dropped the operand: `-
  (* a *) x` read `-`, `a + (* a *) b` read `a` (ivtest br_gh11).
- The emitter wrote an escaped identifier without the white space that ends
  it (`reg \\-clock;`, `module \\m;`, `.\\p(x)`), a null then-branch
  (`if (c) ; else`) without its `;`, and a sized delay (`#32'hf0000000`)
  without parentheses: none re-parsed.
- (ivtest escape3, 2026-12-22) An escaped identifier that is a simple one
  but for its backslash (`\\cpu3 `) was another name than `cpu3`, so
  `cpu3 = 1` left `\\cpu3` x on every engine (IEEE 1364-2005 3.7.1).
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES

_SRC = """\
module top;
  localparam A = 3;
  localparam X = A <= 2 ? 1 : A <= 4 ? 2 : 4;
  localparam Y = A && 2 ? 5 : 6;
  localparam Z = A ? A > 1 ? 7 : 8 : 9;
  localparam [69:0] W = A + 1 == 4 ? 70'h3f_0000_0000_0000_0001 : 70'h0;
  parameter P = A == 2 ? 10 : A == 3 ? 11 : 12;
  reg [3:0] a = 4'd5, b = 4'd2;
  wire [3:0] n = - (* foo = "bar" *) a;
  wire [3:0] s = a + (* k = 42 *) b;
  initial begin
    #1;
    if (1) ; else $display("bad");
    #(4'd2);
    $display("%0d %0d %0d %h %0d %0d %0d t=%0t", X, Y, Z, W, P, n, s, $time);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_constant_ternary_chains_and_operand_attributes(engine):
    design = parse_text(_SRC)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["2 5 7 3f0000000000000001 11 11 7 t=3"]


_ESCAPED = """\
module \\esc.sub (input wire \\esc.port , output wire \\y[0] );
  assign \\y[0] = \\esc.port ;
endmodule
module \\esc.top ;
  reg \\-clock ;
  wire w;
  \\esc.sub #(.\\value (1)) \\esc.inm (.\\esc.port (\\-clock ), .\\y[0] (w));
  initial begin
    if (w) ; else \\-clock = 1;
    #32'hf;
  end
endmodule
"""


@pytest.mark.parametrize("text", ["emit", "format"])
def test_emitted_text_reparses(text):
    design = parse_text(_ESCAPED.replace("#32'hf;", "#(32'hf);"))
    expected = emit_design(design)
    out = expected if text == "emit" else format_design(design)
    assert "#(32'hf);" in out and "if (w)\n" in out
    assert emit_design(parse_text(out)) == expected


def test_sized_delay_is_parenthesized():
    # (`#32'hf` itself is no delay value -- Icarus rejects it -- but a model
    # built in Python may hold one.)
    design = parse_text("module top; initial #(32'hf) $display(1); endmodule")
    assert "#(32'hf) " in emit_design(design)


_ESCAPED_SIMPLE = """\
module top;
  reg \\cpu3 ;
  reg [69:0] \\w$1 ;
  reg \\a+b ;
  reg \\begin ;
  initial begin
    cpu3 = 1; w$1 = {6'h2a, 64'h1}; \\a+b = 0; \\begin = 1;
    $display("%b %b %h %b %b", \\cpu3 , top.\\cpu3 , \\w$1 , \\a+b , \\begin );
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_escaped_simple_identifier_is_the_simple_one(engine):
    design = parse_text(_ESCAPED_SIMPLE)
    names = [v.name for v in design.get_module("top").variables]
    assert names == ["cpu3", "w$1", "\\a+b", "\\begin"]
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["1 1 2a0000000000000001 0 1"]
