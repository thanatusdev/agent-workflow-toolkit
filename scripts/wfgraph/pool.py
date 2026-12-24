"""Worker reuse: a pure decision, never an action (version 2 `reuse`, #65 P4).

`decide` says whether a task may continue the worker of the dependency its `reuse` names. It
returns "reuse" only when every check passes, and otherwise "fresh" with every failed check's
reason, in the fixed order of CHECKS. It reads nothing: the caller passes `facts`, and an unknown
fact (missing, None, a negative flag that is not explicitly False) fails its check (fail closed). No transport exists that could carry out a reuse: a real run
records and prints the decision and launches a fresh worker either way.

facts (all optional; a missing one counts as unknown):
  launched, status, session, skipped, held, timed_out, unknown  the prior task's state in this run
  cli, resume_cli, resume_orca     the provider CLI and the `resume` level of its table and Orca's
  context_tokens, context_limit    the prior worker's context size (None: unknown) and the cap
  route: {"prior": (agent, model, effort), "task": (agent, model, effort)}
  checkout: {"prior": key, "task": key, "between": [task ids launched or held there since]}
"""
from __future__ import annotations

from . import graph

CHECKS = ("opted-in", "live-prior", "resume", "context", "cache", "similarity", "isolation")
NEVER_REUSE = ("reviewer", "verifier", "security-reviewer", "auditor")  # independent checks
CONTEXT_LIMIT = 100_000  # tokens: above this the prior worker's context is too full to continue


def _paths(task: dict) -> set[str]:
    return {graph._norm(p) for key in ("files", "docs") for p in task.get(key, [])
            if isinstance(p, str)}


def _similar(task: dict, prior: dict) -> bool:
    docs = {graph._norm(p) for p in task.get("docs", [])} & {graph._norm(p) for p in prior.get("docs", [])}
    if docs:
        return True
    return any(graph._overlaps(a, b) for a in _paths(task) for b in _paths(prior))


def _role_class(task: dict) -> str:
    return "read" if task.get("role") in graph.READ_ONLY_ROLES else "write"


def decide(task: dict, prior: dict | None, facts: dict) -> tuple[str, list[str]]:
    """("reuse", []) or ("fresh", [reason, ...]); `prior` is the task `reuse` names (or None)."""
    why: list[str] = []
    name = prior.get("id") if prior else None
    if not prior or task.get("reuse") != name:
        why.append("not opted in: reuse does not name the prior task")
    flags = ("skipped", "held", "timed_out", "unknown")  # each must be explicitly False
    live = (facts.get("launched") is True and facts.get("status") == "done" and facts.get("session")
            and all(facts.get(k) is False for k in flags))
    if not live:
        why.append("no live prior worker: it was not launched in this run, did not finish done "
                   "with a known session, or was skipped, held, unknown or timed out")
    cli = facts.get("cli") or "the provider CLI"
    gaps = []
    if facts.get("resume_cli") != "supported":
        gaps.append(f"resume is {facts.get('resume_cli') or 'unknown'} for {cli}")
    if facts.get("resume_orca") != "supported":
        gaps.append("Orca cannot resume a session" if facts.get("resume_orca") in (None, "unavailable")
                    else f"Orca resume is {facts['resume_orca']}")
    if gaps:
        why.append("; ".join(gaps))
    tokens = facts.get("context_tokens")
    limit = facts.get("context_limit", CONTEXT_LIMIT)
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens < 0:
        why.append("context size unknown")
    elif tokens >= limit:
        why.append(f"context is {tokens} tokens, at or over the {limit} limit")
    route = facts.get("route") or {}
    known = all(isinstance(r, (tuple, list)) and len(r) == 3 and all(isinstance(x, str) and x for x in r)
                for r in (route.get("prior"), route.get("task")))
    if not known or tuple(route["prior"]) != tuple(route["task"]):
        why.append("agent, model or effort differ, so the prompt cache cannot carry over")
    if not prior or not _similar(task, prior):
        why.append("the tasks share no docs and their files and docs do not overlap")
    spot = facts.get("checkout") or {}
    if not spot.get("prior") or spot.get("prior") != spot.get("task"):
        why.append("not the same checkout")
    elif not isinstance(spot.get("between"), list):
        why.append("unknown whether other tasks ran in that checkout since")
    elif spot["between"]:
        why.append("other task(s) ran in that checkout since: " + ", ".join(spot["between"]))
    if prior and _role_class(task) != _role_class(prior):
        why.append("different role class")
    return ("fresh", why) if why else ("reuse", [])
