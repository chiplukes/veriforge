"""User-defined primitives (IEEE 1364-2005 8): parsed into `Primitive`,
lowered by `lower_udp_instances` on every engine.

UDP declarations used to be dropped by the parser (and the emitter), and
their instances failed flattening with "Cannot resolve module" (26 ivtest
files). Found with them: a UDP-form `#0.5` (`u #0.5 g (...)`) was an
identifier; a sequential UDP's initial value, settled before any process
started, woke no `always @(q)` at time 0.

Expected output is Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.model import UdpRow
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 1_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return "\n".join(sim.display_output).splitlines()


# combinational UDPs: x rows, `b`, no matching row (x), a delay, an ANSI port list; an instance array over 72 bits (Icarus has none: the expected line is the AND by hand).
_COMB = """\
primitive mux (o, s, a, b);
  output o; input s, a, b;
  table
  // s a b : o
     0 1 ? : 1;
     0 0 ? : 0;
     1 ? 1 : 1;
     1 ? 0 : 0;
     x 0 0 : 0;
     x 1 1 : 1;
  endtable
endprimitive
primitive and_b (output o, input a, input b);
  table
    1 1 : 1;
    0 b : 0;
    b 0 : 0;
  endtable
endprimitive
module main;
  reg s, a, b;
  reg [71:0] wa = {8'h5a, 64'h0000_0000_0000_0003}, wb = {8'h0f, 64'h8000_0000_0000_0001};
  wire o, o2, od;
  wire [71:0] wo;
  mux m (o, s, a, b);
  mux #3 md (od, s, a, b);
  and_b (o2, a, b);
  and_b g [71:0] (wo, wa, wb);              // one bit per element
  initial begin
    $monitor("%0t %b %b %b", $time, o, o2, od);
    s = 0; a = 1; b = 0;
    #5 s = 1;
    #5 s = 1'bx;
    #5 b = 1;
    #5 a = 0;
    #5 a = 1'bx; b = 0;
    #5 $display("%h", wo);
    $finish;
  end
endmodule
"""


# sequential UDPs: edges `r`, `n`, `*`, `(x1)`, `(?0)`, level rows over edge rows, `-`, no matching row (x), `initial`, `output reg q = 1'b1`, two inputs changing at once (one at a time, in port order).
_SEQ = """\
// An edge-triggered flop with an asynchronous active-high set and reset
// (level rows win over edge rows), and a level-sensitive latch.
primitive dff_sr (q, d, clk, s, r);
  output q; reg q;
  input d, clk, s, r;
  initial q = 1'b0;
  table
  // d clk  s r : q : q+
     ? ?    1 0 : ? : 1;
     ? ?    0 1 : ? : 0;
     ? ?    1 1 : ? : x;
     0 r    0 0 : ? : 0;
     1 r    0 0 : ? : 1;
     1 (x1) 0 0 : 1 : 1;
     0 (x1) 0 0 : 0 : 0;
     ? n    0 0 : ? : -;
     * ?    0 0 : ? : -;
     ? ?    (?0) 0 : ? : -;
     ? ?    0 (?0) : ? : -;
  endtable
endprimitive
primitive latch (output reg q = 1'b1, input en, input d);
  table
    1 0 : ? : 0;
    1 1 : ? : 1;
    0 ? : ? : -;
  endtable
endprimitive
module main;
  reg d, clk, s, r, en, ld;
  wire q, lq;
  dff_sr f (q, d, clk, s, r);
  latch l (lq, en, ld);
  initial begin
    $monitor("%0t q=%b lq=%b", $time, q, lq);
    s = 0; r = 0; clk = 0; d = 1; en = 0; ld = 0;
    #5 clk = 1;                  // rising edge: q = d
    #5 clk = 0; d = 0;
    #5 clk = 1'bx;               // 0 -> x: no row matches, q = x
    #5 clk = 1;                  // x -> 1 with q = x: no row matches either
    #5 clk = 0;
    #5 s = 1;                    // set
    #5 s = 0;
    #5 d = 1; clk = 1;           // two inputs at once: d first, then the edge
    #5 r = 1; clk = 0;
    #5 r = 0;
    #5 en = 1;
    #5 ld = 1;
    #5 en = 0; ld = 0;
    #5 $finish;
  end
endmodule
"""


# a real delay under a `timescale, rise/fall, terminals by name, an empty input (z), the initial value as a time-0 change.
_MISC = """\
`timescale 1ns/100ps
primitive buf_u (o, i);
  output o; input i;
  table
    0 : 0;
    1 : 1;
  endtable
endprimitive
primitive hold (q, e, d);
  output q; reg q;
  input e, d;
  initial q = 1'b0;
  table
    1 1 : ? : 1;
    1 0 : ? : 0;
    0 ? : ? : -;
  endtable
endprimitive
module main;
  reg a, e, d;
  reg r;
  wire o1, o2, o3, q;
  buf_u #0.5 g1 (o1, a);                   // a real delay, in the module's unit
  buf_u #(1, 2) g2 (.o(o2), .i(a));        // by name, rise/fall
  buf_u g3 (o3, );                         // an empty input reads z: no row, x
  hold h (q, e, d);
  always @(q) r = q;                       // sees the initial value at time 0
  initial begin
    $monitor("%.1f %b %b %b", $realtime, o1, o2, o3);
    a = 0;
    #3 a = 1;
    #3 a = 0;
    #3 $display("r=%b", r);
    $finish;
  end
endmodule
"""


CASES = [
    pytest.param(
        _COMB,
        [
            "0 1 0 x",
            "3 1 0 1",
            "5 0 0 1",
            "8 0 0 0",
            "10 x 0 0",
            "13 x 0 x",
            "15 1 1 x",
            "18 1 1 1",
            "20 x 0 1",
            "23 x 0 x",
            "25 x x x",
            "0a0000000000000001",
        ],
        id="comb",
    ),
    pytest.param(
        _SEQ,
        ["0 q=x lq=1", "5 q=1 lq=1", "15 q=x lq=1", "30 q=1 lq=1", "45 q=0 lq=1", "55 q=0 lq=0", "60 q=0 lq=1"],
        id="seq",
    ),
    pytest.param(
        _MISC,
        ["0.0 x x x", "0.5 0 x x", "2.0 0 0 x", "3.5 1 0 x", "4.0 1 1 x", "6.5 0 1 x", "8.0 0 0 x", "r=0"],
        id="misc",
    ),
]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("src", "expected"), CASES)
def test_matches_icarus(src: str, expected: list[str], engine: str) -> None:
    assert _run(src, engine) == expected


_SYNTAX = """\
primitive dff (output reg q = 1'bx, input d, input clk);
  table
    1 (01) : ? : 1;
    ? N : ? : -;
    (?0) ? : 0 : x;
  endtable
endprimitive
primitive and2 (o, a, b);
  output o;
  input a, b;
  table
    1 1 : 1;
    0 ? : 0;
  endtable
endprimitive
module m;
  wire q, a, b;
  dff #(2, 3) g (q, a, b);
  and2 (strong0, weak1) (q, a, b);
endmodule
"""


def test_parse_and_round_trip() -> None:
    """A UDP is kept (it was dropped, and so left out of emitted text), its
    symbols lowercased; an instance's `#(...)` is its delay, not a module's
    parameters."""
    design = parse_text(_SYNTAX)
    dff, and2 = design.primitives
    assert (dff.name, dff.ports, dff.sequential, dff.initial) == ("dff", ["q", "d", "clk"], True, "x")
    assert dff.rows == [
        UdpRow(("1", "(01)"), "?", "1"),
        UdpRow(("?", "n"), "?", "-"),
        UdpRow(("(?0)", "?"), "0", "x"),
    ]
    assert (and2.ports, and2.sequential, and2.rows[1]) == (["o", "a", "b"], False, UdpRow(("0", "?"), None, "0"))
    inst = design.get_module("m").instances[0]
    assert (len(inst.delay or []), inst.parameter_bindings) == (2, [])
    for text in (emit_design(design), format_design(design)):
        assert "primitive dff (q, d, clk);" in text
        assert "initial q = 1'bx;" in text
        assert "(?0) ?    : 0 : x;" in text
        assert "dff #(2, 3) g (q, a, b);" in text
        assert "and2 (strong0, weak1) (q, a, b);" in text
        assert emit_design(parse_text(text)) == emit_design(design)


_PRIM = "primitive p (o, a, b); output o; input a, b; table 1 1 : 1; endtable endprimitive\n"


@pytest.mark.parametrize(
    ("src", "message"),
    [
        (
            "primitive p (o, a, b); output o; input a, b; table 1 : 1; endtable endprimitive\nmodule main; endmodule",
            "table row `1` has 1 inputs, not 2",
        ),
        (_PRIM + "module main; wire o, a; p g (o, a); endmodule", "2 terminals, but `p` has 3"),
        (_PRIM + "module main; wire o, a, b; p g (.o(o), .a(a), .c(b)); endmodule", "`p` has no port `c`"),
        (_PRIM + "module main; wire [1:0] o; wire a, b; p g (o, a, b); endmodule", "terminal 1 is 2 bits, not 1"),
    ],
)
def test_rejected(src: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _run(src, "reference")
