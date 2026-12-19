"""Behavioral and procedural statement helpers for model transforms."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
import warnings

from lark import Token, Tree

from ..model.assertions import ImmediateAssertion
from ..model.assignments import ContinuousAssign
from ..model.base import SourceLocation
from ..model.behavioral import AlwaysBlock, FinalBlock, InitialBlock, SensitivityType
from ..model.expressions import AssignExpr, BinaryOp, EmptyArgument, Expression, Identifier, Literal, TimeLiteral
from ..model.statements import (
    WaitForkStatement,
    ProceduralContinuousAssign,
    BlockingAssign,
    CaseItem,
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
    SeqBlock,
    SensitivityEdge,
    Statement,
    SystemTaskCall,
    TaskEnable,
    WaitStatement,
    WhileLoop,
    DoWhileLoop,
    ForeachLoop,
    ReturnStatement,
    BreakStatement,
    ContinueStatement,
)
from ..model.parameters import Parameter
from ..model.variables import Variable
from ._assertions import extract_procedural_assertion
from ._tree_utils import _collect_real_number_text, _collect_text, _loc_from_tree

BuildExpressionFn = Callable[[Tree, str | None], Expression]
BuildHierarchicalIdentifierFn = Callable[[Tree, str | None], Identifier]
BuildLvalueFn = Callable[[Tree, str | None], Expression]
ExtractBlockItemVariablesFn = Callable[[Tree, str | None], list[Variable]]
ExtractBlockItemParametersFn = Callable[[Tree, str | None], list[Parameter]]
ExtractNetAssignmentFn = Callable[[Tree, str | None], ContinuousAssign | None]
TokenToExpressionFn = Callable[[Token, str | None], Expression]

_ELSE = "else"
_CASE_TYPES = frozenset({"case", "casex", "casez"})
_LOOP_TYPES = frozenset({"for", "while", "forever", "repeat", "do", "foreach"})
_POSEDGE = "posedge"
_NEGEDGE = "negedge"
_EDGE = "edge"
_LEVEL = "level"
_DEFAULT = "default"
_FOR_MIN_ASSIGNMENTS = 2


@dataclass(frozen=True)
class _StatementCallbacks:
    build_expression: BuildExpressionFn
    build_hierarchical_identifier: BuildHierarchicalIdentifierFn
    build_net_lvalue: BuildLvalueFn
    build_variable_lvalue: BuildLvalueFn
    extract_block_item_variables: ExtractBlockItemVariablesFn
    extract_block_item_parameters: ExtractBlockItemParametersFn
    extract_net_assignment: ExtractNetAssignmentFn
    token_to_expression: TokenToExpressionFn


def _extract_always_construct(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> AlwaysBlock | None:
    """Extract an AlwaysBlock from an always_construct parse tree."""
    loc = _loc_from_tree(tree, source_file)
    stmt_tree = _find_child_tree(tree, "statement")
    if stmt_tree is None:
        return None

    sensitivity_list: list[SensitivityEdge] = []
    sensitivity_type: SensitivityType | None = None
    body_tree: Tree | None = None

    body: Statement | None = None
    inner = _unwrap_statement(stmt_tree)
    if inner is not None and inner.data == "procedural_timing_control_statement":
        if _has_delay_control(inner):
            body = _extract_procedural_timing_control_statement(inner, source_file, callbacks)
            sensitivity_type = SensitivityType.UNKNOWN
        else:
            sensitivity_list, body_tree = _extract_event_controlled_always_parts(inner, source_file, callbacks)
            body = _extract_statement_from_tree(body_tree, source_file, callbacks) if body_tree else None
    else:
        body_tree = stmt_tree
        body = _extract_statement_from_tree(body_tree, source_file, callbacks)
        # A bare `always begin ... end` (a clock generator) has no event list,
        # as `always #5 ...` hasn't: it was COMBINATIONAL, the same as
        # `always @* begin ... end`, so a formatter wrote it as `always @(*)`
        # and the engines told the two apart only by the timing in the body.
        sensitivity_type = SensitivityType.UNKNOWN

    if body is None:
        return None

    if sensitivity_type is None:
        sensitivity_type = _classify_sensitivity(sensitivity_list)

    return AlwaysBlock(
        body=body,
        sensitivity_list=sensitivity_list,
        sensitivity_type=sensitivity_type,
        loc=loc,
    )


def _find_child_tree(tree: Tree, data: str) -> Tree | None:
    for child in tree.children:
        if isinstance(child, Tree) and child.data == data:
            return child
    return None


def _has_delay_control(tree: Tree) -> bool:
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "procedural_timing_control":
            for tc_child in child.children:
                if isinstance(tc_child, Tree) and tc_child.data == "delay_control":
                    return True
    return False


def _extract_event_controlled_always_parts(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> tuple[list[SensitivityEdge], Tree | None]:
    sensitivity_list: list[SensitivityEdge] = []
    body_tree: Tree | None = None
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "procedural_timing_control":
                sensitivity_list = _extract_sensitivity_from_timing_control(child, source_file, callbacks)
            elif child.data == "statement_or_null":
                body_tree = child
    return sensitivity_list, body_tree


def _extract_always_comb_construct(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> AlwaysBlock | None:
    """Extract an AlwaysBlock from an always_comb_construct parse tree."""
    loc = _loc_from_tree(tree, source_file)
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "statement":
            body = _extract_statement_from_tree(child, source_file, callbacks)
            if body:
                return AlwaysBlock(
                    body=body,
                    sensitivity_list=[],
                    sensitivity_type=SensitivityType.COMBINATIONAL,
                    keyword="always_comb",
                    loc=loc,
                )
    return None


def _extract_always_ff_construct(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> AlwaysBlock | None:
    """Extract an AlwaysBlock from an always_ff_construct parse tree."""
    loc = _loc_from_tree(tree, source_file)
    sensitivity_list: list[SensitivityEdge] = []
    body = None
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "event_expression":
                _collect_sensitivity_edges(child, source_file, sensitivity_list, callbacks)
            elif child.data == "statement":
                body = _extract_statement_from_tree(child, source_file, callbacks)
    if body is None:
        return None
    return AlwaysBlock(
        body=body,
        sensitivity_list=sensitivity_list,
        sensitivity_type=SensitivityType.SEQUENTIAL,
        keyword="always_ff",
        loc=loc,
    )


def _extract_always_latch_construct(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> AlwaysBlock | None:
    """Extract an AlwaysBlock from an always_latch_construct parse tree."""
    loc = _loc_from_tree(tree, source_file)
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "statement":
            body = _extract_statement_from_tree(child, source_file, callbacks)
            if body:
                return AlwaysBlock(
                    body=body,
                    sensitivity_list=[],
                    # (Combinational to every engine -- an inferred
                    # sensitivity; as LATCH it had none, and never ran.)
                    sensitivity_type=SensitivityType.COMBINATIONAL,
                    keyword="always_latch",
                    loc=loc,
                )
    return None


def _extract_initial_construct(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> InitialBlock | None:
    """Extract an InitialBlock from an initial_construct parse tree, or a
    FinalBlock from a final_construct one."""
    loc = _loc_from_tree(tree, source_file)
    kind = FinalBlock if tree.data == "final_construct" else InitialBlock

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "statement":
            body = _extract_statement_from_tree(child, source_file, callbacks)
            if body:
                return kind(body=body, loc=loc)

    return None


def _extract_sensitivity_from_timing_control(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> list[SensitivityEdge]:
    """Extract sensitivity edges from a procedural_timing_control node."""
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "event_control":
            return _extract_event_control(child, source_file, callbacks)
    return []


def _extract_event_control(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> list[SensitivityEdge]:
    """Extract sensitivity edges from event_control."""
    event_expr_children = [c for c in tree.children if isinstance(c, Tree) and c.data == "event_expression"]
    if not event_expr_children:
        # (`@ name`, no parentheses: a level event on *name*. It used to be
        # dropped, so `always @ e x = ~x;` was taken for `@*`.)
        for child in tree.children:
            if isinstance(child, Tree) and child.data == "hierarchical_event_identifier":
                ident = callbacks.build_hierarchical_identifier(child, source_file)
                return [SensitivityEdge(edge=_LEVEL, signal=ident, loc=_loc_from_tree(tree, source_file))]
        return []
    edges: list[SensitivityEdge] = []
    for expr_tree in event_expr_children:
        _collect_sensitivity_edges(expr_tree, source_file, edges, callbacks)
    return edges


def _collect_sensitivity_edges(
    tree: Tree,
    source_file: str | None,
    edges: list[SensitivityEdge],
    callbacks: _StatementCallbacks,
) -> None:
    """Recursively collect SensitivityEdge from an event_expression tree."""
    sub_events = [child for child in tree.children if isinstance(child, Tree) and child.data == "event_expression"]
    if sub_events:
        for sub in sub_events:
            _collect_sensitivity_edges(sub, source_file, edges, callbacks)
        return

    edge_type = _LEVEL
    signal_tree: Tree | None = None
    condition_tree: Tree | None = None

    for child in tree.children:
        if isinstance(child, Token):
            token_str = str(child).lower()
            if token_str == _POSEDGE:
                edge_type = _POSEDGE
            elif token_str == _NEGEDGE:
                edge_type = _NEGEDGE
            elif token_str == _EDGE:
                edge_type = _EDGE
        elif isinstance(child, Tree) and child.data == "expression":
            if signal_tree is None:
                signal_tree = child
            else:
                condition_tree = child  # (`posedge clk iff en`)

    if signal_tree is not None:
        signal = callbacks.build_expression(signal_tree, source_file)
        condition = callbacks.build_expression(condition_tree, source_file) if condition_tree is not None else None
        loc = _loc_from_tree(tree, source_file)
        if edge_type == _EDGE:  # `@(edge e)` is `@(posedge e or negedge e)` (IEEE 1800 9.4.2)
            edges.append(SensitivityEdge(edge=_POSEDGE, signal=signal, condition=condition, loc=loc))
            edges.append(
                SensitivityEdge(
                    edge=_NEGEDGE, signal=copy.deepcopy(signal), condition=copy.deepcopy(condition), loc=loc
                )
            )
            return
        edges.append(SensitivityEdge(edge=edge_type, signal=signal, condition=condition, loc=loc))


def _classify_sensitivity(edges: list[SensitivityEdge]) -> SensitivityType:
    """Classify sensitivity type from edge list."""
    if not edges:
        return SensitivityType.COMBINATIONAL

    has_edge = any(e.edge in (_POSEDGE, _NEGEDGE) for e in edges)
    has_level = any(e.edge == _LEVEL for e in edges)

    if has_edge and not has_level:
        return SensitivityType.SEQUENTIAL
    if has_level and not has_edge:
        return SensitivityType.COMBINATIONAL
    if has_edge and has_level:
        return SensitivityType.SEQUENTIAL
    return SensitivityType.UNKNOWN


_UNWRAPPABLE_STATEMENT_KINDS = ("statement", "statement_or_null", "matched_statement", "matched_statement_or_null")


def _unwrap_statement(tree: Tree) -> Tree | None:
    """Unwrap a statement tree to find the inner semantic node.

    ``matched_statement``/``matched_statement_or_null`` are the dangling-else
    disambiguation's "closed" twins of ``statement``/``statement_or_null``
    (see the grammar's own comment above ``statement_or_null``) -- they wrap
    exactly the same way, so they're unwrapped exactly the same way.
    """
    if tree.data in ("statement", "matched_statement"):
        for child in tree.children:
            if isinstance(child, Tree) and child.data != "attribute_instance":
                return child
    elif tree.data in ("statement_or_null", "matched_statement_or_null"):
        for child in tree.children:
            if isinstance(child, Tree) and child.data in ("statement", "matched_statement"):
                return _unwrap_statement(child)
            if isinstance(child, Tree):
                return child
    return tree if tree.data not in _UNWRAPPABLE_STATEMENT_KINDS else None


def _extract_statement_from_tree(  # noqa: PLR0911, PLR0912
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> Statement | None:
    """Extract a Statement from a parse tree node."""
    if tree.data in _UNWRAPPABLE_STATEMENT_KINDS:
        inner = _unwrap_statement(tree)
        if inner is None:
            return None
        return _extract_statement_from_tree(inner, source_file, callbacks)

    if tree.data == "blocking_assignment":
        return _extract_blocking_assignment(tree, source_file, callbacks)
    if tree.data == "nonblocking_assignment":
        return _extract_nonblocking_assignment(tree, source_file, callbacks)
    if tree.data == "seq_block":
        return _extract_seq_block(tree, source_file, callbacks)
    if tree.data == "par_block":
        return _extract_par_block(tree, source_file, callbacks)
    # `matched_conditional_statement`/`matched_loop_statement`/
    # `matched_procedural_timing_control_statement`/`matched_wait_statement`
    # are the dangling-else disambiguation's "closed" twins (see the
    # grammar's comment above `statement_or_null`) -- same shape, so the
    # same extractor handles both (its internal child-tree-name checks
    # accept either name; see e.g. `_extract_conditional_statement` below).
    if tree.data in ("conditional_statement", "matched_conditional_statement"):
        return _extract_conditional_statement(tree, source_file, callbacks)
    if tree.data == "case_statement":
        return _extract_case_statement(tree, source_file, callbacks)
    if tree.data in ("loop_statement", "matched_loop_statement"):
        return _extract_loop_statement(tree, source_file, callbacks)
    if tree.data == "system_task_enable":
        return _extract_system_task_enable(tree, source_file, callbacks)
    if tree.data == "task_enable":
        return _extract_task_enable(tree, source_file, callbacks)
    if tree.data == "disable_statement":
        return _extract_disable_statement(tree, source_file, callbacks)
    if tree.data == "wait_fork_statement":
        return WaitForkStatement(loc=_loc_from_tree(tree, source_file))
    if tree.data == "event_trigger":
        return _extract_event_trigger(tree, source_file, callbacks)
    if tree.data in ("wait_statement", "matched_wait_statement"):
        return _extract_wait_statement(tree, source_file, callbacks)
    if tree.data in ("procedural_timing_control_statement", "matched_procedural_timing_control_statement"):
        return _extract_procedural_timing_control_statement(tree, source_file, callbacks)
    if tree.data == "procedural_continuous_assignments":
        return _extract_procedural_continuous_assignment(tree, source_file, callbacks)
    if tree.data == "return_statement":
        # (Anywhere but a function's top level, it used to be dropped: `if (c)
        # return 1;` lost the return, and the next statement became the if's body.)
        value = next((callbacks.build_expression(c, source_file) for c in tree.children if isinstance(c, Tree)), None)
        return ReturnStatement(value, loc=_loc_from_tree(tree, source_file))
    if tree.data == "break_statement":
        return BreakStatement(loc=_loc_from_tree(tree, source_file))
    if tree.data == "procedural_assertion_statement":
        inner = next(c for c in tree.children if isinstance(c, Tree))
        if inner.data == "immediate_assertion_statement":
            return _extract_immediate_assertion(inner, source_file, callbacks)
        return extract_procedural_assertion(tree, source_file)
    if tree.data == "continue_statement":
        return ContinueStatement(loc=_loc_from_tree(tree, source_file))

    return None


def _extract_intra_assignment_timing(
    tree: Tree, source_file: str | None, callbacks: _StatementCallbacks
) -> Statement | None:
    """The intra-assignment timing control of an assignment (`b = #5 a`,
    `q <= @(posedge clk) d`, `x = repeat (3) @(posedge clk) y`), body-less;
    it used to be dropped with a warning."""
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "delay_or_event_control":
            loc = _loc_from_tree(child, source_file)
            count: Expression | None = None
            for part in child.children:
                if isinstance(part, Tree) and part.data == "expression":
                    count = callbacks.build_expression(part, source_file)
            for part in child.children:
                if isinstance(part, Tree) and part.data == "delay_control":
                    return DelayControl(delay=_extract_delay_control_value(part, source_file, callbacks), loc=loc)
                if isinstance(part, Tree) and part.data == "event_control":
                    event = EventControl(events=_extract_event_control(part, source_file, callbacks), loc=loc)
                    return event if count is None else RepeatLoop(count, event, loc=loc)
    return None


def _extract_blocking_assignment(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> BlockingAssign:
    """Extract BlockingAssign from blocking_assignment tree.

    An operator assignment (`cnt += v[i]`) becomes `cnt = cnt + v[i]`. The
    operator token used to be ignored, so every statement-level `+=`, `-=`,
    `|=`, `<<=` ... ran as a plain `=` in all engines (a popcount loop
    counted only its last bit; only `for` steps, via `variable_assignment`,
    applied it). A `cnt++;`/`++cnt;` statement becomes `cnt = cnt + 1`.
    """
    lhs: Expression | None = None
    rhs: Expression | None = None
    has_inc = False
    has_dec = False
    compound_op: str | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "variable_lvalue":
                lhs = callbacks.build_variable_lvalue(child, source_file)
            elif child.data == "expression":
                rhs = callbacks.build_expression(child, source_file)
        elif isinstance(child, Token):
            has_inc, has_dec, compound_op = _update_assignment_operator_flags(child, has_inc, has_dec, compound_op)

    intra = _extract_intra_assignment_timing(tree, source_file, callbacks)
    loc = _loc_from_tree(tree, source_file)
    lhs = lhs or Identifier("?")
    rhs = _apply_assignment_operator(lhs, rhs, has_inc, has_dec, compound_op)
    return BlockingAssign(
        lhs=lhs,
        rhs=rhs or Identifier("?"),
        intra=intra,
        op=_side_effect_operator(lhs, has_inc, has_dec, compound_op),
        loc=loc,
    )


def _extract_nonblocking_assignment(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> NonblockingAssign:
    """Extract NonblockingAssign from nonblocking_assignment tree."""
    lhs: Expression | None = None
    rhs: Expression | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "variable_lvalue":
                lhs = callbacks.build_variable_lvalue(child, source_file)
            elif child.data == "expression":
                rhs = callbacks.build_expression(child, source_file)

    intra = _extract_intra_assignment_timing(tree, source_file, callbacks)
    loc = _loc_from_tree(tree, source_file)
    return NonblockingAssign(
        lhs=lhs or Identifier("?"),
        rhs=rhs or Identifier("?"),
        intra=intra,
        loc=loc,
    )


def _extract_seq_block(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> SeqBlock:
    """Extract SeqBlock from seq_block tree."""
    name: str | None = None
    local_vars: list[Variable] = []
    params: list[Parameter] = []
    statements: list[Statement] = []
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "BLOCK_IDENTIFIER":
                name = name or str(child)  # (`lbl: begin` or `begin : lbl`)
        elif isinstance(child, Tree):
            if child.data == "block_item_declaration":
                local_vars.extend(callbacks.extract_block_item_variables(child, source_file))
                params.extend(callbacks.extract_block_item_parameters(child, source_file))
            elif child.data == "statement":
                stmt = _extract_statement_from_tree(child, source_file, callbacks)
                if stmt:
                    statements.append(stmt)

    return SeqBlock(statements=statements, local_vars=local_vars, params=params, name=name, loc=loc)


def _extract_par_block(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> ParBlock:
    """Extract ParBlock from par_block tree."""
    name: str | None = None
    local_vars: list[Variable] = []
    params: list[Parameter] = []
    statements: list[Statement] = []
    loc = _loc_from_tree(tree, source_file)

    join = "join"
    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "BLOCK_IDENTIFIER":
                name = name or str(child)  # (`lbl: begin` or `begin : lbl`)
            elif child.type in ("KW_JOIN_ANY", "KW_JOIN_NONE"):
                join = str(child)
        elif isinstance(child, Tree):
            if child.data == "block_item_declaration":
                local_vars.extend(callbacks.extract_block_item_variables(child, source_file))
                params.extend(callbacks.extract_block_item_parameters(child, source_file))
            elif child.data == "statement":
                stmt = _extract_statement_from_tree(child, source_file, callbacks)
                if stmt:
                    statements.append(stmt)

    return ParBlock(statements=statements, local_vars=local_vars, params=params, name=name, join=join, loc=loc)


def _extract_immediate_assertion(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> ImmediateAssertion:
    """``[label:] assert|assume|cover [#0|final] (e) action_block`` (IEEE 1800-2017 16.3)."""
    kind = "assert"
    label: str | None = None
    deferral: str | None = None
    condition: Expression = Identifier("?")
    pass_body: Statement | None = None
    fail_body: Statement | None = None
    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "BLOCK_IDENTIFIER":
                label = str(child)
            elif child.type in ("KW_ASSERT", "KW_ASSUME", "KW_COVER"):
                kind = str(child)
        elif child.data == "assertion_deferral":
            deferral = "final" if child.children else "#0"
        elif child.data == "expression":
            condition = callbacks.build_expression(child, source_file)
        elif child.data in ("statement_or_null", "matched_statement_or_null"):  # (cover)
            pass_body = _extract_statement_from_tree(child, source_file, callbacks)
        elif child.data == "assertion_action_block":
            seen_else = False
            for part in child.children:
                if isinstance(part, Token) and part.type == "KW_ELSE":
                    seen_else = True
                elif isinstance(part, Tree):
                    stmt = _extract_statement_from_tree(part, source_file, callbacks)
                    if seen_else:
                        fail_body = stmt
                    else:
                        pass_body = stmt
    return ImmediateAssertion(
        kind, condition, pass_body, fail_body, label=label, deferral=deferral, loc=_loc_from_tree(tree, source_file)
    )


def _extract_conditional_statement(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> IfStatement:
    """Extract IfStatement from conditional_statement/matched_conditional_statement tree.

    ``else if (...) ...`` chains fall out of ordinary recursion here (the
    else-branch's ``statement_or_null``/``matched_statement_or_null`` is
    itself just another ``conditional_statement``/``matched_conditional_statement``
    when the source has one), so no separate flattening pass is needed.
    """
    condition: Expression | None = None
    then_body: Statement | None = None
    else_body: Statement | None = None
    qualifier: str | None = None
    loc = _loc_from_tree(tree, source_file)

    seen_else = False
    for child in tree.children:
        if isinstance(child, Token) and str(child).lower() == _ELSE:
            seen_else = True
        elif isinstance(child, Tree):
            if child.data == "case_qualifier":
                qualifier = str(child.children[0])
            elif child.data == "expression" and condition is None:
                condition = callbacks.build_expression(child, source_file)
            elif child.data in ("statement_or_null", "matched_statement_or_null"):
                stmt = _extract_statement_from_tree(child, source_file, callbacks)
                if not seen_else:
                    then_body = stmt
                else:
                    else_body = stmt

    return IfStatement(
        condition=condition or Identifier("?"),
        then_body=then_body,
        else_body=else_body,
        qualifier=qualifier,
        loc=loc,
    )


def _extract_case_statement(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> CaseStatement:
    """Extract CaseStatement from case_statement tree."""
    case_type = "case"
    expression: Expression | None = None
    items: list[CaseItem] = []
    qualifier: str | None = None
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            token_str = str(child).lower()
            if token_str in _CASE_TYPES:
                case_type = token_str
        elif isinstance(child, Tree):
            if child.data == "case_qualifier":
                qualifier = str(child.children[0])
            elif child.data == "expression" and expression is None:
                expression = callbacks.build_expression(child, source_file)
            elif child.data == "case_item":
                items.append(_extract_case_item(child, source_file, callbacks))

    return CaseStatement(
        case_type=case_type,
        expression=expression or Identifier("?"),
        items=items,
        qualifier=qualifier,
        loc=loc,
    )


def _extract_case_item(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> CaseItem:
    """Extract CaseItem from case_item tree."""
    expressions: list[Expression] = []
    body: Statement | None = None
    is_default = False
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            if str(child).lower() == _DEFAULT:
                is_default = True
        elif isinstance(child, Tree):
            if child.data == "expression":
                expressions.append(callbacks.build_expression(child, source_file))
            elif child.data == "statement_or_null":
                body = _extract_statement_from_tree(child, source_file, callbacks)

    is_default, expressions = _normalize_default_case_item(is_default, expressions)
    return CaseItem(values=expressions if not is_default else None, body=body, is_default=is_default, loc=loc)


def _normalize_default_case_item(
    is_default: bool,
    expressions: list[Expression],
) -> tuple[bool, list[Expression]]:
    if is_default or len(expressions) != 1:
        return is_default, expressions

    expr = expressions[0]
    if isinstance(expr, Identifier) and expr.name == _DEFAULT:
        return True, []
    return is_default, expressions


# A loop's body: a statement, or (`for (...) ;`, `while (busy) ;`) a null one,
# an empty block (it did not parse).
_LOOP_BODY_KINDS = ("statement", "matched_statement", "statement_or_null", "matched_statement_or_null")


def _loop_body(tree: Tree, source_file: str | None, callbacks: _StatementCallbacks) -> Statement:
    body = _extract_statement_from_tree(tree, source_file, callbacks)
    return body if body is not None else SeqBlock(statements=[], loc=_loc_from_tree(tree, source_file))


def _extract_loop_statement(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> Statement:
    """Extract loop statement (for/while/forever/repeat) from loop_statement tree."""
    loc = _loc_from_tree(tree, source_file)
    loop_type = ""

    for child in tree.children:
        if isinstance(child, Token):
            token_str = str(child).lower()
            if token_str in _LOOP_TYPES:
                loop_type = token_str
                break  # (the leading keyword: `do ... while (c);` has both)

    if loop_type == "do":
        return _extract_do_while_loop(tree, source_file, loc, callbacks)
    if loop_type == "foreach":
        return _extract_foreach_loop(tree, source_file, loc, callbacks)
    if loop_type == "for":
        return _extract_for_loop(tree, source_file, loc, callbacks)
    if loop_type == "while":
        return _extract_while_loop(tree, source_file, loc, callbacks)
    if loop_type == "forever":
        return _extract_forever_loop(tree, source_file, loc, callbacks)
    if loop_type == "repeat":
        return _extract_repeat_loop(tree, source_file, loc, callbacks)

    return SeqBlock(loc=loc)


def _extract_for_loop(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> ForLoop:
    """Extract ForLoop from loop_statement with 'for' keyword."""
    var_assignments: list[BlockingAssign] = []
    condition: Expression | None = None
    body: Statement | None = None
    declares_var = False
    signed_var = False

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "variable_assignment":
                var_assignments.append(_extract_variable_assignment(child, source_file, callbacks))
            elif child.data == "for_variable_declaration":
                var_assignments.append(_extract_for_variable_declaration(child, source_file, callbacks))
                declares_var = True
                signed_var = _for_variable_declaration_is_signed(child)
            elif child.data == "for_step_assignment":
                var_assignments.extend(_extract_for_step_assignments(child, source_file, callbacks))
            elif child.data == "expression" and condition is None:
                condition = callbacks.build_expression(child, source_file)
            elif child.data in _LOOP_BODY_KINDS:
                body = _loop_body(child, source_file, callbacks)

    init = var_assignments[0] if var_assignments else BlockingAssign(Identifier("?"), Identifier("?"))
    update = (
        var_assignments[1]
        if len(var_assignments) >= _FOR_MIN_ASSIGNMENTS
        else BlockingAssign(Identifier("?"), Identifier("?"))
    )

    return ForLoop(
        init=init,
        condition=condition or Identifier("?"),
        update=update,
        body=body,
        declares_var=declares_var,
        signed_var=signed_var,
        loc=loc,
    )


def _for_variable_declaration_is_signed(tree: Tree) -> bool:
    words = [str(child) for child in tree.children if isinstance(child, Token)]
    has_int = any(word == "int" for word in words)
    has_unsigned = any(word == "unsigned" for word in words)
    has_integer = any(word == "integer" for word in words)
    return (has_int and not has_unsigned) or has_integer


def _extract_for_step_assignments(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> list[BlockingAssign]:
    assignments: list[BlockingAssign] = []
    for child in tree.children:
        if isinstance(child, Tree) and child.data == "variable_assignment":
            assignments.append(_extract_variable_assignment(child, source_file, callbacks))
    return assignments


def _extract_variable_assignment(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> BlockingAssign:
    """Extract a BlockingAssign from a variable_assignment tree."""
    lhs: Expression | None = None
    rhs: Expression | None = None
    has_inc = False
    has_dec = False
    compound_op: str | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "variable_lvalue":
                lhs = callbacks.build_variable_lvalue(child, source_file)
            elif child.data == "expression":
                rhs = callbacks.build_expression(child, source_file)
        elif isinstance(child, Token):
            has_inc, has_dec, compound_op = _update_assignment_operator_flags(child, has_inc, has_dec, compound_op)

    loc = _loc_from_tree(tree, source_file)
    if lhs is None:
        lhs = Identifier("?")

    rhs = _apply_assignment_operator(lhs, rhs, has_inc, has_dec, compound_op)
    op = _side_effect_operator(lhs, has_inc, has_dec, compound_op)
    return BlockingAssign(lhs=lhs, rhs=rhs or Identifier("?"), op=op, loc=loc)


def _side_effect_operator(lhs: Expression, has_inc: bool, has_dec: bool, compound_op: str | None) -> str | None:
    """The operator to keep on the BlockingAssign (its ``op``): only for a
    target with a side effect (``x[i++] += 2``), which the expanded form
    would evaluate twice."""
    if not any(isinstance(n, AssignExpr) for n in lhs.walk()):
        return None
    return "++" if has_inc else "--" if has_dec else compound_op


def _update_assignment_operator_flags(
    token: Token,
    has_inc: bool,
    has_dec: bool,
    compound_op: str | None,
) -> tuple[bool, bool, str | None]:
    op_text = str(token)
    if token.type == "OP_INC" or op_text == "++":
        return True, has_dec, compound_op
    if token.type == "OP_DEC" or op_text == "--":
        return has_inc, True, compound_op
    if token.type == "COMPOUND_ASSIGN":
        return has_inc, has_dec, op_text
    return has_inc, has_dec, compound_op


def _apply_assignment_operator(
    lhs: Expression,
    rhs: Expression | None,
    has_inc: bool,
    has_dec: bool,
    compound_op: str | None,
) -> Expression | None:
    if has_inc:
        return BinaryOp(op="+", left=copy.deepcopy(lhs), right=Literal(1))
    if has_dec:
        return BinaryOp(op="-", left=copy.deepcopy(lhs), right=Literal(1))
    if compound_op and rhs is not None:
        base_op = compound_op[:-1]
        return BinaryOp(op=base_op, left=copy.deepcopy(lhs), right=rhs)
    return rhs


def _extract_for_variable_declaration(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> BlockingAssign:
    """Extract a BlockingAssign from a for_variable_declaration tree."""
    var_name: str | None = None
    init_val: Expression | None = None

    for child in tree.children:
        if isinstance(child, Token) and child.type == "VARIABLE_IDENTIFIER":
            var_name = str(child)
        elif isinstance(child, Tree) and child.data == "expression":
            init_val = callbacks.build_expression(child, source_file)

    loc = _loc_from_tree(tree, source_file)
    return BlockingAssign(
        lhs=Identifier(var_name or "?"),
        rhs=init_val or Literal(0),
        loc=loc,
    )


def _extract_while_loop(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> WhileLoop:
    """Extract WhileLoop from loop_statement with 'while'."""
    condition: Expression | None = None
    body: Statement | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "expression" and condition is None:
                condition = callbacks.build_expression(child, source_file)
            elif child.data in _LOOP_BODY_KINDS:
                body = _loop_body(child, source_file, callbacks)

    return WhileLoop(condition=condition or Identifier("?"), body=body, loc=loc)


def _extract_do_while_loop(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> DoWhileLoop:
    """Extract DoWhileLoop from loop_statement with 'do'."""
    condition: Expression | None = None
    body: Statement | None = None
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "expression" and condition is None:
                condition = callbacks.build_expression(child, source_file)
            elif child.data in _LOOP_BODY_KINDS and body is None:
                body = _loop_body(child, source_file, callbacks)
    return DoWhileLoop(condition=condition or Identifier("?"), body=body, loc=loc)


def _extract_foreach_loop(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> ForeachLoop:
    """Extract ForeachLoop from loop_statement with 'foreach'."""
    array: Expression = Identifier("?")
    loop_vars: list[str | None] = []
    body: Statement | None = None
    for child in tree.children:
        if not isinstance(child, Tree):
            continue
        if child.data == "foreach_header":
            for part in child.children:
                if not isinstance(part, Tree):
                    continue
                if part.data == "hierarchical_identifier":
                    names = [str(t) for t in part.children if isinstance(t, Token)]
                    array = Identifier(names[-1], hierarchy=names[:-1] or None, loc=loc)
                elif part.data == "foreach_loop_vars":
                    for var in part.children:
                        tokens = [t for t in getattr(var, "children", []) if isinstance(t, Token)]
                        loop_vars.append(str(tokens[0]) if tokens else None)
        elif child.data in _LOOP_BODY_KINDS:
            body = _loop_body(child, source_file, callbacks)
    return ForeachLoop(array=array, loop_vars=loop_vars, body=body, loc=loc)


def _extract_forever_loop(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> ForeverLoop:
    """Extract ForeverLoop from loop_statement with 'forever'."""
    body: Statement | None = None

    for child in tree.children:
        if isinstance(child, Tree) and child.data in _LOOP_BODY_KINDS:
            body = _loop_body(child, source_file, callbacks)

    return ForeverLoop(body=body, loc=loc)


def _extract_repeat_loop(
    tree: Tree,
    source_file: str | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> RepeatLoop:
    """Extract RepeatLoop from loop_statement with 'repeat'."""
    count: Expression | None = None
    body: Statement | None = None

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "expression" and count is None:
                count = callbacks.build_expression(child, source_file)
            elif child.data in _LOOP_BODY_KINDS:
                body = _loop_body(child, source_file, callbacks)

    return RepeatLoop(count=count or Identifier("?"), body=body, loc=loc)


def _extract_system_task_enable(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> SystemTaskCall:
    """Extract SystemTaskCall from system_task_enable tree."""
    task_name = ""
    arguments: list[Expression] = []
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token):
            token_type = str(child.type) if hasattr(child, "type") else ""
            if "SYSTEM_TASK_IDENTIFIER" in token_type or str(child).startswith("$"):
                task_name = str(child)
        elif isinstance(child, Tree) and child.data == "expression":
            arguments.append(callbacks.build_expression(child, source_file))
        elif isinstance(child, Tree) and child.data == "system_task_argument":
            if child.children:
                arguments.append(callbacks.build_expression(child.children[0], source_file))
            else:
                arguments.append(EmptyArgument(loc=_loc_from_tree(tree, source_file)))

    # (An empty argument is kept for a display task, where it prints a space;
    # `$finish()` and the other tasks have none, as before.)
    if not task_name.startswith(_DISPLAY_TASK_PREFIXES) or all(isinstance(a, EmptyArgument) for a in arguments):
        arguments = [a for a in arguments if not isinstance(a, EmptyArgument)]
    return SystemTaskCall(task_name=task_name, arguments=arguments, loc=loc)


_DISPLAY_TASK_PREFIXES = (
    "$display", "$write", "$strobe", "$monitor", "$fdisplay", "$fwrite", "$fstrobe", "$fmonitor", "$swrite", "$sformat",
)  # fmt: skip


def _extract_task_enable(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> TaskEnable:
    """Extract TaskEnable from task_enable tree."""
    task_name = ""
    arguments: list[Expression] = []
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data in ("hierarchical_task_identifier", "hierarchical_identifier"):
                ident = callbacks.build_hierarchical_identifier(child, source_file)
                task_name = ident.full_name
            elif child.data == "scoped_task_identifier":  # (`pk::t(x);`: resolved by resolve_sv_imports)
                task_name = "::".join(str(t) for t in child.children if isinstance(t, Token))
            elif child.data == "expression":
                arguments.append(callbacks.build_expression(child, source_file))
        elif isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            task_name = str(child)

    return TaskEnable(task_name=task_name, arguments=arguments, loc=loc)


def _extract_disable_statement(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> DisableStatement:
    """Extract DisableStatement from disable_statement tree."""
    target = ""
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "hierarchical_block_identifier" and child.children:
            child = child.children[
                0
            ]  # (`disable fork;`: a keyword name parses only as a block identifier)  # noqa: PLW2901
        if isinstance(child, Tree) and child.data in ("hierarchical_task_identifier", "hierarchical_identifier"):
            ident = callbacks.build_hierarchical_identifier(child, source_file)
            target = ident.name
        elif isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            target = str(child)

    return DisableStatement(target=target, loc=loc)


def _extract_event_trigger(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> EventTrigger:
    """Extract EventTrigger from event_trigger tree."""
    event = ""
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "hierarchical_event_identifier":
            ident = callbacks.build_hierarchical_identifier(child, source_file)
            # (Keep the path: `-> sub.e` used to trigger a top-level `e`.)
            event = ".".join([*(ident.hierarchy or []), ident.name])
        elif isinstance(child, Token) and "IDENTIFIER" in str(child.type):
            event = str(child)

    return EventTrigger(event=event, loc=loc)


def _extract_wait_statement(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> WaitStatement:
    """Extract WaitStatement from wait_statement tree."""
    condition: Expression | None = None
    body: Statement | None = None
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "expression" and condition is None:
                condition = callbacks.build_expression(child, source_file)
            elif child.data in ("statement_or_null", "matched_statement_or_null"):
                body = _extract_statement_from_tree(child, source_file, callbacks)

    return WaitStatement(condition=condition or Identifier("?"), body=body, loc=loc)


def _extract_procedural_timing_control_statement(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> Statement:
    """Extract statement with timing control."""
    loc = _loc_from_tree(tree, source_file)
    body: Statement | None = None

    for child in tree.children:
        if isinstance(child, Tree) and child.data in ("statement_or_null", "matched_statement_or_null"):
            body = _extract_statement_from_tree(child, source_file, callbacks)

    for child in tree.children:
        if isinstance(child, Tree) and child.data == "procedural_timing_control":
            result = _extract_timing_control_statement_body(child, source_file, body, loc, callbacks)
            if result is not None:
                return result

    return body or SeqBlock(loc=loc)


def _extract_timing_control_statement_body(
    tree: Tree,
    source_file: str | None,
    body: Statement | None,
    loc: SourceLocation,
    callbacks: _StatementCallbacks,
) -> Statement | None:
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "delay_control":
                delay_expr = _extract_delay_control_value(child, source_file, callbacks)
                return DelayControl(delay=delay_expr, body=body, loc=loc)
            if child.data == "event_control":
                edges = _extract_event_control(child, source_file, callbacks)
                return EventControl(events=edges, body=body, loc=loc)
    return None


def _extract_delay_control_value(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> Expression:
    """Extract the delay expression from a delay_control tree."""
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "delay_value":
                return _build_delay_value(child, source_file, callbacks)
            if child.data == "mintypmax_expression":
                return callbacks.build_expression(child, source_file)

    text = _collect_text(tree)
    return Literal(value=text, original_text=text)


def _build_delay_value(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> Expression:
    """Build expression from a delay_value node."""
    for child in tree.children:
        if isinstance(child, Tree):
            if child.data == "unsigned_number":
                return _build_unsigned_delay_literal(child, source_file)
            if child.data == "real_number":
                return _build_real_delay_literal(child, source_file)
            return callbacks.build_expression(child, source_file)
        if isinstance(child, Token):
            if child.type == "TIME_LITERAL":
                return TimeLiteral(str(child), loc=_loc_from_tree(tree, source_file))
            if child.type == "DELAY_NUMBER":
                text = str(child)
                loc = _loc_from_tree(tree, source_file)
                digits = text.replace("_", "")
                if digits.isdigit():
                    return Literal(value=int(digits), original_text=text, loc=loc)
                return Literal(value=float(digits), original_text=text, loc=loc)
            if child.type == "REAL_NUMBER":
                text = str(child)
                loc = _loc_from_tree(tree, source_file)
                return Literal(value=float(text.replace("_", "")), original_text=text, loc=loc)
            return callbacks.token_to_expression(child, source_file)

    text = _collect_text(tree)
    return Literal(value=text, original_text=text)


def _build_unsigned_delay_literal(tree: Tree, source_file: str | None) -> Literal:
    text = _collect_text(tree)
    loc = _loc_from_tree(tree, source_file)
    try:
        return Literal(value=int(text), original_text=text, loc=loc)
    except ValueError:
        return Literal(value=text, original_text=text, loc=loc)


def _build_real_delay_literal(tree: Tree, source_file: str | None) -> Literal:
    text = _collect_real_number_text(tree)
    loc = _loc_from_tree(tree, source_file)
    try:
        return Literal(value=float(text.replace("_", "")), original_text=text, loc=loc)
    except ValueError:
        return Literal(value=text, original_text=text, loc=loc)


def _extract_procedural_continuous_assignment(
    tree: Tree,
    source_file: str | None,
    callbacks: _StatementCallbacks,
) -> ProceduralContinuousAssign:
    """Extract assign/deassign/force/release (procedural_continuous_assignments)."""
    kind = "assign"
    lhs: Expression | None = None
    rhs: Expression | None = None
    loc = _loc_from_tree(tree, source_file)

    for child in tree.children:
        if isinstance(child, Token) and child.type in ("KW_ASSIGN", "KW_DEASSIGN", "KW_FORCE", "KW_RELEASE"):
            kind = str(child).lower()
        elif isinstance(child, Tree):
            if child.data == "variable_assignment":
                stmt = _extract_variable_assignment(child, source_file, callbacks)
                lhs, rhs = stmt.lhs, stmt.rhs
            elif child.data == "variable_lvalue":
                lhs = callbacks.build_variable_lvalue(child, source_file)
            elif child.data == "net_lvalue":
                lhs = callbacks.build_net_lvalue(child, source_file)
            elif child.data == "net_assignment":
                ca = callbacks.extract_net_assignment(child, source_file)
                if ca:
                    lhs, rhs = ca.lhs, ca.rhs

    return ProceduralContinuousAssign(kind, lhs or Identifier("?"), rhs, loc=loc)
