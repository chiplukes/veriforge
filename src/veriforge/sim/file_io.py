"""File I/O system tasks and functions (IEEE 1800-2017 21.3), with C stdio's
semantics as Icarus has them.

`FileTable` holds a simulation's open files. ``$fopen(name, mode)`` returns a
file descriptor: bit 31 set, the low bits an index (``0x8000_0000`` to
``0x8000_0002`` are stdin, stdout and stderr, so the first file is
``0x8000_0003``). ``$fopen(name)`` without a mode opens for writing and
returns a multichannel descriptor: one bit per file, bit 0 being stdout (the
first file is 2). Writes to a multichannel descriptor go to every channel
whose bit is set; reads need a file descriptor. ``$fopen`` returns 0 when
the file can't be opened.

Files are opened in binary and read and written as Latin-1, so ``$fgetc``,
``$ftell`` and ``$fseek`` count bytes. `$feof` is C's end-of-file flag: set
by a read that reaches the end, cleared by ``$fseek``, ``$rewind`` and
``$ungetc`` -- so a freshly opened empty file isn't at end of file yet.
Every write is flushed, so Python can read a file the design hasn't closed.
``$ungetc`` steps back over the last byte read (whatever character it's given).

Only the reference executor runs these (`StatementExecutor`,
`ExpressionEvaluator`); vm/vm-fast and compiled run a process that calls one
there (`vm.compiler.NeedsReference`, `_ProcessCompilerMixin._has_reference_tasks`).
"""

from __future__ import annotations

from typing import IO

FD_BIT = 0x8000_0000
STDIN_FD, STDOUT_FD, STDERR_FD = FD_BIT, FD_BIT | 1, FD_BIT | 2
_MCD_CHANNELS = 31  # (bits 0..30; bit 31 marks a file descriptor)

# The file functions (the tasks: $fclose, $fdisplay, $fwrite, $fstrobe, $fflush).
FILE_FUNCTIONS = frozenset(
    ("$fopen", "$feof", "$fgetc", "$ungetc", "$fgets", "$fread", "$fscanf", "$ftell", "$fseek", "$rewind", "$ferror")
)

# C's fopen modes (a "b" anywhere is accepted and ignored: files are binary).
_MODES = {"r": "rb", "w": "wb", "a": "ab", "r+": "r+b", "w+": "w+b", "a+": "a+b"}


class _File:
    __slots__ = ("eof", "fh")

    def __init__(self, fh: IO[bytes]) -> None:
        self.fh = fh
        self.eof = False


class FileTable:  # cm:2f8a61
    """The open files of one simulation (see the module docstring)."""

    __slots__ = ("_fds", "_mcds")

    def __init__(self) -> None:
        self._fds: dict[int, _File] = {}
        self._mcds: dict[int, _File] = {}  # (by channel bit, 1..30)

    def open(self, name: str, mode: str | None) -> int:
        """``$fopen``: a new descriptor, or 0."""
        if mode is None:
            bit = next((b for b in range(1, _MCD_CHANNELS) if b not in self._mcds), None)
            if bit is None:
                return 0
            try:
                self._mcds[bit] = _File(open(name, "wb"))  # noqa: SIM115
            except OSError:
                return 0
            return 1 << bit
        py_mode = _MODES.get(mode.replace("b", ""))
        if py_mode is None:
            return 0
        try:
            fh = open(name, py_mode)  # noqa: SIM115
        except OSError:
            return 0
        fd = FD_BIT | 3
        while fd in self._fds:  # (the lowest free one, as in Icarus)
            fd += 1
        self._fds[fd] = _File(fh)
        return fd

    def close(self, fd: int) -> None:
        """``$fclose``: of a file descriptor, or every channel of a multichannel one."""
        files = [self._fds.pop(fd, None)] if fd & FD_BIT else [self._mcds.pop(b, None) for b in self._bits(fd)]
        for f in files:
            if f is not None:
                f.fh.close()

    def close_all(self) -> None:
        for f in [*self._fds.values(), *self._mcds.values()]:
            f.fh.close()
        self._fds.clear()
        self._mcds.clear()

    def write(self, fd: int, text: str) -> bool:
        """Write *text* to *fd*'s files. Returns whether stdout is among its
        channels (the caller prints that part; stderr counts as stdout)."""
        data = text.encode("latin-1", "replace")
        if fd & FD_BIT:
            if fd in (STDOUT_FD, STDERR_FD):
                return True
            f = self._fds.get(fd)
            if f is not None and f.fh.writable():
                f.fh.write(data)
                f.fh.flush()
            return False
        for bit in self._bits(fd):
            f = self._mcds.get(bit)
            if f is not None:
                f.fh.write(data)
                f.fh.flush()
        return bool(fd & 1)

    def flush(self, fd: int | None) -> None:
        """``$fflush`` (of every file when *fd* is None)."""
        if fd is None:
            files = [*self._fds.values(), *self._mcds.values()]
        elif fd & FD_BIT:
            files = [f for f in (self._fds.get(fd),) if f is not None]
        else:
            files = [f for b in self._bits(fd) if (f := self._mcds.get(b)) is not None]
        for f in files:
            f.fh.flush()

    def _reader(self, fd: int) -> _File | None:
        f = self._fds.get(fd)
        if f is None or not f.fh.readable():
            return None
        return f

    def getc(self, fd: int) -> int:
        """``$fgetc``: the next byte, or -1 (EOF, or not open for reading)."""
        f = self._reader(fd)
        if f is None:
            return -1
        b = f.fh.read(1)
        if not b:
            f.eof = True
            return -1
        return b[0]

    def ungetc(self, c: int, fd: int) -> int:
        """``$ungetc``: push *c* back (by stepping back over it); 0, or -1."""
        f = self._reader(fd)
        if f is None or c == -1:
            return -1
        pos = f.fh.tell()
        if pos == 0:
            return -1
        f.fh.seek(pos - 1)
        f.eof = False
        return 0

    def gets(self, fd: int, limit: int) -> str | None:
        """``$fgets``: up to *limit* bytes through the next newline; None at EOF."""
        f = self._reader(fd)
        if f is None or limit <= 0:
            return None
        data = f.fh.readline(limit)
        if not data:
            f.eof = True
            return None
        if not data.endswith(b"\n") and len(data) < limit:
            f.eof = True
        return data.decode("latin-1")

    def read(self, fd: int, count: int) -> bytes | None:
        """``$fread``: up to *count* bytes; None when *fd* isn't open for
        reading."""
        f = self._reader(fd)
        if f is None:
            return None
        data = f.fh.read(count)
        if len(data) < count:
            f.eof = True
        return data

    def read_rest(self, fd: int) -> tuple[str, int] | None:
        """The text from the current position to the end, and that position
        (for `$fscanf`, which then calls `consumed`)."""
        f = self._reader(fd)
        if f is None:
            return None
        pos = f.fh.tell()
        data = f.fh.read()
        f.fh.seek(pos)
        return data.decode("latin-1"), pos

    def consumed(self, fd: int, pos: int, used: int, at_end: bool) -> None:
        f = self._fds[fd]
        f.fh.seek(pos + used)
        if at_end:
            f.eof = True

    def eof(self, fd: int) -> int:
        """``$feof``: 1 once a read has reached the end (C's flag), else 0."""
        f = self._fds.get(fd)
        return int(f is not None and f.eof)

    def tell(self, fd: int) -> int:
        f = self._fds.get(fd)
        return -1 if f is None else f.fh.tell()

    def seek(self, fd: int, offset: int, whence: int) -> int:
        """``$fseek`` (whence 0, 1, 2: from the start, here, the end); 0, or -1."""
        f = self._fds.get(fd)
        if f is None or whence not in (0, 1, 2):
            return -1
        try:
            f.fh.seek(offset, whence)
        except (OSError, ValueError):
            return -1
        f.eof = False
        return 0

    def is_open(self, fd: int) -> bool:
        return fd in self._fds if fd & FD_BIT else any(b in self._mcds for b in self._bits(fd))

    @staticmethod
    def _bits(mcd: int) -> list[int]:
        return [b for b in range(1, _MCD_CHANNELS) if mcd >> b & 1]
