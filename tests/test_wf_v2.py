"""Workflow version 2: static fan-out / fan-in expansion (P1 of #65) and conditional tasks (P2)."""
from __future__ import annotations

import copy
import hashlib
import io
import re
import json
import shutil
import subprocess
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
graph, expand, cond = wf.wfgraph.graph, wf.wfgraph.expand, wf.wfgraph.conditions
runstore = wf.wfgraph.runstore


def v2(*tasks, **kw):
    return tw.wf_data(*tasks, version=2, **kw)


def shard(sid, *files, **kw):
    d = {"id": sid, "files": list(files)}
    d.update(kw)
    return d


def api(shards=None, **kw):
    return tw.wf_task("api", fan_out=[shard("a", "src/a.py"), shard("b", "src/b.py")] if shards is None else shards,
                      **kw)


def ids(data):
    return [t["id"] for t in data["tasks"]]


class ExpandTests(unittest.TestCase):
    def test_ids_order_and_template_fields(self):
        data = v2(tw.wf_task("first"),
                  api(objective="build api", docs=["d.md"], risk="high", provider="codex",
                      shards=None) if False else
                  tw.wf_task("api", ["first"], objective="build api", docs=["d.md"], risk="high",
                             provider="codex",
                             fan_out=[shard("a", "src/a.py", objective="part a", docs=["x.md"]),
                                      shard("b", "src/b.py", outputs=["out/b.txt"])]),
                  tw.wf_task("last"))
        self.assertEqual(graph.validate(data), [])
        out = expand.expand(data)
        self.assertEqual(ids(out), ["first", "api.a", "api.b", "last"])
        a, b = out["tasks"][1], out["tasks"][2]
        self.assertNotIn("fan_out", a)
        self.assertEqual((a["objective"], b["objective"]), ("build api: part a", "build api (part b)"))
        self.assertEqual((a["docs"], b["docs"]), (["d.md", "x.md"], ["d.md"]))
        self.assertEqual(b["outputs"], ["out/b.txt"])
        self.assertEqual((a["files"], a["risk"], a["provider"], a["depends_on"]),
                         (["src/a.py"], "high", "codex", ["first"]))
        self.assertNotIn("fan_out", json.dumps(out))

    def test_expand_is_pure_and_v1_is_the_same_object(self):
        data = v2(api())
        before = copy.deepcopy(data)
        out = expand.expand(data)
        self.assertEqual(data, before)
        self.assertIsNot(out, data)
        v1 = tw.wf_data(tw.wf_task("a"))
        self.assertIs(expand.expand(v1), v1)

    def test_join_rewrite_including_another_template(self):
        data = v2(api(), tw.wf_task("join", ["api", "api.a"]),
                  tw.wf_task("other", ["api"], fan_out=[shard("x", "o/x.py"), shard("y", "o/y.py")]))
        self.assertEqual(graph.validate(data), [])
        out = {t["id"]: t for t in expand.expand(data)["tasks"]}
        self.assertEqual(out["join"]["depends_on"], ["api.a", "api.b"])
        self.assertEqual(out["other.x"]["depends_on"], ["api.a", "api.b"])
        self.assertEqual(out["other.y"]["depends_on"], ["api.a", "api.b"])
        self.assertEqual(graph.validate(v2(api(), tw.wf_task("j", ["api.a", "api"]))), [])

    def test_group_id_is_no_longer_a_task(self):
        data = v2(api(), tw.wf_task("join", ["api"]))
        self.assertNotIn("api", ids(expand.expand(data)))

    def err(self, data):
        return graph.validate(data)

    def has(self, data, text):
        errs = self.err(data)
        self.assertTrue(any(text in e for e in errs), (text, errs))

    def test_refusal_rules(self):
        self.has(v2(api(files=["z.py"])), "cannot have files")
        self.has(v2(api(outputs=["z.txt"])), "cannot have outputs")
        self.has(v2(api([shard("a")])), "writer shard must own at least one file")
        self.has(v2(api([shard("a", "x"), shard("a", "y")])), "duplicate shard id 'a'")
        self.has(v2(api([shard("bad id", "x")])), "fan_out[0] id must match")
        self.has(v2(api([])), "1 to 16 shards")
        self.has(v2(api([shard(f"s{i}", f"f{i}") for i in range(17)])), "1 to 16 shards")
        self.has(v2(api([{"id": "a", "files": ["x"], "role": "docs"}])), "unknown field 'role'")
        self.has(v2(api(reuse="x")), "a fan_out task cannot have reuse")
        self.has(v2(tw.wf_task("a", reuse="b")), "reuse must name one of its depends_on")

    def test_read_only_shards_need_no_files(self):
        data = v2(tw.wf_task("rev", role="reviewer", fan_out=[{"id": "a"}, {"id": "b"}]))
        self.assertEqual(graph.validate(data), [])

    def test_overlapping_shards_use_the_core_ownership_error(self):
        errs = graph.validate(v2(api([shard("a", "src/x.py"), shard("b", "src/x.py")])))
        self.assertEqual(errs, ["tasks api.a and api.b both own 'src/x.py'"])
        errs = graph.validate(v2(api(), tw.wf_task("w", files=["src/a.py"])))
        self.assertEqual(errs, ["tasks api.a and w both own 'src/a.py'"])

    def test_id_too_long_and_collision(self):
        long = "g" * 60
        self.has(v2(tw.wf_task(long, fan_out=[shard("abcdefgh", "x")])), "longer than 64")
        self.has(v2(api(), tw.wf_task("api.a", files=["q"])), "duplicate task id 'api.a'")

    def test_deterministic_and_key_order_independent(self):
        data = v2(api(), tw.wf_task("join", ["api"]))
        first = graph.validate(data)
        self.assertEqual(first, graph.validate(data))
        shuffled = copy.deepcopy(data)
        for t in shuffled["tasks"]:
            keys = list(t)
            random.Random(3).shuffle(keys)
            t.update({k: t.pop(k) for k in keys})
        self.assertEqual(json.dumps(expand.expand(shuffled)["tasks"], sort_keys=True),
                         json.dumps(expand.expand(data)["tasks"], sort_keys=True))

    def test_launch_cap_counts_expanded_tasks(self):
        errs = graph.validate(v2(api(), max_launches=1))
        self.assertEqual(errs, ["planned launches 2 exceed the cap 1"])


class VersionTests(unittest.TestCase):
    def test_version_error_and_hint(self):
        self.assertIn("version must be 1 or 2, got 3", graph.validate({"version": 3, "tasks": [tw.wf_task("a")]}))
        self.assertEqual(graph.SCHEMA_VERSIONS, (1, 2))
        self.assertEqual(graph.SCHEMA_VERSION, 2)
        errs = graph.validate(tw.wf_data(api()))
        self.assertIn("task api: unknown field 'fan_out' (needs \"version\": 2)", errs)
        errs = graph.validate(tw.wf_data(tw.wf_task("a", bogus=1)))
        self.assertEqual(errs, ["task a: unknown field 'bogus'"])

    def test_v2_without_new_fields_equals_v1(self):
        tasks = [tw.wf_task("a", files=["a.py"]), tw.wf_task("b", ["a"])]
        self.assertEqual(graph.validate(tw.wf_data(*tasks)), graph.validate(v2(*tasks)))
        bad = [tw.wf_task("a", ["zz"])]
        self.assertEqual(graph.validate(tw.wf_data(*bad)), graph.validate(v2(*bad)))


class V1UnchangedTests(tw.Base):
    def test_example_v1_through_both_paths(self):
        example = Path(__file__).resolve().parent.parent / "examples" / "workflow.example.json"
        data = graph.load(example)
        self.assertEqual(graph.validate(data), [])
        self.assertIs(expand.expand(data), data)
        v2data = dict(data, version=2)
        self.assertEqual(expand.expand(v2data)["tasks"], data["tasks"])
        a = wf.wfgraph.run_mock(data, 2)
        b = wf.wfgraph.run_mock(expand.expand(v2data), 2)
        self.assertEqual(a, b)


class RunTests(tw.ProviderAdapterTests):
    """Reuses the fake-Orca fixtures; the inherited tests are dropped below."""

    def wf_v2(self, role="implementer"):
        fan = [shard("a", "src/a.py"), shard("b", "src/b.py")] if role == "implementer" \
            else [{"id": "a", "outputs": ["r/a.md"]}, {"id": "b", "outputs": ["r/b.md"]}]
        return self.write(v2(tw.wf_task("api", provider="codex", role=role, fan_out=fan),
                             tw.wf_task("join", ["api"], provider="codex", role="reviewer")))

    def test_mock_shows_shards_in_parallel_then_the_join(self):
        path = self.wf_v2()
        out = wf.wfgraph.run_mock(wf._load_workflow(mock.Mock(file=path, max_launches=None)), 2)
        self.assertEqual([r["start"] for r in out["rounds"]], [["api.a", "api.b"], ["join"]])
        code, text = self.cli("workflow", "run", path, "--mock")
        self.assertEqual(code, 0, text)
        self.assertIn("api.a", text)
        self.assertIn("join", text)

    def test_validate_and_plan_use_expanded_tasks(self):
        path = self.wf_v2()
        code, text = self.cli("workflow", "validate", path)
        self.assertEqual(code, 0, text)
        self.assertIn("3 tasks", text)
        code, text = self.cli("workflow", "plan", path)
        self.assertIn("api.a", text)
        self.assertNotIn("fan_out", text)

    @mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []})  # no real commits
    def test_apply_launches_shards_then_the_join(self):
        self.in_tmp()
        self.linked_checkouts()
        path = self.wf_v2("scout")
        code, out = self.run_apply(path, "done\n" * 3, None, "--concurrency", "2")
        launches = self.launches()
        self.assertEqual(len(launches), 3, out)
        order = [next(t for t in ("task api.a", "task api.b", "task join") if t in l)
                 for l in launches]
        self.assertEqual(sorted(order[:2]), ["task api.a", "task api.b"], order)
        self.assertEqual(order[2], "task join")
        self.assertIn("run: 3 done", out)

for _name in [n for n in dir(tw.ProviderAdapterTests) if n.startswith("test_")]:
    setattr(RunTests, _name, None)  # run only this file's tests


def when_data(when, dep_kw=None, role="verifier", **kw):
    return v2(tw.wf_task("dep", **(dep_kw or {})),
              tw.wf_task("chk", ["dep"], role=role, when=when, **kw),
              tw.wf_task("after", ["chk"]), tw.wf_task("solo"))


class ConditionCheckTests(unittest.TestCase):
    def errs(self, when, **kw):
        return graph.validate(when_data(when, **kw))

    def test_valid_forms(self):
        for when in ({"risk": "high"}, {"files": ["src/*"]}, {"findings": True},
                     {"risk": "high", "files": ["a"], "findings": True}):
            self.assertEqual(self.errs(when, dep_kw={"role": "auditor", "outputs": ["f.json"]}), [], when)

    def test_refusals(self):
        cases = [({}, "at least one of"), ("high", "at least one of"), ({"nope": 1}, "unknown field 'nope'"),
                 ({"risk": "low"}, 'must be "high"'), ({"files": []}, "non-empty list"),
                 ({"files": [""]}, "non-empty list"), ({"findings": False}, "must be true")]
        for when, text in cases:
            self.assertTrue(any(text in e for e in self.errs(when)), (when, self.errs(when)))
        self.assertTrue(any("only a checker role" in e for e in self.errs({"risk": "high"}, role="implementer",
                                                                          files=["x.py"])))
        nodeps = v2(tw.wf_task("chk", role="verifier", when={"risk": "high"}))
        self.assertTrue(any("needs depends_on" in e for e in graph.validate(nodeps)))

    def test_v1_refuses_when_with_hint(self):
        data = tw.wf_data(tw.wf_task("a"), tw.wf_task("c", ["a"], role="verifier", when={"risk": "high"}))
        self.assertIn("task c: unknown field 'when' (needs \"version\": 2)", graph.validate(data))

    def test_when_survives_expansion_and_shards_copy_it(self):
        data = v2(api(), tw.wf_task("rev", ["api"], role="reviewer", when={"files": ["src/*"]},
                                    fan_out=[{"id": "x", "outputs": ["r/x"]}, {"id": "y", "outputs": ["r/y"]}]))
        self.assertEqual(graph.validate(data), [])
        out = {t["id"]: t for t in expand.expand(data)["tasks"]}
        self.assertEqual(out["rev.x"]["when"], {"files": ["src/*"]})
        self.assertEqual(out["rev.x"]["depends_on"], ["api.a", "api.b"])


class HoldsTests(unittest.TestCase):
    def table(self, when, dep=None, findings=None, role="verifier"):
        dep = dict({"id": "dep"}, **(dep or {}))
        chk = {"id": "chk", "role": role, "depends_on": ["dep"], "when": when}
        tasks = {"dep": dep, "chk": chk}
        return cond.holds(chk, tasks, lambda d: findings), cond.static(chk, tasks)

    def test_risk(self):
        self.assertEqual(self.table({"risk": "high"}, {"risk": "high"})[0], (True, "dep has risk high"))
        self.assertEqual(self.table({"risk": "high"}, {"risk": "low"})[0][0], False)
        self.assertEqual(self.table({"risk": "high"})[1], False)
        self.assertEqual(self.table({"risk": "high"}, {"risk": "high"})[1], True)

    def test_files_glob_edges(self):
        def hit(glob, path):
            return self.table({"files": [glob]}, {"files": [path]})[0][0]
        self.assertTrue(hit("src/auth/*", "src/auth/login.py"))
        self.assertTrue(hit("src/*", "src/auth/deep/x.py"))  # * also matches /
        self.assertTrue(hit("SRC/Auth/*", "src/auth/x.py"))  # both sides are normalized and folded
        self.assertTrue(hit("src/auth/*", "./src//auth/x.py"))
        self.assertFalse(hit("src/auth/*", "src/other/x.py"))
        self.assertFalse(hit("*.md", "src/x.py"))
        self.assertFalse(self.table({"files": ["src/*"]}, {"docs": ["src/x.py"]})[0][0])  # owned files only

    def test_findings(self):
        aud = {"role": "auditor", "outputs": ["f.json"]}
        when = {"findings": True}
        self.assertEqual(self.table(when, aud, 0)[0][0], False)
        self.assertEqual(self.table(when, aud, 2)[0], (True, "dep reports 2 findings"))
        self.assertEqual(self.table(when, aud, 1)[0], (True, "dep reports 1 finding"))
        self.assertEqual(self.table(when, aud, None)[0], (True, "dep's findings are unknown"))
        self.assertIsNone(self.table(when, aud, 0)[1])  # only a run can tell
        no_aud = self.table(when, {"role": "implementer"}, 5)
        self.assertEqual((no_aud[0][0], no_aud[1]), (False, False))  # no auditor dependency: never

    def test_any_condition_holds(self):
        when = {"risk": "high", "files": ["src/*"]}
        self.assertTrue(self.table(when, {"files": ["src/a.py"]})[0][0])
        self.assertTrue(self.table(when, {"risk": "high"})[0][0])
        ok, why = self.table(when, {"files": ["lib/a.py"]})[0]
        self.assertFalse(ok)
        self.assertIn("no dependency has risk high", why)
        self.assertIn("no dependency file matches src/*", why)

    def test_no_when_always_runs(self):
        self.assertEqual(cond.holds({"id": "a"}, {}, lambda d: None), (True, ""))
        self.assertTrue(cond.static({"id": "a"}, {}))


class SchedulerBypassTests(unittest.TestCase):
    def test_bypass_unblocks_dependents_and_records_reason(self):
        s = wf.wfgraph.Scheduler(when_data({"risk": "high"}), 2)
        self.assertEqual(s.ready(), ["dep", "solo"])
        for t in ("dep", "solo"):
            s.start(t)
            s.finish(t, True)
        self.assertEqual(s.bypass_false(), {"chk": "no dependency has risk high"})
        self.assertEqual((s.status["chk"], s.attempts["chk"], s.ready()), ("done", 0, ["after"]))
        self.assertEqual(s.skipped, {"chk": "no dependency has risk high"})
        s.invalidate(["dep"])
        self.assertEqual((s.skipped, s.status["chk"]), ({}, "pending"))

    def test_bypass_refuses_a_task_that_is_not_ready(self):
        s = wf.wfgraph.Scheduler(when_data({"risk": "high"}), 2)
        with self.assertRaises(ValueError):
            s.bypass("chk", "x")

    def test_skip_cascades_to_a_conditional_dependent(self):
        data = v2(tw.wf_task("dep"), tw.wf_task("c1", ["dep"], role="verifier", when={"risk": "high"}),
                  tw.wf_task("c2", ["c1"], role="reviewer", when={"risk": "high"}), tw.wf_task("end", ["c2"]))
        out = wf.wfgraph.run_mock(data, 2)
        self.assertEqual(out["skipped"].keys(), {"c1", "c2"})
        self.assertEqual([r["start"] for r in out["rounds"]], [["dep"], ["end"]])
        self.assertEqual(out["rounds"][1]["skipped"], ["c1", "c2"])
        self.assertEqual(set(out["status"].values()), {"done"})


class ConditionMockTests(tw.Base):
    def mock_run(self, data):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return self.cli("workflow", "run", str(p), "--mock")

    def test_false_condition_skips_and_dependent_and_unrelated_run(self):
        code, text = self.mock_run(when_data({"risk": "high"}))
        self.assertEqual(code, 0, text)
        self.assertIn("round 1: dep done, solo done", text)
        self.assertIn("round 2: chk skipped, after done", text)
        self.assertIn("mock run: 4 done (1 skipped)", text)

    def test_true_condition_runs(self):
        code, text = self.mock_run(when_data({"risk": "high"}, dep_kw={"risk": "high"}))
        self.assertEqual(code, 0, text)
        self.assertNotIn("skipped", text)
        self.assertIn("round 2: chk done", text)
        self.assertIn("mock run: 4 done\n", text)

    def test_unknown_findings_hold_and_say_so(self):
        code, text = self.mock_run(when_data({"findings": True}, dep_kw={"role": "auditor", "outputs": ["f.json"]}))
        self.assertEqual(code, 0, text)
        self.assertIn("chk: runs if dep reports findings", text)
        self.assertIn("round 2: chk done", text)

    def test_v1_output_has_no_new_lines(self):
        code, text = self.mock_run(tw.wf_data(tw.wf_task("a"), tw.wf_task("b", ["a"])))
        self.assertEqual(text.splitlines()[-1], "mock run: 2 done")
        self.assertNotIn("skipped", text)


class ConditionRunTests(tw.ProviderAdapterTests):
    """Mocked Orca: an auditor's findings file decides whether the verifier launches."""

    def wf_cond(self):
        return self.write(v2(
            tw.wf_task("aud", provider="codex", role="auditor", outputs=["f.json"]),
            tw.wf_task("ver", ["aud"], provider="codex", role="verifier", when={"findings": True}),
            tw.wf_task("after", ["ver"], provider="codex", role="reviewer"),
            tw.wf_task("solo", provider="codex", role="reviewer")))

    def verifier(self, count):
        def fake(task, commit, sel, env, peers=None):
            if task["id"] == "aud":
                (Path(sel.split(":", 1)[1]) / "f.json").write_text(
                    json.dumps({"findings": [{"id": f"F{i}"} for i in range(count)]}), encoding="utf-8")
            return {"ok": True, "checks": []}
        return fake

    def run_cond(self, count, *extra):
        self.in_tmp()
        self.linked_checkouts()
        path = self.wf_cond()
        with mock.patch.object(wf, "_verify_done", self.verifier(count)):
            code, out = self.run_apply(path, "done\n" * 4, None, "--concurrency", "1", *extra)
        return path, code, out

    def test_empty_findings_skip_the_verifier(self):
        path, code, out = self.run_cond(0)
        self.assertEqual(code, 0, out)
        launched = " ".join(self.launches())
        self.assertNotIn("task ver", launched)
        self.assertIn("task aud", launched)
        self.assertIn("task after", launched)
        self.assertIn("ver: skipped (no auditor dependency reports findings)", out)
        self.assertIn("run: 4 done", out)
        _, status = self.cli("workflow", "status", path)
        self.assertIn("ver: completed (skipped)", status)
        self.assertEqual(len(self.launches()), 3)  # aud, after, solo: nothing for ver
        R = wf.wfgraph.runstore
        state = R.RunStore(self.tmp / "state" / "runs", R.run_id(Path(path)), wf.atomic_write).load()
        self.assertEqual(state["tasks"]["ver"]["checkpoint"], {"commit": None})
        self.assertNotIn("launch", state["tasks"]["ver"])
        self.assertEqual(state["tasks"]["ver"]["attempts"], 0)

    def test_a_finding_launches_the_verifier(self):
        _, code, out = self.run_cond(1)
        self.assertEqual(code, 0, out)
        self.assertEqual(len([l for l in self.launches() if "task ver" in l]), 1)
        self.assertNotIn("skipped", out)

    def test_dry_run_says_it_depends_on_findings(self):
        self.in_tmp()
        self.linked_checkouts()
        code, out = self.cli("workflow", "run", self.wf_cond())
        self.assertIn("ver: runs if aud reports findings", out)
        self.assertNotIn("skipped", out)

    def test_static_false_condition_is_left_out_of_the_budget_order(self):
        data = when_data({"risk": "high"})
        data = dict(data, tasks=[dict(t, provider="codex") for t in data["tasks"]])
        order = wf._launch_order(wf._load_workflow(mock.Mock(file=self.write_file(data), max_launches=None)),
                                 2, {})
        self.assertEqual(order, ["dep", "solo", "after"])

    def write_file(self, data):
        p = self.tmp / "o.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)


for _name in [n for n in dir(tw.ProviderAdapterTests) if n.startswith("test_")]:
    setattr(ConditionRunTests, _name, None)


class PriorityTests(unittest.TestCase):
    """P3: budget-aware priority is a scheduler ordering; no priority is today's ID order."""

    def graph(self, n, rng):
        return tw.wf_data(*[tw.wf_task(f"t{i:02d}", [f"t{j:02d}" for j in range(i) if rng.random() < 0.25])
                            for i in range(n)])

    def drain(self, data, cap, prio):
        sched, order = wf.wfgraph.Scheduler(data, cap, prio), []
        while True:
            batch = sched.ready()
            if not batch:
                return order
            for t in batch:
                sched.start(t)
            order += batch
            for t in batch:
                sched.finish(t, True)

    def test_no_priority_is_id_order_on_random_graphs(self):
        rng = random.Random(65)
        for _ in range(50):
            data = self.graph(rng.randint(3, 12), rng)
            cap = rng.randint(1, 4)
            self.assertEqual(self.drain(data, cap, None), self.drain(data, cap, {}))

    def test_checkers_start_first_within_the_cap(self):
        data = tw.wf_data(tw.wf_task("a"), tw.wf_task("b"), tw.wf_task("c"), tw.wf_task("d"))
        sched = wf.wfgraph.Scheduler(data, 2, {"a": 1, "b": 1, "c": 0, "d": 0})
        got = sched.ready()
        self.assertEqual(got, ["c", "d"])
        for t in got:
            sched.start(t)  # start accepts exactly what ready returned
        with self.assertRaises(ValueError):
            sched.start("a")

    def test_priority_helper_by_mode(self):
        data = tw.wf_data(tw.wf_task("w"), tw.wf_task("r", role="reviewer"),
                          tw.wf_task("x", role="reconciler"), tw.wf_task("v", role="verifier"))
        self.assertIsNone(wf._priority(data, "normal"))
        for mode in ("reserve", "protective"):
            self.assertEqual(wf._priority(data, mode), {"w": 1, "r": 0, "x": 0, "v": 0})

    def test_launch_order_matches_the_runs_priority(self):
        data = tw.wf_data(tw.wf_task("a-impl"), tw.wf_task("m-impl"), tw.wf_task("z-rev", role="reviewer"))
        self.assertEqual(wf._launch_order(data, 1, {}), ["a-impl", "m-impl", "z-rev"])
        prio = wf._priority(data, "reserve")
        self.assertEqual(wf._launch_order(data, 1, {}, prio), ["z-rev", "a-impl", "m-impl"])
        self.assertEqual(wf._launch_order(data, 2, {}, prio), ["z-rev", "a-impl", "m-impl"])


class PriorityRunTests(tw.ProviderAdapterTests):
    def wf_pri(self):
        return self.write(tw.wf_data(
            tw.wf_task("a-impl", provider="codex"),
            tw.wf_task("z-rev", provider="codex", role="reviewer")))

    def run_mode(self, mode):
        self.in_tmp()
        self.linked_checkouts()
        if mode:
            self.cli("usage", "--set-mode", mode, "--apply")
        with mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []}):
            return self.run_apply(self.wf_pri(), "done\n" * 2, None, "--concurrency", "1")

    def test_reserve_launches_the_reviewer_first(self):
        code, out = self.run_mode("reserve")
        self.assertEqual(code, 0, out)
        launches = self.launches()
        self.assertIn("task z-rev", launches[0], out)
        self.assertIn("task a-impl", launches[1], out)

    def test_normal_mode_keeps_id_order(self):
        code, out = self.run_mode(None)
        self.assertEqual(code, 0, out)
        self.assertIn("task a-impl", self.launches()[0], out)

    def test_protective_still_refuses_non_checkers(self):
        code, out = self.run_mode("protective")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("protective", out)
        self.assertEqual(self.launches(), [])


for _name in [n for n in dir(tw.ProviderAdapterTests) if n.startswith("test_")]:
    setattr(PriorityRunTests, _name, None)



pool = wf.wfgraph.pool


def reuse_data(**b_kw):
    return v2(tw.wf_task("a", files=["src/a.py"], docs=["d.md"]),
              tw.wf_task("b", ["a"], files=["src/b.py"], docs=["d.md"], reuse="a", **b_kw))


def good_facts(**over):
    f = {"launched": True, "status": "done", "session": "ref", "resume_cli": "supported",
         "resume_orca": "supported", "context_tokens": 1000,
         "route": {"prior": ("codex", "m", "e"), "task": ("codex", "m", "e")},
         "checkout": {"prior": "k", "task": "k", "between": []},
         "skipped": False, "held": False, "timed_out": False, "unknown": False}
    f.update(over)
    return f


class PoolDecideTests(unittest.TestCase):
    A = {"id": "a", "role": "implementer", "files": ["src/a.py"], "docs": ["d.md"]}
    B = {"id": "b", "role": "implementer", "files": ["src/b.py"], "docs": ["d.md"], "reuse": "a"}

    def decide(self, task=None, prior=None, **over):
        return pool.decide(task or self.B, prior or self.A, good_facts(**over))

    def test_every_check_passing_reuses(self):
        self.assertEqual(self.decide(), ("reuse", []))

    def test_each_check_failing_alone_names_exactly_that_check(self):
        cases = {
            "opted-in": dict(task=dict(self.B, reuse="other")),
            "live-prior": dict(session=None),
            "resume": dict(resume_orca="unavailable"),
            "context": dict(context_tokens=None),
            "cache": dict(route={"prior": ("codex", "m", "e"), "task": ("claude", "m", "e")}),
            "similarity": dict(task=dict(self.B, docs=["z.md"], files=["lib/z.py"])),
            "isolation": dict(checkout={"prior": "k", "task": "other", "between": []}),
        }
        self.assertEqual(tuple(cases), pool.CHECKS)
        for name, over in cases.items():
            decision, reasons = self.decide(**over)
            self.assertEqual((decision, len(reasons)), ("fresh", 1), (name, reasons))

    def test_reasons_come_in_check_order(self):
        decision, reasons = pool.decide(dict(self.B, docs=[], files=["lib/z.py"]), self.A, {})
        self.assertEqual(decision, "fresh")
        self.assertEqual(len(reasons), 6)  # opted in passes: the task names the prior
        self.assertIn("no live prior", reasons[0])
        self.assertIn("resume", reasons[1])
        self.assertIn("context", reasons[2])
        self.assertIn("agent, model or effort", reasons[3])
        self.assertIn("share no docs", reasons[4])
        self.assertIn("checkout", reasons[5])

    def test_unknown_facts_are_fresh(self):
        for key in ("launched", "status", "session", "resume_cli", "resume_orca", "context_tokens",
                    "route", "checkout"):
            facts = good_facts()
            del facts[key]
            self.assertEqual(pool.decide(self.B, self.A, facts)[0], "fresh", key)

    def test_prior_that_did_not_finish_live_is_fresh(self):
        for over in (dict(status="failed"), dict(skipped=True), dict(held=True),
                     dict(timed_out=True), dict(unknown=True), dict(launched=False)):
            self.assertEqual(self.decide(**over)[0], "fresh", over)

    def test_context_over_the_limit_is_fresh(self):
        self.assertEqual(self.decide(context_tokens=pool.CONTEXT_LIMIT)[0], "fresh")
        self.assertEqual(self.decide(context_tokens=pool.CONTEXT_LIMIT - 1)[0], "reuse")

    def test_similarity_by_overlapping_paths(self):
        b = dict(self.B, docs=[], files=["src"])  # a directory that contains the prior's file
        self.assertEqual(self.decide(task=b)[0], "reuse")

    def test_isolation_between_and_role_class(self):
        d, why = self.decide(checkout={"prior": "k", "task": "k", "between": ["x"]})
        self.assertEqual((d, len(why)), ("fresh", 1))
        self.assertIn("x", why[0])
        d, why = self.decide(prior=dict(self.A, role="scout"))
        self.assertEqual((d, why), ("fresh", ["different role class"]))

    def test_real_tables_always_give_fresh(self):
        P = wf.wfgraph.providers
        for agent in P.TABLE:
            facts = good_facts(resume_cli=P.TABLE[agent]["resume"][0],
                               resume_orca=P.ORCA_TABLE["resume"][0], context_tokens=None)
            self.assertEqual(pool.decide(self.B, self.A, facts)[0], "fresh", agent)

    def test_pin_no_run_reuses_while_orca_cannot_resume(self):
        """A table change that lets reuse pass must fail here, so the wiring is done on purpose."""
        P = wf.wfgraph.providers
        self.assertNotEqual(P.ORCA_TABLE["resume"][0], "supported")
        self.assertTrue(all(P.TABLE[a]["resume"][0] != "supported" for a in P.TABLE))
        self.assertIsNone(wf._reuse_facts(self.B, self.A, {
            "launched": {"a"}, "status": {"a": "done"}, "sessions": {"a": "r"}, "skipped": set(),
            "held": set(), "timedout": set(), "unsure": set(), "agent": {"a": "codex", "b": "codex"},
            "spot": {"a": "k", "b": "k"}, "log": [("a", "k")]})["context_tokens"])


class ReuseValidationTests(unittest.TestCase):
    def errs(self, *tasks, **kw):
        return graph.validate(v2(*tasks, **kw))

    def test_valid(self):
        self.assertEqual(graph.validate(reuse_data()), [])

    def test_v1_refuses_it_with_the_hint(self):
        data = reuse_data()
        data["version"] = 1
        self.assertIn("unknown field 'reuse' (needs \"version\": 2)", " ".join(graph.validate(data)))

    def test_checker_role_refused(self):
        errs = self.errs(tw.wf_task("a", role="reviewer"),
                         tw.wf_task("b", ["a"], role="reviewer", reuse="a"))
        self.assertTrue(any("checker role" in e for e in errs), errs)

    def test_not_a_dependency_refused(self):
        errs = self.errs(tw.wf_task("a"), tw.wf_task("b", reuse="a"))
        self.assertTrue(any("must name one of its depends_on" in e for e in errs), errs)
        errs = self.errs(tw.wf_task("a"), tw.wf_task("b", ["a"], reuse=3))
        self.assertTrue(any("must name one of its depends_on" in e for e in errs), errs)

    def test_group_and_template_refused(self):
        errs = self.errs(api(), tw.wf_task("b", ["api"], reuse="api"))
        self.assertTrue(any("fan_out group" in e for e in errs), errs)
        errs = self.errs(tw.wf_task("a"), api(depends_on=["a"], reuse="a"))
        self.assertTrue(any("fan_out task cannot have reuse" in e for e in errs), errs)

    def test_two_successors_refused(self):
        errs = self.errs(tw.wf_task("a", files=["x.py"]), tw.wf_task("b", ["a"], files=["y.py"], reuse="a"),
                         tw.wf_task("c", ["a"], files=["z.py"], reuse="a"))
        self.assertTrue(any("already reused by 'b'" in e for e in errs), errs)

    def test_other_role_refused(self):
        errs = self.errs(tw.wf_task("a", role="scout"), tw.wf_task("b", ["a"], files=["y.py"], reuse="a"))
        self.assertTrue(any("same role" in e for e in errs), errs)


class ReuseMockTests(tw.Base):
    def mock_run(self, data):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return self.cli("workflow", "run", str(p), "--mock")

    def test_mock_prints_the_decision_only_for_tasks_with_reuse(self):
        code, text = self.mock_run(reuse_data())
        self.assertEqual(code, 0, text)
        self.assertEqual(len([l for l in text.splitlines() if "fresh worker" in l]), 1, text)
        self.assertIn("b: fresh worker: ", text)
        self.assertIn("round 2: b done", text)

    def test_mock_without_reuse_has_no_worker_lines(self):
        code, text = self.mock_run(v2(tw.wf_task("a"), tw.wf_task("b", ["a"])))
        self.assertNotIn("worker", text)

    def test_run_mock_rounds_carry_workers(self):
        data = expand.expand(reuse_data())
        res = wf.wfgraph.run_mock(data, 2, facts_of=lambda t, p, i: good_facts())
        self.assertEqual(res["rounds"][1]["workers"], {"b": ["reuse", []]})
        self.assertNotIn("workers", res["rounds"][0])
        self.assertNotIn("workers", wf.wfgraph.run_mock(data, 2)["rounds"][1])


class ReuseRunTests(tw.ProviderAdapterTests):
    """Mocked Orca: the decision is journaled and printed, and every launch is still fresh."""

    def go(self, *extra):
        self.in_tmp()
        self.linked_checkouts()
        path = self.write(reuse_data())
        with mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []}):
            code, out = self.run_apply(path, "done\n" * 2, None, "--concurrency", "1", *extra)
        R = wf.wfgraph.runstore
        state = R.RunStore(self.tmp / "state" / "runs", R.run_id(Path(path)), wf.atomic_write).load()
        return code, out, state

    def test_own_worktree_is_fresh_naming_the_checkout(self):
        code, out, state = self.go()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 2)  # b gets its own LAUNCH
        worker = state["tasks"]["b"]["launch"]["worker"]
        self.assertEqual(worker["decision"], "fresh")
        self.assertTrue(any("checkout" in r for r in worker["reasons"]), worker)
        self.assertTrue(any("resume" in r for r in worker["reasons"]), worker)
        self.assertIn("b: fresh worker: ", out)
        self.assertNotIn("a: fresh worker", out)
        self.assertNotIn("worker", state["tasks"]["a"].get("launch", {}))

    def test_dry_run_prints_the_same_decision(self):
        self.in_tmp()
        self.linked_checkouts()
        code, out = self.cli("workflow", "run", self.write(reuse_data()))
        self.assertIn("b: fresh worker: ", out)


for _name in [n for n in dir(tw.ProviderAdapterTests) if n.startswith("test_")]:
    setattr(ReuseRunTests, _name, None)


if __name__ == "__main__":
    unittest.main()


class ReviewFixPureTests(unittest.TestCase):
    """Regressions from the #65 review: duplicate groups, shard reuse, glob controls, fail-closed
    reuse facts, the v1 mock shape."""

    def test_duplicate_fan_out_group_id_is_refused(self):  # P1-4
        d = v2(api([shard("a", "a")]), api([shard("b", "b")]), tw.wf_task("join", ["api"]))
        self.assertTrue(any("duplicate id" in e for e in graph.validate(d)), graph.validate(d))
        d = v2(tw.wf_task("api", files=["x.py"]), api(), tw.wf_task("join", ["api"]))
        self.assertTrue(any("duplicate id" in e for e in graph.validate(d)), graph.validate(d))

    def test_reuse_cannot_name_a_generated_shard(self):  # P2-1
        d = v2(api(), tw.wf_task("b", ["api.a"], role="reviewer", reuse="api.a"),
               tw.wf_task("c", ["api.a"], reuse="api.a"))
        errs = graph.validate(d)
        self.assertEqual(len([e for e in errs if "generated fan_out shard" in e]), 2, errs)

    def test_glob_with_control_characters_is_refused(self):  # P2-3
        d = v2(tw.wf_task("src"), tw.wf_task("skip", ["src"], role="verifier", when={"files": ["x\ny"]}))
        self.assertTrue(any("control characters" in e for e in graph.validate(d)), graph.validate(d))

    def test_pool_fails_closed_on_unknown_facts(self):  # P1-6
        A, B = PoolDecideTests.A, PoolDecideTests.B
        cases = (
            {"checkout": {"prior": "k", "task": "k"}},
            {"checkout": {"prior": "k", "task": "k", "between": None}},
            {"route": {"prior": (None, None, None), "task": (None, None, None)}},
            {"route": {"prior": ("codex", "m", None), "task": ("codex", "m", None)}},
            {"held": None}, {"unknown": None}, {"skipped": None}, {"timed_out": None},
            {"context_tokens": -1},
        )
        for over in cases:
            facts = good_facts(**over)
            self.assertEqual(pool.decide(B, A, facts)[0], "fresh", over)
        for key in ("held", "unknown", "skipped", "timed_out"):
            facts = good_facts()
            del facts[key]
            self.assertEqual(pool.decide(B, A, facts)[0], "fresh", key)
        self.assertEqual(pool.decide(B, A, good_facts())[0], "reuse")

    def test_v1_mock_result_keeps_its_shape(self):  # P2-4
        example = Path(__file__).resolve().parent.parent / "examples" / "workflow.example.json"
        data = graph.load(example)
        for fail in (set(), {"plan"}):
            out = wf.wfgraph.run_mock(data, 2, fail)
            self.assertEqual(set(out), {"rounds", "status", "attempts"})
            for rnd in out["rounds"]:
                self.assertEqual(set(rnd), {"start", "results", "blocked"})

    def test_bypass_false_keeps_held_back_tasks_pending(self):  # P1-3 (scheduler half)
        d = v2(tw.wf_task("up"), tw.wf_task("skip", ["up"], role="verifier", when={"risk": "high"}),
               tw.wf_task("after", ["skip"]))
        s = wf.wfgraph.Scheduler(expand.expand(d), 1)
        s.start("up")
        s.finish("up", True)
        self.assertEqual(s.bypass_false(lambda x: None, {"skip"}), {})
        self.assertEqual(s.ready({"skip"}), [])
        self.assertEqual(s.status["after"], "pending")
        self.assertEqual(list(s.bypass_false()), ["skip"])


pool = wf.wfgraph.pool


class ReviewFixRunTests(tw.ProviderAdapterTests):
    """Runner regressions from the #65 review (mocked Orca)."""

    FINDING = {"file": "a.py", "line": 3, "severity": "P1", "evidence": "trace", "failure_scenario": "crash"}

    def ok_verify(self, task, commit, sel, env, peers=None):
        return {"ok": True, "checks": []}

    def test_skipped_auditor_is_not_a_verified_peer(self):  # P1-1
        fid = wf.wfgraph.verify.merge_findings({"b": [self.FINDING]})[0]["id"]
        d, h = self.git_repo("sk", {"old.json": '{"findings": []}',
                                    "stale.json": json.dumps({fid: {"claude": "refuted"}}),
                                    "new.json": json.dumps({"findings": [self.FINDING]})})
        path = self.write(v2(
            tw.wf_task("src", provider="codex"),
            tw.wf_task("a", ["src"], provider="codex", role="auditor", outputs=["old.json", "stale.json"],
                       when={"risk": "high"}),
            tw.wf_task("b", ["a"], provider="codex", role="auditor", outputs=["new.json"])))
        code, out = self.run_apply(path, f"done\ndone {h[:9]}\n", None, "--worktree", f"path:{d}",
                                   "--concurrency", "1")
        self.assertIn("a: skipped", out)
        self.assertIn("P1 finding", out)
        self.assertNotEqual(code, 0, out)

    def test_unresolved_auditor_checkout_leaves_findings_unknown(self):  # P1-2
        self.in_tmp()
        self.linked_checkouts()
        (self.tmp / "f.json").write_text('{"findings": []}', encoding="utf-8")  # the runner's directory
        path = self.write(v2(
            tw.wf_task("aud", provider="codex", role="auditor", outputs=["f.json"]),
            tw.wf_task("ver", ["aud"], provider="codex", role="verifier", when={"findings": True})))
        real = wf._task_bases

        def without_aud(*a, **k):  # the checkout of aud was not resolved to a base directory
            return {t: b for t, b in real(*a, **k).items() if t != "aud"}
        with mock.patch.object(wf, "_verify_done", self.ok_verify), \
                mock.patch.object(wf, "_task_bases", without_aud):
            code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "1")
        self.assertNotIn("ver: skipped", out)
        self.assertEqual(code, 0, out)
        self.assertIn("task ver", " ".join(self.launches()))

    def test_statically_skipped_provider_does_not_block_the_run(self):  # P1-5
        self.in_tmp()
        self.linked_checkouts()
        path = self.write(v2(
            tw.wf_task("src", provider="codex"),
            tw.wf_task("skip", ["src"], provider="claude", role="verifier", when={"risk": "high"}),
            tw.wf_task("after", ["skip"], provider="codex", role="reviewer")))
        cfg = self.tmp / "budget.json"
        cfg.write_text(json.dumps({"policy": "gate", "profiles": {"balanced": {"max_tokens": 5}}}))
        self.env["AW_BUDGET_CONFIG"] = str(cfg)
        scope = "wf-" + re.sub(r"\W", "_", Path(path).stem)[:30] + "-" + hashlib.sha256(
            str(Path(path).resolve()).encode()).hexdigest()[:8]
        code, out = self.cli("usage", "--measure", "claude", "--task", scope, "--tokens", "9", "--apply")
        self.assertEqual(code, 0, out)
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("skip: skipped", out)


    def failing_show(self, name):
        """A fake Orca whose `worktree show` fails for one task's name only."""
        git_exe = shutil.which("git")
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then\n'
                          f'  [ "${{4#*:}}" = "{wf.worktree_name(name)}" ] && {{ echo gone >&2; exit 1; }}\n'
                          f'  d="$PWD/.wt/${{4#*:}}"\n'
                          f'  [ -e "$d" ] || "{git_exe}" worktree add -q --detach "$d" >/dev/null 2>&1\n'
                          f'  printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$d"; exit 0; fi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')

    def test_statically_skipped_task_needs_no_budget_target(self):  # round 2 P1-c
        self.in_tmp()
        self.linked_checkouts()
        self.failing_show("skip")
        path = self.write(v2(
            tw.wf_task("src", provider="codex"),
            tw.wf_task("skip", ["src"], provider="codex", role="verifier", when={"risk": "high"}),
            tw.wf_task("after", ["skip"], provider="codex", role="reviewer")))
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("skip: skipped", out)

    def test_fan_out_with_an_unhashable_id_is_refused(self):  # round 2 P2-a
        for bad in ([], {}):
            data = v2(dict(tw.wf_task("a", provider="codex"), id=bad, fan_out=[shard("x", "a.py")]))
            self.assertTrue(graph.validate(data))  # a refusal, not a TypeError



    def chain(self, aud_extra=None, extra=()):
        return self.write(v2(
            tw.wf_task("src", provider="codex", status="done"),
            tw.wf_task("aud", ["src"], provider="codex", role="auditor", outputs=["f.json"],
                       **({"when": {"risk": "high"}} if aud_extra is None else aud_extra)),
            tw.wf_task("ver", ["aud"], provider="codex", role="verifier", when={"findings": True}),
            tw.wf_task("post", ["ver"], provider="codex", role="reviewer"),
            *extra))

for _name in [n for n in dir(tw.ProviderAdapterTests) if n.startswith("test_")]:
    setattr(ReviewFixRunTests, _name, None)


class ResumeRefusalTests(tw.ProviderAdapterTests):
    """Resume does not support conditional graphs (#113): refused before anything is read or written."""

    def ok_verify(self, task, commit, sel, env, peers=None):
        return {"ok": True, "checks": []}

    def graph(self, when=True):
        skip = {"when": {"risk": "high"}} if when else {}
        return self.write(v2(tw.wf_task("src", provider="codex"),
                             tw.wf_task("skip", ["src"], provider="codex", role="verifier", **skip),
                             tw.wf_task("post", ["skip"], provider="codex", role="reviewer")))

    def stored_run(self, answers="done\ndone\n"):
        self.in_tmp()
        self.linked_checkouts()
        path = self.graph()
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            self.run_apply(path, answers, None, "--concurrency", "1")
        return path

    def edit_state(self, fn):
        f = self.state_file()
        doc = json.loads(f.read_text())
        fn(doc)
        f.write_text(json.dumps(doc), encoding="utf-8")

    def commands(self, path):
        return {"run": ("workflow", "run", path, "--apply", "--resume", "--concurrency", "1"),
                "resume": ("workflow", "resume", path, "--apply", "--concurrency", "1"),
                "resume dry run": ("workflow", "resume", path, "--concurrency", "1")}

    def assert_refused(self, path, why):
        before, launched = self.state_file().read_bytes(), len(self.launches())
        for name, argv in self.commands(path).items():
            with self.subTest(name, why=why), mock.patch.object(wf, "_verify_done", self.ok_verify):
                code, out = self.cli(*argv)
                self.assertEqual(code, 2, out)
                self.assertIn("does not support conditional graphs", out)
                self.assertIn("orca agent list", out)
                self.assertIn("cancel the run", out)
                self.assertIn("every agent the old run launched has stopped", out)
                self.assertIn("rename it, do not delete it", out)
                self.assertIn("keep the file and do not restart", out)
                self.assertEqual(self.state_file().read_bytes(), before)
                self.assertEqual(len(self.launches()), launched)

    def test_a_graph_with_when_is_refused(self):
        path = self.stored_run()
        self.assertIn("skip", json.loads(self.state_file().read_text())["tasks"])
        self.assert_refused(path, "when")

    def test_a_stored_skip_is_refused_after_the_when_is_removed(self):
        path = self.stored_run()
        self.graph(when=False)
        self.assertTrue(any(e.get("skipped") for e in json.loads(self.state_file().read_text())["tasks"].values()))
        self.assert_refused(path, "stored skip")

    def test_a_when_graph_with_no_stored_skip_is_refused(self):
        self.in_tmp()
        self.linked_checkouts()
        path = self.graph(when=False)
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            self.run_apply(path, "done\n", None, "--concurrency", "1")  # ends while a task runs
        self.assertFalse(any("skipped" in e for e in json.loads(self.state_file().read_text())["tasks"].values()))
        self.graph()  # a `when` is added afterwards
        self.assert_refused(path, "when, no stored skip")

    def test_an_empty_stored_skip_label_still_refuses(self):
        path = self.stored_run()
        self.graph(when=False)

        def blank(doc):
            for e in doc["tasks"].values():
                if "skipped" in e:
                    e["skipped"] = ""
        self.edit_state(blank)
        self.assert_refused(path, "empty label")

    def test_a_pending_request_is_not_consumed_by_the_refusal(self):
        path = self.stored_run()
        store = wf.wfgraph.runstore.RunStore(self.state_file().parent.parent, self.state_file().parent.name,
                                             wf.atomic_write)
        store.request("pause", "")
        files = {f: f.read_bytes() for f in self.state_file().parent.iterdir() if f.is_file()}
        code, out = self.cli(*self.commands(path)["run"])
        self.assertEqual(code, 2, out)
        self.assertEqual({f: f.read_bytes() for f in self.state_file().parent.iterdir() if f.is_file()}, files)

    def test_a_graph_without_when_still_resumes(self):
        self.in_tmp()
        self.linked_checkouts()
        path = self.graph(when=False)
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            self.run_apply(path, "done\n", None, "--concurrency", "1")  # input ends while skip runs
            code, out = self.cli(*self.commands(path)["resume"])
        self.assertNotIn("conditional", out)
        self.assertNotIn("start over", out)

    def test_starting_over_after_the_refusal_re_runs_finished_tasks(self):
        path = self.stored_run()
        before = len(self.launches())
        self.assert_refused(path, "when")
        self.state_file().rename(self.state_file().with_name("state.json.old"))  # the advice: aside, not deleted
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "1")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()) - before, before)  # src (and post) launched again

    def test_cancel_starts_a_paused_run_over(self):
        path = self.stored_run()

        def pause(doc):  # a paused run with a task that has not started
            doc["tasks"]["post"].update(status="pending", attempts=0)
            doc["control"] = {"state": "paused", "reason": ""}
        self.edit_state(pause)
        code, out = self.cli("workflow", "run", path, "--apply", "--concurrency", "1")
        self.assertEqual(code, 2, out)
        self.assertIn("does not support conditional graphs", out)  # not "resume lifts the pause"
        code, out = self.cli("workflow", "cancel", path, "--apply")
        self.assertEqual(code, 0, out)
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            code, out = self.run_apply_keep(path, "done\ndone\n")
        self.assertEqual(code, 0, out)

    def test_cancel_does_not_start_a_run_with_a_running_task_over(self):
        for mark in ("running", "unstopped"):
            with self.subTest(mark):
                path = self.stored_run()

                def stop_mid_run(doc):
                    e = doc["tasks"]["post"]
                    e.update(status="running", attempts=1)
                    if mark == "unstopped":
                        e.update(status="failed", unstopped=True)
                self.edit_state(stop_mid_run)
                code, out = self.cli("workflow", "cancel", path, "--apply")
                code, out = self.cli("workflow", "run", path, "--apply", "--concurrency", "1")
                self.assertEqual(code, 2, out)
                self.assertIn("remove the file", out)
                f = self.state_file()
                f.rename(f.with_name("state.json.old"))  # what the refusal asks for: aside
                with mock.patch.object(wf, "_verify_done", self.ok_verify):
                    code, out = self.run_apply_keep(path, "done\ndone\n")
                self.assertEqual(code, 0, out)

    def test_a_running_task_edited_after_launch_reruns_in_its_pinned_checkout(self):
        self.in_tmp()  # no `when`: the deferred task is a candidate for pinning on main too
        self.linked_checkouts()
        path = self.write(v2(tw.wf_task("a", provider="codex", objective="one")))
        self.run_apply(path, "", None, "--concurrency", "1")  # input ends while a runs
        self.assertEqual(json.loads(self.state_file().read_text())["tasks"]["a"]["attempts"], 1)
        self.write(v2(tw.wf_task("a", provider="codex", objective="two")))
        with mock.patch.object(wf, "_verify_done", self.ok_verify):
            code, out = self.cli_with("done\ndone\n", "workflow", "resume", path, "--apply",
                                      "--concurrency", "1")
        self.assertIn("it will run again", out)
        self.assertNotIn("could not be resolved", out)
        self.assertEqual(code, 0, out)

    def cli_with(self, answers, *argv):
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli(*argv)

    def run_apply_keep(self, path, answers):
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", "run", path, "--apply", "--concurrency", "1")


for _name in [n for n in dir(tw.ProviderAdapterTests) if n.startswith("test_")]:
    setattr(ResumeRefusalTests, _name, None)
