"""Symbol and footprint library tools: search, inspect, create, and manage lib tables."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from .. import config, kcli, libs, sexpr
from ..sexpr import Sym
from .common import ToolError, limit, ok, wrap


def register(mcp: Any) -> None:
    @mcp.tool()
    @wrap
    def lib_list_tables(kind: str = "sym", project: str = "") -> dict[str, Any]:
        """List configured libraries. `kind`: sym (symbols) or fp (footprints).

        Shows both the global tables and any project-local ones, with the resolved
        path and whether it actually exists on disk - the usual cause of missing parts.
        """
        if kind not in {"sym", "fp"}:
            raise ToolError("kind must be 'sym' or 'fp'.")
        project_dir = _project_dir(project)
        entries = [entry.to_dict() for entry in libs.library_tables(kind, project_dir)]
        entries.sort(key=lambda e: (e["scope"] != "project", e["nickname"]))
        missing = [e["nickname"] for e in entries if not e["exists"]]
        return {
            "kind": kind,
            "count": len(entries),
            "libraries": entries,
            "missing_on_disk": missing,
            "path_variables": libs.kicad_path_vars(),
        }

    @mcp.tool()
    @wrap
    def lib_search_symbols(
        query: str, project: str = "", max_results: int = 60
    ) -> dict[str, Any]:
        """Search every configured symbol library by name, description and keywords.

        Example queries: "STM32G0", "opamp rail-to-rail", "usb-c receptacle".
        """
        if not query.strip():
            raise ToolError("Give a search query.")
        results = libs.search_symbols(query, _project_dir(project), max_results)
        return limit(results, max_results, "symbols")

    @mcp.tool()
    @wrap
    def lib_search_footprints(
        query: str, project: str = "", max_results: int = 60
    ) -> dict[str, Any]:
        """Search every configured footprint library by library nickname and name.

        Example queries: "0402 capacitor", "QFN-48 7x7", "usb c smd".
        """
        if not query.strip():
            raise ToolError("Give a search query.")
        results = libs.search_footprints(query, _project_dir(project), max_results)
        return limit(results, max_results, "footprints")

    @mcp.tool()
    @wrap
    def lib_get_symbol(lib_id: str, project: str = "") -> dict[str, Any]:
        """Inspect a library symbol: its properties, units and full pin list."""
        project_dir = _project_dir(project)
        definition = libs.extract_symbol_definition(lib_id, project_dir)
        if definition is None:
            raise ToolError(
                f"Could not find {lib_id!r}. Use lib_search_symbols to find the right id."
            )
        pins = []
        for pin in sexpr.find_all(definition, "pin", recursive=True):
            entry: dict[str, Any] = {}
            if len(pin) > 1:
                entry["electrical_type"] = str(pin[1])
            if len(pin) > 2:
                entry["graphic_style"] = str(pin[2])
            name = sexpr.find_first(pin, "name")
            number = sexpr.find_first(pin, "number")
            if name and len(name) > 1:
                entry["name"] = str(name[1])
            if number and len(number) > 1:
                entry["number"] = str(number[1])
            at = sexpr.find_first(pin, "at")
            if at and len(at) > 2:
                entry["at"] = [str(at[1]), str(at[2])]
            pins.append(entry)

        return {
            "lib_id": lib_id,
            "properties": sexpr.prop_dict(definition),
            "pin_count": len(pins),
            "pins": pins[:200],
            "units": sorted(
                {
                    str(child[1])
                    for child in sexpr.find_all(definition, "symbol")
                    if len(child) > 1 and isinstance(child[1], str)
                }
            ),
        }

    @mcp.tool()
    @wrap
    def lib_list_symbols(
        library: str, project: str = "", max_results: int = 400
    ) -> dict[str, Any]:
        """List every symbol in one library, by nickname (e.g. "Device") or file path."""
        project_dir = _project_dir(project)
        path = libs.resolve_library(library, "sym", project_dir)
        if path is None:
            candidate = Path(library)
            path = candidate if candidate.exists() else None
        if path is None:
            raise ToolError(
                f"No symbol library named {library!r}. Use lib_list_tables to see what exists."
            )
        return limit(libs.list_symbols_in_library(path), max_results, "symbols") | {
            "library_path": str(path)
        }

    @mcp.tool()
    @wrap
    def lib_add_table_entry(
        nickname: str,
        uri: str,
        kind: str = "sym",
        scope: str = "project",
        description: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        """Register a library with KiCad by adding it to a library table.

        `uri` may use KiCad variables, e.g. "${KIPRJMOD}/lib/MyParts.kicad_sym".
        `scope`: project (this project only) or global (every project).
        """
        if kind not in {"sym", "fp"}:
            raise ToolError("kind must be 'sym' or 'fp'.")
        filename = "sym-lib-table" if kind == "sym" else "fp-lib-table"

        if scope == "project":
            project_dir = _project_dir(project)
            if not project_dir:
                raise ToolError("No active project, so there is nowhere to write a project table.")
            table_path = Path(project_dir) / filename
        else:
            dirs = config.kicad_config_dirs()
            if not dirs:
                raise ToolError("Could not find a KiCad configuration directory.")
            table_path = dirs[0] / filename

        root_head = "sym_lib_table" if kind == "sym" else "fp_lib_table"
        if table_path.exists():
            root = sexpr.parse_file(table_path)
        else:
            root = [Sym(root_head), [Sym("version"), 7]]

        for lib in sexpr.find_all(root, "lib"):
            if str(sexpr.get_value(lib, "name", default="")) == nickname:
                raise ToolError(
                    f"A library called {nickname!r} is already in {table_path}."
                )

        root.append(
            [
                Sym("lib"),
                [Sym("name"), nickname],
                [Sym("type"), Sym("KiCad")],
                [Sym("uri"), uri],
                [Sym("options"), ""],
                [Sym("descr"), description],
            ]
        )
        backup = sexpr.write_file(table_path, root)
        libs.kicad_path_vars.cache_clear()
        return ok(
            f"Added {nickname!r} to {table_path}.",
            table=str(table_path),
            backup=backup,
            next_step="Restart KiCad (or reopen the project) to pick up the new library.",
        )

    @mcp.tool()
    @wrap
    def lib_create_symbol_library(path: str, overwrite: bool = False) -> dict[str, Any]:
        """Create an empty .kicad_sym library file, ready for lib_add_table_entry."""
        target = Path(path).expanduser()
        if target.exists() and not overwrite:
            raise ToolError(f"{target} already exists. Pass overwrite=true to replace it.")
        target.parent.mkdir(parents=True, exist_ok=True)
        root = [
            Sym("kicad_symbol_lib"),
            [Sym("version"), 20241209],
            [Sym("generator"), "kicad-agent-bridge"],
            [Sym("generator_version"), "10.0"],
        ]
        sexpr.write_file(target, root, backup=False)
        return ok(f"Created empty symbol library at {target}.", path=str(target))

    @mcp.tool()
    @wrap
    def lib_copy_symbol(
        source_lib_id: str,
        target_library: str,
        new_name: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        """Copy a symbol into another library, optionally renaming it.

        The usual way to start a custom part: copy a close-enough stock symbol into
        your own library, then edit it in KiCad's symbol editor.
        """
        project_dir = _project_dir(project)
        definition = libs.extract_symbol_definition(source_lib_id, project_dir)
        if definition is None:
            raise ToolError(f"Could not find source symbol {source_lib_id!r}.")

        target_path = libs.resolve_library(target_library, "sym", project_dir)
        if target_path is None:
            candidate = Path(target_library)
            target_path = candidate if candidate.exists() else None
        if target_path is None:
            raise ToolError(
                f"No target library {target_library!r}. Create one with "
                "lib_create_symbol_library and register it with lib_add_table_entry."
            )

        entry_name = new_name or source_lib_id.split(":", 1)[1]
        root = libs.load_symbol_library(target_path)
        for existing in sexpr.find_all(root, "symbol"):
            if len(existing) > 1 and str(existing[1]) == entry_name:
                raise ToolError(f"{entry_name!r} already exists in {target_path.name}.")

        old_key = str(definition[1])
        definition[1] = entry_name
        libs._rewrite_child_symbol_names(definition, old_key, entry_name)
        root.append(definition)
        backup = sexpr.write_file(target_path, root)
        return ok(
            f"Copied {source_lib_id} into {target_path.name} as {entry_name}.",
            library=str(target_path),
            new_lib_id=f"{target_library}:{entry_name}",
            backup=backup,
        )

    @mcp.tool()
    @wrap
    def fp_export_svg(
        footprint_id: str, output: str = "", project: str = "", layers: str = ""
    ) -> dict[str, Any]:
        """Render a footprint to SVG so you can actually look at it before using it."""
        project_dir = _project_dir(project)
        if ":" not in footprint_id:
            raise ToolError('footprint_id should look like "Library:FootprintName".')
        nickname, name = footprint_id.split(":", 1)
        library_path = libs.resolve_library(nickname, "fp", project_dir)
        if library_path is None:
            raise ToolError(f"No footprint library named {nickname!r}.")

        target = Path(output) if output else Path(tempfile.gettempdir()) / f"{name}-preview"
        target.mkdir(parents=True, exist_ok=True)
        options: dict[str, Any] = {"footprint": name}
        if layers:
            options["layers"] = layers
        result = kcli.export("fp", "svg", str(library_path), str(target), options)
        files = sorted(str(p) for p in target.glob("*.svg"))
        return ok(
            f"Rendered {footprint_id}.", output_dir=str(target), files=files,
            cli=result.to_dict(),
        )

    @mcp.tool()
    @wrap
    def lib_upgrade(path: str, kind: str = "sym", force: bool = False) -> dict[str, Any]:
        """Upgrade a legacy symbol library or footprint library to the current format."""
        if kind not in {"sym", "fp"}:
            raise ToolError("kind must be 'sym' or 'fp'.")
        target = Path(path).expanduser()
        if not target.exists():
            raise ToolError(f"Nothing at {target}.")
        args = [kind, "upgrade", str(target)]
        if force:
            args.append("--force")
        result = kcli.run(args, check=False)
        return {"ok": result.ok, "path": str(target), "cli": result.to_dict()}


def _project_dir(project: str = "") -> str | None:
    try:
        return config.resolve_project(project or None).project_dir
    except FileNotFoundError:
        return None
