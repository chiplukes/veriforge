"""``$info`` / ``$warning`` / ``$error`` / ``$fatal`` (IEEE 1800 20.10).

Every engine already implements ``$display`` (with ``$time``) and
``$finish``, so each one lowers a severity task to those: a ``$display``
whose format starts with a marker, the severity letter and ``$time`` (then
``file:line:`` and the user's format), followed by ``$finish`` for
``$fatal``. The scheduler's ``display_output`` is a ``DisplayLog``, which
turns a marked line into the printed ``ERROR: file:line: message`` form and
records ``(time, severity, message)`` -- the uniform "simulation error"
event capture sessions trigger on (see ``trace.CaptureSession``).

Before this, reference and compiled ignored all four tasks and vm printed
``$error``/``$warning``/``$info`` like ``$display`` (no severity) and
ignored ``$fatal``.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable

from veriforge.model.expressions import FunctionCall, Literal, StringLiteral
from veriforge.model.statements import SystemTaskCall

# The task's scope, recorded where display_format substitutes %m.
SCOPE_ATTR = "_vf_scope"
SEVERITIES = {"$info": "INFO", "$warning": "WARNING", "$error": "ERROR", "$fatal": "FATAL"}
_MARK = "\x1e"
# Ends the text of a `$write` (no newline) from engines that emit it as a
# display line (vm/vm-fast): DisplayLog prepends it to the next line.
WRITE_MARK = "\x1c"
_SEP = "\x1f"
_BY_LETTER = {name[0]: name for name in SEVERITIES.values()}


def severity_display(task: SystemTaskCall) -> tuple[SystemTaskCall, bool] | None:
    """For a severity task, ``(equivalent $display, is_fatal)``; else None.
    The caller emits ``$finish`` after the display when *is_fatal*."""
    name = task.task_name.lower()
    severity = SEVERITIES.get(name)
    if severity is None:
        return None
    args = list(task.arguments)
    fatal = name == "$fatal"
    if fatal and args and isinstance(args[0], Literal) and not isinstance(args[0], StringLiteral):
        args = args[1:]  # finish_number (0/1/2): only affects $finish's own report
    loc = task.loc
    where = f"{os.path.basename(loc.file)}:{loc.line}: " if loc is not None and loc.file and loc.line else ""
    if args and isinstance(args[0], StringLiteral):
        fmt, rest = args[0].value, args[1:]
    else:
        fmt, rest = " ".join(["%0d"] * len(args)), args
    scope = str(task.attributes.get(SCOPE_ATTR, "")).replace("%", "%%")
    marked = StringLiteral(value=f"{_MARK}{severity[0]}%0d{_SEP}{scope}{_SEP}{where}{fmt}")
    display = SystemTaskCall(
        task_name="$display", arguments=[marked, FunctionCall(name="$time", arguments=[]), *rest], loc=loc
    )
    return display, fatal


class DisplayLog(list):
    """A scheduler's ``display_output``: plain display lines, except that a
    severity line (``severity_display``) is rewritten to its printed form
    and recorded in ``events`` as ``(time, severity, message)``; each
    listener is called with that tuple."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[int, str, str]] = []
        self.listeners: list[Callable[[int, str, str], None]] = []
        self._line_open = False

    @property
    def line_open(self) -> bool:
        """Whether the last entry is a ``$write`` line still in progress: no
        newline has been printed after its text yet."""
        return self._line_open

    def append(self, text: str) -> None:  # type: ignore[override]
        # A `$write` (WRITE_MARK) is a line in progress: shown as the last
        # entry, and the next text continues it.
        partial = text.endswith(WRITE_MARK)
        if partial:
            text = text[:-1]
            if not text and not self._line_open:
                return  # (`$write("")` opens no line: nothing printed, as on the reference engine)
        if self._line_open:
            text = self[-1] + text
            super().pop()
        self._line_open = partial
        super().append(text if partial else self._take(text))

    def extend(self, texts: Iterable[str]) -> None:  # type: ignore[override]
        for text in texts:
            self.append(text)

    def _take(self, text: str) -> str:
        i = text.find(_MARK)
        if i < 0 or i + 1 >= len(text):
            return text
        severity = _BY_LETTER.get(text[i + 1])
        time_str, sep, rest = text[i + 2 :].partition(_SEP)
        scope, sep2, message = rest.partition(_SEP)
        if severity is None or not sep or not sep2:
            return text
        try:
            time = int(time_str)
        except ValueError:
            return text
        event = (time, severity, message)
        self.events.append(event)
        for listener in list(self.listeners):
            listener(*event)
        # (Icarus' second line, under the message: `       Time: 3  Scope: top.blk`.)
        where = f"\n{' ' * (len(severity) + 2)}Time: {time}  Scope: {scope}" if scope else ""
        return f"{text[:i]}{severity}: {message}{where}"
