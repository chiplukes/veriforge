"""vm's loop and recursion limits, and the ``always @*`` loop-index
family found with them (ivtest array4, array_size, pow_reg_signed/unsigned,
recursive_func, br1000).

- vm counted every backward jump of a process run against the 100,000
  iteration limit, so two 60,000-iteration loops in one ``initial`` block
  raised; it now counts per loop, as reference and compiled do (an outer
  loop going round restarts the loops inside it).
- vm inlines user functions, so a recursive one never finished compiling
  (RecursionError): its process -- a continuous assign too -- now runs on
  the reference executor. A reference-run ``always @*`` started after the
  initial blocks and missed their time-0 writes.
- A ``for`` loop's index read only inside the loop is left out of an
  ``always @*``'s sensitivity, as Icarus does: two blocks sharing ``i``
  woke each other (vm/vm-fast/compiled ran to the delta limit; reference
  ran a block twice). A read before or after the loop still counts.

The expected output is Icarus 12's.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.semantics import for_loop_only_indices
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str, max_time: int = 10_000) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("main"), engine=engine, design=design)
    sim.run(max_time=max_time)
    return "\n".join(sim.display_output).splitlines()


_LOOPS = """\
module main;
  integer i, j, n, m;
  reg [69:0] acc;
  initial begin
    n = 0; acc = 0;
    for (i = 0; i < 60000; i = i + 1) n = n + 1;
    for (i = 0; i < 60000; i = i + 1) acc = acc + {i[7:0], 62'd1};
    m = 0;
    for (i = 0; i < 400; i = i + 1)
      for (j = 0; j < 300; j = j + 1) m = m + 1;
    i = 0;
    while (i < 70000) i = i + 1;
    $display("%0d %0d %0d %h", n, m, i, acc);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_loop_limit_counts_each_loop(engine: str) -> None:
    """Two 60,000-iteration loops, a 400 x 300 nest and a 70,000-iteration
    while loop in one block: each loop is under the limit."""
    assert _run(_LOOPS, engine) == ["60000 120000 70000 34000000000000ea60"]


_RECURSION = """\
module main;
  function automatic [69:0] tri_(input [7:0] n);
    tri_ = n == 0 ? 70'd0 : tri_(n - 1) + {n, 62'd3};
  endfunction
  function automatic is_even(input [7:0] n);
    is_even = n == 0 ? 1'b1 : is_odd(n - 1);
  endfunction
  function automatic is_odd(input [7:0] n);
    is_odd = n == 0 ? 1'b0 : is_even(n - 1);
  endfunction
  reg [7:0] k;
  reg [69:0] r;
  wire [69:0] w = tri_(k);
  wire e;
  assign e = is_even(k + 1);
  wire [69:0] c = tri_(8'd4);
  always @* r = tri_(k) ^ 70'h3;
  initial begin
    k = 0;
    #1 $display("%h %h %b %h", w, r, e, c);
    k = 5;
    #1 $display("%h %h %b %h", w, r, e, c);
    k = 12;
    #1 $display("%h %h %b %h %b", w, r, e, tri_(3), is_odd(7));
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_recursive_functions(engine: str) -> None:
    """Recursion (mutual too) from continuous assigns, an ``always @*`` and
    an initial block, with 70-bit values."""
    assert _run(_RECURSION, engine) == [
        "000000000000000000 000000000000000003 0 02800000000000000c",
        "03c00000000000000f 03c00000000000000c 1 02800000000000000c",
        "138000000000000024 138000000000000027 0 018000000000000009 1",
    ]


_SHARED_INDEX = """\
module main;
  reg [69:0] a, b, c, d;
  integer i;
  reg [7:0] n1 = 0, n2 = 0;
  reg [69:0] e;
  always @* begin
    for (i = 0; i < 70; i = i + 1) b[i] = a[i];
    n1 = n1 + 1;
  end
  always @* begin
    for (i = 0; i < 70; i = i + 1) d[69 - i] = c[i];
    n2 = n2 + 1;
  end
  always @* begin
    e = b ^ i;
  end
  initial begin
    #0 a = 70'h2a_0000_0000_0000_0005;
    #0 c = 70'h3;
    #1 $display("%0d %0d %h %h %h", n1, n2, b, d, e);
    i = 7;
    #1 $display("%0d %0d %h %h %h", n1, n2, b, d, e);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_shared_loop_index_does_not_wake_other_block(engine: str) -> None:
    """Natively compiled blocks (no system task), 70-bit vectors."""
    assert _run(_SHARED_INDEX, engine) == [
        "1 1 2a0000000000000005 300000000000000000 2a0000000000000043",
        "1 1 2a0000000000000005 300000000000000000 2a0000000000000002",
    ]


_INDEX_READS = """\
module main;
  reg [3:0] a, b, t, q, r; integer i;
  always @* begin t = a; b = t; $display("blk1 %0t", $time); end
  always @* begin for (i = 0; i < 2; i = i + 1) q[i] = a[i]; $display("blk2 %0t", $time); end
  always @* begin r = q; r = r + i; $display("blk3 %0t", $time); end
  initial begin
    a = 1;
    #1 t = 7;
    #1 i = 9;
    #1 r = 3;
    #1 $display("end");
  end
endmodule
"""

_INDEX_READ_OUTSIDE = """\
module main;
  reg [3:0] a, q, s; integer i, k;
  always @* begin s = i; for (i = 0; i < 2; i = i + 1) q[i] = a[i]; $display("before %0t", $time); end
  always @* begin for (k = 0; k < 2; k = k + 1) q[k] = a[k]; s = k; $display("after %0t", $time); end
  initial begin
    a = 1;
    #1 i = 9;
    #1 k = 9;
    #1 $display("end");
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_loop_index_sensitivity(engine: str) -> None:
    """A written-then-read variable still wakes ``@*``; only the loop index,
    read inside its loop, does not (ivtest br1000)."""
    assert _run(_INDEX_READS, engine) == ["blk1 0", "blk2 0", "blk3 0", "blk1 1", "blk3 2", "blk3 3", "end"]
    assert _run(_INDEX_READ_OUTSIDE, engine) == ["before 0", "after 0", "before 1", "after 2", "end"]


def test_for_loop_only_indices() -> None:
    design = parse_text(_INDEX_READ_OUTSIDE)
    before, after = design.get_module("main").always_blocks
    assert for_loop_only_indices(before.body) == set()
    assert for_loop_only_indices(after.body) == set()
    shared = parse_text(_SHARED_INDEX).get_module("main").always_blocks
    assert [for_loop_only_indices(b.body) for b in shared] == [{"i"}, {"i"}, set()]
