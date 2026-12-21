"""Workflow file format (version 1) and its validator.

A workflow is JSON: {"version": 1, "name": str?, "max_launches": int?, "tasks": [task, ...]}.
Task fields (unknown keys are errors, so later versions can add fields safely):
  id (required), objective (required), role, provider, model, effort, depends_on [id],
  files [path] (owned: no other task may own the same path), docs [path] (read only),
  outputs [path], acceptance [str], validation [[argv, ...]] (allowlisted, no shell),
  budget {max_minutes, max_tokens}, retry {max_attempts}, status.
Validation collects every problem; it never executes anything.
"""
from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path

SCHEMA_VERSION = 1
PROVIDERS = ("claude", "codex", "antigravity", "gemini")
ROLES = ("planner", "implementer", "reviewer", "docs")
STATUSES = ("pending", "running", "done", "failed", "blocked")
EFFORTS = ("low", "medium", "high")
# Executables a validation command may start. Matched on argv[0] exactly (no path, no shell).
ALLOWED_COMMANDS = ("python3", "pytest", "make", "npm", "ruff", "mypy", "cargo", "go", "node")
DEFAULT_MAX_LAUNCHES = 10
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TASK_KEYS = {"id", "objective", "role", "provider", "model", "effort", "depends_on", "files",
             "docs", "outputs", "acceptance", "validation", "budget", "retry", "status"}
TOP_KEYS = {"version", "name", "max_launches", "tasks"}
BUDGET_KEYS = {"max_minutes", "max_tokens"}


class WorkflowError(Exception):
    """The workflow file could not be read or is not valid; `errors` lists each problem."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def load(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkflowError([f"cannot read {path}: {exc}"])
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise WorkflowError([f"{path} is not valid JSON: {exc}"])
    return data


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _strs(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x for x in v)


def _norm(p: str) -> str:
    return posixpath.normpath(p.replace("\\", "/")).strip("/")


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


def _check_task(t: dict, where: str, errors: list[str]) -> None:
    for key in sorted(set(t) - TASK_KEYS):
        errors.append(f"{where}: unknown field {key!r}")
    if not isinstance(t.get("objective"), str) or not t["objective"].strip():
        errors.append(f"{where}: objective must be a non-empty string")
    for key, allowed in (("role", ROLES), ("effort", EFFORTS), ("status", STATUSES)):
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
            n = _norm(p)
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
    state: dict[str, int] = {}  # 1 = on the stack, 2 = finished
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(deps.get(node, [])):
            if nxt not in deps:
                continue
            if state.get(nxt) == 1:
                return stack[stack.index(nxt):] + [nxt]
            if nxt not in state:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(deps):
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


def validate(data, max_launches: int | None = None) -> list[str]:
    """Return every problem found (empty list = valid). `max_launches` overrides the file's."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["workflow must be a JSON object"]
    for key in sorted(set(data) - TOP_KEYS):
        errors.append(f"unknown top-level field {key!r}")
    if data.get("version") != SCHEMA_VERSION:
        errors.append(f"version must be {SCHEMA_VERSION}, got {data.get('version')!r}")
    if "name" in data and not isinstance(data["name"], str):
        errors.append("name must be a string")
    cap = max_launches if max_launches is not None else data.get("max_launches",
                                                                   DEFAULT_MAX_LAUNCHES)
    if not _int(cap) or cap < 1:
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
        if not isinstance(tid, str) or not ID_RE.match(tid):
            errors.append(f"tasks[{i}]: id must match {ID_RE.pattern}, got {tid!r}")
            where = f"tasks[{i}]"
        else:
            where = f"task {tid}"
            if tid in seen:
                errors.append(f"duplicate task id {tid!r}")
            seen.add(tid)
            if _strs(t.get("depends_on", [])):
                deps.setdefault(tid, list(t.get("depends_on", [])))
        _check_task(t, where, errors)

    for tid in sorted(deps):
        for d in deps[tid]:
            if d == tid:
                errors.append(f"task {tid}: depends on itself")
            elif d not in seen:
                errors.append(f"task {tid}: missing dependency {d!r}")
    cycle = _find_cycle({k: [d for d in v if d != k] for k, v in deps.items()})
    if cycle:
        errors.append("dependency cycle: " + " -> ".join(cycle))

    owners: list[tuple[str, str, str]] = []  # (normalized path, task id, as written)
    for t in tasks:
        if isinstance(t, dict) and isinstance(t.get("id"), str) and _strs(t.get("files", [])):
            owners += [(_norm(p), t["id"], p) for p in t.get("files", [])]
    reported: set[tuple[str, str]] = set()
    for i, (pa, ta, wa) in enumerate(owners):
        for pb, tb, wb in owners[i + 1:]:
            if ta != tb and _overlaps(pa, pb) and (ta, tb) not in reported:
                reported.add((ta, tb))
                errors.append(f"tasks {ta} and {tb} both own {wa!r}"
                              + ("" if pa == pb else f" / {wb!r}"))

    if cap is not None:
        planned = planned_launches(data)
        if planned > cap:
            errors.append(f"planned launches {planned} exceed the cap {cap}")
    return errors
