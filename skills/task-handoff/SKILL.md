---
name: task-handoff
description: Write or read a task's handoff, a `## Handoff` comment on its GitHub issue or HANDOFF.md under docs/agent/tasks/. Use when stopping work on a task, before switching agent, provider or session or clearing context, or when taking over a task another agent or session started.
---

# Task handoff

The next agent reads the task record and latest handoff, never the old chat.

- **GitHub** (the repo has `docs/agents/issue-tracker.md`): the record is the issue; the handoff is a comment on it that starts with `## Handoff`. The newest is current.
- **Local**: `docs/agent/tasks/<ID>/TASK.md` and `HANDOFF.md`.

## Writing a handoff
1. Find the task: the issue for this branch (`issue/<n>`) or the one the user named, else `docs/agent/tasks/<ID>/`. With none (a small task):
   - Finished: give a three-line summary in chat and write nothing.
   - Another session must continue it (e.g. context full): the chat won't reach it. Promote the task to Normal (task-sizing skill's Normal steps, Base = `git merge-base HEAD <the branch it started from>`), then continue. With no tracker, give the summary in chat for the user to paste.
2. Gather facts from commands:
   - `git branch --show-current` and `git rev-parse --short HEAD`
   - `git status --short`
   - `git diff --stat <Base>...HEAD` (Base: `TASK.md` or the previous handoff, else the merge-base)
3. Other worktrees can't see uncommitted work. Commit on the task branch if allowed; otherwise list the uncommitted files in the HEAD line. Push only if the user agreed (it is outward-facing), and say in the handoff whether it is pushed.
4. Use the fields of `docs/agent/templates/HANDOFF.md` (else the toolkit's template), 10–20 lines, with one line each: `HEAD: <sha>` (or `HEAD: <sha> dirty: <files not committed>`) and `Worktree / branch: <path> / <branch>`; aw refuses other forms. Give checks their real results; link logs and code, don't paste.
   - **GitHub**: post it with `gh issue comment <n> --body-file -`, the body starting `## Handoff`. Tick the passing acceptance criteria in the issue body. Never edit or delete earlier handoffs.
   - **Local**: rewrite `HANDOFF.md`; git keeps the history.
5. Metrics: context used (Claude `/context`, Codex `/status`, Gemini CLI `/stats`), quota delta, wall time, checks run, rework cycles. Write `n/a` for what you can't read; never estimate.
6. Set the status. **GitHub**: the handoff's Status field; for `blocked`, say on what. **Local**: `Status` in `TASK.md` (e.g. `review`, `blocked: <reason>`).
7. Tell the user where the handoff is and the next action. If another agent should continue, give its launch prompt from `docs/agent/MULTI_AGENT.md`. If `aw` is installed, finish with `aw release <ID> --handoff <comment URL or HANDOFF.md path> --apply`; then stop editing (aw can't tell).
8. If you launch the successor (no need to ask the user), make no more changes. Wait for its `## Takeover` naming your HEAD, then report you have stopped. With none (failed launch, timeout, other HEAD), say so; don't launch a second successor yourself.

## Taking over
1. Read the task record and latest handoff (`gh issue view <n> --comments`, or `TASK.md` and `HANDOFF.md`). Load other context only as needed.
2. (Skip when the launch prompt says aw checked the handoff.) Check out the task branch; compare `git rev-parse --short HEAD` with the recorded HEAD. If it differs, or HEAD is recorded as `dirty`, find out why before editing; if files are missing, ask the user.
3. Run `git status` and the handoff's checks; compare with the recorded results.
4. Confirm: once 1–3 agree, record `## Takeover` with the HEAD you checked and the status result: an issue comment, a section in `HANDOFF.md` (local), or a message to the old session (coordinator handoff, no issue). Edit nothing before it.
5. Make yourself the owner (GitHub: `gh issue edit <n> --add-assignee @me`; local: Owner in `TASK.md`), set the status, continue from Pending actions; don't redo finished work.
6. When you stop, write a new handoff as above.
