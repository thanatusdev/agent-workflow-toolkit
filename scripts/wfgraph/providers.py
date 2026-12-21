"""Provider capability table and launch-result parsing. Pure: no subprocess, no network.

Every launch goes through `orca agent launch`, so a capability is what that path gives each
provider. Only facts checked against `orca agent launch --help` and the installed CLIs'
`--help` are marked `supported`; anything unverified is `manual` (a person does it or confirms
it) or `unavailable`.
"""
from __future__ import annotations

import json

CAPABILITIES = ("launch", "model", "effort", "session_id", "status", "cancel",
                "structured_result", "usage")
LEVELS = ("supported", "manual", "unavailable")

# provider -> (executable name on PATH, orca agent id)
PROVIDERS = {
    "claude": ("claude", "claude"),
    "codex": ("codex", "codex"),
    "antigravity": ("agy", "antigravity"),
    "gemini": ("gemini", "gemini"),
}
# Providers whose effort reaches the CLI through orca --effort (checked against each --help).
EFFORT_PROVIDERS = ("claude", "codex", "antigravity")

REASONS = {
    "launch": "orca agent launch",
    "model": "orca --model",
    "effort": "orca --effort",
    "session_id": "orca_session_id in the launch --json result",
    "status": "orca agent show <session id>",
    "cancel": "close the agent's tab in Orca; orca has no cancel command",
    "structured_result": "not parsed; confirm completion by hand",
    "usage": "no usage or quota API is used",
}


def capabilities(provider: str, cli_found: bool, orca_found: bool) -> dict[str, str]:
    """Capability -> level for one provider on this host. A missing CLI makes everything
    unavailable; a missing orca makes launching manual (the command is printed, not run)."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}")
    if not cli_found:
        return {c: "unavailable" for c in CAPABILITIES}
    via_orca = "supported" if orca_found else "manual"
    return {
        "launch": via_orca,
        "model": via_orca,
        "effort": via_orca if provider in EFFORT_PROVIDERS else "manual",
        "session_id": via_orca,
        "status": via_orca,
        "cancel": "manual",
        "structured_result": "manual",
        "usage": "unavailable",
    }


class LaunchError(Exception):
    """The launch failed, or its output could not be parsed."""


def parse_launch(stdout: str) -> dict:
    """Parse `orca agent launch --json`: {"ok": true, "result": {...}}. Anything else raises
    LaunchError. Returns {"session_id": str | None, "kind": str | None}; a session id Orca did
    not report is None (status then falls back to a manual completion signal)."""
    try:
        doc = json.loads(stdout)
    except ValueError:
        raise LaunchError("orca did not print JSON")
    if not isinstance(doc, dict):
        raise LaunchError("orca JSON is not an object")
    if doc.get("ok") is not True:
        err = doc.get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        raise LaunchError(f"orca reported failure{': ' + str(msg) if msg else ''}")
    result = doc.get("result")
    if not isinstance(result, dict):
        raise LaunchError("orca JSON has no result object")
    return {"session_id": _find(result, "orca_session_id"), "kind": _kind(result)}


def _find(node, key: str, depth: int = 0):
    """First string value under `key` in nested dicts (bounded depth)."""
    if depth > 4 or not isinstance(node, dict):
        return None
    v = node.get(key)
    if isinstance(v, str) and v:
        return v
    for child in node.values():
        found = _find(child, key, depth + 1)
        if found:
            return found
    return None


def _kind(result: dict):
    outcome = result.get("outcome")
    k = outcome.get("kind") if isinstance(outcome, dict) else None
    return k if isinstance(k, str) else None
