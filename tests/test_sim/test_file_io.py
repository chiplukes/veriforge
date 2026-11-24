"""File I/O system tasks and functions (sim/file_io.py), on every engine
(expected values: Icarus 14).

Found 2026-11-23 by sv-tests' 21.3--feof: vm/vm-fast raised reading `$feof`
of a file opened for writing. Behind it, only vm had any file I/O at all
($fopen, $fclose, $fdisplay, $fwrite, $feof: descriptors from 1, which is
stdout's; `$feof` true for a fresh empty file); the reference executor --
and so compiled, and every vm process that falls back to it -- returned x
from every file function and wrote nothing. Now all of it runs on the
reference executor, with C stdio's semantics.
"""

from __future__ import annotations

import pytest

from veriforge.reduce import parse_text
from veriforge.sim.testbench import Simulator

from .engines import ENGINES


def _run(src: str, engine: str) -> list[str]:
    design = parse_text(src)
    sim = Simulator(design.get_module("tb"), engine=engine, design=design)
    sim.run(max_time=1000)
    return sim.display_output


_READS = """\
module tb;
  integer fd, c, n, r;
  reg [8*10-1:0] s;
  reg [8*20-1:0] es;
  initial begin
    fd = $fopen("empty.txt", "r");
    $display("empty eof0=%0d", $feof(fd));
    c = $fgetc(fd);
    $display("getc=%0d eof1=%0d", c, $feof(fd));
    $fclose(fd);
    fd = $fopen("two.txt", "r");
    $display("fd=%h", fd);
    c = $fgetc(fd); $display("c=%0d tell=%0d", c, $ftell(fd));
    r = $ungetc(c, fd); $display("unget r=%0d tell=%0d", r, $ftell(fd));
    n = $fgets(s, fd); $display("fgets n=%0d s=[%s] eof=%0d", n, s, $feof(fd));
    n = $fgets(s, fd); $display("fgets n=%0d s=[%s] eof=%0d", n, s, $feof(fd));
    n = $fgets(s, fd); $display("fgets n=%0d eof=%0d", n, $feof(fd));
    r = $fseek(fd, 1, 0); $display("seek r=%0d tell=%0d eof=%0d", r, $ftell(fd), $feof(fd));
    r = $rewind(fd); $display("rewind r=%0d tell=%0d", r, $ftell(fd));
    n = $fscanf(fd, "%s %s", s, es); $display("fscanf n=%0d %0s %0s", n, s, es);
    n = $fscanf(fd, "%d", c); $display("fscanf at eof n=%0d", n);
    $fclose(fd);
    fd = $fopen("nonexistent_dir/x.txt", "r");
    $display("bad fd=%0d", fd);
    fd = $fopen("two.txt", "r");
    c = $fgetc(fd); c = $fgetc(fd); c = $fgetc(fd); c = $fgetc(fd); c = $fgetc(fd);
    $display("last=%0d eof=%0d", c, $feof(fd));
    c = $fgetc(fd); $display("past=%0d eof=%0d", c, $feof(fd));
    $fclose(fd);
    fd = $fopen("w_out.txt", "w");
    $display("write-only eof=%0d getc=%0d", $feof(fd), $fgetc(fd));
    $fclose(fd);
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_read_functions(engine, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "empty.txt").write_text("")
    (tmp_path / "two.txt").write_bytes(b"ab\ncd")
    assert _run(_READS, engine) == [
        "empty eof0=0",
        "getc=-1 eof1=1",
        "fd=80000003",  # (the lowest free descriptor: empty.txt's was closed)
        "c=97 tell=1",
        "unget r=0 tell=0",
        "fgets n=3 s=[       ab\n] eof=0",
        "fgets n=2 s=[        cd] eof=1",
        "fgets n=0 eof=1",
        "seek r=0 tell=1 eof=0",
        "rewind r=0 tell=0",
        "fscanf n=2 ab cd",
        "fscanf at eof n=-1",
        "bad fd=0",
        "last=100 eof=0",
        "past=-1 eof=1",
        "write-only eof=0 getc=-1",
    ]


_WRITES = """\
module tb;
  reg clk = 0;
  reg [69:0] q = 70'h1;
  integer fd, fm, n, v;
  reg [69:0] w;
  always #5 clk = ~clk;
  always @(posedge clk) begin
    q <= {q[68:0], q[69]};
    $fdisplay(fd, "t=%0t q=%h", $time, q);
    $fstrobe(fd, "strobe q=%h", q);
  end
  initial begin
    fd = $fopen("log.txt", "w");
    fm = $fopen("mcd.txt");
    $display("mcd=%h", fm);
    $fdisplay(fm | 1, "both %0d", 5);
    $fwrite(1, "to stdout ");
    $fdisplay(32'h8000_0001, "via fd");
    $fwriteh(fm, w, "\\n");
    $fclose(fm);
    #22 $fclose(fd);
    fd = $fopen("data.txt", "r");
    n = $fscanf(fd, "%h %d", w, v); $display("n=%0d w=%h v=%0d", n, w, v);
    n = $fscanf(fd, "%h %d", w, v); $display("n=%0d w=%h v=%0d", n, w, v);
    n = $fscanf(fd, "%h %d", w, v); $display("n=%0d eof=%0d", n, $feof(fd));
    $fclose(fd);
    $finish;
  end
endmodule
"""


@pytest.mark.parametrize("engine", ENGINES)
def test_write_tasks_and_fscanf(engine, tmp_path, monkeypatch):
    # (Clocked $fdisplay and $fstrobe: vm and compiled run that always block
    # on the reference executor. Icarus prints the all-z `%h` scan as z; z is
    # x in this 4-state model.)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data.txt").write_text("3f_0123456789abcdef0 -12\nzz 7\n")
    assert _run(_WRITES, engine) == [
        "mcd=00000002",
        "both 5",
        "to stdout via fd",
        "n=2 w=30123456789abcdef0 v=-12",
        "n=2 w=xxxxxxxxxxxxxxxxxx v=7",
        "n=0 eof=1",
    ]
    assert (tmp_path / "mcd.txt").read_text() == "both 5\nxxxxxxxxxxxxxxxxxx\n"
    assert (tmp_path / "log.txt").read_text() == (
        "t=5 q=000000000000000001\nstrobe q=000000000000000002\nt=15 q=000000000000000002\nstrobe q=000000000000000004\n"
    )


@pytest.mark.parametrize("engine", ENGINES)
def test_feof_of_a_write_only_file(engine, tmp_path, monkeypatch):
    # (sv-tests 21.3--feof: vm/vm-fast raised "not readable".)
    monkeypatch.chdir(tmp_path)
    src = 'module tb; initial begin int fd; fd = $fopen("tmp.txt", "w"); $display($feof(fd)); $fclose(fd); end endmodule\n'
    assert _run(src, engine) == ["          0"]
