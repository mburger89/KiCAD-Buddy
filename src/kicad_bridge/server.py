"""MCP server entry point for the KiCad Agent Bridge."""

from __future__ import annotations

import argparse
import sys
from typing import Any

INSTRUCTIONS = """\
Drive KiCad 9/10 from this session.

Three routes into the application, in order of preference:

1. Live IPC API (KiCad must be running with Preferences -> Plugins ->
   "Enable KiCad API server" ticked). Board inspection and editing go here.
   Edits land as proper undo steps.
2. kicad-cli, headless. DRC, ERC, every export format, jobsets. Works whether
   or not KiCad is open, so it is the reliable path for manufacturing output.
3. Direct file editing for schematics and libraries, which the IPC API does not
   cover. These tools write a .bak first and warn if the file is open in KiCad;
   follow them with kicad_refresh_editor so the editor reloads.

Anything without a dedicated tool is still reachable: kicad_list_actions shows
every named command in this KiCad install and kicad_run_action fires it.

Start with kicad_status. Before a fab order, pcb_run_drc with schematic parity.
"""


def build_server(name: str = "kicad-agent-bridge") -> Any:
    # mcp 2.0 renamed FastMCP to MCPServer and moved it to mcp.server.mcpserver.
    # The surface we use - .tool(), .list_tools(), .run() - is identical, so both
    # spellings work behind this import.
    try:
        from mcp.server.mcpserver import MCPServer as _Server
    except ImportError:  # mcp < 2.0
        from mcp.server.fastmcp import FastMCP as _Server

    mcp = _Server(name, instructions=INSTRUCTIONS)

    from .tools import export, library, pcb, schematic, session

    for module in (session, pcb, schematic, export, library):
        module.register(mcp)

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kicad-bridge",
        description="MCP server exposing KiCad's PCB, schematic, export and library tools.",
    )
    parser.add_argument(
        "--project",
        help="Pin a KiCad project directory or file for this run.",
    )
    parser.add_argument(
        "--install-plugin",
        action="store_true",
        help="Install the companion in-KiCad action plugin and exit.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Print an environment diagnostic and exit.",
    )
    args = parser.parse_args(argv)

    if args.install_plugin:
        from .install import install_plugin

        result = install_plugin(force=True)
        print(result.get("message", result))
        return 0 if result.get("ok") else 1

    if args.project:
        from . import config

        config.write_session(config.resolve_project(args.project))

    if args.check:
        import json

        from .tools.session import register  # noqa: F401  (ensures imports resolve)
        from . import actions, config

        cli = config.find_kicad_cli()
        report = {
            "kicad_cli": cli,
            "kicad_cli_version": config.cli_version(cli) if cli else None,
            "config_dirs": [str(p) for p in config.kicad_config_dirs()],
            "plugin_dir": str(config.plugin_install_dir()),
            "actions_discovered": len(actions.discover_actions()),
        }
        try:
            from . import ipc

            report["ipc_connected"] = bool(ipc.kicad())
        except Exception as exc:
            report["ipc_connected"] = False
            report["ipc_error"] = str(exc)
        print(json.dumps(report, indent=2))
        return 0

    build_server().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
