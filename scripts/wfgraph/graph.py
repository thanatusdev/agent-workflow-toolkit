"""Workflow file format (version 1) and its validator.

A workflow is JSON: {"version": 1, "name": str?, "max_launches": int?, "tasks": [task, ...]}.
Task fields (unknown keys are errors, so later versions can add fields safely):
  id (required), objective (required), role, provider, model, effort, depends_on [id],
  files [path] (owned: no other task may own the same path), docs [path] (read only),
  outputs [path], acceptance [str], validation [[argv, ...]] (allowlisted, no shell),
  budget {max_minutes, max_tokens}, retry {max_attempts}, status.
Initial status can be pending, done, failed or blocked: `running` is runtime state only.
Validation collects every problem; it never executes anything. Owned paths are compared
case-insensitively, and with `root` also after resolving symlinks.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import unicodedata
from pathlib import Path

SCHEMA_VERSION = 1
PROVIDERS = ("claude", "codex", "antigravity", "gemini")
ROLES = ("planner", "implementer", "reviewer", "docs")
STATUSES = ("pending", "running", "done", "failed", "blocked")
INITIAL_STATUSES = tuple(x for x in STATUSES if x != "running")  # running is runtime state
EFFORTS = ("low", "medium", "high")
# Executables a validation command may start. Matched on argv[0] exactly (no path, no shell).
ALLOWED_COMMANDS = ("python3", "pytest", "make", "npm", "ruff", "mypy", "cargo", "go", "node")
DEFAULT_MAX_LAUNCHES = 10
MAX_DEPTH = 32  # the schema nests about 4 levels; deeper input is refused before it is walked
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # used with fullmatch: `$` accepts "a\n"
TASK_KEYS = {"id", "objective", "role", "provider", "model", "effort", "depends_on", "files",
             "docs", "outputs", "acceptance", "validation", "budget", "retry", "status"}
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
            raise WorkflowError([f"cannot read {path}: not a regular file"])
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkflowError([f"cannot read {path}: {exc}"])
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as exc:  # RecursionError: absurdly nested arrays
        raise WorkflowError([f"{path} is not valid JSON: {exc}"])
    depth = _depth(data)
    if depth > MAX_DEPTH:
        raise WorkflowError([f"{path} is nested deeper than {MAX_DEPTH} levels"])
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


def _norm(p: str, root: str | None = None) -> str:
    """Case-folded repo-relative path; with `root`, symlinks are resolved first."""
    raw = p
    n = posixpath.normpath(raw).strip("/")
    if root is not None:
        # Resolve the raw path: `..` after a symlink means the link target's parent, so it
        # must not be collapsed textually first.
        real_root = os.path.realpath(root)
        real = os.path.realpath(os.path.join(real_root, raw.lstrip("/")))
        if real == real_root or real.startswith(real_root + os.sep):
            n = os.path.relpath(real, real_root).replace(os.sep, "/")
        else:
            n = "../" + n  # resolves outside the repo: _check_task refuses it
    return unicodedata.normalize("NFC", n).casefold()


MAX_WALK = 20000


def _file_ids(p: str, root: str | None) -> tuple[frozenset, bool]:
    """Identities (device, inode) of the entries an owned path claims, and whether the scan was
    incomplete (cap reached or an unreadable directory): the caller must refuse then, because
    an unfinished scan could miss a shared file.
    The entry itself counts, even a symlink (by its own inode), plus its target file, plus
    every file and symlink under it when it is a directory. A path whose entry or target is
    outside `root` scans nothing. Needs `root`; without it the result is empty."""
    if root is None:
        return frozenset(), False
    real_root = os.path.realpath(root)
    inside = lambda q: q == real_root or q.startswith(real_root + os.sep)
    # `a/b/`, `a/./b` and `a/b/.` all name the entry `b`; `..` stays (it follows symlinks)
    parts = [c for c in p.split("/") if c not in ("", ".")]
    rel = "/".join(parts)
    parent = os.path.realpath(os.path.join(real_root, "/".join(parts[:-1])))
    top = os.path.realpath(os.path.join(real_root, rel))
    if not parts or not inside(top) or not inside(parent):
        return frozenset(), False
    ids: set = set()
    partial = False

    def add(path: str, follow: bool) -> None:
        st = os.stat(path) if follow else os.lstat(path)
        if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            ids.add((st.st_dev, st.st_ino))

    def unreadable(_exc) -> None:
        nonlocal partial
        partial = True

    try:
        if parts[-1] != "..":
            add(os.path.join(parent, parts[-1]), follow=False)  # the entry, as named
        if os.path.isdir(top):
            visited = 0
            for dirpath, dirs, names in os.walk(top, onerror=unreadable):  # symlinks are listed
                for name in names + [d for d in dirs if os.path.islink(os.path.join(dirpath, d))]:
                    try:
                        add(os.path.join(dirpath, name), follow=False)
                    except OSError:
                        partial = True
                visited += len(names) + len(dirs)
                if visited > MAX_WALK:  # bounds the work, not just the distinct inodes
                    return frozenset(ids), True
        else:
            add(top, follow=True)
    except (OSError, ValueError):
        pass
    return frozenset(ids), partial


def _overlaps(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def task_attempts(task: dict) -> int:
    retry = task.get("retry")
    return retry.get("max_attempts", 1) if isinstance(retry, dict) and _int(
        retry.get("max_attempts", 1)) else 1


def planned_launches(data: dict) -> int:
    """One launch per attempt of every task (a retry policy plans extra launches)."""
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        return 0
    return sum(task_attempts(t) for t in tasks if isinstance(t, dict))


def _check_task(t: dict, where: str, errors: list[str], root: str | None = None) -> None:
    for key in sorted(set(t) - TASK_KEYS):
        errors.append(f"{where}: unknown field {key!r}")
    if not isinstance(t.get("objective"), str) or not t["objective"].strip():
        errors.append(f"{where}: objective must be a non-empty string")
    for key, allowed in (("role", ROLES), ("effort", EFFORTS), ("status", INITIAL_STATUSES)):
        if key in t and t[key] not in allowed:
            errors.append(f"{where}: {key} {t[key]!r} is not one of {', '.join(allowed)}"
                          if key != "role" else f"{where}: unknown role {t[key]!r} "
                          f"(one of {', '.join(allowed)})")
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
            if not _clean(p):
                errors.append(f"{where}: {key} path {p!r} has control characters")
                continue
            if "\\" in p:
                errors.append(f"{where}: {key} path {p!r} must use / as the separator")
                continue
            n = _norm(p, root)
            if p.startswith("/") or n == ".." or n.startswith("../") or n in ("", "."):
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


def validate(data, max_launches: int | None = None, root: str | None = None) -> list[str]:
    """Return every problem found (empty list = valid). `max_launches` overrides the file's;
    `root` (the repo directory) makes the file-ownership check follow symlinks."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["workflow must be a JSON object"]
    for key in sorted(set(data) - TOP_KEYS):
        errors.append(f"unknown top-level field {key!r}")
    version = data.get("version")
    if not (_int(version) and version == SCHEMA_VERSION):
        errors.append(f"version must be {SCHEMA_VERSION}, got {data.get('version')!r}")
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
        _check_task(t, where, errors, root)

    status = {t["id"]: t.get("status", "pending") for t in tasks
              if isinstance(t, dict) and isinstance(t.get("id"), str)}
    for tid in sorted(deps):
        st = status.get(tid)
        if st in ("done", "failed"):  # it cannot have run while a dependency is not done
            for d in deps[tid]:
                if d in status and status[d] != "done":
                    errors.append(f"task {tid}: initial status {st} but dependency {d!r} "
                                  f"is {status[d]}")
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

    owners: list[tuple[str, str, str, frozenset]] = []  # (path, task id, as written, file ids)
    for t in tasks:
        if isinstance(t, dict) and isinstance(t.get("id"), str) and _strs(t.get("files", [])):
            for p in t.get("files", []):
                if _clean(p) and "\\" not in p:
                    ids, partial = _file_ids(p, root)
                    if partial:
                        errors.append(f"task {t['id']}: files path {p!r} cannot be scanned in full "
                                      f"(over {MAX_WALK} entries or unreadable); own a narrower path")
                    owners.append((_norm(p, root), t["id"], p, ids))
    reported: set[tuple[str, str]] = set()
    for i, (pa, ta, wa, ia) in enumerate(owners):
        for pb, tb, wb, ib in owners[i + 1:]:
            same = bool(ia & ib)  # hard links to one file
            if ta != tb and (same or _overlaps(pa, pb)) and (ta, tb) not in reported:
                reported.add((ta, tb))
                errors.append(f"tasks {ta} and {tb} both own {wa!r}"
                              + ("" if pa == pb else f" / {wb!r}"))

    if cap is not None:
        planned = planned_launches(data)
        if planned > cap:
            errors.append(f"planned launches {planned} exceed the cap {cap}")
    return errors
