"""z kept apart from x on every engine (2026-12-18); expected output is
Icarus's (``$countbits``, which Icarus lacks: IEEE 1800 20.9).

Before, ``Value`` stored z as x: ``===``/``case`` matched ``4'b1x0z``
against ``4'b1x0x``, ``casez`` treated x bits as don't-care, and every z
printed as x. Operators still turn z into x; data movement (copies,
selects, concatenations, shifts, extension, a ``?:`` with a known
condition) keeps it, also above 64 bits and through continuous assigns and
memories. Where Icarus departs from IEEE 1800-2017 (a ``?:`` with an x
condition keeps a bit z in both branches), the expected value is the
standard's.
"""

from __future__ import annotations

import pytest

from veriforge.sim.testbench import Simulator
from veriforge.transforms.tree_to_model import tree_to_design
from veriforge.verilog_parser import verilog_parser

from .engines import ENGINES

_DATA_MOVEMENT = """module t;
  reg [3:0] a, b; reg c; reg [71:0] wa;
  reg [3:0] r_copy, r_cat, r_shl, r_shr, r_add, r_and, r_or, r_xor, r_not, r_tern, r_neg, r_sub, r_mul;
  reg [7:0] r_ext, r_sext, r_rep, r_ops; reg [3:0] r_bit, r_rng; reg r_eq, r_ceq, r_cz, r_cx, r_case;
  reg [71:0] w_copy, w_cat, w_and; reg [79:0] w_ext;
  reg [3:0] mem [0:3]; reg [3:0] r_mem;
  wire [3:0] n_copy = a, n_tern = c ? a : 4'bz, n_cat = {a[1:0], b[3:2]};
  wire [71:0] n_wide = wa;
  wire [7:0] n_ops = {a & b, 4'bz};
  always @* begin
    r_copy = a; r_cat = {a[1:0], a[3:2]}; r_shl = a << 1; r_shr = a >> 1;
    r_add = a + b; r_and = a & b; r_or = a | b; r_xor = a ^ b; r_not = ~a; r_neg = -a; r_sub = a - b; r_mul = a * b;
    r_tern = c ? a : b; r_ext = a; r_sext = $signed(a); r_rep = {2{a}};
    r_ops = {a + b, a};
    r_eq = a == b; r_ceq = a === 4'bz01x;
    casez (a) 4'b?01?: r_cz = 1; default: r_cz = 0; endcase
    casex (a) 4'b1111: r_cx = 1; default: r_cx = 0; endcase
    case (a) 4'bz01x: r_case = 1; default: r_case = 0; endcase
    r_bit = 4'b0000; r_bit[2] = a[3]; r_rng = 4'b1111; r_rng[1:0] = a[3:2];
    w_copy = wa; w_cat = {wa[3:0], wa[71:4]}; w_and = wa & {72{1'b1}}; w_ext = wa;
    mem[1] = a; r_mem = mem[1];
  end
  initial begin
    a = 4'bz01x; b = 4'bzz10; c = 1'bx; wa = {4'bz, 64'h0123456789abcdef, 4'bxz10};
    #1;
    $display("%b %b %b %b %b %b %b %b %b", r_copy, r_cat, r_shl, r_shr, r_add, r_and, r_or, r_xor, r_not);
    $display("%b %b %b %b %b %b %b %b", r_neg, r_sub, r_mul, r_tern, r_ext, r_sext, r_rep, r_ops);
    $display("%b %b %b %b %b %b %b", r_eq, r_ceq, r_cz, r_cx, r_case, r_bit, r_rng);
    $display("%h %h %h %h", w_copy, w_cat, w_and, w_ext);
    $display("%b", r_mem);
    $display("%b %b %b %h %b", n_copy, n_tern, n_cat, n_wide, n_ops);
    c = 1; #1 $display("%b %b", r_tern, n_tern); c = 0; #1 $display("%b %b", r_tern, n_tern);
  end
endmodule
"""

_READERS = """module t;
  reg [3:0] a, b, r1, r2; reg [71:0] w, wx; wire [3:0] n_and = a & b; wire [7:0] n_cat = {a & b, 4'bz};
  reg [7:0] r_cat; integer i;
  always @* begin r_cat = {a | b, a}; r1 = a ^ 4'bzzzz; r2 = a; end
  initial begin
    a = 4'bz01x; b = 4'bzz1x; w = {8'bz, 64'h0}; wx = {8'bx, 64'h0};
    #1;
    $display("%b %b %b %b %b", n_and, n_cat, r_cat, r1, r2);
    $display("%b %b %b %b", a === 4'bz01x, a === 4'bx01x, a !== 4'bz01z, (a & b) === 4'bx01x);
    $display("%b %b %b", w === {8'bz, 64'h0}, w === wx, (w | 72'h0) === wx);
    case (a) 4'bx01x: $display("case x"); 4'bz01x: $display("case z"); default: $display("case none"); endcase
    casez (a) 4'b101?: $display("casez A"); 4'b?01?: $display("casez B"); default: $display("casez none"); endcase
    casex (4'b1010) 4'bz01x: $display("casex hit"); default: $display("casex none"); endcase
    case (w) {8'bx, 64'h0}: $display("wcase x"); {8'bz, 64'h0}: $display("wcase z"); default: $display("wcase none"); endcase
    $display("%d %d %h %o", 4'bzzzz, 4'bz0x1, {4'bz, 4'bx}, 6'bzzzxx1);
  end
endmodule
"""

_SEMANTICS = """module t;
  reg [3:0] a, r; reg c; bit [3:0] b2; real rl; integer k; reg [7:0] mem [0:3]; wire [3:0] nz; reg e;
  event ev;
  initial begin
    a = 4'b1x0z;
    casez (a) 4'b1x0?: $display("casez1 hit"); default: $display("casez1 miss"); endcase
    casez (a) 4'b1?0x: $display("casez2 hit"); default: $display("casez2 miss"); endcase
    casez (a) 4'b100z: $display("casez3 hit"); default: $display("casez3 miss"); endcase
    casex (a) 4'b100z: $display("casex hit"); default: $display("casex miss"); endcase
    case (a) 4'b1x0x: $display("case x miss"); 4'b1x0z: $display("case z hit"); default: $display("case def"); endcase
    b2 = a; $display("2state %b", b2);
    b2 = 4'bz; $display("2state %b", b2);
    rl = a; $display("real %f", rl);
    k = 4'bz; $display("int %b", k[3:0]);
    mem[0] = 8'bzzzz1111; $display("mem %b %b", mem[0], mem[0][7:4]);
    $display("isunk %b countz %0d count1 %0d", $isunknown(a), $countbits(a, 1'bz), $countbits(a, 1'bx));
    $display("cmp %b %b %b %b", a === 4'b1x0z, a !== 4'b1x0x, a == 4'b1x0z, &a);
    if (4'bz) $display("if z true"); else $display("if z false");
    r = 4'bzzzz; r = r + 1; $display("add %b", r);
    r = 4'bzzzz; r = -r; $display("neg %b", r);
    r = {4{1'bz}}; $display("repl %b", r);
    e = 1'bz; #1 e = 1; #1 $display("e %b", e);
    $display("%h %d %o", 72'hz_0000_0000_0000_000z, 72'hz_0000_0000_0000_000z, 9'bzzz_xxx_000);
  end
  always @(posedge e) $display("posedge e at %0t", $time);
endmodule
"""

_COUNTBITS_UDP = """primitive pb(output y, input a); table b : 1; x : 0; endtable endprimitive
module t;
  reg [3:0] a; reg u; wire y; reg [71:0] w;
  pb p(y, u);
  initial begin
    a = 4'bzz0x; u = 1'bz; w = {8'bz1, 64'hz};
    #1 $display("%0d %0d %0d %b", $countbits(a, 1'bz), $countbits(a, 'x), $countbits(a, 1'bz, 1'b0), y);
    $display("%h %b %b", w, w[71:64], w[3:0] === 4'bzzzz);
  end
endmodule
"""

_SHIFTS = """module t;
  reg [7:0] a; reg signed [7:0] sa; reg [2:0] n; reg signed [71:0] wsa; reg [71:0] wa; reg [6:0] m;
  wire [7:0] s1 = a <<< n, s2 = a >>> n, s3 = sa >>> n, s4 = sa <<< n, s5 = a << n, s6 = a >> n;
  wire [71:0] w1 = wsa >>> m, w2 = wa <<< m, w3 = wa >> m;
  initial begin
    a = 8'b1z1z0101; sa = 8'sbz01z0101; wsa = {4'bz01z, 68'h5}; wa = {4'bz01z, 68'h5}; n = 3'bx; m = 7'bx;
    #1 $display("%b %b %b %b %b %b %h %h %h", s1, s2, s3, s4, s5, s6, w1, w2, w3);
    n = 2; m = 6; #1 $display("%b %b %b %b %b %b %h %h %h", s1, s2, s3, s4, s5, s6, w1, w2, w3);
    m = 80; #1 $display("%h %h %h", w1, w2, w3);
  end
endmodule
"""

# (In `always @*`: the compiled engine runs it natively; an `initial` with
# delays runs on its reference fallback.)
_NATIVE_MATCHING = """module t;
  reg [3:0] a, x; reg [71:0] w, wx; reg [7:0] r; reg [3:0] e;
  always @* begin
    e[0] = x === 4'bxz1x; e[1] = a === 4'bz01x; e[2] = (x & 4'b1111) === 4'bxxxx; e[3] = w === wx;
    r = 0;
    case (x) 4'bz01x: r[0] = 1; 4'bx01x: r[1] = 1; endcase
    casez (x) 4'b?01?: r[2] = 1; default: r[3] = 1; endcase
    casez (a) 4'bx01?: r[4] = 1; 4'b?01x: r[5] = 1; endcase
    casex (x) 4'b1011: r[6] = 1; endcase
    case (wx) {8'bz, 64'h0}: r[7] = 1; endcase
  end
  initial begin
    a = 4'bz01x; x = 4'bx01x; w = {8'bz, 64'h0}; wx = {8'bx, 64'h0};
    #1 $display("%b %b", e, r);
    w = wx; wx = {8'bz, 64'h0}; #1 $display("%b %b", e, r);
  end
endmodule
"""


# Undriven net bits (narrow, wide, a net array, packed, typed, a variable
# only continuous assignments write), gates, `$sscanf` digits, a delayed
# bit assign, a partial force, a z-valued localparam.
_NETS = """module t;
  typedef struct packed { logic [3:0] hi, lo; } s_t;
  reg [3:0] a = 4'b0101;
  reg d = 1'bz;
  wire [7:0] part;
  wire [69:0] wpart;
  wire u;
  wire [3:0] na [0:1];
  wire [1:0][3:0] pk;
  wire s_t ts;
  s_t [1:0] pv;
  wire b1, b2, n1;
  wire [3:0] f = a;
  wire [1:0] dl;
  localparam [3:0] lp = 4'b1z0x;
  reg [3:0] r4; reg [7:0] r8; reg [71:0] r72;
  integer k;
  assign part[5:2] = a;
  assign wpart[67:4] = {60'h0, a};
  assign na[0] = a;
  assign pk[0] = a;
  assign ts.lo = a;
  assign pv[0] = {a, a};
  buf (b1, d);
  bufif1 (b2, d, 1'b1);
  not (n1, d);
  assign #1 dl[0] = d;
  assign dl[1] = d;
  initial begin
    k = $sscanf("1z0x ?z 1z", "%b %h %h", r4, r8, r72);
    #2 force f[2:1] = 2'b10;
    #1 $display("%b %h %b %b%b %b %b %b", part, wpart, u, na[0], na[1], pk, ts, pv);
    $display("%b%b%b %b %b %b %b %b %h", b1, b2, n1, f, dl, lp, r4, r8, r72);
    release f[2:1];
    #1 $display("%b", f);
  end
endmodule
"""

# A function's z argument (compiled bound it as x), a wide `?:` of z.
_FUNCTION_ARG = """module t;
  reg d = 1'b0;
  reg e = 1'b0, v = 1'b1;
  wire o;
  wire [69:0] m = {e ? v : 1'bz, 68'h0, e ? v : 1'bz};
  function inv(input i);
    begin
      inv = ~i;
      $display("in %b out %b", i, inv);
    end
  endfunction
  assign o = inv(d);
  initial begin
    #1 d = 1'bz;
    #1 $display("%b %h", o, m);
  end
endmodule
"""

_LOGIC = """module t;
  logic [3:0] p, n;
  logic signed [69:0] a;
  wire [3:0] w;
  logic [3:0] u;
  c k (.q(w));
  assign a[3:0] = 4'h5;
  always @(n) p = n;
  initial begin
    #1 $display("%b %b %b %h %b", p, n, u, a, w);
  end
endmodule
module c (output reg [3:0] q);
  always @(q) q = 4'b0101;
endmodule
"""

_LITERAL_SHIFT_AMOUNT = """module t;
  reg [3:0] q = 1;
  reg signed [3:0] sq = -2;
  wire [3:0] r = 4'd1 << 4'b000x, u = q >> 4'b00x0, v = sq >>> 4'b0z00, k = q << 4'd1;
  wire [70:0] w = 71'd1 << 7'b000000x;
  initial #1 $display("%b %b %b %b %h", r, u, v, k, w);
endmodule
"""

# (In `always @*`: the compiled engine runs it natively.)
_Z_TRUTH = """module t;
  wire z1;
  wire [3:0] z4;
  reg go = 0;
  reg p, q, s, u; reg [1:0] pq; integer i;
  always @* begin
    p = go && z1 && 1'b1; q = z1 || !go; pq = {z1 && 1'b1, z1 || 1'b0};
    s = 0; if (z1) s = 1;
    u = !go; if (z4) u = 1;
    i = 0; while (z1 && i < 3) i = i + 1;
  end
  initial begin
    #1 go = 1;
    #1 $display("%b %b %b %b %b %0d", p, q, pq, s, u, i);
  end
endmodule
"""


def _run(source: str, engine: str) -> list[str]:
    design = tree_to_design(verilog_parser(start="source_text").build_tree(source))
    top = next(m for m in design.modules if m.name == "t")
    sim = Simulator(top, engine=engine, design=design)
    sim.run(max_time=100)
    return sim.display_output


@pytest.mark.parametrize("engine", ENGINES)
def test_data_movement_keeps_z_and_operators_make_x(engine: str) -> None:
    # (`r_tern` `xx1x` and `n_tern` `xxxx`: a bit z in both branches of a
    # `?:` with an x condition is x, IEEE 1800-2017 Table 11-20; Icarus
    # keeps it, `zx1x` and `zxxx`.)
    assert _run(_DATA_MOVEMENT, engine) == [
        "z01x 1xz0 01x0 0z01 xxxx x010 xx1x xx0x x10x",
        "xxxx xxxx xxxx xx1x 0000z01x zzzzz01x z01xz01x xxxxz01x",
        "x 1 1 0 1 0z00 11z0",
        "z0123456789abcdefX Xz0123456789abcdef x0123456789abcdefX 00z0123456789abcdefX",
        "z01x",
        "z01x xxxx 1xzz z0123456789abcdefX x010zzzz",
        "z01x z01x",
        "zz10 zzzz",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_case_equality_case_and_display_see_z(engine: str) -> None:
    assert _run(_READERS, engine) == [
        "x01x x01xzzzz xx1xz01x xxxx z01x",
        "1 0 1 1",
        "1 0 1",
        "case z",
        "casez A",
        "casex hit",
        "wcase z",
        " z  X zx zX",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_z_semantics(engine: str) -> None:
    assert _run(_SEMANTICS, engine) == [
        "casez1 hit",
        "casez2 hit",
        "casez3 miss",
        "casex hit",
        "case z hit",
        "2state 1000",
        "2state 0000",
        "real 8.000000",
        "int zzzz",
        "mem zzzz1111 zzzz",
        "isunk 1 countz 1 count1 1",
        "cmp 1 1 x 0",
        "if z false",
        "add xxxx",
        "neg xxxx",
        "repl zzzz",
        "posedge e at 1",
        "e 1",
        "zz000000000000000z                      Z zx0",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_countbits_z_control_and_udp_z_input(engine: str) -> None:
    assert _run(_COUNTBITS_UDP, engine) == ["2 1 3 0", "zZzzzzzzzzzzzzzzzz zzzzzzz1 1"]


@pytest.mark.parametrize("engine", ENGINES)
def test_shifts_keep_z_and_an_x_amount_gives_x(engine: str) -> None:
    # (A z sign bit fills an arithmetic shift with z; an x amount used to
    # leave the shifted bits under compiled's mask, which read as z.)
    assert _run(_SHIFTS, engine) == [
        "xxxxxxxx xxxxxxxx xxxxxxxx xxxxxxxx xxxxxxxx xxxxxxxx xxxxxxxxxxxxxxxxxx xxxxxxxxxxxxxxxxxx xxxxxxxxxxxxxxxxxx",
        "1z010100 001z1z01 zzz01z01 1z010100 1z010100 001z1z01 zZZ000000000000000 000000000000000140 0ZZ000000000000000",
        "zzzzzzzzzzzzzzzzzz 000000000000000000 000000000000000000",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_case_equality_and_case_kinds_tell_x_from_z(engine: str) -> None:
    # (compiled's casez treated x bits as don't-care, and its `===` compared
    # only the bits outside the mask)
    assert _run(_NATIVE_MATCHING, engine) == ["0010 01010110", "0010 11010110"]


@pytest.mark.parametrize("engine", ENGINES)
def test_undriven_net_bits_gates_and_readers_see_z(engine: str) -> None:
    # (z printed as x, from an undriven bit, a `buf` passed a z on, and a
    # scanf `z` digit read as x)
    assert _run(_NETS, engine) == [
        "zz0101zz z0000000000000005z z 0101zzzz zzzz0101 zzzz0101 zzzzzzzz01010101",
        "xxx 0101 zz 1z0x 1z0x xxxxzzzz 00000000000000001z",
        "0101",
    ]


@pytest.mark.parametrize("engine", ENGINES)
def test_function_argument_and_wide_ternary_keep_z(engine: str) -> None:
    assert _run(_FUNCTION_ARG, engine) == ["in 0 out 1", "in z out x", "x Z0000000000000000Z"]


@pytest.mark.parametrize("engine", ENGINES)
def test_logic_starts_z_only_when_assign_alone_writes_it(engine: str) -> None:
    # (`logic` is a net in the model: a procedurally written or unwritten one
    # started z, as did a wire an `output reg` drives)
    assert _run(_LOGIC, engine) == ["xxxx xxxx xxxx zzzzzzzzzzzzzzzzz5 xxxx"]


@pytest.mark.parametrize("engine", ENGINES)
def test_shift_by_an_x_literal_amount_is_x(engine: str) -> None:
    # (compiled shifted by the literal's val bits, which a z-keeping net
    # store read as z)
    assert _run(_LITERAL_SHIFT_AMOUNT, engine) == ["xxxx xxxx xxxx 0010 xxxxxxxxxxxxxxxxxx"]


@pytest.mark.parametrize("engine", ENGINES)
def test_a_z_operand_is_not_true(engine: str) -> None:
    # (A z bit's val is 1: compiled's `if`/`&&`/`||` and vm-fast's `&&`/`||`
    # read an undriven net as true.)
    assert _run(_Z_TRUTH, engine) == ["x x xx 0 0 0"]


# A `?:` with an x condition and z in both branches (narrow, wide, in a
# continuous assign and as a task argument) is x (IEEE 1800-2017 Table
# 11-20; Icarus gives z: ivtest pr2172606b). A z passed to an automatic
# task from an always block, and returned through its outputs, stays z
# (compiled read it as x: task ports weren't in its z-capable set). Icarus
# gives the same output but for the second line (z kept: `z z Zzz...zX`).
_TERNARY_AND_TASK = """module t;
  reg s; reg a, b; reg [69:0] wa, wb, o; reg ob;
  wire n = s ? a : b; wire [69:0] wn = s ? wa : wb;
  task automatic t(input i, input [69:0] v, output ro, output [69:0] rv); begin ro = i; rv = v; end endtask
  always @(a) begin t(a, wa, ob, o); $display("t %b %h %b %b", ob, o, ob === 1'bz, o === {70{1'bz}}); end
  initial begin
    s = 1'bx; b = 1'bz; wb = {{69{1'bz}}, 1'b1};
    #1 wa = {70{1'bz}}; a = 1'bz;
    #1 $display("%b %b %h %h", s ? a : b, n, s ? wa : wb, wn);
    s = 1'b0; #1 $display("%b %b %h", s ? a : b, n, wn);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_unknown_condition_merges_z_to_x_and_tasks_keep_z(engine: str) -> None:
    assert _run(_TERNARY_AND_TASK, engine) == [
        "t z zzzzzzzzzzzzzzzzzz 1 1",
        "x x xxxxxxxxxxxxxxxxxx xxxxxxxxxxxxxxxxxx",
        "z z zzzzzzzzzzzzzzzzzZ",
    ]
