"""Workflow file format (versions 1 and 2) and its validator.

A workflow is JSON: {"version": 1 or 2, "name": str?, "max_launches": int?, "tasks": [task, ...]}.
Task fields (unknown keys are errors, so later versions can add fields safely):
  id (required), objective (required), role, provider, model, effort, depends_on [id],
  files [path] (owned: no other task may own the same path), docs [path] (read only),
  outputs [path], acceptance [str], validation [[argv, ...]] (allowlisted, no shell),
  budget {max_minutes, max_tokens}, retry {max_attempts}, status, risk (low|high).
Version 2 adds optional task fields (V2_TASK_KEYS): `fan_out` (static shards, see expand.py) and
`when` (conditional checker tasks, see conditions.py) and `reuse` (the decision to continue a
dependency's worker, see pool.py; recorded, never executed). A
version 2 file is expanded into plain version 1 tasks by wfgraph.expand and then validated with
the version 1 rules, so ids, dependencies, ownership and the launch cap are checked on the
expanded tasks. A version 1 file refuses those keys. Roles (ROLES) include the specialist roles scout, verifier, security-reviewer and integration.
The read-only ones (READ_ONLY_ROLES: scout, planner, reviewer, verifier, security-reviewer)
cannot own `files`; their report paths go under `outputs`.
Initial status can be pending, done, failed or blocked: `running` is runtime state only.
Validation collects every problem; it never executes anything. Owned paths are compared by
name only (normalized, Unicode NFC, case-insensitive; `..` and absolute paths refused). It does
not touch the filesystem, so a symlink or hard link that makes two names one file is not seen:
parallel tasks must each run in their own worktree and branch, and git reports real conflicts.
"""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import stat
import unicodedata
from pathlib import Path

from . import providers

SCHEMA_VERSIONS = (1, 2)
SCHEMA_VERSION = 2  # the latest
PROVIDERS = tuple(providers.PROVIDERS)
ROLES = ("planner", "implementer", "reviewer", "reconciler", "docs", "auditor", "scout",
         "verifier", "security-reviewer", "integration")
# Read-only specialist roles (#64) cannot own `files` (outputs are report artifacts, allowed).
# Must equal wfspecialist.READ_ONLY (a test checks it: this package cannot import that module).
READ_ONLY_ROLES = ("scout", "planner", "reviewer", "verifier", "security-reviewer")
RISKS = ("low", "high")  # only `high` asks for an independent review
STATUSES = ("pending", "running", "done", "failed", "blocked")
INITIAL_STATUSES = tuple(x for x in STATUSES if x != "running")  # running is runtime state
EFFORTS = ("low", "medium", "high")
# Executables a validation command may start. Matched on argv[0] exactly (no path, no shell).
ALLOWED_COMMANDS = ("python3", "pytest", "make", "npm", "ruff", "mypy", "cargo", "go", "node")
# Flags that make an interpreter run code written in the graph itself. A validation command may
# only run code that is in the repository (a script, a test runner), never code from the plan.
INLINE_CODE_FLAGS = {"python3": re.compile(r"-[A-Za-z]*c|--command"),
                     "node": re.compile(r"-[A-Za-z]*[ep]|--eval|--print|--input-type.*")}
DEFAULT_MAX_LAUNCHES = 10
MAX_PATH_CHARS, MAX_PATH_PARTS = 1024, 64  # bounds the ancestor keys ownership builds
MAX_DEPTH = 32  # the schema nests about 4 levels; deeper input is refused before it is walked
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # used with fullmatch: `$` accepts "a\n"
TASK_KEYS = {"id", "objective", "role", "provider", "model", "effort", "depends_on", "files",
             "docs", "outputs", "acceptance", "validation", "budget", "retry", "status", "risk"}
V2_TASK_KEYS = {"fan_out", "when", "reuse"}  # only in a version 2 file
TOP_KEYS = {"version", "name", "max_launches", "tasks"}
BUDGET_KEYS = {"max_minutes", "max_tokens"}


class WorkflowError(Exception):
    """The workflow file could not be read or is not valid; `errors` lists each problem."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _no_duplicates(pairs: list) -> dict:
    seen: set = set()
    for k, _ in pairs:
        if k in seen:
            raise ValueError(f"duplicate member {k!r}; each key may appear once per object")
        seen.add(k)
    return dict(pairs)


def load(path: Path) -> dict:
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):  # a named pipe would block forever
            raise WorkflowError([f"cannot read {_show(str(path))}: not a regular file"])
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkflowError([f"cannot read {_show(str(path))}: {exc}"])
    return loads(text, _show(str(path)))


def loads(text: str, where: str) -> dict:
    """Parse workflow JSON text: duplicate keys and absurd nesting are refused."""
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as exc:  # RecursionError: absurdly nested arrays
        raise WorkflowError([f"{where} is not valid JSON: {exc}"])
    depth = _depth(data)
    if depth > MAX_DEPTH:
        raise WorkflowError([f"{where} is nested deeper than {MAX_DEPTH} levels"])
    return data


def _depth(value) -> int:
    """Nesting depth of parsed JSON, counted without recursion."""
    deepest, todo = 0, [(value, 1)]
    while todo:
        v, d = todo.pop()
        if isinstance(v, dict):
            v = list(v.values())
        if isinstance(v, list):
            deepest = max(deepest, d)
            todo.extend((x, d + 1) for x in v)
    return deepest


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _strs(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x for x in v)


def _clean(s: str) -> bool:
    """No NUL or other control characters: such a string cannot name a file or an argument."""
    return all(c.isprintable() for c in s)


def _norm(p: str) -> str:
    """Comparison key for an owned path: normalized, NFC, case-folded. Names only: symlinks and
    hard links are not resolved (see the module docstring)."""
    nfc = unicodedata.normalize
    folded = nfc("NFC", posixpath.normpath(p).strip("/")).casefold()
    return nfc("NFC", folded)  # folding can leave the text denormalized


def _show(s: str) -> str:
    """An id for a message: as is when printable, else its repr (a lone surrogate would crash the
    UTF-8 output, a newline would forge a line)."""
    return s if s.isprintable() else repr(s)


def _too_big(p: str) -> bool:
    """An owned path past the length or part limits (parts counted, not slashes)."""
    return len(p) > MAX_PATH_CHARS or sum(1 for x in p.split("/") if x not in ("", ".")) \
        > MAX_PATH_PARTS


def path_problem(p: str) -> str | None:
    """Why `p` is not a valid files/docs/outputs path (control, separator, big, outside), or
    None. The one rule `validate` applies; discover uses it to drop paths a task would refuse."""
    if not _clean(p):
        return "control"
    if "\\" in p:
        return "separator"
    if _too_big(p):
        return "big"
    n = _norm(p)
    if p.startswith("/") or ".." in p.split("/") or n in ("", ".") \
            or ntpath.splitdrive(p)[0] or ntpath.splitdrive(n)[0]:
        # C:/x and D:x (also as ./C:/x) are not repo-relative either
        return "outside"
    return None


def _overlaps(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def task_attempts(task: dict) -> int:
    retry = task.get("retry")
    n = retry.get("max_attempts", 1) if isinstance(retry, dict) else 1
    return n if _int(n) and 1 <= n <= 5 else 1  # an invalid policy is reported by the schema


def planned_launches(data: dict) -> int:
    """One launch per attempt of every task (a retry policy plans extra launches)."""
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        return 0
    return sum(task_attempts(t) for t in tasks if isinstance(t, dict))


def _check_task(t: dict, where: str, errors: list[str], task_keys=TASK_KEYS,
                v2_hint: bool = False, custom: dict | None = None) -> None:
    """`custom` maps a custom role name to whether it is read-only (from the role catalog)."""
    custom = custom or {}
    for key in sorted(set(t) - task_keys):
        hint = ' (needs "version": 2)' if v2_hint and key in V2_TASK_KEYS else ""
        errors.append(f"{where}: unknown field {key!r}{hint}")
    if not isinstance(t.get("objective"), str) or not t["objective"].strip():
        errors.append(f"{where}: objective must be a non-empty string")
    for key, allowed in (("role", ROLES + tuple(custom)), ("effort", EFFORTS),
                         ("status", INITIAL_STATUSES)):
        if key in t and t[key] not in allowed:
            errors.append(f"{where}: {key} {t[key]!r} is not one of {', '.join(allowed)}"
                          if key != "role" else f"{where}: unknown role {t[key]!r} "
                          f"(one of {', '.join(allowed)})")
    role = t.get("role")
    if isinstance(role, str) and (role in READ_ONLY_ROLES or custom.get(role)) and t.get("files"):
        errors.append(f"{where}: role {t['role']} is read-only and cannot own files "
                      "(list report paths under outputs, or change the role)")
    if t.get("role") == "auditor" and not t.get("outputs"):
        errors.append(f"{where}: an auditor needs outputs: its first output is the findings file")
    if "risk" in t and t["risk"] not in RISKS:
        errors.append(f"{where}: risk {t['risk']!r} is not one of {', '.join(RISKS)}")
    if "provider" in t and t["provider"] not in PROVIDERS:
        errors.append(f"{where}: unknown provider {t['provider']!r} "
                      f"(one of {', '.join(PROVIDERS)})")
    if "model" in t and (not isinstance(t["model"], str) or not t["model"]):
        errors.append(f"{where}: model must be a non-empty string")
    for key in ("depends_on", "files", "docs", "outputs", "acceptance"):
        if key in t and not _strs(t[key]):
            errors.append(f"{where}: {key} must be a list of non-empty strings")
    for key in ("files", "docs", "outputs"):
        for p in t.get(key, []) if _strs(t.get(key, [])) else []:
            bad = path_problem(p)
            if bad == "control":
                errors.append(f"{where}: {key} path {p!r} has control characters")
            elif bad == "separator":
                errors.append(f"{where}: {key} path {p!r} must use / as the separator")
            elif bad == "big":
                errors.append(f"{where}: {key} path is longer than {MAX_PATH_CHARS} characters "
                              f"or has more than {MAX_PATH_PARTS} parts")
            elif bad == "outside":
                errors.append(f"{where}: {key} path {p!r} must be relative and inside the repo")
    if "validation" in t:
        cmds = t["validation"]
        if not isinstance(cmds, list):
            errors.append(f"{where}: validation must be a list of argv lists")
        else:
            for i, argv in enumerate(cmds):
                if not _strs(argv) or not argv:
                    errors.append(f"{where}: validation[{i}] must be an argv list of strings "
                                  f"(no shell strings)")
                elif not all(_clean(a) for a in argv):
                    errors.append(f"{where}: validation[{i}] has control characters")
                elif argv[0] in INLINE_CODE_FLAGS and any(
                        INLINE_CODE_FLAGS[argv[0]].fullmatch(a) for a in argv[1:]):
                    errors.append(f"{where}: validation[{i}] runs inline code; use a script file "
                                  "in the repository")
                elif argv[0] not in ALLOWED_COMMANDS:
                    errors.append(f"{where}: validation command {argv[0]!r} is outside the "
                                  f"allowlist ({', '.join(ALLOWED_COMMANDS)})")
    if "budget" in t:
        b = t["budget"]
        if not isinstance(b, dict) or set(b) - BUDGET_KEYS \
                or not all(_int(v) and v > 0 for v in b.values()):
            errors.append(f"{where}: budget must be an object with positive integer "
                          f"{' and/or '.join(sorted(BUDGET_KEYS))}")
    if "retry" in t:
        r = t["retry"]
        if not isinstance(r, dict) or set(r) - {"max_attempts"} \
                or not _int(r.get("max_attempts", 1)) or not 1 <= r.get("max_attempts", 1) <= 5:
            errors.append(f"{where}: retry must be {{\"max_attempts\": 1..5}}")


def _find_cycle(deps: dict[str, list[str]]) -> list[str] | None:
    """Depth-first search with an explicit stack (a long chain must not hit the recursion limit)."""
    state: dict[str, int] = {}  # 1 = on the path, 2 = finished
    for root in sorted(deps):
        if root in state:
            continue
        path = [root]
        state[root] = 1
        todo = [iter(sorted(n for n in deps[root] if n in deps))]
        while todo:
            nxt = next(todo[-1], None)
            if nxt is None:
                state[path.pop()] = 2
                todo.pop()
            elif state.get(nxt) == 1:
                return path[path.index(nxt):] + [nxt]
            elif nxt not in state:
                state[nxt] = 1
                path.append(nxt)
                todo.append(iter(sorted(n for n in deps[nxt] if n in deps)))
    return None


def validate(data, max_launches: int | None = None, custom: dict | None = None) -> list[str]:
    """Return every problem found (empty list = valid). `max_launches` overrides the file's.
    Version 2 is expanded first; the version 1 rules then run on the expanded tasks."""
    if isinstance(data, dict) and _int(data.get("version")) and data["version"] == 2:
        from . import expand  # lazy: expand imports this module
        problems = expand.check(data, custom)
        if problems:
            return problems
        return _validate_core(expand.expand(data), max_launches, TASK_KEYS | V2_TASK_KEYS,
                              custom=custom)
    return _validate_core(data, max_launches, TASK_KEYS, v2_hint=True, custom=custom)


def _validate_core(data, max_launches: int | None, task_keys,
                   v2_hint: bool = False, custom: dict | None = None) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["workflow must be a JSON object"]
    for key in sorted(set(data) - TOP_KEYS):
        errors.append(f"unknown top-level field {key!r}")
    version = data.get("version")
    if not (_int(version) and version in SCHEMA_VERSIONS):
        errors.append(f"version must be 1 or 2, got {data.get('version')!r}")
    if "name" in data and not isinstance(data["name"], str):
        errors.append("name must be a string")
    cap = max_launches if max_launches is not None else data.get("max_launches",
                                                                   DEFAULT_MAX_LAUNCHES)
    declared = data.get("max_launches", DEFAULT_MAX_LAUNCHES)
    if not _int(declared) or declared < 1:  # a runtime override must not mask a bad field
        errors.append("max_launches must be a positive integer")
        cap = None
    elif not _int(cap) or cap < 1:
        errors.append("max_launches must be a positive integer")
        cap = None
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        errors.append("tasks must be a non-empty list")
        return errors

    seen: set[str] = set()
    deps: dict[str, list[str]] = {}
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            errors.append(f"tasks[{i}] must be an object")
            continue
        tid = t.get("id")
        if not isinstance(tid, str) or not ID_RE.fullmatch(tid):
            errors.append(f"tasks[{i}]: id must match {ID_RE.pattern}, got {tid!r}")
            where = f"tasks[{i}]"
        else:
            where = f"task {tid}"
            if tid in seen:
                errors.append(f"duplicate task id {tid!r}")
            seen.add(tid)
            if _strs(t.get("depends_on", [])):
                deps.setdefault(tid, list(t.get("depends_on", [])))
        _check_task(t, where, errors, task_keys, v2_hint and version == 1, custom)

    status = {t["id"]: t.get("status", "pending") for t in tasks
              if isinstance(t, dict) and isinstance(t.get("id"), str)}
    for tid in sorted(deps):
        st = status.get(tid)
        if st in ("done", "failed"):  # it cannot have run while a dependency is not done
            for d in deps[tid]:
                if d in status and status[d] != "done":
                    errors.append(f"task {tid}: initial status {st} but dependency {d!r} "
                                  f"is {status[d] if status[d] in STATUSES else repr(status[d])}")
        elif st == "blocked" and not any(status.get(d) in ("failed", "blocked")
                                         for d in deps[tid]):
            errors.append(f"task {tid}: initial status blocked needs a failed or blocked "
                          f"dependency")
        for d in deps[tid]:
            if d == tid:
                errors.append(f"task {tid}: depends on itself")
            elif d not in seen:
                errors.append(f"task {tid}: missing dependency {d!r}")
    cycle = _find_cycle({k: [d for d in v if d != k] for k, v in deps.items()})
    if cycle:
        errors.append("dependency cycle: " + " -> ".join(cycle))

    owners: list[tuple[str, str, str]] = []  # (comparison key, task id, as written)
    for t in tasks:
        if isinstance(t, dict) and isinstance(t.get("id"), str) and _strs(t.get("files", [])):
            owners += [(_norm(p), t["id"], p) for p in t.get("files", [])
                       if _clean(p) and "\\" not in p and not _too_big(p)]
    # Linear in paths x depth (not paths squared): remember, per path and per ancestor
    # directory, which earlier task owns something there.
    exact: dict[str, dict[str, str]] = {}   # key -> {task: path as written}
    below: dict[str, dict[str, str]] = {}   # directory key -> {task: a path owned under it}
    reported: set[tuple[str, str]] = set()
    for key, task, written in owners:
        if task in exact.get(key, {}):
            continue  # a repeated declaration adds nothing (and must not cost a rescan)
        parts = key.split("/")
        ancestors = ["/".join(parts[:n]) for n in range(1, len(parts))]
        hits = [(t, w, key) for t, w in exact.get(key, {}).items()]
        for anc in ancestors:  # an earlier owner of a parent directory
            hits += [(t, w, anc) for t, w in exact.get(anc, {}).items()]
        hits += [(t, w, key) for t, w in below.get(key, {}).items()]  # earlier owner below me
        for other, other_written, _ in hits:
            if other != task and (other, task) not in reported:
                reported.add((other, task))
                same = _norm(other_written) == key
                errors.append(f"tasks {_show(other)} and {_show(task)} both own {other_written!r}"
                              + ("" if same else f" / {written!r}"))
        exact.setdefault(key, {}).setdefault(task, written)
        for anc in ancestors:
            below.setdefault(anc, {}).setdefault(task, written)

    if cap is not None:
        planned = planned_launches(data)
        if planned > cap:
            errors.append(f"planned launches {planned} exceed the cap {cap}")
    return errors
