"""The launch note a reviewer gets: scope of the diff, open findings, criteria, checks.
Pure text; no subprocess, network or writes. Standard library only."""
from __future__ import annotations

from .store import ReviewState, cache_key


def request_key(state: ReviewState, head: str) -> str:
    """Cache key of the review this state would ask for at `head`."""
    return cache_key(head, state.base, state.scope, state.review.policy)


def launch_note(state: ReviewState, head: str, checks: list[str]) -> str:
    rev = state.review
    last = rev.last_sha
    lines = [f"Review round {rev.round + 1} of at most {rev.policy['max_rounds']}."]
    if last:
        lines.append(f"Delta only: review `git diff {last}..{head}`. Everything earlier was "
                     "already reviewed; do not re-report it.")
    else:
        lines.append(f"First review: the full task diff `git diff {state.base}...{head}` and the "
                     "contracts around it.")
    open_blocking = [f for f in rev.blockers()]
    if open_blocking:
        lines.append("Findings still open (verify the fixes; do not re-raise ones that hold):")
        lines += [f"- {f['id']} {f['severity']} [{f['status']}] {f['file']}: {f['description']}"
                  for f in open_blocking]
    if state.scope:
        lines.append(f"Scope and acceptance criteria: {state.scope}")
    if checks:
        lines.append("Deterministic checks already passed: " + "; ".join(checks) + ".")
    return "\n".join(lines)
