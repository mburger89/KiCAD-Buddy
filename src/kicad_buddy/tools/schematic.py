"""Schematic tools.

KiCad's IPC API has no schematic commands, so these operate on the ``.kicad_sch``
files directly and use ``kicad-cli`` for ERC and netlist extraction. Every
mutating tool writes a ``.bak`` alongside the file it touches and warns when the
schematic is open in KiCad.
"""

from __future__ import annotations

import csv
import io
import json
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from .. import config, kcli, libs, schdoc, sexpr
from ..schdoc import Schematic
from ..sexpr import Sym
from .common import ToolError, limit, ok, summarise_check_report, wrap


def _load(project: str = "", schematic: str = "") -> tuple[Schematic, Any]:
    session = config.resolve_project(project or None)
    path = Path(schematic) if schematic else (
        Path(session.schematic_file) if session.schematic_file else None
    )
    if path is None or not path.exists():
        raise ToolError(
            "No schematic found. Pass `schematic` explicitly or open a project in KiCad."
        )
    return Schematic.load(path), session


def _sheet_files(root_path: Path) -> list[Path]:
    """Root sheet plus every sub-sheet it references, depth-first, de-duplicated."""
    seen: list[Path] = []
    pending = [root_path]
    while pending:
        current = pending.pop(0)
        if current in seen or not current.exists():
            continue
        seen.append(current)
        try:
            document = Schematic.load(current)
        except Exception:
            continue
        for sheet in document.sheets():
            filename = sheet.get("file")
            if filename:
                pending.append(current.parent / filename)
    return seen


def _is_power_symbol(symbol: dict[str, Any]) -> bool:
    """Power flags, ground symbols and the like - not real parts.

    KiCad gives these a reference starting with "#" (#PWR001, #FLG001) and keeps
    them out of the BOM. Testing the lib_id for a "power:" prefix only catches
    the stock library; projects with their own symbol library file them
    elsewhere, which is how 90 ground symbols ended up counted as parts with
    missing footprints.
    """
    return symbol["reference"].startswith("#") or symbol["lib_id"].startswith("power:")


def register(mcp: Any) -> None:
    @mcp.tool()
    @wrap
    def sch_summary(project: str = "", schematic: str = "") -> dict[str, Any]:
        """Overview of the schematic: sheet hierarchy, symbol counts, value histogram,
        labels, and which parts are missing footprints.
        """
        document, session = _load(project, schematic)
        sheets = _sheet_files(document.path)

        symbols: list[dict[str, Any]] = []
        label_counts: Counter[str] = Counter()
        for sheet_path in sheets:
            try:
                sheet_doc = Schematic.load(sheet_path)
            except Exception:
                continue
            for symbol in sheet_doc.symbols():
                data = schdoc.describe_symbol(symbol)
                data["sheet"] = sheet_path.name
                symbols.append(data)
            for head in ("label", "global_label", "hierarchical_label"):
                for node in sheet_doc.items(head):
                    if len(node) > 1 and isinstance(node[1], str):
                        label_counts[str(node[1])] += 1

        power_symbols = [s for s in symbols if _is_power_symbol(s)]
        real_parts = [s for s in symbols if not _is_power_symbol(s)]
        missing_footprint = [
            s["reference"] for s in real_parts if not s["footprint"] and not s["dnp"]
        ]
        unannotated = [s["reference"] for s in real_parts if "?" in s["reference"]]

        return {
            "root_schematic": str(document.path),
            "file_format_version": document.version,
            "sheet_files": [str(p) for p in sheets],
            "sheets": document.sheets(),
            "symbol_count": len(symbols),
            "part_count": len(real_parts),
            "power_symbol_count": len(power_symbols),
            "top_values": Counter(s["value"] for s in real_parts).most_common(15),
            "designator_prefixes": dict(
                Counter("".join(c for c in s["reference"] if c.isalpha()) for s in real_parts)
            ),
            "labels": label_counts.most_common(40),
            "missing_footprints": missing_footprint,
            "unannotated": unannotated,
            "dnp": [s["reference"] for s in real_parts if s["dnp"]],
            "project": session.to_dict(),
        }

    @mcp.tool()
    @wrap
    def sch_list_symbols(
        filter: str = "",
        project: str = "",
        schematic: str = "",
        all_sheets: bool = True,
        max_items: int = 300,
    ) -> dict[str, Any]:
        """List placed symbols with reference, value, footprint and every custom field.

        `filter` matches reference, value, lib_id or any property value.
        """
        document, _ = _load(project, schematic)
        paths = _sheet_files(document.path) if all_sheets else [document.path]
        needle = filter.lower()

        results = []
        for sheet_path in paths:
            try:
                sheet_doc = Schematic.load(sheet_path)
            except Exception:
                continue
            for symbol in sheet_doc.symbols():
                data = schdoc.describe_symbol(symbol)
                data["sheet"] = sheet_path.name
                if needle:
                    haystack = " ".join(
                        [data["reference"], data["value"], data["lib_id"]]
                        + list(data["properties"].values())
                    ).lower()
                    if needle not in haystack:
                        continue
                results.append(data)

        results.sort(key=lambda d: _refdes_key(d["reference"]))
        return limit(results, max_items, "symbols")

    @mcp.tool()
    @wrap
    def sch_get_symbol(reference: str, project: str = "", schematic: str = "") -> dict[str, Any]:
        """Full detail for one schematic symbol, including all properties and pins."""
        document, _ = _load(project, schematic)
        for sheet_path in _sheet_files(document.path):
            sheet_doc = Schematic.load(sheet_path)
            symbol = sheet_doc.find_symbol(reference)
            if symbol is not None:
                data = schdoc.describe_symbol(symbol)
                data["sheet"] = str(sheet_path)
                data["pins"] = [
                    {
                        "number": str(pin[1]) if len(pin) > 1 else "",
                        "uuid": str(sexpr.get_value(pin, "uuid", default="")),
                    }
                    for pin in sexpr.find_all(symbol, "pin")
                ]
                return data
        raise ToolError(f"No symbol with reference {reference!r} in this schematic.")

    @mcp.tool()
    @wrap
    def sch_set_properties(
        updates: list[dict[str, Any]], project: str = "", schematic: str = ""
    ) -> dict[str, Any]:
        """Set fields on schematic symbols - footprint assignment, MPNs, BOM data, DNP.

        Each update: `{"reference": "R1", "properties": {"Footprint": "...", "MPN": "..."}}`
        plus optional booleans `dnp`, `in_bom`, `on_board`.
        Unknown property names are created as new fields. Writes a .bak first.

        Example:
        [{"reference": "C3", "properties": {"MPN": "GRM188R71C104KA01D"}, "dnp": false}]
        """
        if not updates:
            raise ToolError("No updates given.")
        document, _ = _load(project, schematic)
        warning = schdoc.guard_open_document(document.path)

        by_reference = {
            str(u["reference"]).upper(): u for u in updates if u.get("reference")
        }
        changed: dict[str, list[str]] = {}
        touched_files: list[str] = []
        backups: list[str] = []

        for sheet_path in _sheet_files(document.path):
            sheet_doc = Schematic.load(sheet_path)
            dirty = False
            for symbol in sheet_doc.symbols():
                reference = schdoc.symbol_reference(symbol).upper()
                update = by_reference.get(reference)
                if not update:
                    continue
                fields: list[str] = []
                for key, value in (update.get("properties") or {}).items():
                    _set_property(symbol, str(key), str(value))
                    fields.append(str(key))
                for flag in ("dnp", "in_bom", "on_board"):
                    if flag in update:
                        sexpr.set_value(symbol, flag, schdoc.yesno(bool(update[flag])))
                        fields.append(flag)
                if fields:
                    dirty = True
                    changed.setdefault(reference, []).extend(fields)
            if dirty:
                backups.append(sheet_doc.save())
                touched_files.append(str(sheet_path))

        missing = sorted(set(by_reference) - set(changed))
        result = ok(
            f"Updated {len(changed)} symbol(s) across {len(touched_files)} sheet file(s).",
            changed=changed,
            missing=missing,
            files_written=touched_files,
            backups=[b for b in backups if b],
        )
        if warning:
            result["warning"] = warning
        if touched_files:
            result["next_step"] = (
                "Call kicad_refresh_editor(frame='schematic') so KiCad reloads the file."
            )
        return result

    @mcp.tool()
    @wrap
    def sch_add_symbol(
        lib_id: str,
        reference: str,
        value: str,
        x_mm: float,
        y_mm: float,
        rotation_deg: float = 0.0,
        footprint: str = "",
        datasheet: str = "",
        unit: int = 1,
        properties: dict[str, str] | None = None,
        project: str = "",
        schematic: str = "",
    ) -> dict[str, Any]:
        """Place a symbol on the schematic.

        `lib_id` is a library id such as "Device:R" or "power:GND". The symbol's
        definition is copied out of its library into the schematic's cache, so the
        part renders correctly rather than showing as missing.

        Schematic coordinates are millimetres on a 1.27 mm grid; keep placements on
        that grid so wires connect.
        """
        document, session = _load(project, schematic)
        warning = schdoc.guard_open_document(document.path)
        project_dir = session.project_dir

        if not document.has_lib_symbol(lib_id):
            definition = libs.extract_symbol_definition(lib_id, project_dir)
            if definition is None:
                raise ToolError(
                    f"Could not find {lib_id!r} in any configured symbol library. "
                    "Check the id with lib_search_symbols."
                )
            document.lib_symbols().append(definition)

        project_name = Path(session.project_file).stem if session.project_file else ""
        # KiCad keys instance data by the root sheet's uuid, not a bare "/".
        root_uuid = str(sexpr.get_value(document.root, "uuid", default=""))
        sheet_path = f"/{root_uuid}" if root_uuid else "/"
        node = schdoc.make_symbol_instance(
            lib_id=lib_id,
            reference=reference,
            value=value,
            x_mm=x_mm,
            y_mm=y_mm,
            rotation_deg=rotation_deg,
            unit=unit,
            footprint=footprint,
            datasheet=datasheet,
            extra_properties=properties or {},
            project_name=project_name,
            sheet_path=sheet_path,
        )
        document.root.append(node)
        backup = document.save()

        result = ok(
            f"Placed {reference} ({lib_id}) at ({x_mm}, {y_mm}) mm.",
            uuid=str(sexpr.get_value(node, "uuid", default="")),
            file=str(document.path),
            backup=backup,
            next_step="Call kicad_refresh_editor(frame='schematic') to reload it in KiCad.",
        )
        if warning:
            result["warning"] = warning
        return result

    @mcp.tool()
    @wrap
    def sch_add_wires(
        wires: list[dict[str, Any]], project: str = "", schematic: str = ""
    ) -> dict[str, Any]:
        """Draw wires on the schematic.

        Each wire: `{"points": [[x_mm, y_mm], [x_mm, y_mm]]}`. Endpoints must land
        exactly on pin ends (1.27 mm grid) for KiCad to consider them connected.
        """
        if not wires:
            raise ToolError("No wires given.")
        document, _ = _load(project, schematic)
        warning = schdoc.guard_open_document(document.path)

        added = 0
        for spec in wires:
            points = [(float(x), float(y)) for x, y in spec.get("points", [])]
            if len(points) < 2:
                raise ToolError("Each wire needs at least two points.")
            for start, end in zip(points, points[1:]):
                document.root.append(schdoc.make_wire([start, end]))
                added += 1

        backup = document.save()
        result = ok(f"Added {added} wire segment(s).", file=str(document.path), backup=backup)
        if warning:
            result["warning"] = warning
        return result

    @mcp.tool()
    @wrap
    def sch_add_labels(
        labels: list[dict[str, Any]], project: str = "", schematic: str = ""
    ) -> dict[str, Any]:
        """Add net labels.

        Each label: `text`, `x_mm`, `y_mm`, optional `rotation_deg`,
        `kind` (local | global | hierarchical) and `shape` for the latter two
        (input | output | bidirectional | tri_state | passive).
        """
        if not labels:
            raise ToolError("No labels given.")
        document, _ = _load(project, schematic)
        warning = schdoc.guard_open_document(document.path)

        for spec in labels:
            document.root.append(
                schdoc.make_label(
                    text=str(spec["text"]),
                    x_mm=float(spec["x_mm"]),
                    y_mm=float(spec["y_mm"]),
                    rotation_deg=float(spec.get("rotation_deg", 0)),
                    kind=str(spec.get("kind", "local")),
                    shape=str(spec.get("shape", "input")),
                )
            )
        backup = document.save()
        result = ok(f"Added {len(labels)} label(s).", file=str(document.path), backup=backup)
        if warning:
            result["warning"] = warning
        return result

    @mcp.tool()
    @wrap
    def sch_add_junctions(
        points: list[list[float]], project: str = "", schematic: str = ""
    ) -> dict[str, Any]:
        """Add junction dots at wire crossings that should connect."""
        if not points:
            raise ToolError("No points given.")
        document, _ = _load(project, schematic)
        for x_mm, y_mm in points:
            document.root.append(schdoc.make_junction(float(x_mm), float(y_mm)))
        backup = document.save()
        return ok(f"Added {len(points)} junction(s).", file=str(document.path), backup=backup)

    @mcp.tool()
    @wrap
    def sch_delete_item(uuid: str, project: str = "", schematic: str = "") -> dict[str, Any]:
        """Delete a schematic item by uuid (uuids come back from the list tools)."""
        document, _ = _load(project, schematic)
        for sheet_path in _sheet_files(document.path):
            sheet_doc = Schematic.load(sheet_path)
            found = sheet_doc.find_by_uuid(uuid)
            if found:
                parent, node = found
                head = str(node[0]) if node else "?"
                parent.remove(node)
                backup = sheet_doc.save()
                return ok(
                    f"Deleted {head} item {uuid}.", file=str(sheet_path), backup=backup
                )
        raise ToolError(f"No item with uuid {uuid!r} found in this schematic.")

    @mcp.tool()
    @wrap
    def sch_run_erc(
        project: str = "",
        schematic: str = "",
        output: str = "",
        format: str = "json",
        severity: str = "all",
    ) -> dict[str, Any]:
        """Run the Electrical Rules Check and return the violations.

        `severity`: all | error | warning. Findings come back parsed, not just a file path.
        """
        document, session = _load(project, schematic)
        target = Path(output) if output else Path(
            tempfile.gettempdir()
        ) / f"{document.path.stem}-erc.{'json' if format == 'json' else 'rpt'}"

        options: dict[str, Any] = {"format": format, "units": "mm"}
        if severity == "error":
            options["severity-error"] = True
        elif severity == "warning":
            options["severity-warning"] = True
        else:
            options["severity-all"] = True

        result = kcli.run(
            [
                "sch", "erc",
                "--output", str(target),
                *kcli._flatten(options),
                str(document.path),
            ],
            outputs=[str(target)],
            check=False,
            allowed_returncodes=(0, 5),
        )
        payload: dict[str, Any] = {
            "report_path": str(target) if target.exists() else None,
            "cli": result.to_dict(),
        }
        payload.update(summarise_check_report(target, format))
        return payload

    @mcp.tool()
    @wrap
    def sch_netlist(
        project: str = "", schematic: str = "", format: str = "kicadjson"
    ) -> dict[str, Any]:
        """Extract the netlist: every net and the pins on it.

        This is the ground truth for connectivity questions the file-level symbol
        tools cannot answer on their own.
        """
        document, _ = _load(project, schematic)
        suffix = {"kicadjson": ".json", "kicadsexpr": ".net", "spice": ".cir"}.get(format, ".net")
        target = Path(tempfile.gettempdir()) / f"{document.path.stem}-netlist{suffix}"
        kcli.run(
            [
                "sch", "export", "netlist",
                "--output", str(target),
                "--format", format,
                str(document.path),
            ],
            outputs=[str(target)],
        )

        payload: dict[str, Any] = {"netlist_path": str(target), "format": format}
        if format == "kicadjson" and target.exists():
            try:
                data = json.loads(target.read_text())
                nets = data.get("nets", [])
                payload["net_count"] = len(nets)
                payload["nets"] = [
                    {
                        "name": net.get("name"),
                        "code": net.get("code"),
                        "nodes": [
                            f"{node.get('ref')}.{node.get('pin')}"
                            for node in net.get("nodes", [])
                        ],
                    }
                    for net in nets[:400]
                ]
                payload["component_count"] = len(data.get("components", []))
            except Exception as exc:
                payload["parse_warning"] = f"Could not parse netlist JSON: {exc}"
        return payload

    @mcp.tool()
    @wrap
    def sch_bom(
        project: str = "",
        schematic: str = "",
        fields: str = "Reference,Value,Footprint,${QUANTITY},Datasheet,MPN,Manufacturer",
        group_by: str = "Value,Footprint,MPN",
        output: str = "",
    ) -> dict[str, Any]:
        """Generate a grouped bill of materials and return the rows.

        `fields` and `group_by` are comma-separated KiCad field names; `${QUANTITY}`
        and `${REFS}` are the built-in aggregates.
        """
        document, _ = _load(project, schematic)
        target = Path(output) if output else Path(
            tempfile.gettempdir()
        ) / f"{document.path.stem}-bom.csv"

        kcli.run(
            [
                "sch", "export", "bom",
                "--output", str(target),
                "--fields", fields,
                "--group-by", group_by,
                str(document.path),
            ],
            outputs=[str(target)],
        )

        rows: list[dict[str, str]] = []
        if target.exists():
            try:
                with target.open(newline="", encoding="utf-8-sig") as handle:
                    rows = list(csv.DictReader(handle))
            except Exception:
                rows = []
        return {
            "bom_path": str(target),
            "line_count": len(rows),
            "rows": rows[:300],
            "truncated": len(rows) > 300,
        }


def _set_property(symbol: list, key: str, value: str) -> None:
    """Update an existing ``(property "Key" ...)`` or append a new hidden one."""
    for prop in sexpr.find_all(symbol, "property"):
        if len(prop) >= 3 and str(prop[1]) == key:
            prop[2] = value
            return
    at = sexpr.find_first(symbol, "at")
    x = float(str(at[1])) if at and len(at) > 1 else 0.0
    y = float(str(at[2])) if at and len(at) > 2 else 0.0
    symbol.append(
        [
            Sym("property"),
            key,
            value,
            [Sym("at"), x, y, 0],
            [
                Sym("effects"),
                [Sym("font"), [Sym("size"), 1.27, 1.27]],
                [Sym("hide"), Sym("yes")],
            ],
        ]
    )


def _refdes_key(reference: str) -> tuple[str, int, str]:
    prefix = "".join(ch for ch in reference if ch.isalpha())
    digits = "".join(ch for ch in reference if ch.isdigit())
    return (prefix, int(digits) if digits else 0, reference)
