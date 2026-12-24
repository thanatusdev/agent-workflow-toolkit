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
    "eco": {"max_launches": 6, "concurrency": 1, "retries": 1, "duration_min": 60,
            "max_depth": 3},
    "balanced": {"max_launches": 12, "concurrency": 2, "retries": 2, "duration_min": 120,
                 "max_depth": 4},
    "deep": {"max_launches": 24, "concurrency": 3, "retries": 3, "duration_min": 240,
             "max_depth": 5},
}
DEFAULT_PROFILE = "eco"
MODES = ("normal", "economic", "reserve", "protective")
ROLES = ("planner", "implementer", "reviewer", "reconciler", "retry")
CHECKERS = ("reviewer", "reconciler")  # roles reserve and protective modes still allow
NEAR = 0.8  # kept for compatibility: the default reserve threshold as a share
RESERVE_PCT = 80  # a quota is "near" at this whole percent of its limit unless configured
LIMIT_KEYS = tuple(PROFILES["eco"])
# What a limit's number means: `enforced` aw counts it itself and refuses past it; `soft` a person
# entered the measurement; `estimated` a lower bound aw derived or a person marked as estimated;
# `unsupported` nothing is measured for this provider, so the limit is listed and never checked.
LABELS = ("enforced", "soft", "estimated", "unsupported")
METERED = ("max_requests", "max_tokens", "max_cost")  # optional, never defaulted
_METRIC = {"max_requests": "requests", "max_tokens": "tokens", "max_cost": "cost"}
POLICIES = ("warn", "gate")
SOURCES = ("reported", "estimated")
ENFORCED = ("max_launches", "retries", "duration_min", "concurrency", "max_depth")
SESSION_TTL = 30 * 86400  # a recorded session identity is trusted this long
SESSION_MAX = 1000  # entries the session index keeps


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
            if key in METERED:
                ok = not isinstance(val, bool) and (
                    isinstance(val, int) if key != "max_cost" else isinstance(val, (int, float)))
                if not ok or not _finite(val) or val < 1 and key != "max_cost" or val <= 0:
                    raise BudgetError(f"budget config: {name}.{key} must be a "
                                      + ("finite number > 0" if key == "max_cost"
                                         else "whole number >= 1"))
                out[name][key] = val
                continue
            if key not in LIMIT_KEYS or isinstance(val, bool) or not isinstance(val, int) \
                    or val < floor:
                raise BudgetError(f"budget config: {name}.{key} must be a whole number "
                                  f">= {floor} naming a known limit")
            out[name][key] = val
    return out


def check_policy(cfg: dict) -> str:
    """The budget config's metered-limit policy ('warn' by default); BudgetError if malformed."""
    pol = cfg.get("policy", "warn")
    if pol not in POLICIES:
        raise BudgetError(f"budget config: policy must be one of {', '.join(POLICIES)}; "
                          "fix or remove it")
    return pol


def _pct_ok(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 100


def _check_measured(measured) -> None:
    bad = BudgetError("usage file: measured must map scope -> provider -> {requests, tokens, "
                      "cost, source, at}; fix or remove it")
    if not isinstance(measured, dict):
        raise bad
    for scope in measured.values():
        if not isinstance(scope, dict):
            raise bad
        for m in scope.values():
            if not isinstance(m, dict) or m.get("source") not in SOURCES \
                    or _parse_time(m.get("at")) is None or not isinstance(m.get("at"), str):
                raise bad
            per = m.get("sources", {})
            if not isinstance(per, dict) or any(k not in ("requests", "tokens", "cost")
                                                or v not in SOURCES for k, v in per.items()):
                raise bad
            for k in ("requests", "tokens"):
                if k in m and (isinstance(m[k], bool) or not isinstance(m[k], int) or m[k] < 0):
                    raise bad
            if "cost" in m and (isinstance(m["cost"], bool)
                                or not isinstance(m["cost"], (int, float))
                                or not _finite(m["cost"]) or m["cost"] < 0):
                raise bad


def check_usage(usage: dict) -> None:
    """Shape of the user-entered usage file; raises BudgetError so a bad file is a refusal."""
    prov, auth = usage.get("providers", {}), usage.get("authorized", [])
    if usage.get("mode", "normal") not in MODES:
        raise BudgetError(f"usage file: unknown mode {usage.get('mode')!r}")
    if not isinstance(prov, dict) or not all(isinstance(v, dict) for v in prov.values()):
        raise BudgetError("usage file: providers must map names to objects")
    if "reserve_pct" in usage and not _pct_ok(usage["reserve_pct"]):
        raise BudgetError("usage file: reserve_pct must be a whole number from 1 to 100; "
                          "fix or remove it")
    if "measured" in usage:
        _check_measured(usage["measured"])
    for name, q in prov.items():
        if "reserve_pct" in q and not _pct_ok(q["reserve_pct"]):
            raise BudgetError(f"usage file: quota {name!r} reserve_pct must be a whole number "
                              "from 1 to 100; fix or remove it")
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


def metered_status(eff: dict, measured: dict | None) -> list[tuple]:
    """(key, limit, label, value, crossed) for each active metered limit of ONE provider's
    measurement. `soft` for a reported value, `estimated` for an estimated one, `unsupported`
    when nothing was entered for that metric (never crossed). Never sums providers."""
    out = []
    for key in METERED:
        if key not in eff:
            continue
        val = (measured or {}).get(_METRIC[key])
        if val is None:
            out.append((key, eff[key], "unsupported", None, False))
            continue
        src = ((measured or {}).get("sources") or {}).get(_METRIC[key]) \
            or (measured or {}).get("source")
        label = "estimated" if src == "estimated" else "soft"
        out.append((key, eff[key], label, val, val >= eff[key]))
    return out


def describe(profile: str, eff: dict, mode: str, concurrency: bool = False,
             metered: dict | None = None, depth: tuple | None = None) -> list[str]:
    """Lines naming each limit and its label (see LABELS). Concurrency is listed only where a
    scheduler enforces it (workflow run). `metered` is {"policy": p, "providers": {name:
    metered_status(...)}}; each active metered limit gets one line per provider. `depth` is
    (this launch's depth, label) where the command knows it."""
    lines = [f"profile: {profile}, mode: {mode}"]
    for key in LIMIT_KEYS:
        if key == "concurrency" and not concurrency:
            continue
        lines.append(f"  {key}: {eff[key]} (enforced)")
        if key == "max_depth" and depth is not None:
            lines.append(f"  depth: this launch {depth[0]} (" + (
                "enforced" if depth[1] == "enforced" else
                "estimated: the launching agent was not started by aw, so 1 is a lower bound")
                + ")")
    policy = (metered or {}).get("policy", "warn")
    provs = (metered or {}).get("providers") or {}
    for key in METERED:
        if key not in eff:
            continue
        if not provs:
            lines.append(f"  {key}: {eff[key]} (unsupported: no provider named; never checked)")
        for prov, rows in provs.items():
            for k, _limit, label, value, _crossed in rows:
                if k != key:
                    continue
                if label == "unsupported":
                    lines.append(f"  {key}: {eff[key]} (unsupported: no measurement for {prov}; "
                                 "never checked)")
                else:
                    lines.append(f"  {key}: {eff[key]} ({label}: {prov} {_num(value)} entered; "
                                 f"policy {policy})")
    return lines


def _num(v) -> str:
    return str(int(v)) if isinstance(v, float) and v == int(v) else str(v)


def check_launch(eff: dict, mode: str, ledger: dict, role: str, now: float,
                 retry: bool = False, depth: int | None = None,
                 depth_estimated: bool = False) -> None:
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
    cap_depth = eff.get("max_depth")  # absent in limits recorded before max_depth existed
    if depth is not None and cap_depth is not None and depth > cap_depth:
        raise BudgetError(f"max_depth {cap_depth} reached (this launch would be depth {depth}"
                          + (" (estimated)" if depth_estimated else "") + ")")


def check_escalation(recorded: str | None, wanted: str, approved: bool) -> None:
    """A scope that ran under a lower profile moves up only with explicit approval."""
    if recorded in PROFILES and profile_rank(wanted) > profile_rank(recorded) and not approved:
        raise BudgetError(f"escalation from {recorded} to {wanted} needs approval: rerun with "
                          f"--profile {wanted} --approve-escalation")


def record(ledger: dict, profile: str, role: str, agent: str, now: float, task: str,
           retry: bool = False, limits: dict | None = None, repo: str | None = None,
           mode: str | None = None, depth: int | None = None) -> dict:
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
         **({"depth": depth} if depth is not None else {}),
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


def until(reset_ts: float, now: float) -> str:
    """How far a reset is: 'in 2d 3h', 'in 3h 12m', 'in 12m', 'in under 1m', or 'passed 3h 12m
    ago' (the same units, past)."""
    secs = int(abs(reset_ts - now))
    d, h, m = secs // 86400, secs % 86400 // 3600, secs % 3600 // 60
    span = f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m" if m else "under 1m"
    return ("in " + span) if reset_ts >= now else f"passed {span} ago"


def reserve_pct(q: dict, default_pct: int = RESERVE_PCT) -> int:
    """The percent at which this quota is near: its own, else the default."""
    v = q.get("reserve_pct")
    return v if _pct_ok(v) else default_pct


def quota_state(q: dict, now: float, default_pct: int = RESERVE_PCT) -> str:
    """'near', 'ok' or 'reset' (its reset time passed, so the entry no longer applies)."""
    reset = _parse_time(q.get("resets_at"))
    if reset is not None and now >= reset:
        return "reset"
    limit, used = q.get("limit"), q.get("used")
    if isinstance(limit, int) and isinstance(used, int) and limit > 0 \
            and used * 100 >= limit * reserve_pct(q, default_pct):
        return "near"
    return "ok"


def quota_exhausted(q: dict, now: float) -> bool:
    """The entered quota is fully used and its reset time has not passed."""
    limit, used = q.get("limit"), q.get("used")
    return (quota_state(q, now) != "reset" and isinstance(limit, int) and isinstance(used, int)
            and limit > 0 and used >= limit)


def prefer_provider(agent: str, quotas: dict, now: float, providers,
                    unavailable=frozenset()) -> str:
    """The agent for the next task: `agent`, unless its advisory quota is near or it is in
    `unavailable` (exhausted quota, not installed), then the first other authorized provider
    (quotas["authorized"]) that is neither. Each provider is judged by its own entry only. Never
    touches a running session; the caller applies it to a new launch only."""
    entries = quotas.get("providers", {})

    default = quotas.get("reserve_pct", RESERVE_PCT)

    def near(p):
        return p in entries and quota_state(entries[p], now, default) == "near"

    if not near(agent) and agent not in unavailable:
        return agent
    for alt in providers:
        if alt != agent and alt in quotas.get("authorized", []) and not near(alt) \
                and alt not in unavailable:
            return alt
    return agent


def valid_identity(ident) -> bool:
    """A session identity aw will index: printable text of at most 256 characters."""
    return isinstance(ident, str) and 0 < len(ident) <= 256 and ident.isprintable()


def check_sessions(doc: dict) -> None:
    """Raise BudgetError if the session index ({"version": 1, "sessions": {id: {"depth", "at"}}})
    is malformed."""
    sessions = doc.get("sessions", {}) if isinstance(doc, dict) else None
    if not isinstance(sessions, dict) or not all(
            valid_identity(k) and isinstance(v, dict)
            and isinstance(v.get("depth"), int) and not isinstance(v.get("depth"), bool)
            and v["depth"] >= 0
            and isinstance(v.get("at"), (int, float)) and not isinstance(v.get("at"), bool)
            and _finite(v["at"]) for k, v in sessions.items()):
        raise BudgetError("session index is malformed; fix or remove it")


def launcher_depth(idents: list, in_session: bool, doc: dict, now: float) -> tuple:
    """(depth of the launcher, label). No Orca session variable set: a person, depth 0
    `enforced`. Otherwise the first of `idents` recorded in the index (and not older than
    SESSION_TTL): its depth, `enforced`. An agent aw did not launch counts 1, `estimated`: a
    lower bound, because it may itself be anywhere in a chain."""
    if not in_session:
        return 0, "enforced"
    sessions = doc.get("sessions", {})
    for ident in idents:
        ent = sessions.get(ident) if valid_identity(ident) else None
        if ent and now - ent["at"] <= SESSION_TTL:
            return ent["depth"], "enforced"
    return 1, "estimated"


def add_session(doc: dict, ident, depth: int, now: float) -> dict:
    """The index with `ident` recorded at `depth`: expired entries dropped, at most SESSION_MAX
    kept (the newest). An identity that is not valid is ignored."""
    sessions = {k: v for k, v in doc.get("sessions", {}).items() if now - v["at"] <= SESSION_TTL}
    if valid_identity(ident):
        sessions[ident] = {"depth": depth, "at": now}
    keep = sorted(sessions, key=lambda k: sessions[k]["at"])[-SESSION_MAX:]
    return {"version": 1, "sessions": {k: sessions[k] for k in keep}}
