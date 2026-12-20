---
name: task-sizing
description: Size a coding task before starting it, as small (just do it), normal (one task record, a GitHub issue or TASK.md) or risky (a spec split into tickets, or a TASK.md with a plan, plus a proposed planner or reviewer). Use at the start of a request to change code, and again when the task grows or an approach fails twice.
---

# Task sizing

Pick the lightest safe lane, tell the user the lane and reason in one line, then act. Skip this for questions, explanations and reviews that change no code.

## 1. Classify
- **Risky** if any of: security, auth, permissions, data or migrations, money, concurrency, a public interface or schema, unclear requirements.
- **Normal** (at least) if any of: several areas of the code, more than one session, likely to change hands, or "done" doesn't fit in one checkable line.
- Otherwise **small**. When torn, take the higher lane; when unsure about risk, ask one concrete question.

## 2. Find the tracker
- **GitHub**: the repo has `docs/agents/issue-tracker.md`. The record is an issue; use that file for every `gh` command. A named issue (`#42`, a URL, branch `issue/42`) is the record.
- **Local**: the repo has `docs/agent/templates/TASK.md`. The record is `docs/agent/tasks/<ID>/TASK.md`.
- **Neither**: keep a five-line plan in chat (objective, scope, acceptance, checks, risks), mention that agent-workflow's `bootstrap-project` adds a tracker, and continue.

| Lane | GitHub | Local | Second agent |
|---|---|---|---|
| Small | none | none | no |
| Normal | one issue | `TASK.md` and `HANDOFF.md` | no |
| Risky | spec issue with ticket sub-issues | `TASK.md` (`Risk: high`, plan first) and `HANDOFF.md` | propose planner and/or reviewer |

Creating, editing or commenting on an issue publishes it: show the title and body first unless the user asked you to publish, or the issue exists and is assigned to them or you.

## 3. Small
Do it and run the relevant checks from AGENTS.md. No task record. If the request named an issue, close it from the PR (`Closes #<n>`).

## 4. Normal
1. **Record.** GitHub: use the named issue, or draft one (Objective, Scope in/out, Acceptance criteria as `- [ ]` ending in the exact validation commands from AGENTS.md, Context to load; behavior and interfaces, not file paths) and publish once the user agrees. Read it with `gh issue view <n> --comments`. Local: take the ID from the request or branch, else suggest a slug and ask (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`); copy `docs/agent/templates/TASK.md` and `HANDOFF.md` into `docs/agent/tasks/<ID>/`, replacing `{{TASK_ID}}`, `{{BASE}}` (`git rev-parse --short HEAD`), `{{BRANCH}}` and `{{DATE}}` (`YYYY-MM-DD`).
2. **Existing work.** If the issue has a `## Handoff` comment, or `docs/agent/tasks/<ID>/` already exists, take it over with the task-handoff skill instead.
3. **Branch.** One task per branch (`issue/<n>` on GitHub). On the default branch, ask before creating a branch or worktree.
4. **Claim and fill.** GitHub: `gh issue edit <n> --add-assignee @me`. Local: in `TASK.md` set Status `in progress`, Owner (agent and model), Risk, scope, expected files, constraints, acceptance criteria, validation commands and context; resolve each `TODO(agent-workflow)` you can and turn the rest into open questions.
5. Show the user the objective, scope and acceptance criteria (not the whole record), then implement. Keep the record current: tick criteria as they pass, update scope if it changes.
6. Before you stop, write the handoff with the task-handoff skill.

## 5. Risky
1. Name the risk in the record (GitHub: the spec or named issue; local: Normal steps 1–4 with `Risk: high`).
2. If you can't write the objective or acceptance criteria without guessing, grill the user first: the grilling skill if you have it, else rounds of numbered questions, each with your recommended answer, waiting for answers. Record the decisions. Skip when requirements are already clear.
3. Plan before code: approach, invariants, failure modes, how each criterion is checked. Ask blocking questions.
   - **GitHub**: the plan is a spec issue (the to-spec skill if you have it), split into tickets (the to-tickets skill if you have it): thin vertical slices, each verifiable alone and fitting one fresh session, as sub-issues of the spec with blocked-by links. Show the breakdown and wait for a yes before publishing. Work the frontier one ticket per branch, as in Normal.
   - **Local**: put the plan in the Notes of `TASK.md`.
4. Propose a second agent; **never launch one yourself**. State the role (planner when requirements or design are unclear; reviewer after implementation, before merge), why (the risk it guards against), who (another session, ideally another provider) and how: with `orca` on PATH, `orca agent launch --agent <claude|codex|antigravity> --worktree name:<worktree> --prompt "<prompt>"` (worktree `issue-<n>` or `<ID>`); otherwise the prompt to paste into a new session in the task's worktree.
   Use the prompt from `docs/agent/MULTI_AGENT.md` if present, else below, replacing `<ID>` (`#<n>` for an issue), `<TASK>` (`docs/agent/tasks/<ID>/TASK.md`, or `GitHub issue #<n> (gh issue view <n> --comments)`) and `<REPORT>` (`docs/agent/tasks/<ID>/HANDOFF.md`, or a `## Handoff` comment on issue #<n>). Ask "Launch a <role> on <provider> for <ID>?" in its own paragraph and wait. If declined, continue alone and note in the handoff that no independent review ran.
5. A second agent sees only committed work and published issues: first commit on the task branch (ask first if the repo requires it) and write the handoff.

**Planner**
```
Plan task <ID>. Read AGENTS.md and the task record, <TASK>, then only the code and docs the task needs.
Make the record complete: scope, acceptance criteria, risk, validation commands; split work too big for one session into tickets. Make no code changes.
Flag open questions instead of guessing. Report with <REPORT>.
```

**Reviewer**
```
Review task <ID>. Read the task record, <TASK>, and its latest handoff, then `git diff <base>...HEAD`.
Apply docs/agent/REVIEW_CHECKLIST.md. Verify claims by reading code or running checks; make no edits.
Report findings (file, line, severity, failure scenario) in <REPORT>.
```

## 6. Re-size
Return to step 1 when the scope outgrows the record, a new material risk appears, or two attempts fail the same way. Moving up is cheap: say so and do it (a Normal issue becomes the spec; its tickets become sub-issues). After two identical failures, stop and ask a concrete question.
