#!/usr/bin/env python3
"""agent-workflow context guard: a Claude Code hook (PostToolUse, UserPromptSubmit and Stop).

Every API call re-reads the whole context, so a long session costs tokens on every turn.
Once the context passes AW_CONTEXT_WARN tokens (default 150000), this hook tells the agent,
once, to finish the current step and hand off to a fresh session; it repeats every
AW_CONTEXT_STEP tokens (default 50000) after that. On Stop, past AW_CONTEXT_BLOCK tokens
(default 180000, just below the 200000 compact window; 0 turns it off) it blocks the agent from
ending its turn once per step, so it writes the handoff first, then (a task's writer only) runs
`workflow.py release` and `workflow.py switch` (path from AW_WORKFLOW_SCRIPT). The hook only
changes that instruction (advisory): it reads no ownership state and runs nothing new; the
fencing is enforced by release and switch, which refuse a takeover whose handoff does not name
the worktree's HEAD and branch or that changed after the release (a GitHub comment is attested,
not read). aw cannot prove this session stopped, so the agent is told to edit nothing after
writing the handoff. A stop already
forced by a hook always passes, so the handoff isn't verified, and a turn that compacts before
it ends is missed. Otherwise it prints nothing.

The defaults come from an optional context.json (global, then the project's, which may only
tighten; see read_policy and resolve below), per model; the env vars above win. A layer that
cannot be read or validated is skipped, so a broken file never turns the guard off.

Reads the context size from the last main-thread API usage in the session transcript.
Standard library only. Any error exits 0 silently: a hook must never break a session.
Installed by `workflow.py install-claude-settings`; edit it in the toolkit, not in place.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

TAIL_BYTES = 2_000_000  # the last usage record is near the end; never read a whole transcript


def _count(value) -> int:
    """A token count: a whole number of at least 0 (or absent); anything else is malformed."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**12:
        raise ValueError("malformed token count")
    return value


def valid_model(model) -> bool:
    """The one model-id rule (config keys, --model, transcripts, recorded state)."""
    return isinstance(model, str) and 0 < len(model) <= 200 \
        and all(c.isprintable() and not c.isspace() for c in model)


def last_usage(transcript: Path) -> tuple[int, str | None] | None:
    """(input-side tokens, model id) of the last main-thread API call in the transcript, or None
    when there is none or its usage record is malformed (never an exception about its content)."""
    with transcript.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - TAIL_BYTES))
        lines = fh.read().splitlines()
    for raw in reversed(lines):
        if b'"usage"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            continue  # the first line of the tail is usually cut
        if not isinstance(entry, dict):
            return None  # a usage-bearing line we cannot read: do not fall back to an older record
        msg = entry.get("message")
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        if not isinstance(msg, dict):
            return None
        usage = msg.get("usage") or {}
        if usage:
            if not isinstance(usage, dict):
                return None
            try:
                tokens = sum(_count(usage.get(k)) for k in
                             ("input_tokens", "cache_creation_input_tokens",
                              "cache_read_input_tokens"))
            except ValueError:
                return None
            model = msg.get("model")
            return tokens, (model if valid_model(model) else None)
    return None


def context_tokens(transcript: Path) -> int | None:
    """Input-side tokens of the last main-thread API call recorded in the transcript."""
    found = last_usage(transcript)
    return None if found is None else found[0]


# --------------------------------------------------------------------------- context policy
# context.json: per-provider and per-model thresholds. The hook is installed as one copied file,
# so the reader, validator and resolver live here, and `workflow.py context` loads this file.

POLICY_MAX_BYTES = 64 * 1024
POLICY_PROVIDERS = ("claude", "codex", "antigravity", "gemini")  # a test pins this to PROVIDERS
POLICY_DEFAULTS = {"warn": 150_000, "compact": 180_000, "handoff": 200_000, "step": 50_000,
                   "idle_minutes": 240, "base_drift": 20, "max_compactions": 1}
POLICY_RANGES = {"warn": (1, 10_000_000), "compact": (1, 10_000_000),
                 "handoff": (1, 10_000_000), "step": (1, 10_000_000),
                 "idle_minutes": (1, 525_600), "base_drift": (1, 100_000),
                 "max_compactions": (0, 100)}
POLICY_ENV = (("claude", "AW_CONTEXT_WARN", "warn"), ("claude", "AW_CONTEXT_BLOCK", "compact"),
              ("claude", "AW_CONTEXT_STEP", "step"))


def _pairs(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _open_policy(path: Path, untrusted: bool) -> int | None:
    """An fd for the file, or None when it does not exist. A project (untrusted) file is opened
    relative to its directory's own no-follow descriptor, so neither the directory nor the file
    can be a symlink, even if one is swapped in while we run. Where that is not possible the
    untrusted file is not read at all (an existing one is an error)."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | (nofollow if untrusted else 0)
    dfd = None
    try:
        if untrusted:
            if not (nofollow and os.open in os.supports_dir_fd):
                if os.path.lexists(path):
                    raise ValueError("not read: no safe way to open it on this platform")
                return None
            dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow)
            return os.open(path.name, flags, dir_fd=dfd)
        return os.open(path, flags)
    except FileNotFoundError:
        if os.path.islink(path):
            raise ValueError("a symlink to a missing file") from None
        return None
    except OSError as exc:
        raise ValueError(f"cannot open ({exc.strerror or 'error'})") from None
    finally:
        if dfd is not None:
            os.close(dfd)


def read_policy(path, untrusted: bool = False) -> dict | None:
    """The validated context.json, or None when the file does not exist. Anything else raises
    ValueError (a message with no file content). `untrusted`: a project file, which may not be
    a symlink nor sit in a symlinked directory. Never blocks on a FIFO."""
    fd = _open_policy(Path(path), untrusted)
    if fd is None:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ValueError("not a regular file")
            raw = fh.read(POLICY_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read ({exc.strerror or 'error'})") from None
    if len(raw) > POLICY_MAX_BYTES:
        raise ValueError(f"larger than {POLICY_MAX_BYTES} bytes")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None
    except ValueError as exc:  # includes UnicodeDecodeError
        raise ValueError(f"not valid JSON ({type(exc).__name__})") from None
    return validate_policy(doc)


def _check_layer(layer, where: str, models: bool) -> None:
    if not isinstance(layer, dict):
        raise ValueError(f"{where} must be an object")
    for key, value in layer.items():
        if key == "models" and models:
            if not isinstance(value, dict):
                raise ValueError(f"{where}.models must be an object")
            for model, sub in value.items():
                if not valid_model(model):
                    raise ValueError(f"{where}.models has a bad model id")
                _check_layer(sub, f"{where}.models.<model>", False)
        elif key in POLICY_RANGES:
            lo, hi = POLICY_RANGES[key]
            if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
                raise ValueError(f"{where}.{key} must be a whole number from {lo} to {hi}")
        else:
            raise ValueError(f"{where}: unknown key")


def validate_policy(doc) -> dict:
    if not isinstance(doc, dict):
        raise ValueError("must be a JSON object")
    for key in doc:
        if key not in ("version", "default", "providers"):
            raise ValueError("unknown key")
    if isinstance(doc.get("version"), bool) or doc.get("version") != 1:
        raise ValueError("version must be 1")
    if "default" in doc:
        _check_layer(doc["default"], "default", False)
    providers = doc.get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("providers must be an object")
    for name, layer in providers.items():
        if name not in POLICY_PROVIDERS:
            raise ValueError("unknown provider")
        _check_layer(layer, f"providers.{name}", True)
    return doc


def _flat(doc: dict | None, provider: str, model: str | None) -> dict:
    """The file's fields for this provider and model: default, then provider, then model."""
    if not doc:
        return {}
    out = dict(doc.get("default", {}))
    layer = doc.get("providers", {}).get(provider, {})
    out.update({k: v for k, v in layer.items() if k != "models"})
    if model:
        out.update(layer.get("models", {}).get(model, {}))
    return out


def resolve(provider: str, model: str | None, global_doc: dict | None,
            project_doc: dict | None, env: dict | None = None) -> tuple[dict, dict, list]:
    """(values, sources, ignored). Lowest first: built-in, global, project (it may only tighten:
    a value between half the user's and the user's own), env (provider claude only)."""
    values = dict(POLICY_DEFAULTS)
    sources = {k: "builtin" for k in values}
    ignored: list[str] = []
    for k, v in _flat(global_doc, provider, model).items():
        values[k], sources[k] = v, "global"
    for k, v in _flat(project_doc, provider, model).items():
        user = values[k]
        if v > user:
            ignored.append(f"{k}={v} (project): weaker than {user}")
        elif v < user // 2:
            ignored.append(f"{k}={v} (project): below the floor {user // 2}")
        else:
            values[k], sources[k] = v, "project"
    for prov, name, field in POLICY_ENV:
        raw = (env or {}).get(name)
        if prov != provider or not raw:
            continue
        try:
            v = int(raw)
        except ValueError:
            ignored.append(f"{name}={raw[:20]!r} (env): not a whole number")
            continue
        if v < 0 or (v == 0 and field != "compact"):
            ignored.append(f"{name}={v} (env): out of range")
            continue
        values[field], sources[field] = v, "env"
    return values, sources, ignored


def policy_values(model: str | None) -> dict:
    """The hook's thresholds for provider claude. Env is applied by the caller, setting by
    setting. A layer that fails to read or validate is skipped, never the guard."""
    docs = []
    for path, untrusted in ((_global_policy_path(), False), (_project_policy_path(), True)):
        try:
            docs.append(read_policy(path, untrusted) if path else None)
        except (ValueError, OSError):
            docs.append(None)
    try:
        return resolve("claude", model, docs[0], docs[1], {})[0]
    except (KeyError, TypeError, ValueError):
        return dict(POLICY_DEFAULTS)


def global_policy_path(xdg: str | None, home: str | None) -> Path | None:
    """The one rule for the user's context.json (the hook and `workflow.py context` both use it):
    an absolute XDG_CONFIG_HOME, else an absolute HOME/.config (a relative value is ignored),
    else no global layer. No tilde
    expansion and no relative path, which would resolve inside whatever checkout is current."""
    for base in (xdg, f"{home}/.config" if home else None):
        if base and os.path.isabs(base):
            return Path(base) / "agent-workflow" / "context.json"
    return None


def _global_policy_path() -> Path | None:
    return global_policy_path(os.environ.get("XDG_CONFIG_HOME"), os.environ.get("HOME"))


def _project_policy_path() -> Path | None:
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project or not os.path.isabs(project):
        return None  # a relative path would depend on the current directory
    return Path(project) / ".agent-workflow" / "context.json"


def message(tokens: int) -> str:
    return (f"Context is now about {tokens // 1000}k tokens, and every call re-reads all of it. "
            "Finish the current step, then write the handoff (task-handoff skill) and tell the "
            "user to continue in a fresh session. Don't start new exploration in this one.")


def block_message(tokens: int, root: str = "") -> str:
    head = (f"Context is about {tokens // 1000}k tokens, past the limit for this session. Before "
            "stopping: write the handoff now (task-handoff skill). ")
    tail = "Do not continue the task in this session."
    script = os.environ.get("AW_WORKFLOW_SCRIPT") or ""
    if script and os.path.isabs(script) and os.path.isfile(script):
        # Run from the task's worktree, so the takeover prompt comes from that checkout.
        top = shlex.quote(root) if root else '"$(git rev-parse --show-toplevel)"'
        sel = shlex.quote("path:" + root) if root else '"path:$(git rev-parse --show-toplevel)"'
        return head + (
            "Then start the fresh session yourself, with no need to ask the user: take <ID> from "
            "the branch: `issue/<n>` with <n> a positive plain number (digits only, not 0, no leading zero, at most 10 digits) means "
            "<n>; `task/<id>` with <id> of letters, digits, `.`, `_` or `-` (starting with a letter "
            "or digit, at most 64 characters) means <id>, except that a plain number like 42 (as above) names "
            "a GitHub issue, not a local task, so then there is no ID. Any other branch or "
            "spelling (`issue/abc`, `task/#42`) has no ID. Only if you are this task's writer "
            "(you were launched to implement or take over, not to review or plan): after writing "
            "the handoff (no edits after it: the worktree must still match it; never list the handoff "
            "file itself as dirty), run with your Bash tool "
            f"`cd {top} && python3 {shlex.quote(script)} release <ID> --worktree {sel} "
            "--handoff <the comment URL gh printed, or the HANDOFF.md path> --apply && "
            f"python3 {shlex.quote(script)} switch <ID> claude --worktree {sel}`. "
            "If either exits 2, don't retry and don't use --force: report its message and give "
            "the user the commands. A reviewer or planner writes its report and does not release "
            "or switch. If there is no ID (see above) and you are a coordinator (you dispatch "
            "workers and have a session address), launch the successor directly, with no release, "
            f"switch, task record or claim: `orca agent launch --worktree {sel} --agent claude "
            "--prompt <text>`, its text carrying the handoff, your `git rev-parse --short HEAD`, "
            "your `git status --short` and your session address, and telling it to read the "
            "handoff, compare both HEAD and status with those values and, only if they match, "
            "send `## Takeover` with the HEAD and status it read to that address before editing. "
            "Otherwise, with no ID, do not "
            "launch: write the handoff in your chat reply (state, changed files, checks, next "
            "steps) and tell the user to continue in a fresh session with it. If the command "
            "fails (for example `orca` is not on PATH), do not retry: report the error and give "
            "the user the same command, with `--dry-run` removed, to run themselves. After a "
            "successful launch the new session owns the worktree: make no more changes and "
            "ignore further requests in this session. Before launching, count the `## Takeover` "
            "receipts naming your HEAD already there. Only read-only commands from now on: wait "
            "up to about 10 minutes for one more than that count (an earlier receipt is not the "
            "successor's) naming your HEAD (a "
            "comment on the issue, a section in the local HANDOFF.md, or, as a coordinator, a "
            "message to your session address), then report in one line "
            "whether it confirmed. With none, say so; do not launch another. " + tail)
    return head + (
        "Then give the user the exact command to continue in a fresh session (`aw release <ID> "
        "--handoff <URL or path> --apply`, then `aw switch <ID> <agent>` for the same task, or "
        "`aw start <ID> <agent> \"<request>\"`), or, with no task ID, the handoff in your chat "
        "reply. " + tail)


def git_env() -> dict:
    """Same rule as workflow.py `_local_git_env` (inlined: the hook cannot import it): no caller
    GIT_* variable, no lazy fetch or transport, and no program a repo's config names."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_COUNT": "3",
                "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
                "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": os.devnull,
                "GIT_CONFIG_KEY_2": "submodule.recurse", "GIT_CONFIG_VALUE_2": "false"})
    return env


def git_out(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, timeout=1,
                           env=git_env())
    except (OSError, subprocess.SubprocessError):
        return ""
    out = r.stdout if r.returncode == 0 else b""  # bytes: no newline translation
    return os.fsdecode(out[:-1] if out.endswith(b"\n") else out)  # names may end in spaces or \r


def task_root(event: dict) -> str:
    """The git root of the directory the agent is in now (it may have entered a worktree of the
    task's repository), else the session's project directory."""
    project = os.environ.get("CLAUDE_PROJECT_DIR") or ""
    cwd = str(event.get("cwd") or "")
    if cwd and os.path.isdir(cwd):
        top = git_out(cwd, "rev-parse", "--show-toplevel")
        if top:
            if not project or not os.path.isdir(project):
                return top  # no project dir to compare with
            common = git_out(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if common and common == git_out(project, "rev-parse", "--path-format=absolute",
                                            "--git-common-dir"):
                return top  # the same repository; a failed lookup never counts as a match
    return git_out(project, "rev-parse", "--show-toplevel") or project if project else ""


def decide(tokens: int, warned_at: int, warn: int, step: int,
           reset_below: int | None = None) -> tuple[bool, int]:
    """(should warn now, new warned_at). A drop below warned_at (or below reset_below, when
    given) means /compact or /clear ran, so the step starts over."""
    if tokens < (warned_at if reset_below is None else reset_below):
        warned_at = 0
    if tokens >= warn and (warned_at == 0 or tokens >= warned_at + step):
        return True, tokens
    return False, warned_at


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default  # a bad value in one setting must not disable the others


def read_int(path: Path) -> int:
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return 0


def state_dir() -> Path:
    """A private per-user directory for the step markers; anything unexpected raises."""
    uid = os.getuid() if hasattr(os, "getuid") else None  # no owner check on Windows
    d = Path(tempfile.gettempdir()) / f"aw-context-{uid if uid is not None else 'user'}"
    d.mkdir(mode=0o700, exist_ok=True)
    st = d.lstat()
    if d.is_symlink() or (uid is not None and (st.st_uid != uid or st.st_mode & 0o022)):
        raise OSError("unsafe state directory")
    return d


def strict_int(name: str, default: int) -> int:
    """A malformed value raises, so the block stays silent (main exits 0)."""
    return int(os.environ.get(name) or default)


def stop(event: dict, tokens: int, sid: str, values: dict) -> int:
    block = strict_int("AW_CONTEXT_BLOCK", values["compact"])
    step = strict_int("AW_CONTEXT_STEP", values["step"])
    if block <= 0 or step <= 0:
        return 0
    d = state_dir()
    with locked(d / f"lock-{sid}") as got:  # two overlapping Stops must not both block
        return stop_locked(event, tokens, sid, d, block, step) if got else 0


@contextlib.contextmanager
def locked(path: Path):
    """Hold an exclusive OS lock on `path` and yield True; yield False if it can't be had, so the
    caller stays silent rather than risk a second block. Without any locking, yield True."""
    if not (fcntl or msvcrt):
        yield True
        return
    with open(path, "a+") as fh:
        got = True
        try:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_EX)
            else:
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # retries for about 10 s, then raises
        except OSError:
            got = False
        try:
            yield got
        finally:
            if got and msvcrt and not fcntl:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def stop_locked(event: dict, tokens: int, sid: str, d: Path, block: int, step: int) -> int:
    state = d / f"block-{sid}"
    try:
        blocked_at = int(state.read_text()) if state.exists() else 0
    except (OSError, ValueError):
        state.unlink(missing_ok=True)  # a corrupt marker: stay silent now, start clean next time
        return 0
    forced = bool(event.get("stop_hook_active"))  # a stop a hook already forced always passes
    # Only a drop below the line itself counts as /compact; a dip above it is jitter.
    fire, new = decide(tokens, blocked_at, block, step, reset_below=block)
    if forced and fire:
        new = blocked_at  # the forced stop never blocks, so it must not use up the step
    reason = block_message(tokens, task_root(event)) if fire and not forced else None
    if new != blocked_at:  # recorded only once the reason is ready, so a timeout loses nothing
        state.write_text(str(new))
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


def main() -> int:
    event = json.load(sys.stdin)
    if event.get("agent_id"):
        return 0  # subagents are short-lived; their context is not the session's
    transcript = Path(event.get("transcript_path") or "")
    if not transcript.is_file():
        return 0
    found = last_usage(transcript)
    if found is None:
        return 0
    tokens, model = found
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(event.get("session_id") or transcript.stem))
    kind = event.get("hook_event_name")
    if kind == "Stop":
        return stop(event, tokens, sid, policy_values(model))
    values = policy_values(model)
    warn = strict_int("AW_CONTEXT_WARN", values["warn"])
    step = strict_int("AW_CONTEXT_STEP", values["step"])
    state = state_dir() / f"warn-{sid}"
    warned_at = read_int(state)
    fire, new = decide(tokens, warned_at, warn, step)
    if new != warned_at:
        state.write_text(str(new))
    if fire:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": kind or "PostToolUse", "additionalContext": message(tokens)}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 - never break the session
        sys.exit(0)
