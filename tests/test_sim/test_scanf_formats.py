"""``$sscanf``/``$fscanf`` conversions and ``%u``/``%z`` string results,
the same on every engine (2026-12-19); expected output is Icarus's.

Each case was wrong on every engine: ``%u``/``%z`` read decimal text (they
read raw binary words, as ``$fwrite("%u")`` writes them); ``%f``/``%e``/
``%g`` took ``inf``, ``nan`` and an exponent without digits; ``%t`` read
``%d`` (it reads a real in ``$timeformat`` units, rounded to its precision,
scaled to the module's unit); ``%m`` wasn't a conversion; an undefined
format scanned; a real target took an integer conversion's bits, and a
vector a real's; ``$swrite("%u", "Help")`` reversed a string literal's
bytes and kept the bytes after an embedded NUL; and ``%m`` in a
``$sformatf`` or scan of an instance with reals lost the instance's name.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(source: str, engine: str) -> list[str]:
    design = parse_text(source)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=1000)
    return sim.display_output


_BINARY = """module t;
  reg [63:0] in, out; reg [31:0] o32; reg [15:0] o16; reg [8*40:1] s; reg [69:0] w, wo; integer c, fd;
  initial begin
    in = 64'h1x2z_3141_5161_7181;
    $sformat(s, "%z", in); c = $sscanf(s, "%z", out); $display("%0d %h", c, out);
    in = 64'h8765_4321_fedc_ba98;
    $sformat(s, "%u%u", in, 32'h41424344); c = $sscanf(s, "%u%u", out, o32); $display("%0d %h %h", c, out, o32);
    c = $sscanf(s, "%*64u%u", o32); $display("%0d %h", c, o32);
    c = $sscanf(s, "%8u", o16); $display("%0d %h", c, o16);
    c = $sscanf(s, "%40u", w); $display("%0d %h", c, w);
    w = 70'h2a_c3x5_0f1e_z2d3_c4b5;
    fd = $fopen("scan.bin", "wb"); $fwrite(fd, "%z%u", w, w); $fclose(fd);
    fd = $fopen("scan.bin", "rb"); c = $fscanf(fd, "%z%u", wo, w); $display("%0d %h %h", c, wo, w); $fclose(fd);
  end
endmodule
"""

_FILE = """module t;
  integer fd, c; reg [31:0] a, b; reg [69:0] w;
  initial begin
    fd = $fopen("scan.bin", "wb");
    $fwrite(fd, "%u%z%c%c", 32'h4142_4344, 70'h3f_1234_5678_9abc_xdzf, 8'h45, 8'h46);
    $fclose(fd);
    fd = $fopen("scan.bin", "rb");
    a = 0; b = 'bx;
    c = $fscanf(fd, "%u%z%u", a, w, b); $display("%0d %h %h %b", c, a, w, b);
    c = $fscanf(fd, "%u", a); $display("%0d", c);
    $fclose(fd);
  end
endmodule
"""

_REALS_TIMES_SCOPES = """`timescale 1ns/10ps
module sub;
  reg [8*12:1] s; integer c;
  initial begin : blk
    #1 c = $sscanf("x", "%m", s); $display("%0d %0s", c, s);
  end
endmodule
module t;
  real r, q; integer c; reg [15:0] a; reg [7:0] b; time tv; reg [8*8:1] s;
  sub u();
  initial begin
    r = 1.0; c = $sscanf("2.e5 2.e", "%f %f", r, q); $display("%0d %g", c, r);
    c = $sscanf("1.5e3x 0x1p3", "%f%d %f", r, a, q); $display("%0d %g %h %g", c, r, a, q);
    c = $sscanf("+2.e+16789", "%6f %d", r, a); $display("%0d %g %0d", c, r, a);
    c = $sscanf("12 2.6", "%d %f", r, a); $display("%0d %g %0d", c, r, a);
    c = $sscanf("-3.5 x 1z", "%f %d %h", a, r, b); $display("%0d %0d %g %b", c, a, r, b);
    c = $sscanf("1.255 12", "%t %t", r, tv); $display("%0d %g %0d", c, r, tv);
    $timeformat(-9, 3, "ns", 20);
    c = $sscanf("2.0025 -1.0005", "%t %t", r, q); $display("%0d %g %g", c, r, q);
    $timeformat(-6, 2, "us", 20);
    c = $sscanf("1.23456", "%t", r); $display("%0d %g", c, r);
    c = $sscanf("5 6", "%*t %t", r); $display("%0d %g", c, r);
    s = "abc"; c = $sscanf("foo", 'bx, s); $display("%0d %0s", c, s);
    c = $sscanf(" ", "%m", s); $display("%0d %0s", c, s);
  end
endmodule
"""

_SWRITE = """module t;
  reg [8*12-1:0] r; reg [31:0] v; reg [69:0] w;
  initial begin
    $swrite(r, "%u", "Help me!"); $display("%h", r);
    $swrite(r, "%u", {"He", "lp"}); $display("%h", r);
    $swrite(r, "%z", "ABCDE"); $display("%h", r);
    $swrite(r, "%u", {"AB", 8'h43}); $display("%h", r);
    v = "Help"; $swrite(r, "%u", v); $display("%h", r);
    $swrite(r, "a%cb", 8'd0); $display("%h", r);
    $swrite(r, "x%uy", 16'h4142); $display("%h", r);
    w = 70'h3f_4142_4344_4546_4748; $swrite(r, "%u", w); $display("%h", r);
  end
endmodule
"""

_SCOPE = """module sub;
  reg [8*12:1] s;
  initial begin : blk
    #1 $swrite(s, "%m"); $display("%0s", s);
  end
endmodule
module t;
  real r;
  sub u();
  initial begin r = 1.5; $display("%m %g", r); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_binary_conversions(engine: str, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(_BINARY, engine) == [
        "-1 xxxxxxxxxxxxxxxx",  # (the `$sformat` text ends at a NUL: too short)
        "2 87654321fedcba98 41424344",
        "1 41424344",
        "1 0098",
        "1 0000000021fedcba98",
        "2 2ac3x50f1ez2d3c4b5 2ac3050f1e02d3c4b5",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_binary_conversion_past_the_end(engine: str, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(_FILE, engine) == ["2 41424344 3f123456789abcxdzf " + "x" * 32, "-1"]


@pytest.mark.parametrize("engine", ENGINES)
def test_reals_times_scopes_and_target_conversions(engine: str) -> None:
    assert _run(_REALS_TIMES_SCOPES, engine) == [
        "1 200000",
        "3 1500 xxxx 0",
        "2 20 6789",
        "2 12 3",
        "3 65532 0 0001zzzz",
        "2 0.01 0",
        "2 2.003 -1.001",
        "1 1230",
        "1 6000",
        "-1 abc",
        "1 t",
        "1 t.u.blk",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_swrite_binary_formats(engine: str) -> None:
    assert _run(_SWRITE, engine) == [
        "0000000048656c70206d6521",
        "000000000000000048656c70",
        "000000000000000041424344",
        "000000000000000000434241",
        "0000000000000000706c6548",
        "000000000000000000000061",
        "000000000000000000784241",
        "00000048474645444342413f",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_sformatf_scope_in_an_instance_with_reals(engine: str) -> None:
    assert _run(_SCOPE, engine) == ["t 1.5", "t.u.blk"]
