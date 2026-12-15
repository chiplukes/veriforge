"""Gate primitives (IEEE 1364-2005 7), lowered to continuous assignments by
`lower_gate_primitives` on every engine.

They used to fail flattening with "Cannot resolve module 'and'" (73 ivtest
files). Found with them: a ``tri0``/``tri1`` net with one driver or none read
x; a pulled net's z through a child's output port; a net driven through
constant selects kept its forced value after ``release`` on reference and vm;
a gate's delay ignored the `timescale; ``pullup (a, b)`` and unnamed UDP
instances were dropped by the parser.

Expected output is Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 1_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return "\n".join(sim.display_output).splitlines()


# gate types, gate arrays (split and shared terminals, 72 bits), several outputs, tri-state gates sharing a net, a gate in a child module.
_GATES = """\
module sub(output o, input a, b);
  nand #2 g (o, a, b);
endmodule
module main;
  reg [3:0] a = 4'b1010, b = 4'b0110;
  reg [71:0] wa = {8'h5a, 64'h1}, wb = {8'hff, 64'h3};
  reg en = 0, s = 1;
  wire [3:0] x, nx, bus;
  wire o1, o2, t, n1, n2, so;
  wire [71:0] wx;
  and g1 [3:0] (x, a, b);                 // one bit per gate, the leftmost to [3]
  nor g2 [3:0] (nx, a, s);                // a 1-bit terminal goes to every gate
  xor gw [71:0] (wx, wa, wb);
  or (o1, a[0], a[1], a[3]);
  buf (o2, n1, s);                        // two outputs
  not (n2, s);
  bufif1 (t, s, en);                      // two tri-state drivers of t
  bufif0 (t, 1'b0, en);
  notif1 b4 [3:0] (bus, a, en);
  sub u (.o(so), .a(s), .b(en));
  initial begin
    #3 $display("%b %b %h %b %b %b %b %b %b", x, nx, wx, o1, o2, n1, n2, t, so);
    en = 1;
    #3 $display("%b %b %b", t, bus, so);
  end
endmodule
"""


# gate delays: one value, rise/fall, `real` variables under a `timescale.
_DELAYS = """\
`timescale 1ns/10ps
module main;
  real rise, fall;
  reg a = 0, b = 1, in;
  wire o1, o2, o3;
  and #5 g1 (o1, a, b);
  not #(2, 7) g2 (o2, a);
  buf #(rise, fall) (o3, in);
  initial begin
    rise = 1.1; fall = 1.2; in = 0;
    #10 a = 1; in = 1;
    #10 a = 0; in = 0;
    #10 $finish;
  end
  always @(o1 or o2 or o3) $display("%.2f %b %b %b", $realtime, o1, o2, o3);
endmodule
"""


# pullup/pulldown: bits of a net, several terminals, no other driver, through a child's output port, bits of a 72-bit net.
_PULLS = """\
module drv(input en, input [1:0] d, output [1:0] o);
  assign o = en ? d : 2'bzz;
endmodule
module main;
  reg sel = 0, en = 0;
  reg [1:0] d = 2'b01;
  wire [2:0] out;
  wire a, b;
  tri [1:0] p;
  wire [71:0] w;
  pullup (out[0]), (out[1]);              // bits of a net
  assign out = sel ? 3'b000 : 3'bzzz;
  pulldown (a, b);                        // no other driver
  pullup (p[0]), (p[1]);                  // through a port
  drv u (.en(en), .d(d), .o(p));
  pulldown (w[71]), (w[64]);
  assign w[71:64] = en ? 8'h5a : 8'hzz;
  initial begin
    #1 $display("%b %b%b %b %b%b", out[1:0], a, b, p, w[71], w[64]);
    sel = 1; en = 1;
    #1 $display("%b %b%b %b %h", out[1:0], a, b, p, w[71:64]);
  end
endmodule
"""


# force/release of a net driven through selects (a gate array, part selects, 72 bits).
_FORCE_SELECT = """\
module main;
  reg [3:0] val_drv = 4'b0101;
  wire [3:0] v1, v2;
  reg [71:0] wd = {8'h5a, 64'h1};
  wire [71:0] w;
  buf b[3:0] (v1, val_drv);
  assign v2[3:2] = val_drv[3:2];
  assign v2[1:0] = val_drv[1:0];
  assign w[71:64] = wd[71:64];
  assign w[63:0] = wd[63:0];
  initial begin
    #1 force v1 = 4'b1010; force v2 = 4'b1010; force w = 0;
    #1 $display("%b %b %h", v1, v2, w);
    release v1; release v2; release w;
    #1 $display("%b %b %h", v1, v2, w);
    val_drv = 4'b1100;
    #1 $display("%b %b", v1, v2);
  end
endmodule
"""


# a gate's x output is a driven x: it conflicts with another driver's 0 or 1.
_MANY = """\
module main;
  reg [2:0] in;
  wire out;
  buf (out, in[0]);
  buf (out, in[1]);
  buf (out, in[2]);
  initial begin
    in = 3'b000; #1 $display("%b", out);
    in = 3'b111; #1 $display("%b", out);
    in = 3'b0x0; #1 $display("%b", out);
    in = 3'b010; #1 $display("%b", out);
  end
endmodule
"""


CASES = [
    pytest.param(_GATES, ["0010 0000 a50000000000000002 1 1 1 0 0 1", "1 0101 0"], id="gates"),
    pytest.param(
        _DELAYS,
        [
            "1.20 x x 0",
            "2.00 x 1 0",
            "5.00 0 1 0",
            "11.10 0 1 1",
            "15.00 1 1 1",
            "17.00 1 0 1",
            "21.20 1 0 0",
            "22.00 1 1 0",
            "25.00 0 1 0",
        ],
        id="delays",
    ),
    pytest.param(_PULLS, ["11 00 11 00", "00 00 01 5a"], id="pulls"),
    pytest.param(
        _FORCE_SELECT, ["1010 1010 000000000000000000", "0101 0101 5a0000000000000001", "1100 1100"], id="force_select"
    ),
    pytest.param(_MANY, ["0", "1", "x", "x"], id="many"),
]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("src", "expected"), CASES)
def test_matches_icarus(src: str, expected: list[str], engine: str) -> None:
    assert _run(src, engine) == expected


_SYNTAX = """\
module m;
  wire a, b, c, o1, o2;
  and #(1, 2) g1 (o1, a, b), (o2, a, c);
  bufif0 (strong0, weak1) #(3) t (o1, a, b);
  pullup (pull1) (o2);
  pulldown (a, b);
  not n [3:0] (o1, a);
endmodule
"""


def test_delay_and_strength_round_trip() -> None:
    """A gate's delay and strengths are kept (both were dropped, so the
    emitter and formatter wrote the gate without them), and so is a pull
    gate with several terminals (parsed as an unnamed UDP instance and
    dropped)."""
    design = parse_text(_SYNTAX)
    gates = design.get_module("m").instances
    assert [(g.module_name, g.instance_name, len(g.port_connections)) for g in gates] == [
        ("and", "g1", 3),
        ("and", "", 3),
        ("bufif0", "t", 3),
        ("pullup", "", 1),
        ("pulldown", "", 2),
        ("not", "n", 2),
    ]
    assert gates[2].strength == ["strong0", "weak1"]
    for text in (emit_design(design), format_design(design)):
        assert "and #(1, 2) g1 (o1, a, b);" in text
        assert "and #(1, 2) (o2, a, c);" in text
        assert "bufif0 (strong0, weak1) #(3) t (o1, a, b);" in text
        assert "pullup (pull1) (o2);" in text
        assert "pulldown (a, b);" in text
        assert emit_design(parse_text(text)) == emit_design(design)


@pytest.mark.parametrize(
    ("body", "error", "message"),
    [
        ("wire a, b, c; nmos (a, b, c);", NotImplementedError, "switch-level primitive `nmos`"),
        ("wire [1:0] o; wire a; not g (o, a);", ValueError, "terminal 1 is 2 bits, not 1"),
        ("wire [2:0] o; wire [3:0] a; buf g [3:0] (o, a);", ValueError, "terminal 1 is 3 bits, not 1 or 4"),
    ],
)
def test_rejected(body: str, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=message):
        _run(f"module main; {body} endmodule", "reference")


def test_wide_input_of_one_gate_gives_its_lsb() -> None:
    """As in Icarus: `and (o, a, b)` with a 2-bit `a` ANDs `a[0]`."""
    src = 'module main; reg [1:0] a = 2\'b10; reg b = 1; wire o; and (o, a, b); initial #1 $display("%b", o); endmodule'
    assert _run(src, "reference") == ["0"]


def test_unnamed_module_instance_is_rejected() -> None:
    """`m (a, b);` parses as an unnamed UDP instance; of a module it has no
    name to flatten under."""
    src = "module m(input a, output b); assign b = a; endmodule\nmodule main; wire a, b; m (a, b); endmodule"
    with pytest.raises(ValueError, match=r"an instance of module 'm' .*has no name"):
        _run(src, "reference")
