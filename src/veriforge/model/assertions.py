"""Assertion model classes (IEEE 1800-2017 16).

Immediate assertions (``assert (e) pass; else fail;``, 16.3) are statements
with a meaning the simulator implements: :class:`ImmediateAssertion` is an
``IfStatement`` so that every pass and analysis that understands an ``if``
handles it, and the simulator lowers it to a plain ``if`` with the default
``$error`` as its else branch (``sim/jumps.lower_assertions``).

Concurrent assertions (``assert property (...)``), property and sequence
declarations and ``default disable iff`` are kept opaque, as their source
text, like specify blocks: the emitters write them back unchanged and the
simulator does not check them. :class:`AssertionItem` is the module (or
generate block) item; :class:`ProceduralAssertion` is a concurrent assertion
written inside an always or initial block, an empty ``SeqBlock`` to every
engine.
"""

from __future__ import annotations

from .base import SourceLocation, VerilogNode
from .expressions import Expression
from .statements import IfStatement, SeqBlock, Statement


class ImmediateAssertion(IfStatement):  # cm:5a8e2d
    """``[label:] assert|assume|cover [#0|final] (condition) [pass] [else fail]``.

    ``then_body`` is the pass statement and ``else_body`` the fail statement
    (``None`` when not written; ``cover`` has no fail statement). ``deferral``
    is ``None``, ``"#0"`` or ``"final"`` (16.4; simulated as immediate)."""

    __slots__ = ("deferral", "kind", "label")

    def __init__(  # noqa: PLR0913
        self,
        kind: str,
        condition: Expression,
        then_body: Statement | None = None,
        else_body: Statement | None = None,
        *,
        label: str | None = None,
        deferral: str | None = None,
        loc: SourceLocation | None = None,
    ):
        super().__init__(condition, then_body, else_body, loc=loc)
        self.kind = kind
        self.label = label
        self.deferral = deferral

    def __repr__(self) -> str:
        label = f"{self.label}: " if self.label else ""
        return f"ImmediateAssertion({label}{self.kind} {self.condition!r})"

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["type"] = "ImmediateAssertion"
        d["kind"] = self.kind
        if self.label:
            d["label"] = self.label
        if self.deferral:
            d["deferral"] = self.deferral
        return d


class AssertionItem(VerilogNode):  # cm:7c41b9
    """An opaque assertion item of a module, interface or generate block.

    ``kind`` is ``"assert property"``, ``"assume property"``, ``"cover
    property"``, ``"cover sequence"``, ``"restrict property"``,
    ``"property"``, ``"sequence"`` or ``"default disable iff"``; ``name`` is
    the assertion's label or the declared property's or sequence's name.
    ``source_text`` is the item as written (after preprocessing); ``reads``
    the identifiers it names, so analyses count its signals as read."""

    __slots__ = ("kind", "name", "reads", "source_text")

    def __init__(
        self,
        kind: str,
        source_text: str,
        *,
        name: str | None = None,
        reads: frozenset[str] = frozenset(),
        loc: SourceLocation | None = None,
    ):
        super().__init__(loc=loc)
        self.kind = kind
        self.name = name
        self.reads = reads
        self.source_text = source_text

    def __repr__(self) -> str:
        name = f" {self.name}" if self.name else ""
        return f"AssertionItem({self.kind}{name})"

    def _child_nodes(self) -> list[VerilogNode]:
        return []

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["type"] = "AssertionItem"
        d["kind"] = self.kind
        if self.name:
            d["name"] = self.name
        d["source_text"] = self.source_text
        return d


class ProceduralAssertion(SeqBlock):
    """A concurrent assertion inside procedural code (16.14.6), kept as its
    source text; ``kind`` and ``name`` as for :class:`AssertionItem`. It has
    no statements, so every engine runs it as an empty ``begin end``."""

    __slots__ = ("kind", "reads", "source_text")

    def __init__(
        self,
        kind: str,
        source_text: str,
        *,
        name: str | None = None,
        reads: frozenset[str] = frozenset(),
        loc: SourceLocation | None = None,
    ):
        super().__init__(name=name, loc=loc)
        self.kind = kind
        self.reads = reads
        self.source_text = source_text

    def __repr__(self) -> str:
        name = f" {self.name}" if self.name else ""
        return f"ProceduralAssertion({self.kind}{name})"

    def to_dict(self) -> dict:
        d = super().to_dict()
        d["type"] = "ProceduralAssertion"
        d["kind"] = self.kind
        d["source_text"] = self.source_text
        return d
