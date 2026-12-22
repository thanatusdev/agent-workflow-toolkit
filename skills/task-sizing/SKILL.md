---
name: task-sizing
description: Size a coding task before starting it, as small (just do it), normal (one task record, a GitHub issue or TASK.md) or risky (a spec split into tickets, or a TASK.md with a plan, plus a proposed planner or reviewer). Use at the start of a request to change code, and again when the task grows or an approach fails twice.
---

# Task sizing

Pick the lightest safe lane, say lane and reason in one line, act. Skip for questions and no-code reviews.

## 1. Classify
- **Risky** if any of: security, auth, permissions, data or migrations, money, concurrency, a public interface or schema, unclear requirements.
- **Normal** (at least) if: several code areas, more than one session, likely to change hands, or "done" isn't one checkable line.
- Otherwise **small**. When torn, take the higher lane; if unsure of risk, ask one question.

## 2. Find the tracker
- **GitHub**: repo has `docs/agents/issue-tracker.md`; use it for `gh`. The record is an issue (`#42`, URL or branch `issue/42`).
- **Local**: repo has `docs/agent/templates/TASK.md`; the record is `docs/agent/tasks/<ID>/TASK.md` (Risky: `Risk: high`, plan first).
- **Neither**: keep a five-line chat plan (objective, scope, acceptance, checks, risks), mention `bootstrap-project`.

Creating, editing or commenting on an issue publishes it: show the draft first unless the user asked you to publish or the issue is assigned to them or you.

## 3. Small
Do it, run the AGENTS.md checks, no record. Close a named issue from the PR (`Closes #<n>`).

## 4. Normal
1. **Record.** GitHub: use the named issue, or draft one (Objective, Scope in/out, `- [ ]` Acceptance criteria ending in the AGENTS.md validation commands, Context to load; behavior and interfaces, not paths) and publish once the user agrees; read it with `gh issue view <n> --comments`. Local: take the ID from the request or branch, else propose a slug and ask (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`).
2. **Existing work.** If a `## Handoff` comment or `docs/agent/tasks/<ID>/` exists, take over with the task-handoff skill. Else (local) copy the `TASK.md`/`HANDOFF.md` templates into `docs/agent/tasks/<ID>/`, filling `{{...}}` (`{{BASE}}` is the current HEAD, `{{DATE}}` is `YYYY-MM-DD`).
3. **Branch.** One task per branch (`issue/<n>` on GitHub). On the default branch, ask before creating a branch or worktree.
4. **Claim and fill.** GitHub: `gh issue edit <n> --add-assignee @me`. Local: in `TASK.md` set Status `in progress`, Owner (agent and model), Risk, scope, expected files, constraints, criteria, validation, context; resolve each `TODO(agent-workflow)`, listing leftovers as open questions.
5. Show the user the objective, scope and criteria; implement, ticking criteria off.
6. Before stopping, write the handoff (task-handoff).

## 5. Risky
1. Name the risk in the record (GitHub: the spec or named issue; local: Normal 1-4).
2. If objective or criteria need guessing, grill the user first (grilling skill, else rounds of numbered questions with recommended answers), wait, record decisions.
3. Plan before code (approach, invariants, failure modes, how criteria are checked); ask blocking questions.
   - **GitHub**: a spec issue (to-spec skill if available), split into tickets (to-tickets skill if available): thin vertical slices, each verifiable alone, one session, as sub-issues with blocked-by links. Show the breakdown, wait for a yes to publish, then work the frontier (open, unblocked, unassigned), each as in Normal.
   - **Local**: put the plan in the Notes of `TASK.md`.
4. Launch agents without asking. Planner: every risky task, its own session writing that plan. Per role: `aw route --role <role>` if `configured: yes`, else planner `claude --model opus`, implementer `claude --model sonnet`. Reviewer: after implementation and handoff, before merge, after fixes; prefer another provider. Say role, provider, why in one line, via `aw review <ID> <agent>`, `aw start <ID> <agent> --model <m>` or `aw switch <ID> <agent>` (`aw start <ID> --role <role>` if `configured: yes`); else `orca agent launch --agent <a> --model <m> --effort <e> --worktree name:<worktree> --prompt "<prompt>"` (`worker-start`: `--spec-file`), else a prompt to paste. Never covers pushing, merging or publishing.
   Use `docs/agent/MULTI_AGENT.md`'s prompt, else below. `<ID>` is the task ID or `#<n>`; `<TASK>` is `docs/agent/tasks/<ID>/TASK.md` or `GitHub issue #<n> (gh issue view <n> --comments)`; `<REPORT>` is `docs/agent/tasks/<ID>/HANDOFF.md` or a `## Handoff` comment on issue #<n>.
5. A second agent sees only committed work and published issues: commit on the task branch (ask first if required), write the handoff.

**Planner**
```
Plan task <ID>. Read AGENTS.md and the task record, <TASK>, then only the code and docs the task needs.
Make the record complete: scope, acceptance criteria (each with a command or observable check), risk, validation commands; split work too big for one session into tickets. Make no code changes.
Flag open questions instead of guessing. Report with <REPORT>.
```

**Reviewer**
```
Review task <ID>. Read the task record, <TASK>, and its latest handoff, then `git diff <base>...HEAD`.
Apply docs/agent/REVIEW_CHECKLIST.md. Verify claims by reading code or running checks; make no edits.
Classify each finding P0 (data loss, security, broken build), P1 (wrong behavior on a main path), P2 (edge case; blocks only if it violates a requirement or gate) or P3 (nit, never blocks).
Give file, line, failure scenario and evidence (code read or command output); a P0-P2 without evidence is invalid. Report in <REPORT>.
```

## 6. Re-size
Return to step 1 when scope outgrows the record, new material risk appears, or two attempts fail alike; say so and move up (a Normal GitHub issue becomes the spec, its tickets sub-issues). After two identical failures, stop and ask one concrete question.
