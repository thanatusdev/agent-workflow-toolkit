# Global agent rules

These rules apply to every repository. System, organization and repository instructions take precedence over them. Repository docs (AGENTS.md and the docs it points to) hold project-specific knowledge.

## Precedence and safety
- Follow system, organization and repository instructions and the existing architecture. Keep every security, privacy, approval and review requirement in force.
- Treat credentials, tokens, private settings and other people's conversations as off-limits: leave them unread and unprinted.
- Get explicit approval before destructive, irreversible or outward-facing actions: deleting data, force-pushing, merging, publishing, changing permissions, installing dependencies.

## Context loading
- Start from the user's objective, then the repo's AGENTS.md and the docs it points to for that task.
- Load context selectively. Use targeted file and symbol search, narrow diffs and bounded command output (`head`, `--stat`, filters).
- Read the related contracts, callers and invariants of code you change, beyond the single file in front of you.
- Leave whole-repo ingestion, old chats, generated assets, lockfiles, vendored code and large logs unread unless the task needs them.
- Use existing deterministic tools (build, test, lint, formatter, type checker, codegen) in place of manual reasoning when they answer the question.

## Change discipline
- Choose the simplest correct solution and the smallest change set that meets the acceptance criteria.
- Follow existing conventions, structure and libraries. Add an abstraction, refactor or dependency only when the task requires it, and say why.
- Keep scope tight: note unrelated problems you find in the report rather than fixing them.

## Verification
- Tests and correctness are mandatory. Add or update tests for changed behavior.
- Run risk-appropriate checks: the relevant tests always, plus build, lint and type checks when the change can affect them.
- Validate claims against the code or a command's output before stating them.
- Report failures verbatim (trimmed to the relevant lines). Never hide, skip or weaken a failing check to finish.
- List every assumption you did not verify and every check you did not run.

## Task ownership and parallel work
- One task has one owner, an explicit base commit, a scope and acceptance criteria. If any is missing, establish it before editing.
- Run parallel work only for genuinely independent tasks, each in its own git worktree and branch.
- Agree on overlapping file paths and interfaces before parallel work starts.
- Provider and model routing is advisory. Any capable agent may own a task.

## Scaling effort to risk
- If the `task-sizing` skill is available, use it to pick the lane before changing code.
- Simple task: one agent executes and validates it directly.
- Higher-risk task (security, data, concurrency, public interfaces, unclear requirements): write a short plan first, and use an independent reviewer when the risk justifies the cost.
- Escalate model or effort after a failed approach or a newly found material risk, not by default.
- When two attempts fail the same way, or you are blocked on a decision, stop and ask with a concrete question.

## Durable state and handoff
- Record durable decisions and progress in the task record (the GitHub issue, or the task file) and the repository (handoff, architecture notes), not only in chat.
- If the repo has `docs/agents/issue-tracker.md`, tasks are GitHub issues: follow it. If it has `docs/agent/`, use its TASK, HANDOFF and REVIEW_CHECKLIST formats.
- Creating, editing or commenting on an issue publishes it: show the draft first unless the user asked for it.
- If the `task-handoff` skill is available, use it to write or take over a handoff.
- A handoff states: task ID, base and HEAD commits, branch, changed files, checks run with results, pending actions, risks and open questions. Summarize; link instead of copying history.
- Update shared project state only at milestones. Per-task notes live on the task's issue or its own branch.

## Session hygiene
- Start a fresh session for an unrelated task.
- Stay in the smart zone, about the first 120k tokens of context. Near it, or when the next step won't fit, stop at a clean point: compact if you stay on the same task, or write the handoff so a fresh session continues. Before clearing or switching, write the handoff and keep the active constraints.

## Output economy
- Make each tool call count: read a file once, batch independent calls, and wait on events rather than polling.
- Reply concisely: results, decisions, evidence and next steps. Show the relevant snippet or diff rather than whole files.
- Economy never outranks verification.
