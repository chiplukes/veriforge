"""Assignments to a concatenation whose parts are wide, variable or overlapping.

- Compiled: a continuous assign to a concat with a part above 64 bits wrote one 64-bit word for the part when the
  RHS was a wide signal (`{d[767:0]} = src` gave 0, `{d[767:384], d[383:0]} = src` the low word), and the
  generated code held a 768-bit mask literal, which MSVC rejects (error C2177). An output port connected to such a
  concat is the same assign after flattening: `axis_regslice`'s `.m_axis_tdata({tuser, tlast, tdata[767:0]})` in a
  frame-buffer testbench. A packed struct field above 64 bits assigned an expression stayed x.
- Compiled: a variable part-select in a procedural concat target read an x base as 0, writing its bits at bit 0
  instead of nowhere, and shifted a part outside the signal by an out-of-range amount.
- Reference: a variable part-select in a nonblocking concat target was dropped (its own NBA was clobbered by the
  whole value another part of the same signal queued), and overlapping parts were written from the left, so the
  right part won; Icarus and the other engines write from the right.

Expected values are Icarus Verilog's.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.compiled.compiler import oversized_literals
from veriforge.sim.testbench import Simulator
from veriforge.sim.value import Value

from .engines import ENGINES

_SRC = """\
module rs (input wire clk, input wire [767:0] s, output reg [767:0] m = 0);
  always @(posedge clk) m <= s;
endmodule

module t (input wire clk, input wire [767:0] src, input wire [9:0] k, input wire [9:0] kx, input wire signed [31:0] kn,
    output wire [767:0] c1, output wire [767:0] c2, output wire [767:0] c3, output wire [7:0] c4t, output wire [767:0] c4,
    output wire [767:0] p, output wire [775:0] s1, output wire [775:0] s2, output wire [103:0] s3,
    output reg [767:0] n1 = 0, output reg [47:0] n2 = 0,
    output reg [71:0] x1 = 0, output reg [767:0] x2 = 0, output reg [39:0] x3 = 0,
    output reg [39:0] z1 = 0, output reg [39:0] z2 = 0);
  typedef struct packed { logic [7:0] tag; logic [767:0] data; } beat_t;
  typedef struct packed { logic [3:0] tag; logic [99:0] data; } small_t;
  beat_t b1, b2;
  small_t b3;
  // Continuous: a concat target with a part wider than 64 bits.
  assign {c1[767:0]} = src;
  assign {c2[0+:768]} = src;
  assign {c3[767:384], c3[383:0]} = src;
  assign {c4t, c4[767:8]} = src;
  assign c4[7:0] = 8'h5a;
  rs r (.clk(clk), .s(src), .m({p[767:0]}));  // an output port into a concat (axis_regslice)
  // Continuous: packed struct fields wider than 64 bits.
  assign {b1.tag, b1.data} = {8'h1, src} ^ 776'h3;
  assign b2.data = src ^ 768'h1;
  assign b2.tag = 8'h3c;
  assign b3.data = src[99:0] ^ 100'h1;
  assign b3.tag = 4'h9;
  assign s1 = b1;
  assign s2 = b2;
  assign s3 = b3;
  always @(posedge clk) begin
    // Nonblocking: a variable part-select beside another part of the same signal.
    {n1[k+:704], n1[63:0]} <= src;
    {n2[k-58+:42], n2[5:0]} <= src[47:0];
    // An x index writes nothing; the other parts are still written.
    {x1[kx+:16], x1[55:0]} <= src[71:0];
    {x2[kx+:704], x2[63:0]} = src;
    {x3[kx-:16], x3[23:0]} <= src[39:0];
    // Parts straddling bit 0 overlap the low part: the left part wins.
    {z1[kn+:16], z1[23:0]} = src[39:0];
    {z2[k-59-:16], z2[23:0]} <= src[39:0];
  end
endmodule
"""


def _mask(width: int) -> int:
    return (1 << width) - 1


_SRC_VALUE = 0
for _i in range(24):
    _SRC_VALUE |= (((0x9E3779B9 * (_i + 1)) ^ (0x7F4A7C15 << (_i % 7))) & _mask(32)) << (32 * _i)

_HI16 = (_SRC_VALUE >> 24) & _mask(16)  # src[39:24], the straddling parts' value
_EXPECTED = {
    "c1": _SRC_VALUE, "c2": _SRC_VALUE, "c3": _SRC_VALUE, "p": _SRC_VALUE, "n1": _SRC_VALUE,
    "c4t": _SRC_VALUE >> 760, "c4": ((_SRC_VALUE & _mask(760)) << 8) | 0x5A,
    "s1": ((1 << 768) | _SRC_VALUE) ^ 3,
    "s2": (0x3C << 768) | (_SRC_VALUE ^ 1),
    "s3": (9 << 100) | ((_SRC_VALUE & _mask(100)) ^ 1),
    "n2": _SRC_VALUE & _mask(48),
    "x1": _SRC_VALUE & _mask(56), "x2": _SRC_VALUE & _mask(64), "x3": _SRC_VALUE & _mask(24),
    "z1": (_SRC_VALUE & _mask(24) & ~_mask(13)) | (_HI16 >> 3),   # z1[12:-3] = src[39:24]
    "z2": (_SRC_VALUE & _mask(24) & ~_mask(6)) | (_HI16 >> 10),   # z2[5:-10] = src[39:24]
}  # fmt: skip


@pytest.mark.parametrize("engine", ENGINES)
def test_concat_targets_with_wide_variable_and_overlapping_parts(engine):
    design = parse_text(_SRC)
    module = design.get_module("t")
    assert module is not None
    sim = Simulator(module, engine=engine, design=design)
    sim.drive("clk", Value(0))
    sim.drive("src", Value(_SRC_VALUE, width=768))
    sim.drive("k", Value(64, width=10))
    sim.drive("kx", Value(0, width=10, mask=_mask(10)))
    sim.drive("kn", Value(-3 & _mask(32), width=32))
    sim.run(max_time=0)
    sim.drive("clk", Value(1))
    sim.settle()
    wrong = {}
    for name, expected in _EXPECTED.items():
        got = sim.read(name)
        if got.mask or got.val != expected:
            wrong[name] = (hex(got.val)[-24:], hex(got.mask)[-8:], hex(expected)[-24:])
    assert not wrong, f"{engine}: (value tail, mask tail, expected tail) {wrong}"
    if engine == "compiled":
        cache = Path(os.environ["VERIFORGE_COMPILE_CACHE"])
        sources = [p.read_text(encoding="utf-8") for p in cache.rglob("*.c")]
        assert sources, "no Cython-generated C found"
        assert not [line for text in sources for line in oversized_literals(text)]


def test_oversized_literals_flags_only_c_integers_above_64_bits():
    # (Cython output: a big literal in a Python-object expression is a string constant, never a C token)
    assert (
        oversized_literals("v = 0xFFFFFFFFFFFFFFFFULL;\nw = 18446744073709551615 + 18446744073709551616.0 * 1e300;\n")
        == []
    )
    assert (
        oversized_literals(
            "/* 0x1FFFFFFFFFFFFFFFF\n * 18446744073709551616 */\n// 18446744073709551616\n"
            's = "18446744073709551616\\"0x1FFFFFFFFFFFFFFFF"; __pyx_int_0x1FFFFFFFFFFFFFFFF = 1;\n'
        )
        == []
    )
    assert oversized_literals("a = ((uint64_t)0x1FFFFFFFFFFFFFFFF);\nb = -18446744073709551616LL; /* x */\n") == [
        "a = ((uint64_t)0x1FFFFFFFFFFFFFFFF);",
        "b = -18446744073709551616LL;",
    ]
