# Project state

Milestone-level integration state only. Update it when a milestone lands on the integration branch, not per task. Per-task progress lives on the task's GitHub issue.

Last updated: 2026-12-20

## Current milestone
- Lower per-session token cost of the installed rules and skills without losing behavior.

## Recently landed
- GitHub issues as the task tracker, with local files as fallback (394d19d).
- Claude `@`-import detection in `check-global`/`install-global`; trimmed rules and skills (~20% fewer words).

## Known issues and risks
- No CI: tests run only locally, and Python 3.9 compatibility is unchecked.
- `examples/demo-output.txt` can lag behind command output changes.

## Next
- CI on Python 3.9 and 3.12.
