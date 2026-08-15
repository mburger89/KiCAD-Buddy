"""Session, connection and generic-action tools."""

from __future__ import annotations

import platform
import sys
from pathlib import Path
from typing import Any

from .. import actions as action_registry
from .. import config, ipc, kcli
from .common import ToolError, ok, wrap


def register(mcp: Any) -> None:
    @mcp.tool()
    @wrap
    def kicad_status() -> dict[str, Any]:
        """Report the health of the whole bridge: kicad-cli, the live IPC connection,
        which documents are open, and which project is currently active.

        Run this first when anything behaves unexpectedly.
        """
        cli_path = config.find_kicad_cli()
        report: dict[str, Any] = {
            "platform": f"{platform.system()} {platform.release()}",
            "python": sys.version.split()[0],
            "kicad_cli": {
                "found": bool(cli_path),
                "path": cli_path,
                "version": config.cli_version(cli_path) if cli_path else None,
            },
            "config_dirs": [str(p) for p in config.kicad_config_dirs()],
            "plugin_install_dir": str(config.plugin_install_dir()),
        }

        try:
            kicad = ipc.kicad()
            version = kicad.get_version()
            report["ipc"] = {
                "connected": True,
                "version": getattr(version, "full_version", str(version)),
            }
            from kipy.proto.common.types.base_types_pb2 import DocumentType

            open_docs: dict[str, list[str]] = {}
            for label, doc_type in (
                ("schematics", DocumentType.DOCTYPE_SCHEMATIC),
                ("boards", DocumentType.DOCTYPE_PCB),
                ("projects", DocumentType.DOCTYPE_PROJECT),
            ):
                try:
                    open_docs[label] = [
                        f"{d.project.path}/{d.board_filename}"
                        if getattr(d, "board_filename", None)
                        else str(d.project.name)
                        for d in kicad.get_open_documents(doc_type)
                    ]
                except Exception:
                    open_docs[label] = []
            report["ipc"]["open_documents"] = open_docs
        except ipc.KiCadNotRunning as exc:
            report["ipc"] = {"connected": False, "reason": str(exc)}

        try:
            session = config.resolve_project()
            # Say resolved: true explicitly. The failure branch sets it to false,
            # so omitting it on success leaves a caller checking that one field
            # unable to tell "resolved" from "key missing".
            report["active_project"] = {"resolved": True, **session.to_dict()}
        except FileNotFoundError as exc:
            report["active_project"] = {"resolved": False, "reason": str(exc)}

        branch = action_registry.detect_branch()
        report["actions"] = {
            "catalogue_branch": branch,
            "catalogue_size": action_registry.load_catalogue(branch).get("count", 0),
            "discovered_from_hotkeys": len(action_registry.discover_actions()),
            "available_catalogues": action_registry.available_branches(),
        }
        return report

    @mcp.tool()
    @wrap
    def kicad_set_active_project(path: str) -> dict[str, Any]:
        """Pin the project every other tool should operate on.

        `path` may be a project directory, a .kicad_pro, .kicad_pcb or .kicad_sch file.
        Persisted so it survives across calls.
        """
        session = config.resolve_project(path)
        session.source = "explicit"
        config.write_session(session)
        return session.to_dict()

    @mcp.tool()
    @wrap
    def kicad_list_actions(
        query: str = "",
        app: str = "",
        grouped: bool = False,
        branch: str = "",
        max_results: int = 120,
    ) -> dict[str, Any]:
        """Search every command KiCad has - the internal TOOL_ACTION registry.

        These are the names behind every menu item, tool and keyboard shortcut, and
        `kicad_run_action` can fire any of them. Each entry carries KiCad's own menu
        label and tooltip, so search in plain language: "fill zones", "route
        differential pair", "annotate", "update pcb from schematic".

        `app` narrows to one editor: pcbnew, eeschema, common, gerbview, viewer3d,
        pl_editor. `branch` picks a catalogue version (defaults to your installed
        KiCad).
        """
        resolved = branch or action_registry.detect_branch()
        if grouped:
            groups = action_registry.group_actions(resolved)
            if query:
                tokens = [t.lower() for t in query.split()]
                groups = {
                    key: names
                    for key, names in groups.items()
                    if any(all(t in n.lower() for t in tokens) for n in names)
                }
            return {
                "groups": groups,
                "group_count": len(groups),
                "catalogue_branch": resolved,
            }
        return action_registry.list_actions(
            query or None, app or None, resolved, max_results
        )

    @mcp.tool()
    @wrap
    def kicad_run_action(action: str) -> dict[str, Any]:
        """Fire any KiCad tool action by name in the running application.

        This is the escape hatch that reaches parts of KiCad with no dedicated API:
        zone filling, cleanup, annotation, netlist export dialogs, the router, and so on.
        Find names with `kicad_list_actions`.

        Note: some actions open modal dialogs that wait for a human, and some are
        interactive tools that arm the cursor rather than completing immediately.
        If the name is wrong you get RAS_INVALID plus close matches.
        """
        if not action or "." not in action:
            raise ToolError(
                f"{action!r} does not look like a KiCad action name. "
                "Expected something like 'pcbnew.ZoneFiller.zoneFillAll'."
            )
        return action_registry.run_action(action)

    @mcp.tool()
    @wrap
    def kicad_run_actions(actions: list[str], stop_on_error: bool = True) -> dict[str, Any]:
        """Fire several KiCad tool actions in order. Useful for short macros."""
        results = []
        for name in actions:
            try:
                result = action_registry.run_action(name)
            except Exception as exc:
                result = {"action": name, "ok": False, "status": "ERROR", "detail": str(exc)}
            results.append(result)
            if stop_on_error and not result.get("ok"):
                break
        return {"results": results, "completed": len(results), "requested": len(actions)}

    @mcp.tool()
    @wrap
    def kicad_refresh_editor(frame: str = "pcb") -> dict[str, Any]:
        """Force a KiCad editor window to redraw and reload from disk.

        Call this after any tool that edits files directly (schematic and library
        edits do), so the open editor picks up the change instead of overwriting it.

        `frame`: pcb | schematic | project | symbol | footprint
        """
        from kipy.proto.common.commands import editor_commands_pb2 as ec
        from kipy.proto.common.types.base_types_pb2 import FrameType

        mapping = {
            "pcb": FrameType.FT_PCB_EDITOR,
            "schematic": FrameType.FT_SCHEMATIC_EDITOR,
            "project": FrameType.FT_PROJECT_MANAGER,
            "symbol": FrameType.FT_SYMBOL_EDITOR,
            "footprint": FrameType.FT_FOOTPRINT_EDITOR,
            "simulator": FrameType.FT_SPICE_SIMULATOR,
        }
        if frame not in mapping:
            raise ToolError(f"Unknown frame {frame!r}. Choose from {sorted(mapping)}.")

        command = ec.RefreshEditor()
        command.frame = mapping[frame]
        from google.protobuf import empty_pb2

        try:
            ipc.kicad()._client.send(command, empty_pb2.Empty)
        except Exception as exc:
            # KiCad 10.0.5 advertises the RefreshEditor message but ships no
            # handler for it. Say so plainly rather than reporting a refresh
            # that never happened - a stale editor will overwrite file edits.
            if "no handler available" not in str(exc):
                raise
            raise ToolError(
                f"This KiCad build ({ipc.kicad().get_version().full_version}) does not "
                "implement RefreshEditor over the IPC API, so the editor could not be "
                "reloaded automatically. The file on disk is still correct. In KiCad use "
                "File -> Revert to reload it, or call kicad_run_action("
                "'common.Control.revert') - note that either discards unsaved changes in "
                "that editor and may raise a confirmation dialog."
            ) from exc
        return ok(f"Refreshed the {frame} editor.")

    @mcp.tool()
    @wrap
    def kicad_reconnect() -> dict[str, Any]:
        """Drop and re-establish the IPC connection to KiCad.

        Use after restarting KiCad or toggling the API server preference.
        """
        ipc.reset_connection()
        kicad = ipc.kicad(force_reconnect=True)
        version = kicad.get_version()
        return ok(
            "Reconnected to KiCad.",
            version=getattr(version, "full_version", str(version)),
        )

    @mcp.tool()
    @wrap
    def kicad_install_plugin(force: bool = False) -> dict[str, Any]:
        """Install the companion in-KiCad action plugin into your KiCad plugins folder.

        The plugin adds a toolbar button that tells this bridge which project is open
        and lets you refresh the editor after file-level edits. Restart KiCad afterwards.
        """
        from ..install import install_plugin

        return install_plugin(force=force)
