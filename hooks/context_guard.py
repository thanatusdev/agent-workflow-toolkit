#!/usr/bin/env python3
"""agent-workflow context guard: a Claude Code hook (PostToolUse, UserPromptSubmit and Stop).

Every API call re-reads the whole context, so a long session costs tokens on every turn.
Once the context passes AW_CONTEXT_WARN tokens (default 150000), this hook tells the agent,
once, to finish the current step and hand off to a fresh session; it repeats every
AW_CONTEXT_STEP tokens (default 50000) after that. On Stop, past AW_CONTEXT_BLOCK tokens
(default 180000, just below the 200000 compact window; 0 turns it off) it blocks the agent from
ending its turn once per step, so it writes the handoff first and starts the fresh session with
`workflow.py switch` (path from AW_WORKFLOW_SCRIPT). A stop already forced by a hook always
passes, so the handoff isn't verified, and a turn that compacts before it ends is missed.
Otherwise it prints nothing.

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


def context_tokens(transcript: Path) -> int | None:
    """Input-side tokens of the last main-thread API call recorded in the transcript."""
    with transcript.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - TAIL_BYTES))
        lines = fh.read().splitlines()
    for raw in reversed(lines):
        if b'"usage"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue  # the first line of the tail is usually cut
        msg = entry.get("message")
        if entry.get("type") != "assistant" or entry.get("isSidechain") or not isinstance(msg, dict):
            continue
        usage = msg.get("usage") or {}
        if usage:
            return sum(int(usage.get(k) or 0) for k in
                       ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return None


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
            "spelling (`issue/abc`, `task/#42`) has no ID. Run with your Bash "
            f"tool `cd {top} && python3 {shlex.quote(script)} switch <ID> claude --worktree {sel}`. "
            "If there is no ID (see above), do not "
            "launch: write the handoff in your chat reply (state, changed files, checks, next "
            "steps) and tell the user to continue in a fresh session with it. If the command "
            "fails (for example `orca` is not on PATH), do not retry: report the error and give "
            "the user the same command, with `--dry-run` removed, to run themselves. After a "
            "successful launch the new session owns the worktree: make no more tool calls, end "
            "your turn with one line, and ignore further requests in this session. " + tail)
    return head + (
        "Then give the user the exact command to continue in a fresh session (`aw switch <ID> "
        "<agent>` for the same task, or `aw start <ID> <agent> \"<request>\"`), or, with no task "
        "ID, the handoff in your chat reply. " + tail)


def git_out(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, timeout=1)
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


def stop(event: dict, tokens: int, sid: str) -> int:
    block, step = strict_int("AW_CONTEXT_BLOCK", 180_000), strict_int("AW_CONTEXT_STEP", 50_000)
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
    tokens = context_tokens(transcript)
    if tokens is None:
        return 0
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(event.get("session_id") or transcript.stem))
    kind = event.get("hook_event_name")
    if kind == "Stop":
        return stop(event, tokens, sid)
    warn, step = strict_int("AW_CONTEXT_WARN", 150_000), strict_int("AW_CONTEXT_STEP", 50_000)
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
