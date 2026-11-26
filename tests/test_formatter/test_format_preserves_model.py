"""`format_design` keeps the model: emit(parse(format(d))) == emit(d), in
every style.

Found 2026-11-25 with a round trip over sv-tests (113 of 408 parsed files
changed, 4 no longer parsed): the formatter had its own declaration code,
which dropped typedefs, imports, packages, interfaces, block/function/task
locals and a parameter's unpacked dimensions, printed a typedef- or
string-typed variable as `logic`, `int unsigned` as `int` and `join_any` as
`join`, lost a function's `void`/`int` return type, moved a localparam out
of the parameter port list, and wrote `return`, `break` and `continue` as
`/* unknown statement */`. `veriforge format --write` saved that over the
source. It now uses the emitter's declarations. (An escaped identifier,
`reg \\-clock ;`, lost its terminating space in the emitter too.)
"""

from __future__ import annotations

import pytest

from veriforge.codegen.format_style import FormatStyle
from veriforge.codegen.verilog_emitter import emit_design
from veriforge.codegen.verilog_formatter import format_design
from veriforge.reduce import parse_text

_CASES = {
    "typedefs_and_typed_variables": """\
module top;
  typedef enum logic [1:0] {A, B, C} st_t;
  typedef struct packed { logic [3:0] hi; logic [3:0] lo; } pair_t;
  st_t s;
  pair_t p;
  string name = "x";
  int unsigned u;
  shortreal r;
  enum {X, Y} anon;
endmodule
""",
    "package_import_interface": """\
package pk;
  localparam int W = 4;
  typedef logic [W-1:0] w_t;
endpackage
interface bus_if;
  logic [3:0] data;
endinterface
module top;
  import pk::*;
  w_t v;
endmodule
""",
    "locals_and_subprograms": """\
module top #(parameter int N = 2, localparam int M = N * 2) (input logic [M-1:0] a, output int y);
  localparam logic [3:0] T [2] = '{4'd1, 4'd2};
  function automatic int f(input logic [3:0] x, input bit [3:0] z);
    int acc;
    acc = 0;
    for (int i = 0; i < 4; i++) begin
      if (x[i]) continue;
      if (i == 3) break;
      acc += z;
    end
    return acc;
  endfunction
  function void hello();
    $display("hi");
  endfunction
  task automatic t(input int n);
    int k;
    k = n;
    if (k < 0) return;
    #1 hello();
  endtask
  initial begin : blk
    int j;
    j = f(a[3:0], 4'd1);
    fork
      t(j);
      #2 y = j;
    join_any
    fork #1 y = 0; join_none
  end
endmodule
""",
    "escaped_identifiers": """\
module top(input \\a+b , output \\y[0] );
  reg \\-clock ;
  assign \\y[0] = \\a+b & \\-clock ;
endmodule
""",
    "escaped_hierarchy_and_select_targets": """\
module sub(output reg [3:0] q);
endmodule
module top #(parameter int N = 2);
  sub \\u$1 ();
  logic [3:0] x [N];
  for (genvar r = 0; r < N; r++) begin : g
    for (genvar i = 0; i < 4; i += 2) begin : h
      assign x[r][i] = r[0];
    end
  end
  initial if (\\u$1 .q !== 4'd0) $display("x");
endmodule
""",
    "generate_block_function": """\
module top #(parameter int W = 8) (input [W-1:0] a, output [W-1:0] y);
  if (W > 4) begin : g
    typedef logic [W-1:0] w_t;
    function automatic w_t inv(input w_t v); return ~v; endfunction
    assign y = inv(a);
  end
endmodule
""",
}

_STYLES = ["knr", "allman", "gnu"]


@pytest.mark.parametrize("style", _STYLES)
@pytest.mark.parametrize("name", sorted(_CASES))
def test_format_keeps_the_model(name, style):
    design = parse_text(_CASES[name])
    expected = emit_design(design, emit_comments=False)
    formatted = format_design(design, getattr(FormatStyle, style)(), emit_comments=False)
    assert "unknown" not in formatted
    assert emit_design(parse_text(formatted), emit_comments=False) == expected, formatted


def test_formatted_text_keeps_the_declarations():
    text = format_design(parse_text(_CASES["typedefs_and_typed_variables"] + _CASES["package_import_interface"]))
    for piece in ("typedef enum", "st_t s;", "string name", "int unsigned u;", "shortreal r;", "enum {X, Y} anon;"):
        assert piece in text, (piece, text)
    for piece in ("package pk;", "import pk::*;", "interface bus_if;"):
        assert piece in text, (piece, text)
