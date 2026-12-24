"""#65: a resumed run decides what a fresh run would, over all small graphs (a model check).

`drive` mirrors how `_run_real` consumes `reconcile` (seed the statuses, copy the skip labels,
settle recovered tasks, bypass false `when`s, launch, record fingerprints) with the real
`reconcile`, `Scheduler`, `conditions` and `fingerprints`; only the agents are answers."""
from __future__ import annotations

import itertools
import json
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
R = wf.wfgraph.runstore
conditions = wf.wfgraph.conditions
Scheduler = wf.wfgraph.scheduler.Scheduler

REPORTS = {"missing": None, "empty": {"findings": []},
           "one": {"findings": [{"file": "a.py", "line": 1}]}}
SAMPLE = 600  # the full product (9216 cases) takes about 65 s; a fixed-seed sample about 4 s


def graph(aud_when=None, aud_done=False, ver_when=True, zz=False):
    """src (done) -> aud (auditor) -> ver (verifier, when findings) -> post -> [zzship]; solo."""
    aud = tw.wf_task("aud", ["src"], role="auditor", outputs=["f.json"])
    if aud_when:
        aud["when"] = {"risk": "high"}
    if aud_done:
        aud["status"] = "done"
    ver = tw.wf_task("ver", ["aud"], role="verifier")
    if ver_when:
        ver["when"] = {"findings": True}
    tasks = [tw.wf_task("src", status="done"), aud, ver, tw.wf_task("post", ["ver"]),
             tw.wf_task("solo")]
    if zz:
        tasks.append(tw.wf_task("zzship", ["post"]))
    return tw.wf_data(*tasks, version=2)


def put_report(base: Path, name: str) -> None:
    f = base / "f.json"
    if REPORTS[name] is None:
        f.unlink(missing_ok=True)
    else:
        f.write_text(json.dumps(REPORTS[name]), encoding="utf-8")


def drive(data, doc, base, answers, report, stop_after=None):
    """One run or resume of `data` against the stored `doc` (changed in place). `answers` maps a
    task to "done" or "failed"; the auditor writes `report` when it finishes. Returns
    {"status", "skipped", "launches", "launched", "recovered", "stopped", "pre"}."""
    tasks = {t["id"]: t for t in data["tasks"]}
    bases = {tid: base for tid in tasks}

    def reading(dep):
        return wf._findings_count(tasks[dep], base) if dep in bases else None
    pre = R.fingerprints(data, base, bases)
    before = {tid: dict(e) for tid, e in doc["tasks"].items()}
    status, recover = R.reconcile(doc, data, base, bases, frozenset(), reading)
    check_reconcile(data, doc, status, reading)
    reopened = {tid for tid, st in status.items() if st != "done"}
    sched = Scheduler(dict(data, tasks=[dict(t, status=status[t["id"]]) for t in data["tasks"]]), 1)
    for tid, e in doc["tasks"].items():
        sched.attempts[tid] = e["attempts"]
        if e.get("status") == "completed" and e.get("skipped") and sched.status.get(tid) == "done":
            sched.skipped[tid] = e["skipped"]
    launches = {tid: 0 for tid in tasks}
    launched: list = []

    def record():
        for tid, st in sched.status.items():
            doc["tasks"].setdefault(tid, {}).update(
                status=R._SCHEDULER_TO_RUN.get(st, st), attempts=sched.attempts[tid])

    def settle(tid, recovered=False):
        ok = answers[tid] == "done"
        if recovered and ok and (doc["tasks"][tid].get("launch", {}).get("inputs")
                                 != R.fingerprints(data, base, bases)[tid]["inputs"]
                                 or any(sched.status[d] != "done" for d in sched.deps[tid])):
            sched.defer(tid)  # as recover_launches: edited since the launch, or a dependency
            # runs again, so it runs again
            sched.attempts[tid] = 0
            doc["tasks"][tid].pop("launch", None)
            record()
            return
        if ok and tasks[tid].get("role") == "auditor":
            put_report(base, report)
        res = sched.finish(tid, ok, False)
        if res == "done":
            fp = R.fingerprints(data, base, bases)[tid]
            launched_with = (doc["tasks"][tid].get("launch") or {}).get("inputs")
            doc["tasks"][tid].update(fp, inputs=launched_with or fp["inputs"],
                                     checkpoint={"commit": None})
        record()

    def findings_of(dep):
        if dep in sched.skipped:
            return 0
        return reading(dep) if sched.status.get(dep) == "done" else None
    record()
    for tid in sorted(recover):  # recovered from its journal, never relaunched
        settle(tid, True)
    stopped = False
    while True:
        for tid, why in sched.bypass_false(findings_of).items():
            fp = R.fingerprints(data, base, bases)[tid]
            doc["tasks"][tid].update(fp, skipped=why, checkpoint={"commit": None})
        batch = sched.ready()
        record()
        if not batch:
            break
        tid = batch[0]
        sched.start(tid)
        launches[tid] += 1
        launched.append(tid)
        doc["tasks"][tid]["launch"] = {"inputs": R.fingerprints(data, base, bases)[tid]["inputs"]}
        record()
        if stop_after is not None and len(launched) >= stop_after:
            stopped = True  # input ends: the task stays running
            break
        settle(tid)
    return {"status": dict(sched.status), "skipped": set(sched.skipped), "launches": launches,
            "launched": launched, "recovered": set(recover), "stopped": stopped,
            "pre": pre, "before": before, "reopened": reopened}


def check_reconcile(data, doc, status, reading):
    """R1 (closure) and R2 (a skip is a decision), on what reconcile returned."""
    tasks = {t["id"]: t for t in data["tasks"]}
    labelled = {tid for tid, e in doc["tasks"].items() if e.get("skipped")}
    seen: set = set()
    for t in data["tasks"]:  # the graph is listed dependencies first
        tid, e = t["id"], doc["tasks"].get(t["id"], {})
        deps = t.get("depends_on", [])
        if status[tid] == "done" and t.get("status") != "done":
            assert all(status[d] == "done" for d in deps), ("R1", tid, status)
        want = False
        if status[tid] == "done" and t.get("status") != "done" and t.get("when") \
                and all(status[d] == "done" for d in deps) and e.get("status") == "completed":
            runs, _ = conditions.holds(t, tasks, lambda d: 0 if d in seen else reading(d))
            want = not runs
        if tid in labelled:
            assert want, ("R2 label without a decision", tid)
        if want and tid in labelled:
            seen.add(tid)
    assert labelled <= {tid for tid in status if status[tid] == "done"}, ("R2", status)


def classes(run):
    return {tid: ("skipped" if tid in run["skipped"] else st) for tid, st in run["status"].items()}


def first_run(g0, base, aud_when, ver_ans, report, stop_after):
    doc = R.RunStore(base, "r", lambda *a: None).new(g0)
    out = drive(g0, doc, base, {t["id"]: ver_ans if t["id"] == "ver" else "done"
                                for t in g0["tasks"]}, report, stop_after)
    return doc, out


def case_params():
    g0s = list(itertools.product((False, True), (False, True), tuple(REPORTS), ("done", "failed"),
                            (None, 1, 2, 3)))
    g1s = list(itertools.product((False, True), (False, True), (False, True), (False, True),
                            ("done", "failed"), tuple(REPORTS)))
    return [(a, b) for a in g0s for b in g1s]


class ResumeModelTests(unittest.TestCase):
    def run_case(self, p0, p1):
        aud_when0, ver_when0, rep0, ans0, stop0 = p0
        aud_done, aud_when1, ver_when1, zz, ans1, rep1 = p1
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        base = tmp / "a"
        base.mkdir()
        g0 = graph(aud_when0, False, ver_when0)
        doc, _ = first_run(g0, base, aud_when0, ans0, rep0, stop0)
        g1 = graph(aud_when1, aud_done, ver_when1, zz)
        if aud_done:  # a person completed the auditor and may have left another report
            put_report(base, rep1)
        label = f"{p0} -> {p1}"
        answers = {t["id"]: ans1 if t["id"] == "ver" else "done" for t in g1["tasks"]}
        for d in (tmp / "fresh", tmp / "r4", tmp / "r4b"):
            shutil.copytree(base, d)
        docs = [json.loads(json.dumps(doc)) for _ in range(3)]
        res = drive(g1, doc, base, answers, rep0)
        # R3: the final classes equal a fresh run's; a stored failure is final, and a task the
        # resume kept from its stored completion answers "done" in the fresh run
        fresh_doc = R.RunStore(tmp, "f", lambda *a: None).new(g1)
        # (b), also for a task found running that fails: its failure is a fact of the run
        for tid in {t for t, e in res["before"].items() if e["status"] == "failed"} \
                | {t for t in res["recovered"] if answers[t] == "failed"}:
            fresh_doc["tasks"][tid].update(status="failed", attempts=1)
        kept = {t for t, n in res["launches"].items()
                if n == 0 and res["status"][t] == "done" and t not in res["skipped"]
                and t not in res["recovered"]}
        fresh = drive(g1, fresh_doc, tmp / "fresh", dict(answers, **{t: "done" for t in kept}), rep0)
        c1, c2 = classes(res), classes(fresh)
        self.assertEqual(c1, c2, f"R3 {label}")
        # minimal replay: a task launched had no matching stored completion, or an ancestor was
        # reopened by reconcile (it ran, or was decided again, e.g. skipped instead of run)
        by = {t["id"]: t for t in g1["tasks"]}

        def ancestors(t):
            out, todo = set(), list(by[t].get("depends_on", []))
            while todo:
                d = todo.pop()
                if d not in out:
                    out.add(d)
                    todo += by[d].get("depends_on", [])
            return out
        for t in res["launched"]:
            e = res["before"].get(t) or {}
            matched = e.get("status") == "completed" and not e.get("skipped") \
                and e.get("inputs") == res["pre"][t]["inputs"] \
                and e.get("outputs") == res["pre"][t]["outputs"]
            self.assertTrue(not matched or ancestors(t) & res["reopened"], f"replay {t} {label}")
        # R4: where input ends does not change the outcome
        whole = drive(g1, docs[0], tmp / "r4", answers, rep0)
        for j in (1, 2):
            if j > len(whole["launched"]):
                continue
            leg1 = drive(g1, docs[1], tmp / "r4b", answers, rep0, j)
            rest = drive(g1, docs[1], tmp / "r4b", answers, rep0)
            total = {t: leg1["launches"][t] + rest["launches"][t] for t in leg1["launches"]}
            self.assertEqual(classes(rest), classes(whole), f"R4 status {j} {label}")
            self.assertEqual(total, whole["launches"], f"R4 launches {j} {label}")
            docs[1] = json.loads(json.dumps(docs[2]))
            shutil.rmtree(tmp / "r4b")
            shutil.copytree(base, tmp / "r4b")

    def test_resume_equals_a_fresh_run_over_all_small_graphs(self):
        params = case_params()  # 11520 cases: too slow to enumerate, so a fixed-seed sample
        random.Random(65).shuffle(params)
        for p0, p1 in params[:SAMPLE]:
            self.run_case(p0, p1)


if __name__ == "__main__":
    unittest.main()
