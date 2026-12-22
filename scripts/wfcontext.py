"""Context strategy selector for `workflow.py context`. Pure: no I/O, no subprocess, no clock.

`select` turns the resolved thresholds, the stale-session signals, the recorded state and the
provider quota into one strategy and the reasons for it. `settle` and `advance` keep the small
hysteresis state (compactions counted, compaction already recommended on this climb).
"""
from __future__ import annotations

STRATEGIES = ("continue", "compact", "checkpoint_fresh", "provider_transfer")


def _stale(th: dict, signals: dict) -> list[str]:
    reasons = []
    if signals.get("head_drift"):
        reasons.append("head_drift: the recorded HEAD is not an ancestor of the current HEAD "
                       "(rebase, reset or another writer)")
    if signals.get("base_drift"):
        reasons.append(f"base_drift: the base moved {th['base_drift']} or more commits ahead")
    if signals.get("idle"):
        reasons.append(f"idle: no activity for {th['idle_minutes']} minutes or more")
    return reasons


def reset_line(th: dict) -> int:
    """The context size a recorded climb must fall below to count as a compaction: the lower of
    the warn and compact lines (any order of the thresholds is allowed)."""
    return min(th["warn"], th["compact"]) if th["compact"] > 0 else th["warn"]


def select(tokens: int | None, th: dict, signals: dict, state: dict | None,
           compaction_level: str, quota: dict,
           provider: str = "this provider") -> tuple[str, list[str]]:
    """(strategy, reasons); first matching row of the decision table wins."""
    if signals.get("task_switch"):
        return "checkpoint_fresh", ["task_switch: the branch differs from the recorded one; an "
                                    "unrelated task needs a fresh session"]
    if quota.get("exhausted"):
        alt = quota.get("alternative")
        if alt:
            return "provider_transfer", [f"quota exhausted for this provider; {alt} is authorized "
                                         "and has room: checkpoint, then continue there"]
        return "checkpoint_fresh", ["quota exhausted for this provider and no authorized "
                                    "alternative has room: checkpoint and resume after the reset"]
    stale = _stale(th, signals)
    if stale:
        return "checkpoint_fresh", stale
    if tokens is None:
        return "continue", [f"context size unavailable for {provider}; pass --tokens"]
    state = state or {}
    handoff, compact, warn = th["handoff"], th["compact"], th["warn"]
    if tokens >= handoff:
        return "checkpoint_fresh", [f"tokens {tokens} >= handoff {handoff}: past the line where "
                                    "compaction is offered"]
    if compact > 0 and tokens >= compact:
        head = f"tokens {tokens} >= compact {compact}"
        if compaction_level == "unavailable":
            return "checkpoint_fresh", [f"{head}, but this provider has no compaction command"]
        done, cap = int(state.get("compactions") or 0), th["max_compactions"]
        if done >= cap:
            return "checkpoint_fresh", [f"{head}, but {done} compactions are done "
                                        f"(max_compactions {cap})"]
        if state.get("compact_pending"):
            return "checkpoint_fresh", [f"{head}, but compaction was already recommended on "
                                        f"this climb and the context stayed above {reset_line(th)}: "
                                        "not repeating compaction"]
        return "compact", [f"{head} and below handoff {handoff}; compactions done {done} of {cap}"]
    if tokens >= warn:
        return "continue", [f"tokens {tokens} >= warn {warn}: finish the current step"]
    return "continue", [f"tokens {tokens} < warn {warn}: healthy"]


def settle(state: dict | None, tokens: int | None, th: dict) -> dict:
    """The state with a compaction counted when the context fell from >= warn to < warn."""
    out = dict(state or {})
    out.setdefault("compactions", 0)
    out.setdefault("compact_pending", False)
    prev = out.get("tokens")
    line = reset_line(th)
    if tokens is not None and isinstance(prev, int) and prev >= line and tokens < line:
        out["compactions"] = int(out["compactions"]) + 1
        out["compact_pending"] = False
    return out


def advance(state: dict | None, tokens: int | None, th: dict, strategy: str, now: float,
            head: str | None, branch: str | None, provider: str | None = None,
            model: str | None = None) -> dict:
    """The new recorded observation."""
    out = settle(state, tokens, th)
    if strategy == "compact":
        out["compact_pending"] = True
    out.update({"version": 1, "provider": provider, "model": model, "branch": branch,
                "head": head, "strategy": strategy, "observed_at": int(now)})
    if tokens is not None:
        out["tokens"] = tokens
    return out


def baseline(old: dict | None, branch: str | None, head: str | None,
             task_switch: bool | None, head_drift: bool | None) -> tuple[str | None, str | None]:
    """The (branch, head) pair to record. Never mixes an old value with a new one: the old pair
    moves to the current one only when every comparison it can make is explicitly False and the
    current pair is complete (a stale session stays stale); an old record with neither value
    takes the current ones."""
    ob, oh = (old or {}).get("branch"), (old or {}).get("head")
    if not ob and not oh:
        return branch, head
    checks = [c for v, c in ((ob, task_switch), (oh, head_drift)) if v]
    if all(c is False for c in checks) and branch and head:
        return branch, head
    return ob, oh
