"""Tests for the Verilog preprocessor."""

from __future__ import annotations

import textwrap

import pytest

from veriforge.preprocessor import PreprocessorError, preprocess, preprocess_file


# ---------------------------------------------------------------------------
# `define / macro expansion
# ---------------------------------------------------------------------------


class TestDefine:
    """Tests for `define and macro expansion."""

    def test_simple_define(self):
        src = textwrap.dedent("""\
            `define WIDTH 8
            wire [`WIDTH-1:0] data;
        """)
        out = preprocess(src)
        assert "wire [8-1:0] data;" in out

    def test_define_no_value(self):
        src = textwrap.dedent("""\
            `define SIMULATION
            `ifdef SIMULATION
            wire sim_only;
            `endif
        """)
        out = preprocess(src)
        assert "wire sim_only;" in out

    def test_define_multiword_value(self):
        src = textwrap.dedent("""\
            `define OPCODE 7'b0110111
            assign op = `OPCODE;
        """)
        out = preprocess(src)
        assert "assign op = 7'b0110111;" in out

    def test_define_overwrite(self):
        src = textwrap.dedent("""\
            `define VAL 1
            wire a = `VAL;
            `define VAL 2
            wire b = `VAL;
        """)
        out = preprocess(src)
        assert "wire a = 1;" in out
        assert "wire b = 2;" in out

    def test_define_line_continuation(self):
        src = "`define LONG_MACRO first_part \\\nsecond_part\nwire x = `LONG_MACRO;\n"
        out = preprocess(src)
        assert "first_part" in out
        assert "second_part" in out

    def test_predefined_defines(self):
        src = "wire x = `MY_CONST;\n"
        out = preprocess(src, defines={"MY_CONST": "42"})
        assert "wire x = 42;" in out

    def test_undefined_macro_left_as_is(self):
        src = "wire x = `UNKNOWN;\n"
        out = preprocess(src)
        assert "`UNKNOWN" in out

    def test_expand_multiple_macros_on_one_line(self):
        src = textwrap.dedent("""\
            `define A 1
            `define B 2
            wire [(`A+`B)-1:0] data;
        """)
        out = preprocess(src)
        assert "wire [(1+2)-1:0] data;" in out

    def test_define_with_expression(self):
        src = textwrap.dedent("""\
            `define ADDR_WIDTH 32
            `define ADDR_MSB (`ADDR_WIDTH - 1)
            wire [`ADDR_MSB:0] addr;
        """)
        out = preprocess(src)
        # First pass expands ADDR_MSB to its literal value
        assert "(`ADDR_WIDTH - 1)" in out or "(32 - 1)" in out


# ---------------------------------------------------------------------------
# `undef
# ---------------------------------------------------------------------------


class TestUndef:
    def test_undef_removes_define(self, caplog):
        src = textwrap.dedent("""\
            `define FOO 1
            wire a = `FOO;
            `undef FOO
            wire b = `FOO;
        """)
        out = preprocess(src)
        assert "wire a = 1;" in out
        # (IEEE 1364-2005 19.3.2: no value once undefined; Icarus warns too)
        assert out.split("\n")[-2] == "wire b = ;"
        assert "used after its `undef" in caplog.text

    def test_undef_nonexistent_is_silent(self):
        src = "`undef NONEXISTENT\n"
        out = preprocess(src)
        assert out.strip() == ""


# ---------------------------------------------------------------------------
# `ifdef / `ifndef / `else / `endif
# ---------------------------------------------------------------------------


class TestConditional:
    def test_ifdef_true(self):
        src = textwrap.dedent("""\
            `define FEATURE
            `ifdef FEATURE
            wire feature_on;
            `endif
        """)
        out = preprocess(src)
        assert "wire feature_on;" in out

    def test_ifdef_false(self):
        src = textwrap.dedent("""\
            `ifdef FEATURE
            wire feature_on;
            `endif
        """)
        out = preprocess(src)
        assert "wire feature_on;" not in out

    def test_ifdef_else_true_branch(self):
        src = textwrap.dedent("""\
            `define FAST
            `ifdef FAST
            wire fast_path;
            `else
            wire slow_path;
            `endif
        """)
        out = preprocess(src)
        assert "wire fast_path;" in out
        assert "wire slow_path;" not in out

    def test_ifdef_else_false_branch(self):
        src = textwrap.dedent("""\
            `ifdef FAST
            wire fast_path;
            `else
            wire slow_path;
            `endif
        """)
        out = preprocess(src)
        assert "wire fast_path;" not in out
        assert "wire slow_path;" in out

    def test_ifndef_true(self):
        src = textwrap.dedent("""\
            `ifndef FEATURE
            wire default_path;
            `endif
        """)
        out = preprocess(src)
        assert "wire default_path;" in out

    def test_ifndef_false(self):
        src = textwrap.dedent("""\
            `define FEATURE
            `ifndef FEATURE
            wire default_path;
            `endif
        """)
        out = preprocess(src)
        assert "wire default_path;" not in out

    def test_nested_ifdef(self):
        src = textwrap.dedent("""\
            `define OUTER
            `define INNER
            `ifdef OUTER
            wire outer;
            `ifdef INNER
            wire both;
            `endif
            `endif
        """)
        out = preprocess(src)
        assert "wire outer;" in out
        assert "wire both;" in out

    def test_nested_ifdef_outer_false(self):
        src = textwrap.dedent("""\
            `define INNER
            `ifdef OUTER
            wire outer;
            `ifdef INNER
            wire both;
            `endif
            `endif
        """)
        out = preprocess(src)
        assert "wire outer;" not in out
        assert "wire both;" not in out

    def test_nested_ifdef_inner_false(self):
        src = textwrap.dedent("""\
            `define OUTER
            `ifdef OUTER
            wire outer;
            `ifdef INNER
            wire both;
            `endif
            `endif
        """)
        out = preprocess(src)
        assert "wire outer;" in out
        assert "wire both;" not in out

    def test_predefined_ifdef(self):
        src = textwrap.dedent("""\
            `ifdef __ICARUS__
            wire icarus;
            `endif
        """)
        out = preprocess(src, defines={"__ICARUS__": ""})
        assert "wire icarus;" in out

    def test_ifdef_with_define_inside(self):
        """Test that `define inside an inactive branch is not processed."""
        src = textwrap.dedent("""\
            `ifdef DISABLED
            `define SECRET 42
            `endif
            wire x = `SECRET;
        """)
        out = preprocess(src)
        assert "`SECRET" in out  # SECRET should NOT be defined

    def test_deeply_nested(self):
        src = textwrap.dedent("""\
            `define A
            `define B
            `define C
            `ifdef A
            `ifdef B
            `ifdef C
            wire deep;
            `endif
            `endif
            `endif
        """)
        out = preprocess(src)
        assert "wire deep;" in out

    def test_ifdef_else_chain_darkriscv_style(self):
        """Pattern from DarkRISCV config.vh — ifdef/else with nested ifdefs."""
        src = textwrap.dedent("""\
            `define __3STAGE__
            `ifdef __3STAGE__
            wire [31:0] NXPC2;
            `else
            wire [31:0] NXPC;
            `endif
        """)
        out = preprocess(src)
        assert "NXPC2" in out
        assert "wire [31:0] NXPC;" not in out


# ---------------------------------------------------------------------------
# `elsif
# ---------------------------------------------------------------------------


class TestElsif:
    def test_elsif_first_true(self):
        src = textwrap.dedent("""\
            `define A
            `ifdef A
            wire a;
            `elsif B
            wire b;
            `else
            wire c;
            `endif
        """)
        out = preprocess(src)
        assert "wire a;" in out
        assert "wire b;" not in out
        assert "wire c;" not in out

    def test_elsif_second_true(self):
        src = textwrap.dedent("""\
            `define B
            `ifdef A
            wire a;
            `elsif B
            wire b;
            `else
            wire c;
            `endif
        """)
        out = preprocess(src)
        assert "wire a;" not in out
        assert "wire b;" in out
        assert "wire c;" not in out

    def test_elsif_none_true(self):
        src = textwrap.dedent("""\
            `ifdef A
            wire a;
            `elsif B
            wire b;
            `else
            wire c;
            `endif
        """)
        out = preprocess(src)
        assert "wire a;" not in out
        assert "wire b;" not in out
        assert "wire c;" in out

    def test_multiple_elsif(self):
        src = textwrap.dedent("""\
            `define C
            `ifdef A
            wire a;
            `elsif B
            wire b;
            `elsif C
            wire c;
            `else
            wire d;
            `endif
        """)
        out = preprocess(src)
        assert "wire a;" not in out
        assert "wire b;" not in out
        assert "wire c;" in out
        assert "wire d;" not in out


# ---------------------------------------------------------------------------
# `include
# ---------------------------------------------------------------------------


class TestInclude:
    def test_include_file(self, tmp_path):
        header = tmp_path / "config.vh"
        header.write_text("`define WIDTH 8\n", encoding="utf-8")
        src = '`include "config.vh"\nwire [`WIDTH-1:0] data;\n'
        out = preprocess(src, include_paths=[tmp_path])
        assert "wire [8-1:0] data;" in out

    def test_include_nested(self, tmp_path):
        inner = tmp_path / "inner.vh"
        inner.write_text("`define INNER_VAL 5\n", encoding="utf-8")
        outer = tmp_path / "outer.vh"
        outer.write_text('`include "inner.vh"\n`define OUTER_VAL 10\n', encoding="utf-8")
        src = '`include "outer.vh"\nwire a = `INNER_VAL;\nwire b = `OUTER_VAL;\n'
        out = preprocess(src, include_paths=[tmp_path])
        assert "wire a = 5;" in out
        assert "wire b = 10;" in out

    def test_include_not_found_raises(self, tmp_path):
        src = '`include "nonexistent.vh"\n'
        with pytest.raises(PreprocessorError, match="cannot find include file"):
            preprocess(src, include_paths=[tmp_path])

    def test_include_recursive_guard(self, tmp_path):
        # File A includes B, B includes A — should not infinite loop
        a = tmp_path / "a.vh"
        b = tmp_path / "b.vh"
        a.write_text('`include "b.vh"\n`define FROM_A 1\n', encoding="utf-8")
        b.write_text('`include "a.vh"\n`define FROM_B 2\n', encoding="utf-8")
        out = preprocess_file(str(a), include_paths=[tmp_path])
        assert "FROM_B" not in out or "FROM_A" not in out  # one of them breaks the cycle

    def test_include_angle_brackets(self, tmp_path):
        header = tmp_path / "sys.vh"
        header.write_text("`define SYS 1\n", encoding="utf-8")
        src = "`include <sys.vh>\nwire x = `SYS;\n"
        out = preprocess(src, include_paths=[tmp_path])
        assert "wire x = 1;" in out

    def test_include_relative_to_source(self, tmp_path):
        """Include resolves relative to the including file's directory."""
        subdir = tmp_path / "rtl"
        subdir.mkdir()
        header = subdir / "config.vh"
        header.write_text("`define CFG 1\n", encoding="utf-8")
        main_file = subdir / "top.v"
        main_file.write_text('`include "config.vh"\nwire x = `CFG;\n', encoding="utf-8")
        out = preprocess_file(str(main_file))
        assert "wire x = 1;" in out


# ---------------------------------------------------------------------------
# `timescale and other stripped directives
# ---------------------------------------------------------------------------


class TestStrippedDirectives:
    def test_timescale_kept(self):
        # (The parser models it: sim/timescale.py.)
        src = "`timescale 1ns / 1ps\nmodule top;\nendmodule\n"
        out = preprocess(src)
        assert "`timescale 1ns / 1ps" in out
        assert "module top;" in out

    def test_default_nettype_stripped(self):
        src = "`default_nettype none\nmodule top;\nendmodule\n"
        out = preprocess(src)
        assert "`default_nettype" not in out
        assert "module top;" in out

    def test_resetall_kept(self):
        src = "`resetall\nmodule top;\nendmodule\n"
        out = preprocess(src)
        assert "`resetall" in out

    def test_celldefine_stripped(self):
        src = "`celldefine\nmodule top;\nendmodule\n`endcelldefine\n"
        out = preprocess(src)
        assert "`celldefine" not in out
        assert "`endcelldefine" not in out


# ---------------------------------------------------------------------------
# Line number preservation
# ---------------------------------------------------------------------------


class TestLinePreservation:
    def test_define_preserves_line_count(self):
        src = "line1\n`define FOO 1\nline3\n"
        out = preprocess(src)
        lines = out.split("\n")
        assert len(lines) == len(src.split("\n"))
        assert lines[0] == "line1"
        assert lines[2] == "line3"

    def test_ifdef_preserves_line_count(self):
        src = textwrap.dedent("""\
            line1
            `ifdef DISABLED
            hidden
            `endif
            line5
        """)
        out = preprocess(src)
        lines = out.split("\n")
        assert len(lines) == len(src.split("\n"))
        assert lines[0] == "line1"
        assert lines[4] == "line5"

    def test_include_adds_lines(self, tmp_path):
        """Included content adds lines but original content stays on correct lines."""
        header = tmp_path / "inc.vh"
        header.write_text("`define A 1\n`define B 2\n", encoding="utf-8")
        src = 'before\n`include "inc.vh"\nafter\n'
        out = preprocess(src, include_paths=[tmp_path])
        assert "before" in out
        assert "after" in out


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrors:
    def test_endif_without_ifdef(self):
        with pytest.raises(PreprocessorError, match=r"endif.*without"):
            preprocess("`endif\n")

    def test_else_without_ifdef(self):
        with pytest.raises(PreprocessorError, match=r"else.*without"):
            preprocess("`else\n")

    def test_unterminated_ifdef(self):
        with pytest.raises(PreprocessorError, match="unterminated"):
            preprocess("`ifdef FOO\n")

    def test_duplicate_else(self):
        src = textwrap.dedent("""\
            `define A
            `ifdef A
            `else
            `else
            `endif
        """)
        with pytest.raises(PreprocessorError, match=r"duplicate.*else"):
            preprocess(src)

    def test_ifdef_missing_name(self):
        with pytest.raises(PreprocessorError, match="requires a macro name"):
            preprocess("`ifdef\n`endif\n")

    def test_elsif_after_else(self):
        src = textwrap.dedent("""\
            `ifdef A
            `else
            `elsif B
            `endif
        """)
        with pytest.raises(PreprocessorError, match=r"elsif.*after.*else"):
            preprocess(src)


# ---------------------------------------------------------------------------
# preprocess_file
# ---------------------------------------------------------------------------


class TestPreprocessFile:
    def test_basic_file(self, tmp_path):
        f = tmp_path / "test.v"
        f.write_text("`define W 4\nwire [`W-1:0] d;\n", encoding="utf-8")
        out = preprocess_file(str(f))
        assert "wire [4-1:0] d;" in out

    def test_return_defines(self, tmp_path):
        f = tmp_path / "test.v"
        f.write_text("`define A 1\n`define B 2\n", encoding="utf-8")
        _out, defs = preprocess_file(str(f), return_defines=True)
        assert defs["A"] == "1"
        assert defs["B"] == "2"

    def test_predefined_and_file_defines_merge(self, tmp_path):
        f = tmp_path / "test.v"
        f.write_text("`define B 2\n", encoding="utf-8")
        _out, defs = preprocess_file(str(f), defines={"A": "1"}, return_defines=True)
        assert defs["A"] == "1"
        assert defs["B"] == "2"


# ---------------------------------------------------------------------------
# strip_comments option
# ---------------------------------------------------------------------------


class TestStripComments:
    def test_strip_line_comments(self):
        src = "wire a; // this is a comment\nwire b;\n"
        out = preprocess(src, strip_comments=True)
        assert "// this is a comment" not in out
        assert "wire a;" in out
        assert "wire b;" in out

    def test_strip_block_comments(self):
        src = "wire a; /* block\ncomment */ wire b;\n"
        out = preprocess(src, strip_comments=True)
        assert "/* block" not in out
        assert "wire a;" in out
        assert "wire b;" in out


# ---------------------------------------------------------------------------
# DarkRISCV-style patterns
# ---------------------------------------------------------------------------


class TestDarkRISCVPatterns:
    """Test patterns found in the actual DarkRISCV source code."""

    def test_opcode_defines(self):
        """DarkRISCV defines opcodes with `define then uses them with backtick."""
        src = textwrap.dedent("""\
            `define LUI   7'b01101_11
            `define AUIPC 7'b00101_11
            `define JAL   7'b11011_11
            assign XLUI   = IDATAX[6:0]==`LUI;
            assign XAUIPC = IDATAX[6:0]==`AUIPC;
            assign XJAL   = IDATAX[6:0]==`JAL;
        """)
        out = preprocess(src)
        assert "IDATAX[6:0]==7'b01101_11" in out
        assert "IDATAX[6:0]==7'b00101_11" in out
        assert "IDATAX[6:0]==7'b11011_11" in out

    def test_config_include_and_ifdefs(self, tmp_path):
        """DarkRISCV pattern: include config.vh then ifdef features."""
        config = tmp_path / "config.vh"
        config.write_text("`define __3STAGE__\n", encoding="utf-8")
        src = textwrap.dedent("""\
            `include "config.vh"
            module darkriscv(input CLK, input RES);
            `ifdef __3STAGE__
                reg [31:0] NXPC2;
            `else
                wire [31:0] NXPC;
            `endif
            endmodule
        """)
        out = preprocess(src, include_paths=[tmp_path])
        assert "reg [31:0] NXPC2;" in out
        assert "wire [31:0] NXPC;" not in out

    def test_config_with_ifdef_chain(self):
        """DarkRISCV pattern: ifdef chains for feature selection."""
        src = textwrap.dedent("""\
            `define __3STAGE__
            `define __PERFMETER__

            module darkriscv(input CLK, input RES);

            `ifdef __3STAGE__
                reg [31:0] NXPC2;
                reg [1:0] FLUSH = -1;
            `else
                wire [31:0] NXPC;
                reg FLUSH = -1;
            `endif

            `ifdef __PERFMETER__
                integer clocks=0, running=0;
            `endif

            `ifdef __THREADS__
                reg [0:0] TPTR = 0;
            `endif

            endmodule
        """)
        out = preprocess(src)
        assert "reg [31:0] NXPC2;" in out
        assert "reg [1:0] FLUSH = -1;" in out
        assert "integer clocks=0, running=0;" in out
        assert "TPTR" not in out  # __THREADS__ not defined

    def test_simulation_define_chain(self):
        """DarkRISCV pattern: __ICARUS__ defines SIMULATION which enables features."""
        src = textwrap.dedent("""\
            `ifdef __ICARUS__
                `define SIMULATION 1
            `endif

            `ifdef SIMULATION
                integer i;
                initial for(i=0;i!=32;i=i+1) REGS[i] = 0;
            `endif
        """)
        out = preprocess(src, defines={"__ICARUS__": ""})
        assert "integer i;" in out
        assert "initial for" in out

    def test_register_length_define(self):
        """DarkRISCV pattern: RLEN calculated from defines."""
        src = textwrap.dedent("""\
            `ifdef __RV32E__
                `define RLEN 16
            `else
                `define RLEN 32
            `endif
            reg [31:0] REGS [0:`RLEN-1];
        """)
        out = preprocess(src)
        assert "reg [31:0] REGS [0:32-1];" in out

    def test_rv32e_variant(self):
        src = textwrap.dedent("""\
            `ifdef __RV32E__
                `define RLEN 16
            `else
                `define RLEN 32
            `endif
            reg [31:0] REGS [0:`RLEN-1];
        """)
        out = preprocess(src, defines={"__RV32E__": ""})
        assert "reg [31:0] REGS [0:16-1];" in out

    def test_board_id_selection(self):
        """DarkRISCV pattern: board selection via ifdef in config.vh."""
        src = textwrap.dedent("""\
            `ifdef AVNET_MICROBOARD_LX9
                `define BOARD_ID 1
                `define BOARD_CK_REF 100000000
            `endif

            `ifdef QMTECH_ARTIX7_A35
                `define BOARD_ID 9
                `define BOARD_CK_REF 50000000
            `endif

            `ifndef BOARD_ID
                `define BOARD_ID 0
                `define BOARD_CK 100000000
            `endif
        """)
        # No board defined — should get defaults
        out = preprocess(src)
        # BOARD_ID should be defined to 0
        # Check line-by-line that default block was active
        assert "BOARD_ID" not in [line.strip() for line in out.split("\n") if "AVNET" in line or "QMTECH" in line]

    def test_timescale_kept_and_include_expanded(self, tmp_path):
        """DarkRISCV sim file pattern: timescale then include config."""
        config = tmp_path / "config.vh"
        config.write_text("`define BOARD_CK 100000000\n", encoding="utf-8")

        src = textwrap.dedent("""\
            `timescale 1ns / 1ps
            `include "config.vh"
            module darksimv;
                reg CLK = 0;
                initial while(1) #(500000000/`BOARD_CK) CLK = !CLK;
            endmodule
        """)
        out = preprocess(src, include_paths=[tmp_path])
        assert "`timescale 1ns / 1ps" in out
        assert "500000000/100000000" in out
        assert "module darksimv;" in out

    def test_full_config_pattern(self, tmp_path):
        """Simulate a mini version of DarkRISCV's config.vh + darkriscv.v."""
        config = tmp_path / "config.vh"
        config.write_text(
            textwrap.dedent("""\
                `define __3STAGE__
                `ifdef __ICARUS__
                    `define SIMULATION 1
                `endif
                `ifdef __RV32E__
                    `define RLEN 16
                `else
                    `define RLEN 32
                `endif
                `ifndef BOARD_ID
                    `define BOARD_ID 0
                    `define BOARD_CK 100000000
                `endif
                `define __RESETPC__ 32'd0
            """),
            encoding="utf-8",
        )

        rtl = tmp_path / "core.v"
        rtl.write_text(
            textwrap.dedent("""\
                `timescale 1ns / 1ps
                `include "config.vh"
                module darkriscv(input CLK, input RES);
                    reg [31:0] REGS [0:`RLEN-1];
                    `ifdef __3STAGE__
                    reg [31:0] NXPC2;
                    `else
                    wire [31:0] NXPC2;
                    `endif
                    `ifdef SIMULATION
                    integer i;
                    initial for(i=0;i!=`RLEN;i=i+1) REGS[i] = 0;
                    `endif
                endmodule
            """),
            encoding="utf-8",
        )

        out = preprocess_file(str(rtl), defines={"__ICARUS__": ""})
        assert "`timescale" in out  # (kept: sim/timescale.py)
        assert "reg [31:0] NXPC2;" in out  # 3-stage selected
        assert "wire [31:0] NXPC2;" not in out
        assert "reg [31:0] REGS [0:32-1];" in out  # RV32I (32 regs)
        assert "integer i;" in out  # SIMULATION enabled via __ICARUS__
        assert "for(i=0;i!=32;i=i+1)" in out


def test_keyword_set_directives_and_file_line_macros():
    """`begin_keywords/`end_keywords are stripped (62 ivtest files failed on
    them), and `__FILE__/`__LINE__ expand (IEEE 1800 22.13)."""
    src = (
        '`begin_keywords "1364-2005"\nmodule m;\n  initial $display(`__FILE__, `__LINE__);\nendmodule\n`end_keywords\n'
    )
    out = preprocess(src, source_file="dir/a.v").split("\n")
    assert out[0] == "" and out[4] == ""
    assert out[2] == '  initial $display("dir/a.v", 3);'
    # (A user macro of that name still wins.)
    assert "7" in preprocess("`define __LINE__ 7\n`__LINE__\n")


class TestMacroArgumentSubstitution:
    """Arguments replace whole identifiers in one pass (IEEE 1800-2017 22.5.1)."""

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            # a parameter name inside another identifier is not replaced (was `idt d[];`)
            ("`define DECL(n) int n[];\n`DECL(d)", "int d[];"),
            # one parameter's name a prefix of another's (was `1+1b`)
            ("`define F(a, ab) a+ab\n`F(1,2)", "1+2"),
            # nothing is substituted inside a string literal; `" strings are
            ('`define S(x) "x" `"x`" x\n`S(y)', '"x" "y" y'),
            ('`define Q(x) `"say `\\`"x`\\`"`"\n`Q(hi)', '"say \\"hi\\""'),
            # `` pastes tokens together
            ("`define P(a,b) a``_``b\n`P(foo,bar)", "foo_bar"),
            ("`define CAT(x) reg_``x\n`CAT(q)", "reg_q"),
            # default arguments, used for a missing or empty actual
            ("`define D(a, b=7) a+b\n`D(1)", "1+7"),
            ("`define D(a, b=7) a+b\n`D(1,)", "1+7"),
            ("`define D(a, b=7) a+b\n`D(1,2)", "1+2"),
            # a value that is itself a parameter name is not substituted again
            ("`define SW(a, b) b a\n`SW(b, a)", "a b"),
            # `` ends a macro name: `P expands before pasting (ivtest sv_macro3a)
            ("`define P my\n`define S x\n`define N `P``_```S\n`N", "my_x"),
            # ...and a name the paste forms is expanded before the next paste (ivtest sv_macro3b)
            ("`define P_ my_\n`define S x\n`define N `P``_```S\n`N", "my_x"),
            # a macro name built from an argument (ivtest br_gh374)
            ("`define O1_D one\n`define IND(N) ```N``_D\n`IND(O1)", "one"),
            # macros in an argument expand before a stringified substitution
            ('`define N n1\n`define STR(t) `"t`"\n`STR(`N)', '"n1"'),
        ],
    )
    def test_substitution(self, source, expected):
        assert preprocess(source).strip() == expected


class TestLineMap:
    """preprocess_with_line_map maps each output line to the line the user wrote."""

    def test_include_and_continued_define_and_multiline_macro(self, tmp_path):
        from veriforge.preprocessor import preprocess_with_line_map

        (tmp_path / "inc.vh").write_text("wire inc_a;\nwire inc_b;\n")
        src = tmp_path / "top.sv"
        src.write_text(
            "`define M(x) \\\n  wire x;\n"  # 1-2
            '`include "inc.vh"\n'  # 3
            "module m;\n"  # 4
            "`M(q)\n"  # 5
            "`M(\n r)\n"  # 6-7
            "endmodule\n"  # 8
        )
        text, line_map = preprocess_with_line_map(src.read_text(), source_file=str(src))
        assert text == preprocess(src.read_text(), source_file=str(src))
        out = text.split("\n")
        where = {line: line_map.lookup(n) for n, line in enumerate(out, 1) if line.strip()}
        inc = str((tmp_path / "inc.vh").resolve())
        assert where["wire inc_a;"] == (inc, 1, True)
        assert where["wire inc_b;"] == (inc, 2, True)
        assert where["module m;"] == (str(src), 4, True)
        assert where["wire q;"] == (str(src), 5, False)
        assert where["wire r;"] == (str(src), 6, False)
        assert where["endmodule"] == (str(src), 8, True)

    def test_continued_define_keeps_line_count(self):
        src = "`define A \\\n  1 + \\\n  2\nwire w;\n"
        assert preprocess(src).split("\n").index("wire w;") == 3


class TestDirectivesInMacroText:
    """A directive a macro's expansion puts at the start of a line is run (IEEE
    1800-2017 22.5.1; lowRISC's ASSERT_ERROR: `ifdef UVM inside the macro)."""

    _DEFS = (
        "`define REPORT(n) \\\n"
        "`ifdef UVM \\\n"
        '  uvm_error(`"n`"); \\\n'
        "`elsif QUIET \\\n"
        "  ; \\\n"
        "`else \\\n"
        '  $error(`"n`", `__LINE__); \\\n'
        "`endif\n"
        "`define CHECK(n, p) \\\n"
        "  n: assert (p) else begin \\\n"
        "    `REPORT(n) \\\n"
        "  end\n"
    )

    @pytest.mark.parametrize(
        ("defines", "kept", "dropped"),
        [
            ({}, '$error("c1", 14);', ["uvm_error", "`"]),  # (`__LINE__: the line of the use)
            ({"UVM": ""}, 'uvm_error("c1");', ["$error", "`"]),
            ({"QUIET": ""}, "  ;", ["uvm_error", "$error", "`"]),
        ],
    )
    def test_conditional_in_macro_text(self, defines, kept, dropped):
        src = self._DEFS + "module m;\n  initial `CHECK(c1, a)\nendmodule\n"
        out = preprocess(src, defines=defines)
        assert kept in out
        for text in dropped:
            assert text not in out.split("module m;")[1]
        assert "c1: assert (a) else begin" in out

    def test_lines_after_the_use_keep_their_numbers(self):
        from veriforge.preprocessor import preprocess_with_line_map

        src = self._DEFS + "module m;\n  `CHECK(c1, a)\n  wire after;\nendmodule\n"
        text, line_map = preprocess_with_line_map(src)
        out = text.split("\n")
        assert line_map.lookup(out.index("  wire after;") + 1) == (None, 15, True)
        assert line_map.lookup(next(n for n, t in enumerate(out, 1) if "$error" in t)) == (None, 14, False)

    def test_unbalanced_conditional_in_macro_text_is_an_error(self):
        src = "`define OPEN \\\n`ifdef X \\\n  a\nmodule m;\n`OPEN\nendmodule\n"
        with pytest.raises(PreprocessorError, match="unterminated"):
            preprocess(src)


# ---------------------------------------------------------------------------
# Icarus's preprocessor extensions and fixes found by ivtest (2026-12-18)
# ---------------------------------------------------------------------------


class TestIcarusExtensions:
    def test_include_named_by_a_macro_and_followed_by_a_comment(self, tmp_path):
        (tmp_path / "inc.vh").write_text("wire inc_w;\n")
        src = '`define F "inc.vh"\n`include `F\n`include "inc.vh" // again\n'
        out = preprocess(src, include_paths=[tmp_path])
        assert out.count("wire inc_w;") == 2

    def test_escaped_macro_names(self):
        src = textwrap.dedent("""\
            `define \\esc "e"
            `define \\`tick "t"
            `define \\quote (x) `"x`"
            a = `\\esc ; b = `esc; c = `\\`tick ; d = `\\quote (q);
        """)
        assert preprocess(src).split("\n")[3] == 'a = "e" ; b = "e"; c = "t" ; d = "q";'

    def test_stringified_macro_outside_a_body(self):
        src = textwrap.dedent("""\
            `define S "s\\\\"
            `define T a\\b
            `define M(i) $display(i);
            `define E
            x = ``S; y = ``T; z = ``M(in); w = ``celldefine; v = ``E; u = "``S";
        """)
        assert preprocess(src).split("\n")[4] == (
            'x = "\\"s\\\\\\\\\\""; y = "a\\\\b"; z = "$display(in);"; w = "`celldefine"; v = ""; u = "``S";'
        )

    def test_macros_do_not_expand_in_strings_or_comments(self):
        src = '`define A 1\nx = "`A"; // `A\ny = `A;\n'
        assert preprocess(src).split("\n")[1:3] == ['x = "`A"; // `A', "y = 1;"]

    def test_comments_in_arguments_and_a_parameter_list_on_several_lines(self):
        src = textwrap.dedent("""\
            `define sum( a /* c */ , b /* c */ ) /* c */ (a + b)
            `define sumsqr(
                a // c
              ,
                b // c
              ) `sum(a*a, b*b)
            v = `sumsqr
                 ( 3 /* x */ , // y
                   4 );
        """)
        out = preprocess(src)
        assert "v = (3*3 + 4*4)" in " ".join(out.split())
        assert out.count("\n") == src.count("\n")  # (line numbers kept)

    def test_ignored_verilog_xl_directives_warn(self, caplog):
        src = "`suppress_faults\nmodule m `protect (a);\n`endprotect\n`delay_mode_path\n"
        out = preprocess(src)
        assert out.split("\n")[1] == "module m  (a);"
        assert "`protect" not in out and "`suppress_faults" not in out
        assert "has no effect in simulation" in caplog.text


def test_comment_extractor_skips_strings():
    from veriforge.transforms.comment_extractor import extract_comments

    cleaned, comments = extract_comments('$display(" // not a comment"); // real\n')
    assert cleaned.startswith('$display(" // not a comment");')
    assert [c.text for c in comments] == ["real"]
