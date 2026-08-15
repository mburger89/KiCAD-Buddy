"""Access to KiCad's internal TOOL_ACTION registry.

KiCad exposes every menu item, tool and command as a named ``TOOL_ACTION``
(``pcbnew.ZoneFiller.zoneFillAll``, ``eeschema.EditorControl.annotate``, ...) and
the IPC API can fire any of them by name. That single call is what makes "all the
tools in KiCad" reachable rather than just the handful with dedicated protobuf
messages.

There is no enumeration endpoint, so names come from two places:

1. A bundled catalogue extracted from KiCad's own source (the ``TOOL_ACTION``
   definitions in ``common/tool/actions.cpp``, ``pcbnew/tools/pcb_actions.cpp``,
   ``eeschema/tools/sch_actions.cpp`` and friends), one file per KiCad release
   branch. This carries each action's menu label and tooltip, which is what makes
   the list searchable in plain language.
2. The hotkey configuration on this machine, which reflects the exact build the
   user is running and so catches anything the bundled catalogue misses.

Action names are explicitly *not* part of KiCad's stable API - they change between
releases (122 were added and 47 removed between 9.0 and 10.0). Firing one returns
``RAS_OK``, ``RAS_INVALID`` or ``RAS_FRAME_NOT_OPEN``, so callers always learn
whether the action actually ran.
"""

from __future__ import annotations

import difflib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import kicad_config_dirs

DATA_DIR = Path(__file__).parent / "data"
DEFAULT_BRANCH = "10.0"

_ACTION_RE = re.compile(r"^([a-zA-Z][\w]*(?:\.[\w]+){1,4})\b")


@lru_cache(maxsize=4)
def load_catalogue(branch: str = DEFAULT_BRANCH) -> dict[str, Any]:
    """Load the bundled action catalogue for a KiCad release branch."""
    path = DATA_DIR / f"actions-{branch}.json"
    if not path.exists():
        path = DATA_DIR / f"actions-{DEFAULT_BRANCH}.json"
    if not path.exists():
        return {"kicad_branch": "unknown", "count": 0, "actions": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"kicad_branch": "unknown", "count": 0, "actions": {}}


def available_branches() -> list[str]:
    return sorted(p.stem.replace("actions-", "") for p in DATA_DIR.glob("actions-*.json"))


def detect_branch() -> str:
    """Work out which catalogue matches the KiCad on this machine."""
    version_text = ""
    try:
        from . import ipc

        version = ipc.kicad(timeout_ms=1500).get_version()
        version_text = str(getattr(version, "full_version", "") or "")
    except Exception:
        from .config import cli_version

        version_text = cli_version() or ""

    match = re.search(r"(\d+)\.(\d+)", version_text)
    if match:
        candidate = f"{match.group(1)}.0"
        if candidate in available_branches():
            return candidate
    return DEFAULT_BRANCH


@lru_cache(maxsize=1)
def discover_actions() -> tuple[str, ...]:
    """Read every action name KiCad has written into this machine's hotkey files.

    Authoritative for the installed build, but only covers actions that have a
    hotkey binding, so it supplements the bundled catalogue rather than replacing it.
    """
    found: set[str] = set()
    for config_dir in kicad_config_dirs():
        for hotkey_file in set(config_dir.glob("*.hotkeys")) | set(
            config_dir.glob("**/*.hotkeys")
        ):
            try:
                text = hotkey_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                match = _ACTION_RE.match(line)
                if match and "." in match.group(1):
                    found.add(match.group(1))
    return tuple(sorted(found))


def _entries(branch: str | None = None) -> dict[str, dict[str, Any]]:
    branch = branch or DEFAULT_BRANCH
    catalogue = load_catalogue(branch)
    entries: dict[str, dict[str, Any]] = {
        name: {**data, "source": "catalogue"}
        for name, data in catalogue.get("actions", {}).items()
    }
    for name in discover_actions():
        if name in entries:
            entries[name]["source"] = "catalogue+installed"
        else:
            entries[name] = {
                "app": name.split(".", 1)[0],
                "source": "installed",
            }
    return entries


def list_actions(
    query: str | None = None,
    app: str | None = None,
    branch: str | None = None,
    max_results: int = 120,
) -> dict[str, Any]:
    """Search actions by name, menu label or tooltip."""
    branch = branch or DEFAULT_BRANCH
    entries = _entries(branch)

    tokens = [t.lower() for t in (query or "").split() if t]
    results = []
    for name, data in sorted(entries.items()):
        if app and data.get("app") != app:
            continue
        if tokens:
            haystack = " ".join(
                [name, str(data.get("label", "")), str(data.get("tip", ""))]
            ).lower()
            if not all(token in haystack for token in tokens):
                continue
        entry = {"action": name}
        if data.get("label"):
            entry["label"] = data["label"]
        if data.get("tip"):
            entry["description"] = data["tip"]
        entry["app"] = data.get("app", "")
        results.append(entry)

    total = len(results)
    truncated = total > max_results
    return {
        "count": total,
        "returned": min(total, max_results),
        "truncated": truncated,
        "actions": results[:max_results],
        "catalogue_branch": branch,
        "catalogue_size": len(entries),
        "apps": sorted({d.get("app", "") for d in entries.values() if d.get("app")}),
        "note": (
            "Action names are an unstable KiCad API and differ between releases. "
            "kicad_run_action reports RAS_INVALID, with suggestions, if a name is wrong."
        ),
    }


def group_actions(branch: str | None = None) -> dict[str, list[str]]:
    """Group every known action by its ``<app>.<tool>`` prefix."""
    groups: dict[str, list[str]] = {}
    for name in sorted(_entries(branch)):
        parts = name.split(".")
        key = ".".join(parts[:2]) if len(parts) > 2 else parts[0]
        groups.setdefault(key, []).append(name)
    return groups


def suggest(name: str, branch: str | None = None, limit: int = 5) -> list[dict[str, str]]:
    """Closest known action names, for when a caller guesses wrong."""
    entries = _entries(branch)
    close = difflib.get_close_matches(name, list(entries), n=limit, cutoff=0.5)
    if not close:
        tail = name.split(".")[-1].lower()
        close = [n for n in entries if tail and tail in n.split(".")[-1].lower()][:limit]
    return [
        {"action": n, "label": str(entries[n].get("label", ""))} for n in close
    ]


def run_action(name: str, timeout_ms: int = 10000, branch: str | None = None) -> dict[str, Any]:
    """Fire a TOOL_ACTION in the running KiCad and report what happened."""
    from . import ipc

    status_value = ipc.kicad(timeout_ms=timeout_ms).run_action(name)
    raw = getattr(status_value, "status", status_value)

    from kipy.proto.common.commands import editor_commands_pb2 as ec

    label = ipc.enum_name(ec.RunActionStatus, raw)
    explanation = {
        "RAS_OK": "Action was dispatched.",
        "RAS_INVALID": "This KiCad build has no action by that name.",
        "RAS_FRAME_NOT_OPEN": (
            "The editor window that owns this action is not open. Open the PCB or "
            "schematic editor first."
        ),
        "RAS_UNKNOWN": "KiCad returned an unknown status.",
    }.get(label, "")

    result: dict[str, Any] = {
        "action": name,
        "status": label,
        "ok": label == "RAS_OK",
        "detail": explanation,
    }

    entries = _entries(branch)
    if name in entries:
        if entries[name].get("label"):
            result["label"] = entries[name]["label"]
    if label == "RAS_INVALID":
        result["suggestions"] = suggest(name, branch)
    return result
