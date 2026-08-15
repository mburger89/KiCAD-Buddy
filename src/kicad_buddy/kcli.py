"""Thin, safe wrapper around ``kicad-cli``.

``kicad-cli`` is the headless half of KiCad and covers everything the IPC API
does not: ERC, DRC, every export format, jobsets, and library upgrades. It works
whether or not KiCad is running, which makes it the reliable backbone for
manufacturing output.
"""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .config import find_kicad_cli


class KiCadCliError(RuntimeError):
    def __init__(self, result: "CliResult") -> None:
        super().__init__(result.summary())
        self.result = result


@dataclass
class CliResult:
    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    outputs: list[str]

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def summary(self) -> str:
        tail = (self.stderr or self.stdout or "").strip().splitlines()
        detail = "\n".join(tail[-12:]) if tail else "(no output)"
        return f"kicad-cli exited {self.returncode}\n$ {shlex.join(self.command)}\n{detail}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "command": shlex.join(self.command),
            "returncode": self.returncode,
            "stdout": self.stdout.strip(),
            "stderr": self.stderr.strip(),
            "outputs": self.outputs,
        }


def _flatten(options: dict[str, Any] | None) -> list[str]:
    """Turn ``{"layers": "F.Cu,B.Cu", "no-x2": True, "exclude-dnp": False}`` into flags."""
    args: list[str] = []
    for key, value in (options or {}).items():
        if value is None or value is False:
            continue
        flag = key if key.startswith("-") else f"--{key.replace('_', '-')}"
        if value is True:
            args.append(flag)
        elif isinstance(value, (list, tuple)):
            args.extend([flag, ",".join(str(v) for v in value)])
        else:
            args.extend([flag, str(value)])
    return args


def run(
    args: Sequence[str],
    *,
    outputs: Sequence[str] = (),
    timeout: int = 900,
    check: bool = True,
    allowed_returncodes: Sequence[int] = (0,),
) -> CliResult:
    """Run ``kicad-cli`` with ``args``."""
    cli = find_kicad_cli()
    if not cli:
        raise KiCadCliError(
            CliResult(
                command=["kicad-cli", *args],
                returncode=127,
                stdout="",
                stderr=(
                    "kicad-cli not found. Install KiCad 9+ or set the KICAD_CLI environment "
                    "variable to the full path of the kicad-cli binary."
                ),
                outputs=[],
            )
        )

    command = [cli, *[str(a) for a in args]]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise KiCadCliError(
            CliResult(command, 124, exc.stdout or "", f"Timed out after {timeout}s", [])
        ) from exc

    existing = [str(p) for p in outputs if Path(p).exists()]
    result = CliResult(command, proc.returncode, proc.stdout, proc.stderr, existing)
    if check and proc.returncode not in allowed_returncodes:
        raise KiCadCliError(result)
    return result


def export(
    domain: str,
    fmt: str,
    source: str,
    output: str,
    options: dict[str, Any] | None = None,
    *,
    timeout: int = 900,
) -> CliResult:
    """``kicad-cli <domain> export <fmt> --output <output> [options] <source>``."""
    args = [domain, "export", fmt, "--output", str(output), *_flatten(options), str(source)]
    return run(args, outputs=[output], timeout=timeout)


def version() -> str | None:
    try:
        return run(["version"], check=False).stdout.strip() or None
    except Exception:
        return None
