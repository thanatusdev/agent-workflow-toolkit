"""Optional review settings from JSON files: read-only, standard library only.

Global `~/.config/agent-workflow/review.json` (or `$XDG_CONFIG_HOME/...`), then the project's
`.agent-workflow/review.json`; the project wins per key, and a missing file changes nothing.
Schema: {"version": 1, "rounds": {"complex": {"initial": 1, "followups": 2}}, "stagnation": 3}
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from .core import DEFAULT_POLICY, ReviewError

MAX_BYTES = 64 * 1024
_TOP = {"version", "rounds", "stagnation"}


def _read(path: Path) -> dict | None:
    """The validated file, or None when it does not exist; any other failure is a refusal."""
    try:
        # O_NONBLOCK so a named pipe cannot hang the open; only a regular file is read, and
        # never more than MAX_BYTES + 1 bytes, whatever the file grows to.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ReviewError(f"{path}: not a regular file")
            raw = fh.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ReviewError(f"{path}: larger than {MAX_BYTES} bytes")
        data = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:  # bad UTF-8, bad or too deep JSON
        raise ReviewError(f"{path}: cannot read as JSON: {exc}")
    if not isinstance(data, dict):
        raise ReviewError(f"{path}: must be a JSON object")
    unknown = sorted(set(data) - _TOP)
    if unknown:
        raise ReviewError(f"{path}: unknown key(s) {unknown}; allowed: {sorted(_TOP)}")
    if data.get("version", 1) != 1 or type(data.get("version", 1)) is not int:
        raise ReviewError(f"{path}: version must be 1")
    rounds = data.get("rounds", {})
    if not isinstance(rounds, dict):
        raise ReviewError(f"{path}: rounds must be an object")
    for level, lim in rounds.items():
        if level not in DEFAULT_POLICY:
            raise ReviewError(f"{path}: unknown complexity {level!r}; use {sorted(DEFAULT_POLICY)}")
        if not isinstance(lim, dict) or not lim or set(lim) - {"initial", "followups"}:
            raise ReviewError(f"{path}: rounds.{level} needs initial and/or followups only")
        for key, val in lim.items():
            if type(val) is not int or val < 0:
                raise ReviewError(f"{path}: rounds.{level}.{key} must be a non-negative integer")
    if "stagnation" in data and (type(data["stagnation"]) is not int or data["stagnation"] < 1):
        raise ReviewError(f"{path}: stagnation must be a positive integer")
    return data


def load(paths: list[Path]) -> dict:
    """Merge the files, lowest precedence first. Returns {"overrides", "stagnation", "sources"}
    (sources lists only the files that exist). Raises ReviewError on any invalid file."""
    overrides: dict = {}
    stagnation = None
    sources: list[str] = []
    for path in paths:
        data = _read(path)
        if data is None:
            continue
        sources.append(str(path))
        for level, lim in data.get("rounds", {}).items():
            overrides.setdefault(level, {}).update(lim)
        if "stagnation" in data:
            stagnation = data["stagnation"]
    return {"overrides": overrides, "stagnation": stagnation, "sources": sources}
