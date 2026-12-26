# Project state

Milestone-level integration state only. Update it when a milestone lands on the integration branch, not per task. Per-task progress lives on the task's GitHub issue.

Last updated: 2026-12-24

## Current milestone
- Lower per-session token cost of the installed rules and skills without losing behavior.

## Recently landed
- GitHub issues as the task tracker, with local files as fallback (394d19d).
- Claude `@`-import detection in `check-global`/`install-global`; trimmed rules and skills (~20% fewer words).
- Context budget: `install-claude-settings` (context-guard hook, 200k auto-compact window, `opusplan`).
- `report` (launch counts per profile; tokens and cost `not measured`) and README Measuring: opusplan cache note, context thresholds (#25).
- Context policy (#58): optional `context.json` thresholds per provider and model for the context-guard hook, and `aw context`, a read-only strategy recommender (continue, compact, fresh session, provider transfer). Rerun `install-claude-settings --apply` to update the installed hook.
- Ownership and handoffs (#59): `aw start`/`switch` take a per-task, per-worktree lease; `aw release` yields it after verifying the handoff; `aw sessions` and `aw status` are read-only views. A local handoff must carry exactly one `HEAD:` field (and one `branch:` field on a branch); `aw start` is refused in a submodule or separate-git-dir checkout. Rerun `install-claude-settings --apply` to update the installed hook and `install-global --apply` for the skill.
- Workflow version 2 (#65): `fan_out` shards with fan-in, conditional checker tasks (`when`), budget-aware start order, and a worker-reuse decision that is recorded but never executed (no provider supports resume). Resume is refused for a graph with `when` or a stored skipped task (follow-up #113).
- Custom roles and workflow templates (#68): `.agent-workflow/{roles,workflows}/` and a global directory, `aw roles new`, `aw workflow templates list/show/new/use`. `aw start/prompt --role NEWNAME` is not wired (follow-up); a repo `docs/agent/budget.json` can still raise profile limits.
- Orca Quick Commands and report exports (#70): `templates/orca-quick-commands.json` (validated against the `aw` parser), `aw report` rollup, `--trend`, `--format json|csv`, and `aggregate` no longer adds a transcript `duration_s` to a run event's for the same task and provider.
- CI: unit tests and the demo on Python 3.9 and 3.13 (Linux) and 3.12 (macOS).

## Known issues and risks
- `examples/demo-output.txt` can lag behind command output changes; CI only checks that the demo runs.

## Next
- Open question: whether the Claude copy of the rules should drop what Claude Code's own system prompt already covers (saves tokens, but the CLIs would no longer get identical rules).
