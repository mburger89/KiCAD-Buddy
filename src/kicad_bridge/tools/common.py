"""Shared helpers for tool modules: error shaping and result conventions."""

from __future__ import annotations

import functools
import traceback
from typing import Any, Callable


class ToolError(RuntimeError):
    """An error with a message meant to be read by the model, not a stack trace."""


def ok(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "message": message, **extra}


def wrap(fn: Callable) -> Callable:
    """Convert exceptions into structured, actionable tool results.

    An MCP tool that raises gives the caller a stack trace; one that returns a
    clear ``{"ok": false, "error": ...}`` gives it something it can act on.
    """

    @functools.wraps(fn)
    def inner(*args: Any, **kwargs: Any) -> Any:
        try:
            result = fn(*args, **kwargs)
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc), "kind": "not_found"}
        except Exception as exc:  # noqa: BLE001 - deliberate catch-all at the boundary
            from ..ipc import KiCadNotRunning
            from ..kcli import KiCadCliError

            if isinstance(exc, KiCadNotRunning):
                return {"ok": False, "error": str(exc), "kind": "kicad_not_running"}
            if isinstance(exc, KiCadCliError):
                return {
                    "ok": False,
                    "error": str(exc),
                    "kind": "cli_error",
                    "result": exc.result.to_dict(),
                }
            return {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(limit=4),
            }
        if isinstance(result, dict) and "ok" not in result:
            result = {"ok": True, **result}
        return result

    return inner


def summarise_check_report(path: Any, format: str) -> dict[str, Any]:
    """Parse a KiCad DRC/ERC JSON report into counts plus readable violations.

    Returning parsed findings rather than a file path is the difference between
    "here is a report" and "here are your three unconnected nets".
    """
    import json
    from collections import Counter
    from pathlib import Path

    path = Path(path)
    if not path.exists():
        return {"parsed": False}
    if format != "json":
        return {"parsed": False, "report_excerpt": path.read_text(errors="replace")[:4000]}
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        return {"parsed": False, "parse_error": str(exc)}

    violations: list[dict[str, Any]] = []
    for key in ("violations", "unconnected_items", "schematic_parity"):
        for entry in data.get(key, []) or []:
            violations.append(
                {
                    "category": key,
                    "severity": entry.get("severity"),
                    "type": entry.get("type"),
                    "description": entry.get("description"),
                    "items": [
                        {
                            "description": item.get("description"),
                            "pos": item.get("pos"),
                            "uuid": item.get("uuid"),
                        }
                        for item in (entry.get("items") or [])[:4]
                    ],
                }
            )

    counts = Counter(v["severity"] for v in violations if v.get("severity"))
    return {
        "parsed": True,
        "violation_count": len(violations),
        "by_severity": dict(counts),
        "clean": len(violations) == 0,
        "violations": violations[:120],
        "truncated": len(violations) > 120,
    }


def limit(items: list, max_items: int, label: str = "items") -> dict[str, Any]:
    """Truncate long lists so a query on a big board does not flood the context."""
    total = len(items)
    if max_items and total > max_items:
        return {
            label: items[:max_items],
            "count": total,
            "returned": max_items,
            "truncated": True,
            "hint": f"{total} {label} matched; narrow the filter or raise max_items.",
        }
    return {label: items, "count": total, "returned": total, "truncated": False}
