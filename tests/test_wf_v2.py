"""Workflow version 2: static fan-out / fan-in expansion (P1 of #65) and conditional tasks (P2)."""
from __future__ import annotations

import copy
import json
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
graph, expand, cond = wf.wfgraph.graph, wf.wfgraph.expand, wf.wfgraph.conditions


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
        self.has(v2(api(reuse="x")), "unknown field 'reuse'")
        self.has(v2(tw.wf_task("a", reuse="b")), "unknown field 'reuse'")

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

    def test_resume_keeps_the_skip(self):
        path, code, out = self.run_cond(0)
        before = len(self.launches())
        with mock.patch.object(wf, "_verify_done", self.verifier(0)):
            code, out = self.cli("workflow", "resume", path, "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), before, out)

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


if __name__ == "__main__":
    unittest.main()
