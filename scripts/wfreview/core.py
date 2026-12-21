"""Review lifecycle core: policy, findings registry and the state machine that decides what
happens next. Pure: no subprocess, network or file writes. State is plain JSON-able data."""
from __future__ import annotations

import hashlib
import re
from typing import NamedTuple

SCHEMA_VERSION = 1
SEVERITIES = ("P0", "P1", "P2", "P3")
CONFIDENCES = ("low", "medium", "high")
STATUSES = ("open", "resolved", "verified", "rejected", "deferred")
# Rounds per complexity: one initial review plus up to `followups` follow-ups. Defaults only.
DEFAULT_POLICY = {"simple": {"initial": 0, "followups": 0},
                  "medium": {"initial": 1, "followups": 1},
                  "complex": {"initial": 1, "followups": 2},
                  "critical": {"initial": 1, "followups": 3}}
DEFAULT_STAGNATION = 2  # rounds without a net drop in blocking findings
ACTIONS = ("review", "fix", "approved", "blocked", "gates_failed")


class ReviewError(ValueError):
    """Invalid input or an illegal transition. The caller should re-ask, never guess."""


class Decision(NamedTuple):
    action: str  # one of ACTIONS
    reason: str


def make_policy(complexity: str, overrides: dict | None = None,
                require_independent: bool = False) -> dict:
    """Resolve the round limits for a complexity, applying optional per-level overrides."""
    if complexity not in DEFAULT_POLICY:
        raise ReviewError(f"unknown complexity {complexity!r}; use one of {sorted(DEFAULT_POLICY)}")
    pol = dict(DEFAULT_POLICY[complexity])
    pol.update((overrides or {}).get(complexity, {}))
    for key in ("initial", "followups"):
        if type(pol.get(key)) is not int or pol[key] < 0:
            raise ReviewError(f"policy {key} must be a non-negative integer")
    if require_independent and pol["initial"] == 0:
        pol["initial"] = 1
    if pol["initial"] == 0 and pol["followups"] > 0:
        raise ReviewError("follow-ups need an initial review")
    pol["max_rounds"] = pol["initial"] + pol["followups"]
    return pol


def _norm(text: str) -> str:
    """Lowercase words and numbers. `line N` references are dropped so a shifted line does not
    make a new finding; every other number (HTTP 401 vs 403, timeout:10-20) stays."""
    t = re.sub(r"\blines?\s*\d+(?:\s*-\s*\d+)?", " ", str(text).lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", t)).strip()


def fingerprint(file: str, category: str, description: str) -> str:
    """Stable id of a problem across rounds: path, category and the description's words.
    Only a location reference that starts with the finding's exact full path (`src/a.py:42-44`,
    case-sensitive, not part of a longer path) is dropped, so a moved range keeps its id.
    Merging two different defects would hide a blocker, so anything else stays: a missed
    duplicate costs one extra blocker, never a false approval."""
    path = re.sub(r"^(?:\./)+", "", str(file).replace("\\", "/"))
    desc = re.sub(rf"(?<![\w./-]){re.escape(path)}:\d+(?:\s*-\s*\d+)?\b", " ", str(description))
    raw = "\x00".join((path, _norm(category), _norm(desc)))
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def is_blocking(severity: str, violates_gate: bool = False) -> bool:
    """P0 and P1 block; P2 only when its demonstrated impact violates a requirement or gate;
    P3 never."""
    return severity in ("P0", "P1") or (severity == "P2" and bool(violates_gate))


def _check(raw: dict) -> dict:
    """Validate one reported finding and return it normalized. Raises ReviewError."""
    if not isinstance(raw, dict):
        raise ReviewError("a finding must be an object")
    sev = raw.get("severity")
    if sev not in SEVERITIES:
        raise ReviewError(f"severity must be one of {SEVERITIES}, got {sev!r}")
    conf = raw.get("confidence", "medium")
    if conf not in CONFIDENCES:
        raise ReviewError(f"confidence must be one of {CONFIDENCES}, got {conf!r}")
    for key in ("file", "description"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ReviewError(f"a finding needs a non-empty {key}")
    line = raw.get("line")
    if line is not None and (type(line) is not int or line < 1):
        raise ReviewError("line must be a positive integer")
    gate = raw.get("violates_gate", False)
    if type(gate) is not bool:
        raise ReviewError("violates_gate must be true or false")
    if raw.get("regression_of") is not None and not isinstance(raw["regression_of"], str):
        raise ReviewError("regression_of must be a finding id")
    blocking = is_blocking(sev, gate)
    evidence = str(raw.get("evidence") or "").strip()
    if blocking and not evidence:
        raise ReviewError(f"blocking finding in {raw['file']} needs evidence and a justification")
    return {"severity": sev, "confidence": conf, "file": raw["file"].strip(), "line": line,
            "category": str(raw.get("category") or "").strip(), "description": raw["description"].strip(),
            "evidence": evidence, "blocking": blocking, "regression_of": raw.get("regression_of")}


class Review:
    """One task's review lifecycle. Call `report` after each reviewer round, `resolve` or
    `reject` as the implementer answers, and `decide` to learn the next step."""

    def __init__(self, complexity: str = "medium", overrides: dict | None = None,
                 require_independent: bool = False, stagnation: int = DEFAULT_STAGNATION):
        if type(stagnation) is not int or stagnation < 1:
            raise ReviewError("stagnation window must be a positive integer")
        self.complexity = complexity
        self.policy = make_policy(complexity, overrides, require_independent)
        self.stagnation = stagnation
        self.round = 0
        self.last_sha: str | None = None
        self.findings: list[dict] = []
        self.history: list[int] = []  # blocking findings still unresolved after each round

    # ---- serialization (the caller owns persistence)
    def to_dict(self) -> dict:
        return {"version": SCHEMA_VERSION, "complexity": self.complexity, "policy": self.policy,
                "stagnation": self.stagnation, "round": self.round, "last_sha": self.last_sha,
                "findings": self.findings, "history": self.history}

    @classmethod
    def from_dict(cls, data: dict) -> "Review":
        """Rebuild a review from stored state. Anything malformed is refused, never repaired:
        resetting a damaged round counter would quietly reopen an unbounded loop."""
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != SCHEMA_VERSION):
            raise ReviewError(f"unsupported review state version "
                              f"{data.get('version') if isinstance(data, dict) else None!r}")
        try:
            rev = cls(data["complexity"], stagnation=data["stagnation"])
            pol = data["policy"]
            ok = (type(data["round"]) is int and data["round"] >= 0
                  and (data["last_sha"] is None or isinstance(data["last_sha"], str))
                  and isinstance(data["history"], list) and len(data["history"]) == data["round"]
                  and all(type(n) is int and n >= 0 for n in data["history"])
                  and isinstance(data["findings"], list)
                  and all(type(pol[k]) is int and pol[k] >= 0 for k in ("initial", "followups", "max_rounds"))
                  and pol["max_rounds"] == pol["initial"] + pol["followups"])
            for i, f in enumerate(data["findings"], 1):
                ok = ok and (f["id"] == f"F-{i:03d}" and f["status"] in STATUSES
                             and f["severity"] in SEVERITIES and type(f["blocking"]) is bool
                             and type(f["disputed"]) is bool and isinstance(f["fingerprint"], str)
                             and type(f["reopened"]) is int and f["reopened"] >= 0
                             and isinstance(f["evidence"], str)
                             and (not f["blocking"] or f["evidence"].strip())
                             and (f["blocking"] if f["severity"] in ("P0", "P1")
                                  else not f["blocking"] if f["severity"] == "P3" else True))
        except (KeyError, TypeError, AttributeError) as exc:
            raise ReviewError(f"review state is damaged ({type(exc).__name__}: {exc})") from None
        if not ok:
            raise ReviewError("review state is damaged: inconsistent rounds, policy or findings")
        rev.policy = dict(pol)
        rev.round, rev.last_sha = data["round"], data["last_sha"]
        rev.findings, rev.history = data["findings"], data["history"]
        return rev

    # ---- registry
    def get(self, fid: str) -> dict:
        for f in self.findings:
            if f["id"] == fid:
                return f
        raise ReviewError(f"no finding {fid}")

    def blockers(self) -> list[dict]:
        """Blocking findings not yet verified or accepted as rejected."""
        return [f for f in self.findings if f["blocking"] and f["status"] in ("open", "resolved")]

    def disputed(self) -> list[dict]:
        return [f for f in self.findings if f["disputed"]]

    def report(self, findings: list[dict], sha: str | None = None,
               verdicts: list[dict] | None = None) -> dict:
        """Record a finished reviewer round. `verdicts` are `{id, ok, result}` for findings the
        implementer marked resolved. All input is validated before anything changes."""
        checked = [_check(f) for f in findings]
        verdicts = verdicts or []
        seen: set = set()
        for v in verdicts:
            if not isinstance(v, dict) or not isinstance(v.get("id"), str) or type(v.get("ok")) is not bool:
                raise ReviewError("a verdict needs a string id and a true/false ok")
            if v["id"] in seen or self.get(v["id"])["status"] != "resolved":
                raise ReviewError(f"verdict for {v['id']} but it is not resolved, or given twice")
            seen.add(v["id"])
        self.round += 1
        for v in verdicts:
            f = self.get(v["id"])
            f["verification"] = str(v.get("result") or "")
            f["status"] = "verified" if v.get("ok") else "open"
        out = {"new": [], "duplicates": [], "reopened": [], "deferred": []}
        for c in checked:
            self._add(c, out)
        self.last_sha = sha or self.last_sha
        self.history.append(len(self.blockers()))
        return out

    def _add(self, c: dict, out: dict) -> None:
        fp = fingerprint(c["file"], c["category"], c["description"])
        old = next((f for f in self.findings if f["fingerprint"] == fp), None)
        if old is None:
            f = {"id": f"F-{len(self.findings) + 1:03d}", "fingerprint": fp, **c,
                 "status": "open" if c["blocking"] else "deferred", "round": self.round,
                 "fix_commit": None, "verification": None, "rejection": None,
                 "disputed": False, "reopened": 0}
            self.findings.append(f)
            out["new"].append(f["id"])
            if not c["blocking"]:
                out["deferred"].append(f["id"])
            return
        # Same problem again. A blocking report re-opens a finding that was deferred, resolved
        # or verified (the fix did not hold, or it is a regression), and a rejected one only
        # with new evidence. A non-blocking report never changes anything: it cannot clear a
        # blocker or downgrade it.
        if c["blocking"] and (old["status"] in ("deferred", "resolved", "verified")
                              or (old["status"] == "rejected" and c["evidence"] != old["evidence"])):
            old.update(severity=c["severity"], confidence=c["confidence"], blocking=True,
                       evidence=c["evidence"], line=c["line"], status="open", disputed=False,
                       fix_commit=None, verification=None,
                       reopened=old["reopened"] + 1, regression_of=c["regression_of"])
            out["reopened"].append(old["id"])
        else:
            out["duplicates"].append(old["id"])

    # ---- implementer answers
    def resolve(self, fid: str, commit: str) -> None:
        f = self.get(fid)
        if f["status"] != "open" or not f["blocking"]:
            raise ReviewError(f"{fid} is {f['status']}; only an open blocking finding can be resolved")
        if not str(commit).strip():
            raise ReviewError("resolve needs the fix commit SHA or patch identifier")
        f["status"], f["fix_commit"] = "resolved", str(commit).strip()

    def reject(self, fid: str, justification: str) -> None:
        """Contest a finding. A rejected blocking finding stays disputed until someone settles it."""
        f = self.get(fid)
        if f["status"] != "open":
            raise ReviewError(f"{fid} is {f['status']}; only an open finding can be rejected")
        if not str(justification).strip():
            raise ReviewError("rejecting a finding needs a technical justification")
        f["status"], f["rejection"], f["disputed"] = "rejected", str(justification).strip(), f["blocking"]

    def settle(self, fid: str, outcome: str) -> None:
        """Close a dispute: `accept` the rejection or `reopen` the finding."""
        f = self.get(fid)
        if not f["disputed"]:
            raise ReviewError(f"{fid} is not disputed")
        if outcome not in ("accept", "reopen"):
            raise ReviewError("outcome must be accept or reopen")
        f["disputed"] = False
        if outcome == "reopen":
            f["status"] = "open"

    # ---- the state machine
    def stagnant(self) -> bool:
        h, w = self.history, self.stagnation
        return len(h) > w and h[-1] > 0 and h[-1] >= h[-1 - w]

    def decide(self, gates_passed: bool = True, criteria_met: bool = True,
               budget_exhausted: bool = False) -> Decision:
        """What to do next. Exhausted budget, round limit, stagnation and disputes all end as
        `blocked`, never as approval."""
        if not gates_passed:
            return Decision("gates_failed", "required checks fail; fix them before any review")
        if self.disputed():
            ids = ", ".join(f["id"] for f in self.disputed())
            return Decision("blocked", f"disagreement on blocking finding(s) {ids}: human decision")
        if budget_exhausted:
            return Decision("blocked", "review budget exhausted: never an approval, human decision")
        max_rounds = self.policy["max_rounds"]
        if self.round == 0:
            if max_rounds > 0:
                return Decision("review", "initial review of the full task diff")
            if not criteria_met:
                return Decision("fix", "acceptance criteria not met")
            return Decision("approved", "independent review not required for this complexity")
        pending = self.blockers()
        if not pending and criteria_met:
            return Decision("approved", "checks pass, criteria met, no valid blocking finding")
        if pending and self.stagnant():
            return Decision("blocked", f"no progress in {self.stagnation} rounds: human decision")
        if self.round >= max_rounds:
            return Decision("blocked", f"round limit {max_rounds} reached with unresolved work")
        if any(f["status"] == "open" for f in pending) or not criteria_met:
            return Decision("fix", "fix valid blocking findings or unmet criteria")
        return Decision("review", "follow-up review of the fixes (delta only)")
