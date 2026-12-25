"""Provider capability table and launch-result parsing. Pure: no subprocess, no network.

The table is the one place that says what each CLI, and Orca, can do. A level says who does it:

- supported: the toolkit does it through a documented Orca or CLI interface;
- advisory: the preference or guidance is recorded or noted, but nothing enforces it;
- manual: a person does it, with a documented command of the CLI or Orca;
- unavailable: no documented or verified interface, or the CLI (or Orca) is missing.

Checked against `orca agent launch --help` (Orca 1.4.318), `claude --help` (2.1.352),
`codex --help` (0.179.0), `agy --help` (1.6.1) and the vendors' slash-command docs. Gemini CLI
was not installed, so what only its own CLI would do is `unavailable`, not guessed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

CAPABILITIES = ("launch", "model", "effort", "usage", "context", "compaction", "cancel",
                "structured_result", "resume", "subagents", "hooks", "permissions")
LEVELS = ("supported", "advisory", "manual", "unavailable")

# provider -> (executable name on PATH, orca agent id)
PROVIDERS = {
    "claude": ("claude", "claude"),
    "codex": ("codex", "codex"),
    "antigravity": ("agy", "antigravity"),
    "gemini": ("gemini", "gemini"),
}
# provider -> CLI flags that make a session read-only (None: no flag is known). Launch flags
# for the adapter; the toolkit passes none through Orca (see wfspecialist.permission).
READ_ONLY_FLAGS = {
    "claude": ["--permission-mode", "plan"],
    "codex": ["--sandbox", "read-only"],
    "antigravity": ["--mode", "plan"],
    "gemini": None,  # CLI not installed where this was checked: no flag is guessed
}
# Capabilities that go through Orca: they follow Orca's agent list, and without Orca they become
# manual. The others follow the CLI on this machine's PATH (`cancel` takes either).
ORCA_BOUND = ("launch", "model", "effort")

_LAUNCH = ("supported", "orca agent launch (not probed); a terminal launch returns a handle "
                        "`orca agent show` cannot look up")
_MODEL = ("supported", "orca agent launch --model")
_EFFORT = ("supported", "orca agent launch --effort (needs a model)")
_CANCEL = ("manual", "close the agent's tab in Orca; the toolkit stops no agent")
_SUBAGENTS = ("advisory", "the CLI runs its own; the global rules only say when to spawn one")
_UNVERIFIED = ("unavailable", "not verified: Gemini CLI was not installed when checked")


def _result(flag: str) -> tuple[str, str]:
    return ("manual", f"confirm completion by hand; {flag} works in headless runs only")


TABLE = {
    "claude": {
        "launch": _LAUNCH, "model": _MODEL, "effort": _EFFORT,
        "usage": ("manual", "/usage in the session; the toolkit reads no usage or quota API"),
        "context": ("manual", "/context in the session"),
        "compaction": ("supported", "install-claude-settings sets the auto-compact window; "
                                    "/compact by hand"),
        "cancel": _CANCEL,
        "structured_result": _result("--json-schema"),
        "resume": ("manual", "claude --resume <session>"),
        "subagents": _SUBAGENTS,
        "hooks": ("supported", "install-claude-settings installs the context-guard hook"),
        "permissions": ("manual", "--permission-mode or /permissions; the toolkit changes none"),
    },
    "codex": {
        "launch": _LAUNCH, "model": _MODEL, "effort": _EFFORT,
        "usage": ("manual", "/status in the session; the toolkit reads no usage or quota API"),
        "context": ("manual", "/status in the session"),
        "compaction": ("manual", "/compact in the session"),
        "cancel": _CANCEL,
        "structured_result": _result("codex exec --output-schema"),
        "resume": ("manual", "codex resume <session>"),
        "subagents": _SUBAGENTS,
        "hooks": ("manual", "hooks.json or config.toml, reviewed with /hooks; none installed"),
        "permissions": ("manual", "--sandbox, --ask-for-approval or /permissions; the toolkit "
                                  "changes none"),
    },
    "antigravity": {
        "launch": _LAUNCH, "model": _MODEL, "effort": _EFFORT,
        "usage": ("manual", "agy usage; the toolkit does not call it"),
        "context": ("manual", "/context in the session"),
        "compaction": ("unavailable", "no documented context compaction command found "
                                      "(agy conversations compact shrinks saved files)"),
        "cancel": _CANCEL,
        "structured_result": _result("--json-schema"),
        "resume": ("manual", "agy --conversation <id> or --continue"),
        "subagents": _SUBAGENTS,
        "hooks": ("manual", "a plugin's hooks.json; none installed"),
        "permissions": ("manual", "--mode, --sandbox or /permissions; the toolkit changes none"),
    },
    "gemini": {
        "launch": _LAUNCH,
        "model": ("advisory", "Orca refuses launch-time model selection; not passed"),
        "effort": ("advisory", "no checked effort path; not passed"),
        "usage": _UNVERIFIED, "context": _UNVERIFIED, "compaction": _UNVERIFIED,
        "cancel": _CANCEL,
        "structured_result": ("manual", "confirm completion by hand"),
        "resume": _UNVERIFIED, "subagents": _UNVERIFIED, "hooks": _UNVERIFIED,
        "permissions": _UNVERIFIED,
    },
}

# What Orca itself offers, whichever agent it runs.
ORCA_TABLE = {
    "launch": ("supported", "orca agent launch"),
    "model": ("supported", "--model, for the agents Orca can select one for"),
    "effort": ("supported", "--effort, with --model"),
    "usage": ("unavailable", "no usage or quota command"),
    "context": ("unavailable", "no context inspection command"),
    "compaction": ("unavailable", "no compaction command"),
    "cancel": ("manual", "orca orchestration worker-stop or terminal close; the toolkit calls "
                         "neither"),
    "structured_result": ("manual", "a worker's report is read by a person"),
    "resume": ("unavailable", "no command resumes a session (--retry-launch only recovers a "
                              "lost launch)"),
    "subagents": ("supported", "orca orchestration worker-start (review inside an Orca session)"),
    "hooks": ("manual", "orca agent hooks status|on|off"),
    "permissions": ("manual", "orca orchestration deny answers a worker's permission prompt, and "
                              "approve does where the user lets coordinators approve; the "
                              "toolkit calls neither"),
}


@dataclass(frozen=True)
class Adapter:
    """One provider: data plus fixed code. `capabilities` holds a (level, note) pair for every
    name in CAPABILITIES; `source` is built-in, global or project; `result` names a parser in
    PARSERS (a config file can only name one, never supply code)."""
    name: str
    executable: str
    orca_id: str
    capabilities: dict
    source: str
    result: str

    def launch_options(self, model: str | None,
                       effort: str | None) -> tuple[str | None, str | None, list[str]]:
        """(model, effort, notes) to pass to orca: a flag this adapter does not support is left
        out, with a note saying so."""
        notes: list[str] = []
        if model and self.capabilities["model"][0] != "supported":
            notes.append(f"model {model} not passed: orca cannot select a model for {self.name}")
            model = None
        if effort and self.capabilities["effort"][0] != "supported":
            notes.append(f"effort {effort} not passed: advisory "
                         f"({self.name} has no checked effort path)")
            effort = None
        return model, effort, notes


BUILTINS = {
    name: Adapter(name, exe, orca_id, TABLE[name], "built-in", "orca-json")
    for name, (exe, orca_id) in PROVIDERS.items()
}


ADAPTER_MAX = 16
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ADAPTER_KEYS = ("executable", "orca_agent", "capabilities", "result")


def validate_adapters(doc, source: str, reserved: tuple = ()) -> dict:
    """The adapters of one `adapters.json` (`source` names the file in messages), as
    {name: spec}. Pure; raises ValueError naming the file and the field. `reserved` holds names
    already taken (built-ins, the other layer). Nothing in a spec is free text."""
    def bad(field, why):
        raise ValueError(f"{source}: {field}: {why}")

    if not isinstance(doc, dict):
        bad("(top level)", "must be an object")
    for k in doc:
        if k not in ("version", "adapters"):
            bad(k, "unknown key")
    if doc.get("version") != 1 or isinstance(doc.get("version"), bool):
        bad("version", "must be 1")
    adapters = doc.get("adapters")
    if not isinstance(adapters, dict):
        bad("adapters", "must be an object")
    if len(adapters) > ADAPTER_MAX:
        bad("adapters", f"at most {ADAPTER_MAX} adapters")
    taken = set(BUILTINS) | set(reserved)
    out = {}
    for name, spec in adapters.items():
        if not _NAME_RE.fullmatch(name):
            bad("adapters", "an adapter name must match ^[a-z][a-z0-9-]{0,31}$")
        if name in taken:
            bad(f"adapters.{name}", "name is a built-in or already declared")
        where = f"adapters.{name}"
        if not isinstance(spec, dict):
            bad(where, "must be an object")
        for k in spec:
            if k not in _ADAPTER_KEYS:
                bad(f"{where}.{visible(k)}", "unknown key")
        for k in ("executable", "orca_agent"):
            v = spec.get(k)
            if not (isinstance(v, str) and _TOKEN_RE.fullmatch(v)):
                bad(f"{where}.{k}", "must be one token matching ^[A-Za-z0-9._-]{1,64}$")
        caps = spec.get("capabilities", {})
        if not isinstance(caps, dict):
            bad(f"{where}.capabilities", "must be an object")
        for cap, level in caps.items():
            if cap not in CAPABILITIES:
                bad(f"{where}.capabilities.{visible(cap)}", "unknown capability")
            if level not in LEVELS:
                bad(f"{where}.capabilities.{cap}", f"level must be one of {', '.join(LEVELS)}")
            if level == "supported" and cap not in ORCA_BOUND:
                bad(f"{where}.capabilities.{cap}",
                    "only launch, model and effort may be supported")
        if spec.get("result", "orca-json") != "orca-json":
            bad(f"{where}.result", "must be orca-json")
        out[name] = spec
    return out


def custom_adapter(name: str, spec: dict, source: str, path) -> Adapter:
    """An Adapter from a validated spec. An undeclared capability is unavailable; the notes are
    fixed text, never taken from the file."""
    declared = spec.get("capabilities", {})
    caps = {}
    for cap in CAPABILITIES:
        if cap in declared:
            caps[cap] = (declared[cap], f"declared in {path}")
        else:
            caps[cap] = ("unavailable", f"not declared in {path}")
    return Adapter(name, spec["executable"], spec["orca_agent"], caps, source,
                   spec.get("result", "orca-json"))


def _supporting(capability: str) -> tuple[str, ...]:
    return tuple(p for p in PROVIDERS if TABLE[p][capability][0] == "supported")


# Providers whose model and effort reach the CLI through orca.
MODEL_PROVIDERS = _supporting("model")
EFFORT_PROVIDERS = _supporting("effort")


def describe(provider, cli_found: bool,
             orca_listed: bool | None) -> dict[str, dict[str, str]]:
    """Capability -> {level, note} for one provider on this host. `provider` is a built-in name
    or an Adapter (a custom one). `cli_found` (the CLI is on the
    local PATH) and `orca_listed` (Orca lists the agent; None: Orca's list cannot be had) are
    separate states, since Orca may list a custom or remote agent, or leave out a disabled one.
    ORCA_BOUND follows Orca's list, and is manual for a local CLI when there is no list."""
    if isinstance(provider, Adapter):
        adapter = provider
    elif provider in BUILTINS:
        adapter = BUILTINS[provider]
    else:
        raise ValueError(f"unknown provider {provider!r}")
    exe = adapter.executable
    out = {}
    for cap in CAPABILITIES:
        level, note = adapter.capabilities[cap]
        if cap == "cancel" and orca_listed:
            pass
        elif cap in ORCA_BOUND and orca_listed is not None:
            if not orca_listed:
                level, note = "unavailable", "Orca does not list this agent"
        elif not cli_found:
            level, note = "unavailable", f"{exe} is not on PATH"
        elif cap == "cancel":
            note = f"interrupt or close the terminal `{exe}` runs in; the toolkit stops no agent"
        elif cap in ORCA_BOUND and level == "supported":
            level, note = "manual", f"Orca is not usable: start `{exe}` yourself and choose there"
        out[cap] = {"level": level, "note": note}
    return out


def capabilities(provider: str, cli_found: bool, orca_listed: bool | None) -> dict[str, str]:
    """`describe`, levels only."""
    return {c: v["level"] for c, v in describe(provider, cli_found, orca_listed).items()}


def describe_orca(found: bool, readable: bool) -> dict[str, dict[str, str]]:
    """Capability -> {level, note} for Orca. `readable` is False when orca is on PATH but
    `orca agent installed` fails: what the toolkit drives through it is then manual."""
    out = {}
    for cap in CAPABILITIES:
        level, note = ORCA_TABLE[cap]
        if not found:
            level, note = "unavailable", "orca is not on PATH"
        elif not readable and level == "supported":
            level, note = "manual", f"`orca agent installed` failed: by hand, {note}"
        out[cap] = {"level": level, "note": note}
    return out


def launch_options(agent: str, model: str | None,
                   effort: str | None) -> tuple[str | None, str | None, list[str]]:
    """(model, effort, notes) to pass to orca: a flag the agent does not support is left out,
    with a note saying so. An agent the table does not know keeps both."""
    if agent not in BUILTINS:
        return model, effort, []
    return BUILTINS[agent].launch_options(model, effort)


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


# Every launch goes through `orca agent launch`, so one parser reads every adapter's result.
PARSERS = {"orca-json": parse_launch}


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
