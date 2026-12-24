---
name: task-handoff
description: Write or read a task's handoff (a `## Handoff` issue comment, or HANDOFF.md under docs/agent/tasks/). Use when stopping work, before switching agent, provider or session or clearing context, or when taking over a task.
---

# Task handoff

The next agent reads the task record and latest handoff, never the old chat.

- **GitHub** (the repo has `docs/agents/issue-tracker.md`): the record is the issue; the handoff is a `## Handoff` comment on it, the newest current.
- **Local**: `docs/agent/tasks/<ID>/TASK.md` and `HANDOFF.md`.

## Writing a handoff
1. Find the task: the issue for this branch (`issue/<n>`) or the one the user named, else `docs/agent/tasks/<ID>/`. With none (a small task):
   - Finished: a three-line chat summary; write nothing.
   - Another session must continue it: the chat won't reach it. Promote the task to Normal (task-sizing's Normal steps, Base = `git merge-base HEAD <its start branch>`), then continue; with no tracker, give the summary in chat for the user to paste. A coordinator instead launches it directly (step 8, no release, record or claim), its prompt carrying the handoff, expected HEAD and status, and its session address.
2. Gather facts from commands:
   - `git branch --show-current` and `git rev-parse --short HEAD`
   - `git status --short`
   - `git diff --stat <Base>...HEAD` (Base: `TASK.md` or the previous handoff, else the merge-base)
3. Other worktrees can't see uncommitted work. Commit on the task branch if allowed; otherwise list them in the HEAD line. Push only if the user agreed, and say whether it is pushed.
4. Use the fields of `docs/agent/templates/HANDOFF.md` (else the toolkit's), 10–20 lines, with one line each: `HEAD: <sha>` (or `HEAD: <sha> dirty: <files not committed>`) and `Worktree / branch: <path> / <branch>`; aw refuses other forms. Give checks real results; link logs and code, don't paste.
   - **GitHub**: post it with `gh issue comment <n> --body-file -`, the body starting `## Handoff`. Tick passing acceptance criteria in the issue body. Never edit or delete earlier handoffs.
   - **Local**: rewrite `HANDOFF.md`, keeping its `## Takeover` sections; git keeps the history.
5. Metrics: context used (Claude `/context`, Codex `/status`, Gemini CLI `/stats`), quota delta, wall time, checks run, rework cycles; `n/a` for what you can't read, never estimate.
6. Set the status. **GitHub**: the handoff's Status field (`blocked`: say on what). **Local**: `Status` in `TASK.md` (e.g. `review`, `blocked: <reason>`).
7. Tell the user where the handoff is and the next action; for another agent, give its launch prompt from `docs/agent/MULTI_AGENT.md`. If `aw` is installed, finish with `aw release <ID> --handoff <comment URL or HANDOFF.md path> --apply`; then stop editing.
8. For a continuation, release, launch the successor once without asking, then only read-only commands: wait up to 10 minutes for its `## Takeover` naming your HEAD; report the outcome. With none (failed launch, timeout, other HEAD), say so; don't launch another.

## Taking over
1. Read the task record and latest handoff (`gh issue view <n> --comments`, or `TASK.md` and `HANDOFF.md`; a coordinator's: your prompt); other context only as needed.
2. Check out the task branch; always read `git rev-parse --short HEAD` and `git status --short` fresh, even if aw checked the handoff, and compare both with the recorded ones (local: status minus the handoff file; later handoff-only commits are fine). If it differs, or HEAD is recorded as `dirty`, find out why before editing; ask the user if files are missing.
3. Run the handoff's checks; compare with the recorded results.
4. Confirm: once 1–3 agree, record `## Takeover` and `Took over at <HEAD read>; status: <status read>` (no `HEAD:` line): an issue comment, a section appended to `HANDOFF.md`, or a message to your prompt's address (no task record). Edit nothing before it.
5. Become the owner (GitHub: `gh issue edit <n> --add-assignee @me`; local: Owner in `TASK.md`), set the status, continue from Pending actions; don't redo finished work.
6. When you stop, write a new handoff as above.
