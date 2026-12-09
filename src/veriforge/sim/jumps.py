"""``return``, ``break`` and ``continue`` (IEEE 1800-2017 12.8, 13.4.1),
lowered to flags before any engine sees the module (`lower_jumps`):

- ``return e;`` in function ``f``: ``f = e; ret = 1;`` (a task or void
  function: ``ret = 1;``); ``break;`` / ``continue;``: ``brk = 1;`` /
  ``cont = 1;``, each flag a local of its function, task or loop.
- After a statement that may set a flag, the rest of its block runs only
  ``if (!(ret || brk || cont))``.
- A loop stops once ``ret`` (when its body can return) or its ``brk`` is
  set: ``while (!(...) && c)``; a ``for`` loop that can break or return
  becomes ``init; while (!(...) && c) begin body; if (!(...)) step; end``
  (the step must not run after a break), one that only continues keeps
  its form (its step runs after a continue). ``cont`` is cleared at the
  start of each iteration, ``brk`` before the loop.
- A function whose returns are all at its end needs no flag: there
  ``return e;`` is just ``f = e;``.

``foreach`` and ``do ... while`` are already plain loops here
(`loops.lower_loops` runs first). A jump out of a ``fork`` is rejected.

Before this, a ``return`` anywhere but a function's top level was dropped
(``if (c) return 1;`` lost the return, and the next statement became the
if's body), a top-level one did not leave the function, and ``break`` and
``continue`` did not parse.
"""

from __future__ import annotations

import copy
import logging
from typing import TYPE_CHECKING, Any

from veriforge.model.behavioral import AlwaysBlock, InitialBlock
from veriforge.model.expressions import BinaryOp, Expression, Identifier, Literal, UnaryOp
from veriforge.model.functions import FunctionDecl, TaskDecl
from veriforge.model.statements import (
    BlockingAssign,
    BreakStatement,
    CaseStatement,
    ContinueStatement,
    DelayControl,
    EventControl,
    ForeverLoop,
    ForLoop,
    IfStatement,
    ParBlock,
    RepeatLoop,
    ReturnStatement,
    SeqBlock,
    Statement,
    WaitStatement,
    WhileLoop,
)
from veriforge.model.variables import Variable, VariableKind

if TYPE_CHECKING:
    from veriforge.model.design import Module

_LOOPS = (WhileLoop, ForLoop, RepeatLoop, ForeverLoop)
_WITH_BODY = (DelayControl, EventControl, WaitStatement)
_RET = "__vf_ret"


def _children(stmt: Statement) -> list[Statement]:
    """*stmt*'s directly nested statements."""
    if isinstance(stmt, (SeqBlock, ParBlock)):
        return list(stmt.statements)
    if isinstance(stmt, IfStatement):
        return [s for s in (stmt.then_body, stmt.else_body) if s is not None]
    if isinstance(stmt, CaseStatement):
        return [item.body for item in stmt.items if item.body is not None]
    if isinstance(stmt, (*_LOOPS, *_WITH_BODY)):
        return [stmt.body] if stmt.body is not None else []
    return []


def _contains(stmt: Statement | None, kinds: tuple[type, ...], *, into_loops: bool) -> bool:
    if stmt is None:
        return False
    if isinstance(stmt, kinds):
        return True
    if isinstance(stmt, _LOOPS) and not into_loops:
        return False
    return any(_contains(s, kinds, into_loops=into_loops) for s in _children(stmt))


def _set(flag: str, value: int, loc) -> BlockingAssign:
    return BlockingAssign(Identifier(flag), Literal(value, width=1), loc=loc)


def _any(flags: list[str]) -> Expression:
    expr: Expression = Identifier(flags[0])
    for flag in flags[1:]:
        expr = BinaryOp("||", expr, Identifier(flag))
    return expr


def _not(flags: list[str]) -> Expression:
    return UnaryOp("!", _any(flags))


class _Lowering:
    def __init__(self, owner: str, fn_name: str | None, ret: str | None, counter: list[int]) -> None:
        self.owner = owner
        self.fn_name = fn_name  # (the function's result variable; None: a task or process)
        self.ret = ret  # (None: no flag; every return is at the end, or there is none)
        self.counter = counter
        self.brk: str | None = None  # (the innermost loop's flags)
        self.cont: str | None = None

    def _fresh(self, kind: str) -> str:
        self.counter[0] += 1
        return f"__vf_{kind}{self.counter[0]}"

    def stmt(self, s: Statement | None, flags: list[str]) -> tuple[Statement | None, bool]:  # noqa: PLR0911, PLR0912
        """(*s* lowered, whether it may set one of *flags*), *flags* being
        the flags that end the enclosing block (`ret`, this loop's
        `brk`/`cont`)."""
        if s is None:
            return None, False
        if isinstance(s, ReturnStatement):
            return self._return(s), self.ret is not None
        if isinstance(s, (BreakStatement, ContinueStatement)):
            word, flag = ("break", self.brk) if isinstance(s, BreakStatement) else ("continue", self.cont)
            if flag is None:
                raise NotImplementedError(f"`{word}` outside a loop in {self.owner}")
            return _set(flag, 1, s.loc), True
        if not _contains(s, (ReturnStatement, BreakStatement, ContinueStatement), into_loops=True):
            return s, False
        out: Any
        if isinstance(s, ParBlock):
            raise NotImplementedError(f"return/break/continue inside a fork in {self.owner}")
        if isinstance(s, SeqBlock):
            out = copy.copy(s)
            out.statements, jumps = self.block(list(s.statements), flags)
            return out, jumps
        if isinstance(s, IfStatement):
            out = copy.copy(s)
            out.then_body, j1 = self.stmt(s.then_body, flags)
            out.else_body, j2 = self.stmt(s.else_body, flags)
            return out, j1 or j2
        if isinstance(s, CaseStatement):
            out = copy.copy(s)
            out.items, jumps = [], False
            for item in s.items:
                new_item = copy.copy(item)
                new_item.body, j = self.stmt(item.body, flags)
                out.items.append(new_item)
                jumps = jumps or j
            return out, jumps
        if isinstance(s, _WITH_BODY):
            out = copy.copy(s)
            out.body, jumps = self.stmt(s.body, flags)
            return out, jumps
        if isinstance(s, _LOOPS):
            return self.loop(s)
        return s, False

    def _return(self, s: ReturnStatement) -> Statement:
        out: list[Statement] = []
        if s.value is not None and self.fn_name is not None:
            out.append(BlockingAssign(Identifier(self.fn_name), s.value, loc=s.loc))
        if self.ret is not None:
            out.append(_set(self.ret, 1, s.loc))
        return out[0] if len(out) == 1 else SeqBlock(statements=out, loc=s.loc)

    def block(self, stmts: list[Statement], flags: list[str]) -> tuple[list[Statement], bool]:
        out: list[Statement] = []
        for i, s in enumerate(stmts):
            new, jumps = self.stmt(s, flags)
            if new is not None:
                out.append(new)
            if jumps:
                rest, _ = self.block(stmts[i + 1 :], flags)
                if rest:
                    out.append(IfStatement(_not(flags), SeqBlock(statements=rest), None, loc=s.loc))
                return out, True
        return out, False

    def loop(self, s: Any) -> tuple[Statement, bool]:
        body = s.body  # type: ignore[attr-defined]
        loc = s.loc
        brk = self._fresh("brk") if _contains(body, (BreakStatement,), into_loops=False) else None
        cont = self._fresh("cont") if _contains(body, (ContinueStatement,), into_loops=False) else None
        returns = self.ret is not None and _contains(body, (ReturnStatement,), into_loops=True)
        stop = [f for f in (self.ret if returns else None, brk) if f]
        inner = [f for f in (self.ret if returns else None, brk, cont) if f]
        saved = self.brk, self.cont
        self.brk, self.cont = brk, cont
        try:
            new_body, _ = self.stmt(body, inner)
        finally:
            self.brk, self.cont = saved
        if cont:
            new_body = SeqBlock(statements=[_set(cont, 0, loc), *([new_body] if new_body else [])], loc=loc)
        loop: Any
        pre: list[Statement] = []
        if isinstance(s, WhileLoop):
            loop = copy.copy(s)
            loop.condition = BinaryOp("&&", _not(stop), s.condition) if stop else s.condition
            loop.body = new_body
        elif isinstance(s, ForeverLoop):
            loop = WhileLoop(_not(stop), new_body, loc=loc) if stop else copy.copy(s)
            if not stop:
                loop.body = new_body  # type: ignore[attr-defined]
        elif isinstance(s, RepeatLoop):
            loop = copy.copy(s)
            loop.body = IfStatement(_not(stop), new_body, None, loc=loc) if stop and new_body else new_body
        elif stop:  # (a ForLoop that can break or return: a while loop, see the module docstring)
            step = IfStatement(_not(stop), s.update, None, loc=loc)
            cond = BinaryOp("&&", _not(stop), s.condition)
            loop = WhileLoop(cond, SeqBlock(statements=[*([new_body] if new_body else []), step], loc=loc), loc=loc)
            pre.append(s.init)
            if s.declares_var:
                var = s.init.lhs.name
                kind = VariableKind.INT
                block = SeqBlock(statements=[s.init, loop], local_vars=[Variable(var, kind, signed=s.signed_var)])
                pre, loop = [], block
        else:
            loop = copy.copy(s)
            loop.body = new_body
        local_vars = [Variable(f, VariableKind.BIT, loc=loc) for f in (brk, cont) if f]
        if brk:
            pre.insert(0, _set(brk, 0, loc))
        if not local_vars and not pre:
            return loop, returns
        return SeqBlock(statements=[*pre, loop], local_vars=local_vars, loc=loc), returns


def _lower_body(owner: Any, label: str, counter: list[int]) -> None:
    body = getattr(owner, "body", None)
    if body is None or not _contains(body, (ReturnStatement, BreakStatement, ContinueStatement), into_loops=True):
        return
    fn_name = owner.name if isinstance(owner, FunctionDecl) else None
    is_tf = isinstance(owner, (FunctionDecl, TaskDecl))
    # Without a flag first: if no guard needs one, every return was last.
    plain = _Lowering(label, fn_name, None, counter)
    if is_tf:
        new, _ = plain.stmt(body, [])
        flagged = _Lowering(label, fn_name, _RET, counter)
        candidate, _ = flagged.stmt(body, [_RET])
        if _mentions(candidate, _RET):
            local = Variable(_RET, VariableKind.BIT, loc=getattr(owner, "loc", None))
            owner.locals.append(local)  # type: ignore[attr-defined]
            local.parent = owner
            new = SeqBlock(statements=[_set(_RET, 0, None), *([candidate] if candidate else [])])
    else:
        if _contains(body, (ReturnStatement,), into_loops=True):
            raise NotImplementedError(f"`return` outside a function or task in {label}")
        new, _ = plain.stmt(body, [])
    owner.body = new  # type: ignore[attr-defined]


def _mentions(stmt: object, name: str) -> bool:
    """Whether *name* is read anywhere below *stmt* (a guard or a loop
    condition; the flag's own assignments are writes)."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    for node in iter_nodes(stmt, set()):
        if isinstance(node, (IfStatement, WhileLoop)) and any(
            isinstance(n, Identifier) and n.name == name for n in iter_nodes(node.condition, set())
        ):
            return True
    return False


def lower_assertions(module: Module) -> Module:
    """Assertions (IEEE 1800-2017 16), in place, as every engine runs them:

    - an immediate ``assert``/``assume`` (``ImmediateAssertion``) becomes
      ``if (e) pass; else fail;``, its fail statement a bare ``$error`` when
      none is written (Icarus' report: the location, time and scope); an
      x/z result fails too. A ``cover`` becomes ``if (e) pass;``. Deferred
      assertions (``#0``, ``final``) run as immediate ones.
    - a concurrent assertion in procedural code (``ProceduralAssertion``)
      becomes an empty block: concurrent assertions are not checked, and the
      module's own (``Module.assertions``) are left out. Either is logged
      once per module, at info level.

    (Before, ``assert (e);`` parsed as a call of a task named ``assert``,
    lowered here; an assertion with an else branch did not parse.)"""
    from veriforge.model.assertions import ImmediateAssertion, ProceduralAssertion  # noqa: PLC0415
    from veriforge.model.statements import SystemTaskCall  # noqa: PLC0415

    from .sv_functions import _replace_statements, iter_nodes  # noqa: PLC0415

    unchecked = bool(module.assertions)
    while True:  # (an assertion in another's action block is found on the next pass)
        replacements: dict[int, object] = {}
        for node in iter_nodes(module, set()):
            if isinstance(node, ImmediateAssertion):
                fail = node.else_body
                if fail is None and node.kind != "cover":
                    fail = SystemTaskCall("$error", [], loc=node.loc)
                replacements[id(node)] = IfStatement(node.condition, node.then_body, fail, loc=node.loc)
            elif isinstance(node, ProceduralAssertion):
                replacements[id(node)] = SeqBlock(loc=node.loc)
                unchecked = True
        if not replacements:
            break
        for owner in iter_nodes(module, set()):
            body = getattr(owner, "body", None)
            if isinstance(body, Statement) and id(body) in replacements:
                owner.body = replacements[id(body)]  # type: ignore[attr-defined]
        _replace_statements(module, replacements, set())
    if unchecked:
        logging.getLogger(__name__).info(
            "%s: concurrent assertions are parsed but not checked in simulation", module.name
        )
    return module


UNHANDLED_CASE = "value is unhandled for priority or unique case statement"
UNHANDLED_IF = "no condition is true in priority or unique if statement"


def lower_unique_priority(module: Module) -> Module:  # cm:8b2f4d
    """``unique``/``priority`` case and if statements (IEEE 1800-2017 12.4.2,
    12.5.3), in place: one that takes no branch reports a violation, as an
    added ``default:``/final ``else`` that runs ``$warning`` with Icarus'
    message (``WARNING: file:line: value is unhandled for priority or unique
    case statement``, then the time and scope). ``unique0`` reports nothing,
    and, as in Icarus, two matching items of a ``unique`` statement are not
    reported. Running it again changes nothing: the statement then has its
    default or else."""
    from veriforge.model.assertions import ImmediateAssertion  # noqa: PLC0415
    from veriforge.model.expressions import StringLiteral  # noqa: PLC0415
    from veriforge.model.statements import CaseItem, CaseStatement, SystemTaskCall  # noqa: PLC0415

    from .sv_functions import iter_nodes  # noqa: PLC0415

    def warning(text: str, node: Statement) -> SystemTaskCall:
        return SystemTaskCall("$warning", [StringLiteral(text)], loc=node.loc)

    for node in list(iter_nodes(module, set())):
        if getattr(node, "qualifier", None) not in ("unique", "priority"):
            continue
        if isinstance(node, CaseStatement):
            if not any(item.is_default for item in node.items):
                node.items.append(CaseItem(None, warning(UNHANDLED_CASE, node), is_default=True, loc=node.loc))
        elif isinstance(node, IfStatement) and not isinstance(node, ImmediateAssertion):
            last = node
            while isinstance(last.else_body, IfStatement) and last.else_body.qualifier is None:
                last = last.else_body
            if last.else_body is None:
                last.else_body = warning(UNHANDLED_IF, node)
    return module


# cm:6d3e91
def lower_jumps(module: Module) -> Module:
    """Lower *module*'s ``return``/``break``/``continue`` statements, in place
    (see the module docstring)."""
    from .sv_functions import iter_nodes  # noqa: PLC0415

    counter = [0]
    owners = [
        node
        for node in iter_nodes(module, set())
        if isinstance(node, (FunctionDecl, TaskDecl, AlwaysBlock, InitialBlock))
    ]
    for owner in owners:
        if isinstance(owner, (FunctionDecl, TaskDecl)):
            label = f"{'function' if isinstance(owner, FunctionDecl) else 'task'} {owner.name}"
        else:
            label = f"a process of {module.name}"
        _lower_body(owner, label, counter)
    return module
