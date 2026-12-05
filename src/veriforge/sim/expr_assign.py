"""Lower SystemVerilog assignments used as expressions for simulation.

``i++``, ``--i``, ``(a = b)`` and ``(a += b)`` (IEEE 1800 11.3.6, 11.4.2) are
``AssignExpr`` nodes in the model; the engines don't know them. This pass
rewrites them into statements and calls the engines already run.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from veriforge.model.expressions import (
    AssignExpr,
    BinaryOp,
    BitSelect,
    Concatenation,
    Expression,
    FunctionCall,
    Identifier,
    Literal,
    PartSelect,
    Range,
    RangeSelect,
)
from veriforge.model.functions import FunctionDecl
from veriforge.model.ports import Port, PortDirection
from veriforge.model.statements import BlockingAssign, CaseStatement, NonblockingAssign, SeqBlock, Statement
from veriforge.model.variables import INTEGER_ATOM_WIDTHS, Variable, VariableKind

from .sv_functions import _Holder, _rewrite

if TYPE_CHECKING:
    from veriforge.model.design import Module

_INT32 = Range(Literal(31, width=32), Literal(0, width=32))


def _has_assign_expr(node: Any) -> bool:
    return node is not None and any(isinstance(n, AssignExpr) for n in node.walk())


# cm:3b9d6e
def lower_expression_assignments(module: Module) -> Module:
    """Rewrite every ``AssignExpr`` in *module*, in place, so that every engine
    runs it.

    First, statement forms become plain statements, in any scope:
    ``lhs = (t op= v)`` is ``t = t op v; lhs = t;``, ``lhs = ++t`` is ``t = t
    + 1; lhs = t;`` and ``lhs = t++`` is ``lhs = t; t = t + 1;`` (likewise for
    ``<=``). A side effect in an assignment target's index (``x[i++] += 2``)
    is evaluated once, into a temporary, before the assignment.

    Every other one (in a condition, under ``&&`` or ``?:``, nested in an
    expression) becomes a call of a generated function that makes the
    assignment and returns its value, so evaluation order and short-circuiting
    stay the engines' own. Such a function can only reach module-level
    variables: one naming a task, function or block local raises ValueError.
    """
    if not _has_assign_expr(module):
        return module
    state = _State(module)
    procs: list[Any] = [*module.always_blocks, *module.initial_blocks]
    subs: list[Any] = [*module.tasks, *module.functions]
    for owner in procs + subs:
        owner.body = state.fix(owner.body)
    for proc in procs:
        state.to_functions(proc, _block_locals(proc.body))
    for sub in subs:  # (not the functions made here)
        names = _block_locals(sub.body) | {p.name for p in sub.ports} | {v.name for v in sub.locals}
        if isinstance(sub, FunctionDecl):
            names.add(sub.name)
        state.to_functions(sub, names)
    for node in module.walk():
        if isinstance(node, AssignExpr):
            raise ValueError(f"an assignment in an expression is not supported here: {node.op!r} at {node.loc}")
    return module


def _block_locals(stmt: Statement | None) -> set[str]:
    if stmt is None:
        return set()
    return {v.name for n in stmt.walk() if isinstance(n, SeqBlock) for v in n.local_vars}


class _State:
    def __init__(self, module: Module) -> None:
        self.module = module
        self.decls: dict[str, Any] = {}
        for decl in [*module.ports, *getattr(module, "nets", []), *module.variables]:
            self.decls[decl.name] = decl
        self.counter = 0

    def fresh(self, stem: str) -> str:
        self.counter += 1
        return f"__vf_{stem}{self.counter}"

    # -- statement forms ---------------------------------------------------

    def fix(self, stmt: Statement | None) -> Statement | None:
        if stmt is None:
            return None
        for slot in ("body", "then_body", "else_body"):
            if isinstance(getattr(stmt, slot, None), Statement):
                setattr(stmt, slot, self.fix(getattr(stmt, slot)))
        if isinstance(stmt, SeqBlock) or type(stmt).__name__ == "ParBlock":
            stmt.statements = [self.fix(s) for s in stmt.statements]  # type: ignore[attr-defined]
        if isinstance(stmt, CaseStatement):
            for item in stmt.items:
                item.body = self.fix(item.body)
        if not isinstance(stmt, (BlockingAssign, NonblockingAssign)) or stmt.intra is not None:
            return stmt
        stmts = self.split(stmt)
        return stmts[0] if len(stmts) == 1 else SeqBlock(statements=stmts, loc=stmt.loc)

    def split(self, stmt: BlockingAssign | NonblockingAssign) -> list[Statement]:
        """*stmt* as statements with no top-level assignment expression."""
        before: list[Statement] = []
        after: list[Statement] = []
        if _has_assign_expr(stmt.lhs):
            original = copy.deepcopy(stmt.lhs)
            stmt.lhs = self.hoist_indices(stmt.lhs, before, after)
            op = getattr(stmt, "op", None)
            if op is not None and isinstance(stmt.rhs, BinaryOp) and _same(stmt.rhs.left, original):
                stmt.rhs.left = copy.deepcopy(stmt.lhs)  # (`x[i++] += 2`: the expansion's copy of the target)
            if isinstance(stmt, BlockingAssign):
                stmt.op = None
        rhs = stmt.rhs
        # (Not when the target names the variable: `x[i] <= i++` indexes with
        # the new `i` in Icarus, which evaluates the right-hand side first --
        # as the engines do with the generated function's call.)
        if (
            isinstance(rhs, AssignExpr)
            and not _has_assign_expr(rhs.target)
            and not _names(stmt.lhs) & _names(rhs.target)
        ):
            target = rhs.target
            update = _update(rhs)
            if rhs.op in ("++", "--") and not rhs.prefix:
                after.append(update)
            else:
                before.append(update)
            stmt.rhs = copy.deepcopy(target)
        out: list[Statement] = []
        for each in before:
            out.extend(self.split(each) if isinstance(each, BlockingAssign) else [each])
        out.extend(self.split(stmt) if isinstance(stmt.rhs, AssignExpr) and stmt.rhs is not rhs else [stmt])
        for each in after:
            out.extend(self.split(each) if isinstance(each, BlockingAssign) else [each])
        return out

    def hoist_indices(self, lhs: Expression, before: list[Statement], after: list[Statement]) -> Expression:
        """*lhs* with each index holding a side effect read from a fresh
        ``integer`` set in *before* (an index wider than 32 bits is cut to
        its low 32 bits by the engines anyway). An index that is just
        ``i++``/``i--`` reads ``i``, its update going to *after*: the
        right-hand side then sees the old ``i``, as in Icarus
        (``m[p++] = p`` writes the old ``p``)."""

        def hoist(expr: Expression) -> Expression:
            if not _has_assign_expr(expr):
                return expr
            if isinstance(expr, AssignExpr) and expr.op in ("++", "--") and not expr.prefix:
                if not _has_assign_expr(expr.target):
                    after.append(_update(expr))
                    return copy.deepcopy(expr.target)
            tmp = self.fresh("lvix")
            self.module.variables.append(Variable(tmp, kind=VariableKind.INTEGER, width=copy.deepcopy(_INT32)))
            before.append(BlockingAssign(Identifier(tmp), expr, loc=expr.loc))
            return Identifier(tmp, loc=expr.loc)

        if isinstance(lhs, BitSelect):
            lhs.target = self.hoist_indices(lhs.target, before, after)
            lhs.index = hoist(lhs.index)
        elif isinstance(lhs, RangeSelect):
            lhs.target = self.hoist_indices(lhs.target, before, after)
            lhs.msb, lhs.lsb = hoist(lhs.msb), hoist(lhs.lsb)
        elif isinstance(lhs, PartSelect):
            lhs.target = self.hoist_indices(lhs.target, before, after)
            lhs.base = hoist(lhs.base)
        elif isinstance(lhs, Concatenation):
            lhs.parts = [self.hoist_indices(p, before, after) for p in lhs.parts]
        return lhs

    # -- generated functions -----------------------------------------------

    def to_functions(self, owner: Any, local_names: set[str]) -> None:
        def lower(node: Expression) -> Expression | None:
            if not isinstance(node, AssignExpr):
                return None
            if _has_assign_expr(node.target):
                raise ValueError(f"a side effect in the target of {node.op!r} is not supported, at {node.loc}")
            for ident in node.walk():
                if isinstance(ident, Identifier) and not ident.hierarchy and ident.name in local_names:
                    raise ValueError(
                        f"an assignment in an expression to or reading {ident.name!r}, a local variable,"
                        f" is only supported as a statement's right-hand side, at {node.loc}"
                    )
            return self.make_function(node)

        holder = _Holder(owner.body) if owner.body is not None else None
        if holder is not None:
            _rewrite(holder, lower, set())
            owner.body = holder.value

    def make_function(self, node: AssignExpr) -> FunctionCall:
        name = self.fresh("asg")
        result = Identifier(name)
        update = _update(node)
        body: list[Statement]
        if node.op in ("++", "--") and not node.prefix:
            body = [BlockingAssign(result, copy.deepcopy(node.target)), update]
        else:
            body = [update, BlockingAssign(copy.deepcopy(result), copy.deepcopy(node.target))]
        func = FunctionDecl(
            name,
            ports=[Port("__vf_d", direction=PortDirection.INPUT)],
            body=SeqBlock(statements=body),
            loc=node.loc,
        )
        self.set_return_type(func, node.target)
        self.module.functions.append(func)
        return FunctionCall(name, [Literal(0, width=1)], loc=node.loc)

    def set_return_type(self, func: FunctionDecl, target: Expression) -> None:
        """*func* returns *target*'s type: a variable's or array word's own,
        else unsigned bits of the select's width."""
        if isinstance(target, RangeSelect):
            func.return_range = Range(copy.deepcopy(target.msb), copy.deepcopy(target.lsb))
            return
        if isinstance(target, PartSelect):
            width = copy.deepcopy(target.width)
            func.return_range = Range(BinaryOp("-", width, Literal(1, width=32)), Literal(0, width=32))
            return
        base, depth = target, 0
        while isinstance(base, BitSelect):
            base, depth = base.target, depth + 1
        decl = self.decls.get(base.name) if isinstance(base, Identifier) and not base.hierarchy else None
        if decl is None:
            raise ValueError(f"an assignment in an expression to {target!r} is not supported, at {target.loc}")
        dims = len(decl.dimensions or [])
        packed = dims if getattr(decl, "packed_only", False) else getattr(decl, "packed_dim_count", 0)
        unpacked = dims - packed
        if depth > unpacked:
            if packed or depth > unpacked + 1:
                raise ValueError(f"an assignment in an expression to {target!r} is not supported, at {target.loc}")
            return  # (a bit select: one unsigned bit)
        if packed:
            raise ValueError(f"an assignment in an expression to {target!r} is not supported, at {target.loc}")
        kind = _kind_name(decl)
        func.return_kind = kind
        func.return_type = getattr(decl, "type_name", None)
        func.signed = bool(decl.signed)
        if decl.width is not None:
            func.return_range = copy.deepcopy(decl.width)
        elif kind in INTEGER_ATOM_WIDTHS:
            bits = INTEGER_ATOM_WIDTHS[kind]
            func.return_range = Range(Literal(bits - 1, width=32), Literal(0, width=32))


def _kind_name(decl: Any) -> str | None:
    if isinstance(decl, Variable):
        return decl.kind.value
    if isinstance(decl, Port):
        return decl.data_type
    return None


def _update(node: AssignExpr) -> BlockingAssign:
    """The assignment *node* makes, as a statement."""
    target = copy.deepcopy(node.target)
    if node.op in ("++", "--"):
        value: Expression = BinaryOp(node.op[0], copy.deepcopy(node.target), Literal(1))
    elif node.op == "=":
        value = node.value  # type: ignore[assignment]
    else:
        value = BinaryOp(node.op[:-1], copy.deepcopy(node.target), node.value)  # type: ignore[arg-type]
    return BlockingAssign(target, value, loc=node.loc)


def _names(expr: Expression) -> set[str]:
    return {n.name for n in expr.walk() if isinstance(n, Identifier) and not n.hierarchy}


def _same(a: Expression, b: Expression) -> bool:
    return a.to_dict() == b.to_dict()
