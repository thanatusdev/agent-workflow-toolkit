#!/usr/bin/env python3
"""agent-workflow context guard: a Claude Code hook (PostToolUse, UserPromptSubmit and Stop).

Every API call re-reads the whole context, so a long session costs tokens on every turn.
Once the context passes AW_CONTEXT_WARN tokens (default 150000), this hook tells the agent,
once, to finish the current step and hand off to a fresh session; it repeats every
AW_CONTEXT_STEP tokens (default 50000) after that. On Stop, past AW_CONTEXT_BLOCK tokens
(default 180000, below the 200000 compact window so compaction
doesn't hide the context; 0 turns it off) it blocks the agent from ending its turn once per step, so it
writes the handoff first; a stop already forced by a hook always passes. Otherwise it prints
nothing.

Reads the context size from the last main-thread API usage in the session transcript.
Standard library only. Any error exits 0 silently: a hook must never break a session.
Installed by `workflow.py install-claude-settings`; edit it in the toolkit, not in place.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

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


def block_message(tokens: int) -> str:
    return (f"Context is about {tokens // 1000}k tokens, past the limit for this session. Before "
            "stopping: write the handoff now (task-handoff skill), then give the user the exact "
            "command to continue in a fresh session (`aw switch <ID> <agent>` for the same task, or "
            "`aw start <ID> <agent>`). "
            "Do not continue the task in this session.")


def decide(tokens: int, warned_at: int, warn: int, step: int) -> tuple[bool, int]:
    """(should warn now, new warned_at). A drop of more than half a step below warned_at means
    /compact or /clear ran; smaller dips are ordinary jitter and keep the step."""
    if tokens < warned_at - step // 2:
        warned_at = 0
    if tokens >= warn and (warned_at == 0 or tokens >= warned_at + step):
        return True, tokens
    return False, warned_at


def stop(event: dict, tokens: int, sid: str) -> int:
    block = int(os.environ.get("AW_CONTEXT_BLOCK") or 180_000)
    if block <= 0 or event.get("stop_hook_active"):
        return 0  # off, or this stop was already forced by a hook: let the handoff finish
    step = int(os.environ.get("AW_CONTEXT_STEP") or 50_000)
    state = Path(tempfile.gettempdir()) / f"aw-context-block-{sid}"
    try:
        blocked_at = int(state.read_text())
    except (OSError, ValueError):
        blocked_at = 0
    fire, new = decide(tokens, blocked_at, block, step)
    if new != blocked_at:
        state.write_text(str(new))
    if fire:
        print(json.dumps({"decision": "block", "reason": block_message(tokens)}))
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
    warn = int(os.environ.get("AW_CONTEXT_WARN") or 150_000)
    step = int(os.environ.get("AW_CONTEXT_STEP") or 50_000)
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(event.get("session_id") or transcript.stem))
    if event.get("hook_event_name") == "Stop":
        return stop(event, tokens, sid)
    state = Path(tempfile.gettempdir()) / f"aw-context-guard-{sid}"
    try:
        warned_at = int(state.read_text())
    except (OSError, ValueError):
        warned_at = 0
    fire, new = decide(tokens, warned_at, warn, step)
    if new != warned_at:
        state.write_text(str(new))
    if fire:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event.get("hook_event_name") or "PostToolUse",
            "additionalContext": message(tokens)}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 - never break the session
        sys.exit(0)
