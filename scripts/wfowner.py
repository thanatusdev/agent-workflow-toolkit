"""Task ownership leases: who may write in a task's worktree. Pure: no subprocess, network or
file access (the caller reads and writes the record under a lock).

One record per task (`<state dir>/owners/<scope>.json`) holds the current lease and at most
HISTORY_MAX earlier ones. A lease is `active` until its writer yields it with `release`, which
records the worktree state (stamp) and the handoff the writer left. Whether the old writer
really stopped is not known to aw: release is the only automatic signal, and it is advisory.
"""
from __future__ import annotations

import re

VERSION = 1
HISTORY_MAX = 20
EXISTING_MAX = 64
STATUSES = ("active", "released")
LAUNCHES = ("pending", "started", "unknown")
VIAS = ("start", "switch", "release")
ENDED = ("released", "forced")
HANDOFF_KINDS = ("local", "github")
STALE_SECONDS = 24 * 3600
TOP_KEYS = {"version", "scope", "task", "repo", "retries", "current", "history"}
LEASE_KEYS = {"lease", "status", "launch", "via", "role", "agent", "model", "effort", "selector",
              "worktree", "key", "branch", "base", "acquired_at", "released_at", "stamp",
              "handoff", "forced", "session", "existing"}
STAMP_KEYS = {"branch", "head", "dirty", "fingerprint"}
HANDOFF_KEYS = {"kind", "ref", "sha256", "checked", "at"}
KEY_RE = re.compile(r"[0-9]{1,30}:[0-9]{1,30}")
HEAD_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
HEX_TOKEN = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{7,64}(?![0-9A-Za-z])")


class Invalid(ValueError):
    """A record that does not match the schema."""


class Conflict(Exception):
    """The lease changed under the caller (or is held by someone else)."""


def _fail(msg: str):
    raise Invalid(msg)


def _text(v, what: str, hi: int = 4096, null: bool = False, printable: bool = False) -> None:
    if v is None and null:
        return
    if not isinstance(v, str) or not 0 < len(v) <= hi or "\0" in v \
            or (printable and not v.isprintable()):
        _fail(f"{what} is not a valid string")


def _int(v, what: str, null: bool = False) -> None:
    if v is None and null:
        return
    if type(v) is not int or not 0 <= v <= 10**12:
        _fail(f"{what} is not a whole number")


def _exact(d, keys: set, what: str) -> None:
    if not isinstance(d, dict) or set(d) != keys:
        _fail(f"{what} has the wrong keys")


def _check_lease(c, ended: bool) -> None:
    _exact(c, LEASE_KEYS | ({"ended"} if ended else set()), "lease")
    if ended and c["ended"] not in ENDED:
        _fail("lease ended is not valid")
    if not isinstance(c["lease"], str) or not re.fullmatch(r"[0-9a-f]{16}", c["lease"]):
        _fail("lease id is not 16 hex digits")
    if c["status"] not in STATUSES or c["launch"] not in LAUNCHES or c["via"] not in VIAS:
        _fail("lease status, launch or via is not valid")
    for k in ("role", "agent", "model", "effort"):
        _text(c[k], k, 255, null=k != "role", printable=True)
    _text(c["selector"], "selector", 1024, printable=True)
    _text(c["worktree"], "worktree", null=True)
    if c["key"] is not None and not (isinstance(c["key"], str) and KEY_RE.fullmatch(c["key"])):
        _fail("worktree key is not valid")
    ex = c["existing"]
    if ex is not None and (c["via"] != "start" or not isinstance(ex, list)
                           or len(ex) > EXISTING_MAX or len(set(ex)) != len(ex)
                           or not all(isinstance(k, str) and KEY_RE.fullmatch(k) for k in ex)):
        _fail("existing worktrees are not valid")
    _text(c["branch"], "branch", 255, null=True, printable=True)
    if c["base"] is not None and not (isinstance(c["base"], str) and HEAD_RE.fullmatch(c["base"])):
        _fail("base is not a commit id")
    _int(c["acquired_at"], "acquired_at")
    _int(c["released_at"], "released_at", null=True)
    if type(c["forced"]) is not bool or c["session"] is not None:
        _fail("forced or session is not valid")
    if (c["status"] == "released") != (c["stamp"] is not None):
        _fail("stamp must be present exactly when the lease is released")
    if c["status"] == "released" and c["released_at"] is None:
        _fail("a released lease has no released_at")
    s = c["stamp"]
    if s is not None:
        _exact(s, STAMP_KEYS, "stamp")
        _text(s["branch"], "stamp branch", 255, null=True, printable=True)
        if not (isinstance(s["head"], str) and HEAD_RE.fullmatch(s["head"])) \
                or type(s["dirty"]) is not bool:
            _fail("stamp head or dirty is not valid")
        if s["fingerprint"] is not None and not (isinstance(s["fingerprint"], str)
                                                 and re.fullmatch(r"[0-9a-f]{16}", s["fingerprint"])):
            _fail("stamp fingerprint is not valid")
        if s["dirty"] != (s["fingerprint"] is not None):
            _fail("stamp fingerprint must be present exactly when dirty")
    h = c["handoff"]
    if h is not None:
        _exact(h, HANDOFF_KEYS, "handoff")
        if h["kind"] not in HANDOFF_KINDS or type(h["checked"]) is not bool:
            _fail("handoff kind or checked is not valid")
        _text(h["ref"], "handoff ref")
        if h["sha256"] is not None and not (isinstance(h["sha256"], str)
                                            and re.fullmatch(r"[0-9a-f]{64}", h["sha256"])):
            _fail("handoff sha256 is not valid")
        _int(h["at"], "handoff at")


def check(doc) -> dict:
    """The one validator: returns doc, or raises Invalid."""
    _exact(doc, TOP_KEYS, "record")
    if type(doc["version"]) is not int or doc["version"] != VERSION:
        _fail(f"record version {doc['version']!r} is not {VERSION}")
    _text(doc["scope"], "scope", 300)
    _text(doc["task"], "task", 255, printable=True)
    _text(doc["repo"], "repo", null=True)
    _int(doc["retries"], "retries")
    _check_lease(doc["current"], False)
    if not isinstance(doc["history"], list) or len(doc["history"]) > HISTORY_MAX:
        _fail("history is not a short list")
    for old in doc["history"]:
        _check_lease(old, True)
    return doc


def lease(lease_id: str, via: str, role: str, agent: str, model: str | None,
          effort: str | None, selector: str, worktree: str | None, key: str | None,
          branch: str | None, base: str | None, now: int, handoff: dict | None = None,
          existing: list | None = None) -> dict:
    """`existing`: for a `start` lease, the worktrees (keys) that existed when it began, so a
    worktree that did not can be recognised as the one it is creating; None: not recorded."""
    return {"lease": lease_id, "status": "active", "launch": "pending", "via": via,
            "role": role, "agent": agent, "model": model, "effort": effort,
            "selector": selector, "worktree": worktree, "key": key, "branch": branch,
            "base": base, "acquired_at": int(now), "released_at": None, "stamp": None,
            "handoff": handoff, "forced": False, "session": None, "existing": existing}


def _push(doc: dict, ended: str) -> list:
    return (doc["history"] + [dict(doc["current"], ended=ended)])[-HISTORY_MAX:]


def acquire(doc: dict | None, new: dict, task: str, scope: str, repo: str | None) -> dict:
    """A new record with `new` as the current lease. Raises Conflict while one is active."""
    if doc is None:
        return {"version": VERSION, "scope": scope, "task": task, "repo": repo, "retries": 0,
                "current": new, "history": []}
    if doc["current"]["status"] == "active":
        raise Conflict("active")
    return dict(doc, repo=repo or doc["repo"], retries=doc["retries"] + 1, current=new,
                history=_push(doc, "released"))


def force(doc: dict, new: dict) -> dict:
    """Replace an active lease (a person confirmed its process is gone)."""
    if doc["current"]["status"] != "active":
        raise Conflict("not active")
    return dict(doc, retries=doc["retries"] + 1, current=dict(new, forced=True),
                history=_push(doc, "forced"))


def _own(doc: dict, lease_id: str) -> dict:
    if doc is None or doc["current"]["lease"] != lease_id:
        raise Conflict("lease changed")
    return doc["current"]


def release(doc: dict, lease_id: str, stamp: dict, handoff: dict | None, now: int) -> dict:
    """Yield the lease: record the worktree state and the handoff. Releasing again updates both."""
    cur = _own(doc, lease_id)
    return dict(doc, current=dict(cur, status="released", stamp=stamp, handoff=handoff,
                                  released_at=int(now) if cur["released_at"] is None
                                  else cur["released_at"]))


def mark(doc: dict, lease_id: str, launch: str) -> dict:
    return dict(doc, current=dict(_own(doc, lease_id), launch=launch))


def bind(doc: dict, lease_id: str, worktree: str, key: str, branch: str | None) -> dict:
    """Record which worktree a `start` lease launched into, once it is known."""
    cur = _own(doc, lease_id)
    return dict(doc, current=dict(cur, worktree=worktree, key=key, existing=None,
                                  branch=cur["branch"] or branch))


def rollback(doc: dict, lease_id: str, previous: dict | None) -> dict | None:
    """What to store when the launch never began: the record before acquire (None: delete)."""
    _own(doc, lease_id)
    return previous


def stale(cur: dict, now: float, worktree_exists: bool) -> list[str]:
    """Labels only; nothing acts on them."""
    if cur["status"] != "active":
        return []
    if not worktree_exists:
        return ["worktree missing"]
    return ["idle over 24h"] if now - cur["acquired_at"] > STALE_SECONDS else []


def stamp_diff(a: dict, b: dict) -> str | None:
    """Why two stamps differ (HEAD, branch, then uncommitted changes), or None."""
    if a["head"] != b["head"]:
        return f"HEAD moved from {a['head'][:9]} to {b['head'][:9]}"
    if a["branch"] != b["branch"]:
        return f"branch changed from {a['branch'] or 'detached'} to {b['branch'] or 'detached'}"
    if a["dirty"] != b["dirty"] or a["fingerprint"] != b["fingerprint"]:
        return "uncommitted changes differ"
    return None


def hex_tokens(text: str, limit: int = 64) -> list[str]:
    """Distinct lowercase hex words of 7 to 64 digits (commit id candidates), in order."""
    seen: list[str] = []
    for m in HEX_TOKEN.finditer(text.lower()):
        if m.group(0) not in seen:
            seen.append(m.group(0))
        if len(seen) >= limit:
            break
    return seen


def names_state(text: str, branch: str | None, heads: list[str], dirty: bool) -> list[str]:
    """What the handoff text fails to name: the commit (any of `heads`, full ids the caller has
    accepted: HEAD, or an ancestor whose only later change is the handoff itself), the branch,
    and the word `dirty` for uncommitted changes. Empty when it matches."""
    low = text.lower()
    problems = []
    if not any(h.startswith(t) for t in hex_tokens(low) for h in heads):
        problems.append(f"HEAD {heads[0][:9]}")
    if branch and branch not in text:
        problems.append(f"branch {branch}")
    if dirty and not re.search(r"\bdirty\b", low):
        problems.append('the uncommitted changes (say "dirty")')
    return problems
