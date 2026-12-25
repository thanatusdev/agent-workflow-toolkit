"""Benchmark suite, mocked runner and `report --compare` (issue #67). Temp dirs and a fake HOME.

Regenerate the golden file after an intended change:
  python3 -c "import sys,json; sys.path.insert(0,'scripts'); import wfbench, wfgraph, pathlib; \
s=wfgraph.load(pathlib.Path('benchmarks/suite.json')); \
print(json.dumps({a: wfbench.mock_artifact(s,a) for a in wfbench.ARMS}, indent=2, sort_keys=True))" \
> tests/bench_golden.json
"""
from __future__ import annotations

import copy
import json
import socket
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import wfbench  # noqa: E402
import wfgraph  # noqa: E402
import wfmstore  # noqa: E402
import workflow as wf  # noqa: E402
from test_workflow import Base  # noqa: E402

SUITE_PATH = ROOT / "benchmarks" / "suite.json"
SUITE = wfgraph.load(SUITE_PATH)
SH = wfbench.suite_hash(SUITE)[:8]
OK, REFUSED = wf.OK, wf.REFUSED


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))} if root.exists() else {}


class SuiteTests(unittest.TestCase):
    def test_shipped_suite_is_valid(self):
        self.assertEqual(wfbench.check_suite(SUITE), [])

    def test_refusals(self):
        def bad(mutate):
            doc = copy.deepcopy(SUITE)
            mutate(doc)
            return "\n".join(wfbench.check_suite(doc))
        self.assertIn("no scenario of size multi", bad(lambda d: d["scenarios"].pop()))
        self.assertIn("newer aw", bad(lambda d: d.update(version=2)))
        self.assertIn("unknown top-level", bad(lambda d: d.update(extra=1)))
        self.assertIn("unknown field", bad(lambda d: d["scenarios"][0].update(extra=1)))
        self.assertIn("pins provider", bad(lambda d: d["scenarios"][0]["workflow"]["tasks"][0]
                                           .update(provider="codex")))
        self.assertIn("version 1", bad(lambda d: d["scenarios"][0]["workflow"].update(version=2)))
        self.assertIn("too long", bad(lambda d: d["scenarios"][0]["workflow"]["tasks"][0]
                                      .update(id="x" * 50)))
        self.assertIn("mock_fail", bad(lambda d: d["scenarios"][0].update(mock_fail=["nope"])))
        self.assertIn("risk high", bad(lambda d: d["scenarios"][2]["workflow"]["tasks"][1]
                                       .pop("risk")))
        self.assertIn("2 writer", bad(lambda d: (d["scenarios"][3]["workflow"]["tasks"].pop(2),
                                                       d["scenarios"][3]["workflow"]["tasks"][2].update(depends_on=["api"], role="reviewer"))))

    def test_problems_are_listed_together(self):
        doc = copy.deepcopy(SUITE)
        doc["scenarios"][0]["workflow"]["tasks"][0]["role"] = "nope"
        doc["scenarios"][1]["size"] = "huge"
        doc["extra"] = 1
        self.assertGreaterEqual(len(wfbench.check_suite(doc)), 3)

    def test_role_map_matches_specialists(self):
        for role, mapped in wfbench.ROLE_MAP.items():
            if role in ("planner", "implementer", "reviewer", "verifier", "scout",
                        "security-reviewer", "integration"):
                if (ROOT / "roles" / f"{role}.md").exists():
                    contract, _ = wf._load_role(role)
                    self.assertEqual(contract["model_role"], mapped, role)
            self.assertIn(mapped, wf.wfroles.ROLES)
        self.assertEqual(set(wfbench.ROLE_MAP) | {"default"} - {"default"}, set(wfbench.ROLE_MAP))
        self.assertTrue(set(wfgraph.ROLES) <= set(wfbench.ROLE_MAP))

    def test_arm_graph_valid_prefixed_and_pinned(self):
        for arm in wfbench.ARMS:
            for sc in SUITE["scenarios"]:
                g = wfbench.arm_graph(SUITE, sc["id"], arm)
                self.assertEqual(wfgraph.validate(g), [], (arm, sc["id"]))
                for t in g["tasks"]:
                    self.assertTrue(t["id"].startswith(f"bench.{arm}.{sc['id']}."))
                    self.assertTrue({"provider", "model", "effort"} <= set(t))
                    self.assertTrue(all(d.startswith(f"bench.{arm}.") for d in t.get("depends_on", [])))
        self.assertEqual(len(wfbench.arm_graph(SUITE, "multi", "single")["tasks"]), 1)


class MockTests(Base):
    def run_bench(self, *argv):
        return self.cli("bench", str(SUITE_PATH), *argv)

    def test_mock_is_byte_identical_twice(self):
        a = self.run_bench("--arm", "balanced", "--mock")
        self.assertEqual(a, self.run_bench("--arm", "balanced", "--mock"))
        self.assertEqual(a[0], OK)

    def test_mock_matches_golden(self):
        golden = json.loads((Path(__file__).parent / "bench_golden.json").read_text())
        for arm in wfbench.ARMS:
            code, out = self.run_bench("--arm", arm, "--mock")
            self.assertEqual(json.loads(out), golden[arm], arm)

    def test_artifact_has_version_and_kind(self):
        art = json.loads(self.run_bench("--arm", "eco", "--mock")[1])
        self.assertEqual((art["kind"], art["version"], art["mode"]), ("aw-bench-artifact", 1, "mock"))
        self.assertEqual(wfbench.check_artifact(art), [])

    def test_mock_launches_nothing_and_touches_no_home(self):
        marker = self.tmp / "marker"
        for cli in ("orca", "claude", "codex", "agy", "gemini", "gh"):
            exe = self.bin / cli
            exe.write_text(f"#!/bin/sh\necho x >> {marker}\n")
            exe.chmod(0o755)
        before = {d: snapshot(d) for d in (self.home, self.tmp / "state")}
        boom = AssertionError("must not run")
        with unittest.mock.patch.object(subprocess, "run", side_effect=boom), \
                unittest.mock.patch.object(subprocess, "Popen", side_effect=boom), \
                unittest.mock.patch.object(socket, "socket", side_effect=boom):
            code, _ = self.run_bench("--arm", "deep", "--mock")
        self.assertEqual(code, OK)
        self.assertFalse(marker.exists())
        self.assertEqual(before, {d: snapshot(d) for d in before})
        self.assertFalse((self.tmp / "state").exists())

    def test_mock_fail_gives_rework_and_blocked(self):
        sim = json.loads(self.run_bench("--arm", "balanced", "--mock")[1])["scenarios"]["risky"]["simulated"]
        self.assertEqual(sim["rework"], 1)
        self.assertEqual(sim["status"], {"blocked": 1, "done": 1, "failed": 1})

    def test_live_is_refused_with_gate_text(self):
        code, out = self.run_bench("--arm", "balanced", "--live")
        self.assertEqual(code, REFUSED)
        self.assertNotIn("[Errno", out)

    def test_graph_prints_valid_v1_workflow(self):
        code, out = self.run_bench("--arm", "eco", "--graph", "multi")
        g = json.loads(out)
        self.assertEqual((code, g["version"] if "version" in g else 1), (OK, 1))
        self.assertEqual(wfgraph.validate(g), [])
        self.assertEqual(self.run_bench("--arm", "eco", "--graph", "nope")[0], REFUSED)

    def test_gate_text_is_quoted_in_docs(self):
        doc = (ROOT / "docs" / "benchmark.md").read_text()
        self.assertIn(wfbench.gate_text(SUITE, "balanced"), doc)


def write(path: Path, doc) -> str:
    path.write_text(json.dumps(doc))
    return str(path)


def recorded(entries: dict, arm="balanced") -> dict:
    """A recorded artifact; entries: {sid: {provider: partial entry}}."""
    art = wfbench.recorded_artifact(SUITE, arm, [], [])
    for sid, provs in entries.items():
        for p, e in provs.items():
            art["scenarios"][sid]["providers"][p] = {**wfbench._blank_entry(), **e}
    return art


def M(v, n=1):
    return {"value": v, "observed": n}


class CompareTests(Base):
    def compare(self, a, b, *extra):
        return self.cli("report", "--compare", write(self.tmp / "a.json", a),
                        write(self.tmp / "b.json", b), *extra)

    def test_compare_mock_prints_not_measured_for_every_metric(self):
        a, b = (wfbench.mock_artifact(SUITE, x) for x in ("single", "balanced"))
        code, out = self.compare(a, b)
        self.assertEqual(code, OK)
        self.assertIn("Simulated (mock scheduler, not a measurement)", out)
        self.assertIn("Mock artifacts hold no observations", out)
        metric_lines = [l for l in out.splitlines() if "preferred)" in l]
        self.assertTrue(metric_lines)
        self.assertTrue(all("not measured -> not measured" in l for l in metric_lines))

    def test_compare_keeps_providers_apart(self):
        a = recorded({"small": {"codex": {"launches": M(2, 2), "raw_tokens": M(100)}}}, "single")
        b = recorded({"small": {"codex": {"launches": M(3, 3), "raw_tokens": M(50)},
                                "claude": {"launches": M(1, 1), "raw_tokens": M(900)}}})
        cmp = wfbench.compare(a, b)
        small = cmp["scenarios"]["small"]["providers"]
        self.assertEqual(small["codex"]["raw_tokens"], {"baseline": 100, "enhanced": 50, "delta": -50})
        self.assertEqual(small["claude"]["raw_tokens"], {"baseline": None, "enhanced": 900, "delta": None})
        self.assertEqual(cmp["totals"]["codex"]["raw_tokens"]["enhanced"], 50)
        code, out = self.compare(a, b)
        self.assertIn("raw_tokens (lower preferred): 100 -> 50 (delta -50)", out)
        self.assertIn("raw_tokens (lower preferred): not measured -> 900", out)

    def test_compare_recorded_shows_values_and_delta(self):
        now = time.time() - 10
        state = self.tmp / "state"
        for arm, tokens, ok in (("single", 500, "pass"), ("balanced", 300, "pass")):
            wfmstore.append(state, [
                {"v": 1, "at": now, "task": wfbench._prefix(SH, arm, "small") + ("all" if arm == "single" else "fix"), "provider": "codex", "raw_tokens": tokens,
                 "validation": ok, "rework": 1}], now + 10)
        arts = {}
        for arm in ("single", "balanced"):
            code, out = self.cli("bench", str(SUITE_PATH), "--arm", arm, "--collect")
            self.assertEqual(code, OK)
            arts[arm] = json.loads(out)
            self.assertEqual(wfbench.check_artifact(arts[arm]), [])
        e = arts["balanced"]["scenarios"]["small"]["providers"]["codex"]
        self.assertEqual((e["raw_tokens"], e["validation"]), (M(300), {"pass": 1, "fail": 0}))
        code, out = self.compare(arts["single"], arts["balanced"])
        self.assertIn("raw_tokens (lower preferred): 500 -> 300 (delta -200)", out)
        self.assertIn("validation_pass_rate (higher preferred): 1 -> 1 (delta 0)", out)

    def test_collect_folds_tasks_per_scenario_provider(self):
        evs = [{"v": 1, "at": 1.8e9, "task": wfbench._prefix(SH, "eco", "normal") + t, "provider": "codex",
                "raw_tokens": n, "peak_context": p} for t, n, p in (("plan", 10, 5), ("build", 20, 9))]
        art = wfbench.recorded_artifact(SUITE, "eco", evs, [])
        e = art["scenarios"]["normal"]["providers"]["codex"]
        self.assertEqual((e["raw_tokens"], e["peak_context"]), (M(30, 2), M(9, 2)))
        self.assertEqual(art["scenarios"]["small"]["providers"], {})

    def test_totals_across_scenarios_and_partial_coverage(self):
        a = recorded({"small": {"codex": {"raw_tokens": M(10)}}, "normal": {"codex": {"raw_tokens": M(20)}}}, "single")
        b = recorded({"small": {"codex": {"raw_tokens": M(5)}}})
        cmp = wfbench.compare(a, b)
        t = cmp["totals"]["codex"]["raw_tokens"]
        self.assertEqual((t["baseline"], t["enhanced"], t["coverage"]), (30, 5, {"baseline": 2, "enhanced": 1}))
        out = "\n".join(wfbench.render_compare(cmp))
        self.assertIn("5 (1 of 4 scenarios)", out)

    def test_cache_rate_claude_only(self):
        e = {"cache": {"input": 50, "cached_input": 100, "cache_creation": 50, "observed": 1}}
        a = recorded({"small": {"claude": e, "codex": e}}, "single")
        cmp = wfbench.compare(a, a)
        sm = cmp["scenarios"]["small"]["providers"]
        self.assertEqual(sm["claude"]["cache_hit_rate"]["baseline"], 0.5)
        self.assertIsNone(sm["codex"]["cache_hit_rate"]["baseline"])
        self.assertIn("no verified formula", "\n".join(wfbench.render_compare(cmp)))

    def test_no_claim_words(self):
        a = recorded({"small": {"claude": {"raw_tokens": M(9)}}}, "single")
        b = recorded({"small": {"claude": {"raw_tokens": M(3)}}})
        for art in ((a, b), (wfbench.mock_artifact(SUITE, "single"), wfbench.mock_artifact(SUITE, "deep"))):
            out = "\n".join(wfbench.render_compare(wfbench.compare(*art))).lower()
            for word in ("sav", "better", "cheaper", "faster"):
                self.assertNotIn(word, out)

    def test_compare_json_nulls(self):
        a, b = (wfbench.mock_artifact(SUITE, x) for x in ("single", "eco"))
        code, out = self.compare(a, b, "--json")
        doc = json.loads(out)
        self.assertEqual((code, doc["kind"], doc["version"]), (OK, "aw-bench-compare", 1))
        self.assertIsNone(doc["scenarios"]["small"]["providers"]["codex"]["rework"]["baseline"])

    def test_compare_refusals(self):
        a = wfbench.mock_artifact(SUITE, "single")
        b = wfbench.mock_artifact(SUITE, "eco")

        def refused(x, y, *extra):
            code, out = self.compare(x, y, *extra)
            self.assertEqual(code, REFUSED, out)
            return out
        other = copy.deepcopy(b)
        other["suite"]["sha256"] = "0" * 64
        self.assertIn("different suites", refused(a, other))
        self.assertIn("mock and the other recorded", refused(a, recorded({})))
        newer = copy.deepcopy(b)
        newer["version"] = 2
        self.assertIn("newer aw", refused(a, newer))
        valued = copy.deepcopy(b)
        valued["scenarios"]["small"]["providers"]["codex"]["rework"] = M(1)
        refused(a, valued)
        extra = copy.deepcopy(b)
        extra["extra"] = 1
        refused(a, extra)
        refused(a, b, "--weekly")
        refused(a, b, "--since", "2026-01-01")

    def test_same_arm_regression_is_allowed(self):
        a = wfbench.mock_artifact(SUITE, "eco")
        self.assertEqual(self.compare(a, a)[0], OK)


if __name__ == "__main__":
    unittest.main()


class ReviewFixTests(Base):
    """Codex review of 243051f."""
    def task_ids(self, arm="balanced"):
        return {t["id"] for sc in SUITE["scenarios"] for t in wfbench.arm_graph(SUITE, sc["id"], arm)["tasks"]}

    def ev(self, task, **kw):
        return {"v": 1, "at": 1.8e9, "task": task, "provider": "claude", **kw}

    def test_edited_suite_does_not_collect_old_events(self):
        tid = f"{wfbench._prefix(SH, 'eco', 'small')}fix"
        evs = [self.ev(tid, raw_tokens=7)]
        self.assertEqual(wfbench.recorded_artifact(SUITE, "eco", evs, [])["scenarios"]["small"]["providers"]["claude"]["raw_tokens"], M(7))
        edited = copy.deepcopy(SUITE)
        edited["scenarios"][0]["workflow"]["tasks"][0]["objective"] = "something else"
        art = wfbench.recorded_artifact(edited, "eco", evs, [])
        self.assertEqual(art["scenarios"]["small"]["providers"], {})
        stray = [self.ev(tid + "x", raw_tokens=7)]  # a suffix no graph task has
        self.assertEqual(wfbench.recorded_artifact(SUITE, "eco", stray, [])["scenarios"]["small"]["providers"], {})

    def test_duration_not_double_counted(self):
        tid = f"{wfbench._prefix(SH, 'eco', 'small')}fix"
        evs = [self.ev(tid, duration_s=100.0), self.ev(tid, duration_s=60.0, raw_tokens=5, source="claude:" + "a" * 16)]
        e = wfbench.recorded_artifact(SUITE, "eco", evs, [])["scenarios"]["small"]["providers"]["claude"]
        self.assertEqual(e["duration_s"], M(100.0))
        self.assertEqual(e["raw_tokens"], M(5))

    def test_cache_rate_only_from_joint_samples(self):
        tid = f"{wfbench._prefix(SH, 'eco', 'small')}fix"
        split = [self.ev(tid, input_tokens=50), self.ev(tid, cached_input_tokens=100, cache_creation_tokens=50)]
        e = wfbench.recorded_artifact(SUITE, "eco", split, [])["scenarios"]["small"]["providers"]["claude"]
        self.assertIsNone(e["cache"])
        joint = split + [self.ev(tid, input_tokens=50, cached_input_tokens=100, cache_creation_tokens=50)]
        e = wfbench.recorded_artifact(SUITE, "eco", joint, [])["scenarios"]["small"]["providers"]["claude"]
        self.assertEqual(e["cache"], {"input": 50, "cached_input": 100, "cache_creation": 50, "observed": 1})
        art = wfbench.recorded_artifact(SUITE, "eco", joint, [])
        self.assertEqual(wfbench.check_artifact(art), [])
        cmp = wfbench.compare(art, art)
        self.assertEqual(cmp["scenarios"]["small"]["providers"]["claude"]["cache_hit_rate"]["baseline"], 0.5)
        partial = wfbench.recorded_artifact(SUITE, "eco", split, [])
        partial["scenarios"]["small"]["providers"]["claude"]["input_tokens"] = M(50)
        self.assertIsNone(wfbench.compare(partial, partial)["scenarios"]["small"]["providers"]["claude"]["cache_hit_rate"]["baseline"])

    def test_empty_recorded_artifacts_print_every_metric(self):
        a = wfbench.recorded_artifact(SUITE, "single", [], [])
        out = "\n".join(wfbench.render_compare(wfbench.compare(a, a)))
        lines = [l for l in out.splitlines() if "preferred)" in l]
        self.assertTrue(lines and all("not measured -> not measured" in l for l in lines))
        self.assertIn("validation_pass_rate", out)
        self.assertEqual(out.count("no provider recorded on either side"), 5)  # 4 scenarios and the totals

    def test_gate_counts_independent_reviews(self):
        text = wfbench.gate_text(SUITE, "balanced")
        self.assertIn("at most 15 launches (13 workflow launches and 2 independent reviews)", text)
        self.assertIn("aw review <task id> <agent>", text)
        self.assertIn("named like each task id", text)
        self.assertIn("--task <task id> --transcript <path> --apply", text)
        self.assertNotIn("independent reviews", wfbench.gate_text(
            {**SUITE, "scenarios": [s for s in SUITE["scenarios"] if s["id"] != "risky"]}, "eco").replace("0 independent reviews", ""))

    def test_privacy_filter_and_no_echo(self):
        art = wfbench.mock_artifact(SUITE, "eco")
        for mutate in (lambda a: a["suite"].update(name="sk-" + "A" * 40),
                       lambda a: a["scenarios"].update({"sk-abcdefgh": a["scenarios"].pop("small")}),
                       lambda a: a["scenarios"].update({"x" * 17: a["scenarios"].pop("small")}),
                       lambda a: a.update(**{"SECRET-KEY": 1})):
            doc = copy.deepcopy(art)
            mutate(doc)
            bad = "\n".join(wfbench.check_artifact(doc))
            self.assertTrue(bad)
            for word in ("sk-", "SECRET", "xxxxx"):
                self.assertNotIn(word, bad)
        doc = recorded({"small": {"codex": {"usage": [{"unit": "sk-xxxxxxxx", "value": 1, "observed": 1}]}}})
        self.assertTrue(wfbench.check_artifact(doc))
        s = copy.deepcopy(SUITE)
        s["SECRET-KEY"] = 1
        s["scenarios"][0]["id"] = "sk-abcdefgh"
        self.assertNotIn("SECRET", "\n".join(wfbench.check_suite(s)))

    def test_malformed_input_is_refused_not_a_crash(self):
        s = copy.deepcopy(SUITE)
        s["scenarios"][0]["workflow"]["tasks"][0]["id"] = ["a"]
        self.assertTrue(wfbench.check_suite(s))
        a = recorded({"small": {"codex": {"raw_tokens": M(10 ** 321)}}})
        self.assertTrue(wfbench.check_artifact(a))
        code, _ = self.cli("report", "--compare", write(self.tmp / "a.json", a), write(self.tmp / "b.json", a))
        self.assertEqual(code, REFUSED)
        sf = write(self.tmp / "s.json", s)
        self.assertEqual(self.cli("bench", sf, "--arm", "eco", "--mock")[0], REFUSED)

    def test_recorded_defect_escape_is_refused(self):
        a = recorded({"small": {"codex": {"defect_escape": M(1)}}})
        self.assertTrue(any("defect_escape" in e for e in wfbench.check_artifact(a)))

    def test_bad_bench_arguments_are_not_echoed(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            wf.main(["bench", str(SUITE_PATH), "--arm", "TOPSECRET9", "--mock"], env=self.env)
        self.assertNotIn("TOPSECRET9", err.getvalue())

    def test_files_must_be_regular_not_symlinks_and_small(self):
        link = self.tmp / "link.json"
        link.symlink_to(SUITE_PATH)
        code, out = self.cli("bench", str(link), "--arm", "eco", "--mock")
        self.assertEqual(code, REFUSED)
        big = self.tmp / "big.json"
        big.write_text(" " * (wf.BENCH_MAX_BYTES + 1))
        self.assertEqual(self.cli("bench", str(big), "--arm", "eco", "--mock")[0], REFUSED)
        # a symlinked ledger is skipped, not read
        ledgers = wf._budget_dir(self.home, self.env) / "ledgers"
        ledgers.mkdir(parents=True)
        real = self.tmp / "real.json"
        tid = f"{wfbench._prefix(SH, 'eco', 'small')}fix"  # a task bench would collect
        real.write_text(json.dumps({"launches": [{"task": tid, "agent": "claude"}]}))
        (ledgers / "a@12345678.json").symlink_to(real)
        code, out = self.cli("bench", str(SUITE_PATH), "--arm", "eco", "--collect")
        self.assertEqual(code, OK)
        self.assertEqual(json.loads(out)["scenarios"]["small"]["providers"], {})
        (ledgers / "a@12345678.json").unlink()
        (ledgers / "b@12345678.json").write_text(real.read_text())  # the same file, regular: read
        code, out = self.cli("bench", str(SUITE_PATH), "--arm", "eco", "--collect")
        self.assertIn("claude", json.loads(out)["scenarios"]["small"]["providers"])


class SecondReviewTests(Base):
    """Codex recheck of d136cfd."""
    LEAK = "sk-LEAKMARKER12345"

    def refused(self, *argv):
        code, out = self.cli(*argv)
        self.assertEqual(code, REFUSED, out)
        self.assertNotIn("LEAK", out)
        return out

    def suite_with(self, mutate):
        s = copy.deepcopy(SUITE)
        mutate(s)
        return write(self.tmp / "s.json", s)

    def test_no_bench_refusal_echoes_input(self):
        leak, bare = self.LEAK, "LEAKKEY"
        for mutate in (
                lambda s: s["scenarios"][0]["workflow"].update({leak: 1}),
                lambda s: s["scenarios"][0]["workflow"].update({bare: 1}),
                lambda s: s["scenarios"][0]["workflow"]["tasks"][0].update({leak: 1}),
                lambda s: s["scenarios"][0]["workflow"]["tasks"][0].update({bare: 1}),
                lambda s: s["scenarios"][0]["workflow"]["tasks"][0].update(id=leak),
                lambda s: s["scenarios"][0]["workflow"]["tasks"][0].update(objective=["LEAKOBJ"]),
                lambda s: s["scenarios"][0].update({leak: 1}),
                lambda s: s.update({leak: 1}),
                lambda s: s["scenarios"][0].update(id=leak),
                lambda s: s["scenarios"][0].update(mock_fail=[leak])):
            self.refused("bench", self.suite_with(mutate), "--arm", "eco", "--mock")
        dup = self.tmp / "dup.json"
        dup.write_text('{"version": 1, "version": 1, "LEAKJSON": 1, "LEAKJSON": 2}')
        self.refused("bench", str(dup), "--arm", "eco", "--mock")
        art = wfbench.mock_artifact(SUITE, "eco")
        good = write(self.tmp / "good.json", art)
        for n, mutate in enumerate((
                lambda a: a["scenarios"]["small"]["providers"]["claude"].update({leak: 1}),
                lambda a: a["scenarios"]["small"].update({leak: 1}),
                lambda a: a["suite"].update({leak: 1}),
                lambda a: a.update({leak: 1}))):
            doc = copy.deepcopy(art)
            try:
                mutate(doc)
            except KeyError:
                continue
            self.refused("report", "--compare", good, write(self.tmp / f"m{n}.json", doc))
        text = json.dumps(art).replace('"version"', '"LEAKJSON": 1, "LEAKJSON": 2, "version"', 1)
        (self.tmp / "d.json").write_text(text)
        self.refused("report", "--compare", good, str(self.tmp / "d.json"))
        self.refused("report", "--compare", str(self.tmp / "d.json"), good)

    def test_task_ids_bench_emits_pass_the_metrics_filter(self):
        import wfmetrics
        for arm in wfbench.ARMS:
            for sc in SUITE["scenarios"]:
                for t in wfbench.arm_graph(SUITE, sc["id"], arm)["tasks"]:
                    wfmetrics.check_event({"v": 1, "at": 1.8e9, "task": t["id"], "provider": "claude",
                                           "requests": 1}, 1.8e9)
        s = copy.deepcopy(SUITE)
        s["scenarios"][0]["workflow"]["tasks"][0]["id"] = "sk-abcdefgh"
        self.assertTrue(wfbench.check_suite(s))
        s = copy.deepcopy(SUITE)
        s["scenarios"][0]["workflow"]["tasks"][0]["id"] = "a" * 40  # past 64 once prefixed
        bad = wfbench.check_suite(s)
        self.assertTrue(bad)
        self.assertNotIn("a" * 40, "\n".join(bad))

    def test_versions_are_exactly_the_integer_one(self):
        for v in (True, 1.0):
            s = copy.deepcopy(SUITE)
            s["version"] = v
            self.assertTrue(wfbench.check_suite(s), v)
            s = copy.deepcopy(SUITE)
            s["scenarios"][0]["workflow"]["version"] = v
            self.assertTrue(wfbench.check_suite(s), v)
            a = wfbench.mock_artifact(SUITE, "eco")
            a["version"] = v
            self.assertTrue(wfbench.check_artifact(a), v)
            a = wfbench.mock_artifact(SUITE, "eco")
            a["suite"]["version"] = v
            self.assertTrue(wfbench.check_artifact(a), v)

    def test_suite_is_hashed_once(self):
        calls = []
        real = wfbench.suite_hash
        wfbench.suite_hash = lambda d: calls.append(1) or real(d)
        try:
            wfbench.check_suite(SUITE)
            self.assertEqual(len(calls), 1)
            calls.clear()
            wfbench.gate_text(SUITE, "balanced")
            self.assertEqual(len(calls), 2)  # the ids once, the gate's own hash once
            calls.clear()
            wfbench.recorded_artifact(SUITE, "eco", [], [])
            self.assertEqual(len(calls), 2)  # the ids once, the artifact's suite ref once
        finally:
            wfbench.suite_hash = real

    def test_instructions_send_only_claude_tasks_to_transcript(self):
        text = wfbench.gate_text(SUITE, "single")
        doc = (ROOT / "docs" / "benchmark.md").read_text()
        for t in (text, doc):
            self.assertIn("run by claude", t)
            self.assertIn("--provider", t)
            self.assertIn("--raw-tokens", t)
            self.assertNotIn("--duration-min", t)
            self.assertIn("fresh, empty state dir", t)
            self.assertNotIn("Then for each task: aw metrics --task <task id> --transcript", t)
        self.assertEqual({t["provider"] for t in wfbench.arm_graph(SUITE, "small", "single")["tasks"]},
                         {"codex"})
        # every command the instructions print is accepted by the parser (dry runs, fake home)
        tid = wfbench.arm_graph(SUITE, "small", "single")["tasks"][0]["id"]
        code, out = self.cli("metrics", "--task", tid, "--provider", "codex", "--requests", "3",
                             "--raw-tokens", "100", "--duration-min", "2")
        self.assertEqual(code, wf.CHANGES, out)
        code, out = self.cli("metrics", "--task", tid, "--provider", "codex", "--transcript", "/x")
        self.assertEqual(code, REFUSED)
        g = write(self.tmp / "g.json", wfbench.arm_graph(SUITE, "small", "single"))
        self.assertEqual(self.cli("bench", str(SUITE_PATH), "--arm", "single", "--graph", "small")[0], OK)
        self.assertIn(self.cli("workflow", "plan", g)[0], (OK, wf.CHANGES))

    def test_documented_codex_commands_collect_the_workflow_duration_once(self):
        tid = wfbench.arm_graph(SUITE, "small", "single")["tasks"][0]["id"]
        # what `workflow run` records, then what the documented `aw metrics` line adds (no duration)
        run = {"v": 1, "at": 1.8e9, "task": tid, "provider": "codex", "duration_s": 120, "validation": "pass"}
        manual = {"v": 1, "at": 1.8e9 + 1, "task": tid, "provider": "codex", "requests": 3, "raw_tokens": 100}
        e = wfbench.recorded_artifact(SUITE, "single", [run, manual], [])["scenarios"]["small"]["providers"]["codex"]
        self.assertEqual(e["duration_s"]["value"], 120)
        self.assertEqual(e["raw_tokens"]["value"], 100)
        # and the dry run of that exact line is accepted by the parser without a duration
        code, out = self.cli("metrics", "--task", tid, "--provider", "codex", "--requests", "3", "--raw-tokens", "100")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertNotIn("duration_s", out)
