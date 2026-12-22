"""Statement executor for the Verilog simulation engine.

Walks the model's Statement tree and mutates simulation state via ExecContext.
Handles blocking/non-blocking assignment semantics, control flow (if, case,
loops), and delay/event controls.

Uses flat if/elif dispatch with ``type(stmt) is X`` for fast exact-type
matching (single pointer compare, no MRO walk).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Generator
from typing import TYPE_CHECKING

from veriforge.model.expressions import (
    AssignmentPattern,
    BitSelect,
    Concatenation,
    FunctionCall,
    Identifier,
    PartSelect,
    RangeSelect,
    StringLiteral,
)
from veriforge.model.statements import (
    BlockingAssign,
    CaseStatement,
    DelayControl,
    DisableStatement,
    EventControl,
    EventTrigger,
    ForeverLoop,
    ForLoop,
    IfStatement,
    NonblockingAssign,
    ParBlock,
    RepeatLoop,
    SensitivityEdge,
    SeqBlock,
    Statement,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
)

from .evaluator import (
    EvalContext,
    ExpressionEvaluator,
    _expr_self_width,
    _expr_signed,
    _value_text,
    _resolve_struct_write_target,
    _write_whole_memory,
)
from .display_format import apply_format, format_value
from .file_io import FileTable
from .strings import STRING_FUNCTIONS
from .severity import severity_display
from . import readmem
from .value import Value

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from veriforge.model.expressions import Expression


class StopExecution(Exception):
    """Raised by $finish to halt simulation."""

    __slots__ = ()


class SuspendExecution(Exception):
    """Raised by delay/event control to suspend the current process.

    The scheduler should catch this, record the suspension reason,
    and resume the process when the condition is met.
    """

    __slots__ = ("delay", "events")

    def __init__(self, *, delay: int | None = None, events: list | None = None) -> None:
        super().__init__()
        self.delay = delay
        self.events = events or []


def _wait_events(condition: Expression) -> list[SensitivityEdge]:
    """Level events on every signal a ``wait`` condition reads."""
    from .scheduler import _collect_reads  # noqa: PLC0415 (scheduler imports this module)

    return [SensitivityEdge("level", Identifier(name)) for name in sorted(_collect_reads(condition))]


class DisableBlock(Exception):
    """Raised by a ``disable`` statement to exit a named block.

    `sv_functions.lower_disable` has already turned most disables of an
    enclosing block or task into flags. One that still gets here is raised in
    its own process only when that process is inside the block
    (`StatementExecutor._request_disable`), and caught by the block. A
    scheduler throws it into each other process inside the block
    (`StatementExecutor.take_disables`).
    """

    __slots__ = ("target",)

    def __init__(self, target: str) -> None:
        super().__init__(f"disable {target}: escaped every block of its process")
        self.target = target


class NbaEntry:
    """A scheduled non-blocking assignment update."""

    __slots__ = ("lhs_name", "value")

    def __init__(self, lhs_name: str, value: Value) -> None:
        self.lhs_name = lhs_name
        self.value = value


class MemNbaEntry:
    """A scheduled non-blocking assignment to a memory element."""

    __slots__ = ("index", "mem_name", "value")

    def __init__(self, mem_name: str, index: int, value: Value) -> None:
        self.mem_name = mem_name
        self.index = index
        self.value = value


class MemRangeNbaEntry:
    """A scheduled non-blocking assignment to a bit range of a memory element.

    e.g. memory[addr][7:0] <= value.  Defers the read-modify-write to
    apply_nba time so multiple byte-lane writes accumulate correctly.
    """

    __slots__ = ("index", "lsb", "mem_name", "msb", "value")

    def __init__(self, mem_name: str, index: int, msb: int, lsb: int, value: Value) -> None:
        self.mem_name = mem_name
        self.index = index
        self.msb = msb
        self.lsb = lsb
        self.value = value


class StructFieldNbaEntry:
    """A scheduled non-blocking assignment to a struct field.

    Defers field insertion to apply_nba time so multiple field writes
    to the same struct don't clobber each other.
    """

    __slots__ = ("base_name", "field_value", "lsb", "msb")

    def __init__(self, base_name: str, msb: int, lsb: int, field_value: Value) -> None:
        self.base_name = base_name
        self.msb = msb
        self.lsb = lsb
        self.field_value = field_value


class StatementExecutor:  # cm:c2f9a1
    """Walk a Statement tree and execute it, mutating an EvalContext.

    Non-blocking assignments are collected into the nba_queue rather
    than applied immediately. The caller (scheduler) applies them
    at the end of the Active region.

    Attributes:
        evaluator:  Expression evaluator instance.
        nba_queue:  List of NbaEntry, populated by non-blocking assigns.
        display_output: List of strings from $display calls.
        time:       Current simulation time (for $time).
        loop_limit: Maximum loop iterations (prevents infinite loops in tests).
    """

    __slots__ = (
        "_blocks",
        "_disables",
        "_dump_ctl",
        "_dump_request",
        "_dump_session",
        "_function_map",
        "_monitor",
        "_monitor_last",
        "_monitor_on",
        "_process_blocks",
        "_strobes",
        "_sync_blocks",
        "_task_map",
        "_vcd_filename",
        "_write_buffer",
        "display_output",
        "evaluator",
        "files",
        "loop_limit",
        "nba_queue",
        "plusargs",
        "readmem_path",
        "time",
    )

    def __init__(
        self,
        evaluator: ExpressionEvaluator | None = None,
        *,
        loop_limit: int = 100_000,
    ) -> None:
        self.evaluator = evaluator or ExpressionEvaluator()
        self.evaluator._executor = self  # back-reference for function calls
        self.nba_queue: list[NbaEntry] = []
        self.display_output: list[str] = []
        self._write_buffer: str = ""
        self.time: int = 0
        self.loop_limit = loop_limit
        self._function_map: dict[str, object] = {}
        self._task_map: dict[str, object] = {}
        self._vcd_filename: str | None = None
        # $dumpvars: the request (trace.DumpRequest) until a scheduler starts
        # it as a trace session (trace.start_dump), then that session.
        self._dump_request: object | None = None
        self._dump_session: object | None = None
        # $dumpoff/$dumpon/$dumpall/$dumpflush/$dumplimit calls, as
        # (task, arg), applied by the scheduler with the request.
        self._dump_ctl: list[tuple[str, int]] = []
        # The postponed region (`postponed`): queued $strobe calls, and the
        # active $monitor with the values it last printed (None: print at the
        # next one, after `$monitor` or `$monitoron`).
        self._strobes: list[tuple[SystemTaskCall, EvalContext]] = []
        self._monitor: tuple[SystemTaskCall, EvalContext] | None = None
        self._monitor_last: tuple[tuple[int, int, int], ...] | None = None
        self._monitor_on = True
        # `+name` arguments for $test$plusargs / $value$plusargs (none by default).
        self.plusargs: list[str] = []
        # $fopen's files (sim/file_io.py).
        self.files = FileTable()
        # `$readmempath`'s directories, searched for a relative readmem file.
        self.readmem_path: list[str] = []
        # Cross-process `disable` (`_request_disable`): the named blocks (and
        # inlined timed tasks) each coroutine started by `process_coroutine`
        # is inside, innermost last, by its scheduler key; the list of the one
        # running now (None outside them); the blocks `execute` is inside; and
        # the (key, block) pairs of the other processes to disable.
        self._process_blocks: dict[object, list[str]] = {}
        self._blocks: list[str] | None = None
        self._sync_blocks: list[str] = []
        self._disables: list[tuple[object, str]] = []

    # cm:4e7d21
    def process_coroutine(
        self, body: Statement, ctx: EvalContext, key: object
    ) -> Generator[SuspendExecution, None, None]:
        """`execute_coroutine` of a process's *body*, as the process *key*
        (any hashable a scheduler names the process by): the named blocks it
        is inside are tracked for `disable` from another process. Throwing
        `DisableBlock` into the returned generator makes the process leave
        that block and run on to its next suspension."""
        stack: list[str] = []
        self._process_blocks[key] = stack
        return self._run_process(self.execute_coroutine(body, ctx), stack, key)

    def _run_process(
        self, gen: Generator[SuspendExecution, None, None], stack: list[str], key: object
    ) -> Generator[SuspendExecution, None, None]:
        exc: DisableBlock | None = None
        try:
            while True:
                outer = self._blocks
                self._blocks = stack
                try:
                    item = gen.throw(exc) if exc is not None else next(gen)
                except StopIteration:
                    return
                finally:
                    self._blocks = outer
                exc = None
                try:
                    yield item
                except DisableBlock as e:
                    exc = e
        finally:
            if self._process_blocks.get(key) is stack:
                del self._process_blocks[key]

    def _request_disable(self, target: str) -> bool:
        """``disable target``: queue every other process inside the block
        *target* (`take_disables`); True if this one is inside it too (the
        caller then raises `DisableBlock`). A block no process is inside is
        a no-op (IEEE 1364 11)."""
        own = self._blocks
        for key, stack in self._process_blocks.items():
            if stack is not own and target in stack:
                self._disables.append((key, target))
        return (own is not None and target in own) or target in self._sync_blocks

    def take_disables(self) -> list[tuple[object, str]]:
        """The (process key, block) pairs queued by ``disable`` statements
        since the last call: the scheduler cancels each process's wait and
        resumes it by throwing ``DisableBlock(block)`` into it, at the current
        time."""
        out = self._disables
        self._disables = []
        return out

    def execute(self, stmt: Statement, ctx: EvalContext) -> None:  # noqa: PLR0911, PLR0912, PLR0915
        """Execute a statement tree, mutating ctx."""
        stype = type(stmt)

        # -- Blocking assignment (most frequent) -------------------
        if stype is BlockingAssign:
            lhs = stmt.lhs
            signal = (
                ctx._signals.get(lhs.name)
                if type(lhs) is Identifier and not lhs.hierarchy and lhs.name not in ctx._memory_names
                else None
            )
            if signal is None:
                if self._copy_whole_memory(lhs, stmt.rhs, ctx, immediate=True):
                    return
                if self._assign_pattern_to_memory(lhs, stmt.rhs, ctx, immediate=True):
                    return
                lhs_w = self._lhs_width(lhs, ctx)
            else:
                lhs_w = signal.width
            rhs_val = self.evaluator.eval(stmt.rhs, ctx, width=lhs_w)
            # eval already received the target width; only a narrower signed
            # result needs a second extension before the assignment.
            if rhs_val.width < lhs_w and _expr_signed(stmt.rhs, ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self._write_target(lhs, rhs_val, ctx, immediate=True)
            return

        # -- Non-blocking assignment -------------------------------
        if stype is NonblockingAssign:
            lhs = stmt.lhs
            signal = (
                ctx._signals.get(lhs.name)
                if type(lhs) is Identifier and not lhs.hierarchy and lhs.name not in ctx._memory_names
                else None
            )
            if signal is None:
                if self._copy_whole_memory(lhs, stmt.rhs, ctx, immediate=False):
                    return
                if self._assign_pattern_to_memory(lhs, stmt.rhs, ctx, immediate=False):
                    return
                lhs_w = self._lhs_width(lhs, ctx)
            else:
                lhs_w = signal.width
            rhs_val = self.evaluator.eval(stmt.rhs, ctx, width=lhs_w)
            if rhs_val.width < lhs_w and _expr_signed(stmt.rhs, ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self._write_target(lhs, rhs_val, ctx, immediate=False)
            return

        # -- Sequential block (begin...end) ------------------------
        if stype is SeqBlock:
            name = stmt.name
            if not name:
                for s in stmt.statements:
                    self.execute(s, ctx)
                return
            self._sync_blocks.append(name)
            try:
                for s in stmt.statements:
                    self.execute(s, ctx)
            except DisableBlock as e:
                if e.target == name:
                    return  # exit this block
                raise
            finally:
                self._sync_blocks.pop()
            return

        # -- Parallel block (fork...join) --------------------------
        if stype is ParBlock:
            try:
                for s in stmt.statements:
                    self.execute(s, ctx)
            except DisableBlock as e:
                if stmt.name and e.target == stmt.name:
                    return
                raise
            return

        # -- If statement ------------------------------------------
        if stype is IfStatement:
            # Reduced the same way `!`/`&&`/`||`/ternary conditions are
            # (Value.reduce_or): a known-1 bit anywhere makes the condition
            # definitely true regardless of unrelated x/z bits elsewhere --
            # only "definitely all-zero" is false and only "no known 1, but
            # some x/z" is genuinely ambiguous. See the identical fix/note
            # on TernaryOp in evaluator.py.
            cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
            if cond.is_defined and cond.val:
                if stmt.then_body:
                    self.execute(stmt.then_body, ctx)
            elif stmt.else_body:
                self.execute(stmt.else_body, ctx)
            return

        # -- Case statement ----------------------------------------
        if stype is CaseStatement:
            body = self._case_branch(stmt, ctx)
            if body is not None:
                self.execute(body, ctx)
            return

        # -- For loop ----------------------------------------------
        if stype is ForLoop:
            self.execute(stmt.init, ctx)
            iterations = 0
            # For signed loop variables (e.g. `int i`), detect underflow
            signed_var_name = None
            if stmt.signed_var:
                lhs = stmt.init.lhs
                if type(lhs) is Identifier:
                    signed_var_name = lhs.name
            while True:
                # Signed underflow check: if MSB set, variable is "negative"
                if signed_var_name is not None:
                    v = ctx.read_signal(signed_var_name)
                    if v.is_defined and v.width > 1 and (v.val >> (v.width - 1)) & 1:
                        break
                # Reduced via reduce_or -- see TernaryOp in evaluator.py.
                cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
                if not (cond.is_defined and cond.val):
                    break
                if stmt.body:
                    self.execute(stmt.body, ctx)
                self.execute(stmt.update, ctx)
                iterations += 1
                if iterations > self.loop_limit:
                    # Debug: show offending loop's init/cond/update
                    loc = getattr(stmt, "loc", None)
                    log.error(
                        "For loop exceeded %d iterations (loc=%s, init=%s, cond=%s, update=%s)",
                        self.loop_limit,
                        loc,
                        stmt.init,
                        stmt.condition,
                        stmt.update,
                    )
                    raise RuntimeError(f"For loop exceeded {self.loop_limit} iterations")
            return

        # -- While loop --------------------------------------------
        if stype is WhileLoop:
            iterations = 0
            while True:
                # Reduced via reduce_or -- see TernaryOp in evaluator.py.
                cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
                if not (cond.is_defined and cond.val):
                    break
                if stmt.body:
                    self.execute(stmt.body, ctx)
                iterations += 1
                if iterations > self.loop_limit:
                    raise RuntimeError(f"While loop exceeded {self.loop_limit} iterations")
            return

        # -- Forever loop ------------------------------------------
        if stype is ForeverLoop:
            iterations = 0
            while True:
                if stmt.body:
                    self.execute(stmt.body, ctx)
                iterations += 1
                if iterations > self.loop_limit:
                    raise RuntimeError(f"Forever loop exceeded {self.loop_limit} iterations")
            # unreachable (loop_limit or SuspendExecution/StopExecution)

        # -- Repeat loop -------------------------------------------
        if stype is RepeatLoop:
            count_val = self.evaluator.eval(stmt.count, ctx)
            if count_val.is_defined:
                count = int(count_val)
                for _ in range(min(count, self.loop_limit)):
                    if stmt.body:
                        self.execute(stmt.body, ctx)
            return

        # -- Delay control (#N) ------------------------------------
        if stype is DelayControl:
            delay_val = self.evaluator.eval(stmt.delay, ctx)
            delay = int(delay_val) if delay_val.is_defined else 0
            raise SuspendExecution(delay=delay)

        # -- Event control (@(...)) --------------------------------
        if stype is EventControl:
            raise SuspendExecution(events=stmt.events)

        # -- Wait statement ----------------------------------------
        if stype is WaitStatement:
            # Reduced the same way `!`/`&&`/`||`/ternary conditions are
            # (Value.reduce_or): a known-1 bit anywhere makes the condition
            # definitely true regardless of unrelated x/z bits elsewhere --
            # only "definitely all-zero" is false and only "no known 1, but
            # some x/z" is genuinely ambiguous. See the identical fix/note
            # on TernaryOp in evaluator.py.
            cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
            if cond.is_defined and cond.val:
                if stmt.body:
                    self.execute(stmt.body, ctx)
            else:
                raise SuspendExecution()
            return

        # -- Disable statement -------------------------------------
        if stype is DisableStatement:
            if self._request_disable(stmt.target):
                raise DisableBlock(stmt.target)
            return

        # -- Event trigger (-> event) ------------------------------
        if stype is EventTrigger:
            current = ctx.read_signal(stmt.event)
            new_val = Value(0 if current.val else 1, width=1)
            ctx.write_signal(stmt.event, new_val)
            return

        # -- System task call --------------------------------------
        if stype is SystemTaskCall:
            self._exec_system_task(stmt, ctx)
            return

        # -- Task enable -------------------------------------------
        if stype is TaskEnable:
            self._exec_task_enable(stmt, ctx)
            return

        raise TypeError(f"Cannot execute statement type: {type(stmt).__name__}")

    # ── Coroutine-based execution (supports suspend/resume) ──────

    def execute_coroutine(  # noqa: PLR0911, PLR0912, PLR0915
        self,
        stmt: Statement,
        ctx: EvalContext,
    ) -> Generator[SuspendExecution, None, None]:
        """Generator-based executor that yields at suspension points.

        Unlike ``execute()`` which raises ``SuspendExecution`` (losing the
        call stack), this generator *yields* it.  The scheduler saves the
        generator and calls ``next()`` to resume exactly where execution
        left off.  Python generators preserve the full call-frame stack
        across yields, so nested control flow (if/case/for/while) works
        without any special bookkeeping.

        Yields:
            ``SuspendExecution`` when execution hits ``#delay`` or ``@(event)``.

        Raises:
            ``StopExecution`` when ``$finish`` is encountered.
        """
        stype = type(stmt)

        # -- Blocking assignment -----------------------------------
        if stype is BlockingAssign:
            if self._copy_whole_memory(stmt.lhs, stmt.rhs, ctx, immediate=True):
                return
            if self._assign_pattern_to_memory(stmt.lhs, stmt.rhs, ctx, immediate=True):
                return
            lhs_w = self._lhs_width(stmt.lhs, ctx)
            rhs_val = self.evaluator.eval(stmt.rhs, ctx, width=lhs_w)
            if rhs_val.width < lhs_w and _expr_signed(stmt.rhs, ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self._write_target(stmt.lhs, rhs_val, ctx, immediate=True)
            return

        # -- Non-blocking assignment -------------------------------
        if stype is NonblockingAssign:
            if self._copy_whole_memory(stmt.lhs, stmt.rhs, ctx, immediate=False):
                return
            if self._assign_pattern_to_memory(stmt.lhs, stmt.rhs, ctx, immediate=False):
                return
            lhs_w = self._lhs_width(stmt.lhs, ctx)
            rhs_val = self.evaluator.eval(stmt.rhs, ctx, width=lhs_w)
            if rhs_val.width < lhs_w and _expr_signed(stmt.rhs, ctx):
                rhs_val = rhs_val.sign_extend(lhs_w)
            self._write_target(stmt.lhs, rhs_val, ctx, immediate=False)
            return

        # -- Sequential block (begin...end) ------------------------
        if stype is SeqBlock:
            name = stmt.name
            stack = self._blocks if name else None
            if stack is not None:
                stack.append(name)
            try:
                for s in stmt.statements:
                    yield from self.execute_coroutine(s, ctx)
            except DisableBlock as e:
                if name and e.target == name:
                    return
                raise
            finally:
                if stack is not None:
                    stack.pop()
            return

        # -- Parallel block (fork...join) --------------------------
        if stype is ParBlock:
            try:
                for s in stmt.statements:
                    yield from self.execute_coroutine(s, ctx)
            except DisableBlock as e:
                if stmt.name and e.target == stmt.name:
                    return
                raise
            return

        # -- If statement ------------------------------------------
        if stype is IfStatement:
            # Reduced the same way `!`/`&&`/`||`/ternary conditions are
            # (Value.reduce_or): a known-1 bit anywhere makes the condition
            # definitely true regardless of unrelated x/z bits elsewhere --
            # only "definitely all-zero" is false and only "no known 1, but
            # some x/z" is genuinely ambiguous. See the identical fix/note
            # on TernaryOp in evaluator.py.
            cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
            if cond.is_defined and cond.val:
                if stmt.then_body:
                    yield from self.execute_coroutine(stmt.then_body, ctx)
            elif stmt.else_body:
                yield from self.execute_coroutine(stmt.else_body, ctx)
            return

        # -- Case statement ----------------------------------------
        if stype is CaseStatement:
            body = self._case_branch(stmt, ctx)
            if body is not None:
                yield from self.execute_coroutine(body, ctx)
            return

        # -- For loop ----------------------------------------------
        if stype is ForLoop:
            yield from self.execute_coroutine(stmt.init, ctx)
            iterations = 0
            signed_var_name = None
            if stmt.signed_var:
                lhs = stmt.init.lhs
                if type(lhs) is Identifier:
                    signed_var_name = lhs.name
            while True:
                if signed_var_name is not None:
                    v = ctx.read_signal(signed_var_name)
                    if v.is_defined and v.width > 1 and (v.val >> (v.width - 1)) & 1:
                        break
                # Reduced via reduce_or -- see TernaryOp in evaluator.py.
                cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
                if not (cond.is_defined and cond.val):
                    break
                if stmt.body:
                    yield from self.execute_coroutine(stmt.body, ctx)
                yield from self.execute_coroutine(stmt.update, ctx)
                iterations += 1
                if iterations > self.loop_limit:
                    raise RuntimeError(f"For loop exceeded {self.loop_limit} iterations")
            return

        # -- While loop --------------------------------------------
        if stype is WhileLoop:
            iterations = 0
            while True:
                # Reduced via reduce_or -- see TernaryOp in evaluator.py.
                cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
                if not (cond.is_defined and cond.val):
                    break
                if stmt.body:
                    yield from self.execute_coroutine(stmt.body, ctx)
                iterations += 1
                if iterations > self.loop_limit:
                    raise RuntimeError(f"While loop exceeded {self.loop_limit} iterations")
            return

        # -- Forever loop ------------------------------------------
        if stype is ForeverLoop:
            iterations = 0
            while True:
                if stmt.body:
                    yield from self.execute_coroutine(stmt.body, ctx)
                iterations += 1
                if iterations > self.loop_limit:
                    raise RuntimeError(f"Forever loop exceeded {self.loop_limit} iterations")

        # -- Repeat loop -------------------------------------------
        if stype is RepeatLoop:
            count_val = self.evaluator.eval(stmt.count, ctx)
            if count_val.is_defined:
                count = int(count_val)
                for _ in range(min(count, self.loop_limit)):
                    if stmt.body:
                        yield from self.execute_coroutine(stmt.body, ctx)
            return

        # -- Delay control (#N) ------------------------------------
        if stype is DelayControl:
            delay_val = self.evaluator.eval(stmt.delay, ctx)
            delay = int(delay_val) if delay_val.is_defined else 0
            yield SuspendExecution(delay=delay)
            if stmt.body:
                yield from self.execute_coroutine(stmt.body, ctx)
            return

        # -- Event control (@(...)) --------------------------------
        if stype is EventControl:
            yield SuspendExecution(events=stmt.events)
            if stmt.body:
                yield from self.execute_coroutine(stmt.body, ctx)
            return

        # -- Wait statement ----------------------------------------
        if stype is WaitStatement:
            # Reduced the same way `!`/`&&`/`||`/ternary conditions are
            # (Value.reduce_or): a known-1 bit anywhere makes the condition
            # definitely true regardless of unrelated x/z bits elsewhere --
            # only "definitely all-zero" is false and only "no known 1, but
            # some x/z" is genuinely ambiguous. See the identical fix/note
            # on TernaryOp in evaluator.py.
            # A false condition waits for any change to a signal it reads,
            # then checks again (it used to suspend with nothing to wake it,
            # so the process never resumed).
            events: list | None = None
            while True:
                cond = self.evaluator.eval(stmt.condition, ctx, _expr_self_width(stmt.condition, ctx)).reduce_or()
                if cond.is_defined and cond.val:
                    break
                if events is None:
                    events = _wait_events(stmt.condition)
                # (No signals read: never true; a bare suspend is never resumed.)
                yield SuspendExecution(events=events)
            if stmt.body:
                yield from self.execute_coroutine(stmt.body, ctx)
            return

        # -- Disable statement -------------------------------------
        if stype is DisableStatement:
            if self._request_disable(stmt.target):
                raise DisableBlock(stmt.target)
            return

        # -- Event trigger (-> event) ------------------------------
        if stype is EventTrigger:
            current = ctx.read_signal(stmt.event)
            new_val = Value(0 if current.val else 1, width=1)
            ctx.write_signal(stmt.event, new_val)
            return

        # -- System task call --------------------------------------
        if stype is SystemTaskCall:
            self._exec_system_task(stmt, ctx)
            return

        # -- Task enable -------------------------------------------
        if stype is TaskEnable:
            self._exec_task_enable(stmt, ctx)
            return

        raise TypeError(f"Cannot execute statement type: {type(stmt).__name__}")

    def apply_nba(self, ctx: EvalContext) -> set[str]:
        """Apply all non-blocking assignment updates.

        Returns the set of signal names that actually changed (empty set
        means nothing changed).
        """
        changed: set[str] = set()
        for entry in self.nba_queue:
            if type(entry) is MemNbaEntry:
                mem_data, _ew = ctx._memories.get(entry.mem_name, (None, 0))
                if mem_data is not None and 0 <= entry.index < len(mem_data):
                    old = mem_data[entry.index]
                    if old.val != entry.value.val or old.mask != entry.value.mask:
                        mem_data[entry.index] = entry.value
                        changed.add(entry.mem_name)
                continue
            if type(entry) is MemRangeNbaEntry:
                mem_data, _ew = ctx._memories.get(entry.mem_name, (None, 0))
                if mem_data is not None and 0 <= entry.index < len(mem_data):
                    old = mem_data[entry.index]
                    updated = old.set_range(entry.msb, entry.lsb, entry.value)
                    if updated.val != old.val or updated.mask != old.mask:
                        mem_data[entry.index] = updated
                        changed.add(entry.mem_name)
                continue
            if type(entry) is StructFieldNbaEntry:
                base_val = ctx._signals.get(entry.base_name)
                if base_val is not None:
                    updated = base_val.set_range(entry.msb, entry.lsb, entry.field_value)
                    if updated.val != base_val.val or updated.mask != base_val.mask:
                        ctx._signals[entry.base_name] = updated
                        changed.add(entry.base_name)
                continue
            old = ctx.read_signal(entry.lhs_name)
            if old.val != entry.value.val or old.mask != entry.value.mask:
                ctx._signals[entry.lhs_name] = entry.value
                changed.add(entry.lhs_name)
        self.nba_queue.clear()
        return changed

    @staticmethod
    def _identifier_name(expr: Identifier) -> str:
        """Return a fully qualified identifier name."""
        if expr.hierarchy:
            return ".".join(expr.hierarchy) + "." + expr.name
        return expr.name

    def _copy_whole_memory(self, lhs: Expression, rhs: Expression, ctx: EvalContext, *, immediate: bool) -> bool:
        """Handle plain whole-memory identifier copies."""
        if type(lhs) is not Identifier or type(rhs) is not Identifier:
            return False
        lhs_name = self._identifier_name(lhs)
        rhs_name = self._identifier_name(rhs)
        if lhs_name not in ctx._memory_names or rhs_name not in ctx._memory_names:
            return False
        lhs_mem = ctx._memories.get(lhs_name)
        rhs_mem = ctx._memories.get(rhs_name)
        if lhs_mem is None or rhs_mem is None:
            return False
        lhs_data, lhs_elem_w = lhs_mem
        rhs_data, rhs_elem_w = rhs_mem
        if lhs_elem_w != rhs_elem_w or len(lhs_data) != len(rhs_data):
            return False
        copied = [val.resize(lhs_elem_w) if val.width != lhs_elem_w else val for val in rhs_data]
        if immediate:
            for idx, val in enumerate(copied):
                lhs_data[idx] = val
            if ctx._originals is not None and lhs_name not in ctx._originals:
                ctx._originals[lhs_name] = Value(0)
            return True
        for idx, val in enumerate(copied):
            self.nba_queue.append(MemNbaEntry(lhs_name, idx, val))
        return True

    def _assign_pattern_to_memory(self, lhs: Expression, rhs: Expression, ctx: EvalContext, *, immediate: bool) -> bool:
        """Handle `arr = '{a, b, ...};` (positional assignment pattern) against
        a whole memory-backed LHS.

        Per IEEE 1800-2017 SS10.9.1, an unkeyed assignment pattern's k-th item
        assigns the array's k-th element in *declaration order* -- which is
        exactly the same index order `arr[k]` indexing already uses
        elsewhere in this file (list index k IS Verilog index k, for either
        an ascending- or descending-declared array). This must be done by
        writing each pattern item directly to `data[k]`, NOT by evaluating
        the whole pattern as one flat concatenated bit vector (the way
        `Concatenation`/`_write_whole_memory` do) and then unflattening it:
        that packed-array convention (highest list index = the flattened
        value's MSB-most slice) is only correct for a genuine 2-D PACKED
        array reinterpreted as a bit vector -- it silently reverses element
        order for a plain UNPACKED array, whose "index" has no bit-position
        meaning at all. Confirmed wrong against the real `ibex_alu` RTL:
        `imd_val_d_o = '{operand_a_i, 32'h0};` (a 2-element unpacked array)
        previously wrote operand_a_i to index 1 and 0 to index 0 -- exactly
        reversed from the LRM-correct index-0/index-1 assignment.
        """
        if type(lhs) is not Identifier or type(rhs) is not AssignmentPattern:
            return False
        if rhs.named_pairs or not rhs.positional:
            return False
        lhs_name = self._identifier_name(lhs)
        if lhs_name not in ctx._memory_names:
            return False
        mem = ctx._memories.get(lhs_name)
        if mem is None:
            return False
        data, elem_width = mem
        depth = len(data)
        if len(rhs.positional) != depth:
            return False
        values = [self.evaluator.eval(part, ctx, width=elem_width) for part in rhs.positional]
        values = [val.resize(elem_width) if val.width != elem_width else val for val in values]
        if immediate:
            for idx, val in enumerate(values):
                data[idx] = val
            if ctx._originals is not None and lhs_name not in ctx._originals:
                ctx._originals[lhs_name] = Value(0)
            return True
        for idx, val in enumerate(values):
            self.nba_queue.append(MemNbaEntry(lhs_name, idx, val))
        return True

    def _write_target(self, lhs: Expression, value: Value, ctx: EvalContext, *, immediate: bool) -> None:  # noqa: PLR0912, PLR0915
        """Write to an assignment target (identifier, bit select, range select, concatenation)."""
        ltype = type(lhs)

        if ltype is Identifier:
            name = lhs.name
            # Hierarchical identifier: reconstruct full dotted name
            if lhs.hierarchy:
                name = ".".join(lhs.hierarchy) + "." + name
            # Inline read_signal for speed — this is the hottest path.
            current = ctx._signals.get(name)
            if current is None:
                struct_target = _resolve_struct_write_target(name, ctx)
                if struct_target is not None:
                    base_name, base_index, msb, lsb, base_val = struct_target
                    width = msb - lsb + 1
                    fval = value.resize(width) if value.width != width else value
                    if immediate:
                        updated = base_val.set_range(msb, lsb, fval)
                        if base_index is None:
                            ctx.write_signal(base_name, updated)
                        else:
                            mem_data, _elem_w = ctx._memories.get(base_name, (None, 0))
                            if mem_data is not None and 0 <= base_index < len(mem_data):
                                mem_data[base_index] = updated
                                if ctx._originals is not None and base_name not in ctx._originals:
                                    ctx._originals[base_name] = Value(0)
                    else:
                        if base_index is None:
                            self.nba_queue.append(StructFieldNbaEntry(base_name, msb, lsb, fval))
                        else:
                            self.nba_queue.append(MemRangeNbaEntry(base_name, base_index, msb, lsb, fval))
                    return
                # Name contains '[' — looks like a memory-element struct-field
                # access (e.g. "mem[addr].data") whose index resolved to X.
                # Don't create a spurious ctx._signals entry; drop silently.
                if "[" in name:
                    return
                # Whole-array (memory-backed) LHS, e.g. `arr <= cond ? a : b;`
                # (any RHS more complex than a bare memory-to-memory
                # Identifier copy -- that simpler case is already handled
                # by `_copy_whole_memory`'s own per-element `MemNbaEntry`
                # queueing, called by this method's own caller before
                # falling through to here). The IMMEDIATE branch below
                # already correctly splits `value` via `ctx.write_signal`
                # -> `_write_whole_memory`; the NBA branch previously had
                # no equivalent -- it queued a generic `NbaEntry`, applied
                # later via a *plain* `ctx._signals[name] = value` (see
                # `apply_nba`), which silently bypassed `ctx._memories`
                # entirely, leaving the memory's OWN per-element storage
                # (what every other reader -- `mem[i]`, this same
                # Identifier's next read, etc. -- actually consults)
                # completely untouched. Confirmed wrong against a real
                # design: `m_axis_tdata <= bypass ? s_axis_tdata :
                # merged_tdata_wide;` (a whole-array registered ternary)
                # read back as index 0's value broadcast to every lane.
                if name in ctx._memory_names:
                    mem = ctx._memories.get(name)
                    if mem is not None:
                        _mem_data, elem_width = mem
                        depth = len(_mem_data)
                        full_width = depth * elem_width
                        fval = value.resize(full_width) if value.width != full_width else value
                        if immediate:
                            if _write_whole_memory(ctx, name, fval):
                                if ctx._originals is not None and name not in ctx._originals:
                                    ctx._originals[name] = Value(0)
                        else:
                            for k in range(depth):
                                lsb = k * elem_width
                                msb = lsb + elem_width - 1
                                self.nba_queue.append(MemNbaEntry(name, k, fval[msb:lsb]))
                        return
                current = Value.x(value.width)
            if current.width != value.width:
                value = value.resize(current.width)
            if immediate:
                ctx.write_signal(name, value)
            else:
                self.nba_queue.append(NbaEntry(name, value))
            return

        if ltype is BitSelect:
            if type(lhs.target) is Identifier:
                name = lhs.target.name
                if lhs.target.hierarchy:
                    name = ".".join(lhs.target.hierarchy) + "." + name
                struct_target = _resolve_struct_write_target(name, ctx)
                if struct_target is not None:
                    idx_val = self.evaluator.eval(lhs.index, ctx)
                    if idx_val.is_defined:
                        base_name, base_index, _field_msb, field_lsb, base_val = struct_target
                        idx_int = int(idx_val) - ctx._signal_bases.get(name, 0)
                        abs_idx = field_lsb + idx_int
                        bit_val = Value.raw(value.val & 1, 1, value.mask & 1)
                        if immediate:
                            updated = base_val.set_range(abs_idx, abs_idx, bit_val)
                            if base_index is None:
                                ctx.write_signal(base_name, updated)
                            else:
                                mem_data, _elem_w = ctx._memories.get(base_name, (None, 0))
                                if mem_data is not None and 0 <= base_index < len(mem_data):
                                    mem_data[base_index] = updated
                                    if ctx._originals is not None and base_name not in ctx._originals:
                                        ctx._originals[base_name] = Value(0)
                        else:
                            if base_index is None:
                                self.nba_queue.append(StructFieldNbaEntry(base_name, abs_idx, abs_idx, bit_val))
                            else:
                                self.nba_queue.append(
                                    MemRangeNbaEntry(base_name, base_index, abs_idx, abs_idx, bit_val)
                                )
                    return
                idx_val = self.evaluator.eval(lhs.index, ctx)
                # Memory element write: mem[addr] = value
                if name in ctx._memory_names:
                    if idx_val.is_defined:
                        mem_data, elem_w = ctx._memories[name]
                        idx = int(idx_val)
                        if 0 <= idx < len(mem_data):
                            wval = value.resize(elem_w) if value.width != elem_w else value
                            if immediate:
                                mem_data[idx] = wval
                                # Flag memory as dirty so combo blocks re-trigger
                                if ctx._originals is not None and name not in ctx._originals:
                                    ctx._originals[name] = Value(0)
                            else:
                                self.nba_queue.append(MemNbaEntry(name, idx, wval))
                    return
                if idx_val.is_defined:
                    current = ctx.read_signal(name)
                    idx_int = int(idx_val)
                    # Adjust for non-zero base offset
                    idx_int -= ctx._signal_bases.get(name, 0)
                    if idx_int < 0 or idx_int >= current.width:
                        log.debug(
                            "Bit-select %s[%d] out of range (width=%d), skipping",
                            name,
                            idx_int,
                            current.width,
                        )
                        return
                    if immediate:
                        updated = current.set_bit(idx_int, value.val & 1, value.mask & 1)
                        ctx.write_signal(name, updated)
                    else:
                        bit_val = Value.raw(value.val & 1, 1, value.mask & 1)
                        self.nba_queue.append(StructFieldNbaEntry(name, idx_int, idx_int, bit_val))
            if type(lhs.target) is BitSelect and type(lhs.target.target) is Identifier:
                name = lhs.target.target.name
                if lhs.target.target.hierarchy:
                    name = ".".join(lhs.target.target.hierarchy) + "." + name
                if name in ctx._memory_names:
                    outer_idx_val = self.evaluator.eval(lhs.target.index, ctx)
                    inner_idx_val = self.evaluator.eval(lhs.index, ctx)
                    if outer_idx_val.is_defined and inner_idx_val.is_defined:
                        mem_data, elem_w = ctx._memories[name]
                        outer_idx = int(outer_idx_val)
                        inner_idx = int(inner_idx_val) - ctx._memory_bases.get(name, 0)
                        if 0 <= outer_idx < len(mem_data) and 0 <= inner_idx < elem_w:
                            bit_val = Value.raw(value.val & 1, 1, value.mask & 1)
                            if immediate:
                                mem_data[outer_idx] = mem_data[outer_idx].set_bit(inner_idx, bit_val.val, bit_val.mask)
                                if ctx._originals is not None and name not in ctx._originals:
                                    ctx._originals[name] = Value(0)
                            else:
                                self.nba_queue.append(MemRangeNbaEntry(name, outer_idx, inner_idx, inner_idx, bit_val))
            return

        if ltype is RangeSelect:
            if type(lhs.target) is BitSelect and type(lhs.target.target) is Identifier:
                # Memory element partial write: memory[addr][msb:lsb] <= value
                name = lhs.target.target.name
                if lhs.target.target.hierarchy:
                    name = ".".join(lhs.target.target.hierarchy) + "." + name
                if name in ctx._memory_names:
                    idx_val = self.evaluator.eval(lhs.target.index, ctx)
                    msb_val = self.evaluator.eval(lhs.msb, ctx)
                    lsb_val = self.evaluator.eval(lhs.lsb, ctx)
                    if idx_val.is_defined and msb_val.is_defined and lsb_val.is_defined:
                        idx = int(idx_val)
                        mem_data, elem_w = ctx._memories[name]
                        if 0 <= idx < len(mem_data):
                            base = ctx._memory_bases.get(name, 0)
                            msb_i, lsb_i = (
                                self._select_base_value(lhs.msb, msb_val, ctx) - base,
                                self._select_base_value(lhs.lsb, lsb_val, ctx) - base,
                            )
                            rng_w = msb_i - lsb_i + 1
                            wval = value.resize(rng_w) if value.width != rng_w else value
                            if immediate:
                                updated = mem_data[idx].set_range(msb_i, lsb_i, wval)
                                mem_data[idx] = updated
                                if ctx._originals is not None and name not in ctx._originals:
                                    ctx._originals[name] = Value(0)
                            else:
                                self.nba_queue.append(MemRangeNbaEntry(name, idx, msb_i, lsb_i, wval))
                    return
            if type(lhs.target) is Identifier:
                name = lhs.target.name
                if lhs.target.hierarchy:
                    name = ".".join(lhs.target.hierarchy) + "." + name
                struct_target = _resolve_struct_write_target(name, ctx)
                msb_val = self.evaluator.eval(lhs.msb, ctx)
                lsb_val = self.evaluator.eval(lhs.lsb, ctx)
                if struct_target is not None:
                    if msb_val.is_defined and lsb_val.is_defined:
                        base_name, base_index, _field_msb, field_lsb, base_val = struct_target
                        select_base = ctx._signal_bases.get(name, 0)
                        m = field_lsb + (self._select_base_value(lhs.msb, msb_val, ctx) - select_base)
                        l = field_lsb + (self._select_base_value(lhs.lsb, lsb_val, ctx) - select_base)
                        wval = value.resize(m - l + 1) if value.width != (m - l + 1) else value
                        if immediate:
                            updated = base_val.set_range(m, l, wval)
                            if base_index is None:
                                ctx.write_signal(base_name, updated)
                            else:
                                mem_data, _elem_w = ctx._memories.get(base_name, (None, 0))
                                if mem_data is not None and 0 <= base_index < len(mem_data):
                                    mem_data[base_index] = updated
                                    if ctx._originals is not None and base_name not in ctx._originals:
                                        ctx._originals[base_name] = Value(0)
                        else:
                            if base_index is None:
                                self.nba_queue.append(StructFieldNbaEntry(base_name, m, l, wval))
                            else:
                                self.nba_queue.append(MemRangeNbaEntry(base_name, base_index, m, l, wval))
                    return
                # (An unresolved struct-memory access, `mem[x].f[3:0]`: dropped.
                # A generate-loop signal has a `[` too -- `gen[0].c.q[63:40]`
                # used to be dropped as well, leaving the port x on reference.)
                if "[" in name and name not in ctx._signals:
                    return
                if msb_val.is_defined and lsb_val.is_defined:
                    m, l = (
                        self._select_base_value(lhs.msb, msb_val, ctx),
                        self._select_base_value(lhs.lsb, lsb_val, ctx),
                    )
                    # Adjust for non-zero base offset
                    base = ctx._signal_bases.get(name, 0)
                    m -= base
                    l -= base
                    if immediate:
                        current = ctx.read_signal(name)
                        updated = current.set_range(m, l, value)
                        ctx.write_signal(name, updated)
                    else:
                        self.nba_queue.append(StructFieldNbaEntry(name, m, l, value))
            return

        if ltype is PartSelect:
            if type(lhs.target) is BitSelect and type(lhs.target.target) is Identifier:
                name = lhs.target.target.name
                if lhs.target.target.hierarchy:
                    name = ".".join(lhs.target.target.hierarchy) + "." + name
                if name in ctx._memory_names:
                    idx_val = self.evaluator.eval(lhs.target.index, ctx)
                    base_val = self.evaluator.eval(lhs.base, ctx)
                    width_val = self.evaluator.eval(lhs.width, ctx)
                    if idx_val.is_defined and base_val.is_defined and width_val.is_defined:
                        idx = int(idx_val)
                        mem_data, _elem_w = ctx._memories[name]
                        if 0 <= idx < len(mem_data):
                            base_i = self._select_base_value(lhs.base, base_val, ctx) - ctx._memory_bases.get(name, 0)
                            width_i = int(width_val)
                            if lhs.direction == "+:":
                                msb_i = base_i + width_i - 1
                                lsb_i = base_i
                            else:
                                msb_i = base_i
                                lsb_i = base_i - width_i + 1
                            wval = value.resize(width_i) if value.width != width_i else value
                            if immediate:
                                mem_data[idx] = mem_data[idx].set_range(msb_i, lsb_i, wval)
                                if ctx._originals is not None and name not in ctx._originals:
                                    ctx._originals[name] = Value(0)
                            else:
                                self.nba_queue.append(MemRangeNbaEntry(name, idx, msb_i, lsb_i, wval))
                    return
            if type(lhs.target) is Identifier:
                name = lhs.target.name
                if lhs.target.hierarchy:
                    name = ".".join(lhs.target.hierarchy) + "." + name
                struct_target = _resolve_struct_write_target(name, ctx)
                base_val = self.evaluator.eval(lhs.base, ctx)
                width_val = self.evaluator.eval(lhs.width, ctx)
                if struct_target is not None:
                    if base_val.is_defined and width_val.is_defined:
                        base_name, base_index, _field_msb, field_lsb, base_storage_val = struct_target
                        base_i = self._select_base_value(lhs.base, base_val, ctx) - ctx._signal_bases.get(name, 0)
                        width_i = int(width_val)
                        if lhs.direction == "+:":
                            msb_i = base_i + width_i - 1
                            lsb_i = base_i
                        else:
                            msb_i = base_i
                            lsb_i = base_i - width_i + 1
                        abs_m = field_lsb + msb_i
                        abs_l = field_lsb + lsb_i
                        wval = value.resize(width_i) if value.width != width_i else value
                        if immediate:
                            updated = base_storage_val.set_range(abs_m, abs_l, wval)
                            if base_index is None:
                                ctx.write_signal(base_name, updated)
                            else:
                                mem_data, _elem_w = ctx._memories.get(base_name, (None, 0))
                                if mem_data is not None and 0 <= base_index < len(mem_data):
                                    mem_data[base_index] = updated
                                    if ctx._originals is not None and base_name not in ctx._originals:
                                        ctx._originals[base_name] = Value(0)
                        else:
                            if base_index is None:
                                self.nba_queue.append(StructFieldNbaEntry(base_name, abs_m, abs_l, wval))
                            else:
                                self.nba_queue.append(MemRangeNbaEntry(base_name, base_index, abs_m, abs_l, wval))
                    return
                if "[" in name and name not in ctx._signals:  # (see the RangeSelect case)
                    return
                if base_val.is_defined and width_val.is_defined:
                    base_i = self._select_base_value(lhs.base, base_val, ctx)
                    width_i = int(width_val)
                    sig_base = ctx._signal_bases.get(name, 0)
                    base_i -= sig_base
                    if lhs.direction == "+:":
                        msb_i = base_i + width_i - 1
                        lsb_i = base_i
                    else:
                        msb_i = base_i
                        lsb_i = base_i - width_i + 1
                    wval = value.resize(width_i) if value.width != width_i else value
                    if immediate:
                        current = ctx.read_signal(name)
                        updated = current.set_range(msb_i, lsb_i, wval)
                        ctx.write_signal(name, updated)
                    else:
                        self.nba_queue.append(StructFieldNbaEntry(name, msb_i, lsb_i, wval))
            return

        if ltype is Concatenation:
            # Parts are written from the rightmost (lowest bits) on, as Icarus and the other engines do: where two
            # parts overlap (`{d[k+:16], d[23:0]}` with a small k) the left one wins.
            slices: list[tuple[Expression, Value]] = []
            bit_pos = 0
            for part in reversed(lhs.parts):
                w = self._lhs_width(part, ctx)
                slices.append((part, value[bit_pos + w - 1 : bit_pos]))
                bit_pos += w
            if immediate:
                for part, part_val in slices:
                    self._write_target(part, part_val, ctx, immediate=True)
            else:
                # NBA concat: apply all parts sequentially to build final values,
                # then enqueue one NbaEntry per target signal so later parts
                # don't clobber earlier parts that target the same signal.
                # Accumulate changes per signal name.
                pending: dict[str, Value] = {}
                for part, part_val in slices:
                    self._concat_nba_accumulate(part, part_val, ctx, pending)
                for sig_name, sig_val in pending.items():
                    self.nba_queue.append(NbaEntry(sig_name, sig_val))
            return

    def _lhs_width(self, expr: Expression, ctx: EvalContext) -> int:
        """Estimate the width of an LHS target expression."""
        etype = type(expr)
        if etype is Identifier:
            name = expr.name
            if expr.hierarchy:
                name = ".".join(expr.hierarchy) + "." + name
            sig = ctx.read_signal(name)
            return sig.width
        if etype is BitSelect:
            if type(expr.target) is Identifier:
                name = expr.target.name
                if expr.target.hierarchy:
                    name = ".".join(expr.target.hierarchy) + "." + name
                if name in ctx._memory_names:
                    _mem_data, elem_w = ctx._memories[name]
                    return elem_w
            return 1
        if etype is RangeSelect:
            msb = self.evaluator.eval(expr.msb, ctx)
            lsb = self.evaluator.eval(expr.lsb, ctx)
            if msb.is_defined and lsb.is_defined:
                return int(msb) - int(lsb) + 1
        if etype is PartSelect:
            width = self.evaluator.eval(expr.width, ctx)
            if width.is_defined:
                return int(width)
        if etype is Concatenation:
            return sum(self._lhs_width(p, ctx) for p in expr.parts)
        return 1

    def _concat_nba_accumulate(
        self, part: Expression, part_val: Value, ctx: EvalContext, pending: dict[str, Value]
    ) -> None:
        """Accumulate a concat-part NBA into the pending dict (one entry per signal)."""
        ptype = type(part)
        if ptype is Identifier:
            name = part.name
            if part.hierarchy:
                name = ".".join(part.hierarchy) + "." + name
            if _resolve_struct_write_target(name, ctx) is not None:
                self._write_target(part, part_val, ctx, immediate=False)
                return
            # Whole-array (memory-backed) concat member, e.g.
            # `{tuser, tlast, arr} <= wide_in;` with `arr` a 2-D packed
            # array -- found via a follow-up audit for the same "NBA path
            # never got whole-memory awareness" gap fixed in `_write_target`
            # (see the comment there). `pending` is keyed by scalar
            # name->Value and applied later via a plain `ctx._signals[name]
            # = value` (see `apply_nba`) -- for a memory name that creates
            # a SCALAR shadow entry in `ctx._signals` that happens to read
            # back correctly for a WHOLE-array read (which checks
            # `ctx._signals` first) but leaves the memory's OWN per-element
            # storage (what `arr[i]` actually reads) completely untouched
            # -- confirmed wrong: after this NBA, `arr` read back correct,
            # but `arr[0]`..`arr[3]` were all still X. Split into
            # per-element `MemNbaEntry`s directly (bypassing `pending`,
            # which has no per-element representation) instead.
            if name in ctx._memory_names:
                mem = ctx._memories.get(name)
                if mem is not None:
                    _mem_data, elem_width = mem
                    depth = len(_mem_data)
                    full_width = depth * elem_width
                    fval = part_val.resize(full_width) if part_val.width != full_width else part_val
                    for k in range(depth):
                        lsb = k * elem_width
                        msb = lsb + elem_width - 1
                        self.nba_queue.append(MemNbaEntry(name, k, fval[msb:lsb]))
                return
            wval = (
                part_val.resize(ctx.read_signal(name).width)
                if part_val.width != ctx.read_signal(name).width
                else part_val
            )
            pending[name] = wval
            return
        if ptype is BitSelect and type(part.target) is Identifier:
            name = part.target.name
            if part.target.hierarchy:
                name = ".".join(part.target.hierarchy) + "." + name
            if _resolve_struct_write_target(name, ctx) is not None or name in ctx._memory_names:
                # (A memory word, `{b, mem[1], a} <= v`, is its own NBA: taken
                # for a bit of a signal `mem`, it was never written. lh_memcat3.)
                self._write_target(part, part_val, ctx, immediate=False)
                return
            idx_val = self.evaluator.eval(part.index, ctx)
            if idx_val.is_defined:
                current = pending.get(name)
                if current is None:
                    current = ctx.read_signal(name)
                pending[name] = current.set_bit(int(idx_val), part_val.val & 1, part_val.mask & 1)
            return
        if ptype is RangeSelect and type(part.target) is Identifier:
            name = part.target.name
            if part.target.hierarchy:
                name = ".".join(part.target.hierarchy) + "." + name
            if _resolve_struct_write_target(name, ctx) is not None:
                self._write_target(part, part_val, ctx, immediate=False)
                return
            msb_val = self.evaluator.eval(part.msb, ctx)
            lsb_val = self.evaluator.eval(part.lsb, ctx)
            if msb_val.is_defined and lsb_val.is_defined:
                current = pending.get(name)
                if current is None:
                    current = ctx.read_signal(name)
                pending[name] = current.set_range(int(msb_val), int(lsb_val), part_val)
            return
        if ptype is PartSelect and type(part.target) is Identifier:
            # `x[b +: w]` joins `pending` too: as its own NBA (the fallback below) it was clobbered by the whole
            # value another part of the same signal queued, so `{d[k+:704], d[63:0]} <= v` kept only `d[63:0]`.
            name = self._identifier_name(part.target)
            if (
                _resolve_struct_write_target(name, ctx) is None
                and name not in ctx._memory_names
                and name in ctx._signals
            ):
                base_val = self.evaluator.eval(part.base, ctx)
                width_val = self.evaluator.eval(part.width, ctx)
                if base_val.is_defined and width_val.is_defined:  # (as `_write_target`'s PartSelect case)
                    base_i = self._select_base_value(part.base, base_val, ctx) - ctx._signal_bases.get(name, 0)
                    width_i = int(width_val)
                    lsb_i = base_i if part.direction == "+:" else base_i - width_i + 1
                    current = pending.get(name)
                    if current is None:
                        current = ctx.read_signal(name)
                    wval = part_val.resize(width_i) if part_val.width != width_i else part_val
                    pending[name] = current.set_range(lsb_i + width_i - 1, lsb_i, wval)
                return
        # Fallback: delegate to _write_target as NBA
        self._write_target(part, part_val, ctx, immediate=False)

    def _case_branch(self, stmt: CaseStatement, ctx: EvalContext) -> Statement | None:
        """The body a case statement runs: the first matching item's, else
        the default's. (The default used to be taken where it stood, so an
        item after it was never tried.)"""
        sel = self.evaluator.eval(stmt.expression, ctx)
        default = None
        for item in stmt.items:
            if item.is_default:
                default = item
                continue
            for val_expr in item.values:
                if _case_match(stmt.case_type, sel, self.evaluator.eval(val_expr, ctx)):
                    return item.body
        return default.body if default is not None else None

    def _exec_system_task(self, task: SystemTaskCall, ctx: EvalContext) -> None:
        """Execute a system task ($display, $finish, etc.)."""
        severity = severity_display(task)
        if severity is not None:
            # $info/$warning/$error/$fatal: see sim/severity.py.
            display, fatal = severity
            self._exec_system_task(display, ctx)
            if fatal:
                raise StopExecution()
            return
        name = task.task_name.lower()

        if name == "$display":
            text = self._write_buffer + self._format_display(task, ctx)
            self._write_buffer = ""
            self.display_output.append(text)
            return

        if name == "$write":
            self._write_buffer += self._format_display(task, ctx)
            return

        if name in ("$strobe", "$fstrobe"):
            self._strobes.append((task, ctx))
            return

        if name in ("$fdisplay", "$fwrite"):
            if task.arguments:
                self._file_write(task, ctx, newline=name == "$fdisplay")
            return

        if name == "$fclose":
            if task.arguments:
                fd = self.evaluator.eval(task.arguments[0], ctx)
                if fd.mask == 0:
                    self.files.close(fd.val & 0xFFFFFFFF)
            return

        if name == "$fflush":
            fd = self.evaluator.eval(task.arguments[0], ctx) if task.arguments else None
            if fd is None or fd.mask == 0:
                self.files.flush(None if fd is None else fd.val & 0xFFFFFFFF)
            return

        if name in VALUE_SYSTEM_FUNCTIONS:
            # (`$sscanf(...);` and friends as a statement: the value is discarded.)
            self.evaluator.eval(FunctionCall(task.task_name, list(task.arguments)), ctx)
            return

        if name == "$monitor":
            self._monitor, self._monitor_last = (task, ctx), None
            return

        if name == "$monitoroff":
            self._monitor_on = False
            return

        if name == "$monitoron":
            self._monitor_on, self._monitor_last = True, None
            return

        if name in ("$finish", "$stop", "$exit"):
            raise StopExecution()

        if name in ("$time", "$realtime", "$stime"):
            return  # time functions as statement are no-ops; as expression handled by evaluator

        if name in ("$readmemh", "$readmemb"):
            self._exec_readmem(task, ctx, is_hex=(name == "$readmemh"))
            return

        if name == "$readmempath":
            self._exec_readmempath(task, ctx)
            return

        if name in ("$writememh", "$writememb"):
            self._exec_writemem(task, ctx, is_hex=(name == "$writememh"))
            return

        if name == "$dumpfile":
            self._exec_dumpfile(task, ctx)
            return

        if name == "$dumpvars":
            self._exec_dumpvars(task, ctx)
            return

        if name in ("$dumpoff", "$dumpon", "$dumpall", "$dumpflush", "$dumplimit"):
            arg = 0
            if name == "$dumplimit" and task.arguments:
                limit = self.evaluator.eval(task.arguments[0], ctx)
                arg = limit.val if limit.mask == 0 else 0
            self._dump_ctl.append((name, arg))
            return

        # Unknown system task — ignore silently

    @property
    def has_postponed(self) -> bool:
        """True when `postponed` has anything to do."""
        return bool(self._strobes) or (self._monitor is not None and self._monitor_on)

    # cm:3e6b0c
    def postponed(self) -> None:
        """The end of a time step (IEEE 1800-2017 4.4.2.9): the active $monitor
        if one of its arguments other than `$time` (`$stime`, `$realtime`)
        changed since it last printed, then each queued $strobe with the
        values now (Icarus's order, also at `$finish`). Every engine's
        scheduler calls this once per step, after the last event at that time
        (they used to print a $strobe never and a $monitor once, when called)."""
        if self._monitor is not None and self._monitor_on:
            task, ctx = self._monitor
            values = []
            for arg in task.arguments:
                if isinstance(arg, StringLiteral) or _reads_time(arg):
                    continue
                v = self.evaluator.eval(arg, ctx)
                values.append((v.val, v.mask, v.width))
            key = tuple(values)
            if key != self._monitor_last:
                self._monitor_last = key
                self.display_output.append(self._write_buffer + self._format_display(task, ctx))
                self._write_buffer = ""
        strobes, self._strobes = self._strobes, []
        for task, ctx in strobes:
            if task.task_name.lower() == "$fstrobe":
                if task.arguments:
                    self._file_write(task, ctx, newline=True)
                continue
            self.display_output.append(self._write_buffer + self._format_display(task, ctx))
            self._write_buffer = ""

    def _file_write(self, task: SystemTaskCall, ctx: EvalContext, *, newline: bool) -> None:
        """``$fdisplay``/``$fwrite``/``$fstrobe``: the first argument is the
        descriptor, the rest formatted as `$display` would (sim/file_io.py)."""
        fd = self.evaluator.eval(task.arguments[0], ctx)
        text = self._format_display(SystemTaskCall("$display", list(task.arguments[1:])), ctx)
        if fd.mask:
            return
        if self.files.write(fd.val & 0xFFFFFFFF, text + "\n" if newline else text):
            if newline:
                self.display_output.append(self._write_buffer + text)
                self._write_buffer = ""
            else:
                self._write_buffer += text

    def _format_display(self, task: SystemTaskCall, ctx: EvalContext) -> str:
        """Format $display arguments into a string, handling Verilog format strings."""
        from veriforge.model.expressions import StringLiteral  # noqa: PLC0415

        if not task.arguments:
            return ""

        # Check if the first argument is a format string
        first = task.arguments[0]
        if isinstance(first, StringLiteral):
            fmt = first.value
            data_args = [self.evaluator.eval(a, ctx) for a in task.arguments[1:]]
            return self._apply_format(fmt, data_args)

        # No format string: evaluate all arguments and join with spaces
        # (Not reached for a lowered call: see sim/display_format.py.)
        return "".join(format_value(self.evaluator.eval(a, ctx), "d", 0, False, False) for a in task.arguments)

    def _apply_format(self, fmt: str, args: list) -> str:
        """Apply a Verilog format string to a list of Value arguments
        (sim/display_format.py's ``apply_format``, shared with the vm)."""
        return apply_format(fmt, args, self.time)

    def _exec_readmem(self, task: SystemTaskCall, ctx: EvalContext, *, is_hex: bool) -> None:
        """Execute $readmemh or $readmemb: load file contents into a memory array."""
        if len(task.arguments) < 2:  # noqa: PLR2004
            return
        mem_expr = task.arguments[1]
        if not isinstance(mem_expr, Identifier):
            return
        filename = self._memory_file_name(task, ctx)  # (a register's too: it was skipped)
        if filename is None:
            return
        mem_name = mem_expr.name
        if mem_expr.hierarchy:
            mem_name = ".".join(mem_expr.hierarchy) + "." + mem_name
        if mem_name not in ctx._memory_names:
            return
        mem_data, elem_w = ctx._memories[mem_name]

        def address_arg(index: int) -> int | None:
            if len(task.arguments) <= index:
                return None
            arg = task.arguments[index]
            value = self.evaluator.eval(arg, ctx)
            if value.mask:
                return None
            return value.as_signed() if _expr_signed(arg, ctx) else value.val

        loaded = False

        def store(slot: int, val: int, mask: int) -> None:
            nonlocal loaded
            if 0 <= slot < len(mem_data):
                mem_data[slot] = Value.raw(val, elem_w, mask)
                loaded = True

        base, start, end = address_arg(readmem.BASE_ARG) or 0, address_arg(2), address_arg(3)
        where = readmem.where(task.loc)
        issue = readmem.bounds_issue(
            task.task_name,
            start,
            end,
            base,
            base + len(mem_data) - 1,
            readmem.memory_label(task, mem_name),
            f"ERROR: {where}",
        )
        if issue is not None:
            self.display_output.append(issue)
            return
        text, failure = readmem.read(task.task_name, filename, self.readmem_path, where)
        if text is None:
            self.display_output.append(failure)
            return
        try:
            readmem.load(
                text, is_hex=is_hex, width=elem_w, depth=len(mem_data), base=base, start=start, end=end, store=store
            )
        except readmem.ReadmemError as err:
            self.display_output.append(f"ERROR: {where}{task.task_name}({filename}): {err}")
        # Flag memory as dirty so combo blocks re-trigger
        if loaded and ctx._originals is not None and mem_name not in ctx._originals:
            ctx._originals[mem_name] = Value(0)

    def _memory_file_name(self, task: SystemTaskCall, ctx: EvalContext) -> str | None:
        """A readmem/writemem task's file name: a literal's text or a
        register's characters; None, after Icarus's warning, for one with
        x/z bits or a non-printable character (the task does nothing)."""
        from veriforge.model.expressions import StringLiteral  # noqa: PLC0415

        arg = task.arguments[0]
        text: str | None
        integer = False
        if isinstance(arg, StringLiteral):
            text = arg.value
        else:
            value = self.evaluator.eval(arg, ctx)
            text = None if value.mask else _value_text(value)
            integer = value.width == 32 and _expr_signed(arg, ctx)  # noqa: PLR2004
        issues = readmem.file_name_issues(
            task.task_name, text, "vpiIntegerVar" if integer else "vpiReg", f"WARNING: {readmem.where(task.loc)}"
        )
        self.display_output.extend(issues)
        return None if issues else text

    def _exec_readmempath(self, task: SystemTaskCall, ctx: EvalContext) -> None:
        """Icarus's ``$readmempath("dir:dir2")``: the directories a relative
        readmem file is looked for in, with Icarus's warnings for a bad
        argument (the path is then unchanged) or path element."""
        from veriforge.model.expressions import StringLiteral  # noqa: PLC0415

        loc = task.loc
        where = f"{os.path.basename(loc.file)}:{loc.line}: " if loc is not None and loc.file and loc.line else ""
        prefix = f"WARNING: {where}"
        arg = task.arguments[0] if task.arguments else None
        if isinstance(arg, StringLiteral):
            text = arg.value
        else:
            value = self.evaluator.eval(arg, ctx) if arg is not None else None
            if value is None or value.mask:
                self.display_output.append(f"{prefix}$readmempath's argument (vpiReg) is not a valid string.")
                return
            data = value.val.to_bytes((value.width + 7) // 8, "big").lstrip(b"\0")
            text = data.decode("latin-1")
        if any(not 32 <= ord(c) < 127 for c in text):  # noqa: PLR2004
            shown = "".join(c if 32 <= ord(c) < 127 else f"\\{ord(c):03o}" for c in text)  # noqa: PLR2004
            self.display_output.append(f"{prefix}$readmempath's argument contains non-printable characters.")
            self.display_output.append(f'{" " * len(prefix)}"{shown}"')
            return
        self.readmem_path = []
        for element in text.split(":"):
            if not element:
                continue
            if os.path.isdir(element):
                self.readmem_path.append(element)
            elif os.path.exists(element):
                self.display_output.append(f'{prefix}$readmempath\'s path element "{element}" is not a directory!')
            else:
                self.display_output.append(f'{prefix}$readmempath could not find directory "{element}"!')

    def _exec_writemem(self, task: SystemTaskCall, ctx: EvalContext, *, is_hex: bool) -> None:
        """Execute $writememh or $writememb: write a memory array's words to a file (`readmem.dump`)."""
        mem_expr = task.arguments[1] if len(task.arguments) > 1 else None
        if not isinstance(mem_expr, Identifier):
            raise ValueError(f"{task.task_name}: needs a file name and a memory")
        filename = self._memory_file_name(task, ctx)  # (x/z bits: a warning; it raised)
        if filename is None:
            return
        mem_name = ".".join([*mem_expr.hierarchy, mem_expr.name]) if mem_expr.hierarchy else mem_expr.name
        if mem_name not in ctx._memory_names:
            raise ValueError(f"{task.task_name}: {mem_name!r} is not a memory")
        mem_data, elem_w = ctx._memories[mem_name]

        def address_arg(index: int) -> int | None:
            if len(task.arguments) <= index:
                return None
            arg = task.arguments[index]
            value = self.evaluator.eval(arg, ctx)
            if value.mask:
                return None
            return value.as_signed() if _expr_signed(arg, ctx) else value.val  # (`-1` was 4294967295)

        base, start, end = address_arg(readmem.BASE_ARG) or 0, address_arg(2), address_arg(3)
        issue = readmem.bounds_issue(
            task.task_name,
            start,
            end,
            base,
            base + len(mem_data) - 1,
            readmem.memory_label(task, mem_name),
            f"ERROR: {readmem.where(task.loc)}",
        )
        if issue is not None:
            self.display_output.append(issue)
            return
        words = [(word.val, word.mask) if word is not None else (0, (1 << elem_w) - 1) for word in mem_data]
        text = readmem.dump(words, is_hex=is_hex, width=elem_w, base=base, start=start, end=end)
        with open(filename, "w") as f:
            f.write(text)

    def _exec_dumpfile(self, task: SystemTaskCall, ctx: EvalContext) -> None:
        """Execute $dumpfile: record the VCD output filename."""
        from veriforge.model.expressions import StringLiteral  # noqa: PLC0415

        if task.arguments and isinstance(task.arguments[0], StringLiteral):
            self._vcd_filename = task.arguments[0].value

    def _exec_dumpvars(self, task: SystemTaskCall, ctx: EvalContext) -> None:
        """Execute ``$dumpvars [(level [, scope, ...])]``: record the request;
        the scheduler turns it into a trace session (``trace.start_dump``)
        once this initial block has run. *level* 0 dumps every level below
        each scope, 1 just the scope's own signals; no scopes = whole design.
        """
        from veriforge.model.expressions import Identifier  # noqa: PLC0415

        from .trace import DumpRequest  # noqa: PLC0415

        level = 0
        scopes: list[str] = []
        if task.arguments:
            level_val = self.evaluator.eval(task.arguments[0], ctx)
            level = level_val.val if level_val.mask == 0 else 0
            for arg in task.arguments[1:]:
                if isinstance(arg, Identifier):
                    scopes.append(".".join([*arg.hierarchy, arg.name]) if arg.hierarchy else arg.name)
        self._dump_request = DumpRequest(self._vcd_filename or "dump.vcd", level, tuple(scopes))

    def lookup_function(self, name: str):
        """Look up a user-defined function by name."""
        return self._function_map.get(name)

    def _exec_task_enable(self, stmt: TaskEnable, ctx: EvalContext) -> None:
        """Execute a user-defined task call.

        Tasks share the module scope — writes to module-level signals
        inside the task body take effect immediately.  Port variables
        are temporarily injected into the context and removed afterward.
        """
        from veriforge.model.functions import TaskDecl
        from veriforge.model.ports import PortDirection

        from .sv_functions import is_two_state  # noqa: PLC0415

        def _port_width(port):
            from veriforge.model.expressions import Literal as _Lit

            r = port.width
            if r is None:
                return 1
            if isinstance(r.msb, _Lit) and isinstance(r.lsb, _Lit):
                return abs(int(r.msb.value) - int(r.lsb.value)) + 1
            return 1

        task: TaskDecl | None = self._task_map.get(stmt.task_name)
        if task is None:
            return  # unknown task — silently skip

        # Every argument is evaluated in the caller's scope first, then the
        # ports are bound: binding one at a time let a later argument read an
        # earlier port that shadows a caller signal (`tk(~in1, ~in1, ...)`
        # with a port `in1` read the port the second time; ivtest task3.14D).
        bound: list[tuple[str, Value]] = []
        output_bindings: list[tuple[str, Expression]] = []
        for i, port in enumerate(task.ports):
            if i < len(stmt.arguments):
                if port.direction == PortDirection.INPUT:
                    # Bound like an assignment to the port: evaluated at the
                    # port's width, extended by the argument's signedness.
                    port_w = self._eval_port_width(port, ctx)
                    val = self.evaluator.eval(stmt.arguments[i], ctx, port_w or 0)
                    if port_w is not None and val.width != port_w:
                        val = val.sign_extend(port_w) if _expr_signed(stmt.arguments[i], ctx) else val.resize(port_w)
                elif port.direction == PortDirection.INOUT:
                    val = self.evaluator.eval(stmt.arguments[i], ctx)
                else:
                    # (x for a 4-state port, 0 for a 2-state one; it was 0.)
                    width = self._eval_port_width(port, ctx) or _port_width(port)
                    val = Value(0, width=width) if is_two_state(port) else Value.x(width)
                if port.direction in (PortDirection.OUTPUT, PortDirection.INOUT):
                    output_bindings.append((port.name, stmt.arguments[i]))
            else:
                val = Value(0, width=_port_width(port))
            bound.append((port.name, val))

        # Save any shadowed signals and inject port variables
        saved: dict[str, Value | None] = {}
        saved_signed: dict[str, bool | None] = {}
        for port, (name, val) in zip(task.ports, bound, strict=True):
            saved[name] = ctx._signals.get(name)
            # A port's own signedness inside the body (it used to read as
            # unsigned).
            saved_signed[name] = ctx._signal_signed.get(name)
            ctx._signal_signed[name] = bool(port.signed)
            ctx._signals[name] = val

        # (A port shadows a module memory of its name: `output [31:0] val;`
        # with a memory `val` wrote the memory; ivtest task_omemw2.)
        shadowed_memories = ctx._memory_names & saved.keys()
        ctx._memory_names -= shadowed_memories

        # Execute the task body in the caller's context
        try:
            if task.body:
                self.execute(task.body, ctx)
            # Read the outputs, then restore the caller's scope before writing
            # them back: an output bound to a caller signal with the same name
            # as one of the task's ports (`tk(x, b)` with a port `b`) used to be
            # written to the port and then discarded by the restore.
            out_vals = [(lhs_expr, ctx.read_signal(port_name)) for port_name, lhs_expr in output_bindings]
        finally:
            ctx._memory_names |= shadowed_memories

        # Restore shadowed signals
        for port_name, old_val in saved.items():
            if old_val is None:
                ctx._signals.pop(port_name, None)
            else:
                ctx._signals[port_name] = old_val
        for port_name, old_signed in saved_signed.items():
            if old_signed is None:
                ctx._signal_signed.pop(port_name, None)
            else:
                ctx._signal_signed[port_name] = old_signed

        for lhs_expr, out_val in out_vals:
            self._write_target(lhs_expr, out_val, ctx, immediate=True)

    @staticmethod
    def _select_base_value(expr: Expression, base: Value, ctx: EvalContext) -> int:
        """A `+:`/`-:` base as an integer: negative for a negative signed base
        (`c[neg +: 4] = ...` writes the in-range bits; it wrote nothing)."""
        b = int(base)
        if _expr_signed(expr, ctx) and b >> (base.width - 1):
            b -= 1 << base.width
        return b

    def _eval_port_width(self, port, ctx: EvalContext) -> int | None:
        """A task port's declared width, evaluated in *ctx* (parameterized
        ranges included -- `_port_width` only handles literal ranges); None
        for a typedef-typed port, whose width isn't resolved here."""
        if port.width is None:
            return None if getattr(port, "data_type", None) else 1
        msb = self.evaluator.eval(port.width.msb, ctx)
        lsb = self.evaluator.eval(port.width.lsb, ctx)
        if msb.is_defined and lsb.is_defined:
            return abs(int(msb) - int(lsb)) + 1
        return _port_width(port)


def _case_match(case_type: str, sel: Value, item: Value) -> bool:
    """Check if a case item matches the selector (IEEE 1364-2005 9.5).

    case:  4-state equality, as ``===``: an x bit matches an x bit, a z bit
           a z bit
    casex: x/z bits are don't-care in BOTH selector and item
    casez: z bits are don't-care in both; the other bits match as ``===``
    """
    if case_type == "case":
        # (An x/z bit never matched, so `case (v) 4'bxxxx:` missed an
        # all-x `v` and took `default`; vm did the same. ivtest always3.1.6D.)
        return sel.mask == item.mask and sel.val == item.val

    if case_type == "casex":
        # Don't-care: any bit that is x/z in either operand
        dc = sel.mask | item.mask
        return (sel.val & ~dc) == (item.val & ~dc)

    if case_type == "casez":
        dc = (sel.val & sel.mask) | (item.val & item.mask)
        return not (((sel.val ^ item.val) | (sel.mask ^ item.mask)) & ~dc)

    return sel.val == item.val


_TIME_FUNCTIONS = frozenset(("$time", "$stime", "$realtime"))
# System functions that write an argument back; the reference executor alone
# has code for them (as a task, they run for that side effect).
VALUE_SYSTEM_FUNCTIONS = (
    frozenset(
        (
            "$sscanf",
            "$value$plusargs",
            "$test$plusargs",
            "$dist_uniform",
            "$dist_normal",
            "$dist_exponential",
            "$dist_poisson",
            "$dist_chi_square",
            "$dist_t",
            "$dist_erlang",
            "$fopen",
            "$feof",
            "$fgetc",
            "$ungetc",
            "$fgets",
            "$fread",
            "$fscanf",
            "$ftell",
            "$fseek",
            "$rewind",
            "$ferror",
        )
    )
    | STRING_FUNCTIONS
)  # (sim/strings.py)


def _reads_time(expr: Expression) -> bool:
    """True if *expr* reads the simulation time (a $monitor change ignores it)."""
    return any(isinstance(n, FunctionCall) and n.name.lower() in _TIME_FUNCTIONS for n in expr.walk())
