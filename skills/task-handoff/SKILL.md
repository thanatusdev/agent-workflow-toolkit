---
name: task-handoff
description: Write or read a task's handoff, a `## Handoff` comment on its GitHub issue or HANDOFF.md under docs/agent/tasks/. Use when stopping work on a task, before switching agent, provider or session, before clearing context, or when taking over a task that another agent or session started.
---

# Task handoff

The next agent reads the task record and its latest handoff, never the old chat. Make those two enough.

- **GitHub** (the repo has `docs/agents/issue-tracker.md`): the record is the issue; the handoff is a comment on it that starts with `## Handoff`. The newest such comment is current; older ones stay as history.
- **Local**: `docs/agent/tasks/<ID>/TASK.md` and `HANDOFF.md`.

## Writing a handoff
1. Find the task: the issue for the current branch (`issue/<n>`, or the one the user named), else `docs/agent/tasks/<ID>/`. If there is none (a small task):
   - If the task is finished, give a three-line summary in chat and write nothing.
   - If another session must continue it (for example, the context is full), the chat won't reach it. Promote the task to Normal: do the task-sizing skill's Normal steps, with Base set to `git merge-base HEAD <the branch it started from>`, then continue below. With no tracker, give the summary in chat for the user to paste into the next session.
2. Gather facts from commands, not memory:
   - `git branch --show-current` and `git rev-parse --short HEAD`
   - `git status --short`
   - `git diff --stat <Base>...HEAD` (Base from `TASK.md` or the previous handoff; else the merge-base)
3. Other worktrees can't see uncommitted work. Commit on the task branch if this repo allows it; otherwise list the uncommitted files in the HEAD line (below). Pushing is outward-facing: push only if the user agreed, and say in the handoff whether the branch is pushed.
4. Write the handoff with the fields of `docs/agent/templates/HANDOFF.md` (the toolkit's template if the repo lacks it), in 10–20 lines. A handoff has one line each: `HEAD: <sha>` (or `HEAD: <sha> dirty: <files not committed>`) and `Worktree / branch: <path> / <branch>`; aw refuses other forms. Checks get their real results. Link logs and code; don't paste them.
   - **GitHub**: post it with `gh issue comment <n> --body-file -`, the body starting `## Handoff`. Tick the acceptance criteria that now pass in the issue body. Don't edit or delete earlier handoffs.
   - **Local**: rewrite `HANDOFF.md`, replacing the previous report; git keeps the history.
5. Metrics: context used (Claude `/context`, Codex `/status`, Gemini CLI `/stats`), quota delta, wall time, checks run, rework cycles. Write `n/a` for what you can't read; never estimate.
6. Set the status. **GitHub**: the Status field of the handoff; for `blocked`, also say on what. **Local**: `Status` in `TASK.md` (for example `review` or `blocked: <reason>`).
7. Tell the user where the handoff is (comment URL or file path) and the next action. If another agent should continue, give the launch prompt from `docs/agent/MULTI_AGENT.md` (takeover, implementer or reviewer). If `aw` is installed, finish with `aw release <ID> --handoff <comment URL or HANDOFF.md path> --apply`; then stop editing (aw can't tell you stopped).
8. If you launch the successor (no need to ask the user), make no more changes. Wait for its `## Takeover` naming your HEAD, then report you have stopped. With none (failed launch, timeout, other HEAD), say so and don't launch a second successor yourself; closing the old session stays the user's.

## Taking over
1. Read the task record and its latest handoff (`gh issue view <n> --comments`, or `TASK.md` and `HANDOFF.md`). Load other context only as the task needs it.
2. (Skip when the launch prompt says aw checked the handoff.) Check out the task branch and compare `git rev-parse --short HEAD` with the recorded HEAD. If it differs, or HEAD is recorded as `dirty`, find out why before editing; ask the user if files are missing.
3. Run `git status` and the checks listed in the handoff, and compare the results with the recorded ones.
4. Confirm: once 1–3 agree, record `## Takeover` with the HEAD you checked and the status result: a comment on the issue, a `## Takeover` section in `HANDOFF.md` (local), or a message to the old session (a coordinator handoff with no issue). Edit nothing before it.
5. Make yourself the owner (GitHub: `gh issue edit <n> --add-assignee @me`; local: Owner in `TASK.md`), set the status, and continue from Pending actions. Don't redo finished work.
6. When you stop, write a new handoff as above.
