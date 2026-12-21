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
# Orca 1.4.314 refuses launch-time model selection for gemini ("does not support launch-time
# model selection"), so a model or effort there is advisory.
MODEL_PROVIDERS = ("claude", "codex", "antigravity")

REASONS = {
    "launch": "orca agent launch",
    "model": "orca --model",
    "effort": "orca --effort",
    "session_id": "outcome.sessionId (chat) or the terminal handle in the launch --json result",
    "status": "orca agent show <session id> for chats; the runner does not poll it",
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
        "model": via_orca if provider in MODEL_PROVIDERS else "manual",
        "effort": via_orca if provider in EFFORT_PROVIDERS else "manual",
        "session_id": via_orca,  # chat session id, else the terminal handle
        "status": "manual",  # `orca agent show` takes chat session ids; nothing polls it
        "cancel": "manual",
        "structured_result": "manual",
        "usage": "unavailable",
    }


class LaunchError(Exception):
    """The launch failed, or its output could not be parsed. `ambiguous` means an agent may
    already be running (the reply was lost, unparseable or its prompt undelivered), so the
    task keeps its slot and worktree until a person says how it ended."""

    def __init__(self, message: str, ambiguous: bool = False):
        super().__init__(message)
        self.ambiguous = ambiguous


def _no_duplicates(pairs: list) -> dict:
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def load_json(text: str):
    """Strict JSON for orca replies: no NaN/Infinity, no duplicate keys, and a reply nested
    too deeply for the parser is an error, never a crash. Raises ValueError."""
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("JSON nested too deeply")


LAUNCH_KINDS = ("structured", "terminal")  # outcome.kind values of Orca 1.4.314


def parse_launch(stdout: str) -> dict:
    """Parse `orca agent launch --json`: {"ok": true, "result": {...}}. Anything else raises
    LaunchError, whose message carries Orca's error text and operation id when it gave them.
    Returns {"session_id", "reference", "kind"}: `reference` is the chat session id, else the
    terminal handle, else None (completion is then a manual signal with nothing to look up).
    A prompt Orca reports as not delivered is an ambiguous failure: the agent exists."""
    try:
        doc = load_json(stdout)
    except ValueError:
        raise LaunchError("orca did not print valid JSON", ambiguous=True)
    if not isinstance(doc, dict):
        raise LaunchError("orca JSON is not an object", ambiguous=True)
    if doc.get("ok") is not True:
        detail = error_detail(doc)
        raise LaunchError("orca reported failure" + detail, ambiguous=not clear_refusal(doc))
    op = _find(doc, "operationId")
    recover = (f" (operationId {op}; recover with --retry-launch, do not relaunch)" if op else "")
    result = doc.get("result")
    if not isinstance(result, dict):
        raise LaunchError("orca JSON has no result object" + recover, ambiguous=True)
    outcome = result.get("outcome")
    if not (isinstance(outcome, dict) and outcome.get("kind") in LAUNCH_KINDS):
        # a launch always reports which surface it started
        raise LaunchError("orca result has no launch outcome" + recover, ambiguous=True)
    handle = outcome.get("handle") if isinstance(outcome.get("handle"), str) else None
    if outcome["kind"] == "terminal":
        if not handle:
            raise LaunchError("orca terminal launch reported no handle" + recover, ambiguous=True)
        session = None  # a terminal is found by its handle, never by an unrelated chat id
    else:
        session = outcome.get("sessionId")
        if not (isinstance(session, str) and session):
            session = _find(result, "orca_session_id")
    reference = session or handle
    prompt = result.get("prompt")
    state = prompt.get("outcome") if isinstance(prompt, dict) else None
    if isinstance(prompt, dict) and "outcome" in prompt and not (isinstance(state, str) and state):
        # a prompt result that names no state may hide an undelivered prompt: unknown launch
        raise LaunchError("orca prompt result has no usable outcome"
                          + (f" (reference {reference})" if reference else "") + recover,
                          ambiguous=True)
    if state == "not-delivered":
        raise LaunchError("the agent started but its prompt was not delivered"
                          + (f" (reference {reference})" if reference else "")
                          + recover, ambiguous=True)
    return {"session_id": session, "reference": reference, "kind": _kind(result),
            "prompt": state if isinstance(state, str) else None}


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


def clear_refusal(doc) -> bool:
    """True only for a reply that says nothing started: an explicit `ok: false`, with no
    operation id and no `launchOutcome: unknown` (Orca's marker for a launch it cannot vouch
    for). Everything else, including a reply with no `ok`, may hide a running agent."""
    if not isinstance(doc, dict) or doc.get("ok") is not False:
        return False
    err = doc.get("error")  # a real refusal carries an error object with a text message
    msg = err.get("message") if isinstance(err, dict) else None
    if not (isinstance(msg, str) and msg.strip()):
        return False
    if _find(doc, "operationId"):
        return False
    return not _has_value(doc, "launchOutcome", "unknown")


def _has_value(node, key: str, value, depth: int = 0) -> bool:
    if depth > 4 or not isinstance(node, dict):
        return False
    return node.get(key) == value or any(_has_value(c, key, value, depth + 1)
                                         for c in node.values())


def error_detail(doc) -> str:
    """': <message> (operationId <id>)' from an orca JSON error, bounded and printable."""
    if not isinstance(doc, dict):
        return ""
    err = doc.get("error")
    msg = err.get("message") if isinstance(err, dict) else err
    op = _find(doc, "operationId")
    out = f": {msg}" if isinstance(msg, str) and msg else ""
    if op:
        out += f" (operationId {op}; recover with --retry-launch, do not relaunch)"
    return out if out.isprintable() else repr(out)
