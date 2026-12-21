# Review checklist

Apply each item to the diff against the task's base (`git diff <base>...HEAD`), not to the whole repository; read nearby contracts and callers as needed. Classify each finding P0 (data loss, security, broken build), P1 (wrong behavior on a main path), P2 (edge case) or P3 (nit). P0 and P1 block; P2 blocks only if it violates a requirement or gate; P3 never blocks. Report each with its file, line, a concrete failure scenario and evidence (code read or command output); a blocking finding without evidence is invalid. The implementer fixes valid blockers, may contest an incorrect finding with evidence, and reports each as fixed, contested or deferred. Skip speculative style preferences. Say "no findings" when there are none.

Reviewers don't edit the implementation unless the task assigns them to. Review stops once the validated blocking findings are fixed; P3 and non-blocking P2 findings are deferred and never force another round. If a blocking finding is contested and the reviewer maintains it, or the same problem survives two fix rounds, escalate to the owner for a decision instead of looping.

- [ ] **Scope**: the change matches TASK.md's objective and acceptance criteria and adds nothing unrelated.
- [ ] **Correctness**: edge cases, error paths, null or empty input, off-by-one, ordering and time zones.
- [ ] **Contracts**: public APIs, schemas, persisted data and config stay compatible, or the break is intentional and documented.
- [ ] **Security**: input validation, authn/authz, injection, secrets kept out of code and logs, safe defaults.
- [ ] **Concurrency and state**: shared mutable state, async or lifecycle cleanup, idempotence and retries.
- [ ] **Tests**: changed behavior has tests that would fail without the change, and the claimed checks were actually run.
- [ ] **Simplicity**: no abstraction, dependency or refactor the task doesn't need. Existing helpers are reused.
- [ ] **Conventions**: follows AGENTS.md and the surrounding code; formatter and linter are clean.
- [ ] **Operations**: logging, metrics, migrations, rollback path and performance under expected load.
- [ ] **Docs**: AGENTS.md, ARCHITECTURE.md, ADRs or PROJECT_STATE.md are updated if the change alters what they say.
