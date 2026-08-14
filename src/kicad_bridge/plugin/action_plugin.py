"""The toolbar button: registers the open board with the Agent Bridge MCP server."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pcbnew

SESSION_DIR = Path(os.environ.get("KICAD_BRIDGE_HOME", Path.home() / ".kicad-agent-bridge"))
SESSION_FILE = SESSION_DIR / "session.json"


class AgentBridgeAction(pcbnew.ActionPlugin):
    def defaults(self) -> None:
        self.name = "Agent Bridge: register project"
        self.category = "Automation"
        self.description = (
            "Tell the Agent Bridge MCP server which KiCad project is open, so an "
            "AI assistant works on this board."
        )
        self.show_toolbar_button = True
        icon = Path(__file__).parent / "resources" / "icon-24.png"
        self.icon_file_name = str(icon)
        self.dark_icon_file_name = str(icon.parent / "icon-24-dark.png")

    def Run(self) -> None:
        message = self._register()
        try:
            import wx

            wx.MessageBox(message, "Agent Bridge", wx.OK | wx.ICON_INFORMATION)
        except Exception:
            print(message)

    def _register(self) -> str:
        board = pcbnew.GetBoard()
        if board is None:
            return "No board is open."

        board_path = Path(board.GetFileName())
        if not board_path.name:
            return "This board has not been saved yet. Save it first, then try again."

        directory = board_path.parent
        stem = board_path.stem
        project = directory / f"{stem}.kicad_pro"
        schematic = directory / f"{stem}.kicad_sch"

        payload = {
            "project_dir": str(directory),
            "project_file": str(project) if project.exists() else None,
            "board_file": str(board_path),
            "schematic_file": str(schematic) if schematic.exists() else None,
            "kicad_version": _version(),
            "api_socket": os.environ.get("KICAD_API_SOCKET", ""),
            "updated_at": time.time(),
            "source": "kicad-swig-plugin",
            "extra": {"board_name": board.GetFileName()},
        }

        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        SESSION_FILE.write_text(json.dumps(payload, indent=2))
        return (
            f"Registered with the Agent Bridge:\n\n{directory}\n\n"
            "Your assistant can now read and edit this project. For live board "
            "editing, make sure Preferences → Plugins → 'Enable KiCad API "
            "server' is ticked."
        )


def _version() -> str:
    for getter in ("GetBuildVersion", "GetMajorMinorVersion"):
        try:
            return str(getattr(pcbnew, getter)())
        except Exception:
            continue
    return "unknown"
