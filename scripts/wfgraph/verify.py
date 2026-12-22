"""Verification: a worker's report is never the evidence, checks are.

Runs a task's allowlisted validation commands (no shell, bounded output, real exit codes),
compares the reported commit with the branch head, merges equivalent audit findings and
reconciles conflicting verdicts. Standard library only. Only `run_command` starts a process;
everything else is pure, and `complete` takes the runner as an argument so tests stay offline.
"""
from __future__ import annotations

import hashlib
import re
import subprocess

from .graph import ALLOWED_COMMANDS

MAX_OUTPUT = 2000  # characters of output kept per command (tail: the failure is usually last)
TIMEOUT = 600
SEVERITIES = ("P0", "P1", "P2", "P3")
STATUSES = ("unverified", "confirmed", "refuted")
VERDICTS = ("confirmed", "refuted")


def run_command(argv: list[str], cwd=None, timeout: int = TIMEOUT) -> dict:
    """Run one allowlisted argv. Returns {argv, exit_code, output}; exit_code is None when the
    command could not start or timed out (never counted as a pass)."""
    if not argv or argv[0] not in ALLOWED_COMMANDS:
        raise ValueError(f"command {argv[:1]} is outside the allowlist")
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace",
                           timeout=timeout, shell=False)
        code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        code, out = None, f"timed out after {timeout}s"
    except OSError as exc:
        code, out = None, f"could not start: {exc}"
    return {"argv": list(argv), "exit_code": code, "output": out[-MAX_OUTPUT:]}


def check_commit(reported: str | None, head: str | None) -> str | None:
    """None when the reported commit is the branch head, else the reason it is not."""
    if not reported or not head:
        return "no commit reported" if not reported else "branch head unknown"
    r, h = reported.strip().lower(), head.strip().lower()
    if len(r) < 7 or not (h.startswith(r) or r.startswith(h)):
        return f"reported commit {reported[:12]} is not the branch head {head[:12]}"
    return None


def complete(task: dict, report: dict, head: str | None, runner=run_command, cwd=None) -> dict:
    """Decide whether a worker's report may complete `task`. `report` is {"commit": sha?,
    "success": bool}. Success claims alone never count: the commit must match `head` and every
    validation command must exit 0. Returns {"ok", "reasons", "results"}; results hold the
    actual exit codes and bounded output so they can be recorded."""
    reasons, results = [], []
    if not report.get("success"):
        reasons.append("worker reported failure")
    bad = check_commit(report.get("commit"), head)
    if bad:
        reasons.append(bad)
    if not reasons:  # no point validating a failed or mismatched commit
        for argv in task.get("validation", []):
            res = runner(argv, cwd=cwd)
            results.append(res)
            if res["exit_code"] != 0:
                reasons.append(f"validation failed: {' '.join(argv)} (exit {res['exit_code']})")
    return {"ok": not reasons, "reasons": reasons, "results": results}


def review_required(task: dict) -> bool:
    """Independent review is triggered by risk only, never by default."""
    return task.get("risk") == "high"


def _key(f: dict) -> str:
    desc = re.sub(r"\blines?\s*\d+", " ", str(f.get("failure_scenario", "")).lower())
    words = re.sub(r"[^a-z0-9]+", " ", desc).strip()
    raw = "\x00".join((str(f.get("file", "")).replace("\\", "/").lstrip("./"), words))
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def check_finding(f: dict) -> dict:
    """Validate an audit finding: file, line, severity, evidence, failure scenario."""
    if not isinstance(f, dict):
        raise ValueError("a finding must be an object")
    for k in ("file", "evidence", "failure_scenario"):
        if not isinstance(f.get(k), str) or not f[k].strip():
            raise ValueError(f"a finding needs a non-empty {k}")
    if f.get("severity") not in SEVERITIES:
        raise ValueError(f"severity must be one of {SEVERITIES}")
    if type(f.get("line")) is not int or f["line"] < 1:
        raise ValueError("line must be a positive integer")
    return {"file": f["file"].strip(), "line": f["line"], "severity": f["severity"],
            "evidence": f["evidence"].strip(), "failure_scenario": f["failure_scenario"].strip()}


def merge_findings(reports: dict[str, list[dict]]) -> list[dict]:
    """Merge equivalent findings (same file and failure scenario) from several auditors, keeping
    the highest severity and every reporter. Every result starts `unverified`."""
    merged: dict[str, dict] = {}
    for who in sorted(reports):
        for raw in reports[who]:
            f = check_finding(raw)
            k = _key(f)
            cur = merged.get(k)
            if cur is None:
                merged[k] = {**f, "id": k, "status": "unverified", "reported_by": [who],
                             "verdicts": {}}
            else:
                if who not in cur["reported_by"]:
                    cur["reported_by"].append(who)
                if SEVERITIES.index(f["severity"]) < SEVERITIES.index(cur["severity"]):
                    cur.update(severity=f["severity"], line=f["line"], evidence=f["evidence"])
    return [merged[k] for k in sorted(merged)]


def reconcile(finding: dict, verdicts: dict[str, str]) -> dict:
    """Apply independent verifier verdicts ({verifier: confirmed|refuted}) to a finding.
    No verdicts: unverified. All agree: that verdict. Conflict: stays unverified and is flagged
    `conflict` for a reconciler, because a split vote is not evidence either way. The reporter
    cannot verify its own finding."""
    for who, v in verdicts.items():
        if v not in VERDICTS:
            raise ValueError(f"verdict must be one of {VERDICTS}, got {v!r}")
    own = set(finding.get("reported_by", []))
    votes = {w: v for w, v in verdicts.items() if w not in own}
    kinds = set(votes.values())
    out = {**finding, "verdicts": votes, "conflict": len(kinds) > 1}
    out["status"] = kinds.pop() if len(kinds) == 1 else "unverified"
    return out
