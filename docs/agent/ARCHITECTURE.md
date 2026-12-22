# Architecture overview

A map for agents and new contributors. Keep it to what the code layout doesn't make obvious. Link to detailed docs; don't copy them.

## System summary
`scripts/workflow.py` is the whole CLI. It reads the canonical sources in this repo (`global/AGENT_RULES.md`, `skills/`, `templates/`) and writes them into user-level CLI files as hash-stamped managed blocks (`<!-- BEGIN agent-workflow:<id> v=… sha256=… -->`), or into a target repo as new files. Installed skills carry a `.agent-workflow.json` ownership marker. Backups go to the state dir (`AGENT_WORKFLOW_STATE_DIR`, else under the home directory). The Orca shortcuts (`start`, `switch`, `review`) only build and run one `orca` command each; `review --after-ci` first polls `gh pr view` until the PR's checks pass.

## Components
| Component | Path | Responsibility |
|---|---|---|
| Managed blocks | `scripts/workflow.py` (managed blocks) | Find, render, upsert and remove blocks; detect stale and hand-edited ones |
| Safe file I/O | `scripts/workflow.py` (safe file I/O) | Atomic writes, symlink and hard-link refusal, backups, restore with rollback |
| Global targets and skills | `scripts/workflow.py` (global targets, global skills) | Resolve each CLI's instruction file and skill dir (env vars, `@`-imports, shared files) |
| Project docs and checks | `scripts/workflow.py` (project docs, check-project) | `bootstrap-project`, `new-task`, `check-project` |
| Claude settings | `scripts/workflow.py` (claude settings), `hooks/context_guard.py` | Merge the context-guard hook, compact window and model into Claude's `settings.json`; `settings-owned.json` records what the toolkit set |
| Prompts and Orca | `scripts/workflow.py` (launch prompts, orca shortcuts) | `prompt`, `route`, `start`, `switch`, `review`; `ROUTES` is the one routing table behind `route` and `start --kind` |
| Workflow graph | `scripts/wfgraph/` (`graph.py`, `scheduler.py`, `providers.py`), `workflow validate`, `plan`, `run` and `doctor` in `scripts/workflow.py` | JSON task DAG (version 1): hand-written validator, deterministic scheduler (sorted IDs, concurrency cap, blocked-on-failure), mock executor. Pure: no subprocess, network or writes; commands are allowlisted argv lists. `verify.py` checks completion (validation run for real, reported commit vs branch head), merges and reconciles audit findings; `Scheduler.invalidate` and `run --changed` re-run only a changed task's dependents; high-risk tasks wait for a reviewer's verdict. `providers.py` is the capability table (the one list of providers and what each CLI and Orca support; `doctor`, the graph validator and every launch path read it) and the `orca agent launch --json` parser; launches reuse `_launch_cmd` and `ROUTES`, and completion is a manual stdin signal |
| Run state | `scripts/wfgraph/runstore.py`, `cmd_status` and `_run_real` in `scripts/workflow.py` | Versioned `<state dir>/runs/<id>/state.json` (atomic, 0600) and an flock run lock; `run --apply` records every scheduler change, `workflow status` reads it. `pause`/`cancel`/`resume` (`cmd_control`, `cmd_resume`) edit it under the lock, or ask a live runner through `control.json` (`RunStore.request`, folded by `take_request`); the runner checks before each launch and after each answer |
| Budgets | `scripts/wfbudget.py` (pure), `usage` and the `_budget_*` helpers in `scripts/workflow.py` | Profiles, modes, escalation and advisory quotas; the per-task launch ledger and `usage.json` live in `<state dir>/budget/`. Every launch path (`start`, `switch`, `review`, `workflow run`) checks the ledger before launching |
| Role presets | `scripts/wfroles.py` (pure), `cmd_route`, `cmd_profiles` and `_read_routing_config` in `scripts/workflow.py` | Ten roles and four presets (eco, balanced, deep, custom) with built-in provider/model/effort tables, strict `routing.json` validation, per-field layered resolution (flag, project, global, preset), and a deterministic signal classifier. `route --role`/`--risk ...`, `start --role` and `profiles` use it; the kind path (`ROUTES`) never does |
| Report | `scripts/wfreport.py` (pure), `cmd_report` in `scripts/workflow.py` | Read-only `report`: launch counts per profile from the budget ledgers; tokens, cost and baseline are always `not measured` (README, Measuring) |
| Exec spill | `scripts/wfspill.py` (pure), `cmd_exec` and `cmd_inspect` in `scripts/workflow.py` | `exec` runs a command without a shell, prints small output verbatim and otherwise an excerpt plus a private artifact in `<state dir>/artifacts/`; `inspect` reads an artifact in bounded pieces. `exec` returns the child's exit code (125 for its own refusals) |
| Sources | `global/`, `skills/`, `templates/` | What gets installed; the only place to edit it |
| Tests and demo | `tests/`, `examples/` | Unit tests; end-to-end demo against temp fixtures |

## Invariants and contracts
Rules that must hold across changes (API compatibility, data ownership, security boundaries, threading or state rules).
- Never write outside a managed block in a file the user owns, and never write without `--apply`.
- A managed block's recorded sha256 must match its body; a mismatch means a hand edit and is refused unless `--force-modified`.
- One copy of the global block per CLI: Antigravity and Gemini share `~/.gemini/GEMINI.md`, and a Claude file that imports the block is not given a second copy.
- Every `--apply` that writes files is undoable with `restore <backup id>`. The launching commands (`start`, `switch`, `review`, `workflow run --apply`) write nothing in the repo themselves (`workflow run --apply` also appends an evidence log under the state dir, no backup) (one exception: `review` inside an Orca session writes the reviewer prompt to a temporary spec file and removes it after `worker-start` returns; a dry run writes none), so they have no backup (the budget ledger they append to under the state dir has none either); the agents they start edit their worktrees, which git covers.
- In `settings.json`, change only the toolkit's own hook entries and values it recorded as set; keep every other key and any value the user set or edited.
- Known limits of `workflow run` verification (accepted on #24, not closed): a validation command is repo code (a script, make, npm, cargo) run under the coordinator's permissions, and the graph file chooses its arguments, so only run graphs you trust; a high-risk task's `approved <reviewer> <commit>` is a human attestation, not linked to a real review run; an auditor's verdict file is only as independent as the verifier who wrote it, and counts only if that verifier's task is done before the reporting auditor's gate runs (make it a dependency of the reporter).

## External dependencies
- Optional at runtime: `orca` (Orca shortcuts), `gh` 2.94+ (GitHub tracker docs), `npx skills` (`install-extras`). None is needed for tests.

## Decisions
List durable decisions as one line each, linking to the ADR or PR that holds the detail.
- One canonical rules file copied as identical managed blocks, not imports or symlinks, so CLIs can't drift. See README.md.
- 2026-12-20: tasks live in GitHub issues when the repo has a GitHub remote, local files otherwise (commit 394d19d).
- Review limits can come from `~/.config/agent-workflow/review.json` and `<repo>/.agent-workflow/review.json` (`scripts/wfreview/config.py`, read-only, project over global over defaults). They apply only when a task's review state is created; stored state keeps its own policy.
- Role routing can come from `~/.config/agent-workflow/routing.json` and `<repo>/.agent-workflow/routing.json` (`wfroles.validate`, read through `_read_routing_config`; read-only except `aw profiles --use ... --apply`, which backs up through `write_with_backup`). Precedence per field: flag > project > global > built-in preset. Routing presets (which model) are independent of budget profiles (how many launches). The legacy kind path never reads the file, so a broken `routing.json` cannot affect `route <kind>`, `start --kind` or `workflow run`. A top-level `roles` block applies under every preset (project `presets.<p>` > project `roles` > global `presets.<p>` > global `roles`). `aw review`, `aw switch` and `start` without `--kind` read it through `_role_defaults`, only for a *configured* role (`wfroles.configured`: a config layer, never the built-in row, sets it); an invalid file refuses them before any launch.
