"""Task ownership leases: who may write in a task's worktree. Pure: no subprocess, network or
file access (the caller reads and writes the record under a lock).

One record per task (`<state dir>/owners/<scope>.json`) holds the current lease and at most
HISTORY_MAX earlier ones. A lease is `active` until its writer yields it with `release`, which
records the worktree state (stamp) and the handoff the writer left. Whether the old writer
really stopped is not known to aw: release is the only automatic signal, and it is advisory.
"""
from __future__ import annotations

import os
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
              "handoff", "forced", "session", "existing", "took_over"}
STAMP_KEYS = {"branch", "head", "dirty", "fingerprint"}
HANDOFF_KEYS = {"kind", "ref", "sha256", "checked", "at"}
TOOK_OVER_ID = {"local": re.compile(r"[0-9a-f]{64}"), "github": re.compile(r"0|[1-9][0-9]{0,19}")}
KEY_RE = re.compile(r"(0|[1-9][0-9]{0,29}):(0|[1-9][0-9]{0,29})")  # as str(st_dev):str(st_ino) writes it
HEAD_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
GITHUB_COMMENT_RE = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/([1-9][0-9]{0,9})"
    r"#issuecomment-([0-9]{1,20})")
TS_MAX = 253402300799  # 9999-12-31: the last second a datetime can show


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


def _int(v, what: str, null: bool = False, hi: int = 10**12) -> None:
    if v is None and null:
        return
    if type(v) is not int or not 0 <= v <= hi:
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
                           or len(ex) > EXISTING_MAX
                           or not all(isinstance(k, str) and KEY_RE.fullmatch(k) for k in ex)
                           or len(set(ex)) != len(ex)):
        _fail("existing worktrees are not valid")
    t = c["took_over"]
    if t is not None and (c["via"] != "switch" or not isinstance(t, dict)
                          or set(t) != {"kind", "id"} or t["kind"] not in HANDOFF_KINDS
                          or not isinstance(t["id"], str)
                          or not TOOK_OVER_ID[t["kind"]].fullmatch(t["id"])):
        _fail("took_over is not valid")
    _text(c["branch"], "branch", 255, null=True, printable=True)
    if c["base"] is not None and not (isinstance(c["base"], str) and HEAD_RE.fullmatch(c["base"])):
        _fail("base is not a commit id")
    _int(c["acquired_at"], "acquired_at", hi=TS_MAX)
    _int(c["released_at"], "released_at", null=True, hi=TS_MAX)
    if c["worktree"] is not None and not os.path.isabs(c["worktree"]):
        _fail("worktree is not an absolute path")
    if (c["worktree"] is None) != (c["key"] is None):
        _fail("worktree and key must both be set or both be empty")
    if c["via"] == "release" and c["status"] != "released":
        _fail("a lease made by release is released")
    if type(c["forced"]) is not bool or c["session"] is not None:
        _fail("forced or session is not valid")
    if c["status"] != "released" and c["stamp"] is not None:
        _fail("only a released lease has a stamp")
    if c["status"] == "released" and c["stamp"] is None and (
            c["worktree"] is not None or c["via"] != "start" or c["handoff"] is not None):
        _fail("a released lease has a stamp, unless it is a start that made no worktree")
    if c["status"] == "released" and c["released_at"] is None:
        _fail("a released lease has no released_at")
    if c["released_at"] is not None and c["released_at"] < c["acquired_at"]:
        _fail("released_at is before acquired_at")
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
        if h["kind"] == "local":  # a file aw read: absolute path, content digest, checked
            if not os.path.isabs(h["ref"]) or h["sha256"] is None or h["checked"] is not True:
                _fail("a local handoff needs an absolute path, a digest and checked")
        elif not GITHUB_COMMENT_RE.fullmatch(h["ref"]) or h["sha256"] is not None \
                or h["checked"] is not False:  # a comment URL aw never read
            _fail("a github handoff needs a comment URL, no digest and not checked")
        _int(h["at"], "handoff at", hi=TS_MAX)


def check(doc) -> dict:
    """The one validator: returns doc, or raises Invalid."""
    _exact(doc, TOP_KEYS, "record")
    if type(doc["version"]) is not int or doc["version"] != VERSION:
        _fail(f"record version {doc['version']!r} is not {VERSION}")
    _text(doc["scope"], "scope", 300)
    _text(doc["task"], "task", 255, printable=True)
    _text(doc["repo"], "repo", null=True)
    if doc["repo"] is not None and not os.path.isabs(doc["repo"]):
        _fail("repo is not an absolute path")
    _int(doc["retries"], "retries")
    _check_lease(doc["current"], False)
    if doc["repo"] is None and doc["current"]["key"] is None and doc["current"]["via"] == "start":
        _fail("an unbound start lease needs the repository it started in")
    if not isinstance(doc["history"], list) or len(doc["history"]) > HISTORY_MAX:
        _fail("history is not a short list")
    for old in doc["history"]:
        _check_lease(old, True)
    return doc


def lease(lease_id: str, via: str, role: str, agent: str, model: str | None,
          effort: str | None, selector: str, worktree: str | None, key: str | None,
          branch: str | None, base: str | None, now: int, handoff: dict | None = None,
          existing: list | None = None, took_over: dict | None = None) -> dict:
    """`existing`: for a `start` lease, the worktrees (keys) that existed when it began, so a
    worktree that did not can be recognised as the one it is creating; None: not recorded.
    `took_over`: for a `switch` lease, the identity of the handoff it took over from. It is fixed
    for the life of the lease: every release keeps it."""
    return {"lease": lease_id, "status": "active", "launch": "pending", "via": via,
            "role": role, "agent": agent, "model": model, "effort": effort,
            "selector": selector, "worktree": worktree, "key": key, "branch": branch,
            "base": base, "acquired_at": int(now), "released_at": None, "stamp": None,
            "handoff": handoff, "forced": False, "session": None, "existing": existing,
            "took_over": took_over}


def handoff_identity(h: dict) -> dict:
    """What makes two handoffs the same one: the content digest of a local file (wherever it
    lives), the numeric comment id of a GitHub comment (comment ids are global, so the owner, the
    repository and leading zeros of the URL cannot make an alias)."""
    if h["kind"] == "local":
        return {"kind": "local", "id": h["sha256"]}
    m = GITHUB_COMMENT_RE.fullmatch(h["ref"])
    return {"kind": "github", "id": str(int(m.group(4)))}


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
    """Yield the lease: record the worktree state and the handoff. Releasing again updates both,
    and the time (the caller does not write a release that changed nothing)."""
    cur = _own(doc, lease_id)
    return dict(doc, current=dict(cur, status="released", stamp=stamp, handoff=handoff,
                                  branch=stamp["branch"], released_at=int(now)))


def release_unbound(doc: dict, lease_id: str, now: int) -> dict:
    """Yield a `start` lease that never learned its worktree: the start made none. It has no
    stamp and no handoff (there is nothing to hand over)."""
    cur = _own(doc, lease_id)
    if cur["via"] != "start" or cur["key"] is not None or cur["status"] != "active":
        raise Conflict("not an unbound start lease")
    return dict(doc, current=dict(cur, status="released", stamp=None, handoff=None,
                                  existing=None, released_at=int(now)))


def mark(doc: dict, lease_id: str, launch: str) -> dict:
    return dict(doc, current=dict(_own(doc, lease_id), launch=launch))


def bind(doc: dict, lease_id: str, worktree: str, key: str, branch: str | None,
         base: str | None = None) -> dict:
    """Record which worktree a `start` lease belongs to, once a release names it (aw never
    guesses it). The branch is the one observed there (Orca may suffix a taken name); `base` is
    the observed HEAD, kept as it was when none is given."""
    cur = _own(doc, lease_id)
    return dict(doc, current=dict(cur, worktree=worktree, key=key, existing=None, branch=branch,
                                  base=base if base is not None else cur["base"]))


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


# The handoff grammar a local HANDOFF.md must follow (docs: README "Ownership and handoffs").
# A field is a whole line that starts with its label (after an optional list marker):
#   HEAD: <sha>            or   HEAD: <sha> dirty: <files not committed>
#   Worktree / branch: <path> / <branch>     (or `Branch: <branch>`, only a name)
# The label may be bold, italic or in backticks, and so may the SHA and the branch name, each
# wrapped in a balanced pair. Exactly one line of each; nothing else on the line. A line that
# does not start with a label (a checks row quoting `git show HEAD:a.txt`) is not a field.
_W = r"(?P<w>\*\*|__|\*|_|`)?"
_CLOSE = r"(?(w)(?:(?P=w)[ \t]*:|:(?P=w))|[ \t]*:)"
_LEAD = r"^[ \t]*(?:[-*+][ \t]+)?"
HEAD_LINE = re.compile(_LEAD + _W + r"head" + _CLOSE + r"(?P<rest>.*)$", re.I)
BRANCH_LINE = re.compile(_LEAD + _W + r"(?P<wt>worktree[ \t]*/[ \t]*)?branch" + _CLOSE
                         + r"(?P<rest>.*)$", re.I)
SHA_VALUE = re.compile(r"[ \t]+(?P<q>\*\*|__|\*|_|`)?(?P<sha>[0-9a-f]{7,64})(?(q)(?P=q))"
                       r"(?P<tail>.*)$")
DIRTY_TAIL = re.compile(r"[ \t]+(?P<w>\*\*|__|\*|_|`)?dirty(?(w)(?:(?P=w)[ \t]*:|:(?P=w))"
                        r"|[ \t]*:)[ \t]+(?P<files>\S.*?)[ \t]*$", re.I)
OTHER_FIELD = re.compile(r"(?i)(?<![\w-])[*_`]*(?:head|branch|dirty)[*_`]*[ \t]*:")
# A second field label inside a branch line's value: after whitespace or at its start.
SECOND_FIELD = re.compile(r"(?i)(?:^|[ \t])[*_`]*(?:head|dirty|(?:worktree[ \t]*/[ \t]*)?branch)"
                          r"[*_`]*[ \t]*:")
NO_FILES = {"no", "none", "false", "n/a", "na", "nothing", "clean", "-", "null", "nil"}
LINES = re.compile(r"\r\n|\n|\r")


def _claims(text: str, pattern) -> list:
    return [m for m in (pattern.match(ln) for ln in LINES.split(text)) if m]


def _head_value(m):
    """(sha, dirty files or None, problem) of one HEAD line."""
    v = SHA_VALUE.match(m["rest"])
    if not v:
        return None, None, "the HEAD field does not start with a commit SHA"
    tail = v["tail"]
    if not tail.strip():
        return v["sha"], None, None
    d = DIRTY_TAIL.fullmatch(tail)
    if not d:
        return v["sha"], None, ('the HEAD field has text after the SHA that is not '
                                '"dirty: <files>"')
    files = d["files"]
    if OTHER_FIELD.search(files):
        return v["sha"], None, "the HEAD field holds a second field on its line"
    if files.strip("*_`.() ").lower() in NO_FILES:
        return v["sha"], None, '"dirty:" must list the uncommitted files, not say there are none'
    return v["sha"], files, None


def head_sha(text: str) -> str | None:
    """The commit SHA of the handoff's one well-formed HEAD line, else None."""
    fields = _claims(text, HEAD_LINE)
    if len(fields) != 1:
        return None
    sha, _, problem = _head_value(fields[0])
    return None if problem else sha


def _branch_value(m) -> tuple[str, str | None]:
    """(branch value, problem) of one branch line. `Worktree / branch: <path> / <branch>` takes
    the text after the last " / " (the path may hold slashes and spaces); `Branch: <branch>`
    takes the whole value, which is only a branch name. A second field on the line is a
    problem in both forms."""
    value = m["rest"].strip()
    if SECOND_FIELD.search(value):
        return value, "the branch field holds a second field on its line"
    if m["wt"] and " / " in value:
        value = value.rsplit(" / ", 1)[-1].strip()
    return value, None


def _unwrap(token: str) -> str:
    for w in ("**", "__", "*", "_", "`"):
        if len(token) > 2 * len(w) and token.startswith(w) and token.endswith(w):
            return token[len(w):-len(w)]
    return token


def names_state(text: str, branch: str | None, heads: list[str], dirty: bool) -> list[str]:
    """What the handoff text fails to state, under the grammar above, for a worktree at `branch`
    (None when detached) whose HEAD is `heads[0]`; `heads` also holds an ancestor commit the
    caller has accepted (the only path changed since being the handoff itself). Empty when it
    follows the grammar and matches."""
    problems = []
    fields = _claims(text, HEAD_LINE)
    if not fields:
        problems.append("no HEAD field")
    elif len(fields) > 1:
        problems.append(f"{len(fields)} HEAD fields")
    else:
        sha, files, problem = _head_value(fields[0])
        if problem:
            problems.append(problem)
        else:
            if not any(h.startswith(sha) for h in heads):
                problems.append(f"HEAD field names {sha}, not HEAD {heads[0][:7]}")
            if dirty and files is None:
                problems.append('says clean but the worktree has uncommitted changes (add '
                                '"dirty: <files>")')
            elif files is not None and not dirty:
                problems.append("says dirty: but the worktree is clean")
    if branch:
        named = _claims(text, BRANCH_LINE)
        if not named:
            problems.append("no branch field")
        elif len(named) > 1:
            problems.append(f"{len(named)} branch fields")
        else:
            raw, problem = _branch_value(named[0])
            if problem:
                problems.append(problem)
            elif re.search(r"\s", raw) or branch not in (raw, _unwrap(raw)):
                problems.append(f"branch field names {raw or 'nothing'}, not {branch}"
                                if not re.search(r"\s", raw) else
                                "the branch field has more than the branch name"
                                + (' after the last " / "' if named[0]["wt"] else ""))
    return problems
