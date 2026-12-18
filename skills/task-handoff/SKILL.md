---
name: task-handoff
description: Write or read a task's HANDOFF.md under docs/agent/tasks/. Use when stopping work on a task, before switching agent, provider or session, before clearing context, or when taking over a task that another agent or session started.
---

# Task handoff

The next agent reads `TASK.md` and `HANDOFF.md`, never the old chat. Make those two files enough.

## Writing a handoff
1. Find the task: `docs/agent/tasks/<ID>/` for the current branch. If there is none (a small task):
   - If the task is finished, give a three-line summary in chat and write no file.
   - If another session must continue it (for example, the context is full), the chat won't reach that session. Promote the task to Normal: do the task-sizing skill's Normal steps 2–5, with Base set to `git merge-base HEAD <the branch it started from>` rather than HEAD. Then continue below. If the repo has no `docs/agent/templates/`, give the summary in chat and tell the user to paste it into the next session.
2. Gather facts from commands, not memory:
   - `git branch --show-current` and `git rev-parse --short HEAD`
   - `git status --short`
   - `git diff --stat <Base from TASK.md>...HEAD`
3. Other worktrees can't see uncommitted work. Commit on the task branch if this repo allows it; otherwise record HEAD as `dirty: <files not committed>`.
4. Rewrite `HANDOFF.md` from its template (`docs/agent/templates/HANDOFF.md`), replacing the previous report; git keeps the history. Fill every field: from / to, status, worktree and branch, base and HEAD, summary, changed files and key decisions, checks with their real results, what was not verified, pending actions, risks and open questions, references, metrics. Aim for 10–20 lines. Link logs and code; don't paste them.
5. Metrics: context used (Claude `/context`, Codex `/status`, Gemini CLI `/stats`), quota delta where the CLI shows it, wall time, checks run, rework cycles. Write `n/a` for what you can't read; never estimate.
6. Set `Status` in `TASK.md` (for example `review` or `blocked: <reason>`).
7. Tell the user the file path and the next action. If another agent should continue, give the launch prompt from `docs/agent/MULTI_AGENT.md` (takeover, implementer or reviewer), or point it at the steps below.

## Taking over
1. Read `TASK.md` and `HANDOFF.md`. Load other context only as the task needs it.
2. Check out the task branch and compare `git rev-parse --short HEAD` with the recorded HEAD. If it differs, or HEAD is recorded as `dirty`, find out why before editing; ask the user if files are missing.
3. Run `git status` and the checks listed in `HANDOFF.md`, and compare the results with the recorded ones.
4. Set yourself as Owner in `TASK.md`, set the Status, and continue from Pending actions. Don't redo finished work.
5. When you stop, write a new handoff as above.
