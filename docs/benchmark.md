# Benchmark: single agent against the presets

`aw bench` compares one agent doing the whole task (`single`) with the `eco`, `balanced` and `deep` role presets, scenario by scenario. It measures nothing by itself: it prints files, and `aw report --compare` sets two of them side by side. A claim needs a recorded artifact; a mock artifact has no observations.

## Arms
- `single`: one `implementer` task per scenario, with the scenario's files, validation commands and objectives joined, pinned to the `default` role under `balanced`. This is one choice of baseline.
- `eco`, `balanced`, `deep`: the scenario's own graph, each task pinned to the provider, model and effort of its role's row in the built-in route table. User routing config is never read, so results do not depend on HOME.

## Scenarios
`benchmarks/suite.json` (version 1) has four: `small`, `normal`, `risky` (a `risk: high` task, with `mock_fail` set for the mock) and `multi` (two writers and an integration task). `aw bench` refuses a suite that fails `wfbench.check_suite`.

## Rubric
Quality metrics: validation pass rate (higher preferred), rework (lower), defect escape (lower, no source yet). Consumption metrics: launches, requests, peak context, raw tokens, duration (all lower), cache hit rate (higher; claude only, as `cache_read / (input + cache_read + cache_creation)`), and usage and billable amounts per unit. There is no weighted score, because providers' units differ.
Rule, read by a person and not computed: an enhanced arm is acceptable only if no quality metric measured on both sides is worse. Consumption is then read per provider, one metric at a time. A metric missing on either side is `not measured`.

## Producing and comparing artifacts
```sh
aw bench benchmarks/suite.json --arm single --mock > single.json      # scheduler only; launches nothing
aw bench benchmarks/suite.json --arm balanced --mock > balanced.json
aw report --compare single.json balanced.json [--json]
```
A live run launches billed sessions, so `aw bench --live` is always refused. After a person approves the gate below, use a throwaway repository and a **fresh, empty state dir for each trial** (`AGENT_WORKFLOW_STATE_DIR`): `--collect` reads every event and ledger in it, so two projects or two runs in one state dir add up (100 s + 210 s = 310 s). Create one Orca worktree named like each task id (`aw bench ... --graph` prints the ids; `aw workflow run` looks up `name:<task id>` unless you pass `--worktree SEL`), run each scenario's graph with `aw workflow run FILE --apply`, and answer each risk high task's independent `aw review`. Then record each task. For a task run by claude: `aw metrics --task ID --transcript PATH --apply` (`--transcript` reads Claude Code transcripts only). For a task run by any other provider (all `single` tasks use codex) no transcript is read: type in what that provider's own report shows, `aw metrics --task ID --provider PROVIDER --requests N --raw-tokens N --apply`; whatever you do not enter stays `not measured`. Do not enter a duration: `workflow run` already records each task's time, and a second one would be added to it. Then `--collect` prints a `recorded` artifact from tasks named `bench.<arm>.<scenario>.<suite hash>.*`. The hash is part of the id, so events recorded for an edited suite are not collected and print as `not measured`. `--compare` refuses artifacts of different suites (sha256), a mock against a recorded one, a newer version, or a malformed file. Refusals do not quote the input, except a scenario id that already passed the name and privacy check. Suite, artifact and ledger files must be regular files of at most 4 MiB, not symlinks.

## Approval gate
`aw bench --live` prints this and exits 2 (here for the shipped suite and the `balanced` arm):
```
aw bench never starts a live run: it would launch billed agent sessions.
A live run needs a person's explicit approval for: suite core v1 (sha256 8b96eabf5dfd), arm balanced, scenarios small, normal, risky, multi, providers claude, codex, plus the reviewer provider you name for each review, at most 15 launches (13 workflow launches and 2 independent reviews).
After approval, in a throwaway repository with a fresh, empty state dir for each trial (AGENT_WORKFLOW_STATE_DIR; collect sums everything in it) and one Orca worktree named like each task id (or pass --worktree SEL), for each scenario: aw bench SUITE --arm balanced --graph <scenario> > <file>; aw workflow plan <file>; aw workflow run <file> --apply. Each risk high task also needs an independent review before it completes: aw review <task id> <agent> (billed, counted above). Then record each task: for a task run by claude, aw metrics --task <task id> --transcript <path> --apply; for a task run by another provider no transcript is read, so type in what its own report shows: aw metrics --task <task id> --provider <provider> --requests N --raw-tokens N --apply (do not enter a duration: workflow run already records each task's time), and what you do not enter stays not measured. Finally: aw bench SUITE --arm balanced --collect > balanced.json.
See docs/benchmark.md.
```

## Threats to validity
- Mock artifacts measure the scheduler, not models.
- One run per scenario (n=1), and model output varies between runs.
- Providers define token counts differently, so totals are never summed across providers.
- `defect_escape` has no source yet: it is always `not measured`.
- `duration_s` is the sum of per-task wall-clock time from `workflow run` events, not the run's makespan. Transcript durations are left out because they span the same work.
- Cache hit rate (claude only) uses only events that hold input, cache read and cache creation counts together.
- The baseline is one choice (the `default` role under `balanced`).
- Only the built-in route table is used, not your routing config.
- Cache state carries over between runs and between arms.
