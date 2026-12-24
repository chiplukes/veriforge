"""Time 0's start order for edge-triggered always blocks (Icarus's).

The LRM leaves open whether an ``always @(posedge a)`` is already waiting
when an initial block's ``a = 1`` runs at time 0. Icarus starts processes
in source order (an instance's first, `elaborate.start_key`), except an
``always`` whose event control lists only levels, which waits from the
start: an edge-triggered one after ``initial begin rst = 1; ... end`` misses
that edge (ivtest pr3064375, pr1662508's ``always @(negedge clk)`` after
``clk = 0``), one before it catches it. Every engine starts the edge-triggered
blocks before any initial block, so each caught it.

`guard_late_edge_blocks` gives such a block Icarus's start: its body runs
only once ``__vf_t0_started`` is set, by a ``#0`` at time 0 -- after the
blocks before it ran to their first wait, before an ``initial #0 a = 1;``
(Icarus's blocks catch that). Only where the blocks writing its edge
variables all start before it, as initial blocks or always blocks with no
event control of their own, and none writes one nonblocking (Icarus's
block is waiting when it lands); anything else (a net, a continuous
driver, a write from a task or a later block) is left as it was.
"""

from __future__ import annotations

from veriforge.model.behavioral import AlwaysBlock, InitialBlock, SensitivityType
from veriforge.model.design import Module
from veriforge.model.expressions import FunctionCall, Identifier, Literal
from veriforge.model.statements import (
    BlockingAssign,
    DelayControl,
    IfStatement,
    NonblockingAssign,
    ProceduralContinuousAssign,
    SeqBlock,
    SystemTaskCall,
    TaskEnable,
)
from veriforge.model.variables import Variable, VariableKind

from .elaborate import start_key

STARTED_FLAG = "__vf_t0_started"
_EDGES = ("posedge", "negedge")


def _name(ident: Identifier) -> str:
    return ".".join([*ident.hierarchy, ident.name]) if ident.hierarchy else ident.name


# System tasks and functions that write an argument (a substring of the name).
_WRITING_SYSTEM = ("scanf", "fgets", "fread", "readmem", "sformat", "swrite", "plusargs", "random", "dist_", "cast")


def _written(node: object) -> set[str]:
    """Every name *node* may write, over-approximated: assignment targets
    (index names too) and any name passed to a task or to a system task or
    function that writes one (an output, a `$fscanf` target, a `$random`
    seed). A `$monitor` or `$display` only reads its arguments."""
    out: set[str] = set()
    for item in node.walk():  # type: ignore[attr-defined]
        targets = []
        if isinstance(item, (BlockingAssign, NonblockingAssign, ProceduralContinuousAssign)):
            targets = [item.lhs]
        elif isinstance(item, TaskEnable):
            targets = list(item.arguments or [])
        elif isinstance(item, (SystemTaskCall, FunctionCall)):
            name = (item.task_name if isinstance(item, SystemTaskCall) else item.name).lower()
            if name.startswith("$") and any(w in name for w in _WRITING_SYSTEM):
                targets = list(item.arguments or [])
        for target in targets:
            out |= {_name(n) for n in target.walk() if isinstance(n, Identifier)}
    return out


def _untriggered(block: AlwaysBlock) -> bool:
    """An ``always`` with no event control of its own (``always begin ...
    #5; end``): it runs at time 0 when it starts, not when woken."""
    return (
        block.keyword == "always"
        and not block.sensitivity_list
        and block.sensitivity_type is not SensitivityType.COMBINATIONAL
    )


# cm:5c8e2a
def guard_late_edge_blocks(module: Module) -> Module:
    """Start each edge-triggered always block of the flattened *module*
    that Icarus starts after an initial block as Icarus does (see the
    module docstring), in place."""
    initials = [b for b in module.initial_blocks if type(b) is InitialBlock]
    if not initials:
        return module
    variables = {v.name for v in module.variables}
    driven = {_name(n) for a in module.continuous_assigns for n in a.lhs.walk() if isinstance(n, Identifier)}
    subprogram_writes: set[str] = set()
    for sub in [*module.tasks, *module.functions]:
        subprogram_writes |= _written(sub)
    blocks: list[AlwaysBlock | InitialBlock] = [*module.always_blocks, *initials]
    writes = {id(b): _written(b) for b in blocks}
    nonblocking = {
        id(b): {
            _name(n)
            for s in b.walk()
            if isinstance(s, NonblockingAssign)
            for n in s.lhs.walk()
            if isinstance(n, Identifier)
        }
        for b in blocks
    }
    first_initial = min(start_key(b) for b in initials)
    late: list[AlwaysBlock] = []
    for block in module.always_blocks:
        events = block.sensitivity_list
        if not events or not any(e.edge in _EDGES for e in events):
            continue  # (a level-only list waits from the start, as in Icarus)
        if not all(isinstance(e.signal, Identifier) and e.condition is None for e in events):
            continue
        names = {_name(e.signal) for e in events}  # type: ignore[arg-type]
        if not names <= variables or names & driven or names & subprogram_writes:
            continue
        key = start_key(block)
        if key < first_initial:
            continue
        writers = [b for b in blocks if b is not block and writes[id(b)] & names]
        if not writers or not all(
            start_key(w) < key and (isinstance(w, InitialBlock) or _untriggered(w)) for w in writers
        ):
            continue
        if any(nonblocking[id(w)] & names for w in writers):
            continue  # (`initial a <= 1;`: Icarus's block is waiting by then)
        late.append(block)
    if not late:
        return module
    for block in late:
        block.body = IfStatement(Identifier(STARTED_FLAG), block.body)
    module.variables.append(Variable(STARTED_FLAG, VariableKind.BIT))
    arm = InitialBlock(
        SeqBlock([DelayControl(Literal(0, width=32), BlockingAssign(Identifier(STARTED_FLAG), Literal(1, width=1)))])
    )
    module.initial_blocks.insert(0, arm)  # (first: ahead of an `initial #0 a = 1;`)
    return module
