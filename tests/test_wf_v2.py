"""Workflow version 2: static fan-out / fan-in expansion (P1 of #65)."""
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
graph, expand = wf.wfgraph.graph, wf.wfgraph.expand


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
        self.has(v2(tw.wf_task("a", when={"risk": "high"})), "unknown field 'when'")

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


if __name__ == "__main__":
    unittest.main()
