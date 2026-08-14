"""Environment discovery: kicad-cli, KiCad config dirs, and the shared session file.

Everything that needs to know *where things are* on this machine lives here so the
rest of the package can stay platform-agnostic.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Written by the in-KiCad action plugin, read by the MCP server.
SESSION_DIR = Path(os.environ.get("KICAD_BRIDGE_HOME", Path.home() / ".kicad-agent-bridge"))
SESSION_FILE = SESSION_DIR / "session.json"
LOG_FILE = SESSION_DIR / "bridge.log"

_MAC_CLI_CANDIDATES = [
    "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    "/Applications/KiCad/kicad-cli",
]
_WIN_CLI_GLOBS = [
    r"C:\Program Files\KiCad\*\bin\kicad-cli.exe",
    r"C:\Program Files (x86)\KiCad\*\bin\kicad-cli.exe",
]
_NIX_CLI_CANDIDATES = [
    "/usr/bin/kicad-cli",
    "/usr/local/bin/kicad-cli",
    "/snap/bin/kicad.kicad-cli",
    str(Path.home() / ".local/bin/kicad-cli"),
]


def _glob_first(patterns: list[str]) -> str | None:
    import glob

    for pattern in patterns:
        matches = sorted(glob.glob(pattern), reverse=True)  # newest version first
        if matches:
            return matches[0]
    return None


def find_kicad_cli() -> str | None:
    """Locate the kicad-cli binary, preferring an explicit override."""
    override = os.environ.get("KICAD_CLI")
    if override and Path(override).exists():
        return override

    on_path = shutil.which("kicad-cli")
    if on_path:
        return on_path

    system = platform.system()
    if system == "Darwin":
        for candidate in _MAC_CLI_CANDIDATES:
            if Path(candidate).exists():
                return candidate
        found = _glob_first(["/Applications/KiCad*/KiCad.app/Contents/MacOS/kicad-cli"])
        if found:
            return found
    elif system == "Windows":
        found = _glob_first(_WIN_CLI_GLOBS)
        if found:
            return found
    else:
        for candidate in _NIX_CLI_CANDIDATES:
            if Path(candidate).exists():
                return candidate
    return None


def cli_version(cli_path: str | None = None) -> str | None:
    cli_path = cli_path or find_kicad_cli()
    if not cli_path:
        return None
    try:
        out = subprocess.run(
            [cli_path, "version"], capture_output=True, text=True, timeout=30
        )
        return (out.stdout or out.stderr).strip().splitlines()[0] if out.returncode == 0 else None
    except Exception:
        return None


def kicad_config_dirs() -> list[Path]:
    """Candidate KiCad configuration directories, newest version first.

    These hold ``*.hotkeys``, ``sym-lib-table``, ``fp-lib-table`` and ``kicad_common.json``.
    """
    system = platform.system()
    if system == "Darwin":
        root = Path.home() / "Library/Preferences/kicad"
    elif system == "Windows":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "kicad"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kicad"

    if not root.exists():
        return []
    versioned = sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name[0].isdigit()),
        key=lambda p: p.name,
        reverse=True,
    )
    return versioned + [root]


def kicad_documents_dirs() -> list[Path]:
    """Candidate KiCad user documents dirs (where 3rd-party plugins are installed)."""
    system = platform.system()
    if system == "Linux":
        root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "kicad"
    else:
        root = Path.home() / "Documents" / "KiCad"
    if not root.exists():
        return []
    return sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name[0].isdigit()),
        key=lambda p: p.name,
        reverse=True,
    ) or [root]


def plugin_install_dir() -> Path:
    """Where the companion action plugin should be installed."""
    dirs = kicad_documents_dirs()
    base = dirs[0] if dirs else (Path.home() / "Documents" / "KiCad" / "10.0")
    # Underscores, not hyphens: KiCad's legacy plugin loader imports this folder as a
    # Python package, and a hyphenated name is not a valid module name.
    return base / "plugins" / "kicad_agent_bridge"


@dataclass
class Session:
    """Live state shared between the in-KiCad plugin and the MCP server."""

    project_dir: str | None = None
    project_file: str | None = None
    board_file: str | None = None
    schematic_file: str | None = None
    kicad_version: str | None = None
    api_socket: str | None = None
    updated_at: float = 0.0
    source: str = "unset"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def age_seconds(self) -> float:
        return time.time() - self.updated_at if self.updated_at else float("inf")

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_dir": self.project_dir,
            "project_file": self.project_file,
            "board_file": self.board_file,
            "schematic_file": self.schematic_file,
            "kicad_version": self.kicad_version,
            "api_socket": self.api_socket,
            "updated_at": self.updated_at,
            "source": self.source,
            "extra": self.extra,
        }


def read_session() -> Session:
    try:
        data = json.loads(SESSION_FILE.read_text())
        return Session(**{k: v for k, v in data.items() if k in Session.__dataclass_fields__})
    except Exception:
        return Session()


def write_session(session: Session) -> None:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    session.updated_at = time.time()
    SESSION_FILE.write_text(json.dumps(session.to_dict(), indent=2))


def resolve_project(hint: str | None = None) -> Session:
    """Resolve which KiCad project we are operating on.

    Precedence: explicit hint -> KICAD_BRIDGE_PROJECT env -> session file written by
    the in-KiCad plugin -> single project found in the current working directory.
    """
    if hint:
        session = _session_from_path(Path(hint).expanduser())
        if session:
            session.source = "argument"
            return session
        raise FileNotFoundError(f"No KiCad project found at {hint}")

    env_hint = os.environ.get("KICAD_BRIDGE_PROJECT")
    if env_hint:
        session = _session_from_path(Path(env_hint).expanduser())
        if session:
            session.source = "environment"
            return session

    session = read_session()
    if session.project_dir and Path(session.project_dir).exists():
        return session

    cwd_session = _session_from_path(Path.cwd())
    if cwd_session:
        cwd_session.source = "cwd"
        return cwd_session

    raise FileNotFoundError(
        "No active KiCad project. Open a project in KiCad and click the Agent Bridge "
        "toolbar button, pass an explicit project path, or set KICAD_BRIDGE_PROJECT."
    )


def _session_from_path(path: Path) -> Session | None:
    """Build a Session from a project dir, .kicad_pro, .kicad_pcb or .kicad_sch path."""
    if not path.exists():
        return None

    if path.is_file():
        if path.suffix in {".kicad_pro", ".kicad_pcb", ".kicad_sch"}:
            directory, stem = path.parent, path.stem
        else:
            return None
    else:
        directory = path
        projects = sorted(directory.glob("*.kicad_pro"))
        if not projects:
            boards = sorted(directory.glob("*.kicad_pcb"))
            if not boards:
                return None
            stem = boards[0].stem
        else:
            stem = projects[0].stem

    project_file = directory / f"{stem}.kicad_pro"
    board_file = directory / f"{stem}.kicad_pcb"
    sch_file = directory / f"{stem}.kicad_sch"
    return Session(
        project_dir=str(directory),
        project_file=str(project_file) if project_file.exists() else None,
        board_file=str(board_file) if board_file.exists() else None,
        schematic_file=str(sch_file) if sch_file.exists() else None,
        source="path",
    )
