"""Readable syntax errors for Verilog and SystemVerilog source.

Lark reports a parse failure as the character it could not match and the
grammar's internal terminal names it would have accepted (``KW_TYPEDEF``,
``__ANON_37``, ``CH8``...). `VerilogSyntaxError` turns that into a
compiler-style message::

    top.sv:9:3: error: classes are not supported (IEEE 1800-2017 8)
        9 |   class C;
          |   ^~~~~
    note: veriforge handles synthesizable RTL; classes are testbench code

A failure inside a construct veriforge deliberately does not support
(`UNSUPPORTED_CONSTRUCTS`: classes, program blocks, dynamic arrays...) is
reported as that construct, at the construct. Any other failure says what was
found and, when the list is short, what was expected, in source terms.

`VerilogSyntaxError` subclasses Lark's ``UnexpectedInput``, so code that
catches Lark parse errors keeps working.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from lark.exceptions import UnexpectedCharacters, UnexpectedEOF, UnexpectedInput, UnexpectedToken

if TYPE_CHECKING:
    from .preprocessor import LineMap


@dataclass(frozen=True)
class UnsupportedConstruct:
    """A construct veriforge rejects on purpose, and how to recognise it."""

    name: str  # noun phrase: "classes", "randsequence"
    pattern: re.Pattern[str]  # matched against the statement around the error
    reference: str  # where the standard defines it
    note: str  # why it is out of scope
    plural: bool = True

    @property
    def message(self) -> str:
        return f"{self.name} {'are' if self.plural else 'is'} not supported ({self.reference})"


def _c(name: str, pattern: str, reference: str, note: str, *, plural: bool = True) -> UnsupportedConstruct:
    return UnsupportedConstruct(name, re.compile(pattern, re.MULTILINE), reference, note, plural)


_TESTBENCH = "veriforge handles synthesizable RTL; this is testbench and verification code"

# Checked in order; the first match in the statement around the error wins.
UNSUPPORTED_CONSTRUCTS: tuple[UnsupportedConstruct, ...] = (  # cm:9c3d58
    _c("interface classes", r"\binterface\s+class\b|\bimplements\b", "IEEE 1800-2017 8.26", _TESTBENCH),
    _c(
        "classes",
        r"\b(?:virtual\s+)?class\s+\w+|\bendclass\b|\bextends\b"
        r"|\b(?:pure\s+)?virtual\s+(?:function|task)\b|\bextern\s+(?:function|task)\b",
        "IEEE 1800-2017 8",
        _TESTBENCH,
    ),
    _c("program blocks", r"\bprogram\s+(?:automatic\s+|static\s+)?\w+|\bendprogram\b", "IEEE 1800-2017 24", _TESTBENCH),
    _c("covergroups", r"\bcovergroup\b|\bendgroup\b|\bcoverpoint\b", "IEEE 1800-2017 19", _TESTBENCH),
    _c("randsequence", r"\brandsequence\b", "IEEE 1800-2017 18.17", _TESTBENCH, plural=False),
    _c("randcase", r"\brandcase\b", "IEEE 1800-2017 18.16", _TESTBENCH, plural=False),
    _c("constraints", r"\bconstraint\s+\w+\s*\{|\bsolve\b.*\bbefore\b", "IEEE 1800-2017 18.5", _TESTBENCH),
    _c("random variables (rand, randc)", r"\brandc?\s+\w+", "IEEE 1800-2017 18.4", _TESTBENCH),
    _c("dynamic arrays", r"\bnew\s*\[|[A-Za-z_]\w*\s*\[\s*\]", "IEEE 1800-2017 7.5", _TESTBENCH),
    _c("queues", r"\[\s*\$\s*(?::[^\]]*)?\]", "IEEE 1800-2017 7.10", _TESTBENCH),
    _c("class objects (new)", r"\bnew\s*[(;]|=\s*new\b", "IEEE 1800-2017 8.7", _TESTBENCH),
    _c("tagged unions", r"\btagged\b", "IEEE 1800-2017 7.3.2", "veriforge supports packed and unpacked unions"),
    _c(
        "mailboxes, semaphores and process objects",
        r"\b(?:mailbox|semaphore)\b|\bprocess\s*(?:::|[A-Za-z_])",
        "IEEE 1800-2017 15, 9.7",
        _TESTBENCH,
    ),
    _c("virtual interfaces", r"\bvirtual\s+(?:interface\s+)?\w+", "IEEE 1800-2017 25.9", _TESTBENCH),
    _c("clocking blocks", r"\b(?:default\s+)?clocking\b|\bendclocking\b", "IEEE 1800-2017 14", _TESTBENCH),
    _c("checkers", r"\bchecker\s+\w+|\bendchecker\b", "IEEE 1800-2017 17", _TESTBENCH),
    _c("bind directives", r"^\s*bind\s+\w+", "IEEE 1800-2017 23.11", "instantiate the module directly"),
    _c("the DPI", r"\b(?:import|export)\s+\"DPI", "IEEE 1800-2017 35", "veriforge does not call C code", plural=False),
    _c("chandle", r"\bchandle\b", "IEEE 1800-2017 6.14", "veriforge does not call C code", plural=False),
    _c(
        "Verilog-AMS scale factors",
        r"\b\d+(?:\.\d+)?[TGMKkmunpfa]\b",
        "Verilog-AMS 2.6.1",
        "write the value with an exponent (1.0e-18 for 1.0a)",
    ),
    _c(
        "parameter value ranges (from, exclude)",
        r"\b(?:from|exclude)\b(?=\s*[\[(])",
        "Verilog-AMS 3.4.2",
        "veriforge handles digital Verilog and SystemVerilog only",
    ),
    _c(
        "Verilog-AMS",
        r"\b(?:nature|discipline)\s+\w+|\banalog\s+(?:begin|initial|function)\b",
        "Verilog-AMS",
        "veriforge handles digital Verilog and SystemVerilog only",
        plural=False,
    ),
)

_IDENT = re.compile(r"\\\S+|[A-Za-z_$][\w$]*|'[sS]?[bBoOdDhH]\w*|\d[\w.']*|\S")
_MACRO_USE = re.compile(r"`([A-Za-z_]\w*)")
# Compiler directives (IEEE 1800-2017 22), which a macro use can't be named.
_DIRECTIVES = frozenset(
    {
        "define",
        "undef",
        "undefineall",
        "ifdef",
        "ifndef",
        "elsif",
        "else",
        "endif",
        "include",
        "timescale",
        "resetall",
        "default_nettype",
        "celldefine",
        "endcelldefine",
        "line",
        "pragma",
        "begin_keywords",
        "end_keywords",
        "unconnected_drive",
        "nounconnected_drive",
    }
)
_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"')
_KEYWORD_RE = re.compile(r"^([a-z_][a-z0-9_]*)\(\?!\[a-zA-Z0-9_\$\]\)$")
_MAX_EXPECTED = 8
# (What a statement label may precede: what is expected after `name:` elsewhere.)
_LABELED_KEYWORDS = frozenset({"'assert'", "'assume'", "'cover'", "'restrict'", "'begin'", "'fork'"})


def _readable_terminal(name: str, pattern: Any) -> str | None:
    """Source text (or a phrase) for a grammar terminal; None to leave it out of "expected"."""
    kind = type(pattern).__name__
    value = pattern.value
    if kind == "PatternStr":
        return f"'{value}'"
    if m := _KEYWORD_RE.match(value):
        return f"'{m.group(1)}'"
    upper = name.upper()
    if upper.endswith(("IDENTIFIER", "TYPE_NAME")) or upper == "LIB_DOT":
        return "an identifier"
    if "STRING" in upper:
        return "a string"
    if any(k in upper for k in ("NUMBER", "_BASE", "LITERAL", "DIGIT")):
        return "a number"
    return None


def terminal_names(parser: Any) -> dict[str, str | None]:
    """Readable text for each terminal of a ``lark.Lark`` *parser*."""
    return {t.name: _readable_terminal(t.name, t.pattern) for t in parser.terminals}


class VerilogSyntaxError(UnexpectedInput):  # cm:6a0f42
    """A Verilog parse error with a readable message and the source line.

    Attributes:
        message: one-line description ("unexpected 'main', expected ';'").
        source_file: file the error is in (an `include file when it came from one).
        line, column: 1-based position in *source_file*.
        length: characters to underline at that position.
        source_line: the text of that line, or None when unknown.
        construct: the `UnsupportedConstruct` the error lies in, or None.
        expanded_line: the line after macro expansion when a macro changed it
            (the position is then in this text, not *source_line*).
        notes: extra lines printed after the source.
    """

    def __init__(  # noqa: PLR0913
        self,
        message: str,
        *,
        source_file: str | None = None,
        line: int = 0,
        column: int = 0,
        length: int = 1,
        source_line: str | None = None,
        construct: UnsupportedConstruct | None = None,
        expanded_line: str | None = None,
        notes: tuple[str, ...] = (),
        pos_in_stream: int | None = None,
    ) -> None:
        self.message = message
        self.source_file = source_file
        self.line = line
        self.column = column
        self.length = max(1, length)
        self.source_line = source_line
        self.construct = construct
        self.expanded_line = expanded_line
        self.notes = notes
        self.pos_in_stream = pos_in_stream  # type: ignore[assignment]  # Lark declares it None
        super().__init__(self.format())

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild, (self.message, dict(self.__dict__)))

    @property
    def location(self) -> str:
        """``file:line:col`` (or ``line L col C`` without a file)."""
        if self.source_file:
            return f"{self.source_file}:{self.line}:{self.column}" if self.line else self.source_file
        return f"line {self.line} col {self.column}"

    @property
    def summary(self) -> str:
        """``line L col C: message``: one line without the file path (stable across checkouts)."""
        return f"line {self.line} col {self.column}: {self.message}"

    def format(self) -> str:
        """The full report: location and message, the source line with a caret, and notes."""
        out = [f"{self.location}: error: {self.message}"]
        gutter = str(self.line) if self.line else ""
        width = max(len(gutter), 4)
        caret = " " * max(0, self.column - 1) + "^" + "~" * (self.length - 1)
        if self.source_line is not None:
            out.append(f"{gutter:>{width}} | {self.source_line.rstrip()}")
            if self.expanded_line is None:
                out.append(f"{'':>{width}} | {caret}")
        if self.expanded_line is not None:
            out.append("note: after macro expansion the line reads:")
            out.append(f"{'':>{width}} | {self.expanded_line.rstrip()}")
            out.append(f"{'':>{width}} | {caret}")
        out.extend(f"note: {n}" for n in self.notes)
        return "\n".join(out)

    def __str__(self) -> str:
        return self.format()


def _rebuild(message: str, state: dict[str, Any]) -> VerilogSyntaxError:
    exc = VerilogSyntaxError.__new__(VerilogSyntaxError)
    Exception.__init__(exc, message)
    exc.__dict__.update(state)
    return exc


def _offset(text: str, line: int, column: int) -> int:
    start = 0
    for _ in range(line - 1):
        nl = text.find("\n", start)
        if nl < 0:
            return len(text)
        start = nl + 1
    return min(len(text), start + column - 1)


def _line_col(text: str, offset: int) -> tuple[int, int]:
    line = text.count("\n", 0, offset) + 1
    return line, offset - (text.rfind("\n", 0, offset) + 1) + 1


def _statement_window(text: str, offset: int) -> tuple[int, str]:
    """The statement around *offset*: from the previous ';' (at most 600 characters back)
    to the next ';' or end of line. String literals are blanked so their text can't match."""
    start = max(text.rfind(";", 0, offset) + 1, offset - 600, 0)
    stops = [i for i in (text.find(";", offset), text.find("\n", offset)) if i >= 0]
    end = min(stops) + 1 if stops else len(text)
    window = _STRING.sub(lambda m: " " * len(m.group()), text[start:end])
    return start, window


def find_unsupported_construct(text: str, offset: int) -> tuple[UnsupportedConstruct, int, int] | None:
    """The unsupported construct in the statement around *offset*: (construct, offset, length)."""
    start, window = _statement_window(text, offset)
    for construct in UNSUPPORTED_CONSTRUCTS:
        if m := construct.pattern.search(window):
            matched = m.group().lstrip()
            begin = m.end() - len(matched)
            matched = matched.split("\n")[0].rstrip()
            return construct, start + begin, len(matched)
    return None


_BARE_BLOCK = re.compile(r"\bbegin\s*:\s*$")
_MODULE_HEADER = re.compile(r"\b(?:macro)?module\s+[A-Za-z_][\w$]*\s*$")
_DECLARATION = re.compile(r"[A-Za-z_][\w$]*(?:\s*::\s*[A-Za-z_][\w$]*)?(?:\s*\[[^\]]*\])*\s+[A-Za-z_][\w$]*\s*[;=,\[]")
_COMMENT_OR_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*[\s\S]*?\*/')


def _depth(text: str, opening: str, closing: str) -> int:
    """How many *opening* keywords in *text* (comments and strings left out)
    have no *closing* one."""
    code = _COMMENT_OR_STRING.sub(" ", text)
    return len(re.findall(rf"\b{opening}\b", code)) - len(re.findall(rf"\b{closing}\b", code))


def _misplaced(text: str, offset: int) -> tuple[str, str, int, int] | None:
    """A construct the parser can't take where it stands, around the error at
    *offset*: (message, note, offset, length)."""
    before = text[:offset]
    if m := _BARE_BLOCK.search(before):
        return (
            "a begin-end block can't stand alone here",
            "in a generate region a block needs a generate if, case or for in front of it "
            "(IEEE 1364-2005 12.4); a statement block belongs in an initial or always block",
            m.start(),
            len("begin"),
        )
    if (m := _MODULE_HEADER.search(before)) and _depth(before[: m.start()], "(?:macro)?module", "endmodule") > 0:
        return (
            "nested module declarations are not supported (IEEE 1800-2017 23.4)",
            "declare the module outside the other one",
            m.start(),
            len(m.group().rstrip()),
        )
    if _DECLARATION.match(text, offset):
        if _depth(before, "package", "endpackage") > 0:
            return (
                "variables in a package are not supported (IEEE 1800-2017 26.2)",
                "declare the variable in a module; a package's parameters, types, functions and tasks are supported",
                offset,
                len(_IDENT.match(text, offset).group()),  # type: ignore[union-attr]
            )
        outside = all(
            _depth(before, o, c) <= 0
            for o, c in (("(?:macro)?module", "endmodule"), ("interface", "endinterface"), ("program", "endprogram"))
        )
        if outside:
            return (
                "variables outside a module (in the compilation-unit scope) are not supported (IEEE 1800-2017 3.12.1)",
                "declare the variable in a module",
                offset,
                len(_IDENT.match(text, offset).group()),  # type: ignore[union-attr]
            )
    return None


def _expected(exc: UnexpectedInput, names: dict[str, str | None]) -> list[str]:
    raw: Iterable[Any] = ()
    if isinstance(exc, UnexpectedCharacters):
        raw = exc.allowed or ()
    elif isinstance(exc, (UnexpectedToken, UnexpectedEOF)):
        raw = exc.expected or ()
    seen = {names.get(str(n)) for n in raw} - {None}
    words = sorted(w for w in seen if w and w.startswith("'"))
    phrases = sorted(w for w in seen if w and not w.startswith("'"))
    return words + phrases


def _join(items: list[str]) -> str:
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " or " + items[-1]


def from_lark(
    exc: UnexpectedInput,
    text: str,
    *,
    terminals: dict[str, str | None] | None = None,
    source_file: str | None = None,
    line_map: LineMap | None = None,
) -> VerilogSyntaxError:
    """Build a `VerilogSyntaxError` from Lark's *exc* raised while parsing *text*.

    *terminals* is `terminal_names` of the parser; *source_file* and
    *line_map* (from `preprocess_with_line_map`) place the error in the file
    the user wrote rather than the preprocessed text.
    """
    if isinstance(exc, UnexpectedEOF) or getattr(exc, "line", -1) in (None, -1):
        offset = len(text.rstrip())
    else:
        offset = _offset(text, exc.line, exc.column)

    notes: list[str] = []
    found = find_unsupported_construct(text, offset)
    misplaced = _misplaced(text, offset) if found is None else None
    if found is not None:
        construct, offset, length = found
        message = construct.message
        notes.append(construct.note)
    elif misplaced is not None:
        message, note, offset, length = misplaced
        notes.append(note)
    elif (macro := _MACRO_USE.match(text, offset)) and macro.group(1) in _DIRECTIVES:
        length = len(macro.group())
        message = f"compiler directive {macro.group()} was not processed"
        notes.append("a directive must start a line, also in a macro's text; or is the file not preprocessed?")
    elif macro:
        length = len(macro.group())
        message = f"undefined macro {macro.group()}"
        notes.append(f"define it before this line, or pass it as a define ({macro.group(1)}=...)")
    else:
        word = _IDENT.match(text, offset)
        length = len(word.group()) if word and offset < len(text.rstrip()) else 1
        found_text = f"'{word.group()}'" if word and offset < len(text.rstrip()) else "end of file"
        message = f"unexpected {found_text}"
        expected = _expected(exc, terminals or {})
        if 0 < len(expected) <= _MAX_EXPECTED:
            message += f", expected {_join(expected)}"
        if expected and set(expected) <= _LABELED_KEYWORDS:
            notes.append("a label 'name:' is supported only on begin, fork and assertions")
        if "';'" in expected and found_text != "end of file":
            prev = text[:offset].rstrip()
            line_start = text.rfind("\n", 0, offset) + 1
            if text[line_start:offset].strip() == "" and prev and prev[-1] not in ";,(":
                notes.append(f"is a ';' missing at the end of line {_line_col(text, len(prev))[0]}?")

    line, column = _line_col(text, offset)
    lines = text.split("\n")
    text_line = lines[line - 1] if 0 < line <= len(lines) else None
    file = source_file
    source_line = text_line
    expanded_line = None
    if line_map is not None:
        file, src_line, exact = line_map.lookup(line)
        file = file or source_file
        if source_file and file != source_file:
            notes.append(f"in a file included by {source_file}")
        source_line = _read_line(file, src_line) if file else None
        if not exact or source_line is None:
            expanded_line = text_line
        line = src_line
        if source_line is not None and expanded_line is not None and source_line.rstrip() == (text_line or "").rstrip():
            expanded_line = None
    return VerilogSyntaxError(
        message,
        source_file=file,
        line=line,
        column=column,
        length=length,
        source_line=source_line if source_line is not None else text_line,
        construct=found[0] if found else None,
        expanded_line=expanded_line if source_line is not None else None,
        notes=tuple(notes),
        pos_in_stream=offset,
    )


def _read_line(path: str, line: int) -> str | None:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    return lines[line - 1] if 0 < line <= len(lines) else None
