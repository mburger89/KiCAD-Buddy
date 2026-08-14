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
    board_path: Path | None = None
    try:
        document = kicad.get_board().document
        project_path = Path(str(document.project.path))
        filename = getattr(document, "board_filename", "") or f"{document.project.name}.kicad_pcb"
        board_path = project_path / filename if project_path.is_dir() else project_path
    except Exception:
        for doc_type, suffix in (
            (DocumentType.DOCTYPE_PCB, ".kicad_pcb"),
            (DocumentType.DOCTYPE_SCHEMATIC, ".kicad_pcb"),
            (DocumentType.DOCTYPE_PROJECT, ".kicad_pcb"),
        ):
            try:
                documents = kicad.get_open_documents(doc_type)
            except Exception:
                continue
            if not documents:
                continue
            document = documents[0]
            project_path = Path(str(document.project.path))
            name = str(getattr(document, "board_filename", "") or "")
            if not name:
                name = f"{document.project.name}{suffix}"
            board_path = project_path / name if project_path.is_dir() else project_path
            break

    if board_path is None:
        log("Nothing is open, so there is nothing to register. Open a project first.")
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
