"""Bugs ivtest's gold files found on every engine (2026-11-26; the corpus is
compared with Icarus's output, ``--corpus=ivtest``).

- An empty `$display` argument (``$display(10, , "x")``) did not parse; it
  prints one space (IEEE 1800-2017 21.2.1.1).
- `$urandom` and `$urandom_range` read x; they now give Icarus's sequence.
- A system task or function no engine implements read x or did nothing; the
  simulator now refuses the design (`system_calls.check_system_calls`).
- A positional parameter override (``m #(3) u (...)``) was dropped: Earley
  parsed it as a UDP instance.
- Instances of one module with different overrides shared the first
  instance's resolved port widths.
- A ``signed`` enum variable printed unsigned.
- Under ``run_step()`` the reference engine lost the last step's output (a
  final `$monitor` line).
- (2026-11-27, ivtest mem1) An ``always @(posedge clk)`` block with a delay
  in its body didn't wait for the next edge after it: it repeated after the
  delay (vm and compiled from time 0, without an edge at all).
- An explicit level list (``@(a or b)``) was taken for ``@*``: the block
  woke on what its body read (``always @(w) k = 7;`` never ran).
- Reference ended a `$write` line at the end of each ``run()`` (and when
  ``display_output`` was read), so the next `$write` started a new entry
  and the joined output had a blank line in it.
- (2026-11-27, the level-list fix exposed these) Every ``event``
  declaration was dropped from the model, ``@ e`` (no parentheses) was read
  as ``@*``, vm's first ``-> e`` left the event at x (no wake), compiled
  never synced a coroutine's ``-> e`` back (and refused ``->`` in a compiled
  block), and vm woke ``@(e)`` twice for an ``always_comb``'s trigger at
  time 0.
- A plain ``case`` never matched an x/z item (``4'bxxxx``), and reference
  took a ``default`` placed before the matching item (ivtest always3.1.6D).
- ``@(posedge a or negedge a)`` woke on the negedges only: the edge map kept
  one edge per signal.
- vm-fast lost a wide nonblocking assignment made at start-up (an
  ``always_comb``'s, or one the initial blocks' t=0 edge fired).

The expected output is Icarus 12's.
"""

from __future__ import annotations

import logging

import pytest

from veriforge.codegen.verilog_emitter import emit_design, emit_expression, emit_module
from veriforge.model import EmptyArgument
from veriforge.model.statements import SystemTaskCall
from veriforge.reduce import parse_text
from veriforge.sim.elaborate import ElaborationError
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, *, stepped: bool = False) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    if stepped:
        sim.run(max_time=0)
        while sim.run_step(max_time=1000):
            pass
    else:
        sim.run(max_time=1000)
    return "\n".join(sim.display_output).splitlines()


_EMPTY = """\
module top;
  reg [69:0] big = 70'h3f_0123_4567_89ab_cdef;
  initial begin
    $display("%h",, big);
    $display(10, , "x");
    $display("[", , "]");
    $write("a", , "b\\n");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_empty_display_argument(engine):
    # (`%h` takes the empty argument, so `big` prints in decimal.)
    assert _run(_EMPTY, engine) == ["201162226862172918238703", "         10 x", "[ ]", "a b"]


def test_empty_argument_round_trips():
    design = parse_text(_EMPTY)
    text = emit_module(design.get_module("top"))
    assert '$display(10, , "x");' in text
    assert emit_module(parse_text(text).get_module("top")) == text
    calls = [n for n in design.get_module("top").initial_blocks[0].body.statements if isinstance(n, SystemTaskCall)]
    assert isinstance(calls[1].arguments[1], EmptyArgument)


_URANDOM = """\
module top; integer s, i; reg [31:0] u;
  initial begin
    s = 0;
    for (i = 0; i < 3; i = i + 1) begin u = $urandom; $display("urandom %h  random(s) %h", u, $random(s)); end
    s = 0;
    for (i = 0; i < 3; i = i + 1)
      $display("urange %0d %0d  random %0d", $urandom_range(16, 0), $urandom_range(2, 5), $random(s));
    s = 7; $display("seeded %h %h", $urandom(s), s);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_urandom_sequence(engine):
    assert _run(_URANDOM, engine) == [
        "urandom 92153524  random(s) 12153524",
        "urandom 40895e81  random(s) c0895e81",
        "urandom 0484d609  random(s) 8484d609",
        "urange 3 4  random 303379748",
        "urange 13 2  random -1064739199",
        "urange 0 4  random -2071669239",
        "seeded 00076200 0007609c",
    ]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("call", "name"),
    [("x = $nosuchfunc(-1);", "$nosuchfunc"), ("$nosuchtask;", "$nosuchtask")],
)
def test_unknown_system_call_is_rejected(engine, call, name):
    src = f"module top; integer x; initial begin {call} end endmodule"
    with pytest.raises(NotImplementedError, match=r"not supported by the simulator: \$" + name[1:]):
        _run(src, engine)


_OVERRIDES = """\
module top;
  reg [2:0] a = 3'd2, b = 3'd1; wire [2:0] z1, z2, z3, z4;
  reg [69:0] wa = 70'h3f_ffff_ffff_ffff_fffe, wb = 70'h3; wire [69:0] zw;
  body #(3) u1 (a, b, z1);
  body #(3, 0) u2 (a, b, z2);
  hdr #(3) u3 (a, b, z3);
  nonansi #(3) u4 (a, b, z4);
  body #(70) uw (wa, wb, zw);
  initial begin #1 $display("%0d %0d %0d %0d %h", z1, z2, z3, z4, zw); end
endmodule
module body (P, Q, R); parameter W = 1, K = 5; input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
module hdr #(parameter W = 1) (input [W:1] P, input [W:1] Q, output [W:1] R); assign R = P + Q; endmodule
module nonansi #(parameter W = 1) (P, Q, R); input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_positional_parameter_override(engine):
    assert _run(_OVERRIDES, engine) == ["3 3 3 3 000000000000000001"]


_HASH_NUMBER = """\
module top;
  reg [69:0] wa = 70'h3f_ffff_ffff_ffff_fffe, wb = 70'h3; wire [69:0] zw; wire [2:0] z;
  body #3 u1 (wa[2:0], wb[2:0], z);
  body #70 uw (wa, wb, zw);
  initial #1 $display("%0d %h", z, zw);
endmodule
module body (P, Q, R); parameter W = 1; input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unparenthesized_override(engine):
    # (`m #3 u (...)`: the number is a token, not an expression; building it
    # raised a TypeError, which failed the parse of every UDP with a delay.)
    assert _run(_HASH_NUMBER, engine) == ["1 000000000000000001"]


def test_positional_override_round_trips():
    text = emit_module(parse_text(_OVERRIDES).get_module("top"))
    assert "body #(3, 0) u2 (a, b, z2);" in text
    assert "body #(70) uw (wa, wb, zw);" in text


_SHARED = """\
module top;
  reg [69:0] a, b; wire [69:0] z0, z1, z2, n0, n1, n2;
  addp #(.W(70)) u2 (.P(a), .Q(b), .R(z2)); addn #(.W(70)) m2 (.P(a), .Q(b), .R(n2));
  addp #(.W(3)) u1 (.P(a), .Q(b), .R(z1)); addn #(.W(3)) m1 (.P(a), .Q(b), .R(n1));
  addp u0 (.P(a), .Q(b), .R(z0)); addn m0 (.P(a), .Q(b), .R(n0));
  initial begin
    a = 70'h3f_ffff_ffff_ffff_fff6; b = 70'd3;
    #1 $display("%0d %0d %h / %0d %0d %h", z0, z1, z2, n0, n1, n2);
  end
endmodule
module addp #(parameter W = 1) (input [W-1:0] P, input [W-1:0] Q, output [W-1:0] R); assign R = P + Q; endmodule
module addn (P, Q, R); parameter W = 1; input [W-1:0] P, Q; output [W-1:0] R; assign R = P + Q; endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_instances_with_different_overrides_have_their_own_widths(engine):
    assert _run(_SHARED, engine) == ["1 1 3ffffffffffffffff9 / 1 1 3ffffffffffffffff9"]


_SIGNED_ENUM = """\
module top;
  typedef enum bit signed [7:0] {rn = -1, yn = -2} e_t;
  enum logic signed [69:0] {wa = -70'sd3, wb = 5} w;
  enum int {ia = -4, ib} iv;
  e_t nl;
  initial begin
    nl = rn; w = wa; iv = ia;
    $display("%d %0d %0d %0d", nl, w, iv, nl < 0);
    nl = nl.next; $display("%0d", nl);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_signed_enum_variable(engine):
    assert _run(_SIGNED_ENUM, engine) == ["  -1 -3 -4 1", "-2"]


_MONITOR = """\
module top;
  reg [69:0] a;
  initial begin
    a = 0;
    #1 a = 70'h20_0000_0000_0000_0001;
    #1 a = 70'h3f_ffff_ffff_ffff_ffff;
  end
  initial $monitor("t=%0d a=%h", $time, a);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stepped", [False, True])
def test_last_monitor_line(engine, stepped):
    assert _run(_MONITOR, engine, stepped=stepped) == [
        "t=0 a=000000000000000000",
        "t=1 a=200000000000000001",
        "t=2 a=3fffffffffffffffff",
    ]


_TIMED_CLOCKED = """\
module top;
  reg clk = 0; reg [69:0] w; integer n = 0;
  always #10 clk = ~clk;
  initial #5 w = 0;
  always @(posedge clk) begin
    #1 w = w + 70'h20_0000_0000_0000_0001;
    @(negedge clk) $display("%0t neg w=%h", $time, w);
    #12 $display("%0t late", $time);
  end
  always @(w) n = n + 1;
  initial #120 begin $display("n=%0d", n); $finish(0); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("stepped", [False, True])
def test_timed_clocked_always_waits_for_its_edge(engine, stepped):
    assert _run(_TIMED_CLOCKED, engine, stepped=stepped) == [
        "20 neg w=200000000000000001",
        "32 late",
        "60 neg w=000000000000000002",
        "72 late",
        "100 neg w=200000000000000003",
        "112 late",
        "n=4",
    ]


_LEVEL_LIST = """\
module top;
  reg [69:0] w; reg [69:0] a = 70'h20_0000_0000_0000_0005; reg sel; integer n = 0; integer k = 0; reg [69:0] y;
  initial begin
    #1 w = 1; #1 w = 70'h3f_0000_0000_0000_0000;
    #1 sel = 0; #1 a = 70'h1; #1 sel = 1; #1 a = 70'h2;
    #1 $display("n=%0d k=%0d y=%h", n, k, y);
  end
  always @(w) n = n + 1;
  always @(w) k = 7;
  always @(sel) y = a;
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_explicit_level_list_is_not_implicit(engine):
    # (`@(sel) y = a;`: a's later change alone doesn't wake it, so y keeps 1.)
    assert _run(_LEVEL_LIST, engine) == ["n=2 k=7 y=000000000000000001"]


_WRITE_ACROSS_RUNS = """\
module top;
  reg [69:0] v = 70'h20_0000_0000_0000_0001;
  initial begin
    $write("a %h\\n", v); $write("b");
    #1 $write(" c\\n");
    #1 $display("d");
    $write("e");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_write_line_continues_across_runs(engine):
    design = parse_text(_WRITE_ACROSS_RUNS)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=0)
    assert sim.display_output == ["a 200000000000000001\nb"]
    sim.run(max_time=1)
    while sim.run_step(max_time=100):
        pass
    assert "\n".join(sim.display_output) == "a 200000000000000001\nb c\nd\ne"


_EVENTS = """\
module top;
  event e, f; reg [69:0] w = 0; integer i = 0, j = 0, k = 0, n = 0;
  initial begin
    #1 -> e; #1 -> f; #1 w = 70'h20_0000_0000_0000_0001; #1 -> e;
    #1 $display("i=%0d j=%0d k=%0d n=%0d w=%h", i, j, k, n, w);
  end
  always @ e i = i + 1;
  always @(e or f) j = j + 1;
  always @(f or w) k = k + 1;
  initial begin @ f n = n + 1; @(e) n = n + 10; end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_named_events(engine):
    assert _run(_EVENTS, engine) == ["i=2 j=3 k=2 n=11 w=200000000000000001"]


def test_event_declarations_and_bare_event_control_round_trip():
    src = "module top; event e, f; event g [3:0]; integer i; always @ e i = 1; initial begin @ f i = 2; -> e; end endmodule"
    module = parse_text(src).get_module("top")
    assert [(v.name, v.kind.value) for v in module.variables if v.name != "i"] == [
        ("e", "event"),
        ("f", "event"),
        ("g", "event"),
    ]
    assert [e.signal.name for e in module.always_blocks[0].sensitivity_list] == ["e"]
    text = emit_module(module)
    assert "event e;" in text
    assert "event g [3:0];" in text
    assert "always @(e) i = 1;" in text
    assert emit_module(parse_text(text).get_module("top")) == text


_COMB_EVENT = """\
module top;
  reg i1, o1; event t; integer c = 0; reg [69:0] w = 0;
  always_comb begin o1 = i1; -> t; end
  always @(t) begin c = c + 1; w = w + 70'h20_0000_0000_0000_0001; end
  initial begin #1 $display("c=%0d w=%h", c, w); i1 = 1; #1 $display("c=%0d w=%h", c, w); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_always_comb_event_trigger_wakes_once(engine):
    # (ivtest br_gh508a.)
    assert _run(_COMB_EVENT, engine) == ["c=1 w=200000000000000001", "c=2 w=000000000000000002"]


_CASE_XZ = """\
module top;
  reg [3:0] v; reg [69:0] w;
  initial begin
    case (v) 4'b0000: $display("0"); 4'bxxxx: $display("x"); default: $display("d"); endcase
    case (w) 70'b0: $display("w0"); 70'bx: $display("wx"); default: $display("wd"); endcase
    w = {1'b1, 68'h0, 1'bx};
    case (w) {1'b1, 68'h0, 1'b0}: $display("no"); {1'b1, 68'h0, 1'bx}: $display("wmix"); default: $display("wd2"); endcase
    v = 4'd3; case (v) default: $display("default first"); 4'd3: $display("three after default"); endcase
    v = 4'b10x1; case (v) 4'b1001: $display("no"); 4'b1011: $display("no"); default: $display("x not 0/1"); endcase
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_case_matches_x_items_and_default_last(engine):
    # (x and z share one encoding, so `4'b1x0z` vs `4'b1x0x` isn't tested.)
    assert _run(_CASE_XZ, engine) == ["x", "wx", "wmix", "three after default", "x not 0/1"]


_BOTH_EDGES = """\
module top;
  reg one; reg [7:0] count = 0; reg [69:0] w = 0; integer n = 0, m = 0;
  initial begin #1 one = 1; repeat (4) #2 one = ~one; end
  always @(posedge one or negedge one) begin count <= count + 1; w <= w + 70'h20_0000_0000_0000_0001; end
  initial forever @(posedge one or negedge one) n = n + 1;
  always @(negedge one or posedge one) m = m + 1;
  initial #10 $display("%0d %h n=%0d m=%0d", count, w, n, m);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_posedge_or_negedge_of_one_signal(engine):
    assert _run(_BOTH_EDGES, engine) == ["5 200000000000000005 n=5 m=5"]


_STARTUP_WIDE_NBA = """\
module top;
  reg [69:0] base = 70'h20_0000_0000_0000_0001, q, r = 0;
  always_comb begin q <= base + 70'h1; r[69:66] <= base[3:0] + 4'd2; end
  initial #1 $display("q=%h r=%h", q, r);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_wide_nonblocking_assignment_at_start_up(engine):
    assert _run(_STARTUP_WIDE_NBA, engine) == ["q=200000000000000002 r=0c0000000000000000"]


_HIERARCHICAL_EVENTS = """\
module top;
  event te;
  reg [69:0] w = 0;
  sub u();
  initial begin #10 -> te; #10 -> u.se; #10 $display("w=%h", w); end
endmodule
module sub;
  event se, own;
  initial #25 -> own;
  always @top.te top.w = top.w + 70'h20_0000_0000_0000_0001;
  always @(se) $display("se %0t", $time);
  always @own $display("own %0t", $time);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_events_in_an_instance_and_through_the_top_module(engine):
    # (ivtest pr572/pr572b: flattening left `-> own` unprefixed, `-> u.se` lost
    # its path, and only reference resolved `@top.te`; `top.w = ...` failed on compiled.)
    assert _run(_HIERARCHICAL_EVENTS, engine) == ["se 20", "own 25", "w=200000000000000001"]


_LOCAL_EVENTS = """\
module top;
  reg [69:0] a;
  task t; event step; fork
    begin #10 a = 70'h20_0000_0000_0000_0001; -> step; #10 a = 2; -> step; end
    begin @step $display("tA %h %0t", a, $time); @step $display("tB %h %0t", a, $time); end
  join endtask
  initial begin : blk
    event e; reg r;
    r = 0;
    fork
      begin #30 -> e; #10 r = ~r; end
      begin @e $display("bE %0t", $time); @r $display("bR %0t", $time); end
    join
  end
  initial #1 t;
  genvar i;
  generate for (i = 0; i < 2; i = i + 1) begin : g
    event ge;
    initial #(50 + i) -> ge;
    always @ge $display("g%0d %0t", i, $time);
  end endgenerate
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_task_block_and_generate_local_events_in_a_fork(engine):
    # (ivtest automatic_task: a task's or block's `event` was dropped by the parser,
    # and a block's locals were hoisted after fork lowering had moved its branches out.)
    assert _run(_LOCAL_EVENTS, engine) == [
        "tA 200000000000000001 11",
        "tB 000000000000000002 21",
        "bE 30",
        "bR 40",
        "g0 50",
        "g1 51",
    ]


_ARMED_AFTER_CHANGE = """\
module top;
  reg r; reg [69:0] w = 0; integer go = 0;
  initial begin r = 0; go = 1; end
  initial begin wait (go); @r w = w + 70'h20_0000_0000_0000_0001; end
  initial begin #10 r = 1; #1 $display("w=%h", w); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_event_control_ignores_a_change_made_before_it_was_armed(engine):
    # (Reference compared with the time step's start, so `r = 0` before `@r` armed woke it.)
    assert _run(_ARMED_AFTER_CHANGE, engine) == ["w=200000000000000001"]


_INSTANCE_INITIALIZERS = """\
module top;
  test #(1) d1();
  test #(70) d70();
  parameter wid = 70;
  localparam X = {4'b1000, {wid{1'b0}}};
  localparam L = 74'h200_0000_0000_0000_0001;
  reg [wid+3:0] x = X;
  reg [73:0] l = L;
  initial #100 $display("%h %h %h", x, l, X);
endmodule
module test;
  parameter wid = 62;
  localparam A = 5;
  localparam X = {4'b1000, {wid{1'b0}}};
  localparam Y = {1'b1, {wid{1'b0}}};
  reg [7:0] a = A;
  reg [wid:0] y = Y;
  reg [wid+3:0] x = X;
  reg [3:0] res;
  initial begin
    #wid;
    res = X/Y; $display("%0d c %b", wid, res);
    res = x/y; $display("%0d v %b a=%h x=%h y=%h", wid, res, a, x, y);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_instance_initializers_wide_parameters_and_replicated_localparams(engine):
    # (ivtest pr3409749: an instance's initializer named an unprefixed parameter,
    # a concatenation with a replication part was x, and vm/vm-fast/compiled read
    # a parameter in an initializer at 32 bits.)
    assert _run(_INSTANCE_INITIALIZERS, engine) == [
        "1 c 1000",
        "1 v 1000 a=05 x=10 y=2",
        "70 c 1000",
        "70 v 1000 a=05 x=2000000000000000000 y=400000000000000000",
        "2000000000000000000 2000000000000000001 2000000000000000000",
    ]


_COMBO_RUNS_ONCE = """\
module top;
  reg clk = 0; reg [3:0] q = 0; reg a = 0; integer n = 0; reg [69:0] w = 0;
  always @(posedge clk) q <= q + 1;
  always @(q or a) begin n = n + 1; w = w + 70'h20_0000_0000_0000_0001; $display("comb q=%0d a=%0d", q, a); end
  initial begin #1 clk = 1; #1 clk = 0; a = 1; #1 clk = 1; #1 $display("n=%0d w=%h", n, w); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("delta_engine", ["scan", "queue"])
def test_combinational_block_runs_once_per_change(engine, delta_engine, monkeypatch):
    # (Compiled ran it again on the next delta iteration when its input was marked
    # earlier in the same one -- here by the NBA of `q`: ivtest pr2951657, time7.)
    if engine != "compiled" and delta_engine == "queue":
        pytest.skip("the delta engine choice is compiled's")
    monkeypatch.setenv("VERIFORGE_DELTA_ENGINE", delta_engine)
    assert _run(_COMBO_RUNS_ONCE, engine) == [
        "comb q=1 a=0",
        "comb q=1 a=1",
        "comb q=2 a=1",
        "n=3 w=200000000000000003",
    ]


_COMBO_WAKES = """\
module top;
  reg [69:0] a = 0; reg [69:0] y1, y2; reg [69:0] d = 0; reg [69:0] r;
  task automatic tk(input [69:0] n, output [69:0] o);
    o = n + 70'h1;
  endtask
  always @(*) begin y1 <= a; y2 <= y1; end
  always_comb begin tk(d, r); end
  initial begin
    #1 a = 70'h20_0000_0000_0000_0005; d = 70'h30_0000_0000_0000_0000;
    #1 $display("y1=%h y2=%h r=%h", y1, y2, r);
    d = 70'h7;
    #1 $display("r=%h", r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("delta_engine", ["scan", "queue"])
def test_combinational_block_wakes_on_its_nbas_and_task_inputs(engine, delta_engine, monkeypatch):
    # (Compiled left a block's NBA targets and a task call's input arguments out
    # of its sensitivity -- the double run used to hide it: ivtest pr1792108 --
    # and the queue engine dropped an NBA that was a block's only write.)
    if engine != "compiled" and delta_engine == "queue":
        pytest.skip("the delta engine choice is compiled's")
    monkeypatch.setenv("VERIFORGE_DELTA_ENGINE", delta_engine)
    assert _run(_COMBO_WAKES, engine) == [
        "y1=200000000000000005 y2=200000000000000005 r=300000000000000001",
        "r=000000000000000008",
    ]


_ASSIGN_DELAYS = """\
module sub #(parameter D = 1) (input [69:0] v, output [69:0] w);
  assign #(D, 2 * D, 3 * D) w = v;
endmodule
module top;
  parameter P = (1:2:3);
  reg a = 0, en = 1; reg [69:0] v = 0; time d = 7;
  wire s3, sz, sp, sv, gy; wire [69:0] w;
  assign #(10, 20, 30) s3 = a;
  assign #(10, 20, 30) sz = en ? a : 1'bz;
  assign #(10) sp = a;
  assign #(d) sv = a;
  wire #4 sn = a;
  wire #(4:5:6) sm = a;
  sub #(.D(3)) u(v, w);
  generate if (1) begin : g
    assign #2 gy = a;
  end endgenerate
  always @(s3) $display("%0t s3=%b", $time, s3);
  always @(sz) if (sz === 1'b0 || sz === 1'b1) $display("%0t sz=%b", $time, sz); else $display("%0t sz off", $time);
  always @(sp) $display("%0t sp=%b", $time, sp);
  always @(sv) if ($time > 40) $display("%0t sv=%b", $time, sv);
  always @(sn) $display("%0t sn=%b", $time, sn);
  always @(sm) $display("%0t sm=%b", $time, sm);
  always @(gy) $display("%0t gy=%b", $time, gy);
  always @(w) $display("%0t w=%h", $time, w);
  initial begin
    #50 a = 1; v = 70'h20_0000_0000_0000_0001;
    #50 a = 0; v = 0;
    #50 en = 0;
    #50 en = 1; d = 3;
    #50 a = 1;
    #5 a = 0;
    #(10:20:30) $display("%0t P=%0d", $time, P);
    #50 $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_continuous_assignment_delays(engine):
    # (Every engine ignored the delay of `assign #...` and `wire #d w = e;`, and
    # `min:typ:max` took the minimum: ivtest pr2728032. Rise/fall/turn-off
    # select by the new value; a pulse shorter than the delay is filtered out;
    # an instance's parameter delay and a 70-bit vector. Sorted: updates due at
    # one time may print in any order.)
    lines = sorted(_run(_ASSIGN_DELAYS, engine), key=lambda line: (int(line.split()[0]), line))
    assert lines == [
        "2 gy=0", "4 sn=0", "5 sm=0", "6 w=000000000000000000", "10 sp=0", "20 s3=0", "20 sz=0",
        "52 gy=1", "53 w=200000000000000001", "54 sn=1", "55 sm=1", "57 sv=1", "60 s3=1", "60 sp=1", "60 sz=1",
        "102 gy=0", "104 sn=0", "105 sm=0", "106 w=000000000000000000", "107 sv=0", "110 sp=0", "120 s3=0",
        "120 sz=0", "180 sz off", "220 sz=0",
        "252 gy=1", "253 sv=1", "254 sn=1", "255 sm=1", "257 gy=0", "258 sv=0", "259 sn=0", "260 sm=0",
        "275 P=2",
    ]  # fmt: skip


def test_continuous_assignment_delay_is_emitted():
    design = parse_text("module top; reg a; wire y; wire #4 w = a; assign #(1, 2, 3) y = a; endmodule")
    text = emit_module(design.get_module("top"))
    assert "assign #(4) w = a;" in text
    assert "assign #(1, 2, 3) y = a;" in text


# (2026-11-29, from the ivtest files that print FAILED on every engine.)
_CONST_AND_CASTS = """\
module sub #(parameter [8:1] Q = 8'h81) (output [1:0] o);
  assign o = {Q[8], Q[1]};
endmodule
module top;
  // Constant functions
  function [11:0] cat(input [3:0] a, input [3:0] b);
    cat = {a, 4'hf, b};
  endfunction
  function [23:0] rep(input [3:0] a, input [3:0] b);
    rep = {2{a, 4'hf, b}};
  endfunction
  function [7:0] swap(input [7:0] v);
    reg [3:0] lo, hi;
    begin
      {hi, lo} = {v[3:0], v[7:4]};
      {swap[3:0], swap[7:4]} = {lo, hi};
    end
  endfunction
  function [7:0] add(input [7:0] l, input [7:0] r);
    add = l + r;
  endfunction
  function [7:0] bits(input [3:0] v);
    integer i;
    begin
      bits = 0;
      for (i = 0; i < 4; i = i + 1) bits[i] = !v[i];
      bits[7:5] = 3'b101;
    end
  endfunction
  function [31:0] text(input [3:0] m);
    integer i;
    begin
      for (i = 0; i < 4; i = i + 1) text[i*8 +: 8] = m[i] ? "1" : "0";
    end
  endfunction
  localparam [15:0] CH = "01";
  function [7:0] pick(input b);
    pick = CH[b*8 +: 8];
  endfunction
  function [71:0] wide(input [69:0] v);
    wide = {v, 2'b11};
  endfunction
  localparam [11:0] F1 = cat(4'h5, 4'ha);
  localparam [23:0] F2 = rep(4'h5, 4'ha);
  localparam [7:0] F3 = swap(8'h5a);
  localparam [7:0] F4 = add(8'hf0, 8'h20);
  localparam [7:0] F5 = bits(4'b0110);
  localparam [31:0] F6 = text(4'b0010);
  localparam [7:0] F7 = pick(1'b1);
  localparam [71:0] F8 = wide(70'h20_0000_0000_0000_0001);
  // Ranged parameters
  parameter [4:1] ap = 4'h8;
  parameter [0:3] asc = 4'b1000;
  parameter [70:1] wp = 70'h20_0000_0000_0000_0001;
  localparam R1 = ap[4];
  localparam [1:0] R2 = ap[4:3];
  localparam R3 = asc[0];
  localparam [1:0] R4 = ap[4-:2];
  localparam R5 = wp[70];
  wire [3:0] g;
  generate if (ap[4]) assign g = 4'h1; else assign g = 4'h2; endgenerate
  wire [0:0] s0 = 0;
  wire [1:0] o;
  sub #(.Q(8'h80)) u (.o(o));
  // Casts
  localparam size1 = 4;
  localparam [5:0] v1 = 6'h3f;
  localparam signed [5:0] v2 = 6'h3f;
  typedef logic [2:0] t3;
  localparam [7:0] C1 = size1'(v1);
  localparam [7:0] C2 = t3'(8'hff);
  // Shifts
  parameter S1 = 8'b10101010 >>> 3'b101;
  parameter S2 = 8'sb10101010 >>> 3'sb110;
  parameter S3 = 8'b00000101 <<< 2;
  // Signed function results
  function automatic signed [3:0] sf(input signed [3:0] v);
    sf = v;
  endfunction
  reg signed [5:0] rv = 6'h3f;
  reg [31:0] r;
  reg [69:0] w;
  initial begin
    #1;
    $display("f %h %h %h %h %b %h %h %h", F1, F2, F3, F4, F5, F6, F7, F8);
    $display("p %b %b %b %b %b %h %b %b", R1, R2, R3, R4, R5, g, ap[s0], o);
    $display("q %b %b %b %b %b", ap[4], ap[4:3], asc[0], wp[70], wp[70-:2]);
    r = size1'(v1) + 'd0; $display("c1 %h", r);
    r = size1'(v2) + 'sd0; $display("c2 %h", r);
    r = t3'(8'hff); $display("c3 %h", r);
    w = size1'(70'h3f_ffff_ffff_ffff_fff7); $display("c4 %h %h %h", w, C1, C2);
    $display("s %b %b %b", S1, S2, S3);
    r = sf(rv); w = sf(rv); $display("sf %h %h", r, w);
    r = 4'(rv) + 'sd0; $display("sc %h", r);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_constant_functions_ranged_parameters_and_casts(engine):
    # Every engine: a concatenation in a constant function read x (its ports'
    # and locals' widths were unknown: constfunc5); a bit, range or
    # concatenation target was skipped and `f = l + r` kept its carry
    # (constfunc3, constfunc14); a string literal into a vector or a select of
    # a string parameter read x (function8, function9). A parameter with a
    # range not `[w-1:0]` was selected as if it were, at run time and in
    # constant expressions (pr3054101a, pr2835632a). `size'(e)` and `t'(e)`
    # with a parameter or type name dropped the cast (size_cast3). `>>>` and
    # `<<<` in a parameter read x (pr2722330a/b). vm, vm-fast and compiled
    # read a signed function's (and a signed cast's) result as unsigned in a
    # block run on the reference executor (a timed initial block).
    assert _run(_CONST_AND_CASTS, engine) == [
        "f 5fa 5fa5fa a5 10 10101001 30303130 30 800000000000000007",
        "p 1 10 1 10 1 1 x 10",
        "q 1 10 1 1 10",
        "c1 0000000f",
        "c2 ffffffff",
        "c3 00000007",
        "c4 000000000000000007 0f 07",
        "s 00000101 11111110 00010100",
        "sf ffffffff 3fffffffffffffffff",
        "sc ffffffff",
    ]


def test_named_size_cast_is_kept():
    design = parse_text("module top; localparam N = 4; reg [7:0] a, y; initial y = N'(a); endmodule")
    assert "y = N'(a);" in emit_module(design.get_module("top"))


_PART_ASSIGN_FORCE = """\
module top;
  parameter P = 2;
  reg [3:0] bus = 4'b0;
  reg [69:0] wide = 70'h0;
  reg [8:1] ob = 8'h00;
  reg [7:0] b = 8'h00;
  wire [8:1] onet = {b[6:0], 1'b1};
  wire [0:3] anet = b[3:0];
  reg clk = 0;
  reg [3:0] q = 0;
  always @(posedge clk) q <= q + 1;
  initial begin
    #1 assign bus[0] = 1'b1;
    bus = 4'b0110;
    $display("1 %b", bus);
    #1 force bus[3:2] = 2'b10;
    bus[3] = 1'b0;
    $display("2 %b", bus);
    #1 deassign bus[0];
    bus = 4'b0000;
    $display("3 %b", bus);
    #1 release bus[3:2];
    bus[2] = 1'b1;
    $display("4 %b", bus);
    #1 force wide[69 -: 4] = 4'hf;
    wide = 70'h1;
    $display("5 %h", wide);
    force wide[P +: 3] = 3'b111;
    wide = 70'h0;
    $display("6 %h", wide);
    release wide[69 -: 4];
    release wide[P +: 3];
    wide = 70'h2;
    $display("7 %h", wide);
    #1 assign ob[8:7] = 2'b11;
    ob = 8'h01;
    $display("8 %h", ob);
    #1 force onet[8] = 1'b0;
    force anet[0] = 1'b1;
    b = 8'hff;
    #1 $display("9 %b %b", onet, anet);
    release onet[8];
    release anet[0];
    b = 8'h00;
    #1 $display("10 %b %b", onet, anet);
    assign q[3] = 1'b1;
    clk = 1; #1 clk = 0;
    $display("11 %b", q);
    #1 deassign q[3];
    clk = 1; #1 clk = 0;
    $display("12 %b", q);
    #1 force wide[65] = 1'b1;
    release wide[69:60];
    wide = 70'h0;
    $display("13 %h", wide);
    force bus[1] = 1'b1;
    release bus;
    bus = 4'b0000;
    $display("14 %b", bus);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assign_and_force_of_a_select(engine):
    # (Every engine ran `assign q[0] = e;` and `force q[3:2] = e;` once, as a
    # blocking assignment, so the next write of `q` overwrote the bits, and
    # `force n[0] = e;` of a driven net did nothing: ivtest assign_deassign_pv,
    # force_release_reg_pv, pr1832097b, pr529. A 70-bit variable, a parameter
    # index, an offset- and an ascending-ranged net, a clocked nonblocking
    # write while a bit is assigned. A release of a wider select, or of the
    # whole variable, ends the forces it covers: ivtest pr2943394.)
    assert _run(_PART_ASSIGN_FORCE, engine) == [
        "1 0111", "2 1011", "3 1000", "4 1100", "5 3c0000000000000001", "6 3c000000000000001c",
        "7 000000000000000002", "8 c1", "9 01111111 1111", "10 00000001 0000", "11 1001", "12 1010",
        "13 000000000000000000", "14 0000",
    ]  # fmt: skip


_UNSIZED = """\
module top;
  reg [34:0] r;
  reg [69:0] w;
  initial begin
    r = 'd17179869184;                       $display("1 %0d", r);
    r = 'h7_ffffffff;                        $display("2 %h", r);
    r = 'o377777777777;                      $display("3 %o", r);
    r = 'b11111111111111111111111111111111111; $display("4 %b", r);
    w = 'h3f_0000_0000_0000_0001;            $display("5 %h", w);
    w = 17179869185;                         $display("6 %0d", w);
    $display("7 %0d %0d %0d %0d %0d", $bits('h0_00000000), $bits('d17179869184), $bits(17179869184), $bits('d4294967295), $bits('b0));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unsized_based_literals_keep_every_digit(engine):
    # (An unsized based literal was cut to 32 bits on every engine (`'d17179869184` read 0): it keeps
    # every digit, sized as Icarus sizes it (`semantics.literal_width`); ivtest big_int.)
    assert _run(_UNSIZED, engine) == [
        "1 17179869184",
        "2 7ffffffff",
        "3 377777777777",
        "4 11111111111111111111111111111111111",
        "5 3f0000000000000001",
        "6 17179869185",
        "7 36 35 36 32 32",
    ]


_SIGNED_DIV = """\
module top;
  reg we;
  reg [7:0] c;
  reg [69:0] cw;
  reg signed [7:0] res;
  wire signed [7:0] r1 = we ? (-$signed(c)) / 8'sd2 : 8'd1;
  wire signed [7:0] r2 = (-$signed(c)) / 8'sd2 + 8'd0;
  wire signed [7:0] r3 = we ? (-$signed(c)) % 8'sd2 : 8'd1;
  wire signed [7:0] r4 = we ? 8'd1 : (-$signed(c)) / 8'sd2;
  wire [69:0] r5 = we ? (-$signed(cw)) / 70'sd2 : 70'd1;
  wire signed [69:0] r6 = we ? (-$signed(cw)) / 70'sd2 : 70'sd1;
  wire [69:0] r7 = (-$signed(cw)) % 70'sd2 + 70'd0;
  wire signed [7:0] r8 = $signed((-$signed(c)) / 8'sd2) + 8'sd0;
  initial begin
    c = 8'd3; cw = 70'd3; we = 1;
    res = we ? (-$signed(c)) / 8'sd2 : 8'd1;
    $display("1 %0d", res);
    res = 1'b0 ? 8'd1 : (-$signed(c)) / 8'sd2;
    $display("2 %0d", res);
    #1 $display("3 %0d %0d %0d %0d", r1, r2, r3, r4);
    $display("4 %h %h %h %0d", r5, r6, r7, r8);
    we = 0;
    #1 $display("5 %0d %0d %0d %0d", r1, r2, r3, r4);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_signed_divide_takes_an_unsigned_context(engine):
    # (A signed `/` or `%` stayed signed in an unsigned context (a ternary with an unsigned branch, an
    # unsigned operand of `+`) on reference and vm: -1, not 126 (ivtest br919). With it, vm-fast's
    # 70-bit signed division died with SIGFPE and compiled's divided unsigned.)
    assert _run(_SIGNED_DIV, engine) == [
        "1 126",
        "2 126",
        "3 126 126 1 1",
        "4 1ffffffffffffffffe 3fffffffffffffffff 000000000000000001 -1",
        "5 1 126 1 126",
    ]


_WIDE_SDIV = """\
module top;
  reg signed [69:0] a, b;
  reg signed [129:0] c, d;
  wire signed [69:0] q = a / b, r = a % b;
  wire signed [129:0] q2 = c / d, r2 = c % d;
  reg signed [69:0] qa, ra;
  always @* begin qa = a / b; ra = a % b; end
  initial begin
    a = -70'sd100000000000000000007; b = 70'sd3;
    #1 $display("%0d %0d %0d %0d", q, r, qa, ra);
    a = 70'sd100000000000000000007; b = -70'sd3;
    #1 $display("%0d %0d %0d %0d", q, r, qa, ra);
    a = -70'sd100000000000000000007; b = -70'sd1000000000000000;
    #1 $display("%0d %0d %0d %0d", q, r, qa, ra);
    a = -70'sd7; b = 70'sd0;
    #1 $display("%0d %0d %0d %0d", q, r, qa, ra);
    a = 70'sbx; b = 70'sd2;
    #1 $display("%0d %0d %0d %0d", q, r, qa, ra);
    a = {1'b1, 69'd0}; b = -70'sd1;
    #1 $display("%0d %0d %0d %0d", q, r, qa, ra);
    c = -130'sd123456789012345678901234567890123; d = 130'sd987654321987;
    #1 $display("%0d %0d", q2, r2);
    c = 130'sd123456789012345678901234567890123; d = -130'sd987654321987;
    #1 $display("%0d %0d", q2, r2);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_wide_signed_divide_and_modulus(engine):
    # (Signed `/` and `%` over 64 bits: reference and vm divided in floating point (low digits lost),
    # vm-fast read its wide operands' empty narrow fields (SIGFPE), compiled divided unsigned. Truncating
    # toward zero, the remainder taking the dividend's sign; by zero and x give x.)
    assert _run(_WIDE_SDIV, engine) == [
        "-33333333333333333335 -2 -33333333333333333335 -2",
        "-33333333333333333335 2 -33333333333333333335 2",
        "100000 -7 100000 -7",
        "x x x x",
        "x x x x",
        "-590295810358705651712 0 -590295810358705651712 0",
        "-124999998748520313653 -784273701612",
        "-124999998748520313653 784273701612",
    ]


_CONSTFUNC = """\
module top;
  function [7:0] swap(input [7:0] value);
    reg [3:0] tmp[1:2];
    begin
      {tmp[1], tmp[2]} = {value[3:0], value[7:4]};
      {swap[3:0], swap[7:4]} = {tmp[2], tmp[1]};
    end
  endfunction
  function integer sum_table(input integer n);
    integer t[0:7];
    integer i;
    begin
      for (i = 0; i < 8; i = i + 1) t[i] = i * i;
      sum_table = 0;
      for (i = 0; i < n; i = i + 1) sum_table = sum_table + t[i];
    end
  endfunction
  function [69:0] wide(input integer k);
    reg [69:0] w[3:0];
    begin
      w[0] = 70'h3f_0000_0000_0000_0001; w[3] = {35'h7_ffff_ffff, 35'd5};
      wide = w[k] ^ w[0];
    end
  endfunction
  function signed [7:0] neg(input integer k);
    reg signed [3:0] s[0:1];
    begin s[0] = -4'sd3; s[1] = 4'sd7; neg = s[k]; end
  endfunction
  function integer f(input integer n); f = n + 2; endfunction
  localparam P1 = swap(8'ha5);
  localparam P2 = sum_table(5);
  localparam [69:0] P3 = wide(3);
  localparam signed [7:0] P4 = neg(0);
  wire [7:0] arr [0:sum_table(3) - 1];
  reg [f(3)-1:0] v;
  reg [7:0] m [0:f(1)];
  initial $display("%h %0d %h %0d %0d %0d %0d", P1, P2, P3, P4, $size(arr), $bits(v), $size(m));
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_constant_function_local_arrays_and_function_ranges(engine):
    # (A local array in a constant function made it read x (ivtest constfunc15); a declaration range
    # calling a function (`reg [f(3)-1:0] v`) was 1 bit wide in a module that isn't flattened.)
    assert _run(_CONSTFUNC, engine) == [
        "5a 30 00fffffff800000004 -3 5 5 4",
    ]


_CASTS = """\
module top;
  byte b; shortint s; int i; reg [69:0] w; real r;
  reg [3:0] u4 = 4'hf; reg signed [3:0] s4 = -4'sd1; reg [15:0] h = 16'h8f0f;
  wire [15:0] cw = byte'(s4) + 'd0;
  wire [69:0] cw2 = longint'(s4) + 'd0;
  initial begin
    b = byte'(16'h0f0f);       $display("1 %h", b);
    s = byte'(4'shf) + 'd0;    $display("2 %h", s);
    s = byte'(u4) + 'd0;       $display("3 %h", s);
    w = longint'(s4);          $display("4 %h", w);
    w = longint'(s4) + 70'd0;  $display("5 %h", w);
    w = int'(u4) + 70'd0;      $display("6 %h", w);
    i = shortint'(h);          $display("7 %h", i);
    r = -15.6; i = int'(r);    $display("8 %0d", i);
    r = 14.5; b = byte'(r);    $display("9 %0d", b);
    w = time'(s4) + 70'd0;     $display("10 %h", w);
    #1 $display("11 %h %h", cw, cw2);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_integer_type_casts(engine):
    # (`byte'(e)`, `shortint'(e)`, `int'(e)`, `longint'(e)`, `time'(e)` were dropped, keeping e alone:
    # `byte'(16'h0f0f)` kept 16 bits, `byte'(4'shf)` wasn't sign-extended (ivtest sv_cast_integer).)
    assert _run(_CASTS, engine) == [
        "1 0f",
        "2 00ff",
        "3 000f",
        "4 3fffffffffffffffff",
        "5 00ffffffffffffffff",
        "6 00000000000000000f",
        "7 ffff8f0f",
        "8 -16",
        "9 15",
        "10 00ffffffffffffffff",
        "11 00ff 00ffffffffffffffff",
    ]


_NB_REAL = """\
module top;
  reg out; real rout; reg [69:0] w; reg [7:0] mem [0:3]; real rarr [0:1]; integer d, cnt;
  event e;
  initial begin
    out <= #1 1'b1; out <= #3 1'b0; out <= #5 1'b1;
    rout <= #1 1.0; rout <= #3 3.0; rout <= #5 5.0;
    w <= #1 70'h1; w <= #3 {1'b1, 69'h2}; w <= #5 70'h3;
    mem[1] <= #1 8'd1; mem[1] <= #3 8'd3; mem[2] <= #2 8'd22; mem[1] <= #5 8'd5;
    rarr[1] <= #1 1.5; rarr[1] <= #3 3.5;
    #2 $display("2 %b %0.1f %h %0d %0d %0.1f", out, rout, w, mem[1], mem[2], rarr[1]);
    #2 $display("4 %b %0.1f %h %0d %0d %0.1f", out, rout, w, mem[1], mem[2], rarr[1]);
    #2 $display("6 %b %0.1f %h %0d %0d %0.1f", out, rout, w, mem[1], mem[2], rarr[1]);
    d = 2; rarr[0] <= #(d) 7.5;
    #1 $display("7 %0.1f", rarr[0]);
    #2 $display("9 %0.1f", rarr[0]);
    rarr[0] <= repeat (cnt) @(e) 2.5;
    #1 $display("10 %0.1f", rarr[0]);
    rarr[0] <= @(e) 6.5;
    #1 $display("11 %0.1f", rarr[0]);
    -> e;
    #1 $display("12 %0.1f", rarr[0]);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_delayed_nonblocking_assignments_to_reals(engine):
    # (`r <= #d v;` of a real waited out the delay like a blocking assignment (ivtest nb_delay), a real
    # array word took integer bits, and an x `repeat` count never assigned (real_array_nb).)
    assert _run(_NB_REAL, engine) == [
        "2 1 1.0 000000000000000001 1 x 1.5",
        "4 0 3.0 200000000000000002 3 22 3.5",
        "6 1 5.0 000000000000000003 5 22 3.5",
        "7 0.0",
        "9 7.5",
        "10 2.5",
        "11 2.5",
        "12 6.5",
    ]


_NBA_ORDER = """\
module top;
  reg [7:0] b = 0, c = 0;
  reg [69:0] w = 0;
  reg [7:0] mem [0:3];
  initial begin mem[1] = 0; #2 b <= 8'd9; w <= {1'b1, 69'h5}; end
  initial begin #2 $display("A %0d %0d %h %0d", b, c, w, mem[1]); end
  initial begin #1; #1 $display("B %0d %0d %h %0d", b, c, w, mem[1]); end
  initial begin c <= #2 8'd5; mem[1] <= #2 8'd7; end
  initial begin #1; #1 $display("C %0d %0d %h %0d", b, c, w, mem[1]); end
  initial begin #3 $display("D %0d %0d %h %0d", b, c, w, mem[1]); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_delayed_nba_lands_after_the_steps_other_processes(engine):
    # (vm, vm-fast and compiled applied an `initial` block's NBA as soon as it
    # suspended, so another block waking in the same step (`#2 $display(b)`
    # beside `#2 b <= 9;`) saw the new value; the NBA region follows every
    # process the step's events wake, as on reference and Icarus.)
    assert _run(_NBA_ORDER, engine) == [
        "A 0 0 000000000000000000 0",
        "B 0 0 000000000000000000 0",
        "C 0 0 000000000000000000 0",
        "D 9 5 200000000000000005 7",
    ]


_PKG_CALLS = """\
parameter int UNIT_W = 3;
typedef logic [UNIT_W-1:0] unit_t;
function automatic int unit_sq(input int x); return x * x; endfunction
package pk;
  parameter int W = 70;
  typedef logic [W-1:0] wide_t;
  typedef logic signed [3:0] nib_t;
  function automatic int add1(input int x); return x + 1; endfunction
  function automatic wide_t flip(input wide_t x); return ~x + add1(0); endfunction
endpackage
module child(input logic [7:0] i, output logic [7:0] o);
  assign o = pk::add1(i) + unit_sq(2);
endmodule
module top;
  localparam int P = pk::add1(41);
  logic [7:0] i = 8'd10, o;
  logic [69:0] w = 70'h1;
  unit_t u = '1;
  child c(.i(i), .o(o));
  initial begin
    #1;
    $display("%0d %0d %0d %0d", P, o, unit_sq(UNIT_W), $bits(u));
    $display("%h", pk::flip(w));
    $display("%0d %0d", pk::nib_t'(4'hc), pk::nib_t'(4'h3));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_package_qualified_calls_casts_and_unit_scope(engine):
    # (`pk::f(x)`, `pk::t'(e)` and declarations outside every module did not
    # parse. A qualified call copies the package function in, with the
    # package parameters, types and functions it uses; a cast to a signed
    # typedef is signed; the compilation-unit scope is the implicit `$unit`
    # package every module imports, written back at the top level.)
    expected = [
        "42 15 9 3",
        "3fffffffffffffffff",
        "-4 3",
    ]
    assert _run(_PKG_CALLS, engine) == expected
    assert _run(emit_design(parse_text(_PKG_CALLS)), engine) == expected


_PKG_TASK = """\
package pk;
  parameter int W = 70;
  function automatic int add1(input int x); return x + 1; endfunction
  task automatic show(input logic [W-1:0] x, output int n); $display("show %h", x); n = add1(W); endtask
endpackage
module top;
  int n;
  initial begin pk::show({1'b1, 69'hab}, n); $display("%0d", n); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_package_qualified_task_call(engine):
    # (`pk::t(x);` -- IEEE 1800 13.4's ps_or_hierarchical_tf_identifier; Icarus
    # rejects it, so this one is checked by hand.)
    assert _run(_PKG_TASK, engine) == ["show 2000000000000000ab", "71"]


_INC_DEC = """\
module child;
  integer n;
  reg [69:0] w;
  initial begin
    n = 0; w = 70'h3fffffffffffffffff;
    while (n++ < 3) $display("c %0d", n);
    $display("w %h %h", w++, w);
    $display("w %h", --w);
  end
endmodule
module top;
  integer i, j; real r; reg [7:0] m [0:3]; reg [3:0] x [0:3]; byte sb, sj; reg a0;
  child u();
  task automatic fill(input integer cnt);
    integer p;
    begin
      p = 0;
      repeat (cnt) m[p++] = p * 10;
      j = p++;
      $display("p %0d j %0d", p, j);
    end
  endtask
  initial begin
    #1 fill(3);
    $display("m %0d %0d %0d", m[0], m[1], m[2]);
    i = 5; j = i++ + i++; $display("j %0d i %0d", j, i);
    r = 1.5; $display("r %0.2f %0.2f", r++, ++r);
    i = 1; j = (i > 0) ? i-- : i++; $display("t %0d %0d", i, j);
    sb = 127; sj = sb++; $display("sb %0d %0d", sb, sj);
    i = 0; m[i++]++; $display("m0 %0d i %0d", m[0], i);
    i = 0; x[0] = 1; x[i++] += 2; $display("x0 %0d i %0d", x[0], i);
    i = 0; a0 = 0;
    if (a0 && i++) $display("no");
    $display("sc %0d", i);
    case (i++) 1: $display("one"); default: $display("other %0d", i); endcase
    i = 0; x[0] = 0; x[1] = 0;
    x[i++] <= 4'd7; x[i] <= i++;
    #1 $display("%0d %0d %0d", x[0], x[1], i);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_increment_and_decrement_in_expressions(engine):
    # (`i++`/`--i` as operands did not parse; only statements did. Icarus's
    # output: the right-hand side is evaluated before a target's index, and
    # `x[i++] += 2` increments once. A local variable works in a statement's
    # right-hand side or index.)
    expected = [
        "c 1",
        "c 2",
        "c 3",
        "w 3fffffffffffffffff 000000000000000000",
        "w 3fffffffffffffffff",
        "p 4 j 3",
        "m 0 10 20",
        "j 11 i 7",
        "r 1.50 3.50",
        "t 0 1",
        "sb -128 127",
        "m0 1 i 1",
        "x0 3 i 1",
        "sc 0",
        "other 1",
        "7 0 2",
    ]
    assert _run(_INC_DEC, engine) == expected
    assert _run(emit_design(parse_text(_INC_DEC)), engine) == expected


_ASSIGN_EXPR = """\
module top;
  integer a, b, c, d, k, i;
  reg [69:0] w;
  initial begin
    a = 3; b = (a -= 1); $display("%0d %0d", a, b);
    a = (b = (c = 5)); $display("%0d %0d %0d", a, b, c);
    a = 1; b = 2; d = ((b += (a += 1) + 1)); $display("%0d %0d %0d", a, b, d);
    k = 0;
    for (i = 0; i < 10; i += 3) k = (k += i) + 1;
    $display("k %0d", k);
    w = 70'h3fffffffffffffffff;
    $display("%h", (w += 70'h1));
    if ((a = 0) || (b <<= 2)) $display("b %0d a %0d", b, a);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assignments_in_expressions(engine):
    # (IEEE 1800 11.3.6 `b = (a += 1)` did not parse. Icarus rejects an
    # assignment in an expression, so this is checked by hand.)
    expected = ["2 2", "5 5 5", "2 5 5", "k 22", "000000000000000000", "b 20 a 0"]
    assert _run(_ASSIGN_EXPR, engine) == expected
    assert _run(emit_design(parse_text(_ASSIGN_EXPR)), engine) == expected


def test_assignment_expression_round_trip_and_local_limit():
    src = "module top; integer i; reg [3:0] x [0:2]; initial begin x[i++] += 2; i = (i -= 1); end endmodule\n"
    text = emit_design(parse_text(src))
    assert "x[i++] += 2;" in text and "i = (i -= 1);" in text
    local = "module top; task automatic t(input integer n); while (n-- > 0) $display(n); endtask endmodule\n"
    with pytest.raises(ValueError, match="local variable"):
        _run(local, "reference")


_INTERFACES = """interface bus #(parameter int W = 8) (input logic clk);
  logic [W-1:0] data;
  logic valid;
  logic [W-1:0] seen;
  modport src (output data, output valid);
  modport snk (input data, input valid, input clk);
  function automatic logic [W-1:0] inv(input logic [W-1:0] v); return ~v; endfunction
  always @(posedge clk) if (valid) seen <= inv(data);
endinterface

module producer #(parameter int W = 8, parameter logic [W-1:0] V = 0) (bus.src b, input logic go);
  always @(posedge go) begin b.data <= V; b.valid <= 1'b1; end
endmodule

module consumer (interface b, output logic [69:0] got);
  always @(posedge b.clk) if (b.valid) got <= b.data;
endmodule

module relay (bus.snk b, output logic [69:0] got);
  consumer c (.b(b), .got(got));
endmodule

module top;
  logic clk = 0, go = 0;
  logic [69:0] g1, g2, g3;
  bus #(.W(70)) wide (.clk(clk));
  bus narrow (clk);
  producer #(.W(70), .V(70'h2_dead_beef_0123_4567)) p1 (.b(wide.src), .go(go));
  producer #(8, 8'h5a) p2 (narrow, go);
  relay r1 (.b(wide), .got(g1));
  relay r2 (.b(narrow.snk), .got(g2));
  consumer c3 (.b(wide), .got(g3));
  always #5 clk = ~clk;
  initial begin
    #2 go = 1;
    #30 $display("%h %h %h", g1, g2, g3);
    $display("%h %h %b", wide.seen, narrow.seen, narrow.valid);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_interface_ports_and_modports(engine):
    # (An interface port, `bus.src b` or `interface b`, did not parse, and an
    # interface kept only its declarations -- its `always` block raised.
    # Interfaces now flatten as modules and each interface port is a port
    # per signal, `b.data`, its direction from the modport or its use. The
    # values are Icarus's for the same design without what Icarus 14
    # rejects: the generic port, `.b(wide.src)` and the pass-through relay.)
    expected = ["02deadbeef01234567 00000000000000005a 02deadbeef01234567", "3d21524110fedcba98 a5 1"]
    assert _run(_INTERFACES, engine) == expected
    assert _run(emit_design(parse_text(_INTERFACES)), engine) == expected


def test_interface_keeps_its_items_and_ports():
    design = parse_text(_INTERFACES)
    iface = design.interfaces[0]
    assert [p.name for p in iface.ports] == ["clk"]
    assert len(iface.always_blocks) == 1 and [f.name for f in iface.functions] == ["inv"]
    text = emit_design(design)
    assert "interface bus #(parameter int W = 8) (input logic clk);" in text
    assert (
        "bus.src b," in text and "interface b," in text and "modport snk(input data, input valid, input clk);" in text
    )
    assert emit_design(parse_text(text)) == text


# An array of interface ports (`bus.snk s[N]`, `s[n].d`), an array of interface
# instances (`bus a[3] ()`, connected whole and by element), an interface's
# parameter through its port (`s[0].W`, `m.W`), a modport list carrying its
# direction (`output d, v`) and an elaboration-time `$fatal` (IEEE 1800-2017
# 20.11): none parsed or elaborated (taxi_axis_register, taxi_axis_broadcast).
# Values from Verilator 5.050 (Icarus 14 rejects modport ports).
_INTERFACE_ARRAYS = """\
interface bus #(parameter W = 8) ();
  logic [W-1:0] d; logic v;
  modport src(output d, v);
  modport snk(input d, v);
endinterface
module merge #(parameter N = 3) (bus.snk s[N], bus.src m);
  localparam W = s[0].W;
  if (m.W != W) $fatal(0, "W %0d != %0d (instance %m)", m.W, W);
  logic [W-1:0] part [N];
  for (genvar n = 0; n < N; n++) begin : g
    if (n == 0) assign part[n] = s[n].v ? s[n].d : '0;
    else assign part[n] = part[n-1] ^ (s[n].v ? s[n].d : '0);
  end
  assign m.d = part[N-1];
  assign m.v = s[N-1].v;
endmodule
module leaf (bus.src o, input [69:0] x);
  assign o.d = x; assign o.v = 1'b1;
endmodule
module top;
  bus #(.W(70)) a[3] ();
  bus #(.W(YW)) y ();
  reg [69:0] x0 = {6'h21, 64'h0123_4567_89ab_cdef}, x1 = {6'h3f, 64'hffff_0000_ffff_0000};
  assign a[0].d = x0; assign a[0].v = 1'b1;
  assign a[1].d = x1; assign a[1].v = 1'b1;
  leaf l2 (.o(a[2]), .x(70'h5));
  merge #(.N(3)) u (.s(a), .m(y));
  initial #1 $display("%h %b", y.d, y.v);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_interface_arrays_and_parameters(engine):
    src = _INTERFACE_ARRAYS.replace("YW", "70")
    assert _run(src, engine) == ["1efedc45677654cdea 1"]
    assert _run(emit_design(parse_text(src)), engine) == ["1efedc45677654cdea 1"]


def test_elaboration_fatal_stops_elaboration():
    # (`%m`: the unnamed generate `if` around the `$fatal` is a scope of its
    # own, `genblk1`, IEEE 1800-2017 27.6.)
    with pytest.raises(ElaborationError, match=r"\$fatal .*: W 8 != 70 \(instance merge\.genblk1\)"):
        _run(_INTERFACE_ARRAYS.replace("YW", "8"), "reference")


_ELABORATION_TASKS = """\
module sub #(parameter W = 8) ();
  if (W > 8) $error("W %0d too wide", W);
  else $info("W is %0d (%h)", W, 70'h3f_0000_0000_0000_0001);
  $warning;
endmodule
module top;
  sub ok();
  initial $display("ran");
endmodule
"""


def test_elaboration_info_and_warning_log(caplog):
    with caplog.at_level(logging.WARNING, logger="veriforge.sim.elaborate"):
        assert _run(_ELABORATION_TASKS, "reference") == ["ran"]
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("$info") and m.endswith(": W is 8 (3f0000000000000001)") for m in messages)
    assert any(m.startswith("$warning") for m in messages)
    with pytest.raises(ElaborationError, match="W 9 too wide"):
        _run(_ELABORATION_TASKS.replace("sub ok()", "sub #(.W(9)) ok()"), "reference")
    text = emit_design(parse_text(_ELABORATION_TASKS))
    assert '$error("W %0d too wide", W);' in text and "$warning;" in text
    assert emit_design(parse_text(text)) == text


# A cast sized by an expression, `(W+1)'(a)`, did not parse
# (taxi_axis_async_fifo). Icarus-checked.
_EXPRESSION_SIZED_CAST = """\
module top;
  parameter W = 67;
  reg [69:0] a = {6'h3f, 64'hffff_0000_ffff_0001};
  wire [79:0] y = (W+1)'(a);
  wire [79:0] z = (W-60)'(a) + 4'(a);
  initial #1 $display("%h %h %0d", y, z, $bits((W+1)'(a)));
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_expression_sized_cast(engine):
    expected = ["000fffff0000ffff0001 00000000000000000002 68"]
    assert _run(_EXPRESSION_SIZED_CAST, engine) == expected
    text = emit_design(parse_text(_EXPRESSION_SIZED_CAST))
    assert "(W + 1)'(a)" in text
    assert _run(text, engine) == expected


# Module instance arrays (IEEE 1364-2005 12.1.2) flattened as one instance,
# so `inv u[3:0] (.a(a), .y(y))` printed the wrong `y` on every engine. A
# connection as wide as its port goes to every element, one N times as wide
# is split (leftmost bits to the leftmost index), an unpacked array of N
# goes element by element. Values from Verilator 5.050 (Icarus 14 agrees
# but leaves the unpacked-array connections undriven).
_INSTANCE_ARRAYS = """\
module inv #(parameter W = 1) (input [W-1:0] a, input [69:0] k, output [W-1:0] y, output [69:0] z);
  assign y = ~a;
  assign z = k ^ {35{a[0], 1'b1}};
endmodule
module top;
  reg [3:0] a = 4'b0110;
  reg [69:0] k = {6'h2a, 64'h0123_4567_89ab_cdef};
  wire [3:0] y; wire [5:0] w; wire hi, lo;
  wire [69:0] z [0:3];
  wire [69:0] zz [2];
  inv u [3:0] (.a(a), .k(k), .y(y), .z(z));
  inv #(.W(3)) v [0:1] (.a(6'b101_001), .k(k), .y(w), .z(zz));
  inv p [1:0] (a[3:2], 70'h0, {hi, lo}, );
  initial #1 begin
    $display("%b %b %b%b", y, w, hi, lo);
    $display("%h %h %h", z[0], z[3], zz[1]);
    $display("%b %h", u[2].y, v[0].z);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_module_instance_arrays(engine):
    expected = ["1001 010110 10", "3f54761032dcfe98ba 3f54761032dcfe98ba 15fedcba9876543210", "0 15fedcba9876543210"]
    assert _run(_INSTANCE_ARRAYS, engine) == expected
    assert _run(emit_design(parse_text(_INSTANCE_ARRAYS)), engine) == expected


@pytest.mark.parametrize("engine", ENGINES)
def test_instance_array_real_connections(engine):
    # (A real connection, or a real port, goes to every element: ivtest
    # pr2976242 raised. Icarus 14.)
    src = """\
module rr(input wire real in, output wire [69:0] y); assign y = {6'h3f, 64'd0} + $rtoi(in * 2); endmodule
module rv(input wire [3:0] in, output wire [3:0] y); assign y = in + 1; endmodule
module top;
  real r = 2.75;
  wire [139:0] y; wire [7:0] v;
  rr a[1:0] (.in(r), .y(y));
  rv b[1:0] (.in(r), .y(v));
  initial #1 $display("%h %h", y, v);
endmodule
"""
    design = parse_text(src)
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == ["fc0000000000000017f0000000000000005 44"]


def test_instance_array_connection_of_wrong_width():
    src = _INSTANCE_ARRAYS.replace(".a(a), .k(k)", ".a(a[2:0]), .k(k)")
    with pytest.raises(ValueError, match="port 'a' is 1 bits and its connection 3"):
        _run(src, "reference")


# Conditional events, `@(posedge clk iff en)` (IEEE 1800-2017 9.4.2.3),
# did not parse. One event: the block's body or the wait runs only while the
# condition holds; several: a hidden pulse keeps the list edge-only. Values
# from Verilator 5.050 (Icarus 14 rejects `iff` here), but `c`'s count:
# Verilator ignores `iff` on a level event and counts the time-0
# initializer, so it is one more on each line.
_EVENT_CONDITIONS = """\
module top;
  reg clk = 0, en = 0, rst = 1;
  reg [69:0] a = 0, b = 0, c = 0, d = 0;
  integer n = 0;
  always @(posedge clk iff en) a <= a + {6'h1, 64'h1};
  always_ff @(posedge clk iff (en && n[0]) or negedge rst)
    if (!rst) b <= {6'h3f, 64'h0};
    else b <= b + 1;
  always @(clk iff (!en && $time > 0)) c = c + 1;
  integer w = 0;
  initial begin
    repeat (4) begin
      @(posedge clk iff (en && !n[0]) or negedge rst);
      w = w + 1;
      $display("%0t w %0d %b", $time, w, rst);
    end
  end
  initial begin
    repeat (3) begin
      @(negedge clk iff en);
      d = d + {6'h2, 64'h5};
      $display("%0t d %h", $time, d);
    end
  end
  initial begin
    for (n = 0; n < 12; n = n + 1) begin
      #5 clk = 1;
      #5 clk = 0;
      #2 en = (n % 3) != 0;
      if (n == 6) rst = 0;
      if (n == 7) rst = 1;
      #1 $display("%0t %h %h %0d", $time, a, b, c);
    end
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_event_conditions(engine):
    expected = [
        "13 000000000000000000 000000000000000000 2",
        "26 000000000000000000 000000000000000000 4",
        "31 w 1 1",
        "36 d 020000000000000005",
        "39 010000000000000001 000000000000000000 4",
        "49 d 04000000000000000a",
        "52 020000000000000002 000000000000000001 4",
        "65 020000000000000002 000000000000000001 6",
        "75 d 06000000000000000f",
        "78 030000000000000003 000000000000000002 6",
        "83 w 2 1",
        "90 w 3 0",
        "91 040000000000000004 3f0000000000000000 6",
        "104 040000000000000004 3f0000000000000000 8",
        "109 w 4 1",
        "117 050000000000000005 3f0000000000000000 8",
        "130 060000000000000006 3f0000000000000001 8",
        "143 060000000000000006 3f0000000000000001 10",
        "156 070000000000000007 3f0000000000000002 10",
    ]
    assert _run(_EVENT_CONDITIONS, engine) == expected
    text = emit_design(parse_text(_EVENT_CONDITIONS))
    assert "always_ff @(posedge clk iff (en && n[0]) or negedge rst)" in text
    assert "@(negedge clk iff en);" in text
    assert _run(text, engine) == expected


# An always block whose list mixes an edge and a level or named event
# (`@(posedge clk or d)`, `@(e or negedge rst)`) ignored the levels on every
# engine: it ran as a clocked block. Icarus-checked.
_MIXED_SENSITIVITY = """\
module top;
  reg clk = 0, d = 0, rst = 1; event e;
  reg [69:0] b = {6'h3f, 64'hffff_ffff_ffff_fffe}; integer k = 0, m = 0;
  always @(posedge clk or d) b = b + 1;
  always @(posedge clk) if (k == 2) -> e;
  always @(e or negedge rst) m = m + 1;
  initial begin
    for (k = 0; k < 4; k = k + 1) begin #5 clk = 1; #5 clk = 0; #2 d = ~d; end
    #1 $display("%h %0d", b, m);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_mixed_edge_and_level_sensitivity(engine):
    assert _run(_MIXED_SENSITIVITY, engine) == ["000000000000000006 1"]


_HIER_PORT_ACTUALS = """\
module box(input clk); reg [69:0] r; logic req; initial r = 70'h3fffffffffffffffff; endmodule
module drv(output logic o, input [69:0] v); assign o = v[69]; endmodule
module top;
  reg clk = 0;
  box inf(.clk(clk));
  drv d(.o(inf.req), .v(inf.r));
  initial #1 $display("%h %b %h", inf.r, inf.req, d.v);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_port_connected_to_an_instance_signal(engine):
    # (`.o(inf.req)`: an output driving another instance's signal stayed a
    # hierarchical name after flattening, which compiled never drove: x.
    # Icarus's output.)
    assert _run(_HIER_PORT_ACTUALS, engine) == ["3fffffffffffffffff 1 3fffffffffffffffff"]


_IMPLICATION = """\
module top;
  reg a, b, c, d;
  reg [69:0] w;
  real r;
  integer i, j, k;
  localparam P = (2 <-> 0) + 2*(0 -> 1) + 4*(0 -> 0 -> 0) + 8*(1 ? 0 : 1 -> 0);
  localparam X = 1'b0 <-> 1'bx;
  localparam [1:0] S = $signed(4'b0110 <-> 4'b1001);
  localparam [7:0] U = $unsigned(-4'sd1);
  localparam [71:0] H = $signed(70'h20000000000000000);
  wire q = a <-> b;
  initial begin
    $display("%0d %b %b %b %h", P, X, S, U, H);
    for (i = 0; i < 3; i = i + 1)
      for (j = 0; j < 3; j = j + 1) begin
        a = i == 0 ? 1'b0 : i == 1 ? 1'b1 : 1'bx;
        b = j == 0 ? 1'b0 : j == 1 ? 1'b1 : 1'bx;
        #1 $display("%b %b: %b %b %b", a, b, a -> b, a <-> b, q);
      end
    a = 1; b = 0; c = 1; d = 0;
    $display("%b %b %b %b %b", d -> d -> d, (d -> d) -> d, a ? b : c -> d, b -> a ? d : c, a || b -> c && d);
    w = 70'h200000000000000000; r = 0.0;
    k = (a -> b) + 3;
    $display("%b %b %b %0d %b", w <-> 1'b1, r -> a, w -> r, k, {a <-> c, b -> 0});
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_logical_implication_and_equivalence(engine):
    # (`->`/`<->`, IEEE 1800 11.4.7: below `?:`, grouping right; ivtest
    # l_equiv*. Neither parsed. The parameters' `x`, `$signed` and
    # `$unsigned` were 8'h78 -- the digit's ASCII -- and x.) Icarus's output.
    expected = [
        "14 x 11 00001111 020000000000000000",
        "0 0: 1 1 1",
        "0 1: 1 0 0",
        "0 x: 1 x x",
        "1 0: 0 0 0",
        "1 1: 1 1 1",
        "1 x: x x x",
        "x 0: x x x",
        "x 1: 1 x x",
        "x x: x x x",
        "1 0 1 1 0",
        "1 1 0 3 11",
    ]
    assert _run(_IMPLICATION, engine) == expected
    assert _run(emit_design(parse_text(_IMPLICATION)), engine) == expected


def test_implication_emits_its_grouping():
    src = """\
module top;
  wire a, b, c, s;
  assign a = b -> c -> s;
  assign b = (a -> c) -> s;
  assign c = s ? a : b -> c;
  assign s = a -> (b ? c : s);
  assign a = (a -> b) ? c : s;
  assign b = a ? b : (c <-> s);
endmodule
"""
    rhs = [emit_expression(ca.rhs) for ca in parse_text(src).modules[0].continuous_assigns]
    assert rhs == [
        "b -> (c -> s)",
        "(a -> c) -> s",
        "(s ? a : b) -> c",
        "a -> (b ? c : s)",
        "(a -> b) ? c : s",
        "a ? b : (c <-> s)",
    ]


_X_PARAMETERS = """\
module top;
  parameter A = 16'b000001xx0xxx0xxx;
  parameter B = 1'bx;
  parameter [3:0] C = 4'bx;
  parameter [7:0] F = 8'hx5;
  parameter [69:0] G = {2'b1x, 68'h0_0123_4567_89ab_cdef};
  localparam E = 1'b0 == 1'bx;
  wire [15:0] w = A & 16'hfff0;
  initial #1 $display("%b %b %b %b %h %b %b", A, B, C, F, G, E, w);
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_parameters_with_x_bits(engine):
    # (ivtest pr2801134: an x literal's digits were taken for a string, so
    # `parameter B = 1'bx` read 8'h78; the integer evaluator has no value for
    # them, so `x_parameter_values` gives each engine a 4-state one.)
    # Icarus's output.
    assert _run(_X_PARAMETERS, engine) == ["000001xx0xxx0xxx x xxxx xxxx0101 X00123456789abcdef x 000001xx0xxx0000"]


_X_PARAMETER_USES = """\
module top;
  parameter a = 1 || 1'bx;
  parameter b = 1'b0 && 1'bx;
  localparam c = a + 1;
  localparam [7:0] d = 8'b0000_01xx;
  localparam [7:0] e = d | 8'h30;
  localparam [3:0] f = d[7:4];
  reg [c:0] r;
  initial begin r = '1; $display("%b %b %0d %b %b %b %b", a, b, c, d, e, f, r); end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_parameters_using_x_bits(engine):
    # (A defined result is an ordinary integer parameter, `c` and `r`'s width
    # included; a parameter using an x-valued one is x-valued too.) Icarus's.
    assert _run(_X_PARAMETER_USES, engine) == ["1 0 2 000001xx 001101xx 0000 111"]


_REAL_NETS = """\
module dbl(input wire real i, output wire real o);
  assign o = i * 2.0;
endmodule
module top;
  real r;
  reg [69:0] w;
  wire real a = r + 0.25;
  wire real b, c, m;
  wire [69:0] wi = b;
  wire real big = w[63:0];
  wire real arr [1:0];
  wire int n = -7;
  assign arr[0] = a * 3.0;
  assign arr[1] = -a;
  assign #2 m = a * b;
  dbl u (.i(a), .o(b));
  assign c = b > 2.0 ? b : 1.5;
  always @(c) $display("%0d %f", $stime, c);
  initial begin
    r = 1.0; w = 70'h3f_ffff_ffff_ffff_ffff;
    #1 $display("%f %f %f %0d %f %f %f %f %0d", a, b, c, wi, big, arr[0], arr[1], m, n);
    #2 $display("%f", m);
    r = -3.5;
    #1 $display("%f %f %f %0d %f %f %f %f %0d", a, b, c, wi, big, arr[0], arr[1], m, n);
    #2 $display("%f", m);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_real_and_integer_atom_nets(engine):
    # (`wire real r;`, `input wire real i`, `wire int n;` did not parse: ivtest
    # has ~30 files with them. A delayed assignment to a real net made 1-bit
    # copies; compiled had no form for a real converted into a 70-bit net and
    # never built a `$stime` in a `$display` of an always block.) Icarus's.
    expected = [
        "0 2.500000",
        "1.250000 2.500000 2.500000 3 18446744073709551616.000000 3.750000 -1.250000 0.000000 -7",
        "3.125000",
        "3 1.500000",
        "-3.250000 -6.500000 1.500000 1180591620717411303417 18446744073709551616.000000 -9.750000 3.250000"
        " 3.125000 -7",
        "21.125000",
    ]
    assert _run(_REAL_NETS, engine) == expected
    text = emit_design(parse_text(_REAL_NETS))
    assert "input wire real i, output wire real o" in text
    assert "wire real arr [1:0];" in text
    assert "wire int n;" in text
    assert _run(text, engine) == expected


_CLOG2 = """\
module top;
  reg [31:0] a;
  integer i;
  reg [128:0] w;
  reg [69:0] v;
  wire [7:0] ca = $clog2(w);
  wire [7:0] cb = $clog2(a);
  wire [7:0] cc = $clog2(i);
  initial begin
    a = 32'h8237ca94; i = -1; w = {129{1'b1}}; v = 70'h20_0000_0000_0000_0000;
    #1 $display("%0d %0d %0d %0d %0d %0d %0d %0d", $clog2(a), $clog2(i), $clog2(w), $clog2(v), $clog2(v + 1), ca, cb, cc);
    w = 129'h1_0000_0000_0000_0000_0000_0000_0000_0000; a = 1; i = 0; v = 'x;
    #1 $display("%0d %0d %0d %0d %0d %0d %0d", $clog2(a), $clog2(i), $clog2(w), $clog2(v), ca, cb, cc);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_clog2_of_unsigned_and_wide_arguments(engine):
    # (Of the unsigned argument at its width: vm-fast read 32'h8237ca94 as a
    # negative C int (0), compiled cut every argument to 32 bits and reference
    # read a signed one as negative (0); ivtest clog2, delayed_sfunc.) Icarus's.
    assert _run(_CLOG2, engine) == ["32 32 129 69 70 129 32 32", "0 0 128 x 128 0 0"]


_TIME_ASSIGNS = """\
`timescale 1ns/1ns
module top;
  wire real rtm;
  wire [31:0] t1, t2;
  wire [69:0] t3;
  assign #1 rtm = $realtime;
  assign #1 t1 = $time;
  assign t2 = $stime;
  assign t3 = {6'h3f, $time};
  initial begin
    #3 $display("%0d %0d %0d %0d %h", $time, rtm, t1, t2, t3);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_assigns_of_only_time_functions_run_once(engine):
    # (No operand of them ever changes, so they are evaluated at time 0 only,
    # as Icarus does; compiled reran them on every step, and with a delay
    # that scheduled the next step forever: ivtest delayed_sfunc.)
    assert _run(_TIME_ASSIGNS, engine) == ["3 0 0 0 3f0000000000000000"]


_UPWARD_WRITE = """\
module top;
  reg [69:0] a;
  initial begin
    a = 0;
    #1 a = 70'h3f_0000_0000_0000_0001;
    #1 $display("%h", a);
  end
  always @(a) if (a[69]) begin
    tb.pass = 1'b0;
    tb.count <= 2;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_write_to_unresolvable_upward_reference(engine):
    # (A module of a test that writes `top.pass`, simulated as the top itself:
    # compiled refused to build it, the other engines ignore the write; ivtest
    # pr2976242, pr2728032, pr2688910.)
    assert _run(_UPWARD_WRITE, engine) == ["3f0000000000000001"]


_FINAL = """\
module leaf(input [69:0] d);
  final $display("leaf %m %h", d);
endmodule
module mid(input [69:0] d);
  final $display("mid A %m");
  leaf l1(d);
  final $display("mid B %m");
  leaf l2(~d);
endmodule
module top;
  reg [69:0] x = 1;
  integer n = 0;
  function void report();
    $display("in %m n=%0d", n);
  endfunction
  initial #5 x = 70'h3f_0000_0000_0000_0002;
  always @(x) begin #5 x = x + 1; n = n + 1; end
  final begin
    report();
    $display("x = %h at %0t", x, $time);
  end
  mid m1(x);
  final $display("top B");
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_final_blocks_run_at_the_end_children_first(engine):
    # (`final` did not parse; `final a = 1;` read as a declaration of `a` of a
    # type `final`. IEEE 1800 9.2.3; ivtest final, final2, br_gh443. Icarus's
    # output and order: an instance's final blocks before its parent's.)
    assert _run(_FINAL, engine) == [
        "leaf top.m1.l1 3f0000000000000003",
        "leaf top.m1.l2 00fffffffffffffffc",
        "mid A top.m1",
        "mid B top.m1",
        "in top.report n=1",
        "x = 3f0000000000000003 at 10",
        "top B",
    ]


def test_final_blocks_emit_as_written():
    text = emit_design(parse_text(_FINAL))
    assert '    final $display("top B");' in text
    assert "    final begin" in text
    assert parse_text(text).get_module("top").initial_blocks[-1].__class__.__name__ == "FinalBlock"


_FINAL_FINISH = """\
module top;
  reg [69:0] x = 70'h3f_0000_0000_0000_0005;
  final begin
    $display("first %h", x);
    $finish(0);
    $display("FAILED: ran past $finish");
  end
  final $display("FAILED: a final block after $finish");
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_finish_in_a_final_block_ends_them_all(engine):
    assert _run(_FINAL_FINISH, engine) == ["first 3f0000000000000005"]
    assert _run(_FINAL_FINISH, engine, stepped=True) == ["first 3f0000000000000005"]


_FINAL_CLOCK = """\
module top;
  reg clk = 0;
  always #5 clk = ~clk;
  final $display("final at %0t", $time);
  initial #12 $finish;
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_final_blocks_wait_for_the_end_of_the_simulation(engine):
    # (Not when run() only reaches its max_time: the clock still has events.)
    design = parse_text(_FINAL_CLOCK.replace("  initial #12 $finish;\n", ""))
    sim = Simulator(design.get_module("top"), engine=engine, design=design)
    sim.run(max_time=30)
    assert list(sim.display_output) == []
    assert _run(_FINAL_CLOCK, engine) == ["final at 12"]


# Lifetimes (IEEE 1800 6.21): a static local keeps its value between calls
# and its initializer runs once, at time 0; a constant call starts afresh
# (ivtest func_init_var1-3, task_init_var1-3, sv_var_init2).
_STATIC_LOCALS = """\
module top;
  function integer count(input integer step);
    static int n = 10;
    n = n + step;
    return n;
  endfunction
  function automatic integer fresh(input integer step);
    int n = 10;
    n = n + step;
    return n;
  endfunction
  function static [69:0] wide(input [69:0] v);
    reg [69:0] acc = 70'h3f_0000_0000_0000_0001;
    acc = acc + v;
    return acc;
  endfunction
  task static tick(output integer r);
    int t = 5;
    t = t + 1;
    r = t;
  endtask
  always @(blk.i) blk.j = blk.i;
  localparam P1 = count(1), P2 = count(2);
  integer a, b, c;
  initial begin : blk
    static integer i = 1;
    static integer j = 0;
    #0 $display("%0d %0d", i, j);
    a = count(1); b = count(2);
    $display("%0d %0d %0d %0d", P1, P2, a, b);
    a = fresh(1); b = fresh(2);
    $display("%0d %0d", a, b);
    $display("%h %h", wide(1), wide(70'h20_0000_0000_0000_0000));
    tick(a); tick(b);
    $display("%0d %0d", a, b);
    $display("%d", P1);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_static_locals_keep_their_values_between_calls(engine):
    # (Every engine ran each initializer on every call; the localparams are
    # signed, as count() is an integer function: %d pads them to 11.)
    assert _run(_STATIC_LOCALS, engine) == [
        "1 0",
        "11 12 11 13",
        "11 12",
        "3f0000000000000002 1f0000000000000002",
        "6 7",
        "         11",
    ]


_AUTOMATIC_MODULE = """\
module automatic top;
  function integer f(input integer v);
    int acc = 1;
    acc = acc + v;
    return acc;
  endfunction
  function static integer g(input integer v);
    int acc = 1;
    acc = acc + v;
    return acc;
  endfunction
  initial $display("%0d %0d %0d %0d", f(2), f(3), g(2), g(3));
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_module_automatic_makes_its_functions_automatic(engine):
    assert _run(_AUTOMATIC_MODULE, engine) == ["3 4 3 6"]


def test_lifetimes_emit_as_written():
    src = """\
module automatic m;
  function static integer f(input integer v);
    static int n = 1;
    automatic int k = 2;
    n = n + v + k;
    return n;
  endfunction
  task static t;
    int c = 0;
    c = c + 1;
  endtask
  initial begin
    static reg r = 1;
  end
endmodule
"""
    out = emit_design(parse_text(src))
    for text in (
        "module automatic m",
        "function static integer f",
        "static int n = 1;",
        "task static t",
        "static reg r = 1;",
    ):
        assert text in out
    assert "automatic int k;" in out and "k = 2;" in out  # (automatic: per call, a statement)
    assert emit_design(parse_text(out)) == out


# A constant function doing real arithmetic (`x += 2.0`, `x * -1.5`): its
# localparam was left unresolved, and the engines read it differently (ivtest
# cfunc_assign_op_mixed). Icarus-checked; `/=` is left out (Icarus casts the
# right side of a compound assignment to the left's type: `5 /= 2.0` is 2).
_CONST_REAL_FUNCTIONS = """\
module top;
  function integer add2(input integer x); begin x += 2.0; add2 = x; end endfunction
  function integer neg(input integer x); begin x = x * -1.5; neg = x; end endfunction
  function [79:0] wide(input integer x); begin wide = x * 2.5; wide = wide << 60; end endfunction
  localparam a = add2(5), d = neg(5), e = wide(5);
  initial begin
    $display("%0d %0d %h", a, d, e);
    $display("%0d %0d %h", add2(5), neg(5), wide(5));
    $display("%b %b", a != 7, d != -8);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_constant_functions_fold_real_arithmetic(engine):
    assert _run(_CONST_REAL_FUNCTIONS, engine) == ["7 -8 0000d000000000000000"] * 2 + ["0 0"]


@pytest.mark.parametrize("engine", ENGINES)
def test_sformatf_real_arguments(engine):
    # (`$sformatf`, and `$sformat`/`$swrite` made from it, read a real
    # argument as an integer: `%e` of 123.45 gave 1.230000e+02. ivtest
    # sformatf; Icarus 14.)
    src = """\
module t; string f; real r = -2.5e-3; reg [69:0] w = {6'h3f, 64'h8000_0000_0000_0001};
initial begin
  $sformat(f, "%f %e %h", r, r * 2, w); $display("1 %s", f);
  $swrite(f, "%g|", r, 7.25); $display("2 %s", f);
  f = $sformatf("%e %f %g", 123.45, 100e12, 100e12); $display("3 %s", f);
  f = $sformatf("%0d %f", $rtoi(r * -4000), $itor(w[3:0])); $display("4 %s", f);
  f = $sformatf("%s=%0.2f", "x", r + 1); $display("5 %s", f);
end endmodule
"""
    design = parse_text(src)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=10)
    assert sim.display_output == [
        "1 -0.002500 -5.000000e-03 3f8000000000000001",
        "2 -0.0025|7.25000",
        "3 1.234500e+02 100000000000000.000000 1e+14",
        "4 10 1.000000",
        "5 x=1.00",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_empty_write_prints_nothing(engine):
    # (vm/vm-fast recorded `$write("")` as an empty line: ivtest pr1701855b.)
    src = 'module t; initial begin $write(""); $write("a"); $write(""); $display("b"); $write(""); #1 $write("c"); end endmodule'
    design = parse_text(src)
    sim = Simulator(design.get_module("t"), engine=engine, design=design)
    sim.run(max_time=10)
    assert list(sim.display_output) == ["ab", "c"]
