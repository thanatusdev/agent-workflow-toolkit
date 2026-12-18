---
name: task-sizing
description: Size a coding task before starting it, as small (just do it), normal (task file) or risky (task file plus a proposed planner or reviewer). Use at the start of a request to change code, and again when the task grows or an approach fails twice.
---

# Task sizing

Pick the lightest lane that is safe. Tell the user the lane and the reason in one line, then act. Skip this for questions, explanations and reviews that change no code.

## 1. Classify
- **Risk**: security, auth, permissions, data or migrations, money, concurrency, a public interface or schema, unclear requirements. Any one of these makes the task **risky**.
- **Span**: several areas of the code, more than one session of work, or likely to change hands. Any one of these makes it at least **normal**.
- **Done**: if you can't state "done" in one checkable line, it is at least **normal**.
- Otherwise it is **small**.

When torn between two lanes, take the higher one. When unsure whether something is risky, ask one concrete question.

| Lane | Files | Second agent |
|---|---|---|
| Small | none | no |
| Normal | `TASK.md` and `HANDOFF.md` | no |
| Risky | `TASK.md` (`Risk: high`, plan before code) and `HANDOFF.md` | propose a planner and/or an independent reviewer |

## 2. Small
Do the task and run the relevant checks from AGENTS.md. Write no task file.

## 3. Normal
1. If the repo has no `docs/agent/templates/TASK.md`, write a five-line plan in chat instead (objective, scope, acceptance, checks, risks), mention that the agent-workflow toolkit's `bootstrap-project` adds the task docs, and continue.
2. Pick a task ID: a ticket ID from the request or the branch name, else suggest a short slug and ask. It must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`.
3. One task per branch. If you are on the default branch, ask before creating a branch or worktree for the task.
4. If `docs/agent/tasks/<ID>/` already exists, take it over with the task-handoff skill. Otherwise copy `docs/agent/templates/TASK.md` and `HANDOFF.md` into `docs/agent/tasks/<ID>/`, replacing `{{TASK_ID}}`, `{{BASE}}` (`git rev-parse --short HEAD`), `{{BRANCH}}` (`git branch --show-current`) and `{{DATE}}` (today, `YYYY-MM-DD`).
5. Fill in `TASK.md`: Status `in progress`, Owner (you: agent and model), Risk, objective, scope, expected files, constraints, acceptance criteria, the exact validation commands from AGENTS.md, and the context to load. Resolve every `TODO(agent-workflow)` you can; turn the rest into open questions.
6. Show the user the objective, scope and acceptance criteria (not the whole file), then implement. Update `TASK.md` if the scope changes.
7. Before you stop, write the handoff with the task-handoff skill.

## 4. Risky
1. Do Normal steps 1–5 with `Risk: high`, naming the risk.
2. If the requirements are unclear (you can't write the objective or acceptance criteria without guessing), grill the user before planning: use the grilling skill if you have it; otherwise interview them in rounds, numbering each question and giving your recommended answer, and wait for their answers before the next round. Record the decisions in `TASK.md`. Skip this when the user already gave clear requirements or a grilling session settled them.
3. Before writing code, add the plan to the Notes of `TASK.md`: approach, invariants, failure modes, and how each acceptance criterion is checked. Ask the open questions that block you.
4. Propose a second agent. **Never launch one yourself.** State:
   - **Role**: planner (requirements or design unclear) and/or reviewer (after implementation, before merge).
   - **Why**: the named risk it guards against.
   - **Who**: a different session, ideally a different provider from you (Claude, Codex, Antigravity).
   - **How**: the exact command. If `orca` is on PATH: `orca agent launch --agent <claude|codex|antigravity> --worktree name:<ID> --prompt "<prompt>"`. Otherwise, the prompt to paste into a new session opened in the task's worktree.

   Take the prompt from `docs/agent/MULTI_AGENT.md` if the repo has it, else from below, replacing `<ID>`. Then ask "Launch a <role> on <provider> for <ID>?" in its own paragraph and wait. If the user declines, continue alone and record in the handoff that no independent review ran.
5. A second agent sees only committed work. Before it starts, commit `TASK.md` and your changes on the task branch (ask first if this repo requires it) and write `HANDOFF.md` with the task-handoff skill.

**Planner**
```
Plan task <ID>. Read AGENTS.md and docs/agent/tasks/<ID>/TASK.md (create it from docs/agent/templates/TASK.md if missing), then only the code and docs the task needs.
Make TASK.md complete: scope, files, acceptance criteria, risk, validation commands. Make no code changes.
Flag open questions instead of guessing. Report with docs/agent/tasks/<ID>/HANDOFF.md.
```

**Reviewer**
```
Review task <ID>. Read docs/agent/tasks/<ID>/TASK.md and HANDOFF.md, then `git diff <base>...HEAD`.
Apply docs/agent/REVIEW_CHECKLIST.md. Verify claims by reading code or running checks; make no edits.
Report findings (file, line, severity, failure scenario) in docs/agent/tasks/<ID>/HANDOFF.md.
```

## 5. Re-size
Go back to step 1 when the scope outgrows `TASK.md`, a new material risk appears, or two attempts fail the same way. Moving up a lane is cheap: say so and do it. After two identical failures, stop and ask the user a concrete question.
