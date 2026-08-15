"""Symbol and footprint library discovery.

KiCad resolves ``Device:R`` through library tables: a global one in the user's
config directory and an optional project-local one. This module reproduces that
lookup so symbols can be found, inspected and copied into schematics.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from . import sexpr
from .config import kicad_config_dirs


@dataclass
class LibraryEntry:
    nickname: str
    uri: str
    type: str
    options: str
    descr: str
    scope: str  # "global" or "project"
    project_dir: str | None = None

    @property
    def resolved_path(self) -> Path | None:
        # project_dir must be threaded through: project-local tables routinely use
        # ${KIPRJMOD}, which is meaningless without it.
        path = expand_kicad_vars(self.uri, self.project_dir)
        return Path(path) if path else None

    def to_dict(self) -> dict[str, Any]:
        resolved = self.resolved_path
        return {
            "nickname": self.nickname,
            "uri": self.uri,
            "path": str(resolved) if resolved else None,
            "exists": bool(resolved and resolved.exists()),
            "type": self.type,
            "scope": self.scope,
            "description": self.descr,
        }


_VAR_RE = re.compile(r"\$\{([^}]+)\}|\$\(([^)]+)\)")


@lru_cache(maxsize=1)
def kicad_path_vars() -> dict[str, str]:
    """Resolve ``${KICAD9_SYMBOL_DIR}``-style variables from environment and config."""
    variables: dict[str, str] = {
        key: value
        for key, value in os.environ.items()
        if key.startswith("KICAD") or key in {"KIPRJMOD", "KISYSMOD"}
    }
    for config_dir in kicad_config_dirs():
        common = config_dir / "kicad_common.json"
        if not common.exists():
            continue
        try:
            import json

            data = json.loads(common.read_text())
            for key, value in (data.get("environment", {}).get("vars", {}) or {}).items():
                variables.setdefault(key, str(value))
        except Exception:
            continue
    return variables


def expand_kicad_vars(uri: str, project_dir: str | Path | None = None) -> str:
    variables = dict(kicad_path_vars())
    if project_dir:
        variables["KIPRJMOD"] = str(project_dir)

    def substitute(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return variables.get(name, match.group(0))

    return _VAR_RE.sub(substitute, uri)


def parse_lib_table(
    path: Path, scope: str, project_dir: str | Path | None = None
) -> list[LibraryEntry]:
    if not path.exists():
        return []
    try:
        root = sexpr.parse_file(path)
    except Exception:
        return []
    entries = []
    for lib in sexpr.find_all(root, "lib"):
        entries.append(
            LibraryEntry(
                nickname=str(sexpr.get_value(lib, "name", default="")),
                uri=str(sexpr.get_value(lib, "uri", default="")),
                type=str(sexpr.get_value(lib, "type", default="")),
                options=str(sexpr.get_value(lib, "options", default="")),
                descr=str(sexpr.get_value(lib, "descr", default="")),
                scope=scope,
                project_dir=str(project_dir) if project_dir else None,
            )
        )
    return entries


def library_tables(kind: str, project_dir: str | Path | None = None) -> list[LibraryEntry]:
    """All library entries for ``kind`` ("sym" or "fp"), project entries first."""
    filename = "sym-lib-table" if kind == "sym" else "fp-lib-table"
    entries: list[LibraryEntry] = []
    if project_dir:
        entries.extend(
            parse_lib_table(Path(project_dir) / filename, "project", project_dir)
        )
    for config_dir in kicad_config_dirs():
        found = parse_lib_table(config_dir / filename, "global", project_dir)
        if found:
            entries.extend(found)
            break
    # De-duplicate by nickname, project scope winning.
    seen: dict[str, LibraryEntry] = {}
    for entry in entries:
        seen.setdefault(entry.nickname, entry)
    return list(seen.values())


def resolve_library(
    nickname: str, kind: str = "sym", project_dir: str | Path | None = None
) -> Path | None:
    for entry in library_tables(kind, project_dir):
        if entry.nickname == nickname:
            path = Path(expand_kicad_vars(entry.uri, project_dir))
            return path if path.exists() else None
    return None


def load_symbol_library(path: Path) -> list:
    root = sexpr.parse_file(path)
    if not root or str(root[0]) != "kicad_symbol_lib":
        raise ValueError(f"{path} is not a KiCad symbol library")
    return root


def list_symbols_in_library(path: Path) -> list[dict[str, Any]]:
    root = load_symbol_library(path)
    results = []
    for symbol in sexpr.find_all(root, "symbol"):
        if len(symbol) < 2 or not isinstance(symbol[1], str):
            continue
        props = sexpr.prop_dict(symbol)
        results.append(
            {
                "name": str(symbol[1]),
                "description": props.get("Description", ""),
                "keywords": props.get("ki_keywords", ""),
                "footprint": props.get("Footprint", ""),
                "datasheet": props.get("Datasheet", ""),
                "value": props.get("Value", ""),
                "pin_count": _count_pins(symbol),
            }
        )
    return results


def _count_pins(symbol: list) -> int:
    return sum(1 for _ in sexpr.find_all(symbol, "pin", recursive=True))


def extract_symbol_definition(lib_id: str, project_dir: str | Path | None = None) -> list | None:
    """Pull a symbol's full definition out of its library, ready to embed in a schematic.

    KiCad schematics carry a ``lib_symbols`` cache; a placed symbol whose definition
    is missing from that cache shows up as a broken part.
    """
    if ":" not in lib_id:
        return None
    nickname, entry_name = lib_id.split(":", 1)
    library_path = resolve_library(nickname, "sym", project_dir)
    if library_path is None:
        return None

    root = load_symbol_library(library_path)
    for symbol in sexpr.find_all(root, "symbol"):
        if len(symbol) > 1 and str(symbol[1]) == entry_name:
            copy = _deep_copy(symbol)
            copy[1] = lib_id  # schematics key the cache by full lib id
            _rewrite_child_symbol_names(copy, entry_name, lib_id)
            return copy
    return None


def _rewrite_child_symbol_names(symbol: list, old_name: str, new_name: str) -> None:
    """Sub-unit symbols are named ``<parent>_<unit>_<style>``."""
    for child in sexpr.find_all(symbol, "symbol"):
        if len(child) > 1 and isinstance(child[1], str) and child[1].startswith(f"{old_name}_"):
            child[1] = new_name + child[1][len(old_name):]


def _deep_copy(node: Any) -> Any:
    if isinstance(node, list):
        return [_deep_copy(child) for child in node]
    return node


def search_symbols(
    query: str, project_dir: str | Path | None = None, max_results: int = 60
) -> list[dict[str, Any]]:
    tokens = [t.lower() for t in query.split() if t]
    results: list[dict[str, Any]] = []
    for entry in library_tables("sym", project_dir):
        path = entry.resolved_path
        if not path or not path.exists():
            continue
        try:
            symbols = list_symbols_in_library(path)
        except Exception:
            continue
        for symbol in symbols:
            haystack = " ".join(
                [symbol["name"], symbol["description"], symbol["keywords"]]
            ).lower()
            if all(token in haystack for token in tokens):
                results.append({**symbol, "lib_id": f"{entry.nickname}:{symbol['name']}"})
                if len(results) >= max_results:
                    return results
    return results


def search_footprints(
    query: str, project_dir: str | Path | None = None, max_results: int = 60
) -> list[dict[str, Any]]:
    tokens = [t.lower() for t in query.split() if t]
    results: list[dict[str, Any]] = []
    for entry in library_tables("fp", project_dir):
        path = entry.resolved_path
        if not path or not path.is_dir():
            continue
        try:
            names = sorted(p.stem for p in path.glob("*.kicad_mod"))
        except OSError:
            continue
        for name in names:
            haystack = f"{entry.nickname} {name}".lower()
            if all(token in haystack for token in tokens):
                results.append(
                    {
                        "fp_id": f"{entry.nickname}:{name}",
                        "library": entry.nickname,
                        "name": name,
                        "path": str(path / f"{name}.kicad_mod"),
                    }
                )
                if len(results) >= max_results:
                    return results
    return results
