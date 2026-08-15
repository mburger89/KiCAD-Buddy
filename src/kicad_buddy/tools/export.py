"""Validation and manufacturing output, all driven through ``kicad-cli``.

These work headlessly - KiCad does not need to be running - which makes them the
dependable path for anything that has to be right: DRC, gerbers, drill files,
pick-and-place, 3D models and fabrication packages.
"""

from __future__ import annotations

import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from .. import config, kcli
from .common import ToolError, limit, ok, summarise_check_report, wrap

# Every kicad-cli export target this bridge knows about, with its domain.
PCB_FORMATS = {
    "gerbers": "Gerber files (one per layer)",
    "drill": "Excellon or Gerber drill files",
    "pos": "Pick-and-place / centroid file",
    "step": "STEP 3D model",
    "glb": "glTF binary 3D model",
    "vrml": "VRML 3D model",
    "stl": "STL 3D mesh",
    "ply": "PLY 3D mesh",
    "brep": "BREP solid model",
    "xao": "XAO 3D model",
    "svg": "Scalable vector graphic",
    "pdf": "PDF plot",
    "dxf": "DXF drawing",
    "ipc2581": "IPC-2581 data exchange",
    "ipcd356": "IPC-D-356 netlist for bare-board test",
    "odb": "ODB++ manufacturing package",
    "gencad": "GenCAD file",
}
SCH_FORMATS = {
    "pdf": "PDF plot of every sheet",
    "svg": "SVG plot",
    "dxf": "DXF plot",
    "netlist": "Netlist (kicadsexpr, kicadjson, orcadpcb2, spice, ...)",
    "bom": "Bill of materials (CSV)",
    "python-bom": "XML intermediate netlist for BOM scripts",
}


def _board(project: str = "", board: str = "") -> tuple[Path, Any]:
    session = config.resolve_project(project or None)
    path = Path(board) if board else (Path(session.board_file) if session.board_file else None)
    if path is None or not path.exists():
        raise ToolError("No .kicad_pcb found. Pass `board` explicitly or open a project first.")
    return path, session


def _schematic(project: str = "", schematic: str = "") -> tuple[Path, Any]:
    session = config.resolve_project(project or None)
    path = Path(schematic) if schematic else (
        Path(session.schematic_file) if session.schematic_file else None
    )
    if path is None or not path.exists():
        raise ToolError("No .kicad_sch found. Pass `schematic` explicitly or open a project.")
    return path, session


def _default_output(source: Path, name: str) -> Path:
    directory = source.parent / "bridge-output"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


def register(mcp: Any) -> None:
    @mcp.tool()
    @wrap
    def pcb_run_drc(
        project: str = "",
        board: str = "",
        output: str = "",
        severity: str = "all",
        schematic_parity: bool = True,
        all_track_errors: bool = True,
        refill_zones: bool = True,
    ) -> dict[str, Any]:
        """Run Design Rules Check and return the violations, parsed.

        `schematic_parity` also checks the board against the schematic, which catches
        the mistakes that matter most before a fab order.
        """
        source, _ = _board(project, board)
        target = Path(output) if output else _default_output(source, f"{source.stem}-drc.json")

        options: dict[str, Any] = {
            "format": "json",
            "units": "mm",
            "schematic-parity": schematic_parity,
            "all-track-errors": all_track_errors,
            "refill-zones": refill_zones,
        }
        options["severity-error" if severity == "error" else
                "severity-warning" if severity == "warning" else "severity-all"] = True

        result = kcli.run(
            ["pcb", "drc", "--output", str(target), *kcli._flatten(options), str(source)],
            outputs=[str(target)],
            check=False,
            allowed_returncodes=(0, 5),
        )
        payload: dict[str, Any] = {
            "board": str(source),
            "report_path": str(target) if target.exists() else None,
            "cli": result.to_dict(),
        }
        payload.update(summarise_check_report(target, "json"))
        return payload

    @mcp.tool()
    @wrap
    def pcb_export(
        format: str,
        project: str = "",
        board: str = "",
        output: str = "",
        layers: str = "",
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export the board in any format kicad-cli supports.

        `format`: gerbers, drill, pos, step, glb, vrml, stl, ply, brep, xao, svg, pdf,
        dxf, ipc2581, ipcd356, odb, gencad.

        `layers` is a comma-separated list such as "F.Cu,B.Cu,Edge.Cuts" for the
        plot formats. `options` passes any other kicad-cli flag through by name,
        e.g. {"exclude-dnp": true, "precision": 6}.
        """
        if format not in PCB_FORMATS:
            raise ToolError(
                f"Unknown board export format {format!r}. Choose from {sorted(PCB_FORMATS)}."
            )
        source, _ = _board(project, board)

        # gerbers and drill write a directory of files; the rest write one file.
        directory_formats = {"gerbers", "drill", "odb"}
        if output:
            target = Path(output)
        elif format in directory_formats:
            target = _default_output(source, format)
            target.mkdir(parents=True, exist_ok=True)
        else:
            suffix = {"glb": "glb", "vrml": "wrl", "ipc2581": "xml", "ipcd356": "d356"}.get(
                format, format
            )
            target = _default_output(source, f"{source.stem}.{suffix}")

        merged = dict(options or {})
        if layers:
            merged.setdefault("layers", layers)

        result = kcli.export("pcb", format, str(source), str(target), merged, timeout=1800)
        produced = _list_outputs(target)
        return ok(
            f"Exported {format} to {target}.",
            format=format,
            output=str(target),
            files=produced[:80],
            file_count=len(produced),
            cli=result.to_dict(),
        )

    @mcp.tool()
    @wrap
    def sch_export(
        format: str,
        project: str = "",
        schematic: str = "",
        output: str = "",
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export the schematic: pdf, svg, dxf, netlist, bom or python-bom."""
        if format not in SCH_FORMATS:
            raise ToolError(
                f"Unknown schematic export format {format!r}. Choose from {sorted(SCH_FORMATS)}."
            )
        source, _ = _schematic(project, schematic)
        suffix = {"netlist": "net", "bom": "csv", "python-bom": "xml"}.get(format, format)
        target = Path(output) if output else _default_output(source, f"{source.stem}.{suffix}")

        result = kcli.export("sch", format, str(source), str(target), options or {}, timeout=900)
        produced = _list_outputs(target)
        return ok(
            f"Exported schematic {format} to {target}.",
            output=str(target),
            files=produced[:80],
            cli=result.to_dict(),
        )

    @mcp.tool()
    @wrap
    def pcb_render(
        project: str = "",
        board: str = "",
        output: str = "",
        side: str = "top",
        width: int = 1600,
        height: int = 1200,
        quality: str = "high",
        background: str = "opaque",
        perspective: bool = False,
        zoom: float = 1.0,
    ) -> dict[str, Any]:
        """Render a photorealistic 3D image of the board as a PNG.

        `side`: top | bottom | left | right | front | back. Good for design reviews
        and for showing the user what a change actually looks like.
        """
        source, _ = _board(project, board)
        target = Path(output) if output else _default_output(
            source, f"{source.stem}-{side}.png"
        )
        result = kcli.run(
            [
                "pcb", "render",
                "--output", str(target),
                "--side", side,
                "--width", str(width),
                "--height", str(height),
                "--quality", quality,
                "--background", background,
                "--zoom", str(zoom),
                *(["--perspective"] if perspective else []),
                str(source),
            ],
            outputs=[str(target)],
            timeout=1800,
        )
        return ok(
            f"Rendered the {side} of the board.",
            image_path=str(target),
            cli=result.to_dict(),
        )

    @mcp.tool()
    @wrap
    def pcb_fabrication_package(
        project: str = "",
        board: str = "",
        output_dir: str = "",
        include_assembly: bool = True,
        require_clean_drc: bool = True,
        zip_result: bool = True,
    ) -> dict[str, Any]:
        """Produce a complete fab package: gerbers, drill files, pick-and-place, BOM,
        a PDF of the board and a DRC report, optionally zipped.

        With `require_clean_drc` (the default) the package is refused if DRC finds
        errors - the point of a gate is that it stops you.
        """
        source, session = _board(project, board)
        base = Path(output_dir) if output_dir else source.parent / "fabrication"
        base.mkdir(parents=True, exist_ok=True)

        steps: list[dict[str, Any]] = []

        drc_path = base / f"{source.stem}-drc.json"
        drc_result = kcli.run(
            [
                "pcb", "drc", "--output", str(drc_path), "--format", "json",
                "--units", "mm", "--severity-error", "--schematic-parity",
                "--refill-zones", str(source),
            ],
            outputs=[str(drc_path)],
            check=False,
            allowed_returncodes=(0, 5),
        )
        drc_summary = summarise_check_report(drc_path, "json")
        steps.append({"step": "drc", "ok": drc_result.ok, **drc_summary})

        error_count = drc_summary.get("by_severity", {}).get("error", 0)
        if require_clean_drc and error_count:
            return {
                "ok": False,
                "error": (
                    f"DRC reported {error_count} error(s); fabrication package not built. "
                    "Fix them, or call again with require_clean_drc=false."
                ),
                "drc": drc_summary,
                "drc_report": str(drc_path),
            }

        gerber_dir = base / "gerbers"
        gerber_dir.mkdir(exist_ok=True)
        steps.append(
            _step("gerbers", lambda: kcli.export("pcb", "gerbers", str(source), str(gerber_dir), {}))
        )
        steps.append(
            _step(
                "drill",
                lambda: kcli.export(
                    "pcb", "drill", str(source), str(gerber_dir),
                    {"format": "excellon", "generate-map": True, "excellon-separate-th": False},
                ),
            )
        )

        if include_assembly:
            steps.append(
                _step(
                    "position",
                    lambda: kcli.export(
                        "pcb", "pos", str(source), str(base / f"{source.stem}-pos.csv"),
                        {"format": "csv", "units": "mm", "side": "both", "exclude-dnp": True},
                    ),
                )
            )
            if session.schematic_file:
                steps.append(
                    _step(
                        "bom",
                        lambda: kcli.export(
                            "sch", "bom", session.schematic_file,
                            str(base / f"{source.stem}-bom.csv"),
                            {
                                "fields": "Reference,Value,Footprint,${QUANTITY},MPN,Manufacturer",
                                "group-by": "Value,Footprint,MPN",
                            },
                        ),
                    )
                )

        steps.append(
            _step(
                "pdf",
                lambda: kcli.export(
                    "pcb", "pdf", str(source), str(base / f"{source.stem}.pdf"),
                    {"layers": "F.Cu,B.Cu,F.SilkS,B.SilkS,Edge.Cuts", "mode-multipage": True},
                ),
            )
        )

        archive = ""
        if zip_result:
            archive = str(base.parent / f"{source.stem}-fabrication.zip")
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                for item in sorted(base.rglob("*")):
                    if item.is_file():
                        bundle.write(item, item.relative_to(base))

        failed = [s["step"] for s in steps if not s.get("ok")]
        return {
            "ok": not failed,
            "output_dir": str(base),
            "zip": archive or None,
            "steps": steps,
            "failed_steps": failed,
            "drc_errors": error_count,
            "message": (
                f"Fabrication package written to {base}."
                if not failed
                else f"Package built with problems in: {', '.join(failed)}"
            ),
        }

    @mcp.tool()
    @wrap
    def kicad_run_jobset(
        jobset: str, project: str = "", output: str = "", stop_on_error: bool = True
    ) -> dict[str, Any]:
        """Run a saved KiCad jobset (.kicad_jobset) - the output recipes configured
        in the project manager. The most faithful way to reproduce a project's own
        release process.
        """
        session = config.resolve_project(project or None)
        jobset_path = Path(jobset)
        if not jobset_path.is_absolute() and session.project_dir:
            jobset_path = Path(session.project_dir) / jobset
        if not jobset_path.exists():
            raise ToolError(f"No jobset file at {jobset_path}")

        args = ["jobset", "run", "--file", str(jobset_path)]
        if output:
            args += ["--output", output]
        if stop_on_error:
            args.append("--stop-on-error")
        if session.project_file:
            args.append(session.project_file)

        result = kcli.run(args, timeout=3600, check=False)
        return {"ok": result.ok, "jobset": str(jobset_path), "cli": result.to_dict()}

    @mcp.tool()
    @wrap
    def kicad_list_export_formats() -> dict[str, Any]:
        """List every export format available, for the board and for the schematic."""
        return {
            "pcb": PCB_FORMATS,
            "schematic": SCH_FORMATS,
            "note": (
                "Pass any additional kicad-cli flag through the `options` argument, "
                "e.g. {\"exclude-dnp\": true, \"variant\": \"Production\"}."
            ),
        }


def _step(name: str, action: Any) -> dict[str, Any]:
    try:
        result = action()
        return {"step": name, "ok": result.ok, "command": result.to_dict()["command"]}
    except Exception as exc:
        return {"step": name, "ok": False, "error": str(exc)}


def _list_outputs(target: Path) -> list[str]:
    if target.is_dir():
        return sorted(str(p) for p in target.rglob("*") if p.is_file())
    return [str(target)] if target.exists() else []
