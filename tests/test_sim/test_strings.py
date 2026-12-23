"""SystemVerilog `string` variables (sim/strings.py), on every engine
(expected values: Icarus 14, where it supports the construct; the rest per
IEEE 1800-2017 6.16).

Found 2026-11-23 (sv-tests 6.16.x, 7.8 literals): a `string` variable had no
width and stored one bit on every engine, so `s = "abc"; $display("%s", s)`
printed a blank.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.strings import STRING_WIDTH, eval_string_function, string_bytes, string_value
from veriforge.sim.testbench import Simulator
from veriforge.sim.value import Value

from .engines import ENGINES


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=1000)
    return sim.display_output


_BASICS = """\
module tb;
  string s, t, u, e;
  string arr [2];
  int i;
  byte c;
  initial begin
    s = "abc"; t = "abd";
    $display("[%s] [%0s] [%5s] [%-5s]|", s, s, s, s);
    $display(s);
    $display("lt %0d %0d %0d", s < t, "b" < s, s < "abcd");
    u = {s, "-", t};
    $display("cat [%s] len=%0d", u, u.len());
    u = {3{s}};
    $display("rep [%s]", u);
    s[0] = "Y"; $display("idx [%s] %0d %0d", s, s[1], s[7]);
    $display("sub [%s] [%s]", t.substr(1, 2), t.substr(2, 1));
    s.itoa(-15); $display("itoa [%s]", s);
    s.hextoa(255); $display("hextoa [%s]", s);
    s.octtoa(8); $display("octtoa [%s]", s);
    s.bintoa(5); $display("bintoa [%s]", s);
    e = "12ab"; $display("atoi %0d", e.atoi());
    e = "ff_g"; $display("atohex %0d", e.atohex());
    arr[0] = "zero"; arr[1] = {arr[0], "!"};
    $display("arr [%s] [%s]", arr[0], arr[1]);
    s = $sformatf("v=%0d [%s]", 7, t);
    $display("sf [%s] %0d", s, s.len());
    $sformat(s, "%0d-%s", 3, t); $display("sformat [%s]", s);
    $swrite(s, "a", 5, "b"); $display("swrite [%s]", s);
    for (i = 0; i < 3; i++) s = {s, "."};
    $display("loop [%s]", s);
    s = "";
    $display("eq %0d %0d [%s]", s == "", t == "abd", s);
    c = "Q"; s = c; $display("byte [%s]", s);
    $display("x%sx", e.substr(9, 9));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_string_basics(engine):
    assert _run(_BASICS, engine) == [
        "[abc] [abc] [  abc] [abc  ]|",
        "abc",
        "lt 1 0 1",
        "cat [abc-abd] len=7",
        "rep [abcabcabc]",
        "idx [Ybc] 98 0",
        "sub [bd] []",
        "itoa [-15]",
        "hextoa [ff]",
        "octtoa [10]",
        "bintoa [101]",
        "atoi 12",
        "atohex 255",
        "arr [zero] [zero!]",
        "sf [v=7 [abd]] 9",
        "sformat [3-abd]",
        "swrite [a          5b]",
        "loop [a          5b...]",
        "eq 1 1 []",
        "byte [Q]",
        "xx",
    ]


_SUBPROGRAMS = """\
module tb;
  function automatic string twice(string a);
    return {a, a};
  endfunction
  function automatic string shout(input string a, input int n);
    string r;
    r = a.toupper();
    for (int i = 0; i < n; i++) r = {r, "!"};
    return r;
  endfunction
  function automatic int sl(string a);
    return a.len() + 1;
  endfunction
  task automatic greet(input string who, output string msg);
    msg = {"hi ", who};
  endtask
  reg clk = 0;
  always #5 clk = ~clk;
  string q, s = "go", m;
  int k = 0, l = 0;
  reg [69:0] wide = 70'h3f_0123456789abcdef0;
  always @(posedge clk) q <= {q, "+"};
  always @(posedge clk) if (s == "go") k <= k + 1;
  always @(posedge clk) l <= sl(s);
  initial begin
    $display("twice [%s] [%s] shout [%s]", twice("ab"), twice("c"), shout("hey", 2));
    greet("bob", m);
    $display("greet [%s] %0d", m, m.len());
    $display("cmp %0d %0d %0d icmp %0d", m.compare("hi bob"), m.compare("i"), m.compare("hi"), m.icompare("HI BOB"));
    $display("getc %0d %0d", m.getc(1), m.getc(99));
    m.putc(0, "Z"); m.putc(50, "Q"); $display("putc [%s] lower [%s]", m, m.tolower());
    m = "1_0z"; $display("%0d %0d %0d %0d", m.atoi(), m.atohex(), m.atooct(), m.atobin());
    m = $sformatf("%h|%0d", wide, wide);
    $display("[%s] %0d", m, m.len());
    #22;
    $display("q [%s] k=%0d l=%0d", q, k, l);
    s = "stop!";
    #20;
    $display("k=%0d l=%0d", k, l);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_string_functions_tasks_and_processes(engine):
    # (`l <= sl(s)`: a native process calling a function that uses a string
    # method -- compiled used to compile the function natively and read the
    # method as 0, or raise for a string return; it now runs on the reference
    # executor, sv_functions.mark_reference_processes.)
    assert _run(_SUBPROGRAMS, engine) == [
        "twice [abab] [cc] shout [HEY!!]",
        "greet [hi bob] 6",
        "cmp 0 -1 1 icmp 0",
        "getc 105 0",
        "putc [Zi bob] lower [zi bob]",
        "10 16 8 2",
        "[30123456789abcdef0|886755484005522267888] 40",
        "q [++] k=2 l=3",
        "k=2 l=6",
    ]


_PORTS = """\
module child(input string name, output int n);
  string tag;
  always @(name) n = name.len();
  initial begin tag = "kid"; #1 $display("child [%s] [%s]", name, tag); end
endmodule
module tb;
  string s = "go";
  int cn;
  child u(.name(s), .n(cn));
  initial begin
    #2 s = "stop!";
    #1 $display("cn=%0d tag=%s", cn, u.tag);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_string_ports_and_hierarchy(engine):
    # (Icarus 14 doesn't elaborate a `string` port.)
    assert _run(_PORTS, engine) == ["child [go] [kid]", "cn=5 tag=kid"]


def test_unsupported_methods_fail_explicitly():
    src = "module tb; string s; real r; initial s.realtoa(r); endmodule\n"
    design = parse_text(src)
    with pytest.raises(NotImplementedError, match="realtoa"):
        Simulator(design.get_module("tb"), design=design)


def test_values():
    s = string_value("abc")
    assert s.width == STRING_WIDTH
    assert string_bytes(s) == b"abc"
    assert string_bytes(Value(0x61_00_62, width=24)) == b"ab"  # (NUL bytes dropped)
    assert string_bytes(string_value("x" * 2000)) == b"x" * 1024  # (the last STRING_BYTES characters)
    sub = eval_string_function("$__vf_str_substr", [s, Value(1, width=32), Value(5, width=32)])
    assert string_bytes(sub) == b""
    neg = eval_string_function("$__vf_str_itoa", [Value(0xF1, width=8)], first_signed=True)
    assert string_bytes(neg) == b"-15"


@pytest.mark.parametrize(
    "decl", ["string w [int];", "int m [string];", "typedef int t; int z [t];", "bit [69:0] a [longint];"]
)
def test_associative_arrays_fail_explicitly(decl):
    # (`[key_type]` parsed as a size: a fixed array over an invented range.)
    design = parse_text(f"module tb; {decl} endmodule\n")
    with pytest.raises(NotImplementedError, match="Associative arrays"):
        Simulator(design.get_module("tb"), design=design)


def test_fixed_arrays_sized_by_a_parameter_still_work():
    src = 'module tb; parameter N = 3; string s [N]; initial begin s[2] = "x"; $display("%s", s[2]); end endmodule\n'
    assert _run(src, "reference") == ["x"]


# A `string` argument where a format would be is one, read when the call
# runs, as a literal is (ivtest sv_string3); one a format consumes is data,
# and a register's text is a number. It printed the format's text (`%0s`).
_STRING_FORMAT = """\
module tb;
  string f, g; reg [8*3:1] r; reg [69:0] w;
  initial begin
    f = "%0s"; g = "<%0d>"; r = "%0d"; w = {6'h2a, 64'h1};
    $display(f, "A");
    $display("x", g, 5);
    $display(g, 7, f, "B");
    $display("%s|%s", f, g);
    $display("%s", f, g, 3);
    $display(r, 9);
    g = "%h.";
    $display(g, w, f, $sformatf(g, 8'hc3));
    $display(f, "C");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_string_variable_is_a_format(engine):
    assert _run(_STRING_FORMAT, engine) == [
        "A",
        "x<5>",
        "<7>B",
        "%0s|<%0d>",
        "%0s<3>",
        " 2437220          9",
        "2a0000000000000001.c3.",
        "C",
    ]


_LOWERED_TEXT = """\
`timescale 1ns/1ps
module tb;
  realtime rtime;
  initial begin
    repeat (2) begin
      rtime = $realtime;
      $display("%4t,", rtime,, $realtime);
      #0.6;
    end
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_lowered_real_text_is_not_a_format(engine):
    # `,, $realtime` lowers to a `$sformatf` in a format's place: its text
    # is data, not a runtime format (pr1985582).
    assert _run(_LOWERED_TEXT, engine) == ["   0, 0.000", " 600, 0.600"]
