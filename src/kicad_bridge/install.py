"""Install the companion in-KiCad action plugin."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .config import kicad_documents_dirs, plugin_install_dir

PLUGIN_SOURCE = Path(__file__).parent / "plugin"


def install_plugin(force: bool = False, target: str | Path | None = None) -> dict[str, Any]:
    """Copy the action plugin into KiCad's user plugin directory."""
    destination = Path(target) if target else plugin_install_dir()

    if not PLUGIN_SOURCE.exists():
        return {
            "ok": False,
            "message": f"Plugin source missing at {PLUGIN_SOURCE}. Reinstall the package.",
        }

    if destination.exists():
        if not force:
            return {
                "ok": False,
                "message": (
                    f"{destination} already exists. Call again with force=true to overwrite."
                ),
                "path": str(destination),
            }
        shutil.rmtree(destination)

    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(PLUGIN_SOURCE, destination)

    searched = [str(p / "plugins") for p in kicad_documents_dirs()]
    return {
        "ok": True,
        "message": (
            f"Installed the Agent Bridge plugin to {destination}. "
            "Restart KiCad, then click the Agent Bridge button in the PCB editor "
            "toolbar to register the open project with this session."
        ),
        "path": str(destination),
        "plugin_dirs_found": searched,
    }
