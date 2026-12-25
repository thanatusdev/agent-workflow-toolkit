"""Version 2 workflow expansion: a pure step from a version 2 file to plain version 1 tasks.

`fan_out` turns one template task into one task per static shard, `<id>.<shard>`, at the
template's position. A `depends_on` entry naming a fan-out task id (the join) is replaced by all
its shard ids. Nothing here reads the filesystem or the clock, and the graph is expanded once, at
load: it never changes during a run. `expand` of a version 1 file returns the same object.
"""
from __future__ import annotations

import copy
import re

from . import conditions, graph, pool

MAX_SHARDS = 16
SHARD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,15}")
SHARD_KEYS = {"id", "files", "objective", "docs", "outputs"}
V2_KEYS = {"fan_out", "when", "reuse"}


def _tasks(data) -> list:
    tasks = data.get("tasks") if isinstance(data, dict) else None
    return tasks if isinstance(tasks, list) else []


def check(data, custom: dict | None = None) -> list[str]:
    """Problems in the version 2 fields only (the version 1 rules run on the expansion)."""
    errors: list[str] = []
    for i, t in enumerate(_tasks(data)):
        if not isinstance(t, dict):
            continue  # the core reports it
        tid = t.get("id")
        where = f"task {graph._show(tid)}" if isinstance(tid, str) \
            and graph.ID_RE.fullmatch(tid) else f"tasks[{i}]"
        for key in sorted(set(t) - graph.TASK_KEYS - V2_KEYS):
            errors.append(f"{where}: unknown field {key!r}")
        if "fan_out" in t:
            _check_fan_out(t, where, errors, custom or {})
        if "when" in t:
            conditions.check(t["when"], t, where, errors)
    _check_groups(data, errors)
    _check_reuse(data, errors)
    return errors


def _check_groups(data, errors: list[str]) -> None:
    """A fan_out id is a group name a join resolves: it must be unique among all raw task ids."""
    counts: dict[str, int] = {}
    for t in _tasks(data):
        if isinstance(t, dict) and isinstance(t.get("id"), str):
            counts[t["id"]] = counts.get(t["id"], 0) + 1
    for t in _tasks(data):
        if isinstance(t, dict) and "fan_out" in t and isinstance(t.get("id"), str) \
                and counts.get(t["id"], 0) > 1:
            errors.append(f"task {graph._show(t['id'])}: duplicate id: a fan_out group id must be unique")
            counts[t["id"]] = 0  # once per id


def _check_reuse(data, errors: list[str]) -> None:
    """`reuse` names one direct, same-role, non-group dependency, once, and not on a checker."""
    by_id = {t["id"]: t for t in _tasks(data) if isinstance(t, dict) and isinstance(t.get("id"), str)}
    named: dict[str, str] = {}
    shard_ids = {f"{t['id']}.{s['id']}" for t in _tasks(data)
                 if isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("fan_out"), list)
                 for s in t["fan_out"] if isinstance(s, dict) and isinstance(s.get("id"), str)}
    for t in _tasks(data):
        if not isinstance(t, dict) or "reuse" not in t:
            continue
        tid = t.get("id")
        where = f"task {graph._show(tid)}" if isinstance(tid, str) and graph.ID_RE.fullmatch(tid) \
            else f"tasks[{_tasks(data).index(t)}]"
        dep, deps = t["reuse"], t.get("depends_on")
        if "fan_out" in t:
            errors.append(f"{where}: a fan_out task cannot have reuse")
            continue
        if not isinstance(dep, str) or not isinstance(deps, list) or dep not in deps:
            errors.append(f"{where}: reuse must name one of its depends_on ids")
            continue
        prior = by_id.get(dep)
        if prior is None:
            if dep in shard_ids:
                errors.append(f"{where}: reuse cannot name the generated fan_out shard {dep!r}")
            continue  # otherwise the core reports the unknown dependency
        if "fan_out" in prior:
            errors.append(f"{where}: reuse cannot name the fan_out group {dep!r}")
            continue
        if t.get("role") in pool.NEVER_REUSE or prior.get("role") in pool.NEVER_REUSE:
            errors.append(f"{where}: reuse cannot involve a checker role "
                          f"({', '.join(pool.NEVER_REUSE)}): a check never inherits the author's session")
        if t.get("role") != prior.get("role"):
            errors.append(f"{where}: reuse needs the same role as {dep!r}")
        if dep in named:
            errors.append(f"{where}: {dep!r} is already reused by {named[dep]!r}")
        named[dep] = str(tid)


def _check_fan_out(t: dict, where: str, errors: list[str], custom: dict) -> None:
    shards = t["fan_out"]
    tid = t.get("id")
    if not isinstance(tid, str) or not graph.ID_RE.fullmatch(tid):
        errors.append(f"{where}: a fan_out task needs a valid id")
        return
    if not isinstance(shards, list) or not 1 <= len(shards) <= MAX_SHARDS:
        errors.append(f"{where}: fan_out must be a list of 1 to {MAX_SHARDS} shards")
        return
    for key in ("files", "outputs"):
        if t.get(key):
            errors.append(f"{where}: a fan_out task cannot have {key}; each shard owns its own")
    if not isinstance(t.get("objective"), str) or not t["objective"].strip():
        errors.append(f"{where}: objective must be a non-empty string")
    for key in ("docs", "outputs", "files"):
        if key in t and not graph._strs(t[key]):
            errors.append(f"{where}: {key} must be a list of non-empty strings")
    seen: set[str] = set()
    for n, s in enumerate(shards):
        if not isinstance(s, dict):
            errors.append(f"{where}: fan_out[{n}] must be an object")
            continue
        sid = s.get("id")
        if not isinstance(sid, str) or not SHARD_RE.fullmatch(sid):
            errors.append(f"{where}: fan_out[{n}] id must match {SHARD_RE.pattern}, got {sid!r}")
            continue
        label = f"{where} shard {sid}"
        for key in sorted(set(s) - SHARD_KEYS):
            errors.append(f"{label}: unknown field {key!r}")
        if sid in seen:
            errors.append(f"{where}: duplicate shard id {sid!r}")
        seen.add(sid)
        if not graph.ID_RE.fullmatch(f"{tid}.{sid}"):
            errors.append(f"{where}: shard id {tid}.{sid} is longer than 64 characters")
        if "objective" in s and (not isinstance(s["objective"], str) or not s["objective"].strip()):
            errors.append(f"{label}: objective must be a non-empty string")
        for key in ("files", "docs", "outputs"):
            if key in s and not graph._strs(s[key]):
                errors.append(f"{label}: {key} must be a list of non-empty strings")
        role = t.get("role")
        read_only = isinstance(role, str) and (role in graph.READ_ONLY_ROLES or custom.get(role))
        if not read_only and not s.get("files"):
            errors.append(f"{label}: a writer shard must own at least one file")


def expand(data):
    """Plain version 1 tasks from a version 2 file (a deep copy); a version 1 file is returned
    as is. Assumes `check` found nothing."""
    if not isinstance(data, dict) or data.get("version") != 2 or isinstance(data.get("version"), bool):
        return data
    out = copy.deepcopy(data)
    groups: dict[str, list[str]] = {}
    for t in _tasks(out):
        if isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("fan_out"), list):
            groups[t["id"]] = [f"{t['id']}.{s['id']}" for s in t["fan_out"]
                               if isinstance(s, dict) and isinstance(s.get("id"), str)]
    tasks: list = []
    for t in _tasks(out):
        if isinstance(t, dict) and isinstance(t.get("depends_on"), list):
            t["depends_on"] = _join(t["depends_on"], groups)
        if isinstance(t, dict) and "fan_out" in t:
            tasks.extend(_shards(t))
        else:
            tasks.append(t)
    if isinstance(out.get("tasks"), list):
        out["tasks"] = tasks
    return out


def _join(deps: list, groups: dict[str, list[str]]) -> list:
    """Replace each group id by its shard ids, in order; the result has no repeats."""
    if not any(isinstance(d, str) and d in groups for d in deps):
        return deps
    out: list = []
    for d in deps:
        for x in (groups[d] if isinstance(d, str) and d in groups else [d]):
            if x not in out:
                out.append(x)
    return out


def _shards(t: dict) -> list[dict]:
    base = {k: v for k, v in t.items() if k != "fan_out"}
    result = []
    for s in t["fan_out"]:
        task = copy.deepcopy(base)
        task["id"] = f"{t['id']}.{s['id']}"
        task["objective"] = f"{t['objective']}: {s['objective']}" if "objective" in s \
            else f"{t['objective']} (part {s['id']})"
        for key in ("files", "docs", "outputs"):
            merged = list(t.get(key, [])) + list(s.get(key, []))
            if merged or key in t:
                task[key] = merged
        result.append(task)
    return result
