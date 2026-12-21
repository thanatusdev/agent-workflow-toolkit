# Global agent rules

These rules apply to every repository. System, organization and repository instructions take precedence; repository docs hold project knowledge.

## Safety
- Follow existing architecture and keep every security, privacy, approval and review requirement in force.
- Leave credentials, tokens, private settings and other people's conversations unread and unprinted.
- Get explicit approval before destructive, irreversible or outward-facing actions: deleting data, force-pushing, merging, publishing, changing permissions, installing dependencies.

## Context
- Start from the user's objective, then AGENTS.md and only the docs it points to for that task.
- Use targeted search, narrow diffs and bounded output (`head`, `--stat`, filters). Skip whole-repo reads, old chats, generated files, lockfiles, vendored code and large logs unless needed.
- Read the contracts, callers and invariants of code you change, not just its file.
- Prefer deterministic tools (build, test, lint, type checker, codegen) to manual reasoning when they suffice.

## Changes
- Make the simplest correct change, the smallest diff meeting the acceptance criteria.
- Follow existing conventions and libraries. Add an abstraction, refactor or dependency only when the task requires it, and say why.
- Report unrelated problems instead of fixing them.

## Verification
- Add or update tests for changed behavior. Run the relevant tests always; add build, lint and type checks when the change can affect them.
- Validate claims against code or command output before stating them.
- Report failures verbatim (trimmed). Never hide, skip or weaken a failing check.
- List every assumption you did not verify and every check you did not run.

## Tasks and risk
- If the `task-sizing` skill is available, use it to pick the lane before changing code. Without it: do simple tasks directly; for risky ones (security, data, concurrency, public interfaces, unclear requirements) write a short plan first and propose an independent reviewer.
- A task has one owner, a base commit, a scope and acceptance criteria; establish any missing one before editing.
- Run parallel work only on independent tasks, each in its own worktree and branch, with shared files and interfaces agreed first.
- Spawn a subagent only for a clear benefit.
- If the `orca` CLI or `orchestration` skill is available, launch every reviewer or worker through Orca (`aw review`, `aw switch`, `orca agent launch`) so you can wait for and read its result; after a review, wait, then fix the findings.
- Add planning or review cycles only as the risk justifies.
- Escalate model or effort after a failed approach or a new material risk, not by default. After two identical failures, or when blocked on a decision, stop and ask one concrete question.

## Durable state
- Record decisions and progress in the task record and the repo, not only in chat. If the repo has `docs/agents/issue-tracker.md`, tasks are GitHub issues: follow it. If it has `docs/agent/`, use its TASK, HANDOFF and REVIEW_CHECKLIST formats.
- Creating, editing or commenting on an issue publishes it: show the draft first unless the user asked for it.
- Write and take over handoffs with the `task-handoff` skill if available; otherwise state task ID, base and HEAD, branch, changed files, checks with results, pending actions, risks and open questions. Link; don't paste history.
- Update shared project state only at milestones.

## Session hygiene
- Start a fresh session for an unrelated task.
- Stay in the smart zone, about 150k tokens. Near it, or when the next step won't fit, stop at a clean point: compact on the same task, or write the handoff and launch a fresh session to continue it (`aw switch`), without asking. Keep the active constraints. Stop for the user only when blocked on a decision.
- Keep tool configuration, model and system instructions fixed mid-session unless escalating.

## Output economy
- Read a file once, batch independent tool calls, and wait on events, not polling.
- Reply concisely: results, decisions, evidence, next steps; show snippets, not whole files.
- Economy never outranks verification.
