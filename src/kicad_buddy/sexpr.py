"""A small, fast S-expression reader/writer for KiCad file formats.

KiCad stores schematics (.kicad_sch), symbol libraries (.kicad_sym), footprints
(.kicad_mod), boards (.kicad_pcb), worksheets and design rules as S-expressions.
The IPC API does not expose schematic editing, so anything schematic- or
library-shaped has to go through these files.

Representation:
  * lists      -> ``list``
  * bare atoms -> ``Sym`` (a ``str`` subclass; written back unquoted)
  * strings    -> ``str`` (written back quoted and escaped)

Round-tripping is lossless for content. Formatting is normalised to KiCad's
tab-indented style, which KiCad itself rewrites on the next save anyway.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterator, Sequence

__all__ = [
    "Sym",
    "parse",
    "parse_file",
    "dumps",
    "write_file",
    "find_all",
    "find_first",
    "get_value",
    "set_value",
    "prop_dict",
]


class Sym(str):
    """A bare (unquoted) S-expression atom, e.g. ``kicad_sch`` or ``yes``."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Sym({str.__repr__(self)})"


_TOKEN_RE = re.compile(
    r"""
    (?P<open>\()
  | (?P<close>\))
  | (?P<string>"(?:[^"\\]|\\.)*")
  | (?P<atom>[^\s()"]+)
  | (?P<ws>\s+)
    """,
    re.VERBOSE,
)

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}


def _unescape(raw: str) -> str:
    out: list[str] = []
    i = 0
    body = raw[1:-1]
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            # An unrecognised escape keeps its backslash. Dropping it silently
            # loses a character - a hand-written Windows path like C:\Users\...
            # would come back as C:Users... with no indication anything went
            # wrong. Correctly written files are unaffected: their backslashes
            # arrive as \\, which is in the table.
            out.append(_ESCAPES[nxt] if nxt in _ESCAPES else "\\" + nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _escape(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def parse(text: str) -> list:
    """Parse a full S-expression document and return its single root list."""
    stack: list[list] = []
    root: list | None = None

    for match in _TOKEN_RE.finditer(text):
        kind = match.lastgroup
        if kind == "ws":
            continue
        if kind == "open":
            node: list = []
            if stack:
                stack[-1].append(node)
            stack.append(node)
        elif kind == "close":
            if not stack:
                raise ValueError(f"Unbalanced ')' at offset {match.start()}")
            node = stack.pop()
            if not stack:
                root = node
        elif kind == "string":
            if not stack:
                raise ValueError("String outside of any list")
            stack[-1].append(_unescape(match.group()))
        else:  # atom
            if not stack:
                raise ValueError("Atom outside of any list")
            stack[-1].append(Sym(match.group()))

    if stack:
        raise ValueError("Unbalanced '(' - document ended inside a list")
    if root is None:
        raise ValueError("Empty S-expression document")
    return root


def parse_file(path: str | Path) -> list:
    return parse(Path(path).read_text(encoding="utf-8"))


# Nodes that KiCad keeps on a single line for readability.
_INLINE_HEADS = {
    "at", "xy", "start", "end", "mid", "center", "size", "width", "thickness",
    "layer", "uuid", "tstamp", "type", "font", "justify", "hide", "unlocked",
    "version", "generator", "generator_version", "offset", "scale", "rotate",
    "color", "fill", "stroke", "pts", "diameter", "drill", "net", "netname",
    "pintype", "pinfunction", "number", "name", "value", "reference", "unit",
    "in_bom", "on_board", "dnp", "fields_autoplaced", "lib_id", "mirror",
    "locked", "attr", "descr", "tags", "path", "sheetpath", "page", "autoplace_cost90",
}


def _is_inline(node: Sequence[Any]) -> bool:
    """Heuristic: render this node on one line?"""
    if not node:
        return True
    head = node[0]
    if not isinstance(head, str):
        return False
    if any(isinstance(child, list) for child in node[1:]):
        # pts/stroke/font wrap short sublists; keep those inline when small.
        if head in {"pts", "stroke", "font", "fill", "effects", "color"}:
            return sum(len(c) for c in node if isinstance(c, list)) <= 12
        return False
    return head in _INLINE_HEADS or len(node) <= 4


def _render(node: Any, depth: int, out: list[str]) -> None:
    indent = "\t" * depth
    if isinstance(node, Sym):
        out.append(str(node))
        return
    if isinstance(node, bool):
        out.append("yes" if node else "no")
        return
    if isinstance(node, (int, float)):
        out.append(_fmt_number(node))
        return
    if isinstance(node, str):
        out.append(_escape(node))
        return
    if not isinstance(node, list):
        raise TypeError(f"Cannot serialise {type(node).__name__}")

    if _is_inline(node):
        parts: list[str] = []
        for child in node:
            buf: list[str] = []
            _render(child, 0, buf)
            parts.append("".join(buf))
        out.append("(" + " ".join(parts) + ")")
        return

    out.append("(")
    first = True
    for child in node:
        if first and not isinstance(child, list):
            _render(child, depth, out)
            first = False
            continue
        first = False
        out.append("\n" + indent + "\t")
        _render(child, depth + 1, out)
    out.append("\n" + indent + ")")


def _fmt_number(value: float | int) -> str:
    if isinstance(value, int):
        return str(value)
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def dumps(root: list) -> str:
    out: list[str] = []
    _render(root, 0, out)
    return "".join(out) + "\n"


def write_file(path: str | Path, root: list, backup: bool = True) -> str:
    """Write ``root`` to ``path``, optionally keeping a ``.bak`` of the previous file."""
    target = Path(path)
    backup_path = ""
    if backup and target.exists():
        backup_path = str(target.with_suffix(target.suffix + ".bak"))
        Path(backup_path).write_bytes(target.read_bytes())
    target.write_text(dumps(root), encoding="utf-8")
    return backup_path


# --------------------------------------------------------------------------
# Query helpers
# --------------------------------------------------------------------------


def find_all(node: Sequence[Any], head: str, recursive: bool = False) -> Iterator[list]:
    """Yield child lists whose first element is ``head``."""
    for child in node:
        if isinstance(child, list) and child and isinstance(child[0], str) and child[0] == head:
            yield child
        if recursive and isinstance(child, list):
            yield from find_all(child, head, recursive=True)


def find_first(node: Sequence[Any], head: str, recursive: bool = False) -> list | None:
    for match in find_all(node, head, recursive):
        return match
    return None


def get_value(node: Sequence[Any], head: str, index: int = 1, default: Any = None) -> Any:
    """Return element ``index`` of the first ``(head ...)`` child."""
    match = find_first(node, head)
    if match is None or len(match) <= index:
        return default
    return match[index]


def set_value(node: list, head: str, value: Any, index: int = 1) -> None:
    """Set element ``index`` of the first ``(head ...)`` child, creating it if absent."""
    match = find_first(node, head)
    if match is None:
        new_node = [Sym(head)]
        while len(new_node) <= index:
            new_node.append(Sym(""))
        new_node[index] = value
        node.append(new_node)
        return
    while len(match) <= index:
        match.append(Sym(""))
    match[index] = value


def prop_dict(node: Sequence[Any]) -> dict[str, str]:
    """Collect ``(property "Key" "Value" ...)`` children into a dict."""
    result: dict[str, str] = {}
    for prop in find_all(node, "property"):
        if len(prop) >= 3 and isinstance(prop[1], str):
            result[str(prop[1])] = str(prop[2])
    return result
