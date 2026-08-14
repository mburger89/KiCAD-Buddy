#!/usr/bin/env python3
"""KiCad IPC API plugin entrypoint (KiCad 9/10).

Launched by KiCad as a separate process with KICAD_API_SOCKET and KICAD_API_TOKEN
set. Its job is small but important: work out which project is open and write that
into the session file the Agent Bridge MCP server reads, so the assistant operates
on the right board without the user having to type a path.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

SESSION_DIR = Path(os.environ.get("KICAD_BRIDGE_HOME", Path.home() / ".kicad-agent-bridge"))
SESSION_FILE = SESSION_DIR / "session.json"
LOG_FILE = SESSION_DIR / "bridge.log"


def log(message: str) -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write(f"[{stamp}] {message}\n")
    print(message)


def session_from_board_path(board_path: Path, version: str, socket: str) -> dict:
    stem = board_path.stem
    directory = board_path.parent
    project = directory / f"{stem}.kicad_pro"
    schematic = directory / f"{stem}.kicad_sch"
    return {
        "project_dir": str(directory),
        "project_file": str(project) if project.exists() else None,
        "board_file": str(board_path) if board_path.exists() else None,
        "schematic_file": str(schematic) if schematic.exists() else None,
        "kicad_version": version,
        "api_socket": socket,
        "updated_at": time.time(),
        "source": "kicad-ipc-plugin",
        "extra": {},
    }


def main() -> int:
    try:
        from kipy import KiCad
        from kipy.proto.common.types.base_types_pb2 import DocumentType
    except ImportError:
        log(
            "kicad-python is not available in this plugin's environment. "
            "Add 'kicad-python' to requirements.txt and reload plugins."
        )
        return 2

    socket = os.environ.get("KICAD_API_SOCKET", "")
    try:
        kicad = KiCad(
            socket_path=socket or None,
            kicad_token=os.environ.get("KICAD_API_TOKEN") or None,
            timeout_ms=5000,
        )
        version = kicad.get_version()
        version_text = getattr(version, "full_version", str(version))
    except Exception as exc:
        log(f"Could not connect to KiCad: {exc}")
        return 1

    # The action is offered in the PCB editor, the schematic editor and the project
    # manager, so fall back through every document type rather than assuming a board.
    #
    # Only PCB documents carry a usable project.path. On KiCad 10.0.5 a schematic
    # document reports project.path as "" and project.name as "", and
    # GetOpenDocuments(DOCTYPE_PROJECT) has no handler at all. An empty path must
    # never be treated as a directory: Path("") is Path("."), which *is* a
    # directory, and would silently register the plugin's working directory as
    # the project.
    def document_board_path(document: object) -> Path | None:
        project_path = str(getattr(document, "project", None) and document.project.path or "")
        if not project_path:
            return None
        directory = Path(project_path)
        name = str(getattr(document, "board_filename", "") or "")
        if not name:
            name = f"{document.project.name}.kicad_pcb"
        return directory / name if directory.is_dir() else directory

    board_path: Path | None = None
    try:
        board_path = document_board_path(kicad.get_board().document)
    except Exception:
        board_path = None

    if board_path is None:
        for doc_type in (DocumentType.DOCTYPE_PCB, DocumentType.DOCTYPE_SCHEMATIC):
            try:
                documents = kicad.get_open_documents(doc_type)
            except Exception:
                continue
            for document in documents:
                board_path = document_board_path(document)
                if board_path is not None:
                    break
            if board_path is not None:
                break

    if board_path is None:
        log(
            "Could not work out which project is open. KiCad only reports a project "
            "path for the PCB editor, so open the board in Pcbnew and click the button "
            "again, or point the server at the project directly with "
            "kicad_set_active_project."
        )
        return 1

    payload = session_from_board_path(board_path, version_text, socket)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    SESSION_FILE.write_text(json.dumps(payload, indent=2))
    log(f"Registered project {payload['project_dir']} (KiCad {version_text}).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("Unhandled error:\n" + traceback.format_exc())
        sys.exit(1)
