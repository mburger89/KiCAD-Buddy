"""Legacy SWIG action-plugin registration (KiCad 6-10, PCB editor).

The IPC plugin in ``ipc_entry.py`` is the modern path, but its manifest schema is
still young and version-sensitive. This SWIG plugin does the same job through an
API that has been stable for years, so at least one of the two will always give
the user a working toolbar button. Both write the same session file.

KiCad imports this package at startup, so it must stay import-light and must
never raise: a plugin that throws here can stop other plugins from loading.
"""

from __future__ import annotations

try:
    from .action_plugin import AgentBridgeAction

    AgentBridgeAction().register()
except Exception:  # pragma: no cover - defensive, runs inside KiCad's startup
    import traceback

    try:
        from pathlib import Path

        log = Path.home() / ".kicad-agent-bridge" / "bridge.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write("SWIG action plugin failed to register:\n")
            handle.write(traceback.format_exc())
    except Exception:
        pass
