"""Conditional checker tasks (`when`, version 2): pure rules, no I/O, clock or randomness.

`when` is an object with at least one of `risk` ("high"), `files` (globs) and `findings` (true).
The task runs when ANY listed condition holds, judged on its direct dependencies once they are
all done. `risk` and `files` read the declared task fields, so they are static. `findings` needs
an auditor's report, which only the runner can read, so it is injected as `findings_of(dep_id)`:
the number of findings, or None when unknown (missing, unreadable, or not run yet). An unknown
fact never skips a check: it counts as holding.
"""
from __future__ import annotations

from fnmatch import fnmatchcase

from . import graph

KEYS = ("risk", "files", "findings")
CHECKER_ROLES = ("reviewer", "verifier", "security-reviewer", "auditor")


def check(when, task: dict, where: str, errors: list[str]) -> None:
    """Problems in a task's `when` (its shape, its role, its dependencies)."""
    if not isinstance(when, dict) or not when:
        errors.append(f"{where}: when must be an object with at least one of "
                      + ", ".join(KEYS))
        return
    for key in sorted(set(when) - set(KEYS), key=str):
        errors.append(f"{where}: when has unknown field {key!r}")
    if "risk" in when and when["risk"] != "high":
        errors.append(f'{where}: when.risk must be "high"')
    if "files" in when:
        if not (graph._strs(when["files"]) and when["files"]):
            errors.append(f"{where}: when.files must be a non-empty list of non-empty strings")
        elif not all(graph._clean(g) for g in when["files"]):
            errors.append(f"{where}: when.files has control characters")
    if "findings" in when and when["findings"] is not True:
        errors.append(f"{where}: when.findings must be true")
    if task.get("role") not in CHECKER_ROLES:
        errors.append(f"{where}: only a checker role ({', '.join(CHECKER_ROLES)}) can have when")
    deps = task.get("depends_on")
    if not isinstance(deps, list) or not deps:
        errors.append(f"{where}: when needs depends_on: it is judged on its dependencies")


def _deps(task: dict, tasks: dict) -> list[dict]:
    return [tasks[d] for d in task.get("depends_on", []) if d in tasks]


def _auditors(task: dict, tasks: dict) -> list[str]:
    return [d["id"] for d in _deps(task, tasks) if d.get("role") == "auditor"]


def _static_hit(task: dict, tasks: dict) -> tuple[str | None, list[str]]:
    """(why it holds, why not) from the `risk` and `files` conditions alone."""
    when, deps, miss = task["when"], _deps(task, tasks), []
    if when.get("risk") == "high":
        high = [d["id"] for d in deps if d.get("risk") == "high"]
        if high:
            return f"{high[0]} has risk high", []
        miss.append("no dependency has risk high")
    if when.get("files"):
        globs = [graph._norm(g) for g in when["files"]]
        for d in deps:
            for f in d.get("files", []):
                for g, raw in zip(globs, when["files"]):
                    if fnmatchcase(graph._norm(f), g):
                        return f"{d['id']} owns {f} (matches {raw})", []
        miss.append("no dependency file matches " + ", ".join(when["files"]))
    return None, miss


def static(task: dict, tasks: dict):
    """True or False when `risk` and `files` (and the dependencies' roles) decide; None when a
    `findings` condition decides, which only a run can tell."""
    if not task.get("when"):
        return True
    if _static_hit(task, tasks)[0]:
        return True
    return None if task["when"].get("findings") is True and _auditors(task, tasks) else False


def holds(task: dict, tasks: dict, findings_of) -> tuple[bool, str]:
    """(runs, reason). `findings_of(dep_id)` gives an auditor's finding count, or None."""
    if not task.get("when"):
        return True, ""
    hit, miss = _static_hit(task, tasks)
    if hit:
        return True, hit
    if task["when"].get("findings") is True:
        auditors = _auditors(task, tasks)
        for a in auditors:
            n = findings_of(a)
            if n is None:
                return True, f"{a}'s findings are unknown"
            if n > 0:
                return True, f"{a} reports {n} finding{'s' if n != 1 else ''}"
        miss.append("no auditor dependency reports findings" if auditors
                    else "no dependency is an auditor")
    return False, "; ".join(miss)


def pending_findings(task: dict, tasks: dict) -> str | None:
    """`runs if <dep> reports findings` for a task only a run can decide (shown by the dry run)."""
    if static(task, tasks) is not None:
        return None
    return "runs if " + ", ".join(_auditors(task, tasks)) + " reports findings"
