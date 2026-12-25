# agent-workflow: agent instructions

This is the canonical instruction file for every coding agent in this repo. `CLAUDE.md` and `GEMINI.md`, if present, only import it. Keep it short: link to docs and keep only what an agent can't find by reading the repo.

## Project
- Purpose: a provider-neutral toolkit that installs one set of global rules and two skills into Claude Code, Codex, Antigravity and Gemini CLI, and bootstraps per-repo agent docs. The user-facing manual is [README.md](README.md).
- Architecture overview: [docs/agent/ARCHITECTURE.md](docs/agent/ARCHITECTURE.md)
- Current milestone state: [docs/agent/PROJECT_STATE.md](docs/agent/PROJECT_STATE.md)

## Validation commands
Run these before reporting a task as done. Replace each TODO with the real, tested command.
- Build: none (a standard-library script plus its `scripts/wfgraph` package). Syntax check: `python3 -m py_compile scripts/workflow.py scripts/wfcatalog.py scripts/wfbudget.py scripts/wfreport.py scripts/wfroles.py scripts/wfspill.py scripts/wfcontext.py scripts/wfowner.py scripts/wfpcache.py scripts/wfdiscover.py scripts/wfhooks.py scripts/wfmetrics.py scripts/wfmstore.py scripts/wfspecialist.py scripts/wfwatch.py scripts/wfbench.py hooks/context_guard.py scripts/wfgraph/*.py scripts/wfreview/*.py`
- Test (all): `python3 -m unittest discover -s tests -q`
- Test (single class or test): `python3 -m unittest tests.test_workflow.GlobalTests.test_claude_config_dir -q`
- Lint / format / type check: none configured
- After changing command output: `sh examples/run_demo.sh > examples/demo-output.txt`, then commit the diff (backup ids and commit hashes always change)

## Conventions
- Python 3.9+ standard library only; no dependencies, no network except `install-extras --apply`, `review --after-ci` and `switch`/`status --check-github` (via `gh`). Keep `from __future__ import annotations` so `str | None` hints work on 3.9.
- Every writing command is a dry run without `--apply`, backs up before writing, and leaves text outside managed blocks byte-for-byte untouched. Exit codes: 0 clean or done, 1 findings or pending changes, 2 refused. Unsafe or ambiguous targets raise `Refused`.
- Tests touch only temp dirs and a fake HOME (`Base` in `tests/test_workflow.py`); never the real home or state dir.
- `hooks/context_guard.py` runs on every Claude tool call: keep it standard-library only, fast (it reads only the transcript tail) and silent on any error (exit 0, no output).
- `global/AGENT_RULES.md` and `skills/*/SKILL.md` load into agent sessions: keep them short (a test enforces word budgets) and edit them, never the installed copies. After changing them, run `install-global` (dry run, then `--apply`).
- The Planner and Reviewer prompts in `skills/task-sizing/SKILL.md` must match `templates/MULTI_AGENT.md` exactly (tested).
- Leave alone: `examples/demo-output.txt` except by regenerating it.

## Module-specific rules
## Workflow
- Tasks: GitHub issues on this repo, one branch `issue/<n>` per issue. Work too big for one session is a spec issue whose tickets are sub-issues, ordered by blocked-by links. Handoffs are `## Handoff` comments on the issue.
- Reviews: [docs/agent/REVIEW_CHECKLIST.md](docs/agent/REVIEW_CHECKLIST.md)

## Agent skills

### Issue tracker

GitHub issues, through the `gh` CLI. See [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).

### Triage labels

The five default roles, each label named after its role. See [docs/agents/triage-labels.md](docs/agents/triage-labels.md).
