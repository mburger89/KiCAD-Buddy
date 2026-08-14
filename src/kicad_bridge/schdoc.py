"""Reading and editing ``.kicad_sch`` files.

KiCad's IPC API ships schematic *types* but no schematic *commands*, so schematic
editing has to happen at the file level. That is workable because the format is a
plain S-expression and KiCad reloads it on demand - but it means edits must not
race the editor, hence :func:`guard_open_document`.
"""

from __future__ import annotations

import uuid as uuid_module
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import sexpr
from .sexpr import Sym

SCH_ITEM_HEADS = {
    "symbol", "wire", "bus", "bus_entry", "junction", "no_connect", "label",
    "global_label", "hierarchical_label", "netclass_flag", "text", "text_box",
    "sheet", "polyline", "rectangle", "circle", "arc", "image", "rule_area",
}


def new_uuid() -> str:
    return str(uuid_module.uuid4())


@dataclass
class Schematic:
    path: Path
    root: list

    @classmethod
    def load(cls, path: str | Path) -> "Schematic":
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(f"No schematic at {target}")
        root = sexpr.parse_file(target)
        if not root or str(root[0]) != "kicad_sch":
            raise ValueError(f"{target} is not a KiCad schematic file")
        return cls(path=target, root=root)

    def save(self, backup: bool = True) -> str:
        return sexpr.write_file(self.path, self.root, backup=backup)

    # -- queries -------------------------------------------------------

    @property
    def version(self) -> str:
        return str(sexpr.get_value(self.root, "version", default=""))

    def items(self, head: str) -> Iterator[list]:
        return sexpr.find_all(self.root, head)

    def symbols(self) -> Iterator[list]:
        """Placed symbol instances (skips the lib_symbols cache)."""
        for node in sexpr.find_all(self.root, "symbol"):
            if sexpr.find_first(node, "lib_id") is not None:
                yield node

    def lib_symbols(self) -> list:
        node = sexpr.find_first(self.root, "lib_symbols")
        if node is None:
            node = [Sym("lib_symbols")]
            insert_at = 1
            for index, child in enumerate(self.root):
                if isinstance(child, list) and str(child[0]) in {"uuid", "paper", "title_block"}:
                    insert_at = index + 1
            self.root.insert(insert_at, node)
        return node

    def has_lib_symbol(self, lib_id: str) -> bool:
        for entry in sexpr.find_all(self.lib_symbols(), "symbol"):
            if len(entry) > 1 and str(entry[1]) == lib_id:
                return True
        return False

    def find_symbol(self, reference: str) -> list | None:
        wanted = reference.upper()
        for symbol in self.symbols():
            if symbol_reference(symbol).upper() == wanted:
                return symbol
        return None

    def find_by_uuid(self, item_uuid: str) -> tuple[list, list] | None:
        """Return ``(parent, node)`` for the item carrying this uuid."""
        return _find_uuid(self.root, item_uuid)

    def sheets(self) -> list[dict[str, Any]]:
        result = []
        for sheet in self.items("sheet"):
            props = sexpr.prop_dict(sheet)
            result.append(
                {
                    "name": props.get("Sheetname", ""),
                    "file": props.get("Sheetfile", ""),
                    "uuid": str(sexpr.get_value(sheet, "uuid", default="")),
                    "at": _at(sheet),
                }
            )
        return result


def symbol_reference(symbol: Iterable[Any]) -> str:
    props = sexpr.prop_dict(symbol)
    return props.get("Reference", "")


def describe_symbol(symbol: list) -> dict[str, Any]:
    props = sexpr.prop_dict(symbol)
    position = _at(symbol)
    return {
        "reference": props.get("Reference", ""),
        "value": props.get("Value", ""),
        "footprint": props.get("Footprint", ""),
        "datasheet": props.get("Datasheet", ""),
        "description": props.get("Description", ""),
        "lib_id": str(sexpr.get_value(symbol, "lib_id", default="")),
        "unit": _as_int(sexpr.get_value(symbol, "unit", default=1)),
        "uuid": str(sexpr.get_value(symbol, "uuid", default="")),
        "in_bom": _as_bool(sexpr.get_value(symbol, "in_bom", default="yes")),
        "on_board": _as_bool(sexpr.get_value(symbol, "on_board", default="yes")),
        "dnp": _as_bool(sexpr.get_value(symbol, "dnp", default="no")),
        "position": position,
        "properties": props,
    }


def _at(node: Iterable[Any]) -> dict[str, float]:
    at = sexpr.find_first(node, "at")
    if at is None:
        return {}
    values = [_as_float(v) for v in at[1:4]]
    keys = ["x_mm", "y_mm", "rotation_deg"]
    return {key: value for key, value in zip(keys, values) if value is not None}


def _as_float(value: Any) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _as_int(value: Any, default: int = 1) -> int:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any) -> bool:
    return str(value).lower() in {"yes", "true", "1"}


def yesno(flag: bool) -> Sym:
    return Sym("yes" if flag else "no")


def _find_uuid(node: list, wanted: str) -> tuple[list, list] | None:
    for child in node:
        if not isinstance(child, list):
            continue
        value = sexpr.get_value(child, "uuid")
        if value is not None and str(value) == wanted:
            return node, child
        found = _find_uuid(child, wanted)
        if found:
            return found
    return None


# --------------------------------------------------------------------------
# Item constructors
# --------------------------------------------------------------------------


def make_wire(points: list[tuple[float, float]], width_mm: float = 0.0) -> list:
    pts = [Sym("pts")] + [[Sym("xy"), x, y] for x, y in points]
    return [
        Sym("wire"),
        pts,
        [Sym("stroke"), [Sym("width"), width_mm], [Sym("type"), Sym("default")]],
        [Sym("uuid"), new_uuid()],
    ]


def make_junction(x_mm: float, y_mm: float) -> list:
    return [
        Sym("junction"),
        [Sym("at"), x_mm, y_mm],
        [Sym("diameter"), 0],
        [Sym("color"), 0, 0, 0, 0],
        [Sym("uuid"), new_uuid()],
    ]


def make_no_connect(x_mm: float, y_mm: float) -> list:
    return [Sym("no_connect"), [Sym("at"), x_mm, y_mm], [Sym("uuid"), new_uuid()]]


_LABEL_HEADS = {
    "local": "label",
    "label": "label",
    "global": "global_label",
    "global_label": "global_label",
    "hierarchical": "hierarchical_label",
    "hierarchical_label": "hierarchical_label",
}


def make_label(
    text: str,
    x_mm: float,
    y_mm: float,
    rotation_deg: float = 0.0,
    kind: str = "local",
    shape: str = "input",
) -> list:
    head = _LABEL_HEADS.get(kind.lower())
    if head is None:
        raise ValueError(f"Unknown label kind {kind!r}. Use local, global or hierarchical.")
    node: list = [Sym(head), text, [Sym("at"), x_mm, y_mm, rotation_deg]]
    if head in {"global_label", "hierarchical_label"}:
        node.append([Sym("shape"), Sym(shape)])
    node.append(
        [
            Sym("effects"),
            [Sym("font"), [Sym("size"), 1.27, 1.27]],
            [Sym("justify"), Sym("left")],
        ]
    )
    node.append([Sym("uuid"), new_uuid()])
    return node


def make_text(text: str, x_mm: float, y_mm: float, size_mm: float = 1.27) -> list:
    return [
        Sym("text"),
        text,
        [Sym("at"), x_mm, y_mm, 0],
        [Sym("effects"), [Sym("font"), [Sym("size"), size_mm, size_mm]]],
        [Sym("uuid"), new_uuid()],
    ]


_DEFAULT_PROPERTY_OFFSETS = {
    "Reference": (0.0, -2.54),
    "Value": (0.0, 2.54),
    "Footprint": (0.0, 5.08),
    "Datasheet": (0.0, 7.62),
    "Description": (0.0, 10.16),
}


def make_symbol_instance(
    lib_id: str,
    reference: str,
    value: str,
    x_mm: float,
    y_mm: float,
    rotation_deg: float = 0.0,
    unit: int = 1,
    footprint: str = "",
    datasheet: str = "",
    extra_properties: dict[str, str] | None = None,
    project_name: str = "",
    sheet_path: str = "/",
) -> list:
    """Build a placed-symbol node, including the instance block KiCad needs."""
    symbol_uuid = new_uuid()
    node: list = [
        Sym("symbol"),
        [Sym("lib_id"), lib_id],
        [Sym("at"), x_mm, y_mm, rotation_deg],
        [Sym("unit"), unit],
        [Sym("exclude_from_sim"), Sym("no")],
        [Sym("in_bom"), Sym("yes")],
        [Sym("on_board"), Sym("yes")],
        [Sym("dnp"), Sym("no")],
        [Sym("fields_autoplaced"), Sym("yes")],
        [Sym("uuid"), symbol_uuid],
    ]

    properties = {
        "Reference": reference,
        "Value": value,
        "Footprint": footprint,
        "Datasheet": datasheet or "~",
        "Description": "",
    }
    extra = dict(extra_properties or {})
    properties.update(extra)

    # Only Reference and Value are shown by default; custom fields (MPN, LCSC, ...)
    # are data, and rendering them on the sheet makes a mess of the drawing.
    hidden = {"Footprint", "Datasheet", "Description"} | set(extra)
    for index, (key, text) in enumerate(properties.items()):
        dx, dy = _DEFAULT_PROPERTY_OFFSETS.get(key, (0.0, 12.7 + 2.54 * index))
        effects: list = [Sym("effects"), [Sym("font"), [Sym("size"), 1.27, 1.27]]]
        if key in hidden or not text:
            effects.append([Sym("hide"), Sym("yes")])
        node.append(
            [
                Sym("property"),
                key,
                text,
                [Sym("at"), round(x_mm + dx, 4), round(y_mm + dy, 4), 0],
                effects,
            ]
        )

    instance_path = [Sym("path"), sheet_path, [Sym("reference"), reference], [Sym("unit"), unit]]
    node.append(
        [
            Sym("instances"),
            [Sym("project"), project_name, instance_path],
        ]
    )
    return node


def guard_open_document(schematic_path: Path) -> str | None:
    """Return a warning if this schematic is currently open in KiCad.

    Editing a file KiCad already has in memory is a good way to lose work: KiCad
    writes its own copy on save and silently discards what we wrote.
    """
    warning = (
        f"{schematic_path.name} appears to be open in KiCad's schematic editor. "
        "Save and close it (or accept that KiCad may overwrite this edit), then "
        "call kicad_refresh_editor to reload."
    )

    # KiCad drops a "~<name>.lck" beside any document it has open. This is the
    # dependable signal: it is on disk, needs no IPC connection, and does not
    # depend on protobuf field names.
    try:
        if (schematic_path.parent / f"~{schematic_path.name}.lck").exists():
            return warning
    except Exception:
        pass

    # Fall back to asking KiCad directly. Note that on KiCad 10.0.5 an open
    # schematic reports project.path as "" and carries only a bare filename in
    # board_filename, so compare on the name rather than the full path.
    try:
        from . import ipc
        from kipy.proto.common.types.base_types_pb2 import DocumentType

        kicad = ipc.kicad(timeout_ms=1500)
        for document in kicad.get_open_documents(DocumentType.DOCTYPE_SCHEMATIC):
            name = Path(str(getattr(document, "board_filename", ""))).name
            if name and name == schematic_path.name:
                return warning
            project_path = Path(str(document.project.path))
            if str(project_path) not in ("", ".") and project_path in (
                schematic_path,
                schematic_path.parent,
            ):
                return warning
    except Exception:
        return None
    return None
