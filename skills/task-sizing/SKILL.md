---
name: task-sizing
description: Size a coding task before starting it, as small (just do it), normal (one task record, a GitHub issue or TASK.md) or risky (a spec split into tickets, or a TASK.md with a plan, plus a proposed planner or reviewer). Use at the start of a request to change code, and again when the task grows or an approach fails twice.
---

# Task sizing

Pick the lightest lane that is safe. Tell the user the lane and the reason in one line, then act. Skip this for questions, explanations and reviews that change no code.

## 1. Classify
- **Risk**: security, auth, permissions, data or migrations, money, concurrency, a public interface or schema, unclear requirements. Any one of these makes the task **risky**.
- **Span**: several areas of the code, more than one session of work, or likely to change hands. Any one of these makes it at least **normal**.
- **Done**: if you can't state "done" in one checkable line, it is at least **normal**.
- Otherwise it is **small**.

When torn between two lanes, take the higher one. When unsure whether something is risky, ask one concrete question.

## 2. Find the tracker
- **GitHub**: the repo has `docs/agents/issue-tracker.md` (AGENTS.md links it). The task record is a GitHub issue; follow that file for every `gh` command. A request that names an issue (`#42`, an issue URL, a branch `issue/42`) is that issue.
- **Local**: the repo has `docs/agent/templates/TASK.md`. The task record is `docs/agent/tasks/<ID>/TASK.md`.
- **Neither**: keep a five-line plan in chat (objective, scope, acceptance, checks, risks), mention that the agent-workflow toolkit's `bootstrap-project` adds a tracker, and continue.

| Lane | GitHub | Local | Second agent |
|---|---|---|---|
| Small | none | none | no |
| Normal | one issue | `TASK.md` and `HANDOFF.md` | no |
| Risky | a spec issue with ticket sub-issues, the plan in the spec | `TASK.md` (`Risk: high`, plan before code) and `HANDOFF.md` | propose a planner and/or an independent reviewer |

Creating, editing or commenting on an issue publishes it. Show the user the title and body first unless they asked you to publish, or the issue already exists and is assigned to them or to you.

## 3. Small
Do the task and run the relevant checks from AGENTS.md. Write no task record. If the request named an issue, close it from the PR (`Closes #<n>`) rather than by hand.

## 4. Normal
**GitHub**
1. Use the named issue, or draft one: title, then a body with Objective, Scope (in / out), Acceptance criteria (`- [ ]` list ending in the exact validation commands from AGENTS.md) and Context to load. Describe behavior and interfaces, not file paths. Publish it once the user agrees.
2. Read it with `gh issue view <n> --comments`. If it has a `## Handoff` comment, take it over with the task-handoff skill instead.
3. One issue per branch: `issue/<n>`. If you are on the default branch, ask before creating a branch or worktree.
4. Claim it: `gh issue edit <n> --add-assignee @me`. Fill gaps in the body (acceptance criteria, validation commands) and show the user the objective, scope and acceptance criteria. Then implement, ticking criteria in the body as they pass. Update the body if the scope changes.
5. Before you stop, write the handoff with the task-handoff skill.

**Local**
1. Pick a task ID: a ticket ID from the request or the branch name, else suggest a short slug and ask. It must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`.
2. One task per branch. If you are on the default branch, ask before creating a branch or worktree for the task.
3. If `docs/agent/tasks/<ID>/` already exists, take it over with the task-handoff skill. Otherwise copy `docs/agent/templates/TASK.md` and `HANDOFF.md` into `docs/agent/tasks/<ID>/`, replacing `{{TASK_ID}}`, `{{BASE}}` (`git rev-parse --short HEAD`), `{{BRANCH}}` (`git branch --show-current`) and `{{DATE}}` (today, `YYYY-MM-DD`).
4. Fill in `TASK.md`: Status `in progress`, Owner (you: agent and model), Risk, objective, scope, expected files, constraints, acceptance criteria, the exact validation commands from AGENTS.md, and the context to load. Resolve every `TODO(agent-workflow)` you can; turn the rest into open questions.
5. Show the user the objective, scope and acceptance criteria (not the whole file), then implement. Update `TASK.md` if the scope changes.
6. Before you stop, write the handoff with the task-handoff skill.

## 5. Risky
1. Name the risk. GitHub: it goes in the spec issue (or the named issue) under Risk. Local: do Normal steps 1–4 with `Risk: high`.
2. If the requirements are unclear (you can't write the objective or acceptance criteria without guessing), grill the user before planning: use the grilling skill if you have it; otherwise interview them in rounds, numbering each question and giving your recommended answer, and wait for their answers before the next round. Record the decisions in the task record. Skip this when the user already gave clear requirements or a grilling session settled them.
3. Plan before code: approach, invariants, failure modes, and how each acceptance criterion is checked. Ask the open questions that block you.
   - **GitHub**: the plan is a spec issue (use the to-spec skill if you have it: problem, solution, user stories, implementation and testing decisions, out of scope). Then split it into tickets (the to-tickets skill if you have it): thin vertical slices, each verifiable on its own and small enough for one fresh session, with blocked-by links and as sub-issues of the spec. Show the user the breakdown and wait for their yes before publishing. Work the frontier one ticket per branch, as in Normal.
   - **Local**: add the plan to the Notes of `TASK.md`.
4. Propose a second agent. **Never launch one yourself.** State:
   - **Role**: planner (requirements or design unclear) and/or reviewer (after implementation, before merge).
   - **Why**: the named risk it guards against.
   - **Who**: a different session, ideally a different provider from you (Claude, Codex, Antigravity).
   - **How**: the exact command. If `orca` is on PATH: `orca agent launch --agent <claude|codex|antigravity> --worktree name:<worktree> --prompt "<prompt>"` (the worktree is `issue-<n>` or `<ID>`). Otherwise, the prompt to paste into a new session opened in the task's worktree.

   Take the prompt from `docs/agent/MULTI_AGENT.md` if the repo has it, else from below. Replace `<ID>` with the task ID (`#<n>` for an issue), `<TASK>` with the task record (`docs/agent/tasks/<ID>/TASK.md`, or `GitHub issue #<n> (gh issue view <n> --comments)`) and `<REPORT>` with where the handoff goes (`docs/agent/tasks/<ID>/HANDOFF.md`, or a `## Handoff` comment on issue #<n>). Then ask "Launch a <role> on <provider> for <ID>?" in its own paragraph and wait. If the user declines, continue alone and record in the handoff that no independent review ran.
5. A second agent sees only committed work and published issues. Before it starts, commit your changes on the task branch (and `TASK.md` locally; ask first if this repo requires it) and write the handoff with the task-handoff skill.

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
Go back to step 1 when the scope outgrows the task record, a new material risk appears, or two attempts fail the same way. Moving up a lane is cheap: say so and do it (a Normal issue becomes the spec, and its tickets become its sub-issues). After two identical failures, stop and ask the user a concrete question.
