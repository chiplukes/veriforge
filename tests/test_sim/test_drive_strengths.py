"""Drive strengths (IEEE 1364-2005 7.9-7.10), the same on every engine
(2026-12-19); expected output is Icarus's.

Each case was wrong on every engine: an ``assign (s0, s1)``, a net
declaration's or a gate's strength was ignored, so a pull-strength driver
conflicted with a strong one (x) instead of losing to it; two pulls of
opposite values, a ``tri0``/``tri1``'s pull against a driver, a weak
gate behind a module port and a pull-strength keeper didn't resolve; supply
nets read x (and a driver of one overrode it); a gate's x control drove x,
not L or H; ``%v`` printed every driven bit as strong; an unconnected input
after ```unconnected_drive pull1`` floated; and ``$sformat`` printed a
register format as a number and its extra arguments.
"""

from __future__ import annotations

import pytest

from veriforge.codegen.verilog_emitter import emit_module
from veriforge.reduce import parse_text
from veriforge.sim.display_format import strength_text
from veriforge.sim.net_drivers import resolve_strength, strength_byte
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(source: str, engine: str) -> list[str]:
    design = parse_text(source)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=1000)
    return sim.display_output


# Pull against strong, weak against pull, equal strengths, highz strengths,
# gates' x controls (L/H), a net declaration's strength, supply and
# tri0/tri1 nets with drivers, and drivers combined in source order (the
# rule isn't associative: w6).
_RESOLVE = """module t;
  reg a, b, c, en;
  wire w1, w2, w3, w4, w6, w7;
  tri1 t1; tri0 t0; supply0 gnd; supply1 vdd;
  wire (weak0, weak1) w5 = a;
  bufif1 (pull0, pull1) (w1, a, en);
  bufif1 (strong0, strong1) (w1, b, c);
  assign (pull0, pull1) w2 = a;
  assign w2 = en ? b : 1'bz;
  assign (weak0, weak1) w3 = a;
  assign (pull0, highz1) w3 = b;
  pullup (w4);
  notif0 (strong0, highz1) (w4, b, c);
  bufif0 (w5, b, c);
  assign (pull0, pull1) t1 = a;
  assign t0 = en ? b : 1'bz;
  assign gnd = a;
  assign vdd = 1'b0;
  assign w6 = 1'b0;
  assign (supply0, highz1) w6 = a;
  assign w6 = 1'b1;
  bufif1 (w7, a, c);
  initial begin
    {a, b, c, en} = 4'b0000; #1 show;
    {a, b, c, en} = 4'b1x00; #1 show;
    {a, b, c, en} = 4'b011x; #1 show;
    {a, b, c, en} = 4'bx1x1; #1 show;
    {a, b, c, en} = 4'b10x0; #1 show;
    {a, b, c, en} = 4'b1101; #1 show;
    {a, b, c, en} = 4'bz0x1; #1 show;
  end
  task show;
    $display("%v %v %v %v %v %v %v | %v %v %v %v | %b%b%b%b%b%b%b %b%b%b%b",
             w1, w2, w3, w4, w5, w6, w7, t1, t0, gnd, vdd, w1, w2, w3, w4, w5, w6, w7, t1, t0, gnd, vdd);
  endtask
endmodule
"""

# A 70-bit pulled bus with a tri-state driver, a weak gate's output port
# against the parent's driver, a pull-strength keeper inside an instance,
# and an unconnected input of a module after `unconnected_drive pull1.
_PORTS = """module weak_buf(output o, input i);
  buf (weak0, weak1) (o, i);
endmodule
module keeper(output q, input d, g);
  wire qi;
  assign (pull0, pull1) qi = qi;
  bufif1 (qi, d, g);
  buf (q, qi);
endmodule
`unconnected_drive pull1
module floats(input i, output o);
  assign o = i;
endmodule
`nounconnected_drive
module t;
  reg en, d, g; reg [69:0] data;
  wire [69:0] bus;
  assign (pull0, pull1) bus = {2'b10, 68'h0_ffff_0000_ffff_0000};
  assign bus = en ? data : 70'bz;
  wire o; reg drv;
  weak_buf u1(o, 1'b1);
  assign o = drv;
  wire q; keeper k(q, d, g);
  wire f; floats u2(, f);
  initial begin
    en = 0; data = 70'h3a_5555_aaaa_5555_aaaa; drv = 1'bz; d = 1; g = 1;
    #1 $display("%h %v %v %v | %b %v | %b %b", bus, bus[69], bus[0], bus[68], o, o, q, f);
    en = 1; drv = 0; g = 0;
    #1 $display("%h %v %v %v | %b %v | %b %b", bus, bus[69], bus[0], bus[68], o, o, q, f);
    data = 70'hz; d = 0;
    #1 $display("%h %v %v %v | %b %v | %b %b", bus, bus[69], bus[0], bus[68], o, o, q, f);
    data = {70{1'bx}}; drv = 1'bx; g = 1;
    #1 $display("%h %v %v %v | %b %v | %b %b", bus, bus[69], bus[0], bus[68], o, o, q, f);
  end
endmodule
"""

_SFORMAT = """module t;
  reg [8*24:1] r, fmt; string s;
  initial begin
    fmt = "<%0d:%s>";
    $sformat(r, fmt, 42, "ab"); $display("%0s", r);
    $sformat(r, "%0d|", 7, 8, "x"); $display("%0s", r);
    $swrite(r, "%0d|", 7, 8); $display("%0s", r);
    s = $sformatf("%0d|", 7, 8); $display("%0s", s);
    s = $sformatf(fmt, 5, "cd"); $display("%0s", s);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_resolution_and_v_format(engine: str) -> None:
    assert _run(_RESOLVE, engine) == [
        "HiZ Pu0 Pu0 Pu1 St0 Su0 HiZ | PuX Pu0 Su0 Su1 | z00100z x001",
        "HiZ Pu1 53X 65X StX StX HiZ | Pu1 Pu0 Su0 Su1 | z1xxxxz 1001",
        "St1 StX We0 Pu1 We0 Su0 St0 | PuX StX Su0 Su1 | 1x01000 xx01",
        "56X St1 WeX 65X 36X 760 StX | PuX St1 Su0 Su1 | x1xxx0x x101",
        "StL Pu1 Pu0 Pu1 63X StX StH | Pu1 Pu0 Su0 Su1 | x101xxx 1001",
        "Pu1 St1 We1 St0 St1 StX HiZ | Pu1 St1 Su0 Su1 | 11101xz 1101",
        "65X St0 Pu0 Pu1 StL StX StX | Pu1 St0 Su0 Su1 | x001xxx 1001",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_wide_bus_ports_keeper_and_unconnected_drive(engine: str) -> None:
    assert _run(_PORTS, engine) == [
        "20ffff0000ffff0000 Pu1 Pu0 Pu0 | 1 We1 | 1 1",
        "3a5555aaaa5555aaaa St1 St0 St1 | 0 St0 | 1 1",
        "20ffff0000ffff0000 Pu1 Pu0 Pu0 | 0 St0 | 1 1",
        "xxxxxxxxxxxxxxxxxx StX StX StX | x StX | 0 1",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_sformat_register_format_and_extra_arguments(engine: str) -> None:
    assert _run(_SFORMAT, engine) == [
        "<42:ab>",
        "7|",
        "7|          8",
        "7|          8",
        "                                       4333923423444366142          5cd",
    ]


# The tri-state idiom whose data is z while it's on: it drives nothing, so
# the pull shows (ivtest pr2172606) and another driver of the bus wins; it
# read z (x against another driver) on every engine. Narrow, 70-bit, and
# with strengths.
_ENABLED_Z = """module t;
  wire n; reg nm, nl;
  assign n = nm ? 1'bz : nl;
  pullup(n);
  wire [69:0] w; wire [69:0] bus; wire s;
  reg m, e1, e2; reg [69:0] l, d1, d2; reg sl;
  assign w = m ? 70'bz : l;
  pullup p[69:0] (w);
  assign bus = e1 ? d1 : 70'bz;
  assign bus = e2 ? d2 : 70'bz;
  assign (strong0, weak1) s = m ? 1'bz : sl;
  pulldown(s);
  initial begin
    m = 0; l = {2'b01, {34{2'bz0}}}; e1 = 1; e2 = 1;
    d1 = {35{2'bzz}}; d1[69] = 1'b0; d2 = {35{2'b10}}; d2[69] = 1'bz; sl = 1'bz;
    nm = 0; nl = 1'bz;
    #1 $display("%b", n); $display("%b", w); $display("%b", bus); $display("%b %v", s, s);
    sl = 1; #1 $display("%b %v", s, s);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_enabled_tristate_driving_z_drives_nothing(engine: str) -> None:
    assert _run(_ENABLED_Z, engine) == [
        "1",
        "01" + "10" * 34,
        "00" + "10" * 34,
        "0 Pu0",
        "0 Pu0",
    ]


# A child's pull on an input port pulls the parent's net, which a port
# collapses into one with the child's (ivtest pr3194155): it read z on every
# engine. 70-bit, under a parent tri-state driver, a parent `reg`, and a net
# only another child reads.
_INPUT_PULL = """module pd(input [69:0] x);
  pulldown p[69:0] (x);
endmodule
module pu(input x);
  pullup(x);
endmodule
module rd(input x, output y);
  assign y = x;
endmodule
module t;
  wire [69:0] bus; wire a, b, c, d, e; reg en, r; wire ry;
  assign bus[69:60] = en ? 10'h3a5 : 10'bz;
  pd u0(bus);
  assign a = en ? 1'b0 : 1'bz;
  pu u1(a);
  pu u2(b);
  rd u3(c, d);
  pu u4(r);
  rd u5(e, ry);
  pu u6(e);
  initial begin
    en = 0; r = 0;
    #1 $display("%h %b %b %b %b %b %b", bus, a, b, c, d, e, ry);
    en = 1;
    #1 $display("%h %b %b %b %b %b %b", bus, a, b, c, d, e, ry);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_pull_on_an_input_port_pulls_the_parent_net(engine: str) -> None:
    assert _run(_INPUT_PULL, engine) == ["000000000000000000 1 1 z z 1 1", "3a5000000000000000 0 1 z z 1 1"]


def test_strength_bytes() -> None:
    st0, st1, pu1 = strength_byte("0", 6, 6), strength_byte("1", 6, 6), strength_byte("1", 5, 5)
    assert [strength_text(b) for b in (st0, st1, pu1, 0)] == ["St0", "St1", "Pu1", "HiZ"]
    assert strength_text(resolve_strength(st0, st1)) == "StX"
    assert resolve_strength(pu1, st0) == st0
    assert strength_text(strength_byte("x", 6, 0)) == "StL"  # (an x with a highz1 strength: St0 or z)
    assert strength_text(resolve_strength(strength_byte("x", 6, 0), strength_byte("0", 5, 5))) == "650"
    assert strength_byte("1", 6, 0) == 0  # (highz1 drives a 1 as z)


def test_strength_round_trips_through_the_emitter() -> None:
    design = parse_text(
        "module m(input a, output w, v); assign (pull0, weak1) w = a; wire (weak0, weak1) v = a; endmodule"
    )
    module = design.get_module("m")
    assert [ca.strength for ca in module.continuous_assigns] == [["pull0", "weak1"], ["weak0", "weak1"]]
    text = emit_module(module)
    assert "assign (pull0, weak1) w = a;" in text
    assert "assign (weak0, weak1) v = a;" in text
    again = parse_text(text).get_module("m")
    assert [ca.strength for ca in again.continuous_assigns] == [["pull0", "weak1"], ["weak0", "weak1"]]
