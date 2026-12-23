# agent-workflow

A small, provider-neutral workflow toolkit for coding agents (Claude Code, Codex CLI, Antigravity CLI `agy`, and Gemini CLI if you use it), with or without Orca. It is a few Markdown files and a standard-library Python script with one small package (`scripts/wfgraph`) beside it. There is no daemon, no telemetry and no dependency to install. Nothing touches the network except `install-extras --apply`, which you run yourself to download optional third-party skills, and `review --after-ci`, which asks GitHub through `gh` about one pull request.

It does three things:

1. **Global rules.** It puts one short set of rules ([global/AGENT_RULES.md](global/AGENT_RULES.md)) into each CLI's user-level instruction file as an identical *managed block*. There are no imports or symlinks, so the three CLIs can't drift apart.
2. **Skills.** It installs two agent-invoked skills ([skills/](skills/)) into each CLI's user-level skill directory. `task-sizing` lets the agent decide whether a task needs a task record or a second agent; `task-handoff` writes and reads handoffs. See [Skills](#skills).
3. **Project docs.** It proposes a canonical `AGENTS.md`, thin adapters for the other CLIs, and a few small docs (`docs/agent/`) for project state, architecture and review. It also sets up where tasks live: **GitHub issues** when the repo has a GitHub remote (a task is an issue; a big feature is a spec issue split into small sub-issues with blocked-by links, the way [mattpocock/skills](https://github.com/mattpocock/skills) does it), or `docs/agent/tasks/` files otherwise. See [Tasks on GitHub](#tasks-on-github).

Global files hold behavior that applies everywhere. Project knowledge (commands, conventions, architecture) lives only in each repo.

## Layout
```
global/AGENT_RULES.md       canonical global rules (the only source of the global block)
skills/                     task-sizing and task-handoff (SKILL.md each), installed by install-global
hooks/context_guard.py      Claude Code hook that warns when context grows, installed by install-claude-settings
templates/                  AGENTS, PROJECT_STATE, ARCHITECTURE, TASK, HANDOFF, REVIEW_CHECKLIST, MULTI_AGENT,
                            issue-tracker-github, triage-labels
scripts/workflow.py         the CLI (Python 3.9+, standard library only)
scripts/wfgraph/            workflow graph format, validator and mock scheduler (imported by the CLI)
tests/test_workflow.py      unit tests (temp dirs and a fake HOME only)
examples/run_demo.sh        runs every command against throwaway fixtures
examples/demo-output.txt    the output of the last demo run
```

## Commands
```sh
W="python3 /path/to/agent-workflow-toolkit/scripts/workflow.py"   # adjust to where you cloned it
```
| Command | Writes? | Purpose |
|---|---|---|
| `$W route [KIND]` / `$W route --role R [--preset P]` / `$W route --risk L --components N ...` | never | Print the recommended agent, model and effort for a kind, a role under a preset, or a task described by classifier signals (no model calls); see Daily use and Routing config |
| `$W context [--provider P] [--model M] [--tokens N \| --transcript PATH] [--base REF] [--session KEY] [--apply]` | only with `--apply` (state dir only) | Recommend one strategy for a session (`continue`, `compact`, `checkpoint_fresh`, `provider_transfer`) with the reasons; exit 0 for `continue`, 1 for any other, 2 refused. Launches nothing. See [Context policy config](#context-policy-config) |
| `$W profiles [--preset P]` / `$W profiles --use P [--project] [--apply]` | only with `--use ... --apply` | Show the role presets and the effective role table, or select the active preset in `routing.json` (backed up, undo with `restore`) |
| `$W plan-global` | never | Show each target path, the action, the managed-block diff, warnings and conflicts |
| `$W install-global [--apply]` | only with `--apply` | Add the block and the skills, or update them in place; back up first |
| `$W check-global` | never | For each target and skill: current / stale / missing / modified / error |
| `$W uninstall-global [--apply]` | only with `--apply` | Remove only the managed block and the skill files it installed; back up first |
| `$W backups` / `$W restore ID [--apply]` | only with `--apply` | List backups or restore one |
| `$W bootstrap-project PATH [--apply]` | only with `--apply` | Propose project instruction files and docs, additive only; picks GitHub issues or local task files |
| `$W new-task PATH TASK-ID [--apply]` | only with `--apply` | Local tracker only: create `docs/agent/tasks/<ID>/TASK.md` and `HANDOFF.md` |
| `$W check-project PATH` | never | Check imports, links, managed blocks, duplicate loading, expected docs and placeholders |
| `$W prompt ROLE TASK-ID` | never | Print the planner / implementer / reviewer / takeover launch prompt for a task (`42` or `#42` means GitHub issue 42) |
| `$W start TASK-ID AGENT "request"` | runs one `orca worktree create` | New Orca worktree on branch `task/<ID>` with the agent working on the request; for an issue number, branch `issue/<n>`, worktree `issue-<n>`, and the request is optional; `--grill` makes it interview you first |
| `$W switch TASK-ID AGENT` | runs one `orca agent launch`; records a lease under the state dir | Hand the task's worktree to another agent with the takeover prompt, but only after the old writer ran `release`: refused (exit 2) while another writer holds the lease or the handoff does not match the worktree. `--force` replaces a lease only when a person confirms at a terminal. See [Ownership and handoffs](#ownership-and-handoffs) |
| `$W release TASK-ID [--worktree SEL] [--handoff PATH\|URL] [--apply] [--json]` | only with `--apply` (state dir only) | The writer's last step after its handoff: records the worktree state (branch, HEAD, a fingerprint of uncommitted changes) and the handoff, and gives up the task's lease. Dry run without `--apply` |
| `$W sessions [--all] [--history] [--json]` / `$W status [TASK-ID] [--worktree SEL] [--session K] [--json]` | never | Read-only views: recorded writers and their staleness; and one task's owner, whether its latest handoff still matches the worktree, context, budget count. Exit 1 when a record is unreadable or the handoff no longer matches |
| `$W review TASK-ID AGENT` | runs one `orca agent launch`; inside an Orca agent session (`ORCA_TERMINAL_HANDLE` or `ORCA_AGENT_SESSION_ID` set) one `orca orchestration worker-start --spec-file` instead | Launch an independent reviewer in the task's worktree. In an Orca session it starts as a supervised worker, so the calling agent can wait for and read its result; the prompt goes in a temporary spec file that is removed afterwards (a dry run writes none) |
| `$W workflow validate FILE` / `$W workflow run FILE --mock` / `$W workflow plan FILE` / `$W workflow run FILE` (dry run) / `$W doctor` | never | Check a versioned JSON task graph (`examples/workflow.example.json`): IDs, dependencies, file ownership (by path name only; symlinks are not resolved, worktree-per-task isolation covers real conflicts), command allowlist, launch cap, owned paths of at most 1024 characters and 64 parts. `run --mock` schedules it deterministically with no agent launched, writing nothing; `--concurrency N`, `--max-launches N`, `--fail ID`. `plan` (and `run` without `--apply`) prints the `orca agent launch --json` command per task in dependency order and launches nothing. The printed command is a one-line preview: control characters, including line breaks in the prompt, show as `\xNN` escapes so task text cannot rewrite your terminal, so do not paste it into a shell. `--apply` launches with the real arguments; `doctor` reports, for Orca and each provider CLI, the 12 capabilities (`launch`, `model`, `effort`, `usage`, `context`, `compaction`, `cancel`, `structured_result`, `resume`, `subagents`, `hooks`, `permissions`), each with a note and a level: `supported` (the toolkit does it through a documented Orca or CLI interface), `advisory` (noted or recommended, not enforced), `manual` (you do it) or `unavailable`; `doctor --json` prints the same as a versioned document (`schema`, `version`). A CLI on your `PATH` (`installed`) and an agent Orca lists (`orca_listed`) are reported separately: `launch`, `model` and `effort` follow Orca's list, `cancel` either, and the rest the local CLI. It never fails on a missing CLI or Orca. `start`, `switch`, `review` and `workflow` leave out a `--model` or `--effort` the agent cannot take and say so |
| `$W report` | none (read-only) | Launch counts per budget profile (`eco`/`balanced`/`deep`) from the local ledgers, plus the single-agent vs profile comparison. Prints counts only (no task ids, paths or prompts). Tokens, cost, elapsed time and the single-agent baseline print `not measured`: providers do not expose them to the toolkit. See [Measuring](#measuring) |
| `$W usage` / `$W usage --set-mode M --apply` / `$W usage --quota P --limit N --used N [--resets-at T] --apply` / `--authorize P` / `--reset TASK` | with `--apply` (state dir only) | Launch budgets. Every launching command (`start`, `switch`, `review`, `workflow run`) prints its profile, mode, provider and limits first, then refuses a launch past an **enforced** limit and names it. Profiles `eco` (default: 6 launches, concurrency 1, 1 retry, 60 min), `balanced` (12/2/2/120) and `deep` (24/3/3/240); override values in `docs/agent/budget.json` (`{"profiles": {"eco": {"max_launches": 4}}}`). Pick one with `--profile` or `AW_PROFILE`. Planner, implementer, reviewer, reconciler and retry launches all count in a per-task ledger under the state dir; dry runs count nothing. Modes: `economic` (half the launches, no retries), `reserve` (the last launch is kept for a reviewer or reconciler), `protective` (only reviewer or reconciler launches), `normal`. A task that ran under a lower profile moves up only with `--profile X --approve-escalation`; nothing escalates by itself. Provider quotas are typed in by you and never read from a provider, so they are **advisory**: when one is near (80%), the next *routed* task (`start --kind`, a workflow task without `provider`) prefers another provider you `--authorize`d; a running session and an explicit agent choice are never changed |
| `$W workflow run FILE --apply` / `$W workflow status FILE` | agents it launches write in their worktrees; `run --apply` writes the run state under `<state dir>/runs/` and an evidence log under `<state dir>/verified/` (`status` writes nothing) | Keep a versioned run state (one `state.json` per workflow file, written atomically, mode 0600) behind a run lock: a second runner is refused (exit 2). `status` prints each task's state (pending, ready, running, awaiting approval, completed, failed, blocked, cancelled) and exits 1 unless all are completed. A stored run with a task still `running` (a crash, an unknown launch) refuses a plain `run --apply` (remove the state file to start over, after checking `orca agent list`); `run --apply --resume` continues it: a task completed with unchanged inputs (its definition and its dependencies' fingerprints) and unchanged `outputs` files and declared `docs` (hashed in the task's own checkout, resolved from its worktree selector with `orca worktree show`; the directory you run from when Orca cannot resolve it) is skipped, anything changed runs again, a failed task stays failed, and a task left `running` is settled first: a launch Orca reported as `launched` asks `done` or `failed`; a launch whose reply was lost is re-issued with the operation id Orca named (`--retry-launch`, same command, same directory), and one with no recorded id is never relaunched: you say `failed` after checking `orca agent list`. A task answered `done` whose definition or inputs changed since its launch is completed as launched and runs again: in the same resume if the change was visible before it started, otherwise on the next resume; if it can no longer be routed the next resume refuses it. Tasks that depend on one left to rerun wait for it (not launched; exit 1), and a worktree held by an unknown launch is matched by the checkout Orca resolves, not by how the selector is spelled. Known limits of resume: no operation id exists before Orca replies, so a crashed launch is matched by you via `orca agent list`; a `name:` worktree that does not exist yet is hashed in the runner's directory; on a paired host a hold may not match an alias of the same checkout; a task edited while it was running can make resume exit 0 and rerun on the next resume; and a resume with an unreplayable unknown launch can be refused at concurrency above 1 before it asks about that launch (use `--concurrency 1`). Each launch is journaled in the state before the orca call. The lock also covers case, Unicode-normalization and hard-link names of the workflow file and an editor replacing it in place; it does not cover an alias reached through a symlink or a replaced parent directory while a run is live, or a file swapped between being read and locked, so keep one name per workflow file. Launch each task through `orca agent launch --json` in dependency order. A refused launch is a failed launch and is never retried. A launch whose result is unknown (unparseable, no `structured` or `terminal` launch outcome, a timeout, a crash or signal, any nonzero exit without an explicit `ok: false`, or `launchOutcome: unknown`) may have opened an agent: it keeps its worktree locked and its slot counted for the rest of the run (even after you answer `failed`; other tasks on that worktree are reported as not launched), is never retried (recover with `--retry-launch` from the error's operation id), and can only be answered `failed`; if the agent finished, mark the task done in the graph file and rerun. Asks for `done` (`done <sha>` for a task that commits) or `failed` on stdin per launched task (the manual completion signal), then checks the claim, also for a task settled on `--resume`: clean worktree, the task's validation commands (run with no stdin), the reported commit, an auditor's findings, and for a high-risk task `approved <reviewer> <sha>`. It appends each task's evidence (real check exit codes, commit, review) to the log, which is never read back to skip a task. Name tasks whose commit changed with `--changed ID` to re-run their dependents (the statuses come from the graph file, or from the stored run on `--resume`). Worktrees must already exist and tasks that can run together need distinct ones; gemini gets no `--model` (orca refuses it) |
| `$W workflow pause FILE` / `$W workflow cancel FILE` / `$W workflow resume FILE` (each dry run without `--apply`) | `pause` and `cancel` write the run state (and a small `control.json` next to it when a runner is live); `resume --apply` then launches agents like `run --apply --resume` | Control a stored run. With no live runner, `pause` and `cancel` edit the state under the run lock; with one, they write `control.json` (atomic, under a short `control.lock` so a request is never lost; if that lock cannot be taken the command is refused) and the runner applies it before each launch and after each answered task, so a pause or cancel takes hold once the task it is waiting on is answered. Pause stops launching and leaves tasks that were running as `running`; `resume --apply` lifts it, settles those tasks first (as `run --resume` does) and continues, and `run` refuses a paused run. `cancel` marks every task that has not started `cancelled`; a task still `running` stays so because this toolkit cannot stop an agent (check `orca agent list`), which also keeps a plain `run --apply` refused; a cancelled run refuses `resume` and `pause`, and a plain `run --apply` over one with nothing running starts a new run. Repeating any of them changes nothing (`run already paused`). A pause or cancel of a finished run is refused. A control file nobody can read is treated as a cancel. Failures: a failed attempt records why (`last failure:` in `status`) and retries stay bounded by `retry.max_attempts` and the budget's retry limit; a refused launch (never retried), an unverified claim (`done <sha>` not matching, failing checks, rejected review, missing worktree), all count as failed attempts; a task with `budget.max_minutes` that gets no answer within it fails with `timed out`, and five answers that are neither `done` nor `failed` fail with `no valid answer`: neither is retried, the task is marked `unstopped` (its worktree stays locked, also across `resume`, graph edits and a plain `run`, which is refused, until you confirm the agent stopped: mark the task done in the graph file or remove the run state), and the run stops there, leaving tasks still waiting `running` for `resume`, because input is untagged and a late reply could otherwise settle another task; an advisory quota entered with `usage` that is fully used (`used >= limit`, reset time not passed) pauses the run before the launch instead of failing the task. A completed task records a checkpoint (the commit its claim was verified at, written only after verification); `resume` runs a task again when that commit is no longer in its checkout or the checkout cannot be found, and its dependents with it; a recovered agent is verified in the checkout it was launched in (the journal stores it absolutely). Checkouts are compared by device and inode, so a symlink or a case variant of a held or shared checkout is the same checkout; if Orca cannot resolve a name at launch time, the agent is launched into the path the preflight resolved, never the name. A refused dry-run `pause`/`cancel` writes nothing, not even a lock file. Limits: the wait for an answer is the only place a pause, cancel or time limit is noticed (no background timer), the time limit counts from when the toolkit starts waiting on that task, and a worktree Orca cannot find stops a fresh run before anything launches (`orca cannot find the worktree`) |
| `$W install-claude-settings [--apply]` | only with `--apply` | Claude Code only: add the context-guard hook, `CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000` and `model: opusplan` to its `settings.json`, keeping values you set yourself. See [Context budget](#context-budget) |
| `$W uninstall-claude-settings [--apply]` | only with `--apply` | Remove only what `install-claude-settings` added, and only values nobody changed since |
| `$W install-extras [--apply]` | only with `--apply`, through `npx skills add` | Download the optional third-party skills the workflow uses (default `grilling`, `grill-me` and the GitHub issue skills `to-spec`, `to-tickets`, `triage`, `implement`, `setup-matt-pocock-skills`) where they are missing |

Exit codes: `0` = clean or done, `1` = findings or pending changes, `2` = refused.

Useful flags:
- `--targets claude,codex,antigravity,gemini`: by default only the CLIs found on `PATH` (`claude`, `codex`, `agy`, `gemini`) are targeted. Antigravity and Gemini CLI share `~/.gemini/GEMINI.md`, which is managed once.
- `--home DIR`: use a different home directory.
- `--skip-skills` (plan, install, uninstall, check-global): leave the skill directories alone.
- `--gemini-file PATH`
- `--follow-symlinks`
- `--force-modified`
- bootstrap only: `--adapters claude` (default) `|claude,gemini|none`, `--with-multi-agent`, `--tracker auto|github|local` (default `auto`: GitHub when a remote is on github.com), `--allow-non-git`
- start, switch, review: `--dry-run` (print the `orca` command only), `--model ID --effort LEVEL` (start with `claude` defaults to `--model opusplan`); start also `--grill`, `--base REF` (default: the repo's base ref in Orca), `--branch`, `--repo`; switch and review also `--worktree SELECTOR` (default `name:<ID>`, or `name:issue-<n>`; a review inside an Orca session defaults to `current`, the caller's own workspace); review also `--after-ci --pr REF [--require NAME ...]` (`REF` is `owner/repo#N`, the PR URL or its number): polls `gh pr view` (needs `gh`; no agent runs while it waits; `--wait MINUTES`, default 120; a request already running at the deadline may finish up to about 10s late) and launches the reviewer only if the same set of checks on the PR head passed on two polls in a row, told to review that exact commit. `--require NAME` (repeatable; exact check name, and repeating a name requires that many jobs, e.g. `--require test --require test` for a `test` job in each of two workflows) also waits for those checks to be reported and pass, which catches a job that registers late; without it a job that registers more than about a minute after the others can be missed. It stays running in your terminal until then; close it and nothing launches. A cancelled or failed check, a closed PR, a new commit, no checks within 5 minutes (not with `--require`: that waits for `--wait`), 100 or more checks, or the timeout means no reviewer
- install-extras: `--skill NAME` (repeatable; any skill from `mattpocock/skills`), `--targets`

## Context budget
Every API call re-reads the whole context, so a long session pays for its history on every turn. In one project's logs (79 Claude Code sessions), 87% of cache-read tokens came from calls with more than 200k tokens of context and only 3% from calls under 120k, although the rules already asked agents to stay under 120k. Current Claude models default to a 1M-token window, so auto-compaction rarely triggers in time.

`aw install-claude-settings --apply` adds three things to Claude Code's `settings.json` (in `$CLAUDE_CONFIG_DIR` when that is set, else `~/.claude`):
- **Context guard hook** (`PostToolUse`, `UserPromptSubmit` and `Stop`): once the context passes 150k tokens, it tells the agent, in one line, to finish the current step, write the handoff and suggest a fresh session; it repeats every 50k. It reads the last usage record from the session transcript, prints nothing otherwise, and never fails a session. On `Stop`, past 180k it blocks the agent from ending its turn once per 50k step and asks for the handoff. When `install-claude-settings` has recorded the toolkit path (`AW_WORKFLOW_SCRIPT` in `env`), the agent then, if it is the task's writer, runs `workflow.py release <ID> ... --apply` and then `workflow.py switch <ID> claude` itself (a reviewer or planner is told not to; if either command exits 2 the agent is told not to retry or use `--force`, and to report it), taking the ID from an `issue/<n>` or `task/<id>` branch (`issue/<n>` needs a positive number of at most 10 digits with no leading zero; a `task/` id that is a plain number like `42` is a GitHub issue number, so it gets the chat handoff instead; `007` is a local task; a branch like `issue/abc` or `task/#42` has no ID and gets the chat handoff): it **launches a fresh session without asking you** (set `AW_CONTEXT_BLOCK=0` to turn that off; a Bash `ask` permission rule in your settings still prompts you). The old session releases first, so the new one starts only if the worktree still matches what was released; the old session is still open, though, so close it and don't type in it (the agent is told to stop, but the hook never blocks your prompts and aw cannot see whether the old process stopped). Without the path it tells you the `aw release`, `aw switch` or `aw start` commands; on another kind of branch it writes the handoff in the chat; if `orca` is missing or the command fails, it reports the error and gives you the command to run yourself. It asks once: the stop that follows passes whether or not the handoff was written, so the hook itself never verifies the handoff; `aw release` and `aw switch` do, and the hook reads no ownership state. It reads the last recorded usage, so if Claude Code hasn't flushed the current call yet, the block comes one turn later, and a single turn that grows past the line and auto-compacts before it ends is missed. Its thresholds come from the optional `context.json` (see [Context policy config](#context-policy-config)), per model; `AW_CONTEXT_WARN`, `AW_CONTEXT_BLOCK` (`0` turns the block off) and `AW_CONTEXT_STEP` in `settings.json`'s `env` still win. The hook is a copy of the toolkit file: after updating the toolkit, rerun `aw install-claude-settings --apply` to get the `context.json` support (`check-global` shows the hook as stale until then). Settings ownership is by recorded exact command: the toolkit only removes or updates a callback that is its own command, character for character, with its own timeout and matcher (a profile from the first installer, which recorded no commands, is upgraded in place if it has its ownership file; if it has none, install refuses and `--adopt` claims the identical callbacks; a copy of the command in any other event, such as `PreCompact`, is yours and is never removed; install and uninstall note it, and you can delete a stale one by hand). Any other callback in those three events that mentions `context_guard.py` (flags, another path or `$HOME` spelling, `bash -c`, `python -c`) or an edited copy of the toolkit's own command (a changed timeout or matcher, an `async` option) makes install refuse until you remove or restore it, because two guards can take the once-per-step block between them and Claude Code ignores an async one; `check-global` reports it as `modified`. With no record of an earlier install, uninstall deletes nothing, and install refuses if an identical callback is already there or if a `hooks` event, `env` or the ownership file has the wrong shape. A callback that runs the guard without naming `context_guard.py` (through a symlink, a wrapper script or a copy) can't be seen by the installer or `check-global`; don't add one. `context_guard.py` stays on uninstall while any remaining callback mentions it.
- **`CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000`**: a hard ceiling. Compaction summarizes and loses detail, so the hook aims to hand off first. `--compact-window N` changes it; `0` leaves it alone.
- **`model: opusplan`**: Opus in plan mode, Sonnet to execute. `--model ID` picks another; `none` leaves it alone. A `--model` flag on the `claude` command line (some launchers pass one) overrides this setting.

Values you already set are kept and reported. Start a new session for the settings to take effect.

## Noisy command output: `exec` and `inspect`

`aw exec [--mode MODE] [--max-lines N] [--max-bytes N] [--artifact-cap BYTES] -- CMD [ARGS...]` runs one command (never through a shell: the words after `--` are its argv, untouched) with stdin closed and stderr merged into stdout. The output is cleaned first (ANSI sequences and control characters stripped, invalid UTF-8 replaced, a carriage-return overwrite reduced to its last segment within the first 64 KiB of a line); everything below is about that clean output. Output up to 200 lines or 16 KiB of it (`--max-lines`, `--max-bytes`) prints in full and nothing is saved. Past that, the same clean output goes to `<state dir>/artifacts/<id>.log` (directory 0700, file 0600, written atomically, with a one-line header and an exit-code trailer); `--artifact-cap` (50 MiB) bounds only the command output saved there, not the header and trailer, so the file can exceed it by those two lines. The file then holds the first 50 MiB of output, cut mid-line if need be but never inside a character, and its trailer says `ARTIFACT CAPPED`. You get an excerpt of fixed size whatever the options: the first lines, the last lines and the diagnostic lines with their file line numbers, each row cut at about 160 characters around its match, then `[aw exec] exit N; full output: PATH`. If more diagnostics exist than fit, the excerpt says how many were not shown. Only the first 64 KiB of a line are scanned for diagnostics; the excerpt says how many lines were longer and names the first. Modes pick the diagnostics: `test`, `build`, `diff` (up to 400 changed files, then an exact count of the rest), `lint`, `log`, `search` (matches per file, for lines starting `path:` where the path is an existing file; the other lines are counted as not attributed), `generic`; `auto` (default) chooses from the command name. If the artifact cannot be written, the command still runs and the excerpt says `WARNING: full output was NOT saved`.

`aw inspect ARTIFACT [--lines START:END] [--grep PATTERN] [--max-matches N] [--ignore-case]` reads it back in bounded pieces (default lines 1:100; at most 500 lines, 500 matches, 64 KiB, 2000 characters a line). `ARTIFACT` is the id exec printed or a path inside the artifacts directory; symlinks, other directories and `..` are refused.

`exec` returns the command's own exit code (a signal kill is 128+signal; 127 not found; 126 not runnable), so its exit codes are not the 0/1/2 convention of the other commands; its own refusals (no command, bad limits) are 125. Output is stripped of ANSI sequences and control characters, but secrets are not redacted: treat artifacts as private. They are never deleted automatically. This is an explicit wrapper: output of an agent's built-in tools cannot be intercepted without a provider hook, so agents have to be told to run noisy commands through it.

## Measuring

`report` reads only what the toolkit itself records, the per-task launch ledgers (role, agent, profile). It never reads transcripts and never sends anything anywhere. A saving is claimed only when a measurement backs it, so for the comparison of a single agent against `eco`, `balanced` and `deep` it prints `not measured` for tokens, cost, elapsed time and the baseline until you record numbers yourself. Method: run the same task once per arm in fresh sessions, note each provider's own readout of tokens or usage consumed over the whole run (for Claude Code, `/usage`; the output depends on your version and plan), and compare those figures. `/context` is not a usage measure: it shows only the current context occupancy, so a run that compacts can look cheaper than it was. Running that costs real tokens, so it is yours to approve; the toolkit never runs it.

**Cache-friendly alternative to `opusplan`.** Checked against the official docs ([Claude Code prompt caching](https://code.claude.com/docs/en/prompt-caching.md#switching-models)): each model has its own cache, `opusplan` switches between Opus and Sonnet every time you toggle plan mode, and each switch makes the next request re-read the whole history with no cache hits; the docs advise picking the model at the top of a session. So for a long session that toggles plan mode often, pin one model. `start` with `claude` passes `--model opusplan` itself, which overrides `settings.json`, so pass the model explicitly: `start 25 claude --model sonnet` (or `opus` for hard work). `switch` passes no model flag unless you give `--model`, so it follows `settings.json`. To make plain `claude` sessions pin one model too, run `install-claude-settings --apply --model sonnet`; it keeps a `model` you already set yourself, so edit that value by hand if one exists. Or keep planning and implementing in separate sessions (`start`/`switch` already hand off through a `## Handoff`). Whether `opusplan` is cheaper overall is not measured here: it depends on how often you toggle.

**Context thresholds per provider.** Only Claude Code has an enforced threshold, through the context-guard hook (see [Context budget](#context-budget)). Codex, Antigravity and Gemini CLI have no hook here, so their context size is never read: `aw context --provider codex --tokens N` takes the figure a person or agent reads from `/status` or `/context` and applies the thresholds of [Context policy config](#context-policy-config) to it. Nothing is measured for them.

## Daily use
Most days you run no toolkit command at all. The global rules and skills load on their own in every Claude, Codex and Antigravity session. When you ask for a code change, the agent sizes it with the `task-sizing` skill and tells you the lane in one line: small tasks it just does; normal ones get a `TASK.md`; risky ones get a `TASK.md` with a plan and a **proposed** planner or reviewer, with the exact command, which runs only if you say yes. The table below is what the skill follows, and what you do by hand when you want to steer. Below, `aw` is an alias for `python3 /path/to/agent-workflow-toolkit/scripts/workflow.py`.

**One-time setup.**
1. Run `aw install-global --apply` once per machine, including each remote Orca host.
2. Run `aw bootstrap-project <repo> --apply` once per repo.
3. Fill in the repo's `TODO(agent-workflow)` items, validation commands first, because every agent uses them to check its work.
4. Commit, then run `aw check-project .` until it's clean.

**With Orca, three commands cover the day.** Run them from anywhere inside the repo:
```sh
aw start  T-42 codex "login fails when the session expires"   # new worktree task/T-42 + agent
aw switch T-42 claude                                          # hand the task to another agent
aw review T-42 antigravity                                     # independent review, same worktree
```
- `start` opens one Orca worktree on branch `task/<ID>` and gives the agent your request. The agent's `task-sizing` skill picks the lane: small tasks are just done; normal and risky ones get a task record (an issue, or `docs/agent/tasks/<ID>/TASK.md`).
- In a GitHub repo, give an issue number instead: `aw start 42 codex` opens worktree `issue-42` on branch `issue/42`, and the agent starts by reading the issue and its latest `## Handoff` comment. `aw switch 42 claude` and `aw review 42 codex` work the same way.
- Add `--grill` when the request is still fuzzy: `aw start T-43 claude "rework billing exports" --grill`. Before sizing or coding, the agent interviews you in rounds (the `grilling` skill: numbered questions, each with its recommended answer) until you agree, then writes the decisions into `TASK.md`. Without the skill it runs the same kind of interview from the prompt; `start` tells you when the skill is missing on this host. Leave it off for routine tasks: an interview takes several rounds.
- Let the toolkit pick the provider, model and effort: `aw route fix` prints them, `aw start T-44 --kind fix "login fails"` launches with them. Kinds: docs, content, plan, plan-complex, fix, feature, architecture, review. The table is in `ROUTES` in `scripts/workflow.py` and follows `templates/MULTI_AGENT.md`; it is advisory and makes no model calls. `--agent`, `--model` and `--effort` override it (the output lists what was overridden; overriding the agent drops the table's model). After a failed approach, `aw route <kind> --escalate` shows the next tier up; nothing escalates by itself. Effort is passed to `orca` (which documents `--effort` with `--model`) for `claude`, `antigravity` (both `--effort` in their `--help`) and `codex` (a `-c model_reasoning_effort` config key), checked December 2026; for Gemini CLI, which was not available to check, and for any agent without a model it is shown as advisory. Without `--kind`, `start` is unchanged unless `routing.json` configures the `implementer` role (see Routing config). Role presets: `aw route --role reviewer --preset deep` resolves one of ten roles (default, smol, planner, scout, implementer, reviewer, verifier, reconciler, documentation, deep) under a preset (`eco`, `balanced` (default), `deep`, `custom`), and `aw start T-44 --role implementer` launches with it. Describe the task instead and the toolkit picks smol, default or deep with fixed arithmetic, no model call: `aw route --risk high --components 3` (flags `--ambiguity`, `--components`, `--dependencies`, `--risk`, `--public-interface`, `--failures`; it prints tier, score, signals and why). `aw profiles` shows the presets and the effective role table; see Routing config.
- Before `switch`, ask the current agent to "write the handoff" (the `task-handoff` skill); it ends with `aw release <ID> --handoff <comment URL or HANDOFF.md path> --apply`. Let it finish and close it: `switch` refuses until that release exists and the worktree still matches it (migration: before this, `switch` needed nothing; now an old habit gets a refusal that names the command to run). The new agent reads the task record and its handoff (`TASK.md` and `HANDOFF.md`, or the issue and its `## Handoff` comment), not the old chat.
- Use `review` for risky tasks, or whenever the agent proposes one. A different provider from the implementer is best.
- Add `--dry-run` to see the `orca` command without running it. Each command is one documented `orca worktree create` or `orca agent launch`; the toolkit launches nothing on its own.
- One-time per repo: point Orca's base ref at your integration branch, so tasks start from it: `orca repo set-base-ref --repo path:<repo> --ref <branch>`. Or pass `--base` to `start`.

**What the skill does in each lane** (also what you do by hand without Orca):
| Lane | When | What happens |
|---|---|---|
| Small | Fix, rename, docs, small obvious feature (most tasks) | One agent does it and runs the checks. No task record, no handoff. |
| Normal | Spans sessions or may change hands | GitHub: one issue, claimed with an assignee, branch `issue/<n>`, handoffs as `## Handoff` comments. Local: `TASK.md` and `HANDOFF.md` in `docs/agent/tasks/<ID>/`. Check the objective, scope and acceptance criteria the agent shows you: they matter most. |
| Risky | Security, data, concurrency, architecture | As Normal, plus a plan before code and a **proposed** planner or reviewer; it starts only if you say yes (`aw review <ID> <agent>`). On GitHub the plan is a spec issue split into ticket sub-issues with blocked-by links, which you approve before they are published. When the requirements are unclear, the agent grills you before writing the plan. |

Start a fresh session for each unrelated task.

**At milestones or weekly:**
- When something meaningful lands, update `docs/agent/PROJECT_STATE.md`.
- Skim the metrics line in recent handoffs. Route away from a provider that keeps needing rework on a kind of task, comparing similar tasks only.
- After upgrading a CLI, run `aw check-global` (it also reports the Claude settings). After editing `global/AGENT_RULES.md`, run `aw plan-global` then `aw install-global --apply`.

**Rules of thumb:**
- Default to one agent. Add a planner or reviewer only when you can name the risk it guards against.
- Use one task per worktree and branch. Run agents in parallel only on tasks that touch different files.
- If an agent fails the same way twice, stop. Sharpen `TASK.md` or try another provider rather than retrying.

## Ownership and handoffs
`start` and `switch` take a **lease**: one record per task and repository under the state dir (`owners/`, mode 0600) naming the agent, model, effort, worktree and launch outcome. One writer per task and per worktree: a second `start` or `switch` is refused (exit 2) with the active owner, `session reference: not recorded` and the recovery steps. A writer gives its lease up with `aw release <ID> --handoff <ref> --apply`, run last, after it writes the handoff. `release` records a stamp of the worktree and the handoff. `switch` checks that the lease is released, the worktree still equals the stamp and the handoff is unchanged, and only then takes a new lease and launches into the path it checked (`path:<git toplevel>`, not the selector you typed); the takeover prompt says what aw checked. Whether an agent is alive is never probed: an unknown state means "still writing", so a record left by an aw that died mid-launch, or a launch where `orca` exited non-zero, stays active until someone runs `release`. aw does tell one thing: a launch it is making right now (see **A launch in progress**). Dry runs read the records and write nothing. A task with no record at all passes `switch` if its local `HANDOFF.md` names the current state (labelled `verified by content`); a GitHub issue task needs one `aw release` first.

**What is checked**
- **The stamp:** branch, HEAD and, when the worktree is dirty, a fingerprint of the tracked changes (worktree and index separately), the bytes of untracked files that are not ignored, and tracked files that `git status` hides (`assume-unchanged`, `skip-worktree`) and that exist on disk. The handoff file itself is left out. More than 256 MiB of uncommitted content is refused. **Not checked: ignored files, and dirt inside submodules** (a submodule at a different commit is). A tracked file marked `assume-unchanged` or `skip-worktree` that exists on disk makes the worktree count as dirty even when `git status` is clean (fail closed): the handoff must then say `dirty:`.
- **A local handoff** is a handoff file (the template's `HANDOFF.md`) inside the worktree: a regular file of at most 64 KiB, not a symlink and not reached through one. It is read again, as such a file, at `switch` and `status`, and its sha256 must match. It must follow one grammar, and nothing else in the text counts: exactly one `HEAD:` field whose value starts with the commit SHA (`HEAD: <sha>`, or `HEAD: <sha> dirty: <files>` when the worktree has uncommitted changes, and only then), and when the worktree is on a branch, exactly one `branch:` field naming it (`Worktree / branch: <path> / <branch>`; a detached HEAD needs none). The labels may be bold or in backticks. A handoff written before this grammar, with only a bare SHA somewhere in the text, is refused until it is rewritten. It may name an ancestor of HEAD only if the handoff file is the sole path changed since (a changed submodule commit counts as a path); rename detection is off, so a file renamed into the handoff still shows its removed source.
- **A GitHub handoff** is `https://github.com/<owner>/<repo>/issues/<n>#issuecomment-<id>` for this task's issue, and `<owner>/<repo>` must be the repository of the remote named `origin` (host `github.com` or a subdomain such as an SSH alias; no other remote is consulted). This is checked at `release` and again at `switch`, from the configured URL. **It is attested, not read:** aw makes no network call, so the comment's existence and content are vouched for by the releasing agent. The takeover prompt says so.
- **Which checkout:** each command resolves its target once, from one git call, to the git toplevel, its device and inode (the worktree's identity; it changes if a volume is remounted) and the real path of the common git directory (the repository's identity, the same from every linked worktree of it). A submodule, a separate-git-dir checkout and a bare repository are each their own repository, with their own records. The record name, the budget scope, the prompt, the role defaults and the launch path all come from that one result, and a launch goes to `path:<toplevel>`, not to the selector typed. `status` and `switch` decide with the same function and the same arguments, so `status` never says `yes` where `switch`'s ownership check refuses, and the reasons are the same (the lease is for another worktree, another task holds this checkout, the branch, HEAD or uncommitted changes differ, the handoff changed). `release` refuses a checkout that is another worktree's lease or another task's, as `switch` would. A re-release that changes nothing but the clock is a no-op.
- **A launch in progress:** `start` and `switch` reserve the budget, then take a lock (`owners/<record>.launch`, mode 0600, never deleted) and keep it from writing `launch: pending` until the outcome is recorded. While it is held, `release`, `--force` and another `switch` or `start` of that task are refused ("is being launched by another aw process right now"; `status` and `sessions` show `launch pending (aw is launching it now)`); wait for it. A lease still `pending` with no one holding the lock shows `launch pending (aw stopped during the launch)`: the launcher died, and `aw release` recovers it without `--force`. **Where Python has no `fcntl` (Windows), this lock is skipped**: a pending lease cannot be told from a live launch, so this protection does not apply, and the ledger and record locks fall back to a lock file created exclusively (a stale one is removed by hand; the refusal names it after 30 s).
- **The handoff a `switch` took over from** is part of its lease. Once that launch has started, `release` refuses the same handoff again, so the new writer has to write its own: a local file is the same by its sha256, wherever it lives, and a GitHub comment by its numeric ID, however the URL is spelled (case, leading zeros). A takeover whose launch never started may be released again with that handoff, and `release` without `--handoff` reuses it.
- **A failed forced launch:** a `start` or `switch` run with `--force` has no handoff to release from, so if `orca` exits non-zero aw tells you to rerun the same command with `--force`, not to run `release`.
- **Records:** every record is checked on read and before write, and one that fails is refused cleanly (exit 2): handoff kind against its fields (a local one has a digest and an absolute path, a GitHub one a comment URL), worktree against key, timestamps in range and in order. A record belongs to its task and repository: `42` and `issue-42` share a file name, and one is never read, replaced or released as the other. A record is read without blocking on a FIFO, worktree keys are `device:inode` in canonical decimal, a stored time outside the calendar prints as `invalid time` instead of failing the command, and a record at its 64 KiB limit drops its oldest history entries to fit, so the tool never writes a record its own reader rejects. Records written by earlier builds of this branch may fail the stricter reader.
- **Git is run safely:** the git calls of the ownership code (checkout identity, stamp, origin, worktree list) run under one sanitized environment: no program the checkout's own config names (fsmonitor and hooks off; every filter driver defined in its local or worktree config, or in a file those include, emptied whatever its name; no textconv or external diff in the fingerprint), and the caller's `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>` and `GIT_CONFIG_VALUE_<n>` (and a few like them) dropped. The stamp reads no submodule contents, but the ancestor-HEAD diff reports a changed submodule commit whatever the config says. **Filters from your global or system git config still run, including those a global `includeIf` pulls in for this repository.**
- **Recovery commands** aw prints quote every argument for a shell and keep a `name:` or `id:` selector as given.
- **`start` is refused** in a submodule, a separate-git-dir checkout or a bare repository (its git directory is not `<main checkout>/.git`, so the repository root `start` works from cannot be derived); use `aw switch --worktree path:<dir>` there.
- **`start` and the new worktree:** a `start` lease has no worktree until its launch returns, so it records the worktrees that existed (up to 64). Until it is bound, a `switch` of another task into a worktree that is not on that list is refused, and so is any unbound switch when the list could not be made. The lease binds only to a checkout of the same repository that did not exist when the start began, is not held by another task, and is on the branch the start asked for (or that name plus a numeric suffix, only when the name was already taken); the branch and HEAD recorded are the ones seen there. Otherwise it stays unbound and aw prints the `release` that fixes it. An interrupted `start` or `switch` is shown as `launch pending (aw stopped during the launch)`; a lease made by `release` shows `launch none`.

| Path | Level |
|---|---|
| `aw start` and `aw switch` against a lease aw took (same task, or same worktree) | **supported**: enforced under a lock, exit 2 |
| `aw review` | **advisory**: a reviewer is not a writer and is never fenced; reviewers are told not to edit and aw cannot stop them |
| A launch still running when a second command tries `release`, `--force` or `switch` | **supported** where Python has `fcntl` (a lock held by the launcher); **unavailable** without it |
| `workflow run --apply` | **supported** one way: refused up front if a target worktree has an active lease. Its own launches take no lease, and `aw switch` into a worktree a run is using is **unavailable** |
| Agents started outside aw (Orca UI, `orca agent launch`, `worker-start`, a bare CLI) | **unavailable**: invisible to aw (`orca agent list --worktree <sel>` shows them) |
| Context-guard hook | **advisory**: it only tells the agent to release, then switch; enforcement is in `release` and `switch` |
| Codex, Antigravity, Gemini | **advisory**: no hook; the `task-handoff` skill or a person runs `release` |
| Whether the old process stopped | **manual**: aw cannot tell. `release` is unauthenticated, so the stamp is the check: `switch` detects a change up to the moment of launch, not edits made afterwards |

- **`--force`** (on `start` and `switch`) replaces an active lease without a handoff. It needs stdin on a terminal and a controlling terminal (`/dev/tty`) where you type the task ID back; an agent shell has none and gets a refusal. This is **advisory**: a process could allocate its own pty. The old lease moves to history as `forced`.
- **Crashed owner:** check `git status` in the worktree, write or confirm the handoff, run `aw release <ID> --worktree path:<wt> --handoff <ref> --apply`, then `aw switch`.
- **`aw sessions`** lists records (`--all` for every repository, `--history`, `--json`) with a staleness label (`worktree missing`, `idle over 24h`); labels only, nothing acts on them. **`aw status`** shows one task's owner, whether the handoff still matches the worktree (the verdict `switch` would reach: `yes`, `no` or `unknown`, with the reason; exit 1 only for `no` or an unreadable record), context (with `--session K`), the budget count and the cache line (`unavailable`). `unknown` means there is nothing to compare: no record, a record released without a handoff, a lease still active, or git state that cannot be read. It is not a promise that `switch` would proceed (`switch` still refuses a checkout another task holds, where `status` for a task with no record says `unknown`). JSON `owner` has a boolean `launching` (also in `sessions --json`), true while the launch lock is held. Text is escaped (`\xNN`) and JSON is ASCII.
- **Recorded:** task ID, repo and worktree paths, branch, HEADs, the fingerprint, agent/model/effort, times, the handoff path or URL and its sha256, and for a `start` lease the keys of the worktrees that existed. **Never recorded:** your request text, transcripts, handoff or comment bodies, environment values. The session/handle ID is not recorded (`session reference: not recorded`).
- **Limits:** ownership is **advisory**: aw cannot prove the old process stopped, `release` is unauthenticated, the state dir is trusted as writable (a record edited by hand that passes the format check is believed; nothing is signed), and `switch` detects a change only up to the moment of launch, not edits made afterwards. Nested repos and Orca child worktrees are separate owners. Agents started outside aw are invisible to it. Records are runtime state like the budget ledger: no backup and no `restore`, since restoring could revive a stale lease.

## Tasks on GitHub
When `bootstrap-project` finds a remote on github.com (or you pass `--tracker github`), tasks live in the repo's GitHub issues instead of `docs/agent/tasks/`:

| Thing | On GitHub |
|---|---|
| Task | One issue: objective, scope, acceptance criteria as a checklist, validation commands |
| Big feature | A spec issue; its tickets are **sub-issues**, each a thin vertical slice that fits one fresh session |
| Order | Native **blocked-by** links. The frontier is every open ticket whose blockers are closed and that has no assignee |
| Owner | The assignee (`gh issue edit <n> --add-assignee @me`) |
| Handoff | A comment that starts with `## Handoff`, with the HANDOFF fields; the newest one is current |
| Branch | `issue/<n>`; the PR says `Closes #<n>` |
| Triage | Labels `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix` |

Bootstrap writes `docs/agents/issue-tracker.md` (the `gh` commands, including sub-issues and blocked-by) and `docs/agents/triage-labels.md`, and an `## Agent skills` section in the managed block. Those are the paths Matt Pocock's skills read, so after `aw install-extras --apply` you can also use them directly:
- `/to-spec`: turn the conversation into a spec issue.
- `/to-tickets #<spec>`: split it into tracer-bullet sub-issues with blocked-by links. You approve the breakdown first.
- `/triage`: walk unlabeled issues to `ready-for-agent` and the other states.
- `/implement #<n>`: do one ticket (it uses the `tdd` and `code-review` skills when they are installed).

Then `aw start <n> <agent>` on any frontier ticket, one worktree each. Bootstrap makes no network calls, so create the labels once yourself: `gh label create ready-for-agent --force`, and the same for the others. The sub-issue and blocked-by flags need `gh` 2.94 or later; `issue-tracker.md` lists the `gh api` fallback for older versions.

Repos without a GitHub remote keep the file-based tasks. Moving an existing repo over is safe: rerun `bootstrap-project`. Existing `docs/agent/tasks/` stay, and bootstrap tells you about any line in your AGENTS.md that still points there.

## Global install: preview, apply, verify, revert
Global files belong to one machine. On every host that runs agents (your laptop, each remote Orca worker, CI runners if you want them there), clone this repo and run the commands there. Each host is verified separately.

```sh
$W plan-global                                   # 1. preview, writes nothing
$W install-global --apply                        # 2. apply after reviewing the preview
$W check-global                                  # 3. expect "current" for every target
```
With `claude`, `codex` and `agy` on `PATH`, this writes `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md` and `~/.gemini/GEMINI.md`, and the skills into `~/.claude/skills/` and `~/.agents/skills/`. Running install again changes nothing. After you edit `global/AGENT_RULES.md`, run `plan-global` to see the diff, then `install-global --apply`.

**Check what each CLI actually loads** (run these yourself; the model-backed ones use your quota):
- Claude Code: in a session, `/context` lists *Memory files* (expect `~/.claude/CLAUDE.md`). `/memory` opens them.
- Codex CLI: start `codex` in any directory and ask "List the instruction files and global rules you were given." This is a normal billed request.
- Antigravity: the app lists loaded rules under *Settings > Projects > Customizations*. The docs name no CLI command for this, so in `agy` ask "List the rule files you were given" (a billed request).
- Gemini CLI: `/memory show` prints the concatenated context; `/memory reload` re-reads it.

**Revert:**
- `$W uninstall-global --apply` removes only the managed block. A file that contained nothing but the block is deleted. Skill files it installed are deleted; files you added to a skill directory stay.
- Or `$W restore <backup-id> --apply`. The id is printed after each `--apply` and listed by `$W backups`.

Backups are kept in `~/.local/state/agent-workflow/backups/<UTC timestamp>/`, or under `$XDG_STATE_HOME` or `$AGENT_WORKFLOW_STATE_DIR` when set. Each one has a `manifest.json` with the original paths and checksums. `restore` refuses when a file changed after the backup, unless you pass `--force`.

### Safety rules the script enforces
- It edits only text between `<!-- BEGIN agent-workflow:… -->` and `<!-- END agent-workflow:… -->`. Everything else, including line endings, stays byte for byte.
- `uninstall-global` removes the block and the one blank line install added before it. A file that ended in a newline comes back byte for byte; a file without a final newline gets one.
- Writable targets are checked before anything is written. If a write still fails, the files already changed are rolled back.
- `restore` refuses a path that has since become a symlink or gained hard links.
- Writes are atomic (temp file + rename) and keep the file's permission bits. It never uses chmod on your files, sudo, network access, or edits to `settings.json`/`config.toml`.
- **It refuses rather than guesses.** Each refusal names a fix:
  - malformed, duplicate or nested markers
  - a block edited by hand (`--force-modified` to replace it)
  - a symlinked target (`--follow-symlinks`)
  - hard links
  - files that aren't UTF-8
  - a missing CLI home directory
  - a non-empty `~/.codex/AGENTS.override.md`
  - Gemini `context.fileName` without `GEMINI.md`
  - `GEMINI_CLI_HOME` set
  - unparseable Gemini settings
- If any target is refused, nothing is written to any target.
- It reads only the Gemini `context.fileName` key and checks for override and policy files. It never prints unrelated file contents.

## Skills
Two model-invoked skills in [skills/](skills/), written in the cross-tool Agent Skills format (`SKILL.md` with `name` and `description`). Only their one-line descriptions sit in context; the body loads when the agent picks the skill.

| Skill | Fires when | What the agent does |
|---|---|---|
| [`task-sizing`](skills/task-sizing/SKILL.md) | A request to change code; the task grows; an approach fails twice | Picks small / normal / risky from risk, span and whether "done" fits in one line. Normal: one GitHub issue (drafted and shown to you before it is published), or `docs/agent/tasks/<ID>/TASK.md` and `HANDOFF.md` from the repo's templates. Risky on GitHub: a spec issue split into blocked-by sub-issues. Risky: also writes the plan first, then launches a planner or reviewer itself when the risk justifies it, ideally another provider, through Orca (`aw review`, `aw start`, `aw switch` or `orca agent launch …`). **That standing permission never covers pushing, merging or publishing.** |
| [`task-handoff`](skills/task-handoff/SKILL.md) | Stopping, switching agent or session, clearing context, taking over | Writes the handoff from git facts (not memory), as a `## Handoff` issue comment or `HANDOFF.md`, or takes a task over: checks out the recorded HEAD, reruns the listed checks, continues from Pending actions. |

The global rules carry one line pointing at each skill, so the agent reaches for them even when the description alone wouldn't fire.

**Where they are installed** (one copy per directory, shared directories handled once):

| CLI | User skill directory |
|---|---|
| Claude Code | `~/.claude/skills/` (or `$CLAUDE_CONFIG_DIR/skills/`) |
| Codex CLI, Antigravity, Gemini CLI | `~/.agents/skills/` (the cross-tool location; created if missing) |

Each installed skill directory gets a `.agent-workflow.json` marker recording the checksum of every file written. That is how install, check and uninstall know what they own:
- A same-named directory without the marker (your own skill, or another tool's) is refused, and nothing is written anywhere.
- A skill file edited after install is refused unless `--force-modified`.
- A `~/.claude/skills/<name>` symlink into `~/.agents/skills/<name>` is accepted and left in place; the real files are managed in `~/.agents/skills/`.
- Uninstall deletes only the files in the marker. The backup and `restore` work as for the rules block.

### Optional third-party skills
`start --grill` and the Risky lane use the `grilling` skill from [mattpocock/skills](https://github.com/mattpocock/skills) when it is installed; `grill-me` is its `/grill-me` shortcut. In GitHub repos the Risky lane also uses `to-spec` and `to-tickets`, and `triage`, `implement` and `setup-matt-pocock-skills` are there for you to call. The toolkit doesn't ship them; without them the skills follow `docs/agents/issue-tracker.md` directly. To add the ones a skill directory lacks:
```sh
aw install-extras            # dry run: shows what is missing and the exact command
aw install-extras --apply    # runs it
```
It runs `npx --yes skills@1.7.6 add mattpocock/skills --global --yes --agent <claude-code|codex> --skill …` once per skill directory that is missing something, and never reinstalls a skill that is already there. `claude-code` writes `$CLAUDE_CONFIG_DIR/skills` or `~/.claude/skills`; `codex` writes the shared `~/.agents/skills`. The `skills` CLI is pinned; the skills themselves come from the repo's default branch. It needs Node.js (`npx`) and network access, and isn't covered by the toolkit's backups: remove a skill with `npx skills remove --global <name>`.

**Check they load:** run `/skills` in Claude Code, Codex and `agy`, and expect `task-sizing` and `task-handoff`. To try them, ask for a one-line rename (expect "small", no files), then for an auth change in a bootstrapped repo (expect a `TASK.md` with `Risk: high` and a proposed reviewer, nothing launched). The skills need the repo's `docs/agent/templates/` (from `bootstrap-project`) to create task files; without them, the agent keeps a short plan in chat.

## How each CLI loads instructions (and why the files look like this)
Checked against the official docs (antigravity.google/docs/rules and /customization-discovery for Antigravity) in December 2026. Versions installed on the authoring host: Claude Code 2.1.345, Codex CLI 0.170.0, Antigravity CLI 1.6.0, Orca 1.4.312. **Gemini CLI was not installed, so its behavior is from the docs only.**

| CLI | User-level file | Project files |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` (or `$CLAUDE_CONFIG_DIR/CLAUDE.md`) | Loads `CLAUDE.md` / `.claude/CLAUDE.md` / `CLAUDE.local.md`, and `@path` imports (relative to the importing file, max 4 hops, ignored inside code fences). Recent versions read `AGENTS.md` **only when no CLAUDE.md exists**. |
| Codex CLI | `~/.codex/AGENTS.md` (or `$CODEX_HOME/AGENTS.md`) | Reads `AGENTS.md` from the git root down to cwd, one file per directory. `AGENTS.override.md` **replaces** `AGENTS.md` at the same level. Stops at 32 KiB by default. There is no import syntax. |
| Antigravity (`agy`) | `~/.gemini/GEMINI.md` (also `~/.gemini/AGENTS.md` and `~/.gemini/config/…`), always on | Reads `AGENTS.md`, `GEMINI.md` and `.agents/rules/*.md` in the workspace folder and its parents up to the repo root; **not in subfolders**. Each file is truncated at 24,000 bytes, and all rules share a 20,000-token budget. |
| Gemini CLI | `~/.gemini/GEMINI.md` | Hierarchical `GEMINI.md` files with `@file.md` imports. `context.fileName` in settings can change the names. |

Here is what follows from that:
- `AGENTS.md` is the single canonical project file. Codex and Antigravity read it natively.
- `CLAUDE.md` contains a managed block with `@AGENTS.md`. A `GEMINI.md` adapter (`@./AGENTS.md`) is only for Gemini CLI, so it is opt-in (`--adapters claude,gemini`). Antigravity would read both files.
- Because a CLAUDE.md exists, Claude doesn't also load AGENTS.md natively, so nothing loads twice under default settings.
- If you set Gemini `context.fileName` to include `AGENTS.md`, bootstrap skips the GEMINI.md adapter, and `check-project` warns if both exist.
- The global rules are inlined, not imported. Each user-level file then works without relying on import approval prompts or symlink handling.

## Project bootstrap
`bootstrap-project` finds the git root and looks at the existing instruction files, docs, ADR directories, CI and build files. It then proposes **only additive** changes. It never overwrites a file, moves source, touches dependencies or CI, or commits.

### New repository
```sh
mkdir my-app && cd my-app && git init
$W bootstrap-project .            # preview
$W bootstrap-project . --apply    # AGENTS.md, CLAUDE.md, docs/agent/*
```
Then fill in every `TODO(agent-workflow)`, the validation commands first, and run `$W check-project .` until it shows no warnings. Commit the files.

### Established project
```sh
cd existing-project
$W bootstrap-project .            # read the notes: they describe what exists and what will be reused
```
- **`AGENTS.md` exists:** a small managed block linking the agent docs is appended (skipped when it already links them). Adapters are added only where no import of AGENTS.md exists yet.
- **Only `CLAUDE.md` exists:** no second canonical file is created. Bootstrap links the docs from CLAUDE.md and tells you how to migrate. To share the rules with Codex and Gemini:
  1. Move the shared rules into `AGENTS.md` yourself.
  2. Keep only Claude-specific notes in `CLAUDE.md`.
  3. Rerun bootstrap. It appends the `@AGENTS.md` import.
- **An architecture doc exists** (`ARCHITECTURE.md`, `docs/ARCHITECTURE.md`, `docs/architecture*`): it is linked rather than duplicated. ADR directories are reported so you can link them from the architecture doc.
- **`CLAUDE.md` or `GEMINI.md` is a symlink to `AGENTS.md`:** it is left as it is.
- Detected Makefile targets and `package.json` scripts are listed in the new AGENTS.md as *"detected, nothing run or verified"* for you to confirm.

**Monorepos:** run bootstrap once at the root. Put module-specific rules in a short `AGENTS.md` inside the module and list it in the root AGENTS.md. Codex loads nested files natively, and Claude reads them when it works in that directory. Antigravity only loads them when the module is the workspace folder, so open it there or rely on the pointer in the root file. Keep the root file small.

### Project docs
| File | Changes when |
|---|---|
| `AGENTS.md` | Conventions or validation commands change |
| `docs/agent/PROJECT_STATE.md` | A milestone lands (not per task, so it is not a hot shared file) |
| `docs/agent/ARCHITECTURE.md` | Components, invariants or decisions change (one line per decision, linking the ADR or PR) |
| `docs/agent/tasks/<ID>/TASK.md`, `HANDOFF.md` | Local tracker: per task, on the task's branch (`new-task` fills in the base commit and branch) |
| `docs/agents/issue-tracker.md`, `triage-labels.md` | GitHub tracker: when your issue conventions or label names change |
| `docs/agent/REVIEW_CHECKLIST.md` | Rarely |
| `docs/agent/templates/` | Local tracker: blank TASK and HANDOFF forms, so collaborators don't need this toolkit |

`--with-multi-agent` also copies [templates/MULTI_AGENT.md](templates/MULTI_AGENT.md) into the repo. Add it only if the project uses several agents.

## Agents, routing and Orca
[templates/MULTI_AGENT.md](templates/MULTI_AGENT.md) has:
- the manual routing policy (effort by risk, escalation rules)
- your starting provider preferences: Gemini for discovery and content, Claude for complex implementation, Codex for focused implementation and review. These are advisory: any provider can take over.
- four short launch prompts: planner, implementer, reviewer, takeover
- the measurement method

Every prompt points to the task record (`<TASK>`: the issue or `TASK.md`) and reports in the one HANDOFF format (`<REPORT>`: an issue comment or `HANDOFF.md`); `aw prompt` fills both from the task ID.

### Using it from Orca (Antigravity included)
Orca already knows Antigravity: `orca agent installed` lists it with the ID `antigravity`, next to `claude` and `codex`. Nothing in Orca needs configuring. The global rules reach every agent Orca starts on this machine because each CLI loads its user-level file, and the project rules travel with each worktree.

- **From a terminal:** `aw start`, `aw switch` and `aw review` (see [Daily use](#daily-use)). They build these calls:
  ```sh
  orca worktree create --repo path:<repo> --name T-42 --branch task/T-42 --agent antigravity --prompt "Task T-42: <request> …"
  orca agent launch --worktree name:T-42 --agent claude --prompt "$($W prompt takeover T-42)"
  orca agent launch --worktree name:T-42 --agent codex  --prompt "$($W prompt reviewer T-42)"
  ```
  The role prompts come from the repo's `docs/agent/MULTI_AGENT.md` when it defines them, otherwise from `templates/MULTI_AGENT.md`.
- **In the app:** open a worktree, start a new agent tab, pick the agent and type the request in plain words. The skills do the rest. To hand over, type "Take over task T-42"; to review, paste `$W prompt reviewer T-42`.

The `orca` flags come from `orca worktree create --help` and `orca agent launch --help` (Orca 1.4.312). The tests run `start`, `switch` and `review` against a fake `orca`; no real worktree or agent was launched while building them. To make Antigravity your default agent, use Orca's settings: the CLI shows Claude as the default but has no command to change it. In fish, `$(…)` needs fish 3.4 or later; otherwise use `(…)`.

Without Orca, use plain `git worktree add` with the same prompts. Either way: one worktree and branch per task, and a `HANDOFF.md` before switching provider. Global rules exist only on hosts where you installed them.

The toolkit calls no model, paid API or MCP. Only `start`, `switch`, `review`, `doctor` and `workflow run --apply` call Orca, when you run them. `doctor` and applied workflows also run `orca agent installed`, which can reach a remote host when `ORCA_ENVIRONMENT` or `ORCA_PAIRING_CODE` is set or a worktree selector names an SSH or WSL host. Beyond Orca, `install-extras --apply` and `review --after-ci` (through `gh`) touch the network. Without Orca the workflow is the same, with `git worktree add` and your terminals.

### Review limits config
Optional JSON files set how many review rounds each complexity gets and the stagnation window. Order, lowest first: built-in defaults, global `~/.config/agent-workflow/review.json` (`$XDG_CONFIG_HOME` if set), project `<repo root>/.agent-workflow/review.json`. The project wins per key; a missing file changes nothing.
```json
{"version": 1, "rounds": {"complex": {"initial": 1, "followups": 2}}, "stagnation": 3}
```
- Complexities: `simple`, `medium`, `complex`, `critical`; `initial` and `followups` are non-negative integers, and positive `followups` need a positive effective `initial` (a default of 0 counts, so `simple` needs both); `stagnation` is a positive integer. Unknown keys, wrong types, invalid JSON or a file over 64 KB are refused (exit 2).
- The limits apply only through the bounded flow: `aw review-gate`/`review-record`, or `aw review <id> <agent> --base <sha> --complexity <level>` (a bare `aw review <id> <agent>` on a fresh task keeps its old behaviour and ignores them). The files are read only when a task's review state is first created; later edits do not change an existing review. Budgets and escalation are not configurable here.
- Claude Code, Codex, Gemini CLI and Antigravity all go through the same `aw review-gate`/`review-record`, so one file covers them. The project file reaches a new worktree only if it is committed (an untracked file is not copied); the global one stays on the host.

### Context policy config
An optional `context.json` sets the context thresholds per provider and per model. Order, lowest first: built-in defaults, global `~/.config/agent-workflow/context.json` (an absolute `$XDG_CONFIG_HOME` if set, else an absolute `$HOME/.config`; a relative or `~` value is ignored, there is then no global layer, for the hook and `aw context` alike), project `<repo root>/.agent-workflow/context.json`, then the env vars `AW_CONTEXT_WARN` (`warn`), `AW_CONTEXT_BLOCK` (`compact`; `0` turns the Stop block off) and `AW_CONTEXT_STEP` (`step`), which apply to provider `claude` only. Within one file: `default`, then `providers.<p>`, then `providers.<p>.models.<model>` (a model matches only by its exact id). `aw context` prints `thresholds:` with the source of each value and `ignored:` with each rejected project value.
```json
{"version": 1,
 "default": {"warn": 150000, "compact": 180000, "handoff": 200000, "step": 50000,
             "idle_minutes": 240, "base_drift": 20, "max_compactions": 1},
 "providers": {"codex": {"warn": 120000, "models": {"gpt-6.3-astra": {"compact": 250000}}}}}
```
- Keys (all whole numbers; the same keys at every level, plus `models` under a provider): `warn` (the hook's advisory line), `compact` (the maintenance line; for Claude the Stop block, because an agent cannot run `/compact` itself), `handoff` (above it compaction is no longer offered), `step`, `idle_minutes`, `base_drift` (commits behind the base), `max_compactions` (0 to 100 per session). The values above are the defaults, which keep the previous 150k/180k behavior. Providers: claude, codex, antigravity, gemini. Unknown keys, duplicate keys, wrong types, out-of-range values, invalid JSON, a non-regular file or a file over 64 KB are refused by `aw context` (exit 2, naming the file, never its content); the hook skips such a layer silently and uses the lower ones, so a broken file never turns the guard off.
- **The project file can only tighten.** It is untrusted (a cloned repo): a value counts only if it is at most the user's value (built-in plus global) and at least half of it. A raise or a lower value is listed under `ignored:`. The project file never disables anything, is never read through a symlink (nor in a symlinked `.agent-workflow`), and never supplies env. The global file may be a symlink to a regular file. The hook finds the project file through `$CLAUDE_PROJECT_DIR` without calling git, so a session started in a subdirectory gets no project layer.
- `aw context` reads the size from `--tokens N`, or for Claude from `--transcript PATH` (the size, model and last timestamp of the transcript's tail; no transcript text is printed). `--transcript` alone implies `--provider claude`. A malformed usage record in the transcript counts as unavailable (nothing from it is printed); the hook treats it the same way and stays silent. This is stricter than before: token counts that are not whole numbers (a numeric string such as `"190000"`, a float) are now ignored, where the hook used to coerce them. Without a size it prints `unavailable (...)` and continues with the higher-priority checks, so it exits 0 unless one of them (task switch, quota, stale signal) fires. It never reads another CLI's session files. `--session KEY --apply` records the observation (tokens, branch, HEAD, compactions) in the state dir, mode 0600; without `--apply` nothing is written. The baseline (branch and HEAD, kept as one pair) moves only while the session still matches it: after a `task_switch` or `head_drift`, or when git cannot be read, `--apply` keeps both recorded values (a detached HEAD records no branch), so the session stays stale until you use a new `--session` key. A model id is 1 to 200 characters without whitespace, in the config, `--model` and the transcript alike. Where the platform cannot open a path without following symlinks relative to a directory descriptor, the project `context.json` is not read: an existing one is refused (`aw context`, exit 2) or skipped (the hook). The state directory `context/` and the file must be plain (a symlink, FIFO or malformed file is refused with exit 2: remove it). Git signals run with lazy fetching and every transport disabled, so a dry run never fetches or changes the repository.
- Decision table, first match wins; every `why:` line cites its numbers:

| # | Condition | Strategy |
|---|---|---|
| 1 | the branch differs from the recorded one (`task_switch`) | `checkpoint_fresh` |
| 2 | the provider's entered quota (`aw usage`) is exhausted | `provider_transfer` if another authorized provider has room, else `checkpoint_fresh` |
| 3 | `head_drift` (the recorded HEAD is not an ancestor of HEAD), `base_drift` (`HEAD..<base>` has `base_drift` or more commits; `--base`, else `origin/HEAD` if it resolves locally) or `idle` (Claude transcript idle for `idle_minutes`) | `checkpoint_fresh` |
| 4 | context size unavailable | `continue` |
| 5 | tokens >= `handoff` | `checkpoint_fresh` |
| 6 | tokens >= `compact` | `compact`, but `checkpoint_fresh` if the provider has no compaction command, `max_compactions` is reached, or compaction was already recommended on this climb without the context dropping below `warn` |
| 7 | otherwise | `continue` (finish the current step from `warn`) |

- Exit codes: 0 for `continue`, 1 for any other strategy (a pending action), 2 refused (bad flags, bad config in either layer, bad state file, unknown provider). Recording does not change them. `aw context` only recommends: it launches nothing, and `route`, `start`, `switch`, `review` and `workflow` never read `context.json`. Signals need a recorded observation; without one `task_switch` and `head_drift` are `unavailable` and count as not fired. Git signals are local only (no fetch).

### Routing config
Optional JSON files change the role presets. Order, lowest first: the built-in preset table, global `~/.config/agent-workflow/routing.json` (`$XDG_CONFIG_HOME` if set), project `<repo root>/.agent-workflow/routing.json`, then `--agent`, `--model` and `--effort`; the winner is chosen per field, and `sources:` in `aw route` output names it. `preset` is chosen the same way (`--preset`, project, global, `balanced`). A top-level `roles` object (same entry shape as `presets.<p>.<role>`) applies under every preset, so a writer/reviewer choice survives `--preset`; per field, highest first: flag, project `presets.<active>.<role>`, project `roles.<role>`, global `presets.<active>.<role>`, global `roles.<role>`, built-in.
```json
{"version": 1, "preset": "balanced",
 "presets": {"custom": {"implementer": {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"},
                        "reviewer": {"effort": "high"}}}}
```
Who writes and who reviews, in any direction (here Codex writes, Claude reviews), for every project:
```json
{"version": 1, "roles": {
  "implementer": {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
  "reviewer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}}}
```
- Keys: `version` (the integer 1), `preset`, `roles.<role>`, `presets.<eco|balanced|deep|custom>.<role>` with `provider` (claude, codex, antigravity, gemini), `model` and `effort` (a token without whitespace, or `null` for the provider default). A role that changes `provider` drops the built-in model and effort unless it sets its own. Unknown keys, wrong types, duplicate keys, invalid JSON, a non-regular file or a file over 64 KB are refused (exit 2) naming the file and key.
- `aw profiles` lists the presets and the effective table (`from`: preset, global or project). `aw profiles --use deep` is a dry run; `--apply` writes `preset` to the global file (`--project`: the project file), backs it up (`aw backups`, `aw restore <id> --apply` undoes it, also removing a directory it created) and rewrites the file as indented JSON with its key order kept. It refuses a symlink or hard link.
- Presets pick *which model*; budget `--profile` (also eco, balanced, deep) limits *how many launches*. They are independent. `aw route <kind>`, `aw start --kind` and `workflow run` use the fixed table and never read this file (so graph `implementer`/`reviewer` tasks do not follow it either).
- A role is *configured* when a config layer (not the built-in table) sets it for the active preset; `aw route --role R` prints `configured: yes|no`. Only then do `aw review <ID>` (role `reviewer`), `aw switch <ID>` (`implementer`) and `aw start <ID>` with no agent or words (`implementer`) default to it, printing a `Role ...` line. Flags win; naming a different agent than the configured provider keeps that provider's defaults. A missing file, or one that only sets `preset`, leaves every command as before, and without an agent and no configured role `aw review`/`aw switch` refuse (exit 2). An invalid `routing.json` in either layer refuses `review`, `switch` and non-`--kind` `start` before anything launches: correct the file or move it aside.

## Tests and demo
```sh
python3 -m unittest discover -s tests -v   # 84 tests, temp dirs + fake HOME, never your real config
sh examples/run_demo.sh                    # every command on throwaway fixtures
```

## Known limitations
- **Review limits config is read once per task.** Editing `review.json` does not change a review that already has state; delete the state or start a new task. Per-complexity budgets and escalation are not configurable.
- **The GitHub flow was not run against a real repository.** Tests cover detection, bootstrap, prompts and the `orca` commands; no issue was created. The `gh` flags in `issue-tracker.md` (`--parent`, `--blocked-by`, `--add-sub-issue`, `--add-blocked-by`) were checked against `gh` 2.102 help output only. A bare number (`42`, `#42`) is now always read as an issue, so it can no longer be a local task ID.
- **Skill discovery paths:** Claude Code's `~/.claude/skills/` and Antigravity's `~/.agents/skills/` (agy 1.6.0 changelog) were checked on the authoring host. Codex reading `~/.agents/skills/` follows its docs (older Codex versions read `~/.codex/skills/`); Gemini CLI is unverified. Check with `/skills`.
- **`install-extras` was tested against a fake `npx`.** Its flags come from the `skills` 1.7.6 docs, and the user-level paths it writes match a real install on the authoring host. The downloaded skills follow `mattpocock/skills`' default branch, so a later version can change what `--grill` does; check `aw install-extras` output and the skill before relying on it.
- **Sizing is the agent's judgment.** The skill gives it signals and tells it to go one lane up when unsure, but it can still misjudge. Say "treat this as risky" (or "small") to override.
- **Gemini CLI is not verified on the authoring host** (it wasn't installed). Paths and `context.fileName` handling follow the docs. Check `/memory show` on a host that has it. `GEMINI_CLI_HOME` is refused because its effect is unverified.
- **Antigravity paths come from its official docs**, and `agy` 1.6.0 is installed here, but loading wasn't observed directly: the docs name no CLI command that lists loaded rules. `@filename` in Antigravity rule files only adds a path reference; `@[label](path)` inlines the file.
- **Tested on macOS** (Python 3.12, git 2.54). The code uses only portable standard-library calls, but Windows is untested: atomic replace and permission bits behave differently there, and symlink tests need privileges. Python on Windows has no `fcntl`, so the ownership launch lock is skipped there (a launch in progress cannot be told from a dead one) and the other locks use an exclusively created lock file.
- **Duplicate-load detection assumes default CLI settings.** For example, a Claude project setting that loads both CLAUDE.md and AGENTS.md, or Codex `project_doc_fallback_filenames`, can't be seen from the repo.
- **Instruction-loading behavior changes between CLI releases** (Claude's AGENTS.md fallback is recent). Rerun `check-global` and the per-CLI checks above after upgrading a CLI.
- **Slash commands** (`/context`, `/memory`, `/usage`, `/status`, `/stats`) are cited from the docs; their output depends on your version and plan.
- **`uninstall-global` deletes a file that contained only the managed block**, even if you created it empty before installing. A symlinked target is emptied, not deleted. The backup still has it.
- **Marker lines inside a fenced code block are still treated as markers.** Don't paste `agent-workflow` markers into your own docs.
- **`check-project` treats `@token` as an import only when it starts with `./`, `../`, `~/` or `/`, or ends in a file extension.** It may miss imports written any other way.
