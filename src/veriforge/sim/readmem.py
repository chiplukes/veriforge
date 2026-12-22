"""``$readmemh`` / ``$readmemb`` file loading (IEEE 1364-2005 17.2.8), shared by
the reference executor and the VM interpreter (compiled runs these tasks
through the reference executor), and ``$writememh`` / ``$writememb``
(`dump`; every engine runs them on the reference executor).

Both used to parse the file themselves and both:

- raised ``ValueError`` on an x/z digit (``2x``, ``zz``) and on ``/* */``
  comments, and took ``//`` only at the start of a line;
- ignored the optional start/end address arguments
  (``$readmemh(f, m, 2, 5)`` loaded from slot 0, and ``start > end`` -- a
  downward load -- didn't exist);
- took ``@address`` lines as slot numbers, wrong for a memory not starting at
  address 0 (``reg m [1:4]``; see `ascending.lower_memory_bases`).

Addresses here are *declared* addresses. A memory's slot ``k`` holds address
``base + k``: `lower_memory_bases` rebases ``m [1:4]`` to slots 0..3 and
passes ``base`` (1) as an internal fifth argument of the task call, which
no source code can write (the standard takes at most four). Without it the
base is 0. Loading defaults to starting at the lowest address and going up,
whatever the declared direction (1364-2005; Icarus agrees).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from veriforge.model.statements import SystemTaskCall

if TYPE_CHECKING:
    from veriforge.model.design import Module

#: Index of the internal address-base argument added by `lower_memory_bases`.
BASE_ARG = 4

_COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_HEX_DIGITS = "0123456789abcdefABCDEF"


class ReadmemError(ValueError):
    """A readmem file's invalid character (`load` stores the words before
    it); Icarus reports ``Invalid input character: u`` and stops loading.
    (A Python ``ValueError`` escaped: ivtest readmem-error.)"""

    def __init__(self, char: str) -> None:
        super().__init__(f"Invalid input character: {char}")
        self.char = char


#: A readmem/writemem call's top-module name, for its messages' memory
#: names (`mark_memory_scope`).
MEMORY_SCOPE_ATTR = "__vf_memory_scope"
_TASKS = frozenset({"$readmemh", "$readmemb", "$writememh", "$writememb"})


def mark_memory_scope(module: Module) -> None:
    """Record the (flattened) top *module*'s name on its readmem/writemem
    calls: Icarus's messages name a memory from the top, ``t.m[0:3]``."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    for node in iter_nodes(module, set()):
        if isinstance(node, SystemTaskCall) and node.task_name in _TASKS:
            node.attributes[MEMORY_SCOPE_ATTR] = module.name


def memory_label(task: SystemTaskCall, name: str) -> str:
    """*name* (a flattened memory name) as the task's messages show it."""
    scope = task.attributes.get(MEMORY_SCOPE_ATTR)
    return f"{scope}.{name}" if scope else name


def where(loc: object) -> str:
    """``file.v:12: ``, a message's location prefix (empty without one)."""
    file, line = getattr(loc, "file", None), getattr(loc, "line", None)
    return f"{os.path.basename(file)}:{line}: " if file and line else ""


def file_name_issues(task_name: str, text: str | None, kind: str, prefix: str) -> list[str]:
    """Icarus's warnings for a readmem/writemem file name argument that
    isn't a usable string -- *text* None: its value has x/z bits (*kind*:
    ``vpiReg``, ``vpiIntegerVar``); or it has a non-printable character --
    the task then does nothing. Empty for a good name. *prefix*:
    ``WARNING: file.v:12: ``."""
    if text is None:
        return [f"{prefix}{task_name}'s file name argument ({kind}) is not a valid string."]
    if all(32 <= ord(c) < 127 for c in text):  # noqa: PLR2004
        return []
    shown = "".join(c if 32 <= ord(c) < 127 else f"\\{ord(c):03o}" for c in text)  # noqa: PLR2004
    return [
        f"{prefix}{task_name}'s file name argument contains non-printable characters.",
        f'{" " * len(prefix)}"{shown}"',
    ]


def bounds_issue(  # noqa: PLR0913
    task_name: str, start: int | None, end: int | None, low: int, high: int, memory: str, prefix: str
) -> str | None:
    """Icarus's error for a start or finish address outside the memory's
    addresses *low*..*high* (the task then does nothing; it used to load or
    write the part inside): ``ERROR: file.v:12: $readmemb: Start address -1
    is out of bounds for memory 'array[0:7]'!``. None when both are in."""
    for label, addr in (("Start", start), ("Finish", end)):
        if addr is not None and not low <= addr <= high:
            return f"{prefix}{task_name}: {label} address {addr} is out of bounds for memory '{memory}[{low}:{high}]'!"
    return None


def _tokens(text: str) -> Iterator[str]:
    yield from _COMMENTS.sub(" ", text).split()


def _word(token: str, is_hex: bool, width: int) -> tuple[int, int]:
    """(value, x/z mask) of one data word; x/z (and ``?``) digits set mask
    bits (a z reads as x: the simulator has one unknown state)."""
    digits = token.replace("_", "")
    bits = 4 if is_hex else 1
    val = mask = 0
    for ch in digits:
        val <<= bits
        mask <<= bits
        if ch in "xXzZ?":
            mask |= (1 << bits) - 1
            continue
        if ch not in (_HEX_DIGITS if is_hex else "01"):
            raise ReadmemError(ch)
        val |= int(ch, 16)
    full = (1 << width) - 1
    # A short word is zero-extended, x digits included (Icarus: `x` into
    # 8 bits is `0x`, not `xx`).
    return val & full, mask & full


# cm:f7bb56
def load(
    text: str,
    *,
    is_hex: bool,
    width: int,
    depth: int,
    base: int = 0,
    start: int | None = None,
    end: int | None = None,
    store: Callable[[int, int, int], None],
) -> None:
    """Parse a readmem file's *text* and ``store(slot, value, mask)`` each
    word. *start*/*end* are the task's optional address arguments."""
    low, high = base, base + depth - 1
    first = low if start is None else start
    last = high if end is None else end  # (a start alone loads up to the top)
    step = 1 if last >= first else -1
    addr = first
    for token in _tokens(text):
        if token.startswith("@"):
            addr = int(token[1:].replace("_", ""), 16)
            continue
        if (addr - last) * step > 0 or not low <= addr <= high:
            # Past the requested range (Icarus warns "too many words") or
            # outside the memory: the rest of the run is dropped.
            addr += step
            continue
        val, mask = _word(token, is_hex, width)
        store(addr - base, val, mask)
        addr += step


def find(filename: str, path: list[str]) -> str:
    """The readmem file *filename*: a relative one in the first of
    `$readmempath`'s directories *path* that holds it, else as given."""
    if not os.path.isabs(filename):
        for directory in path:
            candidate = os.path.join(directory, filename)
            if os.path.isfile(candidate):
                return candidate
    return filename


def read(task_name: str, filename: str, path: list[str], where: str) -> tuple[str | None, str | None]:
    """The text of readmem file *filename* (searched as `find` does) and
    None, or None and Icarus's warning when it can't be opened (the task
    then does nothing; it raised FileNotFoundError)."""
    try:
        with open(find(filename, path)) as f:
            return f.read(), None
    except OSError:
        return None, f"WARNING: {where}{task_name}: Unable to open {filename} for reading."


# cm:2b8f4a
def dump(
    words: list[tuple[int, int]],
    *,
    is_hex: bool,
    width: int,
    base: int = 0,
    start: int | None = None,
    end: int | None = None,
) -> str:
    """The text ``$writememh``/``$writememb`` writes for a memory's *words*
    ((value, x mask) by slot; slot ``k`` holds address ``base + k``), as
    Icarus does: a ``// 0x00000000`` line, then one word per line from
    *start* to *end* (either direction; the lowest to the highest address by
    default, a *start* alone up to the highest), each digit ``x`` if all its
    bits are x and ``X`` if some are. (The tasks used to do nothing: no file
    was written, and a ``$readmem`` of it raised. ivtest writememb1.)"""
    low, high = base, base + len(words) - 1
    first = low if start is None else start
    last = high if end is None else end
    step = 1 if last >= first else -1
    lines = ["// 0x00000000"]
    for addr in range(first, last + step, step):
        if low <= addr <= high:
            lines.append(_word_text(*words[addr - base], is_hex=is_hex, width=width))
    return "\n".join(lines) + "\n"


def _word_text(val: int, mask: int, *, is_hex: bool, width: int) -> str:
    bits = 4 if is_hex else 1
    digits = []
    for shift in range((width - 1) // bits * bits, -1, -bits):
        full = ((1 << min(bits, width - shift)) - 1) << shift
        unknown = mask & full
        if not unknown:
            digits.append(format((val & full) >> shift, "x"))
        else:
            digits.append("x" if unknown == full else "X")
    return "".join(digits)
