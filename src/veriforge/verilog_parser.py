from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lark import Lark, Token
from lark.exceptions import UnexpectedInput
from lark.reconstruct import Reconstructor

from .preprocessor import strip_parser_blocking_directives
from .syntax_errors import from_lark, terminal_names

if TYPE_CHECKING:
    from .preprocessor import LineMap


# cm:1c7a4e
class VerilogParser:
    def __init__(
        self,
        transformer: Any = None,
        parser: str = "earley",
        start: str | None = None,
        debug: bool = False,
    ) -> None:
        if transformer:
            raise ValueError(
                "Transformer is only compatible with the LALR parser, which does not support the Verilog EBNF grammar."
            )

        self._terminals: dict[str, str | None] | None = None
        with open(Path(__file__).parent.absolute() / "lark_file" / "verilog.lark", encoding="utf-8") as f:
            if transformer:
                self.parser = Lark(
                    f,
                    parser=parser,
                    transformer=transformer,
                    propagate_positions=True,
                    start=start,
                )
            else:
                self.parser = Lark(
                    f,
                    parser=parser,
                    propagate_positions=True,
                    start=start,
                    debug=debug,
                    keep_all_tokens=False,
                    maybe_placeholders=False,
                )

    # cm:d5f3b8
    def build_tree(
        self,
        text: str | Path | None = None,
        *,
        source_file: str | Path | None = None,
        line_map: LineMap | None = None,
    ) -> Any:
        """Build AST from *text* (string or file path).

        A parse failure raises `VerilogSyntaxError` (a Lark ``UnexpectedInput``)
        with a readable message, located in *source_file* (or the file *text*
        names), through *line_map* when *text* was preprocessed.
        """
        if isinstance(text, Path):
            source_file = source_file or text
            with open(file=text, encoding="utf-8") as f:
                netlist = f.read()
        elif isinstance(text, str):
            netlist = text
        else:
            raise TypeError(f"input to parser expects str or Path, got {type(text).__name__!r}")

        netlist = strip_parser_blocking_directives(netlist)
        try:
            tree = self.parser.parse(netlist)
        except UnexpectedInput as exc:
            if self._terminals is None:
                self._terminals = terminal_names(self.parser)
            raise from_lark(
                exc,
                netlist,
                terminals=self._terminals,
                source_file=str(source_file) if source_file is not None else None,
                line_map=line_map,
            ) from exc
        attach_assertion_source(tree, netlist)
        if "\\" in netlist:
            unescape_simple_identifiers(tree)
        return tree

    def reconstruct(self, tree: Any = None) -> str:
        """Reconstruct Verilog source text from a parse tree."""
        new_verilog = Reconstructor(self.parser, term_subs=_FILTERED_TERMINAL_TEXT).reconstruct(tree)
        return new_verilog


_SIMPLE_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


def unescape_simple_identifiers(tree: Any) -> None:  # cm:e4b9d2
    """Rename each escaped identifier of *tree* that is a simple one but for
    its backslash (``\\cpu3 ``) to that simple identifier: the two name the
    same object (IEEE 1364-2005 3.7.1). It was a different name, so ``cpu3 =
    1`` left ``\\cpu3`` x (ivtest escape3). An escaped keyword (``\\begin``)
    stays escaped."""
    from .dsl._varname import VERILOG_KEYWORDS  # noqa: PLC0415

    for node in tree.iter_subtrees():
        for i, child in enumerate(node.children):
            if (
                isinstance(child, Token)
                and child.value.startswith("\\")
                and _SIMPLE_IDENTIFIER.fullmatch(child.value[1:])
                and child.value[1:] not in VERILOG_KEYWORDS
            ):
                node.children[i] = Token.new_borrow_pos(child.type, child.value[1:], child)


# Parse-tree nodes kept as their source text (concurrent assertions, property
# and sequence declarations; model/assertions.py), and a cheap test for them.
_OPAQUE_ASSERTION_NODES = frozenset(
    {"concurrent_assertion_item", "procedural_assertion_statement", "assertion_item_declaration", "default_disable_iff"}
)
_ASSERTION_WORDS = re.compile(r"\b(?:property|sequence|iff)\b")
ASSERTION_SOURCE = "ASSERTION_SOURCE"


def attach_assertion_source(tree: Any, text: str) -> None:  # cm:1f6c3a
    """Append the source text of each opaque assertion node of *tree* (parsed
    from *text*) to its children, as an ``ASSERTION_SOURCE`` token: the model
    builder keeps it, since the tree has lost the anonymous tokens."""
    if not _ASSERTION_WORDS.search(text):
        return
    for node in tree.iter_subtrees():
        if node.data in _OPAQUE_ASSERTION_NODES and not node.meta.empty:
            node.children.append(Token(ASSERTION_SOURCE, text[node.meta.start_pos : node.meta.end_pos]))


# Text for the grammar's filtered-out regex terminals, which the reconstructor
# can't regenerate ("Reconstructing regexps not supported"). It can't tell
# whether an optional one was there either, so it emits this text wherever
# one may be: a space (an end label, `timeunit` declarations and a default
# `unsigned` are dropped; the space keeps `end endmodule` apart), and
# `logic` after a net type (`wire logic` is a 4-state `wire` either way).
_FILTERED_TERMINAL_TEXT = {
    "_END_LABEL": lambda _sym: " ",
    "_TIMEUNITS": lambda _sym: " ",
    "_KW_UNSIGNED": lambda _sym: " ",
    "_KW_LOGIC": lambda _sym: "logic",
}


verilog_parser = VerilogParser
"""Alias preserved for backward compatibility with external callers."""


@functools.cache
def expression_parser() -> VerilogParser:
    """A shared parser for one expression (``start="expression"``): building
    one compiles the grammar, seconds each -- once per struct-array field
    access when lowering a design (`sv_functions._struct_array_field`), it
    took minutes on the pulp AXI crossbars."""
    return VerilogParser(start="expression")
