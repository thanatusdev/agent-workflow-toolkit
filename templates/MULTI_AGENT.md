# Multi-agent routing and launch prompts

This is a manual policy. Nothing here is automated or required. One agent finishing a task alone is the default and the common case.

## Routing policy
| Task shape | Effort / model tier | Typical setup |
|---|---|---|
| Narrow and routine (rename, small fix, docs, config tweak with tests) | light model or low effort, used where the results are good enough | one agent |
| Ordinary feature or bug work | medium-capability model | one agent; a reviewer if the risk is medium |
| Ambiguous architecture, security, concurrency, data migration | strongest model to plan, medium to implement | planner then implementer in separate sessions (Claude: `opus`, then `sonnet`, unless `routing.json` sets the roles), plus an independent reviewer |

- Escalate the effort or the model after a failed approach or a newly found material risk. Don't escalate by default.
- Starting preferences, which are advisory: Antigravity (Gemini models) for discovery and content; Claude for complex implementation; Codex for focused implementation and review. Any provider can take over, depending on the task and on availability.
- Add a planner or reviewer only when the risk justifies the extra calls. A reviewer should be independent: a different session, and ideally a different provider or model.
- Use parallel agents only for independent tasks: separate worktrees and branches, no overlapping files or interfaces without an agreed contract.
- Before switching providers, write the handoff (`HANDOFF.md`, or a `## Handoff` issue comment). The next agent reads the handoff and the task record, not the previous chat.
- Wait on completion events or check back at milestones rather than polling a running agent.

## Task lifecycle
`ready → claimed → in progress → review (when the risk calls for it) → validated → merged`. `blocked: <reason>` can happen at any step.

- One task ID, one owner, one branch and worktree per independently mergeable change. The status lives in the task record: `TASK.md` on its branch, or the issue's assignee, labels and open/closed state. No shared progress file is used as a lock.
- GitHub issues: the owner is the assignee (claim with `gh issue edit <n> --add-assignee @me`). A ticket can start when every issue blocking it is closed.
- Commit `TASK.md` to the branch (or publish the issue) before the owner starts. Merge dependencies before a dependent task starts. If the base moves, sync with the project's normal git flow before review.
- Worktrees don't share uncommitted files. Before a handoff, commit (or export a patch) and record the HEAD in the handoff.
- If two tasks turn out to touch the same interface or schema, pause one and agree on the contract first.
- The human or integrator updates `PROJECT_STATE.md` at merge milestones. Workers don't. Nobody pushes or merges without the human's approval.

## Launch prompts
`aw prompt <role> <ID>` fills these in. `<ID>` is the task ID, or `#<n>` for a GitHub issue. `<TASK>` is the task record: `docs/agent/tasks/<ID>/TASK.md`, or the issue read with `gh issue view <n> --comments`. `<REPORT>` is where the handoff goes: `docs/agent/tasks/<ID>/HANDOFF.md`, or a `## Handoff` comment on the issue. Every prompt loads only the task record plus the docs it lists, and every prompt ends with the same report format.

**Planner**
```
Plan task <ID>. Read AGENTS.md and the task record, <TASK>, then only the code and docs the task needs.
Make the record complete: scope, acceptance criteria (each with a command or observable check), risk, validation commands; split work too big for one session into tickets. Make no code changes.
Flag open questions instead of guessing. Report with <REPORT>.
```

**Implementer**
```
Implement task <ID> on its branch. Read AGENTS.md and the task record, <TASK>; load other context only as needed.
Make the minimal change that meets the acceptance criteria, with tests. Run the validation commands from AGENTS.md.
Stop and ask if blocked or if scope must grow. Report with <REPORT>.
When fixing review findings: fix each valid blocker (P0, P1, or P2 that violates a requirement or gate); you may contest an incorrect finding with evidence; a contested blocker the reviewer maintains goes to the human, not another fix round. Report one line per finding: fixed (commit), contested (evidence) or deferred (reason).
```

**Reviewer**
```
Review task <ID>. Read the task record, <TASK>, and its latest handoff, then `git diff <base>...HEAD`.
Apply docs/agent/REVIEW_CHECKLIST.md. Verify claims by reading code or running checks; make no edits.
Classify each finding P0 (data loss, security, broken build), P1 (wrong behavior on a main path), P2 (edge case; blocks only if it violates a requirement or gate) or P3 (nit, never blocks).
Give file, line, failure scenario and evidence (code read or command output); a P0-P2 without evidence is invalid. Report in <REPORT>.
```

**Takeover**
```
Take over task <ID>. Read the task record, <TASK>, and its latest handoff, and check out the branch at the HEAD recorded there.
Confirm the state with `git status` and the listed checks, then, before you edit, record the takeover as the task-handoff skill says: a `## Takeover` comment on the issue, or a section appended to `HANDOFF.md` for a local task, naming the HEAD you read now (the old session waits for one newer than any before your launch). Don't redo finished work.
Continue from the pending actions. Report with <REPORT>.
```

## Measurement
Record one metrics line per handoff (see HANDOFF.md):
- context used
- quota delta (where the CLI shows it)
- wall time
- checks run
- rework cycles

Compare similar tasks within one provider. Quotas, rate limits and token prices differ between providers and plans, so don't sum or convert them into one "token" number. Judge validation quality and rework, not just cost.

Where to read usage, from each CLI's built-in commands:
- Claude Code: `/context` (context breakdown, including loaded memory files) and `/usage` (plan usage)
- Codex CLI: `/status` (session and context information)
- Antigravity: `agy usage` (account quota usage, from `agy --help`)
- Gemini CLI: `/stats` (session token usage)

Slash commands change between releases. Check `/help` in your installed version before you rely on one. Read the numbers by hand; scraping quotas and automating account switching are outside this toolkit.
