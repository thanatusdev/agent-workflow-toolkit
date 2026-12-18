# {{PROJECT_NAME}}: agent instructions

This is the canonical instruction file for every coding agent in this repo. `CLAUDE.md` and `GEMINI.md`, if present, only import it. Keep it short: link to docs and keep only what an agent can't find by reading the repo.

## Project
- Purpose: TODO(agent-workflow): one sentence on what this project does and for whom.
- Architecture overview: {{ARCHITECTURE_DOC}}
- Current milestone state: [docs/agent/PROJECT_STATE.md](docs/agent/PROJECT_STATE.md)

## Validation commands
Run these before reporting a task as done. Replace each TODO with the real, tested command.
- Build: TODO(agent-workflow)
- Test (all): TODO(agent-workflow)
- Test (single file or test): TODO(agent-workflow)
- Lint / format / type check: TODO(agent-workflow)
{{DETECTED}}
## Conventions
- TODO(agent-workflow): rules that the code, the formatter and the linter don't already enforce (naming, error handling, layering, test style).
- TODO(agent-workflow): files and directories agents must leave alone (generated code, vendored code, migrations already applied).

## Module-specific rules
For rules that apply to one module of a monorepo, put a short `AGENTS.md` in that module's directory and list it here.
- TODO(agent-workflow): `path/to/module/AGENTS.md` (or delete this section)

## Workflow
- Task specs and handoffs: `docs/agent/tasks/<TASK-ID>/TASK.md` and `HANDOFF.md`, one directory per task, committed on the task branch. Blank forms are in `docs/agent/templates/`.
- Reviews: [docs/agent/REVIEW_CHECKLIST.md](docs/agent/REVIEW_CHECKLIST.md)
