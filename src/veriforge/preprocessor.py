"""Verilog preprocessor — text-level directive processing.

Handles compiler directives before the Lark parser sees the source:
  `define, `undef, `ifdef, `ifndef, `else, `elsif, `endif,
  `include, `timescale, `resetall, `default_nettype, `pragma,
  `line, `celldefine, `endcelldefine, `nounconnected_drive,
  `unconnected_drive, `begin_keywords, `end_keywords, `__FILE__, `__LINE__

Also, as Icarus Verilog: escaped macro names (`` `define \\name ``, used as
`` `\\name ``); ``` ``NAME ``` in source text, the macro's expansion as a
string literal; comments inside a macro's arguments or a `` `define ``'s
parameter list (which may span lines without backslashes); white space,
newlines and comments between a macro's name and its ``(``; a macro used
after its `` `undef ``, which is empty (IEEE 1364-2005 19.3.2) with a
warning; and the Verilog-XL directives with no effect on simulation
(`` `protect ``, `` `suppress_faults ``, `` `delay_mode_path `` ...: see
`_IGNORED_DIRECTIVES`), skipped with a warning. Macros don't expand inside
string literals or comments.

Usage::

    from veriforge.preprocessor import preprocess, preprocess_file

    # Preprocess a string
    output = preprocess(source_text, defines={"SIMULATION": ""})

    # Preprocess a file (resolves `include relative to its directory)
    output = preprocess_file("rtl/top.v", defines={"__ICARUS__": ""})

    # Preprocess a file, get defines back for chaining
    output, final_defines = preprocess_file(
        "rtl/top.v",
        defines={"__ICARUS__": ""},
        return_defines=True,
    )
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

# Matches a preprocessor directive at the start of a (possibly indented) line.
# Group 1: directive name (e.g. "define", "ifdef")
# Group 2: rest of the line after the directive keyword
# re.DOTALL so (.*) captures across newlines from joined continuation lines.
_DIRECTIVE_RE = re.compile(r"^\s*`(\w+)\b(.*)", re.DOTALL)

# Matches a `define with optional value: `define NAME value...
# Group 1: macro name
# Group 2: optional parameter list "(arg1, arg2)" (no whitespace before paren)
# Group 3: macro body (may be empty, may have line continuations)
_DEFINE_RE = re.compile(r"^\s*(\w+)(\([^)]*\))?(?:\s+(.*))?$", re.DOTALL)
# An escaped name (`` `define \\name ``), which white space ends: a parameter
# list may follow that space (Icarus: `` `define \\quote (x) ``).
_ESCAPED_DEFINE_RE = re.compile(r"^\s*\\(\S+)(?:\s?(\([^)]*\)))?(?:\s+(.*))?$", re.DOTALL)
# A `define whose parameter list opens on its line.
_DEFINE_OPEN_PARAMS = re.compile(r"^\s*`define\s+\w+\(")

# Matches `include argument: "filename" or <filename>
_INCLUDE_RE = re.compile(r'^\s*(?:"([^"]+)"|<([^>]+)>)\s*$')

# Matches a macro invocation in source text: `NAME
# Avoids matching directives we handle specially.
_HANDLED_DIRECTIVES = frozenset(
    {
        "define",
        "undef",
        "ifdef",
        "ifndef",
        "else",
        "elsif",
        "endif",
        "include",
        "timescale",
        "resetall",
        "default_nettype",
        "pragma",
        "line",
        "celldefine",
        "endcelldefine",
        "unconnected_drive",
        "nounconnected_drive",
        "begin_keywords",
        "end_keywords",
    }
)

# Directives that do not contribute syntax the grammar needs to see and can be
# blanked safely before parsing even when full preprocessing is not enabled.
# (`timescale, `resetall, `unconnected_drive and `nounconnected_drive stay:
# the grammar reads them, for each module's time unit, `Module.timescale`, and
# its unconnected inputs' pull, `Module.unconnected_drive`. A `timescale it
# can't read, `timescale `U/1ps before macro expansion, is blanked as before.)
_KEPT_DIRECTIVES = frozenset({"timescale", "resetall", "unconnected_drive", "nounconnected_drive"})
_TIMESCALE_LINE = re.compile(r"\s*`timescale[ \t]+[0-9]+[ \t]*[a-z]+[ \t]*/[ \t]*[0-9]+[ \t]*[a-z]+")
_DRIVE_LINE = re.compile(r"\s*`unconnected_drive[ \t]+pull[01]\b")


def _kept_directive(line: str, name: str) -> bool:
    if name == "unconnected_drive":  # (`Module.unconnected_drive`)
        return _DRIVE_LINE.match(line) is not None
    return name in ("resetall", "nounconnected_drive") or (
        name == "timescale" and _TIMESCALE_LINE.match(line) is not None
    )


_PARSER_BLOCKING_DIRECTIVES = frozenset(
    {
        "default_nettype",
        "pragma",
        "line",
        "celldefine",
        "endcelldefine",
        "begin_keywords",
        "end_keywords",
    }
)

# Verilog-XL directives with no effect on simulation, skipped with a warning
# (as Icarus does): at the start of a line with the rest of the line,
# elsewhere alone (`module test `protect (`, ivtest pr478).
_IGNORED_DIRECTIVES = frozenset(
    {
        "protect",
        "endprotect",
        "suppress_faults",
        "nosuppress_faults",
        "enable_portfaults",
        "disable_portfaults",
        "delay_mode_distributed",
        "delay_mode_path",
        "delay_mode_unit",
        "delay_mode_zero",
        "default_decay_time",
        "default_trireg_strength",
        "accelerate",
        "noaccelerate",
        "autoexpand_vectornets",
        "expand_vectornets",
        "noexpand_vectornets",
        "remove_gatenames",
        "noremove_gatenames",
        "remove_netnames",
        "noremove_netnames",
        "uselib",
    }
)

# Maximum include depth to prevent infinite recursion
_MAX_INCLUDE_DEPTH = 64


class PreprocessorError(Exception):
    """Raised on unrecoverable preprocessor errors."""

    def __init__(self, message: str, file: str | None = None, line: int | None = None):
        self.file = file
        self.line = line
        loc = ""
        if file:
            loc += f"{file}"
        if line is not None:
            loc += f":{line}"
        if loc:
            message = f"{loc}: {message}"
        super().__init__(message)


def preprocess(  # noqa: PLR0913  # cm:8f2d5b
    source: str,
    *,
    defines: dict[str, str] | None = None,
    include_paths: list[str | Path] | None = None,
    source_file: str | None = None,
    strip_comments: bool = False,
    return_defines: bool = False,
    _depth: int = 0,
    _parent_files: frozenset[str] | None = None,
) -> str | tuple[str, dict[str, str]]:
    """Preprocess Verilog source text.

    Args:
        source: Raw Verilog source text.
        defines: Initial macro definitions (name → value).
        include_paths: Directories to search for `include files.
        source_file: Path of the source file (for include resolution and errors).
        strip_comments: If True, strip // and /* */ comments before processing.
        return_defines: If True, return (output, defines_dict) tuple.
        _depth: Internal recursion depth counter (do not set).
        _parent_files: Internal include guard set (do not set).

    Returns:
        Preprocessed source text, or (text, defines) if return_defines=True.
    """
    ctx = _new_context(defines, include_paths, source_file, _depth, _parent_files)

    if strip_comments:
        source = _strip_comments(source)

    output = _process_source(source, ctx)

    if return_defines:
        return output, ctx.defines
    return output


def _new_context(
    defines: dict[str, str] | None,
    include_paths: list[str | Path] | None,
    source_file: str | None,
    depth: int = 0,
    parent_files: frozenset[str] | None = None,
) -> _PreprocessContext:
    ctx = _PreprocessContext(
        defines=dict(defines) if defines else {},
        include_paths=[Path(p) for p in include_paths] if include_paths else [],
        source_file=source_file,
        depth=depth,
        parent_files=parent_files or frozenset(),
    )
    if source_file:
        src_dir = Path(source_file).parent
        if src_dir not in ctx.include_paths:
            ctx.include_paths.insert(0, src_dir)
    return ctx


class LineMap:  # cm:4b7e21
    """Where each line of preprocessed text came from.

    An `include inserts another file's lines, and a multi-line macro
    invocation or a `define continued with backslashes changes the line
    count, so a parse error's line in the preprocessed text is not always the
    line in the file the user wrote.
    """

    __slots__ = ("_origins",)

    def __init__(self, origins: list[tuple[str | None, int, bool]]) -> None:
        self._origins = origins

    def lookup(self, line: int) -> tuple[str | None, int, bool]:
        """Return ``(file, line, exact)`` for 1-based preprocessed line *line*.

        *exact* is true when the line's text is unchanged from the source, so
        its columns are the source's columns; it is false for a line a macro
        expanded.
        """
        if 1 <= line <= len(self._origins):
            return self._origins[line - 1]
        return None, line, False


def preprocess_with_line_map(
    source: str,
    *,
    defines: dict[str, str] | None = None,
    include_paths: list[str | Path] | None = None,
    source_file: str | None = None,
) -> tuple[str, LineMap]:
    """`preprocess` that also returns a `LineMap` back to the source lines."""
    ctx = _new_context(defines, include_paths, source_file)
    output = _process_source(source, ctx)
    return output, LineMap(ctx.line_map)


def preprocess_file(  # noqa: PLR0913
    path: str | Path,
    *,
    defines: dict[str, str] | None = None,
    include_paths: list[str | Path] | None = None,
    strip_comments: bool = False,
    return_defines: bool = False,
    encoding: str = "utf-8",
) -> str | tuple[str, dict[str, str]]:
    """Preprocess a Verilog file.

    Like ``preprocess()`` but reads from a file path and automatically
    includes the file's directory in the include search path.

    Args:
        path: Path to the Verilog source file.
        defines: Initial macro definitions.
        include_paths: Additional directories for `include resolution.
        strip_comments: If True, strip comments before processing.
        return_defines: If True, return (output, defines_dict) tuple.
        encoding: File encoding.

    Returns:
        Preprocessed source text, or (text, defines) if return_defines=True.
    """
    path = Path(path).resolve()
    source = path.read_text(encoding=encoding)
    return preprocess(
        source,
        defines=defines,
        include_paths=include_paths,
        source_file=str(path),
        strip_comments=strip_comments,
        return_defines=return_defines,
    )


def strip_parser_blocking_directives(source: str) -> str:
    """Blank parser-blocking directive lines while preserving line numbers.

    This is intentionally narrower than full preprocessing: it only strips
    non-syntactic directives like `` `timescale `` so the raw grammar parser can
    accept common real-world files without implicitly enabling macro/include
    expansion.
    """

    output_lines: list[str] = []
    for line in source.split("\n"):
        directive, directive_name, _directive_args = _parse_directive(line)
        if directive and (
            directive_name in _PARSER_BLOCKING_DIRECTIVES
            or (directive_name in _KEPT_DIRECTIVES and not _kept_directive(line, directive_name))
        ):
            output_lines.append("")
        else:
            output_lines.append(line)
    return "\n".join(output_lines)


class _PreprocessContext:
    """Mutable state carried through preprocessing."""

    __slots__ = (
        "defines",
        "depth",
        "include_paths",
        "line_map",
        "lineno",
        "parent_files",
        "source_file",
        "undefined",
        "warned",
    )

    def __init__(
        self,
        defines: dict[str, str],
        include_paths: list[Path],
        source_file: str | None,
        depth: int,
        parent_files: frozenset[str],
    ):
        self.defines = defines
        self.include_paths = include_paths
        self.source_file = source_file
        self.depth = depth
        self.parent_files = parent_files
        self.lineno = 0  # the line being expanded, for `__LINE__
        # (file, line, exact) for each output line; see LineMap
        self.line_map: list[tuple[str | None, int, bool]] = []
        self.undefined: set[str] = set()  # (names `undef removed: they expand to nothing)
        self.warned: set[str] = set()  # (each warning given once)

    def warn(self, key: str, message: str) -> None:
        if key not in self.warned:
            self.warned.add(key)
            log.warning("%s:%d: %s", self.source_file or "<source>", self.lineno, message)


def _process_source(source: str, ctx: _PreprocessContext) -> str:  # noqa: PLR0912, PLR0915
    """Core preprocessing loop — processes source line by line."""
    lines = source.split("\n")
    output_lines: list[str] = []
    line_map = ctx.line_map

    def emit(text: str, line: int, *, exact: bool = True, spread: bool = False) -> None:
        # Record where each output line came from: *line*, or line + k for the
        # k-th line of *text* when it stands for consecutive source lines.
        output_lines.append(text)
        count = text.count("\n") + 1
        if spread:
            line_map.extend((ctx.source_file, line + k, exact) for k in range(count))
        else:
            line_map.extend([(ctx.source_file, line, exact)] * count)

    def blank() -> None:
        # One empty line per source line consumed (a `define continued with
        # backslashes takes several), so later lines keep their numbers.
        emit("\n" * (i + 1 - start), start, spread=True)

    # ifdef/ifndef stack: list of (active, seen_true_branch, in_else)
    # active: whether current branch is emitting output
    # seen_true_branch: whether any branch in this if/elif chain was true
    # in_else: whether we've seen `else for this level
    cond_stack: list[tuple[bool, bool, bool]] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        start = i + 1

        # Handle line continuations in `define
        # (backslash at end of line joins with next). Only a directive's: in
        # source text the backslash belongs to the token (a string literal's
        # `\` before the newline continues the string, IEEE 1800-2017 5.9;
        # dropped here, the string kept the newline. ivtest string12.)
        full_line = line
        if _DEFINE_OPEN_PARAMS.match(line):
            # (`define sumsqr(` with its parameters on the lines after, no
            # backslashes: until the list closes; Icarus, macro_with_args)
            while _paren_depth(_strip_comments_in(full_line)) > 0 and i + 1 < len(lines):
                i += 1
                full_line = full_line + "\n" + lines[i]
        while line.lstrip().startswith("`") and full_line.rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            full_line = full_line.rstrip()[:-1] + "\n" + lines[i]

        lineno = i + 1  # 1-based for error messages
        ctx.lineno = lineno

        # Check if this line has a directive
        directive, directive_name, directive_args = _parse_directive(full_line)

        if directive:
            if directive_name == "endif":
                if not cond_stack:
                    raise PreprocessorError("`endif without matching `ifdef/`ifndef", ctx.source_file, lineno)
                cond_stack.pop()
                blank()  # blank line preserves line numbers
                i += 1
                continue

            if directive_name == "else":
                if not cond_stack:
                    raise PreprocessorError("`else without matching `ifdef/`ifndef", ctx.source_file, lineno)
                active, seen_true, in_else = cond_stack[-1]
                if in_else:
                    raise PreprocessorError("duplicate `else", ctx.source_file, lineno)
                # `else is active only if parent is active AND no branch was true yet
                parent_active = _parent_active(cond_stack)
                new_active = parent_active and not seen_true
                cond_stack[-1] = (new_active, seen_true or new_active, True)
                blank()
                i += 1
                continue

            if directive_name == "elsif":
                if not cond_stack:
                    raise PreprocessorError("`elsif without matching `ifdef/`ifndef", ctx.source_file, lineno)
                active, seen_true, in_else = cond_stack[-1]
                if in_else:
                    raise PreprocessorError("`elsif after `else", ctx.source_file, lineno)
                parent_active = _parent_active(cond_stack)
                macro_name = directive_args.strip()
                if not macro_name:
                    raise PreprocessorError("`elsif requires a macro name", ctx.source_file, lineno)
                condition = macro_name in ctx.defines
                new_active = parent_active and not seen_true and condition
                cond_stack[-1] = (new_active, seen_true or new_active, False)
                blank()
                i += 1
                continue

            if directive_name in ("ifdef", "ifndef"):
                macro_name = directive_args.strip()
                if not macro_name:
                    raise PreprocessorError(f"`{directive_name} requires a macro name", ctx.source_file, lineno)
                parent_active = _all_active(cond_stack)
                if directive_name == "ifdef":
                    condition = macro_name in ctx.defines
                else:
                    condition = macro_name not in ctx.defines
                active = parent_active and condition
                cond_stack.append((active, active, False))
                blank()
                i += 1
                continue

            # For all other directives, check if we're in an active branch
            if not _all_active(cond_stack):
                blank()
                i += 1
                continue

            # Active branch — process directive
            if directive_name == "define":
                _handle_define(directive_args, ctx, lineno)
                blank()
                i += 1
                continue

            if directive_name == "undef":
                macro_name = directive_args.strip()
                if not macro_name:
                    raise PreprocessorError("`undef requires a macro name", ctx.source_file, lineno)
                ctx.defines.pop(_macro_key(macro_name), None)
                ctx.undefined.add(_macro_key(macro_name))
                blank()
                i += 1
                continue

            if directive_name == "include":
                # The included text replaces the `include line
                included, included_map = _handle_include(directive_args, ctx, lineno)
                output_lines.append(included)
                line_map.extend(included_map)
                i += 1
                continue

            if directive_name in _KEPT_DIRECTIVES:
                if _kept_directive(full_line, directive_name):
                    emit(full_line, start, spread=True)
                else:
                    blank()
                i += 1
                continue

            if directive_name in _IGNORED_DIRECTIVES and directive_name not in ctx.defines:
                ctx.warn(directive_name, f"`{directive_name} has no effect in simulation; ignored")
                blank()
                i += 1
                continue

            if directive_name in (
                "default_nettype",
                "pragma",
                "line",
                "celldefine",
                "endcelldefine",
                "unconnected_drive",
                "nounconnected_drive",
                "begin_keywords",
                "end_keywords",
            ):
                # Strip these directives — emit blank to preserve line numbers
                blank()
                i += 1
                continue

            # Unknown directive — leave as-is (may be a macro invocation
            # that starts a line, like `MACRO_NAME)
            if not _all_active(cond_stack):
                blank()
            else:
                expanded_line = full_line
                if "`" in expanded_line:
                    expanded_line, extra_lines = _join_multiline_macro(expanded_line, lines, i, ctx.defines)
                    for _ in range(extra_lines):
                        i += 1
                        emit("", i + 1)
                expanded = _expand_directives_in(_expand_macros(expanded_line, ctx), ctx)
                emit(expanded, start, exact=expanded == line)
            i += 1
            continue

        # Not a directive line
        if not _all_active(cond_stack):
            blank()  # blank line preserves line count
        else:
            # Handle multi-line macro invocations: if line has an unbalanced
            # macro call (backtick + name + open paren without close), join
            # subsequent lines until parens balance.
            expanded_line = full_line
            if "`" in expanded_line:
                expanded_line, extra_lines = _join_multiline_macro(expanded_line, lines, i, ctx.defines)
                for _ in range(extra_lines):
                    i += 1
                    emit("", i + 1)  # blank to preserve line numbers
            expanded = _expand_directives_in(_expand_macros(expanded_line, ctx), ctx)
            emit(expanded, start, exact=expanded == line)

        i += 1

    if cond_stack:
        raise PreprocessorError(
            f"unterminated `ifdef/`ifndef ({len(cond_stack)} level(s) open)",
            ctx.source_file,
        )

    return "\n".join(output_lines)


# A conditional or define directive starting a line of a macro's expansion.
_EXPANDED_DIRECTIVE_RE = re.compile(r"^[ \t]*`(?:ifdef|ifndef|elsif|else|endif|define|undef|include)\b", re.MULTILINE)


def _expand_directives_in(expanded: str, ctx: _PreprocessContext) -> str:
    """Run the directives that a macro's expansion put at the start of a line
    (`` `ifdef UVM ... `else ... `endif `` in lowRISC's ``ASSERT_ERROR``;
    IEEE 1800-2017 22.5.1): the expansion is preprocessed again as a source
    of its own, its conditionals balanced within it. Its lines all map to
    the line of the macro use (the caller records that)."""
    if "`" not in expanded or not _EXPANDED_DIRECTIVE_RE.search(expanded):
        return expanded
    saved = ctx.line_map, ctx.lineno
    ctx.line_map = []
    try:
        return _process_source(expanded, ctx)
    finally:
        ctx.line_map, ctx.lineno = saved


def _parse_directive(line: str) -> tuple[bool, str, str]:
    """Check if a line contains a preprocessor directive.

    Returns (is_directive, directive_name, rest_of_line).
    """
    m = _DIRECTIVE_RE.match(line)
    if not m:
        return False, "", ""
    name = m.group(1)
    rest = m.group(2) or ""
    # Only treat as directive if it's a known directive keyword
    if name in _HANDLED_DIRECTIVES or name in _IGNORED_DIRECTIVES:
        return True, name, rest
    # Could be a macro invocation that starts the line — not a directive
    return False, "", ""


def _all_active(cond_stack: list[tuple[bool, bool, bool]]) -> bool:
    """True if all levels of the conditional stack are active."""
    return all(active for active, _, _ in cond_stack)


def _parent_active(cond_stack: list[tuple[bool, bool, bool]]) -> bool:
    """True if all levels EXCEPT the top are active."""
    return all(active for active, _, _ in cond_stack[:-1])


def _strip_define_comment(value: str) -> str:
    """Strip // line comment from a `define value, respecting string literals."""
    in_string = False
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == '"' and (i == 0 or value[i - 1] != "\\"):
            in_string = not in_string
        elif not in_string and ch == "/" and i + 1 < len(value) and value[i + 1] == "/":
            return value[:i].rstrip()
        i += 1
    return value


def _handle_define(args: str, ctx: _PreprocessContext, lineno: int) -> None:
    """Process a `define directive.

    Supports both simple macros (`define NAME value) and parameterized
    macros (`define NAME(arg1, arg2) body).  Parameterized macros are
    stored as (params_list, body) tuples in ctx.defines.
    """
    args = _strip_comments_in(args)
    m = (_ESCAPED_DEFINE_RE if args.lstrip().startswith("\\") else _DEFINE_RE).match(args)
    if not m:
        raise PreprocessorError(f"invalid `define syntax: `define{args}", ctx.source_file, lineno)
    name = m.group(1)
    ctx.undefined.discard(name)
    params_str = m.group(2)  # e.g. "(arg1, arg2)" or None
    value = m.group(3) or ""
    # Collapse line continuations and trim
    value = value.replace("\\\n", " ").strip()
    # Strip trailing // line comments (but not inside string literals)
    value = _strip_define_comment(value)
    if params_str is not None:
        # Parameterized macro: store as (param_names, body, defaults)
        param_names: list[str] = []
        defaults: list[str | None] = []
        for param in " ".join(params_str[1:-1].split()).split(","):
            pname, eq, default = param.partition("=")
            if pname.strip():
                param_names.append(pname.strip())
                defaults.append(default.strip() if eq else None)
        ctx.defines[name] = (param_names, value, defaults)  # type: ignore[assignment]
    else:
        ctx.defines[name] = value


def _handle_include(args: str, ctx: _PreprocessContext, lineno: int) -> tuple[str, list[tuple[str | None, int, bool]]]:
    """Process an `include directive — returns the preprocessed content and its line map."""
    if "`" in args:  # (`include `FILE: a macro naming the file)
        args = _expand_macros(args, ctx)
    m = _INCLUDE_RE.match(_strip_comments_in(args))
    if not m:
        raise PreprocessorError(f"invalid `include syntax: `include{args}", ctx.source_file, lineno)
    filename = m.group(1) or m.group(2)

    if ctx.depth >= _MAX_INCLUDE_DEPTH:
        raise PreprocessorError(
            f"`include depth exceeds {_MAX_INCLUDE_DEPTH} (possible recursion)",
            ctx.source_file,
            lineno,
        )

    # Search for the file
    resolved = _resolve_include(filename, ctx)
    if resolved is None:
        raise PreprocessorError(
            f"cannot find include file: {filename!r} (searched {[str(p) for p in ctx.include_paths]})",
            ctx.source_file,
            lineno,
        )

    resolved_str = str(resolved)
    if resolved_str in ctx.parent_files:
        log.warning("Skipping recursive include of %s", resolved_str)
        return "", [(ctx.source_file, lineno, True)]

    log.debug("Including %s (depth=%d)", resolved_str, ctx.depth + 1)
    inc_source = resolved.read_text(encoding="utf-8")

    # Build a child context that SHARES the defines dict so that
    # defines from the included file propagate back to the parent.
    inc_ctx = _PreprocessContext(
        defines=ctx.defines,
        include_paths=list(ctx.include_paths),
        source_file=resolved_str,
        depth=ctx.depth + 1,
        parent_files=ctx.parent_files | {resolved_str},
    )
    inc_ctx.undefined, inc_ctx.warned = ctx.undefined, ctx.warned
    # Add the included file's directory to the front of search paths
    inc_dir = resolved.parent
    if inc_dir not in inc_ctx.include_paths:
        inc_ctx.include_paths.insert(0, inc_dir)

    return _process_source(inc_source, inc_ctx), inc_ctx.line_map


def _resolve_include(filename: str, ctx: _PreprocessContext) -> Path | None:
    """Search include paths for a file, return resolved Path or None."""
    # Try each include path
    for base in ctx.include_paths:
        candidate = base / filename
        if candidate.is_file():
            return candidate.resolve()

    # Also try as an absolute or CWD-relative path
    p = Path(filename)
    if p.is_file():
        return p.resolve()

    return None


def _macro_key(name: str) -> str:
    """A macro's name as `ctx.defines` keys it: an escaped name without its
    backslash (`` `\\simple `` is `` `simple ``)."""
    return name[1:] if name.startswith("\\") else name


def _skip_literal(text: str, i: int) -> int:
    """The end of the string literal or comment starting at *text[i]*, or *i*
    when none starts there."""
    if text[i] == '"':
        j = i + 1
        while j < len(text) and text[j] != '"' and text[j] != "\n":
            j += 2 if text[j] == "\\" else 1
        return min(j + 1, len(text))
    if text.startswith("//", i):
        j = text.find("\n", i)
        return len(text) if j < 0 else j
    if text.startswith("/*", i):
        j = text.find("*/", i + 2)
        return len(text) if j < 0 else j + 2
    return i


def _strip_comments_in(text: str) -> str:
    """*text* with its comments blanked (string literals kept)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        j = _skip_literal(text, i)
        if j == i:
            out.append(text[i])
            i += 1
            continue
        piece = text[i:j]
        out.append(piece if piece[0] == '"' else re.sub(r"[^\n]", " ", piece))
        i = j
    return "".join(out)


def _paren_depth(text: str) -> int:
    depth = 0
    i = 0
    while i < len(text):
        j = _skip_literal(text, i)
        if j != i:
            i = j
            continue
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
    return depth


def _skip_space(text: str, i: int) -> int:
    """Past white space and comments from *text[i]*."""
    while i < len(text):
        if text[i].isspace():
            i += 1
        elif text.startswith(("//", "/*"), i):
            i = _skip_literal(text, i)
        else:
            break
    return i


def _has_unbalanced_macro_parens(line: str, macros: dict | None = None) -> bool:
    """Check if a line has a macro invocation with unbalanced parentheses (or
    a macro with parameters whose ``(`` is still to come: Icarus allows white
    space, comments and newlines between)."""
    i = 0
    while i < len(line):
        if line[i] == "`" and i + 1 < len(line) and (line[i + 1].isalpha() or line[i + 1] == "_"):
            # Found macro start — skip name
            j = i + 1
            while j < len(line) and (line[j].isalnum() or line[j] == "_"):
                j += 1
            if macros is not None and isinstance(macros.get(line[i + 1 : j]), tuple):
                after = _skip_space(line, j)
                if after >= len(line):
                    return True
                if line[after] == "(":
                    j = after
            # Check if followed by '('
            if j < len(line) and line[j] == "(":
                # Count paren depth from here
                depth = 0
                k = j
                in_string = False
                while k < len(line):
                    ch = line[k]
                    if ch == '"' and (k == 0 or line[k - 1] != "\\"):
                        in_string = not in_string
                    elif not in_string:
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                            if depth == 0:
                                break
                    k += 1
                if depth > 0:
                    return True
            i = j
        else:
            i += 1
    return False


def _join_multiline_macro(
    line: str, all_lines: list[str], current_idx: int, macros: dict | None = None
) -> tuple[str, int]:
    """Join continuation lines for multi-line macro invocations.

    Returns (joined_line, number_of_extra_lines_consumed).
    """
    if not _has_unbalanced_macro_parens(line, macros):
        return line, 0

    joined = line
    extra = 0
    for k in range(current_idx + 1, len(all_lines)):
        joined = joined + "\n" + all_lines[k]
        extra += 1
        if not _has_unbalanced_macro_parens(joined, macros):
            break
    return joined, extra


# A macro body's tokens, for argument substitution (IEEE 1800-2017 22.5.1):
# `\`"` (an escaped quote inside a stringified argument), `` `" `` (a quote
# whose string still gets arguments substituted), ``` `` ``` (token pasting),
# a string literal (no substitution inside), a macro use, an identifier,
# anything else.
_MACRO_BODY_TOKEN = re.compile(r'`\\`"|`"|``|"(?:\\.|[^"\\])*"|`[A-Za-z_]\w*|[A-Za-z_][\w$]*|.', re.DOTALL)


def _substitute_macro_body(body: str, values: dict[str, str], macros: dict | None = None) -> str:
    """Replace each whole-identifier parameter in *body* by its value, in one pass.

    Text inside string literals is left alone, `` `" `` becomes ``"`` (its
    string does get arguments), an escaped `` `\\`" `` becomes an escaped
    quote, and ``` `` ``` joins the tokens on either side. ``` `` ``` also
    ends a macro name: pasting runs left to right, and whenever the text
    joined so far, or the next piece, is a use of a simple macro in *macros*,
    it is expanded before the join (`` `PREFIX``_``x `` with ``PREFIX_``
    defined gives its value then ``x``), as Icarus does.
    """
    if "`" not in body and not values:
        return body
    pieces: list[str] = []
    pasting = False
    for m in _MACRO_BODY_TOKEN.finditer(body):
        tok = m.group()
        if tok == "``":
            pasting = True
            continue
        if tok == '`\\`"':
            tok = '\\"'
        elif tok == '`"':
            tok = '"'
        elif tok[0] == "`" and tok[1:] in values:
            tok = "`" + values[tok[1:]]  # `ARG: a macro name built from an argument
        else:
            tok = values.get(tok, tok)
        if pasting and pieces:
            left = _expand_simple_macro(pieces[-1], macros)
            pieces[-1] = left + _expand_simple_macro(tok, macros)
        else:
            pieces.append(tok)
        pasting = False
    return "".join(pieces)


def _expand_simple_macro(text: str, macros: dict | None) -> str:
    """*text* expanded when it is exactly a use of a simple (argument-less) macro."""
    if macros and text.startswith("`") and _SIMPLE_MACRO_USE.fullmatch(text):
        defn = macros.get(text[1:])
        if isinstance(defn, str):
            return _substitute_macro_body(defn, {}, macros)
    return text


_SIMPLE_MACRO_USE = re.compile(r"`[A-Za-z_]\w*")


def _expand_macros(line: str, ctx: _PreprocessContext) -> str:
    """Expand macro invocations in a line of source text.

    Handles both simple macros (`NAME → value) and parameterized
    macros (`NAME(arg1, arg2) → body with substitutions).
    Iterates until no more expansions occur (handles nested macros).
    """
    if "`" not in line:
        return line

    for _ in range(64):
        expanded = _expand_macros_once(line, ctx)
        if expanded == line:
            break
        line = expanded
    return line


def _expand_macros_once(line: str, ctx: _PreprocessContext) -> str:
    """Single pass of macro expansion."""
    result: list[str] = []
    i = 0
    while i < len(line):
        skipped = _skip_literal(line, i)
        if skipped != i:  # (no macros inside a string literal or a comment: IEEE 1800-2017 22.5.1)
            result.append(line[i:skipped])
            i = skipped
            continue
        if line.startswith("``", i) and i + 2 < len(line) and (line[i + 2].isalpha() or line[i + 2] in "_\\"):
            # (``NAME outside a macro body: its expansion as a string literal; Icarus)
            text, end = _stringified_macro(line, i + 1, ctx)
            result.append('"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"')
            i = end
            continue
        if line.startswith("`\\", i) and i + 2 < len(line) and not line[i + 2].isspace():
            # (an escaped macro name, `\\name, ended by white space)
            j = i + 2
            while j < len(line) and not line[j].isspace():
                j += 1
            key = line[i + 2 : j]
            defn = ctx.defines.get(key)
            if isinstance(defn, str):
                result.append(_substitute_macro_body(defn, {}, ctx.defines))
                i = j
                continue
            if isinstance(defn, tuple):
                start = _skip_space(line, j)
                if start < len(line) and line[start] == "(":
                    result.append(_invoke(defn, line, start, ctx))
                    i = _parse_macro_args(line, start)[1]
                    continue
            result.append(line[i:j])
            i = j
            continue
        if line[i] == "`" and i + 1 < len(line) and (line[i + 1].isalpha() or line[i + 1] == "_"):
            # Extract macro name
            j = i + 1
            while j < len(line) and (line[j].isalnum() or line[j] == "_"):
                j += 1
            name = line[i + 1 : j]

            if name in _IGNORED_DIRECTIVES and name not in ctx.defines:
                ctx.warn(name, f"`{name} has no effect in simulation; ignored")
                i = j
                continue
            if name in ctx.undefined and name not in ctx.defines:
                # (IEEE 1364-2005 19.3.2: an undefined macro has no value; Icarus warns)
                ctx.warn("undef:" + name, f"macro `{name} is used after its `undef; it expands to nothing")
                i = j
                continue

            if name in _HANDLED_DIRECTIVES:
                result.append(line[i:j])
                i = j
                continue
            if name == "__FILE__" and name not in ctx.defines:  # (IEEE 1800 22.13)
                result.append('"' + (ctx.source_file or "").replace("\\", "/") + '"')
                i = j
                continue
            if name == "__LINE__" and name not in ctx.defines:
                result.append(str(ctx.lineno))
                i = j
                continue

            if name in ctx.defines:
                defn = ctx.defines[name]
                if isinstance(defn, tuple):
                    # Parameterized macro — look for (args)
                    start = _skip_space(line, j)
                    if start < len(line) and line[start] == "(":
                        result.append(_invoke(defn, line, start, ctx))
                        i = _parse_macro_args(line, start)[1]
                        continue
                    else:
                        # Parameterized macro invoked without args — leave as-is
                        result.append(line[i:j])
                        i = j
                        continue
                else:
                    # Simple macro
                    result.append(_substitute_macro_body(defn, {}, ctx.defines))
                    i = j
                    continue

            result.append(line[i:j])
            i = j
        else:
            result.append(line[i])
            i += 1
    return "".join(result)


def _invoke(defn: tuple, line: str, start: int, ctx: _PreprocessContext) -> str:
    """The expansion of a macro with parameters, *defn*, whose arguments'
    ``(`` is at *line[start]*."""
    param_names, body, defaults = defn
    args, _ = _parse_macro_args(line, start)
    values = {}
    for k, pname in enumerate(param_names):
        # Macros in an argument expand before it is substituted, so a
        # stringified argument (`"x`") holds the expansion (Icarus does this).
        actual = _expand_macros(args[k], ctx).strip() if k < len(args) else ""
        values[pname] = actual if actual or defaults[k] is None else defaults[k]
    return _substitute_macro_body(body, values, ctx.defines)


def _stringified_macro(line: str, i: int, ctx: _PreprocessContext) -> tuple[str, int]:
    """The text ``` ``NAME ``` (*line[i]* its second backtick) stands for:
    the macro's full expansion (with its arguments, if it takes some), or
    ```NAME`` itself for a directive or an undefined name; and where it
    ends."""
    escaped = line[i + 1] == "\\"
    j = i + 2 if escaped else i + 1
    while j < len(line) and (not line[j].isspace() if escaped else line[j].isalnum() or line[j] == "_"):
        j += 1
    key = line[i + 2 : j] if escaped else line[i + 1 : j]
    defn = ctx.defines.get(key)
    if isinstance(defn, str):
        return _expand_macros(_substitute_macro_body(defn, {}, ctx.defines), ctx).strip(), j
    if isinstance(defn, tuple):
        start = _skip_space(line, j)
        if start < len(line) and line[start] == "(":
            end = _parse_macro_args(line, start)[1]
            return _expand_macros(_invoke(defn, line, start, ctx), ctx).strip(), end
    return line[i:j], j


def _parse_macro_args(text: str, start: int) -> tuple[list[str], int]:  # noqa: PLR0912
    """Parse parenthesized macro arguments starting at '(' position.

    Handles nested parentheses, braces, brackets and string literals.
    Returns the list of argument strings and the index after the closing ')'.
    """
    if text[start] != "(":
        msg = f"macro argument parse must start at '(', got {text[start]!r}"
        raise ValueError(msg)
    depth = 0  # parentheses depth
    brace_depth = 0  # curly braces depth
    bracket_depth = 0  # square brackets depth
    args: list[str] = []
    current: list[str] = []
    i = start + 1
    in_string = False
    while i < len(text):
        ch = text[i]
        if not in_string and text.startswith(("//", "/*"), i):  # (a comment inside the arguments)
            i = _skip_literal(text, i)
            current.append(" ")
            continue
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_string = not in_string
            current.append(ch)
        elif in_string:
            current.append(ch)
        elif ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")" and depth > 0:
            depth -= 1
            current.append(ch)
        elif ch == ")" and depth == 0 and brace_depth == 0 and bracket_depth == 0:
            args.append("".join(current).strip())
            return args, i + 1
        elif ch == "{":
            brace_depth += 1
            current.append(ch)
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
            current.append(ch)
        elif ch == "[":
            bracket_depth += 1
            current.append(ch)
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            current.append(ch)
        elif ch == "," and depth == 0 and brace_depth == 0 and bracket_depth == 0:
            args.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    # Unterminated — return what we have
    args.append("".join(current).strip())
    return args, i


def _strip_comments(source: str) -> str:
    """Strip // and /* */ comments, preserving line structure (and string
    literals: a `//` inside one isn't a comment)."""
    return _strip_comments_in(source)
