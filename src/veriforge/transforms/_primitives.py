"""Build a `Primitive` from a ``udp_declaration`` parse tree (IEEE 1364-2005 8)."""

from __future__ import annotations

from lark import Token, Tree

from veriforge.model.primitives import Primitive, UdpRow

from ._tree_utils import _loc_from_tree


def _text(tree: Tree | Token) -> str:
    if isinstance(tree, Token):
        return str(tree)
    return "".join(str(t) for t in tree.scan_values(lambda v: isinstance(v, Token)))


def _init_digit(tree: Tree, where: str) -> str:
    """``1'b1``, ``1``, ``1'bx`` -> ``1``, ``1``, ``x``."""
    text = _text(tree).replace(" ", "").lower()
    digit = text[-1:]
    if digit not in ("0", "1", "x") or not (text in ("0", "1") or text.startswith("1'b")):
        raise ValueError(f"primitive{where}: initial value {text!r} is not 0, 1 or x (1'b0, 1'b1, 1'bx)")
    return digit


def _inputs(tree: Tree) -> tuple[str, ...]:
    """A ``level_input_list``/``edge_input_list``'s symbols; an edge as
    ``(vw)`` or its letter."""
    out: list[str] = []
    for child in tree.children:
        if not isinstance(child, Tree):
            continue
        if child.data == "edge_indicator":
            parts = [_text(c).lower() for c in child.children if isinstance(c, Tree)]
            out.append(parts[0] if len(parts) == 1 else f"({''.join(parts)})")
        else:
            out.append(_text(child).lower())
    return tuple(out)


def _row(entry: Tree) -> UdpRow:
    inputs: tuple[str, ...] = ()
    current: str | None = None
    output = "x"
    for child in entry.children:
        if not isinstance(child, Tree):
            continue
        if child.data == "seq_input_list":
            inputs = _inputs(next(c for c in child.children if isinstance(c, Tree)))
        elif child.data == "level_input_list":
            inputs = _inputs(child)
        elif child.data == "current_state":
            current = _text(child).lower()
        elif child.data in ("next_state", "output_symbol"):
            output = _text(child).lower()
    return UdpRow(inputs, current, output)


# cm:2f9c60
def build_primitive(tree: Tree, source_file: str | None) -> Primitive:
    """The `Primitive` a ``udp_declaration`` declares; raises ValueError for a
    table row whose width doesn't match the inputs."""
    loc = _loc_from_tree(tree, source_file)
    name = ""
    ports: list[str] = []
    is_reg = False
    initial: str | None = None
    rows: list[UdpRow] = []
    sequential = False
    where = ""
    declared: dict[str, str] = {}  # (name -> "output"/"input": orders an ANSI port list)
    for child in tree.children:
        if isinstance(child, Token):
            if child.type == "UDP_IDENTIFIER":
                name = str(child)
                where = f" `{name}`" + (f" at {loc}" if loc and loc.line else "")
            continue
        if child.data == "udp_port_list":
            ports = [str(t) for t in child.children if isinstance(t, Token)]
            continue
        declarations = child.children if child.data in ("udp_declaration_port_list", "udp_port_declaration") else []
        for decl in declarations:
            if not isinstance(decl, Tree):
                continue
            tokens = [c for c in decl.children if isinstance(c, Token)]
            if decl.data == "udp_output_declaration":
                port = str(tokens[-1])
                declared.setdefault(port, "output")
                is_reg = is_reg or any(t.type == "KW_REG" for t in tokens)
                value = next(
                    (c for c in decl.children if isinstance(c, Tree) and c.data == "constant_expression"), None
                )
                if value is not None:
                    initial = _init_digit(value, where)
                if child.data == "udp_declaration_port_list":
                    ports.append(port)
            elif decl.data == "udp_input_declaration":
                names: list[str] = []
                for lst in decl.children:
                    if isinstance(lst, Tree) and lst.data == "list_of_port_identifiers":
                        names = [str(t) for t in lst.scan_values(lambda v: isinstance(v, Token))]
                for port in names:
                    declared.setdefault(port, "input")
                    if child.data == "udp_declaration_port_list":
                        ports.append(port)
            elif decl.data == "udp_reg_declaration":
                is_reg = True
        if child.data == "udp_body":
            body = next(c for c in child.children if isinstance(c, Tree))
            sequential = body.data == "sequential_body"
            for item in body.children:
                if not isinstance(item, Tree):
                    continue
                if item.data == "udp_initial_statement":
                    initial = _init_digit(next(c for c in item.children if isinstance(c, Tree)), where)
                elif item.data in ("combinational_entry", "sequential_entry"):
                    rows.append(_row(item))
    sequential = sequential or is_reg
    if len(ports) < 2:  # noqa: PLR2004
        raise ValueError(f"primitive{where}: it needs an output and at least one input")
    for row in rows:
        if len(row.inputs) != len(ports) - 1:
            raise ValueError(
                f"primitive{where}: table row `{' '.join(row.inputs)}` has {len(row.inputs)} inputs, not {len(ports) - 1}"
            )
        if sum(len(s) != 1 or s in "rfpn*" for s in row.inputs) > 1:
            raise ValueError(f"primitive{where}: table row `{' '.join(row.inputs)}` has more than one edge")
    return Primitive(name, ports, rows, sequential=sequential, initial=initial, loc=loc)
