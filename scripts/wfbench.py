"""Benchmark suite, mocked runner and artifact comparison (issue #67). Pure: no file, clock,
environment, subprocess or socket access; callers pass data in. Standard library only.

A suite (version 1) lists scenarios of one workflow each. `arm_graph` turns a scenario into the
workflow one arm runs (`single` baseline, or the `eco`/`balanced`/`deep` presets from the built-in
route table only, so nothing depends on HOME). `mock_artifact` runs the mock scheduler and holds
no observation; `recorded_artifact` folds metrics events and ledger launches into the same
schema. `compare` sets two artifacts side by side per provider: nothing is summed across
providers, a metric missing on either side is `not measured`, and nothing is called a saving.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

import wfgraph
import wfmetrics
import wfreport
import wfroles
from wfgraph import graph as _graph

VERSION = 1
NOT_MEASURED = wfmetrics.NOT_MEASURED
ARMS = ("single", "eco", "balanced", "deep")
SIZES = ("small", "normal", "risky", "multi")
MODES = ("mock", "recorded")
MAX_SCENARIOS = 16
MAX_SID = 16
MOCK_CONCURRENCY = 2
SID_RE = re.compile(r"[A-Za-z0-9_-]{1,16}")
NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
SUITE_KEYS = {"version", "name", "scenarios"}
SCENARIO_KEYS = {"id", "size", "workflow", "mock_fail"}
PIN_KEYS = ("provider", "model", "effort")
# graph role -> wfroles role. A test pins each specialist to `model_role` in roles/<r>.md.
ROLE_MAP = {"planner": "planner", "implementer": "implementer", "reviewer": "reviewer",
            "verifier": "verifier", "scout": "scout", "security-reviewer": "reviewer",
            "integration": "reconciler", "reconciler": "reconciler", "docs": "documentation",
            "auditor": "reviewer"}
# metric: (category, preferred direction, source). No weighted score: providers' units differ.
RUBRIC = {
    "validation_pass_rate": ("quality", "higher", "workflow run events"),
    "rework": ("quality", "lower", "workflow run events"),
    "defect_escape": ("quality", "lower", "no source yet"),
    "launches": ("consumption", "lower", "launch ledgers"),
    "requests": ("consumption", "lower", "aw metrics --transcript"),
    "peak_context": ("consumption", "lower", "aw metrics --transcript"),
    "raw_tokens": ("consumption", "lower", "aw metrics --transcript"),
    "cache_hit_rate": ("consumption", "higher", "aw metrics --transcript (claude only)"),
    "duration_s": ("consumption", "lower", "workflow run events"),
}
METRICS = ("rework", "defect_escape", "launches", "requests", "peak_context", "raw_tokens",
           "input_tokens", "cached_input_tokens", "cache_creation_tokens", "output_tokens",
           "duration_s")
SUM_METRICS = tuple(m for m in METRICS if m != "peak_context")
ENTRY_KEYS = {"validation", "usage", "billable", "cache", *METRICS}
CACHE_KEYS = {"input", "cached_input", "cache_creation", "observed"}
SIM_KEYS = {"tasks", "planned_launches", "rounds", "attempts", "rework", "launches_by_provider",
            "status"}
ART_KEYS = {"kind", "version", "suite", "arm", "mode", "concurrency", "scenarios"}


class BenchError(ValueError):
    """A suite, artifact or comparison is refused. Messages never echo artifact values."""


def _int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _one(x) -> bool:
    """Exactly the integer 1: not true, not 1.0."""
    return type(x) is int and x == 1


LIMIT = 10 ** 18  # a count or amount past this is refused (sums of store events stay far below)


def _num(x) -> bool:
    """A number in range. An int is never passed to math.isfinite (a huge one overflows)."""
    if isinstance(x, bool):
        return False
    if isinstance(x, int):
        return abs(x) <= LIMIT
    return isinstance(x, float) and math.isfinite(x) and abs(x) <= LIMIT


def _name_ok(s, pat) -> bool:
    """Matches its pattern and does not look like a secret: the metrics privacy filter."""
    return isinstance(s, str) and bool(pat.fullmatch(s)) and not wfmetrics._secret(s)


# ---------------------------------------------------------------- suite
def suite_hash(doc: dict) -> str:
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()


def check_suite(doc) -> list[str]:
    """Every problem with a suite, or []."""
    if not isinstance(doc, dict):
        return ["suite must be a JSON object"]
    errors = ["unknown top-level field" for _ in set(doc) - SUITE_KEYS]
    v = doc.get("version")
    if _int(v) and v > VERSION:
        return errors + [f"suite version {v} was written by a newer aw"]
    if not _one(v):
        errors.append("version must be 1")
    if not _name_ok(doc.get("name"), NAME_RE):
        errors.append(f"name must match {NAME_RE.pattern}")
    scs = doc.get("scenarios")
    if not isinstance(scs, list) or not scs:
        return errors + ["scenarios must be a non-empty list"]
    if len(scs) > MAX_SCENARIOS:
        errors.append(f"at most {MAX_SCENARIOS} scenarios")
    seen, sizes = set(), set()
    h = suite_hash(doc)[:8]  # once: it is part of every task id
    for i, sc in enumerate(scs):
        where = f"scenarios[{i}]"
        if not isinstance(sc, dict):
            errors.append(f"{where} must be an object")
            continue
        errors += [f"{where}: unknown field" for _ in set(sc) - SCENARIO_KEYS]
        sid = sc.get("id")
        if not _name_ok(sid, SID_RE):
            errors.append(f"{where}: id must match {SID_RE.pattern}")
        else:
            where = f"scenario {sid}"
            if sid in seen:
                errors.append(f"duplicate scenario id {sid!r}")
            seen.add(sid)
        size = sc.get("size")
        if size not in SIZES:
            errors.append(f"{where}: size must be one of {', '.join(SIZES)}")
        else:
            sizes.add(size)
        wf = sc.get("workflow")
        tasks = wf.get("tasks") if isinstance(wf, dict) else None
        if isinstance(wf, dict) and not _one(wf.get("version")):
            errors.append(f"{where}: workflow must be version 1")
        if wfgraph.validate(wf):  # the validator quotes keys and ids, so none of its text is shown
            errors.append(f"{where}: workflow is not a valid version 1 workflow (details "
                          "are not shown because they would quote the input)")
        if not isinstance(tasks, list):
            continue
        tasks = [t for t in tasks if isinstance(t, dict)]
        ids = {t["id"] for t in tasks if isinstance(t.get("id"), str)}
        for n, t in enumerate(tasks):
            pinned = [k for k in PIN_KEYS if k in t]
            if pinned:
                errors.append(f"{where}: task {n} pins {', '.join(pinned)}; the arm chooses these")
            # every id bench emits must pass the metrics filter (balanced has the longest prefix)
            if isinstance(t.get("id"), str) and not _name_ok(
                    f"{_prefix(h, 'balanced', sid)}{t['id']}", wfmetrics.PATTERNS["task"]):
                errors.append(f"{where}: task {n} id is too long once prefixed, or not a name the "
                              "metrics filter accepts")
        if size == "risky" and not any(t.get("risk") == "high" for t in tasks):
            errors.append(f"{where}: a risky scenario needs a task with risk high")
        if size == "multi" and sum(t.get("role", "implementer") not in _graph.READ_ONLY_ROLES
                                   for t in tasks) < 2:
            errors.append(f"{where}: a multi scenario needs at least 2 writer tasks")
        mf = sc.get("mock_fail", [])
        if not isinstance(mf, list) or not all(isinstance(x, str) and x in ids for x in mf):
            errors.append(f"{where}: mock_fail must list task ids of this scenario")
    errors += [f"no scenario of size {s}" for s in SIZES if s not in sizes]
    return errors


def _scenario(suite: dict, sid: str) -> dict:
    for sc in suite["scenarios"]:
        if sc["id"] == sid:
            return sc
    raise BenchError(f"unknown scenario; this suite has: {', '.join(s['id'] for s in suite['scenarios'])}")


def _pin(role: str, preset: str) -> dict:
    r = wfroles.resolve(role, preset, [])
    return {"provider": r["agent"], "model": r["model"], "effort": r["effort"]}


def _prefix(h: str, arm: str, sid: str) -> str:
    """Task ids carry the suite hash (`h`, 8 hex), so events of an edited suite never match."""
    return f"bench.{arm}.{sid}.{h}."


def arm_graph(suite: dict, sid: str, arm: str, h: str | None = None) -> dict:
    """The version 1 workflow `arm` runs for one scenario."""
    if arm not in ARMS:
        raise BenchError(f"arm must be one of {', '.join(ARMS)}")
    sc = _scenario(suite, sid)
    src = sc["workflow"]
    pre = _prefix(h or suite_hash(suite)[:8], arm, sid)
    out = {"version": 1, "name": f"bench-{arm}-{sid}"}
    if "max_launches" in src:
        out["max_launches"] = src["max_launches"]
    if arm == "single":
        task = {"id": pre + "all", "role": "implementer",
                "objective": " ".join(t["objective"] for t in src["tasks"]),
                **_pin("default", "balanced")}
        for key in ("files", "docs", "outputs", "acceptance"):
            vals = list(dict.fromkeys(x for t in src["tasks"] for x in t.get(key, [])))
            if vals:
                task[key] = vals
        cmds = []
        for t in src["tasks"]:
            cmds += [c for c in t.get("validation", []) if c not in cmds]
        if cmds:
            task["validation"] = cmds
        if any(t.get("risk") == "high" for t in src["tasks"]):
            task["risk"] = "high"
        out["tasks"] = [task]
        return out
    tasks = []
    for t in src["tasks"]:
        nt = dict(t)
        nt["id"] = pre + t["id"]
        if "depends_on" in t:
            nt["depends_on"] = [pre + d for d in t["depends_on"]]
        nt.update(_pin(ROLE_MAP[t.get("role", "implementer")], arm))
        tasks.append(nt)
    out["tasks"] = tasks
    return out


# ---------------------------------------------------------------- artifacts
def _blank_entry() -> dict:
    return {"validation": None, "usage": None, "billable": None, "cache": None,
            **{m: None for m in METRICS}}


def _suite_ref(suite: dict) -> dict:
    return {"name": suite["name"], "version": VERSION, "sha256": suite_hash(suite)}


def mock_artifact(suite: dict, arm: str, concurrency: int = MOCK_CONCURRENCY) -> dict:
    """Run every scenario through the mock scheduler. No observation is possible here."""
    scenarios = {}
    h = suite_hash(suite)[:8]
    for sc in suite["scenarios"]:
        g = arm_graph(suite, sc["id"], arm, h)
        pre = _prefix(h, arm, sc["id"])
        fail = {pre + x for x in sc.get("mock_fail", [])}
        if arm == "single" and fail:
            fail = {pre + "all"}
        res = wfgraph.run_mock(g, concurrency, fail)
        by_id = {t["id"]: t for t in g["tasks"]}
        launches: dict = {}
        for tid, n in res["attempts"].items():
            p = by_id[tid]["provider"]
            launches[p] = launches.get(p, 0) + n
        status: dict = {}
        for s in res["status"].values():
            status[s] = status.get(s, 0) + 1
        scenarios[sc["id"]] = {
            "providers": {p: _blank_entry() for p in sorted({t["provider"] for t in g["tasks"]})},
            "simulated": {"tasks": len(g["tasks"]), "planned_launches": wfgraph.planned_launches(g),
                          "rounds": len(res["rounds"]), "attempts": sum(res["attempts"].values()),
                          "rework": sum(max(0, n - 1) for n in res["attempts"].values()),
                          "launches_by_provider": dict(sorted(launches.items())),
                          "status": dict(sorted(status.items()))}}
    return {"kind": "aw-bench-artifact", "version": VERSION, "suite": _suite_ref(suite),
            "arm": arm, "mode": "mock", "concurrency": concurrency, "scenarios": scenarios}


def _fold(entries: list) -> dict:
    """Combine entries of one provider: counts and observed counts add, peak_context is the max."""
    out = _blank_entry()
    for m in METRICS:
        ms = [e[m] for e in entries if e.get(m)]
        if ms:
            vals = [x["value"] for x in ms]
            out[m] = {"value": max(vals) if m == "peak_context" else sum(vals),
                      "observed": sum(x["observed"] for x in ms)}
    vs = [e["validation"] for e in entries if e.get("validation")]
    if vs:
        out["validation"] = {"pass": sum(v["pass"] for v in vs), "fail": sum(v["fail"] for v in vs)}
    for k in ("usage", "billable"):
        per: dict = {}
        for e in entries:
            for d in e.get(k) or []:
                x = per.setdefault(d["unit"], {"unit": d["unit"], "value": 0, "observed": 0})
                x["value"] += d["value"]
                x["observed"] += d["observed"]
        out[k] = [per[u] for u in sorted(per)] or None
    cs = [e["cache"] for e in entries if e.get("cache")]
    if cs:
        out["cache"] = {k: sum(c[k] for c in cs) for k in CACHE_KEYS}
    return out


def recorded_artifact(suite: dict, arm: str, events: list, launches: list) -> dict:
    """Fold the events and ledger launches of this suite version's tasks for `arm`. Only task ids
    of the arm's graphs (which carry the suite hash) count, so an edited suite matches nothing.
    `duration_s` comes from workflow run events only: a transcript event spans the same work, so
    adding it would count the time twice. The cache rate is built only from events that hold all
    three of its counts, never from counts measured in different samples."""
    h = suite_hash(suite)[:8]
    tasks = {sc["id"]: {t["id"] for t in arm_graph(suite, sc["id"], arm, h)["tasks"]}
             for sc in suite["scenarios"]}
    every = set().union(*tasks.values())
    evs = [{k: v for k, v in e.items() if not (k == "duration_s" and "source" in e)}
           for e in wfreport.dedupe(events) if e.get("task") in every]
    launches = [x for x in launches if x.get("task") in every]
    rows = wfreport.aggregate(evs, launches, ["task"], {}, None, None)
    joint = wfreport.aggregate([e for e in evs if all(k in e for k in (
        "input_tokens", "cached_input_tokens", "cache_creation_tokens"))], [], ["task"], {}, None, None)
    cache = {(r["key"]["task"], r["key"]["provider"]): {
        "input": r["input_tokens"]["value"], "cached_input": r["cached_input_tokens"]["value"],
        "cache_creation": r["cache_creation_tokens"]["value"], "observed": r["events"]} for r in joint}
    scenarios = {}
    for sc in suite["scenarios"]:
        per: dict = {}
        for r in rows:
            task, prov = r["key"]["task"], r["key"]["provider"]
            if task not in tasks[sc["id"]]:
                continue
            e = {m: r.get(m) for m in METRICS}
            e["launches"] = {"value": r["launches"], "observed": r["launches"]} if r["launches"] else None
            e["defect_escape"] = None
            e["validation"], e["usage"], e["billable"] = r["validation"], r["usage"], r["billable"]
            e["cache"] = cache.get((task, prov))
            per.setdefault(prov, []).append(e)
        scenarios[sc["id"]] = {"providers": {p: _fold(per[p]) for p in sorted(per)},
                               "simulated": None}
    return {"kind": "aw-bench-artifact", "version": VERSION, "suite": _suite_ref(suite),
            "arm": arm, "mode": "recorded", "concurrency": None, "scenarios": scenarios}


def _check_m(m, where: str, errors: list) -> None:
    if m is None:
        return
    if not (isinstance(m, dict) and set(m) == {"value", "observed"} and _num(m["value"])
            and m["value"] >= 0 and _int(m["observed"]) and 1 <= m["observed"] <= LIMIT):
        errors.append(f"{where}: must be null or {{value >= 0, observed >= 1}}")


def _check_entry(e, where: str, mock: bool, errors: list) -> None:
    if not isinstance(e, dict) or set(e) != ENTRY_KEYS:
        errors.append(f"{where}: must have exactly the keys {', '.join(sorted(ENTRY_KEYS))}")
        return
    for m in METRICS:
        _check_m(e[m], f"{where}.{m}", errors)
    v = e["validation"]
    if v is not None and not (isinstance(v, dict) and set(v) == {"pass", "fail"}
                              and all(_int(v[k]) and 0 <= v[k] <= LIMIT for k in v)):
        errors.append(f"{where}.validation: must be null or {{pass, fail}} counts")
    for k in ("usage", "billable"):
        lst = e[k]
        if lst is None:
            continue
        pat = wfmetrics.PATTERNS["usage_unit" if k == "usage" else "billable_unit"]
        if not isinstance(lst, list) or not all(
                isinstance(d, dict) and set(d) == {"unit", "value", "observed"}
                and _name_ok(d["unit"], pat) and _num(d["value"])
                and d["value"] >= 0 and _int(d["observed"]) and 1 <= d["observed"] <= LIMIT for d in lst):
            errors.append(f"{where}.{k}: must be null or a list of {{unit, value, observed}}")
    c = e["cache"]
    if c is not None and not (isinstance(c, dict) and set(c) == CACHE_KEYS and all(
            _int(c[k]) and 0 <= c[k] <= LIMIT for k in CACHE_KEYS) and c["observed"] >= 1):
        errors.append(f"{where}.cache: must be null or {{input, cached_input, cache_creation, observed}}")
    if e["defect_escape"] is not None:
        errors.append(f"{where}.defect_escape: nothing records it in version 1, so it must be null")
    if mock and any(e[k] is not None for k in ENTRY_KEYS):
        errors.append(f"{where}: a mock artifact cannot hold an observation")


def _check_sim(s, where: str, errors: list) -> None:
    ok = isinstance(s, dict) and set(s) == SIM_KEYS and all(
        _int(s[k]) and 0 <= s[k] <= LIMIT for k in ("tasks", "planned_launches", "rounds", "attempts", "rework"))
    ok = ok and isinstance(s["launches_by_provider"], dict) and all(
        k in wfmetrics.PROVIDERS and _int(n) and 0 <= n <= LIMIT for k, n in s["launches_by_provider"].items())
    ok = ok and isinstance(s["status"], dict) and all(
        k in _graph.STATUSES and _int(n) and n >= 0 for k, n in s["status"].items())
    if not ok:
        errors.append(f"{where}: simulated is malformed")


def check_artifact(doc) -> list[str]:
    """Strict: every problem, or []. A newer version is refused as such."""
    if not isinstance(doc, dict):
        return ["artifact must be a JSON object"]
    v = doc.get("version")
    if _int(v) and v > VERSION:
        return [f"artifact version {v} was written by a newer aw"]
    errors = ["unknown top-level field" for _ in set(doc) - ART_KEYS]
    errors += [f"missing field {k!r}" for k in sorted(ART_KEYS - set(doc))]
    if errors:
        return errors
    if doc["kind"] != "aw-bench-artifact" or not _one(v):
        errors.append("kind must be aw-bench-artifact and version 1")
    s = doc["suite"]
    if not (isinstance(s, dict) and set(s) == {"name", "version", "sha256"}
            and _name_ok(s["name"], NAME_RE) and _one(s["version"])
            and isinstance(s["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", s["sha256"])):
        errors.append("suite must be {name, version 1, sha256}")
    if doc["arm"] not in ARMS:
        errors.append(f"arm must be one of {', '.join(ARMS)}")
    if doc["mode"] not in MODES:
        errors.append("mode must be mock or recorded")
    mock = doc["mode"] == "mock"
    c = doc["concurrency"]
    if not (c is None and not mock or _int(c) and c >= 1):
        errors.append("concurrency must be an integer >= 1 (null in a recorded artifact)")
    scs = doc["scenarios"]
    if not isinstance(scs, dict) or not scs or len(scs) > MAX_SCENARIOS:
        return errors + [f"scenarios must be a non-empty object of at most {MAX_SCENARIOS}"]
    for sid, sc in scs.items():
        if not _name_ok(sid, SID_RE):
            errors.append("a scenario id does not match its pattern")
            continue
        where = f"scenario {sid}"
        if not (isinstance(sc, dict) and set(sc) == {"providers", "simulated"}
                and isinstance(sc["providers"], dict)):
            errors.append(f"{where}: must be {{providers, simulated}}")
            continue
        for p, e in sc["providers"].items():
            if p not in wfmetrics.PROVIDERS:
                errors.append(f"{where}: unknown provider")
                continue
            _check_entry(e, f"{where}.{p}", mock, errors)
        if mock:
            _check_sim(sc["simulated"], where, errors)
        elif sc["simulated"] is not None:
            errors.append(f"{where}: a recorded artifact has no simulated block")
    return errors


# ---------------------------------------------------------------- compare
def _rate(num, den):
    return None if not den else num / den


def _flat(e: dict, provider: str) -> dict:
    """Numbers for one folded entry: value or None per rubric metric, plus per-unit lines."""
    out = {m: (e[m]["value"] if e[m] else None) for m in METRICS}
    v = e["validation"]
    out["validation_pass_rate"] = _rate(v["pass"], v["pass"] + v["fail"]) if v else None
    out["cache_hit_rate"] = None
    c = e["cache"]  # only counts measured together (events holding all three)
    if provider == "claude" and c:
        out["cache_hit_rate"] = _rate(c["cached_input"], c["input"] + c["cached_input"]
                                      + c["cache_creation"])
    for k in ("usage", "billable"):
        for d in e[k] or []:
            out[f"{k}[{d['unit']}]"] = d["value"]
    return out


def _pair(b, e) -> dict:
    d = e - b if b is not None and e is not None else None
    return {"baseline": b, "enhanced": e, "delta": None if d is None else wfreport._num(d)}


def _table(base: dict, enh: dict, provider: str) -> dict:
    fb, fe = _flat(base, provider), _flat(enh, provider)
    keys = [m for m in (*RUBRIC, *METRICS) if m in fb or m in fe]
    keys = list(dict.fromkeys(keys)) + sorted(k for k in {*fb, *fe} if "[" in k)
    return {k: _pair(fb.get(k), fe.get(k)) for k in keys}


def compare(base: dict, enh: dict) -> dict:
    """Two checked artifacts side by side. Refusals: a different suite hash, or mock vs recorded."""
    for name, a in (("baseline", base), ("enhanced", enh)):
        bad = check_artifact(a)
        if bad:
            raise BenchError(f"{name} artifact is not valid: {bad[0]}")
    if base["suite"]["sha256"] != enh["suite"]["sha256"]:
        raise BenchError("the artifacts come from different suites (sha256 differs)")
    if base["mode"] != enh["mode"]:
        raise BenchError("one artifact is mock and the other recorded; compare like with like")
    scenarios, totals = {}, {}
    sids = sorted(set(base["scenarios"]) | set(enh["scenarios"]))
    empty = {"providers": {}, "simulated": None}
    per_side = {"baseline": {}, "enhanced": {}}  # provider -> [entries]
    for sid in sids:
        sb, se = base["scenarios"].get(sid, empty), enh["scenarios"].get(sid, empty)
        scenarios[sid] = {"providers": {}, "simulated": {"baseline": sb["simulated"],
                                                         "enhanced": se["simulated"]}}
        for p in sorted(set(sb["providers"]) | set(se["providers"])):
            eb, ee = sb["providers"].get(p), se["providers"].get(p)
            scenarios[sid]["providers"][p] = _table(_fold([eb] if eb else []),
                                                    _fold([ee] if ee else []), p)
            for side, e in (("baseline", eb), ("enhanced", ee)):
                if e:
                    per_side[side].setdefault(p, []).append(e)
    for p in sorted(set(per_side["baseline"]) | set(per_side["enhanced"])):
        fb, fe = (_fold(per_side[s].get(p, [])) for s in ("baseline", "enhanced"))
        t = _table(fb, fe, p)
        cov = {s: {k: sum(1 for e in per_side[s].get(p, []) if _flat(_fold([e]), p).get(k) is not None)
                   for k in t} for s in per_side}
        totals[p] = {k: {**v, "coverage": {"baseline": cov["baseline"][k],
                                           "enhanced": cov["enhanced"][k]}} for k, v in t.items()}
    for sid, sc in scenarios.items():
        if not sc["providers"]:  # nothing recorded on either side: every metric still prints
            sc["unrecorded"] = _table(_fold([]), _fold([]), "none")
    return {"kind": "aw-bench-compare", "version": VERSION, "suite": dict(base["suite"]),
            "mode": base["mode"], "baseline": {"arm": base["arm"]},
            "enhanced": {"arm": enh["arm"]}, "scenarios": scenarios, "totals": totals,
            "scenario_count": len(sids),
            "totals_unrecorded": None if totals else _table(_fold([]), _fold([]), "none")}


def compare_json(cmp: dict) -> dict:
    return cmp


def _val(x) -> str:
    return NOT_MEASURED if x is None else wfreport._fmt(x)


def _line(label: str, d: dict, cov=None, n: int = 0) -> str:
    hint = RUBRIC.get(label, ("", "lower"))[1]
    text = f"{label} ({hint} preferred): "
    parts = []
    for side in ("baseline", "enhanced"):
        s = _val(d[side])
        if cov is not None and d[side] is not None and cov[side] < n:
            s += f" ({cov[side]} of {n} scenarios)"
        parts.append(s)
    text += " -> ".join(parts)
    return text + (f" (delta {_val(d['delta'])})" if d["delta"] is not None else "")


def _block(table: dict, indent: str, cov_of=None, n: int = 0) -> list:
    out = []
    order = [k for k in table if k in RUBRIC and RUBRIC[k][0] == "quality"]
    order += [k for k in table if k in RUBRIC and RUBRIC[k][0] == "consumption"]
    order += [k for k in table if k not in RUBRIC]
    for k in order:
        d = table[k]
        line = _line(k, d, cov_of(k) if cov_of else None, n)
        out.append(indent + line)
    return out


def render_compare(cmp: dict) -> list:
    s = cmp["suite"]
    out = [f"Benchmark compare: suite {s['name']} (sha256 {s['sha256'][:12]}), baseline arm "
           f"{cmp['baseline']['arm']}, enhanced arm {cmp['enhanced']['arm']}, mode {cmp['mode']}",
           "Quality metrics first, then consumption. Providers are never summed together."]
    if cmp["mode"] == "mock":
        out.append("Mock artifacts hold no observations, so every measured metric is "
                   f"{NOT_MEASURED}.")
    for sid, sc in cmp["scenarios"].items():
        out.append(f"scenario {sid}")
        for p, table in sc["providers"].items():
            out.append(f"  provider {p}")
            out += _block(table, "    ")
        if "unrecorded" in sc:
            out.append("  no provider recorded on either side")
            out += _block(sc["unrecorded"], "    ")
        sim = sc["simulated"]
        if cmp["mode"] == "mock":
            out.append("  Simulated (mock scheduler, not a measurement):")
            for k in ("tasks", "planned_launches", "rounds", "attempts", "rework"):
                b, e = (sim[x][k] if sim[x] else None for x in ("baseline", "enhanced"))
                out.append(f"    {k}: {_val(b)} -> {_val(e)}" + (
                    f" (delta {wfreport._fmt(e - b)})" if b is not None and e is not None else ""))
    if cmp["totals_unrecorded"]:
        out.append("Totals across scenarios: no provider recorded on either side")
        out += _block(cmp["totals_unrecorded"], "  ")
    if cmp["totals"]:
        n = cmp["scenario_count"]
        out.append("Totals across scenarios, per provider (counts summed, peak_context the maximum)")
        for p, table in cmp["totals"].items():
            out.append(f"  provider {p}")
            out += _block({k: {x: v[x] for x in ("baseline", "enhanced", "delta")}
                           for k, v in table.items()}, "    ",
                          lambda k, t=table: t[k]["coverage"], n)
    if p_claude_missing(cmp):
        out.append(f"cache hit rate: {NOT_MEASURED} (no verified formula) for providers other "
                   "than claude")
    return out


def p_claude_missing(cmp: dict) -> bool:
    return any(p != "claude" for p in cmp["totals"])


# ---------------------------------------------------------------- the approval gate
def review_launches(g: dict) -> int:
    """Independent reviews a graph can bill: `workflow run` asks for one `aw review` per attempt
    of each risk high task (the review launch is separate from the workflow's own launches)."""
    return sum(_graph.task_attempts(t) for t in g["tasks"] if wfgraph.verify.review_required(t))


def gate_text(suite: dict, arm: str) -> str:
    ids = [s["id"] for s in suite["scenarios"]]
    h = suite_hash(suite)[:8]
    graphs = [arm_graph(suite, i, arm, h) for i in ids]
    provs = sorted({t["provider"] for g in graphs for t in g["tasks"]})
    work = sum(wfgraph.planned_launches(g) for g in graphs)
    revs = sum(review_launches(g) for g in graphs)
    extra = ", plus the reviewer provider you name for each review" if revs else ""
    return (
        "aw bench never starts a live run: it would launch billed agent sessions.\n"
        f"A live run needs a person's explicit approval for: suite {suite['name']} v{VERSION} "
        f"(sha256 {suite_hash(suite)[:12]}), arm {arm}, scenarios {', '.join(ids)}, providers "
        f"{', '.join(provs)}{extra}, at most {work + revs} launches ({work} workflow launches "
        f"and {revs} independent reviews).\n"
        "After approval, in a throwaway repository with a fresh, empty state dir for each trial "
        "(AGENT_WORKFLOW_STATE_DIR; collect sums everything in it) and one Orca worktree named "
        "like each task id (or pass --worktree SEL), for each scenario: aw bench SUITE "
        f"--arm {arm} --graph <scenario> > <file>; aw workflow plan <file>; aw workflow run "
        "<file> --apply. Each risk high task also needs an independent review before it "
        "completes: aw review <task id> <agent> (billed, counted above). Then record each task: "
        "for a task run by claude, aw metrics --task <task id> --transcript <path> --apply; for a "
        "task run by another provider no transcript is read, so type in what its own report "
        "shows: aw metrics --task <task id> --provider <provider> --requests N --raw-tokens N "
        "--apply (do not enter a duration: workflow run already records each task's time), and what "
        "you do not enter stays not measured. Finally: aw bench "
        f"SUITE --arm {arm} --collect > {arm}.json.\n"
        "See docs/benchmark.md.")
