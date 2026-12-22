"""Launch budgets: profiles, modes, advisory provider quotas. Pure: no subprocess, network or
file access (the caller loads and saves the ledger and quota dicts).

A launch is checked against the profile's limits as changed by the mode. Limits this code
enforces are labelled `enforced`; provider quotas are typed in by the user and never read from a
provider, so they are `advisory` and only steer which provider the next task prefers.
"""
from __future__ import annotations

import datetime
import math

PROFILES = {  # eco is the default; each step up is an escalation
    "eco": {"max_launches": 6, "concurrency": 1, "retries": 1, "duration_min": 60},
    "balanced": {"max_launches": 12, "concurrency": 2, "retries": 2, "duration_min": 120},
    "deep": {"max_launches": 24, "concurrency": 3, "retries": 3, "duration_min": 240},
}
DEFAULT_PROFILE = "eco"
MODES = ("normal", "economic", "reserve", "protective")
ROLES = ("planner", "implementer", "reviewer", "reconciler", "retry")
CHECKERS = ("reviewer", "reconciler")  # roles reserve and protective modes still allow
NEAR = 0.8  # an advisory quota is "near" at this share of its limit
LIMIT_KEYS = tuple(PROFILES["eco"])
ENFORCED = ("max_launches", "retries", "duration_min", "concurrency")


class BudgetError(Exception):
    """A launch the budget refuses; the message names the limit."""


def profile_rank(name: str) -> int:
    return list(PROFILES).index(name)


def merge_limits(overrides: dict | None) -> dict:
    """Profiles with a repo's overrides ({profile: {limit: int}}) applied. Raises BudgetError
    on an unknown profile or limit or a value that is not a whole number (>= 0 for retries,
    else >= 1)."""
    out = {k: dict(v) for k, v in PROFILES.items()}
    if overrides is not None and not isinstance(overrides, dict):
        raise BudgetError("budget config: profiles must be an object")
    for name, vals in (overrides or {}).items():
        if name not in out or not isinstance(vals, dict):
            raise BudgetError(f"budget config: unknown profile {name!r}")
        for key, val in vals.items():
            floor = 0 if key == "retries" else 1
            if key not in LIMIT_KEYS or isinstance(val, bool) or not isinstance(val, int) \
                    or val < floor:
                raise BudgetError(f"budget config: {name}.{key} must be a whole number "
                                  f">= {floor} naming a known limit")
            out[name][key] = val
    return out


def check_usage(usage: dict) -> None:
    """Shape of the user-entered usage file; raises BudgetError so a bad file is a refusal."""
    prov, auth = usage.get("providers", {}), usage.get("authorized", [])
    if usage.get("mode", "normal") not in MODES:
        raise BudgetError(f"usage file: unknown mode {usage.get('mode')!r}")
    if not isinstance(prov, dict) or not all(isinstance(v, dict) for v in prov.values()):
        raise BudgetError("usage file: providers must map names to objects")
    for name, q in prov.items():
        limit, used = q.get("limit"), q.get("used")
        if q and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
                  or isinstance(used, bool) or not isinstance(used, int) or used < 0):
            raise BudgetError(f"usage file: quota {name!r} needs a whole-number limit (>= 1) "
                              "and used (>= 0)")
        if "resets_at" in q and _parse_time(q["resets_at"]) is None:
            raise BudgetError(f"usage file: quota {name!r} resets_at is not an ISO 8601 time")
    if not isinstance(auth, list) or not all(isinstance(a, str) for a in auth):
        raise BudgetError("usage file: authorized must be a list of names")


def _finite(x) -> bool:
    try:
        return math.isfinite(x)
    except OverflowError:  # an integer too large for a float
        return False


def check_ledger(ledger: dict) -> None:
    ls, started = ledger.get("launches", []), ledger.get("started", 0)
    if not isinstance(ls, list) \
            or not all(isinstance(e, dict) and isinstance(e.get("role", ""), str) for e in ls) \
            or isinstance(started, bool) or not isinstance(started, (int, float)) \
            or not _finite(started) \
            or not isinstance(ledger.get("mode", ""), str) \
            or not isinstance(ledger.get("profile", ""), str) \
            or not isinstance(ledger.get("limits", {}), dict):
        raise BudgetError("ledger is malformed; fix or remove it")


def effective(limits: dict, mode: str) -> dict:
    """The profile's limits after the mode: economic halves launches and allows no retries."""
    if mode not in MODES:
        raise BudgetError(f"unknown mode {mode!r}; one of: {', '.join(MODES)}")
    eff = dict(limits)
    if mode == "economic":
        eff["max_launches"] = max(1, (eff["max_launches"] + 1) // 2)
        eff["retries"] = 0
    return eff


def describe(profile: str, eff: dict, mode: str, concurrency: bool = False) -> list[str]:
    """Lines naming each limit and whether it is enforced or advisory. Concurrency is listed
    only where a scheduler enforces it (workflow run)."""
    lines = [f"profile: {profile}, mode: {mode}"]
    for key in LIMIT_KEYS:
        if key == "concurrency" and not concurrency:
            continue
        lines.append(f"  {key}: {eff[key]} (enforced)")
    return lines


def check_launch(eff: dict, mode: str, ledger: dict, role: str, now: float,
                 retry: bool = False) -> None:
    """Raise BudgetError, naming the limit, if a launch in `role` is not allowed now. A retry
    keeps its role (a reviewer retry is still a checker launch) and also counts as a retry."""
    if role not in ROLES:
        raise BudgetError(f"unknown launch role {role!r}")
    check_ledger(ledger)
    launches = ledger.get("launches", [])
    if mode == "protective" and role not in CHECKERS:
        raise BudgetError(f"mode protective: only {'/'.join(CHECKERS)} launches are allowed, "
                          f"not {role}")
    cap = eff["max_launches"]
    if mode == "reserve" and role not in CHECKERS:
        cap -= 1  # the last launch is kept for a reviewer or reconciler
    if len(launches) >= cap:
        raise BudgetError(f"max_launches {eff['max_launches']} reached ({len(launches)} "
                          f"launched" + (", last one reserved by mode reserve" if cap != eff["max_launches"] else "")
                          + ")")
    if retry or role == "retry":
        used = sum(1 for e in launches if e.get("retry") or e.get("role") == "retry")
        if used >= eff["retries"]:
            raise BudgetError(f"retries {eff['retries']} reached ({used} used)")
    started = ledger.get("started")
    if isinstance(started, (int, float)) and launches \
            and now - started > eff["duration_min"] * 60:
        raise BudgetError(f"duration_min {eff['duration_min']} passed since the first launch")


def check_escalation(recorded: str | None, wanted: str, approved: bool) -> None:
    """A scope that ran under a lower profile moves up only with explicit approval."""
    if recorded in PROFILES and profile_rank(wanted) > profile_rank(recorded) and not approved:
        raise BudgetError(f"escalation from {recorded} to {wanted} needs approval: rerun with "
                          f"--profile {wanted} --approve-escalation")


def record(ledger: dict, profile: str, role: str, agent: str, now: float, task: str,
           retry: bool = False, limits: dict | None = None, repo: str | None = None,
           mode: str | None = None) -> dict:
    """The ledger after one more launch (a new dict)."""
    out = dict(ledger)
    out["version"] = 1
    # launches from before each entry carried its budget take the ledger's, so a refund of this
    # launch restores them rather than losing the profile
    old = [dict({k: ledger[k] for k in ("profile", "limits", "mode") if k in ledger}, **e)
           for e in ledger.get("launches", [])]
    out["profile"] = profile
    if limits is not None:
        out["limits"] = dict(limits)  # what the launch was checked against, for `usage`
    if repo:
        out["repo"] = repo
    if mode:
        out["mode"] = mode  # what `limits` was derived under, for `usage`
    out["started"] = ledger.get("started") if ledger.get("launches") else now
    out["launches"] = old + [
        {"role": role, "agent": agent, "task": task, "at": now,
         **({"retry": True} if retry else {}),
         # the budget this launch ran under, so a refund of a later one can put it back
         "profile": profile, **({"limits": dict(limits)} if limits is not None else {}),
         **({"mode": mode} if mode else {})}]
    return out


def _parse_time(text) -> float | None:
    try:
        d = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.timestamp()


def quota_state(q: dict, now: float) -> str:
    """'near', 'ok' or 'reset' (its reset time passed, so the entry no longer applies)."""
    reset = _parse_time(q.get("resets_at"))
    if reset is not None and now >= reset:
        return "reset"
    limit, used = q.get("limit"), q.get("used")
    if isinstance(limit, int) and isinstance(used, int) and limit > 0 and used >= limit * NEAR:
        return "near"
    return "ok"


def quota_exhausted(q: dict, now: float) -> bool:
    """The entered quota is fully used and its reset time has not passed."""
    limit, used = q.get("limit"), q.get("used")
    return (quota_state(q, now) != "reset" and isinstance(limit, int) and isinstance(used, int)
            and limit > 0 and used >= limit)


def prefer_provider(agent: str, quotas: dict, now: float, providers) -> str:
    """The agent for the next task: `agent`, unless its advisory quota is near, then the first
    other authorized provider (quotas["authorized"]) that is not near. Never touches a running
    session; the caller applies it to a new launch only."""
    entries = quotas.get("providers", {})

    def near(p):
        return p in entries and quota_state(entries[p], now) == "near"

    if not near(agent):
        return agent
    for alt in providers:
        if alt != agent and alt in quotas.get("authorized", []) and not near(alt):
            return alt
    return agent
