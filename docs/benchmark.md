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
A live run launches billed sessions, so `aw bench --live` is always refused. After a person approves the gate below, run each scenario's graph in a throwaway repository, record tokens with `aw metrics --transcript`, and collect with `--collect`. `--collect` reads the local metrics store and ledgers for tasks named `bench.<arm>.<scenario>.*` and prints a `recorded` artifact. `--compare` refuses artifacts of different suites (sha256), a mock against a recorded one, a newer version, or a malformed file.

## Approval gate
`aw bench --live` prints this and exits 2 (here for the shipped suite and the `balanced` arm):
```
aw bench never starts a live run: it would launch billed agent sessions.
A live run needs a person's explicit approval for: suite core v1 (sha256 8b96eabf5dfd), arm balanced, scenarios small, normal, risky, multi, providers claude, codex, at most 13 launches.
After approval, in a throwaway repository, for each scenario: aw bench SUITE --arm balanced --graph <scenario> > <file>; aw workflow plan <file>; aw workflow run <file> --apply. Record tokens with aw metrics --transcript where available, then: aw bench SUITE --arm balanced --collect > balanced.json.
See docs/benchmark.md.
```

## Threats to validity
- Mock artifacts measure the scheduler, not models.
- One run per scenario (n=1), and model output varies between runs.
- Providers define token counts differently, so totals are never summed across providers.
- `defect_escape` has no source yet: it is always `not measured`.
- `duration_s` is the sum of per-task wall-clock time, not the run's makespan.
- The baseline is one choice (the `default` role under `balanced`).
- Only the built-in route table is used, not your routing config.
- Cache state carries over between runs and between arms.
