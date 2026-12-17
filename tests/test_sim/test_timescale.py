"""`timescale, timeunit/timeprecision and time literals (sim/timescale.py).

Time units were not modeled: the preprocessor dropped `timescale, every
engine ran in raw delay units, `#5ns` did not parse, and `%t` printed the
raw value (Icarus prints it in the finest precision). The expected values
are Icarus 14's.
"""

from __future__ import annotations

import io

import pytest

from veriforge.codegen.verilog_emitter import emit_design
from veriforge.project import parse_files
from veriforge.reduce import parse_text
from veriforge.sim.testbench import Clock, Simulator
from veriforge.sim.trace import attach_vcd

from .engines import ENGINES


def _run(src: str, top: str, engine: str, max_time: int = 10**16) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module(top), engine=engine, design=design)
    sim.run(max_time=max_time)
    return list(sim.display_output)


# Three timescales in one design: delays (constant, real, parameter, a real
# variable's), time literals, intra-assignment and continuous-assignment
# delays, $time/$stime/$realtime, %t, and rounding to each precision.
_THREE_TIMESCALES = """\
`timescale 10ns / 1ns
module slow #(parameter real D = 1.26, parameter integer N = 3) (input [69:0] a, output [69:0] y);
  assign #(N) y = a + 1;
  reg [69:0] q;
  initial begin
    #D $display("slow %0t %0d %0.3f", $time, $time, $realtime);
    #2.25 $display("slow %0t %0d %t", $time, $stime, $realtime);
    q = #1.5ns {6'h3f, 64'h1};
    $display("slow q %0t %h", $realtime, q);
    #15ns $display("slow lit %0t %0d", $time, $time);
  end
endmodule
`timescale 100ps / 10fs
module fine (output reg [69:0] z);
  realtime r;
  initial begin
    z = 0;
    #0.123 z = {6'h2a, 64'hdead_beef_0000_0001};
    r = $realtime;
    $display("fine %0t %0d %f %0t", $time, $time, r, 1.5ns);
    #(r * 10) $display("fine2 %0t %0d", $time, $time);
  end
endmodule
`timescale 1ns / 1ps
module top;
  reg [69:0] a = {6'h11, 64'h0123_4567_89ab_cdef};
  wire [69:0] y, z;
  slow s(.a(a), .y(y));
  fine f(.z(z));
  initial begin
    #30.9996 $display("top %0t %h %h", $time, y, z);
    a = 0;
    #(2.5ns) $display("top %0t %h %0d", $time, y, $time);
    #30 $display("top %0t %h", $realtime, y);
    $finish;
  end
endmodule
"""

_THREE_TIMESCALES_EXPECTED = [
    "fine 0 0 0.123000 150000",
    "fine2 10000 1",
    "slow 1000000 1 1.300",
    "top 3100000 110123456789abcdf0 2adeadbeef00000001",
    "top 3400000 110123456789abcdf0 34",
    "slow 4000000 4              3600000",
    "slow q 3800000 3f0000000000000001",
    "slow lit 5000000 5",
    "top 6350000 000000000000000001",
]


@pytest.mark.parametrize("engine", ENGINES)
def test_three_timescales(engine):
    assert _run(_THREE_TIMESCALES, "top", engine) == _THREE_TIMESCALES_EXPECTED
    text = emit_design(parse_text(_THREE_TIMESCALES))
    assert "`timescale 10ns / 1ns\nmodule slow" in text and "`timescale 100ps / 10fs\nmodule fine" in text
    assert _run(text, "top", engine) == _THREE_TIMESCALES_EXPECTED


_TB = 'module tb; reg r = 0; dut d(); initial begin #2 r = 1; $display("tb %0t %0d", $time, $time); end endmodule\n'
_DUT = """\
`timescale 1ns/1ps
module dut;
  initial begin
    #3 $display("dut %0t %0d %t", $time, $time, $realtime);
    #1.0004 $display("dut %0t %0d %f", $time, $time, $realtime);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("order", "tb_line"),
    [(("tb", "dut"), "tb 2000000000000 2"), (("dut", "tb"), "tb 2000 2")],
)
def test_timescale_carries_to_later_files(engine, order, tb_line, tmp_path):
    # (A file with no `timescale takes the one in effect from the files
    # before it; before any, Icarus's default 1s / 1s.)
    files = {"tb": _TB, "dut": _DUT}
    paths = []
    for name in order:
        path = tmp_path / f"{name}.v"
        path.write_text(files[name])
        paths.append(path)
    design = parse_files(paths)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=10**13)
    assert sorted(sim.display_output) == sorted([tb_line, "dut 3000 3                 3000", "dut 4000 4 4.000000"])


def test_timescale_directives_and_declarations(tmp_path):
    (tmp_path / "f1.v").write_text(
        "`timescale 1ns / 1ps\nmodule a; endmodule\n"
        "module b; timeunit 10us; timeprecision 100ns; endmodule\n"
        "`resetall\nmodule c; endmodule\n`timescale 100 ps/10fs module d; endmodule\n"
    )
    (tmp_path / "f2.v").write_text("module e; endmodule\n")
    # (A compilation-unit timeunit after a `timescale is ignored, as in
    # Icarus (ivtest sv_timeunit_prec1); after `resetall it applies.)
    (tmp_path / "f3.v").write_text(
        "module f; `timescale 1ns/1ns\n endmodule\ntimeunit 1ms/1us;\nmodule g; endmodule\n"
        "`resetall\ntimeunit 1ms/1us;\nmodule h; endmodule\n"
    )
    for preprocess in (False, True):
        design = parse_files([tmp_path / "f1.v", tmp_path / "f2.v", tmp_path / "f3.v"], preprocess=preprocess)
        assert [(m.name, m.timescale) for m in design.modules] == [
            ("a", (-9, -12)),
            ("b", (-5, -7)),
            ("c", (0, 0)),
            ("d", (-10, -14)),
            ("e", (-10, -14)),
            ("f", (-10, -14)),
            ("g", (-9, -9)),
            ("h", (-3, -6)),
        ]


@pytest.mark.parametrize("engine", ENGINES)
def test_time_literal_without_timescale(engine):
    # (The default unit, 1s: 5ns rounds to 0.)
    src = (
        'module t; initial begin #5ns $display("a %0t", $time); #2s $display("b %0t %0d", $time, $time); end endmodule'
    )
    assert _run(src, "t", engine) == ["a 0", "b 2 2"]


@pytest.mark.parametrize("engine", ENGINES)
def test_python_api_times_are_in_the_top_unit(engine):
    # (run(max_time=...), Clock periods and Simulator.time are in the top
    # module's unit; the engines count ticks of the finest precision.)
    src = """\
`timescale 1ns / 1ps
module top(input clk);
  reg [69:0] n = {6'h3f, 64'hffff_ffff_ffff_fffe};
  always @(posedge clk) n <= n + 1;
  initial #25.5 $display("%0t %0t %0d", $time, $realtime, $realtime > 25.4);
endmodule
"""
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    vcd = io.StringIO()
    attach_vcd(sim, vcd)
    sim.fork(Clock(sim.signal("clk"), period=10))
    sim.run(max_time=100)
    assert sim.time == 100 and sim.time_ticks == 100_000
    assert sim.timescale.api_scale == 1000
    assert sim.read("n").val == 9  # (as with no timescale: the same edges, from ...fffe)
    assert sim.display_output == ["26000 25500 1"]  # (`$time` is whole units, rounded: Icarus too)
    assert "$timescale 1ps $end" in vcd.getvalue()


# $timeformat: switched while running (a display before the first call
# keeps the default), every padding form, a real argument, rounding half up.
_TIMEFORMATS = """\
`timescale 1ns / 1ps
module t;
initial begin
  $display("[%t] before", $time);
  $timeformat(-9, 2, " ns", 12);
  #1.2345 $display("[%t][%0t][%5t][%-14t][%t]", $realtime, $time, $time, $realtime, 3);
  $timeformat(-6, 3, "us", 0);
  #1500 $display("[%t][%0t][%t]", $realtime, $time, 2.5);
  $timeformat(-12, 0, "", 20);
  $display("[%t][%0t]", $realtime, $time);
  $timeformat(-3, 1, " ms", 8);
  $display("[%t][%0t][%010t][%-010t]", $realtime, $time, $time, $time);
  $timeformat;
  $display("[%t][%0t]", $realtime, $time);
  $timeformat(-15, 0, " fs", 4);
  $display("[%t]", $realtime);
end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_timeformat(engine):
    assert _run(_TIMEFORMATS, "t", engine) == [
        "[                   0] before",
        "[     1.24 ns][1.00 ns][1.00 ns][1.24 ns       ][     3.00 ns]",
        "[1.501us][1.501us][0.003us]",
        "[             1501235][1501000]",
        "[  0.0 ms][0.0 ms][00000.0 ms][0.0 ms    ]",
        "[             1501235][1501000]",
        "[1501235000 fs]",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_timeformat_across_modules_and_printtimescale(engine):
    # (A `%t` in another module, with another unit; `$sformatf`; 70 bits
    # beside it; `$printtimescale` of the module, an instance, a path to a
    # parameter, and in a named block (the module's scope).)
    src = """\
`timescale 1ns / 1ps
module sub; parameter P = 1; initial #7.25 $display("sub [%t][%0t]", $realtime, $time); endmodule
`timescale 10ns / 1ns
module t; real r = 2.5; reg [69:0] w = {6'h3f, 64'd0}; reg [3:0] v; reg m [0:1]; sub u();
initial begin : blk
  $timeformat(-9, 2, " ns", 12);
  $display("[%t] start", $time);
  #1.2345 $display("[%t][%0t][%5t][%-14t][%t]", $realtime, $time, $time, $realtime, 3);
  #150 $display("[%t][%0t][%t] %h", $realtime, $time, r, w);
  $display("%s", $sformatf("<%t>", $time));
  $printtimescale; $printtimescale(u); $printtimescale(t.u); $printtimescale(u.P);
  $printtimescale(t.v[0]); $printtimescale(m[1]);
end
endmodule
"""
    assert _run(src, "t", engine) == [
        "[     0.00 ns] start",
        "sub [     7.25 ns][7.00 ns]",
        "[    12.00 ns][10.00 ns][10.00 ns][12.00 ns      ][    30.00 ns]",
        "[  1512.00 ns][1510.00 ns][    25.00 ns] 3f0000000000000000",
        "<  1510.00 ns>",
        "Time scale of (t) is 10ns / 1ns",
        "Time scale of (t.u) is 1ns / 1ps",
        "Time scale of (t.u) is 1ns / 1ps",
        "Time scale of (t.u.P) is 1ns / 1ps",
        "Time scale of (t.v[0:0]) is 10ns / 1ns",
        "Time scale of (t.m[1]) is 10ns / 1ns",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_unformatted_realtime(engine):
    # (Icarus prints a bare `$realtime` argument with the module's precision
    # digits, any other real `%g`-like; `$realtime` read x before.)
    src = """\
`timescale 1ns / 1ps
module t; initial begin
 $display($realtime); #1.2345 $display($realtime,, $realtime * 2,, $realtime + 0); #998.7655 $display($realtime);
 #123456789 $display($realtime); $display("x", $realtime); $display(1.0 * $realtime);
end endmodule
"""
    assert _run(src, "t", engine) == [
        "0.000",
        "1.235 2.47000 1.23500",
        "1000.001",
        "123457789.001",
        "x123457789.001",
        "1.23458e+08",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_simtime_and_bare_time_formats(engine):
    # (Icarus-checked. `$simtime` is the time in the design's finest
    # precision; a bare `$time`-family argument prints in as few `%h`/`%o`
    # digits as it needs, and in decimal under `$displayh`; `$swriteh` and
    # the like format leftover arguments in their radix. `$simtime` raised
    # NotImplementedError before.)
    src = """\
`timescale 1ns / 1ns
module sub; initial #3 $display("sub %0d %0d", $time, $simtime); endmodule
`timescale 1us / 100ps
module t;
  reg [71:0] w;
  string s;
  sub u();
  initial begin
    #1.25;
    w = {$simtime, 8'hff};
    $display("%0d %0d %0d %h", $time, $stime, $simtime, w);
    $display("[%h] [%x] [%o] [%6h] [%-6h|] [%h] [%h]", $simtime, $time, $simtime, $simtime, $stime, $realtime,
             $simtime + 0);
    $displayh($simtime,, 8'd200); $writeo($time); $display("");
    $swriteh(s, 16'd1000, "|%d|", 8'd7, 8'd9); $display(s);
    $swriteb(s, 4'd5); $display(s);
    $swriteo(s, "%h", 12'hfff, 12'o777); $display(s);
    if ($simtime === 12500) $display("ok");
  end
endmodule
"""
    assert _run(src, "t", engine) == [
        "sub 3 30",
        "1 1 12500 00000000000030d4ff",
        "[30d4] [1] [30324] [  30d4] [1     |] [1] [00000000000030d4]",
        "               12500 c8",
        "                   1",
        "03e8|  7|09",
        "0101",
        "fff0777",
        "ok",
    ]
