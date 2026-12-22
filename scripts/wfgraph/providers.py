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


def visible(text) -> str:
    """Display form of text that came from outside (Orca replies, selectors, task fields):
    every control character (ANSI escapes, CR, LF, ...) shows as a \\xNN escape, so it cannot
    rewrite the operator's terminal or forge a line that looks like a status message."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" if ord(c) < 256
                   else f"\\u{ord(c):04x}" for c in str(text))


class LaunchError(Exception):
    """The launch failed, or its output could not be parsed. `ambiguous` means an agent may
    already be running (the reply was lost, unparseable or its prompt undelivered), so the
    task keeps its slot and worktree until a person says how it ended."""

    def __init__(self, message: str, ambiguous: bool = False, operation_id: str | None = None):
        super().__init__(message)
        self.ambiguous = ambiguous
        self.operation_id = operation_id  # Orca's id for a lost launch, for --retry-launch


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
    """`_parse_launch`, with the operation id Orca named (if any) kept on a LaunchError."""
    try:
        return _parse_launch(stdout)
    except LaunchError as exc:
        if exc.operation_id is None:
            try:
                exc.operation_id = operation_id(load_json(stdout))
            except ValueError:
                pass
        raise


def operation_id(doc) -> str | None:
    """The operationId in an orca JSON reply, or None."""
    return _find(doc, "operationId") if isinstance(doc, dict) else None


def _parse_launch(stdout: str) -> dict:
    """Parse `orca agent launch --json`: {"ok": true, "result": {...}}. Anything else raises
    LaunchError, whose message carries Orca's error text and operation id when it gave them.
    Returns {"session_id", "reference", "kind", "prompt"}: `reference` is the chat session id,
    else the terminal handle. A launch with neither is an ambiguous LaunchError, and so is a
    prompt receipt that is not one of PROMPT_STATES. A prompt Orca reports as not delivered is an ambiguous failure: the agent exists."""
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
    recover = (f" (operationId {visible(op)}; recover with --retry-launch, do not relaunch)" if op else "")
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
    if not reference:
        # Orca gives every launch a session id or a handle; with neither, nothing says
        # whether an agent exists or how to find it
        raise LaunchError("orca launch reported no session id or handle" + recover,
                          ambiguous=True)
    where = f" (reference {visible(reference)})"
    state = None
    if "prompt" in result:
        state = _prompt_state(result["prompt"])
        if state is None:
            # a prompt receipt that is not one of Orca's known shapes may hide an undelivered
            # prompt: unknown launch
            raise LaunchError("orca prompt receipt is not a known shape" + where + recover,
                              ambiguous=True)
    if state == "not-delivered":
        raise LaunchError("the agent started but its prompt was not delivered" + where
                          + recover, ambiguous=True)
    return {"session_id": session, "reference": reference, "kind": _kind(result),
            "prompt": state}


PROMPT_STATES = ("journaled", "handed-to-terminal", "not-delivered", "unconfirmed")  # Orca 1.4.314


def _prompt_state(prompt) -> str | None:
    """The outcome of a prompt receipt, or None when the receipt is not a shape Orca documents:
    an object whose `outcome` is one of PROMPT_STATES, and `journaled` also has a string
    `messageId`."""
    if not isinstance(prompt, dict):
        return None
    state = prompt.get("outcome")
    if state not in PROMPT_STATES:
        return None
    if state == "journaled" and not (isinstance(prompt.get("messageId"), str)
                                     and prompt["messageId"]):
        return None
    return state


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
    out = f": {visible(msg)}" if isinstance(msg, str) and msg else ""
    if op:
        out += f" (operationId {visible(op)}; recover with --retry-launch, do not relaunch)"
    return out
